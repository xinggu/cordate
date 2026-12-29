"""Business-only writes, historical verdicts and outstanding work use the same ACLs as the record."""

import tempfile
import unittest
from pathlib import Path
from dataclasses import replace

from cordate.config import agent_profiles
from cordate.config.loader import yaml_bytes
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.state import SQLiteStore, StateService


class BusinessQueryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        reviewer = {
            "permissions": {
                "read": {"submission": {}},
                "write": {
                    "submission": {
                        "actions": ["update"],
                        "fields": ["domain.结论", "domain.意见"],
                    }
                },
            }
        }
        author = {
            "permissions": {
                "read": {"submission": {}},
                "write": {"submission": {"actions": ["append"], "fields": ["domain.版本"]}},
            }
        }
        material = {
            "kind": "list",
            "domain_fields": {
                "版本": {"type": "string", "required": True, "description": "送审稿"},
                "结论": {
                    "type": "string",
                    "enum": ["退修", "通过"],
                    "requires": ["意见"],
                    "description": "审核结论",
                },
                "意见": {
                    "type": "string",
                    "minLength": 1,
                    "requires": ["结论"],
                    "description": "审核意见",
                },
            },
        }
        manifest = {
            "deployment": {
                "node_id": "test",
                "instance_groups": {
                    "editor": {"character": "editor", "count": 1},
                    "reviewer": {"character": "reviewer", "max_concurrent": 1},
                },
            },
            "triggers": {"review_task": {"material": "submission", "roles": {"reviewer": 1}}},
        }
        files = {
            name: yaml_bytes(obj)
            for name, obj in {
                "agents.yaml": manifest,
                "states/submission.yaml": material,
                "characters/editor.yaml": author,
                "characters/reviewer.yaml": reviewer,
            }.items()
        }
        files.update({"prompts/reviewer.md": b"Review", "prompts/editor.md": b"Edit"})
        self.config = agent_profiles._validate(root, files)
        self.store = SQLiteStore(root / "test.sqlite")
        self.addCleanup(self.store.close)
        self.state = StateService(self.config, self.store)
        self.author = Principal(self.config.project_id, "test", "editor", "editor-1")
        self.reviewer = Principal(self.config.project_id, "test", "reviewer", "reviewer-1")

    async def submit(self, version):
        receipt = await self.state.call(
            "state.append",
            {"material": "submission", "entry": {"版本": version}},
            self.author,
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return receipt["result"]["record_ids"][0]

    async def update(self, rid, values, **opts):
        return await self.state.call(
            "state.update",
            {"material": "submission", "id": rid, "fields": values, **opts},
            self.reviewer,
        )

    async def query(self, view="records", principal=None, **args):
        return await self.state.call(
            "state.query",
            {"material": "submission", "view": view, **args},
            principal or self.author,
        )

    async def test_verdict_history_is_exact_after_later_edits_and_has_trusted_provenance(
        self,
    ):
        rid = await self.submit("v1")
        rejected = await self.update(rid, {"结论": "退修"})
        self.assertEqual("rejected", rejected["status"])
        self.assertEqual(
            "committed",
            (
                await self.update(
                    rid, {"结论": "退修", "意见": "缺少引理"}, expected_revision=1
                )
            )["status"],
        )
        self.assertEqual(
            "conflict",
            (
                await self.update(
                    rid, {"结论": "通过", "意见": "过期核验"}, expected_revision=1
                )
            )["error"]["code"],
        )
        self.assertEqual(
            "committed",
            (
                await self.update(
                    rid, {"结论": "通过", "意见": "已补全"}, expected_revision=2
                )
            )["status"],
        )
        current = await self.query(
            filter={
                "author.role_id": "editor",
                "updated_by.role_id": "reviewer",
                "结论": "通过",
            },
            fields=["id", "版本", "意见"],
            order_by="-updated_at",
        )
        self.assertEqual(
            [{"id": rid, "domain": {"版本": "v1", "意见": "已补全"}}], current["items"]
        )
        history = await self.query(
            "history",
            filter={
                "time": {"within_days": 7},
                "actor.role_id": "reviewer",
                "结论": "退修",
            },
            fields=["id", "actor.id", "意见"],
        )
        self.assertEqual(
            [
                {
                    "id": rid,
                    "actor": {"id": "reviewer-1"},
                    "domain": {"意见": "缺少引理"},
                }
            ],
            history["items"],
        )
        self.assertEqual(3, len((await self.query("history"))["items"]))
        self.assertEqual(
            "permission_denied",
            (await self.update(rid, {"版本": "伪造"}))["error"]["code"],
        )

    async def test_snapshots_and_actor_filters_respect_reader_visibility(self):
        original = {await self.submit(str(i)) for i in range(4)}
        for view in ("history", "pending"):
            args = {
                "limit": 1,
                "fields": ["id"],
                "filter": (
                    {"role": "reviewer"} if view == "pending" else {"action": "append"}
                ),
            }
            page = await self.query(view, **args)
            first = {row["id"] for row in page["items"]}
            old = page["next_cursor"]
            await self.submit("later")
            while page["next_cursor"]:
                page = await self.query(view, **args, cursor=page["next_cursor"])
                first.update(row["id"] for row in page["items"])
            self.assertEqual(original, first)
            probe = replace(self.author, instance_id="other")
            with self.assertRaises(ResearchError):
                await self.query(view, probe, **args, cursor=old)
            original = {r["id"] for r in (await self.query(fields=["id"]))["items"]}
        rid = next(iter(original))
        await self.update(rid, {"意见": "隐藏意见", "结论": "退修"})
        blind = replace(
            self.author,
            permission_layers=({"read": {"submission": {"fields": ["id", "domain.版本"]}}},),
        )
        with self.assertRaises(ResearchError):
            await self.query("history", blind, filter={"actor.role_id": "reviewer"})
        visible = await self.query("history", blind, filter={"action": "update"})
        self.assertEqual([], visible["items"])

    async def test_history_can_read_an_authorized_retired_submission(self):
        rid = await self.submit("旧版本")
        await self.update(rid, {"结论": "退修", "意见": "先补证明"})
        admin = replace(self.author, kind="operator", admin=True)
        receipt = await self.state.call(
            "state.invalidate",
            {"material": "submission", "id": rid, "reason": "已提交后继记录"},
            admin,
        )
        self.assertEqual("committed", receipt["status"])
        past = await self.query(
            "history", filter={"结论": "退修"}, fields=["id", "意见"]
        )
        self.assertEqual([{"id": rid, "domain": {"意见": "先补证明"}}], past["items"])
        self.assertFalse(
            (await self.query("history", filter={"结论": "退修"}, include_void=False))[
                "items"
            ]
        )
        self.assertFalse((await self.query("pending"))["items"])

    async def test_confirmed_history_and_open_slots_survive_checkpoint(self):
        rid = await self.submit("检查点版本")
        await self.update(rid, {"结论": "退修", "意见": "核对出处"})
        root = Path(self.temp.name)
        self.store.export_checkpoint(root / "shared.checkpoint")
        peer = SQLiteStore(root / "peer.sqlite")
        self.addCleanup(peer.close)
        peer.import_checkpoint(root / "shared.checkpoint")
        restored = StateService(self.config, peer)
        view = await restored.call(
            "state.query",
            {
                "material": "submission",
                "view": "history",
                "filter": {"结论": "退修"},
                "fields": ["id", "意见"],
            },
            self.author,
        )
        self.assertEqual([{"id": rid, "domain": {"意见": "核对出处"}}], view["items"])
        tasks = await restored.call(
            "state.query",
            {
                "material": "submission",
                "view": "pending",
                "filter": {"role": "reviewer"},
                "fields": ["id"],
            },
            self.author,
        )
        self.assertEqual([{"id": rid}], tasks["items"])
