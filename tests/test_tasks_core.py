"""Core task configuration, state actions, ACL and tool translation tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.state import SQLiteStore, StateService
from cordate.state import tasks as task_state
from cordate.tools import ToolRegistry
from cordate.tools import tasks as task_tools

MATERIAL = "task_items"


def write_yaml(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(value, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def project_docs():
    return {
        "project": {"id": "tasks-core", "name": "任务核心"},
        "agents": {
            "name": "任务核心",
            "deployment": {
                "node_id": "node-a",
                "instance_groups": {
                    "workers": {"character": "worker", "count": 1},
                    "seniors": {"character": "senior", "count": 1},
                    "coordinators": {"character": "coord", "count": 1},
                    "managers": {"character": "manager", "count": 1},
                },
            },
            "tasks": {
                "material": MATERIAL,
                "types": {
                    "review": {
                        "title": "审稿",
                        "description": "独立审核稿件。",
                        "guide": "核对定义与证明。",
                        "assignee": "worker",
                        "dispatch": "claimed",
                        "preemptible": True,
                        "initial_priority": "P1",
                        "create_roles": ["coord", "manager"],
                        "input": {
                            "manuscript": {
                                "type": "record_ref",
                                "required": True,
                                "description": "待审稿件。",
                                "pin": True,
                            },
                            "focus": {
                                "type": "string",
                                "description": "审核重点。",
                            },
                        },
                        "result": {
                            "finding": {
                                "type": "string",
                                "required": True,
                                "description": "审核发现。",
                            },
                            "score": {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": 100,
                                "description": "评分。",
                            },
                        },
                        "outcomes": {
                            "accepted": {
                                "complete": "accepted",
                                "priority": "P0",
                                "require_reason": True,
                            },
                            "revise": {
                                "next": "default",
                                "priority": "P0",
                                "require_reason": True,
                                "require_evidence": True,
                            },
                            "blocked": {"wait": "等待作者"},
                            "escalate": {
                                "transfer": {
                                    "role": "senior",
                                    "dispatch": "assigned",
                                    "stage": "default",
                                },
                                "priority": "P0",
                            },
                        },
                    },
                    "pipeline": {
                        "assignee": "worker",
                        "dispatch": "assigned",
                        "preemptible": True,
                        "initial_priority": "P3",
                        "create_roles": ["coord"],
                        "stages": {
                            "intake": {
                                "title": "受理",
                                "result": {
                                    "note": {
                                        "type": "string",
                                        "required": True,
                                        "description": "受理说明。",
                                    }
                                },
                                "outcomes": {
                                    "approved": {"next": "execute"},
                                    "approved_fast": {
                                        "next": "execute",
                                        "priority": "P0",
                                    },
                                    "rejected": {"complete": "rejected"},
                                },
                            },
                            "execute": {
                                "assignee": "senior",
                                "dispatch": "claimed",
                                "priority": "P2",
                                "result": {
                                    "artifact": {
                                        "type": "string",
                                        "required": True,
                                        "description": "产出。",
                                    }
                                },
                                "outcomes": {
                                    "done": {
                                        "next": "intake",
                                        "require_evidence": True,
                                        "evidence_must_be_written": True,
                                    },
                                    "finish": {"complete": "finished"},
                                    "halted": {"wait": True},
                                    "bounce": {
                                        "transfer": {
                                            "role": "worker",
                                            "dispatch": "assigned",
                                            "stage": "intake",
                                        }
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
        "manuscript": {
            "name": "稿件",
            "kind": "list",
            "initial_status": "draft",
            "status_values": ["draft", "final"],
            "domain_fields": {
                "text": {"type": "string", "required": True, "description": "正文。"}
            },
        },
        "notes": {
            "name": "笔记",
            "kind": "list",
            "domain_fields": {
                "body": {"type": "string", "required": True, "description": "正文。"}
            },
        },
        "worker": {
            "name": "执行者",
            "permissions": {
                "read": {"manuscript": {}, "notes": {}},
                "write": {
                    "manuscript": {"actions": ["update"]},
                    "notes": {"actions": ["append"]},
                },
            },
        },
        "senior": {
            "name": "资深执行者",
            "permissions": {
                "read": {"manuscript": {}, "notes": {}},
                "write": {"notes": {"actions": ["append"]}},
            },
        },
        "coord": {
            "name": "协调者",
            "permissions": {"read": {"manuscript": {}, "notes": {}}},
        },
        "manager": {
            "name": "任务管理员",
            "permissions": {
                "read": {
                    MATERIAL: {"records": "own_or_bound"},
                    "manuscript": {},
                    "notes": {},
                },
                "write": {
                    MATERIAL: {
                        "records": "own_or_bound",
                        "actions": ["append", "update"],
                    }
                },
            },
        },
    }


class TasksCoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "project"
        docs = project_docs()
        write_yaml(self.root / "project.yaml", docs["project"])
        write_yaml(self.root / "agents.yaml", docs["agents"])
        for name in ("manuscript", "notes"):
            write_yaml(self.root / "states" / (name + ".yaml"), docs[name])
        for name in ("worker", "senior", "coord", "manager"):
            write_yaml(self.root / "characters" / (name + ".yaml"), docs[name])
            prompt = self.root / "prompts" / (name + ".md")
            prompt.parent.mkdir(parents=True, exist_ok=True)
            prompt.write_text("Role instructions.", encoding="utf-8")
        self.config = load_project(self.root)
        self.store = SQLiteStore(Path(self.temporary.name) / "state.sqlite3")
        self.state = StateService(self.config, self.store)
        self.counter = 0
        self.operator = Principal(
            self.config.project_id,
            self.config.node_id,
            "operator",
            kind="user",
            subject_id="operator",
            admin=True,
        )

    async def asyncTearDown(self):
        self.store.close()
        self.temporary.cleanup()

    # ------------------------------------------------------------------
    # Fixtures

    def principal(self, role, instance_id=None, execution_id=None):
        return Principal(
            self.config.project_id,
            self.config.node_id,
            role,
            instance_id=instance_id
            or (role + "-" + str(self.counter)),
            execution_id=execution_id,
        )

    async def call(self, principal, tool, arguments, operation_id=None):
        self.counter += 1
        return await self.state.call(
            tool,
            arguments,
            principal,
            operation_id=operation_id or f"op-{self.counter}",
        )

    def committed(self, receipt):
        self.assertEqual("committed", receipt.get("status"), receipt)
        return receipt

    def rejected(self, receipt, code=None):
        self.assertEqual("rejected", receipt.get("status"), receipt)
        if code is not None:
            self.assertEqual(code, receipt["error"]["code"], receipt)
        return receipt

    async def append_record(self, material, domain, principal=None, op=None):
        receipt = await self.call(
            principal or self.operator,
            "state.append",
            {"material": material, "entry": {"domain": domain}},
            op,
        )
        return self.committed(receipt)["result"]["record_ids"][0]

    async def create_task(
        self,
        kind="review",
        *,
        input=None,
        target=None,
        priority=None,
        principal=None,
        op=None,
    ):
        arguments = {"material": MATERIAL, "kind": kind}
        if input is not None:
            arguments["input"] = input
        if target is not None:
            arguments["target"] = target
        if priority is not None:
            arguments["priority"] = priority
        receipt = await self.call(
            principal or self.coord, "state.task_create", arguments, op
        )
        self.committed(receipt)
        record_id = receipt["result"]["record_ids"][0]
        return record_id, self.store.get_record(MATERIAL, record_id)

    async def admit(self, role, record, *, instance_id=None, execution_id=None):
        self.counter += 1
        instance_id = instance_id or f"{role}-instance-{self.counter}"
        execution_id = execution_id or f"{role}-exec-{self.counter}"
        key = task_state.task_key_for_record(MATERIAL, record)
        self.assertIsNotNone(key)
        receipt = await self.state.submit_control_change(
            {
                "kind": "admit",
                "execution_id": execution_id,
                "instance_id": instance_id,
                "node_id": self.config.node_id,
                "role_id": role,
                "owner": "test",
                "task_key": key,
                "task_ref": {"material": MATERIAL, "id": record["id"]},
                "trigger": None,
                "tokens_reservation": 0,
                "seconds_reservation": 0,
                "model_admission": {
                    "model": "test-model",
                    "source": "test",
                    "selection": "registered_host",
                },
            },
            operation_id=f"admit-{execution_id}",
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return Principal(
            self.config.project_id,
            self.config.node_id,
            role,
            instance_id=instance_id,
            execution_id=execution_id,
        )

    async def admit_idle(self, role, instance_id):
        self.counter += 1
        execution_id = f"idle-exec-{self.counter}"
        receipt = await self.state.submit_control_change(
            {
                "kind": "admit",
                "execution_id": execution_id,
                "instance_id": instance_id,
                "node_id": self.config.node_id,
                "role_id": role,
                "owner": "test",
                "tokens_reservation": 0,
                "seconds_reservation": 0,
                "model_admission": {
                    "model": "test-model",
                    "source": "test",
                    "selection": "registered_host",
                },
            },
            operation_id=f"admit-{execution_id}",
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return Principal(
            self.config.project_id,
            self.config.node_id,
            role,
            instance_id=instance_id,
            execution_id=execution_id,
        )

    async def settle(self, principal):
        receipt = await self.state.submit_control_change(
            {
                "kind": "settle",
                "execution_id": principal.execution_id,
                "report_seq": 1,
                "usage": {"tokens": 0, "execution_seconds": 0},
                "finished": True,
                "release_claim": True,
                "release_slot": True,
            },
            operation_id=f"settle-{principal.execution_id}",
        )
        self.assertEqual("committed", receipt["status"], receipt)

    def record(self, record_id):
        return self.store.get_record(MATERIAL, record_id)

    def output(self, finding="ok", **extra):
        return {"finding": finding, **extra}

    # ------------------------------------------------------------------
    # Creation, ACL, ordinary write guard

    async def test_create_acl_read_and_ordinary_state_writes_blocked(self):
        manuscript_id = await self.append_record(
            "manuscript", {"text": "original"}
        )
        self.coord = self.principal("coord", "coord-1")
        record_id, task = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": manuscript_id}, "focus": "proof"},
            target="manuscript",
        )
        self.assertEqual("pending", task["status"])
        self.assertEqual(
            {
                "kind": "review",
                "stage": "default",
                "stage_attempt": 1,
                "priority": "P1",
                "priority_history": [],
                "stage_results": [],
                "assignee": "worker",
                "dispatch": "claimed",
                "preemptible": True,
                "input": {
                    "manuscript": {"material": "manuscript", "id": manuscript_id},
                    "focus": "proof",
                },
                "pins": {
                    "manuscript": {
                        "material": "manuscript",
                        "id": manuscript_id,
                        "revision": 1,
                    }
                },
                "target": "manuscript",
            },
            task["domain"],
        )
        # The creator can read its own authored task via own_or_bound.
        mine = await self.call(self.coord, "state.get", {"material": MATERIAL, "id": record_id})
        self.assertIn("record", mine, mine)
        self.assertEqual(record_id, mine["record"]["id"])
        # A pure assignee not bound to this task cannot read it yet.
        idle_worker = self.principal("worker", "worker-unbound")
        with self.assertRaises(ResearchError) as caught:
            await self.call(
                idle_worker, "state.get", {"material": MATERIAL, "id": record_id}
            )
        self.assertEqual("not_found_or_not_visible", caught.exception.code)
        # Uncommon role outside create_roles is rejected even with an execution.
        bad = await self.call(
            idle_worker,
            "state.task_create",
            {"material": MATERIAL, "kind": "review"},
        )
        self.rejected(bad, "permission_denied")
        # Ordinary state writes are forbidden on the task material.
        for tool, arguments in (
            (
                "state.append",
                {"material": MATERIAL, "entry": {"domain": {"kind": "review"}}},
            ),
            (
                "state.update",
                {"material": MATERIAL, "id": record_id, "fields": {"priority": "P0"}},
            ),
            (
                "state.set_status",
                {"material": MATERIAL, "id": record_id, "status": "completed"},
            ),
            (
                "state.replace",
                {
                    "material": MATERIAL,
                    "id": record_id,
                    "replacement": {"domain": {"kind": "review"}},
                },
            ),
            (
                "state.invalidate",
                {"material": MATERIAL, "id": record_id, "reason": "no"},
            ),
            (
                "state.propose",
                {
                    "material": MATERIAL,
                    "entry": {"domain": {"kind": "review"}},
                },
            ),
        ):
            receipt = await self.call(self.operator, tool, arguments)
            self.rejected(receipt, "invalid_arguments")
        self.assertEqual("pending", self.record(record_id)["status"])
        # Creation priority override and manager update grant.
        manager = self.principal("manager", "manager-1")
        manual_id, manual = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": manuscript_id}},
            priority="P2",
            principal=manager,
        )
        self.assertEqual("P2", manual["domain"]["priority"])
        changed = await self.call(
            manager,
            "state.task_set_priority",
            {
                "material": MATERIAL,
                "id": manual_id,
                "priority": "P0",
                "reason": "urgent",
            },
        )
        self.committed(changed)
        manual = self.record(manual_id)
        self.assertEqual("P0", manual["domain"]["priority"])
        self.assertEqual(1, len(manual["domain"]["priority_history"]))
        history = manual["domain"]["priority_history"][0]
        self.assertEqual(("P2", "P0", "urgent"), (history["from"], history["to"], history["reason"]))
        self.assertTrue(history["at"])

    # ------------------------------------------------------------------
    # Reply contracts and terminal protection

    async def test_reply_validates_stage_result_and_terminates(self):
        manuscript_id = await self.append_record("manuscript", {"text": "draft"})
        self.coord = self.principal("coord", "coord-1")
        record_id, task = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": manuscript_id}}
        )
        worker = await self.admit("worker", task)
        # Bound execution can read the task through bound_record.
        seen = await self.call(worker, "state.get", {"material": MATERIAL, "id": record_id})
        self.assertIn("record", seen, seen)
        self.assertEqual(record_id, seen["record"]["id"])
        # Missing required output, wrong type, unknown field.
        for output in (None, {"finding": 3}, {"finding": "x", "ghost": 1}):
            arguments = {"material": MATERIAL, "id": record_id, "result": "accepted"}
            if output is not None:
                arguments["output"] = output
            receipt = await self.call(worker, "state.task_reply", arguments)
            self.rejected(receipt, "invalid_record")
            self.assertEqual("pending", self.record(record_id)["status"])
            self.assertEqual([], self.record(record_id)["domain"]["stage_results"])
        # accept requires reason before anything is committed.
        missing_reason = await self.call(
            worker,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "accepted",
                "output": self.output(),
            },
        )
        self.rejected(missing_reason, "invalid_arguments")
        self.assertEqual("pending", self.record(record_id)["status"])
        accepted = await self.call(
            worker,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "accepted",
                "output": self.output(score=95),
                "reason": "verified",
            },
        )
        self.committed(accepted)
        done = self.record(record_id)
        self.assertEqual("completed", done["status"])
        self.assertEqual("accepted", done["domain"]["outcome"])
        self.assertEqual("P0", done["domain"]["priority"])
        self.assertEqual(
            [
                {
                    "from": "P1",
                    "to": "P0",
                    "reason": "outcome:accepted",
                    "at": done["domain"]["stage_results"][0]["at"],
                }
            ],
            done["domain"]["priority_history"],
        )
        submitted = done["domain"]["stage_results"][0]
        self.assertEqual("default", submitted["stage"])
        self.assertEqual(1, submitted["attempt"])
        self.assertEqual("accepted", submitted["outcome"])
        self.assertEqual({"finding": "ok", "score": 95}, submitted["result"])
        self.assertEqual("verified", submitted["reason"])
        self.assertEqual(
            {"role_id": "worker", "instance_id": worker.instance_id},
            submitted["actor"],
        )
        self.assertEqual(
            {"complete": "accepted", "priority": "P0", "require_reason": True},
            submitted["transition"],
        )
        # Terminal tasks reject every mutation.
        for tool, arguments in (
            (
                "state.task_reply",
                {
                    "material": MATERIAL,
                    "id": record_id,
                    "result": "accepted",
                    "output": self.output(),
                    "reason": "again",
                },
            ),
            (
                "state.task_set_priority",
                {"material": MATERIAL, "id": record_id, "priority": "P2"},
            ),
            (
                "state.task_resume",
                {"material": MATERIAL, "id": record_id},
            ),
            (
                "state.task_cancel",
                {"material": MATERIAL, "id": record_id, "reason": "late"},
            ),
        ):
            who = worker if tool == "state.task_reply" else self.operator
            receipt = await self.call(who, tool, arguments)
            self.assertEqual("rejected", receipt["status"], receipt)
        self.assertEqual("completed", self.record(record_id)["status"])

    # ------------------------------------------------------------------
    # next / back / wait / resume and priority rules

    async def test_next_attempts_wait_resume_and_priority(self):
        manuscript_id = await self.append_record("manuscript", {"text": "draft"})
        self.coord = self.principal("coord", "coord-1")
        record_id, task = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": manuscript_id}}
        )
        worker = await self.admit("worker", task)
        # revise -> next default: attempt increments, route priority wins.
        first = await self.call(
            worker,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "revise",
                "output": self.output("fix"),
                "reason": "need work",
                "evidence_refs": [
                    {"material": "manuscript", "id": manuscript_id}
                ],
            },
        )
        self.committed(first)
        current = self.record(record_id)
        self.assertEqual("pending", current["status"])
        self.assertEqual("default", current["domain"]["stage"])
        self.assertEqual(2, current["domain"]["stage_attempt"])
        self.assertEqual("P0", current["domain"]["priority"])
        # The previous execution cannot submit a second reply for the new attempt.
        stale = await self.call(
            worker,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "revise",
                "output": self.output("again"),
                "reason": "stale",
                "evidence_refs": [
                    {"material": "manuscript", "id": manuscript_id}
                ],
            },
        )
        self.rejected(stale, "task_not_bound")
        await self.settle(worker)
        worker2 = await self.admit("worker", current)
        second = await self.call(
            worker2,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "revise",
                "output": self.output("second"),
                "reason": "still",
                "evidence_refs": [
                    {"material": "manuscript", "id": manuscript_id}
                ],
            },
        )
        self.committed(second)
        self.assertEqual(3, self.record(record_id)["domain"]["stage_attempt"])
        await self.settle(worker2)
        # wait -> waiting, then resume -> pending, then complete with a fresh execution.
        current = self.record(record_id)
        worker3 = await self.admit("worker", current)
        blocked = await self.call(
            worker3,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "blocked",
                "output": self.output("blocked"),
            },
        )
        self.committed(blocked)
        waiting = self.record(record_id)
        self.assertEqual("waiting", waiting["status"])
        self.assertEqual("等待作者", waiting["domain"]["waiting_reason"])
        await self.settle(worker3)
        # A fresh execution still cannot reply while the task is waiting.
        waiting_worker = await self.admit("worker", waiting)
        before_resume = await self.call(
            waiting_worker,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "accepted",
                "output": self.output(),
                "reason": "nope",
            },
        )
        self.rejected(before_resume, "invalid_status")
        await self.settle(waiting_worker)
        resumed = await self.call(
            self.operator,
            "state.task_resume",
            {"material": MATERIAL, "id": record_id, "reason": "author replied"},
        )
        self.committed(resumed)
        after_resume = self.record(record_id)
        self.assertEqual("pending", after_resume["status"])
        self.assertNotIn("waiting_reason", after_resume["domain"])
        again_resume = await self.call(
            self.operator,
            "state.task_resume",
            {"material": MATERIAL, "id": record_id},
        )
        self.rejected(again_resume, "invalid_status")
        worker4 = await self.admit("worker", after_resume)
        final = await self.call(
            worker4,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "accepted",
                "output": self.output("final"),
                "reason": "done",
            },
        )
        self.committed(final)
        self.assertEqual("completed", self.record(record_id)["status"])

    async def test_multistage_assignee_dispatch_priority_and_back_route(self):
        self.coord = self.principal("coord", "coord-1")
        record_id, task = await self.create_task("pipeline")
        self.assertEqual("P3", task["domain"]["priority"])
        self.assertEqual(("worker", "assigned"), (task["domain"]["assignee"], task["domain"]["dispatch"]))
        worker = await self.admit("worker", task)
        approved = await self.call(
            worker,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "approved",
                "output": {"note": "accepted"},
            },
        )
        self.committed(approved)
        rule1 = self.record(record_id)
        self.assertEqual("pending", rule1["status"])
        self.assertEqual("execute", rule1["domain"]["stage"])
        self.assertEqual(1, rule1["domain"]["stage_attempt"])
        self.assertEqual(("senior", "claimed"), (rule1["domain"]["assignee"], rule1["domain"]["dispatch"]))
        # The target stage priority P2 applies on entering execute.
        self.assertEqual("P2", rule1["domain"]["priority"])
        self.assertEqual(
            "stage:execute", rule1["domain"]["priority_history"][0]["reason"]
        )
        await self.settle(worker)
        senior = await self.admit("senior", rule1)
        # done requires self-written evidence.
        no_evidence = await self.call(
            senior,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "done",
                "output": {"artifact": "result"},
            },
        )
        self.rejected(no_evidence, "invalid_arguments")
        foreign = await self.append_record("notes", {"body": "operator note"})
        foreign_reply = await self.call(
            senior,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "done",
                "output": {"artifact": "result"},
                "evidence_refs": [{"material": "notes", "id": foreign}],
            },
        )
        self.rejected(foreign_reply, "invalid_reference")
        own = await self.append_record(
            "notes", {"body": "senior note"}, principal=senior
        )
        done = await self.call(
            senior,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "done",
                "output": {"artifact": "result"},
                "evidence_refs": [{"material": "notes", "id": own}],
            },
        )
        self.committed(done)
        back = self.record(record_id)
        self.assertEqual("pending", back["status"])
        self.assertEqual("intake", back["domain"]["stage"])
        # intake has appeared once before (attempt 1), so re-entry is attempt 2.
        self.assertEqual(2, back["domain"]["stage_attempt"])
        self.assertEqual(("worker", "assigned"), (back["domain"]["assignee"], back["domain"]["dispatch"]))
        self.assertEqual("P2", back["domain"]["priority"])
        self.assertEqual(2, len(back["domain"]["stage_results"]))
        await self.settle(senior)
        worker2 = await self.admit("worker", back)
        fast = await self.call(
            worker2,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "approved_fast",
                "output": {"note": "fast"},
            },
        )
        self.committed(fast)
        # Route priority overrides the target stage priority.
        reentered = self.record(record_id)
        self.assertEqual("execute", reentered["domain"]["stage"])
        self.assertEqual(2, reentered["domain"]["stage_attempt"])
        self.assertEqual("P0", reentered["domain"]["priority"])
        self.assertEqual(
            "outcome:approved_fast",
            reentered["domain"]["priority_history"][-1]["reason"],
        )
        await self.settle(worker2)
        senior2 = await self.admit("senior", reentered)
        bounced = await self.call(
            senior2,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "bounce",
                "output": {"artifact": "needs rework"},
            },
        )
        self.committed(bounced)
        returned = self.record(record_id)
        self.assertEqual("pending", returned["status"])
        self.assertEqual("intake", returned["domain"]["stage"])
        self.assertEqual(3, returned["domain"]["stage_attempt"])
        self.assertEqual(
            ("worker", "assigned"),
            (returned["domain"]["assignee"], returned["domain"]["dispatch"]),
        )

    # ------------------------------------------------------------------
    # transfer route

    async def test_transfer_keeps_task_identity_and_changes_assignee(self):
        manuscript_id = await self.append_record("manuscript", {"text": "draft"})
        self.coord = self.principal("coord", "coord-1")
        record_id, task = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": manuscript_id}}
        )
        worker = await self.admit("worker", task)
        transferred = await self.call(
            worker,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "escalate",
                "output": self.output("needs senior"),
            },
        )
        self.committed(transferred)
        current = self.record(record_id)
        self.assertEqual("pending", current["status"])
        self.assertEqual("senior", current["domain"]["assignee"])
        self.assertEqual("assigned", current["domain"]["dispatch"])
        self.assertEqual("default", current["domain"]["stage"])
        self.assertEqual(1, current["domain"]["stage_attempt"])
        self.assertEqual("P0", current["domain"]["priority"])
        # Still the same flat task record; no second task exists.
        self.assertEqual(
            1, len([r for r in self.store.list_records(MATERIAL) if r["domain"]["kind"] == "review"])
        )
        stale = await self.call(
            worker,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "accepted",
                "output": self.output(),
                "reason": "late",
            },
        )
        self.rejected(stale, "task_not_bound")
        await self.settle(worker)
        senior = await self.admit("senior", current)
        finished = await self.call(
            senior,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "accepted",
                "output": self.output("done"),
                "reason": "checked",
            },
        )
        self.committed(finished)
        self.assertEqual("completed", self.record(record_id)["status"])

    # ------------------------------------------------------------------
    # evidence / reason / pins

    async def test_require_evidence_evidence_must_be_written_and_pin_conflict(self):
        manuscript_id = await self.append_record("manuscript", {"text": "draft"})
        self.coord = self.principal("coord", "coord-1")
        record_id, task = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": manuscript_id}}
        )
        worker = await self.admit("worker", task)
        for refs in ([], [{"material": "notes", "id": "missing"}]):
            receipt = await self.call(
                worker,
                "state.task_reply",
                {
                    "material": MATERIAL,
                    "id": record_id,
                    "result": "revise",
                    "output": self.output(),
                    "reason": "reason",
                    "evidence_refs": refs,
                },
            )
            self.assertEqual("rejected", receipt["status"], receipt)
        # Valid readable evidence passes require_evidence.
        note = await self.append_record("notes", {"body": "worker note"}, principal=worker)
        passed = await self.call(
            worker,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": record_id,
                "result": "revise",
                "output": self.output(),
                "reason": "reason",
                "evidence_refs": [{"material": "notes", "id": note}],
            },
        )
        self.committed(passed)
        await self.settle(worker)
        # Pinned input reference becomes stale when another writer changes it.
        updated_manuscript = await self.append_record("manuscript", {"text": "second"})
        task2_id, task2 = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": updated_manuscript}}
        )
        moved = await self.call(
            self.operator,
            "state.update",
            {"material": "manuscript", "id": updated_manuscript, "fields": {"text": "moved"}},
        )
        self.committed(moved)
        worker2 = await self.admit("worker", task2)
        stale = await self.call(
            worker2,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": task2_id,
                "result": "accepted",
                "output": self.output(),
                "reason": "ok",
            },
        )
        self.rejected(stale, "conflict")
        await self.settle(worker2)
        # The same execution may advance its own pinned record before replying.
        current_manuscript = self.append_manuscript = await self.append_record(
            "manuscript", {"text": "third"}
        )
        current = self.record(record_id)  # new task below, record variable is unused
        task3_id, task3 = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": current_manuscript}}
        )
        worker3 = await self.admit("worker", task3)
        edited = await self.call(
            worker3,
            "state.update",
            {
                "material": "manuscript",
                "id": current_manuscript,
                "fields": {"text": "edited by worker"},
            },
        )
        self.committed(edited)
        accepted = await self.call(
            worker3,
            "state.task_reply",
            {
                "material": MATERIAL,
                "id": task3_id,
                "result": "accepted",
                "output": self.output(),
                "reason": "ok",
            },
        )
        self.committed(accepted)

    # ------------------------------------------------------------------
    # cancel / manual priority / ACL

    async def test_cancel_and_manual_priority_acl(self):
        manuscript_id = await self.append_record("manuscript", {"text": "draft"})
        self.coord = self.principal("coord", "coord-1")
        manager = self.principal("manager", "manager-1")
        record_id, task = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": manuscript_id}},
            principal=manager,
        )
        # A plain assignee cannot adjust priority.
        worker = self.principal("worker", "worker-1")
        denied = await self.call(
            worker,
            "state.task_set_priority",
            {"material": MATERIAL, "id": record_id, "priority": "P2"},
        )
        self.rejected(denied, "permission_denied")
        # Manager owns the task and has explicit update permission.
        changed = await self.call(
            manager,
            "state.task_set_priority",
            {"material": MATERIAL, "id": record_id, "priority": "P0"},
        )
        self.committed(changed)
        self.assertEqual("P0", self.record(record_id)["domain"]["priority"])
        # Cancellation requires a reason and the update grant.
        coord_task_id, _ = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": manuscript_id}}
        )
        no_update = await self.call(
            self.coord,
            "state.task_cancel",
            {"material": MATERIAL, "id": coord_task_id, "reason": "not needed"},
        )
        self.rejected(no_update, "permission_denied")
        cancelled = await self.call(
            self.operator,
            "state.task_cancel",
            {"material": MATERIAL, "id": coord_task_id, "reason": "not needed"},
        )
        self.committed(cancelled)
        stored = self.record(coord_task_id)
        self.assertEqual("cancelled", stored["status"])
        self.assertEqual("not needed", stored["status_note"]["reason"])
        # A cancelled task is terminal.
        revived = await self.call(
            self.operator,
            "state.task_resume",
            {"material": MATERIAL, "id": coord_task_id},
        )
        self.rejected(revived)

    # ------------------------------------------------------------------
    # task.available / task.claim / delegate translation

    async def test_available_claim_and_tool_translation(self):
        # task.delegate translates new type rules and rejects unknown fields.
        manuscript_id = await self.append_record("manuscript", {"text": "draft"})
        tool, arguments = task_tools.delegate(
            self.config,
            {
                "rule": "review",
                "fields": {
                    "input": {
                        "manuscript": {
                            "material": "manuscript",
                            "id": manuscript_id,
                        }
                    },
                    "target": "m1",
                    "priority": "P2",
                },
            },
        )
        self.assertEqual("state.task_create", tool)
        self.assertEqual("review", arguments["kind"])
        with self.assertRaises(ResearchError) as caught:
            task_tools.delegate(
                self.config, {"rule": "review", "fields": {"ghost": 1}}
            )
        self.assertEqual("invalid_arguments", caught.exception.code)
        # Create two claimed review tasks with different priorities.
        low_id, _ = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": manuscript_id}},
            priority="P3",
            principal=self.operator,
        )
        high_id, _ = await self.create_task(
            input={"manuscript": {"material": "manuscript", "id": manuscript_id}},
            priority="P0",
            principal=self.operator,
        )
        # A transition to a different dispatch mode removes it from claimed pool.
        pipeline_id, _ = await self.create_task(
            "pipeline", principal=self.operator
        )
        # Build an idle resident worker instance with an active unbound execution.
        self.store.put_local(
            "instances",
            "worker-idle",
            {
                "instance_id": "worker-idle",
                "group_id": "workers",
                "role_id": "worker",
                "status": "idle",
                "task_key": None,
                "task_ref": None,
                "trigger": None,
                "current_task": None,
            },
        )
        worker = await self.admit_idle("worker", "worker-idle")
        available = task_tools.available_claimable(self.state, worker, {})
        items = available["items"]
        self.assertEqual([high_id, low_id], [item["record_id"] for item in items])
        self.assertEqual(items[0]["task_id"].startswith("task_"), True)
        self.assertEqual("P0", items[0]["priority"])
        self.assertEqual("review", items[0]["kind"])
        self.assertEqual("default", items[0]["stage"])
        self.assertEqual("worker", items[0]["assignee"])
        self.assertEqual("claimed", items[0]["requirements"]["dispatch"])
        chosen = items[0]
        claimed = await task_tools.claim_passive_task(
            self.state, worker, {"task_id": chosen["task_id"]}, operation_id="claim-1"
        )
        self.assertEqual("committed", claimed["status"], claimed)
        self.assertTrue(claimed["next_round"])
        local = self.store.get_local("instances", "worker-idle")
        expected_key = task_state.task_key_for_record(
            MATERIAL, self.record(high_id)
        )
        self.assertEqual(expected_key, local["task_key"])
        self.assertEqual({"material": MATERIAL, "id": high_id}, local["task_ref"])
        self.assertEqual("task", local["binding_kind"])
        self.assertIsNone(local["trigger"])
        # Shared arbitration happens on the next execution.admit, not in claim.
        self.assertNotIn(expected_key, self.state._control()["claims"])
        # While locally bound the instance cannot list again.
        again = task_tools.available_claimable(self.state, worker, {})
        self.assertEqual("task_already_bound", again["reason"])
        # Management translation accepts direct record ids and encoded ids.
        resolved, translated = task_tools.manage(
            self.state,
            "task.set_priority",
            {"task_id": high_id, "priority": "P1", "reason": "manual"},
        )
        self.assertEqual("state.task_set_priority", resolved)
        self.assertEqual(
            {"material": MATERIAL, "id": high_id, "priority": "P1", "reason": "manual"},
            translated,
        )
        resolved, translated = task_tools.manage(
            self.state, "task.resume", {"task_id": chosen["task_id"]}
        )
        self.assertEqual("state.task_resume", resolved)
        self.assertEqual({"material": MATERIAL, "id": high_id}, translated)

    async def test_registry_exposes_task_tools_by_role_permission(self):
        registry = ToolRegistry(self.config, self.state, self.store)
        worker = self.principal("worker", "worker-reg", "worker-exec")
        worker_tools = registry.resolve_tools(
            self.config.resolve("workers"), worker
        )
        self.assertIn("task.reply", worker_tools.ids)
        self.assertNotIn("task.set_priority", worker_tools.ids)
        self.assertNotIn("task.resume", worker_tools.ids)
        self.assertNotIn("task.cancel", worker_tools.ids)
        manager = self.principal("manager", "manager-reg", "manager-exec")
        manager_tools = registry.resolve_tools(
            self.config.resolve("managers"), manager
        )
        self.assertIn("task.delegate", manager_tools.ids)
        self.assertIn("task.set_priority", manager_tools.ids)
        self.assertIn("task.resume", manager_tools.ids)
        self.assertIn("task.cancel", manager_tools.ids)
        self.assertNotIn("task.reply", manager_tools.ids)


if __name__ == "__main__":
    unittest.main()
