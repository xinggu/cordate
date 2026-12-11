"""Reusable encrypted publication files, derived from durable signed envelopes."""
from collections import OrderedDict
import hashlib
import json
import logging
import re
import os
from stat import S_ISREG
import time

from cordate.config.loader import freeze
from cordate.config.sources import atomic_write
from cordate.errors import ResearchError
from cordate.network.security import open_publication, unb64
from cordate.state.content import verify_file_digest
from cordate.util import canonical_json, digest, file_stamp

WRITE_MARKER_PREFIX = ".publication-installing-"
ACCESS_INTERVAL = 300


class PublicationCache:
    def __init__(self, store):
        self.store = store
        self.revision = None
        self.bundle = None
        self._verified = OrderedDict()
        with store.transaction():
            for event, condition in (
                ("INSERT", "NEW.namespace='publication' AND NEW.key='current'"),
                ("DELETE", "OLD.namespace='publication' AND OLD.key='current'"),
                ("UPDATE", "(NEW.namespace='publication' AND NEW.key='current') OR (OLD.namespace='publication' AND OLD.key='current')"),
            ):
                store.db.execute(f"""CREATE TRIGGER IF NOT EXISTS publication_revision_{event}
                    AFTER {event} ON local WHEN {condition} BEGIN
                    INSERT INTO local(namespace,key,value) VALUES('publication_cache','revision',json_quote(hex(randomblob(16))))
                    ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value;
                    END""")
            store.db.execute("""INSERT OR IGNORE INTO local VALUES(
                'publication_cache','revision',json_quote(hex(randomblob(16))))""")

    def current(self):
        with self.store.lock:
            revision, body = self.store.db.execute("""WITH stamp(value) AS MATERIALIZED
                (SELECT (SELECT value FROM local WHERE namespace='publication_cache' AND key='revision'))
                SELECT value, CASE WHEN value IS NULL OR value IS NOT ?
                    THEN (SELECT value FROM local WHERE namespace='publication' AND key='current') END FROM stamp""",
                (self.revision,)).fetchone()
            if revision is None or revision != self.revision:
                self.bundle = freeze(json.loads(body)) if body else None
                self.revision = revision
            if self.bundle is None:
                raise ResearchError("publication_not_verified", "No signed current publication is available")
            return self.bundle

    @staticmethod
    def validate_reference(ref):
        if (not isinstance(ref,dict) or set(ref) != {"sha256","size"} or type(ref["size"]) is not int
                or ref["size"] <= 0 or not isinstance(ref["sha256"],str)
                or not re.fullmatch("[0-9a-f]{64}",ref["sha256"])):
            raise ResearchError("invalid_transfer", "Invalid publication transfer reference")
        return ref

    def _path(self, sha):
        return self.store.content_dir / ("publication-" + sha)

    def submitted_files(self, operation_id, project_id, publisher):
        entry = self.store.get_local("publication_submissions",operation_id)
        if not entry:
            raise ResearchError("not_found","此操作没有登记工作台提交文件")
        meta,ref = entry["metadata"],self.validate_reference(entry["transfer"])
        if operation_id != "publication:"+meta["sha256"] or meta["publisher"] != publisher:
            raise ResearchError("publication_mismatch","发布记录与原操作不一致")
        # A transfer can be swept only after its exact envelope is durable in SQLite.
        try:
            with self._path(ref["sha256"]).open("rb") as stream:
                data = stream.read(ref["size"]+1)
        except FileNotFoundError:
            data = None
        if data is not None and len(data)==ref["size"] and digest(data)==ref["sha256"]:
            envelope = json.loads(data)
        else:
            staged = self.store.get_local("staged_publications",meta["sha256"])
            envelope = staged.get("bundle") if staged else None
            if envelope is None or digest(envelope)!=ref["sha256"]:
                raise ResearchError("publication_unavailable","暂时无法读取原发布包")
        key = unb64(self.store.get_local("publication","encryption_key"))
        files,verified = open_publication(envelope,key,publisher,meta["md5"],project_id,paths=set(entry["paths"]))
        if any(verified.get(k)!=v for k,v in meta.items()):
            raise ResearchError("publication_mismatch","发布文件与登记的原操作不一致")
        overrides = self.store.get_local("publication_source_overrides",operation_id,{})
        hashes = entry.get("original_hashes",{})
        if overrides.keys()!=hashes.keys() or any(digest(text.encode("utf-8"))!=hashes[p] for p,text in overrides.items()):
            raise ResearchError("publication_unavailable","本机留存的原文与提交记录不符")
        try:
            sources = {p:overrides[p] if p in overrides else files[p].decode("utf-8") for p in entry["paths"]}
        except (KeyError,UnicodeError) as exc:
            raise ResearchError("publication_unavailable","未能完整读取原操作的提交文件") from exc
        return {"operation_id":operation_id,"base_version":entry["base_version"],"files":sources}

    def retain_policy_conflict(self, ref, data):
        """Keep at most one authenticated offer for local repair. It has no staging or serving rights."""
        with self.store.transaction():
            self.store.db.execute("DELETE FROM local WHERE namespace='publication_retry' AND key<>?", (ref["sha256"],))
            self.store.db.execute("INSERT OR REPLACE INTO local VALUES('publication_retry',?,?)",
                                  (ref["sha256"],data.decode("utf-8")))

    def policy_retry_bytes(self, ref):
        raw = self.store.get_local_json("publication_retry",ref["sha256"])
        if isinstance(raw,str):
            data = raw.encode("utf-8")
            if len(data) == ref["size"] and hashlib.sha256(data).hexdigest() == ref["sha256"]:
                return data
        return None

    def _remember(self, sha, stamp, last_used=None):
        self._verified[sha] = stamp, last_used
        self._verified.move_to_end(sha)
        if len(self._verified)>16:
            self._verified.popitem(last=False)

    def valid_file(self, ref):
        sha = ref["sha256"]
        path = self._path(sha)
        try:
            info = path.lstat()
            if not S_ISREG(info.st_mode) or info.st_size != ref["size"]:
                return False
            stamp = file_stamp(info)
            verified = self._verified.get(sha)
            now = time.time()
            if verified and verified[0] == stamp:
                last_used = verified[1]
            else:
                verify_file_digest(path, sha, stamp)
                if file_stamp(path.lstat()) != stamp:
                    return False
                last_used = None
                if now - info.st_mtime >= ACCESS_INTERVAL:
                    sample = self.store.get_local("publications", sha, {}).get("access", {})
                    if sample.get("stamp") == list(stamp):
                        last_used = sample["last_used"]
            if now - (info.st_mtime if last_used is None else last_used) >= ACCESS_INTERVAL:
                last_used = now
                with self.store.transaction():
                    meta = self.store.get_local("publications", sha)
                    if meta is not None:
                        self.store.put_local("publications", sha, {**meta, "access":{
                            "stamp":list(stamp), "last_used":last_used}})
                    if file_stamp(path.lstat()) != stamp:
                        return False
            self._remember(sha, stamp, last_used)
            return True
        except (FileNotFoundError, ValueError):
            return False

    def discard_transfer(self, sha, *, cutoff=None):
        """Remove only a verified file whose exact envelope is stored in SQLite."""
        path = self._path(sha)
        meta = self.store.get_local("publications",sha)
        if not meta or path.is_symlink():
            return False
        if cutoff is not None:
            try:
                info = path.lstat()
            except FileNotFoundError:
                return False
            if not S_ISREG(info.st_mode):
                return False
            sample = meta.get("access", {})
            last_used = sample["last_used"] if sample.get("stamp") == list(file_stamp(info)) else info.st_mtime
            if last_used + ACCESS_INTERVAL >= cutoff:
                return False
        try:
            current = self.current()
        except ResearchError as exc:
            if exc.code != "publication_not_verified":
                raise
            current = None
        source = meta.get("source")
        if source is None and path.is_file():
            try:
                source = json.loads(path.read_bytes()).get("body",{}).get("sha256")
            except (ValueError,AttributeError):
                return False
        if current and source == current["body"]["sha256"]:
            return False
        stage = self.store.get_local("staged_publications",source or "") or {}
        bundle = stage.get("bundle")
        if not bundle:
            return False
        encoded = canonical_json(bundle).encode()
        if digest(encoded)!=sha or len(encoded)!=meta["size"]:
            return False
        # The durable duplicate is byte-for-byte identical, including signature.
        path.unlink(missing_ok=True)
        self._verified.pop(sha,None)
        if "access" in meta:
            self.store.put_local("publications", sha, {key:value for key,value in meta.items() if key != "access"})
        return True

    @staticmethod
    def _encode(bundle):
        data = canonical_json(bundle).encode()
        return data, {"sha256":digest(data),"size":len(data)}

    def prepare_outgoing(self,bundle):
        # The publisher owns this private path under its submission lock. No
        # transfer is advertised until the job and its receipt can be registered.
        data,ref = self._encode(bundle)
        scratch = self.store.content_dir/".outgoing-publication"
        with os.fdopen(os.open(scratch,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        return ref

    def begin_outgoing_install(self,ref):
        if not self._path(ref["sha256"]).exists():
            # A crash after rename but before SQLite commit otherwise leaves
            # an unowned package indistinguishable from a historical transfer.
            self.store.put_local("publication_cache","installing",ref["sha256"])

    def install_outgoing(self,ref,source):
        path = self._path(ref["sha256"])
        (self.store.content_dir/".outgoing-publication").replace(path)
        self._remember(ref["sha256"],file_stamp(path.lstat()))
        self._register(ref,source)
        self.store.delete_local("publication_cache","installing")

    def recover_outgoing(self):
        sha = self.store.get_local("publication_cache","installing")
        if sha is not None:
            if isinstance(sha,str) and re.fullmatch("[0-9a-f]{64}",sha) and not self.store.get_local("publications",sha):
                self._path(sha).unlink(missing_ok=True)
            self.store.delete_local("publication_cache","installing")
        (self.store.content_dir/".outgoing-publication").unlink(missing_ok=True)

    def _register(self,ref,source):
        sha = ref["sha256"]
        meta = {"path":str(self._path(sha)), "size":ref["size"], "source":source}
        stamp, last_used = self._verified.get(sha, (None, None))
        if last_used is not None:
            meta["access"] = {"stamp":list(stamp), "last_used":last_used}
        self.store.put_local("publications", sha, meta)

    def recover_write(self, sha):
        """Resolve a marked new file after a transaction or process exits."""
        marker = self.store.content_dir / (WRITE_MARKER_PREFIX + sha)
        with self.store.lock:
            try:
                if marker.is_symlink() or not marker.is_file():
                    return
                if self.store.get_local("publications", sha) is None:
                    path = self._path(sha)
                    if not path.is_symlink() and path.is_file():
                        path.unlink(missing_ok=True)
                    self._verified.pop(sha, None)
                marker.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).warning("Could not recover an interrupted publication cache write", exc_info=True)

    def write(self, bundle):
        data,ref = self._encode(bundle)
        sha = ref["sha256"]
        path = self._path(sha)
        with self.store.lock:
            needs_file = not self.valid_file(ref)
            fresh = needs_file and not path.is_symlink() and not path.exists()
            if fresh:
                marker = self.store.content_dir / (WRITE_MARKER_PREFIX + sha)
                try:
                    marker.touch(mode=0o600, exist_ok=False)
                except FileExistsError:
                    if marker.is_symlink() or not marker.is_file():
                        raise
            try:
                if needs_file:
                    atomic_write(path,data)
                    self._remember(sha,file_stamp(path.lstat()))
                self._register(ref,bundle["body"]["sha256"])
            finally:
                if fresh:
                    self.store.when_transaction_ends(self.recover_write, sha)
        return ref

    def transfer(self):
        with self.store.lock:
            bundle = self.current()
            cached = self.store.get_local("publication_cache","transfer")
            if cached and cached["revision"] == self.revision and self.valid_file(cached["ref"]):
                ref = cached["ref"]
                meta = {"path":str(self._path(ref["sha256"])),"size":ref["size"],"source":bundle["body"]["sha256"]}
                registered = self.store.get_local("publications", ref["sha256"], {})
                if any(registered.get(key) != value for key,value in meta.items()):
                    self._register(ref, meta["source"])
                return dict(ref)
            ref = self.write(bundle)
            self.store.put_local("publication_cache","transfer",{"revision":self.revision,"ref":ref})
            return ref

    def read_path(self, sha):
        if not isinstance(sha,str) or not re.fullmatch("[0-9a-f]{64}",sha):
            raise ResearchError("invalid_transfer", "Invalid publication digest")
        meta = self.store.get_local("publications",sha)
        if not meta:
            raise ResearchError("checkpoint_expired", "Requested publication is no longer staged")
        ref = {"sha256":sha,"size":meta["size"]}
        if self.valid_file(ref):
            return self._path(sha)
        bundle = self.current()
        data = canonical_json(bundle).encode()
        if digest(data) != sha or len(data) != ref["size"]:
            staged = self.store.get_local("staged_publications",meta.get("source","")) or {}
            bundle = staged.get("bundle")
            if not bundle or digest(canonical_json(bundle).encode()) != sha:
                raise ResearchError("publication_unavailable","The staged publication file must be restored")
        restored = self.write(bundle)
        if restored != ref:
            raise ResearchError("publication_mismatch","Stored publication differs from its transfer reference")
        return self._path(sha)
