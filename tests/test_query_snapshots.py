import asyncio
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import threading
import tracemalloc
import unittest
from unittest.mock import patch

from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.state import SQLiteStore, StateService
from cordate.util import digest
from test_state import make_config


class QuerySnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.temp.name) / "state.sqlite")
        self.state = StateService(make_config(Path(self.temp.name)), self.store)
        self.principal = Principal("test-project", "a", "researcher", "reader")

    async def asyncTearDown(self):
        await self.state.aclose()
        self.store.close()
        self.temp.cleanup()

    def seed(self, count, size=10):
        with self.store.transaction():
            for index in range(count):
                self.store.put_record("discussion", "shared", {"id":f"r{index:06}", "record_type":"entry", "record_state":"active",
                                                              "domain":{"contribution":str(index) + "x" * size}})

    async def query(self, **args):
        return await self.state.call("query", {"material":"discussion", "limit":1, **args}, self.principal)

    async def admit_reader(self):
        receipt = await self.state.submit_control_change({
            "kind": "admit", "node_id": "a", "role_id": "researcher", "owner": "local",
            "execution_id": "query-reader", "instance_id": "reader", "tokens_reservation": 10,
            "model_admission": {"model": "test-model", "source": "test-controller", "selection": "registered_host"},
        })
        self.assertEqual("committed", receipt["status"])
        self.principal = replace(self.principal, execution_id="query-reader")

    @contextmanager
    def paused_scan(self, after=1, required=1):
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        original = SQLiteStore.iter_records
        arrived = []
        def paused(store, *args, **kwargs):
            for index, record in enumerate(original(store, *args, **kwargs)):
                if index == after:
                    arrived.append(store)
                    if len(arrived) >= required:
                        loop.call_soon_threadsafe(entered.set)
                    if not release.wait(3):
                        raise AssertionError("Query blocks its event loop or writer")
                yield record
        try:
            with patch.object(SQLiteStore, "iter_records", paused):
                yield entered, release
        finally:
            release.set()

    def assert_no_pages(self):
        self.assertEqual({}, self.store.list_local("query_cursors"))
        self.assertEqual(0, self.store.db.execute("SELECT count(*) FROM query_rows").fetchone()[0])

    def sweep_queries(self):
        self.store._cursor_sweep_after = 0
        self.store.checkpoint_idle()

    async def test_direct_service_reads_live_pages_while_expiry_cleanup_is_pending(self):
        self.seed(4)
        loop = asyncio.get_running_loop()
        scanning, finished = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        sweep = self.store._sweep_query_cache

        def paused(db, started):
            loop.call_soon_threadsafe(scanning.set)
            if not release.wait(3):
                raise AssertionError("The foreground page waited for cleanup")
            result = sweep(db, started)
            loop.call_soon_threadsafe(finished.set)
            return result

        with (patch("cordate.state.store.QUERY_SWEEP_INTERVAL", .02),
              patch("cordate.state.cursor_clock.monotonic", return_value=100) as tick,
              patch.object(self.store, "_sweep_query_cache", side_effect=paused)):
            try:
                self.state._query_ttl = 10
                expired = (await self.query())["next_cursor"]
                await asyncio.wait_for(scanning.wait(), 2)
                self.state._query_ttl = 100
                live = (await self.query())["next_cursor"]
                tick.return_value = 111
                page = await asyncio.wait_for(self.query(cursor=live), 2)
                self.assertEqual("r000001", page["items"][0]["id"])
                self.assertIsNotNone(self.store.get_local("query_cursors", expired))
            finally:
                release.set()
            await asyncio.wait_for(finished.wait(), 2)
            self.assertIsNone(self.store.get_local("query_cursors", expired))
            self.assertIsNotNone(self.store.get_local("query_cursors", live))
            tick.return_value = 201
            async with asyncio.timeout(2):
                while self.store._query_cleanup_worker is not None:
                    await asyncio.sleep(.005)
            self.assert_no_pages()

    async def test_store_close_drains_owned_query_cleanup(self):
        self.seed(3)
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        sweep = self.store._sweep_query_cache

        def held(db, started):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(3):
                raise AssertionError("The cleanup worker did not drain")
            return sweep(db, started)

        with (patch("cordate.state.store.QUERY_SWEEP_INTERVAL", .02),
              patch.object(self.store, "_sweep_query_cache", side_effect=held)):
            closing = None
            try:
                await self.query()
                await asyncio.wait_for(entered.wait(), 2)
                worker = self.store._query_cleanup_worker
                closing = asyncio.create_task(asyncio.to_thread(self.store.close))
                stopping = await asyncio.to_thread(self.store._query_cleanup_stop.wait, 2)
                self.assertTrue(stopping)
                self.assertFalse(closing.done())
                self.assertEqual(1, self.store.db.execute("SELECT 1").fetchone()[0])
            finally:
                release.set()
                if closing:
                    await asyncio.wait_for(closing, 2)
        self.assertFalse(worker.is_alive())

    async def test_expired_cursor_from_another_handle_still_schedules_cleanup(self):
        self.seed(3)
        with patch("cordate.state.cursor_clock.monotonic", return_value=100) as tick:
            other = SQLiteStore(self.store.path)
            peer = StateService(self.state.config, other)
            peer._query_ttl = 10
            try:
                page = await peer.call("query", {"material":"discussion", "limit":1}, self.principal)
            finally:
                await peer.aclose()
                other.close()
            self.assertIsNone(self.store._query_cleanup_worker)
            tick.return_value = 111
            with patch("cordate.state.store.QUERY_SWEEP_INTERVAL", .02):
                with self.assertRaises(ResearchError) as denied:
                    await self.query(cursor=page["next_cursor"])
                self.assertEqual("cursor_expired", denied.exception.code)
                async with asyncio.timeout(2):
                    while self.store._query_cleanup_worker is not None:
                        await asyncio.sleep(.005)
            self.assert_no_pages()

    async def test_inline_legacy_continuation_needs_no_query_cache_schema_write(self):
        self.store.db.execute("DROP TABLE query_rows")
        self.store.db.execute("""CREATE TABLE query_rows(snapshot TEXT NOT NULL,ordinal INTEGER NOT NULL,
            body TEXT NOT NULL,PRIMARY KEY(snapshot,ordinal))""")
        self.store.db.execute("""INSERT INTO query_rows VALUES('legacy',1,
            '{"id":"legacy-record","record_state":"active","_revision":7}')""")
        self.store.put_local("query_cursors", "legacy-cursor", {
            "snapshot":"legacy", "signature":digest({"material":"discussion"}),
            "auth":digest({"principal":self.principal.to_dict(), "common_version":self.state.common_version}),
            "owner":"shared", "offset":1, "count":2, **self.store.cursor_clock.lease(30),
        })
        page = await self.query(cursor="legacy-cursor")
        self.assertEqual("legacy-record", page["items"][0]["id"])
        self.assertIsNone(self.store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='query_versions'").fetchone())

    async def test_scan_allows_writes_and_pins_versions_changed_before_registration(self):
        self.seed(4)
        with self.paused_scan(required=2) as (entered, release):
            work = [asyncio.create_task(self.query()) for _ in range(2)]
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.store.put_record("discussion", "shared", {"id":"r000001", "record_state":"active", "domain":{"contribution":"updated"}})
                with self.store.transaction():
                    self.store.db.execute("DELETE FROM records WHERE id='r000002'")
                self.store.put_record("discussion", "shared", {"id":"r000002", "record_state":"active", "domain":{"contribution":"reinserted at revision one"}})
                self.store.put_record("discussion", "shared", {"id":"later", "record_state":"active", "domain":{"contribution":"new"}})
            finally:
                release.set()
            pages = await asyncio.gather(*work)
        for first in pages:
            second = await self.query(cursor=first["next_cursor"], limit=10)
            self.assertEqual(["1xxxxxxxxxx", "2xxxxxxxxxx", "3xxxxxxxxxx"], [r["domain"]["contribution"] for r in second["items"]])
            self.assertIsNone(second["next_cursor"])
        self.assertEqual(2, self.store.db.execute("SELECT count(*) FROM query_versions WHERE body IS NOT NULL").fetchone()[0])

    async def test_cancelled_scan_discards_partial_pages_and_releases_shared_versions(self):
        self.seed(150)
        with self.paused_scan(after=90) as (entered, release):
            work = asyncio.create_task(self.query())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertGreater(self.store.db.execute("SELECT count(*) FROM query_rows").fetchone()[0], 0)
                for _ in range(2):
                    work.cancel()
                    await asyncio.sleep(.01)
                    self.assertFalse(work.done())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await work
        self.assert_no_pages()
        self.assertEqual(0, self.store.db.execute("SELECT count(*) FROM query_versions").fetchone()[0])
        self.assertFalse(self.state._query_jobs)

    async def test_changed_authority_cannot_publish_a_query_cursor(self):
        self.seed(90)
        with self.paused_scan(after=80) as (entered, release):
            work = asyncio.create_task(self.query())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.store.put_shared("node_policy:a", {"roles":["researcher"], "materials":{}})
            finally:
                release.set()
            with self.assertRaises(ResearchError) as changed:
                await work
        self.assertEqual("permission_denied", changed.exception.code)
        self.assert_no_pages()

    async def test_query_reads_confirmed_execution_authority_once_per_snapshot(self):
        await self.admit_reader()
        self.seed(128)
        reads = 0
        control = StateService._control

        def observe(service, *args, **kwargs):
            nonlocal reads
            if service.store is not self.store:
                reads += 1
            return control(service, *args, **kwargs)

        with patch.object(StateService, "_control", observe):
            page = await self.query(limit=100, fields=["id"])
            self.assertLessEqual(reads, 4)
            reads = 0
            last = await self.query(cursor=page["next_cursor"], limit=100, fields=["id"])
            self.assertLessEqual(reads, 4)
        self.assertEqual([{"id":f"r{i:06}"} for i in range(128)], page["items"] + last["items"])
        self.assertIsNone(last["next_cursor"])

    async def test_revocation_during_scan_discards_pinned_rows_before_publication(self):
        await self.admit_reader()
        self.seed(128)
        with self.paused_scan(after=80) as (entered, release):
            work = asyncio.create_task(self.query(fields=["id"]))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                receipt = await self.state.submit_control_change({
                    "kind": "end_execution", "execution_id": self.principal.execution_id,
                    "pending_operations": [],
                })
                self.assertEqual("committed", receipt["status"])
            finally:
                release.set()
            with self.assertRaises(ResearchError) as denied:
                await work
        self.assertEqual("execution_not_active", denied.exception.code)
        self.assert_no_pages()

    async def test_state_close_waits_for_queries_and_removes_unpublished_pages(self):
        self.seed(90)
        with self.paused_scan(after=80) as (entered, release):
            work = asyncio.create_task(self.query())
            closing = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                closing = asyncio.create_task(self.state.aclose())
                await asyncio.sleep(.02)
                self.assertFalse(closing.done())
            finally:
                release.set()
                results = await asyncio.gather(*([work, closing] if closing else [work]), return_exceptions=True)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assert_no_pages()

    async def test_close_stops_a_reader_that_previously_handled_cancellation(self):
        self.seed(90)
        ready = asyncio.Event()
        async def reused_task():
            ready.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                return await self.query()
        with self.paused_scan(after=80) as (entered, release):
            work = asyncio.create_task(reused_task())
            closing = None
            try:
                await ready.wait()
                work.cancel()
                await asyncio.wait_for(entered.wait(), 2)
                self.assertGreater(work.cancelling(), 0)
                closing = asyncio.create_task(self.state.aclose())
                await asyncio.sleep(.01)
            finally:
                release.set()
                results = await asyncio.gather(*([work, closing] if closing else [work]), return_exceptions=True)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assert_no_pages()

    async def test_filters_distinguish_json_types_explicit_null_and_missing_paths(self):
        from dataclasses import replace
        n = 10**400
        self.state.config.states["discussion"]["domain_fields"]["sample"] = {"type":"object","description":"Observation"}
        for label,sample in (("flag",{"x":True}),("count",{"x":1}),("null",{"x":None}),("absent",{}),
                             ("large",{"x":n}),("larger",{"x":n+1}),("array",{"x":[{"answer":True}]}),
                             ("object",{"x":{"answer":[1]}}),("text",{"x":"proof"})):
            saved = await self.state.call("append",{"material":"discussion","entry":{
                "domain":{"contribution":label,"sample":sample}}},self.principal,"add-"+label)
            self.assertEqual("committed",saved["status"],saved)
        async def labels(condition):
            reply = await self.query(where={"domain.sample.x":condition},fields=["domain.contribution"],limit=20)
            return {row["domain"]["contribution"] for row in reply["items"]}
        self.assertEqual({"flag"},await labels(True))
        self.assertEqual({"count"},await labels({"eq":1.0}))
        self.assertEqual({"null"},await labels(None))
        self.assertEqual({"absent"},await labels({"exists":False}))
        self.assertNotIn("absent",await labels({"ne":None}))
        self.assertNotIn("absent",await labels({"exists":True}))
        self.assertEqual({"larger"},await labels({"gt":n}))
        self.assertEqual({"count"},await labels({"lt":n,"gte":1}))
        self.assertEqual({"flag","large"},await labels({"in":[n,True,n]}))
        self.assertEqual({"array"},await labels({"contains":{"answer":True}}))
        self.assertFalse(await labels({"contains":{"answer":1}}))
        self.assertEqual({"object"},await labels({"eq":{"answer":[1]}}))
        self.assertFalse(await labels({"eq":{"answer":[True]}}))
        self.assertEqual({"text"},await labels({"contains":"roo"}))
        self.assertEqual({"object"},await labels({"contains":"answer"}))
        principal = replace(self.principal,permission_layers=({"read":{"discussion":{"fields":["id"]}}},))
        with self.assertRaises(ResearchError) as hidden:
            await self.state.call("query",{"material":"discussion","where":{"domain.sample.x":{"exists":False}}},principal)
        self.assertEqual("permission_denied",hidden.exception.code)
        with self.assertRaises(ResearchError) as alias:
            await self.query(where={"domain.sample.x":True},filter={"domain.sample.x":1})
        self.assertEqual("invalid_arguments",alias.exception.code)

    async def test_invalid_predicates_are_rejected_before_scanning_even_an_empty_material(self):
        for bad in ({"unknown":1},{"exists":1},{"in":None},{}):
            with patch.object(SQLiteStore,"iter_records",side_effect=AssertionError("scan before validation")):
                with self.assertRaises(ResearchError) as invalid:
                    await self.query(where={"id":"never","domain.contribution":bad})
            self.assertEqual("invalid_query",invalid.exception.code)
        self.assert_no_pages()

    async def test_id_membership_uses_index_for_committed_and_pending_rows_and_preserves_page_order(self):
        self.seed(1200)
        self.state.config.states["discussion"]["offline_append"] = True
        with self.store.transaction():
            for index in range(1200):
                mid = f"d{index:06}"
                self.store.register_operation(mid,{"owner":"shared"})
                self.store.put_local("network_outbox",mid,{"type":"append","material":"discussion","record":{
                    "id":mid,"record_type":"entry","record_state":"active","domain":{"contribution":mid}}})
        steps = []
        ids = ["r000002","r000013","d000767","d000998"]
        self.store.db.set_progress_handler(lambda: steps.append(1) or 0,100)
        try:
            self.assertCountEqual(ids,[v["id"] for v in self.store.iter_records(
                "discussion",record_ids=set(ids),include_local=True)])
        finally:
            self.store.db.set_progress_handler(None,0)
        self.assertLess(len(steps),12)
        visited = []
        original = SQLiteStore.iter_records
        def observe(store,*args,**kwargs):
            for row in original(store,*args,**kwargs):
                visited.append(row[0]["id"] if kwargs.get("with_body") else row["id"])
                yield row
        args = {"where":{"id":{"in":[*ids,ids[0],None,7,*[f"absent-{i}" for i in range(1100)]]}},
                "sort":[{"field":"id","direction":"desc"}],"limit":2}
        with patch.object(SQLiteStore,"iter_records",observe):
            page = await self.query(**args)
        self.assertEqual(sorted(ids,reverse=True),visited)
        self.assertNotIn("locally_saved_indices",page)
        self.store.delete_local("network_outbox","d000998")
        second = await self.query(**args,cursor=page["next_cursor"])
        self.assertEqual([0,1],second["locally_saved_indices"])
        self.assertEqual(visited,[row["id"] for row in page["items"]+second["items"]])
        self.assertEqual(second,await self.query(**args,cursor=page["next_cursor"]))

    async def test_equal_sort_values_have_stable_ids_independent_of_insertion_order(self):
        for mid in ("c","a","b"):
            self.store.put_record("discussion","shared",{"id":mid,"record_state":"active","domain":{"contribution":"same"}})
        for scope in ({},{"where":{"id":{"in":["b","a","c"]}}}):
            args = {"sort":[{"field":"domain.contribution","direction":"desc"}],"limit":2,**scope}
            first = await self.query(**args)
            last = await self.query(**args,cursor=first["next_cursor"])
            self.assertEqual(["a","b","c"],[r["id"] for r in first["items"]+last["items"]])
        explicit = await self.query(sort=[{"field":"domain.contribution"},{"field":"id","direction":"desc"}],limit=3)
        self.assertEqual(["c","b","a"],[r["id"] for r in explicit["items"]])
        checkpoint = Path(self.temp.name)/"records.ndjson"
        self.store.export_checkpoint(checkpoint)
        replica = SQLiteStore(Path(self.temp.name)/"restored.sqlite")
        try:
            replica.import_checkpoint(checkpoint)
            peer = StateService(self.state.config,replica)
            try:
                result = await peer.call("query",{"material":"discussion","sort":"domain.contribution"},self.principal)
                self.assertEqual(["a","b","c"],[r["id"] for r in result["items"]])
            finally:
                await peer.aclose()
        finally:
            replica.close()

    async def test_scalar_id_equality_uses_primary_key_lookup(self):
        self.seed(1000)
        original = SQLiteStore.iter_records
        visited = []
        def count(store, *args, **kwargs):
            for row in original(store, *args, **kwargs):
                visited.append(row[0]["id"] if kwargs.get("with_body") else row["id"])
                yield row
        with patch.object(SQLiteStore, "iter_records", count):
            result = await self.query(where={"id":{"eq":"r000999"}})
        self.assertEqual(["r000999"], visited)
        self.assertEqual("r000999", result["items"][0]["id"])
        self.assert_no_pages()

    async def test_exact_draft_lookup_does_not_scan_the_offline_queue(self):
        self.state.config.states["discussion"]["offline_append"] = True
        with self.store.transaction():
            for index in range(3000):
                op = "pending-" + str(index)
                self.store.register_operation(op, {"owner":"shared"})
                self.store.put_local("network_outbox", op, {"type":"append", "material":"discussion", "record":{
                    "id":op,"record_type":"entry","record_state":"active","domain":{"contribution":str(index)}}})
        instructions = 0
        def progress():
            nonlocal instructions
            instructions += 100
            return 0
        self.store.db.set_progress_handler(progress, 100)
        try:
            draft = self.store.local_append("discussion", "pending-2999")
        finally:
            self.store.db.set_progress_handler(None, 0)
        self.assertEqual("2999", draft["domain"]["contribution"])
        self.assertLess(instructions, 1000)
        result = await self.query(where={"id":{"eq":"pending-2999"}})
        self.assertEqual([0], result["locally_saved_indices"])
        self.assertEqual("pending-2999", result["items"][0]["id"])

    async def test_id_projection_does_not_retain_full_page_bodies(self):
        self.seed(64, size=256 * 1024)
        await self.query(where={"id":"absent"})  # Warm the worker/import path.
        tracemalloc.start()
        try:
            page = await self.query(limit=64, fields=["id"])
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual([{"id":f"r{i:06}"} for i in range(64)], page["items"])
        self.assertLess(peak, 4 * 1024 * 1024)
        self.assert_no_pages()

    async def test_completed_cursor_receives_its_full_lifetime(self):
        self.seed(3)
        self.state._query_ttl = 100
        with self.paused_scan() as (entered, release), patch("time.time", return_value=1000) as now:
            work = asyncio.create_task(self.query())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                now.return_value = 1040
            finally:
                release.set()
            result = await work
        saved = self.store.get_local("query_cursors", result["next_cursor"])
        self.assertEqual(1140, saved["expires"])
        self.assertNotIn("building", saved)

    async def test_idle_sweep_cannot_reap_a_cursor_published_after_its_selection(self):
        self.seed(3)
        self.state._query_ttl = 10
        store = self.store
        clock = store.cursor_clock
        expired, expired_batch = clock.expired, clock.expired_batch
        finish_boundary = threading.Barrier(2, timeout=3)
        sweep_ready, published = threading.Event(), threading.Event()
        main_thread = threading.get_ident()

        def cross_expiry(meta):
            result = expired(meta)
            if threading.get_ident() == main_thread and meta.get("building"):
                self.assertFalse(result)
                self.assertEqual(110, meta["deadline"])
                tick.return_value = 111
                finish_boundary.wait()
                self.assertTrue(sweep_ready.wait(3))
            return result

        def hold_expired_rows(db):
            rows, more = expired_batch(db)
            if db is not store.db and rows and not published.is_set():
                # Let a sweep that selected the old marker attempt its delete
                # after finish has replaced that marker with the live cursor.
                sweep_ready.set()
                self.assertTrue(published.wait(3))
            return rows, more

        def sweep():
            finish_boundary.wait()
            try:
                store.checkpoint_idle()
            finally:
                sweep_ready.set()

        with (patch("cordate.state.cursor_clock.monotonic", return_value=100) as tick,
              patch.object(clock, "expired", side_effect=cross_expiry),
              patch.object(clock, "expired_batch", side_effect=hold_expired_rows)):
            maintenance = asyncio.create_task(asyncio.to_thread(sweep))
            try:
                first = await self.query()
                token = first["next_cursor"]
                self.assertEqual(121, store.get_local("query_cursors", token)["deadline"])
            finally:
                published.set()
                await maintenance
            store.checkpoint_idle()
            second = await self.query(cursor=token)
        self.assertEqual("r000001", second["items"][0]["id"])

    async def test_wall_clock_steps_do_not_expire_or_extend_live_pages(self):
        self.seed(5)
        self.state._query_ttl = 100
        with (patch("time.time",return_value=2000) as wall,
              patch("cordate.state.cursor_clock.monotonic",return_value=100) as tick):
            first = (await self.query())["next_cursor"]
            wall.return_value = 2000 + 86400
            tick.return_value = 150
            self.store.checkpoint_idle()
            second = await self.query(cursor=first)
            self.assertEqual("r000001",second["items"][0]["id"])
            next_token = second["next_cursor"]
            for token in (first,next_token):
                meta = self.store.get_local("query_cursors",token)
                self.assertEqual((2100,200),(meta["expires"],meta["deadline"]))
            wall.return_value = 1000
            tick.return_value = 201
            for token in (first,next_token):
                with self.assertRaises(ResearchError) as expired:
                    await self.query(cursor=token)
                self.assertEqual("cursor_expired",expired.exception.code)
            self.sweep_queries()
            self.assert_no_pages()

    async def test_clock_step_during_build_survives_sweep_and_starts_fresh_lifetime_on_publish(self):
        self.seed(70)
        self.state._query_ttl = 100
        with (self.paused_scan(after=4) as (entered,release), patch("time.time",return_value=1000) as wall,
              patch("cordate.state.cursor_clock.monotonic",return_value=100) as tick):
            task = asyncio.create_task(self.query())
            try:
                await asyncio.wait_for(entered.wait(), 3)
                wall.return_value = 100000
                tick.return_value = 120
                self.store.checkpoint_idle()
                self.assertTrue(next(iter(self.store.list_local("query_cursors").values()))["building"])
            finally:
                release.set()
                page = await task
            meta = self.store.get_local("query_cursors",page["next_cursor"])
            self.assertEqual((100100,220),(meta["expires"],meta["deadline"]))
            tick.return_value = 215
            self.assertEqual("r000001",(await self.query(cursor=page["next_cursor"]))["items"][0]["id"])

    async def test_restarted_clock_uses_only_remaining_lifetime_and_rejects_future_issue(self):
        from cordate.state.cursor_clock import CursorClock
        self.seed(4)
        self.state._query_ttl = 100
        with (patch("time.time",return_value=1000) as wall,
              patch("cordate.state.cursor_clock.monotonic",return_value=200) as tick):
            token = (await self.query())["next_cursor"]
            wall.return_value = 1040
            tick.return_value = 7
            self.store.cursor_clock = CursorClock()
            self.store.cursor_clock.epoch = "next-process"
            self.assertEqual("r000001",(await self.query(cursor=token))["items"][0]["id"])
            self.sweep_queries()
            self.assertEqual(67,self.store.get_local("query_cursors",token)["deadline"])
            wall.return_value = 1000 + 86400
            tick.return_value = 66
            await self.query(cursor=token)
            tick.return_value = 68
            with self.assertRaises(ResearchError) as expired:
                await self.query(cursor=token)
            self.assertEqual("cursor_expired",expired.exception.code)
            token = (await self.query())["next_cursor"]
            wall.return_value -= 3
            self.store.cursor_clock = CursorClock()
            self.store.cursor_clock.epoch = "after-rollback"
            # Even a late first access cannot renew a lease issued in the
            # future relative to this restart's UTC observation.
            wall.return_value += 5
            tick.return_value += 5
            with self.assertRaises(ResearchError) as unprovable:
                await self.query(cursor=token)
            self.assertEqual("cursor_expired",unprovable.exception.code)

    async def test_legacy_cursor_preserves_original_utc_expiry_on_upgrade(self):
        from cordate.state.cursor_clock import CursorClock
        self.seed(3)
        with (patch("time.time",return_value=1000) as wall,
              patch("cordate.state.cursor_clock.monotonic",return_value=100) as tick):
            token = (await self.query())["next_cursor"]
            saved = self.store.get_local("query_cursors",token)
            for key in ("issued","clock","deadline"):
                saved.pop(key)
            self.store.put_local("query_cursors",token,saved)
            wall.return_value = 1280
            tick.return_value = 5
            self.store.cursor_clock = CursorClock()
            self.assertEqual("r000001",(await self.query(cursor=token))["items"][0]["id"])
            self.sweep_queries()
            self.assertEqual(25,self.store.get_local("query_cursors",token)["deadline"])

    async def test_expiring_one_adopted_alias_keeps_the_other_cursor_pages(self):
        from cordate.state.cursor_clock import CursorClock
        from cordate.util import digest

        self.seed(66)
        self.state._query_ttl = 200
        with (patch("time.time", return_value=900) as wall,
              patch("cordate.state.cursor_clock.monotonic", return_value=100) as tick):
            first = await self.query()
            lease = self.store.get_local("query_cursors", first["next_cursor"])
            snapshot = lease["snapshot"]
            self.assertEqual(1100, lease["expires"])
            # A previous process issued enough continuations for two adoption batches.
            with self.store.transaction():
                for offset in range(1, 66):
                    token = "cursor_" + digest([snapshot, offset])[:32]
                    self.store.put_local("query_cursors", token, {**lease, "offset": offset, "clock": "prior-process"})

            wall.return_value = 1000
            self.store.cursor_clock = CursorClock()
            with self.store.transaction():
                self.assertTrue(self.store.prune_query_snapshots(self.store.db))
            wall.return_value = 1060
            tick.return_value = 101
            other = SQLiteStore(self.store.path)
            try:
                with other.transaction():
                    other.prune_query_snapshots(other.db)
            finally:
                other.close()

            aliases = self.store.list_local("query_cursors")
            early = [key for key, meta in aliases.items() if meta["deadline"] == 141]
            live = {key: meta["offset"] for key, meta in aliases.items() if meta["deadline"] == 200}
            self.assertEqual((1, 64), (len(early), len(live)))
            token = min(live, key=live.get)
            offset = live[token]
            changed = f"r{offset:06}"
            record = self.store.get_record("discussion", changed)
            self.store.put_record("discussion", "shared", {**record, "domain": {"contribution": "updated"}})

            tick.return_value = 142
            with self.store.transaction():
                self.store.prune_query_snapshots(self.store.db)
            self.assertIsNone(self.store.get_local("query_cursors", early[0]))
            page = await self.query(cursor=token, limit=100)
            self.assertEqual([f"r{index:06}" for index in range(offset, 66)], [row["id"] for row in page["items"]])
            self.assertEqual(str(offset) + "x" * 10, page["items"][0]["domain"]["contribution"])
            self.assertIsNone(page["next_cursor"])

            tick.return_value = 201
            with self.store.transaction():
                self.store.prune_query_snapshots(self.store.db)
            self.assert_no_pages()
            self.assertEqual(0, self.store.db.execute("SELECT count(*) FROM query_versions").fetchone()[0])

    async def test_failed_cache_batch_rolls_back_and_discards_earlier_batches(self):
        self.seed(150)
        self.store.db.execute("""CREATE TEMP TRIGGER interrupted_pin BEFORE INSERT ON query_rows
            WHEN NEW.ordinal=80 BEGIN SELECT RAISE(ABORT,'interrupted cache write'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted cache write"):
            await self.query()
        self.assert_no_pages()
        self.assertEqual(0, self.store.db.execute("SELECT count(*) FROM query_versions").fetchone()[0])

    async def test_full_scan_pins_cache_rows_by_batch(self):
        self.seed(2049)
        self.store.ensure_query_versions()
        writes = 0
        def trace(sql):
            nonlocal writes
            if "INTO query_versions" in sql or "INTO query_rows" in sql:
                writes += 1
        self.store.db.set_trace_callback(trace)
        try:
            first = await self.query(fields=["id"])
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(2048, self.store.db.execute("SELECT count(*) FROM query_rows").fetchone()[0])
        self.assertLessEqual(writes, 2 * 32)
        self.assertEqual([{"id":"r000001"},{"id":"r000002"}], (await self.query(
            cursor=first["next_cursor"], fields=["id"], limit=2))["items"])

    async def test_original_json_spelling_reuses_a_live_pin_and_preserves_an_old_page(self):
        self.seed(3)
        with self.store.transaction():
            self.store.db.execute("UPDATE records SET body=' ' || body WHERE id='r000001'")
        first = await self.query()
        pinned = self.store.db.execute("SELECT body FROM query_versions WHERE record_id='r000001'").fetchone()
        self.assertIsNone(pinned["body"])
        with self.store.transaction():
            self.store.db.execute("UPDATE records SET body=json_set(body,'$.domain.contribution','replacement') "
                                  "WHERE id='r000001'")
        second = await self.query(cursor=first["next_cursor"])
        self.assertEqual("1xxxxxxxxxx", second["items"][0]["domain"]["contribution"])
        self.assertEqual("replacement", self.store.get_record("discussion", "r000001")["domain"]["contribution"])

    async def test_expired_preparation_cannot_publish_a_partial_cursor(self):
        self.seed(150)
        with self.paused_scan(after=90) as (entered, release):
            work = asyncio.create_task(self.query())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                token, saved = next(iter(self.store.list_local("query_cursors").items()))
                self.assertTrue(saved["building"])
                self.store.put_local("query_cursors", token, {**saved, "expires":0})
                with self.store.transaction():
                    self.store.prune_query_snapshots(self.store.db)
            finally:
                release.set()
            with self.assertRaises(ResearchError) as expired:
                await work
        self.assertEqual("cursor_expired", expired.exception.code)
        self.assert_no_pages()

    async def test_relation_candidates_do_not_retain_node_bodies(self):
        anchor = {"material":"facts", "id":"n000"}
        with self.store.transaction():
            for i in range(50):
                self.store.put_record("facts", "shared", {"id":f"n{i:03}", "record_type":"node", "record_state":"active",
                                                         "domain":{"statement":"x" * (256 * 1024)}})
                if i:
                    self.store.put_record("facts", "shared", {"id":f"e{i:03}", "record_type":"edge", "record_state":"active", "domain":{},
                                                              "relation":{"from":anchor,"to":{"material":"facts","id":f"n{i:03}"},"type":"supports"}})
        operator = Principal("test-project", "a", "", kind="operator", admin=True)
        await self.query(where={"id":"absent"})
        tracemalloc.start()
        try:
            result = await self.state.call("query", {"material":"facts", "limit":100, "fields":["id","relation"],
                                                     "relation":{"anchor":anchor,"direction":"out","depth":1}}, operator)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(99, len(result["items"]))
        self.assertLess(peak, 4 * 1024 * 1024)

    async def test_sort_paths_cannot_bypass_hidden_reference_projection(self):
        self.state.config.states["facts"]["domain_fields"]["refs"] = {"type":"array", "items":"record_ref"}
        author = {"kind":"instance", "id":"someone-else", "node_id":"a", "role_id":"researcher"}
        with self.store.transaction():
            for public, private in (("public-a", "private-z"), ("public-b", "private-a")):
                self.store.put_record("proposals", "shared", {"id":private, "record_type":"item", "record_state":"active", "author":author, "domain":{}})
                ref = {"material":"proposals", "id":private}
                self.store.put_record("facts", "shared", {"id":public, "record_type":"node", "record_state":"active",
                                                         "domain":{"statement":public, "proposal_ref":ref, "refs":[ref]}})
        for field in ('domain."proposal_ref".id', 'domain.refs[0].id'):
            with self.subTest(field=field):
                result = await self.state.call("query", {"material":"facts", "sort":field}, self.principal)
                self.assertEqual(["public-a", "public-b"], [r["id"] for r in result["items"]])
                for record in result["items"]:
                    self.assertNotIn("proposal_ref", record["domain"])
                    self.assertEqual([], record["domain"]["refs"])
        for field in ("domain.proposal_ref.id", "domain.refs", "domain"):
            with self.subTest(field=field), self.assertRaises(ResearchError) as denied:
                await self.state.call("query", {"material":"facts", "sort":field}, self.principal)
            self.assertEqual("invalid_query", denied.exception.code)

    async def test_brackets_in_literal_nested_keys_do_not_become_array_indexes(self):
        with self.store.transaction():
            for key, value in (("a", 2), ("b", 1)):
                self.store.put_record("discussion", "shared", {"id":key,"record_state":"active","domain":{"object":{"item[0]":value}}})
        result = await self.query(sort="domain.object.item[0]", limit=10)
        self.assertEqual(["b", "a"], [r["id"] for r in result["items"]])
