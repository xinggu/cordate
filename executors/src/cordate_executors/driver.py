"""Standalone driver around the same prepare/report API used by external hosts."""

from __future__ import annotations

import asyncio
from collections import Counter, deque
import weakref
import copy
from contextlib import asynccontextmanager, suppress
import logging
import time
from pathlib import Path

from cordate.errors import ResearchError
from cordate.loop_schedule import loop_due
from cordate.util import await_owned, digest
from .base import ConfirmedCancellation, ExecutionContext, maybe_await

logger = logging.getLogger(__name__)
_ADAPTER_CLOSE_WORKERS = 4
_ADAPTER_GENERATION_LIMIT = 4 * _ADAPTER_CLOSE_WORKERS
_ADAPTER_RETIREMENT_LIMIT = 2 * _ADAPTER_GENERATION_LIMIT


def create_adapter(config):
    kind = config.get("kind")
    if kind == "codex":
        from .codex_app import CodexAppAdapter
        return CodexAppAdapter(config)
    if kind == "claude":
        from .cli import ClaudeAdapter

        return ClaudeAdapter(config)
    if kind == "pi":
        from .pi import PiAdapter
        return PiAdapter(config)
    if kind == "deepseek_harness":
        from .deepseek import DeepSeekAdapter

        return DeepSeekAdapter(config)
    if kind == "custom_api":
        raise ResearchError("executor_migration", "自定义 Responses 执行端已停用。请在课题运行设置中选择 Pi 并配置供应商和模型。")
    raise ResearchError("executor_unavailable", "Unknown executor kind")


