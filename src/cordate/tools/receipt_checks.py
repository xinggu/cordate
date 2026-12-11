"""Connection-local worklist for tool receipt verification. All updates are transactional."""

_RUN_TABLE_EXISTS = "SELECT 1 FROM sqlite_temp_master WHERE type='table' AND name='tool_probe_runs'"


def _ensure_schema(db):
    if db.execute(_RUN_TABLE_EXISTS).fetchone():
        return
    db.execute(
        "CREATE TEMP TABLE tool_probe_runs(id INTEGER PRIMARY KEY, execution TEXT UNIQUE, owner TEXT, version INTEGER)"
    )
    db.execute(
        "CREATE TEMP TABLE tool_probe_work(run INTEGER,call_key TEXT,PRIMARY KEY(run,call_key)) WITHOUT ROWID"
    )
    for event in ("INSERT", "UPDATE"):
        db.execute(
            f"""CREATE TEMP TRIGGER probe_call_{event} AFTER {event} ON main.local
            WHEN NEW.namespace='tool_calls' BEGIN INSERT INTO tool_probe_work
            SELECT id,NEW.key FROM tool_probe_runs WHERE execution IS json_extract(NEW.value,'$.identity.execution_id')
            ON CONFLICT DO NOTHING; END"""
        )
        db.execute(
            f"""CREATE TEMP TRIGGER probe_effect_{event} AFTER {event} ON main.local
            WHEN NEW.namespace='tool_effects' BEGIN INSERT INTO tool_probe_work
            SELECT r.id,c.key FROM main.local c JOIN tool_probe_runs r
            ON r.execution IS json_extract(c.value,'$.identity.execution_id')
            WHERE c.namespace='tool_calls' AND c.key=substr(NEW.key,1,instr(NEW.key,':')-1)
            ON CONFLICT DO NOTHING; END"""
        )
    # Only authoritative final receipts can justify omitting a call with effects.
    # Repair/removal of an existing receipt makes prior proofs stale. First-time
    # confirmations need no invalidation: unconfirmed work stays on the list.
    for event, condition in (
        ("DELETE", "OLD.receipt IS NOT NULL"),
        (
            "UPDATE OF receipt,id",
            "OLD.receipt IS NOT NULL AND (NEW.receipt IS NOT OLD.receipt OR NEW.id IS NOT OLD.id)",
        ),
        (
            "INSERT",
            "EXISTS(SELECT 1 FROM main.operations WHERE id=NEW.id AND receipt IS NOT NULL AND receipt IS NOT NEW.receipt)",
        ),
    ):
        name = event.split()[0]
        db.execute(
            f"""CREATE TEMP TRIGGER probe_receipt_{name} BEFORE {event} ON main.operations
            WHEN {condition} BEGIN UPDATE tool_probe_runs SET version=-1 WHERE version<>-1; END"""
        )

    db.execute(
        """CREATE TEMP TRIGGER probe_call_delete AFTER DELETE ON main.local
        WHEN OLD.namespace='tool_calls' BEGIN DELETE FROM tool_probe_work
        WHERE call_key=OLD.key AND run IN (SELECT id FROM tool_probe_runs
            WHERE execution IS json_extract(OLD.value,'$.identity.execution_id')); END"""
    )


def begin(db, execution_id, owner_tag):
    """Return the tracked run and whether its evidence needs a full pass."""
    _ensure_schema(db)
    version = db.execute("PRAGMA main.data_version").fetchone()[0]
    old = db.execute(
        "SELECT id,owner,version FROM tool_probe_runs WHERE execution IS ?",
        (execution_id,),
    ).fetchone()
    if old is None:
        run = db.execute(
            "INSERT INTO tool_probe_runs(execution,owner,version) VALUES(?,?,?)",
            (execution_id, owner_tag, version),
        ).lastrowid
        return run, True
    run, owner, prior = old
    if owner == owner_tag and prior == version:
        return run, False
    db.execute("DELETE FROM tool_probe_work WHERE run=?", (run,))
    db.execute(
        "UPDATE tool_probe_runs SET owner=?,version=? WHERE id=?",
        (owner_tag, version, run),
    )
    return run, True


def forget(db, execution_id):
    if db.execute(_RUN_TABLE_EXISTS).fetchone():
        db.execute(
            "DELETE FROM temp.tool_probe_work WHERE run IN "
            "(SELECT id FROM temp.tool_probe_runs WHERE execution IS ?)",
            (execution_id,),
        )
        db.execute(
            "DELETE FROM temp.tool_probe_runs WHERE execution IS ?", (execution_id,)
        )
