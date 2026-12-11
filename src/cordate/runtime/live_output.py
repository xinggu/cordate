"""Bounded, node-local memory for public output from non-resumable executions."""

from bisect import bisect_right
from collections import OrderedDict
from dataclasses import dataclass, field
from uuid import uuid4


BLOCK = 4096
PAGE_BLOCKS = 64


@dataclass
class _Text:
    blocks: list[str] = field(default_factory=list)
    revisions: list[int] = field(default_factory=list)
    size: int = 0
    changed: int = 0
    replaced: int = 0
    clipped: bool = False

    def matches(self, text):
        if self.clipped or self.size != len(text):
            return False
        return all(text.startswith(block, index*BLOCK) for index, block in enumerate(self.blocks))

    def append(self, text, revision):
        self.size += len(text)
        self.changed = revision
        if self.blocks and len(self.blocks[-1]) < BLOCK:
            n = BLOCK - len(self.blocks[-1])
            self.blocks[-1] += text[:n]
            self.revisions[-1] = revision
            text = text[n:]
        for start in range(0, len(text), BLOCK):
            self.blocks.append(text[start:start+BLOCK])
            self.revisions.append(revision)


@dataclass
class _Run:
    instance: str
    partial: bool
    token: str = field(default_factory=lambda: uuid4().hex)
    items: dict[str, _Text] = field(default_factory=dict)
    size: int = 0
    revision: int = 0
    reset: int = 0
    final: bool = False


class LiveOutputs:
    def __init__(self, *, max_chars=16*1024*1024, max_runs=32, max_items=256):
        self.max_chars, self.max_runs, self.max_items = max_chars, max_runs, max_items
        self.runs = OrderedDict()
        self.starts = OrderedDict()
        self.size = 0

    def _run(self, instance, execution):
        run = self.runs.get(execution)
        if run is None:
            run = self.runs[execution] = _Run(instance, self.starts.pop(execution, None) != instance)
        self.runs.move_to_end(execution)
        while len(self.runs) > self.max_runs:
            self.size -= self.runs.popitem(last=False)[1].size
        return run

    def started(self, instance, execution):
        # A silent worker must not evict another execution's actual public text.
        if execution in self.runs:
            return
        self.starts[execution] = instance
        self.starts.move_to_end(execution)
        if len(self.starts) > self.max_runs * 8:
            self.starts.popitem(last=False)

    def write(self, instance, execution, key, text, *, append=False, final=False):
        if not isinstance(text, str) or (not text and (append or execution not in self.runs or key not in self.runs[execution].items)):
            return
        run = self._run(instance, execution)
        if run.final and not final:
            return
        if final and len(run.items) == 1:
            key = next(iter(run.items))
        existing = run.items.get(key)
        if not append and existing and existing.matches(text) and (not final or len(run.items) == 1):
            if final:
                run.partial, run.final = False, True
            return
        old_size = run.size
        run.revision += 1
        rev = run.revision
        if final:
            run.items.clear()
            run.partial, run.final, run.size, run.reset = False, True, 0, rev
        item = run.items.get(key)
        if item is None or not append or len(text) >= self.max_chars:
            run.size -= item.size if item else 0
            clipped = len(text) > self.max_chars or bool(append and item and item.size and len(text) == self.max_chars)
            item = run.items[key] = _Text(replaced=rev, clipped=clipped)
            text = text[-self.max_chars:]
        if item.size + len(text) > self.max_chars:
            # Drop whole blocks in batches to avoid shifting a long answer per token.
            excess = max(item.size + len(text) - self.max_chars, self.max_chars // 8)
            count = min(len(item.blocks), (excess + BLOCK - 1) // BLOCK)
            removed = sum(map(len, item.blocks[:count]))
            del item.blocks[:count]
            del item.revisions[:count]
            run.size -= removed
            item.size -= removed
            item.replaced, item.clipped = rev, True
        item.append(text, rev)
        run.size += len(text)
        while run.size > self.max_chars or len(run.items) > self.max_items:
            oldest = next(k for k in run.items if k != key)
            run.size -= run.items.pop(oldest).size
            run.partial, run.reset = True, rev
        self.size += run.size - old_size
        while self.size > self.max_chars:
            self.size -= self.runs.popitem(last=False)[1].size

    def page(self, instance, execution, cursor=None, *, paged=False):
        if not execution:
            execution = next((eid for eid in reversed(self.runs)
                              if self.runs[eid].instance == instance and self.runs[eid].items), None)
        run = self.runs.get(execution)
        if execution and run is None and self.starts.get(execution) == instance:
            empty = {"execution":execution, "cursor":None, "reset":True, "partial":False, "final":False, "items":[]}
            return {**empty,"more":False} if paged else empty
        if run is None or run.instance != instance:
            return None
        result = {"execution":execution, "partial":run.partial or any(i.clipped for i in run.items.values()),
                  "final":run.final}
        if paged:
            return {**result, **self._paged(run, cursor)}
        token, _, count = (cursor or "").partition(":")
        since = int(count) if token == run.token and count.isascii() and count.isdigit() and len(count) <= 20 else -1
        reset = not run.reset <= since <= run.revision
        items = []
        for key, item in run.items.items():
            if not reset and item.changed <= since:
                continue
            start = 0 if reset or item.replaced > since else bisect_right(item.revisions, since)
            items.append({"id":key, "from":start, "blocks":item.blocks[start:]})
        return {**result, "cursor":f"{run.token}:{run.revision}", "reset":reset, "items":items}

    @staticmethod
    def _paged(run, cursor):
        # A pass acknowledges only the revision that started it. Appends can
        # revise the last block, and replacements can invalidate a prefix. Both
        # are picked up by the next pass without keeping an old text snapshot.
        since, target, index, offset = -1, run.revision, 0, 0
        continuing = False
        parts = (cursor or "").split(":")
        if parts[0] == run.token:
            numbers = parts[1:]
            if (len(numbers) in (1, 4) and
                    all(value == "-1" or value.isascii() and value.isdigit() and len(value) <= 20
                        for value in numbers)):
                if len(numbers) == 1:
                    base = int(numbers[0])
                    if run.reset <= base <= target:
                        since = base
                else:
                    base, through, item_index, block_offset = map(int, numbers)
                    if ((base == -1 or run.reset <= base) and base < through and
                            run.reset <= through <= target and 0 <= item_index < len(run.items) and block_offset >= 0):
                        since, target, index, offset = base, through, item_index, block_offset
                        continuing = True
        remaining = PAGE_BLOCKS
        items = []
        result = {"reset":since < 0 and not continuing, "items":items}
        for i, (key, item) in enumerate(run.items.items()):
            if i < index or item.changed <= since or item.replaced > target:
                continue
            start = 0 if item.replaced > since else bisect_right(item.revisions, since)
            if continuing and i == index:
                start = max(start, offset)
            end = bisect_right(item.revisions, target)
            if not item.blocks:
                items.append({"id":key, "position":i, "from":0, "blocks":[]})
                continue
            if start >= end:
                continue
            stop = min(end, start + remaining)
            if stop > start:
                items.append({"id":key, "position":i, "from":start, "blocks":item.blocks[start:stop]})
            if stop < end:
                return {**result, "cursor":f"{run.token}:{since}:{target}:{i}:{stop}", "more":True}
            remaining -= stop - start
        return {**result, "cursor":f"{run.token}:{target}", "more":target < run.revision}

    def clear(self):
        self.runs.clear()
        self.starts.clear()
        self.size = 0
