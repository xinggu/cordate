from __future__ import annotations
import asyncio
import contextlib
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx
import yaml

from cordate.config.sources import local_directory
from cordate.app import Node
from cordate.demo import DEMO_CAPABILITIES, run_demo
from cordate.errors import ResearchError
from cordate.host import HostClient
from cordate.scaffold import initialize_project
from cordate.web.server import create_app


class WebIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_record_detail_reports_confirmed_handoffs_by_source(self):
        route = "/api/workbench/record-handoffs"
        receipt = await self.node.state.call("state.append", {
            "material":"proposals", "entry":{"domain":{"action":"append", "target_material":"facts"}},
        }, self.node.operator())
        self.assertEqual("committed", receipt["status"], receipt)
        ref = {"material":"proposals", "id":receipt["result"]["record_ids"][0]}
        self.assertEqual(401, (await self.client.get(route, params=ref)).status_code)
        confirmed = await self.client.get(route, params=ref, headers=self.operator)
        self.assertEqual(200, confirmed.status_code, confirmed.text)
        self.assertEqual({"items":[{"roles":{"reviewer":1}, "closed":0, "outcomes":{}, "independent":False}]},
                         confirmed.json())
        unrelated = await self.client.get(route, params={**ref,"id":"not-a-submission"}, headers=self.operator)
        self.assertEqual({"items":[]}, unrelated.json())

    async def test_conversation_page_leaves_the_writer_responsive_in_one_read_snapshot(self):
        import threading
        from cordate.runtime.history import ConversationHistory

        instance = self.node.runtime.list_instances()[0]["instance_id"]
        history = self.node.runtime.history
        history.started({"execution_id": "saved", "instance_id": instance,
                         "spec": {"requires_session_resume": True}}, "existing")
        page = ConversationHistory.page
        started, release = threading.Event(), threading.Event()

        def held(reader, *args, **kwargs):
            self.assertIsNot(reader.store.db, self.node.store.db)
            started.set()
            if not release.wait(4):
                raise TimeoutError("Conversation query blocked its event loop")
            return page(reader, *args, **kwargs)

        url = f"/api/instances/{instance}/conversations/saved"
        with patch.object(ConversationHistory, "page", new=held):
            reading = asyncio.create_task(self.client.get(url, headers=self.operator))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                history.put("saved", "next", "assistant", "later")
                self.assertTrue((await self.node.status())["state"]["ready"])
            finally:
                release.set()
                initial = await reading
        self.assertEqual(200, initial.status_code, initial.text)
        self.assertEqual(["existing"], [row["content"] for row in initial.json()["items"]])
        refreshed = await self.client.get(url, headers=self.operator, params={"since": initial.json()["revision"]})
        self.assertEqual(200, refreshed.status_code, refreshed.text)
        self.assertEqual(["later"], [row["content"] for row in refreshed.json()["items"]])

    async def test_disconnected_workbench_query_stops_its_sqlite_read_and_releases_wal(self):
        from contextlib import closing, contextmanager
        import sqlite3
        import threading
        from cordate.web import materials

        count = 640
        with self.node.store.transaction():
            for index in range(count):
                self.node.store.put_record("facts", "shared", {"id": f"node-{index:04}",
                                           "record_type": "node", "record_state": "active"})
        self.assertEqual(200, (await self.client.get("/api/workbench/graph", params={"material": "facts"},
                                                    headers=self.operator)).status_code)
        view = materials._material_view
        started, release = threading.Event(), threading.Event()
        steps = []

        def probe(_):
            steps.append(1)
            if len(steps) == 1:
                started.set()
                if not release.wait(4):
                    raise TimeoutError("Graph read did not leave its event loop responsive")
            return "unmatched label"

        @contextmanager
        def watched(store):
            with view(store) as db:
                db.create_function("workbench_probe", 1, probe)
                yield db

        inbox, sent = asyncio.Queue(), []
        await inbox.put({"type": "http.request", "body": b"", "more_body": False})
        delivered = asyncio.Event()

        async def receive():
            message = await inbox.get()
            if message["type"] == "http.disconnect":
                delivered.set()
            return message

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "http_version": "1.1", "scheme": "http", "method": "GET",
                 "path": "/api/workbench/graph", "query_string": b"material=facts&q=absent-value",
                 "headers": [(b"authorization", self.operator["Authorization"].encode())],
                 "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8765), "root_path": ""}

        def checkpoint():
            with closing(sqlite3.connect(self.node.store.path, timeout=0)) as db:
                return db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]

        with (patch.object(materials, "_material_view", watched),
              patch.object(materials, "_label", return_value=("workbench_probe(body)", []))):
            request = asyncio.create_task(self.app(scope, receive, send))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.node.store.put_local("fixture", "while-reading", {"committed": True})
                self.assertEqual(1, checkpoint())
                await inbox.put({"type": "http.disconnect"})
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(delivered.wait(), .25)
                await asyncio.sleep(0)
                self.assertFalse(request.done())
            finally:
                release.set()
                await asyncio.wait_for(request, 4)
        self.assertLess(len(steps), count)
        self.assertEqual(0, checkpoint())
        self.assertEqual([499], [m["status"] for m in sent if m["type"] == "http.response.start"])

    async def test_cancelled_cold_graph_query_rolls_back_its_current_index_batch(self):
        import threading
        from cordate.web import materials

        self.node.store.put_record("facts", "shared", {"id": "first", "record_type": "node",
                                   "record_state": "active"})
        build = materials._graph_index_batch
        started, release = threading.Event(), threading.Event()
        reads = []

        def hold(value):
            reads.append(value)
            if len(reads) == 1:
                started.set()
                if not release.wait(4):
                    raise TimeoutError("Cold index build did not leave its event loop responsive")
            return value

        def gated(db):
            saved = db.execute("SELECT 1 FROM local WHERE namespace='graph_index' AND key='building'").fetchone()
            if saved is None:
                return build(db)
            db.execute("INSERT INTO local VALUES('fixture','unfinished-batch','true')")
            db.create_function("hold_batch", 1, hold)
            db.execute("""WITH RECURSIVE rows(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM rows WHERE n<3000)
                          SELECT sum(hold_batch(n)) FROM rows""").fetchone()
            return build(db)

        with patch.object(materials, "_graph_index_batch", side_effect=gated):
            request = asyncio.create_task(self.client.get("/api/workbench/graph", headers=self.operator,
                                                           params={"material": "facts"}))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                for _ in range(2):
                    request.cancel()
                    await asyncio.sleep(0)
                self.assertFalse(request.done())
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(request, 4)
        self.assertLess(len(reads), 3000)
        self.assertIsNone(self.node.store.get_local("fixture", "unfinished-batch"))
        self.assertIsNotNone(self.node.store.get_local("graph_index", "building"))
        retried = await self.client.get("/api/workbench/graph", headers=self.operator, params={"material": "facts"})
        self.assertEqual(200, retried.status_code, retried.text)
        self.assertEqual(["first"], retried.json()["matches"])
        self.assertIsNone(self.node.store.get_local("graph_index", "building"))

    async def test_workbench_material_pages_recheck_read_grants_after_sqlite_worker(self):
        import threading
        from cordate.web import materials

        status_material = next(name for name, schema in self.node.config.states.items()
                               if schema["scope"] == "shared" and schema.get("status_values"))
        denied = {"facts", status_material}
        retained = next(name for name, schema in self.node.config.states.items()
                        if schema["scope"] == "shared" and name not in denied)
        self.node.store.put_record("facts", "shared", {"id": "revoked", "record_type": "node",
                                   "record_state": "active", "domain": {"title": "Before revocation"}})
        self.node.store.put_record(status_material, "shared", {"id": "hidden-status", "record_type": "item",
                                   "record_state": "active", "status": "hidden"})
        for worker, endpoint, params in (
            ("graph_page", "/api/workbench/graph", {"material": "facts"}),
            ("status_page", "/api/workbench/material-status", {"material": status_material}),
            ("overview", "/api/workbench/overview", {}),
        ):
            with self.subTest(worker=worker):
                policy = "node_policy:" + self.node.config.node_id
                self.node.store.put_shared(policy, None)
                barrier, release = threading.Event(), threading.Event()
                read = getattr(materials, worker)

                def hold(*args, **kwargs):
                    barrier.set()
                    if not release.wait(4):
                        raise TimeoutError("Workbench query did not release its event loop")
                    return read(*args, **kwargs)

                with patch.object(materials, worker, side_effect=hold):
                    request = asyncio.create_task(self.client.get(endpoint, headers=self.operator, params=params))
                    try:
                        self.assertTrue(await asyncio.to_thread(barrier.wait, 2))
                        self.node.store.put_shared(policy, {"roles": [], "materials": {retained: {"read": True}}})
                    finally:
                        release.set()
                        response = await request
                if worker == "overview":
                    self.assertEqual(200, response.status_code, response.text)
                    self.assertEqual({retained}, set(response.json()["materials"]))
                else:
                    self.assertEqual(403, response.status_code, response.text)
                    self.assertEqual("permission_denied", response.json()["error"]["code"])

    async def test_hidden_material_stays_available_to_state_clients(self):
        path = "states/facts.yaml"
        await self.node.edit_config({path: self.node.config.read_text(path) + "\nshow_in_web: false\n"},
                                    self.node.config.version)
        args = {"material": "facts"}
        for endpoint in ("graph", "material-status"):
            response = await self.client.get("/api/workbench/" + endpoint, params=args, headers=self.operator)
            self.assertEqual("not_found_or_not_visible", response.json()["error"]["code"])
        overview = await self.client.get("/api/workbench/overview", headers=self.operator)
        self.assertNotIn("facts", overview.json()["materials"])
        for action in ("describe", "query"):
            result = await self.client.post("/api/state/" + action, json=args, headers=self.operator)
            self.assertEqual(200, result.status_code, result.text)
            if action == "describe":
                self.assertFalse(result.json()["show_in_web"])

    async def test_graph_neighbor_pages_round_trip_through_workbench(self):
        path = "/api/workbench/graph"
        params = {"material": "facts", "focus": "hub"}
        def ref(key):
            return {"material": "facts", "id": key}
        def node(key):
            return {"id": key, "record_state": "active", "record_type": "node", "domain": {}}
        # The relation type is free text. The cursor must round-trip without URL length limits.
        long_type = "关系" * 6000
        with self.node.store.transaction():
            self.node.store.put_record("facts", "shared", node("hub"))
            for i in range(50):
                key = f"n-{i:02}"
                self.node.store.put_record("facts", "shared", node(key))
                edge = dict(node(f"e-{i}"), record_type="edge",
                            relation={"from": ref("hub"), "to": ref(key), "type": long_type if i == 47 else "r"})
                self.node.store.put_record("facts", "shared", edge)
        first = await self.client.get(path, params=params, headers=self.operator)
        self.assertEqual(200, first.status_code, first.text[:200])
        cursor = first.json()["neighbor_cursor"]
        self.assertEqual(["n-47", long_type, 0], cursor)
        fetch = self.client.post
        self.assertEqual(401, (await fetch(path, params=params, json=cursor)).status_code)
        second = await fetch(path, params=params, headers=self.operator, json=cursor)
        self.assertEqual(200, second.status_code, second.text[:200])
        self.assertIsNone(second.json()["neighbor_cursor"])
        self.assertEqual(["n-48", "n-49"], [r["relation"]["to"]["id"] for r in second.json()["items"]
                                            if r["record_type"] == "edge"])
        invalid = await fetch(path, params={"material": "facts"}, headers=self.operator, json=cursor)
        self.assertEqual("invalid_cursor", invalid.json()["error"]["code"])

    async def test_unreadable_workspace_catalog_blocks_then_recovers_after_restore(self):
        from cordate.spaces import CATALOG
        path = self.project / CATALOG
        saved = path.read_bytes()
        try:
            path.write_text("[]")
            async with asyncio.timeout(4):
                while self.node.runtime.configuration_error is None:
                    await asyncio.sleep(.025)
            self.assertEqual("invalid_workspace", self.node.config_error["code"])
        finally:
            path.write_bytes(saved)
        async with asyncio.timeout(4):
            while self.node.runtime.configuration_error is not None:
                await asyncio.sleep(.025)

    async def test_edit_during_startup_is_seen_by_first_watch_pass(self):
        from cordate.runtime import Runtime
        root = Path(self.temp.name) / "second-project"
        config = initialize_project(root, template="demo")
        prompt = next((local_directory(root)/"prompts").glob("*.md"))
        relative = "prompts/" + prompt.name
        updated = prompt.read_bytes() + b"\nA local startup edit.\n"
        original = Runtime.reconcile
        changed = False
        async def change_after_load(runtime, **options):
            nonlocal changed
            result = await original(runtime, **options)
            if runtime.config.root == config.root and not changed:
                changed = True
                prompt.write_bytes(updated)
            return result
        with patch.object(Runtime, "reconcile", change_after_load):
            async with Node(root,auto_drive=False) as other:
                self.assertTrue(changed)
                async with asyncio.timeout(4):
                    while other.config._files[relative] != updated:
                        await asyncio.sleep(.025)

    async def test_watcher_detects_equal_size_and_mtime_replacement(self):
        import os
        path = next((local_directory(self.project)/"prompts").glob("*.md"))
        relative = "prompts/" + path.name
        original = path.read_bytes()
        stat = path.stat()
        version = self.node.config.version
        replacement = self.project/"replacement.tmp"
        updated = b"p" * len(original)
        replacement.write_bytes(updated)
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        replacement.replace(path)
        async with asyncio.timeout(4):
            while self.node.config.version == version:
                await asyncio.sleep(.025)
        self.assertEqual(updated,self.node.config._files[relative])

    async def test_event_cursor_from_previous_node_returns_buffer_immediately(self):
        event = await self.node.events.emit("test_restart", {"text":"first after restart"})
        cursor = event["sequence"] + 100
        page = (await self.client.get("/api/events",params={"after":cursor},
                                     headers=self.operator)).json()
        self.assertTrue(page["truncated"])
        self.assertEqual(event,page["items"][-1])
        self.assertEqual(page, await asyncio.wait_for(self.node.events.wait(cursor, timeout=5), 0.5))

    async def test_create_role_writes_prompt_and_permissions_without_starting_an_instance(self):
        before = self.node.config
        key = "source_verifier"
        data = {"name":key, "instructions":"逐条核对出处。",
                "materials":{"discussion":{"read":True,"append":True}}, "expected_version":before.version}
        path = "/api/config/roles"
        self.assertEqual(401, (await self.client.post(path,json=data)).status_code)
        conflicting = await self.client.post(path,json={**data,"id":"other"},headers=self.operator)
        self.assertEqual("invalid_role",conflicting.json()["error"]["code"])
        created = await self.client.post(path,json=data,headers=self.operator)
        self.assertEqual(200,created.status_code,created.text)
        current = self.node.config
        self.assertEqual(before.groups,current.groups)
        self.assertEqual(["append"],current.characters[key]["permissions"]["write"]["discussion"]["actions"])
        self.assertEqual(data["instructions"],current.read_text("prompts/"+key+".md"))
        stale = await self.client.post(path,json={**data,"id":"other"},headers=self.operator)
        self.assertEqual(409,stale.status_code)
        duplicate = await self.client.post(path,json={**data,"expected_version":current.version,
                                                       "instructions":"覆盖"},headers=self.operator)
        self.assertEqual("role_exists",duplicate.json()["error"]["code"])
        self.assertEqual(data["instructions"],self.node.config.read_text("prompts/"+key+".md"))

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name) / "project"
        initialize_project(self.project, template="demo")
        self.node = await Node(
            self.project, auto_drive=False, mcp_endpoint="http://127.0.0.1:8765/mcp"
        ).start()
        self.app = create_app(self.node, manage_lifecycle=False)
        self.transport = httpx.ASGITransport(app=self.app)
        self.client = httpx.AsyncClient(
            base_url="http://127.0.0.1:8765", transport=self.transport
        )
        self.operator = {
            "Authorization": "Bearer " + self.node.auth.token_file.read_text().strip()
        }

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.node.close()
        self.temp.cleanup()

    async def test_two_material_switches_enforce_changes_and_preserve_template_limits(self):
        self.assertEqual((await self.client.get("/api/config/permissions")).status_code, 401)
        response = await self.client.get("/api/config/permissions", headers=self.operator)
        view = response.json()
        role = "researcher"
        url = "/api/config/permissions/" + role
        matrix = view["roles"][role]
        before = copy.deepcopy(self.node.config.characters[role]["permissions"])
        material = next(m for m in matrix if matrix[m]["write"])
        matrix[material]["write"] = False
        payload = {"expected_version": view["version"], "materials": matrix}
        self.assertEqual((await self.client.post(url, json=payload)).status_code, 401)
        bad = copy.deepcopy(payload)
        bad["materials"][material]["read"] = "true"
        self.assertEqual((await self.client.post(url, json=bad, headers=self.operator)).status_code, 400)
        saved = await self.client.post(url, json=payload, headers=self.operator)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotIn(material, self.node.config.characters[role]["permissions"].get("write", {}))
        self.assertEqual((await self.client.post(url, json=payload, headers=self.operator)).status_code, 409)
        matrix[material]["write"] = True
        payload["expected_version"] = self.node.config.version
        restored = await self.client.post(url, json=payload, headers=self.operator)
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(before, self.node.config.characters[role]["permissions"])

    async def test_local_view_reads_shared_records_without_granting_operator_access(self):
        observer = create_app(self.node, manage_lifecycle=False, local_view=True)
        url = "http://127.0.0.1:8765"
        self.assertEqual((await self.client.get("/api/view/status")).status_code, 401)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=observer), base_url=url) as c:
            self.assertEqual((await c.get("/api/view/status")).json()["node_id"], self.node.config.node_id)
            materials = (await c.post("/api/view/state/describe", json={})).json()["materials"]
            self.assertTrue(materials)
            self.assertTrue(all(m["scope"] == "shared" for m in materials))
            self.assertTrue(all(set(m["allowed_actions"]) <= {"query", "get"} for m in materials))
            query = await c.post("/api/view/state/query", json={"material": materials[0]["material"]})
            self.assertEqual(query.status_code, 200, query.text)
            self.assertEqual((await c.post("/api/view/state/append", json={})).status_code, 403)
            self.assertEqual((await c.post("/api/project/control", json={"action":"resume"})).status_code, 401)
            self.assertEqual((await c.get("/api/config")).status_code, 401)
            for headers in ({"Host":"remote.example:8765"}, {"Forwarded":"for=192.0.2.1"},
                            {"X-Forwarded-For":"127.0.0.1"}, {"Sec-Fetch-Site":"cross-site"}):
                self.assertEqual((await c.get("/api/view/status", headers=headers)).status_code, 401)
        remote = httpx.ASGITransport(app=observer, client=("192.0.2.8", 4321))
        async with httpx.AsyncClient(transport=remote, base_url=url) as c:
            self.assertEqual((await c.get("/api/view/status")).status_code, 401)

    async def test_local_browser_management_session(self):
        app = create_app(self.node, manage_lifecycle=False, local_view=True)
        url = "http://127.0.0.1:8765"
        headers = {"Origin": url, "Sec-Fetch-Site": "same-origin", "X-Workbench-Client": "browser"}
        path = "/api/workbench/session"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=url) as client:
            with patch("cordate.web.server.is_owner_browser", return_value=False):
                self.assertEqual((await client.post(path, headers=headers)).status_code, 401)
            with patch("cordate.web.server.is_owner_browser", return_value=True):
                for bad in ({"Sec-Fetch-Site": "same-site"}, {"X-Forwarded-For": "127.0.0.1"},
                            {"Origin": "http://localhost:8765"}, {"X-Workbench-Client": ""}):
                    self.assertEqual((await client.post(path, headers=headers | bad)).status_code, 401)
                self.assertEqual((await self.client.post(path, headers=headers)).status_code, 401)
                remote_transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 3000))
                async with httpx.AsyncClient(transport=remote_transport, base_url=url) as remote:
                    self.assertEqual((await remote.post(path, headers=headers)).status_code, 401)
                response = await client.post(path, headers=headers)
            self.assertEqual(response.status_code, 200)
            session = response.json()["session"]
            auth = {"X-Workbench-Session": session, "Sec-Fetch-Site": "same-origin"}
            self.assertEqual((await client.get("/api/config", headers=auth)).status_code, 200)
            self.assertEqual((await client.get("/api/config", headers=auth | {"Host": "localhost:8765"})).status_code, 401)
            self.assertEqual((await client.get("/api/config", headers=auth | {"Via": "proxy"})).status_code, 401)
            self.assertEqual((await client.post("/api/config", json={}, headers=auth)).status_code, 401)
            self.assertEqual((await client.get("/api/config", headers={"Authorization": "Bearer " + session})).status_code, 401)
            result = await client.request("DELETE", path, headers=auth | {"Origin": url})
            self.assertEqual(result.status_code, 200)
            self.assertEqual((await client.get("/api/config", headers=auth)).status_code, 401)

    async def register(
        self, name="test-host", model="demo-model", instant_message=False
    ):
        response = await self.client.post(
            "/api/hosts",
            headers=self.operator,
            json={
                "name": name,
                "model": model,
                "capabilities": {
                    **{
                        k: v
                        for k, v in DEMO_CAPABILITIES.items()
                        if k not in {"model", "model_admission"}
                    },
                    "instant_message": instant_message,
                },
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_host_scheduling_view_preserves_slots_and_unreleased_instances(self):
        registration = await self.register()
        template = self.node.runtime.list_instances()[0]
        async with self.node.runtime._lock:
            for iid, extras in (("old", {}), ("slot", {"slot":5}), ("releasing", {"pending_release":"op"})):
                self.node.store.put_local("instances",iid,{**template, "instance_id":iid, "status":"closed",
                                                           "slot":None, **extras})
            async with HostClient("http://127.0.0.1:8765", registration["token"], transport=self.transport) as host:
                complete = {row["instance_id"] for row in await host.instances()}
                scheduled = {row["instance_id"] for row in await host.instances(include_history=False)}
        self.assertEqual({"old"},complete - scheduled)
        self.assertTrue({"slot","releasing"} <= scheduled)

    async def test_host_clock_reports_and_checkpoint_use_the_bound_owner_and_active_time(self):
        registration = await self.register()
        other = await self.register(name="other-time-host")
        url = "http://127.0.0.1:8765"
        async with HostClient(url, registration["token"], transport=self.transport) as host:
            unit = await host.prepare((await host.instances())[0]["instance_id"])
            self.assertEqual(60, unit.spec["limits"]["execution_time_limit"])
            with patch("cordate.runtime.engine.time") as clock:
                clock.monotonic.return_value = 100
                self.assertTrue(await unit.claim_start())
                await unit.started("worker:clock")
                clock.monotonic.return_value = 110
                await unit.report("usage", paused=True)
                route = "/api/host/executions/"+unit.execution_id+"/checkpoint"
                with patch.object(self.node.state,"control_snapshot",side_effect=AssertionError("read another host's state")):
                    denied = await self.client.get(route,headers={"Authorization":"Bearer "+other["token"]})
                self.assertEqual("permission_denied",denied.json()["error"]["code"])
                with self.assertRaises(ResearchError) as paused:
                    await unit.checkpoint()
                self.assertEqual("execution_paused",paused.exception.code)
                clock.monotonic.return_value = 4110
                await unit.report("usage", paused=False)
                clock.monotonic.return_value = 4159
                await unit.usage(1,5)
                with patch.object(self.node.store,"execution_record",side_effect=AssertionError("read prompt during checkpoint")):
                    self.assertTrue((await unit.checkpoint())["allowed"])
                    clock.monotonic.return_value = 4160
                    with self.assertRaises(ResearchError) as expired:
                        await unit.checkpoint()
                self.assertEqual("round_limit",expired.exception.code)
                await unit.finish(tokens=2,execution_seconds=7)
            self.assertEqual(7,(await self.node.state.control_snapshot("budget"))["budget"]["used_seconds"])

    async def test_authenticated_controller_and_model_scopes_are_separate(self):
        self.assertEqual((await self.client.get("/api/status")).status_code, 401)
        registered = await self.register()
        async with HostClient(
            "http://127.0.0.1:8765", registered["token"], transport=self.transport
        ) as host:
            instances = await host.instances()
            execution = await host.prepare(instances[0]["instance_id"])
            self.assertTrue(await execution.claim_start())
            await execution.started("test-backend:1", "test-session:1")
            result = await execution.invoke(
                "state.query",
                {"material": "tasks", "limit": 10},
                call_id="provider-call-1",
            )
            self.assertEqual(result["status"], "completed")
            duplicate = await execution.invoke(
                "state.query",
                {"material": "tasks", "limit": 10},
                call_id="provider-call-1",
            )
            self.assertEqual(result, duplicate)
            headers = {"Authorization": "Bearer " + execution.token}
            self.assertEqual(
                (await self.client.get("/api/status", headers=headers)).status_code, 401
            )
            self.assertEqual(
                (
                    await self.client.post(
                        "/api/host/executions/" + execution.execution_id + "/report",
                        headers=headers,
                        json={
                            "kind": "finished",
                            "report_seq": 99,
                            "usage": {"tokens": 0, "execution_seconds": 0},
                        },
                    )
                ).status_code,
                401,
            )
            denied = await execution.invoke(
                "state.append",
                {"material": "tasks", "entry": {"domain": {}}},
                call_id="provider-call-2",
            )
            self.assertEqual(denied["status"], "failed")
            recovered = await host.recover(execution.execution_id)
            self.assertEqual(recovered.sequence, execution.sequence)

    async def test_pending_network_report_limits_draft_diagnostics_to_readable_materials(self):
        store = self.node.store
        for op, cmd in (("shown", {"kind":"state","args":{"material":"discussion"}}),
                        ("hidden",{"kind":"state","args":{"material":"other"}}),
                        ("bill",  {"kind":"control","command":{"kind":"settle"}})):
            store.register_operation(op, cmd)
            store.put_local("network_outbox", op, {"type":"accounting" if op == "bill" else "append"})
        for op in ("shown","hidden"):
            store.note_deferred_draft(op, "content_not_ready")
        before = store.db.total_changes
        store.note_deferred_draft("shown", "content_not_ready")
        self.assertEqual(before, store.db.total_changes)
        self.assertEqual(401, (await self.client.get("/api/network/pending")).status_code)
        with patch.object(self.node.state, "readable_materials", return_value={"discussion":{}}):
            response = await self.client.get("/api/network/pending", headers=self.operator)
        self.assertEqual(200, response.status_code)
        self.assertEqual([store.operation("bill"), {**store.operation("shown"), "last_deferred_code":"content_not_ready"}],
                         response.json()["items"])

    async def test_independent_workbenches_cannot_both_save_the_same_node_profile_snapshot(self):
        import threading
        expected = self.node.local_profile()
        uid = self.node.node_info.uid
        apps = [self.app, create_app(self.node, manage_lifecycle=False)]
        choices = [{"display_name":"Lab A","owner_name":"First"}, {"display_name":"Lab B","owner_name":"Second"}]
        ready = threading.Barrier(2, timeout=5)
        update = self.node.node_info.update
        def simultaneous(*args, **kwargs):
            ready.wait()
            return update(*args, **kwargs)
        async def submit(app, profile):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
                reply = await client.post("/api/workbench/node-profile", headers=self.operator,
                                          json={"expected":expected,"profile":profile})
                return reply.status_code, reply.json()
        with patch.object(self.node.node_info, "update", side_effect=simultaneous):
            replies = await asyncio.gather(*(asyncio.to_thread(asyncio.run, submit(app, profile))
                                             for app, profile in zip(apps, choices)))
        self.assertCountEqual([200,409], [code for code, _ in replies])
        winner = next(body["profile"] for code, body in replies if code == 200)
        self.assertEqual("version_conflict", next(body["error"]["code"] for code, body in replies if code == 409))
        self.assertEqual(winner, self.node.local_profile())
        self.assertEqual(uid, self.node.node_info.read()["uid"])

    async def test_node_profile_reports_a_full_disk_and_preserves_the_previous_card(self):
        import errno
        expected = self.node.local_profile()
        uid = self.node.node_info.uid
        data = {"expected":expected, "profile":{"display_name":"After recovery"}}
        with patch("cordate.node_info.atomic_write", side_effect=OSError(errno.ENOSPC, "full")):
            reply = await self.client.post("/api/workbench/node-profile", headers=self.operator, json=data)
        self.assertEqual(507, reply.status_code)
        self.assertEqual("insufficient_storage", reply.json()["error"]["code"])
        self.assertEqual(expected, self.node.local_profile())
        self.assertEqual(uid, self.node.node_info.read()["uid"])
        saved = await self.client.post("/api/workbench/node-profile", headers=self.operator, json=data)
        self.assertEqual({"profile":data["profile"]}, saved.json())

    async def test_material_status_http_restarts_a_stale_filter_and_accepts_existing_cursors(self):
        material_file = "states/tasks.yaml"
        material = {**self.node.config.source_document(material_file), "offline_append":True}
        await self.node.edit_config({material_file:yaml.safe_dump(material)}, self.node.config.version)
        phase = self.node.config.states["tasks"]["initial_status"]
        def item(n):
            return {"id":f"status-fixture-{n:03d}","record_state":"active","record_type":"item","status":phase,"domain":{}}
        with self.node.store.transaction():
            for n in range(47):
                self.node.store.put_record("tasks","shared",item(n))
        route = "/api/workbench/material-status"
        base = {"material":"tasks","status":phase,"q":"status-fixture-"}
        first = (await self.client.get(route,params=base,headers=self.operator)).json()
        second = (await self.client.get(route,params={**base,**first["cursor"]},headers=self.operator)).json()
        self.assertEqual(47, len({r["id"] for r in first["items"]+second["items"]}))
        self.assertEqual(first["counts"], second["counts"])
        params = {**base,**first["cursor"],"version":first["version"]}
        unchanged = (await self.client.get(route,params=params,headers=self.operator)).json()
        self.assertEqual(second["items"],unchanged["items"])
        self.assertNotIn("counts",unchanged)
        self.node.store.put_record("tasks","shared",item(99))
        updated = (await self.client.get(route,params=params,headers=self.operator)).json()
        self.assertTrue(updated["reset"])
        self.assertEqual("status-fixture-099",updated["items"][0]["id"])
        self.assertEqual(first["total"] + 1, updated["total"])

        self.node.store.register_operation("offline-task", {"owner":"shared","operation_id":"offline-task"})
        self.node.store.put_local("network_outbox","offline-task",{"type":"append","material":"tasks","record":item(100)})
        params.update(updated["cursor"],version=updated["version"])
        with_draft = (await self.client.get(route,params=params,headers=self.operator)).json()
        self.assertTrue(with_draft["reset"])
        self.assertEqual(updated["total"]+1,with_draft["total"])
        self.assertEqual("status-fixture-100",with_draft["items"][0]["id"])
        self.node.store.save_receipt("offline-task",{"status":"rejected","operation_id":"offline-task"})
        params.update(with_draft["cursor"],version=with_draft["version"])
        settled = (await self.client.get(route,params=params,headers=self.operator)).json()
        self.assertTrue(settled["reset"])
        self.assertEqual(updated["items"],settled["items"])
        self.assertEqual(updated["counts"],settled["counts"])

    async def test_host_polling_never_issues_tool_credentials_and_ended_recovery_can_settle(self):
        registration = await self.register()
        other = await self.register(name="other-controller")
        url = "http://127.0.0.1:8765"
        async with (HostClient(url, registration["token"], transport=self.transport) as host,
                    HostClient(url, other["token"], transport=self.transport) as stranger):
            unit = await host.prepare((await host.instances())[0]["instance_id"])
            self.assertTrue(await unit.claim_start())
            await unit.started("original-worker")
            eid = unit.execution_id
            def credentials():
                return self.node.store.db.execute("SELECT COUNT(*) FROM local WHERE namespace='auth_execution'").fetchone()[0]
            active = credentials()
            with self.assertRaises(ResearchError) as denied:
                await stranger.execution_status(eid)
            self.assertEqual("permission_denied", denied.exception.code)
            for _ in range(20):
                self.assertEqual({"execution_id":eid, "status":"running", "model":unit.spec["model"]},
                                 await host.execution_status(eid))
            self.assertEqual(active, credentials())
            await unit.finish(output="original result")
            for _ in range(20):
                self.assertEqual("finished", (await host.execution_status(eid))["status"])
            recovered = await host.recover(eid)
            self.assertIsNone(recovered.token)
            with self.assertRaises(ResearchError) as ended:
                await recovered.invoke("state.query", {"material":"tasks"}, call_id="closed")
            self.assertEqual("execution_finished", ended.exception.code)
            await recovered.finish(tokens=5, execution_seconds=1)
            self.assertEqual(5, (await self.node.state.control_snapshot())["budget"]["used_tokens"])
            self.assertEqual(0, credentials())

    async def test_desktop_final_report_survives_loss_before_and_after_node_commit(self):
        from contextlib import AsyncExitStack
        from unittest.mock import AsyncMock, Mock
        from cordate import desktop_plugin as desktop

        registration = await self.register()
        private = Path(self.temp.name) / "desktop"
        private.mkdir()
        (private / "desktop-host.json").write_text(json.dumps(registration))
        url = "http://127.0.0.1:8765"
        binding_path = private / "binding.json"
        async with AsyncExitStack() as stack:
            host = await stack.enter_async_context(HostClient(url, registration["token"], transport=self.transport))
            self.assertEqual(401, (await self.client.get("/api/view/status")).status_code)
            iid = (await host.instances(include_history=False, ready_only=True))[0]["instance_id"]
            execution = await host.prepare(iid)
            self.assertTrue(await execution.claim_start())
            eid = execution.execution_id
            binding_path.write_text(json.dumps(dict(private_directory=str(private), url=url, model=execution.spec["model"])))
            final = {"reason":"completed", "ended_confirmed":True, "output":"verified final answer",
                     "session_id":"thread-one", "usage":{"tokens":17,"execution_seconds":1.25}}
            async def local_worker(spec, ctx):
                await ctx.emit({"type":"started", "handle":"child-1", "session_id":"thread-one"})
                try:
                    await ctx.record_usage(spec, "request-1", {"total":17})
                except httpx.ConnectError:
                    pass  # The local worker still has its terminal receipt.
                return final
            adapter = Mock(run=AsyncMock(side_effect=local_worker), close=AsyncMock(), capabilities=AsyncMock(return_value={}))
            reports, meters = [], []
            original = HostClient._request
            async def interrupt(client, method, path, body=None):
                if body and body.get("kind") == "model_usage":
                    meters.append(copy.deepcopy(body))
                    if len(meters) <= 3:
                        raise httpx.ConnectError("observation not delivered")
                if body and body.get("kind") == "finished" and body.get("ended_confirmed") is True:
                    reports.append(copy.deepcopy(body))
                    if len(reports) == 1:
                        raise httpx.ConnectError("offline before delivery")
                reply = await original(client, method, path, body)
                if body and body.get("kind") == "finished" and len(reports) == 2:
                    raise httpx.ReadTimeout("reply lost after commit")
                return reply
            def local_client(url, token):
                return HostClient(url, token, transport=self.transport)
            with (patch.object(desktop,"_backend",return_value=adapter),
                  patch.object(desktop,"HostClient",side_effect=local_client),
                  patch.object(HostClient,"_request",new=interrupt)):
                try:
                    await desktop.run_round(binding_path, eid)
                except httpx.TransportError:
                    pass
                pending = private / "desktop-pending" / (eid+".json")
                self.assertTrue(pending.is_file(), "confirmed output must survive the first failed POST")
                self.assertEqual(0, pending.stat().st_mode & 0o077)
                self.assertNotIn(registration["token"], pending.read_text())
                self.assertEqual("running", self.node.runtime.get_execution(eid)["status"])
                await self.node.close()
                await self.node.start()
                self.assertEqual("unknown", self.node.runtime.get_execution(eid)["status"])
                await self.node.state.submit_control_change({"kind":"project_status", "status":"paused"})
                with self.assertRaises(httpx.ConnectError):
                    await desktop._deliver_receipt(pending, host, registration["host_id"])
                self.assertEqual("unknown", self.node.runtime.get_execution(eid)["status"])
                with self.assertRaises(httpx.ReadTimeout):
                    await desktop._deliver_receipt(pending, host, registration["host_id"])
                self.assertTrue(pending.exists())
                self.assertEqual("finished", self.node.runtime.get_execution(eid)["status"])
                after_commit = self.node.runtime._instance(iid)
                self.assertEqual([], await host.instances(include_history=False, ready_only=True))
                # Start a fresh scheduler with the project paused. Recovery must run
                # independently of work admission or loading a model adapter.
                with patch.object(desktop, "_backend", side_effect=AssertionError("unexpected adapter creation")):
                    scheduler = asyncio.create_task(desktop.serve_rounds(binding_path))
                    try:
                        async with asyncio.timeout(3):
                            while pending.exists():
                                await asyncio.sleep(0.01)
                    finally:
                        scheduler.cancel()
                        await asyncio.gather(scheduler, return_exceptions=True)
                    await desktop.run_round(binding_path, eid)
            self.assertFalse(pending.exists())
            self.assertEqual([reports[0]] * 3, reports)
            self.assertEqual([meters[0]] * 6, meters)
            self.assertEqual(reports[0]["report_seq"] - 1, meters[0]["report_seq"])
            receipt = json.loads((private / "desktop-work" / eid / "receipt.json").read_text())
            self.assertEqual(final["output"], receipt["output"])
            self.assertEqual(final["usage"], receipt["usage"])
            self.assertEqual(meters[0], receipt["preceding_report"])
            self.assertNotIn("observation_error", receipt)
            usage_response = await self.client.get("/api/workbench/model-usage", headers=self.operator)
            model = next(row for row in usage_response.json()["models"] if row["model"] == execution.spec["model"])
            self.assertEqual((17, 1, 1), (model["total"], model["requests"], model["rounds"]))
            self.assertTrue(self.node.runtime.get_execution(eid)["advanced"])
            self.assertEqual(after_commit, self.node.runtime._instance(iid))
            self.assertEqual(17, (await self.node.state.control_snapshot())["budget"]["used_tokens"])
            adapter.run.assert_awaited_once()

    async def test_mcp_protocol_identity_and_stable_request_ids(self):
        registration = await self.register()
        async with HostClient(
            "http://127.0.0.1:8765", registration["token"], transport=self.transport
        ) as host:
            execution = await host.prepare((await host.instances())[0]["instance_id"])
            await execution.claim_start()
            await execution.started("test-mcp", "session-mcp")
            headers = {
                "Authorization": "Bearer " + execution.token,
                "Accept": "application/json, text/event-stream",
            }
            response = await self.client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
            self.assertEqual(response.status_code, 200)
            headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
            headers["MCP-Protocol-Version"] = "2025-06-18"
            initialized = await self.client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            self.assertEqual(initialized.status_code, 202)
            with patch.object(self.node.store, "put_local", wraps=self.node.store.put_local) as write:
                duplicate = await self.client.post(
                    "/mcp",
                    headers=headers,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                )
                self.assertEqual(202, duplicate.status_code)
                write.assert_not_called()
            listed = await self.client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            names = {x["name"] for x in listed.json()["result"]["tools"]}
            self.assertIn("state__query", names)
            self.assertNotIn("state__append", names)
            self.assertNotIn("report_execution", names)
            payload = {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "state__query", "arguments": {"material": "tasks"}},
            }
            first = (
                await self.client.post("/mcp", headers=headers, json=payload)
            ).json()
            second = (
                await self.client.post("/mcp", headers=headers, json=payload)
            ).json()
            self.assertEqual(first, second)
            self.assertFalse(first["result"]["isError"])
            payload["params"]["arguments"]["principal"] = {"admin": True}
            bad = (await self.client.post("/mcp", headers=headers, json=payload)).json()
            self.assertTrue(bad["result"]["isError"])
            blocked = await self.client.post(
                "/mcp",
                headers={**headers, "Origin": "https://untrusted.example"},
                json=payload,
            )
            self.assertEqual(blocked.status_code, 403)
            self.assertEqual(
                (
                    await self.client.post("/mcp", headers=self.operator, json=payload)
                ).status_code,
                401,
            )

    async def test_delayed_mcp_initialize_cannot_create_session_for_finished_execution(self):
        registration = await self.register()
        async with HostClient(
            "http://127.0.0.1:8765", registration["token"], transport=self.transport
        ) as host:
            execution = await host.prepare((await host.instances())[0]["instance_id"])
            self.assertTrue(await execution.claim_start())
            await execution.started("fixture-delayed-initialize")
            headers = {"Authorization": "Bearer " + execution.token}
            receiving, release = asyncio.Event(), asyncio.Event()

            async def paused_body():
                receiving.set()
                await release.wait()
                yield b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'

            pending = asyncio.create_task(self.client.post("/mcp", headers=headers, content=paused_body()))
            try:
                await asyncio.wait_for(receiving.wait(), 2)
                finished = await execution.finish(tokens=1, execution_seconds=1)
                self.assertEqual("finished", finished["status"])
            finally:
                release.set()
                response = await asyncio.wait_for(pending, 2)
            self.assertEqual(401, response.status_code)
            self.assertNotIn("Mcp-Session-Id", response.headers)
            self.assertEqual({}, self.node.store.list_local("mcp_sessions"))

    async def test_delayed_mcp_notification_and_http_tool_observe_host_rotation(self):
        registration = await self.register()
        async with HostClient(
            "http://127.0.0.1:8765", registration["token"], transport=self.transport
        ) as host:
            execution = await host.prepare((await host.instances())[0]["instance_id"])
            self.assertTrue(await execution.claim_start())
            await execution.started("fixture-delayed-notification")
            headers = {"Authorization": "Bearer " + execution.token}
            initial = await self.client.post("/mcp", headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(200, initial.status_code)
            sid = initial.headers["mcp-session-id"]
            receiving_notice, receiving_tool, release = (asyncio.Event() for _ in range(3))

            async def paused_body(receiving, content):
                receiving.set()
                await release.wait()
                yield content

            notice = asyncio.create_task(self.client.post(
                "/mcp", headers={**headers, "Mcp-Session-Id": sid},
                content=paused_body(receiving_notice, b'{"jsonrpc":"2.0","method":"notifications/initialized"}'),
            ))
            tool = asyncio.create_task(self.client.post(
                "/api/execution/tools/state.query", headers={**headers, "X-Tool-Call-Id": "before-rotation"},
                content=paused_body(receiving_tool, b'{"material":"tasks","limit":1}'),
            ))
            try:
                await asyncio.wait_for(asyncio.gather(receiving_notice.wait(), receiving_tool.wait()), 2)
                rotated = await self.client.post(
                    "/api/hosts/" + registration["host_id"] + "/rotate", headers=self.operator, json={}
                )
                self.assertEqual(200, rotated.status_code)
            finally:
                release.set()
                responses = await asyncio.wait_for(asyncio.gather(notice, tool), 2)
            self.assertEqual([401, 401], [response.status_code for response in responses])
            self.assertIsNone(self.node.store.get_local("mcp_sessions", sid))

    async def test_tool_calls_reuse_narrow_authority_for_long_prompt_and_rebuild_cold_binding(self):
        instance = self.node.runtime.list_instances()[0]
        path = self.node.config.characters[instance["role_id"]]["prompt"]
        text = self.node.config.read_text(path) + "合成研究提示。" * 10000
        await self.node.edit_config({path: text}, self.node.config.version)
        registration = await self.register()
        async with HostClient("http://127.0.0.1:8765", registration["token"], transport=self.transport) as host:
            execution = await host.prepare(instance["instance_id"])
            self.assertGreater(len(execution.spec["system_prompt"].encode()), 100000)
            self.assertTrue(await execution.claim_start())
            await execution.started("fixture-tool-authority")
            headers = {"Authorization": "Bearer " + execution.token}
            initialized = await self.client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"},
            })
            headers["Mcp-Session-Id"] = initialized.headers["mcp-session-id"]
            notice = await self.client.post("/mcp", headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.assertEqual(202, notice.status_code)

            async def call_mcp(request_id):
                response = await self.client.post("/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                    "params": {"name": "state__query", "arguments": {"material": "tasks", "limit": 1}},
                })
                self.assertEqual(200, response.status_code, response.text)
                self.assertEqual("completed", response.json()["result"]["structuredContent"]["status"])

            store = self.node.store
            with patch.object(store, "execution_record", wraps=store.execution_record) as records:
                # Separately installed drivers use these original Runtime APIs.
                principal = self.node.runtime.execution_principal(execution.execution_id)
                self.assertEqual(execution.execution_id, principal.execution_id)
                self.assertIn("state.query", self.node.runtime.execution_toolset(execution.execution_id).ids)
                await call_mcp(2)
                listed = await self.client.get("/api/execution/tools", headers=headers)
                self.assertEqual(200, listed.status_code, listed.text)
                self.assertIn("state.query", {item["id"] for item in listed.json()["tools"]})
                http_result = await execution.invoke("state.query", {"material": "tasks", "limit": 1},
                                                     call_id="fixture-narrow-authority")
                self.assertEqual("completed", http_result["status"])
                records.assert_not_called()

                self.node.runtime._toolsets.pop(execution.execution_id)
                await call_mcp(3)
                records.assert_called_once_with(execution.execution_id, header=False)
            await execution.finish(tokens=0, execution_seconds=1)
            expired = await self.client.get("/api/execution/tools", headers=headers)
            self.assertEqual(401, expired.status_code)

    async def test_shared_prompt_overrides_are_isolated_and_resettable(self):
        from cordate.config.sources import template_directory
        from cordate.config import load_project

        other = self.project.parent / "other-project"
        initialize_project(other, template="demo")
        name = "prompts/researcher.md"
        base = (template_directory("research") / name).read_text()
        override = local_directory(self.project) / name
        self.assertEqual(base,override.read_text())
        self.assertFalse((self.project / "states").exists())
        self.assertTrue((self.node.store.path).exists())
        await self.node.edit_config({name: base + "\nOnly this project.\n"}, self.node.config.version)
        self.assertEqual(self.node.read_config_file(name), override.read_text())
        self.assertEqual(base, load_project(other).read_text(name))
        await self.node.edit_config({name: base}, self.node.config.version)
        self.assertEqual(base,override.read_text())
        self.assertEqual(base, load_project(self.project).read_text(name))

    async def test_resident_view_uses_slots_not_running_or_closed_status(self):
        resident = self.node.runtime.list_instances()[0]
        resident["status"] = "closed"
        self.node.store.put_local("instances", resident["instance_id"], resident)
        manual = await self.node.runtime.spawn(resident["group_id"])
        self.node.runtime._new_instance("review", task_key="test-claim", trigger={"event_id":"test", "index":0, "attempt":0})
        observer = create_app(self.node, manage_lifecycle=False, local_view=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=observer), base_url="http://127.0.0.1:8765") as client:
            seen = (await client.get("/api/view/status")).json()["instances"]
        self.assertEqual([resident["instance_id"]], [row["instance_id"] for row in seen])
        self.assertIn(manual["instance_id"], [row["instance_id"] for row in self.node.runtime.list_instances()])

    async def test_runtime_config_saves_parameters_and_can_restore_legacy_group_execution(self):
        node = self.node

        async def save(document):
            return await self.client.post("/api/config", headers=self.operator, json={
                "expected_version": node.config.version,
                "files": {"agents.yaml": yaml.safe_dump(document)},
            })

        def group(document):
            return document["deployment"]["instance_groups"]["research"]

        raw = node.config.source_document("agents.yaml")
        original_mode = node.config.resolve("research")["execution_mode"]
        group(raw)["execution"] = {"mode": "goal", "goal_duration_seconds": 90,
                                   "session": {"action": "resume"}}
        rejected = await save(raw)
        self.assertEqual((400, "group_execution_override"), (rejected.status_code, rejected.json()["error"]["code"]))
        self.assertEqual(original_mode, node.config.resolve("research")["execution_mode"])

        # Simulate an authored deployment from a version with group execution overrides.
        await node.edit_config({"agents.yaml": yaml.safe_dump(raw)}, node.config.version)
        group(raw)["count"] = 2
        group(raw)["execution"]["loop"] = {"max_cycles": None}
        saved = await save(raw)
        self.assertEqual(200, saved.status_code, saved.text)
        self.assertEqual("goal", node.config.resolve("research")["execution_mode"])
        self.assertEqual(90, node.config.resolve("research")["goal_duration_seconds"])

        group(raw)["execution"]["session"]["action"] = "new"
        rejected = await save(raw)
        self.assertEqual((400, "group_execution_override"), (rejected.status_code, rejected.json()["error"]["code"]))
        self.assertEqual({"action": "resume"}, node.config.resolve("research")["session"])

        for key in ("mode", "session"):
            del group(raw)["execution"][key]
        restored = await save(raw)
        self.assertEqual(200, restored.status_code, restored.text)
        self.assertEqual(original_mode, node.config.resolve("research")["execution_mode"])
        self.assertEqual(90, group(node.config.source_document("agents.yaml"))["execution"]["goal_duration_seconds"])
        if original_mode != "goal":
            group(raw)["execution"]["goal_duration_seconds"] = 50
            rejected = await save(raw)
            self.assertEqual((400, "group_goal_duration"), (rejected.status_code, rejected.json()["error"]["code"]))

    async def test_config_edit_is_validated_atomic_and_versioned(self):
        config = (await self.client.get("/api/config", headers=self.operator)).json()
        original = (local_directory(self.project) / "agents.yaml").read_text()
        response = await self.client.post(
            "/api/config",
            headers=self.operator,
            json={
                "expected_version": config["version"],
                "files": {"agents.yaml": "project: [broken]"},
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual((local_directory(self.project) / "agents.yaml").read_text(), original)
        unsafe = await self.client.post(
            "/api/config",
            headers=self.operator,
            json={
                "expected_version": config["version"],
                "files": {"../outside.yaml": "x: 1"},
            },
        )
        self.assertEqual(unsafe.status_code, 400)
        raw = yaml.safe_load(original)
        raw["deployment"]["instance_groups"]["research"]["count"] = 2
        good = await self.client.post(
            "/api/config",
            headers=self.operator,
            json={
                "expected_version": config["version"],
                "files": {
                    "agents.yaml": yaml.safe_dump(
                        raw, allow_unicode=True, sort_keys=False
                    )
                },
            },
        )
        self.assertEqual(good.status_code, 200, good.text)
        self.assertEqual(
            len(
                [
                    x
                    for x in self.node.runtime.list_instances()
                    if x["role_id"] == "researcher"
                ]
            ),
            2,
        )
        stale = await self.client.post(
            "/api/config",
            headers=self.operator,
            json={
                "expected_version": config["version"],
                "files": {"prompts/researcher.md": "new prompt"},
            },
        )
        self.assertEqual(stale.status_code, 409)

    async def test_official_mcp_client_interoperability(self):
        try:
            from mcp import ClientSession
            from mcp.client.streamable_http import streamable_http_client
        except ImportError:
            self.skipTest("Install the host extra to test the official MCP client")
        registration = await self.register()
        async with HostClient(
            "http://127.0.0.1:8765", registration["token"], transport=self.transport
        ) as host:
            execution = await host.prepare((await host.instances())[0]["instance_id"])
            await execution.claim_start()
            await execution.started("official-mcp-client")
            async with httpx.AsyncClient(
                transport=self.transport,
                headers={"Authorization": "Bearer " + execution.token},
            ) as client:
                async with streamable_http_client(
                    "http://127.0.0.1:8765/mcp", http_client=client
                ) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        initialized = await session.initialize()
                        self.assertEqual(initialized.serverInfo.name, "cordate")
                        catalog = await session.list_tools()
                        self.assertIn("state__query", [x.name for x in catalog.tools])
                        result = await session.call_tool(
                            "state__query", {"material": "tasks"}
                        )
                        self.assertFalse(result.isError)
                        self.assertEqual(
                            result.structuredContent["status"], "completed"
                        )

    async def test_prompt_hot_edit_preserves_inflight_authorized_reads(self):
        registration = await self.register()
        async with HostClient(
            "http://127.0.0.1:8765", registration["token"], transport=self.transport
        ) as host:
            execution = await host.prepare((await host.instances())[0]["instance_id"])
            await execution.claim_start()
            await execution.started("hot-config")
            version = self.node.config.version
            path = "prompts/researcher.md"
            text = self.node.read_config_file(path) + "\n下一轮继续遵守研究规范。\n"
            edited = await self.node.edit_config({path: text}, version)
            self.assertNotEqual(version, edited["version"])
            result = await execution.invoke(
                "state.query", {"material": "tasks"}, call_id="after-prompt-edit"
            )
            self.assertEqual(result["status"], "completed", result)

    async def test_user_message_is_saved_before_delivery(self):
        instance = self.node.runtime.list_instances()[0]
        instructions = ["先检查既有证据","然后列出证据缺口"]
        record_ids = []
        for instruction in instructions:
            response = await self.client.post(
                "/api/messages", headers=self.operator,
                json={"instance_id":instance["instance_id"], "content":instruction, "mode":"next_round"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            receipt = response.json()["receipt"]
            self.assertEqual(receipt["status"], "committed")
            record_ids.extend(receipt["result"]["record_ids"])
        registration = await self.register()
        async with HostClient(
            "http://127.0.0.1:8765", registration["token"], transport=self.transport
        ) as host:
            execution = await host.prepare(instance["instance_id"])
            self.assertEqual(record_ids,execution.spec["message_ids"])
            self.assertLess(execution.spec["prompt"].index(instructions[0]),execution.spec["prompt"].index(instructions[1]))
            self.assertEqual(self.node.store.list_local("message_deliveries"), {})
            await execution.claim_start()
            await execution.started("message-delivery")
            self.assertEqual(set(self.node.store.list_local("message_deliveries")),set(record_ids))

    async def test_immediate_message_is_committed_then_acknowledged_by_its_host(self):
        registration = await self.register(instant_message=True)
        async with HostClient(
            "http://127.0.0.1:8765", registration["token"], transport=self.transport
        ) as host:
            execution = await host.prepare((await host.instances())[0]["instance_id"])
            await execution.claim_start()
            await execution.started("live-host")
            headers = {**self.operator,"X-Operation-ID":"immediate-instruction"}
            payload = {"instance_id":execution.spec["instance_id"],"content":"暂停这条探索路线","mode":"immediate",
                       "expected_execution":execution.execution_id}
            async def post(**changes):
                return await self.client.post("/api/messages",headers=headers,json={**payload,**changes})
            response = await post()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["delivery"], "queued")
            messages = await execution.messages()
            self.assertEqual(messages[0]["content"], "暂停这条探索路线")
            self.assertEqual(await execution.messages(), messages)
            acknowledged = await execution.acknowledge_message(
                messages[0]["message_id"]
            )
            self.assertEqual(acknowledged["status"], "delivered")
            for replay in await asyncio.gather(post(),post()):
                self.assertEqual("delivered",replay.json()["delivery"])
                self.assertEqual(response.json()["receipt"],replay.json()["receipt"])
                self.assertEqual(execution.execution_id,replay.json()["execution_id"])
            self.assertEqual("operation_conflict",(await post(content="changed")).json()["error"]["code"])
            self.assertEqual("operation_conflict",(await post(expected_execution="later")).json()["error"]["code"])
            self.assertEqual(await execution.messages(), [])
            self.assertEqual(
                await execution.acknowledge_message(messages[0]["message_id"]),
                acknowledged,
            )
            forbidden = await self.client.get(
                "/api/host/executions/" + execution.execution_id + "/messages",
                headers={"Authorization": "Bearer " + execution.token},
            )
            self.assertEqual(forbidden.status_code, 401)
            await execution.finish(tokens=1,execution_seconds=1,output="done")
            self.assertEqual("delivered",(await post()).json()["delivery"])
            self.assertEqual(1,len(self.node.store.list_records("user_messages")))

    async def test_direct_message_retries_and_cancelled_adapter_do_not_inject_again(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        node = self.node
        iid = node.runtime.list_instances()[0]["instance_id"]
        spec = await node.runtime.prepare_execution(iid,capabilities=DEMO_CAPABILITIES)
        eid = spec["execution_id"]
        await node.runtime.report_execution(eid,{"kind":"starting","report_seq":0})
        await node.runtime.report_execution(eid,{"kind":"started","report_seq":1,"handle":"local-driver"})
        entered,release = asyncio.Event(),asyncio.Event()
        async def steer(execution,text):
            entered.set()
            await release.wait()
            return True
        driver = SimpleNamespace(supports_immediate=AsyncMock(return_value=True),send_message=AsyncMock(side_effect=steer))
        async def post(mid):
            return await node.send_message(iid,"a direct instruction","immediate",expected_execution=eid,operation_id=mid)
        with patch.object(node,"driver",driver):
            sending = asyncio.create_task(post("once"))
            try:
                await asyncio.wait_for(entered.wait(),2)
                self.assertEqual("delivery_unknown",(await post("once"))["delivery"])
            finally:
                release.set()
                result = await asyncio.wait_for(sending,2)
            self.assertEqual("delivered",result["delivery"])
            self.assertEqual(result,await post("once"))
            self.assertEqual(1,driver.send_message.await_count)
            entered.clear()
            release.clear()
            interrupted = asyncio.create_task(post("interrupted"))
            try:
                await asyncio.wait_for(entered.wait(),2)
            finally:
                interrupted.cancel()
                await asyncio.gather(interrupted,return_exceptions=True)
            self.assertEqual("delivery_unknown",(await post("interrupted"))["delivery"])
            self.assertEqual(2,driver.send_message.await_count)

    async def test_direct_message_confirmed_after_response_reaches_only_the_original_run(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        node = self.node
        iid = node.runtime.list_instances()[0]["instance_id"]
        spec = await node.runtime.prepare_execution(iid,capabilities=DEMO_CAPABILITIES)
        eid = spec["execution_id"]
        await node.runtime.report_execution(eid,{"kind":"starting","report_seq":0})
        await node.runtime.report_execution(eid,{"kind":"started","report_seq":1,"handle":"live"})
        sent = asyncio.Event()
        async def steer(target,content):
            self.assertEqual((eid,"after recovery"),(target,content))
            sent.set()
            return True
        driver = SimpleNamespace(supports_immediate=AsyncMock(return_value=True),send_message=AsyncMock(side_effect=steer))
        mid = "late-confirmation"
        with patch.object(node,"driver",driver):
            with patch.object(node.state.committer,"submit",new=AsyncMock(return_value={"status":"unknown","operation_id":mid})):
                result = await node.send_message(iid,"after recovery","immediate",operation_id=mid)
            self.assertEqual("waiting_for_commit",result["delivery"])
            driver.send_message.assert_not_awaited()
            await node.runtime.report_execution(eid,{"kind":"usage","report_seq":2,"paused":True})
            original = node.store.operation(mid)
            paused = asyncio.Event()
            deliver = node._deliver_to_driver
            async def observe(queued, receipt):
                status = await deliver(queued,receipt)
                if status == "waiting_for_target":
                    paused.set()
                return status
            with patch.object(node,"_deliver_to_driver",observe):
                receipt = await node.state.committer.submit(original["command"],mid)
                self.assertEqual("committed",receipt["status"],receipt)
                await asyncio.wait_for(paused.wait(),3)
                driver.send_message.assert_not_awaited()
                self.assertEqual("ready",node.store.get_local("immediate_messages",mid)["status"])
                await node.runtime.report_execution(eid,{"kind":"usage","report_seq":3,"paused":False})
            await asyncio.wait_for(sent.wait(),3)
            self.assertEqual("delivered",node.store.get_local("immediate_messages",mid)["status"])
            retry = await node.send_message(iid,"after recovery","immediate",operation_id=mid)
            self.assertEqual("delivered",retry["delivery"])
            driver.send_message.assert_awaited_once()
            stale = "confirmation-after-exit"
            with patch.object(node.state.committer,"submit",new=AsyncMock(return_value={"status":"unknown","operation_id":stale})):
                held = await node.send_message(iid,"original round only","immediate",operation_id=stale)
            self.assertEqual("waiting_for_commit",held["delivery"])
            await node.runtime.report_execution(eid,{"kind":"finished","report_seq":4,"reason":"completed",
                "ended_confirmed":True,"usage":{"tokens":1,"execution_seconds":1},"output":"done"})
            replacement = await node.runtime.prepare_execution(iid,capabilities=DEMO_CAPABILITIES)
            later = replacement["execution_id"]
            await node.runtime.report_execution(later,{"kind":"starting","report_seq":0})
            await node.runtime.report_execution(later,{"kind":"started","report_seq":1,"handle":"different-worker"})
            cmd = node.store.operation(stale)["command"]
            self.assertEqual("committed",(await node.state.committer.submit(cmd,stale))["status"])
            async with asyncio.timeout(4):
                while node.store.get_local("immediate_messages",stale)["status"] != "not_delivered":
                    await asyncio.sleep(.02)
            replay = await node.send_message(iid,"original round only","immediate",operation_id=stale)
            self.assertEqual((eid,"not_delivered"),(replay["execution_id"],replay["delivery"]))
            driver.send_message.assert_awaited_once()

    async def test_unsupported_immediate_delivery_requires_explicit_deferral(self):
        instance_id = self.node.runtime.list_instances()[0]["instance_id"]
        payload = {
            "instance_id": instance_id,
            "content": "下一轮再读",
            "mode": "immediate",
        }
        rejected = await self.client.post(
            "/api/messages", headers=self.operator, json=payload
        )
        self.assertEqual(
            rejected.json()["error"]["code"], "instant_message_unsupported"
        )
        headers = {**self.operator,"X-Operation-ID":"original-deferral"}
        deferred = await self.client.post(
            "/api/messages",
            headers=headers,
            json={**payload, "allow_defer": True},
        )
        self.assertEqual(deferred.status_code, 200, deferred.text)
        self.assertEqual(deferred.json()["mode"], "next_round")
        registration = await self.register(instant_message=True)
        async with HostClient(
            "http://127.0.0.1:8765", registration["token"], transport=self.transport
        ) as host:
            execution = await host.prepare(instance_id)
            self.assertIn("下一轮再读", execution.spec["prompt"])
            await execution.claim_start()
            await execution.started("can-now-steer")
            again = await self.client.post("/api/messages",headers=headers,json={**payload,"allow_defer":True})
            self.assertEqual(deferred.json(),again.json())
            self.assertEqual([],await execution.messages())

    async def test_host_poll_skips_withdrawn_messages_and_ack_reads_only_its_target(self):
        registration = await self.register(instant_message=True)
        async with HostClient("http://127.0.0.1:8765",registration["token"],transport=self.transport) as host:
            iid = (await host.instances())[0]["instance_id"]
            run = await host.prepare(iid)
            await run.claim_start()
            await run.started("message-selection")
            for mid in ("z-first","withdrawn","a-last"):
                sent = await self.node.send_message(iid,mid,"immediate",operation_id=mid)
                if mid == "withdrawn":
                    rid, = sent["receipt"]["result"]["record_ids"]
                    result = await self.node.state.call("invalidate",{"material":"user_messages","id":rid},self.node.operator())
                    self.assertEqual("committed",result["status"],result)
            with self.node.store.transaction():
                for i in range(1200):
                    self.node.store.put_local("immediate_messages",f"old-{i}",{
                        "execution_id":run.execution_id,"owner":registration["host_id"],"status":"delivered"})
            self.assertEqual(["z-first","a-last"],[m["message_id"] for m in await run.messages()])
            with patch.object(self.node,"_immediate_item",wraps=self.node._immediate_item) as read:
                self.assertEqual("delivered",(await run.acknowledge_message("a-last"))["status"])
                self.assertEqual(["a-last"],[call.args[0] for call in read.call_args_list])
            self.assertEqual(["z-first"],[m["message_id"] for m in await run.messages()])
            checked, arrived = 0, asyncio.Event()
            poll = self.node.host_messages
            async def simultaneous_ack(*args,**kwargs):
                nonlocal checked
                messages = await poll(*args,**kwargs)
                checked += 1
                if checked == 2:
                    arrived.set()
                await asyncio.wait_for(arrived.wait(),2)
                return messages
            with patch.object(self.node,"host_messages",simultaneous_ack):
                first, second = await asyncio.gather(run.acknowledge_message("z-first"),
                    run.acknowledge_message("z-first",delivery="delivery_unknown"))
            self.assertEqual(first,second)
            self.assertEqual(first,await run.acknowledge_message("z-first"))

    async def test_directory_has_one_owner_and_private_records_are_not_operator_visible(
        self,
    ):
        other = Node(self.project, auto_drive=False)
        with self.assertRaises(ResearchError) as caught:
            await other.start()
        self.assertEqual(caught.exception.code, "project_in_use")
        response = await self.client.post(
            "/api/state/query",
            headers=self.operator,
            json={"material": "working_notes"},
        )
        self.assertNotEqual(response.status_code, 200)

    async def test_host_stream_retry_preserves_history_meter_and_recovery_cursor(self):
        from cordate_executors.base import ExecutionContext
        from cordate.errors import ResearchError
        model = "gpt-6.1-terra"
        agents = self.node.read_config_file("agents.yaml").replace("demo-model", model)
        await self.node.edit_config({"agents.yaml": agents}, self.node.config.version)
        with patch.dict(DEMO_CAPABILITIES, {"models":[model]}):
            registration = await self.register(model=model)
        iid = self.node.runtime.list_instances()[0]["instance_id"]
        async with HostClient("http://127.0.0.1:8765", registration["token"], transport=self.transport) as host:
            unit = await host.prepare(iid)
            self.assertTrue(await unit.claim_start())
            eid = unit.execution_id
            record = self.node.runtime.get_execution(eid)
            record["spec"]["requires_session_resume"] = True
            self.node.store.put_local("executions",eid,record)
            await unit.started("controlled","session")
            stored = self.node.store.get_local_json("executions",eid)
            remote = ExecutionContext(None,None,None,None,"",report_model_usage=unit.model_usage)
            detail = {"total":100,"input":90,"output":10,"cached":50,"written":0}
            # The server commits the first delta and the transport loses its reply.
            request = host._request
            attempts = []
            async def interrupted(method, path, body=None):
                value = await request(method, path, body)
                if body and body.get("kind") == "output":
                    attempts.append(dict(body))
                    if len(attempts) == 1:
                        raise httpx.ReadTimeout("response lost after commit")
                return value
            with patch.object(host,"_request",side_effect=interrupted):
                await asyncio.gather(unit.report("output",item="answer",text="one",delta=True),
                                     remote.record_usage(unit.spec,["turn",100],detail,price_source="cli:codex"))
            self.assertEqual(2,len(attempts))
            self.assertEqual(attempts[0],attempts[1])
            await remote.record_usage(unit.spec,["turn",100],detail,price_source="cli:codex")
            await remote.record_usage(unit.spec,["turn",120],{"total":20},price_source="cli:codex",single=False)
            # Observations never rewrite the bound prompt/tool snapshot.
            self.assertEqual(stored,self.node.store.get_local_json("executions",eid))
            recovered = await host.recover(eid)
            self.assertEqual(unit.sequence,recovered.sequence)
            with self.assertRaises(ResearchError) as conflict:
                await self.node.runtime.report_execution(eid,{**attempts[0],"report_seq":unit.sequence},
                                                         owner=registration["host_id"])
            self.assertEqual("conflicting_report",conflict.exception.code)
            await recovered.finish(tokens=120,execution_seconds=1,output="one")
            self.assertIsNone(self.node.store.get_local("execution_report_cursor",eid))
        history = self.node.runtime.history.page(iid,eid,None,30)
        self.assertEqual(["one"],[m["content"] for m in history["items"]])
        response = await self.client.get("/api/workbench/model-usage",headers=self.operator)
        self.assertEqual(200,response.status_code,response.text)
        row = next(r for r in response.json()["models"] if r["model"] == model)
        self.assertEqual((120,1,1,True),(row["total"],row["requests"],row["rounds"],row["partial_requests"]))
        self.assertEqual((40,50,10),tuple(row["volumes"][k] for k in ("ordinary","cached","output")))
        self.assertIn("USD",row["currencies"])
        self.assertEqual(0,row["unpriced_tokens"])

    async def test_one_off_host_view_survives_event_overflow_refresh_and_terminal_settlement(self):
        registration = await self.register()
        async with HostClient("http://127.0.0.1:8765",registration["token"],transport=self.transport) as host:
            iid = (await host.instances())[0]["instance_id"]
            run = await host.prepare(iid)
            await run.claim_start()
            await run.started("one-off")
            path = f"/api/instances/{iid}/conversations"
            async def live(cursor=None):
                params = {"live":1}
                if cursor:
                    params["live_cursor"] = cursor
                response = await self.client.get(path,params=params,headers=self.operator)
                self.assertEqual(200,response.status_code,response.text[:200])
                return response.json()["live_output"]
            text = "证🙂"*130
            for _ in range(300):
                await run.report("output",item="answer",text=text,delta=True)
            fresh = await live()
            self.assertTrue(fresh["reset"])
            self.assertFalse(fresh["partial"])
            self.assertEqual(text*300,"".join(fresh["items"][0]["blocks"]))
            self.assertTrue(self.node.events.since(0)["truncated"])
            await run.report("output",item="answer",text="证毕",delta=True)
            change = await live(fresh["cursor"])
            self.assertGreater(change["items"][0]["from"],0)
            self.assertTrue(change["items"][0]["blocks"][-1].endswith("证毕"))
            corrected = "更正后的证明"*5000+"证毕"
            await run.report("output",item="answer",text=corrected)
            final = await live(change["cursor"])
            self.assertEqual(0,final["items"][0]["from"])
            self.assertEqual(corrected,"".join(final["items"][0]["blocks"]))
            await run.finish(tokens=1,execution_seconds=1,output=corrected)
            late = await live()
            self.assertEqual(run.execution_id,late["execution"])
            self.assertTrue(late["final"])
            self.assertEqual(corrected,"".join(late["items"][0]["blocks"]))
            self.assertEqual([], (await live(final["cursor"]))["items"])
            ordinary = (await self.client.get(path,headers=self.operator)).json()
            self.assertNotIn("live_output",ordinary)
            self.assertIsNone(ordinary["active_conversation"])
            self.assertEqual([],ordinary["items"])
            self.assertEqual(401,(await self.client.get(path,params={"live":1})).status_code)

    async def test_one_off_paging_bounds_each_http_reply_and_reconstructs_legacy_output(self):
        from cordate.runtime.live_output import BLOCK, PAGE_BLOCKS
        instance = self.node.runtime.list_instances()[0]["instance_id"]
        live = self.node.runtime.history.live
        complete = "中🙂"*(BLOCK*(PAGE_BLOCKS+12)//2)+"终稿"
        live.started(instance, "fixture-live")
        live.write(instance, "fixture-live", "answer", complete, final=True)
        path = f"/api/instances/{instance}/conversations"

        async def get(**params):
            response = await self.client.get(path,params={"live":1,**params},headers=self.operator)
            self.assertEqual(200,response.status_code,response.text[:200])
            return response.json()["live_output"]

        legacy = await get()
        self.assertEqual(complete,"".join(legacy["items"][0]["blocks"]))
        self.assertNotIn("more",legacy)
        first = await get(live_paged=1)
        self.assertTrue(first["reset"] and first["more"] and first["final"])
        (start,) = first["items"]
        self.assertEqual(PAGE_BLOCKS,len(start["blocks"]))
        last = await get(live_paged=1,live_cursor=first["cursor"])
        self.assertFalse(last["reset"] or last["more"])
        (end,) = last["items"]
        self.assertEqual(len(start["blocks"]),end["from"])
        self.assertEqual(complete,"".join(start["blocks"]+end["blocks"]))
        self.assertEqual([], (await get(live_paged=1,live_cursor=last["cursor"]))["items"])

    async def test_node_restart_clears_one_off_text_and_marks_later_handle_output_partial(self):
        registration = await self.register()
        async with HostClient("http://127.0.0.1:8765",registration["token"],transport=self.transport) as host:
            iid = (await host.instances())[0]["instance_id"]
            run = await host.prepare(iid)
            await run.claim_start()
            await run.started("surviving-host-handle")
            await run.report("output",item="math",text="before restart",delta=True)
            path = f"/api/instances/{iid}/conversations"
            async def view(cursor=None):
                params = {"live":1}
                if cursor:
                    params["live_cursor"] = cursor
                return (await self.client.get(path,params=params,headers=self.operator)).json()["live_output"]
            old = await view()
            await self.node.close()
            await self.node.start()
            self.assertIsNone(await view(old["cursor"]))
            recovered = await host.recover(run.execution_id)
            await recovered.report("output",item="math",text="after restart",delta=True)
            current = await view(old["cursor"])
            self.assertTrue(current["reset"] and current["partial"])
            self.assertEqual(["after restart"],current["items"][0]["blocks"])
            await recovered.finish(tokens=1,execution_seconds=1,output="complete proof")
            final = await view(current["cursor"])
            self.assertTrue(final["reset"] and final["final"])
            self.assertFalse(final["partial"])
            self.assertEqual(["complete proof"],final["items"][0]["blocks"])

    async def test_host_conversation_shows_only_delivered_user_input_and_public_output(self):
        registration = await self.register(instant_message=True)
        instance = self.node.runtime.list_instances()[0]
        # Use the actual host prepare/report path with a continuing loop.
        async with HostClient("http://127.0.0.1:8765", registration["token"], transport=self.transport) as host:
            unit = await host.prepare(instance["instance_id"])
            self.assertTrue(unit.supports_output)
            record = self.node.runtime.get_execution(unit.execution_id)
            record["spec"]["requires_session_resume"] = True
            self.node.store.put_local("executions", unit.execution_id, record)
            await unit.claim_start()
            await unit.started("real-handle", "same-session", conversation_input="initial question")
            await unit.report("output", item="answer", text="first part", delta=True)
            await self.node.send_message(instance["instance_id"], "follow up", "immediate",
                                         expected_execution=unit.execution_id, operation_id="output:answer")
            message = (await unit.messages())[0]
            await unit.acknowledge_message(message["message_id"])
            await unit.report("output", item="answer", text=" + second part", delta=True)
            await unit.finish(tokens=1, execution_seconds=1, output="first part + second part")
        url = f"/api/instances/{instance['instance_id']}/conversations/{unit.execution_id}"
        rows = (await self.client.get(url, headers=self.operator)).json()["items"]
        self.assertEqual([("user", "initial question"), ("assistant", "first part + second part"),
                          ("user", "follow up")], [(m["role"], m["content"]) for m in rows])
        stale = await self.client.post("/api/messages", headers=self.operator, json={
            "instance_id": instance["instance_id"], "expected_execution": unit.execution_id,
            "mode": "immediate", "content": "must not enter another round"})
        self.assertEqual("execution_changed", stale.json()["error"]["code"])

    async def test_default_session_catalog_is_bounded_and_archive_stays_operator_only(self):
        instance = self.node.runtime.list_instances()[0]["instance_id"]
        for i in range(35):
            self.node.runtime.history.bind({"instance_id":instance, "execution_id":f"archive-{i:02}",
                "started_at":"same", "spec":{"requires_session_resume":True}})
        path = f"/api/instances/{instance}/conversations"
        first = (await self.client.get(path,headers=self.operator)).json()
        self.assertEqual(30,len(first["items"]))
        last = (await self.client.get(path,params=first["next"],headers=self.operator)).json()
        self.assertEqual([f"archive-{i:02}" for i in range(4,-1,-1)], [row["id"] for row in last["items"]])
        self.assertIsNone(last["next"])
        self.assertEqual(401,(await self.client.get("/api/workbench/instances?scope=closed")).status_code)

    async def test_local_conversation_paging_and_authorization(self):
        instance = self.node.runtime.list_instances()[0]
        iid = instance["instance_id"]
        history = self.node.runtime.history
        run = {"instance_id": iid, "execution_id": "fixture-run", "spec": {
            "session": {"action": "new"}, "requires_session_resume": True, "prompt": "first"}}
        history.started(run, "first operator question")
        for n in range(74):
            history.put("fixture-run", str(n), "assistant", str(n))
        url = f"/api/instances/{iid}/conversations/fixture-run"
        self.assertEqual(401, (await self.client.get(url)).status_code)
        first = (await self.client.get(url, headers=self.operator)).json()
        self.assertEqual(list(map(str, range(44, 74))), [m["content"] for m in first["items"]])
        history.put("fixture-run", "74", "assistant", "new")
        older = (await self.client.get(url, params={"before": first["before"]}, headers=self.operator)).json()
        self.assertEqual(list(map(str, range(14, 44))), [m["content"] for m in older["items"]])
        oldest = (await self.client.get(url, params={"before": older["before"]}, headers=self.operator)).json()
        self.assertIsNone(oldest["before"])
        self.assertEqual(15, len(oldest["items"]))
        history.put("fixture-run", "73", "assistant", " continued", append=True)
        tail = (await self.client.get(url, params={"since": first["revision"]}, headers=self.operator)).json()
        self.assertEqual(["new", "73 continued"], [m["content"] for m in tail["items"]])
        self.assertEqual(first["items"][-1]["id"], tail["items"][-1]["id"])

        fragment_size = 4096
        history.put("fixture-run", "streaming", "assistant", "🙂" * (fragment_size * 2), append=True)
        cached = (await self.client.get(url, params={"fragments":"[]"}, headers=self.operator)).json()
        fragment = cached["items"][-1]
        self.assertEqual(["🙂" * fragment_size] * 2, fragment["blocks"])
        history.put("fixture-run", "streaming", "assistant", "结束", append=True)
        params = {"since":cached["revision"], "fragments":json.dumps([[fragment["id"],fragment["revision"],2]])}
        response = await self.client.get(url, params=params, headers=self.operator)
        self.assertEqual(200, response.status_code)
        updated, = response.json()["items"]
        self.assertEqual(1, updated["from"])
        self.assertEqual(["🙂" * fragment_size, "结束"], updated["blocks"])
        self.assertEqual(401, (await self.client.get(url, params=params)).status_code)
        invalid = await self.client.get(url, params={"fragments":"[[1,true,3]]"}, headers=self.operator)
        self.assertEqual("invalid_cursor", invalid.json()["error"]["code"])
        self.assertEqual(422, (await self.client.get(url+"?limit=10000", headers=self.operator)).status_code)
        different = await self.node.runtime.spawn(instance["group_id"])
        wrong_url = url.replace(iid, different["instance_id"])
        self.assertEqual([], (await self.client.get(wrong_url, headers=self.operator)).json()["items"])
        self.assertEqual([], self.node.store.list_records("user_messages"))

    async def test_capability_refresh_is_operator_only_and_preserves_host_binding(self):
        host = await self.register()
        url = "/api/hosts/" + host["host_id"] + "/capabilities"
        prior = await self.client.post(url, headers=self.operator,
                                       json={"capabilities": {**host["capabilities"], "resume_session": False}})
        self.assertEqual(200, prior.status_code)
        payload = {"capabilities": {**host["capabilities"], "resume_session": True}}
        denied = await self.client.post(url, headers={"Authorization": "Bearer " + host["token"]}, json=payload)
        self.assertEqual(401, denied.status_code)
        updated = await self.client.post(url, headers=self.operator, json=payload)
        self.assertEqual(200, updated.status_code, updated.text)
        identity = self.node.auth.authenticate(host["token"], "host")
        self.assertEqual(host["host_id"], identity["host_id"])
        self.assertTrue(identity["capabilities"]["resume_session"])

    async def test_host_rotation_and_revocation_include_execution_credentials(self):
        registration = await self.register()
        async with HostClient(
            "http://127.0.0.1:8765", registration["token"], transport=self.transport
        ) as host:
            execution = await host.prepare((await host.instances())[0]["instance_id"])
            await execution.claim_start()
            await execution.started("original-host-execution")
            old_token = execution.token
            rotated = await self.client.post(
                "/api/hosts/" + registration["host_id"] + "/rotate",
                headers=self.operator,
                json={},
            )
            self.assertEqual(rotated.status_code, 200, rotated.text)
            self.assertEqual(rotated.json()["host_id"], registration["host_id"])
            with self.assertRaises(ResearchError):
                await host.instances()
            self.assertEqual(
                (
                    await self.client.get(
                        "/api/execution/tools",
                        headers={"Authorization": "Bearer " + old_token},
                    )
                ).status_code,
                401,
            )
            async with HostClient(
                "http://127.0.0.1:8765",
                rotated.json()["token"],
                transport=self.transport,
            ) as renewed:
                recovered = await renewed.recover(execution.execution_id)
                read = await recovered.invoke(
                    "state.query", {"material": "tasks"}, call_id="after-rotation"
                )
                self.assertEqual(read["status"], "completed")
                revoked = await self.client.delete(
                    "/api/hosts/" + registration["host_id"], headers=self.operator
                )
                self.assertEqual(revoked.status_code, 200, revoked.text)
                self.assertEqual(
                    (
                        await self.client.get(
                            "/api/execution/tools",
                            headers={"Authorization": "Bearer " + recovered.token},
                        )
                    ).status_code,
                    401,
                )

    async def test_prepare_revalidates_host_before_issuing_execution_credential(self):
        registration = await self.register()
        url = "http://127.0.0.1:8765"
        prepared, resume = asyncio.Event(), asyncio.Event()
        prepare = self.node.runtime.prepare_execution
        execution_id = None

        async def paused(*args, **kwargs):
            nonlocal execution_id
            spec = await prepare(*args, **kwargs)
            execution_id = spec["execution_id"]
            prepared.set()
            await resume.wait()
            return spec

        async with HostClient(url, registration["token"], transport=self.transport) as host:
            iid = (await host.instances())[0]["instance_id"]
            with patch.object(self.node.runtime, "prepare_execution", side_effect=paused):
                waiting = asyncio.create_task(host.prepare(iid))
                try:
                    await asyncio.wait_for(prepared.wait(), 2)
                    replacement = self.node.auth.rotate_host(registration["host_id"])
                finally:
                    resume.set()
                    failure, = await asyncio.wait_for(asyncio.gather(waiting, return_exceptions=True), 2)
            self.assertIsInstance(failure, ResearchError)
            self.assertEqual("unauthorized", failure.code)
            self.assertEqual({}, self.node.store.list_local("auth_execution"))

        async with HostClient(url, replacement["token"], transport=self.transport) as host:
            recovered = await host.recover(execution_id)
            self.assertEqual(execution_id, recovered.execution_id)
            self.assertEqual(1, len(self.node.store.list_local("auth_execution")))

    async def test_project_pause_blocks_tool_work_and_resume_restores_it(self):
        registration = await self.register()
        async with HostClient(
            "http://127.0.0.1:8765", registration["token"], transport=self.transport
        ) as host:
            execution = await host.prepare((await host.instances())[0]["instance_id"])
            await execution.claim_start()
            await execution.started("paused-execution")
            paused = await self.client.post(
                "/api/project/control", headers=self.operator, json={"action": "pause"}
            )
            self.assertEqual(paused.json()["status"], "committed")
            with self.assertRaises(ResearchError) as error:
                await execution.invoke(
                    "state.query", {"material": "tasks"}, call_id="during-pause"
                )
            self.assertEqual(error.exception.code, "project_paused")
            cancelled = []
            control = await execution.watch_control(
                lambda reason: cancelled.append(reason)
            )
            self.assertEqual(
                control, {"stop_requested": True, "reason": "project_paused"}
            )
            self.assertEqual(cancelled, ["project_paused"])
            resumed = await self.client.post(
                "/api/project/control", headers=self.operator, json={"action": "resume"}
            )
            self.assertEqual(resumed.json()["status"], "committed")
            value = await execution.invoke(
                "state.query", {"material": "tasks"}, call_id="after-resume"
            )
            self.assertEqual(value["status"], "completed")

    async def test_export_download_is_authenticated_and_detects_changed_material(self):
        created = await self.client.post(
            "/api/state/append",
            headers=self.operator,
            json={
                "material": "tasks",
                "entry": {
                    "domain": {"task_kind": "research", "goal": "Exported evidence"}
                },
            },
        )
        self.assertEqual(created.json()["status"], "committed")
        exported = await self.client.post(
            "/api/state/export", headers=self.operator, json={"material": "tasks"}
        )
        self.assertEqual(exported.status_code, 200, exported.text)
        path = "/api/exports/" + exported.json()["content_ref"]["sha256"]
        self.assertEqual((await self.client.get(path)).status_code, 401)
        downloaded = await self.client.get(path, headers=self.operator)
        self.assertEqual(
            downloaded.json()["items"][0]["domain"]["goal"], "Exported evidence"
        )
        self.assertIn("attachment", downloaded.headers["content-disposition"])
        await self.client.post(
            "/api/state/append",
            headers=self.operator,
            json={
                "material": "tasks",
                "entry": {
                    "domain": {"task_kind": "research", "goal": "Later evidence"}
                },
            },
        )
        expired = await self.client.get(path, headers=self.operator)
        self.assertEqual(expired.json()["error"]["code"], "export_expired")

    async def test_unauthorized_requests_do_not_consume_the_request_body(self):
        for method, path, params in (("POST", "/api/content", {}), ("POST", "/api/state/query", {}),
                                     ("POST", "/api/hosts", {}), ("POST", "/mcp", {}),
                                     ("POST", "/api/workbench/graph", {"material": "facts"}),
                                     ("GET", "/api/workbench/graph", {"material": "facts"})):
            async def unread():
                raise AssertionError("Unauthorized request consumed its body")
                yield b"unreachable"
            with self.subTest(method=method, path=path):
                response = await self.client.request(method, path, params=params, content=unread())
                self.assertEqual(401, response.status_code)
                self.assertEqual("nosniff", response.headers["x-content-type-options"])

    async def test_get_body_limit_and_oversized_length_headers_are_bounded(self):
        async def chunks():
            for _ in range(17):
                yield b" " * 262144
            yield b"null"
        response = await self.client.request("GET", "/api/workbench/graph", params={"material": "facts"},
                                             headers=self.operator, content=chunks())
        self.assertEqual(413, response.status_code)
        response = await self.client.post("/api/content", headers={**self.operator, "Content-Length": "9" * 5000}, content=b"")
        self.assertEqual(413, response.status_code)

    async def test_graph_cursor_is_validated_after_authentication(self):
        for cursor in ({}, ["id", "type"], [1, "type", 0], ["id", {}, 0], ["id", "type", True], ["id", "type", 2]):
            with self.subTest(cursor=cursor):
                response = await self.client.post("/api/workbench/graph", params={"material": "facts", "focus": "hub"},
                                                   headers=self.operator, json=cursor)
                self.assertEqual(400, response.status_code)
                self.assertEqual("invalid_cursor", response.json()["error"]["code"])

    async def test_real_http_rejects_unauthorized_upload_without_waiting_for_body(self):
        import socket
        import uvicorn
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(self.app, log_level="error", lifespan="off"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        writer = None
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    await asyncio.sleep(.01)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(("POST /api/content HTTP/1.1\r\nHost: 127.0.0.1:" + str(port)
                          + "\r\nContent-Length: 1048576\r\n\r\n").encode())
            await writer.drain()
            status = await asyncio.wait_for(reader.readline(), 1)
            self.assertIn(b" 401 ", status)
        finally:
            if writer:
                writer.close()
                await writer.wait_closed()
            server.should_exit = True
            await asyncio.wait_for(serving, 3)
            listener.close()

    async def test_chunked_body_limit_and_authenticated_content_upload(self):
        consumed = 0
        async def chunks():
            nonlocal consumed
            for _ in range(1000):
                consumed += 1
                yield b"x" * 262144

        too_large = await self.client.post(
            "/api/content", headers=self.operator, content=chunks()
        )
        self.assertEqual(too_large.status_code, 413)
        self.assertEqual(17, consumed)
        self.assertEqual("too_large", too_large.json()["error"]["code"])
        data = b"research artifact\n"
        uploaded = await self.client.post(
            "/api/content",
            headers={**self.operator, "Content-Type": "text/plain"},
            content=data,
        )
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        self.assertEqual(uploaded.json()["content_ref"]["size"], len(data))
        self.assertFalse(uploaded.json()["shared"])
        self.assertEqual(
            (await self.client.post("/api/content", content=data)).status_code, 401
        )


class FullFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_official_mcp_round_trips_an_exact_count_through_a_partial_correction(self):
        try:
            from mcp import ClientSession
            from mcp.client.streamable_http import streamable_http_client
        except ImportError:
            self.skipTest("Install the host extra to test the official MCP client")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"project"
            config = initialize_project(root,template="blank",model="demo-model",execution_source="host")
            folder = local_directory(root)
            role = config.source_document("characters/researcher.yaml")
            role["permissions"]["write"]["notes"]["actions"].append("replace")
            (folder/"characters/researcher.yaml").write_text(yaml.safe_dump(role))
            notes = config.source_document("states/notes.yaml")
            notes["domain_fields"]["count"] = {"type":"number","description":"Exact count"}
            (folder/"states/notes.yaml").write_text(yaml.safe_dump(notes))
            async with Node(root,auto_drive=False) as node:
                url = "http://127.0.0.1:8765"
                transport = httpx.ASGITransport(app=create_app(node,manage_lifecycle=False))
                caps = {k:v for k,v in DEMO_CAPABILITIES.items() if k not in {"model","model_admission"}}
                registration = node.auth.issue_host("counter","demo-model",caps)
                async with HostClient(url,registration["token"],transport=transport) as host:
                    run = await host.prepare((await host.instances())[0]["instance_id"])
                    await run.claim_start()
                    await run.started("math-count")
                    async with httpx.AsyncClient(transport=transport,headers={"Authorization":"Bearer "+run.token}) as client:
                        async with streamable_http_client(url+"/mcp",http_client=client) as (read,write,_), ClientSession(read,write) as session:
                            await session.initialize()
                            async def call(action,args):
                                reply = await session.call_tool("state__"+action,args)
                                self.assertFalse(reply.isError,reply.content)
                                self.assertEqual(json.loads(reply.content[0].text),reply.structuredContent)
                                return reply.structuredContent["result"]
                            n = 10**400+1
                            saved = await call("append",{"material":"notes","entry":{"domain":{"body":"proof","count":n}}})
                            rid, = saved["result"]["record_ids"]
                            ref = {"material":"notes","id":rid}
                            old = await call("get",{**ref,"include_revision":True})
                            self.assertEqual(n,old["record"]["domain"]["count"])
                            changed = await call("replace",{**ref,"expected_revision":old["revision"],"patch":{"domain":{"count":n+1}}})
                            successor, = changed["result"]["record_ids"]
                            result = await call("get",{"material":"notes","id":successor})
                            self.assertEqual({"body":"proof","count":n+1},result["record"]["domain"])
                            self.assertIs(type(result["record"]["domain"]["count"]),int)
                            self.assertEqual("void",node.store.get_record("notes",rid)["record_state"])
                            missing = await call("append",{"material":"notes","entry":{"domain":{"body":"unmeasured"}}})
                            no_count, = missing["result"]["record_ids"]
                            ids = {"in":[no_count,successor,rid,successor]}
                            for condition,expected in (({"gt":n},[successor]),({"exists":False},[no_count]),({"eq":None},[])):
                                page = await call("query",{"material":"notes","where":{"id":ids,"domain.count":condition},
                                                           "fields":["id"]})
                                self.assertEqual(expected,[item["id"] for item in page["items"]])

    async def test_executor_paths_use_project_root_from_another_working_directory(self):
        from cordate_executors.driver import Driver, create_adapter
        from cordate_executors.own_api import ResponsesAdapter

        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            config = initialize_project(project, template="api", model="actual-model")
            source = config.source_document("agents.yaml")
            source["executors"]["codex"]["command"] = "bin/local-codex"
            source["executors"]["own_api"] = {"kind":"custom_api"}
            source["executors"]["own_api"]["options"] = {
                "auth": {"type": "oauth", "token_file": ".cordate/oauth.json"}
            }
            source["executors"]["path_codex"] = {"kind": "codex", "command": "codex"}
            authored = yaml.safe_dump(source, sort_keys=False)
            (local_directory(project) / "agents.yaml").write_text(authored, encoding="utf-8")
            command = project / "bin/local-codex"
            command.parent.mkdir()
            command.write_text(
                "#!/bin/sh\nprintf 'codex test-local\\n'\n", encoding="utf-8"
            )
            command.chmod(0o700)
            credentials = project / ".cordate/oauth.json"
            credentials.parent.mkdir(exist_ok=True)
            credentials.write_text(json.dumps({"access_token": "local-test-token"}))
            unrelated = Path(directory) / "unrelated"
            unrelated.mkdir()

            async with httpx.AsyncClient(trust_env=False) as api_client, Node(
                project, auto_drive=False
            ) as node:

                def adapter_factory(options):
                    if options["kind"] == "custom_api":
                        return ResponsesAdapter(options, client=api_client)
                    return create_adapter(options)

                driver = Driver(
                    node.config,
                    node.runtime,
                    node.tools,
                    adapter_factory=adapter_factory,
                )
                try:
                    with contextlib.chdir(unrelated):
                        cli = await driver._adapter("codex")
                        capabilities = await cli.capabilities()
                        self.assertTrue(capabilities["available"], capabilities)
                        self.assertEqual("codex test-local", capabilities["version"])
                        api = await driver._adapter("own_api")
                        self.assertTrue(api.credentials.available())
                        self.assertEqual(
                            "local-test-token", await api.credentials.bearer()
                        )
                        path_cli = await driver._adapter("path_codex")
                        self.assertEqual("codex", path_cli.command)
                finally:
                    await driver.close()
                self.assertEqual(
                    authored, (local_directory(project) / "agents.yaml").read_text(encoding="utf-8")
                )

    async def test_deterministic_demo_completes_real_flow_and_review(self):
        with tempfile.TemporaryDirectory() as directory:
            report = await run_demo(Path(directory) / "demo")
            self.assertTrue(report["project_completed"])
            self.assertFalse(report["uses_language_model"])
            self.assertEqual(report["numerical_result"]["estimate"], 3.1392)
            self.assertEqual(report["budget"]["reserved_tokens"], 0)
            self.assertAlmostEqual(report["budget"]["reserved_seconds"], 0)
            self.assertTrue(all(x["status"] == "closed" for x in report["instances"]))

    async def test_core_import_and_single_node_do_not_import_executors_or_iroh(self):
        source = str(Path(__file__).resolve().parents[1] / "src")
        script = """
import sys, importlib.abc, tempfile, asyncio
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'iroh','cordate_executors','openai'}:
            raise AssertionError('Optional integration was imported: '+fullname)
sys.meta_path.insert(0,Block())
from cordate.scaffold import initialize_project
from cordate.app import Node
async def main():
    with tempfile.TemporaryDirectory() as d:
        initialize_project(d+'/project',template='demo')
        async with Node(d+'/project',auto_drive=False) as n:
            assert n.state.ready
asyncio.run(main())
"""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys;sys.path.insert(0," + repr(source) + ");" + script,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
