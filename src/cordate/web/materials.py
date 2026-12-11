"""Bounded read models for the workbench's shared-material views."""
from contextlib import closing, contextmanager
import json
import sqlite3

from cordate.util import digest
from . import material_totals
from .read_tasks import cancellable_sql

ACTIVE = "owner='shared' AND json_extract(body,'$.record_state')='active'"
PROPOSAL = "owner='shared' AND json_extract(body,'$.record_state')='proposal'"
NODE = ACTIVE + " AND json_extract(body,'$.record_type')='node'"
PAGE_SIZE = 48
EDGE_LIMIT = 144
STATUS_KEY = "coalesce(json_extract(body,'$.status'),'')"
DATE_KEY = "coalesce(json_extract(body,'$.created_at'),'')"


# Implicit links keep their field name. The active material schema supplies
# direction at read time, including after a configuration change.
def _select_links(source, *, draft=False):
    identity = "r.operation_id," if draft else ""
    return f"""
        SELECT {identity}r.material,r.id,NULL,json_extract(r.body,'$.relation.from.id'),
               json_extract(r.body,'$.relation.to.id'),json_extract(r.body,'$.relation.type')
        FROM {source} r WHERE r.owner='shared' AND json_extract(r.body,'$.record_state')='active'
          AND json_extract(r.body,'$.record_type')='edge'
          AND json_extract(r.body,'$.relation.from.material')=r.material
          AND json_extract(r.body,'$.relation.to.material')=r.material
        UNION ALL
        SELECT {identity}r.material,r.id,f.key,r.id,json_extract(v.value,'$.id'),f.key
        FROM {source} r, json_each(r.body,'$.domain') f,
             json_each(CASE f.type WHEN 'array' THEN f.value WHEN 'object' THEN json_array(json(f.value)) ELSE '[]' END) v
        WHERE r.owner='shared' AND json_extract(r.body,'$.record_state')='active'
          AND json_extract(r.body,'$.record_type')='node'
          AND CASE WHEN v.type='object' THEN json_extract(v.value,'$.material') END=r.material
          AND CASE WHEN v.type='object' THEN json_type(v.value,'$.id') END='text'
    """


def _index_large_collection(store, *, proposals=False, overview_only=False):
    category = "proposals" if proposals else "active"
    filtered = f"workbench_{category}_status_time"
    with store.lock:
        indexes = {r[0] for r in store.db.execute("""SELECT name FROM sqlite_master
            WHERE type='index' AND name IN (?, 'workbench_recent')""", (filtered,))}
        if overview_only:
            if "workbench_recent" in indexes:
                return
        elif filtered in indexes:
            return
        if not store.db.execute("SELECT 1 FROM records LIMIT 1 OFFSET ?", (PAGE_SIZE,)).fetchone():
            return
        visible = PROPOSAL if proposals else ACTIVE
        with store.transaction(), cancellable_sql(store.db):
            if overview_only:
                # Overview keeps its original ascending ID order for tied dates.
                store.db.execute(f"CREATE INDEX IF NOT EXISTS workbench_recent ON records(material,json_extract(body,'$.created_at') DESC,id) WHERE {ACTIVE}")
            else:
                store.db.execute(f"CREATE INDEX IF NOT EXISTS workbench_{category}_time ON records(material,{DATE_KEY} DESC,id DESC) WHERE {visible}")
                store.db.execute(f"CREATE INDEX IF NOT EXISTS {filtered} ON records(material,{STATUS_KEY},{DATE_KEY} DESC,id DESC) WHERE {visible}")
                if not proposals:
                    store.db.execute("DROP INDEX IF EXISTS workbench_overview_status")
            if proposals:
                store.db.execute("DROP INDEX IF EXISTS workbench_proposals_recent")
                store.db.execute("DROP INDEX IF EXISTS workbench_proposals_status")
            else:
                store.db.execute("DROP INDEX IF EXISTS workbench_statuses")


def _graph_ready(db):
    return db.execute("""SELECT 1 FROM sqlite_master WHERE name='workbench_neighbor_src' AND type='index'
        AND NOT EXISTS (SELECT 1 FROM local WHERE namespace='graph_index' AND key='building')""").fetchone() is not None


