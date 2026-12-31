"""Pinned, per-user Pi installation and an execution-scoped SDK worker."""
import asyncio
import errno
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from threading import Lock, Thread

from cordate.config.sources import profile_library
from cordate.errors import ResearchError
from cordate.pricing import meter
from cordate.util import await_owned, file_stamp, lock_exclusive
from .base import Adapter, ConfirmedCancellation, capabilities, fixed_model, tool_mapping, tool_name
from .pi_host import PiHost

PI_VERSION = "1.5.2"
GOAL_VERSION = "1.0.11"
WORKER = Path(__file__).with_name("pi_worker.mjs")
NODE_REQUIREMENT = "Node.js 22.19.0 至 26.x 的正式版本"
_node_cache = {}
_node_lock = Lock()


def runtime_directory():
    return profile_library().parent / "executors" / f"pi-{PI_VERSION}-goal-{GOAL_VERSION}"


_PACKAGES = {"@earendil-works/pi-coding-agent":PI_VERSION, "@earendil-works/pi-ai":PI_VERSION,
             "@kky42/pi-goal":GOAL_VERSION}
_ENTRIES = ("@earendil-works/pi-coding-agent/dist/index.js",
            "@earendil-works/pi-coding-agent/dist/core/http-dispatcher.js",
            "@earendil-works/pi-coding-agent/dist/bundle/cli.js", "@earendil-works/pi-ai/dist/index.js",
            "@kky42/pi-goal/index.ts", ".bin/pi.cmd" if os.name == "nt" else ".bin/pi")


@lru_cache(maxsize=32)
def _package_identity(path, stamp):
    with path.open(encoding="utf-8") as source:
        if file_stamp(os.fstat(source.fileno())) != stamp:
            raise ValueError("Package changed")
        package = json.load(source)
        if file_stamp(os.fstat(source.fileno())) != stamp:
            raise ValueError("Package changed")
        return package["name"], package["version"]


def installed(directory=None):
    modules = (directory or runtime_directory()) / "node_modules"
    try:
        for name, version in _PACKAGES.items():
            manifest = modules / name / "package.json"
            info = manifest.stat()
            if not stat.S_ISREG(info.st_mode) or _package_identity(manifest, file_stamp(info)) != (name, version):
                return False
        for entry in _ENTRIES:
            info = (modules / entry).stat()
            if not stat.S_ISREG(info.st_mode) or not info.st_size:
                return False
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False
    return True


def _compatible_node(env=None, cwd=None):
    """Resolve the actual interpreter. A version manager can change targets without changing its shim."""
    env = os.environ if env is None else env
    search_path = env.get("PATH",os.defpath)
    if cwd is not None:
        search_path = os.pathsep.join(os.path.join(cwd,entry) for entry in search_path.split(os.pathsep))
    node = shutil.which("node", path=search_path)
    if not node:
        raise ResearchError("executor_unavailable", "Pi 和 Goal 需要 " + NODE_REQUIREMENT)
    try:
        node = os.path.abspath(node)
        stamp = file_stamp(os.stat(node))
        with _node_lock:
            if _node_cache.get(node) == stamp:
                return node
        result = subprocess.run([node,"-p","JSON.stringify([process.versions.node,process.execPath])"],
                                cwd=cwd,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,timeout=5,check=True)
        reported = json.loads(result.stdout)
        if not isinstance(reported,list) or len(reported) != 2 or not all(isinstance(x,str) for x in reported):
            raise ValueError("Unexpected Node version response")
        version, executable = reported
        match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\+[A-Za-z0-9.-]+)?",version)
        if not match or not (22,19,0) <= tuple(map(int,match.groups())) < (27,0,0):
            raise ResearchError("pi_node_version","当前 Node.js 版本不适用于锁定的 Pi 和 Goal。请使用 " + NODE_REQUIREMENT)
        if not os.path.isabs(executable) or not os.path.isfile(executable):
            raise ValueError("No executable path")
        if os.path.samefile(node,executable) and file_stamp(os.stat(node)) == stamp:
            with _node_lock:
                if node not in _node_cache and len(_node_cache) >= 32:
                    _node_cache.pop(next(iter(_node_cache)))
                _node_cache[node] = stamp
            return node
        return executable
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        raise ResearchError("pi_check_failed", "无法核对 Node.js，请检查执行节点的 " + NODE_REQUIREMENT) from exc


