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


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def _choose_configuration(problem, flag):
    from .config.agent_profiles import project_preview

    preview = project_preview(problem)
    if not sys.stdin.isatty():
        return {"status": "needs_confirmation", **preview,
                "instruction": f"确认题面与方案后，用原命令加 {flag} <方案标识> 创建。"}
    print("题面：" + preview["problem"], file=sys.stderr)
    print("可选方案：" + "、".join(r["id"] for r in preview["choices"]), file=sys.stderr)
    default = preview["recommended"]
    hint = f"回车采用推荐方案 {default}，" if default else ""
    print(f"选择方案并确认创建（{hint}/cancel 取消）：", end="", flush=True, file=sys.stderr)
    line = sys.stdin.readline()
    if not line or line.strip() == "/cancel":
        raise ResearchError("cancelled", "已取消创建")
    choice = line.strip() or default
    if not choice:
        raise ResearchError("invalid_project", "请选择可用的智能体方案")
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


def _card_flags(command):
    for flag,label in (("display-name","节点名称"),("owner-name","联系人"),("owner-email","联系邮箱"),
                       ("owner-phone","联系电话"),("owner-wechat","微信号")):
        command.add_argument("--"+flag,help=label)
    command.add_argument("--use-default-profile",action="store_true",help="用本机默认名片补齐已有课题缺项")
    command.add_argument("--prompt-profile",action="store_true",help="在标准输入逐项补齐名片，然后继续原操作")


def _with_card(args, operation):
    from .network_card import CONTACTS,LABELS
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
                exc.details["continue"]="用原命令加缺项参数重试，或使用 --prompt-profile 在本次进程补齐"
                raise
            print(exc.message+"。名片将展示给同项目协作成员，输入 /cancel 取消。",file=sys.stderr)
            invalid=exc.details.get("invalid",{})
            needed=[*invalid,*(k for k in exc.details["missing"] if k not in invalid
                              and not (k=="contact" and set(invalid).intersection(CONTACTS)))]
            for key in needed:
                label=LABELS.get(key,{"owner_email":"联系邮箱","owner_phone":"联系电话","owner_wechat":"微信号"}.get(key,key))
                if key=="contact":
                    label+="，电话或微信可加“电话:”或“微信:”前缀"
                print(label+"：",file=sys.stderr,end="",flush=True)
                value=sys.stdin.readline()
                if not value or value.strip()=="/cancel":
                    raise ResearchError("cancelled","已取消原操作") from None
                value=value.strip()
                if key=="contact":
                    if value.startswith(("微信:","微信：")):
                        key,value="owner_wechat",value[3:]
                    elif value.startswith(("电话:","电话：")):
                        key,value="owner_phone",value[3:]
                    else:
                        key="owner_email" if "@" in value else "owner_phone" if any(c.isdigit() for c in value) and all(c in "+- ().0123456789" for c in value) else "owner_wechat"
                fields[key]=value