def _index_link_ends(db):
    for near, far in (("src", "dst"), ("dst", "src")):
        db.execute(f"CREATE INDEX workbench_neighbor_{near} ON workbench_links(material,{near},{far},label,field)")
        db.execute(f"DROP INDEX IF EXISTS workbench_links_{near}")


def _graph_index_batch(db):
    if _graph_ready(db):
        return True
    saved = db.execute("SELECT value FROM local WHERE namespace='graph_index' AND key='building'").fetchone()
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='workbench_links'").fetchone():
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='workbench_neighbor_src'").fetchone():
            _index_link_ends(db)
        if saved is None:
            return True
    else:
        db.execute("CREATE TABLE workbench_links(material TEXT, record_id TEXT, field TEXT, src TEXT, dst TEXT, label TEXT)")
        _index_link_ends(db)
        db.execute("CREATE INDEX workbench_links_record_id ON workbench_links(material,record_id)")
        db.execute(f"CREATE INDEX workbench_nodes ON records(material,id) WHERE {NODE}")
        new = "(SELECT NEW.material material, NEW.id id, NEW.owner owner, NEW.body body)"
        remove = "DELETE FROM workbench_links WHERE OLD.owner='shared' AND material=OLD.material AND record_id=OLD.id;"
        insert = "INSERT INTO workbench_links " + _select_links(new) + ";"
        for event, sql in (("INSERT", insert), ("DELETE", remove), ("UPDATE", remove+insert)):
            db.execute(f"CREATE TRIGGER workbench_graph_{event} AFTER {event} ON records BEGIN {sql} END")
        last = db.execute("SELECT material,owner,id FROM records ORDER BY material DESC,owner DESC,id DESC LIMIT 1").fetchone()
        if last is None:
            return True
        db.execute("INSERT INTO local VALUES('graph_index','building',?)",
                   (json.dumps({"after":None, "through":list(last)}),))
        return False

    marker = json.loads(saved[0])
    lower = " AND (material,owner,id)>(?,?,?)" if marker["after"] else ""
    start = marker["after"] or []
    upper = "(material,owner,id)<=(?,?,?)"
    rows = db.execute(f"SELECT rowid,material,owner,id FROM records WHERE {upper}{lower} "
                      "ORDER BY material,owner,id LIMIT 512", (*marker["through"],*start)).fetchall()
    end = list(rows[-1][1:]) if len(rows) == 512 else marker["through"]
    # Use rowids only within this write transaction. The restart cursor is the logical primary key.
    ids = [row[0] for row in rows if row[2] == "shared"]
    if ids:
        marks = ",".join("?" for _ in ids)
        db.execute(f"""WITH batch AS MATERIALIZED (SELECT r.material,r.owner,r.id,r.body FROM records r
            WHERE r.rowid IN ({marks}) AND NOT EXISTS (
                SELECT 1 FROM workbench_links l WHERE l.material=r.material AND l.record_id=r.id))
            INSERT INTO workbench_links """ + _select_links("batch"), ids)
    if end == marker["through"]:
        db.execute("DELETE FROM local WHERE namespace='graph_index' AND key='building'")
        return True
    marker["after"] = end
    db.execute("UPDATE local SET value=? WHERE namespace='graph_index' AND key='building'",(json.dumps(marker),))
    return False


def prepare_graph_index(store, *, drafts=False):
    """Build and resume the local topology in short transactions, including live writes."""
    ready, batch = (_draft_graph_ready, _draft_graph_batch) if drafts else (_graph_ready, _graph_index_batch)
    with store.lock:
        if ready(store.db):
            return
        if store.db.in_transaction:
            with cancellable_sql(store.db):
                while not batch(store.db):
                    pass
            return
    with closing(sqlite3.connect(store.path.resolve().as_uri()+"?mode=rw", uri=True)) as db:
        while True:
            with db, cancellable_sql(db):
                db.execute("BEGIN IMMEDIATE")
                if batch(db):
                    return


