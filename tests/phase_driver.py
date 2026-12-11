"""Perform the explicit project-stage handoffs for controlled scientific/worker fixtures."""

from collections import deque


async def enter(node, *, role=None, phase=None, actor=None):
    goal = node.config.project.get("completion", {}).get("goal")
    if not goal:
        return
    await node.state.initialize_goal()
    current = node.state.goal_phase()["status"]
    if current == "complete":
        return
    schema = node.config.states[goal]
    queue = deque([(current, [])])
    seen = {current}
    while queue:
        stage, path = queue.popleft()
        if stage == phase or (
            role is not None and role in schema["phase_roles"].get(stage, [])
        ):
            for before, after in path:
                result = await node.state.call(
                    "set_status",
                    {
                        "material": goal,
                        "id": "project_goal",
                        "status": after,
                        "expected_status": before,
                    },
                    actor or node.operator(),
                )
                assert result["status"] == "committed", result
            return
        for edge in schema["status_transitions"]:
            after = edge["to"]
            if stage in edge["from"] and after != "complete" and after not in seen:
                seen.add(after)
                queue.append((after, [*path, (stage, after)]))
    raise AssertionError(f"No working stage for {role or phase}")


async def final_review(node):
    schema = node.config.states[node.state.goal_material]
    end = next(t for t in schema["status_transitions"] if t["to"] == "complete")
    await enter(node, phase=end["from"][0])


def verify_archived_goal(node):
    """The visible terminal goal must cite the actual receipt from the same committed action."""
    rule = node.config.project["completion"]
    goal = node.store.get_record(rule["goal"], "project_goal")
    assert goal["status"] == "complete", goal
    refs = goal["status_note"]["evidence_refs"]
    assert refs[0]["material"] == rule["material"], refs
    last = refs[-1]
    assert last["material"] == rule.get("receipt", rule)["material"], last
    original = node.store.get_record(last["material"], last["id"])
    assert original["_status_writer"] == goal["_status_writer"]
    assert goal["_status_writer"]["role_id"] in rule["writer_roles"]