def parser():
    p = argparse.ArgumentParser(
        prog="cordate",
        description="Cordate · 配置驱动的长程科研智能体框架",
    )
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("plugin", help="启动本机科研工作台 MCP")
    folder=sub.add_parser("open-folder",help="在本机文件管理器中打开科研项目")
    folder.add_argument("project",help="本机项目标识、名称或已登记的项目路径")
    dirs = sub.add_parser("directories", help="管理本机智能体配置发现目录")
    dirs.add_argument("action", choices=["list","scan","add","remove","default"], nargs="?", default="list")
    dirs.add_argument("path", nargs="?")
    dirs.add_argument("--kind",choices=["projects","schemes"],default="schemes")
    home = sub.add_parser("workbench", help="启动独立的本机工作台首页")
    home.add_argument("--port",type=int)
    home.add_argument("--open-browser", action="store_true", help="启动开发者工作台后，在本机浏览器一次性登录")
    home.add_argument("--developer", action="store_true", help="启动限独立开发者凭证访问的本机提示词编辑页")
    layout = sub.add_parser("migrate-spaces", help="在停用的课题根目录内分开保存智能体配置、材料和状态")
    layout.add_argument("project",type=Path)
    layout.add_argument("--name")
    layout.add_argument("--key")
    usage = sub.add_parser("usage-cost", help="读取本课题本节点的模型用量及按官方 API 单价的费用范围")
    usage.add_argument("project", type=Path)
    usage.add_argument("--deepseek-currency", choices=("CNY","USD"), default="CNY")
    init = sub.add_parser("init", help="创建配置项目")
    init.add_argument("directory", type=Path)
    init.add_argument(
        "--template",
        help="指定内置、已登记或 user:<标识> 方案。省略时按题面推荐，数学题默认 Pharos",
    )
    init.add_argument("--problem", help="研究题面，用于写入新课题并推荐默认方案")
    init.add_argument("--project-id")
    init.add_argument("--node-id", default="node-a")
    init.add_argument(
        "--participation", choices=["single_node", "network"], default="single_node"
    )
    init.add_argument("--execution-source", choices=["host", "configured_executor"])
    init.add_argument(
        "--model", help="默认模型 ID；有固定审核模型的角色保留其配置"
    )
    init.add_argument("--executor", choices=["pi", "codex", "claude", "deepseek"])
    init.add_argument(
        "--lan", action="store_true", help="创建网络项目并关闭公共中继和公共地址发现"
    )
    init.add_argument(
        "--unbounded",
        action="store_true",
        help="明确将所有硬token/执行时间限额置null，适用于不支持硬边界的执行端",
    )
    invite = sub.add_parser("invite", help="从已运行节点导出含原发布包的加入信息")
    invite.add_argument("--url", required=True)
    invite.add_argument("--token-file", type=Path, required=True)
    invite.add_argument("--node-id")
    invite.add_argument("--endpoint-public")
    invite.add_argument("--output", type=Path, required=True)
    mint = sub.add_parser("join-token", help="生成可分享的网络加入 token，默认允许 100 个节点")
    mint.add_argument("--url", required=True)
    mint.add_argument("--token-file", type=Path, required=True, help="发布者节点的操作员凭证文件")
    mint.add_argument("--max-nodes", type=int, default=100)
    access = mint.add_mutually_exclusive_group(required=True)
    access.add_argument("--trusted-replica", action="store_true", help="依照智能体配置原有权限运行，不附加 token 权限上限")
    access.add_argument("--role", action="append", help="允许执行的角色，可重复指定，材料权限随角色合并")
    access.add_argument("--policy", type=Path, help="从 JSON 的 roles 列表授权；旧文件中的 materials 仅可收窄权限")
    join = sub.add_parser(
        "join", help="核验邀请与原发布包，创建本地节点配置；不立即启动工作"
    )
    join.add_argument("join_file", nargs="?", type=Path, help="旧式邀请文件")
    join.add_argument("--token", nargs="?", const="-", metavar="TOKEN",
                      help="共享加入 token，值为 - 时从终端或标准输入读取")
    join.add_argument("directory", type=Path)
    join.add_argument("--node-id", required=True)
    for command in (init,join):
        _card_flags(command)
    join.add_argument(
        "--execution-source", choices=["host", "configured_executor"], default="host"
    )
    join.add_argument("--executor", choices=["pi", "codex", "claude", "deepseek"])
    join.add_argument("--model", help="本节点的实际模型；仍必须符合发布者角色模型策略")
    join.add_argument("--lan", action="store_true")
    join.add_argument(
        "--endpoint-key", type=Path, help="已有0600身份私钥，仅用于匹配绑定公钥的邀请"
    )
    login = sub.add_parser(
        "login", help="通过官方SIWC浏览器授权保存本地ChatGPT计划账户"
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
        help="将授权URL保存为0600文件，手动在同一台机器打开",
    )
    accounts = sub.add_parser(
        "accounts", help="列出已登记账户，或清除选定账户的本地授权"
    )
    accounts.add_argument(
        "--directory",
        type=Path,
        default=Path.home() / ".config" / "cordate" / "accounts",
    )
    accounts.add_argument("--sign-out", metavar="ACCOUNT_ID")
    host = sub.add_parser(
        "host-register", help="由操作员登记可信宿主控制器，并将host凭证写入私有文件"
    )
    host.add_argument("--url", required=True)
    host.add_argument("--token-file", type=Path, required=True)
    host.add_argument("--name", required=True)
    host.add_argument("--model", required=True)
    host.add_argument(
        "--capabilities",
        type=Path,
        required=True,
        help="可信控制器测得的能力JSON，不能来自模型文本",
    )
    host.add_argument("--output", type=Path, required=True)
    validate = sub.add_parser("validate", help="校验完整配置而不启动模型或网络")
    validate.add_argument("project", type=Path)
    doctor = sub.add_parser("doctor", help="检查安装与本地执行端，不发起收费API调用")
    doctor.add_argument("project", type=Path, nargs="?")
    run = sub.add_parser("run", aliases=["serve"], help="启动项目、网页与宿主接口")
    _card_flags(run)
    run.add_argument("--open-idle", action="store_true", help="打开已保存课题并等待开始研究")
    run.add_argument("project", type=Path)
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=8765)
    run.add_argument(
        "--public-url", help="由你部署的反向代理公开地址，用于MCP连接与Origin校验"
    )
    run.add_argument("--no-auto-drive", action="store_true")
    project=sub.add_parser("project",help="管理工作台的本机课题")
    project.add_argument("action",choices=["list","create","join","open","start","resume","pause"])
    project.add_argument("selection",nargs="?",default="")
    project.add_argument("--configuration",default="")
    project.add_argument("--problem",default="")
    project.add_argument("--token",default="")
    project.add_argument("--parent")
    project.add_argument("--request-id",default="")
    _card_flags(project)
    demo = sub.add_parser("demo", help="运行无需凭证的真实核心流程演示；不调用语言模型")
    demo.add_argument("--workspace", type=Path, default=Path("workspace/demo"))
    proxy = sub.add_parser("mcp-proxy", help="将执行级HTTP工具接入支持stdio MCP的宿主")
    proxy.add_argument("--url", required=True)
    proxy.add_argument("--token-file", type=Path, required=True)
    proxy.add_argument("--timeout", type=float, default=120)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "plugin":
            from .workbench_plugin import main as plugin_main
            plugin_main()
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
                        configuration = _choose_configuration(args.problem, "--configuration")
                        if isinstance(configuration, dict):
                            return configuration
                    return asyncio.run(manage_project(args.action, args.selection, configuration, args.problem,
                        args.token, args.request_id, parent=args.parent, node_profile=fields, use_defaults=defaults))
                result=_with_card(args,run_project_action)
                output(result)
        elif args.command == "init":
            from .scaffold import initialize_project

            from .network_card import require
            card=_with_card(args,lambda fields,defaults:require(supplied=fields,use_defaults=defaults)) if args.lan or args.participation=="network" else None
            if args.problem and not args.template:
                args.template = _choose_configuration(args.problem, "--template")
                if isinstance(args.template, dict):
                    output(args.template)
                    return
            config = initialize_project(
                args.directory,node_profile=card,
                template=args.template,
                problem=args.problem,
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
                    "next": "配置执行端凭证后 cordate run " + str(config.root),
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
            card=_with_card(args,lambda fields,defaults:require(supplied=fields,use_defaults=defaults))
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
                        token = getpass("加入 token: ")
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
                        "请在此机器的浏览器打开私有文件内的授权URL：" + str(path),
                        file=sys.stderr,
                    )

            else:
                print(
                    "正在打开浏览器进行授权；账户令牌不会输出到终端。", file=sys.stderr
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
                raise ResearchError("invalid_arguments", "--open-browser 需要同时指定 --developer")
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
            _with_card(args,lambda fields,defaults:require_open(args.project,fields,use_defaults=defaults))
            # For a web-created node, reserve a free port until the server takes ownership.
            family = socket.AF_INET6 if ":" in args.host else socket.AF_INET
            with (socket.create_server((args.host, 0), family=family) if args.port == 0 else nullcontext()) as listener:
                port = listener.getsockname()[1] if listener else args.port
                base = _secure_url(args.public_url or f"http://127.0.0.1:{port}")
                node = Node(args.project, mcp_endpoint=base + "/mcp", auto_drive=not args.no_auto_drive, open_idle=args.open_idle)
                local_view = args.host in {"127.0.0.1", "::1", "localhost"} and not args.public_url
                app = create_app(node, allowed_origins=[base], local_view=local_view)
                print(f"工作台: {base}\n操作员凭证文件: {args.project.resolve() / '.cordate' / 'operator.token'}",
                      file=sys.stderr)
                server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=port, log_level="info",
                                                        access_log=False, proxy_headers=not local_view))
                server.run(sockets=[listener] if listener else None)
                if not server.started:
                    raise ResearchError("node_start_failed", "节点未完成启动")
        elif args.command == "demo":
            from .demo import run_demo

            output(asyncio.run(run_demo(args.workspace)))
        elif args.command == "mcp-proxy":
            from .host import run_stdio_proxy

            _secure_url(args.url)
            token = args.token_file.read_text(encoding="utf-8").strip()
            asyncio.run(run_stdio_proxy(args.url, token, timeout=args.timeout))
    except ResearchError as exc:
        print(json.dumps({"error": exc.to_dict()}, ensure_ascii=False), file=sys.stderr)
        return 2
    except ImportError as exc:
        print(f"缺少可选依赖：{exc}。请按README安装对应依赖组。", file=sys.stderr)
        return 2
    except (OSError, ValueError, asyncio.TimeoutError) as exc:
        print(
            json.dumps(
                {
                    "error": {
                        "code": "command_failed",
                        "message": "命令未完成",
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