@contextmanager
def _material_view(store):
    with store.lock:
        if store.db.in_transaction:
            with cancellable_sql(store.db):
                yield store.db
            return
    with closing(sqlite3.connect(store.path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        with cancellable_sql(db):
            db.execute("BEGIN")
            yield db


DRAFT_FROM = """FROM main.local l JOIN main.operations o ON o.id=l.key
                WHERE l.namespace='network_outbox' AND o.receipt IS NULL
                  AND json_extract(l.value,'$.type')='append' AND json_extract(l.value,'$.material')=?"""
DRAFTS = """SELECT ? AS material,'shared' AS owner,json_extract(l.value,'$.record.id') AS id,
                   json_extract(l.value,'$.record') AS body """ + DRAFT_FROM
DRAFT_STATUS = "coalesce(json_extract(value,'$.record.status'),'')"
DRAFT_DATE = "coalesce(json_extract(value,'$.record.created_at'),'')"
DRAFT_STATE = "json_extract(value,'$.record.record_state')"
DRAFT_ID = "json_extract(value,'$.record.id')"


def _prepare_draft_pages(store, material):
    """Track the visible queue in the same database transactions as its rows and receipts."""
    with store.transaction(), cancellable_sql(store.db):
        register = "INSERT OR IGNORE INTO workbench_draft_versions(material) VALUES(?)"
        if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='workbench_draft_versions'").fetchone():
            store.db.execute(register, (material,))
            return
        store.db.execute("""CREATE TABLE IF NOT EXISTS workbench_draft_versions(
            material TEXT PRIMARY KEY, generation INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID""")
        queue = "namespace='network_outbox' AND json_extract(value,'$.type')='append'"
        for name, columns in (("time", DRAFT_DATE + " DESC"), ("status_time", DRAFT_STATUS + "," + DRAFT_DATE + " DESC")):
            store.db.execute(f"""CREATE INDEX IF NOT EXISTS workbench_draft_{name} ON local(
                json_extract(value,'$.material'),{DRAFT_STATE},{columns},{DRAFT_ID} DESC) WHERE {queue}""")
        for event, rows in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)), ("UPDATE", ("OLD","NEW"))):
            # Changes to transfer diagnostics leave the rendered draft unchanged.
            changed = " OR ".join(f"{r}.namespace='network_outbox'" for r in rows)
            if event == "UPDATE":
                fields = "'$.type','$.material','$.record'"
                changed = (f"({changed}) AND (OLD.namespace IS NOT NEW.namespace OR OLD.key IS NOT NEW.key OR "
                           f"json_extract(OLD.value,{fields}) IS NOT json_extract(NEW.value,{fields}))")
            materials = " UNION ALL ".join(
                f"SELECT json_extract({r}.value,'$.material') WHERE {r}.namespace='network_outbox' "
                f"AND json_extract({r}.value,'$.type')='append' AND EXISTS "
                f"(SELECT 1 FROM operations WHERE id={r}.key AND receipt IS NULL)" for r in rows)
            store.db.execute(f"""CREATE TRIGGER IF NOT EXISTS workbench_draft_queue_{event} AFTER {event} ON local
                WHEN {changed} BEGIN UPDATE workbench_draft_versions SET generation=generation+1
                WHERE material IN ({materials}); END""")
            # A receipt can arrive before the outbox row is removed. Conversely a
            # row restored before its original operation is registered becomes visible on insert.
            eligible = " OR ".join(f"{r}.receipt IS NULL" for r in rows)
            op_event = event
            if event == "UPDATE":
                op_event = "UPDATE OF id,receipt"
                eligible = "(OLD.receipt IS NULL)<>(NEW.receipt IS NULL) OR OLD.id IS NOT NEW.id"
            keys = " UNION ALL ".join(f"SELECT {r}.id WHERE {r}.receipt IS NULL" for r in rows)
            store.db.execute(f"""CREATE TRIGGER IF NOT EXISTS workbench_draft_operation_{event}
                AFTER {op_event} ON operations WHEN {eligible} BEGIN
                UPDATE workbench_draft_versions SET generation=generation+1 WHERE material IN (SELECT json_extract(value,'$.material')
                FROM local WHERE {queue} AND key IN ({keys})); END""")
        store.db.execute(register, (material,))


def _has_drafts(db, material, schema):
    return schema.get("offline_append") and db.execute(
        "SELECT 1 " + DRAFT_FROM + " LIMIT 1", (material,)).fetchone() is not None


@contextmanager
def _status_view(store, material, schema):
    with _material_view(store) as db:
        overlay = _has_drafts(db, material, schema)
        if not overlay or (db.execute("SELECT 1 FROM sqlite_master WHERE name='workbench_draft_versions'").fetchone()
                           and db.execute("SELECT 1 FROM workbench_draft_versions WHERE material=?", (material,)).fetchone()):
            yield db, overlay
            return
    # Install only when a reader first encounters visible drafts, then read the version
    # and the page from a fresh snapshot that can see the new indexes and triggers.
    _prepare_draft_pages(store, material)
    with _material_view(store) as db:
        yield db, _has_drafts(db, material, schema)


