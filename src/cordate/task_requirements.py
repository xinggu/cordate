"""Task eligibility and dispatch metadata shared by projections and runtime.

The model never supplies trusted capability evidence.  Capabilities come from
operator-controlled configuration on a character and/or an instance group;
the helper functions here only compare those declared values with task fields.
"""
from __future__ import annotations

from .config.loader import CLAIM_TOOLS
from .errors import ResearchError


DISPATCH_MODES = ("active_trigger", "passive_claim")
DEFAULT_DISPATCH_MODE = "active_trigger"
REQUIREMENT_FIELDS = (
    "required_capabilities",
    "allowed_roles",
    "allowed_models",
    "allowed_executors",
    "dispatch_mode",
    "max_claims",
)


def _text_list(value, field):
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ResearchError(
            "invalid_task_requirements",
            f"{field} must be a list of nonempty strings",
            {"field": field},
        )
    return list(dict.fromkeys(item.strip() for item in value))


def requirements_from_record(record):
    """Extract normalized task eligibility fields from a state record.

    Missing fields keep their permissive defaults so existing templates work
    unchanged.  Present but malformed values fail closed instead of silently
    widening eligibility.
    """
    domain = record.get("domain") if isinstance(record, dict) else None
    if not isinstance(domain, dict):
        domain = {}
    requirements = {}
    for field in ("required_capabilities", "allowed_roles", "allowed_models", "allowed_executors"):
        requirements[field] = _text_list(domain.get(field), field)
    mode = domain.get("dispatch_mode", DEFAULT_DISPATCH_MODE)
    if mode is None:
        mode = DEFAULT_DISPATCH_MODE
    if mode not in DISPATCH_MODES:
        raise ResearchError(
            "invalid_task_requirements",
            "dispatch_mode must be active_trigger or passive_claim",
            {"field": "dispatch_mode"},
        )
    requirements["dispatch_mode"] = mode
    max_claims = domain.get("max_claims")
    if max_claims is not None and (
        isinstance(max_claims, bool)
        or not isinstance(max_claims, int)
        or max_claims < 0
    ):
        raise ResearchError(
            "invalid_task_requirements",
            "max_claims must be a nonnegative integer",
            {"field": "max_claims"},
        )
    requirements["max_claims"] = max_claims
    return requirements


def has_restrictions(requirements):
    """Return whether a task narrows eligible groups beyond the trigger roles."""
    return bool(
        requirements.get("required_capabilities")
        or requirements.get("allowed_roles")
        or requirements.get("allowed_models")
        or requirements.get("allowed_executors")
    )


def effective_capabilities(config, group_id):
    """Return operator-declared capabilities for one deployed instance group.

    A group's explicit list replaces the character's default list.  The loader
    enforces that a group cannot add labels absent from a character upper bound.
    """
    group = config.groups.get(group_id)
    if group is None:
        return []
    role = config.characters.get(group["character"], {})
    values = group["capabilities"] if "capabilities" in group else role.get("capabilities", ())
    return list(dict.fromkeys(str(value) for value in values if isinstance(value, str) and value))


def claimable_group(group):
    """Whether instances in this local group may claim pooled tasks.

    Resident ``count`` groups are claimable by default; transient
    ``max_concurrent`` groups are not.  An explicit boolean ``claimable``
    overrides either default so deployments can opt groups in or out.
    """
    if not isinstance(group, dict):
        return False
    if "claimable" in group:
        return group["claimable"] is True
    return "count" in group


def group_claimable(config, group_id):
    groups = getattr(config, "groups", None)
    group = groups.get(group_id) if isinstance(groups, dict) else None
    return claimable_group(group)


def claim_tools_selected(resolved):
    """Whether an unbound round exposes both passive-claim tools.

    ``tools: all`` never enables the claim tools; at least one explicit tools
    selection must include them, and every explicit layer must retain them.
    """
    if not isinstance(resolved, dict):
        return False
    selections = resolved.get("tools_selections") or ["all"]
    allowed = set(CLAIM_TOOLS)
    explicit = set()
    for selection in selections:
        if selection == "all":
            continue
        if not isinstance(selection, (list, tuple)):
            return False
        values = set(selection)
        allowed &= values
        explicit |= values & CLAIM_TOOLS
    return CLAIM_TOOLS <= allowed and CLAIM_TOOLS <= explicit


