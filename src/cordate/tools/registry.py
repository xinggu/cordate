"""Trusted tool bindings and durable single-invocation dispatch."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import marshal
import multiprocessing
import pickle
import sqlite3
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from cordate.config import STATE_TOOLS
from cordate.config.loader import (
    AGENT_TOOLS,
    CLAIM_TOOLS,
    FrozenDict,
    TASK_MANAGE_TOOLS,
    TASK_TOOLS,
    freeze,
)
from cordate.config.schema import check_json, validate_value
from cordate.errors import ResearchError
from cordate.state.triggers import source_key
from cordate.state import discussion, messages
from cordate.state.tasks import TASK_ACTIONS as TASK_STATE_ACTIONS
from cordate.models import Principal
from cordate.task_requirements import claimable_group, group_claimable
from cordate.util import canonical_json, digest, new_id, utc_now
from . import receipt_checks, tasks
from . import workspace, shared_files
from .builtins import specs as builtin_specs
from cordate import progress
from cordate.spaces import location

if TYPE_CHECKING:
    from .project_scripts import _CachedProcessHandler

MAX_ARGUMENT_BYTES = 1024 * 1024
MAX_RESULT_BYTES = 1024 * 1024
WRITE_TOOLS = STATE_TOOLS - {
    "state.describe",
    "state.get",
    "state.query",
    "state.export",
}
TASK_STATE_TOOLS = frozenset("state." + action for action in TASK_STATE_ACTIONS)


@dataclass(frozen=True)
class ImplementationBinding:
    name: str
    handler: Callable
    version: str
    execution: str
    fingerprint: str
    script_owner: Callable | None = field(default=None, repr=False, compare=False)
    cached_worker: _CachedProcessHandler | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ToolSet:
    descriptors: list[dict]
    ids: frozenset[str]
    unavailable: dict[str, str] = field(default_factory=dict)
    bindings: dict[str, ImplementationBinding] = field(default_factory=dict, repr=False)
    definitions: dict[str, dict] = field(default_factory=dict, repr=False)
    scope: dict = field(default_factory=dict, repr=False)


def _state_operation_id(project_id, call_id, number):
    return "toolop_" + digest([project_id, call_id, number])


class _StateFacade:
    def __init__(self, context):
        self._context = context

    def call(self, tool, args, operation_id=None):
        if operation_id is not None:
            raise ResearchError(
                "operation_identity",
                "Tool state-operation identities are assigned by the core",
            )
        if tool not in STATE_TOOLS:
            raise ResearchError(
                "tool_forbidden",
                "The state facade only exposes registered state operations",
            )
        coroutine = self._context._state_call(tool, args)
        if self._context._mode == "async":
            return coroutine
        return asyncio.run_coroutine_threadsafe(coroutine, self._context._loop).result()


class ToolContext:
    """A restricted view of one trusted execution; not an OS security sandbox."""

    def __init__(
        self,
        registry,
        principal,
        call_id,
        call_key,
        mode,
        loop,
        checkpoint,
        cancel,
        tool_id,
        toolset,
        arguments,
    ):
        self._registry = registry
        self._principal = replace(
            principal,
            permission_layers=tuple(
                freeze(copy.deepcopy(x)) for x in principal.permission_layers
            ),
            selected_materials=freeze(copy.deepcopy(principal.selected_materials)),
        )
        self._call_id, self._call_key = call_id, call_key
        self._mode, self._loop, self._check, self._cancel = (
            mode,
            loop,
            checkpoint,
            cancel,
        )
        self._tool_id, self._toolset = tool_id, toolset
        self._arguments = arguments
        self._index = 0
        self._index_lock = threading.Lock()
        self._effects = []

    @property
    def state(self):
        return _StateFacade(self)

    @property
    def identity(self):
        return self._principal

    @property
    def effects(self):
        return copy.deepcopy(self._effects)

    async def _checkpoint(self):
        if self._cancel.is_set():
            raise ResearchError("execution_stopped", "Tool execution was asked to stop")
        self._registry._check_identity(self._principal)
        if self._tool_id not in self._registry._current_allowed(
            self._principal, self._toolset
        ):
            raise ResearchError(
                "tool_forbidden",
                "The running tool was revoked at this control boundary",
            )
        cached = self._registry.state.cached_access(self._tool_id, self._arguments)
        if not getattr(self._registry.state, "ready", True) and not cached:
            raise ResearchError(
                "state_not_ready",
                getattr(self._registry.state, "blocked_reason", None)
                or "Project state is not ready",
            )
        if self._check is not None:
            value = self._check()
            if inspect.isawaitable(value):
                await value
        else:
            await self._registry._default_checkpoint(self._principal, cached=cached)

    def checkpoint(self):
        if self._mode == "async":
            return self._checkpoint()
        return asyncio.run_coroutine_threadsafe(self._checkpoint(), self._loop).result()

    async def _state_call(self, tool, arguments):
        task = asyncio.current_task()
        self._registry._state_tasks.add(task)
        try:
            return await self._state_operation(tool, arguments)
        finally:
            self._registry._state_tasks.discard(task)

    async def _state_operation(self, tool, arguments):
        await self._checkpoint()
        if tool == "task.delegate":
            tool, arguments = tasks.delegate(self._registry.config, arguments)
        elif tool == "task.reply":
            tool, arguments = tasks.reply(self._registry.state, self._principal, arguments)
        elif tool in TASK_MANAGE_TOOLS:
            tool, arguments = tasks.manage(self._registry.state, tool, arguments)
        elif tool == "agent.send":
            tool, arguments = "state.append", messages.send_args(self._registry.config, self._principal, arguments)
        if tool in CLAIM_TOOLS:
            current = [
                copy.deepcopy(scope["permissions"])
                for scope in self._registry._current_scopes(self._principal, self._toolset)
                if "permissions" in scope
            ]
            principal = replace(
                self._principal,
                permission_layers=(*self._principal.permission_layers, *current),
            )
            if tool == "task.available":
                result = tasks.available_claimable(
                    self._registry.state, principal, arguments
                )
                if inspect.isawaitable(result):
                    result = await result
                return result
            operation_id = "toolclaim_" + digest(
                [principal.project_id, self._call_id]
            )
            return await tasks.claim_passive_task(
                self._registry.state, principal, arguments, operation_id=operation_id
            )
        with self._index_lock:
            number = self._index
            self._index += 1
        operation_id = _state_operation_id(self._principal.project_id, self._call_id, number)
        evidence_key = self._call_key + ":" + str(number)
        evidence = {
            "call_id": self._call_id,
            "operation_id": operation_id,
            "tool_id": tool,
            "arguments_digest": digest(arguments),
            "status": "started",
        }
        # Every call retains the original Principal; no system/admin authority is introduced.
        current = [
            copy.deepcopy(scope["permissions"])
            for scope in self._registry._current_scopes(self._principal, self._toolset)
            if "permissions" in scope
        ]
        principal = replace(
            self._principal,
            permission_layers=(*self._principal.permission_layers, *current),
        )
        if tool == "agent.peers":
            return messages.peers(self._registry.state, principal)
        discussion_write = False
        if tool == "task.discuss":
            tool, arguments = discussion.arguments(self._registry.state, principal, arguments)
            if tool is None:
                return arguments
            discussion_write = True
            evidence.update(tool_id=tool, arguments_digest=digest(arguments))
        record_result = tool == "task.record_result"
        if (
            tool not in WRITE_TOOLS
            and tool not in TASK_STATE_TOOLS
            and not record_result
            and not discussion_write
        ):
            return await self._registry.state.call(tool, arguments, principal, operation_id=operation_id)

        def record_intent(store):
            store.put_if_absent("tool_effects", evidence_key, evidence)

        result = await self._registry.state.call(
            "state.set_status" if record_result else tool, arguments, principal,
            operation_id=operation_id, on_registered=record_intent,
            **({"task_result": True} if record_result else {}))
        evidence["status"] = result.get("status", "unknown") if isinstance(result, dict) else "unknown"
        evidence["receipt"] = copy.deepcopy(result)
        self._registry.store.put_local("tool_effects", evidence_key, evidence)
        self._effects.append(copy.deepcopy(result))
        return result


class _ProcessState:
    def __init__(self, context):
        self.context = context

    def call(self, tool, args, operation_id=None):
        if operation_id is not None:
            raise ResearchError(
                "operation_identity", "State IDs are assigned by the core"
            )
        return self.context._rpc({"kind": "state", "tool": tool, "arguments": args})


class _ProcessContext:
    def __init__(self, connection, principal):
        self._connection, self.identity = connection, principal

    @property
    def state(self):
        return _ProcessState(self)

    def _rpc(self, request):
        self._connection.send(request)
        response = self._connection.recv()
        if response.get("error"):
            err = response["error"]
            raise ResearchError(err["code"], err["message"], err.get("details"))
        return response.get("result")

    def checkpoint(self):
        return self._rpc({"kind": "checkpoint"})


def _within_result_limit(value):
    encoded = canonical_json(value)
    return len(encoded) <= MAX_RESULT_BYTES and len(encoded.encode()) <= MAX_RESULT_BYTES


def _checked_result(result, schema):
    if schema is None:
        check_json(result)
    else:
        result = validate_value(result, schema, code="invalid_tool_result")
    if not _within_result_limit(result):
        raise ResearchError("tool_result_size", "Return a controlled artifact reference instead of an oversized result")
    return result


def _reportable(diagnostic):
    try:
        check_json(diagnostic)
        return _within_result_limit(diagnostic)
    except Exception:
        return False


def _tool_error(exc):
    """Keep a tool failure reportable over both the process pipe and the JSON ledger."""
    fallback = {"code": "tool_exception", "message": "Tool diagnostic could not be represented as bounded JSON"}
    if isinstance(exc, ResearchError):
        code, message, details = exc.code, exc.message, exc.details
    else:
        try:
            code, message, details = "tool_exception", f"{type(exc).__name__}: {exc}", None
        except Exception:  # Some third-party exceptions cannot format their own message.
            return fallback
    if not isinstance(code, str):
        return fallback
    if isinstance(message, str):
        header = {"code": code, "message": message}
        if details is not None:
            full = {**header, "details": details}
            if _reportable(full):
                return full
        if _reportable(header):
            return header
    summary = {**fallback, "code": code}
    return summary if _reportable(summary) else fallback


def _process_worker(connection, handler, arguments, principal, output_schema):
    try:
        # The parent rechecks the execution after spawn. A cancelled startup
        # closes the pipe or terminates the child without entering the tool.
        try:
            command = connection.recv()
        except EOFError:
            return
        if command != "run":
            return
        result = handler(arguments, _ProcessContext(connection, principal))
        if inspect.isawaitable(result):
            raise ResearchError(
                "tool_contract", "Process tools must be synchronous handlers"
            )
        check_json(result)
        connection.send({"kind": "result", "result": _checked_result(result, output_schema)})
    except BaseException as exc:
        connection.send({"kind": "error", "error": _tool_error(exc)})
    finally:
        connection.close()


def _receive_process_message(connection):
    if not connection.poll(.05):
        return None
    try:
        return connection.recv()
    except EOFError as exc:
        raise ResearchError("tool_process_exit", "Tool worker exited without a result") from exc


class _ProcessWork:
    """Hand a process or pipe operation to a thread while preserving its ownership."""

    def __init__(self, loop, operation, *args):
        self._lock = threading.Lock()
        self._pending = operation, args
        self._started = False
        self.future = loop.run_in_executor(None, self._run)

    def _run(self):
        with self._lock:
            pending = self._pending
            self._pending = None
            if pending is None:
                return None
            self._started = True
        operation, args = pending
        return operation(*args)

    async def drain(self):
        # The thread must claim the work before it can touch any handle.
        with self._lock:
            queued = not self._started
            if queued:
                self._pending = None
        if queued:
            self.future.cancel()
        await asyncio.gather(self.future, return_exceptions=True)


async def _close_process(starting, process, parent, child, pending_io):
    # A spawn can still own the pipe handles even after its awaiting task is cancelled.
    await starting.drain()
    try:
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
                # Reaping a started child must work while the default executor is occupied.
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 1
                delay = 0.001
                while process.is_alive():
                    if deadline is not None and loop.time() >= deadline:
                        process.kill()
                        deadline = None
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 0.02)
            process.join(timeout=0)
        process.close()
    finally:
        child.close()
        # Termination unblocks the pipe. Finish any read/write already using this
        # descriptor before closing it or letting the OS reuse its number.
        if pending_io is not None:
            await pending_io.drain()
        parent.close()


class ToolRegistry:
    def __init__(self, config, state, store):
        self.config, self.state, self.store = config, state, store
        self._implementations = {}
        self._script_bindings = {}
        self._script_files = None
        self._script_digest = None
        self._running = {}
        self._cancel = {}
        self._state_tasks = set()
        self._closing = False
        self._probe_owner = new_id("registry")
        self._builtins = {**builtin_specs(), **workspace.specs()}
        for name in shared_files.specs():
            self.register_implementation(name, shared_files.access, execution="async")
        for name in workspace.TOOLS:
            self.register_implementation(name, self._workspace_file, execution="thread")
        self.register_implementation("framework:read_progress",self._read_progress,execution="async")

    def _workspace_file(self, args, context):
        context.checkpoint()
        return workspace.access(self.store.path.parent, context.identity.instance_id,
                                context._toolset.scope["workspace_scope"], context._tool_id, args)

    async def _read_progress(self,args,context):
        await context.checkpoint()
        root,_=location(self.config.root)
        return await asyncio.to_thread(progress.read,root,context._toolset.scope["progress_input"],args)

    def _can_read_input(self, allowed):
        return bool({"state.describe","state.get","state.query"} & allowed) or any(
            spec.get("implementation")=="cordate_tools:read_asset"
            for key,spec in self.config.tools.items() if key in allowed)

    def set_config(self, config):
        if config.project_id != self.config.project_id:
            raise ResearchError(
                "identity_change", "Tools cannot change project identity"
            )
        if config is not self.config:
            # Existing ToolSets own their pinned bindings. The registry serves the active configuration.
            self._script_bindings.clear()
            self._script_files = None
            self._script_digest = None
        self.config = config

    def register_implementation(self, name, handler, version="1", execution="thread"):
        if not isinstance(name, str) or not name or not callable(handler):
            raise ResearchError(
                "tool_binding", "An explicit name and callable handler are required"
            )
        if execution not in {"thread", "async", "process"}:
            raise ResearchError("tool_binding", "Unknown execution environment")
        if execution == "async" and not inspect.iscoroutinefunction(handler):
            raise ResearchError("tool_binding", "Async binding needs an async handler")
        if execution != "async" and inspect.iscoroutinefunction(handler):
            raise ResearchError(
                "tool_binding", "Sync workers cannot bind an async handler"
            )
        try:
            inspect.signature(handler).bind({}, None)
        except (TypeError, ValueError) as exc:
            raise ResearchError(
                "tool_binding", "Handler must accept (arguments, context)"
            ) from exc
        if execution == "process":
            try:
                pickle.dumps(handler)
            except Exception as exc:
                raise ResearchError(
                    "tool_binding", "Process handler must be importable and picklable"
                ) from exc
        code = getattr(handler, "__code__", None)
        fingerprint = digest(
            marshal.dumps(code)
            if code is not None
            else (
                handler.__class__.__module__ + "." + handler.__class__.__qualname__
            ).encode()
        )
        old = self._implementations.get(name)
        if old and old.version == str(version) and old.fingerprint != fingerprint:
            raise ResearchError(
                "tool_binding", "Changed implementation requires a new version"
            )
        binding = ImplementationBinding(
            name, handler, str(version), execution, fingerprint
        )
        self._implementations[name] = binding
        return binding

    def _definitions(self):
        definitions = {**self._builtins, **self.config.tools}
        if any(schema.get("kind") in shared_files.FILE_MATERIAL_KINDS for schema in self.config.states.values()):
            definitions.update(shared_files.specs())
        if not any(schema.get("kind")=="message_board" for schema in self.config.states.values()):
            definitions.pop("state.board",None)
        if not any(schema.get("proposal") for schema in self.config.states.values()):
            definitions.pop("state.propose", None)
        return definitions

    def _script_binding(self, spec):
        from .project_scripts import load_callable, process_handler, snapshot_digest

        reference = spec["implementation"]
        config = self.config
        files = config._files
        if self._script_files is not files:
            version = snapshot_digest(config)
            if version != self._script_digest:
                self._script_bindings.clear()
            self._script_digest = version
            self._script_files = files if isinstance(files, FrozenDict) else None
        version = self._script_digest
        execution = spec.get("execution", "thread")
        key = (Path(config.root).resolve(), reference, version, execution)
        if key in self._script_bindings:
            return self._script_bindings[key]
        handler, loaded_version = load_callable(config, reference, managed=True)
        if loaded_version != version:
            raise ResearchError("script_snapshot", "Script configuration changed during binding")
        # Validate the real exported function before wrapping spawn handlers.
        if inspect.iscoroutinefunction(handler) != (execution == "async"):
            raise ResearchError(
                "tool_binding", "Script function and configured execution mode disagree"
            )
        try:
            inspect.signature(handler).bind({}, None)
        except (TypeError, ValueError) as exc:
            raise ResearchError(
                "tool_binding", "Project script must accept (arguments, context)"
            ) from exc
        # Helper modules and data files are part of the implementation identity,
        # not just the exported function's bytecode. Existing ToolSets retain
        # their old binding while the next round resolves the new snapshot.
        identity = digest([reference, version, execution])
        if execution == "process":
            worker = process_handler(config, reference)
            binding = ImplementationBinding(reference, worker, identity, execution, identity,
                                            script_owner=handler, cached_worker=worker.pinned_worker(version))
        else:
            binding = ImplementationBinding(reference, handler, identity, execution, identity)
        self._script_bindings[key] = binding
        return binding

    def _check_identity(self, principal):
        if (
            not isinstance(principal, Principal)
            or principal.project_id != self.config.project_id
            or principal.node_id != self.config.node_id
        ):
            raise ResearchError(
                "identity_forbidden",
                "Tool identity does not belong to this project node",
            )
        if principal.admin and principal.kind in {"operator", "system"}:
            return
        role = self.config.characters.get(principal.role_id)
        if role is None:
            raise ResearchError(
                "role_forbidden", "The role is not present in the effective project"
            )
        if (
            role.get("placement") == "master_only"
            and self.config.project.get("master_node_id") != principal.node_id
        ):
            raise ResearchError(
                "placement_forbidden",
                "This role can only execute on the current project master",
            )
        if not principal.instance_id or not principal.execution_id:
            raise ResearchError(
                "execution_identity",
                "Agent tool calls require a trusted instance and execution",
            )

    async def _default_checkpoint(self, principal, *, cached=False):
        """Direct library users receive the same confirmed-admission guard."""
        if not self.state.ready and not cached:
            raise ResearchError(
                "state_not_ready",
                self.state.blocked_reason or "Project state is not ready",
            )
        control = await self.state.control_snapshot("project")
        if principal.admin and principal.kind in {"operator", "system"}:
            return
        if control["project"]["status"] != "running":
            raise ResearchError(
                "project_stopped", "Project does not currently permit research work"
            )
        execution = self.state._control()["executions"].get(principal.execution_id)
        if (
            not execution
            or execution.get("fenced")
            or execution.get("finished")
            or any(
                execution.get(key) != getattr(principal, key)
                for key in ("node_id", "role_id", "instance_id")
            )
        ):
            raise ResearchError(
                "execution_not_active",
                "Tool call requires a current confirmed execution grant",
            )

    def _selected_definitions(self, resolved):
        definitions = self._definitions()
        allowed = set(definitions)
        explicit = set()
        selections = resolved.get("tools_selections", ["all"])
        for index, selection in enumerate(selections):
            if selection == "all":
                continue
            if not isinstance(selection, (list, tuple)) or any(
                not isinstance(x, str) for x in selection
            ):
                raise ResearchError(
                    "tool_selection", "Tool selection must be all or a list"
                )
            values = set(selection)
            if len(values) != len(selection) or not values.issubset(allowed):
                raise ResearchError(
                    "tool_selection",
                    "Explicit tools are unknown, duplicated or exceed the inherited scope",
                )
            allowed &= values
            if index > 0:
                explicit |= values
        if not resolved.get("workspace_scope"):
            allowed -= workspace.TOOLS
        layers = resolved.get("permissions_layers")
        if not messages.send_available(self.config, layers):
            allowed -= AGENT_TOOLS
        if layers is not None and not any(
                schema["kind"] == "list" and not schema.get("proposal")
                and all("update" in layer.get("write",{}).get(m,{}).get("actions",()) for layer in layers)
                for m,schema in self.config.states.items()):
            allowed.discard("state.update")
        selected_task_tools = {tool for selection in selections if isinstance(selection, (list, tuple))
                               for tool in selection if tool in TASK_TOOLS}
        if "task.delegate" not in selected_task_tools and not tasks.writable_routes(
            self.config, layers or (), role_id=resolved.get("character")
        ):
            allowed.discard("task.delegate")
        if "task.reply" not in selected_task_tools and not tasks.may_reply(self.config, resolved):
            allowed.discard("task.reply")
        task_material = (self.config.raw.get("tasks") or {}).get("material")
        manage_allowed = bool(
            task_material
            and layers is not None
            and all(
                "update"
                in layer.get("write", {}).get(task_material, {}).get("actions", ())
                for layer in layers
            )
        )
        if not manage_allowed:
            allowed -= TASK_MANAGE_TOOLS
        if not any(rule.get("discussion") for rule in getattr(self.config, "triggers", {}).values()):
            allowed.discard("task.discuss")
        selected_claim_tools = {
            tool
            for selection in selections
            if isinstance(selection, (list, tuple))
            for tool in selection
            if tool in CLAIM_TOOLS
        }
        group_config = resolved.get("group_config")
        if (
            selected_claim_tools
            and (self.config.raw.get("triggers") or self.config.raw.get("tasks"))
            and claimable_group(group_config)
        ):
            allowed -= CLAIM_TOOLS - selected_claim_tools
        else:
            allowed -= CLAIM_TOOLS
        required = set(resolved.get("required_tools", ()))
        if not required.issubset(allowed):
            raise ResearchError(
                "required_tool", "Required tools are excluded by effective selection"
            )
        return definitions, allowed, explicit, required

    def _descriptors(self, definitions, resolved):
        descriptors = [
            {"id": name, "name": name, "description": spec["description"],
             "input_schema": copy.deepcopy(spec["input_schema"]), "output_schema": copy.deepcopy(spec["output_schema"]),
             **({"ends_round": True} if spec.get("ends_round") else {})}
            for name, spec in definitions.items()
        ]

        readable = [name for name in self.config.states if all(name in layer.get("read",{})
                    for layer in resolved.get("permissions_layers", []))]
        kinds = {self.config.states[k]["kind"] for k in readable}
        for tool in descriptors:
            props = tool["input_schema"].get("properties", {})
            if tool["id"] == "state.query":
                # Keep compatibility spellings in the receiver, not in model instructions.
                for alias in ("where", "sort"):
                    props.pop(alias, None)
                props["order_by"] = {"type":"string","description":"排序字段，前置 - 为最近优先，例如 -updated_at"}
                if "graph" not in kinds:
                    props.pop("relation", None)
                if "message_board" not in kinds:
                    props.pop("thread_ref", None)
                props["filter"]["description"] = "可按业务字段或系统信息筛选。最近七天用 {within_days:7}；历史按 actor.role_id，待办按 role。"
            elif tool["id"] == "state.get" and "message_board" not in kinds:
                props.pop("board_version", None)
            elif tool["id"] == "state.append":
                entry = props["entry"]
                if "message_board" not in {self.config.states[m]["kind"] for m in self.config.states
                                          if all(m in layer.get("write",{}) for layer in resolved.get("permissions_layers", []))}:
                    entry.get("properties",{}).pop("topic_title",None)
                entry.get("properties",{}).pop("domain",None)
                entry["description"] = "普通列表直接填写业务字段和值；文件条目使用 record_type、domain.path 和 content_ref。"
            elif tool["id"] == "task.delegate":
                routes = tasks.writable_routes(
                    self.config,
                    resolved.get("permissions_layers", ()),
                    role_id=resolved.get("character"),
                )
                if routes:
                    props["rule"]["enum"] = routes
        return descriptors

    def configured_descriptors(self, resolved):
        definitions, allowed, _, _ = self._selected_definitions(resolved)
        return self._descriptors({k: definitions[k] for k in sorted(allowed)}, resolved)

    def resolve_tools(self, resolved, principal):
        self._check_identity(principal)
        definitions, allowed, explicit, required = self._selected_definitions(resolved)
        unavailable, bindings, selected_defs = {}, {}, {}
        if resolved.get("progress_input") and self._can_read_input(allowed):
            definitions[progress.READER]=progress.reader_spec()
            allowed.add(progress.READER)
        for tool_id in sorted(allowed):
            spec = definitions[tool_id]
            if tool_id not in (
                STATE_TOOLS | TASK_TOOLS | TASK_MANAGE_TOOLS | AGENT_TOOLS | CLAIM_TOOLS
            ):
                binding = (
                    self._script_binding(spec)
                    if spec["implementation"].startswith("script:")
                    else self._implementations.get(spec["implementation"])
                )
                if binding is None:
                    unavailable[tool_id] = "implementation_not_registered"
                    continue
                bindings[tool_id] = binding
            selected_defs[tool_id] = copy.deepcopy(spec)
        missing = (required | (explicit & allowed)) & set(unavailable)
        if missing:
            raise ResearchError(
                "required_tool_unavailable",
                "Selected or required tools are unavailable",
                {"tools": {k: unavailable[k] for k in sorted(missing)}},
            )
        descriptors = self._descriptors(selected_defs, resolved)
        return ToolSet(
            descriptors,
            frozenset(selected_defs),
            unavailable,
            bindings,
            selected_defs,
            {
                "group_id": resolved.get("group"),
                "workspace_scope": resolved.get("workspace_scope"),
                "workspace_policy": resolved.get("workspace_policy"),
                "progress_input": resolved.get("progress_input"),
                "flow_id": resolved.get("flow_id"),
                "step_id": resolved.get("step_id"),
                "config_version": self.config.version,
            },
        )

    def _current_scopes(self, principal, toolset):
        role = self.config.characters.get(principal.role_id, {})
        scopes = [role]
        group_id = toolset.scope.get("group_id")
        if group_id is not None:
            group = self.config.groups.get(group_id)
            if group is None:
                raise ResearchError(
                    "group_removed", "This instance group is no longer configured"
                )
            if group["character"] != principal.role_id:
                raise ResearchError(
                    "role_forbidden",
                    "Instance group no longer belongs to its original role",
                )
            scopes.append(group)
            # Running selection/mode changes apply at the next boundary. An old
            # executable step retains its snapshot, plus any currently tightened
            # constraints on that same stable flow/step if it still exists.
            flow = self.config.flows.get(toolset.scope.get("flow_id"), {})
            for step in flow.get("steps", ()):
                if step["id"] == toolset.scope.get("step_id"):
                    scopes.append(step)
                    break
        return scopes

    def _current_allowed(self, principal, toolset):
        definitions = self._definitions()
        allowed = set(definitions)
        scopes = self._current_scopes(principal, toolset)
        for scope in scopes:
            selection = scope.get("tools", "all")
            if selection != "all":
                allowed &= set(selection)
        if AGENT_TOOLS & allowed:
            layers = [*principal.permission_layers, *(scope["permissions"] for scope in scopes if "permissions" in scope)]
            if not messages.send_available(self.config, layers):
                allowed -= AGENT_TOOLS
        if (not toolset.scope.get("workspace_scope") or self.config.version != toolset.scope.get("config_version")
                or digest(self.state.node_policy(principal.node_id)) != toolset.scope.get("workspace_policy")):
            allowed -= workspace.TOOLS
        selected_claim_tools = {
            tool
            for scope in scopes
            if isinstance(scope.get("tools"), (list, tuple))
            for tool in scope["tools"]
            if tool in CLAIM_TOOLS
        }
        layers = [
            *principal.permission_layers,
            *(scope["permissions"] for scope in scopes if "permissions" in scope),
        ]
        task_material = (self.config.raw.get("tasks") or {}).get("material")
        if not (
            task_material
            and layers
            and all(
                "update"
                in layer.get("write", {}).get(task_material, {}).get("actions", ())
                for layer in layers
            )
        ):
            allowed -= TASK_MANAGE_TOOLS
        group_id = toolset.scope.get("group_id")
        if (
            selected_claim_tools
            and (self.config.raw.get("triggers") or self.config.raw.get("tasks"))
            and group_claimable(self.config, group_id)
        ):
            allowed -= CLAIM_TOOLS - selected_claim_tools
        else:
            allowed -= CLAIM_TOOLS
        if toolset.scope.get("progress_input") and self._can_read_input(allowed):
            allowed.add(progress.READER)
        return allowed

    def _auth_digest(self, principal, toolset, tool_id, args):
        policy = self.state.node_policy(principal.node_id)
        source_scope = None
        if tool_id == progress.READER:
            root, _ = location(self.config.root)
            manifest = progress.manifest_for(root, toolset.scope["progress_input"])
            source_scope = manifest.get("read_scope")
        board_epoch = {}
        material = args.get("material")
        if (tool_id in {"state.get", "state.query", "state.export"} and isinstance(material,str)
                and self.config.states.get(material,{}).get("kind") == "message_board"):
            from ..state.boards import epoch
            from ..state.permissions import Permissions
            board_epoch = epoch(self.state,material,Permissions(self.state,principal).owner(material))
        return digest(
            {
                **board_epoch,
                **({"node_policy": policy} if policy is not None else {}),
                **({"progress_scope": source_scope} if source_scope else {}),
                "permission_layers": principal.permission_layers,
                "selected_materials": principal.selected_materials,
                "admin": principal.admin,
                "current": [
                    scope["permissions"]
                    for scope in self._current_scopes(principal, toolset)
                    if "permissions" in scope
                ],
            }
        )

    def _require_open(self):
        if self._closing:
            raise ResearchError("tool_registry_closed", "Tool registry is closing")

    async def invoke(
        self, tool_id, arguments, principal, call_id, toolset=None, checkpoint=None
    ):
        base = {"call_id": call_id, "tool_id": tool_id}
        try:
            self._require_open()
            self._check_identity(principal)
            if not isinstance(tool_id, str) or not tool_id:
                raise ResearchError("tool_identity", "A registered tool ID is required")
            if not isinstance(call_id, str) or not call_id or len(call_id) > 512:
                raise ResearchError(
                    "call_identity", "A stable bounded call ID is required"
                )
            if toolset is None:
                role = self.config.characters.get(principal.role_id, {})
                toolset = self.resolve_tools(
                    {
                        "tools_selections": [role.get("tools", "all")],
                        "required_tools": role.get("required_tools", []),
                        "permissions_layers": [role.get("permissions", {}), *principal.permission_layers],
                    },
                    principal,
                )
            if tool_id not in toolset.ids or tool_id not in self._current_allowed(
                principal, toolset
            ):
                raise ResearchError(
                    "tool_forbidden", "Tool is not allowed for this execution"
                )
            spec = toolset.definitions[tool_id]
            if tool_id == "state.query" and isinstance(arguments,dict):
                arguments = dict(arguments)
                for key in ("order_by","sort"):
                    value = arguments.get(key)
                    if isinstance(value,str):
                        arguments[key] = [{"field":value.removeprefix("-"), "direction":"desc" if value.startswith("-") else "asc"}]
            args = validate_value(arguments, spec["input_schema"])
            if len(canonical_json(args).encode()) > MAX_ARGUMENT_BYTES:
                raise ResearchError(
                    "tool_arguments_size",
                    "Tool arguments exceed the bounded request size",
                )
            if checkpoint is not None:
                checked = checkpoint()
                if inspect.isawaitable(checked):
                    await checked
            else:
                await self._default_checkpoint(principal, cached=self.state.cached_access(tool_id, args))
            # Registration and shutdown share this loop, with no await between this check and registration.
            self._require_open()
            binding = toolset.bindings.get(tool_id)
            binding_id = (
                [binding.name, binding.version, binding.fingerprint, binding.execution]
                if binding
                else ["state", "1", tool_id]
            )
            identity = {
                key: getattr(principal, key)
                for key in (
                    "project_id",
                    "node_id",
                    "role_id",
                    "instance_id",
                    "execution_id",
                    "kind",
                    "subject_id",
                )
            }
            signature = digest(
                {
                    "tool": tool_id,
                    "arguments": args,
                    "identity": identity,
                    "binding": binding_id,
                    "schema": spec["input_schema"],
                }
            )
            call_key = digest([principal.project_id, call_id])
            if self.store.get_local("tool_calls", call_key) is None:
                pending = self._execution_effects_status(
                    principal.execution_id, exclude=call_key, include_running=False
                )
                # Independent offline appends retain their own receipt and record ID.
                if not pending["ready"] and not (
                    self.state.cached_access(tool_id, args)
                    and all(e.get("handler_finished") and e.get("operations")
                            and all(op["status"] == "saved_locally" for op in e["operations"])
                            for e in pending["unresolved"])
                ):
                    raise ResearchError(
                        "effects_pending",
                        "Resolve existing tool effects before starting another call",
                        {"unresolved": pending["unresolved"]},
                    )
            auth = self._auth_digest(principal, toolset, tool_id, args)
            record = {
                **base,
                "signature": signature,
                "authorization": auth,
                "status": "running",
                "identity": identity,
                "binding": binding_id,
                "created_at": utc_now(),
            }
            fresh = self.store.put_if_absent("tool_calls", call_key, record)
            if not fresh:
                old = self.store.get_local("tool_calls", call_key)
                if old.get("signature") != signature:
                    raise ResearchError(
                        "call_conflict",
                        "Call ID was already used for a different tool, input, execution or implementation",
                    )
                if old["status"] in {"completed", "failed"}:
                    result = copy.deepcopy(old["response"])
                    if old.get("authorization") != auth:
                        result = self._redact_result(result)
                    return result
                evidence = self._call_effects(call_key)
                recovered = self._recover_receipts(call_key, old, evidence)
                if recovered is not None:
                    return (
                        recovered
                        if old.get("authorization") == auth
                        else self._redact_result(recovered)
                    )
                # Only an acknowledged pre-order file wait can resubmit its one
                # registered native state operation. Never rerun a project handler.
                if (binding is not None or tool_id not in WRITE_TOOLS or old.get("authorization") != auth
                        or call_key in self._running or not self._pending_file_effect(evidence, old)):
                    return {
                        **base, "status": "unknown",
                        "error": {"code": "call_unresolved",
                                  "message": "The original call is still running or needs recovery; it was not restarted"},
                    }
                record = old
            cancel = threading.Event()
            self._cancel[call_key] = cancel
            context = ToolContext(
                self,
                principal,
                call_id,
                call_key,
                (
                    "async"
                    if binding is None or binding.execution == "async"
                    else "thread"
                ),
                asyncio.get_running_loop(),
                checkpoint,
                cancel,
                tool_id,
                toolset,
                args,
            )
            task = asyncio.create_task(
                self._execute(tool_id, args, spec, binding, context, record, call_key)
            )
            self._running[call_key] = task
            def release_handles(finished):
                if self._running.get(call_key) is finished:
                    self._running.pop(call_key)
                    self._cancel.pop(call_key, None)
            task.add_done_callback(release_handles)
            try:
                response = await asyncio.shield(task)
                try:
                    still_allowed = tool_id in self._current_allowed(principal, toolset)
                    same_authority = auth == self._auth_digest(principal, toolset, tool_id, args)
                except ResearchError:
                    still_allowed = same_authority = False
                return (
                    response
                    if still_allowed and same_authority
                    else self._redact_result(response)
                )
            except asyncio.CancelledError:
                cancel.set()
                # A thread or remote side effect may still exist. The running task keeps its evidence.
                self.store.cas_local(
                    "tool_calls",
                    call_key,
                    "status",
                    "running",
                    {**record, "status": "unknown"},
                )
                return {
                    **base,
                    "status": "unknown",
                    "error": {
                        "code": "tool_cancelled",
                        "message": "Cancellation requested; original effects require verification",
                    },
                }
        except ResearchError as exc:
            return {**base, "status": "failed", "error": _tool_error(exc)}

    @staticmethod
    def _redact_result(result):
        result = copy.deepcopy(result)
        result.pop("result", None)
        effects = result.pop("effects", [])
        if effects:
            result["effect_refs"] = [
                {"operation_id": x.get("operation_id"), "status": x.get("status")}
                for x in effects
                if isinstance(x, dict)
            ]
        result["error"] = {
            "code": "result_delivery_restricted",
            "message": "Prior result is withheld because current state authorization changed",
        }
        return result

    def _execution_calls(self, execution_id, changed_run=None):
        fields = """c.key,json_extract(c.value,'$.status'),json_extract(c.value,'$.handler_finished'),
                    json_extract(c.value,'$.call_id'),json_extract(c.value,'$.tool_id')"""
        if changed_run is None:
            source = "FROM local c WHERE c.namespace='tool_calls' AND json_extract(c.value,'$.identity.execution_id') IS ?"
            order = "c.key"
            params = (execution_id,)
        else:
            source = """FROM temp.tool_probe_work w CROSS JOIN local c WHERE w.run=? AND c.namespace='tool_calls'
                        AND c.key=w.call_key AND json_extract(c.value,'$.identity.execution_id') IS ?"""
            order = "w.call_key"
            params = (changed_run, execution_id)
        after = None
        while True:
            # Close the cursor before updating evidence in the same table.
            predicate = f" AND {order}>?" if after is not None else ""
            with self.store.lock:
                page = self.store.db.execute(f"SELECT {fields} {source}{predicate} ORDER BY {order} LIMIT 128",
                    (*params, after) if after is not None else params).fetchall()
            yield from page
            if len(page) < 128:
                return
            after = page[-1][0]

    def triggered_by_execution(self, execution_id, trigger_id, material):
        """Match committed writes to their exact occurrence, even if feedback arrived first."""
        events = self.state._control()["trigger_events"]
        found = {}
        for call_key, *_ in self._execution_calls(execution_id):
            for _, effect in self._call_effects(call_key):
                op = effect["operation_id"]
                receipt = self.store.operation_receipt(op) or effect.get("receipt") or {}
                result = receipt.get("result", {})
                if receipt.get("status") != "committed" or result.get("material") != material:
                    continue
                operation = self.store.operation(op)
                if not operation:
                    continue
                command = operation["command"]
                before = command.get("expected_revision", 0)
                changed = command.get("args", {}).get("id")
                for record_id in result.get("record_ids", ()):
                    revision = before + 1 if changed == record_id and isinstance(before, int) else 1
                    event_id = digest([source_key(trigger_id, material, record_id), revision])
                    if event_id in events:
                        found[event_id] = None
        return list(found)

    def _call_effects(self, call_key):
        # Keys consist of the call digest, a colon, and the decimal effect number.
        with self.store.lock:
            return [(key,json.loads(value)) for key,value in self.store.db.execute(
                "SELECT key,value FROM local WHERE namespace='tool_effects' AND key>=? AND key<? ORDER BY key",
                (call_key + ":", call_key + ";"))]

    def _pending_file_effect(self, evidence_rows, record):
        if len(evidence_rows) != 1:
            return False
        _, effect = evidence_rows[0]
        op = _state_operation_id(self.config.project_id, record["call_id"], 0)
        receipt = effect.get("receipt") or {}
        error = receipt.get("error") or {}
        details = error.get("details")
        if (effect.get("operation_id") != op or effect.get("tool_id") != record["tool_id"]
                or receipt.get("operation_id") != op or receipt.get("status") != "unknown"
                or error.get("code") != "content_not_ready" or not isinstance(details,dict)
                or details.get("pending_attachment") != op):
            return False
        original = self.store.operation(op)
        return (original is not None and original["command"].get("operation_id") == op
                and original["command"].get("action") == record["tool_id"].removeprefix("state."))

    def _recover_receipts(self, call_key, record, evidence_rows=None):
        effects = []
        if evidence_rows is None:
            evidence_rows = self._call_effects(call_key)
        for key, evidence in evidence_rows:
            receipt = self.store.operation_receipt(evidence["operation_id"])
            if receipt and receipt.get("status") in {"committed", "rejected"}:
                effects.append(copy.deepcopy(receipt))
                self.store.put_local(
                    "tool_effects",
                    key,
                    {
                        **evidence,
                        "status": receipt.get("status", "unknown"),
                        "receipt": receipt,
                    },
                )
        if not effects:
            return None
        base = {
            "call_id": record["call_id"],
            "tool_id": record["tool_id"],
            "effects": effects,
        }
        if record["tool_id"] in WRITE_TOOLS and len(effects) == 1:
            response = {**base, "status": "completed", "result": effects[0]}
            self.store.put_local(
                "tool_calls",
                call_key,
                {
                    **record,
                    "status": "completed",
                    "handler_finished": True,
                    "response": response,
                    "finished_at": utc_now(),
                },
            )
            return response
        return {
            **base,
            "status": "unknown",
            "error": {
                "code": "call_unresolved",
                "message": "Known state effects recovered; the original handler result remains unknown",
            },
        }

    def _execution_effects_status(
        self, execution_id, *, exclude=None, include_running=True
    ):
        # Most probes update only TEMP data. Acquire the main writer only if an actual
        # receipt repair needs to write and a concurrent writer has overtaken our WAL view.
        try:
            with self.store.transaction(immediate=False, savepoint=True):
                return self._inspect_effects(execution_id, exclude, include_running)
        except sqlite3.OperationalError as exc:
            if self.store.db.in_transaction or (getattr(exc,"sqlite_errorcode",0) & 255) != sqlite3.SQLITE_BUSY:
                raise
        with self.store.transaction():
            return self._inspect_effects(execution_id, exclude, include_running)

    def _inspect_effects(self, execution_id, exclude, include_running):
        unresolved = []
        run, cold = receipt_checks.begin(self.store.db, execution_id, self._probe_owner)
        for key, status, finished, call_id, tool_id in self._execution_calls(execution_id,None if cold else run):
            if key == exclude:
                self.store.db.execute("INSERT OR IGNORE INTO temp.tool_probe_work VALUES(?,?)", (run,key))
                continue
            evidence = self._call_effects(key)
            recovering = status in {"unknown", "running"}
            if recovering:
                record = self.store.get_local("tool_calls", key)
                self._recover_receipts(key, record, evidence)
                record = self.store.get_local("tool_calls", key)
                status, finished = record["status"], record.get("handler_finished", False)
            pending_ops = []
            authoritative = True
            for _, effect in evidence:
                confirmed = self.store.operation_receipt(effect["operation_id"])
                if not confirmed or confirmed.get("status") not in {"committed","rejected"}:
                    authoritative = False
                receipt = confirmed or effect.get("receipt") or {}
                if receipt.get("status") not in {"committed", "rejected"}:
                    pending_ops.append(
                        {
                            "operation_id": effect["operation_id"],
                            "status": receipt.get(
                                "status", effect.get("status", "unknown")
                            ),
                        }
                    )
            task = self._running.get(key)
            live = task is not None and not task.done()
            uncertain = status == "unknown" or (
                status == "running" and not live
            )
            if (
                pending_ops
                or uncertain
                or (include_running and (live or status == "running"))
            ):
                unresolved.append(
                    {
                        "call_id": call_id,
                        "tool_id": tool_id,
                        "status": status,
                        "handler_running": live,
                        "handler_finished": bool(finished),
                        "operations": pending_ops,
                    }
                )
            if live or status not in {"completed","failed"} or not authoritative:
                if cold:
                    self.store.db.execute("INSERT OR IGNORE INTO temp.tool_probe_work VALUES(?,?)", (run,key))
            elif not cold or recovering:
                self.store.db.execute("DELETE FROM temp.tool_probe_work WHERE run=? AND call_key=?", (run,key))
        return {"ready": not unresolved, "unresolved": unresolved}

    def execution_effects_status(self, execution_id):
        """Trusted recovery/settlement probe, not a model tool; never replays work."""
        return self._execution_effects_status(execution_id)

    def retire_execution(self, execution_id):
        """After core-confirmed termination, remove result bodies but retain dedupe tombstones."""
        scope = """c.namespace='tool_calls' AND json_extract(c.value,'$.identity.execution_id') IS ?
                    AND json_extract(c.value,'$.status') IN ('completed','failed')"""
        response = """json_object('call_id',json_extract(c.value,'$.call_id'),
            'error',json_object('code','result_retired','message','Confirmed execution ended; result payload was retired'),
            'status',json_extract(c.value,'$.status'),'tool_id',json_extract(c.value,'$.tool_id'))"""
        with self.store.transaction():
            receipt_checks.forget(self.store.db, execution_id)
            self.store.db.execute(f"""UPDATE local AS c INDEXED BY local_tool_call_execution
                SET value=json_set(value,'$.response',{response})
                WHERE {scope} AND CASE WHEN json_extract(c.value,'$.response.error.code')='result_retired'
                    THEN json_extract(c.value,'$.response') IS NOT {response} ELSE 1 END""", (execution_id,))
            # Use the same indexed digest prefix as _call_effects. Only the
            # local copy of each receipt is dropped. Iterate compact call rows.
            self.store.db.execute(f"""UPDATE local SET value=json_remove(value,'$.receipt')
                WHERE rowid IN (
                    SELECT e.rowid FROM local c INDEXED BY local_tool_call_execution CROSS JOIN local e
                    WHERE {scope} AND e.namespace='tool_effects'
                      AND e.key>=c.key || ':' AND e.key<c.key || ';'
                      AND json_type(e.value,'$.receipt') IS NOT NULL)""", (execution_id,))

    async def _execute(self, tool_id, args, spec, binding, context, record, call_key):
        response = {"call_id": context._call_id, "tool_id": tool_id}
        handler_finished = True
        try:
            await context._checkpoint()
            output_schema = None if tool_id in STATE_TOOLS else spec["output_schema"]
            if binding is None:
                result = await context._state_call(tool_id, args)
            elif binding.execution == "async":
                result = await binding.handler(args, context)
            elif binding.execution == "thread":
                result = await asyncio.to_thread(binding.handler, args, context)
                if inspect.isawaitable(result):
                    raise ResearchError(
                        "tool_contract", "A synchronous handler returned an awaitable"
                    )
            else:
                result = await self._run_process(binding, args, context, output_schema)
            result = _checked_result(result, output_schema)
            writes = tool_id in (
                WRITE_TOOLS | TASK_TOOLS | TASK_MANAGE_TOOLS | {"agent.send", "task.claim"}
            )
            if tool_id == "task.discuss":
                writes = "text" in args
            if writes and result.get("status") not in {
                "committed",
                "rejected",
            }:
                response.update(status="unknown", result=result)
            else:
                response.update(status="completed", result=result)
        except ResearchError as exc:
            response.update(status="failed", error=_tool_error(exc))
        except asyncio.CancelledError:
            context._cancel.set()
            handler_finished = False
            response.update(
                status="unknown",
                error={
                    "code": "tool_interrupted",
                    "message": "Tool execution ended without a verified final result",
                },
            )
        except Exception as exc:
            response.update(status="failed", error=_tool_error(exc))
        finally:
            if context._effects:
                response["effects"] = context.effects
        self.store.put_local(
            "tool_calls",
            call_key,
            {
                **record,
                "status": response["status"],
                "handler_finished": handler_finished,
                "response": copy.deepcopy(response),
                "finished_at": utc_now(),
            },
        )
        return response

    async def _run_process(self, binding, args, context, output_schema):
        mp = multiprocessing.get_context("spawn")
        worker = binding.cached_worker
        if worker is None or not worker.directory.exists():
            worker = binding.handler
        parent, child = mp.Pipe()
        process = mp.Process(
            target=_process_worker,
            args=(child, worker, args, context.identity, output_schema),
            daemon=True,
        )
        loop = asyncio.get_running_loop()
        pending_io = None
        try:
            starting = _ProcessWork(loop, process.start)
        except BaseException:
            parent.close()
            child.close()
            process.close()
            raise
        try:
            await asyncio.shield(starting.future)
            child.close()
            await context._checkpoint()
            parent.send("run")
            while True:
                await context._checkpoint()
                pending_io = _ProcessWork(loop, _receive_process_message, parent)
                message = await asyncio.shield(pending_io.future)
                if message is None:
                    if not process.is_alive() and not parent.poll():
                        raise ResearchError("tool_process_exit", "Tool worker exited without a result")
                    continue
                if message["kind"] == "result":
                    return message["result"]
                if message["kind"] == "error":
                    err = message["error"]
                    raise ResearchError(err["code"], err["message"], err.get("details"))
                try:
                    if message["kind"] == "checkpoint":
                        await context._checkpoint()
                        reply = {"result": None}
                    elif message["kind"] == "state":
                        if message["tool"] not in STATE_TOOLS:
                            raise ResearchError("tool_forbidden", "Worker requested a non-state operation")
                        reply = {"result": await context._state_call(message["tool"], message["arguments"])}
                    else:
                        raise ResearchError("tool_process_protocol", "Unknown worker request")
                except ResearchError as exc:
                    reply = {"error": exc.to_dict()}
                pending_io = _ProcessWork(loop, parent.send, reply)
                del reply  # The sender releases large state reads as soon as the transfer finishes.
                await asyncio.shield(pending_io.future)
        finally:
            cleanup = asyncio.create_task(_close_process(starting, process, parent, child, pending_io))
            cancelled = False
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
            cleanup.result()
            if cancelled:
                raise asyncio.CancelledError

    def call_status(self, principal, call_id):
        self._check_identity(principal)
        record = self.store.get_local(
            "tool_calls", digest([principal.project_id, call_id])
        )
        if not record:
            return None
        identity = record.get("identity", {})
        if (
            identity.get("instance_id") != principal.instance_id
            or identity.get("execution_id") != principal.execution_id
        ):
            raise ResearchError(
                "call_forbidden", "Call evidence belongs to a different execution"
            )
        return {
            "call_id": call_id,
            "tool_id": record["tool_id"],
            "status": record["status"],
        }

    async def aclose(self, timeout=1.0):
        self._closing = True
        for event in self._cancel.values():
            event.set()
        tasks = list(self._running.values())
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            # Pending work remains unknown and durable; asyncio cancellation is not proof of thread termination.
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        # Thread-to-loop state RPCs have their own asyncio tasks. Stop and drain
        # them before the caller closes SQLite; their started-operation evidence
        # remains available for recovery through the original operation IDs.
        state_tasks = [
            task for task in self._state_tasks if task is not asyncio.current_task()
        ]
        for task in state_tasks:
            task.cancel()
        if state_tasks:
            await asyncio.gather(*state_tasks, return_exceptions=True)
        self._script_bindings.clear()
        self._script_files = None
        self._script_digest = None
