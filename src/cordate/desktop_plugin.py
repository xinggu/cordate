"""Local MCP plugin controller for a host-mode node in the macOS desktop app."""

from __future__ import annotations

from contextlib import asynccontextmanager

import asyncio
import fcntl
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
import sys

from .config.sources import atomic_write
from .errors import ResearchError
from .host import HostClient, validate_url
from .loop_schedule import loop_due


def _backend(binding):
    from urllib.request import getproxies
    from cordate_executors.driver import create_adapter

    # Stdio MCP servers receive a scrubbed environment. Honor the user's macOS
    # proxy settings for the model backend, while keeping node traffic on loopback.
    proxies = getproxies()
    env = {}
    for scheme in ("http", "https", "all"):
        value = os.environ.get(scheme.upper() + "_PROXY") or proxies.get(scheme)
        if value:
            env[scheme.upper() + "_PROXY"] = env[scheme + "_proxy"] = value
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    return create_adapter(
        {
            "kind": "codex",
            "command": binding["desktop_codex"],
            "env": env,
            "options": {"protocol": "app_server"},
        }
    )


def _try_lock(path):
    lock = path.open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    return lock


def _spawn(private, arguments, lock):
    with (private / "desktop-controller.log").open("ab") as log:
        return subprocess.Popen(
            [sys.executable, "-m", "cordate.desktop_plugin", *arguments],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            pass_fds=(lock.fileno(),),
            start_new_session=True,
        )


def ensure_scheduler(binding_path):
    """Keep one host controller per bound node, including across MCP reconnects."""
    binding_path = Path(binding_path).resolve()
    private = Path(json.loads(binding_path.read_text())["private_directory"])
    lock = _try_lock(private / "desktop-scheduler.lock")
    if lock is None:
        return False
    try:
        _spawn(private, ["--serve-rounds", str(binding_path), str(lock.fileno())], lock)
        return True
    finally:
        lock.close()


def _start_local_round(binding_path, binding, adapter, execution_id, lock):
    async def work():
        try:
            await run_round(binding_path, execution_id, binding=binding, shared_adapter=adapter)
        except Exception as exc:
            print("Desktop round ended", execution_id, type(exc).__name__, flush=True)
        finally:
            lock.close()

    jobs = adapter.desktop_jobs
    worker = asyncio.create_task(work())
    jobs.add(worker)
    worker.add_done_callback(jobs.discard)
    return os.getpid()


async def _launch(binding_path, binding, adapter, host, instance, task=""):
    """Hold the instance lock from admission through the confirmed round receipt."""
    private = Path(binding["private_directory"])
    instance_id = instance["instance_id"]
    lock = _try_lock(private / ("desktop-" + instance_id + ".lock"))
    if lock is None:
        return None
    claimed = False
    child = None
    task_path = None
    try:
        # Recheck under the slot lock, including when paired with an older node.
        # A prior launch claim must never trigger a preflight or another start.
        if instance.get("current_execution"):
            previous = await host.execution_status(instance["current_execution"])
            if previous["status"] not in {"admitting", "prepared"}:
                return None
        model = binding["model"]
        caps = await adapter.preflight(model)
        if not all(caps.get(k) for k in ("available", "context_isolation", "tools")):
            raise ResearchError(
                "host_unavailable", "Desktop model or tool isolation unavailable"
            )
        execution = await host.prepare(instance_id)
        if execution.spec["model"] != model:
            raise ResearchError(
                "model_not_allowed",
                "Prepared model differs from the registered desktop model",
            )
        claimed = await execution.claim_start()
        if not claimed:
            return None
        if task:
            task_path = private / ("desktop-task-" + execution.execution_id + ".json")
            task_path.write_text(json.dumps({"task": task}, ensure_ascii=False))
        child = _start_local_round(binding_path,binding,adapter,execution.execution_id,lock)
        return {
            "status": "started",
            "execution_id": execution.execution_id,
            "role": instance["role_id"],
            "controller_pid": child,
            "model": model,
        }
    except Exception:
        if child is None and claimed:
            await _save_exit(private, host, execution.spec["owner"], execution, {
                "reason":"not_started", "usage":{"tokens":0, "execution_seconds":0}
            })
        if child is None and task_path:
            task_path.unlink(missing_ok=True)
        raise
    finally:
        if child is None:
            lock.close()


