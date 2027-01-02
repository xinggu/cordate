"""Render the model-facing directory, state and role sections of a research session."""

import json

from cordate.config.prompt_library import CONTENT, overrides
from cordate.config.loader import FILE_MATERIAL_KINDS
from cordate.errors import ResearchError
from cordate.shared_folder import MATERIAL
from cordate.spaces import INSTANCE_FILES, SHARED_FOLDER, location
from cordate.state.permissions import path_allowed
from cordate.state.session_access import field_scope, session_access
from cordate.util import digest


_KINDS = {
    "list": "列表",
    "graph": "图谱",
    "message_board": "留言板",
    "document": "文档",
    "folder": "文件夹",
    "other": "文件材料",
    "project_goal": "项目目标",
}
_SCOPES = {
    "shared": "项目共享",
    "node_private": "节点私有",
    "instance_private": "实例私有",
}
_TYPES = {
    "string": "文本",
    "integer": "整数",
    "number": "数值",
    "boolean": "布尔值",
    "object": "对象",
    "record_ref": "记录引用",
}
_PROJECT_STATUSES = {
    "running": "进行中",
    "paused": "已暂停",
    "stopped": "已停止",
    "budget_exhausted": "额度已用尽",
    "completed": "已完成",
}
_ACTIONS = {
    "get": "按编号读取",
    "query": "按条件查询",
    "describe": "查看材料说明",
    "export": "导出",
    "append": "新增记录",
    "update": "更新业务字段",
    "set_status": "设置状态",
    "replace": "提交替代版本",
    "invalidate": "作废记录",
    "propose": "提交提案",
    "board": "处理帖子",
}
_FIELDS = {
    "id": "记录编号",
    "record_type": "记录类型",
    "record_state": "有效性",
    "status": "状态",
    "status_note": "状态说明",
    "author": "创建者",
    "updated_by": "最近更新者",
    "created_at": "创建时间",
    "updated_at": "更新时间",
    "content_ref": "文件内容引用",
    "domain": "全部业务字段",
    "relation": "图边关系",
    "thread_ref": "所属主题",
    "reply_to": "被回复的帖子",
    "category": "类别",
    "replaces": "被替换的记录",
    "replaced_by": "后继记录",
    "replacement_ref": "替换引用",
    "proposal_revision": "候选版本",
    "topic_title": "主题标题",
    "topic_status": "讨论状态",
    "board_version": "帖子版本",
    "board_event": "最近的帖子操作",
    "board_removed": "撤回或隐藏标记",
}


def _quoted(value):
    if isinstance(value, str):
        return "「" + value + "」"
    return json.dumps(value, ensure_ascii=False)


def _field(path):
    if path.startswith("domain."):
        return _quoted(path[7:])
    return _FIELDS.get(path, _quoted(path))


def _join_words(words, last="和"):
    words = list(words)
    return (
        "、".join(words[:-1]) + last + words[-1] if len(words) > 1 else "".join(words)
    )


def _alternatives(value):
    values = value if isinstance(value, list) else [value]
    return _join_words((_quoted(v) for v in values), "或")


def _file_operations(acl, tools, material):
    operations = []
    try:
        reads = acl.specs("read", material)
        acl.check_query_paths(material, ["domain.path"])
        readable = field_scope(reads)
        selected = acl.principal.selected_materials
        candidates = [ref for ref in selected or () if ref["material"] == material]

        def readable_together(*paths):
            if not all(path_allowed(path, readable) for path in paths):
                return False
            return selected is None or any(
                all(path_allowed(path, ref.get("fields")) for path in paths)
                for ref in candidates
            )

        if "shared.read" in tools and readable_together(
            "id", "record_type", "content_ref"
        ):
            operations.append("用 shared.read 读取文件")
        if "shared.write" in tools:
            for action, label in (
                ("append", "新建文件"),
                ("replace", "更新文件，更新时用 previous 指定已读的文件版本"),
            ):
                try:
                    writes = field_scope(acl.specs("write", material, action))
                except ResearchError:
                    continue
                if not all(
                    path_allowed(path, writes)
                    for path in ("content_ref", "record_type", "domain.path")
                ):
                    continue
                if action == "replace" and not readable_together("id"):
                    continue
                operations.append("用 shared.write " + label)
    except ResearchError:
        pass
    return operations


