"""Executor-neutral state schemas. Identity is supplied by the execution binding."""

from __future__ import annotations


def obj(properties=None, required=(), *, extra=False, description=""):
    result = {
        "type": "object",
        "properties": properties or {},
        "required": list(required),
        "additionalProperties": extra,
    }
    if description:
        result["description"] = description
    return result


def text(description, **kw):
    return {"type": "string", "description": description, **kw}


def array(items, description, **kw):
    return {"type": "array", "items": items, "description": description, **kw}


REF = obj(
    {"material": text("Shared material ID"), "id": text("Record ID")},
    ("material", "id"),
    description="Explicit record reference",
)
FIELDS = array(
    text("Allowed field path"), "Requested fields; authorization is still applied"
)
REFS = array(REF, "References to supporting shared records")
ENTRY = obj(
    {
        "topic_title": text("Optional title for a message board's opening post", minLength=1, maxLength=240),
        "domain": obj(extra=True, description="Put all material-specific fields from state.describe.domain_fields inside this object."),
    },
    extra=True,
    description='Record envelope, e.g. {"domain":{"body":"..."}}. Metadata such as record_type, status or relation belongs beside domain. Check the returned receipt is committed.',
)
SORT = array(
    obj(
        {
            "field": text("Sort field"),
            "direction": text("Direction", enum=["asc", "desc"]),
        },
        ("field",),
    ),
    "Stable sort specification",
    maxItems=4,
)
RELATION = obj(
    {
        "anchor": REF,
        "direction": text("Traversal direction", enum=["in", "out", "both"]),
        "types": array(text("Relation type"), "Allowed relation types"),
        "depth": {
            "type": "integer",
            "minimum": 1,
            "maximum": 4,
            "description": "Bounded traversal depth",
        },
    },
    ("anchor",),
    description="Bounded graph relation traversal",
)


