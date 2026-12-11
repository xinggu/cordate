"""Local developer revisions of reusable prompts. Project copies retain their own lifecycle."""
from contextlib import closing
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sqlite3

from ..errors import ResearchError
from .sources import profile_library

HEADINGS = ("输入材料", "执行任务", "执行方法", "产出与完成条件", "约束")
FRAMEWORK = ("材料目录", "state 材料权限", "角色提示词")
CONTENT = "{{内容}}"


@lru_cache(maxsize=1)
def starter_defaults():
    return json.loads(Path(__file__).resolve().parents[1].joinpath("role-starters.json").read_text(encoding="utf-8"))


def _database():
    return profile_library().parent / "developer" / "prompts.sqlite3"


def overrides(source):
    path = _database()
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='prompts'").fetchone():
            return {}
        return dict(db.execute("SELECT name,body FROM prompts WHERE source=?", (source,)))


def revision(original, current):
    return hashlib.sha256(json.dumps([original, current], ensure_ascii=False).encode()).hexdigest()


def save_override(source, name, original, expected, body):
    if body is not None:
        if not isinstance(body, str) or not body.strip() or len(body.encode()) > 4_000_000:
            raise ResearchError("invalid_prompt", "请输入非空提示词，正文最多 4 MB")
        if source == "framework" and body.count(CONTENT) != 1:
            raise ResearchError("invalid_prompt", "请保留一个 {{内容}}，运行器在这里插入本轮实际资料")
        if source == "starters":
            sections = body.split("## ")[1:]
            if [s.partition("\n")[0] for s in sections] != list(HEADINGS) or any(not s.partition("\n")[2].strip() for s in sections):
                raise ResearchError("invalid_prompt", "角色模板需要依次填写全部五个栏目")
    path = _database()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS prompts(source TEXT,name TEXT,body TEXT NOT NULL,PRIMARY KEY(source,name))")
        row = db.execute("SELECT body FROM prompts WHERE source=? AND name=?", (source, name)).fetchone()
        if revision(original, row[0] if row else None) != expected:
            raise ResearchError("version_conflict", "提示词已更新。请重新载入并核对你的修改。")
        if body is None or body == original:
            db.execute("DELETE FROM prompts WHERE source=? AND name=?", (source, name))
            body = None
        else:
            db.execute("INSERT OR REPLACE INTO prompts VALUES(?,?,?)", (source, name, body))
    return {"text": original if body is None else body, "modified": body is not None, "version": revision(original, body)}


def starters():
    edits = overrides("starters")
    return [{**row, "body": edits.get(row["id"], row["body"])} for row in starter_defaults()]


def scheme_scope(base):
    return "scheme/" + ("research" if base in {"api", "demo"} else base)


def scheme_edits(base, files):
    # A stored adjustment only replaces a member of this version of the source.
    return {key: text.encode() for key, text in overrides(scheme_scope(base)).items() if key in files}


def prompt_index(config):
    """Index every authored prompt plus the text inputs referenced by its consumers."""
    uses = {}
    def add(path, who, kind):
        if path:
            uses.setdefault(path, []).append(f"{who} · {kind}")

    owners = [(f"角色 {k}", v) for k, v in config.characters.items()]
    owners.extend((f"实例组 {k}", v) for k, v in config.groups.items())
    owners.extend((f"流程 {k} / {step['id']}", step) for k, v in config.flows.items() for step in v["steps"])
    for who, owner in owners:
        add(owner.get("prompt"), who, "提示词")
        for key, label in (("instruction_assets", "指令协议"), ("required_assets", "必读材料"), ("reference_assets", "按需读取")):
            for path in owner.get(key, ()):
                add(path, who, label)
    items = {}
    for path, raw in config._files.items():
        authored = path.startswith("prompts/")
        archive = path.startswith("assets/upstream/")
        parts = Path(path)
        archive_prompt = archive and (any("prompt" in part.lower() for part in parts.parts)
                                      or parts.name in {"SKILL.md", "AGENTS.md"} or "contracts" in parts.parts)
        if not (authored or path in uses or archive_prompt):
            continue
        if path == "project.yaml":
            text = config.problem
        else:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
        editable = not archive and (authored or (path.startswith("assets/") and parts.suffix.lower() in {".md", ".txt", ".tex"}))
        kind = "提示词" if authored else "归档原文" if archive else "题面" if path == "project.yaml" else "输入资料"
        items[path] = {"name": path, "label": parts.name, "kind": kind, "uses": uses.get(path, []),
                       "editable": editable, "text": text}
    return items
