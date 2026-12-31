from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cordate import catalog_updates, pricing
from cordate.config import agent_profiles
from cordate.errors import ResearchError
from cordate.web.home import create_home_app


class WorkbenchPluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = patch.dict(
            os.environ,
            {
                "XDG_DATA_HOME": str(self.root / "data"),
                "XDG_CONFIG_HOME": str(self.root / "config"),
                "XDG_STATE_HOME": str(self.root / "state"),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    async def test_english_onboarding_keeps_tool_names_and_node_profile_fields(self):
        from cordate.workbench_plugin import create_server

        server = create_server(language="en")
        tools = {tool.name: tool for tool in await server.list_tools()}
        self.assertIn("Preview with create", tools["manage_project"].description)
        response = await server.call_tool("manage_project", {"action": "create", "problem": "Research question"})
        result = json.loads(response[0].text)
        self.assertEqual("needs_profile", result["status"])
        self.assertEqual("node_profile_required", result["error"]["code"])
        self.assertEqual(["display_name", "owner_name", "contact"], result["error"]["details"]["missing"])
        self.assertIn("Node name", result["error"]["message"])
        self.assertIn("Ask for fields", result["instruction"])
        response = await server.call_tool("manage_project", {
            "action": "continue", "continuation": result["continuation"],
            "node_profile": {"display_name": "Test node", "owner_name": "Test user", "owner_email": "test@example.org"},
        })
        preview = json.loads(response[0].text)
        research = next(item for item in preview["choices"] if item["id"] == "research")
        self.assertEqual({"id": "research", "name": "通用研究", "display_name": "General Research"}, research)
        self.assertIn("Runtime settings", preview["runtime_defaults"]["hint"])

    async def test_unbound_stdio_directories_match_web_and_report_delta(self):
        root = self.root / "plans"
        root.mkdir()
        names = ("first", "second")
        for name in names:
            folder = root / name
            folder.mkdir()
            (folder / "agents.yaml").write_text("name: 同名方案\ndeployment: {}")
        broken = root / "bad"
        broken.mkdir()
        (broken / "agents.yaml").write_text("name: [")
        server = Path(__file__).resolve().parents[1] / "plugins/cordate-workbench/bin/start"
        async with stdio_client(StdioServerParameters(command=str(server), env=dict(os.environ))) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                tools = await client.list_tools()
                self.assertEqual(
                    {
                        "open_workbench",
                        "project_status",
                        "task_center",
                        "dispatch_task",
                        "manage_project",
                        "configuration_directories",
                        "configure_environment",
                        "update_model_catalog",
                    },
                    {tool.name for tool in tools.tools},
                )

                async def call(action):
                    res = await client.call_tool(
                        "configuration_directories", {"action": action, "path": str(root)}
                    )
                    self.assertFalse(res.isError, res.content)
                    return json.loads(res.content[0].text)

                result = await call("add")
                self.assertEqual(2, result["directories"][0]["count"])
                self.assertEqual(1, len(result["directories"][0]["issues"]))
                self.assertEqual(2, len((await call("scan"))["added"]))
                self.assertEqual([], (await call("scan"))["added"])
                self.assertFalse((self.root / "config/cordate/desktop-plugin.json").exists())
                root.rename(self.root / "offline")
                offline = await call("scan")
                self.assertEqual("unavailable", offline["directories"][0]["status"])
                self.assertEqual(2, len(offline["no_longer_visible"]))
                self.assertEqual(offline["directories"], agent_profiles.directory_report()["directories"])
                self.assertEqual([], (await call("remove"))["directories"])

    async def test_project_preview_requires_confirmation_of_scheme_and_exact_problem(self):
        from cordate.workbench_plugin import create_server
        from cordate.web import onboarding
        from cordate.config import load_project

        server = create_server()
        async def call(action, **args):
            content = await server.call_tool("manage_project", {"action":action, **args})
            return json.loads(content[0].text)

        problem = "二维闭曲面的薛定谔方程逐点收敛问题"
        expanded = problem + "\n研究不同曲面上的收敛阈值。"
        card = {"display_name":"验证节点", "owner_name":"测试联系人", "owner_email":"test@example.org"}
        async def launch(root, *, joining):
            return {"url":"http://127.0.0.1:18761", "name":load_project(root).project["name"]}

        with patch.object(onboarding, "launch", side_effect=launch) as started:
            missing = await call("create", problem=problem, proposed_problem=expanded)
            self.assertEqual("needs_profile", missing["status"])
            preview = await call("continue", continuation=missing["continuation"], node_profile=card)
            token = preview["continuation"]
            self.assertEqual(("needs_confirmation","pharos",expanded,problem),
                             (preview["status"],preview["recommended"],preview["problem"],preview["original_problem"]))
            self.assertFalse((self.root/"data/cordate/projects").exists())
            self.assertEqual("needs_confirmation",(await call("continue",continuation=token))["status"])
            bad = await call("confirm", continuation=token, problem="另一个未经确认的题目")
            self.assertEqual("preview_changed", bad["error"]["code"])
            started.assert_not_called()
            result = await call("confirm", continuation=token)
            self.assertEqual("pharos",result["configuration"])
            self.assertEqual(expanded, load_project(Path(result["directory"])).problem)
            self.assertEqual(result, await call("confirm",continuation=token))
            started.assert_awaited_once()

            draft = await call("create", problem=problem, proposed_problem=expanded, node_profile=card)
            override = await call("confirm", continuation=draft["continuation"], configuration="danus", problem=problem)
            self.assertEqual("danus",override["configuration"])
            self.assertEqual(problem,load_project(Path(override["directory"])).problem)
            draft = await call("create", problem="整理访谈记录", node_profile=card)
            self.assertEqual("research",draft["recommended"])
            self.assertEqual("cancelled",(await call("cancel",continuation=draft["continuation"]))["status"])
            self.assertEqual("cancelled",(await call("confirm",continuation=draft["continuation"]))["status"])
            self.assertEqual(2, started.await_count)

    async def test_plugin_model_follows_creation_through_confirmation_and_adoption(self):
        from cordate.config import load_project
        from cordate.web import onboarding
        from cordate.workbench_plugin import create_server

        card = {"display_name":"本机", "owner_name":"测试", "owner_email":"test@example.org"}
        async def call(server, action, **values):
            result = await server.call_tool("manage_project", {"action":action, **values})
            return json.loads(result[0].text)

        async def launch(root, *, joining):
            return {"url":"http://127.0.0.1:18761"}

        with patch.object(onboarding, "launch", side_effect=launch):
            for client, model in (("codex","gpt-6.2-astra"), ("claude","claude-fable-5-2")):
                server = create_server(client)
                for scheme in ("danus", "research", "pharos"):
                    with self.subTest(client=client, scheme=scheme):
                        preview = await call(server, "create", problem="同一个题面", configuration=scheme, node_profile=card)
                        self.assertEqual(model, preview["runtime_defaults"]["model"])
                        token = preview["continuation"]
                        created = await call(server, "confirm", continuation=token)
                        self.assertEqual(created, await call(server, "confirm", continuation=token))
                        self.assertEqual(preview["runtime_defaults"],created["runtime_settings"])
                        cfg = load_project(Path(created["directory"]))
                        for group in cfg.groups:
                            resolved = cfg.resolve(group)
                            self.assertEqual(model,resolved["model"])
                            if resolved["flow_id"]:
                                for step in cfg.flows[resolved["flow_id"]]["steps"]:
                                    self.assertEqual(model,cfg.resolve(group,step=step["id"])["model"])
                        if scheme == "danus":
                            self.assertEqual(client,cfg.resolve("verification")["executor"])
                            self.assertIn(model,cfg.raw["model_policies"]["reviewer_models"]["allowed_model_ids"])
                        if scheme == "pharos":
                            self.assertEqual("ultra" if client=="codex" else "max", cfg.resolve("main")["reasoning_effort"])

            server = create_server("codex")
            blocked = await call(server, "create", configuration="danus", problem="自选模型", runtime={"model":"other-model"})
            self.assertEqual("model_forbidden", blocked["error"]["code"])
            preview = await call(server, "create", configuration="danus", problem="自选模型", runtime={"model":"gpt-6.1-astra"})
            self.assertEqual("gpt-6.1-astra",preview["runtime_defaults"]["model"])
            created = await call(server, "confirm", continuation=preview["continuation"])
            self.assertEqual("gpt-6.1-astra",load_project(Path(created["directory"])).resolve("verification")["model"])
            self.assertEqual("gpt-6.2-astra",agent_profiles.profile_runtime_defaults("danus")["model"])

    async def test_catalog_commit_visible_to_web_preserves_prior_and_cross_version_cost(self):
        original = catalog_updates.review_catalog()
        model = "openai/gpt-6.2-sol"
        rates = {"USD": {"standard": {"input": "123", "output": "234", "cache_read": "1"}}}
        source = "https://developers.openai.com/api/docs/pricing"
        item = {
            "model": model,
            "status": "changed",
            "evidence": "测试数据，仅限临时目录",
            "sources": [source],
            "plan": rates,
            "effort": {"levels": ["low"], "default": "low", "reference": source},
        }
        applied = catalog_updates.publish_catalog(original["revision"], [item])
        self.assertEqual(applied, catalog_updates.publish_catalog(original["revision"], [item]))
        self.assertEqual(1, len(list(pricing.local_catalog_directory().glob("*.json"))))
        at = pricing.instant(applied["applied_at"])
        before = (at - timedelta(microseconds=1)).isoformat()
        self.assertEqual(original["models"][model], pricing.catalog_at(before)["models"][model])
        charge = pricing.quotes(
            "openai",
            "gpt-6.2-sol",
            {"total": 1, "input": 1, "output": 0, "cached": 0, "written": 0},
            applied["applied_at"],
            since=before,
        )
        self.assertLess(float(charge["USD"]["min"]), float(charge["USD"]["max"]))
        app = create_home_app(8764)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8764"
        ) as client:
            data = (await client.get("/api/workbench/prices")).json()
            self.assertEqual(rates["USD"], data["models"][model]["USD"])
            self.assertEqual(["low"], data["effort_reference"][model]["levels"])
        version = catalog_updates.review_catalog()["revision"]
        with self.assertRaises(ResearchError):
            catalog_updates.publish_catalog(version, [{**item, "sources": ["https://example.org/price"]}])
        self.assertEqual(version, catalog_updates.review_catalog()["revision"])
        with ThreadPoolExecutor(2) as pool:
            jobs = [
                pool.submit(
                    catalog_updates.publish_catalog,
                    version,
                    [{"model": model, "status": "pending", "evidence": "未核对 " + str(n)}],
                )
                for n in (1, 2)
            ]
            self.assertEqual(1, sum(job.exception() is None for job in jobs))
            self.assertEqual(["version_conflict"], [job.exception().code for job in jobs if job.exception()])
        self.assertEqual(1, len(list(pricing.local_catalog_directory().glob("*.json"))))
        retired = {"model": model, "status": "retired", "sources": [source], "evidence": "临时测试"}
        catalog_updates.publish_catalog(catalog_updates.review_catalog()["revision"], [retired])
        self.assertNotIn(model, catalog_updates.review_catalog()["models"])
        self.assertIn(model, pricing.catalog_at(applied["applied_at"])["models"])

    async def test_bound_controller_is_woken_only_for_the_registered_local_host(self):
        from types import SimpleNamespace
        from cordate import desktop_plugin

        private = self.root / "private"
        private.mkdir()
        node = SimpleNamespace(
            private=private, config=SimpleNamespace(deployment={"execution_source": "host"})
        )
        binding = Path(os.environ["XDG_CONFIG_HOME"]) / "cordate/desktop-plugin.json"
        binding.parent.mkdir(parents=True)
        binding.write_text(json.dumps({"private_directory": str(private), "url": "http://127.0.0.1:18888"}))
        (private / "desktop-host.json").write_text("{}")
        with patch.object(desktop_plugin, "ensure_scheduler", return_value=True) as start:
            self.assertFalse(desktop_plugin.activate_bound_host(node, "https://example.org"))
            self.assertTrue(desktop_plugin.activate_bound_host(node, "http://127.0.0.1:19999"))
            self.assertEqual("http://127.0.0.1:19999", json.loads(binding.read_text())["url"])
            start.assert_called_once_with(binding)
