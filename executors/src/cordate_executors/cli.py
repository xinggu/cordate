"""Real JSONL subprocess bridges for Codex exec and Claude Code print mode.

Commands use argument vectors, a private working directory, native tool filtering,
and only the execution-scoped research MCP server. A reaped process is an exited
worker even when its business result or final usage is missing. Missing usage is
reported separately and retains its budget reservation for later reconciliation.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import tempfile
import time
from uuid import uuid4
from pathlib import Path

from cordate.errors import ResearchError
from cordate.pricing import claude_meter, openai_meter, record_request
from cordate.util import digest
from .base import Adapter, capabilities, fixed_model, tool_name


class CLIAdapter(Adapter):
    executable = ""

    def __init__(self, config, *, process_factory=None):
        self.config = dict(config)
        self.options = config.get("options", {})
        self.command = config.get("command", self.executable)
        if (not process_factory and "command" not in config and self.executable in {"codex","claude"}
                and not shutil.which(self.executable)):
            from cordate.executor_catalog import cli_paths
            self.command = next(iter(cli_paths(self.executable)), self.executable)
        if not isinstance(self.command, str):
            raise ResearchError(
                "executor_configuration", "CLI command must be one executable path"
            )
        self.process_factory = process_factory or asyncio.create_subprocess_exec
        self._test_transport = process_factory is not None
        self._processes = {}
        self._capabilities = None

    async def capabilities(self):
        if self._capabilities is not None:
            return dict(self._capabilities)
        found = self._test_transport or shutil.which(self.command)
        caps = capabilities(
            available=bool(found),
            reason="Install the configured " + self.executable + " executable",
            resume_session=True,
            reasoning_effort=True,
            tools=True,
            usage_tokens=True,
            context_isolation=self.executable != "codex",
            host_environment=self.executable == "claude",
            separate_system_prompt=self.executable in {"claude", "codex"},
        )
        if self.executable == "codex":
            caps["limitations"] = {
                "context_isolation": "Stock codex exec cannot expose the internal ToolPolicy allowlist; built-in apply_patch/additional tools cannot all be removed through the documented CLI flags"
            }
        if found and not self._test_transport:
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.command,
                    "--version",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await asyncio.wait_for(proc.communicate(), 15)
                caps["version"] = stdout.decode(errors="replace").strip()[:128]
                if proc.returncode != 0:
                    caps.update(available=False, reason="CLI version probe failed")
                elif self.executable == "claude":
                    match = re.search(r"(\d+)\.(\d+)\.(\d+)", caps["version"])
                    if not match or tuple(map(int, match.groups())) < (2, 1, 268):
                        caps.update(
                            available=False,
                            reason="Claude bridge requires version 2.1.268+ for the documented isolated print-mode contract",
                        )
            except (OSError, asyncio.TimeoutError):
                caps.update(available=False, reason="CLI probe failed or timed out")
                if proc is not None and proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        self._capabilities = caps
        return dict(caps)

    def build_command(self, spec, context, directory):
        raise ResearchError("executor_configuration", "Unknown CLI protocol")

    async def preflight(self, model):
        model = fixed_model(model)
        caps = await self.capabilities()
        # This trusted bridge always passes --model explicitly and never enables
        # a fallback model. It attests its launch contract, not provider weights.
        return {
            **caps,
            "model_admission": {
                "model": model,
                "source": "cli:" + self.executable,
                "selection": "pinned_backend",
            },
        }

    def parse_event(self, event, aggregate):
        raise ResearchError("executor_configuration", "Unknown CLI protocol")

    def stdin_message(self, spec):
        return spec["prompt"].encode() + b"\n"

    def record_meter(self, event, aggregate, context, spec):
        kind = event.get("type")
        if self.executable == "codex":
            if kind in {"turn.completed", "turn.failed"}:
                record_request(context.store, spec, "cli-turn", openai_meter(event.get("usage")), single=False)
            return
        messages = aggregate.setdefault("billing_messages", {})
        msg = event.get("message") or {}
        if kind == "assistant" and msg.get("id") and msg.get("model"):
            detail = claude_meter(msg.get("usage"))
            if detail:
                messages[msg["id"]] = (msg["model"],detail)
                record_request(context.store,spec,msg["id"],detail,model=msg["model"])
        if kind != "result":
            return
        for model, raw in (event.get("modelUsage") or {}).items():
            detail = claude_meter({out:raw.get(src) for out,src in (
                ("input_tokens","inputTokens"),("output_tokens","outputTokens"),
                ("cache_creation_input_tokens","cacheCreationInputTokens"),("cache_read_input_tokens","cacheReadInputTokens"))})
            if not detail:
                continue
            seen = {k:v for k,(m,v) in messages.items() if m==model}
            if seen and all(sum(v.get(k,0) for v in seen.values())==detail[k] for k in ("input","output","cached","written")):
                continue
            with context.store.transaction():
                for mid in seen:
                    context.store.delete_local("model_usage",digest([spec["execution_id"],mid]))
                record_request(context.store,spec,["cli-model",model],detail,model=model,single=False)
        if not messages and not event.get("modelUsage"):
            record_request(context.store,spec,"cli-turn",claude_meter(event.get("usage")),single=False)

    async def run(self, spec, context):
        if spec["mode"] != "single_round":
            raise ResearchError(
                "capability_mismatch",
                "CLI print/exec bridge does not expose native goal",
            )
        if spec.get("tools") and (not context.mcp_endpoint or not context.mcp_token):
            raise ResearchError(
                "mcp_unavailable",
                "Execution-scoped MCP endpoint and bearer are required",
            )
        directory = Path(context.work_directory)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        start = time.monotonic()
        aggregate = {
            "session_id": spec["session"].get("id"),
            "tokens": None,
            "output": "",
            "terminal": False,
            "reason": "unknown",
        }
        environment = dict(os.environ)
        environment.update({k: str(v) for k, v in self.config.get("env", {}).items()})
        environment.update({str(k): str(v) for k, v in (spec.get("env") or {}).items()})
        environment["CORDATE_EXECUTION_TOKEN"] = context.mcp_token or ""
        env_extra, command, cleanup = self.build_command(spec, context, directory)
        environment.update(env_extra)
        process = None
        stderr_task = None

        async def drain_error():
            # Keep a bounded diagnostic tail without mixing it into model output.
            tail = b""
            while True:
                chunk = await process.stderr.read(4096)
                if not chunk:
                    break
                tail = (tail + chunk)[-16384:]
            return tail.decode(errors="replace")

        try:
            try:
                process = await self.process_factory(
                    *command,
                    cwd=str(directory),
                    env=environment,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=(os.name != "nt"),
                    limit=4 * 1024 * 1024,
                )
            except OSError as exc:
                return {
                    "reason": "not_started",
                    "ended_confirmed": True,
                    "usage": {"tokens": 0, "execution_seconds": 0},
                    "error": {"code": "process_launch", "message": type(exc).__name__},
                }
            self._processes[spec["execution_id"]] = process
            await context.emit(
                {
                    "type": "started",
                    "handle": {"pid": process.pid, "executor": self.executable},
                }
            )
            stderr_task = asyncio.create_task(drain_error())
            process.stdin.write(self.stdin_message(spec))
            await process.stdin.drain()
            process.stdin.close()
            while True:
                line = await process.stdout.readline()
                if not line:
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    raise ResearchError(
                        "executor_protocol",
                        "CLI stdout is not the required JSONL protocol",
                    )
                outputs = self.parse_event(event, aggregate)
                self.record_meter(event, aggregate, context, spec)
                for output in outputs:
                    await context.emit({"type": "output", "text": output})
            exit_code = await process.wait()
            error_tail = await stderr_task
            # Do not expose stderr, which may contain credentials/headers from the external CLI.
            context.store.put_local(
                "executor_diagnostics",
                spec["execution_id"],
                {
                    "exit_code": exit_code,
                    "stderr_present": bool(error_tail),
                    "terminal_event": aggregate["terminal"],
                },
            )
            if not aggregate["terminal"] or aggregate["tokens"] is None:
                return {
                    "reason": "failed" if exit_code else "unknown",
                    "ended_confirmed": True,
                    "usage": None,
                    "output": aggregate["output"],
                    "session_id": aggregate["session_id"],
                    "error": {
                        "code": "usage_unknown",
                        "message": "CLI process exited; final usage or result was not reported",
                    },
                    "exit_code": exit_code,
                    "measured_execution_seconds": time.monotonic() - start,
                }
            return {
                "reason": aggregate["reason"],
                "output": aggregate["output"],
                "session_id": aggregate["session_id"],
                "ended_confirmed": True,
                "usage": {
                    "tokens": aggregate["tokens"],
                    "execution_seconds": time.monotonic() - start,
                },
            }
        except Exception as exc:
            # A protocol/transport exception is separate from process lifetime.
            # Reap the owned process before certifying that this worker exited.
            if process is not None:
                if process.returncode is None:
                    await self._terminate(process)
                if process.returncode is not None:
                    return {
                        "reason": "failed",
                        "ended_confirmed": True,
                        "usage": None,
                        "output": aggregate["output"],
                        "session_id": aggregate["session_id"],
                        "exit_code": process.returncode,
                        "error": (
                            exc.to_dict()
                            if isinstance(exc, ResearchError)
                            else {
                                "code": "executor_error",
                                "message": type(exc).__name__,
                            }
                        ),
                        "measured_execution_seconds": time.monotonic() - start,
                    }
            raise
        finally:
            self._processes.pop(spec["execution_id"], None)
            if process is not None and process.returncode is None:
                await self._terminate(process)
            if stderr_task is not None:
                if not stderr_task.done():
                    stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)
            for path in cleanup:
                try:
                    Path(path).unlink()
                except FileNotFoundError:
                    pass

    @staticmethod
    async def _terminate(process):
        async def signal_child(force):
            try:
                if os.name != "nt":
                    os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
                elif force:
                    process.kill()
                else:
                    process.terminate()
            except (ProcessLookupError, PermissionError) as exc:
                # An exiting group can already refuse signals while asyncio still
                # awaits its exit notification. Only a real wait proves it ended.
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except asyncio.TimeoutError:
                    raise exc

        if process.returncode is None:
            await signal_child(False)
            try:
                await asyncio.wait_for(process.wait(), 5)
            except asyncio.TimeoutError:
                await signal_child(True)
                await process.wait()

    async def cancel(self, execution_id):
        process = self._processes.get(execution_id)
        if not process:
            return False
        await self._terminate(process)
        return True

    async def close(self):
        for execution_id in list(self._processes):
            await self.cancel(execution_id)


class CodexAdapter(CLIAdapter):
    executable = "codex"

    def build_command(self, spec, context, directory):
        cmd = [
            self.command,
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
        ]
        # shell_tool controls exposure of both shell and unified execution; view_image
        # is separately gated. Read-only is an additional write guard, not a read ACL.
        overrides = {
            "sandbox_mode": "read-only",
            "approval_policy": "never",
            "project_doc_max_bytes": 0,
            "web_search": "disabled",
            "features.shell_tool": False,
            "features.view_image": False,
            "features.multi_agent": False,
            "features.apps": False,
            "features.hooks": False,
            "features.remote_plugin": False,
            "features.memories": False,
        }
        if spec.get("reasoning_effort"):
            overrides["model_reasoning_effort"] = spec["reasoning_effort"]
        if spec.get("system_prompt"):
            overrides["developer_instructions"] = spec["system_prompt"]
        for key, value in overrides.items():
            cmd += ["-c", key + "=" + json.dumps(value)]
        if spec.get("model"):
            cmd += ["--model", spec["model"]]
        if spec.get("tools"):
            for key, value in {
                "url": context.mcp_endpoint,
                "bearer_token_env_var": "CORDATE_EXECUTION_TOKEN",
                "required": True,
                "enabled_tools": [
                    tool_name(d.get("id", d["name"])) for d in spec["tools"]
                ],
            }.items():
                cmd += ["-c", "mcp_servers.research." + key + "=" + json.dumps(value)]
        if spec["session"]["action"] == "resume":
            cmd += ["resume", spec["session"]["id"]]
        cmd += ["-"]
        return {}, cmd, []

    def parse_event(self, event, aggregate):
        kind = event.get("type")
        outputs = []
        if kind == "thread.started":
            aggregate["session_id"] = event.get("thread_id")
        elif (
            kind == "item.completed"
            and event.get("item", {}).get("type") == "agent_message"
        ):
            value = event["item"].get("text", "")
            aggregate["output"] = value
            outputs.append(value)
        elif kind == "turn.completed":
            usage = event.get("usage", {})
            if "input_tokens" in usage and "output_tokens" in usage:
                aggregate["tokens"] = usage["input_tokens"] + usage["output_tokens"]
            aggregate.update(terminal=True, reason="completed")
        elif kind == "turn.failed":
            aggregate.update(terminal=True, reason="failed")
            usage = event.get("usage")
            if usage and "input_tokens" in usage and "output_tokens" in usage:
                aggregate["tokens"] = usage["input_tokens"] + usage["output_tokens"]
        return outputs


class ClaudeAdapter(CLIAdapter):
    executable = "claude"

    async def preflight(self, model):
        report = await super().preflight(model)
        if not report["available"] or self._test_transport:
            return report
        if not hasattr(self, "_model_efforts"):
            from cordate.executor_catalog import read_claude_directory
            try:
                with tempfile.TemporaryDirectory(prefix="research-claude-models-") as directory:
                    models = await read_claude_directory(self.command, directory, {**os.environ, **self.config.get("env", {})})
                self._model_efforts = {row["id"]:row["levels"] for row in models}
            except (TimeoutError, OSError, ValueError, KeyError, TypeError):
                return report
        levels = self._model_efforts.get(model)
        if levels is not None:
            report.update(reasoning_effort=bool(levels), reasoning_efforts=levels)
        return report

    def stdin_message(self, spec):
        # Give the first user message a durable identity as well as its answer.
        message = {
            "type": "user",
            "uuid": str(uuid4()),
            "session_id": spec["session"].get("id", ""),
            "parent_tool_use_id": None,
            "message": {"role": "user", "content": spec["prompt"]},
        }
        return (json.dumps(message, ensure_ascii=False) + "\n").encode()

    def build_command(self, spec, context, directory):
        environment = spec.get("environment") or "isolated"
        if environment not in {"isolated", "host"}:
            raise ResearchError(
                "executor_configuration", "Unsupported execution environment"
            )
        host = environment == "host"
        # Keep --bare in both environments: it preserves the documented
        # authentication and explicit-context contract. Host mode enables the
        # native built-in tool set and bypasses permission prompts so
        # unattended runs are not blocked, while still loading only the
        # execution-scoped research MCP server.
        cmd = [
            self.command,
            "--print",
            "--bare",
            "--tools",
            "default" if host else "",
            "--strict-mcp-config",
            "--permission-mode",
            "bypassPermissions" if host else "dontAsk",
            "--input-format",
            "stream-json",
            "--replay-user-messages",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-chrome",
            "--disable-slash-commands",
            "--system-prompt-snapshot",
            "off",
        ]
        if spec.get("model"):
            cmd += ["--model", spec["model"]]
        if spec.get("reasoning_effort"):
            cmd += ["--effort", spec["reasoning_effort"]]
        servers = {}
        if spec.get("tools"):
            servers["research"] = {
                "type": "http",
                "url": context.mcp_endpoint,
                "headers": {"Authorization": "Bearer " + context.mcp_token},
            }
            cmd += [
                "--allowedTools",
                ",".join(
                    "mcp__research__" + tool_name(d.get("id", d["name"]))
                    for d in spec["tools"]
                ),
            ]
        fd, path = tempfile.mkstemp(
            prefix="research-mcp-", suffix=".json", dir=directory
        )
        with os.fdopen(fd, "w") as f:
            json.dump({"mcpServers": servers}, f)
        cmd += ["--mcp-config", path]
        cleanup = [path]
        if spec.get("system_prompt"):
            try:
                fd, instructions = tempfile.mkstemp(prefix="research-instructions-", suffix=".md", dir=directory)
                cleanup.append(instructions)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(spec["system_prompt"])
                cmd += ["--append-system-prompt-file", instructions]
            except BaseException:
                for name in cleanup:
                    Path(name).unlink(missing_ok=True)
                raise
        if spec["session"]["action"] == "resume":
            cmd += ["--resume", spec["session"]["id"]]
        return {}, cmd, cleanup

    def parse_event(self, event, aggregate):
        outputs = []
        if event.get("session_id"):
            aggregate["session_id"] = event["session_id"]
        if event.get("type") == "assistant":
            for content in event.get("message", {}).get("content", []):
                if content.get("type") == "text":
                    outputs.append(content.get("text", ""))
        if event.get("type") == "result":
            usage = event.get("usage")
            if usage and "input_tokens" in usage and "output_tokens" in usage:
                aggregate["tokens"] = sum(
                    usage.get(k, 0)
                    for k in (
                        "input_tokens",
                        "output_tokens",
                        "cache_creation_input_tokens",
                        "cache_read_input_tokens",
                    )
                )
            aggregate["output"] = event.get(
                "structured_output", event.get("result", "")
            )
            aggregate["terminal"] = True
            aggregate["reason"] = "failed" if event.get("is_error") else "completed"
            if event.get("subtype") in {"error_max_turns", "error_max_budget_usd"}:
                aggregate["reason"] = "limit"
        return outputs
