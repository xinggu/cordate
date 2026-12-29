"""Exercise the public paper template's submissions and on-demand review."""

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
        initialize_project(project, template="paper-simplification", model=CAPS["model"], unbounded=True)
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

    def ref(self, receipt):
        self.assertEqual("committed", receipt["status"], receipt)
        return {"material": "manuscript", "id": receipt["result"]["record_ids"][0]}

    async def rewrite(self, source, domain):
        await self.finish(await self.begin("simplifier", "simplify_proof"))
        await self.finish(await self.begin("simplifier", "check_sources"))
        editor = await self.begin("simplifier", "rewrite_section")
        self.assertFalse(self.active("reviewer"))
        if domain.get("stage") == "review":
            fields = {key: value for key, value in domain.items() if key != "stage"}
            replacement = self.ref(await self.tool(editor, "task.delegate", {
                "rule": "review_paper", "replace_id": source["id"], "fields": fields,
            }))
        else:
            replacement = self.ref(await self.tool(editor, "state.replace", {**source, "replacement": {"domain": domain}}))
        await self.finish(editor)
        return replacement

    async def test_working_sections_never_trigger_review_and_only_latest_decision_can_finish(self):
        draft = self.ref(await self.node.state.call("state.append", {
            "material": "manuscript", "entry": {"domain": {"text": "Original", "brief": "Private author note"}},
        }, self.node.operator()))
        section = await self.rewrite(draft, {"text": "Section 1 rewritten", "remaining": ["Section 2"]})
        first = await self.rewrite(section, {"text": "Full draft", "stage": "review", "brief": "Private author note"})

        review = await self.begin("reviewer")
        projected = await self.tool(review, "state.get", first)
        self.assertEqual({"text": "Full draft"}, projected["record"]["domain"])
        self.ref(await self.tool(review, "task.reply", {"result": "revise", "reason": "Check the endpoint"}))
        await self.finish(review)
        self.assertFalse(self.node.state.project_complete())

        second = await self.rewrite(first, {"text": "Revised full draft", "stage": "review"})
        self.assertNotEqual(second, first)
        review = await self.begin("reviewer")
        old = await self.node.state.call("state.set_status", {
            **first, "status": "accepted", "reason": "Old draft",
        }, self.runtime.execution_principal(review["execution_id"]))
        self.assertEqual("rejected", old["status"], old)
        self.assertFalse(self.node.state.project_complete())
        self.ref(await self.tool(review, "task.reply", {"result": "accepted", "reason": "Endpoint verified"}))
        await self.finish(review)
        self.assertTrue(self.node.state.project_complete())
