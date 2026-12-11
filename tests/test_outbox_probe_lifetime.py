"""A delayed submission must preserve the latest liveness evidence and its original receipt."""
import asyncio
from contextlib import asynccontextmanager
import unittest
from unittest.mock import patch

import test_network as fixtures
from cordate.errors import ResearchError
from cordate.models import Principal


class OutboxProbeLifetimeTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def pair(self, mode, *, interval=3600):
        fixture = fixtures.NetworkTests()
        await fixture.asyncSetUp()

        def enable(config):
            config.states["discussion"]["offline_append"] = True

        try:
            a = await fixture.add("a", mode=mode, mutate=enable)
            b = await fixture.add("b", a, mode=mode, mutate=enable, heartbeat_interval=interval)
            yield fixture, a, b
        finally:
            await fixture.asyncTearDown()

    async def test_scheduled_heartbeat_detects_partition_and_replaces_stalled_replay_once(self):
        for mode in ("centralized", "decentralized"):
            with self.subTest(mode=mode):
                async with self.pair(mode, interval=.12) as (fixture, a, b):
                    a.transport.blocked.add(b.key.public)
                    self.assertFalse(await b.probe())
                    saved = await fixture.write(b, "pending result", "draft")
                    self.assertEqual("saved_locally", saved["status"])
                    entered, cancelled, release, retried = (asyncio.Event() for _ in range(4))
                    sends = []
                    rpc = b.rpc

                    async def hold_first(peer, method, payload):
                        if method == "submit":
                            sends.append(payload["operation_id"])
                            if len(sends) == 1:
                                entered.set()
                                try:
                                    await release.wait()
                                except asyncio.CancelledError:
                                    cancelled.set()
                                    await release.wait()
                                    raise ResearchError("peer_unreachable", "Old reply arrived after reconnect")
                            result = await rpc(peer, method, payload)
                            retried.set()
                            return result
                        return await rpc(peer, method, payload)

                    with patch.object(b, "rpc", hold_first):
                        try:
                            a.transport.blocked.clear()
                            await asyncio.wait_for(entered.wait(), 3)
                            self.assertTrue(b.state.ready)
                            a.transport.blocked.add(b.key.public)
                            await asyncio.wait_for(cancelled.wait(), 3)
                            self.assertFalse(b.state.ready)
                            self.assertEqual("arbiter_unreachable", b.state.blocked_reason)
                            self.assertIsNone(a.store.operation_receipt("draft"))
                            # Hold the next tick. Only the signed probes below can schedule a replacement.
                            b._heartbeat_task.cancel()
                            await b._heartbeat_task
                            a.transport.blocked.clear()
                            for _ in range(2):
                                self.assertTrue(await b.probe(wait_for_outbox=False))
                            self.assertEqual(["draft"], sends)
                            release.set()
                            await asyncio.wait_for(retried.wait(), 3)
                        finally:
                            release.set()
                    self.assertTrue(b.state.ready)
                    self.assertEqual(["draft", "draft"], sends)
                    receipt = b.store.operation_receipt("draft")
                    self.assertEqual([saved["record_id"]], receipt["result"]["record_ids"])
                    self.assertEqual(receipt, a.store.operation_receipt("draft"))
                    self.assertEqual(1, len(a.store.list_records("discussion")))
                    self.assertFalse(b.store.list_local("network_outbox"))

    async def test_foreground_retries_and_replay_share_one_sender_and_independent_receipts(self):
        for mode in ("centralized", "decentralized"):
            with self.subTest(mode=mode):
                async with self.pair(mode) as (fixture, a, b):
                    entered, release = asyncio.Event(), asyncio.Event()
                    rpc = b.rpc
                    sends = []

                    async def hold(peer, method, payload):
                        if method == "submit":
                            sends.append(payload["operation_id"])
                            entered.set()
                            await release.wait()
                        return await rpc(peer, method, payload)

                    async def first_caller():
                        receipt = await fixture.write(b, "entry", "shared-id")
                        receipt["result"]["record_ids"].clear()
                        return receipt

                    with patch.object(b, "rpc", hold):
                        first = asyncio.create_task(first_caller())
                        observers = []
                        try:
                            await asyncio.wait_for(entered.wait(), 2)
                            observers = [asyncio.create_task(fixture.write(b, "entry", "shared-id")) for _ in range(3)]
                            probe = asyncio.create_task(b.probe())
                            observers.append(probe)
                            await asyncio.sleep(0)
                            observers[0].cancel()
                            probe.cancel()
                            for observer in (observers[0], probe):
                                with self.assertRaises(asyncio.CancelledError):
                                    await observer
                            self.assertIsNotNone(b._outbox_task)
                            with self.assertRaises(ResearchError) as conflict:
                                await fixture.write(b, "different entry", "shared-id")
                            self.assertEqual("operation_conflict", conflict.exception.code)
                            self.assertEqual(["shared-id"], sends)
                        finally:
                            release.set()
                            results = await asyncio.gather(first, *observers, return_exceptions=True)
                    expected = a.store.operation_receipt("shared-id")
                    self.assertEqual("committed", expected["status"])
                    self.assertEqual([], results[0]["result"]["record_ids"])
                    self.assertEqual(1, len(expected["result"]["record_ids"]))
                    self.assertEqual(expected, results[2])
                    self.assertEqual(expected, results[3])
                    self.assertEqual(expected, b.store.operation_receipt("shared-id"))
                    self.assertEqual(["shared-id"], sends)
                    self.assertEqual(1, len(a.store.list_records("discussion")))

    async def test_confirmed_receipts_survive_lost_reply_and_a_later_outage(self):
        for mode in ("centralized", "decentralized"):
            with self.subTest(mode=mode):
                async with self.pair(mode) as (fixture, a, b):
                    grant = {"kind": "admit", "execution_id": "job", "instance_id": "worker", "node_id": "b",
                             "role_id": "researcher", "owner": "local", "tokens_reservation": 10,
                             "model_admission": {"model": "test-model", "source": "test-controller",
                                                 "selection": "registered_host"}}
                    self.assertEqual("committed", (await b.state.submit_control_change(grant))["status"])
                    bill = {"kind": "settle", "execution_id": "job", "finished": True, "report_seq": 1,
                            "usage": {"tokens": 7, "execution_seconds": 1}, "release_claim": False,
                            "release_slot": False}
                    actor = Principal("test-project", "b", "researcher", "writer")
                    rpc = b.rpc
                    sends = []

                    async def lose_reply(peer, method, payload):
                        result = await rpc(peer, method, payload)
                        if method != "submit":
                            return result
                        op = payload["operation_id"]
                        sends.append(op)
                        self.assertEqual(result, b.store.operation_receipt(op))
                        if op == "bill":
                            a.transport.blocked.add(b.key.public)
                            self.assertFalse(await b.probe())
                        raise ResearchError("peer_unreachable", "Reply lost after decision delivery")

                    with patch.object(b, "rpc", lose_reply):
                        note = await fixture.write(b, "recorded once", "note")
                        self.assertTrue(b.state.ready)
                        denied = await b.state.call("append", {"material": "facts", "entry": {
                            "domain": {"statement": "unreviewed", "support_refs": []}}}, actor, "denied")
                        self.assertTrue(b.state.ready)
                        settled = await b.state.submit_control_change(bill, "bill")
                        self.assertFalse(b.state.ready)
                        self.assertEqual(settled, await b.state.submit_control_change(bill, "bill"))
                    self.assertEqual(["note", "denied", "bill"], sends)
                    for op, status, receipt in (("note", "committed", note), ("denied", "rejected", denied),
                                                ("bill", "committed", settled)):
                        self.assertEqual(status, receipt["status"])
                        self.assertEqual(a.store.operation_receipt(op), receipt)
                        self.assertEqual(b.store.operation_receipt(op), receipt)
                    self.assertFalse(b.store.list_local("network_outbox"))
                    self.assertEqual(7, a.state._control()["budget"]["used_tokens"])
                    self.assertEqual(7, b.state._control()["budget"]["used_tokens"])

    async def test_ambiguous_older_submission_preserves_newer_positive_heartbeat(self):
        for mode in ("centralized", "decentralized"):
            with self.subTest(mode=mode):
                async with self.pair(mode) as (fixture, a, b):
                    entered, release = asyncio.Event(), asyncio.Event()
                    rpc = b.rpc
                    attempts = []

                    async def ambiguous(peer, method, payload):
                        if method == "submit":
                            attempts.append(payload["operation_id"])
                            if len(attempts) == 1:
                                entered.set()
                                await release.wait()
                                raise ResearchError("peer_unreachable", "First attempt did not reach arbiter")
                        return await rpc(peer, method, payload)

                    with patch.object(b, "rpc", ambiguous):
                        owner = asyncio.create_task(fixture.write(b, "queued", "op"))
                        try:
                            await asyncio.wait_for(entered.wait(), 2)
                            self.assertTrue(await b.probe(wait_for_outbox=False))
                            replay = b._outbox_task
                            await asyncio.sleep(0)
                        finally:
                            release.set()
                            receipt = await owner
                        await replay
                        self.assertEqual("saved_locally", receipt["status"])
                        self.assertTrue(b.state.ready)
                        self.assertIsNone(a.store.operation_receipt("op"))
                        self.assertEqual(["op"], attempts)
                        self.assertTrue(await b.probe())
                    self.assertEqual(["op", "op"], attempts)
                    self.assertEqual([receipt["record_id"]], a.store.operation_receipt("op")["result"]["record_ids"])
                    self.assertEqual(a.store.operation_receipt("op"), b.store.operation_receipt("op"))

    async def test_close_waits_for_cancelled_replay_and_foreground_observer_keeps_queued_id(self):
        for mode in ("centralized", "decentralized"):
            with self.subTest(mode=mode):
                async with self.pair(mode) as (fixture, a, b):
                    a.transport.blocked.add(b.key.public)
                    saved = await fixture.write(b, "durable note", "held")
                    self.assertEqual("saved_locally", saved["status"])
                    a.transport.blocked.clear()
                    entered, cancelled, release = (asyncio.Event() for _ in range(3))
                    rpc = b.rpc
                    sends = []

                    async def delayed(peer, method, payload):
                        if method == "submit":
                            sends.append(payload["operation_id"])
                            entered.set()
                            try:
                                await release.wait()
                            except asyncio.CancelledError:
                                cancelled.set()
                                await release.wait()
                                raise ResearchError("peer_unreachable", "Transport cleanup completed")
                        return await rpc(peer, method, payload)

                    with patch.object(b, "rpc", delayed):
                        checking = asyncio.create_task(b.probe())
                        observer = closing = None
                        try:
                            await asyncio.wait_for(entered.wait(), 2)
                            observer = asyncio.create_task(fixture.write(b, "durable note", "held"))
                            await asyncio.sleep(0)
                            closing = asyncio.create_task(b.close())
                            await asyncio.wait_for(cancelled.wait(), 2)
                            self.assertFalse(closing.done())
                            self.assertFalse(observer.done())
                            self.assertFalse(b.state.ready)
                            self.assertIsNotNone(b._lock_fd)
                        finally:
                            release.set()
                            await checking
                            if closing is not None:
                                await closing
                            if observer is not None:
                                observed = await observer
                    self.assertEqual(["held"], sends)
                    self.assertEqual(saved, observed)
                    self.assertEqual(saved["record_id"], b.store.operation("held")["command"]["record_id"])
                    self.assertEqual({"held"}, set(b.store.list_local("network_outbox")))
                    self.assertIsNone(a.store.operation_receipt("held"))
                    self.assertIsNone(b._outbox_task)
                    self.assertFalse(b.committer._submitting)
                    self.assertIsNone(b._lock_fd)
