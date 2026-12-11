"""Multiplex one stdio App Server connection by request, thread and turn."""

import asyncio
import json
import os

from cordate.errors import ResearchError
from cordate.util import await_owned
from .cli import CLIAdapter


class CodexHost:
    def __init__(self, process):
        self.process = process
        self.pending = {}
        self.cleanup_tasks = set()
        self.threads = {}
        self.serial = 0
        self.leases = 0
        self.exited = asyncio.Event()
        self.failed = False
        self.closing = False
        self.retired = False
        self.reader = asyncio.create_task(self._read())

    @classmethod
    async def start(cls, args, home, env):
        spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *args,
                cwd=home,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=8 * 1024 * 1024,
                start_new_session=os.name != "nt",
            )
        )
        try:
            proc = await await_owned(spawn)
        except asyncio.CancelledError:
            if not spawn.cancelled() and spawn.exception() is None:
                await await_owned(asyncio.create_task(CLIAdapter._terminate(spawn.result())))
            raise
        host = cls(proc)
        try:
            reply = await host.request(
                "initialize",
                {
                    "clientInfo": {"name": "cordate", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            if "result" not in reply:
                raise ResearchError("executor_protocol", "Codex initialization failed")
            await host.write({"method": "initialized"})
            return host
        except BaseException:
            await await_owned(asyncio.create_task(host.close()))
            raise

    async def write(self, packet):
        if self.failed:
            raise ResearchError("executor_protocol", "Codex host has exited")
        self.process.stdin.write((json.dumps(packet, ensure_ascii=False) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method, params, channel=None):
        self.serial += 1
        key = self.serial
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = (method, channel, future)
        try:
            await self.write({"id": key, "method": method, "params": params})
            return await asyncio.wait_for(asyncio.shield(future), 45)
        finally:
            # Keep routing a late turn/start acknowledgement so cleanup can interrupt it.
            if not future.done():
                future.cancel()

    async def _read(self):
        try:
            while line := await self.process.stdout.readline():
                msg = json.loads(line)
                method = msg.get("method")
                if not method:
                    req = self.pending.pop(msg.get("id"), None)
                    if req:
                        operation, channel, future = req
                        result = msg.get("result", {})
                        if channel and "error" not in msg:
                            if operation in {"thread/start", "thread/resume"} and not channel.released:
                                tid = result["thread"]["id"]
                                if not channel.thread or channel.thread == tid:
                                    try:
                                        channel.bind(tid)
                                    except ResearchError as error:
                                        if not future.done():
                                            future.set_exception(error)
                                        continue
                            elif operation == "turn/start":
                                channel.turn = result["turn"]["id"]
                                channel.ack.set()
                        elif channel and operation == "turn/start":
                            channel.ack.set()
                            channel.done.set()
                        if not future.done():
                            future.set_result(msg)
                    continue
                data = msg.get("params", {})
                channel = self.threads.get(data.get("threadId"))
                if channel:
                    if method == "turn/completed" and data["turn"]["id"] == channel.turn:
                        channel.done.set()
                    if not channel.overrun and not channel.detached:
                        try:
                            channel.events.put_nowait(msg)
                            continue
                        except asyncio.QueueFull:
                            channel.overrun = True
                if "id" in msg:
                    await self.write(
                        {"id": msg["id"], "error": {"code": -32601, "message": "Unbound request"}}
                    )
        except (OSError, ValueError, KeyError, TypeError, ResearchError, asyncio.QueueFull):
            pass
        finally:
            self.failed = True

            # Drain the pipe while reaping. A corrupt/overlong frame may leave it full.
            async def drain():
                while await self.process.stdout.read(65536):
                    pass

            draining = asyncio.create_task(drain())
            try:
                await CLIAdapter._terminate(self.process)
            finally:
                draining.cancel()
                await asyncio.gather(draining, return_exceptions=True)
                self.exited.set()
                for _, _, future in self.pending.values():
                    if not future.done():
                        future.set_exception(ResearchError("executor_protocol", "Codex host exited"))
                self.pending.clear()
                for channel in self.threads.values():
                    channel.ack.set()
                    channel.done.set()

    async def close(self):
        self.closing = True
        if not self.reader.done():
            self.process.stdin.close()
            try:
                await asyncio.wait_for(self.exited.wait(), 2)
            except TimeoutError:
                await CLIAdapter._terminate(self.process)
        await self.reader


class CodexChannel:
    def __init__(self, host):
        self.host = host
        self.thread = self.turn = None
        self.released = False
        self.overrun = False
        self.detached = False
        self.events = asyncio.Queue(maxsize=8192)
        self.ack = asyncio.Event()
        self.done = asyncio.Event()

    def bind(self, thread):
        owner = self.host.threads.get(thread)
        if owner is not None and owner is not self:
            raise ResearchError("execution_busy", "Thread already has an active execution")
        self.thread = thread
        self.host.threads[thread] = self

    async def receive(self):
        if self.overrun:
            raise ResearchError("executor_protocol", "Execution output backlog exceeded")
        if not self.events.empty():
            return self.events.get_nowait()
        read = asyncio.create_task(self.events.get())
        exit_notice = asyncio.create_task(self.host.exited.wait())
        try:
            await asyncio.wait((read, exit_notice), return_when=asyncio.FIRST_COMPLETED)
            if read.done():
                return read.result()
            raise ResearchError("executor_protocol", "Codex host exited")
        finally:
            for task in (read, exit_notice):
                task.cancel()
            await asyncio.gather(read, exit_notice, return_exceptions=True)

    async def _chase_interruption(self):
        # The caller has reported an unknown exit. Retain routing for a late
        # start acknowledgement, but never deliver tools on the revoked run.
        host = self.host
        try:
            while not self.done.is_set() and not host.exited.is_set():
                if host.leases == 0:
                    await host.close()
                    break
                try:
                    async with asyncio.timeout(3):
                        await self.ack.wait()
                        if self.turn and not self.done.is_set():
                            await host.request(
                                "turn/interrupt", {"threadId": self.thread, "turnId": self.turn}
                            )
                            await self.done.wait()
                except (TimeoutError, ResearchError, OSError):
                    await asyncio.sleep(0.25)
            if not host.failed and host.threads.get(self.thread) is self:
                await host.request("thread/unsubscribe", {"threadId": self.thread})
        except (TimeoutError, ResearchError, OSError):
            pass
        finally:
            if host.threads.get(self.thread) is self:
                del host.threads[self.thread]

    async def release(self, dispatched):
        host = self.host
        try:
            if dispatched and not self.done.is_set() and not host.failed:
                try:
                    async with asyncio.timeout(6):
                        await self.ack.wait()
                        if self.turn and not self.done.is_set():
                            await host.request(
                                "turn/interrupt", {"threadId": self.thread, "turnId": self.turn}
                            )
                            await self.done.wait()
                except (TimeoutError, ResearchError, OSError):
                    if host.leases != 1:
                        if not self.done.is_set():
                            self.detached = True
                            task = asyncio.create_task(self._chase_interruption())
                            host.cleanup_tasks.add(task)
                            task.add_done_callback(host.cleanup_tasks.discard)
                        return self.done.is_set()
                    await host.close()
            if self.thread and host.threads.get(self.thread) is self and not host.failed:
                await host.request("thread/unsubscribe", {"threadId": self.thread})
            if host.failed:
                await host.exited.wait()
            return True
        except (TimeoutError, ResearchError, OSError):
            return self.done.is_set() or host.exited.is_set() or not dispatched
        finally:
            self.released = True
            if not self.detached and host.threads.get(self.thread) is self:
                del host.threads[self.thread]
