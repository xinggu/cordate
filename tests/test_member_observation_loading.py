"""Recover live member observations while retaining local history under its original identities."""
import asyncio
from contextlib import ExitStack
import errno
import importlib.util
import json
from pathlib import Path
import socket
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

import test_checkpoint_route_variants as assembled
import test_network as fixtures
import yaml
from cordate.app import Node, ProjectLock
from cordate.errors import ResearchError
from cordate.network import MemoryTransport, NetworkNode, SigningKey
from cordate.network.node import LEASE_SECONDS
from cordate.network.protocol import PROTOCOL
from cordate.network.security import verify
from cordate.scaffold import join_project, write_private_json
from cordate.state import SQLiteStore, StateService
from cordate.util import canonical_json, digest


class MemberObservationLoadingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = fixtures.NetworkTests()
        await self.f.asyncSetUp()
        self.addAsyncCleanup(self.f.asyncTearDown)

    async def rebuild(self, node):
        key, cfg, database = node.key, node.config, node.store.path
        await node.close()
        self.f.nodes.remove(node)
        node.store.close()
        self.f.stores.remove(node.store)
        store = SQLiteStore(database)
        self.f.stores.append(store)
        return cfg,store,key

    def construct(self, cfg, store, key):
        node = NetworkNode(cfg,store,StateService(cfg,store),key,MemoryTransport(key.public,self.f.registry),
                           heartbeat_interval=3600)
        self.f.nodes.append(node)
        return node

    async def move_endpoint(self, fixture, arbiter, node):
        name,root,key = node.config.node_id,node.root,node.network.key.public
        previous = node.network.transport.contact()["addresses"]
        admitted = arbiter.network.membership_snapshot().view["members"][name]["contact"]["addresses"]
        for _ in range(3):
            await node.close()
            node = await fixture.start_node(root)
            moved = node.network.transport.contact()
            if moved["addresses"] not in (previous,admitted):
                break
        self.assertEqual(key,moved["public_key"])
        self.assertNotIn(moved["addresses"],(previous,admitted))
        await node.network.rpc(arbiter.config.node_id,"status",{"summary_only":True})
        self.assertEqual(moved,arbiter.store.get_local("network_contacts",name))
        return node,moved

    async def test_startup_decodes_no_archived_rows_and_filters_a_named_members_wrong_key(self):
        a = await self.f.add("a")
        live,hinted,reused = [await self.f.add(name,a) for name in ("live","hinted","reused")]
        live.local_uid = "e"*32
        live.local_profile = lambda:{"display_name":"Active laboratory"}
        await a.probe()
        at_port = {**live.transport.contact(),"addresses":["127.0.0.1:50411"]}
        with patch.object(live.transport,"contact",return_value=at_port):
            await live.rpc("a","status",{"probe":True,"challenge":"moved"})
        second = {**hinted.transport.contact(),"addresses":["memory:from-checkpoint"]}
        wrong = SigningKey()
        old_contact = {"public_key":wrong.public,"endpoint_id":wrong.public,"addresses":["memory:previous-owner"]}
        expected, encoded_history, archived_keys = {}, set(), set()
        def keep(namespace,key,value):
            a.store.put_local(namespace,key,value)
            expected[namespace,key] = canonical_json(value)
        with a.store.transaction():
            a.store.put_local("network_contacts","hinted",second)
            a.store.put_local("checkpoint_route_hints","hinted",True)
            # Model old on-disk observations surviving a change of owner at this member ID.
            keep("network_contacts","reused",old_contact)
            keep("peer_uids",wrong.public,"f"*32)
            keep("peer_profiles","reused",{"public_key":wrong.public,"value":{"display_name":"Former researcher"}})
            keep("last_heartbeat","reused",{"public_key":wrong.public,"value":time.time()-300})
            for index in range(512):
                name = f"archived-{index:04}"
                public = digest(name)
                archived_keys.update((name,public))
                entries = (("network_contacts",name,{"public_key":public,"endpoint_id":public,"addresses":[name]}),
                           ("checkpoint_route_hints",name,True),("peer_uids",public,f"b0{index:030x}"),
                           ("peer_profiles",name,{"public_key":public,"value":{"display_name":name}}),
                           ("last_heartbeat",name,{"public_key":public,"value":600.0+index}))
                for namespace,key,value in entries:
                    keep(namespace,key,value)
                    if value is not True:
                        encoded_history.add(expected[namespace,key])
        cfg,store,key = await self.rebuild(a)
        parsed, stale_input_rows = [], []
        decode, make_row = json.loads, store.db.row_factory
        def count(raw,*args,**kwargs):
            if isinstance(raw,str) and raw in encoded_history:
                parsed.append(raw)
            return decode(raw,*args,**kwargs)
        def audit_row(cursor,values):
            if any(isinstance(v,str) and (v in archived_keys or v in encoded_history) for v in values):
                stale_input_rows.append(True)
            return make_row(cursor,values)
        store.db.row_factory = audit_row
        try:
            with patch.object(json,"loads",count):
                clean = self.construct(cfg,store,key)
                with patch.object(clean,"probe",return_value=True):
                    await clean.start()  # Keep fresh network evidence out of the startup measurement.
        finally:
            store.db.row_factory = make_row
        self.assertEqual(0,len(parsed),"Archived observation values must not be decoded during startup")
        self.assertEqual(0,len(stale_input_rows),"Archived observation rows must not enter the startup read model")
        current = clean.membership_snapshot().view["members"]
        for cache in (clean.contacts,clean._route_is_direct,clean.peer_profiles,clean._profile_keys,
                      clean._last_seen,clean._heartbeat_keys):
            self.assertTrue(cache.keys() <= current.keys(),set(cache)-set(current))
        self.assertTrue(clean.peer_uids.keys() <= {entry["public_key"] for entry in current.values()})
        self.assertEqual(at_port,clean.contacts["live"])
        self.assertTrue(clean._route_is_direct["live"])
        self.assertEqual(second,clean.contacts["hinted"])
        self.assertFalse(clean._route_is_direct["hinted"])
        self.assertEqual("e"*32,clean.member_uids()["live"])
        self.assertEqual(live.local_profile(),clean.member_profiles()["live"])
        self.assertEqual(live.key.public,clean._heartbeat_keys["live"])
        self.assertEqual(reused.key.public,clean.contacts["reused"]["public_key"])
        self.assertNotIn(wrong.public,clean.peer_uids)
        self.assertNotEqual(wrong.public,clean._heartbeat_keys.get("reused"))
        self.assertNotEqual(wrong.public,clean._profile_keys.get("reused"))
        self.assertNotEqual("Former researcher",clean.peer_profiles.get("reused",{}).get("display_name"))
        # Preserve the actual encoded bytes, including those of the previous owner.
        actual = {(row[0],row[1]):row[2] for row in store.db.execute("SELECT namespace,key,value FROM local")
                  if (row[0],row[1]) in expected}
        self.assertEqual(len(expected),len(actual))
        for entry,raw in expected.items():
            self.assertEqual(raw,actual.get(entry),entry)

    async def test_untagged_heartbeat_cannot_restart_a_full_lease_before_a_signed_confirmation(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        old_stamp = time.time()-LEASE_SECONDS+2
        a.store.put_local("last_heartbeat","b",old_stamp)
        a.store.put_local("peer_profiles","b",{"display_name":"Unattributed"})
        cfg,store,key = await self.rebuild(a)
        reopened = self.construct(cfg,store,key)
        with patch.object(reopened,"probe",return_value=True):
            await reopened.start()
        self.assertEqual({},reopened.member_profiles()["b"])
        self.assertNotEqual(b.key.public,reopened._heartbeat_keys.get("b"))
        self.assertGreaterEqual(reopened._boot_time-reopened._seen_at("b",b.key.public),LEASE_SECONDS-3)
        self.assertEqual(old_stamp,store.get_local("last_heartbeat","b"))
        grant = {"kind":"admit","execution_id":"after-restart","instance_id":"researcher","node_id":"b",
                 "role_id":"researcher","owner":"host","tokens_reservation":3,
                 "model_admission":{"model":"test-model","source":"test-controller","selection":"registered_host"}}
        before = await b.state.submit_control_change(grant,"before-contact")
        self.assertEqual("lease_expired",before["error"]["code"])
        b.local_profile = lambda:{"display_name":"Reconfirmed researcher"}
        self.assertTrue(await reopened.probe())
        self.assertTrue(await b.probe())
        self.assertEqual("committed",(await b.state.submit_control_change(grant,"after-contact"))["status"])
        self.assertEqual(b.key.public,store.get_local("last_heartbeat","b")["public_key"])
        self.assertEqual(b.local_profile(),reopened.member_profiles()["b"])

    async def test_departed_endpoint_can_retrieve_its_own_receipt_and_same_key_readmission_recovers_its_uid(self):
        a = await self.f.add("a")
        returning = await self.f.add("returning",a)
        returning.local_uid = "a"*32
        returning.local_profile = lambda:{"display_name":"Measured before leaving"}
        self.assertTrue(await a.probe())
        original_key,uid = returning.key,returning.local_uid
        self.assertEqual(uid,a.member_uids()["returning"])
        departed = await returning.leave()
        self.assertEqual("committed",departed["status"])
        for cache in (a.contacts,a._route_is_direct,a.peer_profiles,a._profile_keys,a._last_seen,a._heartbeat_keys):
            self.assertNotIn("returning",cache)
        self.assertNotIn(original_key.public,a.peer_uids)
        self.assertEqual(uid,a.store.get_local("peer_uids",original_key.public))
        await returning.close()
        self.f.nodes.remove(returning)
        returning.store.close()
        self.f.stores.remove(returning.store)
        root = Path(self.f.tmp.name)/"returning"
        root.rename(root.with_name("before-departure"))
        cfg,store,key = await self.rebuild(a)
        reopened = self.construct(cfg,store,key)
        await reopened.start()
        self.assertNotIn("returning",reopened.membership_snapshot().view["members"])
        self.assertNotIn("returning",reopened.peer_profiles)
        self.assertNotIn(original_key.public,reopened.peer_uids)
        self.assertEqual(uid,store.get_local("peer_uids",original_key.public))

        async def departed_request(endpoint,method,payload):
            remote = MemoryTransport(endpoint.public,self.f.registry)
            async def no_service(*args):
                raise AssertionError("The departed endpoint has no active service")
            await remote.start(no_service)
            try:
                message = endpoint.envelope({"project_id":reopened.project_id,"sender":"returning",
                    "method":method,"payload":payload,"contact":remote.contact(),"protocol":PROTOCOL})
                return verify(await remote.request(reopened.transport.contact(),message),reopened.key.public)
            finally:
                await remote.close()
        received = await departed_request(original_key,"departure_confirmation",{"operation_id":departed["operation_id"]})
        self.assertEqual(departed["operation_id"],received["result"]["candidate"]["body"]["operation_id"])
        denied = await departed_request(original_key,"status",{"probe":True,"challenge":"departed"})
        self.assertEqual("not_member",denied["error"]["code"])
        self.assertNotIn("returning",reopened.contacts)
        with patch.object(fixtures,"SigningKey",return_value=original_key):
            admitted = await self.f.add("returning",reopened)
        self.assertIsNone(admitted.local_uid)
        self.assertTrue(await reopened.probe())
        self.assertEqual(original_key.public,reopened.membership_snapshot().view["members"]["returning"]["public_key"])
        self.assertEqual(uid,reopened.member_uids().get("returning"))
        self.assertEqual(departed,reopened.store.operation_receipt(departed["operation_id"]))

    @unittest.skipUnless(importlib.util.find_spec("iroh"),"Requires actual loopback Iroh endpoints")
    async def test_reopen_recovers_the_active_uid_profile_and_real_moved_port_before_contacting_members(self):
        pair = assembled.CheckpointRouteVariantTests()
        async with pair.iroh_nodes() as (f,a,b,c):
            doc = b.config.source_document("agents.yaml")
            doc["deployment"].setdefault("node_profile",{})["display_name"] = "Port-migration laboratory"
            await b.edit_config({"agents.yaml":yaml.safe_dump(doc,allow_unicode=True)},b.config.version)
            b,route = await self.move_endpoint(f,a,b)
            self.assertTrue(await a.network.probe())
            profile,uid = b.local_profile(),b.network.local_uid
            self.assertEqual(uid,a.network.member_uids()["b"])
            self.assertEqual(profile,a.network.member_profiles()["b"])
            self.assertEqual(route,a.store.get_local("network_contacts","b"))
            root = a.root
            await a.close()
            before_poll = []
            poll = NetworkNode.probe
            async def record(node,*args,**kwargs):
                if node.node_id=="a" and not before_poll:
                    before_poll.append((node.contacts["b"],node.member_uids()["b"],node.member_profiles()["b"],
                                        node._route_is_direct["b"],node._heartbeat_keys["b"]))
                return await poll(node,*args,**kwargs)
            with patch.object(NetworkNode,"probe",record):
                reopened = await f.start_node(root)
            self.assertEqual([(route,uid,profile,True,b.network.key.public)],before_poll)
            self.assertEqual(route,reopened.network.contacts["b"])
            self.assertEqual(uid,reopened.network.member_uids()["b"])
            admitted_route = reopened.network.membership_snapshot().view["members"]["b"]["contact"]
            self.assertNotEqual(admitted_route["addresses"],route["addresses"])
            wire, deliveries = reopened.network.rpc_contact,[]
            async def final_push(member,contact,method,payload):
                result = await wire(member,contact,method,payload)
                if member=="b" and method=="decision":
                    candidate = verify(payload["decision"]["candidate"],reopened.network.key.public)
                    control = candidate["command"].get("command",{})
                    if control.get("departure"):
                        deliveries.append((contact,candidate["operation_id"],result))
                return result
            with patch.object(reopened.network,"rpc_contact",final_push):
                departure = await b.network.leave()
            self.assertEqual("committed",departure["status"])
            self.assertEqual([(route,departure["operation_id"],departure)],deliveries)
            self.assertEqual(departure,b.store.operation_receipt(departure["operation_id"]))
            self.assertNotIn("b",reopened.network.contacts)
            self.assertNotIn(b.network.key.public,reopened.network.peer_uids)
            self.assertEqual(uid,reopened.store.get_local("peer_uids",b.network.key.public))

    async def test_pending_join_keeps_its_verified_contact_through_an_unrelated_membership_change(self):
        a = await self.f.add("a")
        entered, release = asyncio.Event(),asyncio.Event()
        install = NetworkNode._install_manifest
        async def wait_for_membership(node,source,signed):
            await install(node,source,signed)
            if node.node_id=="pending" and not entered.is_set():
                entered.set()
                await release.wait()
        with patch.object(NetworkNode,"_install_manifest",wait_for_membership):
            joining = asyncio.create_task(self.f.add("pending",a))
            try:
                await asyncio.wait_for(entered.wait(),3)
                pending = next(node for node in self.f.nodes if node.node_id=="pending")
                self.assertNotIn("pending",a.membership_snapshot().view["members"])
                self.assertEqual(pending.transport.contact(),a.contacts["pending"])
                self.assertIsNone(a.store.get_local("network_contacts","pending"))
                other = await self.f.add("other",a)
                self.assertIn("other",a.membership_snapshot().view["members"])
                self.assertNotIn("pending",a.membership_snapshot().view["members"])
                self.assertEqual(pending.transport.contact(),a.contacts["pending"])
                self.assertIn(pending.key.public,a._bootstrap_peers)
            finally:
                release.set()
                admitted = await asyncio.wait_for(joining,4)
        self.assertNotIn(admitted.key.public,a._bootstrap_peers)
        self.assertEqual(admitted.key.public,a.membership_snapshot().view["members"]["pending"]["public_key"])
        note = await self.f.write(admitted,"after the concurrent admission","joined-write")
        self.assertEqual("committed",note["status"])
        self.assertEqual(note,other.store.operation_receipt("joined-write"))

    @unittest.skipUnless(importlib.util.find_spec("iroh"),"Requires actual loopback Iroh endpoints")
    async def test_reused_key_uses_its_new_admission_port_unless_the_receiver_has_a_later_direct_route(self):
        for delivery in ("decisions","checkpoint","checkpoint-with-direct-move","checkpoint-at-original-port"):
            with self.subTest(delivery=delivery):
                await self.check_incarnation_route(delivery)

    async def check_incarnation_route(self, delivery):
        pair = assembled.CheckpointRouteVariantTests()
        async with pair.iroh_nodes() as (f,a,b,c):
            original = a.network.membership_snapshot().view["members"]["c"]["contact"]
            c,former = await self.move_endpoint(f,a,c)
            await c.network.rpc("b","status",{"summary_only":True})
            self.assertEqual(former,b.network.contacts["c"])
            self.assertTrue(b.network._route_is_direct["c"])
            old_boundary = b.network._head_summary()
            previous_key = c.network.key_path
            old_public = c.network.key.public
            route_to_b = b.network._dispatch
            wire = NetworkNode.rpc_contact
            heard, membership_decisions = [], []
            partition = delivery!="decisions"
            async def connections(node,peer,contact,method,payload):
                if partition and ((node is a.network and peer=="b") or (node is b.network and peer=="a")):
                    raise ResearchError("peer_unreachable","Receiver missed the membership updates")
                return await wire(node,peer,contact,method,payload)
            async def receiver(sender,public,method,payload):
                if sender=="c":
                    heard.append(method)
                if sender=="a" and method=="decision":
                    command = payload["decision"]["candidate"]["body"]["command"]
                    if command.get("command",{}).get("kind")=="network_membership":
                        membership_decisions.append(command["operation_id"])
                return await route_to_b(sender,public,method,payload)
            with patch.object(NetworkNode,"rpc_contact",connections),patch.object(b.network,"_dispatch",receiver):
                if partition:
                    self.assertFalse(await b.network.probe())
                departed = await c.network.leave()
                self.assertEqual("committed",departed["status"])
                await c.close()
                invitation = write_private_json(f.root/"returning-c.json",
                    a.network.join_info(node_id="c",endpoint_public=old_public,include_publication=True))
                fresh = join_project(invitation,f.root/"new-c",node_id="c",endpoint_key=previous_key,
                                     execution_source="host",model="test",lan=True)
                pair.loopback(f,fresh)
                if delivery=="checkpoint-at-original-port":
                    live = fresh.source_document("agents.yaml")
                    live["deployment"]["network"]["iroh"] = {"bind_addr":original["addresses"][0],
                                                            "address_lookup":"disabled","relay_profile":"disabled"}
                    f.write_project(fresh.root,live)
                # Reserve the earlier UDP ports except when deliberately returning to the original listener.
                with ExitStack() as held:
                    for address in {original["addresses"][0],former["addresses"][0]}:
                        if delivery=="checkpoint-at-original-port" and address==original["addresses"][0]:
                            continue
                        port = int(address.rsplit(":",1)[1])
                        reserve = held.enter_context(socket.socket(socket.AF_INET,socket.SOCK_DGRAM))
                        try:
                            reserve.bind(("127.0.0.1",port))
                        except OSError as exc:
                            if exc.errno!=errno.EADDRINUSE:
                                raise
                    c = await f.start_node(fresh.root)
                new_admission = a.network.membership_snapshot().view["members"]["c"]["contact"]
                self.assertEqual(old_public,c.network.key.public)
                self.assertEqual(c.network.transport.contact(),new_admission)
                if delivery=="checkpoint-at-original-port":
                    self.assertEqual(original,new_admission)
                else:
                    self.assertNotIn(new_admission["addresses"],(original["addresses"],former["addresses"]))
                self.assertEqual([],heard,"Only the membership authority has announced the new incarnation to B")
                if delivery=="decisions":
                    self.assertIn(departed["operation_id"],membership_decisions)
                    self.assertEqual(2,len(membership_decisions))
                else:
                    self.assertEqual([],membership_decisions)
                    self.assertEqual(old_boundary,b.network._head_summary())
                    self.assertEqual(former,b.network.contacts["c"])
                    signed = await a.network._checkpoint_manifest(exact=True)
                    partition = False
                    page_read, finish = asyncio.Event(),asyncio.Event()
                    rpc = b.network.rpc
                    async def before_install(member,method,payload):
                        reply = await rpc(member,method,payload)
                        if method=="checkpoint_routes" and not page_read.is_set():
                            page_read.set()
                            await finish.wait()
                        return reply
                    with patch.object(b.network,"rpc",before_install):
                        installing = asyncio.create_task(b.network._install_manifest("a",signed))
                        try:
                            await asyncio.wait_for(page_read.wait(),4)
                            if delivery=="checkpoint-with-direct-move":
                                for _ in range(3):
                                    c,later = await self.move_endpoint(f,a,c)
                                    if later["addresses"] not in (original["addresses"],former["addresses"],new_admission["addresses"]):
                                        break
                                self.assertNotIn(later["addresses"],(original["addresses"],former["addresses"],new_admission["addresses"]))
                                await c.network.rpc("b","status",{"summary_only":True})
                                self.assertEqual(later,b.network.contacts["c"])
                        finally:
                            finish.set()
                            await asyncio.wait_for(installing,4)
                    self.assertEqual(signed["body"]["head"],b.network._head_summary())
                expected = later if delivery=="checkpoint-with-direct-move" else new_admission
                if delivery=="checkpoint-at-original-port":
                    # Nothing in the two signed directory entries distinguishes the incarnations.
                    # Allow an immediate reset or a retry after the superseded direct port fails.
                    sent, send = [], b.network.rpc_contact
                    async def dial(member,contact,method,payload):
                        if method=="status" and payload.get("challenge")=="after-port-reuse":
                            sent.append((member,contact))
                            if contact==former:
                                raise ResearchError("peer_unreachable","Old directly observed listener is closed")
                        return await send(member,contact,method,payload)
                    with patch.object(b.network,"rpc_contact",dial):
                        reply = await b.network.rpc("c","status",{"probe":True,"challenge":"after-port-reuse"})
                    self.assertEqual("after-port-reuse",reply["challenge"])
                    self.assertIn(sent,([("c",expected)],[("c",former),("c",expected)]))
                self.assertEqual(expected,b.network.contacts["c"])
                self.assertEqual(new_admission,b.network.membership_snapshot().view["members"]["c"]["contact"])
                self.assertEqual(departed,b.store.operation_receipt(departed["operation_id"]))
                if delivery=="checkpoint-with-direct-move":
                    self.assertTrue(b.network._route_is_direct["c"])
                    self.assertIsNone(b.store.get_local("checkpoint_route_hints","c"))
                elif delivery!="checkpoint-at-original-port":
                    self.assertFalse(b.network._route_is_direct.get("c",False))
                self.assertTrue(await b.network.probe())
                self.assertEqual(a.network._head_summary(),b.network._head_summary())

    async def test_failed_call_for_a_previous_key_cannot_be_retried_as_the_new_owner_of_that_name(self):
        a = await self.f.add("a")
        b,c = await self.f.add("b",a),await self.f.add("c",a)
        stale = {**c.transport.contact(),"addresses":["127.0.0.1:51401"]}
        with patch.object(c.transport,"contact",return_value=stale):
            await c.rpc("b","status",{"summary_only":True})
        self.assertEqual(stale,b.contacts["c"])
        in_flight, fail = asyncio.Event(),asyncio.Event()
        wire, targets = b.rpc_contact,[]
        async def attempt(member,contact,method,payload):
            if method=="status" and payload.get("challenge")=="for-previous-endpoint":
                targets.append((member,contact["public_key"]))
                if len(targets)==1:
                    in_flight.set()
                    await fail.wait()
                    raise ResearchError("peer_unreachable","The original member's port is closed")
            return await wire(member,contact,method,payload)
        with patch.object(b,"rpc_contact",attempt):
            pending = asyncio.create_task(b.rpc("c","status",{"probe":True,"challenge":"for-previous-endpoint"}))
            try:
                await asyncio.wait_for(in_flight.wait(),2)
                self.assertEqual("committed",(await c.leave())["status"])
                await c.close()
                self.f.nodes.remove(c)
                c.store.close()
                self.f.stores.remove(c.store)
                root = Path(self.f.tmp.name)/"c"
                root.rename(root.with_name("previous-holder"))
                new = await self.f.add("c",a)
                self.assertNotEqual(c.key.public,new.key.public)
                self.assertEqual(new.key.public,b.contacts["c"]["public_key"])
            finally:
                fail.set()
                result, = await asyncio.wait_for(asyncio.gather(pending,return_exceptions=True),3)
        self.assertIsInstance(result,ResearchError)
        self.assertEqual([("c",c.key.public)],targets)
        self.assertEqual(new.key.public,b.contacts["c"]["public_key"])
        response = await b.rpc("c","status",{"probe":True,"challenge":"for-new-endpoint"})
        self.assertEqual("for-new-endpoint",response["challenge"])

    async def test_unchanged_membership_retries_one_failed_status_and_remembers_the_signed_port(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        signed = a.transport.contact()
        stale = {**signed,"addresses":["127.0.0.1:51519"]}
        with patch.object(a.transport,"contact",return_value=stale):
            await a.rpc("b","status",{"summary_only":True})
        before = b._head_summary()
        self.assertEqual(stale,b.contacts["a"])
        self.assertEqual(signed,b.membership_snapshot().view["members"]["a"]["contact"])
        wire,attempts = b.rpc_contact,[]
        async def dial(member,contact,method,payload):
            attempts.append((member,contact,method))
            if contact==stale:
                raise ResearchError("peer_unreachable","Previously observed listener has closed")
            return await wire(member,contact,method,payload)
        with patch.object(b,"rpc_contact",dial):
            for challenge in ("restore-route","use-restored-route"):
                reply = await b.rpc("a","status",{"probe":True,"challenge":challenge})
                self.assertEqual(challenge,reply["challenge"])
                self.assertEqual(signed,b.contacts["a"])
        self.assertEqual([("a",stale,"status"),("a",signed,"status"),("a",signed,"status")],attempts)
        self.assertEqual(signed,b.store.get_local("network_contacts","a"))
        self.assertEqual(before,b._head_summary())

    async def test_stale_listener_does_not_repeat_a_write_or_overwrite_a_later_direct_observation(self):
        a = await self.f.add("a")
        b = await self.f.add("b",a)
        signed = a.transport.contact()
        stale = {**signed,"addresses":["127.0.0.1:51520"]}
        later = {**signed,"addresses":["127.0.0.1:51521"]}
        with patch.object(a.transport,"contact",return_value=stale):
            await a.rpc("b","status",{"summary_only":True})
        attempts, wire = [], b.rpc_contact
        async def dial(member,contact,method,payload):
            attempts.append((member,contact,method))
            if contact==stale:
                if method=="status" and payload.get("challenge")=="identity-error":
                    raise ResearchError("peer_identity","Incorrect endpoint at the old listener")
                if method=="status" and payload.get("challenge")=="new-direct":
                    with patch.object(a.transport,"contact",return_value=later):
                        await a.rpc("b","status",{"summary_only":True})
                raise ResearchError("peer_unreachable","Previously observed listener has closed")
            return await wire(member,contact,method,payload)
        with patch.object(b,"rpc_contact",dial):
            with self.assertRaises(ResearchError) as invalid:
                await b.rpc("a","status",{"probe":True,"challenge":"identity-error"})
            self.assertEqual("peer_identity",invalid.exception.code)
            self.assertEqual([("a",stale,"status")],attempts)
            attempts.clear()
            write = await self.f.write(b,"Survive an unreachable arbiter","one-route-for-write")
            self.assertEqual("unknown",write["status"])
            self.assertEqual("peer_unreachable",write["error"]["code"])
            self.assertEqual([("a",stale,"submit")],attempts)
            self.assertIsNone(a.store.operation_receipt("one-route-for-write"))
            self.assertEqual(stale,b.contacts["a"])
            attempts.clear()
            with self.assertRaises(ResearchError) as error:
                await b.rpc("a","status",{"probe":True,"challenge":"new-direct"})
            self.assertEqual("peer_unreachable",error.exception.code)
            self.assertEqual([("a",stale,"status")],attempts)
            self.assertEqual(later,b.contacts["a"])
            response = await b.rpc("a","status",{"probe":True,"challenge":"next-poll"})
            self.assertEqual("next-poll",response["challenge"])
            self.assertEqual(("a",later,"status"),attempts[-1])

    @unittest.skipUnless(importlib.util.find_spec("iroh"),"Requires actual loopback Iroh endpoints")
    async def test_cancelled_app_start_owns_its_locks_until_the_member_query_returns(self):
        pair = assembled.CheckpointRouteVariantTests()
        async with pair.iroh_nodes() as (fixture,a,b,c):
            database,root,public = c.store.path,c.root,c.network.key.public
            await c.close()
            restarting = Node(root,auto_drive=False)
            self.addAsyncCleanup(restarting.close)
            entered,release = asyncio.Event(),threading.Event()
            finished_read = threading.Event()
            caller,loop = threading.get_ident(),asyncio.get_running_loop()
            query_threads,early_closes = [],[]
            initialize,close = SQLiteStore.__init__,SQLiteStore.close
            def trace(sql):
                sql = " ".join(sql.lower().split())
                if (not query_threads and sql.startswith("select") and "from local" in sql
                        and "'network_contacts'" in sql):
                    worker = threading.get_ident()
                    query_threads.append(worker)
                    loop.call_soon_threadsafe(entered.set)
                    # Bound the wait on older versions that execute this SELECT on the main loop.
                    release.wait(.3 if worker==caller else 8)
                elif query_threads and sql.startswith("select") and "'peer_profiles'" in sql:
                    finished_read.set()
            def instrument(store, path, **options):
                initialize(store, path, **options)
                if store.path==database:
                    store.db.set_trace_callback(trace)
            def record_close(store):
                if store.path==database and not finished_read.is_set():
                    early_closes.append(True)
                    release.set()
                close(store)
            def must_be_locked(path):
                try:
                    other = ProjectLock(path)
                except ResearchError as exc:
                    self.assertEqual("project_in_use",exc.code)
                else:
                    other.close()
                    self.fail(f"Startup released {path.name} during its member query")
            with patch.object(SQLiteStore,"__init__",instrument),patch.object(SQLiteStore,"close",record_close):
                start = asyncio.create_task(restarting.start())
                try:
                    await asyncio.wait_for(entered.wait(),3)
                    self.assertNotIn(caller,query_threads,"The member SELECT stalled the application event loop")
                    reply = await asyncio.wait_for(b.network.rpc("a","status",{
                        "probe":True,"challenge":"independent-of-startup"}),2)
                    self.assertEqual("independent-of-startup",reply["challenge"])
                    connection = restarting.store.db
                    for _ in range(2):
                        start.cancel()
                        await asyncio.sleep(.01)
                        self.assertFalse(start.done())
                        self.assertFalse(finished_read.is_set())
                        must_be_locked(restarting.private/"node.lock")
                        must_be_locked(database.parent/"state.node.lock")
                finally:
                    release.set()
                    start.cancel()
                    result, = await asyncio.wait_for(asyncio.gather(start,return_exceptions=True),5)
            self.assertIsInstance(result,asyncio.CancelledError)
            self.assertTrue(finished_read.is_set())
            self.assertEqual([],early_closes)
            self.assertIsNone(restarting._lock)
            self.assertIsNone(restarting._storage_lock)
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
            reopened = await fixture.start_node(root)
            self.assertEqual(public,reopened.network.key.public)
            reply = await reopened.network.rpc("a","status",{"probe":True,"challenge":"after-cancel"})
            self.assertEqual("after-cancel",reply["challenge"])
