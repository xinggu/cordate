"""HTTP tests for workflow ticket projections, handoff trails, and filters in Task Center."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import httpx
import yaml

from cordate.app import Node
from cordate.models import Principal
from cordate.scaffold import initialize_project
from cordate.task_center import route_map, route_target, task_center_detail
from cordate.web.server import create_app

from test_runtime import CAPS


URL = "http://127.0.0.1:8765"


class WorkflowTaskCenterTests(unittest.IsolatedAsyncioTestCase):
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

        manuscript = {
            "name": "稿件",
            "kind": "list",
            "initial_status": "draft",
            "status_values": ["draft", "final"],
            "domain_fields": {
                "title": {"type": "string", "required": True, "description": "稿件标题"},
                "body": {"type": "string", "description": "正文"},
            },
        }
        simplifier = self.node.config.source_document("characters/researcher.yaml")
        simplifier["name"] = "简化员"
        simplifier["permissions"] = {
            "read": {"manuscript": {"records": "subject"}},
            "write": {"manuscript": {"records": "subject", "actions": ["update"]}},
        }
        reviewer = self.node.config.source_document("characters/researcher.yaml")
        reviewer["name"] = "审核员"
        reviewer["permissions"] = {
            "read": {"manuscript": {"records": "subject"}},
            "write": {},
        }
        agents = self.node.config.source_document("agents.yaml")
        agents["deployment"]["instance_groups"] = {
            "editing": {"character": "simplifier", "max_concurrent": 1},
            "reviewing": {"character": "reviewer", "max_concurrent": 1},
        }
        agents["workflow"] = {
            "tasks": {
                "simplify_manuscript": {
                    "assignee": "simplifier",
                    "subject": "manuscript",
                    "outcomes": ["submitted", "blocked"],
                    "on_result": {
                        "submitted": "review_manuscript",
                        "blocked": "wait",
                    },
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
                "help_request": {
                    "assignee": "simplifier",
                    "outcomes": ["done", "blocked"],
                    "claim": "passive",
                    "max_claims": 2,
                },
            },
            "watchers": {
                "new_manuscript": {
                    "material": "manuscript",
                    "where": {"status": "draft"},
                    "open": "simplify_manuscript",
                }
            },
        }
        await self.node.edit_config(
            {
                "agents.yaml": yaml.safe_dump(agents, allow_unicode=True, sort_keys=False),
                "states/manuscript.yaml": yaml.safe_dump(
                    manuscript, allow_unicode=True, sort_keys=False
                ),
                "characters/simplifier.yaml": yaml.safe_dump(
                    simplifier, allow_unicode=True, sort_keys=False
                ),
                "characters/reviewer.yaml": yaml.safe_dump(
                    reviewer, allow_unicode=True, sort_keys=False
                ),
                "prompts/simplifier.md": "Simplify the manuscript.\n",
                "prompts/reviewer.md": "Review the manuscript.\n",
            },
            self.node.config.version,
        )

        self.app = create_app(self.node, manage_lifecycle=False)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=URL
        )
        self.addAsyncCleanup(self.client.aclose)
        self.operator = {
            "Authorization": "Bearer " + self.node.auth.token_file.read_text().strip()
        }

    async def test_workflow_projection_handoff_chain_filters_and_stale_subject(self):
        # 1. Appending a draft manuscript triggers watcher -> opens simplify_manuscript (#1).
        created = await self.client.post(
            "/api/state/append",
            headers=self.operator,
            json={
                "material": "manuscript",
                "entry": {
                    "record_type": "item",
                    "domain": {"title": "Dirichlet 简化稿", "body": "v1"},
                },
            },
        )
        self.assertEqual(200, created.status_code, created.text)
        ms_id = created.json()["result"]["record_ids"][0]
        ticket_1 = created.json()["result"]["workflow_tickets"][0]

        # Verify watcher ticket has readable subject-derived title and is NOT mislabeled as review.
        page1 = (await self.client.get("/api/workbench/tasks", headers=self.operator)).json()
        self.assertIn("workflow", page1)
        self.assertEqual(3, len(page1["workflow"]["tasks"]))
        self.assertEqual(1, len(page1["workflow"]["watchers"]))
        self.assertEqual(1, len(page1["items"]))
        t1 = page1["items"][0]
        self.assertEqual("task", t1["kind"])
        self.assertEqual("workflow_subject", t1["title_source"])
        self.assertIn("Dirichlet 简化稿", t1["title"])
        self.assertEqual("simplify_manuscript", t1["workflow"]["ticket_kind"])
        self.assertEqual(1, t1["workflow"]["subject"]["pinned_revision"])
        self.assertFalse(t1["workflow"]["subject"]["stale"])

        # 2. Submit ticket #1 -> routes to review_manuscript (#2).
        r1 = await self.client.post(
            "/api/state/set_status",
            headers=self.operator,
            json={
                "material": "tasks",
                "id": ticket_1,
                "status": "submitted",
                "reason": "已完成第1节简化",
            },
        )
        self.assertEqual(200, r1.status_code, r1.text)
        ticket_2 = r1.json()["result"]["workflow_tickets"][0]

        # 3. Request human input (author_input -> wait) on ticket #2? First test revise -> #3!
        r2 = await self.client.post(
            "/api/state/set_status",
            headers=self.operator,
            json={
                "material": "tasks",
                "id": ticket_2,
                "status": "revise",
                "reason": "请补充引理证明细节",
            },
        )
        self.assertEqual(200, r2.status_code, r2.text)
        ticket_3 = r2.json()["result"]["workflow_tickets"][0]

        # 4. Update manuscript directly -> ticket #3 (still pending, pinned to v1) becomes stale!
        upd = await self.client.post(
            "/api/state/update",
            headers=self.operator,
            json={
                "material": "manuscript",
                "id": ms_id,
                "fields": {"body": "v2 edited externally"},
            },
        )
        self.assertEqual(200, upd.status_code, upd.text)

        # 5. Also open a second manuscript that stops at author_input (wait).
        created2 = await self.client.post(
            "/api/state/append",
            headers=self.operator,
            json={
                "material": "manuscript",
                "entry": {
                    "record_type": "item",
                    "domain": {"title": "附录草稿", "body": "appendix"},
                },
            },
        )
        self.assertEqual(200, created2.status_code, created2.text)
        t_app_1 = created2.json()["result"]["workflow_tickets"][0]
        sub_app = await self.client.post(
            "/api/state/set_status",
            headers=self.operator,
            json={"material": "tasks", "id": t_app_1, "status": "submitted"},
        )
        t_app_2 = sub_app.json()["result"]["workflow_tickets"][0]
        wait_app = await self.client.post(
            "/api/state/set_status",
            headers=self.operator,
            json={
                "material": "tasks",
                "id": t_app_2,
                "status": "author_input",
                "reason": "需作者确认定理编号",
            },
        )
        self.assertEqual(200, wait_app.status_code, wait_app.text)

        # Full list should have 5 tickets across 2 chains.
        all_page = (await self.client.get("/api/workbench/tasks", headers=self.operator)).json()
        self.assertEqual(5, len(all_page["items"]))
        by_record = {item["source"]["record_id"]: item for item in all_page["items"]}

        # Ticket #1 (submitted -> review_manuscript): completed + handoff route, NOT unknown!
        self.assertEqual("completed", by_record[ticket_1]["normalized_status"])
        self.assertEqual("handoff", by_record[ticket_1]["workflow"]["outcome_route"])
        self.assertEqual("review_manuscript", by_record[ticket_1]["workflow"]["next_kind"])
        self.assertFalse(by_record[ticket_1]["workflow"]["is_latest_in_chain"])
        self.assertEqual(1, by_record[ticket_1]["workflow"]["chain_step"])
        self.assertEqual(3, by_record[ticket_1]["workflow"]["chain_size"])

        # Ticket #2 (review_manuscript, revise -> simplify_manuscript): review kind + completed handoff.
        self.assertEqual("review", by_record[ticket_2]["kind"])
        self.assertEqual("completed", by_record[ticket_2]["normalized_status"])
        self.assertEqual("handoff", by_record[ticket_2]["workflow"]["outcome_route"])

        # Ticket #3 (latest in chain 1, pending, subject stale because manuscript moved to v2).
        self.assertTrue(by_record[ticket_3]["workflow"]["is_latest_in_chain"])
        self.assertEqual(3, by_record[ticket_3]["workflow"]["chain_step"])
        self.assertTrue(by_record[ticket_3]["workflow"]["subject"]["stale"])
        self.assertEqual(2, by_record[ticket_3]["workflow"]["subject"]["current_revision"])

        # Appendix ticket #2 (author_input -> wait): normalized to waiting with wait route!
        self.assertEqual("waiting", by_record[t_app_2]["normalized_status"])
        self.assertEqual("wait", by_record[t_app_2]["workflow"]["outcome_route"])
        self.assertTrue(by_record[t_app_2]["workflow"]["is_latest_in_chain"])

        # Filter latest_only=true returns only the 2 chain heads (#3 and t_app_2).
        latest_page = (
            await self.client.get(
                "/api/workbench/tasks",
                headers=self.operator,
                params={"latest_only": "true"},
            )
        ).json()
        self.assertEqual(
            {ticket_3, t_app_2},
            {item["source"]["record_id"] for item in latest_page["items"]},
        )

        # Filter workflow_kind=review_manuscript returns only the 2 review tickets.
        review_page = (
            await self.client.get(
                "/api/workbench/tasks",
                headers=self.operator,
                params={"workflow_kind": "review_manuscript"},
            )
        ).json()
        self.assertEqual(
            {ticket_2, t_app_2},
            {item["source"]["record_id"] for item in review_page["items"]},
        )

        # Detail for ticket #3 includes ordered 3-step workflow_chain.
        detail_res = await self.client.get(
            "/api/workbench/tasks/" + by_record[ticket_3]["task_id"],
            headers=self.operator,
        )
        self.assertEqual(200, detail_res.status_code, detail_res.text)
        detail = detail_res.json()
        chain = detail["workflow_chain"]
        self.assertEqual([ticket_1, ticket_2, ticket_3], [s["record_id"] for s in chain])
        self.assertEqual([1, 2, 3], [s["chain_step"] for s in chain])
        self.assertTrue(chain[2]["is_current"])
        self.assertEqual("请补充引理证明细节", chain[1]["reason"])
        # Legacy workflow tickets keep the old shape while exposing empty
        # contract defaults and the flattened string routing.
        self.assertEqual([], detail["workflow"]["input_schema"])
        self.assertEqual([], detail["workflow"]["output_schema"])
        self.assertEqual({}, detail["workflow"]["input"])
        self.assertEqual({}, detail["workflow"]["output"])
        self.assertEqual([], detail["workflow"]["input_pins"])
        self.assertEqual(
            {
                "submitted": "review_manuscript",
                "blocked": "wait",
            },
            detail["workflow"]["on_result"],
        )
        self.assertEqual(
            [
                {
                    "outcome": "submitted",
                    "target": "review_manuscript",
                    "map": {},
                },
                {"outcome": "blocked", "target": "wait", "map": {}},
            ],
            detail["workflow"]["routes"],
        )

        # Workflow summary counts match open tickets per type.
        wf_tasks = {t["kind"]: t for t in all_page["workflow"]["tasks"]}
        self.assertEqual(1, wf_tasks["simplify_manuscript"]["open_count"])
        self.assertEqual(1, wf_tasks["review_manuscript"]["open_count"])
        self.assertEqual(0, wf_tasks["help_request"]["open_count"])

    async def test_contract_projection_handoff_mapping_and_pin_staleness(self):
        # 1. Start a fresh project configured with the extended task contract.
        contract_temp = tempfile.TemporaryDirectory()
        self.addCleanup(contract_temp.cleanup)
        contract_root = Path(contract_temp.name) / "project"
        initialize_project(
            contract_root, template="blank", node_id="node-a", model="fixture"
        )
        node = await Node(
            contract_root, auto_drive=False, mcp_endpoint=URL + "/mcp"
        ).start()
        self.addAsyncCleanup(node.close)

        manuscript = {
            "name": "稿件",
            "kind": "list",
            "initial_status": "draft",
            "status_values": ["draft", "final"],
            "domain_fields": {
                "title": {"type": "string", "required": True, "description": "稿件标题"},
                "body": {"type": "string", "description": "正文"},
            },
        }
        simplifier = node.config.source_document("characters/researcher.yaml")
        simplifier["name"] = "简化员"
        simplifier["permissions"] = {
            "read": {"manuscript": {"records": "subject"}},
            "write": {"manuscript": {"records": "subject", "actions": ["update"]}},
        }
        reviewer = node.config.source_document("characters/researcher.yaml")
        reviewer["name"] = "审核员"
        reviewer["permissions"] = {
            "read": {"manuscript": {"records": "subject"}},
            "write": {},
        }
        agents = node.config.source_document("agents.yaml")
        agents["deployment"]["instance_groups"] = {
            "editing": {"character": "simplifier", "max_concurrent": 1},
            "reviewing": {"character": "reviewer", "max_concurrent": 1},
        }
        agents["workflow"] = {
            "tasks": {
                "draft_task": {
                    "assignee": "simplifier",
                    "subject": "manuscript",
                    "title": "稿件简化",
                    "description": "把稿件压缩成可审核的提纲。",
                    "guide": "先核对原稿，再提交摘要。",
                    "input": {
                        "topic": {
                            "type": "string",
                            "required": True,
                            "description": "研究主题",
                        },
                        "source": {
                            "type": "record_ref",
                            "required": True,
                            "description": "引用的稿件记录",
                            "pin": True,
                        },
                        "note": {
                            "type": "string",
                            "required": False,
                            "description": "补充说明",
                        },
                    },
                    "output": {
                        "summary": {
                            "type": "string",
                            "required": True,
                            "description": "简化摘要",
                        },
                        "word_count": {
                            "type": "integer",
                            "required": False,
                            "minimum": 1,
                            "description": "摘要字数",
                        },
                    },
                    "outcomes": ["submitted", "blocked"],
                    "on_result": {
                        "submitted": {
                            "task": "review_task",
                            "map": {
                                "draft": "output.summary",
                                "topic": "input.topic",
                                "origin_note": "input.note",
                                "parent_ticket": "parent",
                                "source_ref": "input.source",
                            },
                        },
                        "blocked": "wait",
                    },
                },
                "review_task": {
                    "assignee": "reviewer",
                    "subject": "manuscript",
                    "title": "稿件审核",
                    "description": "独立审核简化摘要。",
                    "input": {
                        "draft": {
                            "type": "string",
                            "required": True,
                            "description": "待审摘要",
                        },
                        "topic": {
                            "type": "string",
                            "required": False,
                            "description": "研究主题",
                        },
                        "origin_note": {
                            "type": "string",
                            "required": False,
                            "description": "来源说明",
                        },
                        "parent_ticket": {
                            "type": "record_ref",
                            "required": False,
                            "description": "上一张工单",
                        },
                        "source_ref": {
                            "type": "record_ref",
                            "required": False,
                            "description": "引用的稿件记录",
                            "pin": True,
                        },
                    },
                    "output": {
                        "verdict": {
                            "type": "string",
                            "required": True,
                            "enum": ["accepted", "revise"],
                            "description": "审核结论",
                        },
                    },
                    "outcomes": ["accepted", "revise"],
                    "on_result": {"accepted": "finish", "revise": "wait"},
                },
            },
            "watchers": {},
        }
        await node.edit_config(
            {
                "agents.yaml": yaml.safe_dump(agents, allow_unicode=True, sort_keys=False),
                "states/manuscript.yaml": yaml.safe_dump(
                    manuscript, allow_unicode=True, sort_keys=False
                ),
                "characters/simplifier.yaml": yaml.safe_dump(
                    simplifier, allow_unicode=True, sort_keys=False
                ),
                "characters/reviewer.yaml": yaml.safe_dump(
                    reviewer, allow_unicode=True, sort_keys=False
                ),
                "prompts/simplifier.md": "Simplify the manuscript.\n",
                "prompts/reviewer.md": "Review the manuscript.\n",
            },
            node.config.version,
        )
        app = create_app(node, manage_lifecycle=False)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=URL
        )
        self.addAsyncCleanup(client.aclose)
        self.node = node
        self.client = client
        self.operator = {
            "Authorization": "Bearer " + node.auth.token_file.read_text().strip()
        }

        # 2. Create the pinned manuscript and a draft ticket whose input holds a ref.
        created_ms = await self.client.post(
            "/api/state/append",
            headers=self.operator,
            json={
                "material": "manuscript",
                "entry": {
                    "record_type": "item",
                    "domain": {
                        "title": "SECRET-MANUSCRIPT-TITLE",
                        "body": "SECRET-BODY-TOKEN",
                    },
                },
            },
        )
        self.assertEqual(200, created_ms.status_code, created_ms.text)
        ms_id = created_ms.json()["result"]["record_ids"][0]

        created_ticket = await self.client.post(
            "/api/state/append",
            headers=self.operator,
            json={
                "material": "tasks",
                "entry": {
                    "record_type": "item",
                    "domain": {
                        "kind": "draft_task",
                        "subject": {"material": "manuscript", "id": ms_id},
                        "input": {
                            "topic": "Dirichlet 定理",
                            "source": {"material": "manuscript", "id": ms_id},
                            "note": "来自作者",
                        },
                    },
                },
            },
        )
        self.assertEqual(200, created_ticket.status_code, created_ticket.text)
        ticket_id = created_ticket.json()["result"]["record_ids"][0]

        # 3. Task detail exposes contract metadata, actual input, routes, and pins.
        page = (
            await self.client.get("/api/workbench/tasks", headers=self.operator)
        ).json()
        by_record = {item["source"]["record_id"]: item for item in page["items"]}
        self.assertIn(ticket_id, by_record)
        draft_item = by_record[ticket_id]
        detail_res = await self.client.get(
            "/api/workbench/tasks/" + draft_item["task_id"], headers=self.operator
        )
        self.assertEqual(200, detail_res.status_code, detail_res.text)
        workflow = detail_res.json()["workflow"]

        self.assertEqual("稿件简化", workflow["title"])
        self.assertEqual("把稿件压缩成可审核的提纲。", workflow["description"])
        self.assertEqual("先核对原稿，再提交摘要。", workflow["guide"])
        self.assertEqual(
            [
                {
                    "name": "topic",
                    "type": "string",
                    "required": True,
                    "description": "研究主题",
                    "enum": None,
                    "pin": False,
                },
                {
                    "name": "source",
                    "type": "record_ref",
                    "required": True,
                    "description": "引用的稿件记录",
                    "enum": None,
                    "pin": True,
                },
                {
                    "name": "note",
                    "type": "string",
                    "required": False,
                    "description": "补充说明",
                    "enum": None,
                    "pin": False,
                },
            ],
            workflow["input_schema"],
        )
        self.assertEqual(
            [
                {
                    "name": "summary",
                    "type": "string",
                    "required": True,
                    "description": "简化摘要",
                    "enum": None,
                    "pin": False,
                },
                {
                    "name": "word_count",
                    "type": "integer",
                    "required": False,
                    "description": "摘要字数",
                    "enum": None,
                    "pin": False,
                },
            ],
            workflow["output_schema"],
        )
        self.assertEqual(
            {
                "topic": "Dirichlet 定理",
                "source": {"material": "manuscript", "id": ms_id},
                "note": "来自作者",
            },
            workflow["input"],
        )
        self.assertEqual({}, workflow["output"])
        self.assertEqual(
            [
                {
                    "outcome": "submitted",
                    "target": "review_task",
                    "map": {
                        "draft": "output.summary",
                        "topic": "input.topic",
                        "origin_note": "input.note",
                        "parent_ticket": "parent",
                        "source_ref": "input.source",
                    },
                },
                {"outcome": "blocked", "target": "wait", "map": {}},
            ],
            workflow["routes"],
        )
        self.assertEqual(
            {"submitted": "review_task", "blocked": "wait"},
            workflow["on_result"],
        )
        self.assertEqual(1, len(workflow["input_pins"]))
        pin = workflow["input_pins"][0]
        self.assertEqual(
            {
                "field": "source",
                "material": "manuscript",
                "record_id": ms_id,
                "pinned_revision": 1,
                "current_revision": 1,
                "record_state": "active",
                "stale": False,
                "readable": True,
            },
            pin,
        )

        # Workflow summary keeps counts and adds the same contract metadata.
        summary_tasks = {item["kind"]: item for item in page["workflow"]["tasks"]}
        self.assertIn("draft_task", summary_tasks)
        draft_summary = summary_tasks["draft_task"]
        self.assertEqual("稿件简化", draft_summary["title"])
        self.assertEqual("把稿件压缩成可审核的提纲。", draft_summary["description"])
        self.assertEqual("先核对原稿，再提交摘要。", draft_summary["guide"])
        self.assertEqual(3, len(draft_summary["input_schema"]))
        self.assertEqual(2, len(draft_summary["output_schema"]))
        self.assertEqual(2, len(draft_summary["routes"]))
        self.assertEqual(
            {"submitted": "review_task", "blocked": "wait"},
            draft_summary["on_result"],
        )

        # 4. Bind a real execution and conclude with structured output so the
        #    object route hands mapped input to the next ticket.
        await self.node.runtime.reconcile()
        instance = next(
            item
            for item in self.node.runtime.list_instances()
            if item.get("task_ref") == {"material": "tasks", "id": ticket_id}
            and item.get("status") != "closed"
        )
        model = self.node.config.resolve(instance["group_id"]).get("model") or "fixture"
        caps = {
            **CAPS,
            "model_admission": {**CAPS["model_admission"], "model": model},
        }
        spec = await self.node.runtime.prepare_execution(
            instance["instance_id"], capabilities=caps
        )
        starting = await self.node.runtime.report_execution(
            spec["execution_id"], {"kind": "starting", "report_seq": 0}
        )
        self.assertTrue(starting["launch_allowed"], starting)
        await self.node.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "started",
                "report_seq": 1,
                "handle": "test:" + spec["execution_id"],
            },
        )
        receipt = await self.node.tools.invoke(
            "task.reply",
            {
                "result": "submitted",
                "reason": "已完成第 1 节压缩",
                "output": {"summary": "映射后的摘要", "word_count": 12},
            },
            self.node.runtime.execution_principal(spec["execution_id"]),
            "contract-reply-1",
            toolset=self.node.runtime.execution_toolset(spec["execution_id"]),
        )
        self.assertEqual("completed", receipt["status"], receipt)
        self.assertEqual("committed", receipt["result"]["status"], receipt)
        next_ids = receipt["result"]["result"].get("workflow_tickets") or []
        self.assertEqual(1, len(next_ids), receipt)
        next_ticket_id = next_ids[0]
        await self.node.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "finished",
                "report_seq": 2,
                "reason": "completed",
                "ended_confirmed": True,
                "usage": {"tokens": 10, "execution_seconds": 1},
                "output": "done",
                "session_id": "s1",
            },
        )
        await self.node.runtime.reconcile()

        # 5. The next ticket carries mapped input and framework-generated pins.
        page2 = (
            await self.client.get("/api/workbench/tasks", headers=self.operator)
        ).json()
        by_record2 = {item["source"]["record_id"]: item for item in page2["items"]}
        draft_after = by_record2[ticket_id]
        self.assertEqual("completed", draft_after["normalized_status"])
        self.assertEqual("handoff", draft_after["workflow"]["outcome_route"])
        self.assertEqual("review_task", draft_after["workflow"]["next_kind"])

        next_item = by_record2[next_ticket_id]
        self.assertEqual("review_task", next_item["workflow"]["ticket_kind"])
        self.assertEqual("稿件审核", next_item["workflow"]["title"])
        next_detail = (
            await self.client.get(
                "/api/workbench/tasks/" + next_item["task_id"],
                headers=self.operator,
            )
        ).json()
        next_workflow = next_detail["workflow"]
        self.assertEqual(
            {
                "draft": "映射后的摘要",
                "topic": "Dirichlet 定理",
                "origin_note": "来自作者",
                "parent_ticket": {"material": "tasks", "id": ticket_id},
                "source_ref": {"material": "manuscript", "id": ms_id},
            },
            next_workflow["input"],
        )
        self.assertEqual(
            {"accepted": "finish", "revise": "wait"},
            next_workflow["on_result"],
        )
        next_chain = {step["record_id"]: step for step in next_detail["workflow_chain"]}
        self.assertEqual("handoff", next_chain[ticket_id]["outcome_route"])
        self.assertEqual("review_task", next_chain[ticket_id]["next_kind"])
        next_pins = {item["field"]: item for item in next_workflow["input_pins"]}
        self.assertEqual(1, len(next_pins))
        self.assertEqual("source_ref", next_pins["source_ref"]["field"])
        self.assertEqual(1, next_pins["source_ref"]["pinned_revision"])
        self.assertFalse(next_pins["source_ref"]["stale"])

        # 6. External update makes the open ticket's pin stale; the closed
        #    predecessor's pin stays quiet.
        updated = await self.client.post(
            "/api/state/update",
            headers=self.operator,
            json={
                "material": "manuscript",
                "id": ms_id,
                "fields": {"body": "v2 external update"},
            },
        )
        self.assertEqual(200, updated.status_code, updated.text)

        next_detail2 = (
            await self.client.get(
                "/api/workbench/tasks/" + next_item["task_id"],
                headers=self.operator,
            )
        ).json()
        stale_pin = next_detail2["workflow"]["input_pins"][0]
        self.assertTrue(stale_pin["stale"])
        self.assertEqual(1, stale_pin["pinned_revision"])
        self.assertEqual(2, stale_pin["current_revision"])
        closed_detail = (
            await self.client.get(
                "/api/workbench/tasks/" + draft_after["task_id"],
                headers=self.operator,
            )
        ).json()
        self.assertFalse(closed_detail["workflow"]["input_pins"][0]["stale"])

        invalidated = await self.client.post(
            "/api/state/invalidate",
            headers=self.operator,
            json={
                "material": "manuscript",
                "id": ms_id,
                "reason": "作者撤回稿件",
            },
        )
        self.assertEqual(200, invalidated.status_code, invalidated.text)
        next_detail3 = (
            await self.client.get(
                "/api/workbench/tasks/" + next_item["task_id"],
                headers=self.operator,
            )
        ).json()
        void_pin = next_detail3["workflow"]["input_pins"][0]
        self.assertTrue(void_pin["stale"])
        self.assertEqual("void", void_pin["record_state"])

        # 7. A reader who cannot read the pinned manuscript gets no content or
        #    title through the pin projection.
        reader = Principal(
            self.node.config.project_id,
            self.node.config.node_id,
            "",
            kind="user",
            subject_id="pin-reader",
            permission_layers=(
                {
                    "read": {
                        "tasks": {
                            "records": "all",
                            "fields": [
                                "id",
                                "status",
                                "record_state",
                                "status_note",
                                "created_at",
                                "updated_at",
                                "domain",
                            ],
                        }
                    }
                },
            ),
        )
        restricted = task_center_detail(
            self.node.state,
            self.node.runtime,
            principal=reader,
            task_id=next_item["task_id"],
        )
        restricted_pin = restricted["workflow"]["input_pins"][0]
        self.assertFalse(restricted_pin["readable"])
        self.assertIsNone(restricted_pin["current_revision"])
        self.assertIsNone(restricted_pin["record_state"])
        self.assertFalse(restricted_pin["stale"])
        dumped = json.dumps(restricted, ensure_ascii=False)
        self.assertNotIn("SECRET-MANUSCRIPT-TITLE", dumped)
        self.assertNotIn("SECRET-BODY-TOKEN", dumped)

    def test_route_helpers_accept_legacy_strings_and_object_routes(self):
        self.assertEqual("review_task", route_target("review_task"))
        self.assertEqual(
            "review_task", route_target({"task": "review_task", "map": {"a": "input.b"}})
        )
        self.assertIsNone(route_target({"map": {"a": "input.b"}}))
        self.assertEqual({}, route_map("review_task"))
        self.assertEqual(
            {"a": "input.b"}, route_map({"task": "review_task", "map": {"a": "input.b"}})
        )


if __name__ == "__main__":
    unittest.main()
