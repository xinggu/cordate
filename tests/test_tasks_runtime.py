"""Runtime dispatch for the task-centric control plane.

These tests drive a real Node, shared StateService, Runtime and tool registry
without a model. They cover dedicated/assigned/claimed binding, priority,
round-boundary preemption/yield and resident workspace persistence while the
legacy trigger/workflow paths remain untouched.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from cordate.app import Node
from cordate.errors import ResearchError

from test_runtime import CAPS


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(value, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


DEFAULT_TOOLS = [
    "state.get",
    "state.query",
    "state.append",
    "state.update",
    "task.reply",
    "task.available",
    "task.claim",
    "workspace.read",
    "workspace.write",
    "workspace.list",
]


class TasksRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.calls = 0

    async def start_node(
        self,
        types,
        *,
        groups=None,
        tools=None,
        material="tasks",
        characters=None,
    ):
        groups = groups or {
            "workers": {
                "character": "worker",
                "count": 1,
                "model": "test-model",
                "executor": "api",
            }
        }
        dump(
            self.root / "project.yaml",
            {
                "id": "task-runtime",
                "name": "任务运行时",
                "problem": "验证任务调度与常驻实例生命周期。",
            },
        )
        dump(
            self.root / "agents.yaml",
            {
                "name": "任务运行时",
                "executors": {"api": {"kind": "custom_api"}},
                "deployment": {
                    "node_id": "node-a",
                    "execution_source": "configured_executor",
                    "instance_groups": groups,
                },
                "tasks": {
                    "material": material,
                    "types": types,
                },
            },
        )
        if characters is None:
            characters = {
                "worker": {
                    "name": "任务执行者",
                    "tools": list(tools or DEFAULT_TOOLS),
                }
            }
        for role_id, character in characters.items():
            dump(
                self.root / f"characters/{role_id}.yaml",
                {
                    "name": character["name"],
                    "tools": list(character.get("tools") or DEFAULT_TOOLS),
                    "permissions": character.get("permissions", {}),
                },
            )
            dump(
                self.root / f"prompts/{role_id}.md",
                f"你是{character['name']}，请按任务记录工作。",
            )
        self.node = await Node(self.root, auto_drive=False).start()
        self.addAsyncCleanup(self.node.close)
        self.runtime = self.node.runtime
        self.state = self.node.state
        self.store = self.node.store
        self.operator = self.node.operator()
        self.material = material

    async def create_task(self, kind, **fields):
        args = {"material": self.material, "kind": kind}
        args.update(fields)
        receipt = await self.state.call("state.task_create", args, self.operator)
        self.assertEqual("committed", receipt["status"], receipt)
        return receipt["result"]["record_ids"][0]

    async def set_priority(self, record_id, priority, reason="test"):
        receipt = await self.state.call(
            "state.task_set_priority",
            {
                "material": self.material,
                "id": record_id,
                "priority": priority,
                "reason": reason,
            },
            self.operator,
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return receipt

    def record(self, record_id):
        return self.store.get_record(self.material, record_id)

    def active_resident(self, group_id="workers"):
        rows = [
            item
            for item in self.runtime.list_instances()
            if item["group_id"] == group_id and item["status"] != "closed"
        ]
        self.assertEqual(1, len(rows), rows)
        return rows[0]

    def active_ephemeral(self):
        return [
            item
            for item in self.runtime.list_instances()
            if item["status"] != "closed"
            and item.get("binding_kind") == "task"
            and item.get("ephemeral")
        ]

    async def start_execution(self, instance_id):
        spec = await self.runtime.prepare_execution(
            instance_id, capabilities=CAPS
        )
        start = await self.runtime.report_execution(
            spec["execution_id"], {"kind": "starting", "report_seq": 0}
        )
        self.assertTrue(start["launch_allowed"], start)
        started = await self.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "started",
                "report_seq": 1,
                "handle": "fixture:" + spec["execution_id"],
            },
        )
        self.assertEqual("running", started["status"], started)
        return spec

    async def finish_execution(self, spec, *, reason="completed"):
        return await self.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "finished",
                "report_seq": 2,
                "reason": reason,
                "ended_confirmed": True,
                "usage": {"tokens": 0, "execution_seconds": 0},
                "session_id": "fixture-session-" + spec["execution_id"],
            },
        )

    async def invoke(self, spec, tool, arguments=None):
        self.calls += 1
        return await self.runtime.tools.invoke(
            tool,
            arguments or {},
            self.runtime.execution_principal(spec["execution_id"]),
            f"{spec['execution_id']}:{tool}:{self.calls}",
            toolset=self.runtime.execution_toolset(spec["execution_id"]),
        )

    async def reply(self, spec, result="done", **extra):
        response = await self.invoke(
            spec, "task.reply", {"result": result, **extra}
        )
        self.assertEqual("completed", response["status"], response)
        self.assertEqual("committed", response["result"]["status"], response)
        return response

    async def test_dedicated_task_spawns_ephemeral_and_closes_on_completion(self):
        await self.start_node(
            {
                "dedicated_task": {
                    "title": "专属核查",
                    "assignee": "worker",
                    "dispatch": "dedicated",
                    "initial_priority": "P1",
                    "preemptible": True,
                    "guide": "先读取输入，再给出结论。",
                    "outcomes": {"done": {"complete": "done"}},
                }
            },
            groups={
                "special": {
                    "character": "worker",
                    "max_concurrent": 1,
                    "model": "test-model",
                    "executor": "api",
                }
            },
        )
        record_id = await self.create_task("dedicated_task")
        await self.runtime.reconcile()
        rows = self.active_ephemeral()
        self.assertEqual(1, len(rows), rows)
        instance = rows[0]
        instance_id = instance["instance_id"]
        self.assertEqual("special", instance["group_id"])
        self.assertEqual("task", instance["binding_kind"])
        self.assertTrue(instance["ephemeral"])
        self.assertEqual("task", instance["close_on"])
        self.assertEqual(
            {"material": self.material, "id": record_id},
            instance["task_ref"],
        )
        expected_key = f"task:{self.material}:{record_id}:default:1"
        self.assertEqual(expected_key, instance["task_key"])
        host_candidates = {
            row["instance_id"]
            for row in self.store.host_dispatch_candidates("local")
        }
        self.assertIn(instance_id, host_candidates)
        from cordate.desktop_plugin import _candidates

        self.assertIn(
            instance_id,
            {row["instance_id"] for row in _candidates([instance])},
        )

        spec = await self.start_execution(instance_id)
        self.assertEqual(
            {"material": self.material, "id": record_id}, spec["task_ref"]
        )
        self.assertEqual("default", spec["task"]["stage"])
        self.assertEqual("P1", spec["task"]["priority"])
        self.assertIn("本轮任务", spec["prompt"])
        self.assertIn(record_id, spec["prompt"])
        self.assertIn("专属核查", spec["prompt"])
        self.assertIn("「P1」", spec["prompt"])
        self.assertIn("「done」", spec["prompt"])
        self.assertIn("先读取输入，再给出结论", spec["prompt"])
        self.assertIn("state.get", spec["prompt"])

        await self.reply(spec, "done")
        await self.finish_execution(spec)
        closed = self.runtime._instance(instance_id)
        self.assertEqual("closed", closed["status"])
        self.assertEqual("task_completed", closed["close_reason"])
        self.assertEqual("completed", self.record(record_id)["status"])
        snapshot = await self.state.control_snapshot()
        self.assertEqual({}, snapshot["claims"])
        self.assertEqual({}, snapshot["slots"])

    async def test_assigned_resident_survives_tasks_and_keeps_workspace(self):
        await self.start_node(
            {
                "assigned_task": {
                    "title": "常驻任务",
                    "assignee": "worker",
                    "dispatch": "assigned",
                    "initial_priority": "P2",
                    "preemptible": True,
                    "outcomes": {"done": {"complete": "done"}},
                }
            }
        )
        first_id = await self.create_task("assigned_task")
        await self.runtime.reconcile()
        instance = self.active_resident()
        instance_id = instance["instance_id"]
        self.assertEqual("task", instance["binding_kind"])
        self.assertEqual(
            {"material": self.material, "id": first_id},
            instance["task_ref"],
        )
        self.assertNotIn("next_run_at", instance)

        first = await self.start_execution(instance_id)
        written = await self.invoke(
            first, "workspace.write", {"path": "notes/plan.txt", "text": "keep"}
        )
        self.assertEqual("completed", written["status"], written)
        await self.reply(first, "done")
        await self.finish_execution(first)

        after_first = self.runtime._instance(instance_id)
        self.assertEqual("idle", after_first["status"])
        self.assertNotIn("binding_kind", after_first)
        self.assertNotIn("task_key", after_first)
        self.assertNotIn("task_ref", after_first)
        self.assertEqual(0, after_first["slot"])
        self.assertEqual(0, after_first["cycles"])
        self.assertEqual("completed", self.record(first_id)["status"])
        snapshot = await self.state.control_snapshot()
        self.assertEqual({}, snapshot["claims"])
        self.assertIn(instance_id, snapshot["slots"])

        # The same resident can still run its ordinary autonomous cycle.
        autonomous = await self.start_execution(instance_id)
        self.assertIsNone(autonomous.get("task_ref"))
        self.assertNotIn("本轮任务", autonomous["prompt"])
        read = await self.invoke(
            autonomous, "workspace.read", {"path": "notes/plan.txt"}
        )
        self.assertEqual("completed", read["status"], read)
        self.assertEqual("keep", read["result"]["text"])
        await self.finish_execution(autonomous)
        after_loop = self.runtime._instance(instance_id)
        self.assertEqual(1, after_loop["cycles"])

        second_id = await self.create_task("assigned_task")
        await self.runtime.reconcile()
        rebound = self.runtime._instance(instance_id)
        self.assertEqual(instance_id, rebound["instance_id"])
        self.assertEqual(
            {"material": self.material, "id": second_id}, rebound["task_ref"]
        )
        second = await self.start_execution(instance_id)
        self.assertIn(second_id, second["prompt"])
        read_again = await self.invoke(
            second, "workspace.read", {"path": "notes/plan.txt"}
        )
        self.assertEqual("keep", read_again["result"]["text"])
        await self.reply(second, "done")
        await self.finish_execution(second)
        final = self.runtime._instance(instance_id)
        self.assertEqual("idle", final["status"])
        self.assertNotIn("binding_kind", final)
        self.assertEqual(1, final["cycles"])

    async def test_claimed_task_available_priority_claim_and_resident_survives(self):
        await self.start_node(
            {
                "claimed_task": {
                    "title": "待领取任务",
                    "assignee": "worker",
                    "dispatch": "claimed",
                    "initial_priority": "P2",
                    "preemptible": True,
                    "outcomes": {"done": {"complete": "done"}},
                }
            }
        )
        lower_id = await self.create_task("claimed_task", priority="P2")
        urgent_id = await self.create_task("claimed_task", priority="P0")
        await self.runtime.reconcile()
        instance = self.active_resident()
        instance_id = instance["instance_id"]
        unbound = await self.start_execution(instance_id)
        available = await self.invoke(unbound, "task.available", {})
        self.assertEqual("completed", available["status"], available)
        items = available["result"]["items"]
        self.assertEqual(
            [urgent_id, lower_id],
            [item["record_id"] for item in items],
        )
        self.assertEqual(["P0", "P2"], [item["priority"] for item in items])

        claimed = await self.invoke(
            unbound, "task.claim", {"task_id": items[0]["task_id"]}
        )
        self.assertEqual("completed", claimed["status"], claimed)
        self.assertEqual("committed", claimed["result"]["status"], claimed)
        local = self.runtime._instance(instance_id)
        self.assertEqual("task", local["binding_kind"])
        self.assertEqual(
            {"material": self.material, "id": urgent_id}, local["task_ref"]
        )
        await self.finish_execution(unbound)
        await self.runtime.reconcile()

        bound = await self.start_execution(instance_id)
        self.assertEqual(
            {"material": self.material, "id": urgent_id}, bound["task_ref"]
        )
        self.assertIn(urgent_id, bound["prompt"])
        await self.reply(bound, "done")
        await self.finish_execution(bound)
        await self.runtime.reconcile()

        final = self.runtime._instance(instance_id)
        self.assertEqual("idle", final["status"])
        self.assertNotIn("binding_kind", final)
        self.assertEqual(0, final["slot"])
        self.assertEqual("completed", self.record(urgent_id)["status"])
        self.assertEqual("pending", self.record(lower_id)["status"])
        snapshot = await self.state.control_snapshot()
        self.assertEqual({}, snapshot["claims"])
        self.assertIn(instance_id, snapshot["slots"])

    async def test_priority_orders_dedicated_tasks_and_stage_reply_updates_it(self):
        await self.start_node(
            {
                "dedicated_plain": {
                    "title": "专属排队",
                    "assignee": "worker",
                    "dispatch": "dedicated",
                    "initial_priority": "P2",
                    "outcomes": {"done": {"complete": "done"}},
                },
                "dedicated_staged": {
                    "title": "阶段优先级",
                    "assignee": "worker",
                    "dispatch": "dedicated",
                    "initial_priority": "P2",
                    "stages": {
                        "first": {
                            "title": "第一阶段",
                            "assignee": "worker",
                            "dispatch": "dedicated",
                            "outcomes": {
                                "next": {"next": "second", "priority": "P0"}
                            },
                        },
                        "second": {
                            "title": "第二阶段",
                            "assignee": "worker",
                            "dispatch": "dedicated",
                            "outcomes": {"done": {"complete": "done"}},
                        },
                    },
                },
            },
            groups={
                "special": {
                    "character": "worker",
                    "max_concurrent": 1,
                    "model": "test-model",
                    "executor": "api",
                }
            },
        )
        priorities = {"P3": None, "P1": None, "P2": None, "P0": None}
        for priority in priorities:
            priorities[priority] = await self.create_task(
                "dedicated_plain", priority=priority
            )
        expected = [
            priorities["P0"],
            priorities["P1"],
            priorities["P2"],
            priorities["P3"],
        ]
        for record_id in expected:
            await self.runtime.reconcile()
            rows = self.active_ephemeral()
            self.assertEqual(1, len(rows), rows)
            self.assertEqual(record_id, rows[0]["task_ref"]["id"])
            spec = await self.start_execution(rows[0]["instance_id"])
            await self.reply(spec, "done")
            await self.finish_execution(spec)
        self.assertEqual([], self.active_ephemeral())

        staged_id = await self.create_task(
            "dedicated_staged", priority="P2"
        )
        await self.runtime.reconcile()
        rows = self.active_ephemeral()
        self.assertEqual(1, len(rows), rows)
        staged_instance = rows[0]["instance_id"]
        first = await self.start_execution(staged_instance)
        self.assertIn("当前阶段：「first」", first["prompt"])
        self.assertIn("优先级：「P2」", first["prompt"])
        await self.reply(first, "next")
        updated = self.record(staged_id)
        self.assertEqual("pending", updated["status"])
        self.assertEqual("second", updated["domain"]["stage"])
        self.assertEqual("P0", updated["domain"]["priority"])
        self.assertTrue(
            any(
                item.get("to") == "P0"
                and item.get("reason") == "outcome:next"
                for item in updated["domain"]["priority_history"]
            ),
            updated["domain"]["priority_history"],
        )
        await self.finish_execution(first)
        await self.runtime.reconcile()

        # The same dedicated instance keeps the next stage and the updated
        # priority at the next scheduling boundary.
        still = self.runtime._instance(staged_instance)
        self.assertEqual("idle", still["status"])
        self.assertEqual("task", still["binding_kind"])
        second = await self.start_execution(staged_instance)
        self.assertIn("当前阶段：「second」", second["prompt"])
        self.assertIn("优先级：「P0」", second["prompt"])
        await self.reply(second, "done")
        await self.finish_execution(second)
        self.assertEqual("completed", self.record(staged_id)["status"])

    async def test_priority_orders_assigned_tasks_on_a_resident(self):
        await self.start_node(
            {
                "assigned_task": {
                    "title": "指派排序",
                    "assignee": "worker",
                    "dispatch": "assigned",
                    "initial_priority": "P2",
                    "outcomes": {"done": {"complete": "done"}},
                }
            }
        )
        priorities = {"P3": None, "P1": None, "P2": None, "P0": None}
        for priority in priorities:
            priorities[priority] = await self.create_task(
                "assigned_task", priority=priority
            )
        expected = [
            priorities["P0"],
            priorities["P1"],
            priorities["P2"],
            priorities["P3"],
        ]
        for record_id in expected:
            await self.runtime.reconcile()
            instance = self.active_resident()
            self.assertEqual(record_id, instance["task_ref"]["id"])
            spec = await self.start_execution(instance["instance_id"])
            self.assertIn(record_id, spec["prompt"])
            await self.reply(spec, "done")
            await self.finish_execution(spec)
        self.assertEqual([], [
            item for item in self.runtime.list_instances()
            if item["status"] == "closed"
        ])
        instance = self.active_resident()
        self.assertNotIn("binding_kind", instance)

    async def test_reply_priority_change_takes_effect_at_next_boundary(self):
        await self.start_node(
            {
                "staged_task": {
                    "title": "降级阶段",
                    "assignee": "worker",
                    "dispatch": "assigned",
                    "initial_priority": "P2",
                    "stages": {
                        "first": {
                            "title": "第一阶段",
                            "assignee": "worker",
                            "dispatch": "assigned",
                            "outcomes": {
                                "next": {"next": "second", "priority": "P3"}
                            },
                        },
                        "second": {
                            "title": "第二阶段",
                            "assignee": "worker",
                            "dispatch": "assigned",
                            "outcomes": {"done": {"complete": "done"}},
                        },
                    },
                },
                "other_task": {
                    "title": "等待任务",
                    "assignee": "worker",
                    "dispatch": "assigned",
                    "initial_priority": "P2",
                    "outcomes": {"done": {"complete": "done"}},
                },
            }
        )
        staged_id = await self.create_task(
            "staged_task", priority="P0"
        )
        other_id = await self.create_task("other_task", priority="P2")
        await self.runtime.reconcile()
        instance = self.active_resident()
        instance_id = instance["instance_id"]
        self.assertEqual(staged_id, instance["task_ref"]["id"])
        first = await self.start_execution(instance_id)
        await self.reply(first, "next")
        await self.finish_execution(first)
        await self.runtime.reconcile()

        lowered = self.record(staged_id)
        self.assertEqual("pending", lowered["status"])
        self.assertEqual("second", lowered["domain"]["stage"])
        self.assertEqual("P3", lowered["domain"]["priority"])
        reassigned = self.runtime._instance(instance_id)
        self.assertEqual(other_id, reassigned["task_ref"]["id"])

        other = await self.start_execution(instance_id)
        await self.reply(other, "done")
        await self.finish_execution(other)
        await self.runtime.reconcile()
        resumed = self.runtime._instance(instance_id)
        self.assertEqual(staged_id, resumed["task_ref"]["id"])

    async def test_preemptible_resident_yields_at_boundary_and_task_resumes(self):
        await self.start_node(
            {
                "assigned_task": {
                    "title": "可抢占任务",
                    "assignee": "worker",
                    "dispatch": "assigned",
                    "initial_priority": "P2",
                    "preemptible": True,
                    "outcomes": {"done": {"complete": "done"}},
                }
            }
        )
        low_id = await self.create_task("assigned_task", priority="P2")
        await self.runtime.reconcile()
        instance = self.active_resident()
        instance_id = instance["instance_id"]
        self.assertEqual(low_id, instance["task_ref"]["id"])
        low_exec = await self.start_execution(instance_id)

        urgent_id = await self.create_task("assigned_task", priority="P3")
        await self.set_priority(urgent_id, "P0", "urgent")
        # Still inside the low-priority round: no mid-round swap.
        self.assertEqual(
            low_id, self.runtime._instance(instance_id)["task_ref"]["id"]
        )
        await self.finish_execution(low_exec)
        await self.runtime.reconcile()

        switched = self.runtime._instance(instance_id)
        self.assertEqual("task", switched["binding_kind"])
        self.assertEqual(urgent_id, switched["task_ref"]["id"])
        snapshot = await self.state.control_snapshot()
        self.assertEqual({}, snapshot["claims"])
        self.assertIn(instance_id, snapshot["slots"])
        low_record = self.record(low_id)
        self.assertEqual("pending", low_record["status"])
        self.assertEqual("default", low_record["domain"]["stage"])
        self.assertEqual(1, low_record["domain"]["stage_attempt"])

        urgent_exec = await self.start_execution(instance_id)
        await self.reply(urgent_exec, "done")
        await self.finish_execution(urgent_exec)
        await self.runtime.reconcile()
        resumed = self.runtime._instance(instance_id)
        self.assertEqual(low_id, resumed["task_ref"]["id"])
        resumed_exec = await self.start_execution(instance_id)
        self.assertIn(low_id, resumed_exec["prompt"])
        await self.reply(resumed_exec, "done")
        await self.finish_execution(resumed_exec)
        self.assertEqual("completed", self.record(low_id)["status"])
        self.assertEqual("completed", self.record(urgent_id)["status"])

    async def test_nonpreemptible_resident_keeps_current_task(self):
        await self.start_node(
            {
                "fixed_task": {
                    "title": "不可抢占任务",
                    "assignee": "worker",
                    "dispatch": "assigned",
                    "initial_priority": "P2",
                    "preemptible": False,
                    "outcomes": {"done": {"complete": "done"}},
                },
                "urgent_task": {
                    "title": "高优先级任务",
                    "assignee": "worker",
                    "dispatch": "assigned",
                    "initial_priority": "P0",
                    "preemptible": True,
                    "outcomes": {"done": {"complete": "done"}},
                },
            }
        )
        fixed_id = await self.create_task("fixed_task", priority="P2")
        await self.runtime.reconcile()
        instance = self.active_resident()
        instance_id = instance["instance_id"]
        fixed_exec = await self.start_execution(instance_id)
        urgent_id = await self.create_task("urgent_task", priority="P0")
        await self.finish_execution(fixed_exec)
        await self.runtime.reconcile()

        held = self.runtime._instance(instance_id)
        self.assertEqual(fixed_id, held["task_ref"]["id"])
        self.assertEqual("pending", self.record(urgent_id)["status"])
        second = await self.start_execution(instance_id)
        self.assertIn(fixed_id, second["prompt"])
        await self.reply(second, "done")
        await self.finish_execution(second)
        await self.runtime.reconcile()
        next_task = self.runtime._instance(instance_id)
        self.assertEqual(urgent_id, next_task["task_ref"]["id"])
        self.assertEqual("completed", self.record(fixed_id)["status"])

    async def test_transfer_unbinds_old_role_and_new_role_resident_takes_over(self):
        await self.start_node(
            {
                "handoff": {
                    "title": "跨角色交接",
                    "assignee": "worker",
                    "dispatch": "assigned",
                    "initial_priority": "P2",
                    "stages": {
                        "draft": {
                            "title": "起草",
                            "assignee": "worker",
                            "dispatch": "assigned",
                            "outcomes": {
                                "submit": {
                                    "transfer": {
                                        "role": "reviewer",
                                        "stage": "review",
                                    }
                                }
                            },
                        },
                        "review": {
                            "title": "审阅",
                            "assignee": "reviewer",
                            "dispatch": "assigned",
                            "outcomes": {"done": {"complete": "done"}},
                        },
                    },
                }
            },
            groups={
                "workers": {
                    "character": "worker",
                    "count": 1,
                    "model": "test-model",
                    "executor": "api",
                },
                "reviewers": {
                    "character": "reviewer",
                    "count": 1,
                    "model": "test-model",
                    "executor": "api",
                },
            },
            characters={
                "worker": {
                    "name": "起草者",
                    "tools": ["state.get", "task.reply"],
                },
                "reviewer": {
                    "name": "审阅者",
                    "tools": ["state.get", "task.reply"],
                },
            },
        )
        record_id = await self.create_task("handoff")
        await self.runtime.reconcile()
        worker = self.active_resident("workers")
        reviewer = self.active_resident("reviewers")
        self.assertEqual(record_id, worker["task_ref"]["id"])
        self.assertIsNone(reviewer.get("task_ref"))
        self.assertIsNone(reviewer.get("binding_kind"))

        draft = await self.start_execution(worker["instance_id"])
        self.assertIn("当前阶段：「draft」", draft["prompt"])
        await self.reply(draft, "submit")
        await self.finish_execution(draft)
        await self.runtime.reconcile()

        worker_after = self.runtime._instance(worker["instance_id"])
        self.assertEqual("idle", worker_after["status"])
        self.assertNotIn("binding_kind", worker_after)
        self.assertNotIn("task_ref", worker_after)
        reviewer_after = self.runtime._instance(reviewer["instance_id"])
        self.assertEqual("task", reviewer_after["binding_kind"])
        self.assertEqual(record_id, reviewer_after["task_ref"]["id"])

        review = await self.start_execution(reviewer["instance_id"])
        self.assertIn("当前阶段：「review」", review["prompt"])
        await self.reply(review, "done")
        await self.finish_execution(review)
        await self.runtime.reconcile()
        self.assertEqual("completed", self.record(record_id)["status"])
        self.assertEqual(
            "idle", self.runtime._instance(reviewer["instance_id"])["status"]
        )
        snapshot = await self.state.control_snapshot()
        self.assertEqual({}, snapshot["claims"])
        self.assertIn(worker["instance_id"], snapshot["slots"])
        self.assertIn(reviewer["instance_id"], snapshot["slots"])

    async def test_rejected_dedicated_admission_closes_temporary_instance(self):
        await self.start_node(
            {
                "dedicated_task": {
                    "title": "专属抢占测试",
                    "assignee": "worker",
                    "dispatch": "dedicated",
                    "initial_priority": "P2",
                    "outcomes": {"done": {"complete": "done"}},
                }
            },
            groups={
                "special": {
                    "character": "worker",
                    "max_concurrent": 1,
                    "model": "test-model",
                    "executor": "api",
                }
            },
        )
        record_id = await self.create_task("dedicated_task")
        await self.runtime.reconcile()
        rows = self.active_ephemeral()
        self.assertEqual(1, len(rows), rows)
        instance = rows[0]
        task_key = instance["task_key"]
        # Simulate another node having won the shared claim before admission.
        fake_execution = "exec_other_claimant"
        fake_instance = "instance_other_claimant"
        admit = {
            "kind": "admit",
            "execution_id": fake_execution,
            "instance_id": fake_instance,
            "node_id": "node-a",
            "role_id": "worker",
            "owner": "other-node",
            "task_key": task_key,
            "task_ref": {"material": self.material, "id": record_id},
            "trigger": None,
            "tokens_reservation": 0,
            "seconds_reservation": 0,
            "project_concurrency_limit": None,
            "config_version": self.node.config.version,
            "model_admission": {
                "model": "test-model",
                "source": "test-controller",
                "selection": "registered_host",
            },
        }
        receipt = await self.state.submit_control_change(
            admit, operation_id="fake_other_admit"
        )
        self.assertEqual("committed", receipt["status"], receipt)
        with self.assertRaises(ResearchError) as caught:
            await self.runtime.prepare_execution(
                instance["instance_id"], capabilities=CAPS
            )
        self.assertEqual("admission_rejected", caught.exception.code)
        await self.runtime.reconcile()
        closed = self.runtime._instance(instance["instance_id"])
        self.assertEqual("closed", closed["status"])
        self.assertEqual("task_admission_rejected", closed["close_reason"])
        self.assertNotIn("pending_release", closed)
        snapshot = await self.state.control_snapshot()
        self.assertNotIn(instance["instance_id"], snapshot["slots"])
        # The other claimant still owns the task claim; release the synthetic
        # fixture so the node can close cleanly.
        await self.state.submit_control_change(
            {
                "kind": "release_task_claim",
                "instance_id": fake_instance,
                "task_key": task_key,
                "node_id": "node-a",
                "role_id": "worker",
            },
            operation_id="cleanup_fake_claim",
        )

    async def test_coordinator_dispatches_task_contract_types_idempotently(self):
        from cordate.coordinator import dispatch_research_task

        await self.start_node(
            {
                "pooled_task": {
                    "title": "池化任务",
                    "assignee": "worker",
                    "dispatch": "claimed",
                    "initial_priority": "P1",
                    "create_roles": ["worker"],
                    "outcomes": {"done": {"complete": "done"}},
                }
            }
        )
        payload = {
            "rule": "pooled_task",
            "fields": {"input": {}, "priority": "P0"},
        }
        first = await dispatch_research_task(
            self.node, payload, operation_id="dispatch-task-contract-1"
        )
        self.assertEqual("committed", first["status"], first)
        self.assertEqual({"mode": "claimed"}, first["dispatch"])
        queried = await self.state.call(
            "state.query", {"material": self.material}, self.operator
        )
        self.assertEqual(1, len(queried["items"]))
        self.assertEqual("P0", queried["items"][0]["domain"]["priority"])
        again = await dispatch_research_task(
            self.node, payload, operation_id="dispatch-task-contract-1"
        )
        self.assertEqual(first["receipt"], again["receipt"])


if __name__ == "__main__":
    unittest.main()
