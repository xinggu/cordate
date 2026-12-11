"""Worker isolation regressions using the real runtime and SQLite state.

Provider adapters are controlled test transports. No test calls a vendor API or
claims that an unknown execution is safe to submit again.
"""

from __future__ import annotations

import asyncio
import copy
import unittest

from cordate_executors.driver import Driver


class ControlledAdapter:
    def __init__(self, capabilities, *, capability_error=False, wait_for_cancel=False):
        self._capabilities = dict(capabilities)
        self.capability_error = capability_error
        self.wait_for_cancel = wait_for_cancel
        self.capability_calls = 0
        self.runs = 0
        self.recoveries = 0
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def capabilities(self):
        self.capability_calls += 1
        if self.capability_error:
            raise ValueError("deliberate worker initialization failure")
        return dict(self._capabilities)

    async def preflight(self, model):
        return await self.capabilities()

    async def run(self, spec, context):
        self.runs += 1
        await context.emit(
            {"type": "started", "handle": "provider:" + spec["execution_id"]}
        )
        self.started.set()
        if self.wait_for_cancel:
            await self.cancelled.wait()
        else:
            await asyncio.sleep(0.001)
        return {
            "reason": "stopped" if self.wait_for_cancel else "completed",
            "ended_confirmed": True,
            "usage": {"tokens": 10, "execution_seconds": 0.01},
        }

    async def recover(self, spec, context):
        self.recoveries += 1
        raise AssertionError("This test must not invoke an unverified remote recovery")

    async def cancel(self, execution_id):
        self.cancelled.set()
        return True

    async def close(self):
        pass


class WorkerIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Import locally so unittest does not discover the fixture's test class
        # again as part of this module.
        from test_runtime import CAPS, RuntimeTests

        self.fixture = RuntimeTests()
        await self.fixture.asyncSetUp()
        self.capabilities = {**CAPS, "stream_recovery": True}
        f = self.fixture
        f.project["executors"] = {
            "isolated": {"kind": "custom_api", "api_key_env": "FIXTURE_ISOLATED"},
            "healthy": {"kind": "custom_api", "api_key_env": "FIXTURE_HEALTHY"},
        }
        groups = f.project["deployment"]["instance_groups"]
        groups["workers"]["executor"] = "isolated"
        groups["healthy"] = copy.deepcopy(groups["workers"])
        groups["healthy"]["executor"] = "healthy"
        f.role["execution"] = {"mode": "single_round", "loop": {"max_cycles": 3}}
        await f.reload()
        self.isolated_id = f.iid
        self.healthy_id = next(
            i["instance_id"]
            for i in f.runtime.list_instances()
            if i["group_id"] == "healthy"
        )
        self.driver = None
        self.scheduler = None
        self.stop = asyncio.Event()

    async def asyncTearDown(self):
        self.stop.set()
        if self.scheduler is not None and not self.scheduler.done():
            self.scheduler.cancel()
        if self.scheduler is not None:
            await asyncio.gather(self.scheduler, return_exceptions=True)
        if self.driver is not None:
            await self.driver.close()
        await self.fixture.tools.aclose()
        await self.fixture.asyncTearDown()

    def make_driver(self, isolated=None, healthy=None):
        self.isolated = isolated or ControlledAdapter(self.capabilities)
        self.healthy = healthy or ControlledAdapter(self.capabilities)
        f = self.fixture

        def factory(config):
            return (
                self.isolated
                if config["api_key_env"] == "FIXTURE_ISOLATED"
                else self.healthy
            )

        self.driver = Driver(f.config, f.runtime, f.tools, adapter_factory=factory)
        return self.driver

    def start_scheduler(self):
        self.scheduler = asyncio.create_task(
            self.driver.run_forever(self.stop, poll_interval=0.01)
        )

    async def until(self, predicate, timeout=6):
        async def check():
            while not predicate():
                if self.scheduler is not None and self.scheduler.done():
                    await self.scheduler
                    self.fail("The scheduler exited before the expected worker outcome")
                await asyncio.sleep(0.01)

        await asyncio.wait_for(check(), timeout)

    def cycles(self, instance_id):
        return self.fixture.runtime._instance(instance_id)["cycles"]

    async def finish_scheduler(self):
        self.stop.set()
        await asyncio.wait_for(self.scheduler, 2)

    async def test_initialization_exception_does_not_stop_healthy_worker_cycles(self):
        broken = ControlledAdapter(self.capabilities, capability_error=True)
        self.make_driver(isolated=broken)
        self.start_scheduler()
        await self.until(lambda: self.cycles(self.healthy_id) >= 3)
        await self.finish_scheduler()

        self.assertGreaterEqual(broken.capability_calls, 1)
        self.assertEqual(0, broken.runs)
        self.assertEqual(3, self.healthy.runs)
        self.assertIsNone(
            self.fixture.runtime._instance(self.isolated_id)["current_execution"]
        )
        self.assertIsNone(getattr(self.driver, "scheduler_error", None))

    async def test_failed_workers_continue_configured_rounds_without_overlap(self):
        class FailedAdapter(ControlledAdapter):
            active = 0
            max_active = 0

            async def run(adapter, spec, context):
                adapter.active += 1
                adapter.max_active = max(adapter.max_active, adapter.active)
                try:
                    result = await super().run(spec, context)
                    return {
                        **result,
                        "reason": "failed",
                        "error": {"code": "worker_business_error"},
                    }
                finally:
                    adapter.active -= 1

        failing = FailedAdapter(self.capabilities)
        self.make_driver(isolated=failing)
        self.start_scheduler()
        await self.until(
            lambda: self.cycles(self.isolated_id) >= 3
            and self.cycles(self.healthy_id) >= 3
        )
        await self.finish_scheduler()
        self.assertEqual((3, 3), (failing.runs, self.healthy.runs))
        self.assertEqual(1, failing.max_active)
        self.assertEqual(0, self.fixture.runtime._instance(self.isolated_id)["attempt"])

    async def test_exited_worker_with_missing_usage_continues_without_erasing_reservation(
        self,
    ):
        class UnmeteredAdapter(ControlledAdapter):
            async def run(adapter, spec, context):
                result = await super().run(spec, context)
                return {**result, "reason": "unknown", "usage": None}

        unmetered = UnmeteredAdapter(self.capabilities)
        self.make_driver(isolated=unmetered)
        self.start_scheduler()
        await self.until(
            lambda: self.cycles(self.isolated_id) >= 3
            and self.cycles(self.healthy_id) >= 3
        )
        await self.finish_scheduler()
        self.assertEqual((3, 3), (unmetered.runs, self.healthy.runs))
        budget = (await self.fixture.state.control_snapshot())["budget"]
        self.assertEqual(30, budget["used_tokens"])
        self.assertEqual(300, budget["reserved_tokens"])
        self.assertFalse(self.fixture.store.list_local("execution_outcomes"))
        pending = [
            e
            for e in self.fixture.store.list_local("executions").values()
            if e.get("accounting_pending")
        ]
        self.assertEqual(3, len(pending))
        self.assertTrue(all(e["status"] == "finished" for e in pending))

    async def test_escaped_started_worker_becomes_unknown_without_relaunch(self):
        self.make_driver()
        original_execute = self.driver._execute
        launches = []

        async def escaped(spec, adapter, context, report, *, recovering=False):
            if spec["instance_id"] == self.isolated_id:
                launches.append(spec["execution_id"])
                await context.emit(
                    {"type": "started", "handle": "original-remote-work"}
                )
                # Exercise the outer worker boundary, beyond _execute's own
                # adapter error handler, after the true start has been recorded.
                raise ValueError("unexpected error outside the adapter handler")
            return await original_execute(
                spec, adapter, context, report, recovering=recovering
            )

        self.driver._execute = escaped
        self.start_scheduler()
        await self.until(lambda: self.cycles(self.healthy_id) >= 3)
        await self.finish_scheduler()

        self.assertEqual(1, len(launches), "Unknown work must never become a new run")
        execution = self.fixture.runtime.get_execution(launches[0])
        self.assertEqual("unknown", execution["status"])
        self.assertEqual("original-remote-work", execution["handle"])
        snapshot = await self.fixture.state.control_snapshot()
        self.assertFalse(snapshot["executions"][launches[0]]["finished"])
        self.assertEqual(100, snapshot["budget"]["reserved_tokens"])
        self.assertEqual(3, self.healthy.runs)

    async def test_recovery_initialization_exception_preserves_original_unknown(self):
        f = self.fixture
        old = await f.begin(self.isolated_id)
        eid = old["execution_id"]
        await f.runtime.report_execution(
            eid,
            {"kind": "finished", "report_seq": 2, "reason": "unknown"},
        )
        original_handle = f.runtime.get_execution(eid)["handle"]
        f.store.put_local("responses_executions", eid, {"response_id": original_handle})
        broken = ControlledAdapter(self.capabilities, capability_error=True)
        self.make_driver(isolated=broken)
        self.start_scheduler()
        await self.until(lambda: self.cycles(self.healthy_id) >= 3)
        await self.finish_scheduler()

        self.assertGreaterEqual(broken.capability_calls, 1)
        self.assertEqual((0, 0), (broken.runs, broken.recoveries))
        execution = f.runtime.get_execution(eid)
        self.assertEqual("unknown", execution["status"])
        self.assertEqual(original_handle, execution["handle"])
        self.assertEqual(
            eid, f.runtime._instance(self.isolated_id)["current_execution"]
        )
        self.assertEqual(
            100, (await f.state.control_snapshot())["budget"]["reserved_tokens"]
        )

    async def test_failed_done_job_is_reaped_without_stopping_other_workers(self):
        original = await self.fixture.begin(self.isolated_id)
        eid = original["execution_id"]
        self.make_driver()

        async def crashed_job():
            raise RuntimeError("uncaught task failure at the scheduler boundary")

        failed = asyncio.create_task(crashed_job())
        self.driver._jobs[self.isolated_id] = failed
        await asyncio.sleep(0)
        self.assertTrue(failed.done())
        self.start_scheduler()
        await self.until(lambda: self.cycles(self.healthy_id) >= 3)
        await self.finish_scheduler()

        self.assertNotIn(self.isolated_id, self.driver._jobs)
        self.assertEqual(0, self.isolated.runs)
        self.assertEqual("unknown", self.fixture.runtime.get_execution(eid)["status"])
        self.assertEqual(
            eid, self.fixture.runtime._instance(self.isolated_id)["current_execution"]
        )
        snapshot = await self.fixture.state.control_snapshot()
        self.assertFalse(snapshot["executions"][eid]["finished"])
        self.assertEqual(100, snapshot["budget"]["reserved_tokens"])
        self.assertEqual(3, self.healthy.runs)

    async def test_observer_exception_does_not_replay_or_change_finished_work(self):
        self.make_driver()
        callbacks = []

        async def observer(event):
            if event["type"] == "finished":
                execution = self.fixture.runtime.get_execution(event["execution_id"])
                if execution["instance_id"] == self.isolated_id:
                    callbacks.append(event["execution_id"])
                    raise ValueError("optional UI observer is unavailable")

        self.driver.on_event = observer
        self.start_scheduler()
        await self.until(
            lambda: self.cycles(self.healthy_id) >= 3
            and self.cycles(self.isolated_id) >= 3
        )
        await self.finish_scheduler()

        self.assertEqual((3, 3), (self.isolated.runs, self.healthy.runs))
        self.assertEqual(3, len(set(callbacks)))
        self.assertTrue(
            all(
                self.fixture.runtime.get_execution(eid)["status"] == "finished"
                for eid in callbacks
            )
        )
        budget = (await self.fixture.state.control_snapshot())["budget"]
        self.assertEqual(60, budget["used_tokens"])
        self.assertEqual(0, budget["reserved_tokens"])

    async def test_transient_reconcile_failure_blocks_dispatch_then_recovers(self):
        self.make_driver()
        original_reconcile = self.fixture.runtime.reconcile
        failure_seen = asyncio.Event()
        repaired = asyncio.Event()

        async def unavailable_shared_control(**options):
            if not repaired.is_set():
                failure_seen.set()
                raise ConnectionError("shared coordination is temporarily unavailable")
            return await original_reconcile(**options)

        self.fixture.runtime.reconcile = unavailable_shared_control
        self.start_scheduler()
        await asyncio.wait_for(failure_seen.wait(), 2)
        await self.until(
            lambda: getattr(self.driver, "scheduler_error", None) is not None
        )
        self.assertEqual((0, 0), (self.isolated.runs, self.healthy.runs))
        self.assertFalse(self.fixture.store.list_local("executions"))
        repaired.set()
        await self.until(
            lambda: self.cycles(self.healthy_id) >= 3
            and self.cycles(self.isolated_id) >= 3
        )
        await self.finish_scheduler()
        self.assertIsNone(self.driver.scheduler_error)

    async def test_observer_own_cancellation_does_not_cancel_scheduler(self):
        self.make_driver()
        original_reconcile = self.fixture.runtime.reconcile
        attempts = 0
        cancellations = []

        async def broken_once(**options):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ConnectionError("temporary shared control failure")
            return await original_reconcile(**options)

        async def observer(event):
            if event["type"] == "scheduler_blocked":
                cancellations.append(asyncio.current_task().cancelling())
                future = asyncio.get_running_loop().create_future()
                future.cancel()
                await future

        self.fixture.runtime.reconcile = broken_once
        self.driver.on_event = observer
        self.start_scheduler()
        await self.until(
            lambda: self.cycles(self.healthy_id) >= 3
            and self.cycles(self.isolated_id) >= 3
        )
        await self.finish_scheduler()
        self.assertEqual([0], cancellations)
        self.assertEqual((3, 3), (self.isolated.runs, self.healthy.runs))
        self.assertIsNone(self.driver.scheduler_error)

    async def test_scheduler_cancellation_propagates_and_close_does_not_restart_work(
        self,
    ):
        first = ControlledAdapter(self.capabilities, wait_for_cancel=True)
        second = ControlledAdapter(self.capabilities, wait_for_cancel=True)
        self.make_driver(isolated=first, healthy=second)
        self.start_scheduler()
        await asyncio.wait_for(
            asyncio.gather(first.started.wait(), second.started.wait()), 2
        )
        self.scheduler.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.scheduler
        await asyncio.wait_for(self.driver.close(), 3)

        self.assertEqual((1, 1), (first.runs, second.runs))
        self.assertTrue(first.cancelled.is_set() and second.cancelled.is_set())
        for iid in (self.isolated_id, self.healthy_id):
            instance = self.fixture.runtime._instance(iid)
            self.assertEqual("idle", instance["status"])
            self.assertIsNone(instance["current_execution"])
        budget = (await self.fixture.state.control_snapshot())["budget"]
        self.assertEqual(20, budget["used_tokens"])
        self.assertEqual(0, budget["reserved_tokens"])


if __name__ == "__main__":
    unittest.main()
