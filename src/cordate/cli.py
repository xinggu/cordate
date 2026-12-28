"""Command-line entry points; optional integrations import only when requested."""

from __future__ import annotations
import argparse
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
from urllib.parse import urlsplit

from . import __version__
from .errors import ResearchError
from .operator_locale import node_profile_labels, operator_error, operator_project_response, operator_text


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def _choose_configuration(problem, flag, text):
    from .config.agent_profiles import project_preview

    preview = operator_project_response(project_preview(problem), text)
    if not sys.stdin.isatty():
        return {"status": "needs_confirmation", **preview,
                "instruction": text(f"确认题面与方案后，用原命令加 {flag} <方案标识> 创建。",
                                    f"After confirming the problem and configuration, rerun with {flag} <configuration-id>.")}
    print(text("题面：", "Research problem: ") + preview["problem"], file=sys.stderr)
    choices = text("、", ", ").join(row["id"] for row in preview["choices"])
    print(text("可选方案：", "Available configurations: ") + choices, file=sys.stderr)
    default = preview["recommended"]
    hint = text(f"回车采用推荐方案 {default}，", f"Enter accepts {default}; ") if default else ""
    print(text(f"选择方案并确认创建（{hint}/cancel 取消）：",
               f"Choose a configuration and confirm creation ({hint}/cancel cancels): "),
          end="", flush=True, file=sys.stderr)
    line = sys.stdin.readline()
    if not line or line.strip() == "/cancel":
        raise ResearchError("cancelled", text("已取消创建", "Project creation cancelled."))
    choice = line.strip() or default
    if not choice:
        raise ResearchError("invalid_project", text("请选择可用的智能体方案", "Select an available agent configuration."))
    return choice


def _has_hard_limits(value):
    if isinstance(value, dict):
        return any(
            (
                child is not None
                if key in {"token_limit", "execution_time_limit"}
                else _has_hard_limits(child)
            )
            for key, child in value.items()
        )
    if isinstance(value, list):
        return any(_has_hard_limits(child) for child in value)
    return False


def _configured_command(spec, root):
    if spec["kind"] == "pi":
        try:
            from cordate_executors.pi import installed, runtime_directory
            return {"command":str(runtime_directory()), "available":installed()}
        except ImportError:
            return {"command":None, "available":False}
    command = spec.get("command")
    if spec["kind"] == "deepseek_harness" and not command:
        try:
            from deepseek_harness_runtime import resolve_bundled_launch_args

            command = resolve_bundled_launch_args()[0]
        except (ImportError, OSError, ValueError):
            return {"command": None, "available": False}
    if command is None and spec["kind"] in ("claude","codex"):
        from .executor_catalog import cli_paths
        command = next(iter(cli_paths(spec["kind"])), None)
    command = command or spec["kind"]
    path = Path(command).expanduser()
    if not path.is_absolute() and ("/" in command or "\\" in command):
        path = root / path
    return {"command": command, "available": bool(shutil.which(str(path)))}


def _secure_url(value):
    parsed = urlsplit(value)
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ResearchError(
            "unsafe_url",
            "Use a plain server URL without embedded credentials, query or fragment",
        )
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    ):
        raise ResearchError(
            "unsafe_url", "Control credentials require HTTPS or loopback HTTP"
        )
    return value.rstrip("/")


async def operator_request(url, token_file, route, payload, *, client=None):
    import httpx

    base = _secure_url(url)
    token = Path(token_file).expanduser().read_text(encoding="utf-8").strip()
    if not token:
        raise ResearchError("invalid_credential", "Token file is empty")
    owns = client is None
    client = client or httpx.AsyncClient(timeout=60, follow_redirects=False)
    try:
        response = await client.post(
            base + route,
            headers={"Authorization": "Bearer " + token},
            json=payload,
            follow_redirects=False,
        )
        if response.status_code >= 300:
            raise ResearchError(
                "control_request_failed",
                "The authenticated node did not accept this request",
                {"http_status": response.status_code},
            )
        value = response.json()
        if not isinstance(value, dict):
            raise ResearchError(
                "control_protocol", "The node returned an invalid response"
            )
        return value
    except httpx.HTTPError as exc:
        raise ResearchError(
            "control_connection",
            "Could not contact the configured node",
            {"reason": type(exc).__name__},
        ) from exc
    finally:
        if owns:
            await client.aclose()


