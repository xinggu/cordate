import unittest

from cordate.errors import ResearchError
import test_runtime
from test_runtime import CAPS, dump


class ParallelHandoff(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = test_runtime.RuntimeTests()
        await self.f.asyncSetUp()
        self.author = self.f.iid
        self.material = "notes"
        dump(self.f.root / "states/opinions.yaml", {
            "kind": "list",
            "domain_fields": {
                "body": {"type": "string", "required": True, "description": "意见"},
                "source": {"type": "record_ref", "required": True, "description": "任务来源"},
            },
        })
        author_permissions = self.f.role["permissions"]
        author_permissions["read"]["opinions"] = {}
        self.f.role["tools"] = ["task.delegate", "state.get", "state.query"]
        for role in ("researcher_a", "researcher_b"):
            dump(self.f.root / f"characters/{role}.yaml", {
                "prompt": "prompts/role.md",
                "execution": {"loop": {"max_cycles": 1}},
                "tools": ["state.append", "state.get", "task.reply"],
                "permissions": {
                    "read": {"notes": {"records": "bound_record"}},
                    "write": {"opinions": {"actions": ["append"]}},
                },
            })
            self.f.project["deployment"]["instance_groups"][role] = {
                "character": role, "max_concurrent": 1, "model": "test-model", "executor": "api",
                "limits": {"round": {"token_limit": 100}},
            }
        self.f.project["triggers"] = {
            "review": {
                "material": "notes", "where": {"status": "pending"},
                "roles": {"researcher_a": 1, "researcher_b": 1},
            },
        }
        await self.f.flow([{"id": "send"}, {"id": "collect", "wait_for": {
            "trigger": "review", "finish_on": ["done"],
        }}])

    async def asyncTearDown(self):
        await self.f.asyncTearDown()

    async def call(self, spec, tool, args, key):
        execution_id = spec["execution_id"]
        return await self.f.tools.invoke(
            tool, args, self.f.runtime.execution_principal(execution_id),
            key, toolset=self.f.runtime.execution_toolset(execution_id),
        )

    async def handoff(self, roles=("researcher_a", "researcher_b")):
        author_step = await self.f.begin(caps={**CAPS, "native_goal": False})
        reply = await self.call(author_step, "task.delegate", {
            "rule": "review", "fields": {"body": "共同需核查的命题"},
        }, "dispatch")
        self.assertEqual("committed", reply["result"]["status"])
        reference = {"material": self.material, "id": reply["result"]["result"]["record_ids"][0]}
        self.assertEqual(1, len(self.f.runtime.list_instances()))
        await self.f.finish(author_step)
        await self.f.runtime.reconcile()
        workers = sorted(
            (instance for instance in self.f.runtime.list_instances() if instance["trigger"]),
            key=lambda instance: instance["role_id"],
        )
        self.assertEqual(list(roles), [i["role_id"] for i in workers])
        self.assertTrue(all(i["task_ref"] == reference for i in workers))
        return reference, workers

    async def submit(self, worker, reference, *, multiple=True):
        execution = await self.f.begin(worker["instance_id"], caps={**CAPS, "native_goal": False})
        if multiple:
            rejected = await self.call(execution, "task.reply", {"result": "done"}, "reply-" + worker["role_id"])
            self.assertEqual("task_multiple_results", rejected["error"]["code"])
        result = await self.call(execution, "state.append", {
            "material": "opinions", "entry": {"domain": {
                "source": reference, "body": "意见来自 " + worker["role_id"],
            }},
        }, "append-" + worker["role_id"])
        self.assertEqual("committed", result["result"]["status"], result)
        await self.f.finish(execution)
        await self.f.error("loop_exhausted", self.f.runtime.prepare_execution(worker["instance_id"], capabilities=CAPS))

    async def test_native_waits_all_and_reports_remain_independent(self):
        ref, workers = await self.handoff()
        await self.submit(workers[0], ref)
        status = await self.f.state.call("state.set_status", {**ref, "status": "done"}, self.f.operator)
        self.assertEqual("committed", status["status"], status)
        await self.f.runtime.reconcile()
        self.assertEqual("waiting_feedback", self.f.runtime._instance(self.author)["status"])
        await self.f.error("waiting_feedback", self.f.runtime.prepare_execution(self.author, capabilities=CAPS))
        await self.submit(workers[1], ref)
        await self.f.runtime.reconcile()
        resumed = await self.f.begin(caps={**CAPS, "native_goal": False})
        self.assertEqual("collect", resumed["step_id"])
        reports = await self.f.state.call("state.query", {"material": "opinions"}, self.f.operator)
        self.assertEqual(2, len(reports["items"]))
        for report in reports["items"]:
            self.assertEqual(ref, report["domain"]["source"])

    async def test_any_completion_is_not_a_supported_wait_mode(self):
        path = self.f.root / "flows/cycle.yaml"
        dump(path, {"steps": [{"id": "send"}, {"id": "collect", "wait_for": {
            "trigger": "review", "finish_on": ["done"], "join": "any",
        }}]})
        with self.assertRaises(ResearchError) as e:
            await self.f.reload()
        self.assertEqual("config_invalid", e.exception.code)

    async def test_required_submission_cannot_skip_to_publication(self):
        await self.f.flow([{"id":"send"}, {"id":"collect", "wait_for":{
            "trigger":"review", "finish_on":["done"], "required":True,
        }}, {"id":"publish"}])
        author = await self.f.begin(caps={**CAPS, "native_goal":False})
        self.assertEqual("send", author["step_id"])
        await self.f.finish(author)
        await self.f.runtime.reconcile()
        await self.f.error("feedback_incomplete", self.f.runtime.prepare_execution(self.author, capabilities=CAPS))
        self.assertEqual(0, self.f.runtime._instance(self.author)["step_index"])

    async def mixed_handoff(self):
        role = "literature_agent"
        dump(self.f.root / f"characters/{role}.yaml", {
            "prompt": "prompts/role.md",
            "execution": {"loop": {"max_cycles": 1}},
            "permissions": {
                "read": {"notes": {"records": "bound_record"}},
                "write": {"opinions": {"actions": ["append"]}},
            },
        })
        self.f.project["deployment"]["instance_groups"][role] = {
            "character": role, "max_concurrent": 1, "model": "test-model", "executor": "api",
            "limits": {"round": {"token_limit": 100}},
        }
        self.f.project["triggers"]["literature"] = {
            "material": "notes", "where": {"status": "pending"}, "roles": {role: 1},
        }
        await self.f.reload()
        ref, workers = await self.handoff((role, "researcher_a", "researcher_b"))
        events = (await self.f.state.control_snapshot())["trigger_events"]
        self.assertEqual({"review", "literature"}, {event["trigger_id"] for event in events.values()})
        self.assertTrue(all(event["source"] == ref for event in events.values()))
        result = await self.f.state.call("state.set_status", {**ref, "status": "done"}, self.f.operator)
        self.assertEqual("committed", result["status"], result)
        return ref, workers

    async def test_mixed_handoff_authors_wait_only_for_both_reviewers(self):
        ref, (literature, a, b) = await self.mixed_handoff()
        await self.submit(a, ref)
        writing = await self.f.begin(literature["instance_id"])
        await self.f.runtime.reconcile()
        await self.f.error("waiting_feedback", self.f.runtime.prepare_execution(self.author, capabilities=CAPS))
        await self.submit(b, ref)
        await self.f.runtime.reconcile()
        resumed = await self.f.begin(caps={**CAPS, "native_goal": False})
        self.assertEqual("collect", resumed["step_id"])
        self.assertEqual("running", self.f.runtime.get_execution(writing["execution_id"])["status"])
        self.assertEqual(ref, writing["task_ref"])

    async def test_mixed_handoff_earliest_async_result_cannot_wake_the_author(self):
        ref, (literature, a, b) = await self.mixed_handoff()
        await self.submit(literature, ref, multiple=False)
        await self.f.runtime.reconcile()
        await self.f.error("waiting_feedback", self.f.runtime.prepare_execution(self.author, capabilities=CAPS))
        await self.submit(a, ref)
        await self.submit(b, ref)
        await self.f.runtime.reconcile()
        resumed = await self.f.begin(caps={**CAPS, "native_goal": False})
        self.assertEqual("collect", resumed["step_id"])

    async def test_three_rounds_private_clarification_remain_bound_until_delivered(self):
        dump(self.f.root / "states/user_messages.yaml", {
            "kind": "list", "scope": "node_private", "show_in_web": False,
            "domain_fields": {key: {"type": "string", "description": key, "required": True}
                              for key in ("content", "target_instance_id", "target_node_id", "delivery_mode")},
        })
        self.f.role["permissions"]["read"]["user_messages"] = {}
        for role in ("researcher_a", "researcher_b"):
            dump(self.f.root / f"characters/{role}.yaml", {
                "prompt": "prompts/role.md",
                "tools": ["state.get", "state.append", "agent.peers", "agent.send"],
                "permissions": {
                    "read": {"notes": {"records": "bound_record"}, "user_messages": {}},
                    "write": {"opinions": {"actions": ["append"]},
                              "user_messages": {"actions": ["append"]}},
                },
                "task_completion": {"material": "notes", "status_in": ["done"]},
            })
        await self.f.reload()
        ref, (a, b) = await self.handoff()
        first = await self.f.begin(a["instance_id"])
        not_claimed = await self.call(first, "agent.peers", {}, "before-peer-claims")
        self.assertEqual({"peers": []}, not_claimed["result"])
        ready = await self.f.begin(b["instance_id"])
        peers = await self.call(ready, "agent.peers", {}, "after-peer-claims")
        self.assertEqual({"peers": [{"instance_id": a["instance_id"], "role": a["role_id"]}]}, peers["result"])
        await self.f.finish(ready)
        rounds = [
            (a, b, "请确认前置假设；是否有缺失条件？"),
            (b, a, "需要补上边界约束。"),
            (a, b, "已补边界约束；请核对推导。"),
            (b, a, "边界约束已核对，是否还有第二个约束？"),
            (a, b, "还需核对严格不等式的等号情形。"),
            (b, a, "已核对等号情形，可以交付。"),
        ]
        previous = None
        for index, (sender, receiver, body) in enumerate(rounds):
            running = first if index == 0 else await self.f.begin(sender["instance_id"])
            self.assertEqual(ref, running["task_ref"])
            if previous:
                self.assertIn(previous, running["prompt"])
            if index > 1:
                self.assertNotIn(rounds[index-2][2], running["prompt"])
            peers = await self.call(running, "agent.peers", {}, "peers-" + str(index))
            recipient, = peers["result"]["peers"]
            self.assertEqual({"instance_id": receiver["instance_id"], "role": receiver["role_id"]}, recipient)
            receipt = await self.call(running, "agent.send", {
                "instance_id": recipient["instance_id"], "content": body,
            }, "clarification-" + str(index))
            self.assertEqual("committed", receipt["result"]["status"], receipt)
            if index == 2:
                notice = await self.call(running, "agent.send", {
                    "instance_id": self.author, "content": "核查仍在继续，结论稍后提交。",
                }, "notice-to-parked-author")
                self.assertEqual("committed", notice["result"]["status"], notice)
            await self.f.finish(running)
            await self.f.runtime.reconcile()
            self.assertEqual("waiting_feedback", self.f.runtime._instance(self.author)["status"])
            for worker in (a, b):
                active = self.f.runtime._instance(worker["instance_id"])
                self.assertEqual(ref, active["task_ref"])
                self.assertEqual("idle", active["status"])
            previous = body

        running = await self.f.begin(a["instance_id"])
        self.assertIn(previous, running["prompt"])
        result = await self.call(running, "state.append", {
            "material": "opinions", "entry": {"domain": {
                "source": ref, "body": "交付已核查的完整结果。",
            }},
        }, "delivery")
        self.assertEqual("committed", result["result"]["status"], result)
        await self.f.finish(running)
        finish = await self.f.state.call("state.set_status", {**ref, "status": "done"}, self.f.operator)
        self.assertEqual("committed", finish["status"], finish)
        await self.f.runtime.reconcile()
        resumed = await self.f.begin(caps={**CAPS, "native_goal": False})
        self.assertEqual("collect", resumed["step_id"])
        self.assertIn("核查仍在继续，结论稍后提交。", resumed["prompt"])
