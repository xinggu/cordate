"""Durable, fail-closed execution scheduling for standalone and host drivers."""

from __future__ import annotations
from cordate import progress, shared_workspace
from cordate.state.control_rows import execution_rows, role_slot_count
from cordate.spaces import location, load_spaces

import asyncio
import copy
import inspect
import json
import math
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from typing import Any

from cordate.errors import ResearchError
from cordate.config import validate_permissions
from cordate.loop_schedule import initial_loop_run, loop_due, next_loop_run
from cordate.models import Principal
from cordate.state import discussion, tasks as task_semantics
from cordate.state.control import validate_model_admission
from cordate.state.triggers import rule_enabled, slot_key, slot_label, task_result_matches
from cordate.task_requirements import (
    claim_tools_selected,
    event_group_eligibility,
    group_claimable,
    group_eligibility,
    has_restrictions,
    requirements_from_record,
)
from cordate.util import digest, get_path, new_id, utc_now
from . import feedback
from .history import ConversationHistory
from .session_prompt import (
    execution_input,
    instruction_layout,
    session_sections,
    task_input_text,
    trigger_input_text,
)

_ACTIVE = {
    "admitting",
    "prepared",
    "starting",
    "running",
    "stopping",
    "unknown",
    "settling",
}

_TASK_PRIORITY = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


async def _await(value):
    return await value if inspect.isawaitable(value) else value


def _number(value, name, integer=False):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ResearchError("invalid_report", f"{name} must be finite and nonnegative")
    if integer and int(value) != value:
        raise ResearchError("invalid_report", f"{name} must be an integer")
    return int(value) if integer else float(value)


def _cumulative_usage(usage, previous):
    if not isinstance(usage, dict):
        raise ResearchError("invalid_report", "Cumulative usage must be an object")
    cumulative = {
        "tokens": _number(usage.get("tokens"), "tokens", True),
        "execution_seconds": _number(usage.get("execution_seconds"), "execution_seconds"),
    }
    if any(cumulative[key] < previous[key] for key in cumulative):
        raise ResearchError("usage_regression", "Cumulative usage cannot decrease")
    return cumulative


def _min_limit(*values):
    finite = [float(v) for v in values if v is not None]
    return min(finite) if finite else None


def _environment(value):
    if not isinstance(value, dict):
        return "isolated"
    return (
        value.get("environment")
        or (value.get("execution") or {}).get("environment")
        or "isolated"
    )


def _conversation_messages(value):
    if not isinstance(value, list) or not value:
        raise ResearchError("extension_protocol", "messages must be a nonempty list")
    for message in value:
        if (
            not isinstance(message, dict)
            or set(message) != {"role", "content"}
            or not isinstance(message["role"], str)
            or message["role"] not in {"user", "assistant"}
            or not isinstance(message["content"], str)
        ):
            raise ResearchError(
                "extension_protocol",
                "Conversation messages accept only user/assistant roles and text content",
            )
    return copy.deepcopy(value)