def _draft_graph_ready(db):
    return db.execute("""SELECT 1 FROM sqlite_master WHERE name='workbench_draft_nodes'
        AND NOT EXISTS (SELECT 1 FROM local WHERE namespace='graph_index' AND key='draft_building')""").fetchone() is not None


def _draft_graph_refresh(keys):
    drafts = f"""(SELECT l.key AS operation_id,json_extract(l.value,'$.material') AS material,
        'shared' AS owner,json_extract(l.value,'$.record.id') AS id,json_extract(l.value,'$.record') AS body
        FROM local l JOIN operations o ON o.id=l.key WHERE l.namespace='network_outbox' AND o.receipt IS NULL
        AND json_extract(l.value,'$.type')='append' AND json_type(l.value,'$.material')='text'
        AND l.key IN ({keys}))"""
    return (
        f"DELETE FROM workbench_draft_nodes WHERE operation_id IN ({keys})",
        f"DELETE FROM workbench_draft_links WHERE operation_id IN ({keys})",
        f"INSERT INTO workbench_draft_nodes SELECT operation_id,material,id FROM {drafts} WHERE {NODE}",
        "INSERT INTO workbench_draft_links " + _select_links(drafts, draft=True),
    )


def _draft_graph_batch(db):
    if _draft_graph_ready(db):
        return True
    saved = db.execute("SELECT value FROM local WHERE namespace='graph_index' AND key='draft_building'").fetchone()
    if saved is None:
        db.execute("""CREATE TABLE workbench_draft_nodes(operation_id TEXT PRIMARY KEY,material TEXT,id TEXT)""")
        db.execute("CREATE INDEX workbench_draft_node_id ON workbench_draft_nodes(material,id)")
        db.execute("""CREATE TABLE workbench_draft_links(
            operation_id TEXT,material TEXT,record_id TEXT,field TEXT,src TEXT,dst TEXT,label TEXT)""")
        db.execute("CREATE INDEX workbench_draft_link_operation ON workbench_draft_links(operation_id)")
        for near, far in (("src", "dst"), ("dst", "src")):
            db.execute(f"CREATE INDEX workbench_draft_link_{near} ON workbench_draft_links(material,{near},{far},label,field)")
        db.execute("CREATE TABLE workbench_draft_node_counts(material TEXT PRIMARY KEY, total INTEGER NOT NULL)")
        db.execute("""CREATE TRIGGER workbench_draft_node_added AFTER INSERT ON workbench_draft_nodes BEGIN
            INSERT INTO workbench_draft_node_counts VALUES(NEW.material,1)
            ON CONFLICT(material) DO UPDATE SET total=total+1; END""")
        db.execute("""CREATE TRIGGER workbench_draft_node_removed AFTER DELETE ON workbench_draft_nodes BEGIN
            UPDATE workbench_draft_node_counts SET total=total-1 WHERE material=OLD.material; END""")
        for event, rows in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)), ("UPDATE", ("OLD", "NEW"))):
            keys = " UNION ALL ".join(f"SELECT {r}.key WHERE {r}.namespace='network_outbox'" for r in rows)
            queue = " OR ".join(f"{r}.namespace='network_outbox'" for r in rows)
            if event == "UPDATE":
                fields = "'$.type','$.material','$.record'"
                queue = (f"({queue}) AND (OLD.namespace IS NOT NEW.namespace OR OLD.key IS NOT NEW.key "
                         f"OR json_extract(OLD.value,{fields}) IS NOT json_extract(NEW.value,{fields}))")
            db.execute(f"""CREATE TRIGGER workbench_graph_draft_queue_{event} AFTER {event} ON local
                WHEN {queue} BEGIN {";".join(_draft_graph_refresh(keys))}; END""")
            ids = " UNION ALL ".join(f"SELECT {r}.id WHERE {r}.receipt IS NULL" for r in rows)
            op_event = "UPDATE OF id,receipt" if event == "UPDATE" else event
            pending = " OR ".join(f"{r}.receipt IS NULL" for r in rows)
            if event == "UPDATE":
                pending = "(OLD.receipt IS NULL)<>(NEW.receipt IS NULL) OR OLD.id IS NOT NEW.id"
            db.execute(f"""CREATE TRIGGER workbench_graph_draft_operation_{event} AFTER {op_event} ON operations
                WHEN ({pending}) AND EXISTS (SELECT 1 FROM local WHERE namespace='network_outbox' AND key IN ({ids}))
                BEGIN {";".join(_draft_graph_refresh(ids))}; END""")
        last = db.execute("SELECT key FROM local WHERE namespace='network_outbox' ORDER BY key DESC LIMIT 1").fetchone()
        if last is None:
            return True
        db.execute("INSERT INTO local VALUES('graph_index','draft_building',?)", (json.dumps([last[0], None]),))
        return False

    through, after = json.loads(saved[0])
    lower = "" if after is None else " AND key>?"
    parameters = (through,) if after is None else (through, after)
    keys = [row[0] for row in db.execute("SELECT key FROM local WHERE namespace='network_outbox' AND key<=?"
                                       + lower + " ORDER BY key LIMIT 256", parameters)]
    if keys:
        # The explicit and implicit link projections read the same key range.
        marks = ",".join(f"?{index}" for index in range(1, len(keys) + 1))
        for statement in _draft_graph_refresh(marks):
            db.execute(statement, keys)
    # Reprojecting a key also handles changes made by another writer after bootstrap began.
    if len(keys) < 256 or keys[-1] == through:
        db.execute("DELETE FROM local WHERE namespace='graph_index' AND key='draft_building'")
        return True
    db.execute("UPDATE local SET value=? WHERE namespace='graph_index' AND key='draft_building'",
               (json.dumps([through, keys[-1]]),))
    return False


