"""Build durable query cursors without holding the node's write transaction."""

import asyncio
import copy
import operator
import threading
import time
from datetime import datetime, timezone

from cordate.errors import ResearchError
from cordate.config.schema import json_value_key
from cordate.util import canonical_json, digest, get_path
from . import messages


_ABSENT = object()
_ORDER = {"lt":operator.lt, "lte":operator.le, "gt":operator.gt, "gte":operator.ge}


def _ordered(left, right, compare):
    if isinstance(left, (list,tuple)) and isinstance(right, (list,tuple)):
        for a,b in zip(left,right):
            if json_value_key(a) != json_value_key(b):
                return _ordered(a,b,compare)
        return compare(len(left),len(right))
    if type(left) in (int,float) and type(right) in (int,float):
        return compare(left,right)
    if type(left) is type(right) and isinstance(left,(str,bool)):
        return compare(left,right)
    return False


def _condition(op, operand, as_of):
    if op == "within_days":
        if type(operand) is not int or operand <= 0:
            raise ResearchError("invalid_query", "within_days 需要正整数")
        def recent(value):
            if not isinstance(value,str):
                return False
            try:
                instant = datetime.fromisoformat(value)
                return instant.tzinfo is not None and 0 <= (as_of - instant).total_seconds() / 86400 <= operand
            except (ValueError,OverflowError):
                return False
        return recent
    if op == "exists":
        if type(operand) is not bool:
            raise ResearchError("invalid_query", "exists requires a boolean")
        return lambda value: (value is not _ABSENT) == operand
    if op in ("eq","ne"):
        expected = json_value_key(operand)
        compare = operator.eq if op == "eq" else operator.ne
        return lambda value: value is not _ABSENT and compare(json_value_key(value), expected)
    if op == "in":
        if isinstance(operand,(list,tuple)):
            choices = {json_value_key(item) for item in operand}
            return lambda value: value is not _ABSENT and json_value_key(value) in choices
        if isinstance(operand,(str,dict)):
            return lambda value: isinstance(value,str) and value in operand
        raise ResearchError("invalid_query", "in requires an array, a string or an object")
    if op == "contains":
        expected = json_value_key(operand)
        def contains(value):
            if isinstance(value,(list,tuple)):
                return any(json_value_key(item) == expected for item in value)
            return isinstance(value,(str,dict)) and isinstance(operand,str) and operand in value
        return contains
    if op in _ORDER:
        compare = _ORDER[op]
        return lambda value: _ordered(value,operand,compare)
    raise ResearchError("invalid_query", "Unsupported query operator")


class RecordFilter:
    """Compile a public read query once. Historical state rules are evaluated separately."""

    def __init__(self, where, *, as_of=None):
        as_of = as_of or datetime.now(timezone.utc)
        self.tests = []
        self.record_ids = None
        self.include_proposals = False
        for path,wanted in where.items():
            operators = wanted if isinstance(wanted,dict) else {"eq":wanted}
            if not operators:
                raise ResearchError("invalid_query", "Empty operator map; use eq to match an empty object")
            self.tests.append((path, [_condition(op,rhs,as_of) for op,rhs in operators.items()]))
            for op,rhs in operators.items():
                if op == "eq":
                    candidates = (rhs,)
                elif op == "in" and isinstance(rhs,(list,tuple,dict)):
                    candidates = rhs
                else:
                    continue
                if path == "record_state" and "proposal" in candidates:
                    self.include_proposals = True
                if path == "id":
                    keys = {k for k in candidates if isinstance(k,str)}
                    self.record_ids = keys if self.record_ids is None else self.record_ids & keys

    def matches(self, readable):
        for path,tests in self.tests:
            value = get_path(readable,path,_ABSENT)
            if not all(test(value) for test in tests):
                return False
        return True


