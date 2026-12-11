from __future__ import annotations
import asyncio
import copy
import importlib.util
import json
import os
import time
import tempfile
import shutil
import yaml
import unittest
from unittest.mock import patch
from pathlib import Path
from cordate.state import SQLiteStore, StateService
from cordate.network import (
    NetworkNode,
    MemoryTransport,
    IrohTransport,
    SigningKey,
    create_publication,
    open_publication,
)
from cordate.network.security import verify
from cordate.network.protocol import state_digest
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.util import digest, new_id
from test_state import make_config
from test_content_access import access_rows


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_maintenance_yields_and_keeps_its_identity_lock_until_done(self):
        import threading
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        def paused(store):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(3):
                raise AssertionError("Startup maintenance blocked its event loop")
        with patch.object(SQLiteStore, "compact_free_pages", paused):
            starting = asyncio.create_task(self.add("a"))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                node = self.nodes[-1]
                for _ in range(2):
                    starting.cancel()
                    await asyncio.sleep(.01)
                    self.assertFalse(starting.done())
                    self.assertIsNotNone(node._lock_fd)
            finally:
                release.set()
                result = await asyncio.gather(starting, return_exceptions=True)
        self.assertIsInstance(result[0], asyncio.CancelledError)
        self.assertIsNone(node._lock_fd)

    async def test_online_transfer_sweep_allows_work_and_rechecks_files_after_discovery(self):
        import threading
        a = await self.add("a")
        directory = a.store.content_dir
        for n in range(300):
            (directory/f"{n:064x}").touch()
        stale = directory / ("download-"+"a"*64)
        renewed = directory / ("download-"+"b"*64)
        old = time.time()-7200
        for path in (stale,renewed):
            path.touch()
            os.utime(path,(old,old))
        for n in range(150):
            a.store.put_local("incoming_blobs",f"{n:064x}",{})
        loop = asyncio.get_running_loop()
        entered,release = asyncio.Event(),threading.Event()
        caller = threading.get_ident()
        scan = a._transfer_file_batches
        def gated(startup):
            for paths in scan(startup):
                self.assertNotEqual(caller,threading.get_ident())
                self.assertTrue(all(path.name.startswith(("publication-","download-","checkpoint-","incoming-"))
                                    for path in paths))
                if renewed in paths:
                    loop.call_soon_threadsafe(entered.set)
                    if not release.wait(5):
                        raise AssertionError("Directory scan blocked the event loop")
                yield paths
        with patch.object(a,"_transfer_file_batches",side_effect=gated):
            a._next_cache_sweep = 0
            sweep = a._prune_transfer_cache()
            try:
                await asyncio.wait_for(entered.wait(),2)
                self.assertIs(a._prune_transfer_cache(),sweep)
                os.utime(renewed)
                self.assertEqual("committed",(await self.write(a))["status"])
                manifest = await asyncio.wait_for(a._checkpoint_manifest(),2)
                self.assertEqual(a._head_summary(),manifest["body"]["head"])
            finally:
                release.set()
                await sweep
        self.assertFalse(stale.exists())
        self.assertTrue(renewed.is_file())
        self.assertTrue((directory/f"{299:064x}").is_file())
        self.assertEqual({},a.store.list_local("incoming_blobs"))

    async def test_cancelled_close_drains_the_transfer_scan_before_releasing_the_identity(self):
        import threading
        a = await self.add("a")
        entered,release = asyncio.Event(),threading.Event()
        loop = asyncio.get_running_loop()
        def blocked(startup):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise AssertionError("Directory scan did not finish")
            yield []
        with patch.object(a,"_transfer_file_batches",side_effect=blocked):
            a._next_cache_sweep = 0
            sweep = a._prune_transfer_cache()
            await asyncio.wait_for(entered.wait(),2)
            closing = asyncio.create_task(a.close())
            try:
                async with asyncio.timeout(2):
                    while not sweep.cancelling():
                        await asyncio.sleep(0)
                closing.cancel()
                await asyncio.sleep(0)
                closing.cancel()
                await asyncio.sleep(0)
                self.assertFalse(closing.done())
                self.assertIsNotNone(a._lock_fd)
            finally:
                release.set()
                result,other = await asyncio.gather(closing,a.close(),return_exceptions=True)
            self.assertIsInstance(result,asyncio.CancelledError)
            self.assertIsNone(other)
            self.assertIsNone(a._lock_fd)
            self.assertTrue(a.transport.closed)

    async def test_failed_start_keeps_identity_locked_until_transport_cleanup_finishes(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = MemoryTransport.close
        async def paused(transport):
            entered.set()
            await release.wait()
            await original(transport)
        with patch.object(NetworkNode, "_connect", side_effect=ResearchError("fixture_failed", "connect failed")), patch.object(
                MemoryTransport, "close", paused):
            starting = asyncio.create_task(self.add("a"))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                node = self.nodes[-1]
                self.assertIsNotNone(node._lock_fd)
                starting.cancel()
                await asyncio.sleep(.01)
                self.assertFalse(starting.done())
                self.assertIsNotNone(node._lock_fd)
            finally:
                release.set()
                result = await asyncio.gather(starting, return_exceptions=True)
        self.assertIsInstance(result[0], ResearchError)
        self.assertEqual("fixture_failed", result[0].code)
        self.assertIsNone(node._lock_fd)

    def test_membership_cache_tracks_view_writes_across_connections_and_savepoints(self):
        from cordate.network.directory import MembershipCache
        path = Path(self.tmp.name) / "membership.sqlite"
        first, other = SQLiteStore(path), SQLiteStore(path)
        self.stores.extend((first, other))
        cache, observer = MembershipCache(first), MembershipCache(other)
        self.assertEqual({}, cache.read().view)
        view = {"epoch": 1, "members": {"a": {"public_key": "one"}}}
        first.put_shared("network_view", view)
        prior = cache.read()
        other.put_local("measurements", "updated", True)
        self.assertIs(prior, cache.read())
        changed = {"epoch": 1, "members": {"a": {"public_key": "two"}}}
        with first.transaction():
            with self.assertRaisesRegex(RuntimeError, "abort"):
                with first.transaction(savepoint=True):
                    first.put_shared("network_view", changed)
                    self.assertEqual(changed, cache.read().view)
                    self.assertEqual(prior.digest, observer.read().digest)
                    raise RuntimeError("abort")
            self.assertEqual(view, cache.read().view)
        other.put_shared("network_view", changed)
        committed = cache.read()
        self.assertEqual(changed, committed.view)
        self.assertNotEqual(prior.digest, committed.digest)
        with self.assertRaises(TypeError):
            committed.view["members"]["a"]["public_key"] = "mutable"
        other.delete_shared("network_view")
        self.assertEqual({}, cache.read().view)
        staging = SQLiteStore(path.with_name("staging.sqlite"))
        self.stores.append(staging)
        staging.put_shared("network_view", changed)
        def interrupted():
            self.assertEqual(changed, cache.read().view)
            raise RuntimeError("interrupted install")
        with self.assertRaisesRegex(RuntimeError, "interrupted install"):
            first.install_staged_store(staging.path, persist_evidence=interrupted)
        self.assertEqual({}, cache.read().view)
        first.install_staged_store(staging.path)
        self.assertEqual(changed, observer.read().view)
        self.assertEqual(first.shared_digest(), staging.shared_digest())

    async def test_checkpoint_export_allows_concurrent_writes_and_shares_one_read_boundary(self):
        import threading
        a = await self.add("a")
        before = a._head_summary()
        loop = asyncio.get_running_loop()
        pinned, release = asyncio.Event(), threading.Event()
        iterate = a.store.iter_shared_rows

        def paused_reader(db=None, **kwargs):
            loop.call_soon_threadsafe(pinned.set)
            if not release.wait(4):
                raise TimeoutError("writer did not run during checkpoint generation")
            yield from iterate(db, **kwargs)

        with patch.object(a.store, "iter_shared_rows", side_effect=paused_reader), patch.object(
                a.store, "export_checkpoint", wraps=a.store.export_checkpoint) as exported:
            join = asyncio.create_task(self.add("b",a))
            try:
                await asyncio.wait_for(pinned.wait(), 3)
                waiter = asyncio.create_task(a._checkpoint_manifest())
                await asyncio.sleep(0)
                write = await asyncio.wait_for(self.write(a,"while exporting","overlap"), 2)
                self.assertEqual("committed",write["status"])
            finally:
                release.set()
            manifest = await waiter
            b = await join
            self.assertEqual(1,exported.call_count)
        self.assertEqual(before,verify(manifest)["head"])
        self.assertEqual(a._head_summary(),b._head_summary())
        self.assertEqual(write,b.store.operation("overlap")["receipt"])

    async def test_checkpoint_replica_selection_reuses_large_ordered_view_and_yields_on_outage(self):
        from cordate.network.directory import Membership
        a = await self.add("a")
        members = {f"node-{i:05d}":{"public_key":str(i),"contact":{"public_key":str(i)}} for i in range(10000)}
        membership = Membership({"members":members},"fixture")
        class Counted(tuple):
            reads = 0
            def __getitem__(self,index):
                self.reads += 1
                return super().__getitem__(index)
        ordered = Counted(membership.ordered_members)
        membership.__dict__["ordered_members"] = ordered
        sha = "a"*64
        with patch.object(a,"membership_snapshot",return_value=membership), patch(
                "cordate.network.node.digest",wraps=digest) as hashes:
            candidates = await a._replica_routes("arbiter","reader",sha)
            self.assertEqual(1,hashes.call_count)
            self.assertEqual(2,ordered.reads)
            self.assertEqual(2,len(dict(candidates)))
            other = await a._replica_routes("arbiter","other",sha)
            self.assertNotEqual(candidates,other)
            first, contact = candidates[0]
            a.contacts[first] = {"public_key":"previous-endpoint"}
            self.assertEqual(contact,dict(await a._replica_routes("arbiter","reader",sha))[first])
            a._unavailable.update(members)
            a._unavailable.remove(first)
            progressed = asyncio.Event()
            asyncio.get_running_loop().call_soon(progressed.set)
            self.assertEqual([(first,contact)],await a._replica_routes("arbiter","reader",sha))
            self.assertTrue(progressed.is_set())
            # A config switch during the sparse search must fall back to the arbiter.
            asyncio.get_running_loop().call_soon(setattr,a,"mode","centralized")
            self.assertEqual([],await a._replica_routes("arbiter","reader",sha))
            hashes.reset_mock()
            self.assertEqual([],await a._transfer_peers("arbiter",{"sha256":sha}))
            hashes.assert_not_called()

    async def test_join_can_download_arbiter_checkpoint_bytes_from_a_replica(self):
        a = await self.add("a")
        principal=Principal("test-project","a","researcher","files")
        data=b"verified measurement"*32000
        ref=a.state.import_content(data,"application/octet-stream",principal)
        receipt=await a.state.call("append",{"material":"discussion","entry":{
            "domain":{"contribution":"observations"},"content_ref":ref}},principal)
        self.assertEqual("committed",receipt["status"])
        b = await self.add("b",a)
        await self.write(a,"published measurement","published")
        with patch.object(a,"_read_chunk",wraps=a._read_chunk) as primary, patch.object(
                b,"_read_chunk",wraps=b._read_chunk) as replica:
            c = await self.add("c",a)
        self.assertEqual(a._head_summary(),c._head_summary())
        self.assertTrue(any(call.args[0]=="checkpoints" for call in replica.call_args_list))
        self.assertFalse(any(call.args[0] in ("checkpoints","content") for call in primary.call_args_list))
        self.assertTrue(any(call.args[0]=="content" for call in replica.call_args_list))
        self.assertEqual(data,(c.store.content_dir/ref["sha256"]).read_bytes())
        self.assertEqual(a.store.operation("published"), c.store.operation("published"))
        ticket=next(call.args[1]["transfer_ticket"] for call in replica.call_args_list if call.args[0]=="checkpoints")
        with self.assertRaises(ResearchError):
            b._verify_transfer_ticket("another",c.key.public,{"transfer_ticket":ticket,"sha256":ticket["body"]["sha256"]})
        with self.assertRaises(ResearchError):
            b._verify_transfer_ticket("c",c.key.public,{"transfer_ticket":ticket,"sha256":"0"*64})
        expired = a.key.envelope({**ticket["body"],"expires":time.time()-10})
        with self.assertRaises(ResearchError):
            b._verify_transfer_ticket("c",c.key.public,{"transfer_ticket":expired,"sha256":ticket["body"]["sha256"]})
        with self.assertRaises(ResearchError):
            b._verify_transfer_ticket("c",c.key.public,{"transfer_ticket":ticket,"sha256":ticket["body"]["sha256"]},
                                      "content_read/1")

    async def test_checkpoint_falls_back_when_replica_cannot_finish(self):
        a=await self.add("a")
        b=await self.add("b",a)
        read=b._read_chunk
        def unavailable(namespace,payload):
            if namespace=="checkpoints":
                raise ResearchError("checkpoint_expired","Transfer removed")
            return read(namespace,payload)
        with patch.object(b,"_read_chunk",side_effect=unavailable) as replica, patch.object(
                a,"_read_chunk",wraps=a._read_chunk) as primary:
            c=await self.add("c",a)
        self.assertTrue(any(call.args[0]=="checkpoints" for call in replica.call_args_list))
        self.assertTrue(any(call.args[0]=="checkpoints" for call in primary.call_args_list))
        self.assertEqual(a._head_summary(),c._head_summary())

    async def test_expired_invitation_does_not_block_replaying_a_certified_join(self):
        from cordate.network.security import create_invitation
        for mode in ("centralized","decentralized"):
            with self.subTest(mode=mode):
                # Each mode gets a fresh project and transport registry.
                fixture = NetworkTests()
                await fixture.asyncSetUp()
                try:
                    a = await fixture.add("a",mode=mode)
                    b = await fixture.add("b",a,mode=mode)
                    a.transport.blocked.add(b.key.public)
                    issue = a.join_info
                    deadline = time.time() + 120
                    def expiring(member,public):
                        info = issue(member,public)
                        info["invitation"] = create_invitation(a.key,a.project_id,member,public,expires_at=deadline)
                        return info
                    with patch.object(a,"join_info",side_effect=expiring):
                        c = await fixture.add("c",a,mode=mode)
                    self.assertNotIn("c",b.membership_snapshot().view["members"])
                    decision = a.committer.head()["certificate"]
                    self.assertEqual("committed",decision["outcome"])
                    a.transport.blocked.clear()
                    with patch("cordate.network.node.time.time",return_value=deadline+3600):
                        with self.assertRaises(ResearchError) as expired:
                            a._verify_join_permission(decision["candidate"]["body"]["command"]["command"]["joining"]["invitation"],
                                                      "c",c.key.public)
                        self.assertEqual("invitation_expired",expired.exception.code)
                        applicant = SigningKey()
                        stale = create_invitation(a.key,a.project_id,"d",applicant.public,expires_at=deadline)
                        with self.assertRaises(ResearchError) as refused:
                            await a._admit_member("d",applicant.public,{"invitation":stale,"common_version":a.state.common_version})
                        self.assertEqual("invitation_expired",refused.exception.code)
                        self.assertNotIn("d",a.membership_snapshot().view["members"])
                        # Exercise the actual signed decision RPC before a checkpoint could mask a replay error.
                        await a.rpc("b","decision",{"decision":decision})
                    self.assertEqual(a._head_summary(),b._head_summary())
                    self.assertEqual(c.key.public,b.membership_snapshot().view["members"]["c"]["public_key"])
                finally:
                    await fixture.asyncTearDown()

    async def test_historical_control_changes_layout_only_at_a_signed_position(self):
        a=await self.add("a")
        b=await self.add("b",a)
        sign=a.key.envelope
        def historical(body):
            if body.get("confirmation")=="arbiter/1":
                body={k:v for k,v in body.items() if k!="control_layout"}
            return sign(body)
        command={"kind":"admit", "execution_id":"prior", "instance_id":"worker", "role_id":"reviewer",
                 "node_id":"a","owner":"local","tokens_reservation":15,"model_admission":{
                 "model":"test-model", "source":"test-controller", "selection":"registered_host"}}
        a.transport.blocked.add(b.key.public)
        with patch.object(a.key,"envelope",side_effect=historical):
            receipt=await a.state.submit_control_change(command,"prior-admission")
        self.assertEqual("committed",receipt["status"])
        self.assertIn("prior",a.store.get_shared("control")["executions"])
        old=a._head_summary()
        await a._connect()
        self.assertEqual(old["position"]+1,a._head_summary()["position"])
        a.transport.blocked.clear()
        await b.synchronize()
        self.assertEqual(a._head_summary(),b._head_summary())
        for node in (a,b):
            self.assertEqual({},node.store.get_shared("control")["executions"])
            self.assertEqual("worker",node.state._control()["executions"]["prior"]["instance_id"])
            self.assertEqual(receipt,node.store.operation("prior-admission")["receipt"])
            self.assertEqual(15,node.store.get_shared("control")["budget"]["reserved_tokens"])

    async def test_large_group_batches_replication_without_delaying_the_author(self):
        for mode in ("centralized", "decentralized"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp, patch.object(
                self.tmp, "name", tmp
            ), patch("cordate.network.node.PUSH_REPLICA_LIMIT", 1):
                a = await self.add("a", mode=mode)
                b = await self.add("b", a, mode=mode)
                c = await self.add("c", a, mode=mode)
                with patch.object(a, "rpc", wraps=a.rpc) as pushed:
                    for i in range(40):
                        await self.write(a, str(i), "local-" + str(i))
                    self.assertFalse(any(call.args[1]=="decision" for call in pushed.await_args_list))
                with patch.object(b, "rpc", wraps=b.rpc) as polled:
                    self.assertTrue(await b.probe())
                    methods=[call.args[1] for call in polled.await_args_list]
                    self.assertEqual(2, methods.count("decision_batch"))
                    self.assertEqual(1, methods.count("status"))
                    self.assertNotIn("checkpoint_manifest", methods)
                receipt=await self.write(b, "from member", "member-write")
                self.assertEqual(receipt, b.store.operation("member-write")["receipt"])
                self.assertTrue(b.state.ready)
                self.assertTrue(await c.probe())
                self.assertEqual(a._head_summary(), c._head_summary())
                self.assertEqual(41, len(c.store.list_records("discussion")))
                for node in (a,b,c):
                    await node.close()
                    self.nodes.remove(node)
                    node.store.close()
                    self.stores.remove(node.store)

    async def test_peers_with_different_token_layouts_cannot_mix(self):
        a = await self.add("a")
        b = await self.add("b",a)
        old = b._request_envelope("status",{"summary_only":True})["body"]
        old["protocol"] = "arbitrated/3"
        result = await b.transport.request(b.contacts["a"],b.key.envelope(old))
        self.assertEqual("protocol_upgrade_required",verify(result,a.key.public)["error"]["code"])
        self.assertTrue(await b.probe())

    async def test_slow_control_push_allows_another_commit_and_journal_repair(self):
        a = await self.add("a")
        b = await self.add("b", a)
        c = await self.add("c", a)
        entered, release = asyncio.Event(), asyncio.Event()
        rpc = a.rpc

        async def slow(member, method, payload):
            if (member == "c" and method == "decision"
                    and payload["decision"]["candidate"]["body"]["operation_id"] == "slow-control"):
                entered.set()
                await release.wait()
            return await rpc(member, method, payload)

        with patch("cordate.network.node.PUSH_REPLICA_LIMIT", 1), patch.object(a, "rpc", side_effect=slow):
            first = asyncio.create_task(a.state.submit_control_change(
                {"kind":"project_status","status":"running"}, operation_id="slow-control"))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                self.assertFalse(a.committer.lock.locked())
                result = await asyncio.wait_for(self.write(b,"independent","while-slow"), 3)
                self.assertEqual("committed",result["status"])
                self.assertEqual(result,b.store.operation_receipt("while-slow"))
                pause = await a.state.submit_control_change({"kind":"project_status","status":"paused"})
                self.assertEqual("committed",pause["status"])
                self.assertFalse(c.state.ready)
                self.assertNotIn("c",a._unavailable)
                self.assertTrue(await c.probe())
                self.assertEqual("paused",(await c.state.control_snapshot("project"))["project"]["status"])
            finally:
                release.set()
                await first
        for node in (b,c):
            self.assertEqual(a._head_summary(),node._head_summary())
            self.assertEqual(a.store.shared_digest(),node.store.shared_digest())

    async def test_large_publication_bounds_inflight_checks_and_cancellation_is_retryable(self):
        a = await self.add("a")
        view = a.committer.view()
        for i in range(250):
            name, key = f"member-{i:03}", f"{i:064x}"
            view["members"][name] = {"public_key":key}
            a.contacts[name] = {"public_key":key}
        view["epoch"] += 1
        a.store.put_shared("network_view",view)
        job = {"phase":"staging", "metadata":{"common_version":"new"}, "transfer":{}, "operation_id":"publish"}
        a.store.put_local("publication_jobs","new",job)
        inflight = peak = 0
        full, release = asyncio.Event(), asyncio.Event()

        async def stage(member, method, payload):
            nonlocal inflight, peak
            self.assertEqual("stage_config",method)
            if member == "a":
                return {"staged":True,"common_version":"new"}
            inflight += 1
            peak = max(peak,inflight)
            try:
                if inflight >= 3:
                    full.set()
                await release.wait()
                return {"staged":True,"common_version":"other" if member == "member-240" else "new"}
            finally:
                inflight -= 1

        with patch("cordate.network.node.BROADCAST_CONCURRENCY", 3), patch.object(a,"rpc",new=stage):
            task = asyncio.create_task(a._advance_publication(job))
            try:
                await asyncio.wait_for(full.wait(),3)
                self.assertEqual(3,peak)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
            self.assertEqual(0,inflight)
            self.assertEqual("staging",a.store.get_local("publication_jobs","new")["phase"])
            release.set()
            result = await a._advance_publication(job)
            self.assertEqual(("rejected","staging_failed"), (result["status"], result["error"]["code"]))
            self.assertEqual("running",(await a.state.control_snapshot("project"))["project"]["status"])

    async def test_steady_material_commit_uses_the_cached_certified_membership(self):
        a = await self.add("a")
        await self.add("b", a)
        await self.write(a,"warm view","first")
        membership = a.membership_snapshot()
        original = a.store.get_shared
        put = a.store.put_local
        def read(key,*args):
            self.assertNotEqual("network_view",key)
            return original(key,*args)
        def write(namespace,*args):
            self.assertNotEqual("protocol_views",namespace)
            return put(namespace,*args)
        with patch.object(a.store,"get_shared",side_effect=read), patch.object(a.store,"put_local",side_effect=write):
            self.assertEqual("committed",(await self.write(a,"next","second"))["status"])
        certificate = a.committer.head()["certificate"]
        self.assertEqual(membership.digest,certificate["candidate"]["body"]["view_digest"])
        self.assertFalse(a.store.list_local("protocol_views"))

    async def test_large_group_execution_accounting_and_global_pause(self):
        a=await self.add("a")
        b=await self.add("b",a)
        c=await self.add("c",a)
        with patch("cordate.network.node.PUSH_REPLICA_LIMIT",1), patch.object(a,"rpc",wraps=a.rpc) as rpc:
            command={"kind":"admit","execution_id":"job","instance_id":"reviewer","role_id":"reviewer",
                     "owner":"local","node_id":"b","tokens_reservation":30,"model_admission":{
                     "model":"test-model","source":"test-controller","selection":"registered_host"}}
            for change in (command, {"kind":"settle","execution_id":"job","report_seq":1,
                                     "usage":{"tokens":20,"execution_seconds":0},"finished":True}):
                receipt=await b.state.submit_control_change(change)
                self.assertEqual("committed",receipt["status"])
                self.assertEqual(receipt,b.store.operation(receipt["operation_id"])["receipt"])
            self.assertEqual(["b","b"],[call.args[0] for call in rpc.await_args_list if call.args[1]=="decision"])
            self.assertLess(c._head_summary()["position"],a._head_summary()["position"])
            await a.state.submit_control_change({"kind":"project_status","status":"paused"})
            self.assertFalse(c.state.ready)
            self.assertTrue(await c.probe())
            snapshot=await c.state.control_snapshot("budget","project")
            self.assertEqual(20,snapshot["budget"]["used_tokens"])
            self.assertEqual("paused",snapshot["project"]["status"])
            self.assertEqual(a._head_summary(),c._head_summary())

    async def test_probe_directory_is_sent_again_after_changes_and_disconnect(self):
        a = await self.add("a")
        b = await self.add("b", a)
        self.assertTrue(await b.probe())
        request = {"probe":True, "challenge":"heartbeat", "directory_digest":b._directory_digest}
        fresh = await b.rpc("a","status",request)
        self.assertIn("view_digest",fresh)
        self.assertNotIn("view",fresh)
        self.assertNotIn("member_profiles",fresh)
        a.local_profile = lambda: {"display_name":"Updated"}
        self.assertTrue(await b.probe())
        self.assertEqual("Updated", b.peer_profiles["a"]["display_name"])
        b.transport.blocked.add(a.key.public)
        self.assertFalse(await b.probe())
        b.transport.blocked.clear()
        self.assertTrue(await b.probe())
        self.assertEqual("online",b.presence()["a"])

    async def test_reconnect_applies_directory_to_the_caught_up_membership(self):
        a = await self.add("a")
        b = await self.add("b", a)
        a.transport.blocked.add(b.key.public)
        c = await self.add("c", a)
        c.local_uid = "3" * 32
        c.local_profile = lambda: {"display_name": "Lab"}
        await a.probe()
        self.assertNotIn("c", b.committer.view()["members"])
        a.transport.blocked.clear()
        self.assertTrue(await b.probe())
        self.assertEqual(c.local_uid, b.member_uids()["c"])
        self.assertEqual(c.local_profile(), b.member_profiles()["c"])
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_unchanged_signed_probe_reuses_membership_and_directory(self):
        a = await self.add("a")
        b = await self.add("b", a)
        await a.probe()
        a._clock = lambda: a._boot_time + 2
        sent = await b.rpc("a", "status", {"probe": True})
        cached = a._heartbeat_directory
        membership = a._membership.read()
        get = a.store.get_shared
        def small_reads(key, *args):
            self.assertNotEqual("network_view", key)
            return get(key, *args)
        with patch.object(a.store, "get_shared", side_effect=small_reads), patch.object(
            a, "_member_profiles", side_effect=AssertionError("unchanged directory was rebuilt")
        ):
            for i in range(5):
                reply = await b.rpc("a", "status", {"probe": True, "challenge": str(i),
                                    "directory_digest": sent["directory_digest"]})
                self.assertNotIn("presence", reply)
                self.assertEqual(str(i), reply["challenge"])
        self.assertIs(cached, a._heartbeat_directory)
        self.assertIs(membership, a._membership.read())

    async def test_overlapping_signed_heartbeats_keep_the_newer_profile_and_head(self):
        a = await self.add("a")
        b = await self.add("b", a)
        a._clock = lambda: a._boot_time + 1  # Both authenticated replies share a tick.
        membership = a.membership_snapshot()
        signed_route = membership.view["members"]["b"]["contact"]
        wire = a.rpc_contact

        for newer_first in (True, False):
            with self.subTest(newer_first=newer_first):
                a._remember_contact("b", {**signed_route, "addresses": ["memory:learned"]})
                learned = a.contacts["b"]
                arrived = {tag: asyncio.Event() for tag in ("old", "new")}
                release = {tag: asyncio.Event() for tag in arrived}

                async def delayed(member, contact, method, payload, *, lease_heartbeat=False):
                    challenge = payload.get("challenge")
                    if method == "status" and challenge == "old" and contact is learned:
                        raise ResearchError("peer_unreachable", "try the signed fallback route")
                    reply = await wire(member, contact, method, payload, lease_heartbeat=lease_heartbeat)
                    if method == "status" and challenge in arrived:
                        arrived[challenge].set()
                        await release[challenge].wait()
                    return reply

                async def observe(tag):
                    return await a._observe_probe("b", membership, {"challenge": tag, "probe": True},
                                                  verify_lease=True, lease_heartbeat=tag == "new")

                with patch.object(a, "rpc_contact", delayed):
                    b.local_profile = lambda: {"display_name": "older profile"}
                    older = asyncio.create_task(observe("old"))
                    newer = None
                    try:
                        await asyncio.wait_for(arrived["old"].wait(), 2)
                        receipt = await self.write(a, "work between signed observations")
                        b.local_profile = lambda: {"display_name": "current profile"}
                        newer = asyncio.create_task(observe("new"))
                        await asyncio.wait_for(arrived["new"].wait(), 2)
                        order = (("new", newer), ("old", older)) if newer_first else (("old", older), ("new", newer))
                        previous_heartbeat = None
                        for tag, task in order:
                            release[tag].set()
                            _, error = await task
                            heartbeat = a.store.get_local("last_heartbeat", "b")
                            if tag == "old" and newer_first:
                                self.assertEqual("synchronization_required", error)
                                self.assertEqual(previous_heartbeat, heartbeat)
                            else:
                                self.assertIsNone(error)
                            previous_heartbeat = heartbeat
                    finally:
                        for event in release.values():
                            event.set()
                        await asyncio.gather(*(task for task in (older, newer) if task), return_exceptions=True)
                self.assertEqual("committed", receipt["status"])
                self.assertEqual("current profile", a.peer_profiles["b"]["display_name"])
                self.assertTrue(a._replica_ready["b"])
                self.assertEqual(learned if newer_first else signed_route, a.contacts["b"])

    async def test_failed_signed_heartbeat_preserves_valid_overlapping_observations(self):
        a = await self.add("a")
        b = await self.add("b", a)
        a._clock = lambda: a._boot_time + 1
        membership = a.membership_snapshot()
        envelope, wire = b._response_envelope, a.rpc

        def invalid(result):
            challenge = result.get("challenge")
            if challenge == "invalid_signature":
                return {**envelope(result), "signature": "invalid"}
            if challenge == "peer_identity":
                return b.key.envelope({"project_id": b.project_id, "sender": "another-member", "result": result})
            return envelope(result)

        for failure in ("invalid_signature", "peer_identity"):
            for older in (failure, "valid"):
                with self.subTest(failure=failure, older=older):
                    arrived, release = asyncio.Event(), asyncio.Event()

                    async def delay(member, method, payload, *, lease_heartbeat=False):
                        try:
                            return await wire(member, method, payload, lease_heartbeat=lease_heartbeat)
                        finally:
                            if payload["challenge"] == older:
                                arrived.set()
                                await release.wait()

                    async def observe(challenge):
                        return await a._observe_probe("b", membership, {"challenge": challenge, "probe": True},
                                                      verify_lease=True)

                    with patch.object(b, "_response_envelope", invalid), patch.object(a, "rpc", delay):
                        waiting = asyncio.create_task(observe(older))
                        try:
                            await asyncio.wait_for(arrived.wait(), 2)
                            _, error = await observe("valid" if older == failure else failure)
                            self.assertEqual(None if older == failure else failure, error)
                        finally:
                            release.set()
                            _, error = await waiting
                    self.assertEqual("synchronization_required" if older == failure else None, error)
                    self.assertTrue(a._replica_ready["b"])
                    self.assertNotIn("b", a._unavailable)

    async def test_old_heartbeat_cannot_renew_a_re_admitted_member(self):
        await self._check_heartbeat_after_readmission(reuse_key=False)

    async def test_old_heartbeat_cannot_renew_same_key_after_readmission(self):
        await self._check_heartbeat_after_readmission(reuse_key=True)

    async def _check_heartbeat_after_readmission(self, *, reuse_key):
        a = await self.add("a")
        b = await self.add("b", a)
        membership = a.membership_snapshot()
        wire = a.rpc
        arrived, release = asyncio.Event(), asyncio.Event()

        async def delay(member, method, payload, *, lease_heartbeat=False):
            result = await wire(member, method, payload, lease_heartbeat=lease_heartbeat)
            if payload.get("challenge") == "former-member":
                arrived.set()
                await release.wait()
            return result

        with patch.object(a, "rpc", delay):
            old = asyncio.create_task(a._observe_probe("b", membership, {"challenge": "former-member", "probe": True},
                                                      verify_lease=True))
            try:
                await asyncio.wait_for(arrived.wait(), 2)
                self.assertEqual("committed", (await b.leave())["status"])
                self.assertNotIn("b", a._heartbeat_reply_order)
                await b.close()
                path = Path(self.tmp.name) / "new-b"
                path.mkdir()
                settings = make_config(path, "b", network=True)
                key = b.key if reuse_key else SigningKey()
                store = SQLiteStore(path / "state.sqlite")
                self.stores.append(store)
                replacement = NetworkNode(settings, store, StateService(settings, store), key,
                                          MemoryTransport(key.public, self.registry), a.join_info("b", key.public),
                                          heartbeat_interval=3600)
                self.nodes.append(replacement)
                await replacement.start()
                heartbeat = a.store.get_local("last_heartbeat", "b")
            finally:
                release.set()
                _, error = await old
        self.assertEqual("synchronization_required", error)
        self.assertEqual(key.public, heartbeat["public_key"])
        self.assertEqual(heartbeat, a.store.get_local("last_heartbeat", "b"))
        _, error = await a._observe_probe("b", a.membership_snapshot(), {"challenge": "new-member", "probe": True},
                                          verify_lease=True)
        self.assertIsNone(error)
        self.assertTrue(a._replica_ready["b"])

    async def test_status_during_join_in_centralized_mode(self):
        await self._check_status_during_join("centralized")

    async def test_status_during_join_in_decentralized_mode(self):
        await self._check_status_during_join("decentralized")

    async def _check_status_during_join(self, mode):
        a = await self.add("a", mode=mode)
        b = await self.add("b", a, mode=mode)
        def boundary():
            return {key:a.store.get_shared(key) for key in ("network_view", "protocol_head")}
        before = boundary()
        await self.add("c", a, mode=mode)
        after = boundary()
        writer = SQLiteStore(a.store.path)
        self.addCleanup(writer.close)
        def install(snapshot):
            with writer.transaction():
                for key, value in snapshot.items():
                    writer.put_shared(key, value)
        def change_while_reading():
            install(after)
            return {"display_name":"Station A"}
        for kind in ("local", "full", "heartbeat"):
            with self.subTest(kind=kind):
                install(before)
                with patch.object(a, "local_profile", side_effect=change_while_reading) as read:
                    if kind == "local":
                        reply = a.status()
                        self.assertEqual(["a","b"], sorted(reply["members"]))
                    else:
                        reply = await b.rpc("a", "status", {"probe":kind == "heartbeat"})
                        if kind == "full":
                            self.assertEqual({"a","b"}, set(reply["view"]["members"]))
                        else:
                            self.assertEqual(digest(before["network_view"]), reply["view_digest"])
                        self.assertEqual({"a","b"}, set(reply["member_uids"]))
                    read.assert_called_once()
                    self.assertEqual({"a","b"}, set(reply["member_profiles"]))
                    self.assertEqual({"a","b"}, set(reply["presence"]))
                    self.assertEqual(before["protocol_head"]["hash"], reply["head"]["hash"])
                following = a.status()
                self.assertEqual({"a","b","c"}, set(following["members"]))
                self.assertEqual(after["protocol_head"]["hash"], following["head"]["hash"])

    async def test_new_member_on_long_running_arbiter_gets_its_first_lease_interval(self):
        a = await self.add("a")
        a._clock = lambda: a._boot_time + 3600
        b = await self.add("b", a)
        self.assertEqual("syncing", a.presence()["b"])
        grant = {"kind":"admit", "execution_id":"first", "instance_id":"worker", "node_id":"b", "tokens_reservation":10,
                 "role_id":"researcher", "owner":"local", "model_admission":{
                     "model":"test-model", "source":"test-controller", "selection":"registered_host"}}
        self.assertEqual("committed", (await b.state.submit_control_change(grant, "first-grant"))["status"])
        other = {**grant, "node_id":"a", "instance_id":"local-slot", "execution_id":"healthy"}
        self.assertEqual("committed", (await a.state.submit_control_change(other))["status"])
        a._clock = lambda: a._boot_time + 3631
        await a.expire_leases(["b"])
        for node in (a,b):
            control = node.state._control()
            self.assertTrue(control["executions"]["first"]["fenced"])
            self.assertFalse(control["executions"]["healthy"].get("fenced"))
            self.assertEqual({"local-slot"},set(control["slots"]))
            self.assertEqual(20,control["budget"]["reserved_tokens"])
        head = a._head_summary()
        await a.expire_leases(["b"])
        self.assertEqual(head,a._head_summary())

    async def test_restart_after_wall_clock_rollback_requires_fresh_liveness(self):
        from cordate.network.node import LEASE_SECONDS
        a = await self.add("a")
        b = await self.add("b",a)
        key = a.key
        await a.close()
        self.nodes.remove(a)
        a.store.put_local("last_heartbeat","b",{"value":time.time()+86400, "public_key":b.key.public})
        restarted = NetworkNode(a.config,a.store,StateService(a.config,a.store),key,
                                MemoryTransport(key.public,self.registry),heartbeat_interval=3600)
        self.nodes.append(restarted)
        self.assertGreaterEqual(restarted._boot_time - restarted._seen_at("b",b.key.public),LEASE_SECONDS)
        self.assertEqual("offline",restarted._member_presence("b",b.key.public,restarted._boot_time)[0])
        await restarted.start()
        await restarted.probe()
        self.assertLess(restarted._clock() - restarted._seen_at("b",b.key.public),LEASE_SECONDS)

    async def submit_across_lease_deadline(self, arbiter, member, submit):
        seen = arbiter._last_seen[member]
        arbiter._clock = lambda: seen + 29
        waiting = asyncio.Event()
        ordered = arbiter.committer.ordered
        def queued():
            waiting.set()
            return ordered()
        with patch.object(arbiter.committer,"ordered",side_effect=queued):
            async with arbiter.committer.lock:
                task = asyncio.create_task(submit())
                await asyncio.wait_for(waiting.wait(), 2)
                arbiter._clock = lambda: seen + 31
            return await asyncio.wait_for(task, 3)

    async def test_admission_rechecks_lease_after_wait_then_accepts_same_request_after_renewal(self):
        a = await self.add("a",mode="centralized")
        b = await self.add("b",a,mode="centralized")
        await a.probe()
        grant = {"kind":"admit","node_id":"b","role_id":"researcher","owner":"local",
                 "execution_id":"late","instance_id":"slot","tokens_reservation":10,
                 "model_admission":{"model":"test-model","source":"test-controller","selection":"registered_host"}}
        previous = {**grant,"execution_id":"prior","instance_id":"prior-slot","tokens_reservation":4}
        self.assertEqual("committed",(await b.state.submit_control_change(previous))["status"])
        result = await self.submit_across_lease_deadline(a,"b",lambda: b.state.submit_control_change(grant,"timed-admission"))
        self.assertEqual("unknown",result["status"],result)
        self.assertEqual("lease_expired",result["error"]["code"])
        for node in (a,b):
            control = node.state._control()
            self.assertNotIn("late",control["executions"])
            self.assertTrue(control["executions"]["prior"]["fenced"])
            self.assertFalse(control["slots"])
            self.assertEqual(4,control["budget"]["reserved_tokens"])
        self.assertIsNone(a.store.operation_receipt("timed-admission"))
        await a.probe()
        await b.probe()
        approved = await b.state.submit_control_change(grant,"timed-admission")
        self.assertEqual("committed",approved["status"],approved)
        self.assertEqual(14,a.state._control()["budget"]["reserved_tokens"])
        self.assertEqual(approved,b.store.operation_receipt("timed-admission"))

    async def test_queued_execution_write_cannot_use_a_lease_that_expired_during_arbitration(self):
        a = await self.add("a")
        b = await self.add("b",a)
        await a.probe()
        grant = {"kind":"admit","node_id":"b","role_id":"researcher","owner":"local",
                 "execution_id":"writing","instance_id":"worker","tokens_reservation":10,
                 "model_admission":{"model":"test-model","source":"test-controller","selection":"registered_host"}}
        self.assertEqual("committed",(await b.state.submit_control_change(grant))["status"])
        actor = Principal("test-project","b","researcher","worker",execution_id="writing")
        args = {"material":"discussion","entry":{"domain":{"contribution":"queued note"}}}
        result = await self.submit_across_lease_deadline(a,"b",lambda: b.state.call("append",args,actor,"queued-note"))
        self.assertEqual("rejected",result["status"],result)
        self.assertEqual("execution_not_active",result["error"]["details"][0]["code"])
        for node in (a,b):
            self.assertEqual([],node.store.list_records("discussion"))
            control = node.state._control()
            self.assertTrue(control["executions"]["writing"]["fenced"])
            self.assertNotIn("worker",control["slots"])
            self.assertEqual(10,control["budget"]["reserved_tokens"])
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_queued_extra_budget_expires_and_the_original_usage_can_still_settle(self):
        a = await self.add("a")
        b = await self.add("b",a)
        await a.probe()
        grant = {"kind":"admit","node_id":"b","role_id":"researcher","owner":"local",
                 "execution_id":"research","instance_id":"worker","tokens_reservation":10,
                 "model_admission":{"model":"test-model","source":"test-controller","selection":"registered_host"}}
        self.assertEqual("committed",(await b.state.submit_control_change(grant))["status"])
        extra = {"kind":"reserve_more","execution_id":"research","tokens_reservation":20}
        result = await self.submit_across_lease_deadline(a,"b",lambda: b.state.submit_control_change(extra))
        self.assertEqual("rejected",result["status"],result)
        self.assertEqual(10,a.state._control()["budget"]["reserved_tokens"])
        bill = {"kind":"settle","execution_id":"research","finished":True,"report_seq":1,
                "usage":{"tokens":7,"execution_seconds":1},"release_claim":False,"release_slot":False}
        settled = await b.state.submit_control_change(bill,"late-bill")
        self.assertEqual("committed",settled["status"],settled)
        for node in (a,b):
            budget = node.state._control()["budget"]
            self.assertEqual((0,7),(budget["reserved_tokens"],budget["used_tokens"]))
            self.assertEqual(settled,node.store.operation_receipt("late-bill"))

    async def test_restart_does_not_assign_untagged_observations_to_current_endpoint(self):
        a = await self.add("a")
        b = await self.add("b", a)
        a.store.put_local("peer_profiles", "b", {"display_name": "Unattributed"})
        a.store.put_local("last_heartbeat", "b", time.time())
        await a.close()
        self.nodes.remove(a)
        key = a.key
        restarted = NetworkNode(a.config, a.store, StateService(a.config, a.store), key,
                                MemoryTransport(key.public, self.registry), heartbeat_interval=3600)
        self.nodes.append(restarted)
        with patch.object(restarted, "probe", return_value=True):
            await restarted.start()
        self.assertEqual({}, restarted.member_profiles()["b"])
        grant = {"kind":"admit", "execution_id":"fresh", "instance_id":"worker", "node_id":"b",
                 "role_id":"researcher", "owner":"local", "model_admission":{
                     "model":"test-model", "source":"test-controller", "selection":"registered_host"}}
        pending = await b.state.submit_control_change(grant, "before-fresh-heartbeat")
        self.assertEqual("lease_expired", pending["error"]["code"])
        b.local_profile = lambda: {"display_name": "Current"}
        await restarted.probe()
        await b.probe()
        self.assertEqual(b.local_profile(), restarted.member_profiles()["b"])
        self.assertEqual("committed", (await b.state.submit_control_change(grant, "after-fresh-heartbeat"))["status"])

    async def test_expiry_waiting_for_commit_lock_rechecks_renewed_observation(self):
        a = await self.add("a")
        b = await self.add("b", a)
        await a.probe()
        origin = a._last_seen["b"]
        a._clock = lambda: origin + 31
        checked = asyncio.Event()
        previous = a._seen_at
        def observed(member, key):
            checked.set()
            return previous(member, key)
        with patch.object(a, "_seen_at", side_effect=observed):
            async with a.committer.lock:
                waiting = asyncio.create_task(a.expire_leases(["b"]))
                await asyncio.wait_for(checked.wait(), 2)
                self.assertFalse(waiting.done())
                a._record_liveness("b", b.key.public, True, persist=True)
            with patch.object(a.state, "_control", side_effect=AssertionError("expiry used an obsolete observation")):
                await waiting

    async def test_slow_peer_does_not_fence_a_member_that_answered_before_its_deadline(self):
        a = await self.add("a")
        b = await self.add("b", a)
        for peer in ("c", "d", "e"):
            await self.add(peer, a)
        await a.probe()
        grant = {"kind":"admit", "execution_id":"healthy", "instance_id":"worker", "node_id":"b",
                 "role_id":"researcher", "owner":"local", "model_admission":{
                     "model":"test-model", "source":"test-controller", "selection":"registered_host"}}
        self.assertEqual("committed", (await b.state.submit_control_change(grant))["status"])
        origin = a._last_seen["b"]
        now = [origin + 29]
        a._clock = lambda: now[0]
        renewed, slow, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        rpc, record = a.rpc, a._record_liveness
        active, maximum = 0, 0
        async def delayed(member, method, payload):
            nonlocal active, maximum
            if method != "status" or member == "a":
                return await rpc(member, method, payload)
            active += 1
            maximum = max(active, maximum)
            try:
                await asyncio.sleep(0)
                if member == "c":
                    slow.set()
                    await release.wait()
                return await rpc(member, method, payload)
            finally:
                active -= 1
        def notice(member, *args, **kwargs):
            record(member, *args, **kwargs)
            if member == "b":
                renewed.set()
        with (patch("cordate.network.node.HEARTBEAT_CONCURRENCY", 2),
              patch.object(a, "rpc", side_effect=delayed), patch.object(a, "_record_liveness", side_effect=notice)):
            probing = asyncio.create_task(a.probe())
            try:
                await asyncio.wait_for(asyncio.gather(renewed.wait(), slow.wait()), 2)
                self.assertEqual(origin + 29, a._last_seen["b"])
                now[0] = origin + 31
                await a.expire_leases(["b"])
            finally:
                release.set()
                await probing
        self.assertEqual(2, maximum)
        self.assertFalse(a.state._control()["executions"]["healthy"].get("fenced", False))

    async def test_periodic_probe_rotates_unreachable_retries_without_fencing_healthy_replica(self):
        from cordate.network.node import HEARTBEAT_CONCURRENCY

        a = await self.add("a")
        z = await self.add("z", a)
        grant = {"kind": "admit", "node_id": "z", "role_id": "researcher", "owner": "local",
                 "execution_id": "healthy", "instance_id": "slot", "tokens_reservation": 10,
                 "model_admission": {"model": "test-model", "source": "test-controller", "selection": "registered_host"}}
        self.assertEqual("committed", (await z.state.submit_control_change(grant))["status"])

        view = a.committer.view()
        waves = 4
        unavailable = [f"lab-{i:03}" for i in range(waves * HEARTBEAT_CONCURRENCY)]
        for i, name in enumerate(unavailable):
            key = f"{i:064x}"
            contact = {**a.contacts["a"], "endpoint_id": key, "public_key": key}
            view["members"][name] = {"public_key": key, "contact": contact}
        for node in (a, z):
            node.store.put_shared("network_view", view)
            node._refresh_contacts(node.membership_snapshot())
        a._unavailable.update(unavailable)
        start = a._last_seen["z"]
        now = start
        a._clock = lambda: now
        requests, retries = [], []
        simulate_timeout = True
        rpc = a.rpc

        async def status(member, method, payload):
            nonlocal now
            if method != "status" or member == "a":
                return await rpc(member, method, payload)
            requests.append(member)
            if member == "z":
                return await rpc(member, method, payload)
            retries.append(member)
            if simulate_timeout and len(retries) % HEARTBEAT_CONCURRENCY == 1:
                now += 8  # One ordinary transport timeout per concurrent wave.
            await asyncio.sleep(0)
            raise ResearchError("peer_unreachable", "Timed out in the test partition")

        with patch.object(a, "rpc", side_effect=status):
            for wave in range(waves):
                self.assertTrue(await a.probe(limit_replica_retries=True))
                self.assertEqual("z", requests[wave * (HEARTBEAT_CONCURRENCY + 1)])
                self.assertEqual((wave + 1) * HEARTBEAT_CONCURRENCY, len(retries))
                page = slice(wave * HEARTBEAT_CONCURRENCY, (wave + 1) * HEARTBEAT_CONCURRENCY)
                self.assertCountEqual(unavailable[page], retries[page])
                self.assertEqual(start + wave * 8, a._last_seen["z"])
                self.assertFalse(a.state._control()["executions"]["healthy"].get("fenced", False))

            # A signed inbound request restores ordinary probe priority without
            # itself renewing a lease or waiting for another offline rotation.
            a._unavailable.add("z")
            await z.rpc("a", "status", {"summary_only": True})
            self.assertNotIn("z", a._unavailable)
            self.assertEqual(start + (waves - 1) * 8, a._last_seen["z"])
            requests.clear()
            retries.clear()
            self.assertTrue(await a.probe(limit_replica_retries=True))
            self.assertEqual("z", requests[0])
            self.assertCountEqual(unavailable[:HEARTBEAT_CONCURRENCY], retries)

            simulate_timeout = False
            retries.clear()
            self.assertTrue(await a.probe())
            self.assertCountEqual(unavailable, retries)

    async def test_directory_page_from_an_old_view_is_discarded_during_join(self):
        a = await self.add("a")
        b = await self.add("b", a)
        a.local_profile = lambda: {"display_name": "Before"}
        rpc = b.rpc
        captured = asyncio.Event()
        resume = asyncio.Event()
        async def delayed(peer, method, payload):
            reply = await rpc(peer, method, payload)
            if method == "directory_page":
                captured.set()
                await resume.wait()
            return reply
        with patch("cordate.network.node.DIRECTORY_INLINE_BYTES", 1), patch.object(b, "rpc", side_effect=delayed):
            probing = asyncio.create_task(b.probe())
            try:
                await asyncio.wait_for(captured.wait(), 3)
                c = await self.add("c", a)
                c.local_uid = "4" * 32
                c.local_profile = lambda: {"display_name": "During join"}
                await a.probe()
            finally:
                resume.set()
            self.assertTrue(await probing)
            self.assertIsNone(b._directory_digest)
            self.assertTrue(await b.probe())
            self.assertEqual(c.local_uid, b.member_uids()["c"])
            self.assertEqual(c.local_profile(), b.member_profiles()["c"])
            self.assertEqual(a._head_summary(), b._head_summary())

    async def test_directory_rebuilds_only_edited_or_expired_pages(self):
        from cordate.util import canonical_json

        a = await self.add("a")
        view = a.committer.view()
        for i in range(300):
            view["members"][f"lab-{i:03}"] = {**view["members"]["a"], "public_key": f"{i:064x}"}
        a.store.put_shared("network_view", view)
        membership = a._membership.read()
        first, second = "lab-010", "lab-250"
        keys = {name: view["members"][name]["public_key"] for name in (first, second)}
        now = a._boot_time + 60
        a._clock = lambda: now
        for name, seen in ((first, now - 10), (second, now)):
            a._record_liveness(name, keys[name], True, persist=False, observed=(seen, time.time()))
        before = a._directory_snapshot(membership, {})
        self.assertEqual(3, len(before.pages))
        self.assertEqual(len(canonical_json(before.contents).encode()), before.size)
        with patch.object(a, "_member_profiles", wraps=a._member_profiles) as reads:
            a._remember_peers([(second, keys[second], "2" * 32, {"display_name": "实验室"})])
            changed = a._directory_snapshot(membership, {})
            self.assertEqual(1, reads.call_count)
            self.assertEqual(128, len(reads.call_args.args[0]))
            self.assertIs(before.pages[0], changed.pages[0])
            self.assertIs(before.pages[2], changed.pages[2])
            self.assertNotEqual(before.digest, changed.digest)
            self.assertIsNone(before.page(1)["member_uids"][second])
            self.assertEqual("实验室", changed.page(1)["member_profiles"][second]["display_name"])
            self.assertEqual(len(canonical_json(changed.contents).encode()), changed.size)
            now += 6
            expired = a._directory_snapshot(membership, {})
            self.assertEqual(2, reads.call_count)
            self.assertEqual("suspect", expired.page(0)["presence"][first])
            self.assertIs(changed.pages[1], expired.pages[1])
            self.assertEqual("online", expired.page(1)["presence"][second])
            self.assertIs(expired, a._directory_snapshot(membership, {}))

    async def test_single_profile_change_on_multi_page_directory_transfers_only_that_page(self):
        from cordate.util import canonical_json

        a = await self.add("a")
        b = await self.add("b", a)
        small = await b.rpc("a", "status", {"probe": True, "directory_paging": True})
        self.assertEqual({"a", "b"}, set(small["presence"]))
        self.assertNotIn("directory_pages", small)
        # Real signing and client reconciliation with a synthetic, stable 513-member view.
        view = a.committer.view()
        for i in range(511):
            name = f"lab-{i:03}"
            public_key = f"{i:064x}"
            contact = {**view["members"]["a"]["contact"], "endpoint_id": public_key, "public_key": public_key}
            view["members"][name] = {"public_key": public_key, "contact": contact}
            a.peer_profiles[name] = {"display_name": name, "description": "x" * 256}
            a._profile_keys[name] = public_key
        for node in (a, b):
            node.store.put_shared("network_view", view)
            node._clock = lambda node=node: node._boot_time + 1

        self.assertTrue(await b.probe())
        self.assertTrue(await b.probe())
        self.assertIsNotNone(b._directory_digest)
        previous = b._directory_digest
        member = "lab-249"
        current_key = view["members"][member]["public_key"]
        a._remember_peers([(member, current_key, None, {"display_name": "Updated", "description": "x" * 256})])

        received = []
        request = b.transport.request

        async def observe(contact, envelope, timeout=None):
            reply = await request(contact, envelope, timeout=timeout)
            received.append((envelope["body"]["method"], envelope["body"]["payload"], len(canonical_json(reply).encode())))
            return reply

        with patch.object(b.transport, "request", side_effect=observe):
            self.assertTrue(await b.probe())
            self.assertEqual("Updated", b.peer_profiles[member]["display_name"])
            self.assertEqual(a._heartbeat_directory.digest, b._directory_digest)
            modern = list(received)
            received.clear()
            legacy = await b.rpc("a", "status", {"probe": True, "directory_digest": previous})
            self.assertEqual(513, len(legacy["presence"]))
            self.assertNotIn("directory_pages", legacy)
            old_size = received[0][2]
            received.clear()
            self.assertTrue(await b.probe())
            self.assertEqual(["status"], [method for method, _, _ in received])
            self.assertLess(received[0][2], 1024)
        self.assertEqual(["status", "directory_page"], [method for method, _, _ in modern])
        self.assertEqual(1, modern[1][1]["page"])
        self.assertLess(3 * sum(size for _, _, size in modern), old_size)

    async def test_join_during_directory_transfer_keeps_unchanged_page_and_progress(self):
        a = await self.add("a")
        b = await self.add("b", a)
        a.local_profile = lambda: {"display_name": "Original arbiter"}
        downloaded, resume = asyncio.Event(), asyncio.Event()
        pages = []
        rpc = b.rpc

        async def delayed(peer, method, payload):
            reply = await rpc(peer, method, payload)
            if method == "directory_page":
                pages.append(payload["page"])
                downloaded.set()
                await resume.wait()
            return reply

        with (patch("cordate.network.directory.DIRECTORY_PAGE_MEMBERS", 1),
              patch("cordate.network.node.DIRECTORY_PAGES_PER_PROBE", 1),
              patch("cordate.network.node.DIRECTORY_INLINE_BYTES", 1),
              patch.object(b, "rpc", side_effect=delayed)):
            probing = asyncio.create_task(b.probe())
            try:
                await asyncio.wait_for(downloaded.wait(), 3)
                await self.add("c", a)
            finally:
                resume.set()
                await probing
            self.assertIn(0, b._page_digests)
            self.assertIsNone(b._directory_digest)
            self.assertEqual("online", b.presence()["a"])
            for extra in ("d", "e"):
                await self.add(extra, a)
                self.assertTrue(await b.probe())
            self.assertEqual([0, 1, 2], pages)
            self.assertTrue(await b.probe())
            self.assertTrue(await b.probe())
            self.assertIsNotNone(b._directory_digest)
            self.assertEqual([0, 1, 2, 3, 4], pages)

    async def test_heartbeat_directory_expires_and_renewals_refresh_presence(self):
        a = await self.add("a")
        b = await self.add("b", a)
        a._clock = lambda: a._boot_time + 1
        await a.probe()
        async def inspect(known=None):
            return await b.rpc("a", "status", {"probe": True, "directory_digest": known})
        first = await inspect()
        self.assertEqual("online", first["presence"]["b"])
        self.assertNotIn("presence", await inspect(first["directory_digest"]))
        a._clock = lambda: a._boot_time + 16
        suspect = await inspect(first["directory_digest"])
        self.assertEqual("suspect", suspect["presence"]["b"])
        a._clock = lambda: a._boot_time + 31
        offline = await inspect(suspect["directory_digest"])
        self.assertEqual("offline", offline["presence"]["b"])
        await a.probe()
        self.assertEqual("online", (await inspect(offline["directory_digest"]))["presence"]["b"])
        b.local_uid = "b" * 32
        b.local_profile = lambda: {"display_name": "Updated replica"}
        await a.probe()
        changed = await inspect(first["directory_digest"])
        self.assertEqual(b.local_uid, changed["member_uids"]["b"])
        self.assertEqual(b.local_profile(), changed["member_profiles"]["b"])

    async def test_reused_member_id_does_not_inherit_profile_uid_or_liveness(self):
        a = await self.add("a")
        b = await self.add("b", a)
        c = await self.add("c", a)
        a._clock = lambda: a._boot_time + 2
        c.local_uid = "1" * 32
        c.local_profile = lambda: {"display_name": "Former"}
        await a.probe()
        await b.probe()
        self.assertEqual("online", a.presence()["c"])
        await c.leave()
        await c.close()
        self.nodes.remove(c)
        c.store.close()
        self.stores.remove(c.store)
        root = Path(self.tmp.name) / "c"
        root.rename(root.with_name("old-c"))
        replacement = await self.add("c", a)
        self.assertNotEqual(c.key.public, replacement.key.public)
        self.assertEqual({}, a.member_profiles()["c"])
        self.assertIsNone(a.member_uids()["c"])
        self.assertEqual("syncing", a.presence()["c"])
        self.assertEqual("unknown", b.presence()["c"])
        replacement.local_uid = "2" * 32
        replacement.local_profile = lambda: {"display_name": "Replacement"}
        await a.probe()
        await b.probe()
        self.assertEqual(replacement.local_uid, b.member_uids()["c"])
        self.assertEqual(replacement.local_profile(), b.member_profiles()["c"])
        self.assertNotIn(c.key.public,b.peer_uids)
        self.assertEqual(c.local_uid,b.store.get_local("peer_uids",c.key.public))

    async def test_paged_directory_resumes_fairly_and_reuses_unchanged_pages(self):
        a = await self.add("a")
        b = await self.add("b", a)
        c = await self.add("c", a)
        c.local_uid = "c" * 32
        c.local_profile = lambda: {"display_name": "Third"}
        await a.probe()
        a.local_profile = lambda: {"display_name": "First"}
        pages = []
        rpc = b.rpc
        async def changing(peer, method, payload):
            if method == "directory_page":
                pages.append(payload["page"])
                if len(pages) == 1:
                    raise ResearchError("peer_unreachable", "Interrupted page")
                if len(pages) == 4:
                    a.local_profile = lambda: {"display_name": "During transfer"}
            return await rpc(peer, method, payload)
        with (patch("cordate.network.directory.DIRECTORY_PAGE_MEMBERS", 1),
              patch("cordate.network.node.DIRECTORY_PAGES_PER_PROBE", 1),
              patch("cordate.network.node.DIRECTORY_INLINE_BYTES", 1),
              patch.object(b, "rpc", side_effect=changing)):
            self.assertTrue(await b.probe())
            self.assertIsNone(b._directory_digest)
            self.assertEqual("committed", (await self.write(b, "during directory transfer"))["status"])
            for _ in range(3):
                self.assertTrue(await b.probe())
            self.assertEqual([0, 1, 2, 0], pages)
            self.assertEqual(c.local_uid, b.member_uids()["c"])
            self.assertEqual(c.local_profile(), b.member_profiles()["c"])
            self.assertTrue(await b.probe())
            self.assertIsNotNone(b._directory_digest)
            self.assertEqual(a.local_profile(), b.member_profiles()["a"])
            self.assertEqual(4, len(pages))
            a.local_profile = lambda: {"display_name": "Latest"}
            self.assertTrue(await b.probe())
            self.assertEqual([0, 1, 2, 0, 0], pages)
            self.assertEqual(a.local_profile(), b.member_profiles()["a"])
            a.local_profile = lambda: {}
            self.assertTrue(await b.probe())
            self.assertEqual({}, b.member_profiles()["a"])
            self.assertIsNone(b.store.get_local("peer_profiles", "a"))
            self.assertEqual(c.local_profile(), b.member_profiles()["c"])
            self.assertEqual(a._head_summary(), b._head_summary())

    async def test_cancelled_heartbeat_drains_inflight_probes(self):
        a = await self.add("a")
        for member in ("b", "c", "d"):
            await self.add(member, a)
        started, hold = asyncio.Event(), asyncio.Event()
        active = set()
        rpc = a.rpc
        async def wait_for_peer(member, method, payload):
            if method != "status" or member == "a":
                return await rpc(member, method, payload)
            active.add(member)
            if len(active) == 2:
                started.set()
            try:
                await hold.wait()
            finally:
                active.remove(member)
        with patch("cordate.network.node.HEARTBEAT_CONCURRENCY", 2), patch.object(a, "rpc", side_effect=wait_for_peer):
            probing = asyncio.create_task(a.probe())
            try:
                await asyncio.wait_for(started.wait(), 2)
            finally:
                probing.cancel()
                await asyncio.gather(probing, return_exceptions=True)
        self.assertTrue(probing.cancelled())
        self.assertFalse(active)
        self.assertTrue(await a.probe())

    async def test_partition_probe_bounds_member_reads_and_discards_reused_cursors(self):
        from cordate.network.directory import Membership
        from cordate.network.node import OFFLINE_PEERS_PER_PROBE
        from cordate.network.node import _DraftCursor
        from unittest.mock import AsyncMock
        def enable(config):
            config.states["discussion"]["offline_append"] = True
        a = await self.add("a",mutate=enable)
        b = await self.add("b",a,mutate=enable)
        members = {name:{"public_key":name} for name in ["a","b",*(f"node-{i:05d}" for i in range(10000))]}
        members["a"], members["b"] = {"public_key":a.key.public}, {"public_key":b.key.public}
        old = Membership({"members":members},"old")
        current = Membership({"members":{**members, "node-00000":{"public_key":"new"}}},"current")
        class Counted(tuple):
            reads = 0
            def __getitem__(self,index):
                if isinstance(index,slice):
                    raise AssertionError("A probe must not copy the directory")
                self.reads += 1
                return super().__getitem__(index)
            def __iter__(self):
                raise AssertionError("A probe must not scan the directory")
        ordered = Counted(current.ordered_members)
        current.__dict__["ordered_members"] = ordered
        b._draft_view_digest = old.digest
        b._draft_cursors = {("node-00000","notes"):_DraftCursor("node-00000",100,None),("gone","notes"):_DraftCursor("gone",2,None),
                            ("node-00001","notes"):_DraftCursor("node-00001",71,None)}
        call = AsyncMock(return_value={"operations":[], "next":0})
        with patch.object(b,"rpc",call), patch.object(b,"membership_snapshot",return_value=current):
            await b.pull_authored_appends(current)
        self.assertEqual(OFFLINE_PEERS_PER_PROBE,call.await_count)
        offsets = {item.args[0]:item.args[2]["after"] for item in call.await_args_list}
        self.assertEqual(0,offsets["node-00000"])
        self.assertEqual(71,offsets["node-00001"])
        self.assertLess(ordered.reads,32)
        self.assertEqual({},b._draft_cursors)

    async def test_partition_rotates_peers_and_drains_backlog_in_order(self):
        def enable(config):
            config.states["discussion"]["offline_append"] = True
        a=await self.add("a",mutate=enable)
        b=await self.add("b",a,mutate=enable)
        seen=[]
        async def empty(peer, method, payload):
            seen.append(peer)
            return {"operations":[], "next":0}
        from cordate.network.directory import Membership
        peers=["node-"+str(i).zfill(2) for i in range(19)]
        members = {k:{"public_key":k} for k in peers}
        members.update(a={"public_key":a.key.public},b={"public_key":b.key.public})
        membership=Membership({"members":members},"fixture")
        with patch.object(b, "rpc", side_effect=empty), patch.object(b,"membership_snapshot",return_value=membership):
            for _ in range(3):
                await b.pull_authored_appends(membership)
        self.assertEqual(set(peers), set(seen))
        self.assertEqual(24, len(seen))
        a.transport.blocked.add(b.key.public)
        for i in range(40):
            receipt=await self.write(b,str(i),"draft-"+str(i))
            self.assertEqual("saved_locally",receipt["status"])
        a.transport.blocked.clear()
        self.assertTrue(await b.probe())
        self.assertEqual(8, b.status()["pending_sync"])
        self.assertTrue(await b.probe())
        self.assertEqual(0,b.status()["pending_sync"])
        self.assertEqual(a._head_summary(),b._head_summary())
        self.assertEqual(40,len(a.store.list_records("discussion")))

    async def test_writes_during_first_checkpoint_only_transfer_the_tail(self):
        a = await self.add("a")
        install = NetworkNode._install_manifest
        principal = Principal("test-project","a","researcher","writer")
        ref = a.state.import_content(b"created during the transfer", "text/plain", principal)
        async def concurrent_write(joiner, source, manifest):
            self.assertFalse(a.committer.lock.locked(), "checkpoint download is blocking all shared commits")
            result = await a.state.call("append", {"material":"discussion", "entry":{
                "domain":{"contribution":"during join"}, "content_ref":ref}}, principal, "during-join")
            self.assertEqual("committed", result["status"])
            for i in range(72):
                self.assertEqual("committed", (await self.write(a,str(i),f"concurrent-{i}"))["status"])
            await install(joiner, source, manifest)
        with patch.object(NetworkNode, "_install_manifest", concurrent_write), patch.object(
            a.store, "export_checkpoint", wraps=a.store.export_checkpoint
        ) as export, patch.object(a, "_journal_page", wraps=a._journal_page) as journal:
            b = await self.add("b", a)
        self.assertEqual(1, export.call_count)
        self.assertEqual(3, journal.call_count)
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(a.store.operation("during-join"), b.store.operation("during-join"))
        self.assertEqual(b"created during the transfer", (b.store.content_dir/ref["sha256"]).read_bytes())

    async def test_checkpoint_checks_repeated_attachment_once_and_clears_only_settled_drafts(self):
        def enable(config):
            config.states["discussion"]["offline_append"] = True
        a = await self.add("a",mutate=enable)
        b = await self.add("b",a,mutate=enable)
        principal = Principal("test-project","a","researcher","uploader")
        ref = a.state.import_content(b"shared measurement","text/plain",principal)
        for i in range(3):
            receipt = await a.state.call("append", {"material":"discussion", "entry":{
                "domain":{"contribution":str(i)}, "content_ref":ref}}, principal, f"file-{i}")
            self.assertEqual("committed",receipt["status"])
        a.transport.blocked.add(b.key.public)
        self.assertEqual("saved_locally",(await self.write(b,"pending","pending"))["status"])
        self.assertEqual("saved_locally",(await self.write(b,"relayed","relayed"))["status"])
        relayed=b.store.operation("relayed")["command"]
        receipt = await a.committer.submit(relayed,"relayed")
        self.assertEqual("committed",receipt["status"])
        a.transport.blocked.clear()
        import sqlite3
        apply = b._apply_checkpoint
        async def apply_without_body_scan(source,manifest,staging,**options):
            def authorize(action,table,column,database,origin):
                if action == sqlite3.SQLITE_READ and table == "records" and column == "body":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            staging.db.set_authorizer(authorize)
            try:
                return await apply(source,manifest,staging,**options)
            finally:
                staging.db.set_authorizer(None)
        with patch.object(b,"_apply_checkpoint",side_effect=apply_without_body_scan), patch.object(
                b.state,"_content_exists",wraps=b.state._content_exists) as checks:
            await b._install_manifest("a",await a._checkpoint_manifest())
        self.assertEqual(1,checks.call_count)
        self.assertEqual({"pending"},set(b.store.list_local("network_outbox")))
        self.assertEqual(receipt,b.store.operation("relayed")["receipt"])

    async def test_join_with_a_nonshrinking_gap_finishes_at_a_fixed_boundary(self):
        a = await self.add("a")
        admit = a._admit_member
        async def active_project(sender, public, payload):
            if payload.get("ready_proof"):
                await self.write(a, "another write before admission")
            return await admit(sender, public, payload)
        with patch.object(a,"_admit_member",side_effect=active_project), patch.object(
            a,"_push_join_checkpoint",wraps=a._push_join_checkpoint
        ) as fixed:
            b=await self.add("b",a)
        fixed.assert_awaited_once()
        self.assertEqual(a._head_summary(),b._head_summary())
        self.assertEqual(2,len(b.store.list_records("discussion")))

    async def test_join_cutover_uses_pages_when_writes_outpace_the_first_replay(self):
        a=await self.add("a")
        admit=a._admit_member
        async def fast_writer(sender, public, payload):
            if payload.get("ready_proof"):
                for _ in range(40):
                    await self.write(a,"concurrent")
            return await admit(sender,public,payload)
        with patch.object(a,"_admit_member",side_effect=fast_writer), patch.object(
                a.store,"export_checkpoint",wraps=a.store.export_checkpoint) as exported, patch.object(
                a,"_push_join_checkpoint",wraps=a._push_join_checkpoint) as cutover:
            b=await self.add("b",a)
        self.assertEqual(1,exported.call_count)
        self.assertEqual([32,16],[len(c.kwargs["decisions"]) for c in cutover.await_args_list])
        self.assertEqual(80,len(b.store.list_records("discussion")))
        self.assertEqual(a._head_summary(),b._head_summary())

    async def test_caught_up_synchronization_does_not_decode_or_walk_unchanged_membership(self):
        a = await self.add("a")
        b = await self.add("b", a)
        await b.probe()
        with (patch.object(b.store, "get_shared", wraps=b.store.get_shared) as reads,
              patch.object(b, "_load_contacts", wraps=b._load_contacts) as scans):
            # A fresh status confirmation still runs each time.
            with patch.object(b, "rpc", wraps=b.rpc) as requests:
                for _ in range(8):
                    await b.synchronize()
        scans.assert_not_called()
        self.assertEqual(8, sum(c.args[1] == "status" for c in requests.await_args_list))
        self.assertEqual(0, sum(c.args[0] == "network_view" for c in reads.call_args_list))
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_concurrent_receipts_reuse_one_catchup_without_ignoring_a_later_write(self):
        a = await self.add("a", mode="centralized")
        b = await self.add("b", a, mode="centralized")
        sync = b.synchronize
        arrived = 0
        all_waiting = asyncio.Event()
        async def together(**kwargs):
            nonlocal arrived
            arrived += 1
            if arrived == 8:
                all_waiting.set()
            await asyncio.wait_for(all_waiting.wait(), 5)
            return await sync(**kwargs)
        with patch.object(a, "replicate"), patch.object(b, "rpc", wraps=b.rpc) as requests:
            with patch.object(b, "synchronize", side_effect=together):
                receipts = await asyncio.gather(*(self.write(b, str(i), f"batch-{i}") for i in range(8)))
            self.assertEqual(8, arrived)
            self.assertEqual(1, sum(c.args[1] == "status" for c in requests.await_args_list))
            for i, receipt in enumerate(receipts):
                self.assertEqual("committed", receipt["status"])
                self.assertEqual(receipt, b.store.operation_receipt(f"batch-{i}"))
            self.assertTrue(await b.probe())
            before = sum(c.args[1] == "status" for c in requests.await_args_list)
            last = await self.write(b, "later", "separate")
            self.assertEqual("committed", last["status"])
            self.assertEqual(before + 1, sum(c.args[1] == "status" for c in requests.await_args_list))
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(9, len(b.store.list_records("discussion")))

    async def test_receipt_committed_after_first_status_waits_for_its_own_log_boundary(self):
        a = await self.add("a")
        b = await self.add("b", a)
        first_status, second_commit = asyncio.Event(), asyncio.Event()
        status_heads = []
        rpc = b.rpc

        async def hold_first_status(member, method, payload):
            reply = await rpc(member, method, payload)
            if method == "status":
                status_heads.append(reply["head"]["position"])
                if len(status_heads) == 1:
                    first_status.set()
                    await asyncio.wait_for(second_commit.wait(), 4)
            if method == "submit" and payload["operation_id"] == "after-boundary":
                second_commit.set()
            return reply

        with patch.object(a, "replicate"), patch.object(b, "rpc", side_effect=hold_first_status):
            first = asyncio.create_task(self.write(b, "first", "before-boundary"))
            try:
                await asyncio.wait_for(first_status.wait(), 4)
                later = await self.write(b, "later", "after-boundary")
                self.assertEqual("committed", later["status"])
                self.assertEqual(later, b.store.operation_receipt("after-boundary"))
                self.assertEqual("committed", (await first)["status"])
            finally:
                second_commit.set()
                await asyncio.gather(first, return_exceptions=True)
        self.assertEqual([a._head_summary()["position"] - 1, a._head_summary()["position"]], status_heads)
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_old_route_failure_cannot_suppress_the_next_push_to_a_reconnected_member(self):
        a = await self.add("a")
        b = await self.add("b", a)
        entered, release = asyncio.Event(), asyncio.Event()
        request = a.transport.request
        async def slow_old_route(contact, message, timeout=None):
            if (message["body"]["method"] == "decision"
                    and message["body"]["payload"]["decision"]["candidate"]["body"]["operation_id"] == "old-route"):
                entered.set()
                await release.wait()
                raise ResearchError("peer_unreachable", "old connection closed")
            return await request(contact, message, timeout=timeout)
        new_route = {**b.transport.contact(), "addresses":["memory:reconnected"]}
        with patch.object(a.transport, "request", side_effect=slow_old_route):
            old_push = asyncio.create_task(self.write(a, "first", "old-route"))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                a._unavailable.add("b")
                with patch.object(b.transport, "contact", return_value=new_route):
                    self.assertTrue(await b.probe())
                    self.assertEqual(new_route, a.contacts["b"])
                    self.assertNotIn("b", a._unavailable)
                    release.set()
                    await old_push
                    self.assertNotIn("b", a._unavailable)
                    receipt = await self.write(a, "next", "new-route")
                    self.assertEqual(receipt, b.store.operation_receipt("new-route"))
            finally:
                release.set()
                await asyncio.gather(old_push, return_exceptions=True)

    async def test_repeated_decisions_keep_known_contacts_without_rewriting_them(self):
        a = await self.add("a", mode="centralized")
        b = await self.add("b", a, mode="centralized")
        with patch.object(b.store, "put_local", wraps=b.store.put_local) as writes:
            await self.write(a, "centralized replication")
            await b.synchronize()
            await b.probe()
        self.assertEqual([], [c for c in writes.call_args_list if c.args[0]=="network_contacts"])
        view = b.committer.view()
        view["members"]["a"]["public_key"] = "new-admitted-key"
        view["members"]["a"]["contact"] = {"public_key":"new-admitted-key"}
        b._load_contacts(view)
        self.assertEqual(view["members"]["a"]["contact"], b.store.get_local("network_contacts","a"))

    async def test_node_private_is_local_across_instances_checkpoint_and_rejoin(self):
        def configure(config):
            config.states["lab_book"]={"name":"本节点日志","kind":"list","scope":"node_private",
                                       "domain_fields":{"text":{"type":"string","required":True}}}
            config.states["public_refs"]={"name":"shared","kind":"list","scope":"shared",
                                          "domain_fields":{"target":{"type":"record_ref","required":True}}}
            role=config.characters["researcher"]["permissions"]
            for mat in ("lab_book","public_refs"):
                role["read"][mat]={"records":"all"}
                role["write"][mat]={"records":"all","actions":["append"]}
        a=await self.add("a",mutate=configure)
        writer=Principal("test-project","a","researcher","writer")
        reader=Principal("test-project","a","researcher","reader")
        answer=await a.state.call("append",{"material":"lab_book","entry":{"domain":{"text":"private evidence"}}},writer)
        self.assertEqual("committed",answer["status"],answer)
        ref={"material":"lab_book","id":answer["result"]["record_ids"][0]}
        self.assertEqual("private evidence",(await a.state.call("get",ref,reader))["record"]["domain"]["text"])
        denied=await a.state.call("append",{"material":"public_refs","entry":{"domain":{"target":ref}}},writer)
        self.assertEqual("private_reference",denied["error"]["code"])
        for identity in (Principal("test-project","b","researcher","other"),
                         Principal("test-project","a","operator",kind="user",admin=True)):
            with self.assertRaises(ResearchError):
                await a.state.call("get",ref,identity)
        with self.assertRaises(ResearchError):
            await a.state.call("query",{"material":"lab_book"},Principal("test-project","a","unassigned","i"))
        b=await self.add("b",a,mutate=configure)
        other=Principal("test-project","b","researcher","reader-b")
        self.assertEqual([], (await b.state.call("query",{"material":"lab_book"},other))["items"])
        self.assertNotIn("private evidence",json.dumps(a.store.snapshot()))
        self.assertIsNone(b.store.operation(answer["operation_id"]))
        second=await b.state.call("append",{"material":"lab_book","entry":{"domain":{"text":"on B"}}},other)
        self.assertEqual("committed",second["status"])
        self.assertEqual(1,len((await a.state.call("query",{"material":"lab_book"},writer))["items"]))
        b.store.install_snapshot(a.store.snapshot())
        restored = await b.state.call("query", {"material": "lab_book"}, other)
        self.assertEqual(["on B"], [record["domain"]["text"] for record in restored["items"]])
        self.assertIsNotNone(b.store.operation(second["operation_id"]))
        self.assertIsNone(b.store.operation(answer["operation_id"]))

    async def test_trigger_slots_are_global_and_completed_slots_survive_join(self):
        from cordate.state.triggers import slot_key

        def configure(config):
            config.raw["triggers"] = {
                "new_message": {
                    "material": "discussion",
                    "roles": {"researcher": 2, "reviewer": 1},
                }
            }

        a = await self.add("a", mutate=configure)
        written = await self.write(a, "one shared occurrence")
        self.assertEqual("committed", written["status"])
        b = await self.add("b", a, mutate=configure)
        event = next(
            iter((await a.state.control_snapshot())["trigger_events"].values())
        )
        self.assertEqual(
            event, (await b.state.control_snapshot())["trigger_events"][event["id"]]
        )

        def grant(node, name, role="researcher", index=0):
            return {
                "kind": "admit",
                "execution_id": name,
                "instance_id": name + "-instance",
                "node_id": node,
                "role_id": role,
                "owner": "local",
                "model_admission": {
                    "model": "test-model",
                    "source": "test-controller",
                    "selection": "registered_host",
                },
                "task_key": slot_key(event["id"], role, index),
                "task_ref": event["source"],
                "trigger": {"event_id": event["id"], "index": index, "attempt": 0},
                "tokens_reservation": 10,
                "seconds_reservation": 1,
            }

        malformed = await a.state.submit_control_change(
            grant("a", "out-of-range", index=2)
        )
        self.assertEqual("rejected", malformed["status"], malformed)
        self.assertFalse((await a.state.control_snapshot())["claims"])
        self.assertEqual(
            0, (await a.state.control_snapshot())["budget"]["reserved_tokens"]
        )
        first = grant("a", "slot-one")
        self.assertEqual(
            "committed", (await a.state.submit_control_change(first))["status"]
        )
        conflict = await b.state.submit_control_change(grant("b", "duplicate-slot"))
        self.assertEqual("rejected", conflict["status"])
        self.assertEqual(1, len((await a.state.control_snapshot())["claims"]))
        self.assertEqual(
            "committed",
            (await b.state.submit_control_change(grant("b", "slot-two", index=1)))[
                "status"
            ],
        )
        self.assertEqual(
            "committed",
            (
                await b.state.submit_control_change(
                    grant("b", "review-slot", role="reviewer")
                )
            )["status"],
        )
        self.assertEqual(3, len((await a.state.control_snapshot())["claims"]))
        settled = await a.state.submit_control_change(
            {
                "kind": "settle",
                "execution_id": "slot-one",
                "report_seq": 1,
                "usage": {"tokens": 1, "execution_seconds": 0.1},
                "finished": True,
                "release_claim": True,
                "release_slot": True,
            }
        )
        self.assertEqual("committed", settled["status"], settled)
        c = await self.add("c", a, mutate=configure)
        duplicate = await c.state.submit_control_change(grant("c", "after-join"))
        self.assertEqual("rejected", duplicate["status"])
        self.assertEqual(3, len((await c.state.control_snapshot())["executions"]))
        self.assertEqual(2, len((await c.state.control_snapshot())["claims"]))
        self.assertEqual(1, len({state_digest(n.store) for n in self.nodes}))

    async def test_task_result_from_remote_seat_is_replicated_without_rewriting_the_source(self):
        from cordate.state.triggers import slot_key

        def configure(config):
            config.raw["triggers"] = {"review": {
                "material": "tasks", "where": {"status": "pending"}, "roles": {"reviewer": 2},
            }}
            config.task_result_rules = ("review",)
            config.states["tasks"]["status_requirements"] = {}
            role = config.characters["reviewer"]["permissions"]
            role["read"]["tasks"] = {"records": "bound_record"}
            role["write"]["tasks"] = {"records": "bound_record", "actions": ["set_status"]}

        a = await self.add("a", mutate=configure)
        operator = Principal(a.project_id, "a", "operator", kind="operator", admin=True)
        written = await a.state.call("state.append", {
            "material": "tasks", "entry": {"goal": "Check a proof", "task_kind": "research"},
        }, operator)
        self.assertEqual("committed", written["status"], written)
        event, = (await a.state.control_snapshot("trigger_events"))["trigger_events"].values()
        b = await self.add("b", a, mutate=configure)
        slot = {"event_id": event["id"], "index": 1, "attempt": 0}
        admission = await b.state.submit_control_change({
            "kind": "admit", "execution_id": "remote-review", "instance_id": "remote-instance",
            "node_id": "b", "role_id": "reviewer", "owner": "local", "trigger": slot,
            "task_key": slot_key(event["id"], "reviewer", 1), "task_ref": event["source"],
            "model_admission": {"model": "test-model", "source": "test-controller",
                                "selection": "registered_host"},
        })
        self.assertEqual("committed", admission["status"], admission)
        principal = Principal(b.project_id, "b", "reviewer", "remote-instance", execution_id="remote-review")
        args = {**event["source"], "status": "done", "expected_revision": event["source_revision"],
                "reason": "Independent proof check"}
        vote = await b.state.call("state.set_status", args, principal, "remote-vote", task_result=True)
        self.assertEqual("committed", vote["status"], vote)
        self.assertEqual(vote, await b.state.call("state.set_status", args, principal, "remote-vote", task_result=True))
        self.assertEqual(state_digest(a.store), state_digest(b.store))
        for node in (a, b):
            confirmed = (await node.state.control_snapshot("trigger_events"))["trigger_events"][event["id"]]
            self.assertEqual(["reviewer:1"], list(confirmed["results"]))
            self.assertEqual("Independent proof check", confirmed["results"]["reviewer:1"]["reason"])
            source = event["source"]
            self.assertEqual("pending", node.store.get_record(source["material"], source["id"])["status"])

    async def test_offline_author_append_replays_once_and_fires_one_trigger(self):
        def configure(config):
            config.states["discussion"]["offline_append"] = True
            config.raw["triggers"] = {
                "new_message": {"material": "discussion", "roles": {"researcher": 1}}
            }

        a = await self.add("a", mutate=configure)
        b = await self.add("b", a, mutate=configure)
        a.transport.blocked.add(b.key.public)
        self.assertFalse(await b.probe())
        first = await self.write(b, "durable event", op="trigger-unknown")
        self.assertEqual("saved_locally", first["status"])
        reader = Principal("test-project", "b", "researcher", "b-researcher")
        local_page = await b.state.call("query", {"material": "discussion"}, reader)
        self.assertEqual(local_page["locally_saved_indices"], [0])
        self.assertEqual(local_page["items"][0]["id"], first["record_id"])
        self.assertEqual("saved_locally", (await b.state.call(
            "get", {"material": "discussion", "id": first["record_id"]}, reader))["sync_status"])
        signed = b.store.operation("trigger-unknown")["command"]
        b.committer.verify_append(signed)
        self.assertEqual(1, len(b.store.list_local("network_outbox")))
        for node in (a, b):
            self.assertFalse((await node.state.control_snapshot())["trigger_events"])
            self.assertFalse(node.store.list_records("discussion"))
        a.transport.blocked.clear()
        await a.committer.recover()
        for node in (a, b):
            await node.probe()
        repeated = await self.write(b, "durable event", op="trigger-unknown")
        self.assertFalse(b.store.list_local("network_outbox"))
        self.assertEqual("committed", repeated["status"])
        for node in (a, b):
            self.assertEqual(
                1, len((await node.state.control_snapshot())["trigger_events"])
            )
            self.assertEqual(1, len(node.store.list_records("discussion")))

    async def test_slow_draft_attachment_does_not_hold_the_arbiters_ordering_lock(self):
        def enable(config):
            config.states["discussion"]["offline_append"] = True
        a = await self.add("a", mutate=enable)
        b = await self.add("b", a, mutate=enable)
        actor = Principal("test-project", "b", "researcher", "writer")
        ref = b.state.import_content(b"delayed bytes", "text/plain", actor)
        args = {"material":"discussion", "entry":{"domain":{"contribution":"delayed"}, "content_ref":ref}}
        dispatch = b._dispatch
        waiting, release = asyncio.Event(), asyncio.Event()
        async def slow_content(sender, key, method, payload):
            if method == "content_chunk":
                waiting.set()
                await release.wait()
            return await dispatch(sender, key, method, payload)
        with patch.object(b, "_dispatch", side_effect=slow_content):
            writing = asyncio.create_task(b.state.call("append", args, actor, "with-attachment"))
            try:
                await asyncio.wait_for(waiting.wait(), 3)
                self.assertFalse(a.committer.lock.locked())
                self.assertIsNone(a.store.get_local("protocol", "active"))
                plain = await asyncio.wait_for(self.write(a, "independent", "in-between"), 3)
                self.assertEqual("committed", plain["status"])
                self.assertEqual(plain, b.store.operation_receipt("in-between"))
                self.assertIsNone(a.store.operation_receipt("with-attachment"))
            finally:
                release.set()
                await asyncio.gather(writing, return_exceptions=True)
        self.assertEqual("committed", writing.result()["status"])
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_next_round_messages_wait_for_offline_append_confirmation(self):
        from cordate.state.querying import next_round_messages
        def enable(config):
            config.states["user_messages"]["offline_append"] = True
            config.characters["researcher"]["permissions"]["read"]["user_messages"] = {}
        a = await self.add("a",mutate=enable)
        b = await self.add("b",a,mutate=enable)
        target = Principal("test-project","b","researcher","reader")
        operator = Principal("test-project","b","operator",kind="operator",subject_id="ui",admin=True)
        a.transport.blocked.add(b.key.public)
        self.assertFalse(await b.probe())
        domain = {"target_node_id":"b","target_instance_id":"reader","delivery_mode":"next_round",
                  "delivery_state":"saved","content":"work after confirmation"}
        saved = await b.state.call("append",{"material":"user_messages","entry":{"domain":domain}},operator,"send-offline")
        self.assertEqual("saved_locally",saved["status"],saved)
        self.assertEqual({},await next_round_messages(b.state,target))
        a.transport.blocked.clear()
        self.assertTrue(await b.probe())
        rid, = b.store.operation_receipt("send-offline")["result"]["record_ids"]
        selected = await next_round_messages(b.state,target)
        self.assertEqual([rid],list(selected))
        self.assertEqual(domain["content"],selected[rid]["content"])

    async def test_temporarily_missing_draft_content_does_not_hold_later_notes_or_accounting(self):
        def enable(config):
            config.states["discussion"]["offline_append"] = True
        a = await self.add("a", mutate=enable)
        b = await self.add("b", a, mutate=enable)
        grant = {"kind":"admit", "execution_id":"original", "instance_id":"worker", "node_id":"b",
                 "role_id":"researcher", "owner":"local", "tokens_reservation":10,
                 "model_admission":{"model":"test-model","source":"test-controller","selection":"registered_host"}}
        self.assertEqual("committed", (await b.state.submit_control_change(grant))["status"])
        actor = Principal("test-project", "b", "researcher", "writer")
        ref = b.state.import_content(b"local attachment", "text/plain", actor)
        a.transport.blocked.add(b.key.public)
        self.assertFalse(await b.probe())
        args = {"material":"discussion","entry":{"domain":{"contribution":"with attachment"},"content_ref":ref}}
        drafts = [f"attachment-{i:02}" for i in range(34)]
        for op in drafts:
            saved = await b.state.call("append", args, actor, op)
            self.assertEqual("saved_locally", saved["status"])
        self.assertEqual("saved_locally", (await self.write(b, "independent", "plain-note"))["status"])
        bill = {"kind":"settle","execution_id":"original","finished":True,"report_seq":1,
                "usage":{"tokens":7,"execution_seconds":1}, "release_claim":False,"release_slot":False}
        self.assertEqual("saved_locally", (await b.state.submit_control_change(bill, "late-meter"))["status"])
        path = b.store.content_dir / ref["sha256"]
        moved = path.with_name("unavailable-fixture")
        path.rename(moved)
        a.transport.blocked.clear()
        try:
            self.assertTrue(await b.probe(), b.state.blocked_reason)
            self.assertIsNone(a.store.operation_receipt("plain-note"))
            self.assertTrue(await b.probe(), b.state.blocked_reason)
            self.assertEqual("committed", b.store.operation_receipt("plain-note")["status"])
            self.assertEqual("committed", b.store.operation_receipt("late-meter")["status"])
            self.assertEqual(7, a.state._control()["budget"]["used_tokens"])
            self.assertEqual(set(drafts), set(b.store.list_local("network_outbox")))
            self.assertTrue(all(b.store.operation_receipt(op) is None for op in drafts))
            self.assertEqual({(op, "content_not_ready") for op in drafts}, {
                (item["id"], item["last_deferred_code"]) for item in b.store.pending_network_operations(["discussion"])
            })
            self.assertEqual([], b.store.pending_network_operations([]))
        finally:
            moved.rename(path)
        for _ in range(3):
            self.assertTrue(await b.probe())
        self.assertEqual({}, b.store.list_local("network_outbox"))
        self.assertEqual(35, len(a.store.list_records("discussion")))
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertTrue(all(a.store.operation_receipt(op) == b.store.operation_receipt(op) for op in drafts))

    async def test_unattributed_transport_or_sync_failure_still_stops_the_current_outbox_pass(self):
        def enable(config):
            config.states["discussion"]["offline_append"] = True
        a = await self.add("a", mutate=enable)
        b = await self.add("b", a, mutate=enable)
        a.transport.blocked.add(b.key.public)
        self.assertFalse(await b.probe())
        for op in ("first", "second"):
            self.assertEqual("saved_locally", (await self.write(b, op, op))["status"])
        a.transport.blocked.clear()
        rpc = b.rpc
        for code, details in (("peer_unreachable", {"deferred_draft":"first"}),
                              ("content_not_ready", {"deferred_draft":"different"}),
                              ("invalid_signature", None)):
            submitted = []
            async def unavailable(member, method, payload):
                if method == "submit":
                    submitted.append(payload["operation_id"])
                    raise ResearchError(code, "global or unbound failure", details)
                return await rpc(member, method, payload)
            with patch.object(b, "rpc", side_effect=unavailable):
                self.assertFalse(await b.probe())
            self.assertEqual(["first"], submitted)
            self.assertFalse(any("last_deferred_code" in item for item in b.store.pending_network_operations(["discussion"])))
        self.assertTrue(await b.probe())
        self.assertEqual([], b.store.pending_network_operations(["discussion"]))
        self.assertEqual(2, len(a.store.list_records("discussion")))

    async def test_departed_authors_unconfirmed_draft_does_not_stop_its_relay(self):
        def enable(config):
            config.states["discussion"]["offline_append"] = True
        a = await self.add("a", mutate=enable)
        b = await self.add("b", a, mutate=enable)
        c = await self.add("c", a, mutate=enable)
        a.transport.blocked.update({b.key.public, c.key.public})
        self.assertFalse(await b.probe())
        self.assertEqual("saved_locally", (await self.write(b, "from author", "authored"))["status"])
        self.assertFalse(await c.probe())
        self.assertIn("authored", c.store.list_local("network_outbox"))
        self.assertEqual("saved_locally", (await self.write(c, "independent", "relay-note"))["status"])
        a.transport.blocked.remove(b.key.public)
        self.assertEqual("committed", (await b.leave())["status"])
        a.transport.blocked.clear()
        self.assertTrue(await c.probe(), c.state.blocked_reason)
        self.assertNotIn("b", c.membership_snapshot().view["members"])
        self.assertEqual("committed", c.store.operation_receipt("relay-note")["status"])
        self.assertIsNone(c.store.operation_receipt("authored"))
        self.assertIsNone(a.store.operation_receipt("authored"))
        self.assertEqual({"authored"}, set(c.store.list_local("network_outbox")))
        queued, = c.store.pending_network_operations(c.state.readable_materials())
        self.assertEqual("invalid_author_proof", queued["last_deferred_code"])
        self.assertEqual(b.store.operation("authored")["command"], queued["command"])
        self.assertEqual(a._head_summary(), c._head_summary())

    async def test_partition_peers_share_signed_notes_and_relay_after_author_leaves(self):
        def configure(config):
            config.states["discussion"]["offline_append"] = True

        a = await self.add("a", mutate=configure)
        b = await self.add("b", a, mutate=configure)
        c = await self.add("c", a, mutate=configure)
        a.transport.blocked.update({b.key.public, c.key.public})
        self.assertFalse(await b.probe())
        saved = await self.write(b, "peer-copied note", "peer-note")
        self.assertEqual("saved_locally", saved["status"])
        self.assertFalse(await c.probe())
        reader = Principal("test-project", "c", "researcher", "c-worker")
        note = await c.state.call("get", {"material": "discussion", "id": saved["record_id"]}, reader)
        self.assertEqual(note["sync_status"], "saved_locally")
        source = b.store.operation("peer-note")["command"]
        self.assertEqual(source, c.store.operation("peer-note")["command"])
        self.assertFalse(a.store.list_records("discussion"))
        await b.close()
        a.transport.blocked.remove(c.key.public)
        self.assertTrue(await c.probe(), c.status())
        self.assertEqual(a.store.operation("peer-note")["command"], source)
        self.assertEqual(a.store.operation("peer-note")["receipt"]["status"], "committed")
        self.assertEqual(len(a.store.list_records("discussion")), 1)

    async def test_partition_fences_old_grant_and_accounts_actual_late_usage(self):
        def configure(config):
            config.states["discussion"]["offline_append"] = True

        a = await self.add("a", mutate=configure)
        b = await self.add("b", a, mutate=configure)
        await a.probe()
        origin = a._last_seen["b"]
        grant = {"kind": "admit", "execution_id": "old", "instance_id": "old-worker", "node_id": "b",
                 "role_id": "researcher", "owner": "local", "task_key": "one-slot", "tokens_reservation": 10,
                 "model_admission": {"model": "test-model", "source": "test-controller", "selection": "registered_host"}}
        self.assertEqual("committed", (await b.state.submit_control_change(grant))["status"])
        principal = Principal("test-project", "b", "researcher", "old-worker", "old")
        a.transport.blocked.add(b.key.public)
        self.assertFalse(await b.probe())
        a._clock = lambda: origin + 15
        self.assertTrue(await a.probe())
        self.assertEqual("suspect", a.presence()["b"])
        a._clock = lambda: origin + 30
        self.assertTrue(await a.probe())
        self.assertEqual("offline", a.presence()["b"])
        control = a.state._control()
        self.assertTrue(control["executions"]["old"]["fenced"])
        self.assertFalse(control["executions"]["old"]["finished"])
        self.assertEqual(10, control["budget"]["reserved_tokens"])
        self.assertNotIn("one-slot", control["claims"])
        replacement = {**grant, "execution_id": "new", "node_id": "a", "instance_id": "new-worker"}
        self.assertEqual("committed", (await a.state.submit_control_change(replacement))["status"])
        self.assertEqual(2, a.state._control()["executions"]["new"]["grant_version"])
        note = {"material": "discussion", "entry": {"domain": {"contribution": "late proof"}}}
        draft = await b.state.call("append", note, principal, "late-note")
        self.assertEqual("saved_locally", draft["status"])
        usage = {"kind": "settle", "execution_id": "old", "finished": True, "report_seq": 1,
                 "usage": {"tokens": 7, "execution_seconds": 0}, "release_claim": True, "release_slot": True}
        self.assertEqual("saved_locally", (await b.state.submit_control_change(usage, "late-bill"))["status"])
        a.transport.blocked.clear()
        self.assertTrue(await b.probe(), b.status())
        actual = a.state._control()
        self.assertEqual(actual["claims"]["one-slot"]["instance_id"], "new-worker")
        self.assertEqual(actual["budget"]["used_tokens"], 7)
        self.assertEqual(actual["budget"]["reserved_tokens"], 10)
        self.assertEqual(a.store.list_records("discussion")[0]["id"], draft["record_id"])
        command = b.store.operation("late-note")["command"]
        altered = copy.deepcopy(command)
        altered["action"] = "replace"
        with self.assertRaises(ResearchError):
            a.state.evaluate(altered)
        altered.pop("author_proof")
        with self.assertRaisesRegex(ResearchError, "grant"):
            a.state.evaluate(altered)
        self.assertEqual("committed", (await b.state.submit_control_change(usage, "late-bill"))["status"])
        self.assertEqual(7, a.state._control()["budget"]["used_tokens"])

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = {}
        self.nodes = []
        self.stores = []

    async def asyncTearDown(self):
        for node in reversed(self.nodes):
            await node.close()
        for store in self.stores:
            store.close()
        self.tmp.cleanup()

    async def add(
        self, name, source=None, mode="decentralized", real=False, mutate=None, heartbeat_interval=3600
    ):
        root = Path(self.tmp.name) / name
        root.mkdir(exist_ok=True)
        config = make_config(root, name, network=True, mode=mode)
        if mutate:
            mutate(config)
        store = SQLiteStore(root / "state.sqlite")
        state = StateService(config, store)
        key = SigningKey()
        transport = (
            IrohTransport(
                key.secret,
                {
                    "relay_profile": "disabled",
                    "address_lookup": "disabled",
                    "bind_addr": "127.0.0.1:0",
                },
                timeout=5,
            )
            if real
            else MemoryTransport(key.public, self.registry)
        )
        node = NetworkNode(
            config,
            store,
            state,
            key,
            transport,
            source.join_info(name, key.public) if source else None,
            heartbeat_interval=heartbeat_interval,
        )
        self.nodes.append(node)
        self.stores.append(store)
        await node.start()
        return node

    async def write(self, node, text="hello", op=None):
        principal = Principal(
            "test-project", node.node_id, "researcher", node.node_id + "-researcher"
        )
        return await node.state.call(
            "append",
            {"material": "discussion", "entry": {"domain": {"contribution": text}}},
            principal,
            op,
        )

    async def test_concurrent_partial_corrections_have_one_successor_and_stable_receipts(self):
        def counts(config):
            config.states["discussion"]["domain_fields"]["count"] = {"type":"number","description":"Count of proofs"}
        a = await self.add("a",mutate=counts)
        b = await self.add("b", a,mutate=counts)
        record = await self.write(a, "first", "original-note")
        rid, = record["result"]["record_ids"]
        ref = {"material":"discussion","id":rid}
        owners = [Principal("test-project", n.node_id, "operator", kind="operator", subject_id="editor", admin=True)
                  for n in (a,b)]
        edits = []
        for n, owner in zip((a,b),owners):
            response = await n.state.call("get", {**ref, "include_revision":True}, owner)
            edits.append({**ref,"expected_revision":response["revision"],
                          "patch":{"domain":{"count":10**400+(n is b)}}})
        receipts = await asyncio.gather(*(n.state.call("replace", edit, owner, "edit-"+n.node_id)
                                        for n, owner, edit in zip((a,b),owners,edits)))
        self.assertCountEqual(["committed","rejected"], [r["status"] for r in receipts])
        won = next(r for r in receipts if r["status"] == "committed")
        expected_count = edits[receipts.index(won)]["patch"]["domain"]["count"]
        successor, = won["result"]["record_ids"]
        for n, owner, edit, receipt in zip((a,b), owners, edits, receipts):
            self.assertEqual(receipt, await n.state.call("replace", edit, owner, "edit-"+n.node_id))
            self.assertEqual(receipt, a.store.operation_receipt("edit-"+n.node_id))
            self.assertEqual(receipt, b.store.operation_receipt("edit-"+n.node_id))
            original = n.store.get_record("discussion", rid)
            changed = n.store.get_record("discussion", successor)
            self.assertEqual({"contribution":"first","count":expected_count},changed["domain"])
            self.assertEqual("void", original["record_state"])
            self.assertEqual(successor, original["replaced_by"]["id"])
            self.assertEqual("active", changed["record_state"])
            self.assertEqual(rid, changed["replaces"]["id"])
            self.assertEqual(2, len(n.store.list_records("discussion")))
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_three_members_all_confirm_replicate_and_reject_advances(self):
        a = await self.add("a")
        b = await self.add("b", a)
        c = await self.add("c", a)
        for n in self.nodes:
            self.assertTrue(await n.probe(), n.status())
        before = a.committer.head()["position"]
        result = await self.write(b)
        self.assertEqual(result["status"], "committed", result)
        self.assertEqual(len({state_digest(n.store) for n in self.nodes}), 1)
        self.assertTrue(
            all(len(n.store.list_records("discussion")) == 1 for n in self.nodes)
        )
        principal = Principal("test-project", "c", "researcher", "c-researcher")
        denied = await c.state.call(
            "append",
            {
                "material": "facts",
                "entry": {"domain": {"statement": "unreviewed", "support_refs": []}},
            },
            principal,
        )
        self.assertEqual(denied["status"], "rejected", denied)
        self.assertEqual(a.committer.head()["position"], before + 2)
        again = await self.write(a, "after rejection")
        self.assertEqual(again["status"], "committed", again)
        self.assertEqual(len({n.committer.head()["hash"] for n in self.nodes}), 1)

    async def test_partition_never_removes_member_and_same_candidate_recovers(self):
        a = await self.add("a")
        b = await self.add("b", a)
        c = await self.add("c", a)
        a.transport.blocked.add(c.key.public)
        result = await self.write(a, op="partition-op")
        self.assertEqual(result["status"], "committed", result)
        self.assertTrue(await a.probe())
        self.assertFalse(await c.probe())
        self.assertEqual(set(a.committer.view()["members"]), {"a", "b", "c"})
        self.assertEqual(b.committer.head(), a.committer.head())
        self.assertFalse(c.store.list_records("discussion"))
        a.transport.blocked.clear()
        self.assertTrue(await c.probe())
        self.assertEqual(c.committer.head(), a.committer.head())
        restored = await self.write(a, op="partition-op")
        self.assertEqual(restored, result)
        self.assertTrue(all(len(n.store.list_records("discussion")) == 1 for n in self.nodes))

    async def test_different_candidate_cannot_reuse_locked_position_or_late_yes(self):
        a = await self.add("a")
        b = await self.add("b", a)
        a.transport.blocked.add(b.key.public)
        with patch.object(a.committer, "_distribute", side_effect=ResearchError("interrupted", "test crash after durable vote")):
            self.assertEqual((await self.write(a, op="first"))["status"], "unknown")
        candidate = a.store.get_local("protocol", "active")
        bad = copy.deepcopy(candidate["body"])
        bad["operation_id"] = "another"
        bad["command"]["operation_id"] = "another"
        bad["command_hash"] = digest(bad["command"])
        with self.assertRaises(ResearchError):
            a.committer.prepare(a.key.envelope(bad))
        a.transport.blocked.clear()
        await a.committer.recover()
        await a.probe()
        await b.probe()
        await self.write(a, "second")
        with self.assertRaises(ResearchError):
            a.committer.prepare(candidate)

    async def test_unfinished_preparation_survives_cleanup_and_confirmed_receipt_does_not_need_it(self):
        a = await self.add("a")
        text = '原文有换行\n和引号 "🌱"'
        operation = "prepared-only"
        before = a._head_summary()
        with patch.object(a.committer, "apply_decision", side_effect=RuntimeError("before apply")):
            with self.assertRaisesRegex(RuntimeError, "before apply"):
                await self.write(a, text, operation)
        position = str(before["position"] + 1)
        a.store.discard_applied_preparations(before["position"])
        candidate = a.store.get_local("protocol_candidates", position)
        decision = a.store.get_local("protocol_decisions", position)
        vote = a.store.get_local("protocol_votes", position)
        self.assertEqual(decision["candidate"], candidate)
        self.assertIsNotNone(a.store.get_local("protocol_effects", position))
        # Recovery can start with just the saved position evidence.
        a.store.delete_local("protocol", "active")
        delete = a.store.delete_local

        def interrupted(namespace, key):
            if (namespace, key) == ("network_outbox", operation):
                self.assertIsNone(a.store.get_local("protocol_candidates", position))
                raise RuntimeError("after candidate retirement")
            return delete(namespace, key)

        with patch.object(a.store, "delete_local", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "after candidate retirement"):
                await a.committer.recover()
        self.assertEqual(before, a._head_summary())
        self.assertIsNone(a.store.operation_receipt(operation))
        self.assertEqual(candidate, a.store.get_local("protocol_candidates", position))
        self.assertEqual(vote, a.store.get_local("protocol_votes", position))
        self.assertIsNotNone(a.store.get_local("protocol_effects", position))

        await a.committer.recover()
        self.assertIsNone(a.store.get_local("protocol_effects", position))
        self.assertIsNone(a.store.get_local("protocol_candidates", position))
        self.assertEqual(vote, a.store.get_local("protocol_votes", position))
        self.assertEqual(decision, a.store.get_local("protocol_decisions", position))
        again = await self.write(a, text, operation)
        self.assertEqual("committed", again["status"])
        self.assertEqual(again, a.committer.apply_decision(decision))
        self.assertEqual(1, len(a.store.list_records("discussion")))

    async def test_application_keeps_candidate_evidence_that_is_not_an_exact_duplicate(self):
        a = await self.add("a")
        with patch.object(a.committer, "apply_decision", side_effect=RuntimeError("before apply")):
            with self.assertRaisesRegex(RuntimeError, "before apply"):
                await self.write(a, "previous evidence", "legacy-candidate")
        position = str(a._head_summary()["position"] + 1)
        raw = a.store.get_local_json("protocol_candidates", position)
        with a.store.transaction():
            a.store.db.execute("UPDATE local SET value=? WHERE namespace='protocol_candidates' AND key=?",
                               (" " + raw, position))
        await a.committer.recover()
        self.assertEqual("committed", a.store.operation_receipt("legacy-candidate")["status"])
        self.assertEqual(" " + raw, a.store.get_local_json("protocol_candidates", position))

    async def test_long_gap_uses_multiple_signed_journal_pages(self):
        a = await self.add("a")
        b = await self.add("b", a)
        a.transport.blocked.add(b.key.public)
        for index in range(72):
            await self.write(a, str(index), "entry-" + str(index))
        a.transport.blocked.clear()
        with (patch.object(b, "rpc", wraps=b.rpc) as rpc,
              patch.object(b.committer, "check_certificate", wraps=b.committer.check_certificate) as certificates):
            await b.synchronize()
        methods = [call.args[1] for call in rpc.await_args_list]
        self.assertEqual(3, methods.count("decision_batch"))
        self.assertEqual(72, certificates.call_count)
        self.assertNotIn("checkpoint_manifest", methods)
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(72, len(b.store.list_records("discussion")))

        # A missing journal entry still recovers via a verified checkpoint.
        a.transport.blocked.add(b.key.public)
        a._unavailable.discard("b")
        await self.write(a, "last", "lost-page")
        a.transport.blocked.clear()
        a.store.delete_local("protocol_decisions", str(a.committer.head()["position"]))
        with patch.object(b, "rpc", wraps=b.rpc) as rpc:
            await b.synchronize()
        self.assertIn("checkpoint_manifest", [call.args[1] for call in rpc.await_args_list])
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_journal_yields_between_trigger_decisions_for_status_and_an_ordinary_write(self):
        a = await self.add("a")
        for index in range(11):
            self.assertEqual("committed", (await self.write(a, f"history {index}"))["status"])
        b = await self.add("b", a)
        for node in (a, b):
            node.config.raw["triggers"] = {"history": {"material": "discussion", "roles": {"researcher": 1}}}
        first = b._head_summary()["position"] + 1
        self.enterContext(patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 3))
        with patch.object(a, "replicate"):
            await a.state.ensure_trigger_events()
        target = a._head_summary()["position"]
        operations = [a.store.get_local("protocol_decisions", str(position))["candidate"]["body"]["operation_id"]
                      for position in range(first, target + 1)]
        self.assertEqual(4, len(operations))
        dispatch = b._dispatch
        waiting = None
        observations = {}

        async def status_and_write():
            status = await a.rpc("b", "status", {"summary_only": True})
            observations["status_head"] = status["head"]["position"]
            receipt = await self.write(a, "ordinary while catching up", "during-batched-replay")
            observations["replica_head_at_reply"] = b._head_summary()["position"]
            return receipt

        async def watch(sender, public, method, payload):
            nonlocal waiting
            result = await dispatch(sender, public, method, payload)
            if method == "decision" and payload["decision"]["candidate"]["body"]["position"] == first:
                self.assertEqual(a.store.operation_receipt(operations[0]), b.store.operation_receipt(operations[0]))
                self.assertIsNone(b.store.operation_receipt(operations[1]))
                waiting = asyncio.create_task(status_and_write())
            return result

        with (patch.object(b, "_dispatch", side_effect=watch), patch.object(b, "rpc", wraps=b.rpc) as rpc):
            try:
                await b.synchronize()
            finally:
                if waiting is not None:
                    receipt = await waiting
        self.assertIsNotNone(waiting)
        self.assertEqual("committed", receipt["status"])
        self.assertEqual({"status_head": first, "replica_head_at_reply": first}, observations)
        requests = [call.args[2] for call in rpc.await_args_list if call.args[1] == "decision_batch"]
        self.assertEqual([(first, target)], [(request["start"], request["end"]) for request in requests])
        self.assertEqual(target, b._head_summary()["position"])
        for operation in operations:
            self.assertEqual(a.store.operation_receipt(operation), b.store.operation_receipt(operation))
        self.assertIsNone(b.store.operation_receipt("during-batched-replay"))
        await b.synchronize()
        self.assertEqual(receipt, b.store.operation_receipt("during-batched-replay"))
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(a.store.shared_digest(), b.store.shared_digest())

    async def _advance_with_gap_notices(self, a, b, count, *, older_position=None):
        with patch.object(a, "replicate"):
            for _ in range(count):
                await self.write(a, "unseen update")
        last = a._head_summary()["position"]
        # The larger notice arrives first, then an older one. Neither fills the gap.
        for position in (last, last-1 if older_position is None else older_position):
            if position > b._head_summary()["position"] + 1:
                decision = a.store.get_local("protocol_decisions", str(position))
                with self.assertRaises(ResearchError) as blocked:
                    await a.rpc("b", "decision", {"decision":decision})
                self.assertEqual("synchronization_required", blocked.exception.code)
        self.assertFalse(b.state.ready)

    async def test_newer_gap_during_signed_heartbeat_recovers_multiple_pages(self):
        a = await self.add("a", mode="centralized")
        b = await self.add("b", a, mode="centralized")
        with patch.object(a, "replicate"):
            for _ in range(64):
                await self.write(a, "waiting for reconnect")
        rpc = b.rpc
        probes, pages = [], []
        async def delayed(member, method, payload):
            if method == "decision_batch":
                pages.append((payload["start"],payload["end"]))
            reply = await rpc(member, method, payload)
            if method == "status" and payload.get("probe"):
                probes.append(payload["challenge"])
                if len(probes) == 1:
                    await self._advance_with_gap_notices(a, b, 3, older_position=reply["head"]["position"])
                else:
                    self.assertFalse(b.state.ready)
            return reply
        start = b._head_summary()["position"] + 1
        with patch.object(b, "rpc", side_effect=delayed):
            self.assertTrue(await b.probe())
        self.assertEqual(2, len(set(probes)))
        self.assertEqual([(start,start+31),(start+32,start+63),(start+64,start+66)],pages)
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(67, len(b.store.list_records("discussion")))

    async def test_repeated_overtaken_heartbeat_stays_blocked_until_full_recovery(self):
        a = await self.add("a")
        b = await self.add("b", a)
        rpc = b.rpc
        probes = []
        async def changing(member, method, payload):
            reply = await rpc(member, method, payload)
            if method == "status" and payload.get("probe"):
                probes.append(payload["challenge"])
                self.assertLessEqual(len(probes), 2)
                await self._advance_with_gap_notices(a, b, 3)
            return reply
        with patch.object(b, "rpc", side_effect=changing):
            self.assertFalse(await b.probe())
        self.assertEqual(2, len(set(probes)))
        self.assertEqual("synchronization_required", b.state.blocked_reason)
        self.assertEqual(a._head_summary()["position"]-3, b._head_summary()["position"])
        self.assertTrue(await b.probe())
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_gap_during_outbox_or_directory_work_requires_a_fresh_confirmation(self):
        def enable(config):
            config.states["discussion"]["offline_append"] = True
        a = await self.add("a",mutate=enable)
        b = await self.add("b",a,mutate=enable)
        a.transport.blocked.add(b.key.public)
        self.assertEqual("saved_locally",(await self.write(b,"pending","pending"))["status"])
        a.transport.blocked.clear()
        for owner, method in ((b.committer,"flush_outbox"),(b,"_receive_directory")):
            with self.subTest(method=method):
                original = getattr(owner,method)
                injected = False
                async def delayed(*args):
                    nonlocal injected
                    if not injected:
                        injected = True
                        await self._advance_with_gap_notices(a,b,3)
                    return await original(*args)
                with patch.object(owner, method, side_effect=delayed), patch.object(b, "rpc", wraps=b.rpc) as requests:
                    self.assertTrue(await b.probe())
                self.assertEqual(2, sum(call.args[1]=="status" for call in requests.await_args_list))
                self.assertEqual(a._head_summary(), b._head_summary())

    async def test_gap_notice_cancels_pending_replay_and_manual_probe_rechecks_head(self):
        def enable(config):
            config.states["discussion"]["offline_append"] = True
        a = await self.add("a", mutate=enable)
        b = await self.add("b", a, mutate=enable)
        a.transport.blocked.add(b.key.public)
        self.assertEqual("saved_locally", (await self.write(b, "pending", "queued"))["status"])
        a.transport.blocked.clear()
        started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        rpc = b.rpc
        challenges = []
        async def hold_submission(member, method, payload):
            if method == "status" and payload.get("probe"):
                challenges.append(payload["challenge"])
            if method == "submit":
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            return await rpc(member, method, payload)
        with patch.object(b, "rpc", side_effect=hold_submission):
            probe = asyncio.create_task(b.probe())
            try:
                await asyncio.wait_for(started.wait(), 2)
                await self._advance_with_gap_notices(a, b, 3)
                self.assertTrue(await asyncio.wait_for(probe, 2))
                self.assertTrue(cancelled.is_set())
                self.assertEqual(2, len(set(challenges)))
                self.assertEqual(a._head_summary(), b._head_summary())
            finally:
                release.set()
                await asyncio.gather(probe, return_exceptions=True)
        self.assertTrue(await b.probe())
        self.assertEqual("committed", b.store.operation_receipt("queued")["status"])

    async def test_member_join_overtakes_status_without_installing_old_directory(self):
        a = await self.add("a")
        b = await self.add("b", a)
        rpc = b.rpc
        versions = []
        async def join_after_status(member, method, payload):
            reply = await rpc(member, method, payload)
            if method == "status" and payload.get("probe"):
                versions.append(reply["view_digest"])
                if len(versions) == 1:
                    await self.add("c", a)
                else:
                    self.assertFalse(b.state.ready)
            return reply
        with (patch.object(b, "rpc", side_effect=join_after_status),
              patch.object(b, "_receive_directory", wraps=b._receive_directory) as read):
            self.assertTrue(await b.probe())
        self.assertEqual(2, len(set(versions)))
        read.assert_awaited_once()
        self.assertEqual(versions[-1], read.await_args.args[2]["view_digest"])
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual({"a","b","c"}, set(b.presence()))

    async def test_large_signed_decision_reconnects_as_one_page_between_small_entries(self):
        from cordate.network.node import JOURNAL_BYTES
        from cordate.util import canonical_json
        a = await self.add("a")
        b = await self.add("b", a)
        start = a._head_summary()["position"] + 1
        with patch.object(a, "replicate"):
            for op, body in (("first", "s"), ("large", "界" * ((1024 * 1024 - 160) // 3)), ("last", "t")):
                self.assertEqual("committed", (await self.write(a, body, op))["status"])
        pages = []
        rpc = b.rpc
        async def observed(peer, method, payload):
            self.assertNotEqual("checkpoint_manifest", method)
            result = await rpc(peer, method, payload)
            if method == "decision_batch":
                pages.append([d["candidate"]["body"]["operation_id"] for d in result["decisions"]])
            return result
        with patch.object(b, "rpc", side_effect=observed):
            await b.synchronize()
        self.assertEqual([["first"], ["large"], ["last"]], pages)
        self.assertEqual(a._head_summary(), b._head_summary())
        for op in ("first", "large", "last"):
            self.assertEqual(a.store.operation_receipt(op), b.store.operation_receipt(op))

        big = a.store.get_local("protocol_decisions", str(start + 1))
        self.assertGreater(len(canonical_json(big).encode()), JOURNAL_BYTES)
        reply = a._response_envelope({"decisions": [big]})
        join_reply = a._response_envelope({"status":"journal_required", "remaining":2, "decisions":[big]})
        push = a._request_envelope("install_checkpoint", {"decisions": [big]})
        for gap, frames in ((None, [reply]), (2, [push, join_reply])):
            exact = max(len(canonical_json(frame).encode()) for frame in frames)
            with patch("cordate.network.node.MAX_FRAME", exact):
                self.assertEqual([big], a._journal_page(start + 1, start + 2, join_gap=gap))
            with patch("cordate.network.node.MAX_FRAME", exact - 1):
                self.assertEqual([], a._journal_page(start + 1, start + 2, join_gap=gap))

    async def test_small_journal_page_does_not_copy_an_oversized_unreturned_decision(self):
        import tracemalloc
        a = await self.add("a")
        start = a._head_summary()["position"] + 1
        await self.write(a,"small observation","small-page")
        await self.write(a,"数" * 349470,"wide-next")
        tracemalloc.start()
        try:
            result = a._journal_page(start,start+1)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(["small-page"],[d["candidate"]["body"]["operation_id"] for d in result])
        self.assertLess(peak,256*1024)
        next_page = a._journal_page(start+1,start+1)
        self.assertEqual("wide-next",next_page[0]["candidate"]["body"]["operation_id"])

    async def test_journal_budget_counts_utf8_wire_bytes_in_each_sqlite_text_encoding(self):
        import sqlite3
        from contextlib import closing
        from cordate.util import canonical_json

        values = [{"position":i,"text":"研究🌱"} for i in (98,99,100,102)]
        raw = [canonical_json(entry).encode("utf-8") for entry in values]
        for encoding in ("UTF-8","UTF-16le","UTF-16be"):
            with self.subTest(encoding=encoding):
                path = Path(self.tmp.name)/(encoding+".sqlite")
                with closing(sqlite3.connect(path)) as db:
                    db.execute("PRAGMA encoding='"+encoding+"'")
                    db.execute("CREATE TABLE seed(id INTEGER)")
                with closing(SQLiteStore(path)) as store:
                    for item in values:
                        store.put_local("protocol_decisions",str(item["position"]),item)
                    def page(first,last,limit):
                        return list(store.decision_json_page(first,last,limit,lambda size: False))
                    self.assertEqual(raw[:3],page(98,102,sum(map(len,raw))))
                    self.assertEqual(raw[:2],page(98,100,sum(map(len,raw[:3]))-1))
                    self.assertEqual([],page(99,99,len(raw[1])-1))
                    self.assertEqual(raw[1:2],page(99,99,len(raw[1])))
                    self.assertEqual([],page(100,99,200))

    def test_utf16_journal_checks_large_following_decisions_with_bounded_memory(self):
        import sqlite3
        import tracemalloc
        from contextlib import closing
        from cordate.network.node import JOURNAL_BYTES
        from cordate.util import canonical_json

        small = {"body": "first"}
        wide = {"body": "数" * 349550 + "🌱"}
        # Start the surrogate pair at the final UTF-16 unit of the first read chunk.
        prefix = canonical_json({"body": ""}).index('""') + 1
        split = {"body": "a" * (16 * 1024 - 1 - prefix) + "🌱" + "b" * 400000}
        small_bytes, wide_bytes, split_bytes = (canonical_json(row).encode("utf-8") for row in (small, wide, split))
        self.assertGreater(len(wide_bytes) + len(small_bytes), JOURNAL_BYTES)

        for encoding in ("UTF-16le", "UTF-16be"):
            with self.subTest(encoding=encoding):
                path = Path(self.tmp.name) / (encoding + "-large.sqlite")
                with closing(sqlite3.connect(path)) as db:
                    db.execute(f"PRAGMA encoding='{encoding}'")
                    db.execute("CREATE TABLE seed(id INTEGER)")
                with closing(SQLiteStore(path)) as store:
                    for position, decision in enumerate((small, wide, small, split), 1):
                        store.put_local("protocol_decisions", str(position), decision)

                    tracemalloc.start()
                    try:
                        rows = list(store.decision_json_page(1, 2, JOURNAL_BYTES, lambda size: False))
                        peak = tracemalloc.get_traced_memory()[1]
                    finally:
                        tracemalloc.stop()
                    self.assertEqual([small_bytes], rows)
                    self.assertLess(peak, 256 * 1024)
                    with closing(store.decision_json_page(2, 2, JOURNAL_BYTES,
                                                          lambda size: size == len(wide_bytes))) as one:
                        self.assertEqual(wide_bytes, next(one))
                    exact = len(small_bytes) + len(split_bytes)
                    self.assertEqual([small_bytes, split_bytes],
                                     list(store.decision_json_page(3, 4, exact, lambda size: False)))
                    self.assertEqual([small_bytes],
                                     list(store.decision_json_page(3, 4, exact - 1, lambda size: False)))
                    self.assertEqual(0, store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])

    async def test_join_transfers_a_large_tail_once_after_its_checkpoint(self):
        a = await self.add("a")
        install = NetworkNode._install_manifest
        receipts = []
        async def concurrent_write(joiner, source, manifest):
            if not receipts:
                receipts.append(await self.write(a, "x" * (1024 * 1024 - 160), "join-large"))
            await install(joiner, source, manifest)
        with patch.object(NetworkNode, "_install_manifest", concurrent_write), patch.object(
            a.store, "export_checkpoint", wraps=a.store.export_checkpoint
        ) as export:
            b = await self.add("b", a)
        self.assertEqual(1, export.call_count)
        self.assertEqual("committed", receipts[0]["status"])
        self.assertEqual(receipts[0], b.store.operation_receipt("join-large"))
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_transport_frame_limit_falls_back_after_applied_prefix(self):
        a = await self.add("a")
        b = await self.add("b", a)
        with patch.object(a, "replicate"):
            await self.write(a, "first", "applied-prefix")
            last = await self.write(a, "second", "checkpoint-tail")
        rpc = b.rpc
        async def bounded(peer, method, payload):
            if method == "decision_batch":
                if b.store.operation_receipt("applied-prefix"):
                    raise ResearchError("frame_too_large", "Peer frame limit reached")
                payload = {**payload, "end": payload["start"]}
            return await rpc(peer, method, payload)
        with patch.object(b, "rpc", side_effect=bounded) as calls:
            await b.synchronize()
        self.assertEqual(1, [call.args[1] for call in calls.await_args_list].count("checkpoint_manifest"))
        self.assertEqual(last, b.store.operation_receipt("checkpoint-tail"))
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(2, len(b.store.list_records("discussion")))

    async def test_configured_address_outage_preserves_arbiter_and_cached_reads(self):
        a = await self.add("a")
        b = await self.add("b", a)
        await self.write(a, "already confirmed")
        for node in (a, b):
            with (patch.object(node.transport, "start", side_effect=ResearchError("bind_address_unavailable", "offline")),
                  patch.object(node.transport, "contact", side_effect=ResearchError("transport_not_started", "offline"))):
                await node._connect()
            self.assertTrue(node.status()["waiting_for_bind_address"])
            self.assertIsNone(node.status()["contact"])
        self.assertTrue(a.state.ready)
        self.assertEqual("committed", (await self.write(a, "offline arbiter"))["status"])
        self.assertFalse(b.state.ready)
        principal = Principal("test-project", "b", "researcher", "reader")
        self.assertEqual(1, len((await b.state.call("query", {"material": "discussion"}, principal))["items"]))
        await a._connect()
        await b._connect()
        self.assertTrue(b.state.ready)
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_checkpoint_install_and_recovery_evidence_commit_together(self):
        a = await self.add("a")
        b = await self.add("b", a)
        before = b._head_summary()
        a.transport.blocked.add(b.key.public)
        await self.write(a, "arrived while offline", "recovery-entry")
        a.transport.blocked.clear()
        manifest = await a._checkpoint_manifest()
        save = b.store.put_local

        def fail_save(namespace, key, value):
            if namespace == "protocol_decisions":
                raise OSError("simulated storage interruption")
            save(namespace, key, value)

        with patch.object(b.store, "put_local", side_effect=fail_save):
            with self.assertRaises(OSError):
                await b._install_manifest("a", manifest)
        self.assertEqual(before, b._head_summary())
        self.assertIsNone(b.store.operation("recovery-entry"))
        await b._install_manifest("a", manifest)
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(a.store.operation("recovery-entry"), b.store.operation("recovery-entry"))

    async def test_invalid_decisions_do_not_fetch_files_or_grant_private_access(self):
        a = await self.add("a")
        b = await self.add("b", a)
        author = Principal("test-project", "a", "researcher", "author")
        ref = a.state.import_content(b"certified attachment", "text/plain", author)
        with patch.object(a, "replicate"):
            receipt = await a.state.call("append", {"material": "discussion", "entry": {
                "domain": {"contribution": "with attachment"}, "content_ref": ref}}, author, "file-decision")
        self.assertEqual("committed", receipt["status"])
        decision = a.committer.head()["certificate"]
        private = b.state.import_content(b"node-local secret", "text/plain", Principal("test-project", "b", "researcher", "private-owner"))
        before = b._head_summary()
        access = access_rows(b.store)
        cases = []
        bad = copy.deepcopy(decision)
        bad["candidate"] = b.key.envelope(bad["candidate"]["body"])
        cases.append(bad)
        bad = copy.deepcopy(decision)
        bad["arbitration"] = b.key.envelope(bad["arbitration"]["body"])
        cases.append(bad)
        bad = copy.deepcopy(decision)
        bad["votes"] = []
        cases.append(bad)
        bad = copy.deepcopy(decision)
        bad["candidate"]["body"]["previous"] = "wrong-parent"
        bad["candidate"] = a.key.envelope(bad["candidate"]["body"])
        cases.append(bad)
        bad = copy.deepcopy(decision)
        bad["candidate"]["body"]["command"]["args"]["entry"]["content_ref"] = private
        bad["candidate"]["body"]["command"]["principal"]["instance_id"] = "intruder"
        cases.append(bad)
        for index, bad in enumerate(cases):
            with self.subTest(case=index), patch.object(b, "prepare_contents", wraps=b.prepare_contents) as prepared:
                with self.assertRaises(ResearchError):
                    await a.rpc("b", "decision", {"decision": bad})
                self.assertEqual(0, prepared.call_count)
                self.assertEqual(access, access_rows(b.store))
                self.assertFalse((b.store.content_dir / ref["sha256"]).exists())
                self.assertEqual(before, b._head_summary())
                self.assertTrue(b.state.ready)
        position = str(decision["candidate"]["body"]["position"])
        for vote, code in (({"candidate_hash": "another-candidate", "vote": "YES"}, "candidate_locked"),
                           ({"candidate_hash": digest(decision["candidate"]["body"]), "vote": "NO"}, "invalid_certificate")):
            b.store.put_local("protocol_votes", position, {"body": vote})
            try:
                with patch.object(b, "prepare_contents", wraps=b.prepare_contents) as prepared:
                    with self.assertRaises(ResearchError) as locked:
                        await a.rpc("b", "decision", {"decision": decision})
                    self.assertEqual(code, locked.exception.code)
                    self.assertEqual(0, prepared.call_count)
            finally:
                b.store.delete_local("protocol_votes", position)
        b.store.register_operation("file-decision", {"owner": "shared", "other": "registered earlier"})
        try:
            with patch.object(b, "prepare_contents", wraps=b.prepare_contents) as prepared:
                with self.assertRaises(ResearchError) as reused:
                    await a.rpc("b", "decision", {"decision": decision})
                self.assertEqual("operation_conflict", reused.exception.code)
                self.assertEqual(0, prepared.call_count)
        finally:
            b.store.db.execute("DELETE FROM operations WHERE id='file-decision'")
        # Even correctly signed but inconsistent arbiter evidence must not leave
        # local access grants behind when the replicated transaction rolls back.
        inconsistent = copy.deepcopy(decision)
        inconsistent["state_digest"] = "0" * 64
        inconsistent["votes"][0] = a.key.envelope({**inconsistent["votes"][0]["body"], "state_digest": inconsistent["state_digest"]})
        inconsistent["arbitration"] = a.key.envelope(a.committer.seal_body(inconsistent))
        with self.assertRaises(ResearchError) as diverged:
            await a.rpc("b", "decision", {"decision": inconsistent})
        self.assertEqual("state_divergence", diverged.exception.code)
        self.assertEqual(access, access_rows(b.store))
        self.assertEqual(before, b._head_summary())
        self.assertEqual([], b.store.list_records("discussion"))
        self.assertIsNone(b.store.operation("file-decision"))
        results = await asyncio.gather(*(a.rpc("b", "decision", {"decision": decision}) for _ in range(3)))
        self.assertEqual([receipt] * 3, results)
        self.assertEqual(1, len(b.store.list_records("discussion")))
        self.assertEqual(b"certified attachment", (b.store.content_dir / ref["sha256"]).read_bytes())
        with patch.object(b, "prepare_contents", wraps=b.prepare_contents) as prepared:
            self.assertEqual(receipt, await a.rpc("b", "decision", {"decision": decision}))
        self.assertEqual(0, prepared.call_count)

    async def test_legacy_certificate_hashes_the_candidate_once_for_all_voters(self):
        a = await self.add("a")
        await self.write(a, "note", "legacy-hash")
        issued = a.committer.head()["certificate"]
        body = copy.deepcopy(issued["candidate"]["body"])
        body.pop("confirmation", None)
        body["command"]["args"]["entry"]["domain"]["contribution"] = "证🙂" * 90000
        body["command_hash"] = digest(body["command"])
        voters = {"a": a.key, **{f"p{i}": SigningKey() for i in range(63)}}
        view = {"epoch": body["view_epoch"], "members": {
            name: {"public_key": key.public} for name, key in voters.items()
        }}
        body["view_digest"] = digest(view)
        candidate = a.key.envelope(body)
        template = dict(issued["votes"][0]["body"], view_digest=body["view_digest"],
                        candidate_hash=digest(body), command_hash=body["command_hash"])
        decision = {"candidate": candidate, "outcome": "committed", "state_digest": issued["state_digest"],
                    "votes": [key.envelope(dict(template, member=name)) for name,key in voters.items()]}
        with patch("cordate.network.protocol.digest", wraps=digest) as called:
            votes = a.committer.check_certificate(decision, body, view, a.key.public)
        self.assertEqual(set(voters), {vote["member"] for vote in votes})
        self.assertEqual(1, sum(call.args[0] is body for call in called.call_args_list))

        # An earlier validation must never authenticate a later candidate body.
        body["command"]["args"]["entry"]["domain"]["contribution"] = "a different note"
        changed = dict(decision, candidate=a.key.envelope(body))
        with self.assertRaises(ResearchError) as invalid:
            a.committer.check_certificate(changed, body, view, a.key.public)
        self.assertEqual("invalid_vote", invalid.exception.code)

    async def test_decision_apply_checks_the_local_vote_and_candidate_hash_once(self):
        a = await self.add("a")
        b = await self.add("b", a)
        with patch.object(a, "replicate"):
            receipt = await self.write(a, "证🙂" * 6000, "once-hash")
        decision = a.committer.head()["certificate"]
        body = decision["candidate"]["body"]
        with (patch("cordate.network.protocol.digest", wraps=digest) as hashes,
                patch.object(b.store, "get_local", wraps=b.store.get_local) as reads):
            self.assertEqual(receipt, b.committer.apply_decision(decision))
        self.assertEqual(1, sum(call.args[0] is body for call in hashes.call_args_list))
        self.assertEqual(1, sum(call.args[0] == "protocol_votes" for call in reads.call_args_list))
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(receipt, b.committer.apply_decision(decision))
        different_body = {**body, "operation_id": "another-operation"}
        altered = dict(decision, candidate=a.key.envelope(different_body))
        with self.assertRaises(ResearchError) as invalid:
            b.committer.check_certificate(altered, body, b.membership_snapshot().view, a.key.public)
        self.assertEqual("invalid_certificate", invalid.exception.code)

    async def test_only_verified_gap_notices_can_fence_a_replica(self):
        a = await self.add("a")
        b = await self.add("b", a)
        with patch.object(a, "replicate"):
            await self.write(a, "first missing", "gap-first")
            await self.write(a, "second missing", "gap-second")
        decision = a.committer.head()["certificate"]
        for field in ("candidate", "arbitration"):
            bad = copy.deepcopy(decision)
            bad[field] = b.key.envelope(bad[field]["body"])
            with self.subTest(field=field), self.assertRaises(ResearchError) as rejected:
                await a.rpc("b", "decision", {"decision": bad})
            self.assertNotEqual("synchronization_required", rejected.exception.code)
            self.assertTrue(b.state.ready, "Unverified notice changed replica readiness")
        with self.assertRaises(ResearchError) as gap:
            await a.rpc("b", "decision", {"decision": decision})
        self.assertEqual("synchronization_required", gap.exception.code)
        self.assertFalse(b.state.ready)
        self.assertTrue(await b.probe())
        self.assertEqual(a._head_summary(), b._head_summary())

    async def test_rejected_attachment_does_not_block_later_journal_entries(self):
        a = await self.add("a")
        b = await self.add("b", a)
        a.transport.blocked.add(b.key.public)
        principal = Principal("test-project", "a", "researcher", "uploader")
        ref = a.state.import_content(b"draft", "text/plain", principal)
        rejected = await a.state.call("append", {"material": "discussion",
            "entry": {"domain": {"missing_field": "no contribution"}, "content_ref": ref}},
            principal, "refused-file")
        self.assertEqual("rejected", rejected["status"])
        await self.write(a, "next entry", "after-file")
        a.transport.blocked.clear()
        await b.synchronize()
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(rejected, b.store.operation("refused-file")["receipt"])
        self.assertFalse((b.store.content_dir / ref["sha256"]).exists())

    async def test_probe_cannot_mark_replica_ready_against_an_older_arbiter(self):
        a = await self.add("a")
        b = await self.add("b", a)
        old = await a._dispatch("b", b.key.public, "status", {})
        await self.write(a, "newer state")

        async def stale_status(node, method, payload):
            return {**old, "challenge": payload["challenge"]}

        with patch.object(b, "rpc", side_effect=stale_status):
            self.assertFalse(await b.probe())
        self.assertFalse(b.state.ready)
        self.assertTrue(await b.probe())

    async def test_live_decisions_do_not_make_a_current_replica_unready(self):
        a = await self.add("a")
        b = await self.add("b", a)
        rpc = b.rpc

        async def overlap(node, method, payload):
            if method != "status":
                return await rpc(node, method, payload)
            await self.write(a, "before reply", "during-probe-1")
            reply = await rpc(node, method, payload)
            await self.write(a, "after reply", "during-probe-2")
            return reply

        with patch.object(b, "rpc", side_effect=overlap):
            self.assertTrue(await b.probe(), b.state.blocked_reason)
        self.assertEqual(a._head_summary(), b._head_summary())
        for op in ("during-probe-1", "during-probe-2"):
            self.assertEqual(a.store.operation(op), b.store.operation(op))

    async def test_legacy_single_decision_sync_and_gap_preserve_receipts(self):
        a = await self.add("a")
        b = await self.add("b", a)
        dispatch = a._dispatch
        missing = None
        requests = []

        async def legacy(sender, key, method, payload):
            requests.append(method)
            self.assertNotEqual("decision_batch", method)
            if method == "decision_at" and payload["position"] == missing:
                return None
            result = await dispatch(sender, key, method, payload)
            if method == "status":
                result.pop("journal_batch")
            return result

        expected = {}
        with patch.object(a, "_dispatch", side_effect=legacy):
            for gap, count in [(False, 34), (True, 4)]:
                requests.clear()
                start = a.committer.head()["position"]
                missing = start + 3 if gap else None
                with patch.object(a, "replicate"):
                    for i in range(count):
                        op = f"legacy-{start}-{i}"
                        expected[op] = await self.write(a, op, op)
                await b.synchronize()
                self.assertEqual(3 if gap else count, requests.count("decision_at"))
                self.assertEqual(gap, "checkpoint_manifest" in requests)
                self.assertEqual(a._head_summary(), b._head_summary())
                self.assertEqual(len(expected), len(b.store.list_records("discussion")))
                for op, receipt in expected.items():
                    self.assertEqual(receipt, b.store.operation(op)["receipt"])

    async def test_unpublished_attachment_chunks_do_not_rehash_or_scan_the_queue(self):
        from cordate.network.node import CHUNK
        a = await self.add("a")
        principal = Principal("test-project", "a", "researcher", "uploader")
        data = b"attachment" * (CHUNK * 4 // 10 + 1)
        ref = a.state.import_content(data, "text/plain", principal)
        path = a.store.content_dir / ref["sha256"]
        command = {"kind": "state", "owner": "shared", "principal": principal.to_dict(),
                   "args": {"material": "discussion", "entry": {"content_ref": ref}}}
        for i in range(2000):
            a.store.register_operation("unrelated-" + str(i), {"owner": "shared", "args": {}})
        a.store.register_operation("attachment", command)
        opened = []
        original_open = Path.open
        def record_open(file, *args, **kwargs):
            if file == path:
                opened.append(args[0] if args else kwargs.get("mode", "r"))
            return original_open(file, *args, **kwargs)
        instructions = 0
        def progress():
            nonlocal instructions
            instructions += 100
            return 0
        a.store.db.set_progress_handler(progress, 100)
        try:
            with patch.object(Path, "open", record_open):
                for offset in range(0, len(data), CHUNK):
                    part = a._read_chunk("content", {"sha256": ref["sha256"], "offset": offset})
                    self.assertEqual(offset, part["offset"])
        finally:
            a.store.db.set_progress_handler(None, 0)
        chunks = (len(data) + CHUNK - 1) // CHUNK
        self.assertLessEqual(len(opened), chunks + 1, "Each chunk reopened the whole file for hashing")
        self.assertLess(instructions, 2000, "Each chunk scanned unrelated pending operations")
        # Integrity caching must never cache the caller's authority.
        a.store.db.execute("DELETE FROM content_grants WHERE sha=?", (bytes.fromhex(ref["sha256"]),))
        with self.assertRaises(ResearchError) as denied:
            a._read_chunk("content", {"sha256": ref["sha256"], "offset": 0})
        self.assertEqual("content_not_authorized", denied.exception.code)

    async def test_concurrent_attachment_preparation_downloads_once(self):
        import gc
        from cordate.network.node import CHUNK
        a = await self.add("a")
        b = await self.add("b", a)
        data = b"x" * (CHUNK * 2 + 17)
        principal = Principal("test-project", "a", "researcher", "uploader")
        ref = a.state.import_content(data, "text/plain", principal)
        command = {"kind": "state", "owner": "shared", "principal": principal.to_dict(),
                   "args": {"material": "discussion", "entry": {"content_ref": ref}}}
        a.store.register_operation("attachment", command)
        started, release = asyncio.Event(), asyncio.Event()
        rpc = b.rpc
        requests = []
        async def wait_first(peer, method, payload):
            if method == "content_chunk":
                requests.append(payload["offset"])
                started.set()
                await release.wait()
            return await rpc(peer, method, payload)
        with patch.object(b, "rpc", side_effect=wait_first):
            if gc.isenabled():
                gc.disable()
                self.addCleanup(gc.enable)
            work = [asyncio.create_task(b.prepare_contents(command)) for _ in range(12)]
            try:
                await asyncio.wait_for(started.wait(), 2)
            finally:
                release.set()
            await asyncio.gather(*work)
        self.assertEqual([0, CHUNK, CHUNK * 2], requests)
        self.assertEqual(data, (b.store.content_dir / ref["sha256"]).read_bytes())
        self.assertEqual([(ref["sha256"], "instance", "uploader")], access_rows(b.store))
        self.assertEqual(0, len(b._download_locks))
        self.assertEqual(0, len(b._content_locks))

    async def test_cancelled_download_retains_its_lock_until_hash_reader_finishes(self):
        import hashlib
        import threading
        from cordate.network.security import b64
        a = await self.add("a")
        data = b"download with slow local verification"
        ref = {"sha256": digest(data), "size": len(data)}
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        hashed = hashlib.file_digest
        calls = 0
        def slow_digest(stream, algorithm):
            nonlocal calls
            calls += 1
            if calls == 1:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(3):
                    raise TimeoutError("hash reader was not released")
            return hashed(stream, algorithm)
        async def chunk(peer, method, payload):
            part = data[payload["offset"]:payload["offset"] + payload["size"]]
            return {"offset": payload["offset"], "data": b64(part), "sha256": digest(part)}
        work = []
        with patch.object(a, "rpc", side_effect=chunk), patch("hashlib.file_digest", side_effect=slow_digest):
            destination = a.store.content_dir / ref["sha256"]
            first = asyncio.create_task(a._download("peer", "content_chunk", ref, destination=destination))
            work.append(first)
            try:
                await asyncio.wait_for(entered.wait(), 2)
                first.cancel()
                second = asyncio.create_task(a._download("peer", "content_chunk", ref))
                work.append(second)
                await asyncio.sleep(.03)
                self.assertFalse(first.done(), "Cancellation released a file still owned by its hash reader")
                self.assertFalse(second.done())
                self.assertEqual(1, calls)
                first.cancel()
                await asyncio.sleep(.01)
                self.assertFalse(first.done(), "Repeated cancellation released the active reader")
                self.assertEqual(1, calls)
            finally:
                release.set()
                results = await asyncio.gather(*work, return_exceptions=True)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assertEqual(data, results[1])
        self.assertFalse((a.store.content_dir / ("download-" + ref["sha256"])).exists())

    async def test_unsolicited_blob_push_cannot_grant_access_to_node_local_content(self):
        from cordate.network.security import b64
        a = await self.add("a")
        b = await self.add("b", a)
        ref = b.state.import_content(b"node secret", "text/plain", Principal("test-project", "b", "researcher", "owner"))
        access = access_rows(b.store)
        for method, payload in (("blob_offer", {"ref": ref, "actor": {"kind": "instance", "id": "unrelated"}}),
                                ("blob_chunk", {"sha256": ref["sha256"], "offset": 0, "data": b64(b"node secret"), "chunk_digest": ref["sha256"]})):
            with self.subTest(method=method), self.assertRaises(ResearchError):
                await a.rpc("b", method, payload)
            self.assertEqual(access, access_rows(b.store))

    async def test_interrupted_attachment_pull_expiry_and_completed_file_recovery(self):
        from cordate.network.node import CHUNK
        a = await self.add("a")
        b = await self.add("b", a)
        data = b"x" * (CHUNK + 23)
        principal = Principal("test-project", "b", "researcher", "uploader")
        ref = b.state.import_content(data, "text/plain", principal)
        command = {"kind": "state", "owner": "shared", "principal": principal.to_dict(),
                   "args": {"material": "discussion", "entry": {"content_ref": ref}}}
        b.store.register_operation("attachment", command)
        rpc = a.rpc
        async def interrupted(peer, method, payload):
            if method == "content_chunk" and payload["offset"] == CHUNK:
                raise ResearchError("peer_unreachable", "interrupted")
            return await rpc(peer, method, payload)
        with patch.object(a, "rpc", side_effect=interrupted), self.assertRaises(ResearchError):
            await a.prepare_contents(command)
        partial = a.store.content_dir / ("download-" + ref["sha256"])
        self.assertEqual(CHUNK, partial.stat().st_size)
        self.assertEqual([], access_rows(a.store))
        old = time.time() - 7200
        os.utime(partial, (old, old))
        entered = asyncio.Event()
        async def paused(peer, method, payload):
            self.assertEqual(CHUNK, payload["offset"])
            entered.set()
            await asyncio.Event().wait()
        with patch.object(a, "rpc", side_effect=paused):
            work = asyncio.create_task(a.prepare_contents(command))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                a._next_cache_sweep = 0
                await a._prune_transfer_cache()
                self.assertTrue(partial.is_file(), "Active partial download was swept")
            finally:
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
        a._next_cache_sweep = 0
        await a._prune_transfer_cache()
        self.assertFalse(partial.exists())
        with patch.object(Path, "replace", side_effect=OSError("stopped before rename")), self.assertRaises(OSError):
            await a.prepare_contents(command)
        self.assertEqual(len(data), partial.stat().st_size)
        with patch.object(a, "rpc", wraps=a.rpc) as repeated:
            await a.prepare_contents(command)
        self.assertEqual(0, repeated.call_count)
        self.assertEqual(data, (a.store.content_dir / ref["sha256"]).read_bytes())
        self.assertEqual([(ref["sha256"], "instance", "uploader")], access_rows(a.store))
        self.assertFalse(partial.exists())

    async def test_pre_upgrade_misbound_receipts_repair_even_at_matching_head(self):
        a = await self.add("a")
        b = await self.add("b", a)
        one = await self.write(a, "first", "first-op")
        two = await self.write(a, "second", "second-op")
        numeric_key = await self.write(a, "numeric-looking string", "1")
        b.store.save_receipt("1", {**numeric_key, "operation_id":1})
        self.assertTrue(b.store.has_misbound_receipts())
        b.store.db.execute(
            "UPDATE operations SET receipt=(SELECT receipt FROM operations WHERE id='first-op') WHERE id='second-op'"
        )
        self.assertTrue(b.store.has_misbound_receipts())
        self.assertNotEqual(one, two)
        with self.assertRaisesRegex(ResearchError, "different operation"):
            b.store.operation("second-op")
        b._needs_receipt_repair = b.store.has_misbound_receipts()
        with self.assertRaisesRegex(ResearchError, "Repair local receipts"):
            await b._checkpoint_manifest()
        await b.synchronize()
        self.assertFalse(b.store.has_misbound_receipts())
        self.assertEqual(numeric_key, b.store.operation_receipt("1"))
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(one, b.store.operation("first-op")["receipt"])
        self.assertEqual(two, b.store.operation("second-op")["receipt"])

    async def test_legacy_checkpoint_request_catches_up_without_installing_misbound_receipts(self):
        a = await self.add("a")
        b = await self.add("b", a)
        with patch.object(a, "replicate"):
            expected = {f"gap-{i}": await self.write(a, str(i), f"gap-{i}") for i in range(39)}
        with self.assertRaises(ResearchError) as retry:
            await a._dispatch("b", b.key.public, "checkpoint_manifest", {})
        self.assertEqual("journal_retry", retry.exception.code)
        self.assertLessEqual(a.committer.head()["position"] - b.committer.head()["position"], 32)
        await b._replay_journal("a", a.key.public, a.committer.head()["position"], False)
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(expected, {op: b.store.operation(op)["receipt"] for op in expected})
        with patch.object(a, "replicate"):
            await self.write(a, "log gap", "missing")
        a.store.delete_local("protocol_decisions", str(a.committer.head()["position"]))
        with self.assertRaises(ResearchError) as missing:
            await a._dispatch("b", b.key.public, "checkpoint_manifest", {})
        self.assertEqual("checkpoint_upgrade_required", missing.exception.code)
        self.assertIsNone(b.store.operation("missing"))

    async def test_incomplete_journal_entry_recovers_from_verified_checkpoint(self):
        a = await self.add("a")
        b = await self.add("b", a)
        with patch.object(a, "replicate"):
            expected = await self.write(a, "survives incomplete journal", "journal-gap")
        pos = str(a.committer.head()["position"])
        decision = a.store.get_local("protocol_decisions", pos)
        del decision["candidate"]["body"]
        a.store.put_local("protocol_decisions", pos, decision)
        await b.synchronize()
        self.assertEqual(expected, b.store.operation("journal-gap")["receipt"])
        self.assertTrue(await b.probe())

    async def test_corrupt_attachment_can_be_replaced_by_verified_pull(self):
        a = await self.add("a")
        b = await self.add("b", a)
        data = b"confirmed attachment"
        principal = Principal("test-project", "b", "researcher", "file-owner")
        ref = b.state.import_content(data, "text/plain", principal)
        command = {"kind": "state", "owner": "shared", "principal": principal.to_dict(),
                   "args": {"material": "discussion", "entry": {"content_ref": ref}}}
        b.store.register_operation("attachment", command)
        final = a.store.content_dir / ref["sha256"]
        final.write_bytes(b"x" * len(data))
        self.assertEqual([], access_rows(a.store))
        await a.prepare_contents(command)
        self.assertEqual(data, final.read_bytes())
        self.assertEqual([(ref["sha256"], "instance", "file-owner")], access_rows(a.store))

    async def test_corrupt_cached_checkpoint_can_be_rebuilt_at_same_head(self):
        a = await self.add("a")
        initial = verify(await a._checkpoint_manifest())
        path = a.store.content_dir / ("checkpoint-" + initial["sha256"])
        original = path.read_bytes()
        path.write_bytes(bytes(len(original)))
        self.assertEqual(verify(await a._checkpoint_manifest())["sha256"], initial["sha256"])
        self.assertEqual(original, path.read_bytes())

    async def test_checkpoint_cache_reuse_expiry_and_import_cleanup(self):
        a = await self.add("a")
        first = verify(await a._checkpoint_manifest())
        with patch.object(a.store, "export_checkpoint", side_effect=AssertionError("duplicate export")):
            self.assertEqual(first["sha256"], verify(await a._checkpoint_manifest())["sha256"])
        await self.write(a, "new boundary")
        second = verify(await a._checkpoint_manifest())
        self.assertNotEqual(first["sha256"], second["sha256"])
        old = time.time() - 7200
        paths = [a.store.content_dir / ("checkpoint-" + m["sha256"]) for m in (first, second)]
        for path in paths:
            os.utime(path, (old, old))
        await a._dispatch("a",a.key.public,"checkpoint_chunk",{"sha256":second["sha256"],"offset":0})
        a._next_cache_sweep = 0
        await a._prune_transfer_cache()
        self.assertFalse(paths[0].exists())
        self.assertTrue(paths[1].is_file())
        self.assertIsNone(a.store.get_local("checkpoints", first["sha256"]))
        b = await self.add("b", a)
        signed = await a._checkpoint_manifest()
        with patch.object(b, "_apply_checkpoint", side_effect=ResearchError("bad", "invalid checkpoint")):
            with self.assertRaises(ResearchError):
                await b._install_manifest("a", signed)
        self.assertFalse(list(b.store.content_dir.glob("checkpoint-import-*")))
        self.assertFalse((b.store.content_dir / ("download-" + verify(signed)["sha256"])).exists())

    async def test_join_checkpoint_preserves_private_and_credentials_are_verified(self):
        a = await self.add("a")
        await self.write(a, "before join")
        b = await self.add("b", a)
        self.assertEqual(
            b.store.list_records("discussion")[0]["domain"]["contribution"],
            "before join",
        )
        principal = Principal("test-project", "b", "researcher", "private-owner")
        await b.state.call(
            "append",
            {
                "material": "working_notes",
                "entry": {"domain": {"content": "node-private"}},
            },
            principal,
        )
        b.store.put_local("runtime", "x", {"value": "local-evidence"})
        await self.write(a, "after join")
        b.block("test_sync")
        manifest = await b.rpc("a", "checkpoint_manifest", {})
        await b._install_manifest("a", manifest)
        self.assertEqual(len(b.store.list_records("working_notes", "private-owner")), 1)
        self.assertEqual(b.store.get_local("runtime", "x")["value"], "local-evidence")
        rogue = SigningKey()
        invitation = a.join_info("c", rogue.public)
        invitation["invitation"]["body"]["node_id"] = "evil"
        root = Path(self.tmp.name) / "evil"
        root.mkdir()
        config = make_config(root, "evil", True)
        store = SQLiteStore(root / "s.sqlite")
        state = StateService(config, store)
        transport = MemoryTransport(rogue.public, self.registry)
        node = NetworkNode(
            config, store, state, rogue, transport, invitation, heartbeat_interval=3600
        )
        self.nodes.append(node)
        self.stores.append(store)
        with self.assertRaises(ResearchError):
            await node.start()

    async def test_centralized_source_rule_and_shared_budget(self):
        a = await self.add("a", mode="centralized")
        b = await self.add("b", a, mode="centralized")
        with self.assertRaises(ResearchError):
            await a.rpc("b", "checkpoint_manifest", {})
        base = {
            "kind": "admit",
            "model_admission": {
                "model": "test-model",
                "source": "test-controller",
                "selection": "registered_host",
            },
            "instance_id": "review-a",
            "role_id": "reviewer",
            "node_id": "a",
            "owner": "local",
            "execution_id": "exec-a",
            "tokens_reservation": 600,
            "seconds_reservation": 1,
        }
        admitted = await a.state.submit_control_change(base)
        self.assertEqual(admitted["status"], "committed", admitted)
        denied = await b.state.submit_control_change(
            {
                **base,
                "instance_id": "review-b",
                "node_id": "b",
                "execution_id": "exec-b",
                "tokens_reservation": 1,
            }
        )
        self.assertEqual(denied["status"], "rejected")
        self.assertEqual(
            (await b.state.control_snapshot())["budget"]["reserved_tokens"], 600
        )
        with self.assertRaises(ResearchError):
            await a.leave()

    async def test_shared_execution_admission_checks_model_and_source_before_claim(
        self,
    ):
        a = await self.add("a")
        b = await self.add("b", a)
        base = {
            "kind": "admit",
            "execution_id": "review-admission",
            "instance_id": "qualified-reviewer",
            "node_id": "b",
            "role_id": "reviewer",
            "owner": "trusted-controller",
            "tokens_reservation": 10,
            "seconds_reservation": 1,
        }
        for candidate in (
            None,
            {
                "model": "unapproved",
                "source": "test-controller",
                "selection": "registered_host",
            },
            {
                "model": "test-model",
                "source": "unknown-controller",
                "selection": "registered_host",
            },
        ):
            command = copy.deepcopy(base)
            if candidate is not None:
                command["model_admission"] = candidate
            result = await b.state.submit_control_change(command)
            self.assertEqual("rejected", result["status"], result)
            for node in (a, b):
                snapshot = await node.state.control_snapshot()
                self.assertEqual({}, snapshot["executions"])
                self.assertEqual({}, snapshot["claims"])
                self.assertEqual({}, snapshot["slots"])
                self.assertEqual(0, snapshot["budget"]["reserved_tokens"])
        identity = {
            "model": "test-model",
            "source": "test-controller",
            "selection": "registered_host",
        }
        accepted = await b.state.submit_control_change(
            {**base, "model_admission": identity}
        )
        self.assertEqual("committed", accepted["status"], accepted)
        for node in (a, b):
            snapshot = await node.state.control_snapshot()
            self.assertEqual(
                identity,
                snapshot["executions"][base["execution_id"]]["model_admission"],
            )
            self.assertEqual(10, snapshot["budget"]["reserved_tokens"])

    async def test_lost_departure_reply_recovers_only_the_departing_nodes_certificate(self):
        a = await self.add("a")
        b = await self.add("b", a)
        c = await self.add("c", a)
        rpc = b.rpc

        async def lose_reply(peer, method, payload):
            if method == "departure_confirmation":
                raise ResearchError("peer_unreachable", "Connection down")
            result = await rpc(peer, method, payload)
            if method == "submit":
                raise ResearchError("peer_unreachable", "Reply lost after commit")
            return result

        with patch.object(a, "replicate"), patch.object(b, "rpc", side_effect=lose_reply):
            receipt = await b.leave()
        self.assertEqual("unknown", receipt["status"])
        self.assertNotIn("b", a.committer.view()["members"])
        departed = a._head_summary()
        await self.write(a, "later material", "after-departure")
        with self.assertRaises(ResearchError):
            await c.rpc("a", "departure_confirmation", {"operation_id": receipt["operation_id"]})
        await b._connect()
        self.assertEqual("planned_departure", b.state.blocked_reason)
        self.assertEqual(departed, b._head_summary())
        self.assertEqual(a.store.operation(receipt["operation_id"]), b.store.operation(receipt["operation_id"]))
        self.assertIsNone(b.store.operation("after-departure"))

    async def test_planned_departure_needs_no_live_execution(self):
        a = await self.add("a")
        b = await self.add("b", a)
        result = await b.leave()
        self.assertEqual(result["status"], "committed", result)
        self.assertEqual(set(a.committer.view()["members"]), {"a"})
        self.assertTrue(await a.probe())

    async def test_concurrent_departures_share_catchup_and_the_signed_receipt(self):
        a = await self.add("a")
        b = await self.add("b",a)
        with patch.object(a,"replicate"):
            notes = [await self.write(a,"preceding note",f"before-leave-{i}") for i in range(3)]
        self.assertIsNone(b.store.operation_receipt(notes[-1]["operation_id"]))
        waiting, release, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        rpc, submitted = b.rpc, []
        async def pause_at_head(peer,method,payload):
            if method == "submit":
                submitted.append(payload["operation_id"])
            if method == "status" and payload.get("summary_only"):
                waiting.set()
                await release.wait()
            return await rpc(peer,method,payload)
        async def also_leave():
            joined.set()
            return await b.leave()
        with patch.object(b,"rpc",pause_at_head):
            first = asyncio.create_task(b.leave())
            try:
                await asyncio.wait_for(waiting.wait(),3)
                second = asyncio.create_task(also_leave())
                await joined.wait()
            finally:
                release.set()
            left,other = await asyncio.wait_for(asyncio.gather(first,second),5)
        self.assertEqual("committed",left["status"])
        self.assertEqual([left["operation_id"]]*2,submitted)  # One stale head and one caught-up retry.
        self.assertEqual(left,other)
        self.assertIsNot(left,other)
        self.assertEqual(left,a.store.operation_receipt(left["operation_id"]))
        self.assertEqual(notes,[b.store.operation_receipt(note["operation_id"]) for note in notes])

    async def test_remaining_exit_caller_can_finish_after_the_initiator_cancels(self):
        a = await self.add("a")
        b = await self.add("b",a)
        rpc, submitted = b.rpc, []
        waiting = asyncio.Event()
        async def pause_first_submit(peer,method,payload):
            if method == "submit":
                submitted.append(payload["operation_id"])
                if len(submitted) == 1:
                    waiting.set()
                    await asyncio.Future()
            return await rpc(peer,method,payload)
        async def also_leave(started):
            started.set()
            return await b.leave()
        with patch.object(b,"rpc",pause_first_submit):
            first = asyncio.create_task(b.leave())
            await asyncio.wait_for(waiting.wait(),3)
            started, withdrawing = asyncio.Event(), asyncio.Event()
            second = asyncio.create_task(also_leave(started))
            third = asyncio.create_task(also_leave(withdrawing))
            await asyncio.gather(started.wait(),withdrawing.wait())
            third.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await third
            self.assertFalse(first.done())
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            left = await asyncio.wait_for(second,5)
        self.assertEqual("committed",left["status"])
        self.assertEqual([left["operation_id"]]*2,submitted)
        self.assertEqual(left,a.store.operation_receipt(left["operation_id"]))

    async def test_departure_can_retry_after_a_confirmed_busy_rejection(self):
        a = await self.add("a")
        b = await self.add("b", a)
        original = b.state.submit_control_change

        async def admit_before_departure(command, op):
            grant = {"kind": "admit", "execution_id": "running", "instance_id": "worker",
                     "node_id": "b", "role_id": "researcher", "owner": "local",
                     "model_admission": {"model": "test-model", "source": "test-controller",
                                         "selection": "registered_host"}}
            self.assertEqual("committed", (await original(grant))["status"])
            return await original(command, op)

        with patch.object(b.state, "submit_control_change", side_effect=admit_before_departure):
            first = await b.leave()
        self.assertEqual("rejected", first["status"], first)
        self.assertEqual("committed", (await original({"kind": "end_execution", "execution_id": "running"}))["status"])
        final = await b.leave()
        self.assertEqual("committed", final["status"], final)
        self.assertNotEqual(first["operation_id"], final["operation_id"])
        self.assertEqual(first, b.store.operation(first["operation_id"])["receipt"])
        self.assertEqual(final, await b.leave())

    async def test_publication_signature_md5_and_archive_safety(self):
        publisher = SigningKey()
        bundle, key = create_publication(
            {"project.yaml": b"project: demo", "states/a.yaml": b"id: a"},
            "p",
            "v",
            publisher,
        )
        files, _ = open_publication(
            bundle, key, publisher.public, bundle["body"]["md5"], "p"
        )
        self.assertEqual(files["project.yaml"], b"project: demo")
        corrupt = copy.deepcopy(bundle)
        corrupt["body"]["md5"] = "0" * 32
        with self.assertRaises(ResearchError):
            open_publication(
                corrupt, key, publisher.public, corrupt["body"]["md5"], "p"
            )
        with self.assertRaises(ResearchError):
            open_publication(bundle, key, publisher.public, "0" * 32, "p")
        with self.assertRaises(ResearchError):
            create_publication({"../secret": b"x"}, "p", "v", publisher)

    async def test_common_publication_drains_and_activates_every_member(self):
        from cordate.config import load_project
        from test_state import ROOT

        nodes = []
        for name in ("a", "b"):
            base = Path(self.tmp.name) / ("real-" + name)
            root = base / "config"
            shutil.copytree(ROOT / "examples" / "research", root)
            raw = yaml.safe_load((root / "agents.yaml").read_text())
            (root / "project.yaml").write_text("id: publication-project\n")
            raw["project"]["network"]["initial_node_id"] = "a"
            raw["deployment"]["node_id"] = name
            raw["project"].setdefault("limits", {})["token_limit"] = 1000
            raw["deployment"]["instance_groups"]["coordination"]["count"] = 0  # This fixture transfers the master seat.
            raw["deployment"]["instance_groups"]["research_codex"]["count"] = (
                2 if name == "a" else 7
            )
            (root / "agents.yaml").write_text(yaml.safe_dump(raw, sort_keys=False))
            if name == "b":
                (root / "prompts" / "researcher.md").write_text(
                    "local researcher prompt"
                )
            config = load_project(root)
            store = SQLiteStore(base / "state.sqlite")
            state = StateService(config, store)
            key = SigningKey()
            node = NetworkNode(
                config,
                store,
                state,
                key,
                MemoryTransport(key.public, self.registry),
                nodes[0].join_info(name, key.public) if nodes else None,
                heartbeat_interval=3600,
            )
            self.nodes.append(node)
            self.stores.append(store)
            await node.start()
            nodes.append(node)
        a, b = nodes
        callbacks = []

        async def adopt(candidate):
            callbacks.append(candidate.common_version)

        b.on_config = adopt
        await a.state.initialize_goal()
        phase = await a.state.call("set_status", {"material":"goal","id":"project_goal","status":"研究与核验"},
                                   Principal("publication-project", "a", "operator", kind="user", admin=True))
        self.assertEqual("committed", phase["status"], phase)
        grant = {
            "kind": "admit",
            "model_admission": {
                "model": "test-model",
                "source": "test-controller",
                "selection": "registered_host",
            },
            "execution_id": "pub-drain",
            "instance_id": "research-active",
            "node_id": "b",
            "role_id": "researcher",
            "owner": "local",
            "tokens_reservation": 100,
            "seconds_reservation": 10,
        }
        self.assertEqual(
            (await b.state.submit_control_change(grant))["status"], "committed"
        )
        candidate_root = Path(self.tmp.name) / "publication-candidate"
        shutil.copytree(a.config.root, candidate_root)
        raw = yaml.safe_load((candidate_root / "agents.yaml").read_text())
        raw["project"]["limits"]["token_limit"] = 2000
        raw["project"]["master_node_id"] = "b"
        raw["project"]["network"]["mode"] = "centralized"
        raw["deployment"]["instance_groups"]["research_codex"]["count"] = 4
        (candidate_root / "agents.yaml").write_text(
            yaml.safe_dump(raw, sort_keys=False)
        )
        candidate = load_project(candidate_root)
        pending = await a.publish_config(candidate)
        self.assertEqual(pending["status"], "pending", pending)
        paused_head = a._head_summary()
        duplicate = await a.publish_config(candidate)
        self.assertEqual(pending["operation_id"],duplicate["operation_id"])
        self.assertEqual("pending",duplicate["status"])
        self.assertEqual(paused_head,a._head_summary())
        self.assertEqual(1,len(a.store.pending_publications()))
        local_root = Path(self.tmp.name) / "different-local-choice"
        shutil.copytree(candidate_root,local_root)
        local_change = yaml.safe_load((local_root/"agents.yaml").read_text())
        local_change["deployment"]["instance_groups"]["research_codex"]["count"] = 3
        (local_root/"agents.yaml").write_text(yaml.safe_dump(local_change,sort_keys=False))
        other_local = load_project(local_root)
        self.assertEqual(candidate.common_version,other_local.common_version)
        with self.assertRaises(ResearchError) as different:
            await a.publish_config(other_local)
        self.assertEqual("publication_busy",different.exception.code)
        self.assertEqual(pending["operation_id"],different.exception.details["operation_id"])
        self.assertEqual(
            (await a.state.control_snapshot())["project"]["status"], "paused"
        )
        another_root = Path(self.tmp.name) / "concurrent-publication"
        shutil.copytree(candidate_root, another_root)
        newer = yaml.safe_load((another_root / "agents.yaml").read_text())
        newer["project"]["limits"]["token_limit"] = 3000
        (another_root / "agents.yaml").write_text(
            yaml.safe_dump(newer, sort_keys=False)
        )
        with self.assertRaises(ResearchError) as busy:
            await a.publish_config(load_project(another_root))
        self.assertEqual(busy.exception.code, "publication_busy")
        self.assertNotEqual(a.state.common_version, candidate.common_version)
        await b.state.submit_control_change(
            {
                "kind": "settle",
                "execution_id": "pub-drain",
                "report_seq": 1,
                "usage": {"tokens": 50, "execution_seconds": 2},
                "finished": True,
                "release_slot": True,
            }
        )
        # The old poll is valid, but publication has already advanced the confirmed head.
        rpc = b.rpc
        versions = []
        async def publish_during_poll(member, method, payload):
            reply = await rpc(member, method, payload)
            if method == "status" and payload.get("probe"):
                versions.append(reply["common_version"])
                if len(versions) == 1:
                    await a._resume_publication()
            return reply
        with patch.object(b, "rpc", side_effect=publish_during_poll) as requests:
            self.assertTrue(await b.probe())
        self.assertEqual(2,len(set(versions)))
        self.assertEqual(candidate.common_version, versions[-1])
        self.assertFalse(any(c.args[1] in {"current_config","checkpoint_manifest"} for c in requests.await_args_list))
        self.assertEqual(a.state.common_version, candidate.common_version)
        self.assertEqual(b.state.common_version, candidate.common_version)
        self.assertEqual(a.config.groups["research_codex"]["count"], 4)
        self.assertEqual(b.config.groups["research_codex"]["count"], 7)
        self.assertEqual(
            b.config.read_text("prompts/researcher.md"), "local researcher prompt"
        )
        self.assertEqual(
            (await b.state.control_snapshot())["budget"]["token_limit"], 2000
        )
        self.assertEqual(
            (await b.state.control_snapshot())["project"]["master_node_id"], "b"
        )
        self.assertEqual(
            (await b.state.control_snapshot())["project"]["status"], "running"
        )
        self.assertEqual(callbacks, [candidate.common_version])
        # Stop while the second publication owns the temporary pause. A successful
        # config update must keep the operator's newer decision on both replicas.
        stopped_root = Path(self.tmp.name) / "stop-during-publication"
        for name, data in a.config._files.items():
            path = stopped_root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        raw = a.config.source_document("agents.yaml")
        raw["project"]["limits"]["token_limit"] = 2100
        (stopped_root / "agents.yaml").write_text(yaml.safe_dump(raw, sort_keys=False))
        newer = load_project(stopped_root)
        submit = a.state.submit_control_change
        async def stop_during_update(command,operation_id):
            if command.get("kind") == "config_update":
                stopped = await submit({"kind":"project_status","status":"stopped"},operation_id="operator-stop")
                self.assertEqual("committed",stopped["status"])
            return await submit(command,operation_id)
        with patch.object(a.state,"submit_control_change",side_effect=stop_during_update):
            self.assertEqual("committed",(await a.publish_config(newer))["status"])
        for node in (a,b):
            project = (await node.state.control_snapshot("project"))["project"]
            self.assertEqual("stopped",project["status"])
            self.assertNotIn("publication_pause",project)
            self.assertEqual(newer.common_version,node.state.common_version)
        self.assertEqual(a.mode, "centralized")
        self.assertEqual(b.committer.coordinator(), "a")
        self.assertEqual(a.join_info("next-node")["peers"][0]["node_id"], "a")
        with self.assertRaises(ResearchError):
            await b.publish_config(candidate)
        bypass = await a.state.submit_control_change(
            {"kind": "set_limits", "token_limit": 999999}
        )
        self.assertEqual(bypass["status"], "rejected")
        for node in nodes:
            self.assertTrue(await node.probe())

    async def test_interrupted_publication_restore_resumes_from_sqlite(self):
        a = await self.add("a")
        b = await self.add("b",a)
        sha = "0"*64
        meta = {"sha256":sha, "md5":"0"*32,"publisher":a.key.public,"common_version":"will-be-rejected"}
        job = {"phase":"draining","guard_pause":True,"metadata":meta,"resume_status":"running",
               "operation_id":"recover-publication"}
        a.store.put_local("publication_jobs",meta["common_version"],job)
        # This candidate no longer matches the package staged on the publisher.
        a.store.put_local("staged_publications",sha,{"metadata":{**meta,"md5":"1"*32},
                          "limits":{},"master_node_id":None})
        original = a.state.submit_control_change
        async def interrupted(command,operation_id):
            if operation_id.endswith(":restore"):
                raise asyncio.CancelledError()
            return await original(command,operation_id)
        with patch.object(a.state,"submit_control_change",side_effect=interrupted):
            with self.assertRaises(asyncio.CancelledError):
                await a._advance_publication(job)
        self.assertEqual("restoring", a.store.pending_publications()[0]["phase"])
        self.assertEqual("paused",(await a.state.control_snapshot("project"))["project"]["status"])
        self.assertEqual("rejected",a.store.operation_receipt(job["operation_id"])["status"])
        config, key, path = a.config,a.key,a.store.path
        await a.close()
        self.nodes.remove(a)
        a.store.close()
        self.stores.remove(a.store)
        store = SQLiteStore(path)
        self.stores.append(store)
        restarted = NetworkNode(config,store,StateService(config,store),key,MemoryTransport(key.public,self.registry),
                                heartbeat_interval=3600)
        self.nodes.append(restarted)
        await restarted.start()
        await restarted._resume_publication()
        self.assertFalse(store.pending_publications())
        self.assertEqual("rejected",store.get_local("publication_jobs",meta["common_version"])["phase"])
        self.assertEqual("committed",store.operation_receipt(job["operation_id"]+":restore")["status"])
        for n in (restarted,b):
            project = (await n.state.control_snapshot("project"))["project"]
            self.assertEqual("running",project["status"])
            self.assertNotIn("publication_pause",project)
        head = restarted._head_summary()
        await restarted._resume_publication()
        self.assertEqual(head,restarted._head_summary())

    async def test_deleted_database_cannot_recreate_genesis_with_old_key(self):
        root = Path(self.tmp.name) / "genesis"
        root.mkdir()
        config = make_config(root, "a", True)
        store = SQLiteStore(root / "first.sqlite")
        state = StateService(config, store)
        key_path = root / "endpoint.key"
        key = SigningKey.load(key_path, create=True)
        # A pre-existing identity alone is not an unused initialization authorization.
        config.raw["deployment"]["network"] = {"endpoint_key_ref": str(key_path)}
        node = NetworkNode(
            config,
            store,
            state,
            transport=MemoryTransport(key.public, self.registry),
            heartbeat_interval=3600,
        )
        self.nodes.append(node)
        self.stores.append(store)
        with self.assertRaises(ResearchError) as rejected:
            await node.start()
        self.assertEqual(rejected.exception.code, "genesis_already_consumed")
        self.assertIsNone(store.get_shared("network_view"))

    async def test_membership_control_cannot_bypass_invitation_and_ready_proof(self):
        a = await self.add("a")
        rogue = SigningKey()
        view = copy.deepcopy(a.committer.view())
        view["epoch"] += 1
        view["members"]["rogue"] = {
            "public_key": rogue.public,
            "contact": {
                "public_key": rogue.public,
                "endpoint_id": rogue.public,
                "addresses": ["memory:test"],
                "relay_url": None,
            },
        }
        result = await a.state.submit_control_change(
            {"kind": "network_membership", "view": view}
        )
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(set(a.committer.view()["members"]), {"a"})

    async def test_two_cores_cannot_share_one_project_endpoint_identity(self):
        a = await self.add("a")
        other_state = StateService(a.config, a.store)
        duplicate = NetworkNode(
            a.config,
            a.store,
            other_state,
            a.key,
            MemoryTransport(a.key.public, self.registry),
            heartbeat_interval=3600,
        )
        with self.assertRaises(ResearchError) as rejected:
            await duplicate.start()
        self.assertEqual(rejected.exception.code, "node_already_running")
        await duplicate.close()
        self.assertIs(self.registry[a.key.public], a.transport)
        self.assertTrue(await a.probe())

    async def test_consumed_genesis_survives_deleted_sqlite_database(self):
        root = Path(self.tmp.name) / "deleted-db"
        root.mkdir()
        config = make_config(root, "a", True)
        config.raw["deployment"]["network"] = {
            "endpoint_key_ref": str(root / "identity.key")
        }
        path = root / "project.sqlite"
        store = SQLiteStore(path)
        state = StateService(config, store)
        node = NetworkNode(config, store, state, heartbeat_interval=3600)
        node.transport = MemoryTransport(node.key.public, self.registry)
        await node.start()
        old_key = node.key.public
        self.assertTrue(node._genesis_marker.is_file())
        await node.close()
        store.close()
        for suffix in ("", "-wal", "-shm"):
            file = Path(str(path) + suffix)
            if file.exists():
                file.unlink()
        replacement = SQLiteStore(path)
        new_state = StateService(config, replacement)
        restarted = NetworkNode(config, replacement, new_state, heartbeat_interval=3600)
        restarted.transport = MemoryTransport(restarted.key.public, self.registry)
        self.nodes.append(restarted)
        self.stores.append(replacement)
        self.assertEqual(restarted.key.public, old_key)
        with self.assertRaises(ResearchError) as rejected:
            await restarted.start()
        self.assertEqual(rejected.exception.code, "genesis_already_consumed")
        self.assertIsNone(replacement.get_shared("network_view"))

    async def test_coordinator_restart_reuses_durable_votes_and_effects(self):
        a = await self.add("a")
        b = await self.add("b", a)
        c = await self.add("c", a)
        a.transport.blocked.add(c.key.public)
        with patch.object(a.committer, "_distribute", side_effect=ResearchError("interrupted", "test crash before application")):
            receipt = await self.write(a, "persist through process restart", "durable-op")
        self.assertEqual(receipt["status"], "unknown")
        position = a.committer.head()["position"] + 1
        vote = a.store.get_local("protocol_votes", str(position))
        self.assertEqual(vote["body"]["vote"], "YES")
        ai = self.nodes.index(a)
        si = self.stores.index(a.store)
        config = a.config
        key = a.key
        path = a.store.path
        await a.close()
        a.store.close()
        store = SQLiteStore(path)
        state = StateService(config, store)
        restarted = NetworkNode(
            config,
            store,
            state,
            key,
            MemoryTransport(key.public, self.registry),
            heartbeat_interval=3600,
        )
        self.nodes[ai] = restarted
        self.stores[si] = store
        await restarted.start()
        self.assertTrue(restarted.state.ready, restarted.status())
        result = await self.write(
            restarted, "persist through process restart", "durable-op"
        )
        self.assertEqual(result["status"], "committed")
        self.assertEqual(restarted.store.get_local("protocol_votes", str(position)), vote)
        self.assertTrue(
            all(len(n.store.list_records("discussion")) == 1 for n in self.nodes)
        )

    @unittest.skipUnless(
        importlib.util.find_spec("iroh"),
        "Official optional iroh wheel is not installed",
    )
    async def test_real_attachment_reuse_in_both_network_modes(self):
        from cordate.network.node import CHUNK
        for mode in ("centralized", "decentralized"):
            with self.subTest(mode=mode):
                def settings(config):
                    config.project["network"]["initial_node_id"] = mode + "-a"
                a = await self.add(mode + "-a", mode=mode, real=True, mutate=settings)
                b = await self.add(mode + "-b", a, mode=mode, real=True, mutate=settings)
                principal = Principal("test-project", b.node_id, "researcher", "uploader")
                data = b"x" * (CHUNK * 5 + 23)
                ref = b.state.import_content(data, "text/plain", principal)
                args = {"material": "discussion", "entry": {"domain": {"contribution": "shared result"}, "content_ref": ref}}
                with patch.object(b, "_read_chunk", wraps=b._read_chunk) as reads:
                    results = await asyncio.gather(*(b.state.call("append", args, principal, mode + "-file-" + str(i)) for i in range(2)))
                self.assertEqual(["committed", "committed"], [r["status"] for r in results])
                self.assertEqual(6, sum(call.args[0] == "content" for call in reads.call_args_list))
                c = await self.add(mode + "-c", a, mode=mode, real=True, mutate=settings)
                for node in (a, b, c):
                    self.assertEqual(data, (node.store.content_dir / ref["sha256"]).read_bytes())
                    self.assertEqual(2, len(node.store.list_records("discussion")))
                    self.assertEqual(a._head_summary(), node._head_summary())

    @unittest.skipUnless(
        importlib.util.find_spec("iroh"),
        "Official optional iroh wheel is not installed",
    )
    async def test_real_iroh_shared_file_and_new_member_checkpoint(self):
        def file_config(config):
            config.states["files"] = {
                "id": "files",
                "kind": "document",
                "record_types": ["file", "document"],
                "scope": "shared",
                "domain_fields": {"description": {"type": "string", "required": True}},
            }
            config.characters["researcher"]["permissions"]["read"]["files"] = {
                "records": "all"
            }
            config.characters["researcher"]["permissions"]["write"]["files"] = {
                "records": "all",
                "actions": ["append"],
            }

        a = await self.add("a", real=True, mutate=file_config)
        b = await self.add("b", a, real=True, mutate=file_config)
        principal = Principal("test-project", "b", "researcher", "file-uploader")
        data = b"large numerical output\n" * 35000
        ref = b.state.import_content(data, "text/plain", principal)
        result = await b.state.call(
            "append",
            {
                "material": "files",
                "entry": {
                    "record_type": "file",
                    "domain": {"description": "shared simulation"},
                    "content_ref": ref,
                },
            },
            principal,
        )
        self.assertEqual(result["status"], "committed", result)
        rid = result["result"]["record_ids"][0]
        reader = Principal("test-project", "a", "researcher", "file-reader")
        self.assertEqual(a.state.read_content("files", rid, reader)[0], data)
        c = await self.add("c", a, real=True, mutate=file_config)
        self.assertEqual(
            c.state.read_content(
                "files", rid, Principal("test-project", "c", "researcher", "reader-c")
            )[0],
            data,
        )
        private = b.state.import_content(b"private artifact", "text/plain", principal)
        with self.assertRaises(ResearchError):
            await a.rpc(
                "b",
                "content_chunk",
                {"sha256": private["sha256"], "offset": 0, "size": 100},
            )
        other = Principal("test-project", "b", "researcher", "other-instance")
        with self.assertRaises(ResearchError):
            await b.state.call(
                "append",
                {
                    "material": "files",
                    "entry": {
                        "record_type": "file",
                        "domain": {"description": "guessed hash"},
                        "content_ref": private,
                    },
                },
                other,
            )

    @unittest.skipUnless(
        importlib.util.find_spec("iroh"),
        "Official optional iroh wheel is not installed",
    )
    async def test_real_iroh_lan_two_nodes_join_and_unanimous_commit(self):
        a = await self.add("a", real=True)
        b = await self.add("b", a, real=True)
        self.assertIsNone(a.transport.contact()["relay_url"])
        self.assertIsNone(b.transport.contact()["relay_url"])
        result = await self.write(b, "actual QUIC loopback exchange")
        self.assertEqual(result["status"], "committed", result)
        self.assertEqual(
            a.store.list_records("discussion"), b.store.list_records("discussion")
        )
        self.assertEqual(a.committer.head()["hash"], b.committer.head()["hash"])


if __name__ == "__main__":
    unittest.main()