def specs():
    definitions = {
        "state.describe": (
            "查看材料允许的字段和操作",
            {"material": text("Optional material ID")},
            (),
        ),
        "state.get": (
            "按编号读取一条记录",
            {
                "material": text("Material ID"),
                "id": text("记录编号；本材料的绑定任务可省略"),
                "fields": FIELDS,
                "board_version":{"type":"integer","minimum":1,"description":"Earlier board post version for an authorized author or moderator."},
                "include_revision": {"type":"boolean", "description":"If you can replace this record, request its confirmed revision for an expected_revision check."},
            },
            ("material",),
        ),
        "state.query": (
            "筛选当前记录、已确认的操作历史或未完成的待办",
            {
                "material": text("Material ID"),
                "filter": obj(
                    extra=True, description="Equality filters by record field"
                ),
                "where": obj(
                    extra=True,
                    description="Compatibility name for filter; conflicting values are rejected",
                ),
                "fields": FIELDS,
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Maximum returned page size",
                },
                "cursor": text("Opaque pagination cursor"),
                "view": text("records 当前记录，history 已确认写入，pending 未完成待办", enum=["records","history","pending"]),
                "include_void": {
                    "type": "boolean",
                    "description": "Include invalidated records if authorized",
                },
                "order_by": SORT,
                "sort": SORT,
                "relation": RELATION,
                "thread_ref": REF,
            },
            ("material",),
        ),
        "state.append": (
            "新增记录",
            {"material": text("Material ID"), "entry": ENTRY},
            ("material", "entry"),
        ),
        "state.update": (
            "在原列表记录上只更新指定的业务字段，绑定任务自动提供编号。",
            {"material":text("Material name"), "id":text("Record ID, optional on its bound task"),
             "fields":obj(extra=True, description="Changed business fields and values"),
             "expected_revision":{"type":"integer","minimum":1,"description":"Version read before editing"}},
            ("material","fields"),
        ),
        "state.propose": (
            "在支持提案的材料中提交候选；返修时按原编号和版本重交。",
            {"material": text("Material ID"), "entry": ENTRY, "id": text("Existing proposal ID for revision"),
             "expected_revision": {"type": "integer", "minimum": 1, "description": "Current proposal_revision when resubmitting"}},
            ("material", "entry"),
        ),
        "state.set_status": (
            "提交状态及所需依据",
            {
                "material": text("Material ID"),
                "id": text("Record ID"),
                "status": text("New status"),
                "reason": text("Reason"),
                "expected_status": text("Expected old status"),
                "expected_revision": {"type":"integer", "minimum":1, "description":"Proposal revision actually reviewed; automatic for the bound review trigger"},
                "evidence_refs": REFS,
            },
            ("material", "id", "status"),
        ),
        "state.replace": (
            "Create a successor and invalidate the original. Supply either a full replacement or patch.domain with only the fields to change. The successor starts in its initial status.",
            {
                "material": text("Material ID"),
                "id": text("Record ID"),
                "replacement": ENTRY,
                "patch": obj({"domain": obj(extra=True, description="Changed material fields. Each supplied field replaces its previous value.")}, ("domain",)),
                "expected_revision": {"type":"integer", "minimum":1, "description":"Require the revision returned by state.get with include_revision. A concurrent change rejects this edit."},
                "reason": text("Correction reason"),
            },
            ("material", "id"),
        ),
        "state.board": (
            "Correct or withdraw your own post; moderators may rename, close, reopen, archive topics or hide a post. ID and original author remain stable.",
            {"material":text("Message board"), "id":text("Post ID; use the opening post for topic management"),
             "operation":text("Board operation",enum=["edit","withdraw","rename","close","reopen","archive","hide"]),
             "domain":obj(extra=True,description="Only changed content fields for edit"),
             "title":text("New topic title"), "reason":text("Audit reason; required except for edit"),
             "expected_version":{"type":"integer","minimum":1,"description":"Last observed board_version (initially 1)"}},
            ("material","id","operation")),
        "state.invalidate": (
            "作废记录并保留依据",
            {
                "material": text("Material ID"),
                "id": text("Record ID"),
                "reason": text("Invalidation reason"),
                "evidence_refs": REFS,
            },
            ("material", "id"),
        ),
        "state.export": (
            "导出获准的记录和字段",
            {
                "material": text("Material ID"),
                "selection": array(
                    text("Record ID"), "Optional explicit record selection"
                ),
                "format": text("Export format", enum=["json"]),
                "fields": FIELDS,
            },
            ("material",),
        ),
        "task.delegate": (
            "按协作规则提交一项任务。框架保存输入、安排承办角色并按需启动实例。",
            {
                "rule": text("方案已经配置的交办规则名"),
                "fields": obj(extra=True, description="任务或送审件的业务字段。规则中已固定的字段可省略。"),
                "replace_id": text("可选。现有草稿记录；提案材料中表示返修后提交同一提案。"),
                "expected_revision": {
                    "type": "integer", "minimum": 1,
                    "description": "已有记录或待重交提案的版本。",
                },
            },
            ("rule", "fields"),
        ),
        "task.reply": (
            "提交当前承接任务的正式结论或阶段结果。新任务系统用 result 传当前阶段 outcome、output 传阶段结果；旧工单继续按原方式回交。",
            {
                "result": text("方案允许的任务结论"),
                "reason": text("判断依据或需要返工的原因"),
                "evidence_refs": REFS,
                "output": obj(extra=True, description="结构化输出；仅当工单类型声明了 output 时使用。"),
                "expected_revision": {
                    "type": "integer", "minimum": 1,
                    "description": "可选。与本次审阅绑定的材料版本。",
                },
            },
            ("result",),
        ),
        "task.set_priority": (
            "调整未终局任务的优先级（P0 最高）。需要任务材料的 write update 权限。",
            {
                "task_id": text("任务记录编号或任务编码 ID"),
                "priority": text("新优先级", enum=["P0", "P1", "P2", "P3"]),
                "reason": text("调整原因"),
            },
            ("task_id", "priority"),
        ),
        "task.resume": (
            "恢复处于 waiting 或 suspended 的任务为 pending。需要任务材料的 write update 权限。",
            {
                "task_id": text("任务记录编号或任务编码 ID"),
                "reason": text("恢复原因"),
            },
            ("task_id",),
        ),
        "task.cancel": (
            "取消未终局任务并记录原因。需要任务材料的 write update 权限。",
            {
                "task_id": text("任务记录编号或任务编码 ID"),
                "reason": text("取消原因"),
            },
            ("task_id", "reason"),
        ),
        "task.available": (
            "查询当前可申领的 passive_claim 任务。仅已启用 claimable 的实例组中尚未绑定任务的实例可调用；只读。",
            {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "最多返回的任务席位数量，默认 20",
                },
            },
            (),
        ),
        "task.claim": (
            "声明申领任务池中一个符合资格的任务。仅已启用 claimable 的实例组中尚未绑定任务的实例可调用；成功后领取被保留，本轮结束，下一轮将获得绑定任务输入；不要在当前轮开始研究。",
            {
                "task_id": text("task.available 返回的任务编号"),
            },
            ("task_id",),
        ),
        "task.discuss": (
            "在本次任务讨论中阅读或发言。承办者点名提问时可以填 wait:true，发出后结束本轮并挂起。收到对方引用该问题的答复后自动继续原任务。回答追问时填 reply_to 为原问题的消息序号。讨论消息只用于协作。",
            {
                "event_id": text("交办回执中的讨论编号。承办者及收到唤醒的角色可省略。", maxLength=128),
                "text": text("讨论正文", minLength=1, maxLength=4000),
                "notify": text("可选，填 requester 唤醒发起者，或填承办实例编号", maxLength=256),
                "wait": {"type":"boolean", "description":"可选，承办者点名提问后挂起，只等待对方的对应答复；提交后结束本轮。"},
                "reply_to": {"type":"integer", "minimum":1, "maximum":9007199254740991,
                             "description":"原问题的序号。答复等待中的追问时自动唤醒提问者。"},
                "after": {"type":"integer", "minimum":0, "maximum":9007199254740991,
                          "description":"续读下一页的消息序号"},
            },
            (),
        ),
        "agent.peers": (
            "查找同一提交版本中已承接任务、允许接收本机私信的协作者。返回实例编号，可用于 agent.send。",
            {},
            (),
        ),
        "agent.send": (
            "向本机已有的智能体实例发送私信。对方可在其下一轮读取。同一任务中的可收件实例可用 agent.peers 查找。",
            {
                "instance_id": text("本课题同一节点上已有的接收实例编号", minLength=1, maxLength=256),
                "content": text("发送给该实例的正文", minLength=1, maxLength=64000),
            },
            ("instance_id", "content"),
        ),
    }
    return {
        name: {
            "id": name,
            "description": description,
            "input_schema": obj(properties, required),
            "output_schema": obj(extra=True),
            "implementation": name,
        }
        for name, (description, properties, required) in definitions.items()
    }
