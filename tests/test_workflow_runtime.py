"""Workflow tickets, handoff cards and watchers over the native state layer.

The configuration layer compiles ``workflow`` into a ticket material, same-named
dispatch triggers, role grants and a project completion rule.  These tests drive
the real Node against a template that authors only ``workflow`` and check the
state-layer semantics: framework-owned ticket fields, watcher opening, outcome
routing, the ``records: subject`` scope and the version pin.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

import yaml

from cordate.app import Node
from cordate.runtime.session_prompt import trigger_input_text
from cordate.state.session_access import session_access

from test_xean_profile_invariants import CAPS

TICKET_ID = re.compile(r"\Atask_[0-9a-f]{24}\Z")
PROMPT_TOOLS = {
    "state.get",
    "state.query",
    "state.describe",
    "state.append",
    "state.update",
    "state.replace",
    "state.set_status",
    "state.invalidate",
    "state.export",
}


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(value, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


def write_project(root, model):
    """Author only the workflow; materials, triggers, grants and completion are compiled."""
    dump(
        root / "project.yaml",
        {
            "id": "workflow-runtime",
            "name": "工单与交接卡",
            "problem": "逐节简化课题材料中的数学论文，并由独立审核员核对整稿。",
        },
    )
    dump(
        root / "agents.yaml",
        {
            "name": "工单与交接卡",
            "executors": {"api": {"kind": "custom_api"}},
            "deployment": {
                "node_id": "node-a",
                "execution_source": "configured_executor",
                "instance_groups": {
                    "editing": {"character": "simplifier", "max_concurrent": 1, "model": model, "executor": "api"},
                    "reviewing": {"character": "reviewer", "max_concurrent": 1, "model": model, "executor": "api"},
                    "auditing": {"character": "auditor", "max_concurrent": 1, "model": model, "executor": "api"},
                    "checking": {"character": "checker", "count": 1, "model": model, "executor": "api"},
                    "coordinating": {"character": "coordinator", "count": 1, "model": model, "executor": "api"},
                },
            },
            "workflow": {
                "tasks": {
                    "simplify_manuscript": {
                        "assignee": "simplifier",
                        "subject": "manuscript",
                        "outcomes": ["submitted"],
                        "on_result": {"submitted": "review_manuscript"},
                    },
                    "review_manuscript": {
                        "assignee": "reviewer",
                        "subject": "manuscript",
                        "outcomes": ["accepted", "revise", "author_input"],
                        "on_result": {
                            "accepted": "finish",
                            "revise": "simplify_manuscript",
                            "author_input": "wait",
                        },
                    },
                    "proof_check": {
                        "assignee": "checker",
                        "claim": "passive",
                        "max_claims": 2,
                        "outcomes": ["done"],
                    },
                    "blind_review": {
                        "assignee": "auditor",
                        "subject": "manuscript",
                        "outcomes": ["done"],
                    },
                },
                "watchers": {
                    "new_manuscript": {
                        "material": "manuscript",
                        "where": {"status": "draft"},
                        "open": "simplify_manuscript",
                    }
                },
            },
        },
    )
    dump(
        root / "characters/simplifier.yaml",
        {
            "name": "简化员",
            "execution": {"flow": "simplify_section"},
            "project_concurrency_limit": 1,
            "tools": ["state.get", "state.update", "task.reply"],
            "permissions": {
                "read": {"manuscript": {"records": "subject"}},
                "write": {"manuscript": {"records": "subject", "actions": ["update"]}},
            },
        },
    )
    dump(
        root / "characters/reviewer.yaml",
        {
            "name": "独立审核员",
            "project_concurrency_limit": 1,
            "tools": ["state.get", "state.query", "state.set_status", "task.reply"],
            "permissions": {
                "read": {
                    "manuscript": {
                        "records": "subject",
                        "fields": ["id", "record_state", "status", "domain.text"],
                    }
                }
            },
        },
    )
    # No manuscript grant: the ticket material grants are compiled for assignees.
    dump(
        root / "characters/auditor.yaml",
        {
            "name": "审计员",
            "project_concurrency_limit": 1,
            "tools": ["state.get", "task.reply"],
        },
    )
    dump(
        root / "characters/checker.yaml",
        {
            "name": "核查员",
            "project_concurrency_limit": 1,
            "tools": ["state.get", "task.available", "task.claim", "task.reply"],
        },
    )
    dump(
        root / "characters/coordinator.yaml",
        {
            "name": "协调员",
            "project_concurrency_limit": 1,
            "tools": ["task.delegate"],
            "permissions": {
                "read": {"manuscript": {}, "tasks": {}},
                "write": {"tasks": {"actions": ["append"]}},
            },
        },
    )
    dump(
        root / "states/manuscript.yaml",
        {
            "name": "论文稿件",
            "kind": "list",
            "initial_status": "draft",
            "status_values": ["draft", "archived"],
            "domain_fields": {
                "text": {"type": "string", "required": True, "description": "稿件全文。"},
                "brief": {"type": "string", "description": "作者要求，仅简化员可见。"},
                "notes": {"type": "string", "description": "改写记录，仅简化员可见。"},
            },
        },
    )
    read_only = {
        "read": {
            "manuscript": {"records": "subject"},
            "tasks": {"records": "bound_record"},
        },
        "write": {},
    }
    dump(
        root / "flows/simplify_section.yaml",
        {
            "name": "逐节改写",
            "steps": [
                {
                    "id": "simplify_proof",
                    "name": "寻找证明的实质简化",
                    "prompt": "prompts/01-proof.md",
                    "permissions": read_only,
                },
                {
                    "id": "rewrite_section",
                    "name": "重述结果并改写证明",
                    "prompt": "prompts/02-rewrite.md",
                    "session": {"action": "resume", "step": "simplify_proof"},
                    "permissions": {
                        "read": {
                            "manuscript": {"records": "subject"},
                            "tasks": {"records": "bound_record"},
                        },
                        "write": {
                            "manuscript": {"records": "subject", "actions": ["update"]},
                            "tasks": {
                                "records": "bound_record",
                                "actions": ["set_status"],
                                "statuses": ["submitted"],
                            },
                        },
                    },
                },
            ],
        },
    )
    for name in (
        "01-proof.md",
        "02-rewrite.md",
        "simplifier.md",
        "reviewer.md",
        "auditor.md",
        "checker.md",
        "coordinator.md",
    ):
        (root / "prompts").mkdir(exist_ok=True)
        (root / "prompts" / name).write_text("提示词 " + name, encoding="utf-8")


class WorkflowRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name) / "project"
        write_project(project, CAPS["model"])
        self.node = await Node(project, auto_drive=False).start()
        self.addAsyncCleanup(self.node.close)
        self.runtime = self.node.runtime
        self.state = self.node.state
        self.calls = 0

    # ------------------------------------------------------------------
    # Fixtures

    def active(self, role):
        return [
            item
            for item in self.runtime.list_instances()
            if item["role_id"] == role and item["status"] != "closed"
        ]

    async def tool(self, execution, name, arguments):
        key = execution["execution_id"]
        self.calls += 1
        return await self.runtime.tools.invoke(
            name,
            arguments,
            self.runtime.execution_principal(key),
            f"{key}:{name}:{self.calls}",
            toolset=self.runtime.execution_toolset(key),
        )

    async def operator(self, tool, arguments):
        return await self.state.call(tool, arguments, self.node.operator())

    async def begin(self, role, expected_step=None):
        await self.runtime.reconcile()
        instance, = self.active(role)
        execution = await self.runtime.prepare_execution(
            instance["instance_id"], capabilities=CAPS
        )
        self.assertEqual(expected_step, execution.get("step_id"))
        self.assertTrue(
            (
                await self.runtime.report_execution(
                    execution["execution_id"], {"kind": "starting", "report_seq": 0}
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

    def control(self):
        return self.state._control()

    def binding(self, execution):
        return self.control()["executions"][execution["execution_id"]]["trigger"]

    def principal(self, execution):
        return self.runtime.execution_principal(execution["execution_id"])

    def tickets(self, kind=None, status=None):
        rows = []
        for record in self.state.store.list_records("tasks"):
            if kind is not None and record["domain"]["kind"] != kind:
                continue
            if status is not None and record["status"] != status:
                continue
            rows.append(record)
        return rows

    def ticket(self, kind, status="pending"):
        found, = self.tickets(kind, status)
        return found

    def record(self, material, record_id):
        return self.state.store.get_record(material, record_id)

    async def append_manuscript(self, text, **domain):
        receipt = await self.operator(
            "state.append",
            {"material": "manuscript", "entry": {"domain": {"text": text, **domain}}},
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return {"material": "manuscript", "id": receipt["result"]["record_ids"][0]}

    async def submit(self, manuscript, *texts, reason):
        """One simplifier flow pass: a read-only step, then the rewriting step."""
        await self.finish(await self.begin("simplifier", "simplify_proof"))
        editor = await self.begin("simplifier", "rewrite_section")
        for text in texts:
            updated = await self.tool(
                editor, "state.update", {**manuscript, "fields": {"text": text}}
            )
            self.assertEqual("completed", updated["status"], updated)
            self.assertEqual("committed", updated["result"]["status"], updated)
        reply = await self.tool(
            editor, "task.reply", {"result": "submitted", "reason": reason}
        )
        self.assertEqual("completed", reply["status"], reply)
        self.assertEqual("committed", reply["result"]["status"], reply)
        await self.finish(editor)
        return reply

    # ------------------------------------------------------------------
    # Tests

    async def test_handoff_chain_opens_tickets_and_completes_the_project(self):
        receipt = await self.operator(
            "state.append",
            {
                "material": "manuscript",
                "entry": {
                    "domain": {"text": "Original draft", "brief": "Private author note"}
                },
            },
        )
        self.assertEqual("committed", receipt["status"], receipt)
        manuscript = {"material": "manuscript", "id": receipt["result"]["record_ids"][0]}
        self.assertEqual(
            receipt["result"]["workflow_tickets"],
            [ticket["id"] for ticket in self.tickets()],
        )

        opened = self.ticket("simplify_manuscript")
        self.assertRegex(opened["id"], TICKET_ID)
        self.assertEqual("pending", opened["status"])
        self.assertEqual(
            {
                "kind": "simplify_manuscript",
                "subject": manuscript,
                "subject_revision": 1,
                "dispatch_mode": "active_trigger",
            },
            opened["domain"],
        )
        # The dispatch occurrence is registered in the same transaction.
        occurrences = [
            event
            for event in self.control()["trigger_events"].values()
            if event["source"] == {"material": "tasks", "id": opened["id"]}
        ]
        self.assertEqual(1, len(occurrences))
        self.assertEqual("simplify_manuscript", occurrences[0]["trigger_id"])
        self.assertEqual({"simplifier": 1}, occurrences[0]["roles"])

        reading = await self.begin("simplifier", "simplify_proof")
        self.assertEqual({"material": "tasks", "id": opened["id"]}, reading["task_ref"])
        handed = self.state.trigger_input(self.binding(reading), self.principal(reading))
        self.assertEqual(manuscript["id"], handed["subject"]["id"])
        self.assertEqual(1, handed["subject"]["revision"])
        self.assertEqual(1, handed["subject"]["current_revision"])
        self.assertEqual(
            {"text": "Original draft", "brief": "Private author note"},
            handed["subject"]["record"]["domain"],
        )
        await self.finish(reading)

        editor = await self.begin("simplifier", "rewrite_section")
        for text in ("Section 1 simplified", "Full draft simplified"):
            updated = await self.tool(
                editor, "state.update", {**manuscript, "fields": {"text": text}}
            )
            self.assertEqual("completed", updated["status"], updated)
            self.assertEqual("committed", updated["result"]["status"], updated)
        # Rewriting the working draft in place never opens a second ticket.
        self.assertEqual(1, len(self.tickets("simplify_manuscript")))
        reply = await self.tool(
            editor, "task.reply", {"result": "submitted", "reason": "Simplified all sections"}
        )
        self.assertEqual("completed", reply["status"], reply)
        self.assertEqual("committed", reply["result"]["status"], reply)
        # A concluded ticket no longer authorizes rewriting what it was about.
        late = await self.tool(
            editor, "state.update", {**manuscript, "fields": {"text": "After the conclusion"}}
        )
        self.assertEqual("completed", late["status"], late)
        self.assertEqual("rejected", late["result"]["status"], late)
        self.assertEqual("not_found_or_not_visible", late["result"]["error"]["code"])
        await self.finish(editor)

        review = self.ticket("review_manuscript")
        self.assertRegex(review["id"], TICKET_ID)
        self.assertEqual(
            {
                "kind": "review_manuscript",
                "subject": manuscript,
                "subject_revision": 3,
                "summary": "Simplified all sections",
                "parent": {"material": "tasks", "id": opened["id"]},
                "dispatch_mode": "active_trigger",
            },
            review["domain"],
        )
        self.assertEqual("submitted", self.record("tasks", opened["id"])["status"])
        self.assertEqual(
            "Simplified all sections",
            self.record("tasks", opened["id"])["status_note"]["reason"],
        )

        reviewer = await self.begin("reviewer")
        self.assertEqual({"material": "tasks", "id": review["id"]}, reviewer["task_ref"])
        handed = self.state.trigger_input(self.binding(reviewer), self.principal(reviewer))
        self.assertEqual(3, handed["subject"]["revision"])
        self.assertEqual(
            {"text": "Full draft simplified"}, handed["subject"]["record"]["domain"]
        )
        seen = await self.tool(reviewer, "state.get", manuscript)
        self.assertEqual("completed", seen["status"], seen)
        self.assertEqual({"text": "Full draft simplified"}, seen["result"]["record"]["domain"])
        listed = await self.tool(reviewer, "state.query", {"material": "manuscript"})
        self.assertEqual("completed", listed["status"], listed)
        self.assertEqual(
            [manuscript["id"]], [item["id"] for item in listed["result"]["items"]]
        )
        own = await self.tool(reviewer, "state.get", {"material": "tasks", "id": review["id"]})
        self.assertEqual("completed", own["status"], own)
        self.assertEqual("review_manuscript", own["result"]["record"]["domain"]["kind"])
        other = await self.tool(reviewer, "state.get", {"material": "tasks", "id": opened["id"]})
        self.assertEqual("failed", other["status"], other)
        self.assertEqual("not_found_or_not_visible", other["error"]["code"])

        revise = await self.tool(
            reviewer, "task.reply", {"result": "revise", "reason": "Check the endpoint"}
        )
        self.assertEqual("completed", revise["status"], revise)
        self.assertEqual("committed", revise["result"]["status"], revise)
        await self.finish(reviewer)

        second = self.ticket("simplify_manuscript")
        self.assertEqual(
            {
                "kind": "simplify_manuscript",
                "subject": manuscript,
                "subject_revision": 3,
                "summary": "Check the endpoint",
                "parent": {"material": "tasks", "id": review["id"]},
                "dispatch_mode": "active_trigger",
            },
            second["domain"],
        )
        self.assertFalse(self.state.project_complete())

        await self.submit(manuscript, "Revised full draft", reason="Endpoint checked")
        final = self.ticket("review_manuscript")
        self.assertEqual(4, final["domain"]["subject_revision"])
        self.assertEqual("Endpoint checked", final["domain"]["summary"])
        self.assertEqual({"material": "tasks", "id": second["id"]}, final["domain"]["parent"])

        reviewer = await self.begin("reviewer")
        accepted = await self.tool(
            reviewer, "task.reply", {"result": "accepted", "reason": "Endpoint verified"}
        )
        self.assertEqual("completed", accepted["status"], accepted)
        self.assertEqual("committed", accepted["result"]["status"], accepted)
        await self.finish(reviewer)

        self.assertTrue(self.state.project_complete())
        self.assertEqual([], self.tickets(status="pending"))
        self.assertEqual("accepted", self.record("tasks", final["id"])["status"])
        # finish opens nothing; wait and unmapped conclusions do not either.
        self.assertEqual(4, len(self.tickets()))

    async def test_stale_conclusion_is_rejected_after_another_writer_moved_the_subject(self):
        manuscript = await self.append_manuscript("Original draft")
        await self.submit(manuscript, "Full draft", reason="Ready for review")
        review = self.ticket("review_manuscript")
        self.assertEqual(2, review["domain"]["subject_revision"])

        moved = await self.operator(
            "state.update",
            {**manuscript, "fields": {"text": "New draft from the author"}},
        )
        self.assertEqual("committed", moved["status"], moved)

        reviewer = await self.begin("reviewer")
        # The subject scope reaches this ticket's manuscript and nothing else.
        other = await self.append_manuscript("A different manuscript")
        denied = await self.tool(reviewer, "state.get", other)
        self.assertEqual("failed", denied["status"], denied)
        self.assertEqual("not_found_or_not_visible", denied["error"]["code"])
        listed = await self.tool(reviewer, "state.query", {"material": "manuscript"})
        self.assertEqual("completed", listed["status"], listed)
        self.assertEqual(
            [manuscript["id"]], [item["id"] for item in listed["result"]["items"]]
        )
        reply = await self.tool(
            reviewer, "task.reply", {"result": "accepted", "reason": "Looks fine"}
        )
        self.assertEqual("failed", reply["status"], reply)
        self.assertEqual("conflict", reply["error"]["code"])
        self.assertIn("重新送交", reply["error"]["message"])
        # The state layer repeats the check for a direct status write.
        direct = await self.tool(
            reviewer,
            "state.set_status",
            {"material": "tasks", "id": review["id"], "status": "accepted", "reason": "Looks fine"},
        )
        self.assertEqual("completed", direct["status"], direct)
        self.assertEqual("rejected", direct["result"]["status"], direct)
        self.assertEqual("conflict", direct["result"]["error"]["code"])
        await self.finish(reviewer)

        self.assertEqual("pending", self.record("tasks", review["id"])["status"])
        self.assertFalse(self.state.project_complete())

    async def test_assignee_may_advance_the_subject_version_inside_its_own_task(self):
        manuscript = await self.append_manuscript("Original draft")
        await self.finish(await self.begin("simplifier", "simplify_proof"))
        editor = await self.begin("simplifier", "rewrite_section")
        for text in ("Section 1", "Section 2", "Full draft"):
            updated = await self.tool(
                editor, "state.update", {**manuscript, "fields": {"text": text}}
            )
            self.assertEqual("committed", updated["result"]["status"], updated)
        self.assertEqual(
            4, self.state.store.record_revision("manuscript", manuscript["id"], "shared")
        )
        reply = await self.tool(
            editor, "task.reply", {"result": "submitted", "reason": "Done"}
        )
        self.assertEqual("committed", reply["result"]["status"], reply)
        await self.finish(editor)
        self.assertEqual(4, self.ticket("review_manuscript")["domain"]["subject_revision"])

    async def test_watcher_opens_one_ticket_per_condition_entry(self):
        first = await self.append_manuscript("Original draft")
        self.assertEqual(1, len(self.tickets()))
        self.assertEqual(first["id"], self.ticket("simplify_manuscript")["domain"]["subject"]["id"])

        # A continuing match, in place or through a replacement, opens nothing.
        await self.operator(
            "state.update", {**first, "fields": {"text": "Still a draft"}}
        )
        self.assertEqual(1, len(self.tickets()))
        replaced = await self.operator(
            "state.replace",
            {**first, "replacement": {"domain": {"text": "Replaced draft"}}},
        )
        self.assertEqual("committed", replaced["status"], replaced)
        current = {"material": "manuscript", "id": replaced["result"]["record_ids"][0]}
        self.assertEqual(1, len(self.tickets()))
        self.assertEqual([], [
            ticket for ticket in self.tickets()
            if ticket["domain"]["subject"]["id"] == current["id"]
        ])

        # Leaving the condition opens nothing; entering it again opens one ticket.
        await self.operator("state.set_status", {**current, "status": "archived"})
        self.assertEqual(1, len(self.tickets()))
        await self.operator("state.set_status", {**current, "status": "draft"})
        self.assertEqual(2, len(self.tickets()))
        reopened, = [
            ticket for ticket in self.tickets()
            if ticket["domain"]["subject"]["id"] == current["id"]
        ]
        self.assertEqual(current, reopened["domain"]["subject"])
        self.assertEqual(3, reopened["domain"]["subject_revision"])
        self.assertNotIn("parent", reopened["domain"])

        # A brand-new matching record counts as entering the condition.
        second = await self.append_manuscript("A second manuscript")
        self.assertEqual(3, len(self.tickets()))
        self.assertEqual(
            {first["id"], current["id"], second["id"]},
            {ticket["domain"]["subject"]["id"] for ticket in self.tickets()},
        )
        self.assertEqual(
            3, len({ticket["id"] for ticket in self.tickets()})
        )

    async def test_ticket_fields_and_outcomes_are_enforced_by_the_framework(self):
        manuscript = await self.append_manuscript("Original draft")
        for domain in (
            {"kind": "unknown_kind"},
            {"kind": "simplify_manuscript"},
            {"kind": "simplify_manuscript", "subject": {"material": "tasks", "id": "none"}},
        ):
            rejected = await self.operator(
                "state.append", {"material": "tasks", "entry": {"domain": domain}}
            )
            self.assertEqual("rejected", rejected["status"], rejected)
            self.assertEqual("invalid_record", rejected["error"]["code"], rejected)

        manual = await self.operator(
            "state.append",
            {
                "material": "tasks",
                "entry": {
                    "domain": {
                        "kind": "simplify_manuscript",
                        "subject": manuscript,
                        "subject_revision": 99,
                        "dispatch_mode": "passive_claim",
                        "max_claims": 7,
                        "summary": "Please simplify",
                    }
                },
            },
        )
        self.assertEqual("committed", manual["status"], manual)
        ticket = self.record("tasks", manual["result"]["record_ids"][0])
        self.assertEqual("pending", ticket["status"])
        self.assertEqual(
            {
                "kind": "simplify_manuscript",
                "subject": manuscript,
                "subject_revision": 1,
                "summary": "Please simplify",
                "dispatch_mode": "active_trigger",
            },
            ticket["domain"],
        )

        cross = await self.operator(
            "state.set_status", {"material": "tasks", "id": ticket["id"], "status": "accepted"}
        )
        self.assertEqual("rejected", cross["status"], cross)
        self.assertEqual("invalid_status", cross["error"]["code"], cross)
        edited = await self.operator(
            "state.update",
            {"material": "tasks", "id": ticket["id"], "fields": {"kind": "review_manuscript"}},
        )
        self.assertEqual("rejected", edited["status"], edited)
        self.assertEqual("invalid_record", edited["error"]["code"], edited)
        cancelled = await self.operator(
            "state.set_status",
            {"material": "tasks", "id": ticket["id"], "status": "cancelled", "reason": "Not needed"},
        )
        self.assertEqual("committed", cancelled["status"], cancelled)

        await self.finish(await self.begin("simplifier", "simplify_proof"))
        editor = await self.begin("simplifier", "rewrite_section")
        outside = await self.tool(editor, "task.reply", {"result": "accepted"})
        self.assertEqual("failed", outside["status"], outside)
        self.assertEqual("task_result", outside["error"]["code"], outside)
        await self.finish(editor)

    async def test_task_delegate_opens_a_framework_ticket(self):
        manuscript = await self.append_manuscript("Original draft")
        coordinator = await self.begin("coordinator")
        self.assertIsNone(coordinator.get("task_ref"))
        receipt = await self.tool(
            coordinator,
            "task.delegate",
            {
                "rule": "simplify_manuscript",
                "fields": {"subject": manuscript, "summary": "Simplify section 2"},
            },
        )
        self.assertEqual("completed", receipt["status"], receipt)
        self.assertEqual("committed", receipt["result"]["status"], receipt)
        ticket = self.record("tasks", receipt["result"]["result"]["record_ids"][0])
        self.assertEqual("pending", ticket["status"])
        self.assertEqual(
            {
                "kind": "simplify_manuscript",
                "subject": manuscript,
                "subject_revision": 1,
                "summary": "Simplify section 2",
                "dispatch_mode": "active_trigger",
            },
            ticket["domain"],
        )
        await self.finish(coordinator)

    async def test_trigger_input_and_prompt_explain_the_subject_scope(self):
        manuscript = await self.append_manuscript("Original draft", brief="Private author note")
        reading = await self.begin("simplifier", "simplify_proof")
        principal = self.principal(reading)
        value = self.state.trigger_input(self.binding(reading), principal)
        self.assertEqual(
            {
                "material": "manuscript",
                "id": manuscript["id"],
                "revision": 1,
                "current_revision": 1,
                "record": value["subject"]["record"],
            },
            value["subject"],
        )
        self.assertEqual(
            {"text": "Original draft", "brief": "Private author note"},
            value["subject"]["record"]["domain"],
        )
        self.assertNotIn("dispatch_mode", value["record"]["domain"])
        self.assertNotIn("max_claims", value["record"]["domain"])
        text = trigger_input_text(value, reading.get("instance_id"))
        self.assertIn("本工单针对的记录为", text)
        self.assertIn("Original draft", text)
        self.assertIn("工单钉住的所针对记录版本为 1", text)
        self.assertNotIn("触发编号", text)
        self.assertNotIn("名额序号", text)

        omitted = self.state.trigger_input(
            self.binding(reading), principal, include_record=False
        )
        self.assertIn("record_omitted", omitted)
        self.assertEqual(
            {"material": "manuscript", "id": manuscript["id"], "revision": 1},
            omitted["subject"],
        )

        materials, _ = session_access(
            self.state, principal, PROMPT_TOOLS, reading["task_ref"], self.binding(reading)
        )
        self.assertIn(
            "本次工单所针对的记录", [row[1] for row in materials["manuscript"]["rows"]]
        )
        preview, _ = session_access(
            self.state, principal, PROMPT_TOOLS, None, None, configuration_preview=True
        )
        self.assertIn(
            "本工单针对的记录", [row[1] for row in preview["manuscript"]["rows"]]
        )
        await self.finish(reading)

    async def test_unreadable_subject_stays_a_reference(self):
        manuscript = await self.append_manuscript("Original draft")
        opened = await self.operator(
            "state.append",
            {
                "material": "tasks",
                "entry": {"domain": {"kind": "blind_review", "subject": manuscript}},
            },
        )
        self.assertEqual("committed", opened["status"], opened)
        auditor = await self.begin("auditor")
        value = self.state.trigger_input(self.binding(auditor), self.principal(auditor))
        self.assertEqual(
            {
                "material": "manuscript",
                "id": manuscript["id"],
                "revision": 1,
                "unreadable": True,
            },
            value["subject"],
        )
        self.assertEqual("blind_review", value["record"]["domain"]["kind"])
        text = trigger_input_text(value, auditor.get("instance_id"))
        self.assertIn("你没有读取所针对记录的权限", text)
        await self.finish(auditor)

    async def test_passive_pool_ticket_is_listed_for_claiming(self):
        receipt = await self.operator(
            "state.append",
            {"material": "tasks", "entry": {"domain": {"kind": "proof_check", "summary": "Check lemma 3"}}},
        )
        self.assertEqual("committed", receipt["status"], receipt)
        ticket = self.record("tasks", receipt["result"]["record_ids"][0])
        self.assertEqual("pending", ticket["status"])
        self.assertEqual(
            {
                "kind": "proof_check",
                "summary": "Check lemma 3",
                "dispatch_mode": "passive_claim",
                "max_claims": 2,
            },
            ticket["domain"],
        )
        await self.runtime.reconcile()
        checker, = [i for i in self.runtime.list_instances() if i["role_id"] == "checker"]
        self.assertIsNone(checker.get("task_ref"))

        execution = await self.begin("checker")
        self.assertIsNone(execution.get("task_ref"))
        available = await self.tool(execution, "task.available", {})
        self.assertEqual("completed", available["status"], available)
        items = available["result"]["items"]
        self.assertEqual([ticket["id"]], [item["record_id"] for item in items])
        self.assertEqual("proof_check", items[0]["rule_id"])
        self.assertEqual("passive_claim", items[0]["requirements"]["dispatch_mode"])
        self.assertEqual(2, items[0]["requirements"]["max_claims"])

        claimed = await self.tool(execution, "task.claim", {"task_id": items[0]["task_id"]})
        self.assertEqual("completed", claimed["status"], claimed)
        self.assertEqual("committed", claimed["result"]["status"], claimed)
        await self.finish(execution)

        bound = await self.begin("checker")
        self.assertEqual({"material": "tasks", "id": ticket["id"]}, bound["task_ref"])
        reply = await self.tool(bound, "task.reply", {"result": "done", "reason": "Lemma 3 holds"})
        self.assertEqual("completed", reply["status"], reply)
        self.assertEqual("committed", reply["result"]["status"], reply)
        await self.finish(bound)
        self.assertEqual("done", self.record("tasks", ticket["id"])["status"])


def write_contract_project(root, model):
    """Author workflow tasks with input/output contracts and pinned references."""
    dump(
        root / "project.yaml",
        {
            "id": "workflow-contract",
            "name": "工单契约",
            "problem": "验证可扩展工单输入输出契约、版本钉住与数据交接。",
        },
    )
    dump(
        root / "agents.yaml",
        {
            "name": "工单契约",
            "executors": {"api": {"kind": "custom_api"}},
            "deployment": {
                "node_id": "node-a",
                "execution_source": "configured_executor",
                "instance_groups": {
                    "coordinating": {
                        "character": "coordinator",
                        "count": 1,
                        "model": model,
                        "executor": "api",
                    },
                    "processing": {
                        "character": "worker",
                        "max_concurrent": 1,
                        "model": model,
                        "executor": "api",
                    },
                    "reviewing": {
                        "character": "reviewer",
                        "max_concurrent": 1,
                        "model": model,
                        "executor": "api",
                    },
                },
            },
            "workflow": {
                "tasks": {
                    "intake": {
                        "assignee": "worker",
                        "subject": "manuscript",
                        "title": "处理稿件",
                        "description": "按指定重点处理稿件并提交结构化结果。",
                        "guide": "先核对原稿，再填写 output；不要省略不确定项。",
                        "outcomes": ["submitted"],
                        "input": {
                            "focus": {
                                "type": "string",
                                "required": True,
                                "description": "改写重点。",
                                "minLength": 1,
                            },
                            "remaining": {
                                "type": "integer",
                                "description": "剩余轮次。",
                                "minimum": 0,
                                "maximum": 10,
                            },
                            "source": {
                                "type": "record_ref",
                                "description": "固定来源记录。",
                                "pin": True,
                            },
                            "tags": {
                                "type": "array",
                                "items": "string",
                                "description": "标签。",
                                "uniqueItems": True,
                                "maxItems": 3,
                            },
                        },
                        "output": {
                            "summary": {
                                "type": "string",
                                "required": True,
                                "description": "交接摘要。",
                            },
                            "verdict": {
                                "type": "string",
                                "description": "处理结论。",
                                "enum": ["ok", "revise"],
                            },
                            "score": {
                                "type": "integer",
                                "description": "评分。",
                                "minimum": 0,
                                "maximum": 100,
                            },
                        },
                        "on_result": {
                            "submitted": {
                                "task": "review",
                                "map": {
                                    "focus": "output.summary",
                                    "remaining": "input.remaining",
                                    "conclusion": "result",
                                    "reason": "reason",
                                    "subject_ref": "subject",
                                    "parent_ref": "parent",
                                },
                            }
                        },
                    },
                    "review": {
                        "assignee": "reviewer",
                        "subject": "manuscript",
                        "outcomes": ["accepted", "revise"],
                        "input": {
                            "focus": {
                                "type": "string",
                                "required": True,
                                "description": "审核重点。",
                            },
                            "remaining": {
                                "type": "integer",
                                "description": "剩余轮次。",
                            },
                            "conclusion": {
                                "type": "string",
                                "description": "上一结论。",
                            },
                            "reason": {
                                "type": "string",
                                "description": "上一理由。",
                            },
                            "subject_ref": {
                                "type": "record_ref",
                                "description": "上一所针对记录。",
                                "pin": True,
                            },
                            "parent_ref": {
                                "type": "record_ref",
                                "description": "上一张工单。",
                            },
                        },
                    },
                    "pinned": {
                        "assignee": "worker",
                        "outcomes": ["done"],
                        "input": {
                            "source": {
                                "type": "record_ref",
                                "required": True,
                                "description": "钉住记录。",
                                "pin": True,
                            }
                        },
                    },
                    "plain": {
                        "assignee": "reviewer",
                        "outcomes": ["done"],
                    },
                    "scoped": {
                        "assignee": "reviewer",
                        "outcomes": ["done"],
                        "input": {
                            "target": {
                                "type": "record_ref",
                                "required": True,
                                "subject": True,
                                "description": "本任务的主目标记录。",
                            }
                        },
                    },
                }
            },
        },
    )
    dump(
        root / "characters/coordinator.yaml",
        {
            "name": "协调员",
            "project_concurrency_limit": 1,
            "tools": ["task.delegate"],
            "permissions": {
                "read": {"manuscript": {}, "tasks": {}},
                "write": {"tasks": {"actions": ["append", "set_status"]}},
            },
        },
    )
    dump(
        root / "characters/worker.yaml",
        {
            "name": "处理员",
            "project_concurrency_limit": 1,
            "tools": ["state.get", "state.update", "task.reply"],
            "permissions": {
                "read": {"manuscript": {}},
                "write": {"manuscript": {"actions": ["update"]}},
            },
        },
    )
    dump(
        root / "characters/reviewer.yaml",
        {
            "name": "审核员",
            "project_concurrency_limit": 1,
            "tools": ["state.get", "task.reply"],
            "permissions": {"read": {"manuscript": {"records": "subject"}}},
        },
    )
    dump(
        root / "states/manuscript.yaml",
        {
            "name": "论文稿件",
            "kind": "list",
            "initial_status": "draft",
            "status_values": ["draft", "archived"],
            "domain_fields": {
                "text": {"type": "string", "required": True, "description": "稿件全文。"}
            },
        },
    )
    for name in ("coordinator.md", "worker.md", "reviewer.md"):
        (root / "prompts").mkdir(exist_ok=True)
        (root / "prompts" / name).write_text("提示词 " + name, encoding="utf-8")


class WorkflowContractRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name) / "project"
        write_contract_project(project, CAPS["model"])
        self.node = await Node(project, auto_drive=False).start()
        self.addAsyncCleanup(self.node.close)
        self.runtime = self.node.runtime
        self.state = self.node.state
        self.calls = 0

    def active(self, role):
        return [
            item
            for item in self.runtime.list_instances()
            if item["role_id"] == role and item["status"] != "closed"
        ]

    async def tool(self, execution, name, arguments):
        key = execution["execution_id"]
        self.calls += 1
        return await self.runtime.tools.invoke(
            name,
            arguments,
            self.runtime.execution_principal(key),
            f"{key}:{name}:{self.calls}",
            toolset=self.runtime.execution_toolset(key),
        )

    async def operator(self, tool, arguments):
        return await self.state.call(tool, arguments, self.node.operator())

    async def begin(self, role):
        await self.runtime.reconcile()
        instance, = self.active(role)
        execution = await self.runtime.prepare_execution(
            instance["instance_id"], capabilities=CAPS
        )
        self.assertIsNone(execution.get("step_id"))
        self.assertTrue(
            (
                await self.runtime.report_execution(
                    execution["execution_id"], {"kind": "starting", "report_seq": 0}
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

    def record(self, material, record_id):
        return self.state.store.get_record(material, record_id)

    def tickets(self, kind=None):
        rows = self.state.store.list_records("tasks")
        if kind is not None:
            rows = [row for row in rows if row["domain"]["kind"] == kind]
        return rows

    async def append_manuscript(self, text):
        receipt = await self.operator(
            "state.append",
            {"material": "manuscript", "entry": {"domain": {"text": text}}},
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return {"material": "manuscript", "id": receipt["result"]["record_ids"][0]}

    async def test_task_delegate_validates_input_and_pins_references(self):
        manuscript = await self.append_manuscript("Original draft")
        coordinator = await self.begin("coordinator")
        for fields in (
            {"subject": manuscript, "input": {"source": manuscript}},
            {"subject": manuscript, "input": {"focus": "proof", "source": manuscript, "ghost": 1}},
            {"subject": manuscript, "input": {"focus": 3, "source": manuscript}},
            {
                "subject": manuscript,
                "input": {
                    "focus": "proof",
                    "source": manuscript,
                    "tags": ["a", "a"],
                },
            },
        ):
            receipt = await self.tool(
                coordinator, "task.delegate", {"rule": "intake", "fields": fields}
            )
            self.assertEqual("completed", receipt["status"], receipt)
            self.assertEqual("rejected", receipt["result"]["status"], receipt)
            self.assertEqual("invalid_record", receipt["result"]["error"]["code"], receipt)

        receipt = await self.tool(
            coordinator,
            "task.delegate",
            {
                "rule": "intake",
                "fields": {
                    "subject": manuscript,
                    "input": {
                        "focus": "proof",
                        "remaining": 2,
                        "source": manuscript,
                        "tags": ["a", "b"],
                    },
                },
            },
        )
        self.assertEqual("completed", receipt["status"], receipt)
        self.assertEqual("committed", receipt["result"]["status"], receipt)
        ticket_id = receipt["result"]["result"]["record_ids"][0]
        ticket = self.record("tasks", ticket_id)
        self.assertEqual(
            {
                "focus": "proof",
                "remaining": 2,
                "source": manuscript,
                "tags": ["a", "b"],
            },
            ticket["domain"]["input"],
        )
        self.assertEqual(
            {
                "source": {
                    "material": "manuscript",
                    "id": manuscript["id"],
                    "revision": 1,
                }
            },
            ticket["domain"]["pins"],
        )
        self.assertNotIn("output", ticket["domain"])

        for field, value in (
            ("input", {"focus": "changed"}),
            ("output", {"summary": "forged"}),
            ("pins", {}),
        ):
            edited = await self.operator(
                "state.update",
                {"material": "tasks", "id": ticket_id, "fields": {field: value}},
            )
            self.assertEqual("rejected", edited["status"], edited)
            self.assertEqual("invalid_record", edited["error"]["code"], edited)

        forged = await self.operator(
            "state.append",
            {
                "material": "tasks",
                "entry": {
                    "domain": {
                        "kind": "intake",
                        "subject": manuscript,
                        "input": {"focus": "proof", "source": manuscript},
                        "output": {"summary": "forged"},
                    }
                },
            },
        )
        self.assertEqual("rejected", forged["status"], forged)
        self.assertEqual("invalid_record", forged["error"]["code"], forged)

        plain = await self.operator(
            "state.append",
            {
                "material": "tasks",
                "entry": {"domain": {"kind": "plain", "input": {"focus": "x"}}},
            },
        )
        self.assertEqual("rejected", plain["status"], plain)
        self.assertEqual("invalid_record", plain["error"]["code"], plain)
        await self.finish(coordinator)

    async def test_task_reply_writes_output_and_routes_mapped_input(self):
        manuscript = await self.append_manuscript("Original draft")
        coordinator = await self.begin("coordinator")
        delegated = await self.tool(
            coordinator,
            "task.delegate",
            {
                "rule": "intake",
                "fields": {
                    "subject": manuscript,
                    "input": {
                        "focus": "proof",
                        "remaining": 2,
                        "source": manuscript,
                    },
                },
            },
        )
        self.assertEqual("committed", delegated["result"]["status"], delegated)
        ticket_id = delegated["result"]["result"]["record_ids"][0]
        await self.finish(coordinator)

        worker = await self.begin("worker")
        self.assertEqual({"material": "tasks", "id": ticket_id}, worker["task_ref"])

        for arguments in (
            {"result": "submitted", "reason": "Missing output"},
            {
                "result": "submitted",
                "output": {"summary": "Ready", "ghost": 1},
            },
            {"result": "submitted", "output": {"summary": 42}},
            {"result": "submitted", "output": {"verdict": "ok"}},
            {"result": "submitted", "output": {"summary": "Ready", "verdict": "maybe"}},
        ):
            reply = await self.tool(worker, "task.reply", arguments)
            self.assertEqual("completed", reply["status"], reply)
            self.assertEqual("rejected", reply["result"]["status"], reply)
            self.assertEqual("invalid_record", reply["result"]["error"]["code"], reply)
            ticket = self.record("tasks", ticket_id)
            self.assertEqual("pending", ticket["status"])
            self.assertNotIn("output", ticket["domain"])
            self.assertNotIn("status_note", ticket)

        output = {"summary": "Ready for review", "verdict": "ok", "score": 9}
        reply = await self.tool(
            worker,
            "task.reply",
            {"result": "submitted", "reason": "Done", "output": output},
        )
        self.assertEqual("completed", reply["status"], reply)
        self.assertEqual("committed", reply["result"]["status"], reply)
        stored = self.record("tasks", ticket_id)
        self.assertEqual("submitted", stored["status"])
        self.assertEqual(output, stored["domain"]["output"])
        self.assertEqual("Done", stored["status_note"]["reason"])

        opened = [row for row in self.tickets() if row["id"] != ticket_id]
        self.assertEqual(1, len(opened), opened)
        review = opened[0]
        self.assertEqual("review", review["domain"]["kind"])
        self.assertEqual("pending", review["status"])
        self.assertEqual(
            {
                "focus": "Ready for review",
                "remaining": 2,
                "conclusion": "submitted",
                "reason": "Done",
                "subject_ref": manuscript,
                "parent_ref": {"material": "tasks", "id": ticket_id},
            },
            review["domain"]["input"],
        )
        self.assertEqual(
            {
                "subject_ref": {
                    "material": "manuscript",
                    "id": manuscript["id"],
                    "revision": 1,
                }
            },
            review["domain"]["pins"],
        )
        self.assertEqual(manuscript, review["domain"]["subject"])
        self.assertEqual(1, review["domain"]["subject_revision"])
        self.assertEqual("Done", review["domain"]["summary"])
        self.assertEqual(
            {"material": "tasks", "id": ticket_id}, review["domain"]["parent"]
        )
        await self.finish(worker)

    async def test_pinned_reference_conflict_and_same_execution_update(self):
        manuscript = await self.append_manuscript("Original draft")
        receipt = await self.operator(
            "state.append",
            {
                "material": "tasks",
                "entry": {
                    "domain": {"kind": "pinned", "input": {"source": manuscript}}
                },
            },
        )
        self.assertEqual("committed", receipt["status"], receipt)
        ticket_id = receipt["result"]["record_ids"][0]
        self.assertEqual(
            {
                "source": {
                    "material": "manuscript",
                    "id": manuscript["id"],
                    "revision": 1,
                }
            },
            self.record("tasks", ticket_id)["domain"]["pins"],
        )

        moved = await self.operator(
            "state.update",
            {**manuscript, "fields": {"text": "Changed by someone else"}},
        )
        self.assertEqual("committed", moved["status"], moved)
        worker = await self.begin("worker")
        self.assertEqual({"material": "tasks", "id": ticket_id}, worker["task_ref"])
        reply = await self.tool(worker, "task.reply", {"result": "done", "reason": "checked"})
        self.assertEqual("failed", reply["status"], reply)
        self.assertEqual("conflict", reply["error"]["code"], reply)
        self.assertEqual("pending", self.record("tasks", ticket_id)["status"])
        await self.finish(worker)

    async def test_pin_check_allows_update_written_by_same_execution(self):
        manuscript = await self.append_manuscript("Original draft")
        receipt = await self.operator(
            "state.append",
            {
                "material": "tasks",
                "entry": {
                    "domain": {"kind": "pinned", "input": {"source": manuscript}}
                },
            },
        )
        self.assertEqual("committed", receipt["status"], receipt)
        ticket_id = receipt["result"]["record_ids"][0]
        worker = await self.begin("worker")
        updated = await self.tool(
            worker,
            "state.update",
            {**manuscript, "fields": {"text": "Updated by the same execution"}},
        )
        self.assertEqual("completed", updated["status"], updated)
        self.assertEqual("committed", updated["result"]["status"], updated)
        reply = await self.tool(worker, "task.reply", {"result": "done", "reason": "checked"})
        self.assertEqual("completed", reply["status"], reply)
        self.assertEqual("committed", reply["result"]["status"], reply)
        self.assertEqual("done", self.record("tasks", ticket_id)["status"])
        await self.finish(worker)

    async def test_trigger_input_injects_sanitized_contract_and_user_guide(self):
        manuscript = await self.append_manuscript("Original draft")
        coordinator = await self.begin("coordinator")
        delegated = await self.tool(
            coordinator,
            "task.delegate",
            {
                "rule": "intake",
                "fields": {
                    "subject": manuscript,
                    "input": {
                        "focus": "proof",
                        "source": manuscript,
                    },
                },
            },
        )
        self.assertEqual("committed", delegated["result"]["status"], delegated)
        await self.finish(coordinator)

        worker = await self.begin("worker")
        binding = self.state._control()["executions"][worker["execution_id"]]["trigger"]
        value = self.state.trigger_input(
            binding, self.runtime.execution_principal(worker["execution_id"])
        )
        contract = value["contract"]
        self.assertEqual("处理稿件", contract["title"])
        self.assertEqual("按指定重点处理稿件并提交结构化结果。", contract["description"])
        self.assertEqual(
            "先核对原稿，再填写 output；不要省略不确定项。", contract["guide"]
        )
        self.assertEqual(
            [
                {
                    "name": "summary",
                    "type": "string",
                    "required": True,
                    "description": "交接摘要。",
                },
                {
                    "name": "verdict",
                    "type": "string",
                    "required": False,
                    "description": "处理结论。",
                    "enum": ["ok", "revise"],
                },
                {
                    "name": "score",
                    "type": "integer",
                    "required": False,
                    "description": "评分。",
                },
            ],
            contract["output"],
        )
        for hidden in (
            "assignee",
            "on_result",
            "dispatch_mode",
            "max_claims",
            "claim",
            "input",
        ):
            self.assertNotIn(hidden, contract)

        text = trigger_input_text(value, worker.get("instance_id"))
        self.assertIn("### 任务契约", text)
        self.assertIn("任务类型：处理稿件", text)
        self.assertIn("#### 输出契约", text)
        self.assertIn("- summary（string，必填）：交接摘要。", text)
        self.assertIn(
            "- verdict（string，可选；可选值：ok、revise）：处理结论。", text
        )
        self.assertIn("#### 用户 Guide", text)
        self.assertIn("先核对原稿，再填写 output；不要省略不确定项。", text)
        for hidden in ("dispatch_mode", "max_claims", "assignee", "on_result"):
            self.assertNotIn(hidden, text)
        await self.finish(worker)

    async def test_input_subject_replaces_top_level_subject_and_keeps_scoped_pin(self):
        manuscript = await self.append_manuscript("Original draft")
        coordinator = await self.begin("coordinator")
        delegated = await self.tool(
            coordinator,
            "task.delegate",
            {
                "rule": "scoped",
                "fields": {"input": {"target": manuscript}},
            },
        )
        self.assertEqual("committed", delegated["result"]["status"], delegated)
        ticket_id = delegated["result"]["result"]["record_ids"][0]
        await self.finish(coordinator)

        ticket = self.record("tasks", ticket_id)
        self.assertEqual(manuscript, ticket["domain"]["subject"])
        self.assertEqual(1, ticket["domain"]["subject_revision"])
        self.assertEqual({"target": manuscript}, ticket["domain"]["input"])
        self.assertNotIn("pins", ticket["domain"])

        reviewer = await self.begin("reviewer")
        self.assertEqual({"material": "tasks", "id": ticket_id}, reviewer["task_ref"])
        allowed = await self.tool(
            reviewer, "state.get", {"material": "manuscript", "id": manuscript["id"]}
        )
        self.assertEqual("completed", allowed["status"], allowed)
        other = await self.append_manuscript("A different manuscript")
        denied = await self.tool(
            reviewer, "state.get", {"material": "manuscript", "id": other["id"]}
        )
        self.assertEqual("failed", denied["status"], denied)
        self.assertEqual("not_found_or_not_visible", denied["error"]["code"], denied)

        moved = await self.operator(
            "state.update",
            {**manuscript, "fields": {"text": "Changed by someone else"}},
        )
        self.assertEqual("committed", moved["status"], moved)
        reply = await self.tool(reviewer, "task.reply", {"result": "done"})
        self.assertEqual("failed", reply["status"], reply)
        self.assertEqual("conflict", reply["error"]["code"], reply)
        self.assertEqual("pending", self.record("tasks", ticket_id)["status"])
        await self.finish(reviewer)

    async def test_output_is_rejected_for_non_workflow_or_unbound_callers(self):
        manuscript = await self.append_manuscript("Original draft")
        direct = await self.operator(
            "state.set_status",
            {
                **manuscript,
                "status": "archived",
                "reason": "archive",
                "output": {"summary": "not allowed"},
            },
        )
        self.assertEqual("rejected", direct["status"], direct)
        self.assertEqual("invalid_arguments", direct["error"]["code"], direct)

        receipt = await self.operator(
            "state.append",
            {
                "material": "tasks",
                "entry": {
                    "domain": {
                        "kind": "intake",
                        "subject": manuscript,
                        "input": {"focus": "proof", "source": manuscript},
                    }
                },
            },
        )
        self.assertEqual("committed", receipt["status"], receipt)
        ticket_id = receipt["result"]["record_ids"][0]
        unbound = await self.operator(
            "state.set_status",
            {
                "material": "tasks",
                "id": ticket_id,
                "status": "submitted",
                "output": {"summary": "not allowed"},
            },
        )
        self.assertEqual("rejected", unbound["status"], unbound)
        self.assertEqual("invalid_arguments", unbound["error"]["code"], unbound)
        self.assertEqual("pending", self.record("tasks", ticket_id)["status"])


if __name__ == "__main__":
    unittest.main()