def _loads_runtime(directory, node):
    # Check the actual imports and Goal registration without reading the user's
    # accounts, models or project extensions. This probe makes no model call.
    with tempfile.TemporaryDirectory(prefix="research-pi-check-") as tmp:
        env = {k:os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR") if k in os.environ}
        env.update(HOME=tmp, USERPROFILE=tmp, PI_CODING_AGENT_DIR=str(Path(tmp)/"agent"), PI_OFFLINE="1")
        env["PATH"] = str(Path(node).parent) + os.pathsep + env.get("PATH","")
        try:
            check = subprocess.run([node, str(WORKER), str(directory), "check-install"], cwd=tmp, env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=45)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ResearchError("pi_check_failed", "无法完成 Pi 安装检查，请检查 Node.js 后重试") from exc
    if check.returncode == 78:  # check-install explicitly rejected the installed SDK or Goal.
        return False
    if check.returncode:
        raise ResearchError("pi_check_failed", "Pi 加载检查未正常结束，请重试")
    return True


def _preserve(path):
    folder = Path(tempfile.mkdtemp(prefix=path.name + ".previous-", dir=path.parent))
    previous = folder / "runtime"
    try:
        path.rename(previous)
    except BaseException:
        folder.rmdir()
        raise
    return previous


def _run_install(args, *, cwd, idle_timeout=180, node=None):
    # npm logs completed fetches. Drain without retaining any URLs or diagnostics.
    env = None if node is None else {**os.environ, "PATH":str(Path(node).parent)+os.pathsep+os.environ.get("PATH","")}
    with subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          bufsize=0, start_new_session=os.name != "nt", close_fds=True) as process:
        last_output = time.monotonic()
        guard = Lock()

        def drain():
            nonlocal last_output
            try:
                while process.stdout.read(65536):
                    with guard:
                        last_output = time.monotonic()
            except (OSError, ValueError):
                pass  # The pipe may close during termination.

        reader = Thread(target=drain, daemon=True)
        reader.start()
        try:
            while process.poll() is None:
                with guard:
                    remaining = idle_timeout - (time.monotonic() - last_output)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, idle_timeout)
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    continue  # Check whether npm reported progress in the interim.
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, args)
        finally:
            if process.poll() is None:
                if os.name == "nt":
                    process.kill()
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                process.wait()
            reader.join(timeout=1)


def _download_runtime(directory, ready, node):
    npm = shutil.which("npm")
    if not npm:
        raise ResearchError("executor_unavailable", "首次下载 Pi 需要 npm")
    logging.getLogger(__name__).warning("正在本机安装固定版本的 Pi 和 Goal 扩展。")
    with tempfile.TemporaryDirectory(prefix="." + directory.name + ".download-", dir=directory.parent) as tmp:
        staged = Path(tmp) / "runtime"
        staged.mkdir()
        try:
            _run_install([npm, "install", "--engine-strict", "--ignore-scripts", "--no-fund", "--no-audit",
                          "--no-progress", "--loglevel=http", "--no-save", "--prefix", str(staged),
                          f"@earendil-works/pi-coding-agent@{PI_VERSION}", f"@kky42/pi-goal@{GOAL_VERSION}"],
                         cwd=staged, node=node)
        except subprocess.TimeoutExpired as exc:
            raise ResearchError("pi_install_failed", "npm 已连续 180 秒无输出，请检查下载连接后重试") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise ResearchError("pi_install_failed", "Pi 安装失败，请检查 Node.js、npm、网络和磁盘空间后重试") from exc
        if not installed(staged):
            raise ResearchError("pi_install_failed", "下载内容缺少锁定的 Pi 或 Goal 文件")
        if os.path.lexists(ready):
            _preserve(ready)
        staged.rename(ready)
    # npm has exited successfully. Keep these exact bytes across an interrupted
    # probe; a future lock holder must still pass check-install before publication.
    if not _loads_runtime(ready, node):
        shutil.rmtree(ready)  # Only the candidate just downloaded by this lock holder.
        raise ResearchError("pi_install_failed", "安装内容未通过 Pi 和 Goal 加载检查")


def _lock_install(fd):
    # On Windows the CRT's blocking lock can still time out in about ten
    # seconds. Allow the current npm download and its load checks to finish.
    deadline = time.monotonic() + 300
    while True:
        try:
            lock_exclusive(fd, blocking=True)
            return
        except OSError as exc:
            if os.name != "nt" or exc.errno not in {errno.EACCES, errno.EDEADLK}:
                raise
            if time.monotonic() >= deadline:
                raise ResearchError("pi_install_busy", "其他进程仍在设置 Pi，请稍后再检查") from exc
            time.sleep(0.1)


