"""Isolated and host Codex App Server threads with execution-bound function tools."""

from __future__ import annotations

import asyncio
import copy
import json
import gzip
import os
from pathlib import Path
import tempfile
import time

from cordate.errors import ResearchError
from cordate.pricing import meter, openai_meter
from cordate.util import await_owned, digest
from .base import ConfirmedCancellation, tool_name
from .cli import CLIAdapter
from .codex_host import CodexHost, CodexChannel


ENVIRONMENTS = ("isolated", "host")


def normalize_environment(value=None):
    environment = "isolated" if value is None else value
    if environment not in ENVIRONMENTS:
        raise ResearchError(
            "executor_configuration",
            "Codex execution environment must be isolated or host",
            {"environment": environment},
        )
    return environment


def write_isolated_catalog(entry, path):
    """Keep the chosen model and remove its implicit code-mode and collaboration tools."""
    entries = entry if isinstance(entry,list) else [entry]
    models = [dict(row,tool_mode=None,multi_agent_version=None,apply_patch_tool_type=None,
                   shell_type="disabled",experimental_supported_tools=[],supports_search_tool=False,
                   node_repl_disabled=True) for row in entries]
    path.write_text(json.dumps({"models":models}))


def write_host_catalog(entry, path):
    """Keep the chosen models and their native shell, editing and code-mode settings."""
    entries = entry if isinstance(entry,list) else [entry]
    models = [copy.deepcopy(row) for row in entries]
    path.write_text(json.dumps({"models":models}))


def app_server_command(command, catalog, overrides=None, environment="isolated"):
    environment = normalize_environment(environment)
    if environment == "host":
        # Leave native tools, web search, project docs, MCP/plugins, code mode
        # and network behavior at their Codex defaults.
        options = {
            "model_catalog_json": str(catalog),
            "model_provider": "openai",
            "features.shell_tool": True,
            "features.unified_exec": True,
            "features.view_image": True,
        }
    else:
        # No inherited config, skills, agents, session history, or user MCP servers.
        options = {
            "web_search": "disabled",
            "project_doc_max_bytes": 0,
            "tools.update_plan.enabled": False,
            "tools.experimental_request_user_input.enabled": False,
            "model_catalog_json": str(catalog),
            "model_provider": "openai",
        }
        for feature in (
            "shell_tool",
            "unified_exec",
            "view_image",
            "apps",
            "plugins",
            "remote_plugin",
            "memories",
            "hooks",
            "multi_agent",
            "multi_agent_v2",
            "code_mode",
            "code_mode_host",
            "default_mode_request_user_input",
            "goals",
        ):
            options["features." + feature] = False
    if overrides:
        options.update(overrides)
    args = [command, "app-server", "--listen", "stdio://"]
    for key, value in options.items():
        args.extend(["-c", key + "=" + json.dumps(value)])
    return args


def thread_start_params(model, directory, descriptors, provider="openai", *, persist=False,
                        environment="isolated"):
    environment = normalize_environment(environment)
    return {
        "model": model,
        "modelProvider": provider,
        "ephemeral": not persist,
        "cwd": str(directory),
        "approvalPolicy": "never",
        "sandbox": "danger-full-access" if environment == "host" else "read-only",
        "environments": [],
        "allowProviderModelFallback": False,
        "selectedCapabilityRoots": [],
        "dynamicTools": descriptors,
    }


def isolated_thread(model, directory, descriptors, provider="openai", *, persist=False):
    return thread_start_params(
        model, directory, descriptors, provider, persist=persist, environment="isolated"
    )


def host_thread(model, directory, descriptors, provider="openai", *, persist=False):
    return thread_start_params(
        model, directory, descriptors, provider, persist=persist, environment="host"
    )


def turn_params(thread, spec, effort):
    params = {"threadId": thread, "environments": [],
              "input": [{"type": "text", "text": spec["prompt"]}]}
    if effort:
        params["effort"] = effort
    if spec.get("system_prompt"):
        # A restored thread can retain its original developerInstructions. A
        # turn-level mode updates the developer message even on a nonadjacent resume.
        params["collaborationMode"] = {"mode": "default", "settings": {
            "model": spec["model"], "reasoning_effort": effort,
            "developer_instructions": spec["system_prompt"],
        }}
    return params


