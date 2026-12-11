"""A stalled offline attachment must leave capacity for scientific notes and other sources."""
import asyncio
from contextlib import asynccontextmanager
import unittest
from unittest.mock import patch

import test_network as fixtures
from cordate.models import Principal
from cordate.network.node import CHUNK


class DraftFileLaneTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def partition(self, names):
        fixture = fixtures.NetworkTests()
        await fixture.asyncSetUp()
        def enable(config):
            config.states["discussion"]["offline_append"] = True
        try:
            arbiter = await fixture.add("a", mode="decentralized", mutate=enable)
            sources = [await fixture.add(name, arbiter, mutate=enable) for name in names]
            reader = await fixture.add("reader", arbiter, mutate=enable)
            arbiter.transport.blocked.update(node.key.public for node in [*sources, reader])
            yield fixture, arbiter, sources, reader
        finally:
            await fixture.asyncTearDown()

    async def save_file(self, source, key, data):
        author = Principal("test-project", source.node_id, "researcher", source.node_id + "-researcher")
        ref = source.state.import_content(data, "application/octet-stream", author)
        result = await source.state.call("append", {"material":"discussion", "entry":{
            "domain":{"contribution":key}, "content_ref":ref}}, author, key)
        self.assertEqual("saved_locally", result["status"])
        return ref

    async def probe_until(self, node, condition):
        async with asyncio.timeout(5):
            while not condition():
                await node.probe(wait_for_drafts=False)
                await asyncio.sleep(.005)

    async def test_sparse_notes_and_files_keep_independent_indexed_page_boundaries(self):
        async with self.partition(["author"]) as (_, _, sources, _):
            author, = sources
            def add(kind, start, count):
                for n in range(start,start+count):
                    op = f"{kind}-{n}"
                    record = {"id":op}
                    if kind == "files":
                        record["content_ref"] = {"sha256":"a"*64,"size":1}
                    author.store.put_local("network_outbox",op,{"type":"append","material":"discussion","record":record})
            with author.store.transaction():
                add("files",0,2000)
                add("notes",0,42)
            first = {kind:author._draft_manifest({"draft_kind":kind}) for kind in ("files","notes")}
            self.assertTrue(first["notes"]["has_file_drafts"])
            self.assertLess(first["files"]["until"], first["notes"]["until"])
            with author.store.transaction():
                add("files",2000,1)
                add("notes",42,1)
            steps = 0
            def count():
                nonlocal steps
                steps += 1
                return 0
            author.store.db.set_progress_handler(count,10)
            try:
                page = author._draft_manifest({"draft_kind":"notes","after":first["notes"]["next"],
                                               "until":first["notes"]["until"]})
            finally:
                author.store.db.set_progress_handler(None,0)
            self.assertEqual(0,page["next"])
            self.assertEqual([f"notes-{n}" for n in range(42)],first["notes"]["operations"]+page["operations"])
            self.assertLess(steps,100,"Reading a sparse page must not visit the other class")
            self.assertEqual(first["files"]["operations"],author._draft_manifest({})["operations"])
            self.assertEqual([],author._draft_manifest({"draft_kind":"files","after":first["files"]["until"],
                                                        "until":first["files"]["until"]})["operations"])
            for kind,n in (("notes",42),("files",2000)):
                self.assertEqual([f"{kind}-{n}"],author._draft_manifest({"draft_kind":kind,"after":first[kind]["until"]})["operations"])

    async def test_slow_first_file_leaves_multiple_note_pages_available_with_old_and_new_manifests(self):
        for manifest in ("separate", "mixed-with-boundary", "mixed-without-boundary"):
            with self.subTest(manifest=manifest):
                async with self.partition(["author"]) as (fixture, arbiter, sources, reader):
                    author, = sources
                    data = b"m" * (CHUNK+13)
                    ref = await self.save_file(author, "file-first", data)
                    notes = [f"note-{i:02d}" for i in range(65)]
                    for key in notes:
                        self.assertEqual("saved_locally", (await fixture.write(author, key, key))["status"])
                    await self.save_file(author, "file-last", b"another measurement")
                    ids = {"file-first", *notes, "file-last"}
                    rpc = reader.rpc
                    held, release = asyncio.Event(), asyncio.Event()
                    note_pages = []

                    async def observe(peer, method, payload):
                        if peer == author.node_id and method == "draft_manifest":
                            request = dict(payload)
                            if manifest != "separate":
                                request.pop("draft_kind", None)
                            if manifest == "mixed-without-boundary":
                                request.pop("until", None)
                            result = await rpc(peer, method, request)
                            if manifest == "mixed-without-boundary":
                                result.pop("until", None)
                            if payload.get("draft_kind") != "files":
                                note_pages.append((dict(payload), result))
                            return result
                        if peer == author.node_id and method == "content_chunk" and payload["sha256"] == ref["sha256"]:
                            if payload["offset"] == CHUNK:
                                held.set()
                                await release.wait()
                        return await rpc(peer, method, payload)

                    with patch.object(reader, "rpc", observe):
                        try:
                            self.assertFalse(await reader.probe(wait_for_drafts=False))
                            await asyncio.wait_for(held.wait(), 3)
                            await self.probe_until(reader, lambda: reader.store.operation(notes[-1]) is not None)
                            self.assertEqual(set(notes), set(reader.store.list_local("network_outbox")))
                            prefix = reader.store.content_dir/("download-"+ref["sha256"])
                            self.assertEqual(CHUNK, prefix.stat().st_size)
                            for i in (1, 2):
                                request, _ = note_pages[i]
                                previous = note_pages[i-1][1]
                                self.assertEqual(previous["next"], request["after"])
                                self.assertGreater(request["after"], 0)
                                self.assertEqual(previous.get("until"), request.get("until"))
                        finally:
                            release.set()
                        await self.probe_until(reader, lambda: reader.store.operation("file-last") is not None)
                    self.assertEqual(data, (reader.store.content_dir/ref["sha256"]).read_bytes())
                    self.assertEqual(ids, set(reader.store.list_local("network_outbox")))
                    arbiter.transport.blocked.remove(reader.key.public)
                    async with asyncio.timeout(8):
                        while reader.store.list_local("network_outbox"):
                            self.assertTrue(await reader.probe())
                    self.assertEqual(len(ids), len(arbiter.store.list_records("discussion")))
                    for key in ids:
                        confirmed = arbiter.store.operation(key)
                        self.assertEqual("committed", confirmed["receipt"]["status"])
                        self.assertEqual(author.store.operation(key)["command"], confirmed["command"])
                        self.assertEqual(confirmed, reader.store.operation(key))

    async def test_pending_sources_share_four_file_slots_while_new_notes_continue(self):
        names = [f"source-{i:02d}" for i in range(10)]
        async with self.partition(names) as (fixture, arbiter, sources, reader):
            for source in sources:
                key = "file-" + source.node_id
                await self.save_file(source, key, key.encode())
                self.assertEqual("saved_locally",(await fixture.write(source, key, "first-"+source.node_id))["status"])
            rpc = reader.rpc
            note_gate, file_gate = asyncio.Event(), asyncio.Event()
            opened, first_wave = set(), set()
            active_files = set()
            max_files = max_total = 0

            async def measure(peer, method, payload):
                nonlocal max_files, max_total
                if method == "draft_manifest":
                    max_total = max(max_total, len(reader._draft_workers))
                    if payload.get("draft_kind") == "notes" and not note_gate.is_set():
                        first_wave.add(peer)
                        if len(first_wave) == 8:
                            note_gate.set()
                        await note_gate.wait()
                if method == "content_chunk":
                    self.assertNotIn(peer, active_files)
                    opened.add(peer)
                    active_files.add(peer)
                    max_files = max(max_files, len(active_files))
                    try:
                        await file_gate.wait()
                        return await rpc(peer, method, payload)
                    finally:
                        active_files.remove(peer)
                return await rpc(peer, method, payload)

            with patch.object(reader, "rpc", measure):
                try:
                    await self.probe_until(reader, lambda: len(active_files) == 4 and
                                           len(reader._draft_file_offers) == len(names)-4)
                    before = set(opened)
                    self.assertEqual(4, len(before))
                    for source in sources:
                        key = "later-" + source.node_id
                        self.assertEqual("saved_locally", (await fixture.write(source, key, key))["status"])
                    await self.probe_until(reader, lambda: all(reader.store.operation("later-"+n) for n in names))
                    self.assertEqual(before, opened)
                    self.assertEqual({"first-"+n for n in names} | {"later-"+n for n in names},
                                     set(reader.store.list_local("network_outbox")))
                finally:
                    note_gate.set()
                    file_gate.set()
                # Already offered sources take their turns as slots free, without another heartbeat.
                async with asyncio.timeout(5):
                    while not all(reader.store.operation("file-"+n) for n in names):
                        await asyncio.sleep(.005)
            self.assertEqual(set(names), opened)
            self.assertEqual(4, max_files)
            self.assertEqual(8, max_total)
            self.assertFalse(reader._draft_file_offers)
            arbiter.transport.blocked.remove(reader.key.public)
            self.assertTrue(await reader.probe())
            self.assertEqual(30, len(arbiter.store.list_records("discussion")))
            self.assertFalse(reader.store.list_local("network_outbox"))

    async def test_source_that_already_settled_its_files_retracts_its_waiting_offer(self):
        async with self.partition([f"p{i}" for i in range(5)]) as (_, arbiter, sources, reader):
            for source in sources:
                await self.save_file(source, source.node_id, source.node_id.encode())
            release = asyncio.Event()
            requested = set()
            rpc = reader.rpc
            async def hold(peer, method, payload):
                if method == "draft_manifest" and payload.get("draft_kind") == "files":
                    requested.add(peer)
                if method == "content_chunk":
                    await release.wait()
                return await rpc(peer, method, payload)
            with patch.object(reader, "rpc", hold):
                try:
                    await self.probe_until(reader, lambda: len(requested)==4 and bool(reader._draft_file_offers))
                    pending, = reader._draft_file_offers
                    author = next(source for source in sources if source.node_id == pending)
                    arbiter.transport.blocked.remove(author.key.public)
                    self.assertTrue(await author.probe())
                    self.assertEqual("committed",author.store.operation_receipt(pending)["status"])
                    await self.probe_until(reader, lambda: pending not in reader._draft_file_offers)
                finally:
                    release.set()
                await self.probe_until(reader, lambda: len(reader.store.list_local("network_outbox"))==4)
                self.assertNotIn(pending, requested)
            arbiter.transport.blocked.remove(reader.key.public)
            self.assertTrue(await reader.probe())
            self.assertEqual(author.store.operation_receipt(pending),reader.store.operation_receipt(pending))

    async def test_explicit_probe_waits_for_its_queued_file_passes(self):
        async with self.partition([f"p{i}" for i in range(8)]) as (_, _, sources, reader):
            for source in sources:
                await self.save_file(source, source.node_id, source.node_id.encode())
            seen = []
            first, second = asyncio.Event(), asyncio.Event()
            rpc = reader.rpc
            async def hold(peer, method, payload):
                if method == "content_chunk":
                    seen.append(peer)
                    await (first if len(seen) <= 4 else second).wait()
                return await rpc(peer, method, payload)
            with patch.object(reader, "rpc", hold):
                probe = asyncio.create_task(reader.probe())
                try:
                    async with asyncio.timeout(3):
                        while len(seen) < 4 or len(reader._draft_file_offers) < 4:
                            await asyncio.sleep(.005)
                    first.set()
                    async with asyncio.timeout(3):
                        while len(seen) < 8:
                            await asyncio.sleep(.005)
                    self.assertFalse(probe.done())
                    self.assertEqual(4,len(reader.store.list_local("network_outbox")))
                finally:
                    first.set()
                    second.set()
                    await asyncio.wait_for(probe, 3)
            self.assertEqual({s.node_id for s in sources},set(reader.store.list_local("network_outbox")))

    async def test_reconnection_and_close_discard_queued_sources_before_old_readers_exit(self):
        for action in ("reconnect", "close"):
            with self.subTest(action=action):
                names = [f"source-{i}" for i in range(6)]
                async with self.partition(names) as (_, arbiter, sources, reader):
                    for source in sources:
                        await self.save_file(source, source.node_id, source.node_id.encode())
                    buffered, cancelled = set(), set()
                    release = asyncio.Event()
                    rpc = reader.rpc

                    async def pause_after_reply(peer, method, payload):
                        reply = await rpc(peer, method, payload)
                        if method == "content_chunk":
                            buffered.add(peer)
                            try:
                                await release.wait()
                            except asyncio.CancelledError:
                                cancelled.add(peer)
                                await release.wait()
                        return reply

                    with patch.object(reader, "rpc", pause_after_reply):
                        closing = None
                        try:
                            await self.probe_until(reader, lambda: len(buffered) == 4 and len(reader._draft_file_offers) == 2)
                            workers = [source.task for source in reader._draft_workers.values()]
                            if action == "reconnect":
                                arbiter.transport.blocked.remove(reader.key.public)
                                self.assertTrue(await reader.probe())
                            else:
                                closing = asyncio.create_task(reader.close())
                            async with asyncio.timeout(3):
                                while len(cancelled) < 4:
                                    await asyncio.sleep(.005)
                            self.assertFalse(reader._draft_file_offers)
                            self.assertEqual(buffered, cancelled)
                            self.assertFalse(reader.store.list_local("network_outbox"))
                            if closing is not None:
                                self.assertFalse(closing.done())
                                self.assertIsNotNone(reader._lock_fd)
                        finally:
                            release.set()
                            if closing is not None:
                                await closing
                        await asyncio.gather(*workers, return_exceptions=True)
                    self.assertFalse(reader._draft_workers)
                    self.assertFalse(reader._draft_inflight)
                    self.assertFalse(reader._draft_file_offers)
                    self.assertTrue(all(reader.store.operation(n) is None for n in names))
                    if action == "reconnect":
                        arbiter.transport.blocked.add(reader.key.public)
                        await self.probe_until(reader, lambda: all(reader.store.operation(n) for n in names))
                    else:
                        self.assertIsNone(reader._lock_fd)
