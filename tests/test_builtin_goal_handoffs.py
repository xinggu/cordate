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

    async def finish_actor(self, n, p):
        return await n.runtime.report_execution(
            p.execution_id,
            {
                "kind": "finished",
                "report_seq": 2,
                "reason": "completed",
                "ended_confirmed": True,
                "usage": {"tokens": 0, "execution_seconds": 0},
                "session_id": "fixture-" + p.execution_id,
            },
        )

    async def create_task(self, n, p, kind, input):
        receipt = await n.state.call(
            "state.task_create",
            {"material": "tasks", "kind": kind, "input": input},
            p,
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return {
            "material": "tasks",
            "id": receipt["result"]["record_ids"][0],
        }

    async def accepted_fact(self, n, creator, statement):
        task = await self.create_task(
            n,
            creator,
            "review_fact",
            {
                "statement": statement,
                "proof": "A complete written argument for this controlled test.",
                "predecessors": [],
            },
        )
        await n.runtime.reconcile()
        verifier = await self.actor(n, "verifier")
        written = await self.commit(
            n,
            verifier,
            "state.append",
            {
                "material": "facts",
                "entry": {
                    "record_type": "node",
                    "domain": {
                        "statement": statement,
                        "proof": "A complete written argument for this controlled test.",
                        "predecessors": [],
                    },
                },
            },
        )
        reply = await n.state.call(
            "state.task_reply",
            {
                **task,
                "result": "accepted",
                "reason": "Controlled complete review",
                "output": {
                    "summary": "Controlled complete review",
                    "critical_errors": [],
                    "gaps": [],
                    "undefined_symbols": [],
                    "repair_hints": "",
                },
                "evidence_refs": [written],
            },
            verifier,
        )
        self.assertEqual("committed", reply["status"], reply)
        await self.finish_actor(n, verifier)
        await n.runtime.reconcile()
        return task, written

    async def test_task_profiles_complete_directly_through_project_status_without_goal_stage(
        self,
    ):
        for name in ("danus", "pharos", "pharos-simple"):
            with self.subTest(template=name):
                await self.complete_without_goal(name)

    async def complete_without_goal(self, name):
        n = await self.start(name)
        try:
            self.assertNotIn("goal", n.config.states)
            self.assertIsNone(n.state.goal_material)
            self.assertIsNone(n.state.goal_phase())
            self.assertEqual({}, n.config.triggers)
            completion = n.config.project["completion"]
            self.assertNotIn("goal", completion)
            self.assertEqual("project_status", completion["material"])
            self.assertEqual(["main"], completion["writer_roles"])
            for role_id, character in n.config.characters.items():
                write = character.get("permissions", {}).get("write", {})
                if role_id == "main":
                    self.assertEqual(["append"], write["project_status"]["actions"])
                else:
                    self.assertNotIn("project_status", write)

            main = await self.actor(n, "main")
            worker = await self.actor(n, "worker")
            creator = main if name == "danus" else worker
            fact_task, fact = await self.accepted_fact(
                n, creator, "Verified premise covering the stated target"
            )
            second_task, needs_review_fact = await self.accepted_fact(
                n, creator, "A second fact that later loses verified status"
            )
            recheck = await self.create_task(
                n,
                main,
                "recheck",
                {
                    "reason": "The second fact no longer satisfies review",
                    "source_ref": needs_review_fact,
                    "action": "set_status",
                    "requested_status": "needs_review",
                    "affected_refs": [needs_review_fact],
                },
            )
            await n.runtime.reconcile()
            verifier = await self.actor(n, "verifier")
            await self.commit(
                n,
                verifier,
                "state.set_status",
                {
                    **needs_review_fact,
                    "status": "needs_review",
                    "reason": "The second fact no longer satisfies review",
                    "evidence_refs": [needs_review_fact],
                },
            )
            reply = await n.state.call(
                "state.task_reply",
                {
                    **recheck,
                    "result": "done",
                    "reason": "Marked the second fact for review",
                    "output": {
                        "outcome": "marked_for_review",
                        "report": "The second fact is no longer verified.",
                        "affected_refs": [needs_review_fact],
                        "result_refs": [needs_review_fact],
                    },
                    "evidence_refs": [needs_review_fact],
                },
                verifier,
            )
            self.assertEqual("committed", reply["status"], reply)
            await self.finish_actor(n, verifier)
            await n.runtime.reconcile()

            completion_args = {
                "material": "project_status",
                "entry": {
                    "domain": {
                        "kind": "completion",
                        "summary": "The verified fact covers the project target.",
                        "fact_refs": [],
                    }
                },
            }
            denied = await n.state.call("state.append", completion_args, worker)
            self.assertEqual("rejected", denied["status"], denied)
            self.assertEqual("permission_denied", denied["error"]["code"])

            for refs, code in (
                ([], "invalid_record"),
                ([{"material": "tasks", "id": fact_task["id"]}], "invalid_reference"),
                ([needs_review_fact], "invalid_reference"),
            ):
                completion_args["entry"]["domain"]["fact_refs"] = refs
                denied = await n.state.call("state.append", completion_args, main)
                self.assertEqual("rejected", denied["status"], denied)
                self.assertEqual(code, denied["error"]["code"])
            completion_args["entry"]["domain"]["fact_refs"] = [fact]
            accepted = await n.state.call("state.append", completion_args, main)
            self.assertEqual("committed", accepted["status"], accepted)

            self.assertTrue(n.state.project_complete())
            self.assertTrue((await n.runtime.status())["project_completed"])
            status = n.store.list_records("project_status")
            self.assertEqual(1, len(status))
            self.assertEqual(
                {
                    "kind": "completion",
                    "summary": "The verified fact covers the project target.",
                    "fact_refs": [fact],
                },
                status[0]["domain"],
            )
            self.assertEqual("main", status[0]["author"]["role_id"])
            self.assertIsNone(n.state.goal_phase())
            self.assertNotIn("goal", n.config.states)
            self.assertEqual({}, n.config.triggers)

            await self.finish_actor(n, main)
            await self.finish_actor(n, worker)
            await n.runtime.reconcile()
            self.assertTrue(
                all(
                    instance["status"] == "closed"
                    for instance in n.runtime.list_instances()
                )
            )
        finally:
            await n.close()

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
            missing_evidence = await n.state.call(
                "set_status", {**delivery, "status": "accepted"}, lead
            )
            self.assertEqual("rejected", missing_evidence["status"], missing_evidence)
            self.assertEqual("invalid_status", missing_evidence["error"]["code"])
            self.assertEqual(
                "pending", n.store.get_record("delivery", delivery["id"])["status"]
            )
            self.assertEqual(
                "active", n.store.get_record("answers", answer["id"])["record_state"]
            )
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
            self.assertTrue(n.state.project_complete())
            self.assertEqual(
                "accepted", n.store.get_record("delivery", delivery["id"])["status"]
            )
            self.assertEqual(
                "active", n.store.get_record("answers", answer["id"])["record_state"]
            )
            self.assertEqual(
                "lead", n.store.get_record("delivery", delivery["id"])["author"]["role_id"]
            )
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
