"""HTTP tests for the Collaboration Overview instance aggregation endpoint."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import httpx
import yaml

from cordate.app import Node
from cordate.scaffold import initialize_project
from cordate.web.server import create_app


URL = "http://127.0.0.1:8765"


class CollaborationOverviewWebTests(unittest.IsolatedAsyncioTestCase):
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

        agents = self.node.config.source_document("agents.yaml")
        agents["deployment"]["execution_source"] = "configured_executor"
        agents.setdefault("executors", {})["main_pi"] = {
            "kind": "pi",
        }
        agents["executors"]["alt_codex"] = {
            "kind": "codex",
        }
        agents["deployment"].setdefault("defaults", {})["executor"] = "main_pi"
        agents["deployment"]["instance_groups"]["researcher"]["count"] = 2
        agents["deployment"]["instance_groups"]["researcher"]["reasoning_effort"] = "medium"
        agents["deployment"]["instance_groups"]["researcher_alt"] = {
            "character": "researcher",
            "count": 1,
            "executor": "alt_codex",
            "model": "gpt-5.4",
            "reasoning_effort": "high",
        }
        agents.setdefault("triggers", {})["review_notes"] = {
            "material": "notes",
            "roles": {"reviewer": 1},
        }
        agents["deployment"]["instance_groups"]["reviewer_pool"] = {
            "character": "reviewer",
            "max_concurrent": 3,
            "model": "gpt-5.4-mini",
            "reasoning_effort": "low",
        }

        reviewer_role = self.node.config.source_document("characters/researcher.yaml")
        reviewer_role["name"] = "审核员"
        await self.node.edit_config(
            {
                "agents.yaml": yaml.safe_dump(
                    agents, allow_unicode=True, sort_keys=False
                ),
                "characters/reviewer.yaml": yaml.safe_dump(
                    reviewer_role, allow_unicode=True, sort_keys=False
                ),
                "prompts/reviewer.md": "Review submitted notes.\n",
            },
            self.node.config.version,
        )

        # Reset reconciled slots so the test asserts exact deterministic fixture rows:
        # 2 standing researcher + 1 blocked standing researcher_alt + 1 active triggered reviewer
        # + 1 closed historical reviewer (excluded from current counts).
        with self.node.store.transaction():
            self.node.store.db.execute("DELETE FROM local WHERE namespace='instances'")
            self.node.store.put_local(
                "instances",
                "inst_res_1",
                {
                    "role_id": "researcher",
                    "group_id": "researcher",
                    "status": "running",
                    "slot": 0,
                    "cycles": 3,
                    "created_at": "2026-12-30T10:00:00Z",
                },
            )
            self.node.store.put_local(
                "instances",
                "inst_res_2",
                {
                    "role_id": "researcher",
                    "group_id": "researcher",
                    "status": "idle",
                    "slot": 1,
                    "cycles": 1,
                    "created_at": "2026-12-30T10:01:00Z",
                },
            )
            self.node.store.put_local(
                "instances",
                "inst_res_alt_1",
                {
                    "role_id": "researcher",
                    "group_id": "researcher_alt",
                    "status": "idle",
                    "slot": 0,
                    "cycles": 0,
                    "created_at": "2026-12-30T10:02:00Z",
                },
            )
            self.node.store.put_local(
                "driver_blocks",
                "inst_res_alt_1",
                {"message": "executor binary missing"},
            )
            self.node.store.put_local(
                "instances",
                "inst_rev_active",
                {
                    "role_id": "reviewer",
                    "group_id": "reviewer_pool",
                    "status": "running",
                    "slot": None,
                    "cycles": 1,
                    "created_at": "2026-12-30T10:03:00Z",
                },
            )
            self.node.store.put_local(
                "instances",
                "inst_rev_closed",
                {
                    "role_id": "reviewer",
                    "group_id": "reviewer_pool",
                    "status": "closed",
                    "slot": None,
                    "cycles": 2,
                    "created_at": "2026-12-30T09:00:00Z",
                },
            )

        self.app = create_app(self.node, manage_lifecycle=False)
        self.observer_app = create_app(
            self.node, manage_lifecycle=False, local_view=True
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=URL
        )
        self.observer = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.observer_app), base_url=URL
        )
        self.addAsyncCleanup(self.client.aclose)
        self.addAsyncCleanup(self.observer.aclose)
        self.operator = {
            "Authorization": "Bearer " + self.node.auth.token_file.read_text().strip()
        }

    async def test_instance_overview_groups_by_role_and_configuration(self):
        self.assertEqual(
            401,
            (await self.client.get("/api/workbench/instance-overview")).status_code,
        )

        res = await self.client.get(
            "/api/workbench/instance-overview", headers=self.operator
        )
        self.assertEqual(200, res.status_code, res.text)
        data = res.json()

        # Total live instances: 2 (researcher) + 1 (researcher_alt) + 1 (active reviewer) = 4.
        # Closed historical instance must not be counted.
        self.assertEqual(4, data["total_instances"])
        self.assertEqual(3, data["standing_instances"])
        self.assertEqual(1, data["triggered_instances"])
        self.assertEqual(2, data["running_instances"])
        self.assertEqual(1, data["blocked_instances"])

        by_role = {r["role_id"]: r for r in data["roles"]}
        self.assertIn("researcher", by_role)
        self.assertIn("reviewer", by_role)

        researcher = by_role["researcher"]
        self.assertEqual(3, researcher["total"])
        self.assertEqual(3, researcher["standing_count"])
        self.assertEqual(0, researcher["triggered_count"])
        self.assertEqual(1, researcher["running_count"])
        self.assertEqual(1, researcher["blocked_count"])
        self.assertEqual(2, researcher["config_count"])

        configs = {c["group_id"]: c for c in researcher["configs"]}
        self.assertEqual(2, configs["researcher"]["count"])
        self.assertEqual("main_pi", configs["researcher"]["executor"])
        self.assertEqual("pi", configs["researcher"]["executor_kind"])
        self.assertEqual("fixture", configs["researcher"]["model"])
        self.assertEqual("medium", configs["researcher"]["reasoning_effort"])
        self.assertEqual(1, configs["researcher"]["running_count"])
        self.assertEqual(1, configs["researcher"]["idle_count"])

        self.assertEqual(1, configs["researcher_alt"]["count"])
        self.assertEqual("alt_codex", configs["researcher_alt"]["executor"])
        self.assertEqual("codex", configs["researcher_alt"]["executor_kind"])
        self.assertEqual("gpt-5.4", configs["researcher_alt"]["model"])
        self.assertEqual("high", configs["researcher_alt"]["reasoning_effort"])
        self.assertEqual(1, configs["researcher_alt"]["blocked_count"])
        self.assertEqual(
            "executor binary missing",
            configs["researcher_alt"]["instances"][0]["blocked_reason"],
        )

        reviewer = by_role["reviewer"]
        self.assertEqual(1, reviewer["total"])
        self.assertEqual(0, reviewer["standing_count"])
        self.assertEqual(1, reviewer["triggered_count"])
        self.assertEqual(3, reviewer["configured_trigger_capacity"])
        self.assertEqual(1, reviewer["configs"][0]["count"])
        self.assertEqual("trigger", reviewer["configs"][0]["capacity_mode"])
        self.assertEqual(3, reviewer["configs"][0]["configured_capacity"])

    async def test_instance_overview_includes_readable_task_preview(self):
        appended = await self.client.post(
            "/api/state/append",
            headers=self.operator,
            json={
                "material": "notes",
                "entry": {"record_type": "item", "domain": {"body": "Verify lemma 2.3"}},
            },
        )
        self.assertEqual(200, appended.status_code, appended.text)
        rid = appended.json()["result"]["record_ids"][0]
        with self.node.store.transaction():
            self.node.store.put_local(
                "instances",
                "inst_res_1",
                {
                    "role_id": "researcher",
                    "group_id": "researcher",
                    "status": "running",
                    "slot": 0,
                    "cycles": 3,
                    "task_ref": {"material": "notes", "id": rid},
                    "created_at": "2026-12-30T10:00:00Z",
                },
            )
        res = await self.client.get("/api/workbench/instance-overview", headers=self.operator)
        self.assertEqual(200, res.status_code, res.text)
        by_role = {r["role_id"]: r for r in res.json()["roles"]}
        group = next(c for c in by_role["researcher"]["configs"] if c["group_id"] == "researcher")
        inst = next(i for i in group["instances"] if i["instance_id"] == "inst_res_1")
        self.assertEqual("Verify lemma 2.3", inst["task_preview"]["task_title"])
        self.assertTrue(inst["task_preview"]["task_id"].startswith("task_"))

    async def test_local_view_observer_reads_overview_without_blocked_reason(self):
        res = await self.observer.get("/api/workbench/instance-overview")
        self.assertEqual(200, res.status_code, res.text)
        data = res.json()
        self.assertEqual(4, data["total_instances"])
        by_role = {r["role_id"]: r for r in data["roles"]}
        alt = next(
            c for c in by_role["researcher"]["configs"] if c["group_id"] == "researcher_alt"
        )
        self.assertEqual(1, alt["blocked_count"])
        self.assertNotIn("blocked_reason", alt["instances"][0])


if __name__ == "__main__":
    unittest.main()
