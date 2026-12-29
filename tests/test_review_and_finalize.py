"""Verify independent review, a targeted reply, and finalization in the starter."""

from pathlib import Path
import tempfile
import unittest

from cordate.app import Node
from cordate.scaffold import initialize_project
from test_xean_profile_invariants import CAPS


class ReviewAndFinalize(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name) / "review"
        initialize_project(project, template="review-and-finalize", model=CAPS["model"], unbounded=True)
        self.node = await Node(project, auto_drive=False).start()
        self.addAsyncCleanup(self.node.close)
        self.runtime = self.node.runtime
        self.call_number = 0

    def active(self, role):
        instance, = (item for item in self.runtime.list_instances() if
                     item["role_id"] == role and item["status"] != "closed")
        return instance

    async def begin(self, role, step=None):
        await self.runtime.reconcile()
        run = await self.runtime.prepare_execution(self.active(role)["instance_id"], capabilities=CAPS)
        self.assertEqual(step, run.get("step_id"))
        key = run["execution_id"]
        self.assertTrue((await self.runtime.report_execution(key, {"kind": "starting", "report_seq": 0}))["launch_allowed"])
        await self.runtime.report_execution(key, {"kind": "started", "report_seq": 1, "handle": f"fixture:{key}"})
        return run

    async def finish(self, run):
        await self.runtime.report_execution(run["execution_id"], {
            "kind": "finished", "report_seq": 2, "reason": "completed", "ended_confirmed": True,
            "usage": {"tokens": 0, "execution_seconds": 0}, "session_id": "fixture-session",
        })
        await self.runtime.reconcile()

    async def call(self, run, tool, args, expected="committed"):
        key = run["execution_id"]
        self.call_number += 1
        receipt = await self.runtime.tools.invoke(
            tool, args, self.runtime.execution_principal(key), f"starter-{self.call_number}",
            toolset=self.runtime.execution_toolset(key),
        )
        self.assertEqual("completed", receipt["status"], receipt)
        self.assertEqual(expected, receipt["result"]["status"], receipt)
        return receipt["result"].get("result")

    async def send_draft(self, author, text):
        receipt = await self.call(author, "task.delegate", {"rule": "submit_review", "fields": {"正文": text}})
        await self.finish(author)
        return {"material": "draft_under_review", "id": receipt["record_ids"][0]}

    async def test_wait_for_both_revise_and_finalize(self):
        self.assertEqual(["editor"], [item["role_id"] for item in self.runtime.list_instances()])
        author = await self.begin("editor", "submit_full_text")
        final = {"material": "final_draft", "entry": {"domain": {"正文": "经核实的完整稿"}}}
        await self.call(author, "state.append", final, expected="rejected")
        initial = await self.send_draft(author, "初稿有一条事实待澄清")
        self.assertEqual("waiting_feedback", self.active("editor")["status"])

        evidence = await self.begin("source_reviewer")
        expression = await self.begin("presentation_reviewer")
        self.assertEqual(initial, evidence["task_ref"])
        self.assertEqual(initial, expression["task_ref"])
        question = await self.call(evidence, "task.discuss", {
            "text": "这条事实的出处是什么？", "notify": "requester", "wait": True,
        })
        await self.finish(evidence)
        self.assertEqual("waiting_discussion", self.active("source_reviewer")["status"])
        await self.call(expression, "task.reply", {"result": "accepted"})
        await self.finish(expression)

        response = await self.begin("editor", "await_review")
        self.assertIn("discussion_wake", response)
        await self.call(response, "task.discuss", {"text": "资料表第 2 项", "reply_to": question["sequence"]})
        await self.finish(response)
        self.assertEqual("waiting_feedback", self.active("editor")["status"])
        resumed = await self.begin("source_reviewer")
        self.assertEqual(evidence["instance_id"], resumed["instance_id"])
        self.assertEqual(initial, resumed["task_ref"])
        await self.call(resumed, "task.reply", {"result": "revise", "reason": "请为原文加上出处。"})
        await self.finish(resumed)

        revision = await self.begin("editor", "await_review")
        self.assertEqual("repeat_on", revision["feedback"]["branch"])
        updated = await self.send_draft(revision, "新稿已注明资料表第 2 项")
        self.assertNotEqual(initial, updated)
        evidence = await self.begin("source_reviewer")
        self.assertEqual(updated, evidence["task_ref"])
        await self.call(evidence, "task.reply", {"result": "accepted"})
        await self.finish(evidence)
        self.assertEqual("waiting_feedback", self.active("editor")["status"])
        self.assertFalse(self.node.state.project_complete())

        expression = await self.begin("presentation_reviewer")
        self.assertEqual(updated, expression["task_ref"])
        await self.call(expression, "task.reply", {"result": "accepted"})
        await self.finish(expression)
        accepted = await self.begin("editor", "await_review")
        self.assertEqual("finish_on", accepted["feedback"]["branch"])
        self.assertEqual(updated, accepted["feedback"]["record"])
        await self.finish(accepted)
        publish = await self.begin("editor", "save_final_draft")
        self.assertFalse(self.node.state.project_complete())
        self.assertIn("经过复核后保存的最终全文", publish["system_prompt"])
        await self.call(publish, "state.append", final)
        await self.finish(publish)
        self.assertTrue(self.node.state.project_complete())

        import httpx
        from cordate.web.server import create_app

        app = create_app(self.node, manage_lifecycle=False)
        headers = {"Authorization": "Bearer " + self.node.auth.token_file.read_text().strip()}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                     headers=headers) as client:
            summary = (await client.get("/api/workbench/summary")).json()
        self.assertEqual({"mode": "system", "status": "completed",
                          "completion_material": {"material": "final_draft", "name": "final_draft"}}, summary["goal_phase"])
