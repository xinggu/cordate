import asyncio
import os
import time
from pathlib import Path
import tempfile
import sys
import threading
import unittest
from unittest.mock import call, patch

from cordate.app import Node
from cordate.config.sources import local_directory, state_directory
from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.runtime import Runtime
from cordate.scaffold import initialize_project
from cordate.state import SQLiteStore


class NodeLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_history_upgrade_drains_before_project_lock_and_store_are_released(self):
        from cordate.runtime.history import ConversationHistory
        original = ConversationHistory.backfill
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        main_thread = threading.get_ident()
        def held(history,root):
            self.assertNotEqual(main_thread,threading.get_ident())
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(4):
                raise AssertionError("migration was not released")
            self.assertEqual(1,history.store.db.execute("SELECT 1").fetchone()[0])
            return original(history,root)
        with patch.object(ConversationHistory,"backfill",held):
            startup = asyncio.create_task(self.node.start())
            try:
                await asyncio.wait_for(entered.wait(),3)
                startup.cancel()
                await asyncio.sleep(.02)
                self.assertFalse(startup.done())
                self.assertIsNotNone(self.node._storage_lock)
            finally:
                release.set()
                await asyncio.gather(startup,return_exceptions=True)
        self.assertTrue(startup.cancelled())
        self.assertIsNone(self.node._storage_lock)
        self.assertIsNone(self.node._lock)
        self.assertTrue((await self.node.start()).started)

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "topic"
        initialize_project(self.root, template="blank", model="test-model")
        self.node = Node(self.root, auto_drive=False)

    async def asyncTearDown(self):
        await self.node.close()
        self.temp.cleanup()

    async def test_slow_direct_delivery_allows_another_execution_and_shutdown_drains_it(self):
        node = await self.node.start()
        slow, fast, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
        def confirmed(eid):
            entry = {"operation_id":eid,"execution_id":eid,"instance_id":"i-"+eid,"owner":"local","status":"awaiting_commit"}
            node.store.put_local("immediate_messages",eid,entry)
            node.store.register_operation(eid,{"fixture":eid})
            node.store.save_receipt(eid,{"operation_id":eid,"status":"committed"})
        async def paused(queued, receipt):
            mid = queued["operation_id"]
            self.assertTrue(node.store.cas_local("immediate_messages",mid,"status","ready",{**queued,"status":"delivery_unknown"}))
            if mid == "slow":
                slow.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    self.assertIsNotNone(node.store.get_local("immediate_messages",mid))
                    stopped.set()
            fast.set()
            return "delivery_unknown"
        with patch.object(node,"_deliver_to_driver",side_effect=paused):
            confirmed("slow")
            await asyncio.wait_for(slow.wait(),3)
            confirmed("fast")
            await asyncio.wait_for(fast.wait(),3)
            self.assertFalse(stopped.is_set())
            await asyncio.wait_for(node.close(),3)
        self.assertTrue(stopped.is_set())
        self.assertEqual({},node._direct_jobs)

    async def test_concurrent_starts_initialize_once(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = Runtime.reconcile
        async def paused(runtime, **kwargs):
            entered.set()
            await release.wait()
            return await original(runtime, **kwargs)
        with patch.object(Runtime, "reconcile", paused):
            first = asyncio.create_task(self.node.start())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                second = asyncio.create_task(self.node.start())
                await asyncio.sleep(.01)
            finally:
                release.set()
            results = await asyncio.gather(first, second, return_exceptions=True)
        self.assertEqual([self.node, self.node], results)
        self.assertEqual(1, len([t for t in self.node._tasks if t.get_name() == "research-project-watch"]))

    async def test_close_requested_during_start_waits_for_initialization_then_stops(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = Runtime.reconcile
        async def paused(runtime, **kwargs):
            entered.set()
            await release.wait()
            return await original(runtime, **kwargs)
        with patch.object(Runtime, "reconcile", paused):
            starting = asyncio.create_task(self.node.start())
            closing = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                closing = asyncio.create_task(self.node.close())
                await asyncio.sleep(.01)
                self.assertFalse(closing.done())
            finally:
                release.set()
            await asyncio.gather(starting, closing)
        self.assertFalse(self.node.started)
        self.assertEqual([], self.node._tasks)
        self.assertIsNone(self.node._lock)
        self.assertIsNone(self.node._storage_lock)

    async def test_repeated_cancellation_cannot_interrupt_owned_shutdown(self):
        await self.node.start()
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.node.state.aclose
        async def paused():
            entered.set()
            await release.wait()
            await original()
        with patch.object(self.node.state, "aclose", side_effect=paused):
            closing = asyncio.create_task(self.node.close())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                for _ in range(2):
                    closing.cancel()
                    await asyncio.sleep(.01)
                    self.assertFalse(closing.done())
                    self.assertIsNotNone(self.node._lock)
                    self.assertIsNotNone(self.node._storage_lock)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await closing
        self.assertFalse(self.node.started)
        await self.node.start()
        self.assertTrue(self.node.started)

    async def test_close_drains_a_running_maintenance_thread_before_releasing_locks(self):
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        def maintenance(store):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(3):
                raise AssertionError("Maintenance was not released")
        with patch.object(SQLiteStore, "checkpoint_idle", maintenance):
            await self.node.start()
            closing = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                closing = asyncio.create_task(self.node.close())
                await asyncio.sleep(.02)
                self.assertFalse(closing.done(), "Maintenance still owns SQLite")
                self.assertIsNotNone(self.node._storage_lock)
                self.assertIsNotNone(self.node._lock)
            finally:
                release.set()
                if closing:
                    await closing

    async def test_restart_discards_unpublished_queries_but_preserves_live_pages(self):
        await self.node.start()
        for i in range(3):
            self.node.store.put_record("notes", "shared", {"id":str(i), "record_state":"active", "record_type":"item", "domain":{"body":str(i)}})
        args = {"material":"notes", "limit":1}
        live = await self.node.state.call("query", args, self.node.operator())
        meta = self.node.store.get_local("query_cursors", live["next_cursor"])
        with self.node.store.transaction():
            self.node.store.put_local("query_cursors", "crashed", {**meta, "snapshot":"unfinished", "building":True, "expires":time.time() + 300})
            self.node.store.db.execute("INSERT INTO query_rows(snapshot,ordinal,body) VALUES('unfinished',1,'{}')")
        await self.node.close()
        await self.node.start()
        await asyncio.to_thread(self.node.store.checkpoint_idle)
        self.assertIsNone(self.node.store.get_local("query_cursors", "crashed"))
        self.assertIsNone(self.node.store.db.execute("SELECT 1 FROM query_rows WHERE snapshot='unfinished'").fetchone())
        following = await self.node.state.call("query", {**args, "cursor":live["next_cursor"]}, self.node.operator())
        self.assertEqual("1", following["items"][0]["id"])

    async def test_configuration_errors_do_not_stop_cache_maintenance(self):
        await self.node.start()
        maintained = asyncio.Event()
        loop = asyncio.get_running_loop()
        def maintenance():
            loop.call_soon_threadsafe(maintained.set)
        with patch.object(self.node, "_configuration_stamp", side_effect=ResearchError("config_invalid", "invalid fixture")), patch.object(
                self.node.store, "checkpoint_idle", side_effect=maintenance):
            await asyncio.wait_for(maintained.wait(), 2)
            self.assertEqual("config_invalid", self.node.config_error["code"])
            self.assertIsNotNone(self.node.runtime.configuration_error)
            self.assertIsNone(self.node.maintenance_error)

    async def test_waiting_reconciliation_does_not_suspend_watch_or_maintenance(self):
        node = await self.node.start()
        entered, release, maintained, delivered = (asyncio.Event() for _ in range(4))
        original = node.runtime.reconcile
        loop = asyncio.get_running_loop()

        async def held(**kwargs):
            entered.set()
            await release.wait()
            return await original(**kwargs)

        def maintenance():
            if entered.is_set() and not release.is_set():
                loop.call_soon_threadsafe(maintained.set)

        async def deliver(queued, receipt):
            node.store.cas_local("immediate_messages", "fixture-message", "status", "ready",
                                 {**queued, "status":"delivery_unknown"})
            delivered.set()
            return "delivery_unknown"

        with patch.object(node.runtime,"reconcile",side_effect=held) as reconcile, patch.object(
                node.store,"checkpoint_idle",side_effect=maintenance), patch.object(
                node,"_deliver_to_driver",side_effect=deliver):
            try:
                await asyncio.wait_for(entered.wait(),2)
                prompt = local_directory(self.root)/"prompts/researcher.md"
                revised = prompt.read_bytes()+b"\nWatch edit during catch-up.\n"
                prompt.write_bytes(revised)
                mid = "fixture-message"
                node.store.put_local("immediate_messages",mid,{"operation_id":mid,"execution_id":"execution",
                                     "instance_id":"instance","owner":"local","status":"awaiting_commit"})
                node.store.register_operation(mid,{"fixture":mid})
                node.store.save_receipt(mid,{"operation_id":mid,"status":"committed"})
                async with asyncio.timeout(3):
                    await maintained.wait()
                    await delivered.wait()
                    while node.config._files["prompts/researcher.md"] != revised:
                        await asyncio.sleep(.02)
                self.assertFalse(release.is_set())
                self.assertEqual(node.config.version,node.runtime.config.version)
                self.assertEqual(1,reconcile.await_count)
            finally:
                release.set()

    async def test_reconciliation_fault_does_not_overwrite_the_watchers_current_validation_error(self):
        node = await self.node.start()
        entered, release, returned = (asyncio.Event() for _ in range(3))

        async def held(**kwargs):
            entered.set()
            await release.wait()
            returned.set()
            raise ResearchError("late_catch_up_fault", "Earlier reconciliation failed")

        with patch.object(node.runtime,"reconcile",side_effect=held):
            try:
                await asyncio.wait_for(entered.wait(),2)
                with patch.object(node,"_configuration_stamp",side_effect=ResearchError("invalid_edit", "New edit is invalid")):
                    async with asyncio.timeout(3):
                        while not node.config_error:
                            await asyncio.sleep(.02)
                    release.set()
                    await asyncio.wait_for(returned.wait(),2)
                    self.assertEqual("invalid_edit",(await node.status())["config_error"]["code"])
                    self.assertEqual("invalid_edit",node.runtime.configuration_error["code"])
                    self.assertIsNone(node._reconcile_error)
            finally:
                release.set()
        async with asyncio.timeout(3):
            while node.config_error:
                await asyncio.sleep(.02)

    async def test_close_drains_owned_reconciliation_before_releasing_the_store(self):
        node = await self.node.start()
        entered, cancelled, release = (asyncio.Event() for _ in range(3))

        async def held(**kwargs):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
                await release.wait()
                self.assertEqual(1,node.store.db.execute("SELECT 1").fetchone()[0])

        with patch.object(node.runtime,"reconcile",side_effect=held):
            await asyncio.wait_for(entered.wait(),2)
            closing = asyncio.create_task(node.close())
            try:
                await asyncio.wait_for(cancelled.wait(),2)
                self.assertIsNotNone(node._storage_lock)
                self.assertFalse(closing.done())
            finally:
                release.set()
                await closing
        self.assertIsNone(node._storage_lock)
        self.assertTrue((await node.start()).started)

    async def test_maintenance_failure_is_reported_separately_and_recovers(self):
        await self.node.start()
        with patch.object(self.node.store, "checkpoint_idle", side_effect=OSError("cache fixture unavailable")):
            async with asyncio.timeout(2):
                while self.node.maintenance_error is None:
                    await asyncio.sleep(.01)
            self.assertIsNone(self.node.config_error)
            self.assertIsNone(self.node.runtime.configuration_error)
            self.assertEqual("storage_maintenance_error", (await self.node.status())["maintenance_error"]["code"])
        async with asyncio.timeout(2):
            while self.node.maintenance_error:
                await asyncio.sleep(.01)
        self.assertTrue(any(e["kind"] == "node_maintenance_recovered" for e in self.node.events.since()["items"]))

    async def test_cleanup_failure_still_releases_other_resources_and_allows_restart(self):
        await self.node.start()
        with patch.object(self.node.tools, "aclose", side_effect=RuntimeError("tool close failed")), self.assertRaisesRegex(RuntimeError, "tool close failed"):
            await self.node.close()
        self.assertFalse(self.node.started)
        self.assertTrue(self.node.state._closing)
        self.assertIsNone(self.node._lock)
        self.assertIsNone(self.node._storage_lock)
        await self.node.start()
        self.assertTrue(self.node.started)

    async def test_same_object_restart_has_a_live_configuration_watcher(self):
        await self.node.start()
        old_state, old_principal = self.node.state, self.node.operator()
        await self.node.close()
        await self.node.start()
        self.assertFalse(self.node._stop.is_set())
        with self.assertRaises(ResearchError) as closed:
            await old_state.call("query", {"material": "notes"}, old_principal)
        self.assertEqual("state_not_ready", closed.exception.code)
        version = self.node.config.version
        prompt = local_directory(self.root) / "prompts/researcher.md"
        prompt.write_text(prompt.read_text() + "\nReload after reopening.\n")
        async with asyncio.timeout(3):
            while self.node.config.version == version:
                await asyncio.sleep(.02)

    async def test_failed_start_after_initialization_resets_started_and_releases_locks(self):
        with patch.object(self.node.events, "emit", side_effect=RuntimeError("start notification failed")), self.assertRaisesRegex(RuntimeError, "start notification failed"):
            await self.node.start()
        self.assertFalse(self.node.started)
        self.assertIsNone(self.node._lock)
        self.assertIsNone(self.node._storage_lock)
        await self.node.start()
        self.assertTrue(self.node.started)

    async def test_startup_removes_only_reserved_temporary_files_after_taking_ownership(self):
        await self.node.start()
        content = self.node.store.ensure_content_dir()
        staging = self.node.store.ensure_content_staging()
        abandoned = [staging / (prefix + "_" + "a" * 32) for prefix in ("upload", "export")]
        for path in abandoned:
            path.write_bytes(b"incomplete")
        final = content / ("b" * 64)
        final.write_bytes(b"immutable file")
        ordinary = content / "export_notes.md"
        ordinary.write_text("leave alone")
        linked = staging / ("export_" + "c" * 32)
        linked.symlink_to(ordinary)
        directory = staging / ("upload_" + "d" * 32)
        directory.mkdir()
        other = Node(self.root, auto_drive=False)
        with self.assertRaises(ResearchError):
            await other.start()
        self.assertTrue(all(path.exists() for path in abandoned))
        await self.node.close()
        await self.node.start()
        self.assertFalse(any(path.exists() for path in abandoned))
        self.assertEqual(b"immutable file", final.read_bytes())
        self.assertEqual("leave alone", ordinary.read_text())
        self.assertTrue(linked.is_symlink())
        self.assertTrue(directory.is_dir())

    async def test_startup_retries_legacy_cleanup_and_then_scans_only_staging(self):
        path = state_directory(self.root, load_project(self.root)) / "state.sqlite3"
        old = SQLiteStore(path)
        try:
            content = old.ensure_content_dir()
            staging = old.ensure_content_staging()
            legacy = content / ("upload_" + "e" * 32)
            abandoned = staging / ("export_" + "f" * 32)
            final = content / ("a" * 64)
            for file in (legacy, abandoned, final):
                file.write_bytes(b"fixture")
        finally:
            old.close()

        unlink = os.unlink

        def temporarily_busy(file, *args, **kwargs):
            if file == str(legacy):
                raise PermissionError("legacy upload is busy")
            return unlink(file, *args, **kwargs)

        with patch("cordate.state.store.os.unlink", side_effect=temporarily_busy):
            with self.assertLogs("cordate.state.store", level="WARNING"):
                await self.node.start()
        self.assertTrue(legacy.is_file())
        self.assertFalse(abandoned.exists())
        await self.node.close()
        await self.node.start()
        self.assertFalse(legacy.exists())
        await self.node.close()

        abandoned.write_bytes(b"abandoned")
        with patch("cordate.state.store.os.scandir", wraps=os.scandir) as scan:
            await self.node.start()
        self.assertNotIn(call(content), scan.call_args_list)
        self.assertIn(call(staging), scan.call_args_list)
        self.assertFalse(abandoned.exists())
        self.assertEqual(b"fixture", final.read_bytes())

    async def test_content_staging_refuses_a_symbolic_link(self):
        await self.node.start()
        self.node.store.ensure_content_dir()
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        reserved = outside / ("upload_" + "0" * 32)
        reserved.write_bytes(b"keep")
        self.node.store.content_staging.symlink_to(outside, target_is_directory=True)
        await self.node.close()
        await self.node.start()
        with self.assertRaises(ResearchError) as unsafe:
            self.node.state.import_content(b"never staged", principal=self.node.operator())
        self.assertEqual("unsafe_path", unsafe.exception.code)
        self.assertEqual([reserved], list(outside.iterdir()))
        self.assertEqual(b"keep", reserved.read_bytes())

    async def test_two_project_roots_cannot_open_the_same_state_directory(self):
        await self.node.start()
        second = Path(self.temp.name) / "second"
        initialize_project(second, template="blank", model="test-model", project_id=self.node.config.project_id)
        directory = second / load_project(second).deployment["state_storage"]["directory"]
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.symlink_to(self.node.store.path.parent, target_is_directory=True)
        other = Node(second, auto_drive=False)
        try:
            with self.assertRaises(ResearchError) as shared:
                await other.start()
            self.assertEqual("project_in_use", shared.exception.code)
            self.assertEqual(self.node.config.node_id, self.node.store.get_local("store_identity", "node_id"))
        finally:
            await other.close()

    async def test_process_exit_during_upload_or_export_recovers_temporary_files(self):
        code = r'''
import asyncio, os, sys
from cordate.app import Node
async def main():
    node = await Node(sys.argv[1], auto_drive=False).start()
    if sys.argv[2] == "export":
        def interrupted(args, acl, stream=None, **kwargs):
            stream.write(b"partial export")
            stream.flush()
            os._exit(17)
        node.state._render_export = interrupted
        await node.state.call("export", {"material":"notes"}, node.operator())
    else:
        class Interrupted:
            calls = 0
            def read(self, size):
                self.calls += 1
                if self.calls > 1:
                    os._exit(17)
                return b"partial upload" * 20000
        node.state.import_content_stream(Interrupted(), "text/plain", node.operator())
asyncio.run(main())
'''
        repo = Path(__file__).resolve().parents[1]
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(str(repo / part) for part in ("src", "executors/src", "profiles/src"))}
        for kind in ("export", "upload"):
            with self.subTest(kind=kind):
                child = await asyncio.create_subprocess_exec(sys.executable, "-c", code, str(self.root), kind,
                                                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
                try:
                    _, error = await asyncio.wait_for(child.communicate(), 15)
                finally:
                    if child.returncode is None:
                        child.kill()
                        await child.communicate()
                self.assertEqual(17, child.returncode, error.decode())
                directory = state_directory(self.root, load_project(self.root)) / "state-content" / ".staging"
                self.assertEqual(1, len(list(directory.glob(kind + "_*"))))
                await self.node.start()
                self.assertEqual([], list(directory.iterdir()))
                await self.node.close()

    async def test_close_stops_a_threaded_upload_before_releasing_storage(self):
        await self.node.start()
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        class PausedStream:
            def read(self, size):
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(3):
                    raise AssertionError("Upload reader was not released")
                return b"unfinished upload"
        work = asyncio.create_task(asyncio.to_thread(self.node.state.import_content_stream, PausedStream(), "text/plain", self.node.operator()))
        closing = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            closing = asyncio.create_task(self.node.close())
            await asyncio.sleep(.03)
            self.assertFalse(closing.done())
            self.assertEqual(1, len(list(self.node.store.content_staging.glob("upload_*"))))
        finally:
            release.set()
            results = await asyncio.gather(*([work, closing] if closing else [work]), return_exceptions=True)
        self.assertIsInstance(results[0], ResearchError)
        self.assertEqual("state_not_ready", results[0].code)
        self.assertEqual([], list(self.node.store.content_staging.iterdir()))
        self.assertEqual([self.node.store.content_staging], list(self.node.store.content_dir.iterdir()))

    async def test_close_keeps_database_and_project_lock_until_export_reader_exits(self):
        await self.node.start()
        await self.node.state.call("append", {"material": "notes", "entry": {"domain": {"body": "evidence"}}}, self.node.operator())
        entered, release = asyncio.Event(), threading.Event()
        original = SQLiteStore.iter_records
        loop = asyncio.get_running_loop()
        def paused(store, *args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(3):
                raise AssertionError("Reader was not released")
            yield from original(store, *args, **kwargs)
        with patch.object(SQLiteStore, "iter_records", paused):
            work = asyncio.create_task(self.node.state.call("export", {"material": "notes"}, self.node.operator()))
            closing = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                closing = asyncio.create_task(self.node.close())
                await asyncio.sleep(.03)
                self.assertFalse(closing.done(), "Node closed SQLite before its file worker exited")
                self.assertEqual(1, self.node.store.db.execute("SELECT 1").fetchone()[0])
                other = Node(self.root, auto_drive=False)
                try:
                    with self.assertRaises(ResearchError) as locked:
                        await other.start()
                    self.assertEqual("project_in_use", locked.exception.code)
                finally:
                    await other.close()
            finally:
                release.set()
                results = await asyncio.gather(*([work, closing] if closing else [work]), return_exceptions=True)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assertFalse(self.node.started)
        self.assertEqual([], list(self.node.store.content_staging.iterdir()))
        self.assertEqual([self.node.store.content_staging], list(self.node.store.content_dir.iterdir()))
