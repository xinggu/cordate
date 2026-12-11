import asyncio
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_network as fixtures
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.state import SQLiteStore
from test_content_access import access_rows


def operator(member, name):
    return Principal("test-project", member, "operator", kind="operator", subject_id=name, admin=True)


def correction(record, text, revision=1):
    return {"material":"discussion", "id":record, "expected_revision":revision,
            "patch":{"domain":{"contribution":text}}}


class AttachmentCorrectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.NetworkTests()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)

    async def pair(self, mode, *, mutate=None):
        a = await self.fixture.add("a", mode=mode, mutate=mutate)
        return a, await self.fixture.add("b", a, mode=mode, mutate=mutate)

    async def append_file(self, a):
        author = operator("a","uploader")
        data = b"source measurements"
        ref = a.state.import_content(data,"text/plain",author)
        receipt = await a.state.call("append", {"material":"discussion","entry":{
            "domain":{"contribution":"original"}, "content_ref":ref}}, author, "source-data")
        rid, = receipt["result"]["record_ids"]
        return rid, ref, data

    async def test_centralized_correction_recovers_arbiter_and_replica_bytes(self):
        await self.check_recovery("centralized")

    async def test_decentralized_correction_recovers_arbiter_and_replica_bytes(self):
        await self.check_recovery("decentralized")

    async def check_recovery(self, mode):
        a,b = await self.pair(mode)
        rid,ref,data = await self.append_file(a)
        paths = [n.store.content_dir/ref["sha256"] for n in (a,b)]
        grants = [access_rows(n.store) for n in (a,b)]
        # A remote editor can restore the already-published file to the arbiter.
        paths[0].unlink()
        edit = correction(rid, "remote correction")
        actor = operator("b", "remote-editor")
        first = await b.state.call("replace", edit, actor, "remote-edit")
        self.assertEqual("committed", first["status"])
        self.assertEqual(first, await b.state.call("replace", edit, actor, "remote-edit"))
        rid, = first["result"]["record_ids"]
        self.assertEqual(data, paths[0].read_bytes())
        # An equal-length corrupted copy is caught during signed journal replay.
        paths[1].write_bytes(b"x"*len(data))
        with patch.object(a, "replicate"):
            second = await a.state.call("replace", correction(rid, "archive correction"), operator("a","local-editor"), "archive-edit")
        self.assertEqual("committed", second["status"])
        with patch.object(b,"rpc",wraps=b.rpc) as requests:
            self.assertTrue(await b.probe())
        methods = [c.args[1] for c in requests.await_args_list]
        self.assertEqual(1,methods.count("content_chunk"))
        self.assertNotIn("checkpoint_manifest",methods)
        self.assertEqual(second,b.store.operation_receipt("archive-edit"))
        self.assertEqual(data,paths[1].read_bytes())
        # A local arbiter edit can recover from a confirmed member as well.
        paths[0].unlink()
        rid, = second["result"]["record_ids"]
        third = await a.state.call("replace",correction(rid,"final correction"),operator("a","local-editor"),"final-edit")
        self.assertEqual("committed",third["status"])
        successor, = third["result"]["record_ids"]
        for index,n in enumerate((a,b)):
            self.assertEqual(data,paths[index].read_bytes())
            self.assertEqual(grants[index],access_rows(n.store))
            self.assertEqual(ref,n.store.get_record("discussion",successor)["content_ref"])
            self.assertEqual(successor,n.store.get_record("discussion",rid)["replaced_by"]["id"])
        self.assertEqual(a._head_summary(),b._head_summary())

    async def test_unavailable_file_leaves_edit_retryable_and_other_writes_available(self):
        a,b = await self.pair("centralized")
        rid,ref,data = await self.append_file(a)
        for n in (a,b):
            (n.store.content_dir/ref["sha256"]).unlink()
        edit = correction(rid,"restored")
        actor = operator("b","editor")
        head = a._head_summary()
        pending = await b.state.call("replace",edit,actor,"pending-edit")
        self.assertEqual(("unknown","content_not_ready"),(pending["status"],pending["error"]["code"]))
        for n in (a,b):
            self.assertTrue(n.state.ready)
            self.assertIsNone(n.store.operation_receipt("pending-edit"))
            self.assertEqual(head,n._head_summary())
        self.assertIsNone(a.store.get_local("protocol","active"))
        other = await self.fixture.write(b,"independent work")
        self.assertEqual("committed",other["status"])
        # An invalid edit is still rejected for its own reason even with no good copy.
        bad = {**edit,"patch":{"domain":{"absent":"not a declared field"}}}
        with patch.object(a, "_restore_shared_attachment", wraps=a._restore_shared_attachment) as restore:
            rejected = await b.state.call("replace", bad, actor, "bad-field")
        self.assertEqual("rejected",rejected["status"])
        self.assertEqual("invalid_record",rejected["error"]["details"][0]["code"])
        restore.assert_not_awaited()
        self.assertEqual(ref,a.state.import_content(data,"text/plain",operator("a","uploader")))
        final = await b.state.call("replace",edit,actor,"pending-edit")
        self.assertEqual("committed",final["status"])
        self.assertEqual(final, await b.state.call("replace",edit,actor,"pending-edit"))
        self.assertEqual(a._head_summary(),b._head_summary())

    async def test_native_tool_redelivery_resumes_only_the_bound_file_wait(self):
        from cordate.tools.registry import ToolRegistry
        def editor(config):
            config.characters["researcher"]["permissions"]["write"]["discussion"]["actions"].append("replace")
        a,b = await self.pair("centralized",mutate=editor)
        rid,ref,data = await self.append_file(a)
        grant = {"kind":"admit","model_admission":{"model":"test-model","source":"test-controller",
                 "selection":"registered_host"},"execution_id":"edit-run","instance_id":"editor","node_id":"b",
                 "role_id":"researcher","owner":"test","tokens_reservation":0,"seconds_reservation":0}
        self.assertEqual("committed",(await b.state.submit_control_change(grant,"admit-editor"))["status"])
        user = Principal("test-project","b","researcher","editor","edit-run")
        args = correction(rid,"corrected by tool")
        for n in (a,b):
            (n.store.content_dir/ref["sha256"]).unlink()
        registry = ToolRegistry(b.config,b.state,b.store)
        tools = registry.resolve_tools({"tools_selections":[["state.replace"]]},user)
        try:
            first = await registry.invoke("state.replace",args,user,"call-edit",toolset=tools)
            self.assertEqual("unknown",first["status"],first)
            op = first["result"]["operation_id"]
            self.assertEqual(op,first["result"]["error"]["details"]["pending_attachment"])
            saved = b.store.operation(op)
            fresh = await registry.invoke("state.replace",args,user,"different-call",toolset=tools)
            self.assertEqual("effects_pending",fresh["error"]["code"])
        finally:
            await registry.aclose(timeout=2)
        resumed = ToolRegistry(b.config,b.state,b.store)
        self.addAsyncCleanup(resumed.aclose,2)
        a.state.import_content(data,"text/plain",operator("a","uploader"))
        restricted = replace(user, permission_layers=({"read":{"discussion":{}}},))
        with patch.object(b.committer, "submit", wraps=b.committer.submit) as net:
            await resumed.invoke("state.replace",args,restricted,"call-edit",toolset=tools)
            net.assert_not_awaited()
            with patch.object(b.store, "operation", return_value=None):
                unavailable = await resumed.invoke("state.replace",args,user,"call-edit",toolset=tools)
            self.assertEqual("call_unresolved",unavailable["error"]["code"])
            net.assert_not_awaited()
        self.assertIsNone(a.store.operation_receipt(op))
        result = await resumed.invoke("state.replace",args,user,"call-edit",toolset=tools)
        self.assertEqual(("completed","committed",op),(result["status"],result["result"]["status"],result["result"]["operation_id"]))
        self.assertEqual(result,await resumed.invoke("state.replace",args,user,"call-edit",toolset=tools))
        self.assertEqual(saved["command"],b.store.operation(op)["command"])
        self.assertEqual(saved["command"]["record_id"],result["result"]["result"]["record_ids"][0])
        self.assertEqual(2,len(a.store.list_records("discussion")))
        self.assertEqual(a._head_summary(),b._head_summary())

    async def test_slow_replacement_does_not_lock_out_a_competing_patch(self):
        a,b = await self.pair("decentralized")
        author = operator("b","editor")
        original = await self.fixture.write(a,"original")
        rid, = original["result"]["record_ids"]
        ref = b.state.import_content(b"new measurement","text/plain",author)
        edit = {"material":"discussion","id":rid,"expected_revision":1,
                "replacement":{"domain":{"contribution":"edit with attachment"},"content_ref":ref}}
        started, release = asyncio.Event(), asyncio.Event()
        rpc = a.rpc
        async def slow(member, method, payload):
            if method == "content_chunk":
                started.set()
                await release.wait()
            return await rpc(member,method,payload)
        with patch.object(a, "rpc", side_effect=slow):
            delayed = asyncio.create_task(b.state.call("replace",edit,author,"slow-edit"))
            try:
                await asyncio.wait_for(started.wait(),4)
                won = await asyncio.wait_for(a.state.call("replace",correction(rid,"first correction"),
                                                         operator("a","other"),"first-edit"),4)
                self.assertEqual("committed",won["status"])
            finally:
                release.set()
                stale = await asyncio.wait_for(delayed,6)
        self.assertEqual("rejected",stale["status"])
        self.assertEqual("conflict",stale["error"]["details"][0]["code"])
        self.assertEqual(stale,await b.state.call("replace",edit,author,"slow-edit"))
        self.assertEqual([], access_rows(a.store))
        # An already stale edit with a different attachment needs no transfer at all.
        later = b.state.import_content(b"different file","text/plain",author)
        edit["replacement"]["content_ref"] = later
        with patch.object(a, "rpc", wraps=a.rpc) as requests:
            stale_again = await b.state.call("replace",edit,author,"already-stale")
        self.assertEqual("conflict",stale_again["error"]["details"][0]["code"])
        self.assertNotIn("content_chunk", [c.args[1] for c in requests.await_args_list])
        self.assertFalse((a.store.content_dir/later["sha256"]).exists())
        for n in (a,b):
            self.assertEqual(2,len(n.store.list_records("discussion")))
        self.assertEqual(a._head_summary(),b._head_summary())

    async def test_decentralized_journal_uses_an_intact_member_copy_after_primary_file_failure(self):
        await self.check_peer_replay("decentralized")

    async def test_centralized_replica_waits_for_arbiter_to_serve_its_confirmed_file(self):
        await self.check_peer_replay("centralized")

    async def check_peer_replay(self, mode):
        a,b = await self.pair(mode)
        c = await self.fixture.add("c",a,mode=mode)
        rid,ref,data = await self.append_file(a)
        with patch.object(a,"replicate"):
            receipt = await a.state.call("replace",correction(rid,"recovered from member"),operator("a","editor"),"member-edit")
        self.assertEqual("committed",receipt["status"])
        (a.store.content_dir/ref["sha256"]).unlink()
        (b.store.content_dir/ref["sha256"]).unlink()
        self.assertEqual(data,(c.store.content_dir/ref["sha256"]).read_bytes())
        with patch.object(b,"rpc_contact",wraps=b.rpc_contact) as wire:
            if mode == "centralized":
                with self.assertRaises(ResearchError) as missing:
                    await b.probe()
                self.assertEqual("content_not_ready",missing.exception.code)
                self.assertFalse(b.state.ready)
                self.assertIsNone(b.store.operation_receipt("member-edit"))
                self.assertEqual(ref,a.state.import_content(data,"text/plain",operator("a","uploader")))
            self.assertTrue(await b.probe())
        chunks = [call.args[0] for call in wire.await_args_list if call.args[2]=="content_chunk"]
        self.assertEqual(["a","a"] if mode == "centralized" else ["a","c"],chunks)
        self.assertEqual(receipt,b.store.operation_receipt("member-edit"))
        self.assertEqual(data,(b.store.content_dir/ref["sha256"]).read_bytes())
        self.assertEqual(a._head_summary(),b._head_summary())

    async def test_existing_store_rebuilds_shared_attachment_index_with_revision_and_scope(self):
        a,b = await self.pair("centralized")
        rid,ref,_ = await self.append_file(a)
        private = {"id":"private","record_state":"active","domain":{},"content_ref":ref}
        a.store.put_record("discussion","node:a",private)
        original_digest = a.store.shared_digest()
        a.store.db.execute("DROP INDEX shared_attached_records")
        reopened = SQLiteStore(a.store.path)
        try:
            self.assertEqual(ref,reopened.shared_attachment("discussion",rid,1,"active"))
            self.assertIsNone(reopened.shared_attachment("discussion",rid,2,"active"))
            self.assertIsNone(reopened.shared_attachment("discussion",rid,1,"proposal"))
            self.assertIsNone(reopened.shared_attachment("discussion","private",1,"active"))
            self.assertEqual(original_digest,reopened.shared_digest())
            self.assertEqual(a.store.operation_receipt("source-data"),reopened.operation_receipt("source-data"))
        finally:
            reopened.close()

    async def test_proposal_promotion_recovers_its_file_without_granting_it_to_the_reviewer(self):
        def proposals(config):
            config.states["claims"] = {
                "id":"claims","scope":"shared","kind":"list","domain_fields":{"claim":{"type":"string"}},
                "initial_status":"accepted","status_values":["pending","returned","accepted"],
                "proposal":{"pending":"pending","returned":["returned"]},
                "status_transitions":[{"from":["pending"],"to":"accepted"},{"from":["pending"],"to":"returned"}],
            }
        a,b = await self.pair("centralized",mutate=proposals)
        author = operator("a","proposal-author")
        data = b"proof appendix"
        ref = a.state.import_content(data,"text/plain",author)
        proposed = await a.state.call("propose",{"material":"claims","entry":{"domain":{"claim":"Claim"},
                                      "content_ref":ref}},author,"new-proposal")
        rid, = proposed["result"]["record_ids"]
        grants = [access_rows(n.store) for n in (a,b)]
        (a.store.content_dir/ref["sha256"]).unlink()
        args = {"material":"claims","id":rid,"status":"accepted","expected_revision":1}
        promoted = await b.state.call("set_status",args,operator("b","reviewer"),"review")
        self.assertEqual("committed",promoted["status"])
        for n, original_grants in zip((a,b),grants):
            record = n.store.get_record("claims",rid)
            self.assertEqual(("active","accepted",ref),(record["record_state"],record["status"],record["content_ref"]))
            self.assertEqual(data,(n.store.content_dir/ref["sha256"]).read_bytes())
            self.assertEqual(original_grants,access_rows(n.store))

