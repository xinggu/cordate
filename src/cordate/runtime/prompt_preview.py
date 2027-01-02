"""Assemble configuration-time prompts without loading project content or executing scheme code."""
from contextlib import closing, contextmanager
from dataclasses import replace
import json
from pathlib import Path
import tempfile

from cordate.config.loader import feedback_test, handoff_outcomes
from cordate.models import Principal
from cordate.state import SQLiteStore, StateService
from cordate.state.workflow import contract_summary as workflow_contract_summary
from cordate.tools import ToolRegistry
from .session_prompt import execution_input_sections, instruction_layout, project_goal_instructions, research_language_instruction, session_sections, trigger_input_text


def _preview_groups(config):
    deployed = set()
    for group, settings in config.groups.items():
        deployed.add(settings["character"])
        yield config, group, settings
    for role in sorted(set(config.characters) - deployed):
        # Resolve an undeployed role's own defaults through the same config resolver.
        # This temporary view does not add a group to the authored configuration.
        key = "preview"
        group = {"character": role}
        deployment = {**config.deployment, "instance_groups": {key: group}}
        yield replace(config, raw={**config.raw, "deployment": deployment}), key, group


def _selected_input(config, group, resolved):
    previous = resolved.get("input_from_step")
    if not previous:
        return None
    if resolved.get("state_input") == "selected_material_only":
        return {"target_ref": "〈前序目标引用〉", "selected_input": "〈前序所选输入〉", "records": ["〈所选记录编号〉"]}
    source = config.resolve(group, previous)
    previous_reads = [v.get("read", {}) for v in source["permissions_layers"]]
    current_reads = [v.get("read", {}) for v in resolved["permissions_layers"]]
    if previous_reads != current_reads or source.get("state_input") == "selected_material_only":
        return {"from_step": previous, "input_error": "两步的读取范围不同，本轮无法读取前一步的输出。"}
    return {"from_step": previous, "previous_output": "〈前序步骤输出〉"}


def _feedback_options(config, step):
    wait = (step or {}).get("wait_for")
    if not wait:
        return [None]
    rule = config.triggers[wait["trigger"]]
    source = rule["material"]
    return [{"record": {"material": source, "id": "〈反馈任务编号〉"}, "status": feedback_test(value)[1],
             **({"resubmit_proposal_with": wait["trigger"]} if key == "repeat_on" and rule.get("result") == "review" else {})}
            for key in ("repeat_on", "finish_on") for value in wait.get(key, ())]


def _standalone_step(config, flow, step):
    """An unbound flow has no effective role, group, or role permissions yet."""
    parts = ["## 项目目标状态\n\n" + project_goal_instructions()]
    if step.get("prompt"):
        parts.append("## 步骤要求\n\n" + config.read_text(step["prompt"]))
    protocols = step.get("instruction_assets", ())
    parts.extend(config.prompt_parts({}, protocols).values())
    if language := research_language_instruction(config):
        parts.append("## 科研产出语言\n\n" + language)
    required = [p for p in step.get("required_assets", ()) if p not in protocols]
    return {"role": None, "group": None, "flow": flow, "step": step["id"], "session": step["session"],
            "system_prompt": "\n\n".join(parts), "prompt": "\n\n".join(config.prompt_parts({}, required).values()),
            "tools": [], "unbound": True, "after_feedback": bool(step.get("wait_for"))}


@contextmanager
def _preview_state(config):
    with tempfile.TemporaryDirectory() as tmp, closing(SQLiteStore(Path(tmp) / "preview.db")) as store:
        state = StateService(config, store)
        yield state, ToolRegistry(config, state, store)


def _contexts(config, role_id=None, flow_id=None, step_id=None):
    for view, group, settings in _preview_groups(config):
        role = settings["character"]
        if role_id is not None and role != role_id:
            continue
        flow = view.resolve(group).get("flow_id")
        if flow_id is not None and flow != flow_id:
            continue
        for step in view.flows[flow]["steps"] if flow else [None]:
            if step_id is None or step and step["id"] == step_id:
                yield view, group, settings, flow, step


def _render(view, group, settings, step, state, registry, hint, *, rule=None, known_context=False):
    resolved = view.resolve(group, step)
    if "count" in settings and resolved.get("state_input") != "selected_material_only":
        resolved["workspace_scope"] = "〈当前读取范围〉"
    descriptors = registry.configured_descriptors(resolved)
    role = settings["character"]
    master = view.project.get("master_node_id") if view.characters[role].get("placement") == "master_only" else None
    principal = Principal(view.project_id, master or view.node_id, role, "〈实例编号〉",
                          permission_layers=tuple(resolved["permissions_layers"]))
    bound = {"material": rule["material"], "id": "〈任务编号〉"} if rule else None
    event = {"source_state": rule.get("where", {}).get("record_state", "active")} if rule else None
    instance = {"task_ref": bound, "trigger": {"event_id": "〈触发编号〉"}} if rule else {}
    render, data, _ = session_sections(view, state, None, resolved, {d["id"] for d in descriptors}, principal,
                                       instance, {}, configuration_preview=not known_context or bool(rule),
                                       directory_hint=hint, preview_event=event)
    return render(), data, descriptors, resolved, bound


