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

import phase_driver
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
        await phase_driver.enter(self.node, role=role)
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

    async def explorer_round(self):
        """Publish a controlled coordinator assignment through the real API."""
        active = [i for i in self.node.runtime.list_instances() if i["role_id"] == "coordinator" and i.get("current_execution")]
        coordinator = self.node.runtime.get_execution(active[0]["current_execution"])["spec"] if active else await self.begin("coordinator")
        runs = self.node.store.list_records("search_runs")
        if runs:
            self.run_ref = {"material": "search_runs", "id": runs[0]["id"]}
        else:
            self.run_ref = await self.append(coordinator, "search_runs", {
                "problem": self.node.config.problem,
                "completion_criteria": "Meet the exact original mathematical task.",
                "max_explorer_turns": json.loads((self.root / "assets/research.json").read_text())["max_explorer_turns"], "verify_on_solution": json.loads((self.root / "assets/research.json").read_text())["verify_on_solution"],
            })
        tasks = self.node.store.list_records("exploration_tasks")
        pending = next((r for r in tasks if r["status"] == "pending"), None)
        if pending:
            task = {"material": "exploration_tasks", "id": pending["id"]}
        else:
            task = await self.append(coordinator, "exploration_tasks", {
                "run_ref": self.run_ref, "turn": len(tasks) + 1,
                "guidance": "Controlled fixture; independent mathematical direction is yours.",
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
        if material in {"exploration_tasks", "review_tasks", "proof_tasks"}:
            runs = self.node.store.list_records("search_runs")
            fixed = runs[0]["domain"] if runs else {"problem": self.node.config.problem, "completion_criteria": "Meet the exact original mathematical task."}
            domain = {"problem": fixed["problem"], "completion_criteria": fixed["completion_criteria"], **domain}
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

    async def done(self, spec, ref):
        material, relation = (("proofs", "proof_task_ref") if ref["material"] == "proof_tasks" else ("notes", "task_ref") if ref["material"] == "exploration_tasks" else ("checks", "task_ref"))
        outputs = [r for r in self.node.store.list_records(material)
                   if r["domain"].get(relation) == ref and r["record_state"] == "active"]
        self.assertTrue(outputs, "A controlled scientific task must have an actual output")
        refs = [{"material": material, "id": r["id"]} for r in outputs]
        return await self.mutate(spec, "state.set_status", {**ref, "status": "done", "evidence_refs": refs})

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

    async def review_task(self, coordinator, kind, note, proposal, **extra):
        original = self.node.store.get_record("notes", note["id"])
        support_refs = extra.get("support_refs", [])
        support_text = "\n".join(json.dumps(self.node.store.get_record(r["material"], r["id"]), ensure_ascii=False) for r in support_refs)
        if kind == "reconstruction":
            extra = {**extra, "proof_text": "\n".join(json.dumps(self.node.store.get_record(r["material"], r["id"])) for r in extra.get("proof_refs", [])),
                     "statement_text": json.dumps(self.node.store.get_record("proof_tasks", extra["proof_task_ref"]["id"]))}
        return await self.append(
            coordinator,
            "review_tasks",
            {
                "note_text": original["domain"]["text"],
                "note_summary": original["domain"].get("summary", ""),
                "support_text": support_text,
                "kind": kind,
                "candidate_ref": proposal,
                "note_ref": note,
                "support_refs": [],
                **extra,
            },
        )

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

    async def statement_packet(
        self, coordinator, note, proposal, *, targets=None, correction=None
    ):
        extra = (
            {"instruction": "Read the exact correction: " + json.dumps(self.node.store.get_record("checks", correction["id"]))}
            if correction
            else {}
        )
        task = await self.review_task(coordinator, "statement", note, proposal, **extra)
        spec = await self.begin("statement", task)
        if correction:
            packet_input = await self.read(spec, "review_tasks", task["id"])
            self.assertIn(correction["id"], packet_input["domain"]["instruction"])
            self.assertIn(targets[0], packet_input["domain"]["instruction"])
        packet = await self.append(
            spec,
            "proof_tasks",
            {
                "candidate_ref": proposal,
                "review_task_ref": task,
                "targets": targets
                or [note["id"] + ": " + TARGET + " Declared support: none."],
                "premises": [],
            },
        )
        ready = await self.check(
            spec, task, note, proposal, "READY", proof_task_ref=packet
        )
        await self.done(spec, task)
        await self.finish(spec)
        return packet, ready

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
            self.assertEqual(
                proposal,
                (await self.read(spec, "review_tasks", task["id"]))["domain"][
                    "candidate_ref"
                ],
            )
            self.assertIn(
                ORIGINAL, (await self.read(spec, "review_tasks", task["id"]))["domain"]["note_text"]
            )
            checks.append(await self.check(spec, task, note, proposal))
            await self.done(spec, task)
            await self.finish(spec)
            seen.append(kind)
        packet, ready = await self.statement_packet(coordinator, note, proposal)
        seen.append("statement")
        proof = await self.begin("proof", packet)
        visible = await self.read(proof, "proof_tasks", packet["id"])
        self.assertEqual({"targets", "premises", "problem", "completion_criteria"}, set(visible["domain"]))
        self.assertNotIn(ORIGINAL, json.dumps(proof))
        self.assertNotIn(REPORT, json.dumps(proof))
        proof_ref = await self.append(
            proof,
            "proofs",
            {
                "proof_task_ref": packet,
                "joint_proof": "For x>=1 both x and x-1 are nonnegative; x*(x-1)>=0 gives x*x>=x.",
            },
        )
        await self.done(proof, packet)
        await self.finish(proof)
        seen.append("proof")
        task = await self.review_task(
            coordinator,
            "reconstruction",
            note,
            proposal,
            proof_task_ref=packet,
            proof_refs=[proof_ref],
        )
        reconstruction = await self.begin("reconstruction", task)
        self.assertIn("joint_proof", (await self.read(reconstruction, "review_tasks", task["id"]))["domain"]["proof_text"])
        self.assertNotIn("joint_proof", (await self.read(reconstruction, "proofs", proof_ref["id"]))["domain"])
        checks.append(
            await self.check(
                reconstruction, task, note, proposal, proof_task_ref=packet
            )
        )
        await self.done(reconstruction, task)
        await self.finish(reconstruction)
        seen.append("reconstruction")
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
        await phase_driver.final_review(self.node)
        await self.mutate(coordinator, "state.set_status", {**self.run_ref, "status": "finished", "reason": "accepted", "evidence_refs": [completion]})
        await self.finish(coordinator)
        await self.node.runtime.reconcile()
        self.assertTrue((await self.node.runtime.status())["project_completed"])
        phase_driver.verify_archived_goal(self.node)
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
        self.assertEqual(
            "READY",
            self.node.store.get_record("checks", ready["id"])["domain"]["verdict"],
        )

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
        first, _ = await self.statement_packet(coordinator, note, proposal)
        other, _ = await self.statement_packet(coordinator, note, proposal)
        proof = await self.begin("proof", first)
        self.assertNotIn(ORIGINAL, json.dumps(proof))
        self.assertNotIn(REPORT, json.dumps(proof))
        row = await self.read(proof, "proof_tasks", first["id"])
        self.assertEqual({"targets", "premises", "problem", "completion_criteria"}, set(row["domain"]))
        for target in row["domain"]["targets"]:
            self.assertIn(target, proof["prompt"])
        self.assertNotIn(other["id"], json.dumps(proof))
        queried = await self.call(proof, "state.query", {"material": "proof_tasks"})
        self.assertEqual("completed", queried["status"], queried)
        self.assertEqual([first["id"]], [r["id"] for r in queried["result"]["items"]])
        for material, rid in (
            ("notes", note["id"]),
            ("proposals", proposal["id"]),
            ("proof_tasks", other["id"]),
        ):
            self.assert_denied(
                await self.call(proof, "state.get", {"material": material, "id": rid})
            )
        for material in (
            "notes",
            "facts",
            "proposals",
            "review_tasks",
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
        ref = await self.append(
            proof,
            "proofs",
            {"proof_task_ref": first, "joint_proof": "UNIQUE_PRIOR_PROOF"},
        )
        reread = await self.read(proof, "proofs", ref["id"])
        self.assertEqual({"proof_task_ref": first}, reread["domain"])
        self.assertNotIn("UNIQUE_PRIOR_PROOF", json.dumps(reread))
        await self.done(proof, first)
        await self.finish(proof)
        self.assertEqual(
            "pending", self.node.store.get_record("proof_tasks", other["id"])["status"]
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
        old_packet, old_ready = await self.statement_packet(
            coordinator,
            note,
            proposal,
            targets=[note["id"] + ": For every real x, x*x>=x."],
        )
        old_prover = await self.begin("proof", old_packet)
        old_proof = await self.append(
            old_prover,
            "proofs",
            {
                "proof_task_ref": old_packet,
                "joint_proof": "OLD_PROOF_SENTINEL: x=1/2 is a counterexample.",
            },
        )
        await self.done(old_prover, old_packet)
        await self.finish(old_prover)
        old_task = await self.review_task(
            coordinator,
            "reconstruction",
            note,
            proposal,
            proof_task_ref=old_packet,
            proof_refs=[old_proof],
        )
        old_compare = await self.begin("reconstruction", old_task)
        corrected = [note["id"] + ": " + TARGET + " Declared support: none."]
        correction = await self.check(
            old_compare,
            old_task,
            note,
            proposal,
            "CORRECT_STATEMENT",
            proof_task_ref=old_packet,
            corrected_targets=corrected,
        )
        await self.done(old_compare, old_task)
        await self.finish(old_compare)
        # An ended statement task does not block another task of the same kind.
        new_packet, new_ready = await self.statement_packet(
            coordinator, note, proposal, targets=corrected, correction=correction
        )
        self.assertNotEqual(old_packet, new_packet)
        new_prover = await self.begin("proof", new_packet)
        self.assertNotEqual(old_prover["instance_id"], new_prover["instance_id"])
        self.assertNotIn("OLD_PROOF_SENTINEL", json.dumps(new_prover))
        self.assert_denied(await self.call(new_prover, "state.get", old_packet))
        self.assert_denied(await self.call(new_prover, "state.get", old_proof))
        visible = await self.read(new_prover, "proof_tasks", new_packet["id"])
        self.assertEqual(corrected, visible["domain"]["targets"])
        new_proof = await self.append(
            new_prover,
            "proofs",
            {
                "proof_task_ref": new_packet,
                "joint_proof": "Both factors in x(x-1) are nonnegative for x>=1.",
            },
        )
        await self.done(new_prover, new_packet)
        await self.finish(new_prover)
        new_task = await self.review_task(
            coordinator,
            "reconstruction",
            note,
            proposal,
            proof_task_ref=new_packet,
            proof_refs=[new_proof],
        )
        compare = await self.begin("reconstruction", new_task)
        assigned = await self.read(compare, "review_tasks", new_task["id"])
        self.assertEqual([new_proof], assigned["domain"]["proof_refs"])
        self.assertEqual(new_packet, assigned["domain"]["proof_task_ref"])
        await self.read(compare, "notes", note["id"])
        await self.read(compare, "proofs", new_proof["id"])
        passed = await self.check(
            compare, new_task, note, proposal, proof_task_ref=new_packet
        )
        await self.done(compare, new_task)
        await self.finish(compare)
        latest = await self.read(coordinator, "checks", passed["id"])
        self.assertEqual(new_task, latest["domain"]["task_ref"])
        self.assertEqual(new_packet, latest["domain"]["proof_task_ref"])
        self.assertEqual("PASS", latest["domain"]["verdict"])
        self.assertEqual(
            "CORRECT_STATEMENT",
            (await self.read(coordinator, "checks", correction["id"]))["domain"][
                "verdict"
            ],
        )
        self.assertEqual(4, len(self.node.store.list_records("review_tasks")))
        self.assertEqual(2, len(self.node.store.list_records("proof_tasks")))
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
            "pending", self.node.store.get_record("review_tasks", task["id"])["status"]
        )
        await self.finish(first, reason="failed", confirmed=True, seq=3)
        second = await self.begin("source", task)
        self.assertNotEqual(first["execution_id"], second["execution_id"])
        self.assertEqual(first["instance_id"], second["instance_id"])
        self.assertEqual(first["task_ref"], second["task_ref"])
        self.assertEqual(1, len(self.node.store.list_records("review_tasks")))
        self.assertEqual([], self.node.store.list_records("checks"))
        await self.check(second, task, note, proposal, "INCONCLUSIVE")
        await self.done(second, task)
        await self.finish(second)
        await self.node.runtime.reconcile()
        self.assertEqual(
            "done", self.node.store.get_record("review_tasks", task["id"])["status"]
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
        self.assertTrue(all(t["id"].startswith("state.") for t in explorer["tools"]))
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
