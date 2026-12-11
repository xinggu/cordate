"""Resume a flow on the confirmed handoff produced by its own previous round."""

from cordate.config.loader import business_path, feedback_test
from cordate.util import get_path
from cordate.errors import ResearchError
from cordate.state.triggers import rule_enabled, source_key


def target(config, instance, step):
    if not step:
        return None
    steps = config.flows[instance["flow_id"]]["steps"]
    index = instance["step_index"]
    if "wait_for" not in step:
        index += 1
    if index >= len(steps) or "wait_for" not in steps[index]:
        return None
    step = steps[index]
    rule = step["wait_for"]["trigger"]
    result = {"flow": instance["flow_id"], "step": step["id"], "trigger": rule,
              "material": config.triggers[rule]["material"]}
    if "join" in step["wait_for"]:
        result["join"] = step["wait_for"]["join"]
    if step["wait_for"].get("required"):
        result["required"] = True
    return result


def decision(event, wait):
    """Evaluate seats in result-commit order, independently of worker exit."""
    join = wait["join"]
    outcomes = {status: branch for branch in ("repeat_on", "finish_on") for status in wait.get(branch, ())}
    votes = sorted((vote for vote in event.get("results", {}).values() if vote["status"] in outcomes),
                   key=lambda vote: vote["order"])
    if isinstance(join, (list, tuple)):
        if not set(join) <= event["roles"].keys():
            return None
        total = sum(event["roles"][role] for role in join)
        votes = [vote for vote in votes if vote["role"] in join]
        if len(votes) != total:
            return None
        preferred = next((vote for vote in votes if outcomes[vote["status"]] == "repeat_on"), votes[0])
        status = preferred["status"]
        return status, outcomes[status], votes
    threshold = 1 if join == "first" else sum(event["roles"].values()) // 2 + 1
    results = {}
    for entry in votes:
        status = entry["status"]
        matching = results.setdefault(status, [])
        matching.append(entry)
        if len(matching) >= threshold:
            return status, outcomes[status], matching
    return None


def projected_results(runtime, principal, ref, votes):
    state = runtime.state
    acl = state._guard(principal)
    record = state.store.get_record(ref["material"], ref["id"], "shared")
    results = []
    for vote in votes:
        note = {"author": {"role_id": vote["role"]},
                **{key: vote[key] for key in ("reason", "evidence_refs") if key in vote}}
        visible = acl.read(ref["material"], {**record, "status_note": note})
        visible_note = visible.get("status_note", {})
        projected = {"status": vote["status"]}
        if role := visible_note.get("author", {}).get("role_id"):
            projected["role"] = role
        projected.update({key: visible_note[key] for key in ("reason", "evidence_refs") if key in visible_note})
        results.append(projected)
    return results


def confirmed_feedback(runtime, principal, control, event, selection):
    ref = event["source"]
    source = source_key(event["trigger_id"], ref["material"], ref["id"])
    with runtime.state.store.lock:
        if (control["trigger_sources"].get(source) != event["id"] or
                runtime.state.store.record_revision(ref["material"], ref["id"], "shared") != event["source_revision"]):
            return None
        status, branch, votes = selection
        supporting = projected_results(runtime, principal, ref, votes)
    return {"event_id": event["id"], "record": ref, "status": status, "branch": branch, "results": supporting}


async def ready(runtime, instance, resolved, step):
    binding = instance.get("feedback_wait")
    if not binding or not step or not step.get("wait_for") or binding["target"] != target(runtime.config, instance, step):
        return None
    wait = step["wait_for"]
    control = runtime.state._control()
    events = control["trigger_events"]
    principal = runtime._principal(instance, resolved)
    for event_id in binding["events"]:
        event = events.get(event_id)
        if not rule_enabled(runtime.config, event, allow_resolved=True):
            continue
        independent = "join" in wait
        selection = decision(event, wait) if independent else None
        if independent and selection is None:
            continue
        if not independent and len(event["closed"]) != sum(event["roles"].values()):
            continue
        ref = event["source"]
        bound = instance.get("task_ref") if instance.get("trigger") else None
        if bound and bound["material"] == ref["material"] and bound != ref:
            continue
        conditions = [(branch, feedback_test(value)) for branch in ("repeat_on", "finish_on") for value in wait.get(branch, ())]
        schema = runtime.config.states[ref["material"]]
        paths = list(dict.fromkeys(["id", "record_state", *(business_path(schema, key) for _, (key, _) in conditions)]))
        try:
            response = await runtime.state.call("state.get", {**ref, "fields": paths}, principal)
        except ResearchError as exc:
            if exc.code not in {"not_found_or_not_visible", "permission_denied", "role_revoked"}:
                raise
            continue
        record = response.get("record", {})
        if record.get("record_state") == "void" and event["source_state"] != "void":
            continue
        if independent:
            if result := confirmed_feedback(runtime, principal, control, event, selection):
                return result
            continue
        rule = runtime.config.triggers[event["trigger_id"]]
        if "result" in rule and event["trigger_id"] not in runtime.config.task_result_rules:
            resolution = event.get("resolution")
            if (not resolution or record.get("status") != resolution["status"]
                    or runtime.state.store.record_revision(ref["material"], ref["id"], "shared") != resolution["revision"]):
                continue
        for branch, (key, status) in conditions:
            if get_path(record, business_path(schema, key)) == status:
                answer = {"event_id": event_id, "record": ref, "status": status, "branch": branch}
                if branch == "repeat_on" and rule.get("result") == "review":
                    answer["resubmit_proposal_with"] = event["trigger_id"]
                return answer
        if event.get("results") and all(isinstance(value, str) for branch in ("repeat_on", "finish_on")
                                        for value in wait.get(branch, ())):
            selected = decision(event, {**wait, "join": list(event["roles"])})
            if selected and (result := confirmed_feedback(runtime, principal, control, event, selected)):
                return result
    return None


def advance(instance, execution, events):
    """Apply to the instance saved in the same transaction as confirmed execution exit."""
    destination = execution["feedback_target"]
    handled = execution["spec"].get("feedback")
    binding = instance.get("feedback_wait") or {"target": destination, "events": []}
    completed = execution["finish_report"].get("reason", "completed") == "completed"
    if handled and not events and (not completed or handled["branch"] == "repeat_on"):
        instance["feedback_error"] = "本轮未确认下一次提交或成功交接，请检查后重试本步"
        return
    if not handled and not events and (not completed or destination.get("required")):
        instance["feedback_error"] = ("提交步骤尚未确认交接，请检查后重试本步" if completed
                                      else "提交步骤未正常结束，请检查后重试本步")
        return
    if handled:
        binding["events"].remove(handled["event_id"])
    else:
        instance["step_index"] += 1
    binding["events"] = list(dict.fromkeys([*binding["events"], *events]))
    if binding["events"]:
        instance["feedback_wait"] = binding
    else:
        instance.pop("feedback_wait", None)
        instance["step_index"] += 1
