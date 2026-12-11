import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_runtime as fixtures
from cordate.runtime import Runtime
from cordate.runtime.history import ConversationHistory
from cordate.state import SQLiteStore
from cordate.util import digest


class RuntimeLineageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = fixtures.RuntimeTests()
        await self.f.asyncSetUp()
        self.addAsyncCleanup(self.f.asyncTearDown)

    async def test_flow_uses_the_requested_nonadjacent_parent_even_when_handles_repeat(self):
        f = self.f
        await f.flow([{"id":"draft"},{"id":"review"},
                      {"id":"derive","input_from_step":"review","session":{"action":"resume","step":"draft"}},
                      {"id":"check","session":{"action":"resume","step":"review"}}])
        first = await f.begin()
        await f.finish(first,session="reused",output="draft")
        second = await f.begin()
        await f.finish(second,session="reused",output="review")
        f.runtime = Runtime(f.config,f.state,f.tools,f.store)
        for parent, output in ((first,"derivation"),(second,"checked")):
            spec = await f.begin()
            self.assertEqual({"action":"resume","id":"reused"},spec["session"])
            self.assertNotIn("session_parent_execution",spec)
            run = f.runtime.get_execution(spec["execution_id"])
            self.assertEqual(parent["execution_id"],run["session_parent_execution"])
            if output == "derivation":
                self.assertIn("review",spec["prompt"])
            await f.finish(spec,session="reused",output=output)
            self.assertEqual(parent["execution_id"],f.runtime.history.conversation_for(spec["execution_id"]))
        for root, expected in ((first,["draft","derivation"]),(second,["review","checked"])):
            rows = f.runtime.history.page(f.iid,root["execution_id"],None,30)["items"]
            self.assertEqual(expected,[row["content"] for row in rows])

    async def test_old_unique_binding_can_resume_after_selection_method_changes(self):
        f = self.f
        f.role["execution"] = {"session":{"action":"resume"}}
        await f.reload()
        first = await f.begin()
        await f.finish(first,session="saved.jsonl",output="first proof")
        iid, eid = f.iid, first["execution_id"]
        instance = f.runtime._instance(iid)
        del instance["last_session"]["execution_id"]
        f.store.put_local("instances",iid,instance)
        old_binding = digest([first["model"],first["executor"],first["model_admission"]])
        f.store.db.execute("UPDATE dialog_runs SET binding=? WHERE execution=?",(old_binding,eid))
        caps = {**fixtures.CAPS,"model_admission":{**fixtures.CAPS["model_admission"],"selection":"pinned_backend"}}
        second = await f.begin(caps=caps)
        self.assertEqual({"action":"resume","id":"saved.jsonl"},second["session"])
        await f.finish(second,session="saved.jsonl",output="continuation")
        self.assertEqual(eid,f.runtime.history.conversation_for(second["execution_id"]))
        self.assertEqual([eid],[s["id"] for s in f.runtime.history.sessions(iid)])
        instance = f.runtime._instance(iid)
        instance["next_session"] = {"action":"resume","id":"different.jsonl"}
        f.store.put_local("instances",iid,instance)
        await f.error("invalid_session", f.runtime.prepare_execution(iid,capabilities=caps))

    async def test_recovered_start_cannot_overwrite_the_original_public_task(self):
        f = self.f
        f.role["execution"] = {"session":{"action":"resume"}}
        await f.reload()
        spec = await f.runtime.prepare_execution(f.iid,capabilities=fixtures.CAPS)
        eid = spec["execution_id"]
        await f.runtime.report_execution(eid,{"kind":"starting","report_seq":0})
        report = {"kind":"started","handle":"same-worker","session_id":"same-session","conversation_input":"Original problem"}
        await f.runtime.report_execution(eid,{**report,"report_seq":1})
        before = f.runtime.history.page(f.iid,eid,None,10)
        f.runtime = Runtime(f.config,f.state,f.tools,f.store)
        await f.runtime.report_execution(eid,{**report,"report_seq":2,"conversation_input":"Reconnect status"})
        self.assertEqual(before,f.runtime.history.page(f.iid,eid,None,10))
        self.assertEqual(["Original problem"],[row["content"] for row in before["items"]])


class ArchiveUpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = SQLiteStore(self.root/"archive.sqlite")
        self.addCleanup(self.store.close)
        self.history = ConversationHistory(self.store)

    @staticmethod
    def run_record(eid, time, *, resume=False, session="file", instance="writer", selection="registered_host"):
        return {"execution_id":eid,"instance_id":instance,"session_id":session,"started_at":time,
                "session_read_scope":"scope","spec":{"model":"m","executor":"pi","requires_session_resume":True,
                "model_admission":{"model":"m","source":"pi:example","selection":selection},
                "session":({"action":"resume","id":session} if resume else {"action":"new"})}}

    def test_unarchived_runs_follow_registration_order_and_frozen_user_input(self):
        for eid,time,resume in (("root","2099",False),("next","2000",True)):
            run = self.run_record(eid,time,resume=resume)
            run["conversation_user_messages"] = [{"id":"question","content":"delivered "+eid}]
            run["spec"]["message_ids"] = ["question"]
            run["finish_report"] = {"output":"answer "+eid}
            self.store.put_local("executions",eid,run)
        self.store.put_record("user_messages","shared",{"id":"question","domain":{"content":"later copy"}})
        self.history.backfill(self.root)
        self.assertEqual("root",self.history.conversation_for("next"))
        rows = self.history.page("writer","root",None,10)["items"]
        self.assertEqual(["delivered root","answer root","delivered next","answer next"],[m["content"] for m in rows])
        self.assertEqual([1,2,3,4],[m["id"] for m in rows])
        self.assertEqual([],self.history.page("writer","next",None,10)["items"])

    def test_ambiguous_legacy_handle_is_never_used_as_a_parent_guess(self):
        for eid, time in (("a","2099"),("b","2000")):
            self.history.bind(self.run_record(eid,time))
        run = self.run_record("unknown","2050",resume=True)
        self.history.bind(run)
        self.assertEqual("unknown",self.history.conversation_for("unknown"))
        # Even a uniquely matching handle cannot replace an explicit missing source.
        only = self.run_record("only","01",session="one")
        self.history.bind(only)
        wrong = {**self.run_record("new","02",resume=True,session="one"),"session_parent_execution":"absent"}
        self.history.bind(wrong)
        self.assertEqual("new",self.history.conversation_for("new"))

    def test_split_legacy_archive_repairs_atomically_without_rewriting_its_messages(self):
        h,store = self.history,self.store
        a = self.run_record("first","2099")
        b = self.run_record("second","2000",resume=True,selection="pinned_backend")
        for run in (a,b):
            store.put_local("executions",run["execution_id"],run)
        # Recreate the prior import order and the separate roots, with fragmented public output.
        with store.transaction():
            h._ensure()
            for run in (b,a):
                eid,spec = run["execution_id"],run["spec"]
                h._insert_run(run,digest([spec["model"],spec["executor"],spec["model_admission"]]),eid)
                h.put(eid,"output:part","assistant",eid*2000,run["started_at"],append=True)
            store.db.execute("UPDATE dialog_messages SET revision=400 WHERE execution='second'")
            store.put_local("migrations","dialog_history_v1",True)
        sql = "SELECT id,execution,item,time FROM dialog_messages ORDER BY id"
        before = list(map(tuple,store.db.execute(sql)))
        fragments = list(map(tuple,store.db.execute("SELECT * FROM dialog_fragments ORDER BY message,part")))
        repair = h._apply_history_moves
        def interrupted():
            repair()
            raise OSError("interrupted repair")
        with patch.object(h,"_apply_history_moves",side_effect=interrupted),self.assertRaises(OSError):
            h.backfill(self.root)
        self.assertEqual("second",h.conversation_for("second"))
        self.assertIs(store.get_local("migrations","dialog_history_v1"),True)
        h.backfill(self.root)
        self.assertEqual(["first"],[s["id"] for s in h.sessions("writer")])
        self.assertEqual("first",h.session_page("writer",selected="second")["selected"]["id"])
        self.assertEqual([],h.page("other","second",None,5)["items"])
        delta = h.page("writer","second",None,1,since=400)
        self.assertTrue(delta["more"])
        self.assertGreater(delta["revision"],400)
        self.assertFalse(h.page("writer","second",None,1,since=delta["revision"])["more"])
        latest = h.page("writer","second",None,1)
        self.assertEqual("second"*2000,latest["items"][0]["content"])
        earlier = h.page("writer","first",latest["before"],1)
        self.assertEqual("first"*2000,earlier["items"][0]["content"])
        self.assertEqual(before,list(map(tuple,store.db.execute(sql))))
        self.assertEqual(fragments,list(map(tuple,store.db.execute("SELECT * FROM dialog_fragments ORDER BY message,part"))))
        self.assertEqual(2,len({r["revision"] for r in h.page("writer","first",None,5)["items"]}))
        changes = store.db.total_changes
        ConversationHistory(store).backfill(self.root)
        self.assertEqual(changes,store.db.total_changes)

    def test_out_of_order_import_is_reordered_even_when_its_root_was_already_correct(self):
        h,db = self.history,self.store
        runs = [self.run_record(e,t,resume=i>0) for i,(e,t) in enumerate((("a","01"),("b","03"),("c","02")))]
        with db.transaction():
            h._ensure()
            for run in runs:
                db.put_local("executions",run["execution_id"],run)
                h._insert_run(run,h._bindings(run["spec"])[0],"a")
            for i in (0,2,1):
                eid = runs[i]["execution_id"]
                h.put(eid,"answer","assistant",eid)
            db.put_local("migrations","dialog_history_v1",True)
        self.assertEqual(["a","c","b"],[m["content"] for m in h.page("writer","a",None,10)["items"]])
        h.backfill(self.root)
        self.assertEqual(["a","b","c"],[m["content"] for m in h.page("writer","a",None,10)["items"]])
        delta = h.page("writer","a",None,10,since=3)
        self.assertEqual(["b","c"],[m["content"] for m in delta["items"]])

    def test_upgrade_keeps_ambiguous_standalone_branch_and_ignores_other_instances(self):
        h, db = self.history,self.store
        with db.transaction():
            h._ensure()
            for eid,instance,resume,root in (("a","writer",False,"a"),("x","other",False,"x"),
                                             ("b","writer",False,"b"),("c","writer",True,"c"),
                                             ("y","other",True,"y")):
                run = self.run_record(eid,"same",instance=instance,resume=resume)
                db.put_local("executions",eid,run)
                h._insert_run(run,h._bindings(run["spec"])[0],root)
                h.put(eid,"answer","assistant",eid)
            db.put_local("migrations","dialog_history_v1",True)
        h.backfill(self.root)
        self.assertEqual({"a","b","c"},{r["id"] for r in h.sessions("writer")})
        self.assertEqual(["c"],[r["content"] for r in h.page("writer","c",None,5)["items"]])
        self.assertEqual(["x","y"],[r["content"] for r in h.page("other","y",None,5)["items"]])
        self.assertEqual([],h.page("writer","y",None,5)["items"])

    def test_upgrade_keeps_an_existing_captured_question_and_terminal_answer(self):
        h = self.history
        run = self.run_record("one","01")
        run["spec"]["message_ids"] = ["question"]
        run["finish_report"] = {"output":"later artifact"}
        self.store.put_local("executions","one",run)
        h.bind(run)
        h.put("one","question","user","actually delivered")
        h.put("one","answer","assistant","original terminal")
        self.store.put_record("user_messages","shared",{"id":"question","domain":{"content":"later source"}})
        before = h.page("writer","one",None,10)
        h.backfill(self.root)
        self.assertEqual(before,h.page("writer","one",None,10))