class Runtime:
    def __init__(self, config, state, tools, store, *, history=None):
        self.config, self.state, self.tools, self.store = config, state, tools, store
        self._lock = asyncio.Lock()
        self._catch_up_lock = asyncio.Lock()
        self._toolsets = {}
        self._clock_starts = {}
        self.configuration_error = None
        self.extensions = []
        self.extension_loader = None
        self.extensions_active = lambda: True
        self._extension_lock = asyncio.Lock()
        self.can_dispatch = lambda instance: True
        self.history = history if history is not None else ConversationHistory.recover(store, config.root)
        self._recover_on_start()
        self.store.retire_execution_access()

    def set_config_error(self, error):
        """Block new preparation while preserving the last validated in-flight binding."""
        self.configuration_error = error

    def _recover_on_start(self):
        # A shared checkpoint cannot recreate proof that a local launch never happened.
        for eid, execution in self.store.recovery_executions(startup=True):
            execution["status"] = "unknown"
            execution["unknown_reason"] = "owner_process_restarted"
            self.store.put_local("executions", eid, execution)
        with self.store.transaction(immediate=False):
            control = self.state._control()
            for instance in self.store.stopped_instances_holding_slots(
                self.config.node_id, control["slots"].inline
            ):
                iid = instance["instance_id"]
                if any(not row["finished"] for row in execution_rows(control["executions"], active=True, instance=iid)):
                    continue
                instance["pending_release"] = new_id("release_recovered")
                self.store.put_local("instances", iid, instance)

    def _instance(self, instance_id):
        value = self.store.get_local("instances", instance_id)
        if value is None:
            raise ResearchError("not_found", "Instance does not exist")
        return value

    def _execution(self, execution_id, *, header=False):
        value = self.store.execution_record(execution_id, header=header)
        if value is None:
            raise ResearchError("not_found", "Execution does not exist")
        return value

    def list_instances(self, *, include_history=True):
        if not include_history:
            return self.store.scheduling_instances()
        return list(self.store.list_local("instances").values())

    def report_sequence(self, execution_id):
        return self.store.execution_report_sequence(execution_id)

    def get_execution(self, execution_id, *, header=False):
        return copy.deepcopy(self._execution(execution_id, header=header))

    def _new_instance(
        self,
        group_id,
        *,
        slot=None,
        task_key=None,
        task_ref=None,
        trigger=None,
        permissions=None,
        claim_candidate=False,
        binding_kind=None,
        ephemeral=None,
        close_on=None,
    ):
        if group_id not in self.config.groups:
            raise ResearchError("invalid_group", "Unknown instance group")
        group = self.config.groups[group_id]
        role_id = group["character"]
        self.state.require_role(role_id)
        self.state.require_phase(role_id)
        if permissions is not None:
            permissions = validate_permissions(
                permissions, self.config.states, "instance.permissions",
                self.config.characters[role_id]["permissions"],
            )
        instance_id = new_id("instance")
        if slot is not None or binding_kind == "task" or ephemeral:
            from cordate.tools.workspace import ensure_directory
            ensure_directory(self.store.path.parent, instance_id)
        record = {
            "instance_id": instance_id,
            "group_id": group_id,
            "role_id": role_id,
            "status": "idle",
            "slot": slot,
            "task_key": task_key,
            "task_ref": task_ref,
            "trigger": copy.deepcopy(trigger),
            "current_task": task_ref,
            "cycles": 0,
            "flow_id": None,
            "step_index": 0,
            "flow_sessions": {},
            "step_outputs": {},
            "flow_usage": {"tokens": 0, "execution_seconds": 0.0},
            "flow_reserved": {"tokens": 0, "execution_seconds": 0.0},
            "current_execution": None,
            "permissions": permissions,
            "close_mode": None,
            "created_at": utc_now(),
            "attempt": 0,
        }
        if claim_candidate:
            record["claim_candidate"] = True
        if binding_kind is not None:
            record["binding_kind"] = binding_kind
        if ephemeral is not None:
            record["ephemeral"] = bool(ephemeral)
        if close_on is not None:
            record["close_on"] = close_on
        due = initial_loop_run(self._loop_config(group_id), time.time())
        if due is not None:
            record["next_run_at"] = due
        self.store.put_local("instances", instance_id, record)
        return record

    def _loop_config(self, group_id):
        group = self.config.groups.get(group_id) or {}
        role = self.config.characters.get(group.get("character"), {})
        return {
            **(role.get("execution", {}).get("loop") or {}),
            **((group.get("execution") or {}).get("loop") or {}),
        }

    async def spawn(self, group_id, *, permissions=None):
        async with self._lock:
            return self._new_instance(group_id, permissions=permissions)

    async def _find(self, material, where, limit=1000):
        if hasattr(self.state, "find_records"):
            result = await _await(self.state.find_records(material, where, limit))
            return result.get("items", []) if isinstance(result, dict) else result
        raise ResearchError(
            "unsupported_operation",
            "State service must provide internal completion scanning",
        )

    async def _project_completed(self):
        return await _await(self.state.project_complete())

    async def _check_project_control(self):
        snapshot = await self.state.control_snapshot("project", "budget")
        self._check_project_snapshot(snapshot)

    @staticmethod
    def _check_project_snapshot(snapshot):
        status = snapshot.get("project", {}).get("status", "running")
        if status != "running":
            raise ResearchError(
                "project_" + status,
                "Project control does not permit research execution",
            )
        budget = snapshot.get("budget", {})
        # Fully reserved allowance is not consumed allowance. Existing grants
        # remain usable when A == 0, until true usage or explicit control stops it.
        for limit, used in (
            ("token_limit", "used_tokens"),
            ("execution_time_limit", "used_seconds"),
        ):
            if budget.get(limit) is not None and budget.get(used, 0) >= budget[limit]:
                raise ResearchError(
                    "project_budget_exhausted",
                    "Project cumulative usage reached its configured limit",
                )

    def _has_task_result(self, instance):
        binding = instance.get("trigger")
        if not binding:
            return None
        event = self.state._control()["trigger_events"].get(binding["event_id"], {})
        slot = slot_label(instance["role_id"], binding["index"])
        if event.get("resolution") or slot in event.get("results", {}):
            return True
        trigger_id = event.get("trigger_id")
        if trigger_id in self.config.task_result_rules or "result" in self.config.triggers.get(trigger_id, {}):
            return False
        return None

    async def _task_done(self, instance):
        # New task bindings are settled explicitly against the task record by
        # _settle_task_binding. Legacy role.task_completion and trigger result
        # checks must never close a resident or dedicated task instance.
        if instance.get("binding_kind") == "task":
            return False
        result = self._has_task_result(instance)
        if result is not None:
            return result
        role = self.config.characters.get(instance["role_id"])
        if not role:
            return False
        completion = role.get("task_completion", {})
        ref = (
            instance.get("task_ref")
            if instance.get("trigger")
            else instance.get("current_task")
        )
        if not completion or not ref:
            return False
        if completion.get("material") not in (None, ref["material"]):
            return False
        where = {"id": ref["id"]}
        if not instance.get("trigger"):
            where["record_state"] = "active"
        records = await self._find(ref["material"], where)
        return any(
            task_result_matches(r, completion)
            for r in records
        )

    # ------------------------------------------------------------------
    # Task-material binding and dispatch (the new task system)

    def _task_material(self):
        return task_semantics.task_material(self.config)

    @staticmethod
    def _task_domain(record):
        domain = record.get("domain") if isinstance(record, dict) else None
        return domain if isinstance(domain, dict) else {}

    @staticmethod
    def _task_key_for_record(material, record):
        return task_semantics.task_key_for_record(material, record)

    @staticmethod
    def _task_priority_rank(record):
        value = Runtime._task_domain(record).get("priority")
        if isinstance(value, int) and not isinstance(value, bool):
            return max(0, min(3, value))
        if isinstance(value, str):
            if value in _TASK_PRIORITY:
                return _TASK_PRIORITY[value]
            if len(value) == 2 and value[0] == "P" and value[1] in "0123":
                return int(value[1])
        return 3

    @staticmethod
    def _task_is_terminal(record):
        return bool(
            not isinstance(record, dict)
            or record.get("record_state") != "active"
            or task_semantics.is_terminal_status(record)
        )

    def _is_ephemeral_task_instance(self, instance):
        if instance.get("ephemeral"):
            return True
        group = self.config.groups.get(instance.get("group_id")) or {}
        return "count" not in group

    @staticmethod
    def _task_assigned_target_matches(instance, domain):
        target = domain.get("target")
        if target in (None, "", "*"):
            return True
        if not isinstance(target, str):
            return False
        return target == instance.get("role_id") or target == instance.get("instance_id")

    def _task_instance_fits(self, instance, record):
        if self._task_is_terminal(record):
            return False
        domain = self._task_domain(record)
        if domain.get("assignee") != instance.get("role_id"):
            return False
        dispatch = domain.get("dispatch")
        group = self.config.groups.get(instance.get("group_id")) or {}
        resident = "count" in group
        if dispatch == "dedicated":
            return not resident
        if dispatch == "assigned":
            return resident and self._task_assigned_target_matches(instance, domain)
        if dispatch == "claimed":
            return group_claimable(self.config, instance.get("group_id"))
        return False

    @staticmethod
    def _task_preemptible(record):
        return Runtime._task_domain(record).get("preemptible") is True

    async def _task_record_for_instance(self, instance):
        ref = instance.get("task_ref")
        if not isinstance(ref, dict):
            return None
        material, record_id = ref.get("material"), ref.get("id")
        if not isinstance(material, str) or not isinstance(record_id, str):
            return None
        rows = await self._find(material, {"id": record_id}, 1)
        return copy.deepcopy(rows[0]) if rows else None

    async def _pending_task_records(self):
        material = self._task_material()
        if not material or not self.state.ready:
            return material, []
        rows = await self._find(
            material,
            {"record_state": "active", "status": "pending"},
            1000,
        )
        pending = [
            copy.deepcopy(row)
            for row in rows
            if isinstance(row, dict)
            and row.get("record_state") == "active"
            and row.get("status") == "pending"
        ]
        pending.sort(
            key=lambda row: (
                self._task_priority_rank(row),
                str(row.get("created_at") or ""),
                str(row.get("id") or ""),
            )
        )
        return material, pending

    def _task_prompt_info(self, instance, record):
        ref = instance.get("task_ref") if isinstance(instance.get("task_ref"), dict) else {}
        domain = self._task_domain(record)
        type_def = task_semantics.task_type(
            self.config, domain.get("kind")
        ) or {}
        stage_def = task_semantics.stage_definition(
            type_def, domain.get("stage")
        ) or {}

        def pick(key):
            for source in (stage_def, type_def):
                if isinstance(source, dict):
                    value = source.get(key)
                    if value not in (None, ""):
                        return value
            return None

        outcomes = pick("outcomes")
        if isinstance(outcomes, dict):
            allowed = [str(name) for name in outcomes]
        elif isinstance(outcomes, list):
            allowed = [str(name) for name in outcomes if isinstance(name, str)]
        else:
            allowed = []
        result_fields = pick("result")
        return {
            "material": ref.get("material"),
            "record_id": ref.get("id"),
            "kind": domain.get("kind"),
            "stage": domain.get("stage"),
            "stage_attempt": domain.get("stage_attempt"),
            "priority": domain.get("priority"),
            "assignee": domain.get("assignee"),
            "dispatch": domain.get("dispatch"),
            "title": pick("title"),
            "guide": pick("guide"),
            "outcomes": allowed,
            "result_fields": (
                copy.deepcopy(result_fields)
                if isinstance(result_fields, (dict, list))
                else {}
            ),
        }

    def _task_claim_release_operation(self, instance, task_key):
        return "release_task_claim_" + digest(
            [instance["instance_id"], task_key]
        )

    def _task_claim_release_command(self, instance, task_key):
        return {
            "kind": "release_task_claim",
            "instance_id": instance["instance_id"],
            "task_key": task_key,
            "node_id": instance.get("node_id") or self.config.node_id,
            "role_id": instance.get("role_id"),
        }

    async def _release_task_claim(self, instance, task_key):
        if not isinstance(task_key, str) or not task_key:
            return True
        operation_id = self._task_claim_release_operation(instance, task_key)
        command = self._task_claim_release_command(instance, task_key)
        try:
            receipt = await self.state.submit_control_change(
                command, operation_id=operation_id
            )
        except ResearchError as exc:
            receipt = {
                "status": "unknown",
                "operation_id": operation_id,
                "error": exc.to_dict(),
            }
        if receipt.get("status") == "committed":
            pending = instance.get("pending_task_claim_releases")
            if isinstance(pending, list):
                remaining = [
                    item
                    for item in pending
                    if not (
                        isinstance(item, dict)
                        and item.get("task_key") == task_key
                    )
                ]
                if remaining:
                    instance["pending_task_claim_releases"] = remaining
                else:
                    instance.pop("pending_task_claim_releases", None)
            return True
        pending = instance.get("pending_task_claim_releases")
        if not isinstance(pending, list):
            pending = []
            instance["pending_task_claim_releases"] = pending
        if not any(
            isinstance(item, dict) and item.get("task_key") == task_key
            for item in pending
        ):
            pending.append(
                {"task_key": task_key, "operation_id": operation_id}
            )
        return False

    async def _retry_task_claim_releases(self, instances):
        for instance in instances:
            pending = instance.get("pending_task_claim_releases")
            if not isinstance(pending, list) or not pending:
                continue
            remaining = []
            for item in pending:
                if not isinstance(item, dict):
                    continue
                task_key = item.get("task_key")
                operation_id = item.get("operation_id")
                if not isinstance(task_key, str) or not isinstance(operation_id, str):
                    continue
                command = self._task_claim_release_command(instance, task_key)
                try:
                    receipt = await self.state.submit_control_change(
                        command, operation_id=operation_id
                    )
                except ResearchError:
                    receipt = {"status": "unknown"}
                if receipt.get("status") != "committed":
                    remaining.append(item)
            if remaining:
                instance["pending_task_claim_releases"] = remaining
            else:
                instance.pop("pending_task_claim_releases", None)
            self.store.put_local("instances", instance["instance_id"], instance)

    @staticmethod
    def _clear_task_binding(instance):
        for key in (
            "task_key",
            "task_ref",
            "current_task",
            "binding_kind",
            "ephemeral",
            "close_on",
        ):
            instance.pop(key, None)

    def _resume_resident_loop(self, instance):
        instance.pop("next_run_at", None)
        group_id = instance.get("group_id")
        if group_id in self.config.groups:
            due = initial_loop_run(
                self._loop_config(group_id), time.time()
            )
            if due is not None:
                instance["next_run_at"] = due

    def _instance_can_take_task(self, instance, record):
        if self._task_is_terminal(record) or record.get("status") != "pending":
            return False
        domain = self._task_domain(record)
        if domain.get("assignee") != instance.get("role_id"):
            return False
        dispatch = domain.get("dispatch")
        group_id = instance.get("group_id")
        group = self.config.groups.get(group_id) or {}
        resident = "count" in group
        if dispatch == "assigned":
            if not resident or not self._task_assigned_target_matches(
                instance, domain
            ):
                return False
        elif dispatch == "claimed":
            if not group_claimable(self.config, group_id):
                return False
        else:
            return False
        role_id = instance.get("role_id")
        if not self.state.role_allowed(role_id):
            return False
        if not self.state.phase_allows(role_id):
            return False
        role = self.config.characters.get(role_id) or {}
        if (
            role.get("placement") == "master_only"
            and self.config.node_id
            != self.config.project.get("master_node_id")
        ):
            return False
        try:
            requirements = requirements_from_record(record)
            resolved = self.config.resolve(
                group_id,
                instance_permissions=instance.get("permissions"),
            )
            self.require_runtime_binding(resolved)
            if dispatch == "claimed" and not claim_tools_selected(resolved):
                return False
            return group_eligibility(
                self.config, group_id, requirements, resolved=resolved
            )["matched"]
        except ResearchError:
            return False

    async def _has_higher_priority_task(
        self, instance, current_record, pending_records=None
    ):
        if not self._task_preemptible(current_record):
            return False
        material = self._task_material()
        if not material:
            return False
        if pending_records is None:
            _, pending_records = await self._pending_task_records()
        current_id = current_record.get("id")
        current_rank = self._task_priority_rank(current_record)
        claims = self.state._control().get("claims", {})
        for record in pending_records:
            if not isinstance(record, dict) or record.get("id") == current_id:
                continue
            if self._task_priority_rank(record) >= current_rank:
                continue
            key = self._task_key_for_record(material, record)
            if key is None or key in claims:
                continue
            if self._instance_can_take_task(instance, record):
                return True
        return False

    def _dedicated_group_for_task(self, assignee, record, instances):
        if not isinstance(assignee, str) or assignee not in self.config.characters:
            return None
        if not self.state.role_allowed(assignee):
            return None
        if not self.state.phase_allows(assignee):
            return None
        role = self.config.characters[assignee]
        if (
            role.get("placement") == "master_only"
            and self.config.node_id
            != self.config.project.get("master_node_id")
        ):
            return None
        try:
            requirements = requirements_from_record(record)
        except ResearchError:
            return None
        for group_id, group in self.config.groups.items():
            if "max_concurrent" not in group:
                continue
            if group.get("character") != assignee:
                continue
            limit = group.get("max_concurrent")
            if limit is not None:
                active = sum(
                    1
                    for instance in instances
                    if instance.get("group_id") == group_id
                    and instance.get("status") != "closed"
                )
                if active >= limit:
                    continue
            try:
                resolved = self.config.resolve(group_id)
                self.require_runtime_binding(resolved)
                if not group_eligibility(
                    self.config, group_id, requirements, resolved=resolved
                )["matched"]:
                    continue
            except ResearchError:
                continue
            return group_id
        return None

    def _unbound_resident_for_task(self, assignee, record, instances):
        if not isinstance(assignee, str):
            return None
        candidates = []
        for instance in instances:
            if instance.get("status") not in {"idle", "prepared"}:
                continue
            if instance.get("current_execution") or instance.get("close_mode"):
                continue
            if instance.get("role_id") != assignee:
                continue
            if (
                instance.get("trigger")
                or instance.get("task_ref")
                or instance.get("task_key")
                or instance.get("current_task")
                or instance.get("binding_kind")
            ):
                continue
            group = self.config.groups.get(instance.get("group_id")) or {}
            if "count" not in group:
                continue
            if not self._instance_can_take_task(instance, record):
                continue
            candidates.append(instance)
        if not candidates:
            return None
        candidates.sort(key=lambda item: str(item.get("instance_id") or ""))
        return candidates[0]

    async def _refresh_task_bindings(self, instances):
        await self._retry_task_claim_releases(instances)
        material = self._task_material()
        if not material or not self.state.ready:
            return
        _, pending = await self._pending_task_records()
        for instance in instances:
            if (
                instance.get("status") == "closed"
                or instance.get("binding_kind") != "task"
            ):
                continue
            if instance.get("current_execution"):
                # A running execution is settled at its confirmed round
                # boundary; never swap task bindings mid-round.
                continue
            old_key = instance.get("task_key")
            record = await self._task_record_for_instance(instance)
            terminal = record is None or self._task_is_terminal(record)
            fits = (
                False
                if terminal
                else self._task_instance_fits(instance, record)
            )
            if terminal or not fits:
                await self._release_task_claim(instance, old_key)
                if self._is_ephemeral_task_instance(instance):
                    await self._stop_locked(
                        instance, "immediate", "task_completed"
                    )
                else:
                    self._clear_task_binding(instance)
                    instance["status"] = "idle"
                    self._resume_resident_loop(instance)
                    self.store.put_local(
                        "instances", instance["instance_id"], instance
                    )
                continue
            new_key = self._task_key_for_record(material, record)
            if new_key and new_key != old_key:
                await self._release_task_claim(instance, old_key)
                instance["task_key"] = new_key
            ref = {"material": material, "id": record["id"]}
            instance["task_ref"] = ref
            instance["current_task"] = dict(ref)
            if not self._is_ephemeral_task_instance(instance):
                if await self._has_higher_priority_task(
                    instance, record, pending
                ):
                    await self._release_task_claim(
                        instance, instance.get("task_key")
                    )
                    self._clear_task_binding(instance)
                    instance["status"] = "idle"
                    self._resume_resident_loop(instance)
            self.store.put_local(
                "instances", instance["instance_id"], instance
            )

    async def _reconcile_task_dispatch(self):
        material = self._task_material()
        if not material or not self.state.ready:
            return
        _, pending_records = await self._pending_task_records()
        if not pending_records:
            return
        instances = self.list_instances(include_history=False)
        claims = self.state._control().get("claims", {})
        local_keys = {
            instance.get("task_key")
            for instance in instances
            if instance.get("status") != "closed"
            and instance.get("binding_kind") == "task"
            and instance.get("task_key")
        }
        for record in pending_records:
            domain = self._task_domain(record)
            dispatch = domain.get("dispatch")
            assignee = domain.get("assignee")
            key = self._task_key_for_record(material, record)
            if (
                not key
                or key in claims
                or key in local_keys
            ):
                continue
            if dispatch == "dedicated":
                group_id = self._dedicated_group_for_task(
                    assignee, record, instances
                )
                if group_id is None:
                    continue
                ref = {"material": material, "id": record["id"]}
                created = self._new_instance(
                    group_id,
                    task_key=key,
                    task_ref=ref,
                    trigger=None,
                    binding_kind="task",
                    ephemeral=True,
                    close_on="task",
                )
                instances.append(created)
                local_keys.add(key)
            elif dispatch == "assigned":
                instance = self._unbound_resident_for_task(
                    assignee, record, instances
                )
                if instance is None:
                    continue
                ref = {"material": material, "id": record["id"]}
                instance.update(
                    task_key=key,
                    task_ref=ref,
                    current_task=dict(ref),
                    binding_kind="task",
                    ephemeral=False,
                )
                instance.pop("next_run_at", None)
                self.store.put_local(
                    "instances", instance["instance_id"], instance
                )
                local_keys.add(key)

    async def _settle_task_binding(self, instance, *, force_close=False):
        material = self._task_material()
        old_key = instance.get("task_key")
        ephemeral = self._is_ephemeral_task_instance(instance)
        if force_close:
            await self._release_task_claim(instance, old_key)
            if not ephemeral:
                self._clear_task_binding(instance)
            return "closed"
        record = await self._task_record_for_instance(instance)
        if (
            record is None
            or self._task_is_terminal(record)
            or not self._task_instance_fits(instance, record)
        ):
            await self._release_task_claim(instance, old_key)
            if ephemeral:
                instance["close_reason"] = "task_completed"
                return "closed"
            self._clear_task_binding(instance)
            self._resume_resident_loop(instance)
            return "unbound"
        new_key = self._task_key_for_record(material, record)
        if new_key and new_key != old_key:
            await self._release_task_claim(instance, old_key)
            instance["task_key"] = new_key
        ref = {"material": material, "id": record["id"]}
        instance["task_ref"] = ref
        instance["current_task"] = dict(ref)
        if not ephemeral:
            if await self._has_higher_priority_task(instance, record):
                await self._release_task_claim(
                    instance, instance.get("task_key")
                )
                self._clear_task_binding(instance)
                self._resume_resident_loop(instance)
                return "unbound"
        return "continued"

    async def _bind_task_input(self, execution):
        info = execution.get("spec", {}).get("task")
        if not isinstance(info, dict) or execution.get("task_input_bound"):
            return
        material = info.get("material")
        record_id = info.get("record_id")
        if not isinstance(material, str) or not isinstance(record_id, str):
            return
        principal = Principal.from_dict(execution["principal"])
        projected = None
        try:
            got = await self.state.call(
                "state.get",
                {"material": material, "id": record_id},
                principal,
            )
            projected = got.get("record", got)
        except ResearchError as exc:
            if exc.code not in {
                "permission_denied",
                "not_found_or_not_visible",
                "material_not_selected",
            }:
                raise
        suffix = task_input_text(
            info,
            record=projected if isinstance(projected, dict) else None,
            instance_id=execution.get("instance_id"),
        )
        spec = execution["spec"]
        if "input_messages" in spec:
            spec["input_messages"].append({"role": "user", "content": suffix})
        else:
            spec["prompt"] = "\n\n".join(
                filter(None, (spec.get("prompt"), suffix))
            )
        execution["task_input_bound"] = True
        self.store.put_local(
            "executions", execution["execution_id"], execution
        )

    def _candidate_can_read(self, binding, principal):
        try:
            return self.state.check_trigger_input(binding, principal, allow_omission=True)
        except ResearchError as exc:
            if exc.code in {"permission_denied", "role_placement"}:
                return False
            raise

    async def _load_extensions(self):
        if not self.extensions_active():
            return ()
        if self.extension_loader is not None:
            async with self._extension_lock:
                if self.extension_loader is not None:
                    self.extensions = await self.extension_loader()
                    self.extension_loader = None
        return self.extensions if self.extensions_active() else ()

    @asynccontextmanager
    async def _reconcile_after_catch_up(self):
        async with AsyncExitStack() as catch_up:
            await catch_up.enter_async_context(self._catch_up_lock)
            while True:
                async with self._lock:
                    if not self.state.ready or self.configuration_error or self.state.trigger_catch_up_ready:
                        # The ordinary lock now orders reconciliation and admission.
                        await catch_up.aclose()
                        yield
                        return
                # Reports, stops and configuration adoption only need the
                # lifecycle lock. Recheck the current epoch after the wait.
                await self.state.ensure_trigger_events()

    @asynccontextmanager
    async def _admission_lock(self):
        while True:
            async with self._lock:
                if not self._catch_up_lock.locked():
                    yield
                    return
            # Release the lifecycle lock before waiting for reconciliation.
            async with self._catch_up_lock:
                pass

    async def reconcile(self, *, include_history=True):
        if self.state.goal_material and not self.configuration_error:
            await self.state.initialize_goal()
        for extension in await self._load_extensions():
            await _await(extension.reconcile())
        async with self._reconcile_after_catch_up():
            instances = self.list_instances(include_history=False)
            project_done = (
                await self._project_completed() if self.state.ready else False
            )
            for instance in instances:
                if instance.get("pending_release"):
                    await self._release(instance)
                if instance["status"] == "closed":
                    continue
                if instance.get("close_mode") == "immediate" and not instance.get("current_execution"):
                    await self._stop_locked(instance, "immediate", instance.get("close_reason") or "manual")
                    continue
                group = self.config.groups.get(instance["group_id"])
                if group is None or instance["role_id"] not in self.config.characters:
                    await self._stop_locked(
                        instance, "immediate", "configuration_removed"
                    )
                    continue
                if project_done:
                    await self._stop_locked(instance, "immediate", "project_completed")
                elif self.state.goal_material and self.state.ready:
                    eid = instance.get("current_execution")
                    grant = self.state._control()["executions"].get(eid) if eid else None
                    if not self.state.phase_allows(instance["role_id"], grant):
                        if not instance.get("close_mode") and instance["status"] != "waiting_phase":
                            await self._stop_locked(instance, "immediate", "phase_changed")
                    elif instance["status"] == "waiting_phase":
                        instance["status"] = "idle"
                        self.store.put_local("instances", instance["instance_id"], instance)
                if (
                    not project_done
                    and instance.get("claim_candidate")
                    and not instance.get("trigger")
                    and not instance.get("task_key")
                    and not instance.get("task_ref")
                    and not instance.get("close_mode")
                ):
                    try:
                        resolved, _ = self._resolve(instance)
                    except ResearchError:
                        resolved = None
                    if not (
                        group_claimable(self.config, instance["group_id"])
                        and claim_tools_selected(resolved)
                    ):
                        await self._stop_locked(instance, "immediate", "claim_disabled")
                        continue
                if not project_done and instance.get("trigger") and not instance.get("current_execution"):
                    snapshot = self.state._control()
                    claim = snapshot.get("claims", {}).get(instance.get("task_key"))
                    event = snapshot.get("trigger_events", {}).get(
                        instance["trigger"]["event_id"]
                    )
                    disabled = not rule_enabled(self.config, event)
                    reason = "trigger_unavailable"
                    if not disabled and self.state.ready and claim is None and instance.get("discussion_wait"):
                        disabled = True
                        reason = "trigger_claim_lost"
                    if not disabled and self.state.ready and claim is None:
                        base = self.config.resolve(instance["group_id"], instance_permissions=instance.get("permissions"))
                        disabled = not self._candidate_can_read(instance["trigger"], self._principal(instance, base))
                        if disabled:
                            reason = "trigger_source_unreadable"
                    if not disabled and self.state.ready:
                        source = await self._find(
                            event["source"]["material"],
                            {
                                "id": event["source"]["id"],
                                "record_state": event["source_state"],
                            },
                            1,
                        )
                        disabled = disabled or not source
                    completed = (
                        (event or {})
                        .get("closed", {})
                        .get(
                            slot_label(
                                instance["role_id"], instance["trigger"]["index"]
                            )
                        )
                    )
                    closed_elsewhere = bool(
                        completed
                        and not (
                            completed["instance_id"] == instance["instance_id"]
                            and completed["node_id"] == self.config.node_id
                            and instance["trigger"]["attempt"] > completed["attempt"]
                        )
                    )
                    if (
                        disabled
                        or (claim and claim["instance_id"] != instance["instance_id"])
                        or closed_elsewhere
                    ):
                        await self._stop_locked(
                            instance, "immediate", reason
                        )
                        continue
                # Some roles must finish a native handoff after its terminal
                # status commits. Keep that round alive; settlement still closes
                # the completed task after confirmed exit. Explicit stops,
                # project completion and limits retain their usual behavior.
                finishing_round = bool(
                    instance.get("current_execution")
                    and (self._has_task_result(instance) or self.config.characters[instance["role_id"]]
                         .get("task_completion", {}).get("after_round", False))
                )
                if not project_done and self.state.ready and not finishing_round and await self._task_done(instance):
                    if (
                        instance.get("task_key")
                        or instance.get("close_mode") == "after_current_task"
                    ):
                        await self._stop_locked(instance, "immediate", "task_completed")
                if (not project_done and self.state.ready and not self.configuration_error
                        and not instance.get("current_execution")
                        and instance["status"] in {"idle", "waiting_feedback", "waiting_discussion"}):
                    if instance.get("discussion_wait"):
                        resolved, step = self._resolve(instance)
                        selected, _ = await self._validate_selection(instance, resolved, step)
                        addressed = discussion.wait_response(self, instance, resolved, selected)
                        desired = "idle" if addressed else "waiting_discussion"
                    elif instance.get("feedback_wait"):
                        resolved, step = self._resolve(instance)
                        wake = await feedback.ready(self, instance, resolved, step)
                        addressed = await self._pending_discussion(instance, resolved, step) if not wake else {}
                        desired = "idle" if wake or addressed else "waiting_feedback"
                    else:
                        desired = instance["status"]
                    if instance["status"] != desired:
                        instance["status"] = desired
                        self.store.put_local("instances", instance["instance_id"], instance)
                execution_id = instance.get("current_execution")
                if execution_id:
                    status = self.store.execution_status(execution_id)
                    if status is None:
                        raise ResearchError("not_found", "Execution does not exist")
                    if (
                        status == "admitting"
                        and instance.get("close_mode") == "immediate"
                    ):
                        execution = self._execution(execution_id)
                        receipt = await self.state.submit_control_change(
                            execution["admission"],
                            operation_id=execution["admission_operation"],
                        )
                        if receipt["status"] == "committed":
                            execution["status"] = "prepared"
                            self.store.put_local("executions", execution_id, execution)
                            await self._stop_locked(
                                instance,
                                "immediate",
                                instance.get("close_reason", "manual"),
                            )
                        elif receipt["status"] == "rejected":
                            self._reject_admission(execution, instance)
                            await self._release(instance)
                    elif status == "settling":
                        await self._settle_and_advance(self._execution(execution_id))
            # Accounting and already-submitted effects outlive worker exit.
            # Their recovery never replays a worker or blocks its next round.
            for _, execution in self.store.recovery_executions():
                if execution.get("end_receipt", {}).get("status") == "saved_locally":
                    receipt = self.store.operation_receipt("end_" + execution["execution_id"])
                    if receipt:
                        execution["end_receipt"] = receipt
                        self.store.put_local("executions", execution["execution_id"], execution)
                if execution.get("accounting_pending"):
                    await self._settle_accounting(execution, use_outbox=True)
                if execution.get("effects_pending"):
                    effects = await _await(
                        self.tools.execution_effects_status(
                            execution["execution_id"]
                        )
                    )
                    if effects["ready"]:
                        execution.pop("effects_pending", None)
                        if hasattr(self.tools, "retire_execution"):
                            self.tools.retire_execution(execution["execution_id"])
                        self.store.put_local(
                            "executions", execution["execution_id"], execution
                        )
            if project_done or not self.state.ready or self.configuration_error or not self.state.trigger_catch_up_ready:
                return self.list_instances(include_history=include_history)
            # Finite completed slots remain occupied: count is not a restart policy.
            instances = self.list_instances(include_history=False)
            await self._refresh_task_bindings(instances)
            instances = self.list_instances(include_history=False)
            snapshot = self.state._control()
            instances_by_group = {}
            known = set()
            for instance in instances:
                gid = instance["group_id"]
                instances_by_group.setdefault(gid, []).append(instance)
                if instance["status"] != "closed":
                    known.add((gid, instance.get("task_key")))
            for gid, group in self.config.groups.items():
                if not self.state.role_allowed(group["character"]):
                    continue
                role = self.config.characters[group["character"]]
                if role.get(
                    "placement", "any_node"
                ) == "master_only" and self.config.node_id != self.config.project.get(
                    "master_node_id"
                ):
                    continue
                group_instances = instances_by_group.get(gid, ())
                if "count" in group:
                    target = group.get("count", 0)
                    by_slot = {
                        i["slot"]: i
                        for i in group_instances
                        if i.get("slot") is not None
                    }
                    for slot in range(target):
                        if slot not in by_slot and self.state.phase_allows(role["id"]):
                            self._new_instance(gid, slot=slot)
                    for slot, instance in by_slot.items():
                        if slot >= target and instance["status"] != "closed":
                            await self._stop_locked(
                                instance, "immediate", "group_scaled_down"
                            )
                else:
                    if not self.state.phase_allows(role["id"]):
                        continue
                    active = sum(i["status"] != "closed" for i in group_instances)
                    limit = group["max_concurrent"]
                    capacity = math.inf if limit is None else limit - active
                    if capacity <= 0:
                        continue
                    group_resolved = self.config.resolve(gid)
                    can_claim = (
                        group_claimable(self.config, gid)
                        and claim_tools_selected(group_resolved)
                    )
                    unbound = (
                        sum(
                            1
                            for i in group_instances
                            if i["status"] != "closed"
                            and not i.get("trigger")
                            and not i.get("task_key")
                            and not i.get("task_ref")
                        )
                        if limit is None
                        else 0
                    )
                    principal = None
                    for event in snapshot["trigger_events"].pending_events(role["id"]):
                        if not rule_enabled(self.config, event):
                            continue
                        available = []
                        for index in range(event["roles"].get(role["id"], 0)):
                            slot = slot_label(role["id"], index)
                            if (event.get("resolution") or slot in event.get("closed", {})
                                    or slot in event.get("results", {})):
                                continue
                            key = slot_key(event["id"], role["id"], index)
                            if (gid,key) not in known and key not in snapshot["claims"]:
                                available.append((index,key))
                                if len(available) == capacity:
                                    break
                        if not available:
                            continue
                        if principal is None:
                            candidate = {"role_id":role["id"], "instance_id":"unstarted-candidate"}
                            principal = self._principal(candidate, group_resolved)
                        binding = {"event_id":event["id"], "index":available[0][0], "attempt":0}
                        if not self._candidate_can_read(binding, principal):
                            continue
                        ref = event["source"]
                        source = await self._find(ref["material"], {"id":ref["id"],"record_state":event["source_state"]}, 1)
                        if not source:
                            continue
                        try:
                            requirements = requirements_from_record(source[0])
                        except ResearchError:
                            # Fail closed without letting malformed task metadata
                            # break scheduling for unrelated events.
                            continue
                        if requirements["dispatch_mode"] == "passive_claim":
                            # Pooled tasks stay unassigned until an enabled
                            # instance claims a seat through task.claim.  A
                            # claimable max_concurrent group spawns unbound
                            # work instances sized to the open seats instead.
                            if not can_claim:
                                continue
                            if not event_group_eligibility(
                                self.config,
                                gid,
                                event,
                                requirements,
                                resolved=group_resolved,
                            )["matched"]:
                                continue
                            completion = role.get("task_completion", {})
                            if (
                                event["trigger_id"] not in self.config.task_result_rules
                                and "result" not in self.config.triggers[event["trigger_id"]]
                                and completion.get("material") in (None, ref["material"])
                                and task_result_matches(source[0], completion)
                            ):
                                continue
                            claims = snapshot["claims"]
                            live = sum(
                                1
                                for claim in claims.values()
                                if isinstance(claim, dict)
                                and claim.get("task_ref") == ref
                            )
                            max_claims = requirements.get("max_claims")
                            if max_claims is not None:
                                if live >= max_claims:
                                    continue
                                open_seats = min(len(available), max_claims - live)
                            else:
                                open_seats = len(available)
                            if open_seats <= 0:
                                continue
                            if limit is None:
                                spawn = max(0, open_seats - unbound)
                            else:
                                spawn = min(open_seats, int(capacity))
                            if spawn <= 0:
                                continue
                            if not self.state.ready or not self.state.trigger_catch_up_ready:
                                return self.list_instances(include_history=include_history)
                            for _ in range(spawn):
                                self._new_instance(gid, claim_candidate=True)
                            if limit is None:
                                unbound += spawn
                            else:
                                capacity -= spawn
                                if capacity <= 0:
                                    break
                            continue
                        if has_restrictions(requirements) and not event_group_eligibility(
                            self.config, gid, event, requirements
                        )["matched"]:
                            continue
                        completion = role.get("task_completion", {})
                        if (event["trigger_id"] not in self.config.task_result_rules
                                and "result" not in self.config.triggers[event["trigger_id"]]
                                and completion.get("material") in (None, ref["material"])
                                and task_result_matches(source[0], completion)):
                            continue
                        if not self.state.ready or not self.state.trigger_catch_up_ready:
                            return self.list_instances(include_history=include_history)
                        for index,key in available:
                            self._new_instance(gid, task_key=key, task_ref=copy.deepcopy(ref),
                                               trigger={"event_id":event["id"], "index":index, "attempt":0})
                            known.add((gid,key))
                        capacity -= len(available)
                        if capacity == 0:
                            break
            await self._reconcile_task_dispatch()
            return self.list_instances(include_history=include_history)

    def require_runtime_binding(self, resolved):
        where = " / ".join(filter(None, [resolved["group"], resolved.get("step_id")]))
        if resolved.get("model") in (None, "", "YOUR_MODEL_ID"):
            raise ResearchError("model_required", f"请在课题运行设置中为 {where} 选择模型")
        if self.config.deployment["execution_source"] != "host" and not resolved.get("executor"):
            raise ResearchError("executor_required", f"请在课题运行设置中为 {where} 选择执行端")

    def _resolve(self, instance):
        group = self.config.groups.get(instance["group_id"])
        if group is None:
            raise ResearchError("configuration_removed", "Instance group was removed")
        initial = self.config.resolve(
            instance["group_id"], instance_permissions=instance.get("permissions")
        )
        if initial.get("execution_mode") != "flow":
            if instance.get("flow_id") is not None:
                instance.update(
                    flow_id=None,
                    step_index=0,
                    flow_sessions={},
                    step_outputs={},
                    flow_usage={"tokens": 0, "execution_seconds": 0.0},
                    flow_reserved={"tokens": 0, "execution_seconds": 0.0},
                )
                instance.pop("last_session", None)
                instance.pop("next_session", None)
                self.store.put_local("instances", instance["instance_id"], instance)
            return initial, None
        flow_id = initial["flow_id"]
        flow = self.config.flows[flow_id]
        if instance.get("flow_id") != flow_id or instance.get("step_index", 0) >= len(
            flow["steps"]
        ):
            instance.update(
                flow_id=flow_id,
                step_index=0,
                flow_sessions={},
                step_outputs={},
                flow_usage={"tokens": 0, "execution_seconds": 0.0},
                flow_reserved={"tokens": 0, "execution_seconds": 0.0},
            )
            instance.pop("last_session", None)
            instance.pop("next_session", None)
            self.store.put_local("instances", instance["instance_id"], instance)
        step = flow["steps"][instance["step_index"]]
        resolved = self.config.resolve(
            instance["group_id"],
            step=step["id"],
            instance_permissions=instance.get("permissions"),
        )
        return resolved, step

    def _principal(self, instance, resolved, execution_id=None, selected=None):
        return Principal(
            project_id=self.config.project_id,
            node_id=self.config.node_id,
            role_id=instance["role_id"],
            instance_id=instance["instance_id"],
            execution_id=execution_id,
            permission_layers=tuple(resolved.get("permissions_layers", [])),
            selected_materials=selected,
            config_version=self.config.version,
        )

    async def _validate_selection(self, instance, resolved, step):
        if not step or step.get("state_input") != "selected_material_only":
            return None, None
        handoff = instance["step_outputs"].get(step.get("input_from_step")) or {}
        previous = handoff.get("value") if isinstance(handoff, dict) else None
        if not isinstance(previous, dict) or not isinstance(
            previous.get("material_refs"), list
        ):
            return [], {
                "material_refs": [],
                "records": [],
                "input_error": "前一步结束时未选定材料，请在本轮处理缺少输入的情况。",
            }
        selected, records = [], []
        principal = self._principal(instance, resolved)
        for ref in previous["material_refs"]:
            if (
                not isinstance(ref, dict)
                or not isinstance(ref.get("material"), str)
                or not isinstance(ref.get("id"), str)
            ):
                raise ResearchError(
                    "invalid_selection",
                    "Each material reference requires material and id",
                )
            scoped = {
                k: copy.deepcopy(ref[k])
                for k in ("material", "id", "fields")
                if k in ref
            }
            result = await self.state.call("state.get", scoped, principal)
            selected.append(scoped)
            records.append(result.get("record", result))
        return selected, {
            "target_ref": previous.get("target_ref"),
            "selected_input": previous.get("selected_input"),
            "records": records,
        }

    def _read_scope(self, principal, task_ref):
        policy = self.state.node_policy(principal.node_id)
        return digest({
            **({"node_reads": sorted(name for name, flags in policy["materials"].items() if flags["read"])}
               if policy is not None else {}),
            "reads": [layer.get("read", {}) for layer in principal.permission_layers],
            "task": task_ref,
            "selected": principal.selected_materials,
        })

    def _stored_read_scope(self, instance, session):
        if "read_scope" in session:
            return session["read_scope"]
        if self.state.node_policy() is not None:
            return None
        # Older instance records retained the ID; their executions retained the
        # original principal. Only reuse history if all known reads agree.
        scopes = set()
        with self.store.lock:
            rows = self.store.db.execute(
                "SELECT json_extract(value,'$.principal'),json_extract(value,'$.spec.task_ref') FROM local "
                "WHERE namespace='executions' AND json_extract(value,'$.instance_id')=? "
                "AND json_extract(value,'$.session_id')=? AND json_type(value,'$.principal')='object'",
                (instance["instance_id"], session["id"]))
            for principal, task in rows:
                scopes.add(self._read_scope(Principal.from_dict(json.loads(principal)), json.loads(task) if task else None))
                if len(scopes) > 1:
                    return None
        return scopes.pop() if len(scopes) == 1 else None

    def _session(self, instance, resolved, model_admission, read_scope):
        request = copy.deepcopy(resolved.get("session") or {"action": "new"})
        override = instance.get("next_session")
        if override:
            request = copy.deepcopy(override)
        if request.get("action") == "resume":
            if request.get("id"):
                stored = instance.get("last_session")
            elif resolved.get("flow_id"):
                stored = instance["flow_sessions"].get(request.get("step"))
            else:
                stored = instance.get("last_session")
                # A continuing ordinary loop has no predecessor on its first run.
                if override is None and (stored is None or stored.get("resumable") is False):
                    return {"action": "new"}, None, {}
            if (stored and stored.get("progress_input")!=resolved.get("progress_input")
                    and not (override and override.get("id")) and not request.get("id")):
                return {"action":"new"}, None, {}
            if (
                not stored
                or stored.get("resumable") is False
                or (request.get("id") and request["id"] != stored["id"])
                or stored.get("executor") != resolved.get("executor")
                or stored.get("model") != resolved.get("model")
                or stored.get("source") != model_admission["source"]
                or stored.get("environment", "isolated") != _environment(resolved)
                or self._stored_read_scope(instance, stored) != read_scope
            ):
                raise ResearchError(
                    "invalid_session",
                    "Session is absent or belongs to a different executor, model, source or access scope",
                )
            return {"action": "resume", "id": stored["id"]}, stored.get("execution_id"), stored.get("prompt_sections", {})
        return {"action": "new"}, None, {}

    @staticmethod
    def _capability_check(capabilities, resolved, limits, session, tool_ids):
        caps = capabilities or {}
        if caps.get("available") is False:
            raise ResearchError(
                "executor_unavailable", caps.get("reason", "Executor is unavailable")
            )
        required = {"context_isolation": True}
        if "prompt_files" in resolved or "system_prompt" in resolved:
            required["separate_system_prompt"] = True
        effort = resolved.get("reasoning_effort") or caps.get("configured_reasoning_effort")
        if effort:
            required["reasoning_effort"] = True
            supported = caps.get("reasoning_efforts")
            if supported is not None and effort not in supported:
                raise ResearchError("unsupported_reasoning_effort",
                                    "所选模型或执行端不支持该思考程度", {"effort": effort, "supported": supported})
        if resolved["mode"] == "goal":
            required["native_goal"] = True
        if session["action"] == "resume" or resolved.get("requires_session_resume"):
            required["resume_session"] = True
        if tool_ids:
            required["tools"] = True
        if limits.get("token_limit") is not None:
            required.update(usage_tokens=True, hard_token_limit=True)
        if limits.get("execution_time_limit") is not None:
            required.update(usage_time=True, hard_time_limit=True)
        if _environment(resolved) == "host":
            required["host_environment"] = True
        missing = [name for name in required if caps.get(name) is not True]
        if missing:
            details = {"missing": missing}
            reasons = {
                name: caps.get("limitations", {}).get(name)
                for name in missing
                if caps.get("limitations", {}).get(name)
            }
            if reasons:
                details["reasons"] = reasons
            raise ResearchError(
                "capability_mismatch", "Executor cannot satisfy this execution", details
            )
        if (
            caps.get("models") is not None
            and resolved.get("model") not in caps["models"]
        ):
            raise ResearchError(
                "model_not_supported",
                "Selected model is not provided by this execution source",
            )

    def check_execution_admission(self, execution_id, capabilities=None):
        """Recheck a bound grant before launch or reconnect, never from model text."""
        return self._check_bound_admission(self._execution(execution_id)["spec"], capabilities)

    def _check_bound_admission(self, spec, capabilities=None):
        self.state.require_role(spec["role_id"])
        if self.state.goal_material:
            self.state.require_phase(spec["role_id"], self.state._control()["executions"].get(spec.get("execution_id")))
        stored = validate_model_admission(
            self.config,
            spec["role_id"],
            spec.get("model_admission"),
            expected_model=spec.get("model"),
        )
        if capabilities is not None:
            observed = validate_model_admission(
                self.config,
                spec["role_id"],
                capabilities.get("model_admission"),
                expected_model=spec.get("model"),
            )
            if observed != stored:
                raise ResearchError(
                    "model_admission_changed",
                    "Prepared execution belongs to a different preflight model/source binding",
                )
            self._capability_check(
                capabilities,
                spec,
                spec["limits"],
                spec["session"],
                spec.get("tools", []),
            )
        return stored

    async def prepare_execution(
        self,
        instance_id,
        owner="local",
        capabilities=None,
        *,
        expected_config_version=None,
    ):
        await self._load_extensions()
        async with self._admission_lock():
            if (
                expected_config_version is not None
                and expected_config_version != self.config.version
            ):
                raise ResearchError(
                    "configuration_changed",
                    "Configuration changed during executor preflight; resolve and preflight again",
                )
            instance = self._instance(instance_id)
            self.state.require_role(instance["role_id"])
            self.state.require_phase(instance["role_id"])
            task_bound = instance.get("binding_kind") == "task"
            if instance["status"] == "closed":
                if instance.get("close_reason") == "trigger_source_unreadable":
                    raise ResearchError("trigger_source_unreadable", "This candidate lost access to its trigger source")
                raise ResearchError("instance_closed", "Instance is closed")
            if not self.can_dispatch(instance):
                raise ResearchError("workspace_inactive", "此智能体配置当前未承接该轮执行")
            if instance.get("current_execution"):
                current = self._execution(instance["current_execution"])
                if current["owner"] != owner:
                    raise ResearchError(
                        "execution_owned", "Another driver owns this execution"
                    )
                if current["status"] == "unknown":
                    raise ResearchError(
                        "execution_unknown",
                        "Recover the original execution before continuing",
                        {"execution_id": current["execution_id"]},
                    )
                self.check_execution_admission(current["execution_id"], capabilities)
                if current["status"] == "admitting":
                    receipt = await self.state.submit_control_change(
                        current["admission"],
                        operation_id=current["admission_operation"],
                    )
                    if receipt["status"] == "rejected":
                        self._reject_admission(current, instance)
                        raise ResearchError(
                            "admission_rejected",
                            "Shared execution admission was rejected",
                            receipt,
                        )
                    if receipt["status"] != "committed":
                        raise ResearchError(
                            "admission_pending",
                            "Execution admission has not committed",
                            receipt,
                        )
                    current["status"] = "prepared"
                    self.store.put_local("executions", current["execution_id"], current)
                if current["status"] in {"prepared", "starting", "running", "stopping"}:
                    if instance.get("close_mode") == "immediate":
                        raise ResearchError("stop_requested", "Instance is stopping")
                    await self._ensure_toolset(current)
                    await self._bind_trigger_input(current)
                    if current.get("spec", {}).get("task"):
                        await self._bind_task_input(current)
                    return copy.deepcopy(current["spec"])
                raise ResearchError(
                    "settlement_pending",
                    "Previous execution has not finished settlement",
                )
            if instance.get("close_mode") == "immediate":
                raise ResearchError("stop_requested", "Instance is stopping")
            if self.configuration_error:
                raise ResearchError(
                    "configuration_invalid",
                    "Fix the invalid local configuration before preparing new work",
                    self.configuration_error,
                )
            if not self.state.ready:
                raise ResearchError(
                    "not_ready",
                    self.state.blocked_reason or "State service is not ready",
                )
            await self._check_project_control()
            if await self._project_completed():
                raise ResearchError(
                    "project_completed", "Project completion is confirmed"
                )
            task_record = None
            if task_bound:
                task_record = await self._task_record_for_instance(instance)
                if (
                    task_record is None
                    or self._task_is_terminal(task_record)
                    or not self._task_instance_fits(instance, task_record)
                ):
                    raise ResearchError(
                        "task_binding_stale",
                        "绑定任务已结束、转交或不再适用于此实例",
                    )
                if task_record.get("status") != "pending":
                    raise ResearchError(
                        "task_not_ready", "任务当前阶段尚未就绪"
                    )
                expected_task_key = self._task_key_for_record(
                    instance["task_ref"]["material"], task_record
                )
                if (
                    not expected_task_key
                    or expected_task_key != instance.get("task_key")
                ):
                    raise ResearchError(
                        "task_binding_stale",
                        "绑定任务阶段已变化，请等待调度器刷新",
                    )
            if not task_bound and not loop_due(instance, time.time()):
                raise ResearchError(
                    "loop_not_due",
                    "The next loop cycle is scheduled for later",
                    {"next_run_at": instance["next_run_at"]},
                )
            if before_prepare := getattr(self, "before_prepare", None):
                await before_prepare()
            resolved, step = self._resolve(instance)
            if instance.get("trigger"):
                event = self.state._control().get("trigger_events", {}).get(
                    instance["trigger"]["event_id"]
                )
                if event:
                    ref = event["source"]
                    source = await self._find(
                        ref["material"],
                        {"id": ref["id"], "record_state": event["source_state"]},
                        1,
                    )
                    if source:
                        requirements = requirements_from_record(source[0])
                        if has_restrictions(requirements):
                            eligibility = event_group_eligibility(
                                self.config,
                                instance["group_id"],
                                event,
                                requirements,
                                resolved=resolved,
                            )
                            if not eligibility["matched"]:
                                raise ResearchError(
                                    "eligibility_denied",
                                    "This instance group is not eligible for the triggered task",
                                    {
                                        "group_id": instance["group_id"],
                                        "reasons": eligibility["reasons"],
                                    },
                                )
            if (
                _environment(resolved) == "host"
                and not self.config.deployment.get("allow_host_environment", False)
            ):
                raise ResearchError(
                    "host_environment_disabled",
                    "本机尚未允许完全放开执行，请在课题的「运行设置 → 模型与实例 → 本机执行权限」中开启。",
                    {"path": "deployment.allow_host_environment"},
                )
            shared_folders = shared_workspace.for_resolved(resolved)
            for folder in shared_folders:
                await asyncio.to_thread(shared_workspace.ensure_directory, folder)
            shared_env = shared_workspace.environment(shared_folders)
            wake = None
            discussion_wake = None
            discussion_resume = instance.get("discussion_wait")
            discussion_reply = {}
            addressed = {}
            if instance.get("feedback_error"):
                raise ResearchError("feedback_incomplete", instance["feedback_error"])
            if discussion_resume:
                selected, _ = await self._validate_selection(instance, resolved, step)
                discussion_reply = discussion.wait_response(self, instance, resolved, selected)
                if not discussion_reply:
                    raise ResearchError("waiting_discussion", "等待当前任务的指定讨论答复")
            if instance.get("feedback_wait") or (step and step.get("wait_for")):
                wake = await feedback.ready(self, instance, resolved, step)
                if not wake:
                    addressed = discussion_reply or await self._pending_discussion(instance, resolved, step)
                    if not addressed:
                        raise ResearchError("waiting_feedback", "等待本次提交的处理任务结束并给出匹配的反馈")
                    event_id = next(iter(addressed.values()))["event_id"]
                    discussion_wake = {"event_id": event_id}
                    addressed = {key:message for key,message in addressed.items() if message["event_id"] == event_id}
                    resolved = copy.deepcopy(resolved)
                    allowed = {"task.discuss", "state.get", "state.query", "state.describe"}
                    for selection in resolved["tools_selections"]:
                        if selection != "all":
                            allowed.intersection_update(selection)
                    resolved["tools_selections"].append(sorted(allowed))
                    resolved["required_tools"] = ["task.discuss"]
                    resolved.pop("goal_duration_seconds", None)
                    resolved["mode"] = "single_round"
                    resolved["prompt_files"].pop("步骤要求", None)
            self.require_runtime_binding(resolved)
            if (
                "max_concurrent" in self.config.groups[instance["group_id"]]
                and not task_bound
                and not instance.get("trigger")
                and not (
                    group_claimable(self.config, instance["group_id"])
                    and claim_tools_selected(resolved)
                )
            ):
                raise ResearchError(
                    "trigger_required",
                    "This instance group only accepts confirmed trigger slots",
                )
            if self.config.raw["deployment"].get("execution_source") == "host":
                resolved = copy.deepcopy(resolved)
                resolved["executor"] = "host:" + owner
            role = (
                resolved.get("role_config")
                or self.config.characters[instance["role_id"]]
            )
            if role.get(
                "placement"
            ) == "master_only" and self.config.node_id != self.config.project.get(
                "master_node_id"
            ):
                raise ResearchError(
                    "placement_denied", "Role is restricted to the project master node"
                )
            loop = get_path(resolved, "execution.loop.max_cycles")
            if not task_bound and loop is not None and instance["cycles"] >= loop:
                await self._stop_locked(instance, "immediate", "loop_exhausted")
                raise ResearchError(
                    "loop_exhausted", "Configured loop count is exhausted"
                )
            if not task_bound and instance.get(
                "close_mode"
            ) == "after_current_task" and await self._task_done(instance):
                await self._stop_locked(instance, "immediate", "task_completed")
                raise ResearchError("instance_closed", "Bound task is complete")
            selected, input_data = await self._validate_selection(
                instance, resolved, step
            )
            if not discussion_wake:
                addressed = discussion.pending(self, instance, resolved, selected)
                addressed.update(discussion_reply)
            eid = new_id("exec")
            principal = self._principal(instance, resolved, eid, selected)
            trigger_input_content = True
            if instance.get("trigger"):
                trigger_input_content = self.state.check_trigger_input(
                    instance["trigger"],
                    principal,
                    allow_omission=step is not None
                    and instance.get("step_index", 0) > 0,
                )
            progress_manifest = None
            if not instance.get("task_ref") and selected is None:
                project,space=location(self.config.root)
                version=load_spaces(project)["profiles"][space].get("progress_input") if space else None
                if version:
                    progress_manifest=progress.manifest_for(project,version)
                    resolved["progress_input"]=version
            read_scope = self._read_scope(principal, instance.get("task_ref"))
            if progress_manifest:
                read_scope=digest([read_scope,progress_manifest.get("read_scope", progress_manifest["id"])])
            if (instance.get("slot") is not None or task_bound) and selected is None:
                # A resident keeps one private workspace across task bindings
                # and autonomous cycles. It still follows the instance's
                # permission/node-policy digest, so revoking access hides it.
                resolved["workspace_scope"] = (
                    self._read_scope(principal, None)
                    if task_bound
                    else read_scope
                )
                resolved["workspace_policy"] = digest(self.state.node_policy(principal.node_id))
            toolset = self.tools.resolve_tools(resolved, principal)
            snapshot = self.state._control()
            # Read-only preflight avoids a new rejected distributed operation on
            # every scheduler tick. Atomic admission below still arbitrates races.
            slots = snapshot.get("slots", {})
            concurrency = role.get("project_concurrency_limit")
            if (
                concurrency is not None
                and instance_id not in slots
                and role_slot_count(slots, instance["role_id"])
                >= concurrency
            ):
                raise ResearchError(
                    "admission_rejected",
                    "All project-wide role slots are occupied",
                    {"error": {"code": "role_busy"}},
                )
            if not task_bound:
                # Legacy candidates preflight before submitting an admission.
                # New task bindings let the authoritative control.admit decide
                # the winner and clean up local state on rejection.
                claim = snapshot.get("claims", {}).get(instance.get("task_key"))
                if claim and claim["instance_id"] != instance_id:
                    raise ResearchError(
                        "admission_rejected",
                        "The bound task has a live claimant",
                        {"error": {"code": "task_claimed"}},
                    )
            budget = snapshot.get("budget", {})
            project_limits = self.config.project.get("limits", {})
            round_limits = resolved.get("limits", {}).get("round", {})
            flow_limits = (
                resolved.get("limits", {}).get("flow", {})
                if resolved.get("flow_id")
                else {}
            )
            effective = {}
            for field, used_key, reserved_key, usage_key in [
                ("token_limit", "used_tokens", "reserved_tokens", "tokens"),
                (
                    "execution_time_limit",
                    "used_seconds",
                    "reserved_seconds",
                    "execution_seconds",
                ),
            ]:
                limit = budget.get(field, project_limits.get(field))
                available = (
                    None
                    if limit is None
                    else max(
                        0, limit - budget.get(used_key, 0) - budget.get(reserved_key, 0)
                    )
                )
                flow_left = (
                    None
                    if flow_limits.get(field) is None
                    else max(
                        0,
                        flow_limits[field]
                        - instance["flow_usage"].get(usage_key, 0)
                        - instance.get("flow_reserved", {}).get(usage_key, 0),
                    )
                )
                effective[field] = _min_limit(
                    round_limits.get(field), flow_left, available
                )
                if effective[field] is not None and effective[field] <= 0:
                    raise ResearchError(
                        "budget_unavailable",
                        "No unreserved budget is available",
                        {"dimension": field},
                    )
            model_admission = validate_model_admission(
                self.config,
                instance["role_id"],
                (capabilities or {}).get("model_admission"),
                expected_model=resolved.get("model"),
            )
            # History can contain material previously read by this instance.
            if not discussion_wake and step and step.get("input_from_step") and step.get("state_input") != "selected_material_only":
                source_step = step["input_from_step"]
                handoff = instance["step_outputs"].get(source_step)
                if not isinstance(handoff, dict) or "value" not in handoff:
                    input_data = {"from_step": source_step, "input_error": "该步骤没有返回可交接的内容。"}
                elif handoff.get("read_scope") != read_scope:
                    input_data = {"from_step": source_step, "input_error": "两步的读取范围不同，本轮无法读取前一步的输出。"}
                else:
                    input_data = {"from_step": source_step, "previous_output": handoff["value"]}
            session, session_parent, previous_sections = (
                ({"action":"new"}, None, {}) if discussion_wake
                else self._session(instance, resolved, model_admission, read_scope)
            )
            retain = resolved["session"]["action"] == "resume" or round_limits.get(
                "on_limit"
            ) in {"resume_session", "continue_goal"}
            if step and not retain:
                retain = any(
                    other.get("session", {}).get("step") == step["id"]
                    for other in self.config.flows[resolved["flow_id"]]["steps"]
                )
            if discussion_wake:
                retain = False
            resolved["requires_session_resume"] = retain
            self._capability_check(
                capabilities, resolved, effective, session, toolset.ids
            )
            if any(tool.get("ends_round") for tool in toolset.descriptors):
                if capabilities.get("end_on_tool") is not True:
                    raise ResearchError(
                        "capability_mismatch",
                        "This toolset requires an executor that ends the round on its terminal submission tool",
                        {"missing": ["end_on_tool"]},
                    )
                if session.get("action", "new") != "new":
                    raise ResearchError(
                        "unsupported_session",
                        "Terminal submission tools currently require a fresh session",
                    )
            if effective["token_limit"] is not None:
                effective["token_limit"] = int(effective["token_limit"])
            render_instructions, prompt, section_hashes = session_sections(
                self.config, self.state, self.store, resolved, toolset.ids, principal, instance, previous_sections
            )
            progress_input = None
            if progress_manifest:
                progress_input = progress.prompt_for(progress_manifest, progress.READER in toolset.ids)
                if self.config.problem and self.config.problem not in resolved["prompt"]:
                    progress_input = "研究课题：\n" + self.config.problem + "\n\n" + progress_input
            messages = await self._next_messages(replace(principal, execution_id=None, selected_materials=None))
            messages.update(addressed)
            task_info = (
                self._task_prompt_info(instance, task_record)
                if task_bound and task_record is not None
                else None
            )
            prompt = execution_input(prompt,
                                     None if (instance.get("trigger") or task_bound) else instance_id,
                                     bound=None if (instance.get("trigger") or task_bound) else instance.get("task_ref"),
                                     feedback=wake,
                                     finish_task=None if task_bound else instance.get("current_task"),
                                     after_current_task=(not task_bound and instance.get("close_mode") == "after_current_task"),
                                     selected=input_data, messages=messages.values(), progress_input=progress_input,
                                     discussion_resume=discussion_resume)
            instructions = render_instructions()
            if shared_folders:
                instructions.append({
                    "title": "共享工作目录",
                    "source": None,
                    "text": shared_workspace.prompt_text(shared_folders),
                })
            if (
                not discussion_wake
                and not instance.get("trigger")
                and not instance.get("task_ref")
                and {"task.available", "task.claim"} <= set(toolset.ids)
            ):
                instructions.append({
                    "title": "被动任务池",
                    "source": None,
                    "text": "若本轮尚未绑定任务，可调用 task.available 查看当前可申领的 passive_claim 任务；"
                            "用 task.claim 领取成功后结束本轮，下一轮将收到任务输入。不要在当前轮开始研究该任务。",
                })
            if discussion_wake:
                instructions.append({
                    "title":"任务讨论唤醒", "source":None,
                    "text":"本轮只处理点名送达的任务讨论。用 task.discuss 阅读历史并回复。"
                           "若问题注明发问者正在等待，用 task.discuss 的 reply_to 指定该问题的序号。"
                           "回复结束后回到原等待位置。正式结果到达后另行启动原步骤。",
                })
            elif any(message.get("awaiting_reply") for message in addressed.values()):
                instructions.append({
                    "title": "答复任务追问", "source": None,
                    "text": "答复注明发问者正在等待的问题时，用 task.discuss 的 reply_to 填入问题的讨论序号。",
                })
            system_prompt, layout = instruction_layout(instructions)
            spec = {
                "execution_id": eid,
                "instance_id": instance_id,
                "project_id": self.config.project_id,
                "node_id": self.config.node_id,
                "role_id": instance["role_id"],
                "owner": owner,
                "mode": resolved["mode"],
                "environment": _environment(resolved),
                "model": resolved.get("model"),
                **({"reasoning_effort": resolved["reasoning_effort"]} if resolved.get("reasoning_effort") else {}),
                "model_admission": copy.deepcopy(model_admission),
                "executor": resolved.get("executor"),
                "config_version": self.config.version,
                "system_prompt": system_prompt,
                "instruction_layout": layout,
                "prompt": prompt,
                **({"progress_input":progress.brief(progress_manifest)} if progress_manifest else {}),
                "tools": copy.deepcopy(toolset.descriptors),
                **({"required_tools": resolved["required_tools"]} if resolved.get("required_tools") else {}),
                "session": session,
                "requires_session_resume": retain,
                "limits": effective,
                **({"goal_duration_seconds": resolved["goal_duration_seconds"]} if resolved.get("goal_duration_seconds") else {}),
                "flow_id": resolved.get("flow_id"),
                "step_id": resolved.get("step_id"),
                **({"feedback": wake} if wake else {}),
                **({"discussion_wake": discussion_wake} if discussion_wake else {}),
                **({"discussion_resume": discussion_resume} if discussion_resume else {}),
                "task_ref": copy.deepcopy(instance.get("task_ref")),
                "trigger": copy.deepcopy(instance.get("trigger")),
                **({"task": copy.deepcopy(task_info)} if task_info else {}),
                **({"shared_folders": copy.deepcopy(shared_folders)} if shared_folders else {}),
                **({"env": dict(shared_env)} if shared_env else {}),
            }
            # A trusted profile may preserve the provider's system/user split.
            # Framework task bindings and delivered messages remain user input;
            # this hook cannot alter tools, identity, limits, or state authority.
            context_suffix = ("\n\n" + prompt.lstrip("\n")) if prompt else ""
            structured_extension = False
            extension_suffix = ""
            for extension in (() if discussion_wake else self.extensions):
                extra = await _await(
                    extension.prompt(
                        copy.deepcopy(spec),
                        copy.deepcopy(instance),
                        copy.deepcopy(resolved),
                    )
                )
                if extra is None:
                    continue
                if isinstance(extra, str):
                    if extra:
                        extension_suffix += "\n\n" + extra
                        spec["prompt"] += "\n\n" + extra
                        if "input_messages" in spec:
                            spec["input_messages"].append(
                                {"role": "user", "content": extra}
                            )
                    continue
                if (
                    not isinstance(extra, dict)
                    or set(extra) not in ({"system", "user"}, {"system", "messages"})
                    or not isinstance(extra.get("system"), str)
                    or ("user" in extra and not isinstance(extra["user"], str))
                ):
                    raise ResearchError(
                        "extension_protocol",
                        "A prompt extension must return text, system/user strings, or system/messages",
                    )
                if structured_extension:
                    raise ResearchError(
                        "extension_protocol",
                        "Only one extension may supply a separate system prompt",
                    )
                if capabilities.get("separate_system_prompt") is not True:
                    raise ResearchError(
                        "capability_mismatch",
                        "This profile requires distinct system and user messages",
                        {"missing": ["separate_system_prompt"]},
                    )
                structured_extension = True
                spec["system_prompt"], spec["instruction_layout"] = instruction_layout(render_instructions(extra["system"]))
                if "messages" in extra:
                    conversation = _conversation_messages(extra["messages"])
                    if capabilities.get("conversation_messages") is not True:
                        raise ResearchError(
                            "capability_mismatch",
                            "This profile requires ordered conversation messages",
                            {"missing": ["conversation_messages"]},
                        )
                    if session.get("action", "new") != "new":
                        raise ResearchError(
                            "unsupported_session",
                            "An explicit conversation snapshot requires a fresh session",
                        )
                    suffix = context_suffix + extension_suffix
                    if suffix:
                        conversation.append({"role": "user", "content": suffix})
                    spec["input_messages"] = conversation
                    spec["prompt"] = ""
                else:
                    spec["prompt"] = extra["user"] + context_suffix + extension_suffix
            spec["message_ids"] = list(messages)
            if step and step.get("output") and not discussion_wake:
                spec["output_fields"] = step["output"].get("fields", [])
            admission = {
                "kind": "admit",
                "execution_id": eid,
                "instance_id": instance_id,
                "node_id": self.config.node_id,
                "role_id": instance["role_id"],
                "owner": owner,
                "task_key": instance.get("task_key"),
                "task_ref": instance.get("task_ref"),
                "trigger": copy.deepcopy(instance.get("trigger")),
                "tokens_reservation": effective["token_limit"] or 0,
                "seconds_reservation": effective["execution_time_limit"] or 0,
                "project_concurrency_limit": role.get("project_concurrency_limit"),
                "config_version": self.config.version,
            }
            admission["model_admission"] = copy.deepcopy(model_admission)
            executor_config = copy.deepcopy(
                self.config.raw.get("executors", {}).get(resolved.get("executor"))
            )
            if shared_env:
                executor_config = dict(executor_config or {})
                env = dict(executor_config.get("env") or {})
                env.update(shared_env)
                executor_config["env"] = env
            record = {
                "execution_id": eid,
                "instance_id": instance_id,
                "owner": owner,
                "status": "admitting",
                "conversation_user_messages": [{**message, "id":mid} for mid,message in messages.items()] if retain else [],
                "session_read_scope": read_scope,
                "prompt_sections": section_hashes,
                **({"session_parent_execution":session_parent} if session_parent else {}),
                "backend_can_resume": bool((capabilities or {}).get("resume_session")),
                "trigger_input_content": trigger_input_content,
                "spec": spec,
                "principal": principal.to_dict(),
                "resolved": resolved,
                "step": copy.deepcopy(step),
                "feedback_target": None if discussion_wake else feedback.target(self.config, instance, step),
                "executor_config": executor_config,
                "report_seq": -1,
                "report_digest": None,
                "usage": {"tokens": 0, "execution_seconds": 0.0},
                "admission": admission,
                "admission_operation": "admit_" + eid,
                "started_at": None,
                "advanced": False,
            }
            # resolved contains plain validated JSON data, never credentials or Python objects.
            instance.update(current_execution=eid, status="prepared")
            instance.pop("next_run_at", None)
            with self.store.transaction():
                self.store.put_local("executions", eid, record)
                self.store.put_local("instances", instance_id, instance)
            self._toolsets[eid] = toolset
            receipt = await self.state.submit_control_change(
                admission, operation_id=record["admission_operation"]
            )
            if receipt["status"] == "rejected":
                self._reject_admission(record, instance)
                raise ResearchError(
                    "admission_rejected",
                    "Shared execution admission was rejected",
                    receipt,
                )
            if receipt["status"] != "committed":
                raise ResearchError(
                    "admission_pending",
                    "Execution admission has not committed",
                    receipt,
                )
            record["status"] = "prepared"
            self.store.put_local("executions", eid, record)
            await self._bind_trigger_input(record)
            if task_info:
                await self._bind_task_input(record)
            return copy.deepcopy(record["spec"])

    def _reject_admission(self, execution, instance):
        eid = execution["execution_id"]
        execution["status"] = "rejected"
        self._compact_execution_payload(execution)
        park = instance.get("close_reason") == "phase_changed"
        task_bound = instance.get("binding_kind") == "task"
        if task_bound and not park:
            if self._is_ephemeral_task_instance(instance):
                # A dedicated candidate that lost the shared race (or failed
                # admission) must not linger and consume group capacity.
                close = True
                instance["close_mode"] = "immediate"
                instance["close_reason"] = "task_admission_rejected"
            else:
                close = instance.get("close_mode") == "immediate"
                if not close:
                    self._clear_task_binding(instance)
        else:
            close = instance.get("close_mode") == "immediate" and not park
        instance.update(current_execution=None, status="closed" if close else "idle")
        instance.pop("next_run_at", None)
        if task_bound and not close and not park:
            self._resume_resident_loop(instance)
        if not close and instance.get("feedback_error"):
            instance["status"] = "feedback_incomplete"
        elif not close and instance.get("discussion_wait"):
            instance["status"] = "waiting_discussion"
        elif not close and instance.get("feedback_wait"):
            instance["status"] = "waiting_feedback"
        if park:
            instance.update(status="waiting_phase", close_mode=None, close_reason=None)
        if close:
            # An earlier round can still own the instance's shared claim or slot.
            instance.pop("discussion_wait", None)
            instance["pending_release"] = "release_" + eid
        with self.store.transaction():
            self.store.put_local("executions", eid, execution)
            self.store.put_local("instances", instance["instance_id"], instance)
            self.store.retire_execution_access(eid)
        self._toolsets.pop(eid, None)

    @staticmethod
    def _compact_execution_payload(execution):
        for key in ("prompt", "system_prompt", "instruction_layout", "input_messages", "tools", "output_fields"):
            execution["spec"].pop(key, None)
        for key in ("resolved", "step", "executor_config", "conversation_user_messages"):
            execution.pop(key, None)

    async def _bind_trigger_input(self, execution):
        """Bind user input only after the real shared execution grant exists."""
        binding = execution["spec"].get("trigger")
        if not binding or execution.get("trigger_input_bound"):
            return
        value = await _await(
            self.state.trigger_input(
                binding,
                Principal.from_dict(execution["principal"]),
                include_record=execution.get("trigger_input_content", True),
            )
        )
        spec = execution["spec"]
        suffix = trigger_input_text(value, spec["instance_id"])
        if "input_messages" in spec:
            spec["input_messages"].append({"role": "user", "content": suffix})
        else:
            spec["prompt"] = "\n\n".join(filter(None, (spec["prompt"], suffix)))
        execution["trigger_input_bound"] = True
        self.store.put_local("executions", execution["execution_id"], execution)

    async def _pending_discussion(self, instance, resolved, step):
        if not any(rule.get("discussion") for rule in self.config.triggers.values()):
            return {}
        if any(selection != "all" and "task.discuss" not in selection for selection in resolved.get("tools_selections", ())):
            return {}
        selected, _ = await self._validate_selection(instance, resolved, step)
        return discussion.pending(self, instance, resolved, selected)

    async def _next_messages(self, principal):
        from cordate.state.querying import next_round_messages
        if "user_messages" not in self.config.states:
            return {}
        try:
            return await next_round_messages(self.state, principal)
        except ResearchError as exc:
            if exc.code in {"permission_denied","read_denied","material_not_selected"}:
                return {}
            raise

    async def _ensure_toolset(self, execution):
        eid = execution["execution_id"]
        if eid not in self._toolsets:
            if execution["spec"]["config_version"] != self.config.version:
                raise ResearchError(
                    "binding_unavailable",
                    "Original tool/config binding is unavailable; do not replay execution",
                )
            self._toolsets[eid] = self.tools.resolve_tools(
                execution["resolved"], Principal.from_dict(execution["principal"])
            )

    def execution_principal(self, execution_id):
        execution, instance = self._tool_execution_context(execution_id)
        return self._bound_principal(execution, instance)

    @staticmethod
    def _check_execution_tool_authority(execution):
        if execution["status"] in {"finished", "rejected"}:
            raise ResearchError("execution_finished", "Execution authority has ended")

    def _tool_execution_context(self, execution_id):
        execution, instance = self._checkpoint_context(execution_id, None)
        self._check_execution_tool_authority(execution)
        return execution, instance

    def _bound_principal(self, execution, instance):
        if instance is None:
            raise ResearchError("not_found", "Instance does not exist")
        old = Principal.from_dict(execution["principal"])
        if (
            instance["role_id"] not in self.config.characters
            or instance["group_id"] not in self.config.groups
        ):
            raise ResearchError("permission_denied", "Execution role/group was revoked")
        # Runtime flow edits affect the next unit; current common access restrictions
        # still intersect the old binding without requiring the group to select that flow.
        role = self.config.characters[instance["role_id"]]
        group = self.config.groups[instance["group_id"]]
        layers = [copy.deepcopy(role["permissions"])]
        if "permissions" in group:
            layers.append(copy.deepcopy(group["permissions"]))
        if instance.get("permissions") is not None:
            layers.append(instance["permissions"])
        flow = self.config.flows.get(execution["spec"].get("flow_id"), {})
        current_step = next(
            (
                s
                for s in flow.get("steps", [])
                if s["id"] == execution["spec"].get("step_id")
            ),
            None,
        )
        if current_step and "permissions" in current_step:
            layers.append(copy.deepcopy(validate_permissions(
                current_step["permissions"], self.config.states, "step.permissions", role["permissions"]
            )))
        return replace(
            old,
            permission_layers=old.permission_layers + tuple(layers),
            config_version=self.config.version,
        )

    def execution_toolset(self, execution_id):
        self._tool_execution_context(execution_id)
        return self._load_bound_toolset(execution_id)

    def execution_tool_binding(self, execution_id):
        execution, instance = self._tool_execution_context(execution_id)
        principal = self._bound_principal(execution, instance)
        return principal, self._load_bound_toolset(execution_id)

    def _load_bound_toolset(self, execution_id):
        if execution_id not in self._toolsets:
            # A restart may require the full persisted binding once. Warm tool
            # calls only read the compact execution and instance guard fields.
            execution = self._execution(execution_id)
            self._check_execution_tool_authority(execution)
            if execution["spec"]["config_version"] != self.config.version:
                raise ResearchError(
                    "binding_unavailable",
                    "Original tool binding cannot be reconstructed",
                )
            self._toolsets[execution_id] = self.tools.resolve_tools(
                execution["resolved"], Principal.from_dict(execution["principal"])
            )
        return self._toolsets[execution_id]

    def _observed_active_seconds(self, execution, now):
        # The local time guard and the owner's billable usage are separate.
        elapsed = max(execution.get("observed_active_seconds") or 0, execution["usage"]["execution_seconds"])
        anchor = self._clock_starts.get(execution["execution_id"])
        return max(elapsed, now - anchor) if anchor is not None else elapsed

    def _observation_cursor(self, execution, seq, report_hash):
        cursor = {"report_seq":seq, "report_digest":report_hash}
        # An output/usage receipt already commits this small row. Preserve the
        # last observed active time for recovery without rewriting the full prompt.
        elapsed = execution.get("observed_active_seconds", 0)
        anchor = self._clock_starts.get(execution["execution_id"])
        if anchor is not None:
            elapsed = max(elapsed, time.monotonic()-anchor)
        if elapsed:
            cursor["observed_active_seconds"] = elapsed
        return cursor

    def _checkpoint_context(self, execution_id, owner):
        execution, instance = self.store.checkpoint_context(execution_id)
        if execution is None:
            raise ResearchError("not_found", "Execution does not exist")
        if owner is not None and execution["owner"] != owner:
            raise ResearchError("permission_denied", "Execution belongs to another host")
        return execution, instance

    async def checkpoint(self, execution_id, *, cached=False, owner=None):
        if owner is not None:
            self._checkpoint_context(execution_id, owner)  # Check ownership before reading project state.
        # The project snapshot includes the completion witness. Read the execution
        # after this await so a pause or stop during the project check is visible.
        control = await self.state.control_snapshot("project", "budget") if self.state.ready or cached else None
        execution, instance = self._checkpoint_context(execution_id, owner)
        if execution["status"] not in {"starting", "running"}:
            raise ResearchError(
                "execution_not_running", "Execution is not permitted to issue new work"
            )
        if self.state._control()["executions"].get(execution_id, {}).get("fenced"):
            raise ResearchError("lease_expired", "The arbiter has reassigned this execution's authority")
        if execution.get("paused"):
            raise ResearchError(
                "execution_paused", "Execution owner reports actual suspension"
            )
        if instance is None:
            raise ResearchError("not_found", "Instance does not exist")
        if instance.get("close_mode") == "immediate":
            raise ResearchError("stop_requested", "Instance is stopping")
        if control is None or (not self.state.ready and not cached):
            raise ResearchError(
                "not_ready", self.state.blocked_reason or "State service is blocked"
            )
        self._check_project_snapshot(control)
        role = self.config.characters.get(instance["role_id"])
        if role is None or instance["group_id"] not in self.config.groups:
            raise ResearchError("permission_denied", "Execution role/group was removed")
        if role.get(
            "placement"
        ) == "master_only" and self.config.node_id != self.config.project.get(
            "master_node_id"
        ):
            raise ResearchError(
                "placement_denied", "Master-role qualification was revoked"
            )
        self._check_bound_admission(execution["spec"])
        self._bound_principal(execution, instance)
        duration = execution["spec"].get("goal_duration_seconds")
        if duration is not None and self._observed_active_seconds(execution, time.monotonic()) >= duration:
            raise ResearchError("goal_duration_reached", "本次 Goal 已达到设定时长")
        limit = execution["spec"]["limits"].get("execution_time_limit")
        if limit is not None and self._observed_active_seconds(execution, time.monotonic()) >= limit:
            raise ResearchError("round_limit", "Execution time limit reached")
        if (
            execution["spec"]["limits"].get("token_limit") is not None
            and execution["usage"]["tokens"]
            >= execution["spec"]["limits"]["token_limit"]
        ):
            raise ResearchError("round_limit", "Execution token limit reached")

    async def report_execution(self, execution_id, report, owner="local"):
        starting = isinstance(report, dict) and report.get("kind") == "starting"
        async with (self._admission_lock() if starting else self._lock):
            observational = isinstance(report, dict) and report.get("kind") in ("output", "model_usage")
            execution = self._execution(execution_id, header=observational)
            if owner != execution["owner"]:
                raise ResearchError("execution_owned", "Execution owner mismatch")
            if not isinstance(report, dict):
                raise ResearchError("invalid_report", "Report must be an object")
            seq = report.get("report_seq")
            if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
                raise ResearchError(
                    "invalid_report", "report_seq must be a nonnegative integer"
                )
            report_hash = digest(report)
            if seq < execution["report_seq"]:
                if report.get("kind") == "finished" and report_hash == execution.get("finish_report_digest"):
                    return {"status":execution["status"], "duplicate":True, "launch_allowed":False}
                return {"status": execution["status"], "ignored": True}
            if seq == execution["report_seq"]:
                if report_hash != execution["report_digest"]:
                    raise ResearchError(
                        "conflicting_report",
                        "Same report sequence has different content",
                    )
                if execution["status"] == "settling":
                    await self._settle_and_advance(self._execution(execution_id))
                elif execution.get("advanced") and execution.get("accounting_pending"):
                    await self._settle_accounting(self._execution(execution_id))
                return {
                    "status": self._execution(execution_id, header=True)["status"],
                    "duplicate": True,
                    "launch_allowed": False,
                }
            kind = report.get("kind")
            if observational and execution["status"] not in {"running", "stopping"}:
                # A trusted owner can finish reporting observations from a known
                # handle after a node restart, with no change to its launch authority.
                if execution["status"] != "unknown" or not execution.get("started_at"):
                    raise ResearchError("invalid_transition", "Observation requires an observed execution start")
            if kind == "model_usage":
                from cordate.pricing import TTL_KEYS, count, instant, meter, provider_for, record_request
                rid, raw = report.get("request_id"), report.get("tokens")
                src, at, tier = report.get("price_source"), report.get("at"), report.get("service_tier","standard")
                single = report.get("single", True)
                if (type(single) is not bool or not isinstance(rid,str) or not 0<len(rid)<=200 or not isinstance(raw,dict)
                        or not isinstance(at,str) or instant(at) is None or not isinstance(tier,str)
                        or (src is not None and (not isinstance(src,str) or not provider_for(src)))):
                    raise ResearchError("invalid_report","Invalid request meter identity, tariff source or timestamp")
                fields = {"total","input","output","cached","written"}
                parts = raw.get("writes",{})
                if (not {"total"} <= raw.keys() <= fields | {"writes"} or not isinstance(parts,dict)
                        or not parts.keys() <= set(TTL_KEYS) or any(count(n) is None for n in parts.values())
                        or any(count(raw[k]) is None for k in fields & raw.keys())):
                    raise ResearchError("invalid_report","Invalid request token counters")
                detail = meter(**raw)
                if any(detail.get(k)!=v for k,v in raw.items() if k!="writes" or v):
                    raise ResearchError("invalid_report","Request token counters do not reconcile")
                with self.store.transaction():
                    record_request(self.store,execution["spec"],rid,detail,at=at,tier=tier,price_source=src,single=single)
                    self.store.put_local("execution_report_cursor", execution_id, self._observation_cursor(execution,seq,report_hash))
                return {"status":execution["status"]}
            if kind == "output":
                item, content = report.get("item"), report.get("text")
                if not isinstance(item, str) or not 0 < len(item) <= 200 or not isinstance(content, str):
                    raise ResearchError("invalid_report", "Invalid public output")
                with self.store.transaction():
                    retained = self.history.put(execution_id, "output:" + item, "assistant", content,
                                                append=report.get("delta") is True)
                    self.store.put_local("execution_report_cursor", execution_id, self._observation_cursor(execution,seq,report_hash))
                if retained is False:
                    self.history.live.write(execution["instance_id"], execution_id, item, content, append=report.get("delta") is True)
                return {"status": execution["status"], "instance_id": execution["instance_id"]}
            if kind not in {"starting", "started", "usage", "finished"}:
                raise ResearchError("invalid_report", "Unsupported report kind")
            if "paused" in report and (kind != "usage" or type(report["paused"]) is not bool):
                raise ResearchError("invalid_report", "Actual pause state is a boolean on a trusted usage report")
            if kind == "finished" and type(report.get("ended_confirmed", False)) is not bool:
                raise ResearchError("invalid_report", "Exit confirmation must be a boolean")
            if execution["status"] == "finished" and execution.get("advanced"):
                # A final meter report may arrive after the next worker started.
                # It only settles this original execution; it never advances twice.
                if (
                    execution.get("accounting_pending")
                    and not execution.get("usage_known")
                    and kind == "finished"
                    and report.get("ended_confirmed")
                    and report.get("usage") is not None
                ):
                    cumulative = _cumulative_usage(report["usage"], execution["usage"])
                    execution.update(
                        # Only a late meter displaces the original terminal digest.
                        finish_report_digest=execution["report_digest"],
                        usage=cumulative,
                        usage_known=True,
                        report_seq=seq,
                        report_digest=report_hash,
                    )
                    self.store.put_local("executions", execution_id, execution)
                    await self._settle_accounting(execution)
                    return {
                        "status": "finished",
                        "accounting_pending": execution.get(
                            "accounting_pending", False
                        ),
                    }
            if execution["status"] in {"finished", "rejected"}:
                raise ResearchError(
                    "execution_finished", "A finished execution cannot be changed"
                )
            if execution["status"] == "settling":
                raise ResearchError(
                    "execution_ended",
                    "Termination is already verified; retry the original final report or wait for settlement",
                )
            if kind == "starting":
                if not self.can_dispatch(self._instance(execution["instance_id"])):
                    raise ResearchError("workspace_inactive", "本节点已经切换执行智能体配置")
                if execution["status"] != "prepared":
                    return {
                        "status": execution["status"],
                        "launch_allowed": False,
                        "already_claimed": True,
                    }
                if not self.state.ready or await self._project_completed():
                    raise ResearchError(
                        "not_ready", "Execution is no longer eligible to start"
                    )
                await self._check_project_control()
                self.execution_principal(execution_id)
                role = self.config.characters.get(execution["spec"]["role_id"], {})
                if role.get(
                    "placement"
                ) == "master_only" and self.config.node_id != self.config.project.get(
                    "master_node_id"
                ):
                    raise ResearchError(
                        "placement_denied", "Master assignment changed before launch"
                    )
                self.check_execution_admission(execution_id)
                changed = copy.deepcopy(execution)
                changed.update(
                    status="starting", report_seq=seq, report_digest=report_hash
                )
                if not self.store.cas_local(
                    "executions", execution_id, "status", "prepared", changed
                ):
                    return {
                        "status": self._execution(execution_id)["status"],
                        "launch_allowed": False,
                    }
                return {"status": "starting", "launch_allowed": True}
            if kind == "started":
                if execution["status"] not in {"starting", "stopping", "unknown"}:
                    raise ResearchError(
                        "invalid_transition", "Execution has no launch intent"
                    )
                if not report.get("handle"):
                    raise ResearchError(
                        "invalid_report", "Actual start requires a handle"
                    )
                if execution.get("handle") and execution["handle"] != report["handle"]:
                    raise ResearchError(
                        "handle_mismatch",
                        "Recovery must identify the same original execution handle",
                    )
                stopping = execution["status"] == "stopping" or execution.get(
                    "stop_requested"
                )
                first_start = not execution.get("started_at")
                execution.update(
                    status="stopping" if stopping else "running",
                    handle=report["handle"],
                    started_at=execution.get("started_at") or report.get("started_at") or utc_now(),
                )
                if (
                    self._instance(execution["instance_id"]).get("close_mode")
                    == "immediate"
                ):
                    execution["status"] = "stopping"
            elif kind == "usage":
                if execution["status"] not in {"running", "stopping", "unknown"}:
                    raise ResearchError(
                        "invalid_transition",
                        "Usage requires an actual or unresolved launch",
                    )
            elif kind == "finished":
                if report.get("reason") == "not_started" and execution.get(
                    "started_at"
                ):
                    raise ResearchError(
                        "invalid_report",
                        "An observed start cannot later be reported as not_started",
                    )
                if not report.get("ended_confirmed", False):
                    execution.update(
                        status="unknown",
                        unknown_reason=report.get("error", "unverified_result"),
                    )
                else:
                    if execution["status"] == "prepared":
                        if report.get("reason") != "not_started":
                            raise ResearchError(
                                "invalid_transition",
                                "Prepared execution can only end as not_started",
                            )
                        if report.get("usage") is not None:
                            usage = _cumulative_usage(report["usage"], execution["usage"])
                            if any(usage.values()):
                                raise ResearchError("invalid_report", "An unlaunched execution has zero usage")
                        sealed = copy.deepcopy(execution)
                        sealed.update(
                            status="settling",
                            report_seq=seq,
                            report_digest=report_hash,
                            finish_report=copy.deepcopy(report),
                            usage={"tokens": 0, "execution_seconds": 0.0},
                            usage_known=report.get("usage") is not None,
                            ended_confirmed=True,
                        )
                        if not self.store.cas_local(
                            "executions", execution_id, "status", "prepared", sealed
                        ):
                            raise ResearchError(
                                "launch_race", "Launch won the cancellation race"
                            )
                        await self._settle_and_advance(sealed)
                        return {"status": self._execution(execution_id)["status"]}
                    if execution["status"] not in {
                        "running",
                        "starting",
                        "stopping",
                        "unknown",
                    }:
                        raise ResearchError(
                            "invalid_transition",
                            "Execution cannot finish in current state",
                        )
                    execution.update(
                        status="settling",
                        finish_report=copy.deepcopy(report),
                        ended_confirmed=True,
                        usage_known=report.get("usage") is not None,
                    )
            if report.get("usage") is not None:
                cumulative = _cumulative_usage(report["usage"], execution["usage"])
                execution["usage"] = cumulative
            if "paused" in report:
                execution["paused"] = report["paused"]
            if kind == "started" and "session_resumable" in report:
                if type(report["session_resumable"]) is not bool:
                    raise ResearchError("invalid_report", "Session resumability must be boolean")
                execution["session_resumable"] = report["session_resumable"]
            if report.get("session_id"):
                execution["session_id"] = str(report["session_id"])
            execution.update(report_seq=seq, report_digest=report_hash)
            anchor = None
            if execution.get("started_at") and (execution["spec"]["limits"].get("execution_time_limit") is not None
                                                or execution["spec"].get("goal_duration_seconds")):
                now = time.monotonic()
                elapsed = self._observed_active_seconds(execution, now)
                if elapsed > execution["usage"]["execution_seconds"] and execution["status"] != "settling":
                    execution["observed_active_seconds"] = elapsed
                else:
                    execution.pop("observed_active_seconds", None)
                if execution["status"] in {"running", "stopping"} and not execution.get("paused"):
                    anchor = now - elapsed
            with self.store.transaction():
                if kind == "started":
                    for message_id in execution["spec"].get("message_ids", []):
                        self.store.put_if_absent(
                            "message_deliveries",
                            message_id,
                            {
                                "execution_id": execution_id,
                                "instance_id": execution["instance_id"],
                                "delivered_at": utc_now(),
                            },
                        )
                    if resumed := execution["spec"].get("discussion_resume"):
                        instance = self._instance(execution["instance_id"])
                        if instance.get("discussion_wait") == resumed:
                            instance.pop("discussion_wait")
                            self.store.put_local("instances", instance["instance_id"], instance)
                    self.history.started(execution, report.get("conversation_input"))
                self.store.put_local("executions", execution_id, execution)
            if execution.get("started_at") and not self.history.retains(execution["spec"]):
                if kind == "started" and first_start:
                    self.history.live.started(execution["instance_id"], execution_id)
                elif (kind == "finished" and report.get("ended_confirmed") and report.get("reason") == "completed"
                      and isinstance(report.get("output"), str) and report["output"]):
                    self.history.live.write(execution["instance_id"], execution_id, "answer", report["output"], final=True)
            # Only publish the new clock after its associated report commits.
            if anchor is None:
                self._clock_starts.pop(execution_id, None)
            else:
                self._clock_starts[execution_id] = anchor
            if execution["status"] == "settling":
                await self._settle_and_advance(execution)
            return {
                "status": self._execution(execution_id)["status"],
                "launch_allowed": False,
            }

    def _queued_accounting_receipt(self, operation_id, command):
        # A verified queue entry already has a background sender on this node.
        # Do not wait for that sender under the Runtime lock during reconciliation.
        if not callable(getattr(self.state.committer, "flush_outbox", None)):
            return None
        entry = self.store.get_local("network_outbox", operation_id)
        if not entry or entry.get("type") != "accounting":
            return None
        operation = self.store.operation(operation_id)
        if not operation or operation["command"].get("intent_hash") != digest(command):
            return None
        return operation["receipt"] or {
            "status":"saved_locally", "operation_id":operation_id, "record_id":operation["command"].get("record_id"),
        }

    async def _settle_accounting(self, execution, *, use_outbox=False):
        """Reconcile known final usage without controlling worker lifecycle."""
        if not execution.get("usage_known"):
            if execution.get("accounting_pending") is not True:
                execution["accounting_pending"] = True
                self.store.put_local("executions", execution["execution_id"], execution)
            return
        adjust_flow = execution.get("advanced") and execution.get("flow_reservation")
        if adjust_flow or "settlement_command" not in execution:
            # The flow delta and the marker that consumes it must survive a retry together.
            with self.store.transaction():
                if adjust_flow:
                    instance = self._instance(execution["instance_id"])
                    if instance.get("flow_id") == execution["spec"].get("flow_id") and instance[
                        "cycles"
                    ] == execution.get("flow_cycle"):
                        for key, reserved in execution["flow_reservation"].items():
                            instance.setdefault("flow_reserved", {})[key] = max(
                                0, instance.get("flow_reserved", {}).get(key, 0) - reserved
                            )
                            instance["flow_usage"][key] += execution["usage"][
                                key
                            ] - execution.get("flow_usage_recorded", {}).get(key, 0)
                        self.store.put_local("instances", instance["instance_id"], instance)
                    execution.pop("flow_reservation", None)
                if "settlement_command" not in execution:
                    execution["settlement_command"] = {
                        "kind": "settle",
                        "execution_id": execution["execution_id"],
                        "report_seq": execution["report_seq"],
                        "usage": copy.deepcopy(execution["usage"]),
                        "finished": True,
                        "release_claim": False,
                        "release_slot": False,
                    }
                self.store.put_local("executions", execution["execution_id"], execution)
        command = execution["settlement_command"]
        operation_id = f"settle_{execution['execution_id']}_{command['report_seq']}"
        receipt = self._queued_accounting_receipt(operation_id, command) if use_outbox else None
        if receipt is None:
            try:
                receipt = await self.state.submit_control_change(
                    command, operation_id=operation_id
                )
            except Exception as exc:
                receipt = {
                    "status": "unknown",
                    "operation_id": operation_id,
                    "error": (
                        exc.to_dict()
                        if isinstance(exc, ResearchError)
                        else {
                            "code": "accounting_unavailable",
                            "message": type(exc).__name__,
                        }
                    ),
                }
        pending = receipt["status"] != "committed"
        if execution.get("settlement_receipt") != receipt or execution.get("accounting_pending") != pending:
            execution["settlement_receipt"] = receipt
            execution["accounting_pending"] = pending
            self.store.put_local("executions", execution["execution_id"], execution)

    async def _settle_and_advance(self, execution):
        execution.setdefault(
            "usage_known", execution.get("finish_report", {}).get("usage") is not None
        )
        if execution.get("advanced"):
            if execution.get("accounting_pending"):
                await self._settle_accounting(execution)
            return
        effects = await _await(
            self.tools.execution_effects_status(execution["execution_id"])
        )
        pending = effects.get("unresolved", [])
        # An actual handler is part of the worker. A pending remote receipt is
        # not: retain the original operation while allowing the next round.
        handlers = [
            e
            for e in pending
            if e.get("handler_running") or not e.get("handler_finished", False)
        ]
        if handlers:
            execution["effects_pending"] = effects
            execution["worker_exit_pending"] = handlers
            self.store.put_local("executions", execution["execution_id"], execution)
            return
        execution.pop("worker_exit_pending", None)
        if pending:
            execution["effects_pending"] = effects
        else:
            execution.pop("effects_pending", None)
        instance = self._instance(execution["instance_id"])
        report = execution["finish_report"]
        task_round = instance.get("binding_kind") == "task"
        task_done = self.state.ready and await self._task_done(instance)
        project_done = self.state.ready and await self._project_completed()
        close = bool(
            instance.get("close_mode") == "immediate"
            or project_done
            or (
                task_done
                and (
                    instance.get("task_key")
                    or instance.get("close_mode") == "after_current_task"
                )
            )
        )
        # A backend may observe the shared phase change and exit before the local
        # reconciler records a stop request. Such an interruption must not consume
        # the task's next flow step or a finite-loop round.
        interrupted = instance.get("close_reason") == "phase_changed"
        if self.state.goal_material and self.state.ready and not instance.get("close_mode"):
            grant = self.state._control()["executions"].get(execution["execution_id"])
            interrupted = not self.state.phase_allows(instance["role_id"], grant)
        park = interrupted and not project_done and not (task_done and instance.get("task_key"))
        if park:
            close = False
        if not close and pending and (binding := instance.get("trigger")):
            event = self.state._control()["trigger_events"].get(binding["event_id"], {})
            rule = self.config.triggers.get(event.get("trigger_id"), {})
            if "result" in rule:
                for effect in pending:
                    for operation in effect.get("operations", ()):
                        command = (self.store.operation(operation["operation_id"]) or {}).get("command", {})
                        args = command.get("args", {})
                        if (command.get("action") in {"set_status", "task_result"}
                                and {"material": args.get("material"), "id": args.get("id")} == event["source"]):
                            # The bound grant must remain live until the last result write is decided.
                            self.store.put_local("executions", execution["execution_id"], execution)
                            return
        if "end_command" not in execution:
            execution["end_command"] = {
                "kind": "end_execution",
                "execution_id": execution["execution_id"],
                "pending_operations": sorted(
                    {
                        op["operation_id"]
                        for e in pending
                        for op in e.get("operations", [])
                    }
                ),
            }
            self.store.put_local("executions", execution["execution_id"], execution)
        operation_id = "end_" + execution["execution_id"]
        try:
            receipt = await self.state.submit_control_change(
                execution["end_command"], operation_id=operation_id
            )
        except ResearchError as exc:
            receipt = {
                "status": "unknown",
                "operation_id": operation_id,
                "error": exc.to_dict(),
            }
        execution["end_receipt"] = receipt
        if receipt["status"] not in {"committed", "saved_locally"}:
            self.store.put_local("executions", execution["execution_id"], execution)
            return
        late_question = any(
            get_path(self.store.operation(op["operation_id"]) or {}, "command.args.wait") is True
            for effect in pending
            if effect["tool_id"] == "task.discuss"
            for op in effect.get("operations", ())
        )
        if not close and ((execution.get("feedback_target") and pending) or late_question):
            # A pending submission or question may determine the next scheduling state.
            self.store.put_local("executions", execution["execution_id"], execution)
            return
        await self._settle_accounting(execution)
        task_decision = None
        if task_round and not park:
            force_close = bool(
                instance.get("close_mode") == "immediate" or project_done
            )
            task_decision = await self._settle_task_binding(
                instance, force_close=force_close
            )
            if task_decision == "closed":
                close = True
                if not instance.get("close_reason"):
                    instance["close_reason"] = "task_completed"
        if (not close and instance.get("trigger")
                and any(rule.get("discussion") for rule in self.config.triggers.values())):
            if question := discussion.wait_request(self, execution):
                instance["discussion_wait"] = question
        waiting_reply = not close and bool(instance.get("discussion_wait"))
        output = report.get("output")
        if isinstance(output, str):
            try:
                output = json.loads(output)
            except (ValueError, TypeError):
                pass
        step = execution.get("step")
        reason = report.get("reason", "completed")
        limit_policy = (
            execution["resolved"]
            .get("limits", {})
            .get("round", {})
            .get("on_limit", "new_session")
        )
        was_discussion = bool(execution["spec"].get("discussion_wake"))
        advances_output = not (was_discussion or waiting_reply) and (
            reason == "completed"
            or (reason in {"limit", "round_limit"} and limit_policy == "next_step")
        )
        if advances_output and step and step.get("output", {}).get("fields"):
            if not isinstance(output, dict) or not set(
                step["output"]["fields"]
            ).issubset(output):
                execution["output_warning"] = "invalid_step_output"
        if advances_output and step and isinstance(output, dict):
            field = step.get("task_ref_output")
            if field:
                ref = output.get(field)
                if not isinstance(ref, dict) or set(("material", "id")) - set(ref):
                    execution["output_warning"] = "invalid_task_reference"
                else:
                    role = self.config.characters.get(instance["role_id"], {})
                    task_material = role.get("task_completion", {}).get("material")
                    if ref["material"] != task_material:
                        execution["output_warning"] = "invalid_task_reference"
                    elif (
                        instance.get("close_mode") == "after_current_task"
                        and instance.get("current_task")
                        and ref != instance["current_task"]
                    ):
                        execution["output_warning"] = "changed_frozen_task"
                    else:
                        try:
                            # Finalization follows shared end confirmation, so its trusted
                            # read must not impersonate an already-ended model execution.
                            candidate = replace(
                                self.execution_principal(execution["execution_id"]),
                                execution_id=None,
                            )
                            got = await self.state.call(
                                "state.get",
                                {"material": ref["material"], "id": ref["id"]},
                                candidate,
                            )
                            record = got.get("record", got)
                            if record.get("record_state", "active") != "active":
                                raise ValueError("void")
                            instance["current_task"] = {
                                "material": ref["material"],
                                "id": ref["id"],
                            }
                        except (ResearchError, ValueError):
                            execution["output_warning"] = "invalid_task_reference"
        if advances_output and step and output is not None and any(
            other.get("input_from_step") == step["id"]
            for other in self.config.flows.get(execution["spec"].get("flow_id"), {}).get("steps", ())
        ):
            instance["step_outputs"][step["id"]] = {
                "value": output, "read_scope": execution["session_read_scope"],
            }
        session_id = execution.get("session_id") or report.get("session_id")
        if session_id and not was_discussion:
            session = {
                "id": session_id,
                "execution_id": execution["execution_id"],
                "executor": execution["spec"].get("executor"),
                "model": execution["spec"].get("model"),
                "source": execution["spec"]["model_admission"]["source"],
                "environment": execution["spec"].get("environment", "isolated"),
            }
            if "session_resumable" in execution:
                session["resumable"] = execution["session_resumable"]
            elif execution.get("backend_can_resume") is False:
                session["resumable"] = False
            if execution["spec"].get("progress_input"):
                session["progress_input"]=execution["spec"]["progress_input"]["id"]
            if scope := execution.get("session_read_scope"):
                session["read_scope"] = scope
            if reason in {"completed", "limit", "round_limit"} and execution.get("prompt_sections"):
                session["prompt_sections"] = execution["prompt_sections"]
            for alias in instance["flow_sessions"].values():
                if alias["id"] == session_id:
                    alias["prompt_sections"] = session.get("prompt_sections", {})
            instance["last_session"] = session
            if step:
                instance["flow_sessions"][step["id"]] = session
        if not was_discussion:
            instance.pop("next_session", None)
        # An acknowledged discussion question pauses the current business turn.
        # Other verified exits advance the configured flow or loop as usual.
        cycle_completed = False
        if execution["spec"].get("flow_id"):
            for key in instance["flow_usage"]:
                instance["flow_usage"][key] += execution["usage"][key]
            if not execution.get("usage_known"):
                reservation = {}
                for field, key in [
                    ("token_limit", "tokens"),
                    ("execution_time_limit", "execution_seconds"),
                ]:
                    cap = execution["spec"]["limits"].get(field)
                    reservation[key] = (
                        max(0, cap - execution["usage"][key]) if cap is not None else 0
                    )
                    instance.setdefault("flow_reserved", {}).setdefault(key, 0)
                    instance["flow_reserved"][key] += reservation[key]
                execution["flow_reservation"] = reservation
                execution["flow_cycle"] = instance["cycles"]
                execution["flow_usage_recorded"] = copy.deepcopy(execution["usage"])
            flow_limits = execution["resolved"].get("limits", {}).get("flow", {})
            flow_exhausted = any(
                flow_limits.get(field) is not None
                and instance["flow_usage"][key]
                + instance.get("flow_reserved", {}).get(key, 0)
                >= flow_limits[field]
                for field, key in [
                    ("token_limit", "tokens"),
                    ("execution_time_limit", "execution_seconds"),
                ]
            )
            feedback_target = execution.get("feedback_target")
            if (was_discussion or waiting_reply) and not flow_exhausted:
                # A discussion turn or a question awaiting reply does not consume the business step.
                pass
            elif feedback_target and not flow_exhausted and not close and (not park or advances_output):
                submitted = self.tools.triggered_by_execution(
                    execution["execution_id"], feedback_target["trigger"], feedback_target["material"]
                )
                feedback.advance(instance, execution, submitted)
            elif park and not advances_output and not flow_exhausted:
                # Retry the interrupted flow step after the phase permits it again.
                pass
            elif (
                reason in {"limit", "round_limit"}
                and not flow_exhausted
                and limit_policy != "next_step"
            ):
                if limit_policy in {"resume_session", "continue_goal"} and session_id:
                    instance["next_session"] = {"action": "resume", "id": session_id}
            else:
                instance["step_index"] += 1
            flow = self.config.flows.get(execution["spec"]["flow_id"])
            if (
                flow_exhausted
                or not flow
                or instance["step_index"] >= len(flow["steps"])
            ):
                instance.update(
                    step_index=0,
                    flow_sessions={},
                    step_outputs={},
                    flow_usage={"tokens": 0, "execution_seconds": 0.0},
                    flow_reserved={"tokens": 0, "execution_seconds": 0.0},
                )
                instance.pop("last_session", None)
                instance.pop("next_session", None)
                instance.pop("feedback_wait", None)
                instance.pop("feedback_error", None)
                instance.pop("discussion_wait", None)
                if not task_round:
                    instance["cycles"] += 1
                    cycle_completed = True
        else:
            if not waiting_reply and (not park or advances_output):
                if not task_round:
                    instance["cycles"] += 1
                    cycle_completed = True
            policy = (
                execution["resolved"].get("limits", {}).get("round", {}).get("on_limit")
            )
            if (
                reason in {"limit", "round_limit"}
                and policy in {"resume_session", "continue_goal"}
                and session_id
            ):
                instance["next_session"] = {"action": "resume", "id": session_id}
        instance.update(current_execution=None, status="closed" if close else "idle")
        if not close and instance.get("feedback_error"):
            instance["status"] = "feedback_incomplete"
        elif not close and instance.get("discussion_wait"):
            instance["status"] = "waiting_discussion"
        elif not close and instance.get("feedback_wait"):
            instance["status"] = "waiting_feedback"
        if park:
            instance.update(status="waiting_phase", close_mode=None, close_reason=None)
        if instance.get("close_mode") == "after_current_task" and not instance.get(
            "current_task"
        ):
            close = True
            instance.update(status="closed", close_reason="no_bound_task")
        if (
            instance.get("claim_candidate")
            and not instance.get("current_task")
            and not instance.get("task_key")
            and not instance.get("trigger")
        ):
            # A transient claim worker exits after its first round when it did
            # not bind a task; a claimed worker cleared this marker locally.
            close = True
            instance.update(status="closed", close_reason="no_bound_task")
        if close and not instance.get("close_reason"):
            instance["close_reason"] = (
                "project_completed"
                if project_done
                else "task_completed" if task_done else "stopped"
            )
        if task_round:
            if (
                instance.get("status") != "idle"
                or task_decision != "unbound"
            ):
                instance.pop("next_run_at", None)
            # When a resident task finishes and unbinds, _resume_resident_loop
            # leaves an immediate or daily-scheduled autonomous cycle intact.
        elif not close and instance.get("status") == "idle" and cycle_completed:
            loop = execution["resolved"].get("execution", {}).get("loop", {})
            max_cycles = loop.get("max_cycles")
            if max_cycles is not None and instance["cycles"] >= max_cycles:
                instance.pop("next_run_at", None)
            else:
                due = next_loop_run(loop, time.time())
                if due is None:
                    instance.pop("next_run_at", None)
                else:
                    instance["next_run_at"] = due
        else:
            instance.pop("next_run_at", None)
        execution.update(status="finished", advanced=True)
        if self.extensions:
            self.store.put_local(
                "extension_results",
                execution["execution_id"],
                {
                    "execution_id": execution["execution_id"],
                    "instance_id": execution["instance_id"],
                    "role_id": execution["spec"]["role_id"],
                    "task_ref": copy.deepcopy(execution["spec"].get("task_ref")),
                    "reason": reason,
                    "output": copy.deepcopy(report.get("output")),
                    "ended_confirmed": True,
                },
            )
        self.history.finished(execution, report.get("output"))
        # Only unresolved work needs its full prompt, pinned tools and adapter
        # binding. Final report hashes and compact identities retain deduplication.
        self._compact_execution_payload(execution)
        execution["finish_report"] = {
            key: value for key, value in report.items() if key != "output"
        }
        if close:
            instance.pop("discussion_wait", None)
            instance["pending_release"] = "release_" + execution["execution_id"]
        with self.store.transaction():
            self.store.put_local("executions", execution["execution_id"], execution)
            self.store.put_local("instances", instance["instance_id"], instance)
            if hasattr(self.tools, "retire_execution"):
                self.tools.retire_execution(execution["execution_id"])
            self.store.retire_execution_access(execution["execution_id"])
        self._clock_starts.pop(execution["execution_id"], None)
        self._toolsets.pop(execution["execution_id"], None)
        # A remote release may need a retry after local closure has committed.
        if close:
            await self._release(instance)

    async def _release(self, instance):
        operation_id = instance.get("pending_release")
        if not operation_id:
            return
        receipt = await self.state.submit_control_change(
            {
                "kind": "release",
                "instance_id": instance["instance_id"],
                "task_key": instance.get("task_key"),
            },
            operation_id=operation_id,
        )
        if receipt["status"] == "committed":
            instance.pop("pending_release", None)
            self.store.put_local("instances", instance["instance_id"], instance)

    async def _stop_locked(self, instance, mode, reason="manual"):
        if mode not in {"immediate", "after_current_task"}:
            raise ResearchError("invalid_stop_mode", "Unsupported close mode")
        if reason == "phase_changed" and not instance.get("current_execution"):
            instance.update(status="waiting_phase", close_mode=None, close_reason=None)
            instance.pop("next_run_at", None)
            self.store.put_local("instances", instance["instance_id"], instance)
            return
        instance["close_mode"] = mode
        instance["close_reason"] = reason
        eid = instance.get("current_execution")
        if mode == "after_current_task" and (instance.get("current_task") or eid):
            self.store.put_local("instances", instance["instance_id"], instance)
            return
        if eid:
            execution = self._execution(eid)
            if execution["status"] == "prepared":
                report = {
                    "kind": "finished",
                    "report_seq": execution["report_seq"] + 1,
                    "reason": "not_started",
                    "usage": {"tokens": 0, "execution_seconds": 0.0},
                    "ended_confirmed": True,
                }
                sealed = copy.deepcopy(execution)
                sealed.update(
                    status="settling",
                    report_seq=report["report_seq"],
                    report_digest=digest(report),
                    finish_report=report,
                    ended_confirmed=True,
                    usage_known=True,
                )
                if self.store.cas_local(
                    "executions", eid, "status", "prepared", sealed
                ):
                    self.store.put_local("instances", instance["instance_id"], instance)
                    await self._settle_and_advance(sealed)
                    return
            elif execution["status"] in {"starting", "running"}:
                execution["status"] = "stopping"
                self.store.put_local("executions", eid, execution)
            instance["status"] = "stopping"
        else:
            instance["status"] = "closed"
            instance.pop("next_run_at", None)
            instance.pop("discussion_wait", None)
            instance["pending_release"] = (
                "release_idle_"
                + instance["instance_id"]
                + "_"
                + str(instance.get("attempt", 0))
            )
        self.store.put_local("instances", instance["instance_id"], instance)
        if instance.get("pending_release"):
            await self._release(instance)

    async def stop_instance(self, instance_id, mode="immediate"):
        async with self._lock:
            instance = self._instance(instance_id)
            await self._stop_locked(instance, mode)
            return self._instance(instance_id)

    async def request_execution_stop(self, execution_id, owner="local"):
        """Interrupt owned work for driver shutdown without deleting its instance."""
        async with self._lock:
            execution = self._execution(execution_id)
            if execution["owner"] != owner:
                raise ResearchError("execution_owned", "Execution owner mismatch")
            if execution["status"] in {"starting", "running", "stopping", "unknown"}:
                execution["stop_requested"] = True
                if execution["status"] != "unknown":
                    execution["status"] = "stopping"
                self.store.put_local("executions", execution_id, execution)
            return {"status": execution["status"]}

    def _restart_locked(self, instance):
        if instance.get("current_execution"):
            raise ResearchError(
                "execution_unresolved", "Resolve the previous execution before restart"
            )
        if instance.get("pending_release"):
            raise ResearchError(
                "settlement_pending", "Resource release has not committed"
            )
        if instance.get("discussion_wait"):
            raise ResearchError("waiting_discussion", "等待当前任务的指定讨论答复")
        if instance.get("feedback_error") and instance["status"] == "feedback_incomplete":
            instance.pop("feedback_error")
            instance["status"] = "waiting_feedback" if instance.get("feedback_wait") else "idle"
            self.store.put_local("instances", instance["instance_id"], instance)
            return instance
        instance.pop("feedback_wait", None)
        instance.pop("feedback_error", None)
        instance.update(
            status="idle",
            close_mode=None,
            close_reason=None,
            cycles=0,
            step_index=0,
            flow_sessions={},
            step_outputs={},
            flow_usage={"tokens": 0, "execution_seconds": 0.0},
            flow_reserved={"tokens": 0, "execution_seconds": 0.0},
        )
        instance.pop("next_run_at", None)
        due = initial_loop_run(self._loop_config(instance["group_id"]), time.time())
        if due is not None:
            instance["next_run_at"] = due
        instance.pop("failure_code", None)
        instance.pop("failed_at", None)
        instance["attempt"] += 1
        if instance.get("trigger"):
            instance["trigger"]["attempt"] = instance["attempt"]
        self.store.put_local("instances", instance["instance_id"], instance)
        return instance

    async def restart(self, instance_id):
        async with self._lock:
            instance = self._instance(instance_id)
            self.state.require_phase(instance["role_id"])
            return self._restart_locked(instance)

    restart_instance = restart
    start_instance = spawn

    def adopt_config(self, config):
        """Bind an already validated/committed version, without any network mutation."""
        if (
            config.project_id != self.config.project_id
            or config.node_id != self.config.node_id
        ):
            raise ResearchError(
                "identity_change", "Hot reload cannot replace project or node identity"
            )
        self.config = config
        self.state.set_config(config)
        self.tools.set_config(config)
        self.configuration_error = None

    async def reload(self, config, control_already_applied=False, *, include_history=True, reconcile=True):
        async with self._lock:
            if (self.config.deployment["execution_source"] != config.deployment["execution_source"]
                    and any(i.get("current_execution") for i in self.list_instances(include_history=False))):
                raise ResearchError("node_busy", "请在本机当前执行结束后切换执行来源")
            self.adopt_config(config)
        if control_already_applied or not reconcile:
            return self.list_instances(include_history=include_history)
        return await self.reconcile(include_history=include_history)

    async def status(self):
        return {
            "project_id": self.config.project_id,
            "node_id": self.config.node_id,
            "ready": self.state.ready,
            "blocked_reason": self.state.blocked_reason,
            "instances": self.list_instances(),
            "budget": (await self.state.control_snapshot("budget")).get("budget", {}),
            "project_completed": (
                await self._project_completed() if self.state.ready else False
            ),
        }
