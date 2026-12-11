import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from cordate.web.home import create_home_app


class WorkbenchHomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_home_keeps_distinct_copies_and_deduplicates_live_identity_within_its_project(self):
        import json
        import os
        from cordate.config.sources import profile_library
        from cordate.web import projects
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"XDG_DATA_HOME":tmp, "XDG_STATE_HOME":tmp}):
            # Keep the live registration outside the managed folders, as with a separately launched checkout.
            registry = projects.directory()
            registry.mkdir(parents=True)
            live = {"pid":os.getpid(), "url":"http://127.0.0.1:8800", "name":"First", "node_id":"local",
                    "project_id":"same", "uid":"1"*32, "profile":{"display_name":"Field office"}}
            (registry/"node_test.json").write_text(json.dumps(live))
            for n, (project, uid, name) in enumerate((
                ("same", "2"*32, "Lab"), ("same", "3"*32, "Lab"), ("same", "1"*32, "Duplicate live"),
                ("other", "1"*32, "Other project"),
            )):
                folder = profile_library().parent/"projects"/f"project-{n:032x}"
                (folder/".cordate").mkdir(parents=True)
                (folder/"project.yaml").write_text(f"id: {project}\n")
                (folder/"agents.yaml").write_text("deployment: {node_id: local}")
                (folder/".cordate/node-info.json").write_text(json.dumps({"uid":uid, "profile":{"display_name":name}}))
            transport = httpx.ASGITransport(app=create_home_app(8874))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8874") as client:
                response = await client.get("/api/workbench/projects")
                self.assertEqual(200, response.status_code)
                items = response.json()["items"]
            self.assertEqual(["Field office", "Lab（1）", "Lab（2）", "Other project"], [r["node_name"] for r in items])
            self.assertEqual(["local"]*4, [r["node_id"] for r in items])
            self.assertTrue(all("uid" not in row and "profile" not in row for row in items))

    async def test_saved_card_refresh_observes_file_and_workspace_changes(self):
        import json
        import os
        import yaml
        from cordate.config.sources import profile_library
        from cordate.spaces import CATALOG, PROFILES
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"XDG_DATA_HOME":tmp, "XDG_STATE_HOME":tmp}):
            root = profile_library().parent/"projects"/("project-"+"a"*32)
            (root/".cordate").mkdir(parents=True)
            topic = root/"project.yaml"
            topic.write_text("id: topic\nname: First")
            (root/"agents.yaml").write_text("deployment: {node_id: local}")
            transport = httpx.ASGITransport(app=create_home_app(8874))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8874") as client:
                async def listed():
                    return (await client.get("/api/workbench/projects")).json()["items"]
                self.assertEqual("First", (await listed())[0]["name"])
                with patch.object(yaml, "safe_load", wraps=yaml.safe_load) as parse:
                    self.assertEqual("local", (await listed())[0]["node_name"])
                    (root/".cordate/node-info.json").write_text(json.dumps({"uid":"a"*32,"profile":{"display_name":"Desk"}}))
                    self.assertEqual("Desk", (await listed())[0]["node_name"])
                    parse.assert_not_called()
                    (root/"agents.yaml").write_text("deployment: {}")
                    self.assertEqual("Desk", (await listed())[0]["node_name"])
                    (root/".cordate/node-info.json").unlink()
                    self.assertEqual("本地节点", (await listed())[0]["node_name"])
                    old = topic.stat()
                    replacement = root/"renamed"
                    replacement.write_text("id: topic\nname: Other")
                    os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
                    replacement.replace(topic)
                    self.assertEqual("Other", (await listed())[0]["name"])
                for key in ("alpha", "beta"):
                    folder = root/PROFILES/key
                    folder.mkdir(parents=True)
                    (folder/"agents.yaml").write_text(f"deployment: {{node_id: {key}}}")
                for key in ("alpha", "beta"):
                    (root/CATALOG).write_text(json.dumps({"format":1, "primary":key, "profiles":{"alpha":{}, "beta":{}},
                                                         "execution":{"space":key, "mode":"idle"}}))
                    self.assertEqual(key, (await listed())[0]["node_name"])
                agents = root/PROFILES/"beta"/"agents.yaml"
                agents.write_text("[")
                self.assertEqual([], await listed())
                agents.write_text("deployment: {node_id: restored}")
                self.assertEqual("restored", (await listed())[0]["node_name"])
                topic.unlink()
                self.assertEqual([], await listed())

    async def test_project_cards_survive_unreadable_optional_node_info(self):
        import json
        import os
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{"XDG_DATA_HOME":tmp}):
            registry=Path(tmp)/"registry"
            registry.mkdir()
            for i, metadata in enumerate(("{", "[]", '{"uid":"2","profile":{"display_name":"Updated"}}')):
                root=Path(tmp)/str(i)
                (root/".cordate").mkdir(parents=True)
                (root/".cordate/node-info.json").write_text(metadata)
                row=dict(url="http://127.0.0.1:9999", pid=os.getpid(), root=str(root), name="Topic",
                         project_id="topic", node_id=f"node{i}", uid=str(i), profile={"display_name":f"Saved{i}"})
                (registry/f"node_{i}.json").write_text(json.dumps(row))
            transport=httpx.ASGITransport(app=create_home_app(8874))
            with patch("cordate.web.projects.directory",return_value=registry):
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8874") as client:
                    response=await client.get("/api/workbench/projects")
            self.assertEqual([item["node_name"] for item in response.json()["items"]],["Saved0","Saved1","Updated"])

    async def test_empty_directory_without_a_project_and_local_discovery_only(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = Path(temp)/"registry"
            transport = httpx.ASGITransport(app=create_home_app(8874),client=("127.0.0.1",39000))
            with patch("cordate.web.projects.directory",return_value=registry), patch.dict("os.environ", {"XDG_DATA_HOME":temp}):
                async with httpx.AsyncClient(transport=transport,base_url="http://127.0.0.1:8874") as client:
                    landing=await client.get("/")
                    self.assertEqual(200,landing.status_code)
                    self.assertNotIn('src="/static/app.js"',landing.text)
                    self.assertEqual({"items":[]},(await client.get("/api/workbench/projects")).json())
                    self.assertFalse(registry.exists())
                    for headers in ({"Host":"outside.example"},{"Origin":"https://outside.example"},{"Sec-Fetch-Site":"cross-site"}):
                        result=await client.get("/api/workbench/projects",headers=headers)
                        self.assertEqual(403,result.status_code)

    async def test_discovered_profile_is_local_and_adopted_as_an_independent_copy(self):
        import shutil
        from cordate.config import agent_profiles, workbench
        from cordate.config.sources import template_directory
        from cordate.errors import ResearchError
        from cordate.scaffold import initialize_project
        from cordate.config import load_project
        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {"XDG_DATA_HOME":temp}):
            root = Path(temp)
            parent = root/"发现目录"
            source = parent/"无题面配置"
            shutil.copytree(template_directory("blank"),source)
            (source/"project.yaml").unlink()
            data = {"paths":[str(parent),str(source)], "profile":{"display_name":"研究节点"}, "revision":0}
            self.assertEqual(1,workbench.save(data)["revision"])
            with self.assertRaises(ResearchError):
                workbench.save(data)
            discovered = [r for r in agent_profiles.catalog()["templates"] if r.get("path")]
            self.assertEqual([str(source.resolve())], [r["path"] for r in discovered])
            key = discovered[0]["id"]
            self.assertFalse(any(r.get("path") for r in agent_profiles.catalog("remote")["templates"]))
            with self.assertRaises(ResearchError):
                agent_profiles.source_view(key,"remote")
            result = initialize_project(root/"project",template=key,model="test",use_config_defaults=True)
            self.assertEqual("研究节点",result.deployment["node_profile"]["display_name"])
            workbench.save({"paths":[],"revision":1,"profile":{}})
            shutil.rmtree(parent)
            self.assertIn("researcher",load_project(result.root).characters)

    async def test_same_named_discoveries_adopt_separate_contents_and_replay_without_source(self):
        import hashlib
        import shutil
        import unicodedata
        from cordate.config import agent_profiles, workbench, load_project
        from cordate.config.sources import template_directory
        from cordate.errors import ResearchError
        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {"XDG_DATA_HOME":temp}):
            root = Path(temp).resolve()
            first, second = root/"one"/"Café", root/"two"/"Café"
            for folder, text in ((first,"first researcher"),(second,"second researcher")):
                shutil.copytree(template_directory("blank"),folder)
                (folder/"project.yaml").unlink()
                (folder/"prompts/researcher.md").write_text(text)
            alias = first.parent/unicodedata.normalize("NFD","CAFÉ")
            equivalent = alias.exists() and alias.samefile(first)
            if not equivalent:
                shutil.copytree(first,alias)
            paths = [str(alias),str(first.parent),str(second.parent),str(first)]
            settings = workbench.save({"paths":paths,"revision":0,"profile":{}})
            def listed():
                return {r["path"]:r for r in agent_profiles.catalog()["templates"] if r.get("path")}
            catalog = listed()
            self.assertEqual(2 if equivalent else 3,len(catalog))
            workbench.save({**settings,"paths":list(reversed(paths))})
            self.assertEqual(catalog,listed())
            alias_key = "path:"+hashlib.sha256(str(alias).encode()).hexdigest()
            self.assertTrue(template_directory(alias_key).samefile(alias))
            keys = [next(row["id"] for path,row in catalog.items() if Path(path).samefile(folder))
                    for folder in (first,second)]
            self.assertNotEqual(*keys)
            self.assertEqual(len({r["name"] for path,r in catalog.items() if r["id"] in keys}),1)
            requests = [{"problem":"test question","request_id":digit*32} for digit in "12"]
            projects = [agent_profiles.create_task(key,args,workspace=True) for key,args in zip(keys,requests)]
            first.parent.rename(root/"offline")
            second.parent.rename(root/"unmounted")
            for key,args,project,text in zip(keys,requests,projects,("first researcher","second researcher")):
                self.assertEqual(text,load_project(project["directory"]).read_text("prompts/researcher.md"))
                self.assertEqual(project,agent_profiles.create_task(key,args,workspace=True))
                with self.assertRaises(ResearchError) as conflict:
                    agent_profiles.create_task(key,{**args,"problem":"changed"},workspace=True)
                self.assertEqual("version_conflict",conflict.exception.code)
                with self.assertRaises(ResearchError) as remote:
                    agent_profiles.create_task(key,args,scope="elsewhere",workspace=True)
                self.assertEqual("unknown_template",remote.exception.code)
            with self.assertRaises(ResearchError) as missing:
                agent_profiles.create_task(keys[0],{**requests[0],"request_id":"3"*32},workspace=True)
            self.assertEqual("unknown_template",missing.exception.code)

    async def test_large_discovery_refresh_parses_only_changed_manifests(self):
        from cordate.config import agent_profiles, workbench
        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {"XDG_DATA_HOME":temp}):
            root = Path(temp)/"schemes"
            for i in range(300):
                path = root/str(i)
                path.mkdir(parents=True)
                (path/"agents.yaml").write_text("name: Original\ndeployment: {}")
            workbench.save({"revision":0,"paths":[str(root)],"profile":{}})
            def listing():
                return [row for row in agent_profiles.catalog()["templates"] if row.get("path")]
            first = listing()
            self.assertEqual(300,len(first))
            with patch.object(agent_profiles,"_read_yaml",wraps=agent_profiles._read_yaml) as parse:
                self.assertEqual(first,listing())
                parse.assert_not_called()
                (root/"2"/"agents.yaml").write_text("name: Changed\ndeployment: {}")
                (root/"3"/"agents.yaml").unlink()
                entries = listing()
                self.assertEqual(299,len(entries))
                self.assertEqual(1,sum(row["name"]=="Changed" for row in entries))
                self.assertEqual(1,parse.call_count)
                self.assertEqual(entries,listing())
                self.assertEqual(1,parse.call_count)

    async def test_discovery_keeps_direct_children_when_parent_has_its_own_manifest(self):
        from cordate.config import agent_profiles, workbench
        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {"XDG_DATA_HOME":temp}):
            parent = Path(temp).resolve() / "profiles"
            child = parent / "child"
            grandchild = child / "grandchild"
            grandchild.mkdir(parents=True)
            for folder in (child, grandchild):
                (folder / "agents.yaml").write_text("deployment: {}")
            workbench.save({"revision":0, "paths":[str(parent)], "profile":{}})

            def listing():
                return {Path(row["path"]):row["id"] for row in agent_profiles.catalog()["templates"] if row.get("path")}

            original = listing()
            self.assertEqual({child}, set(original))
            (parent / "agents.yaml").write_text("deployment: {}")
            updated = listing()
            self.assertEqual({parent, child}, set(updated))
            self.assertEqual(original[child], updated[child])
            self.assertEqual(child, workbench.discovered_path(original[child]))
            (parent / "agents.yaml").write_text("[")
            self.assertEqual(original, listing())

    async def test_saved_offline_directory_does_not_prevent_updating_other_settings(self):
        from cordate.config import workbench
        from cordate.errors import ResearchError
        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {"XDG_DATA_HOME":temp}):
            drive = Path(temp).resolve() / "drive"
            other = drive.parent / "available"
            drive.mkdir()
            other.mkdir()
            (drive / "agents.yaml").write_text("deployment: {}")
            first = workbench.save({"revision":0, "paths":[str(drive)], "profile":{}})
            disconnected = drive.rename(drive.with_name("disconnected"))
            edited = workbench.save({**first, "paths":[str(drive),str(other)], "profile":{"display_name":"Updated"}})
            self.assertEqual([str(drive), str(other)], edited["paths"])
            self.assertEqual({}, workbench.discovered())
            with self.assertRaises(ResearchError) as stale:
                workbench.save(first)
            self.assertEqual("version_conflict", stale.exception.code)
            with self.assertRaises(ResearchError) as invalid:
                workbench.save({**edited,"paths":[str(other / "unknown")]})
            self.assertEqual("invalid_settings", invalid.exception.code)
            disconnected.rename(drive)
            self.assertEqual([drive], list(workbench.discovered().values()))

    async def test_concurrent_settings_change_is_checked_again_after_directory_validation(self):
        import asyncio
        import threading
        from cordate.config import workbench
        from cordate.errors import ResearchError
        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {"XDG_DATA_HOME":temp}):
            path = Path(temp).resolve() / "new"
            path.mkdir()
            initial = workbench.save({"paths":[],"profile":{},"revision":0})
            entered, release = threading.Event(), threading.Event()
            is_dir = Path.is_dir
            def slow_directory(candidate):
                if candidate == path:
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError("directory validation did not resume")
                return is_dir(candidate)
            with patch.object(Path,"is_dir",slow_directory):
                writer = asyncio.create_task(asyncio.to_thread(workbench.save, {**initial, "paths":[str(path)]}))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                    winner = await asyncio.to_thread(workbench.save, {**initial, "profile":{"display_name":"Winner"}})
                finally:
                    release.set()
                with self.assertRaises(ResearchError) as stale:
                    await writer
            self.assertEqual("version_conflict", stale.exception.code)
            self.assertEqual(winner, workbench.preferences())

    async def test_bad_manifest_and_broken_personal_profile_do_not_hide_healthy_neighbors(self):
        import json
        from cordate.config import agent_profiles, workbench
        from cordate.config.sources import profile_library
        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {"XDG_DATA_HOME":temp}):
            root = Path(temp).resolve() / "profiles"
            for name in ("one", "two", "three"):
                path = root / name
                path.mkdir(parents=True)
                (path / "agents.yaml").write_text("deployment: {}")
            bad, *good = list(root.iterdir())
            workbench.save({"revision":0, "paths":[str(root)], "profile":{}})
            original = Path.stat
            def broken(path, *args, **kwargs):
                if path == bad / "agents.yaml":
                    raise PermissionError("directory temporarily unreadable")
                return original(path, *args, **kwargs)
            with patch.object(Path,"stat",broken):
                self.assertEqual(set(good),set(workbench.discovered().values()))
            invalid = profile_library() / ("a"*32)
            invalid.mkdir(parents=True)
            (invalid/"profile-info.json").write_text("{")
            valid = profile_library() / ("b"*32)
            valid.mkdir()
            (valid/"agents.yaml").write_text("deployment: {}")
            (valid/"profile-info.json").write_text(json.dumps({"owner":"workspace", "profile":{
                "id":"user:"+valid.name, "name":"Saved", "triggers":0}}))
            catalog = agent_profiles.catalog("workspace")
            self.assertEqual(["Saved"], [r["name"] for r in catalog["profiles"]])
            self.assertFalse(any("path" in r for r in catalog["templates"]))
            self.assertEqual([], agent_profiles.catalog("elsewhere")["profiles"])
            (invalid/"profile-info.json").write_text('{"owner":"workspace","profile":{"name":"Broken","triggers":NaN}}')
            self.assertEqual(["Saved"], [r["name"] for r in agent_profiles.catalog("workspace")["profiles"]])

    async def test_catalog_reuses_unchanged_yaml_and_rechecks_equal_length_replacements(self):
        import os
        from cordate.config import agent_profiles
        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {"XDG_DATA_HOME":temp}), patch(
            "cordate.web.home.is_owner_browser", return_value=True
        ):
            parent = Path(temp).resolve() / "library"
            for label in ("Alpha", "Bravo"):
                folder = parent / label
                folder.mkdir(parents=True)
                (folder / "agents.yaml").write_text("name: "+label+"\ndeployment: {}\n")
            transport = httpx.ASGITransport(app=create_home_app(8874), client=("127.0.0.1",39000))
            url = "http://127.0.0.1:8874"
            async with httpx.AsyncClient(transport=transport,base_url=url) as client:
                headers = {"Origin":url,"Sec-Fetch-Site":"same-origin","X-Workbench-Client":"browser"}
                headers["X-Workbench-Session"] = (await client.post("/api/workbench/session",headers=headers)).json()["session"]
                response = await client.post("/api/workbench/settings", headers=headers, json={
                    "revision":0, "paths":[str(parent),str(parent/"Alpha")], "profile":{}
                })
                self.assertEqual(200, response.status_code, response.text)
                async def listing():
                    reply = await client.get("/api/agent-profiles", headers=headers)
                    self.assertEqual(200,reply.status_code)
                    return {row["name"]:row["id"] for row in reply.json()["templates"] if row.get("path")}
                initial = await listing()
                self.assertEqual({"Alpha","Bravo"}, set(initial))
                with patch.object(agent_profiles, "_read_yaml", wraps=agent_profiles._read_yaml) as parsed:
                    self.assertEqual(initial, await listing())
                    parsed.assert_not_called()
                    manifest = parent / "Alpha" / "agents.yaml"
                    old = manifest.stat()
                    new = manifest.with_suffix(".new")
                    new.write_text(manifest.read_text().replace("Alpha","Delta"))
                    os.utime(new, ns=(old.st_atime_ns,old.st_mtime_ns))
                    new.replace(manifest)
                    self.assertEqual({"Delta":initial["Alpha"],"Bravo":initial["Bravo"]}, await listing())
                    self.assertEqual(1, parsed.call_count)
                    manifest.unlink()
                    self.assertEqual({"Bravo":initial["Bravo"]}, await listing())

    async def test_public_library_uses_local_authority_without_selecting_a_project(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {"XDG_DATA_HOME":temp}), patch(
            "cordate.web.home.is_owner_browser", return_value=True
        ):
            transport = httpx.ASGITransport(app=create_home_app(8874),client=("127.0.0.1",39000))
            async with httpx.AsyncClient(transport=transport,base_url="http://127.0.0.1:8874") as client:
                landing = (await client.get("/")).text
                self.assertIn('href="/library/"',landing)
                self.assertIn('href="/prices/"',landing)
                library = (await client.get("/library/")).text
                self.assertIn('id="studio-create">创建配置</button>', library)
                self.assertIn('aria-label="方案配置"', library)
                self.assertNotIn("课题智能体配置",library)
                self.assertEqual(401,(await client.get("/api/agent-profiles")).status_code)
                headers={"Origin":"http://127.0.0.1:8874","Sec-Fetch-Site":"same-origin","X-Workbench-Client":"browser"}
                session=(await client.post("/api/workbench/session",headers=headers)).json()["session"]
                headers["X-Workbench-Session"]=session
                listing=(await client.get("/api/agent-profiles",headers=headers)).json()
                self.assertTrue(listing["templates"])
                self.assertIn("documents",(await client.get("/api/agent-profiles/source?base=blank",headers=headers)).json())
                self.assertIn("models",(await client.get("/api/workbench/prices")).json())
                self.assertEqual(404,(await client.get("/api/workbench/summary")).status_code)


    async def test_create_and_join_retries_preserve_directory_identity_and_grants(self):
        import asyncio
        import importlib.util
        import shutil
        import uuid
        from cordate.app import Node
        from cordate.config.sources import profile_library, template_directory
        from cordate.network import join_token
        from cordate.errors import ResearchError
        from cordate.web.spaces import ProjectSpaces
        from cordate.scaffold import initialize_project
        from cordate.spaces import load_spaces

        if importlib.util.find_spec("iroh") is None:
            self.skipTest("requires iroh network transport")

        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {"XDG_DATA_HOME":temp,"XDG_STATE_HOME":temp}):
            source = Path(temp).resolve()/"external"/"Aletheia"
            shutil.copytree(template_directory("aletheia"),source)
            nodes = {}
            async def start(root, *, joining=False):
                if root not in nodes:
                    nodes[root] = Node(root, auto_drive=False)
                    await nodes[root].start()
                node = nodes[root]
                self.assertTrue(node.state.ready)
                return {"project_id":node.config.project_id, "node_id":node.config.node_id}

            def local_network(*args, **kwargs):
                return initialize_project(*args, **kwargs, lan=True)

            transport = httpx.ASGITransport(app=create_home_app(8874), client=("127.0.0.1",39000))
            try:
                with patch("cordate.web.onboarding.launch", side_effect=start), patch(
                    "cordate.scaffold.initialize_project", side_effect=local_network
                ):
                    async with httpx.AsyncClient(transport=transport,base_url="http://127.0.0.1:8874") as client:
                        request = {"configuration":"aletheia","problem":"Squares\nProve the identity.",
                                   "request_id":uuid.uuid4().hex}
                        self.assertEqual(401,(await client.post("/api/workbench/projects/create",json=request)).status_code)
                        auth = (profile_library().parent / "workbench/operator.token").read_text().strip()
                        client.headers.update({"Authorization":"Bearer "+auth})
                        changed = await client.post("/api/workbench/settings",json={
                            "revision":0,"paths":[str(source.parent),str(source)],"profile":{}})
                        self.assertEqual(200,changed.status_code,changed.text)
                        catalog = (await client.get("/api/agent-profiles")).json()
                        request["configuration"], = [item["id"] for item in catalog["templates"] if item.get("path")]
                        missing=(await client.post("/api/workbench/projects/create",json=request)).json()["error"]
                        self.assertEqual("node_profile_required",missing["code"])
                        self.assertEqual(["display_name","owner_name","contact"],missing["details"]["missing"])
                        self.assertFalse(nodes)
                        request["node_profile"]={"display_name":"验证节点","owner_name":"测试联系人","owner_email":"test@example.org"}
                        project = (await client.post("/api/workbench/projects/create",json=request)).json()
                        source.parent.rename(source.parent.with_name("offline"))
                        self.assertEqual(project,(await client.post("/api/workbench/projects/create",json=request)).json())
                        publisher = next(iter(nodes.values()))
                        self.assertEqual("idle",load_spaces(publisher.root)["execution"]["mode"])
                        with self.assertRaises(ResearchError) as unbound:
                            await ProjectSpaces(publisher).initial_input(publisher, {"activate":True})
                        self.assertEqual("model_required",unbound.exception.code)
                        self.assertEqual(request["problem"],publisher.config.problem)
                        self.assertEqual("Squares", publisher.config.project["name"])
                        role = next(iter(publisher.config.characters))
                        ticket = join_token.issue(publisher.network,1,policy={"roles":[role],"materials":{}})
                        route="/api/workbench/projects/join"
                        invalid = await client.post(route,json={"token":"invalid"})
                        self.assertEqual(400,invalid.status_code)
                        results=await asyncio.gather(*(client.post(route,json={"token":ticket["token"]}) for _ in range(2)))
                        self.assertEqual([200,200],[r.status_code for r in results])
                        self.assertEqual(results[0].json(),results[1].json())
                        peer = next(n for n in nodes.values() if n is not publisher)
                        self.assertEqual(publisher.config.common_version,peer.config.common_version)
                        self.assertEqual(publisher.config.deployment["execution_source"],peer.config.deployment["execution_source"])
                        self.assertEqual(peer.config.node_id,results[0].json()["node_id"])
                        self.assertEqual([role],peer.state.node_policy()["roles"])
                        self.assertEqual(2,len(publisher.network.committer.view()["members"]))
                        self.assertEqual("idle",load_spaces(peer.root)["execution"]["mode"])
                        listed=(await client.get("/api/workbench/projects")).json()["items"]
                        self.assertEqual(2,len(listed))
                        self.assertEqual({project["project_id"]},{item["project_id"] for item in listed})
                        self.assertEqual(project,(await client.post("/api/workbench/projects/"+publisher.root.name+"/open")).json())
            finally:
                for node in reversed(list(nodes.values())):
                    if node.started:
                        await node.close()
