"""Operator sync and actual role/trigger/file handoffs, without provider inference."""

import asyncio
import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import uuid

import httpx
import phase_driver
from cordate.app import Node
from cordate.config.agent_profiles import catalog, save, source_view
from cordate.errors import ResearchError
from cordate.scaffold import initialize_project
from cordate.web.server import create_app
from test_xean_profile_invariants import CAPS


class TeamWorkflows(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.calls = 0

    async def start(self, team, *, idle=False):
        root = self.base / team
        initialize_project(root, template=team, model=CAPS["model"], use_config_defaults=True, idle=idle)
        node = await Node(root, auto_drive=False).start()
        self.addAsyncCleanup(node.close)
        return node

    async def begin(self, n, role, task=None):
        await phase_driver.enter(n, role=role)
        await n.runtime.reconcile()
        candidates = [
            i
            for i in n.runtime.list_instances()
            if i["role_id"] == role
            and i["status"] == "idle"
            and (task is None or i.get("task_ref") == task)
        ]
        self.assertTrue(candidates, candidates)
        instance = candidates[0]
        caps = {**CAPS, "model": n.config.deployment["defaults"]["model"]}
        caps["model_admission"] = {**CAPS["model_admission"], "model": caps["model"]}
        run = await n.runtime.prepare_execution(instance["instance_id"], capabilities=caps)
        eid = run["execution_id"]
        await n.runtime.report_execution(eid, {"kind": "starting", "report_seq": 0})
        await n.runtime.report_execution(
            eid, {"kind": "started", "report_seq": 1, "handle": "fixture:" + eid}
        )
        return eid

    async def delegate(self, n, eid, role, *, goal, inputs=None, topic=None):
        data = {"goal": goal}
        if inputs is not None:
            data["inputs"] = list(inputs)
        if topic is not None:
            data["topic"] = topic
        result = await self.call(
            n,
            eid,
            "task.delegate",
            {"rule": role, "fields": {"input": data}},
        )
        self.assertEqual("committed", result["status"], result)
        return {"material": "tasks", "id": result["result"]["record_ids"][0]}

    async def finish_task(
        self,
        n,
        eid,
        *,
        summary="受控交付摘要",
        refs=None,
        evidence_refs=None,
        result="done",
        reason="受控任务完成",
    ):
        arguments = {
            "result": result,
            "reason": reason,
            "output": {"summary": summary, "refs": list(refs or [])},
        }
        if evidence_refs is not None:
            arguments["evidence_refs"] = list(evidence_refs)
        return await self.call(n, eid, "task.reply", arguments)

    async def call(self, n, eid, tool, args):
        self.calls += 1
        r = await n.invoke_execution_tool(eid, tool, args, "test:" + str(self.calls))
        self.assertEqual("completed", r["status"], r)
        return r["result"]

    async def append(self, n, eid, material, domain, **metadata):
        r = await self.call(
            n, eid, "state.append", {"material": material, "entry": {"domain": domain, **metadata}}
        )
        self.assertEqual("committed", r["status"], r)
        return {"material": material, "id": r["result"]["record_ids"][0]}

    async def test_artifacts_directory_accepts_the_path_shown_in_the_prompt(self):
        n = await self.start("software_team")
        eid = await self.begin(n, "lead")
        prompt = n.runtime.get_execution(eid)["spec"]["system_prompt"]
        directory = prompt.split("## 材料使用权限", 1)[0]
        self.assertIn(str(n.shared_folder.root / "artifacts"), directory)
        self.assertIn("shared.write 新建文件", directory)
        saved = await self.call(n, eid, "shared.write", {"path": "artifacts/report.md", "text": "可复验的结果"})
        self.assertEqual("shared_files", saved["material"])
        read = await self.call(n, eid, "shared.read", {"path": saved["path"]})
        self.assertEqual("可复验的结果", read["text"])

    async def test_local_sync_conflict_rename_deletion_offline_and_recovery(self):
        n = await self.start("software_team", idle=True)
        f = n.shared_folder
        await f.sync()
        mirror = self.base / "working"
        mirror.mkdir()
        (f.root / "src").mkdir()
        (f.root / "src/module.py").write_text("base")
        await f.mirror(str(mirror))
        self.assertEqual("base", (mirror / "src/module.py").read_text())
        (mirror / "src/module.py").write_text("mirror")
        (f.root / "src/module.py").write_text("primary")
        conflict = (await f.sync())["conflicts"][0]
        self.assertEqual("mirror", Path(conflict["local"]).read_text())
        self.assertEqual("primary", (mirror / "src/module.py").read_text())
        await f.resolve(conflict["id"], "local")
        self.assertEqual("mirror", (f.root / "src/module.py").read_text())
        (mirror / "src/module.py").rename(mirror / "src/sub.py")
        await f.sync()
        self.assertFalse((f.root / "src/module.py").exists())
        self.assertEqual("mirror", (f.root / "src/sub.py").read_text())
        mirror.rename(self.base / "offline")
        with self.assertRaises(ResearchError):
            await f.sync()
        self.assertTrue((f.root / "src/sub.py").is_file())
        (self.base / "offline").rename(mirror)
        (mirror / "src/sub.py").unlink()
        await f.sync()
        self.assertFalse((f.root / "src/sub.py").exists())
        self.assertTrue((f.root / "src").is_dir())

    async def test_activate_syncs_before_dispatch_then_tracks_runtime_edits(self):
        from cordate.web.spaces import ProjectSpaces

        n = await self.start("software_team", idle=True)
        f = n.shared_folder
        await f.sync()
        source = f.root / "requirements.txt"
        source.write_text("initial")
        self.assertFalse(n.dispatch_scope()[0])
        await ProjectSpaces(n).initial_input(n, {"activate": True})
        lead = await self.begin(n, "lead")
        self.assertEqual(
            "initial", (await self.call(n, lead, "shared.read", {"path": source.name}))["text"]
        )
        source.write_text("while running")
        async with asyncio.timeout(15):
            while (await self.call(n, lead, "shared.read", {"path": source.name}))[
                "text"
            ] != "while running":
                await asyncio.sleep(0.25)

    async def test_enable_in_existing_project_and_reject_unsafe_path(self):
        root = self.base / "existing"
        initialize_project(root, template="blank", model=CAPS["model"], idle=True)
        n = await Node(root, auto_drive=False).start()
        self.addAsyncCleanup(n.close)
        self.assertFalse(n.shared_folder.enabled)
        await n.shared_folder.enable()
        self.assertTrue(n.shared_folder.enabled)
        target = self.base / "private.txt"
        target.write_text("private data")
        (n.shared_folder.root / "link").symlink_to(target)
        with self.assertRaises(ResearchError):
            await n.shared_folder.sync()
        self.assertEqual({}, await n.shared_folder.records())
        for path in ("../outside", "/absolute", ".Git/config", "nul"):
            receipt = await n.state.call(
                "state.append",
                {"material": "shared_files", "entry": {"record_type": "item", "domain": {"path": path}}},
                n.operator(),
            )
            self.assertEqual("rejected", receipt["status"], path)

    async def test_other_files_use_selected_folders_and_local_access(self):
        docs = {
            "states/local_folder.yaml":{"kind":"folder", "scope":"node_private", "domain_fields":{}},
            "states/team_folder.yaml":{"kind":"folder", "domain_fields":{}},
            "states/raw.yaml":{"kind":"other", "scope":"node_private", "folder":"local_folder",
                               "directory":"原始文件", "domain_fields":{}},
            "states/results.yaml":{"kind":"other", "folder":"team_folder",
                                   "directory":"成果文件", "domain_fields":{}},
        }
        root = self.base / "file-materials"
        with patch.dict(os.environ, {"XDG_DATA_HOME":str(self.base / "data")}):
            base = source_view("blank")
            profile = save({"base":"blank", "base_version":base["version"],"name":"文件材料",
                            "request_id":uuid.uuid4().hex,"documents":docs})
            self.assertEqual({}, source_view(profile["id"])["documents"]["states/raw.yaml"]["domain_fields"])
            initialize_project(root, template=profile["id"], model=CAPS["model"], idle=True)
        n = await Node(root, auto_drive=False).start()
        self.addAsyncCleanup(n.close)
        headers = {"Authorization":"Bearer " + n.auth.token_file.read_text().strip()}
        endpoint = "http://127.0.0.1:8765"
        local = create_app(n, manage_lifecycle=False, local_view=True)
        remote = create_app(n, manage_lifecycle=False)
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=local), base_url=endpoint, headers=headers) as browser,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=remote), base_url=endpoint, headers=headers) as peer,
        ):
            summary = (await browser.get("/api/workbench/summary")).json()["file_materials"]
            self.assertEqual({"local_folder","team_folder","raw","results"}, {item["material"] for item in summary})
            response = await browser.post("/api/file-materials/raw/mkdir", json={"path":"子目录"})
            self.assertEqual({"saved":True}, response.json())
            data = b"\x00\xff" * (5 * 1024 * 1024 // 2)
            name = "子目录/示例.custom"
            response = await browser.post("/api/file-materials/raw/upload", params={"path":name}, content=data)
            self.assertEqual(200, response.status_code, response.text)
            self.assertEqual({"saved":True}, response.json())
            folder = n.file_folder("raw")
            self.assertEqual(data, (folder.root / name).read_bytes())
            self.assertIn(n.file_folder("local_folder").root.parent, folder.root.parents)
            self.assertEqual({}, await n.file_folder("local_folder").records())
            entries = (await browser.get("/api/file-materials/raw")).json()["items"]
            record = next(item for item in entries if item["record_type"] == "file")
            response = await browser.get("/api/file-materials/raw/download/" + record["id"])
            self.assertEqual(data, response.content)
            duplicate = await browser.post("/api/file-materials/raw/upload", params={"path":name}, content=b"other")
            self.assertEqual(409, duplicate.status_code)
            self.assertFalse((await peer.get("/api/file-materials/raw")).is_success)
            self.assertFalse((await browser.post("/api/state/query", json={"material":"raw"})).is_success)
            shared = await peer.post("/api/file-materials/results/upload", params={"path":"report.zip"}, content=b"report")
            self.assertEqual({"saved":True}, shared.json())
            self.assertEqual(b"report", (n.file_folder("results").root / "report.zip").read_bytes())
            self.assertIn(n.file_folder("team_folder").root.parent, n.file_folder("results").root.parents)

    async def test_template_registration_provenance_handoffs_and_review(self):
        choices = {row["id"] for row in catalog()["templates"]}
        for team, stage, material in [
            ("software_team", "architect", "deliverables"),
            ("film_crew", "writer", "assets_log"),
            ("public_opinion", "news", "sources"),
        ]:
            with self.subTest(team=team):
                self.assertIn(team, choices)
                n = await self.start(team)
                package = Path(__file__).resolve().parents[1] / "examples" / team
                archive = json.loads((package / "assets/upstream/manifest.json").read_text())
                for item in archive["files"]:
                    self.assertEqual(
                        item["sha256"],
                        hashlib.sha256((package / item["saved_as"]).read_bytes()).hexdigest(),
                    )
                lead = await self.begin(n, "lead")
                topic = await self.append(
                    n, lead, "discussion", {"body": "交接标准"}, topic_title="第一阶段"
                )
                task = await self.delegate(
                    n, lead, stage, goal="交付首阶段", topic=topic, inputs=[topic]
                )
                stored_task = (await self.call(n, lead, "state.get", task))["record"]
                self.assertEqual(stage, stored_task["domain"]["kind"])
                self.assertEqual("交付首阶段", stored_task["domain"]["input"]["goal"])
                self.assertEqual(topic, stored_task["domain"]["input"]["topic"])
                self.assertEqual([topic], stored_task["domain"]["input"]["inputs"])
                worker = await self.begin(n, stage, task)
                file = await self.call(
                    n, worker, "shared.write", {"path": "sources/input.txt", "text": "输出版本"}
                )
                ref = {"material": "shared_files", "id": file["id"]}
                self.assertEqual(
                    "输出版本", (await self.call(n, lead, "shared.read", {"path": file["path"]}))["text"]
                )
                if team == "public_opinion":
                    data = {
                        "summary": "已核对的来源",
                        "locator": "sources/input.txt, line 1",
                        "window": "本次采集",
                        "limits": "仅一项样本",
                    }
                else:
                    data = {"summary": "初稿", "files": [ref]}
                result = await self.append(n, worker, material, data)
                await self.append(
                    n,
                    worker,
                    "discussion",
                    {"body": "交付", "refs": [result]},
                    thread_ref=topic,
                    reply_to=topic,
                )
                bad = await self.call(
                    n,
                    worker,
                    "task.reply",
                    {
                        "result": "done",
                        "reason": "受控交付",
                        "output": {"summary": "初稿", "refs": [result]},
                    },
                )
                self.assertEqual("rejected", bad["status"])
                self.assertEqual("invalid_arguments", bad["error"]["code"])
                no_reason = await self.call(
                    n,
                    worker,
                    "task.reply",
                    {"result": "blocked", "output": {"summary": "缺少条件"}},
                )
                self.assertEqual("rejected", no_reason["status"])
                self.assertEqual("invalid_arguments", no_reason["error"]["code"])
                done = await self.finish_task(
                    n,
                    worker,
                    summary="初稿",
                    refs=[result],
                    evidence_refs=[result],
                )
                self.assertEqual("committed", done["status"], done)
                await n.shared_folder.sync()
                self.assertEqual("输出版本", (n.shared_folder.root / file["path"]).read_text())
                self.assertFalse(n.state.project_complete())

    async def test_parallel_git_branches_merge_and_conflict(self):
        n = await self.start("software_team")
        lead = await self.begin(n, "lead")
        architect_task = await self.delegate(n, lead, "architect", goal="架构")
        architect = await self.begin(n, "architect", architect_task)
        await self.call(n, architect, "shared.write", {"path": "spec.txt", "text": "v1"})
        base = await self.call(
            n,
            architect,
            "git_version",
            {
                "message": "baseline",
                "output": "git/base.bundle",
                "files": [{"path": "spec.txt", "source": "spec.txt"}],
            },
        )
        developer_task = await self.delegate(n, lead, "developer", goal="模块")
        developer = await self.begin(n, "developer", developer_task)
        for name in ("a", "b", "conflict"):
            path = name + ".py"
            await self.call(n, developer, "shared.write", {"path": path, "text": name})
            args = {
                "base": base["file"]["path"],
                "message": name,
                "output": "git/" + name + ".bundle",
                "files": [{"source": path, "path": "a.py" if name == "conflict" else path}],
            }
            self.assertEqual("committed", (await self.call(n, developer, "git_version", args))["status"])
        integrator_task = await self.delegate(n, lead, "integrator", goal="集成")
        integrator = await self.begin(n, "integrator", integrator_task)
        merge = {
            "base": "git/a.bundle",
            "merge": ["git/b.bundle"],
            "message": "integrate",
            "output": "git/merged.bundle",
        }
        out = await self.call(n, integrator, "git_version", merge)
        self.assertEqual("committed", out["status"])
        conflict = await self.call(
            n, integrator, "git_version", {**merge, "merge": ["git/conflict.bundle"]}
        )
        self.assertEqual(["a.py"], conflict["paths"])
        await n.shared_folder.sync()
        import subprocess

        checkout = self.base / "clone"
        subprocess.run(
            ["git", "clone", "-q", str(n.shared_folder.root / "git/merged.bundle"), str(checkout)],
            check=True,
        )
        self.assertEqual("a", (checkout / "a.py").read_text())
        self.assertEqual("b", (checkout / "b.py").read_text())

    async def test_public_opinion_threads_carry_evidence_into_the_report(self):
        n = await self.start("public_opinion")
        lead = await self.begin(n, "lead")
        topic = await self.append(
            n, lead, "discussion", {"body": "对照三类材料"}, topic_title="样本时间窗"
        )
        sources = []
        for stage in ("news", "media", "insight"):
            task = await self.delegate(
                n,
                lead,
                stage,
                goal="核对该渠道样本",
                topic=topic,
                inputs=[topic],
            )
            actor = await self.begin(n, stage, task)
            evidence = await self.append(
                n,
                actor,
                "sources",
                {
                    "summary": "受控交接样本 " + stage,
                    "locator": "fixture/" + stage,
                    "window": "同一时间窗口",
                    "limits": "模拟资料",
                },
            )
            sources.append(evidence)
            await self.append(
                n, actor, "discussion", {"body": "来源与局限已登记", "refs": [evidence]}, thread_ref=topic
            )
            done = await self.finish_task(
                n,
                actor,
                summary="渠道核对完成",
                refs=[evidence],
                evidence_refs=[evidence],
            )
            self.assertEqual("committed", done["status"], done)
        reporter_task = await self.delegate(
            n, lead, "reporter", goal="汇总来源和分歧", inputs=[topic, *sources]
        )
        reporter = await self.begin(n, "reporter", reporter_task)
        posts = await self.call(
            n, reporter, "state.query", {"material": "discussion", "thread_ref": topic}
        )
        self.assertEqual(3, len(posts["items"]))
        f = await self.call(
            n, reporter, "shared.write", {"path": "report.md", "text": "三组模拟样本对照"}
        )
        review = await self.append(
            n,
            reporter,
            "reports",
            {
                "summary": "来源比较",
                "sources": sources,
                "limits": "仅用于验证工作交接",
                "files": [{"material": "shared_files", "id": f["id"]}],
            },
        )
        delivery = await self.append(n, lead, "delivery", {"summary": "三路材料齐全", "review": review})
        await self.call(
            n, lead, "state.set_status", {**delivery, "status": "accepted", "evidence_refs": [review]}
        )
        self.assertTrue(n.state.project_complete())
        self.assertNotIn("goal", n.config.states)
        self.assertEqual({}, n.config.triggers)

    async def test_external_shot_uses_existing_job_when_polled(self):
        import httpx
        from unittest.mock import patch

        n = await self.start("film_crew")
        lead = await self.begin(n, "lead")
        artist_task = await self.delegate(n, lead, "artist", goal="制作动态镜头")
        artist = await self.begin(n, "artist", artist_task)
        calls = []

        def provider(request):
            calls.append((request.method, request.url.path))
            if request.method == "POST":
                self.assertEqual("供应商测试镜头", json.loads(request.content)["prompt"])
                return httpx.Response(200, json={"id": "fixture-job"})
            if request.url.path.endswith("/content"):
                return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42" + b"fixture")
            return httpx.Response(200, json={"status": "queued" if len(calls) == 2 else "completed"})

        client = httpx.AsyncClient

        def with_transport(**options):
            return client(transport=httpx.MockTransport(provider), **options)

        with (
            patch.dict(
                "os.environ", {"CORDATE_VIDEO_API_KEY": "fixture", "CORDATE_VIDEO_MODEL": "test-model"}
            ),
            patch.object(httpx, "AsyncClient", with_transport),
        ):
            job = await self.call(n, artist, "request_shot", {"prompt": "供应商测试镜头", "seconds": 4})
            args = {"job": job["job"], "ticket": job["ticket"], "output": "shots/motion.mp4"}
            self.assertEqual("pending", (await self.call(n, artist, "collect_shot", args))["status"])
            self.assertEqual("completed", (await self.call(n, artist, "collect_shot", args))["status"])
        self.assertEqual(["POST", "GET", "GET", "GET"], [method for method, path in calls])

    @unittest.skipUnless(
        importlib.util.find_spec("PIL") and importlib.util.find_spec("imageio_ffmpeg"),
        "optional film renderer",
    )
    async def test_two_rendered_shots_produce_movie_and_completion(self):
        n = await self.start("film_crew")
        lead = await self.begin(n, "lead")
        artist_task = await self.delegate(n, lead, "artist", goal="绘制镜头")
        artist = await self.begin(n, "artist", artist_task)
        shots = []
        for i, color in enumerate(["red", "blue"]):
            path = f"shots/{i}.png"
            await self.call(n, artist, "draw_frame", {"output": path, "background": color, "layers": []})
            shots.append({"path": path, "seconds": 0.5})
        editor_task = await self.delegate(n, lead, "editor", goal="合成成片")
        editor = await self.begin(n, "editor", editor_task)
        r = await self.call(n, editor, "render_movie", {"output": "exports/test.mp4", "shots": shots})
        review = await self.append(
            n,
            editor,
            "cuts",
            {
                "summary": "两镜头",
                "seconds": r["seconds"],
                "inputs": r["inputs"],
                "movie": {"material": "shared_files", "id": r["file"]["id"]},
            },
        )
        finish = await self.append(n, lead, "delivery", {"summary": "成片与输入复核", "review": review})
        self.assertEqual(
            "committed",
            (
                await self.call(
                    n,
                    lead,
                    "state.set_status",
                    {**finish, "status": "accepted", "evidence_refs": [review]},
                )
            )["status"],
        )
        await n.shared_folder.sync()
        self.assertIn(b"ftyp", (n.shared_folder.root / "exports/test.mp4").read_bytes()[:64])
        self.assertTrue(n.state.project_complete())
        self.assertNotIn("goal", n.config.states)
