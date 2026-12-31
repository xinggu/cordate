"""Adapter lifetimes across concurrent setup, hot configuration and recovery."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import unittest

import test_executors as fixtures
from cordate.errors import ResearchError
from cordate_executors.driver import Driver, _ADAPTER_GENERATION_LIMIT, _ADAPTER_RETIREMENT_LIMIT


class DriverLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.DriverTests()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        self.f = self.fixture.fixture

    def driver(self, factory):
        driver = Driver(self.f.config,self.f.runtime,self.f.tools,adapter_factory=factory)
        self.fixture.drivers.append(driver)
        return driver

    async def change(self, version):
        self.f.project["executors"]["api"]["base_url"] = f"https://example.test/backend-{version}"
        await self.f.reload()

    async def test_concurrent_async_factory_is_shared_and_old_idle_adapters_are_closed(self):
        created = []
        async def factory(options):
            adapter = SimpleNamespace(close=AsyncMock(),options=options)
            created.append(adapter)
            await asyncio.sleep(0)
            return adapter
        driver = self.driver(factory)
        used = await asyncio.gather(*(driver._adapter("api") for _ in range(20)))
        self.assertEqual(1,len(created))
        self.assertTrue(all(a is used[0] for a in used))
        for version in range(24):
            await self.change(version)
            async with driver._use_adapter("api"):
                pass
            self.assertEqual(1,len(driver._adapters))
        await driver._drain_adapter_closes()
        self.assertEqual(24,sum(a.close.await_count for a in created))
        await driver.close()
        self.assertEqual(25,sum(a.close.await_count for a in created))
        self.assertFalse(driver._adapters)
        await driver.close()
        self.assertEqual(25,sum(a.close.await_count for a in created))

    async def test_slow_factory_does_not_block_a_different_backend(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def factory(options):
            if options.get("base_url")=="https://slow.test":
                entered.set()
                await release.wait()
            return SimpleNamespace(close=AsyncMock())
        driver=self.driver(factory)
        slow=asyncio.create_task(driver._adapter("api",{"kind":"custom_api","base_url":"https://slow.test"}))
        try:
            await asyncio.wait_for(entered.wait(),2)
            fast=await asyncio.wait_for(driver._adapter("api"),2)
            self.assertIsNotNone(fast)
        finally:
            release.set()
            await slow

    async def test_many_worker_exits_share_static_binding_keys(self):
        count = 32
        groups = self.f.project["deployment"]["instance_groups"]
        worker = groups.pop("workers")
        self.f.project["executors"].clear()
        for number in range(count):
            eid = f"fixture-{number:02}"
            groups[eid] = {**worker, "executor":eid, "limits":{"round":{"token_limit":10}}}
            self.f.project["executors"][eid] = {"kind":"custom_api", "base_url":f"https://fixture.test/{number}"}
        await self.f.reload()

        async def run(spec, context):
            await context.emit({"type":"started", "handle":spec["execution_id"]})
            return {"ended_confirmed":True, "reason":"completed", "usage":{"tokens":1,"execution_seconds":1}}

        driver = self.driver(lambda _: SimpleNamespace(run=run, cancel=AsyncMock(), close=AsyncMock(),
                                                       preflight=AsyncMock(return_value=self.fixture.caps)))
        with patch.object(driver, "_adapter_binding", wraps=driver._adapter_binding) as bindings:
            for expected in (2 * count, count):
                bindings.reset_mock()
                results = await driver.run_once()
                self.assertEqual(count, len(results))
                self.assertTrue(all(result["status"] == "finished" for result in results))
                self.assertEqual(expected, bindings.call_count)

    async def test_driver_does_not_start_adapter_before_loop_interval_elapses(self):
        f = self.f
        runs = 0

        async def run(spec, context):
            nonlocal runs
            runs += 1
            await context.emit({"type": "started", "handle": spec["execution_id"]})
            return {"ended_confirmed": True, "reason": "completed",
                    "usage": {"tokens": 1, "execution_seconds": 0.1}}

        preflight = AsyncMock(return_value=self.fixture.caps)
        adapter = SimpleNamespace(
            preflight=preflight, run=run, cancel=AsyncMock(), close=AsyncMock(),
        )
        driver = self.driver(lambda _: adapter)
        instance = f.runtime._instance(f.iid)
        instance["next_run_at"] = time.time() + 60
        f.store.put_local("instances", f.iid, instance)
        self.assertEqual([], await driver.run_once())
        preflight.assert_not_awaited()
        self.assertEqual(0, runs)

        instance["next_run_at"] = time.time() - 1
        f.store.put_local("instances", f.iid, instance)
        results = await driver.run_once()
        self.assertEqual(1, len(results))
        self.assertEqual("finished", results[0]["status"])
        self.assertEqual(1, runs)

    async def test_relative_adapter_paths_are_resolved_after_link_changes(self):
        directory = self.f.root / "links"
        directory.mkdir()
        first, second = directory / "first", directory / "second"
        first.touch()
        second.touch()
        for label, options in (
            ("command", {"kind":"codex", "command":"links/selected"}),
            ("token_file", {"kind":"custom_api", "options":{"auth":{
                "type":"chatgpt_plan", "token_file":"links/selected",
            }}}),
        ):
            with self.subTest(label=label):
                link = directory / "selected"
                link.unlink(missing_ok=True)
                link.symlink_to(first.name)
                self.f.project["executors"]["api"] = options
                await self.f.reload()
                config = self.f.runtime.config
                driver = self.driver(lambda opts: SimpleNamespace(options=opts, close=AsyncMock()))
                old = await driver._adapter("api")
                await driver._prune_adapters()
                link.unlink()
                link.symlink_to(second.name)
                new = await driver._adapter("api")
                self.assertIsNot(old, new)
                self.assertIs(config, self.f.runtime.config)
                for adapter, target in ((old, first), (new, second)):
                    path = adapter.options.get("command") if label == "command" else adapter.options["options"]["auth"][label]
                    self.assertEqual(str(target.resolve()), path)
                await driver._prune_adapters()
                await driver._drain_adapter_closes()
                self.assertEqual([new], list(driver._adapters.values()))
                old.close.assert_awaited_once()
                new.close.assert_not_awaited()

    async def test_retiring_adapter_close_allows_the_new_configuration_to_run(self):
        closing, release = asyncio.Event(), asyncio.Event()
        closing_completed = False

        async def old_close():
            nonlocal closing_completed
            closing.set()
            await release.wait()
            closing_completed = True

        old = SimpleNamespace(close=AsyncMock(side_effect=old_close))
        fresh = SimpleNamespace(preflight=AsyncMock(return_value=self.fixture.caps),
                                cancel=AsyncMock(), close=AsyncMock())
        started = asyncio.Event()

        async def run(spec, context):
            await context.emit({"type":"started", "handle":"fresh"})
            started.set()
            return {"ended_confirmed":True, "reason":"completed", "usage":{"tokens":1,"execution_seconds":1}}

        fresh.run = run
        driver = self.driver(lambda binding: fresh if binding.get("base_url") else old)
        self.assertIs(old, await driver._adapter("api"))
        await self.change(1)
        tick = asyncio.create_task(driver._tick())
        try:
            await asyncio.wait_for(closing.wait(), 2)
            await asyncio.wait_for(started.wait(), 2)
            result = await asyncio.wait_for(asyncio.shield(driver._jobs[self.f.iid]), 2)
            self.assertEqual("finished", result["status"])
            self.assertFalse(closing_completed)
            self.assertEqual(0, fresh.close.await_count)
        finally:
            release.set()
            await asyncio.gather(tick, return_exceptions=True)
            await driver.close()
        self.assertTrue(closing_completed)
        old.close.assert_awaited_once()
        fresh.close.assert_awaited_once()

    async def test_shutdown_drains_retirement_when_scheduler_is_cancelled(self):
        closing, release, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow_close():
            closing.set()
            await release.wait()
            exited.set()

        old = SimpleNamespace(close=AsyncMock(side_effect=slow_close))
        driver = self.driver(lambda _: old)
        self.assertIs(old, await driver._adapter("api"))
        await self.change(1)
        with patch.object(driver, "_run_safely", new=AsyncMock()):
            scheduler = asyncio.create_task(driver.run_forever(asyncio.Event()))
            try:
                await asyncio.wait_for(closing.wait(), 2)
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)
                shutdown = asyncio.create_task(driver.close())
                try:
                    await asyncio.sleep(0)
                    self.assertFalse(shutdown.done())
                    self.assertFalse(exited.is_set())
                finally:
                    release.set()
                    await asyncio.gather(shutdown, return_exceptions=True)
                self.assertTrue(exited.is_set())
                old.close.assert_awaited_once()
            finally:
                release.set()
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)

    async def test_shutdown_closes_a_cached_adapter_only_once_when_a_late_alias_returns(self):
        entered, release = asyncio.Event(), asyncio.Event()
        shared = SimpleNamespace(close=AsyncMock())

        async def factory(binding):
            if binding.get("base_url") == "https://late.test":
                entered.set()
                await release.wait()
            return shared

        self.f.project["executors"]["late"] = {"kind":"custom_api", "base_url":"https://late.test"}
        await self.f.reload()
        driver = self.driver(factory)
        self.assertIs(shared, await driver._adapter("api"))

        async def open_alias():
            async with driver._use_adapter("late"):
                self.fail("Shutdown must decline the late initialization")

        opening = asyncio.create_task(open_alias())
        shutdown = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            shutdown = asyncio.create_task(driver.close())
            await asyncio.sleep(0)
            self.assertTrue(driver._closed)
            release.set()
            with self.assertRaises(ResearchError) as closed:
                await opening
            self.assertEqual("driver_closed", closed.exception.code)
            await asyncio.wait_for(shutdown, 2)
            shared.close.assert_awaited_once()
        finally:
            release.set()
            await asyncio.gather(opening, *([shutdown] if shutdown else []), return_exceptions=True)

    async def test_shutdown_retains_retirement_ownership_until_a_late_factory_finishes(self):
        entered, release = asyncio.Event(), asyncio.Event()
        closing, release_close = asyncio.Event(), asyncio.Event()

        async def close_adapter():
            closing.set()
            await release_close.wait()

        shared = SimpleNamespace(close=AsyncMock(side_effect=close_adapter))

        async def factory(binding):
            if binding.get("base_url") == "https://late.test":
                entered.set()
                await release.wait()
            return shared

        self.f.project["executors"].update(alias={"kind":"custom_api"},
                                          late={"kind":"custom_api", "base_url":"https://late.test"})
        await self.f.reload()
        driver = self.driver(factory)
        self.assertIs(shared, await driver._adapter("api"))
        self.assertIs(shared, await driver._adapter("alias"))
        await self.change(1)
        await driver._prune_adapters()
        self.assertEqual({"alias"}, {key.partition(":")[0] for key in driver._adapters})
        self.assertEqual({"alias":1}, driver._adapter_generations)
        self.assertFalse(driver._retiring_adapters)
        shared.close.assert_not_awaited()

        opening = asyncio.create_task(driver._adapter("late"))
        shutdown = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            del self.f.project["executors"]["alias"]
            await self.f.reload()
            await driver._prune_adapters()
            await asyncio.wait_for(closing.wait(), 2)
            shutdown = asyncio.create_task(driver.close())
            await asyncio.sleep(0)
            self.assertTrue(driver._closed)
            release_close.set()
            await asyncio.wait_for(driver._drain_adapter_closes(), 2)
            self.assertFalse(shutdown.done())
            release.set()
            with self.assertRaises(ResearchError) as closed:
                await opening
            self.assertEqual("driver_closed", closed.exception.code)
            await asyncio.wait_for(shutdown, 2)
            shared.close.assert_awaited_once()
            self.assertFalse(driver._late_adapters or driver._shutdown_retirements or driver._retiring_adapters)
            self.assertFalse(driver._adapter_generations)
        finally:
            release.set()
            release_close.set()
            await asyncio.gather(opening, *([shutdown] if shutdown else []), return_exceptions=True)

    async def test_shutdown_releases_cancelled_and_failed_adapter_initializations(self):
        ready, release = asyncio.Event(), asyncio.Event()
        waiting = 0

        async def factory(_):
            nonlocal waiting
            waiting += 1
            if waiting == 2:
                ready.set()
            await release.wait()
            raise ValueError("controlled factory failure")

        self.f.project["executors"]["other"] = {"kind":"custom_api"}
        await self.f.reload()
        driver = self.driver(factory)
        cancelled = asyncio.create_task(driver._adapter("api"))
        failed = asyncio.create_task(driver._adapter("other"))
        shutdown = None
        try:
            await asyncio.wait_for(ready.wait(), 2)
            self.assertEqual({"api":1, "other":1}, driver._adapter_generations)
            shutdown = asyncio.create_task(driver.close())
            await asyncio.sleep(0)
            self.assertFalse(shutdown.done())
            cancelled.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
            with self.assertRaisesRegex(ValueError, "controlled factory failure"):
                await failed
            await asyncio.wait_for(shutdown, 2)
            self.assertFalse(driver._adapter_tasks or driver._late_adapters or driver._adapters)
            self.assertFalse(driver._adapter_generations)
        finally:
            release.set()
            await asyncio.gather(cancelled, failed, *([shutdown] if shutdown else []), return_exceptions=True)

    async def test_adapter_retirement_bounds_concurrent_closes_and_drains_the_queue(self):
        closing_limit, release = asyncio.Event(), asyncio.Event()
        started = active = peak = 0

        async def close_adapter():
            nonlocal started, active, peak
            started += 1
            active += 1
            peak = max(peak, active)
            if started == 4:
                closing_limit.set()
            try:
                await release.wait()
            finally:
                active -= 1

        adapters = []
        def factory(_):
            adapter = SimpleNamespace(close=AsyncMock(side_effect=close_adapter))
            adapters.append(adapter)
            return adapter

        driver = self.driver(factory)
        try:
            for version in range(12):
                await self.change(version)
                await driver._adapter("api")
                await driver._prune_adapters()
            await asyncio.wait_for(closing_limit.wait(), 2)
            self.assertEqual(4, started)
            self.assertEqual(4, len(driver._adapter_close_workers))
            self.assertEqual(7, len(driver._adapter_close_queue))
        finally:
            release.set()
            await driver.close()
        self.assertEqual(4, peak)
        self.assertEqual(0, active)
        self.assertFalse(driver._adapter_close_workers or driver._retiring_adapters or driver._adapter_close_queue)
        self.assertTrue(all(adapter.close.await_count == 1 for adapter in adapters))

    async def test_reconfiguration_backpressure_bounds_closes_and_scheduler_retries(self):
        entered, release = asyncio.Event(), asyncio.Event()
        created = []

        async def close_api():
            entered.set()
            await release.wait()

        async def run(spec, context):
            await context.emit({"type":"started", "handle":"latest-config"})
            return {"ended_confirmed":True, "reason":"completed", "usage":{"tokens":1,"execution_seconds":1}}

        def factory(binding):
            adapter = SimpleNamespace(
                url=binding["base_url"], preflight=AsyncMock(return_value=self.fixture.caps),
                run=run, cancel=AsyncMock(),
                close=AsyncMock() if binding["base_url"] == "https://other.test" else AsyncMock(side_effect=close_api),
            )
            created.append(adapter)
            return adapter

        self.f.project["executors"]["other"] = {"kind":"custom_api", "base_url":"https://other.test"}
        groups = self.f.project["deployment"]["instance_groups"]
        groups["independent"] = {**groups["workers"], "executor":"other"}
        await self.f.reload()
        other_iid = next(instance["instance_id"] for instance in self.f.runtime.list_instances(include_history=False)
                         if instance["group_id"] == "independent")
        driver = self.driver(factory)
        limit = _ADAPTER_GENERATION_LIMIT
        clock = 100
        try:
            for version in range(limit):
                await self.change(version)
                async with driver._use_adapter("api"):
                    pass
            async with driver._use_adapter("api") as cached:
                self.assertIs(created[-1], cached)
            await asyncio.wait_for(entered.wait(), 2)
            self.assertEqual({"api":limit}, driver._adapter_generations)

            other = await driver.run_instance(other_iid)
            self.assertEqual("finished", other["status"])
            self.assertEqual("https://other.test", created[-1].url)
            await self.f.runtime.stop_instance(other_iid)
            with patch("cordate_executors.driver.time", SimpleNamespace(monotonic=lambda: clock)):
                for version in range(limit, 4 * limit):
                    await self.change(version)
                    clock += 2
                    await driver._tick()
                    blocked = await asyncio.wait_for(asyncio.shield(driver._jobs[self.f.iid]), 2)
                    self.assertEqual("executor_cleanup_pending", blocked["error"]["code"])
                self.assertEqual(limit + 1, len(created))
                self.assertEqual({"api":limit, "other":1}, driver._adapter_generations)
                self.assertEqual(limit, len(driver._retiring_adapters))
                self.assertEqual({"executor":"api"},
                                 self.f.store.get_local("driver_blocks", self.f.iid)["details"])
                self.assertEqual({other["execution_id"]}, set(self.f.store.list_local("executions")))

                release.set()
                await asyncio.wait_for(driver._drain_adapter_closes(), 2)
                self.assertEqual({"other":1}, driver._adapter_generations)
                clock += 2
                await driver._tick()
                launched = await asyncio.wait_for(asyncio.shield(driver._jobs[self.f.iid]), 2)
                self.assertEqual("finished", launched["status"])
                self.assertEqual(f"https://example.test/backend-{4 * limit - 1}", created[-1].url)
                self.assertIsNone(self.f.store.get_local("driver_blocks", self.f.iid))
        finally:
            release.set()
            await driver.close()
        self.assertFalse(driver._adapter_generations or driver._adapter_binding_owners)
        self.assertTrue(all(adapter.close.await_count == 1 for adapter in created))

    async def test_node_retirement_backpressure_bounds_id_churn_and_warm_work_continues(self):
        release_closes, healthy_started, release_healthy = asyncio.Event(), asyncio.Event(), asyncio.Event()
        created = []

        async def run(spec, context):
            await context.emit({"type":"started", "handle":spec["execution_id"]})
            if spec["executor"] == "healthy" and not healthy_started.is_set():
                healthy_started.set()
                await release_healthy.wait()
            return {"ended_confirmed":True, "reason":"completed", "usage":{"tokens":1,"execution_seconds":1}}

        def factory(binding):
            close = AsyncMock() if binding.get("base_url") == "https://healthy.test" else AsyncMock(side_effect=release_closes.wait)
            adapter = SimpleNamespace(url=binding.get("base_url"), close=close, cancel=AsyncMock(),
                                      preflight=AsyncMock(return_value=self.fixture.caps), run=run)
            created.append(adapter)
            return adapter

        project = self.f.project
        groups = project["deployment"]["instance_groups"]
        stable = {"kind":"custom_api", "base_url":"https://healthy.test"}
        project["executors"]["healthy"] = stable
        groups["independent"] = {**groups["workers"], "executor":"healthy"}
        await self.f.reload()
        healthy_iid = next(instance["instance_id"] for instance in self.f.runtime.list_instances(include_history=False)
                           if instance["group_id"] == "independent")
        driver = self.driver(factory)
        healthy_job = driver._jobs[healthy_iid] = asyncio.create_task(driver.run_instance(healthy_iid))
        limit = _ADAPTER_RETIREMENT_LIMIT
        clock = 100
        try:
            await asyncio.wait_for(healthy_started.wait(), 2)
            with patch("cordate_executors.driver.time", SimpleNamespace(monotonic=lambda: clock)), self.assertLogs(
                "cordate_executors.driver", level="WARNING"
            ):
                for number in range(2 * limit):
                    eid = f"rotation-{number}"
                    groups["workers"]["executor"] = eid
                    project["executors"] = {"healthy":stable, eid:{"kind":"custom_api", "base_url":f"https://rotation.test/{number}"}}
                    await self.f.reload()
                    clock += 2
                    await driver._tick()
                    outcome = await asyncio.wait_for(asyncio.shield(driver._jobs[self.f.iid]), 2)
                    if number < limit:
                        self.assertEqual("finished", outcome["status"])
                    else:
                        self.assertEqual("executor_cleanup_pending", outcome["error"]["code"])
                        self.assertEqual({"executor":eid, "scope":"node"}, outcome["error"]["details"])
                    self.assertLessEqual(len(driver._retiring_adapters), limit)
                self.assertEqual(limit + 1, len(created))
                self.assertEqual(limit, len(driver._retiring_adapters))
                self.assertFalse(healthy_job.done())
                release_healthy.set()
                self.assertEqual("finished", (await asyncio.wait_for(healthy_job, 2))["status"])
                self.assertEqual("finished", (await driver.run_instance(healthy_iid))["status"])
                await self.f.runtime.stop_instance(healthy_iid)
                self.assertEqual(limit + 1, len(created))

                release_closes.set()
                await asyncio.wait_for(driver._drain_adapter_closes(), 2)
                clock += 2
                await driver._tick()
                resumed = await asyncio.wait_for(asyncio.shield(driver._jobs[self.f.iid]), 2)
                self.assertEqual("finished", resumed["status"])
                self.assertEqual(f"https://rotation.test/{2 * limit - 1}", created[-1].url)
                self.assertIsNone(self.f.store.get_local("driver_blocks", self.f.iid))
        finally:
            release_closes.set()
            release_healthy.set()
            await driver.close()
        self.assertFalse(driver._adapter_generations or driver._retiring_adapters)
        self.assertTrue(all(adapter.close.await_count == 1 for adapter in created))

    async def test_large_healthy_cold_start_can_drain_a_bulk_removal_in_bounded_batches(self):
        release = asyncio.Event()
        limit = _ADAPTER_RETIREMENT_LIMIT
        project = self.f.project
        extra = {f"cold-{i}":{"kind":"custom_api"} for i in range(2 * limit)}
        project["executors"].update(extra)
        await self.f.reload()
        driver = self.driver(lambda _: SimpleNamespace(close=AsyncMock(side_effect=release.wait)))
        try:
            opened = await asyncio.wait_for(asyncio.gather(*(driver._adapter(eid) for eid in extra)), 3)
            self.assertEqual(2 * limit, len(opened))
            self.assertFalse(driver._retiring_adapters)
            for eid in extra:
                del project["executors"][eid]
            await self.f.reload()
            await driver._prune_adapters()
            self.assertEqual(limit, len(driver._retiring_adapters))
            self.assertEqual(limit, len(driver._adapters))
            release.set()
            await asyncio.wait_for(driver._drain_adapter_closes(), 2)
            await driver._prune_adapters()
            self.assertEqual(limit, len(driver._retiring_adapters))
            self.assertFalse(driver._adapters)
        finally:
            release.set()
            await driver.close()
        self.assertFalse(driver._adapter_generations or driver._retiring_adapters or driver._adapter_close_queue)
        self.assertTrue(all(adapter.close.await_count == 1 for adapter in opened))

    async def test_concurrent_factory_reservations_count_until_cancelled_or_closed(self):
        limit = _ADAPTER_GENERATION_LIMIT
        all_entered, release = asyncio.Event(), asyncio.Event()
        started = 0

        async def factory(_):
            nonlocal started
            started += 1
            if started == limit:
                all_entered.set()
            await release.wait()
            return SimpleNamespace(close=AsyncMock())

        def binding(version):
            return {"kind":"custom_api", "base_url":f"https://fixture.test/{version}"}

        driver = self.driver(factory)
        pending = [asyncio.create_task(driver._adapter("api", binding(i))) for i in range(limit)]
        try:
            await asyncio.wait_for(all_entered.wait(), 2)
            with self.assertRaises(ResearchError) as full:
                await driver._adapter("api", binding(limit))
            self.assertEqual("executor_cleanup_pending", full.exception.code)
            self.assertEqual(limit, started)
            pending[0].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending[0]
            self.assertEqual(limit - 1, driver._adapter_generations["api"])
            pending.append(asyncio.create_task(driver._adapter("api", binding(limit))))
            release.set()
            adapters = await asyncio.wait_for(asyncio.gather(*pending[1:]), 2)
            self.assertEqual(limit + 1, started)
            self.assertEqual({"api":limit}, driver._adapter_generations)
        finally:
            release.set()
            await asyncio.gather(*pending, return_exceptions=True)
            await driver.close()
        self.assertFalse(driver._adapter_generations)
        self.assertTrue(all(adapter.close.await_count == 1 for adapter in adapters))

    async def test_reconfiguration_retains_running_and_unresolved_adapter(self):
        caps = self.fixture.caps
        entered,release = asyncio.Event(),asyncio.Event()
        adapters=[]
        class Adapter:
            def __init__(self):
                self.close_count=0
                self.recovered=0
            async def preflight(self,model):
                return caps
            async def capabilities(self):
                return caps
            async def run(self,spec,context):
                await context.emit({"type":"started","handle":"original"})
                entered.set()
                await release.wait()
                raise ResearchError("execution_unknown","remote result not confirmed")
            async def recover(self,spec,context):
                self.recovered+=1
                return {"reason":"completed","ended_confirmed":True,"usage":{"tokens":1,"execution_seconds":1}}
            async def close(self):
                self.close_count+=1
            async def cancel(self,eid):
                release.set()
                return True
        def factory(options):
            adapter=Adapter();adapters.append(adapter);return adapter
        driver=self.driver(factory)
        task=asyncio.create_task(driver.run_instance(self.f.iid))
        try:
            await asyncio.wait_for(entered.wait(),2)
            await self.change(1)
            async with driver._use_adapter("api"):
                pass
            self.assertEqual(0,adapters[0].close_count)
            release.set()
            first=await task
            self.assertEqual("unknown",first["status"])
            await driver._prune_adapters()
            self.assertEqual(0,adapters[0].close_count)
            recovered=await driver.recover_execution(first["execution_id"])
            self.assertEqual("finished",recovered["status"])
            await driver._drain_adapter_closes()
            self.assertEqual((1,1),(adapters[0].recovered,adapters[0].close_count))
            self.assertEqual(0,adapters[1].close_count)
            self.assertEqual(1,len(driver._adapters))
        finally:
            release.set()
            await asyncio.gather(task,return_exceptions=True)

    async def test_worker_exit_does_not_read_the_other_live_execution_headers(self):
        count = 48
        group = self.f.project["deployment"]["instance_groups"]["workers"]
        group["count"] = count
        group["limits"]["round"]["token_limit"] = 10
        await self.f.reload()
        instances = self.f.runtime.list_instances()
        caps = self.fixture.caps
        all_started = asyncio.Event()
        started = {}
        releases = {instance["instance_id"]:asyncio.Event() for instance in instances}

        async def run(spec, context):
            iid, eid = spec["instance_id"], spec["execution_id"]
            await context.emit({"type":"started", "handle":eid})
            started[iid] = eid
            if len(started) == count:
                all_started.set()
            await releases[iid].wait()
            return {"reason":"completed", "ended_confirmed":True, "usage":{"tokens":1, "execution_seconds":1}}

        adapter = SimpleNamespace(preflight=AsyncMock(return_value=caps), run=run,
                                  cancel=AsyncMock(), close=AsyncMock())
        driver = self.driver(lambda _: adapter)
        workers = {iid:asyncio.create_task(driver.run_instance(iid)) for iid in releases}
        try:
            await asyncio.wait_for(all_started.wait(), 10)
            retiring = list(releases)[:12]
            with (patch.object(self.f.store, "execution_record", wraps=self.f.store.execution_record) as reads,
                  patch.object(self.f.store, "execution_status", wraps=self.f.store.execution_status) as statuses,
                  patch.object(self.f.store, "execution_report_sequence", wraps=self.f.store.execution_report_sequence) as sequences):
                for iid in retiring:
                    releases[iid].set()
                finished = await asyncio.wait_for(asyncio.gather(*(workers[iid] for iid in retiring)), 10)
                self.assertTrue(all(result["status"] == "finished" for result in finished))
                await driver._prune_adapters()
            live = {eid for iid,eid in started.items() if not releases[iid].is_set()}
            observed = [call.args[0] for call in reads.call_args_list if call.kwargs.get("header")]
            observed.extend(call.args[0] for call in statuses.call_args_list)
            sequence_ids = [call.args[0] for call in sequences.call_args_list]
            redundant = sum(eid in live for eid in [*observed, *sequence_ids])
            self.assertEqual(0, redundant, f"Read {redundant} headers of 36 unrelated live workers after 12 exits")
            self.assertFalse(observed)
            self.assertCountEqual([started[iid] for iid in retiring], sequence_ids)
            self.assertEqual(0, adapter.close.await_count)
        finally:
            for release in releases.values():
                release.set()
            await asyncio.gather(*workers.values(), return_exceptions=True)

    async def test_dispatch_checks_project_once_before_preflight_and_resumes_when_allowed(self):
        f = self.f
        groups = f.project["deployment"]["instance_groups"]
        groups["workers"].update(count=6, limits={"round":{"token_limit":10}})
        groups["parallel"] = {**groups["workers"], "executor":"other"}
        f.project["executors"]["other"] = {"kind":"custom_api", "base_url":"https://other.test"}
        await f.reload()

        async def run(spec, context):
            await context.emit({"type":"started", "handle":spec["execution_id"]})
            return {"ended_confirmed":True, "reason":"completed", "usage":{"tokens":1,"execution_seconds":1}}

        preflight = AsyncMock(return_value=self.fixture.caps)
        driver = self.driver(lambda _: SimpleNamespace(preflight=preflight, run=run, close=AsyncMock(), cancel=AsyncMock()))

        async def control(command):
            result = await f.state.submit_control_change(command)
            self.assertEqual("committed", result["status"], result)

        async def check_empty(expected_reads, passes=1):
            with patch.object(f.state, "control_snapshot", wraps=f.state.control_snapshot) as reads:
                for _ in range(passes):
                    await driver._tick()
                    self.assertFalse(driver._jobs)
                self.assertEqual([], await driver.run_once())
            self.assertEqual(expected_reads, reads.await_count)
            self.assertTrue(all(call.args == ("project", "budget") for call in reads.await_args_list))

        await control({"kind":"project_status", "status":"paused"})
        await check_empty(4, passes=3)
        await control({"kind":"project_status", "status":"running"})
        with patch.object(f.state, "ready", False):
            await check_empty(0, passes=3)
        previous = await f.begin()
        await f.finish(previous, tokens=1)
        await control({"kind":"set_limits", "token_limit":1})
        await check_empty(2)
        preflight.assert_not_awaited()
        self.assertFalse(driver._adapters)

        await control({"kind":"set_limits", "token_limit":1000})
        await driver._tick()
        outcomes = await asyncio.wait_for(asyncio.gather(*driver._jobs.values()), 2)
        self.assertEqual(12, len(outcomes))
        self.assertTrue(all(outcome["status"] == "finished" for outcome in outcomes))
        self.assertEqual(12, preflight.await_count)

        f.project["project"]["completion"] = {
            "material":"notes", "where":{"status":"done"}, "writer_roles":["researcher"],
        }
        await f.reload()
        note = await f.append("Completion fixture")
        writer = await f.begin()
        principal = f.runtime.execution_principal(writer["execution_id"])
        result = await f.state.call("state.set_status", {**note, "status":"done"}, principal)
        self.assertEqual("committed", result["status"], result)
        self.assertTrue(f.state.project_complete())
        await check_empty(0)
        self.assertEqual(12, preflight.await_count)
        await f.finish(writer, tokens=1)

    async def test_paused_dispatch_still_reconciles_stop_and_saved_exit_after_reconnect(self):
        f = self.f
        f.project["deployment"]["instance_groups"]["workers"]["count"] = 2
        await f.reload()
        spec = await f.begin()
        eid = spec["execution_id"]
        await f.runtime.report_execution(eid, {"kind":"finished", "report_seq":2, "reason":"unknown"})
        f.store.put_local("execution_outcomes", eid, {
            "reason":"completed", "ended_confirmed":True, "usage":{"tokens":1,"execution_seconds":1},
        })
        # Simulate an instance whose local stop was stored before its role slot was released.
        idle = next(instance for instance in f.runtime.list_instances(include_history=False)
                    if instance["instance_id"] != f.iid)
        idle.update(status="closed", close_mode="immediate", pending_release="fixture-release")
        f.store.put_local("instances", idle["instance_id"], idle)
        pause = await f.state.submit_control_change({"kind":"project_status", "status":"paused"})
        self.assertEqual("committed", pause["status"])

        def unexpected_factory(_):
            self.fail("The paused project must not initialize an adapter for a new round")

        driver = self.driver(unexpected_factory)
        with patch.object(f.state, "ready", False):
            await driver._tick()
            self.assertFalse(driver._jobs)
            self.assertIsNotNone(f.store.get_local("execution_outcomes", eid))
        await driver._tick()
        recovered = await asyncio.wait_for(driver._jobs[f.iid], 2)
        self.assertEqual("finished", recovered["status"])
        self.assertEqual(eid, recovered["execution_id"])
        self.assertIsNone(f.store.get_local("execution_outcomes", eid))
        self.assertIsNone(f.runtime._instance(idle["instance_id"]).get("pending_release"))
        self.assertEqual("paused", (await f.state.control_snapshot("project"))["project"]["status"])

    async def test_recovery_poll_reads_evidence_only_when_due_and_retires_finished_outcomes(self):
        f = self.f
        group = f.project["deployment"]["instance_groups"]["workers"]
        group["count"] = 7
        group["limits"]["round"]["token_limit"] = 10
        (f.root / "prompts/role.md").write_text("research prompt " * 4000)
        await f.reload()
        labels = ("ambiguous", "legacy_due", "exit_due", "integer_flag", "chatgpt_plan", "pi", "finished")
        runs = {}
        for label, instance in zip(labels, f.runtime.list_instances(include_history=False), strict=True):
            spec = await f.begin(instance["instance_id"])
            eid = runs[label] = spec["execution_id"]
            if label == "finished":
                await f.finish(spec, tokens=1)
                await f.runtime.stop_instance(instance["instance_id"])
            else:
                await f.runtime.report_execution(eid, {"kind":"finished", "report_seq":2, "reason":"unknown"})

        for label, binding in (("chatgpt_plan", {"kind":"custom_api", "options":{"auth":{"type":"chatgpt_plan"}}}),
                               ("exit_due", {"kind":"pi"}), ("pi", {"kind":"pi"})):
            eid = runs[label]
            record = f.runtime.get_execution(eid)
            f.store.put_local("executions", eid, {**record, "executor_config":binding})
        for label in ("ambiguous", "legacy_due", "chatgpt_plan", "pi"):
            f.store.put_local("responses_executions", runs[label], {
                "response_id":None if label == "ambiguous" else "saved-provider-handle",
                "input":[{"content":"provider prompt " * 4000}],
            })
        for label, confirmed in (("exit_due", True), ("integer_flag", 1), ("finished", True)):
            f.store.put_local("execution_outcomes", runs[label], {
                "reason":"completed", "ended_confirmed":confirmed, "output":"saved answer " * 4000,
            })
        driver = self.driver(lambda _: None)
        due = {runs["legacy_due"], runs["exit_due"]}
        driver._recovery_after.update(dict.fromkeys(due, time.monotonic() + 30))
        with (patch.object(driver, "_resume_original", new=AsyncMock()) as resume,
              patch.object(driver, "_run_safely", new=AsyncMock()) as fresh,
              patch.object(f.store, "execution_record", wraps=f.store.execution_record) as records,
              patch.object(f.store, "get_local", wraps=f.store.get_local) as point_reads,
              patch.object(f.store, "list_local", wraps=f.store.list_local) as listings,
              patch.object(f.store, "has_execution_recovery_evidence", wraps=f.store.has_execution_recovery_evidence) as evidence):
            await driver._tick()
            self.assertFalse(driver._jobs)
            self.assertEqual({runs[k] for k in labels if k not in {"legacy_due", "exit_due", "finished"}},
                             {call.args[0] for call in evidence.call_args_list})
            driver._recovery_after.update(dict.fromkeys(due, 0))
            await driver._tick()
            await asyncio.gather(*driver._jobs.values())
            self.assertEqual(due, {call.args[0] for call in resume.await_args_list})
            self.assertEqual(2, resume.await_count)
            fresh.assert_not_awaited()
            records.assert_not_called()
            for read in [*point_reads.call_args_list, *listings.call_args_list]:
                self.assertNotIn(read.args[0], {"responses_executions", "execution_outcomes"})
        self.assertEqual({runs["exit_due"], runs["integer_flag"]}, set(f.store.list_local("execution_outcomes")))

        with (patch.multiple(f.store, execution_dispatch_fields=None, has_execution_recovery_evidence=None,
                             finished_execution_outcome_ids=None),
              patch.object(driver, "_resume_original", new=AsyncMock()) as resume):
            await driver._tick()
            await asyncio.gather(*driver._jobs.values())
            self.assertEqual(due, {call.args[0] for call in resume.await_args_list})
            self.assertEqual(2, resume.await_count)

    async def test_shutdown_drains_a_direct_call_still_in_preflight(self):
        entered=asyncio.Event()
        exited=asyncio.Event()
        closed=[]
        async def preflight(model):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                exited.set()
        async def close():
            self.assertTrue(exited.is_set())
            closed.append(True)
        adapter=SimpleNamespace(preflight=preflight,close=close,cancel=AsyncMock())
        driver=self.driver(lambda options:adapter)
        task=asyncio.create_task(driver.run_instance(self.f.iid))
        await asyncio.wait_for(entered.wait(),2)
        original=asyncio.wait
        async def quick(tasks,*,timeout):
            return await original(tasks,timeout=.01)
        with patch("cordate_executors.driver.asyncio.wait",side_effect=quick):
            await driver.close()
        self.assertTrue(task.cancelled())
        self.assertEqual([True],closed)
        self.assertFalse(driver._adapter_tasks)
        self.assertFalse(driver._adapter_users)
        self.assertFalse(self.f.store.list_local("executions"))

    async def test_same_instance_recovery_is_locked_through_preflight(self):
        caps=self.fixture.caps
        old=await self.f.begin()
        await self.f.runtime.report_execution(old["execution_id"],{"kind":"finished","report_seq":2,"reason":"unknown"})
        entered,release=asyncio.Event(),asyncio.Event()
        class Adapter:
            async def preflight(self,model):
                entered.set();await release.wait();return caps
            async def recover(self,spec,context):
                return {"reason":"completed","ended_confirmed":True,"usage":{"tokens":1,"execution_seconds":1}}
            async def capabilities(self):
                return caps
            async def cancel(self,eid):
                release.set();return True
            async def close(self):
                pass
        driver=self.driver(lambda options:Adapter())
        first=asyncio.create_task(driver.recover_execution(old["execution_id"]))
        try:
            await asyncio.wait_for(entered.wait(),2)
            with self.assertRaises(ResearchError) as other:
                await driver.recover_execution(old["execution_id"])
            self.assertEqual("execution_busy",other.exception.code)
        finally:
            release.set()
        self.assertEqual("finished",(await first)["status"])

    async def test_confirmed_exit_during_preflight_prevents_backend_recovery(self):
        spec = await self.f.begin()
        eid = spec["execution_id"]
        await self.f.runtime.report_execution(eid, {"kind":"finished", "report_seq":2, "reason":"unknown"})
        entered, release = asyncio.Event(), asyncio.Event()

        async def preflight(model):
            entered.set()
            await release.wait()
            return self.fixture.caps

        adapter = SimpleNamespace(preflight=preflight, close=AsyncMock(), recover=AsyncMock(return_value={
            "reason":"completed", "ended_confirmed":True, "usage":{"tokens":1, "execution_seconds":1},
        }))
        driver = self.driver(lambda _: adapter)
        recovery = asyncio.create_task(driver.recover_execution(eid))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            settled = await self.f.finish(spec, seq=3)
            self.assertEqual("finished", settled["status"])
        finally:
            release.set()
            result = await asyncio.wait_for(recovery, 2)
        adapter.recover.assert_not_awaited()
        self.assertEqual({"execution_id":eid, "status":"finished"}, result)
        self.assertIsNone(self.f.store.get_local("execution_outcomes", eid))
