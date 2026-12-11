"""File ownership and integrity across concurrent network transfers."""
import asyncio
from contextlib import closing
import hashlib
import os
import threading
import time
import unittest
from unittest.mock import patch

import test_network as fixtures
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.network import MemoryTransport, NetworkNode
from cordate.network.node import CHECKPOINT_DIRECT_DOWNLOADS, CHECKPOINT_TTL, CHUNK, REPLICA_RETRY_SECONDS
from cordate.network.security import create_publication, unb64
from cordate.state import SQLiteStore, StateService
from cordate.state.content import file_stamp
from cordate.util import canonical_json, digest


class CheckpointFileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = fixtures.NetworkTests()
        await self.f.asyncSetUp()
        self.addAsyncCleanup(self.f.asyncTearDown)

    async def publish_files(self,node,count,size):
        actor = Principal("test-project",node.node_id,"researcher","files")
        samples = {}
        for index in range(count):
            data = bytes([index]) * size
            ref = node.state.import_content(data,"application/octet-stream",actor)
            receipt = await node.state.call("append", {"material":"discussion","entry":{
                "domain":{"contribution":str(index)},"content_ref":ref}}, actor, f"file-{index}")
            self.assertEqual("committed",receipt["status"])
            samples[ref["sha256"]] = data
        return samples

    async def test_signed_checkpoint_version_lookup_uses_migrated_staging_index(self):
        a = await self.f.add("a", mode="centralized")
        b = await self.f.add("b", a, mode="centralized")
        inline = (await a._checkpoint_manifest(exact=True, inline_routes=True))["body"]
        self.assertNotIn("route_pages", inline)
        previous = digest("previous common configuration")
        bundle, _ = create_publication({"assets/example.txt":b"earlier configuration"},
                                       a.project_id, previous, a.key)
        meta = {key:bundle["body"][key] for key in ("sha256", "common_version")}

        with b.store.transaction():
            b.store.db.execute("DROP INDEX IF EXISTS staged_publication_versions")
            b.store.db.executemany("INSERT INTO local VALUES('staged_publications',?,?)",
                ((f"{i:064x}", canonical_json({"metadata":{"common_version":f"historical-{i}"},
                  "bundle":{"body":{"ciphertext":"x"*1024}}})) for i in range(4096)))
            b.store.put_local("staged_publications", meta["sha256"], {"metadata":meta, "bundle":bundle})
        with closing(SQLiteStore(b.store.path)) as upgraded:
            self.assertEqual(bundle, upgraded.get_local("staged_publications", meta["sha256"])["bundle"])

        known = a.key.envelope({**inline, "common_version":previous})
        missing = a.key.envelope({**inline, "common_version":digest("missing common configuration")})
        vm_batches = 0

        def steps():
            nonlocal vm_batches
            vm_batches += 1
            return 0

        b.store.db.set_progress_handler(steps, 100)
        try:
            self.assertEqual(previous, b._verified_checkpoint_manifest("a", known)["common_version"])
            with self.assertRaises(ResearchError) as rejected:
                b._verified_checkpoint_manifest("a", missing)
            self.assertEqual("config_mismatch", rejected.exception.code)
        finally:
            b.store.db.set_progress_handler(None, 0)
        # The existing connection observes the migrated schema on its first query.
        self.assertLessEqual(vm_batches, 10)

    async def test_checkpoint_verifies_each_file_identity_once_and_preserves_record_mime_types(self):
        from cordate.state import content

        a = await self.f.add("a", mode="centralized")
        b = await self.f.add("b", a, mode="centralized")
        c = await self.f.add("c", a, mode="centralized")
        a._unavailable.update(("b", "c"))
        actor = Principal("test-project", "a", "researcher", "author")
        files, saved = {}, {}
        for index, data in enumerate((b"one available file", b"another available file")):
            ref = a.state.import_content(data, "text/plain", actor)
            files[ref["sha256"]] = data
            for mime_type in ("text/plain", "application/octet-stream"):
                op = f"mime-{index}-{mime_type}"
                receipt = await a.state.call("append", {"material": "discussion", "entry": {
                    "domain": {"contribution": op}, "content_ref": {**ref, "mime_type": mime_type},
                }}, actor, op)
                self.assertEqual("committed", receipt["status"])
                saved[op] = (receipt, data, mime_type)

        verify_file = content.verify_file_digest
        for inline, replica in ((True, b), (False, c)):
            with self.subTest(inline=inline):
                signed = await a._checkpoint_manifest(exact=True, inline_routes=inline)
                self.assertEqual(not inline, signed["body"].get("route_pages") is True)
                replica.store.ensure_content_dir()
                replica.state._content_verifier.capacity = 1
                for sha, data in files.items():
                    (replica.store.content_dir / sha).write_bytes(data)
                checked = []

                def count(path, *args, **kwargs):
                    if path.parent == replica.store.content_dir and path.name in files:
                        checked.append(path.name)
                    return verify_file(path, *args, **kwargs)

                with (patch.object(content, "verify_file_digest", side_effect=count),
                      patch("cordate.network.node.CHECKPOINT_FILE_BATCH", 1)):
                    await replica._install_manifest("a", signed)
                self.assertCountEqual(files.keys(), checked)
                self.assertEqual(a._head_summary(), replica._head_summary())
                self.assertEqual(a.store.shared_digest(), replica.store.shared_digest())
                reader = Principal("test-project", replica.node_id, "researcher", "reader")
                for op, (receipt, data, mime_type) in saved.items():
                    self.assertEqual(receipt, replica.store.operation_receipt(op))
                    rid = receipt["result"]["record_ids"][0]
                    self.assertEqual((data, mime_type), replica.state.read_content("discussion", rid, reader))

    async def test_direct_checkpoint_downloads_other_files_while_one_file_is_stalled(self):
        a = await self.f.add("a",mode="centralized")
        b = await self.f.add("b",a,mode="centralized")
        a._unavailable.add("b")
        samples = await self.publish_files(a,16,160)
        signed = await a._checkpoint_manifest(exact=True)
        a._unavailable.discard("b")
        first = min(samples)
        rpc = b.rpc_contact
        saturated, others_done = asyncio.Event(), asyncio.Event()
        release_first, release_others = asyncio.Event(), asyncio.Event()
        active, completed = set(),set()
        peak = 0

        async def gated(peer,contact,method,payload):
            nonlocal peak
            if method != "content_chunk":
                return await rpc(peer,contact,method,payload)
            sha = payload["sha256"]
            active.add(sha)
            peak = max(peak,len(active))
            if len(active) == CHECKPOINT_DIRECT_DOWNLOADS:
                saturated.set()
            try:
                await (release_first if sha == first else release_others).wait()
                reply = await rpc(peer,contact,method,payload)
                completed.add(sha)
                if completed == samples.keys()-{first}:
                    others_done.set()
                return reply
            finally:
                active.remove(sha)

        with patch.object(b,"rpc_contact",gated):
            install = asyncio.create_task(b._install_manifest("a",signed))
            try:
                await asyncio.wait_for(saturated.wait(),2)
                release_others.set()
                await asyncio.wait_for(others_done.wait(),2)
                latest = await self.f.write(a,"after checkpoint","overlapping-write")
                self.assertEqual("committed",latest["status"])
                self.assertEqual({first},active)
                self.assertIsNone(b.store.operation_receipt("file-0"))
            finally:
                release_others.set()
                release_first.set()
                await install
        await b.synchronize()
        self.assertEqual(CHECKPOINT_DIRECT_DOWNLOADS,peak)
        self.assertEqual(a._head_summary(),b._head_summary())
        self.assertEqual(latest,b.store.operation_receipt("overlapping-write"))
        self.assertEqual(a.store.operation_receipt("file-0"),b.store.operation_receipt("file-0"))
        self.assertTrue(all((b.store.content_dir/sha).read_bytes()==data for sha,data in samples.items()))

    async def test_cancel_direct_downloads_drains_workers_and_retains_file_prefixes(self):
        a = await self.f.add("a",mode="centralized")
        b = await self.f.add("b",a,mode="centralized")
        a._unavailable.add("b")
        samples = await self.publish_files(a,8,CHUNK+17)
        signed = await a._checkpoint_manifest(exact=True)
        a._unavailable.discard("b")
        baseline = b._head_summary()
        rpc = b.rpc_contact
        paused,first_cleanup,draining,release = (asyncio.Event() for _ in range(4))
        held,stopped,interrupted = {},set(),set()

        async def gated(peer,contact,method,payload):
            if method == "content_chunk" and payload["offset"] == CHUNK:
                sha = payload["sha256"]
                held[sha] = asyncio.current_task()
                if len(held) == CHECKPOINT_DIRECT_DOWNLOADS:
                    paused.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.add(sha)
                    first_cleanup.set()
                    if len(stopped) == CHECKPOINT_DIRECT_DOWNLOADS:
                        draining.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        interrupted.add(sha)
                        raise
            return await rpc(peer,contact,method,payload)

        with patch.object(b,"rpc_contact",gated):
            install = asyncio.create_task(b._install_manifest("a",signed))
            try:
                await asyncio.wait_for(paused.wait(),2)
                # The transport may already have cancelled one outgoing request.
                next(iter(held.values())).cancel()
                await asyncio.wait_for(first_cleanup.wait(),2)
                install.cancel()
                await asyncio.wait_for(draining.wait(),2)
                install.cancel()
                self.assertFalse(install.done())
                self.assertTrue(b._install_lock.locked())
            finally:
                release.set()
                install.cancel()
                result, = await asyncio.gather(install,return_exceptions=True)
        self.assertIsInstance(result,asyncio.CancelledError)
        self.assertEqual(held.keys(),stopped)
        self.assertFalse(interrupted)
        self.assertEqual(baseline,b._head_summary())
        self.assertFalse(b._install_lock.locked())
        self.assertFalse(list(b.store.content_dir.glob("checkpoint-import-*")))
        self.assertTrue(all((b.store.content_dir/("download-"+sha)).stat().st_size==CHUNK for sha in held))
        restarts = []

        async def record(peer,contact,method,payload):
            if method == "content_chunk" and payload["offset"] == 0:
                restarts.append(payload["sha256"])
            return await rpc(peer,contact,method,payload)

        with patch.object(b,"rpc_contact",record):
            await b._install_manifest("a",signed)
        self.assertCountEqual(samples.keys()-held.keys(),restarts)
        self.assertEqual(a._head_summary(),b._head_summary())
        self.assertTrue(all((b.store.content_dir/sha).read_bytes()==data for sha,data in samples.items()))

    async def test_join_skips_offline_replica_and_tickets_until_the_retry_deadline(self):
        a = await self.f.add("a")
        samples = await self.publish_files(a,12,48)
        await self.f.add("b",a)
        rpc = NetworkNode.rpc_contact
        clock = None
        primary, replicas, handshakes, tickets = [], [], [], []
        async def observe(node,peer,contact,method,payload):
            nonlocal clock
            if node.node_id == "c":
                if peer == "b" and method == "checkpoint_replica":
                    clock = node._clock()
                    node._clock = lambda: clock
                    handshakes.append(peer)
                    raise ResearchError("peer_unreachable","offline replica")
                if method == "checkpoint_content_ticket":
                    tickets.append(payload["sha256"])
                elif method == "checkpoint_content_tickets":
                    tickets.extend(payload["hashes"])
                if method == "content_chunk":
                    if peer == "a":
                        primary.append(payload["sha256"])
                        if len(primary) == 1:
                            clock += REPLICA_RETRY_SECONDS - 1
                        elif len(primary) == 5:
                            clock += 1
                    else:
                        replicas.append(payload["sha256"])
            return await rpc(node,peer,contact,method,payload)
        with patch.object(NetworkNode,"rpc_contact",observe):
            c = await self.f.add("c",a)
        self.assertEqual(["b"],handshakes)
        self.assertEqual(5,len(primary))
        self.assertEqual(7,len(replicas))
        self.assertEqual(replicas,tickets)
        self.assertEqual(set(samples),set(primary+replicas))
        self.assertTrue(all((c.store.content_dir/sha).read_bytes()==data for sha,data in samples.items()))
        self.assertEqual({},c._checkpoint_routes)

    async def test_late_replica_failure_keeps_new_address_and_resumes_the_interrupted_file(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        c = await self.f.add("c",a)
        a._unavailable.add("c")
        samples = await self.publish_files(a,4,CHUNK+31)
        a._unavailable.discard("c")
        new_route = {**b.transport.contact(),"addresses":["memory:renewed"]}
        original = c.rpc_contact
        attempted, primary = [], []
        interrupted = None
        async def observe(peer,contact,method,payload):
            nonlocal interrupted
            if method == "content_chunk":
                sha, offset = payload["sha256"],payload["offset"]
                if peer == "b":
                    attempted.append((sha,offset,contact))
                    if interrupted is None and offset:
                        interrupted = sha
                        with patch.object(b.transport,"contact",return_value=new_route):
                            await b.rpc("c","status",{"summary_only":True})
                        raise ResearchError("peer_unreachable","old address timed out")
                else:
                    primary.append((sha,offset))
            return await original(peer,contact,method,payload)
        with patch.object(c,"rpc_contact",observe):
            await c._install_manifest("a",await a._checkpoint_manifest(exact=True))
        self.assertEqual([(interrupted,CHUNK)],primary)
        self.assertEqual(8,len(attempted))
        self.assertTrue(all(route==new_route for _,_,route in attempted[2:]))
        self.assertEqual(a._head_summary(),c._head_summary())
        self.assertTrue(all((c.store.content_dir/sha).read_bytes()==data for sha,data in samples.items()))

    async def test_missing_one_file_does_not_skip_healthy_replica_for_other_files(self):
        a = await self.f.add("a")
        samples = await self.publish_files(a,6,160)
        b = await self.f.add("b",a)
        missing = min(samples)
        (b.store.content_dir/missing).unlink()
        with patch.object(a,"_read_chunk",wraps=a._read_chunk) as primary, patch.object(
                b,"_read_chunk",wraps=b._read_chunk) as replica:
            c = await self.f.add("c",a)
        self.assertEqual([missing],[call.args[1]["sha256"] for call in primary.call_args_list if call.args[0]=="content"])
        self.assertEqual(set(samples),{call.args[1]["sha256"] for call in replica.call_args_list if call.args[0]=="content"})
        self.assertEqual(a._head_summary(),c._head_summary())

    async def test_ticket_pages_skip_files_already_present_and_batch_warm_verification(self):
        a = await self.f.add("a")
        samples = await self.publish_files(a,70,100)
        await self.f.add("b",a)
        existing = set(sorted(samples)[::3])
        install, rpc = NetworkNode._install_manifest, NetworkNode.rpc_contact
        issued, downloaded = [], []
        async def preload(node,source,manifest):
            if node.node_id == "c":
                for i,sha in enumerate(sorted(existing)):
                    (node.store.content_dir/sha).write_bytes(samples[sha])
                    if i%2:
                        node.state._content_exists({"sha256":sha,"size":100})
            return await install(node,source,manifest)
        async def count(node,name,contact,method,payload):
            result = await rpc(node,name,contact,method,payload)
            if node.node_id == "c":
                if method == "checkpoint_content_ticket":
                    issued.append([payload["sha256"]])
                if method == "checkpoint_content_tickets":
                    issued.append(list(result))
                if method == "content_chunk":
                    downloaded.append(payload["sha256"])
            return result
        with patch.object(NetworkNode,"_install_manifest",preload), patch.object(NetworkNode,"rpc_contact",count):
            c = await self.f.add("c",a)
        self.assertEqual(4,len(issued))
        self.assertEqual(1,len(issued[0]))
        missing = samples.keys()-existing
        self.assertCountEqual([key for batch in issued for key in batch],missing)
        self.assertCountEqual(downloaded,missing)
        signed = await a._checkpoint_manifest(exact=True)
        with patch.object(c,"_checkpoint_file_page",wraps=c._checkpoint_file_page) as pages, patch.object(
                c,"_ensure_content",side_effect=AssertionError("unnecessary file check")):
            await c._install_manifest("a",signed)
        self.assertEqual([32,32,6],[len(call.args[0]) for call in pages.call_args_list])
        # A replacement with the same size and mtime must still enter full verification.
        key = next(iter(existing))
        path = c.store.content_dir/key
        stamp = path.stat()
        replacement = path.with_name("replacement-fixture")
        replacement.write_bytes(b"x"*100)
        os.utime(replacement,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
        replacement.replace(path)
        downloaded.clear()
        with patch.object(NetworkNode,"rpc_contact",count):
            await c._install_manifest("a",signed)
        self.assertEqual([key],downloaded)
        self.assertTrue(all((c.store.content_dir/key).read_bytes()==data for key,data in samples.items()))

    async def test_expired_prefetched_ticket_renews_one_file_and_keeps_its_prefix(self):
        a = await self.f.add("a")
        samples = await self.publish_files(a,4,CHUNK+7)
        b = await self.f.add("b",a)
        rpc, verify, issue = NetworkNode.rpc_contact, b._verify_transfer_ticket, a._transfer_ticket
        target, later = None, None
        singles, offsets = [], []
        async def watch(node,name,contact,method,payload):
            nonlocal target
            if node.node_id == "c" and method == "content_chunk" and payload["sha256"] == target:
                offsets.append((name,payload["offset"]))
            result = await rpc(node,name,contact,method,payload)
            if node.node_id == "c":
                if method == "checkpoint_content_tickets":
                    target = payload["hashes"][-1]
                if method == "checkpoint_content_ticket":
                    singles.append(payload["sha256"])
            return result
        def wait_for_later_file(sender,public,payload,kind):
            nonlocal later
            if payload["sha256"] == target and payload.get("offset") == CHUNK:
                if later is None:
                    later = payload["transfer_ticket"]["body"]["expires"]+1
                with patch("cordate.network.node.time.time",return_value=later):
                    return verify(sender,public,payload,kind)
            return verify(sender,public,payload,kind)
        def renew(kind,sender,public,sha):
            if sha == target and later is not None:
                with patch("cordate.network.node.time.time",return_value=later):
                    return issue(kind,sender,public,sha)
            return issue(kind,sender,public,sha)
        with patch.object(NetworkNode,"rpc_contact",watch), patch.object(b,"_verify_transfer_ticket",wait_for_later_file), patch.object(
                a,"_transfer_ticket",renew):
            c = await self.f.add("c",a)
        self.assertEqual(2,len(singles))
        self.assertEqual(target,singles[-1])
        self.assertEqual([("b",0),("b",CHUNK),("b",CHUNK)],offsets)
        self.assertTrue(all((c.store.content_dir/sha).read_bytes()==data for sha,data in samples.items()))

    async def test_slow_transfer_refreshes_other_aged_tickets_as_one_page(self):
        a = await self.f.add("a")
        samples = await self.publish_files(a,5,CHUNK+1)
        await self.f.add("b",a)
        now = a._clock()
        singles, batches, blocks = [], [], []
        rpc = NetworkNode.rpc_contact
        async def advance(node,name,contact,method,payload):
            nonlocal now
            if node.node_id != "c":
                return await rpc(node,name,contact,method,payload)
            node._clock = lambda: now
            result = await rpc(node,name,contact,method,payload)
            if method=="checkpoint_content_ticket":
                singles.append(payload["sha256"])
            if method=="checkpoint_content_tickets":
                batches.append(payload["hashes"])
            if method=="content_chunk":
                self.assertEqual("b",name)
                blocks.append((payload["sha256"],payload["offset"]))
                if len(blocks)==3:
                    now += CHECKPOINT_TTL/2
            return result
        with patch.object(NetworkNode,"rpc_contact",advance):
            c = await self.f.add("c",a)
        self.assertEqual([4,3],[len(page) for page in batches])
        self.assertEqual(batches[0][1:],batches[1])
        self.assertEqual([blocks[0][0],batches[0][0]],singles)
        self.assertEqual(10,len(blocks))
        self.assertTrue(all((c.store.content_dir/sha).read_bytes()==data for sha,data in samples.items()))

    async def test_cancel_local_file_page_drains_current_check_then_skips_the_rest(self):
        a = await self.f.add("a")
        await self.publish_files(a,8,128)
        b = await self.f.add("b",a)
        signed = await a._checkpoint_manifest(exact=True)
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        check = b.state._content_exists
        def paused(ref):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError("Attachment verification was not released")
            return check(ref)
        with patch.object(b.state,"_content_exists",side_effect=paused) as checks:
            task = asyncio.create_task(b._install_manifest("a",signed))
            try:
                await asyncio.wait_for(entered.wait(),2)
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(.01)
                    self.assertFalse(task.done())
                    self.assertTrue(b._install_lock.locked())
            finally:
                release.set()
                result, = await asyncio.gather(task,return_exceptions=True)
            self.assertIsInstance(result,asyncio.CancelledError)
            self.assertEqual(1,checks.call_count)
        self.assertFalse(b._install_lock.locked())
        self.assertFalse(list(b.store.content_dir.glob("checkpoint-import-*")))

    async def test_join_without_batch_capability_uses_single_file_tickets(self):
        a = await self.f.add("a")
        samples = await self.publish_files(a,5,80)
        await self.f.add("b",a)
        offer = a._join_offer
        async def older(*args,**kwargs):
            reply = await offer(*args,**kwargs)
            body = dict(reply["manifest"]["body"])
            body.pop("content_ticket_batch",None)
            return {**reply,"manifest":a.key.envelope(body)}
        with patch.object(a,"_join_offer",older), patch.object(a,"_dispatch",wraps=a._dispatch) as methods:
            c = await self.f.add("c",a)
        called = [call.args[2] for call in methods.await_args_list]
        self.assertEqual(0,called.count("checkpoint_content_tickets"))
        self.assertEqual(5,called.count("checkpoint_content_ticket"))
        self.assertTrue(all((c.store.content_dir/sha).read_bytes()==data for sha,data in samples.items()))

    async def test_active_checkpoint_and_attachment_renew_across_multiple_guest_leases(self):
        a = await self.f.add("a")
        data = b"x"*(5*CHUNK+7)
        actor = Principal("test-project","a","researcher","files")
        ref = a.state.import_content(data,"application/octet-stream",actor)
        receipt = await a.state.call("append",{"material":"discussion","entry":{
            "domain":{"contribution":"y"*(3*CHUNK)},"content_ref":ref}},actor,"long-transfer")
        self.assertEqual("committed",receipt["status"])
        b = await self.f.add("b",a)
        elapsed, wall = 0, time.time()
        clocks = {}
        def set_clock(node):
            if node.node_id not in clocks:
                clocks[node.node_id] = node._clock
                node._clock = lambda: clocks[node.node_id]()+elapsed
        set_clock(a)
        set_clock(b)
        rpc, issue, verify = NetworkNode.rpc_contact, a._transfer_ticket, b._verify_transfer_ticket
        requests, parts = [], {"checkpoint_chunk":[], "content_chunk":[]}
        async def advance(node,name,contact,method,payload):
            nonlocal elapsed
            set_clock(node)
            result = await rpc(node,name,contact,method,payload)
            if node.node_id == "c":
                if method in parts:
                    self.assertEqual("b",name)
                    parts[method].append(payload["offset"])
                    elapsed += CHECKPOINT_TTL//4
                if method in ("checkpoint_read_ticket","checkpoint_content_ticket"):
                    requests.append((method,elapsed))
            return result
        def issuer(*args,**kwargs):
            with patch("cordate.network.node.time.time",return_value=wall+elapsed):
                return issue(*args,**kwargs)
        def verifier(*args,**kwargs):
            with patch("cordate.network.node.time.time",return_value=wall+elapsed):
                return verify(*args,**kwargs)
        with patch.object(a,"_transfer_ticket",issuer), patch.object(b,"_verify_transfer_ticket",verifier), patch.object(
                NetworkNode,"rpc_contact",advance):
            c = await self.f.add("c",a)
        self.assertGreaterEqual(len(parts["checkpoint_chunk"]),6)
        self.assertEqual(6,len(parts["content_chunk"]))
        for offsets in parts.values():
            self.assertEqual(list(range(0,len(offsets)*CHUNK,CHUNK)),offsets)
        self.assertGreaterEqual(sum(method=="checkpoint_read_ticket" for method,_ in requests),2)
        self.assertEqual(3,sum(method=="checkpoint_content_ticket" for method,_ in requests))
        self.assertEqual(data,(c.store.content_dir/ref["sha256"]).read_bytes())
        self.assertEqual(receipt,c.store.operation_receipt("long-transfer"))
        self.assertEqual(a._head_summary(),c._head_summary())

    async def test_same_address_announcement_resumes_replica_before_retry_deadline(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        c = await self.f.add("c",a)
        a._unavailable.add("c")
        await self.publish_files(a,4,80)
        a._unavailable.discard("c")
        original = c.rpc_contact
        from_replica, from_primary = [], []
        async def recovered(peer,contact,method,payload):
            if method == "content_chunk" and peer == "b":
                from_replica.append(payload["sha256"])
                if len(from_replica)==1:
                    raise ResearchError("peer_unreachable","brief disconnection")
            result = await original(peer,contact,method,payload)
            if method == "content_chunk" and peer == "a":
                from_primary.append(payload["sha256"])
                await b.rpc("c","status",{"summary_only":True})
            return result
        with patch.object(c,"_clock",return_value=c._clock()), patch.object(c,"rpc_contact",recovered):
            await c._install_manifest("a",await a._checkpoint_manifest(exact=True))
        self.assertEqual(4,len(from_replica))
        self.assertEqual([from_replica[0]],from_primary)

    async def test_confirmed_departure_during_a_file_prevents_more_requests_to_that_member(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        c = await self.f.add("c",a)
        samples = await self.publish_files(a,2,CHUNK+13)
        for sha in samples:
            (c.store.content_dir/sha).unlink()
        signed = await a._checkpoint_manifest(exact=True)
        replica, primary = [], []
        original = c.rpc_contact
        async def depart(peer,contact,method,payload):
            result = await original(peer,contact,method,payload)
            if method=="content_chunk":
                entry = (payload["sha256"],payload["offset"])
                if peer=="b":
                    replica.append(entry)
                    if len(replica)==1:
                        self.assertEqual("committed",(await b.leave())["status"])
                        self.assertNotIn("b",c.membership_snapshot().view["members"])
                else:
                    primary.append(entry)
            return result
        with patch.object(c,"rpc_contact",depart):
            await c._install_manifest("a",signed)
        self.assertEqual(1,len(replica))
        self.assertEqual((replica[0][0],CHUNK),primary[0])
        self.assertEqual(3,len(primary))
        self.assertEqual(a._head_summary(),c._head_summary())
        self.assertTrue(all((c.store.content_dir/sha).read_bytes()==data for sha,data in samples.items()))

    async def test_switch_to_centralized_between_chunks_uses_primary_for_remaining_data(self):
        a = await self.f.add("a")
        samples = await self.publish_files(a,3,CHUNK+7)
        await self.f.add("b",a)
        rpc = NetworkNode.rpc_contact
        replica, primary, tickets = [], [], []
        async def switch(node,peer,contact,method,payload):
            result = await rpc(node,peer,contact,method,payload)
            if node.node_id == "c":
                if method == "checkpoint_content_ticket":
                    tickets.append(payload["sha256"])
                elif method == "checkpoint_content_tickets":
                    tickets.extend(payload["hashes"])
                if method == "content_chunk":
                    entry = (payload["sha256"],payload["offset"])
                    if peer == "b":
                        replica.append(entry)
                        node.mode = "centralized"
                    else:
                        primary.append(entry)
            return result
        with patch.object(NetworkNode,"rpc_contact",switch):
            c = await self.f.add("c",a)
        self.assertEqual(1,len(replica))
        sha, offset = replica[0]
        self.assertEqual(0,offset)
        self.assertEqual([sha],tickets)
        self.assertEqual((sha,CHUNK),primary[0])
        self.assertEqual(5,len(primary))
        self.assertTrue(all((c.store.content_dir/key).read_bytes()==data for key,data in samples.items()))

    async def test_checksum_retry_depends_on_a_saved_prefix(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        c = await self.f.add("c",a)
        data = bytes(range(64))
        actor = Principal("test-project","a","researcher","files")
        ref = a.state.import_content(data,"application/octet-stream",actor)
        result = await a.state.call("append",{"material":"discussion","entry":{
            "domain":{"contribution":"bytes"},"content_ref":ref}},actor,"bytes")
        self.assertEqual("committed",result["status"])
        sha = ref["sha256"]
        (b.store.content_dir/sha).unlink()
        (a.store.content_dir/sha).write_bytes(bytes(len(data)))
        destination = c.store.content_dir/"verified-copy"
        peers = [("b",b.transport.contact())]
        for prefix, offsets in ((b"",[0]),(b"incomplete",[10,0])):
            (c.store.content_dir/("download-"+sha)).write_bytes(prefix)
            with patch.object(a,"_read_chunk",wraps=a._read_chunk) as reads, self.assertRaises(ResearchError) as failure:
                await c._fetch_verified("a","content_chunk",ref,{},peers,destination)
            self.assertEqual("checkpoint_checksum",failure.exception.code)
            self.assertEqual(offsets,[call.args[1]["offset"] for call in reads.call_args_list])
            self.assertFalse(destination.exists())
            self.assertFalse((c.store.content_dir/("download-"+sha)).exists())

    async def test_checkpoint_import_and_attachment_can_consume_identical_bytes_concurrently(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        manifest = await a._checkpoint_manifest(exact=True)
        sha = manifest["body"]["sha256"]
        backup = (a.store.content_dir / ("checkpoint-"+sha)).read_bytes()
        author = Principal("test-project","a","researcher","archivist")
        ref = a.state.import_content(backup,"application/octet-stream",author)
        self.assertEqual(sha,ref["sha256"])
        a.transport.blocked.add(b.key.public)
        saved = await a.state.call("append",{"material":"discussion","entry":{
            "domain":{"contribution":"checkpoint backup"},"content_ref":ref}},author,"backup")
        self.assertEqual("committed",saved["status"])
        a.transport.blocked.clear()
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        original = SQLiteStore.import_checkpoint
        def held(store,path,*args,**kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(4):
                raise TimeoutError("Checkpoint import did not resume")
            return original(store,path,*args,**kwargs)
        with patch.object(SQLiteStore,"import_checkpoint",held):
            installing = asyncio.create_task(b._install_manifest("a",manifest))
            try:
                await asyncio.wait_for(entered.wait(),2)
                await b.prepare_contents(a.store.operation("backup")["command"],source="a")
                self.assertEqual(backup,(b.store.content_dir/sha).read_bytes())
            finally:
                release.set()
                await installing
        self.assertEqual(manifest["body"]["head"],b._head_summary())
        self.assertEqual(backup,(b.store.content_dir/("checkpoint-"+sha)).read_bytes())

    async def test_concurrent_network_checks_hash_a_cold_shared_attachment_once(self):
        a = await self.f.add("a")
        author = Principal("test-project","a","researcher","archivist")
        ref = a.state.import_content(b"large measurement"*65536,"application/octet-stream",author)
        a.state._content_verifier._verified.clear()
        command = {"kind":"state","principal":author.to_dict(),"args":{"entry":{"content_ref":ref}}}
        entered,release = asyncio.Event(),threading.Event()
        loop = asyncio.get_running_loop()
        original = hashlib.file_digest
        def slow(stream,algorithm):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(3):
                raise TimeoutError("Digest worker did not resume")
            return original(stream,algorithm)
        with patch("hashlib.file_digest",side_effect=slow) as hashes:
            checks = [asyncio.create_task(a.prepare_contents(command)) for _ in range(8)]
            try:
                await asyncio.wait_for(entered.wait(),2)
                await asyncio.sleep(.04)
            finally:
                release.set()
                await asyncio.gather(*checks)
            self.assertEqual(1,hashes.call_count)

    async def test_legacy_checkpoint_hash_is_shared_and_allows_writes_and_cleanup(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        signed = await a._checkpoint_manifest(exact=True)
        sha = signed["body"]["sha256"]
        path = a.store.content_dir / ("checkpoint-"+sha)
        data = path.read_bytes()
        old = time.time()-7200
        os.utime(path,(old,old))
        stat = path.stat()
        a.store.put_local("checkpoints",sha,{"path":str(path),"size":len(data),
                          "stamp":[stat.st_mtime_ns,stat.st_ctime_ns]})
        loop = asyncio.get_running_loop()
        event_thread = threading.get_ident()
        entered, release = asyncio.Event(), threading.Event()
        original = hashlib.file_digest
        def slow(stream,algorithm):
            self.assertNotEqual(event_thread,threading.get_ident())
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(4):
                raise TimeoutError("Checkpoint verification did not resume")
            return original(stream,algorithm)
        with patch("hashlib.file_digest",side_effect=slow) as hashed:
            current = asyncio.create_task(a._checkpoint_manifest(exact=True))
            reads = []
            try:
                await asyncio.wait_for(entered.wait(),2)
                reads = [asyncio.create_task(b.rpc("a","checkpoint_chunk",{"sha256":sha,"size":16})) for _ in range(4)]
                a._next_cache_sweep = 0
                await a._prune_transfer_cache()
                self.assertTrue(path.exists())
                self.assertEqual("committed",(await self.f.write(a))["status"])
            finally:
                release.set()
                manifest, *chunks = await asyncio.gather(current,*reads)
        self.assertEqual(1,hashed.call_count)
        self.assertEqual(a._head_summary(),manifest["body"]["head"])
        self.assertTrue(all(unb64(c["data"]) == data[:16] for c in chunks))
        meta = a.store.get_local("checkpoints",sha)
        self.assertEqual(list(file_stamp(path.stat())),meta["stamp"])
        self.assertGreater(meta["last_used"],old)
        a._next_cache_sweep = 0
        await a._prune_transfer_cache()
        self.assertTrue(path.is_file())

    async def test_checkpoint_cleaner_preserves_a_full_idle_lease_after_an_unsampled_read(self):
        from cordate.network.node import CHECKPOINT_TTL, CACHE_SWEEP_INTERVAL
        a = await self.f.add("a")
        sha = (await a._checkpoint_manifest())["body"]["sha256"]
        path = a.store.content_dir / ("checkpoint-"+sha)
        baseline = path.stat().st_mtime
        with patch("cordate.network.node.time.time",return_value=baseline+CACHE_SWEEP_INTERVAL-1):
            with patch.object(a.store,"put_local",wraps=a.store.put_local) as persisted:
                await a._dispatch("a",a.key.public,"checkpoint_chunk",{"sha256":sha,"size":1})
                self.assertFalse(any(c.args[0]=="checkpoints" for c in persisted.call_args_list))
        for elapsed, keep in ((CHECKPOINT_TTL+1,True),(CHECKPOINT_TTL+CACHE_SWEEP_INTERVAL+1,False)):
            with patch("cordate.network.node.time.time",return_value=baseline+elapsed):
                a._next_cache_sweep = 0
                await a._prune_transfer_cache()
            self.assertEqual(keep,path.exists())

    async def test_replaced_checkpoint_is_not_cached_after_worker_returns(self):
        a = await self.f.add("a")
        sha = (await a._checkpoint_manifest())["body"]["sha256"]
        path = a.store.content_dir / ("checkpoint-"+sha)
        data = path.read_bytes()
        os.utime(path,(time.time()-10,)*2)
        from cordate.state.content import verify_file_digest
        replaced = path.with_name("replacement")
        def finish_old(*args):
            verify_file_digest(*args)
            replaced.write_bytes(bytes(len(data)))
            replaced.replace(path)
        with patch("cordate.network.node.verify_file_digest",side_effect=finish_old):
            with self.assertRaises(ResearchError) as denied:
                await a._dispatch("a",a.key.public,"checkpoint_chunk",{"sha256":sha,"size":1})
        self.assertEqual("checkpoint_expired",denied.exception.code)
        self.assertNotEqual(list(file_stamp(path.stat())),a.store.get_local("checkpoints",sha)["stamp"])
        with patch("hashlib.file_digest",wraps=hashlib.file_digest) as hashed:
            checks = await asyncio.gather(*(a._renew_checkpoint(sha) for _ in range(6)))
            self.assertEqual([False]*6,checks)
            self.assertEqual(1,hashed.call_count)
        self.assertEqual(sha,(await a._checkpoint_manifest())["body"]["sha256"])
        self.assertEqual(data,path.read_bytes())
        self.assertNotIn("invalid_stamp",a.store.get_local("checkpoints",sha))

    async def test_repeated_import_cancel_waits_for_reader_before_scavenging_its_directory(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        signed = await a._checkpoint_manifest()
        entered,release = asyncio.Event(),threading.Event()
        loop = asyncio.get_running_loop()
        original = SQLiteStore.import_checkpoint
        ran = []
        def slow(store,path,*,stopped,**options):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(4):
                raise TimeoutError("Staging reader did not resume")
            try:
                original(store,path,stopped=stopped,**options)
            except InterruptedError:
                ran.append(store.get_shared("protocol_head"))
                raise
        before = b._head_summary()
        with patch.object(SQLiteStore,"import_checkpoint",slow):
            installing = asyncio.create_task(b._install_manifest("a",signed))
            try:
                await asyncio.wait_for(entered.wait(),2)
                for _ in range(2):
                    installing.cancel()
                    await asyncio.sleep(.01)
                    self.assertFalse(installing.done())
                    self.assertTrue(list(b.store.content_dir.glob("checkpoint-import-*/checkpoint.ndjson")))
            finally:
                release.set()
                end, = await asyncio.gather(installing,return_exceptions=True)
        self.assertIsInstance(end,asyncio.CancelledError)
        self.assertEqual([None],ran)
        self.assertEqual(before,b._head_summary())
        self.assertFalse(list(b.store.content_dir.glob("checkpoint-import-*")))

    async def test_failed_start_drains_export_after_its_request_disconnects(self):
        a = await self.f.add("a")
        await a.close()
        transport = MemoryTransport(a.key.public,self.f.registry)
        restarted = NetworkNode(a.config,a.store,StateService(a.config,a.store),a.key,transport)
        self.f.nodes.append(restarted)
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        stopping = asyncio.Event()
        export, close = a.store.export_checkpoint, transport.close

        def held(*args,**kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(4):
                raise TimeoutError("Export did not resume")
            return export(*args,**kwargs)

        async def interrupted():
            request = asyncio.create_task(restarted._checkpoint_manifest(exact=True))
            await asyncio.wait_for(entered.wait(),2)
            request.cancel()
            await asyncio.gather(request,return_exceptions=True)
            raise ResearchError("startup_failed","Reconnect the endpoint")

        async def stopped():
            await close()
            stopping.set()

        with patch.object(a.store,"export_checkpoint",side_effect=held), patch.object(
                restarted,"_connect",side_effect=interrupted), patch.object(transport,"close",side_effect=stopped):
            starting = asyncio.create_task(restarted.start())
            try:
                await asyncio.wait_for(stopping.wait(),2)
                await asyncio.sleep(.02)
                self.assertFalse(starting.done())
                self.assertIsNotNone(restarted._lock_fd)
            finally:
                release.set()
                result, = await asyncio.gather(starting,return_exceptions=True)
        self.assertIsInstance(result,ResearchError)
        self.assertEqual("startup_failed",result.code)
        self.assertTrue(restarted._checkpoint_build.done())
        self.assertIsNone(restarted._lock_fd)
        self.assertFalse(list(a.store.content_dir.glob("checkpoint-stage_*")))