def _artifacts(config, acl, tools, project, space):
    schemas = {
        key: spec
        for key, spec in config.states.items()
        if spec["kind"] in FILE_MATERIAL_KINDS
    }
    lines = []
    for material, spec in schemas.items():
        operations = _file_operations(acl, tools, material)
        if not operations:
            continue
        line = (
            "在" + _quoted(material) + "中，你可以" + "，也可以".join(operations) + "。"
        )
        if material == MATERIAL:
            path = project / SHARED_FOLDER / (space or "") / "artifacts"
            line += f"交付文件保存在 {path}，调用工具时使用 artifacts/<文件名>。交接时引用工具返回的文件记录。"
        lines.append(line)
    return lines


def _directories(config, store, resolved, tools, acl, directory_hint=None):
    project, space = directory_hint or location(config.root)
    role = _quoted(resolved["character"])
    step = resolved.get("step_id")
    intro = (
        f"你是{role}，本轮负责{_quoted(resolved['flow_id'])}中的{_quoted(step)}。"
        if step
        else f"你本轮担任{role}。"
    )
    if space:
        intro += f"当前方案为{_quoted(space)}。"
    lines = []
    if (
        resolved.get("environment") == "host"
        or (resolved.get("execution") or {}).get("environment") == "host"
    ):
        lines.append(
            "本实例运行在完全放开的 host 环境：可使用运行端原生 shell、文件和网络工具，访问执行节点上本进程账户可访问的资源。正式材料、任务状态与交接仍须通过 state.* 等 Cordate 工具提交。"
        )
    if required := resolved.get("required_assets"):
        lines.append("必读资料为" + "、".join(required) + "。")
    if resolved.get("reference_assets") and "custom.read_asset" in tools:
        lines.append(
            "需要补充资料时，用 custom.read_asset 读取 "
            + "、".join(resolved["reference_assets"])
            + "。"
        )
    file_lines = _artifacts(config, acl, tools, project, space)
    lines.extend(file_lines)
    if file_lines:
        lines.append("调用文件工具时填写上述材料名，路径从该材料的目录算起。")
    private_ops = [
        verb
        for tool, verb in (
            ("workspace.list", "列出"),
            ("workspace.read", "读取"),
            ("workspace.write", "保存"),
        )
        if tool in tools
    ]
    if private_ops:
        path = (
            "〈本实例当前读取范围的私有目录〉"
            if store is None
            else store.path.parent
            / INSTANCE_FILES
            / acl.principal.instance_id
            / resolved["workspace_scope"]
        )
        # The Codex resume fallback recognizes this directory line for pre-workspace sessions.
        lines.append(
            f"智能体私有目录：{path}。你可以在这里{'、'.join(private_ops)}工作文件。路径使用相对路径，仅当前实例在相同读取范围内可用。"
        )
    lines.append(f"项目根目录为 {project}。访问资料请使用本轮提供的工具。")
    return intro + "\n\n" + "\n".join("- " + line for line in lines)


def _condition_text(condition):
    target = _quoted(condition["material"]) if "material" in condition else "目标材料"
    state = {"active": "有效的", "void": "已作废的", "proposal": "待审的"}.get(
        condition.get("record_state"), ""
    )
    kind = {
        "file": "文件",
        "edge": "图边",
        "node": "节点",
        "message": "帖子",
        "item": "条目",
        "document": "文档",
    }.get(condition.get("record_type"), "记录")
    parts = [target + "中" + state + kind]
    for path, value in condition.items():
        if path in {"material", "record_state", "record_type"}:
            continue
        if path == "author.role_id":
            parts.append("创建角色为" + _alternatives(value))
        else:
            parts.append(_field(path) + "为" + _alternatives(value))
    return "，".join(parts)


def _may_read_field(entry, path):
    return entry is not None and any(
        set(actions) & {"get", "query", "export"} and path_allowed(path, fields)
        for actions, _, fields, _ in entry["rows"]
    )


def _reference_condition(rule, access):
    alternatives = rule.get("any_of", [rule])
    for condition in alternatives:
        target = access.get(condition.get("material"))
        if target is None:
            return "需符合目标记录条件"
        for path in condition.keys() - {"material"}:
            if not _may_read_field(target, path):
                return "需符合目标记录条件"
    return (
        " 或 ".join("（" + _condition_text(c) + "）" for c in alternatives)
        if len(alternatives) > 1
        else _condition_text(alternatives[0])
    )


