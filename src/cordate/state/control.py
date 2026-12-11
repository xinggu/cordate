"""Protected execution admission and cumulative settlement in the state transaction."""

from __future__ import annotations
import copy
import math
from cordate.errors import ResearchError
from cordate.util import new_id
from .control_rows import execution_rows, has_unfinished_execution, instance_claims, role_slot_count
from .triggers import (
    close_claim,
    missing_sources,
    register_event,
    slot_label,
    validate_slot,
)


MODEL_SELECTIONS = ("provider_catalog", "pinned_backend", "registered_host")


def validate_model_admission(config, role_id, admission, *, expected_model=None):
    """Check a trusted controller's pre-execution selection against common policy.

    This is admission evidence from a trusted node/controller, not a provider or
    hardware attestation. Every member performs the same policy check before a
    shared grant can reserve a task, role slot, or project budget.
    """
    if not isinstance(admission, dict) or set(admission) != {
        "model",
        "source",
        "selection",
    }:
        raise ResearchError(
            "model_admission_required",
            "Execution needs a complete pre-execution model admission",
        )
    model, source, selection = (
        admission["model"],
        admission["source"],
        admission["selection"],
    )
    if (
        not isinstance(model, str)
        or not model.strip()
        or model != model.strip()
        or len(model) > 256
        or model.lower() in {"auto", "default", "latest", "unknown", "your_model_id"}
        or any(c in model for c in "*?\n\r")
        or not isinstance(source, str)
        or not source.strip()
        or source != source.strip()
        or len(source) > 1024
        or any(ord(c) < 32 for c in source)
        or not isinstance(selection, str)
        or selection not in MODEL_SELECTIONS
    ):
        raise ResearchError(
            "invalid_model_admission",
            "Model admission must identify one fixed model and source",
        )
    if expected_model is not None and model != expected_model:
        raise ResearchError(
            "model_mismatch",
            "Pre-execution model selection differs from the configured model",
        )
    role = config.characters.get(role_id)
    if role is None:
        raise ResearchError("unknown_role", "Role is not in the current project")
    policy_id = role.get("model_policy")
    if policy_id:
        policy = config.raw["model_policies"][policy_id]
        if model not in policy["allowed_model_ids"]:
            raise ResearchError(
                "model_not_allowed", "Model is outside the common role policy"
            )
        if (
            policy.get("allowed_sources") is not None
            and source not in policy["allowed_sources"]
        ):
            raise ResearchError(
                "source_not_allowed",
                "Execution source is outside the common role policy",
            )
    return {"model": model, "source": source, "selection": selection}


def number(value, field):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ResearchError(
            "invalid_control", f"{field} must be a finite nonnegative number"
        )
    return value


def initial_control(config):
    limits = config.project.get("limits", {})
    return {
        "project": {
            "status": "running",
            "master_node_id": config.project.get("master_node_id"),
        },
        "claims": {},
        "slots": {},
        "executions": {},
        "trigger_events": {},
        "trigger_sources": {},
        "budget": {
            "token_limit": limits.get("token_limit"),
            "execution_time_limit": limits.get("execution_time_limit"),
            "used_tokens": 0,
            "used_seconds": 0,
            "reserved_tokens": 0,
            "reserved_seconds": 0,
        },
    }


def _release_publication_pause(project, command, fallback):
    if "release_publication_pause" not in command:
        return fallback
    owner = command["release_publication_pause"]
    if not isinstance(owner, str) or not owner:
        raise ResearchError("invalid_control", "Invalid publication pause owner")
    pause = project.get("publication_pause")
    if pause and pause["owner"] == owner:
        del project["publication_pause"]
        if project["status"] == "paused":
            return pause["previous"]
    return project["status"]