class Driver:
    def __init__(
        self,
        config,
        runtime,
        tools,
        *,
        adapter_factory=None,
        mcp_endpoint=None,
        execution_token_factory=None,
        work_root=None,
    ):
        self.config, self.runtime, self.tools = config, runtime, tools
        self.adapter_factory = adapter_factory or create_adapter
        self.mcp_endpoint, self.execution_token_factory = (
            mcp_endpoint,
            execution_token_factory,
        )
        self.work_root = Path(
            work_root or config.root / ".cordate" / "executors"
        ).resolve()
        self._created_work_root = False
        self.on_event = None
        self._adapters = {}
        self._adapter_lock = asyncio.Lock()
        self._retained_binding_source = None
        self._retained_static_bindings = set()
        self._retained_path_bindings = ()
        self._adapter_creation_locks = weakref.WeakValueDictionary()
        self._adapter_users = {}
        self._adapter_tasks = set()
        self._adapter_generations = Counter()
        self._adapter_binding_owners = {}
        self._retiring_adapters = {}
        self._adapter_close_queue = deque()
        self._adapter_close_workers = set()
        self._shutdown_retirements = None
        self._late_adapters = {}
        self._execution_adapters = {}
        self._jobs = {}
        self._active = {}
        self._active_tasks = {}
        self._instance_locks = weakref.WeakValueDictionary()
        self._recovery_after = {}
        self._retry_after = {}
        self._pending_worker_errors = {}
        self.scheduler_error = None
        self._event_error = None
        self._closed = False

    @staticmethod
    def _adapter_path_fields(options):
        command = options.get("command")
        if command and ("/" in command or "\\" in command):
            yield options, "command"
        auth = options.get("options", {}).get("auth", {})
        if auth.get("token_file"):
            yield auth, "token_file"

    def _adapter_binding(self, executor_id, binding=None):
        self.config = self.runtime.config
        options = (
            binding
            if binding is not None
            else self.config.raw.get("executors", {}).get(executor_id)
        )
        if options is None:
            raise ResearchError("executor_unavailable", "Executor is not configured")
        options = copy.deepcopy(options)
        # File references belong to this project. A bare command keeps PATH lookup.
        for container, field in self._adapter_path_fields(options):
            path = Path(container[field]).expanduser()
            container[field] = str(path if path.is_absolute() else (self.config.root / path).resolve())
        return executor_id + ":" + digest(options), options

    def _retained_adapter_keys(self):
        executors = self.runtime.config.raw.get("executors", {})
        if executors is not self._retained_binding_source:
            static, live_paths = set(), []
            for executor_id, options in executors.items():
                # Relative paths can resolve differently after a local symlink or
                # home directory changes, even with identical authored options.
                if any(not Path(container[field]).is_absolute()
                       for container, field in self._adapter_path_fields(options)):
                    live_paths.append(executor_id)
                else:
                    static.add(self._adapter_binding(executor_id)[0])
            self._retained_binding_source = executors
            self._retained_static_bindings = static
            self._retained_path_bindings = tuple(live_paths)
        if self._retained_path_bindings:
            return self._retained_static_bindings | {
                self._adapter_binding(executor_id)[0] for executor_id in self._retained_path_bindings
            }
        return self._retained_static_bindings

    async def _adapter(self, executor_id, binding=None, *, recovering=False):
        key, options = self._adapter_binding(executor_id,binding)
        factory = self.adapter_factory
        if recovering and options["kind"] == "custom_api" and factory is create_adapter:
            # Only unresolved historical executions enter recover(); new work must migrate.
            from .own_api import ResponsesAdapter
            factory = ResponsesAdapter
            key += ":historical-recovery"
        lock = self._adapter_creation_locks.setdefault(key,asyncio.Lock())
        async with lock:
            if self._closed:
                raise ResearchError("driver_closed","Execution driver is closed")
            if key not in self._adapters:
                if (self._adapter_generations[executor_id] >= _ADAPTER_GENERATION_LIMIT
                        or len(self._retiring_adapters) >= _ADAPTER_RETIREMENT_LIMIT):
                    # Let ready closes release capacity before deferring a new binding.
                    await asyncio.sleep(0)
                    if self._closed:
                        raise ResearchError("driver_closed", "Execution driver is closed")
                    if self._adapter_generations[executor_id] >= _ADAPTER_GENERATION_LIMIT:
                        raise ResearchError("executor_cleanup_pending",
                                            "Previous bindings for this executor are still in use or closing",
                                            {"executor":executor_id})
                    if len(self._retiring_adapters) >= _ADAPTER_RETIREMENT_LIMIT:
                        raise ResearchError("executor_cleanup_pending",
                                            "This node's executor cleanup queue is full",
                                            {"executor":executor_id, "scope":"node"})
                self._adapter_generations[executor_id] += 1
                caller = asyncio.current_task()
                owns_initialization = caller not in self._adapter_tasks
                self._adapter_tasks.add(caller)
                cached = False
                try:
                    adapter = await maybe_await(factory(options))
                    if self._closed:
                        if self._shutdown_retirements is None:
                            await adapter.close()
                        else:
                            self._late_adapters[id(adapter)] = adapter
                        raise ResearchError("driver_closed","Driver closed during adapter initialization")
                    if id(adapter) in self._retiring_adapters:
                        raise ResearchError("executor_unavailable", "Adapter is already closing")
                    self._adapters[key] = adapter
                    self._adapter_binding_owners[key] = executor_id
                    cached = True
                finally:
                    if not cached:
                        self._release_adapter_generation(executor_id)
                    if owns_initialization:
                        self._adapter_tasks.discard(caller)
            return self._adapters[key]

    def _release_adapter_generation(self, executor_id):
        self._adapter_generations[executor_id] -= 1
        if self._adapter_generations[executor_id] == 0:
            del self._adapter_generations[executor_id]

    @asynccontextmanager
    async def _use_adapter(self, executor_id, binding=None, *, recovering=False):
        task = asyncio.current_task()
        self._adapter_tasks.add(task)
        identity = None
        try:
            adapter = await self._adapter(executor_id,binding,recovering=recovering)
            identity = id(adapter)
            self._adapter_users[identity] = self._adapter_users.get(identity,0)+1
            yield adapter
        finally:
            if identity is not None:
                users = self._adapter_users[identity]-1
                if users:
                    self._adapter_users[identity] = users
                else:
                    del self._adapter_users[identity]
            self._adapter_tasks.discard(task)
            await self._prune_adapters(check_executions=False)

    def _forget_finished_binding(self, eid):
        if eid not in self._execution_adapters or eid in self._active:
            return
        store = self.runtime.store
        read_status = getattr(store, "execution_status", None)
        status = read_status(eid) if read_status else (store.get_local("executions", eid) or {}).get("status")
        if status in {None, "finished", "rejected"}:
            del self._execution_adapters[eid]

    async def _prune_adapters(self, *, check_executions=True):
        async with self._adapter_lock:
            if self._closed:
                return  # Shutdown owns the cache and any late factory results.
            if check_executions:
                # Reconciliation may settle work whose local worker already exited.
                for eid in tuple(self._execution_adapters):
                    self._forget_finished_binding(eid)
            keep = self._retained_adapter_keys()
            obsolete = {
                key:adapter for key,adapter in self._adapters.items()
                if key not in keep and id(adapter) not in self._adapter_users
            }
            if not obsolete:
                return
            pinned = {id(adapter) for adapter in self._execution_adapters.values()}
            candidates = {}
            for key, adapter in obsolete.items():
                if id(adapter) not in pinned:
                    _, keys = candidates.setdefault(id(adapter), (adapter, []))
                    keys.append(key)
            retained = {id(adapter) for key, adapter in self._adapters.items() if key not in obsolete}
            for identity, (adapter, keys) in candidates.items():
                if identity not in retained and len(self._retiring_adapters) >= _ADAPTER_RETIREMENT_LIMIT:
                    # Keep ownership of excess idle bindings until another pass
                    # observes space. No new cache miss is admitted at this level.
                    continue
                owners = []
                for key in keys:
                    owner = self._adapter_binding_owners.pop(key, None)
                    if owner is not None:
                        owners.append(owner)
                    del self._adapters[key]
                if identity in retained:
                    for owner in owners:
                        self._release_adapter_generation(owner)
                else:
                    self._retire_adapter(adapter, owners)

    def _retire_adapter(self, adapter, owners):
        identity = id(adapter)
        if identity in self._retiring_adapters:
            for owner in owners:
                self._release_adapter_generation(owner)
            return
        self._retiring_adapters[identity] = adapter
        self._adapter_close_queue.append((adapter, owners))
        if len(self._adapter_close_workers) < _ADAPTER_CLOSE_WORKERS:
            self._start_adapter_closer()

    def _start_adapter_closer(self):
        task = asyncio.create_task(self._close_retired_adapters())
        self._adapter_close_workers.add(task)
        task.add_done_callback(self._adapter_closer_finished)

    def _adapter_closer_finished(self, task):
        self._adapter_close_workers.discard(task)
        if self._adapter_close_queue and not task.cancelled():
            self._start_adapter_closer()

    async def _close_retired_adapters(self):
        while self._adapter_close_queue:
            adapter, owners = self._adapter_close_queue.popleft()
            try:
                await adapter.close()
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                logger.warning("Could not close execution adapter (CancelledError)")
            except Exception as exc:
                logger.warning("Could not close execution adapter (%s)", type(exc).__name__)
            finally:
                self._retiring_adapters.pop(id(adapter), None)
                for owner in owners:
                    self._release_adapter_generation(owner)
            if self._adapter_close_queue:
                await asyncio.sleep(0)

    async def _drain_adapter_closes(self):
        while self._adapter_close_workers or self._adapter_close_queue:
            if not self._adapter_close_workers:
                self._start_adapter_closer()
            await await_owned(asyncio.gather(*self._adapter_close_workers, return_exceptions=True))

    async def _publish(self, event):
        if self.on_event:
            try:
                await maybe_await(self.on_event(event))
                self._event_error = None
            except (Exception, asyncio.CancelledError) as exc:
                task = asyncio.current_task()
                if (
                    isinstance(exc, asyncio.CancelledError)
                    and task
                    and task.cancelling()
                ):
                    raise
                # Subscribers are observational, never authoritative end evidence.
                # A subscriber's own cancelled Future is not driver shutdown.
                error = (type(exc).__name__, str(exc))
                if error != self._event_error:
                    logger.exception("Execution event subscriber failed")
                    self._event_error = error

    @staticmethod
    def _error(exc, code="worker_error"):
        return (
            exc.to_dict()
            if isinstance(exc, ResearchError)
            else {"code": code, "message": type(exc).__name__}
        )

    async def _record_worker_error(self, instance_id, exc):
        self._pending_worker_errors.setdefault(instance_id, self._error(exc))
        self._retry_after[instance_id] = time.monotonic() + 1
        return await self._flush_worker_error(instance_id)

    async def _flush_worker_error(self, instance_id):
        error = self._pending_worker_errors[instance_id]
        instance = self.runtime._instance(instance_id)
        eid = instance.get("current_execution")
        if eid:
            execution = self.runtime.get_execution(eid)
            if execution["owner"] == "local" and execution["status"] in {
                "starting",
                "running",
                "stopping",
            }:
                # The worker has ended, but its backend may still be running.
                # Keep the original claim/budget; never infer a safe new launch.
                await self.runtime.report_execution(
                    eid,
                    {
                        "kind": "finished",
                        "reason": "unknown",
                        "error": error,
                        "report_seq": execution["report_seq"] + 1,
                    },
                    owner="local",
                )
        previous = self.runtime.store.get_local("driver_blocks", instance_id)
        if previous != error:
            self.runtime.store.put_local("driver_blocks", instance_id, error)
            logger.warning("Worker %s blocked: %s", instance_id, error)
            await self._publish(
                {"type": "blocked", "instance_id": instance_id, "error": error}
            )
        self._pending_worker_errors.pop(instance_id, None)
        return {"status": "blocked", "error": error}

    def _reporter(self, eid):
        lock = asyncio.Lock()

        async def report(value):
            async with lock:
                value = dict(value)
                value["report_seq"] = self.runtime.report_sequence(eid) + 1
                return await self.runtime.report_execution(eid, value, owner="local")

        return report

    async def _context(self, spec, adapter=None):
        eid = spec["execution_id"]
        report = self._reporter(eid)
        message_number = 0

        async def emit(event):
            nonlocal message_number
            kind = event.get("type")
            if kind in {"started", "usage"}:
                await report(
                    {"kind": kind, **{k: v for k, v in event.items() if k != "type"}}
                )
                if kind == "started":
                    self.runtime.store.delete_local("driver_blocks", spec["instance_id"])
            elif kind == "output":
                message_number += 1
                key = str(event.get("item") or message_number)
                retained = self.runtime.history.put(eid, "output:" + key, "assistant", event.get("text"),
                                                    append=event.get("delta") is True)
                if retained is False:
                    self.runtime.history.live.write(spec["instance_id"], eid, key, event.get("text"),
                                                    append=event.get("delta") is True)
            await self._publish(
                {**event, "execution_id": eid, "instance_id": spec["instance_id"]}
            )

        async def invoke(tool_id, args, call_id):
            await self.runtime.checkpoint(eid)
            principal = self.runtime.execution_principal(eid)
            return await self.tools.invoke(
                tool_id,
                args,
                principal,
                call_id,
                toolset=self.runtime.execution_toolset(eid),
                checkpoint=lambda: self.runtime.checkpoint(eid),
            )

        directory = self.work_root / spec["instance_id"]
        if not self.work_root.exists():
            self._created_work_root = True
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        token = (
            self.execution_token_factory(eid)
            if self.execution_token_factory and spec.get("tools") and getattr(adapter,"uses_mcp_bridge",True) else None
        )
        return (
            ExecutionContext(
                self.runtime.store,
                emit,
                invoke,
                lambda: self.runtime.checkpoint(eid),
                str(directory),
                self.mcp_endpoint,
                token,
            ),
            report,
        )

    async def _watch_execution(self, execution_id, adapter, done):
        completion_deadline = None
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), 0.25)
            except asyncio.TimeoutError:
                pass
            if done.is_set():
                break
            try:
                await self.runtime.checkpoint(execution_id)
            except Exception as exc:
                if not isinstance(exc, ResearchError):
                    logger.exception("Execution checkpoint failed; requesting stop")
                elif exc.code in {"execution_not_running", "stop_requested"} and getattr(adapter, "completion_grace_seconds", 0):
                    execution = self.runtime.get_execution(execution_id)
                    instance = self.runtime.store.get_local("instances", execution["instance_id"]) or {}
                    if execution["status"] == "stopping" and instance.get("close_reason") == "task_completed":
                        # Tools are already closed. Let the terminal response and usage arrive.
                        if completion_deadline is None:
                            completion_deadline = time.monotonic() + adapter.completion_grace_seconds
                        if time.monotonic() < completion_deadline:
                            continue
                await adapter.cancel(execution_id)
                return

    async def run_instance(self, instance_id):
        if self._closed:
            raise ResearchError("driver_closed", "Execution driver is closed")
        lock = self._instance_locks.setdefault(instance_id, asyncio.Lock())
        if lock.locked():
            return {"status": "busy"}
        async with lock:
            instance = self.runtime._instance(instance_id)
            existing = (
                self.runtime.get_execution(instance["current_execution"])
                if instance.get("current_execution")
                else None
            )
            if existing and existing["status"] == "unknown":
                raise ResearchError(
                    "execution_unknown", "Original execution must be recovered"
                )
            resolved = (
                existing["resolved"] if existing else self.runtime._resolve(instance)[0]
            )
            # Preflight may await a provider catalog or controller. Bind its
            # selection to this configuration generation; Runtime checks again
            # after acquiring its lock, before preparing any shared grant.
            if not existing:
                self.runtime.require_runtime_binding(resolved)
            preflight_version = self.runtime.config.version
            async with self._use_adapter(
                existing["spec"]["executor"] if existing else resolved.get("executor"),
                existing.get("executor_config") if existing else None,
            ) as adapter:
                caps = await maybe_await(
                    adapter.preflight(
                        existing["spec"].get("model") if existing else resolved.get("model")
                    )
                )
                spec = await self.runtime.prepare_execution(
                    instance_id,
                    owner="local",
                    capabilities=caps,
                    expected_config_version=preflight_version,
                )
                if self._closed:
                    raise ResearchError(
                        "driver_closed",
                        "Driver closed before launch; the original prepared unit remains unstarted",
                    )
                context, report = await self._context(spec, adapter)
                intent = await report({"kind": "starting"})
                if not intent.get("launch_allowed"):
                    return {
                        "status": intent["status"],
                        "execution_id": spec["execution_id"],
                    }
                return await self._execute(spec, adapter, context, report)

    async def recover_execution(self, execution_id):
        if self._closed:
            raise ResearchError("driver_closed", "Execution driver is closed")
        execution = self.runtime.get_execution(execution_id)
        if execution["owner"] != "local" or execution["status"] != "unknown":
            raise ResearchError(
                "recovery_denied",
                "Only an unresolved execution owned by this driver can be recovered",
            )
        spec = execution["spec"]
        if not self.runtime.state.ready:
            raise ResearchError(
                "not_ready",
                "Research network must be ready before reconnecting execution",
            )
        lock = self._instance_locks.setdefault(spec["instance_id"], asyncio.Lock())
        if lock.locked():
            raise ResearchError(
                "execution_busy", "Another local recovery owns this instance"
            )
        # Hold the instance lock across preflight as well as reconnection.
        # Otherwise two callers can both pass the earlier unknown-state check.
        async with lock:
            execution = self.runtime.get_execution(execution_id)
            if execution["status"] != "unknown":
                raise ResearchError("recovery_denied","Original execution is no longer unresolved")
            verified = self.runtime.store.get_local("execution_outcomes", execution_id)
            if verified and verified.get("ended_confirmed") is True:
                report = self._reporter(execution_id)
                result = await report({"kind":"finished", **verified})
                if result["status"] == "finished":
                    self.runtime.store.delete_local("execution_outcomes",execution_id)
                    self._execution_adapters.pop(execution_id, None)
                await self._publish({"type":"finished","execution_id":execution_id,
                                     "status":result["status"],"reason":verified.get("reason")})
                await self._prune_adapters(check_executions=False)
                return {"execution_id":execution_id, **result}
            async with self._use_adapter(spec["executor"],execution.get("executor_config"),recovering=True) as adapter:
                caps = await maybe_await(adapter.preflight(spec.get("model")))
                # The owner's final report can settle the original execution while preflight waits.
                status = self.runtime.store.execution_status(execution_id)
                if status in {"settling", "finished"}:
                    self._forget_finished_binding(execution_id)
                    return {"execution_id":execution_id, "status":status}
                if status != "unknown":
                    raise ResearchError("recovery_denied", "Original execution is no longer unresolved")
                if not self.runtime.state.ready:
                    raise ResearchError("not_ready", "Research network must be ready before reconnecting execution")
                self.runtime.check_execution_admission(execution_id,caps)
                if not caps.get("stream_recovery"):
                    raise ResearchError("recovery_unsupported","Adapter cannot reconnect to the original work")
                if self._closed:
                    raise ResearchError("driver_closed","Driver closed before recovery")
                context,report = await self._context(spec,adapter)
                return await self._execute(spec,adapter,context,report,recovering=True)

    async def _execute(self, spec, adapter, context, report, *, recovering=False):
        eid = spec["execution_id"]
        done = asyncio.Event()
        self._execution_adapters[eid] = adapter
        self._active[eid] = adapter
        self._active_tasks[eid] = asyncio.current_task()
        watcher = asyncio.create_task(self._watch_execution(eid, adapter, done))

        async def finish(result):
            if result.get("ended_confirmed") is True:
                self.runtime.store.put_local("execution_outcomes", eid, result)
            outcome = await report({"kind": "finished", **result})
            if outcome["status"] == "finished":
                self.runtime.store.delete_local("execution_outcomes", eid)
                self._execution_adapters.pop(eid, None)
            await self._publish(
                {
                    "type": "finished",
                    "execution_id": eid,
                    "status": outcome["status"],
                    "reason": result.get("reason"),
                }
            )
            return {"execution_id": eid, **outcome}

        try:
            result = await (
                adapter.recover(spec, context)
                if recovering
                else adapter.run(spec, context)
            )
            return await finish(result)
        except ConfirmedCancellation as exc:
            await await_owned(asyncio.create_task(finish(exc.outcome)))
            raise
        except asyncio.CancelledError:
            await asyncio.shield(adapter.cancel(eid))
            if self.runtime.get_execution(eid)["status"] not in {
                "settling",
                "finished",
            }:
                await asyncio.shield(
                    report(
                        {
                            "kind": "finished",
                            "reason": "unknown",
                            "error": "driver_cancelled_before_verified_end",
                        }
                    )
                )
            raise
        except Exception as exc:
            error = (
                exc.to_dict()
                if isinstance(exc, ResearchError)
                else {"code": "executor_error", "message": type(exc).__name__}
            )
            # A network failure after the real terminal report must not overwrite
            # end evidence or turn settlement recovery into a provider replay.
            status = self.runtime.get_execution(eid)["status"]
            if status not in {"settling", "finished"}:
                await report({"kind": "finished", "reason": "unknown", "error": error})
                status = "unknown"
            await self._publish(
                {"type": "blocked", "execution_id": eid, "error": error}
            )
            return {"execution_id": eid, "status": status, "error": error}
        finally:
            done.set()
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            self._active.pop(eid, None)
            self._active_tasks.pop(eid, None)
            # Preserve backend session/recovery files. rmdir only removes empty directories.
            with suppress(OSError):
                Path(context.work_directory).rmdir()
            if self._created_work_root:
                with suppress(OSError):
                    self.work_root.rmdir()
            self._forget_finished_binding(eid)

    async def _run_safely(self, instance_id):
        try:
            result = await self.run_instance(instance_id)
            self.runtime.store.delete_local("driver_blocks", instance_id)
            self._retry_after.pop(instance_id, None)
            return result
        except Exception as exc:
            if isinstance(exc, ResearchError) and exc.code == "loop_not_due":
                self.runtime.store.delete_local("driver_blocks", instance_id)
                self._retry_after.pop(instance_id, None)
                return {"status": "waiting", "reason": "loop_not_due"}
            if isinstance(exc, ResearchError) and exc.code == "loop_exhausted":
                # Runtime has already closed the instance at the configured limit.
                self.runtime.store.delete_local("driver_blocks",instance_id)
                self._retry_after.pop(instance_id,None)
                return {"status":"closed","reason":"loop_exhausted"}
            return await self._record_worker_error(instance_id, exc)

    async def _resume_original(self, execution_id):
        self._recovery_after[execution_id] = time.monotonic() + 5
        try:
            return await self.recover_execution(execution_id)
        except Exception as exc:
            self._recovery_after[execution_id] = time.monotonic() + 30
            execution = self.runtime.get_execution(execution_id)
            result = await self._record_worker_error(execution["instance_id"], exc)
            return {**result, "status": "unknown"}

    def _discard_finished_outcomes(self):
        store = self.runtime.store
        read_ids = getattr(store, "finished_execution_outcome_ids", None)
        ids = read_ids() if read_ids else (
            eid for eid in store.list_local("execution_outcomes")
            if self.runtime.get_execution(eid)["status"] == "finished"
        )
        for eid in ids:
            store.delete_local("execution_outcomes", eid)

    def _execution_dispatch_fields(self, eid):
        read = getattr(self.runtime.store, "execution_dispatch_fields", None)
        if read:
            return read(eid)
        execution = self.runtime.get_execution(eid)
        binding = execution.get("executor_config") or {}
        return execution["status"], execution["owner"], binding.get("kind"), binding.get("options", {}).get("auth", {}).get("type")

    def _has_recovery_evidence(self, eid, kind, auth_type):
        store = self.runtime.store
        response_allowed = kind == "custom_api" and auth_type != "chatgpt_plan"
        read = getattr(store, "has_execution_recovery_evidence", None)
        if read:
            return read(eid, response_allowed=response_allowed)
        if (store.get_local("execution_outcomes", eid) or {}).get("ended_confirmed") is True:
            return True
        return response_allowed and bool((store.get_local("responses_executions", eid) or {}).get("response_id"))

    async def _project_allows_dispatch(self):
        if not self.runtime.state.ready:
            return False
        snapshot = await self.runtime.state.control_snapshot("project", "budget")
        try:
            self.runtime._check_project_snapshot(snapshot)
        except ResearchError:
            return False
        return self.runtime.state.ready

    async def run_once(self):
        instances = await self.runtime.reconcile(include_history=False)
        candidates = [
            i
            for i in instances
            if i["status"] in {"idle", "prepared"}
            and (i.get("current_execution") or loop_due(i))
        ]
        if not candidates or not await self._project_allows_dispatch():
            return []
        return await asyncio.gather(
            *(self._run_safely(i["instance_id"]) for i in candidates)
        )

    async def run_forever(self, stop_event, poll_interval=0.5):
        while not self._closed and not stop_event.is_set():
            delay = poll_interval
            try:
                await self._tick()
            except Exception as exc:
                # Shared control/store failures block this scheduling pass. Only
                # control recovery is retried; backend work is never replayed here.
                error = self._error(exc, "scheduler_error")
                previous_error = self.scheduler_error
                self.scheduler_error = error
                if previous_error != error:
                    logger.exception("Scheduling blocked; control recovery will retry")
                    await self._publish({"type": "scheduler_blocked", "error": error})
                delay = max(1, poll_interval)
            else:
                if self.scheduler_error:
                    await self._publish({"type": "scheduler_recovered"})
                self.scheduler_error = None
            try:
                await asyncio.wait_for(stop_event.wait(), delay)
            except asyncio.TimeoutError:
                pass

    async def _tick(self):
        now = time.monotonic()
        for eid, deadline in list(self._recovery_after.items()):
            if deadline <= now:
                del self._recovery_after[eid]
        for iid, job in list(self._jobs.items()):
            if job.done():
                try:
                    job.result()
                except asyncio.CancelledError:
                    # An individually cancelled worker may still own an unresolved
                    # backend. Project shutdown does not enter this recovery path.
                    await self._record_worker_error(
                        iid, ResearchError("worker_cancelled", "Worker was cancelled")
                    )
                except Exception as exc:
                    await self._record_worker_error(iid, exc)
                finally:
                    self._jobs.pop(iid, None)
        # If recording a worker failure also failed, finish that bookkeeping
        # before admitting more work. Do not discard its original claim/budget.
        for iid in list(self._pending_worker_errors):
            await self._flush_worker_error(iid)
        instances = await self.runtime.reconcile(include_history=False)
        await self._prune_adapters()
        for iid, deadline in list(self._retry_after.items()):
            if deadline <= now and iid not in self._pending_worker_errors:
                del self._retry_after[iid]
        self._discard_finished_outcomes()
        dispatch_allowed = None
        for instance in instances:
            iid = instance["instance_id"]
            if iid in self._jobs or time.monotonic() < self._retry_after.get(iid, 0):
                continue
            eid = instance.get("current_execution")
            if eid and self.runtime.state.ready:
                status, owner, kind, auth_type = self._execution_dispatch_fields(eid)
                if status == "unknown" and owner == "local":
                    if (time.monotonic() >= self._recovery_after.get(eid, 0)
                            and self._has_recovery_evidence(eid, kind, auth_type)):
                        self._jobs[iid] = asyncio.create_task(
                            self._resume_original(eid)
                        )
                    continue
            if (self.runtime.state.ready and instance["status"] in {"idle", "prepared"}
                    and (instance.get("current_execution") or loop_due(instance))
                    and self.runtime.can_dispatch(instance)):
                # This snapshot only avoids futile preflights. Prepare and the
                # actual start grant continue to check the live rules per worker.
                if dispatch_allowed is None:
                    dispatch_allowed = await self._project_allows_dispatch()
                if dispatch_allowed and self.runtime.state.ready:
                    self._jobs[iid] = asyncio.create_task(self._run_safely(iid))

    async def send_message(self, execution_id, text):
        adapter = self._active.get(execution_id)
        if adapter is None:
            return False
        if not await self.supports_immediate(execution_id):
            return False
        return await adapter.send_message(execution_id, text)

    async def supports_immediate(self, execution_id):
        adapter = self._active.get(execution_id)
        return bool(
            adapter
            and (await maybe_await(adapter.capabilities())).get("instant_message")
        )

    async def close(self):
        if not self._closed:
            self._closed = True
            # Keep the objects, rather than their IDs alone, until in-flight
            # factories finish. One of them may return a previously shared adapter.
            self._shutdown_retirements = self._retiring_adapters.copy()

        async def stop(eid, adapter):
            try:
                await self.runtime.request_execution_stop(eid, owner="local")
            except Exception as exc:
                logger.warning("Could not record stop for %s (%s)", eid, type(exc).__name__)
            try:
                await asyncio.wait_for(adapter.cancel(eid), 6)
            except Exception as exc:
                logger.warning("Could not confirm cancellation for %s (%s)", eid, type(exc).__name__)

        active = list(self._active.items())
        jobs = set(self._jobs.values()) | set(self._active_tasks.values()) | self._adapter_tasks
        jobs.discard(asyncio.current_task())
        await asyncio.gather(*(stop(eid, adapter) for eid, adapter in active))
        if jobs:
            _, pending = await asyncio.wait(jobs, timeout=6)
            for job in pending:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
        self._jobs.clear()
        self._retry_after.clear()
        self._recovery_after.clear()
        self._pending_worker_errors.clear()
        await self._drain_adapter_closes()
        async with self._adapter_lock:
            adapters = {id(adapter):adapter for adapter in self._adapters.values()}
            adapters.update(self._late_adapters)
            owners = tuple(self._adapter_binding_owners.values())
            self._adapters.clear()
            self._adapter_binding_owners.clear()
            self._late_adapters.clear()
            self._execution_adapters.clear()
            try:
                for identity, adapter in adapters.items():
                    if identity in (self._shutdown_retirements or ()):
                        continue
                    try:
                        await adapter.close()
                    except Exception as exc:
                        logger.warning("Could not close execution adapter (%s)", type(exc).__name__)
            finally:
                for owner in owners:
                    self._release_adapter_generation(owner)
                self._shutdown_retirements = None
