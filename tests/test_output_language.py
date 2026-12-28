"""Research output language is an optional, shared project preference."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from cordate.app import Node
from cordate.config import load_project, validate_update
from cordate.config.loader import yaml_bytes
from cordate.errors import ResearchError
from cordate.runtime.prompt_preview import configuration_previews
from cordate.scaffold import initialize_project

from test_runtime import CAPS


class OutputLanguageTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_project_previews_and_executes_in_its_selected_language(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / "project"
        problem = "研究以下命题，对所有整数 $n$ 都成立。"
        initial = initialize_project(root, template="blank", model="test-model", problem=problem)
        self.assertIsNone(initial.output_language)
        topic = initial.source_document("project.yaml")
        self.assertNotIn("output_language", topic)
        self.assertNotIn("科研产出语言", configuration_previews(initial, project=True)[0]["text"])

        node = await Node(root, auto_drive=False).start()
        self.addAsyncCleanup(node.close)
        new_topic = yaml_bytes({**topic, "output_language": "en"}).decode()
        await node.edit_config({"project.yaml": new_topic}, initial.version)
        self.assertEqual("en", load_project(root).output_language)
        self.assertNotEqual(initial.common_version, node.config.common_version)
        with self.assertRaises(ResearchError) as block:
            validate_update(initial, node.config)
        self.assertEqual("common_config_change", block.exception.code)

        preview = configuration_previews(node.config, project=True)[0]
        output_section = next(section for section in preview["sections"] if section["title"] == "科研产出语言")
        self.assertIn("in English.", output_section["text"])
        await node.runtime.reconcile()
        instance, = node.runtime.list_instances()
        run = await node.runtime.prepare_execution(instance["instance_id"], capabilities=CAPS)
        self.assertIn(output_section["text"], run["system_prompt"])
        self.assertIn(problem, run["prompt"])

    def test_explicit_chinese_and_invalid_values(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            config = initialize_project(root, template="blank", model="test-model", output_language="zh-CN")
            self.assertEqual("zh-CN", config.source_document("project.yaml")["output_language"])
            self.assertIn("采用简体中文", configuration_previews(config, project=True)[0]["text"])
            for value in ("fr", [], None):
                with self.subTest(value=value):
                    (root / "project.yaml").write_bytes(yaml_bytes({"id": config.project_id, "output_language": value}))
                    with self.assertRaises(ResearchError) as invalid:
                        load_project(root)
                    self.assertEqual("invalid_output_language", invalid.exception.code)
