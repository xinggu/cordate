"""Recover a planned departure and an interrupted admission after a member name changes hands."""
import asyncio
from contextlib import closing, contextmanager
import copy
import importlib.util
import sqlite3
import unittest
from unittest.mock import patch

import test_checkpoint_route_variants as assembled
import test_network as network_fixtures
from cordate.errors import ResearchError
from cordate.network import NetworkNode
from cordate.network.security import verify
from cordate.scaffold import join_project, write_private_json


@contextmanager
def disconnect_departure(a, b):
    lost = []
    send,push = b.rpc_contact,a.rpc_contact
    async def lost_reply(member,contact,method,payload):
        if method=="departure_confirmation":
            raise ResearchError("peer_unreachable","Receipt channel temporarily disconnected")
        response = await send(member,contact,method,payload)
        if method=="submit" and payload["command"]["command"].get("departure"):
            lost.append("reply")
            raise ResearchError("peer_unreachable","Lost the reply after the arbiter committed")
        return response
    async def lost_push(member,contact,method,payload):
        if member==b.node_id and contact["public_key"]==b.key.public and method=="decision":
            command = payload["decision"]["candidate"]["body"]["command"].get("command",{})
            if command.get("departure"):
                lost.append("push")
                raise ResearchError("peer_unreachable","Lost the departing endpoint's last notification")
        return await push(member,contact,method,payload)
    with patch.object(a,"rpc_contact",lost_push),patch.object(b,"rpc_contact",lost_reply):
        yield lost