def _draft_graph_present(db, material):
    return db.execute("""SELECT EXISTS(SELECT 1 FROM workbench_draft_nodes WHERE material=?)
        OR EXISTS(SELECT 1 FROM workbench_draft_links WHERE material=?)""", (material, material)).fetchone()[0]


@contextmanager
def _graph_view(store, material, schema):
    with _material_view(store) as db:
        if not schema.get("offline_append"):
            yield db, False
            return
        if _draft_graph_ready(db):
            yield db, _draft_graph_present(db, material)
            return
        if not _has_drafts(db, material, schema):
            yield db, False
            return
    prepare_graph_index(store, drafts=True)
    with _material_view(store) as db:
        yield db, _draft_graph_present(db, material)


def _graph_reader(db, overlay):
    ctes = [f"confirmed_nodes AS NOT MATERIALIZED (SELECT material,owner,id,body FROM main.records "
            f"INDEXED BY workbench_nodes WHERE {NODE})"]
    nodes = "SELECT * FROM confirmed_nodes"
    if overlay:
        nodes += """ UNION ALL SELECT p.material,'shared',p.id,json_extract(l.value,'$.record')
                     FROM main.workbench_draft_nodes p JOIN main.local l
                       ON l.namespace='network_outbox' AND l.key=p.operation_id"""
    ctes.append("graph_nodes AS NOT MATERIALIZED (" + nodes + ")")
    prefix = "WITH " + ", ".join(ctes) + " "
    return lambda sql, params: db.execute(prefix + sql, params)


def _label(schema):
    fields = [k for k, v in schema.get("domain_fields", {}).items() if v.get("type") == "string"]
    fields.sort(key=lambda k: bool(schema["domain_fields"][k].get("enum")))
    # Configuration supplies identifiers, bound as JSON paths, never as SQL.
    terms = ["NULLIF(json_extract(body,?), '')" for _ in fields[:4]]
    return ("coalesce(" + ",".join([*terms, "id"]) + ")" if terms else "id",
            ['$."domain".' + json.dumps(k, ensure_ascii=False) for k in fields[:4]])


def _status_version(db, view_id, material, paths, status, q, proposals, overlay):
    generation = db.execute("SELECT generation FROM completion_generations WHERE material=?", (material,)).fetchone()[0]
    pending = None
    if overlay:
        pending = db.execute("SELECT generation FROM workbench_draft_versions WHERE material=?", (material,)).fetchone()[0]
    return digest([view_id, material, generation, paths, status, q, proposals, pending])


