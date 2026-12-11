import asyncio
import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import test_network as fixtures
from cordate.errors import ResearchError
from cordate.network import MemoryTransport, NetworkNode
from cordate.state import SQLiteStore, StateService
from cordate.state.membership import certifying_view
from cordate.util import canonical_json, digest


class MembershipJournalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.NetworkTests()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)

    async def test_join_and_departure_recover_from_signed_changes_alone(self):
        f = self.fixture
        a = await f.add("a")
        before = a.committer.view()
        b = await f.add("b",a)
        join = a.committer.head()["certificate"]
        self.assertEqual(before,certifying_view(a.committer.view(),join))
        self.assertIn("add",join["candidate"]["body"]["command"]["command"])
        c = await f.add("c",a)
        prior = a.committer.view()
        b.transport.blocked.add(a.key.public)
        left = await c.leave()
        decision = a.committer.head()["certificate"]
        changed = decision["candidate"]["body"]["command"]["command"]
        self.assertNotIn("view",changed)
        self.assertEqual({"node_id":"c",**prior["members"]["c"]},changed["remove"])
        self.assertEqual(prior,certifying_view(a.committer.view(),decision))
        self.assertFalse(a.store.list_local("protocol_views"))

        # Crash after applying membership, before retiring its active marker.
        a.store.put_local("protocol","active",decision["candidate"])
        config,key,path = a.config,a.key,a.store.path
        await a.close()
        f.nodes.remove(a)
        a.store.close()
        f.stores.remove(a.store)
        store = SQLiteStore(path)
        f.stores.append(store)
        restarted = NetworkNode(config,store,StateService(config,store),key,MemoryTransport(key.public,f.registry),
                                heartbeat_interval=3600)
        f.nodes.append(restarted)
        await restarted.start()
        self.assertIsNone(store.get_local("protocol","active"))
        self.assertEqual(left,store.operation_receipt(left["operation_id"]))
        manifest = await restarted._checkpoint_manifest(exact=True)
        self.assertNotIn("view",manifest["body"])
        self.assertNotIn("certificate_view",manifest["body"])
        self.assertEqual(digest(restarted.committer.view()),manifest["body"]["view_digest"])
        b.transport.blocked.clear()
        await b._install_manifest("a",manifest)
        self.assertEqual(left,b.store.operation_receipt(left["operation_id"]))
        self.assertEqual(restarted._head_summary(),b._head_summary())
        self.assertFalse(b.store.list_local("protocol_views"))

    async def test_offline_member_replays_add_remove_and_reused_name_in_order(self):
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        b.transport.blocked.add(a.key.public)
        original = await f.add("c",a)
        departed = await original.leave()
        op = departed["operation_id"]
        f.nodes.remove(original)
        original.store.close()
        f.stores.remove(original.store)
        root = Path(f.tmp.name)/"c"
        root.rename(root.with_name("former-c"))
        current = await f.add("c",a)
        result = await f.write(a,"after replacement","replacement-write")
        b.transport.blocked.clear()
        with patch.object(b,"rpc",wraps=b.rpc) as rpc:
            self.assertTrue(await b.probe())
        methods = [call.args[1] for call in rpc.await_args_list]
        self.assertIn("decision_batch",methods)
        self.assertNotIn("checkpoint_manifest",methods)
        self.assertNotEqual(original.key.public,current.key.public)
        self.assertEqual(current.key.public,b.contacts["c"]["public_key"])
        self.assertEqual(departed,b.store.operation_receipt(op))
        self.assertEqual(result,b.store.operation_receipt("replacement-write"))
        self.assertEqual(a._head_summary(),b._head_summary())
        self.assertFalse(b.store.list_local("protocol_views"))

    async def test_stage_recognizes_recent_admissions_in_both_membership_formats(self):
        from cordate.state.membership import admission_endpoint
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        view = a.committer.view()
        body = a.committer.head()["certificate"]["candidate"]["body"]
        change = body["command"]["command"]
        legacy = {k:v for k,v in change.items() if k not in {"add","epoch"}}
        legacy["view"] = view
        for command in (change,legacy):
            epoch,name,entry = admission_endpoint(command)
            self.assertEqual((view["epoch"],"b",b.key.public),(epoch,name,entry["public_key"]))
        unrelated = copy.deepcopy(legacy)
        unrelated["joining"]["ready_proof"]["public_key"] = a.key.public
        self.assertIsNone(admission_endpoint(unrelated))
        path = Path(f.tmp.name)/"admission-checkpoint"
        a.store.export_checkpoint(path,network_boundary=True)
        for minimum,expected in ((view["epoch"]-1,[(view["epoch"],"b",b.key.public)]),(view["epoch"],[])):
            stage = SQLiteStore(Path(f.tmp.name)/f"admission-{minimum}.sqlite")
            try:
                stage.import_checkpoint(path,membership_after=minimum)
                rows = stage.db.execute("SELECT epoch,member,public FROM temp.checkpoint_admissions")
                self.assertEqual(expected,[tuple(row) for row in rows])
                self.assertEqual(a.store.operation(body["operation_id"]),stage.operation(body["operation_id"]))
            finally:
                stage.close()

    async def test_legacy_witness_kept_through_checkpoint_then_released(self):
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        c = await f.add("c",a)
        old = a.committer.view()
        new = copy.deepcopy(old)
        del new["members"]["c"]
        new["epoch"] += 1
        departure = c.key.envelope({"project_id":c.project_id,"node_id":"c","view_epoch":old["epoch"]})
        # This is the historical command format. Preserve its signature and receipt.
        b.transport.blocked.add(a.key.public)
        rc = await c.state.submit_control_change({"kind":"network_membership","view":new,"departure":departure},
                                                 operation_id="historical-leave")
        self.assertEqual("committed",rc["status"])
        for i in range(20):
            a.store.put_local("protocol_views",str(100+i),{"epoch":100+i,"members":{}})
        a.store.prune_membership_views()
        self.assertEqual(13,len(a.store.list_local("protocol_views")))
        for _ in range(3):
            a.store.prune_membership_views()
        self.assertEqual({str(old["epoch"]):old},a.store.list_local("protocol_views"))
        manifest = await a._checkpoint_manifest(exact=True)
        b.transport.blocked.clear()
        await b._install_manifest("a",manifest)
        self.assertEqual(old,b.store.get_local("protocol_views",str(old["epoch"])))
        self.assertEqual("committed",(await f.write(a,"next position","next"))["status"])
        self.assertTrue(await b.probe())
        for n in (a,b):
            self.assertFalse(n.store.list_local("protocol_views"))
            self.assertEqual(rc,n.store.operation_receipt("historical-leave"))
            self.assertEqual(a._head_summary(),n._head_summary())

    async def test_checkpoint_routes_change_without_rebuilding_or_overwriting_a_direct_announcement(self):
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        c = await f.add("c",a)
        await f.write(a, "one shared boundary", "shared-boundary")
        signed = await a._checkpoint_manifest(exact=True)
        old = {**b.transport.contact(), "addresses":["memory:first-move"]}
        newer = {**old, "addresses":["memory:second-move"]}
        with patch.object(b.transport,"contact",return_value=old):
            await b.rpc("a","status",{"summary_only":True})
        with patch.object(a.store,"export_checkpoint",side_effect=AssertionError("unnecessary rebuild")):
            self.assertEqual(signed,await a._checkpoint_manifest(exact=True))
        local = await b._checkpoint_manifest(exact=True)
        self.assertEqual(signed["body"]["sha256"],local["body"]["sha256"])
        await c._install_manifest("a",signed)
        self.assertEqual(old,c.contacts["b"])
        self.assertTrue(c.store.get_local("checkpoint_route_hints","b"))

        # Receive an authenticated announcement after the arbiter assembled its reply.
        rpc = c.rpc
        async def delayed_page(source,method,payload):
            reply = await rpc(source,method,payload)
            if method == "checkpoint_routes":
                with patch.object(b.transport,"contact",return_value=newer):
                    await b.rpc("c","status",{"summary_only":True})
            return reply
        with patch.object(c,"rpc",side_effect=delayed_page):
            await c._install_manifest("a",signed)
        self.assertEqual(newer,c.contacts["b"])
        self.assertEqual(newer,c.store.get_local("network_contacts","b"))
        self.assertIsNone(c.store.get_local("checkpoint_route_hints","b"))
        self.assertEqual(a._head_summary(),c._head_summary())
        # Once the known route fails, an alternate hint can be tried. A direct
        # announcement at that same address promotes it without a second change.
        c._unavailable.add("b")
        await c._install_manifest("a",signed)
        self.assertEqual(old,c.contacts["b"])
        with patch.object(b.transport,"contact",return_value=old):
            await b.rpc("c","status",{"summary_only":True})
        self.assertIsNone(c.store.get_local("checkpoint_route_hints","b"))

    async def test_direct_announcement_after_route_collection_wins_at_install_commit(self):
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        c = await f.add("c",a)
        before = {**b.transport.contact(),"addresses":["memory:offered"]}
        newest = {**before,"addresses":["memory:direct-at-handoff"]}
        with patch.object(b.transport,"contact",return_value=before):
            await b.rpc("a","status",{"summary_only":True})
        signed = await a._checkpoint_manifest(exact=True)
        collect = c._checkpoint_contacts
        async def announce_before_install(*args):
            collected = await collect(*args)
            self.assertEqual(before,collected[0]["b"])
            with patch.object(b.transport,"contact",return_value=newest):
                await b.rpc("c","status",{"summary_only":True})
            return collected
        with patch.object(c,"_checkpoint_contacts",announce_before_install):
            await c._install_manifest("a",signed)
        self.assertEqual(newest,c.contacts["b"])
        self.assertEqual(newest,c.store.get_local("network_contacts","b"))
        self.assertIsNone(c.store.get_local("checkpoint_route_hints","b"))

    async def test_an_authenticated_move_during_a_cold_route_scan_is_folded_into_the_first_page(self):
        import threading
        from cordate.network.route_pages import CheckpointRouteIndex
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        c = await f.add("c",a)
        def address(port):
            return {**b.transport.contact(),"addresses":[port]}
        first,second = address("memory:before"),address("memory:after")
        with patch.object(b.transport,"contact",return_value=first):
            await b.rpc("a","status",{"summary_only":True})
        signed = (await a._checkpoint_manifest(exact=True))["body"]
        request = {"sha256":signed["sha256"],"view_digest":signed["view_digest"],"after":"","sparse_routes":True}
        scanned = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        actual = CheckpointRouteIndex.build
        def pause(*args):
            result = actual(*args)
            loop.call_soon_threadsafe(scanned.set)
            if not release.wait(5):
                raise TimeoutError("Index worker was not released")
            return result
        with patch.object(CheckpointRouteIndex,"build",side_effect=pause) as builds:
            serving = asyncio.create_task(c.rpc("a","checkpoint_routes",request))
            try:
                await asyncio.wait_for(scanned.wait(),2)
                with patch.object(b.transport,"contact",return_value=second):
                    await b.rpc("a","status",{"summary_only":True})
            finally:
                release.set()
            response = await asyncio.wait_for(serving,4)
            self.assertEqual({"b":second},response["routes"])
            self.assertIsNot(response.get("partial_routes"),True)
            self.assertEqual(response,await c.rpc("a","checkpoint_routes",request))
            self.assertEqual(1,builds.call_count)

    async def test_membership_change_during_a_cold_route_scan_returns_only_still_confirmed_endpoints(self):
        import threading
        from cordate.network.route_pages import CheckpointRouteIndex
        f = self.fixture
        a = await f.add("a")
        reader = await f.add("reader",a)
        kept = await f.add("kept",a)
        left = await f.add("left",a)
        for member in (kept,left):
            alternate = {**member.transport.contact(),"addresses":["memory:moved-"+member.node_id]}
            with patch.object(member.transport,"contact",return_value=alternate):
                await member.rpc("a","status",{"summary_only":True})
        signed = (await a._checkpoint_manifest(exact=True))["body"]
        request = {"sha256":signed["sha256"],"view_digest":signed["view_digest"],"after":"","sparse_routes":True}
        scanned = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        build = CheckpointRouteIndex.build
        def pause(*args):
            result = build(*args)
            loop.call_soon_threadsafe(scanned.set)
            if not release.wait(5):
                raise TimeoutError("Directory scan was not released")
            return result
        with patch.object(CheckpointRouteIndex,"build",side_effect=pause) as builds:
            reply = asyncio.create_task(reader.rpc("a","checkpoint_routes",request))
            try:
                await asyncio.wait_for(scanned.wait(),2)
                self.assertEqual("committed",(await left.leave())["status"])
            finally:
                release.set()
            page = await asyncio.wait_for(reply,4)
        self.assertTrue(page["partial_routes"])
        self.assertEqual({"kept"},set(page["routes"]))
        self.assertEqual(1,builds.call_count)
        stable = await reader.rpc("a","checkpoint_routes",request)
        self.assertNotIn("partial_routes",stable)
        self.assertEqual(page["routes"],stable["routes"])

    async def test_mixed_checkpoint_readers_share_only_the_matching_format(self):
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        moved = {**b.transport.contact(),"addresses":["memory:legacy"]}
        with patch.object(b.transport,"contact",return_value=moved):
            await b.rpc("a","status",{"summary_only":True})
        await f.write(a,"receipt","legacy-and-current")
        async def request(modern):
            return await a._dispatch("b",b.key.public,"checkpoint_manifest",{
                "checkpoint_receipts_by_id":True, "checkpoint_route_pages":modern})
        with patch.object(a.store,"export_checkpoint",wraps=a.store.export_checkpoint) as builds:
            manifests = await asyncio.gather(*(request(flag) for flag in (True,False,False,True)))
        self.assertEqual(1,builds.call_count)
        current,inline = manifests[:2]
        self.assertEqual([current,inline,inline,current],manifests)
        self.assertTrue(current["body"]["route_pages"])
        self.assertNotIn("route_pages",inline["body"])
        def written_routes(manifest):
            path = a.store.content_dir / ("checkpoint-"+manifest["body"]["sha256"])
            rows = map(json.loads,path.read_text().splitlines())
            return {row["id"]:row["contact"] for row in rows if row.get("table")=="network_route"}
        self.assertEqual({},written_routes(current))
        self.assertEqual(moved,written_routes(inline)["b"])

    async def test_inline_checkpoint_uses_members_of_its_base_when_the_live_view_is_newer(self):
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        base = (await a._checkpoint_manifest(exact=True))["body"]
        c = await f.add("c",a)
        moved_b = {**b.transport.contact(),"addresses":["memory:moved-b"]}
        moved_c = {**c.transport.contact(),"addresses":["memory:moved-c"]}
        for peer,contact in ((b,moved_b),(c,moved_c)):
            with patch.object(peer.transport,"contact",return_value=contact):
                await peer.rpc("a","status",{"summary_only":True})
        with patch.object(a.store,"export_checkpoint",side_effect=AssertionError("unexpected shared state scan")):
            earlier = (await a._checkpoint_manifest(reuse_recent=True,inline_routes=True))["body"]
        self.assertEqual(base["head"],earlier["head"])
        def route_rows(manifest):
            path = a.store.content_dir/("checkpoint-"+manifest["sha256"])
            rows = (json.loads(line) for line in path.read_bytes().splitlines())
            return {row["id"]:row["contact"] for row in rows if row.get("table")=="network_route"}
        self.assertEqual({"b":moved_b},route_rows(earlier))
        latest = (await a._checkpoint_manifest(exact=True,inline_routes=True))["body"]
        self.assertEqual({"b":moved_b,"c":moved_c},route_rows(latest))
        reference = Path(f.tmp.name)/"whole-inline"
        expected = a.store.export_checkpoint(reference,network_boundary=True,include_routes=True)
        self.assertEqual(expected["sha256"],latest["sha256"])
        self.assertEqual(reference.read_bytes(),(a.store.content_dir/("checkpoint-"+latest["sha256"])).read_bytes())

    async def test_route_revision_tracks_committed_external_changes_and_reuses_irrelevant_updates(self):
        import sqlite3
        from contextlib import closing
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        moved = {**b.transport.contact(),"addresses":["memory:first"]}
        with patch.object(b.transport,"contact",return_value=moved):
            await b.rpc("a","status",{"summary_only":True})
        before = (await a._checkpoint_manifest(inline_routes=True))["body"]
        path = a.store.content_dir/("checkpoint-"+before["sha256"])
        initial_inode = path.stat().st_ino
        def saved_revision():
            return a.store.get_local("checkpoint_cache","contact_revision")
        token = saved_revision()
        latest = {**moved,"addresses":["memory:second"]}
        with closing(sqlite3.connect(a.store.path)) as other:
            def update(contact):
                other.execute("UPDATE local SET value=? WHERE namespace='network_contacts' AND key='b'",(canonical_json(contact),))
            update(latest)
            self.assertEqual(token,saved_revision())
            other.rollback()
            update(moved)
            other.commit()
            self.assertEqual(token,saved_revision())
            with patch.object(a.store,"export_checkpoint_routes",side_effect=AssertionError("unchanged route file")):
                self.assertEqual(before,(await a._checkpoint_manifest(inline_routes=True))["body"])
            other.execute("INSERT INTO local VALUES('network_contacts','not-a-member',?)",(canonical_json(latest),))
            other.commit()
            self.assertNotEqual(token,saved_revision())
            with patch.object(a.store,"export_checkpoint",side_effect=AssertionError("unexpected full export")):
                self.assertEqual(before,(await a._checkpoint_manifest(inline_routes=True))["body"])
                self.assertEqual(initial_inode,path.stat().st_ino)
                update(latest)
                other.commit()
                changed = (await a._checkpoint_manifest(inline_routes=True))["body"]
        self.assertNotEqual(before["sha256"],changed["sha256"])
        self.assertEqual(before["head"],changed["head"])

    async def test_replaced_base_is_verified_and_rebuilt_before_signing_inline_bytes(self):
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        moved = {**b.transport.contact(),"addresses":["memory:moved"]}
        with patch.object(b.transport,"contact",return_value=moved):
            await b.rpc("a","status",{"summary_only":True})
        clean = (await a._checkpoint_manifest())["body"]
        derive = a.store.export_checkpoint_routes
        calls = []
        def corrupt_once(source,*args,**kwargs):
            if not calls:
                with source.open("r+b") as file:
                    file.write(b"!")
            calls.append(source)
            return derive(source,*args,**kwargs)
        with patch.object(a.store,"export_checkpoint_routes",side_effect=corrupt_once), patch.object(
                a.store,"export_checkpoint",wraps=a.store.export_checkpoint) as exports:
            actual = (await a._checkpoint_manifest(inline_routes=True))["body"]
        self.assertEqual(1,exports.call_count)
        self.assertEqual(2,len(calls))
        self.assertEqual(clean["sha256"],digest(calls[0].read_bytes()))
        reference = Path(f.tmp.name)/"direct"
        expected = a.store.export_checkpoint(reference,network_boundary=True,include_routes=True)
        self.assertEqual(expected["sha256"],actual["sha256"])
        self.assertEqual([],list(a.store.content_dir.glob("checkpoint-stage_*")))

    async def test_valid_inline_file_can_be_served_after_the_base_file_is_reclaimed(self):
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        moved = {**b.transport.contact(),"addresses":["memory:alternate"]}
        with patch.object(b.transport,"contact",return_value=moved):
            await b.rpc("a","status",{"summary_only":True})
        base = (await a._checkpoint_manifest())["body"]
        original = await a._checkpoint_manifest(inline_routes=True)
        self.assertNotEqual(base["sha256"],original["body"]["sha256"])
        (a.store.content_dir/("checkpoint-"+base["sha256"])).unlink()
        a.store.delete_local("checkpoints",base["sha256"])
        with patch.object(a.store,"export_checkpoint",side_effect=AssertionError("inline file already exists")):
            self.assertEqual(original,await a._checkpoint_manifest(exact=True,inline_routes=True))

    async def test_route_page_outage_preserves_verified_recovery_and_pending_routes(self):
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        a.transport.blocked.add(b.key.public)
        receipt = await f.write(a,"recover over a confirmed address","recover-route-outage")
        a.transport.blocked.clear()
        signed = await a._checkpoint_manifest(exact=True)
        contacts = dict(b.contacts)
        original = b.rpc
        async def unavailable_route_page(source,method,payload):
            if method == "checkpoint_routes":
                raise ResearchError("peer_unreachable","Route update interrupted")
            return await original(source,method,payload)
        with patch.object(b,"rpc",side_effect=unavailable_route_page):
            await b._install_manifest("a",signed)
        self.assertEqual(contacts,b.contacts)
        self.assertEqual(a._head_summary(),b._head_summary())
        self.assertEqual(receipt,b.store.operation_receipt("recover-route-outage"))

    async def test_checkpoint_routes_page_sparse_history_and_yield_large_contacts_separately(self):
        a = await self.fixture.add("a")
        view = a.committer.view()
        expected = {}
        with a.store.transaction():
            for index in range(290):
                member = f"lab-{index:04}"
                contact = {"public_key":member,"addresses":["old"]}
                current = {**contact,"addresses":["x"*(600000 if index in (0,1) else 1)]}
                if index in (0,1,170,289):
                    view["members"][member] = {"public_key":member,"contact":contact}
                    expected[member] = current
                a.store.put_local("network_contacts",member,current)
            a.store.put_shared("network_view",view)
        after, seen, pages = "", {}, []
        while True:
            reply = await a.rpc("a","checkpoint_routes",{"view_digest":a.membership_snapshot().digest,"after":after})
            routes = reply["routes"]
            self.assertFalse(seen.keys() & routes.keys())
            self.assertLess(len(canonical_json(reply).encode()),1024*1024)
            seen.update(routes)
            pages.append(set(routes))
            if reply["next"] is None:
                break
            self.assertGreater(reply["next"],after)
            after = reply["next"]
        self.assertEqual(expected,{k:v for k,v in seen.items() if k.startswith("lab-")})
        self.assertEqual(2,len(pages))
        self.assertEqual({"routes":{},"next":None},await a.rpc("a","checkpoint_routes",{"view_digest":"earlier","after":""}))

    async def test_checkpoint_uses_bounded_member_rows_and_preserves_routes(self):
        f = self.fixture
        a = await f.add("a")
        b = await f.add("b",a)
        view = a.committer.view()
        view["epoch"] += 1
        for i in range(200):
            name = f"lab-{i}"
            key = digest(name)
            view["members"][name] = {"public_key":key,"contact":{"public_key":key,"endpoint_id":key,
                                             "addresses":["127.0.0.1:1"],"relay_url":None}}
        a.store.put_shared("network_view",view)
        a.transport.blocked.add(b.key.public)
        await f.write(a,"checkpoint boundary","bounded")
        contact = {**view["members"]["lab-42"]["contact"],"addresses":["127.0.0.1:2"]}
        a._remember_contact("lab-42",contact)
        root = Path(f.tmp.name)
        file = root/"members.ndjson"
        manifest = a.store.export_checkpoint(file,max_row_bytes=16384,network_boundary=True)
        self.assertGreater(len(canonical_json(view)), 16384)
        self.assertLess(len(canonical_json(manifest)),1000)
        rows = file.read_text().splitlines()
        self.assertTrue(all(len(row.encode()) < 16384 for row in rows))
        stage = SQLiteStore(root/"members.sqlite")
        self.addCleanup(stage.close)
        stage.import_checkpoint(file,max_row_bytes=16384)
        self.assertEqual(view,stage.get_shared("network_view"))
        self.assertEqual(contact,stage.get_local("checkpoint_routes","lab-42"))
        self.assertEqual(a.store.shared_digest(),stage.shared_digest())

        first = next(i for i,v in enumerate(rows) if json.loads(v).get("table")=="member")
        rows[first+1] = rows[first]
        file.write_text("\n".join(rows)+"\n")
        invalid = SQLiteStore(root/"invalid.sqlite")
        self.addCleanup(invalid.close)
        with self.assertRaises(ResearchError):
            invalid.import_checkpoint(file,max_row_bytes=16384)
        self.assertIsNone(invalid.get_shared("network_view"))

        # Use the normal install path with a new snapshot after the route changed.
        a.transport.blocked.clear()
        await b._install_manifest("a",await a._checkpoint_manifest(exact=True))
        self.assertEqual(contact,b.contacts["lab-42"])
        # A restart reconstructs confirmed routes from the shared directory.
        # It does not copy every default endpoint into local SQLite rows.
        b.contacts = b.store.list_local("network_contacts")
        with patch.object(b.store,"put_local",wraps=b.store.put_local) as writes:
            b._load_contacts(b.membership_snapshot().view)
        self.assertFalse(any(call.args[0] == "network_contacts" for call in writes.call_args_list))
        self.assertEqual(contact,b.contacts["lab-42"])
        self.assertEqual(a._head_summary(),b._head_summary())
