"""Reference assets and real template loading, without provider requests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import yaml
from unittest.mock import patch

from cordate.app import Node
from cordate.scaffold import initialize_project

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ("danus", "xean", "pharos", "pharos-simple", "virtual_lab", "storm", "sciagents", "aletheia")


class ReferenceAssetTests(unittest.TestCase):
    def test_every_bundled_role_follows_the_five_part_outline(self):
        headings = ["输入材料", "执行任务", "执行方法", "产出与完成条件", "约束"]
        for folder in ("src/cordate/templates", "profiles/src/cordate_profiles/templates"):
            for role in (ROOT / folder).glob("*/characters/*.yaml"):
                with self.subTest(role=role):
                    config = yaml.safe_load(role.read_text())
                    path = role.parent.parent / config.get("prompt", f"prompts/{role.stem}.md")
                    lines = path.read_text().splitlines()
                    positions = [lines.index("## " + heading) for heading in headings]
                    self.assertEqual(sorted(positions), positions)
                    for start, end in zip(positions, positions[1:] + [len(lines)]):
                        self.assertTrue(any(line.strip() for line in lines[start+1:end]))

    def check_manifest(self, name):
        root = ROOT / "examples" / name
        manifest_path = root / "assets/provenance.json"
        if not manifest_path.exists():
            manifest_path = root / "assets/upstream/manifest.json"
        manifest = json.loads(manifest_path.read_text())
        entries = []
        for group in manifest.values():
            if not isinstance(group, list):
                continue
            for item in group:
                if not isinstance(item, dict) or "sha256" not in item:
                    continue
                relative = item.get(
                    "saved_as", item.get("local_path", item.get("path"))
                )
                if relative:
                    entries.append((relative, item))
                    if "modified" in item:
                        self.assertIs(item["modified"], False)
        self.assertEqual(40, len(manifest["commit"]))
        self.assertTrue(entries)
        for relative, entry in entries:
            with self.subTest(profile=name, path=relative):
                data = (root / relative).read_bytes()
                self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
                if "bytes" in entry:
                    self.assertEqual(entry["bytes"], len(data))

    def test_aletheia_original_prompt_excerpts_are_unchanged(self):
        self.check_manifest("aletheia")

    def test_danus_original_files_are_unchanged(self):
        self.check_manifest("danus")

    def test_xean_original_and_rendered_prompts_are_unchanged(self):
        self.check_manifest("xean")

    def test_pharos_original_files_are_unchanged(self):
        self.check_manifest("pharos")

    def test_virtual_lab_original_files_and_rendered_prompts_are_unchanged(self):
        self.check_manifest("virtual_lab")

    def test_storm_original_files_and_signatures_are_unchanged(self):
        self.check_manifest("storm")

    def test_sciagents_original_files_and_twelve_prompt_templates_are_unchanged(self):
        self.check_manifest("sciagents")


class ReferenceTemplateTests(unittest.IsolatedAsyncioTestCase):
    def entries(self, *, group):
        if group == "cordate.templates":
            return [
                SimpleNamespace(
                    name=name,
                    load=lambda name=name: lambda: ROOT / "examples" / name,
                )
                for name in PROFILES
            ]
        # No scientific extension is available: all cases are native configurations.
        return []

    async def check_template(self, name):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / name
            with patch("importlib.metadata.entry_points", side_effect=self.entries):
                config = initialize_project(
                    destination,
                    template=name,
                    project_id="test-" + name,
                    node_id="chosen-node",
                    model="chosen-model",
                )
                self.assertEqual("chosen-node", config.project["master_node_id"])
                self.assertEqual([], config.deployment.get("extensions", []))
                self.assertEqual(
                    "configured_executor", config.deployment["execution_source"]
                )
                for role in config.characters.values():
                    self.assertNotIn("activation", role)
                    self.assertLessEqual(
                        set(role.get("permissions", {})), {"read", "write", "propose"}
                    )
                    if role.get("model_policy"):
                        self.assertEqual(
                            (["gpt-6-sol", "gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-astra", "gpt-6.2-astra"]
                             if name == "danus" else ["chosen-model"]),
                            config.raw["model_policies"][role["model_policy"]][
                                "allowed_model_ids"
                            ],
                        )
                self.assertTrue(config.triggers)
                for trigger in config.triggers.values():
                    self.assertLessEqual(set(trigger), {"material", "where", "roles"})
                    for role_id, count in trigger["roles"].items():
                        self.assertEqual(1, count)
                        role = config.characters[role_id]
                        if config.states[trigger["material"]].get("proposal"):
                            # Proposal triggers hide other pending drafts while keeping formal premises readable.
                            self.assertEqual("all", role["permissions"]["read"][trigger["material"]].get("records", "all"))
                        else:
                            self.assertEqual("bound_record", role["permissions"]["read"][trigger["material"]]["records"])
                        self.assertTrue(role["task_completion"]["status_in"])
                for material in config.states.values():
                    self.assertFalse(
                        set(material)
                        & {
                            "purpose",
                            "proposal_collection",
                            "review_policy",
                            "finalization",
                        }
                    )
                for group_id in config.deployment["instance_groups"]:
                    effective = config.resolve(group_id)
                    fixed_review = name == "danus" and config.groups[group_id]["character"] == "verifier"
                    self.assertEqual("gpt-6.2-astra" if fixed_review else "chosen-model", effective["model"])
                    self.assertEqual("codex" if fixed_review or name in {"pharos", "pharos-simple"} else "pi", effective["executor"])
                async with Node(destination, auto_drive=False) as node:
                    self.assertEqual(0, len(node.runtime.extensions))
                    self.assertTrue(node.runtime.list_instances())
                    self.assertNotIn("policy", node.config.characters)
                    self.assertNotIn("fact_gate", node.config.characters)
                    self.assertTrue(
                        any(
                            "state.query" in role.get("tools", [])
                            for role in node.config.characters.values()
                        )
                    )
                    # Editing a task remains possible while original LICENSE,
                    # Python/TypeScript and other archived assets are present.
                    edited = "assets/template-test.md"
                    before = node.config.version
                    result = await node.edit_config({edited: "Task input\n"}, before)
                    self.assertNotEqual(before, result["version"])
                    self.assertEqual("Task input\n", node.read_config_file(edited))
                ReferenceAssetTests().check_manifest(name)

    async def test_aletheia_initializes_without_a_runtime_extension(self):
        await self.check_template("aletheia")

    async def test_danus_initializes_without_a_runtime_extension(self):
        await self.check_template("danus")

    async def test_xean_initializes_without_a_runtime_extension(self):
        await self.check_template("xean")

    async def test_pharos_initializes_without_a_runtime_extension(self):
        await self.check_template("pharos")

    async def test_pharos_simple_initializes_without_a_runtime_extension(self):
        await self.check_template("pharos-simple")

    async def test_virtual_lab_initializes_without_a_runtime_extension(
        self,
    ):
        await self.check_template("virtual_lab")

    async def test_storm_initializes_without_a_runtime_extension(self):
        await self.check_template("storm")

    async def test_sciagents_initializes_without_a_runtime_extension(
        self,
    ):
        await self.check_template("sciagents")


if __name__ == "__main__":
    unittest.main()
