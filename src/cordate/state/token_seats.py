"""Join-token quota evidence in the node's SQLite state and signed checkpoints."""
import json
import re
import sqlite3

from cordate.errors import ResearchError
from cordate.util import digest

LEGACY = "join_token_usage:"
TOKEN = re.compile(r"[0-9a-f]{64}")
MEMBER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def has_tables(db, *, staged=False):
    catalog = "checkpoint_db.sqlite_master" if staged else "sqlite_master"
    return db.execute(f"SELECT 1 FROM {catalog} WHERE type='table' AND name='join_quotas'").fetchone() is not None


def ensure_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS join_quotas(
        id INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, used INTEGER NOT NULL CHECK(used>=0))""")
    db.execute("""CREATE TABLE IF NOT EXISTS join_seats(
        quota INTEGER NOT NULL, node TEXT NOT NULL, endpoint BLOB NOT NULL CHECK(length(endpoint)=32),
        PRIMARY KEY(quota,node), UNIQUE(quota,endpoint)) WITHOUT ROWID""")


def quotas(db):
    return db.execute("SELECT id,token,used FROM join_quotas ORDER BY token") if has_tables(db) else ()


def clear(db):
    if has_tables(db):
        db.execute("DELETE FROM main.join_seats")
        db.execute("DELETE FROM main.join_quotas")


def install_staged(db):
    """Merge by token and identity; integer quota ids need not match between databases."""
    if not has_tables(db, staged=True):
        clear(db)
        return
    ensure_tables(db)
    if not db.execute("SELECT 1 FROM main.join_quotas LIMIT 1").fetchone():
        db.execute("INSERT INTO main.join_quotas SELECT * FROM checkpoint_db.join_quotas")
        db.execute("INSERT INTO main.join_seats SELECT * FROM checkpoint_db.join_seats")
        return
    db.execute("""INSERT INTO main.join_quotas(token,used)
        SELECT token,used FROM checkpoint_db.join_quotas WHERE true
        ON CONFLICT(token) DO UPDATE SET used=excluded.used WHERE used<>excluded.used""")
    # Drop changed pairs first so replacements cannot collide with old unique keys.
    db.execute("""DELETE FROM main.join_seats AS m WHERE NOT EXISTS (
        SELECT 1 FROM main.join_quotas q
        JOIN checkpoint_db.join_quotas src ON src.token=q.token
        JOIN checkpoint_db.join_seats s ON s.quota=src.id AND s.node=m.node
        WHERE q.id=m.quota AND s.endpoint=m.endpoint)""")
    db.execute("""INSERT INTO main.join_seats(quota,node,endpoint)
        SELECT q.id,s.node,s.endpoint FROM checkpoint_db.join_seats s
        JOIN checkpoint_db.join_quotas src ON src.id=s.quota
        JOIN main.join_quotas q ON q.token=src.token
        WHERE NOT EXISTS(SELECT 1 FROM main.join_seats m WHERE m.quota=q.id AND m.node=s.node)""")
    db.execute("""DELETE FROM main.join_quotas WHERE NOT EXISTS(
        SELECT 1 FROM checkpoint_db.join_quotas src WHERE src.token=main.join_quotas.token)""")


def _valid_pair(node, endpoint):
    return (isinstance(node, str) and MEMBER.fullmatch(node) is not None
            and isinstance(endpoint, str) and TOKEN.fullmatch(endpoint) is not None)


def _quota(db, token):
    try:
        return db.execute("SELECT id,used FROM join_quotas WHERE token=?", (token,)).fetchone()
    except sqlite3.OperationalError as exc:
        # Projects without token admissions have no quota tables yet.
        if str(exc) == "no such table: join_quotas":
            return None
        raise


def count(store, token):
    with store.lock:
        row = _quota(store.db, token)
        return row["used"] if row else None


def endpoint_for(store, token, node):
    with store.lock:
        if not has_tables(store.db):
            return None
        row = store.db.execute("""SELECT endpoint FROM join_seats
            WHERE quota=(SELECT id FROM join_quotas WHERE token=?) AND node=?""", (token,node)).fetchone()
        return row[0].hex() if row else None


def check(store, token, limit, node, endpoint):
    """Return whether a seat is new, the used count and whether the ledger is historical."""
    if not _valid_pair(node,endpoint):
        raise ResearchError("invalid_token_usage","Invalid token identity")
    with store.transaction(immediate=False):
        ledger = _quota(store.db, token)
        if ledger:
            if store.db.execute("SELECT 1 FROM shared WHERE key=?", (LEGACY+token,)).fetchone():
                raise ResearchError("invalid_token_usage", "Conflicting token usage layouts")
            size = ledger["used"]
            row = store.db.execute("SELECT endpoint FROM join_seats WHERE quota=? AND node=?",
                                   (ledger["id"],node)).fetchone()
            previous = row[0].hex() if row else None
            reused = previous is None and store.db.execute(
                "SELECT 1 FROM join_seats WHERE quota=? AND endpoint=?", (ledger["id"],bytes.fromhex(endpoint))
            ).fetchone() is not None
            legacy = False
        else:
            used = store.get_shared(LEGACY + token)
            legacy = used is not None
            if legacy and not isinstance(used,dict):
                raise ResearchError("invalid_token_usage", "Invalid historical token ledger")
            used = used or {}
            size, previous = len(used), used.get(node)
            reused = previous is None and endpoint in used.values()
        if previous is not None:
            if endpoint != previous:
                raise ResearchError("node_identity_mismatch", "This node ID was used with another endpoint key")
            return False, size, legacy
        if reused:
            raise ResearchError("node_identity_mismatch", "This endpoint key was used with another node ID")
        if size >= limit:
            raise ResearchError("join_token_full", "This join token has reached its node limit")
        return True, size, legacy


def _counter_row(token, size):
    return {"table":"token_quota", "token":token, "count":size}


def _identity_row(token, node, endpoint):
    return {"table":"token_identity", "token":token, "node":node, "endpoint":endpoint}


def consume(store, token, node, endpoint):
    """Apply a validated new seat. All row ids here are local physical addresses."""
    db = store.db
    with store.transaction(savepoint=True):
        quota = _quota(db,token)
        if quota is None:
            ensure_tables(db)
            qid = db.execute("INSERT INTO join_quotas(token,used) VALUES(?,1)",(token,)).lastrowid
            used = 0
        else:
            qid,used = quota
            db.execute("UPDATE join_quotas SET used=used+1 WHERE id=?",(qid,))
        try:
            db.execute("INSERT INTO join_seats VALUES(?,?,?)",(qid,node,bytes.fromhex(endpoint)))
        except sqlite3.IntegrityError as exc:
            raise ResearchError("invalid_token_usage","Seat conflicts with an existing identity") from exc
        delta = int(digest(_counter_row(token,used+1)),16) + int(digest(_identity_row(token,node,endpoint)),16)
        if quota is not None:
            delta -= int(digest(_counter_row(token,used)),16)
        store._add_fingerprint(delta)


def normalize(store, token):
    """Convert one historical map atomically at a certified position."""
    if not isinstance(token,str) or not TOKEN.fullmatch(token):
        raise ResearchError("invalid_token_usage","Invalid token usage identity")
    with store.transaction(savepoint=True):
        used = store.get_shared(LEGACY+token)
        if used is None:
            return
        if not isinstance(used,dict) or _quota(store.db,token):
            raise ResearchError("invalid_token_usage","Conflicting token usage layouts")
        ensure_tables(store.db)
        qid = store.db.execute("INSERT INTO join_quotas(token,used) VALUES(?,?)",(token,len(used))).lastrowid
        delta = int(digest(_counter_row(token,len(used))),16)
        delta -= int(digest({"table":"shared","key":LEGACY+token,"value":used}),16)
        def rows():
            nonlocal delta
            for node,endpoint in used.items():
                if not _valid_pair(node,endpoint):
                    raise ResearchError("invalid_token_usage","Invalid historical token identity")
                delta += int(digest(_identity_row(token,node,endpoint)),16)
                yield qid,node,bytes.fromhex(endpoint)
        try:
            store.db.executemany("INSERT INTO join_seats VALUES(?,?,?)",rows())
        except sqlite3.IntegrityError as exc:
            raise ResearchError("invalid_token_usage","Duplicate historical token identity") from exc
        store.db.execute("DELETE FROM shared WHERE key=?",(LEGACY+token,))
        store._add_fingerprint(delta)


def pairs(db, qid):
    for node,endpoint in db.execute("SELECT node,endpoint FROM join_seats WHERE quota=? ORDER BY node",(qid,)):
        yield node,endpoint.hex()


def snapshot(db):
    ledgers = {}
    for qid,token,used in quotas(db):
        entries = dict(pairs(db,qid))
        if len(entries) != used:
            raise ResearchError("invalid_token_usage","Seat count differs from number of identities")
        ledgers[token] = entries
    return ledgers


def shared_rows(db):
    for qid,token,used in quotas(db):
        yield _counter_row(token,used)
        for node,endpoint in pairs(db,qid):
            yield _identity_row(token,node,endpoint)


def export_section(token, layout, size, entries, emit, limit):
    if not TOKEN.fullmatch(token) or type(size) is not int or not 0 <= size <= 2**31-1:
        raise ResearchError("invalid_token_usage","Invalid token usage header")
    emit({"table":"token_seats","token":token,"layout":layout,"count":size})
    # Valid ids are at most 128 ASCII characters; endpoint keys have 64.
    capacity = min(256,max(1,(limit-64)//202))
    batch = []
    received = 0
    for node,endpoint in entries:
        if not _valid_pair(node,endpoint):
            raise ResearchError("invalid_token_usage","Invalid stored token identity")
        batch.append([node,endpoint])
        received += 1
        if len(batch) == capacity:
            emit({"table":"token_pairs","items":batch})
            batch = []
    if batch:
        emit({"table":"token_pairs","items":batch})
    if received != size:
        raise ResearchError("invalid_token_usage","Seat count differs from number of identities")


def import_section(db, section, read_line, limit):
    token, size, layout = section.get("token"), section.get("count"), section.get("layout")
    if (not isinstance(token,str) or not TOKEN.fullmatch(token) or type(size) is not int
            or not 0 <= size <= 2**31-1 or layout not in ("map","rows")):
        raise ResearchError("invalid_checkpoint","Invalid join-token section")
    if _quota(db,token) or db.execute("SELECT 1 FROM shared WHERE key=?",(LEGACY+token,)).fetchone():
        raise ResearchError("invalid_checkpoint","Duplicate join-token section")
    if layout == "map":
        db.execute("CREATE TEMP TABLE checkpoint_seats(node TEXT PRIMARY KEY,endpoint TEXT UNIQUE NOT NULL) WITHOUT ROWID")
    else:
        ensure_tables(db)
        qid = db.execute("INSERT INTO join_quotas(token,used) VALUES(?,?)",(token,size)).lastrowid
    try:
        remaining = size
        while remaining:
            line = read_line()
            if len(line)>limit:
                raise ResearchError("checkpoint_row_too_large","Token identity batch exceeds frame bounds")
            batch = json.loads(line) if line else {}
            entries = batch.get("items") if isinstance(batch,dict) and batch.get("table")=="token_pairs" else None
            if (not isinstance(entries,list) or not 0<len(entries)<=min(256,remaining)
                    or any(not isinstance(pair,list) or len(pair)!=2 or not _valid_pair(*pair) for pair in entries)):
                raise ResearchError("invalid_checkpoint","Incomplete or malformed token identity batch")
            if layout == "map":
                db.executemany("INSERT INTO checkpoint_seats VALUES(?,?)",entries)
            else:
                db.executemany("INSERT INTO join_seats VALUES(?,?,?)",
                               ((qid,node,bytes.fromhex(endpoint)) for node,endpoint in entries))
            remaining -= len(entries)
        if layout == "map":
            db.execute("INSERT INTO shared(key,value) SELECT ?,json_group_object(node,endpoint) FROM checkpoint_seats",
                       (LEGACY+token,))
    except sqlite3.IntegrityError as exc:
        raise ResearchError("invalid_checkpoint","Duplicate token identity") from exc
    finally:
        if layout == "map":
            db.execute("DROP TABLE checkpoint_seats")
