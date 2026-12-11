"""Own workbench queries until their SQLite connections are released."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event

from fastapi import HTTPException

from ..util import await_owned


_stopped = ContextVar("workbench_read_stopped", default=None)


@contextmanager
def cancellable_sql(db):
    stopped = _stopped.get()
    if stopped is None:
        yield
        return
    if stopped.is_set():
        raise InterruptedError("Workbench read cancelled")
    db.set_progress_handler(stopped.is_set, 1000)
    try:
        yield
    finally:
        db.set_progress_handler(None, 0)


async def workbench_read(request, operation, *args, **kwargs):
    stopped = Event()

    def run():
        token = _stopped.set(stopped)
        try:
            if stopped.is_set():
                raise InterruptedError("Workbench read cancelled")
            return operation(*args, **kwargs)
        finally:
            _stopped.reset(token)

    async def disconnected():
        while (await request.receive())["type"] != "http.disconnect":
            pass

    worker = asyncio.create_task(asyncio.to_thread(run))
    watcher = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait((worker, watcher), return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            stopped.set()
            await await_owned(asyncio.gather(worker, return_exceptions=True))
            watcher.result()
            raise HTTPException(status_code=499, detail="Client disconnected")
        return worker.result()
    except asyncio.CancelledError:
        stopped.set()
        await await_owned(asyncio.gather(worker, return_exceptions=True))
        raise
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
