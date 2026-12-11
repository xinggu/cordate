"""Local scheme lifecycle and versioned research progress."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading

from ..app import Node
from .. import progress
from ..config import load_project
from ..config.loader import group_enabled, yaml_bytes
from ..config import agent_profiles
from ..config.sources import config_paths, content_digest
from ..errors import ResearchError
from ..scaffold import initialize_project
from ..spaces import PROFILES, STATE, check_key, load_spaces, profile_path, save_catalog, write_profile
from ..util import await_owned, utc_now


def require_run_bindings(target):
    for gid, group in target.config.groups.items():
        if group_enabled(group):
            first = target.config.resolve(gid)
            flow = target.config.flows.get(first.get("flow_id"), {})
            for step in flow.get("steps", [None]):
                resolved = target.config.resolve(gid, step) if step else first
                target.runtime.require_runtime_binding(resolved)


class ProjectSpaces:
    def __init__(self, primary):
        self.primary = primary
        self.root = primary.root
        self.children = {}
        self.lock = asyncio.Lock()
        self.monitor = None

    def catalog(self):
        return load_spaces(self.root)

    def key_for(self,node):
        return self.catalog()["primary"] if node is self.primary else node.root.name

    async def get(self,key):
        doc = self.catalog()
        if not doc or not isinstance(key,str) or key not in doc["profiles"]:
            raise ResearchError("not_found","课题中没有这个智能体配置")
        if key == doc["primary"]:
            return self.primary
        async with self.lock:
            if key not in self.children:
                base = (self.primary.mcp_endpoint or "").removesuffix("/mcp")
                node = Node(profile_path(self.root,key),mcp_endpoint=f"{base}/s/{key}/mcp",auto_drive=self.primary.auto_drive)
                from ..network_card import require
                await asyncio.to_thread(require,node.root)
                await node.start()
                self.children[key] = node
            return self.children[key]

    async def add(self,template,model,executor,scope):
        if (not isinstance(template,str) or not template or (model is not None and (not isinstance(model,str) or not model.strip()))
                or executor not in (None,"codex","claude","pi","deepseek")):
            raise ResearchError("invalid_profile","请选择模型和执行端")
        async with self.lock:
            # Scoped clients must still qualify for the source, including on replay.
            if scope is not None:
                await asyncio.to_thread(agent_profiles._accessible,template,scope)
            await self.finish_adoption()
            doc = self.catalog()
            for key,data in doc["profiles"].items():
                if data.get("template")==template:
                    return key
            if template.startswith("path:"):
                paths = {data["template"]:key for key,data in doc["profiles"].items()
                         if str(data.get("template")).startswith("path:")}
                if paths:
                    from ..config.workbench import adopted_alias
                    existing = await asyncio.to_thread(adopted_alias,template,paths)
                    if existing is not None:
                        return paths[existing]
            key = re.sub(r"[^A-Za-z0-9_-]+","-",template).strip("-")[:80] or "profile"
            if key in doc["profiles"]:
                raise ResearchError("workspace_conflict","该智能体配置标识已存在")
            target = profile_path(self.root,key)
            parent = self.primary.config
            tmp = tempfile.TemporaryDirectory(dir=self.root/PROFILES)
            try:
                prepared = await await_owned(asyncio.create_task(asyncio.to_thread(
                    self._prepare_adoption,Path(tmp.name),parent,template,key,model,executor)))
                if self.primary.config.version != parent.version:
                    raise ResearchError("version_conflict","准备期间课题配置已更新，请重试")
                if target.exists():
                    raise ResearchError("workspace_conflict","已有同名智能体配置目录")
                os.replace(prepared,self.root/".cordate/pending-adoption")
                await self.finish_adoption()
            finally:
                await await_owned(asyncio.create_task(asyncio.to_thread(tmp.cleanup)))
            return key

    def _prepare_adoption(self,tmp,parent,template,key,model,executor):
        cfg = initialize_project(tmp/"build",template=template,project_id=parent.project_id,
            project_name=parent.project.get("name"),problem=parent.problem,node_id=parent.node_id,
            model=model,executor=executor,participation="single_node",execution_source="configured_executor" if executor else None,
            use_config_defaults=model is None, _staging=True)
        files = dict(cfg._files)
        raw = cfg.source_document("agents.yaml")
        if executor:
            parent_bindings = parent.source_document("agents.yaml").get("executors",{})
            binding = dict(parent_bindings.get(executor) or raw["executors"][executor])
            if executor=="codex" and "protocol" not in binding.get("options",{}):
                binding["options"]={**binding.get("options",{}),"protocol":"app_server"}
            raw["executors"][executor] = binding
        files["agents.yaml"] = yaml_bytes(raw)
        prepared = tmp/"commit"
        staged = prepared/"profile"
        prepared.mkdir()
        write_profile(staged,files)
        (staged/"project.yaml").write_bytes((self.root/"project.yaml").read_bytes())
        load_project(staged)
        (staged/"project.yaml").unlink()
        marker = {"key":key,"name":raw.get("name") or template,"template":template,
                  "sha":content_digest({k:v for k,v in files.items() if k!="project.yaml"})}
        (prepared/"adopt.json").write_text(json.dumps(marker,ensure_ascii=False),encoding="utf-8")
        return prepared

    async def finish_adoption(self):
        pending=self.root/".cordate/pending-adoption"
        if not pending.exists():
            return
        try:
            data=json.loads((pending/"adopt.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            if pending.is_dir() and not any(pending.iterdir()):
                pending.rmdir()  # Cleanup already removed the marker after publishing the catalog.
                return
            raise ResearchError("workspace_conflict","待加入的智能体配置缺少恢复记录") from None
        except (OSError,ValueError,RecursionError) as exc:
            raise ResearchError("workspace_conflict","无法读取智能体配置采用恢复记录") from exc
        if (not isinstance(data,dict) or not all(isinstance(data.get(k),str) and data[k] for k in ("key","template","name","sha"))
                or not re.fullmatch(r"[0-9a-f]{64}",data["sha"])):
            raise ResearchError("workspace_conflict","智能体配置采用恢复记录格式无效")
        key=check_key(data["key"])
        target=profile_path(self.root,key)
        recorded = self.catalog()["profiles"].get(key)
        if recorded is not None:
            if recorded.get("template") != data["template"]:
                raise ResearchError("workspace_conflict","项目目录中已有不同的智能体配置")
            if target.is_dir() and not (pending/"profile").exists():
                # The catalog is the final commit. The adopted copy may since have been edited.
                await await_owned(asyncio.create_task(asyncio.to_thread(shutil.rmtree,pending)))
                return
        candidate = target if target.exists() else pending/"profile"
        def installed_digest():
            return content_digest(config_paths(candidate))
        if await await_owned(asyncio.create_task(asyncio.to_thread(installed_digest))) != data["sha"]:
            raise ResearchError("workspace_conflict","待加入的智能体配置内容已经改变")
        if candidate != target:
            if target.exists():
                raise ResearchError("workspace_conflict","已有同名智能体配置目录")
            os.replace(candidate,target)
        (self.root/STATE/key).mkdir(exist_ok=True)
        doc=self.catalog()
        existing = doc["profiles"].get(key)
        if existing is None:
            doc["profiles"][key]={"name":data["name"],"template":data["template"]}
            save_catalog(self.root,doc)
        elif existing.get("template") != data["template"]:
            raise ResearchError("workspace_conflict","项目目录中已有不同的智能体配置")
        await await_owned(asyncio.create_task(asyncio.to_thread(shutil.rmtree,pending)))

    def busy(self,space):
        old = self.primary if space==self.catalog()["primary"] else self.children.get(space)
        if not old:
            return False
        for instance in old.runtime.list_instances(include_history=False):
            eid = instance.get("current_execution")
            if eid:
                ex=old.runtime.get_execution(eid)
                if ex["status"] in {"starting","running","stopping","settling"}:
                    return True
                if ex["status"]=="unknown":
                    # SDK sessions are owned by the local driver process. A prior driver's
                    # unresolved receipt survives restart, but has no running local task.
                    if (ex["owner"]!="local" or (ex.get("executor_config") or {}).get("kind")!="deepseek_harness"
                            or (old.driver and eid in old.driver._active)):
                        return True
        return False

    def switch(self,run):
        doc = self.catalog()
        self.set_execution(doc,run)
        save_catalog(self.root,doc)
        return doc["execution"]

    def set_execution(self,doc,run):
        if doc["execution"]!=run and self.busy(doc["execution"]["space"]):
            doc["pending"] = run
        else:
            doc["execution"] = run
            doc.pop("pending",None)

    async def initial_input(self,target,data):
        if data.get("activate"):
            from ..network_card import require
            await asyncio.to_thread(require,target.root,config=target.config)
        key=self.key_for(target)
        if "source" in data and data["source"]==key:
            raise ResearchError("invalid_progress","请选择同一课题下的另一个来源智能体配置")
        source=await self.get(data["source"]) if data.get("source") is not None else None
        async with self.lock:
            doc=self.catalog()
            entry=doc["profiles"][key]
            current=entry.get("progress_input")
            if data.get("expected",current)!=current:
                raise ResearchError("version_conflict","研究初始输入已更新，请刷新")
            if data.get("activate"):
                require_run_bindings(target)
                await target.sync_file_folders()
            if source is not None:
                config=source.config
                source.state._guard(source.operator())
                name=doc["profiles"][data["source"]]["name"]
                readable=source.state.readable_materials()
                # Bind the configuration and the database read transaction in the same event-loop turn.
                with closing(progress.source_view(source.store)) as view:
                    snapshot=await self._archive_io(progress.capture,self.root,data["source"],name,config,source.store,view,
                                                    utc_now(),readable=readable)
                if source.config is not config:
                    raise ResearchError("version_conflict","采集期间来源配置已更新，请重新生成")
                entry["progress_input"]=snapshot["id"]
                entry["progress_summary"]=progress.brief(snapshot)
            elif "source" in data:
                entry.pop("progress_input",None)
                entry.pop("progress_summary",None)
            if data.get("activate"):
                self.set_execution(doc,{"space":key,"mode":"continuous"})
            save_catalog(self.root,doc)
            return {"input":entry.get("progress_summary"),"execution":doc["execution"],"pending":doc.get("pending")}

    async def start(self):
        if self.catalog():
            async with self.lock:
                await self.finish_adoption()
            await self.get(self.catalog()["execution"]["space"])
            self.monitor = asyncio.create_task(self.watch())

    async def watch(self):
        while True:
            await asyncio.sleep(1)
            doc=self.catalog()
            if doc.get("pending"):
                await self.get(doc["pending"]["space"])
            async with self.lock:
                doc=self.catalog()
                if doc.get("pending") and not self.busy(doc["execution"]["space"]):
                    self.switch(doc["pending"])

    async def close(self):
        if self.monitor:
            self.monitor.cancel()
            await asyncio.gather(self.monitor,return_exceptions=True)
        async with self.lock:
            for child in self.children.values():
                await child.close()

    @staticmethod
    async def _archive_io(operation, *args, **kwargs):
        stopped = threading.Event()

        def check():
            if stopped.is_set():
                raise ResearchError("archive_cancelled", "课题材料归档已取消")

        worker = asyncio.create_task(asyncio.to_thread(operation, *args, check=check, **kwargs))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            stopped.set()
            await await_owned(asyncio.gather(worker, return_exceptions=True))
            raise
