"""Controlled operator task dispatch through the existing task/state channel.

The Coordinator only translates an authored task rule into the same state
operation used by model ``task.delegate`` calls.  Eligibility is evaluated
before any write; a committed task still relies on the normal runtime
reconciliation and trigger machinery to bind executors.
"""

from __future__ import annotations

from . import task_requirements
from .errors import ResearchError
from .state import tasks as task_state
from .tools import tasks as task_tools


_PAYLOAD_FIELDS = frozenset({"rule", "fields", "replace_id", "expected_revision"})


def _invalid(message: str, details=None):
    return ResearchError("invalid_arguments", message, details)


def _payload_args(payload):
    if not isinstance(payload, dict):
        raise _invalid("派发请求必须是对象")
    unexpected = sorted(set(payload) - _PAYLOAD_FIELDS)
    if unexpected:
        raise _invalid("派发请求包含未知字段", {"fields": unexpected})
    rule = payload.get("rule")
    if not isinstance(rule, str) or not rule.strip():
        raise _invalid("rule 必须是非空字符串")
    fields = payload.get("fields")
    if not isinstance(fields, dict):
        raise _invalid("fields 必须是对象")
    args = {"rule": rule, "fields": fields}
    replace_id = payload.get("replace_id")
    if replace_id is not None:
        if not isinstance(replace_id, str) or not replace_id:
            raise _invalid("replace_id 必须是非空字符串")
        args["replace_id"] = replace_id
    expected_revision = payload.get("expected_revision")
    if expected_revision is not None:
        if type(expected_revision) is not int or expected_revision < 1:
            raise _invalid("expected_revision 必须是正整数")
        args["expected_revision"] = expected_revision
    return rule, args


def _requirements_from_operation(translated):
    entry = translated.get("entry")
    if not isinstance(entry, dict):
        entry = translated.get("replacement")
    if not isinstance(entry, dict):
        raise _invalid("任务翻译结果缺少记录内容")
    domain = entry.get("domain")
    if not isinstance(domain, dict):
        raise _invalid("任务业务字段必须是对象")
    record = {"domain": domain}
    for key in ("record_type", "status"):
        if key in entry:
            record[key] = entry[key]
    return domain, task_requirements.requirements_from_record(record)


def _effective_dispatch_mode(requirements, domain, rule_spec):
    mode = requirements.get("dispatch_mode") or task_requirements.DEFAULT_DISPATCH_MODE
    rule_mode = rule_spec.get("dispatch_mode")
    if rule_mode in task_requirements.DISPATCH_MODES and "dispatch_mode" not in domain:
        mode = rule_mode
    return mode


async def dispatch_research_task(node, payload, *, operation_id) -> dict:
    """Create one task through its configured delegation rule.

    ``operation_id`` is the idempotency key: reusing it with the same payload
    returns the original state receipt, while a different request conflicts.
    """
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise _invalid("operation_id 必须是非空字符串")

    rule, delegate_args = _payload_args(payload)
    task_spec = task_state.spec(node.config)
    if task_spec is not None and rule in (task_spec.get("types") or {}):
        type_def = task_spec["types"][rule]
        tool, translated = task_tools.delegate(node.config, delegate_args)
        receipt = await node.state.call(
            tool, translated, node.operator(), operation_id=operation_id
        )
        status = receipt.get("status")
        if status == "rejected":
            error = receipt.get("error") or {}
            raise ResearchError(
                error.get("code") or "task_dispatch_rejected",
                error.get("message") or "任务派发被拒绝",
                error.get("details"),
            )
        reconcile_requested = False
        reconcile_error = None
        if status == "committed" and getattr(node.state, "ready", False):
            runtime = getattr(node, "runtime", None)
            reconcile = getattr(runtime, "reconcile", None) if runtime is not None else None
            if callable(reconcile):
                reconcile_requested = True
                try:
                    await reconcile(include_history=False)
                except Exception as exc:
                    reconcile_error = (
                        exc.to_dict()
                        if isinstance(exc, ResearchError)
                        else {"code": "reconcile_failed", "message": str(exc)[:300]}
                    )
        result = {
            "status": status,
            "operation_id": operation_id,
            "receipt": receipt,
            "result": receipt.get("result"),
            "dispatch": {"mode": type_def.get("dispatch")},
            "reconcile_requested": reconcile_requested,
        }
        if reconcile_error is not None:
            result["reconcile_error"] = reconcile_error
        return result
    rule_spec = node.config.triggers.get(rule)
    if rule_spec is None:
        raise ResearchError("task_rule", "此规则不能直接提交新任务", {"rule": rule})
    if "result" in rule_spec:
        raise ResearchError(
            "review_rule_not_dispatchable",
            "审核交接不能由 Coordinator 直接派发",
            {"rule": rule},
        )
    eligible = task_tools.delegate_rule(node.config, rule)
    if eligible is None:
        raise ResearchError("task_rule", "此规则不能直接提交新任务", {"rule": rule})

    tool, translated = task_tools.delegate(node.config, delegate_args)
    domain, requirements = _requirements_from_operation(translated)

    mode = _effective_dispatch_mode(requirements, domain, rule_spec)
    allowed_roles = set(rule_spec["roles"].keys())
    matched = task_requirements.matched_group_ids(
        node.config,
        requirements,
        allowed_roles=allowed_roles,
        dispatch_mode=mode,
    )
    if not matched:
        details = {
            "requirements": requirements,
            "allowed_roles": sorted(allowed_roles),
            "dispatch_mode": mode,
        }
        if mode == "passive_claim":
            details["reason"] = "claim_not_enabled"
        raise ResearchError(
            "no_eligible_instance",
            "当前没有满足资格条件的实例组",
            details,
        )

    receipt = await node.state.call(
        tool, translated, node.operator(), operation_id=operation_id
    )
    status = receipt.get("status")
    if status == "rejected":
        error = receipt.get("error") or {}
        raise ResearchError(
            error.get("code") or "task_dispatch_rejected",
            error.get("message") or "任务派发被拒绝",
            error.get("details"),
        )

    reconcile_requested = False
    reconcile_error = None
    if status == "committed" and getattr(node.state, "ready", False):
        runtime = getattr(node, "runtime", None)
        reconcile = getattr(runtime, "reconcile", None) if runtime is not None else None
        if callable(reconcile):
            reconcile_requested = True
            try:
                await reconcile(include_history=False)
            except Exception as exc:  # The committed task must not be rolled back.
                if isinstance(exc, ResearchError):
                    reconcile_error = exc.to_dict()
                else:
                    reconcile_error = {
                        "code": "reconcile_failed",
                        "message": str(exc)[:300],
                    }

    dispatch = {"mode": mode}
    if mode == "passive_claim":
        dispatch["note"] = (
            "任务以 passive_claim 方式进入任务池，本次派发不自动创建执行；"
            "由启用 claimable 且显式提供 task.available / task.claim 的合格实例主动认领。"
        )
    result = {
        "status": status,
        "operation_id": operation_id,
        "receipt": receipt,
        "result": receipt.get("result"),
        "requirements": requirements,
        "eligible_groups": matched,
        "dispatch": dispatch,
        "reconcile_requested": reconcile_requested,
    }
    if reconcile_error is not None:
        result["reconcile_error"] = reconcile_error
    return result
