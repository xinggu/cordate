"""Goal phases use one confirmed material and the ordinary execution/exit protocols."""

import asyncio
from dataclasses import replace
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

import test_team_folders as fixtures
import yaml
from test_xean_profile_invariants import CAPS

from cordate.app import Node
from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.scaffold import initialize_project


def configure_goal(root, **options):
    initialize_project(
        root,
        template="software_team",
        model=CAPS["model"],
        use_config_defaults=True,
        **options,
    )
    design = next(root.rglob("agents.yaml")).parent
    # Exercise the independently configurable goal type, without the built-in team's evidence link.
    agents=design/"agents.yaml"
    policy=yaml.safe_load(agents.read_text())
    policy["project"]["completion"].pop("goal",None)
    agents.write_text(yaml.safe_dump(policy,allow_unicode=True))
    path = design / "states/goal.yaml"
    state = {
        "name": "项目目标",
        "kind": "project_goal",
        "domain_fields": {},
        "initial_status": "计划",
        "status_values": ["计划", "开发", "评审", "complete"],
        "phase_roles": {
            "计划": ["lead", "product"],
            "开发": ["lead", "developer"],
            "评审": ["lead", "integrator"],
        },
        "status_transitions": [
            {"from": ["计划", "评审"], "to": "开发"},
            {"from": ["开发"], "to": "评审"},
            {"from": ["计划", "开发", "评审"], "to": "complete"},
        ],
    }
    path.write_text(yaml.safe_dump(state, allow_unicode=True))
    lead_file = design / "characters/lead.yaml"
    role = yaml.safe_load(lead_file.read_text())
    role["permissions"]["read"]["goal"] = {}
    role["permissions"]["write"]["goal"] = {"actions": ["set_status"]}
    lead_file.write_text(yaml.safe_dump(role, allow_unicode=True))
    return path


class ProjectGoalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.path = configure_goal(self.root)
        self.f = fixtures.TeamWorkflows()
        self.f.calls = 0
        self.node = await Node(self.root, auto_drive=False).start()
        self.addAsyncCleanup(self.node.close)
        await self.node.runtime.reconcile()
        self.goal = {"material": "goal", "id": "project_goal"}

    async def phase(self, status, expected=None):
        args = {**self.goal, "status": status}
        if expected:
            args["expected_status"] = expected
        return await self.node.state.call("set_status", args, self.node.operator())

    async def test_prompt_only_receives_the_authorized_confirmed_phase(self):
        n = self.node
        lead = await self.f.begin(n, "lead")
        spec = n.runtime.get_execution(lead)["spec"]
        self.assertIn("当前课题状态：进行中。当前目标阶段：「计划」。", spec["system_prompt"])
        principal = n.runtime.execution_principal(lead)
        self.assertEqual("计划", n.state.project_goal_snapshot(acl=n.state._guard(principal))["phase"]["status"])
        restricted = replace(principal, permission_layers=(*principal.permission_layers, {"read": {"goal": {"fields": ["id"]}}}))
        self.assertIsNone(n.state.project_goal_snapshot(acl=n.state._guard(restricted))["phase"])

        await self.f.append(n, lead, "tasks", {"stage": "product", "goal": "撰写需求"})
        product = await self.f.begin(n, "product")
        hidden = n.runtime.get_execution(product)["spec"]["system_prompt"]
        self.assertIn("当前课题状态：进行中。", hidden)
        self.assertNotIn("当前目标阶段", hidden)

    async def test_single_record_transitions_permissions_and_terminal_restart(self):
        n = self.node
        self.assertEqual(
            "计划",
            (await n.state.call("get", self.goal, n.operator()))["record"]["status"],
        )
        for action, args in [
            ("append", {"material": "goal", "entry": {}}),
            ("invalidate", {**self.goal, "reason": "remove"}),
            ("replace", {**self.goal, "replacement": {"domain": {}}, "reason": "copy"}),
        ]:
            self.assertEqual(
                "rejected", (await n.state.call(action, args, n.operator()))["status"]
            )
        self.assertEqual("rejected", (await self.phase("评审"))["status"])
        lead = await self.f.begin(n, "lead")
        described = await self.f.call(n, lead, "state.describe", {"material": "goal"})
        self.assertEqual(
            ["lead", "developer"], described["project_goal"]["phase_roles"]["开发"]
        )
        self.assertEqual([], described["project_goal"]["phase_roles"]["complete"])
        await self.f.append(n, lead, "tasks", {"stage": "product", "goal": "撰写需求"})
        product = await self.f.begin(n, "product")
        response = await self.f.call(
            n, product, "state.set_status", {**self.goal, "status": "complete"}
        )
        self.assertEqual("rejected", response["status"])
        result = await self.f.call(
            n,
            lead,
            "state.set_status",
            {**self.goal, "status": "开发", "expected_status": "计划"},
        )
        self.assertEqual("committed", result["status"])
        self.assertEqual("rejected", (await self.phase("complete", "计划"))["status"])
        self.assertEqual("committed", (await self.phase("complete", "开发"))["status"])
        self.assertTrue(n.state.project_complete())
        with self.assertRaises(ResearchError):
            await n.runtime.checkpoint(lead)
        self.assertEqual("rejected", (await self.phase("开发"))["status"])
        await n.runtime.reconcile()
        for eid in (lead, product):
            self.assertEqual("stopping", n.runtime.get_execution(eid)["status"])
            await n.runtime.report_execution(
                eid,
                {
                    "kind": "finished",
                    "report_seq": 2,
                    "reason": "stopped",
                    "usage": {"tokens": 0, "execution_seconds": 0},
                    "ended_confirmed": True,
                },
            )
        await n.runtime.reconcile()
        self.assertTrue(
            all(i["status"] == "closed" for i in n.runtime.list_instances())
        )
        await n.close()
        reopened = await Node(self.root, auto_drive=False).start()
        self.addAsyncCleanup(reopened.close)
        self.assertTrue(reopened.state.project_complete())
        await reopened.runtime.reconcile()
        self.assertTrue(
            all(i["status"] == "closed" for i in reopened.runtime.list_instances())
        )

    async def test_trigger_waits_and_interrupted_owner_returns_without_duplicate(self):
        n = self.node
        lead = await self.f.begin(n, "lead")
        task = await self.f.append(
            n, lead, "tasks", {"stage": "developer", "goal": "实现接口"}
        )
        await n.runtime.reconcile()
        self.assertFalse(
            any(i["role_id"] == "developer" for i in n.runtime.list_instances())
        )
        await self.phase("开发")
        actor = await self.f.begin(n, "developer")
        iid = n.runtime.get_execution(actor)["instance_id"]
        await self.phase("评审")
        await self.phase("开发")
        with self.assertRaises(ResearchError) as cm:
            await n.runtime.checkpoint(actor)
        self.assertEqual("goal_phase_inactive", cm.exception.code)
        await n.runtime.reconcile()
        self.assertEqual("stopping", n.runtime.get_execution(actor)["status"])
        await n.runtime.report_execution(
            actor,
            {
                "kind": "finished",
                "reason": "stopped",
                "report_seq": 2,
                "ended_confirmed": True,
                "usage": {"tokens": 0, "execution_seconds": 0},
            },
        )
        await self.phase("评审")
        await n.runtime.reconcile()
        parked = n.runtime._instance(iid)
        self.assertEqual(
            ("waiting_phase", 0, task),
            (parked["status"], parked["cycles"], parked["task_ref"]),
        )
        await self.phase("开发")
        resumed = await self.f.begin(n, "developer")
        self.assertNotEqual(actor, resumed)
        self.assertEqual(iid, n.runtime.get_execution(resumed)["instance_id"])
        await n.runtime.checkpoint(resumed)
        await n.runtime.checkpoint(lead)
        self.assertEqual(
            1, sum(i["role_id"] == "developer" for i in n.runtime.list_instances())
        )

    async def test_prepared_round_is_retired_and_stale_phase_version_is_rejected(self):
        n = self.node
        lead = await self.f.begin(n, "lead")
        await self.f.append(n, lead, "tasks", {"stage": "product", "goal": "需求"})
        await n.runtime.reconcile()
        iid = next(
            i["instance_id"]
            for i in n.runtime.list_instances()
            if i["role_id"] == "product"
        )
        caps = {**CAPS, "model": n.config.deployment["defaults"]["model"]}
        caps["model_admission"] = {**CAPS["model_admission"], "model": caps["model"]}
        run = await n.runtime.prepare_execution(iid, capabilities=caps)
        await self.phase("开发")
        with self.assertRaises(ResearchError):
            await n.runtime.report_execution(
                run["execution_id"], {"kind": "starting", "report_seq": 0}
            )
        await n.runtime.reconcile()
        self.assertEqual("waiting_phase", n.runtime._instance(iid)["status"])
        revision = (
            await n.state.call(
                "get", {**self.goal, "include_revision": True}, n.operator()
            )
        )["revision"]
        await self.phase("评审")
        await self.phase("开发")
        stale = await n.state.call(
            "set_status",
            {
                **self.goal,
                "status": "complete",
                "expected_status": "开发",
                "expected_revision": revision,
            },
            n.operator(),
        )
        self.assertEqual("conflict", stale["error"]["code"])
        self.assertFalse(n.state.project_complete())

    async def test_exit_before_local_stop_preserves_bound_task_and_cycle(self):
        n = self.node
        lead = await self.f.begin(n, "lead")
        task = await self.f.append(
            n, lead, "tasks", {"stage": "developer", "goal": "接回被中断的模块"}
        )
        await self.phase("开发")
        actor = await self.f.begin(n, "developer")
        iid = n.runtime.get_execution(actor)["instance_id"]
        await self.phase("评审")
        await n.runtime.report_execution(
            actor,
            {
                "kind": "finished",
                "report_seq": 2,
                "reason": "stopped",
                "ended_confirmed": True,
                "usage": {"tokens": 0, "execution_seconds": 0},
            },
        )
        waiting = n.runtime._instance(iid)
        self.assertEqual(
            ("waiting_phase", 0, task),
            (waiting["status"], waiting["cycles"], waiting["task_ref"]),
        )
        await self.phase("开发")
        resumed = await self.f.begin(n, "developer")
        self.assertEqual(iid, n.runtime.get_execution(resumed)["instance_id"])

    async def test_completing_role_stops_its_own_live_worker(self):
        from types import SimpleNamespace

        from cordate_executors.driver import Driver

        n = self.node
        lead = await self.f.begin(n, "lead")
        worker = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(90)"
        )
        driver = Driver(n.config, n.runtime, n.tools)

        async def cancel(eid):
            self.assertEqual(lead, eid)
            if worker.returncode is None:
                worker.terminate()
            await worker.wait()

        done = asyncio.Event()
        monitor = asyncio.create_task(
            driver._watch_execution(lead, SimpleNamespace(cancel=cancel), done)
        )
        try:
            confirmed = await self.f.call(
                n, lead, "state.set_status", {**self.goal, "status": "complete"}
            )
            self.assertEqual("committed", confirmed["status"])
            await asyncio.wait_for(monitor, 8)
            self.assertIsNotNone(worker.returncode)
            await n.runtime.report_execution(
                lead,
                {
                    "kind": "finished",
                    "report_seq": 2,
                    "reason": "stopped",
                    "ended_confirmed": True,
                    "usage": {"tokens": 0, "execution_seconds": 0},
                },
            )
            await n.runtime.reconcile()
            self.assertTrue(
                all(i["status"] == "closed" for i in n.runtime.list_instances())
            )
        finally:
            done.set()
            if worker.returncode is None:
                worker.kill()
                await worker.wait()
            await asyncio.gather(monitor, return_exceptions=True)
            await driver.close()

    def test_complete_has_no_outgoing_transition_or_active_role(self):
        schema = yaml.safe_load(self.path.read_text())
        for edit in (
            {"phase_roles": {**schema["phase_roles"], "complete": ["lead"]}},
            {
                "status_transitions": [
                    *schema["status_transitions"],
                    {"from": ["complete"], "to": "计划"},
                ]
            },
            {"initial_status": "complete"},
            {"phase_roles": {"计划": ["missing"]}},
            {"scope": "node_private"},
        ):
            self.path.write_text(yaml.safe_dump({**schema, **edit}, allow_unicode=True))
            with self.assertRaises(ResearchError):
                load_project(self.root)


class ReplicatedGoalTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(importlib.util.find_spec("iroh"), "optional iroh transport")
    async def test_complete_stops_running_remote_role(self):
        import asyncio

        from cordate.config.sources import local_directory
        from cordate.scaffold import join_project, write_private_json

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        path = configure_goal(root / "a", lan=True, node_id="a")

        def setup(local, peer=False):
            f = local / "agents.yaml"
            doc = yaml.safe_load(f.read_text())
            dep = doc["deployment"]
            dep["network"]["iroh"]["bind_addr"] = "127.0.0.1:0"
            if peer:
                dep["instance_groups"] = {
                    "test_product": {"character": "product", "count": 1}
                }
            f.write_text(yaml.safe_dump(doc, allow_unicode=True))

        setup(path.parent.parent)
        a = await Node(root / "a", auto_drive=False).start()
        self.addAsyncCleanup(a.close)

        async def until(predicate):
            async with asyncio.timeout(30):
                while not predicate():
                    await asyncio.sleep(0.05)

        await until(lambda: a.state.ready)
        await a.runtime.reconcile()
        await until(lambda: a.state.goal_phase()["initialized"])
        offer = write_private_json(
            root / "join.json",
            a.network.join_info(node_id="b", include_publication=True),
        )
        peer = join_project(
            offer,
            root / "b",
            node_id="b",
            lan=True,
            model=CAPS["model"],
            execution_source="host",
        )
        setup(local_directory(peer.root), peer=True)
        b = await Node(peer.root, auto_drive=False).start()
        self.addAsyncCleanup(b.close)
        await until(lambda: a.state.ready and b.state.ready)
        await b.runtime.reconcile()
        iid = next(
            i["instance_id"]
            for i in b.runtime.list_instances()
            if i["role_id"] == "product"
        )
        spec = await b.runtime.prepare_execution(iid, capabilities=CAPS)
        eid = spec["execution_id"]
        await b.runtime.report_execution(eid, {"kind": "starting", "report_seq": 0})
        await b.runtime.report_execution(
            eid, {"kind": "started", "report_seq": 1, "handle": "fixture:peer"}
        )
        transition = await a.state.call(
            "set_status",
            {"material": "goal", "id": "project_goal", "status": "complete"},
            a.operator(),
        )
        self.assertEqual("committed", transition["status"], transition)
        await until(b.state.project_complete)
        with self.assertRaises(ResearchError):
            await b.runtime.checkpoint(eid)
        await b.runtime.reconcile()
        self.assertEqual("stopping", b.runtime.get_execution(eid)["status"])
        await b.runtime.report_execution(
            eid,
            {
                "kind": "finished",
                "report_seq": 2,
                "reason": "stopped",
                "ended_confirmed": True,
                "usage": {"tokens": 0, "execution_seconds": 0},
            },
        )
        self.assertEqual("closed", b.runtime._instance(iid)["status"])
