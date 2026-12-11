"""Detached working sets for the growing collections in replicated project control."""

from collections.abc import MutableMapping
import json
from heapq import merge

from ..util import canonical_json

COLLECTIONS = ("claims", "slots", "executions", "trigger_events", "trigger_sources")


class ControlItems(MutableMapping):
    """Only touched entries enter prospective effects. Mutating nested fields is supported."""

    def __init__(self, store, name, inline):
        self.store = store
        self.prefix = "control/" + name + "/"
        self.inline = inline
        self.values_read = {}
        self.original = {}
        self.deleted = set()

    def __contains__(self, key):
        if not isinstance(key, str) or key in self.deleted:
            return False
        if key in self.inline or key in self.values_read:
            return True
        return (
            self.store.db.execute(
                "SELECT 1 FROM shared WHERE key=?", (self.prefix + key,)
            ).fetchone()
            is not None
        )

    def __getitem__(self, key):
        if not isinstance(key, str) or key in self.deleted:
            raise KeyError(key)
        if key not in self.values_read:
            if key in self.inline:
                value = self.inline[key]
            else:
                row = self.store.db.execute(
                    "SELECT value FROM shared WHERE key=?", (self.prefix + key,)
                ).fetchone()
                if row is None:
                    raise KeyError(key)
                self.original[key] = row[0]
                value = json.loads(row[0])
            self.values_read[key] = value
        return self.values_read[key]

    def __setitem__(self, key, value):
        self.deleted.discard(key)
        self.values_read[key] = value

    def lookup_batch(self, keys, *, read_values=False):
        """Look up one bounded group while respecting this working set's edits."""
        keys = set(keys).difference(self.deleted)
        present = {key for key in keys if key in self.inline or key in self.values_read}
        missing = sorted(keys - present)
        if not missing:
            return present
        columns = "key,value" if read_values else "key"
        marks = ",".join("?" for _ in missing)
        rows = self.store.db.execute(f"SELECT {columns} FROM shared WHERE key IN ({marks})",
                                     tuple(self.prefix + key for key in missing))
        for row in rows:
            key = row[0][len(self.prefix):]
            present.add(key)
            if read_values:
                self.original[key] = row[1]
                self.values_read[key] = json.loads(row[1])
        return present

    def __delitem__(self, key):
        self[key]
        self.deleted.add(key)
        self.values_read.pop(key, None)

    def __iter__(self):
        seen = set(self.values_read) | set(self.inline)
        yield from sorted(seen - self.deleted)
        for row in self.store.db.execute(
            "SELECT key FROM shared WHERE key GLOB ? ORDER BY key", (self.prefix + "*",)
        ):
            key = row[0][len(self.prefix) :]
            if key not in seen and key not in self.deleted:
                yield key

    def __len__(self):
        return sum(1 for _ in self)

    def snapshot(self):
        rows = {
            k[len(self.prefix) :]: json.loads(v)
            for k, v in self.store.db.execute(
                "SELECT key,value FROM shared WHERE key GLOB ?", (self.prefix + "*",)
            )
        }
        rows.update(self.inline)
        rows.update(self.values_read)
        for key in self.deleted:
            rows.pop(key, None)
        return rows

    def _queued(self, role):
        after_time, after_key = "", ""
        while True:
            with self.store.lock:
                page = self.store.db.execute("""
                    SELECT o.source_time,o.event_key,s.value FROM open_trigger_roles o INDEXED BY open_trigger_queue
                    JOIN shared s ON s.key=o.event_key
                    WHERE o.role=? AND o.source_time IS NOT NULL AND (o.source_time,o.event_key)>(?,?)
                    ORDER BY o.source_time,o.event_key LIMIT 32""", (role, after_time, after_key)).fetchall()
            for created, key, value in page:
                yield created, key[len(self.prefix):], json.loads(value)
            if len(page) < 32:
                break
            after_time, after_key = page[-1][:2]

    def pending_events(self, role):
        queued = self._queued(role)
        if self.inline:
            # Previously certified inline events retain their source ordering before conversion.
            inline = []
            for event in self.inline.values():
                complete = event.get("closed", {}).keys() | event.get("results", {}).keys()
                if not any(f"{role}:{i}" not in complete for i in range(event["roles"].get(role, 0))):
                    continue
                ref = event["source"]
                record = self.store.get_record(ref["material"], ref["id"])
                if record and record.get("record_state") == event["source_state"]:
                    inline.append((record.get("created_at",""),event["id"],event))
            queued = merge(sorted(inline,key=lambda row:row[:2]),queued,key=lambda row:row[:2])
        for _, _, event in queued:
            yield event

    def changes(self, shared, removed):
        # A previously certified inline collection is normalized in the first new control commit.
        for key, value in (self.inline | self.values_read).items():
            previous = self.original.get(key)
            if key not in self.deleted and (previous is None or canonical_json(value) != previous):
                shared[self.prefix + key] = value
        removed.extend(self.prefix + key for key in sorted(self.deleted))


def instance_claims(claims, instance):
    if isinstance(claims, ControlItems) and not claims.inline:
        keys = claims.store.db.execute(
            "SELECT substr(key, ?) FROM shared WHERE key GLOB 'control/claims/*' "
            "AND json_extract(value,'$.instance_id')=?",
            (len(claims.prefix) + 1, instance),
        )
        return [key for (key,) in keys if key not in claims.deleted]
    return [k for k, c in claims.items() if c["instance_id"] == instance]


