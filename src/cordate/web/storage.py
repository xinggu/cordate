"""On-demand local disk inspection, including dotfiles and SQLite sidecars."""
import os
from pathlib import Path
import sqlite3
import stat
from contextlib import closing

from cordate.errors import ResearchError


def _folder(root, relative):
    root = Path(root).resolve()
    current = root
    if relative:
        for part in relative.split("/"):
            if part in {"", ".", ".."} or "\\" in part or "\x00" in part:
                raise ResearchError("invalid_path", "请选择课题内的目录")
            current = current / part
            if current.is_symlink() or not current.is_dir():
                raise ResearchError("invalid_path", "目录不存在或是符号链接")
    return current


def inspect_folder(root, relative=""):
    folder = _folder(root, relative)
    seen = set()
    unavailable = 0

    def size(path):
        nonlocal unavailable
        try:
            st = path.lstat()
            inode = st.st_dev, st.st_ino
            allocated = 0
            if inode not in seen:
                blocks = getattr(st, "st_blocks", None)
                allocated = blocks * 512 if blocks is not None else st.st_size
                seen.add(inode)
            if stat.S_ISDIR(st.st_mode):
                count, logical = 0, 0
                for child in path.iterdir():
                    sub_count, sub_bytes, sub_disk, _ = size(child)
                    count += sub_count
                    logical += sub_bytes
                    allocated += sub_disk
                return count, logical, allocated, "directory"
            return 1, st.st_size, allocated, "link" if stat.S_ISLNK(st.st_mode) else "file"
        except FileNotFoundError:
            # A transient file may disappear between readdir and stat.
            return 0, 0, 0, "gone"
        except PermissionError:
            unavailable += 1
            return 0, 0, 0, "unreadable"

    directory_stat = folder.stat()
    blocks = getattr(directory_stat, "st_blocks", None)
    disk = blocks * 512 if blocks is not None else directory_stat.st_size
    children = []
    for child in sorted(folder.iterdir()):
        n, logical, allocated, kind = size(child)
        if kind != "gone":
            disk += allocated
            children.append({"name": child.name, "kind": kind, "files": n, "bytes": logical, "allocated": allocated})
    return {"path":relative, "entries":children, "files":sum(c["files"] for c in children),
            "bytes":sum(c["bytes"] for c in children), "allocated":disk, "unreadable":unavailable,
            "block_sizes":blocks is not None}


def database_counts(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as conn:
        conn.execute("BEGIN")
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        counts = {}
        for name, in tables:
            quoted = '"' + name.replace('"', '""') + '"'
            counts[name] = conn.execute("SELECT count(*) FROM "+quoted).fetchone()[0]
        return {"tables":counts,
                "local":dict(conn.execute("SELECT namespace,count(*) FROM local GROUP BY namespace")),
                "materials":dict(conn.execute("SELECT material,count(*) FROM records GROUP BY material")),
                "page_bytes":conn.execute("PRAGMA page_size").fetchone()[0],
                "free_pages":conn.execute("PRAGMA freelist_count").fetchone()[0]}
