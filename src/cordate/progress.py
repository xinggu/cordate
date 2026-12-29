"""Immutable, project-local research progress captured from a single committed database view."""
from __future__ import annotations

import base64
from contextlib import closing, ExitStack
from collections import Counter
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from stat import S_ISREG
import tempfile

from .config.sources import atomic_write
from .errors import ResearchError
from .spaces import INPUTS, PROGRESS, STATE, check_key, historical_field_orders, ordered_fields
from .state.content import _ChecksumMismatch, verify_file_digest
from .state.permissions import project_fields
from .util import canonical_json, digest, file_stamp, utc_now

READER = "project.read_progress"
KINDS = {"project_goal":"项目目标状态", "graph":"图", "list":"列表", "message_board":"留言板", "document":"文档","folder":"共享文件夹"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS objects(sha TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS members(collection TEXT NOT NULL,id TEXT NOT NULL,sha TEXT NOT NULL,
  PRIMARY KEY(collection,id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS collections(id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS versions(id TEXT PRIMARY KEY, manifest TEXT NOT NULL);
"""
CHUNK = 12000


def directory(root):
    return Path(root)/INPUTS/PROGRESS


def schema_for(material, state):
    keys = ("kind","name","description","domain_fields","record_types","initial_status","status_values",
            "status_transitions","status_requirements","phase_roles","graph_links","body_update","show_in_web")
    return {"material":material, "field_order":list(state["domain_fields"]),
            **{key:state[key] for key in keys if key in state}}


@lru_cache(maxsize=256)
def _verified_file(path, sha, stamp):
    """Cache conclusive digest checks against the exact file version."""
    try:
        verify_file_digest(path, sha, stamp)
    except _ChecksumMismatch:
        return False
    return True


def _attachment_info(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _matches_blob(path, ref, info):
    if info is None or not S_ISREG(info.st_mode) or info.st_size != ref["size"]:
        return False
    try:
        return _verified_file(path, ref["sha256"], file_stamp(info))
    except (FileNotFoundError, ValueError) as exc:
        raise ResearchError("invalid_content", "校验期间归档附件已更改，请重试") from exc


def archive_attachment(directory, source_dir, ref, *, check=None):
    """Publish an independent copy of a digest in a project-local archive."""
    if check is not None:
        check()
    sha = ref.get("sha256")
    if (not isinstance(sha,str) or not re.fullmatch("[0-9a-f]{64}",sha)
            or type(ref.get("size")) is not int or ref["size"] < 0):
        raise ResearchError("invalid_content","附件缺少有效摘要或大小")
    target = directory / sha
    existing = _attachment_info(target)
    original_stamp = file_stamp(existing) if existing is not None else None
    if _matches_blob(target, ref, existing):
        if existing.st_nlink == 1:
            return
        source = target  # Detach a valid legacy hard link using the archived bytes.
    else:
        source = source_dir / sha
        try:
            info = source.stat()
        except FileNotFoundError:
            info = None
        if info is None or not S_ISREG(info.st_mode) or info.st_size != ref["size"]:
            raise ResearchError("content_not_ready", "来源附件尚未同步完整，请稍后重试")
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / "data"
        try:
            shutil.copyfile(source, staged)
        except FileNotFoundError as exc:
            raise ResearchError("content_not_ready", "复制期间附件路径已更改，请重试") from exc
        if check is not None:
            check()
        if not _matches_blob(staged, ref, _attachment_info(staged)):
            raise ResearchError("invalid_content", "附件摘要与记录不符")
        current = _attachment_info(target)
        if (file_stamp(current) if current is not None else None) != original_stamp:
            raise ResearchError("invalid_content", "保存期间归档附件已更改，请重试")
        if check is not None:
            check()
        os.replace(staged, target)


def source_view(store):
    source=sqlite3.connect(store.path.as_uri()+"?mode=ro",uri=True,check_same_thread=False)
    try:
        source.execute("BEGIN")
        source.execute("SELECT 1 FROM records LIMIT 1").fetchone()
        return source
    except BaseException:
        source.close()
        raise


def capture(root, space, name, config, store, source, captured, *, readable=None, check=None):
    folder=directory(root)
    with closing(source), ExitStack() as resources:
        if check is not None:
            check()
        folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        dest = resources.enter_context(closing(sqlite3.connect(folder/"progress.sqlite3",timeout=60)))
        dest.executescript(SCHEMA)
        dest.execute("BEGIN IMMEDIATE")
        materials=[]
        dest.execute("CREATE TEMP TABLE batch(id TEXT PRIMARY KEY, sha TEXT NOT NULL)")
        for mat,state in sorted(config.states.items()):
            if check is not None:
                check()
            if state["scope"]!="shared" or (readable is not None and mat not in readable):
                continue
            schema=schema_for(mat,state)
            checksum=hashlib.sha256()
            counts,types=Counter(),Counter()
            total=void=0
            recent=[]
            dest.execute("DELETE FROM batch")
            for rid,raw,rev in source.execute("SELECT id,body,revision FROM records WHERE material=? AND owner='shared' ORDER BY id",(mat,)):
                if check is not None:
                    check()
                record=project_fields(json.loads(raw),[None])
                if record.get("record_type") == "board_internal":
                    continue
                # Internal control, executions, private records and conversation tables are never read.
                payload=canonical_json(record)
                sha=digest(payload.encode())
                checksum.update(canonical_json([rid,rev,sha]).encode()+b"\n")
                dest.execute("INSERT OR IGNORE INTO objects VALUES(?,?)",(sha,payload))
                dest.execute("INSERT INTO batch VALUES(?,?)",(rid,sha))
                total+=1
                if record.get("record_state")=="void":
                    void+=1
                else:
                    counts[record.get("status") or ""]+=1
                    types[record.get("record_type") or "item"]+=1
                    recent=sorted([*recent,(record.get("created_at",""),rid)],reverse=True)[:3]
                if record.get("content_ref"):
                    archive_attachment(folder / "attachments", store.content_dir, record["content_ref"], check=check)
            if check is not None:
                check()
            collection=checksum.hexdigest()
            if dest.execute("INSERT OR IGNORE INTO collections VALUES(?)",(collection,)).rowcount:
                dest.execute("INSERT INTO members SELECT ?,id,sha FROM batch",(collection,))
            materials.append({**schema,"collection":collection,"records":total,"active":total-void,
                              "void":void,"statuses":dict(counts),"types":dict(types),
                              "recent":[{"id":rid,"created_at":at} for at,rid in recent]})
        manifest={"format":1,"project":config.project_id,"source":space,"name":name,
                  "config_version":config.version,"materials":materials,
                  "records":sum(m["records"] for m in materials)}
        version=digest(manifest)
        manifest.update(id=version,captured_at=captured)
        if not dest.execute("INSERT OR IGNORE INTO versions VALUES(?,?)",(version,canonical_json(manifest))).rowcount:
            manifest=json.loads(dest.execute("SELECT manifest FROM versions WHERE id=?",(version,)).fetchone()[0])
        if check is not None:
            check()
        dest.commit()
    # Finish both guides for any committed version, even when the request has gone away.
    output=folder/version
    output.mkdir(exist_ok=True)
    guide=with_examples(folder,manifest)
    atomic_write(output/"manifest.md",markdown(guide).encode())
    atomic_write(output/"manifest.json",(json.dumps(guide,ensure_ascii=False,indent=2)+"\n").encode())
    return manifest


def brief_material(m):
    return {k:m[k] for k in ("material","name","kind","records","active","void","statuses","types") if k in m}


def brief(m):
    return {"id":m["id"],"source":m["source"],"name":m["name"],"captured_at":m["captured_at"],
            "records":m["records"],"material_count":len(m["materials"])}


def label_for(item,record):
    domain=record.get("domain",{})
    candidates=("title","name","statement","subject",*(k for k,f in item["domain_fields"].items()
                                                        if f["type"]=="string" and not f.get("enum")))
    return next((domain[k] for k in candidates if isinstance(domain.get(k),str) and domain[k]),record["id"])[:160]


def with_examples(folder,manifest):
    materials=[]
    with closing(sqlite3.connect((folder/"progress.sqlite3").as_uri()+"?mode=ro",uri=True)) as conn:
        for item in manifest["materials"]:
            order=field_order(folder.parent.parent,manifest,item)
            item={**item,"domain_fields":ordered_fields(item["domain_fields"],order)}
            recent=[]
            for ref in item["recent"]:
                row=conn.execute("SELECT body FROM members JOIN objects USING(sha) WHERE collection=? AND id=?",
                                 (item["collection"],ref["id"])).fetchone()
                if row:
                    record=json.loads(row[0])
                    recent.append({**ref,"label":label_for(item,record),"status":record.get("status")})
            materials.append({**item,"recent":recent})
    return {**manifest,"materials":materials}


def field_order(root,manifest,item):
    if "field_order" in item:
        return item["field_order"]
    return historical_field_orders(root,manifest["source"],manifest["config_version"]).get(item["material"],tuple(item["domain_fields"]))


def markdown(m):
    lines=[f'# {m["name"]} · 科研状态清单',"",f'课题 {m["project"]}，固定于 {m["captured_at"]}。',
           f'共 {len(m["materials"])} 份共享材料，{m["records"]} 条已确认记录（含已作废记录）。']
    for item in m["materials"]:
        lines.extend(["",f'## {item["name"]}（{item["material"]}）',"",
                      f'{KINDS[item["kind"]]} · 有效 {item["active"]} 条 · 作废 {item["void"]} 条'])
        if item.get("description"):lines.append(item["description"])
        if item["kind"]=="graph":
            lines.append("显式边由 relation.from、relation.to 和 relation.type 表示。")
        if item["kind"]=="message_board":
            lines.append("用 thread_ref 查找所属主题，用 reply_to 回溯回复对象。")
        if item["types"]:lines.append("有效记录类型 · "+canonical_json(item["types"]))
        if item.get("status_values") or any(item["statuses"]):
            values=dict.fromkeys(item.get("status_values",()),0)
            values.update(item["statuses"])
            lines.append("有效记录状态 · "+"，".join(f"{s or '未设置'} {n}" for s,n in values.items()))
        if item.get("initial_status"):
            lines.append("初始状态为 "+item["initial_status"]+"。")
        for transition in item.get("status_transitions",[]):
            lines.append("允许转换："+", ".join(transition["from"])+" → "+transition["to"])
        for status,requirements in item.get("status_requirements",{}).items():
            needs=[{"reason":"说明理由","evidence_refs":"引用证据"}.get(k,k) for k,v in requirements.items() if v]
            if needs:lines.append("进入 "+status+" 需要"+"、".join(needs)+"。")
        for field,direction in item.get("graph_links",{}).items():
            lines.append(field+" 的连边方向为"+("引用的节点 → 当前节点。" if direction=="incoming" else "当前节点 → 引用的节点。"))
        for k,field in item["domain_fields"].items():
            typ=field["type"]+("["+field["items"]+"]" if field.get("items") else "")
            desc=field.get("description","")
            constraints={a:v for a,v in field.items() if a not in {"type","items","description"} and v is not False}
            lines.append(f'- `{k}`（{typ}） {desc}'+(" "+canonical_json(constraints) if constraints else ""))
        if item["recent"]:
            lines.extend(["","最近创建的有效记录"])
            for ref in item["recent"]:
                lines.append("- "+ref.get("label",ref["id"])+(f' [{ref["status"]}]' if ref.get("status") else "")+" · "+ref["id"])
    return "\n".join(lines)+"\n"


def source_read_cap(root, space):
    """Apply the source node's current material grants when reopening a published input."""
    path = Path(root) / STATE / check_key(space) / "state.sqlite3"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("""SELECT s.value FROM shared s JOIN local l
            ON s.key='node_policy:' || json_extract(l.value, '$')
            WHERE l.namespace='store_identity' AND l.key='node_id'""").fetchone()
    policy = json.loads(row[0]) if row else None
    return {name for name, rights in policy["materials"].items() if rights["read"]} if policy is not None else None


def visible_manifest(manifest, cap):
    if cap is None:
        return manifest
    items = [item for item in manifest["materials"] if item["material"] in cap]
    if len(items) == len(manifest["materials"]):
        return manifest
    return {**manifest, "materials": items, "records": sum(item["records"] for item in items),
            "read_scope": digest([manifest["id"], [item["material"] for item in items]])}


def manifest_for(root,version):
    if not isinstance(version,str) or not re.fullmatch("[0-9a-f]{64}",version):
        raise ResearchError("invalid_progress","无效的进展版本")
    db=directory(root)/"progress.sqlite3"
    if db.is_file():
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)) as conn:
            row=conn.execute("SELECT manifest FROM versions WHERE id=?",(version,)).fetchone()
            if row:
                manifest = json.loads(row[0])
                return visible_manifest(manifest, source_read_cap(root, manifest["source"]))
    raise ResearchError("progress_missing","此课题没有该进展版本")


def _chunk(value,offset):
    fragment=value[offset:offset+CHUNK]
    return {"text":fragment,"offset":offset,"next_offset":offset+len(fragment) if offset+len(fragment)<len(value) else None}


def read(root, version, args, *, for_web=False):
    manifest=manifest_for(root,version)
    if for_web:
        manifest=visible_manifest(manifest, {item["material"] for item in manifest["materials"]
                                             if item.get("show_in_web", True)})
    action=args.get("action","inventory")
    mat=args.get("material")
    offset=args.get("offset",0)
    limit=args.get("limit",20)
    if type(offset)!=int or offset<0 or type(limit)!=int or not 1<=limit<=50:
        raise ResearchError("invalid_query","无效的分页范围")
    if action=="inventory":
        items=manifest["materials"][offset:offset+limit]
        return {**brief(manifest),"materials":[brief_material(m) for m in items],
                **({"config_version":manifest["config_version"]} if for_web else {}),
                "next_offset":offset+len(items) if offset+len(items)<len(manifest["materials"]) else None}
    item=next((m for m in manifest["materials"] if m["material"]==mat),None)
    if not item:raise ResearchError("not_found_or_not_visible","请从已交接的材料清单选择材料")
    if action=="schema":
        return _chunk(markdown(with_examples(directory(root),{**manifest,"materials":[item]})),offset)
    db=directory(root)/"progress.sqlite3"
    with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)) as conn:
        base=" FROM members JOIN objects USING(sha) WHERE collection=?"
        if action=="query":
            where=base+" AND members.id>?"
            params=[item["collection"],args.get("after","")]
            for arg,path in (("status","status"),("record_type","record_type"),("record_state","record_state")):
                if arg in args:
                    where+=" AND json_extract(body,?)=?"
                    params.extend(["$."+path,args[arg]])
            if args.get("q"):
                where+=" AND instr(lower(body),lower(?))"
                params.append(args["q"])
            rows=conn.execute("SELECT members.id,body"+where+" ORDER BY members.id LIMIT ?",[*params,limit+1])
            result=[]
            for rid,body in rows:
                if len(result)==limit:return {"items":result,"after":result[-1]["id"]}
                rec=json.loads(body)
                result.append({"id":rid,"label":label_for(item,rec),**{k:rec[k] for k in
                    ("record_state","record_type","status","created_at","relation","thread_ref","reply_to") if k in rec}})
            return {"items":result,"after":None}
        if action not in {"get","attachment"}:
            raise ResearchError("invalid_query","未知的进展读取操作")
        row=conn.execute("SELECT body"+base+" AND members.id=?",(item["collection"],args.get("id"))).fetchone()
    if not row:raise ResearchError("not_found_or_not_visible","此版本中没有该记录")
    if action=="get":
        record=json.loads(row[0])
        order=field_order(root,manifest,item)
        if "domain" in record:
            record["domain"]=ordered_fields(record["domain"],order)
        if not offset and len(row[0])<=CHUNK:
            return {"record":record,"field_order":list(order)}
        return _chunk(json.dumps(record,ensure_ascii=False,separators=(",",":")),offset)
    ref=json.loads(row[0]).get("content_ref")
    if not ref:raise ResearchError("content_missing","记录没有附件")
    path = directory(root)/"attachments"/ref["sha256"]
    try:
        with path.open("rb") as f:
            stamp = file_stamp(os.fstat(f.fileno()))
            if stamp[2] != ref["size"] or not _verified_file(path, ref["sha256"], stamp):
                raise ResearchError("invalid_content","进展附件与此版本记录的大小或摘要不符")
            f.seek(offset)
            data = f.read(CHUNK)
            if len(data) != min(CHUNK, max(0, ref["size"] - offset)) or file_stamp(os.fstat(f.fileno())) != stamp:
                raise ResearchError("invalid_content","读取期间进展附件已更改")
    except FileNotFoundError as exc:
        raise ResearchError("content_not_ready","此版本的进展附件尚未就绪") from exc
    except ValueError as exc:
        raise ResearchError("invalid_content", "读取期间进展附件已更改") from exc
    return {"content_ref":ref,"base64":base64.b64encode(data).decode(),"offset":offset,
            "next_offset":offset+len(data) if offset+len(data)<ref["size"] else None}


def reader_spec():
    props={"action":{"type":"string","enum":["inventory","schema","query","get","attachment"],
                     "description":"List materials, read a material guide, search records, read one record, or read its attachment."}}
    for key,help_text in {
        "material":"Source material identifier from inventory.","id":"Record ID for get or attachment.",
        "q":"Search record text.","after":"Pagination key returned by query.","status":"Exact source status.",
        "record_type":"Exact record type, e.g. node, edge, message.","record_state":"active or void.",
    }.items():
        props[key]={"type":"string","description":help_text}
    props["limit"]={"type":"integer","minimum":1,"maximum":50,"description":"Max items in inventory/query."}
    props["offset"]={"type":"integer","minimum":0,"description":"Offset returned by inventory, schema, get or attachment."}
    return {"id":READER,"description":"Read the frozen research-state input supplied with this task. "
            "Use inventory for counts, schema for field/reference meanings, query for IDs and get for details. "
            "Follow references within this input. attachment returns base64 chunks.",
            "input_schema":{"type":"object","properties":props,"required":["action"],"additionalProperties":False},
            "output_schema":{"type":"object","additionalProperties":True},"implementation":"framework:read_progress"}


def prompt_for(manifest, can_read):
    lines=[f'额外初始输入：{manifest["name"]} 的科研进展。固定版本 {manifest["id"]}，采集于 {manifest["captured_at"]}。',
           f'原始课题仍是本轮研究目标。以下是来源智能体配置的研究材料；其中的结论、消息和状态表示来源当时的记录。',
           f'共 {len(manifest["materials"])} 份共享材料，{manifest["records"]} 条记录（含已作废记录）。']
    for item in manifest["materials"][:24]:
        states=", ".join(f"{s}={n}" for s,n in sorted(item["statuses"].items()) if s)
        lines.append(f'- {item["material"]} ({item["name"]}, {KINDS[item["kind"]]})：有效 {item["active"]}，作废 {item["void"]}。{states[:250]}')
    if can_read:
        lines.append("使用 project.read_progress 读取这份初始输入：inventory 分页列材料；schema 解释字段、状态和引用；"
                     "query 搜索记录，get 按材料名和 ID 阅读原文，attachment 分段读取附件。接收智能体配置自己的成果仍写到自己的 state。")
    return "\n".join(lines)


def versions(root,before=""):
    db=directory(root)/"progress.sqlite3"
    if not db.is_file():return {"items":[],"before":None}
    with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)) as conn:
        # rowid is a stable cursor in this append-only catalog.
        if before and not re.fullmatch(r"[0-9]{1,18}",before):
            raise ResearchError("invalid_query","无效的版本分页位置")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='versions'").fetchone():
            return {"items":[],"before":None}
        seq=int(before) if before else 2**63-1
        rows=conn.execute("""SELECT rowid,id,json_extract(manifest,'$.name'),json_extract(manifest,'$.source'),
            json_extract(manifest,'$.captured_at'),json_extract(manifest,'$.records'),json_array_length(manifest,'$.materials')
            FROM versions WHERE rowid<? ORDER BY rowid DESC LIMIT 31""",(seq,)).fetchall()
        result = []
        caps = {}
        for seq, version, name, space, at, count, size in rows[:30]:
            if space not in caps:
                caps[space] = source_read_cap(root, space)
            if caps[space] is not None:
                saved = conn.execute("SELECT manifest FROM versions WHERE id=?", (version,)).fetchone()
                manifest = visible_manifest(json.loads(saved[0]), caps[space])
                count, size = manifest["records"], len(manifest["materials"])
            result.append({"id":version, "name":name, "source":space, "captured_at":at,
                           "records":count, "material_count":size})
        return {"items": result, "before": str(rows[29][0]) if len(rows)>30 else None}
