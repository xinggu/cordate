"""Exercise the public workflow/handoff template end to end on a real Node."""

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
        initialize_project(project, template="paper-handoffs", model=CAPS["model"], unbounded=True)
        self.node = await Node(project, auto_drive=False).start()
        self.addAsyncCleanup(self.node.close)
        self.runtime = self.node.runtime

    def active(self, role):
        return [item for item in self.runtime.list_instances() if item["role_id"] == role and item["status"] != "closed"]

    async def tool(self, execution, name, arguments):
        key = execution["execution_id"]
        receipt = await self.runtime.tools.invoke(
            name, arguments, self.runtime.execution_principal(key), f"{key}:{name}",
            toolset=self.runtime.execution_toolset(key),
        )
        self.assertEqual("completed", receipt["status"], receipt)
        return receipt["result"]

    async def begin(self, role, expected_step=None):
        await self.runtime.reconcile()
        instance, = self.active(role)
        execution = await self.runtime.prepare_execution(instance["instance_id"], capabilities=CAPS)
        self.assertEqual(expected_step, execution.get("step_id"))
        self.assertTrue((await self.runtime.report_execution(
            execution["execution_id"], {"kind": "starting", "report_seq": 0},
        ))["launch_allowed"])
        await self.runtime.report_execution(
            execution["execution_id"], {"kind": "started", "report_seq": 1, "handle": "fixture:" + execution["execution_id"]},
        )
        return execution

    async def finish(self, execution):
        await self.runtime.report_execution(execution["execution_id"], {
            "kind": "finished", "report_seq": 2, "reason": "completed", "ended_confirmed": True,
            "usage": {"tokens": 0, "execution_seconds": 0},
            "session_id": "fixture-session",
        })

    async def tickets(self, kind=None):
        result = await self.node.state.call("state.query", {"material": "tasks"}, self.node.operator())
        records = result["items"]
        return [row for row in records if kind is None or row["domain"].get("kind") == kind]

    async def pending_ticket(self, kind):
        pending = [row for row in await self.tickets(kind) if row["status"] == "pending"]
        self.assertEqual(1, len(pending), pending)
        return pending[0]

    async def rewrite(self, text, remaining, submit=None):
        await self.finish(await self.begin("simplifier", "simplify_proof"))
        await self.finish(await self.begin("simplifier", "check_sources"))
        editor = await self.begin("simplifier", "rewrite_section")
        manifest = await self.pending_ticket("simplify_manuscript")
        manuscript = manifest["domain"]["subject"]
        await self.tool(editor, "state.update", {
            "material": "manuscript", "id": manuscript["id"],
            "fields": {"text": text, "remaining": remaining},
        })
        if submit is not None:
            await self.tool(editor, "task.reply", {"result": "submitted", "reason": submit})
        await self.finish(editor)
        return manifest

    async def test_watcher_opens_simplify_handoff_through_review_to_completion(self):
        receipt = await self.node.state.call("state.append", {
            "material": "manuscript",
            "entry": {"domain": {"text": "Original", "brief": "Private author note"}},
        }, self.node.operator())
        self.assertEqual("committed", receipt["status"], receipt)
        draft = receipt["result"]["record_ids"][0]
        opened = receipt["result"]["workflow_tickets"]
        self.assertEqual(1, len(opened))

        first = await self.tickets("simplify_manuscript")
        self.assertEqual(1, len(first))
        ticket = first[0]
        self.assertEqual(opened[0], ticket["id"])
        self.assertEqual("pending", ticket["status"])
        self.assertEqual({"material": "manuscript", "id": draft}, ticket["domain"]["subject"])
        self.assertEqual(1, ticket["domain"]["subject_revision"])
        self.assertEqual("active_trigger", ticket["domain"]["dispatch_mode"])

        # First section: the simplifier saves the draft in place and does not submit yet.
        await self.rewrite("Section 1 rewritten", ["Section 2"])
        self.assertFalse(self.active("reviewer"))
        await self.runtime.reconcile()
        self.assertEqual("pending", (await self.tickets("simplify_manuscript"))[0]["status"])

        # Second flow cycle finishes the draft and hands it to the reviewer.
        await self.rewrite("Full draft", [], "Rewrote both sections; check the endpoint argument.")
        self.assertEqual("submitted", (await self.tickets("simplify_manuscript"))[0]["status"])
        await self.runtime.reconcile()
        self.assertEqual([], self.active("simplifier"))
        review = await self.pending_ticket("review_manuscript")
        self.assertEqual("pending", review["status"])
        self.assertEqual(draft, review["domain"]["subject"]["id"])
        self.assertEqual(3, review["domain"]["subject_revision"])
        self.assertEqual(first[0]["id"], review["domain"]["parent"]["id"])
        self.assertEqual("Rewrote both sections; check the endpoint argument.", review["domain"]["summary"])

        # The reviewer sees only the manuscript text, never the private brief or notes.
        decision = await self.begin("reviewer")
        manuscript = (await self.tool(decision, "state.get", {
            "material": "manuscript", "id": draft,
        }))
        self.assertEqual({"text": "Full draft"}, manuscript["record"]["domain"])
        await self.tool(decision, "task.reply", {"result": "revise", "reason": "Check the endpoint."})
        await self.finish(decision)
        self.assertFalse(self.node.state.project_complete())

        # Revise opens a fresh simplify ticket carrying the reviewer's reason.
        await self.runtime.reconcile()
        revised = await self.pending_ticket("simplify_manuscript")
        self.assertEqual(review["id"], revised["domain"]["parent"]["id"])
        self.assertEqual("Check the endpoint.", revised["domain"]["summary"])
        self.assertEqual(3, revised["domain"]["subject_revision"])

        await self.rewrite("Revised full draft", [], "Endpoint argument now checked.")
        await self.runtime.reconcile()
        review = await self.pending_ticket("review_manuscript")
        self.assertEqual(revised["id"], review["domain"]["parent"]["id"])
        decision = await self.begin("reviewer")
        self.assertEqual("Revised full draft", (await self.tool(decision, "state.get", {
            "material": "manuscript", "id": draft,
        }))["record"]["domain"]["text"])
        self.assertEqual("pending", review["status"])
        await self.tool(decision, "task.reply", {"result": "accepted", "reason": "Checked."})
        await self.finish(decision)
        self.assertTrue(self.node.state.project_complete())


if __name__ == "__main__":
    unittest.main()