def _scheme_context(config):
    config = replace(config, problem="〈本次课题的题面，创建课题后填入〉")
    return config, (Path("〈科研项目根目录〉"), config.raw.get("name") or "〈方案〉")


def configuration_previews(config, project=False):
    """Section-indexed documents used in the developer workbench."""
    config, hint = (config, None) if project else _scheme_context(config)
    rows = []
    with _preview_state(config) as (state, registry):
        for view, group, settings, flow, step in _contexts(config):
            parts, data, tools, resolved, _ = _render(view, group, settings, step, state, registry, hint)
            role, step_id = settings["character"], resolved["step_id"]
            actual_group = group if view is config else None
            label = (actual_group or role + "（未部署）") + (" / " + step_id if step_id else "")
            records = [{"title": "必读任务材料", "text": data}] if data else []
            rows.append({"name": "组装预览 / " + label, "label": label, "kind": "组装预览",
                         "role": role, "role_name": role, "group": actual_group, "step": step_id,
                         "selected_only": resolved.get("state_input") == "selected_material_only",
                         "sections": parts, "task_inputs": records, "configured_tools": [t["id"] for t in tools],
                         "editable": False, "uses": [*resolved["prompt_files"].values(), *resolved["required_assets"]],
                         "text": "\n\n".join(p["text"] for p in [*parts, *records])})
    return rows


def saved_prompt(config, *, role=None, flow=None, step_id=None, variant=None):
    """Index all matching contexts, but materialize only the selected full prompt."""
    config, hint = _scheme_context(config)
    options, selected = [], None
    for view, group, settings, flow_name, step in _contexts(config, role, flow, step_id):
        actor = settings["character"]
        triggers = [(k, r) for k, r in view.triggers.items() if actor in r["roles"]] if "count" not in settings else []
        for trigger_name, rule in triggers or [(None, None)]:
            for feedback in _feedback_options(view, step):
                properties = dict(role=actor, group=group if view is config else None, flow=flow_name,
                                  step=step["id"] if step else None, trigger=trigger_name,
                                  feedback=feedback["status"] if feedback else None)
                key = json.dumps(list(properties.values()), ensure_ascii=False, separators=(",", ":"))
                properties["key"] = key
                options.append(properties)
                if selected is None or key == variant:
                    selected = (view, group, settings, step, rule, feedback, properties)
    if selected is None:
        step = next(s for s in config.flows[flow]["steps"] if s["id"] == step_id)
        return {"variants": [], "item": _standalone_step(config, flow, step)}
    view, group, settings, step, rule, feedback, properties = selected
    with _preview_state(config) as (state, registry):
        parts, data, tools, resolved, bound = _render(view, group, settings, step, state, registry, hint,
                                                      rule=rule, known_context=True)
    inputs = execution_input_sections(data, None if rule else "〈实例编号〉", feedback=feedback,
                             selected=_selected_input(view, group, resolved))
    if rule:
        trigger = {"event_id": "〈触发编号〉", "trigger_id": properties["trigger"], "source": bound,
                   "trigger_revision": "〈触发版本〉", "current_revision": "〈读取版本〉", "index": "〈名额序号〉"}
        if outcomes := handoff_outcomes(view.states, rule):
            trigger["outcomes"] = outcomes
            if rule["result"] == "review":
                trigger["proposal_review"] = True
        if contract := workflow_contract_summary(view, properties["trigger"]):
            trigger["contract"] = contract
        if all(rule["material"] in layer.get("read", {}) for layer in resolved["permissions_layers"]):
            trigger["record"] = "〈任务编号〉"
        else:
            trigger["record_omitted"] = "The current flow step excludes source content."
        inputs.append({"title":"本次触发的任务", "source":None, "text":trigger_input_text(trigger, "〈实例编号〉")})
    prompt, input_layout = instruction_layout(inputs)
    system, layout = instruction_layout(parts)
    item = {**properties, "system_prompt": system, "instruction_layout": layout, "prompt": prompt, "input_layout":input_layout, "session": resolved["session"],
            "tools": tools, "after_feedback": bool(feedback), "selected_only": resolved.get("state_input") == "selected_material_only",
            "runtime_extensions": bool(view.deployment.get("extensions"))}
    return {"variants": options, "item": item}
