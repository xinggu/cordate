import asyncio
import time
import unittest
from unittest.mock import patch

from cordate.errors import ResearchError
from cordate.network.node import HEARTBEAT_CONCURRENCY
import test_network as network_fixtures


class ExecutionLeaseHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = network_fixtures.NetworkTests()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)

    async def test_first_partition_does_not_stop_independent_renewals(self):
        arbiter = await self.fixture.add("a", heartbeat_interval=.02)
        healthy_first = await self.fixture.add("b", arbiter)
        lost = await self.fixture.add("lost", arbiter)
        healthy_last = await self.fixture.add("z", arbiter)
        arbiter._heartbeat_task.cancel()
        await asyncio.gather(arbiter._heartbeat_task, return_exceptions=True)
        for node in (healthy_first, lost, healthy_last):
            result = await node.state.submit_control_change({
                "kind": "admit", "node_id": node.node_id, "role_id": "researcher", "owner": "local",
                "execution_id": "work-" + node.node_id, "instance_id": "slot-" + node.node_id,
                "tokens_reservation": 10, "model_admission": {
                    "model": "test-model", "source": "test-controller", "selection": "registered_host",
                },
            })
            self.assertEqual("committed", result["status"])

        view = arbiter.committer.view()
        offline = {f"lab-{i:03}": f"{i:064x}" for i in range(11 * HEARTBEAT_CONCURRENCY)}
        for member, key in offline.items():
            contact = dict(arbiter.contacts["a"], endpoint_id=key, public_key=key)
            view["members"][member] = {"contact": contact, "public_key": key}
        for node in (arbiter, healthy_first, lost, healthy_last):
            node.store.put_shared("network_view", view)
            node._refresh_contacts(node.membership_snapshot())

        start = now = arbiter._clock()
        arbiter._clock = lambda: now
        for member, entry in view["members"].items():
            arbiter._record_liveness(member, entry["public_key"], True, persist=False, observed=(now, time.time()))
        blocked, release = asyncio.Event(), asyncio.Event()
        critical_seen = {}
        normal_offline = set()
        rpc = arbiter.rpc

        async def partition(member, method, payload, *, lease_heartbeat=False):
            if method == "status":
                if lease_heartbeat:
                    self.assertNotIn(member, offline)
                    if member == "lost":
                        raise ResearchError("peer_unreachable", "The fixture's owner is offline")
                    critical_seen.setdefault(member, []).append(now - start)
                elif member in offline or member == "lost":
                    normal_offline.add(member)
                    if len(normal_offline) >= HEARTBEAT_CONCURRENCY:
                        blocked.set()
                    await release.wait()
                    raise ResearchError("peer_unreachable", "The fixture's route timed out")
            if lease_heartbeat:
                return await rpc(member, method, payload, lease_heartbeat=True)
            return await rpc(member, method, payload)

        self.assertFalse(arbiter._unavailable.intersection(offline))
        with patch.object(arbiter, "rpc", side_effect=partition):
            bulk = asyncio.create_task(arbiter.probe(limit_replica_retries=True))
            try:
                await asyncio.wait_for(blocked.wait(), 2)
                for elapsed in (11, 22, 33):
                    now = start + elapsed
                    async with asyncio.timeout(2):
                        while any(arbiter._last_seen[name] != now for name in ("b", "z")):
                            await asyncio.sleep(.005)
                    self.assertFalse(bulk.done())
                    self.assertEqual(HEARTBEAT_CONCURRENCY, len(normal_offline))
            finally:
                release.set()
                await asyncio.wait_for(bulk, 5)
        self.assertEqual({"b": [11, 22, 33], "z": [11, 22, 33]}, critical_seen)
        for member in ("b", "z"):
            self.assertFalse(arbiter.state._control()["executions"]["work-" + member].get("fenced"))
            self.assertIn("slot-" + member, arbiter.state._control()["slots"])
        self.assertTrue(arbiter.state._control()["executions"]["work-lost"]["fenced"])
        self.assertNotIn("slot-lost", arbiter.state._control()["slots"])
        self.assertEqual(30, arbiter.state._control()["budget"]["reserved_tokens"])

    async def test_close_drains_pending_lease_probe_before_releasing_the_store(self):
        arbiter = await self.fixture.add("a", heartbeat_interval=.02)
        peer = await self.fixture.add("b", arbiter)
        arbiter._heartbeat_task.cancel()
        await asyncio.gather(arbiter._heartbeat_task, return_exceptions=True)
        receipt = await peer.state.submit_control_change({
            "kind": "admit", "node_id": "b", "role_id": "researcher", "owner": "local",
            "execution_id": "pending", "instance_id": "slot", "tokens_reservation": 10,
            "model_admission": {"model": "test-model", "source": "test-controller", "selection": "registered_host"},
        })
        self.assertEqual("committed", receipt["status"])
        now = arbiter._clock()
        arbiter._clock = lambda: now + 11
        entered, cancelled, release = (asyncio.Event() for _ in range(3))
        rpc = arbiter.rpc

        async def held(member, method, payload, *, lease_heartbeat=False):
            if lease_heartbeat:
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
                    await release.wait()
                    self.assertIsNotNone(arbiter.store.get_shared("network_view"))
            return await rpc(member, method, payload)

        with patch.object(arbiter, "rpc", side_effect=held):
            await asyncio.wait_for(entered.wait(), 2)
            closing = asyncio.create_task(arbiter.close())
            try:
                await asyncio.wait_for(cancelled.wait(), 2)
                self.assertFalse(closing.done())
            finally:
                release.set()
                await asyncio.wait_for(closing, 2)
        self.assertTrue(arbiter._lease_heartbeat_task.done())

    async def test_late_normal_failure_cannot_hide_newer_signed_observation(self):
        arbiter = await self.fixture.add("a")
        await self.fixture.add("b", arbiter)
        membership = arbiter.membership_snapshot()
        previous = arbiter._last_seen["b"]
        now = previous
        arbiter._clock = lambda: now
        delayed, release = asyncio.Event(), asyncio.Event()
        rpc = arbiter.rpc

        async def overlap(member, method, payload, *, lease_heartbeat=False):
            if lease_heartbeat:
                return await rpc(member, method, payload, lease_heartbeat=True)
            delayed.set()
            await release.wait()
            raise ResearchError("peer_unreachable", "The earlier request timed out")

        with patch.object(arbiter, "rpc", side_effect=overlap):
            old = asyncio.create_task(arbiter._observe_probe(
                "b", membership, {"probe": True, "challenge": "old"}, verify_lease=True))
            try:
                await asyncio.wait_for(delayed.wait(), 2)
                now = previous + 11
                proof, error = await arbiter._observe_probe(
                    "b", membership, {"probe": True, "challenge": "new"},
                    verify_lease=True, lease_heartbeat=True)
                self.assertIsNone(error)
                self.assertEqual("new", proof["challenge"])
            finally:
                release.set()
                await asyncio.wait_for(old, 2)
        self.assertEqual(now, arbiter._last_seen["b"])
        self.assertNotIn("b", arbiter._unavailable)

    async def test_reply_from_an_older_membership_cannot_renew_lease(self):
        arbiter = await self.fixture.add("a")
        await self.fixture.add("b", arbiter)
        membership = arbiter.membership_snapshot()
        answered, release = asyncio.Event(), asyncio.Event()
        rpc = arbiter.rpc

        async def delayed(member, method, payload, *, lease_heartbeat=False):
            if not lease_heartbeat:
                return await rpc(member, method, payload)
            proof = await rpc(member, method, payload, lease_heartbeat=True)
            answered.set()
            await release.wait()
            return proof

        with patch.object(arbiter, "rpc", side_effect=delayed):
            probe = asyncio.create_task(arbiter._observe_probe(
                "b", membership, {"probe": True, "challenge": "old-view"},
                verify_lease=True, lease_heartbeat=True))
            try:
                await asyncio.wait_for(answered.wait(), 2)
                await self.fixture.add("c", arbiter)
                self.assertIsNot(membership, arbiter.membership_snapshot())
                seen = arbiter._last_seen["b"]
            finally:
                release.set()
                proof, error = await asyncio.wait_for(probe, 2)
        self.assertIsNone(proof)
        self.assertEqual("synchronization_required", error)
        self.assertEqual(seen, arbiter._last_seen["b"])

    async def test_late_priority_proof_does_not_make_other_renewals_wait_for_ordering(self):
        arbiter = await self.fixture.add("a", heartbeat_interval=.02)
        b = await self.fixture.add("b", arbiter)
        c = await self.fixture.add("c", arbiter)
        arbiter._heartbeat_task.cancel()
        await asyncio.gather(arbiter._heartbeat_task, return_exceptions=True)
        for peer in (b, c):
            receipt = await peer.state.submit_control_change({
                "kind":"admit", "node_id":peer.node_id, "role_id":"researcher", "owner":"local",
                "execution_id":"work-" + peer.node_id, "instance_id":"slot-" + peer.node_id,
                "tokens_reservation":10, "model_admission":{
                    "model":"test-model", "source":"test-controller", "selection":"registered_host",
                },
            })
            self.assertEqual("committed", receipt["status"])
        start = arbiter._clock()
        now = start + 11
        arbiter._clock = lambda: now
        for peer, offset in ((b, 0), (c, 10)):
            arbiter._record_liveness(peer.node_id, peer.key.public, True, persist=False,
                                     observed=(start + offset, time.time()))
        answered, release = asyncio.Event(), asyncio.Event()
        rpc = arbiter.rpc

        async def status(member, method, payload, *, lease_heartbeat=False):
            if not lease_heartbeat:
                return await rpc(member, method, payload)
            reply = await rpc(member, method, payload, lease_heartbeat=True)
            if member == "b":
                answered.set()
                await release.wait()
            return reply

        with (patch("cordate.network.node.LEASE_HEARTBEAT_SLOTS", 1),
              patch.object(arbiter, "rpc", side_effect=status)):
            async with arbiter.committer.lock:
                try:
                    await asyncio.wait_for(answered.wait(), 2)
                    now = start + 31
                    release.set()
                    async with asyncio.timeout(2):
                        while arbiter._last_seen["c"] != now:
                            await asyncio.sleep(.005)
                    self.assertEqual(start, arbiter._last_seen["b"])
                finally:
                    release.set()
            proof, reason = await arbiter._observe_probe(
                "b", arbiter.membership_snapshot(), {"probe":True, "challenge":"expiry"},
                verify_lease=True)
        self.assertIsNone(reason)
        self.assertEqual("expiry", proof["challenge"])
        self.assertTrue(arbiter.state._control()["executions"]["work-b"]["fenced"])
        self.assertFalse(arbiter.state._control()["executions"]["work-c"].get("fenced"))
