"""Local transactional state, isolated private partitions and durable evidence."""

from __future__ import annotations
import codecs
import contextlib
import copy
import hashlib
from collections import OrderedDict
from itertools import islice
import json
import logging
import os
import re
import sqlite3
import shutil
import tempfile
import threading
import time
from pathlib import Path
from cordate.errors import ResearchError
from cordate.util import canonical_json, digest, file_stamp, get_path
from . import token_seats, content
from .cursor_clock import CLOCK_KEY, DEADLINE_KEY, CursorClock
from .membership import admission_endpoint


SHARED_RECEIPTS = "receipt IS NOT NULL AND coalesce(json_extract(command,'$.owner'),'shared')='shared'"


def _receipt_matches_id(receipt, key):
    # SQLite can otherwise coerce a numeric JSON ID to text when comparing it to operations.id.
    return f"(json_type({receipt},'$.operation_id') IS 'text' AND json_extract({receipt},'$.operation_id') IS {key})"


MISBOUND_RECEIPT = f"receipt IS NOT NULL AND NOT {_receipt_matches_id('receipt', 'id')}"


CONFIRMED_DEPARTURE = """json_extract(command,'$.command.kind')='network_membership'
    AND json_type(command,'$.command.departure')='object' AND json_extract(receipt,'$.status')='committed'"""
DEPARTURE_DECISION = """namespace='protocol_decisions' AND
    json_type(value,'$.candidate.body.command.command.departure')='object' AND
    json_extract(value,'$.candidate.body.command.command.kind')='network_membership' AND json_extract(value,'$.outcome')='committed'"""


INT64_LOW, INT64_HIGH = -(2**63), 2**63-1


def _number_literal(body, field):
    value = get_path(json.loads(body), field)
    return str(value) if type(value) in (int, float) else None


def _compare_json_numbers(left, right):
    a, b = _json_number(left), _json_number(right)
    return (a > b) - (a < b)


def _json_number(literal):
    return float(literal) if "." in literal or "e" in literal.lower() else int(literal)


def _number_bucket(literal):
    return min(INT64_HIGH, max(INT64_LOW, _json_number(literal)))


def _query_numbers(db):
    db.create_function("number_literal", 2, _number_literal, deterministic=True)
    db.create_function("number_bucket", 1, _number_bucket, deterministic=True)
    db.create_collation("exact_json_number", _compare_json_numbers)


RESUMABLE_EXECUTIONS = """namespace='executions' AND json_extract(value,'$.started_at') IS NOT NULL AND (
    json_extract(value,'$.spec.requires_session_resume')=1 OR json_extract(value,'$.spec.session.action')='resume')"""
STAGED_PUBLICATION_HEADER = "json_remove(value,'$.bundle','$.publisher_choices')"
STAGED_PUBLICATION_VERSION = "json_extract(value,'$.metadata.common_version')"
RESTARTED_EXECUTIONS = """namespace='executions'
    AND json_extract(value,'$.status') IN ('starting','running','stopping')"""
SCHEDULING_INSTANCES = """namespace='instances' AND (
    json_extract(value,'$.status') IS NOT 'closed'
    OR json_extract(value,'$.slot') IS NOT NULL OR json_extract(value,'$.pending_release') IS NOT NULL
    OR json_extract(value,'$.current_execution') IS NOT NULL)"""
INSTANCE_PRIORITY = """CASE WHEN json_extract(value,'$.status')='running' THEN 0
    WHEN json_extract(value,'$.last_session.resumable')=1 OR json_extract(value,'$.flow_sessions')<>'{}' THEN 1
    ELSE 2 END"""
PENDING_EXECUTION_WORK = """namespace='executions' AND json_extract(value,'$.advanced')=1 AND (
    json_extract(value,'$.end_receipt.status')='saved_locally'
    OR (json_extract(value,'$.accounting_pending')=1 AND json_extract(value,'$.usage_known')=1)
    OR json_extract(value,'$.effects_pending') IS NOT NULL AND json_extract(value,'$.effects_pending')<>0)"""


PENDING_PUBLICATIONS = "namespace='publication_jobs' AND json_extract(value,'$.phase') IN ('staging','draining','restoring')"
ACTIVE_AUTH_HOST = "namespace='auth_host' AND coalesce(json_extract(value,'$.revoked'),0)=0"
AUTH_EXECUTION = "namespace='auth_execution'"
EXECUTION_ACCESS = "namespace IN ('auth_execution','mcp_sessions')"

COMPLETION_CHANGE_LIMIT = 128
QUERY_SWEEP_INTERVAL = 5
SHARED_WRITE_BATCH = 128
LARGE_SHARED_WRITE_KEYS = 2048
LARGE_SHARED_WRITE_CACHE_KIB = 16 * 1024


