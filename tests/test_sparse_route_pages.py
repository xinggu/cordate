"""A checkpoint reader needs reachable hints for the identities in its signed directory."""
import asyncio
from contextlib import closing, contextmanager
import sqlite3
import threading
import unittest
from unittest.mock import patch

import cordate.network.node as network
import test_journal_attachment_recovery as assembled
import test_network as fixtures
from cordate.errors import ResearchError
from cordate.network import MemoryTransport, NetworkNode, SigningKey
from cordate.network.protocol import PROTOCOL
from cordate.network.security import verify
from cordate.util import canonical_json, digest
from test_publication_stage_io import WorkGate


class SparseRoutePageTests(unittest.IsolatedAsyncioTestCase):
    project = assembled.JournalAttachmentRecoveryTests.project

    async def announce(self, member, recipient, address):
        contact = {**member.network.transport.contact(),"addresses":[address]}
        with patch.object(member.network.transport,"contact",return_value=contact):
            reply = await member.network.rpc(recipient.config.node_id,"status",{"probe":True,"challenge":"signed-address"})
        self.assertEqual("signed-address",reply["challenge"])
        self.assertEqual(contact,recipient.network.contacts[member.config.node_id])
        return contact

    def external_contact(self, store, name, contact):
        with closing(sqlite3.connect(store.path)) as db:
            with db:
                db.execute("INSERT INTO local(namespace,key,value) VALUES('network_contacts',?,?) "
                           "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",(name,canonical_json(contact)))

    @contextmanager
    def paused_index_snapshot(self, store):
        from cordate.network.route_pages import CheckpointRouteIndex
        build, reader = CheckpointRouteIndex.build,store._checkpoint_reader
        gate, exited = WorkGate(),threading.Event()
        thread = threading.local()
        def indexing(*args,**kwargs):
            thread.indexing = True
            try:
                return build(*args,**kwargs)
            finally:
                thread.indexing = False
        @contextmanager
        def holding_reader(*args,**kwargs):
            with reader(*args,**kwargs) as db:
                yield db
                if getattr(thread,"indexing",False):
                    # The real builder has already read the contacts in this transaction.
                    gate.hold()
                    self.assertEqual(1,db.execute("SELECT 1").fetchone()[0])
            if getattr(thread,"indexing",False):
                exited.set()
        with patch.object(CheckpointRouteIndex,"build",staticmethod(indexing)),patch.object(store,"_checkpoint_reader",holding_reader):
            yield gate,exited

    async def test_only_changed_routes_cross_the_signed_rpc_despite_history_and_default_contacts(self):
        f = fixtures.NetworkTests()
        await f.asyncSetUp()
        self.addAsyncCleanup(f.asyncTearDown)
        a = await f.add("a",mode="centralized")
        b = await f.add("b",a,mode="centralized")
        # Two real endpoints exercise transport and checkpoint installation. The large directory
        # and the historical rows model a long-lived deployment without starting hundreds of nodes.
        view = a.committer.view()
        view["epoch"] += 1
        expected, changed = {}, {}
        with a.store.transaction():
            for i in range(768):
                name = f"lab-{i:04d}"
                key = digest(name)
                contact = {"public_key":key,"endpoint_id":key,"addresses":["memory:admission"],"relay_url":None}
                view["members"][name] = {"public_key":key,"contact":contact}
                latest = contact
                if i in (2,301,764):
                    latest = changed[name] = {**contact,"addresses":[f"memory:current-{i}"]}
                expected[name] = latest
                a.store.put_local("network_contacts",name,latest)
            for i in range(768):
                name = f"former-{i:04d}"
                a.store.put_local("network_contacts",name,{"public_key":digest(name),"addresses":["memory:left"]})
            a.store.put_shared("network_view",view)
        with patch.object(a,"replicate"):
            receipt = await f.write(a,"Bind the synthetic directory to a signed state boundary","scale-boundary")
        self.assertEqual("committed",receipt["status"])
        checkpoint = await a._checkpoint_manifest(exact=True)
        rpc, pages = b.rpc, []
        async def record(peer,method,request):
            result = await rpc(peer,method,request)
            if method == "checkpoint_routes":
                pages.append((dict(request),result))
            return result
        with patch.object(b,"rpc",record):
            await b._install_manifest("a",checkpoint)
        self.assertTrue(pages)
        self.assertLessEqual(len(pages),2,[len(page["routes"]) for _,page in pages])
        transmitted = {}
        for request,page in pages:
            self.assertIs(request.get("sparse_routes"),True)
            self.assertIs(page.get("sparse_routes"),True)
            self.assertTrue(page.get("route_revision"))
            self.assertFalse(transmitted.keys() & page["routes"].keys())
            transmitted.update(page["routes"])
        self.assertEqual(changed,transmitted)
        self.assertEqual(expected,{name:b.contacts[name] for name in expected})
        self.assertFalse(any(name.startswith("former-") for name in b.contacts))
        self.assertEqual(receipt,b.store.operation_receipt("scale-boundary"))
        self.assertEqual(a._head_summary(),b._head_summary())
        # A local row left behind by the previous owner of an otherwise valid ID is not an observed default.
        self.external_contact(a.store,"lab-0007",{"public_key":digest("previous-key"),"addresses":["memory:stale-key"]})
        old_pages = []
        async def old_reader(peer,method,request):
            if method=="checkpoint_routes":
                request = {key:value for key,value in request.items() if key!="sparse_routes"}
            result = await rpc(peer,method,request)
            if method=="checkpoint_routes":
                old_pages.append(result)
            return result
        with patch.object(b,"rpc",old_reader):
            await b._install_manifest("a",checkpoint)
        live = a.membership_snapshot().view["members"]
        observable = {name:contact for name,contact in a.store.list_local("network_contacts").items()
                      if name in live and contact["public_key"]==live[name]["public_key"]}
        old_wire = {}
        for page in old_pages:
            self.assertEqual({"routes","next"},page.keys())
            self.assertTrue(page["routes"],"Stale rows must not consume a legacy reader's page")
            self.assertFalse(old_wire.keys() & page["routes"].keys())
            old_wire.update(page["routes"])
        self.assertEqual(observable,old_wire)
        self.assertNotIn("lab-0007",old_wire)
        self.assertEqual(expected["lab-0006"],old_wire["lab-0006"])
        self.assertEqual((len(observable)+network.DIRECTORY_PAGE_MEMBERS-1)//network.DIRECTORY_PAGE_MEMBERS,len(old_pages))
        self.assertEqual(expected,{name:b.contacts[name] for name in expected})

    async def test_complete_sparse_result_restores_an_earlier_hint_but_keeps_a_usable_direct_observation(self):
        async with self.project("centralized") as (a,join):
            b,d,c = [await join(name) for name in ("b","d","c")]
            default_b = b.network.transport.contact()
            prior_b = await self.announce(b,a,"memory:b-earlier-hint")
            prior_d = await self.announce(d,a,"memory:d-earlier-hint")
            signed = await a.network._checkpoint_manifest(exact=True)
            await c.network._install_manifest("a",signed)
            for name,hint in (("b",prior_b),("d",prior_d)):
                self.assertEqual(hint,c.network.contacts[name])
                self.assertTrue(c.store.get_local("checkpoint_route_hints",name))
            for node in (b,d):
                await node.network.rpc("a","status",{"summary_only":True})
                self.assertEqual(node.network.transport.contact(),a.network.contacts[node.config.node_id])
            pages, direct = [], []
            rpc = c.network.rpc
            async def during_page(peer,method,request):
                result = await rpc(peer,method,request)
                if method=="checkpoint_routes":
                    pages.append(result)
                    if not direct:
                        direct.append(await self.announce(d,c,"memory:d-later-direct"))
                return result
            with patch.object(c.network,"rpc",during_page):
                await c.network._install_manifest("a",signed)
            self.assertTrue(pages)
            self.assertTrue(all(page.get("sparse_routes") is True for page in pages))
            self.assertTrue(all("b" not in page["routes"] for page in pages))
            self.assertEqual(default_b,c.network.contacts["b"])
            self.assertIn(c.store.get_local("network_contacts","b"),(None,default_b))
            self.assertEqual(direct[0],c.network.contacts["d"])
            self.assertEqual(direct[0],c.store.get_local("network_contacts","d"))
            self.assertIsNone(c.store.get_local("checkpoint_route_hints","d"))
            self.assertEqual(a.network._head_summary(),c.network._head_summary())
            await c.close()
            reopened = await join("c")
            self.assertEqual(default_b,reopened.network.contacts["b"])
            self.assertEqual(direct[0],reopened.network.contacts["d"])
            self.assertIsNone(reopened.store.get_local("checkpoint_route_hints","d"))

    async def test_older_view_gets_updates_only_for_identities_still_in_both_directories(self):
        async with self.project("centralized") as (a,join):
            stable,departing,reused,b = [await join(n) for n in ("stable","departing","reused","b")]
            former_key = reused.network.key.public
            await self.announce(departing,a,"memory:former-address")
            prior = await self.announce(stable,a,"memory:stable-before-membership-change")
            signed = await a.network._checkpoint_manifest(exact=True)
            old_view = signed["body"]["view_digest"]
            await b.network._install_manifest("a",signed)
            self.assertEqual(prior,b.network.contacts["stable"])
            a.network.transport.blocked.add(b.network.key.public)
            try:
                for node in (departing,reused):
                    self.assertEqual("committed",(await node.network.leave())["status"])
                    await node.close()
                root = reused.root
                root.rename(root.with_name("departed-owner"))
                invite = root.parent/"join-reused.json"
                invite.rename(invite.with_name("departed-invitation.json"))
                replacement = await join("reused")
                new = await join("added")
                self.assertNotEqual(former_key,replacement.network.key.public)
                latest = await self.announce(stable,a,"memory:stable-after-membership-change")
                await self.announce(replacement,a,"memory:replacement-only")
                await self.announce(new,a,"memory:new-identity-only")
            finally:
                a.network.transport.blocked.remove(b.network.key.public)
            self.assertNotEqual(old_view,a.network.membership_snapshot().digest)
            self.assertEqual(old_view,b.network.membership_snapshot().digest)
            pages = []
            rpc, dispatch = b.network.rpc,a.network._dispatch
            old_replies = []
            async def legacy_source(sender,public,method,payload):
                if method=="checkpoint_routes":
                    # The old responder observed in the released package returns this unmarked,
                    # empty page for any digest different from its current directory.
                    self.assertNotEqual(payload["view_digest"],a.network.membership_snapshot().digest)
                    result = {"routes":{},"next":None}
                    old_replies.append(result)
                    return result
                return await dispatch(sender,public,method,payload)
            with patch.object(a.network,"_dispatch",legacy_source):
                await b.network._install_manifest("a",signed)
            self.assertEqual([{"routes":{},"next":None}],old_replies)
            self.assertEqual(prior,b.network.contacts["stable"],"An unmarked empty reply cannot reset an earlier hint")
            legacy_pages = []
            async def legacy_reader(peer,method,payload):
                if method=="checkpoint_routes":
                    payload = {key:value for key,value in payload.items() if key!="sparse_routes"}
                result = await rpc(peer,method,payload)
                if method=="checkpoint_routes":
                    self.assertNotIn("route_revision",result)
                    self.assertNotIn("sparse_routes",result)
                    legacy_pages.append(result["routes"])
                return result
            with patch.object(b.network,"rpc",legacy_reader):
                await b.network._install_manifest("a",signed)
            unmarked = {n:contact for page in legacy_pages for n,contact in page.items()}
            self.assertEqual(latest,unmarked.get("stable"))
            self.assertTrue(unmarked.keys().isdisjoint({"reused","added","departing"}))
            for name,contact in unmarked.items():
                self.assertEqual(contact["public_key"],b.network.membership_snapshot().view["members"][name]["public_key"])
                self.assertEqual(contact["public_key"],a.network.membership_snapshot().view["members"][name]["public_key"])
            async def observe(peer,method,payload):
                reply = await rpc(peer,method,payload)
                if method=="checkpoint_routes":
                    self.assertEqual(old_view,payload["view_digest"])
                    pages.append(reply["routes"])
                return reply
            with patch.object(b.network,"rpc",observe):
                await b.network._install_manifest("a",signed)
            wire = {n:contact for page in pages for n,contact in page.items()}
            self.assertEqual(latest,wire.get("stable"))
            self.assertTrue(wire.keys().isdisjoint({"reused","added","departing"}),wire.keys())
            self.assertEqual(latest,b.network.contacts["stable"])
            self.assertEqual(former_key,b.network.contacts["reused"]["public_key"])
            self.assertNotIn("added",b.network.contacts)
            self.assertEqual(old_view,b.network.membership_snapshot().digest)
            self.assertEqual(signed["body"]["head"],b.network._head_summary())
            self.assertTrue(await b.network.probe())
            admitted = b.network.membership_snapshot().view["members"]
            self.assertEqual(replacement.network.key.public,admitted["reused"]["public_key"])
            self.assertIn("added",admitted)
            self.assertNotIn("departing",admitted)

    async def test_a_route_change_behind_the_cursor_cannot_turn_an_incomplete_view_into_a_default_reset(self):
        for interrupted_sweeps in (1,2):
            with self.subTest(interrupted_sweeps=interrupted_sweeps):
                await self.check_change_behind_cursor(interrupted_sweeps)

    async def check_change_behind_cursor(self, interrupted_sweeps):
        async with self.project("centralized") as (a,join):
            b,c,d,e = [await join(name) for name in ("b","c","d","e")]
            signed = await a.network._checkpoint_manifest(exact=True)
            prior = await self.announce(b,a,"memory:b-original-hint")
            await c.network._install_manifest("a",signed)
            self.assertEqual(prior,c.network.contacts["b"])
            await b.network.rpc("a","status",{"summary_only":True})
            await self.announce(d,a,"memory:d-hint")
            await self.announce(e,a,"memory:e-hint")
            pages, starts, later = [], [], []
            rpc = c.network.rpc
            async def change_after_first_page(peer,method,payload):
                result = await rpc(peer,method,payload)
                if method=="checkpoint_routes":
                    pages.append((payload["after"],result))
                    if not payload["after"]:
                        starts.append(result)
                        if len(starts)<=interrupted_sweeps:
                            self.assertNotIn("b",result["routes"])
                            self.assertGreater(result["next"],"b")
                            if len(starts)<interrupted_sweeps:
                                await self.announce(d,a,"memory:d-interrupts-first-sweep")
                            else:
                                later.append(await self.announce(b,a,"memory:b-moved-again"))
                return result
            with patch.object(network,"DIRECTORY_PAGE_MEMBERS",1),patch.object(c.network,"rpc",change_after_first_page):
                await c.network._install_manifest("a",signed)
            self.assertTrue(later,"The source must move after the reader has passed its ID")
            self.assertGreaterEqual(len(pages),2)
            self.assertEqual(2,len(starts),"The reader retries from the beginning once")
            if interrupted_sweeps==2:
                self.assertTrue(all("b" not in page["routes"] for _,page in pages))
                self.assertEqual(prior,c.network.contacts["b"],
                                 "Omission across different versions does not prove a return to the default")
                self.assertEqual(["memory:d-interrupts-first-sweep"],c.network.contacts["d"]["addresses"])
            else:
                self.assertEqual(later[0],c.network.contacts["b"])
            await c.network._install_manifest("a",signed)
            self.assertEqual(later[0],c.network.contacts["b"])
            self.assertEqual(later[0],c.store.get_local("network_contacts","b"))

    async def test_guest_permission_is_rechecked_after_the_route_index_read(self):
        async with self.project("centralized") as (a,join):
            member = await join("member")
            await self.announce(member,a,"memory:member-current")
            latest = (await a.network._checkpoint_manifest(exact=True))["body"]
            guest = SigningKey()
            transport = MemoryTransport(guest.public,a.network.transport.registry)
            async def unused(*args):
                raise AssertionError("The temporary reader should not be asked to serve data")
            await transport.start(unused)
            name = "pending-guest"
            async def ask(method,payload):
                signed = guest.envelope({"project_id":a.config.project_id,"sender":name,"protocol":PROTOCOL,
                                         "method":method,"payload":payload,"contact":transport.contact()})
                result = await transport.request(a.network.transport.contact(),signed)
                return verify(result,a.network.key.public)
            try:
                info = a.network.join_info(name,guest.public)
                join_request = {"invitation":info["invitation"],"common_version":a.state.common_version,
                                "checkpoint_receipts_by_id":True,"checkpoint_route_pages":True}
                now = a.network._clock()
                with patch.object(a.network,"_clock",side_effect=lambda:now):
                    offered = await ask("join",join_request)
                    manifest = verify(offered["result"]["manifest"],a.network.key.public)
                    self.assertEqual(latest["view_digest"],manifest["view_digest"])
                    query = {"sha256":manifest["sha256"],"view_digest":manifest["view_digest"],
                             "after":"","sparse_routes":True}
                    outside = await ask("checkpoint_routes",{k:v for k,v in query.items() if k!="sha256"})
                    self.assertEqual("not_member",outside["error"]["code"])
                    self.assertNotIn("result",outside)
                    with self.paused_index_snapshot(a.store) as (gate,exited):
                        reading = asyncio.create_task(ask("checkpoint_routes",query))
                        try:
                            await gate.wait(self)
                            self.assertFalse(exited.is_set())
                            self.assertNotIn(name,a.network.membership_snapshot().view["members"])
                            now += network.CHECKPOINT_TTL+1
                        finally:
                            gate.release.set()
                            response = await asyncio.wait_for(reading,3)
                    self.assertTrue(exited.is_set())
                    self.assertEqual("not_member",response["error"]["code"])
                    self.assertNotIn("result",response)
                    renewed = await ask("join",join_request)
                    again = verify(renewed["result"]["manifest"],a.network.key.public)
                    valid = await ask("checkpoint_routes",{**query,"sha256":again["sha256"],"view_digest":again["view_digest"]})
                    self.assertEqual(["memory:member-current"],valid["result"]["routes"]["member"]["addresses"])
            finally:
                await transport.close()

    async def test_close_after_page_readers_disconnect_keeps_the_identity_and_store_until_index_reader_exits(self):
        async with self.project("centralized") as (a,join):
            b = await join("b")
            c = await join("c")
            self.external_contact(a.store,"c",{**c.network.transport.contact(),"addresses":["memory:changed-outside-process"]})
            checkpoint = await a.network._checkpoint_manifest(exact=True)
            query = {"sha256":checkpoint["body"]["sha256"],"view_digest":checkpoint["body"]["view_digest"],
                     "after":"","sparse_routes":True}
            received, all_received = [],asyncio.Event()
            dispatch = a.network._dispatch
            async def observe(sender,public,method,payload):
                if sender=="b" and method=="checkpoint_routes":
                    received.append(method)
                    if len(received)==2:
                        all_received.set()
                return await dispatch(sender,public,method,payload)
            with self.paused_index_snapshot(a.store) as (gate,exited),patch.object(a.network,"_dispatch",observe):
                readers = [asyncio.create_task(b.network.rpc("a","checkpoint_routes",query))]
                closing = None
                try:
                    await gate.wait(self)
                    readers.append(asyncio.create_task(b.network.rpc("a","checkpoint_routes",query)))
                    await asyncio.wait_for(all_received.wait(),2)
                    for reader in readers:
                        reader.cancel()
                    results = await asyncio.wait_for(asyncio.gather(*readers,return_exceptions=True),2)
                    self.assertTrue(all(isinstance(r,asyncio.CancelledError) for r in results))
                    closing = asyncio.create_task(a.close())
                    async with asyncio.timeout(3):
                        while not a.network._closed:
                            await asyncio.sleep(.005)
                    self.assertFalse(exited.is_set())
                    self.assertFalse(closing.done())
                    self.assertIsNotNone(a.network._lock_fd)
                    self.assertIsNotNone(a._lock)
                    self.assertIsNotNone(a._storage_lock)
                    self.assertEqual(1,a.store.db.execute("SELECT 1").fetchone()[0])
                finally:
                    gate.release.set()
                    await asyncio.wait_for(asyncio.gather(*readers,return_exceptions=True),3)
                    if closing is not None:
                        await asyncio.wait_for(closing,4)
            self.assertEqual(1,len(gate.threads))
            self.assertTrue(exited.is_set())
            self.assertIsNone(a.network._lock_fd)
            self.assertIsNone(a._lock)
            self.assertIsNone(a._storage_lock)
            with self.assertRaises(sqlite3.ProgrammingError):
                a.store.db.execute("SELECT 1")

    async def test_signed_route_edits_update_one_cached_entry_and_external_sql_requires_just_one_cold_read(self):
        from cordate.network.route_pages import CheckpointRouteIndex
        async with self.project("centralized") as (a,join):
            b,c = [await join(name) for name in ("b","c")]
            manifest = (await a.network._checkpoint_manifest(exact=True))["body"]
            query = {"sha256":manifest["sha256"],"view_digest":manifest["view_digest"],"sparse_routes":True,"after":""}
            initial = await c.network.rpc("a","checkpoint_routes",query)
            self.assertNotIn("b",initial["routes"])
            index = a.network._route_indexes[manifest["view_digest"]]
            with patch.object(CheckpointRouteIndex,"build",wraps=CheckpointRouteIndex.build) as builds, \
                 patch.object(index,"observe",wraps=index.observe) as change:
                updated = await self.announce(b,a,"memory:signed-new")
                revised = await c.network.rpc("a","checkpoint_routes",query)
                self.assertEqual({"b":updated},revised["routes"])
                self.assertNotEqual(initial["route_revision"],revised["route_revision"])
                self.assertIs(index,a.network._route_indexes[manifest["view_digest"]])
                self.assertEqual(0,builds.call_count)
                self.assertEqual(1,change.call_count)
                self.assertEqual(("b",updated),change.call_args.args[:2])
                external = {**updated,"addresses":["memory:written-through-another-connection"]}
                self.external_contact(a.store,"b",external)
                confirmed = await c.network.rpc("a","checkpoint_routes",query)
                self.assertEqual({"b":external},confirmed["routes"])
                self.assertNotEqual(revised["route_revision"],confirmed["route_revision"])
                self.assertEqual(1,builds.call_count)
                self.assertEqual(confirmed,await c.network.rpc("a","checkpoint_routes",query))
                self.assertEqual(1,builds.call_count)

    async def test_member_retries_an_unmarked_empty_old_view_after_admission_without_redownloading_a_checkpoint(self):
        for next_check in ("probe","restart"):
            with self.subTest(next_check=next_check):
                await self.check_member_retry(next_check)

    async def check_member_retry(self, next_check):
        async with self.project("centralized") as (a,join):
            stable,direct = await join("stable"),await join("direct")
            async def note(key):
                receipt = await a.state.call("append",{"material":"notes","entry":{"domain":{"body":key}}},a.operator(),key)
                self.assertEqual("committed",receipt["status"])
                return receipt
            receipts = {"original-note":await note("original-note")}
            old = (await a.network._checkpoint_manifest(exact=True))["body"]
            in_guest_page, resume_guest, failed, succeeded = (asyncio.Event() for _ in range(4))
            requests, member_requests = [], []
            allow_refresh = False
            wire, dispatch = NetworkNode.rpc_contact, a.network._dispatch
            async def from_receiver(node,peer,contact,method,payload):
                if node.node_id=="b" and peer=="a":
                    requests.append(method)
                    if method=="checkpoint_routes" and "sha256" not in payload:
                        local = node.membership_snapshot().view.get("members",{}).get("b",{})
                        at_arbiter = a.network.membership_snapshot().view["members"].get("b",{})
                        self.assertEqual(node.key.public,at_arbiter.get("public_key"))
                        self.assertEqual(node.key.public,local.get("public_key"))
                        self.assertFalse(node._joining)
                        member_requests.append(dict(payload))
                return await wire(node,peer,contact,method,payload)
            async def old_arbiter(sender,public,method,payload):
                if sender!="b" or method!="checkpoint_routes":
                    return await dispatch(sender,public,method,payload)
                if "sha256" in payload:
                    self.assertEqual(old["sha256"],payload["sha256"])
                    self.assertEqual(old["view_digest"],payload["view_digest"])
                    in_guest_page.set()
                    await resume_guest.wait()
                    self.assertNotEqual(payload["view_digest"],a.network.membership_snapshot().digest)
                    return {"routes":{},"next":None}  # Actual released response for a past membership.
                self.assertEqual(a.network.membership_snapshot().digest,payload["view_digest"])
                if not allow_refresh:
                    failed.set()
                    raise ResearchError("peer_unreachable","Optional route page temporarily unavailable")
                members = a.network.membership_snapshot().view["members"]
                routes = {name:contact for name,contact in a.store.list_local("network_contacts").items()
                          if name in members and contact["public_key"]==members[name]["public_key"]}
                succeeded.set()
                return {"routes":routes,"next":None}
            with patch.object(NetworkNode,"rpc_contact",from_receiver),patch.object(a.network,"_dispatch",old_arbiter):
                starting = asyncio.create_task(join("b"))
                try:
                    await asyncio.wait_for(in_guest_page.wait(),4)
                    self.assertNotIn("b",a.network.membership_snapshot().view["members"])
                    await join("new-admission")
                    moved = await self.announce(stable,a,"memory:updated-at-arbiter")
                    await self.announce(direct,a,"memory:older-at-arbiter")
                    receipts["after-membership"] = await note("after-membership")
                    self.assertFalse(member_requests)
                finally:
                    resume_guest.set()
                    b = await asyncio.wait_for(starting,6)
                self.assertTrue(await b.network.probe())
                await asyncio.wait_for(failed.wait(),2)
                self.assertTrue(b.state.ready,b.network.status())
                self.assertEqual(a.network._head_summary(),b.network._head_summary())
                for key,receipt in receipts.items():
                    self.assertEqual(receipt,b.store.operation_receipt(key))
                self.assertNotEqual(moved,b.network.contacts["stable"])
                self.assertNotEqual(old["view_digest"],b.network.membership_snapshot().digest)
                direct_route = await self.announce(direct,b,"memory:directly-seen-by-receiver")
                after_failure = len(requests)
                allow_refresh = True
                if next_check=="restart":
                    await b.close()
                    b = await asyncio.wait_for(join("b"),6)
                else:
                    elapsed = b.network._clock()+network.REPLICA_RETRY_SECONDS+1
                    with patch.object(b.network,"_clock",return_value=elapsed):
                        self.assertTrue(await b.network.probe())
                        await asyncio.wait_for(succeeded.wait(),2)
                await asyncio.wait_for(succeeded.wait(),2)
                async with asyncio.timeout(2):
                    while b.network.contacts.get("stable")!=moved:
                        await asyncio.sleep(.005)
                self.assertTrue(b.state.ready)
                self.assertGreaterEqual(len(member_requests),2)
                self.assertTrue(all(req["view_digest"]==a.network.membership_snapshot().digest for req in member_requests))
                self.assertTrue(all("sha256" not in req for req in member_requests))
                self.assertFalse({"checkpoint_manifest","checkpoint_chunk","join"} & set(requests[after_failure:]))
                self.assertEqual(direct_route,b.network.contacts["direct"])
                self.assertIsNone(b.store.get_local("checkpoint_route_hints","direct"))
                self.assertEqual(moved,b.store.get_local("network_contacts","stable"))
                for key,receipt in receipts.items():
                    self.assertEqual(receipt,b.store.operation_receipt(key))
                self.assertEqual(a.network._head_summary(),b.network._head_summary())