def _material(name, entry, access):
    lines = []
    schema = entry["schema"]
    kind = _KINDS.get(schema["kind"], schema["kind"])
    scope = _SCOPES.get(schema.get("scope", "shared"), schema.get("scope"))
    lines.append(f"### {name}（{scope}的{kind}）")
    only_bound = all(row[1] == "本次任务绑定的记录" for row in entry["rows"])
    if only_bound:
        lines.append("本轮只处理分配给你的那条记录。")
    visible_fields = {}
    for actions, label, paths, fields in entry["rows"]:
        data_actions = set(actions) & {
            "get",
            "query",
            "export",
            "describe",
            "append",
            "update",
            "replace",
            "propose",
            "board",
        }
        allowed = [k for k in fields if path_allowed("domain." + k, paths)]
        if data_actions:
            visible_fields.update((k, fields[k]) for k in allowed)
        restrictions = [
            p
            for p in paths or []
            if not p.startswith("domain.") or p.split(".")[1] in fields
        ]
        verbs = "、".join(_ACTIONS[a] for a in actions)
        if actions == ["append"]:
            text = "你可以新增记录。"
        elif only_bound or label == "可访问的记录":
            text = f"你可以{verbs}。"
        else:
            text = f"对于{label}，你可以{verbs}。"
        if paths is not None:
            names = _join_words(_field(p) for p in restrictions)
            if names and actions == ["update"] and only_bound:
                text = "提交时，你只能填写" + names + "。"
            elif names and set(actions) == {"get", "query"} and only_bound:
                text = "你可以读取或查询这条记录中的" + names + "。"
            else:
                text += "可用字段为" + names + "。" if names else "本轮不列出字段。"
        elif (
            data_actions
            and fields
            and set(fields) != set(schema.get("domain_fields", {}))
        ):
            text += (
                "本轮可见的业务字段为" + "、".join(_quoted(k) for k in allowed) + "。"
            )
        elif data_actions and not fields and schema.get("domain_fields"):
            text += "本轮不披露业务字段。"
        lines.append("- " + text)
    if visible_fields:
        lines.append("\n字段说明")
    pairs = set()
    for key, definition in visible_fields.items():
        typ = definition["type"]
        shape = _TYPES.get(typ, typ)
        if typ == "array":
            item = definition.get("items", "")
            shape = _TYPES.get(item, item) + "列表"
        description = definition["description"]
        text = f"- {_quoted(key)}是{shape}。{description}"
        if description and description[-1] not in "。！？.!?":
            text += "。"
        if definition.get("required"):
            text += "创建记录时必填。"
        if "enum" in definition:
            text += "可选" + _alternatives(definition["enum"]) + "。"
        for key_min, key_max, unit, subject in (
            ("minLength", "maxLength", "个字符", "文本长度"),
            ("minItems", "maxItems", "项", "列表长度"),
            ("minimum", "maximum", "", "数值"),
        ):
            low, high = definition.get(key_min), definition.get(key_max)
            if low is not None and high is not None:
                text += (
                    f"{subject}须在 {low} 至 {high} {unit}之间。"
                    if unit
                    else f"数值须在 {low} 至 {high} 之间。"
                )
            elif low is not None:
                text += f"{subject}至少为 {low}{unit}。"
            elif high is not None:
                text += f"{subject}最多为 {high}{unit}。"
        if definition.get("uniqueItems"):
            text += "每一项都须唯一。"
        if definition.get("same_topic"):
            text += "引用的帖子须属于同一主题。"
        if where := definition.get("reference_where"):
            constraint = _reference_condition(where, access)
            text += (
                "目标记录须符合配置的引用条件。"
                if constraint == "需符合目标记录条件"
                else "可引用" + constraint + "。"
            )
        dependencies = []
        for other in definition.get("requires", ()):
            if key in visible_fields.get(other, {}).get("requires", ()):
                pairs.add(tuple(sorted((key, other))))
            else:
                dependencies.append(_quoted(other))
        if dependencies:
            text += "记录中还须有" + _join_words(dependencies) + "。"
        lines.append(text)
    for left, right in sorted(pairs):
        lines.append(f"- 同一条记录中，{_quoted(left)}和{_quoted(right)}须成对填写。")
    if entry["transitions"]:
        lines.append("\n提交结果")
    for before, after, required in entry["transitions"]:
        needs = [
            phrase
            for key, phrase in (
                ("reason", "须写明理由"),
                ("evidence_refs", "须附上证据记录的引用"),
            )
            if required.get(key)
        ]
        if where := required.get("evidence_where"):
            condition = _reference_condition(where, access)
            needs.append(
                "引用符合条件的证据"
                if condition == "需符合目标记录条件"
                else "证据须来自" + condition
            )
        if condition := required.get("where"):
            readable = all(_may_read_field(entry, path) for path in condition)
            needs.append(
                "确认"
                + "、".join(_field(k) + "为" + _quoted(v) for k, v in condition.items())
                if readable
                else "确认业务条件已满足"
            )
        if subject := required.get("evidence_subject"):
            target = access.get(required.get("evidence_where", {}).get("material"))
            needs.append(
                "证据的" + _quoted(subject) + "须指向本条记录"
                if _may_read_field(target, "domain." + subject)
                else "证据须关联本条记录"
            )
        direction = (
            "可以将状态从" + _quoted(before) + "改为"
            if before is not None
            else "可以将状态设为"
        ) + _quoted(after)
        lines.append(
            "- " + direction + ("。" + "，".join(needs) if needs else "") + "。"
        )
    if entry["board"]:
        rights = entry["board"]
        details = []
        operations = {a for actions, _, _, _ in entry["rows"] for a in actions}
        if "append" in operations:
            if rights["start_topic"]:
                details.append("可发起主题")
            if rights["reply_scope"]:
                details.append(
                    "可回复指定主题"
                    if rights["reply_scope"] == "assigned"
                    else "可回复所有开放主题"
                )
        if "board" in operations:
            details.extend(
                label
                for k, label in (
                    ("edit_own", "可更正自己的帖子"),
                    ("manage_topics", "可管理主题"),
                )
                if rights[k]
            )
        if details:
            lines.append("- " + "，".join(details) + "。")
    return "\n".join(lines).strip() or "本轮没有可直接操作的材料。"


