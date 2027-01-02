"""Bridge to the official deepseek-harness-sdk, including native /goal.

The SDK's minimal composition is extended explicitly with native goal packages.
In the isolated environment, filesystem/shell/directory tools are disabled and
the research MCP server supplies project tools; the host environment also
enables the native filesystem, shell, and working-directory tools. No
text-prompt loop emulates goal. A missing package, unsupported profile, or
incomplete provider usage is an explicit failure.

Sources: deepseek-ai/deepseek-harness/python/sdk/README.md,
packages/bundle/sdk-minimal/cordis.patch.yml, packages/goal/*,
packages/llm/token-meter/src/usage-projection.ts.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import importlib.util
import json
import os
import shutil
import time
import secrets
from pathlib import Path

import yaml

from cordate.errors import ResearchError
from cordate.pricing import meter as token_meter, record_request
from cordate.util import utc_now, digest, await_owned
from .harness_host import HarnessHost, execution_tools
from .base import Adapter, capabilities, fixed_model, source_url


def _environment(spec):
    environment = spec.get("environment") or "isolated"
    if environment not in {"isolated", "host"}:
        raise ResearchError(
            "executor_configuration", "Unsupported execution environment"
        )
    return environment


def _usage_in_stream(value):
    """Locate the last explicit usage object; never estimate from output text."""
    if isinstance(value, dict):
        if value.get("type") == "usage" and isinstance(value.get("usage"), dict):
            return value["usage"]
        for child in reversed(list(value.values())):
            result = _usage_in_stream(child)
            if result is not None:
                return result
    elif isinstance(value, list):
        for child in reversed(value):
            result = _usage_in_stream(child)
            if result is not None:
                return result
    return None


class UsageMeter:
    """Provider disjoint buckets, replacement reports, retries and compaction."""

    def __init__(self):
        self.values = {}
        self.retry = {}
        self.seen = set()
        self.missing = set()

    def add(self, session_id, event):
        seq = event.get("seq")
        if seq is not None:
            identity = (session_id, seq)
            if identity in self.seen:
                return
            self.seen.add(identity)
        kind = event.get("type")
        data = event.get("data", {})
        base = (session_id, data.get("turn"), data.get("step"))
        if kind == "llm/retry-started":
            self.retry[base] = self.retry.get(base, 0) + 1
            return
        if kind in {"assistant/message", "assistant/attempt"}:
            key = base + (self.retry.get(base, 0),)
            usage = data.get("usage") or _usage_in_stream(data.get("stream"))
        elif kind == "compaction/summary":
            key = (session_id, "compaction", data.get("compactionId", seq))
            usage = data.get("usage")
        else:
            return
        if not isinstance(usage, dict) or not {"inputTokens", "outputTokens"} <= set(
            usage
        ):
            self.missing.add(key)
            return
        values = [
            usage.get(k, 0)
            for k in (
                "inputTokens",
                "outputTokens",
                "cacheReadTokens",
                "cacheWriteTokens",
            )
        ]
        if any(type(v) is not int or v < 0 for v in values):
            self.missing.add(key)
            return
        total = sum(values)
        if usage.get("totalTokens") is not None and usage["totalTokens"] != total:
            self.missing.add(key)
            return
        self.values[key] = total
        self.missing.discard(key)
        uncached, output, cached, written = values
        return key, token_meter(total, input=uncached+cached+written, output=output,
                                cached=cached, written=written)

    def tokens(self):
        if self.missing or not self.values:
            raise ResearchError(
                "usage_unknown",
                "Harness has an unmetered model attempt; unknown cost cannot be zeroed",
            )
        return sum(self.values.values())


class DeepSeekAdapter(Adapter):
    def __init__(self, config, *, harness_factory=None):
        self.config = dict(config)
        self.options = config.get("options", {})
        self.harness_factory = harness_factory
        self._active = {}
        self._shutdowns = {}
        self._hosts = {}
        self._host_lock = asyncio.Lock()
        self._shared = {}
        self._closing = False
        self._runs = {}
        self._stop_requests = set()

    async def capabilities(self):
        installed = (
            self.harness_factory is not None
            or importlib.util.find_spec("deepseek_harness") is not None
        )
        credential = bool(
            os.environ.get(self.config.get("api_key_env", "DEEPSEEK_API_KEY"))
        )
        available = installed and (credential or self.harness_factory is not None)
        return capabilities(
            available=available,
            reason="Install deepseek-harness-sdk and set the configured DeepSeek API key",
            native_goal=True,
            separate_system_prompt=True,
            resume_session=True,
            reasoning_effort=True,
            context_isolation=True,
            host_environment=True,
            tools=True,
            usage_tokens=True,
        )

    def profile_patch(self, spec, context, checkpoint=None):
        environment = _environment(spec)
        disabled = [
            "session-log-deepseek",
            "plugin-package-inventory-deepseek",
        ]
        if environment == "isolated":
            disabled = [
                "tool-fs",
                "tool-working-directory",
                "persistent-bash",
                "persistent-pwsh",
                *disabled,
            ]
        rows = [{"id": name, "disabled": True} for name in disabled]
        if environment == "host":
            # sdk-minimal ships native tools but disables text file read/write/edit.
            rows.append(
                {
                    "id": "tool-fs",
                    "config": {
                        "read": True,
                        "readImage": True,
                        "write": True,
                        "edit": True,
                    },
                }
            )
        inserted = []
        if spec["mode"] == "goal":
            for identifier, package in (
                ("commands", "commands"),
                ("goal", "goal"),
                ("goal-round-driver", "goal-round-driver"),
                ("command-goal", "command-goal"),
                ("tool-goal", "tool-goal"),
            ):
                inserted.append(
                    {"id": identifier, "name": "@deepseek-ai/dsh-" + package}
                )
        if spec.get("tools"):
            if not context.mcp_endpoint or not context.mcp_token:
                raise ResearchError(
                    "mcp_unavailable",
                    "DeepSeek tools require the execution-scoped MCP bridge",
                )
            inserted.append(
                {
                    "id": "research-mcp",
                    "name": "@deepseek-ai/dsh-mcp-client",
                    "config": {
                        "serverName": "research",
                        "transport": "streamable-http",
                        "url": context.mcp_endpoint,
                        "headers": {"Authorization": "Bearer " + context.mcp_token},
                        "failOnStartupError": True,
                    },
                }
            )
        if checkpoint or spec.get("system_prompt") or (spec["mode"] == "goal" and spec["session"]["action"] == "resume"):
            inputs = {"instructions": spec.get("system_prompt", "")}
            if checkpoint:
                inputs["checkpoint"] = str(checkpoint)
            if spec["mode"] == "goal":
                inputs["task"] = spec["prompt"]
            inserted.append({"id": "cordate-prompt", "name": str(Path(__file__).with_name("harness_prompt.mjs")),
                             "config": inputs})
        if inserted:
            rows.append({"insert": inserted})
        return rows

    async def preflight(self, model):
        model = fixed_model(model)
        provider = self.config.get("provider", "deepseek-official")
        if provider != "deepseek-official" and not self.config.get("base_url"):
            raise ResearchError(
                "executor_configuration",
                "A custom Harness provider needs an explicit endpoint for pre-execution admission",
            )
        endpoint = source_url(self.config.get("base_url", "https://api.deepseek.com"))
        return {
            **await self.capabilities(),
            "model_admission": {
                "model": model,
                "source": "harness:" + provider + "@" + endpoint,
                "selection": "pinned_backend",
            },
        }

    async def _acquire_host(self, key, factory, kwargs, spec, context):
        async with self._host_lock:
            if self._closing:
                raise ResearchError("driver_closed", "Harness adapter is closed")
            host = self._hosts.get(key)
            if host is None:
                rows = self.profile_patch(
                    {**spec, "tools": [], "system_prompt": "", "session": {"action": "new"}}, context
                )
                host = HarnessHost(factory, kwargs, rows, spec["mode"] == "goal")
                try:
                    await host.start()
                except BaseException:
                    await await_owned(asyncio.create_task(host.close()))
                    raise
                self._hosts[key] = host
            host.users += 1
            return host

    async def _release_host(self, key, host):
        async with self._host_lock:
            host.users -= 1
            if not host.users:
                self._hosts.pop(key, None)
                await host.close()

    async def run(self, spec, context):
        eid = spec["execution_id"]
        if self._closing or eid in self._runs:
            raise ResearchError("execution_busy", "Harness execution is already active or closing")
        finished = self._runs[eid] = asyncio.Event()
        try:
            async with AsyncExitStack() as cleanup:
                return await self._run(spec, context, cleanup)
        finally:
            self._runs.pop(eid, None)
            self._stop_requests.discard(eid)
            finished.set()

    async def _run(self, spec, context, cleanup):
        environment = _environment(spec)
        factory = self.harness_factory
        if factory is None:
            try:
                from deepseek_harness import DeepSeekHarness
            except ImportError as exc:
                raise ResearchError(
                    "executor_unavailable", "Install the official deepseek-harness-sdk"
                ) from exc
            factory = DeepSeekHarness
        workspace = Path(context.work_directory).resolve()
        home = workspace / "harness-home"
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        checkpoint = None
        if self.harness_factory is None and (
            spec.get("requires_session_resume") or spec["session"]["action"] == "resume"
        ):
            checkpoint = home / ("checkpoint-" + secrets.token_hex(16) + ".json")
        if self.harness_factory:
            patch = home / ("research-" + secrets.token_hex(8) + ".yml")
            patch.write_text(yaml.safe_dump(self.profile_patch(spec, context, checkpoint), sort_keys=False))
            cleanup.callback(patch.unlink, missing_ok=True)
        env = {
            **{k: str(v) for k, v in self.config.get("env", {}).items()},
            **{str(k): str(v) for k, v in (spec.get("env") or {}).items()},
            "DSH_SYSTEM_PROMPT": "Carry out the current research instructions using the provided tools.",
            "DSH_TELEMETRY_MODE": "DISABLED",
        }
        kwargs = {
            "provider": self.config.get("provider", "deepseek-official"),
            "model": spec["model"],
            "cwd": str(workspace),
            "dsh_home": str(home),
            "profile": "sdk-minimal",
            "patches": (str(patch),) if self.harness_factory else (),
            "env": env,
            "initialize_timeout_seconds": self.options.get("initialize_timeout_seconds", 30),
            "shutdown_timeout_seconds": 5,
        }
        if self.config.get("command"):
            command = self.config["command"]
            kwargs["dsh_bin"] = shutil.which(command) or command
        if self.config.get("base_url"):
            kwargs["base_url"] = self.config["base_url"]
        credential = os.environ.get(self.config.get("api_key_env", "DEEPSEEK_API_KEY"))
        if credential:
            kwargs["api_key"] = credential
        effort = spec.get("reasoning_effort") or self.options.get("reasoning_effort")
        if effort:
            kwargs["reasoning_effort"] = effort
        if self.options.get("max_output_tokens"):
            kwargs["max_tokens"] = self.options["max_output_tokens"]
        shared = None
        if self.harness_factory:
            harness = factory(**kwargs)
        else:
            # The SDK initializes provider, model and goal plugins at process scope.
            scope = digest(
                [
                    spec.get(k)
                    for k in ("project_id", "node_id", "instance_id", "role_id", "owner", "model_admission")
                ]
            )
            root = workspace.parent if workspace.name == spec.get("instance_id") else workspace
            store = (
                root
                / ".harness-hosts"
                / digest(
                    [
                        spec.get("project_id"),
                        spec.get("node_id"),
                        self.config.get("provider"),
                        spec.get("model_admission"),
                    ]
                )
            )
            sid = spec["session"].get("id") or "session-" + secrets.token_hex(16)
            receipt = home / ("binding-" + digest([scope, sid]))
            if spec["session"]["action"] == "resume" and not receipt.is_file():
                # A pre-upgrade session can only be restored from its original instance directory.
                store = home
            elif receipt.is_file():
                saved = receipt.read_text()
                if saved == "legacy":
                    store = home
            store.mkdir(exist_ok=True, parents=True, mode=0o700)
            kwargs.update(cwd=str(store), dsh_home=str(store))
            # Native tools are process-wide, so isolated and host executions
            # must never share one Harness composition.
            key = digest([
                str(store),
                spec["mode"],
                spec["model"],
                effort,
                environment,
                spec.get("env") or {},
            ])
            shared = await self._acquire_host(key, factory, kwargs, spec, context)
            cleanup.push_async_callback(self._release_host, key, shared)
            harness = shared.harness
            headers, tools = await cleanup.enter_async_context(
                execution_tools(context, spec.get("tools", []))
            )
            binding = {
                "instructions": spec.get("system_prompt", ""),
                "task": spec["prompt"],
                "tools": tools,
                "endpoint": context.mcp_endpoint,
                "headers": headers,
                "checkpoint": str(checkpoint) if checkpoint else None,
            }
            await shared.control("bind", sid, binding)
            cleanup.push_async_callback(shared.control, "release", sid)

        meter = UsageMeter()
        loop = asyncio.get_running_loop()
        began = time.monotonic()
        started_at = utc_now()
        session = None

        def observe(notification):
            payload = (
                notification.payload if hasattr(notification, "payload") else notification.get("payload", {})
            )
            method = notification.method if hasattr(notification, "method") else notification.get("method")
            if method != "session.event":
                return
            event = payload.get("event", {})
            session_id = payload.get("sessionId")
            reading = meter.add(session_id, event)
            if reading:
                key, detail = reading
                record_request(context.store, spec, key, detail, since=started_at)
            if session and session_id == session.id and event.get("type") == "assistant/message":
                data = event.get("data", {})
                message = data.get("message", data)
                text = "".join(
                    c.get("text", "") for c in message.get("content", []) if c.get("type") == "text"
                )
                if text:
                    asyncio.run_coroutine_threadsafe(
                        context.emit({"type": "output", "text": text}), loop
                    ).result()

        try:
            if not shared:
                await asyncio.to_thread(harness.start)
            if shared and (spec["session"]["action"] != "resume" or sid in shared.live):
                session = await asyncio.to_thread(harness.start_session, sid)
            elif spec["session"]["action"] == "resume":
                session = await asyncio.to_thread(harness.resume_session, spec["session"]["id"])
            else:
                session = await asyncio.to_thread(harness.start_session)
            if shared:
                await await_owned(
                    asyncio.create_task(asyncio.to_thread(session.set_working_directory, str(workspace)))
                )
                shared.live.add(sid)
                receipt.write_text("legacy" if store == home else "shared")
                self._shared[spec["execution_id"]] = (shared, sid)
            self._active[spec["execution_id"]] = (harness, session, spec)
            await context.emit(
                {
                    "type": "started",
                    "handle": {
                        "session_id": session.id,
                        "sdk": "deepseek_harness",
                        **({"pid": shared.pid, "execution_id": spec["execution_id"]} if shared else {}),
                    },
                    "session_id": session.id,
                }
            )
            await context.checkpoint()
            if spec["execution_id"] in self._stop_requests:
                return {
                    "ended_confirmed": True,
                    "reason": "stopped",
                    "session_id": session.id,
                    "usage": {"tokens": 0, "execution_seconds": time.monotonic() - began},
                }
            if spec["mode"] == "goal":
                if spec["session"]["action"] == "resume":
                    prompt = "/goal resume"
                else:
                    objective = (
                        "Complete the current bound research task."
                        if spec.get("system_prompt")
                        else spec["prompt"]
                    )
                    prompt = "/goal " + objective
            else:
                prompt = spec["prompt"]
            running = asyncio.create_task(asyncio.to_thread(session.run, prompt, on_notification=observe))
            if shared:
                try:
                    result = await asyncio.shield(running)
                except asyncio.CancelledError:
                    await await_owned(asyncio.create_task(self._interrupt_until_done(shared, sid, running)))
                    raise
            else:
                result = await running
            for event in result.events:
                reading = meter.add(result.session_id, event)
                if reading:
                    key, detail = reading
                    record_request(context.store, spec, key, detail, since=started_at)
            if result.finish_reason is None:
                raise ResearchError("execution_unknown", "Harness omitted the native terminal event")
            if checkpoint is not None:
                # The SDK can report idle before its deferred JSONL write. A
                # confirmed resumable result must include the final assistant turn.
                sequence = max(
                    (event["seq"] for event in result.events if event["type"] == "turn/end"), default=None
                )
                if sequence is None:
                    raise ResearchError("session_checkpoint", "Harness did not confirm the final turn")
                async with asyncio.timeout(kwargs["shutdown_timeout_seconds"]):
                    while True:
                        if checkpoint.is_file():
                            receipt = json.loads(checkpoint.read_text(encoding="utf-8"))
                            if receipt["session"] == result.session_id and receipt["seq"] >= sequence:
                                if not receipt["saved"]:
                                    raise ResearchError(
                                        "session_checkpoint", "Harness did not persist the final turn"
                                    )
                                break
                        await asyncio.sleep(0.025)
            # Native refusals are failures; max-tokens is a round limit, never completed.
            reason = {
                "completed": "completed",
                "max-tokens": "limit",
                "aborted": "stopped",
                "error": "failed",
            }.get(result.finish_reason, "failed")
            try:
                usage = {
                    "tokens": meter.tokens(),
                    "execution_seconds": time.monotonic() - began,
                }
                usage_error = None
            except ResearchError as exc:
                if exc.code != "usage_unknown":
                    raise
                usage, usage_error = None, exc.to_dict()
            return {
                "reason": reason,
                "ended_confirmed": True,
                "output": result.final_response,
                "session_id": result.session_id,
                "usage": usage,
                **({"error": usage_error} if usage_error else {}),
            }
        except Exception:
            shutdown = self._shutdowns.get(spec["execution_id"])
            if shutdown is None:
                raise
            # The pinned SDK's close() waits for its owned subprocess to exit.
            # A closed transport by itself is insufficient evidence.
            await asyncio.shield(shutdown)
            return {
                "reason": "stopped",
                "ended_confirmed": True,
                "session_id": session.id,
                "usage": None,
            }
        finally:
            self._shared.pop(spec["execution_id"], None)
            self._active.pop(spec["execution_id"], None)
            try:
                shutdown = self._shutdowns.pop(spec["execution_id"], None)
                if not shared:
                    if shutdown is None:
                        await asyncio.to_thread(harness.close)
                    else:
                        await asyncio.shield(shutdown)
            finally:
                if checkpoint is not None:
                    checkpoint.unlink(missing_ok=True)

    async def _interrupt_until_done(self, host, sid, task):
        while not task.done():
            await host.control("cancel", sid)
            await asyncio.wait([task], timeout=0.1)
        await asyncio.gather(task, return_exceptions=True)

    async def cancel(self, execution_id):
        if execution_id not in self._runs:
            return False
        self._stop_requests.add(execution_id)
        finished = self._runs[execution_id]
        active = self._active.get(execution_id)
        if not active:
            return True
        harness, session, spec = active
        if execution_id in self._shared:
            host, sid = self._shared[execution_id]
            while not finished.is_set() and execution_id in self._shared:
                await host.control("cancel", sid)
                try:
                    await asyncio.wait_for(finished.wait(), 0.2)
                except TimeoutError:
                    continue
            return True
        if spec["mode"] == "goal":
            try:
                await asyncio.wait_for(asyncio.to_thread(session.run, "/goal pause"), 5)
                return True
            except Exception:
                if execution_id not in self._active:
                    return False
        if execution_id not in self._shutdowns:
            self._shutdowns[execution_id] = asyncio.create_task(asyncio.to_thread(harness.close))
        await asyncio.shield(self._shutdowns[execution_id])
        return True

    async def close(self):
        self._closing = True
        pending = list(self._runs.values())
        await asyncio.gather(*(self.cancel(eid) for eid in tuple(self._runs)))
        await asyncio.gather(*(done.wait() for done in pending))
