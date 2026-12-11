"""Elapsed-time leases for node-local query snapshots, with a UTC restart fallback."""
import json
import time
from time import monotonic
from uuid import uuid4


_PROCESS_CLOCK = uuid4().hex
CLOCK_KEY = "coalesce(json_extract(value,'$.clock'),'')"
DEADLINE_KEY = "CASE WHEN json_extract(value,'$.expires')<=0 THEN -1 ELSE json_extract(value,'$.deadline') END"


class CursorClock:
    def __init__(self):
        self.epoch = _PROCESS_CLOCK
        self.utc_at_open = time.time()
        self.tick_at_open = monotonic()

    def lease(self, ttl):
        utc = time.time()
        return {"issued":utc, "expires":utc+ttl, "clock":self.epoch, "deadline":monotonic()+ttl}

    def _deadline(self, meta):
        if meta["expires"] <= 0:
            return -1
        if meta.get("clock") == self.epoch:
            return meta["deadline"]
        # After restart elapsed time before opening the store can only be
        # estimated from UTC. A clock earlier than issue cannot prove a live lease.
        if "issued" in meta and meta["issued"] > self.utc_at_open:
            return -1
        return self.tick_at_open + (meta["expires"] - self.utc_at_open)

    def expired(self, meta):
        tick = monotonic()
        return self._deadline(meta) < tick

    def _adopt_batch(self, db, tick, limit=64):
        """Move at most one batch of older leases into the current clock's index range."""
        count = 0
        for comparison in ("<", ">"):
            rows = db.execute(f"""SELECT key,value FROM local INDEXED BY local_cursor_deadlines
                WHERE namespace='query_cursors' AND {CLOCK_KEY} {comparison} ? LIMIT ?""",
                (self.epoch, limit-count)).fetchall()
            for key, value in rows:
                meta = json.loads(value)
                deadline = self._deadline(meta)
                db.execute("""UPDATE local SET value=json_set(value,'$.clock',?,'$.deadline',?,'$.expires',?)
                    WHERE namespace='query_cursors' AND key=?""",
                    (self.epoch, deadline, 0 if deadline < tick else meta["expires"], key))
            count += len(rows)
            if count == limit:
                break
        return count == limit

    def expired_batch(self, db):
        tick = monotonic()
        more = self._adopt_batch(db, tick)
        rows = db.execute(f"""SELECT key,json_extract(value,'$.snapshot') FROM local INDEXED BY local_cursor_deadlines
            WHERE namespace='query_cursors' AND {CLOCK_KEY}=? AND {DEADLINE_KEY}<?
            ORDER BY {DEADLINE_KEY} LIMIT 64""", (self.epoch, tick)).fetchall()
        return rows, more
