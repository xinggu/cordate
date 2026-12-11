"""Project-local identity and editable presentation, shared by this node's configurations."""
import copy
import errno
import json
import os
import re
import uuid
from pathlib import Path
from typing import NamedTuple

from .config.loader import validate_node_profile
from .config.sources import atomic_write
from .spaces import location
from .errors import ResearchError
from .util import file_stamp, lock_exclusive


_UNCONDITIONAL = object()


class _ProfileSnapshot(NamedTuple):
    version: tuple
    document: dict
    profile: dict | None


class NodeInfo:
    @classmethod
    def read_existing(cls,root):
        return cls(root,create=False)

    def __init__(self, root, *, create=True):
        self.path = location(Path(root))[0] / ".cordate" / "node-info.json"
        if create:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if create and not self.path.exists():
            try:
                atomic_write(self.path, json.dumps({"uid":uuid.uuid4().hex}).encode(), replace=False)
            except FileExistsError:
                pass
        self._cached = None
        self._uid = None
        self._uid = self._snapshot().document["uid"]

    @property
    def uid(self):
        return self._uid

    def _snapshot(self):
        try:
            version = file_stamp(self.path.stat())
            cached = self._cached
            if cached is not None and cached.version == version:
                return cached
            with self.path.open("rb") as source:
                version = file_stamp(os.fstat(source.fileno()))
                data = json.load(source)
                if version != file_stamp(os.fstat(source.fileno())):
                    raise ResearchError("node_info_changed", "读取期间节点资料发生变化，请重试")
        except OSError as exc:
            raise ResearchError("node_info_unavailable", "暂时无法读取本机节点资料") from exc
        except (ValueError, RecursionError) as exc:
            raise ResearchError("node_identity_invalid", "本机节点身份文件无效，请恢复原文件") from exc
        uid = data.get("uid") if isinstance(data, dict) else None
        if not isinstance(uid, str) or not re.fullmatch(r"[0-9a-f]{32}", uid):
            raise ResearchError("node_identity_invalid", "本机节点身份文件无效，请恢复原文件")
        if self.uid is not None and uid != self.uid:
            raise ResearchError("node_identity_conflict", "本机节点身份已发生冲突，请恢复原文件")
        try:
            profile = validate_node_profile(data["profile"]) if "profile" in data else None
        except ResearchError:
            profile = None  # Keep the confirmed UID and let the operator repair optional fields.
        snapshot = _ProfileSnapshot(version, data, profile)
        self._cached = snapshot
        return snapshot

    def read(self):
        return copy.deepcopy(self._snapshot().document)

    def profile(self, default):
        profile = self._snapshot().profile
        return dict(default if profile is None else profile)

    def update(self, profile, *, expected=_UNCONDITIONAL, default=None):
        clean = validate_node_profile(profile)
        # The JSON file is replaced atomically, so lock a separate stable inode.
        try:
            fd = os.open(self.path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
            with os.fdopen(fd, "r+b") as lock:
                lock_exclusive(lock.fileno(), blocking=True)
                snapshot = self._snapshot()
                current = (default or {}) if snapshot.profile is None else snapshot.profile
                if expected is not _UNCONDITIONAL and current != expected:
                    raise ResearchError("version_conflict", "节点资料已更新，请重新打开编辑")
                if snapshot.document.get("profile") != clean:
                    data = {**snapshot.document, "profile":clean}
                    atomic_write(self.path, json.dumps(data, ensure_ascii=False).encode())
        except OSError as exc:
            if exc.errno == errno.ENOSPC or exc.errno == getattr(errno, "EDQUOT", -1):
                raise ResearchError("insufficient_storage", "保存节点资料时磁盘空间或配额不足") from exc
            raise ResearchError("node_info_unavailable", "暂时无法保存本机节点资料") from exc
        return clean


def display_names(rows, identities=None, *, node_ids=None):
    """A human name may repeat. Qualify it with an owner, then number any remaining ties."""
    identities = identities or {}
    # The home page can list different local copies with the same network node ID.
    # Their card keys stay distinct while the visible fallback uses the real node ID.
    def node_id(key):
        return node_ids[key] if node_ids is not None else key

    def order(key):
        member = node_id(key)
        return identities.get(key) or member, member, key

    groups = {}
    for key, profile in rows.items():
        member = node_id(key)
        fallback = "节点" if re.fullmatch(r"node-[0-9a-f]{16,}", member) else member
        name = profile.get("display_name") or fallback
        groups.setdefault(name, []).append(key)
    names = {}
    for name, keys in groups.items():
        qualified = {}
        for key in sorted(keys, key=order):
            owner = rows[key].get("owner_name")
            label = f"{name} · {owner}" if len(keys)>1 and owner else name
            qualified.setdefault(label, []).append(key)
        for label, matches in qualified.items():
            for i, key in enumerate(matches, 1):
                names[key] = f"{label}（{i}）" if len(matches)>1 else label
    # User-chosen names can themselves end in a numbered suffix.
    assigned = set()
    for key in sorted(names, key=order):
        base = names[key]
        n = 2
        while names[key] in assigned:
            names[key] = f"{base}（{n}）"
            n += 1
        assigned.add(names[key])
    return names
