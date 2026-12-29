from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from pathlib import Path
import json
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from cordate.errors import ResearchError
from cordate.scaffold import initialize_project
from cordate.state import SQLiteStore
from cordate.web.storage import inspect_folder


class StorageFootprintTests(unittest.TestCase):
    def test_typed_receipt_ids_repair_legacy_direct_messages_without_repeating_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"typed.sqlite"
            store = SQLiteStore(path)
            try:
                for event in ("insert","update"):
                    store.db.execute(f"DROP TRIGGER direct_message_{event}_bound_receipt")
                # Simulate the previous schema marker and the queue states already on disk.
                store.db.execute("CREATE TRIGGER direct_message_update_receipt AFTER UPDATE ON operations BEGIN SELECT 1; END")
                for key, wrong, status, owner in (("1",1,"ready","local"),("0",False,"rejected","local"),
                        ('{"a":1}',{"a":1},"rejected","host_node"),("123",123,"delivered","local")):
                    store.register_operation(key,{"owner":"shared"})
                    store.save_receipt(key,{"operation_id":wrong,"status":"committed"})
                    store.put_local("immediate_messages",key,{"execution_id":"e","owner":owner,"status":status})
            finally:
                store.close()
            upgraded = SQLiteStore(path)
            self.addCleanup(upgraded.close)
            def status(key):
                return upgraded.get_local("immediate_messages",key)["status"]
            self.assertTrue(upgraded.has_misbound_receipts())
            self.assertEqual([],upgraded.confirmed_direct_messages("e",10))
            self.assertEqual(["awaiting_commit","awaiting_commit","queued","delivered"],
                             [status(key) for key in ("1","0",'{"a":1}',"123")])
            upgraded.save_receipt("1",{"operation_id":1,"status":"committed"})
            self.assertEqual("awaiting_commit",status("1"))
            for key in ("1","0",'{"a":1}',"123"):
                upgraded.save_receipt(key,{"operation_id":key,"status":"committed"})
            self.assertFalse(upgraded.has_misbound_receipts())
            self.assertEqual(["ready","ready","queued","delivered"],[status(key) for key in ("1","0",'{"a":1}',"123")])

    def test_direct_message_receipts_migrate_and_move_atomically_into_ready_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"older.sqlite"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE operations(id TEXT PRIMARY KEY,digest TEXT NOT NULL,command TEXT NOT NULL,receipt TEXT)")
                db.execute("CREATE TABLE local(namespace TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(namespace,key))")
                for key, status in (("late","ready"),("deny","ready"),("missing","ready"),("uncertain","delivery_unknown"),
                                    ("done","delivered"),("legacy","saving")):
                    queued = {"operation_id":key,"execution_id":"e","owner":"local","status":status}
                    db.execute("INSERT INTO local VALUES('immediate_messages',?,?)",(key,json.dumps(queued)))
                    if key != "missing":
                        db.execute("INSERT INTO operations VALUES(?,?,?,NULL)",(key,"old","{}"))
            store = SQLiteStore(path)
            self.addCleanup(store.close)
            def status(key):
                return store.get_local("immediate_messages",key)["status"]
            self.assertEqual("awaiting_commit",status("late"))
            receipt = {"operation_id":"late","status":"committed"}
            store.save_receipt("late",{"operation_id":"different","status":"rejected"})
            self.assertEqual("awaiting_commit",status("late"))
            store.db.execute("UPDATE operations SET receipt=NULL WHERE id='late'")
            with self.assertRaises(ValueError):
                with store.transaction():
                    store.save_receipt("late",receipt)
                    self.assertEqual("ready",status("late"))
                    raise ValueError("roll back receipt")
            self.assertEqual((None,"awaiting_commit"),(store.operation_receipt("late"),status("late")))
            for key in ("deny","uncertain","done","legacy"):
                store.save_receipt(key,{"operation_id":key,"status":"rejected" if key=="deny" else "committed"})
            self.assertEqual(["rejected","delivery_unknown","delivered","saving"],
                             [status(key) for key in ("deny","uncertain","done","legacy")])
            store.save_receipt("late",receipt)
            store.db.execute("INSERT INTO operations VALUES('missing','old','{}',?)",
                             (json.dumps({"operation_id":"missing","status":"committed"}),))
            self.assertEqual(["late","missing"],[q["operation_id"] for q,_ in store.confirmed_direct_messages("e",8)])
            self.assertEqual((["e"],"e"),store.direct_message_executions("",None,8))

    def test_idle_empty_wal_does_not_prevent_reclaiming_free_database_pages(self):
        import time
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp) / "state.sqlite3")
            self.addCleanup(store.close)
            store.put_record("notes", "shared", {"id":"kept", "domain":{"body":"scientific data"}})
            expected = store.shared_digest()
            store.db.execute("CREATE TABLE unused_cache(body BLOB)")
            with store.transaction():
                store.db.executemany("INSERT INTO unused_cache VALUES(zeroblob(65536))", (() for _ in range(128)))
            store.db.execute("DROP TABLE unused_cache")
            store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            before = store.db.execute("PRAGMA freelist_count").fetchone()[0]
            size = store.path.stat().st_size
            wal = store.path.with_name(store.path.name + "-wal")
            info = wal.stat()
            self.assertEqual(0, info.st_size)
            store._wal_signature = (info.st_size, info.st_mtime_ns)
            store._checkpoint_after = 0
            store._cursor_sweep_after = time.monotonic() + 60
            store.checkpoint_idle()
            self.assertLess(store.db.execute("PRAGMA freelist_count").fetchone()[0], before)
            self.assertLess(store.path.stat().st_size, size)
            self.assertEqual(expected, store.shared_digest())

    def test_incremental_reclamation_resumes_after_its_own_budget_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp) / "state.sqlite3")
            self.addCleanup(store.close)
            store.db.execute("CREATE TABLE unused_cache(body BLOB)")
            with store.transaction():
                store.db.executemany("INSERT INTO unused_cache VALUES(zeroblob(65536))", (() for _ in range(128)))
            store.db.execute("DROP TABLE unused_cache")
            store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            before = store.db.execute("PRAGMA freelist_count").fetchone()[0]
            wal = store.path.with_name(store.path.name + "-wal")
            info = wal.stat()
            store._wal_signature = (info.st_size, info.st_mtime_ns)
            store._checkpoint_after = 0
            store._cursor_sweep_after = float("inf")
            with patch("cordate.state.store.time.monotonic", side_effect=[100,100,100.2]):
                store.checkpoint_idle()
            partial = store.db.execute("PRAGMA freelist_count").fetchone()[0]
            self.assertGreater(partial, 0)
            self.assertGreater(before - partial, 0)
            self.assertLessEqual(before - partial, 128)
            self.assertEqual(0, wal.stat().st_size)
            # No user write is needed to trigger the remaining reclamation.
            with patch("cordate.state.store.time.monotonic", return_value=101):
                store.checkpoint_idle()
            self.assertEqual(0, store.db.execute("PRAGMA freelist_count").fetchone()[0])

    def test_incremental_vacuum_yields_before_moving_pages_held_by_a_reader(self):
        import time
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp) / "state.sqlite3")
            reader = sqlite3.connect(store.path)
            try:
                store.db.execute("CREATE TABLE unused_cache(body BLOB)")
                with store.transaction():
                    store.db.executemany("INSERT INTO unused_cache VALUES(zeroblob(65536))", (() for _ in range(128)))
                store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                reader.execute("BEGIN")
                self.assertEqual(128, reader.execute("SELECT count(*) FROM unused_cache").fetchone()[0])
                store.db.execute("DROP TABLE unused_cache")
                before = store.db.execute("PRAGMA freelist_count").fetchone()[0]
                wal = store.path.with_name(store.path.name + "-wal")
                info = wal.stat()
                store._wal_signature = (info.st_size, info.st_mtime_ns)
                store._checkpoint_after = 0
                store._cursor_sweep_after = time.monotonic() + 60
                store.checkpoint_idle()
                self.assertEqual(before, store.db.execute("PRAGMA freelist_count").fetchone()[0])
                self.assertEqual(info.st_size, wal.stat().st_size)
                self.assertEqual(128, reader.execute("SELECT count(*) FROM unused_cache").fetchone()[0])
                reader.rollback()
                store._checkpoint_after = 0
                store.checkpoint_idle()
                self.assertLess(store.db.execute("PRAGMA freelist_count").fetchone()[0], before)
            finally:
                reader.close()
                store.close()

    def test_continuous_local_writes_allow_bounded_reclamation_after_a_reader_leaves(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
            store = resources.enter_context(closing(SQLiteStore(Path(tmp) / "state.sqlite3")))
            reader = resources.enter_context(closing(sqlite3.connect(store.path, timeout=0)))
            store.put_record("notes", "shared", {"id":"science", "domain":{"body":"kept"}})
            fingerprint = store.shared_digest()
            store.db.execute("CREATE TABLE expired_cache(body BLOB)")
            with store.transaction():
                store.db.executemany("INSERT INTO expired_cache VALUES(zeroblob(65536))", (() for _ in range(128)))
            store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            reader.execute("BEGIN")
            self.assertEqual(128, reader.execute("SELECT count(*) FROM expired_cache").fetchone()[0])
            store.db.execute("DROP TABLE expired_cache")
            store._cursor_sweep_after = float("inf")
            original_size = store.path.stat().st_size

            def free_pages():
                return store.db.execute("PRAGMA freelist_count").fetchone()[0]

            connect = sqlite3.connect
            checkpoints, vacuum = [], []

            def observed(*args, **kwargs):
                connection = connect(*args, **kwargs)

                def trace(sql):
                    if sql.startswith("PRAGMA wal_checkpoint("):
                        checkpoints.append(step)
                    if sql == "PRAGMA incremental_vacuum(1)":
                        vacuum.append(step)

                connection.set_trace_callback(trace)
                return connection

            original_pages = free_pages()
            with patch("cordate.state.store.sqlite3.connect", side_effect=observed):
                for step in range(1, 92):
                    store.put_local("heartbeat", "worker", {"seq":step})
                    with patch("cordate.state.store.time.monotonic", return_value=100 + step):
                        store.checkpoint_idle()
                    if step == 45:
                        self.assertEqual(original_pages, free_pages())
                        self.assertEqual(128, reader.execute("SELECT count(*) FROM expired_cache").fetchone()[0])
                        self.assertEqual([], vacuum)
                        reader.rollback()
                    elif step == 61:
                        self.assertLess(free_pages(), original_pages)
                        self.assertLessEqual(original_pages - free_pages(), 512)
            self.assertEqual({1, 31, 61, 91}, set(checkpoints))
            self.assertEqual({61, 91}, set(vacuum))
            self.assertTrue(all(vacuum.count(attempt) <= 512 for attempt in set(vacuum)))
            self.assertLess(store.path.stat().st_size, original_size)
            self.assertEqual({"seq":91}, store.get_local("heartbeat", "worker"))
            self.assertEqual(fingerprint, store.shared_digest())

    def test_active_reclamation_skips_empty_freelist_and_joined_store(self):
        for joined in (False, True):
            with self.subTest(joined=joined), tempfile.TemporaryDirectory() as tmp, closing(
                SQLiteStore(Path(tmp) / "state.sqlite3")
            ) as store:
                if joined:
                    store.put_shared("protocol_head", {"position":0, "hash":"", "state_digest":store.shared_digest()})
                    store.db.execute("CREATE TABLE expired_cache(body BLOB)")
                    store.db.execute("INSERT INTO expired_cache VALUES(zeroblob(1048576))")
                    store.db.execute("DROP TABLE expired_cache")
                store._cursor_sweep_after = float("inf")
                original = store.db.execute("PRAGMA freelist_count").fetchone()[0]
                self.assertEqual(joined, original > 0)
                connect = sqlite3.connect
                maintenance = []

                def observed(*args, **kwargs):
                    connection = connect(*args, **kwargs)
                    connection.set_trace_callback(maintenance.append)
                    return connection

                with patch("cordate.state.store.sqlite3.connect", side_effect=observed):
                    for step in range(1, 33):
                        store.put_local("heartbeat", "worker", {"seq":step})
                        with patch("cordate.state.store.time.monotonic", return_value=100 + step):
                            store.checkpoint_idle()
                self.assertFalse(any("wal_checkpoint" in sql or "incremental_vacuum" in sql for sql in maintenance))
                self.assertEqual(original, store.db.execute("PRAGMA freelist_count").fetchone()[0])

    def test_active_reclamation_yields_at_the_next_page_to_a_foreground_writer(self):
        with tempfile.TemporaryDirectory() as tmp, closing(SQLiteStore(Path(tmp) / "state.sqlite3")) as store:
            store.db.execute("CREATE TABLE expired_cache(body BLOB)")
            store.db.execute("INSERT INTO expired_cache VALUES(zeroblob(1048576))")
            store.db.execute("DROP TABLE expired_cache")
            store._cursor_sweep_after = float("inf")
            began, release_page, waiting, finish_writer = (Event() for _ in range(4))
            connect = sqlite3.connect
            vacuum = []

            def observed(*args, **kwargs):
                connection = connect(*args, **kwargs)

                def trace(sql):
                    if sql.startswith("PRAGMA incremental_vacuum("):
                        vacuum.append(sql)
                        if len(vacuum) == 1:
                            began.set()
                            release_page.wait(3)

                connection.set_trace_callback(trace)
                return connection

            def write():
                with store.lock:
                    waiting.set()
                    if not finish_writer.wait(3):
                        raise TimeoutError("fixture did not release its writer")
                    store.put_local("heartbeat", "pending", {"seq":1})

            with ThreadPoolExecutor(max_workers=2) as jobs, patch(
                "cordate.state.store.sqlite3.connect", side_effect=observed
            ), patch("cordate.state.store.time.monotonic", return_value=100):
                maintenance = jobs.submit(store.checkpoint_idle)
                try:
                    self.assertTrue(began.wait(2))
                    writer = jobs.submit(write)
                    self.assertTrue(waiting.wait(2))
                    release_page.set()
                    maintenance.result(timeout=2)
                    self.assertEqual(["PRAGMA incremental_vacuum(1)"], vacuum)
                    self.assertFalse(writer.done())
                finally:
                    release_page.set()
                    finish_writer.set()
                writer.result(timeout=2)
            self.assertEqual({"seq":1}, store.get_local("heartbeat", "pending"))

    def test_startup_compaction_enables_incremental_reclamation_for_an_existing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            with sqlite3.connect(path) as old:
                old.execute("CREATE TABLE unused_cache(body BLOB)")
                old.executemany("INSERT INTO unused_cache VALUES(zeroblob(65536))", (() for _ in range(320)))
                old.execute("DROP TABLE unused_cache")
            old.close()
            store = SQLiteStore(path)
            self.addCleanup(store.close)
            store.put_record("notes", "shared", {"id":"kept", "domain":{"body":"kept"}})
            expected = store.shared_digest()
            before = store.path.stat().st_size
            self.assertEqual(0, store.db.execute("PRAGMA auto_vacuum").fetchone()[0])
            store.recover_local_caches()
            self.assertEqual(2, store.db.execute("PRAGMA auto_vacuum").fetchone()[0])
            self.assertLess(store.path.stat().st_size, before // 2)
            self.assertEqual(expected, store.shared_digest())

    def test_scheduler_work_queries_do_not_walk_retired_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp)/"s.db")
            self.addCleanup(store.close)
            store.put_local("instances","resident",{"status":"idle","slot":0})
            store.put_local("executions","running",{"status":"running"})
            store.put_local("executions","late",{"advanced":True,"accounting_pending":True,"usage_known":True})
            store.put_local("executions","unreported",{"advanced":True,"accounting_pending":True,"usage_known":False})
            def read_work():
                steps = 0
                def step():
                    nonlocal steps
                    steps += 1
                    return 0
                store.db.set_progress_handler(step,1)
                try:
                    self.assertEqual(1,len(store.scheduling_instances()))
                    self.assertEqual(["running"],[k for k,_ in store.recovery_executions(startup=True)])
                    self.assertEqual(["late"],[k for k,_ in store.recovery_executions()])
                finally:
                    store.db.set_progress_handler(None,0)
                return steps
            empty = read_work()
            with store.transaction():
                for i in range(2000):
                    store.put_local("executions",str(i),{"status":"finished","advanced":True})
                    store.put_local("instances",str(i),{"status":"closed"})
            # Compare SQLite VM work on the same engine, without a wall-clock threshold.
            self.assertLess(read_work(),empty+100)

    def test_next_round_lookup_does_not_scan_delivered_messages_for_the_same_slot(self):
        with tempfile.TemporaryDirectory() as tmp, closing(SQLiteStore(Path(tmp) / "messages.sqlite")) as store:
            route = {"target_node_id": "node", "target_instance_id": "slot", "delivery_mode": "next_round"}
            message = {"record_state": "active", "domain": {**route, "content": "check the evidence"}}
            store.put_record("user_messages", "shared", {**message, "id": "next"})

            def read_work():
                with store.read_snapshot() as view:
                    steps = 0

                    def step():
                        nonlocal steps
                        steps += 1
                        return 0

                    view.db.set_progress_handler(step, 1)
                    self.assertEqual(["next"], [r["id"] for r in view.undelivered_messages("shared", "node", "slot")])
                    return steps

            baseline = read_work()
            with store.transaction():
                for i in range(6000):
                    key = f"delivered-{i:05d}"
                    store.put_record("user_messages", "shared", {**message, "id": key})
                    store.put_local("message_deliveries", key, {"instance_id": "slot"})
            self.assertLess(read_work(), baseline + 100)

    def test_round_message_index_upgrades_legacy_rows_and_tracks_receipts_through_restore(self):
        route = {"target_node_id": "node", "target_instance_id": "slot", "delivery_mode": "next_round"}

        def message(key, **changes):
            return {"id": key, "record_state": "active", "domain": {**route, "content": key, **changes}}

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
            path = Path(tmp) / "legacy.sqlite"
            with closing(sqlite3.connect(path)) as legacy, legacy:
                legacy.execute("""CREATE TABLE records(material TEXT NOT NULL,owner TEXT NOT NULL,id TEXT NOT NULL,
                    body TEXT NOT NULL,revision INTEGER NOT NULL,PRIMARY KEY(material,owner,id))""")
                legacy.execute("CREATE TABLE local(namespace TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(namespace,key))")
                for owner, record in (("shared", message("done")), ("shared", message("pending")),
                                      ("private", message("private")), ("shared", message("instant", delivery_mode="immediate")),
                                      ("shared", message("no-target", target_instance_id=None))):
                    legacy.execute("INSERT INTO records VALUES('user_messages',?,?,?,1)",
                                   (owner, record["id"], json.dumps(record)))
                legacy.execute("INSERT INTO local VALUES('message_deliveries','done','{}')")

            store = resources.enter_context(closing(SQLiteStore(path)))

            def pending(owner="shared", instance="slot"):
                return [record["id"] for record in store.undelivered_messages(owner, "node", instance)]

            self.assertEqual(["pending"], pending())
            self.assertEqual(["private"], pending("private"))
            with self.assertRaisesRegex(RuntimeError, "abort"):
                with store.transaction():
                    store.put_local("message_deliveries", "pending", {})
                    self.assertEqual([], pending())
                    raise RuntimeError("abort")
            self.assertEqual(["pending"], pending())

            store.put_record("user_messages", "shared", message("pending", target_instance_id="new-slot"))
            self.assertEqual([], pending())
            self.assertEqual(["pending"], pending(instance="new-slot"))
            store.delete_local("message_deliveries", "done")
            self.assertEqual(["done"], pending())
            store.put_local("message_deliveries", "done", {})

            with closing(SQLiteStore(Path(tmp) / "verified-checkpoint.sqlite")) as staged:
                staged.put_record("user_messages", "shared", message("restored"))
                staged.put_record("user_messages", "shared", message("done"))
                store.install_staged_store(staged.path)
            self.assertEqual(["restored"], pending())
            self.assertEqual([], pending(instance="new-slot"))
            self.assertEqual(["private"], pending("private"))
            self.assertIsNotNone(store.get_record("user_messages", "done"))

    def test_fresh_blank_project_owns_only_the_topic_catalog_and_active_definition(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"project"
            initialize_project(root,template="blank",model="test-model",executor="codex")
            files={p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
            self.assertEqual(files,{"project.yaml",".cordate/spaces.json",
                "agent-profiles/blank/agents.yaml","agent-profiles/blank/characters/researcher.yaml",
                "agent-profiles/blank/states/notes.yaml","agent-profiles/blank/prompts/researcher.md"})
            self.assertFalse((root/"research-state").exists())

    def test_idle_checkpoint_defers_to_reader_then_releases_the_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=SQLiteStore(Path(tmp)/"state.sqlite3")
            reader=sqlite3.connect(store.path)
            try:
                store.put_local("example","first",{"value":1})
                reader.execute("BEGIN")
                self.assertEqual(1,reader.execute("SELECT count(*) FROM local").fetchone()[0])
                store.put_local("example","second",{"value":2})
                wal=store.path.with_name("state.sqlite3-wal")
                with patch("cordate.state.store.time.monotonic",side_effect=[10,16,22]):
                    store.checkpoint_idle()
                    store.checkpoint_idle()
                    self.assertGreater(wal.stat().st_size,0)
                    self.assertEqual(1,reader.execute("SELECT count(*) FROM local").fetchone()[0])
                    reader.rollback()
                    store.checkpoint_idle()
                self.assertEqual(0,wal.stat().st_size)
                self.assertEqual(2,reader.execute("SELECT count(*) FROM local").fetchone()[0])
            finally:
                reader.close()
                store.close()

    def test_disk_inspector_counts_dotfiles_and_does_not_follow_external_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent=Path(tmp);root=parent/"topic";root.mkdir()
            private=root/".private";private.mkdir()
            (private/"small").write_bytes(b"1234")
            outside=parent/"outside";outside.mkdir();(outside/"large").write_bytes(b"x"*40000)
            try: (root/"shortcut").symlink_to(outside,target_is_directory=True)
            except OSError:self.skipTest("directory symlinks unavailable")
            d=inspect_folder(root)
            self.assertEqual(2,d["files"])
            self.assertEqual(4+(root/"shortcut").lstat().st_size,d["bytes"])
            self.assertEqual({".private","shortcut"},{i["name"] for i in d["entries"]})
            self.assertEqual(4,inspect_folder(root,".private")["entries"][0]["bytes"])
            for path in ("..","/outside","shortcut"):
                with self.assertRaises(ResearchError):inspect_folder(root,path)