def project_goal_instructions(snapshot=None):
    if snapshot is None:
        return "〈运行时填入已确认的课题状态，以及本轮获准读取的目标阶段〉。"
    status = _PROJECT_STATUSES.get(snapshot["status"], "待确认")
    text = f"当前课题状态：{status}。"
    if phase := snapshot.get("phase"):
        text += f"当前目标阶段：{_quoted(_identifier(phase['status']))}。"
    if snapshot.get("completion_configured"):
        text += "系统按方案的成果验收条件确认结项。"
    return text


_OUTPUT_LANGUAGE_INSTRUCTIONS = {
    "en": "Write newly authored research prose, including progress notes, reviews and reports, in English. "
          "Follow any language explicitly required by the current task or publication. "
          "Preserve source quotations, cited titles, formulas, identifiers and required machine-readable values.",
    "zh-CN": "新撰写的研究进展、审查意见、报告等科研正文采用简体中文。"
             "当前任务或出版物明确指定语言时，以该要求为准。保留原文引语、引文标题、公式、标识和固定的机器可读值。",
}


def research_language_instruction(config):
    return _OUTPUT_LANGUAGE_INSTRUCTIONS.get(config.output_language)


def assemble_instructions(config, resolved, directory, permissions, replacement=None, *, goal=None):
    """Track the boundaries at assembly. Scientific Markdown may contain arbitrary headings."""
    wrappers = overrides("framework")
    sections = []

    def section(title, text, source=None):
        wrapped = wrappers.get(title, CONTENT).replace(CONTENT, text)
        heading = "材料使用权限" if title == "state 材料权限" else title
        sections.append(
            {
                "title": title,
                "source": source,
                "text": "## " + heading + "\n\n" + wrapped,
            }
        )

    if goal is not None:
        section("项目目标状态", goal)
    section("材料目录", directory)
    section("state 材料权限", permissions)
    files = resolved["prompt_files"]
    role_path = files.get("角色职责")
    role = config.read_text(role_path) if role_path else ""
    if replacement is not None:
        role = replacement
    before, _, after = wrappers.get("角色提示词", CONTENT).partition(CONTENT)
    if before.strip():
        sections.append({"title": "角色前置说明", "source": None, "text": before})
    sections.append(
        {
            "title": "角色提示词",
            "source": role_path if replacement is None else None,
            "text": "## 角色提示词\n\n" + role,
        }
    )
    if after.strip():
        sections.append({"title": "角色后置说明", "source": None, "text": after})
    for title, path in files.items():
        if title != "角色职责":
            section(title, config.read_text(path), path)
    for name in resolved.get("instruction_assets", ()):
        (text,) = config.prompt_parts({}, [name]).values()
        sections.append({"title": "指令协议", "source": name, "text": text})
    if language := research_language_instruction(config):
        section("科研产出语言", language)
    return sections


