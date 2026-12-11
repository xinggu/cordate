"""Read an already-confirmed attachment from the available members of one repair pass."""

import asyncio
from collections import deque
from functools import partial

from cordate.errors import ResearchError
from cordate.util import await_owned


RETRYABLE_FILE_ERRORS = {
    "peer_unreachable", "peer_address_unavailable", "transport_closed", "content_not_ready",
    "content_not_shared", "invalid_chunk", "checkpoint_checksum", "source_restricted",
}


class InheritedFileReader:
    def __init__(self, peers, read, delay, alternatives, *, authorized=None):
        self.peers = list(peers)
        self.read = read
        self.delay = delay
        self.alternatives = alternatives
        self.contributors = set()
        self.authorized = authorized

    def _retryable(self, exc):
        return exc.code in RETRYABLE_FILE_ERRORS and (self.authorized is None or self.authorized())

    async def _find_alternatives(self):
        if self.alternatives is None:
            return []
        find = self.alternatives
        self.alternatives = None
        peers = await find()
        self.peers.extend(peers)
        return peers

    async def chunk(self, request):
        if request["offset"] == 0:
            self.contributors.clear()
        if not self.peers:
            await self._find_alternatives()
        if len(self.peers) == 1 and self.alternatives is None:
            peer = self.peers[0]
            data = await self.read(peer, request)
            self.contributors.add(peer)
            return data
        waiting = deque(self.peers)
        active = {}
        parallel = 1
        try:
            while waiting or active or self.alternatives is not None:
                if not waiting and not active:
                    waiting.extend(await self._find_alternatives())
                    if not waiting:
                        break
                while waiting and len(active) < parallel and not any(task.done() for task in active):
                    peer = waiting.popleft()
                    active[asyncio.create_task(self.read(peer, request))] = peer
                timeout = self.delay if parallel == 1 and (waiting or self.alternatives is not None) else None
                done, _ = await asyncio.wait(active, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    # Retain the first read. A second copy can service the same offset.
                    if not waiting:
                        waiting.extend(await self._find_alternatives())
                    parallel = 2
                    continue
                for task in list(active):
                    if task not in done:
                        continue
                    peer = active.pop(task)
                    try:
                        data = task.result()
                    except ResearchError as exc:
                        if not self._retryable(exc):
                            raise
                        self.peers.remove(peer)
                        continue
                    self.peers.remove(peer)
                    self.peers.insert(0, peer)
                    self.contributors.add(peer)
                    return data
        finally:
            for task in active:
                task.cancel()
            if active:
                await await_owned(asyncio.gather(*active, return_exceptions=True))
        raise ResearchError("content_not_ready", "No selected member delivered this attachment chunk")

    async def restore(self, download):
        if self.peers or self.alternatives is not None:
            try:
                return await download(read_chunk=self.chunk)
            except ResearchError as exc:
                if not self._retryable(exc):
                    raise
                if exc.code == "checkpoint_checksum":
                    # A mixed file's digest does not identify the bad contributor.
                    # Retry the remaining copies individually after the prefix was removed.
                    await self._find_alternatives()
                    for peer in self.peers:
                        if self.contributors == {peer}:
                            continue
                        try:
                            return await download(read_chunk=partial(self.read,peer))
                        except ResearchError as other:
                            if not self._retryable(other):
                                raise
        raise ResearchError("content_not_ready", "A verified copy of the existing attachment is not available yet")
