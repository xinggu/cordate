"""Concurrent signed decisions, attachment recovery, and checkpoint publication."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import threading
import unittest
from unittest.mock import patch

import test_network as fixtures
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.network.node import CHUNK
from cordate.state import SQLiteStore
from cordate.util import digest


class CheckpointRaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = fixtures.NetworkTests()
        await self.f.asyncSetUp()
        self.addAsyncCleanup(self.f.asyncTearDown)

    async def test_confirmed_push_cancels_a_stalled_page_manifest_or_body(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        for stage in ("decision_batch","checkpoint_manifest","checkpoint_chunk"):
            with self.subTest(stage=stage):
                a._unavailable.add("b")
                first = await self.f.write(a,"missed",stage+"-1")
                pos = a._head_summary()["position"]
                decision = a.store.get_local("protocol_decisions",str(pos))
                if stage != "decision_batch":
                    a.store.delete_local("protocol_decisions",str(pos))
                a._unavailable.discard("b")
                entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
                rpc, calls = b.rpc, []
                async def delayed(peer,method,payload):
                    calls.append(method)
                    reply = await rpc(peer,method,payload)
                    if method == stage:
                        entered.set()
                        try:
                            await release.wait()
                        except asyncio.CancelledError:
                            cancelled.set()
                            raise
                    return reply
                with patch.object(b,"rpc",delayed), patch.object(SQLiteStore,"import_checkpoint",
                        side_effect=AssertionError("Obsolete checkpoint was imported")):
                    probe = asyncio.create_task(b.probe())
                    try:
                        await asyncio.wait_for(entered.wait(),3)
                        # A signed notice beyond a gap cannot substitute for the missing decision.
                        a._unavailable.add("b")
                        second = await self.f.write(a,"later",stage+"-2")
                        a._unavailable.discard("b")
                        next_decision = a.store.get_local("protocol_decisions",str(pos+1))
                        with self.assertRaises(ResearchError) as gap:
                            await a.rpc("b","decision",{"decision":next_decision})
                        self.assertEqual("synchronization_required",gap.exception.code)
                        self.assertFalse(cancelled.is_set())
                        await a.rpc("b","decision",{"decision":decision})
                        await a.rpc("b","decision",{"decision":next_decision})
                        self.assertTrue(await asyncio.wait_for(probe,3))
                    finally:
                        release.set()
                        await asyncio.gather(probe,return_exceptions=True)
                self.assertTrue(cancelled.is_set())
                self.assertIsNone(b._checkpoint_wait)
                self.assertFalse(b._install_lock.locked())
                self.assertEqual(int(stage=="checkpoint_chunk"),calls.count("checkpoint_chunk"))
                self.assertEqual(a._head_summary(),b._head_summary())
                self.assertEqual(first,b.store.operation_receipt(stage+"-1"))
                self.assertEqual(second,b.store.operation_receipt(stage+"-2"))

    async def test_newer_checkpoint_without_intermediate_journal_gets_a_second_signed_probe(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        a._unavailable.add("b")
        receipt = await self.f.write(a,"missed","first")
        pos = a._head_summary()["position"]
        a.store.delete_local("protocol_decisions",str(pos))
        rpc, probes = b.rpc, []
        async def newer(peer,method,payload):
            if method == "checkpoint_manifest":
                a._unavailable.add("b")
                await self.f.write(a,"concurrent","second")
            if method == "status" and payload.get("probe"):
                probes.append(payload["challenge"])
            return await rpc(peer,method,payload)
        with patch.object(b,"rpc",newer):
            self.assertTrue(await b.probe())
        self.assertEqual(2,len(set(probes)))
        self.assertEqual(a._head_summary(),b._head_summary())
        self.assertIsNone(b.store.get_local("protocol_decisions",str(pos)))
        self.assertEqual(receipt,b.store.operation_receipt("first"))

    async def test_external_cancellation_drains_stalled_recovery_before_another_sync(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        a._unavailable.add("b")
        receipt = await self.f.write(a,"missing result","resume")
        entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        rpc = b.rpc
        async def hold(peer,method,payload):
            if method == "decision_batch" and not entered.is_set():
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaning.set()
                    await release.wait()
            return await rpc(peer,method,payload)
        with patch.object(b,"rpc",hold):
            first = asyncio.create_task(b.synchronize())
            await asyncio.wait_for(entered.wait(),3)
            first.cancel()
            await asyncio.wait_for(cleaning.wait(),3)
            second = asyncio.create_task(b.synchronize())
            try:
                first.cancel()
                await asyncio.sleep(.01)
                self.assertFalse(first.done())
                self.assertFalse(second.done())
            finally:
                release.set()
                cancelled,done = await asyncio.gather(first,second,return_exceptions=True)
        self.assertIsInstance(cancelled,asyncio.CancelledError)
        self.assertIsNone(done)
        self.assertIsNone(b._checkpoint_wait)
        self.assertEqual(receipt,b.store.operation_receipt("resume"))

    async def test_bad_or_short_signed_checkpoint_cannot_satisfy_the_requested_position(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        old = await a._checkpoint_manifest(exact=True)
        a._unavailable.add("b")
        await self.f.write(a,"missed","missing")
        pos = a._head_summary()["position"]
        a.store.delete_local("protocol_decisions",str(pos))
        new = (await a._checkpoint_manifest(exact=True))["body"]
        conflicting = a.key.envelope({**new,"head":{**new["head"],"state_digest":"f"*64}})
        rpc = b.rpc
        for signed,code in ((old,"invalid_checkpoint"),(conflicting,"state_divergence")):
            async def respond(peer,method,payload):
                if method == "checkpoint_manifest":
                    return signed
                return await rpc(peer,method,payload)
            with patch.object(b,"rpc",respond), patch.object(b,"_fetch_verified",
                    side_effect=AssertionError("Bad boundary started a transfer")), self.assertRaises(ResearchError) as rejected:
                await b.synchronize()
            self.assertEqual(code,rejected.exception.code)
            self.assertIsNone(b.store.operation_receipt("missing"))

    async def test_ancestor_repairs_damaged_receipts_without_overwriting_later_state(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        good = await self.f.write(a,"earlier","1")
        b.store.save_receipt("1",{**good,"operation_id":1})
        b.store.put_local("immediate_messages","1",{"execution_id":"local","owner":"local","status":"awaiting_commit"})
        b._needs_receipt_repair = b.store.has_misbound_receipts()
        rpc = b.rpc
        async def newer(peer,method,payload):
            reply = await rpc(peer,method,payload)
            if method == "checkpoint_manifest":
                await self.f.write(a,"later","2")
            return reply
        with patch.object(b,"rpc",newer), patch.object(b.store,"install_staged_store",
                side_effect=AssertionError("Ancestor replaced shared state")):
            await b.synchronize()
        self.assertFalse(b._needs_receipt_repair)
        self.assertEqual("ready",b.store.get_local("immediate_messages","1")["status"])
        self.assertEqual(good,b.store.operation_receipt("1"))
        self.assertEqual(a.store.operation("2"),b.store.operation("2"))
        self.assertEqual(a._head_summary(),b._head_summary())

    async def test_stale_signed_status_does_not_bypass_an_outstanding_receipt_repair(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        good = await self.f.write(a,"earlier","1")
        older_status = await b.rpc("a","status",{"summary_only":True})
        await self.f.write(a,"later","2")
        b.store.save_receipt("1",{**good,"operation_id":1})
        b._needs_receipt_repair = b.store.has_misbound_receipts()
        with patch.object(b,"rpc",wraps=b.rpc) as rpc:
            await b.synchronize(status=older_status)
        requests = [call.args[2] for call in rpc.await_args_list if call.args[1]=="checkpoint_manifest"]
        self.assertEqual([{"min_position":a._head_summary()["position"]}],requests)
        self.assertFalse(b._needs_receipt_repair)
        self.assertEqual(good,b.store.operation_receipt("1"))

    async def test_missing_ancestor_evidence_fetches_a_new_repair_checkpoint(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        good = await self.f.write(a,"damaged receipt","1")
        b.store.save_receipt("1",{**good,"operation_id":1})
        b._needs_receipt_repair = b.store.has_misbound_receipts()
        a._unavailable.add("b")
        await self.f.write(a,"missed","2")
        target = a._head_summary()["position"]
        decision = a.store.get_local("protocol_decisions",str(target))
        a._unavailable.discard("b")
        rpc, positions = b.rpc, []
        async def advance(peer,method,payload):
            reply = await rpc(peer,method,payload)
            if method == "checkpoint_manifest":
                positions.append(reply["body"]["head"]["position"])
                if len(positions)==1:
                    await a.rpc("b","decision",{"decision":decision})
                    await self.f.write(a,"newer","3")
                    b.store.delete_local("protocol_decisions",str(target))
            return reply
        with patch.object(b,"rpc",advance):
            self.assertTrue(await b.probe())
        self.assertEqual([target,target+1],positions)
        self.assertEqual(good,b.store.operation_receipt("1"))
        self.assertEqual(a._head_summary(),b._head_summary())

    async def test_a_concurrent_database_commit_between_preparation_and_install_survives(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        older = await a._checkpoint_manifest(exact=True)
        a._unavailable.add("b")
        latest = await self.f.write(a,"new result","latest")
        root = Path(self.f.tmp.name)
        checkpoint = root/"newer.ndjson"
        a.store.export_checkpoint(checkpoint,network_boundary=True)
        stage = SQLiteStore(root/"newer.sqlite")
        other = SQLiteStore(b.store.path)
        self.addCleanup(stage.close)
        self.addCleanup(other.close)
        stage.import_checkpoint(checkpoint)
        install = b.store.install_staged_store
        b.store.db.execute("PRAGMA wal_autocheckpoint=2")
        def intervening(*args,**kwargs):
            other.install_staged_store(stage.path)
            return install(*args,**kwargs)
        with patch.object(b.store,"install_staged_store",intervening), patch.object(b.store,"backfill_wal",
                side_effect=AssertionError("An obsolete install scheduled its WAL backfill")):
            await b._install_manifest("a",older)
        self.assertEqual(2,b.store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
        self.assertEqual(a._head_summary(),b._head_summary())
        self.assertEqual(latest,b.store.operation_receipt("latest"))
        with patch.object(b,"_fetch_verified",side_effect=AssertionError("Downloaded a known obsolete file")), self.assertRaises(ResearchError) as stale:
            await b._install_manifest("a",older)
        self.assertEqual("checkpoint_rollback",stale.exception.code)

    async def test_wal_backfill_allows_writes_and_drains_on_cancel_with_a_pinned_reader(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        a._unavailable.add("b")
        first = await self.f.write(a,"received through a checkpoint","checkpoint-record")
        manifest = await a._checkpoint_manifest(exact=True)
        a._unavailable.discard("b")
        b.store.db.execute("PRAGMA wal_autocheckpoint=1")
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        progress = []
        def paused_backfill():
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise AssertionError("Test did not release the WAL worker")
            with closing(sqlite3.connect(b.store.path, timeout=0)) as db:
                progress.append(tuple(db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()))

        with closing(sqlite3.connect(b.store.path)) as reader:
            reader.execute("BEGIN")
            old_count = reader.execute("SELECT count(*) FROM records").fetchone()[0]
            with patch.object(b.store,"backfill_wal",paused_backfill,create=True):
                installing = asyncio.create_task(b._install_manifest("a",manifest))
                shutdown = None
                try:
                    await asyncio.wait_for(entered.wait(),2)
                    self.assertEqual(first,b.store.operation_receipt("checkpoint-record"))
                    self.assertEqual(2,b.store.db.execute("PRAGMA synchronous").fetchone()[0])
                    self.assertEqual(0,b.store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
                    newer = None
                    for index in range(12):
                        newer = await asyncio.wait_for(self.f.write(a,"live write",f"live-{index}"),2)
                    status = await asyncio.wait_for(a.rpc("b","status",{"summary_only":True}),1)
                    self.assertEqual(a._head_summary(),status["head"])
                    self.assertEqual(newer,b.store.operation_receipt("live-11"))
                    self.assertEqual(old_count,reader.execute("SELECT count(*) FROM records").fetchone()[0])
                    installing.cancel()
                    shutdown = asyncio.create_task(b.close())
                    await asyncio.sleep(.01)
                    self.assertFalse(installing.done())
                    self.assertFalse(shutdown.done())
                finally:
                    release.set()
                    result, = await asyncio.gather(installing,return_exceptions=True)
                    if shutdown is not None:
                        await shutdown
        self.assertIsInstance(result,asyncio.CancelledError)
        self.assertIsNone(b._checkpoint_backfill)
        self.assertEqual(1,b.store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
        _, log, copied = progress[0]
        self.assertGreater(log,copied)
        self.assertEqual(a._head_summary(),b._head_summary())

    async def _journal_backfill_fixture(self):
        a = await self.f.add("a")
        for index in range(11):
            self.assertEqual("committed", (await self.f.write(a, f"historical {index}"))["status"])
        b = await self.f.add("b", a)
        for node in (a, b):
            node.config.raw["triggers"] = {"history": {"material": "discussion", "roles": {"researcher": 1}}}
        self.enterContext(patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 3))
        first = b._head_summary()["position"] + 1
        with patch.object(a, "replicate"):
            await a.state.ensure_trigger_events()
        self.assertEqual(first + 3, a._head_summary()["position"])
        return a, b, first

    async def test_journal_backfill_preserves_durable_receipts_and_drains_on_cancel(self):
        a, b, first = await self._journal_backfill_fixture()
        b.store.db.execute("PRAGMA wal_autocheckpoint=3")
        pushed = a.store.get_local("protocol_decisions", str(first))
        with patch.object(b.store, "backfill_wal", side_effect=AssertionError("Live push deferred its checkpoint")):
            live_receipt = await a.rpc("b", "decision", {"decision": pushed})
        self.assertEqual("committed", live_receipt["status"])
        replayed = a.store.get_local("protocol_decisions", str(first + 1))
        operation = replayed["candidate"]["body"]["operation_id"]
        receipt = a.store.operation_receipt(operation)

        class FailingCommit:
            def __init__(self, db):
                self.db = db

            def __getattr__(self, name):
                return getattr(self.db, name)

            def execute(self, sql, *args):
                if sql == "COMMIT" and self.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0:
                    raise sqlite3.OperationalError("before replay commit")
                return self.db.execute(sql, *args)

        with patch.object(b.store, "db", FailingCommit(b.store.db)):
            with self.assertRaisesRegex(sqlite3.OperationalError, "before replay commit"):
                await b.synchronize()
        self.assertEqual(first, b._head_summary()["position"])
        self.assertIsNone(b.store.operation_receipt(operation))
        self.assertEqual(3, b.store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0])

        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        backfill = b.store.backfill_wal

        def paused_copy():
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise AssertionError("Test did not release the journal WAL worker")
            return backfill()

        with closing(sqlite3.connect(b.store.path)) as pinned:
            pinned.execute("BEGIN")
            self.assertIsNone(pinned.execute("SELECT receipt FROM operations WHERE id=?", (operation,)).fetchone())
            with patch.object(b.store, "backfill_wal", side_effect=paused_copy) as copies:
                synchronizing = asyncio.create_task(b.synchronize())
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    self.assertEqual(2, b.store.db.execute("PRAGMA synchronous").fetchone()[0])
                    self.assertEqual(3, b.store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
                    self.assertIsNone(pinned.execute("SELECT receipt FROM operations WHERE id=?", (operation,)).fetchone())
                    with closing(sqlite3.connect(b.store.path)) as observer:
                        evidence = observer.execute("SELECT receipt FROM operations WHERE id=?", (operation,)).fetchone()[0]
                    self.assertEqual(receipt, json.loads(evidence))
                    status = await asyncio.wait_for(a.rpc("b", "status", {"summary_only": True}), 2)
                    self.assertEqual(first + 1, status["head"]["position"])
                    b.store.put_local("fixture", "independent", True)
                    ordinary = await asyncio.wait_for(
                        self.f.write(a, "shared write while replica backfills", "during-journal-backfill"), 2)
                    self.assertEqual("committed", ordinary["status"])
                    synchronizing.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(synchronizing.done())
                finally:
                    release.set()
                    result = await asyncio.gather(synchronizing, return_exceptions=True)
                self.assertIsInstance(result[0], asyncio.CancelledError)
                self.assertEqual(1, copies.call_count)
                self.assertIsNone(b._journal_backfill)
        self.assertEqual(receipt, b.store.operation_receipt(operation))
        self.assertEqual(first + 1, b._head_summary()["position"])
        self.assertTrue(b.store.get_local("fixture", "independent"))
        with patch.object(b.store, "backfill_wal", wraps=backfill) as copies:
            await b.synchronize()
        self.assertEqual(1, copies.call_count)  # One full page, one short page and the ordinary write.
        self.assertEqual(ordinary, b.store.operation_receipt("during-journal-backfill"))
        self.assertEqual(a._head_summary(), b._head_summary())
        self.assertEqual(a.store.shared_digest(), b.store.shared_digest())

    async def test_journal_backfill_respects_disabled_autocheckpoint_and_drains_on_close(self):
        a, b, first = await self._journal_backfill_fixture()
        b.store.db.execute("PRAGMA wal_autocheckpoint=0")
        decision = a.store.get_local("protocol_decisions", str(first))
        rpc = b.rpc

        async def one_decision(member, method, payload):
            if method == "decision_batch" and payload["start"] == first:
                return {"decisions": [decision]}
            if method == "decision_batch":
                raise ResearchError("test_pause", "stop after disabled threshold")
            return await rpc(member, method, payload)

        with (patch.object(b, "rpc", side_effect=one_decision),
              patch.object(b.store, "backfill_wal", side_effect=AssertionError("Disabled WAL backfill ran"))):
            with self.assertRaisesRegex(ResearchError, "disabled threshold"):
                await b.synchronize()
        self.assertEqual(first, b._head_summary()["position"])
        self.assertEqual(0, b.store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
        b.store.db.execute("PRAGMA wal_autocheckpoint=3")
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        backfill = b.store.backfill_wal
        transport_closed = asyncio.Event()
        close_transport = b.transport.close

        def paused_copy():
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise AssertionError("Test did not release the journal WAL worker")
            return backfill()

        async def note_closed_transport():
            await close_transport()
            transport_closed.set()

        with (patch.object(b.store, "backfill_wal", side_effect=paused_copy),
              patch.object(b.transport, "close", side_effect=note_closed_transport)):
            replay = asyncio.create_task(b.synchronize())
            shutdown = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                shutdown = asyncio.create_task(b.close())
                await asyncio.wait_for(transport_closed.wait(), 2)
                self.assertFalse(shutdown.done())
                self.assertIsNotNone(b._lock_fd)
                replay.cancel()
            finally:
                release.set()
                await asyncio.gather(replay, return_exceptions=True)
                if shutdown is not None:
                    await shutdown
        self.assertIsNone(b._journal_backfill)
        self.assertIsNone(b._lock_fd)
        self.assertEqual(3, b.store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0])

    def test_identical_checkpoint_does_not_rebuild_indexes_for_unchanged_rows(self):
        root = Path(self.f.tmp.name)
        target, stage = SQLiteStore(root/"target.sqlite"), SQLiteStore(root/"stage.sqlite")
        self.addCleanup(target.close)
        self.addCleanup(stage.close)
        count = 2048
        with stage.transaction():
            for index in range(count):
                op = f"sample-{index}"
                stage.put_record("samples","shared",{"id":op,"domain":{"text":"sample"}})
                stage.register_operation(op,{"kind":"append","owner":"shared","text":op})
                stage.save_receipt(op,{"status":"committed","operation_id":op})
        target.install_staged_store(stage.path)
        callbacks = 0
        def measure():
            nonlocal callbacks
            callbacks += 1
            return 0
        target.db.set_progress_handler(measure,100)
        try:
            target.install_staged_store(stage.path)
        finally:
            target.db.set_progress_handler(None,0)
        self.assertGreater(callbacks,0)
        self.assertLess(callbacks*100,count*90)
        self.assertEqual(stage.shared_digest(),target.shared_digest())
        self.assertEqual(stage.operation_receipt("sample-1024"),target.operation_receipt("sample-1024"))

    def test_pristine_checkpoint_copies_tables_and_restores_triggers_before_commit(self):
        root = Path(self.f.tmp.name)
        target = SQLiteStore(root/"pristine.sqlite")
        stage = SQLiteStore(root/"stage.sqlite")
        self.addCleanup(target.close)
        self.addCleanup(stage.close)
        with stage.transaction():
            for index in range(100):
                key = f"sample-{index}"
                stage.put_record("samples","shared",{"id":key,"domain":{"text":"sample"}})
                stage.register_operation(key,{"kind":"append","owner":"shared","text":key})
                stage.save_receipt(key,{"status":"committed","operation_id":key})

        def definitions():
            return [tuple(row) for row in target.db.execute("""SELECT name,sql FROM sqlite_master
                WHERE type='trigger' ORDER BY name""")]

        original = definitions()
        statements = []
        target.put_local("fixture","local",{"kept":True})
        target.db.set_trace_callback(statements.append)
        try:
            def reject_install():
                self.assertEqual(original,definitions())
                self.assertEqual(stage.shared_digest(),target.shared_digest())
                raise ValueError("rollback after verified copy")

            with self.assertRaisesRegex(ValueError,"rollback after verified copy"):
                target.install_staged_store(stage.path,persist_evidence=reject_install)
            self.assertEqual([],target.list_records("samples"))
            self.assertIsNone(target.operation_receipt("sample-10"))
            self.assertEqual(original,definitions())
            target.install_staged_store(stage.path)
        finally:
            target.db.set_trace_callback(None)
        for table in ("records","operations"):
            self.assertTrue(any(f"INSERT INTO main.{table} SELECT * FROM checkpoint_db.{table}" in sql for sql in statements))
        self.assertEqual(original,definitions())
        self.assertEqual({"kept":True},target.get_local("fixture","local"))
        self.assertEqual(stage.list_records("samples"),target.list_records("samples"))
        self.assertEqual(stage.operation_receipt("sample-10"),target.operation_receipt("sample-10"))

    def test_checkpoint_merges_trigger_queue_differences_and_hydrates_legacy_rows(self):
        root = Path(self.f.tmp.name)
        target = SQLiteStore(root / "trigger-replica.sqlite")
        stage = SQLiteStore(root / "trigger-stage.sqlite")
        self.addCleanup(target.close)
        self.addCleanup(stage.close)
        prefix = "control/trigger_events/"

        def record(source, day, state="active"):
            stage.put_record("samples", "shared", {"id": source, "record_state": state,
                                                    "created_at": f"2026-11-{day:02}T00:00:00Z"})

        def event(name, source):
            stage.put_shared(prefix + name, {"source": {"material": "samples", "id": source},
                                            "source_state": "active", "roles": {"researcher": 1}})

        def queue(db):
            return [tuple(row) for row in db.execute("SELECT * FROM open_trigger_roles ORDER BY event_key,role")]

        for name in ("stable", "moved", "retired", "disabled"):
            record(name, 2)
            event(name, name)
        event("missing", "still-missing")
        event("different-missing", "before")
        event("revealed", "future")
        target.install_staged_store(stage.path)
        target.put_local("fixture", "retained", {"local": True})
        original, digest_before = queue(target.db), target.shared_digest()
        target.db.execute("CREATE TEMP TABLE queue_writes(event_key)")
        for action in ("INSERT", "UPDATE", "DELETE"):
            row = "OLD" if action == "DELETE" else "NEW"
            target.db.execute(f"""CREATE TEMP TRIGGER observe_queue_{action} AFTER {action} ON main.open_trigger_roles
                BEGIN INSERT INTO queue_writes VALUES({row}.event_key); END""")

        def touched():
            return {row[0] for row in target.db.execute("SELECT event_key FROM queue_writes")}

        target.install_staged_store(stage.path)
        self.assertEqual(set(), touched())
        record("moved", 1)
        record("disabled", 2, state="void")
        record("future", 3)
        stage.delete_shared(prefix + "retired")
        event("different-missing", "after")
        event("added", "stable")
        expected = queue(stage.db)

        def interrupted():
            self.assertEqual(expected, queue(target.db))
            raise ValueError("rollback after staged queue merge")

        with closing(sqlite3.connect(target.path)) as old_reader:
            old_reader.execute("BEGIN")
            self.assertEqual(original, queue(old_reader))
            with self.assertRaisesRegex(ValueError, "rollback after staged queue merge"):
                target.install_staged_store(stage.path, persist_evidence=interrupted)
            self.assertEqual(original, queue(target.db))
            self.assertEqual(digest_before, target.shared_digest())
            self.assertEqual(set(), touched())
            target.install_staged_store(stage.path)
            self.assertEqual(original, queue(old_reader))
        self.assertEqual(expected, queue(target.db))
        self.assertEqual(stage.shared_digest(), target.shared_digest())
        self.assertEqual({prefix + name for name in ("added", "different-missing", "disabled", "moved", "retired", "revealed")}, touched())
        self.assertEqual({"local": True}, target.get_local("fixture", "retained"))
        live = target.db.execute("""SELECT event_key FROM open_trigger_roles INDEXED BY open_trigger_queue
            WHERE role='researcher' AND source_time IS NOT NULL ORDER BY source_time,event_key""")
        self.assertEqual([prefix + name for name in ("moved", "added", "stable", "revealed")], [row[0] for row in live])

        # Model an older staging table that stores only event and role keys.
        with stage.transaction():
            for action in ("insert", "delete", "move", "update"):
                stage.db.execute(f"DROP TRIGGER trigger_source_{action}")
            stage.db.execute("CREATE TABLE legacy_queue(event_key TEXT, role TEXT, PRIMARY KEY(event_key,role))")
            stage.db.execute("INSERT INTO legacy_queue SELECT event_key,role FROM open_trigger_roles")
            stage.db.execute("DROP TABLE open_trigger_roles")
            stage.db.execute("ALTER TABLE legacy_queue RENAME TO open_trigger_roles")
        target.db.execute("UPDATE open_trigger_roles SET source_time='stale'")
        target.install_staged_store(stage.path)
        self.assertEqual(expected, queue(target.db))

    def test_checkpoint_preserves_receipt_and_record_insert_side_effects(self):
        root = Path(self.f.tmp.name)
        stage = SQLiteStore(root/"stage.sqlite")
        self.addCleanup(stage.close)
        stage.put_record("samples","shared",{"id":"shared-sample","domain":{"text":"sample"}})
        stage.register_operation("direct",{"kind":"append","owner":"shared"})
        stage.save_receipt("direct",{"status":"committed","operation_id":"direct"})

        for kind in ("durable","temporary"):
            with self.subTest(kind=kind), closing(SQLiteStore(root/f"{kind}.sqlite")) as target:
                target.put_local("immediate_messages","direct",{"status":"awaiting_commit"})
                scope = "TEMP" if kind == "temporary" else ""
                target.db.execute(f"""CREATE {scope} TRIGGER remember_insert AFTER INSERT ON main.records
                    BEGIN INSERT INTO local VALUES('insert_probe',NEW.id,'true'); END""")
                target.install_staged_store(stage.path)
                self.assertEqual("ready",target.get_local("immediate_messages","direct")["status"])
                self.assertEqual({"shared-sample":True},target.list_local("insert_probe"))

        stage.put_record("samples","private",{"id":"private-sample","domain":{"text":"isolated"}})
        stage.put_record("user_messages","shared",{"id":"note","record_state":"active","domain":{
            "delivery_mode":"next_round","target_node_id":"b","target_instance_id":"worker"}})
        with closing(SQLiteStore(root/"message.sqlite")) as target:
            target.install_staged_store(stage.path)
            self.assertEqual(["note"],[row["id"] for row in target.undelivered_messages("shared","b","worker")])
            self.assertIsNone(target.get_record("samples","private-sample","private"))

    async def test_cancelled_member_import_and_fingerprint_both_roll_back_staging(self):
        a = await self.f.add("a")
        await self.f.add("b",a)
        await self.f.write(a,"record in snapshot","fixture")
        root = Path(self.f.tmp.name)
        checkpoint = root/"staging.ndjson"
        a.store.export_checkpoint(checkpoint,network_boundary=True)
        lines = checkpoint.read_text().splitlines()
        member = next(i for i,line in enumerate(lines,1) if json.loads(line).get("table")=="member")
        for cancel_at in (member+1,len(lines)+3):
            stage = SQLiteStore(root/f"cancel-{cancel_at}.sqlite")
            self.addCleanup(stage.close)
            initial = stage.shared_digest()
            class StopAt:
                calls = 0
                def is_set(self):
                    self.calls += 1
                    return self.calls >= cancel_at
            with self.assertRaises(InterruptedError):
                stage.import_checkpoint(checkpoint,stopped=StopAt())
            self.assertFalse(stage.db.in_transaction)
            self.assertIsNone(stage.get_shared("protocol_head"))
            self.assertIsNone(stage.operation_receipt("fixture"))
            self.assertEqual(initial,stage.shared_digest())
            stage.import_checkpoint(checkpoint)
            self.assertEqual(a.store.shared_digest(),stage.shared_digest())

    async def test_live_proposal_revision_skips_its_old_file_and_finishes_other_needed_files(self):
        def configure(cfg):
            cfg.states["lemmas"] = {"id":"lemmas","kind":"graph","scope":"shared","graph_links":{},
                "domain_fields":{"claim":{"type":"string","required":True}},"initial_status":"verified",
                "status_values":["pending","returned","verified"],"proposal":{"pending":"pending","returned":["returned"]},
                "status_transitions":[{"from":["pending"],"to":"returned"},{"from":["pending"],"to":"verified"}]}
            cfg.characters["researcher"]["permissions"].setdefault("propose",{})["lemmas"] = {}
            cfg.characters["researcher"]["permissions"]["read"]["lemmas"] = {}
        a = await self.f.add("a",mutate=configure)
        b = await self.f.add("b",a,mutate=configure)
        actor = Principal("test-project","a","researcher","files")
        data = sorted((bytes([v])*(3*CHUNK+7) for v in (1,2)),key=digest)
        obsolete,keep = [a.state.import_content(d,"application/octet-stream",actor) for d in data]
        proposal = await a.state.call("propose",{"material":"lemmas","entry":{
            "domain":{"claim":"draft"},"content_ref":obsolete}},actor,"draft")
        rid, = proposal["result"]["record_ids"]
        await a.state.call("append",{"material":"discussion","entry":{
            "domain":{"contribution":"retained"},"content_ref":keep}},actor,"keep")
        for ref in (obsolete,keep):
            (b.store.content_dir/ref["sha256"]).unlink()
        a._unavailable.add("b")
        await self.f.write(a,"missed","missed")
        pos = a._head_summary()["position"]
        decision = a.store.get_local("protocol_decisions",str(pos))
        a.store.delete_local("protocol_decisions",str(pos))
        a._unavailable.discard("b")
        rpc, chunks = b.rpc, []
        async def revise(peer,method,payload):
            reply = await rpc(peer,method,payload)
            if method == "content_chunk":
                chunks.append((payload["sha256"],payload["offset"]))
                if (payload["sha256"],payload["offset"]) == (obsolete["sha256"],0):
                    await a.rpc("b","decision",{"decision":decision})
                    changed = await a.state.call("propose",{"material":"lemmas","id":rid,"expected_revision":1,
                        "entry":{"domain":{"claim":"revised"}}},actor,"revision")
                    self.assertEqual("committed",changed["status"])
            return reply
        with patch.object(b,"rpc",revise):
            self.assertTrue(await b.probe())
        self.assertEqual([0],[offset for sha,offset in chunks if sha==obsolete["sha256"]])
        self.assertEqual([0,CHUNK,2*CHUNK,3*CHUNK],[offset for sha,offset in chunks if sha==keep["sha256"]])
        self.assertFalse((b.store.content_dir/obsolete["sha256"]).exists())
        self.assertEqual(data[1],(b.store.content_dir/keep["sha256"]).read_bytes())
        self.assertEqual(a.store.operation("revision"),b.store.operation("revision"))
        self.assertEqual(a._head_summary(),b._head_summary())

    async def test_ancestor_receipt_repair_rolls_back_all_rows_if_evidence_is_missing(self):
        root = Path(self.f.tmp.name)
        local, stage = SQLiteStore(root/"local.sqlite"), SQLiteStore(root/"evidence.sqlite")
        self.addCleanup(local.close)
        self.addCleanup(stage.close)
        for key in ("one","two"):
            cmd = {"kind":"test","owner":"shared","value":key}
            local.register_operation(key,cmd)
            local.save_receipt(key,{"operation_id":"wrong","status":"committed"})
            local.put_local("network_outbox",key,{"type":"append"})
            if key == "one":
                stage.register_operation(key,cmd)
                stage.save_receipt(key,{"operation_id":key,"status":"committed"})
        with self.assertRaises(ResearchError) as absent:
            local.repair_receipts_from(stage)
        self.assertEqual("checkpoint_missing_operation",absent.exception.code)
        self.assertEqual({"one","two"},set(local.list_local("network_outbox")))
        self.assertEqual(2,local.db.execute("SELECT count(*) FROM operations WHERE json_extract(receipt,'$.operation_id')='wrong'").fetchone()[0])
        stage.register_operation("two",{"owner":"shared","different":True})
        stage.save_receipt("two",{"operation_id":"two","status":"committed"})
        with self.assertRaises(ResearchError) as conflict:
            local.repair_receipts_from(stage)
        self.assertEqual("invalid_checkpoint",conflict.exception.code)
        self.assertEqual({"one","two"},set(local.list_local("network_outbox")))
