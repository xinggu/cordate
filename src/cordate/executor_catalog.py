"""Read-only discovery of the execution software and its model metadata on this node."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile


from .errors import ResearchError

KINDS = ("codex", "claude", "deepseek_harness", "pi")


def cli_paths(kind):
    if kind not in ("codex", "claude"):
        return []
    candidates = [shutil.which(kind), Path.home()/".local/bin"/kind,
                  Path("/opt/homebrew/bin")/kind, Path("/usr/local/bin")/kind]
    from .config.sources import profile_library
    candidates.append(profile_library().parent/"executors"/kind/"node_modules/.bin"/(kind+".cmd" if os.name=="nt" else kind))
    if kind == "codex":
        for folder in (Path("/Applications"),Path.home()/"Applications"):
            candidates.append(folder/"ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
            for app in ("Codex.app", "ChatGPT Work.app"):
                candidates.append(folder/app/"Contents/Resources/codex")
    return list(dict.fromkeys(str(Path(p).absolute()) for p in candidates if p and Path(p).is_file() and os.access(p, os.X_OK)))


def bundled_harness():
    try:
        from deepseek_harness_runtime import resolve_bundled_launch_args
        args = resolve_bundled_launch_args()
        if args and shutil.which(args[0]) and importlib.util.find_spec("deepseek_harness"):
            return list(args)
    except (ImportError, OSError, ValueError, RuntimeError):
        pass
    return []


def inventory():
    bridge = importlib.util.find_spec("cordate_executors") is not None
    result = {kind:{"installed":bool(cli_paths(kind)),"adapter":bridge} for kind in ("codex","claude")}
    result["deepseek_harness"] = {"installed":bool(bundled_harness()), "adapter":bridge}
    ready = False
    if bridge:
        from cordate_executors.pi import installed
        ready = installed()
    result["pi"] = {"installed":ready, "adapter":bridge}
    return result


async def command_output(args, cwd, *, payload=None, env=None):
    proc = await asyncio.create_subprocess_exec(*args, cwd=cwd, env=env,
        stdin=asyncio.subprocess.PIPE if payload is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        data,_ = await asyncio.wait_for(proc.communicate(payload), 15)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
    if proc.returncode or len(data)>12*1024*1024:
        raise ValueError("model catalog unavailable")
    return data


def entries(rows):
    items = {}
    for row in rows:
        if not isinstance(row,dict):
            continue
        model = row.get("id")
        if (not isinstance(model,str) or not model or len(model)>256 or not model.isprintable()
                or model.lower() in {"auto","default","latest","unknown","your_model_id"}):
            continue
        levels = row.get("levels")
        levels = list(dict.fromkeys(v for v in levels if isinstance(v,str) and v and v.isprintable())) if isinstance(levels,list) else None
        items.setdefault(model, {"id":model,"levels":levels,"default":row.get("default") if levels and row.get("default") in levels else None})
    return list(items.values())


async def read_codex_directory(command, directory, env=None):
    args = [command, "debug", "models", "-c", 'model_provider="openai"']
    return json.loads(await command_output(args, directory, env=env))


async def read_claude_directory(command, directory, env=None):
    request = {"type":"control_request", "request_id":"catalog", "request":{"subtype":"initialize"}}
    args = [command, "--bare", "--print", "--verbose", "--input-format", "stream-json", "--output-format",
            "stream-json", "--tools", "", "--strict-mcp-config", "--setting-sources", ""]
    data = await command_output(args, directory, payload=(json.dumps(request)+"\n").encode(), env=env)
    return claude_models(data)


def codex_models(payload):
    if not isinstance(payload, dict):
        raise ValueError("invalid model catalog")
    return entries([{"id":m.get("slug"), "default":m.get("default_reasoning_level"),
                     "levels":[e.get("effort") for e in m["supported_reasoning_levels"] if isinstance(e,dict)]
                              if isinstance(m.get("supported_reasoning_levels"),list) else None}
                    for m in payload.get("models",[]) if isinstance(m,dict) and m.get("visibility","list")=="list"])


def claude_models(data):
    for line in data.splitlines():
        msg = json.loads(line)
        if isinstance(msg,dict) and msg.get("type")=="control_response" and msg.get("request_id",msg.get("response",{}).get("request_id"))=="catalog":
            rows = msg["response"].get("response",{}).get("models",[])
            return entries([{"id":r.get("resolvedModel") or r.get("value"),
                             "levels":[] if r.get("supportsEffort") is False else r.get("supportedEffortLevels")}
                            for r in rows if isinstance(r,dict) and (r.get("resolvedModel") or str(r.get("value","")).startswith("claude-"))])
    return []


def harness_models(schema):
    def literals(branch):
        if isinstance(branch,dict):
            if isinstance(branch.get("const"),str):
                yield branch["const"]
            for child in branch.get("anyOf",[]):
                yield from literals(child)
    # Cordis assigns generated $defs IDs. Match the provider's schema by its properties.
    for definition in schema.get("$defs",{}).values():
        for branch in [definition,*definition.get("anyOf",[])]:
            props=branch.get("properties",{})
            models=props.get("models",{}).get("default")
            if isinstance(models,list) and "reasoningEffort" in props:
                levels=list(literals(props["reasoningEffort"])) or None
                return entries([{**m,"levels":levels} for m in models])
    return []


def provider_models(doc, harness=()):
    if not isinstance(doc, dict):
        raise ValueError("invalid model catalog")
    local = {m["id"]:m for m in harness}
    rows = []
    for item in doc.get("data", []):
        if not isinstance(item, dict):
            continue
        effort = item.get("effort") if isinstance(item.get("effort"),dict) else {}
        model_id = item.get("id")
        previous = local.get(model_id, {})
        supported = effort.get("supported_levels")
        available = previous.get("levels")
        if isinstance(supported, list) and isinstance(available, list):
            levels = [v for v in available if v=="off" or v in supported]
        else:
            levels = supported if isinstance(supported,list) else available
        rows.append({"id":model_id,"levels":levels,"default":effort.get("default_level")})
    return entries(rows)


async def deepseek_account(binding, result):
    import httpx
    key = os.environ.get(binding.get("api_key_env","DEEPSEEK_API_KEY"))
    if not key:
        result["message"]="本机运行环境尚未设置此服务的 API 密钥。"
        return
    try:
        async with httpx.AsyncClient(timeout=5,follow_redirects=False) as client:
            response = await client.get("https://api.deepseek.com/models",headers={"Authorization":"Bearer "+key})
            response.raise_for_status()
            rows = provider_models(response.json(), result["models"])
        result.update(models=rows,source="DeepSeek 账号目录与本机 Harness")
    except (httpx.HTTPError, ValueError):
        result["message"]="未能读取账号目录，当前显示 Harness 内置目录。"


def documented_models():
    doc = json.loads(Path(__file__).with_name("model-capabilities.json").read_text(encoding="utf-8"))
    return doc["as_of"], {model:{"id":model, "levels":spec["levels"], "default":spec.get("default"),
                                 "reference":spec["source"]} for model,spec in doc["openai_responses"].items()}


async def discover(kind, binding, root, hosts=()):
    result={"models":[], "source":"", "message":""}
    if kind == "host":
        # A registered controller has one attested actual model; its other aliases are not admissions.
        by_model={}
        for host in hosts:
            if host.get("revoked"):continue
            caps=host.get("capabilities",{})
            levels=caps.get("reasoning_efforts") if caps.get("reasoning_effort") else []
            by_model.setdefault(host["model"],[]).append(levels)
        result.update(source="本节点注册的宿主",models=entries([{"id":m,"levels":
            [v for v in lists[0] if all(v in other for other in lists[1:])] if all(isinstance(x,list) for x in lists) else None}
            for m,lists in by_model.items()]))
    elif kind in ("codex","claude","deepseek_harness"):
        args=bundled_harness() if kind=="deepseek_harness" else cli_paths(kind)[:1]
        if not args:
            result["message"]="本节点未检测到此执行端。"
            return result
        custom=binding.get("command")
        if custom:
            path=Path(custom).expanduser()
            resolved=shutil.which(custom) if len(path.parts)==1 else str((Path(root)/path).resolve())
            trusted=bundled_harness()[:1] if kind=="deepseek_harness" else cli_paths(kind)
            if not resolved or Path(resolved).resolve() not in {Path(p).resolve() for p in trusted}:
                result["message"]="已配置自定义命令，未自动执行该命令读取目录。"
                return result
            args[0]=resolved
        with tempfile.TemporaryDirectory(prefix="research-models-") as temp:
            if kind=="codex":
                result.update(models=codex_models(await read_codex_directory(args[0],temp)),source="本机 Codex 模型目录")
            elif kind=="claude":
                result.update(models=await read_claude_directory(args[0],temp),source="本机 Claude Code 模型目录")
            else:
                if binding.get("provider","deepseek-official")!="deepseek-official" or binding.get("base_url","https://api.deepseek.com").rstrip("/") not in ("https://api.deepseek.com","https://api.deepseek.com/v1"):
                    result["message"]="自定义 Harness 服务未提供可核实的本机模型目录。"
                    return result
                output=await command_output([*args,"--profile","sdk-minimal","--dump-config-schema"],temp,
                                            env={**os.environ,"DSH_HOME":temp})
                result.update(models=harness_models(json.loads(output)),source="已安装的 DeepSeek Harness 内置目录")
                await deepseek_account(binding,result)
    elif kind == "pi":
        from cordate_executors.pi import NODE_REQUIREMENT, catalog, installed
        if not installed():
            result["message"] = f"首次运行将自动安装 Pi 并配置 Goal 模式。需要 {NODE_REQUIREMENT}、npm 和供应商凭证。"
        else:
            try:
                result.update(models=entries(await catalog(env={**os.environ,**binding["env"]}) if binding.get("env") else await catalog()), source="Pi 本机可用模型")
            except ResearchError as exc:
                if exc.code not in {"pi_node_version","pi_check_failed","executor_unavailable"}:
                    raise
                result["message"] = exc.message
    else:
        raise ResearchError("unknown_executor","未知的执行端")
    if not result["models"] and not result["message"]:
        result["message"]="该执行端尚未返回模型目录。"
    return result
