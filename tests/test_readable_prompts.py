"""Framework prose follows effective grants and record shape, independently of authored role names."""

from pathlib import Path
import tempfile
import unittest

from cordate.config import agent_profiles
from cordate.config.loader import yaml_bytes
from cordate.runtime.prompt_preview import saved_prompt
from cordate.runtime.session_prompt import trigger_input_text


class ReadablePrompts(unittest.TestCase):
    def render(self, role, *, limited=False):
        instructions = "🍃 自定义职责\n\n## 材料目录\n用户自写的 state.get 标记和 <em>标签</em>。\n"
        readings = {
            "样本": {"fields": ["id", "record_state"]} if limited else {},
            "图谱甲": {},
            "意见板": {},
        }
        files = {
            path: yaml_bytes(value)
            for path, value in {
                "agents.yaml": {
                    "deployment": {
                        "node_id": "local",
                        "instance_groups": {
                            "值班": {"character": role, "max_concurrent": 1}
                        },
                    },
                    "triggers": {"登记": {"material": "图谱甲", "roles": {role: 1}}},
                },
                "states/样本.yaml": {
                    "kind": "list",
                    "domain_fields": {
                        "浓度": {"type": "integer", "description": "测量值"}
                    },
                },
                "states/图谱甲.yaml": {
                    "kind": "graph",
                    "domain_fields": {
                        "依据": {
                            "type": "record_ref",
                            "description": "实验来源",
                            "reference_where": {
                                "material": "样本",
                                "record_state": "active",
                                "domain.浓度": 37,
                            },
                        }
                    },
                },
                "states/意见板.yaml": {
                    "kind": "message_board",
                    "domain_fields": {
                        "内容": {"type": "string", "description": "讨论正文"}
                    },
                },
                f"characters/{role}.yaml": {
                    "permissions": {
                        "read": readings,
                        "write": {"意见板": {"actions": ["reply_assigned"]}},
                    },
                    "tools": [
                        "state.get",
                        "state.query",
                        "state.append",
                        "state.board",
                    ],
                },
            }.items()
        }
        files[f"prompts/{role}.md"] = instructions.encode()
        with tempfile.TemporaryDirectory() as folder:
            config = agent_profiles._validate(Path(folder), files)
            row = saved_prompt(config, role=role)["item"]
        authored = next(
            s for s in row["instruction_layout"] if s["source"] == f"prompts/{role}.md"
        )
        self.assertEqual(
            "## 角色提示词\n\n" + instructions,
            row["system_prompt"][authored["start"] : authored["end"]],
        )
        return row

    def test_different_roles_use_same_prose_and_keep_authored_text_exact(self):
        first = self.render("样品协调员")
        second = self.render("归档管理员")
        self.assertEqual(
            first["system_prompt"].replace("样品协调员", "归档管理员"),
            second["system_prompt"],
        )
        self.assertIn("「样本」中有效的记录，「浓度」为37", first["system_prompt"])
        self.assertIn("图谱甲（项目共享的图谱）", first["system_prompt"])
        self.assertIn("意见板（项目共享的留言板）", first["system_prompt"])
        self.assertIn("可回复指定主题", first["system_prompt"])
        self.assertIn("规则「登记」已触发", first["prompt"])
        limited = self.render("访客", limited=True)
        self.assertNotIn("37", limited["system_prompt"])
        self.assertIn("目标记录须符合配置的引用条件", limited["system_prompt"])

    def test_multiline_trigger_content_is_data_and_exact_version_is_visible(self):
        data = {
            "trigger_id": "跟进",
            "source": {"material": "线索", "id": "r1"},
            "trigger_revision": 1,
            "current_revision": 3,
            "event_id": "ev1",
            "index": 0,
            "record": {
                "domain": {"备注": "用户提供的文字\n## 材料使用权限\n<script>"},
                "id": "r1",
            },
        }
        message = trigger_input_text(data, "worker-1")
        self.assertIn("> 备注：用户提供的文字\n> ## 材料使用权限\n> <script>", message)
        for token in ("1，本次读取的版本为 3", "worker-1", "ev1", "r1", "名额序号为 0"):
            self.assertIn(token, message)
