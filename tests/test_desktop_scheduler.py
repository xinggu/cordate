"""The trusted desktop host may drive resident and triggered instances concurrently."""

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from cordate import desktop_plugin as plugin
from cordate.host import HostClient, HostExecution
from cordate.errors import ResearchError


class DesktopHostDispatch(unittest.IsolatedAsyncioTestCase):
    async def test_manual_and_automatic_rounds_use_the_scheduler_adapter_and_separate_locks(self):
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binding = {"private_directory": tmp, "model": "fixture"}
            path = root / "binding.json"
            path.write_text(json.dumps(binding))
            adapter = SimpleNamespace(
                desktop_jobs=set(),
                preflight=AsyncMock(
                    return_value={"available": True, "context_isolation": True, "tools": True}
                ),
            )
            workers = [
                {"instance_id": key, "role_id": role, "slot": 0, "status": "idle"}
                for key, role in (("w", "worker"), ("r", "reviewer"))
            ]

            async def prepare(iid):
                return SimpleNamespace(
                    execution_id="exec_" + iid,
                    spec={"model": "fixture"},
                    claim_start=AsyncMock(return_value=True),
                )

            host = SimpleNamespace(instances=AsyncMock(return_value=workers), prepare=prepare)
            events = {key: asyncio.Event() for key in ("exec_w", "exec_r")}
            seen = {}

            async def run_round(source, eid, *, binding, shared_adapter):
                seen[eid] = shared_adapter
                await events[eid].wait()

            with (
                patch.object(plugin, "run_round", side_effect=run_round),
                patch.object(plugin, "ensure_scheduler"),
            ):
                async with plugin._manual_listener(path, binding, lambda: adapter, host):
                    manual = await plugin.manual_round(path, "check")
                    auto = await plugin._launch(path, binding, adapter, host, workers[1])
                    await asyncio.sleep(0)
                    self.assertEqual(os.getpid(), manual["controller_pid"])
                    self.assertEqual(manual["controller_pid"], auto["controller_pid"])
                    self.assertEqual({"exec_w": adapter, "exec_r": adapter}, seen)
                    self.assertIsNone(await plugin._launch(path, binding, adapter, host, workers[0]))
                    for event in events.values():
                        event.set()
                    await asyncio.gather(*tuple(adapter.desktop_jobs))
                    self.assertFalse(adapter.desktop_jobs)

    async def test_uncertain_steer_is_not_repeated_when_acknowledgements_are_lost(self):
        execution = SimpleNamespace(execution_id="e", messages=AsyncMock(), acknowledge_message=AsyncMock())
        items = [{"message_id": "a", "content": "first"}, {"message_id": "b", "content": "second"}]
        execution.messages.side_effect = [items, [items[0]], []]
        execution.acknowledge_message.side_effect = [OSError("no reply"), OSError("no reply"), None, None]
        adapter = SimpleNamespace(send_message=AsyncMock(side_effect=[OSError("uncertain"), True]))
        attempted = {}
        await plugin._deliver_messages(execution, adapter, attempted)
        self.assertEqual({"a": "delivery_unknown", "b": "delivered"}, attempted)
        await plugin._deliver_messages(execution, adapter, attempted)
        await plugin._deliver_messages(execution,adapter,attempted)
        self.assertEqual({},attempted)
        self.assertEqual(2,adapter.send_message.await_count)
        self.assertEqual([("a","delivery_unknown"),("b","delivered")]*2,
                         [(a.args[0],a.kwargs["delivery"]) for a in execution.acknowledge_message.await_args_list])

    async def test_bind_and_refresh_a_mounted_configuration(self):
        import importlib.util
        import json
        import sys
        import httpx
        from cordate.app import Node
        from cordate.config import load_project
        from cordate.scaffold import initialize_project
        from cordate.spaces import load_spaces, private_directory, profile_path, save_catalog, write_profile
        from cordate.web.server import create_app

        spec = importlib.util.spec_from_file_location("bind_plugin",Path(__file__).resolve().parents[1]/"scripts/bind_desktop_plugin.py")
        binder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(binder)
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ",{"XDG_CONFIG_HOME":tmp}):
            root = Path(tmp).resolve()/"topic"
            initialize_project(root,template="blank",execution_source="host",model="fixture")
            folder = profile_path(root,"second")
            write_profile(folder,load_project(root)._files)
            catalog = load_spaces(root)
            catalog["profiles"]["second"] = {"name":"Second"}
            save_catalog(root,catalog)
            node = Node(root,auto_drive=False)
            app = create_app(node)
            async with app.router.lifespan_context(app):
                original = httpx.AsyncClient
                def local_client(**kwargs):
                    return original(transport=httpx.ASGITransport(app=app), **kwargs)
                adapter=Mock(preflight=AsyncMock(return_value=dict(available=True,tools=True,context_isolation=True,separate_system_prompt=True)),close=AsyncMock())
                args=SimpleNamespace(node=folder,url="http://127.0.0.1:8765/s/second/",model="fixture",
                                     desktop_codex=sys.executable,refresh_capabilities=False)
                with patch.object(httpx,"AsyncClient",side_effect=local_client), patch.object(binder,"create_adapter",return_value=adapter), patch.object(plugin,"ensure_scheduler"):
                    await binder.bind(args)
                    args.refresh_capabilities=True
                    args.node=root
                    await binder.bind(args)
                binding=json.loads((Path(tmp)/"cordate/desktop-plugin.json").read_text())
                self.assertEqual(str(private_directory(folder)),binding["private_directory"])
                self.assertTrue((private_directory(folder)/"desktop-host.json").is_file())
                self.assertFalse((private_directory(root)/"desktop-host.json").exists())

    def instance(self, iid, *, slot=None, trigger=None, status="idle", current=None):
        return dict(
            instance_id=iid,
            slot=slot,
            trigger=trigger,
            status=status,
            current_execution=current,
            role_id="verifier" if trigger else "worker",
        )

    async def test_bound_review_can_run_while_resident_worker_holds_its_lock(self):
        worker = self.instance("instance_worker", slot=0)
        review = self.instance(
            "instance_review",
            trigger={"event_id": "actual-event"},
            current="exec_pending",
            status="prepared",
        )
        closed = self.instance("instance_closed", slot=1, status="closed")
        manual = self.instance("instance_manual")
        self.assertEqual(
            plugin._candidates([worker, closed, manual, review]), [review, worker]
        )
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            binding = {"private_directory": tmp, "model": "gpt-6.1-sol"}
            adapter = Mock(
                preflight=AsyncMock(
                    return_value={
                        "available": True,
                        "tools": True,
                        "context_isolation": True, "separate_system_prompt": True,
                    }
                )
            )
            execution = SimpleNamespace(
                spec={"model": binding["model"]},
                claim_start=AsyncMock(return_value=True),
                execution_id="exec_pending",
                status="prepared",
            )
            host = Mock(
                prepare=AsyncMock(return_value=execution),
                execution_status=AsyncMock(return_value={"status":"prepared"}),
            )
            with plugin._try_lock(
                private / "desktop-instance_worker.lock"
            ), patch.object(
                plugin, "_start_local_round", return_value=41
            ) as spawn:
                self.assertIsNone(
                    await plugin._launch("binding", binding, adapter, host, worker)
                )
                result = await plugin._launch("binding", binding, adapter, host, review)
                self.assertEqual(result["role"], "verifier")
                host.prepare.assert_awaited_once_with(review["instance_id"])
                execution.claim_start.assert_awaited_once()
                spawn.assert_called_once()

    def test_candidates_skip_persisted_future_loop_but_keep_current_execution(self):
        import time

        now = time.time()
        waiting = {**self.instance("instance_waiting", slot=0), "next_run_at": now + 60}
        due = {**self.instance("instance_due", slot=1), "next_run_at": now - 1}
        pending = {
            **self.instance("instance_pending", slot=2, status="prepared", current="exec_pending"),
            "next_run_at": now + 60,
        }
        self.assertEqual(
            ["instance_due", "instance_pending"],
            [item["instance_id"] for item in plugin._candidates([waiting, due, pending])],
        )

    def test_candidates_include_unbound_claim_workers(self):
        worker = {
            **self.instance("instance_claim"),
            "claim_candidate": True,
        }
        manual = self.instance("instance_manual")
        self.assertEqual(
            ["instance_claim"],
            [item["instance_id"] for item in plugin._candidates([worker, manual])],
        )

    async def test_host_dispatch_candidates_honor_loop_wait_and_keep_admitted_execution(self):
        from cordate.state import SQLiteStore

        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp) / "node.sqlite")
            try:
                with store.transaction():
                    store.put_local("instances", "instance_waiting", {
                        **self.instance("instance_waiting", slot=0), "next_run_at": 2000,
                    })
                    store.put_local("instances", "instance_due", {
                        **self.instance("instance_due", slot=1), "next_run_at": 1000,
                    })
                    store.put_local("instances", "instance_admitted", {
                        **self.instance("instance_admitted", slot=2, status="prepared", current="exec_admitted"),
                        "next_run_at": 2000,
                    })
                    store.put_local("executions", "exec_admitted", {
                        "status": "admitting", "owner": "host",
                    })
                    store.put_local("instances", "instance_claim", {
                        **self.instance("instance_claim"), "claim_candidate": True,
                    })
                early = {row["instance_id"] for row in store.host_dispatch_candidates("host", now=1001)}
                self.assertEqual({"instance_due", "instance_admitted", "instance_claim"}, early)
                later = {row["instance_id"] for row in store.host_dispatch_candidates("host", now=2000)}
                self.assertEqual(
                    {"instance_waiting", "instance_due", "instance_admitted", "instance_claim"},
                    later,
                )
            finally:
                store.close()

    async def test_stopping_monitor_when_checkpoint_reply_arrives_exits_immediately(self):
        execution = HostExecution(SimpleNamespace(), {"spec":{"execution_id":"e"}, "execution_token":"unused"})
        async def reply(*_):
            asyncio.get_running_loop().call_soon(watcher.cancel)
            return {"allowed":True}
        execution.client._request = reply
        cancel_backend = AsyncMock()
        watcher = asyncio.create_task(execution.watch_control(cancel_backend, interval=60))
        try:
            done, _ = await asyncio.wait({watcher}, timeout=0.5)
            self.assertIn(watcher, done)
            self.assertTrue(watcher.cancelled())
            cancel_backend.assert_not_awaited()
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    async def test_cancelled_adapter_requires_its_own_exit_receipt(self):
        from cordate_executors.base import ConfirmedCancellation

        eid = "exec_" + "1"*32
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                binding = root / "binding.json"
                binding.write_text(json.dumps({"private_directory":tmp, "model":"fixture", "url":"http://localhost"}))
                (root / "desktop-host.json").write_text('{"host_id":"host-fixture","token":"fixture"}')
                running = asyncio.Event()

                async def run(*_):
                    running.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        if confirmed:
                            raise ConfirmedCancellation({"ended_confirmed":True, "reason":"not_started",
                                                         "usage":{"tokens":0,"execution_seconds":0}})
                        raise

                async def watch(cancel, interval):
                    await running.wait()
                    await cancel("project_paused")

                adapter = Mock(run=run, cancel=AsyncMock(return_value=False), close=AsyncMock(),
                               capabilities=AsyncMock(return_value={}))
                host = AsyncMock()
                client = host.__aenter__.return_value
                client.url = "http://localhost"
                execution = HostExecution(client, {"spec":{"model":"fixture","instance_id":"i","execution_id":eid},
                                          "execution_token":"fixture"})
                execution.status, execution.sequence = "starting", 0
                execution.watch_control = watch
                execution.unknown = AsyncMock()
                client.recover.return_value = execution
                client.submit_report.return_value = {"status":"finished"}
                with patch.object(plugin, "_backend", return_value=adapter), patch.object(plugin, "HostClient", return_value=host):
                    await plugin.run_round(binding, eid)
                receipt = root / "desktop-work" / eid / "receipt.json"
                if confirmed:
                    execution.unknown.assert_not_awaited()
                    client.submit_report.assert_awaited_once_with(eid, {"reason":"not_started","kind":"finished",
                        "report_seq":1, "usage":{"tokens":0,"execution_seconds":0}, "output":None,
                        "ended_confirmed":True})
                    self.assertEqual("not_started", json.loads(receipt.read_text())["reason"])
                else:
                    client.submit_report.assert_not_awaited()
                    execution.unknown.assert_awaited_once()
                    self.assertFalse(receipt.exists())

    async def test_launch_failure_needs_an_acknowledged_start_grant_to_report_zero(self):
        import httpx
        eid = "exec_" + "2"*32
        host = SimpleNamespace(url="http://localhost", submit_report=AsyncMock(side_effect=httpx.ConnectError("offline")))
        unit = HostExecution(host, {"spec":{"execution_id":eid, "model":"fixture", "owner":"original"},
                                    "execution_token":"local"})
        host.prepare = AsyncMock(return_value=unit)
        adapter = Mock(preflight=AsyncMock(return_value={"available":True,"context_isolation":True,"separate_system_prompt":True,"tools":True}))
        with tempfile.TemporaryDirectory() as tmp, patch.object(plugin, "_start_local_round", side_effect=OSError("no child")) as spawn:
            private = Path(tmp)
            binding = {"private_directory":tmp, "model":"fixture"}
            args = ("binding", binding, adapter, host, self.instance("i", slot=0))
            with patch.object(unit, "claim_start", side_effect=httpx.ReadTimeout("unknown claimant")):
                with self.assertRaises(httpx.ReadTimeout):
                    await plugin._launch(*args)
            host.submit_report.assert_not_awaited()
            spawn.assert_not_called()
            unit.sequence = 0
            with patch.object(unit, "claim_start", return_value=True):
                with self.assertRaises(OSError):
                    await plugin._launch(*args)
            pending = private / "desktop-pending" / (eid + ".json")
            report = json.loads(pending.read_text())["reports"][-1]
            host.submit_report.assert_awaited_once_with(eid, report)
            self.assertEqual(("not_started", 0, 1), (report["reason"], report["usage"]["tokens"], report["report_seq"]))

    async def test_pending_receipt_checks_binding_and_only_one_sender_owns_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eid = "exec_" + "f"*32
            pending = root / "desktop-pending" / (eid + ".json")
            pending.parent.mkdir()
            body = dict(kind="finished", ended_confirmed=True, reason="completed", output="answer", report_seq=2)
            host = SimpleNamespace(url="http://localhost/s/one", submit_report=AsyncMock())
            receipt = {"host_id":"original","execution_id":eid,"url":host.url,"reports":[body]}
            pending.write_text(json.dumps(receipt))
            for host_id, url in (("other",host.url), ("original","http://localhost/s/two")):
                with patch.object(host, "url", url), self.assertRaises(ResearchError) as denied:
                    await plugin._deliver_receipt(pending, host, host_id)
                self.assertEqual("receipt_binding", denied.exception.code)
            host.submit_report.assert_not_awaited()
            unit = HostExecution(host, {"spec":{"execution_id":eid}, "execution_token":"unused"})
            unit.sequence = 1
            with self.assertRaises(ResearchError) as conflict:
                await plugin._save_exit(root, host, "original", unit, {"reason":"failed", "output":"different"})
            self.assertEqual("conflicting_report", conflict.exception.code)
            self.assertEqual(receipt, json.loads(pending.read_text()))
            host.submit_report.assert_not_awaited()

            arrived, release = asyncio.Event(), asyncio.Event()
            async def deliver(*_):
                arrived.set()
                await release.wait()
                return {"status":"finished", "duplicate":True}
            host.submit_report.side_effect = deliver
            first = asyncio.create_task(plugin._deliver_receipt(pending, host, "original"))
            try:
                await asyncio.wait_for(arrived.wait(), 1)
                await plugin._deliver_receipt(pending, host, "original")
                host.submit_report.assert_awaited_once_with(eid, body)
                self.assertTrue(pending.exists())
            finally:
                release.set()
                await first
            self.assertFalse(pending.exists())
            self.assertEqual("answer", json.loads((root / "desktop-work" / eid / "receipt.json").read_text())["output"])

    async def test_recovery_limits_concurrency_and_one_bad_file_does_not_hold_other_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pending = root / "desktop-pending"
            pending.mkdir()
            # An unrelated invalid file is retained for diagnosis.
            corrupt = pending / ("exec_" + "a"*32 + ".json")
            corrupt.write_text("{")
            workers = active = highest = 0
            arrived, release = asyncio.Event(), asyncio.Event()
            async def submit(eid, report):
                nonlocal workers, active, highest
                active += 1
                highest = max(active, highest)
                if active >= 3:
                    arrived.set()
                try:
                    await release.wait()
                    workers += 1
                    return {"status":"finished"}
                finally:
                    active -= 1
            host = SimpleNamespace(url="http://localhost", submit_report=submit)
            for i in range(9):
                eid = f"exec_{i:032x}"
                (pending / (eid + ".json")).write_text(json.dumps({
                    "execution_id":eid, "host_id":"h", "url":host.url, "reports":[
                        {"kind":"finished","ended_confirmed":True,"reason":"completed","report_seq":2}
                    ]}))
            recovery = asyncio.create_task(plugin._recover_receipts(root, host, "h"))
            try:
                await asyncio.wait_for(arrived.wait(), 1)
                release.set()
                async with asyncio.timeout(3):
                    while len(list((root / "desktop-work").glob("*/receipt.json"))) != 9:
                        await asyncio.sleep(0.01)
                self.assertLessEqual(highest, 4)
                self.assertEqual(9, workers)
                self.assertEqual([corrupt], list(pending.iterdir()))
            finally:
                release.set()
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)

    async def test_slow_receipt_keeps_other_delivery_slots_working(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pending = root / "desktop-pending"
            pending.mkdir()
            slow = None
            active = highest = 0
            release = asyncio.Event()
            host = SimpleNamespace(url="http://localhost")

            async def submit(eid, report):
                nonlocal slow, active, highest
                active += 1
                highest = max(active, highest)
                try:
                    if slow is None:
                        slow = eid
                        await release.wait()
                    else:
                        await asyncio.sleep(0)
                    return {"status": "finished"}
                finally:
                    active -= 1

            host.submit_report = submit
            for i in range(65):
                eid = f"exec_{i:032x}"
                (pending / (eid + ".json")).write_text(json.dumps({
                    "execution_id": eid, "host_id": "h", "url": host.url,
                    "reports": [{"kind": "finished", "ended_confirmed": True,
                                 "reason": "completed", "report_seq": 2}],
                }))

            recovery = asyncio.create_task(plugin._recover_receipts(root, host, "h"))
            try:
                async with asyncio.timeout(2):
                    while len(list((root / "desktop-work").glob("*/receipt.json"))) < 64:
                        await asyncio.sleep(.01)
                self.assertIsNotNone(slow)
                self.assertEqual([slow + ".json"], [path.name for path in pending.iterdir()])
                self.assertEqual(4, highest)
            finally:
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
            self.assertEqual(0, active)
            self.assertTrue((pending / (slow + ".json")).is_file())

    async def test_disappearing_admission_keeps_cooldown_but_releases_expired_diagnostic(self):
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "binding.json"
            manifest.write_text(json.dumps({"url": "http://localhost", "private_directory": tmp}))
            (root / "desktop-host.json").write_text(json.dumps({"host_id": "h", "token": "unused"}))
            adapter = SimpleNamespace(close=AsyncMock())
            slot = {"instance_id": "instance_a", "status": "idle", "role_id": "reviewer", "slot": 0}
            ticks = 0

            async def instances(**_):
                nonlocal ticks
                ticks += 1
                return [slot] if ticks in {1, 3, 5} else []

            host = SimpleNamespace(instances=instances)
            client = Mock()
            client.__aenter__ = AsyncMock(return_value=host)
            client.__aexit__ = AsyncMock(return_value=False)

            async def stop_after_five(_seconds):
                if ticks == 5:
                    raise asyncio.CancelledError

            launch = AsyncMock(side_effect=ResearchError("host_unavailable", "Unavailable"))
            scheduler = SimpleNamespace(create_task=asyncio.create_task, gather=asyncio.gather, sleep=stop_after_five,start_unix_server=asyncio.start_unix_server)
            with (
                patch.object(plugin, "HostClient", return_value=client),
                patch.object(plugin, "_backend", return_value=adapter),
                patch.object(plugin, "_launch", launch),
                patch.object(plugin, "_recover_receipts", new=AsyncMock()),
                patch.object(plugin, "asyncio", scheduler),
                patch.dict(sys.modules, {"time": SimpleNamespace(monotonic=lambda: 2 * ticks)}),
                patch("builtins.print") as diagnostic,
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await plugin.serve_rounds(manifest)
            self.assertEqual(2, launch.await_count)
            self.assertEqual(2, diagnostic.call_count)

    async def test_reconnection_never_replays_a_claimed_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = Mock(
                preflight=AsyncMock(
                    return_value={
                        "available": True,
                        "tools": True,
                        "context_isolation": True, "separate_system_prompt": True,
                    }
                )
            )
            host = Mock(
                execution_status=AsyncMock(return_value={"status":"starting"}),
                prepare=AsyncMock(),
            )
            with patch.object(plugin, "_start_local_round") as spawn:
                result = await plugin._launch(
                    "binding",
                    {"model": "gpt-6.1-sol", "private_directory": tmp},
                    adapter,
                    host,
                    self.instance(
                        "instance_a", slot=0, current="exec_started", status="prepared"
                    ),
                )
                self.assertIsNone(result)
                spawn.assert_not_called()
                host.prepare.assert_not_awaited()
                adapter.preflight.assert_not_awaited()

    async def test_dispatch_poll_filters_active_executions_and_other_hosts_at_the_node(self):
        import httpx
        from cordate.app import Node
        from cordate.scaffold import initialize_project
        from cordate.web.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            initialize_project(root, template="blank", execution_source="host", model="fixture")
            async with Node(root, auto_drive=False) as node:
                identity = node.auth.issue_host("desktop", "fixture", {})
                alternate = node.auth.issue_host("another-desktop", "fixture", {})
                idle = node.runtime.list_instances()[0]["instance_id"]
                claimed = set()
                with node.store.transaction():
                    for index, status in enumerate(("starting", "running", "unknown", "settling") * 24):
                        iid, eid = f"instance_hold_{index}", f"exec_hold_{index}"
                        claimed.add(iid)
                        node.store.put_local("instances", iid, {
                            **self.instance(iid, slot=index + 1, status="prepared", current=eid),
                            "last_output":"deliberately retained historical detail " * 512,
                        })
                        node.store.put_local("executions", eid, {"status":status, "owner":identity["host_id"]})
                    for label, status, owner, trigger, extras in (
                        ("prepared", "prepared", identity, None, {}),
                        ("admitting", "admitting", identity, {"event_id":"pending-review"}, {}),
                        ("foreign", "prepared", alternate, None, {}),
                        ("closing", "prepared", identity, None, {"close_mode":"immediate"}),
                    ):
                        iid, eid = "instance_" + label, "exec_" + label
                        node.store.put_local("instances", iid, {
                            **self.instance(iid, slot=None if trigger else 120, trigger=trigger,
                                            status="prepared", current=eid), **extras,
                        })
                        node.store.put_local("executions", eid, {"status":status, "owner":owner["host_id"]})
                    node.store.put_local("instances", "instance_manual", self.instance("instance_manual"))
                app = create_app(node, manage_lifecycle=False)
                transport = httpx.ASGITransport(app=app)
                url = "http://127.0.0.1:8765"
                async with HostClient(url, identity["token"], transport=transport) as host:
                    legacy = await host.instances(include_history=False, ready_only=True)
                    listed = {row["instance_id"]:row for row in legacy}
                    self.assertTrue(claimed <= listed.keys())
                    self.assertIn("last_output", listed[next(iter(claimed))])
                    candidates = await host.instances(dispatch_candidates=True)
                    expected = {idle, "instance_admitting", "instance_prepared"}
                    self.assertEqual(expected, {row["instance_id"] for row in candidates})
                    self.assertEqual("instance_admitting", plugin._candidates(candidates)[0]["instance_id"])
                    self.assertTrue(all("last_output" not in row for row in candidates))
                    self.assertLess(len(json.dumps(candidates).encode()), len(json.dumps(legacy).encode()) / 100)
                    with patch.object(node.state, "ready", False):
                        self.assertEqual([], await host.instances(dispatch_candidates=True))
                async with HostClient(url, alternate["token"], transport=transport) as host:
                    candidates = await host.instances(dispatch_candidates=True)
                    self.assertEqual({idle, "instance_foreign"}, {row["instance_id"] for row in candidates})
                    receipt = await node.state.submit_control_change({"kind":"project_status", "status":"paused"})
                    self.assertEqual("committed", receipt["status"])
                    self.assertEqual([], await host.instances(dispatch_candidates=True))

    async def test_dispatch_candidates_follow_the_managed_workspace_snapshot(self):
        import httpx
        from cordate.app import Node
        from cordate.scaffold import initialize_project
        from cordate.spaces import load_spaces, save_catalog
        from cordate.web.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            initialize_project(root, template="blank", execution_source="host", model="fixture")
            async with Node(root, auto_drive=False) as node:
                identity = node.auth.issue_host("desktop", "fixture", {})
                catalog = load_spaces(root)
                primary = catalog["primary"]
                catalog["profiles"]["other"] = {}
                task = {"id": "selected", "material": "notes"}
                with node.store.transaction():
                    for i, role, ref in (
                        ("match", "worker", {"material": "notes", "id": "selected"}),
                        ("wrong_role", "reviewer", task),
                        ("wrong_record", "worker", {**task, "id": "unrelated"}),
                        ("extra_field", "worker", {**task, "field": "not-part-of-the-scope"}),
                    ):
                        iid = "instance_" + i
                        node.store.put_local("instances", iid, {
                            **self.instance(iid, slot=10), "role_id": role, "task_ref": ref,
                        })
                app = create_app(node, manage_lifecycle=False)
                transport = httpx.ASGITransport(app=app)
                async with HostClient("http://127.0.0.1:8765", identity["token"], transport=transport) as host:
                    routes = (
                        ({"mode": "idle", "space": primary}, None),
                        ({"mode": "continuous", "space": "other"}, None),
                        ({"mode": "continuous", "space": primary}, {"mode": "continuous", "space": "other"}),
                    )
                    for execution, pending in routes:
                        save_catalog(root, {**catalog, "execution": execution, "pending": pending})
                        with patch.object(node.store, "host_dispatch_candidates") as lookup:
                            lookup.return_value = []
                            self.assertEqual([], await host.instances(dispatch_candidates=True))
                            lookup.assert_not_called()
                        self.assertIn("instance_match", {item["instance_id"] for item in await host.instances()})

                    selected = {"mode": "input", "space": primary, "role": "worker", "task": task}
                    save_catalog(root, {**catalog, "execution": selected})
                    with patch("cordate.spaces.load_spaces", wraps=load_spaces) as read_catalog:
                        items = await host.instances(dispatch_candidates=True)
                    read_catalog.assert_called_once()
                    self.assertEqual(["instance_match"], [item["instance_id"] for item in items])
                    self.assertNotIn("task_ref", items[0])
                    self.assertTrue(node.runtime.can_dispatch(node.runtime._instance("instance_match")))
                    self.assertFalse(node.runtime.can_dispatch(node.runtime._instance("instance_extra_field")))

                    save_catalog(root, {**catalog, "execution": {"mode": "continuous", "space": primary}})
                    hints = {item["instance_id"] for item in await host.instances(dispatch_candidates=True)}
                    self.assertTrue({"instance_match", "instance_wrong_role", "instance_wrong_record"} <= hints)

    async def test_dispatch_candidates_on_older_node_preserves_original_claim_checks(self):
        import httpx

        claimed = self.instance("instance_claimed", slot=0, current="exec_previous", status="prepared")
        idle = self.instance("instance_idle", slot=1)
        requests = []
        async def legacy_http(request):
            requests.append(request.url.path)
            if request.url.path == "/api/host/instances":
                self.assertEqual("true", request.url.params.get("dispatch_candidates"))
                return httpx.Response(200, json={"items":[claimed, idle]})
            if request.url.path == "/api/host/executions/exec_previous":
                return httpx.Response(200, json={"spec":{"model":"fixture"}, "status":"starting"})
            if request.url.path == "/api/host/prepare":
                self.assertEqual({"instance_id":idle["instance_id"]}, json.loads(request.content))
                return httpx.Response(200, json={"spec":{"model":"fixture", "execution_id":"exec_new"},
                                                  "execution_token":"test-only"})
            self.assertEqual("/api/host/executions/exec_new/report", request.url.path)
            return httpx.Response(200, json={"status":"starting", "launch_allowed":True})

        adapter = SimpleNamespace(preflight=AsyncMock(return_value={
            "available":True, "context_isolation":True,"separate_system_prompt":True, "tools":True,
        }))
        with tempfile.TemporaryDirectory() as tmp, patch.object(plugin, "_start_local_round", return_value=41) as spawn:
            binding = {"private_directory":tmp, "model":"fixture"}
            async with HostClient("http://127.0.0.1:8765", "test-only", transport=httpx.MockTransport(legacy_http)) as host:
                eligible = await host.instances(include_history=False, ready_only=True, dispatch_candidates=True)
                returned = [await plugin._launch("binding", binding, adapter, host, row)
                            for row in plugin._candidates(eligible)]
            self.assertIsNone(returned[0])
            self.assertEqual("exec_new", returned[1]["execution_id"])
            adapter.preflight.assert_awaited_once_with("fixture")
            spawn.assert_called_once()
        self.assertEqual(["/api/host/instances", "/api/host/executions/exec_previous", "/api/host/prepare",
                          "/api/host/executions/exec_new/report"], requests)