async def save_invitation(
    url, token_file, destination, *, node_id=None, endpoint_public=None, client=None
):
    from .scaffold import write_private_json

    value = await operator_request(
        url,
        token_file,
        "/api/network/invite",
        {"node_id": node_id, "endpoint_public": endpoint_public},
        client=client,
    )
    if value.get("format") != "cordate-join/1" or "publication" not in value:
        raise ResearchError(
            "invalid_join_file",
            "The node must include the original encrypted publication",
        )
    path = write_private_json(destination, value)
    return {
        "saved": str(path),
        "project_id": value["project_id"],
        "invited_node": node_id,
    }


def _card_flags(command, text):
    for key, label in node_profile_labels(text).items():
        if key != "contact":
            command.add_argument("--" + key.replace("_", "-"), help=label)
    command.add_argument("--use-default-profile", action="store_true", help=text(
        "用本机默认名片补齐已有课题缺项", "Fill missing project node details from the local default profile"))
    command.add_argument("--prompt-profile", action="store_true", help=text(
        "在标准输入逐项补齐名片，然后继续原操作", "Enter missing node details on standard input, then continue"))


def _with_card(args, operation, text):
    from .network_card import CONTACTS

    labels = node_profile_labels(text)
    fields={k:getattr(args,k) for k in ("display_name","owner_name",*CONTACTS) if getattr(args,k,None)}
    while True:
        try:
            return operation(fields,args.use_default_profile)
        except ResearchError as exc:
            if exc.code!="node_profile_required":
                raise
            if not (args.prompt_profile or sys.stdin.isatty()):
                needed=[*exc.details["missing"],*exc.details.get("invalid",{})]
                exc.details["cli_flags"]={key:("--owner-email / --owner-phone / --owner-wechat" if key=="contact"
                    else "--"+key.replace("_","-")) for key in needed}
                exc.details["continue"] = text("用原命令加缺项参数重试，或使用 --prompt-profile 在本次进程补齐",
                                               "Rerun with the missing flags or use --prompt-profile to fill them in.")
                raise
            print(operator_error(exc, text)["message"] + text(
                "。名片将展示给同项目协作成员，输入 /cancel 取消。",
                ". Project collaborators can see these details. Enter /cancel to cancel."), file=sys.stderr)
            invalid=exc.details.get("invalid",{})
            needed=[*invalid,*(k for k in exc.details["missing"] if k not in invalid
                              and not (k=="contact" and set(invalid).intersection(CONTACTS)))]
            for key in needed:
                label = labels.get(key, key)
                if key=="contact":
                    label += text("，电话或微信可加“电话:”或“微信:”前缀",
                                  ", optionally prefixed with phone: or wechat:")
                print(label + text("：", ": "), file=sys.stderr, end="", flush=True)
                value=sys.stdin.readline()
                if not value or value.strip()=="/cancel":
                    raise ResearchError("cancelled", text("已取消原操作", "Operation cancelled.")) from None
                value=value.strip()
                if key=="contact":
                    if value.startswith(("微信:","微信：")):
                        key,value="owner_wechat",value[3:]
                    elif value.startswith(("电话:","电话：")):
                        key,value="owner_phone",value[3:]
                    elif value.lower().startswith("wechat:"):
                        key, value = "owner_wechat", value[7:].strip()
                    elif value.lower().startswith("phone:"):
                        key, value = "owner_phone", value[6:].strip()
                    else:
                        key="owner_email" if "@" in value else "owner_phone" if any(c.isdigit() for c in value) and all(c in "+- ().0123456789" for c in value) else "owner_wechat"
                fields[key]=value


