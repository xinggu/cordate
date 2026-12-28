import tempfile
import unittest
from pathlib import Path

from cordate.app import Node
from cordate.scaffold import initialize_project
from cordate.spaces import location
from cordate.web.spaces import ProjectSpaces


class SpaceHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_system_goal_follows_run_control_without_a_material(self):
        import httpx
        from cordate.web.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "topic"
            initialize_project(root, template="blank", model="fixture")
            async with Node(root, auto_drive=False) as node:
                app = create_app(node, manage_lifecycle=False)
                credential = node.auth.token_file.read_text().strip()
                headers = {"Authorization": "Bearer " + credential}
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                             headers=headers) as client:
                    self.assertIsNone(node.state.goal_material)
                    first = (await client.get("/api/workbench/summary")).json()
                    self.assertEqual({"mode": "system", "status": "running"}, first["goal_phase"])
                    self.assertEqual("blank", first["agent_profile"]["template"])
                    self.assertEqual({"notes": "研究笔记"}, first["agent_profile"]["material_labels"])
                    self.assertEqual({"researcher": "研究者"}, first["agent_profile"]["role_labels"])
                    self.assertEqual({"researcher": "researcher"}, first["roles"])
                    for action, status in (("pause", "paused"), ("stop", "stopped")):
                        receipt = await client.post("/api/project/control", json={"action": action})
                        self.assertEqual("committed", receipt.json()["status"])
                        current = (await client.get("/api/workbench/summary")).json()
                        self.assertEqual({"mode": "system", "status": status}, current["goal_phase"])
                        self.assertFalse(current["runtime"]["project_completed"])
                    path = "states/notes.yaml"
                    customized = node.config.read_text(path).replace("研究笔记", "自定名称", 1)
                    await node.edit_config({path: customized}, node.config.version)
                    edited = (await client.get("/api/workbench/summary")).json()
                    self.assertEqual({}, edited["agent_profile"]["material_labels"])

    async def test_materials_page_supports_progress_without_single_record_handoffs(self):
        import httpx
        from cordate.web.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "topic"
            initialize_project(root, template="blank", model="fixture")
            async with Node(root, auto_drive=False) as node:
                app = create_app(node, manage_lifecycle=False)
                headers = {"Authorization": "Bearer " + node.auth.token_file.read_text().strip()}
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                             headers=headers) as client:
                    catalog = (await client.get("/api/spaces")).json()
                    self.assertTrue(catalog["managed"])
                    self.assertNotIn("inputs", catalog)
                    self.assertNotIn("deliveries", catalog)
                    self.assertEqual(200, (await client.get("/api/spaces/progress")).status_code)
                    for method, path in (("POST", "pin"), ("POST", "deliver"), ("GET", "inputs/old")):
                        self.assertEqual(404, (await client.request(method, "/api/spaces/" + path)).status_code)

                    instance = node.runtime.list_instances()[0]
                    node.store.put_local("instances", "retired", {**instance, "instance_id":"retired",
                                         "status":"closed", "slot":None})
                    before = (await client.get("/api/instances")).json()["items"]
                    current = (await client.get("/api/instances?include_history=false")).json()["items"]
                    self.assertIn("retired", {item["instance_id"] for item in before})
                    self.assertNotIn("retired", {item["instance_id"] for item in current})

    async def test_recovery_checks_staged_bytes_and_preserves_edits_after_catalog_commit(self):
        import json
        from unittest.mock import patch
        from cordate.config.sources import config_paths,content_digest
        from cordate.errors import ResearchError
        from cordate.spaces import profile_path,save_catalog,write_profile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/"project"
            initialize_project(root,template="blank",model="fixture")
            async with Node(root,auto_drive=False) as node:
                spaces = ProjectSpaces(node)
                pending = root/".cordate/pending-adoption"
                staged = pending/"profile"
                write_profile(staged,node.config._files)
                target = profile_path(root,"second")
                prompt = staged/"prompts/researcher.md"
                original = prompt.read_bytes()
                marker = {"key":"second","template":"fixture","name":"Second","sha":content_digest(config_paths(staged))}
                (pending/"adopt.json").write_text(json.dumps(marker))
                prompt.write_bytes(b"incomplete")
                with self.assertRaises(ResearchError) as broken:
                    await spaces.finish_adoption()
                self.assertEqual("workspace_conflict",broken.exception.code)
                self.assertFalse(target.exists())
                self.assertNotIn("second",spaces.catalog()["profiles"])
                prompt.write_bytes(original)
                with patch("cordate.web.spaces.shutil.rmtree",side_effect=OSError("interrupted cleanup")):
                    with self.assertRaises(OSError):
                        await spaces.finish_adoption()
                doc = spaces.catalog()
                doc["profiles"]["second"]["progress_input"] = "chosen-later"
                save_catalog(root,doc)
                (target/"prompts/researcher.md").write_text("updated after adoption")
                await spaces.finish_adoption()
                self.assertFalse(pending.exists())
                self.assertEqual(doc,spaces.catalog())
                self.assertEqual("updated after adoption",(target/"prompts/researcher.md").read_text())

    async def test_discovered_adoption_keeps_node_responsive_and_recovers_with_source_offline(self):
        import asyncio
        import shutil
        import threading
        from unittest.mock import patch
        from cordate.config import workbench
        from cordate.config.sources import template_directory
        from cordate.errors import ResearchError
        from cordate.spaces import PROFILES, profile_path
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ",{"XDG_DATA_HOME":tmp}):
            root = Path(tmp).resolve()/"topic"
            initialize_project(root,template="blank",model="fixture",execution_source="host")
            source = root.parent/"external"
            shutil.copytree(template_directory("blank"),source)
            (source/"project.yaml").unlink()
            (source/"prompts/researcher.md").write_text("adopted research prompt")
            alias = source.with_name("EXTERNAL")
            registered = alias if alias.exists() and alias.samefile(source) else source
            settings = workbench.save({"paths":[str(registered)],"profile":{},"revision":0})
            template, = workbench.discovered()
            async with Node(root,auto_drive=False) as node:
                spaces = ProjectSpaces(node)
                before = spaces.catalog()
                entered, release = threading.Event(), threading.Event()
                prepare = spaces._prepare_adoption
                def waiting(*args):
                    entered.set()
                    if not release.wait(4):
                        raise TimeoutError("node loop did not advance during source read")
                    return prepare(*args)
                with patch.object(spaces,"_prepare_adoption",side_effect=waiting):
                    work = asyncio.create_task(spaces.add(template,"fixture","pi",None))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait,2))
                        self.assertTrue((await asyncio.wait_for(node.status(),1))["state"]["ready"])
                        work.cancel()
                        await asyncio.sleep(.01)
                        self.assertFalse(work.done())
                    finally:
                        release.set()
                        outcome, = await asyncio.gather(work,return_exceptions=True)
                    self.assertIsInstance(outcome,asyncio.CancelledError)
                self.assertEqual(before,spaces.catalog())
                self.assertEqual(set(before["profiles"]),{d.name for d in (root/PROFILES).iterdir()})
                with patch("cordate.web.spaces.save_catalog",side_effect=OSError("disk interrupted")):
                    with self.assertRaises(OSError):
                        await spaces.add(template,"fixture","pi",None)
                self.assertTrue((root/".cordate/pending-adoption/adopt.json").is_file())
                source.rename(root.parent/"offline")
                key = await spaces.add(template,"fixture","pi",None)
                self.assertEqual("adopted research prompt",(profile_path(root,key)/"prompts/researcher.md").read_text())
                self.assertEqual(key,await spaces.add(template,"fixture","pi",None))
                self.assertEqual(len(before["profiles"])+1,len(spaces.catalog()["profiles"]))
                self.assertFalse((root/".cordate/pending-adoption").exists())
                (root.parent/"offline").rename(source)
                workbench.save({**settings,"paths":[str(registered),str(root.parent)]})
                canonical = next(k for k,p in workbench.discovered().items() if p.samefile(source))
                if registered != source:
                    self.assertNotEqual(template,canonical)
                self.assertEqual(key,await spaces.add(canonical,"fixture","pi",None))
                with self.assertRaises(ResearchError) as denied:
                    await spaces.add(template,"fixture","pi","remote")
                self.assertEqual("unknown_template",denied.exception.code)

    async def test_extensions_follow_the_selected_configuration(self):
        from unittest.mock import AsyncMock, patch
        import yaml
        from cordate.config.sources import local_directory
        from cordate.spaces import load_spaces, save_catalog, write_profile, profile_path
        from cordate.config.sources import config_paths

        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()/"topic"
            initialize_project(root,template="blank",model="fixture",execution_source="host")
            primary=location(root)[1]
            config_folder=local_directory(root)
            write_profile(profile_path(root,"second"),{k:v.read_bytes() for k,v in config_paths(config_folder).items()})
            raw=yaml.safe_load((config_folder/"agents.yaml").read_text())
            raw["deployment"]["extensions"]=["test-protocol"]
            (config_folder/"agents.yaml").write_text(yaml.safe_dump(raw))
            catalog=load_spaces(root)
            catalog["profiles"]["second"]={"name":"second"}
            catalog["execution"]={"space":"second","mode":"continuous"}
            save_catalog(root,catalog)
            extension=AsyncMock()
            with patch("cordate.extensions.install_extensions",new=AsyncMock(return_value=[extension])) as install:
                async with Node(root,auto_drive=False) as node:
                    install.assert_not_awaited()
                    manager=ProjectSpaces(node)
                    manager.switch({"space":primary,"mode":"continuous"})
                    await node.runtime.reconcile()
                    install.assert_awaited_once()
                    self.assertGreater(extension.reconcile.await_count,0)
                    manager.switch({"space":"second","mode":"continuous"})
                    extension.reconcile.reset_mock()
                    await node.runtime.reconcile()
                    extension.reconcile.assert_not_awaited()