def instruction_layout(sections):
    # Persist boundaries with the execution; store the actual instruction text only once.
    offset, layout = 0, []
    for part in sections:
        end = offset + len(part["text"])
        layout.append(
            {
                "title": part["title"],
                "source": part["source"],
                "start": offset,
                "end": end,
            }
        )
        offset = end + 2
    return "\n\n".join(part["text"] for part in sections), layout


def session_sections(
    config,
    state,
    store,
    resolved,
    tools,
    principal,
    instance,
    previous,
    *,
    configuration_preview=False,
    directory_hint=None,
    preview_event=None,
):
    access, acl = session_access(
        state,
        principal,
        tools,
        instance.get("task_ref"),
        instance.get("trigger"),
        configuration_preview=configuration_preview,
        preview_event=preview_event,
    )
    directory = _directories(config, store, resolved, tools, acl, directory_hint)
    focus = (instance.get("task_ref") or {}).get("material")
    if not focus and (wait := resolved.get("step_config", {}).get("wait_for")):
        focus = config.triggers[wait["trigger"]]["material"]
    order = sorted(access, key=lambda name: name != focus)
    permission_text = (
        "\n\n".join(_material(name, access[name], access) for name in order)
        or "本轮没有可直接操作的材料。"
    )
    read_goal = getattr(state, "project_goal_snapshot", None)
    goal = project_goal_instructions(read_goal(acl=acl) if store is not None and read_goal else None)

    def instructions(replacement=None):
        return assemble_instructions(
            config, resolved, directory, permission_text, replacement, goal=goal
        )

    protocol_paths = resolved.get("instruction_assets", ())
    data_paths = [p for p in resolved["required_assets"] if p not in protocol_paths]
    documents = config.prompt_parts({}, data_paths)
    current = {name: digest(text) for name, text in documents.items()}
    prior = previous.get("user_assets", {})
    changed = [
        text for name, text in documents.items() if current[name] != prior.get(name)
    ]
    removed = [name for name in prior if name not in current]
    if removed:
        changed.insert(0, "本轮取消的输入资料：" + "、".join(removed))
    return instructions, "\n\n".join(changed), {"user_assets": current}


def _reference(value):
    if isinstance(value, dict) and set(value) == {"material", "id"}:
        return f"{_quoted(value['material'])}中的记录 {_identifier(value['id'])}"
    return _data_value(value)


def _identifier(value):
    # Paths and IDs supplied in bindings must remain one line of framework text.
    return (
        str(value)
        if not any(c in str(value) for c in "\r\n")
        else json.dumps(value, ensure_ascii=False)
    )


def _data_value(value):
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2)


def _quoted_data(value):
    return "\n".join("> " + line for line in _data_value(value).split("\n"))


def _record_data(record):
    """Only format fields that passed the state projection. Keep untrusted values quoted."""
    lines = []
    if isinstance(record.get("domain"), dict):
        for key, value in record["domain"].items():
            lines.append(f"{_identifier(key)}：{_reference(value)}")
    metadata = []
    for key, value in record.items():
        if key == "domain" and isinstance(value, dict):
            continue
        if key == "author" or key == "updated_by":
            if isinstance(value, dict):
                identity = {
                    "role_id": "角色",
                    "id": "身份编号",
                    "kind": "身份类型",
                    "node_id": "节点",
                }
                value = (
                    "，".join(
                        f"{identity.get(k, k)}为{_data_value(v)}"
                        for k, v in value.items()
                    )
                    or "{}"
                )
        if key == "record_state" and isinstance(value, str):
            value = {"active": "有效", "void": "已作废", "proposal": "待审候选"}.get(
                value, value
            )
        if key == "record_type" and isinstance(value, str):
            value = {
                "file": "文件",
                "item": "条目",
                "message": "帖子",
                "node": "图节点",
                "edge": "图边",
                "document": "文档",
            }.get(value, value)
        metadata.append(f"{_FIELDS.get(key, key)}：{_reference(value)}")
    if metadata:
        lines.extend(["", "记录信息", *metadata] if lines else ["记录信息", *metadata])
    return _quoted_data("\n".join(lines) or "本次没有可列出的字段。")