def only_expected_tools(body, expected):
    # Responses may carry tools at the top level and in inline additional_tools items.
    groups = [body.get("tools", [])]
    groups.extend(
        item.get("tools", [])
        for item in body.get("input", [])
        if isinstance(item, dict) and item.get("type") == "additional_tools"
    )
    names = []
    for group in groups:
        for tool in group:
            members = [tool]
            if tool.get("type") == "namespace":
                if tool.get("name") != "functions":
                    return False
                members = tool.get("tools", [])
            for member in members:
                if member.get("type") != "function":
                    return False
                names.append(member.get("name"))
    return sorted(names) == sorted(expected)


async def verify_tool_surface(command, entry):
    """Check the actual outbound request on loopback before admitting this binary/model."""
    expected = "research_probe"
    received = asyncio.get_running_loop().create_future()

    async def capture(reader, writer):
        matched = False
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            headers = dict(
                line.split(b":", 1)
                for line in head.lower().split(b"\r\n")
                if b":" in line
            )
            length = int(headers.get(b"content-length", b"0"))
            if 0 < length <= 4 * 1024 * 1024:
                content = await reader.readexactly(length)
                if headers.get(b"content-encoding", b"").strip() == b"gzip":
                    content = gzip.decompress(content)
                body = json.loads(content)
                matched = body.get("model") == entry["slug"] and only_expected_tools(
                    body, [expected]
                )
            writer.write(
                b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
        except (OSError, ValueError, KeyError, TypeError, asyncio.IncompleteReadError):
            pass
        finally:
            if not received.done():
                received.set_result(matched)
            writer.close()

    with tempfile.TemporaryDirectory(prefix="codex-tool-probe-") as tmp:
        home = Path(tmp)
        catalog = home / "models.json"
        write_isolated_catalog(entry, catalog)
        server = await asyncio.start_server(capture, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            overrides = {
                "model_provider": "research_probe",
                "model_providers.research_probe.name": "probe",
                "model_providers.research_probe.base_url": f"http://127.0.0.1:{port}/v1",
                "model_providers.research_probe.env_key": "RESEARCH_PROBE",
                "model_providers.research_probe.wire_api": "responses",
                "model_providers.research_probe.requires_openai_auth": False,
                "model_providers.research_probe.supports_websockets": False,
                "model_providers.research_probe.request_max_retries": 0,
            }
            proc = await asyncio.create_subprocess_exec(
                *app_server_command(command, catalog, overrides),
                cwd=home,
                env={
                    **os.environ,
                    "CODEX_HOME": tmp,
                    "RESEARCH_PROBE": "probe",
                    "NO_PROXY": "127.0.0.1,localhost",
                    "no_proxy": "127.0.0.1,localhost",
                },
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=4 * 1024 * 1024,
                start_new_session=os.name != "nt",
            )

            async def request(num, method, params):
                proc.stdin.write(
                    (
                        json.dumps({"id": num, "method": method, "params": params})
                        + "\n"
                    ).encode()
                )
                await proc.stdin.drain()
                while line := await proc.stdout.readline():
                    reply = json.loads(line)
                    if reply.get("id") == num and "method" not in reply:
                        return reply["result"]
                raise ValueError("probe process closed")

            try:
                async with asyncio.timeout(20):
                    await request(
                        1,
                        "initialize",
                        {
                            "clientInfo": {"name": "cordate", "version": "1"},
                            "capabilities": {"experimentalApi": True},
                        },
                    )
                    proc.stdin.write(b'{"method":"initialized"}\n')
                    dummy = {
                        "type": "function",
                        "name": expected,
                        "description": "Probe",
                        "inputSchema": {
                            "type": "object",
                            "properties": {},
                            "additionalProperties": False,
                        },
                        "deferLoading": False,
                    }
                    result = await request(
                        2,
                        "thread/start",
                        isolated_thread(entry["slug"], home, [dummy], "research_probe"),
                    )
                    await request(
                        3,
                        "turn/start",
                        {
                            "threadId": result["thread"]["id"],
                            "environments": [],
                            "input": [{"type": "text", "text": "probe"}],
                        },
                    )
                    return await received
            except (TimeoutError, OSError, KeyError, TypeError, ValueError):
                return False
            finally:
                await CLIAdapter._terminate(proc)


class CodexAppAdapter(CLIAdapter):
    uses_mcp_bridge = False
    completion_grace_seconds = 15
    executable = "codex"

    def __init__(self, config):
        super().__init__(config)
        self._turn_inputs = {}
        self._hosts = {}
        self._host_lock = asyncio.Lock()
        self._owners = {}
        self._catalog = {}
        self._checked_models = {}
        self._probes = {}
        self._probe_closed = False

    async def send_message(self, execution_id, text):
        steer = self._turn_inputs.get(execution_id)
        if steer is None:
            return False
        try:
            return await steer(text)
        except (TimeoutError, OSError, ConnectionError):
            return False

    async def capabilities(self):
        self._check_probe_open()
        if self._capabilities is not None and (
            not self._capabilities["available"] or hasattr(self, "_isolated_protocol")
        ):
            return await self._detect_capabilities()
        return copy.deepcopy(await self._shared_probe("capabilities", self._detect_capabilities))

    async def _detect_capabilities(self):
        caps = await super().capabilities()
        if not caps["available"]:
            return caps
        if not hasattr(self, "_isolated_protocol"):
            self._isolated_protocol = await self._supports_isolated_threads()
        caps.update(
            context_isolation=self._isolated_protocol,
            separate_system_prompt=self._isolated_protocol,
            reasoning_effort=self._effort_protocol,
            resume_session=self._isolated_protocol and self._resume_protocol,
            instant_message=self._isolated_protocol and self._steer_protocol,
            host_environment=self._isolated_protocol,
        )
        if self._isolated_protocol:
            caps.pop("limitations", None)
        else:
            caps["limitations"] = {
                "context_isolation": "This app-server lacks the tested environment-free thread protocol"
            }
        return caps

    def _check_probe_open(self):
        if self._probe_closed:
            raise ResearchError("driver_closed", "Codex App Server adapter is closed")

    async def _shared_probe(self, key, probe, *args):
        self._check_probe_open()
        task = self._probes.get(key)
        if task is None or task.done():
            task = self._probes[key] = asyncio.create_task(probe(*args))
            task.add_done_callback(lambda done: self._probe_done(key, done))
        value = await asyncio.shield(task)
        self._check_probe_open()
        return value

    def _probe_done(self, key, task):
        if self._probes.get(key) is task:
            self._probes.pop(key)
        if not task.cancelled():
            task.exception()  # Every waiter may have canceled without stopping the owned probe.

    async def _supports_isolated_threads(self):
        # The experimental wire format varies by CLI build. Check both requests
        # before claiming the capability or allocating a scientific execution.
        self._effort_protocol = False
        self._resume_protocol = False
        self._steer_protocol = False
        with tempfile.TemporaryDirectory(prefix="research-codex-schema-") as tmp:
            proc = await asyncio.create_subprocess_exec(
                self.command,
                "app-server",
                "generate-json-schema",
                "--experimental",
                "--out",
                tmp,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                if await asyncio.wait_for(proc.wait(), 15):
                    return False
                base = Path(tmp) / "v2"
                thread = json.loads((base / "ThreadStartParams.json").read_text())
                turn = json.loads((base / "TurnStartParams.json").read_text())
                self._effort_protocol = "effort" in turn["properties"]
                steer_path = base / "TurnSteerParams.json"
                if steer_path.is_file():
                    fields = json.loads(steer_path.read_text())["properties"]
                    self._steer_protocol = {"threadId", "expectedTurnId", "input"} <= fields.keys()
                resume_path = base / "ThreadResumeParams.json"
                if resume_path.is_file():
                    fields = json.loads(resume_path.read_text())["properties"]
                    self._resume_protocol = {"threadId", "excludeTurns"} <= fields.keys()
                return (
                    {"environments", "dynamicTools", "allowProviderModelFallback"}
                    <= thread["properties"].keys()
                    and {"environments", "collaborationMode"} <= turn["properties"].keys()
                    and "developer_instructions" in turn["definitions"]["Settings"]["properties"]
                    and "oneOf" in thread["definitions"]["DynamicToolSpec"]
                )
            except (OSError, KeyError, ValueError, TimeoutError):
                return False
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

    async def preflight(self, model, environment="isolated"):
        environment = normalize_environment(environment)
        self._check_probe_open()
        report = await super().preflight(model)
        if not report["available"] or not report["context_isolation"]:
            return report
        if model not in self._catalog:
            await self._shared_probe("catalog", self._refresh_catalog)
        entry = self._catalog.get(model)
        if entry is None:
            raise ResearchError(
                "model_not_supported", f"当前 Codex 程序的模型目录没有 {model}。请在运行设置中核对 Codex 程序路径或更换可用模型。",
                {"model": model, "command": self.command},
            )
        signature = digest(entry)
        # The exact-tool probe proves isolation. Host runs admit native tools, so
        # only protocol and model admission apply there.
        if environment == "isolated" and self._checked_models.get(model) != signature:
            await self._shared_probe(("tools", model, signature), self._check_model_tools, model, entry, signature)
            if self._catalog.get(model) != entry:
                raise ResearchError("model_preflight_failed", "Codex model catalog changed during the tool probe")
        if report["reasoning_effort"]:
            report["reasoning_efforts"] = [
                item["effort"] for item in entry.get("supported_reasoning_levels", [])
            ]
        return report

    async def _refresh_catalog(self):
        from cordate.executor_catalog import read_codex_directory

        try:
            with tempfile.TemporaryDirectory(prefix="research-codex-models-") as directory:
                result = await read_codex_directory(self.command, directory, {**os.environ, **self.config.get("env", {})})
            self._catalog = {entry["slug"]:entry for entry in result["models"]}
        except (TimeoutError, OSError, ValueError, KeyError, TypeError) as exc:
            raise ResearchError("model_preflight_failed", "Codex model catalog unavailable") from exc

    async def _check_model_tools(self, model, entry, signature):
        if not await verify_tool_surface(self.command, entry):
            raise ResearchError(
                "capability_mismatch",
                "Codex exposed an unexpected tool or its isolation probe did not complete",
            )
        if self._catalog.get(model) == entry:
            self._checked_models[model] = signature

    async def close(self):
        self._probe_closed = True
        probes = tuple(self._probes.values())
        try:
            for task in tuple(self._owners.values()):
                task.cancel()
            await asyncio.gather(*tuple(self._owners.values()), return_exceptions=True)
            async with self._host_lock:
                await asyncio.gather(*(host.close() for host in self._hosts.values()))
                await asyncio.gather(
                    *(task for host in self._hosts.values() for task in tuple(host.cleanup_tasks)),
                    return_exceptions=True,
                )
                self._hosts.clear()
        finally:
            if probes:
                # Each probe already bounds and reaps its own subprocess. Do not
                # cancel it during startup, before the subprocess is registered.
                await await_owned(asyncio.gather(*probes, return_exceptions=True))

    async def _host(self, home, entry, env, auth, environment="isolated"):
        environment = normalize_environment(environment)
        home = home.resolve()
        async with self._host_lock:
            self._check_probe_open()
            key = (home, environment, digest(entry))
            host = self._hosts.get(key)
            if host and (host.failed or host.closing):
                await host.exited.wait()
            if host and not host.failed and not host.closing:
                host.retired = False
                return host
            for old_key, old in tuple(self._hosts.items()):
                if old_key[0] == home and old_key != key:
                    old.retired = True
                    if not old.leases:
                        await old.close()
                        self._hosts.pop(old_key, None)
            home.mkdir(parents=True, exist_ok=True, mode=0o700)
            link = home / "auth.json"
            if auth.is_file() and not link.exists():
                try:
                    link.symlink_to(auth.resolve())
                except FileExistsError:
                    pass
            catalog = home / ("models.json" if environment == "isolated" else "models-host.json")
            # Multiple controllers can briefly overlap during an upgrade.
            with tempfile.NamedTemporaryFile(dir=home, delete=False) as temp:
                pending = Path(temp.name)
            try:
                if environment == "host":
                    write_host_catalog(entry, pending)
                else:
                    write_isolated_catalog(entry, pending)
                os.replace(pending, catalog)
            finally:
                pending.unlink(missing_ok=True)
            command = (
                app_server_command(self.command, catalog, environment="host")
                if environment == "host"
                else app_server_command(self.command, catalog)
            )
            host = await CodexHost.start(
                command, home, {**env, "CODEX_HOME": str(home)}
            )
            self._hosts[key] = host
            return host

    async def cancel(self, execution_id):
        owner = self._owners.get(execution_id)
        if owner is None:
            return False
        owner.cancel()
        return True

    async def run(self, spec, context):
        eid = spec.get("execution_id", id(spec))
        if eid in self._owners:
            raise ResearchError("execution_busy", "Codex execution is already active")
        task = asyncio.create_task(self._run_compatible(spec, context))
        self._owners[eid] = task
        try:
            return await task
        finally:
            self._owners.pop(eid, None)

    async def _run_compatible(self, spec, context):
        def resume_miss(result):
            error = result.get("error") or {}
            return (
                not result.get("session_id")
                and error.get("code") == "invalid_session"
                and error.get("details") in ({"lookup": "missing_home"}, {"lookup": "resume_rejected"})
            )

        outcome = await self._run_bound(spec, context)
        if spec["session"]["action"] != "resume" or not resume_miss(outcome):
            return outcome
        # Codex pins dynamic tools at thread creation. A pre-workspace thread
        # can continue with its original subset if all required tools remain.
        from cordate.config.loader import WORKSPACE_TOOLS

        tools = spec.get("tools", [])
        previous = [t for t in tools if (t.get("id") or t["name"]) not in WORKSPACE_TOOLS]
        if len(previous) != len(tools):
            if WORKSPACE_TOOLS.intersection(spec.get("required_tools", ())):
                return outcome
            channel = "system_prompt" if "system_prompt" in spec else "prompt"
            prompt = spec[channel]
            if prompt.startswith("## 材料目录\n"):
                directory, boundary, rest = prompt.partition("\n\n## ")
                directory = "\n".join(
                    "- 智能体私有目录：此续接会话无私有文件工具。"
                    if line.startswith("- 智能体私有目录：")
                    else line
                    for line in directory.splitlines()
                )
                prompt = directory + boundary + rest
            spec = {**spec, "tools": previous, channel: prompt}
            restored = await self._run_bound(spec, context)
            if not resume_miss(restored):
                if outcome.get("usage") and restored.get("usage") and restored.get("reason") != "not_started":
                    restored["usage"]["execution_seconds"] += outcome["usage"]["execution_seconds"]
                return restored
        # Older threads have the previous get/replace schemas pinned in their
        # isolated home. Try that exact binding only after a pre-turn resume miss.
        older = []
        changed = False
        added = {"state.get": "include_revision", "state.replace": "expected_revision"}
        for tool in spec.get("tools", []):
            optional = added.get(tool.get("id") or tool.get("name"))
            schema = tool["input_schema"]
            props = schema.get("properties", {})
            if optional and optional in props and optional not in schema.get("required", ()):
                schema = {**schema, "properties": {k: v for k, v in props.items() if k != optional}}
                tool = {**tool, "input_schema": schema}
                changed = True
            older.append(tool)
        if not changed:
            return outcome
        restored = await self._run_bound({**spec, "tools": older}, context)
        if (restored.get("error") or {}).get("details") == {"lookup": "missing_home"}:
            return outcome
        if outcome.get("usage") and restored.get("usage") and restored.get("reason") != "not_started":
            restored["usage"]["execution_seconds"] += outcome["usage"]["execution_seconds"]
        return restored

    async def _run_bound(self, spec, context):
        environment = normalize_environment(spec.get("environment"))
        session = spec["session"]
        if spec["mode"] != "single_round" or session["action"] not in {"new", "resume"}:
            raise ResearchError(
                "capability_mismatch",
                "Codex app-server runs require a single round with a new or resumed thread",
            )
        eid = spec["execution_id"]
        tools = {}
        descriptors = []
        for descriptor in spec.get("tools", []):
            identifier = descriptor.get("id") or descriptor["name"]
            name = tool_name(identifier)
            if name in tools:
                raise ResearchError("tool_collision", "Duplicate Codex function name")
            tools[name] = identifier
            descriptors.append(
                {
                    "type": "function",
                    "name": name,
                    "description": descriptor.get("description", ""),
                    "inputSchema": descriptor["input_schema"],
                    "deferLoading": False,
                }
            )
        env = dict(os.environ)
        env.update(self.config.get("env", {}))
        env.update({str(k): str(v) for k, v in (spec.get("env") or {}).items()})
        auth_home = Path(env.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
        workdir = Path(context.work_directory).resolve()
        workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        resume_id = session.get("id") if session["action"] == "resume" else None
        if session["action"] == "resume" and not resume_id:
            raise ResearchError("invalid_session", "Codex resume requires a thread ID")
        persistent = spec.get("requires_session_resume", False) or resume_id is not None
        root = workdir.parent if workdir.name == spec.get("instance_id") else workdir
        # Keep private history in the node, and grant resume by an instance-scoped receipt.
        # Host sessions use a distinct scope so a thread is never resumed under another
        # environment's sandbox and native-tool configuration.
        scope_parts = [
            spec.get(key)
            for key in ("project_id", "node_id", "instance_id", "role_id", "owner", "model_admission")
        ] + [descriptors]
        if environment == "host":
            scope_parts.append("host")
        scope = digest(scope_parts)
        binding = workdir / "codex-sessions" / scope
        legacy = None
        if resume_id and not (binding / digest(resume_id)).is_file():
            # Older Cordate versions stored rollouts below the instance's private home.
            from uuid import UUID

            try:
                safe_id = str(UUID(resume_id))
            except ValueError:
                safe_id = None
            if safe_id == resume_id:
                legacy = next((binding / "sessions").rglob("rollout-*-" + safe_id + ".jsonl"), None)
            if legacy is None:
                return {
                    "reason": "not_started",
                    "ended_confirmed": True,
                    "error": {"code": "invalid_session", "details": {"lookup": "missing_home"}},
                    "usage": {"tokens": 0, "execution_seconds": 0},
                }
        not_started = {
            "reason": "not_started",
            "ended_confirmed": True,
            "usage": {"tokens": 0, "execution_seconds": 0},
        }
        try:
            checked = (
                await self.preflight(spec["model"], environment="host")
                if environment == "host"
                else await self.preflight(spec["model"])
            )
            await context.checkpoint()
        except asyncio.CancelledError as exc:
            raise ConfirmedCancellation(not_started) from exc
        except ResearchError as exc:
            return {**not_started, "error": exc.to_dict()}
        effort = spec.get("reasoning_effort")
        if effort and effort not in (checked or {}).get("reasoning_efforts", ()):
            raise ResearchError(
                "unsupported_reasoning_effort", "Selected Codex model does not advertise this effort"
            )
        # Resume restores sticky thread settings. Apply the model's own
        # default if the operator removed a previous effort override.
        if resume_id and not effort and (checked or {}).get("reasoning_effort"):
            effort = self._catalog[spec["model"]].get("default_reasoning_level")
        entry = [self._catalog[key] for key in sorted(self._catalog)]
        home_scope = [self.config, str(auth_home), spec.get("project_id"), spec.get("node_id")]
        if environment == "host":
            home_scope.append("host")
        home = (
            root
            / ".codex-hosts"
            / digest(home_scope)
        )
        if legacy:
            # Paginated histories also depend on the original native database and
            # canonical rollout paths. Open the old private home in place.
            home = binding
        elif resume_id:
            saved_home = (binding / digest(resume_id)).read_text()
            if saved_home:
                previous = Path(saved_home).resolve()
                if previous != binding.resolve() and previous.parent != (root / ".codex-hosts").resolve():
                    return {
                        **not_started,
                        "error": {"code": "invalid_session", "message": "Invalid Codex home binding"},
                    }
                home = previous
        start = time.monotonic()
        try:
            host = (
                await self._host(home, entry, env, auth_home / "auth.json", environment="host")
                if environment == "host"
                else await self._host(home, entry, env, auth_home / "auth.json")
            )
        except asyncio.CancelledError as exc:
            raise ConfirmedCancellation(not_started) from exc
        except OSError as exc:
            return {**not_started, "error": {"code": "process_launch", "message": type(exc).__name__}}
        if host.failed:
            await host.exited.wait()
            return {**not_started, "error": {"code": "process_launch"}}
        if home.resolve() == binding.resolve():
            host.retired = True
        channel = CodexChannel(host)
        host.leases += 1
        thread = turn = None
        model_dispatched = False
        cancelled = None
        # The server replays the preceding turn's cumulative usage on
        # resume. With no reliable baseline the new execution stays unmetered.
        baseline = None if resume_id else 0
        tokens = None
        meter_valid = True
        output = []
        reason = "failed"
        error = None

        async def rpc(method, params):
            msg = await host.request(method, params, channel)
            if "error" in msg:
                if method == "thread/resume":
                    raise ResearchError(
                        "invalid_session", "Codex rejected bound thread", {"lookup": "resume_rejected"}
                    )
                raise ResearchError("executor_protocol", "Codex rejected " + method)
            return msg["result"]

        async def steer(text):
            msg = await host.request(
                "turn/steer",
                {"threadId": thread, "expectedTurnId": turn, "input": [{"type": "text", "text": text}]},
            )
            return msg.get("result", {}).get("turnId") == turn

        try:
            if resume_id:
                channel.bind(resume_id)
                overrides = {"model_reasoning_effort": effort} if effort else {}
                resume_params = {
                    "threadId": resume_id,
                    "excludeTurns": True,
                    "config": overrides,
                    "developerInstructions": spec.get("system_prompt") or None,
                }
                if environment == "host":
                    # Host threads must not inherit a restricted sticky sandbox or
                    # an interactive approval policy from an older binding.
                    resume_params.update(approvalPolicy="never", sandbox="danger-full-access")
                result = await rpc(
                    "thread/resume",
                    resume_params,
                )
                if result["thread"]["id"] != resume_id:
                    raise ResearchError("invalid_session", "Codex restored a different thread")
            else:
                result = await rpc(
                    "thread/start",
                    {
                        **thread_start_params(
                            spec["model"], workdir, descriptors, persist=persistent,
                            environment=environment,
                        ),
                        "developerInstructions": spec.get("system_prompt") or None,
                    },
                )
            if result["model"] != spec["model"] or result["modelProvider"] != "openai":
                raise ResearchError(
                    "model_not_allowed",
                    "Codex did not select the admitted model and provider",
                )
            thread = result["thread"]["id"]
            if persistent:
                binding.mkdir(parents=True, exist_ok=True, mode=0o700)
                from cordate.config.sources import atomic_write

                atomic_write(binding / digest(thread), str(home.resolve()).encode())
            await context.emit(
                {
                    "type": "started",
                    "handle": {
                        "pid": host.process.pid,
                        "executor": "codex-app-server",
                        "execution_id": eid,
                        "thread_id": thread,
                    },
                    "session_id": thread,
                    "session_resumable": persistent,
                }
            )
            await context.checkpoint()
            model_dispatched = True  # Once written, turn/start may succeed even if its reply is lost.
            result = await rpc(
                "turn/start",
                turn_params(thread, spec, effort),
            )
            turn = result["turn"]["id"]
            self._turn_inputs[eid] = steer
            while True:
                msg = await channel.receive()
                method, data = msg.get("method"), msg.get("params", {})
                if method == "item/tool/call" and "id" in msg:
                    await context.checkpoint()
                    success = False
                    value = {"error": "Tool request is outside this execution"}
                    if (
                        data.get("threadId") == thread
                        and data.get("turnId") == turn
                        and data.get("tool") in tools
                        and not data.get("namespace")
                    ):
                        try:
                            value = await context.invoke(
                                tools[data["tool"]],
                                data["arguments"],
                                eid + ":" + data["callId"],
                            )
                            success = True
                        except ResearchError as exc:
                            value = {"error": exc.to_dict()}
                    await host.write(
                        {
                            "id": msg["id"],
                            "result": {
                                "success": success,
                                "contentItems": [
                                    {
                                        "type": "inputText",
                                        "text": json.dumps(value, ensure_ascii=False),
                                    }
                                ],
                            },
                        }
                    )
                elif "id" in msg and method:
                    await host.write(
                        {
                            "id": msg["id"],
                            "error": {
                                "code": -32601,
                                "message": "Unsupported request",
                            },
                        }
                    )
                elif data.get("threadId") != thread:
                    continue
                elif method == "model/rerouted":
                    raise ResearchError("model_not_allowed", "Codex rerouted the requested model")
                elif method == "thread/tokenUsage/updated":
                    total = data["tokenUsage"]["total"]["totalTokens"]
                    if data.get("turnId") != turn:
                        if resume_id and tokens is None:
                            baseline = total
                        continue
                    if type(total) is not int or type(baseline) is not int or baseline < 0:
                        meter_valid = False
                        continue
                    current = total - baseline
                    if current < (tokens or 0):
                        meter_valid = False
                    elif meter_valid and current != tokens:
                        # last is one provider response, total spans this thread (also prior turns).
                        delta = current - (tokens or 0)
                        detail = openai_meter(data["tokenUsage"].get("last"), codex=True)
                        one_request = bool(detail and detail["total"] == delta)
                        if delta:
                            await context.record_usage(
                                spec,
                                [turn, total],
                                detail if one_request else meter(delta),
                                single=one_request,
                                price_source="cli:codex",
                            )
                        tokens = current
                        await context.emit(
                            {
                                "type": "usage",
                                "usage": {
                                    "tokens": tokens,
                                    "execution_seconds": time.monotonic() - start,
                                },
                            }
                        )
                elif method == "item/agentMessage/delta" and data.get("turnId") == turn:
                    if data.get("delta") and data.get("itemId"):
                        await context.emit(
                            {"type": "output", "text": data["delta"], "item": data["itemId"], "delta": True}
                        )
                elif method == "item/completed" and data.get("turnId") == turn:
                    item = data["item"]
                    if item.get("type") == "agentMessage" and item.get("text"):
                        output.append(item["text"])
                        await context.emit(
                            {
                                "type": "output",
                                "text": item["text"],
                                "item": item.get("id") or str(len(output)),
                            }
                        )
                elif method == "turn/completed" and data["turn"]["id"] == turn:
                    channel.done.set()
                    status = data["turn"]["status"]
                    reason = {
                        "completed": "completed",
                        "interrupted": "stopped",
                    }.get(status, "failed")
                    if reason == "failed":
                        info = (data["turn"].get("error") or {}).get("codexErrorInfo")
                        if isinstance(info, dict):
                            info = next(iter(info), None)
                        error = {
                            "code": "codex_turn_failed",
                            "message": "Codex reported an unsuccessful turn",
                            "category": info if isinstance(info, str) else "unspecified",
                        }
                    break
        except (ResearchError, OSError, KeyError, ValueError, TimeoutError) as exc:
            error = (
                exc.to_dict()
                if isinstance(exc, ResearchError)
                else {"code": "executor_protocol", "message": type(exc).__name__}
            )
        except asyncio.CancelledError as exc:
            cancelled = exc
            reason = "stopped"
        finally:
            self._turn_inputs.pop(eid, None)
            release = asyncio.create_task(channel.release(model_dispatched))
            try:
                confirmed = await await_owned(release)
            except asyncio.CancelledError as exc:
                confirmed = release.result()
                cancelled = exc
            finally:
                host.leases -= 1
                if host.retired and not host.leases:
                    await await_owned(asyncio.create_task(host.close()))
                    for key, value in tuple(self._hosts.items()):
                        if value is host:
                            self._hosts.pop(key, None)
        usage = None
        if not model_dispatched or (reason == "completed" and meter_valid and tokens is not None):
            usage = {
                "tokens": tokens if model_dispatched else 0,
                "execution_seconds": time.monotonic() - start,
            }
        outcome = {
            "reason": reason,
            "ended_confirmed": confirmed,
            "session_id": thread,
            "output": "\n".join(output),
            "usage": usage,
            **({"error": error} if error else {}),
        }
        if cancelled is not None:
            raise ConfirmedCancellation(outcome) from cancelled
        return outcome
