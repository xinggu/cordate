"""Bounded live observations, deliberately not a permanent model-history log."""

from __future__ import annotations
import asyncio
from collections import deque
from itertools import chain
from typing import Any
from .util import canonical_json, utc_now


_MAX_EVENT_BYTES = 32 * 1024
_MAX_RETAINED_BYTES = 1024 * 1024
_TRUNCATION_BYTES = len(',"truncated":true')
_PREVIEW_IDENTIFIERS = ("type", "execution_id", "instance_id", "item", "delta", "status", "reason")


def _json_size(value):
    return len(canonical_json(value).encode("utf-8"))


def _fit_text(text, limit, max_text):
    # Slice first so measuring a field cannot allocate in proportion to an
    # arbitrarily large provider string. Count JSON escapes as well as UTF-8.
    prefix = text[:min(max_text, limit-2)]
    if prefix.isprintable() and '"' not in prefix and '\\' not in prefix:
        encoded = prefix.encode("utf-8")
        if len(encoded) <= limit-2:
            return prefix, len(encoded)+2, prefix != text
        # Stand on a UTF-8 character boundary so the preview stays valid.
        cutoff = limit-2
        while encoded[cutoff] & 0xc0 == 0x80:
            cutoff -= 1
        return encoded[:cutoff].decode("utf-8"), cutoff+2, True
    try:
        size = _json_size(prefix)
    except UnicodeEncodeError:
        prefix = prefix.encode("utf-8", errors="replace").decode("utf-8")
        size = _json_size(prefix)
    if size > limit:
        lo, hi = 0, len(prefix)
        while lo+1 < hi:
            middle = (lo+hi)//2
            if _json_size(prefix[:middle]) <= limit:
                lo = middle
            else:
                hi = middle
        prefix = prefix[:lo]
        size = _json_size(prefix)
    return prefix, size, prefix != text


def _preview(value, limit, max_text, depth=0):
    """Return a JSON-shaped copy, its compact byte length and whether it was clipped."""
    if limit < 2:
        return None, 0, True
    if isinstance(value, str):
        return _fit_text(value, limit, max_text)
    if not isinstance(value, (dict, list, tuple)):
        try:
            size = _json_size(value)
        except (TypeError, ValueError):
            return None, 0, True
        return (value, size, False) if size <= limit else (None, 0, True)
    if depth >= 12:
        return None, 0, True

    mapping = isinstance(value, dict)
    result = {} if mapping else []
    keys = value if mapping else range(len(value))
    if mapping and depth == 0:
        # Normal streaming events put their identity after the large text.
        keys = chain((key for key in _PREVIEW_IDENTIFIERS if key in value),
                     (key for key in value if key not in _PREVIEW_IDENTIFIERS))
    size, clipped = 2, False
    for key in keys:
        overhead = int(bool(result))
        if mapping:
            if not isinstance(key, str) or len(key) > limit-size-overhead-3:
                return result, size, True
            try:
                overhead += _json_size(key) + 1
            except UnicodeEncodeError:
                return result, size, True
        item, item_size, shortened = _preview(value[key], limit-size-overhead, max_text, depth+1)
        if not item_size:
            return result, size, True
        if mapping:
            result[key] = item
        else:
            result.append(item)
        size += overhead + item_size
        clipped |= shortened
    return result, size, clipped


class EventBus:
    def __init__(self, capacity: int = 256, max_text: int = 16000):
        if capacity < 0 or max_text < 0:
            raise ValueError("Event capacity and preview length must be non-negative")
        self.capacity, self.max_text = capacity, max_text
        self._items: deque[tuple[dict, int]] = deque()
        self._bytes = 0
        self._sequence = 0
        self._condition = asyncio.Condition()

    async def emit(self, kind: str, data: dict[str, Any]) -> dict:
        async with self._condition:
            self._sequence += 1
            event = {
                "sequence": self._sequence,
                "time": utc_now(),
                "kind": kind,
                "data": {},
            }
            base = _json_size(event) - 2
            value, data_size, clipped = _preview(data, _MAX_EVENT_BYTES-base-_TRUNCATION_BYTES, self.max_text)
            event["data"] = value if value is not None else {}
            size = base + (data_size or 2)
            if clipped:
                event["data"]["truncated"] = True
                size += _TRUNCATION_BYTES
            if size <= _MAX_EVENT_BYTES:
                self._items.append((event, size))
                self._bytes += size
                while len(self._items) > self.capacity or self._bytes > _MAX_RETAINED_BYTES:
                    _, removed = self._items.popleft()
                    self._bytes -= removed
            else:
                # Keep a contiguous suffix even if an event's own envelope is oversized.
                self._items.clear()
                self._bytes = 0
            self._condition.notify_all()
        return event

    def since(self, sequence: int = 0) -> dict:
        reset = sequence > self._sequence
        items = [event for event, _ in self._items if reset or event["sequence"] > sequence]
        lost = sequence < self._sequence - len(self._items)
        return {"items": items, "cursor": self._sequence, "truncated": reset or lost}

    async def wait(self, sequence: int, timeout: float = 20) -> dict:
        async with self._condition:
            if self._sequence == sequence:
                try:
                    await asyncio.wait_for(self._condition.wait(), timeout)
                except asyncio.TimeoutError:
                    pass
        return self.since(sequence)
