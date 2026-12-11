"""Discover running workbenches owned by this OS user without scanning ports."""
import json
import os
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from ..config.loader import validate_node_profile
from ..config.sources import atomic_write
from ..errors import ResearchError
from ..util import new_id


def directory():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "cordate/workbenches"


@contextmanager
def advertise(node, url):
    folder = directory()
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = folder / (new_id("node") + ".json")
    entry = {"pid":os.getpid(), "url":url, "project_id":node.config.project_id, "node_id":node.config.node_id,
             "open_path":"/open", "root":str(node.root.resolve())}
    def refresh():
        name = node.config.project.get("name") or node.config.project_id
        profile = node.local_profile()
        if entry.get("name") != name or entry.get("profile") != profile:
            atomic_write(path, json.dumps({**entry, "name":name, "profile":profile, "uid":node.node_info.uid, "publisher":bool(node.network and node.network.can_publish_common)}, ensure_ascii=False).encode())
            entry.update(name=name,profile=profile)
    refresh()
    try:
        yield refresh
    finally:
        path.unlink(missing_ok=True)


def card_profile(value, fallback=None):
    try:
        return validate_node_profile(value)
    except ResearchError:
        return fallback if fallback is not None else {}


def running(*, with_roots=False):
    items = []
    for path in directory().glob("node_*.json"):
        try:
            row = json.loads(path.read_text())
            if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ("url","project_id","name","node_id")):
                continue
            if type(row.get("pid")) is not int or row["pid"] <= 0:
                continue
            url = urlsplit(row["url"])
            if url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1", "localhost"}:
                continue
            os.kill(row["pid"], 0)
            item={key:row[key] for key in ("url","project_id","name","node_id")}
            item["profile"] = card_profile(row.get("profile", {}))
            if with_roots and isinstance(row.get("uid"), str):
                item["uid"] = row["uid"]
            if row.get("publisher"):
                item["publisher"] = True
            if with_roots and isinstance(row.get("root"), str):
                item["root"] = row["root"]
            if row.get("open_path")=="/open":
                item["open_path"]="/open"
            items.append(item)
        except ProcessLookupError:
            path.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError, OverflowError, KeyError):
            continue
    return sorted(items, key=lambda row: (row["name"],row["node_id"]))
