"""Member selection and progress when a partial record edit inherits the original attachment."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_network as fixtures
from test_attachment_corrections import correction, operator
from test_content_access import access_rows
from cordate.network.node import CHUNK
from cordate.network import MemoryTransport, NetworkNode
from cordate.state import SQLiteStore, StateService
from cordate.util import digest


class InheritedAttachmentRouteTests(unittest.IsolatedAsyncioTestCase):
    def test_bounded_local_repair_hints_survive_reopen_and_rollback(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"state.sqlite"
            store = SQLiteStore(path)
            try:
                original = store.shared_digest()
                with store.transaction():
                    for i in range(4096):
                        store.record_attachment_repair(f"{i:064x}","first")
                    store.record_attachment_repair(f"{0:064x}","second")
                    store.record_attachment_repair(f"{4096:064x}","new")
                with self.assertRaises(RuntimeError), store.transaction():
                    store.record_attachment_repair(f"{0:064x}",None)
                    raise RuntimeError("rollback")
            finally:
                store.close()
            store = SQLiteStore(path)
            try:
                self.assertEqual(original,store.shared_digest())
                self.assertEqual("second",store.attachment_repair_after(f"{0:064x}"))
                self.assertIsNone(store.attachment_repair_after(f"{1:064x}"))
                self.assertEqual(4096,store.db.execute("SELECT count(*) FROM attachment_repair_routes").fetchone()[0])
            finally:
                store.close()

    @asynccontextmanager
    async def copies(self, mode, member_count, data):
        fixture = fixtures.NetworkTests()
        await fixture.asyncSetUp()
        try:
            a = await fixture.add("a", mode=mode)
            members = {name:await fixture.add(name, a, mode=mode) for name in "bcdef"[:member_count]}
            author = operator("a", "uploader")
            ref = a.state.import_content(data, "application/octet-stream", author)
            original = await a.state.call("append", {"material":"discussion", "entry":{
                "domain":{"contribution":"original"}, "content_ref":ref}}, author, "initial")
            original_id, = original["result"]["record_ids"]
            self.assertTrue(all((node.store.content_dir/ref["sha256"]).read_bytes() == data for node in members.values()))
            (a.store.content_dir/ref["sha256"]).unlink()
            yield a, members, ref, original_id
        finally:
            await fixture.asyncTearDown()

    def assert_correction(self, nodes, grants, rid, ref, data, receipt):
        self.assertEqual("committed", receipt["status"])
        successor, = receipt["result"]["record_ids"]
        for node in nodes:
            self.assertEqual(receipt, node.store.operation_receipt("edit"))
            self.assertEqual(ref, node.store.get_record("discussion", successor)["content_ref"])
            self.assertEqual(successor, node.store.get_record("discussion", rid)["replaced_by"]["id"])
            self.assertEqual(2, len(node.store.list_records("discussion")))
            self.assertEqual(data, (node.store.content_dir/ref["sha256"]).read_bytes())
            self.assertEqual(grants[node.node_id], access_rows(node.store))

    async def test_reopened_arbiter_continues_the_original_edit_at_other_members(self):
        data = b"measurement preserved by another member"
        async with self.copies("centralized",4,data) as (old, members, ref, rid):
            op = correction(rid,"after reopening")
            author = operator("a","editor")
            sha = ref["sha256"]
            first = await old._replica_routes("a","a",sha,arbiter_repair=True)
            for member,_ in first:
                (members[member].store.content_dir/sha).unlink()
            self.assertEqual("unknown",(await old.state.call("replace",op,author,"edit"))["status"])
            command = old.store.operation("edit")["command"]
            head = old._head_summary()
            await old.close()
            store = SQLiteStore(old.store.path)
            node = NetworkNode(old.config,store,StateService(old.config,store),old.key,
                               MemoryTransport(old.key.public,old.transport.registry),heartbeat_interval=3600)
            try:
                await node.start()
                self.assertEqual(head,node._head_summary())
                self.assertEqual(first[-1][0],store.attachment_repair_after(sha))
                with patch.object(node,"rpc_contact",wraps=node.rpc_contact) as reads:
                    receipt = await node.state.call("replace",op,author,"edit")
                repair = [r.args[0] for r in reads.await_args_list if r.args[2] == "content_chunk"]
                self.assertEqual(1,len(repair))
                self.assertNotIn(repair[0],dict(first))
                self.assertEqual("committed",receipt["status"])
                self.assertEqual(command,store.operation("edit")["command"])
                self.assertIsNone(old.store.attachment_repair_after(sha))
                self.assertTrue(all(n.store.operation_receipt("edit")==receipt for n in members.values()))
            finally:
                await node.close()
                store.close()

    async def test_fast_direct_editor_does_not_scan_the_alternate_directory(self):
        async with self.copies("decentralized",4,b"fast preferred copy") as (a,members,_,rid):
            with patch.object(a,"_replica_routes",side_effect=AssertionError("unnecessary alternate search")):
                receipt = await members["b"].state.call("replace",correction(rid,"new text"),operator("b","editor"),"edit")
            self.assertEqual("committed",receipt["status"])

    async def test_replica_switches_to_arbiter_at_next_chunk_when_mode_changes(self):
        data = b"r"*(CHUNK+11)
        async with self.copies("decentralized",2,data) as (a,members,ref,_):
            b = members["b"]
            sha = ref["sha256"]
            # The fixture removed the arbiter's file. Restore it, then exercise the replica's repair.
            a.state.import_content(data,"application/octet-stream",operator("a","uploader"))
            destination = b.store.content_dir/sha
            destination.unlink()
            reads = []
            rpc = b.rpc_contact
            async def change(member, contact, method, payload):
                result = await rpc(member,contact,method,payload)
                if method == "content_chunk":
                    reads.append((member,payload["offset"]))
                    b.mode = "centralized"
                return result
            with patch.object(b,"rpc_contact",change):
                await b._restore_shared_attachment("c",ref,destination)
            self.assertEqual([("c",0),("a",CHUNK)],reads)
            self.assertEqual(data,destination.read_bytes())

    async def test_same_operation_retries_new_members_after_two_missing_files_in_both_modes(self):
        for mode in ("centralized", "decentralized"):
            with self.subTest(mode=mode):
                data = b"shared measurements"
                async with self.copies(mode, 4, data) as (a, members, ref, rid):
                    nodes = [a, *members.values()]
                    grants = {n.node_id:access_rows(n.store) for n in nodes}
                    actor, edit = operator("a", "editor"), correction(rid, "amended measurement")
                    wire, attempted, first_pass = a.rpc_contact, [], True

                    async def missing_first_pair(peer, contact, method, payload):
                        if method == "content_chunk":
                            if first_pass and peer not in attempted and len(set(attempted)) < 2:
                                (members[peer].store.content_dir/ref["sha256"]).unlink()
                            attempted.append(peer)
                        return await wire(peer, contact, method, payload)

                    with patch.object(a, "rpc_contact", missing_first_pair):
                        initial_head = a._head_summary()
                        pending = await a.state.call("replace", edit, actor, "edit")
                        self.assertEqual(("unknown","content_not_ready"), (pending["status"],pending["error"]["code"]))
                        self.assertEqual(2, len(set(attempted)))
                        self.assertIsNone(a.store.operation_receipt("edit"))
                        self.assertEqual(initial_head, a._head_summary())
                        missing = set(attempted)
                        attempted.clear()
                        first_pass = False
                        completed = await a.state.call("replace", edit, actor, "edit")
                        self.assertEqual("committed", completed["status"], attempted)
                        self.assertLessEqual(len(set(attempted)), 2)
                        self.assertTrue(set(attempted) - missing)
                        before = list(attempted)
                        self.assertEqual(completed, await a.state.call("replace", edit, actor, "edit"))
                        self.assertEqual(before, attempted)
                    self.assert_correction(nodes, grants, rid, ref, data, completed)

    async def test_slow_member_after_first_chunk_yields_to_another_without_restarting_file(self):
        data = b"a" * CHUNK + b"b" * CHUNK + b"tail"
        async with self.copies("decentralized", 2, data) as (a, members, ref, rid):
            nodes = [a, *members.values()]
            grants = {n.node_id:access_rows(n.store) for n in nodes}
            wire, reads = a.rpc_contact, []
            stalled, release = asyncio.Event(), asyncio.Event()
            actor, edit = operator("a", "editor"), correction(rid, "corrected result")

            async def stall_second_chunk(peer, contact, method, payload):
                if method == "content_chunk":
                    offset = payload["offset"]
                    reads.append((peer, offset))
                    if peer == reads[0][0] and offset == CHUNK:
                        prefix = a.store.content_dir/("download-"+ref["sha256"])
                        self.assertEqual(CHUNK, prefix.stat().st_size)
                        stalled.set()
                        await release.wait()
                return await wire(peer, contact, method, payload)

            with patch.object(a, "rpc_contact", stall_second_chunk), patch.object(a, "_heartbeat_interval", .05):
                task = asyncio.create_task(a.state.call("replace", edit, actor, "edit"))
                try:
                    await asyncio.wait_for(stalled.wait(), 2)
                    done, _ = await asyncio.wait((task,), timeout=2)
                    self.assertTrue(done, "A healthy copy should complete the edit while the first remains stalled")
                finally:
                    release.set()
                    receipt = await asyncio.wait_for(task, 3)
                self.assertEqual("committed", receipt["status"])
                first = reads[0][0]
                other, = members.keys() - {first}
                self.assertEqual([(first, 0), (first, CHUNK), (other, CHUNK), (other, 2*CHUNK)], reads)
                self.assertEqual(receipt, await a.state.call("replace", edit, actor, "edit"))
                self.assertEqual(4, len(reads))
            self.assert_correction(nodes, grants, rid, ref, data, receipt)

    async def test_slow_usable_sources_still_complete_the_original_edit(self):
        for count in (1, 2):
            with self.subTest(available_sources=count):
                data = b"delayed measurement"
                async with self.copies("centralized", count, data) as (a, members, ref, rid):
                    nodes = [a, *members.values()]
                    grants = {n.node_id:access_rows(n.store) for n in nodes}
                    wire, seen = a.rpc_contact, set()
                    started, release = asyncio.Event(), asyncio.Event()

                    async def delayed(peer, contact, method, payload):
                        if method == "content_chunk":
                            seen.add(peer)
                            started.set()
                            await release.wait()
                        return await wire(peer, contact, method, payload)

                    with patch.object(a,"rpc_contact",delayed), patch.object(a,"_heartbeat_interval",.04):
                        edit = correction(rid,"slow but intact")
                        task = asyncio.create_task(a.state.call("replace",edit,operator("a","editor"),"edit"))
                        try:
                            await asyncio.wait_for(started.wait(), 2)
                            if count > 1:
                                async with asyncio.timeout(2):
                                    while len(seen) < count:
                                        await asyncio.sleep(.005)
                            # Both the initial and any additional source remain slow beyond one heartbeat.
                            await asyncio.sleep(.12)
                            self.assertFalse(task.done())
                        finally:
                            release.set()
                            result = await asyncio.wait_for(task, 3)
                    self.assertEqual(set(members), seen)
                    self.assert_correction(nodes, grants, rid, ref, data, result)

    async def test_bad_first_block_with_valid_block_digest_requires_a_whole_verified_copy(self):
        data = b"a"*CHUNK + b"b"*CHUNK + b"tail"
        bad_block = b"z"*CHUNK
        async with self.copies("decentralized", 2, data) as (a, members, ref, rid):
            nodes = [a, *members.values()]
            grants = {n.node_id:access_rows(n.store) for n in nodes}
            destination = a.store.content_dir/ref["sha256"]
            wire, reads = a.rpc_contact, []
            release = asyncio.Event()
            actor, edit = operator("a","editor"), correction(rid,"verified again")

            async def mixed_sources(peer, contact, method, payload):
                if method != "content_chunk":
                    return await wire(peer, contact, method, payload)
                offset = payload["offset"]
                if not reads:
                    # This member signs a correct checksum for the damaged bytes present on its disk.
                    with (members[peer].store.content_dir/ref["sha256"]).open("r+b") as corrupt:
                        corrupt.write(bad_block)
                reads.append((peer,offset))
                first = reads[0][0]
                if peer == first and offset == CHUNK:
                    await release.wait()
                if peer != first and offset == 0:
                    self.assertFalse(destination.exists())
                    self.assertIsNone(a.store.operation_receipt("edit"))
                result = await wire(peer, contact, method, payload)
                if peer == first and offset == 0:
                    self.assertEqual(digest(bad_block),result["sha256"])
                return result

            with patch.object(a,"rpc_contact",mixed_sources), patch.object(a,"_heartbeat_interval",.05):
                task = asyncio.create_task(a.state.call("replace",edit,actor,"edit"))
                try:
                    done, _ = await asyncio.wait((task,),timeout=3)
                    self.assertTrue(done, "Repair must finish using the intact member")
                finally:
                    release.set()
                    receipt = await asyncio.wait_for(task,3)
                first = reads[0][0]
                other, = members.keys() - {first}
                # The tail arrives before the mixed file fails verification, then the intact copy starts at zero.
                self.assertEqual([CHUNK,2*CHUNK,0,CHUNK,2*CHUNK],[offset for name,offset in reads if name == other])
                count = len(reads)
                self.assertEqual(receipt, await a.state.call("replace",edit,actor,"edit"))
                self.assertEqual(count,len(reads))
            self.assert_correction(nodes,grants,rid,ref,data,receipt)

    async def test_cancel_collects_both_inflight_reads_and_retry_keeps_the_verified_prefix(self):
        data = b"p"*CHUNK + b"q"*CHUNK + b"tail"
        async with self.copies("centralized", 2, data) as (a, members, ref, rid):
            nodes = [a, *members.values()]
            grants = {n.node_id:access_rows(n.store) for n in nodes}
            both, cancelling, gate, cleanup = (asyncio.Event() for _ in range(4))
            wire, active, stopped, reads = a.rpc_contact, set(), set(), []
            actor, edit = operator("a","editor"), correction(rid,"resumed original")

            async def hold(peer, contact, method, payload):
                if method == "content_chunk":
                    reads.append(payload["offset"])
                    if payload["offset"] == CHUNK and not gate.is_set():
                        active.add(peer)
                        if len(active) == 2:
                            both.set()
                        try:
                            await gate.wait()
                        except asyncio.CancelledError:
                            stopped.add(peer)
                            if len(stopped) == 2:
                                cancelling.set()
                            await cleanup.wait()
                            raise
                        finally:
                            active.remove(peer)
                return await wire(peer, contact, method, payload)

            with patch.object(a,"rpc_contact",hold), patch.object(a,"_heartbeat_interval",.05):
                task = asyncio.create_task(a.state.call("replace",edit,actor,"edit"))
                try:
                    await asyncio.wait_for(both.wait(),2)
                    task.cancel()
                    await asyncio.wait_for(cancelling.wait(),2)
                    self.assertFalse(task.done())
                finally:
                    cleanup.set()
                    gate.set()
                    result, = await asyncio.gather(task,return_exceptions=True)
                self.assertIsInstance(result,asyncio.CancelledError)
                self.assertEqual(set(members),stopped)
                self.assertFalse(active)
                self.assertFalse((a.store.content_dir/ref["sha256"]).exists())
                prefix = a.store.content_dir/("download-"+ref["sha256"])
                self.assertEqual(data[:CHUNK],prefix.read_bytes())
                for node in nodes:
                    self.assertIsNone(node.store.operation_receipt("edit"))
                    self.assertEqual(1,len(node.store.list_records("discussion")))
                    self.assertEqual(grants[node.node_id],access_rows(node.store))
                reads.clear()
                receipt = await a.state.call("replace",edit,actor,"edit")
                self.assertEqual([CHUNK,2*CHUNK],reads)
                self.assertFalse(prefix.exists())
                self.assertEqual(receipt,await a.state.call("replace",edit,actor,"edit"))
                self.assertEqual([CHUNK,2*CHUNK],reads)
            self.assert_correction(nodes,grants,rid,ref,data,receipt)
