"""Language selection and shared wording for CLI and MCP operators."""

import os

from .config.runtime_defaults import RUNTIME_HINT
from .errors import ResearchError


def operator_text(language=None):
    for value in (
        language,
        os.environ.get("CORDATE_LANG"),
        os.environ.get("LC_ALL"),
        os.environ.get("LC_MESSAGES"),
        os.environ.get("LANG"),
    ):
        base = (value or "").lower().replace("_", "-").split(".")[0].split("-")[0]
        if base == "en":
            return _english
        if base == "zh":
            break
    return _chinese


def _english(chinese, english):
    return english


def _chinese(chinese, english):
    return chinese


def node_profile_labels(text):
    return {
        "display_name": text("节点名称", "Node name"),
        "owner_name": text("联系人", "Contact person"),
        "contact": text("联系方式（邮箱、电话或微信任选一项）", "Contact method (email, phone, or WeChat)"),
        "owner_email": text("联系邮箱", "Email address"),
        "owner_phone": text("联系电话", "Phone number"),
        "owner_wechat": text("微信号", "WeChat ID"),
    }


def operator_error(error, text):
    """Localize operator-facing diagnostics while preserving structured details."""
    result = error.to_dict()
    if error.code == "node_profile_required" and isinstance(error.details, dict):
        labels = node_profile_labels(text)
        fields = dict.fromkeys([*error.details.get("missing", ()), *error.details.get("invalid", {})])
        english = "Add or correct the details required for networking: " + ", ".join(
            labels.get(field, field) for field in fields
        )
        result["message"] = text(error.message, english)
    else:
        result["message"] = text(error.message, _ONBOARDING_ERRORS.get(error.message, error.message))
    return result


def operator_project_response(response, text):
    """Add translated labels and hints without changing saved names or IDs."""
    if text is _chinese:
        return response
    result = dict(response)
    for key in ("runtime_defaults", "runtime_settings"):
        runtime = result.get(key)
        if isinstance(runtime, dict) and runtime.get("hint") == RUNTIME_HINT:
            result[key] = {**runtime, "hint": _ENGLISH_RUNTIME_HINT}
    for key in ("choices", "builtins"):
        if key in result:
            result[key] = [_template_display_name(item) for item in result[key]]
    error = result.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        diagnostic = ResearchError(error.get("code") or "", error["message"], error.get("details"))
        result["error"] = {**error, "message": operator_error(diagnostic, text)["message"]}
    return result


def _template_display_name(item):
    pair = _BUILTIN_NAMES.get(item["id"])
    if pair and "path" not in item and item["name"] == pair[0]:
        return {**item, "display_name": pair[1]}
    return item


_ENGLISH_RUNTIME_HINT = (
    "Change these settings under Runtime settings → Models & instances or ask in a conversation "
    "with the workbench plugin loaded."
)

# Keep the built-in labels in sync with web/static/i18n-templates.js.
_BUILTIN_NAMES = {
    "blank": ("单研究者", "Single Researcher"),
    "research": ("通用研究", "General Research"),
    "review-and-finalize": ("复核与定稿", "Review and Finalize"),
    "paper-simplification": (
        "数学论文简化 · 逐节改写与独立审核",
        "Mathematics Paper Simplification · Section-by-Section Revision and Independent Review",
    ),
    "paper-handoffs": (
        "数学论文简化 · 工单与交接卡",
        "Mathematics Paper Simplification · Work Orders and Handoff Cards",
    ),
    "software_team": ("大型程序开发", "Large-Scale Software Development"),
    "film_crew": ("短片制作", "Short Film Production"),
    "public_opinion": ("舆情分析", "Public Opinion Analysis"),
}


_ONBOARDING_ERRORS = {
    "科研产出语言须为 en 或 zh-CN": "Research output language must be en or zh-CN.",
    "请填写有效的英文核验依据": "Enter valid English review evidence.",
    "节点名片应为字段对象": "Provide node profile details as an object.",
    "名片刚被其他入口更新，请重试": "The node profile changed. Retry with the latest details.",
    "请用可用方案的标识选择": "Select an available configuration by its ID.",
    "请从本机工作台访问发现目录": "Use the local workbench to access discovered directories.",
    "此工作台中没有该智能体配置": "This agent configuration is unavailable in the current workbench.",
    "请选择已保存的智能体配置": "Select a saved agent configuration.",
    "项目默认保存位置已离线": "The default project directory is offline.",
    "课题目录已被其他创建请求使用": "Another creation request is using this project directory.",
    "节点身份已变化，请重新查看项目": "The node identity changed. Reopen the project status.",
    "查询指定轮次时请选择项目": "Select a project to inspect the requested execution round.",
    "该项目未绑定本机桌面宿主": "This project has no local desktop host binding.",
    "项目节点未启动": "The project node is offline.",
    "请选择项目操作": "Select a project action.",
    "项目已完成": "The project is complete.",
    "请用 save_as 命名这份带运行默认值的方案副本": "Use save_as to name the copy with these runtime defaults.",
    "请先在科研工作台打开该课题，再调整运行设置": "Open the project in the workbench before changing runtime settings.",
    "课题配置已变更，请重新读取运行设置": "The project configuration changed. Reload its runtime settings.",
    "首次填写共享模型准入占位需由配置发布节点完成": "The configuration publisher must complete the initial shared model admission settings.",
}
