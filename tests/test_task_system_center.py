"""HTTP and projection tests for the flat task-contract Task Center branch."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

import httpx
import yaml

from cordate.app import Node
from cordate.models import Principal
from cordate.scaffold import initialize_project
from cordate.task_center import (
    _build_contract_task_view,
    encode_task_id,
    task_center_detail,
)
from cordate.web.instances import _task_preview
from cordate.web.server import create_app


URL = "http://127.0.0.1:8765"


def task_contract():
    return {
        "material": "task_items",
        "types": {
            "research": {
                "title": "研究任务",
                "description": "执行一项研究并提交结论。",
                "guide": "先核对输入，再提交阶段结果。",
                "assignee": "researcher",
                "dispatch": "assigned",
                "preemptible": False,
                "initial_priority": "P2",
                "create_roles": ["researcher"],
                "input": {
                    "question": {
                        "type": "string",
                        "required": True,
                        "description": "研究问题",
                    }
                },
                "stages": {
                    "draft": {
                        "title": "起草",
                        "description": "形成初稿。",
                        "guide": "第一阶段。",
                        "assignee": "researcher",
                        "dispatch": "assigned",
                        "preemptible": False,
                        "priority": "P2",
                        "result": {
                            "summary": {
                                "type": "string",
                                "required": True,
                                "description": "阶段摘要",
                            }
                        },
                        "outcomes": {
                            "submit": {"next": "review"},
                            "pause": {"wait": "等待作者回复"},
                        },
                    },
                    "review": {
                        "title": "审核",
                        "description": "审核初稿并给出结论。",
                        "assignee": "reviewer",
                        "dispatch": "claimed",
                        "preemptible": True,
                        "result": {
                            "verdict": {
                                "type": "string",
                                "enum": ["accept", "revise"],
                                "required": True,
                                "description": "审核结论",
                            },
                            "score": {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": 10,
                                "required": False,
                                "description": "评分",
                            },
                        },
                        "outcomes": {
                            "accept": {
                                "complete": "accepted",
                                "priority": "P1",
                                "require_evidence": True,
                                "evidence_must_be_written": True,
                                "require_reason": True,
                            },
                            "revise": {"next": "draft"},
                            "pause": {"wait": True},
                            "handoff": {
                                "transfer": {
                                    "role": "researcher",
                                    "dispatch": "assigned",
                                    "stage": "draft",
                                }
                            },
                        },
                    },
                },
            }
        },
    }


class TaskSystemCenterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        initialize_project(
            self.root, template="blank", node_id="node-a", model="fixture"
        )
        self.node = await Node(
            self.root,
            auto_drive=False,
            mcp_endpoint=URL + "/mcp",
        ).start()
        self.addAsyncCleanup(self.node.close)

        secrets = {
            "name": "秘密材料",
            "kind": "list",
            "scope": "shared",
            "initial_status": "pending",
            "status_values": ["pending"],
            "domain_fields": {
                "title": {"type": "string", "description": "标题"},
                "body": {"type": "string", "description": "正文"},
            },
        }
        agents = self.node.config.source_document("agents.yaml")
        agents["tasks"] = task_contract()
        reviewer = self.node.config.source_document("characters/researcher.yaml")
        reviewer["name"] = "审核员"
        await self.node.edit_config(
            {
                "agents.yaml": yaml.safe_dump(
                    agents, allow_unicode=True, sort_keys=False
                ),
                "characters/reviewer.yaml": yaml.safe_dump(
                    reviewer, allow_unicode=True, sort_keys=False
                ),
                "prompts/reviewer.md": "Review tasks.\n",
                "states/secrets.yaml": yaml.safe_dump(
                    secrets, allow_unicode=True, sort_keys=False
                ),
            },
            self.node.config.version,
        )

        self.app = create_app(self.node, manage_lifecycle=False)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=URL
        )
        self.addAsyncCleanup(self.client.aclose)
        self.operator = {
            "Authorization": "Bearer "
            + self.node.auth.token_file.read_text().strip()
        }

    async def append(self, material, domain):
        response = await self.client.post(
            "/api/state/append",
            headers=self.operator,
            json={
                "material": material,
                "entry": {"record_type": "item", "domain": domain},
            },
        )
        self.assertEqual(200, response.status_code, response.text)
        return response.json()["result"]["record_ids"][0]

    async def create_task(self, *, kind="research", input_value=None, priority=None):
        args = {
            "material": "task_items",
            "kind": kind,
            "input": input_value if input_value is not None else {"question": "task"},
        }
        if priority is not None:
            args["priority"] = priority
        receipt = await self.node.state.call(
            "state.task_create", args, self.node.operator()
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return receipt["result"]["record_ids"][0]

    def patch_task(self, record_id, *, status=None, domain=None):
        record = self.node.store.get_record("task_items", record_id)
        self.assertIsInstance(record, dict)
        if status is not None:
            record["status"] = status
        if domain:
            record["domain"].update(domain)
        self.node.store.put_record("task_items", "shared", record)
        return self.node.store.get_record("task_items", record_id)

    async def set_status(self, material, record_id, status, reason=""):
        response = await self.client.post(
            "/api/state/set_status",
            headers=self.operator,
            json={
                "material": material,
                "id": record_id,
                "status": status,
                "reason": reason,
            },
        )
        self.assertEqual(200, response.status_code, response.text)

    def principal_reading(self, materials, *, fields=None):
        read = {}
        for material in materials:
            grant = {"records": "all"}
            if fields is not None:
                grant["fields"] = list(fields)
            read[material] = grant
        return Principal(
            self.node.config.project_id,
            self.node.config.node_id,
            "",
            kind="user",
            subject_id="task-reader",
            permission_layers=({"read": read},),
        )

    async def test_contract_tasks_without_events_projection_filters_and_detail(self):
        target = await self.create_task(priority="P3")
        alpha = await self.create_task(input_value={"question": "证明引理 A"})
        self.patch_task(
            alpha,
            domain={
                "stage": "review",
                "stage_attempt": 2,
                "priority": "P1",
                "priority_history": [
                    {
                        "from": "P2",
                        "to": "P1",
                        "reason": "作者要求优先处理",
                        "at": "2026-01-01T01:00:00Z",
                    },
                    {
                        "from": "P3",
                        "to": "P2",
                        "reason": "初始上调",
                        "at": "2026-01-01T00:00:00Z",
                    },
                ],
                "assignee": "reviewer",
                "dispatch": "claimed",
                "preemptible": True,
                "stage_results": [
                    {
                        "stage": "review",
                        "attempt": 1,
                        "outcome": "accept",
                        "result": {"verdict": "accept", "score": 8},
                        "reason": "审核完成",
                        "evidence_refs": [],
                        "at": "2026-01-01T03:00:00Z",
                        "actor": {"role_id": "reviewer", "instance_id": "inst-r1"},
                        "transition": {"action": "next_stage", "to": "review"},
                    },
                    {
                        "stage": "draft",
                        "attempt": 1,
                        "outcome": "submit",
                        "result": {"summary": "第一版摘要"},
                        "reason": "已提交",
                        "evidence_refs": [],
                        "at": "2026-01-01T02:00:00Z",
                        "actor": {"role_id": "researcher", "instance_id": "inst-a1"},
                        "transition": {"action": "next_stage", "to": "review"},
                    },
                ],
            },
        )
        failed = await self.create_task(priority="P0")
        self.patch_task(failed, status="failed")

        page_response = await self.client.get(
            "/api/workbench/tasks", headers=self.operator
        )
        self.assertEqual(200, page_response.status_code, page_response.text)
        page = page_response.json()
        by_record = {item["source"]["record_id"]: item for item in page["items"]}
        self.assertIn(alpha, by_record)
        self.assertIn("task_contract", page)
        self.assertNotIn("workflow", page)
        self.assertEqual("task_items", page["task_contract"]["material"])
        self.assertEqual(
            ["research"],
            [item["id"] for item in page["task_contract"]["types"]],
        )
        self.assertEqual(
            ["P0", "P1", "P2", "P3"],
            [item["id"] for item in page["task_contract"]["priorities"]],
        )

        item = by_record[alpha]
        self.assertEqual("task_contract", item["projection"])
        self.assertEqual("research", item["type_id"])
        self.assertEqual("研究任务", item["type_title"])
        self.assertEqual("pending", item["lifecycle_status"])
        self.assertEqual("pending", item["lifecycle_status_raw"])
        self.assertEqual("pending", item["normalized_status"])
        self.assertEqual("lifecycle_pending", item["status_reason_code"])
        self.assertEqual("P1", item["priority"])
        self.assertEqual(1, item["priority_rank"])
        self.assertEqual(
            {"id": "review", "title": "审核", "index": 2, "total": 2},
            item["stage"],
        )
        self.assertIsNone(item["outcome"])
        self.assertEqual(
            "claimed",
            item["dispatch"]["mode"],
        )
        self.assertEqual(
            "claimable",
            item["dispatch"]["claim_state"],
        )
        self.assertEqual(
            {"role_id": "reviewer", "role_label": "reviewer", "instance_id": None},
            item["assignee"],
        )
        self.assertEqual(2, item["stage_results_count"])
        self.assertEqual(0, item["evidence_refs_count"])
        self.assertEqual([], item["actions"])
        self.assertNotIn("stage_results", item)
        self.assertNotIn("task_type", item)
        self.assertNotIn("evidence_refs", item)
        self.assertNotIn("workflow", item)
        self.assertNotIn("workflow_chain", item)
        preview = _task_preview(
            self.node,
            {"material": "task_items", "id": alpha},
            operator=True,
            cache={},
        )
        self.assertEqual("research", preview["task_kind"])
        self.assertIn("研究任务", preview["task_title"])

        detail_response = await self.client.get(
            "/api/workbench/tasks/" + item["task_id"], headers=self.operator
        )
        self.assertEqual(200, detail_response.status_code, detail_response.text)
        detail = detail_response.json()
        self.assertEqual("task_contract", detail["projection"])
        self.assertEqual("研究任务", detail["type_title"])
        self.assertEqual("研究任务", detail["task_type"]["title"])
        self.assertEqual(
            ["draft", "review"],
            [stage["id"] for stage in detail["task_type"]["stages"]],
        )
        self.assertEqual(
            ["submit", "pause", "accept", "revise", "handoff"],
            detail["task_type"]["outcomes"],
        )
        stage = detail["stage"]
        self.assertEqual("review", stage["id"])
        self.assertEqual("审核", stage["title"])
        self.assertEqual(2, stage["index"])
        self.assertEqual(2, stage["total"])
        self.assertEqual(2, stage["attempt"])
        self.assertEqual("审核初稿并给出结论。", stage["description"])
        self.assertEqual(
            [
                {
                    "name": "verdict",
                    "type": "string",
                    "enum": ["accept", "revise"],
                    "required": True,
                    "description": "审核结论",
                },
                {
                    "name": "score",
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 10,
                    "required": False,
                    "description": "评分",
                },
            ],
            stage["result_schema"],
        )
        routes = {route["on"]: route for route in stage["routes"]}
        self.assertEqual("finish", routes["accept"]["action"])
        self.assertEqual("accepted", routes["accept"]["to_outcome"])
        self.assertEqual("P1", routes["accept"]["priority"])
        self.assertTrue(routes["accept"]["require_evidence"])
        self.assertTrue(routes["accept"]["evidence_must_be_written"])
        self.assertTrue(routes["accept"]["require_reason"])
        self.assertEqual("return", routes["revise"]["action"])
        self.assertEqual("draft", routes["revise"]["to_stage"])
        self.assertEqual("wait", routes["pause"]["action"])
        self.assertEqual("transfer", routes["handoff"]["action"])
        self.assertEqual("researcher", routes["handoff"]["to_assignee"])
        self.assertEqual("draft", routes["handoff"]["to_stage"])

        # Stage results arrive ascending by timestamp even if stored out of order.
        self.assertEqual(["draft", "review"], [entry["stage"] for entry in detail["stage_results"]])
        first = detail["stage_results"][0]
        self.assertEqual("第一版摘要", first["result"]["summary"])
        self.assertEqual("researcher", first["actor"]["role_id"])
        self.assertEqual("next_stage", first["transition"]["action"])
        self.assertEqual([], first["evidence_refs"])
        # Priority history is preserved in record order with only contract fields.
        self.assertEqual(
            [
                {
                    "from": "P2",
                    "to": "P1",
                    "reason": "作者要求优先处理",
                    "at": "2026-01-01T01:00:00Z",
                },
                {
                    "from": "P3",
                    "to": "P2",
                    "reason": "初始上调",
                    "at": "2026-01-01T00:00:00Z",
                },
            ],
            detail["priority_history"],
        )
        self.assertEqual({"question": "证明引理 A"}, detail["input"])
        self.assertIsNone(detail["waiting_reason"])
        self.assertIsNone(detail["claim"])
        self.assertEqual([], detail["executions"])
        self.assertIsNone(detail["transfer"])
        self.assertEqual(
            "claimed",
            detail["dispatch"]["mode"],
        )
        self.assertNotIn("workflow", detail)
        self.assertNotIn("workflow_chain", detail)

        # New filters and facets are additive; old filters remain unchanged.
        filtered = (
            await self.client.get(
                "/api/workbench/tasks",
                headers=self.operator,
                params={"priority": "p1", "stage": "review", "task_type": "research"},
            )
        ).json()
        self.assertEqual([alpha], [item["source"]["record_id"] for item in filtered["items"]])
        self.assertEqual(1, filtered["summary"]["total"])
        self.assertEqual(1, filtered["summary"]["by_status"]["pending"])
        self.assertEqual(
            [{"id": "research", "label": "研究任务"}],
            filtered["facets"]["task_types"],
        )
        self.assertEqual(
            [
                {"id": "draft", "label": "起草"},
                {"id": "review", "label": "审核"},
            ],
            filtered["facets"]["stages"],
        )
        self.assertEqual(
            [
                {"id": "P0", "label": "P0"},
                {"id": "P1", "label": "P1"},
                {"id": "P3", "label": "P3"},
            ],
            filtered["facets"]["priorities"],
        )

        none = (
            await self.client.get(
                "/api/workbench/tasks",
                headers=self.operator,
                params={"priority": "P3"},
            )
        ).json()
        self.assertEqual([target], [item["source"]["record_id"] for item in none["items"]])
        failed_page = (
            await self.client.get(
                "/api/workbench/tasks",
                headers=self.operator,
                params={"status": "needs_attention"},
            )
        ).json()
        self.assertEqual(3, failed_page["summary"]["total"])
        self.assertEqual(1, len(failed_page["items"]))
        self.assertEqual(
            "failed",
            failed_page["items"][0]["lifecycle_status"],
        )
        self.assertEqual(
            "needs_attention",
            failed_page["items"][0]["normalized_status"],
        )

        first_page = (
            await self.client.get(
                "/api/workbench/tasks",
                headers=self.operator,
                params={"limit": 1},
            )
        ).json()
        self.assertIsInstance(first_page["next_cursor"], str)
        bad_cursor = await self.client.get(
            "/api/workbench/tasks",
            headers=self.operator,
            params={
                "limit": 1,
                "priority": "P1",
                "cursor": first_page["next_cursor"],
            },
        )
        self.assertEqual(400, bad_cursor.status_code, bad_cursor.text)
        self.assertEqual("invalid_cursor", bad_cursor.json()["error"]["code"])

    async def test_lifecycle_mapping_and_claim_execution_derivation(self):
        records = {}
        for status in ("waiting", "suspended", "completed", "failed", "cancelled"):
            record_id = await self.create_task()
            self.patch_task(record_id, status=status)
            records[status] = record_id
        pending_id = await self.create_task()
        records["pending"] = pending_id

        page = (
            await self.client.get(
                "/api/workbench/tasks",
                headers=self.operator,
                params={"task_type": "research"},
            )
        ).json()
        by_record = {item["source"]["record_id"]: item for item in page["items"]}
        expected = {
            "pending": ("pending", "pending"),
            "waiting": ("waiting", "waiting"),
            "suspended": ("suspended", "waiting"),
            "completed": ("completed", "completed"),
            "failed": ("failed", "needs_attention"),
            "cancelled": ("cancelled", "cancelled"),
        }
        for status, (lifecycle, normalized) in expected.items():
            item = by_record[records[status]]
            self.assertEqual(lifecycle, item["lifecycle_status"], status)
            self.assertEqual(status, item["lifecycle_status_raw"], status)
            self.assertEqual(normalized, item["normalized_status"], status)

        raw_record = self.node.store.get_record("task_items", pending_id)
        config = self.node.state.config

        def build(claims=(), executions=(), local=None):
            view, analysis = _build_contract_task_view(
                config=config,
                material="task_items",
                record_id=pending_id,
                raw_record=raw_record,
                visible_record=raw_record,
                events=[],
                claims=list(claims),
                executions=list(executions),
                instances=[],
                local_executions=local,
                driver_blocks=set(),
                state=self.node.state,
                operator=True,
                acl=None,
                subject_cache={},
                include_detail=True,
            )
            return view, analysis

        claimed_view, claimed_analysis = build(
            claims=[(
                "slot-1",
                {
                    "claim_id": "c-1",
                    "instance_id": "inst-1",
                    "node_id": "node-a",
                    "role_id": "researcher",
                    "claimed_at": "2026-01-01T04:00:00Z",
                    "mode": "passive_claim",
                },
            )]
        )
        self.assertEqual("claimed", claimed_view["lifecycle_status"])
        self.assertEqual("active", claimed_view["normalized_status"])
        self.assertEqual("active", claimed_analysis["normalized"])
        self.assertEqual("claim_active", claimed_view["status_reason_code"])
        self.assertEqual("claimed", claimed_view["dispatch"]["claim_state"])
        self.assertEqual(
            "c-1",
            claimed_view["claim"]["claim_id"],
        )
        self.assertEqual("researcher", claimed_view["assignee"]["role_id"])
        self.assertEqual(1, claimed_view["assignments_count"])

        active_view, active_analysis = build(
            executions=[(
                "exec-1",
                {
                    "execution_id": "exec-1",
                    "instance_id": "inst-2",
                    "role_id": "researcher",
                    "finished": False,
                    "fenced": False,
                },
            )]
        )
        self.assertEqual("active", active_view["lifecycle_status"])
        self.assertEqual("active", active_view["normalized_status"])
        self.assertEqual("execution_active", active_view["status_reason_code"])
        self.assertEqual(1, active_view["active_executions"])
        self.assertEqual("execution_active", active_analysis["reason_code"])

        local_view, _analysis = build(
            executions=[("exec-2", {"execution_id": "exec-2", "role_id": "researcher"})],
            local={"exec-2": {"status": "running"}},
        )
        self.assertEqual("active", local_view["lifecycle_status"])
        self.assertEqual(1, local_view["active_executions"])

        # Terminal record status wins over stale live claim/execution evidence.
        completed_id = records["completed"]
        completed_raw = self.node.store.get_record("task_items", completed_id)
        terminal_view, _ = _build_contract_task_view(
            config=config,
            material="task_items",
            record_id=completed_id,
            raw_record=completed_raw,
            visible_record=completed_raw,
            events=[],
            claims=[("slot-1", {"claim_id": "c-2", "role_id": "researcher"})],
            executions=[("exec-3", {"finished": False, "role_id": "researcher"})],
            instances=[],
            local_executions=None,
            driver_blocks=set(),
            state=self.node.state,
            operator=True,
            acl=None,
            subject_cache={},
            include_detail=False,
        )
        self.assertEqual("completed", terminal_view["lifecycle_status"])
        self.assertEqual("completed", terminal_view["normalized_status"])

        # The normalized core transition shape (`{"transfer": {...}}`) is
        # projected as transfer metadata without inventing a task-tree link.
        transfer_record = copy.deepcopy(raw_record)
        transfer_record["domain"]["stage_results"] = [
            {
                "stage": "review",
                "attempt": 1,
                "outcome": "handoff",
                "result": {},
                "reason": "转交",
                "evidence_refs": [],
                "at": "2026-01-01T06:00:00Z",
                "actor": {"role_id": "reviewer", "instance_id": "inst-1"},
                "transition": {
                    "transfer": {
                        "role": "researcher",
                        "dispatch": "assigned",
                        "stage": "draft",
                    }
                },
            }
        ]
        transfer_view, _analysis = _build_contract_task_view(
            config=config,
            material="task_items",
            record_id=pending_id,
            raw_record=transfer_record,
            visible_record=transfer_record,
            events=[],
            claims=[],
            executions=[],
            instances=[],
            local_executions=None,
            driver_blocks=set(),
            state=self.node.state,
            operator=True,
            acl=None,
            subject_cache={},
            include_detail=True,
        )
        transfer = transfer_view["transfer"]
        self.assertIsNone(transfer["target_task_id"])
        self.assertEqual("draft", transfer["stage_id"])
        self.assertEqual("researcher", transfer["assignee"]["role_id"])

    async def test_priority_history_and_cancel_resume_from_task_state_actions(self):
        record_id = await self.create_task(priority="P3")
        changed = await self.node.state.call(
            "state.task_set_priority",
            {
                "material": "task_items",
                "id": record_id,
                "priority": "P1",
                "reason": "urgent",
            },
            self.node.operator(),
        )
        self.assertEqual("committed", changed["status"], changed)
        detail = task_center_detail(
            self.node.state,
            self.node.runtime,
            principal=self.node.operator(),
            task_id=encode_task_id("task_items", record_id),
        )
        self.assertEqual("P1", detail["priority"])
        self.assertEqual(1, len(detail["priority_history"]))
        history = detail["priority_history"][0]
        self.assertEqual("P3", history["from"])
        self.assertEqual("P1", history["to"])
        self.assertEqual("urgent", history["reason"])
        self.assertIsInstance(history["at"], str)

        cancelled = await self.node.state.call(
            "state.task_cancel",
            {"material": "task_items", "id": record_id, "reason": "stop"},
            self.node.operator(),
        )
        self.assertEqual("committed", cancelled["status"], cancelled)
        cancelled_detail = task_center_detail(
            self.node.state,
            self.node.runtime,
            principal=self.node.operator(),
            task_id=encode_task_id("task_items", record_id),
        )
        self.assertEqual("cancelled", cancelled_detail["lifecycle_status"])
        self.assertEqual("cancelled", cancelled_detail["normalized_status"])
        self.assertIsNone(cancelled_detail["dispatch"]["claim_state"])

        waiting_id = await self.create_task()
        self.patch_task(
            waiting_id,
            status="waiting",
            domain={"waiting_reason": "等待作者答复"},
        )
        resumed = await self.node.state.call(
            "state.task_resume",
            {"material": "task_items", "id": waiting_id, "reason": "continue"},
            self.node.operator(),
        )
        self.assertEqual("committed", resumed["status"], resumed)
        resumed_detail = task_center_detail(
            self.node.state,
            self.node.runtime,
            principal=self.node.operator(),
            task_id=encode_task_id("task_items", waiting_id),
        )
        self.assertEqual("pending", resumed_detail["lifecycle_status"])
        self.assertEqual("pending", resumed_detail["normalized_status"])
        self.assertIsNone(resumed_detail["waiting_reason"])

    async def test_evidence_refs_acl_transfer_link_and_record_permissions(self):
        secret_id = await self.append(
            "secrets",
            {"title": "TOP-SECRET-EVIDENCE", "body": "SECRET-BODY-TOKEN"},
        )
        target_id = await self.create_task()
        source_id = await self.create_task(
            input_value={"question": "SECRET-TASK-INPUT"},
            priority="P1",
        )
        self.patch_task(
            source_id,
            domain={
                "stage": "review",
                "stage_attempt": 2,
                "assignee": "reviewer",
                "dispatch": "claimed",
                "stage_results": [
                    {
                        "stage": "review",
                        "attempt": 1,
                        "outcome": "handoff",
                        "result": {"verdict": "revise"},
                        "reason": "转交继续",
                        "evidence_refs": [
                            {
                                "material": "secrets",
                                "id": secret_id,
                                "revision": 1,
                                "title": "SHOULD-NOT-LEAK-TITLE",
                            }
                        ],
                        "at": "2026-01-01T05:00:00Z",
                        "actor": {"role_id": "reviewer"},
                        "transition": {
                            "action": "transfer",
                            "task_ref": {"material": "task_items", "id": target_id},
                        },
                    }
                ],
            },
        )

        reader = self.principal_reading(
            ["task_items"],
            fields=[
                "id",
                "status",
                "record_state",
                "created_at",
                "updated_at",
                "domain.title",
                "domain.kind",
                "domain.stage",
                "domain.priority",
                "domain.stage_results",
                "domain.outcome",
                "domain.assignee",
                "domain.dispatch",
                "domain.input",
            ],
        )
        detail = task_center_detail(
            self.node.state,
            self.node.runtime,
            principal=reader,
            task_id=encode_task_id("task_items", source_id),
        )
        refs = detail["evidence_refs"]
        self.assertEqual(1, len(refs))
        ref = refs[0]
        self.assertEqual("secrets", ref["material"])
        self.assertEqual(secret_id, ref["record_id"])
        self.assertFalse(ref["readable"])
        self.assertNotIn("title", ref)
        self.assertNotIn("pinned_revision", ref)
        self.assertNotIn("current_revision", ref)
        self.assertNotIn("stale", ref)
        self.assertFalse(detail["stage_results"][0]["evidence_refs"][0]["readable"])
        transfer = detail["transfer"]
        self.assertEqual(
            encode_task_id("task_items", target_id),
            transfer["target_task_id"],
        )
        self.assertTrue(transfer["readable"])
        self.assertIn(target_id, transfer["title"])
        dumped = json.dumps(detail, ensure_ascii=False)
        self.assertNotIn("TOP-SECRET-EVIDENCE", dumped)
        self.assertNotIn("SECRET-BODY-TOKEN", dumped)
        self.assertNotIn("SHOULD-NOT-LEAK-TITLE", dumped)
        self.assertIn("SECRET-TASK-INPUT", dumped)

        # An operator sees the readable target title, while evidence pointing
        # at a still-unreadable record stays content-free.
        operator_detail = task_center_detail(
            self.node.state,
            self.node.runtime,
            principal=self.node.operator(),
            task_id=encode_task_id("task_items", source_id),
        )
        operator_ref = operator_detail["evidence_refs"][0]
        self.assertTrue(operator_ref["readable"])
        self.assertEqual("TOP-SECRET-EVIDENCE", operator_ref["title"])
        self.assertEqual(1, operator_ref["pinned_revision"])
        self.assertEqual(1, operator_ref["current_revision"])
        self.assertFalse(operator_ref["stale"])

        # A reader without the whole record cannot see it at all.
        hidden_reader = Principal(
            self.node.config.project_id,
            self.node.config.node_id,
            "",
            kind="user",
            subject_id="no-access",
            permission_layers=(),
        )
        from cordate.errors import ResearchError

        with self.assertRaises(ResearchError) as caught:
            task_center_detail(
                self.node.state,
                self.node.runtime,
                principal=hidden_reader,
                task_id=encode_task_id("task_items", source_id),
            )
        self.assertEqual("not_found_or_not_visible", caught.exception.code)

    async def test_legacy_and_contract_materials_coexist_without_shape_bleed(self):
        # Existing trigger-only projection remains untouched when a separate
        # task contract material is configured.
        agents = self.node.config.source_document("agents.yaml")
        agents.setdefault("triggers", {})["note_task"] = {
            "material": "notes",
            "roles": {"researcher": 1},
        }
        await self.node.edit_config(
            {"agents.yaml": yaml.safe_dump(agents, allow_unicode=True, sort_keys=False)},
            self.node.config.version,
        )
        legacy = await self.append("notes", {"body": "legacy note"})
        contract_id = await self.create_task()
        page = (
            await self.client.get("/api/workbench/tasks", headers=self.operator)
        ).json()
        by_record = {
            (item["source"]["material"], item["source"]["record_id"]): item
            for item in page["items"]
        }
        self.assertIn(("notes", legacy), by_record)
        self.assertIn(("task_items", contract_id), by_record)
        legacy_item = by_record[("notes", legacy)]
        contract_item = by_record[("task_items", contract_id)]
        self.assertNotIn("projection", legacy_item)
        self.assertEqual("pending", legacy_item["normalized_status"])
        self.assertEqual("task_contract", contract_item["projection"])
        self.assertNotIn("workflow", contract_item)
        self.assertIn("task_contract", page)
        self.assertNotIn("workflow", page)
        # New filters never select legacy trigger tasks by accident.
        typed = (
            await self.client.get(
                "/api/workbench/tasks",
                headers=self.operator,
                params={"task_type": "research"},
            )
        ).json()
        self.assertEqual(1, typed["summary"]["total"])
        self.assertEqual(
            [contract_id],
            [item["source"]["record_id"] for item in typed["items"]],
        )


if __name__ == "__main__":
    unittest.main()