def _material_counts(db, material, visible, overlay):
    state = "proposal" if visible == PROPOSAL else "active"
    counts = material_totals.counts(db, material, state)
    if overlay:
        for key, count in db.execute(f"SELECT {DRAFT_STATUS},count(*) {DRAFT_FROM} AND {DRAFT_STATE}=? GROUP BY 1",
                                     (material, state)):
            counts[key] = counts.get(key, 0) + count
    return counts


def _status_rows(db, material, title, paths, visible, status, q, before, before_id, overlay):
    columns = (f"id,substr({title},1,180) AS label,json_extract(body,'$.status') AS status,"
               "json_extract(body,'$.created_at') AS created_at,json_extract(body,'$.author') AS author")
    confirmed = f"SELECT id,body,{DATE_KEY} AS date_key,{STATUS_KEY} AS status_key FROM records WHERE material=? AND {visible}"
    sources = [(confirmed, (material,))]
    if overlay:
        state = "proposal" if visible == PROPOSAL else "active"
        drafts = (f"SELECT {DRAFT_ID} AS id,json_extract(l.value,'$.record') AS body,{DRAFT_DATE} AS date_key,"
                  f"{DRAFT_STATUS} AS status_key {DRAFT_FROM} AND {DRAFT_STATE}=?")
        sources.append((drafts, (material,state)))
    filters = ""
    criteria = []
    if status is not None:
        filters += " AND status_key=?"
        criteria.append(status)
    if q:
        filters += f" AND (instr(lower({title}),lower(?)) OR instr(lower(id),lower(?)) OR instr(lower(status_key),lower(?)))"
        criteria.extend([*paths, q, q, q])
    order = " ORDER BY date_key DESC,id DESC LIMIT ?"
    limit = 41
    rows = []
    for source, params in sources:
        select = f"SELECT {columns} FROM ({source}) WHERE 1{filters}"
        values = [*paths, *params, *criteria]
        if before or before_id:
            # Seek on both the date and ID even when an import uses a single timestamp.
            page = list(db.execute(select + " AND date_key=? AND id<? ORDER BY id DESC LIMIT ?",
                                   [*values,before,before_id,limit]))
            if len(page) < limit:
                page.extend(db.execute(select + " AND date_key<?" + order, [*values,before,limit-len(page)]))
            rows.extend(page)
        else:
            rows.extend(db.execute(select + order, [*values,limit]))
    if overlay:
        rows.sort(key=lambda row:(row["created_at"] or "",row["id"]), reverse=True)
    return rows[:limit]


def status_page(store, material, schema, *, status=None, q="", before="", before_id="", proposals=False, version=""):
    # Earlier clients could serialize an undated row's null cursor through URLSearchParams.
    if before_id and before in (None, "null"):
        before = ""
    _index_large_collection(store, proposals=proposals)
    material_totals.prepare(store, (material,))
    store.track_material_generation(material)
    title, paths = _label(schema)
    visible = PROPOSAL if proposals else ACTIVE
    with _status_view(store, material, schema) as (db,overlay):
        current = _status_version(db, store.view_id, material, paths, status, q, proposals, overlay)
        reset = bool(version and version != current)
        if reset:
            before = before_id = ""
        result = {"version":current}
        if reset:
            result["reset"] = True
        # Callers continuing the same version already have its counts.
        if version != current or not (before or before_id):
            counts = _material_counts(db, material, visible, overlay)
            result.update(counts=counts, total=sum(counts.values()))
        rows = _status_rows(db, material, title, paths, visible, status, q, before, before_id, overlay)
    items = [dict(row) for row in rows[:40]]
    for row in items:
        row["author"] = json.loads(row["author"]) if row["author"] else {}
    cursor = {"before":items[-1]["created_at"] or "", "before_id":items[-1]["id"]} if len(rows)>40 else None
    return {**result, "items":items, "cursor":cursor}


