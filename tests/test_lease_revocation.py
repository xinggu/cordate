"""An expired execution stays fenced across late, authenticated heartbeats."""

import unittest
from unittest.mock import patch

import test_network as fixtures
from cordate.errors import ResearchError
from cordate.network.node import LEASE_SECONDS
from cordate.util import digest, new_id


class LeaseRevocationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.NetworkTests()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        self.arbiter = await self.fixture.add("a")
        self.owner = await self.fixture.add("b", self.arbiter)

    async def admit(self, owner, execution, slot):
        command = {"kind": "admit", "node_id": owner.node_id, "role_id": "researcher", "owner": "local",
                   "execution_id": execution, "instance_id": slot, "tokens_reservation": 10,
                   "model_admission": {"model": "test-model", "source": "test-controller",
                                       "selection": "registered_host"}}
        self.assertEqual("committed", (await owner.state.submit_control_change(command))["status"])

    def expiry_receipts(self):
        store = self.arbiter.store
        return [store.operation_receipt(operation) for (operation,) in store.db.execute(
            "SELECT id FROM operations WHERE json_extract(command, '$.command.kind')='expire_leases' ORDER BY rowid"
        )]

    async def test_pending_candidate_keeps_late_lease_expired_while_other_members_renew(self):
        arbiter, owner = self.arbiter, self.owner
        healthy = await self.fixture.add("c", arbiter)
        idle = await self.fixture.add("d", arbiter)
        self.assertTrue(await arbiter.probe())
        await self.admit(owner, "prior", "prior-slot")
        await self.admit(healthy, "on-time", "healthy-slot")
        late = max(arbiter._last_seen[peer] for peer in ("b", "c", "d")) + LEASE_SECONDS + 1
        now = late - LEASE_SECONDS / 2
        arbiter._clock = lambda: now
        result, reason = await arbiter._observe_probe(
            "c", arbiter.membership_snapshot(), {"challenge": new_id("heartbeat"), "probe": True}, verify_lease=True
        )
        self.assertIsNone(reason)
        self.assertIsNotNone(result)

        change = {"kind": "config_update", "publication": {}, "append_policy_only": True}
        publication = {"kind": "control", "owner": "shared", "command": change, "operation_id": "pending-config",
                       "common_version": arbiter.state.common_version, "intent_hash": digest(change)}

        async def edit_started(metadata):
            arbiter.local_config_editing = True

        with patch.object(arbiter, "_refresh_publication_stage", side_effect=edit_started):
            async with arbiter.committer.ordered() as deliveries:
                pending = await arbiter.committer.coordinate(publication, "pending-config", deliveries=deliveries)
        self.assertEqual("pending", pending["status"])
        self.assertEqual("pending-config", arbiter.store.get_local("protocol", "active")["body"]["operation_id"])

        now = late
        seen = arbiter._last_seen[owner.node_id]
        stored = arbiter.store.get_local("last_heartbeat", owner.node_id)
        for _ in range(2):
            self.assertTrue(await arbiter.probe())
            self.assertEqual(seen, arbiter._last_seen[owner.node_id])
            self.assertEqual(stored, arbiter.store.get_local("last_heartbeat", owner.node_id))
            self.assertEqual(now, arbiter._last_seen[healthy.node_id])
            self.assertEqual(now, arbiter._last_seen[idle.node_id])
            self.assertEqual([], self.expiry_receipts())

        budget = {"kind": "reserve_more", "execution_id": "prior", "tokens_reservation": 5}
        while_pending = await owner.state.submit_control_change(budget, "extra-budget")
        self.assertEqual("unknown", while_pending["status"])
        self.assertIsNone(arbiter.store.operation_receipt("extra-budget"))

        arbiter.local_config_editing = False
        with patch.object(arbiter, "_refresh_publication_stage", side_effect=ResearchError(
                "publication_not_verified", "Candidate validation failed in the test")):
            await arbiter.committer.recover()
        self.assertEqual("rejected", arbiter.store.operation_receipt("pending-config")["status"])

        self.assertTrue(await arbiter.probe())
        self.assertEqual(now, arbiter._last_seen[owner.node_id])
        self.assertNotEqual(stored, arbiter.store.get_local("last_heartbeat", owner.node_id))
        control = arbiter.state._control()
        self.assertTrue(control["executions"]["prior"]["fenced"])
        self.assertFalse(control["executions"]["on-time"].get("fenced", False))
        self.assertNotIn("prior-slot", control["slots"])
        self.assertEqual(20, control["budget"]["reserved_tokens"])
        (expiry,) = self.expiry_receipts()
        self.assertEqual("committed", expiry["status"])
        self.assertEqual(["prior"], expiry["result"]["fenced"])
        self.assertEqual("rejected", (await owner.state.submit_control_change(budget, "extra-budget"))["status"])
        await self.admit(owner, "fresh", "fresh-slot")
        self.assertEqual(30, arbiter.state._control()["budget"]["reserved_tokens"])

    async def test_rejected_fence_keeps_the_original_observation(self):
        arbiter, owner = self.arbiter, self.owner
        await self.admit(owner, "prior", "prior-slot")
        last = arbiter._last_seen[owner.node_id]
        stored = arbiter.store.get_local("last_heartbeat", owner.node_id)
        now = last + LEASE_SECONDS
        arbiter._clock = lambda: now
        evaluate = arbiter.state.evaluate

        def refuse_fence(command, **kwargs):
            if command.get("command", {}).get("kind") == "expire_leases":
                raise ResearchError("invalid_operation", "Fence rejected in the test")
            return evaluate(command, **kwargs)

        with patch.object(arbiter.state, "evaluate", side_effect=refuse_fence):
            result, reason = await arbiter._observe_probe(
                owner.node_id, arbiter.membership_snapshot(), {"challenge": new_id("heartbeat"), "probe": True},
                verify_lease=True,
            )
        self.assertIsNone(result)
        self.assertEqual("lease_revocation_pending", reason)
        self.assertEqual(last, arbiter._last_seen[owner.node_id])
        self.assertEqual(stored, arbiter.store.get_local("last_heartbeat", owner.node_id))
        (rejected,) = self.expiry_receipts()
        self.assertEqual("rejected", rejected["status"])

        budget = {"kind": "reserve_more", "execution_id": "prior", "tokens_reservation": 5}
        with patch.object(arbiter.state, "evaluate", side_effect=refuse_fence):
            blocked = await owner.state.submit_control_change(budget, "extra-budget")
        self.assertEqual("unknown", blocked["status"])
        self.assertEqual("lease_revocation_pending", blocked["error"]["code"])
        self.assertEqual(10, arbiter.state._control()["budget"]["reserved_tokens"])

        self.assertTrue(await arbiter.probe())
        self.assertTrue(arbiter.state._control()["executions"]["prior"]["fenced"])
        self.assertEqual(now, arbiter._last_seen[owner.node_id])

    async def test_recovering_settlement_can_remove_all_due_resources_before_renewal(self):
        arbiter, owner = self.arbiter, self.owner
        await self.admit(owner, "prior", "prior-slot")
        settle = {"kind": "settle", "execution_id": "prior", "finished": True, "report_seq": 1,
                  "usage": {"tokens": 5, "execution_seconds": 1}, "release_claim": True, "release_slot": True}
        with patch.object(arbiter.committer, "_distribute", side_effect=ResearchError("interrupted", "Test restart")):
            pending = await owner.state.submit_control_change(settle, "pending-settlement")
        self.assertEqual("unknown", pending["status"])
        self.assertIsNone(arbiter.store.operation_receipt("pending-settlement"))

        now = arbiter._last_seen[owner.node_id] + LEASE_SECONDS + 1
        arbiter._clock = lambda: now
        self.assertTrue(await arbiter.probe())
        self.assertEqual(now, arbiter._last_seen[owner.node_id])
        self.assertEqual("committed", arbiter.store.operation_receipt("pending-settlement")["status"])
        self.assertEqual([], self.expiry_receipts())
        control = arbiter.state._control()
        self.assertTrue(control["executions"]["prior"]["finished"])
        self.assertNotIn("prior-slot", control["slots"])
        self.assertEqual((0, 5), (control["budget"]["reserved_tokens"], control["budget"]["used_tokens"]))
