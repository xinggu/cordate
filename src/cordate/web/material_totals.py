"""Local, transactionally maintained counts for workbench material views."""
from collections import Counter
from contextlib import closing
from .read_tasks import cancellable_sql
import sqlite3


BATCH_SIZE = 512
_ADD = """INSERT INTO workbench_material_totals(material,state,status,records,nodes) {}
    ON CONFLICT(material,state,status) DO UPDATE SET
    records=records+excluded.records,nodes=nodes+excluded.nodes;"""


def _parts(row):
    return (f"json_extract({row}.body,'$.record_state')",
            f"coalesce(json_extract({row}.body,'$.status'),'')",
            f"json_extract({row}.body,'$.record_type') IS 'node'")


def _eligible(row):
    state, _, _ = _parts(row)
    return f"{row}.owner='shared' AND {state} IN ('active','proposal')"


def _covered(row):
    # IDs above the initial watermark are maintained immediately. The rest
    # become eligible as each batch scans up to its inclusive cursor.
    return f"""{_eligible(row)} AND EXISTS (
        SELECT 1 FROM workbench_material_total_build b WHERE b.material={row}.material
          AND (b.ready OR {row}.id>b.through_id OR {row}.id<=b.after_id))"""


def _create(db):
    db.execute("""CREATE TABLE workbench_material_total_build(
        material TEXT PRIMARY KEY, through_id TEXT, after_id TEXT, ready INTEGER NOT NULL) WITHOUT ROWID""")
    # Leave status affinity unchanged from the count query on the raw records.
    db.execute("""CREATE TABLE workbench_material_totals(
        material TEXT, state TEXT, status NOT NULL, records INTEGER NOT NULL,
        nodes INTEGER NOT NULL, PRIMARY KEY(material,state,status)) WITHOUT ROWID""")
    old_state, old_status, old_node = _parts("OLD")
    new_state, new_status, new_node = _parts("NEW")
    insert = _ADD.format(f"SELECT NEW.material,{new_state},{new_status},1,{new_node} WHERE {_covered('NEW')}")
    old_key = f"material=OLD.material AND state={old_state} AND status={old_status}"
    remove = f"""UPDATE workbench_material_totals SET records=records-1,nodes=nodes-({old_node})
        WHERE {old_key} AND {_covered('OLD')};
        DELETE FROM workbench_material_totals WHERE {old_key} AND records=0;"""
    changed = f"""(({_eligible('OLD')}) OR ({_eligible('NEW')})) AND (
        (OLD.material, OLD.owner, OLD.id, {old_state}, {old_status}, ({old_node}))
        IS NOT (NEW.material, NEW.owner, NEW.id, {new_state}, {new_status}, ({new_node})))"""
    for event, guard, sql in (("INSERT", _eligible("NEW"), insert),
                              ("DELETE", _eligible("OLD"), remove),
                              ("UPDATE", changed, remove + insert)):
        db.execute(f"""CREATE TRIGGER workbench_material_totals_{event} AFTER {event} ON records
            WHEN {guard} BEGIN {sql} END""")


def _initialized(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='workbench_material_total_build'").fetchone() is not None


def _build_batch(db, material):
    if not _initialized(db):
        _create(db)
    marker = db.execute("SELECT through_id,after_id,ready FROM workbench_material_total_build WHERE material=?",
                        (material,)).fetchone()
    if marker is None:
        last = db.execute("SELECT max(id) FROM records WHERE material=? AND owner='shared'", (material,)).fetchone()[0]
        db.execute("INSERT INTO workbench_material_total_build VALUES(?,?,NULL,?)", (material, last, last is None))
        if last is None:
            return True
        marker = (last, None, False)
    through, after, ready = marker
    if ready:
        return True
    state, status, node = _parts("records")
    lower = " AND id>?" if after is not None else ""
    bounds = (through,) if after is None else (through, after)
    rows = db.execute(f"""SELECT id,{state},{status},{node} FROM records
        WHERE material=? AND owner='shared' AND id<=?{lower} ORDER BY id LIMIT ?""",
        (material, *bounds, BATCH_SIZE)).fetchall()
    records, nodes = Counter(), Counter()
    for _, state, status, node in rows:
        if state in ("active", "proposal"):
            records[state, status] += 1
            nodes[state, status] += node
    db.executemany(_ADD.format("VALUES(?,?,?,?,?)"),
                   ((material, *key, count, nodes[key]) for key, count in records.items()))
    ready = len(rows) < BATCH_SIZE or rows[-1][0] == through
    db.execute("UPDATE workbench_material_total_build SET after_id=?,ready=? WHERE material=?",
               (rows[-1][0] if rows else after, ready, material))
    return ready


def prepare(store, materials):
    if not materials:
        return
    with store.lock:
        if _initialized(store.db):
            materials = [name for name in materials if not store.db.execute(
                "SELECT ready FROM workbench_material_total_build WHERE material=? AND ready", (name,)).fetchone()]
        if not materials:
            return
        if store.db.in_transaction:
            with cancellable_sql(store.db):
                for material in materials:
                    while not _build_batch(store.db, material):
                        pass
            return
    with closing(sqlite3.connect(store.path.resolve().as_uri() + "?mode=rw", uri=True)) as db:
        for material in materials:
            while True:
                with db, cancellable_sql(db):
                    db.execute("BEGIN IMMEDIATE")
                    if _build_batch(db, material):
                        break


def counts(db, material, state):
    return dict(db.execute("SELECT status,records FROM workbench_material_totals WHERE material=? AND state=?",
                           (material, state)))


def nodes(db, material):
    return db.execute("SELECT coalesce(sum(nodes),0) FROM workbench_material_totals WHERE material=? AND state='active'",
                      (material,)).fetchone()[0]
