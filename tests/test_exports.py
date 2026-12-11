import asyncio
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.state import SQLiteStore, StateService
from cordate.state.content import ContentVerifier
from test_state import make_config
from test_content_access import access_rows


class ExportSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.temp.name) / "state.sqlite")
        self.state = StateService(make_config(Path(self.temp.name)), self.store)
        self.principal = Principal("test-project", "a", "researcher", "exporter")
        await self.append("initial")

    async def asyncTearDown(self):
        self.store.close()
        self.temp.cleanup()

    async def append(self, text):
        result = await self.state.call("append", {"material": "discussion", "entry": {"domain": {"contribution": text}}}, self.principal)
        self.assertEqual("committed", result["status"])
        return result

    async def export(self):
        return await self.state.call("export", {"material": "discussion"}, self.principal)

    def content_entries(self):
        return sorted(path for path in self.store.content_dir.rglob("*") if path != self.store.content_staging)

    @contextmanager
    def paused_reader(self, required=1):
        original = SQLiteStore.iter_records
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        calls = []
        def paused(store, *args, **kwargs):
            iterator = iter(original(store, *args, **kwargs))
            first = next(iterator, None)
            calls.append(threading.get_ident())
            if len(calls) >= required:
                loop.call_soon_threadsafe(entered.set)
            if not release.wait(3):
                raise AssertionError("Export blocked its event loop or writer")
            if first is not None:
                yield first
            yield from iterator
        try:
            with patch.object(SQLiteStore, "iter_records", paused):
                yield entered, release, calls
        finally:
            release.set()

    async def test_export_snapshot_allows_concurrent_writes_and_stays_consistent(self):
        with self.paused_reader() as (entered, release, _):
            work = asyncio.create_task(self.export())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await asyncio.wait_for(self.append("concurrent"), 1)
            finally:
                release.set()
            result = await work
        self.assertEqual(1, result["record_count"])
        path = self.store.content_dir / result["content_ref"]["sha256"]
        self.assertEqual(["initial"], [row["domain"]["contribution"] for row in json.loads(path.read_bytes())["items"]])
        self.assertEqual(2, len(self.store.list_records("discussion")))
        with self.assertRaises(ResearchError) as changed:
            await self.state.resolve_export_async(result["content_ref"]["sha256"], self.principal)
        self.assertEqual("export_expired", changed.exception.code)

    async def test_revocation_during_render_leaves_no_file_or_access_grant(self):
        with self.paused_reader() as (entered, release, _):
            work = asyncio.create_task(self.export())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.store.put_shared("node_policy:a", {"roles": ["researcher"], "materials": {}})
            finally:
                release.set()
            with self.assertRaises(ResearchError) as denied:
                await work
        self.assertEqual("permission_denied", denied.exception.code)
        self.assertEqual([], self.content_entries())
        self.assertEqual({}, self.store.list_local("exports"))
        self.assertEqual([], access_rows(self.store))

    async def test_configuration_change_during_render_requires_a_new_export(self):
        import copy
        with self.paused_reader() as (entered, release, _):
            work = asyncio.create_task(self.export())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                config = copy.copy(self.state.config)
                config.version = "config-v2"
                self.state.set_config(config)
            finally:
                release.set()
            with self.assertRaises(ResearchError) as changed:
                await work
        self.assertEqual("export_expired", changed.exception.code)
        self.assertEqual([], self.content_entries())
        self.assertEqual({}, self.store.list_local("exports"))

    async def test_invalid_export_link_does_not_create_content_storage(self):
        self.assertFalse(self.store.content_dir.exists())
        with self.assertRaises(ResearchError):
            await self.state.resolve_export_async("not-an-export", self.principal)
        self.assertFalse(self.store.content_dir.exists())

    async def test_repeated_cancellation_waits_for_reader_and_removes_temporary_file(self):
        with self.paused_reader() as (entered, release, _):
            work = asyncio.create_task(self.export())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                for _ in range(2):
                    work.cancel()
                    await asyncio.sleep(.01)
                    self.assertFalse(work.done())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await work
        self.assertEqual([], self.content_entries())
        self.assertEqual({}, self.store.list_local("exports"))
        self.assertEqual([], access_rows(self.store))

    async def test_export_workers_are_bounded_and_queued_cancellation_is_safe(self):
        with self.paused_reader(required=2) as (entered, release, calls):
            work = [asyncio.create_task(self.export()) for _ in range(5)]
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await asyncio.sleep(.02)
                self.assertEqual(2, len(calls))
                work[-1].cancel()
            finally:
                release.set()
            results = await asyncio.gather(*work, return_exceptions=True)
        self.assertIsInstance(results[-1], asyncio.CancelledError)
        self.assertTrue(all(row["record_count"] == 1 for row in results[:-1]))
        self.assertEqual(1, len(self.content_entries()))
        self.assertEqual(1, len(access_rows(self.store)))

    async def test_cancelled_downloads_release_both_shared_checksum_slots_and_wal_readers(self):
        with self.store.transaction():
            for index in range(12):
                self.store.put_record("discussion", "shared", {
                    "id":f"chunk-{index:02}", "record_type":"entry", "record_state":"active",
                    "domain":{"contribution":"x" * 65536},
                })
        result = await self.export()
        sha = result["content_ref"]["sha256"]
        path = self.store.content_dir / sha
        loop = asyncio.get_running_loop()
        started, joined = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        operations, reads = [], []
        open_file, verify = Path.open, ContentVerifier.verify

        class PausedFile:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *unused):
                self.stream.close()

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def observe(self, size):
                reads.append(size)
                if len(reads) == 1:
                    loop.call_soon_threadsafe(started.set)
                    if not release.wait(3):
                        raise AssertionError("fixture did not release its file read")

            def readinto(self, block):
                size = self.stream.readinto(block)
                self.observe(size)
                return size

            def read(self, size=-1):
                block = self.stream.read(size)
                self.observe(len(block))
                return block

        def opened(file, mode="r", *args, **kwargs):
            stream = open_file(file, mode, *args, **kwargs)
            return PausedFile(stream) if file == path and mode == "rb" else stream

        def entered(verifier, digest, size, *args, **kwargs):
            operations.append(digest)
            if operations.count(sha) == 2:
                loop.call_soon_threadsafe(joined.set)
            return verify(verifier, digest, size, *args, **kwargs)

        tasks = []
        with patch.object(Path, "open", opened), patch.object(ContentVerifier, "verify", entered), closing(
            sqlite3.connect(self.store.path, timeout=0)
        ) as maintenance:
            try:
                tasks = [asyncio.create_task(self.state.resolve_export_async(sha, self.principal)) for _ in range(2)]
                await asyncio.wait_for(asyncio.gather(started.wait(), joined.wait()), 2)
                await self.append("newer than both snapshots")
                self.assertEqual(1, maintenance.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
                queued = asyncio.create_task(self.state.call("export",
                    {"material":"discussion", "selection":["chunk-00"]}, self.principal))
                tasks.append(queued)
                await asyncio.sleep(0)
                self.assertFalse(queued.done())
                for task in tasks[:2]:
                    task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(queued.done())
                release.set()
                cancelled = await asyncio.wait_for(asyncio.gather(*tasks[:2], return_exceptions=True), 2)
                self.assertTrue(all(isinstance(outcome, asyncio.CancelledError) for outcome in cancelled))
                self.assertEqual(1, (await asyncio.wait_for(queued, 2))["record_count"])
                self.assertEqual(0, maintenance.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
            finally:
                release.set()
                await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(2, operations.count(sha))
        self.assertLessEqual(sum(reads), 256 * 1024)
        self.assertFalse(self.state._content_verifier.known_good(sha))
        self.assertEqual(result["content_ref"]["size"], path.stat().st_size)

    async def test_download_repairs_only_the_requested_export_without_metadata_writes(self):
        result = await self.export()
        sha = result["content_ref"]["sha256"]
        path = self.store.content_dir / sha
        data = path.read_bytes()
        path.write_bytes(b"broken")
        before = self.store.db.total_changes
        self.assertEqual(path, await self.state.resolve_export_async(sha, self.principal))
        self.assertEqual(before, self.store.db.total_changes)
        self.assertEqual(data, path.read_bytes())
        self.assertEqual([path], self.content_entries())

    async def test_missing_export_rebuilds_in_one_scan_and_download_rechecks_after_race(self):
        result = await self.export()
        sha = result["content_ref"]["sha256"]
        path = self.store.content_dir / sha
        content = path.read_bytes()
        before = self.store.db.total_changes
        render = StateService._render_export
        calls = []
        disappear = False

        def track(service, args, acl, stream=None, **kwargs):
            calls.append(stream is not None)
            if disappear and stream is None:
                path.unlink()
            return render(service, args, acl, stream, **kwargs)

        with patch.object(StateService, "_render_export", new=track):
            self.assertEqual(path, await self.state.resolve_export_async(sha, self.principal))
            self.assertEqual([False], calls)
            path.unlink()
            calls.clear()
            self.assertEqual(path, await self.state.resolve_export_async(sha, self.principal))
            self.assertEqual([True], calls)
            self.assertEqual(content, path.read_bytes())
            calls.clear()
            disappear = True
            self.assertEqual(path, await self.state.resolve_export_async(sha, self.principal))
            self.assertEqual([False, True], calls)
            self.assertEqual(content, path.read_bytes())
        self.assertEqual(before, self.store.db.total_changes)

        path.unlink()
        await self.append("changed")
        with self.assertRaises(ResearchError) as expired:
            await self.state.resolve_export_async(sha, self.principal)
        self.assertEqual("export_expired", expired.exception.code)
        self.assertEqual([], self.content_entries())

    async def test_failed_registration_does_not_leave_an_unregistered_export_file(self):
        with patch.object(self.state, "_register_export", side_effect=OSError("database unavailable")), self.assertRaises(OSError):
            await self.export()
        self.assertEqual([], self.content_entries())
        self.assertEqual([], access_rows(self.store))

    async def test_failed_commit_removes_only_a_new_file_owned_by_that_export(self):
        original = self.store.transaction
        @contextmanager
        def failed_commit(*args, **kwargs):
            outer = self.store._depth == 0
            with original(*args, **kwargs) as value:
                yield value
                if outer:
                    raise OSError("commit failed")
        with patch.object(self.store, "transaction", failed_commit), self.assertRaises(OSError):
            await self.export()
        self.assertEqual([], self.content_entries())
        self.assertEqual({}, self.store.list_local("exports"))
        self.assertEqual([], access_rows(self.store))
        result = await self.export()
        path = self.store.content_dir / result["content_ref"]["sha256"]
        data = path.read_bytes()
        with patch.object(self.store, "transaction", failed_commit), self.assertRaises(OSError):
            await self.export()
        self.assertEqual(data, path.read_bytes())
        self.assertEqual(1, len(access_rows(self.store)))