def ensure_runtime(*, verify=False, env=None, cwd=None):
    directory = runtime_directory()
    ready = directory.with_name("." + directory.name + ".ready")
    if not verify and not os.path.lexists(ready) and installed(directory):
        _compatible_node(env, cwd)
        return directory
    try:
        directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = directory.with_name("." + directory.name + ".install.lock")
        with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as stream:
            _lock_install(stream.fileno())
            node = _compatible_node(env, cwd)
            pending = os.path.lexists(ready)
            if installed(directory):
                if not verify and not pending:
                    return directory
                if _loads_runtime(directory, node):
                    if pending:
                        _preserve(ready)  # Active installation is healthy; retire the redundant candidate.
                    return directory
            # A completed download can outlive either its checker or its publisher.
            if not installed(ready) or not _loads_runtime(ready, node):
                _download_runtime(directory, ready, node)
            previous = _preserve(directory) if os.path.lexists(directory) else None
            try:
                ready.rename(directory)
            except OSError:
                if not installed(directory) or not _loads_runtime(directory, node):
                    if previous is not None:
                        try:
                            if os.path.lexists(directory):
                                raise FileExistsError(str(directory))
                            previous.rename(directory)
                        except OSError as exc:
                            raise ResearchError("pi_install_failed", "Pi 发布中断，已保留原运行目录和待启用安装",
                                                {"previous_directory":str(previous), "ready_directory":str(ready)}) from exc
                        previous.parent.rmdir()
                    raise
            if previous is not None:
                logging.getLogger(__name__).warning("Pi 已重新安装，原运行目录保存在 %s", previous)
        return directory
    except OSError as exc:
        raise ResearchError("pi_install_failed", "无法发布 Pi 运行目录，请检查磁盘空间与目录权限后重试") from exc


async def catalog(directory=None, env=None):
    from cordate.executor_catalog import command_output
    directory = directory or runtime_directory()
    if not installed(directory):
        return []
    node = await asyncio.to_thread(_compatible_node, env, directory)
    return json.loads(await command_output([node, str(WORKER), str(directory), "models"], directory, env=env))


_ERROR_MESSAGES = {
    "pi_model_unavailable": "启动时 Pi 的供应商或可用模型已变化，请刷新目录。",
    "pi_temperature_unsupported": "所选 Pi 供应商协议不能设置采样温度。",
    "pi_session_missing": "找不到要续接的本实例 Pi 会话。",
    "pi_session_configuration": "Pi 会话未能绑定本轮指定的模型、思考程度或工具。",
    "pi_goal_blocked": "Pi Goal 报告目标受阻。",
    "pi_goal_incomplete": "Pi 会话结束时未收到目标完成回执。",
    "pi_execution_failed": "Pi 供应商调用未成功结束。",
    "pi_channel_closed": "Pi 执行通道已关闭。",
    "pi_protocol": "Pi 返回了与当前执行阶段不符的消息。",
    "pi_worker_error": "Pi 工作进程执行失败，请检查本机配置和供应商连接。",
    "pi_process_launch": "无法启动 Pi 工作进程，请检查 Node.js 安装。",
}


def _diagnostic(code):
    code = code if isinstance(code, str) and code in _ERROR_MESSAGES else "pi_worker_error"
    return {"code":code, "message":_ERROR_MESSAGES[code]}


def _not_started(error):
    return {"ended_confirmed":True, "reason":"not_started", "error":error,
            "usage":{"tokens":0, "execution_seconds":0}}


def _message_meter(raw):
    if not isinstance(raw, dict):
        return None
    counts = [raw.get(k) for k in ("input", "cacheRead", "cacheWrite", "output")]
    if any(type(n) is not int or n < 0 for n in counts):
        return None
    total = raw.get("totalTokens")
    # Pi supplies an all-zero usage structure even when a provider omits its meter.
    if type(total) is not int or total <= 0 or sum(counts) != total:
        return None
    return meter(total, input=sum(counts[:3]), output=counts[3], cached=counts[1], written=counts[2])