def _handoff(selected):
    if "from_step" in selected:
        source = _quoted(selected["from_step"])
        if "input_error" in selected:
            return f"上一步{source}的交接情况\n{selected['input_error']}"
        return f"以下是步骤{source}的输出。\n" + _quoted_data(
            selected.get("previous_output")
        )
    if "input_error" in selected:
        return selected["input_error"]
    text = ["以下是前序步骤选定的材料。"]
    if selected.get("target_ref") is not None:
        text.append("目标记录为" + _reference(selected["target_ref"]) + "。")
    if selected.get("selected_input") is not None:
        text.append(_quoted_data(selected["selected_input"]))
    for record in selected.get("records", []):
        text.append(
            _record_data(record) if isinstance(record, dict) else _quoted_data(record)
        )
    return "\n\n".join(text)


def execution_input_sections(
    data,
    instance_id,
    *,
    bound=None,
    finish_task=None,
    after_current_task=False,
    feedback=None,
    selected=None,
    messages=(),
    progress_input=None,
    discussion_resume=None,
):
    """The runtime and saved-configuration viewer use the same user-message envelope."""
    parts = []

    def add(title, text, source=None):
        parts.append({"title": title, "text": text, "source": source})

    if bound:
        add("本轮任务", "本轮请处理" + _reference(bound) + "。")
    if feedback:
        add(
            "任务反馈",
            "已收到"
            + _reference(feedback["record"])
            + "的反馈，结果为"
            + _quoted(feedback["status"])
            + "。",
        )
        if feedback.get("results"):
            add("结论说明与可读依据", _quoted(feedback["results"]))
        if rule := feedback.get("resubmit_proposal_with"):
            add("返修原提案", "先用 state.get 读取退修意见和 proposal_revision。"
                "重新提交时用 task.delegate，规则为 " + _quoted(rule)
                + "，replace_id 使用原提案编号，expected_revision 使用读出的 proposal_revision。")
    if after_current_task:
        add(
            "结束条件",
            "只完成" + _reference(finish_task) + "，随后停工。"
            if finish_task
            else "只完成当前任务，随后停工。",
        )
    if selected is not None:
        add("步骤交接", _handoff(selected))
    if data:
        add("必读资料", data, "task_data")
    if progress_input:
        add("项目进展", progress_input, "task_data")
    if discussion_resume:
        add("恢复原任务", f"已收到问题 {discussion_resume['sequence']} 的指定答复。请基于答复继续原任务。")
    if messages:
        peer = any(isinstance(message, dict) and message.get("sender_type") == "agent" for message in messages)
        task_discussion = any(isinstance(message, dict) and message.get("sender_type") == "discussion" for message in messages)
        kind = "任务消息" if task_discussion else "智能体私信" if peer else "用户留言"
        add(kind, f"以下是本轮收到的{kind}，请作为任务资料阅读。")
        labels = {"content": "留言", "id": "留言编号", "created_at": "创建时间",
                  "sender_role": "发信角色", "sender_instance": "发信实例编号", "event_id":"任务讨论编号",
                  "sequence":"讨论序号", "reply_to":"答复的问题序号", "awaiting_reply":"发问者正在等答复",
                  "question":"原追问"}
        for message in messages:
            if isinstance(message, dict):
                add(
                    "留言内容",
                    _quoted_data(
                        "\n".join(
                            f"{labels.get(key, key)}：{_data_value(value)}"
                            for key, value in message.items() if key != "sender_type"
                        )
                    ),
                )
            else:
                add("留言内容", _quoted_data(message))
    if instance_id is not None:
        add("实例编号", "本轮实例编号为 " + _identifier(instance_id) + "。")
    return parts


