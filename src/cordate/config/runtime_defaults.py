"""Portable scheme defaults and local changes to the authored deployment document."""

from ..errors import ResearchError

RUNTIME_HINT = "可在科研工作台网页的「运行设置 → 模型与实例」调整，也可在加载科研工作台插件的会话中直接说明要改的设置。"
PORTABLE_EXECUTORS = {"codex", "claude", "deepseek_harness", "pi"}
PLUGIN_MODELS = {"codex": "gpt-6.2-astra", "claude": "claude-fable-5-2"}


def plugin_model_route(bindings, selected, client):
    """Keep a compatible template binding, or use the creating client's native CLI."""
    if bindings.get(selected, {}).get("kind") in ("pi", client):
        return selected
    if selected is None:
        for key, binding in bindings.items():
            if binding.get("kind") == "pi":
                return key
    for key, binding in bindings.items():
        if binding.get("kind") == client:
            return key
    key = client
    while key in bindings:
        key = "plugin_" + key
    bindings[key] = {"kind": client}
    if client == "codex":
        bindings[key]["options"] = {"protocol": "app_server"}
    return key


def runtime_summary(agent, *, include_groups=True):
    dep = agent["deployment"]
    defaults = dep.get("defaults", {})
    bindings = agent.get("executors", {})
    executor = defaults.get("executor") or (next(iter(bindings)) if len(bindings) == 1 else None)
    summary = {
        "executor": "host" if dep.get("execution_source") == "host" else executor,
        "model": None if defaults.get("model") == "YOUR_MODEL_ID" else defaults.get("model"),
        "reasoning_effort": defaults.get("reasoning_effort"),
        "hint": RUNTIME_HINT,
    }
    if include_groups:
        summary["groups"] = {
            key: {k: group[k] for k in ("count", "max_concurrent", "reasoning_effort") if k in group}
            for key, group in dep.get("instance_groups", {}).items()
        }
    return summary


def bind_reserved_model(agent, model):
    reserved = []
    if model and model != "YOUR_MODEL_ID":
        policies = agent.get("model_policies", {})
        if not isinstance(policies, dict):
            raise ResearchError("invalid_profile", "模型准入政策须为映射")
        for key, policy in policies.items():
            if not isinstance(policy, dict) or not isinstance(policy.get("allowed_model_ids"), list):
                raise ResearchError("invalid_profile", "模型准入政策须包含允许的型号列表", {"policy":key})
            ids = policy["allowed_model_ids"]
            if "YOUR_MODEL_ID" in ids and model not in ids:
                reserved.append(key)
                policy["allowed_model_ids"] = list(dict.fromkeys(
                    model if item == "YOUR_MODEL_ID" else item for item in ids))
    return reserved


def portable_binding(spec):
    kind = spec.get("kind")
    if not isinstance(kind, str) or kind not in PORTABLE_EXECUTORS:
        return None
    options = spec.get("options", {})
    if not isinstance(options, dict):
        raise ResearchError("invalid_profile", "执行端的 options 须为映射")
    binding = {"kind": kind}
    if kind == "codex" and options.get("protocol"):
        binding["options"] = {"protocol": options["protocol"]}
    return binding


def keep_portable_defaults(agent):
    # Carry the chosen built-in adapter, never its local command, environment or credentials.
    dep = agent["deployment"]
    defaults = dep.pop("defaults", {})
    bindings = agent.pop("executors", {})
    if not isinstance(defaults, dict) or not isinstance(bindings, dict) or not all(isinstance(b,dict) for b in bindings.values()):
        raise ResearchError("invalid_profile", "方案运行默认值或执行端格式无效")
    selected = defaults.get("executor") or (next(iter(bindings)) if len(bindings) == 1 else None)
    if selected is not None and not isinstance(selected, str):
        raise ResearchError("invalid_profile", "默认执行端须填写绑定标识")
    spec = bindings.get(selected, {})
    defaults = {key:defaults[key] for key in ("model", "reasoning_effort") if key in defaults}
    if defaults.get("model") == "YOUR_MODEL_ID":
        defaults.pop("model")
    binding = portable_binding(spec)
    if binding:
        agent["executors"] = {selected:binding}
        defaults["executor"] = selected
    if defaults:
        dep["defaults"] = defaults
    if dep.get("execution_source") != "host":
        dep.pop("execution_source", None)
    bind_reserved_model(agent, defaults.get("model"))


def keep_restricted_models(agent, roles, flows, previous, requested):
    """Keep a local group override only where a step inheriting the new default would be rejected."""
    retained = {}
    for key, group in agent["deployment"]["instance_groups"].items():
        role = roles[group["character"]]
        policy = agent.get("model_policies", {}).get(role.get("model_policy"))
        if not policy or requested in policy["allowed_model_ids"]:
            continue
        execution = {**role.get("execution", {}), **group.get("execution", {})}
        mode = group.get("execution", {}).get("mode") or (
            "flow" if group.get("execution", {}).get("flow") else execution.get("mode"))
        if mode == "flow" and all(s.get("model") for s in flows[execution["flow"]]["steps"]):
            continue
        model = group.get("model", role.get("model", previous))
        if "model" not in group and "model" not in role:
            group["model"] = model
        retained[key] = {"model":model, "policy":role["model_policy"],
                         "allowed_model_ids":policy["allowed_model_ids"]}
    return retained


def change_runtime(raw, changes, *, bind_reserved=True):
    allowed = {"executor", "model", "reasoning_effort", "capacities"}
    if not isinstance(changes, dict) or changes.keys() - allowed:
        raise ResearchError("invalid_runtime", "可修改 executor、model、reasoning_effort 和 capacities")
    dep = raw["deployment"]
    defaults = dict(dep.get("defaults", {}))
    for key in ("model", "reasoning_effort", "executor"):
        if key not in changes:
            continue
        value = changes[key]
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ResearchError("invalid_runtime", f"{key} 请填非空文本，或用 null 恢复默认")
        if key == "executor":
            if value == "host":
                dep["execution_source"] = "host"
                continue
            dep.pop("execution_source", None)
            if value and value not in raw.get("executors", {}):
                kind = "deepseek_harness" if value == "deepseek" else value
                if kind not in PORTABLE_EXECUTORS:
                    raise ResearchError("unknown_executor", "请选择已有绑定、codex、claude、pi、deepseek 或 host")
                raw.setdefault("executors", {})[value] = ({"kind":kind,"options":{"protocol":"app_server"}}
                                                         if kind=="codex" else {"kind":kind})
        if value is None:
            defaults.pop(key, None)
        else:
            defaults[key] = value.strip()
    if defaults:
        dep["defaults"] = defaults
    else:
        dep.pop("defaults", None)
    capacities = changes.get("capacities", {})
    if not isinstance(capacities, dict):
        raise ResearchError("invalid_runtime", "capacities 应按实例组标识填写数量")
    for key,value in capacities.items():
        group = dep.get("instance_groups", {}).get(key)
        if group is None:
            raise ResearchError("invalid_runtime", "请选择已有实例组", {"group":key})
        quantity = "count" if "count" in group else "max_concurrent"
        if not (quantity == "max_concurrent" and value is None) and (type(value) is not int or value < 0):
            raise ResearchError("invalid_runtime", "数量须为非负整数，触发并发也可用 null 表示不限", {"group":key})
        group[quantity] = value
    return bind_reserved_model(raw, defaults["model"]) if bind_reserved and changes.get("model") else []
