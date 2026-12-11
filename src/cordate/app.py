"""One project node: assemble modules without making them depend on integrations."""

from __future__ import annotations
import asyncio
from contextlib import asynccontextmanager
from itertools import chain
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from .config.sources import materialize_workspace, CONFIG_DIRS, REFERENCE, config_paths, config_file_stats, reference_directory, local_directory, state_directory, workspace_root
from .spaces import private_directory
from .auth import Auth
from .config import load_project, validate_update
from .config.loader import LEGACY_PROBLEM_PATHS, validate_runtime_group_edit
from .errors import ResearchError
from .events import EventBus
from .models import Principal
from .util import await_owned, canonical_json, get_path, lock_exclusive, new_id, utc_now

DIRECT_DELIVERY_CONCURRENCY = 8
DIRECT_DELIVERY_BATCH = 16


class ProjectLock:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = path.open("a+b")
        try:
            lock_exclusive(self.file.fileno(), blocking=False)
        except (OSError, BlockingIOError):
            self.file.close()
            raise ResearchError(
                "project_in_use",
                "This local project directory is already open by another node",
            )

    def close(self):
        self.file.close()


class Node:
    def __init__(
        self,
        project_path: str | Path,
        *,
        mcp_endpoint: str | None = None,
        auto_drive: bool = True,
        open_idle: bool = False,
    ):
        self.root = workspace_root(project_path)
        self.private = private_directory(self.root)
        self.open_idle = open_idle
        self.standalone_idle = False
        self.mcp_endpoint, self.auto_drive = mcp_endpoint, auto_drive
        self._lock: ProjectLock | None = None
        self._storage_lock: ProjectLock | None = None
        self._tasks: list[asyncio.Task] = []
        self._stop = asyncio.Event()
        self._edit_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self.events = EventBus()
        self.network = None
        self.driver = None
        self._driver_task = None
        self._direct_jobs = {}
        self._draining_direct_messages = False
        self._direct_after, self._direct_until = "", None
        self.started = False
        self.config_error: dict | None = None
        self._reconcile_error: dict | None = None
        self.driver_error: dict | None = None
        self.maintenance_error: dict | None = None
        self._config_stamp = None
        self._config_snapshots = {}

    async def start(self):
        async with self._lifecycle_lock:
            return await self._start()

    async def _start(self):
        if self.started:
            return self
        self._stop.clear()
        self.maintenance_error = None
        self._reconcile_error = None
        self.network = self.driver = self._driver_task = None
        from .state import SQLiteStore, StateService
        from .tools import ToolRegistry
        from .runtime import Runtime
        from .runtime.history import ConversationHistory

        self.root.mkdir(parents=True, exist_ok=True)
        if (self.root / ".cordate/space-migration.json").exists():
            from .spaces import organize
            organize(self.root)
        old_private = self.root / ".cordate"
        if old_private != self.private and old_private.is_dir() and not self.private.exists():
            old_lock = ProjectLock(old_private/"node.lock")
            try:
                self.private.parent.mkdir(parents=True,exist_ok=True)
                os.replace(old_private,self.private)
            finally:
                old_lock.close()
        self._lock = ProjectLock(self.private / "node.lock")
        try:
            from .config.publication import recover_publication_files
            recover_publication_files(self.root, self.private)
            self._recover_config_edit()
            self.config, self._config_stamp = self._load_stable_config(self.root)
            from .node_info import NodeInfo
            self.node_info = NodeInfo(self.root)
            if self.open_idle:
                from .spaces import load_spaces, save_catalog
                catalog = load_spaces(self.root)
                if catalog:
                    catalog["execution"] = {"space":catalog["execution"]["space"], "mode":"idle"}
                    catalog.pop("pending", None)
                    save_catalog(self.root, catalog)
                else:
                    self.standalone_idle=True
                self.open_idle = False
            materialize_workspace(self.root, self.config._files)
            self._config_snapshots[self.config.version] = self.config
            directory = state_directory(self.root, self.config)
            directory.mkdir(parents=True, exist_ok=True)
            self._storage_lock = ProjectLock(directory / "state.node.lock")
            self.store = SQLiteStore(directory / "state.sqlite3", external_query_cleanup=True)
            self.auth = Auth(self.store, self.private)
            self.state = StateService(self.config, self.store)
            def prepare_local_store():
                self.store.recover_local_caches()
                return ConversationHistory.recover(self.store,self.root)
            history = await await_owned(asyncio.create_task(asyncio.to_thread(prepare_local_store)))
            if self.config.project.get("participation", "single_node") == "network":
                from .network import start_network

                self.network = await await_owned(asyncio.create_task(
                    asyncio.to_thread(start_network,self.config,self.store,self.state)))
                self.network.local_uid = self.node_info.uid
                self.network.local_profile = self.local_profile
                self.network.on_config = self._receive_network_config
                self.state.committer = self.network.committer
                await self.network.start()
            from .shared_folder import SharedFolder
            self.shared_folder = SharedFolder(self)
            self._file_folders = {self.shared_folder.material: self.shared_folder}
            self.tools = ToolRegistry(self.config, self.state, self.store)
            self.tools.register_implementation(
                "cordate_tools:read_asset",
                self._read_asset,
                version="1",
                execution="async",
            )
            self.runtime = Runtime(self.config, self.state, self.tools, self.store, history=history)
            self.runtime.before_prepare = self._sync_before_prepare
            from .spaces import location, load_spaces
            project,space = location(self.root)
            self._dispatch_workspace = project, space
            if space:
                self.runtime.can_dispatch = self._can_dispatch
            from .extensions import install_extensions

            if self.config.deployment.get("extensions"):
                if space:
                    def extensions_active():
                        catalog = load_spaces(project)
                        run = catalog["execution"]
                        return not catalog.get("pending") and run["space"] == space and run["mode"] != "idle"
                    self.runtime.extensions_active = extensions_active
                self.runtime.extension_loader = lambda: install_extensions(self)
            await self.runtime.reconcile(include_history=False)
            self.started = True
            await self.events.emit(
                "node_started",
                {"project_id": self.config.project_id, "node_id": self.config.node_id},
            )
            self._start_driver()
            reconcile_requested = asyncio.Event()
            self._tasks.extend([
                asyncio.create_task(self._watch(reconcile_requested), name="research-project-watch"),
                asyncio.create_task(self._watch_files(), name="shared-folder-sync"),
                asyncio.create_task(self._watch_runtime(reconcile_requested), name="research-runtime-watch"),
            ])
            return self
        except BaseException as exc:
            try:
                await await_owned(asyncio.create_task(self._close(skip=asyncio.current_task())))
            except BaseException as cleanup:
                exc.add_note("Node startup cleanup also failed: " + type(cleanup).__name__)
            raise

    def dispatch_scope(self):
        """Read one workspace selection for a launch check or candidate poll."""
        from .spaces import load_spaces

        project, space = self._dispatch_workspace
        if not space:
            return not self.standalone_idle, None
        catalog = load_spaces(project)
        if not catalog or catalog.get("pending"):
            return False, None
        run = catalog["execution"]
        mode = run["mode"]
        if run["space"] != space or mode == "idle":
            return False, None
        if mode == "continuous":
            return True, None

        def matches(instance):
            return instance.get("task_ref") == run.get("task") and instance.get("role_id") == run.get("role")

        return True, matches

    def _can_dispatch(self, instance):
        enabled, matches = self.dispatch_scope()
        return enabled and (matches is None or matches(instance))

    def _start_driver(self):
        if self._stop.is_set():
            return
        if (
            self.auto_drive
            and self.config.raw.get("deployment", {}).get("execution_source")
            == "configured_executor"
        ):
            try:
                from cordate_executors import Driver

                self.driver = Driver(
                    self.config,
                    self.runtime,
                    self.tools,
                    mcp_endpoint=self.mcp_endpoint,
                    execution_token_factory=self.issue_execution_token,
                    work_root=self.private / "executors",
                )
                self.driver.on_event = lambda event: self.events.emit(
                    "execution_output", event
                )
                self._driver_task = asyncio.create_task(self._drive(), name="research-driver")
                self._tasks.append(self._driver_task)
            except ImportError:
                self.driver_error = {
                    "code": "executor_package_missing",
                    "message": "Install the optional executors package or use host mode",
                }

    async def _drive(self):
        try:
            await self.driver.run_forever(self._stop)
        except asyncio.CancelledError:
            raise
        except ResearchError as exc:
            self.driver_error = exc.to_dict()
            await self.events.emit("driver_blocked", exc.to_dict())
        except Exception as exc:
            self.driver_error = {"code": "driver_error", "message": str(exc)}
            await self.events.emit("driver_blocked", self.driver_error)

    async def _check_watched_config(self):
        async with self._edit_lock:
            network = self.network
            generation = network.activation_generation if network else None
            task = network._activation_task if network else None
            if task is not None and not task.done():
                return False
            baseline = candidate = self.config
            try:
                stamp = await asyncio.to_thread(self._configuration_stamp)
                if stamp != self._config_stamp:
                    candidate, stamp = await asyncio.to_thread(self._load_stable_config, baseline.root, stamp)
            except ResearchError:
                if network and network.activation_generation != generation:
                    return False
                raise
            # The scan may have read the preceding directory and the new topic,
            # even if activation finished or rolled back before the read returned.
            if network and network.activation_generation != generation:
                return False
            if self.config is baseline:
                if candidate.version != baseline.version:
                    async with self._local_config_save():
                        if self.config is baseline:
                            await self._apply_config(candidate, reconcile=False)
                if self.config.version == candidate.version:
                    self._config_stamp = stamp
            return True

    def file_folder(self, material):
        from .shared_folder import SharedFolder

        if material not in self._file_folders:
            self._file_folders[material] = SharedFolder(self, material)
        return self._file_folders[material]

    def file_folders(self):
        from .config.loader import FILE_MATERIAL_KINDS

        return (self.file_folder(material) for material, spec in self.config.states.items()
                if spec["kind"] in FILE_MATERIAL_KINDS)

    async def sync_file_folders(self, *, due=False):
        for folder in self.file_folders():
            if folder.readable():
                await folder.sync(due=due)

    async def _sync_before_prepare(self):
        await self.sync_file_folders(due=True)

    async def _watch_files(self):
        while not self._stop.is_set():
            folders = list(self.file_folders())
            running = False
            try:
                if folders and self.state.ready and self.dispatch_scope()[0] and not self.state.project_complete():
                    running = (await self.state.control_snapshot("project"))["project"]["status"] == "running"
            except (ResearchError, OSError):
                pass
            for folder in folders:
                try:
                    if running and folder.readable():
                        await folder.sync(due=True)
                    else:
                        folder.first_run = False
                except (ResearchError, OSError) as exc:
                    folder.error = str(exc)
            try:
                await asyncio.wait_for(self._stop.wait(), 5)
            except asyncio.TimeoutError:
                pass

    async def _watch(self, reconcile_requested):
        previous_error = None
        while not self._stop.is_set():
            try:
                checked = await self._check_watched_config()
                if checked:
                    if previous_error:
                        await self.events.emit("configuration_recovered", {})
                    previous_error = None
                    self.config_error = None
                    self.runtime.set_config_error(None)
                    reconcile_requested.set()
            except ResearchError as exc:
                self.config_error = exc.to_dict()
                self.runtime.set_config_error(self.config_error)
                if self.config_error != previous_error:
                    await self.events.emit("configuration_blocked", self.config_error)
                previous_error = self.config_error
            except Exception as exc:
                error = {"code": "node_watch_error", "message": str(exc)}
                if error != previous_error:
                    await self.events.emit("node_watch_error", error)
                previous_error = error
            try:
                self._schedule_direct_messages()
                await await_owned(asyncio.create_task(asyncio.to_thread(self.store.checkpoint_idle)))
                if self.maintenance_error:
                    await self.events.emit("node_maintenance_recovered", {})
                self.maintenance_error = None
            except Exception as exc:
                error = {"code":"storage_maintenance_error", "message":str(exc)}
                if error != self.maintenance_error:
                    await self.events.emit("node_maintenance_error", error)
                self.maintenance_error = error
            try:
                await asyncio.wait_for(self._stop.wait(), 1.0)
            except asyncio.TimeoutError:
                pass

    async def _watch_runtime(self, requested):
        while not self._stop.is_set():
            await requested.wait()
            requested.clear()
            if self._stop.is_set() or self.config_error:
                continue
            config = self.config
            try:
                await self.runtime.reconcile(include_history=False)
                self._prune_config_snapshots()
            except Exception as exc:
                if self.config is not config or self.config_error:
                    continue
                if isinstance(exc, ResearchError):
                    kind, error = "configuration_blocked", exc.to_dict()
                    self.runtime.set_config_error(error)
                else:
                    kind, error = "node_watch_error", {"code":"node_watch_error", "message":str(exc)}
                if error != self._reconcile_error:
                    self._reconcile_error = error
                    await self.events.emit(kind, error)
            else:
                if self._reconcile_error and not self.config_error:
                    self._reconcile_error = None
                    await self.events.emit("configuration_recovered", {})
            finally:
                # The snapshot belongs to this pass; release it before waiting for another.
                del config

    async def close(self):
        async with self._lifecycle_lock:
            if self._lock is None:
                return
            await await_owned(asyncio.create_task(self._close(skip=asyncio.current_task())))

    async def _close(self, *, skip=None):
        self._stop.set()
        if self.network:
            self.network.accepting_publications = False
        errors = []
        async def close_part(part):
            try:
                await part()
            except BaseException as exc:
                errors.append(exc)
        await close_part(self._stop_direct_messages)
        if self.driver:
            await close_part(self.driver.close)
        tasks = [task for task in self._tasks if task is not skip and task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        if hasattr(self, "tools"):
            await close_part(lambda: self.tools.aclose(timeout=5.0))
        if hasattr(self, "state"):
            await close_part(self.state.aclose)
        if hasattr(self, "runtime"):
            self.runtime._toolsets.clear()
            self.runtime.history.live.clear()
        if self.network:
            await close_part(self.network.close)
        # An operator request may still own a candidate directory or be unwinding
        # a submission against the closed transport. Its cleanup uses this store.
        async with self._edit_lock:
            pass
        if hasattr(self, "store"):
            try:
                self.store.close()
            except BaseException as exc:
                errors.append(exc)
        for attribute in ("_storage_lock", "_lock"):
            lock = getattr(self, attribute)
            if lock:
                try:
                    lock.close()
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    setattr(self, attribute, None)
        self._config_snapshots.clear()
        self.started = False
        if errors:
            raise errors[0]

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, *args):
        await self.close()

    def operator(self) -> Principal:
        return Principal(
            self.config.project_id,
            self.config.node_id,
            "operator",
            kind="user",
            subject_id="operator",
            admin=True,
        )

    def issue_execution_token(self, execution_id: str) -> str:
        # Looking up the bound context also proves the execution exists locally.
        self.runtime.execution_principal(execution_id)
        return self.auth.issue_execution(
            execution_id, self.runtime.get_execution(execution_id)["owner"]
        )

    def local_profile(self):
        return self.node_info.profile(self.config.deployment.get("node_profile", {}))

    def member_profiles(self):
        if self.network:
            return self.network.member_profiles()
        return {self.config.node_id: self.local_profile()}

    async def status(self) -> dict:
        runtime = await self.runtime.status()
        network = self.network.status() if self.network else None
        return {
            "project_id": self.config.project_id,
            "project_name": self.config.project.get("name") or self.config.project_id,
            "member_profiles": ({member: dict(profile) for member, profile in network["member_profiles"].items()}
                                if network is not None else self.member_profiles()),
            "node_id": self.config.node_id,
            "version": self.config.version,
            "common_version": self.config.common_version,
            "execution_source": self.config.raw.get("deployment", {}).get(
                "execution_source"
            ),
            "state": {
                "ready": self.state.ready,
                "blocked_reason": self.state.blocked_reason,
            },
            "runtime": runtime,
            "network": network,
            "config_error": self.config_error or self._reconcile_error,
            "driver_error": self.driver_error
            or getattr(self.driver, "scheduler_error", None),
            "maintenance_error": self.maintenance_error,
            "config_directory": str(local_directory(self.config.root)),
            "groups": self.config.groups,
        }

    async def _receive_network_config(self, candidate):
        # Called after the old-view decision is applied. It must not recursively
        # submit another shared change while that decision is being distributed.
        self.config = candidate
        self._config_snapshots[candidate.version] = candidate
        if hasattr(self, "runtime"):
            await self.runtime.reload(candidate, control_already_applied=True, include_history=False)
        if self.driver:
            self.driver.config = candidate
        # The signed candidate may have been loaded before an independent local edit.
        self._config_stamp = None
        await self.events.emit(
            "shared_configuration_adopted",
            {"version": candidate.version, "common_version": candidate.common_version},
        )

    async def _apply_config(self, candidate, *, reconcile=True):
        from .config.publication import same_live_deployment_setting
        allow_common = (
            self.config.project.get("participation", "single_node") == "single_node"
        )
        validate_update(self.config, candidate, allow_common=allow_common)
        for key in ("state_storage", "network", "extensions"):
            if not same_live_deployment_setting(self.config,candidate,key):
                raise ResearchError(
                    "restart_required",
                    "This node connection setting takes effect when the project restarts",
                    {
                        "field": "deployment."
                        + ("state_directory" if key == "state_storage" else key)
                    },
                )
        switching = self.config.deployment["execution_source"] != candidate.deployment["execution_source"]
        if switching and self.driver:
            if (any(i.get("current_execution") for i in self.runtime.list_instances(include_history=False))
                    or any(not job.done() for job in self.driver._jobs.values())):
                raise ResearchError("node_busy", "请在本机当前执行结束后切换执行来源")
            await self._stop_direct_messages()
            if self._driver_task:
                self._driver_task.cancel()
                await asyncio.gather(self._driver_task, return_exceptions=True)
                self._tasks.remove(self._driver_task)
                self._driver_task = None
            await self.driver.close()
            self.driver = None
        try:
            await self.runtime.reload(candidate, include_history=False, reconcile=reconcile)
        except BaseException:
            if switching and not self.driver:
                self._start_driver()
            raise
        self.config = candidate
        self._config_snapshots[candidate.version] = candidate
        if self.network:
            self.network.config = candidate
        if switching:
            self.driver_error = None
            self._start_driver()
        elif self.driver:
            self.driver.config = candidate
        await self.events.emit("configuration_adopted", {"version": candidate.version})

    async def _read_asset(self, arguments, context):
        await context.checkpoint()
        record = self.runtime.get_execution(context.identity.execution_id)
        resolved = record["resolved"]
        allowed = set(resolved.get("required_assets", [])) | set(
            resolved.get("reference_assets", [])
        )
        path = arguments["path"]
        if path not in allowed or (path != "project.yaml" and not path.startswith(("assets/", "tools/"))):
            raise ResearchError(
                "asset_not_allowed",
                "This asset is not in the current execution's reference list",
            )
        snapshot = self._config_snapshots.get(record["spec"]["config_version"])
        if snapshot is None:
            raise ResearchError(
                "binding_unavailable",
                "The original asset snapshot is unavailable; do not substitute newer contents",
            )
        text = snapshot.problem if path in LEGACY_PROBLEM_PATHS else snapshot.read_text(path)
        offset, limit = arguments.get("offset", 0), arguments.get("limit", 16000)
        end = min(len(text), offset + limit)
        return {
            "path": path,
            "text": text[offset:end],
            "offset": offset,
            "next_offset": end,
            "total_chars": len(text),
            "truncated": end < len(text),
        }

    def _prune_config_snapshots(self):
        keep = {self.config.version}
        if self._config_snapshots.keys() <= keep:
            return
        keep.update(self.store.referenced_config_versions())
        for version in list(self._config_snapshots):
            if version not in keep:
                del self._config_snapshots[version]

    async def publish_config(self, files: dict[str, str], expected_version: str):
        async with self._edit_lock:
            return await self._publish_config_locked(files, expected_version)

    async def _publish_config_locked(
        self, files: dict[str, str], expected_version: str
    ):
        if self._stop.is_set():
            raise ResearchError("network_closed", "Node is closing")
        if self.network is None:
            raise ResearchError(
                "not_networked", "Use local configuration save in a single-node project"
            )
        if expected_version != self.config.version:
            raise ResearchError(
                "version_conflict", "Configuration changed; reload before publishing"
            )
        if not files or len(files)>100 or any(not isinstance(text,str) for text in files.values()):
            raise ResearchError("invalid_edit", "Provide 1–100 UTF-8 configuration files")
        files = dict(files)
        if sum(len(text.encode("utf-8")) for text in files.values()) > 4_194_304:
            raise ResearchError("invalid_edit", "Invalid publication edit size")
        directory = (
            self.private
            / "publication-candidates"
            / new_id("candidate")
        )
        baseline = self.config
        network = self.network
        network.preparing_candidates.add(directory)
        receipt = None
        try:
            async with network.preparing_publication():
                candidate = await await_owned(asyncio.create_task(asyncio.to_thread(
                    self._build_publication_candidate,directory,baseline,files)))
            if self._stop.is_set() or network._closed:
                raise ResearchError("network_closed","Node closed during publication preparation")
            if self.config.version != expected_version or network.config.version != expected_version:
                raise ResearchError("version_conflict","Configuration changed during publication preparation")
            receipt = await network.publish_config(candidate, submitted_files=files)
            await self.events.emit(
                "publication_requested",
                {
                    "status": receipt.get("status"),
                    "common_version": candidate.common_version,
                },
            )
            return receipt
        finally:
            network.preparing_candidates.discard(directory)
            cleanup = network.retire_publication_candidate(directory)
            if cleanup and (receipt is None or network._closed or asyncio.current_task().cancelling()):
                await await_owned(cleanup)

    def _build_publication_candidate(self, directory, baseline, files):
        from .config.publication import _write_files
        directory.mkdir(parents=True, exist_ok=False)
        # Each authored file is written once, including those the request replaces.
        replacements = {self._config_path(name,root=directory).relative_to(directory).as_posix():text.encode("utf-8")
                        for name,text in files.items()}
        _write_files(directory,{**baseline._files,**replacements})
        candidate = load_project(directory)
        if candidate.common_version == baseline.common_version:
            validate_update(baseline,candidate,allow_common=True)
            raise ResearchError("no_common_change", "This is a local change; use the local save action")
        return candidate

    def config_files(self) -> list[dict]:
        referenced = local_directory(self.config.root) != self.config.root
        return [
            {"path": name, "location": str(local_directory(self.config.root).relative_to(self.config.root)/name) if referenced and name != "project.yaml" else name,
             "bytes": len(contents)}
            for name, contents in sorted(self.config._files.items())
            if name not in LEGACY_PROBLEM_PATHS
        ]

    def _load_stable_config(self, workspace, stamp=None):
        if stamp is None:
            stamp = self._configuration_stamp(workspace)
        candidate = load_project(workspace)
        if self._configuration_stamp(workspace) != stamp:
            raise ResearchError("configuration_changing", "Configuration changed while being read; retry at the next boundary")
        return candidate, stamp

    def _configuration_stamp(self, workspace=None):
        from .spaces import location

        workspace = self.config.root if workspace is None else workspace
        try:
            root = local_directory(workspace)
            _, base = reference_directory(root)
            # Inherited sources are also read and verified when a local override exists.
            inherited = config_file_stats(base) if base else ()
            extra = []
            topic_root, space_key = location(workspace)
            topic = topic_root / "project.yaml"
            if (space_key or root != workspace) and topic.exists():
                extra.append(("project.yaml", topic, topic.stat()))
            if base:
                marker = root / REFERENCE
                extra.append((REFERENCE, marker, marker.stat()))
            entries = chain(inherited, config_file_stats(root), extra)
            return tuple(sorted((name, str(path), st.st_dev, st.st_ino, st.st_ctime_ns,
                                 st.st_mtime_ns, st.st_size) for name, path, st in entries))
        except (ValueError, OSError) as exc:
            raise ResearchError("config_read", "Configuration metadata could not be read",
                                {"reason":type(exc).__name__}) from exc

    def _config_path(
        self, relative: str, *, root: Path | None = None, editable: bool = True
    ) -> Path:
        if not isinstance(relative, str) or not relative or "\\" in relative:
            raise ResearchError("unsafe_path", "Invalid configuration path")
        rel = Path(relative)
        if (
            rel.is_absolute()
            or ".." in rel.parts
            or (relative not in {"agents.yaml", "project.yaml"} and rel.parts[0] not in CONFIG_DIRS)
        ):
            raise ResearchError(
                "unsafe_path", "Path must belong to the seven configuration categories"
            )
        script_edit = (
            len(rel.parts) >= 3
            and rel.parts[:2] == ("tools", "scripts")
            and rel.suffix.lower() == ".py"
        )
        if (
            editable
            and not script_edit
            and rel.suffix.lower()
            not in {
                ".yaml",
                ".yml",
                ".md",
                ".txt",
                ".json",
                ".csv",
                ".bib",
            }
        ):
            raise ResearchError(
                "unsafe_path",
                "This editor accepts configuration, text assets and tools/scripts Python files",
            )
        base = root or local_directory(self.config.root if hasattr(self, "config") else self.root)
        if relative == "project.yaml":
            from .spaces import location
            project,key = location(base)
            if key:
                base = project
        if relative == "project.yaml" and base.name == "config" and (base / REFERENCE).is_file():
            base = base.parent
        path = base / rel
        for parent in (path, *path.parents):
            if parent == base.parent:
                break
            if parent.is_symlink():
                raise ResearchError(
                    "unsafe_path", "Configuration edits cannot follow symbolic links"
                )
        if not path.resolve().is_relative_to(base.resolve()):
            raise ResearchError("unsafe_path", "Path is outside the project")
        return path

    def read_config_file(self, relative: str) -> str:
        self._config_path(relative)
        if relative not in self.config._files:
            raise ResearchError("not_found", "Configuration file does not exist")
        if len(self.config._files[relative]) > 1_048_576:
            raise ResearchError("too_large", "Use the local editor for assets larger than 1 MiB")
        return self.config.read_text(relative)

    def _recover_config_edit(self, *, rollback=False):
        journal = self.private / "config-edit.json"
        if journal.exists():
            data = json.loads(journal.read_text(encoding="utf-8"))
            root = Path(data.get("config_root", self.root))
            # A process crash completes the already-validated candidate. A known
            # failed save rolls back explicitly; it never leaves a mixed set.
            for name, text in data["before" if rollback else "after"].items():
                path = self._config_path(name, root=root)
                if name == "project.yaml" and "task_root" not in data and root.name == "config":
                    path = root / name
                    if path.is_symlink():
                        raise ResearchError("unsafe_path", "Unsafe journal destination")
                if text is None:
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding="utf-8")
            journal.unlink()

    @asynccontextmanager
    async def _local_config_save(self):
        network = self.network
        if network is None:
            yield
            return
        # Only a live local save owns this boundary. The publisher may already
        # own _edit_lock while awaiting its own signed activation.
        while (task := network._activation_task) is not None and not task.done():
            try:
                await asyncio.shield(task)
            except ResearchError:
                pass  # The operator can correct an incompatible local choice.
        network.local_config_editing = True
        try:
            yield
        finally:
            network.local_config_editing = False

    async def edit_config(self, files: dict[str, str], expected_version: str, *, from_runtime_settings=False) -> dict:
        if (
            not files
            or len(files) > 100
            or sum(len(str(v).encode("utf-8")) for v in files.values()) > 4_194_304
        ):
            raise ResearchError(
                "invalid_edit", "Provide 1–100 text files with at most 4 MiB total"
            )
        async with self._edit_lock, self._local_config_save():
            if self._stop.is_set():
                raise ResearchError("node_closed","Node is closing")
            if expected_version != self.config.version:
                raise ResearchError(
                    "version_conflict", "Configuration changed; reload before saving"
                )
            for name, text in files.items():
                self._config_path(name)
                if not isinstance(text, str):
                    raise ResearchError(
                        "invalid_edit", "File contents must be UTF-8 text"
                    )
            with tempfile.TemporaryDirectory(prefix="research-config-") as temp:
                trial = Path(temp)
                from .config.publication import _write_files
                _write_files(trial, self.config._files)
                for name, text in files.items():
                    target = self._config_path(name, root=trial)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(text, encoding="utf-8")
                candidate = load_project(trial)
                if from_runtime_settings:
                    validate_runtime_group_edit(self.config, candidate)
                validate_update(
                    self.config,
                    candidate,
                    allow_common=self.config.project.get("participation", "single_node")
                    == "single_node",
                )
            before = {
                name: (
                    self._config_path(name).read_text(encoding="utf-8")
                    if self._config_path(name).exists()
                    else None
                )
                for name in files
            }
            # An edit that restores the shared bytes should also restore inheritance.
            _, base = reference_directory(local_directory(self.config.root))
            inherited = config_paths(base) if base else {}
            after = {name: None if name not in {"project.yaml", "agents.yaml"} and name in inherited and inherited[name].read_bytes() == value.encode("utf-8")
                     else value for name, value in files.items()}
            journal = self.private / "config-edit.json"
            journal.write_text(
                canonical_json(
                    {
                        "before": before,
                        "after": after,
                        "config_root": str(local_directory(self.config.root)),
                        "task_root": str(self.config.root),
                    }
                ),
                encoding="utf-8",
            )
            if os.name != "nt":
                journal.chmod(0o600)
            try:
                for name, text in after.items():
                    path = self._config_path(name)
                    if text is None:
                        path.unlink(missing_ok=True)
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True)
                    fd, temporary = tempfile.mkstemp(prefix=".config-", dir=path.parent)
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as stream:
                            stream.write(text)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temporary, path)
                    finally:
                        Path(temporary).unlink(missing_ok=True)
                candidate, stamp = self._load_stable_config(self.config.root)
                await self._apply_config(candidate)
                self._config_stamp = stamp
                journal.unlink()
            except BaseException:
                self._recover_config_edit(rollback=True)
                raise
        return {
            "status": "adopted_at_controllable_boundary",
            "version": self.config.version,
        }

    async def immediate_target(self, record):
        if not record or record["status"] != "running":
            return False
        if str(record["owner"]).startswith("host_"):
            return self.store.has_active_auth_host(record["owner"], instant_message=True)
        return bool(self.driver and await self.driver.supports_immediate(record["execution_id"]))

    async def send_message(
        self,
        instance_id: str,
        content: str,
        mode: str = "next_round",
        allow_defer: bool = False,
        expected_execution: str | None = None,
        *, operation_id: str | None = None,
    ) -> dict:
        if (
            not isinstance(instance_id, str) or not instance_id
            or not isinstance(content, str)
            or not content.strip()
            or len(content) > 64000
            or mode not in ("immediate", "next_round")
        ):
            raise ResearchError(
                "invalid_message", "Message content and delivery mode are invalid"
            )
        instance = self.store.get_local("instances", instance_id)
        if instance is None:
            raise ResearchError(
                "not_found", "Target instance is not on this project node"
            )
        if operation_id is not None and (not isinstance(operation_id,str) or not 1 <= len(operation_id) <= 256):
            raise ResearchError("invalid_message", "Invalid message operation ID")
        if mode == "immediate" and operation_id is not None and (
                operation_id in {".",".."} or any(c in operation_id for c in "/\\?#%")):
            raise ResearchError("invalid_message", "Immediate message IDs must fit one URL path segment")
        operation_id = operation_id or new_id("message")
        bound = self.store.get_local("immediate_messages", operation_id)
        deferred = False
        if bound:
            if (mode != "immediate" or bound["instance_id"] != instance_id
                    or expected_execution and expected_execution != bound["execution_id"]):
                raise ResearchError("operation_conflict", "Message already belongs to a different delivery")
        elif mode == "immediate":
            previous = self.store.operation(operation_id)
            if previous and not (allow_defer and get_path(previous,"command.args.entry.domain.delivery_mode") == "next_round"):
                raise ResearchError("operation_conflict", "Original operation has no matching immediate delivery")
            deferred = previous is not None
            if deferred:
                mode = "next_round"
        execution_id = bound["execution_id"] if bound else instance.get("execution_id") or instance.get("current_execution")
        record = self.runtime.get_execution(execution_id, header=True) if execution_id and not bound else None
        if expected_execution and not bound and not deferred and (
                execution_id != expected_execution or not record or record["status"] != "running"):
            raise ResearchError("execution_changed", "所选轮次已经结束，请刷新后重试")
        if mode == "immediate" and not bound and not await self.immediate_target(record):
            if not allow_defer:
                raise ResearchError(
                    "instant_message_unsupported",
                    "This running backend does not support immediate delivery; explicitly allow next-round delivery",
                )
            mode = "next_round"
        if mode == "immediate" and not bound and self.state.node_policy() is not None:
            principal = self.runtime.execution_principal(execution_id)
            self.state._guard(principal).check_query_paths("user_messages", ["domain.content"])
        def bind_delivery(store):
            owner = record["owner"]
            target = {"operation_id":operation_id,"execution_id":execution_id,"instance_id":instance_id,"owner":owner}
            status = "queued" if owner.startswith("host_") else "awaiting_commit"
            if not store.put_if_absent("immediate_messages",operation_id,{**target,"status":status}):
                existing = store.get_local("immediate_messages",operation_id)
                if any(existing.get(k) != v for k,v in target.items()):
                    raise ResearchError("operation_conflict", "Message already belongs to a different execution")
        result = await self.state.call(
            "state.append",
            {
                "material": "user_messages",
                "entry": {
                    "record_type": "item",
                    "domain": {
                        "content": content,
                        "target_instance_id": instance_id,
                        "target_node_id": self.config.node_id,
                        "delivery_mode": mode,
                        "delivery_state": "saved",
                    },
                },
            },
            self.operator(),
            operation_id=operation_id,
            on_registered=bind_delivery if mode == "immediate" and not bound else None,
        )
        if mode == "immediate" and result.get("status") not in {"committed","rejected"}:
            result = self.store.operation_receipt(operation_id) or result
        delivery = "saved"
        if result.get("status") == "committed" and mode == "immediate":
            queued = self.store.get_local("immediate_messages",operation_id)
            if queued["owner"].startswith("host_"):
                delivery = "queued" if queued["status"] == "saving" else queued["status"]
            else:
                delivery = await self._deliver_to_driver(queued,result)
        elif mode == "immediate":
            delivery = (
                "waiting_for_commit"
                if result.get("status") != "rejected"
                else "rejected"
            )
            if delivery == "rejected":
                queued = self.store.get_local("immediate_messages",operation_id)
                if queued and queued["status"] in {"saving","awaiting_commit","ready","queued"}:
                    self.store.put_local("immediate_messages",operation_id,{**queued,"status":"rejected"})
        await self.events.emit(
            "message_saved",
            {
                "instance_id": instance_id,
                "receipt": result.get("status"),
                "delivery": delivery,
            },
        )
        return {"receipt": result, "delivery": delivery, "mode": mode,
                **({"execution_id":execution_id} if mode == "immediate" else {})}

    def _immediate_item(self, operation_id, receipt, acl):
        for rid in receipt["result"]["record_ids"]:
            record = self.store.get_record("user_messages",rid,acl.owner("user_messages"))
            if not record or record.get("record_state") != "active":
                continue
            domain = record.get("domain",{})
            if (domain.get("target_instance_id") != acl.principal.instance_id
                    or domain.get("target_node_id") != self.config.node_id or domain.get("delivery_mode") != "immediate"):
                continue
            try:
                visible = acl.read("user_messages",record)
            except ResearchError as exc:
                if exc.code in {"permission_denied","read_denied","not_found_or_not_visible","material_not_selected"}:
                    continue
                raise
            content = visible.get("domain",{}).get("content")
            if isinstance(content,str):
                return {"message_id":operation_id,"record_id":rid,"content":content,"created_at":visible.get("created_at")}
        return None

    def _schedule_direct_messages(self):
        if (self._stop.is_set() or self._draining_direct_messages or not self.state.ready
                or len(self._direct_jobs) >= DIRECT_DELIVERY_CONCURRENCY):
            return
        executions, self._direct_until = self.store.direct_message_executions(
            self._direct_after, self._direct_until, DIRECT_DELIVERY_BATCH)
        for eid in executions:
            self._direct_after = eid
            if eid not in self._direct_jobs:
                messages = self.store.confirmed_direct_messages(eid, DIRECT_DELIVERY_BATCH)
                if messages:
                    self._direct_jobs[eid] = asyncio.create_task(self._resume_direct_messages(eid,messages))
            if len(self._direct_jobs) >= DIRECT_DELIVERY_CONCURRENCY:
                break
        if not executions or self._direct_after == self._direct_until:
            self._direct_after, self._direct_until = "", None

    async def _resume_direct_messages(self, eid, messages):
        try:
            for queued, receipt in messages:
                mid = queued["operation_id"]
                if receipt["status"] == "rejected":
                    self.store.cas_local("immediate_messages",mid,"status","ready",{**queued,"status":"rejected"})
                elif receipt["status"] == "committed":
                    delivery = await self._deliver_to_driver(queued,receipt)
                    if delivery == "waiting_for_target":
                        break
                    await self.events.emit("message_delivery",{"instance_id":queued["instance_id"],
                                           "execution_id":eid,"message_id":mid,"status":delivery})
        except Exception as exc:
            await self.events.emit("message_delivery_error",{"execution_id":eid,"error":type(exc).__name__})
        finally:
            self._direct_jobs.pop(eid,None)

    async def _stop_direct_messages(self):
        jobs = list(self._direct_jobs.values())
        self._draining_direct_messages = True
        try:
            for job in jobs:
                job.cancel()
            if jobs:
                await await_owned(asyncio.gather(*jobs,return_exceptions=True))
        finally:
            self._direct_jobs.clear()
            self._direct_after, self._direct_until = "", None
            self._draining_direct_messages = False

    async def _deliver_to_driver(self, queued, receipt):
        mid, eid = queued["operation_id"], queued["execution_id"]
        if queued["status"] != "ready":
            # Older direct sends left 'saving' on disk while the adapter was running.
            return "delivery_unknown" if queued["status"] == "saving" else queued["status"]
        def mark(status):
            if self.store.cas_local("immediate_messages",mid,"status","ready",{**queued,"status":status}):
                return status
            return self.store.get_local("immediate_messages",mid)["status"]

        def waiting():
            current = self.store.get_local("immediate_messages",mid)["status"]
            return "waiting_for_target" if current == "ready" else current

        try:
            target = self.runtime.get_execution(eid,header=True)
            if target["instance_id"] != queued["instance_id"] or target["owner"] != queued["owner"]:
                return mark("not_delivered")
            if target["status"] in {"admitting","prepared","starting","unknown"}:
                return waiting()
            if target["status"] != "running":
                return mark("not_delivered")
            await self.runtime.checkpoint(eid)
            principal = self.runtime.execution_principal(eid)
            if self.state.node_policy() is None:
                principal = replace(principal, selected_materials=None)
            item = self._immediate_item(mid,receipt,self.state._guard(principal))
        except ResearchError as exc:
            if exc.code in {"not_ready","state_not_ready","execution_paused","project_paused","project_budget_exhausted"}:
                return waiting()
            return mark("not_delivered")
        if item is None:
            return mark("not_delivered")
        if self.driver is None or self._stop.is_set() or self._draining_direct_messages:
            return waiting()
        # Only the successful claimant may call the adapter. Cancellation or process
        # exit after this durable write leaves the attempt uncertain.
        if not self.store.cas_local("immediate_messages",mid,"status","ready",{**queued,"status":"delivery_unknown"}):
            return self.store.get_local("immediate_messages",mid)["status"]
        try:
            if await self.driver.send_message(eid,item["content"]) is True:
                with self.store.transaction():
                    self.runtime.history.put(eid,"immediate:"+mid,"user",item["content"])
                    self.store.put_local("immediate_messages",mid,{**queued,"status":"delivered","delivered_at":utc_now()})
                return "delivered"
        except (ResearchError, OSError) as exc:
            await self.events.emit("message_delivery",{"instance_id":queued["instance_id"],"status":"delivery_unknown",
                                   **({"error":exc.to_dict()} if isinstance(exc,ResearchError) else {})})
        return "delivery_unknown"

    async def host_messages(self, execution_id: str, owner: str, *, message_id=None) -> list[dict]:
        record = self.runtime.get_execution(execution_id, header=True)
        if record["owner"] != owner:
            raise ResearchError(
                "permission_denied", "Execution belongs to another host"
            )
        await self.runtime.checkpoint(execution_id)
        receipts = self.store.host_message_receipts(execution_id,owner,message_id)
        if not receipts:
            return []
        principal = replace(
            self.runtime.execution_principal(execution_id), selected_materials=None
        )
        messages = []
        acl = self.state._guard(principal)
        for operation_id,receipt in receipts:
            if receipt["status"] == "committed":
                item = self._immediate_item(operation_id,receipt,acl)
                if item:
                    messages.append(item)
            elif receipt["status"] == "rejected":
                queued = self.store.get_local("immediate_messages",operation_id)
                self.store.put_local("immediate_messages",operation_id,{**queued,"status":"rejected"})
        return messages

    async def acknowledge_host_message(
        self, execution_id: str, owner: str, message_id: str, *, delivery="delivered"
    ) -> dict:
        if delivery not in ("delivered", "delivery_unknown"):
            raise ResearchError("invalid_message", "Unknown delivery result")
        queued = self.store.get_local("immediate_messages", message_id)
        if (
            not queued
            or queued["execution_id"] != execution_id
            or queued["owner"] != owner
        ):
            raise ResearchError(
                "permission_denied", "Message belongs to another execution"
            )
        if queued["status"] in {"delivered", "delivery_unknown"}:
            return {"status": queued["status"], "message_id": message_id}
        messages = await self.host_messages(execution_id, owner, message_id=message_id)
        with self.store.transaction():
            queued = self.store.get_local("immediate_messages", message_id)
            if queued["status"] in {"delivered","delivery_unknown"}:
                return {"status":queued["status"],"message_id":message_id}
            if not messages:
                raise ResearchError("message_not_ready", "Message has not committed or cannot be delivered")
            self.store.put_local("immediate_messages", message_id,
                                 {**queued, "status": delivery, "delivered_at": utc_now()})
            if delivery == "delivered":
                self.runtime.history.put(execution_id, "immediate:"+message_id, "user", messages[0]["content"])
        await self.events.emit(
            "message_delivery",
            {
                "execution_id": execution_id,
                "message_id": message_id,
                "status": delivery,
            },
        )
        return {"status": delivery, "message_id": message_id}

    async def invoke_execution_tool(
        self, execution_id: str, tool_id: str, arguments: dict, call_id: str
    ):
        principal, toolset = self.runtime.execution_tool_binding(execution_id)
        async def check():
            await self.runtime.checkpoint(execution_id, cached=self.state.cached_access(tool_id, arguments))
        await check()
        result = await self.tools.invoke(
            tool_id,
            arguments,
            principal,
            call_id,
            toolset=toolset,
            checkpoint=check,
        )
        await self.events.emit(
            "tool_result",
            {
                "execution_id": execution_id,
                "tool_id": tool_id,
                "call_id": call_id,
                "status": result.get("status"),
            },
        )
        return result
