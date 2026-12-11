"""Prepare and verify executor software in the environment of the actual local node."""

import asyncio
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

from . import executor_catalog
from .config.sources import profile_library
from .errors import ResearchError
from .util import await_owned

PACKAGES = {"codex": "@openai/codex", "claude": "@anthropic-ai/claude-code"}
DOCS = {
    "codex": "https://developers.openai.com/codex/cli/",
    "claude": "https://code.claude.com/docs/en/setup",
    "deepseek_harness": "https://deepseek-harness.github.io/",
    "pi": "https://docs.pi.dev/latest/providers",
}


def _install(args):
    with tempfile.TemporaryDirectory() as cwd:
        result = subprocess.run(
            args,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=600,
            check=False,
        )
    if result.returncode:
        raise ResearchError("installation_failed", "依赖安装失败，请检查节点网络和软件包管理器")


def _ensure_adapter(kind):
    from importlib import util, invalidate_caches

    deepseek = kind == "deepseek_harness"
    if util.find_spec("cordate_executors") and (not deepseek or executor_catalog.bundled_harness()):
        return
    from . import __version__

    checkout = Path(__file__).resolve().parents[2] / "executors"
    package = str(checkout) if (checkout / "pyproject.toml").is_file() else "cordate-executors"
    if deepseek:
        package += "[deepseek]"
    if not (checkout / "pyproject.toml").is_file():
        package += "==" + __version__
    _install([sys.executable, "-m", "pip", "install", package])
    invalidate_caches()


async def configure(kind, action="check", provider="openai", model="", *, binding=None, root=None):
    binding = binding or {}
    root = Path(root or Path.home())
    env = {**os.environ, **binding.get("env", {})}
    if kind not in executor_catalog.KINDS or action not in {"check", "setup", "login"}:
        raise ResearchError("invalid_executor", "请选择受支持的执行端和操作")
    if not isinstance(provider, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,95}", provider):
        raise ResearchError("invalid_provider", "供应商标识无效")
    if action == "setup":
        await await_owned(asyncio.create_task(asyncio.to_thread(_ensure_adapter, kind)))
    inventory = await asyncio.to_thread(executor_catalog.inventory)
    result = {"executor": kind, "documentation": DOCS[kind], **inventory[kind]}
    if not result["adapter"]:
        return {**result, "state": "缺少框架适配器", "next_action": "setup"}
    if kind == "pi":
        from cordate_executors import pi

        try:
            node = await asyncio.to_thread(pi._compatible_node, env, root)
        except ResearchError as exc:
            return {
                **result,
                "state": "需要 Node.js",
                "requirement": pi.NODE_REQUIREMENT,
                "issue": exc.message,
            }
        result.update(
            node=node, npm=bool(shutil.which("npm")), pi_version=pi.PI_VERSION, goal_version=pi.GOAL_VERSION
        )
        if action == "setup":
            await await_owned(
                asyncio.create_task(asyncio.to_thread(pi.ensure_runtime, verify=True, env=env, cwd=root))
            )
        directory = pi.runtime_directory()
        result["installed"] = pi.installed(directory)
        if not result["installed"]:
            return {**result, "state": "Pi 或 Goal 尚未安装", "next_action": "setup"}
        result["goal_verified"] = await asyncio.to_thread(pi._loads_runtime, directory, node)
        if not result["goal_verified"]:
            return {**result, "state": "Goal 加载检查未通过", "next_action": "setup"}
        cli = [node, str(directory / "node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js")]
        with tempfile.TemporaryDirectory() as cwd:
            probe = await asyncio.to_thread(
                subprocess.run,
                [*cli, "auth", "check", "--provider", provider, "--json"],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        try:
            result["account_ready"] = json.loads(probe.stdout)["status"] == "ready" and probe.returncode == 0
        except (ValueError, KeyError, TypeError):
            result["account_ready"] = False
        if not result["account_ready"]:
            login = [*cli, "auth", "login", provider]
            if "PI_CODING_AGENT_DIR" in env:
                login = ["env", "PI_CODING_AGENT_DIR=" + env["PI_CODING_AGENT_DIR"], *login]
            result.update(
                state="等待账号授权", provider=provider, login_command=shlex.join(login), next_action="login"
            )
            if action == "login" and sys.platform == "darwin":
                # The interactive login and credentials stay in the owner's terminal.
                script = 'on run argv\ntell application "Terminal"\nactivate\ndo script (item 1 of argv)\nend tell\nend run'
                proc = await asyncio.create_subprocess_exec(
                    "osascript",
                    "-e",
                    script,
                    shlex.join(login),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                result["login_opened"] = await proc.wait() == 0
            return result
    elif kind in PACKAGES and not result["installed"] and action == "setup":
        npm = shutil.which("npm")
        if not npm:
            return {**result, "state": "缺少 npm", "next_action": "按官方文档安装 CLI 或安装 npm 后重试"}
        prefix = profile_library().parent / "executors" / kind
        await await_owned(
            asyncio.create_task(
                asyncio.to_thread(_install, [npm, "install", "--prefix", str(prefix), PACKAGES[kind]])
            )
        )
        result["installed"] = bool(executor_catalog.cli_paths(kind))
    if not result["installed"]:
        return {**result, "state": "执行端未安装", "next_action": "setup"}
    discovery = await executor_catalog.discover(kind, binding, root)
    models = discovery["models"]
    if kind == "pi":
        models = [m for m in models if m["id"].startswith(provider + "/")]
    result.update(
        models=models,
        catalog_note=discovery["message"],
        state="模型目录已读取" if models else "需要检查账号或目录",
    )
    if kind == "deepseek_harness" and not env.get(binding.get("api_key_env", "DEEPSEEK_API_KEY")):
        result.update(
            state="需核对 DeepSeek 凭证",
            credential_hint="在节点环境配置 DEEPSEEK_API_KEY 或课题指定的凭证变量",
        )
    if kind == "deepseek_harness" and discovery["message"] and not result.get("credential_hint"):
        result.update(state="账号目录待核实", credential_hint=discovery["message"])
    if kind == "pi" and models:
        result["state"] = "已就绪"
    if model:
        from cordate_executors.driver import create_adapter

        if not any(m["id"] == model or (kind == "pi" and m["id"] == provider + "/" + model) for m in models):
            return {**result, "state": "型号未在当前节点目录中得到确认", "requested_model": model}
        if binding.get("command"):
            return {**result, "state": "已配置自定义命令，请在项目运行前预检中验证", "requested_model": model}
        spec = (
            dict(binding)
            if binding
            else {"kind": kind, **({"options": {"protocol": "app_server"}} if kind == "codex" else {})}
        )
        adapter = create_adapter(spec)
        try:
            caps = await adapter.preflight(model)
            result["model_check"] = {
                k: caps.get(k) for k in ("available", "context_isolation", "native_goal", "reasoning_efforts")
            }
            if (
                caps.get("available")
                and caps.get("context_isolation")
                and models
                and result.get("credential_hint") is None
            ):
                result["state"] = "已就绪"
            else:
                result["state"] = "模型或执行能力待配置"
        finally:
            await adapter.close()
    return result