def _neighbor_groups(read, source, near, far, where, params, cursor, directions):
    def seek(boundary=None):
        predicate = where if boundary is None else where + " AND " + boundary
        return f"""(SELECT link.rowid FROM {source} AS link WHERE {predicate}
                    ORDER BY link.{far},link.label LIMIT 1)"""

    # Separate label and neighbor seeks let the index jump over repeated edges.
    # A tuple comparison alone can scan the rest of the current neighbor.
    later_label = seek(f"link.{far}=prior.{far} AND link.label>prior.label")
    later_neighbor = seek(f"link.{far}>prior.{far}")
    if cursor is None:
        first, initial = seek(), params
    else:
        same = seek(f"link.{far}=? AND link.label>=?")
        later = seek(f"link.{far}>?")
        first = f"coalesce({same},{later})"
        initial = [*params, *cursor[:2], *params, cursor[0]]
    matches = (f"FROM {source} e WHERE e.material=link.material AND e.{near}=link.{near} "
               f"AND e.{far}=link.{far} AND e.label IS link.label")
    implicit = "0"
    if directions:
        marks = ",".join("?" for _ in directions)
        implicit = f"EXISTS(SELECT 1 {matches} AND e.field IN ({marks}))"
    return read(f"""SELECT * FROM (
        WITH RECURSIVE picked(id,n) AS (
            SELECT {first},1 UNION ALL
            SELECT coalesce({later_label},{later_neighbor}),p.n+1
            FROM picked p JOIN {source} prior ON prior.rowid=p.id WHERE p.n<?
        )
        SELECT link.{far} AS neighbor,link.label,
               EXISTS(SELECT 1 {matches} AND e.field IS NULL) AS explicit_edge,
               {implicit} AS implicit_edge
        FROM picked p JOIN {source} link ON link.rowid=p.id
    )""", [*initial, *params, *params, PAGE_SIZE + 2, *directions])


def _neighbor_page(read, material, focus, directions, allowed, cursor, node_sources, link_sources):
    # Both physical indexes yield groups in (neighbor, label) order. The same
    # visible relation can be backed by several records or by a configured reference.
    keys = set()
    for near, far in (("src", "dst"), ("dst", "src")):
        where = [f"material=? AND {near}=?", allowed]
        params = [material, focus, *directions]
        if near == "dst":
            where.append("src<>dst")
        where.append(_visible_endpoint(far, node_sources))
        for source in link_sources:
            # Include the boundary group: its other direction might be on this page.
            rows = _neighbor_groups(read, source, near, far, " AND ".join(where), params, cursor, directions)
            for row in rows:
                neighbor, label = row["neighbor"], row["label"]
                inward = near == "dst"
                if row["explicit_edge"]:
                    keys.add((neighbor, label, int(inward)))
                if row["implicit_edge"]:
                    # An implicit link's label is its field name.
                    incoming = inward != (directions[label] == "incoming")
                    keys.add((neighbor, label, int(incoming and neighbor != focus)))
    boundary = tuple(cursor) if cursor is not None else None
    ordered = sorted(key for key in keys if boundary is None or key > boundary)
    page = ordered[:PAGE_SIZE]
    edges = {(neighbor, focus, label) if inward else (focus, neighbor, label): None
             for neighbor, label, inward in page}
    return edges, page[-1] if len(ordered) > PAGE_SIZE else None


def _visible_endpoint(column, node_sources):
    return "(" + " OR ".join(
        f"EXISTS (SELECT 1 FROM {source} n WHERE n.material=link.material AND n.id=link.{column})"
        for source in node_sources) + ")"


def _sample_edges(read, material, seeds, directions, allowed, node_sources, link_sources, total):
    limit = EDGE_LIMIT if total <= PAGE_SIZE else 3
    branches = []
    for near, far in (("src", "dst"), ("dst", "src")):
        for source in link_sources:
            branch = f"""SELECT src,dst,field,label FROM {source} AS link WHERE material=? AND {near}=?
                         AND {allowed} AND {_visible_endpoint(far, node_sources)}"""
            branches.append(branch + (" AND src<>dst" if near == "dst" else ""))
    sql = " UNION ALL ".join(branches) + " LIMIT ?"
    edges = {}
    sampled = False
    for seed in seeds:
        params = [material, seed, *directions] * len(branches)
        rows = read(sql, [*params, limit + 1]).fetchall()
        sampled |= len(rows) > limit
        for row in rows[:limit]:
            src, dst = row["src"], row["dst"]
            if directions.get(row["field"]) == "incoming":
                src, dst = dst, src
            edges[(src, dst, row["label"])] = None
            if len(edges) == EDGE_LIMIT:
                return edges, True
    return edges, sampled


