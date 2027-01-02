"""Exercise the task-based paper-simplification template on a real Node."""

import tempfile
import unittest
from pathlib import Path

from cordate.app import Node
from cordate.scaffold import initialize_project

from test_xean_profile_invariants import CAPS


class PaperSimplificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name) / "paper"
        initialize_project(
            project,
            template="paper-simplification",
            model=CAPS["model"],
            unbounded=True,
        )
        self.node = await Node(project, auto_drive=False).start()
        self.addAsyncCleanup(self.node.close)
        self.runtime = self.node.runtime
        self.call_number = 0

    def active(self, role):
        return [
            item
            for item in self.runtime.list_instances()
            if item["role_id"] == role and item["status"] != "closed"
        ]

    async def raw_tool(self, execution, name, arguments):
        self.call_number += 1
        return await self.runtime.tools.invoke(
            name,
            arguments,
            self.runtime.execution_principal(execution["execution_id"]),
            f"{execution['execution_id']}:{self.call_number}",
            toolset=self.runtime.execution_toolset(execution["execution_id"]),
        )

    async def tool(self, execution, name, arguments):
        receipt = await self.raw_tool(execution, name, arguments)
        self.assertEqual("completed", receipt["status"], receipt)
        return receipt["result"]

    async def action(self, execution, name, arguments):
        result = await self.tool(execution, name, arguments)
        self.assertEqual("committed", result["status"], result)
        return result["result"]

    async def begin(self, role, expected_step=None):
        await self.runtime.reconcile()
        active = self.active(role)
        self.assertEqual(1, len(active), active)
        execution = await self.runtime.prepare_execution(
            active[0]["instance_id"], capabilities=CAPS
        )
        self.assertEqual(expected_step, execution.get("step_id"))
        self.assertTrue(
            (
                await self.runtime.report_execution(
                    execution["execution_id"],
                    {"kind": "starting", "report_seq": 0},
                )
            )["launch_allowed"]
        )
        await self.runtime.report_execution(
            execution["execution_id"],
            {
                "kind": "started",
                "report_seq": 1,
                "handle": "fixture:" + execution["execution_id"],
            },
        )
        return execution

    async def finish(self, execution):
        return await self.runtime.report_execution(
            execution["execution_id"],
            {
                "kind": "finished",
                "report_seq": 2,
                "reason": "completed",
                "ended_confirmed": True,
                "usage": {"tokens": 0, "execution_seconds": 0},
                "session_id": "fixture-session",
            },
        )

    async def manuscript(self, text, brief="Private author note"):
        result = await self.node.state.call(
            "state.append",
            {
                "material": "manuscript",
                "entry": {"domain": {"text": text, "brief": brief}},
            },
            self.node.operator(),
        )
        self.assertEqual("committed", result["status"], result)
        return {"material": "manuscript", "id": result["result"]["record_ids"][0]}

    def ref(self, result):
        return {"material": "manuscript", "id": result["record_ids"][0]}

    async def start_task(self, manuscript_ref):
        coordinator = await self.begin("coordinator")
        result = await self.action(
            coordinator,
            "task.delegate",
            {
                "rule": "paper_simplification",
                "fields": {"input": {"manuscript": manuscript_ref}},
            },
        )
        task_ref = {"material": "tasks", "id": result["record_ids"][0]}
        await self.finish(coordinator)
        await self.runtime.reconcile()
        return task_ref

    async def editor_step(self):
        await self.finish(await self.begin("simplifier", "simplify_proof"))
        await self.finish(await self.begin("simplifier", "check_sources"))
        return await self.begin("simplifier", "rewrite_section")

    async def submit_clean_draft(
        self, task_ref, source_ref, text, *, completion_note="Checked the full draft"
    ):
        editor = await self.editor_step()
        replaced = await self.action(
            editor,
            "state.replace",
            {
                **source_ref,
                "replacement": {
                    "domain": {
                        "text": text,
                        "brief": "Private author note",
                        "notes": "internal rewrite log",
                    }
                },
            },
        )
        clean = self.ref(replaced)
        await self.action(
            editor,
            "task.reply",
            {
                "result": "submitted",
                "reason": "All sections simplified and cross-checked",
                "output": {
                    "manuscript": clean,
                    "completion_note": completion_note,
                },
                "evidence_refs": [clean],
            },
        )
        await self.finish(editor)
        await self.runtime.reconcile()
        return clean

    async def test_working_sections_stay_in_simplify_stage_and_reviewer_reads_only_text(
        self,
    ):
        draft = await self.manuscript("Original manuscript")
        task_ref = await self.start_task(draft)

        record = self.node.store.get_record("tasks", task_ref["id"])
        self.assertEqual("simplify", record["domain"]["stage"])
        self.assertEqual(
            {"manuscript": draft},
            record["domain"]["input"],
        )
        self.assertNotIn("goal", self.node.config.states)
        self.assertEqual({}, self.node.config.triggers)
        self.assertFalse(self.node.config.raw.get("workflow"))

        # Coordinator sees only manuscript metadata, not the scientific content.
        coordinator = await self.begin("coordinator")
        projected = await self.tool(
            coordinator, "state.get", {"material": "manuscript", "id": draft["id"]}
        )
        visible_domain = projected["record"].get("domain", {})
        self.assertNotIn("text", visible_domain)
        self.assertNotIn("brief", visible_domain)
        await self.finish(coordinator)

        # One Flow cycle edits a working section in place but does not submit.
        editor = await self.editor_step()
        await self.action(
            editor,
            "state.update",
            {
                **draft,
                "fields": {
                    "text": "Section 1 rewritten",
                    "remaining": ["Section 2"],
                    "notes": "working notes",
                },
            },
        )
        await self.finish(editor)
        await self.runtime.reconcile()
        self.assertEqual([], self.active("reviewer"))
        task = self.node.store.get_record("tasks", task_ref["id"])
        self.assertEqual("pending", task["status"])
        self.assertEqual("simplify", task["domain"]["stage"])
        self.assertEqual("Section 1 rewritten", self.node.store.get_record("manuscript", draft["id"])["domain"]["text"])

        # The full clean draft is submitted with an explicit result contract.
        clean = await self.submit_clean_draft(
            task_ref, draft, "Full clean draft", completion_note="Both sections checked"
        )
        task = self.node.store.get_record("tasks", task_ref["id"])
        self.assertEqual("pending", task["status"])
        self.assertEqual("review", task["domain"]["stage"])
        self.assertEqual("submitted", task["domain"]["stage_results"][0]["outcome"])
        self.assertEqual("void", self.node.store.get_record("manuscript", draft["id"])["record_state"])
        self.assertEqual("active", self.node.store.get_record("manuscript", clean["id"])["record_state"])
        self.assertFalse(self.node.state.project_complete())

        # The reviewer gets the bound task, the clean draft text, and no private fields.
        reviewer = await self.begin("reviewer")
        task_view = await self.tool(
            reviewer, "state.get", {"material": "tasks", "id": task_ref["id"]}
        )
        result = task_view["record"]["domain"]["stage_results"][-1]["result"]
        self.assertEqual(clean, result["manuscript"])
        self.assertEqual("Both sections checked", result["completion_note"])
        visible = await self.tool(reviewer, "state.get", clean)
        self.assertEqual({"text": "Full clean draft"}, visible["record"]["domain"])
        forbidden = await self.raw_tool(
            reviewer,
            "state.update",
            {**clean, "fields": {"text": "reviewer rewrite"}},
        )
        self.assertIn(forbidden["status"], {"failed", "rejected"})
        self.assertIn(
            forbidden["error"]["code"] if forbidden["status"] == "failed" else forbidden["result"]["error"]["code"],
            {"tool_forbidden", "permission_denied"},
        )

        # Accepted requires a reason, evidence, the clean manuscript and a finding.
        for args in (
            {
                "result": "accepted",
                "output": {"manuscript": clean, "finding": "No blocking issues"},
                "reason": "Missing evidence",
            },
            {
                "result": "accepted",
                "output": {"manuscript": clean},
                "reason": "Missing finding",
                "evidence_refs": [clean],
            },
            {
                "result": "accepted",
                "output": {"finding": "Missing manuscript"},
                "reason": "Missing manuscript",
                "evidence_refs": [clean],
            },
        ):
            denied = await self.tool(reviewer, "task.reply", args)
            self.assertEqual("rejected", denied["status"], denied)
        self.assertFalse(self.node.state.project_complete())

        await self.action(
            reviewer,
            "task.reply",
            {
                "result": "accepted",
                "reason": "Every lemma and citation checked; no blocking gaps",
                "output": {"manuscript": clean, "finding": "No blocking issues"},
                "evidence_refs": [clean],
            },
        )
        await self.finish(reviewer)
        await self.runtime.reconcile()
        self.assertTrue(self.node.state.project_complete())
        completed = self.node.store.get_record("tasks", task_ref["id"])
        self.assertEqual(("completed", "accepted"), (completed["status"], completed["domain"]["outcome"]))
        self.assertEqual("reviewer", completed["_status_writer"]["role_id"])
        self.assertEqual(
            {
                "material": "tasks",
                "where": {
                    "domain.kind": "paper_simplification",
                    "domain.outcome": "accepted",
                    "status": "completed",
                    "record_state": "active",
                },
                "writer_roles": ["reviewer"],
            },
            self.node.config.project["completion"],
        )

    async def test_revise_loops_within_same_task_and_preserves_history(self):
        draft = await self.manuscript("Original manuscript")
        task_ref = await self.start_task(draft)
        first_clean = await self.submit_clean_draft(task_ref, draft, "First clean draft")

        reviewer = await self.begin("reviewer")
        denied = await self.tool(
            reviewer,
            "task.reply",
            {
                "result": "revise",
                "output": {"manuscript": draft, "finding": "Use the stale void draft"},
                "reason": "Stale reference",
            },
        )
        self.assertEqual("rejected", denied["status"], denied)
        await self.action(
            reviewer,
            "task.reply",
            {
                "result": "revise",
                "reason": "Endpoint lemma: missing hypothesis and limiting case",
                "output": {
                    "manuscript": first_clean,
                    "finding": "Endpoint lemma: add the missing hypothesis and state the limiting case.",
                },
            },
        )
        await self.finish(reviewer)
        await self.runtime.reconcile()
        self.assertFalse(self.node.state.project_complete())
        task = self.node.store.get_record("tasks", task_ref["id"])
        self.assertEqual(("pending", "simplify"), (task["status"], task["domain"]["stage"]))
        self.assertEqual(["submitted", "revise"], [r["outcome"] for r in task["domain"]["stage_results"]])
        self.assertIn("Endpoint lemma", task["domain"]["stage_results"][-1]["result"]["finding"])

        # The next simplifier execution reads the reviewer finding from task history,
        # returns the active clean draft, and submits a fresh replacement version.
        await self.finish(await self.begin("simplifier", "simplify_proof"))
        await self.finish(await self.begin("simplifier", "check_sources"))
        editor = await self.begin("simplifier", "rewrite_section")
        task_view = await self.tool(
            editor, "state.get", {"material": "tasks", "id": task_ref["id"]}
        )
        previous = task_view["record"]["domain"]["stage_results"][-1]
        self.assertEqual("review", previous["stage"])
        self.assertEqual(first_clean, previous["result"]["manuscript"])
        self.assertIn("Endpoint lemma", previous["result"]["finding"])
        replaced = await self.action(
            editor,
            "state.replace",
            {
                **first_clean,
                "replacement": {
                    "domain": {
                        "text": "Revised clean draft",
                        "brief": "Private author note",
                        "notes": "fixed endpoint",
                    }
                },
            },
        )
        second_clean = self.ref(replaced)
        await self.action(
            editor,
            "task.reply",
            {
                "result": "submitted",
                "reason": "Endpoint hypothesis and limiting case fixed",
                "output": {"manuscript": second_clean, "completion_note": "Revised endpoint lemma."},
                "evidence_refs": [second_clean],
            },
        )
        await self.finish(editor)
        await self.runtime.reconcile()
        self.assertEqual("void", self.node.store.get_record("manuscript", first_clean["id"])["record_state"])

        reviewer = await self.begin("reviewer")
        task_view = await self.tool(
            reviewer, "state.get", {"material": "tasks", "id": task_ref["id"]}
        )
        self.assertEqual(
            second_clean,
            task_view["record"]["domain"]["stage_results"][-1]["result"]["manuscript"],
        )
        await self.action(
            reviewer,
            "task.reply",
            {
                "result": "accepted",
                "reason": "Endpoint lemma now states the hypothesis and limiting case",
                "output": {"manuscript": second_clean, "finding": "No remaining blocking issue."},
                "evidence_refs": [second_clean],
            },
        )
        await self.finish(reviewer)
        await self.runtime.reconcile()
        self.assertTrue(self.node.state.project_complete())
        task = self.node.store.get_record("tasks", task_ref["id"])
        self.assertEqual(
            [("simplify", "submitted"), ("review", "revise"), ("simplify", "submitted"), ("review", "accepted")],
            [(r["stage"], r["outcome"]) for r in task["domain"]["stage_results"]],
        )
        self.assertEqual(("completed", "accepted"), (task["status"], task["domain"]["outcome"]))
        self.assertEqual("reviewer", task["_status_writer"]["role_id"])

    async def test_author_input_and_blocked_end_tasks_without_completing_project(self):
        draft = await self.manuscript("Original manuscript")
        task_ref = await self.start_task(draft)
        clean = await self.submit_clean_draft(task_ref, draft, "First clean draft")
        reviewer = await self.begin("reviewer")
        await self.action(
            reviewer,
            "task.reply",
            {
                "result": "author_input",
                "reason": "Author must decide whether to retain the main theorem",
                "output": {
                    "manuscript": clean,
                    "finding": "Confirm whether the main conclusion may be weakened.",
                },
            },
        )
        await self.finish(reviewer)
        await self.runtime.reconcile()
        task = self.node.store.get_record("tasks", task_ref["id"])
        self.assertEqual(("completed", "author_input"), (task["status"], task["domain"]["outcome"]))
        self.assertFalse(self.node.state.project_complete())
        self.assertEqual([], self.active("simplifier"))
        self.assertEqual([], self.active("reviewer"))

        # An author update is a new active manuscript; a coordinator opens a fresh task.
        updated = await self.manuscript("Author approved revised manuscript")
        second_task = await self.start_task(updated)
        self.assertNotEqual(task_ref, second_task)
        await self.finish(await self.begin("simplifier", "simplify_proof"))
        await self.finish(await self.begin("simplifier", "check_sources"))
        editor = await self.begin("simplifier", "rewrite_section")
        denied = await self.tool(
            editor,
            "task.reply",
            {"result": "blocked", "reason": "Missing external source"},
        )
        self.assertEqual("rejected", denied["status"], denied)
        await self.action(
            editor,
            "state.update",
            {
                **updated,
                "fields": {
                    "text": "Working draft with gap marked",
                    "remaining": ["Section 2"],
                    "notes": "Need author to supply missing citation.",
                },
            },
        )
        await self.action(
            editor,
            "task.reply",
            {
                "result": "blocked",
                "reason": "Missing citation for the endpoint lemma",
                "output": {
                    "manuscript": updated,
                    "completion_note": "Need the author to supply the exact citation and version.",
                },
            },
        )
        await self.finish(editor)
        await self.runtime.reconcile()
        blocked = self.node.store.get_record("tasks", second_task["id"])
        self.assertEqual(("completed", "blocked"), (blocked["status"], blocked["domain"]["outcome"]))
        self.assertFalse(self.node.state.project_complete())
        self.assertEqual([], self.active("reviewer"))


if __name__ == "__main__":
    unittest.main()
