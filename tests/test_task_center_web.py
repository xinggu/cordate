"""HTTP tests for the read-only task center and coordinator dispatch routes."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import httpx
import yaml

from cordate.app import Node
from cordate.scaffold import initialize_project
from cordate.task_center import encode_task_id
from cordate.web.server import create_app


URL = "http://127.0.0.1:8765"


class TaskCenterWebTests(unittest.IsolatedAsyncioTestCase):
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
        agents.setdefault("triggers", {})["note_task"] = {
            "material": "notes",
            "roles": {"researcher": 1},
        }
        agents["deployment"]["instance_groups"]["researcher"]["capabilities"] = [
            "ui_design"
        ]
        notes = self.node.config.source_document("states/notes.yaml")
        notes.setdefault("domain_fields", {}).update({
            "required_capabilities": {
                "type": "array",
                "items": "string",
                "description": "capabilities",
            },
            "dispatch_mode": {"type": "string", "description": "dispatch mode"},
        })
        await self.node.edit_config(
            {
                "agents.yaml": yaml.safe_dump(
                    agents, allow_unicode=True, sort_keys=False
                ),
                "states/notes.yaml": yaml.safe_dump(
                    notes, allow_unicode=True, sort_keys=False
                ),
            },
            self.node.config.version,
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
        for title in ("Alpha task", "Beta task", "Gamma task"):
            response = await self.client.post(
                "/api/state/append",
                headers=self.operator,
                json={
                    "material": "notes",
                    "entry": {
                        "record_type": "item",
                        "domain": {"body": title},
                    },
                },
            )
            self.assertEqual(200, response.status_code, response.text)

    async def test_list_returns_items_summary_facets_and_bound_cursor(self):
        self.assertEqual(
            401, (await self.client.get("/api/workbench/tasks")).status_code
        )
        response = await self.client.get("/api/workbench/tasks", headers=self.operator)
        self.assertEqual(200, response.status_code, response.text)
        page = response.json()
        self.assertIsInstance(page["items"], list)
        self.assertEqual(3, len(page["items"]))
        self.assertEqual(
            {"Alpha task", "Beta task", "Gamma task"},
            {item["title"] for item in page["items"]},
        )
        for item in page["items"]:
            self.assertTrue(item["task_id"].startswith("task_"))
            self.assertIn("normalized_status", item)
            self.assertIn("mode", item["dispatch"])
            self.assertIn("status", item["eligibility"])
        self.assertEqual(3, page["summary"]["total"])
        self.assertIn("by_status", page["summary"])
        self.assertIn("kinds", page["facets"])
        self.assertIn("roles", page["facets"])
        self.assertIn("dispatch_modes", page["facets"])
        self.assertIn("researcher", {role["id"] for role in page["facets"]["roles"]})
        self.assertIn("task", {kind["id"] for kind in page["facets"]["kinds"]})
        self.assertIn(
            "active_trigger",
            {mode["id"] for mode in page["facets"]["dispatch_modes"]},
        )
        self.assertIsNone(page["next_cursor"])
        self.assertIsInstance(page["generated_at"], str)

        first = (
            await self.client.get(
                "/api/workbench/tasks", params={"limit": 1}, headers=self.operator
            )
        ).json()
        self.assertEqual(1, len(first["items"]))
        self.assertIsInstance(first["next_cursor"], str)
        seen = [first["items"][0]["task_id"]]
        cursor = first["next_cursor"]
        while cursor:
            following = (
                await self.client.get(
                    "/api/workbench/tasks",
                    params={"limit": 1, "cursor": cursor},
                    headers=self.operator,
                )
            ).json()
            self.assertEqual(1, len(following["items"]))
            seen.append(following["items"][0]["task_id"])
            cursor = following["next_cursor"]
        self.assertEqual(3, len(set(seen)))

        filtered = (
            await self.client.get(
                "/api/workbench/tasks",
                params={"q": "alpha"},
                headers=self.operator,
            )
        ).json()
        self.assertEqual(["Alpha task"], [item["title"] for item in filtered["items"]])
        self.assertEqual(1, filtered["summary"]["total"])

        mismatched = await self.client.get(
            "/api/workbench/tasks",
            params={"q": "alpha", "cursor": first["next_cursor"]},
            headers=self.operator,
        )
        self.assertEqual(400, mismatched.status_code, mismatched.text)
        self.assertEqual("invalid_cursor", mismatched.json()["error"]["code"])
        invalid = await self.client.get(
            "/api/workbench/tasks",
            params={"cursor": "not-a-valid-cursor"},
            headers=self.operator,
        )
        self.assertEqual(400, invalid.status_code, invalid.text)
        self.assertEqual("invalid_cursor", invalid.json()["error"]["code"])

    async def test_detail_is_public_projection_without_prompts_or_credentials(self):
        page = (
            await self.client.get("/api/workbench/tasks", headers=self.operator)
        ).json()
        item = next(entry for entry in page["items"] if entry["title"] == "Gamma task")
        self.assertEqual(
            401,
            (
                await self.client.get("/api/workbench/tasks/" + item["task_id"])
            ).status_code,
        )
        response = await self.client.get(
            "/api/workbench/tasks/" + item["task_id"], headers=self.operator
        )
        self.assertEqual(200, response.status_code, response.text)
        detail = response.json()
        self.assertEqual(item["task_id"], detail["task_id"])
        self.assertEqual("Gamma task", detail["title"])
        self.assertIn("fields", detail)
        self.assertIn("occurrences", detail)
        self.assertIn("executions", detail)
        self.assertIn("status_basis", detail)
        self.assertIn("actions", detail)
        self.assertTrue(detail["occurrences"])
        body_field = next(field for field in detail["fields"] if field["key"] == "body")
        self.assertEqual("Gamma task", body_field["value"])
        blob = json.dumps(detail, ensure_ascii=False)
        for sensitive in (
            "system_prompt",
            "execution_token",
            "executor_config",
            self.node.auth.token_file.read_text().strip(),
        ):
            self.assertNotIn(sensitive, blob)

        missing = await self.client.get(
            "/api/workbench/tasks/" + encode_task_id("notes", "missing-record"),
            headers=self.operator,
        )
        self.assertEqual(404, missing.status_code, missing.text)
        self.assertEqual(
            "not_found_or_not_visible", missing.json()["error"]["code"]
        )
        invalid = await self.client.get(
            "/api/workbench/tasks/not-a-task-id", headers=self.operator
        )
        self.assertEqual(400, invalid.status_code, invalid.text)
        self.assertEqual("invalid_task_id", invalid.json()["error"]["code"])

    async def test_local_view_is_read_only(self):
        listing = await self.observer.get("/api/workbench/tasks")
        self.assertEqual(200, listing.status_code, listing.text)
        self.assertEqual(3, listing.json()["summary"]["total"])
        task_id = listing.json()["items"][0]["task_id"]
        detail = await self.observer.get("/api/workbench/tasks/" + task_id)
        self.assertEqual(200, detail.status_code, detail.text)
        self.assertEqual(task_id, detail.json()["task_id"])
        preview = await self.observer.post(
            "/api/workbench/tasks/eligibility-preview",
            json={"required_capabilities": ["ui_design"]},
        )
        self.assertEqual(401, preview.status_code, preview.text)
        dispatch = await self.observer.post(
            "/api/coordinator/tasks/dispatch",
            json={"rule": "note_task", "fields": {"body": "not allowed"}},
        )
        self.assertEqual(401, dispatch.status_code, dispatch.text)
        remote = httpx.ASGITransport(app=self.observer_app, client=("192.0.2.8", 4321))
        async with httpx.AsyncClient(transport=remote, base_url=URL) as client:
            self.assertEqual(401, (await client.get("/api/workbench/tasks")).status_code)

    async def test_eligibility_preview_is_operator_only_and_has_no_side_effects(self):
        with self.node.store.lock:
            before_records = self.node.store.db.execute(
                "SELECT COUNT(*) FROM records"
            ).fetchone()[0]
            before_operations = self.node.store.db.execute(
                "SELECT COUNT(*) FROM operations"
            ).fetchone()[0]
        before_snapshot = self.node.store.snapshot()

        self.assertEqual(
            401,
            (
                await self.client.post(
                    "/api/workbench/tasks/eligibility-preview",
                    json={"required_capabilities": ["ui_design"]},
                )
            ).status_code,
        )
        response = await self.client.post(
            "/api/workbench/tasks/eligibility-preview",
            headers=self.operator,
            json={
                "required_capabilities": ["ui_design"],
                "dispatch_mode": "passive_claim",
            },
        )
        self.assertEqual(200, response.status_code, response.text)
        preview = response.json()
        self.assertEqual("available", preview["status"])
        self.assertEqual(1, preview["eligible_count"])
        self.assertEqual(["ui_design"], preview["required_capabilities"])
        self.assertEqual("passive_claim", preview["requirements"]["dispatch_mode"])
        self.assertEqual(["researcher"], [
            candidate["group_id"]
            for candidate in preview["candidates"]
            if candidate["matched"]
        ])
        self.assertEqual(
            ["ui_design"],
            preview["candidates"][0]["effective_capabilities"],
        )

        maxed_response = await self.client.post(
            "/api/workbench/tasks/eligibility-preview",
            headers=self.operator,
            json={
                "required_capabilities": ["ui_design"],
                "dispatch_mode": "passive_claim",
                "max_claims": 3,
            },
        )
        self.assertEqual(200, maxed_response.status_code, maxed_response.text)
        maxed = maxed_response.json()
        self.assertEqual("available", maxed["status"])
        self.assertEqual(3, maxed["requirements"]["max_claims"])

        denied = (
            await self.client.post(
                "/api/workbench/tasks/eligibility-preview",
                headers=self.operator,
                json={"required_capabilities": ["missing_capability"]},
            )
        ).json()
        self.assertEqual("none", denied["status"])
        self.assertEqual(0, denied["eligible_count"])
        self.assertTrue(
            any(
                reason["code"] == "missing_capabilities"
                for reason in denied["reasons"]
            )
        )

        invalid = await self.client.post(
            "/api/workbench/tasks/eligibility-preview",
            headers=self.operator,
            json={"required_capabilities": "ui_design"},
        )
        self.assertEqual(400, invalid.status_code, invalid.text)
        self.assertEqual(
            "invalid_task_requirements", invalid.json()["error"]["code"]
        )
        for bad_claims in (-1, "2", True):
            bad_max = await self.client.post(
                "/api/workbench/tasks/eligibility-preview",
                headers=self.operator,
                json={"max_claims": bad_claims},
            )
            self.assertEqual(400, bad_max.status_code, bad_max.text)
            self.assertEqual(
                "invalid_task_requirements", bad_max.json()["error"]["code"]
            )
        unknown = await self.client.post(
            "/api/workbench/tasks/eligibility-preview",
            headers=self.operator,
            json={"unexpected": True},
        )
        self.assertEqual(400, unknown.status_code, unknown.text)
        self.assertEqual(
            "invalid_task_requirements", unknown.json()["error"]["code"]
        )

        with self.node.store.lock:
            after_records = self.node.store.db.execute(
                "SELECT COUNT(*) FROM records"
            ).fetchone()[0]
            after_operations = self.node.store.db.execute(
                "SELECT COUNT(*) FROM operations"
            ).fetchone()[0]
        self.assertEqual((before_records, before_operations), (after_records, after_operations))
        self.assertEqual(before_snapshot, self.node.store.snapshot())

    async def test_coordinator_dispatch_route_requires_operator_and_is_idempotent(self):
        payload = {"rule": "note_task", "fields": {"body": "Coordinated task"}}
        self.assertEqual(
            401,
            (
                await self.client.post(
                    "/api/coordinator/tasks/dispatch", json=payload
                )
            ).status_code,
        )
        with self.node.store.lock:
            before = self.node.store.db.execute(
                "SELECT COUNT(*) FROM records"
            ).fetchone()[0]
        headers = {**self.operator, "X-Operation-ID": "web-dispatch-op-1"}
        response = await self.client.post(
            "/api/coordinator/tasks/dispatch", headers=headers, json=payload
        )
        self.assertEqual(200, response.status_code, response.text)
        result = response.json()
        self.assertEqual("committed", result["status"])
        self.assertEqual("web-dispatch-op-1", result["operation_id"])
        self.assertEqual("committed", result["receipt"]["status"])
        self.assertEqual(["researcher"], result["eligible_groups"])
        self.assertEqual("active_trigger", result["dispatch"]["mode"])
        self.assertTrue(result["reconcile_requested"])
        with self.node.store.lock:
            after = self.node.store.db.execute(
                "SELECT COUNT(*) FROM records"
            ).fetchone()[0]
        self.assertEqual(before + 1, after)

        replay = await self.client.post(
            "/api/coordinator/tasks/dispatch", headers=headers, json=payload
        )
        self.assertEqual(200, replay.status_code, replay.text)
        self.assertEqual(result["receipt"], replay.json()["receipt"])
        with self.node.store.lock:
            repeated = self.node.store.db.execute(
                "SELECT COUNT(*) FROM records"
            ).fetchone()[0]
        self.assertEqual(after, repeated)

        conflict = await self.client.post(
            "/api/coordinator/tasks/dispatch",
            headers=headers,
            json={"rule": "note_task", "fields": {"body": "different"}},
        )
        self.assertEqual(400, conflict.status_code, conflict.text)
        self.assertEqual("operation_conflict", conflict.json()["error"]["code"])
        with self.node.store.lock:
            conflicted = self.node.store.db.execute(
                "SELECT COUNT(*) FROM records"
            ).fetchone()[0]
        self.assertEqual(after, conflicted)

        listing = (
            await self.client.get(
                "/api/workbench/tasks",
                params={"q": "coordinated"},
                headers=self.operator,
            )
        ).json()
        self.assertEqual(["Coordinated task"], [item["title"] for item in listing["items"]])
