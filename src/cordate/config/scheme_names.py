"""Rename authored objects and their typed references in a reusable scheme, before publication."""
from copy import deepcopy
import json
import re
from pathlib import PurePosixPath
from cordate.errors import ResearchError
from .loader import _read_yaml, _simple_permissions, scheme_name, yaml_bytes


def _rename_keys(values, mapping):
    return {mapping.get(key, key): value for key, value in values.items()}


def _checked(renames, keys, path, *, file_names=False):
    if not isinstance(renames, dict) or not renames.keys() <= keys:
        raise ResearchError("invalid_profile", "改名引用了不存在的对象", {"path": path})
    if not renames:
        return {}
    for key, new in renames.items():
        target = f"{path}.{key}.identifier"
        scheme_name(new, target)
        if file_names and (len((new+".yaml").encode())>255 or PurePosixPath(new).name!=new):
            raise ResearchError("invalid_profile", "配置标识超过单个文件名可保存的长度", {"path": target})
    for key, new in renames.items():
        if any(other != key and renames.get(other, other).casefold() == new.casefold() for other in keys):
            raise ResearchError("name_conflict", "同一类对象的配置标识不能重复", {"path": f"{path}.{key}.identifier"})
    return {k:v for k,v in renames.items() if k != v}


def _value(owner, key, mapping):
    if key in owner:
        v = owner[key]
        if isinstance(v, list):
            owner[key] = [mapping.get(i, i) for i in v]
        elif isinstance(v, str):
            owner[key] = mapping.get(v, v)


def _conditions(where, materials, roles):
    if not isinstance(where, dict):
        return
    _value(where, "material", materials)
    _value(where, "author.role_id", roles)
    for alternative in where.get("any_of", ()):
        _conditions(alternative, materials, roles)


def _permission_keys(permission, materials, known):
    if _simple_permissions(permission, known):
        return _rename_keys(permission, materials)
    return {side: _rename_keys(grants, materials) for side, grants in permission.items()}