def role_slot_count(slots, role):
    if isinstance(slots, ControlItems) and not slots.inline:
        return slots.store.db.execute(
            "SELECT count(*) FROM shared WHERE key GLOB 'control/slots/*' "
            "AND json_extract(value,'$.role_id')=?",
            (role,),
        ).fetchone()[0]
    return sum(slot["role_id"] == role for slot in slots.values())


def lease_resources(control, expired):
    """Read a fresh committed control view after the arbiter rechecks these leases."""
    executions, slots = control["executions"], control["slots"]
    db = executions.store.db
    # One bound list also handles more expired members than SQLite's variable limit.
    owners = json.dumps(list(expired))
    execution_keys = db.execute("""
        SELECT substr(key,?),json_extract(value,'$.execution_id') FROM shared INDEXED BY control_unfenced_node
        WHERE key GLOB 'control/executions/*' AND coalesce(json_extract(value,'$.finished'),0)=0
          AND coalesce(json_extract(value,'$.fenced'),0)=0
          AND json_extract(value,'$.node_id') IN (SELECT value FROM json_each(?))""",
        (len(executions.prefix) + 1, owners))
    slot_rows = db.execute("""
        SELECT substr(key,?) FROM shared INDEXED BY control_slot_node
        WHERE key GLOB 'control/slots/*'
          AND json_extract(value,'$.node_id') IN (SELECT value FROM json_each(?))""",
        (len(slots.prefix) + 1, owners))
    # An older control header can override individual normalized keys.
    ids = [eid for key, eid in execution_keys if key not in executions.inline]
    ids.extend(ex["execution_id"] for ex in executions.inline.values()
               if ex["node_id"] in expired and not ex["finished"] and not ex.get("fenced"))
    instances = [iid for (iid,) in slot_rows if iid not in slots.inline]
    instances.extend(iid for iid, slot in slots.inline.items() if slot["node_id"] in expired)
    return sorted(ids), sorted(instances)


def lease_owners(control):
    """Project the nodes with committed, unfenced grants or held slots."""
    executions, slots = control["executions"], control["slots"]
    db = executions.store.db
    owners = set()
    for items, predicate, index in (
        (executions, "key GLOB 'control/executions/*' AND coalesce(json_extract(value,'$.finished'),0)=0 "
                     "AND coalesce(json_extract(value,'$.fenced'),0)=0", "control_unfenced_node"),
        (slots, "key GLOB 'control/slots/*'", "control_slot_node"),
    ):
        if items.inline:
            rows = db.execute(f"""SELECT substr(key,?),json_extract(value,'$.node_id')
                FROM shared INDEXED BY {index} WHERE {predicate}""", (len(items.prefix) + 1,))
            owners.update(node for key, node in rows if key not in items.inline)
        else:
            rows = db.execute(f"""SELECT DISTINCT json_extract(value,'$.node_id')
                FROM shared INDEXED BY {index} WHERE {predicate}""")
            owners.update(node for (node,) in rows)
    owners.update(ex["node_id"] for ex in executions.inline.values() if not ex["finished"] and not ex.get("fenced"))
    owners.update(slot["node_id"] for slot in slots.inline.values())
    return owners


def has_unfinished_execution(executions, *, node_id=None, require_unfenced=False):
    """Test the confirmed grants relevant to a departure or configuration change."""
    if isinstance(executions, ControlItems) and not executions.inline:
        index = "control_unfenced_node" if require_unfenced else "control_active_node"
        sql = f"""SELECT 1 FROM shared INDEXED BY {index}
            WHERE key GLOB 'control/executions/*' AND coalesce(json_extract(value,'$.finished'),0)=0"""
        if require_unfenced:
            sql += " AND coalesce(json_extract(value,'$.fenced'),0)=0"
        parameters = ()
        if node_id is not None:
            sql += " AND json_extract(value,'$.node_id')=?"
            parameters = (node_id,)
        return executions.store.db.execute(sql + " LIMIT 1",parameters).fetchone() is not None
    return any(not row["finished"] and (node_id is None or row["node_id"] == node_id)
               and (not require_unfenced or not row.get("fenced")) for row in executions.values())


def execution_rows(executions, *, active=False, instance=None, task=None):
    """Use indexes for admission, lease and accounting checks on the confirmed pre-state."""
    if isinstance(executions, ControlItems) and not executions.inline:
        # Without an instance equality, SQLite otherwise prefers the primary-key range
        # over every historical grant to the small index containing just active grants.
        table = "shared INDEXED BY control_active_instance" if active else "shared"
        sql = f"SELECT value FROM {table} WHERE key GLOB 'control/executions/*'"
        params = []
        if active:
            sql += " AND coalesce(json_extract(value,'$.finished'),0)=0"
        if instance is not None:
            sql += " AND json_extract(value,'$.instance_id')=?"
            params.append(instance)
        if task is not None:
            sql += " AND json_extract(value,'$.task_key')=?"
            params.append(task)
        return (json.loads(row[0]) for row in executions.store.db.execute(sql, params))
    return (
        ex
        for ex in executions.values()
        if (not active or not ex.get("finished"))
        and (instance is None or ex.get("instance_id") == instance)
        and (task is None or ex.get("task_key") == task)
    )


def control_changes(control, itemized):
    if not itemized:
        return {"control": control}, []
    shared = {"control": {**control, **{name: {} for name in COLLECTIONS}}}
    removed = []
    for name in COLLECTIONS:
        control[name].changes(shared, removed)
    return shared, removed