def apply_control(service, state, command):
    """Mutate the detached working set supplied for this evaluation."""
    kind = command.get("kind")
    budget = state["budget"]
    executions = state["executions"]
    claims = state["claims"]
    slots = state["slots"]
    if kind == "normalize_control":
        return state, {"normalized": True}
    if kind == "sync_triggers":
        created = 0
        for trigger_id, rule, record in missing_sources(service, state):
            register_event(state, trigger_id, rule, record, record["_revision"])
            created += 1
        return state, {"created": created}
    if kind == "expire_leases":
        # Revocation fences future effects. It is not evidence that a remote
        # process actually exited or that its remaining reserved budget is free.
        for eid in command["executions"]:
            ex = executions[eid]
            ex["fenced"] = True
        for iid in command["instances"]:
            slots.pop(iid, None)
            for key in instance_claims(claims, iid):
                del claims[key]  # A new instance can claim the still-pending event.
        return state, {"fenced": command["executions"]}
    if kind == "admit":
        service.require_role(command["role_id"], command["node_id"], confirmed=True)
        ref = command.get("task_ref")
        if ref:
            policy = service.node_policy(command["node_id"], confirmed=True)
            if policy is not None and not policy["materials"].get(ref["material"], {}).get("read"):
                raise ResearchError("permission_denied", "节点 token 无权读取绑定任务材料")
        execution_id = command["execution_id"]
        instance_id = command["instance_id"]
        model_admission = validate_model_admission(
            service.config, command["role_id"], command.get("model_admission")
        )
        if execution_id in executions:
            old = executions[execution_id]
            keys = (
                "instance_id",
                "node_id",
                "role_id",
                "owner",
                "task_key",
                "task_ref",
                "trigger",
                "model_admission",
            )
            if any(old.get(k) != command.get(k) for k in keys):
                raise ResearchError(
                    "execution_conflict",
                    "Execution identity already has another admission",
                )
            return state, copy.deepcopy(old)
        if (
            state["project"]["status"] not in ("running", "budget_exhausted")
            or service.project_complete()
        ):
            raise ResearchError("project_stopped", "Project is stopped or complete")
        if any(
            e["instance_id"] == instance_id and not e.get("finished", False)
            for e in execution_rows(executions, active=True, instance=instance_id)
        ):
            raise ResearchError(
                "execution_conflict",
                "Instance already has an active or unresolved execution",
            )
        role = service.config.characters.get(command["role_id"])
        if role is None:
            raise ResearchError("unknown_role", "Role is not in the current project")
        service.require_phase(command["role_id"])
        if role.get("placement") == "master_only" and command["node_id"] != state[
            "project"
        ].get("master_node_id"):
            raise ResearchError(
                "role_placement", "Only the current master can host this role"
            )
        token_res = number(command.get("tokens_reservation", 0), "tokens_reservation")
        second_res = number(
            command.get("seconds_reservation", 0), "seconds_reservation"
        )
        for limit, used, reserved, request in [
            ("token_limit", "used_tokens", "reserved_tokens", token_res),
            ("execution_time_limit", "used_seconds", "reserved_seconds", second_res),
        ]:
            if (
                budget[limit] is not None
                and budget[used] + budget[reserved] + request > budget[limit]
            ):
                raise ResearchError(
                    "budget_exhausted", "Project budget cannot reserve this execution"
                )
            if budget[limit] is not None and budget[used] >= budget[limit]:
                raise ResearchError("budget_exhausted", "Project budget is exhausted")
        task_key = command.get("task_key")
        event = validate_slot(service, state, command)
        if event is not None and event.get("discussion_waits"):
            from .discussion import require_answer

            try:
                require_answer(event, command)
            except ResearchError as exc:
                raise ResearchError("waiting_discussion", "仍在等待这次追问的答复") from exc
        if event is not None and (event.get("resolution") or
                slot_label(command["role_id"], command["trigger"]["index"]) in event.get("results", {})):
            raise ResearchError("trigger_completed", "此名额已提交正式结论")
        if task_key:
            claim = claims.get(task_key)
            if claim and claim["instance_id"] != instance_id:
                raise ResearchError("task_claimed", "Task already has a live claimant")
            if command.get("task_ref"):
                ref = command["task_ref"]
                record = service.store.get_record(ref["material"], ref["id"])
                required_state = (
                    event["source_state"] if event is not None else "active"
                )
                if not record or record.get("record_state") != required_state:
                    raise ResearchError("invalid_task", "Task reference is not active")
        limit = role.get("project_concurrency_limit")
        supplied = command.get("project_concurrency_limit")
        if supplied is not None:
            limit = min(limit, supplied) if limit is not None else supplied
        if (
            limit is not None
            and instance_id not in slots
            and role_slot_count(slots, command["role_id"]) >= limit
        ):
            raise ResearchError("role_busy", "All project-wide role slots are occupied")
        if instance_id in slots:
            slot = slots[instance_id]
            if (
                slot["role_id"] != command["role_id"]
                or slot["node_id"] != command["node_id"]
            ):
                raise ResearchError(
                    "slot_conflict", "Instance slot belongs to another role or node"
                )
        if task_key and task_key not in claims:
            claims[task_key] = {
                "instance_id": instance_id,
                "node_id": command["node_id"],
                "role_id": command["role_id"],
                "claim_id": command.get("claim_id") or f"claim:{execution_id}",
                "task_ref": command.get("task_ref"),
                "trigger": copy.deepcopy(command.get("trigger")),
            }
        if event is not None:
            event.get("closed", {}).pop(
                slot_label(command["role_id"], command["trigger"]["index"]), None
            )
        slots.setdefault(
            instance_id,
            {
                "instance_id": instance_id,
                "node_id": command["node_id"],
                "role_id": command["role_id"],
            },
        )
        admitted = {
            k: copy.deepcopy(command.get(k))
            for k in (
                "execution_id",
                "instance_id",
                "node_id",
                "role_id",
                "owner",
                "task_key",
                "task_ref",
                "trigger",
                "config_version",
                "model_admission",
            )
        }
        if task_key and any(e.get("fenced") for e in execution_rows(executions, task=task_key)):
            admitted["grant_version"] = 1 + max(
                e.get("grant_version", 1) for e in execution_rows(executions, task=task_key)
            )
        admitted.update(
            {
                "model_admission": model_admission,
                "finished": False,
                "ended": False,
                "usage_finalized": False,
                "usage_pending": True,
                "report_seq": -1,
                "usage": {"tokens": 0, "execution_seconds": 0},
                "tokens_reservation": token_res,
                "seconds_reservation": second_res,
            }
        )
        if service.goal_material:
            epoch = service.goal_phase()["stops"].get(command["role_id"])
            if epoch:
                admitted["phase_epoch"] = epoch
        executions[execution_id] = admitted
        budget["reserved_tokens"] += token_res
        budget["reserved_seconds"] += second_res
        return state, copy.deepcopy(admitted)
    if kind == "end_execution":
        ex = executions.get(command["execution_id"])
        if not ex:
            raise ResearchError(
                "unknown_execution", "Execution has no confirmed admission"
            )
        pending = command.get("pending_operations", [])
        if not isinstance(pending, list) or any(
            not isinstance(x, str) for x in pending
        ):
            raise ResearchError(
                "invalid_control", "Pending operations must be original operation IDs"
            )
        # This ends execution authority independently of final billing. Original
        # submitted effects may still reach their original terminal decisions.
        ex["finished"] = ex["ended"] = True
        ex["usage_pending"] = not ex.get("usage_finalized", False)
        ex["pending_operations"] = sorted(
            set(ex.get("pending_operations", [])) | set(pending)
        )
        return state, copy.deepcopy(ex)
    if kind == "settle":
        ex = executions.get(command["execution_id"])
        if not ex:
            raise ResearchError(
                "unknown_execution", "Execution has no confirmed admission"
            )
        seq = command.get("report_seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ResearchError("invalid_report", "report_seq must be nonnegative")
        usage = command.get("usage", {})
        tokens = number(usage.get("tokens", 0), "usage.tokens")
        seconds = number(usage.get("execution_seconds", 0), "usage.execution_seconds")
        if seq <= ex["report_seq"]:
            if seq == ex["report_seq"] and (
                tokens != ex["usage"]["tokens"]
                or seconds != ex["usage"]["execution_seconds"]
                or bool(command.get("finished")) != ex["finished"]
            ):
                raise ResearchError(
                    "report_conflict",
                    "Same report sequence contains different cumulative usage",
                )
            return state, copy.deepcopy(ex)
        if ex.get("usage_finalized", ex["finished"]):
            raise ResearchError(
                "execution_finished", "Final usage has already been confirmed"
            )
        if tokens < ex["usage"]["tokens"] or seconds < ex["usage"]["execution_seconds"]:
            raise ResearchError(
                "usage_regression", "Cumulative usage must not decrease"
            )
        dt = tokens - ex["usage"]["tokens"]
        ds = seconds - ex["usage"]["execution_seconds"]
        ex["overrun_tokens"] = ex.get("overrun_tokens", 0) + (
            max(0, dt - ex["tokens_reservation"])
            if budget["token_limit"] is not None
            else 0
        )
        ex["overrun_seconds"] = ex.get("overrun_seconds", 0) + (
            max(0, ds - ex["seconds_reservation"])
            if budget["execution_time_limit"] is not None
            else 0
        )
        budget["used_tokens"] += dt
        budget["used_seconds"] += ds
        for diff, field, total in (
            (dt, "tokens_reservation", "reserved_tokens"),
            (ds, "seconds_reservation", "reserved_seconds"),
        ):
            released = min(ex[field], diff)
            ex[field] -= released
            budget[total] -= released
        ex["usage"] = {"tokens": tokens, "execution_seconds": seconds}
        ex["report_seq"] = seq
        if command.get("finished", False):
            ex["finished"] = ex["ended"] = True
            ex["usage_finalized"] = True
            ex["usage_pending"] = False
            budget["reserved_tokens"] -= ex["tokens_reservation"]
            budget["reserved_seconds"] -= ex["seconds_reservation"]
            ex["tokens_reservation"] = ex["seconds_reservation"] = 0
            if command.get("release_claim") and not ex.get("fenced") and ex.get("task_key"):
                claim = claims.get(ex["task_key"])
                if claim and claim["instance_id"] == ex["instance_id"]:
                    close_claim(state, claim)
                    del claims[ex["task_key"]]
            if command.get("release_slot") and not ex.get("fenced"):
                slots.pop(ex["instance_id"], None)
        elif command.get("release_claim") or command.get("release_slot"):
            raise ResearchError(
                "execution_active", "Cannot release resources before confirmed finish"
            )
        exhausted = any(
            budget[limit] is not None
            and (
                budget[used] >= budget[limit]
                or budget[used] + budget[reserved] > budget[limit]
            )
            for limit, used, reserved in [
                ("token_limit", "used_tokens", "reserved_tokens"),
                ("execution_time_limit", "used_seconds", "reserved_seconds"),
            ]
        )
        if exhausted and state["project"]["status"] == "running":
            state["project"]["status"] = "budget_exhausted"
        elif not exhausted and state["project"]["status"] == "budget_exhausted":
            state["project"]["status"] = "running"
        return state, copy.deepcopy(ex)
    if kind == "reserve_more":
        ex = executions.get(command["execution_id"])
        if not ex or ex["finished"] or ex.get("fenced"):
            raise ResearchError(
                "unknown_execution", "No active execution to reserve for"
            )
        for field, bfield, limit, used in [
            ("tokens_reservation", "reserved_tokens", "token_limit", "used_tokens"),
            (
                "seconds_reservation",
                "reserved_seconds",
                "execution_time_limit",
                "used_seconds",
            ),
        ]:
            amount = number(command.get(field, 0), field)
            if (
                budget[limit] is not None
                and budget[used] + budget[bfield] + amount > budget[limit]
            ):
                raise ResearchError(
                    "budget_exhausted", "Additional reservation exceeds project budget"
                )
            ex[field] += amount
            budget[bfield] += amount
        return state, copy.deepcopy(ex)
    if kind == "release":
        iid = command["instance_id"]
        if any(
            e["instance_id"] == iid and not e["finished"] for e in execution_rows(executions, active=True, instance=iid)
        ):
            raise ResearchError(
                "execution_active",
                "Unresolved execution must be settled before release",
            )
        slots.pop(iid, None)
        for key in instance_claims(claims, iid):
            if not command.get("task_key") or command["task_key"] == key:
                close_claim(state, claims.pop(key))
        return state, {"instance_id": iid, "released": True}
    if kind == "set_limits":
        for field in ("token_limit", "execution_time_limit"):
            if field in command:
                value = command[field]
                if value is not None:
                    number(value, field)
                budget[field] = value
        if state["project"]["status"] == "budget_exhausted" and all(
            budget[l] is None
            or budget[u] < budget[l]
            and budget[u] + budget[r] <= budget[l]
            for l, u, r in [
                ("token_limit", "used_tokens", "reserved_tokens"),
                ("execution_time_limit", "used_seconds", "reserved_seconds"),
            ]
        ):
            state["project"]["status"] = "running"
        return state, copy.deepcopy(budget)
    if kind == "project_status":
        if command.get("status") not in ("running", "paused", "stopped"):
            raise ResearchError("invalid_control", "Invalid project status")
        project = state["project"]
        owner = command.get("publication_pause")
        if owner is not None:
            if not isinstance(owner,str) or not owner or command["status"] != "paused" or "release_publication_pause" in command:
                raise ResearchError("invalid_control", "Invalid publication pause")
            if project["status"] in ("running", "budget_exhausted"):
                project["publication_pause"] = {"owner":owner, "previous":project["status"]}
                project["status"] = "paused"
        elif "release_publication_pause" in command:
            project["status"] = _release_publication_pause(project, command, command["status"])
        else:
            project.pop("publication_pause", None)
            project["status"] = command["status"]
        return state, copy.deepcopy(project)
    if kind == "set_master":
        # Role handoff has to drain both old and new qualified work before common change.
        if any(
            not ex["finished"]
            and service.config.characters.get(ex["role_id"], {}).get("placement")
            == "master_only"
            for ex in execution_rows(executions, active=True)
        ):
            raise ResearchError(
                "master_busy", "Master-only executions must finish before handoff"
            )
        node = command.get("master_node_id")
        view = service.store.get_shared("network_view", {})
        if node is not None and view and node not in view.get("members", {}):
            raise ResearchError("invalid_master", "Master must be a confirmed member")
        state["project"]["master_node_id"] = node
        return state, copy.deepcopy(state["project"])
    if kind == "config_update":
        if not command.get("append_policy_only") and has_unfinished_execution(executions, require_unfenced=True):
            raise ResearchError(
                "config_busy",
                "Finish active or unresolved executions before changing common configuration",
            )
        limits = command.get("limits", {})
        for field in ("token_limit", "execution_time_limit"):
            value = limits.get(field)
            if value is not None:
                number(value, field)
            budget[field] = value
        state["project"]["master_node_id"] = command.get("master_node_id")
        resume = command.get("resume_status", "paused")
        if resume not in ("running", "paused", "stopped", "budget_exhausted"):
            raise ResearchError("invalid_control", "Invalid publication resume state")
        state["project"]["status"] = _release_publication_pause(state["project"], command, resume)
        if state["project"]["status"] == "budget_exhausted" and all(
            budget[l] is None
            or budget[u] < budget[l]
            and budget[u] + budget[r] <= budget[l]
            for l, u, r in [
                ("token_limit", "used_tokens", "reserved_tokens"),
                ("execution_time_limit", "used_seconds", "reserved_seconds"),
            ]
        ):
            state["project"]["status"] = "running"
        return state, {
            "kind": kind,
            "common_version": command["publication"]["common_version"],
        }
    if kind == "network_membership":
        return state, {"kind": kind}
    raise ResearchError("invalid_control", "Unknown protected control command")