def parser(text=None):
    text = text or operator_text()
    p = argparse.ArgumentParser(
        prog="cordate",
        description=text("Cordate · 配置驱动的长程科研智能体框架", "Cordate · A configuration-driven framework for long-running research agents"),
    )
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("plugin", help=text("启动本机科研工作台 MCP", "Start the local research workbench MCP server"))
    from .external_client import add_arguments as external_arguments
    external_arguments(sub.add_parser("external", help=text(
        "接入 Cordate 外部任务", "Connect to Cordate external tasks")), text)
    folder=sub.add_parser("open-folder",help=text("在本机文件管理器中打开科研项目", "Open a research project in the local file manager"))
    folder.add_argument("project",help=text("本机项目标识、名称或已登记的项目路径", "Local project ID, name, or registered path"))
    dirs = sub.add_parser("directories", help=text("管理本机智能体配置发现目录", "Manage local directories used to discover agent configurations"))
    dirs.add_argument("action", choices=["list","scan","add","remove","default"], nargs="?", default="list")
    dirs.add_argument("path", nargs="?")
    dirs.add_argument("--kind",choices=["projects","schemes"],default="schemes")
    home = sub.add_parser("workbench", help=text("启动独立的本机工作台首页", "Start the standalone local workbench"))
    home.add_argument("--port",type=int)
    home.add_argument("--open-browser", action="store_true", help=text("启动开发者工作台后，在本机浏览器一次性登录", "Sign in once in the local browser after starting the developer workbench"))
    home.add_argument("--developer", action="store_true", help=text("启动限独立开发者凭证访问的本机提示词编辑页", "Start the local prompt editor with separate developer credentials"))
    layout = sub.add_parser("migrate-spaces", help=text("在停用的课题根目录内分开保存智能体配置、材料和状态", "Organize configurations, materials, and state under the root of a stopped project"))
    layout.add_argument("project",type=Path)
    layout.add_argument("--name")
    layout.add_argument("--key")
    usage = sub.add_parser("usage-cost", help=text("读取本课题本节点的模型用量及按官方 API 单价的费用范围", "Read this node’s model usage and estimate costs from official API rates"))
    usage.add_argument("project", type=Path)
    usage.add_argument("--deepseek-currency", choices=("CNY","USD"), default="CNY")
    init = sub.add_parser("init", help=text("创建配置项目", "Create a research project"))
    init.add_argument("directory", type=Path)
    init.add_argument(
        "--template",
        help=text("指定内置、已登记或 user:<标识> 方案。省略时按题面推荐，数学题默认 Pharos", "Use a built-in, registered, or user:<id> configuration. If omitted, Cordate recommends one based on the problem, with Pharos for mathematics."),
    )
    init.add_argument("--problem", help=text("研究题面，用于写入新课题并推荐默认方案", "Research problem to save and use when recommending a configuration"))
    init.add_argument("--output-language", choices=("en", "zh-CN"), help=text(
        "研究产出的首选语言。省略时沿用现有提示词。", "Preferred language for research output. Defaults to the configured prompts."))
    init.add_argument("--project-id")
    init.add_argument("--node-id", default="node-a")
    init.add_argument(
        "--participation", choices=["single_node", "network"], default="single_node"
    )
    init.add_argument("--execution-source", choices=["host", "configured_executor"])
    init.add_argument(
        "--model", help=text("默认模型 ID；有固定审核模型的角色保留其配置", "Default model ID. Roles with a pinned review model keep that model.")
    )
    init.add_argument("--executor", choices=["pi", "codex", "claude", "deepseek"])
    init.add_argument(
        "--lan", action="store_true", help=text("创建网络项目并关闭公共中继和公共地址发现", "Create a network project without public relays or public address discovery")
    )
    init.add_argument(
        "--unbounded",
        action="store_true",
        help=text("明确将所有硬token/执行时间限额置null，适用于不支持硬边界的执行端", "Set hard token and execution time limits to null for an executor without hard limits"),
    )
    invite = sub.add_parser("invite", help=text("从已运行节点导出含原发布包的加入信息", "Export join information including the original publication from a running node"))
    invite.add_argument("--url", required=True)
    invite.add_argument("--token-file", type=Path, required=True)
    invite.add_argument("--node-id")
    invite.add_argument("--endpoint-public")
    invite.add_argument("--output", type=Path, required=True)
    mint = sub.add_parser("join-token", help=text("生成可分享的网络加入 token，默认允许 100 个节点", "Generate a shareable network join token with a default limit of 100 nodes"))
    mint.add_argument("--url", required=True)
    mint.add_argument("--token-file", type=Path, required=True, help=text("发布者节点的操作员凭证文件", "Operator credential file for the publisher node"))
    mint.add_argument("--max-nodes", type=int, default=100)
    access = mint.add_mutually_exclusive_group(required=True)
    access.add_argument("--trusted-replica", action="store_true", help=text("依照智能体配置原有权限运行，不附加 token 权限上限", "Use the permissions in the agent configuration without additional token limits"))
    access.add_argument("--role", action="append", help=text("允许执行的角色，可重复指定，材料权限随角色合并", "Allowed role, repeatable to combine material permissions"))
    access.add_argument("--policy", type=Path, help=text("从 JSON 的 roles 列表授权；旧文件中的 materials 仅可收窄权限", "Grant roles from a JSON roles list. Legacy materials entries may only narrow permissions."))
    join = sub.add_parser(
        "join", help=text("核验邀请与原发布包，创建本地节点配置；不立即启动工作", "Verify the invitation and publication, then create the local node configuration")
    )
    join.add_argument("join_file", nargs="?", type=Path, help=text("旧式邀请文件", "Legacy invitation file"))
    join.add_argument("--token", nargs="?", const="-", metavar="TOKEN",
                      help=text("共享加入 token，值为 - 时从终端或标准输入读取", "Shared join token. Use - to read it from the terminal or standard input."))
    join.add_argument("directory", type=Path)
    join.add_argument("--node-id", required=True)
    for command in (init,join):
        _card_flags(command, text)
    join.add_argument(
        "--execution-source", choices=["host", "configured_executor"], default="host"
    )
    join.add_argument("--executor", choices=["pi", "codex", "claude", "deepseek"])
    join.add_argument("--model", help=text("本节点的实际模型；仍必须符合发布者角色模型策略", "Model for this node, subject to the publisher’s role model policy"))
    join.add_argument("--lan", action="store_true")
    join.add_argument(
        "--endpoint-key", type=Path, help=text("已有0600身份私钥，仅用于匹配绑定公钥的邀请", "Existing identity key with mode 0600 for an invitation bound to its public key")
    )
    login = sub.add_parser(
        "login", help=text("通过官方SIWC浏览器授权保存本地ChatGPT计划账户", "Authorize a ChatGPT plan account locally through the official SIWC browser flow")
    )
    login.add_argument(
        "--directory",
        type=Path,
        default=Path.home() / ".config" / "cordate" / "accounts",
    )
    login.add_argument("--account-id")
    login.add_argument("--port", type=int, default=0)
    login.add_argument("--timeout", type=float, default=600)
    login.add_argument(
        "--no-browser",
        action="store_true",
        help=text("将授权URL保存为0600文件，手动在同一台机器打开", "Save the authorization URL in a file with mode 0600 to open on this machine"),
    )
    accounts = sub.add_parser(
        "accounts", help=text("列出已登记账户，或清除选定账户的本地授权", "List registered accounts or clear local authorization for one account")
    )
    accounts.add_argument(
        "--directory",
        type=Path,
        default=Path.home() / ".config" / "cordate" / "accounts",
    )
    accounts.add_argument("--sign-out", metavar="ACCOUNT_ID")
    host = sub.add_parser(
        "host-register", help=text("由操作员登记可信宿主控制器，并将host凭证写入私有文件", "Register a trusted host controller and save its credential to a private file")
    )
    host.add_argument("--url", required=True)
    host.add_argument("--token-file", type=Path, required=True)
    host.add_argument("--name", required=True)
    host.add_argument("--model", required=True)
    host.add_argument(
        "--capabilities",
        type=Path,
        required=True,
        help=text("可信控制器测得的能力JSON，不能来自模型文本", "JSON capabilities measured by the trusted controller"),
    )
    host.add_argument("--output", type=Path, required=True)
    validate = sub.add_parser("validate", help=text("校验完整配置而不启动模型或网络", "Validate the complete configuration without starting models or networking"))
    validate.add_argument("project", type=Path)
    doctor = sub.add_parser("doctor", help=text("检查安装与本地执行端，不发起收费API调用", "Check the installation and local executors without making paid API calls"))
    doctor.add_argument("project", type=Path, nargs="?")
    run = sub.add_parser("run", aliases=["serve"], help=text("启动项目、网页与宿主接口", "Start a project, its web interface, and host endpoints"))
    _card_flags(run, text)
    run.add_argument("--open-idle", action="store_true", help=text("打开已保存课题并等待开始研究", "Open a saved project and wait for research to be started"))
    run.add_argument("project", type=Path)
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=8765)
    run.add_argument(
        "--public-url", help=text("由你部署的反向代理公开地址，用于MCP连接与Origin校验", "Public reverse-proxy URL for MCP connections and origin validation")
    )
    run.add_argument("--no-auto-drive", action="store_true")
    project=sub.add_parser("project",help=text("管理工作台的本机课题", "Manage local research projects"))
    project.add_argument("action",choices=["list","create","join","open","start","resume","pause"])
    project.add_argument("selection",nargs="?",default="")
    project.add_argument("--configuration",default="")
    project.add_argument("--problem",default="")
    project.add_argument("--token",default="")
    project.add_argument("--parent")
    project.add_argument("--request-id",default="")
    _card_flags(project, text)
    demo = sub.add_parser("demo", help=text("运行无需凭证的真实核心流程演示；不调用语言模型", "Run a real core workflow demo without credentials or model calls"))
    demo.add_argument("--workspace", type=Path, default=Path("workspace/demo"))
    proxy = sub.add_parser("mcp-proxy", help=text("将执行级HTTP工具接入支持stdio MCP的宿主", "Expose execution-scoped HTTP tools to an MCP host over stdio"))
    proxy.add_argument("--url", required=True)
    proxy.add_argument("--token-file", type=Path, required=True)
    proxy.add_argument("--timeout", type=float, default=120)
    return p