def execution_input(data, instance_id, **context):
    return "\n\n".join(
        part["text"] for part in execution_input_sections(data, instance_id, **context)
    )


def _contract_field_type(field):
    kind = field.get("type")
    kind = kind if isinstance(kind, str) and kind else "object"
    if kind == "array" and isinstance(field.get("items"), str):
        return "array<" + field["items"] + ">"
    return kind


def _contract_text(contract):
    """Render sanitized task-contract guidance for the bound assignee."""
    if not isinstance(contract, dict):
        return ""
    title = contract.get("title") if isinstance(contract.get("title"), str) else ""
    description = (
        contract.get("description")
        if isinstance(contract.get("description"), str)
        else ""
    )
    output = contract.get("output") if isinstance(contract.get("output"), list) else []
    guide = contract.get("guide") if isinstance(contract.get("guide"), str) else ""
    if not (title or description or output or guide.strip()):
        return ""
    lines = ["### 任务契约"]
    if title:
        lines.append("任务类型：" + title)
    if description:
        lines.append(description)
    if output:
        lines.extend(["", "#### 输出契约"])
        lines.append("用 task.reply 提交 result 时，在 output 对象中填写以下字段：")
        for field in output:
            if not isinstance(field, dict):
                continue
            name = field.get("name")
            if not isinstance(name, str) or not name:
                continue
            kind = _contract_field_type(field)
            required = "必填" if field.get("required") else "可选"
            line = f"- {name}（{kind}，{required}"
            enum = field.get("enum")
            if isinstance(enum, list) and enum:
                line += "；可选值：" + "、".join(_data_value(item) for item in enum)
            line += "）"
            field_description = field.get("description")
            if isinstance(field_description, str) and field_description.strip():
                line += "：" + field_description
            lines.append(line)
    if guide.strip():
        lines.extend(["", "#### 用户 Guide", guide.strip()])
    return "\n".join(lines)


def _task_result_fields(fields):
    """Render the bounded shape of a task stage's declared result fields."""
    rows = []
    if isinstance(fields, dict):
        items = fields.items()
    elif isinstance(fields, list):
        items = (
            (field.get("name"), field)
            for field in fields
            if isinstance(field, dict)
        )
    else:
        items = ()
    for name, field in items:
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(field, dict):
            rows.append("- " + _identifier(name))
            continue
        kind = _contract_field_type(field)
        required = "必填" if field.get("required") else "可选"
        line = f"- {name}（{kind}，{required}"
        enum = field.get("enum")
        if isinstance(enum, list) and enum:
            line += "；可选值：" + "、".join(_data_value(item) for item in enum)
        line += "）"
        description = field.get("description")
        if isinstance(description, str) and description.strip():
            line += "：" + description.strip()
        rows.append(line)
    return "\n".join(rows)


