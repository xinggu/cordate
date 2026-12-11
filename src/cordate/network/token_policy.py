"""Material capabilities carried in the publisher's endpoint-bound node grants."""

from cordate.errors import ResearchError


def policy_for_roles(roles, config):
    if (not isinstance(roles, list) or not roles
            or any(not isinstance(role, str) or role not in config.characters for role in roles)
            or len(set(roles)) != len(roles)):
        raise ResearchError("invalid_token_policy", "请选择本智能体配置中的有效角色")
    materials = {}
    for role in roles:
        for action, grants in config.characters[role]["permissions"].items():
            for name, spec in grants.items():
                if action == "write" and not spec["actions"]:
                    continue
                materials.setdefault(name, {"read": False, "write": False})[action] = True
    return {"roles": list(roles), "materials": materials}


def validate_policy(policy, config):
    if not isinstance(policy, dict) or "roles" not in policy or set(policy) - {"roles", "materials"}:
        raise ResearchError("invalid_token_policy", "请指定允许执行的角色")
    derived = policy_for_roles(policy["roles"], config)
    if "materials" not in policy:
        return derived
    # An explicit limit from an older client may only narrow the role grants.
    if not isinstance(policy["materials"], dict):
        raise ResearchError("invalid_token_policy", "材料权限应按材料名设置")
    materials = {}
    for name, grants in policy["materials"].items():
        if (name not in config.states or not isinstance(grants, dict) or set(grants) - {"read", "write", "propose"}
                or any(type(flag) is not bool for flag in grants.values())):
            raise ResearchError("invalid_token_policy", "材料权限仅接受已定义的材料和布尔型 read、write、propose")
        if grants.get("propose") and not config.states[name].get("proposal"):
            raise ResearchError("invalid_token_policy", "该材料未启用提案")
        if any(flag and not derived["materials"].get(name, {}).get(action) for action, flag in grants.items()):
            raise ResearchError("invalid_token_policy", "材料权限超出所选角色的授权范围")
        materials[name] = {"read": grants.get("read", False), "write": grants.get("write", False)}
        if grants.get("propose"):
            materials[name]["propose"] = True
    return {"roles": derived["roles"], "materials": materials}