def main(argv=None):
    text = operator_text()
    args = parser(text).parse_args(argv)
    try:
        if args.command == "plugin":
            from .workbench_plugin import main as plugin_main
            plugin_main()
        elif args.command == "external":
            from .external_client import run as run_external
            result = run_external(args, text)
            if result is not None:
                output(result)
        elif args.command=="open-folder":
            from .workbench_projects import project_folder
            output(asyncio.run(project_folder(args.project)))
        elif args.command == "directories":
            from .config import agent_profiles, workbench
            if args.action in {"add","remove","default"}:
                workbench.change_directory(args.action,args.path or "",kind=args.kind)
            if args.kind=="projects":
                from .web.onboarding import project_directory_report
                output(project_directory_report())
            else:
                output(workbench.scan_directories() if args.action=="scan" else agent_profiles.directory_report())
        elif args.command == "migrate-spaces":
            from .spaces import organize
            output(organize(args.project,key=args.key,name=args.name))
        elif args.command == "usage-cost":
            from .config import load_project
            from .pricing import read_usage_report
            config = load_project(args.project)
            path = config.root / config.deployment.get("state_storage", {}).get("directory",".cordate/data") / "state.sqlite3"
            if not path.is_file():
                raise ResearchError("no_usage_database","The node has no recorded usage database")
            output(read_usage_report(path,args.deepseek_currency))
        elif args.command=="project":
            from .workbench_projects import manage_project,project_status
            if args.action=="list":
                output(asyncio.run(project_status(args.selection)))
            else:
                def run_project_action(fields, defaults):
                    configuration = args.configuration
                    if args.action == "create" and not configuration:
                        from .network_card import require
                        require(supplied=fields, use_defaults=defaults, remember=False)
                        configuration = _choose_configuration(args.problem, "--configuration", text)
                        if isinstance(configuration, dict):
                            return configuration
                    return asyncio.run(manage_project(args.action, args.selection, configuration, args.problem,
                        args.token, args.request_id, parent=args.parent, node_profile=fields, use_defaults=defaults))
                result=_with_card(args,run_project_action,text)
                output(result)
        elif args.command == "init":
            from .scaffold import initialize_project

            from .network_card import require
            card=_with_card(args,lambda fields,defaults:require(supplied=fields,use_defaults=defaults),text) if args.lan or args.participation=="network" else None
            if args.problem and not args.template:
                args.template = _choose_configuration(args.problem, "--template", text)
                if isinstance(args.template, dict):
                    output(args.template)
                    return
            config = initialize_project(
                args.directory,node_profile=card,
                template=args.template,
                problem=args.problem,
                output_language=args.output_language,
                project_id=args.project_id,
                node_id=args.node_id,
                owner_name=args.owner_name, owner_email=args.owner_email, display_name=args.display_name,
                participation=args.participation,
                execution_source=args.execution_source,
                model=args.model,
                executor=args.executor,
                lan=args.lan,
                unbounded=args.unbounded,
            )
            output(
                {
                    "project": str(config.root),
                    "project_id": config.project_id,
                    "version": config.version,
                    "hard_limits": (
                        "configured_requires_backend_support"
                        if _has_hard_limits(
                            [config.raw, config.characters, config.flows]
                        )
                        else "disabled_explicitly"
                    ),
                    "next": text("配置执行端凭证后 cordate run ", "Configure executor credentials, then run cordate run ") + str(config.root),
                }
            )
        elif args.command == "invite":
            output(
                asyncio.run(
                    save_invitation(
                        args.url,
                        args.token_file,
                        args.output,
                        node_id=args.node_id,
                        endpoint_public=args.endpoint_public,
                    )
                )
            )
        elif args.command == "join-token":
            payload = {"max_nodes": args.max_nodes, "trusted_replica": args.trusted_replica}
            if args.role:
                payload["policy"] = {"roles": args.role}
            elif args.policy:
                payload["policy"] = json.loads(args.policy.read_text(encoding="utf-8"))
            route = "/api/network/node-token" if "policy" in payload else "/api/network/join-token"
            result = asyncio.run(operator_request(args.url, args.token_file, route, payload))
            print(result["token"])
        elif args.command == "join":
            from .scaffold import join_project
            from .network_card import require
            card=_with_card(args,lambda fields,defaults:require(supplied=fields,use_defaults=defaults),text)
            options = dict(node_id=args.node_id,node_profile=card, owner_name=args.owner_name, owner_email=args.owner_email,
                           display_name=args.display_name, execution_source=args.execution_source,
                           executor=args.executor, model=args.model, lan=args.lan, endpoint_key=args.endpoint_key)
            if (args.join_file is not None) == (args.token is not None):
                raise ResearchError("invalid_join_input", "Supply either --token or an invitation file")
            if args.token is not None:
                from .network.join_token import MAX_TOKEN_LENGTH, join_with_token
                token = args.token
                if token == "-":
                    if sys.stdin.isatty():
                        from getpass import getpass
                        token = getpass(text("加入 token: ", "Join token: "))
                    else:
                        token = sys.stdin.readline(MAX_TOKEN_LENGTH + 2).strip()
                config = asyncio.run(join_with_token(token, args.directory, **options))
            else:
                config = join_project(args.join_file, args.directory, **options)
            output(
                {
                    "project": str(config.root),
                    "project_id": config.project_id,
                    "node_id": config.node_id,
                    "common_version": config.common_version,
                    "next": "cordate run " + str(config.root),
                }
            )
        elif args.command == "login":
            from cordate_executors.siwc import SIWCAuth
            from .scaffold import write_private_json
            from .util import new_id

            manager = SIWCAuth(args.directory.expanduser())
            authorize = None
            if args.no_browser:

                def authorize(url):
                    path = write_private_json(
                        args.directory.expanduser() / (new_id("authorize") + ".json"),
                        {"authorization_url": url},
                    )
                    print(
                        text("请在此机器的浏览器打开私有文件内的授权URL：",
                             "Open the authorization URL from this private file in a browser on this machine: ") + str(path),
                        file=sys.stderr,
                    )

            else:
                print(
                    text("正在打开浏览器进行授权；账户令牌不会输出到终端。",
                         "Opening the browser for authorization. The account token stays out of terminal output."), file=sys.stderr
                )
            result = asyncio.run(
                manager.login(
                    port=args.port,
                    account_id=args.account_id,
                    on_authorize=authorize,
                    timeout=args.timeout,
                )
            )
            output(
                {
                    key: result.get(key)
                    for key in ("account_id", "email", "credential_file")
                }
            )
        elif args.command == "accounts":
            from cordate_executors.siwc import SIWCAuth

            manager = SIWCAuth(args.directory.expanduser())
            if args.sign_out:

                async def sign_out():
                    import httpx

                    async with httpx.AsyncClient(
                        timeout=30, follow_redirects=False
                    ) as client:
                        return await manager.sign_out(args.sign_out, client=client)

                output(asyncio.run(sign_out()))
            else:
                output({"accounts": manager.accounts()})
        elif args.command == "host-register":
            from .scaffold import write_private_json

            capabilities = json.loads(args.capabilities.read_text(encoding="utf-8"))
            record = asyncio.run(
                operator_request(
                    args.url,
                    args.token_file,
                    "/api/hosts",
                    {
                        "name": args.name,
                        "model": args.model,
                        "capabilities": capabilities,
                    },
                )
            )
            saved = write_private_json(args.output, record)
            output(
                {
                    "host_id": record.get("host_id"),
                    "saved": str(saved),
                    "model": record.get("model"),
                }
            )
        elif args.command == "validate":
            from .config import load_project

            config = load_project(args.project)
            output(
                {
                    "valid": True,
                    "project_id": config.project_id,
                    "node_id": config.node_id,
                    "version": config.version,
                    "common_version": config.common_version,
                    "roles": list(config.characters),
                    "materials": list(config.states),
                    "flows": list(config.flows),
                    "custom_tools": list(config.tools),
                    "instance_groups": list(config.groups),
                }
            )
        elif args.command == "doctor":
            result = {
                "python": sys.version.split()[0],
                "dependencies": {
                    name: importlib.util.find_spec(name) is not None
                    for name in [
                        "yaml",
                        "cryptography",
                        "fastapi",
                        "uvicorn",
                        "httpx",
                        "iroh",
                        "deepseek_harness",
                        "cordate_executors",
                    ]
                },
                "binaries": {
                    name: bool(shutil.which(name))
                    for name in ["codex", "claude", "dsh"]
                },
                "online_services_tested": False,
            }
            if args.project:
                from .config import load_project

                config = load_project(args.project)
                result["project"] = {
                    "valid": True,
                    "participation": config.project.get("participation"),
                    "execution_source": config.raw["deployment"].get(
                        "execution_source"
                    ),
                }
                result["configured_commands"] = {
                    name: _configured_command(spec, config.root)
                    for name, spec in config.raw["executors"].items()
                    if spec["kind"] != "custom_api"
                }
            output(result)
        elif args.command == "workbench":
            from .web.home import run_workbench

            port = args.port if args.port is not None else (8766 if args.developer else 8764)
            if args.open_browser and not args.developer:
                raise ResearchError("invalid_arguments", text("--open-browser 需要同时指定 --developer",
                                                              "--open-browser requires --developer."))
            if args.open_browser:
                run_workbench(port, developer=True, open_browser=True)
            elif args.developer:
                run_workbench(port, developer=True)
            else:
                run_workbench(port)
        elif args.command in {"run", "serve"}:
            from .app import Node
            from .web.server import create_app
            import uvicorn

            import socket
            from contextlib import nullcontext

            from .network_card import require_open
            _with_card(args,lambda fields,defaults:require_open(args.project,fields,use_defaults=defaults),text)
            # For a web-created node, reserve a free port until the server takes ownership.
            family = socket.AF_INET6 if ":" in args.host else socket.AF_INET
            with (socket.create_server((args.host, 0), family=family) if args.port == 0 else nullcontext()) as listener:
                port = listener.getsockname()[1] if listener else args.port
                base = _secure_url(args.public_url or f"http://127.0.0.1:{port}")
                node = Node(args.project, mcp_endpoint=base + "/mcp", auto_drive=not args.no_auto_drive, open_idle=args.open_idle)
                local_view = args.host in {"127.0.0.1", "::1", "localhost"} and not args.public_url
                app = create_app(node, allowed_origins=[base], local_view=local_view)
                credential = args.project.resolve() / '.cordate' / 'operator.token'
                print(text(f"工作台: {base}\n操作员凭证文件: {credential}",
                           f"Workbench: {base}\nOperator credential file: {credential}"), file=sys.stderr)
                server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=port, log_level="info",
                                                        access_log=False, proxy_headers=not local_view))
                server.run(sockets=[listener] if listener else None)
                if not server.started:
                    raise ResearchError("node_start_failed", text("节点未完成启动", "The node did not finish starting."))
        elif args.command == "demo":
            from .demo import run_demo

            output(asyncio.run(run_demo(args.workspace)))
        elif args.command == "mcp-proxy":
            from .host import run_stdio_proxy

            _secure_url(args.url)
            token = args.token_file.read_text(encoding="utf-8").strip()
            asyncio.run(run_stdio_proxy(args.url, token, timeout=args.timeout))
    except ResearchError as exc:
        print(json.dumps({"error": operator_error(exc, text)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except ImportError as exc:
        print(text(f"缺少可选依赖：{exc}。请按README安装对应依赖组。",
                   f"Missing optional dependency: {exc}. Follow the README to install the required extras."), file=sys.stderr)
        return 2
    except (OSError, ValueError, asyncio.TimeoutError) as exc:
        print(
            json.dumps(
                {
                    "error": {
                        "code": "command_failed",
                        "message": text("命令未完成", "The command did not complete."),
                        "reason": type(exc).__name__,
                    }
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
