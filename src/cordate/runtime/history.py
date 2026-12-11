"""Operator-visible conversations on this node. These tables never enter shared checkpoints."""
from __future__ import annotations

import json
import re

from ..util import digest, utc_now
from ..state.control import MODEL_SELECTIONS
from ..state.store import RESUMABLE_EXECUTIONS
from .live_output import LiveOutputs


# Keep per-delta rewrites bounded even for long, non-ASCII public answers.
FRAGMENT_CHARS = 4096


class ConversationHistory:
    def __init__(self, store):
        self.store = store
        self.live = LiveOutputs()
        self._checked_empty = False
        with store.lock:
            if self._exists():
                self._upgrade_sessions()

    @classmethod
    def recover(cls, store, root):
        history = cls(store)
        history.backfill(root)
        return history

    def _exists(self):
        return self.store.db.execute("SELECT 1 FROM sqlite_master WHERE name='dialog_runs' AND type='table'").fetchone() is not None

    def _upgrade_sessions(self):
        db = self.store.db
        columns = {row[1] for row in db.execute("PRAGMA table_info(dialog_messages)")}
        if "content_base" in columns and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='dialog_assistant_order'"
        ).fetchone():
            return
        with self.store.transaction():
            if not any(row[1] == "last_started" for row in db.execute("PRAGMA table_info(dialog_runs)")):
                db.execute("ALTER TABLE dialog_runs ADD COLUMN first_started TEXT")
                db.execute("ALTER TABLE dialog_runs ADD COLUMN last_started TEXT")
                db.execute("""WITH bounds AS MATERIALIZED (
                    SELECT conversation, MIN(started) AS first, MAX(started) AS last FROM dialog_runs GROUP BY conversation
                ) UPDATE dialog_runs SET first_started=bounds.first, last_started=bounds.last
                  FROM bounds WHERE dialog_runs.execution=bounds.conversation""")
                db.execute("""CREATE INDEX dialog_sessions_page ON dialog_runs(instance,last_started DESC,execution DESC)
                              WHERE last_started IS NOT NULL""")
            db.execute("CREATE INDEX IF NOT EXISTS dialog_resume_root ON dialog_runs(instance,binding,session,conversation)")
            db.execute("DROP INDEX IF EXISTS dialog_resume")
            if columns:
                if "position" not in columns:
                    db.execute("ALTER TABLE dialog_messages ADD COLUMN position INTEGER")
                if "content_base" not in columns:
                    db.execute("ALTER TABLE dialog_messages ADD COLUMN content_base INTEGER")
                db.execute("CREATE INDEX IF NOT EXISTS dialog_page_position ON dialog_messages(conversation,COALESCE(position,id))")
                db.execute("CREATE INDEX IF NOT EXISTS dialog_assistant_order ON dialog_messages(execution,id) WHERE role='assistant'")
                db.execute("DROP INDEX IF EXISTS dialog_page")

    def _ensure(self):
        if self.store.db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='dialog_page_position'").fetchone():
            return
        statements = """
                CREATE TABLE IF NOT EXISTS dialog_runs(
                    execution TEXT PRIMARY KEY, instance TEXT NOT NULL, conversation TEXT NOT NULL,
                    binding TEXT NOT NULL, session TEXT, started TEXT NOT NULL,
                    first_started TEXT, last_started TEXT
                );
                CREATE INDEX IF NOT EXISTS dialog_resume_root ON dialog_runs(instance,binding,session,conversation);
                CREATE INDEX IF NOT EXISTS dialog_instance ON dialog_runs(instance,started);
                CREATE INDEX IF NOT EXISTS dialog_sessions_page ON dialog_runs(instance,last_started DESC,execution DESC)
                    WHERE last_started IS NOT NULL;
                CREATE TABLE IF NOT EXISTS dialog_messages(
                    id INTEGER PRIMARY KEY, conversation TEXT NOT NULL, execution TEXT NOT NULL,
                    item TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, time TEXT NOT NULL,
                    revision INTEGER NOT NULL, position INTEGER, content_base INTEGER, UNIQUE(execution,item)
                );
                CREATE INDEX IF NOT EXISTS dialog_page_position ON dialog_messages(conversation,COALESCE(position,id));
                CREATE INDEX IF NOT EXISTS dialog_assistant_order ON dialog_messages(execution,id) WHERE role='assistant';
                CREATE INDEX IF NOT EXISTS dialog_changes ON dialog_messages(conversation,revision);
            """
        for statement in statements.strip().split(";"):
            if statement.strip():
                self.store.db.execute(statement)
        if self._checked_empty:
            self.store.put_local("migrations","dialog_history_v1",2)

    @staticmethod
    def retains(spec):
        return spec.get("requires_session_resume") or spec.get("session", {}).get("action") == "resume"

    @staticmethod
    def _bindings(spec):
        model, executor, admission = spec.get("model"), spec.get("executor"), spec.get("model_admission")
        if (isinstance(admission,dict) and admission.get("model") == model and admission.get("source")
                and set(admission) == {"model","source","selection"} and admission["selection"] in MODEL_SELECTIONS):
            # Selection describes how this very same route was confirmed. Older
            # archives hashed the entire admission object; they remain readable.
            return (digest([model,executor,admission["source"]]), *(
                digest([model,executor,{**admission,"selection":kind}]) for kind in MODEL_SELECTIONS))
        return (digest([model,executor,admission]),)

    def _parent(self, run, bindings):
        request = run["spec"].get("session",{})
        if request.get("action") != "resume" or not isinstance(request.get("id"),str) or not request["id"]:
            return None
        db, iid = self.store.db, run["instance_id"]
        if parent := run.get("session_parent_execution"):
            row = db.execute("""SELECT conversation,binding FROM dialog_runs
                WHERE execution=? AND instance=? AND session=?""",(parent,iid,request["id"])).fetchone()
            return row[0] if row and row[1] in bindings else None
        # Legacy bindings have no originating execution. Infer a parent only if
        # all matching handles identify the same conversation, using index endpoints.
        root = None
        for binding in bindings:
            args = (iid,binding,request["id"])
            lookup = "SELECT conversation FROM dialog_runs WHERE instance=? AND binding=? AND session=? ORDER BY conversation"
            low = db.execute(lookup+" LIMIT 1",args).fetchone()
            if low:
                high = db.execute(lookup+" DESC LIMIT 1",args).fetchone()[0]
                if low[0] != high or (root is not None and root != high):
                    return None
                root = high
        return root

    def _insert_run(self, run, binding, root):
        db, eid = self.store.db, run["execution_id"]
        started = run.get("started_at") or utc_now()
        root_time = started if root == eid else None
        db.execute("""INSERT INTO dialog_runs
            (execution,instance,conversation,binding,session,started,first_started,last_started)
            VALUES(?,?,?,?,?,?,?,?)""",
            (eid,run["instance_id"],root,binding,run.get("session_id"),started,root_time,root_time))
        if root != eid:
            db.execute("""UPDATE dialog_runs SET first_started=MIN(first_started,?),last_started=MAX(last_started,?)
                WHERE execution=?""",(started,started,root))

    def bind(self, run):
        if not self.retains(run["spec"]):
            return
        with self.store.transaction():
            self._ensure()
            db = self.store.db
            eid, session = run["execution_id"], run.get("session_id")
            existing = db.execute("SELECT session FROM dialog_runs WHERE execution=?", (eid,)).fetchone()
            if existing:
                if session and session != existing[0]:
                    db.execute("UPDATE dialog_runs SET session=? WHERE execution=?", (session,eid))
                return
            bindings = self._bindings(run["spec"])
            self._insert_run(run,bindings[0],self._parent(run,bindings) or eid)

    def conversation_for(self, eid):
        with self.store.lock:
            if not self._exists():
                return None
            row = self.store.db.execute(
                "SELECT conversation FROM dialog_runs WHERE execution=?", (eid,)
            ).fetchone()
        return row[0] if row else None

    def _has_fragments(self):
        return self.store.db.execute("SELECT 1 FROM sqlite_master WHERE name='dialog_fragments' AND type='table'").fetchone() is not None

    def _append_text(self, message, text):
        db = self.store.db
        db.execute("""CREATE TABLE IF NOT EXISTS dialog_fragments(
            message INTEGER NOT NULL, part INTEGER NOT NULL, content TEXT NOT NULL,
            PRIMARY KEY(message,part)) WITHOUT ROWID""")
        tail = db.execute("SELECT part,content FROM dialog_fragments WHERE message=? ORDER BY part DESC LIMIT 1",
                          (message,)).fetchone()
        part = 0
        offset = 0
        if tail:
            part = tail["part"] + 1
            offset = min(len(text), FRAGMENT_CHARS - len(tail["content"]))
            if offset:
                db.execute("UPDATE dialog_fragments SET content=content||? WHERE message=? AND part=?",
                           (text[:offset], message, tail["part"]))
        db.executemany("INSERT INTO dialog_fragments(message,part,content) VALUES(?,?,?)",
                       ((message, part+i, text[start:start+FRAGMENT_CHARS])
                        for i,start in enumerate(range(offset,len(text),FRAGMENT_CHARS))))

    def put(self, eid, item, role, content, when=None, *, append=False, if_absent=False):
        """Return False when a valid message has no persisted conversation."""
        if not isinstance(content, str) or (not content and (append or role != "assistant" or not item.startswith("output:"))):
            return
        with self.store.lock:
            if not self._exists() or not self.store.db.execute(
                "SELECT 1 FROM dialog_runs WHERE execution=?", (eid,)
            ).fetchone():
                return False
            with self.store.transaction():
                db = self.store.db
                if if_absent and db.execute("SELECT 1 FROM dialog_messages WHERE execution=? AND item=?",
                                            (eid,item)).fetchone():
                    return True
                if not content and not db.execute("SELECT 1 FROM dialog_messages WHERE execution=? AND item=?",
                                                  (eid,item)).fetchone():
                    return True  # Only an existing streamed item can need an empty correction.
                old = db.execute("SELECT id,content FROM dialog_messages WHERE execution=? AND item=?",
                                 (eid,item)).fetchone() if append else None
                row = db.execute(
                    """INSERT INTO dialog_messages(conversation,execution,item,role,content,time,revision)
                       SELECT r.conversation,r.execution,?,?,?,?,
                              (SELECT COALESCE(MAX(m.revision),0)+1 FROM dialog_messages m
                               WHERE m.conversation=r.conversation)
                       FROM dialog_runs r WHERE r.execution=?
                       ON CONFLICT(execution,item) DO UPDATE SET revision=excluded.revision,content=excluded.content,
                           content_base=CASE WHEN ? THEN dialog_messages.content_base ELSE excluded.revision END
                       RETURNING id""",
                    (item,role,"" if append else content,when or utc_now(),eid,append),
                ).fetchone()
                if append:
                    if old and old["content"]:
                        self._append_text(row["id"], old["content"])
                    self._append_text(row["id"], content)
                elif self._has_fragments():
                    db.execute("DELETE FROM dialog_fragments WHERE message=?", (row["id"],))
            return True

    def started(self, run, user_input=None):
        if not self.retains(run["spec"]):
            return
        self.bind(run)
        eid = run["execution_id"]
        self.put(eid, "operator-task", "user", user_input, run.get("started_at"), if_absent=True)
        for message in run.get("conversation_user_messages", []):
            self.put(eid, message["id"], "user", message["content"], run.get("started_at"), if_absent=True)

    def finished(self, run, output):
        self.bind(run)
        if isinstance(output, str) and output and self.conversation_for(run["execution_id"]):
            # The final answer may already have been streamed. Keep intermediate
            # public messages, and avoid duplicating their joined final text.
            eid = run["execution_id"]
            with self.store.transaction():
                db = self.store.db
                has_fragments = self._has_fragments()
                def pieces(row):
                    if row["content"] or not has_fragments:
                        return ((row["content"],),)
                    return db.execute("SELECT content FROM dialog_fragments WHERE message=? ORDER BY part", (row["id"],))

                messages = "SELECT id,content FROM dialog_messages WHERE execution=? AND role='assistant' ORDER BY id"
                last = db.execute(messages+" DESC LIMIT 1", (eid,)).fetchone()
                if last:
                    offset = 0
                    for (text,) in pieces(last):
                        offset = self._match_output(output,offset,text)
                        if offset < 0:
                            break
                    if offset == len(output):
                        return
                joined = separated = 0
                count = 0
                for row in db.execute(messages, (eid,)):
                    if count:
                        separated = self._match_output(output, separated, "\n")
                    for (text,) in pieces(row):
                        joined = self._match_output(output, joined, text)
                        separated = self._match_output(output, separated, text)
                        if joined < 0 and separated < 0:
                            break
                    if joined < 0 and separated < 0:
                        break
                    count += 1
                if len(output) not in (joined, separated):
                    self.put(eid, "answer", "assistant", output)

    @staticmethod
    def _match_output(output, offset, piece):
        return offset + len(piece) if offset >= 0 and output.startswith(piece, offset) else -1

    def sessions(self, instance):
        return self.session_page(instance)["items"]

    def _session_entry(self, instance, selected):
        # A merged former root keeps first_started as a bookmark. Ordinary
        # non-root execution IDs are not public conversation selectors.
        return self.store.db.execute("""SELECT root.execution AS id,root.first_started AS started
            FROM dialog_runs r JOIN dialog_runs root ON root.execution=r.conversation AND root.instance=r.instance
            WHERE r.instance=? AND r.execution=? AND r.first_started IS NOT NULL AND root.last_started IS NOT NULL""",
            (instance,selected)).fetchone()

    def session_page(self, instance, limit=None, before=None, selected=None):
        where = ["instance=?", "last_started IS NOT NULL"]
        params = [instance]
        if before is not None:
            where.append("(last_started,execution)<(?,?)")
            params.extend(before)
        sql = ("SELECT execution AS id,first_started AS started,last_started FROM dialog_runs WHERE "
               + " AND ".join(where) + " ORDER BY last_started DESC,execution DESC")
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit + 1)
        with self.store.transaction(immediate=False):
            if not self._exists():
                return {"items": [], "next": None, "selected": None}
            rows = self.store.db.execute(sql, params).fetchall()
            pinned = self._session_entry(instance,selected) if selected else None
        more = limit is not None and len(rows) > limit
        items = rows[:limit]
        cursor = {"before":items[-1]["last_started"], "before_id":items[-1]["id"]} if more else None
        return {"items":[{"id":r["id"],"started":r["started"]} for r in items],
                "next":cursor,"selected":dict(pinned) if pinned else None}

    def page(self, instance, conversation, before, limit, since=None, *, fragments=None):
        params = []
        predicate = ""
        if since is not None:
            # A streamed answer may change after another message was appended.
            predicate = " AND m.revision > ?"
            params.append(since)
        ordering = "m.revision ASC" if since is not None else "COALESCE(m.position,m.id) DESC"
        # The page and its change cursor must see the same SQLite snapshot.
        with self.store.transaction(immediate=False):
            # Former standalone roots can still be used after a proven history merge.
            root = self._session_entry(instance,conversation) if self._exists() else None
            if not root:
                return {"items": [], "revision": since or 0, **({"more": False} if since is not None else {"before": None})}
            if before is not None:
                predicate = """ AND COALESCE(m.position,m.id)<COALESCE((
                    SELECT COALESCE(position,id) FROM dialog_messages WHERE id=? AND conversation=?),?)"""
                params = [before,root[0],before]
            ids = [row[0] for row in self.store.db.execute(
                "SELECT m.id FROM dialog_messages m WHERE m.conversation=?" + predicate +
                f" ORDER BY {ordering} LIMIT ?", [root[0], *params, limit + 1],
            )]
            revision = self.store.db.execute(
                "SELECT COALESCE(MAX(revision),0) FROM dialog_messages WHERE conversation=?", (root[0],),
            ).fetchone()[0] if since is None else since
            # The extra ID tells us whether another page exists. Read bodies only
            # for the selected page, including in older databases with inline text.
            selected = ids[:limit]
            items = []
            if selected:
                records = {row["id"]: dict(row) for row in self.store.db.execute("""
                    SELECT m.id,m.revision,m.execution,m.role,m.content,m.time,m.content_base,
                           COALESCE(m.position,m.id) AS position
                    FROM json_each(?) wanted CROSS JOIN dialog_messages m ON m.id=wanted.value
                """, (json.dumps(selected),))}
                items = [records[mid] for mid in selected]
            fragmented = [item for item in items if not item["content"]]
            if fragmented and self._has_fragments():
                self._load_fragments(fragmented, fragments)
            for item in items:
                del item["content_base"]
        if since is not None:
            return {"items": items, "more": len(ids) > limit, "revision": items[-1]["revision"] if items else since}
        items.reverse()
        return {"items": items, "before": items[0]["id"] if len(ids) > limit else None, "revision": revision}

    def _load_fragments(self, items, known):
        db = self.store.db
        full = {}
        for item in items:
            revision, count = (known or {}).get(item["id"], (0, 0))
            if count > 1 and (item["content_base"] or 0) <= revision <= item["revision"]:
                # Only the last cached block can grow. A replacement has a new
                # base revision and must send all blocks, even after reopening.
                start = count - 1
                blocks = [text for (text,) in db.execute(
                    "SELECT content FROM dialog_fragments WHERE message=? AND part>=? ORDER BY part",
                    (item["id"], start))]
                if blocks:
                    del item["content"]
                    item["blocks"], item["from"] = blocks, start
                    continue
            full[item["id"]] = (item, [])
        if not full:
            return
        placeholders = ",".join("?" for _ in full)
        for message, text in db.execute(
            f"SELECT message,content FROM dialog_fragments WHERE message IN ({placeholders}) ORDER BY message,part",
            tuple(full),
        ):
            full[message][1].append(text)
        for item, blocks in full.values():
            if known is None:
                item["content"] = "".join(blocks)
            elif blocks:
                del item["content"]
                item["blocks"], item["from"] = blocks, 0

    def _restore_messages(self, run, receipt_dir):
        """Fill gaps from recorded execution evidence without replacing an archived message."""
        db, eid = self.store.db, run["execution_id"]
        evidence = db.execute("""SELECT json_extract(value,'$.spec.message_ids','$.conversation_user_messages',
            '$.finish_report.output') FROM local WHERE namespace='executions' AND key=?""",(eid,)).fetchone()
        ids, inputs, output = json.loads(evidence[0])
        captured = {m["id"]:m for m in inputs or []}
        for mid in dict.fromkeys([*captured,*(ids or [])]):
            if db.execute("SELECT 1 FROM dialog_messages WHERE execution=? AND item=?", (eid,mid)).fetchone():
                continue
            if mid in captured:
                msg = captured[mid]
                self.put(eid,mid,"user",msg["content"],run.get("started_at"))
            else:
                from cordate.state.discussion import MATERIAL

                msg = self.store.get_record("user_messages",mid) or self.store.get_record(MATERIAL,mid) or {}
                domain = msg.get("domain",{})
                content = domain.get("content") or domain.get("post",{}).get("text")
                self.put(eid,mid,"user",content,msg.get("created_at"))
        if not output:
            output = (self.store.get_local("execution_output",eid) or {}).get("text")
            if re.fullmatch(r"exec_[0-9a-f]{32}", eid):
                try:
                    receipt = json.loads((receipt_dir/eid/"receipt.json").read_text())
                    if isinstance(receipt,dict) and receipt.get("session_id") == run.get("session_id"):
                        output = receipt.get("output") or output
                except (OSError, ValueError):
                    pass
        if isinstance(output,str) and output and not db.execute(
                "SELECT 1 FROM dialog_messages WHERE execution=? AND item='answer'",(eid,)).fetchone():
            self.finished(run,output)

    def _apply_history_moves(self):
        db = self.store.db
        if not db.execute("SELECT 1 FROM dialog_moves LIMIT 1").fetchone():
            return
        # Children without local execution metadata keep following their former root.
        db.execute("""INSERT OR IGNORE INTO dialog_moves
            SELECT r.execution,r.conversation,m.target FROM dialog_runs r JOIN dialog_moves m
              ON r.conversation=m.execution AND m.previous=m.execution JOIN dialog_runs dest
              ON dest.execution=m.target AND dest.instance=r.instance WHERE r.execution<>m.target""")
        # Old bookmarks and the surviving root can have different change cursors.
        # Publish the merged group above both watermarks, keeping all message IDs.
        db.execute("""WITH affected AS MATERIALIZED (
                SELECT target AS id FROM dialog_moves UNION SELECT previous FROM dialog_moves
            ), boundary AS MATERIALIZED (
                SELECT MAX((SELECT COALESCE(MAX(revision),0) FROM dialog_messages WHERE conversation=a.id)) AS base
                FROM affected a
            ), changes AS MATERIALIZED (
                SELECT d.id,COALESCE(m.target,d.conversation) AS destination,
                    ROW_NUMBER() OVER (PARTITION BY COALESCE(m.target,d.conversation) ORDER BY d.id) AS seq
                FROM dialog_messages d LEFT JOIN dialog_moves m ON m.execution=d.execution
                WHERE d.conversation IN (SELECT id FROM affected)
            ) UPDATE dialog_messages SET conversation=c.destination,revision=b.base+c.seq
              FROM changes c CROSS JOIN boundary b WHERE dialog_messages.id=c.id""")
        db.execute("""UPDATE dialog_runs SET conversation=m.target,last_started=NULL FROM dialog_moves m
            WHERE dialog_runs.execution=m.execution""")
        db.execute("""WITH bounds AS MATERIALIZED (
            SELECT conversation,MIN(started) AS first,MAX(started) AS last FROM dialog_runs
            WHERE conversation IN (SELECT target FROM dialog_moves UNION SELECT previous FROM dialog_moves)
            GROUP BY conversation
        ) UPDATE dialog_runs SET first_started=bounds.first,last_started=bounds.last FROM bounds
          WHERE dialog_runs.execution=bounds.conversation AND dialog_runs.execution=dialog_runs.conversation""")

    def _order_legacy_messages(self):
        # Older imports used host timestamps for insertion order. A conversation
        # can already have the right root and still display its rounds backwards.
        # Keep message IDs and fragment keys stable, including existing page cursors.
        db = self.store.db
        db.execute("""CREATE TEMP TABLE dialog_positions(
            conversation TEXT,slot INTEGER,wanted INTEGER,id INTEGER,current INTEGER,
            PRIMARY KEY(conversation,slot)) WITHOUT ROWID""")
        db.execute("""INSERT INTO dialog_positions WITH timeline AS (
                SELECT d.conversation,l.rowid AS registration,LAG(l.rowid) OVER
                   (PARTITION BY d.conversation ORDER BY COALESCE(d.position,d.id)) AS preceding
                FROM dialog_messages d JOIN local l ON l.namespace='executions' AND l.key=d.execution
            ), affected AS MATERIALIZED (
                SELECT DISTINCT conversation FROM timeline WHERE registration<preceding
            ) SELECT d.conversation,ROW_NUMBER() OVER (PARTITION BY d.conversation ORDER BY d.id),
                     ROW_NUMBER() OVER (PARTITION BY d.conversation ORDER BY l.rowid,d.id),d.id,COALESCE(d.position,d.id)
              FROM dialog_messages d JOIN local l ON l.namespace='executions' AND l.key=d.execution
              WHERE d.conversation IN (SELECT conversation FROM affected)""")
        db.execute("""WITH changes AS MATERIALIZED (
                SELECT a.id,b.id AS position,a.wanted +
                    (SELECT MAX(revision) FROM dialog_messages WHERE conversation=a.conversation) AS rev
                FROM dialog_positions a CROSS JOIN dialog_positions b
                  ON b.conversation=a.conversation AND b.slot=a.wanted WHERE a.current<>b.id
            ) UPDATE dialog_messages SET position=c.position,revision=c.rev FROM changes c
              WHERE dialog_messages.id=c.id""")
        db.execute("DROP TABLE temp.dialog_positions")

    def backfill(self, root):
        """Reconstruct local ancestry in execution registration order, once per upgrade."""
        marker = "dialog_history_v1"
        if self.store.get_local("migrations",marker) == 2:
            return
        db = self.store.db
        with self.store.transaction(savepoint=True):
            previous = self.store.get_local("migrations",marker)
            if previous == 2:
                return
            eligible = f"SELECT rowid FROM local INDEXED BY local_resumable_started WHERE {RESUMABLE_EXECUTIONS}"
            if not db.execute(eligible+" LIMIT 1").fetchone():
                self._checked_empty = not self._exists()
                return
            had_archive = self._exists()
            self._ensure()
            from cordate.spaces import private_directory
            receipt_dir = private_directory(root)/"desktop-work"
            db.execute("""CREATE TEMP TABLE dialog_ancestors(
                instance TEXT,binding TEXT,scope TEXT,session TEXT,root TEXT,
                PRIMARY KEY(instance,binding,scope,session)) WITHOUT ROWID""")
            db.execute("""CREATE TEMP TABLE dialog_moves(execution TEXT PRIMARY KEY,previous TEXT,target TEXT) WITHOUT ROWID""")
            rows = db.execute(f"""SELECT key,json_extract(value,'$.instance_id','$.started_at','$.spec.model',
                '$.spec.executor','$.spec.model_admission','$.spec.session','$.session_id','$.session_read_scope',
                '$.session_parent_execution') FROM local WHERE rowid IN ({eligible}) ORDER BY rowid""")
            for eid, fields in rows:
                iid, started, model, executor, admission, request, session, scope, source = json.loads(fields)
                spec = {"model":model,"executor":executor,"model_admission":admission,"session":request or {}}
                run = {"spec":spec,"instance_id":iid,"execution_id":eid,"started_at":started,
                       "session_id":session,"session_parent_execution":source}
                bindings = self._bindings(spec)
                key = (iid,bindings[0],scope or "")
                current = db.execute("SELECT conversation,instance,binding,session FROM dialog_runs WHERE execution=?", (eid,)).fetchone()
                if current and (current["instance"] != iid or current["binding"] not in bindings or
                                (session and current["session"] and session != current["session"])):
                    continue  # Conflicting archival identities cannot prove a repair.
                if current and not session:
                    session = run["session_id"] = current["session"]
                origin = None
                if request and request.get("action") == "resume" and isinstance(request.get("id"),str) and request["id"]:
                    if source:
                        origin = self._parent(run,bindings)
                        if origin:
                            moved = db.execute("""SELECT target FROM dialog_moves WHERE execution IN (?,?)
                                ORDER BY (execution=?) DESC LIMIT 1""",(source,origin,source)).fetchone()
                            if moved:
                                origin = moved[0]
                    else:
                        match = db.execute("""SELECT root FROM dialog_ancestors
                            WHERE instance=? AND binding=? AND scope=? AND session=?""",(*key,request["id"])).fetchone()
                        if match:
                            origin = match[0]
                conversation = origin or (current[0] if current else eid)
                if current is None:
                    self._insert_run(run,bindings[0],conversation)
                elif current[0] != conversation:
                    db.execute("INSERT INTO dialog_moves VALUES(?,?,?)",(eid,current[0],conversation))
                if session:
                    # A pre-existing ambiguous non-root association is not independent
                    # evidence for assigning a different legacy run to that branch.
                    proven = conversation if origin or conversation == eid else None
                    db.execute("""INSERT INTO dialog_ancestors VALUES(?,?,?,?,?)
                        ON CONFLICT(instance,binding,scope,session) DO UPDATE SET root=NULL
                        WHERE dialog_ancestors.root IS NOT NULL AND dialog_ancestors.root IS NOT excluded.root""",
                        (*key,session,proven))
                if current is None or not previous:
                    self._restore_messages(run,receipt_dir)
            self._apply_history_moves()
            if had_archive:
                self._order_legacy_messages()
            db.execute("DROP TABLE temp.dialog_moves")
            db.execute("DROP TABLE temp.dialog_ancestors")
            self.store.put_local("migrations",marker,2)
