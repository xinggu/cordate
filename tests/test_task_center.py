"""Read-model tests for the read-only task center projection."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.state.triggers import slot_key
from cordate.task_center import (
    NORMALIZED_STATES,
    decode_task_id,
    eligibility_preview,
    encode_task_id,
    normalize_status,
    task_center_detail,
    task_center_page,
)

import test_runtime
from test_runtime import CAPS, dump


def _db_snapshot(store):
    db = store.db

    def rows(sql):
        return [tuple(row) for row in db.execute(sql).fetchall()]

    return {
        "operations": rows(
            "SELECT id,digest,command,receipt FROM operations ORDER BY id"
        ),
        "shared": rows("SELECT key,value FROM shared ORDER BY key"),
        "local": rows("SELECT namespace,key,value FROM local ORDER BY namespace,key"),
        "records": rows(
            "SELECT material,owner,id,revision,body FROM records "
            "ORDER BY material,owner,id"
        ),
    }


class TaskCenterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        case = self.case = test_runtime.RuntimeTests()
        await case.asyncSetUp()
        self.addAsyncCleanup(case.asyncTearDown)
        self.root = case.root
        self.store = case.store
        self.state = case.state
        self.runtime = case.runtime
        self.operator = Principal(
            self.case.config.project_id,
            self.case.config.node_id,
            "operator",
            kind="user",
            subject_id="operator",
            admin=True,
        )

    # -- helpers ---------------------------------------------------------

    def verifier_role(self, *, write=False, capabilities=None, name="Verifier"):
        permissions = {"read": {"notes": {}}}
        if write:
            permissions["write"] = {
                "notes": {"records": "bound_record", "actions": ["set_status"]}
            }
        document = {
            "name": name,
            "prompt": "prompts/role.md",
            "permissions": permissions,
        }
        if capabilities is not None:
            document["capabilities"] = list(capabilities)
        return document

    @staticmethod
    def group(
        role="verifier",
        *,
        max_concurrent=2,
        count=None,
        capabilities=None,
        claimable=None,
    ):
        document = {
            "character": role,
            "model": "test-model",
            "executor": "api",
        }
        if count is not None:
            document["count"] = count
        else:
            document["max_concurrent"] = max_concurrent
        if capabilities is not None:
            document["capabilities"] = list(capabilities)
        if claimable is not None:
            document["claimable"] = claimable
        return document

    @staticmethod
    def field(kind="string", description="field"):
        if kind == "array":
            return {"type": "array", "items": "string", "description": description}
        return {"type": kind, "description": description}

    async def configure(
        self,
        *,
        triggers=None,
        roles=None,
        groups=None,
        notes_fields=None,
        statuses=None,
        transitions=None,
        researcher_read=None,
        extra_states=None,
    ):
        case = self.case
        if triggers is not None:
            case.project["triggers"] = copy.deepcopy(triggers)
        if groups:
            case.project["deployment"]["instance_groups"].update(copy.deepcopy(groups))
        for name, document in (roles or {}).items():
            dump(case.root / f"characters/{name}.yaml", document)
        for name, document in (extra_states or {}).items():
            dump(case.root / f"states/{name}.yaml", document)
        if researcher_read:
            case.role.setdefault("permissions", {}).setdefault("read", {}).update(
                copy.deepcopy(researcher_read)
            )
        if notes_fields:
            case.notes["domain_fields"].update(copy.deepcopy(notes_fields))
        if statuses is not None:
            case.notes["status_values"] = list(statuses)
        if transitions is not None:
            case.notes["status_transitions"] = copy.deepcopy(transitions)
        dump(case.root / "states/notes.yaml", case.notes)
        dump(case.root / "project.yaml", case.project)
        await case.reload()
        self.config = case.config
        self.state = case.state
        self.runtime = case.runtime

    async def append_note(self, *, body="body", title=None, lane=None, extra=None, material="notes"):
        domain = {}
        if body is not None:
            domain["body"] = body
        if title is not None:
            domain["title"] = title
        if lane is not None:
            domain["lane"] = lane
        domain.update(extra or {})
        receipt = await self.state.call(
            "state.append",
            {
                "material": material,
                "entry": {"record_type": "item", "domain": domain},
            },
            self.operator,
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return {"material": material, "id": receipt["result"]["record_ids"][0]}

    def page(self, *, principal=None, **kwargs):
        return task_center_page(
            self.state,
            self.runtime,
            principal=principal or self.operator,
            **kwargs,
        )

    def detail(self, task, *, principal=None):
        task_id = task if isinstance(task, str) else encode_task_id(
            task["material"], task["id"]
        )
        return task_center_detail(
            self.state,
            self.runtime,
            principal=principal or self.operator,
            task_id=task_id,
        )

    async def bound_instance(self, ref):
        await self.runtime.reconcile()
        for row in self.runtime.list_instances(include_history=False):
            if row.get("task_ref") == ref and row.get("status") == "idle":
                return row
        self.fail(f"No idle bound instance for {ref}")

    async def begin(self, instance_id):
        return await self.case.begin(instance_id, caps=CAPS)

    async def reply(self, spec, result, operation_id):
        runtime = self.runtime
        execution_id = spec["execution_id"]
        receipt = await self.case.tools.invoke(
            "task.reply",
            {"result": result},
            runtime.execution_principal(execution_id),
            operation_id,
            toolset=runtime.execution_toolset(execution_id),
        )
        self.assertEqual("completed", receipt["status"], receipt)
        self.assertEqual("committed", receipt["result"]["status"], receipt)
        return receipt

    def event(self, event_id="e1", roles=None, **extra):
        value = {
            "id": event_id,
            "trigger_id": "rule",
            "source": {"material": "notes", "id": "r1"},
            "source_revision": 1,
            "source_state": "active",
            "roles": dict(roles or {"researcher": 1}),
            "closed": {},
        }
        value.update(extra)
        return value

    # -- identifiers -----------------------------------------------------

    def test_task_id_roundtrip_is_url_safe_and_validated(self):
        encoded = encode_task_id("notes", "record-1")
        self.assertTrue(encoded.startswith("task_"))
        self.assertNotIn("+", encoded)
        self.assertNotIn("/", encoded)
        self.assertFalse(encoded.endswith("="))
        self.assertEqual(("notes", "record-1"), decode_task_id(encoded))

        unicode_id = encode_task_id("材料", "记录-α")
        self.assertEqual(("材料", "记录-α"), decode_task_id(unicode_id))
        padded = encoded + "=" * (-len(encoded) % 4)
        self.assertEqual(("notes", "record-1"), decode_task_id(padded))
        self.assertEqual(("notes", "record-1"), decode_task_id(encoded + "===="))

        for bad in (None, "", "task_", "task_!!!!", "notes:record-1", 123):
            with self.assertRaises(ResearchError) as caught:
                decode_task_id(bad)
            self.assertEqual("invalid_task_id", caught.exception.code)
        with self.assertRaises(ResearchError):
            encode_task_id("", "record-1")

    # -- grouping and task view -----------------------------------------

    async def test_multiple_events_for_one_source_group_into_one_task(self):
        await self.configure(
            triggers={
                "rule_one": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"researcher": 1},
                },
                "rule_two": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"researcher": 2},
                },
            },
            notes_fields={"title": self.field(description="Task title")},
        )
        first = await self.append_note(body="ignored", title="  First   task\n title  ")
        blank = await self.append_note(body="   ")

        page = self.page()
        self.assertEqual(2, page["summary"]["total"])
        self.assertEqual(2, len(page["items"]))
        by_record = {item["source"]["record_id"]: item for item in page["items"]}

        item = by_record[first["id"]]
        self.assertEqual("First task title", item["title"])
        self.assertEqual("field", item["title_source"])
        self.assertEqual("First task title", item["summary"])
        self.assertEqual("task", item["kind"])
        self.assertEqual("研究任务", item["kind_label"])
        self.assertEqual(["rule_one", "rule_two"], item["source"]["rule_ids"])
        self.assertEqual(2, item["occurrences_count"])
        self.assertEqual(3, item["assignments_count"])
        self.assertEqual([{"id": "researcher", "label": "researcher"}], item["roles"])
        self.assertEqual(
            {"mode": "active_trigger", "claim_state": None}, item["dispatch"]
        )
        self.assertEqual("pending", item["normalized_status"])
        self.assertEqual("awaiting_claim", item["status_reason_code"])
        self.assertEqual(0, item["active_executions"])
        self.assertEqual([], item["actions"])

        blank_item = by_record[blank["id"]]
        self.assertEqual("fallback", blank_item["title_source"])
        self.assertEqual(f"notes · {blank['id']}", blank_item["title"])
        self.assertIsNone(blank_item["summary"])

        detail = self.detail(first)
        self.assertEqual(
            {"mode": "active_trigger", "claim_state": None}, detail["dispatch"]
        )
        self.assertEqual(2, len(detail["occurrences"]))
        seats = sorted(
            (seat["role_id"], seat["index"], seat["label"])
            for occurrence in detail["occurrences"]
            for seat in occurrence["seats"]
        )
        self.assertEqual(
            [
                ("researcher", 0, "researcher:0"),
                ("researcher", 0, "researcher:0"),
                ("researcher", 1, "researcher:1"),
            ],
            seats,
        )
        for occurrence in detail["occurrences"]:
            for seat in occurrence["seats"]:
                self.assertEqual(
                    slot_key(occurrence["occurrence_id"], seat["role_id"], seat["index"]),
                    seat["task_key"],
                )

    # -- pure status normalization --------------------------------------

    def test_normalize_status_pure_status_rules(self):
        key = slot_key("e1", "researcher", 0)

        result = normalize_status(
            {"record_state": "void", "status": "pending"}, [self.event()]
        )
        self.assertEqual("cancelled", result["normalized"])
        self.assertEqual("cancelled", result["outcome"])
        self.assertEqual("record_void", result["reason_code"])

        result = normalize_status(
            {"record_state": "active", "status": "pending"}, [self.event()]
        )
        self.assertEqual("pending", result["normalized"])
        self.assertEqual("awaiting_claim", result["reason_code"])
        self.assertEqual(1, result["counts_by_status"]["pending"])

        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event()],
            claims={key: {"instance_id": "i1", "node_id": "n", "role_id": "researcher"}},
        )
        self.assertEqual("active", result["normalized"])
        self.assertEqual("claim_active", result["reason_code"])

        shared = {
            "execution_id": "x",
            "task_key": key,
            "role_id": "researcher",
            "finished": False,
            "fenced": False,
        }
        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event()],
            executions=[shared],
        )
        self.assertEqual("active", result["normalized"])
        self.assertEqual("execution_active", result["reason_code"])

        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event()],
            executions=[shared],
            local_executions={"x": {"status": "running"}},
        )
        self.assertEqual("active", result["normalized"])

        # A restarted local execution marked unknown surfaces even with a claim
        # and an unfinalized shared grant.
        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event()],
            claims={key: {"instance_id": "i1", "role_id": "researcher"}},
            executions=[shared],
            local_executions={"x": {"status": "unknown"}},
        )
        self.assertEqual("needs_attention", result["normalized"])
        self.assertEqual("execution_unknown", result["reason_code"])

        waiting_instance = {
            "instance_id": "i1",
            "role_id": "researcher",
            "status": "waiting_feedback",
            "trigger": {"event_id": "e1", "index": 0, "attempt": 0},
        }
        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event()],
            instances=[waiting_instance],
        )
        self.assertEqual("waiting", result["normalized"])
        self.assertEqual("waiting_feedback", result["reason_code"])

        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event()],
            instances=[{**waiting_instance, "status": "feedback_incomplete"}],
        )
        self.assertEqual("needs_attention", result["normalized"])
        self.assertEqual("feedback_incomplete", result["reason_code"])

        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event()],
            instances=[{**waiting_instance, "status": "idle"}],
            driver_blocks={"i1"},
        )
        self.assertEqual("needs_attention", result["normalized"])
        self.assertEqual("driver_blocked", result["reason_code"])

        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event(closed={"researcher:0": {"attempt": 0}})],
        )
        self.assertEqual("unknown", result["normalized"])
        self.assertEqual("closed_without_result", result["reason_code"])

        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event(superseded=True)],
        )
        self.assertEqual("cancelled", result["normalized"])
        self.assertEqual("superseded", result["reason_code"])

        # Source record status mapping is only a fallback, and only when no
        # active execution exists.
        result = normalize_status(
            {"record_state": "active", "status": "done"}, [self.event()]
        )
        self.assertEqual("completed", result["normalized"])
        self.assertEqual("done", result["outcome"])
        self.assertEqual("record_status_completed", result["reason_code"])

        result = normalize_status(
            {"record_state": "proposal", "status": "rejected"}, [self.event()]
        )
        self.assertEqual("needs_attention", result["normalized"])
        self.assertEqual("rejected", result["outcome"])
        self.assertEqual("record_status_needs_attention", result["reason_code"])

        result = normalize_status(
            {"record_state": "active", "status": "done"},
            [self.event()],
            claims={key: {"instance_id": "i1", "role_id": "researcher"}},
        )
        self.assertEqual("active", result["normalized"])

    def test_normalize_status_pure_result_mapping_and_priority(self):
        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event(resolution={"status": "accepted"})],
        )
        self.assertEqual("completed", result["normalized"])
        self.assertEqual("accepted", result["outcome"])

        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event(resolution={"status": "done"})],
        )
        self.assertEqual("completed", result["normalized"])
        self.assertEqual("done", result["outcome"])

        for status, normalized, outcome in (
            ("rejected", "needs_attention", "rejected"),
            ("rejected_by_reviewer", "needs_attention", "rejected"),
            ("needs_revision", "needs_attention", "needs_revision"),
            ("minor_fixes", "needs_attention", "needs_revision"),
            ("critically_flawed", "needs_attention", "needs_revision"),
            ("blocked", "needs_attention", None),
            ("failed", "needs_attention", None),
            ("withdrawn", "cancelled", "cancelled"),
            ("abandoned", "cancelled", "cancelled"),
        ):
            mapped = normalize_status(
                {"record_state": "active", "status": "pending"},
                [self.event(results={"researcher:0": {"status": status}})],
            )
            self.assertEqual(normalized, mapped["normalized"], status)
            self.assertEqual(outcome, mapped["outcome"], status)

        # Independent multi-seat results: one rejected seat outranks one accepted.
        event = self.event(
            roles={"verifier": 2},
            results={
                "verifier:0": {"status": "accepted"},
                "verifier:1": {"status": "rejected"},
            },
        )
        result = normalize_status({"record_state": "active", "status": "pending"}, [event])
        self.assertEqual("needs_attention", result["normalized"])
        self.assertEqual("rejected", result["outcome"])
        self.assertEqual(1, result["counts_by_status"]["completed"])
        self.assertEqual(1, result["counts_by_status"]["needs_attention"])

        # Priority: active > needs_attention > waiting > completed > pending > unknown.
        seat0 = slot_key("multi", "researcher", 0)
        multi = self.event(roles={"researcher": 2}, closed={"researcher:1": {"attempt": 0}})
        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [multi],
            claims={seat0: {"instance_id": "i1", "role_id": "researcher"}},
        )
        self.assertEqual("active", result["normalized"])
        self.assertEqual(1, result["counts_by_status"]["active"])
        self.assertEqual(1, result["counts_by_status"]["unknown"])

        one_completed = self.event(
            results={"researcher:0": {"status": "done"}}, roles={"researcher": 2}
        )
        result = normalize_status(
            {"record_state": "active", "status": "pending"}, [one_completed]
        )
        self.assertEqual("completed", result["normalized"])
        self.assertEqual(1, result["counts_by_status"]["pending"])

        # Multiple occurrences: an old superseded result does not hide the
        # current occurrence's active claim.
        current_key = slot_key("e2", "researcher", 0)
        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [
                self.event("e1", superseded=True, results={"researcher:0": {"status": "done"}}),
                self.event("e2"),
            ],
            claims={current_key: {"instance_id": "i2", "role_id": "researcher"}},
        )
        self.assertEqual("active", result["normalized"])

        # Unrecognized results are settled but not success.
        result = normalize_status(
            {"record_state": "active", "status": "pending"},
            [self.event(results={"researcher:0": {"status": "mystery"}})],
        )
        self.assertEqual("unknown", result["normalized"])
        self.assertEqual("unrecognized_result", result["reason_code"])

        result = normalize_status(
            {"record_state": "active", "status": "pending"}, []
        )
        self.assertEqual("unknown", result["normalized"])
        self.assertEqual("no_events", result["reason_code"])

    # -- runtime integration statuses -----------------------------------

    async def test_page_and_detail_reflect_pending_active_and_waiting(self):
        await self.configure(
            triggers={
                "work_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"verifier": 1},
                }
            },
            roles={"verifier": self.verifier_role()},
            groups={"verification": self.group(max_concurrent=3)},
            notes_fields={"title": self.field(description="Task title")},
        )
        note = await self.append_note(title="Live task")

        item = self.page()["items"][0]
        self.assertEqual("pending", item["normalized_status"])
        detail = self.detail(note)
        self.assertEqual("pending", detail["normalized_status"])
        self.assertEqual("awaiting_claim", detail["status_reason_code"])
        self.assertEqual("pending", detail["occurrences"][0]["seats"][0]["state"])

        instance = await self.bound_instance(note)
        self.state.store.put_local("instances", instance["instance_id"], {
            **instance,
            "status": "waiting_feedback",
        })
        detail = self.detail(note)
        self.assertEqual("waiting", detail["normalized_status"])
        self.assertEqual("waiting_feedback", detail["status_reason_code"])

        self.state.store.put_local("instances", instance["instance_id"], {
            **instance,
            "status": "idle",
        })
        spec = await self.begin(instance["instance_id"])
        detail = self.detail(note)
        self.assertEqual("active", detail["normalized_status"])
        self.assertEqual("execution_active", detail["status_reason_code"])
        self.assertEqual(1, detail["active_executions"])
        self.assertEqual("active", detail["occurrences"][0]["seats"][0]["state"])
        self.assertEqual(1, len(detail["executions"]))
        execution = detail["executions"][0]
        self.assertEqual(spec["execution_id"], execution["execution_id"])
        self.assertEqual("running", execution["state"])
        self.assertFalse(execution["shared_finished"])
        self.assertFalse(execution["shared_fenced"])
        self.assertFalse(execution["accounting_pending"])
        claim = detail["occurrences"][0]["seats"][0]["claim"]
        self.assertIsNotNone(claim)
        self.assertEqual(
            {"instance_id", "node_id", "role_id", "claim_id"}, set(claim)
        )
        self.assertEqual("active", self.page()["items"][0]["normalized_status"])

    async def test_needs_attention_execution_unknown_and_cancelled(self):
        await self.configure(
            triggers={
                "work_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"verifier": 1},
                }
            },
            roles={"verifier": self.verifier_role()},
            groups={"verification": self.group(max_concurrent=3)},
        )

        incomplete = await self.append_note(body="incomplete")
        instance = await self.bound_instance(incomplete)
        self.state.store.put_local("instances", instance["instance_id"], {
            **instance,
            "status": "feedback_incomplete",
        })
        detail = self.detail(incomplete)
        self.assertEqual("needs_attention", detail["normalized_status"])
        self.assertEqual("feedback_incomplete", detail["status_reason_code"])

        blocked = await self.append_note(body="blocked")
        instance = await self.bound_instance(blocked)
        self.state.store.put_local(
            "driver_blocks", instance["instance_id"], {"message": "driver stopped"}
        )
        detail = self.detail(blocked)
        self.assertEqual("needs_attention", detail["normalized_status"])
        self.assertEqual("driver_blocked", detail["status_reason_code"])

        unknown = await self.append_note(body="unknown execution")
        instance = await self.bound_instance(unknown)
        spec = await self.begin(instance["instance_id"])
        execution_id = spec["execution_id"]
        local = self.store.get_local("executions", execution_id)
        local["status"] = "unknown"
        self.store.put_local("executions", execution_id, local)
        detail = self.detail(unknown)
        self.assertEqual("needs_attention", detail["normalized_status"])
        self.assertEqual("execution_unknown", detail["status_reason_code"])
        # The list model deliberately avoids reading local.executions, so it
        # only sees the still-live shared grant until detail is opened.
        list_item = next(
            item for item in self.page()["items"]
            if item["source"]["record_id"] == unknown["id"]
        )
        self.assertEqual("active", list_item["normalized_status"])

        cancelled = await self.append_note(body="cancel me")
        receipt = await self.state.call(
            "state.invalidate",
            {"material": "notes", "id": cancelled["id"], "reason": "cancelled"},
            self.operator,
        )
        self.assertEqual("committed", receipt["status"], receipt)
        detail = self.detail(cancelled)
        self.assertEqual("cancelled", detail["normalized_status"])
        self.assertEqual("cancelled", detail["outcome"])
        self.assertEqual("record_void", detail["status_reason_code"])
        filtered = self.page(status="cancelled")
        self.assertIn(
            cancelled["id"],
            {item["source"]["record_id"] for item in filtered["items"]},
        )

    async def test_review_result_mapping_updates_task_outcome(self):
        await self.configure(
            triggers={
                "review_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"verifier": 1},
                    "result": ["done", "needs_revision"],
                }
            },
            roles={"verifier": self.verifier_role(write=True)},
            groups={"verification": self.group(max_concurrent=2)},
            notes_fields={"title": self.field(description="Task title")},
            statuses=["pending", "done", "needs_revision"],
            transitions=[
                {"from": ["pending"], "to": "done"},
                {"from": ["pending"], "to": "needs_revision"},
            ],
        )
        accepted = await self.append_note(title="Accept this")
        instance = await self.bound_instance(accepted)
        spec = await self.begin(instance["instance_id"])
        await self.reply(spec, "done", "review-done-1")
        await self.case.finish(spec)

        detail = self.detail(accepted)
        self.assertEqual("review", detail["kind"])
        self.assertEqual("审核任务", detail["kind_label"])
        self.assertEqual("completed", detail["normalized_status"])
        self.assertEqual("done", detail["outcome"])
        self.assertEqual("result_done", detail["status_reason_code"])
        occurrence = detail["occurrences"][0]
        self.assertEqual({"status": "done", "revision": 2}, occurrence["resolution"])
        self.assertEqual("done", occurrence["seats"][0]["result"]["status"])
        self.assertEqual("completed", occurrence["seats"][0]["state"])
        self.assertTrue(occurrence["seats"][0]["closed"])
        self.assertEqual(1, len(detail["executions"]))
        execution = detail["executions"][0]
        self.assertEqual("finished", execution["state"])
        self.assertTrue(execution["shared_finished"])
        self.assertEqual(10, execution["usage_tokens"])
        self.assertEqual(1.0, execution["usage_seconds"])
        self.assertFalse(execution["accounting_pending"])

        returned = await self.append_note(title="Revise this")
        instance = await self.bound_instance(returned)
        spec = await self.begin(instance["instance_id"])
        await self.reply(spec, "needs_revision", "review-done-2")
        await self.case.finish(spec)

        detail = self.detail(returned)
        self.assertEqual("needs_attention", detail["normalized_status"])
        self.assertEqual("needs_revision", detail["outcome"])
        self.assertEqual("result_needs_revision", detail["status_reason_code"])
        self.assertEqual(
            "needs_revision", detail["occurrences"][0]["seats"][0]["result"]["status"]
        )
        self.assertEqual(
            accepted["id"],
            self.page(status="completed")["items"][0]["source"]["record_id"],
        )
        self.assertIn(
            returned["id"],
            {
                item["source"]["record_id"]
                for item in self.page(status="needs_attention")["items"]
            },
        )

    # -- eligibility -----------------------------------------------------

    async def test_eligibility_four_states(self):
        await self.configure(
            triggers={
                "lane_available": {
                    "material": "notes",
                    "where": {"status": "pending", "domain.lane": "available"},
                    "roles": {"verifier": 1},
                },
                "lane_busy": {
                    "material": "notes",
                    "where": {"status": "pending", "domain.lane": "busy"},
                    "roles": {"researcher": 1},
                },
                "lane_none": {
                    "material": "notes",
                    "where": {"status": "pending", "domain.lane": "none"},
                    "roles": {"verifier": 1},
                },
                "lane_unknown": {
                    "material": "notes",
                    "where": {"status": "pending", "domain.lane": "unknown"},
                    "roles": {"verifier": 1},
                },
            },
            roles={"verifier": self.verifier_role()},
            groups={"verification": self.group(max_concurrent=10)},
            notes_fields={
                "lane": self.field(description="Test lane"),
                "dispatch_mode": self.field(description="Dispatch mode"),
                "allowed_roles": self.field("array", "Allowed roles"),
                "required_capabilities": self.field("array", "Required capabilities"),
                "allowed_models": self.field("array", "Allowed models"),
                "allowed_executors": self.field("array", "Allowed executors"),
            },
        )
        available = await self.append_note(body="available", lane="available")
        busy = await self.append_note(body="busy", lane="busy")
        none = await self.append_note(
            body="none", lane="none", extra={"allowed_roles": ["researcher"]}
        )
        unknown = await self.append_note(
            body="unknown", lane="unknown", extra={"dispatch_mode": "bogus"}
        )
        await self.runtime.reconcile()
        workers = next(
            row for row in self.runtime.list_instances(include_history=False)
            if row.get("group_id") == "workers"
        )
        self.state.store.put_local(
            "instances", workers["instance_id"], {**workers, "status": "running"}
        )

        items = {item["source"]["record_id"]: item for item in self.page()["items"]}
        self.assertEqual("available", items[available["id"]]["eligibility"]["status"])
        self.assertEqual(1, items[available["id"]]["eligibility"]["eligible_count"])
        self.assertEqual(1, items[available["id"]]["eligibility"]["available_count"])
        self.assertEqual("busy", items[busy["id"]]["eligibility"]["status"])
        self.assertEqual(1, items[busy["id"]]["eligibility"]["eligible_count"])
        self.assertEqual(0, items[busy["id"]]["eligibility"]["available_count"])
        self.assertEqual(
            "capacity_exhausted",
            items[busy["id"]]["eligibility"]["reasons"][0]["code"],
        )
        self.assertEqual("none", items[none["id"]]["eligibility"]["status"])
        self.assertEqual(0, items[none["id"]]["eligibility"]["eligible_count"])
        self.assertEqual(0, items[none["id"]]["eligibility"]["available_count"])
        reason_codes = {
            reason["code"] for reason in items[none["id"]]["eligibility"]["reasons"]
        }
        self.assertIn("no_trigger_role_intersection", reason_codes)
        self.assertEqual(["researcher"], items[none["id"]]["eligibility"]["allowed_roles"])
        self.assertEqual("unknown", items[unknown["id"]]["eligibility"]["status"])
        self.assertIsNone(items[unknown["id"]]["eligibility"]["eligible_count"])
        self.assertIsNone(items[unknown["id"]]["eligibility"]["available_count"])
        self.assertEqual(
            "invalid_task_requirements",
            items[unknown["id"]]["eligibility"]["reasons"][0]["code"],
        )
        self.assertEqual("unknown", items[unknown["id"]]["dispatch"]["mode"])
        self.assertEqual("unknown", items[unknown["id"]]["dispatch"]["claim_state"])
        for ref in (available, busy, none):
            self.assertIsNone(items[ref["id"]]["dispatch"]["claim_state"])

        for state_name, ref in (
            ("available", available),
            ("busy", busy),
            ("none", none),
            ("unknown", unknown),
        ):
            filtered = self.page(eligibility=state_name)["items"]
            self.assertEqual(
                [ref["id"]],
                [item["source"]["record_id"] for item in filtered],
                state_name,
            )

        detail = self.detail(available)
        self.assertIsNone(detail["dispatch"]["claim_state"])
        candidates = {
            candidate["group_id"]: candidate
            for candidate in detail["eligibility"]["candidates"]
        }
        self.assertTrue(candidates["verification"]["matched"])
        self.assertTrue(candidates["verification"]["available"])
        self.assertEqual("test-model", candidates["verification"]["model"])
        self.assertEqual("api", candidates["verification"]["executor"])
        self.assertFalse(candidates["workers"]["matched"])
        self.assertEqual(
            "role_not_allowed", candidates["workers"]["reasons"][0]["code"]
        )

        none_candidates = {
            candidate["group_id"]: candidate
            for candidate in self.detail(none)["eligibility"]["candidates"]
        }
        self.assertFalse(none_candidates["verification"]["matched"])
        self.assertEqual(
            "no_trigger_role_intersection",
            none_candidates["verification"]["reasons"][0]["code"],
        )

        unknown_detail = self.detail(unknown)
        self.assertEqual("unknown", unknown_detail["dispatch"]["mode"])
        self.assertEqual("unknown", unknown_detail["dispatch"]["claim_state"])
        self.assertEqual([], unknown_detail["eligibility"]["candidates"])

    async def test_dispatch_mode_defaults_filter_and_invalid_degrade(self):
        await self.configure(
            triggers={
                "work_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"verifier": 1},
                }
            },
            roles={"verifier": self.verifier_role()},
            groups={"verification": self.group(max_concurrent=5)},
            notes_fields={"dispatch_mode": self.field(description="Dispatch mode")},
        )
        passive = await self.append_note(
            body="passive", extra={"dispatch_mode": "passive_claim"}
        )
        active = await self.append_note(body="active")
        invalid = await self.append_note(
            body="invalid", extra={"dispatch_mode": "not-a-mode"}
        )

        items = {item["source"]["record_id"]: item for item in self.page()["items"]}
        self.assertEqual(
            {"mode": "passive_claim", "claim_state": "unavailable"},
            items[passive["id"]]["dispatch"],
        )
        self.assertEqual(
            {"mode": "active_trigger", "claim_state": None},
            items[active["id"]]["dispatch"],
        )
        self.assertEqual(
            {"mode": "unknown", "claim_state": "unknown"},
            items[invalid["id"]]["dispatch"],
        )
        self.assertEqual("available", items[active["id"]]["eligibility"]["status"])
        self.assertEqual("none", items[passive["id"]]["eligibility"]["status"])
        self.assertEqual(0, items[passive["id"]]["eligibility"]["eligible_count"])
        self.assertEqual(0, items[passive["id"]]["eligibility"]["available_count"])
        self.assertIn(
            "claim_not_enabled",
            {reason["code"] for reason in items[passive["id"]]["eligibility"]["reasons"]},
        )

        self.assertEqual(
            [passive["id"]],
            [
                item["source"]["record_id"]
                for item in self.page(dispatch_mode="passive_claim")["items"]
            ],
        )
        self.assertEqual(
            [active["id"]],
            [
                item["source"]["record_id"]
                for item in self.page(dispatch_mode="active_trigger")["items"]
            ],
        )
        self.assertEqual(
            [invalid["id"]],
            [
                item["source"]["record_id"]
                for item in self.page(eligibility="unknown")["items"]
            ],
        )

        passive_detail = self.detail(passive)
        self.assertEqual(
            {"mode": "passive_claim", "claim_state": "unavailable"},
            passive_detail["dispatch"],
        )
        passive_candidates = {
            candidate["group_id"]: candidate
            for candidate in passive_detail["eligibility"]["candidates"]
        }
        self.assertFalse(passive_candidates["verification"]["matched"])
        self.assertFalse(passive_candidates["verification"]["available"])
        self.assertEqual("test-model", passive_candidates["verification"]["model"])
        self.assertEqual("api", passive_candidates["verification"]["executor"])
        self.assertIn(
            "claim_not_enabled",
            {
                reason["code"]
                for reason in passive_candidates["verification"]["reasons"]
            },
        )

        detail = self.detail(invalid)
        self.assertEqual("unknown", detail["dispatch"]["mode"])
        self.assertEqual("unknown", detail["dispatch"]["claim_state"])
        self.assertEqual("unknown", detail["eligibility"]["status"])
        self.assertEqual([], detail["eligibility"]["candidates"])
        self.assertEqual(
            "invalid_task_requirements",
            detail["eligibility"]["reasons"][0]["code"],
        )

    async def test_passive_claim_requires_idle_unbound_resident_group(self):
        await self.configure(
            triggers={
                "work_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"verifier": 1},
                }
            },
            roles={"verifier": self.verifier_role(capabilities=["gpu"])},
            groups={
                "residents": self.group("verifier", count=2, capabilities=["gpu"]),
                "transient": self.group(
                    "verifier", max_concurrent=3, capabilities=["gpu"]
                ),
            },
            notes_fields={
                "title": self.field(description="Task title"),
                "dispatch_mode": self.field(description="Dispatch mode"),
                "required_capabilities": self.field("array", "Required capabilities"),
                "allowed_roles": self.field("array", "Allowed roles"),
            },
        )
        task = await self.append_note(
            title="Passive pool task",
            extra={
                "dispatch_mode": "passive_claim",
                "required_capabilities": ["gpu"],
            },
        )

        residents = [
            row
            for row in self.runtime.list_instances(include_history=False)
            if row.get("group_id") == "residents"
        ]
        self.assertEqual(2, len(residents))
        self.assertEqual({"idle"}, {row.get("status") for row in residents})
        for row in residents:
            self.assertFalse(row.get("current_execution"))
            self.assertFalse(row.get("task_ref"))
            self.assertFalse(row.get("trigger"))
            self.assertFalse(row.get("close_mode"))

        item = self.page()["items"][0]
        self.assertEqual("available", item["eligibility"]["status"])
        self.assertEqual(1, item["eligibility"]["eligible_count"])
        self.assertEqual(1, item["eligibility"]["available_count"])
        self.assertEqual(
            {"mode": "passive_claim", "claim_state": "claimable"},
            item["dispatch"],
        )

        detail = self.detail(task)
        self.assertEqual(
            {"mode": "passive_claim", "claim_state": "claimable"},
            detail["dispatch"],
        )
        candidates = {
            candidate["group_id"]: candidate
            for candidate in detail["eligibility"]["candidates"]
        }
        self.assertTrue(candidates["residents"]["matched"])
        self.assertTrue(candidates["residents"]["available"])
        self.assertEqual("test-model", candidates["residents"]["model"])
        self.assertEqual("api", candidates["residents"]["executor"])
        self.assertFalse(candidates["transient"]["matched"])
        self.assertFalse(candidates["transient"]["available"])
        self.assertEqual("test-model", candidates["transient"]["model"])
        self.assertEqual("api", candidates["transient"]["executor"])
        self.assertEqual(
            ["gpu"], candidates["transient"]["effective_capabilities"]
        )
        self.assertIn(
            {
                "code": "claim_not_enabled",
                "params": {"group": "transient"},
            },
            candidates["transient"]["reasons"],
        )

        # Preview applies the same resident-only and idle-unbound rules.
        preview = eligibility_preview(
            self.state,
            self.runtime,
            requirements={
                "dispatch_mode": "passive_claim",
                "allowed_roles": ["verifier"],
                "required_capabilities": ["gpu"],
                "allowed_models": ["test-model"],
                "allowed_executors": ["api"],
            },
        )
        self.assertEqual("available", preview["status"])
        self.assertEqual(1, preview["eligible_count"])
        self.assertEqual(1, preview["available_count"])
        preview_candidates = {
            candidate["group_id"]: candidate for candidate in preview["candidates"]
        }
        self.assertTrue(preview_candidates["residents"]["matched"])
        self.assertTrue(preview_candidates["residents"]["available"])
        self.assertFalse(preview_candidates["transient"]["matched"])
        self.assertIn(
            "claim_not_enabled",
            {
                reason["code"]
                for reason in preview_candidates["transient"]["reasons"]
            },
        )

        # Capability/model/executor mismatch details remain visible even when
        # the only capability-matching groups are non-resident.
        mismatch = eligibility_preview(
            self.state,
            self.runtime,
            requirements={
                "dispatch_mode": "passive_claim",
                "required_capabilities": ["quantum"],
                "allowed_models": ["other-model"],
            },
        )
        self.assertEqual("none", mismatch["status"])
        self.assertEqual(0, mismatch["eligible_count"])
        mismatch_candidates = {
            candidate["group_id"]: candidate for candidate in mismatch["candidates"]
        }
        transient_reasons = {
            reason["code"] for reason in mismatch_candidates["transient"]["reasons"]
        }
        self.assertIn("missing_capabilities", transient_reasons)
        self.assertIn("model_not_allowed", transient_reasons)
        self.assertIn("claim_not_enabled", transient_reasons)
        self.assertEqual(
            "test-model", mismatch_candidates["transient"]["model"]
        )
        self.assertEqual("api", mismatch_candidates["transient"]["executor"])

        # One idle unbound resident keeps the group claimable even when another
        # resident instance is busy or bound.
        self.state.store.put_local(
            "instances",
            residents[0]["instance_id"],
            {**residents[0], "status": "running"},
        )
        self.assertEqual("claimable", self.detail(task)["dispatch"]["claim_state"])
        self.state.store.put_local(
            "instances",
            residents[1]["instance_id"],
            {
                **residents[1],
                "task_ref": {"material": "notes", "id": "other-record"},
                "trigger": {"event_id": "other-event", "index": 0, "attempt": 0},
            },
        )
        busy = self.detail(task)
        self.assertEqual("busy", busy["eligibility"]["status"])
        self.assertEqual(1, busy["eligibility"]["eligible_count"])
        self.assertEqual(0, busy["eligibility"]["available_count"])
        self.assertEqual("unavailable", busy["dispatch"]["claim_state"])
        idle_reason = next(
            reason
            for reason in busy["eligibility"]["reasons"]
            if reason["code"] == "no_idle_resident_instance"
        )
        self.assertEqual({"groups": ["residents"]}, idle_reason["params"])

        # An unbound resident round (prepared with a current execution) can
        # still call the claim tools, so it remains claimable.
        self.state.store.put_local(
            "instances",
            residents[0]["instance_id"],
            {
                **residents[0],
                "status": "prepared",
                "current_execution": "exec-passive-test",
            },
        )
        self.assertEqual("claimable", self.detail(task)["dispatch"]["claim_state"])

        # Disqualified statuses/bindings make every resident unusable.
        for patch in (
            {"status": "running"},
            {"status": "waiting_feedback"},
            {"task_ref": {"material": "notes", "id": "other-record"}},
            {"trigger": {"event_id": "other-event", "index": 0, "attempt": 0}},
            {"close_mode": "immediate"},
        ):
            self.state.store.put_local(
                "instances",
                residents[0]["instance_id"],
                {**residents[0], "status": "running"},
            )
            self.state.store.put_local(
                "instances",
                residents[1]["instance_id"],
                {**residents[1], **patch},
            )
            blocked = self.detail(task)
            self.assertEqual("busy", blocked["eligibility"]["status"], patch)
            self.assertEqual(
                0, blocked["eligibility"]["available_count"], patch
            )
            self.assertEqual(
                "unavailable", blocked["dispatch"]["claim_state"], patch
            )
            self.assertIn(
                "no_idle_resident_instance",
                {reason["code"] for reason in blocked["eligibility"]["reasons"]},
                patch,
            )

        # A claim on the task wins over availability and is reflected in list
        # and detail views.
        self.state.store.put_local(
            "instances", residents[0]["instance_id"], residents[0]
        )
        self.state.store.put_local(
            "instances", residents[1]["instance_id"], residents[1]
        )
        restored = self.detail(task)
        self.assertEqual("claimable", restored["dispatch"]["claim_state"])
        event_id = restored["occurrences"][0]["occurrence_id"]
        task_key = restored["occurrences"][0]["seats"][0]["task_key"]
        self.assertEqual(slot_key(event_id, "verifier", 0), task_key)
        claim = {
            "instance_id": residents[0]["instance_id"],
            "node_id": self.config.node_id,
            "role_id": "verifier",
            "claim_id": "claim:passive-test",
            "task_ref": {"material": task["material"], "id": task["id"]},
            "trigger": {"event_id": event_id, "index": 0, "attempt": 0},
        }
        self.store.put_shared("control/claims/" + task_key, claim)
        claimed_item = self.page()["items"][0]
        self.assertEqual(
            {"mode": "passive_claim", "claim_state": "claimed"},
            claimed_item["dispatch"],
        )
        self.assertEqual("active", claimed_item["normalized_status"])
        claimed_detail = self.detail(task)
        self.assertEqual(
            {"mode": "passive_claim", "claim_state": "claimed"},
            claimed_detail["dispatch"],
        )
        self.assertEqual("active", claimed_detail["normalized_status"])

        # Claimed state holds even while the resident pool is busy.
        self.state.store.put_local(
            "instances",
            residents[0]["instance_id"],
            {**residents[0], "status": "running"},
        )
        self.state.store.put_local(
            "instances",
            residents[1]["instance_id"],
            {**residents[1], "status": "running"},
        )
        self.assertEqual("claimed", self.detail(task)["dispatch"]["claim_state"])

        # A read-only principal with field access sees the same claim state.
        reader = Principal(
            self.config.project_id,
            self.config.node_id,
            "",
            kind="user",
            subject_id="task-reader",
            permission_layers=({
                "read": {
                    "notes": {
                        "records": "all",
                        "fields": [
                            "id",
                            "status",
                            "record_state",
                            "domain.body",
                            "domain.title",
                            "domain.dispatch_mode",
                            "domain.required_capabilities",
                        ],
                    }
                }
            },),
        )
        self.assertEqual(
            "claimed",
            self.page(principal=reader)["items"][0]["dispatch"]["claim_state"],
        )
        self.assertEqual(
            "claimed",
            self.detail(task, principal=reader)["dispatch"]["claim_state"],
        )

        # Withdraw the claim and restore idle residents: claimable again.
        self.store.delete_shared("control/claims/" + task_key)
        self.state.store.put_local(
            "instances", residents[0]["instance_id"], residents[0]
        )
        self.state.store.put_local(
            "instances", residents[1]["instance_id"], residents[1]
        )
        self.assertEqual("claimable", self.detail(task)["dispatch"]["claim_state"])

        # No eligible resident group yields none + unavailable, not busy.
        ineligible = await self.append_note(
            title="No eligible resident",
            extra={
                "dispatch_mode": "passive_claim",
                "required_capabilities": ["quantum"],
            },
        )
        items = {
            item["source"]["record_id"]: item for item in self.page()["items"]
        }
        unavailable = items[ineligible["id"]]
        self.assertEqual("none", unavailable["eligibility"]["status"])
        self.assertEqual(0, unavailable["eligibility"]["eligible_count"])
        self.assertEqual(0, unavailable["eligibility"]["available_count"])
        self.assertEqual("unavailable", unavailable["dispatch"]["claim_state"])
        self.assertIn(
            "claim_not_enabled",
            {reason["code"] for reason in unavailable["eligibility"]["reasons"]},
        )

    async def test_passive_claim_max_claims_limits_claim_state(self):
        await self.configure(
            triggers={
                "work_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"verifier": 1},
                }
            },
            roles={"verifier": self.verifier_role()},
            groups={"residents": self.group("verifier", count=1)},
            notes_fields={
                "title": self.field(description="Task title"),
                "dispatch_mode": self.field(description="Dispatch mode"),
                "max_claims": {"type": "integer", "description": "Claim limit"},
            },
        )
        zero_limit = await self.append_note(
            title="Zero claim limit",
            extra={"dispatch_mode": "passive_claim", "max_claims": 0},
        )
        one_limit = await self.append_note(
            title="One claim limit",
            extra={"dispatch_mode": "passive_claim", "max_claims": 1},
        )

        items = {item["source"]["record_id"]: item for item in self.page()["items"]}
        zero_item = items[zero_limit["id"]]
        self.assertEqual("available", zero_item["eligibility"]["status"])
        self.assertEqual(0, zero_item["eligibility"]["max_claims"])
        self.assertEqual(
            {"mode": "passive_claim", "claim_state": "unavailable"},
            zero_item["dispatch"],
        )
        zero_detail = self.detail(zero_limit)
        self.assertEqual(0, zero_detail["eligibility"]["max_claims"])
        self.assertEqual("unavailable", zero_detail["dispatch"]["claim_state"])
        self.assertEqual({"mode", "claim_state"}, set(zero_detail["dispatch"]))

        one_item = items[one_limit["id"]]
        self.assertEqual(1, one_item["eligibility"]["max_claims"])
        self.assertEqual("claimable", one_item["dispatch"]["claim_state"])
        one_detail = self.detail(one_limit)
        self.assertEqual(1, one_detail["eligibility"]["max_claims"])
        self.assertEqual("claimable", one_detail["dispatch"]["claim_state"])

        # A valid claim on a task with remaining claim capacity wins over
        # eligibility availability and stays "claimed".
        event_id = one_detail["occurrences"][0]["occurrence_id"]
        task_key = one_detail["occurrences"][0]["seats"][0]["task_key"]
        self.store.put_shared(
            "control/claims/" + task_key,
            {
                "instance_id": "instance-max-claims",
                "node_id": self.config.node_id,
                "role_id": "verifier",
                "claim_id": "claim:max-claims-test",
                "task_ref": {"material": one_limit["material"], "id": one_limit["id"]},
                "trigger": {"event_id": event_id, "index": 0, "attempt": 0},
            },
        )
        claimed = self.detail(one_limit)
        self.assertEqual("claimed", claimed["dispatch"]["claim_state"])
        self.assertEqual(1, claimed["eligibility"]["max_claims"])

    async def test_passive_claim_configurable_group_policy(self):
        await self.configure(
            triggers={
                "work_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"verifier": 1},
                }
            },
            roles={"verifier": self.verifier_role()},
            groups={
                "burst": self.group(
                    "verifier",
                    max_concurrent=1,
                    capabilities=["gpu", "shared"],
                    claimable=True,
                ),
                "unbounded": self.group(
                    "verifier",
                    max_concurrent=None,
                    capabilities=["cpu"],
                    claimable=True,
                ),
                "opt_out": self.group(
                    "verifier",
                    count=1,
                    capabilities=["gpu", "shared"],
                    claimable=False,
                ),
                "residents": self.group(
                    "verifier", count=1, capabilities=["shared"]
                ),
            },
            notes_fields={
                "title": self.field(description="Task title"),
                "dispatch_mode": self.field(description="Dispatch mode"),
                "required_capabilities": self.field("array", "Required capabilities"),
            },
        )
        gpu_task = await self.append_note(
            title="Enabled burst",
            extra={"dispatch_mode": "passive_claim", "required_capabilities": ["gpu"]},
        )
        unbounded_task = await self.append_note(
            title="Unbounded burst",
            extra={"dispatch_mode": "passive_claim", "required_capabilities": ["cpu"]},
        )
        mixed_task = await self.append_note(
            title="Mixed groups",
            extra={"dispatch_mode": "passive_claim", "required_capabilities": ["shared"]},
        )

        # An explicitly enabled max_concurrent group matches and reports
        # capacity while non-closed instances remain below the limit.
        gpu_detail = self.detail(gpu_task)
        self.assertEqual(
            {"mode": "passive_claim", "claim_state": "claimable"},
            gpu_detail["dispatch"],
        )
        gpu_candidates = {
            candidate["group_id"]: candidate
            for candidate in gpu_detail["eligibility"]["candidates"]
        }
        self.assertTrue(gpu_candidates["burst"]["matched"])
        self.assertTrue(gpu_candidates["burst"]["available"])
        self.assertEqual("test-model", gpu_candidates["burst"]["model"])
        self.assertEqual("api", gpu_candidates["burst"]["executor"])
        self.assertEqual(
            ["gpu", "shared"],
            gpu_candidates["burst"]["effective_capabilities"],
        )
        # Resident count groups that opt out stay unmatched with reason
        # claim_not_enabled, while preserving resolution details.
        self.assertFalse(gpu_candidates["opt_out"]["matched"])
        self.assertFalse(gpu_candidates["opt_out"]["available"])
        self.assertEqual(
            [{"code": "claim_not_enabled", "params": {"group": "opt_out"}}],
            gpu_candidates["opt_out"]["reasons"],
        )
        self.assertEqual("test-model", gpu_candidates["opt_out"]["model"])
        self.assertEqual("api", gpu_candidates["opt_out"]["executor"])
        self.assertEqual(
            ["gpu", "shared"],
            gpu_candidates["opt_out"]["effective_capabilities"],
        )

        unbounded_detail = self.detail(unbounded_task)
        self.assertEqual("available", unbounded_detail["eligibility"]["status"])
        unbounded_candidates = {
            candidate["group_id"]: candidate
            for candidate in unbounded_detail["eligibility"]["candidates"]
        }
        self.assertTrue(unbounded_candidates["unbounded"]["matched"])
        self.assertTrue(unbounded_candidates["unbounded"]["available"])
        self.assertEqual(
            "claimable", unbounded_detail["dispatch"]["claim_state"]
        )

        mixed_initial = self.detail(mixed_task)
        self.assertEqual("available", mixed_initial["eligibility"]["status"])
        self.assertEqual(2, mixed_initial["eligibility"]["available_count"])

        # Filling the enabled max_concurrent group makes it busy with
        # no_claim_capacity instead of reporting a missing resident group.
        self.state.store.put_local(
            "instances",
            "burst-running",
            {
                "instance_id": "burst-running",
                "group_id": "burst",
                "role_id": "verifier",
                "status": "running",
            },
        )
        gpu_busy = self.detail(gpu_task)
        self.assertEqual("busy", gpu_busy["eligibility"]["status"])
        self.assertEqual("unavailable", gpu_busy["dispatch"]["claim_state"])
        self.assertEqual(
            [{"code": "no_claim_capacity", "params": {"groups": ["burst"]}}],
            gpu_busy["eligibility"]["reasons"],
        )
        self.assertEqual(1, gpu_busy["eligibility"]["eligible_count"])
        self.assertEqual(0, gpu_busy["eligibility"]["available_count"])

        # When resident count and enabled max_concurrent groups both match and
        # have no capacity, both reasons remain in a stable order.
        resident_instances = [
            row
            for row in self.runtime.list_instances(include_history=False)
            if row.get("group_id") == "residents"
        ]
        self.assertEqual(1, len(resident_instances))
        self.state.store.put_local(
            "instances",
            resident_instances[0]["instance_id"],
            {**resident_instances[0], "status": "running"},
        )
        mixed_busy = self.detail(mixed_task)
        self.assertEqual("busy", mixed_busy["eligibility"]["status"])
        self.assertEqual("unavailable", mixed_busy["dispatch"]["claim_state"])
        self.assertEqual(
            [
                {
                    "code": "no_idle_resident_instance",
                    "params": {"groups": ["residents"]},
                },
                {"code": "no_claim_capacity", "params": {"groups": ["burst"]}},
            ],
            mixed_busy["eligibility"]["reasons"],
        )

        # Closed instances do not consume max_concurrent capacity.
        self.state.store.put_local(
            "instances",
            "burst-running",
            {
                "instance_id": "burst-running",
                "group_id": "burst",
                "role_id": "verifier",
                "status": "closed",
                "slot": 0,
            },
        )
        reopened = self.detail(gpu_task)
        self.assertEqual("available", reopened["eligibility"]["status"])
        self.assertEqual("claimable", reopened["dispatch"]["claim_state"])

    # -- filters, summary, facets, pagination ----------------------------

    async def test_filters_q_summary_and_facets(self):
        await self.configure(
            triggers={
                "task_lane": {
                    "material": "notes",
                    "where": {"status": "pending", "domain.lane": "task"},
                    "roles": {"researcher": 1},
                },
                "review_lane": {
                    "material": "notes",
                    "where": {"status": "pending", "domain.lane": "review"},
                    "roles": {"verifier": 1},
                    "result": ["done"],
                },
            },
            roles={"verifier": self.verifier_role(write=True)},
            groups={"verification": self.group(max_concurrent=5)},
            notes_fields={
                "lane": self.field(description="Test lane"),
                "title": self.field(description="Task title"),
                "dispatch_mode": self.field(description="Dispatch mode"),
                "required_capabilities": self.field("array", "Capabilities"),
            },
        )
        alpha = await self.append_note(
            body="first",
            title="Alpha Study",
            lane="task",
            extra={
                "required_capabilities": ["GPU"],
                "dispatch_mode": "passive_claim",
            },
        )
        beta = await self.append_note(body="second", title="Beta Review", lane="review")
        gamma = await self.append_note(body="Gamma searchable body", lane="task")

        items = {item["source"]["record_id"]: item for item in self.page()["items"]}
        self.assertEqual("task", items[alpha["id"]]["kind"])
        self.assertEqual("研究任务", items[alpha["id"]]["kind_label"])
        self.assertEqual("review", items[beta["id"]]["kind"])
        self.assertEqual("审核任务", items[beta["id"]]["kind_label"])
        self.assertEqual("Gamma searchable body", items[gamma["id"]]["title"])
        self.assertEqual("Gamma searchable body", items[gamma["id"]]["summary"])

        def record_ids(**kwargs):
            return {
                item["source"]["record_id"] for item in self.page(**kwargs)["items"]
            }

        self.assertEqual({alpha["id"]}, record_ids(q="ALPHA"))
        self.assertEqual({alpha["id"]}, record_ids(q="gpu"))
        self.assertEqual({beta["id"]}, record_ids(q="verifier"))
        self.assertEqual({gamma["id"]}, record_ids(q="searchable"))
        self.assertEqual({beta["id"]}, record_ids(kind="review"))
        self.assertEqual({alpha["id"], gamma["id"]}, record_ids(kind="task"))
        self.assertEqual({alpha["id"], gamma["id"]}, record_ids(role="researcher"))
        self.assertEqual({beta["id"]}, record_ids(role="verifier"))
        self.assertEqual({alpha["id"]}, record_ids(dispatch_mode="passive_claim"))

        page = self.page(status="completed")
        self.assertEqual([], page["items"])
        self.assertEqual(3, page["summary"]["total"])
        self.assertEqual(set(NORMALIZED_STATES), set(page["summary"]["by_status"]))
        self.assertEqual(3, page["summary"]["by_status"]["pending"])
        for state_name in NORMALIZED_STATES:
            self.assertIsInstance(page["summary"]["by_status"][state_name], int)

        filtered_summary = self.page(q="alpha", status="completed")["summary"]
        self.assertEqual(1, filtered_summary["total"])
        self.assertEqual(1, filtered_summary["by_status"]["pending"])

        facets = self.page()["facets"]
        self.assertEqual(
            [
                {"id": "review", "label": "审核任务"},
                {"id": "task", "label": "研究任务"},
            ],
            facets["kinds"],
        )
        self.assertEqual(
            [
                {"id": "researcher", "label": "researcher"},
                {"id": "verifier", "label": "verifier"},
            ],
            facets["roles"],
        )
        self.assertEqual(
            [
                {"id": "active_trigger", "label": "主动触发"},
                {"id": "passive_claim", "label": "被动申领"},
            ],
            facets["dispatch_modes"],
        )

    async def test_pagination_cursor_binding_sorting_and_limit(self):
        await self.configure(
            triggers={
                "work_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"researcher": 1},
                }
            }
        )
        for index in range(5):
            await self.append_note(body=f"paged task {index}")

        all_items = self.page(limit=100)["items"]
        self.assertEqual(5, len(all_items))
        keys = [
            (item["updated_at"] or item["created_at"] or "", item["task_id"])
            for item in all_items
        ]
        self.assertEqual(sorted(keys, reverse=True), keys)

        first = self.page(limit=2)
        self.assertEqual(2, len(first["items"]))
        self.assertIsNotNone(first["next_cursor"])
        self.assertEqual(5, first["summary"]["total"])
        second = self.page(limit=2, cursor=first["next_cursor"])
        self.assertEqual(2, len(second["items"]))
        self.assertIsNotNone(second["next_cursor"])
        third = self.page(limit=2, cursor=second["next_cursor"])
        self.assertEqual(1, len(third["items"]))
        self.assertIsNone(third["next_cursor"])
        combined = [
            item["task_id"]
            for item in first["items"] + second["items"] + third["items"]
        ]
        self.assertEqual([item["task_id"] for item in all_items], combined)

        with self.assertRaises(ResearchError) as caught:
            self.page(cursor="not-a-cursor")
        self.assertEqual("invalid_cursor", caught.exception.code)
        with self.assertRaises(ResearchError) as caught:
            self.page(cursor=first["next_cursor"], q="changed")
        self.assertEqual("invalid_cursor", caught.exception.code)
        with self.assertRaises(ResearchError) as caught:
            self.page(cursor=first["next_cursor"], status="completed")
        self.assertEqual("invalid_cursor", caught.exception.code)
        tampered = first["next_cursor"][:-1] + (
            "A" if first["next_cursor"][-1] != "A" else "B"
        )
        with self.assertRaises(ResearchError) as caught:
            self.page(cursor=tampered)
        self.assertEqual("invalid_cursor", caught.exception.code)

        self.assertEqual(1, len(self.page(limit=0)["items"]))
        self.assertEqual(5, len(self.page(limit=500)["items"]))
        self.assertIsNone(self.page(limit=500)["next_cursor"])

    # -- permissions and secrets -----------------------------------------

    async def test_permission_projection_filters_unreadable_records_and_fields(self):
        memos = {
            "name": "Memos",
            "kind": "list",
            "scope": "shared",
            "status_values": ["pending", "done"],
            "initial_status": "pending",
            "domain_fields": {
                "body": {"type": "string", "required": True, "description": "memo"}
            },
        }
        await self.configure(
            triggers={
                "notes_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"researcher": 1},
                },
                "memo_rule": {
                    "material": "memos",
                    "where": {"status": "pending"},
                    "roles": {"researcher": 1},
                },
            },
            notes_fields={
                "title": self.field(description="Task title"),
                "secret": self.field(description="Secret field"),
            },
            extra_states={"memos": memos},
            researcher_read={"memos": {}},
        )
        note = await self.append_note(
            body="Visible body",
            title="Visible title",
            extra={"secret": "TOP-SECRET-123"},
        )
        memo = {"material": "memos", "id": (await self.append_note(
            body="Hidden memo", material="memos"
        ))["id"]}

        operator_page = self.page()
        self.assertEqual(2, operator_page["summary"]["total"])
        operator_detail = self.detail(note)
        self.assertIn(
            "secret", {field["key"] for field in operator_detail["fields"]}
        )

        reader = Principal(
            self.config.project_id,
            self.config.node_id,
            "",
            kind="user",
            subject_id="reader",
            permission_layers=({
                "read": {
                    "notes": {
                        "records": "all",
                        "fields": [
                            "id",
                            "status",
                            "record_state",
                            "domain.body",
                            "domain.title",
                        ],
                    }
                }
            },),
        )
        reader_page = self.page(principal=reader)
        self.assertEqual(1, reader_page["summary"]["total"])
        self.assertEqual(note["id"], reader_page["items"][0]["source"]["record_id"])
        dumped_page = json.dumps(reader_page, ensure_ascii=False)
        self.assertNotIn("TOP-SECRET-123", dumped_page)
        self.assertNotIn("Hidden memo", dumped_page)
        self.assertNotIn(memos["name"], dumped_page)

        reader_detail = self.detail(note, principal=reader)
        self.assertEqual("Visible title", reader_detail["title"])
        self.assertEqual(
            {"body", "title"}, {field["key"] for field in reader_detail["fields"]}
        )
        self.assertNotIn("TOP-SECRET-123", json.dumps(reader_detail, ensure_ascii=False))

        with self.assertRaises(ResearchError) as caught:
            self.detail(memo, principal=reader)
        self.assertEqual("not_found_or_not_visible", caught.exception.code)

        unprivileged = Principal(
            self.config.project_id,
            self.config.node_id,
            "",
            kind="user",
            subject_id="nobody",
            permission_layers=(),
        )
        self.assertEqual([], self.page(principal=unprivileged)["items"])
        with self.assertRaises(ResearchError) as caught:
            self.detail(note, principal=unprivileged)
        self.assertEqual("not_found_or_not_visible", caught.exception.code)

        # Legacy test-fixture operator principals remain trusted read-all users.
        legacy_operator = Principal(
            self.config.project_id,
            self.config.node_id,
            "operator",
            kind="operator",
            admin=True,
        )
        self.assertEqual(2, self.page(principal=legacy_operator)["summary"]["total"])

    async def test_detail_execution_summary_is_whitelisted_without_secrets(self):
        await self.configure(
            triggers={
                "work_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"verifier": 1},
                }
            },
            roles={"verifier": self.verifier_role()},
            groups={"verification": self.group(max_concurrent=2)},
        )
        note = await self.append_note(body="execution task")
        instance = await self.bound_instance(note)
        spec = await self.begin(instance["instance_id"])
        execution_id = spec["execution_id"]

        local = self.store.get_local("executions", execution_id)
        local["spec"]["prompt"] = "PROMPT-SECRET"
        local["spec"]["system_prompt"] = "SYSTEM-SECRET"
        local["spec"]["tools"] = [{"token": "TOOLS-SECRET"}]
        local["resolved"]["sentinel"] = "RESOLVED-SECRET"
        local["principal"]["sentinel"] = "PRINCIPAL-SECRET"
        local["executor_config"]["sentinel"] = "EXECUTOR-SECRET"
        local["handle"] = "HANDLE-SECRET"
        local["session_id"] = "SESSION-SECRET"
        self.store.put_local("executions", execution_id, local)

        with patch.object(
            self.store, "list_local", side_effect=AssertionError("list_local history")
        ), patch.object(
            self.store, "get_local", side_effect=AssertionError("get_local execution")
        ), patch.object(
            self.store,
            "execution_record",
            side_effect=AssertionError("execution_record metadata"),
        ):
            page = self.page()
            detail = self.detail(note)

        self.assertEqual(1, page["summary"]["total"])
        self.assertEqual(1, len(detail["executions"]))
        execution = detail["executions"][0]
        self.assertEqual(
            {
                "execution_id",
                "instance_id",
                "role_id",
                "state",
                "shared_finished",
                "shared_fenced",
                "started_at",
                "usage_tokens",
                "usage_seconds",
                "accounting_pending",
            },
            set(execution),
        )
        self.assertEqual(execution_id, execution["execution_id"])
        self.assertEqual(instance["instance_id"], execution["instance_id"])
        self.assertEqual("verifier", execution["role_id"])
        self.assertEqual("running", execution["state"])
        self.assertFalse(execution["shared_finished"])
        self.assertFalse(execution["shared_fenced"])
        self.assertIsInstance(execution["started_at"], str)
        self.assertEqual(0, execution["usage_tokens"])
        self.assertEqual(0.0, execution["usage_seconds"])
        self.assertFalse(execution["accounting_pending"])
        self.assertEqual(
            [execution_id],
            detail["occurrences"][0]["seats"][0]["execution_ids"],
        )
        dumped = json.dumps(detail, ensure_ascii=False)
        for sentinel in (
            "PROMPT-SECRET",
            "SYSTEM-SECRET",
            "TOOLS-SECRET",
            "RESOLVED-SECRET",
            "PRINCIPAL-SECRET",
            "EXECUTOR-SECRET",
            "HANDLE-SECRET",
            "SESSION-SECRET",
        ):
            self.assertNotIn(sentinel, dumped)

    # -- detail fields and actions --------------------------------------

    async def test_detail_fields_and_read_only_actions(self):
        hidden = {
            "name": "Hidden",
            "kind": "list",
            "scope": "shared",
            "show_in_web": False,
            "status_values": ["pending"],
            "initial_status": "pending",
            "domain_fields": {
                "body": {"type": "string", "required": True, "description": "hidden"}
            },
        }
        await self.configure(
            triggers={
                "work_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"verifier": 1},
                },
                "hidden_rule": {
                    "material": "hidden",
                    "where": {"status": "pending"},
                    "roles": {"researcher": 1},
                },
            },
            roles={"verifier": self.verifier_role()},
            groups={"verification": self.group(max_concurrent=2)},
            notes_fields={"title": self.field(description="Task title")},
            extra_states={"hidden": hidden},
            researcher_read={"hidden": {}},
        )
        note = await self.append_note(body="hello", title="Action task")
        instance = await self.bound_instance(note)

        operator_detail = self.detail(note)
        fields = {field["key"]: field for field in operator_detail["fields"]}
        self.assertEqual("note", fields["body"]["label"])
        self.assertEqual("hello", fields["body"]["value"])
        self.assertEqual("Task title", fields["title"]["label"])
        actions = {action["id"]: action for action in operator_detail["actions"]}
        self.assertEqual({"open_source_record", "open_conversation"}, set(actions))
        self.assertEqual("allowed", actions["open_source_record"]["decision"])
        self.assertIsNone(actions["open_source_record"]["denied_reason_code"])
        self.assertEqual(
            {"material": "notes", "record_id": note["id"]},
            actions["open_source_record"]["target"],
        )
        self.assertEqual("allowed", actions["open_conversation"]["decision"])
        self.assertIsNone(actions["open_conversation"]["denied_reason_code"])
        self.assertEqual(
            {"instance_id": instance["instance_id"]},
            actions["open_conversation"]["target"],
        )

        reader = Principal(
            self.config.project_id,
            self.config.node_id,
            "",
            kind="user",
            subject_id="reader",
            permission_layers=({
                "read": {
                    "notes": {
                        "records": "all",
                        "fields": [
                            "id",
                            "status",
                            "record_state",
                            "domain.body",
                            "domain.title",
                        ],
                    }
                }
            },),
        )
        reader_actions = {
            action["id"]: action for action in self.detail(note, principal=reader)["actions"]
        }
        self.assertEqual("allowed", reader_actions["open_source_record"]["decision"])
        self.assertEqual("denied", reader_actions["open_conversation"]["decision"])
        self.assertEqual(
            "management_required",
            reader_actions["open_conversation"]["denied_reason_code"],
        )

        hidden_record = await self.append_note(body="not on web", material="hidden")
        hidden_detail = self.detail(hidden_record)
        hidden_action = next(
            action for action in hidden_detail["actions"]
            if action["id"] == "open_source_record"
        )
        self.assertEqual("denied", hidden_action["decision"])
        self.assertEqual("not_visible", hidden_action["denied_reason_code"])

    # -- eligibility preview and no-side-effect guarantee ----------------

    async def test_eligibility_preview_validation_and_no_side_effects(self):
        await self.configure(
            triggers={
                "work_rule": {
                    "material": "notes",
                    "where": {"status": "pending"},
                    "roles": {"verifier": 1},
                }
            },
            roles={"verifier": self.verifier_role(capabilities=["gpu"])},
            groups={
                "verification": self.group(
                    max_concurrent=2, capabilities=["gpu"]
                )
            },
        )
        note = await self.append_note(body="preview task")
        before = _db_snapshot(self.store)

        preview = eligibility_preview(
            self.state, self.runtime, requirements={"required_capabilities": ["gpu"]}
        )
        self.assertEqual("available", preview["status"])
        self.assertEqual(1, preview["eligible_count"])
        self.assertEqual(1, preview["available_count"])
        self.assertEqual(
            {
                "required_capabilities": ["gpu"],
                "allowed_roles": [],
                "allowed_models": [],
                "allowed_executors": [],
                "dispatch_mode": "active_trigger",
                "max_claims": None,
            },
            preview["requirements"],
        )
        self.assertIsInstance(preview["evaluated_at"], str)
        candidates = {c["group_id"]: c for c in preview["candidates"]}
        self.assertTrue(candidates["verification"]["matched"])
        self.assertTrue(candidates["verification"]["available"])
        self.assertEqual(["gpu"], candidates["verification"]["effective_capabilities"])
        self.assertFalse(candidates["workers"]["matched"])
        self.assertEqual(
            "missing_capabilities",
            candidates["workers"]["reasons"][0]["code"],
        )

        none = eligibility_preview(
            self.state,
            self.runtime,
            requirements={"required_capabilities": ["quantum"]},
        )
        self.assertEqual("none", none["status"])
        self.assertEqual(0, none["eligible_count"])
        self.assertEqual(0, none["available_count"])
        self.assertIn(
            "missing_capabilities",
            {reason["code"] for reason in none["reasons"]},
        )

        scoped = eligibility_preview(
            self.state,
            self.runtime,
            requirements={
                "allowed_roles": ["verifier"],
                "dispatch_mode": "passive_claim",
                "allowed_models": ["test-model"],
                "allowed_executors": ["api"],
            },
        )
        self.assertEqual("none", scoped["status"])
        self.assertEqual(0, scoped["eligible_count"])
        self.assertEqual(0, scoped["available_count"])
        self.assertEqual("passive_claim", scoped["requirements"]["dispatch_mode"])
        scoped_candidates = {
            candidate["group_id"]: candidate for candidate in scoped["candidates"]
        }
        self.assertFalse(scoped_candidates["verification"]["matched"])
        self.assertFalse(scoped_candidates["verification"]["available"])
        self.assertEqual("test-model", scoped_candidates["verification"]["model"])
        self.assertEqual("api", scoped_candidates["verification"]["executor"])
        self.assertIn(
            "claim_not_enabled",
            {
                reason["code"]
                for reason in scoped_candidates["verification"]["reasons"]
            },
        )

        maxed = eligibility_preview(
            self.state,
            self.runtime,
            requirements={"required_capabilities": ["gpu"], "max_claims": 2},
        )
        self.assertEqual("available", maxed["status"])
        self.assertEqual(2, maxed["requirements"]["max_claims"])

        without_runtime = eligibility_preview(self.state, requirements={})
        self.assertEqual("available", without_runtime["status"])
        self.assertEqual(2, without_runtime["eligible_count"])

        for bad in (
            {"dispatch_mode": "bogus"},
            {"required_capabilities": "gpu"},
            {"allowed_roles": [""]},
            {"max_claims": -1},
            {"max_claims": "2"},
            {"max_claims": True},
        ):
            with self.assertRaises(ResearchError) as caught:
                eligibility_preview(self.state, self.runtime, requirements=bad)
            self.assertEqual("invalid_task_requirements", caught.exception.code)
        with self.assertRaises(ResearchError) as caught:
            eligibility_preview(self.state, self.runtime, requirements=["gpu"])
        self.assertEqual("invalid_task_requirements", caught.exception.code)

        class BrokenResolve:
            def __init__(self, config):
                self._config = config

            def __getattr__(self, name):
                return getattr(self._config, name)

            def resolve(self, group_id, *args, **kwargs):
                raise ResearchError("resolve_failed", "boom")

        broken = eligibility_preview(
            SimpleNamespace(config=BrokenResolve(self.config)),
            None,
            requirements={},
        )
        self.assertEqual("unknown", broken["status"])
        self.assertIsNone(broken["eligible_count"])
        self.assertIsNone(broken["available_count"])
        self.assertEqual("resolve_failed", broken["reasons"][0]["code"])

        page = self.page()
        self.assertEqual(1, page["summary"]["total"])
        detail = self.detail(note)
        self.assertEqual("pending", detail["normalized_status"])
        after = _db_snapshot(self.store)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
