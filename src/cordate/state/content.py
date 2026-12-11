"""Immutable attachment integrity and indexed local uploader grants."""

from collections import OrderedDict
import hashlib
import os
import sqlite3
import stat
import threading

from cordate.errors import ResearchError
from cordate.util import file_stamp


def content_identity(ref):
    if (
        not isinstance(ref, dict)
        or set(ref) - {"sha256", "size", "mime_type"}
        or not {"sha256", "size"}.issubset(ref)
    ):
        raise ResearchError("invalid_content", "Expected immutable content reference")
    sha = ref["sha256"]
    if (
        not isinstance(sha, str)
        or len(sha) != 64
        or any(c not in "0123456789abcdef" for c in sha)
        or type(ref["size"]) is not int
        or ref["size"] < 0
    ):
        raise ResearchError("invalid_content", "Invalid content digest or size")
    return sha, ref["size"]


def _ensure_grants(db):
    db.execute("""CREATE TABLE IF NOT EXISTS content_grants(
        sha BLOB NOT NULL CHECK(length(sha)=32), kind TEXT NOT NULL, actor TEXT NOT NULL,
        PRIMARY KEY(sha,kind,actor)) WITHOUT ROWID""")


def grant_access(store, sha, actor):
    with store.transaction():
        _ensure_grants(store.db)
        store.db.execute("INSERT OR IGNORE INTO content_grants VALUES(?,?,?)",
                         (bytes.fromhex(sha), actor["kind"], actor["id"]))


def has_access(store, sha, actor):
    with store.lock:
        try:
            return store.db.execute("SELECT 1 FROM content_grants WHERE sha=? AND kind=? AND actor=?",
                                    (bytes.fromhex(sha), actor["kind"], actor["id"])).fetchone() is not None
        except sqlite3.OperationalError as exc:
            if str(exc) == "no such table: content_grants":
                return False
            raise


def migrate_grants(store):
    """Replace existing per-file JSON arrays once; no dual-write/read path remains."""
    if not store.db.execute("SELECT 1 FROM local WHERE namespace='content_access' LIMIT 1").fetchone():
        return
    with store.transaction():
        _ensure_grants(store.db)
        while rows := store.db.execute("SELECT key,json_type(value) AS type FROM local WHERE namespace='content_access' LIMIT 128").fetchall():
            for row in rows:
                sha = row["key"]
                if (len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha) or row["type"] != "array"
                        or store.db.execute("""SELECT 1 FROM local l,json_each(l.value) a
                            WHERE l.namespace='content_access' AND l.key=? AND CASE WHEN a.type='object'
                                THEN json_type(a.value,'$.kind') IS NOT 'text' OR json_type(a.value,'$.id') IS NOT 'text'
                                ELSE 1 END LIMIT 1""", (sha,)).fetchone()):
                    raise ResearchError("invalid_content_access", "Stored attachment access cannot be converted safely")
                store.db.execute("""INSERT OR IGNORE INTO content_grants
                    SELECT ?,json_extract(a.value,'$.kind'),json_extract(a.value,'$.id')
                    FROM local l,json_each(l.value) a WHERE l.namespace='content_access' AND l.key=?""",
                    (bytes.fromhex(sha), sha))
                store.db.execute("DELETE FROM local WHERE namespace='content_access' AND key=?", (sha,))


class _ChecksumMismatch(ValueError):
    """A complete read of this file version produced a different digest."""


def verify_file_digest(path, sha, stamp, *, check=None):
    """Verify the bytes of the same file observed before, during and after the read."""
    with path.open("rb") as stream:
        if file_stamp(os.fstat(stream.fileno())) != stamp:
            raise ValueError("file changed before reading")
        if check is None:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            hasher = hashlib.sha256()
            while True:
                check()
                block = stream.read(256 * 1024)
                if not block:
                    break
                hasher.update(block)
            actual = hasher.hexdigest()
        if file_stamp(os.fstat(stream.fileno())) != stamp:
            raise ValueError("file changed while reading")
    if file_stamp(path.stat()) != stamp:
        raise ValueError("file replaced while reading")
    if actual != sha:
        raise _ChecksumMismatch("content digest differs")


class ContentVerifier:
    def __init__(self, directory, capacity=1024):
        self.directory = directory
        self.capacity = capacity
        self._verified = OrderedDict()
        self._checking = {}
        self._lock = threading.Lock()

    def verify(self, sha, size, *, check=None):
        """Share each full digest read among callers checking the same file version."""
        path = self.directory / sha
        message = "Required content is absent or has failed integrity validation"
        try:
            while True:
                if check is not None:
                    check()
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    raise ValueError("size or file type differs")
                stamp = file_stamp(info)
                key = (sha,stamp)
                with self._lock:
                    cached = self._verified.get(sha)
                    if cached and cached[0] == stamp:
                        self._verified.move_to_end(sha)
                        if not cached[1]:
                            raise ResearchError("content_not_ready", message)
                        return path
                    pending = self._checking.get(key)
                    if pending is None:
                        pending = self._checking[key] = threading.Event()
                        break
                # Re-stat after the reader finishes, including on transient I/O failure.
                if check is None:
                    pending.wait()
                else:
                    while not pending.wait(0.05):
                        check()
            try:
                if check is None:
                    verify_file_digest(path, sha, stamp)
                else:
                    verify_file_digest(path, sha, stamp, check=check)
                self._remember(sha,stamp,True)
            except _ChecksumMismatch:
                self._remember(sha,stamp,False)
                raise
            finally:
                with self._lock:
                    del self._checking[key]
                    pending.set()
        except (OSError, ValueError) as exc:
            # A transient failure has no verdict for this stamp; a replacement
            # may already have been verified under its own stamp.
            raise ResearchError("content_not_ready", message) from exc
        return path

    def known_good(self, sha):
        """Fast path for serving a previously verified version of the same file."""
        try:
            stamp = file_stamp((self.directory / sha).stat())
        except OSError:
            return False
        with self._lock:
            return self._verified.get(sha) == (stamp,True)

    def _remember(self, sha, stamp, valid):
        with self._lock:
            self._verified[sha] = (stamp,valid)
            self._verified.move_to_end(sha)
            while len(self._verified) > self.capacity:
                self._verified.popitem(last=False)
