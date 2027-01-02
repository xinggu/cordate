"""Exercise the task-handoff paper template end to end on a real Node."""

import tempfile
import unittest
from pathlib import Path

from cordate.app import Node
from cordate.scaffold import initialize_project

from test_xean_profile_invariants import CAPS


class PaperHandoffsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name) / "paper"
        initialize_project(
            project,
            template="paper-handoffs",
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

    async def start_simplify_task(self, manuscript_ref, review_focus=None):
        coordinator = await self.begin("coordinator")
        payload = {"manuscript": manuscript_ref}
        if review_focus is not None:
            payload["review_focus"] = review_focus
        result = await self.action(
            coordinator,
            "task.delegate",
            {"rule": "simplify_manuscript", "fields": {"input": payload}},
        )
        task_ref = {"material": "tasks", "id": result["record_ids"][0]}
        await self.finish(coordinator)
        await self.runtime.reconcile()
        return task_ref

    async def editor_step(self):
        await self.finish(await self.begin("simplifier", "simplify_proof"))
        await self.finish(await self.begin("simplifier", "check_sources"))
        return await self.begin("simplifier", "rewrite_section")

    async def update_working_draft(self, manuscript_ref, text, remaining):
        editor = await self.editor_step()
        updated = await self.action(
            editor,
            "state.update",
            {
                **manuscript_ref,
                "fields": {
                    "text": text,
                    "remaining": remaining,
                    "notes": "working rewrite log",
                },
            },
        )
        await self.finish(editor)
        await self.runtime.reconcile()
        return updated

    async def submit_for_review(self, simplify_task, manuscript_ref, text, editor_note):
        editor = await self.editor_step()
        await self.action(
            editor,
            "state.update",
            {
                **manuscript_ref,
                "fields": {
                    "text": text,
                    "remaining": [],
                    "notes": "final clean draft",
                },
            },
        )
        review_created = await self.action(
            editor,
            "task.delegate",
            {
                "rule": "review_manuscript",
                "fields": {
                    "input": {
                        "manuscript": manuscript_ref,
                        "editor_note": editor_note,
                    }
                },
            },
        )
        review_task = {"material": "tasks", "id": review_created["record_ids"][0]}
        await self.action(
            editor,
            "task.reply",
            {
                "result": "submitted",
                "reason": "All sections simplified; independent review requested",
                "output": {"completion_note": editor_note},
                "evidence_refs": [manuscript_ref],
            },
        )
        await self.finish(editor)
        await self.runtime.reconcile()
        return review_task

    async def test_handoff_updates_in_place_pins_review_version_and_revises_via_new_task(
        self,
    ):
        draft = await self.manuscript("Original manuscript")
        simplify_task = await self.start_simplify_task(draft)
        simplify_record = self.node.store.get_record("tasks", simplify_task["id"])
        self.assertEqual(
            {
                "kind": "simplify_manuscript",
                "manuscript": draft,
                "pins": {
                    "manuscript": {
                        "material": "manuscript",
                        "id": draft["id"],
                        "revision": 1,
                    }
                },
            },
            {
                "kind": simplify_record["domain"]["kind"],
                "manuscript": simplify_record["domain"]["input"]["manuscript"],
                "pins": simplify_record["domain"]["pins"],
            },
        )
        self.assertNotIn("goal", self.node.config.states)
        self.assertEqual({}, self.node.config.triggers)
        self.assertFalse(self.node.config.raw.get("workflow"))
        self.assertEqual({"manuscript", "tasks"}, set(self.node.config.states))

        coordinator = await self.begin("coordinator")
        denied = await self.tool(
            coordinator, "state.get", {"material": "manuscript", "id": draft["id"]}
        )
        self.assertNotIn("text", denied["record"].get("domain", {}))
        self.assertNotIn("brief", denied["record"].get("domain", {}))
        await self.finish(coordinator)

        # Working cycles update the same manuscript in place and never open review.
        await self.update_working_draft(draft, "Section 1 rewritten", ["Section 2"])
        self.assertEqual([], self.active("reviewer"))
        self.assertEqual("pending", self.node.store.get_record("tasks", simplify_task["id"])["status"])
        self.assertEqual("Section 1 rewritten", self.node.store.get_record("manuscript", draft["id"])["domain"]["text"])

        review_task = await self.submit_for_review(
            simplify_task, draft, "Full clean draft", "Sections 1-2 rewritten; check endpoint."
        )
        self.assertEqual("completed", self.node.store.get_record("tasks", simplify_task["id"])["status"])
        self.assertEqual("submitted", self.node.store.get_record("tasks", simplify_task["id"])["domain"]["outcome"])
        review_record = self.node.store.get_record("tasks", review_task["id"])
        self.assertEqual("review_manuscript", review_record["domain"]["kind"])
        self.assertEqual(draft, review_record["domain"]["input"]["manuscript"])
        self.assertEqual("Sections 1-2 rewritten; check endpoint.", review_record["domain"]["input"]["editor_note"])
        self.assertEqual(3, review_record["domain"]["pins"]["manuscript"]["revision"])
        self.assertEqual(draft["id"], self.node.store.get_record("manuscript", draft["id"])["id"])

        # Reviewer sees only text, never private brief/notes.
        reviewer = await self.begin("reviewer")
        visible = await self.tool(reviewer, "state.get", draft)
        self.assertEqual({"text": "Full clean draft"}, visible["record"]["domain"])
        forbidden = await self.raw_tool(
            reviewer, "state.update", {**draft, "fields": {"text": "reviewer edit"}}
        )
        self.assertEqual("failed", forbidden["status"], forbidden)
        self.assertEqual("tool_forbidden", forbidden["error"]["code"])

        # Missing finding is rejected before creating any follow-up.
        denied = await self.tool(
            reviewer,
            "task.reply",
            {"result": "revise", "reason": "Needs revision"},
        )
        self.assertEqual("rejected", denied["status"], denied)
        self.assertEqual("invalid_record", denied["error"]["code"])

        # Revise creates a new pinned simplify task with review_focus, then closes review.
        finding = "Endpoint lemma: add the missing hypothesis and state the limiting case."
        follow_up = await self.action(
            reviewer,
            "task.delegate",
            {
                "rule": "simplify_manuscript",
                "fields": {
                    "input": {
                        "manuscript": draft,
                        "review_focus": finding,
                    }
                },
            },
        )
        next_simplify = {"material": "tasks", "id": follow_up["record_ids"][0]}
        await self.action(
            reviewer,
            "task.reply",
            {
                "result": "revise",
                "reason": finding,
                "output": {"finding": finding},
            },
        )
        await self.finish(reviewer)
        await self.runtime.reconcile()
        self.assertFalse(self.node.state.project_complete())
        reviewed = self.node.store.get_record("tasks", review_task["id"])
        self.assertEqual(("completed", "revise"), (reviewed["status"], reviewed["domain"]["outcome"]))
        next_record = self.node.store.get_record("tasks", next_simplify["id"])
        self.assertEqual(finding, next_record["domain"]["input"]["review_focus"])
        self.assertEqual(draft, next_record["domain"]["input"]["manuscript"])
        self.assertEqual(3, next_record["domain"]["pins"]["manuscript"]["revision"])
        self.assertEqual(1, len(self.active("simplifier")))
        self.assertEqual([], self.active("reviewer"))

        # The new simplifier task carries the review focus and hands off a new pinned review.
        await self.finish(await self.begin("simplifier", "simplify_proof"))
        await self.finish(await self.begin("simplifier", "check_sources"))
        editor = await self.begin("simplifier", "rewrite_section")
        task_view = await self.tool(editor, "state.get", next_simplify)
        self.assertEqual(finding, task_view["record"]["domain"]["input"]["review_focus"])
        await self.action(
            editor,
            "state.update",
            {
                **draft,
                "fields": {
                    "text": "Revised clean draft",
                    "remaining": [],
                    "notes": "endpoint fixed",
                },
            },
        )
        second_review_created = await self.action(
            editor,
            "task.delegate",
            {
                "rule": "review_manuscript",
                "fields": {
                    "input": {
                        "manuscript": draft,
                        "editor_note": "Endpoint hypothesis and limiting case added.",
                    }
                },
            },
        )
        second_review = {"material": "tasks", "id": second_review_created["record_ids"][0]}
        await self.action(
            editor,
            "task.reply",
            {
                "result": "submitted",
                "reason": "Revision ready for independent review",
                "output": {"completion_note": "Endpoint hypothesis and limiting case added."},
                "evidence_refs": [draft],
            },
        )
        await self.finish(editor)
        await self.runtime.reconcile()
        second_review_record = self.node.store.get_record("tasks", second_review["id"])
        self.assertEqual(4, second_review_record["domain"]["pins"]["manuscript"]["revision"])

        reviewer = await self.begin("reviewer")
        visible = await self.tool(reviewer, "state.get", draft)
        self.assertEqual({"text": "Revised clean draft"}, visible["record"]["domain"])
        await self.action(
            reviewer,
            "task.reply",
            {
                "result": "accepted",
                "reason": "All key steps and citations rechecked; no blocking issue",
                "output": {"finding": "No blocking issue after revision."},
                "evidence_refs": [draft],
            },
        )
        await self.finish(reviewer)
        await self.runtime.reconcile()
        self.assertTrue(self.node.state.project_complete())
        final_review = self.node.store.get_record("tasks", second_review["id"])
        self.assertEqual(("completed", "accepted"), (final_review["status"], final_review["domain"]["outcome"]))
        self.assertEqual("reviewer", final_review["_status_writer"]["role_id"])
        self.assertEqual(
            {
                "material": "tasks",
                "where": {
                    "domain.kind": "review_manuscript",
                    "domain.outcome": "accepted",
                    "status": "completed",
                    "record_state": "active",
                },
                "writer_roles": ["reviewer"],
            },
            self.node.config.project["completion"],
        )

    async def test_pinned_review_rejects_a_stale_manuscript_revision(self):
        draft = await self.manuscript("Original manuscript")
        simplify_task = await self.start_simplify_task(draft)
        review_task = await self.submit_for_review(
            simplify_task, draft, "Clean draft for review", "Check the endpoint."
        )
        reviewer = await self.begin("reviewer")
        review_record = self.node.store.get_record("tasks", review_task["id"])
        self.assertEqual(2, review_record["domain"]["pins"]["manuscript"]["revision"])

        # A later edit to the manuscript invalidates the pinned review handoff.
        changed = await self.node.state.call(
            "state.update",
            {
                "material": "manuscript",
                "id": draft["id"],
                "fields": {"text": "Edited after review started"},
            },
            self.node.operator(),
        )
        self.assertEqual("committed", changed["status"], changed)
        stale = await self.tool(
            reviewer,
            "task.reply",
            {
                "result": "accepted",
                "reason": "Attempting to accept the stale handoff",
                "output": {"finding": "No issue"},
                "evidence_refs": [draft],
            },
        )
        self.assertEqual("rejected", stale["status"], stale)
        self.assertEqual("conflict", stale["error"]["code"])
        self.assertEqual("pending", self.node.store.get_record("tasks", review_task["id"])["status"])
        self.assertFalse(self.node.state.project_complete())

    async def test_author_input_and_blocked_do_not_complete_project(self):
        draft = await self.manuscript("Original manuscript")
        simplify_task = await self.start_simplify_task(draft)
        review_task = await self.submit_for_review(
            simplify_task, draft, "Clean draft", "Check whether the theorem scope is valid."
        )
        reviewer = await self.begin("reviewer")
        await self.action(
            reviewer,
            "task.reply",
            {
                "result": "author_input",
                "reason": "Author must confirm whether the main conclusion may be weakened",
                "output": {
                    "finding": "Confirm whether the main theorem may be restricted to compact sets.",
                },
            },
        )
        await self.finish(reviewer)
        await self.runtime.reconcile()
        review_done = self.node.store.get_record("tasks", review_task["id"])
        self.assertEqual(("completed", "author_input"), (review_done["status"], review_done["domain"]["outcome"]))
        self.assertFalse(self.node.state.project_complete())
        self.assertEqual([], self.active("simplifier"))
        self.assertEqual([], self.active("reviewer"))

        # After the author supplies a new manuscript record, the coordinator opens a new task.
        author_version = await self.manuscript("Author-confirmed compact-set version")
        second_task = await self.start_simplify_task(author_version)
        self.assertNotEqual(simplify_task, second_task)
        await self.finish(await self.begin("simplifier", "simplify_proof"))
        await self.finish(await self.begin("simplifier", "check_sources"))
        editor = await self.begin("simplifier", "rewrite_section")
        missing_output = await self.tool(
            editor,
            "task.reply",
            {"result": "blocked", "reason": "Missing citation"},
        )
        self.assertEqual("rejected", missing_output["status"], missing_output)
        await self.action(
            editor,
            "state.update",
            {
                **author_version,
                "fields": {
                    "text": "Working draft with unresolved citation",
                    "remaining": ["Endpoint section"],
                    "notes": "Needs exact source version.",
                },
            },
        )
        await self.action(
            editor,
            "task.reply",
            {
                "result": "blocked",
                "reason": "Missing primary source for the endpoint estimate",
                "output": {
                    "completion_note": "Need the author to supply the exact paper version and locator.",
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
