"""Board permissions against real role executions and the same state interface as the workbench."""

import json
from dataclasses import replace
import unittest

from cordate.errors import ResearchError
from cordate.models import Principal
import test_team_folders as fixture


class BoardPermissions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.team = fixture.TeamWorkflows()
        await self.team.asyncSetUp()
        self.addCleanup(self.team.tmp.cleanup)
        self.n = await self.team.start("software_team")
        self.addAsyncCleanup(self.n.close)
        self.lead = await self.team.begin(self.n, "lead")
        self.first = await self.append(self.lead, "第一主题")
        self.second = await self.append(self.lead, "第二主题")
        self.alice = await self.worker(self.first, extra=[self.second])
        self.bob = await self.worker(self.second)

    async def worker(self, ref, extra=None):
        await self.team.append(
            self.n,
            self.lead,
            "tasks",
            {"goal": "实现模块", "stage": "developer", "topic": ref, "inputs": extra or []},
        )
        return await self.team.begin(self.n, "developer")

    async def call(self, eid, tool, args):
        return await self.team.call(self.n, eid, tool, args)

    async def append(self, eid, body, **metadata):
        return await self.team.append(self.n, eid, "discussion", {"body": body}, **metadata)

    async def post(self, eid, **metadata):
        return await self.call(
            eid,
            "state.append",
            {"material": "discussion", "entry": {"domain": {"body": "回帖"}, **metadata}},
        )

    async def change(self, eid, ref, op, **kw):
        return await self.call(eid, "state.board", {**ref, "operation": op, "reason": "验收记录", **kw})

    def rejected(self, response, code):
        self.assertEqual("rejected", response["status"], response)
        self.assertEqual(code, response["error"]["code"], response)

    async def test_assigned_topics_use_confirmed_task_not_other_input_or_claim(self):
        rights = (await self.call(self.alice, "state.describe", {"material": "discussion"}))[
            "board_permissions"
        ]
        self.assertEqual(
            (False, "assigned", self.first),
            (rights["start_topic"], rights["reply_scope"], rights["assigned_topic"]),
        )
        self.rejected(await self.post(self.alice), "permission_denied")
        self.rejected(await self.post(self.alice, thread_ref=self.second), "permission_denied")
        self.assertEqual("committed", (await self.post(self.alice, thread_ref=self.first))["status"])
        other = await self.append(self.bob, "对方回帖", thread_ref=self.second)
        self.rejected(
            await self.post(self.alice, thread_ref=self.first, reply_to=other), "invalid_reference"
        )
        self.rejected(await self.post(self.alice, reply_to=other), "permission_denied")
        first_reply = await self.append(self.alice, "第一条", reply_to=self.first)
        r = await self.post(self.alice, reply_to=first_reply)
        self.assertEqual("committed", r["status"])
        self.assertEqual(
            self.first, self.n.store.get_record("discussion", r["result"]["record_ids"][0])["thread_ref"]
        )

    async def test_unassigned_new_task_grants_no_rights_via_evidence(self):
        task = await self.team.append(
            self.n,
            self.lead,
            "tasks",
            {"goal": "阅读引用", "stage": "architect", "inputs": [self.first]},
        )
        worker = await self.team.begin(self.n, "architect")
        caps = (await self.call(worker, "state.describe", {"material": "discussion"}))[
            "board_permissions"
        ]
        self.assertIsNone(caps["assigned_topic"])
        self.rejected(await self.post(worker, thread_ref=self.first), "permission_denied")
        # A persisted assignment from before explicit topic bindings used one unambiguous opening post.
        old = self.n.store.get_record("tasks", task["id"])
        self.assertTrue(old.pop("_board_assignment"))
        self.n.store.put_record("tasks", "shared", old)
        self.assertEqual("committed", (await self.post(worker, thread_ref=self.first))["status"])

    async def test_stable_author_versions_and_moderation(self):
        msg = await self.append(self.alice, "旧正文", thread_ref=self.first)
        self.rejected(
            await self.change(self.bob, msg, "edit", domain={"body": "其他实例"}), "permission_denied"
        )
        self.rejected(await self.change(self.alice, self.first, "close"), "permission_denied")
        result = await self.change(
            self.alice, msg, "edit", domain={"body": "新正文"}, expected_version=1
        )
        self.assertEqual([msg["id"]], result["result"]["record_ids"])
        self.rejected(
            await self.change(self.alice, msg, "edit", domain={"body": "过时更正"}, expected_version=1),
            "conflict",
        )
        previous = (await self.call(self.alice, "state.get", {**msg, "board_version": 1}))["record"]
        self.assertEqual("旧正文", previous["domain"]["body"])
        now = (await self.call(self.bob, "state.get", msg))["record"]
        self.assertEqual(previous["author"], now["author"])
        self.assertEqual(
            ("新正文", 2, "edit"),
            (now["domain"]["body"], now["board_version"], now["board_event"]["action"]),
        )
        self.assertEqual("committed", (await self.change(self.lead, msg, "hide"))["status"])
        hidden = (await self.call(self.bob, "state.get", msg))["record"]
        self.assertEqual(("hidden", {}), (hidden["board_removed"], hidden["domain"]))
        self.assertEqual(
            "新正文",
            (await self.call(self.lead, "state.get", {**msg, "board_version": 2}))["record"]["domain"][
                "body"
            ],
        )
        actor = self.n.runtime.execution_principal(self.alice)
        with self.assertRaises(ResearchError):
            await self.n.state.call("state.get", {**msg, "board_version": 1}, actor)
        own = await self.append(self.bob, "撤回的内容", thread_ref=self.second)
        self.assertEqual("committed", (await self.change(self.bob, own, "withdraw"))["status"])

    async def test_closed_archived_rename_and_reopen(self):
        receipt = await self.change(self.lead, self.first, "rename", title="新标题")
        self.assertEqual("committed", receipt["status"])
        await self.change(self.lead, self.first, "close")
        self.rejected(await self.post(self.alice, thread_ref=self.first), "permission_denied")
        self.rejected(await self.post(self.lead, reply_to=self.first), "permission_denied")
        root = (await self.call(self.alice, "state.get", self.first))["record"]
        self.assertEqual(("closed", "新标题"), (root["topic_status"], root["topic_title"]))
        await self.change(self.lead, self.first, "archive")
        self.rejected(await self.post(self.alice, thread_ref=self.first), "permission_denied")
        await self.change(self.lead, self.first, "reopen")
        self.assertEqual("committed", (await self.post(self.alice, thread_ref=self.first))["status"])
        self.rejected(
            await self.change(self.lead, self.first, "close", expected_version=root["board_version"]),
            "conflict",
        )

    async def test_cached_tool_result_does_not_redisplay_moderated_text(self):
        post = await self.append(self.alice, "不能再显示的旧正文", thread_ref=self.first)

        async def read():
            return await self.n.invoke_execution_tool(self.bob, "state.get", post, "cached-board-read")

        self.assertEqual("不能再显示的旧正文", (await read())["result"]["record"]["domain"]["body"])
        await self.change(self.lead, post, "hide")
        self.assertNotIn("不能再显示的旧正文", str(await read()))

    async def test_legacy_append_is_not_a_moderator_and_redaction_expires_cursors(self):
        viewer = Principal(
            self.n.config.project_id,
            self.n.config.node_id,
            "",
            kind="user",
            subject_id="member",
            permission_layers=(
                {
                    "read": {"discussion": {"allow_export": True}},
                    "write": {"discussion": {"actions": ["append"]}},
                },
            ),
        )
        rights = (await self.n.state.call("describe", {"material": "discussion"}, viewer))[
            "board_permissions"
        ]
        self.assertEqual(
            (True, "all", False, False),
            tuple(rights[k] for k in ["start_topic", "reply_scope", "edit_own", "manage_topics"]),
        )
        self.rejected(
            await self.n.state.call(
                "board", {**self.first, "operation": "close", "reason": "test"}, viewer
            ),
            "permission_denied",
        )
        q = {"material": "discussion", "limit": 1}
        page = await self.n.state.call("query", q, viewer)
        await self.change(self.lead, self.first, "hide")
        with self.assertRaises(ResearchError):
            await self.n.state.call("query", {**q, "cursor": page["next_cursor"]}, viewer)
        exported = await self.n.state.call("export", {"material": "discussion"}, viewer)
        data = json.loads((self.n.store.content_dir / exported["content_ref"]["sha256"]).read_bytes())
        self.assertNotIn("第一主题", str(data))
        self.assertNotIn("board_internal", str(data))
        with self.assertRaises(ResearchError):
            await self.n.state.call(
                "get", self.first, replace(viewer, permission_layers=({"read": {}},))
            )

    async def test_external_subject_policy_belongs_to_board(self):
        target = await self.team.append(
            self.n, self.lead, "tasks", {"goal": "外部主题", "stage": "architect"}
        )
        post = await self.append(self.lead, "关联任务的讨论", thread_ref=target)
        self.assertEqual(
            "committed", (await self.change(self.lead, post, "close", expected_version=1))["status"]
        )
        self.rejected(await self.post(self.lead, thread_ref=target), "permission_denied")
        await self.change(self.lead, post, "reopen", expected_version=2)
        self.assertEqual("committed", (await self.post(self.lead, reply_to=post))["status"])
        self.assertNotIn("topic_status", (await self.call(self.lead, "state.get", target))["record"])

    async def test_reply_only_and_layer_intersection(self):
        base = {
            "read": {"discussion": {}, "tasks": {}},
            "write": {"discussion": {"actions": ["append"]}},
        }
        narrow = {
            "read": {"discussion": {}, "tasks": {}},
            "write": {"discussion": {"actions": ["reply"]}},
        }
        member = Principal(
            self.n.config.project_id,
            self.n.config.node_id,
            "member",
            kind="user",
            permission_layers=(base, narrow),
        )

        async def post(**metadata):
            return await self.n.state.call(
                "append",
                {"material": "discussion", "entry": {"domain": {"body": "回复"}, **metadata}},
                member,
            )

        self.rejected(await post(), "permission_denied")
        self.assertEqual("committed", (await post(thread_ref=self.first))["status"])
        no_ids = replace(
            member,
            permission_layers=(base, {**narrow, "read": {"discussion": {"fields": ["domain.body"]}}}),
        )
        response = await self.n.state.call(
            "append",
            {
                "material": "discussion",
                "entry": {"domain": {"body": "无可见引用"}, "reply_to": self.first},
            },
            no_ids,
        )
        self.rejected(response, "invalid_reference")
        target = await self.team.append(
            self.n, self.lead, "tasks", {"goal": "资料", "stage": "architect"}
        )
        self.rejected(await post(thread_ref=target), "permission_denied")
        await self.append(self.lead, "开始讨论这份资料", thread_ref=target)
        self.assertEqual("committed", (await post(thread_ref=target))["status"])

    async def test_unmarked_historical_decision_replays_with_original_thread_data(self):
        receipt = await self.n.state.call(
            "append",
            {
                "material": "discussion",
                "entry": {
                    "domain": {"body": "旧记录"},
                    "reply_to": self.first,
                    "thread_ref": self.second,
                },
            },
            self.n.operator(),
        )
        self.rejected(receipt, "invalid_reference")
        command = dict(self.n.store.operation(receipt["operation_id"])["command"])
        command.pop("board_protocol")
        historical = self.n.state.evaluate(command, certified=True)["records"][0][2]
        self.assertEqual(self.first, historical["reply_to"])
        self.assertEqual(self.second, historical["thread_ref"])
        with self.assertRaises(ResearchError):
            self.n.state.evaluate(command)

    async def test_stale_edit_is_rejected_and_repeated_moderation_returns_original_receipt(self):
        opts = {**self.first, "operation": "close", "reason": "完成讨论", "expected_version": 1}
        first = await self.n.state.call(
            "state.board", opts, self.n.operator(), operation_id="same-board-operation"
        )
        second = await self.n.state.call(
            "state.board", opts, self.n.operator(), operation_id="same-board-operation"
        )
        self.assertEqual(first, second)
        self.assertEqual(2, first["result"]["board_version"])
        self.rejected(
            await self.change(self.lead, self.first, "edit", domain={"body": "迟到修改"}),
            "permission_denied",
        )
        legacy = await self.n.state.call(
            "replace", {**self.first, "patch": {"domain": {"body": "替换"}}}, self.n.operator()
        )
        self.assertEqual("rejected", legacy["status"])