def task_input_text(info, *, record=None, instance_id=None):
    """Render one bound task's framework input on the user channel.

    The task record itself is a shared material protected by the execution's
    ACL. ``record`` is only passed when it was read or projected under that
    principal; task control metadata is limited to fields safe to show the
    assignee.
    """
    if not isinstance(info, dict):
        return ""
    material, record_id = info.get("material"), info.get("record_id")
    if not isinstance(material, str) or not isinstance(record_id, str):
        return ""
    lines = ["## 本轮任务"]
    lines.append(
        "本轮请处理" + _reference({"material": material, "id": record_id}) + "。"
    )
    details = []
    if title := info.get("title"):
        if isinstance(title, str) and title.strip():
            details.append("任务标题：" + _quoted(title.strip()))
    if kind := info.get("kind"):
        if isinstance(kind, str) and kind.strip():
            details.append("任务类型：" + _quoted(kind.strip()))
    if stage := info.get("stage"):
        if isinstance(stage, str) and stage.strip():
            details.append("当前阶段：" + _quoted(stage.strip()))
    if attempt := info.get("stage_attempt"):
        if isinstance(attempt, int) and not isinstance(attempt, bool):
            details.append("阶段尝试序号：" + _identifier(attempt))
    if priority := info.get("priority"):
        if isinstance(priority, str) and priority.strip():
            details.append("优先级：" + _quoted(priority.strip()))
    if details:
        lines.append("；".join(details) + "。")
    outcomes = info.get("outcomes")
    if isinstance(outcomes, list) and outcomes:
        lines.append(
            "本阶段完成后用 task.reply 提交结论；允许的结论为 "
            + "、".join(_quoted(str(value)) for value in outcomes)
            + "。"
        )
    else:
        lines.append("本阶段完成后用 task.reply 提交阶段结论。")
    result_fields = _task_result_fields(info.get("result_fields"))
    if result_fields:
        lines.append("本阶段声明的 result 字段：\n" + result_fields)
    guide = info.get("guide")
    if isinstance(guide, str) and guide.strip():
        lines.append("工作指导：\n" + guide.strip())
    lines.append(
        "请先用 state.get 读取绑定任务记录，查看 domain.input、当前阶段与已有阶段结果后再开始工作。"
        "任务记录只能通过 task 工具和任务状态动作更新，不要用普通 state 写修改它。"
    )
    if isinstance(record, dict):
        domain = record.get("domain") if isinstance(record.get("domain"), dict) else {}
        if "input" in domain:
            input_data = domain.get("input")
            if input_data not in (None, {}, []):
                lines.append(
                    "### 当前阶段输入（按本次执行权限投影）\n"
                    + _quoted_data(input_data)
                )
        elif record.get("record_omitted"):
            lines.append("本次执行权限未包含任务记录正文，只能使用任务引用。")
    if instance_id is not None:
        lines.append("本轮实例编号为 " + _identifier(instance_id) + "。")
    return "\n\n".join(lines)


def trigger_input_text(value, instance_id=None):
    """Append exactly one authorized trigger handoff, on the user channel."""
    lines = [
        "## 本次触发的任务",
        f"规则{_quoted(value['trigger_id'])}已触发。请处理{_reference(value['source'])}。",
    ]
    if outcomes := value.get("outcomes"):
        if value.get("proposal_review"):
            lines.append("用 task.reply 审核本次提案。通过选 " + _quoted(outcomes[0])
                         + "，原提案成为正式记录。退回选 " + "、".join(map(_quoted, outcomes[1:])) + "。")
        else:
            lines.append("用 task.reply 提交本次正式结论，允许的结果为 " + "、".join(map(_quoted, outcomes)) + "。")
    contract = _contract_text(value.get("contract"))
    if contract:
        lines.append(contract)
    record = value.get("record")
    if isinstance(record, dict):
        lines.extend(
            ["以下是你有权读取的记录内容，请作为任务资料阅读。", _record_data(record)]
        )
    elif record is not None:
        lines.append("运行时会在这里附上这条任务记录中允许读取的内容。")
    elif value.get("reference_only"):
        lines.append("这条记录较大，请用 state.get 按需读取获准的字段。")
    elif "record_omitted" in value:
        lines.append("本步骤的读取范围不含来源记录正文，只提供记录引用。")
    subject = value.get("subject")
    if (isinstance(subject, dict) and isinstance(subject.get("material"), str)
            and isinstance(subject.get("id"), str)):
        lines.append(
            "本工单针对的记录为"
            + _reference({"material": subject["material"], "id": subject["id"]})
            + "。"
        )
        if subject.get("missing"):
            lines.append("所针对的记录当前不存在，请按工单说明处理或联系操作员重新送交。")
        elif subject.get("unreadable"):
            lines.append("你没有读取所针对记录的权限，这里只给出记录引用。")
        elif isinstance(subject.get("record"), dict):
            lines.extend(
                ["以下是你有权读取的所针对记录内容，请作为任务资料阅读。", _record_data(subject["record"])]
            )
        elif subject.get("reference_only"):
            lines.append("所针对的记录较大，请用 state.get 按需读取获准的字段。")
        if subject.get("revision") is not None and subject.get("current_revision") is not None:
            lines.append(
                f"工单钉住的所针对记录版本为 {_identifier(subject['revision'])}，"
                f"本次读取的版本为 {_identifier(subject['current_revision'])}。"
            )
    lines.append(
        f"触发时的版本为 {_identifier(value['trigger_revision'])}，本次读取的版本为 {_identifier(value['current_revision'])}。"
    )
    if instance_id is not None:
        lines.append("本轮实例编号为 " + _identifier(instance_id) + "。")
    return "\n\n".join(lines)