class QueryWork:
    def __init__(self, service, args, principal):
        self.service, self.args, self.principal = service, copy.deepcopy(args), principal
        self.binding = copy.copy(service)
        self.stopped = threading.Event()
        self.snapshot = self.marker = self.next_cursor = None
        self.batch, self.batch_bytes = [], 0
        self.renew_after = 0

    def check(self):
        if self.stopped.is_set():
            raise ResearchError("query_cancelled", "Query was cancelled")
        if self.marker and time.monotonic() >= self.renew_after:
            with self.service.store.transaction():
                self.renew()

    def renew(self):
        store = self.service.store
        meta = store.get_local("query_cursors", self.marker)
        if not meta or not meta.get("building") or store.cursor_clock.expired(meta):
            raise ResearchError("cursor_expired", "Query preparation expired; issue a new query")
        store.put_local("query_cursors", self.marker, {**meta, **store.cursor_clock.lease(self.service._query_ttl)})
        self.renew_after = time.monotonic() + min(60, self.service._query_ttl / 2)

    def pin(self, snapshot, ordinal, material, owner, record, meta, *, body=None):
        store = self.service.store
        if self.snapshot is None:
            self.snapshot = snapshot
            self.marker = "cursor_" + digest([snapshot, meta["offset"]])[:32]
            with store.transaction():
                store.ensure_query_versions()
                store.put_local("query_cursors", self.marker, {**meta, **store.cursor_clock.lease(self.service._query_ttl)})
                self.renew_after = time.monotonic() + min(60, self.service._query_ttl / 2)
        revision = record["_revision"]
        if revision == 0:
            body = canonical_json(record)
        elif body is None:
            body = canonical_json({key:value for key,value in record.items() if key != "_revision"})
        size = len(body.encode())
        if self.batch and self.batch_bytes + size > 256 * 1024:
            self.flush()
        self.batch.append((ordinal,material,owner,record["id"],revision,body))
        self.batch_bytes += size
        if len(self.batch) >= 64 or self.batch_bytes >= 256 * 1024:
            self.flush()

    def flush(self):
        if not self.batch:
            return
        self.check()
        with self.service.store.transaction():
            if not self.service.store.get_local("query_cursors", self.marker):
                raise ResearchError("cursor_expired", "Query preparation was discarded")
            self.service.store.pin_query_batch(self.snapshot, self.batch)
        self.batch.clear()
        self.batch_bytes = 0

    def run(self):
        if self.args.get("cursor"):
            self.service.store.schedule_query_cleanup(only_if_present=True)
        return self.read_snapshot(lambda reader, acl: reader._query(self.args, acl, self))

    def read_snapshot(self, select):
        store = self.service.store
        with store.read_snapshot() as view:
            view.db.set_progress_handler(lambda: int(self.stopped.is_set()), 1000)
            reader = copy.copy(self.binding)
            reader.store = view
            acl, stamp = reader._read_authority(self.principal, self.args["material"],
                                                cached=reader.cached_access("state.query", self.args),
                                                snapshot=True)
            return select(reader, acl), stamp

    def finish(self, result, stamp):
        service, store = self.service, self.service.store
        with store.transaction():
            _, current = service._read_authority(self.principal, self.args["material"],
                                                 cached=service.cached_access("state.query", self.args))
            if current != stamp:
                raise ResearchError("invalid_cursor", "Query authorization changed; issue a new query")
            source = self.marker or self.args.get("cursor")
            if source:
                saved = store.get_local("query_cursors", source)
                if not saved or store.cursor_clock.expired(saved):
                    raise ResearchError("cursor_expired", "Query snapshot has expired; issue a new query")
            if self.next_cursor:
                token, meta = self.next_cursor
                if self.snapshot is not None:
                    store.put_local("query_cursors", token, {**meta, **store.cursor_clock.lease(service._query_ttl)})
                else:
                    store.put_if_absent("query_cursors", token, meta)
        if self.snapshot is not None:
            store.schedule_query_cleanup()
        return result

    def discard(self):
        if self.snapshot is None:
            return
        store = self.service.store
        while True:
            with store.transaction():
                store.db.execute("DELETE FROM query_rows WHERE rowid IN (SELECT rowid FROM query_rows WHERE snapshot=? LIMIT 128)", (self.snapshot,))
                if not store.db.execute("SELECT 1 FROM query_rows WHERE snapshot=? LIMIT 1", (self.snapshot,)).fetchone():
                    store.delete_local("query_cursors", self.marker)
                    return
            time.sleep(.001)


class RoundMessages(QueryWork):
    def run(self):
        return self.read_snapshot(self.select)

    def select(self, reader, acl):
        material = messages.MATERIAL
        acl.check_query_paths(material, messages.ROUTING)
        owner = acl.owner(material)
        local = messages.is_local_mailbox(reader.config.states[material])
        inbox = {}
        for record in reader.store.undelivered_messages(owner, reader.config.node_id, self.principal.instance_id):
            self.check()
            try:
                visible = acl.read(material, record)
            except ResearchError as exc:
                if exc.code in {"permission_denied", "not_found_or_not_visible", "read_denied"}:
                    continue
                raise
            content = visible.get("domain", {}).get("content")
            if isinstance(content, str):
                # Receipt IDs remain available even if the role may only see the text.
                message = {k: visible[k] for k in ("id", "created_at") if k in visible}
                if local:
                    message["sender_type"] = "agent"
                    author = visible.get("author", {})
                    for key, name in (("role_id", "sender_role"), ("id", "sender_instance")):
                        if key in author:
                            message[name] = author[key]
                inbox[record["id"]] = {**message, "content":content}
        return inbox


async def drain(task):
    result = asyncio.gather(task, return_exceptions=True)
    while not result.done():
        try:
            await asyncio.shield(result)
        except asyncio.CancelledError:
            continue


async def _read(service, args, principal, work_type):
    if service._closing:
        raise ResearchError("state_not_ready", "State service is closing")
    parent = asyncio.current_task()
    service._query_jobs.add(parent)
    try:
        async with service._query_slots:
            work = work_type(service, args, principal)
            worker = asyncio.create_task(asyncio.to_thread(work.run))
            try:
                try:
                    result, stamp = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    work.stopped.set()
                    await drain(worker)
                    raise
                return work.finish(result, stamp)
            except BaseException:
                if work.snapshot is not None:
                    cleanup = asyncio.create_task(asyncio.to_thread(work.discard))
                    await drain(cleanup)
                    cleanup.result()
                raise
    finally:
        service._query_jobs.discard(parent)


async def query(service, args, principal):
    return await _read(service, args, principal, QueryWork)


async def next_round_messages(service, principal):
    return await _read(service, {"material":"user_messages"}, principal, RoundMessages)