def graph_page(store, material, schema, *, after="", query="", focus="", cursor=None):
    prepare_graph_index(store)
    material_totals.prepare(store, (material,))
    title, paths = _label(schema)
    columns = f"id,substr({title},1,100) AS label,json_extract(body,'$.status') AS status"
    directions = schema.get("graph_links", {})
    allowed = "field IS NULL"
    if directions:
        allowed = "(" + allowed + " OR field IN (" + ",".join("?" for _ in directions) + "))"
    with _graph_view(store, material, schema) as (db, overlay):
        read = _graph_reader(db, overlay)
        node_sources = ("confirmed_nodes", "main.workbench_draft_nodes") if overlay else ("confirmed_nodes",)
        link_sources = ("main.workbench_links", "main.workbench_draft_links") if overlay else ("main.workbench_links",)
        where = "material=?"
        total = material_totals.nodes(db, material)
        if overlay:
            pending = db.execute("SELECT total FROM workbench_draft_node_counts WHERE material=?", (material,)).fetchone()
            total += pending[0] if pending else 0
        if focus:
            seeds = read(f"SELECT {columns} FROM graph_nodes WHERE {where} AND id=?",
                               [*paths, material, focus]).fetchall()
        else:
            search = f" AND (instr(lower({title}),lower(?)) OR instr(lower(id),lower(?)))" if query else ""
            seeds = read(f"SELECT {columns} FROM graph_nodes WHERE {where} AND id>?{search} ORDER BY id LIMIT ?",
                               [*paths, material, after, *([*paths, query, query] if query else []), PAGE_SIZE+1]).fetchall()
        more = len(seeds) > PAGE_SIZE
        seeds = seeds[:PAGE_SIZE]
        seed_ids = [s["id"] for s in seeds]
        neighbor_cursor = None
        if focus and seeds:
            edges, neighbor_cursor = _neighbor_page(read, material, focus, directions, allowed, cursor,
                                                     node_sources, link_sources)
            sampled = cursor is not None or neighbor_cursor is not None
        else:
            edges, sampled = _sample_edges(read, material, seed_ids, directions, allowed, node_sources, link_sources, total)
        wanted = set(seed_ids)
        for src, dst, _ in edges:
            wanted.update((src, dst))
        items = []
        if wanted:
            marks = ",".join("?" for _ in wanted)
            items = [dict(r, record_type="node") for r in read(
                f"SELECT {columns} FROM graph_nodes WHERE {where} AND id IN ({marks})", [*paths,material,*wanted])]
        visible = {n["id"] for n in items}
        for src,dst,label in edges:
            if src in visible and dst in visible:
                items.append({"record_type":"edge","relation":{"type":label,
                              "from":{"material":material,"id":src},"to":{"material":material,"id":dst}}})
        return {"items":items, "matches":seed_ids, "total_nodes":total, "sampled":sampled,
                "next":seed_ids[-1] if more else None,
                "neighbor_cursor":neighbor_cursor}


def shown_in_workbench(schema):
    return schema.get("scope", "shared") == "shared" and schema.get("show_in_web", True)


def overview(store, schemas, confirmed_only=False):
    _index_large_collection(store, overview_only=True)
    schemas = {name: schema for name, schema in schemas.items() if shown_in_workbench(schema)}
    material_totals.prepare(store, list(schemas))
    result = {}
    with _material_view(store) as db:
        for material, schema in schemas.items():
            overlay = not confirmed_only and _has_drafts(db, material, schema)
            counts = _material_counts(db, material, ACTIVE, overlay)
            title, paths = _label(schema)
            recent = (f"SELECT id,substr({title},1,100) AS label,json_extract(body,'$.created_at') created_at,"
                      f"json_extract(body,'$.status') status FROM {{source}} WHERE material=? AND {ACTIVE} "
                      "ORDER BY json_extract(body,'$.created_at') DESC,id LIMIT 5")
            sql = recent.format(source="main.records")
            params = [*paths, material]
            if overlay:
                # Bound each source before merging; a single offline draft must
                # not force a sort of every confirmed record in the material.
                sql = (f"WITH drafts AS ({DRAFTS}), a AS MATERIALIZED ({sql}), "
                       f"b AS MATERIALIZED ({recent.format(source='drafts')}) "
                       "SELECT * FROM a UNION ALL SELECT * FROM b ORDER BY created_at DESC,id LIMIT 5")
                params = [material, material, *params, *params]
            result[material] = {"count":sum(counts.values()), "statuses":counts,
                                "items":[dict(r) for r in db.execute(sql, params)]}
    return result
