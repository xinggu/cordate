"""Lifecycle regression for a review step that waits for a discussion reply."""

import copy
import unittest

from cordate.runtime import Runtime
import test_runtime
from test_runtime import CAPS, dump


class RuntimeDiscussionWait(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = self.fixture = test_runtime.RuntimeTests()
        await fixture.asyncSetUp()
        self.addAsyncCleanup(fixture.asyncTearDown)
        self.call_index = 0
        dump(fixture.root / "characters/reviewer.yaml", {
            "prompt": "prompts/role.md",
            "execution": {"flow": "review_steps", "loop": {"max_cycles": 1}},
            "permissions": {
                "read": {"notes": {"records": "bound_record"}},
                "write": {"notes": {"records": "bound_record", "actions": ["set_status"]}},
            },
        })
        dump(fixture.root / "flows/review_steps.yaml", {
            "steps": [
                {"id": "proof"},
                {"id": "finish", "session": {"action": "resume", "step": "proof"}},
            ],
        })
        fixture.project["deployment"]["instance_groups"]["reviewers"] = {
            "character": "reviewer", "max_concurrent": 1, "model": "test-model", "executor": "api",
            "limits": {"round": {"token_limit": 100}},
        }
        fixture.project["triggers"] = {
            "review": {
                "material": "notes", "where": {"status": "pending"}, "roles": {"reviewer": 1},
                "discussion": {"wake": True},
            },
        }
        await fixture.flow([
            {"id": "submit"},
            {"id": "result", "wait_for": {"trigger": "review", "finish_on": ["done"], "join": "first"}},
        ])

    async def operation(self, spec, tool, args):
        self.call_index += 1
        fixture = self.fixture
        eid = spec["execution_id"]
        receipt = await fixture.tools.invoke(
            tool, args, fixture.runtime.execution_principal(eid), f"discussion-lifecycle-{self.call_index}",
            toolset=fixture.runtime.execution_toolset(eid),
        )
        self.assertEqual("completed", receipt["status"], receipt)
        self.assertEqual("committed", receipt["result"]["status"], receipt)
        return receipt["result"]["result"]

    async def begin_review(self):
        fixture = self.fixture
        author = await fixture.begin()
        await self.operation(author, "task.delegate", {
            "rule": "review", "fields": {"body": "证明有限和的结论。"},
        })
        await fixture.finish(author)
        await fixture.runtime.reconcile()
        reviewer = next(i for i in fixture.runtime.list_instances() if i["role_id"] == "reviewer")
        iid = reviewer["instance_id"]
        return iid, await fixture.begin(iid)

    async def test_unlaunched_reply_round_keeps_original_wait_and_step(self):
        fixture = self.fixture
        iid, first = await self.begin_review()
        question = await self.operation(first, "task.discuss", {
            "text": "请确认区间端点。", "notify": "requester", "wait": True,
        })
        await fixture.finish(first, session="proof-first")
        await fixture.runtime.reconcile()
        self.assertEqual("waiting_discussion", fixture.runtime._instance(iid)["status"])
        self.assertEqual(0, fixture.runtime._instance(iid)["cycles"])
        self.assertFalse(any(i["instance_id"] == iid for i in fixture.store.host_dispatch_candidates("local")))
        await fixture.error("waiting_discussion", fixture.runtime.prepare_execution(iid, capabilities=CAPS))
        await fixture.error("waiting_discussion", fixture.runtime.restart(iid))

        recipient = await fixture.begin()
        self.assertIn("发问者正在等答复", recipient["prompt"])
        response = await self.operation(recipient, "task.discuss", {
            "text": "两个端点均应纳入。", "reply_to": question["sequence"],
        })
        await fixture.finish(recipient)
        fixture.runtime = Runtime(fixture.config, fixture.state, fixture.tools, fixture.store)
        await fixture.runtime.reconcile()
        self.assertEqual("idle", fixture.runtime._instance(iid)["status"])

        attempt = await fixture.runtime.prepare_execution(iid, capabilities=CAPS)
        self.assertEqual("proof", attempt["step_id"])
        self.assertEqual(first["task_ref"], attempt["task_ref"])
        self.assertEqual({"event_id": question["event_id"], "sequence": question["sequence"],
                          "recipient_role": recipient["role_id"]},
                         attempt["discussion_resume"])
        await fixture.finish(attempt, tokens=0, seconds=0, reason="not_started", session=None, seq=0)
        self.assertEqual("waiting_discussion", fixture.runtime._instance(iid)["status"])
        self.assertIsNone(fixture.store.get_local("message_deliveries", response["record_ids"][0]))

        resumed = await fixture.begin(iid)
        self.assertEqual("proof", resumed["step_id"])
        self.assertEqual(first["task_ref"], resumed["task_ref"])
        self.assertIn("原追问：请确认区间端点。", resumed["prompt"])
        self.assertIn("两个端点均应纳入。", resumed["prompt"])
        self.assertNotIn("discussion_wait", fixture.runtime._instance(iid))
        self.assertEqual(resumed["execution_id"],
                         fixture.store.get_local("message_deliveries", response["record_ids"][0])["execution_id"])
        await fixture.finish(resumed, session="proof-resumed")
        final = await fixture.begin(iid)
        self.assertEqual("finish", final["step_id"])
        self.assertEqual({"action": "resume", "id": "proof-resumed"}, final["session"])
        self.assertNotIn("discussion_resume", final)

    async def test_pending_question_receipt_does_not_dispatch_another_round(self):
        fixture = self.fixture
        iid, first = await self.begin_review()
        pending = []
        local = fixture.state.local_committer

        class DelayedDiscussionCommit:
            async def submit(self, command, operation_id):
                if command.get("action") == "task_discussion":
                    pending.append((copy.deepcopy(command), operation_id))
                    return {"status": "unknown", "operation_id": operation_id}
                return await local.submit(command, operation_id)

        fixture.state.committer = DelayedDiscussionCommit()
        eid = first["execution_id"]
        receipt = await fixture.tools.invoke(
            "task.discuss", {"text": "端点要包括吗？", "notify": "requester", "wait": True},
            fixture.runtime.execution_principal(eid), "discussion-pending-receipt",
            toolset=fixture.runtime.execution_toolset(eid),
        )
        self.assertEqual("unknown", receipt["status"])
        self.assertEqual("settling", (await fixture.finish(first))["status"])
        await fixture.error("settlement_pending", fixture.runtime.prepare_execution(iid, capabilities=CAPS))
        await fixture.error("execution_not_active", fixture.state.call(
            "state.get", first["task_ref"], fixture.runtime.execution_principal(eid),
        ))
        self.assertEqual(1, len(pending))
        confirmed = await local.submit(*pending[0])
        self.assertEqual("committed", confirmed["status"], confirmed)
        await fixture.runtime.reconcile()
        self.assertEqual("waiting_discussion", fixture.runtime._instance(iid)["status"])
        self.assertFalse(any(i["instance_id"] == iid for i in fixture.store.host_dispatch_candidates("local")))
        self.assertEqual(1, len(pending))

    async def test_same_review_step_can_wait_for_multiple_successive_answers(self):
        fixture = self.fixture
        iid, original = await self.begin_review()
        worker = original
        for question_text, answer_text in [
            ("请确认区间端点。", "两个端点均应纳入。"),
            ("是否还须核查空和？", "请写出空和的约定。"),
        ]:
            question = await self.operation(worker, "task.discuss", {
                "text": question_text, "notify": "requester", "wait": True,
            })
            await fixture.finish(worker)
            await fixture.runtime.reconcile()
            self.assertEqual("waiting_discussion", fixture.runtime._instance(iid)["status"])
            await fixture.error("waiting_discussion", fixture.runtime.prepare_execution(iid, capabilities=CAPS))

            author = await fixture.begin()
            await self.operation(author, "task.discuss", {"text": answer_text, "reply_to": question["sequence"]})
            await fixture.finish(author)
            await fixture.runtime.reconcile()
            worker = await fixture.begin(iid)
            self.assertEqual(original["task_ref"], worker["task_ref"])
            self.assertEqual(original["step_id"], worker["step_id"])
            self.assertEqual(question["sequence"], worker["discussion_resume"]["sequence"])
            self.assertIn(answer_text, worker["prompt"])

        await fixture.finish(worker)
        following = await fixture.begin(iid)
        self.assertEqual("finish", following["step_id"])

    async def test_stop_and_restart_expires_old_question_even_if_writer_already_woke(self):
        fixture = self.fixture
        iid, original = await self.begin_review()
        question = await self.operation(original, "task.discuss", {
            "text": "请确认旧编号。", "notify": "requester", "wait": True,
        })
        await fixture.finish(original)
        writer = await fixture.begin()
        self.assertIn("discussion_wake", writer)

        stopped = await fixture.runtime.stop_instance(iid)
        self.assertEqual("closed", stopped["status"])
        await fixture.runtime.restart(iid)
        restarted = await fixture.begin(iid)
        self.assertEqual(original["task_ref"], restarted["task_ref"])
        self.assertGreater(restarted["trigger"]["attempt"], original["trigger"]["attempt"])
        self.assertNotIn("discussion_resume", restarted)

        writer_eid = writer["execution_id"]
        stale_reply = await fixture.tools.invoke(
            "task.discuss", {"text": "旧编号是十。", "reply_to": question["sequence"]},
            fixture.runtime.execution_principal(writer_eid), "discussion-stale-reply",
            toolset=fixture.runtime.execution_toolset(writer_eid),
        )
        self.assertEqual("discussion_question_expired", stale_reply["result"]["error"]["code"], stale_reply)

        next_question = await self.operation(restarted, "task.discuss", {
            "text": "请确认新编号。", "notify": "requester", "wait": True,
        })
        await fixture.finish(restarted)
        self.assertEqual("waiting_discussion", fixture.runtime._instance(iid)["status"])
        await self.operation(writer, "task.discuss", {
            "text": "新编号是二十。", "reply_to": next_question["sequence"],
        })
        resumed = await fixture.begin(iid)
        self.assertEqual(next_question["sequence"], resumed["discussion_resume"]["sequence"])
        self.assertIn("新编号是二十。", resumed["prompt"])
