"""Multi-agent collaboration through the real SQLite runtime and tool dispatch."""

import unittest

from cordate.runtime import Runtime

import test_runtime
from test_runtime import CAPS, dump


class CollaborationScenarios(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = test_runtime.RuntimeTests()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        self.author = self.fixture.iid
        self.next_call = 0
        self.threads = {}

    async def configure(self, roles, wait, *, discussion=None, require_reason=False):
        fixture = self.fixture
        fixture.notes["status_values"].extend(["revise", "defer"])
        fixture.notes["status_transitions"].extend(
            {"from": ["pending"], "to": result} for result in ("revise", "defer")
        )
        if require_reason:
            fixture.notes["status_requirements"] = {"done": {"reason": True}}
        dump(fixture.root / "states/notes.yaml", fixture.notes)
        for role, count in roles.items():
            dump(fixture.root / f"characters/{role}.yaml", {
                "prompt": "prompts/role.md",
                "permissions": {
                    "read": {"notes": {"records": "bound_record"}},
                    "write": {"notes": {"records": "bound_record", "actions": ["set_status"]}},
                },
            })
            fixture.project["deployment"]["instance_groups"][role] = {
                "character": role, "max_concurrent": count, "model": "test-model", "executor": "api",
                "limits": {"round": {"token_limit": 100}},
            }
        review = {"material": "notes", "where": {"status": "pending"}, "roles": roles}
        if discussion is not None:
            review["discussion"] = discussion
        fixture.project["triggers"] = {"review": review}
        await fixture.flow([
            {"id": "submit"},
            {"id": "resume", "wait_for": {"trigger": "review", "finish_on": ["done"], **wait}},
        ])

    async def call(self, spec, tool, args, *, key=None):
        if key is None:
            self.next_call += 1
            key = f"collaboration-{self.next_call}"
        fixture = self.fixture
        execution_id = spec["execution_id"]
        return await fixture.tools.invoke(
            tool, args, fixture.runtime.execution_principal(execution_id), key,
            toolset=fixture.runtime.execution_toolset(execution_id),
        )

    def committed(self, receipt):
        self.assertEqual("completed", receipt["status"], receipt)
        self.assertEqual("committed", receipt["result"]["status"], receipt)
        return receipt["result"]["result"]

    def rejected(self, receipt):
        if receipt["status"] == "failed":
            error = receipt["error"]
        else:
            self.assertEqual("rejected", receipt["result"]["status"], receipt)
            error = receipt["result"]["error"]
        self.assertTrue(error["code"], receipt)
        return error["code"]

    async def submit(self, body="共同需核查的稿件", *, author=None):
        step = await self.fixture.begin(author)
        receipt = self.committed(await self.call(step, "task.delegate", {
            "rule": "review", "fields": {"body": body},
        }))
        await self.fixture.finish(step)
        await self.fixture.runtime.reconcile()
        record_id = receipt["record_ids"][0]
        if "discussions" in receipt:
            thread, = receipt["discussions"]
            self.threads[record_id] = thread
        return {"material": "notes", "id": record_id}

    async def workers(self, reference, role):
        instances = self.fixture.runtime.list_instances()
        return [
            await self.fixture.begin(instance["instance_id"])
            for instance in instances
            if instance["role_id"] == role and instance.get("task_ref") == reference
            and instance["status"] not in ("closed", "running")
        ]

    async def parked(self):
        fixture = self.fixture
        await fixture.runtime.reconcile()
        self.assertEqual("waiting_feedback", fixture.runtime._instance(self.author)["status"])
        await fixture.error("waiting_feedback", fixture.runtime.prepare_execution(self.author, capabilities=CAPS))

    async def resumes(self, reference, *, status="done", branch="finish_on"):
        await self.fixture.runtime.reconcile()
        spec = await self.fixture.begin()
        self.assertEqual("resume", spec["step_id"])
        feedback = spec["feedback"]
        self.assertEqual(reference, feedback["record"])
        self.assertEqual(status, feedback["status"])
        self.assertEqual(branch, feedback["branch"])
        return spec

    async def reply(self, worker, result):
        return self.committed(await self.call(worker, "task.reply", {"result": result}))

    async def post(self, spec, text, *, notify=None):
        args = {"text": text}
        if notify is not None:
            args["notify"] = notify
        return self.committed(await self.call(spec, "task.discuss", args))

    async def read_thread(self, spec, **args):
        receipt = await self.call(spec, "task.discuss", args)
        self.assertEqual("completed", receipt["status"], receipt)
        return receipt["result"]["messages"]

    async def test_specified_role_waits_for_both_its_seats_while_others_continue(self):
        await self.configure({"proof_reviewer": 2, "copy_editor": 1, "bibliographer": 1},
                             {"join": ["proof_reviewer"]})
        reference = await self.submit()
        reviews = await self.workers(reference, "proof_reviewer")
        editor, = await self.workers(reference, "copy_editor")
        bibliography, = await self.workers(reference, "bibliographer")
        self.assertEqual(2, len(reviews))
        await self.reply(editor, "done")
        await self.fixture.finish(editor)
        await self.parked()
        await self.reply(reviews[0], "done")
        await self.parked()
        await self.reply(reviews[1], "done")
        await self.resumes(reference)
        self.assertEqual("running", self.fixture.runtime.get_execution(bibliography["execution_id"])["status"])

    async def test_specified_roles_can_disagree_and_a_requested_revision_takes_priority(self):
        await self.configure({"proof_reviewer": 1, "copy_editor": 1, "bibliographer": 1}, {
            "join": ["proof_reviewer", "copy_editor"], "repeat_on": ["revise"],
        })
        reference = await self.submit()
        proof, = await self.workers(reference, "proof_reviewer")
        editor, = await self.workers(reference, "copy_editor")
        await self.reply(proof, "revise")
        await self.parked()
        await self.reply(editor, "done")
        resumed = await self.resumes(reference, status="revise", branch="repeat_on")
        self.assertEqual([("proof_reviewer", "revise"), ("copy_editor", "done")], [
            (vote["role"], vote["status"]) for vote in resumed["feedback"]["results"]
        ])

    async def test_first_usable_confirmation_ignores_invalid_unmatched_and_late_outcomes(self):
        await self.configure({"reviewer": 3}, {"join": "first", "repeat_on": ["revise"]},
                             require_reason=True)
        reference = await self.submit()
        a, b, c = await self.workers(reference, "reviewer")
        self.rejected(await self.call(a, "task.reply", {"result": "unlisted_outcome"}))
        self.rejected(await self.call(b, "task.reply", {"result": "done"}))
        await self.parked()
        await self.reply(a, "defer")  # Valid for this material, irrelevant to this Flow.
        await self.parked()
        self.committed(await self.call(b, "task.reply", {
            "result": "revise", "reason": "端点条件需要单独证明。",
        }))
        self.committed(await self.call(c, "task.reply", {
            "result": "done", "reason": "已复核命题与相关计算。",
        }))
        resumed = await self.resumes(reference, status="revise", branch="repeat_on")
        self.assertEqual([{
            "status": "revise", "role": "reviewer", "reason": "端点条件需要单独证明。",
        }], resumed["feedback"]["results"])
        self.assertIn("端点条件需要单独证明。", resumed["prompt"])
        for worker in (b, c):
            self.assertEqual("running", self.fixture.runtime.get_execution(worker["execution_id"])["status"])
        await self.fixture.finish(b)
        await self.fixture.runtime.reconcile()
        self.assertEqual("closed", self.fixture.runtime._instance(b["instance_id"])["status"])

    async def test_majority_counts_distinct_seats_and_has_no_winner_when_tied(self):
        await self.configure({"reviewer": 4}, {"join": "majority", "repeat_on": ["revise"]})
        reference = await self.submit()
        a, b, c, d = await self.workers(reference, "reviewer")
        args = {"result": "done"}
        first = await self.call(a, "task.reply", args, key="seat-a")
        self.committed(first)
        self.assertEqual(first, await self.call(a, "task.reply", args, key="seat-a"))
        self.committed(await self.call(a, "task.reply", args, key="different-request-same-seat"))
        self.rejected(await self.call(a, "task.reply", {"result": "revise"}))
        await self.reply(b, "done")
        await self.parked()  # Two distinct approvals out of four never suffice.
        await self.reply(c, "revise")
        await self.reply(d, "revise")
        await self.parked()

    async def test_majority_of_three_uses_only_current_submission_confirmations(self):
        await self.configure({"reviewer": 3}, {"join": "majority", "repeat_on": ["revise"]})
        reference = await self.submit()
        a, b, c = await self.workers(reference, "reviewer")
        events = (await self.fixture.state.control_snapshot("trigger_events"))["trigger_events"]
        revision = next(event["source_revision"] for event in events.values() if event["source"] == reference)
        stale = await self.call(a, "task.reply", {"result": "done", "expected_revision": revision + 1})
        self.rejected(stale)
        await self.reply(b, "done")
        await self.reply(c, "revise")
        await self.parked()
        await self.reply(a, "done")
        await self.resumes(reference)
        source = await self.fixture.state.call("state.get", reference, self.fixture.operator)
        self.assertEqual("pending", source["record"]["status"])

    async def test_waiting_role_receives_only_readable_evidence_from_selected_result(self):
        fixture = self.fixture
        await self.configure({"reviewer": 2}, {"join": "first"})
        evidence_materials = ("public_evidence", "restricted_evidence")
        reviewer = fixture.config.source_document("characters/reviewer.yaml")
        for material in evidence_materials:
            dump(fixture.root / f"states/{material}.yaml", {
                "kind": "list",
                "domain_fields": {"body": {"type": "string", "description": "证据"}},
            })
            reviewer["permissions"]["read"][material] = {}
        dump(fixture.root / "characters/reviewer.yaml", reviewer)
        fixture.role["permissions"]["read"]["public_evidence"] = {}
        await fixture.reload()

        evidence = []
        for material in evidence_materials:
            receipt = await fixture.state.call("state.append", {
                "material": material, "entry": {"body": "可核对的计算"},
            }, fixture.operator)
            evidence.append({"material": material, "id": receipt["result"]["record_ids"][0]})
        reference = await self.submit()
        winner, _ = await self.workers(reference, "reviewer")
        self.committed(await self.call(winner, "task.reply", {
            "result": "done", "reason": "关键计算与前提已核验。", "evidence_refs": evidence,
        }))
        resumed = await self.resumes(reference)
        self.assertEqual([{
            "status": "done", "role": "reviewer", "reason": "关键计算与前提已核验。", "evidence_refs": evidence[:1],
        }], resumed["feedback"]["results"])
        self.assertIn(evidence[0]["id"], resumed["prompt"])
        self.assertNotIn(evidence[1]["id"], resumed["prompt"])

    async def test_legacy_wait_with_independent_seats_uses_results_only_after_real_exit(self):
        fixture = self.fixture
        await self.configure({"reviewer": 2}, {"repeat_on": ["revise"]})
        dump(fixture.root / "flows/independent.yaml", {"steps": [
            {"id": "submit"}, {"id": "next", "wait_for": {
                "trigger": "review", "join": "first", "finish_on": ["done"],
            }},
        ]})
        await fixture.reload()
        reference = await self.submit()
        first, second = await self.workers(reference, "reviewer")
        await self.reply(first, "done")
        await self.reply(second, "revise")
        await self.parked()
        await fixture.finish(first)
        await self.parked()
        await fixture.finish(second)
        resumed = await self.resumes(reference, status="revise", branch="repeat_on")
        self.assertEqual(["done", "revise"], [vote["status"] for vote in resumed["feedback"]["results"]])
        source = await fixture.state.call("state.get", reference, fixture.operator)
        self.assertEqual("pending", source["record"]["status"])

    async def test_non_vote_status_write_never_wakes_and_a_new_version_blocks_old_votes(self):
        await self.configure({"reviewer": 3}, {"join": "majority"})
        reference = await self.submit()
        a, b, c = await self.workers(reference, "reviewer")
        await self.reply(a, "done")
        self.assertEqual("task_result_required", self.rejected(
            await self.call(b, "state.set_status", {**reference, "status": "done"}),
        ))
        updated = await self.fixture.state.call("state.set_status", {
            **reference, "status": "done",
        }, self.fixture.operator)
        self.assertEqual("committed", updated["status"], updated)
        await self.parked()
        self.rejected(await self.call(c, "task.reply", {"result": "done"}))
        await self.parked()

    async def test_task_discussion_wakes_for_three_rounds_and_keeps_formal_wait(self):
        await self.configure({"reviewer": 1, "bibliographer": 1}, {"join": ["reviewer"]},
                             discussion={"wake": True})
        reference = await self.submit()
        thread = self.threads[reference["id"]]
        reviewer, = await self.workers(reference, "reviewer")
        reader, = await self.workers(reference, "bibliographer")
        await self.parked()

        previous = []
        for question, answer in [
            ("这个引理在哪一页？", "在文献第十页。"),
            ("使用的是哪一个版本？", "使用公开发表的第三版。"),
            ("等号情形是否仍然成立？", "成立，补充了边界计算。"),
        ]:
            await self.post(reviewer, question, notify="requester")
            await self.fixture.runtime.reconcile()
            wake = await self.fixture.begin()
            self.assertEqual(thread, wake["discussion_wake"]["event_id"])
            self.assertNotIn("feedback", wake)
            self.assertNotIn("task.delegate", {tool["id"] for tool in wake["tools"]})
            self.assertNotIn("state.set_status", {tool["id"] for tool in wake["tools"]})
            messages = await self.read_thread(wake)
            self.assertEqual(previous + [question], [post["text"] for post in messages])
            await self.post(wake, answer)
            await self.fixture.finish(wake, output="讨论完毕，继续等待正式审核。")
            await self.parked()
            previous.extend([question, answer])

        posts = await self.read_thread(reader)
        self.assertEqual(previous, [post["text"] for post in posts])
        self.assertEqual(sorted({post["sequence"] for post in posts}), [post["sequence"] for post in posts])
        source = await self.fixture.state.call("state.get", reference, self.fixture.operator)
        self.assertEqual("pending", source["record"]["status"])
        await self.reply(reviewer, "done")
        await self.resumes(reference)

    async def test_discussion_without_wake_and_unrelated_instances_stay_separate(self):
        await self.configure({"reviewer": 1}, {"join": "first"}, discussion=True)
        reference = await self.submit()
        thread = self.threads[reference["id"]]
        reviewer, = await self.workers(reference, "reviewer")
        await self.post(reviewer, "版本的说明还缺发布日期。")
        self.rejected(await self.call(reviewer, "task.discuss", {
            "text": "这个提醒不能唤醒", "notify": "requester",
        }))
        await self.parked()

        another_author = await self.fixture.runtime.spawn("workers")
        unbound = await self.fixture.begin(another_author["instance_id"])
        self.rejected(await self.call(unbound, "task.discuss", {"event_id": thread}))
        self.rejected(await self.call(unbound, "task.discuss", {
            "event_id": thread, "text": "非参与者不应写入此讨论。",
        }))
        visible = await self.read_thread(reviewer)
        self.assertEqual(["版本的说明还缺发布日期。"], [post["text"] for post in visible])
        await self.reply(reviewer, "done")
        resumed = await self.resumes(reference)
        self.assertNotIn("discussion_wake", resumed)

    async def test_committed_wake_survives_runtime_restart_without_replaying_its_receipt(self):
        await self.configure({"reviewer": 1}, {"join": "first"}, discussion={"wake": True})
        fixture = self.fixture
        reference = await self.submit()
        thread = self.threads[reference["id"]]
        reviewer, = await self.workers(reference, "reviewer")

        payload = {"text": "请补充引文的定理编号。", "notify": "requester"}
        receipt = await self.call(reviewer, "task.discuss", payload, key="question-that-survives")
        self.committed(receipt)
        self.assertEqual(receipt, await self.call(reviewer, "task.discuss", payload, key="question-that-survives"))
        await fixture.finish(reviewer)
        fixture.runtime = Runtime(fixture.config, fixture.state, fixture.tools, fixture.store)

        wake = await fixture.begin()
        self.assertEqual(thread, wake["discussion_wake"]["event_id"])
        self.assertEqual([payload["text"]], [post["text"] for post in await self.read_thread(wake)])
        await fixture.finish(wake)
        fixture.runtime = Runtime(fixture.config, fixture.state, fixture.tools, fixture.store)
        await self.parked()

        reviewer, = await self.workers(reference, "reviewer")
        await self.post(reviewer, "另外请核对区间右端点。", notify="requester")
        wake = await fixture.begin()
        self.assertEqual(thread, wake["discussion_wake"]["event_id"])
        older, newer = await self.read_thread(wake)
        self.assertLess(older["sequence"], newer["sequence"])
        self.assertEqual([newer], await self.read_thread(wake, after=older["sequence"]))
        await fixture.finish(wake)
        await self.parked()

    async def test_discussion_history_pages_without_omissions(self):
        await self.configure({"reviewer": 1}, {"join": "first"}, discussion=True)
        reference = await self.submit()
        reviewer, = await self.workers(reference, "reviewer")
        expected = [f"补充材料第 {number} 项" for number in range(1, 44)]
        for text in expected:
            await self.post(reviewer, text)

        first = await self.call(reviewer, "task.discuss", {})
        self.assertEqual("completed", first["status"], first)
        page = first["result"]
        self.assertEqual(expected[:40], [post["text"] for post in page["messages"]])
        second = await self.call(reviewer, "task.discuss", {"after": page["next_after"]})
        self.assertEqual("completed", second["status"], second)
        self.assertEqual(expected[40:], [post["text"] for post in second["result"]["messages"]])
        self.assertNotIn("next_after", second["result"])
        await self.parked()

    async def test_wake_respects_an_explicit_tool_whitelist(self):
        await self.configure({"reviewer": 1}, {"join": "first"}, discussion={"wake": True})
        self.fixture.role["tools"] = ["task.delegate", "state.get"]
        await self.fixture.reload()
        reference = await self.submit()
        reviewer, = await self.workers(reference, "reviewer")
        await self.post(reviewer, "附上建议，但先不必处理。", notify="requester")
        await self.parked()
        await self.reply(reviewer, "done")
        resumed = await self.resumes(reference)
        self.assertNotIn("discussion_wake", resumed)

    async def test_formal_result_takes_priority_when_a_notification_is_pending(self):
        await self.configure({"reviewer": 1}, {"join": "first"}, discussion={"wake": True})
        reference = await self.submit()
        reviewer, = await self.workers(reference, "reviewer")
        await self.post(reviewer, "可选的参考注释已补上。", notify="requester")
        await self.reply(reviewer, "done")

        resumed = await self.resumes(reference)
        self.assertNotIn("discussion_wake", resumed)
        self.assertIn("可选的参考注释已补上。", resumed["prompt"])
