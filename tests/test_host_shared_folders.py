"""Host-mode shared work directories: config validation and runtime injection."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from cordate import shared_workspace
from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.runtime import Runtime
from cordate.state import SQLiteStore, StateService
from cordate.tools import ToolRegistry

from test_runtime import CAPS


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8")


class SharedFolderConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()

    def base(self):
        return {
            "project": {"id": "shared-test"},
            "executors": {"api": {"kind": "custom_api"}},
            "deployment": {
                "node_id": "node-a",
                "execution_source": "configured_executor",
                "allow_host_environment": True,
                "shared_folders": {
                    "app_repo": {
                        "path": "team-shared/app",
                        "mode": "read_write",
                        "description": "共享代码仓库",
                    }
                },
                "instance_groups": {
                    "developers": {
                        "character": "developer",
                        "count": 1,
                        "model": "test-model",
                        "executor": "api",
                        "execution": {"environment": "host"},
                        "shared_folders": ["app_repo"],
                    }
                },
            },
        }

    def write(self, project, *, role_environment="isolated"):
        dump(self.root / "project.yaml", project)
        dump(
            self.root / "characters/developer.yaml",
            {
                "name": "Developer",
                "prompt": "prompts/developer.md",
                "execution": {"environment": role_environment},
            },
        )
        dump(
            self.root / "states/notes.yaml",
            {
                "name": "Notes",
                "kind": "list",
                "status_values": ["pending"],
                "initial_status": "pending",
                "domain_fields": {},
            },
        )
        (self.root / "prompts").mkdir(exist_ok=True)
        (self.root / "prompts/developer.md").write_text("Develop.", encoding="utf-8")

    def test_group_grants_resolve_relative_path_and_environment_names(self):
        self.write(self.base())
        config = load_project(self.root)
        folder = config.deployment["shared_folders"]["app_repo"]
        self.assertEqual(str((self.root / "team-shared/app").resolve()), folder["path"])
        self.assertEqual("read_write", folder["mode"])
        self.assertEqual("CORDATE_SHARED_APP_REPO", folder["env"])
        resolved = config.resolve("developers")
        self.assertEqual("host", resolved["execution"]["environment"])
        self.assertEqual(["app_repo"], [item["name"] for item in resolved["shared_folders"]])
        self.assertEqual(folder["path"], resolved["shared_folders"][0]["path"])

    def test_protected_and_ancestor_paths_are_rejected(self):
        for value in (
            ".",
            "research-state/x",
            "agent-profiles/x",
            ".cordate/x",
            "inputs/x",
            "shared-folder/x",
            "..",
        ):
            with self.subTest(path=value):
                with self.assertRaises(ResearchError) as caught:
                    shared_workspace.compile_folders(
                        self.root, {"bad": {"path": value}}
                    )
                self.assertEqual("config_invalid", caught.exception.code)

    def test_environment_variable_collisions_are_rejected(self):
        with self.assertRaises(ResearchError) as caught:
            shared_workspace.compile_folders(
                self.root,
                {
                    "a-b": {"path": "shared/one"},
                    "a_b": {"path": "shared/two"},
                },
            )
        self.assertEqual("config_invalid", caught.exception.code)

    def test_grants_require_host_group_and_local_opt_in(self):
        project = self.base()
        project["deployment"]["instance_groups"]["developers"]["execution"]["environment"] = "isolated"
        self.write(project)
        with self.assertRaises(ResearchError) as caught:
            load_project(self.root)
        self.assertEqual("config_invalid", caught.exception.code)

        project = self.base()
        project["deployment"]["allow_host_environment"] = False
        self.write(project)
        with self.assertRaises(ResearchError) as caught:
            load_project(self.root)
        self.assertEqual("config_invalid", caught.exception.code)

        project = self.base()
        project["deployment"]["instance_groups"]["developers"]["shared_folders"] = ["missing"]
        self.write(project)
        with self.assertRaises(ResearchError) as caught:
            load_project(self.root)
        self.assertEqual("config_invalid", caught.exception.code)

    def test_invalid_mode_and_type_are_rejected(self):
        with self.assertRaises(ResearchError) as caught:
            shared_workspace.compile_folders(
                self.root, {"bad": {"path": "shared/x", "mode": "write"}}
            )
        self.assertEqual("config_invalid", caught.exception.code)
        with self.assertRaises(ResearchError) as caught:
            shared_workspace.compile_folders(
                self.root, {"bad": {"path": "shared/x", "extra": True}}
            )
        self.assertEqual("config_invalid", caught.exception.code)


class SharedFolderRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        dump(
            self.root / "project.yaml",
            {
                "project": {"id": "shared-runtime"},
                "executors": {"api": {"kind": "custom_api"}},
                "deployment": {
                    "node_id": "node-a",
                    "execution_source": "configured_executor",
                    "allow_host_environment": True,
                    "shared_folders": {
                        "app_repo": {
                            "path": "team-shared/app",
                            "mode": "read_write",
                            "description": "共享代码仓库",
                        },
                        "docs": {"path": "team-shared/docs", "mode": "read_only"},
                    },
                    "instance_groups": {
                        "developers": {
                            "character": "developer",
                            "count": 1,
                            "model": "test-model",
                            "executor": "api",
                            "execution": {"environment": "host"},
                            "shared_folders": ["app_repo"],
                        }
                    },
                },
            },
        )
        dump(
            self.root / "characters/developer.yaml",
            {"name": "Developer", "prompt": "prompts/developer.md"},
        )
        dump(
            self.root / "states/notes.yaml",
            {
                "name": "Notes",
                "kind": "list",
                "status_values": ["pending"],
                "initial_status": "pending",
                "domain_fields": {},
            },
        )
        (self.root / "prompts").mkdir(exist_ok=True)
        (self.root / "prompts/developer.md").write_text("Develop.", encoding="utf-8")
        self.config = load_project(self.root)
        self.store = SQLiteStore(self.root / "db.sqlite3")
        self.addCleanup(self.store.close)
        self.state = StateService(self.config, self.store)
        self.tools = ToolRegistry(self.config, self.state, self.store)
        self.runtime = Runtime(self.config, self.state, self.tools, self.store)
        await self.runtime.reconcile()
        self.instance = self.runtime.list_instances()[0]

    async def test_host_execution_gets_prompt_paths_and_env_only_for_granted_folders(self):
        folder_path = self.root / "team-shared/app"
        self.assertFalse(folder_path.exists())
        caps = {**CAPS, "host_environment": True}
        spec = await self.runtime.prepare_execution(
            self.instance["instance_id"], capabilities=caps
        )
        self.assertTrue(folder_path.is_dir())
        expected = str(folder_path.resolve())
        self.assertEqual("host", spec["environment"])
        self.assertEqual(
            [expected],
            [item["path"] for item in spec["shared_folders"]],
        )
        self.assertEqual(
            expected, spec["env"]["CORDATE_SHARED_APP_REPO"]
        )
        self.assertNotIn("CORDATE_SHARED_DOCS", spec["env"])
        self.assertIn("共享工作目录", spec["system_prompt"])
        self.assertIn("app_repo", spec["system_prompt"])
        self.assertIn(expected, spec["system_prompt"])
        self.assertIn("CORDATE_SHARED_APP_REPO", spec["system_prompt"])
        self.assertIn("不是安全沙箱", spec["system_prompt"])
        self.assertNotIn("docs", [item["name"] for item in spec["shared_folders"]])
        execution = self.runtime.get_execution(spec["execution_id"])
        self.assertEqual(
            expected, execution["executor_config"]["env"]["CORDATE_SHARED_APP_REPO"]
        )

        # The private workspace remains available next to the shared folders:
        # workspace paths are not replaced by the host shared directory.
        self.assertNotIn("workspace_scope", spec)
        self.assertEqual(
            expected,
            shared_workspace.summary(self.config, include_paths=True)[0]["path"],
        )
        self.assertNotIn(
            "path",
            shared_workspace.summary(self.config, include_paths=False)[0],
        )

    async def test_existing_file_at_shared_folder_path_fails_clearly(self):
        (self.root / "team-shared").mkdir(parents=True, exist_ok=True)
        (self.root / "team-shared/app").write_text("not a directory", encoding="utf-8")
        with self.assertRaises(ResearchError) as caught:
            await self.runtime.prepare_execution(
                self.instance["instance_id"],
                capabilities={**CAPS, "host_environment": True},
            )
        self.assertEqual("shared_folder_unavailable", caught.exception.code)


if __name__ == "__main__":
    unittest.main()
