"""Offline peer transfers must share bandwidth without owning the arbiter heartbeat."""
import asyncio
import threading
import unittest
from unittest.mock import patch

import test_network as fixtures
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.network import MemoryTransport, NetworkNode
from cordate.network.directory import Membership
from cordate.network.node import CHUNK, OFFLINE_PEERS_PER_PROBE
from cordate.state import SQLiteStore, StateService


class DraftProbeLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = fixtures.NetworkTests()
        await self.f.asyncSetUp()
        self.addAsyncCleanup(self.f.asyncTearDown)

    @staticmethod
    def enable(config):
        config.states["discussion"]["offline_append"] = True

    async def partition(self, interval=3600):
        a = await self.f.add("a",mutate=self.enable)
        b = await self.f.add("b",a,mutate=self.enable)
        c = await self.f.add("c",a,mutate=self.enable,heartbeat_interval=interval)
        a.transport.blocked.update((b.key.public,c.key.public))
        self.assertFalse(await b.probe())
        actor = Principal("test-project","b","researcher","author")
        data = b"z"*(3*CHUNK+17)
        ref = b.state.import_content(data,"application/octet-stream",actor)
        rc = await b.state.call("append",{"material":"discussion","entry":{
            "domain":{"contribution":"offline measurement"},"content_ref":ref}},actor,"draft")
        self.assertEqual("saved_locally",rc["status"])
        return a,b,c,data,ref

    async def test_periodic_probe_recovers_while_a_chunk_is_stalled_and_next_partition_resumes(self):
        a,b,c,data,ref = await self.partition(.10)
        hit, recovered, stopped, release = (asyncio.Event() for _ in range(4))
        rpc = c.rpc
        offsets, challenges = [], []
        async def observed(peer,method,payload):
            if peer=="b" and method=="content_chunk":
                offsets.append(payload["offset"])
                if len(offsets)==2:
                    hit.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        stopped.set()
                        raise
            reply = await rpc(peer,method,payload)
            if peer=="a" and method=="status" and payload.get("probe"):
                challenges.append(payload["challenge"])
                if hit.is_set():
                    recovered.set()
            return reply
        with patch.object(c,"rpc",observed):
            try:
                await asyncio.wait_for(hit.wait(),3)
                self.assertFalse(c.state.ready)
                self.assertFalse(await asyncio.wait_for(c.probe(),1))
                self.assertEqual([0,CHUNK],offsets)
                a.transport.blocked.remove(c.key.public)
                # No manual probe. A scheduled heartbeat must send another signed challenge.
                await asyncio.wait_for(recovered.wait(),2)
                await asyncio.wait_for(stopped.wait(),2)
                self.assertTrue(c.state.ready)
                self.assertEqual([0,CHUNK],offsets)
                self.assertEqual(CHUNK,(c.store.content_dir/("download-"+ref["sha256"])).stat().st_size)
                self.assertIsNone(c.store.operation("draft"))
                self.assertFalse(c.store.has_content_access(ref["sha256"],{"kind":"instance","id":"author"}))
            finally:
                release.set()
            a.transport.blocked.add(c.key.public)
            async with asyncio.timeout(4):
                while c.store.operation("draft") is None:
                    await asyncio.sleep(.01)
            self.assertEqual([0,CHUNK,CHUNK,2*CHUNK,3*CHUNK],offsets)
            self.assertEqual(b.store.operation("draft"),c.store.operation("draft"))
            self.assertEqual(data,(c.store.content_dir/ref["sha256"]).read_bytes())
            a.transport.blocked.remove(c.key.public)
            async with asyncio.timeout(4):
                while c.store.operation_receipt("draft") is None:
                    await asyncio.sleep(.01)
            self.assertEqual(c.store.operation_receipt("draft"),a.store.operation_receipt("draft"))
            self.assertEqual(1,len(a.store.list_records("discussion")))
            self.assertEqual(len(challenges),len(set(challenges)))

    async def test_cancelled_observer_leaves_shared_pull_alive_and_new_probe_can_finish(self):
        a,_,c,_,_ = await self.partition()
        hit, release, cancelled = (asyncio.Event() for _ in range(3))
        rpc = c.rpc
        pulls = []
        async def hold(peer,method,payload):
            if peer=="b" and method=="draft_fetch":
                pulls.append(payload["operation_id"])
                hit.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            return await rpc(peer,method,payload)
        with patch.object(c,"rpc",hold):
            first = asyncio.create_task(c.probe())
            try:
                await asyncio.wait_for(hit.wait(),2)
                first.cancel()
                result, = await asyncio.gather(first,return_exceptions=True)
                self.assertIsInstance(result,asyncio.CancelledError)
                self.assertFalse(cancelled.is_set())
                second = asyncio.create_task(c.probe())
                await asyncio.sleep(.01)
                self.assertFalse(second.done())
                a.transport.blocked.remove(c.key.public)
                self.assertTrue(await asyncio.wait_for(c.probe(),2))
                self.assertTrue(await asyncio.wait_for(second,2))
                self.assertTrue(cancelled.is_set())
            finally:
                release.set()
                await asyncio.gather(first,return_exceptions=True)
        self.assertEqual(["draft"],pulls)
        self.assertFalse(c._draft_workers)
        self.assertFalse(c._draft_inflight)

    async def test_new_heartbeats_fill_free_slots_while_one_peer_is_slow(self):
        a = await self.f.add("a",mutate=self.enable)
        b = await self.f.add("b",a,mutate=self.enable)
        names = [f"peer-{i:03}" for i in range(25)]
        members = {n:{"public_key":n} for n in names}
        members.update(a={"public_key":a.key.public},b={"public_key":b.key.public})
        view = Membership({"members":members},"fixture")
        hold, first_pass = asyncio.Event(),asyncio.Event()
        visited, active = [], set()
        max_active = 0
        async def manifest(peer,method,payload):
            nonlocal max_active
            self.assertEqual("draft_manifest",method)
            self.assertNotIn(peer,active)
            visited.append(peer)
            active.add(peer)
            max_active = max(max_active,len(active))
            if len(visited)==OFFLINE_PEERS_PER_PROBE:
                first_pass.set()
            try:
                if peer==names[0]:
                    await hold.wait()
                else:
                    await first_pass.wait()
                return {"operations":[],"next":0}
            finally:
                active.remove(peer)
        with patch.object(b,"membership_snapshot",return_value=view), patch.object(b,"rpc",manifest):
            try:
                b._schedule_draft_pulls(view)
                await asyncio.wait_for(first_pass.wait(),2)
                async with asyncio.timeout(3):
                    while set(visited)!=set(names):
                        await asyncio.sleep(.005)
                        b._schedule_draft_pulls(view)
                self.assertEqual(1,visited.count(names[0]))
                self.assertEqual(OFFLINE_PEERS_PER_PROBE,max_active)
            finally:
                hold.set()
                tasks = [src.task for src in b._draft_workers.values()]
                await asyncio.gather(*tasks,return_exceptions=True)
        self.assertFalse(b._draft_workers)

    async def test_close_waits_for_local_reader_and_releases_draft_claims(self):
        _,_,c,_,ref = await self.partition()
        entered,release = asyncio.Event(),threading.Event()
        loop = asyncio.get_running_loop()
        check = c.state._content_exists
        def held(value):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError("fixture did not release attachment check")
            return check(value)
        with patch.object(c.state,"_content_exists",side_effect=held):
            self.assertFalse(await c.probe(wait_for_drafts=False))
            await asyncio.wait_for(entered.wait(),2)
            closing = asyncio.create_task(c.close())
            try:
                await asyncio.sleep(.02)
                closing.cancel()
                await asyncio.sleep(.02)
                self.assertFalse(closing.done())
                self.assertIsNotNone(c._lock_fd)
                self.assertIn(("files","draft"),c._draft_inflight)
            finally:
                release.set()
                result, = await asyncio.gather(closing,return_exceptions=True)
            self.assertIsInstance(result,asyncio.CancelledError)
        self.assertIsNone(c._lock_fd)
        self.assertEqual({},c._draft_workers)
        self.assertEqual({},c._draft_inflight)
        self.assertIsNone(c.store.operation("draft"))
        self.assertFalse(c.store.has_content_access(ref["sha256"],{"kind":"instance","id":"author"}))

    async def test_obsolete_reply_cannot_save_a_draft_after_signed_reconnection(self):
        a,_,c,_,ref = await self.partition()
        got, cancelling, release = (asyncio.Event() for _ in range(3))
        rpc = c.rpc
        async def buffered(peer,method,payload):
            reply = await rpc(peer,method,payload)
            if peer=="b" and method=="draft_fetch":
                got.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelling.set()
                    await release.wait()
                    return reply  # Simulate transport cleanup returning previously buffered bytes.
            return reply
        with patch.object(c,"rpc",buffered):
            self.assertFalse(await c.probe(wait_for_drafts=False))
            await asyncio.wait_for(got.wait(),2)
            worker = c._draft_workers["b","files"].task
            try:
                a.transport.blocked.remove(c.key.public)
                self.assertTrue(await asyncio.wait_for(c.probe(),2))
                await asyncio.wait_for(cancelling.wait(),2)
                self.assertFalse(worker.done())
                self.assertTrue(c.state.ready)
            finally:
                release.set()
                await asyncio.gather(worker,return_exceptions=True)
        self.assertIsNone(c.store.operation("draft"))
        self.assertFalse(c.store.has_content_access(ref["sha256"],{"kind":"instance","id":"author"}))
        self.assertFalse(c._draft_inflight)

    async def test_confirmed_write_can_resume_the_same_bytes_owned_by_a_stalled_draft(self):
        a,_,c,data,ref = await self.partition()
        held, release = asyncio.Event(),asyncio.Event()
        rpc, reads = c.rpc, []
        async def pause(peer,method,payload):
            if method=="content_chunk":
                reads.append((peer,payload["offset"]))
                if peer=="b" and payload["offset"]==CHUNK:
                    held.set()
                    await release.wait()
            return await rpc(peer,method,payload)
        with patch.object(c,"rpc",pause):
            try:
                self.assertFalse(await c.probe(wait_for_drafts=False))
                await asyncio.wait_for(held.wait(),2)
                scientist = Principal("test-project","a","researcher","confirmed-author")
                source = a.state.import_content(data,"application/octet-stream",scientist)
                result = await a.state.call("append",{"material":"discussion","entry":{
                    "domain":{"contribution":"confirmed separately"},"content_ref":source}},scientist,"official")
                self.assertEqual("committed",result["status"])
                a.transport.blocked.remove(c.key.public)
                self.assertTrue(await asyncio.wait_for(c.probe(),3))
            finally:
                release.set()
        self.assertEqual([("b",0),("b",CHUNK),("a",CHUNK),("a",2*CHUNK),("a",3*CHUNK)],reads)
        self.assertEqual(data,(c.store.content_dir/ref["sha256"]).read_bytes())
        self.assertIsNone(c.store.operation("draft"))
        self.assertEqual(result,c.store.operation_receipt("official"))
        self.assertFalse(c.store.has_content_access(ref["sha256"],{"kind":"instance","id":"author"}))
        self.assertTrue(c.store.has_content_access(ref["sha256"],{"kind":"instance","id":"confirmed-author"}))

    async def test_confirmed_departure_cancels_blocked_source_before_next_probe(self):
        a,b,c,_,_ = await self.partition()
        held,stopped,release = (asyncio.Event() for _ in range(3))
        rpc = c.rpc
        async def lag(peer,method,payload):
            if peer=="b" and method=="draft_fetch":
                held.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    stopped.set()
                    raise
            return await rpc(peer,method,payload)
        with patch.object(c,"rpc",lag):
            try:
                self.assertFalse(await c.probe(wait_for_drafts=False))
                await asyncio.wait_for(held.wait(),2)
                a.transport.blocked.clear()
                self.assertEqual("committed",(await b.leave())["status"])
                await asyncio.wait_for(stopped.wait(),2)
            finally:
                release.set()
                await asyncio.gather(*(s.task for s in c._draft_workers.values()),return_exceptions=True)
        self.assertNotIn("b",c.membership_snapshot().view["members"])
        self.assertFalse(any(peer=="b" for peer,_ in c._draft_cursors))
        self.assertFalse(c._draft_inflight)
        self.assertIsNone(c.store.operation("draft"))

    async def test_duplicate_only_waiters_release_slots_without_consuming_the_page(self):
        a = await self.f.add("a",mutate=self.enable)
        b = await self.f.add("b",a,mutate=self.enable)
        # The real timer is tested separately; this case drives each scheduling turn explicitly.
        b._heartbeat_task.cancel()
        await asyncio.gather(b._heartbeat_task,return_exceptions=True)
        names = [f"peer-{i:02}" for i in range(12)]
        members = {n:{"public_key":n} for n in names}
        members.update(a={"public_key":a.key.public},b={"public_key":b.key.public})
        view = Membership({"members":members},"fixture")
        held, release = asyncio.Event(),asyncio.Event()
        visited = set()
        reads = []
        async def peer_reply(peer,method,payload):
            if method=="draft_manifest":
                visited.add(peer)
                if peer in names[:OFFLINE_PEERS_PER_PROBE]:
                    return {"operations":["shared-draft"],"next":100}
                return {"operations":[],"next":0}
            reads.append(peer)
            held.set()
            await release.wait()
            return None
        with patch.object(b,"membership_snapshot",return_value=view), patch.object(b,"_heartbeat_interval",.06), patch.object(b,"rpc",peer_reply):
            try:
                b._schedule_draft_pulls(view)
                await asyncio.wait_for(held.wait(),2)
                async with asyncio.timeout(2):
                    while len(b._draft_workers)>1:
                        await asyncio.sleep(.005)
                self.assertFalse(b._draft_cursors)
                self.assertEqual(1,len(reads))
                self.assertIn(("notes","shared-draft"),b._draft_inflight)
                b._schedule_draft_pulls(view)
                async with asyncio.timeout(2):
                    while visited!=set(names):
                        await asyncio.sleep(.005)
            finally:
                release.set()
                await asyncio.gather(*(s.task for s in b._draft_workers.values()),return_exceptions=True)
        self.assertFalse(b._draft_inflight)

    async def test_probe_queued_across_shutdown_can_return_after_database_closes(self):
        _,_,c,_,_ = await self.partition()
        async with c._probe_lock:
            later = asyncio.create_task(c.probe())
            await asyncio.sleep(0)
            await c.close()
            c.block("arbiter_unreachable")  # A late connectivity report cannot reopen cached work.
            self.assertEqual("network_closed",c.state.blocked_reason)
            c.store.close()
            self.f.stores.remove(c.store)
        self.assertFalse(await asyncio.wait_for(later,2))

    async def test_missing_arbiter_route_keeps_permitted_offline_writes_available(self):
        a = await self.f.add("a",mutate=self.enable)
        b = await self.f.add("b",a,mutate=self.enable)
        address = b.contacts.pop("a")
        self.assertFalse(await b.probe())
        receipts = []
        try:
            for i in range(3):
                saved = await self.f.write(b,str(i),f"missing-route-{i}")
                receipts.append(saved)
                self.assertEqual("saved_locally",saved["status"])
                self.assertEqual("arbiter_unreachable",b.state.blocked_reason)
            actor = Principal("test-project","b","researcher","fixture")
            with self.assertRaises(ResearchError) as blocked:
                await b.state.call("append",{"material":"tasks","entry":{"domain":{}}},actor)
            self.assertEqual("state_not_ready",blocked.exception.code)
        finally:
            b.contacts["a"] = address
        self.assertTrue(await b.probe())
        self.assertTrue(all(a.store.operation_receipt(f"missing-route-{i}")["result"]["record_ids"]==[r["record_id"]]
                            for i,r in enumerate(receipts)))

    async def test_reopened_node_starts_while_arbiter_is_offline_and_peer_is_waiting(self):
        a,_,old,_,_ = await self.partition()
        config,key,path = old.config,old.key,old.store.path
        await old.close()
        old.store.close()
        self.f.nodes.remove(old)
        self.f.stores.remove(old.store)
        store = SQLiteStore(path)
        node = NetworkNode(config,store,StateService(config,store),key,MemoryTransport(key.public,self.f.registry),
                           heartbeat_interval=.12)
        self.f.nodes.append(node)
        self.f.stores.append(store)
        rpc = node.rpc
        held,release = asyncio.Event(),asyncio.Event()
        async def stalled(peer,method,payload):
            if peer=="b" and method=="draft_fetch":
                held.set()
                await release.wait()
            return await rpc(peer,method,payload)
        with patch.object(node,"rpc",stalled):
            try:
                await asyncio.wait_for(node.start(),2)
                await asyncio.wait_for(held.wait(),2)
                self.assertFalse(node.state.ready)
                self.assertIsNotNone(node._heartbeat_task)
                a.transport.blocked.remove(key.public)
                async with asyncio.timeout(2):
                    while not node.state.ready:
                        await asyncio.sleep(.01)
            finally:
                release.set()
        self.assertIsNone(store.operation("draft"))

    async def test_stalled_overlap_does_not_hide_later_pages_as_new_notes_arrive(self):
        a = await self.f.add("a",mutate=self.enable)
        b,c,d = [await self.f.add(n,a,mutate=self.enable) for n in ("b","c","d")]
        a.transport.blocked.update((b.key.public,c.key.public,d.key.public))
        self.assertFalse(await b.probe())
        self.assertEqual("saved_locally",(await self.f.write(b,"shared draft","overlap"))["status"])
        self.assertFalse(await c.probe())
        for index in range(40):
            await self.f.write(c,str(index),f"early-{index}")
        d._heartbeat_task.cancel()
        await asyncio.gather(d._heartbeat_task,return_exceptions=True)
        held,release = asyncio.Event(),asyncio.Event()
        rpc, pages = d.rpc, []
        async def slow_first(peer,method,payload):
            if peer=="c" and method=="draft_manifest" and not pages:
                await held.wait()
            if peer=="b" and method=="draft_fetch":
                held.set()
                await release.wait()
                return None  # The first source no longer holds this draft.
            result = await rpc(peer,method,payload)
            if peer=="c" and method=="draft_manifest":
                pages.append((dict(payload),result))
            return result
        with patch.object(d,"rpc",slow_first), patch.object(d,"_heartbeat_interval",.08):
            membership = d.membership_snapshot()
            try:
                d._schedule_draft_pulls(membership)
                async with asyncio.timeout(3):
                    while not pages or ("c","notes") in d._draft_workers:
                        await asyncio.sleep(.005)
                self.assertIn(("b","notes"),d._draft_workers)
                first = pages[0][1]
                self.assertGreater(first["next"],0)
                self.assertEqual(first["until"],d._draft_cursors["c","notes"].until)
                for index in range(40):
                    await self.f.write(c,str(index),f"later-{index}")
                d._schedule_draft_pulls(membership)
                async with asyncio.timeout(3):
                    while len(pages)<2 or ("c","notes") in d._draft_workers:
                        await asyncio.sleep(.005)
                self.assertEqual({"after":first["next"],"until":first["until"],"draft_kind":"notes"},pages[1][0])
                self.assertEqual(0,pages[1][1]["next"])
                self.assertNotIn(("c","notes"),d._draft_cursors)
                self.assertEqual({f"early-{i}" for i in range(40)},set(d.store.list_local("network_outbox")))
            finally:
                release.set()
                await asyncio.gather(*(src.task for src in d._draft_workers.values()),return_exceptions=True)
            # The following bounded sweep can retry the overlap and see the new tail.
            for _ in range(3):
                await d.pull_authored_appends(membership)
            self.assertEqual(b.store.operation("overlap"),d.store.operation("overlap"))
            self.assertEqual(81,len(d.store.list_local("network_outbox")))
