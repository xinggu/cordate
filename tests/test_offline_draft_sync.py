"""Offline authors, peer exchange, and fair submission on reconnection."""
import asyncio
import unittest
from unittest.mock import patch

import test_network as fixtures
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.network.node import CHUNK, JOURNAL_BYTES
from cordate.network.protocol import DRAFT_RETRY_SECONDS
from cordate.util import canonical_json


class OfflineDraftTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = fixtures.NetworkTests()
        await self.f.asyncSetUp()
        self.addAsyncCleanup(self.f.asyncTearDown)

    async def nodes(self, mode, names):
        def enable(cfg):
            cfg.states["discussion"]["offline_append"] = True
        a = await self.f.add("a",mode=mode,mutate=enable)
        peers = [await self.f.add(name,a,mode=mode,mutate=enable) for name in names]
        a.transport.blocked.update(peer.key.public for peer in peers)
        return (a,*peers)

    async def test_centralized_partition_retains_local_drafts_and_syncs_through_arbiter(self):
        a,b,c = await self.nodes("centralized",("b","c"))
        self.assertFalse(await b.probe())
        original = await self.f.write(b,"offline finding","note")
        self.assertEqual("saved_locally",original["status"])
        with patch.object(c,"rpc",wraps=c.rpc) as rpc:
            self.assertFalse(await c.probe())
        self.assertEqual(["status"],[call.args[1] for call in rpc.await_args_list])
        for method,payload in (("draft_manifest",{}),("draft_fetch",{"operation_id":"note"}),("draft_batch",{"operations":["note"]})):
            with self.assertRaises(ResearchError) as denied:
                await c.rpc("b",method,payload)
            self.assertEqual("source_restricted",denied.exception.code)
        self.assertIsNone(c.store.operation("note"))
        self.assertIsNone(a.store.operation_receipt("note"))
        a.transport.blocked.clear()
        self.assertTrue(await b.probe())
        self.assertTrue(await c.probe())
        self.assertEqual(original["record_id"],a.store.operation_receipt("note")["result"]["record_ids"][0])
        self.assertEqual(a.store.operation("note"),c.store.operation("note"))
        self.assertEqual({},b.store.list_local("network_outbox"))

    async def test_shared_bodies_are_fetched_once_and_another_source_recovers_a_failed_batch(self):
        a,b,c,d = await self.nodes("decentralized",("b","c","d"))
        for round_num in range(2):
            keys = [f"round-{round_num}-{i}" for i in range(16)]
            self.assertFalse(await b.probe())
            for key in keys:
                self.assertEqual("saved_locally",(await self.f.write(b,key,key))["status"])
            self.assertFalse(await c.probe())
            self.assertTrue(set(keys)<=c.store.list_local("network_outbox").keys())
            rpc = d.rpc
            listed, calls = set(), []
            both = asyncio.Event()
            async def overlap(peer,method,payload):
                if method=="draft_manifest":
                    result = await rpc(peer,method,payload)
                    listed.add(peer)
                    if len(listed)==2:
                        both.set()
                    return result
                if method=="draft_batch":
                    calls.append((peer,payload["operations"]))
                    await asyncio.wait_for(both.wait(),2)
                    if round_num and len(calls)==1:
                        raise ResearchError("peer_unreachable","first body source is offline")
                return await rpc(peer,method,payload)
            with patch.object(d,"rpc",overlap):
                self.assertFalse(await d.probe())
            self.assertEqual(1+round_num,len(calls))
            self.assertEqual(1+round_num,len({peer for peer,_ in calls}))
            self.assertTrue(all(set(page)==set(keys) for _,page in calls))
            for key in keys:
                self.assertEqual(b.store.operation(key),d.store.operation(key))
        a.transport.blocked.remove(d.key.public)
        self.assertTrue(await d.probe())
        self.assertEqual(32,len(a.store.list_records("discussion")))
        self.assertEqual(a._head_summary(),d._head_summary())

    async def test_bounded_body_pages_and_older_single_fetch_interoperate(self):
        _,b,c = await self.nodes("decentralized",("b","c"))
        self.assertFalse(await b.probe())
        keys = ["large-1","large-2","small"]
        for i,key in enumerate(keys):
            self.assertEqual("saved_locally",(await self.f.write(b,"测"*(210000 if i<2 else 1),key))["status"])
        page = await c.rpc("b","draft_batch",{"operations":["no-longer-queued",*keys]})
        self.assertEqual(2,page["processed"])
        self.assertEqual(["large-1"],[cmd["operation_id"] for cmd in page["commands"]])
        self.assertLess(len(canonical_json(page).encode()),JOURNAL_BYTES)
        self.assertEqual(2,(await c.rpc("b","draft_batch",{"operations":keys[1:]}))["processed"])
        rpc = c.rpc
        methods = []
        async def legacy(peer,method,payload):
            result = await rpc(peer,method,payload)
            methods.append(method)
            if method == "draft_manifest":
                result.pop("draft_batch",None)
            return result
        with patch.object(c,"rpc",legacy):
            self.assertFalse(await c.probe())
        self.assertEqual(3,methods.count("draft_fetch"))
        self.assertNotIn("draft_batch",methods)
        self.assertEqual(b.store.operation("large-2"),c.store.operation("large-2"))
        args = {"material":"discussion","entry":{"domain":{"contribution":""}}}
        args["entry"]["domain"]["contribution"] = "x"*(JOURNAL_BYTES-len(canonical_json(args).encode()))
        self.assertEqual("saved_locally",(await b.state.call("append",args,
                         Principal("test-project","b","researcher","files"),"at-limit"))["status"])
        single = await c.rpc("b","draft_batch",{"operations":["at-limit","small"]})
        self.assertEqual(1,single["processed"])
        self.assertEqual(["at-limit"],[cmd["operation_id"] for cmd in single["commands"]])
        self.assertGreater(len(canonical_json(single).encode()),JOURNAL_BYTES)

    async def test_switch_during_attachment_transfer_preserves_queue_and_verified_prefix(self):
        a,b,c = await self.nodes("decentralized",("b","c"))
        self.assertFalse(await b.probe())
        actor = Principal("test-project","b","researcher","files")
        data = b"x"*(2*CHUNK+13)
        ref = b.state.import_content(data,"application/octet-stream",actor)
        entry = {"material":"discussion","entry":{"domain":{"contribution":"measurement"},"content_ref":ref}}
        saved = await b.state.call("append",entry,actor,"file")
        self.assertEqual("saved_locally",saved["status"])
        rpc, offsets = c.rpc, []
        async def switch(peer,method,payload):
            result = await rpc(peer,method,payload)
            if method=="content_chunk":
                offsets.append(payload["offset"])
                c.mode = "centralized"
            return result
        with patch.object(c,"rpc",switch):
            self.assertFalse(await c.probe())
        self.assertEqual([0],offsets)
        self.assertIsNone(c.store.operation("file"))
        access = {"kind":"instance","id":"files"}
        self.assertFalse(c.store.has_content_access(ref["sha256"],access))
        self.assertFalse((c.store.content_dir/ref["sha256"]).exists())
        self.assertEqual(CHUNK,(c.store.content_dir/("download-"+ref["sha256"])).stat().st_size)
        b.mode = "centralized"
        with self.assertRaises(ResearchError):
            await c.rpc("b","content_chunk",{"sha256":ref["sha256"],"offset":CHUNK,"size":10})
        c.mode = b.mode = "decentralized"
        with patch.object(c,"rpc",wraps=c.rpc) as requests:
            self.assertFalse(await c.probe())
        reads = [call.args[2]["offset"] for call in requests.await_args_list if call.args[1]=="content_chunk"]
        self.assertEqual([CHUNK,2*CHUNK],reads)
        self.assertTrue(c.store.has_content_access(ref["sha256"],access))
        self.assertEqual(data,(c.store.content_dir/ref["sha256"]).read_bytes())
        a.transport.blocked.remove(c.key.public)
        self.assertTrue(await c.probe())
        self.assertEqual(saved["record_id"],a.store.operation_receipt("file")["result"]["record_ids"][0])

    async def test_a_failed_local_draft_save_does_not_leave_an_attachment_grant(self):
        _,b,c = await self.nodes("decentralized",("b","c"))
        self.assertFalse(await b.probe())
        actor = Principal("test-project","b","researcher","files")
        ref = b.state.import_content(b"pending bytes","text/plain",actor)
        rc = await b.state.call("append",{"material":"discussion","entry":{
            "domain":{"contribution":"draft"},"content_ref":ref}},actor,"draft")
        self.assertEqual("saved_locally",rc["status"])
        with patch.object(c.state,"evaluate",side_effect=ResearchError("permission_denied","fixture changed")):
            self.assertFalse(await c.probe())
        access = {"kind":"instance","id":"files"}
        self.assertFalse(c.store.has_content_access(ref["sha256"],access))
        self.assertIsNone(c.store.operation("draft"))
        self.assertFalse(await c.probe())
        self.assertTrue(c.store.has_content_access(ref["sha256"],access))
        self.assertEqual(b.store.operation("draft"),c.store.operation("draft"))

    async def test_no_peer_inventory_reads_when_no_material_accepts_offline_writes(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        await self.f.add("c",a)
        a.transport.blocked.add(b.key.public)
        with patch.object(b,"rpc",wraps=b.rpc) as requests:
            self.assertFalse(await b.probe())
        self.assertEqual(["status"],[call.args[1] for call in requests.await_args_list])

    async def test_previously_received_draft_can_still_be_submitted_to_arbiter_after_mode_switch(self):
        a,b,c = await self.nodes("decentralized",("b","c"))
        self.assertFalse(await b.probe())
        draft = await self.f.write(b,"preserve this result","original")
        self.assertFalse(await c.probe())
        command = b.store.operation("original")["command"]
        self.assertEqual(command,c.store.operation("original")["command"])
        for node in (a,b,c):
            node.mode = "centralized"
        a.transport.blocked.remove(c.key.public)
        self.assertTrue(await c.probe())
        confirmed = a.store.operation("original")
        self.assertEqual(command,confirmed["command"])
        self.assertEqual([draft["record_id"]],confirmed["receipt"]["result"]["record_ids"])
        self.assertEqual({},c.store.list_local("network_outbox"))
        self.assertEqual({"original"},b.store.list_local("network_outbox").keys())

    async def test_draft_page_must_identify_only_ids_in_its_consumed_prefix(self):
        _,b,c = await self.nodes("decentralized",("b","c"))
        self.assertFalse(await b.probe())
        for key in ("first","second"):
            await self.f.write(b,key,key)
        rpc = c.rpc
        for page in ({"processed":0,"commands":[]},
                     {"processed":1,"commands":[b.store.operation("second")["command"]]}):
            async def inconsistent(peer,method,payload):
                if method=="draft_batch":
                    return page
                return await rpc(peer,method,payload)
            with patch.object(c,"rpc",inconsistent):
                self.assertFalse(await asyncio.wait_for(c.probe(),2))
            self.assertEqual({},c.store.list_local("network_outbox"))
        self.assertFalse(await c.probe())
        self.assertEqual({"first","second"},c.store.list_local("network_outbox").keys())

    async def test_unavailable_body_in_a_legacy_page_does_not_hide_later_drafts(self):
        _,b,c = await self.nodes("decentralized",("b","c"))
        self.assertFalse(await b.probe())
        for op in ("temporarily-unreadable","next"):
            self.assertEqual("saved_locally",(await self.f.write(b,op,op))["status"])
        rpc = c.rpc
        async def one_at_a_time(peer,method,payload):
            if method=="draft_batch":
                raise ResearchError("unknown_message","peer has reverted to single fetch")
            if method=="draft_fetch" and payload["operation_id"]=="temporarily-unreadable":
                raise ResearchError("frame_too_large","legacy response exceeds its transport limit")
            return await rpc(peer,method,payload)
        with patch.object(c,"rpc",one_at_a_time):
            self.assertFalse(await c.probe())
        self.assertIsNone(c.store.operation("temporarily-unreadable"))
        self.assertEqual(b.store.operation("next"),c.store.operation("next"))
        self.assertFalse(await c.probe())
        self.assertEqual(b.store.operation("temporarily-unreadable"),c.store.operation("temporarily-unreadable"))

    async def test_deferred_backlog_does_not_hide_new_work_and_rechecks_changed_file(self):
        a,b = await self.nodes("centralized",("b",))
        self.assertFalse(await b.probe())
        actor = Principal("test-project","b","researcher","files")
        ref = b.state.import_content(b"original","text/plain",actor)
        args = {"material":"discussion","entry":{"domain":{"contribution":"observation"},"content_ref":ref}}
        keys = [f"wait-{i}" for i in range(66)]
        for key in keys:
            self.assertEqual("saved_locally",(await b.state.call("append",args,actor,key))["status"])
        path = b.store.content_dir/ref["sha256"]
        missing = path.with_name("withheld-file")
        path.rename(missing)
        now = b._clock()
        a.transport.blocked.clear()
        rpc, sent = b.rpc, []
        async def observe(peer,method,payload):
            if method=="submit":
                sent.append(payload["operation_id"])
            return await rpc(peer,method,payload)
        with patch.object(b,"_clock",side_effect=lambda:now), patch.object(b,"rpc",observe):
            for _ in range(6):
                self.assertTrue(await b.probe())
            self.assertCountEqual(keys,sent)
            sent.clear()
            a.transport.blocked.add(b.key.public)
            self.assertFalse(await b.probe())
            fresh = await self.f.write(b,"independent","fresh")
            self.assertEqual("saved_locally",fresh["status"])
            sent.clear()
            a.transport.blocked.clear()
            now += DRAFT_RETRY_SECONDS-1
            self.assertTrue(await b.probe())
            self.assertEqual(["fresh"],sent)
            self.assertEqual("committed",b.store.operation_receipt("fresh")["status"])
            now += 1
            sent.clear()
            self.assertTrue(await b.probe())
            self.assertGreater(len(sent),0)
            self.assertLessEqual(len(sent),32)
            missing.rename(path)
            for _ in range(5):
                self.assertTrue(await b.probe())
        self.assertFalse(b.store.list_local("network_outbox"))
        self.assertEqual(67,len(a.store.list_records("discussion")))
        self.assertTrue(all(a.store.operation_receipt(k)==b.store.operation_receipt(k) for k in keys))
