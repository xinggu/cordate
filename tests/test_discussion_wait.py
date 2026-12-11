"""Confirmed discussion replies resume their own held task seat."""

import unittest

from cordate.runtime import Runtime
from cordate.state import SQLiteStore, StateService
from cordate.tools import ToolRegistry

import test_collaboration_scenarios as scenarios
from test_runtime import CAPS


class DiscussionWaitScenarios(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = scenarios.CollaborationScenarios.asyncSetUp
    configure = scenarios.CollaborationScenarios.configure
    call = scenarios.CollaborationScenarios.call
    committed = scenarios.CollaborationScenarios.committed
    rejected = scenarios.CollaborationScenarios.rejected
    submit = scenarios.CollaborationScenarios.submit
    workers = scenarios.CollaborationScenarios.workers
    reply = scenarios.CollaborationScenarios.reply
    resumes = scenarios.CollaborationScenarios.resumes
    post = scenarios.CollaborationScenarios.post
    read_thread = scenarios.CollaborationScenarios.read_thread

    async def question(self, worker, text, *, key=None):
        return self.committed(await self.call(worker, "task.discuss", {
            "text": text, "notify": "requester", "wait": True,
        }, key=key))

    async def answer(self, author, question, text, *, key=None):
        return self.committed(await self.call(author, "task.discuss", {
            "text": text, "reply_to": question["sequence"],
        }, key=key))

    async def waiting_for_reply(self, worker):
        runtime = self.fixture.runtime
        await runtime.reconcile()
        instance = runtime._instance(worker["instance_id"])
        self.assertEqual("waiting_discussion", instance["status"])
        self.assertEqual(worker["task_ref"], instance["task_ref"])
        await self.fixture.error("waiting_discussion", runtime.prepare_execution(worker["instance_id"], capabilities=CAPS))

    async def resume_reviewer(self, worker, answer):
        await self.fixture.runtime.reconcile()
        resumed = await self.fixture.begin(worker["instance_id"])
        self.assertEqual(worker["task_ref"], resumed["task_ref"])
        self.assertEqual(worker["instance_id"], resumed["instance_id"])
        self.assertEqual(worker["trigger"], resumed["trigger"])
        self.assertNotEqual(worker["execution_id"], resumed["execution_id"])
        self.assertIn(answer, resumed["prompt"])
        return resumed

    async def test_parallel_seats_each_need_their_own_addressed_answer(self):
        fixture = self.fixture
        await self.configure({"reviewer": 2, "reader": 1}, {"join": ["reviewer"]}, discussion={"wake": True})
        reference = await self.submit()
        a, b = await self.workers(reference, "reviewer")
        reader, = await self.workers(reference, "reader")
        self.assertNotEqual(a["trigger"]["index"], b["trigger"]["index"])
        first = await self.question(a, "第一个公式能否用于 n=0？")
        second = await self.question(b, "第二个公式采用哪个空和定义？")
        denied = await self.call(a, "task.reply", {"result": "done"})
        self.assertEqual("discussion_reply_pending", self.rejected(denied))
        wrong_author = await self.call(reader, "task.discuss", {
            "text": "我是另一位承办人。", "reply_to": first["sequence"],
        })
        self.assertEqual("discussion_reply_not_addressed", self.rejected(wrong_author))
        await fixture.finish(a)
        await fixture.finish(b)
        await self.waiting_for_reply(a)
        await self.waiting_for_reply(b)
        self.assertEqual("running", fixture.runtime.get_execution(reader["execution_id"])["status"])

        author = await fixture.begin()
        self.assertEqual(first["event_id"], author["discussion_wake"]["event_id"])
        await self.post(author, "讨论里的普通更新和正式答复不同。", notify=b["instance_id"])
        await self.waiting_for_reply(a)
        await self.waiting_for_reply(b)
        a_text = "第一个公式对 n=0 仍成立。"
        await self.answer(author, first, a_text)
        continued_a = await self.resume_reviewer(a, a_text)
        await self.waiting_for_reply(b)
        await self.reply(continued_a, "done")
        await self.waiting_for_reply(b)

        b_text = "第二个公式的空和也取零。"
        await self.answer(author, second, b_text)
        await fixture.finish(author)
        continued_b = await self.resume_reviewer(b, b_text)
        self.assertNotIn(a_text, continued_b["prompt"])
        await self.reply(continued_b, "done")
        await self.resumes(reference)

    async def test_reply_committed_before_question_round_exits_is_not_lost(self):
        fixture = self.fixture
        await self.configure({"reviewer": 1}, {"join": "first"}, discussion={"wake": True})
        reference = await self.submit()
        reviewer, = await self.workers(reference, "reviewer")
        question = await self.question(reviewer, "是否有端点假设？")
        author = await fixture.begin()
        answer = "端点约定已补充。"
        await self.answer(author, question, answer)
        await fixture.finish(author)
        self.assertEqual("running", fixture.runtime.get_execution(reviewer["execution_id"])["status"])
        await fixture.finish(reviewer)
        resumed = await self.resume_reviewer(reviewer, answer)
        await self.reply(resumed, "done")
        await self.resumes(reference)

    async def test_durable_wait_and_duplicate_receipts_do_not_replay_an_answer(self):
        fixture = self.fixture
        await self.configure({"reviewer": 1}, {"join": "first"}, discussion={"wake": True})
        reference = await self.submit()
        reviewer, = await self.workers(reference, "reviewer")
        payload = {"text": "需确认稿件版本。", "notify": "requester", "wait": True}
        first_receipt = await self.call(reviewer, "task.discuss", payload, key="ask-once")
        first = self.committed(first_receipt)
        self.assertEqual(first_receipt, await self.call(reviewer, "task.discuss", payload, key="ask-once"))
        await fixture.finish(reviewer)
        await self.waiting_for_reply(reviewer)

        fixture.store.close()
        fixture.store = SQLiteStore(fixture.root / "db.sqlite3")
        fixture.state = StateService(fixture.config, fixture.store)
        fixture.tools = ToolRegistry(fixture.config, fixture.state, fixture.store)
        fixture.runtime = Runtime(fixture.config, fixture.state, fixture.tools, fixture.store)
        await self.waiting_for_reply(reviewer)
        author = await fixture.begin()
        response_text = "采用正式发表的版本。"
        args = {"text": response_text, "reply_to": first["sequence"]}
        receipt = await self.call(author, "task.discuss", args, key="answer-once")
        self.committed(receipt)
        self.assertEqual(receipt, await self.call(author, "task.discuss", args, key="answer-once"))
        await fixture.finish(author)
        resumed = await self.resume_reviewer(reviewer, response_text)
        posts = await self.read_thread(resumed)
        self.assertEqual([payload["text"], response_text], [item["text"] for item in posts])

        second = await self.question(resumed, "还需核对边界情形。")
        await fixture.finish(resumed)
        await self.waiting_for_reply(reviewer)
        author = await fixture.begin()
        old = await self.call(author, "task.discuss", {
            "text": "这是给前一条追问的补充。", "reply_to": first["sequence"],
        })
        if old["status"] == "completed" and old["result"]["status"] == "committed":
            self.committed(old)
        else:
            self.rejected(old)
        await self.waiting_for_reply(reviewer)
        new_answer = "边界同样适用。"
        await self.answer(author, second, new_answer)
        await fixture.finish(author)
        final = await self.resume_reviewer(reviewer, new_answer)
        self.assertNotIn(response_text, final["prompt"])
        await self.reply(final, "done")
        await self.resumes(reference)

    async def test_identical_question_sequence_on_other_submission_does_not_wake(self):
        fixture = self.fixture
        await self.configure({"reviewer": 1}, {"join": "first"}, discussion={"wake": True})
        fixture.project["deployment"]["instance_groups"]["reviewer"]["max_concurrent"] = 2
        await fixture.reload()
        author_b = await fixture.runtime.spawn("workers")
        first = await self.submit("第一份稿件")
        second = await self.submit("第二份稿件", author=author_b["instance_id"])
        reviewer_a, = await self.workers(first, "reviewer")
        reviewer_b, = await self.workers(second, "reviewer")
        ask_a = await self.question(reviewer_a, "第一份的证明在哪里？")
        ask_b = await self.question(reviewer_b, "第二份的证明在哪里？")
        self.assertEqual(ask_a["sequence"], ask_b["sequence"])
        self.assertNotEqual(ask_a["event_id"], ask_b["event_id"])
        await fixture.finish(reviewer_a)
        await fixture.finish(reviewer_b)
        wake_b = await fixture.begin(author_b["instance_id"])
        await self.answer(wake_b, ask_b, "第二份在附录。")
        await fixture.finish(wake_b)
        await self.resume_reviewer(reviewer_b, "第二份在附录。")
        await self.waiting_for_reply(reviewer_a)

    async def test_wait_mode_requires_target_and_wake_policy(self):
        await self.configure({"reviewer": 1}, {"join": "first"}, discussion=True)
        reference = await self.submit()
        reviewer, = await self.workers(reference, "reviewer")
        self.rejected(await self.call(reviewer, "task.discuss", {"text": "缺少答复者", "wait": True}))
        self.rejected(await self.call(reviewer, "task.discuss", {
            "text": "这个交接未启用唤醒。", "notify": "requester", "wait": True,
        }))
        await self.fixture.finish(reviewer)
        await self.fixture.runtime.reconcile()
        resumed = await self.fixture.begin(reviewer["instance_id"])
        self.assertEqual(reference, resumed["task_ref"])

    async def test_legacy_status_write_cannot_skip_an_outstanding_question(self):
        await self.configure({"reviewer": 1}, {}, discussion={"wake": True})
        reference = await self.submit()
        reviewer, = await self.workers(reference, "reviewer")
        question = await self.question(reviewer, "端点是否包含在命题范围内？")
        held = await self.call(reviewer, "state.set_status", {**reference, "status": "done"})
        self.assertEqual("discussion_reply_pending", self.rejected(held))
        overlapping = await self.call(reviewer, "task.discuss", {
            "text": "本轮已有一条待答问题。", "notify": "requester", "wait": True,
        })
        self.assertEqual("discussion_reply_pending", self.rejected(overlapping))
        await self.fixture.finish(reviewer)
        author = await self.fixture.begin()
        answer = "命题包含端点。"
        await self.answer(author, question, answer)
        await self.fixture.finish(author)
        resumed = await self.resume_reviewer(reviewer, answer)
        self.committed(await self.call(resumed, "state.set_status", {**reference, "status": "done"}))
