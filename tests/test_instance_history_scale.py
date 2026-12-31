import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cordate.runtime.history import ConversationHistory
from cordate.state import SQLiteStore
from cordate.web.instances import current_driver_blocks, instance_page


class InstanceHistoryScaleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = SQLiteStore(Path(folder.name)/"node.sqlite")
        self.addCleanup(self.db.close)

    def test_runtime_card_uses_bound_snapshot_flow_step_and_last_started_round(self):
        from cordate.config import load_project
        config = load_project(Path(__file__).resolve().parents[1] / "examples/research")
        node = SimpleNamespace(store=self.db, config=config)
        for iid, state, group in (("active","prepared","research_codex"),("next","idle","research_codex"),
                                  ("past","closed","removed"),("unused","closed","removed")):
            self.db.put_local("instances",iid,{"role_id":"researcher","group_id":group,"status":state,
                "current_execution":"bound" if iid=="active" else None,"flow_id":"research_cycle","step_index":1,"slot":0})
        for eid, iid, start in (("bound","active","10"),("previous","past","08"),("latest","past","09")):
            self.db.put_local("executions",eid,{"instance_id":iid,"started_at":start,"status":"running",
                "spec":{"mode":"goal","executor":"host:test-private","model":eid,"reasoning_effort":"max",
                        "session":{"action":"resume","id":"private-session"},"goal_duration_seconds":90,
                        "limits":{"execution_time_limit":100,"token_limit":700},"prompt":"private-prompt"},
                "resolved":{"execution":{"loop":{"max_cycles":2}}},"executor_config":{"env":{"secret":"private-env"}}})
        def page(scope, operator=True):
            return {r["instance_id"]:r for r in instance_page(node,scope,"",None,None,None,operator=operator)["items"]}
        current = page("current")
        bound = current["active"]["runtime_config"]
        self.assertEqual(("round","host","bound","goal","resume",90,2,100,700),
                         tuple(bound[k] for k in ("source","executor","model","mode","session","goal_duration_seconds","max_cycles","time_limit","token_limit")))
        self.assertNotIn("private", json.dumps(bound))
        upcoming = current["next"]["runtime_config"]
        self.assertEqual(("group","research_cycle","think","gpt-6-sol"),tuple(upcoming[k] for k in ("source","flow_id","step_id","model")))
        closed = page("closed")
        self.assertEqual(("last_round","latest"),tuple(closed["past"]["runtime_config"][k] for k in ("source","model")))
        self.assertIsNone(closed["unused"]["runtime_config"])
        self.assertNotIn("runtime_config",page("standing",operator=False)["active"])

    def test_workbench_shows_actual_execution_and_current_preflight_errors(self):
        node = SimpleNamespace(store=self.db, config=SimpleNamespace(groups={},characters={"worker": {}}))
        for key, status in (("active", "prepared"), ("waiting", "idle"), ("old", "closed")):
            self.db.put_local("instances", key, {"role_id":"worker", "status":status, "slot":0,
                                                  "current_execution":"round" if key=="active" else None})
            self.db.put_local("driver_blocks", key, {"code":"model_not_supported", "message":"Model unavailable"})
        self.db.put_local("executions", "round", {"status":"running"})
        def page(q, operator=True):
            return instance_page(node, "current", q, None, None, None, operator=operator)["items"]
        running, = page("运行中")
        self.assertEqual(("active", "running", None), (running["instance_id"],running["display_status"],running["blocked_reason"]))
        blocked, = page("启动受阻")
        self.assertEqual(("waiting", "blocked", "Model unavailable"),
                         (blocked["instance_id"],blocked["display_status"],blocked["blocked_reason"]))
        self.assertNotIn("blocked_reason", page("启动受阻", operator=False)[0])
        self.assertEqual(["waiting"], [issue["instance_id"] for issue in current_driver_blocks(self.db)])

    def test_runtime_card_exposes_loop_interval_schedule_and_next_run(self):
        from cordate.config import load_project
        config = load_project(Path(__file__).resolve().parents[1] / "examples/research")
        node = SimpleNamespace(store=self.db, config=config)
        self.db.put_local("instances", "waiting", {
            "role_id": "researcher", "group_id": "research_codex", "status": "prepared",
            "slot": 0, "next_run_at": 1767229200.0, "current_execution": "exec_wait",
        })
        self.db.put_local("executions", "exec_wait", {
            "instance_id": "waiting", "started_at": "10", "status": "running",
            "spec": {"mode": "single_round", "environment": "host", "executor": "host:test", "model": "fixture"},
            "resolved": {"execution": {"loop": {
                "max_cycles": 4, "interval_seconds": 3600,
                "daily_at": ["09:00", "18:00"], "timezone": "Asia/Shanghai",
            }}},
        })
        row = instance_page(node, "standing", "", None, None, None, operator=True)["items"][0]
        self.assertEqual(1767229200.0, row["next_run_at"])
        config_view = row["runtime_config"]
        self.assertEqual("host", config_view["environment"])
        self.assertEqual(3600, config_view["interval_seconds"])
        self.assertEqual(["09:00", "18:00"], config_view["daily_at"])
        self.assertEqual("Asia/Shanghai", config_view["timezone"])

    def test_role_numbers_survive_migration_group_changes_restart_and_rollback(self):
        path = self.db.path.with_name("older.sqlite")
        def worker(group, slot, created):
            return {"role_id":"worker", "group_id":group, "slot":slot, "status":"idle", "created_at":created}
        old = sqlite3.connect(path)
        try:
            old.execute("CREATE TABLE local(namespace TEXT,key TEXT,value TEXT,PRIMARY KEY(namespace,key))")
            for key, value in [("a", worker("one",0,"01")), ("c", worker("two",0,"02")),
                               ("b", worker("trigger",None,"01"))]:
                old.execute("INSERT INTO local VALUES('instances',?,?)",(key,json.dumps(value)))
            old.commit()
        finally:
            old.close()
        store = SQLiteStore(path)
        try:
            with self.assertRaises(RuntimeError), store.transaction():
                store.put_local("instances","rolled-back",worker("one",1,"03"))
                raise RuntimeError("rollback")
            store.put_local("instances","new",worker("one",1,"03"))
            store.put_local("instances","a",{**worker("one",0,"01"),"status":"closed"})
            store.put_local("instances","main",{**worker("main",0,"04"),"role_id":"main"})
        finally:
            store.close()
        reopened = SQLiteStore(path)
        self.addCleanup(reopened.close)
        node = SimpleNamespace(store=reopened,config=SimpleNamespace(groups={},characters={"worker":{"name":"研究员"}}))
        def page(scope, q="", selected=None):
            return instance_page(node,scope,q,None,None,selected,operator=True)
        self.assertEqual({"a":1,"c":2,"new":4,"main":1},
                         {i["instance_id"]:i["instance_number"] for i in page("standing")["items"]})
        found = page("current","研究员-2",selected="b")
        self.assertEqual(["c"],[i["instance_id"] for i in found["items"]])
        self.assertEqual(3,found["selected"]["instance_number"])
        self.assertEqual(1,page("closed","worker-1")["items"][0]["instance_number"])

    def test_history_does_not_materialize_an_out_of_page_inline_message(self):
        import tracemalloc

        history = ConversationHistory(self.db)
        history.bind({"execution_id": "root", "instance_id": "instance",
                      "spec": {"requires_session_resume": True}})
        large = "日" * (2 * 1024 * 1024)
        history.put("root", "large", "assistant", large)
        history.put("root", "small", "assistant", "visible")

        def measured(since=None):
            tracemalloc.start()
            try:
                first = history.page("instance", "root", None, 1, since)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertLess(peak, 512 * 1024)
            self.assertEqual(["visible"], [row["content"] for row in first["items"]])
            return first

        page = measured()
        self.assertEqual([large], [row["content"] for row in history.page("instance", "root", page["before"], 1)["items"]])
        history.put("root", "large", "assistant", large)
        delta = measured(since=0)
        self.assertTrue(delta["more"])
        final = history.page("instance", "root", None, 1, delta["revision"])
        self.assertEqual([large], [row["content"] for row in final["items"]])
        self.assertFalse(final["more"])

    def test_read_watermark_does_not_jump_over_concurrent_insert_or_edit(self):
        history = ConversationHistory(self.db)
        writer = SQLiteStore(self.db.path)
        self.addCleanup(writer.close)
        other = ConversationHistory(writer)
        run = {"execution_id":"root","instance_id":"this","spec":{"requires_session_resume":True}}
        history.started(run, "old")
        fired = []
        def concurrent(statement):
            if not fired and "SELECT COALESCE(MAX(revision)" in statement:
                fired.append(True)
                other.put("root","operator-task","user","revised")
                other.put("root","second","assistant","answer")
        self.db.db.set_trace_callback(concurrent)
        try:
            page = history.page("this","root",None,30)
        finally:
            self.db.db.set_trace_callback(None)
        self.assertTrue(fired)
        self.assertEqual(["old"],[m["content"] for m in page["items"]])
        delta = history.page("this","root",None,30,page["revision"])
        self.assertEqual(["revised","answer"], [m["content"] for m in delta["items"]])

    def test_existing_resumed_runs_indexed_once_and_page_with_equal_activity_times(self):
        db = self.db.db
        db.execute("CREATE TABLE dialog_runs(execution TEXT PRIMARY KEY,instance TEXT,conversation TEXT,binding TEXT,session TEXT,started TEXT)")
        db.executemany("INSERT INTO dialog_runs VALUES(?,?,?,?,?,?)", [
            ("a","one","a","bind","s","02"),("later","one","a","bind","s","05"),
            ("early","one","a","bind","s","01"),("b","one","b","bind","t","05"),
            ("c","other","c","bind",None,"06")])
        history = ConversationHistory(self.db)
        one = history.session_page("one",1,selected="a")
        self.assertEqual([{"id":"b","started":"05"}],one["items"])
        self.assertEqual({"id":"a","started":"01"},one["selected"])
        cursor = one["next"]
        two = history.session_page("one",1,(cursor["before"],cursor["before_id"]),"c")
        self.assertEqual([{"id":"a","started":"01"}],two["items"])
        self.assertIsNone(two["selected"])
        self.assertIsNone(two["next"])
        history.bind({"execution_id":"new","instance_id":"one","started_at":"07","spec":{"requires_session_resume":True}})
        self.assertEqual(["new","b","a"],[r["id"] for r in ConversationHistory(self.db).sessions("one")])

    def test_active_workers_precede_saved_sessions_and_idle_instances_across_pages(self):
        node = SimpleNamespace(store=self.db,config=SimpleNamespace(groups={},characters={}))
        with self.db.transaction():
            for i in range(90):
                status = "running" if i < 15 else "idle"
                self.db.put_local("instances", str(i), {"status":status,"created_at":"same",
                                  "last_session":{"resumable": 15 <= i < 60}})
        ids = []
        before = {}
        while True:
            page = instance_page(node, "current", "", before.get("before"), before.get("before_id"), None,
                                 operator=True,before_rank=before.get("before_rank"))
            ids.extend(int(item["instance_id"]) for item in page["items"])
            before = page["next"]
            if not before:
                break
        self.assertEqual(90,len(set(ids)))
        self.assertEqual(set(range(15)),set(ids[:15]))
        self.assertEqual(set(range(15,60)),set(ids[15:60]))
        self.assertEqual(set(range(60,90)),set(ids[60:]))

    def test_deep_instance_page_seeks_past_history_and_handles_tied_boundaries(self):
        db = self.db.db
        def row(i):
            key=f"inst-{i:05}"
            return ("instances",key,json.dumps({"instance_id":key,"role_id":"writer","status":"closed",
                "created_at":f"{i//50:05}","slot":None,"step_outputs":{"internal":"private"}}))
        with self.db.transaction():
            db.executemany("INSERT INTO local VALUES(?,?,?)",(row(i) for i in range(10000)))
            self.db.put_local("instances","live",{"instance_id":"live","role_id":"writer","status":"running","slot":0})
        node=SimpleNamespace(store=self.db,config=SimpleNamespace(groups={},characters={"writer":{"name":"研究员"}}))
        ticks=[]
        db.set_progress_handler(lambda: ticks.append(1) or 0,100)
        try:
            page=instance_page(node,"closed","","00001","inst-00053","live",operator=True,before_rank=2)
            live=instance_page(node,"standing","",None,None,"inst-00001",operator=False)
        finally:
            db.set_progress_handler(None,0)
        self.assertLess(len(ticks),65)
        self.assertEqual([f"inst-{i:05}" for i in range(52,12,-1)],[i["instance_id"] for i in page["items"]])
        self.assertNotIn("step_outputs",page["items"][0])
        self.assertEqual("live",page["selected"]["instance_id"])
        self.assertEqual(1,live["standing_count"])
        self.assertIsNone(live["selected"])
        self.assertEqual("live",live["items"][0]["instance_id"])
        self.assertEqual(40,len(instance_page(node,"closed","研究员",None,None,None,operator=True)["items"]))