def _candidates(instances):
    # A trigger-bound instance gets first consideration; the runtime arbitrates all claims.
    return sorted(
        (
            i
            for i in instances
            if i["status"] in {"idle", "prepared"}
            and not i.get("close_mode")
            and (i.get("current_execution") or loop_due(i))
            and (
                i.get("trigger")
                or i.get("slot") is not None
                or i.get("claim_candidate")
                or i.get("binding_kind") == "task"
            )
        ),
        key=lambda i: not i.get("trigger"),
    )


async def _save_exit(private, host, host_id, execution, result):
    import httpx

    eid = _execution_id(execution.execution_id)
    usage = result.get("usage") or {}
    final = execution.finish_body(tokens=usage.get("tokens"), execution_seconds=usage.get("execution_seconds"),
                                  reason=result["reason"], output=result.get("output"), session_id=result.get("session_id"))
    envelope = {"execution_id":eid, "host_id":host_id, "url":host.url,
                "reports":execution.outstanding_reports(final), "error":result.get("error"),
                "stop_reason":result.get("stop_reason")}
    pending = private / "desktop-pending" / (eid + ".json")
    try:
        pending.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(pending, json.dumps(envelope, ensure_ascii=False, allow_nan=False).encode(), replace=False)
    except FileExistsError:
        # A concurrent writer must not replace evidence already being delivered.
        try:
            original = json.loads(pending.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # The first sender already archived its result. Ask the node to
            # acknowledge this exact sequence and body as well.
            await _submit_exit(host, eid, envelope["reports"])
            return
        if original != envelope:
            raise ResearchError("conflicting_report", "Desktop exit differs from its saved receipt")
    except OSError:
        # The node may still be reachable when the local receipt disk is full.
        await _submit_exit(host, eid, envelope["reports"])
        raise
    try:
        await _deliver_receipt(pending, host, host_id)
    except (OSError, ValueError, httpx.HTTPError, ResearchError) as exc:
        print("Desktop receipt pending", eid, getattr(exc, "code", type(exc).__name__), flush=True)


async def _submit_exit(host, eid, reports):
    if not isinstance(reports, list) or not 1 <= len(reports) <= 2 or not all(isinstance(r, dict) for r in reports):
        raise ResearchError("invalid_receipt", "Invalid desktop report sequence")
    final = reports[-1]
    if final.get("kind") != "finished" or final.get("ended_confirmed") is not True:
        raise ResearchError("invalid_receipt", "Desktop receipt requires a verified exit")
    unreported = None
    for prior in reports[:-1]:
        if prior.get("kind") not in {"started", "output", "model_usage", "usage"}:
            raise ResearchError("invalid_receipt", "Unexpected preceding desktop report")
        try:
            await host.submit_report(eid, prior)
        except ResearchError as exc:
            # A restarted node may have fenced old stream observations. The
            # exit evidence and its final meter still belong to this execution.
            if exc.code not in {"invalid_transition", "execution_ended", "execution_finished"}:
                raise
            unreported = exc.code
    reply = await host.submit_report(eid, final)
    if not isinstance(reply, dict) or reply.get("status") not in {"settling", "finished"} or reply.get("ignored"):
        raise ResearchError("receipt_unconfirmed", "Node has not acknowledged this desktop result")
    return unreported


async def _deliver_receipt(pending, host, host_id):
    """Submit the persisted sequence and body with the original host registration."""
    eid = _execution_id(pending.stem)
    try:
        stream = pending.open("r", encoding="utf-8")
    except FileNotFoundError:
        return
    with stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if not pending.exists():
            return
        value = json.load(stream)
        if value["execution_id"] != eid or value["host_id"] != host_id or value["url"] != host.url:
            raise ResearchError("receipt_binding", "Desktop receipt belongs to another node or host")
        unreported = await _submit_exit(host, eid, value["reports"])
        final = value["reports"][-1]
        result = {key:final.get(key) for key in ("session_id", "reason", "usage", "output")}
        result.update(error=value.get("error"), stop_reason=value.get("stop_reason"))
        # A later replay can see "ignored" after the terminal report has advanced
        # the node's cursor. Keep the original observation available in that case.
        if len(value["reports"]) > 1:
            result["preceding_report"] = value["reports"][0]
        if unreported:
            result["observation_error"] = unreported
        receipt = pending.parent.parent / "desktop-work" / eid / "receipt.json"
        receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write(receipt, json.dumps(result, ensure_ascii=False, allow_nan=False).encode())
        pending.unlink()


async def _recover_receipts(private, host, host_id):
    import httpx

    errors = {}

    async def deliver(path):
        try:
            async with asyncio.timeout(15):
                await _deliver_receipt(path, host, host_id)
            errors.pop(path, None)
        except (OSError, TimeoutError, ValueError, KeyError, TypeError, IndexError, ResearchError, httpx.HTTPError) as exc:
            code = getattr(exc, "code", type(exc).__name__)
            if errors.get(path) != code:
                print("Desktop receipt", path.stem, code, flush=True)
            errors[path] = code

    async def drain(paths):
        for path in paths:
            await deliver(path)
            # A missing, locked or corrupt receipt may complete without yielding.
            await asyncio.sleep(0)

    folder = private / "desktop-pending"
    while True:
        try:
            with os.scandir(folder) as entries:
                paths = (folder / entry.name for entry in entries if entry.name.endswith(".json"))
                # Each finished delivery frees its slot immediately. The shared
                # iterator keeps both directory enumeration and tasks bounded.
                async with asyncio.TaskGroup() as workers:
                    for _ in range(4):
                        workers.create_task(drain(paths))
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            pass
        errors = {path:code for path, code in errors.items() if path.exists()}
        await asyncio.sleep(5)


def activate_bound_host(node, url):
    """An explicitly active local node may restart its previously registered host."""
    from urllib.parse import urlsplit
    if not url or urlsplit(url).hostname not in {"localhost","127.0.0.1","::1"}:
        return False
    path=Path(os.environ.get("XDG_CONFIG_HOME") or Path.home()/".config")/"cordate/desktop-plugin.json"
    if node.config.deployment["execution_source"] != "host" or not path.is_file():
        return False
    binding=json.loads(path.read_text())
    if Path(binding["private_directory"]).resolve()!=node.private.resolve() or not (node.private/"desktop-host.json").is_file():
        return False
    if binding["url"]!=url:
        binding["url"]=url
        atomic_write(path,json.dumps(binding,ensure_ascii=False).encode())
    return ensure_scheduler(path)


async def serve_rounds(binding_path):
    path=Path(binding_path)
    binding=json.loads(path.read_text())
    private=Path(binding["private_directory"])
    while Path(binding["private_directory"])==private:
        await _serve_binding(path,binding)
        binding=json.loads(path.read_text())


async def _serve_binding(binding_path, binding):
    import httpx
    import time

    private = Path(binding["private_directory"])
    url = validate_url(binding["url"]).rstrip("/")
    registration = json.loads((private / "desktop-host.json").read_text())
    retry_after = {}
    last_errors = {}
    adapter = None

    def backend():
        nonlocal adapter
        if adapter is None:
            adapter = _backend(binding)
            adapter.desktop_jobs = set()
        return adapter

    try:
        async with (
            HostClient(url, registration["token"]) as host,
            _manual_listener(binding_path, binding, backend, host),
        ):
            recovery = asyncio.create_task(_recover_receipts(private, host, registration["host_id"]))
            try:
                while True:
                    if json.loads(Path(binding_path).read_text()) != binding:
                        return
                    try:
                        candidates = _candidates(
                            await host.instances(
                                include_history=False, ready_only=True, dispatch_candidates=True
                            )
                        )
                        now = time.monotonic()
                        retry_after = {
                            iid: deadline for iid, deadline in retry_after.items() if deadline > now
                        }
                        eligible = {i["instance_id"] for i in candidates}
                        last_errors = {
                            iid: code
                            for iid, code in last_errors.items()
                            if iid == "node" or iid in eligible or iid in retry_after
                        }
                        for i in candidates:
                            iid = i["instance_id"]
                            if retry_after.get(iid, 0) > time.monotonic():
                                continue
                            try:
                                launched = await _launch(binding_path, binding, backend(), host, i)
                                if launched:
                                    print(
                                        "Desktop automatic round",
                                        i["role_id"],
                                        launched["execution_id"],
                                        flush=True,
                                    )
                                    last_errors.pop(iid, None)
                            except ResearchError as exc:
                                if last_errors.get(iid) != exc.code:
                                    print(
                                        "Desktop admission",
                                        i["role_id"],
                                        exc.code,
                                        flush=True,
                                    )
                                    last_errors[iid] = exc.code
                                retry_after[iid] = time.monotonic() + 5
                    except (OSError, httpx.HTTPError, ResearchError) as exc:
                        code = getattr(exc, "code", type(exc).__name__)
                        if code != last_errors.get("node"):
                            print("Desktop scheduler", code, flush=True)
                            last_errors["node"] = code
                    await asyncio.sleep(2)
            finally:
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
    finally:
        if adapter is not None:
            await asyncio.gather(*tuple(adapter.desktop_jobs), return_exceptions=True)
            await adapter.close()


@asynccontextmanager
async def _manual_listener(binding_path, binding, backend, host):
    # An already-running scheduler owns all research sessions, including manually requested ones.
    private = Path(binding["private_directory"])
    address = private / "desktop-scheduler-address"
    clients = set()

    async def accept(reader, writer):
        client = asyncio.current_task()
        clients.add(client)
        try:
            async with asyncio.timeout(10):
                request = json.loads(await reader.readline())
            task = request["task"]
            if not isinstance(task, str) or len(task) > 4000:
                raise ValueError("Invalid manual task")
            result = {"status": "no_idle_worker"}
            for instance in await host.instances(
                include_history=False, ready_only=True, dispatch_candidates=True
            ):
                if (
                    instance["role_id"] == "worker"
                    and instance["slot"] is not None
                    and instance["status"] == "idle"
                    and not instance.get("close_mode")
                ):
                    launched = await _launch(binding_path, binding, backend(), host, instance, task)
                    if launched:
                        result = launched
                        break
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        except Exception as exc:
            code = exc.code if isinstance(exc, ResearchError) else "desktop_dispatch_failed"
            writer.write(json.dumps({"error": {"code": code}}).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            clients.discard(client)

    with tempfile.TemporaryDirectory(prefix="cordate-host-", dir="/tmp") as directory:
        socket = str(Path(directory) / "manual")
        async with await asyncio.start_unix_server(accept, socket) as listener:
            atomic_write(address, socket.encode())
            try:
                yield
            finally:
                listener.close()
                await listener.wait_closed()
                await asyncio.gather(*tuple(clients), return_exceptions=True)
                address.unlink(missing_ok=True)


async def manual_round(binding_path, task=""):
    if len(task) > 4000:
        raise ValueError("Keep the round task within 4000 characters")
    ensure_scheduler(binding_path)
    binding = json.loads(Path(binding_path).read_text())
    address = Path(binding["private_directory"]) / "desktop-scheduler-address"
    async with asyncio.timeout(15):
        while True:
            try:
                reader, writer = await asyncio.open_unix_connection(address.read_text())
                break
            except (FileNotFoundError, ConnectionRefusedError):
                await asyncio.sleep(0.1)
    try:
        writer.write(json.dumps({"task": task}).encode() + b"\n")
        await writer.drain()
        response = await reader.readline()
        if not response:
            raise ResearchError(
                "desktop_dispatch_unknown", "Desktop scheduler disconnected before confirming dispatch"
            )
        result = json.loads(response)
        if "error" in result:
            raise ResearchError(result["error"]["code"], "Desktop scheduler rejected the manual round")
        return result
    finally:
        writer.close()
        await writer.wait_closed()


async def round_detail(binding_path, execution_id):
    binding = json.loads(Path(binding_path).read_text())
    private = Path(binding["private_directory"])
    url = validate_url(binding["url"]).rstrip("/")
    record = json.loads((private / "desktop-host.json").read_text())
    async with HostClient(url, record["token"]) as host:
        status = await host.execution_status(_execution_id(execution_id))
    receipt = private / "desktop-work" / execution_id / "receipt.json"
    if receipt.is_file():
        result = json.loads(receipt.read_text(encoding="utf-8"))
        status["result"] = {
            key: result.get(key)
            for key in ("session_id", "reason", "usage", "output", "error", "stop_reason")
        }
    return status


def create_server(binding_path):
    import httpx
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    binding = json.loads(Path(binding_path).read_text(encoding="utf-8"))
    url = validate_url(binding["url"]).rstrip("/")
    server = FastMCP("Cordate Research Node")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def node_status() -> dict:
        """查看绑定的科研节点、成员和已分配给桌面宿主的实例。"""
        async with httpx.AsyncClient(trust_env=False, timeout=8) as client:
            response = await client.get(url + "/api/view/status")
            response.raise_for_status()
            view = response.json()
        return {
            key: view[key]
            for key in (
                "project_id",
                "project_name",
                "node_id",
                "project_status",
                "member_profiles",
                "member_presence",
                "state",
                "instances",
            ) if key in view
        }

    @server.tool()
    async def start_research_round(task: str = "") -> dict:
        """手动领取一个空闲研究者轮次，可指定本轮任务；自动审核按绑定的触发项派发。"""
        return await manual_round(binding_path,task)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def research_round_status(execution_id: str) -> dict:
        """查看本桌面宿主的执行状态、实际模型和最近一次结果。"""
        return await round_detail(binding_path,execution_id)

    return server


def _execution_id(value):
    import re

    if not re.fullmatch(r"exec_[0-9a-f]{32}", value):
        raise ValueError("Expected a research execution ID")
    return value


async def _deliver_messages(execution, adapter, attempted):
    import httpx
    messages = {msg["message_id"]:msg["content"] for msg in await execution.messages()}
    # A lost acknowledgement response may remove the message from the next poll.
    # Retry the acknowledgement itself, even when it is no longer listed.
    for mid in dict.fromkeys((*attempted, *messages)):
        if mid not in attempted:
            attempted[mid] = "delivery_unknown"
            try:
                if await adapter.send_message(execution.execution_id, messages[mid]) is True:
                    attempted[mid] = "delivered"
            except (ResearchError, httpx.HTTPError, OSError):
                pass  # The adapter may already have injected the text.
        try:
            await execution.acknowledge_message(mid, delivery=attempted[mid])
        except (ResearchError, httpx.HTTPError, OSError):
            continue
        del attempted[mid]


async def run_round(binding_path, execution_id, *, binding=None, shared_adapter=None):
    import httpx
    binding = binding or json.loads(Path(binding_path).read_text())
    private = Path(binding["private_directory"])
    record = json.loads((private / "desktop-host.json").read_text())
    execution_id = _execution_id(execution_id)
    async with HostClient(binding["url"], record["token"]) as host:
        pending = private / "desktop-pending" / (execution_id + ".json")
        if pending.is_file():
            await _deliver_receipt(pending, host, record["host_id"])
            return
        if (private / "desktop-work" / execution_id / "receipt.json").is_file():
            return
        # The launching parent obtained this execution's unique start grant.
        execution = await host.recover(execution_id)
        if (
            execution.status != "starting"
            or execution.spec["model"] != binding["model"]
        ):
            raise ResearchError(
                "invalid_host_state", "Desktop execution is no longer startable"
            )

        async def emit(event):
            if event["type"] == "started":
                await execution.started(
                    event["handle"], event.get("session_id"),
                    session_resumable=event.get("session_resumable"),
                    conversation_input=task or None,
                )
            elif event["type"] == "usage":
                await execution.usage(**event["usage"])
            elif event["type"] == "output" and execution.supports_output:
                await execution.report("output", item=event["item"], text=event["text"],
                                       delta=event.get("delta", False))

        async def invoke(tool, arguments, call_id):
            return await execution.invoke(tool, arguments, call_id=call_id)

        from cordate_executors.base import ConfirmedCancellation, ExecutionContext

        context = ExecutionContext(
            None,
            emit,
            invoke,
            execution.checkpoint,
            str(private / "desktop-work" / execution.spec["instance_id"]),
            report_model_usage=execution.model_usage,
        )
        task_path = private / ("desktop-task-" + execution_id + ".json")
        spec = dict(execution.spec)
        task = ""
        if task_path.exists():
            task = json.loads(task_path.read_text())["task"]
            task_path.unlink()
            if task:
                spec["prompt"] += (
                    "\n\n本轮宿主用户任务（在已授权的角色与工具范围内完成）：\n" + task
                )
        adapter = shared_adapter or _backend(binding)
        try:
            instant_message = (await adapter.capabilities()).get("instant_message")
        except (Exception, asyncio.CancelledError):
            try:
                await _save_exit(private, host, record["host_id"], execution, {
                    "reason":"not_started", "usage":{"tokens":0, "execution_seconds":0}
                })
            finally:
                if shared_adapter is None:
                    await adapter.close()
            raise
        run = asyncio.create_task(adapter.run(spec, context))

        stop_reason = None

        async def cancel(reason):
            nonlocal stop_reason
            stop_reason = reason
            if not await adapter.cancel(execution_id):
                run.cancel()

        async def deliver_messages():
            # Each controller owns one execution. Never resend an uncertain
            # injection when an acknowledgement has to be retried.
            attempted = {}
            while not run.done():
                try:
                    await _deliver_messages(execution,adapter,attempted)
                except (ResearchError, httpx.HTTPError, OSError):
                    pass
                await asyncio.sleep(1)

        monitor = asyncio.create_task(execution.watch_control(cancel, interval=1))
        delivery = None
        if instant_message:
            delivery = asyncio.create_task(deliver_messages())
        try:
            try:
                result = await run
            except ConfirmedCancellation as exc:
                result = exc.outcome
            except asyncio.CancelledError:
                if not stop_reason or asyncio.current_task().cancelling():
                    raise
                result = {"ended_confirmed": False}
            if stop_reason and result.get("ended_confirmed") is True:
                # Runtime stop (e.g. a bound review has closed) may end stdout
                # before the provider's turn/completed. Keep its actual stop reason.
                if result.get("reason") not in {"completed", "not_started"}:
                    result["reason"] = "stopped"
                result["stop_reason"] = stop_reason
            if result.get("error"):
                # Only normalized protocol categories belong in the local diagnostic log.
                print(
                    "Desktop backend:",
                    execution_id,
                    result["error"].get("code"),
                    result["error"].get("category", ""),
                    flush=True,
                )
        except (Exception, asyncio.CancelledError):
            await execution.unknown("desktop_controller_interrupted")
            raise
        else:
            if result.get("ended_confirmed") is True:
                await _save_exit(private, host, record["host_id"], execution, result)
            else:
                await execution.unknown("desktop_exit_unconfirmed")
        finally:
            if delivery is not None:
                delivery.cancel()
                await asyncio.gather(delivery, return_exceptions=True)
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
            if shared_adapter is None:
                await adapter.close()


if __name__ == "__main__":
    if sys.argv[1] == "--serve-rounds":
        # The spawning process already acquired this lock. Hold it until this process exits.
        import os

        with os.fdopen(int(sys.argv[3]), "a+"):
            asyncio.run(serve_rounds(sys.argv[2]))
    elif sys.argv[1] == "--round":
        asyncio.run(run_round(sys.argv[2], sys.argv[3]))
    else:
        create_server(sys.argv[1]).run(transport="stdio")