class _Worker:
    def __init__(self):
        self.owner = asyncio.current_task()
        self.done = asyncio.get_running_loop().create_future()
        self.host = None
        self.spawned_at = None
        self.stopping = False
        self.started = False
        self.dispatched = False
        self.public_parts = []
        self.last_output = ""

    def public_output(self):
        return "".join(self.public_parts) if self.public_parts else self.last_output

    def check(self):
        if self.stopping:
            raise ResearchError("stop_requested", "Pi 执行已收到停止请求。")

    def finish(self, code):
        if not self.exit.done():
            self.exit.set_result(code)
            self.events.put_nowait(None)

    async def spawn(self, adapter, eid, directory, work_directory):
        self.check()
        self.host = await adapter._session_host(directory, work_directory)
        self.eid = eid
        self.spawned_at = time.monotonic()
        self.exit = asyncio.get_running_loop().create_future()
        self.events = asyncio.Queue()
        self.host.channels[eid] = self
        try:
            await self.host.write(eid, open=True, cwd=str(Path(work_directory).resolve()))
        except OSError:
            await self.host.reader
            raise

    async def stop(self):
        self.stopping = True
        if self.host and not self.exit.done():
            try:
                await self.host.write(self.eid, stop=True)
            except OSError:
                pass
            while not self.exit.done():
                try:
                    await asyncio.wait_for(asyncio.shield(self.exit), 5)
                except TimeoutError:
                    if all(worker.stopping or worker.exit.done() for worker in self.host.channels.values()):
                        await self.host.close()
                    else:
                        await self.host.write(self.eid, stop=True)

    async def reap(self):
        if self.host:
            try:
                await self.stop()
            finally:
                self.host.channels.pop(self.eid, None)


