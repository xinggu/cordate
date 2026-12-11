import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from cordate.app import Node
from cordate.config import agent_profiles, load_project, prompt_library
from cordate.scaffold import initialize_project
from cordate.web.developer import provision
from cordate.web.home import create_home_app
from cordate.web.server import create_app


class DeveloperPrompts(unittest.IsolatedAsyncioTestCase):
    origin = "http://127.0.0.1:8766"

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"XDG_DATA_HOME": self.tmp.name, "XDG_CONFIG_HOME": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.auth = ("developer", provision().read_text().strip())
        self.client = self.browser(create_home_app(8766, developer=True))
        self.headers = {"origin": self.origin, "x-cordate-developer": "edit"}

    def browser(self, app, url=None, peer="127.0.0.1"):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 4444)), base_url=url or self.origin)
        self.addAsyncCleanup(client.aclose)
        return client

    async def doc(self, source, name):
        response = await self.client.get("/developer/documents", params={"source":source}, auth=self.auth)
        self.assertEqual(200, response.status_code, response.text[:400])
        return next(r for r in response.json()["items"] if r["name"] == name)

    async def save(self, source, row, text):
        return await self.client.post("/developer/documents", auth=self.auth, headers=self.headers,
                                      json={"source":source,"name":row["name"],"text":text,"version":row["version"]})

    async def test_actual_authority_at_every_read_and_write_boundary(self):
        ordinary = self.browser(create_home_app(8766))
        self.assertEqual(404, (await ordinary.get("/developer/", auth=self.auth)).status_code)
        for url in ("/developer/", "/developer/panel.js", "/developer/catalog", "/developer/documents?source=starters"):
            self.assertEqual(401, (await self.client.get(url)).status_code)
            self.assertEqual(401, (await self.client.get(url, headers={"authorization":"Bearer operator-fixture"})).status_code)
            self.assertEqual(200, (await self.client.get(url, auth=self.auth)).status_code)
        self.assertEqual(404, (await self.client.get("/static/developer_ui/index.html")).status_code)
        for headers in ({"origin":self.origin}, {"origin":"http://other.invalid","x-cordate-developer":"edit"}):
            r = await self.client.post("/developer/documents", auth=self.auth, headers=headers,json={})
            self.assertEqual(403,r.status_code)
        remote=self.browser(create_home_app(8766,developer=True),peer="192.0.2.1")
        self.assertEqual(403,(await remote.get("/developer/catalog",auth=self.auth)).status_code)

    async def test_external_navigation_form_file_session_and_logout(self):
        nav = {"accept":"text/html", "sec-fetch-mode":"navigate", "sec-fetch-site":"cross-site"}
        public = await self.client.get("/developer/", headers=nav, auth=self.auth)
        self.assertEqual(200, public.status_code)
        self.assertIn("credential-file", public.text)
        self.assertNotIn('id="entries"', public.text)
        self.assertEqual(403, (await self.client.get("/developer/catalog", auth=self.auth, headers=nav)).status_code)
        self.assertEqual(401, (await self.client.post("/developer/session", headers=self.headers,
                               json={"credential":"wrong"})).status_code)
        result = await self.client.post("/developer/session", headers=self.headers, json={"credential":self.auth[1]+"\n"})
        header = {"x-cordate-developer-session":result.json()["session"]}
        self.assertEqual(200, (await self.client.get("/developer/", headers=header)).status_code)
        self.assertEqual(200, (await self.client.get("/developer/panel.js")).status_code)
        self.assertEqual(401, (await self.client.get("/developer/catalog")).status_code)
        self.assertEqual(200, (await self.client.get("/developer/catalog", headers=header)).status_code)
        await self.client.post("/developer/logout", headers={**self.headers, **header})
        self.assertEqual(401, (await self.client.get("/developer/catalog", headers=header)).status_code)
        self.assertEqual(401, (await self.client.get("/developer/panel.js")).status_code)

    async def test_launch_ticket_is_same_origin_and_single_use(self):
        c = self.browser(create_home_app(8766, developer=True, launch_ticket="fixture-local-launch-ticket"))
        data = {"ticket":"fixture-local-launch-ticket"}
        self.assertEqual(403, (await c.post("/developer/session", json=data)).status_code)
        self.assertEqual(200, (await c.post("/developer/session", json=data, headers=self.headers)).status_code)
        self.assertEqual(401, (await c.post("/developer/session", json=data, headers=self.headers)).status_code)

    async def test_local_login_binds_session_to_owner_browser_and_current_credential(self):
        headers = {**self.headers, "sec-fetch-site": "same-origin"}
        with patch("cordate.web.developer.is_owner_browser", return_value=True) as verify:
            result = await self.client.post("/developer/session", headers=headers, json={"local": True})
        verify.assert_called_once_with("127.0.0.1", 4444, 8766)
        self.assertEqual(200, result.status_code)
        self.assertNotIn(self.auth[1], result.text)
        session = {"x-cordate-developer-session": result.json()["session"]}
        self.assertEqual(200, (await self.client.get("/developer/", headers=session)).status_code)
        provision().write_text("replacement-private-developer-fixture-value")
        self.assertEqual(401, (await self.client.get("/developer/", headers=session)).status_code)

    async def test_local_login_requires_same_origin_private_credential_and_verified_peer(self):
        headers = {**self.headers, "sec-fetch-site": "same-origin"}
        with patch("cordate.web.developer.is_owner_browser", return_value=False) as verify:
            for rejected in (self.headers, {**headers, "sec-fetch-site": "cross-site"},
                             {**headers, "origin": "http://unrelated.invalid"},
                             {**headers, "x-forwarded-for": "127.0.0.1"}):
                result = await self.client.post("/developer/session", headers=rejected, json={"local": True})
                self.assertEqual(403, result.status_code)
            verify.assert_not_called()
            result = await self.client.post("/developer/session", json={"local": True},
                                            headers={**headers, "authorization": "Bearer operator-fixture"})
            self.assertEqual(401, result.status_code)
            verify.assert_called_once()
        provision().unlink()
        with patch("cordate.web.developer.is_owner_browser", return_value=True) as verify:
            result = await self.client.post("/developer/session", headers=headers, json={"local": True})
            self.assertEqual(404, result.status_code)
            verify.assert_not_called()

    async def test_wire_capture_contains_complete_messages_and_tools(self):
        import json
        rows = (await self.client.get("/developer/documents?source=wire", auth=self.auth)).json()["items"]
        samples = {r["name"]: json.loads(r["text"]) for r in rows}
        self.assertTrue(all(not r["editable"] for r in rows))
        for name in ("new", "resume"):
            req = samples[f"pharos-pi-{name}.json"]
            self.assertEqual("developer", req["messages"][0]["role"])
            self.assertIn("## state 材料权限", req["messages"][0]["content"])
            self.assertNotIn("相邻的两个整数", req["messages"][0]["content"])
            self.assertIn("相邻的两个整数", str(req["messages"][-1]["content"]))
            self.assertEqual(9, len(req["tools"]))
        self.assertIn("assistant", [m["role"] for m in samples["pharos-pi-resume.json"]["messages"]])

    async def test_preview_covers_all_schemes_roles_steps_and_separates_authored_files(self):
        from dataclasses import replace
        from cordate.web.developer import _documents, _previews, _scheme_config
        from cordate.config.prompt_library import FRAMEWORK
        for base in {"blank", *(row["id"] for row in agent_profiles.catalog()["templates"])}:
            with self.subTest(base=base):
                config = _scheme_config(base)
                rows = [r for r in _documents("scheme/" + base) if r["kind"] == "组装预览"]
                self.assertEqual(set(config.characters), {r["role"] for r in rows})
                for group in config.groups:
                    flow = config.resolve(group).get("flow_id")
                    expected = {s["id"] for s in config.flows[flow]["steps"]} if flow else {None}
                    self.assertEqual(expected, {r["step"] for r in rows if r["group"] == group})
                for row in rows:
                    parts = row["sections"]
                    self.assertEqual(["项目目标状态", *FRAMEWORK], [p["title"] for p in parts[:4]])
                    self.assertIn("运行时填入已确认的课题状态", parts[0]["text"])
                    self.assertIn("〈科研项目根目录〉", parts[1]["text"])
                    self.assertEqual("## 角色提示词\n\n" + config.read_text(parts[3]["source"]), parts[3]["text"])
                    self.assertTrue(all(p["source"] for p in parts[4:]))
        cfg = _scheme_config("pharos")
        groups = {g: setting for g, setting in cfg.groups.items() if setting["character"] != "verifier"}
        cfg = replace(cfg, raw={**cfg.raw,"deployment":{**cfg.deployment,"instance_groups":groups}})
        [inactive] = [r for r in _previews(cfg) if r["role"] == "verifier"]
        self.assertIsNone(inactive["group"])
        self.assertIn("指令协议", [p["title"] for p in inactive["sections"]])

    async def test_capture_categories_refer_to_the_transmitted_text(self):
        import json
        from cordate.config.prompt_library import FRAMEWORK
        rows = (await self.client.get("/developer/documents?source=wire", auth=self.auth)).json()["items"]
        self.assertTrue({("pharos","worker"), ("pharos","verifier"), ("software_team","developer"),
                         ("aletheia","coordinator")} <= {(row["scheme"],row["role"]) for row in rows})
        for row in rows:
            request = json.loads(row["text"])
            parts = row["sections"]
            self.assertEqual(list(FRAMEWORK), [s["title"] for s in parts[:3]])
            self.assertNotIn("# Required reference:", parts[2]["text"])
            if row["scheme"] == "pharos" and row["role"] == "verifier":
                self.assertIn("assets/adapter/native-state.md", parts[3]["text"])
                self.assertIn("相邻的两个整数", str(row["task_inputs"]))
            elif row["scheme"] == "software_team":
                self.assertIn("先进先出", str(row["task_inputs"]))
            self.assertIn("tools", request)

    async def test_role_wrapper_and_other_instruction_sources_stay_independent(self):
        from cordate.runtime.session_prompt import assemble_instructions, instruction_layout
        from cordate.web.developer import _scheme_config
        cfg = _scheme_config("pharos")
        resolved = cfg.resolve("verification")
        role_path = resolved["prompt_files"]["角色职责"]
        resolved["prompt_files"] = {"角色职责":role_path, "实例组要求":role_path, "步骤要求":role_path}
        with patch("cordate.runtime.session_prompt.overrides", return_value={"角色提示词":"前置\n{{内容}}\n后置"}):
            sections = assemble_instructions(cfg, resolved, "dir", "permissions", replacement="独立角色正文")
        system, spans = instruction_layout(sections)
        self.assertEqual(["材料目录","state 材料权限","角色前置说明","角色提示词","角色后置说明",
                          "实例组要求","步骤要求","指令协议"], [r["title"] for r in sections])
        self.assertEqual("## 角色提示词\n\n独立角色正文",sections[3]["text"])
        self.assertEqual([s["text"] for s in sections], [system[s["start"]:s["end"]] for s in spans])

    async def test_starters_and_version_conflict(self):
        starters = prompt_library.starters()
        self.assertGreaterEqual(len(starters),20)
        self.assertEqual(len(starters),len({r["id"] for r in starters}))
        for r in starters:
            self.assertEqual(list(prompt_library.HEADINGS),[line[3:] for line in r["body"].splitlines() if line.startswith("## ")])
        row = await self.doc("starters","extractor")
        body = row["text"]+"\n保留扫描件页码。"
        results=await asyncio.gather(self.save("starters",row,body), self.save("starters",row,body+"记录表号。"))
        self.assertEqual([200,409],sorted(r.status_code for r in results))
        current=await self.doc("starters","extractor")
        self.assertTrue(current["modified"])
        self.assertEqual(current["text"],next(r["body"] for r in prompt_library.starters() if r["id"]=="extractor"))
        reset=await self.save("starters",current,None)
        self.assertEqual(row["text"],reset.json()["text"])

    async def test_scheme_revision_reaches_preview_and_subsequent_projects(self):
        def project(name):
            return initialize_project(Path(self.tmp.name)/name,template="blank",model="test")
        old=project("first")
        file="prompts/researcher.md"
        original=old.read_text(file)
        row=await self.doc("scheme/blank",file)
        new=original+"\n核对数据的采集日期。"
        self.assertEqual(200,(await self.save("scheme/blank",row,new)).status_code)
        self.assertEqual(new,agent_profiles.source_view("blank")["documents"][file])
        self.assertEqual(new,project("second").read_text(file))
        self.assertEqual(original,load_project(old.root).read_text(file))
        items=(await self.client.get("/developer/documents?source=scheme/blank",auth=self.auth)).json()["items"]
        self.assertTrue(any(x["kind"]=="组装预览" and new in x["text"] for x in items))
        unknown=dict(row,name="../project.yaml")
        self.assertEqual(403,(await self.save("scheme/blank",unknown,"unexpected")).status_code)
        archive=(await self.client.get("/developer/documents?source=scheme/pharos",auth=self.auth)).json()["items"]
        raw=next(x for x in archive if x["kind"]=="归档原文")
        self.assertEqual(403,(await self.save("scheme/pharos",raw,"change")).status_code)

    async def test_framework_wrapper_preserves_runtime_materials(self):
        import test_runtime as runtime
        f=runtime.RuntimeTests()
        await f.asyncSetUp()
        self.addAsyncCleanup(f.asyncTearDown)
        f.role["execution"]={"session":{"action":"resume"}}
        await f.reload()
        await f.finish(await f.begin())
        row=await self.doc("framework","state 材料权限")
        self.assertEqual(400,(await self.save("framework",row,"missing marker")).status_code)
        self.assertEqual(200,(await self.save("framework",row,"本轮授权清单\n{{内容}}")).status_code)
        second=await f.begin()
        self.assertEqual("resume",second["session"]["action"])
        self.assertIn("本轮授权清单",second["system_prompt"])
        self.assertIn("「body」是文本",second["system_prompt"])
        self.assertNotIn("通用字段含义",second["system_prompt"])
        self.assertNotIn("## 角色提示词",second["prompt"])

    async def test_local_project_editor_uses_real_config_version(self):
        root=Path(self.tmp.name)/"project"
        initialize_project(root,template="blank",model="test")
        async with Node(root,auto_drive=False) as node:
            url="http://127.0.0.1:8765"
            c=self.browser(create_app(node,manage_lifecycle=False,local_view=True),url)
            rows=(await c.get("/developer/documents?source=project",auth=self.auth)).json()["items"]
            row=next(r for r in rows if r["name"]=="prompts/researcher.md")
            change={"source":"project","name":row["name"],"text":row["text"]+"\n使用原始数据。","version":row["version"]}
            headers={**self.headers,"origin":url}
            self.assertEqual(200,(await c.post("/developer/documents",json=change,headers=headers,auth=self.auth)).status_code)
            self.assertEqual(change["text"],node.config.read_text(row["name"]))
            from test_runtime import CAPS
            await node.runtime.reconcile()
            instance = await node.runtime.spawn("researcher")
            caps = {**CAPS, "model_admission": {**CAPS["model_admission"], "model": "test"}}
            spec = await node.runtime.prepare_execution(instance["instance_id"], capabilities=caps)
            active = (await c.get("/developer/documents?source=executions", auth=self.auth)).json()["items"]
            message = next(item for item in active if item["name"] == spec["execution_id"])
            self.assertFalse(message["editable"])
            import json
            envelope = json.loads(message["text"])
            self.assertEqual(spec["prompt"], envelope["prompt"])
            self.assertEqual(spec["system_prompt"], envelope["system_prompt"])
            self.assertEqual(spec["tools"], envelope["tools"])
            self.assertEqual(["项目目标状态","材料目录","state 材料权限","角色提示词"], [p["title"] for p in message["sections"]])
            self.assertIn("当前课题状态：进行中", message["sections"][0]["text"])
            self.assertEqual(spec["system_prompt"], "\n\n".join(p["text"] for p in message["sections"]))
            self.assertIn("使用原始数据。", message["text"])
            self.assertNotIn("model_admission", message)
            self.assertEqual(409,(await c.post("/developer/documents",json=change,headers=headers,auth=self.auth)).status_code)
            self.assertEqual(401,(await c.get("/developer/",auth=("developer",node.auth.token_file.read_text().strip()))).status_code)
