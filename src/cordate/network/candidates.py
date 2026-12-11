"""Ownership and reclamation of publication work directories."""
import asyncio
from collections import Counter, deque
from contextlib import contextmanager
from heapq import nsmallest
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat

from cordate.util import await_owned, new_id


_NAME = re.compile(r"candidate_(retired_)?[0-9a-f]{32}")
_BATCH = 8
_LOG = logging.getLogger("cordate.network.node")


class PublicationCandidates:
    def __init__(self, root, store, preparing):
        self.root = root.parent.resolve()/root.name
        self.store = store
        self.preparing = preparing
        self.registering = Counter()
        self.removing = {}
        self.deletion_lock = asyncio.Lock()
        self.after = ""
        self.startup_backlog = deque()

    @contextmanager
    def registering_from(self, directory):
        path = Path(directory).resolve()
        self.registering[path] += 1
        try:
            yield
        finally:
            self.registering[path] -= 1
            if not self.registering[path]:
                del self.registering[path]

    def _protected(self):
        return {p.resolve() for p in self.preparing} | self.registering.keys() | self.removing.keys() | {
            Path(p).resolve() for p in self.store.pending_candidate_directories()}

    def _entries(self, protected, *, cutoff=None):
        if self.root.is_symlink():
            return
        try:
            stream = os.scandir(self.root)
        except FileNotFoundError:
            return
        with stream:
            for entry in stream:
                match = _NAME.fullmatch(entry.name)
                if not match:
                    continue
                path = self.root/entry.name
                if path in protected:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(info.st_mode) and (match[1] or cutoff is None or info.st_mtime<cutoff):
                    yield path,(info.st_dev,info.st_ino,info.st_mtime_ns)

    def _claim(self, directory, stamp=None):
        path = Path(directory)
        match = _NAME.fullmatch(path.name)
        try:
            if not match or self.root.is_symlink() or path.parent.resolve()!=self.root:
                return None
            path = self.root/path.name
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or (stamp and stamp!=(info.st_dev,info.st_ino,info.st_mtime_ns)):
                return None
            if path in self._protected():
                return None
            if match[1]:
                return path,(info.st_dev,info.st_ino)
            # No await between checking ownership and detaching the exact directory.
            # A later use of the old pathname cannot be touched by the worker.
            retired = self.root/new_id("candidate_retired")
            path.rename(retired)
            return retired,(info.st_dev,info.st_ino)
        except FileNotFoundError:
            return None
        except (OSError,sqlite3.Error,RuntimeError):
            _LOG.warning("Could not detach a publication candidate; cleanup will retry",exc_info=True)
            return None

    @staticmethod
    def _remove(path,identity):
        try:
            info = path.lstat()
            if (info.st_dev,info.st_ino)!=identity or not stat.S_ISDIR(info.st_mode):
                return False
            shutil.rmtree(path)
        except FileNotFoundError:
            return not path.exists()
        except (OSError,RecursionError):
            _LOG.warning("Could not remove retired publication workspace; cleanup will retry",exc_info=True)
            return False
        return True

    def release(self, directory):
        claimed = self._claim(directory)
        return self._remove(*claimed) if claimed is not None else False

    def retire(self, directory, stamp=None):
        claimed = self._claim(directory,stamp)
        if claimed is None:
            return None
        return self.discard_detached(*claimed)

    def discard_detached(self, path, identity=None):
        """Schedule an owned scratch path that no live configuration references."""
        if identity is None:
            try:
                info = path.lstat()
            except FileNotFoundError:
                return None
            except OSError:
                _LOG.warning("Could not check detached publication workspace; startup cleanup will retry",exc_info=True)
                return None
            identity = (info.st_dev,info.st_ino)
        task = self.removing[path] = asyncio.create_task(self._delete_in_background(path,identity))
        def finished(done):
            self.removing.pop(path,None)
            if not done.cancelled() and (error := done.exception()) is not None:
                _LOG.error("Publication candidate cleanup failed",exc_info=error)
        task.add_done_callback(finished)
        return task

    async def _delete_in_background(self,path,identity):
        async with self.deletion_lock:
            return await await_owned(asyncio.create_task(asyncio.to_thread(self._remove,path,identity)))

    def recover(self):
        # Startup holds the node identity and sees the survivors of the previous run.
        # Detach orphans even if they were created just before the process stopped.
        found = deque(self._entries(self._protected()))
        while found:
            path,stamp = found.popleft()
            claimed = self._claim(path,stamp)
            if claimed is not None:
                self.startup_backlog.append((claimed[0],stamp))

    def _page(self, protected, cutoff, after):
        return nsmallest(_BATCH,self._entries(protected,cutoff=cutoff),
                         key=lambda item:(item[0].name<=after,item[0].name))

    async def sweep(self, cutoff):
        if self.startup_backlog:
            while self.startup_backlog:
                path,stamp = self.startup_backlog.popleft()
                if task := self.retire(path,stamp):
                    await await_owned(task)
            return
        page = await await_owned(asyncio.create_task(asyncio.to_thread(self._page,self._protected(),cutoff,self.after)))
        for path,stamp in page:
            self.after = path.name
            if task := self.retire(path,stamp):
                await await_owned(task)

    async def drain(self):
        while self.removing:
            await asyncio.gather(*tuple(self.removing.values()),return_exceptions=True)
