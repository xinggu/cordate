"""Shared Pi SDK process, with one bidirectional channel per execution."""

import asyncio
import json
import os
from uuid import uuid4

from cordate.errors import ResearchError
from cordate.util import await_owned
from .cli import CLIAdapter


class PiHost:
    def __init__(self, proc):
        self.proc = proc
        self.channels = {}
        self.queries = {}
        self.dead = False
        self.reader = asyncio.create_task(self._read())

    @classmethod
    async def start(cls, node, worker, directory, env):
        spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                node,
                str(worker),
                str(directory),
                "host",
                cwd=directory,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=8 * 1024 * 1024,
                start_new_session=os.name != "nt",
            )
        )
        try:
            return cls(await await_owned(spawn))
        except asyncio.CancelledError:
            if not spawn.cancelled() and spawn.exception() is None:
                await await_owned(asyncio.create_task(CLIAdapter._terminate(spawn.result())))
            raise

    async def write(self, key, **packet):
        if self.dead:
            raise OSError("Pi host exited")
        self.proc.stdin.write((json.dumps({"id": key, **packet}, ensure_ascii=False) + "\n").encode())
        await self.proc.stdin.drain()

    async def catalog(self):
        key = str(uuid4())
        result = self.queries[key] = asyncio.get_running_loop().create_future()
        try:
            await self.write(key, catalog=True)
            return await asyncio.wait_for(result, 30)
        finally:
            self.queries.pop(key, None)

    async def _read(self):
        try:
            while line := await self.proc.stdout.readline():
                msg = json.loads(line)
                result = self.queries.get(msg["id"])
                if result is not None and not result.done():
                    if "models" in msg:
                        result.set_result(msg["models"])
                    else:
                        result.set_exception(
                            ResearchError("pi_catalog_unavailable", "Pi model catalog failed")
                        )
                    continue
                channel = self.channels.get(msg["id"])
                if channel is None:
                    continue
                if "closed" in msg:
                    channel.finish(msg["closed"])
                else:
                    channel.events.put_nowait(msg["event"])
        except (OSError, KeyError, ValueError, TypeError, asyncio.QueueFull):
            pass
        finally:
            self.dead = True

            async def drain():
                while await self.proc.stdout.read(65536):
                    pass

            draining = asyncio.create_task(drain())
            try:
                await CLIAdapter._terminate(self.proc)
            finally:
                draining.cancel()
                await asyncio.gather(draining, return_exceptions=True)
                for future in self.queries.values():
                    if not future.done():
                        future.set_exception(OSError("Pi host exited"))
                for channel in list(self.channels.values()):
                    channel.finish(1)

    async def close(self):
        self.proc.stdin.close()
        try:
            await asyncio.wait_for(asyncio.shield(self.reader), 3)
        except TimeoutError:
            await CLIAdapter._terminate(self.proc)
            await self.reader
