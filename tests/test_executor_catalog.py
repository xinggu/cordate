import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from cordate.executor_catalog import codex_models, claude_models, harness_models, provider_models, discover
from cordate.node_info import NodeInfo, display_names
from cordate.errors import ResearchError
from cordate.web.home import create_home_app


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    def test_exact_models_and_model_specific_effort(self):
        records = codex_models({"models":[
            {"slug":"a","visibility":"list","default_reasoning_level":"high","supported_reasoning_levels":[{"effort":"high"}]},
            {"slug":"internal","visibility":"hide"},
            {"slug":"other","visibility":"list"},
        ]})
        self.assertEqual([m["id"] for m in records], ["a","other"])
        self.assertEqual(("high",["high"]),(records[0]["default"],records[0]["levels"]))
        self.assertIsNone(records[1]["levels"])
        reply={"type":"control_response","response":{"request_id":"catalog","response":{"models":[
            {"value":"default","resolvedModel":"model-a","supportsEffort":True,"supportedEffortLevels":["low","high"]},
            {"value":"sonnet","resolvedModel":"model-a"},{"value":"haiku","resolvedModel":"model-b","supportsEffort":False},
        ]}}}
        claude=claude_models(json.dumps(reply).encode())
        self.assertEqual([("model-a",["low","high"]),("model-b",[])],[(m["id"],m["levels"]) for m in claude])

    def test_harness_and_provider_levels(self):
        schema={"$defs":{"generated":{"anyOf":[{"properties":{
            "models":{"default":[{"id":"one"},{"id":"two"}]},
            "reasoningEffort":{"anyOf":[{"const":"off"},{"anyOf":[{"const":"high"},{"const":"max"}]}]},
        }}]}}}
        local=harness_models(schema)
        self.assertEqual(["off","high","max"],local[1]["levels"])
        online=provider_models({"data":[{"id":"one","effort":{"supported_levels":["low","high"],"default_level":"high"}},{"id":"new"}]},local)
        self.assertEqual(["off","high"],online[0]["levels"])
        self.assertEqual("high", online[0]["default"])
        self.assertIsNone(online[1]["levels"])

    async def test_arbitrary_project_command_not_invoked_and_host_levels_intersect(self):
        with patch("cordate.executor_catalog.cli_paths",return_value=["/opt/trusted/codex"]), patch(
                "cordate.executor_catalog.command_output",new_callable=AsyncMock) as probe:
            result=await discover("codex",{"command":"/tmp/other-program"},Path.cwd())
            self.assertFalse(result["models"]);probe.assert_not_awaited()
        hosts=[{"model":"m","capabilities":{"reasoning_effort":True,"reasoning_efforts":s}} for s in (["a","b"],["b","c"])]
        self.assertEqual(["b"],(await discover("host",{},Path.cwd(),hosts))["models"][0]["levels"])

    async def test_workbench_host_catalog_reads_active_settings_and_tracks_visible_changes(self):
        from cordate.app import Node
        from cordate.scaffold import initialize_project
        from cordate.web.server import create_app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "topic"
            initialize_project(root, template="blank", model="fixture-model", execution_source="host")
            async with Node(root, auto_drive=False) as node:
                node.store.put_local("auth_host", "historical", {
                    "host_id":"host_historical", "model":"obsolete-model", "revoked":True,
                })
                first = node.auth.issue_host("first", "fixture-model", {
                    "reasoning_effort":True, "reasoning_efforts":["low","medium"],
                    "models":["fixture-model","unattested-alias"],
                })
                second = node.auth.issue_host("second", "fixture-model", {
                    "reasoning_effort":True, "reasoning_efforts":["medium","high"],
                })
                read = node.store.list_local

                def no_host_history(namespace):
                    self.assertNotEqual("auth_host", namespace)
                    return read(namespace)

                with (patch.object(node.store, "list_local", side_effect=no_host_history),
                      patch("cordate.executor_catalog.discover", wraps=discover) as probe,
                      patch("cordate.executor_catalog.inventory", return_value={"pi":{"adapter":False}})):
                    app = create_app(node, manage_lifecycle=False)
                    url = "http://127.0.0.1:8765"
                    headers = {"Authorization":"Bearer " + node.auth.token_file.read_text().strip()}
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=url,
                                                 headers=headers) as client:
                        route = "/api/workbench/executors/host/models"

                        async def catalog():
                            response = await client.get(route)
                            self.assertEqual(200, response.status_code)
                            return [(row["id"],row["levels"]) for row in response.json()["models"]]

                        async def installed():
                            response = await client.get("/api/workbench/executors")
                            self.assertEqual(200, response.status_code)
                            return response.json()["executors"]["host"]["installed"]

                        self.assertTrue(await installed())
                        self.assertEqual([("fixture-model", ["medium"])], await catalog())
                        self.assertEqual(1, probe.await_count)
                        node.auth.rotate_host(first["host_id"])
                        node.auth.update_host_capabilities(first["host_id"], {
                            "reasoning_effort":True, "reasoning_efforts":["low","medium"], "instant_message":True,
                        })
                        self.assertEqual([("fixture-model", ["medium"])], await catalog())
                        self.assertEqual(1, probe.await_count)

                        node.auth.update_host_capabilities(first["host_id"], {
                            "reasoning_effort":True, "reasoning_efforts":["high"],
                        })
                        self.assertEqual([("fixture-model", ["high"])], await catalog())
                        self.assertEqual(2, probe.await_count)
                        settings = (await client.get("/api/config?section=instructions")).json()
                        self.assertCountEqual(settings["host_efforts"], [
                            {"model":"fixture-model", "levels":["high"], "supported":True},
                            {"model":"fixture-model", "levels":["medium","high"], "supported":True},
                        ])
                        node.auth.revoke_host(first["host_id"])
                        self.assertEqual([("fixture-model", ["medium","high"])], await catalog())
                        node.auth.revoke_host(second["host_id"])
                        self.assertFalse(await installed())
                        self.assertEqual([], await catalog())
    async def test_unbound_api_reference_is_separate_from_cli_and_account_results(self):
        from cordate.executor_catalog import documented_models
        date, rows = documented_models()
        self.assertTrue(date)
        self.assertTrue(rows)
        for model, row in rows.items():
            self.assertEqual(model, row["id"])
            self.assertTrue(row["reference"].startswith("https://developers.openai.com/"))
            if row["default"]:
                self.assertIn(row["default"],row["levels"])
        with self.assertRaises(ResearchError):
            await discover("custom_api", {}, Path.cwd())
        with patch("cordate_executors.pi.installed",return_value=False):
            result = await discover("pi", {}, Path.cwd())
            self.assertEqual([],result["models"])
            self.assertIn("Goal",result["message"])
        message = "Pi requires a supported Node.js version."
        with (patch("cordate_executors.pi.installed", return_value=True),
              patch("cordate_executors.pi.catalog", side_effect=ResearchError("pi_node_version", message))):
            result = await discover("pi", {}, Path.cwd())
            self.assertEqual([], result["models"])
            self.assertEqual(message, result["message"])


    async def test_pi_setup_coalesces_checks_and_pre_setup_catalog_cannot_replace_fresh_result(self):
        import threading
        from cordate.config.sources import profile_library
        loop = asyncio.get_running_loop()
        checking, old_started, release_old = asyncio.Event(), asyncio.Event(), asyncio.Event()
        finish_check = threading.Event()
        probes = 0
        def check(*, verify):
            self.assertTrue(verify)
            loop.call_soon_threadsafe(checking.set)
            if not finish_check.wait(3):
                raise AssertionError("setup did not complete")
        async def discover(*args):
            nonlocal probes
            probes += 1
            if probes == 1:
                old_started.set()
                await release_old.wait()
                return {"models":[], "source":"old","message":"unavailable"}
            return {"models":[{"id":"working"}], "source":"new","message":""}
        with (tempfile.TemporaryDirectory() as tmp,patch.dict("os.environ", {"XDG_DATA_HOME":tmp}),
              patch("cordate.executor_catalog.discover", side_effect=discover),
              patch("cordate_executors.pi.ensure_runtime", side_effect=check) as install):
            app = create_home_app(8874)
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1",39000))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8874") as client:
                setup = "/api/workbench/executors/pi/setup"
                route = "/api/workbench/executors/pi/models"
                # The first unauthenticated request also initializes the local workbench credential.
                self.assertEqual(401, (await client.post(setup)).status_code)
                install.assert_not_called()
                client.headers["Authorization"]="Bearer "+(profile_library().parent/"workbench/operator.token").read_text().strip()
                old = asyncio.create_task(client.get(route))
                requests = []
                try:
                    await asyncio.wait_for(old_started.wait(), 3)
                    requests = [asyncio.create_task(client.post(setup)) for _ in range(3)]
                    await asyncio.wait_for(checking.wait(), 3)
                    finish_check.set()
                    results = await asyncio.gather(*requests)
                    self.assertTrue(all(reply.json() == {"installed":True} for reply in results))
                    self.assertEqual("new", (await client.get(route)).json()["source"])
                    release_old.set()
                    self.assertEqual("old", (await old).json()["source"])
                    self.assertEqual("new", (await client.get(route)).json()["source"])
                finally:
                    finish_check.set()
                    release_old.set()
                    await asyncio.gather(old, *requests, return_exceptions=True)
                self.assertEqual(2, probes)
                install.assert_called_once_with(verify=True)

    async def test_public_maintenance_and_authorized_probe_cache(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict("os.environ",{"XDG_DATA_HOME":tmp}):
            transport=httpx.ASGITransport(app=create_home_app(8874),client=("127.0.0.1",39000))
            async with httpx.AsyncClient(transport=transport,base_url="http://127.0.0.1:8874") as client:
                items=(await client.get("/api/workbench/maintenance")).json()["item"]
                self.assertTrue(all({"name","when","check","where","verify","sources","interval_days"}<=set(x) for x in items))
                route="/api/workbench/executors/codex/models"
                self.assertEqual(401,(await client.get(route)).status_code)
                from cordate.config.sources import profile_library
                client.headers["Authorization"]="Bearer "+(profile_library().parent/"workbench/operator.token").read_text().strip()
                # Routes capture their discovery function at registration.
                with patch("cordate.executor_catalog.discover",new_callable=AsyncMock,
                           return_value={"models":[{"id":"m","levels":["high"]}],"source":"fixture","message":""}) as probe:
                    transport2=httpx.ASGITransport(app=create_home_app(8874),client=("127.0.0.1",39000))
                    async with httpx.AsyncClient(transport=transport2,base_url="http://127.0.0.1:8874",headers=client.headers) as checked:
                        responses=await asyncio.gather(checked.get(route), checked.get(route))
                        self.assertTrue(all(r.status_code==200 for r in responses))
                        self.assertEqual(1,probe.await_count)
                        self.assertEqual("m",(await checked.get(route+"?refresh=true")).json()["models"][0]["id"])
                        self.assertEqual(2,probe.await_count)
                        self.assertEqual(400,(await checked.get(route+"?binding=untrusted")).status_code)


class IdentityTests(unittest.TestCase):
    def test_profile_reads_follow_other_writers_and_preserve_independent_defaults(self):
        import os
        from cordate.config.sources import atomic_write
        with tempfile.TemporaryDirectory() as temp:
            first = NodeInfo(Path(temp))
            peer = NodeInfo(Path(temp))
            self.assertEqual({"display_name":"Primary"}, first.profile({"display_name":"Primary"}))
            self.assertEqual({"display_name":"Other"}, peer.profile({"display_name":"Other"}))
            first.update({"display_name":"Alpha"})
            with patch("cordate.node_info.json.load", wraps=json.load) as parse:
                for _ in range(20):
                    peer.profile({})["display_name"] = "discard"
                self.assertEqual(1, parse.call_count)
                self.assertEqual("Alpha", peer.read()["profile"]["display_name"])
                peer.read()["profile"]["display_name"] = "discard"
                original = peer.path.stat()
                atomic_write(peer.path, peer.path.read_bytes().replace(b"Alpha",b"Bravo"))
                os.utime(peer.path, ns=(original.st_atime_ns, original.st_mtime_ns))
                self.assertEqual({"display_name":"Bravo"}, peer.profile({}))
                self.assertEqual(2, parse.call_count)
                self.assertEqual({"display_name":"Bravo"}, first.profile({}))
            # An explicitly empty saved card also overrides a nonempty per-config default.
            peer.update({}, expected={"display_name":"Bravo"})
            self.assertEqual({}, first.profile({"display_name":"Primary"}))

    def test_invalid_optional_fields_are_repairable_and_replaced_identity_is_never_overwritten(self):
        from cordate.config.sources import atomic_write
        with tempfile.TemporaryDirectory() as temp:
            info = NodeInfo(Path(temp))
            default = {"display_name":"Original"}
            atomic_write(info.path, json.dumps({"uid":info.uid, "profile":["bad"]}).encode())
            self.assertEqual(default, info.profile(default))
            info.update({"display_name":"Repaired"}, expected=default, default=default)
            foreign = {"uid":"a"*32 if info.uid != "a"*32 else "b"*32, "profile":{"display_name":"Other"}}
            atomic_write(info.path, json.dumps(foreign).encode())
            for action in (lambda:info.profile(default), lambda:info.update(default)):
                with self.assertRaises(ResearchError) as changed:
                    action()
                self.assertEqual("node_identity_conflict", changed.exception.code)
            self.assertEqual(foreign, json.loads(info.path.read_text()))

    def test_private_uid_is_preserved_and_names_can_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            a=NodeInfo(Path(tmp)/"a");b=NodeInfo(Path(tmp)/"b")
            self.assertNotEqual(a.uid,b.uid)
            for name in ("旧名","研究站"):
                a.update({"display_name":name})
                self.assertEqual(a.uid,NodeInfo(Path(tmp)/"a").uid)
            with self.assertRaises(ResearchError):
                a.update({"display_name":"研究站","uid":b.uid})
            b.update({"display_name":"研究站"})
            self.assertEqual({"a":"研究站（1）","b":"研究站（2）"},display_names({"b":b.profile({}),"a":a.profile({})}))
            self.assertNotIn("uid",a.profile({}))