class SQLiteStore:
    def __init__(self, path, *, external_query_cleanup=False):
        self.path = Path(path).absolute()
        self.view_id = os.urandom(16).hex()  # Expire workbench page versions when this store reopens.
        self.cursor_clock = CursorClock()
        self._checkpoint_rows = OrderedDict()
        self._checkpoint_version = None
        self._wal_signature = None
        self._checkpoint_after = 0.0
        self._active_reclaim_after = 0.0
        self._cursor_sweep_after = 0.0
        self._external_query_cleanup = external_query_cleanup
        self._query_cleanup_lock = threading.Lock()
        self._query_cleanup_stop = threading.Event()
        self._query_cleanup_worker = None
        self._query_cleanup_requested = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.content_dir = self.path.parent / (self.path.stem + "-content")
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.chmod(0o600)
        self.lock = threading.RLock()
        self._depth = 0
        self._transaction_notices = set()
        self.db = sqlite3.connect(
            str(self.path), isolation_level=None, check_same_thread=False
        )
        self.db.row_factory = sqlite3.Row
        self._text_encoding = self.db.execute("PRAGMA encoding").fetchone()[0]
        _query_numbers(self.db)
        if self.path.stat().st_size == 0:
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS records(material TEXT NOT NULL,owner TEXT NOT NULL,id TEXT NOT NULL,body TEXT NOT NULL,revision INTEGER NOT NULL,PRIMARY KEY(material,owner,id));
        CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY,digest TEXT NOT NULL,command TEXT NOT NULL,receipt TEXT);
        CREATE TABLE IF NOT EXISTS local(namespace TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(namespace,key));
        CREATE TABLE IF NOT EXISTS attachment_repair_routes(sha TEXT PRIMARY KEY, last_member TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS shared(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS protocol_head_summary ON shared(json_extract(value,'$.position'),
          json_extract(value,'$.hash'),json_extract(value,'$.state_digest')) WHERE key='protocol_head';
        CREATE INDEX IF NOT EXISTS confirmed_material_history ON operations(
          json_extract(command,'$.args.material'),json_extract(command,'$.owner'),json_extract(command,'$.time'),id)
          WHERE json_extract(command,'$.kind')='state' AND json_extract(receipt,'$.status')='committed';
        CREATE INDEX IF NOT EXISTS confirmed_role_history ON operations(
          json_extract(command,'$.args.material'),json_extract(command,'$.owner'),
          json_extract(command,'$.principal.role_id'),json_extract(command,'$.time'),id)
          WHERE json_extract(command,'$.kind')='state' AND json_extract(receipt,'$.status')='committed';
        CREATE INDEX IF NOT EXISTS records_material ON records(material,owner);
        CREATE INDEX IF NOT EXISTS shared_record_order ON records(material,id) WHERE owner='shared';
        CREATE INDEX IF NOT EXISTS immediate_message_pending ON local(json_extract(value,'$.execution_id'),json_extract(value,'$.owner'))
          WHERE namespace='immediate_messages' AND json_extract(value,'$.status') IN ('saving','queued');
        CREATE INDEX IF NOT EXISTS direct_message_ready ON local(json_extract(value,'$.execution_id'))
          WHERE namespace='immediate_messages' AND json_extract(value,'$.status')='ready';
        CREATE INDEX IF NOT EXISTS round_message_record_ids ON records(id) WHERE material='user_messages';
        CREATE INDEX IF NOT EXISTS task_discussion_order ON records(
          json_extract(body,'$.domain.event'),json_extract(body,'$.domain.sequence'))
          WHERE material='_cordate_task_discussion' AND owner='shared';
        CREATE INDEX IF NOT EXISTS message_creation_order ON operations(json_extract(command,'$.record_id'))
          WHERE json_extract(command,'$.args.material')='user_messages' AND json_extract(receipt,'$.status')='committed';
        CREATE INDEX IF NOT EXISTS record_content_ref_sizes ON records(
          json_extract(body,'$.content_ref.sha256'),owner,json_extract(body,'$.content_ref.size'))
          WHERE json_extract(body,'$.content_ref.sha256') IS NOT NULL;
        DROP INDEX IF EXISTS record_content_refs;
        CREATE INDEX IF NOT EXISTS shared_attached_records ON records(material,id,revision)
          WHERE owner='shared' AND json_extract(body,'$.content_ref.sha256') IS NOT NULL;
        DROP INDEX IF EXISTS shared_content_refs;
        CREATE INDEX IF NOT EXISTS pending_shared_operations ON operations(id)
          WHERE receipt IS NULL AND json_extract(command,'$.owner')='shared';
        CREATE INDEX IF NOT EXISTS pending_content_refs ON operations(
          coalesce(json_extract(command,'$.args.entry.content_ref.sha256'),json_extract(command,'$.args.replacement.content_ref.sha256')))
          WHERE receipt IS NULL AND json_extract(command,'$.owner')='shared'
            AND coalesce(json_extract(command,'$.args.entry.content_ref.sha256'),json_extract(command,'$.args.replacement.content_ref.sha256')) IS NOT NULL;
        CREATE INDEX IF NOT EXISTS control_active_instance ON shared(json_extract(value,'$.instance_id'))
          WHERE key GLOB 'control/executions/*' AND coalesce(json_extract(value,'$.finished'),0)=0;
        CREATE INDEX IF NOT EXISTS control_active_node ON shared(json_extract(value,'$.node_id'))
          WHERE key GLOB 'control/executions/*' AND coalesce(json_extract(value,'$.finished'),0)=0;
        CREATE INDEX IF NOT EXISTS control_unfenced_node ON shared(json_extract(value,'$.node_id'))
          WHERE key GLOB 'control/executions/*' AND coalesce(json_extract(value,'$.finished'),0)=0
            AND coalesce(json_extract(value,'$.fenced'),0)=0;
        CREATE INDEX IF NOT EXISTS control_task ON shared(json_extract(value,'$.task_key'))
          WHERE key GLOB 'control/executions/*' AND json_extract(value,'$.task_key') IS NOT NULL;
        CREATE INDEX IF NOT EXISTS control_claim_instance ON shared(json_extract(value,'$.instance_id'))
          WHERE key GLOB 'control/claims/*';
        CREATE INDEX IF NOT EXISTS control_slot_role ON shared(json_extract(value,'$.role_id'))
          WHERE key GLOB 'control/slots/*';
        CREATE INDEX IF NOT EXISTS control_slot_node ON shared(json_extract(value,'$.node_id'))
          WHERE key GLOB 'control/slots/*';
        CREATE TABLE IF NOT EXISTS open_trigger_roles(
            event_key TEXT NOT NULL, role TEXT NOT NULL, material TEXT, source_id TEXT,
            source_state TEXT, source_time TEXT, PRIMARY KEY(event_key,role));
        CREATE INDEX IF NOT EXISTS local_tool_call_execution ON local(namespace,json_extract(value,'$.identity.execution_id'),key)
          WHERE namespace='tool_calls';
        CREATE TRIGGER IF NOT EXISTS execution_absorb_report_cursor AFTER UPDATE OF value ON local
        WHEN NEW.namespace='executions' BEGIN
          DELETE FROM local WHERE namespace='execution_report_cursor' AND key=NEW.key
              AND json_extract(value,'$.report_seq') <= json_extract(NEW.value,'$.report_seq');
        END;
        CREATE TRIGGER IF NOT EXISTS execution_drop_report_cursor AFTER DELETE ON local
        WHEN OLD.namespace='executions' BEGIN
          DELETE FROM local WHERE namespace='execution_report_cursor' AND key=OLD.key;
        END;
        CREATE INDEX IF NOT EXISTS local_model_usage_execution ON local(namespace,json_extract(value,'$.execution'),key)
          WHERE namespace='model_usage';
        CREATE INDEX IF NOT EXISTS local_slot_pages ON local(coalesce(json_extract(value,'$.created_at'),'' ) DESC,key DESC)
          WHERE namespace='instances' AND json_extract(value,'$.slot') IS NOT NULL;
        CREATE INDEX IF NOT EXISTS network_outbox_order ON local(namespace) WHERE namespace='network_outbox';
        CREATE INDEX IF NOT EXISTS network_outbox_retry_order
          ON local(namespace,(json_extract(value,'$.last_deferred_code') IS NOT NULL)) WHERE namespace='network_outbox';
        CREATE INDEX IF NOT EXISTS network_outbox_record ON local(json_extract(value,'$.material'),json_extract(value,'$.record.id'))
          WHERE namespace='network_outbox';
        CREATE INDEX IF NOT EXISTS network_draft_order ON local(namespace) WHERE namespace='network_outbox'
          AND json_extract(value,'$.type')='append';
        CREATE INDEX IF NOT EXISTS network_draft_file_order ON local(namespace,(json_type(value,'$.record.content_ref') IS 'object'))
          WHERE namespace='network_outbox' AND json_extract(value,'$.type')='append';
        CREATE TABLE IF NOT EXISTS query_rows(snapshot TEXT NOT NULL,ordinal INTEGER NOT NULL,body TEXT NOT NULL,version_id INTEGER,PRIMARY KEY(snapshot,ordinal));
        CREATE TABLE IF NOT EXISTS state_fingerprint(id INTEGER PRIMARY KEY CHECK(id=1),value TEXT NOT NULL);
        """)
        self._prepare_instance_numbers()
        self.db.execute(f"""CREATE INDEX IF NOT EXISTS local_instance_directory ON local(
            (json_extract(value,'$.status') IS 'closed'), {INSTANCE_PRIORITY},
            coalesce(json_extract(value,'$.created_at'),'' ) DESC,key DESC,
            json_extract(value,'$.role_id'),json_extract(value,'$.group_id'),json_extract(value,'$.status'))
            WHERE namespace='instances'""")
        self.db.execute(f"CREATE INDEX IF NOT EXISTS misbound_receipt_ids ON operations(id) WHERE {MISBOUND_RECEIPT}")
        self.db.execute("DROP INDEX IF EXISTS misbound_receipts")
        self.db.execute(f"CREATE INDEX IF NOT EXISTS shared_final_receipts ON operations(id) WHERE {SHARED_RECEIPTS}")
        self.db.execute(f"CREATE INDEX IF NOT EXISTS local_pending_publications ON local(key) WHERE {PENDING_PUBLICATIONS}")
        self.db.execute(f"""CREATE INDEX IF NOT EXISTS pending_publication_directories ON local(
            json_extract(value,'$.local_candidate_directory')) WHERE {PENDING_PUBLICATIONS}""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS publication_submission_order ON local(namespace)
                           WHERE namespace='publication_submissions'""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS publication_job_receipts ON local(
            json_extract(value,'$.operation_id'), json_extract(value,'$.metadata.sha256'),
            json_extract(value,'$.phase'), json_extract(value,'$.error')) WHERE namespace='publication_jobs'""")
        self.db.execute(f"""CREATE INDEX IF NOT EXISTS staged_publication_headers ON local(key,{STAGED_PUBLICATION_HEADER})
                            WHERE namespace='staged_publications'""")
        self.db.execute(f"""CREATE INDEX IF NOT EXISTS staged_publication_versions ON local({STAGED_PUBLICATION_VERSION})
                            WHERE namespace='staged_publications'""")
        self._prepare_direct_messages()
        self._prepare_round_messages()
        self._prepare_trigger_queue()
        self.db.execute(f"CREATE INDEX IF NOT EXISTS local_cursor_deadlines ON local({CLOCK_KEY},{DEADLINE_KEY}) "
                        "WHERE namespace='query_cursors'")
        self.db.execute("""CREATE INDEX IF NOT EXISTS local_cursor_snapshot
            ON local(json_extract(value,'$.snapshot'),key) WHERE namespace='query_cursors'""")
        self.db.execute(f"""CREATE INDEX IF NOT EXISTS active_auth_host_id
            ON local(json_extract(value,'$.host_id')) WHERE {ACTIVE_AUTH_HOST}""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS auth_host_history_id
            ON local(json_extract(value,'$.host_id')) WHERE namespace='auth_host'""")
        self.db.execute(f"""CREATE INDEX IF NOT EXISTS local_execution_access
            ON local(json_extract(value,'$.execution_id')) WHERE {EXECUTION_ACCESS}""")
        self.db.execute(f"""CREATE INDEX IF NOT EXISTS auth_execution_owner
            ON local(json_extract(value,'$.owner'),key) WHERE {AUTH_EXECUTION}""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS mcp_session_token
            ON local(json_extract(value,'$.token_hash')) WHERE namespace='mcp_sessions'""")
        self.db.execute("DROP INDEX IF EXISTS local_query_cursor_expiry")
        self.db.execute(f"CREATE INDEX IF NOT EXISTS local_resumable_started "
                        f"ON local(json_extract(value,'$.started_at'),key) WHERE {RESUMABLE_EXECUTIONS}")
        self.db.execute("""CREATE INDEX IF NOT EXISTS local_instance_last_run ON local(
            json_extract(value,'$.instance_id'),json_extract(value,'$.started_at') DESC,key DESC)
            WHERE namespace='executions' AND json_extract(value,'$.started_at') IS NOT NULL""")
        self.db.execute(f"CREATE INDEX IF NOT EXISTS local_scheduling_instances ON local(key) WHERE {SCHEDULING_INSTANCES}")
        self.db.execute(f"CREATE INDEX IF NOT EXISTS local_restart_executions ON local(key) WHERE {RESTARTED_EXECUTIONS}")
        self.db.execute(f"CREATE INDEX IF NOT EXISTS local_pending_execution_work ON local(key) WHERE {PENDING_EXECUTION_WORK}")
        try:
            content.migrate_grants(self)
        except BaseException:
            self.db.close()
            raise
        if (
            self.db.execute("SELECT 1 FROM state_fingerprint WHERE id=1").fetchone()
            is None
        ):
            self.rebuild_fingerprint()

    def grant_content_access(self, sha, actor):
        content.grant_access(self, sha, actor)

    def has_content_access(self, sha, actor):
        return content.has_access(self, sha, actor)

    def ensure_query_versions(self):
        """Install the local copy-on-write cache only when a query needs continuation pages."""
        with self.transaction():
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='query_versions'").fetchone():
                self.db.execute("CREATE INDEX IF NOT EXISTS query_record_versions ON query_versions(material,owner,record_id,revision)")
                return
            if not any(col["name"] == "version_id" for col in self.db.execute("PRAGMA table_info(query_rows)")):
                self.db.execute("ALTER TABLE query_rows ADD COLUMN version_id INTEGER")
            self.db.execute("""CREATE TABLE IF NOT EXISTS query_versions(
                id INTEGER PRIMARY KEY, material TEXT NOT NULL, owner TEXT NOT NULL, record_id TEXT NOT NULL,
                revision INTEGER NOT NULL, body TEXT)""")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS query_live_record "
                            "ON query_versions(material,owner,record_id) WHERE body IS NULL")
            self.db.execute("CREATE INDEX IF NOT EXISTS query_version_pages ON query_rows(version_id) WHERE version_id IS NOT NULL")
            self.db.execute("CREATE INDEX IF NOT EXISTS query_record_versions ON query_versions(material,owner,record_id,revision)")
            for event in ("UPDATE", "DELETE"):
                self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS query_freeze_{event} BEFORE {event} ON records
                    BEGIN UPDATE query_versions SET body=OLD.body
                        WHERE material=OLD.material AND owner=OLD.owner AND record_id=OLD.id AND body IS NULL;
                    END""")
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS query_release_version AFTER DELETE ON query_rows
                WHEN OLD.version_id IS NOT NULL BEGIN
                    DELETE FROM query_versions WHERE id=OLD.version_id
                    AND NOT EXISTS(SELECT 1 FROM query_rows WHERE version_id=OLD.version_id);
                END""")

    def pin_query_record(self, snapshot, ordinal, material, owner, record, *, body=None):
        """Pin the observed version even if a concurrent writer already changed it."""
        revision = record["_revision"]
        if revision == 0:
            body = canonical_json(record)
        elif body is None:
            body = canonical_json({k:v for k,v in record.items() if k != "_revision"})
        self.pin_query_batch(snapshot, [(ordinal, material, owner, record["id"], revision, body)])

    def pin_query_batch(self, snapshot, batch):
        """Register a bounded set of observed rows in a single writer transaction."""
        committed = [row for row in batch if row[4] != 0]
        with self.transaction():
            live = set()
            if committed:
                values = ",".join("(?,?,?,?,?)" for _ in committed)
                observed = {row[0]:row[-1] for row in committed}
                # A checkpoint can change the body without advancing revision.
                current = self.db.execute(f"""WITH incoming(ordinal,material,owner,record_id,revision)
                    AS (VALUES {values}) SELECT i.ordinal,r.body FROM incoming i CROSS JOIN records r ON
                    r.material=i.material AND r.owner=i.owner AND r.id=i.record_id AND r.revision=i.revision""",
                    tuple(v for row in committed for v in row[:-1]))
                live = {ordinal for ordinal, body in current if observed[ordinal] == body}
                if live:
                    self._pin_live_query_rows(snapshot, [row[:-1] for row in committed if row[0] in live])
            # Drafts can leave the outbox independently of committed records.
            for ordinal, material, owner, record_id, revision, body in batch:
                if ordinal in live:
                    continue
                if revision == 0:
                    self.db.execute("INSERT INTO query_rows(snapshot,ordinal,body) VALUES(?,?,?)", (snapshot,ordinal,body))
                    continue
                key = material, owner, record_id, revision, body
                retained = self.db.execute("SELECT id FROM query_versions WHERE material=? AND owner=? "
                    "AND record_id=? AND revision=? AND body=? LIMIT 1", key).fetchone()
                version = retained[0] if retained else self.db.execute(
                    "INSERT INTO query_versions(material,owner,record_id,revision,body) VALUES(?,?,?,?,?)", key).lastrowid
                self.db.execute("INSERT INTO query_rows(snapshot,ordinal,body,version_id) VALUES(?,?,'',?)",
                                (snapshot,ordinal,version))

    def _pin_live_query_rows(self, snapshot, rows):
        values = ",".join("(?,?,?,?)" for _ in rows)
        self.db.execute(f"INSERT OR IGNORE INTO query_versions(material,owner,record_id,revision) VALUES {values}",
                        tuple(value for row in rows for value in row[1:]))
        values = ",".join("(?,?,?,?,?)" for _ in rows)
        self.db.execute(f"""WITH incoming(ordinal,material,owner,record_id,revision) AS (VALUES {values})
            INSERT INTO query_rows(snapshot,ordinal,body,version_id)
            SELECT ?,i.ordinal,CASE WHEN v.id IS NOT NULL THEN '' END,v.id
            FROM incoming i LEFT JOIN query_versions v INDEXED BY query_live_record
            ON v.material=i.material AND v.owner=i.owner AND v.record_id=i.record_id
                AND v.revision=i.revision AND v.body IS NULL""",
            (*(value for row in rows for value in row),snapshot))

    def query_page(self, snapshot, offset, limit):
        self.ensure_query_versions()  # An older, entirely inline cursor may be the first one reopened.
        return list(self.iter_query_page(snapshot, offset, limit))

    def iter_query_page(self, snapshot, offset, limit):
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='query_versions'").fetchone():
            rows = self.db.execute("""SELECT CASE WHEN q.version_id IS NULL THEN q.body ELSE coalesce(v.body,r.body) END,
                v.revision FROM query_rows q LEFT JOIN query_versions v ON v.id=q.version_id
                LEFT JOIN records r ON v.body IS NULL AND r.material=v.material AND r.owner=v.owner
                                    AND r.id=v.record_id AND r.revision=v.revision
                WHERE q.snapshot=? AND q.ordinal>=? ORDER BY q.ordinal LIMIT ?""", (snapshot,offset,limit))
        else:
            rows = self.db.execute("""SELECT body,NULL FROM query_rows
                WHERE snapshot=? AND ordinal>=? ORDER BY ordinal LIMIT ?""", (snapshot,offset,limit))
        for body, revision in rows:
            if body is None:
                raise ResearchError("invalid_query_snapshot", "The pinned version of a query record is missing")
            record = json.loads(body)
            if revision is not None:
                record["_revision"] = revision
            yield record

    @staticmethod
    def _shared_record_changes():
        for event, row in (("INSERT","NEW"), ("DELETE","OLD"), ("UPDATE","OLD"), ("UPDATE","NEW")):
            # An in-place update counts once. Moves affect both material/owner partitions.
            moved = (" AND (OLD.material,OLD.owner,OLD.id) <> (NEW.material,NEW.owner,NEW.id)"
                     if (event,row) == ("UPDATE","NEW") else "")
            yield event, row, f"{row}.owner='shared'{moved}"

    def track_material_generation(self, material):
        with self.lock:
            exists = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='completion_generations'").fetchone()
            if exists and self.db.execute("SELECT 1 FROM completion_generations WHERE material=?", (material,)).fetchone():
                return
            with self.transaction():
                self.db.execute("""CREATE TABLE IF NOT EXISTS completion_generations(
                    material TEXT PRIMARY KEY, generation INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID""")
                self.db.execute("INSERT OR IGNORE INTO completion_generations(material) VALUES(?)", (material,))
                for event, row, condition in self._shared_record_changes():
                    self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS completion_generation_{event}_{row}
                        AFTER {event} ON records WHEN {condition}
                        BEGIN
                            UPDATE completion_generations SET generation=generation+1 WHERE material={row}.material;
                        END""")

    def enable_completion_cache(self, material):
        # SQL generations also observe other connections; temp state tracks
        # only this connection's changed IDs. Both roll back with the data.
        with self.transaction():
            self.track_material_generation(material)
            self.db.execute("""CREATE TEMP TABLE IF NOT EXISTS completion_cache(
                material TEXT PRIMARY KEY, rule TEXT NOT NULL, generation INTEGER NOT NULL,
                witness TEXT, changes INTEGER NOT NULL)""")
            self.db.execute("""CREATE TEMP TABLE IF NOT EXISTS completion_dirty(
                material TEXT, id TEXT, PRIMARY KEY(material,id)) WITHOUT ROWID""")
            for event, row, condition in self._shared_record_changes():
                self.db.execute(f"""CREATE TEMP TRIGGER IF NOT EXISTS completion_{event}_{row}
                    AFTER {event} ON main.records WHEN {condition} AND EXISTS(
                        SELECT 1 FROM completion_cache WHERE material={row}.material)
                    BEGIN
                        INSERT INTO completion_dirty
                            SELECT {row}.material,{row}.id WHERE EXISTS(SELECT 1 FROM completion_cache
                                WHERE material={row}.material AND changes<{COMPLETION_CHANGE_LIMIT})
                            AND NOT EXISTS(SELECT 1 FROM completion_dirty WHERE material={row}.material AND id={row}.id);
                        UPDATE completion_cache SET generation=generation+1, changes=changes+changes()
                            WHERE material={row}.material;
                    END""")

    @contextlib.contextmanager
    def read_view(self):
        """Reuse an enclosing transaction, or pin one WAL view without taking the main writer lock."""
        with self.lock:
            own = not self.db.in_transaction
            if own:
                self.db.execute("BEGIN")
            try:
                yield self.db
                if own:
                    self.db.execute("COMMIT")
            except BaseException:
                if own and self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise
            finally:
                if own and self._transaction_notices:
                    self._deliver_transaction_notices()

    def when_transaction_ends(self, schedule, *args):
        """Schedule a recheck after the enclosing store transaction commits or rolls back."""
        with self.lock:
            if self.db.in_transaction:
                self._transaction_notices.add((schedule,args))
            else:
                schedule(*args)

    def _deliver_transaction_notices(self):
        pending, self._transaction_notices = self._transaction_notices, set()
        for schedule, args in pending:
            schedule(*args)

    def ensure_content_dir(self):
        self.content_dir.mkdir(mode=0o700,exist_ok=True)
        self.content_dir.chmod(0o700)
        return self.content_dir

    @property
    def content_staging(self):
        return self.content_dir / ".staging"

    def ensure_content_staging(self):
        staging = self.content_staging
        if self.content_dir.is_symlink() or staging.is_symlink():
            raise ResearchError("unsafe_path", "Content staging cannot use a symbolic link")
        self.ensure_content_dir()
        staging.mkdir(mode=0o700, exist_ok=True)
        staging.chmod(0o700)
        return staging

    def discard_temporary_content(self):
        """Startup only: caller must exclusively own this node and state directory."""
        if self.content_dir.is_symlink():
            return 0
        removed, _ = self._discard_content_temporaries(self.content_staging)
        if not self.get_local("storage_maintenance", "content_staging_v1"):
            legacy_removed, complete = self._discard_content_temporaries(self.content_dir)
            removed += legacy_removed
            if complete:
                self.put_local("storage_maintenance", "content_staging_v1", True)
        return removed

    @staticmethod
    def _discard_content_temporaries(directory):
        if directory.is_symlink():
            return 0, False
        if not directory.is_dir():
            return 0, not directory.exists()
        removed = 0
        complete = True
        with os.scandir(directory) as entries:
            for entry in entries:
                if not re.fullmatch(r"(?:upload|export)_[0-9a-f]{32}", entry.name):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        os.unlink(entry.path)
                        removed += 1
                except FileNotFoundError:
                    pass
                except OSError:
                    complete = False
                    logging.getLogger(__name__).warning("Could not remove abandoned content temporary file %s", entry.name, exc_info=True)
        return removed, complete

    def recover_local_caches(self):
        """Owned startup: unpublished builders cannot still have a live worker."""
        self.discard_temporary_content()
        with self.transaction():
            self.db.execute("UPDATE local SET value=json_set(value,'$.expires',0) "
                            "WHERE namespace='query_cursors' AND json_extract(value,'$.building')=1")
        self._cursor_sweep_after = 0.0
        self.compact_free_pages()

    def prune_query_snapshots(self, db):
        """Expire aliases in bounded batches and release pages after the last alias."""
        cursors, more_clocks = self.cursor_clock.expired_batch(db)
        expired = {}
        for token, snapshot in cursors:
            expired.setdefault(snapshot, []).append(token)
        remaining = 512
        for snapshot, tokens in expired.items():
            marks = ",".join("?" for _ in tokens)
            other = db.execute(f"""SELECT 1 FROM local INDEXED BY local_cursor_snapshot
                WHERE namespace='query_cursors' AND json_extract(value,'$.snapshot')=?
                AND key NOT IN ({marks}) LIMIT 1""", (snapshot,*tokens)).fetchone()
            if other:
                db.executemany("DELETE FROM local WHERE namespace='query_cursors' AND key=?", ((t,) for t in tokens))
                continue
            removed = db.execute("DELETE FROM query_rows WHERE rowid IN "
                                 "(SELECT rowid FROM query_rows WHERE snapshot=? LIMIT ?)", (snapshot, remaining))
            remaining -= removed.rowcount
            if not db.execute("SELECT 1 FROM query_rows WHERE snapshot=? LIMIT 1", (snapshot,)).fetchone():
                db.executemany("DELETE FROM local WHERE namespace='query_cursors' AND key=?", ((t,) for t in tokens))
            if not remaining:
                break
        return more_clocks or not remaining or len(cursors) == 64

    def schedule_query_cleanup(self, *, only_if_present=False):
        """Start one store-owned cleanup worker for direct StateService callers."""
        if self._external_query_cleanup:
            return
        if only_if_present and self._query_cleanup_worker is None:
            with self.lock:
                if (self._query_cleanup_stop.is_set() or not self.db.execute(
                        "SELECT 1 FROM local WHERE namespace='query_cursors' LIMIT 1").fetchone()):
                    return
        with self._query_cleanup_lock:
            if self._query_cleanup_stop.is_set():
                return
            self._query_cleanup_requested = True
            if self._query_cleanup_worker is None:
                worker = threading.Thread(target=self._query_cleanup_until_idle, daemon=True,
                                          name="research-query-cleanup")
                try:
                    worker.start()
                except RuntimeError:
                    logging.getLogger(__name__).warning("Could not start query cleanup", exc_info=True)
                    return
                self._query_cleanup_worker = worker

    def _sweep_query_cache(self, db, started):
        while not self._query_cleanup_stop.is_set():
            with db:
                # Serialize expiry selection and deletion with cursor publication.
                db.execute("BEGIN IMMEDIATE")
                backlog = self.prune_query_snapshots(db)
            if not backlog:
                return False
            if time.monotonic() - started >= 0.1:
                break
        return True

    def _query_cleanup_until_idle(self):
        delay = QUERY_SWEEP_INTERVAL
        try:
            while not self._query_cleanup_stop.wait(delay):
                with self._query_cleanup_lock:
                    self._query_cleanup_requested = False
                try:
                    with contextlib.closing(sqlite3.connect(self.path.as_uri()+"?mode=rw", uri=True, timeout=0)) as db:
                        backlog = self._sweep_query_cache(db, time.monotonic())
                        pending = backlog or db.execute(
                            "SELECT 1 FROM local WHERE namespace='query_cursors' LIMIT 1"
                        ).fetchone() is not None
                        delay = 0.25 if backlog else QUERY_SWEEP_INTERVAL
                except (OSError, sqlite3.Error) as exc:
                    if (getattr(exc,"sqlite_errorcode",0) & 255) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                        logging.getLogger(__name__).warning("Could not clean query snapshots; will retry", exc_info=True)
                    delay = QUERY_SWEEP_INTERVAL
                    continue
                with self._query_cleanup_lock:
                    if not pending and not self._query_cleanup_requested:
                        self._query_cleanup_worker = None
                        return
        finally:
            with self._query_cleanup_lock:
                if self._query_cleanup_worker is threading.current_thread():
                    self._query_cleanup_worker = None

    def checkpoint_idle(self):
        """Expire cached query pages and reclaim storage when SQLite can yield it."""
        wal = self.path.with_name(self.path.name + "-wal")
        try:
            stat = wal.stat()
            signature = (stat.st_size, stat.st_mtime_ns)
        except FileNotFoundError:
            signature = None
        now = time.monotonic()
        compact = False
        if signature != self._wal_signature:
            self._wal_signature = signature
            self._checkpoint_after = now + 5
        elif now >= self._checkpoint_after:
            compact = True
            self._checkpoint_after = now + 5
        active_due = not compact and now >= self._active_reclaim_after
        if compact or active_due:
            self._active_reclaim_after = now + 30
        sweep = now >= self._cursor_sweep_after
        if not compact and not sweep and not active_due:
            return

        def foreground_busy():
            # A foreground writer can hold this lock while waiting for SQLite.
            if not self.lock.acquire(blocking=False):
                return True
            self.lock.release()
            return False

        # Use a separate connection so maintenance can yield to an active writer.
        with contextlib.closing(sqlite3.connect(self.path.as_uri()+"?mode=rw", uri=True, timeout=0)) as db:
            try:
                if sweep:
                    self._cursor_sweep_after = now + QUERY_SWEEP_INTERVAL
                    if self._sweep_query_cache(db, now):
                        self._cursor_sweep_after = now
                incremental = (compact or active_due) and db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
                active_reclaim = (active_due and incremental
                                  and db.execute("PRAGMA freelist_count").fetchone()[0] > 0
                                  and not db.execute("SELECT 1 FROM shared WHERE key='protocol_head'").fetchone()
                                  and not foreground_busy()
                                  and time.monotonic() - now < 0.1)
                if active_reclaim:
                    busy, frames, copied = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    if busy or copied != frames or foreground_busy() or time.monotonic() - now >= 0.1:
                        return
                if compact or active_reclaim:
                    # Do not move pages into a growing WAL behind a pinned reader.
                    if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                        return
                    if incremental:
                        # Keep the active budget in pages across SQLite builds.
                        pages_per_step = 1 if active_reclaim else 128
                        batches = 0
                        while db.execute("PRAGMA freelist_count").fetchone()[0]:
                            if active_reclaim and foreground_busy():
                                break
                            if time.monotonic() - now >= 0.1:
                                if compact:
                                    self._checkpoint_after = now
                                break
                            db.execute(f"PRAGMA incremental_vacuum({pages_per_step})").fetchall()
                            if active_reclaim and foreground_busy():
                                return
                            if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                                return
                            batches += 1
                            if active_reclaim and batches == 512:
                                break
                    # Our own successful vacuum/checkpoint is not new research activity.
                    try:
                        current = wal.stat()
                        if current.st_size == 0:
                            self._wal_signature = (0, current.st_mtime_ns)
                    except FileNotFoundError:
                        self._wal_signature = None
            except sqlite3.OperationalError as exc:
                if (getattr(exc,"sqlite_errorcode",0) & 255) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                    raise
                if sweep:
                    self._cursor_sweep_after = now

    @contextlib.contextmanager
    def transaction(self, *, immediate=True, savepoint=False):
        with self.lock:
            outer = self._depth == 0 and not self.db.in_transaction
            nested = not outer and savepoint
            point = f"research_nested_{self._depth}"
            if outer:
                self.db.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            elif nested:
                self.db.execute(f"SAVEPOINT {point}")
            self._depth += 1
            try:
                yield self
                if outer:
                    self.db.execute("COMMIT")
                elif nested:
                    self.db.execute(f"RELEASE {point}")
            except BaseException:
                if outer and self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                elif nested and self.db.in_transaction:
                    self.db.execute(f"ROLLBACK TO {point}")
                    self.db.execute(f"RELEASE {point}")
                raise
            finally:
                self._depth -= 1
                if outer and self._transaction_notices:
                    self._deliver_transaction_notices()

    def get_local(self, namespace, key, default=None):
        value = self.get_local_json(namespace, key)
        return json.loads(value) if value is not None else copy.deepcopy(default)

    def get_local_json(self, namespace, key):
        with self.lock:
            row = self.db.execute(
                "SELECT value FROM local WHERE namespace=? AND key=?", (namespace, key)
            ).fetchone()
            return row[0] if row is not None else None

    def execution_status(self, eid):
        with self.lock:
            row = self.db.execute("""SELECT json_extract(value,'$.status') FROM local
                WHERE namespace='executions' AND key=?""", (eid,)).fetchone()
        return row[0] if row is not None else None

    def execution_dispatch_fields(self, eid):
        with self.lock:
            row = self.db.execute("""SELECT json_extract(value,'$.status','$.owner',
                '$.executor_config.kind','$.executor_config.options.auth.type')
                FROM local WHERE namespace='executions' AND key=?""", (eid,)).fetchone()
        if row is None:
            raise ResearchError("not_found", "Execution does not exist")
        return json.loads(row[0])

    def has_execution_recovery_evidence(self, eid, *, response_allowed):
        with self.lock:
            outcome = self.db.execute("""SELECT json_type(value,'$.ended_confirmed') FROM local
                WHERE namespace='execution_outcomes' AND key=?""", (eid,)).fetchone()
            if outcome is not None and outcome[0] == "true":
                return True
            if not response_allowed:
                return False
            response = self.db.execute("""SELECT value -> '$.response_id' FROM local
                WHERE namespace='responses_executions' AND key=?""", (eid,)).fetchone()
        return bool(response and response[0] is not None and json.loads(response[0]))

    def finished_execution_outcome_ids(self):
        """Find redundant outcomes without reading their output or execution spec."""
        with self.lock:
            rows = self.db.execute("""SELECT o.key,e.key IS NULL FROM local o LEFT JOIN local e
                ON e.namespace='executions' AND e.key=o.key
                WHERE o.namespace='execution_outcomes'
                AND (e.key IS NULL OR json_extract(e.value,'$.status')='finished')""").fetchall()
        if any(missing for _, missing in rows):
            raise ResearchError("not_found", "Execution does not exist")
        return [eid for eid, _ in rows]

    def execution_report_sequence(self, eid):
        """Read the accepted report sequence without constructing execution metadata."""
        with self.lock:
            row = self.db.execute("""SELECT e.value -> '$.report_seq', c.value -> '$.report_seq'
                FROM local e LEFT JOIN local c ON c.namespace='execution_report_cursor' AND c.key=e.key
                WHERE e.namespace='executions' AND e.key=?""", (eid,)).fetchone()
        if row is None:
            raise ResearchError("not_found", "Execution does not exist")
        # JSON text keeps sequence integers exact beyond SQLite's signed 64-bit range.
        sequence = json.loads(row[0]) if row[0] is not None else None
        return max(sequence, json.loads(row[1])) if row[1] is not None else sequence

    def execution_record(self, eid, *, header=False):
        """Read execution state and the last accepted stream report at one boundary."""
        columns = "e.value"
        if header:
            columns = """json_object('execution_id',e.key,'owner',json_extract(e.value,'$.owner'),
                'instance_id',json_extract(e.value,'$.instance_id'),'status',json_extract(e.value,'$.status'),
                'started_at',json_extract(e.value,'$.started_at'),
                'report_seq',json(e.value -> '$.report_seq'),'report_digest',json_extract(e.value,'$.report_digest'),
                'advanced',json_extract(e.value,'$.advanced'),'accounting_pending',json_extract(e.value,'$.accounting_pending'),
                'spec',json_object('execution_id',e.key,'model',json_extract(e.value,'$.spec.model'),
                        'model_admission',json_object('source',json_extract(e.value,'$.spec.model_admission.source'))))"""
        with self.lock:
            row = self.db.execute(f"""SELECT {columns}, c.value FROM local e LEFT JOIN local c
                ON c.namespace='execution_report_cursor' AND c.key=e.key
                WHERE e.namespace='executions' AND e.key=?""", (eid,)).fetchone()
        if row is None:
            return None
        value = json.loads(row[0])
        if row[1] is not None:
            cursor = json.loads(row[1])
            if cursor["report_seq"] > value["report_seq"]:
                value.update(cursor)
        return value

    def checkpoint_context(self, eid):
        """Read the current execution and instance guard fields at one SQLite boundary."""
        run_keys = ("instance_id","owner","status","paused","usage","observed_active_seconds","principal")
        spec_keys = ("role_id","model","model_admission","flow_id","step_id","limits","goal_duration_seconds")
        instance_keys = ("role_id","group_id","close_mode","permissions")
        run_paths = [*("$."+k for k in run_keys), *("$.spec."+k for k in spec_keys)]
        instance_paths = ["$."+k for k in instance_keys]
        # One multi-path extraction per row avoids materializing large prompts or
        # previous flow outputs and preserves the JSON types of nested permissions.
        with self.lock:
            row = None
            cacheable = not self.db.in_transaction
            if cacheable:
                version = (self.db.total_changes, self.db.execute("PRAGMA main.data_version").fetchone()[0])
                if version != self._checkpoint_version:
                    self._checkpoint_rows.clear()
                    self._checkpoint_version = version
                row = self._checkpoint_rows.get(eid)
            if row is None:
                row = self.db.execute(f"""WITH run(fields) AS MATERIALIZED (
                    SELECT json_extract(value,{','.join('?' for _ in run_paths)}) FROM local WHERE namespace='executions' AND key=?)
                    SELECT fields,json_extract(i.value,{','.join('?' for _ in instance_paths)}) FROM run
                    LEFT JOIN local i ON i.namespace='instances' AND i.key=json_extract(fields,'$[0]')""",
                    [*run_paths,eid,*instance_paths]).fetchone()
                if cacheable and row is not None and len(row[0]) + len(row[1] or "") <= 65536:
                    self._checkpoint_rows[eid] = row
                    if len(self._checkpoint_rows) > 32:
                        self._checkpoint_rows.popitem(last=False)
            elif cacheable:
                self._checkpoint_rows.move_to_end(eid)
        if row is None:
            return None, None
        values = json.loads(row[0])
        execution = dict(zip(run_keys, values))
        execution["execution_id"] = eid
        execution["spec"] = {"execution_id": eid, **dict(zip(spec_keys, values[len(run_keys):]))}
        instance = dict(zip(instance_keys,json.loads(row[1]))) if row[1] is not None else None
        return execution, instance

    def put_local(self, namespace, key, value):
        with self.transaction():
            self.db.execute(
                "INSERT INTO local VALUES(?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value WHERE value<>excluded.value",
                (namespace, key, canonical_json(value)),
            )

    def put_if_absent(self, namespace, key, value):
        with self.transaction():
            return (
                self.db.execute(
                    "INSERT OR IGNORE INTO local VALUES(?,?,?)",
                    (namespace, key, canonical_json(value)),
                ).rowcount
                == 1
            )

    def cas_local(self, namespace, key, expected_field, expected_value, new_value):
        with self.transaction():
            current = self.get_local(namespace, key)
            if current is None or current.get(expected_field) != expected_value:
                return False
            self.put_local(namespace, key, new_value)
            return True

    def delete_local(self, namespace, key):
        with self.transaction():
            self.db.execute(
                "DELETE FROM local WHERE namespace=? AND key=?", (namespace, key)
            )

    def has_active_auth_host(self, host_id, *, instant_message=False):
        predicate = ACTIVE_AUTH_HOST
        if instant_message:
            predicate += " AND json_extract(value,'$.capabilities.instant_message')=1"
        with self.lock:
            return self.db.execute(f"""SELECT 1 FROM local INDEXED BY active_auth_host_id
                WHERE {predicate} AND json_extract(value,'$.host_id')=? LIMIT 1""",
                (host_id,)).fetchone() is not None

    def any_active_auth_host(self):
        with self.lock:
            return self.db.execute(f"""SELECT 1 FROM local INDEXED BY active_auth_host_id
                WHERE {ACTIVE_AUTH_HOST} LIMIT 1""").fetchone() is not None

    def active_host_models(self):
        """Project only model settings from active hosts, in stable host order."""
        with self.lock:
            rows = self.db.execute(f"""SELECT json_extract(value,'$.model','$.capabilities.reasoning_effort',
                    '$.capabilities.reasoning_efforts') FROM local INDEXED BY active_auth_host_id
                WHERE {ACTIVE_AUTH_HOST} ORDER BY json_extract(value,'$.host_id'),key""")
            models = []
            for (raw,) in rows:
                model, supported, levels = json.loads(raw)
                models.append({
                    "model": model,
                    "capabilities": {"reasoning_effort":supported, "reasoning_efforts":levels},
                })
            return models

    def auth_host_binding(self, host_id, *, include_revoked=False):
        """Get the latest registered credential by insertion order, even if UTC moved."""
        predicate = "namespace='auth_host'" if include_revoked else ACTIVE_AUTH_HOST
        index = "auth_host_history_id" if include_revoked else "active_auth_host_id"
        with self.lock:
            row = self.db.execute(f"""SELECT key,value FROM local INDEXED BY {index}
                WHERE {predicate} AND json_extract(value,'$.host_id')=?
                ORDER BY rowid DESC LIMIT 1""", (host_id,)).fetchone()
            return (row[0], json.loads(row[1])) if row else None

    def revoke_auth_host(self, host_id):
        with self.transaction():
            self.db.execute(f"""UPDATE local INDEXED BY active_auth_host_id
                SET value=json_set(value,'$.revoked',json('true'))
                WHERE {ACTIVE_AUTH_HOST} AND json_extract(value,'$.host_id')=?""", (host_id,))
            self._remove_execution_credentials(AUTH_EXECUTION + " AND json_extract(value,'$.owner')=?", (host_id,))

    def _remove_execution_credentials(self, predicate, parameters=()):
        self.db.execute(f"""DELETE FROM local INDEXED BY mcp_session_token
            WHERE namespace='mcp_sessions' AND json_extract(value,'$.token_hash') IN (
                SELECT key FROM local WHERE {predicate})""", parameters)
        self.db.execute(f"DELETE FROM local WHERE {predicate}", parameters)

    def retire_execution_access(self, execution_id=None):
        """A terminal execution can no longer authenticate tools or resume an MCP connection."""
        with self.transaction():
            if execution_id is None:
                if not self.get_local("storage_maintenance", "revoked_execution_access_v1"):
                    self._remove_execution_credentials(AUTH_EXECUTION + " AND json_type(value,'$.revoked')='true'")
                    self.put_local("storage_maintenance", "revoked_execution_access_v1", True)
                self.db.execute(f"""DELETE FROM local AS credential
                    WHERE {EXECUTION_ACCESS} AND EXISTS (
                      SELECT 1 FROM local AS run WHERE run.namespace='executions'
                      AND run.key=json_extract(credential.value,'$.execution_id')
                      AND json_extract(run.value,'$.status') IN ('finished','rejected'))""")
            else:
                self.db.execute(f"""DELETE FROM local INDEXED BY local_execution_access
                    WHERE {EXECUTION_ACCESS} AND json_extract(value,'$.execution_id')=?""", (execution_id,))

    def pending_publications(self):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                f"SELECT value FROM local INDEXED BY local_pending_publications WHERE {PENDING_PUBLICATIONS} ORDER BY key"
            )]

    def pending_candidate_directories(self):
        with self.lock:
            return [row[0] for row in self.db.execute(f"""SELECT json_extract(value,'$.local_candidate_directory')
                FROM local INDEXED BY pending_publication_directories WHERE {PENDING_PUBLICATIONS}""") if row[0]]

    def staged_publication_header(self, sha):
        """Read the indexed staging receipt without loading the signed package or local choice list."""
        with self.lock:
            row = self.db.execute(f"""SELECT {STAGED_PUBLICATION_HEADER} FROM local INDEXED BY staged_publication_headers
                WHERE namespace='staged_publications' AND key=?""", (sha,)).fetchone()
        return json.loads(row[0]) if row else None

    def has_staged_publication_version(self, version):
        with self.lock:
            row = self.db.execute(f"""SELECT 1 FROM local INDEXED BY staged_publication_versions
                WHERE namespace='staged_publications' AND {STAGED_PUBLICATION_VERSION}=? LIMIT 1""",
                (version,)).fetchone()
            return row is not None

    def publication_receipt(self, sha):
        operation_id = "publication:" + sha
        with self.read_view() as db:
            row = db.execute("""SELECT receipt FROM operations WHERE id=? AND receipt IS NOT NULL
                AND json_extract(command,'$.kind')='control' AND json_extract(command,'$.command.kind')='config_update'
                AND json_extract(command,'$.command.publication.sha256')=?""",(operation_id,sha)).fetchone()
            if row:
                return self._receipt(operation_id,row[0])
            job = db.execute("""SELECT json_extract(value,'$.phase'),json_extract(value,'$.error')
                FROM local INDEXED BY publication_job_receipts WHERE namespace='publication_jobs'
                AND json_extract(value,'$.operation_id')=? AND json_extract(value,'$.metadata.sha256')=?""",
                (operation_id,sha)).fetchone()
        if job and job[0] == "rejected":
            return {"operation_id":operation_id,"status":"rejected","error":json.loads(job[1]) if job[1] else {}}
        if job and job[0] in {"staging","draining","restoring"}:
            return {"operation_id":operation_id,"status":"pending","result":{"phase":job[0]}}
        error = self.get_local("publication_staging_errors",operation_id)
        if error is not None:
            return {"operation_id":operation_id,"status":"rejected","error":error}
        return {"operation_id":operation_id,"status":"unknown"}

    def publication_submissions(self, before, limit):
        boundary,params = ("",()) if before is None else ("AND rowid<?",(before,))
        with self.read_view() as db:
            rows = db.execute(f"""SELECT rowid,key,value FROM local INDEXED BY publication_submission_order
                WHERE namespace='publication_submissions' {boundary} ORDER BY rowid DESC LIMIT ?""",
                (*params,limit+1)).fetchall()
            items = []
            for _,op,raw in rows[:limit]:
                entry = json.loads(raw)
                sha = entry["metadata"]["sha256"]
                if op != "publication:"+sha:
                    raise ResearchError("receipt_mismatch","提交清单与原操作编号不一致")
                items.append({"operation_id":op,"created_at":entry["created_at"],"paths":entry["paths"],
                              "receipt":self.publication_receipt(sha)})
            return {"items":items,"next_cursor":str(rows[limit-1][0]) if len(rows)>limit else None}

    def scheduling_instances(self):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                f"SELECT value FROM local INDEXED BY local_scheduling_instances WHERE {SCHEDULING_INSTANCES} ORDER BY key"
            )]

    def host_dispatch_candidates(self, owner, *, matches_workspace=None, now=None):
        """List lightweight hints for desktop dispatch without loading running instances' bodies."""
        now = time.time() if now is None else float(now)
        scope = ", 'task_ref', json_extract(i.value,'$.task_ref')" if matches_workspace is not None else ""
        with self.lock:
            rows = self.db.execute(f"""
                SELECT json_object('instance_id',i.key,
                    'role_id',json_extract(i.value,'$.role_id'),
                    'status',json_extract(i.value,'$.status'),
                    'slot',json_extract(i.value,'$.slot'),
                    'trigger',json_extract(i.value,'$.trigger'),
                    'claim_candidate',json_extract(i.value,'$.claim_candidate'),
                    'binding_kind',json_extract(i.value,'$.binding_kind'),
                    'next_run_at',json_extract(i.value,'$.next_run_at'),
                    'current_execution',json_extract(i.value,'$.current_execution'){scope})
                FROM local AS i INDEXED BY local_scheduling_instances
                WHERE {SCHEDULING_INSTANCES}
                  AND json_extract(i.value,'$.status') IN ('idle','prepared')
                  AND NULLIF(json_extract(i.value,'$.close_mode'),'') IS NULL
                  AND (json_extract(i.value,'$.slot') IS NOT NULL
                       OR json_extract(i.value,'$.trigger') IS NOT NULL
                       OR json_extract(i.value,'$.binding_kind')='task'
                       OR json_extract(i.value,'$.claim_candidate')=1)
                  AND (NULLIF(json_extract(i.value,'$.current_execution'),'') IS NOT NULL
                       OR json_extract(i.value,'$.next_run_at') IS NULL
                       OR CAST(json_extract(i.value,'$.next_run_at') AS REAL) <= ?)
                  AND (NULLIF(json_extract(i.value,'$.current_execution'),'') IS NULL OR EXISTS (
                      SELECT 1 FROM local AS run WHERE run.namespace='executions'
                          AND run.key=json_extract(i.value,'$.current_execution')
                          AND json_extract(run.value,'$.status') IN ('admitting','prepared')
                          AND json_extract(run.value,'$.owner')=?))
                ORDER BY i.key""", (now, owner))
            candidates = (json.loads(row[0]) for row in rows)
            if matches_workspace is None:
                return list(candidates)
            matched = []
            for candidate in candidates:
                if matches_workspace(candidate):
                    del candidate["task_ref"]
                    matched.append(candidate)
            return matched

    def referenced_config_versions(self):
        """Read live configuration references without loading instance or execution bodies."""
        with self.lock:
            rows = self.db.execute(f"""WITH bound(execution_id) AS (
                SELECT json_extract(value,'$.current_execution')
                FROM local INDEXED BY local_scheduling_instances WHERE {SCHEDULING_INSTANCES}
            ) SELECT DISTINCT json_extract(e.value,'$.status','$.spec.config_version')
                FROM bound b LEFT JOIN local e ON e.namespace='executions' AND e.key=b.execution_id
                WHERE b.execution_id IS NOT NULL AND b.execution_id<>''""").fetchall()
        versions = set()
        for (binding,) in rows:
            if binding is None:
                raise ResearchError("not_found", "Execution does not exist")
            status, version = json.loads(binding)
            if status not in {"finished", "rejected"}:
                if version is None:
                    raise ResearchError("binding_unavailable", "Execution does not identify its original configuration")
                versions.add(version)
        return versions

    def recovery_executions(self, *, startup=False):
        predicate = RESTARTED_EXECUTIONS if startup else PENDING_EXECUTION_WORK
        index = "local_restart_executions" if startup else "local_pending_execution_work"
        with self.lock:
            return [(key, json.loads(value)) for key, value in self.db.execute(
                f"SELECT key,value FROM local INDEXED BY {index} WHERE {predicate} ORDER BY key"
            )]

    def stopped_instances_holding_slots(self, node_id, inline_slots):
        """Find old local closures that still have a confirmed shared slot."""
        with self.read_view() as db:
            rows = db.execute("""SELECT i.key,i.value FROM shared AS s INDEXED BY control_slot_node
                JOIN local AS i ON i.namespace='instances' AND i.key=substr(s.key,?)
                WHERE s.key GLOB 'control/slots/*' AND json_extract(s.value,'$.node_id')=?
                  AND json_extract(i.value,'$.status')='closed'
                  AND json_extract(i.value,'$.close_mode')='immediate'
                  AND json_extract(i.value,'$.current_execution') IS NULL
                  AND json_extract(i.value,'$.pending_release') IS NULL""",
                (len("control/slots/") + 1, node_id))
            stopped = [json.loads(value) for key, value in rows if key not in inline_slots]
            legacy = {key for key, slot in inline_slots.items() if slot["node_id"] == node_id}
            for _, raw in self.selected_local_rows(db, "instances", legacy):
                instance = json.loads(raw)
                if (instance["status"] == "closed" and instance.get("close_mode") == "immediate"
                        and not instance.get("current_execution") and not instance.get("pending_release")):
                    stopped.append(instance)
            return stopped

    def list_local(self, namespace):
        with self.lock:
            return {
                r["key"]: json.loads(r["value"])
                for r in self.db.execute(
                    "SELECT key,value FROM local WHERE namespace=?", (namespace,)
                )
            }

    @staticmethod
    def selected_local_rows(db, namespace, keys):
        """Read only matching values, even when most stored keys belong to old members."""
        if not keys:
            return
        if len(keys) > 128 and db.execute(
                "SELECT 1 FROM local WHERE namespace=? LIMIT 1 OFFSET ?",(namespace,len(keys))).fetchone() is None:
            candidates = (row[0] for row in db.execute("SELECT key FROM local WHERE namespace=?",(namespace,))
                          if row[0] in keys)
        else:
            candidates = iter(keys)
        while batch := list(islice(candidates,128)):
            marks = ",".join("?" for _ in batch)
            yield from db.execute(f"SELECT key,value FROM local WHERE namespace=? AND key IN ({marks})",
                                  (namespace,*batch))

    def local_for_keys(self, namespace, keys):
        with self.lock:
            return {key:json.loads(raw) for key,raw in self.selected_local_rows(self.db,namespace,keys)}

    def has_shared(self, key):
        with self.lock:
            return self.db.execute("SELECT 1 FROM shared WHERE key=?",(key,)).fetchone() is not None

    def get_shared(self, key, default=None):
        with self.lock:
            row = self.db.execute(
                "SELECT value FROM shared WHERE key=?", (key,)
            ).fetchone()
            return json.loads(row[0]) if row else copy.deepcopy(default)

    def protocol_head_summary(self):
        """Read the committed boundary without decoding its potentially large certificate."""
        with self.lock:
            row = self.db.execute("""SELECT json_extract(value,'$.position') AS position,
                json_extract(value,'$.hash') AS hash,json_extract(value,'$.state_digest') AS state_digest
                FROM shared INDEXED BY protocol_head_summary WHERE key='protocol_head'""").fetchone()
            return dict(row) if row is not None else {"position": 0, "hash": "genesis", "state_digest": None}

    def decision_json_page(self, start, end, byte_budget, single_fits):
        """Read consecutive decisions within the wire budget, stopping at a missing position."""
        if end < start:
            return
        # Position keys are decimal strings. Look each one up through the local
        # primary key and order the small set of row IDs numerically.
        query = """WITH RECURSIVE positions(p) AS (
            SELECT ? UNION ALL SELECT p+1 FROM positions WHERE p<?
        ) SELECT l.rowid FROM positions LEFT JOIN local l
            ON l.namespace='protocol_decisions' AND l.key=CAST(p AS TEXT) ORDER BY p"""
        used = 0
        with self.lock, contextlib.closing(self.db.execute(query,(start,end))) as rows:
            for (rowid,) in rows:
                if rowid is None:
                    return
                # An incremental read exposes the stored byte length without
                # copying an oversized next decision into Python to discard it.
                with self.db.blobopen("local","value",rowid,readonly=True) as stored:
                    data = None
                    size = len(stored)
                    if self._text_encoding != "UTF-8":
                        remaining = byte_budget - used
                        if used and 3 * size > 2 * remaining:
                            # UTF-8 uses between half and three halves of the bytes
                            # of a well-formed UTF-16 string. Count the uncertain cases
                            # in chunks before allocating the complete wire body.
                            if size > 2 * remaining:
                                return
                            decoder = codecs.getincrementaldecoder(self._text_encoding)()
                            while chunk := stored.read(32 * 1024):
                                remaining -= len(decoder.decode(chunk).encode("utf-8"))
                                if remaining < 0:
                                    return
                            if len(decoder.decode(b"", final=True).encode("utf-8")) > remaining:
                                return
                            stored.seek(0)
                        data = stored.read().decode(self._text_encoding).encode("utf-8")
                        size = len(data)
                    if used + size > byte_budget and (used or not single_fits(size)):
                        return
                    if data is None:
                        data = stored.read()
                used += size
                yield data
                if used >= byte_budget:
                    return

    def shared_content_referenced(self, sha):
        with self.lock:
            return self.db.execute(
                "SELECT 1 FROM records WHERE owner='shared' AND json_extract(body,'$.content_ref.sha256')=? LIMIT 1",
                (sha,),
            ).fetchone() is not None

    def shared_content_size(self, sha):
        with self.lock:
            row = self.db.execute("""SELECT json_extract(body,'$.content_ref.size') FROM records
                WHERE owner='shared' AND json_extract(body,'$.content_ref.sha256')=? LIMIT 1""",(sha,)).fetchone()
            return row[0] if row else None

    def shared_content_matches(self, sha, size):
        with self.lock:
            return self.db.execute("""SELECT 1 FROM records WHERE owner='shared'
                AND json_extract(body,'$.content_ref.sha256')=? AND json_extract(body,'$.content_ref.size')=?
                LIMIT 1""",(sha,size)).fetchone() is not None

    def checkpoint_content_needed(self, position, ref):
        """After a newer commit, check the reference and the log position in one SQLite read."""
        with self.lock:
            row = self.db.execute("""SELECT CASE WHEN coalesce((
                SELECT json_extract(value,'$.position') FROM shared INDEXED BY protocol_head_summary
                WHERE key='protocol_head'),0) <= ? THEN 1 ELSE EXISTS (
                SELECT 1 FROM records WHERE owner='shared' AND json_extract(body,'$.content_ref.sha256')=?
                    AND json_extract(body,'$.content_ref.size')=?) END""", (position,ref["sha256"],ref["size"])).fetchone()
            return bool(row[0])

    def _hydrate_trigger_queue(self):
        """Populate only open role entries from the authoritative event and source."""
        self.db.execute("""UPDATE open_trigger_roles SET (material,source_id,source_state) = (
            SELECT json_extract(s.value,'$.source.material'),json_extract(s.value,'$.source.id'),
                   json_extract(s.value,'$.source_state') FROM shared s WHERE s.key=open_trigger_roles.event_key)""")
        self.db.execute("""UPDATE open_trigger_roles SET source_time = (
            SELECT coalesce(json_extract(r.body,'$.created_at'),'') FROM records r
            WHERE r.material=open_trigger_roles.material AND r.owner='shared' AND r.id=open_trigger_roles.source_id
            AND json_extract(r.body,'$.record_state')=open_trigger_roles.source_state)""")

    def _prepare_instance_numbers(self):
        # Numbers belong to local instances, including closed ones. Allocate in the
        # same transaction as insertion; ordinary status updates never renumber them.
        with self.transaction():
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instance_numbers'").fetchone():
                return
            self.db.execute("""CREATE TABLE instance_numbers(
                instance_id TEXT PRIMARY KEY, role_id TEXT NOT NULL, number INTEGER NOT NULL,
                UNIQUE(role_id, number))""")
            self.db.execute("""INSERT INTO instance_numbers
                SELECT key, json_extract(value,'$.role_id'),
                       row_number() OVER (PARTITION BY json_extract(value,'$.role_id')
                           ORDER BY json_extract(value,'$.slot') IS NULL, coalesce(json_extract(value,'$.created_at'),''), key)
                FROM local WHERE namespace='instances' AND json_type(value,'$.role_id')='text'""")
            self.db.execute("""CREATE TRIGGER number_new_instance AFTER INSERT ON local
                WHEN NEW.namespace='instances' AND json_type(NEW.value,'$.role_id')='text'
                BEGIN
                    INSERT INTO instance_numbers(instance_id,role_id,number)
                    SELECT NEW.key,json_extract(NEW.value,'$.role_id'),coalesce(max(number),0)+1
                    FROM instance_numbers WHERE role_id=json_extract(NEW.value,'$.role_id')
                    ON CONFLICT(instance_id) DO NOTHING;
                END""")

    def _prepare_trigger_queue(self):
        with self.transaction():
            if not any(col["name"] == "source_time" for col in self.db.execute("PRAGMA main.table_info(open_trigger_roles)")):
                for field in ("material","source_id","source_state","source_time"):
                    self.db.execute(f"ALTER TABLE main.open_trigger_roles ADD COLUMN {field} TEXT")
                self._hydrate_trigger_queue()
            self.db.execute("DROP INDEX IF EXISTS open_trigger_role")
            self.db.execute("""CREATE INDEX IF NOT EXISTS open_trigger_queue
                ON open_trigger_roles(role,source_time,event_key) WHERE source_time IS NOT NULL""")
            self.db.execute("CREATE INDEX IF NOT EXISTS open_trigger_source ON open_trigger_roles(material,source_id)")
            # A source can arrive after its event on import, change lifecycle state, or
            # be removed during restore. Maintain the local ordering inside the same transaction.
            refresh = """UPDATE open_trigger_roles SET source_time=CASE WHEN source_state=json_extract(NEW.body,'$.record_state')
                THEN coalesce(json_extract(NEW.body,'$.created_at'),'') END WHERE material=NEW.material AND source_id=NEW.id;"""
            clear = "UPDATE open_trigger_roles SET source_time=NULL WHERE material=OLD.material AND source_id=OLD.id;"
            self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS trigger_source_insert AFTER INSERT ON records
                WHEN NEW.owner='shared' BEGIN {refresh} END""")
            self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS trigger_source_delete AFTER DELETE ON records
                WHEN OLD.owner='shared' BEGIN {clear} END""")
            self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS trigger_source_move AFTER UPDATE ON records
                WHEN OLD.owner='shared' AND (OLD.owner,OLD.material,OLD.id)<>(NEW.owner,NEW.material,NEW.id)
                BEGIN {clear} END""")
            self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS trigger_source_update AFTER UPDATE ON records
                WHEN NEW.owner='shared' AND EXISTS(SELECT 1 FROM open_trigger_roles WHERE material=NEW.material AND source_id=NEW.id)
                AND ((OLD.owner,OLD.material,OLD.id)<>(NEW.owner,NEW.material,NEW.id)
                     OR json_extract(OLD.body,'$.record_state') IS NOT json_extract(NEW.body,'$.record_state')
                     OR json_extract(OLD.body,'$.created_at') IS NOT json_extract(NEW.body,'$.created_at'))
                BEGIN {refresh} END""")

    @staticmethod
    def _open_event_roles(event):
        if event.get("superseded"):
            return []
        closed = event.get("closed", {}).keys() | event.get("results", {}).keys()
        return [role for role, total in event["roles"].items()
                if (slots := range(total)) and (not closed or any(f"{role}:{index}" not in closed for index in slots))]

    def _index_trigger(self, key, event):
        self.db.execute("DELETE FROM open_trigger_roles WHERE event_key=?", (key,))
        roles = self._open_event_roles(event)
        if not roles:
            return
        ref = event["source"]
        state = event["source_state"]
        source = self.db.execute("""SELECT coalesce(json_extract(body,'$.created_at'),'') FROM records
            WHERE owner='shared' AND material=? AND id=? AND json_extract(body,'$.record_state')=?""",
                                 (ref["material"],ref["id"],state)).fetchone()
        self.db.executemany("""INSERT INTO open_trigger_roles(event_key,role,material,source_id,source_state,source_time)
                               VALUES(?,?,?,?,?,?)""",
                            ((key,r,ref["material"],ref["id"],state,source[0] if source else None) for r in roles))

    def _index_trigger_batch(self, events):
        self.db.execute("DELETE FROM open_trigger_roles WHERE event_key IN ("
                        + ",".join("?" for _ in events) + ")", tuple(events))
        roles = ((key, role, event["source"]["material"], event["source"]["id"], event["source_state"])
                 for key, event in events.items() for role in self._open_event_roles(event))
        while batch := list(islice(roles, SHARED_WRITE_BATCH)):
            values = ",".join("(?,?,?,?,?)" for _ in batch)
            self.db.execute(f"""WITH pending(event_key,role,material,source_id,source_state) AS (VALUES {values})
                INSERT INTO open_trigger_roles(event_key,role,material,source_id,source_state,source_time)
                SELECT p.*, CASE WHEN r.id IS NOT NULL THEN coalesce(json_extract(r.body,'$.created_at'),'') END
                FROM pending p LEFT JOIN records r ON r.owner='shared' AND r.material=p.material AND r.id=p.source_id
                    AND json_extract(r.body,'$.record_state')=p.source_state""", tuple(v for row in batch for v in row))

    def _changed_shared_batches(self, updates):
        # Trigger identities are hashes. Visiting keys in index order avoids
        # churning the shared and event indexes in record insertion order.
        keys = iter(sorted(updates))
        while batch := tuple(islice(keys, SHARED_WRITE_BATCH)):
            marks = ",".join("?" for _ in batch)
            prior = dict(self.db.execute(f"SELECT key,value FROM shared WHERE key IN ({marks})", batch))
            changes = []
            for key in batch:
                value = updates[key]
                encoded = canonical_json(value)
                previous = prior.get(key)
                if previous != encoded:
                    changes.append((key, value, encoded, previous))
            if changes:
                yield changes

    @staticmethod
    def _shared_change_delta(key, encoded, previous):
        if key == "protocol_head":
            return 0
        # The value already has canonical JSON. Embed it in the same sorted
        # row envelope used by iter_shared_rows() without encoding it again.
        prefix = '{"key":' + canonical_json(key) + ',"table":"shared","value":'
        delta = int.from_bytes(hashlib.sha256((prefix + encoded + "}").encode()).digest(), "big")
        if previous is not None:
            # Old files may contain JSON spelling that predates canonical storage.
            old = canonical_json(json.loads(previous))
            delta -= int.from_bytes(hashlib.sha256((prefix + old + "}").encode()).digest(), "big")
        return delta

    @contextlib.contextmanager
    def _shared_batch_cache(self, count):
        previous = None
        if count >= LARGE_SHARED_WRITE_KEYS:
            setting = self.db.execute("PRAGMA main.cache_size").fetchone()[0]
            # SQLite reports either KiB (negative) or a positive page count.
            budget = -setting if setting < 0 else (
                setting * self.db.execute("PRAGMA main.page_size").fetchone()[0] // 1024
            )
            if budget < LARGE_SHARED_WRITE_CACHE_KIB:
                self.db.execute(f"PRAGMA main.cache_size=-{LARGE_SHARED_WRITE_CACHE_KIB}")
                previous = setting
        try:
            yield
        finally:
            if previous is not None:
                self.db.execute(f"PRAGMA main.cache_size={previous}")

    def put_shared_batch(self, updates):
        """Apply many shared effects and update their derived state atomically."""
        # Ordinary writes usually only have a small control delta.
        if len(updates) < 16:
            for key, value in updates.items():
                self.put_shared(key, value)
            return
        # Broad trigger pages revisit the same index pages across many SQL chunks.
        # Keep the temporary budget on the writer and restore it before releasing the lock.
        with self.lock, self._shared_batch_cache(len(updates)), self.transaction(savepoint=True):
            delta = 0
            for changes in self._changed_shared_batches(updates):
                values = ",".join("(?,?)" for _ in changes)
                self.db.execute(f"""INSERT INTO shared VALUES {values} ON CONFLICT(key) DO UPDATE
                    SET value=excluded.value""", tuple(v for key, _, encoded, _ in changes for v in (key, encoded)))
                delta += sum(self._shared_change_delta(key, encoded, previous)
                             for key, _, encoded, previous in changes)
                events = {key:value for key, value, _, _ in changes if key.startswith("control/trigger_events/")}
                if events:
                    self._index_trigger_batch(events)
            if delta:
                self._add_fingerprint(delta)

    def shared_digest_with_updates(self, updates):
        """Read the exact prospective fingerprint for a shared-only upsert."""
        with self.transaction(immediate=False):
            delta = sum(self._shared_change_delta(key, encoded, previous)
                        for changes in self._changed_shared_batches(updates)
                        for key, _, encoded, previous in changes)
            return self._shared_digest(self._fingerprint_value(delta))

    def put_shared(self, key, value):
        encoded = canonical_json(value)
        with self.transaction():
            if key != "protocol_head":
                prior = self.db.execute("SELECT value FROM shared WHERE key=?", (key,)).fetchone()
                if prior and prior[0] == encoded:
                    return
                self._add_fingerprint(self._shared_change_delta(key, encoded, prior[0] if prior else None))
            self.db.execute("""INSERT INTO shared VALUES(?,?) ON CONFLICT(key) DO UPDATE
                SET value=excluded.value WHERE shared.value<>excluded.value""", (key, encoded))
            if key.startswith("control/trigger_events/"):
                self._index_trigger(key, value)

    def delete_shared(self, key):
        with self.transaction():
            if key == "protocol_head":
                self.db.execute("DELETE FROM shared WHERE key=?", (key,))
                return
            old = self.get_shared(key)
            if self.db.execute("DELETE FROM shared WHERE key=?", (key,)).rowcount:
                self._adjust_fingerprint({"table":"shared", "key":key, "value":old}, None)
                if key.startswith("control/trigger_events/"):
                    self.db.execute("DELETE FROM open_trigger_roles WHERE event_key=?", (key,))

    def record_revision(self, material, record_id, owner):
        with self.lock:
            row = self.db.execute("SELECT revision FROM records WHERE material=? AND owner=? AND id=?",
                                  (material, owner, record_id)).fetchone()
        return row[0] if row else None

    def attachment_edit_target(self, material, record_id, revision, action, proposal_revision):
        """An explicit replacement/revision can use its file only on this live target."""
        if type(revision) is not int or not 0 < revision < 2**63:
            return False
        with self.lock:
            row = self.db.execute("""SELECT json_extract(body,'$.record_state'),json_extract(body,'$.proposal_revision')
                FROM records WHERE material=? AND owner='shared' AND id=? AND revision=?""",
                                  (material,record_id,revision)).fetchone()
        if row is None:
            return False
        if action == "propose":
            return row[0] == "proposal" and type(proposal_revision) is int and row[1] == proposal_revision
        return row[0] == "active"

    def attachment_repair_after(self, sha):
        with self.lock:
            row = self.db.execute("SELECT last_member FROM attachment_repair_routes WHERE sha=?", (sha,)).fetchone()
            return row[0] if row else None

    def record_attachment_repair(self, sha, last_member):
        with self.transaction():
            if last_member is None:
                self.db.execute("DELETE FROM attachment_repair_routes WHERE sha=?", (sha,))
                return
            # A replaced hint receives a new rowid. Reclaim the oldest failed file
            # if the bounded set is full; eviction simply restarts that file's scan.
            self.db.execute("INSERT OR REPLACE INTO attachment_repair_routes VALUES(?,?)", (sha,last_member))
            self.db.execute("""DELETE FROM attachment_repair_routes WHERE rowid=(SELECT min(rowid) FROM attachment_repair_routes)
                AND (SELECT count(*) FROM attachment_repair_routes)>4096""")

    def shared_attachment(self, material, record_id, revision, record_state):
        """Look up an inherited attachment only on the addressed, still-current version."""
        if not isinstance(record_id, str) or not isinstance(material, str) or type(revision) is not int or not 0 < revision < 2**63:
            return None
        with self.lock:
            row = self.db.execute("""SELECT json_extract(body,'$.content_ref') FROM records INDEXED BY shared_attached_records
                WHERE material=? AND id=? AND revision=? AND owner='shared'
                AND json_extract(body,'$.content_ref.sha256') IS NOT NULL AND json_extract(body,'$.record_state')=?""",
                (material, record_id, revision, record_state)).fetchone()
        return json.loads(row[0]) if row else None

    def get_record(self, material, record_id, owner="shared"):
        with self.lock:
            row = self.db.execute(
                "SELECT body,revision FROM records WHERE material=? AND owner=? AND id=?",
                (material, owner, record_id),
            ).fetchone()
            if not row:
                return None
            value = json.loads(row["body"])
            value["_revision"] = row["revision"]
            return value

    def list_records(self, material, owner="shared"):
        with self.lock:
            rows = self.db.execute(
                "SELECT body,revision FROM records WHERE material=? AND owner=? ORDER BY id",
                (material, owner),
            )
            result = []
            for row in rows:
                value = json.loads(row["body"])
                value["_revision"] = row["revision"]
                result.append(value)
            return result

    def local_append(self, material, record_id):
        row = self.db.execute(
            """SELECT json_extract(l.value,'$.record') FROM local AS l JOIN operations AS o
               ON o.id=l.key WHERE l.namespace='network_outbox' AND o.receipt IS NULL
               AND json_extract(l.value,'$.material')=? AND json_extract(l.value,'$.record.id')=?""",
            (material, record_id),
        ).fetchone()
        if row:
            return {**json.loads(row[0]), "_revision": 0}

    def iter_records(self, material, owner="shared", sort=None, *, include_local=False, record_id=None, record_ids=None,
                     numeric_fields=None, with_body=False):
        terms = []
        params = [material, owner]
        source = "SELECT id,body,revision FROM records WHERE material=? AND owner=?"
        id_test, id_params = "", []
        if record_id is not None:
            if record_ids is not None and record_id not in record_ids:
                return
            record_ids = (record_id,)
        if record_ids is not None:
            if not record_ids:
                return
            if len(record_ids) == 1:
                id_test, id_params = "=?", [next(iter(record_ids))]
            else:
                id_test, id_params = " IN (SELECT value FROM json_each(?))", [canonical_json(list(record_ids))]
        if id_test:
            source += " AND id" + id_test
            params.extend(id_params)
        if include_local and owner == "shared":
            source += """ UNION ALL SELECT json_extract(l.value,'$.record.id') AS id,
                json_extract(l.value,'$.record') AS body,0 AS revision
                FROM local AS l JOIN operations AS o ON o.id=l.key WHERE l.namespace='network_outbox'
                AND o.receipt IS NULL AND json_extract(l.value,'$.material')=?"""
            params.append(material)
            if id_test:
                source += " AND json_extract(l.value,'$.record.id')" + id_test
                params.extend(id_params)
        projections, paths, ranks = [], [], []
        for spec in sort or [{"field": "id", "direction": "asc"}]:
            direction = spec.get("direction", "asc")
            if direction not in ("asc", "desc"):
                raise ResearchError("invalid_query", "Invalid sort direction")
            if spec["field"] == "id":
                terms.append("id " + direction.upper())
            else:
                # Field paths use literal dot-separated keys, like get_path().
                # Never reinterpret brackets or quotes as JSON-path operators.
                field = spec["field"]
                index = len(projections)
                column = f"sort_{index}"
                path = "$" + "".join("." + canonical_json(part) for part in field.split("."))
                paths.append(path)
                projections.append(f"json_extract(body,?) AS {column}")
                exact = field.startswith("domain.") if numeric_fields is None else field in numeric_fields
                if not exact:
                    terms.append(column + " " + direction.upper())
                    continue
                # Parse the stored literal when JSON1 returned a rounded REAL.
                # Ordinary int64s, missing values, and text retain native ordering.
                raw, rank = f"num_{index}", f"rank_{index}"
                if sqlite3.sqlite_version_info >= (3,38,0):
                    projections.append(f"(body -> ?) AS {raw}")
                    paths.append(path)
                else:
                    projections.append(f"number_literal(body,?) AS {raw}")
                    paths.append(field)
                ranks.append(f"CASE WHEN typeof({column})='real' THEN number_bucket({raw}) ELSE {column} END AS {rank}")
                terms.append(rank + " " + direction.upper())
                terms.append(f"CASE WHEN {rank} IN ({INT64_LOW},{INT64_HIGH}) THEN {raw} END"
                             f" COLLATE exact_json_number {direction.upper()}")
        if projections:
            source = "SELECT *, " + ",".join(projections) + " FROM (" + source + ")"
        if ranks:
            source = "SELECT *, " + ",".join(ranks) + " FROM (" + source + ")"
        if sort and all(spec["field"] != "id" for spec in sort):
            # Replicas can insert the same records in a different physical order.
            terms.append("id ASC")
        sql = "SELECT body,revision FROM (" + source + ") ORDER BY " + ",".join(terms)
        for row in self.db.execute(sql, [*paths,*params]):
            value = json.loads(row["body"])
            value["_revision"] = row["revision"]
            yield (value, row["body"]) if with_body else value

    def undelivered_messages(self, owner, node, instance):
        # Preserve the node's original operation order even when a checkpoint rewrites
        # record rows. Old imported records without operation evidence use local row order.
        rows = self.db.execute("""
            SELECT r.body,r.revision FROM pending_round_messages q
            CROSS JOIN records r ON r.material='user_messages' AND r.owner=q.owner AND r.id=q.id
            WHERE q.owner=? AND q.target_node=? AND q.target_instance=?
            ORDER BY (SELECT min(o.rowid) FROM operations o INDEXED BY message_creation_order
                      WHERE json_extract(o.command,'$.args.material')='user_messages'
                        AND json_extract(o.receipt,'$.status')='committed' AND json_extract(o.command,'$.record_id')=r.id),
                     r.rowid""", (owner,node,instance))
        for body, revision in rows:
            yield {**json.loads(body), "_revision":revision}

    def iter_selected_records(self, material, owner, ids):
        """Return committed records in the same ID order as a full export."""
        keys = sorted(set(ids))
        for start in range(0, len(keys), 256):
            batch = keys[start:start+256]
            placeholders = ",".join("?" for _ in batch)
            rows = self.db.execute(
                "SELECT body,revision FROM records WHERE material=? AND owner=? "
                f"AND id IN ({placeholders}) ORDER BY id", (material,owner,*batch))
            for body, revision in rows:
                record = json.loads(body)
                record["_revision"] = revision
                yield record

    def put_record(self, material, owner, value):
        body = copy.deepcopy(value)
        body.pop("_revision", None)
        with self.transaction():
            previous = self.db.execute(
                "SELECT * FROM records WHERE material=? AND owner=? AND id=?",
                (material, owner, body["id"]),
            ).fetchone()
            if owner == "shared":
                new = {
                    "material": material,
                    "owner": owner,
                    "id": body["id"],
                    "body": canonical_json(body),
                    "revision": previous["revision"] + 1 if previous else 1,
                }
                self._adjust_fingerprint(
                    {"table": "records", "row": dict(previous)} if previous else None,
                    {"table": "records", "row": new},
                )
            self.db.execute(
                "INSERT INTO records VALUES(?,?,?,?,1) ON CONFLICT(material,owner,id) DO UPDATE SET body=excluded.body,revision=records.revision+1",
                (material, owner, body["id"], canonical_json(body)),
            )

    def delete_private(self, instance_id):
        if not instance_id or instance_id == "shared" or instance_id.startswith("node:"):
            raise ResearchError(
                "invalid_owner", "Shared state is not an instance-private partition"
            )
        with self.transaction():
            self.db.execute("DELETE FROM records WHERE owner=?", (instance_id,))

    @staticmethod
    def _receipt(op_id, encoded):
        if encoded is None:
            return None
        receipt = json.loads(encoded)
        if not isinstance(receipt, dict) or not isinstance(op_id, str) or receipt.get("operation_id") != op_id:
            raise ResearchError("receipt_mismatch", "Stored receipt belongs to a different operation")
        return receipt

    def has_misbound_receipts(self):
        with self.lock:
            return self.db.execute(
                f"SELECT 1 FROM operations WHERE {MISBOUND_RECEIPT} LIMIT 1"
            ).fetchone() is not None

    def has_multiple_shared_receipts(self):
        with self.lock:
            return self.db.execute(
                f"SELECT 1 FROM operations WHERE {SHARED_RECEIPTS} LIMIT 1 OFFSET 1"
            ).fetchone() is not None

    def register_operation(self, op_id, command):
        command_hash = digest(command)
        with self.transaction():
            row = self.db.execute(
                "SELECT digest,receipt FROM operations WHERE id=?", (op_id,)
            ).fetchone()
            if row:
                if row["digest"] != command_hash:
                    raise ResearchError(
                        "operation_conflict", "Operation ID has different content"
                    )
                return self._receipt(op_id, row["receipt"])
            self.db.execute(
                "INSERT INTO operations VALUES(?,?,?,NULL)",
                (op_id, command_hash, canonical_json(command)),
            )
            return None

    def note_deferred_draft(self, op_id, code):
        with self.transaction():
            self.db.execute("""UPDATE local SET value=json_set(value,'$.last_deferred_code',?)
                WHERE namespace='network_outbox' AND key=? AND json_extract(value,'$.last_deferred_code') IS NOT ?""",
                (code, op_id, code))

    def pending_network_operations(self, readable_materials):
        """Return each visible original operation and its local delivery diagnostic together."""
        with self.lock:
            rows = self.db.execute("""SELECT o.id, o.digest, o.command, o.receipt,
                    json_extract(q.value,'$.last_deferred_code') AS code
                FROM local q JOIN operations o ON o.id=q.key
                WHERE q.namespace='network_outbox' AND (json_extract(o.command,'$.kind') IS NOT 'state'
                    OR json_extract(o.command,'$.args.material') IN (SELECT value FROM json_each(?)))
                ORDER BY q.key""", (canonical_json(list(readable_materials)),))
            items = []
            for key, command_hash, command, receipt, code in rows:
                item = {"id":key, "digest":command_hash, "command":json.loads(command), "receipt":self._receipt(key, receipt)}
                if code:
                    item["last_deferred_code"] = code
                items.append(item)
            return items

    def operation_receipt(self, op_id):
        with self.lock:
            row = self.db.execute("SELECT receipt FROM operations WHERE id=?", (op_id,)).fetchone()
            return self._receipt(op_id, row[0]) if row else None

    def host_message_receipts(self, execution_id, owner, message_id=None):
        with self.lock:
            table = "local q" if message_id is not None else "local q INDEXED BY immediate_message_pending"
            rows = self.db.execute(f"""
                SELECT q.key,o.receipt FROM {table}
                JOIN operations o ON o.id=q.key WHERE q.namespace='immediate_messages'
                  AND json_extract(q.value,'$.status') IN ('saving','queued')
                  AND json_extract(q.value,'$.execution_id')=? AND json_extract(q.value,'$.owner')=?
                  AND o.receipt IS NOT NULL"""
                + (" AND q.key=?" if message_id is not None else "") + " ORDER BY q.rowid",
                (execution_id,owner,message_id) if message_id is not None else (execution_id,owner))
            return [(key,self._receipt(key,receipt)) for key,receipt in rows]

    def _prepare_direct_messages(self):
        with self.transaction():
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='direct_message_update_bound_receipt'").fetchone():
                return
            self.db.execute("DROP TRIGGER IF EXISTS direct_message_insert_receipt")
            self.db.execute("DROP TRIGGER IF EXISTS direct_message_update_receipt")
            # A legacy trigger could mark a numeric-looking ID ready or rejected. Preserve
            # any actual delivery, and return unsettled local or hosted messages to their own queues.
            self.db.execute(f"""UPDATE local SET value=json_set(value,'$.status',
                    CASE substr(json_extract(value,'$.owner'),1,5) WHEN 'host_' THEN 'queued' ELSE 'awaiting_commit' END)
                WHERE namespace='immediate_messages' AND key IN (SELECT id FROM operations WHERE {MISBOUND_RECEIPT})
                    AND json_extract(value,'$.status') IN ('ready','rejected')""")
            # Earlier nodes used 'ready' before the operation had a final receipt.
            self.db.execute(f"""UPDATE local INDEXED BY direct_message_ready SET value=json_set(value,'$.status','awaiting_commit')
                WHERE namespace='immediate_messages' AND json_extract(value,'$.status')='ready'
                  AND NOT EXISTS(SELECT 1 FROM operations o WHERE o.id=local.key
                    AND {_receipt_matches_id('o.receipt','o.id')}
                    AND json_extract(o.receipt,'$.status') IN ('committed','rejected'))""")
            for change, event in (("insert","INSERT"),("update","UPDATE OF receipt")):
                self.db.execute(f"""CREATE TRIGGER direct_message_{change}_bound_receipt AFTER {event} ON operations
                    WHEN NEW.receipt IS NOT NULL BEGIN
                    UPDATE local SET value=json_set(value,'$.status',CASE json_extract(NEW.receipt,'$.status')
                        WHEN 'committed' THEN 'ready' WHEN 'rejected' THEN 'rejected' ELSE 'awaiting_commit' END)
                    WHERE namespace='immediate_messages' AND key=NEW.id AND json_extract(value,'$.status')='awaiting_commit'
                      AND {_receipt_matches_id('NEW.receipt','NEW.id')};
                    END""")

    def _prepare_round_messages(self):
        # Local derived state, maintained when either the message or its receipt
        # changes. Checkpoints still contain the original records and evidence.
        with self.transaction():
            self.db.execute("DROP INDEX IF EXISTS round_message_targets")
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_round_messages'").fetchone():
                return
            self.db.execute("""CREATE TABLE pending_round_messages(
                id TEXT NOT NULL, owner TEXT NOT NULL, target_node TEXT NOT NULL, target_instance TEXT NOT NULL,
                PRIMARY KEY(id,owner)) WITHOUT ROWID""")
            self.db.execute("CREATE INDEX pending_round_message_targets ON pending_round_messages(owner,target_node,target_instance)")
            def enqueue(row, source=""):
                return f"""INSERT INTO pending_round_messages
                    SELECT {row}.id,{row}.owner,json_extract({row}.body,'$.domain.target_node_id'),
                           json_extract({row}.body,'$.domain.target_instance_id')
                    {source} WHERE {row}.material='user_messages'
                      AND json_extract({row}.body,'$.record_state')='active'
                      AND json_extract({row}.body,'$.domain.delivery_mode')='next_round'
                      AND json_type({row}.body,'$.domain.target_node_id')='text'
                      AND json_type({row}.body,'$.domain.target_instance_id')='text'
                      AND NOT EXISTS(SELECT 1 FROM local d WHERE d.namespace='message_deliveries' AND d.key={row}.id)"""

            existing = enqueue("r", "FROM records r")
            new = enqueue("NEW")
            self.db.execute(existing)
            self.db.execute(f"""CREATE TRIGGER pending_round_message_insert AFTER INSERT ON records
                WHEN NEW.material='user_messages' BEGIN
                    {new};
                END""")
            self.db.execute("""CREATE TRIGGER pending_round_message_delete AFTER DELETE ON records
                WHEN OLD.material='user_messages' BEGIN
                    DELETE FROM pending_round_messages WHERE id=OLD.id AND owner=OLD.owner;
                END""")
            self.db.execute(f"""CREATE TRIGGER pending_round_message_update AFTER UPDATE OF material,owner,id,body ON records
                WHEN OLD.material='user_messages' OR NEW.material='user_messages' BEGIN
                    DELETE FROM pending_round_messages WHERE OLD.material='user_messages' AND id=OLD.id AND owner=OLD.owner;
                    {new};
                END""")
            self.db.execute("""CREATE TRIGGER pending_round_message_delivered AFTER INSERT ON local
                WHEN NEW.namespace='message_deliveries' BEGIN
                    DELETE FROM pending_round_messages WHERE id=NEW.key;
                END""")
            self.db.execute(f"""CREATE TRIGGER pending_round_message_delivery_deleted AFTER DELETE ON local
                WHEN OLD.namespace='message_deliveries' BEGIN {existing} AND r.id=OLD.key; END""")
            self.db.execute(f"""CREATE TRIGGER pending_round_message_delivery_moved AFTER UPDATE OF namespace,key ON local
                WHEN OLD.namespace='message_deliveries' OR NEW.namespace='message_deliveries' BEGIN
                    {existing} AND OLD.namespace='message_deliveries' AND r.id=OLD.key;
                    DELETE FROM pending_round_messages WHERE NEW.namespace='message_deliveries' AND id=NEW.key;
                END""")

    def direct_message_executions(self, after, until, limit):
        source = """FROM local INDEXED BY direct_message_ready
                    WHERE namespace='immediate_messages' AND json_extract(value,'$.status')='ready'"""
        eid = "json_extract(value,'$.execution_id')"
        with self.lock:
            if until is None:
                last = self.db.execute(f"SELECT {eid} {source} ORDER BY {eid} DESC LIMIT 1").fetchone()
                if last is None:
                    return [], None
                until = last[0]
            executions = []
            # Seek directly past the current execution even when it has a long backlog.
            while len(executions) < limit and after < until:
                row = self.db.execute(f"SELECT {eid} {source} AND {eid}>? AND {eid}<=? ORDER BY {eid} LIMIT 1",
                                      (after,until)).fetchone()
                if not row:
                    until = after
                    break
                after = row[0]
                executions.append(after)
            return executions, until

    def confirmed_direct_messages(self, execution_id, limit):
        with self.lock:
            rows = self.db.execute("""
                SELECT q.key,q.value,o.receipt FROM local q INDEXED BY direct_message_ready
                JOIN operations o ON o.id=q.key WHERE q.namespace='immediate_messages'
                  AND json_extract(q.value,'$.status')='ready' AND json_extract(q.value,'$.execution_id')=?
                  AND o.receipt IS NOT NULL ORDER BY q.rowid LIMIT ?""",(execution_id,limit))
            return [(json.loads(value), self._receipt(key,receipt)) for key,value,receipt in rows]

    def missing_drafts(self, operation_ids):
        """Filter one peer manifest by local keys and final receipts, in advertised order."""
        ordered = list(dict.fromkeys(operation_ids))
        if not ordered:
            return []
        placeholders = ",".join("?" for _ in ordered)
        with self.lock:
            known = {r[0] for r in self.db.execute(
                f"SELECT key FROM local WHERE namespace='network_outbox' AND key IN ({placeholders})", ordered)}
            known.update(key for key, receipt in self.db.execute(
                f"SELECT id,receipt FROM operations WHERE id IN ({placeholders}) AND receipt IS NOT NULL", ordered)
                         if self._receipt(key, receipt))
        return [key for key in ordered if key not in known]

    def queued_draft_json(self, operation_id):
        # Look up the queue row by ID, then test its type in the existing partial
        # index. The queue's second copy of a large research record stays unread.
        with self.lock:
            row = self.db.execute("""SELECT o.command FROM operations o WHERE o.id=? AND o.receipt IS NULL AND EXISTS (
                SELECT 1 FROM local d INDEXED BY network_draft_order WHERE d.namespace='network_outbox'
                    AND json_extract(d.value,'$.type')='append' AND d.rowid=(
                        SELECT q.rowid FROM local q WHERE q.namespace='network_outbox' AND q.key=o.id))""",
                (operation_id,)).fetchone()
            return row[0] if row is not None else None

    def operation(self, op_id):
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM operations WHERE id=?", (op_id,)
            ).fetchone()
            return (
                {
                    **dict(row),
                    "command": json.loads(row["command"]),
                    "receipt": self._receipt(op_id, row["receipt"]),
                }
                if row
                else None
            )

    def save_receipt(self, op_id, receipt):
        with self.transaction():
            self.db.execute(
                "UPDATE operations SET receipt=? WHERE id=?",
                (canonical_json(receipt), op_id),
            )

    def snapshot(self):
        with self.transaction():
            quotas = token_seats.snapshot(self.db)
            return {
                "records": [
                    dict(r)
                    for r in self.db.execute(
                        "SELECT * FROM records WHERE owner='shared' ORDER BY material,id"
                    )
                ],
                "shared": {
                    r["key"]: json.loads(r["value"])
                    for r in self.db.execute("SELECT * FROM shared")
                },
                **({"token_seats":quotas} if quotas else {}),
                "operations": [
                    dict(r)
                    for r in self.db.execute(
                        "SELECT * FROM operations WHERE json_extract(command,'$.owner') IS NULL OR json_extract(command,'$.owner')='shared'"
                    )
                ],
            }

    def install_snapshot(self, snapshot):
        with self.transaction():
            self.db.execute("DELETE FROM records WHERE owner='shared'")
            for r in snapshot["records"]:
                if r["owner"] != "shared":
                    raise ResearchError(
                        "invalid_snapshot", "Private records in shared checkpoint"
                    )
                self.db.execute(
                    "INSERT INTO records VALUES(?,?,?,?,?)",
                    (r["material"], r["owner"], r["id"], r["body"], r["revision"]),
                )
            self.db.execute("DELETE FROM open_trigger_roles")
            self.db.execute("DELETE FROM shared")
            for key, value in snapshot["shared"].items():
                self.put_shared(key, value)
            token_seats.clear(self.db)
            for token,entries in snapshot.get("token_seats",{}).items():
                if self.get_shared(token_seats.LEGACY+token) is not None:
                    raise ResearchError("invalid_snapshot","Conflicting token ledgers")
                self.put_shared(token_seats.LEGACY+token,entries)
                token_seats.normalize(self,token)
            for r in snapshot.get("operations", []):
                if not isinstance(r.get("id"), str):
                    raise ResearchError("invalid_snapshot", "Operation ID must be a string")
                existing = self.operation(r["id"])
                if existing and existing["digest"] != r["digest"]:
                    raise ResearchError(
                        "invalid_snapshot", "Conflicting operation evidence"
                    )
                if r["receipt"] is not None:
                    incoming = self._receipt(r["id"], r["receipt"])
                    if existing and existing["receipt"] is not None and canonical_json(existing["receipt"]) != canonical_json(incoming):
                        raise ResearchError("invalid_snapshot", "Conflicting final operation receipt")
                self.db.execute(
                    "INSERT INTO operations VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET receipt=coalesce(excluded.receipt,operations.receipt)",
                    (r["id"], r["digest"], r["command"], r["receipt"]),
                )
            self.rebuild_fingerprint()

    def close(self):
        with self._query_cleanup_lock:
            self._query_cleanup_stop.set()
            worker = self._query_cleanup_worker
        if worker is not None:
            worker.join()
        with self.lock:
            self._checkpoint_rows.clear()
            self.db.close()

    def discard_applied_preparations(self, position):
        """Only the next undecided position can still consume prepared effects."""
        with self.lock:
            while True:
                # Small transactions keep upgrade-time WAL growth bounded.
                with self.transaction():
                    removed = self.db.execute(
                        """DELETE FROM local WHERE rowid IN (
                           SELECT rowid FROM local WHERE namespace='protocol_effects'
                           AND key=CAST(CAST(key AS INTEGER) AS TEXT)
                           AND CAST(key AS INTEGER) BETWEEN 1 AND ? LIMIT 32)""", (position,)
                    ).rowcount
                if removed < 32:
                    break

    def compact_free_pages(self):
        """Reclaim a large mostly-empty database at startup, before serving RPCs."""
        with self.lock:
            page_size = self.db.execute("PRAGMA page_size").fetchone()[0]
            pages = self.db.execute("PRAGMA page_count").fetchone()[0]
            free = self.db.execute("PRAGMA freelist_count").fetchone()[0]
            if free * page_size < 16 * 1024**2 or free * 3 < pages:
                return
            # VACUUM works transactionally. Leave headroom for its copy and WAL.
            if shutil.disk_usage(self.path.parent).free < 2 * pages * page_size:
                return
            try:
                if self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    return
                self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                self.db.execute("VACUUM")
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", 0) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL):
                    raise

    def iter_shared_rows(self, db=None, *, include_seats=True):
        """Must be consumed inside transaction() for a consistent boundary."""
        db = self.db if db is None else db
        for r in db.execute(
            "SELECT * FROM records WHERE owner='shared' ORDER BY material,id"
        ):
            yield {"table": "records", "row": dict(r)}
        for r in db.execute("SELECT * FROM shared ORDER BY key"):
            yield {"table":"shared", "key":r["key"], "value":json.loads(r["value"])}
        if include_seats:
            yield from token_seats.shared_rows(db)

    def _adjust_fingerprint(self, old, new):
        delta = 0
        if old is not None:
            delta -= int(digest(old), 16)
        if new is not None:
            delta += int(digest(new), 16)
        self._add_fingerprint(delta)

    def _add_fingerprint(self, delta):
        self.db.execute("UPDATE state_fingerprint SET value=? WHERE id=1",
                        (self._fingerprint_value(delta),))

    def _fingerprint_value(self, delta=0):
        prior = self.db.execute("SELECT value FROM state_fingerprint WHERE id=1").fetchone()[0]
        return f"{(int(prior,16)+delta)%(1<<256):064x}" if delta else prior

    def rebuild_fingerprint(self, *, stopped=None):
        """Checkpoint validation scans once, while normal mutations update one contribution."""
        with self.transaction():
            value = 0
            for row in self.iter_shared_rows():
                if stopped is not None and stopped.is_set():
                    raise InterruptedError("Checkpoint fingerprint cancelled")
                if row["table"] == "shared" and row["key"] == "protocol_head":
                    continue
                value = (value + int(digest(row), 16)) % (1 << 256)
            self.db.execute(
                "INSERT INTO state_fingerprint VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
                (f"{value:064x}",),
            )

    @staticmethod
    def _shared_digest(accumulator):
        # The certificate explicitly names this algorithm. Full transferred bytes still
        # receive a conventional SHA-256 checksum. Node cores are not Byzantine peers.
        return digest({"algorithm": "sha256-row-sum/1", "accumulator": accumulator})

    def shared_digest(self):
        with self.lock:
            return self._shared_digest(self._fingerprint_value())

    @contextlib.contextmanager
    def read_snapshot(self):
        """A worker-owned, read-only connection with this store's read helpers."""
        with self._checkpoint_reader(True) as db:
            _query_numbers(db)
            view = copy.copy(self)
            view.db = db
            view.lock = threading.RLock()
            view._depth = 0
            yield view

    @contextlib.contextmanager
    def _checkpoint_reader(self, independent):
        if independent:
            uri = self.path.resolve().as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                yield db
        else:
            # An explicit local export participates in its caller's transaction.
            with self.transaction():
                yield self.db

    def prune_membership_views(self):
        """Drop up to eight derived views, keeping any legacy certificate or pending recovery proof."""
        with self.lock:
            if self.db.execute("SELECT 1 FROM local WHERE namespace='protocol_views' LIMIT 1").fetchone() is None:
                return
            with self.transaction():
                head = self.db.execute("""SELECT json_extract(value,'$.position'),
                    json_extract(value,'$.certificate.candidate.body.view_epoch'),
                    json_type(value,'$.certificate.candidate.body.command.command.view')
                    FROM shared WHERE key='protocol_head'""").fetchone()
                current = self.db.execute("SELECT json_extract(value,'$.epoch') FROM shared WHERE key='network_view'").fetchone()
                if not head or not current or head[0] and head[1] is None:
                    return
                keep = set()
                if head[2] == "object" and head[1] != current[0]:
                    keep.add(str(head[1]))
                for (epoch,) in self.db.execute("""SELECT json_extract(value,'$.body.view_epoch') FROM local
                        WHERE (namespace='protocol' AND key='active') OR (namespace='protocol_candidates' AND key=?)""",
                        (str(head[0]+1),)):
                    if epoch is not None and epoch != current[0]:
                        keep.add(str(epoch))
                where = "namespace='protocol_views'"
                if keep:
                    where += " AND key NOT IN (" + ",".join("?" for _ in keep) + ")"
                self.db.execute("DELETE FROM local WHERE rowid IN (SELECT rowid FROM local WHERE "+where+" LIMIT 8)",tuple(keep))

    def index_departures(self):
        with self.transaction():
            self.db.execute(f"""CREATE INDEX IF NOT EXISTS confirmed_member_departures ON operations(
                json_extract(command,'$.command.departure.body.node_id'),json_extract(command,'$.command.departure.public_key'),
                json_extract(command,'$.command.departure.body.project_id'),
                json_extract(command,'$.command.departure.body.view_epoch') DESC,id) WHERE {CONFIRMED_DEPARTURE}""")
            self.db.execute(f"""CREATE INDEX IF NOT EXISTS committed_departure_certificates ON local(
                json_extract(value,'$.candidate.body.operation_id')) WHERE {DEPARTURE_DECISION}""")

    def confirmed_departure_id(self, project, member, public, *, operation_id=None):
        where = f"""{CONFIRMED_DEPARTURE} AND json_extract(command,'$.command.departure.body.node_id')=?
            AND json_extract(command,'$.command.departure.public_key')=?
            AND json_extract(command,'$.command.departure.body.project_id')=?"""
        args = [member,public,project]
        if operation_id is not None:
            where += " AND id=?"
            args.append(operation_id)
        with self.lock:
            row = self.db.execute(f"""SELECT id FROM operations INDEXED BY confirmed_member_departures WHERE {where}
                ORDER BY json_extract(command,'$.command.departure.body.view_epoch') DESC,id LIMIT 1""",args).fetchone()
            return row[0] if row else None

    def departure_certificate(self, operation_id):
        with self.lock:
            row = self.db.execute(f"""SELECT value FROM local INDEXED BY committed_departure_certificates
                WHERE {DEPARTURE_DECISION} AND json_extract(value,'$.candidate.body.operation_id')=? LIMIT 1""",
                (operation_id,)).fetchone()
            if row is None:
                # The head itself retains its final certificate when the journal
                # row is missing. Never decode a later unrelated head into Python.
                row = self.db.execute("""SELECT json_extract(value,'$.certificate') FROM shared
                    WHERE key='protocol_head' AND json_extract(value,'$.certificate.candidate.body.operation_id')=?""",
                    (operation_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def track_checkpoint_routes(self):
        # Reopen, external writes and transaction rollback all see the same
        # revision as the contact rows used by a legacy checkpoint.
        with self.transaction():
            for event,condition in (
                ("INSERT","NEW.namespace='network_contacts'"),
                ("DELETE","OLD.namespace='network_contacts'"),
                ("UPDATE","(OLD.namespace='network_contacts' OR NEW.namespace='network_contacts') AND "
                          "(OLD.namespace<>NEW.namespace OR OLD.key<>NEW.key OR OLD.value<>NEW.value)"),
            ):
                self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS checkpoint_contacts_{event}
                    AFTER {event} ON local WHEN {condition} BEGIN
                    INSERT INTO local(namespace,key,value) VALUES('checkpoint_cache','contact_revision',json_quote(hex(randomblob(16))))
                    ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value; END""")
            self.db.execute("""INSERT OR IGNORE INTO local VALUES('checkpoint_cache','contact_revision',
                               json_quote(hex(randomblob(16))))""")

    @staticmethod
    def _checkpoint_route_rows(db, members):
        for member,encoded in db.execute("SELECT key,value FROM local WHERE namespace='network_contacts' ORDER BY key"):
            endpoint = members.get(member)
            if endpoint:
                contact = json.loads(encoded)
                if contact.get("public_key") == endpoint["public_key"] and contact != endpoint["contact"]:
                    yield {"table":"network_route","id":member,"contact":contact}

    def export_checkpoint(
        self, path, max_bytes=256 * 1024 * 1024, max_row_bytes=8 * 1024 * 1024, *, network_boundary=False,
        include_routes=True, route_layout=None
    ):
        """Stream only replicated tables. Runtime/private rows never enter the file."""
        hasher = hashlib.sha256()
        size = 0
        boundary = {}
        with self._checkpoint_reader(network_boundary) as db, Path(path).open("wb") as stream:
            if network_boundary:
                def shared(key):
                    row = db.execute("SELECT value FROM shared WHERE key=?", (key,)).fetchone()
                    return json.loads(row[0]) if row else None

                head = shared("protocol_head")
                view = None
                publication = shared("config_publication") or shared("network_genesis")["body"]
                cert = head.get("certificate")
                cert_view = None
                boundary = {"head": {k:head[k] for k in ("position","hash","state_digest")},
                            "common_version":publication["common_version"]}

            def emit(row):
                nonlocal size
                encoded = (canonical_json(row) + "\n").encode()
                if len(encoded) > max_row_bytes:
                    raise ResearchError(
                        "checkpoint_row_too_large",
                        "A state record exceeds checkpoint frame bounds",
                    )
                size += len(encoded)
                if size > max_bytes:
                    raise ResearchError(
                        "checkpoint_too_large",
                        "Checkpoint exceeds deployment transfer bound",
                    )
                stream.write(encoded)
                hasher.update(encoded)

            def emit_members(section, membership):
                emit({"table":section, "meta":{k:v for k,v in membership.items() if k != "members"},
                      "count":len(membership["members"])})
                for member, endpoint in membership["members"].items():
                    emit({"table":"member", "id":member, "entry":endpoint})

            emit({"format":"cordate-checkpoint/3", "network":network_boundary})
            for row in self.iter_shared_rows(db, include_seats=False):
                if network_boundary and row["table"] == "shared" and row["key"] == "network_view":
                    view = row["value"]
                    boundary["view_digest"] = digest(view)
                    if cert:
                        from .membership import certifying_view
                        body = cert["candidate"]["body"]
                        if body["view_epoch"] == view["epoch"]:
                            if body["view_digest"] != boundary["view_digest"]:
                                raise ResearchError("invalid_checkpoint","Certificate member view differs")
                        else:
                            if "view" in body["command"].get("command", {}):
                                saved = db.execute("SELECT value FROM local WHERE namespace='protocol_views' AND key=?",
                                                   (str(body["view_epoch"]),)).fetchone()
                                cert_view = json.loads(saved[0]) if saved else None
                            certifying_view(view, cert, cert_view)
                    if route_layout is not None:
                        route_layout["members"] = size
                    emit_members("network_view",view)
                elif row["table"] == "shared" and row["key"].startswith(token_seats.LEGACY):
                    used = row["value"]
                    if not isinstance(used,dict):
                        raise ResearchError("invalid_token_usage","Expected a historical identity map")
                    token_seats.export_section(row["key"][len(token_seats.LEGACY):],"map",len(used),used.items(),emit,max_row_bytes)
                else:
                    emit(row)
            seats_written = 0
            for qid,token,used in token_seats.quotas(db):
                token_seats.export_section(token,"rows",used,token_seats.pairs(db,qid),emit,max_row_bytes)
                seats_written += used
            if token_seats.has_tables(db) and db.execute("SELECT count(*) FROM join_seats").fetchone()[0] != seats_written:
                raise ResearchError("invalid_token_usage","Identity is missing its token ledger")
            if network_boundary:
                if view is None:
                    raise ResearchError("invalid_checkpoint","Missing confirmed membership")
                if cert_view:
                    emit_members("certificate_view",cert_view)
                if route_layout is not None:
                    route_layout["routes"] = size
                if include_routes:
                    for row in self._checkpoint_route_rows(db,view["members"]):
                        emit(row)
            for row in db.execute(
                f"SELECT * FROM operations WHERE {SHARED_RECEIPTS} ORDER BY id"
            ):
                emit({"table": "operations", "row": dict(row)})
        return {"sha256": hasher.hexdigest(), "size": size, **boundary}

    def export_checkpoint_routes(self, source, destination, base, layout, stamp, members=None,
                                 *, reusable=None, max_bytes=2**63-1, max_row_bytes=8*1024*1024):
        """Insert legacy route rows at their original offset without exporting shared state again."""
        def changed():
            return ResearchError("checkpoint_source_changed","Verified base checkpoint changed during route preparation")

        def check_file(stream):
            try:
                current = file_stamp(source.stat())
            except FileNotFoundError as exc:
                raise changed() from exc
            if tuple(stamp) != file_stamp(os.fstat(stream.fileno())) or tuple(stamp) != current:
                raise changed()

        route_hash = hashlib.sha256()
        try:
            stream = source.open("rb")
        except FileNotFoundError as exc:
            raise changed() from exc
        with stream, tempfile.SpooledTemporaryFile(max_size=1024*1024,dir=destination.parent) as routes:
            check_file(stream)
            split = layout["routes"]
            if base["size"] > max_bytes:
                raise ResearchError("checkpoint_too_large","Checkpoint exceeds deployment transfer bound")
            if not 0 <= layout["members"] < split <= base["size"]:
                raise ResearchError("invalid_route_layout","Route offsets do not match the base checkpoint")
            if members is None:
                # An initial join can reuse an older checkpoint across a membership
                # change. Match observations against the members signed in that file.
                stream.seek(layout["members"])
                header = json.loads(stream.readline(max_row_bytes+1))
                if header.get("table") != "network_view" or type(header.get("count")) is not int:
                    raise ResearchError("invalid_route_layout","The saved member section does not match the checkpoint")
                members = {}
                for _ in range(header["count"]):
                    row = json.loads(stream.readline(max_row_bytes+1))
                    if row.get("table") != "member" or stream.tell() > split:
                        raise ResearchError("invalid_route_layout","Incomplete base checkpoint membership")
                    members[row["id"]] = row["entry"]

            with self._checkpoint_reader(True) as db:
                token = db.execute("""SELECT value FROM local WHERE
                    namespace='checkpoint_cache' AND key='contact_revision'""").fetchone()
                revision = json.loads(token[0]) if token else None
                for row in self._checkpoint_route_rows(db,members):
                    data = (canonical_json(row)+"\n").encode()
                    if len(data) > max_row_bytes:
                        raise ResearchError("checkpoint_row_too_large","A route exceeds checkpoint frame bounds")
                    if base["size"] + routes.tell() + len(data) > max_bytes:
                        raise ResearchError("checkpoint_too_large","Checkpoint exceeds deployment transfer bound")
                    routes.write(data)
                    route_hash.update(data)
            check_file(stream)
            route_digest = route_hash.hexdigest()
            size = base["size"] + routes.tell()
            if size == base["size"]:
                return base["sha256"],size,revision,route_digest
            if reusable and reusable["route_digest"] == route_digest and reusable["size"] == size:
                return reusable["sha256"],size,revision,route_digest

            original,combined = hashlib.sha256(),hashlib.sha256()
            stream.seek(0)
            routes.seek(0)
            with destination.open("wb") as out:
                def copy(reader, remaining, *, from_base):
                    while remaining:
                        data = reader.read(min(1024*1024, remaining))
                        if not data:
                            raise changed()
                        if from_base:
                            original.update(data)
                        combined.update(data)
                        out.write(data)
                        remaining -= len(data)
                copy(stream,split,from_base=True)
                copy(routes,size-base["size"],from_base=False)
                copy(stream,base["size"]-split,from_base=True)
            check_file(stream)
            if original.hexdigest() != base["sha256"]:
                raise ResearchError("checkpoint_base_checksum","Base checkpoint failed its full checksum",{"stamp":stamp})
            return combined.hexdigest(),size,revision,route_digest

    def _import_members(self, section, read_line, limit):
        """Reassemble just this directory on disk; individual records retain the normal size bound."""
        meta, count = section.get("meta"), section.get("count")
        if (not isinstance(meta, dict) or type(meta.get("epoch")) is not int or "members" in meta
                or type(count) is not int or count < 1):
            raise ResearchError("invalid_checkpoint", "Invalid checkpoint membership section")
        self.db.execute("CREATE TEMP TABLE checkpoint_members(member TEXT PRIMARY KEY, entry TEXT NOT NULL) WITHOUT ROWID")
        try:
            for _ in range(count):
                line = read_line()
                if len(line)>limit:
                    raise ResearchError("checkpoint_row_too_large","Member entry exceeds frame bounds")
                row = json.loads(line) if line else {}
                if (not isinstance(row,dict) or row.get("table")!="member" or not isinstance(row.get("id"),str)
                        or not isinstance(row.get("entry"),dict)):
                    raise ResearchError("invalid_checkpoint","Incomplete member directory")
                self.db.execute("INSERT INTO checkpoint_members VALUES(?,?)",(row["id"],canonical_json(row["entry"])))
            # The shared fingerprint uses canonical JSON; member order on disk is immaterial.
            aggregate = "json_set(?, '$.members',json_group_object(member,json(entry))) FROM checkpoint_members"
            if section["table"] == "network_view":
                self.db.execute("INSERT INTO shared(key,value) SELECT 'network_view',"+aggregate,(canonical_json(meta),))
            else:
                self.db.execute("INSERT INTO local(namespace,key,value) SELECT 'protocol_views',?,"+aggregate,
                                (str(meta["epoch"]),canonical_json(meta)))
        except sqlite3.IntegrityError as exc:
            raise ResearchError("invalid_checkpoint","Duplicate membership or member identity") from exc
        finally:
            self.db.execute("DROP TABLE checkpoint_members")

    def import_checkpoint(self, path, max_row_bytes=8 * 1024 * 1024, *, stopped=None, membership_after=None):
        """Import into an empty staging store, bounded one record at a time."""
        with self.transaction(), Path(path).open("rb") as stream:
            def read_line():
                if stopped is not None and stopped.is_set():
                    raise InterruptedError("Checkpoint import cancelled")
                return stream.readline(max_row_bytes+1)
            header = json.loads(read_line())
            fmt = header.get("format")
            seats = fmt == "cordate-checkpoint/3"
            directory = fmt == "cordate-checkpoint/2" or seats and header.get("network") is True
            if not seats and fmt not in ("cordate-checkpoint/1","cordate-checkpoint/2"):
                raise ResearchError("invalid_checkpoint", "Unsupported checkpoint format")
            # Index immutable file identities while each source body is already decoded.
            # Keep malformed references for the normal network validation before installation.
            self.db.execute("""CREATE TEMP TABLE IF NOT EXISTS checkpoint_content_refs(
                identity TEXT PRIMARY KEY, ref TEXT NOT NULL) WITHOUT ROWID""")
            self.db.execute("DELETE FROM temp.checkpoint_content_refs")
            # During a network catch-up, retain only admission transitions after
            # the receiver's starting membership. These are local staging data.
            self.db.execute("""CREATE TEMP TABLE IF NOT EXISTS checkpoint_admissions(
                epoch INTEGER,member TEXT,public TEXT,PRIMARY KEY(epoch,member,public)) WITHOUT ROWID""")
            self.db.execute("DELETE FROM temp.checkpoint_admissions")
            sections = set()
            while True:
                line = read_line()
                if not line:
                    break
                if len(line) > max_row_bytes:
                    raise ResearchError(
                        "checkpoint_row_too_large",
                        "Checkpoint record exceeds frame bounds",
                    )
                entry = json.loads(line)
                table = entry.get("table")
                if seats and table == "token_seats":
                    token_seats.import_section(self.db,entry,read_line,max_row_bytes)
                elif directory and table in ("network_view","certificate_view"):
                    if table in sections:
                        raise ResearchError("invalid_checkpoint","Duplicate membership section")
                    self._import_members(entry,read_line,max_row_bytes)
                    sections.add(table)
                elif directory and table == "network_route":
                    member, contact = entry.get("id"), entry.get("contact")
                    if (not isinstance(member,str) or not isinstance(contact,dict)
                            or not self.put_if_absent("checkpoint_routes", member, contact)):
                        raise ResearchError("invalid_checkpoint","Invalid or duplicate member route")
                elif table == "records":
                    row = entry["row"]
                    if row["owner"] != "shared":
                        raise ResearchError(
                            "invalid_checkpoint",
                            "Private record in a shared checkpoint",
                        )
                    body = json.loads(row["body"])
                    ref = body.get("content_ref")
                    if ref is not None:
                        raw = canonical_json(ref)
                        try:
                            sha, size = content.content_identity(ref)
                        except ResearchError:
                            identity = "invalid:" + raw
                        else:
                            identity = f"{sha}:{size}"
                        self.db.execute("INSERT OR IGNORE INTO temp.checkpoint_content_refs VALUES(?,?)", (identity, raw))
                    if body.get("id") != row["id"]:
                        raise ResearchError(
                            "invalid_checkpoint", "Record identity differs"
                        )
                    self.db.execute(
                        "INSERT INTO records VALUES(?,?,?,?,?)",
                        (
                            row["material"],
                            row["owner"],
                            row["id"],
                            row["body"],
                            row["revision"],
                        ),
                    )
                elif table == "shared":
                    if seats and entry["key"].startswith(token_seats.LEGACY):
                        raise ResearchError("invalid_checkpoint","Expected a token-seat section")
                    if directory and entry.get("key") == "network_view":
                        raise ResearchError("invalid_checkpoint","Expected a paged member directory")
                    try:
                        self.db.execute("INSERT INTO shared(key,value) VALUES(?,?)",
                                        (entry["key"], canonical_json(entry["value"])))
                    except sqlite3.IntegrityError as exc:
                        raise ResearchError("invalid_checkpoint", "Duplicate shared key") from exc
                    if entry["key"].startswith("control/trigger_events/"):
                        try:
                            self._index_trigger(entry["key"], entry["value"])
                        except (KeyError, TypeError, AttributeError) as exc:
                            raise ResearchError("invalid_checkpoint", "Invalid trigger event in checkpoint") from exc
                elif table == "operations":
                    row = entry.get("row")
                    try:
                        command = json.loads(row["command"])
                        receipt = json.loads(row["receipt"])
                    except (TypeError, ValueError, KeyError) as exc:
                        raise ResearchError("invalid_checkpoint", "Invalid operation evidence") from exc
                    if (
                        not isinstance(row.get("id"), str)
                        or not isinstance(receipt, dict)
                        or not isinstance(command, dict)
                        or command.get("owner", "shared") != "shared"
                        or digest(command) != row.get("digest")
                        or receipt.get("operation_id") != row["id"]
                        or receipt.get("status") not in ("committed", "rejected")
                    ):
                        raise ResearchError(
                            "invalid_checkpoint", "Invalid operation evidence"
                        )
                    if membership_after is not None and receipt["status"] == "committed" and command.get("kind") == "control":
                        admission = admission_endpoint(command.get("command"))
                        if admission is not None:
                            epoch,name,endpoint = admission
                            if epoch > membership_after:
                                self.db.execute("INSERT OR IGNORE INTO temp.checkpoint_admissions VALUES(?,?,?)",
                                                (epoch,name,endpoint["public_key"]))
                    self.db.execute(
                        "INSERT INTO operations VALUES(?,?,?,?)",
                        (row["id"], row["digest"], row["command"], row["receipt"]),
                    )
                else:
                    raise ResearchError("invalid_checkpoint", "Unknown checkpoint row")
            if directory and "network_view" not in sections:
                raise ResearchError("invalid_checkpoint","Missing member directory")
            self.rebuild_fingerprint(stopped=stopped)

    def repair_receipts_from(self, staging):
        """Repair incorrectly bound local IDs from an already verified ancestor checkpoint."""
        with self.transaction():
            while rows := self.db.execute(
                    f"SELECT id,digest FROM operations WHERE {MISBOUND_RECEIPT} LIMIT 32").fetchall():
                for op, stored_digest in rows:
                    evidence = staging.db.execute("SELECT digest,receipt FROM operations WHERE id=?", (op,)).fetchone()
                    receipt = self._receipt(op,evidence["receipt"]) if evidence is not None else None
                    if receipt is None or receipt.get("status") not in ("committed","rejected"):
                        raise ResearchError("checkpoint_missing_operation","Checkpoint lacks a damaged operation's receipt")
                    command = self.db.execute("SELECT command FROM operations WHERE id=?", (op,)).fetchone()[0]
                    if stored_digest != evidence["digest"] or digest(json.loads(command)) != stored_digest:
                        raise ResearchError("invalid_checkpoint","Checkpoint conflicts with the damaged operation")
                    self.db.execute("UPDATE operations SET receipt=? WHERE id=?", (evidence["receipt"],op))
                    self.delete_local("network_outbox",op)

    def defer_wal_backfill(self, incoming_pages):
        """Keep FULL durability while moving a large install's WAL copy off its writer."""
        with self.lock:
            pages = self.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0]
            if pages and incoming_pages >= pages and not self.db.in_transaction:
                self.db.execute("PRAGMA wal_autocheckpoint=0")
                return pages
        return None

    def backfill_wal(self):
        # PASSIVE makes as much progress as current readers and writers allow.
        # Do not take the live store lock or use its SQLite connection.
        with contextlib.closing(sqlite3.connect(self.path.as_uri()+"?mode=rw", uri=True, timeout=0)) as db:
            return tuple(db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone())

    def resume_wal_autocheckpoint(self, pages):
        with self.lock:
            self.db.execute(f"PRAGMA wal_autocheckpoint={pages}")

    def _copy_pristine_checkpoint_table(self, table, inert_inserts, other_triggers):
        if self.db.execute(f"SELECT 1 FROM checkpoint_db.{table} LIMIT 1").fetchone() is None:
            return True
        # Every name in the DROP statement is fixed by the two callers. Unknown
        # hooks (including temporary workbench indexes) keep the ordinary merge.
        triggers = dict(self.db.execute("""SELECT name,sql FROM main.sqlite_master
            WHERE type='trigger' AND tbl_name=?""", (table,)))
        if triggers.keys() != set(inert_inserts + other_triggers) or self.db.execute(
            "SELECT 1 FROM sqlite_temp_master WHERE type='trigger' AND tbl_name=? LIMIT 1", (table,)
        ).fetchone():
            return False
        columns = [list(map(tuple, self.db.execute(f"PRAGMA {schema}.table_info({table})")))
                   for schema in ("main", "checkpoint_db")]
        if columns[0] != columns[1]:
            return False
        # A direct table copy into an empty compatible destination lets SQLite
        # transfer its B-tree entries without decoding and reindexing each row.
        # Restore the INSERT hooks before any recovery callback or commit.
        with self.transaction(savepoint=True):
            for name in inert_inserts:
                self.db.execute(f"DROP TRIGGER main.{name}")
            self.db.execute(f"INSERT INTO main.{table} SELECT * FROM checkpoint_db.{table}")
            for name in inert_inserts:
                self.db.execute(triggers[name])
        return True

    def install_staged_store(self, staging_path, *, persist_evidence=None, can_install=None):
        """Atomic shared-table replacement, preserving local/private state and votes."""
        with self.lock:
            self.db.execute("ATTACH DATABASE ? AS checkpoint_db", (str(staging_path),))
            try:
                with self.transaction():
                    if can_install is not None and not can_install():
                        return False
                    has_operations = self.db.execute("SELECT 1 FROM main.operations LIMIT 1").fetchone()
                    if has_operations:
                        # Include every local owner when checking operation IDs. Most
                        # peers share identical evidence and need neither JSON parsing nor upserts.
                        for conflict, prior, incoming in self.db.execute(f"""
                            SELECT a.digest<>b.digest,a.receipt,b.receipt
                            FROM checkpoint_db.operations b CROSS JOIN main.operations a ON a.id=b.id
                            WHERE CASE WHEN a.digest<>b.digest THEN 1
                                WHEN a.receipt<>b.receipt THEN {_receipt_matches_id('a.receipt','a.id')}
                                ELSE 0 END"""):
                            if conflict:
                                raise ResearchError("invalid_checkpoint", "Checkpoint conflicts with local operation evidence")
                            if canonical_json(json.loads(prior)) != canonical_json(json.loads(incoming)):
                                raise ResearchError("invalid_checkpoint", "Conflicting final operation receipt")
                    staged_trigger_times = any(c["name"] == "source_time" for c in self.db.execute(
                        "PRAGMA checkpoint_db.table_info(open_trigger_roles)"))
                    retain_queue = staged_trigger_times and self.db.execute(
                        "SELECT 1 FROM main.open_trigger_roles LIMIT 1").fetchone() is not None
                    if not retain_queue:
                        self.db.execute("DELETE FROM open_trigger_roles")
                    self.db.execute("""DELETE FROM main.records WHERE owner='shared' AND NOT EXISTS (
                        SELECT 1 FROM checkpoint_db.records s WHERE s.material=records.material
                        AND s.owner='shared' AND s.id=records.id)""")
                    # Retained queue entries may observe source changes during
                    # the merge. Message rows still need their insert hook.
                    preserve_record_hooks = (
                        retain_queue or self.db.execute("SELECT 1 FROM main.records LIMIT 1").fetchone()
                        or self.db.execute("SELECT 1 FROM checkpoint_db.records WHERE owner<>'shared' "
                                           "OR material='user_messages' LIMIT 1").fetchone()
                    )
                    if preserve_record_hooks or not self._copy_pristine_checkpoint_table(
                        "records", ("pending_round_message_insert", "trigger_source_insert"),
                        ("pending_round_message_delete", "pending_round_message_update", "trigger_source_delete",
                         "trigger_source_move", "trigger_source_update"),
                    ):
                        changed_records = ""
                        if self.db.execute("SELECT 1 FROM main.records WHERE owner='shared' LIMIT 1").fetchone():
                            changed_records = """AND NOT EXISTS (SELECT 1 FROM main.records a
                                WHERE a.material=b.material AND a.owner='shared' AND a.id=b.id
                                AND a.revision=b.revision AND a.body=b.body)"""
                        self.db.execute(f"""INSERT INTO main.records SELECT b.* FROM checkpoint_db.records b
                            WHERE b.owner='shared' {changed_records}
                            ON CONFLICT(material,owner,id) DO UPDATE SET body=excluded.body,revision=excluded.revision""")
                    self.db.execute("""DELETE FROM main.shared WHERE NOT EXISTS (
                        SELECT 1 FROM checkpoint_db.shared s WHERE s.key=shared.key)""")
                    self.db.execute("""INSERT INTO main.shared SELECT b.* FROM checkpoint_db.shared b
                        WHERE NOT EXISTS (SELECT 1 FROM main.shared a WHERE a.key=b.key AND a.value=b.value)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value""")
                    token_seats.install_staged(self.db)
                    if retain_queue:
                        self.db.execute("""DELETE FROM main.open_trigger_roles WHERE NOT EXISTS (
                            SELECT 1 FROM checkpoint_db.open_trigger_roles b
                            WHERE b.event_key=open_trigger_roles.event_key AND b.role=open_trigger_roles.role)""")
                        self.db.execute("""INSERT INTO main.open_trigger_roles
                            SELECT b.event_key,b.role,b.material,b.source_id,b.source_state,b.source_time
                            FROM checkpoint_db.open_trigger_roles b WHERE NOT EXISTS (
                                SELECT 1 FROM main.open_trigger_roles a WHERE a.event_key=b.event_key AND a.role=b.role
                                AND a.material IS b.material AND a.source_id IS b.source_id
                                AND a.source_state IS b.source_state AND a.source_time IS b.source_time)
                            ON CONFLICT(event_key,role) DO UPDATE SET material=excluded.material,
                                source_id=excluded.source_id,source_state=excluded.source_state,source_time=excluded.source_time""")
                    elif staged_trigger_times:
                        self.db.execute("INSERT INTO open_trigger_roles SELECT event_key,role,material,source_id,source_state,source_time "
                                        "FROM checkpoint_db.open_trigger_roles")
                    else:
                        self.db.execute("INSERT INTO open_trigger_roles(event_key,role) SELECT event_key,role FROM checkpoint_db.open_trigger_roles")
                        self._hydrate_trigger_queue()
                    self.db.execute(
                        "UPDATE state_fingerprint SET value=(SELECT value FROM checkpoint_db.state_fingerprint WHERE id=1) WHERE id=1"
                    )
                    # A local direct-message marker needs to observe its receipt
                    # even if the receiving node has no prior operations.
                    preserve_operation_hooks = has_operations or self.db.execute(
                        "SELECT 1 FROM local WHERE namespace='immediate_messages' LIMIT 1"
                    ).fetchone()
                    if preserve_operation_hooks or not self._copy_pristine_checkpoint_table(
                        "operations", ("direct_message_insert_bound_receipt",), ("direct_message_update_bound_receipt",),
                    ):
                        changed_operations = "true"
                        if has_operations:
                            changed_operations = """NOT EXISTS (SELECT 1 FROM main.operations a
                                WHERE a.id=b.id AND a.receipt IS b.receipt)"""
                        self.db.execute(f"""INSERT INTO main.operations(id,digest,command,receipt)
                            SELECT b.id,b.digest,b.command,b.receipt FROM checkpoint_db.operations b WHERE {changed_operations}
                            ON CONFLICT(id) DO UPDATE SET receipt=excluded.receipt""")
                    if persist_evidence is not None:
                        persist_evidence()
            finally:
                self.db.execute("DETACH DATABASE checkpoint_db")
