import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cordate.runtime.history import ConversationHistory, FRAGMENT_CHARS
from cordate.state import SQLiteStore
from cordate_executors.driver import Driver


class StreamStorageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = SQLiteStore(self.root/"state.sqlite")
        self.addCleanup(self.store.close)
        self.history = ConversationHistory(self.store)
        self.spec = dict(execution_id="run",instance_id="worker",requires_session_resume=True)

    async def test_terminal_equal_to_an_earlier_attempt_still_follows_the_last_different_draft(self):
        run = {"execution_id":"run","instance_id":"worker","spec":self.spec}
        self.history.started(run)
        self.history.put("run","output:1","assistant","theorem",append=True)
        self.history.put("run","output:2","assistant","unfinished alternative",append=True)
        for _ in range(2):
            self.history.finished(run,"theorem")
        result = self.history.page("worker","run",None,10)
        self.assertEqual(["theorem","unfinished alternative","theorem"],[m["content"] for m in result["items"]])

    async def test_matching_final_stream_reads_only_the_last_attempts_fragments(self):
        run = {"execution_id":"run","instance_id":"worker","spec":self.spec}
        self.history.started(run)
        for i in range(70):
            self.history.put("run",str(i),"assistant",str(i)*1000,append=True)
        reads = []
        self.store.db.set_trace_callback(lambda sql:reads.append(sql) if "SELECT content FROM dialog_fragments" in sql else None)
        try:
            self.history.finished(run,"69"*1000)
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(1,len(reads))

    async def test_interleaved_item_completion_and_restart_preserve_public_output(self):
        history = self.history
        run = {"execution_id":"run","instance_id":"worker","spec":self.spec}
        history.bind(run)
        text = "题\0🙂" * FRAGMENT_CHARS
        history.put("run","a","assistant",text,append=True)
        history.put("run","b","assistant","other",append=True)
        page = history.page("worker","run",None,30)
        self.assertEqual([text,"other"],[r["content"] for r in page["items"]])
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                history.put("run","a","assistant","partial replacement")
                raise RuntimeError("cancel transaction")
        # A replacement retires every old fragment for the same message id.
        self.assertGreater(self.store.db.execute("SELECT COUNT(*) FROM dialog_fragments WHERE message=?",
                               (page["items"][0]["id"],)).fetchone()[0], 1)
        history.put("run","a","assistant","final")
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM dialog_fragments WHERE message=?",
                              (page["items"][0]["id"],)).fetchone())
        history.put("run","a","assistant"," tail",append=True)
        other = SQLiteStore(self.store.path)
        self.addCleanup(other.close)
        newer = ConversationHistory(other)
        delta = newer.page("worker","run",None,30,page["revision"])
        self.assertEqual([(page["items"][0]["id"],"final tail")],[(r["id"],r["content"]) for r in delta["items"]])
        newer.finished(run,"final tail\nother")
        self.assertEqual(2,len(newer.page("worker","run",None,30)["items"]))
        newer.finished(run,"independent answer")
        self.assertEqual("independent answer",newer.page("worker","run",None,30)["items"][-1]["content"])
        self.assertNotIn("independent answer",str(other.snapshot()))

    async def test_archived_output_polls_seek_to_the_last_known_block(self):
        history = self.history
        history.bind({"execution_id":"run","instance_id":"worker","spec":self.spec})
        prefix = "中🙂" * (FRAGMENT_CHARS * 128) + "tail"
        history.put("run", "output:1", "assistant", prefix, append=True)
        initial = history.page("worker", "run", None, 30, fragments={})
        first, = initial["items"]
        self.assertEqual(prefix, "".join(first["blocks"]))
        self.assertEqual(0, first["from"])
        known = {first["id"]: (first["revision"], len(first["blocks"]))}

        text = "续🙂" * FRAGMENT_CHARS
        history.put("run", "output:1", "assistant", text, append=True)
        ticks = []
        db = self.store.db
        db.set_progress_handler(lambda: ticks.append(1) or 0, 100)
        try:
            change, = history.page("worker", "run", None, 30, initial["revision"], fragments=known)["items"]
        finally:
            db.set_progress_handler(None, 0)
        self.assertEqual(256, change["from"])
        self.assertEqual(3, len(change["blocks"]))
        self.assertLess(len(ticks), 12)
        self.assertEqual(prefix + text, "".join(first["blocks"][:change["from"]] + change["blocks"]))
        legacy, = history.page("worker", "run", None, 30, initial["revision"])["items"]
        self.assertEqual(prefix + text, legacy["content"])
        self.assertNotIn("blocks", legacy)

    async def test_archived_fragment_cursor_recovers_from_replacement_and_legacy_database(self):
        history = self.history
        history.bind({"execution_id":"run","instance_id":"worker","spec":self.spec})
        old = "a" * (2 * FRAGMENT_CHARS) + "fim"
        history.put("run", "output:1", "assistant", old, append=True)
        # Opening an older archive adds its optional cursor information without rewriting fragments.
        self.store.db.execute("ALTER TABLE dialog_messages DROP COLUMN content_base")
        writer = SQLiteStore(self.store.path)
        self.addCleanup(writer.close)
        reopened = ConversationHistory(writer)
        initial, = reopened.page("worker", "run", None, 30, fragments={})["items"]
        known = {initial["id"]: (initial["revision"], len(initial["blocks"]))}
        reopened.put("run", "output:1", "assistant", "z", append=True)
        delta, = reopened.page("worker", "run", None, 30, initial["revision"], fragments=known)["items"]
        self.assertEqual((2, ["fimz"]), (delta["from"], delta["blocks"]))

        replacement = "b" * (2 * FRAGMENT_CHARS) + "new"
        reopened.put("run", "output:1", "assistant", replacement)
        reopened.put("run", "output:1", "assistant", " tail", append=True)
        other = SQLiteStore(self.store.path)
        self.addCleanup(other.close)
        archive = ConversationHistory(other)
        corrected, = archive.page("worker", "run", None, 30, initial["revision"], fragments=known)["items"]
        self.assertEqual(initial["id"], corrected["id"])
        self.assertEqual(0, corrected["from"])
        self.assertEqual(replacement + " tail", "".join(corrected["blocks"]))

    async def test_empty_final_snapshot_retracts_only_its_own_public_fragments(self):
        history = self.history
        history.bind({"execution_id":"run","instance_id":"worker","spec":self.spec})
        history.put("run","output:1","assistant","first attempt",append=True)
        history.put("run","output:2","assistant","early draft",append=True)
        before = history.page("worker","run",None,30)
        history.put("run","output:2","assistant","")
        history.put("run","output:3","assistant","")
        after = history.page("worker","run",None,30)
        self.assertEqual(["first attempt",""], [r["content"] for r in after["items"]])
        changes = history.page("worker","run",None,30,before["revision"])
        self.assertEqual([(before["items"][1]["id"],"")], [(r["id"],r["content"]) for r in changes["items"]])

    async def test_one_off_driver_output_is_live_without_a_persisted_copy(self):
        driver = Driver(SimpleNamespace(root=self.root), SimpleNamespace(store=self.store,history=self.history), None)
        observed = []
        driver.on_event = observed.append
        context,_ = await driver._context({**self.spec,"requires_session_resume":False})
        for i in range(30):
            await context.emit({"type":"output","item":"a","text":str(i),"delta":True})
        self.assertEqual([str(i) for i in range(30)], [e["text"] for e in observed])
        view = self.history.live.page("worker","run")
        self.assertEqual("".join(str(i) for i in range(30)), "".join(view["items"][0]["blocks"]))
        self.assertIsNone(self.store.get_local("execution_output","run"))
        self.assertIsNone(self.store.db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'dialog_%'").fetchone())
