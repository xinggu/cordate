"""Native Xean research configuration through real Node, ACL and state tools.

Controlled executors supply scientific decisions. The assertions establish the
native protocol and its hard boundaries, not automatic mathematical correctness
or equivalence to the upstream deterministic acceptance program.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import yaml

from cordate.app import Node
from cordate.errors import ResearchError

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/xean"
ORIGINAL = "SECRET_ORIGINAL_ARGUMENT_9f6e"
REPORT = "SECRET_VERIFIER_REPORT_4b37"
TARGET = "For every real x >= 1, x*x >= x."
CAPS = {
    "available": True,
    "native_goal": False,
    "resume_session": True,
    "context_isolation": True, "separate_system_prompt": True,
    "tools": True,
    "usage_tokens": True,
    "usage_time": True,
    "hard_token_limit": False,
    "hard_time_limit": False,
    "model": "gpt-6-astra",
}
CAPS["model_admission"] = {
    "model": CAPS["model"],
    "source": "test-backend",
    "selection": "pinned_backend",
}


class XeanNativeConfiguration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "project"
        shutil.copytree(
            EXAMPLE,
            self.root,
            ignore=shutil.ignore_patterns(".cordate", "__pycache__", "*.pyc"),
        )
        project = yaml.safe_load((self.root / "agents.yaml").read_text())
        project["deployment"]["defaults"]["model"] = CAPS["model"]
        for policy in project.get("model_policies", {}).values():
            policy["allowed_model_ids"] = [CAPS["model"]]
        (self.root / "agents.yaml").write_text(
            yaml.safe_dump(project, sort_keys=False)
        )
        # Prove this example does not depend on a research profile extension.
        with patch(
            "cordate.extensions.importlib.metadata.entry_points", return_value=[]
        ):
            self.node = await Node(self.root, auto_drive=False).start()
        for timer in self.node._tasks:
            timer.cancel()
        await asyncio.gather(*self.node._tasks, return_exceptions=True)
        self.node._tasks.clear()
        self.calls = 0

    async def asyncTearDown(self):
        await self.node.close()
        self.temp.cleanup()

    async def begin(self, role, task=None):
        await self.node.runtime.reconcile()
        choices = [
            i
            for i in self.node.runtime.list_instances()
            if i["role_id"] == role
            and i["status"] == "idle"
            and (task is None or i.get("task_ref") == task)
        ]
        self.assertEqual(1, len(choices), choices)
        spec = await self.node.runtime.prepare_execution(
            choices[0]["instance_id"], capabilities=CAPS
        )
        start = await self.node.runtime.report_execution(
            spec["execution_id"], {"kind": "starting", "report_seq": 0}
        )
        self.assertTrue(start["launch_allowed"], start)
        await self.node.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "started",
                "report_seq": 1,
                "handle": "controlled:" + spec["execution_id"],
            },
        )
        return spec

    async def create_task(self, spec, rule, input_data):
        receipt = await self.mutate(
            spec,
            "task.delegate",
            {"rule": rule, "fields": {"input": input_data}},
        )
        return {"material": "tasks", "id": receipt["result"]["record_ids"][0]}

    async def explorer_round(self):
        """Create a controlled coordinator exploration task through the real API."""
        active = [i for i in self.node.runtime.list_instances() if i["role_id"] == "coordinator" and i.get("current_execution")]
        coordinator = self.node.runtime.get_execution(active[0]["current_execution"])["spec"] if active else await self.begin("coordinator")
        runs = self.node.store.list_records("search_runs")
        if runs:
            self.run_ref = {"material": "search_runs", "id": runs[0]["id"]}
        else:
            settings = json.loads((self.root / "assets/research.json").read_text())
            self.run_ref = await self.append(coordinator, "search_runs", {
                "problem": self.node.config.problem,
                "completion_criteria": "Meet the exact original mathematical task.",
                "max_explorer_turns": settings["max_explorer_turns"],
                "verify_on_solution": settings["verify_on_solution"],
            })
        fixed = self.node.store.get_record("search_runs", self.run_ref["id"])["domain"]
        task_records = [
            r for r in self.node.store.list_records("tasks")
            if r["domain"].get("kind") == "exploration"
        ]
        pending = next(
            (r for r in task_records if r["status"] in {"pending", "claimed", "active"}),
            None,
        )
        if pending:
            task = {"material": "tasks", "id": pending["id"]}
        else:
            task = await self.create_task(coordinator, "exploration", {
                "problem": fixed["problem"],
                "completion_criteria": fixed["completion_criteria"],
                "turn": len(task_records) + 1,
                "guidance": "Controlled fixture; independent mathematical direction is yours.",
                "run_ref": self.run_ref,
            })
        if not active:
            await self.finish(coordinator)
        return await self.begin("explorer", task)

    async def finish(self, spec, reason="completed", confirmed=True, seq=2):
        return await self.node.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "finished",
                "report_seq": seq,
                "reason": reason,
                "ended_confirmed": confirmed,
                "usage": {"tokens": 10, "execution_seconds": 0.01},
                "output": "Controlled executor ended; scientific results use state tools.",
            },
        )

    async def call(self, spec, tool, arguments):
        self.calls += 1
        return await self.node.invoke_execution_tool(
            spec["execution_id"],
            tool,
            arguments,
            f"{spec['execution_id']}:{self.calls}",
        )

    async def read(self, spec, material, rid):
        result = await self.call(spec, "state.get", {"material": material, "id": rid})
        self.assertEqual("completed", result["status"], result)
        return result["result"]["record"]

    async def mutate(self, spec, tool, arguments):
        result = await self.call(spec, tool, arguments)
        self.assertEqual("completed", result["status"], result)
        self.assertEqual("committed", result["result"]["status"], result)
        return result["result"]

    async def append(self, spec, material, domain, *, record_type="item", **metadata):
        if material == "notes" and spec["role_id"] == "explorer" and spec.get("task_ref"):
            domain = {"task_ref": spec["task_ref"], **domain}
        receipt = await self.mutate(
            spec,
            "state.append",
            {
                "material": material,
                "entry": {"record_type": record_type, "domain": domain, **metadata},
            },
        )
        return {"material": material, "id": receipt["result"]["record_ids"][0]}

    async def done(self, spec, ref, *, reason="Controlled stage result committed"):
        role = spec["role_id"]
        if role == "explorer":
            material, relation = "notes", "task_ref"
        elif role == "proof":
            material, relation = "proofs", "proof_task_ref"
        else:
            material, relation = "checks", "task_ref"
        outputs = [
            r for r in self.node.store.list_records(material)
            if r["domain"].get(relation) == ref and r["record_state"] == "active"
        ]
        self.assertTrue(outputs, "A controlled scientific task must have an actual output")
        refs = [{"material": material, "id": r["id"]} for r in outputs]
        return await self.mutate(
            spec,
            "task.reply",
            {"result": "done", "reason": reason, "evidence_refs": refs},
        )

    async def candidate(self, *, support_refs=(), text=None, completion_candidate=True):
        explorer = await self.explorer_round()
        note = await self.append(
            explorer,
            "notes",
            {
                "text": text or ORIGINAL + ": x*(x-1)>=0, so x*x>=x.",
                "summary": TARGET,
                "support_refs": list(support_refs),
                "kind": "claim",
            },
            record_type="node",
        )
        entry = {
            "record_type": "node",
            "domain": {
                "text": text or ORIGINAL + ": x*(x-1)>=0, so x*x>=x.",
                "note_ref": note,
                "support_refs": list(support_refs),
                "completion_candidate": completion_candidate,
            },
        }
        receipt = await self.mutate(
            explorer,
            "state.append",
            {
                "material": "proposals",
                "entry": {
                    "domain": {
                        "target_material": "facts",
                        "action": "append",
                        "candidate": entry,
                        "summary": TARGET,
                        "evidence_refs": [note],
                    }
                },
            },
        )
        proposal = {"material": "proposals", "id": receipt["result"]["record_ids"][0]}
        await self.done(explorer, explorer["task_ref"])
        await self.finish(explorer)
        return note, proposal, entry

    async def packet_input(self, note, proposal, **extra):
        runs = self.node.store.list_records("search_runs")
        fixed = runs[0]["domain"]
        original = self.node.store.get_record("notes", note["id"])
        support_refs = list(extra.pop("support_refs", []))
        support_text = "\n".join(
            json.dumps(
                self.node.store.get_record(r["material"], r["id"]),
                ensure_ascii=False,
            )
            for r in support_refs
        )
        summary = original["domain"].get("summary", "")
        if original["domain"].get("detailed_summary"):
            summary += "\n\nDetailed summary:\n" + original["domain"]["detailed_summary"]
        data = {
            "problem": fixed["problem"],
            "completion_criteria": fixed["completion_criteria"],
            "note_text": original["domain"]["text"],
            "note_summary": summary,
            "support_text": support_text,
            "candidate_ref": proposal,
            "note_ref": note,
            "support_refs": support_refs,
        }
        if "instruction" in extra:
            data["instruction"] = extra["instruction"]
        return data

    async def review_task(self, coordinator, kind, note, proposal, **extra):
        self.assertIn(kind, ("source", "correctness", "requirements"))
        data = await self.packet_input(note, proposal, **extra)
        return await self.create_task(coordinator, "review_" + kind, data)

    async def blind_task(self, coordinator, note, proposal, **extra):
        data = await self.packet_input(note, proposal, **extra)
        return await self.create_task(coordinator, "blind_review", data)

    async def check(self, spec, task, note, proposal, verdict="PASS", **extra):
        return await self.append(
            spec,
            "checks",
            {
                "task_ref": task,
                "candidate_ref": proposal,
                "note_ref": note,
                "kind": spec["role_id"],
                "verdict": verdict,
                "report": REPORT + ": controlled " + spec["role_id"],
                **extra,
            },
        )

    async def statement_stage(self, task, note, proposal, *, targets=None, premises=None):
        spec = await self.begin("statement", task)
        visible = await self.read(spec, "tasks", task["id"])
        ready = await self.check(
            spec, task, note, proposal, "READY", proof_task_ref=task
        )
        receipt = await self.mutate(
            spec,
            "task.reply",
            {
                "result": "ready",
                "reason": "Exact targets and permitted premises recorded for blind proof.",
                "output": {
                    "targets": list(
                        targets
                        or [note["id"] + ": " + TARGET + " Declared support: none."]
                    ),
                    "premises": list(premises or []),
                },
                "evidence_refs": [ready],
            },
        )
        self.assertEqual("proof", receipt["result"]["stage"], receipt)
        await self.finish(spec)
        return spec, ready, receipt, visible

    async def proof_stage(self, task, *, joint_proof=None, during=None):
        spec = await self.begin("proof", task)
        visible = await self.read(spec, "tasks", task["id"])
        text = joint_proof or (
            "For x>=1 both x and x-1 are nonnegative; "
            "x*(x-1)>=0 gives x*x>=x."
        )
        proof_ref = await self.append(
            spec,
            "proofs",
            {"proof_task_ref": task, "joint_proof": text},
        )
        proof_view = await self.read(spec, "proofs", proof_ref["id"])
        if during is not None:
            await during(spec, visible, proof_ref)
        receipt = await self.mutate(
            spec,
            "task.reply",
            {
                "result": "proved",
                "reason": "Independent proof committed for this blind review attempt.",
                "output": {"joint_proof": text, "proof_ref": proof_ref},
                "evidence_refs": [proof_ref],
            },
        )
        self.assertEqual("reconstruction", receipt["result"]["stage"], receipt)
        await self.finish(spec)
        return spec, proof_ref, receipt, visible, proof_view

    async def reconstruction_stage(
        self, task, note, proposal, *, verdict="PASS", extra=None
    ):
        spec = await self.begin("reconstruction", task)
        visible = await self.read(spec, "tasks", task["id"])
        fields = {"proof_task_ref": task}
        if extra:
            fields.update(extra)
        check = await self.check(spec, task, note, proposal, verdict, **fields)
        proof_meta = None
        proof_refs = [
            item["result"]["proof_ref"]
            for item in visible["domain"].get("stage_results", [])
            if item.get("stage") == "proof"
            and isinstance(item.get("result"), dict)
            and isinstance(item["result"].get("proof_ref"), dict)
        ]
        if len(proof_refs) == 1:
            proof_meta = await self.read(spec, "proofs", proof_refs[0]["id"])
        receipt = await self.mutate(
            spec,
            "task.reply",
            {
                "result": "done",
                "reason": "Reconstruction checks committed for the bound task.",
                "evidence_refs": [check],
            },
        )
        self.assertEqual("completed", receipt["result"]["status"], receipt)
        self.assertEqual("done", receipt["result"]["outcome"], receipt)
        await self.finish(spec)
        return spec, check, receipt, visible, proof_meta

    def assert_denied(self, response, code=None):
        if response["status"] == "failed":
            error = response["error"]
        else:
            self.assertEqual("rejected", response["result"]["status"], response)
            error = response["result"]["error"]
        if code:
            self.assertEqual(code, error["code"], response)
        return error

    async def test_native_template_preserves_archives_without_business_code(self):
        self.assertEqual([], self.node.runtime.extensions)
        self.assertEqual({}, self.node.config.tools)
        self.assertEqual(
            set(self.node.config.characters),
            {
                "explorer",
                "coordinator",
                "source",
                "correctness",
                "requirements",
                "statement",
                "proof",
                "reconstruction",
            },
        )
        self.assertFalse(list((self.root / "tools").rglob("*.py")))
        self.assertNotIn("work_items", self.node.config.states)
        self.assertNotIn("submissions", self.node.config.states)
        self.assertNotIn("goal", self.node.config.states)
        for removed in ("exploration_tasks", "proof_tasks", "review_tasks"):
            self.assertNotIn(removed, self.node.config.states)
        self.assertEqual(
            {
                "tasks", "notes", "facts", "proposals", "checks", "proofs",
                "filings", "review_feedback", "campaign", "search_runs",
                "user_messages",
            },
            set(self.node.config.states),
        )
        completion = self.node.config.project["completion"]
        self.assertNotIn("goal", completion)
        self.assertEqual("search_runs", completion["material"])
        self.assertEqual(["coordinator"], completion["writer_roles"])
        self.assertFalse(self.node.config.raw.get("triggers"))
        task_types = self.node.config.raw["tasks"]["types"]
        self.assertEqual(
            {
                "exploration",
                "review_source",
                "review_correctness",
                "review_requirements",
                "blind_review",
            },
            set(task_types),
        )
        self.assertEqual(
            ["statement", "proof", "reconstruction"],
            list(task_types["blind_review"]["stages"]),
        )
        self.assertEqual(
            ["coordinator"], task_types["blind_review"]["create_roles"]
        )
        manifest = json.loads((self.root / "assets/provenance.json").read_text())
        for record in manifest["upstream_files"]:
            data = (self.root / record["saved_as"]).read_bytes()
            self.assertEqual(
                record["sha256"], hashlib.sha256(data).hexdigest(), record["path"]
            )
        for record in manifest["rendered_system_prompts"]:
            self.assertEqual(
                record["sha256"],
                hashlib.sha256((self.root / record["path"]).read_bytes()).hexdigest(),
                record["path"],
            )
        for role in self.node.config.characters.values():
            self.assertIn("native_", role["prompt"])
        for group_id in self.node.config.groups:
            self.assertEqual(
                "new", self.node.config.resolve(group_id)["session"]["action"]
            )

    async def test_complete_native_research_chain_and_proposal_provenance(self):
        note, proposal, entry = await self.candidate()
        coordinator = await self.begin("coordinator")
        checks, seen = [], ["explorer", "coordinator"]
        for kind in ("source", "correctness", "requirements"):
            task = await self.review_task(coordinator, kind, note, proposal)
            spec = await self.begin(kind, task)
            review_input = (await self.read(spec, "tasks", task["id"]))["domain"]["input"]
            self.assertEqual(proposal, review_input["candidate_ref"])
            self.assertIn(ORIGINAL, review_input["note_text"])
            checks.append(await self.check(spec, task, note, proposal))
            await self.done(spec, task)
            await self.finish(spec)
            seen.append(kind)
        packet = await self.blind_task(coordinator, note, proposal)
        _, ready, _, statement_view = await self.statement_stage(
            packet, note, proposal
        )
        seen.append("statement")
        self.assertEqual("statement", statement_view["domain"]["stage"])
        self.assertEqual(
            proposal, statement_view["domain"]["input"]["candidate_ref"]
        )
        self.assertIn(ORIGINAL, statement_view["domain"]["input"]["note_text"])
        proof, proof_ref, _, proof_task_view, proof_record_view = (
            await self.proof_stage(packet)
        )
        seen.append("proof")
        self.assertEqual(
            {"kind", "stage", "stage_attempt", "input", "stage_results"},
            set(proof_task_view["domain"]),
        )
        self.assertEqual("blind_review", proof_task_view["domain"]["kind"])
        self.assertEqual("proof", proof_task_view["domain"]["stage"])
        self.assertEqual(
            {"problem", "completion_criteria"},
            set(proof_task_view["domain"]["input"]),
        )
        self.assertEqual(
            [
                {
                    "stage": "statement",
                    "attempt": 1,
                    "outcome": "ready",
                    "result": {
                        "targets": [
                            note["id"] + ": " + TARGET + " Declared support: none."
                        ],
                        "premises": [],
                    },
                }
            ],
            [
                {
                    key: entry[key]
                    for key in ("stage", "attempt", "outcome", "result")
                }
                for entry in proof_task_view["domain"]["stage_results"]
            ],
        )
        self.assertEqual({"proof_task_ref": packet}, proof_record_view["domain"])
        self.assertNotIn(ORIGINAL, json.dumps(proof))
        self.assertNotIn(REPORT, json.dumps(proof))
        _, recon_check, _, recon_view, proof_meta = (
            await self.reconstruction_stage(packet, note, proposal)
        )
        seen.append("reconstruction")
        self.assertEqual(
            proposal, recon_view["domain"]["input"]["candidate_ref"]
        )
        self.assertIn(ORIGINAL, recon_view["domain"]["input"]["note_text"])
        self.assertEqual(2, len(recon_view["domain"]["stage_results"]))
        self.assertEqual(
            [note["id"] + ": " + TARGET + " Declared support: none."],
            recon_view["domain"]["stage_results"][0]["result"]["targets"],
        )
        self.assertIn(
            "joint_proof",
            recon_view["domain"]["stage_results"][1]["result"],
        )
        self.assertNotIn("joint_proof", proof_meta["domain"])
        self.assertEqual(packet, proof_meta["domain"]["proof_task_ref"])
        checks.append(recon_check)
        self.assertFalse(
            any(
                isinstance(r["domain"].get("input"), dict)
                and "stage_results"
                in r["domain"]["input"]
                for r in self.node.store.list_records("tasks")
            )
        )
        applied = await self.mutate(
            coordinator,
            "state.append",
            {
                "material": "facts",
                "entry": {
                    **entry,
                    "domain": {**entry["domain"], "proposal_ref": proposal},
                },
            },
        )
        fact = {"material": "facts", "id": applied["result"]["record_ids"][0]}
        await self.mutate(
            coordinator,
            "state.set_status",
            {
                **proposal,
                "status": "accepted",
                "reason": "The bound independent checks support this accepted result",
                "evidence_refs": [fact] + checks,
            },
        )
        await self.mutate(
            coordinator,
            "state.set_status",
            {**note, "status": "verified", "evidence_refs": checks},
        )
        accepted = await self.read(coordinator, "proposals", proposal["id"])
        self.assertEqual("accepted", accepted["status"])
        self.assertEqual(
            proposal,
            (await self.read(coordinator, "facts", fact["id"]))["domain"][
                "proposal_ref"
            ],
        )
        for ref, kind in zip(
            checks, ("source", "correctness", "requirements", "reconstruction")
        ):
            check = await self.read(coordinator, "checks", ref["id"])
            self.assertEqual(kind, check["author"]["role_id"])
            self.assertEqual(proposal, check["domain"]["candidate_ref"])
        completion = await self.append(
            coordinator,
            "campaign",
            {
                "outcome": "accepted",
                "proposal_ref": proposal,
                "fact_ref": fact,
                "check_refs": checks,
                "reason": "Controlled four-review decision for the exact task.",
            },
        )
        await self.mutate(coordinator, "state.set_status", {**self.run_ref, "status": "finished", "reason": "accepted", "evidence_refs": [completion]})
        await self.finish(coordinator)
        await self.node.runtime.reconcile()
        self.assertTrue((await self.node.runtime.status())["project_completed"])
        self.assertEqual(
            [
                "explorer",
                "coordinator",
                "source",
                "correctness",
                "requirements",
                "statement",
                "proof",
                "reconstruction",
            ],
            seen,
        )
        self.assertEqual(1, len(self.node.store.list_records("facts")))
        self.assertEqual(5, len(self.node.store.list_records("checks")))
        ready_row = self.node.store.get_record("checks", ready["id"])
        self.assertEqual("READY", ready_row["domain"]["verdict"])
        self.assertEqual("statement", ready_row["domain"]["kind"])
        self.assertEqual(packet, ready_row["domain"]["task_ref"])
        self.assertEqual(packet, ready_row["domain"]["proof_task_ref"])
        recon_row = self.node.store.get_record("checks", recon_check["id"])
        self.assertEqual(packet, recon_row["domain"]["task_ref"])
        self.assertEqual(packet, recon_row["domain"]["proof_task_ref"])
        task_row = self.node.store.get_record("tasks", packet["id"])
        self.assertEqual("completed", task_row["status"])
        self.assertEqual("done", task_row["domain"]["outcome"])
        self.assertEqual(5, len(self.node.store.list_records("tasks")))

    async def test_turn_limit_completion_uses_completed_exploration_task_not_campaign(
        self,
    ):
        note, proposal, _ = await self.candidate()
        coordinator = await self.begin("coordinator")
        exploration = [
            r
            for r in self.node.store.list_records("tasks")
            if r["domain"].get("kind") == "exploration"
        ]
        self.assertEqual(1, len(exploration))
        completed = exploration[0]
        self.assertEqual("completed", completed["status"])
        self.assertEqual("done", completed["domain"]["outcome"])
        # The last selected check can conclude without accepting a solution.
        review = await self.review_task(coordinator, "source", note, proposal)
        reviewer = await self.begin("source", review)
        inconclusive = await self.check(
            reviewer, review, note, proposal, "INCONCLUSIVE"
        )
        await self.done(reviewer, review)
        await self.finish(reviewer)
        # A non-exploration task cannot stand in for a completed scientific turn.
        self.assert_denied(
            await self.call(
                coordinator,
                "state.set_status",
                {
                    **self.run_ref,
                    "status": "finished",
                    "reason": "turn-limit: exact source applicability remains unresolved",
                    "evidence_refs": [review],
                },
            )
        )
        await self.mutate(
            coordinator,
            "state.set_status",
            {
                **self.run_ref,
                "status": "finished",
                "reason": "turn-limit: exact source applicability remains unresolved",
                "evidence_refs": [
                    inconclusive,
                    {"material": "tasks", "id": completed["id"]},
                ],
            },
        )
        await self.finish(coordinator)
        await self.node.runtime.reconcile()
        self.assertTrue((await self.node.runtime.status())["project_completed"])
        self.assertEqual([], self.node.store.list_records("campaign"))
        self.assertEqual([], self.node.store.list_records("facts"))
        finished = self.node.store.get_record("search_runs", self.run_ref["id"])
        self.assertEqual("finished", finished["status"])
        self.assertIn("turn-limit", finished["status_note"]["reason"])

    async def test_writer_roles_and_status_evidence_restrict_adoption(self):
        note, proposal, entry = await self.candidate()
        explorer = await self.explorer_round()
        for tool, arguments in (
            (
                "state.append",
                {
                    "material": "facts",
                    "entry": {
                        **entry,
                        "domain": {**entry["domain"], "proposal_ref": proposal},
                    },
                },
            ),
            ("state.set_status", {**note, "status": "verified"}),
            (
                "state.set_status",
                {
                    **proposal,
                    "status": "accepted",
                    "reason": "Self acceptance",
                    "evidence_refs": [],
                },
            ),
        ):
            self.assert_denied(await self.call(explorer, tool, arguments))
        # Native reference validation refuses a nonexistent supporting result.
        self.assert_denied(
            await self.call(
                explorer,
                "state.append",
                {
                    "material": "notes",
                    "entry": {
                        "record_type": "node",
                        "domain": {
                            "text": "Unsupported claim",
                            "kind": "claim",
                            "support_refs": [
                                {"material": "notes", "id": "missing-note"}
                            ],
                        },
                    },
                },
            )
        )
        await self.finish(explorer)
        coordinator = await self.begin("coordinator")
        self.assert_denied(
            await self.call(
                coordinator,
                "state.set_status",
                {
                    **proposal,
                    "status": "accepted",
                    "reason": "No real result",
                    "evidence_refs": [],
                },
            ),
            "invalid_status",
        )
        self.assert_denied(
            await self.call(
                coordinator,
                "state.set_status",
                {
                    **proposal,
                    "status": "rejected",
                    "reason": "No actual report",
                    "evidence_refs": [],
                },
            )
        )
        feedback = await self.append(
            coordinator,
            "review_feedback",
            {
                "proposal_ref": proposal,
                "outcome": "needs_revision",
                "reason": "Unresolved proof gap; uncertainty is not a disproof.",
                "check_refs": [],
            },
            record_type="message",
            thread_ref=proposal,
        )
        followup = await self.append(coordinator, "review_feedback", {
            "proposal_ref": proposal, "outcome": "needs_revision",
            "reason": "Clarification for this attempt", "check_refs": [],
        }, record_type="message", thread_ref=proposal, reply_to=feedback)
        page = await self.call(coordinator, "state.query", {"material":"review_feedback","thread_ref":proposal})
        self.assertEqual({feedback["id"], followup["id"]}, {r["id"] for r in page["result"]["items"]})
        wrong = await self.call(coordinator, "state.append", {"material":"review_feedback","entry":{
            "thread_ref":proposal, "domain":{"proposal_ref":note, "outcome":"rejected","reason":"wrong object"}}})
        self.assert_denied(wrong, "invalid_reference")
        await self.mutate(
            coordinator,
            "state.set_status",
            {
                **proposal,
                "status": "needs_revision",
                "reason": "Unresolved proof gap",
                "evidence_refs": [feedback],
            },
        )
        await self.finish(coordinator)
        explorer = await self.explorer_round()
        self.assertEqual(
            "needs_revision",
            (await self.read(explorer, "proposals", proposal["id"]))["status"],
        )
        self.assertIn(
            "Unresolved",
            (await self.read(explorer, "review_feedback", feedback["id"]))["domain"][
                "reason"
            ],
        )
        self.assertEqual(
            "unreviewed", (await self.read(explorer, "notes", note["id"]))["status"]
        )
        self.assertFalse((await self.node.runtime.status())["project_completed"])

    async def test_blind_proof_has_only_its_bound_packet_and_no_proof_history(self):
        note, proposal, _ = await self.candidate()
        coordinator = await self.begin("coordinator")
        first = await self.blind_task(coordinator, note, proposal)
        other = await self.blind_task(coordinator, note, proposal)
        await self.finish(coordinator)
        _, ready, _, _ = await self.statement_stage(first, note, proposal)
        proof = await self.begin("proof", first)
        self.assertNotIn(ORIGINAL, json.dumps(proof))
        self.assertNotIn(REPORT, json.dumps(proof))
        row = await self.read(proof, "tasks", first["id"])
        fixed = self.node.store.list_records("search_runs")[0]["domain"]
        self.assertEqual(
            {"kind", "stage", "stage_attempt", "input", "stage_results"},
            set(row["domain"]),
        )
        self.assertEqual("blind_review", row["domain"]["kind"])
        self.assertEqual("proof", row["domain"]["stage"])
        self.assertEqual(
            {
                "problem": fixed["problem"],
                "completion_criteria": fixed["completion_criteria"],
            },
            row["domain"]["input"],
        )
        self.assertEqual(1, len(row["domain"]["stage_results"]))
        self.assertEqual(
            {
                "targets": [
                    note["id"] + ": " + TARGET + " Declared support: none."
                ],
                "premises": [],
            },
            row["domain"]["stage_results"][0]["result"],
        )
        self.assertNotIn("candidate_ref", json.dumps(row))
        self.assertNotIn("note_text", json.dumps(row))
        self.assertNotIn(ORIGINAL, json.dumps(row))
        self.assertNotIn(REPORT, json.dumps(row))
        self.assertNotIn(other["id"], json.dumps(proof))
        queried = await self.call(proof, "state.query", {"material": "tasks"})
        self.assertEqual("completed", queried["status"], queried)
        self.assertEqual([first["id"]], [r["id"] for r in queried["result"]["items"]])
        for material, rid in (
            ("notes", note["id"]),
            ("proposals", proposal["id"]),
            ("tasks", other["id"]),
            ("checks", ready["id"]),
        ):
            self.assert_denied(
                await self.call(proof, "state.get", {"material": material, "id": rid})
            )
        for material in (
            "notes",
            "facts",
            "proposals",
            "checks",
            "filings",
            "user_messages",
        ):
            self.assert_denied(
                await self.call(proof, "state.query", {"material": material})
            )
        self.assert_denied(
            await self.call(proof, "state.set_status", {**other, "status": "done"})
        )
        self.assert_denied(
            await self.call(proof, "state.set_status", {**first, "status": "done"}),
            "invalid_arguments",
        )
        self.assert_denied(
            await self.call(
                proof,
                "state.query",
                {
                    "material": "tasks",
                    "where": {"domain.input.note_text": {"eq": ORIGINAL}},
                },
            )
        )
        ref = await self.append(
            proof,
            "proofs",
            {"proof_task_ref": first, "joint_proof": "UNIQUE_PRIOR_PROOF"},
        )
        # The proof buffer cannot be used as proof history: reads are
        # field-projected to metadata and queries return only own records.
        reread = await self.read(proof, "proofs", ref["id"])
        self.assertEqual({"proof_task_ref": first}, reread["domain"])
        self.assertNotIn("UNIQUE_PRIOR_PROOF", json.dumps(reread))
        proof_query = await self.call(proof, "state.query", {"material": "proofs"})
        self.assertEqual("completed", proof_query["status"], proof_query)
        self.assertEqual(
            [ref["id"]], [r["id"] for r in proof_query["result"]["items"]]
        )
        self.assertNotIn("UNIQUE_PRIOR_PROOF", json.dumps(proof_query))
        receipt = await self.mutate(
            proof,
            "task.reply",
            {
                "result": "proved",
                "reason": "Independent proof committed for this blind packet.",
                "output": {"joint_proof": "UNIQUE_PRIOR_PROOF", "proof_ref": ref},
                "evidence_refs": [ref],
            },
        )
        self.assertEqual("reconstruction", receipt["result"]["stage"], receipt)
        await self.finish(proof)
        first_row = self.node.store.get_record("tasks", first["id"])
        other_row = self.node.store.get_record("tasks", other["id"])
        self.assertEqual("pending", first_row["status"])
        self.assertEqual("reconstruction", first_row["domain"]["stage"])
        self.assertEqual(
            "pending", other_row["status"]
        )
        self.assertEqual(
            "statement", other_row["domain"]["stage"]
        )

    async def test_independent_failure_candidate_and_ordinary_invalidation_workflow(
        self,
    ):
        note, proposal, entry = await self.candidate(completion_candidate=False)
        coordinator = await self.begin("coordinator")
        admitted_checks = []
        for role in ("source", "correctness"):
            task = await self.review_task(coordinator, role, note, proposal)
            reviewer = await self.begin(role, task)
            admitted_checks.append(await self.check(reviewer, task, note, proposal))
            await self.done(reviewer, task)
            await self.finish(reviewer)
        applied = await self.mutate(
            coordinator,
            "state.append",
            {
                "material": "facts",
                "entry": {
                    **entry,
                    "domain": {**entry["domain"], "proposal_ref": proposal},
                },
            },
        )
        fact = {"material": "facts", "id": applied["result"]["record_ids"][0]}
        await self.mutate(
            coordinator,
            "state.set_status",
            {
                **proposal,
                "status": "accepted",
                "reason": "Source and correctness checks support this lemma",
                "evidence_refs": [fact] + admitted_checks,
            },
        )
        await self.mutate(
            coordinator, "state.set_status", {**note, "status": "verified"}
        )
        # A later independently authored failure is new scientific evidence.
        task = await self.review_task(
            coordinator,
            "correctness",
            note,
            proposal,
            instruction="Inspect newly discovered contrary evidence.",
        )
        reviewer = await self.begin("correctness", task)
        failure = await self.check(reviewer, task, note, proposal, "FAIL")
        await self.done(reviewer, task)
        await self.finish(reviewer)
        await self.mutate(
            coordinator,
            "state.set_status",
            {
                **note,
                "status": "dead",
                "reason": "Independent correctness failure",
                "evidence_refs": [failure],
            },
        )
        # The coordinator follows the configured independent review workflow;
        # generic write permissions do not implement an extra proposal gate.
        await self.finish(coordinator)
        explorer = await self.explorer_round()
        self.assertEqual(
            "dead", (await self.read(explorer, "notes", note["id"]))["status"]
        )
        self.assertEqual(
            "correctness",
            (await self.read(explorer, "checks", failure["id"]))["author"]["role_id"],
        )
        revocation = await self.mutate(
            explorer,
            "state.append",
            {
                "material": "proposals",
                "entry": {
                    "domain": {
                        "target_material": "facts",
                        "action": "invalidate",
                        "target_ref": fact,
                        "reason": "Independent correctness failure invalidates this result.",
                        "summary": "Withdraw invalid result",
                        "evidence_refs": [failure, note],
                    }
                },
            },
        )
        withdrawal = {
            "material": "proposals",
            "id": revocation["result"]["record_ids"][0],
        }
        self.assert_denied(
            await self.call(
                explorer,
                "state.invalidate",
                {
                    **fact,
                },
            )
        )
        await self.finish(explorer)
        coordinator = await self.begin("coordinator")
        proposed = await self.read(coordinator, "proposals", withdrawal["id"])
        self.assertEqual("invalidate", proposed["domain"]["action"])
        await self.mutate(
            coordinator,
            "state.invalidate",
            {
                **fact,
                "reason": proposed["domain"]["reason"],
                "evidence_refs": [withdrawal, failure, note],
            },
        )
        await self.mutate(
            coordinator,
            "state.set_status",
            {
                **withdrawal,
                "status": "accepted",
                "reason": "Independent review confirms the fact is invalid",
                "evidence_refs": [fact, failure],
            },
        )
        invalid = await self.read(coordinator, "facts", fact["id"])
        self.assertEqual("void", invalid["record_state"])
        self.assertEqual(
            [withdrawal, failure, note], invalid["invalidation_evidence_refs"]
        )
        finalized = await self.read(coordinator, "proposals", withdrawal["id"])
        self.assertEqual("accepted", finalized["status"])
        self.assertEqual([fact, failure], finalized["status_note"]["evidence_refs"])
        self.assertEqual("explorer", finalized["author"]["role_id"])
        self.assertEqual("coordinator", finalized["status_note"]["author"]["role_id"])
        self.assertFalse((await self.node.runtime.status())["project_completed"])

    async def test_statement_correction_creates_new_native_tasks_and_fresh_blind_proof(
        self,
    ):
        note, proposal, _ = await self.candidate()
        coordinator = await self.begin("coordinator")
        old_packet = await self.blind_task(coordinator, note, proposal)
        wrong = [note["id"] + ": For every real x, x*x>=x."]
        _, old_ready, _, _ = await self.statement_stage(
            old_packet, note, proposal, targets=wrong
        )
        old_prover, old_proof, _, old_proof_view, _ = await self.proof_stage(
            old_packet,
            joint_proof="OLD_PROOF_SENTINEL: x=1/2 is a counterexample.",
        )
        self.assertEqual(
            wrong,
            old_proof_view["domain"]["stage_results"][0]["result"]["targets"],
        )
        corrected = [note["id"] + ": " + TARGET + " Declared support: none."]
        _, correction, old_receipt, old_compare_view, old_proof_meta = (
            await self.reconstruction_stage(
                old_packet,
                note,
                proposal,
                verdict="CORRECT_STATEMENT",
                extra={"corrected_targets": corrected},
            )
        )
        self.assertEqual("completed", old_receipt["result"]["status"])
        self.assertEqual(
            wrong,
            old_compare_view["domain"]["stage_results"][0]["result"]["targets"],
        )
        self.assertIn(
            "OLD_PROOF_SENTINEL",
            old_compare_view["domain"]["stage_results"][1]["result"]["joint_proof"],
        )
        self.assertNotIn("joint_proof", old_proof_meta["domain"])
        # An ended blind_review task does not block another blind_review task.
        instruction = "Read the exact correction: " + json.dumps(
            self.node.store.get_record("checks", correction["id"]),
            ensure_ascii=False,
        )
        new_packet = await self.blind_task(
            coordinator, note, proposal, instruction=instruction
        )
        self.assertNotEqual(old_packet, new_packet)
        _, new_ready, _, new_statement_view = await self.statement_stage(
            new_packet, note, proposal, targets=corrected
        )
        self.assertNotEqual(old_ready["id"], new_ready["id"])
        self.assertIn(
            correction["id"], new_statement_view["domain"]["input"]["instruction"]
        )
        self.assertIn(
            corrected[0], new_statement_view["domain"]["input"]["instruction"]
        )

        async def isolate(spec, visible, proof_ref):
            self.assertNotEqual(old_prover["instance_id"], spec["instance_id"])
            self.assertNotIn("OLD_PROOF_SENTINEL", json.dumps(spec))
            self.assertEqual(corrected, visible["domain"]["stage_results"][0]["result"]["targets"])
            self.assertEqual(
                {"problem", "completion_criteria"},
                set(visible["domain"]["input"]),
            )
            self.assert_denied(await self.call(spec, "state.get", old_packet))
            self.assert_denied(await self.call(spec, "state.get", old_proof))
            self.assert_denied(await self.call(spec, "state.get", old_ready))

        _, new_proof, _, new_proof_view, _ = await self.proof_stage(
            new_packet,
            joint_proof="Both factors in x(x-1) are nonnegative for x>=1.",
            during=isolate,
        )
        self.assertEqual(
            corrected,
            new_proof_view["domain"]["stage_results"][0]["result"]["targets"],
        )
        _, passed, new_receipt, assigned, new_proof_meta = (
            await self.reconstruction_stage(new_packet, note, proposal)
        )
        self.assertEqual("completed", new_receipt["result"]["status"])
        self.assertEqual(
            corrected,
            assigned["domain"]["stage_results"][0]["result"]["targets"],
        )
        self.assertEqual(
            new_proof,
            assigned["domain"]["stage_results"][1]["result"]["proof_ref"],
        )
        self.assertEqual(
            "Both factors in x(x-1) are nonnegative for x>=1.",
            assigned["domain"]["stage_results"][1]["result"]["joint_proof"],
        )
        self.assertIn(
            correction["id"], assigned["domain"]["input"]["instruction"]
        )
        self.assertIn(corrected[0], assigned["domain"]["input"]["instruction"])
        self.assertNotIn("joint_proof", new_proof_meta["domain"])
        self.assertEqual(
            new_packet, new_proof_meta["domain"]["proof_task_ref"]
        )
        latest = await self.read(coordinator, "checks", passed["id"])
        self.assertEqual(new_packet, latest["domain"]["task_ref"])
        self.assertEqual(new_packet, latest["domain"]["proof_task_ref"])
        self.assertEqual("PASS", latest["domain"]["verdict"])
        correction_row = await self.read(coordinator, "checks", correction["id"])
        self.assertEqual("CORRECT_STATEMENT", correction_row["domain"]["verdict"])
        self.assertEqual(old_packet, correction_row["domain"]["task_ref"])
        self.assertEqual(old_packet, correction_row["domain"]["proof_task_ref"])
        self.assertEqual(corrected, correction_row["domain"]["corrected_targets"])
        tasks = self.node.store.list_records("tasks")
        self.assertEqual(
            2,
            len([r for r in tasks if r["domain"].get("kind") == "blind_review"]),
        )
        self.assertEqual(
            0,
            len(
                [
                    r
                    for r in tasks
                    if str(r["domain"].get("kind", "")).startswith("review_")
                ]
            ),
        )
        self.assertEqual(
            1,
            len([r for r in tasks if r["domain"].get("kind") == "exploration"]),
        )
        self.assertEqual(3, len(tasks))
        self.assertEqual(
            "completed", self.node.store.get_record("tasks", old_packet["id"])["status"]
        )
        self.assertEqual(
            "completed", self.node.store.get_record("tasks", new_packet["id"])["status"]
        )
        self.assertEqual(
            "pending",
            (await self.read(coordinator, "proposals", proposal["id"]))["status"],
        )
        self.assertFalse((await self.node.runtime.status())["project_completed"])

    async def test_failed_checker_retries_pending_task_only_after_confirmed_exit(self):
        note, proposal, _ = await self.candidate()
        coordinator = await self.begin("coordinator")
        task = await self.review_task(coordinator, "source", note, proposal)
        await self.finish(coordinator)
        first = await self.begin("source", task)
        await self.finish(first, reason="failed", confirmed=False)
        await self.node.runtime.reconcile()
        with self.assertRaises(ResearchError):
            await self.node.runtime.prepare_execution(
                first["instance_id"], capabilities=CAPS
            )
        self.assertEqual([], self.node.store.list_records("checks"))
        self.assertEqual(
            "pending", self.node.store.get_record("tasks", task["id"])["status"]
        )
        await self.finish(first, reason="failed", confirmed=True, seq=3)
        second = await self.begin("source", task)
        self.assertNotEqual(first["execution_id"], second["execution_id"])
        self.assertEqual(first["instance_id"], second["instance_id"])
        self.assertEqual(first["task_ref"], second["task_ref"])
        self.assertEqual(
            1,
            len(
                [
                    r
                    for r in self.node.store.list_records("tasks")
                    if r["domain"].get("kind") == "review_source"
                ]
            ),
        )
        self.assertEqual([], self.node.store.list_records("checks"))
        await self.check(second, task, note, proposal, "INCONCLUSIVE")
        await self.done(second, task)
        await self.finish(second)
        await self.node.runtime.reconcile()
        self.assertEqual(
            "completed", self.node.store.get_record("tasks", task["id"])["status"]
        )
        self.assertFalse(
            any(
                i["role_id"] == "correctness"
                for i in self.node.runtime.list_instances()
            )
        )
        self.assertEqual(
            "pending", self.node.store.get_record("proposals", proposal["id"])["status"]
        )

    async def test_dependency_graph_uses_native_edges_and_immutable_bodies(self):
        explorer = await self.explorer_round()
        base = await self.append(
            explorer,
            "notes",
            {
                "text": "An admitted premise candidate.",
                "summary": "A premise",
                "kind": "source",
                "support_refs": [],
            },
            record_type="node",
        )
        child = await self.append(
            explorer,
            "notes",
            {
                "text": "A result using the premise.",
                "kind": "claim",
                "support_refs": [base],
            },
            record_type="node",
        )
        # The explicit support array remains authoritative when no edge exists.
        incoming = await self.call(
            explorer,
            "state.query",
            {"material": "notes", "where": {"domain.support_refs": {"contains": base}}},
        )
        self.assertEqual("completed", incoming["status"], incoming)
        self.assertEqual([child["id"]], [r["id"] for r in incoming["result"]["items"]])
        edge = await self.mutate(
            explorer,
            "state.append",
            {
                "material": "notes",
                "entry": {
                    "record_type": "edge",
                    "relation": {"from": child, "to": base, "type": "depends_on"},
                    "domain": {
                        "text": "Explicit mathematical dependence.",
                        "kind": "dependency",
                        "support_refs": [base],
                    },
                },
            },
        )
        query = await self.call(
            explorer,
            "state.query",
            {
                "material": "notes",
                "relation": {
                    "anchor": child,
                    "direction": "out",
                    "types": ["depends_on"],
                    "depth": 1,
                },
            },
        )
        self.assertEqual("completed", query["status"], query)
        self.assertIn(base["id"], json.dumps(query["result"]))
        self.assertEqual("committed", edge["status"])
        self.assertEqual(
            [base],
            (await self.read(explorer, "notes", child["id"]))["domain"]["support_refs"],
        )
        # There is no editable notebook or custom apply tool in the running spec.
        tool_ids = {t["id"] for t in explorer["tools"]}
        self.assertIn("task.reply", tool_ids)
        self.assertTrue(all(tid.startswith(("state.", "task.")) for tid in tool_ids))
        original = await self.read(explorer, "notes", child["id"])
        replacement = await self.call(
            explorer,
            "state.replace",
            {
                **child,
                "replacement": {
                    "record_type": "node",
                    "domain": {**original["domain"], "text": "A rewritten result."},
                },
            },
        )
        self.assertEqual("rejected", replacement["result"]["status"], replacement)
        self.assertEqual("permission_denied", replacement["result"]["error"]["code"])
        self.assertEqual(original, await self.read(explorer, "notes", child["id"]))


if __name__ == "__main__":
    unittest.main()
