import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from cordate import cli, network_card
from cordate.config import workbench, load_project
from cordate.config.sources import profile_library
from cordate.errors import ResearchError
from cordate.node_info import NodeInfo
from cordate.scaffold import initialize_project
from cordate.web import onboarding
from cordate.web.home import create_home_app


class ProjectEntryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        env = patch.dict(
            os.environ,
            {
                "XDG_DATA_HOME": str(self.base / "data"),
                "XDG_STATE_HOME": str(self.base / "state"),
                "XDG_CONFIG_HOME": str(self.base / "config"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.profile = {"display_name": "分析组", "owner_name": "李老师", "owner_wechat": "lab_contact"}

    def test_direct_and_container_locations_share_resolution_and_keep_copies(self):
        folder = self.base / "课题"
        for name in ("one", "two"):
            initialize_project(
                folder / name, template="blank", project_id="shared", project_name="同名项目", model="test"
            )
        workbench.change_directory("default", str(folder), kind="projects")
        workbench.change_directory("add", str(folder / "one"), kind="projects")
        report = onboarding.project_directory_report()
        self.assertEqual(2, len(report["projects"]))
        cards = onboarding.project_list()
        self.assertEqual(2, len({card["folder_key"] for card in cards}))
        for card in cards:
            self.assertEqual(Path(card["folder_path"]), onboarding.resolve_folder(card["folder_key"]))
        key = "project-" + "c" * 32
        self.assertEqual(folder / key, onboarding.destination_for(key, reserve=True))
        workbench.change_directory("default", "", kind="projects")
        self.assertEqual(folder / key, onboarding.destination_for(key))
        folder.rename(self.base / "offline")
        self.assertEqual("unavailable", onboarding.project_directory_report()["directories"][0]["status"])
        with self.assertRaises(ResearchError):
            onboarding.destination_for(key)

    def test_project_card_prefill_is_explicit_and_preserves_uid(self):
        cfg = initialize_project(
            self.base / "existing",
            template="blank",
            model="test",
            participation="network",
            display_name="专用节点",
        )
        node = NodeInfo(cfg.root)
        original = node.uid
        node.update({"display_name": "专用节点", "owner_name": "专用联系人"})
        network_card.require(supplied=self.profile)
        with self.assertRaises(ResearchError) as missing:
            network_card.require(cfg.root)
        self.assertEqual(["contact"], missing.exception.details["missing"])
        self.assertEqual(
            {"display_name": "专用节点", "owner_name": "专用联系人", "owner_wechat": "lab_contact"},
            network_card.require(cfg.root, use_defaults=True),
        )
        self.assertEqual(original, NodeInfo(cfg.root).uid)

    async def test_create_join_and_reopen_stop_before_any_side_effect(self):
        data = {"request_id": "a" * 32, "configuration": "blank", "problem": "保留题面", "participation": "network"}
        token_info = {"project": "a", "contact": {"public_key": "k"}, "secret": "s"}
        with (
            patch.object(onboarding.join_token, "decode", return_value=token_info),
            patch.object(onboarding.join_token, "join_with_token") as redeem,
            patch.object(onboarding, "launch") as launch,
        ):
            for operation in (
                onboarding.create_workspace(data),
                onboarding.join_workspace({"token": "test"}),
            ):
                with self.assertRaises(ResearchError) as blocked:
                    await operation
                self.assertEqual(
                    ["display_name", "owner_name", "contact"], blocked.exception.details["missing"]
                )
            redeem.assert_not_called()
            launch.assert_not_called()
            self.assertFalse(profile_library().parent.exists())
        cfg = initialize_project(
            self.base / "offline", template="blank", model="test", participation="network"
        )
        with patch("subprocess.Popen") as spawn, self.assertRaises(ResearchError):
            await onboarding.launch(cfg.root)
        spawn.assert_not_called()
        self.assertFalse((cfg.root / ".cordate/node-info.json").exists())

    async def test_homepage_local_project_skips_collaboration_and_replays_in_its_original_mode(self):
        data = {"request_id": "b" * 32, "configuration": "blank", "problem": "本机研究", "participation": "single_node"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_home_app(18761)), base_url="http://127.0.0.1:18761"
        ) as client:
            route = "/api/workbench/projects/create"
            self.assertEqual(401, (await client.post(route, json=data)).status_code)
            client.headers["Authorization"] = "Bearer " + (profile_library().parent / "workbench/operator.token").read_text().strip()
            root = onboarding.managed_root("project-" + data["request_id"])
            with patch.object(onboarding, "launch", return_value={"project_id": root.name}) as launch:
                with patch.object(onboarding, "require_network", side_effect=AssertionError), patch.object(
                    network_card, "require", side_effect=AssertionError
                ):
                    result = await client.post(route, json=data)
                    self.assertEqual(200, result.status_code, result.text)
                    launch.assert_awaited_once_with(root, joining=False)
                    workbench.save({**workbench.preferences(), "profile": self.profile})
                    self.assertEqual(result.json(), (await client.post(route, json=data)).json())
                    fresh = await client.post(route, json={**data, "request_id": "c" * 32})
                    self.assertEqual(200, fresh.status_code)
                    self.assertFalse(load_project(onboarding.managed_root("project-" + "c" * 32)).deployment.get("node_profile"))
                    translated = {**data, "request_id": "d" * 32, "output_language": "en"}
                    self.assertEqual(200, (await client.post(route, json=translated)).status_code)
                    translated_root = onboarding.managed_root("project-" + "d" * 32)
                    self.assertEqual("en", load_project(translated_root).output_language)
                    self.assertEqual(200, (await client.post(route, json=translated)).status_code)
                    changed_language = await client.post(route, json={**translated, "output_language": "zh-CN"})
                    self.assertEqual("version_conflict", changed_language.json()["error"]["code"])
                    invalid_language = await client.post(route, json={**translated, "output_language": "fr"})
                    self.assertEqual("invalid_output_language", invalid_language.json()["error"]["code"])
                self.assertNotIn("network", load_project(root).project)
                self.assertEqual({}, network_card.require_open(root))
                reopened = await client.post("/api/workbench/projects/" + root.name + "/open", json={})
                self.assertEqual(200, reopened.status_code)
                changed = await client.post(route, json={**data, "participation": "network"})
                self.assertEqual("version_conflict", changed.json()["error"]["code"])
                invalid = await client.post(route, json={**data, "participation": "other"})
                self.assertEqual("invalid_project", invalid.json()["error"]["code"])

    async def test_folder_open_requires_local_authority_and_never_launches_node(self):
        project = self.base / "external"
        initialize_project(project, template="blank", model="test", participation="network")
        workbench.change_directory("add", str(project), kind="projects")
        request = {"target": "project", "key": onboarding.folder_key(project)}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_home_app(18761)), base_url="http://127.0.0.1:18761"
        ) as client:
            self.assertEqual(
                401, (await client.post("/api/workbench/folders/open", json=request)).status_code
            )
            client.headers["Authorization"] = (
                "Bearer " + (profile_library().parent / "workbench/operator.token").read_text().strip()
            )
            with patch(
                "cordate.native_folders.open_folder", side_effect=lambda path: {"path": str(path)}
            ) as opener:
                self.assertEqual(
                    str(project),
                    (await client.post("/api/workbench/folders/open", json=request)).json()["path"],
                )
                self.assertFalse(
                    (
                        await client.post(
                            "/api/workbench/folders/open", json={"target": "projects", "path": "/"}
                        )
                    ).is_success
                )
                self.assertEqual(1, opener.call_count)
                from cordate.config import agent_profiles
                source = agent_profiles.source_view("blank")
                saved = agent_profiles.save({"base":"blank","base_version":source["version"],
                                             "request_id":"a"*32,"name":"Folder test"})
                target = {"target":"agent_profile", "key":saved["id"]}
                self.assertTrue((await client.get("/api/agent-profiles")).json()["can_open_folders"])
                opened = Path((await client.post("/api/workbench/folders/open",json=target)).json()["path"])
                self.assertEqual(profile_library() / "Folder test", opened)
                self.assertFalse(opened.is_symlink())
                self.assertFalse((await client.post("/api/workbench/folders/open",
                                                    json={**target,"key":"research"})).is_success)
                self.assertEqual(2, opener.call_count)

    def test_cli_missing_cancel_and_inline_completion(self):
        root = self.base / "cli-project"
        args = [
            "init",
            str(root),
            "--template",
            "blank",
            "--model",
            "fixture",
            "--participation",
            "network",
            "--display-name",
            "北一",
        ]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            with patch("sys.stdin", io.StringIO("")):
                self.assertEqual(2, cli.main(args))
            self.assertEqual(
                ["owner_name", "contact"], json.loads(err.getvalue())["error"]["details"]["missing"]
            )
            self.assertFalse(root.exists())
            with patch("sys.stdin", io.StringIO("/cancel\n")):
                self.assertEqual(2, cli.main([*args, "--prompt-profile"]))
            self.assertFalse(root.exists())
            with patch("sys.stdin", io.StringIO("李老师\n电话:13800000000\n")):
                self.assertEqual(0, cli.main([*args, "--prompt-profile"]))
        self.assertEqual("13800000000", load_project(root).deployment["node_profile"]["owner_phone"])
