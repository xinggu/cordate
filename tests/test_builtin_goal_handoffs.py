"""Acceptance and phase authority through ordinary template initialization, actors and durable state."""

import tempfile
import unittest
from pathlib import Path

import phase_driver
from test_xean_profile_invariants import CAPS

from cordate.app import Node
from cordate.scaffold import initialize_project

# Fixed expected roles and terminal stages are independent of the template under test.
PLANS = {
    "research": ("coordinator", "reviewer", "全项目验收"),
    "danus": ("main", "main", "全项目验收"),
    "pharos": ("main", "main", "全项目验收"),
    "pharos-simple": ("main", "main", "全项目验收"),
    "xean": ("coordinator", "coordinator", "结果归档"),
    "virtual_lab": ("coordinator", "coordinator", "会议验收"),
    "storm": ("coordinator", "coordinator", "文章验收"),
    "sciagents": ("coordinator", "coordinator", "报告归档"),
    "aletheia": ("coordinator", "coordinator", "结果归档"),
    "software_team": ("lead", "lead", "交付验收"),
    "film_crew": ("lead", "lead", "交付验收"),
    "public_opinion": ("lead", "lead", "报告验收"),
}


class TemplateHandoffs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    async def start(self, name):
        path = self.root / name
        initialize_project(path, template=name, model=CAPS["model"], unbounded=True)
        return await Node(path, auto_drive=False).start()

    async def actor(self, n, role):
        await n.runtime.reconcile()
        i = next(
            i
            for i in n.runtime.list_instances()
            if i["role_id"] == role and i["status"] == "idle"
        )
        model = n.config.resolve(i["group_id"])["model"]
        caps = {
            **CAPS,
            "reasoning_effort": True,
            "reasoning_efforts": ["high", "xhigh", "max", "ultra"],
            "model": model,
            "model_admission": {**CAPS["model_admission"], "model": model},
        }
        run = await n.runtime.prepare_execution(i["instance_id"], capabilities=caps)
        eid = run["execution_id"]
        await n.runtime.report_execution(eid, {"kind": "starting", "report_seq": 0})
        await n.runtime.report_execution(
            eid, {"kind": "started", "report_seq": 1, "handle": "fixture:" + eid}
        )
        return n.runtime.execution_principal(eid)

    async def phase(self, n, p, stage, **metadata):
        return await n.state.call(
            "set_status",
            {"material": "goal", "id": "project_goal", "status": stage, **metadata},
            p,
        )

    async def commit(self, n, p, tool, args):
        r = await n.state.call(tool, args, p)
        self.assertEqual("committed", r["status"], r)
        return {"material": args["material"], "id": r["result"]["record_ids"][0]}

    async def test_all_managers_advance_return_and_reject_unearned_completion(
        self,
    ):
        for name, (manager, finisher, last) in PLANS.items():
            with self.subTest(template=name):
                n = await self.start(name)
                try:
                    rule = n.config.project["completion"]
                    schema = n.config.states["goal"]
                    self.assertEqual(
                        ("goal", [finisher]), (rule["goal"], list(rule["writer_roles"]))
                    )
                    stages = list(schema["status_values"][:-1])
                    self.assertEqual(last, stages[-1])
                    self.assertEqual(stages[0], n.state.goal_phase()["status"])
                    self.assertEqual(
                        set(n.config.characters),
                        set().union(*schema["phase_roles"].values()),
                    )
                    self.assertTrue(
                        all(
                            manager in roles for roles in schema["phase_roles"].values()
                        )
                    )
                    for rid, c in n.config.characters.items():
                        grant = c["permissions"].get("write", {}).get("goal", {})
                        self.assertEqual(rid in {manager, finisher}, bool(grant), rid)
                        self.assertEqual(
                            rid == finisher,
                            any(
                                t["to"] == "complete"
                                for t in grant.get("transitions", ())
                            ),
                            rid,
                        )
                    actor = await self.actor(n, manager)
                    for stage in [*stages[1:], stages[-2], stages[-1]]:
                        await phase_driver.enter(n, phase=stage, actor=actor)
                        self.assertEqual(stage, n.state.goal_phase()["status"])
                    wrong = [{"material": "goal", "id": "project_goal"}]
                    denied = await self.phase(n, actor, "complete", evidence_refs=wrong)
                    self.assertEqual("rejected", denied["status"])
                    self.assertEqual(
                        "permission_denied"
                        if manager != finisher
                        else "goal_evidence_required",
                        denied["error"]["code"],
                    )
                    self.assertEqual(
                        "rejected",
                        (
                            await self.phase(
                                n, n.operator(), "complete", evidence_refs=wrong
                            )
                        )["status"],
                    )
                    self.assertFalse(n.state.project_complete())
                finally:
                    await n.close()

    async def test_failed_acceptance_preserves_both_records_and_retry_is_idempotent(
        self,
    ):
        from dataclasses import replace

        n = await self.start("software_team")
        try:
            lead = await self.actor(n, "lead")
            answer = await self.commit(
                n,
                lead,
                "append",
                {"material": "answers", "entry": {"domain": {"answer": "答案已归档"}}},
            )
            delivery = await self.commit(
                n,
                lead,
                "append",
                {
                    "material": "delivery",
                    "entry": {"domain": {"summary": "限定问答", "review": answer}},
                },
            )
            args = {**delivery, "status": "accepted", "evidence_refs": [answer]}
            early = await n.state.call("set_status", args, lead)
            self.assertEqual("invalid_transition", early["error"]["code"])
            self.assertEqual(
                "pending", n.store.get_record("delivery", delivery["id"])["status"]
            )
            await self.phase(n, lead, "交付验收")
            restricted = replace(
                lead,
                permission_layers=(
                    *lead.permission_layers,
                    {
                        "read": {"delivery": {}, "answers": {}, "goal": {}},
                        "write": {"delivery": {"actions": ["set_status"]}},
                    },
                ),
            )
            denied = await n.state.call("set_status", args, restricted)
            self.assertEqual("permission_denied", denied["error"]["code"])
            self.assertEqual(
                "pending", n.store.get_record("delivery", delivery["id"])["status"]
            )
            self.assertFalse(n.state.project_complete())
            accepted = await n.state.call(
                "set_status", args, lead, operation_id="one-final-acceptance"
            )
            self.assertEqual("committed", accepted["status"], accepted)
            again = await n.state.call(
                "set_status", args, lead, operation_id="one-final-acceptance"
            )
            self.assertEqual(accepted, again)
            phase_driver.verify_archived_goal(n)
        finally:
            await n.close()

    async def test_research_result_survives_interruption_until_its_own_review_is_closed(
        self,
    ):
        n = await self.start("research")
        try:
            main = await self.actor(n, "coordinator")
            task = await self.commit(
                n,
                main,
                "append",
                {
                    "material": "tasks",
                    "entry": {
                        "domain": {
                            "task_kind": "project_completion",
                            "goal": "完成对公开样本的核对",
                        }
                    },
                },
            )
            await self.phase(n, main, "研究与核验")
            # The ordinary select step is read-only; the operator contributes a proposal as an independent author.
            proposal = await self.commit(
                n,
                n.operator(),
                "append",
                {
                    "material": "proposals",
                    "entry": {
                        "domain": {
                            "action": "set_status",
                            "target_material": "tasks",
                            "target_ref": task,
                            "requested_status": "done",
                            "summary": "样本清单已复核",
                        }
                    },
                },
            )
            await self.phase(n, main, "全项目验收")
            reviewer = await self.actor(n, "reviewer")
            await self.commit(
                n,
                reviewer,
                "set_status",
                {**task, "status": "done", "evidence_refs": [proposal]},
            )
            self.assertFalse(n.state.project_complete())
            wrong = await self.phase(n, reviewer, "complete", evidence_refs=[task])
            self.assertEqual("goal_evidence_required", wrong["error"]["code"])
            bad = await n.state.call(
                "set_status",
                {
                    **proposal,
                    "status": "accepted",
                    "reason": "缺少对应任务",
                    "evidence_refs": [proposal],
                },
                reviewer,
            )
            self.assertEqual("rejected", bad["status"])
            await n.runtime.report_execution(
                reviewer.execution_id,
                {
                    "kind": "finished",
                    "report_seq": 2,
                    "reason": "failed",
                    "ended_confirmed": True,
                    "usage": {"tokens": 0, "execution_seconds": 0},
                },
            )
        finally:
            await n.close()
        n = await Node(self.root / "research", auto_drive=False).start()
        try:
            self.assertFalse(n.state.project_complete())
            self.assertEqual(
                "pending", n.store.get_record("proposals", proposal["id"])["status"]
            )
            reviewer = await self.actor(n, "reviewer")
            await self.commit(
                n,
                reviewer,
                "set_status",
                {
                    **proposal,
                    "status": "accepted",
                    "reason": "依据已经归档",
                    "evidence_refs": [task],
                },
            )
            self.assertTrue(n.state.project_complete())
            goal = n.store.get_record("goal", "project_goal")
            self.assertEqual([task, proposal], goal["status_note"]["evidence_refs"])
            self.assertEqual("reviewer", goal["status_note"]["author"]["role_id"])
            self.assertEqual(
                n.store.get_record("proposals", proposal["id"])["_status_writer"][
                    "operation_id"
                ],
                goal["_status_writer"]["operation_id"],
            )
        finally:
            await n.close()