@unittest.skipUnless(importlib.util.find_spec("iroh"),"Requires actual loopback Iroh endpoints")
class DepartureRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def replacement(self, fixture, arbiter, target, *, key=None):
        invite = write_private_json(fixture.root/(target+".json"),
            arbiter.network.join_info(node_id="b",include_publication=True))
        cfg = join_project(invite,fixture.root/target,node_id="b",endpoint_key=key,
                           execution_source="host",model="test",lan=True)
        doc = cfg.source_document("agents.yaml")
        doc["deployment"].setdefault("node_profile",{})["display_name"] = "New laboratory"
        doc["deployment"]["network"]["iroh"] = {
            "bind_addr":"127.0.0.1:0","address_lookup":"disabled","relay_profile":"disabled"}
        fixture.write_project(cfg.root,doc)
        return cfg.root

    async def test_lost_departure_recovers_after_name_reuse_by_probe_restart_or_repeated_leave(self):
        for action in ("probe","restart","repeat"):
            with self.subTest(action=action):
                await self.recover_departure(action)

    async def recover_departure(self, action):
        hosts = assembled.CheckpointRouteVariantTests()
        async with hosts.iroh_nodes() as (fixture,arbiter,old,witness):
            a,b,c = arbiter.network,old.network,witness.network
            previous = b.key.public
            def current_owner():
                return (a.contacts["b"],a.store.get_local("network_contacts","b"),
                        a.member_profiles()["b"],a.member_uids()["b"],
                        a.store.get_local("peer_profiles","b"),a.membership_snapshot().view["members"]["b"])
            with disconnect_departure(a,b) as lost:
                uncertain = await b.leave()
                self.assertEqual("unknown",uncertain["status"])
                self.assertCountEqual(["reply","push"],lost)
                op = uncertain["operation_id"]
                departed = a._head_summary()
                expected = a.store.operation_receipt(op)
                self.assertEqual("committed",expected["status"])
                self.assertEqual(expected,c.store.operation_receipt(op))
                self.assertIsNone(b.store.operation_receipt(op))
                self.assertNotIn("b",a.membership_snapshot().view["members"])
                if action=="restart":
                    await old.close()
                new = await fixture.start_node(self.replacement(fixture,arbiter,"replacement"))
                self.assertNotEqual(previous,new.network.key.public)
                self.assertTrue(await a.probe())
                self.assertEqual("New laboratory",a.member_profiles()["b"]["display_name"])
                self.assertEqual(new.network.local_uid,a.member_uids()["b"])
                latest = a._head_summary()
                self.assertGreater(latest["position"],departed["position"])
                current = current_owner()
                self.assertEqual(new.network.transport.contact(),current[0])
                for other in (c,new.network):
                    with self.assertRaises(ResearchError) as denied:
                        await other.rpc("a","departure_confirmation",{"operation_id":op})
                    self.assertIn(denied.exception.code,{"not_member","peer_identity","invalid_signature"})
                self.assertEqual(current,current_owner())
                if action!="restart":
                    self.assertIsNone(b.store.operation_receipt(op))
                    with self.assertRaises(ResearchError) as ordinary:
                        await b.rpc("a","status",{"probe":True,"challenge":"former-member"})
                    self.assertIn(ordinary.exception.code,{"not_member","peer_identity"})
                    self.assertEqual(current,current_owner())
            if action=="restart":
                old = await fixture.start_node(old.root)
                b = old.network
            elif action=="repeat":
                self.assertEqual(expected,await b.leave())
            else:
                self.assertFalse(await b.probe())
            self.assertEqual(expected,b.store.operation_receipt(op))
            self.assertEqual(a.store.operation(op),b.store.operation(op))
            self.assertEqual(departed,b._head_summary())
            self.assertNotIn("b",b.membership_snapshot().view["members"])
            self.assertFalse(b.state.ready)
            if action=="repeat":
                self.assertTrue(b._closed)
                self.assertIn(b.state.blocked_reason,("planned_departure","network_closed"))
            else:
                self.assertEqual("planned_departure",b.state.blocked_reason)
            self.assertEqual(expected,await b.leave())
            self.assertEqual(expected,await b.leave())
            self.assertEqual(current,current_owner())
            self.assertEqual(latest,a._head_summary())
            self.assertTrue(await new.network.probe())
            await old.close()
            with self.assertRaises(ResearchError) as departed_restart:
                await fixture.start_node(old.root)
            self.assertEqual("node_identity_mismatch",departed_restart.exception.code)

    async def test_legacy_interrupted_join_ignores_only_another_keys_earlier_departure(self):
        hosts = assembled.CheckpointRouteVariantTests()
        async with hosts.iroh_nodes() as (fixture,arbiter,old,witness):
            receipt = await old.network.leave()
            self.assertEqual("committed",receipt["status"])
            previous = old.network.key.public
            await old.close()
            boundary = arbiter.network._head_summary()
            manifest = await witness.network.rpc("a","checkpoint_manifest",{"min_position":boundary["position"]})
            self.assertEqual(boundary,verify(manifest,arbiter.network.key.public)["head"])
            root = self.replacement(fixture,arbiter,"interrupted-replacement")
            installed = []
            preadmission_leave = []
            install = NetworkNode._install_manifest
            async def disconnect(node,source,signed):
                result = await install(node,source,signed)
                if node.node_id=="b" and node._joining:
                    installed.append((node.store.path,node.key.public,node._head_summary()))
                    try:
                        response = await node.leave()
                    except ResearchError as exc:
                        preadmission_leave.append(exc.code)
                    else:
                        preadmission_leave.append(response)
                    raise asyncio.CancelledError
                return result
            with patch.object(NetworkNode,"_install_manifest",disconnect):
                with self.assertRaises(asyncio.CancelledError):
                    await fixture.start_node(root)
            self.assertEqual(1,len(installed))
            path,public,head = installed[0]
            self.assertNotEqual(previous,public)
            self.assertNotIn("b",arbiter.network.membership_snapshot().view["members"])
            self.assertEqual(arbiter.network._head_summary(),head)
            with closing(sqlite3.connect(path)) as db, db:
                historical,owner = db.execute("""SELECT json_extract(receipt,'$.status'),
                    json_extract(command,'$.command.departure.public_key') FROM operations WHERE id=?""",
                    (receipt["operation_id"],)).fetchone()
                self.assertEqual(("committed",previous),(historical,owner))
                self.assertEqual(public,db.execute("""SELECT json_extract(value,'$.public_key') FROM local
                    WHERE namespace='network_contacts' AND key='b'""").fetchone()[0])
                removed = db.execute("DELETE FROM local WHERE namespace='network_join' AND key='pending'")
                self.assertEqual(1,removed.rowcount)
            new = await fixture.start_node(root)
            self.assertTrue(await new.network.probe())
            self.assertEqual(public,new.network.key.public)
            self.assertEqual(public,arbiter.network.membership_snapshot().view["members"]["b"]["public_key"])
            self.assertEqual(head["position"]+1,new.network._head_summary()["position"])
            self.assertEqual(arbiter.network._head_summary(),new.network._head_summary())
            self.assertEqual(1,len(preadmission_leave))
            self.assertIn(preadmission_leave[0],("not_member","not_joined"))
            self.assertEqual(receipt,new.store.operation_receipt(receipt["operation_id"]))
            current = await new.network.leave()
            self.assertEqual("committed",current["status"])
            self.assertNotEqual(receipt["operation_id"],current["operation_id"])
            self.assertEqual(current,await new.network.leave())
            for signed,expected,key in ((receipt,old,previous),(current,new,public)):
                command = witness.store.operation(signed["operation_id"])["command"]["command"]
                self.assertEqual(expected.config.node_id,verify(command["departure"],key)["node_id"])
            await new.close()
            with self.assertRaises(ResearchError) as departed_restart:
                await fixture.start_node(root)
            self.assertEqual("node_identity_mismatch",departed_restart.exception.code)

    async def test_late_decisions_for_a_readmitted_key_leave_its_previous_directory_at_departure(self):
        hosts = assembled.CheckpointRouteVariantTests()
        async with hosts.iroh_nodes() as (fixture,arbiter,old,witness):
            a,b = arbiter.network,old.network
            with disconnect_departure(a,b):
                lost = await b.leave()
            self.assertEqual("unknown",lost["status"])
            self.assertFalse(await b.probe())
            op = lost["operation_id"]
            receipt = a.store.operation_receipt(op)
            self.assertEqual(receipt,b.store.operation_receipt(op))
            boundary = b._head_summary()
            self.assertEqual("planned_departure",b.state.blocked_reason)
            self.assertNotIn("b",b.membership_snapshot().view["members"])
            # Keep the first application alive, with only one listener for this signing key at a time.
            await b.transport.close()
            path = self.replacement(fixture,arbiter,"same-key-new-directory",key=b.key_path)
            new = await fixture.start_node(path)
            self.assertNotEqual(old.root,new.root)
            self.assertEqual(b.key.public,new.network.key.public)
            self.assertTrue(await new.network.probe())
            entry = await hosts.note(arbiter,"research-after-same-key-readmission")
            record, = entry["result"]["record_ids"]
            self.assertEqual(entry,new.store.operation_receipt(entry["operation_id"]))
            p = boundary["position"]
            self.assertEqual(p+2,new.network._head_summary()["position"])
            decisions = [a.store.get_local("protocol_decisions",str(k)) for k in (p,p+1,p+2)]
            departed,readmitted,research = [verify(d["candidate"],a.key.public) for d in decisions]
            self.assertEqual(op,departed["operation_id"])
            self.assertEqual(b.key.public,readmitted["command"]["command"]["add"]["public_key"])
            self.assertEqual(entry["operation_id"],research["operation_id"])
            await new.close()
            await b.transport.start(b._handle)
            old_port = b.transport.contact()
            async def deliver(decision):
                return await a.rpc_contact("b",old_port,"decision",{"decision":decision})
            self.assertEqual(receipt,await deliver(decisions[0]))
            replies,heads = [],[]
            for subsequent in decisions[1:]:
                try:
                    replies.append((await deliver(subsequent))["status"])
                except ResearchError as exc:
                    replies.append(exc.code)
                heads.append(b._head_summary())
            ready = await b.probe()
            self.assertEqual([boundary,boundary],heads,f"Late deliveries returned {replies}, then probe returned {ready}")
            for reply in replies:
                self.assertIn(reply,("planned_departure","not_member"))
            self.assertNotIn("b",b.membership_snapshot().view["members"])
            self.assertFalse(ready)
            self.assertFalse(b.state.ready)
            self.assertIsNone(b.store.operation_receipt(readmitted["operation_id"]))
            self.assertIsNone(b.store.operation_receipt(entry["operation_id"]))
            self.assertIsNone(b.store.get_record("notes",record))
            self.assertEqual(receipt,await deliver(decisions[0]))
            self.assertEqual(receipt,await b.leave())

    async def test_departure_at_head_can_use_its_signed_certificate_when_the_journal_copy_is_missing(self):
        hosts = assembled.CheckpointRouteVariantTests()
        async with hosts.iroh_nodes() as (_,arbiter,old,witness):
            a,b = arbiter.network,old.network
            before = a.store.get_shared("protocol_head")
            with disconnect_departure(a,b):
                lost = await b.leave()
            self.assertEqual("unknown",lost["status"])
            op = lost["operation_id"]
            head = a.store.get_shared("protocol_head")
            position = str(head["position"])
            original = head["certificate"]
            self.assertEqual(original,a.store.get_local("protocol_decisions",position))
            a.store.delete_local("protocol_decisions",position)
            async def fetch():
                return await b.rpc("a","departure_confirmation",{"operation_id":op})
            self.assertEqual(original,await fetch())
            with self.assertRaises(ResearchError) as invalid_request:
                await b.rpc("a","departure_confirmation",[])
            self.assertEqual("invalid_operation",invalid_request.exception.code)
            broken = copy.deepcopy(original)
            broken["candidate"]["signature"] = ""
            lost_seal = copy.deepcopy(original)
            lost_seal["arbitration"]["signature"] = ""
            other_vote = {**original,"votes":before["certificate"]["votes"]}
            try:
                faults = {"earlier_head":before["certificate"],"candidate_signature":broken,
                          "arbitration_signature":lost_seal,"another_decisions_vote":other_vote,
                          "null_votes":{**original,"votes":None},"null_vote":{**original,"votes":[None]},
                          "invalid_member":{**original,"votes":[{"body":{"member":[]}}]}}
                for name,fault in faults.items():
                    with self.subTest(fault=name):
                        a.store.put_shared("protocol_head",{**head,"certificate":fault})
                        with self.assertRaises(ResearchError) as refused:
                            await fetch()
                        self.assertIn(refused.exception.code,{"decision_missing","decision_conflict","invalid_signature",
                                                              "invalid_certificate","invalid_vote","not_member"})
                        self.assertIsNone(b.store.operation_receipt(op))
            finally:
                a.store.put_shared("protocol_head",head)
            for malformed in (None,{},{"candidate":{"body":[]}}):
                with self.subTest(reply=malformed),patch.object(a,"_departure_confirmation",return_value=malformed):
                    self.assertFalse(await b.probe())
                    self.assertIn(b.state.blocked_reason,("invalid_certificate","invalid_signature"))
                    self.assertIsNone(b.store.operation_receipt(op))
            self.assertFalse(await b.probe())
            self.assertEqual(a.store.operation_receipt(op),b.store.operation_receipt(op))
            self.assertEqual("planned_departure",b.state.blocked_reason)


class PendingDepartureTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_voter_exit_uses_the_original_view_after_history_moves_on(self):
        fixture = network_fixtures.NetworkTests()
        await fixture.asyncSetUp()
        try:
            a = await fixture.add("a")
            b,c = await fixture.add("b",a),await fixture.add("c",a)
            historical = b.membership_snapshot().view
            async def all_voters(signed, *, deliveries, submitter=None):
                body = verify(signed,a.key.public).copy()
                del body["confirmation"]
                candidate = a.key.envelope(body)
                a.store.put_local("protocol","active",candidate)
                votes = [a.committer.prepare(candidate)]
                for peer in (b,c):
                    votes.append(await a.rpc(peer.node_id,"prepare",{"candidate":candidate}))
                self.assertEqual({"YES"},{vote["body"]["vote"] for vote in votes})
                decision = {"candidate":candidate,"votes":votes,"outcome":"committed",
                            "state_digest":votes[0]["body"]["state_digest"]}
                a.store.put_local("protocol_decisions",str(body["position"]),decision)
                return await a.committer._distribute(decision,candidate,deliveries=deliveries,submitter=submitter)
            with patch.object(a.committer,"_drive",all_voters),disconnect_departure(a,b):
                pending = await b.leave()
            self.assertEqual("unknown",pending["status"])
            op = pending["operation_id"]
            expected = a.store.operation_receipt(op)
            self.assertEqual("committed",expected["status"])
            await fixture.add("d",a)
            self.assertIsNone(a.store.get_local("protocol_views",str(historical["epoch"])))
            other = await fixture.write(a,"A later ordinary operation","after-legacy-leave")
            with patch.object(a.store,"operation",wraps=a.store.operation) as decode:
                for member,operation in ((c,op),(b,other["operation_id"])):
                    with self.assertRaises(ResearchError) as refused:
                        await member.rpc("a","departure_confirmation",{"operation_id":operation})
                    self.assertEqual("not_member",refused.exception.code)
                decode.assert_not_called()
            with self.assertRaises(ResearchError) as changed:
                await b.rpc("a","departure_confirmation",{"operation_id":op,"voting_view":a.membership_snapshot().view})
            self.assertEqual("invalid_certificate",changed.exception.code)
            requests = []
            rpc = b.rpc
            async def observe(member,method,payload):
                if method=="departure_confirmation":
                    requests.append(payload.copy())
                return await rpc(member,method,payload)
            queries = []
            a.store.db.set_trace_callback(queries.append)
            try:
                with patch.object(b,"rpc",observe):
                    self.assertFalse(await b.probe())
            finally:
                a.store.db.set_trace_callback(None)
            self.assertEqual([{"operation_id":op},{"operation_id":op,"voting_view":historical}],requests)
            self.assertEqual(expected,b.store.operation_receipt(op))
            self.assertEqual("planned_departure",b.state.blocked_reason)
            lookups = {sql for sql in queries if "FROM local" in sql and "$.candidate.body.operation_id" in sql}
            self.assertTrue(lookups)
            for sql in lookups:
                plan = [row[3] for row in a.store.db.execute("EXPLAIN QUERY PLAN "+sql)]
                self.assertTrue(any("SEARCH local USING INDEX" in step for step in plan),plan)
        finally:
            await fixture.asyncTearDown()

    async def test_recovered_rejection_keeps_the_node_active_for_probes_and_an_explicit_retry(self):
        for action in ("probe","leave"):
            with self.subTest(action=action):
                await self.recover_rejected_attempt(action)

    async def recover_rejected_attempt(self, action):
        fixture = network_fixtures.NetworkTests()
        await fixture.asyncSetUp()
        try:
            a = await fixture.add("a")
            b = await fixture.add("b",a)
            submit = b.state.submit_control_change
            async def begin_execution_before_exit(command, op):
                running = {"kind":"admit","execution_id":"running","instance_id":"worker","node_id":"b",
                    "role_id":"researcher","owner":"local","model_admission":{"model":"test-model",
                    "source":"test-controller","selection":"registered_host"}}
                self.assertEqual("committed",(await submit(running))["status"])
                return await submit(command,op)
            with patch.object(b.state,"submit_control_change",begin_execution_before_exit), \
                    disconnect_departure(a,b):
                pending = await b.leave()
            self.assertEqual("unknown",pending["status"])
            op = pending["operation_id"]
            expected = a.store.operation_receipt(op)
            self.assertEqual("rejected",expected["status"])
            self.assertIsNone(b.store.operation_receipt(op))
            # A peer with the old reply contract may return the actual signed negative decision.
            certificate = a.store.get_shared("protocol_head")["certificate"]
            self.assertEqual(op,verify(certificate["candidate"],a.key.public)["operation_id"])
            self.assertEqual("rejected",certificate["outcome"])
            with patch.object(a,"_departure_confirmation",return_value=certificate):
                if action=="leave":
                    self.assertEqual(expected,await b.leave())
                self.assertTrue(await b.probe())
            self.assertEqual(expected,b.store.operation_receipt(op))
            self.assertTrue(b.state.ready)
            self.assertFalse(b.transport.closed)
            self.assertIn("b",a.membership_snapshot().view["members"])
            self.assertEqual("committed",(await submit({"kind":"end_execution","execution_id":"running"}))["status"])
            final = await b.leave()
            self.assertEqual("committed",final["status"])
            self.assertNotEqual(op,final["operation_id"])
        finally:
            await fixture.asyncTearDown()