def _executor_names(config, executor):
    names = set()
    if isinstance(executor, str) and executor:
        names.add(executor)
        binding = config.raw.get("executors", {}).get(executor)
        if isinstance(binding, dict) and isinstance(binding.get("kind"), str):
            names.add(binding["kind"])
    if config.deployment.get("execution_source") == "host":
        names.add("host")
    return names


def group_eligibility(config, group_id, requirements, *, resolved=None):
    """Evaluate one configured group against normalized task requirements."""
    group = config.groups.get(group_id)
    if group is None:
        return {
            "group_id": group_id,
            "matched": False,
            "reasons": [{"code": "group_missing", "params": {"group": group_id}}],
        }
    resolved = resolved if resolved is not None else config.resolve(group_id)
    role_id = resolved["character"]
    reasons = []
    allowed_roles = requirements.get("allowed_roles") or []
    if allowed_roles and role_id not in allowed_roles:
        reasons.append({"code": "role_not_allowed", "params": {"role": role_id}})
    capabilities = effective_capabilities(config, group_id)
    missing = sorted(set(requirements.get("required_capabilities") or ()) - set(capabilities))
    if missing:
        reasons.append({"code": "missing_capabilities", "params": {"capabilities": missing}})
    model = resolved.get("model")
    allowed_models = requirements.get("allowed_models") or []
    if allowed_models and model not in allowed_models:
        reasons.append({"code": "model_not_allowed", "params": {"model": model}})
    allowed_executors = requirements.get("allowed_executors") or []
    executors = _executor_names(config, resolved.get("executor"))
    if allowed_executors and not executors.intersection(allowed_executors):
        reasons.append({"code": "executor_not_allowed", "params": {"executor": resolved.get("executor")}})
    return {
        "group_id": group_id,
        "role_id": role_id,
        "model": model,
        "executor": resolved.get("executor"),
        "capabilities": capabilities,
        "matched": not reasons,
        "reasons": reasons,
    }


def event_group_eligibility(config, group_id, event, requirements, *, resolved=None):
    """Intersect task role restrictions with the event's own trigger-role slots."""
    effective = dict(requirements)
    allowed = effective.get("allowed_roles") or []
    if allowed:
        effective["allowed_roles"] = sorted(
            set(allowed).intersection((event or {}).get("roles", {}))
        )
        if not effective["allowed_roles"]:
            role_id = (resolved or {}).get("character")
            if role_id is None:
                group = config.groups.get(group_id)
                role_id = group.get("character") if group else None
            return {
                "group_id": group_id,
                "role_id": role_id,
                "matched": False,
                "reasons": [
                    {"code": "role_not_allowed", "params": {"role": role_id}}
                ],
            }
    return group_eligibility(config, group_id, effective, resolved=resolved)


def matched_group_ids(config, requirements, *, allowed_roles=None, dispatch_mode=None):
    """Return group ids matching the task and an optional trigger-role bound.

    Passive-claim tasks can only be served by groups that are claimable under
    the local group policy (resident ``count`` groups by default; any group
    with an explicit ``claimable: true`` override).
    """
    roles = set(allowed_roles or ())
    mode = dispatch_mode or requirements.get("dispatch_mode") or DEFAULT_DISPATCH_MODE
    passive_claim = mode == "passive_claim"
    effective = dict(requirements)
    if roles:
        effective["allowed_roles"] = sorted(
            roles.intersection(requirements.get("allowed_roles") or roles)
        )
        if not effective["allowed_roles"]:
            return []
    matches = []
    for group_id, group in config.groups.items():
        if roles and group.get("character") not in roles:
            continue
        if passive_claim and not claimable_group(group):
            continue
        if group_eligibility(config, group_id, effective)["matched"]:
            matches.append(group_id)
    return matches
