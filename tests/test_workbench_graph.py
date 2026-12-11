import tempfile
import unittest
from pathlib import Path

from cordate.state import SQLiteStore
from cordate.web.materials import PAGE_SIZE, graph_page, overview, prepare_graph_index, status_page


class WorkbenchGraphTests(unittest.TestCase):
    def test_warm_graph_retains_bounded_reads_as_the_offline_queue_grows(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from cordate.web import materials

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "graph.sqlite"
            store, writer = SQLiteStore(path), SQLiteStore(path)
            self.addCleanup(store.close)
            self.addCleanup(writer.close)
            schema = {"kind": "graph", "offline_append": True, "graph_links": {"refs": "outgoing"}}

            def node(key, refs=()):
                return {"id": key, "record_type": "node", "record_state": "active",
                        "domain": {"refs": [{"material": "facts", "id": ref} for ref in refs]}}

            def draft(key, record, material="facts", *, registered=True):
                if registered:
                    writer.register_operation(key, {"owner": "shared"})
                writer.put_local("network_outbox", key, {"type": "append", "material": material, "record": record})

            graph = lambda: graph_page(store, "facts", schema, focus="hub")
            store.put_record("facts", "shared", node("hub"))
            draft("visible", node("leaf", ["hub"]))
            draft("late", node("late-leaf", ["hub"]), registered=False)
            self.assertEqual(2, graph()["total_nodes"])
            view = materials._material_view

            def measured():
                samples = []

                @contextmanager
                def counted(store):
                    with view(store) as db:
                        db.set_progress_handler(lambda: samples.append(1) or 0, 100)
                        try:
                            yield db
                        finally:
                            db.set_progress_handler(None, 0)

                with patch.object(materials, "_material_view", counted):
                    return graph(), len(samples)

            first, small = measured()
            with writer.transaction():
                for index in range(8192):
                    key = f"d{index:05}"
                    draft(key, node(key))
                draft("other", node("other"), material="elsewhere")
            grown, large = measured()
            self.assertEqual(first["items"], grown["items"])
            self.assertEqual(8194, grown["total_nodes"])
            self.assertLess(large, small + 75)
            draft("visible", node("leaf"), registered=False)
            self.assertEqual(["hub"], [item["id"] for item in graph()["items"]])
            draft("visible", node("leaf", ["hub"]), registered=False)
            self.assertEqual(first["items"], graph()["items"])
            writer.register_operation("late", {"owner": "shared"})
            self.assertEqual(8195, graph()["total_nodes"])
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with writer.transaction():
                    writer.save_receipt("late", {"status": "rejected", "operation_id": "late"})
                    raise RuntimeError("rollback")
            self.assertEqual(8195, graph()["total_nodes"])
            writer.save_receipt("late", {"status": "rejected", "operation_id": "late"})
            writer.delete_local("network_outbox", "visible")
            self.assertEqual(8193, graph()["total_nodes"])
            self.assertEqual(["hub"], [item["id"] for item in graph()["items"]])

    def test_draft_graph_backfill_resumes_with_live_edits_on_both_sides_of_cursor(self):
        from contextlib import closing
        from cordate.web import materials

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "graph.sqlite"
            with closing(SQLiteStore(path)) as store:
                def draft(key, state="active"):
                    store.register_operation(key, {"owner": "shared"})
                    store.put_local("network_outbox", key, {"type": "append", "material": "map", "record": {
                        "id": key, "record_type": "node", "record_state": state,
                    }})

                with store.transaction():
                    for index in range(270):
                        draft(f"d{index:03}")
                    self.assertFalse(materials._draft_graph_batch(store.db))
                    self.assertFalse(materials._draft_graph_batch(store.db))
                with store.transaction():
                    draft("before")
                    draft("d040", "void")
                    draft("d260", "void")
                    draft("z-after")
                    store.save_receipt("d045", {"status": "rejected", "operation_id": "d045"})
                    store.delete_local("network_outbox", "d269")
            with closing(SQLiteStore(path)) as reopened:
                schema = {"kind": "graph", "offline_append": True}
                self.assertEqual(268, graph_page(reopened, "map", schema)["total_nodes"])
                for key in ("before", "z-after"):
                    self.assertEqual([key], graph_page(reopened, "map", schema, focus=key)["matches"])
                for key in ("d040", "d045", "d260", "d269"):
                    self.assertEqual([], graph_page(reopened, "map", schema, focus=key)["matches"])

    def test_neighbor_paging_seeks_past_many_copies_of_the_same_edge(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from cordate.web import materials

        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteStore(Path(temp) / "graph.sqlite")
            self.addCleanup(store.close)
            prepare_graph_index(store)
            with store.transaction():
                for key in ("hub", *(f"n{i:02}" for i in range(52))):
                    store.put_record("facts", "shared", {"id": key, "record_type": "node", "record_state": "active"})
                for i in range(8192 + 52):
                    destination = f"n{i if i < 52 else 0:02}"
                    store.put_record("facts", "shared", {
                        "id": f"edge-{i:05}", "record_type": "edge", "record_state": "active",
                        "relation": {"from": {"material": "facts", "id": "hub"}, "type": "rel",
                                     "to": {"material": "facts", "id": destination}},
                    })
            schema = {"kind": "graph"}
            graph_page(store, "facts", schema, focus="hub")
            view = materials._material_view
            instructions = []

            @contextmanager
            def counted(store):
                with view(store) as db:
                    db.set_progress_handler(lambda: instructions.append(1) or 0, 100)
                    try:
                        yield db
                    finally:
                        db.set_progress_handler(None, 0)

            with patch.object(materials, "_material_view", counted):
                first = graph_page(store, "facts", schema, focus="hub")
                next_page = graph_page(store, "facts", schema, focus="hub", cursor=first["neighbor_cursor"])
            self.assertEqual(("n47", "rel", 0), first["neighbor_cursor"])
            self.assertIsNone(next_page["neighbor_cursor"])
            edges = [row["relation"]["to"]["id"] for page in (first, next_page) for row in page["items"]
                     if row["record_type"] == "edge"]
            self.assertEqual([f"n{i:02}" for i in range(52)], edges)
            self.assertLess(len(instructions), 350)

    def test_status_counts_and_search_cover_later_pages_of_an_arbitrary_material(self):
        schema = {"kind":"list","domain_fields":{"species":{"type":"string"}},
                  "status_values":["incubating","sampled"]}
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteStore(Path(temp)/"s.db")
            self.addCleanup(store.close)
            for i in range(53):
                row = {"id":f"sample-{i:03}","record_state":"active","record_type":"item",
                       "created_at":"2026-01-01T10:00:00Z","status":"sampled" if i==0 else "incubating",
                       "domain":{"species":"rare" if i==0 else "common"}}
                store.put_record("cultures","shared",row)
            store.put_record("cultures","private-worker",dict(row,id="private",status="sampled"))
            first = status_page(store,"cultures",schema)
            self.assertEqual({"incubating":52,"sampled":1},first["counts"])
            self.assertEqual(40,len(first["items"]))
            second = status_page(store,"cultures",schema,**first["cursor"])
            self.assertEqual(53,len({r["id"] for r in first["items"]+second["items"]}))
            filtered = status_page(store,"cultures",schema,status="sampled",q="rare")
            self.assertEqual(["sample-000"],[r["id"] for r in filtered["items"]])
    def test_status_paging_covers_undated_rows_and_counts_all_unset_states(self):
        for proposals in (False, True):
            with self.subTest(proposals=proposals), tempfile.TemporaryDirectory() as tmp:
                store = SQLiteStore(Path(tmp)/"db")
                try:
                    schema = {"kind":"list", "status_values":["done"]}
                    with store.transaction():
                        for i in range(96):
                            row = {"id":f"r{i:03d}", "domain":{}, "record_type":"item",
                                   "record_state":"proposal" if proposals else "active"}
                            if i < 19:
                                row["created_at"] = "2026-01-01T00:00:00Z"
                            elif i % 2:
                                row["created_at"] = ""
                            if i % 2:
                                row["status"] = ""
                            store.put_record("notes","shared",row)
                    cursor, ids = {}, []
                    for _ in range(4):
                        page = status_page(store,"notes",schema,status="",proposals=proposals,**cursor)
                        self.assertEqual({"":96}, page["counts"])
                        ids.extend(item["id"] for item in page["items"])
                        if not page["cursor"]:
                            break
                        cursor = page["cursor"]
                    self.assertEqual(96, len(ids))
                    self.assertEqual(96, len(set(ids)))
                    for original_null in (None, "null"):
                        legacy = status_page(store,"notes",schema,status="",proposals=proposals,
                                             before=original_null,before_id=ids[39])
                        self.assertEqual(ids[40:80],[r["id"] for r in legacy["items"]])
                    if not proposals:
                        self.assertEqual({"":96}, overview(store,{"notes":schema})["notes"]["statuses"])
                finally:
                    store.close()

    def test_versioned_status_pages_share_counts_and_reset_only_on_relevant_changes(self):
        schema = {"status_values":["open","done"], "offline_append":True}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"db"
            store, writer = SQLiteStore(path), SQLiteStore(path)
            self.addCleanup(store.close)
            self.addCleanup(writer.close)
            def item(i):
                return {"id":f"r{i:03d}","record_type":"item","record_state":"active","status":"open"}
            with store.transaction():
                for i in range(95):
                    store.put_record("notes","shared",item(i))
            first = status_page(store,"notes",schema,status="open")
            def more(page=first, status="open"):
                return status_page(store,"notes",schema,status=status,version=page["version"],**page["cursor"])
            writer.put_record("other","shared",item(98))
            writer.put_record("notes","private-worker",item(99))
            with self.assertRaises(RuntimeError), writer.transaction():
                writer.put_record("notes","shared",item(96))
                raise RuntimeError("rollback")
            second = more()
            self.assertEqual(first["version"],second["version"])
            self.assertNotIn("counts",second)
            self.assertNotIn("reset",second)
            self.assertFalse({r["id"] for r in first["items"]} & {r["id"] for r in second["items"]})
            writer.put_record("notes","shared",{**item(94),"status":"done"})
            revised = more()
            self.assertTrue(revised["reset"])
            self.assertEqual({"open":94,"done":1},revised["counts"])
            self.assertEqual("r093",revised["items"][0]["id"])
            self.assertEqual(["r094"],[row["id"] for row in more(revised,status="done")["items"]])

            command = {"owner":"shared","operation_id":"draft-1"}
            writer.register_operation("draft-1",command)
            writer.put_local("network_outbox","draft-1",{"material":"notes","type":"append","record":item(97)})
            added = more(revised)
            self.assertTrue(added["reset"])
            self.assertEqual("r097", added["items"][0]["id"])
            writer.note_deferred_draft("draft-1","content_not_ready")
            self.assertNotIn("reset",more(added))
            writer.save_receipt("draft-1",{"status":"rejected","operation_id":"draft-1"})
            removed = more(added)
            self.assertTrue(removed["reset"])
            self.assertEqual(revised["counts"],removed["counts"])

    def test_status_cursor_tracks_visible_draft_changes_across_connections(self):
        schema = {"offline_append":True, "domain_fields":{"text":{"type":"string"}}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"db"
            store, writer = SQLiteStore(path), SQLiteStore(path)
            self.addCleanup(store.close)
            self.addCleanup(writer.close)
            with store.transaction():
                for n in range(45):
                    store.put_record("notes","shared",{"id":f"r{n:02}", "record_state":"active", "status":"open"})
            def draft(text, status="open"):
                return {"type":"append", "material":"notes", "record":{
                    "id":"z-draft", "record_state":"active", "status":status, "domain":{"text":text}}}
            def more(page):
                return status_page(store,"notes",schema,version=page["version"],**page["cursor"])
            def unchanged(page):
                resumed = more(page)
                self.assertEqual(page["version"],resumed["version"])
                self.assertNotIn("reset",resumed)
                self.assertNotIn("counts",resumed)
            first = status_page(store,"notes",schema)
            self.assertIsNone(store.db.execute("SELECT name FROM sqlite_master WHERE name='workbench_draft_versions'").fetchone())
            writer.put_local("network_outbox","draft",draft("first draft"))
            unchanged(first)  # Without the operation this row is invisible.
            writer.register_operation("draft",{"owner":"shared"})
            added = more(first)
            self.assertTrue(added.get("reset"))
            self.assertEqual("first draft",added["items"][0]["label"])
            self.assertEqual({"open":46},added["counts"])

            writer.note_deferred_draft("draft","content_not_ready")
            writer.register_operation("other",{"owner":"shared"})
            writer.put_local("network_outbox","other",{**draft("other topic"),"material":"other-notes"})
            with self.assertRaises(RuntimeError), writer.transaction():
                writer.put_local("network_outbox","draft",draft("uncommitted change","done"))
                unchanged(added)
                raise RuntimeError("rollback")
            unchanged(added)

            writer.put_local("network_outbox","draft",draft("corrected measurement"))
            corrected = more(added)
            self.assertTrue(corrected.get("reset"),"Changing just the draft body must reset the cursor")
            self.assertEqual("corrected measurement",corrected["items"][0]["label"])
            self.assertEqual({"open":46},corrected["counts"])
            writer.put_local("network_outbox","draft",draft("corrected measurement","done"))
            finished = more(corrected)
            self.assertTrue(finished.get("reset"),"Changing the draft status must reset its counts")
            self.assertEqual({"open":45,"done":1},finished["counts"])
            self.assertEqual("done",finished["items"][0]["status"])

            writer.save_receipt("draft",{"status":"rejected","operation_id":"draft"})
            hidden = more(finished)
            self.assertTrue(hidden.get("reset"))
            self.assertEqual({"open":45},hidden["counts"])
            writer.put_local("network_outbox","draft",draft("recovered note"))
            unchanged(hidden)  # A retained outbox entry with a receipt is still invisible.
            with writer.transaction():
                writer.db.execute("UPDATE operations SET receipt=NULL WHERE id='draft'")
            restored = more(hidden)
            self.assertTrue(restored.get("reset"))
            self.assertEqual({"open":46},restored["counts"])
            self.assertEqual("recovered note",restored["items"][0]["label"])

    def test_mixed_status_pages_order_drafts_and_confirmed_rows_across_tied_and_missing_dates(self):
        schema = {"offline_append":True, "status_values":["open","done"]}
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteStore(Path(temp)/"db")
            self.addCleanup(store.close)
            with store.transaction():
                for state in ("active","proposal"):
                    for n in range(106):
                        key = f"{state}-{n:03}"
                        row = {"id":key, "record_state":state, "status":"done" if n >= 100 else "open"}
                        if n < 56:
                            row["created_at"] = "2026-01-01"
                        elif n%4 < 2:
                            row["created_at"] = ""
                        if n%2:
                            store.register_operation(key,{"owner":"shared","operation_id":key})
                            store.put_local("network_outbox",key,{"material":"notes","type":"append","record":row})
                        else:
                            store.put_record("notes","shared",row)
            for state in ("active","proposal"):
                with self.subTest(state=state):
                    expected = [f"{state}-{n:03}" for n in [*range(55,-1,-1),*range(99,55,-1)]]
                    first = status_page(store,"notes",schema,status="open",proposals=state=="proposal")
                    self.assertEqual({"open":100,"done":6},first["counts"])
                    self.assertEqual(expected[:40],[r["id"] for r in first["items"]])
                    page = first
                    for start in (40,80):
                        page = status_page(store,"notes",schema,status="open",proposals=state=="proposal",
                                           version=first["version"],**page["cursor"])
                        self.assertEqual(first["version"],page["version"])
                        self.assertNotIn("counts",page)
                        self.assertEqual(expected[start:start+40],[r["id"] for r in page["items"]])
                    self.assertIsNone(page["cursor"])

    def test_status_page_keeps_one_wal_snapshot_while_the_node_saves_a_change(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        from cordate.web import materials
        schema = {"status_values":["open","done"]}
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteStore(Path(temp)/"db")
            self.addCleanup(store.close)
            with store.transaction():
                for i in range(45):
                    store.put_record("notes","shared",{"id":str(i),"record_state":"active","status":"open"})
            started, release = threading.Event(), threading.Event()
            version = materials._status_version
            def pause(*args):
                result = version(*args)
                started.set()
                if not release.wait(4):
                    raise AssertionError("writer blocked by a status read")
                return result
            with ThreadPoolExecutor(max_workers=2) as pool, patch.object(materials,"_status_version",side_effect=pause):
                reading = pool.submit(status_page, store,"notes",schema)
                try:
                    self.assertTrue(started.wait(2))
                    writing = pool.submit(store.put_record,"notes","shared",{"id":"9","record_state":"active","status":"done"})
                    writing.result(timeout=2)
                finally:
                    release.set()
                page = reading.result()
            self.assertEqual({"open":45},page["counts"])
            self.assertEqual({"open"},{row["status"] for row in page["items"]})
            refresh = status_page(store,"notes",schema,version=page["version"],**page["cursor"])
            self.assertTrue(refresh["reset"])
            self.assertEqual({"done":1,"open":44}, refresh["counts"])

    def test_continuation_seeks_past_tied_draft_dates_without_scanning_the_queue(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from cordate.web import materials
        schema = {"offline_append":True}
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp)/"db")
            self.addCleanup(store.close)
            with store.transaction():
                for n in range(2000):
                    op = f"r{n:04}"
                    row = {"id":op, "record_state":"active", "status":"open", "created_at":"2026-01-01T00:00:00Z"}
                    store.register_operation(op, {"operation_id":op})
                    store.put_local("network_outbox",op,{"type":"append","material":"notes","record":row})
            view = materials._material_view
            for status in (None, "open"):
                first = status_page(store,"notes",schema,status=status)
                self.assertEqual(2000,first["total"])
                ticks = 0
                def count():
                    nonlocal ticks
                    ticks += 1
                    return 0
                @contextmanager
                def measured(store):
                    with view(store) as db:
                        db.set_progress_handler(count,100)
                        try:
                            yield db
                        finally:
                            db.set_progress_handler(None,0)
                with patch.object(materials,"_material_view",measured):
                    page = status_page(store,"notes",schema,status=status,version=first["version"],**first["cursor"])
                self.assertEqual([f"r{n:04}" for n in range(1959,1919,-1)], [r["id"] for r in page["items"]])
                self.assertNotIn("counts",page)
                self.assertLess(ticks,150, "Continuing one page must not read or sort the tied queue")

    def test_one_draft_does_not_sort_the_confirmed_overview_history(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from cordate.web import materials
        schema = {"offline_append":True}
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp)/"db")
            self.addCleanup(store.close)
            def row(key):
                return {"id":key,"record_state":"active","record_type":"item","status":"done","created_at":"2026-01-01"}
            with store.transaction():
                for i in range(1500):
                    store.put_record("notes","shared",row(f"r{i:04}"))
            overview(store,{"notes":schema})
            view = materials._material_view
            def measured():
                steps = 0
                @contextmanager
                def traced(store):
                    def progress():
                        nonlocal steps
                        steps += 1
                        return 0
                    with view(store) as db:
                        db.set_progress_handler(progress, 10)
                        try:
                            yield db
                        finally:
                            db.set_progress_handler(None, 0)
                with patch.object(materials,"_material_view",traced):
                    result = overview(store,{"notes":schema})["notes"]
                return result, steps
            confirmed, baseline = measured()
            self.assertEqual(1500, confirmed["count"])
            store.register_operation("draft",{"owner":"shared"})
            store.put_local("network_outbox","draft",{"type":"append","material":"notes","record":row("new")})
            mixed, with_draft = measured()
            self.assertEqual({"done":1501}, mixed["statuses"])
            self.assertEqual(["new","r0000","r0001","r0002","r0003"],[r["id"] for r in mixed["items"]])
            self.assertLess(with_draft, baseline + 150)

    def test_material_totals_do_not_scan_confirmed_history_after_more_writes(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from cordate.web import materials

        schema = {"kind":"graph", "status_values":["open", "done"]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.db"
            store = SQLiteStore(path)
            writer = SQLiteStore(path)
            self.addCleanup(store.close)
            self.addCleanup(writer.close)

            def record(i, **fields):
                return {"id":f"r{i:05d}", "record_state":"active", "record_type":"node",
                        "status":"open", "created_at":"2026-01-01", **fields}

            def append_nodes(start, end):
                with writer.transaction():
                    for i in range(start, end):
                        writer.put_record("notes", "shared", record(i))

            def read_pages():
                return (overview(store, {"notes":schema})["notes"], status_page(store, "notes", schema),
                        status_page(store, "notes", schema, proposals=True),
                        graph_page(store, "notes", schema, focus="r00002"))

            view = materials._material_view

            def measured():
                ticks = 0

                def progress():
                    nonlocal ticks
                    ticks += 1
                    return 0

                @contextmanager
                def traced(store):
                    with view(store) as db:
                        db.set_progress_handler(progress, 100)
                        try:
                            yield db
                        finally:
                            db.set_progress_handler(None, 0)

                with patch.object(materials, "_material_view", traced):
                    pages = read_pages()
                return pages, ticks

            append_nodes(0, 300)
            read_pages()
            initial, baseline = measured()
            self.assertEqual(300, initial[3]["total_nodes"])
            append_nodes(300, 12000)
            writer.put_record("notes", "shared", record(0, status="done"))
            writer.put_record("notes", "shared", record(1, record_state="proposal", status="review"))
            writer.put_record("notes", "shared", record(12000, record_type="item", status=None))
            writer.put_record("notes", "private", record(12001))
            with writer.transaction():
                writer.db.execute("DELETE FROM records WHERE material='notes' AND owner='shared' AND id='r00003'")
            with self.assertRaises(RuntimeError), writer.transaction():
                writer.put_record("notes", "shared", record(2, record_state="void"))
                raise RuntimeError("roll back record and totals")
            (summary, current, proposals, graph), grown = measured()
            expected = {"open":11997, "done":1, "":1}
            self.assertEqual(expected, summary["statuses"])
            self.assertEqual(expected, current["counts"])
            self.assertEqual({"review":1}, proposals["counts"])
            self.assertEqual(11998, graph["total_nodes"])
            self.assertLess(grown, baseline + 60, (baseline, grown))

    def test_material_totals_resume_backfill_with_writes_on_both_sides_of_cursor(self):
        from unittest.mock import patch
        from cordate.web import material_totals

        def node(rid, **changes):
            return {"id":rid, "record_state":"active", "record_type":"node", "status":"open", **changes}

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.db"
            with patch.object(material_totals, "BATCH_SIZE", 3):
                store = SQLiteStore(path)
                try:
                    with store.transaction():
                        for rid in ("b", "d", "f", "h", "z"):
                            store.put_record("notes", "shared", node(rid))
                        self.assertFalse(material_totals._build_batch(store.db, "notes"))
                    self.assertEqual(("z", "f", 0), tuple(store.db.execute(
                        "SELECT through_id,after_id,ready FROM workbench_material_total_build WHERE material='notes'").fetchone()))
                    with store.transaction():
                        store.put_record("notes", "shared", node("a", status=None))
                        store.put_record("notes", "shared", node("g", status="done"))
                        store.put_record("notes", "shared", node("zz"))
                        store.put_record("notes", "shared", node("d", record_state="proposal", status="review"))
                        store.put_record("notes", "shared", node("h", record_type="item"))
                        store.db.execute("DELETE FROM records WHERE material='notes' AND id IN ('b','z')")
                finally:
                    store.close()

                reopened = SQLiteStore(path)
                try:
                    schema = {"kind":"graph"}
                    expected = {"":1, "done":1, "open":3}
                    current = status_page(reopened, "notes", schema)
                    self.assertEqual(expected, current["counts"])
                    self.assertEqual({"review":1}, status_page(reopened, "notes", schema, proposals=True)["counts"])
                    self.assertEqual(4, graph_page(reopened, "notes", schema)["total_nodes"])
                    self.assertEqual(expected, overview(reopened, {"notes":schema})["notes"]["statuses"])
                finally:
                    reopened.close()

    def test_graph_build_resumes_with_concurrent_edits_and_no_duplicate_edges(self):
        from cordate.web.materials import _graph_index_batch
        schema={"kind":"graph","domain_fields":{"text":{"type":"string"}},"graph_links":{"parents":"incoming"}}
        def node(key, parents=()):
            return {"id":key,"record_state":"active","record_type":"node","domain":{"text":key,
                    "parents":[{"material":"map","id":parent} for parent in parents]}}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.sqlite"
            store=SQLiteStore(path)
            try:
                with store.transaction():
                    for i in range(1100):
                        store.put_record("map","shared",node(f"n{i:04}",["n0000"] if i else []))
                with store.transaction():
                    self.assertFalse(_graph_index_batch(store.db))
                with store.transaction():
                    self.assertFalse(_graph_index_batch(store.db))
                store.put_record("map","shared",node("n0001",["n0002"]))
                store.put_record("map","shared",node("n0900",["n0002"]))
                store.put_record("map","private",node("n0900",["n0002"]))
                store.put_record("map","shared",node("after",["n0002"]))
            finally:
                store.close()
            reopened=SQLiteStore(path)
            self.addCleanup(reopened.close)
            before=reopened.shared_digest()
            page=graph_page(reopened,"map",schema,focus="n0002")
            self.assertEqual(before,reopened.shared_digest())
            self.assertEqual(1101,page["total_nodes"])
            self.assertEqual({"n0001","n0900","after"}, {item["relation"]["to"]["id"] for item in page["items"]
                             if item["record_type"]=="edge" and item["relation"]["from"]["id"]=="n0002"})
            self.assertEqual(1100,reopened.db.execute("SELECT count(*) FROM workbench_links").fetchone()[0])
            self.assertIsNone(reopened.get_local("graph_index","building"))

    def test_graph_windows_follow_material_schema_and_stay_bounded(self):
        schema = {"kind":"graph","domain_fields":{"claim":{"type":"string"}},"graph_links":{"parents":"incoming"}}
        parent = {"material":"evidence","id":"center"}
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteStore(Path(temp)/"s.db")
            self.addCleanup(store.close)
            def node(key, title, **domain):
                return {"id":key,"record_type":"node","record_state":"active","domain":{"claim":title,**domain}}
            store.put_record("evidence","shared",node("center","Main"))
            prepare_graph_index(store)
            with store.transaction():
                for i in range(100):
                    store.put_record("evidence","shared",node(f"leaf-{i:03}","x"*200+"needle",parents=[parent]))
            store.put_record("evidence","private-instance",node("leaf-001","secret"))
            focus = graph_page(store,"evidence",schema,focus="center")
            self.assertIsNotNone(focus["neighbor_cursor"])
            page2=graph_page(store,"evidence",schema,focus="center",cursor=focus["neighbor_cursor"])
            def dest(page):
                return {r["relation"]["to"]["id"] for r in page["items"] if r["record_type"]=="edge"}
            self.assertEqual(PAGE_SIZE,len(dest(focus)))
            self.assertTrue(dest(focus).isdisjoint(dest(page2)))
            found=graph_page(store,"evidence",schema,query="needle")
            self.assertEqual(PAGE_SIZE,len(found["matches"]))
            self.assertTrue(all(len(r.get("label",""))<=100 for r in found["items"]))
            store.put_record("evidence","shared",node("leaf-001","changed"))
            self.assertEqual([],list(dest(graph_page(store,"evidence",schema,focus="leaf-001"))))
            self.assertEqual(101,overview(store,{"evidence":schema})["evidence"]["count"])
            self.assertEqual(0,store.db.execute("SELECT count(*) FROM query_rows").fetchone()[0])
            schema["offline_append"] = True
            draft = node("offline-leaf","not yet confirmed",parents=[parent])
            store.register_operation("draft-op", {"owner":"shared"})
            store.put_local("network_outbox","draft-op",{"type":"append","material":"evidence","record":draft})
            self.assertEqual({"offline-leaf"}, dest(graph_page(store,"evidence",schema,focus="offline-leaf")))
            self.assertEqual(102,overview(store,{"evidence":schema})["evidence"]["count"])

    def test_neighbor_cursor_survives_edits_deletes_and_parallel_evidence(self):
        schema = {"graph_links": {"parents": "incoming"}}
        def row(key, **domain):
            return {"id": key, "record_state": "active", "record_type": "node", "domain": domain}
        def ref(key):
            return {"material": "map", "id": key}
        def edge(key, src, dst):
            return dict(row(key), record_type="edge", relation={"from": ref(src), "to": ref(dst), "type": "parents"})
        def relations(page):
            return [(r["relation"]["from"]["id"], r["relation"]["to"]["id"])
                    for r in page["items"] if r["record_type"] == "edge"]
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp) / "s.db")
            self.addCleanup(store.close)
            with store.transaction():
                store.put_record("map", "shared", row("hub", parents=[ref("hub")]))
                for i in range(100):
                    store.put_record("map", "shared", row(f"leaf-{i:02}", parents=[ref("hub")]))
                # One self-link and the outgoing edge for leaf-46 end the first page.
                # The reverse edge on the same label must survive at the start of the next page.
                for i in range(60):
                    store.put_record("map", "shared", edge(f"copy-{i}", "hub", "leaf-46"))
                store.put_record("map", "shared", edge("reverse", "leaf-46", "hub"))
                store.put_record("map", "shared", edge("self", "hub", "hub"))
            first = graph_page(store, "map", schema, focus="hub")
            self.assertEqual(("leaf-46", "parents", 0), first["neighbor_cursor"])
            store.put_record("map", "shared", row("leaf-05", text="updated", parents=[ref("hub")]))
            store.put_record("map", "shared", row("leaf-06"))
            store.put_record("map", "shared", row("leaf-90"))
            store.put_record("map", "shared", row("aaa", parents=[ref("hub")]))
            store.put_record("map", "shared", row("zzz", parents=[ref("hub")]))
            result = relations(first)
            cursor = first["neighbor_cursor"]
            while cursor:
                page = graph_page(store, "map", schema, focus="hub", cursor=cursor)
                self.assertLessEqual(len(relations(page)), PAGE_SIZE)
                result.extend(relations(page))
                cursor = page["neighbor_cursor"]
            expected = {("hub", f"leaf-{i:02}") for i in range(100) if i != 90}
            expected.update({("hub", "hub"), ("leaf-46", "hub"), ("hub", "zzz")})
            self.assertCountEqual(expected, result)
            self.assertIn(("hub", "aaa"), relations(graph_page(store, "map", schema, focus="hub")))

    def test_neighbor_cursor_merges_draft_nodes_and_edges_as_they_are_confirmed(self):
        schema = {"graph_links": {"refs": "incoming"}, "offline_append": True}
        def ref(key):
            return {"material": "map", "id": key}
        def node(key, parents=()):
            return {"id": key, "record_state": "active", "record_type": "node",
                    "domain": {"refs": [ref(p) for p in parents]}}
        def edge(key, dst):
            return dict(node(key), record_type="edge", relation={"from": ref("hub"), "to": ref(dst), "type": "refs"})
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp) / "s.db")
            self.addCleanup(store.close)
            def draft(record):
                key = record["id"]
                store.register_operation(key, {"owner": "shared"})
                store.put_local("network_outbox", key, {"type": "append", "material": "map", "record": record})
            with store.transaction():
                store.put_record("map", "shared", node("hub"))
                for i in range(47):
                    store.put_record("map", "shared", node(f"n{i:02}", ["hub"]))
                draft(node("n47", ["hub"]))
                draft(node("n48"))
                store.put_record("map", "shared", edge("confirmed", "n48"))
                store.put_record("map", "shared", node("n49", ["hub"]))
                draft(edge("duplicate", "n49"))
                store.put_record("map", "shared", node("n50"))
                draft(edge("pending", "n50"))
                store.put_record("map", "private", node("n51"))
                draft(edge("invisible", "n51"))
            first = graph_page(store, "map", schema, focus="hub")
            self.assertEqual(("n47", "refs", 0), first["neighbor_cursor"])
            with store.transaction():
                store.put_record("map", "shared", node("n47", ["hub"]))
                store.save_receipt("n47", {"status": "committed", "operation_id": "n47"})
            second = graph_page(store, "map", schema, focus="hub", cursor=first["neighbor_cursor"])
            self.assertEqual(52, second["total_nodes"])
            self.assertIsNone(second["neighbor_cursor"])
            self.assertEqual(["n48", "n49", "n50"], [r["relation"]["to"]["id"] for r in second["items"]
                                                      if r["record_type"] == "edge"])
            with store.transaction():
                from unittest.mock import patch
                with patch("cordate.web.materials._sample_edges", side_effect=RuntimeError("read failed")):
                    with self.assertRaisesRegex(RuntimeError, "read failed"):
                        graph_page(store, "map", schema, query="n48")
                found = graph_page(store, "map", schema, query="n48")
                self.assertEqual(["n48"], found["matches"])
                self.assertTrue(any(r.get("relation", {}).get("from") == ref("hub") for r in found["items"]))
                for catalog in ("sqlite_master", "sqlite_temp_master"):
                    self.assertEqual(0, store.db.execute(
                        f"SELECT count(*) FROM {catalog} WHERE name GLOB 'graph_pending_*'").fetchone()[0])

    def test_checkpoint_install_and_rollback_preserve_live_graph_cursor(self):
        schema = {"graph_links": {"parents": "incoming"}}
        def node(key, linked=True):
            return {"id": key, "record_state": "active", "record_type": "node", "domain": {
                "parents": [{"material": "map", "id": "hub"}] if linked else []}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SQLiteStore(root / "local.sqlite")
            source = SQLiteStore(root / "source.sqlite")
            staging = SQLiteStore(root / "staging.sqlite")
            for db in (store, source, staging):
                self.addCleanup(db.close)
            for db, size in ((store, 52), (source, 51)):
                with db.transaction():
                    db.put_record("map", "shared", node("hub", False))
                    for i in range(size):
                        db.put_record("map", "shared", node(f"n{i:02}", db is store or i != 48))
            store.put_record("map", "private", node("n51"))
            source.put_record("map", "shared", node("z"))
            first = graph_page(store, "map", schema, focus="hub")
            cursor = first["neighbor_cursor"]
            def tail():
                result = graph_page(store, "map", schema, focus="hub", cursor=cursor)
                return [r["relation"]["to"]["id"] for r in result["items"] if r["record_type"] == "edge"]
            before = store.shared_digest()
            source.export_checkpoint(root / "checkpoint")
            staging.import_checkpoint(root / "checkpoint")
            def interrupt():
                raise RuntimeError("interrupted checkpoint")
            with self.assertRaisesRegex(RuntimeError, "interrupted checkpoint"):
                store.install_staged_store(staging.path, persist_evidence=interrupt)
            self.assertEqual(before, store.shared_digest())
            self.assertEqual(["n48", "n49", "n50", "n51"], tail())
            store.install_staged_store(staging.path)
            self.assertEqual(source.shared_digest(), store.shared_digest())
            self.assertEqual(["n49", "n50", "z"], tail())