def rename_scheme(files, changes, *, preserve_labels=False):
    if not changes:
        return files
    kinds = ("states", "characters", "flows")
    if not isinstance(changes, dict) or changes.keys() - {*kinds, "steps"}:
        raise ResearchError("invalid_profile", "改名对象类型无效")
    objects = {kind: {} for kind in kinds}
    for path, contents in files.items():
        p = PurePosixPath(path)
        if len(p.parts)==2 and p.parts[0] in objects and p.suffix in (".yaml",".yml"):
            objects[p.parts[0]][p.stem] = (p, _read_yaml(contents, path))
    names = {k: _checked(changes.get(k,{}), objects[k].keys(), k, file_names=True) for k in kinds}
    mats, roles, flows = (names[k] for k in kinds)
    step_changes = changes.get("steps", {})
    if not isinstance(step_changes, dict) or step_changes.keys() - objects["flows"].keys():
        raise ResearchError("invalid_profile", "步骤改名引用了不存在的流程")
    steps = {f: _checked(m, {s['id'] for s in objects['flows'][f][1]['steps']}, f"flows.{f}.steps")
             for f, m in step_changes.items()}
    if not (any(names.values()) or any(steps.values())):
        return files
    fixed = next((old for old, new in mats.items() if "shared_files" in (old, new)), None)
    if fixed is not None:
        raise ResearchError("invalid_profile", "内置 shared_files 目录使用固定配置标识", {"path": f"states.{fixed}.identifier"})
    if "user_messages" in mats:
        mailbox = objects["states"]["user_messages"][1]
        if mailbox.get("kind") == "list" and mailbox.get("scope") == "node_private":
            raise ResearchError("invalid_profile", "本机私信须使用固定文件名 user_messages", {"path":"states.user_messages.identifier"})
    output = dict(files)
    known = objects['states']
    def access(o):
        for key in ("permissions","permission_limits"):
            if isinstance(o.get(key), dict):
                o[key] = _permission_keys(o[key], mats, known)
    def execution(o):
        _value(o.get("execution", {}), "flow", flows)
    def completion(o):
        _value(o, "material", mats)
        _value(o, "goal", mats)
        _value(o.get("receipt", {}), "material", mats)
        _value(o, "writer_roles", roles)
        _conditions(o.get("where"), mats, roles)
    def write(path, new_path, original, obj):
        if new_path != path or original != obj:
            output[new_path] = yaml_bytes(obj)

    agent = _read_yaml(files['agents.yaml'], 'agents.yaml')
    before = deepcopy(agent)
    for rule in agent.get('triggers', {}).values():
        _value(rule, 'material', mats)
        rule['roles'] = _rename_keys(rule['roles'], roles)
        _conditions(rule.get('where'), mats, roles)
    for group in agent['deployment']['instance_groups'].values():
        _value(group,'character',roles)
        access(group)
        execution(group)
    completion(agent.get('project', {}).get('completion', {}))
    write('agents.yaml','agents.yaml',before,agent)
    preset_path = 'characters/permission-limits.json'
    if preset_path in files and (roles or mats):
        presets = json.loads(files[preset_path])
        output[preset_path] = (json.dumps({roles.get(k,k):_permission_keys(v,mats,known) for k,v in presets.items()},
                                         ensure_ascii=False, indent=2)+'\n').encode()
    prompt_users = {o['prompt'] for o in (
        *agent['deployment']['instance_groups'].values(),
        *(role for _,role in objects['characters'].values()),
        *(step for _,flow in objects['flows'].values() for step in flow['steps']))
        if 'prompt' in o}
    for kind, items in objects.items():
        # Delete old keys together so exchanging two names is safe.
        for key in names[kind]:
            del output[str(items[key][0])]
        for key,(path,original) in items.items():
            obj = deepcopy(original)
            new = names[kind].get(key,key)
            if not preserve_labels and (key in names[kind] or obj.get('name') == key):
                obj.pop('name',None)
            if kind=='states':
                _value(obj,'folder',mats)
                for definition in obj.get('domain_fields',{}).values():
                    _conditions(definition.get('reference_where'), mats, roles)
                for condition in obj.get('status_requirements',{}).values():
                    _conditions(condition.get('evidence_where'), mats, roles)
                for phase, allowed in obj.get('phase_roles',{}).items():
                    obj['phase_roles'][phase] = [roles.get(r,r) for r in allowed]
            elif kind=='characters':
                completion(obj.get('task_completion',{}))
                execution(obj)
                access(obj)
                # The default prompt path previously followed the old role name.
                if key in roles and 'prompt' not in obj:
                    default = f'prompts/{key}.md'
                    dest_prompt = f'prompts/{new}.md'
                    if default in output and dest_prompt not in files and default not in prompt_users:
                        output[dest_prompt] = output.pop(default)
                    else:
                        obj['prompt'] = default
            else:
                mapping = steps.get(key,{})
                for step in obj['steps']:
                    old = step['id']
                    _value(step,'id',mapping)
                    if not preserve_labels and (old in mapping or step.get('name') == old):
                        step.pop('name',None)
                    _value(step,'input_from_step',mapping)
                    _value(step.get('session',{}),'step',mapping)
                    _value(step,'output_material',mats)
                    if isinstance(step.get('wait_for', {}).get('join'), list):
                        _value(step['wait_for'], 'join', roles)
                    access(step)
            dest = str(path.with_name(new+path.suffix))
            write(str(path),dest,original,obj)
    # Update unambiguous tool arguments in authored prompts, keeping quoted
    # scientific prose, tool implementation files and upstream assets intact.
    refs = {"material": mats, "role_id": roles, "character": roles, "flow": flows}
    arguments = re.compile(r"""(?P<prefix>["']?\b(?P<key>material|role_id|character|flow)["']?\s*[:=]\s*)(?P<q>["']?)(?P<value>[^\W_][\w.-]*)(?P=q)""")
    def argument(match):
        key, value, quote = match.group("key", "value", "q")
        return match["prefix"] + quote + refs[key].get(value, value) + quote
    destinations = {}
    for mapping in (mats,roles,flows,*steps.values()):
        for old,new in mapping.items():
            destinations.setdefault(old,set()).add(new)
    explicit = {old:next(iter(options)) for old,options in destinations.items() if len(options)==1}
    names_pattern = "|".join(re.escape(k) for k in sorted(explicit,key=len,reverse=True))
    # A marked name or an object following a read/write verb is a reference;
    # never replace a word globally in a scientific prompt.
    mentions = re.compile(r"(?P<lead>[「“`]|(?:读取|查询|写入|提交到|保存到|材料|角色|流程|步骤)\s*)"
                          + rf"(?P<name>{names_pattern})(?![A-Za-z0-9_./-])") if explicit else None
    for path, content in tuple(output.items()):
        if path.startswith("prompts/") and path.endswith(".md"):
            text = content.decode()
            # Both passes resolve from the source text, even when names are exchanged.
            if mentions:
                parts, start = [], 0
                for match in arguments.finditer(text):
                    parts.append(mentions.sub(lambda m:m["lead"]+explicit[m["name"]],text[start:match.start()]))
                    parts.append(argument(match))
                    start = match.end()
                parts.append(mentions.sub(lambda m:m["lead"]+explicit[m["name"]], text[start:]))
                output[path] = "".join(parts).encode()
            else:
                output[path] = arguments.sub(argument, text).encode()
    return output
