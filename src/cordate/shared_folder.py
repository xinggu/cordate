"""Materialize the project's shared attachment records in operator-selected directories."""

import asyncio
from contextlib import contextmanager, suppress
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import time
import unicodedata
from uuid import uuid4

from .config.loader import FILE_MATERIAL_KINDS
from .errors import ResearchError
from .spaces import INPUTS, SHARED_FOLDER, location
from .util import await_owned, digest, file_stamp, utc_now

MATERIAL = "shared_files"
FILE_MATERIALS = "file-materials"
FILE_CONFLICTS = "file-conflicts"
SCHEMA = """name: 共享文件夹
kind: folder
domain_fields:
  path:
    type: string
    required: true
    description: 文件在共享目录中的相对路径。
"""
DIRECTORY = "directory"


def relative_path(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise ResearchError("invalid_path", "请填写共享目录中的相对路径")
    parts = value.split("/")
    if any(
        not p
        or p.casefold() in (".", "..", ".git", ".cordate", ".ds_store")
        or p.casefold().startswith(".cordate-")
        or p.endswith((" ", "."))
        or PureWindowsPath(p).is_reserved()
        or any(0xD800 <= ord(char) <= 0xDFFF for char in p)
        or len(p.encode()) > 255
        or any(ord(c) < 32 or c in '<>:"\\|?*' for c in p)
        for p in parts
    ):
        raise ResearchError("invalid_path", "共享路径包含无效或保留的文件名")
    return unicodedata.normalize("NFC", value)


def validate_entry(store, material, owner, record, old):
    path = relative_path(record["domain"].get("path"))
    if record["domain"]["path"] != path:
        raise ResearchError("invalid_path", "请使用规范化的共享文件名")
    if (record["record_type"] == "file") != bool(record.get("content_ref")):
        raise ResearchError("invalid_record", "文件需要附件，目录使用普通记录")
    # The folded key is internal metadata. Ordered state decisions serialize two
    # writers that both observed an absent file, including case-only collisions.
    record["_folder_key"] = path.casefold()
    active = "json_extract(body,'$.record_state')='active' AND json_extract(body,'$._folder_key') IS NOT NULL"
    key = "json_extract(body,'$._folder_key')"
    store.db.execute(f"CREATE INDEX IF NOT EXISTS material_folder_paths ON records(material,owner,{key}) WHERE {active}")
    rows = (f"SELECT id,json_extract(body,'$.domain.path'),json_extract(body,'$.record_type') FROM records "
            f"WHERE {active} AND material=? AND owner=?")
    prefixes = path.split("/")
    old_id = old["id"] if old else ""
    for i in range(1, len(prefixes) + 1):
        prefix = "/".join(prefixes[:i])
        folded = prefix.casefold()
        row = store.db.execute(rows + f" AND {key}=? AND id<>? LIMIT 1", (material, owner, folded, old_id)).fetchone()
        if row and (i == len(prefixes) or row[2] == "file" or row[1] != prefix):
            raise ResearchError("conflict", "共享路径已有另一个文件版本或目录结构冲突")
        child = store.db.execute(
            rows + f" AND {key}>=? AND {key}<? AND id<>? LIMIT 1", (material, owner, folded + "/", folded + "0", old_id)
        ).fetchone()
        if child and (
            not child[1].startswith(prefix + "/")
            or (i == len(prefixes) and record["record_type"] == "file")
        ):
            raise ResearchError("conflict", "共享文件与已有目录结构冲突")


def signature(record):
    if record is None:
        return None
    return record["content_ref"]["sha256"] if record["record_type"] == "file" else DIRECTORY


def safe_child(root, name):
    path = root
    for part in relative_path(name).split("/"):
        path = path / part
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ResearchError("invalid_path", "共享路径中包含链接")
    if root.resolve() != root or not path.resolve().is_relative_to(root):
        raise ResearchError("invalid_path", "共享目录的位置发生变化")
    return path


@contextmanager
def anchored_parent(path, *, create=False):
    # Reopen every component without following symlinks. A concurrent rename cannot
    # redirect operations through a different parent between validation and use.
    from .tools.workspace import _directory

    parent = path.parent
    with _directory(Path(parent.anchor), parent.parts[1:], create=create) as handle:
        yield (path.name, handle) if isinstance(handle, int) else (handle / path.name, None)


@contextmanager
def open_regular(path):
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    with anchored_parent(path) as (name, directory):
        with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
            initial = os.fstat(stream.fileno())
            if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1:
                raise ResearchError("invalid_path", "共享文件必须是独立的普通文件")
            yield stream
            if file_stamp(initial) != file_stamp(os.stat(name, dir_fd=directory, follow_symlinks=False)):
                raise ResearchError("folder_changed", "同步期间文件已改变，请重试")


def scan(root, cache):
    if not root.is_dir() or root.resolve() != root:
        raise ResearchError("folder_offline", "同步目录已离线或指向了其他位置")
    result, stamps = {}, {}

    def failed(error):
        raise error

    for parent, dirs, files in os.walk(root, onerror=failed):
        for names in (dirs, files):
            names[:] = [
                n
                for n in names
                if n not in (".git", ".cordate", ".DS_Store") and not n.startswith(".cordate-")
            ]
            for n in names:
                path = Path(parent) / n
                name = relative_path(path.relative_to(root).as_posix())
                safe_child(root, name)
                if name in result:
                    raise ResearchError("conflict", "存在规范化后同名的文件")
                if names is dirs:
                    result[name] = DIRECTORY
                    continue
                stamp = file_stamp(path.lstat())
                if cache.get(name, (None,))[0] == stamp:
                    sha = cache[name][1]
                else:
                    with open_regular(path) as data:
                        sha = hashlib.file_digest(data, "sha256").hexdigest()
                result[name] = sha
                stamps[name] = stamp, sha
    return result, stamps


def apply_local(root, name, current, wanted, source, stamp):
    path = safe_child(root, name)
    with anchored_parent(path, create=wanted is not None) as (leaf, directory):

        def inspect():
            try:
                return os.stat(leaf, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return None

        def verify():
            actual = inspect()
            if current is None:
                matches = actual is None
            elif current == DIRECTORY:
                matches = actual is not None and stat.S_ISDIR(actual.st_mode)
            else:
                matches = actual is not None and file_stamp(actual) == stamp
            if not matches:
                raise ResearchError("folder_changed", "扫描后文件已改变，请重试")

        verify()
        if wanted in (None, DIRECTORY):
            if current == DIRECTORY:
                os.rmdir(leaf, dir_fd=directory)
            elif current is not None:
                os.unlink(leaf, dir_fd=directory)
            if wanted == DIRECTORY:
                os.mkdir(leaf, mode=0o700, dir_fd=directory)
            return
        temp_name = ".cordate-transfer-" + uuid4().hex
        temp = temp_name if directory is not None else path.parent / temp_name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            with (
                os.fdopen(os.open(temp, flags, 0o600, dir_fd=directory), "wb") as out,
                source.open("rb") as src,
            ):
                shutil.copyfileobj(src, out)
                out.flush()
                os.fsync(out.fileno())
            verify()
            if current == DIRECTORY:
                os.rmdir(leaf, dir_fd=directory)
            os.replace(temp, leaf, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=directory)


def _retain(path, destination, name):
    target = safe_child(destination, uuid4().hex + "/" + name)
    with anchored_parent(target, create=True) as (leaf, directory), open_regular(path) as src:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(leaf, flags, 0o600, dir_fd=directory), "wb") as out:
            shutil.copyfileobj(src, out)
    return str(target)


async def io(fn, *args):
    return await await_owned(asyncio.create_task(asyncio.to_thread(fn, *args)))


class SharedFolder:
    def __init__(self, node, material=MATERIAL):
        self.node = node
        self.material = material
        self.project, self.space = location(node.root)
        self.namespace = "folder_sync" if material == MATERIAL else "folder_sync:" + material
        self.private = node.private
        self.lock = asyncio.Lock()
        self.cache = {}
        self._inventory_version = None
        self._inventory = {}
        self.last_check = 0.0
        self.busy = False
        self.error = None
        self.progress = ""
        self.first_run = False

    @property
    def enabled(self):
        return self.schema.get("kind") in FILE_MATERIAL_KINDS

    @property
    def schema(self):
        return self.node.config.states.get(self.material, {})

    @property
    def private_files(self):
        return self.schema.get("scope") == "node_private"

    @property
    def root(self):
        shared = self.project / SHARED_FOLDER / (self.space or "")
        if self.material == MATERIAL:
            return shared
        schema = self.schema
        base = (
            self.project / INPUTS / FILE_MATERIALS / (self.space or "default")
            / ("local" if self.private_files else "shared")
        )
        directory = schema["directory"]
        if schema["kind"] == "folder":
            return base / "folders" / directory / "files"
        parent = schema.get("folder")
        if parent == MATERIAL:
            return shared / ".cordate-materials" / directory
        if parent:
            return base / "folders" / self.node.config.states[parent]["directory"] / "materials" / directory
        return base / "other" / directory

    def principal(self):
        operator = self.node.operator()
        return replace(operator, kind="local_file_operator") if self.private_files else operator

    def readable(self):
        policy = self.node.state.node_policy()
        return policy is None or bool(policy["materials"].get(self.material, {}).get("read"))

    def meta(self, key, default=None):
        return self.node.store.get_local(self.namespace, key) or default

    def put(self, key, value):
        self.node.store.put_local(self.namespace, key, value)

    def status(self):
        if self.enabled and not self.readable():
            return None
        return {
            "enabled": self.enabled,
            "folder": str(self.root),
            "mirror": self.meta("mirror", ""),
            "last_sync": self.meta("last_sync"),
            "conflicts": self.meta("conflicts", []),
            "busy": self.busy,
            "progress": self.progress,
            "error": self.error,
        }

    async def enable(self):
        if not self.enabled:
            if MATERIAL in self.node.config.states:
                raise ResearchError("conflict", "方案中已存在同名的其他材料")
            save = self.node.publish_config if self.node.network else self.node.edit_config
            receipt = await save({"states/shared_files.yaml": SCHEMA}, self.node.config.version)
            if receipt.get("status") == "rejected":
                raise ResearchError("folder_configuration", "共享文件夹配置被拒绝", receipt)
            if self.node.network and not self.node.state.ready:
                await self.node.network.probe(wait_for_drafts=False, wait_for_outbox=False)
            if not self.enabled or not self.node.state.ready:
                return {
                    "pending": True,
                    "message": "配置已提交，正在等待节点启用共享文件夹",
                    "receipt": receipt,
                }
        return await self.sync()

    async def mirror(self, raw):
        async with self.lock:
            if not isinstance(raw, str):
                raise ResearchError("invalid_path", "请选择本地同步目录")
            if raw:
                p = Path(raw).expanduser()
                project = location(self.node.root)[0]
                if not p.is_absolute() or not p.is_dir() or p.is_symlink():
                    raise ResearchError("invalid_path", "请选择本机已有的目录")
                p = p.resolve()
                if (
                    p.is_relative_to(project)
                    or project.is_relative_to(p)
                    or p == Path.home()
                    or p == Path(p.anchor)
                ):
                    raise ResearchError("invalid_path", "请选择课题之外独立存在的目录")
                self.check_directory(p, rebind=True)
                raw = str(p)
            self.put("mirror", raw)
        return await self.sync()

    def check_directory(self, root, *, rebind=False):
        try:
            info = root.lstat()
        except FileNotFoundError as exc:
            raise ResearchError("folder_offline", "同步目录已离线或不在原位置") from exc
        if not stat.S_ISDIR(info.st_mode) or root.resolve() != root:
            raise ResearchError("folder_offline", "同步目录已离线或不在原位置")
        key = "directory:" + str(root)
        identity = [info.st_dev, info.st_ino]
        old = self.meta(key)
        if old == identity:
            return
        if old and not rebind:
            raise ResearchError("folder_offline", "原同步目录已被替换，请恢复原目录或重新保存映射")
        with self.node.store.transaction():
            self.node.store.db.execute(
                "DELETE FROM local WHERE namespace=?", ("folder_base:" + str(root),)
            )
            self.put(key, identity)
        self.cache.pop(root, None)

    def inventory_version(self):
        store = self.node.store
        store.track_material_generation(self.material)
        with store.lock:
            generation = store.db.execute(
                "SELECT generation FROM completion_generations WHERE material=?", (self.material,)
            ).fetchone()[0]
        return self.node.config.version, generation

    async def records(self):
        principal = self.principal()
        self.node.state._guard(principal).specs("read", self.material)
        version = None if self.private_files else self.inventory_version()
        if version is not None and version == self._inventory_version:
            return self._inventory
        args = {
            "material": self.material,
            "limit": 200,
            "fields": ["id", "domain.path", "record_type", "content_ref"],
        }
        files = {}
        while True:
            page = await self.node.state.call("state.query", args, principal)
            files.update((item["domain"]["path"], item) for item in page["items"])
            if not page.get("next_cursor"):
                if version is not None and self.inventory_version() == version:
                    self._inventory, self._inventory_version = files, version
                return files
            args["cursor"] = page["next_cursor"]

    async def push(self, root, name, value, record):
        node = self.node
        principal = self.principal()
        args = {"material": self.material}
        if record:
            args["id"] = record["id"]
        if value is None:
            action = "invalidate"
            args["reason"] = "同步目录中已删除"
        else:
            entry = {"record_type": "item" if value == DIRECTORY else "file", "domain": {"path": name}}
            if value != DIRECTORY:

                def upload():
                    with open_regular(safe_child(root, name)) as stream:
                        return node.state.import_content_stream(stream, principal=principal)

                entry["content_ref"] = await io(upload)
                if entry["content_ref"]["sha256"] != value:
                    raise ResearchError("folder_changed", "上传期间文件已改变")
            action = "replace" if record else "append"
            args["replacement" if record else "entry"] = entry
            if record:
                args["reason"] = "同步目录中已更新"
        result = await node.state.call("state." + action, args, principal)
        if result["status"] != "committed":
            error = result.get("error", {})
            raise ResearchError(
                error.get("code", "folder_pending"),
                error.get("message", "目录更改尚未确认，请重试"),
                result,
            )

    async def reconcile(self, root):
        self.check_directory(root, rebind=root == self.root)
        remote = await self.records()
        policy = self.node.state.node_policy()
        writable = policy is None or policy["materials"].get(self.material, {}).get("write")
        local, stamps = await io(scan, root, self.cache.get(root, {}))
        self.cache[root] = stamps
        namespace = "folder_base:" + str(root)
        with self.node.store.lock:
            base = {
                r[0]: json.loads(r[1])
                for r in self.node.store.db.execute(
                    "SELECT key,value FROM local WHERE namespace=?", (namespace,)
                )
            }
        names = set(local) | set(remote) | set(base)

        def order(name):
            # Delete absent descendants before removing their parents; construct parents first.
            removal = (name not in local or name not in remote) and name in base
            return (0, -name.count("/"), name) if removal else (1, name.count("/"), name)

        for name in sorted(names, key=order):
            old, here, rec = base.get(name), local.get(name), remote.get(name)
            there = signature(rec)
            self.progress = name
            if here != there:
                if there == old and writable:
                    await self.push(root, name, here, rec)
                    there = here
                else:
                    conflicts = self.meta("conflicts", []) if here != old else []
                    conflict_id = digest([str(root), name, here, rec["id"] if rec else None])
                    if here != old and not any(c["id"] == conflict_id for c in conflicts):
                        # Retain the local alternative before applying the network version.
                        saved = (
                            await io(_retain, safe_child(root, name), self.private / FILE_CONFLICTS, name)
                            if here not in (None, DIRECTORY)
                            else None
                        )
                        entry = {
                            "id": conflict_id,
                            "path": name,
                            "local": saved,
                            "change": "删除" if here is None else "本机修改",
                            "local_version": here,
                            "shared_id": rec["id"] if rec else None,
                            "time": utc_now(),
                        }
                        self.put("conflicts", [entry, *conflicts])
                    source = None
                    if there not in (DIRECTORY, None):
                        source, _ = await io(
                            self.node.state.resolve_content, self.material, rec["id"], self.principal()
                        )
                    await io(
                        apply_local,
                        root,
                        name,
                        here,
                        there,
                        source,
                        stamps.get(name, (None,))[0],
                    )
            if there != old:
                if there is None:
                    self.node.store.delete_local(namespace, name)
                else:
                    self.node.store.put_local(namespace, name, there)

    async def resolve(self, conflict_id, choice):
        if choice not in ("local", "shared"):
            raise ResearchError("invalid_action", "请选择共享版本或本机版本")
        async with self.lock:
            conflicts = self.meta("conflicts", [])
            item = next((c for c in conflicts if c["id"] == conflict_id), None)
            if item is None:
                raise ResearchError("not_found", "冲突已处理")
            if choice == "local":
                rec = (await self.records()).get(item["path"])
                if (rec and rec["id"]) != item["shared_id"] and signature(rec) != item["local_version"]:
                    raise ResearchError("conflict", "共享文件已再次改变，请比较最新文件与保留的本机副本")
                value = item["local_version"]
                base = self.root
                if value not in (None, DIRECTORY):
                    saved = Path(item["local"])
                    base = saved.parents[len(item["path"].split("/")) - 1]
                    if base.parent != self.private / FILE_CONFLICTS:
                        raise ResearchError("invalid_path", "本机冲突副本位置无效")
                if value != signature(rec):
                    await self.push(base, item["path"], value, rec)
            self.put("conflicts", [c for c in conflicts if c["id"] != conflict_id])
        return await self.sync()

    async def sync(self, *, due=False):
        async with self.lock:
            if not self.enabled:
                raise ResearchError("folder_disabled", "请先启用共享文件夹")
            if due and self.first_run and time.monotonic() - self.last_check < 5:
                return self.status()
            self.busy = True
            try:
                self.node.state._guard(self.principal()).specs("read", self.material)
                if not self.root.exists() and self.meta("initialized"):
                    raise ResearchError("folder_offline", "共享目录已离线，请恢复原位置")
                if self.root.resolve() != self.root:
                    raise ResearchError("invalid_path", "共享目录不能经过链接")
                self.root.mkdir(parents=True, exist_ok=True)
                if not self.meta("initialized"):
                    self.put("initialized", True)
                await self.reconcile(self.root)
                if mirror := self.meta("mirror"):
                    await self.reconcile(Path(mirror))
                    await self.reconcile(self.root)
                self.put("last_sync", utc_now())
                self.error = None
                self.last_check = time.monotonic()
                self.first_run = True
            except (ResearchError, OSError) as exc:
                self.error = str(exc)
                if isinstance(exc, OSError):
                    raise ResearchError("folder_io", "无法同步文件夹：" + str(exc)) from exc
                raise
            finally:
                self.busy = False
                self.progress = ""
            return self.status()