class PiAdapter(Adapter):
    uses_mcp_bridge = False

    def __init__(self, config):
        self.env = {**os.environ, **config.get("env", {})}
        self.options = config.get("options", {})
        self._workers = {}
        self._host = None
        self._host_lock = asyncio.Lock()
        self._probe = None
        self._closed = False

    async def _session_host(self, directory, cwd):
        async with self._host_lock:
            if self._closed:
                raise ResearchError("driver_closed", "Pi 执行端已关闭。")
            if self._host is None or self._host.dead:
                node = await asyncio.to_thread(_compatible_node, self.env, cwd)
                self._host = await PiHost.start(node, WORKER, directory, self.env)
            return self._host

    async def capabilities(self):
        directory = runtime_directory()
        await await_owned(
            asyncio.create_task(
                asyncio.to_thread(ensure_runtime, env=self.env, cwd=directory if directory.is_dir() else None)
            )
        )
        return capabilities(
            context_isolation=True,
            host_environment=True,
            native_goal=True,
            resume_session=True,
            reasoning_effort=True,
            tools=True,
            usage_tokens=True,
            separate_system_prompt=True,
        )

    async def _probe_models(self):
        caps = await self.capabilities()
        try:
            rows = (
                await self._host.catalog()
                if self._host and not self._host.dead
                else await catalog(env=self.env)
            )
        except (OSError, ValueError, TimeoutError) as exc:
            raise ResearchError(
                "pi_catalog_unavailable", "无法读取 Pi 模型目录，请检查本机配置和 Node.js。"
            ) from exc
        return caps, rows

    def _probe_done(self, task):
        if self._probe is task:
            self._probe = None
        if not task.cancelled():
            task.exception()  # A caller may have been stopped during discovery.

    async def preflight(self, model):
        model = fixed_model(model)
        if self._closed:
            raise ResearchError("driver_closed", "Pi 执行端已关闭。")
        if self._probe is None or self._probe.done():
            self._probe = asyncio.create_task(self._probe_models())
            self._probe.add_done_callback(self._probe_done)
        try:
            caps, rows = await asyncio.shield(self._probe)
        except asyncio.CancelledError:
            if self._closed and not asyncio.current_task().cancelling():
                raise ResearchError("driver_closed", "Pi 执行端已关闭。") from None
            raise
        if self._closed:
            raise ResearchError("driver_closed", "Pi 执行端已关闭。")
        matches = [row for row in rows if row["id"] == model]
        if not matches:
            matches = [row for row in rows if row["id"].partition("/")[2] == model]
        if len(matches) != 1:
            raise ResearchError("model_unavailable", "请配置 Pi 的供应商凭证，并选择目录中唯一的 provider/model")
        row = matches[0]
        if "temperature" in self.options and row.get("supports_temperature") is False:
            raise ResearchError("pi_temperature_unsupported", _ERROR_MESSAGES["pi_temperature_unsupported"])
        return {**caps, "reasoning_efforts":row.get("levels"),
                "configured_reasoning_effort":self.options.get("reasoning_effort"),
                "model_admission":{"model":model, "source":"pi:" + row["id"].partition("/")[0],
                                   "selection":"pinned_backend"}}

    async def run(self, spec, context):
        eid = spec["execution_id"]
        if self._closed:
            return _not_started(ResearchError("driver_closed", "Pi 执行端已关闭。").to_dict())
        if eid in self._workers:
            raise ResearchError("execution_busy", "Pi 正在承接该执行。")
        worker = self._workers[eid] = _Worker()
        result = None
        try:
            try:
                result = await self._run(spec, context, worker)
            finally:
                await await_owned(asyncio.create_task(worker.reap()))
        except asyncio.CancelledError as exc:
            # Report only after the worker and the awaited tool invocation have unwound.
            if worker.host and not worker.exit.done():
                raise
            if result is None:
                error = ResearchError("stop_requested", "Pi 执行已取消。").to_dict()
                result = (_not_started(error) if not worker.started else
                          {"reason":"stopped","ended_confirmed":True,"error":error,"output":worker.public_output(),
                           "usage":None if worker.dispatched else {"tokens":0,"execution_seconds":time.monotonic()-worker.spawned_at}})
            raise ConfirmedCancellation(result) from exc
        finally:
            self._workers.pop(eid, None)
            worker.done.set_result(None)
        return result

    async def _run(self, spec, context, worker):
        eid = spec["execution_id"]
        tools = spec.get("tools", [])
        try:
            directory = await await_owned(asyncio.create_task(asyncio.to_thread(ensure_runtime,env=self.env,
                                                                                cwd=context.work_directory)))
            if self._closed:
                raise ResearchError("driver_closed", "Pi 执行端已关闭。")
            environment = spec.get("environment") or "isolated"
            if environment not in {"isolated", "host"}:
                raise ResearchError(
                    "executor_configuration", "Unsupported execution environment"
                )
            mapping = tool_mapping(tools)
            command = {k:spec[k] for k in ("model", "mode", "session", "prompt")}
            command["system_prompt"] = spec.get("system_prompt", "")
            command["source"] = spec["model_admission"]["source"]
            command.update(self.options)
            command["environment"] = environment
            command.update(reasoning_effort=spec.get("reasoning_effort") or self.options.get("reasoning_effort"),
                           tools=[{**d, "wire_name":tool_name(d.get("id", d["name"]))} for d in tools])
            await await_owned(asyncio.create_task(worker.spawn(self,eid,directory,context.work_directory)))
            worker.check()
            host = worker.host
        except ResearchError as exc:
            return _not_started(exc.to_dict())
        except OSError:
            return _not_started(_diagnostic("pi_process_launch"))

        async def send(value):
            await host.write(eid,data=value)

        reason, session_id, error = "failed", None, None
        snapshot_parts = []
        total, messages, auxiliary_requests, measured = 0, 0, 0, True
        ended = False

        async def record_usage(event, request_id):
            nonlocal total, measured
            detail = _message_meter(event.get("usage"))
            if detail is None:
                measured = False
            else:
                total += detail["total"]
                await context.record_usage(spec, request_id, detail, price_source=event.get("priceSource"))

        try:
            await send(command)
            while (event := await worker.events.get()) is not None:
                kind = event["type"]
                if error is not None:
                    raise ResearchError("pi_protocol", _ERROR_MESSAGES["pi_protocol"])
                if kind == "error":
                    error = _diagnostic(event.get("code"))
                    continue  # The worker has reported failure and will close its channel.
                if kind == "ready" and not worker.started:
                    session_id = event["session_id"]
                    worker.check()
                    await context.checkpoint()
                    worker.check()
                    worker.started = True
                    await context.emit(
                        {
                            "type": "started",
                            "session_id": session_id,
                            "handle": {"pid": host.proc.pid, "execution_id": eid, "session_id": session_id},
                        }
                    )
                    await context.checkpoint()
                    worker.check()
                    # Once written, the worker may have received the grant even if drain() fails.
                    worker.dispatched = True
                    await send({"type": "start"})
                elif not worker.dispatched or ended:
                    raise ResearchError("pi_protocol", _ERROR_MESSAGES["pi_protocol"])
                elif kind == "request_ready":
                    worker.check()
                    await context.checkpoint()
                    worker.check()
                    await send({"type":"request_allowed"})
                elif kind == "tool":
                    identifier = event["name"]
                    if mapping.get(tool_name(identifier)) != identifier:
                        raise ResearchError("unknown_tool", "Pi requested a tool outside this execution")
                    value = await context.invoke(identifier, event["args"], eid + ":" + event["call"])
                    await send({"call":event["call"], "value":value})
                elif kind == "auxiliary_usage":
                    auxiliary_requests += 1
                    await record_usage(event, [eid, "auxiliary", auxiliary_requests])
                elif kind in {"text_delta", "message_part"}:
                    text = event["text"]
                    if not isinstance(text, str) or not text or (kind == "text_delta" and snapshot_parts):
                        raise ResearchError("pi_protocol", _ERROR_MESSAGES["pi_protocol"])
                    if kind == "message_part":
                        snapshot_parts.append(text)
                    else:
                        worker.public_parts.append(text)
                        await context.emit({"type":"output", "item":str(messages+1), "delta":True, "text":text})
                elif kind == "message":
                    modes = event.keys() & {"text", "streamed", "chunked"}
                    if modes == {"chunked"} and event["chunked"] is True and snapshot_parts:
                        output = "".join(snapshot_parts)
                    elif modes == {"streamed"} and event["streamed"] is True and worker.public_parts and not snapshot_parts:
                        output = "".join(worker.public_parts)
                    elif modes == {"text"} and isinstance(event["text"], str) and not snapshot_parts:
                        output = event["text"]
                    else:
                        raise ResearchError("pi_protocol", _ERROR_MESSAGES["pi_protocol"])
                    messages += 1
                    had_deltas = bool(worker.public_parts)
                    worker.last_output = output
                    worker.public_parts.clear()
                    snapshot_parts.clear()
                    await record_usage(event, [eid, messages])
                    if output or had_deltas:
                        await context.emit({"type":"output", "item":str(messages), "text":output})
                elif kind == "end" and event.get("reason") in {"completed","failed","limit","stopped"}:
                    if worker.public_parts or snapshot_parts:
                        raise ResearchError("pi_protocol", _ERROR_MESSAGES["pi_protocol"])
                    reason, ended = event["reason"], True
                    if event.get("code"):
                        error = _diagnostic(event["code"])
                else:
                    raise ResearchError("pi_protocol", _ERROR_MESSAGES["pi_protocol"])
            code = await worker.exit
            if code:
                reason = "stopped" if code < 0 else "failed"
        except ResearchError as exc:
            error = exc.to_dict()
            reason = "stopped" if exc.code in {"execution_not_running","stop_requested"} else "failed"
            measured = False
        except (ValueError, OSError, KeyError, TypeError):
            error, measured, reason = _diagnostic("pi_protocol"), False, "failed"
        if worker.stopping and not ended:
            reason = "stopped"
            error = ResearchError("stop_requested", "Pi 执行已停止。").to_dict()
        if not worker.started:
            return _not_started(error or _diagnostic("pi_worker_error"))
        elapsed = time.monotonic() - worker.spawned_at
        usage = None
        if not worker.dispatched:
            usage = {"tokens":0, "execution_seconds":elapsed}
        elif messages and measured and ended and worker.exit.done() and worker.exit.result() == 0:
            usage = {"tokens":total, "execution_seconds":elapsed}
        if reason == "failed" and error is None:
            error = _diagnostic("pi_execution_failed")
        return {"ended_confirmed":True, "reason":reason, "output":worker.public_output(), "session_id":session_id if worker.dispatched else None, "usage":usage,
                **({"error":error} if error else {})}

    async def cancel(self, execution_id):
        worker = self._workers.get(execution_id)
        if worker is None:
            return False
        await worker.stop()
        return True

    async def close(self):
        self._closed = True
        await await_owned(asyncio.create_task(self._drain(asyncio.current_task())))

    async def _drain(self, requester):
        probe = self._probe
        workers = list(self._workers.values())
        if probe is not None and not probe.done() and not probe.cancelling():
            probe.cancel()
        await asyncio.gather(*(worker.stop() for worker in workers))
        if probe is not None:
            await asyncio.gather(probe, return_exceptions=True)
        await asyncio.gather(*(worker.done for worker in workers if worker.owner is not requester))
        async with self._host_lock:
            if self._host:
                await self._host.close()
                self._host = None
