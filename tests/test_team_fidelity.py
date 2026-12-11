"""Exercise the adapted role prompts, threaded evidence, delivery alternatives and media I/O."""

import asyncio
import base64
import json
import os
import subprocess
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
import test_team_folders as fixture
import yaml

from cordate.config.loader import _validate_reference_where
from cordate.errors import ResearchError
from cordate.models import Principal


class TeamFidelity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = fixture.TeamWorkflows()
        await self.f.asyncSetUp()
        self.addCleanup(self.f.tmp.cleanup)

    async def start(self, team):
        self.node = await self.f.start(team)
        self.addAsyncCleanup(self.node.close)
        self.lead = await self.f.begin(self.node, "lead")

    async def worker(self, role, topic=None):
        await self.append(
            self.lead,
            "tasks",
            {
                "stage": role,
                "goal": "核实受控样本",
                **({"topic": topic} if topic else {}),
            },
        )
        return await self.f.begin(self.node, role)

    async def call(self, actor, tool, args):
        return await self.f.call(self.node, actor, tool, args)

    async def append(self, actor, material, domain, **metadata):
        return await self.f.append(self.node, actor, material, domain, **metadata)

    async def file(self, actor, path, text):
        f = await self.call(actor, "shared.write", {"path": path, "text": text})
        return {"material": "shared_files", "id": f["id"]}

    async def test_active_role_contexts_have_pinned_stage_methods_and_scoped_originals(
        self,
    ):
        for team in ("software_team", "film_crew", "public_opinion"):
            root = Path(__file__).resolve().parents[1] / "examples" / team
            await self.start(team)
            for p in sorted((root / "characters").glob("*.yaml")):
                role = p.stem
                with self.subTest(team=team, role=role):
                    actor = self.lead if role == "lead" else await self.worker(role)
                    prompt = self.node.runtime.get_execution(actor)["spec"]["system_prompt"]
                    config = yaml.safe_load(p.read_text())
                    self.assertIn(
                        (root / f"assets/methods/{role}.md").read_text().strip(), prompt
                    )
                    self.assertIn(self.node.config.problem, prompt)
                    path = config["reference_assets"][0]
                    actual = await self.call(
                        actor,
                        "custom.read_asset",
                        {"path": path, "limit": 97, "offset": 1},
                    )
                    self.assertEqual((root / path).read_text()[1:98], actual["text"])
                    forbidden = await self.node.invoke_execution_tool(
                        actor,
                        "custom.read_asset",
                        {"path": "assets/upstream/manifest.json"},
                        "forbidden:" + role,
                    )
                    self.assertNotEqual("completed", forbidden["status"], forbidden)

    def test_native_coordinator_receives_the_project_question_in_ordinary_rounds(self):
        from cordate.scaffold import initialize_project

        root = self.f.base / "native"
        question = "比较两种图书馆排班方案的覆盖时间。"
        initialize_project(
            root, template="research", problem=question, use_config_defaults=True
        )
        # The optional coordinator is deployed by adding a group in the project settings.
        from cordate.config import load_project

        agents = next(root.rglob("agents.yaml"))
        spec = yaml.safe_load(agents.read_text())
        spec["deployment"]["instance_groups"]["coordinator"] = {
            "character": "coordinator",
            "count": 1,
        }
        agents.write_text(yaml.safe_dump(spec, allow_unicode=True, sort_keys=False))
        self.assertIn(question, load_project(root).resolve("coordinator")["prompt"])

    async def test_five_distinct_channel_posts_go_to_host_and_report(self):
        await self.start("public_opinion")
        root = await self.append(
            self.lead, "discussion", {"body": "核对开放时段"}, topic_title="时间范围"
        )
        other = await self.append(
            self.lead, "discussion", {"body": "其他地区"}, topic_title="另一个窗口"
        )
        analyst = await self.worker("news", root)
        outside = await self.call(
            analyst,
            "state.append",
            {
                "material": "discussion",
                "entry": {"thread_ref": other, "domain": {"body": "跨主题"}},
            },
        )
        self.assertEqual("permission_denied", outside["error"]["code"])
        posts = []
        for name in ["news", "media", "insight"]:
            actor = analyst if name == "news" else await self.worker(name, root)
            note = await self.append(
                actor,
                "discussion",
                {"body": name + "第一轮", "stage": "段落初稿", "paragraph": "时段"},
                thread_ref=root,
            )
            posts.append(note)
            if name != "insight":
                posts.append(
                    await self.append(
                        actor,
                        "discussion",
                        {
                            "body": name + "核对时间",
                            "stage": "补证修订",
                            "paragraph": "时段",
                        },
                        reply_to=note,
                    )
                )

        async def host(actor, refs):
            return await self.call(
                actor,
                "state.append",
                {
                    "material": "discussion",
                    "entry": {
                        "thread_ref": root,
                        "domain": {
                            "body": "范围与分歧",
                            "stage": "主持归纳",
                            "research_posts": refs,
                        },
                    },
                },
            )

        for invalid in (posts[:4], [posts[0]] * 5, [*posts[:4], root]):
            self.assertEqual("rejected", (await host(self.lead, invalid))["status"])
        self.assertEqual(
            "permission_denied", (await host(analyst, posts))["error"]["code"]
        )
        wrong_author = await self.append(
            self.lead,
            "discussion",
            {"body": "主持人补充", "stage": "段落初稿"},
            thread_ref=root,
        )
        self.assertEqual(
            "rejected", (await host(self.lead, [*posts[:4], wrong_author]))["status"]
        )
        cross = await self.call(
            self.lead,
            "state.append",
            {
                "material": "discussion",
                "entry": {
                    "thread_ref": other,
                    "domain": {"body": "误用另一窗口资料", "research_posts": posts},
                },
            },
        )
        self.assertEqual("invalid_reference", cross["error"]["code"])
        r = await host(self.lead, posts)
        self.assertEqual("committed", r["status"])
        summary = {"material": "discussion", "id": r["result"]["record_ids"][0]}
        source = await self.append(
            analyst,
            "sources",
            {
                "summary": "一手公告",
                "locator": "公告第1页",
                "window": "验收期",
                "limits": "模拟资料",
            },
        )
        reporter = await self.worker("reporter")
        got = (await self.call(reporter, "state.get", summary))["record"]
        self.assertEqual(posts, got["domain"]["research_posts"])
        self.assertEqual("lead", got["author"]["role_id"])
        file = await self.file(reporter, "report.md", "公告与旧照片日期不同")
        report = await self.append(
            reporter,
            "reports",
            {
                "files": [file],
                "sources": [source],
                "limits": "受控",
                "summary": "已核对",
                "forum_posts": [summary, posts[1]],
            },
        )
        self.assertEqual(
            summary,
            (await self.call(self.lead, "state.get", report))["record"]["domain"][
                "forum_posts"
            ][0],
        )

    async def test_software_review_requires_passing_check_or_a_scoped_document(self):
        await self.start("software_team")
        product = await self.worker("product")
        file = await self.file(product, "docs/prd.md", "限定范围的需求")
        prd = await self.append(
            product,
            "deliverables",
            {"files": [file], "kind": "prd", "summary": "限定需求"},
        )
        legacy = await self.append(
            product, "deliverables", {"files": [file], "summary": "未标注的旧文件"}
        )

        qa = await self.worker("integrator")

        async def check(code):
            return await self.append(
                qa,
                "checks",
                {
                    "summary": "实际日志",
                    "command": "test",
                    "exit_code": code,
                    "tested": [file],
                },
            )

        passed, failed = await check(0), await check(1)
        for ref, ok in [(passed, True), (failed, False), (legacy, False), (prd, True)]:
            r = await self.call(
                self.lead,
                "state.append",
                {
                    "material": "delivery",
                    "entry": {"domain": {"summary": "交付", "review": ref}},
                },
            )
            self.assertEqual("committed" if ok else "rejected", r["status"])
        answer = await self.append(
            self.lead, "answers", {"answer": "接口文档位于 docs/prd.md", "refs": [prd]}
        )
        await self.append(
            self.lead, "delivery", {"summary": "用户只要求问答", "review": answer}
        )
        restricted = Principal(
            self.node.config.project_id,
            self.node.config.node_id,
            "",
            kind="user",
            subject_id="editor",
            permission_layers=(
                {
                    "read": {"checks": {"fields": ["id", "record_state"]}},
                    "write": {"delivery": {"actions": ["append"]}},
                },
            ),
        )
        r = await self.node.state.call(
            "append",
            {
                "material": "delivery",
                "entry": {"domain": {"summary": "缺少检查读权", "review": passed}},
            },
            restricted,
        )
        self.assertEqual("invalid_reference", r["error"]["code"])
        for rule in [
            {"any_of": []},
            {"any_of": [{}]},
            {"material": "checks", "domain.exit_code": False},
            {"domain.exit_code": 0},
        ]:
            with self.assertRaises(ResearchError):
                _validate_reference_where(rule, self.node.config.states, "test")

    async def test_text_only_film_can_finish_at_the_requested_scope(self):
        await self.start("film_crew")
        writer = await self.worker("writer")
        file = await self.file(writer, "plans/scenes.md", "保留输入剧本及角色出场次序")
        plan = await self.append(
            writer,
            "plans",
            {"summary": "剧本分场", "workflow": "script2video", "files": [file]},
        )
        await fixture.phase_driver.final_review(self.node)
        delivery = await self.append(
            self.lead, "delivery", {"summary": "已交付文字规划", "review": plan}
        )
        result = await self.call(
            self.lead,
            "state.set_status",
            {**delivery, "status": "accepted", "evidence_refs": [plan]},
        )
        self.assertEqual("committed", result["status"])
        self.assertTrue(self.node.state.project_complete())
        fixture.phase_driver.verify_archived_goal(self.node)

    async def test_real_corpus_selection_and_provider_shapes(self):
        await self.start("public_opinion")
        insight = await self.worker("insight")
        news = await self.worker("news")
        media = await self.worker("media")
        with patch.dict(os.environ, {"CORDATE_SENTIMENT_MODEL": ""}):
            no_model = await self.node.invoke_execution_tool(
                insight, "classify_sentiment", {"texts": ["馆内开放"]}, "no-checkpoint"
            )
            self.assertEqual("sentiment_unconfigured", no_model["error"]["code"])
        rows = [
            {
                "platform": platform,
                "content_type": "comment",
                "title_or_content": "图书馆开放",
                "engagement": {"likes": likes},
                "publish_time": "2026-11-01",
            }
            for platform, likes in [("a", 2), ("a", 4), ("b", 8)]
        ]
        file = await self.file(
            insight, "data/posts.jsonl", "\n".join(map(json.dumps, rows))
        )
        args = {
            "path": "data/posts.jsonl",
            "keywords": ["图书馆"],
            "start_date": "2026-11-01",
            "end_date": "2026-11-01",
            "platform": "a",
            "order": "hot",
            "comments_only": True,
            "limit": 1,
        }
        result = await self.call(insight, "search_corpus", args)
        self.assertEqual(
            (file, 3, 2, 2),
            (
                result["source"],
                result["scanned"],
                result["matched"],
                result["records"][0]["line"],
            ),
        )
        self.assertEqual(
            "empty",
            (
                await self.call(
                    insight, "search_corpus", {**args, "keywords": ["不存在"]}
                )
            )["outcome"],
        )

        def provider(request):
            q = json.loads(request.content)
            if request.url.host == "api.tavily.com":
                self.assertEqual("2026-11-01", q["start_date"])
                return httpx.Response(200, json={"results": []})
            self.assertEqual("api.bocha.cn", request.url.host)
            self.assertEqual("oneWeek", q["freshness"])
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "messages": [
                        {
                            "role": "assistant",
                            "type": "source",
                            "content_type": "image",
                            "content": json.dumps(
                                {"hostPageUrl": "https://example.org/gallery"}
                            ),
                        }
                    ],
                },
            )

        client = httpx.AsyncClient
        with (
            patch.dict(
                os.environ, {"TAVILY_API_KEY": "fixture", "BOCHA_API_KEY": "fixture"}
            ),
            patch.object(
                httpx,
                "AsyncClient",
                lambda **kw: client(transport=httpx.MockTransport(provider), **kw),
            ),
        ):
            result = await self.call(
                news,
                "news_search",
                {
                    "query": "开放时间",
                    "mode": "dates",
                    "start_date": "2026-11-01",
                    "end_date": "2026-11-08",
                },
            )
            self.assertEqual("empty", result["outcome"])
            result = await self.call(
                media, "media_search", {"query": "标牌", "mode": "week"}
            )
            self.assertEqual("image", result["sources"][0]["kind"])

    @unittest.skipUnless(
        fixture.importlib.util.find_spec("PIL")
        and fixture.importlib.util.find_spec("imageio_ffmpeg"),
        "requires film extra",
    )
    async def test_image_candidates_frame_handoff_and_original_audio(self):
        import array
        import math

        from imageio_ffmpeg import get_ffmpeg_exe
        from PIL import Image

        await self.start("film_crew")
        artist = await self.worker("artist")
        await self.call(
            artist,
            "draw_frame",
            {"output": "shots/one.png", "background": "red", "layers": []},
        )
        sample = BytesIO()
        Image.new("RGB", (72, 128), "blue").save(sample, format="PNG")

        def provider(req):
            body = json.loads(req.content)
            if req.url.path.endswith("/images"):
                self.assertEqual("9:16", body["aspect_ratio"])
                self.assertTrue(
                    body["input_references"][0]["image_url"]["url"].startswith(
                        "data:image/png;base64,"
                    )
                )
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"b64_json": base64.b64encode(sample.getvalue()).decode()}
                        ]
                    },
                )
            if req.url.path.endswith("/videos"):
                frames = body["frame_images"]
                self.assertEqual(
                    ["first_frame", "last_frame"], [f["frame_type"] for f in frames]
                )
                self.assertNotEqual(
                    frames[0]["image_url"]["url"], frames[1]["image_url"]["url"]
                )
                return httpx.Response(200, json={"id": "test-frames"})
            images = [
                c for c in body["messages"][-1]["content"] if c["type"] == "image_url"
            ]
            self.assertEqual(3, len(images))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"index": 1, "reason": "蓝色候选匹配"}
                                )
                            }
                        }
                    ]
                },
            )

        client = httpx.AsyncClient
        with (
            patch.dict(
                os.environ,
                {
                    "CORDATE_IMAGE_API_KEY": "test",
                    "CORDATE_IMAGE_MODEL": "test-image",
                    "CORDATE_VISION_MODEL": "test-vlm",
                    "CORDATE_VIDEO_API_KEY": "test",
                    "CORDATE_VIDEO_MODEL": "test-video",
                },
            ),
            patch.object(
                httpx,
                "AsyncClient",
                lambda **kw: client(transport=httpx.MockTransport(provider), **kw),
            ),
        ):
            generated = await self.call(
                artist,
                "generate_frame",
                {
                    "output": "shots/two.png",
                    "prompt": "蓝色画面",
                    "aspect_ratio": "9:16",
                    "references": ["shots/one.png"],
                },
            )
            self.assertEqual([72, 128], generated["size"])
            selected = await self.call(
                artist,
                "select_frame",
                {
                    "references": ["shots/one.png"],
                    "description": "蓝色",
                    "candidates": ["shots/one.png", "shots/two.png"],
                },
            )
            self.assertEqual(generated["file"]["id"], selected["selected"]["id"])
            job = await self.call(
                artist,
                "request_shot",
                {
                    "prompt": "镜头",
                    "seconds": 4,
                    "first_frame": "shots/one.png",
                    "last_frame": "shots/two.png",
                    "generate_audio": True,
                },
            )
            self.assertEqual("test-frames", job["job"])
        ff = get_ffmpeg_exe()
        clip = self.f.base / "tone.mp4"
        await asyncio.to_thread(
            subprocess.run,
            [
                ff,
                "-nostdin",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=black:size=160x90:rate=24",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000",
                "-t",
                "1",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                str(clip),
            ],
            check=True,
        )
        await self.call(
            artist,
            "shared.write",
            {
                "path": "shots/tone.mp4",
                "text": base64.b64encode(clip.read_bytes()).decode(),
                "encoding": "base64",
            },
        )
        shots = [
            {"path": "shots/tone.mp4", "seconds": 0.65},
            {"path": "shots/two.png", "seconds": 0.65},
        ]
        editor = await self.worker("editor")
        await self.call(
            editor,
            "render_movie",
            {"shots": shots, "aspect_ratio": "9:16", "output": "out.mp4"},
        )
        await self.node.shared_folder.sync()
        file = self.node.shared_folder.root / "out.mp4"

        def rms(start, movie):
            raw = subprocess.check_output(
                [
                    ff,
                    "-v",
                    "error",
                    "-ss",
                    start,
                    "-i",
                    str(movie),
                    "-t",
                    "0.2",
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "8000",
                    "-f",
                    "s16le",
                    "-",
                ]
            )
            data = array.array("h", raw)
            return math.sqrt(sum(v * v for v in data) / len(data))

        self.assertGreater(await asyncio.to_thread(rms, "0.2", file), 500)
        self.assertLess(await asyncio.to_thread(rms, "0.9", file), 50)
        frame = await asyncio.to_thread(
            subprocess.check_output,
            [
                ff,
                "-v",
                "error",
                "-i",
                str(file),
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "-c:v",
                "png",
                "-",
            ],
        )
        self.assertEqual((540, 960), Image.open(BytesIO(frame)).size)
        track = self.f.base / "tone.wav"
        await asyncio.to_thread(
            subprocess.run,
            [
                ff,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=880:sample_rate=8000",
                "-t",
                "1.3",
                str(track),
            ],
            check=True,
        )
        await self.call(
            editor,
            "shared.write",
            {
                "path": "track.wav",
                "text": base64.b64encode(track.read_bytes()).decode(),
                "encoding": "base64",
            },
        )
        await self.call(
            editor,
            "render_movie",
            {"shots": shots, "audio": "track.wav", "output": "score.mp4"},
        )
        await self.node.shared_folder.sync()
        self.assertGreater(
            await asyncio.to_thread(
                rms, "0.9", self.node.shared_folder.root / "score.mp4"
            ),
            500,
        )

    @unittest.skipUnless(
        fixture.importlib.util.find_spec("markdown_it"), "requires report extra"
    )
    async def test_report_export_escapes_html_and_prints_same_source(self):
        import shutil

        await self.start("public_opinion")
        reporter = await self.worker("reporter")
        source = await self.file(
            reporter,
            "reports/approved.md",
            "# 开放时间\n\n[公告](https://example.org/bulletin)\n\n<script>untrusted()</script>\n\n|栏目|主馆|\n|---|---|\n|周日|18:00|",
        )
        out = await self.call(
            reporter,
            "export_report",
            {
                "source": "reports/approved.md",
                "title": "开放时间",
                "output": "reports/out.html",
            },
        )
        self.assertEqual([source], out["inputs"])
        result = await self.call(reporter, "shared.read", {"path": "reports/out.html"})
        self.assertIn("<table>", result["text"])
        self.assertIn("&lt;script&gt;", result["text"])
        self.assertIn('href="https://example.org/bulletin"', result["text"])
        if not any(
            shutil.which(c)
            for c in (
                "chromium",
                "chromium-browser",
                "google-chrome",
                "chrome",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            )
        ):
            return
        pdf = await self.call(
            reporter,
            "export_report",
            {
                "source": "reports/approved.md",
                "title": "开放时间",
                "output": "reports/out.pdf",
            },
        )
        self.assertEqual([source], pdf["inputs"])
        await self.node.shared_folder.sync()
        self.assertTrue(
            (self.node.shared_folder.root / "reports/out.pdf")
            .read_bytes()
            .startswith(b"%PDF")
        )
