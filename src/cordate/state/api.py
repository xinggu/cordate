"""Agent-facing state operations backed by one validated commit channel."""

from __future__ import annotations
import copy
import asyncio
from contextlib import contextmanager
import json
import math
import hashlib
import io
import threading
from pathlib import Path
from cordate.config.loader import CORE_FIELDS, business_path, handoff_outcomes, uses_status_transitions
from cordate.config.schema import json_value_key
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.util import canonical_json, digest, get_path, new_id, utc_now
from .content import ContentVerifier, content_identity
from .permissions import (
    Permissions,
    fail,
    flatten,
    matches,
    path_allowed,
    project_fields,
    transition_allowed,
)
from .control import initial_control, apply_control, validate_model_admission
from .membership import membership_transition
from . import (
    token_seats,
    boards,
    discussion,
    goal_completion,
    messages,
    tasks as task_semantics,
    workflow,
)
from .store import COMPLETION_CHANGE_LIMIT
from .control_rows import COLLECTIONS, ControlItems, control_changes, has_unfinished_execution
from .triggers import (
    TRIGGER_PAGE_COMMAND, TRIGGER_PAGE_KEY, missing_sources, record_events, sync_trigger_page,
    trigger_needs_pages, trigger_scan_boundary, trigger_scan_progress,
)

TOOL_ARGUMENTS = {
    "state.task_discussion": {"required": ("material", "event_id", "text"),
                              "allowed": ("material", "event_id", "text", "notify", "wait", "reply_to")},
    "state.describe": {"required": (), "allowed": ("material",)},
    "state.get": {
        "required": ("material",),
        "allowed": ("material", "id", "fields", "include_revision","board_version"),
    },
    "state.query": {
        "required": ("material",),
        "allowed": (
            "material",
            "where",
            "fields",
            "limit",
            "cursor",
            "include_void",
            "sort",
            "relation",
            "thread_ref",
            "filter",
            "order_by",
            "view",
        ),
    },
    "state.append": {
        "required": ("material", "entry"),
        "allowed": ("material", "entry"),
    },
    "state.update": {"required": ("material", "fields"), "allowed": ("material", "id", "fields", "expected_revision")},
    "state.propose": {
        "required": ("material", "entry"),
        "allowed": ("material", "entry", "id", "expected_revision"),
    },
    "state.set_status": {
        "required": ("material", "id", "status"),
        "allowed": (
            "material",
            "id",
            "status",
            "reason",
            "evidence_refs",
            "expected_status",
            "expected_revision",
            "output",
        ),
    },
    "state.replace": {
        "required": ("material", "id"),
        "allowed": ("material", "id", "replacement", "patch", "reason", "expected_revision"),
    },
    "state.board": {
        "required": ("material","id","operation"),
        "allowed": ("material","id","operation","domain","title","reason","expected_version"),
    },
    "state.invalidate": {
        "required": ("material", "id"),
        "allowed": ("material", "id", "reason", "evidence_refs"),
    },
    "state.export": {
        "required": ("material",),
        "allowed": ("material", "selection", "format", "fields"),
    },
    "state.task_create": {
        "required": ("material", "kind"),
        "allowed": ("material", "kind", "input", "target", "priority"),
    },
    "state.task_reply": {
        "required": ("material", "id", "result"),
        "allowed": (
            "material",
            "id",
            "result",
            "output",
            "reason",
            "evidence_refs",
            "expected_revision",
        ),
    },
    "state.task_set_priority": {
        "required": ("material", "id", "priority"),
        "allowed": (
            "material",
            "id",
            "priority",
            "reason",
            "expected_revision",
        ),
    },
    "state.task_resume": {
        "required": ("material", "id"),
        "allowed": ("material", "id", "reason", "expected_revision"),
    },
    "state.task_cancel": {
        "required": ("material", "id", "reason"),
        "allowed": ("material", "id", "reason", "expected_revision"),
    },
}
WRITE_TOOLS = {"update", "board", "append", "set_status", "replace", "invalidate", "propose", discussion.ACTION}
TASK_ACTIONS = frozenset(task_semantics.TASK_ACTIONS)


class LocalCommitter:
    """The same deterministic mutation validation, committed in one SQLite transaction."""

    def __init__(self, service):
        self.service = service

    async def submit(self, command, operation_id):
        with self.service.store.transaction():
            previous = self.service.store.register_operation(operation_id, command)
            if previous:
                return previous
            try:
                effects = self.service.evaluate(command)
            except ResearchError as exc:
                receipt = {
                    "status": "rejected",
                    "operation_id": operation_id,
                    "error": exc.to_dict(),
                }
            else:
                self.service.apply_effects(effects)
                receipt = {
                    "status": "committed",
                    "operation_id": operation_id,
                    "result": effects["result"],
                }
            self.service.store.save_receipt(operation_id, receipt)
            if receipt["status"] == "committed":
                self.service.remember_committed_trigger_sync(command)
            return receipt


class BoundState:
    def __init__(self, service, principal):
        self._service, self._principal = service, principal

    async def call(self, tool, args, operation_id=None):
        return await self._service.call(tool, args, self._principal, operation_id)


class StateService:
    def __init__(self, config, store, committer=None):
        self.join_policy = None
        self.config, self.store = config, store
        self._content_verifier = ContentVerifier(store.content_dir)
        self._export_slots = asyncio.Semaphore(2)
        self._export_jobs = set()
        self._query_slots = asyncio.Semaphore(2)
        self._query_jobs = set()
        self._imports = set()
        self._activity_lock = threading.Lock()
        self._closing = False
        with store.transaction():
            bound = store.get_local("store_identity", "project_id")
            if bound is not None and bound != config.project_id:
                fail(
                    "wrong_project", "This database is already bound to another project"
                )
            store.put_if_absent("store_identity", "project_id", config.project_id)
            if store.get_local("store_identity", "node_id") != config.node_id:
                store.put_local("store_identity", "node_id", config.node_id)
        self.local_committer = LocalCommitter(self)
        self.committer = committer or self.local_committer
        self.ready = config.project.get("participation", "standalone") not in (
            "network",
            "distributed",
        )
        self.blocked_reason = None if self.ready else "network_not_started"
        self._query_ttl = 300
        self.set_config(config)
        with store.transaction():
            header = store.get_shared("control")
            if header is None:
                store.put_shared("control", initial_control(config))
            elif not store.get_shared("protocol_head") and any(header.get(name) for name in COLLECTIONS):
                updates, removed = control_changes(self._control(), True)
                self.apply_effects({"records":[], "shared":updates, "removed_keys":removed})
        store.schedule_query_cleanup(only_if_present=True)

    async def aclose(self):
        with self._activity_lock:
            self._closing = True
            imports = tuple(self._imports)
        self.ready = False
        self.blocked_reason = "state_closed"
        jobs = [task for task in self._export_jobs | self._query_jobs if task is not asyncio.current_task()]
        for task in jobs:
            if not task.done():
                task.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        if imports:
            def drain():
                for done in imports:
                    done.wait()
            await asyncio.to_thread(drain)

    @contextmanager
    def _import_activity(self):
        done = threading.Event()
        with self._activity_lock:
            if self._closing:
                fail("state_not_ready", "State service is closing")
            self._imports.add(done)
        try:
            yield
        finally:
            with self._activity_lock:
                self._imports.discard(done)
                done.set()

    def node_policy(self, node_id=None, *, confirmed=False):
        identity = node_id or self.config.node_id
        fallback = self.join_policy if identity == self.config.node_id and not confirmed else None
        return self.store.get_shared("node_policy:" + identity, fallback)

    def readable_materials(self):
        policy = self.node_policy()
        return {name: schema for name, schema in self.config.states.items()
                if policy is None or policy["materials"].get(name, {}).get("read")}

    def role_allowed(self, role_id, node_id=None, *, confirmed=False):
        policy = self.node_policy(node_id, confirmed=confirmed)
        return policy is None or role_id in policy["roles"]

    def require_role(self, role_id, node_id=None, *, confirmed=False):
        if not self.role_allowed(role_id, node_id, confirmed=confirmed):
            fail("permission_denied", "节点 token 未授予这个执行角色")

    def set_config(self, config):
        self.config = config
        self.goal_material = next((name for name, schema in config.states.items()
                                   if schema.get("kind") == "project_goal"), None)
        if config.project.get("completion") and not config.project["completion"].get("goal"):
            self.store.enable_completion_cache(config.project["completion"]["material"])
        version = getattr(config, "common_version", None) or digest(
            {
                "project": config.project,
                "states": config.states,
                "characters": config.characters,
                "flows": getattr(config, "flows", {}),
                "tools": getattr(config, "tools", {}),
                "model_policies": config.raw.get("model_policies", {}),
                "triggers": config.raw.get("triggers", {}),
            }
        )
        if getattr(self, "common_version", None) != version:
            self.invalidate_trigger_catch_up()
        self.common_version = version

    def invalidate_trigger_catch_up(self):
        """Fence in-flight replies when the confirmed policy or state is replaced."""
        self._trigger_epoch = object()
        self._triggers_synced_epoch = None
        self._trigger_sync_operation = None

    def _trigger_scan_stamp(self):
        return [self.common_version, self.store.shared_digest()]

    @property
    def trigger_catch_up_ready(self):
        return not self.config.raw.get("triggers") or self._triggers_synced_epoch is self._trigger_epoch

    def remember_committed_trigger_sync(self, envelope):
        """Record the exact checked state inside the successful commit transaction."""
        if (envelope.get("kind") == "control" and envelope["command"].get("kind") == "sync_triggers"
                and envelope.get("common_version") == self.common_version):
            self.store.put_local("trigger_catch_up", "checked", self._trigger_scan_stamp())

    async def ensure_trigger_events(self):
        """Fill old matching records through the normal shared commit channel."""
        epoch = self._trigger_epoch
        if not self.ready or self.trigger_catch_up_ready:
            return
        peer_view = getattr(self.committer, "trigger_page_view", None)
        with self.store.read_view():
            checked = self.store.get_local("trigger_catch_up", "checked") == self._trigger_scan_stamp()
            progress = trigger_scan_progress(self, trigger_scan_boundary(self)) if peer_view else None
            if checked or (progress and progress["next"] is None):
                self._triggers_synced_epoch = epoch
                self._trigger_sync_operation = None
                return
            pages = peer_view and self._trigger_sync_operation is None and (progress or trigger_needs_pages(self))
        if pages and await self._ensure_trigger_pages(peer_view, epoch):
            return
        if self._trigger_epoch is not epoch or not self.ready:
            return
        await self._ensure_legacy_triggers(epoch)

    async def _ensure_trigger_pages(self, peer_view, epoch):
        while self._trigger_epoch is epoch and self.ready:
            try:
                view = await peer_view()
            except ResearchError:
                if self._trigger_epoch is not epoch or not self.ready:
                    return True
                raise
            if self._trigger_epoch is not epoch or not self.ready:
                return True
            if view is None:
                return False  # A legacy arbiter cannot evaluate a new page command.
            with self.store.read_view():
                boundary = trigger_scan_boundary(self)
                progress = trigger_scan_progress(self, boundary)
                if progress and progress["next"] is None:
                    self._triggers_synced_epoch = epoch
                    return True
                command = {"kind": TRIGGER_PAGE_COMMAND, "view": view, "boundary": boundary,
                           "cursor": progress["next"] if progress else None}
            # The checkpointed cursor and member view determine the exact new
            # operation, including concurrent callers and retries after restart.
            try:
                receipt = await self.submit_control_change(command, operation_id="trigger_page_" + digest(command))
            except ResearchError:
                if self._trigger_epoch is not epoch or not self.ready:
                    return True
                raise
            if self._trigger_epoch is not epoch:
                return True
            if receipt.get("error", {}).get("code") == "trigger_pages_unavailable":
                return False  # The arbiter has no confirmed support from the whole view.
            if receipt["status"] != "committed":
                fail("trigger_sync_pending", "Trigger catch-up is not confirmed")
            if receipt.get("result", {}).get("complete") is True:
                self._triggers_synced_epoch = epoch
                return True
            await asyncio.sleep(0)  # Release the ordering lock between pages.
        return True

    async def _ensure_legacy_triggers(self, epoch):
        with self.store.transaction():
            stamp = self._trigger_scan_stamp()
            checked = self.store.get_local("trigger_catch_up", "checked")
            missing = checked != stamp and next(missing_sources(self, self._control()), None) is not None
            if not missing and checked != stamp:
                self.store.put_local("trigger_catch_up", "checked", stamp)
        if not missing:
            self._triggers_synced_epoch = epoch
            self._trigger_sync_operation = None
            return

        operation = self._trigger_sync_operation
        if operation is None:
            operation = self._trigger_sync_operation = new_id("trigger_sync")
        try:
            receipt = await self.submit_control_change({"kind": "sync_triggers"}, operation_id=operation)
        except ResearchError:
            if self._trigger_epoch is not epoch or self._trigger_sync_operation != operation:
                return
            raise
        if self._trigger_epoch is not epoch or self._trigger_sync_operation != operation:
            return
        if receipt["status"] != "committed":
            fail("trigger_sync_pending", "Trigger catch-up is not confirmed")
        self._triggers_synced_epoch = epoch
        self._trigger_sync_operation = None

    def check_trigger_input(self, binding, principal, *, allow_omission=False):
        """Check eligibility, without reading input or inventing an execution grant."""
        acl = Permissions(self, principal)
        event = self._control().get("trigger_events", {}).get(binding["event_id"])
        if not event:
            fail("invalid_trigger", "Trigger occurrence is not confirmed")
        ref = event["source"]
        try:
            specs = acl.specs("read", ref["material"])
        except ResearchError as exc:
            if allow_omission and exc.code in {
                "permission_denied",
                "not_found_or_not_visible",
            }:
                return False
            raise ResearchError(
                "trigger_source_unreadable",
                "This execution cannot read the trigger source",
            ) from exc
        selected = principal.selected_materials
        if selected is not None and not any(
            s.get("material") == ref["material"] and s.get("id") == ref["id"]
            for s in selected
        ):
            if allow_omission:
                return False
            fail(
                "trigger_source_unreadable",
                "The selected input excludes the trigger source",
            )
        if any(s.get("records") == "own_authored" for s in specs):
            record = self.store.get_record(ref["material"], ref["id"])
            if not record or not acl.own(record):
                if allow_omission:
                    return False
                fail(
                    "trigger_source_unreadable",
                    "The trigger source is outside the instance record scope",
                )
        return True

    def trigger_input(self, binding, principal, *, include_record=True):
        """Read one source with the real committed execution and all its ACLs."""
        with self.store.transaction():
            acl = self._guard(principal)
            execution = (
                self._control().get("executions", {}).get(principal.execution_id)
            )
            if not execution or execution.get("trigger") != binding:
                fail(
                    "invalid_trigger", "Trigger input requires its committed execution"
                )
            event = self._control().get("trigger_events", {}).get(binding["event_id"])
            if not event:
                fail("invalid_trigger", "Trigger occurrence is not confirmed")
            ref = event["source"]
            record = self.store.get_record(ref["material"], ref["id"])
            if not record:
                fail("not_found_or_not_visible", "Trigger source is absent")
            result = {
                "event_id": event["id"],
                "trigger_id": event["trigger_id"],
                "source": copy.deepcopy(ref),
                "trigger_revision": event["source_revision"],
                "current_revision": record["_revision"],
                "index": binding["index"],
            }
            rule = self.config.triggers.get(event["trigger_id"], {})
            if outcomes := handoff_outcomes(self.config.states, rule):
                result["outcomes"] = outcomes
                if rule["result"] == "review":
                    result["proposal_review"] = True
            workflow_spec = workflow.spec(self.config)
            if workflow_spec and workflow_spec.get("material") == ref["material"]:
                domain = record.get("domain") if isinstance(record.get("domain"), dict) else {}
                kind = domain.get("kind")
                contract = workflow.contract_summary(self.config, kind)
                if contract:
                    result["contract"] = contract
            if not include_record:
                result["record_omitted"] = (
                    "The current flow step excludes source content."
                )
                subject = workflow.subject_ref(record)
                if subject is not None:
                    result["subject"] = self._subject_projection(acl, record, subject, content=False)
                return result
            visible = acl.read(ref["material"], record)
            if len(canonical_json(visible).encode()) <= 64 * 1024:
                result["record"] = visible
            else:
                result["reference_only"] = True
                result["read_hint"] = (
                    "Use state.get with permitted fields to read this source."
                )
            subject = workflow.subject_ref(record)
            if subject is not None:
                result["subject"] = self._subject_projection(acl, record, subject)
            return result

    def _subject_projection(self, acl, task_record, subject, *, content=True):
        """Project the record a ticket is about with this execution's own grant.

        A missing or unreadable subject stays a reference: the handoff input
        must not fail just because its target is gone or out of scope.
        """
        projection = {
            "material": subject["material"],
            "id": subject["id"],
            "revision": (task_record.get("domain") or {}).get("subject_revision"),
        }
        if not content:
            return projection
        try:
            record = self.store.get_record(
                subject["material"], subject["id"], acl.owner(subject["material"])
            )
        except ResearchError:
            projection["unreadable"] = True
            return projection
        if not record:
            projection["missing"] = True
            return projection
        try:
            visible = acl.read(subject["material"], record)
        except ResearchError:
            projection["unreadable"] = True
            return projection
        projection["current_revision"] = record["_revision"]
        if len(canonical_json(visible).encode()) <= 64 * 1024:
            projection["record"] = visible
        else:
            projection["reference_only"] = True
            projection["read_hint"] = (
                "Use state.get with permitted fields to read this subject."
            )
        return projection

    def bind(self, principal):
        return BoundState(self, principal)

    def _control(self, *, itemized=True):
        value = self.store.get_shared("control", initial_control(self.config))
        if itemized:
            for name in COLLECTIONS:
                value[name] = ControlItems(self.store, name, value.get(name, {}))
        return value

    async def control_snapshot(self, *sections):
        with self.store.lock:
            control = self._control()
            value = {name: control[name].snapshot() if name in COLLECTIONS else control[name]
                     for name in sections or control}
            if "project" in value and self.project_complete():
                value["project"]["status"] = "completed"
            return value

    def goal_phase(self):
        if not self.goal_material:
            return None
        return self._goal_phase(self.store.get_record(self.goal_material, "project_goal"))

    def _goal_phase(self, record):
        schema = self.config.states[self.goal_material]
        status = record["status"] if record else schema["initial_status"]
        return {"status": status, "roles": schema["phase_roles"].get(status, ()),
                "stops": (record or {}).get("_phase_stops", {}), "revision": record["_revision"] if record else None, "initialized": bool(record)}

    def project_goal_snapshot(self, *, acl=None, project_status=None):
        """Read the existing lifecycle and an optional authorized, confirmed phase."""
        with self.store.read_view():
            status = project_status
            if status is None:
                status = self._control()["project"]["status"]
                if self.project_complete():
                    status = "completed"
            snapshot = {"status": status, "completion_configured": bool(self.config.project.get("completion")), "phase": None}
            material = self.goal_material
            if acl is not None and material and (record := self.store.get_record(material, "project_goal")):
                try:
                    visible = acl.read(material, record, ["status"])
                except ResearchError as exc:
                    if exc.code not in {"permission_denied", "not_found_or_not_visible"}:
                        raise
                else:
                    if "status" in visible:
                        phase = self._goal_phase(record)
                        snapshot["phase"] = {
                            "material": material, "status": visible["status"], "roles": phase["roles"],
                            "revision": phase["revision"], "initialized": True,
                        }
            return snapshot

    def phase_allows(self, role, grant=None):
        phase = self.goal_phase()
        return phase is None or (phase["status"] != "complete" and role in phase["roles"]
                                 and (grant is None or grant.get("phase_epoch") == phase["stops"].get(role)))

    def require_phase(self, role, grant=None):
        if not self.phase_allows(role, grant):
            fail("goal_phase_inactive", "项目目标阶段已切换，此角色当前不能执行")

    async def initialize_goal(self):
        if not self.goal_material or not self.ready or self.store.get_record(self.goal_material, "project_goal"):
            return
        master = self.config.project.get("master_node_id")
        if master and master != self.config.node_id:
            return
        actor = Principal(self.config.project_id, self.config.node_id, "operator",
                          kind="user", subject_id="operator", admin=True)
        await self.call("state.append", {"material": self.goal_material, "entry": {"domain": {}}},
                        actor, "init_goal_" + digest([self.goal_material, self.common_version, self.config.node_id]))

    def project_complete(self):
        if self.goal_material and self.goal_phase()["status"] == "complete":
            return True
        completion = self.config.project.get("completion")
        if not completion or completion.get("goal"):
            return False
        material = completion["material"]
        rule = digest(completion)
        allowed = completion.get("writer_roles")

        def qualifies(record):
            return goal_completion.result_writer_matches(record, completion, allowed) and matches(
                record, completion.get("where", {}))

        with self.store.read_view() as db:
            version = db.execute("SELECT generation FROM main.completion_generations WHERE material=?", (material,)).fetchone()[0]
            cached = db.execute(
                "SELECT witness,changes FROM temp.completion_cache WHERE material=? AND rule=? AND generation=?",
                (material, rule, version)).fetchone()
            if cached is not None and cached["changes"] == 0:
                return cached["witness"] is not None

            rescan = cached is None or cached["changes"] >= COMPLETION_CHANGE_LIMIT
            witness = None
            if not rescan:
                dirty = [row[0] for row in db.execute("SELECT id FROM temp.completion_dirty WHERE material=?", (material,))]
                witness = cached["witness"]
                if witness is None or witness in dirty:
                    witness = next((rid for rid in dirty
                                    if (record := self.store.get_record(material, rid)) and qualifies(record)), None)
                    # Other unchanged records might also qualify if the old witness was withdrawn.
                    rescan = witness is None and cached["witness"] is not None
            if rescan:
                witness = next((r["id"] for r in self.store.iter_records(material) if qualifies(r)), None)
            db.execute("DELETE FROM temp.completion_dirty WHERE material=?", (material,))
            db.execute("INSERT OR REPLACE INTO temp.completion_cache VALUES(?,?,?,?,0)",
                       (material, rule, version, witness))
            return witness is not None

    def find_records(self, material, where=None, limit=1000):
        records = []
        with self.store.transaction():
            record_id = (where or {}).get("id")
            for record in self.store.iter_records(material, record_id=record_id if isinstance(record_id,str) else None):
                if matches(record, where or {}):
                    records.append(record)
                    if len(records) >= limit:
                        break
        return records

    def status_writer(self, material, record_id):
        return (self.store.get_record(material, record_id) or {}).get("_status_writer")

    def offline_capable(self, tool, args):
        if not hasattr(self.committer, "sign_append"):
            return False
        action = tool.removeprefix("state.")
        schema = self.config.states.get(args.get("material"), {})
        return action in {"query", "get", "describe"} or (
            (action == "append" or action == "propose" and "id" not in args) and (schema.get("offline_append") or schema.get("scope") in {"instance_private","node_private"})
        )

    def cached_access(self, tool, args):
        return self.blocked_reason in {"arbiter_unreachable", "peer_unreachable", "bind_address_unavailable"} and self.offline_capable(tool, args)

    def _guard(self, principal, cached=False):
        if self._closing or not self.ready and not cached:
            fail(
                "state_not_ready",
                self.blocked_reason or "State is not ready for research",
            )
        if principal.execution_id:
            execution = self._control()["executions"].get(principal.execution_id)
            if (
                not execution
                or execution.get("finished")
                or execution.get("fenced")
                or any(
                    execution.get(k) != getattr(principal, k)
                    for k in ("node_id", "role_id", "instance_id")
                )
            ):
                fail("execution_not_active", "Execution has no current confirmed grant")
        if self.goal_material and principal.kind == "instance":
            self.require_phase(principal.role_id, execution if principal.execution_id else None)
        # Local prompt/count versions advance at the next execution boundary.
        # Current common role grants are always intersected with the bound restrictions.
        return Permissions(self, principal)

    @staticmethod
    def _validate_args(tool, args):
        if tool not in TOOL_ARGUMENTS:
            fail("unknown_tool", "Unknown state tool")
        if not isinstance(args, dict):
            fail("invalid_arguments", "Arguments must be an object")
        try:
            encoded_size = len(canonical_json(args).encode("utf-8"))
        except (ValueError, TypeError, RecursionError) as exc:
            raise ResearchError("invalid_arguments", "State arguments must encode as finite UTF-8 JSON") from exc
        if encoded_size > 1024 * 1024:
            fail(
                "arguments_too_large",
                "State operation exceeds the one MiB argument bound",
            )
        rule = TOOL_ARGUMENTS[tool]
        if set(args) - set(rule["allowed"]) or set(rule["required"]) - set(args):
            fail("invalid_arguments", "Unexpected or missing tool arguments")
        if "include_revision" in args and type(args["include_revision"]) is not bool:
            fail("invalid_arguments", "include_revision must be a boolean")
        for key in ("board_version","expected_version"):
            if key in args and (type(args[key]) is not int or args[key] < 1):
                fail("invalid_arguments","帖子版本必须为正整数")
        if tool == "state.board":
            op = args["operation"]
            if op not in ("edit","withdraw","rename","close","reopen","archive","hide"):
                fail("invalid_arguments","未知的留言板操作")
            if ("domain" in args) != (op=="edit") or ("title" in args) != (op=="rename"):
                fail("invalid_arguments","编辑需提交 domain，重命名需提交 title")
            if op=="edit" and (not isinstance(args["domain"],dict) or not args["domain"]):
                fail("invalid_arguments","请填写要更正的字段")
            if op=="rename" and (not isinstance(args["title"],str) or not args["title"].strip() or len(args["title"])>240):
                fail("invalid_arguments","主题标题应为 1 到 240 字")
            if op!="edit" and not (isinstance(args.get("reason"),str) and args["reason"].strip()):
                fail("invalid_arguments","请填写处理理由")
            if "reason" in args and (not isinstance(args["reason"],str) or len(args["reason"])>2000):
                fail("invalid_arguments","处理理由须为两千字以内的文本")
        if tool == "state.update" and (not isinstance(args["fields"], dict) or not args["fields"]):
            fail("invalid_arguments", "请填写要更新的业务字段")
        if tool == "state.replace":
            if ("patch" in args) == ("replacement" in args):
                fail("invalid_arguments", "Supply exactly one of patch or replacement")
            if "patch" in args:
                patch = args["patch"]
                if not isinstance(patch, dict) or set(patch) != {"domain"} or not isinstance(patch["domain"], dict) or not patch["domain"]:
                    fail("invalid_arguments", "patch.domain requires at least one material field")
        if "material" in args and not isinstance(args["material"], str):
            fail("invalid_arguments", "material must be a string")
        if "id" in args and not isinstance(args["id"], str):
            fail("invalid_arguments", "id must be a string")
        if "expected_revision" in args and (type(args["expected_revision"]) is not int or args["expected_revision"] < 1):
            fail("invalid_arguments", "expected_revision must identify a submitted version")
        if "output" in args and not isinstance(args["output"], dict):
            fail("invalid_arguments", "output must be an object")
        if tool == "state.task_create":
            if not isinstance(args["kind"], str) or not args["kind"].strip():
                fail("invalid_arguments", "kind must be nonempty text")
            if "input" in args and not isinstance(args["input"], dict):
                fail("invalid_arguments", "input must be an object")
            if "target" in args and not isinstance(args["target"], str):
                fail("invalid_arguments", "target must be text")
            if "priority" in args and args["priority"] not in {
                "P0",
                "P1",
                "P2",
                "P3",
            }:
                fail("invalid_arguments", "priority must be P0, P1, P2 or P3")
        if tool == "state.task_reply":
            if not isinstance(args["result"], str) or not args["result"].strip():
                fail("invalid_arguments", "result must be a stage outcome string")
            if "reason" in args and not isinstance(args["reason"], str):
                fail("invalid_arguments", "reason must be text")
            refs = args.get("evidence_refs")
            if refs is not None and not isinstance(refs, list):
                fail("invalid_arguments", "evidence_refs must be an array")
        if tool == "state.task_set_priority":
            if args["priority"] not in {"P0", "P1", "P2", "P3"}:
                fail("invalid_arguments", "priority must be P0, P1, P2 or P3")
            if "reason" in args and not isinstance(args["reason"], str):
                fail("invalid_arguments", "reason must be text")
        if tool in {"state.task_resume", "state.task_cancel"}:
            if "reason" in args and not isinstance(args["reason"], str):
                fail("invalid_arguments", "reason must be text")
        if tool == "state.task_cancel" and not args["reason"].strip():
            fail("invalid_arguments", "task.cancel requires a nonempty reason")

    async def call(self, tool, args, principal, operation_id=None, *, on_registered=None, task_result=False):
        if self._closing:
            fail("state_not_ready", "State service is closing")
        if not tool.startswith("state."):
            tool = "state." + tool
        if task_result and tool != "state.set_status":
            fail("invalid_arguments", "A task result must submit a material status")
        if (
            tool == "state.propose"
            and not any(s.get("proposal") for s in self.config.states.values())
            and not task_semantics.is_task_material(
                self.config, args.get("material")
            )
        ):
            fail("unknown_tool", "No proposal workflow is configured")
        self._validate_args(tool, args)
        action = tool.split(".")[1]
        if action != "describe":
            policy = self.node_policy(principal.node_id)
            if policy is not None and principal.kind == "instance" and principal.role_id not in policy["roles"]:
                fail("permission_denied", "节点 token 未授予这个执行角色")
            category = (
                "propose"
                if action == "propose"
                else "write"
                if (action in WRITE_TOOLS and action != discussion.ACTION)
                or action in TASK_ACTIONS
                else "read"
            )
            if policy is not None and not policy["materials"].get(args["material"], {}).get(category):
                fail("permission_denied", "节点 token 未授予这项材料权限")
        schema = self.config.states.get(args.get("material"), {})
        if action in ("get","update") and "id" not in args:
            self._guard(principal)
            grant = self._control()["executions"].get(principal.execution_id) if principal.execution_id else None
            bound = (grant or {}).get("task_ref") or {}
            if bound.get("material") != args["material"]:
                fail("invalid_arguments", "请提供记录编号；绑定本材料的任务可省略")
            args = {**args, "id": bound["id"]}
        if action == "append" and isinstance(args.get("entry"),dict):
            entry = dict(args["entry"])
            authored = {k:entry[k] for k in entry if k in schema.get("domain_fields", {}) and k not in CORE_FIELDS}
            if authored:
                domain = entry.get("domain", {})
                if not isinstance(domain,dict) or authored.keys() & domain.keys():
                    fail("invalid_record", "业务字段须只填写一次")
                args = {**args, "entry":{**{k:v for k,v in entry.items() if k not in authored}, "domain":{**domain, **authored}}}
        if action in ("get","query"):
            from .query_views import public_arguments
            args = public_arguments(args, schema)
        if action == "query":
            args = copy.deepcopy(args)
            for alias, canonical in [("filter", "where"), ("order_by", "sort")]:
                if alias in args:
                    if canonical in args and json_value_key(args[alias]) != json_value_key(args[canonical]):
                        fail("invalid_arguments", "Conflicting query aliases")
                    args[canonical] = args.pop(alias)
        if action in WRITE_TOOLS or action in TASK_ACTIONS:
            operation_id = operation_id or new_id("op")
            identity = principal.to_dict()
            intent_hash = digest({"tool":"task.record_result" if task_result else tool, "args":args, "principal":identity})
            previous = self.store.operation(operation_id)
            if previous:
                if previous["command"].get("intent_hash") != intent_hash:
                    fail(
                        "operation_conflict",
                        "Operation ID has another original request",
                    )
                command = previous["command"]
            else:
                acl = self._guard(principal, self.cached_access(tool, args))
                material = args["material"]
                owner = acl.owner(material)
                command = {
                    "kind": "state",
                    "action": "task_result" if task_result else action,
                    "args": copy.deepcopy(args),
                    "principal": identity,
                    "owner": owner,
                    "record_id": new_id("record"),
                    "record_timestamps": 1,
                    "record_actor": 1,
                    "time": utc_now(),
                    "operation_id": operation_id,
                    "common_version": self.common_version,
                    "intent_hash": intent_hash,
                }
                schema = self.config.states.get(material,{})
                if schema.get("kind") == "project_goal" and action == "append":
                    command["record_id"] = "project_goal"
                if schema.get("kind") == "message_board" or boards.task_board(schema, self.config.states):
                    command["board_protocol"] = 1
                if action in TASK_ACTIONS and action != "task_create":
                    if "expected_revision" in args:
                        command["expected_revision"] = command["args"].pop(
                            "expected_revision"
                        )
                    else:
                        command["expected_revision"] = self.store.record_revision(
                            material, args["id"], owner
                        )
                elif action in ("replace", "update") and "expected_revision" in args:
                    # The ordered command already has a revision precondition.
                    # Encode the reader's version there for existing journal readers.
                    command["expected_revision"] = command["args"].pop("expected_revision")
                elif action in ("board","set_status", "replace", "invalidate", "update") or action == "propose" and "id" in args:
                    command["expected_revision"] = self.store.record_revision(material, args["id"], owner)
                entry = args.get("entry") or args.get("replacement") or args.get("patch") or {}
                if action == "update":
                    entry = {"domain":args["fields"]}
                if action=="board" and args.get("operation")=="edit":
                    entry = {"domain": args["domain"]}
                if self._wider_reference(material, owner, entry, args.get("evidence_refs")):
                    return {"status":"rejected","operation_id":operation_id,
                            "error":{"code":"private_reference","message":"Reference exceeds the material visibility scope"}}
                if isinstance(entry, dict) and entry.get("content_ref"):
                    self._content_authorized(entry["content_ref"], acl, destination=owner)
                if (owner == "shared" and (action == "append" or action == "propose" and "id" not in args)
                        and self.config.states.get(material, {}).get("offline_append") and hasattr(self.committer, "sign_append")):
                    command["author_proof"] = self.committer.sign_append(command)
            if previous is None or on_registered is not None:
                # Only registered operations can be submitted. Keep their local tool evidence
                # in the very same transaction, before invoking either committer.
                with self.store.transaction(savepoint=on_registered is not None):
                    if previous is None:
                        self.store.register_operation(operation_id, command)
                    if on_registered is not None:
                        on_registered(self.store)
            if previous and previous["receipt"]:
                return previous["receipt"]
            committer = (
                self.local_committer if command["owner"] != "shared" else self.committer
            )
            return await committer.submit(command, operation_id)
        acl = self._guard(principal, self.cached_access(tool, args))
        if action == "describe":
            return self._describe(args.get("material"), acl)
        if action == "get":
            return self._get_record(args, acl)
        if action == "query":
            from .querying import query
            return await query(self, args, principal)
        if action == "export":
            from .exporting import prepare
            return await prepare(self, principal, args=args)
        fail("unknown_tool", "Unknown state action")

    def _get_record(self, args, acl):
        material = args["material"]
        record = self.store.get_record(material, args["id"], acl.owner(material))
        if not record and self.config.states.get(material, {}).get("offline_append"):
            record = self.store.local_append(material, args["id"])
        if not record:
            fail("not_found_or_not_visible", "Record is absent or not visible")
        try:
            if "board_version" in args:
                if acl.definition(material)["kind"]!="message_board":
                    fail("invalid_arguments","该材料不是留言板")
                record = boards.previous(self,acl,material,record,args["board_version"])
                return {"record":acl.read(material,record,args.get("fields"))}
            response = {"record": acl.read(material, record, args.get("fields"))}
            if record["_revision"] == 0:
                response["sync_status"] = "saved_locally"
            elif args.get("include_revision"):
                try:
                    acl.write(material, "replace", record)
                except ResearchError as exc:
                    if exc.code not in ("permission_denied","not_found_or_not_visible"):
                        raise
                    acl.write(material, "update", record)
                response["revision"] = record["_revision"]
            return response
        except ResearchError as exc:
            if exc.code == "permission_denied":
                fail("not_found_or_not_visible", "Record is absent or not visible")
            raise

    async def submit_control_change(self, command, operation_id=None):
        """Trusted core only. Never registered as an agent tool."""
        if not isinstance(command, dict):
            fail("invalid_control", "Control command must be an object")
        operation_id = operation_id or new_id("control")
        intent_hash = digest(command)
        old = self.store.operation(operation_id)
        if old:
            if old["command"].get("intent_hash") != intent_hash:
                fail("operation_conflict", "Control operation ID has another request")
            if old["receipt"]:
                return old["receipt"]
            envelope = old["command"]
        else:
            envelope = {
                "kind": "control",
                "command": copy.deepcopy(command),
                "owner": "shared",
                "operation_id": operation_id,
                "common_version": self.common_version,
                "intent_hash": intent_hash,
            }
            self.store.register_operation(operation_id, envelope)
        return await self.committer.submit(envelope, operation_id)

    def accepts_command_version(self, command):
        if command.get("common_version") == self.common_version:
            return True
        if command.get("kind") == "control":
            return command.get("command", {}).get("kind") in {"end_execution", "settle"}
        return command.get("kind") == "state" and "author_proof" in command

    def evaluate(self, command, *, itemized=True, token_rows=True, certified=False):
        """Pure validation and effects, rerun against the same confirmed head at each voter."""
        if not self.accepts_command_version(command):
            fail("config_mismatch", "Shared configuration differs")
        if command["kind"] == "control":
            validator = getattr(self, "control_validator", None)
            transition = validator(command["command"], certified=certified) if validator else None
            if command["command"].get("kind") == TRIGGER_PAGE_COMMAND:
                if not validator or not itemized:
                    fail("invalid_control", "Trigger pages belong to the signed member view")
                current = self._control()
                progress, result = sync_trigger_page(self, current, command["command"])
                shared, removed_keys = control_changes(current, itemized=True)
                shared[TRIGGER_PAGE_KEY] = progress
                return {"records": [], "shared": shared, "removed_keys": removed_keys, "result": result}
            if command["command"].get("kind") == "normalize_join_token":
                token = command["command"].get("token_id")
                if not token_rows or not isinstance(token,str) or not token_seats.TOKEN.fullmatch(token):
                    fail("invalid_control","Invalid token usage transition")
                return {"records":[], "shared":{}, "normalize_token":token, "result":{"token_id":token}}
            normalize_token = None
            seat = None
            current, result = apply_control(self, self._control(itemized=itemized), command["command"])
            shared, removed_keys = control_changes(current, itemized)
            control = command["command"]
            if control["kind"] == "network_membership":
                if transition is None:
                    transition = membership_transition(self.store.get_shared("network_view"), control)
                view, added, removed = transition
                if any(has_unfinished_execution(current["executions"], node_id=member) for member in removed):
                    fail("node_busy", "Leaving nodes have unresolved executions")
                if current["project"].get("master_node_id") in removed:
                    fail(
                        "invalid_membership",
                        "Transfer master before its planned departure",
                    )
                joining = control.get("joining", {})
                invitation = joining.get("invitation")
                from cordate.network import join_token
                grant = invitation["body"] if join_token.grant_from(invitation) else {}
                if grant:
                    # The membership validator verified the publisher signature and identity.
                    if added != {grant["node_id"]}:
                        fail("invalid_membership", "Token grant must add its bound member")
                    member = grant["node_id"]
                    endpoint = view["members"][member]["public_key"]
                    token = grant["token_id"]
                    if token_rows:
                        fresh, _, legacy = join_token.check_seat(self.store,grant,member,endpoint)
                        if legacy:
                            normalize_token = token
                        if fresh:
                            seat = (token, member, endpoint)
                    else:
                        if token_seats.count(self.store, token) is not None:
                            fail("invalid_token_usage","Historical usage cannot replace an indexed token")
                        key = join_token.usage_key(grant)
                        shared[key] = join_token.record_identity(self.store.get_shared(key, {}),grant["max_nodes"],member,endpoint)
                # Retain the cap on departure for cached reads. A new, confirmed
                # admission supplies the replacement cap for this identity.
                for member in added:
                    policy_key = "node_policy:" + member
                    if "policy" in grant or self.store.get_shared(policy_key) is not None:
                        shared[policy_key] = grant.get("policy")
                shared["network_view"] = view
            if control["kind"] == "config_update":
                publication = control.get("publication")
                if not isinstance(publication, dict) or not publication.get("sha256"):
                    fail("invalid_config_update", "A verified publication is required")
                shared["config_publication"] = publication
            effects = {"records": [], "shared": shared, "removed_keys": removed_keys, "result": result}
            if seat is not None:
                effects["token_seat"] = seat
            if normalize_token is not None:
                effects["normalize_token"] = normalize_token
            return effects
        if command["kind"] != "state":
            fail("invalid_operation", "Unknown operation kind")
        principal = Principal.from_dict(command["principal"])
        acl = Permissions(self, principal, confirmed=command.get("owner") == "shared")
        role = self.config.characters.get(principal.role_id, {})
        if (
            principal.kind == "instance"
            and not principal.admin
            and (role.get("model_policy") or acl.node_policy is not None)
            and not principal.execution_id
        ):
            fail("execution_required", "This role requires prior execution admission")
        signed_append = "author_proof" in command
        if signed_append:
            self.committer.verify_append(command)
        if principal.execution_id:
            ex = self._control()["executions"].get(principal.execution_id)
            if (
                not ex
                or (ex.get("fenced") and not signed_append)
                or (
                    ex.get("finished") and not signed_append
                    and command["operation_id"] not in ex.get("pending_operations", [])
                )
                or any(
                    ex.get(k) != getattr(principal, k)
                    for k in ("node_id", "role_id", "instance_id")
                )
            ):
                fail("execution_not_active", "Execution grant is not active")
            validate_model_admission(
                self.config, principal.role_id, ex.get("model_admission")
            )
        if self.goal_material and principal.kind == "instance":
            self.require_phase(principal.role_id, ex if principal.execution_id else None)
        action = command["action"]
        args = command["args"]
        if action in TASK_ACTIONS:
            self._validate_args("state." + action, args)
            return task_semantics.evaluate_task_action(
                self, command, acl, principal, itemized=itemized
            )
        if action in {"task_result", "set_status"} and principal.execution_id and ex.get("trigger"):
            event = self._control()["trigger_events"].get(ex["trigger"]["event_id"], {})
            if event.get("source") == {"material":args.get("material"), "id":args.get("id")}:
                discussion.require_answer(event, ex)
        if action == "task_result":
            if not principal.execution_id or principal.kind != "instance" or signed_append:
                fail("execution_required", "A task result requires an admitted execution")
            self._validate_args("state.set_status", args)
            from .task_results import record_result
            return record_result(self, command, acl, ex, itemized=itemized)
        if action not in WRITE_TOOLS:
            fail("unknown_tool", "Unknown state write action")
        self._validate_args("state." + action, args)
        resolved_handoff = None
        if action == "set_status" and principal.execution_id and ex.get("trigger"):
            binding = ex["trigger"]
            control = self._control(itemized=itemized)
            event = control["trigger_events"].get(binding["event_id"], {})
            if event.get("source") == {"material": args.get("material"), "id": args.get("id")}:
                trigger_id = event["trigger_id"]
                if trigger_id in getattr(self.config, "task_result_rules", ()):
                    fail("task_result_required", "此交接的承办人须用 task.reply 提交各自的结论")
                if "result" in self.config.triggers.get(trigger_id, {}):
                    from .task_results import validate_bound_result

                    validate_bound_result(self, control, event, ex, args)
                    resolved_handoff = event["id"]
        if action == discussion.ACTION:
            if signed_append:
                fail("invalid_operation", "讨论消息须经在线确认")
            execution = ex if principal.execution_id else None
            return discussion.evaluate(self, command, acl, itemized, execution=execution)
        if action in ("replace", "update") and "expected_revision" in args:
            fail("invalid_arguments", "Ordered replacements bind the expected revision on the command")
        material = args["material"]
        schema = acl.definition(material)
        owner = acl.owner(material)
        if task_semantics.is_task_material(self.config, material):
            fail(
                "invalid_arguments",
                "任务材料只能通过 task 工具或任务状态命令修改",
            )
        if command.get("owner") != owner:
            fail("invalid_owner", "State operation does not match the material partition")
        board = schema["kind"]=="message_board"
        # Only previously certified, pre-feature history uses the original board semantics.
        legacy_board = (board and certified and "board_protocol" not in command and action != "board"
                        and not boards.epoch(self,material,owner))
        board_append = board and not legacy_board and action=="append"
        if action=="board":
            if not board:
                fail("invalid_arguments","该材料不是留言板")
            acl.specs("write",material,"edit_own" if args["operation"] in ("edit","withdraw") else "manage_topics")
        elif board_append:
            acl.specs("write",material)
        elif action == "propose":
            acl.specs("propose", material)
            if not schema.get("proposal"):
                fail("permission_denied", "This material does not accept proposals")
        else:
            acl.specs("write", material, action)
        if schema["kind"] == "project_goal":
            if action == "append":
                if (command["record_id"] != "project_goal" or self.store.get_record(material, "project_goal")
                        or args["entry"].get("status", schema["initial_status"]) != schema["initial_status"]):
                    fail("conflict", "项目只有一份目标状态，请更新已有记录")
            elif action != "set_status" or args.get("id") != "project_goal":
                fail("invalid_operation", "项目目标记录只能切换阶段")
        records = []
        shared = {}
        result = {"material": material, "record_ids": []}
        payload = (
            args.get("entry")
            if action in ("append", "propose")
            else args.get("patch", args.get("replacement")) if action == "replace" else None
        )
        if action == "update":
            if schema["kind"] != "list" or schema.get("proposal"):
                fail("invalid_operation", "只有明确授权的普通列表支持原记录业务字段更新")
            payload = {"domain": args["fields"]}
        old = None
        if action not in ("append", "propose") or action == "propose" and "id" in args:
            old = self.store.get_record(material, args["id"], owner)
            if not old:
                fail("not_found_or_not_visible", "Record is absent or not visible")
            if action == "replace":
                acl.write(material, action, old, payload)
            if schema["kind"] == "project_goal" and "expected_revision" in args and old["_revision"] != args["expected_revision"]:
                fail("conflict", "目标阶段已更新，请刷新后再切换")
            if old["_revision"] != command.get("expected_revision"):
                fail("conflict", "Record changed since this operation was prepared")
            if old.get("record_state") == "proposal" and action in ("propose", "set_status"):
                if action == "propose" and not acl.own_proposal(old):
                    fail("not_found_or_not_visible", "Only the submitting author may revise this proposal")
                if "expected_revision" in args and args["expected_revision"] != old["proposal_revision"]:
                    fail("conflict", "The submitted proposal has changed")
            elif action == "propose" or old.get("record_state") != "active":
                fail("conflict", "Record has already been invalidated")
        if board and not legacy_board and old and action in ("replace","invalidate"):
            if old.get("board_version"):
                fail("invalid_record","有管理记录的帖子请使用 state.board，以保留主题和版本")
            if old.get("thread_ref") or old.get("reply_to"):
                boards.allow_post(self,acl,material,old,append=False)
        if action not in ("replace","board") and not board_append:
            acl.write(material, action, old, payload)
        if material == messages.MATERIAL and messages.is_local_mailbox(schema):
            messages.check_delivery(self, principal, action, payload)
        if action=="board":
            records, post = boards.change(self,acl,material,old,args,command)
            result.update(record_ids=[post["id"]],board_version=post["board_version"])
        elif action == "update":
            if old.get("record_type") != "item":
                fail("invalid_record", "此记录类型不支持原处更新")
            record = copy.deepcopy(old)
            changes = payload["domain"]
            workflow.validate_update(self.config, material, changes)
            definitions = schema.get("domain_fields", {})
            grants = acl.specs("write", material, "update")
            for field, value in changes.items():
                if not all(path_allowed(("domain", field), g.get("fields")) for g in grants):
                    fail("permission_denied", "更新整个业务字段需要该字段的写权")
                if field not in definitions:
                    fail("invalid_record", "未知的业务字段")
                self._value(value, definitions[field], acl, owner, graph_link=False)
            record["domain"].update(copy.deepcopy(changes))
            self._domain_dependencies(schema, record["domain"])
            requirements = schema.get("status_requirements", {}).get(record.get("status"), {})
            condition = requirements.get("where", {})
            if any(path.split(".")[1] in changes for path in condition):
                acl.check_query_paths(material, condition.keys())
                if not matches(acl.read(material, record), condition):
                    fail("invalid_status", "这些改动不符合当前结果要求的业务条件")
            completion = self.config.project.get("completion", {})
            for rule in (completion, completion.get("receipt", {})):
                if material == rule.get("material") and any(
                    path == "domain" or path.startswith("domain.") and path.split(".", 2)[1] in changes
                    for path in rule.get("where", {})
                ):
                    record["_result_writer"] = self._writer(command)
            records.append((material,owner,record))
            result["record_ids"] = [record["id"]]
        elif action == "propose":
            if not isinstance(payload, dict) or "status" in payload:
                fail("invalid_record", "Proposal status is assigned by the material workflow")
            if old is None and "expected_revision" in args:
                fail("invalid_arguments", "A proposal revision requires an existing ID")
            if old is not None and args.get("expected_revision") != old["proposal_revision"]:
                fail("conflict", "Read the proposal and supply its proposal_revision")
            record = self._entry(material, payload, acl, command, check_board=not legacy_board)
            if old is not None:
                previous = {k: old[k] for k in ("record_type","domain","relation","thread_ref","reply_to","topic_title","content_ref","category") if k in old}
                current = {k: record[k] for k in previous if k in record}
                removed = set(dict(flatten(previous))) - set(dict(flatten(current)))
                grants = acl.specs("propose", material)
                if any(not path_allowed(path, grant.get("fields")) for path in removed for grant in grants):
                    fail("permission_denied", "Revision removes a field outside the proposal grant")
                for key in ("id", "author", "created_at"):
                    record[key] = old[key]
                record["updated_at"] = command["time"]
            record.update(record_state="proposal", status=schema["proposal"]["pending"],
                          proposal_revision=(old or {}).get("_revision", 0) + 1)
            records.append((material, owner, record))
            result["record_ids"] = [record["id"]]
            result["proposal_revision"] = record["proposal_revision"]
        elif action in ("append", "replace"):
            if "patch" in args:
                # Create the usual successor and retain evidence at the old ID.
                # Only whole material fields are assignable, including object-valued fields.
                changes = payload["domain"]
                grants = acl.specs("write", material, action)
                if any(not path_allowed(("domain", key), g.get("fields")) for key in changes for g in grants):
                    fail("permission_denied", "Patch exceeds a writable material field")
                visible = acl.read(material, old)
                payload = {k: old[k] for k in ("record_type", "domain", "relation", "thread_ref",
                                               "reply_to", "topic_title", "category", "content_ref") if k in old}
                retained = {k:v for k,v in payload.items() if k != "domain"}
                if (any(visible.get(k) != v for k, v in retained.items()) or
                        any(visible.get("domain", {}).get(k) != v for k, v in old["domain"].items() if k not in changes)):
                    fail("permission_denied", "Only visible fields can be copied to a successor")
                payload["domain"] = {**old["domain"], **changes}
            payload = workflow.ticket_entry(self, material, payload)
            record = self._entry(material, payload, acl, command, check_board=not legacy_board)
            if schema["kind"] in {"folder", "other"}:
                from ..shared_folder import validate_entry
                validate_entry(self.store, material, owner, record, old)
            if action == "replace":
                previous = copy.deepcopy(old)
                previous["record_state"] = "void"
                previous["replaced_by"] = {"material": material, "id": record["id"]}
                if args.get("reason"):
                    previous["invalidation_reason"] = args["reason"]
                record["replaces"] = {"material": material, "id": old["id"]}
                records.append((material, owner, previous))
            records.append((material, owner, record))
            result["record_ids"] = [record["id"]]
            if old:
                result["replaced_id"] = old["id"]
        elif action == "set_status":
            if resolved_handoff:
                acl.read(material, old)
            workflow.validate_outcome(self.config, material, old, args["status"])
            output = None
            if "output" in args:
                if workflow.ticket_material(self.config) != material:
                    fail("invalid_arguments", "只有 workflow 工单可以提交结构化输出")
                bound = (
                    self._control()["executions"].get(principal.execution_id)
                    if principal.execution_id
                    else None
                )
                if not bound or bound.get("task_ref") != {
                    "material": material,
                    "id": old["id"],
                }:
                    fail("invalid_arguments", "只有绑定到该工单的执行可以提交结构化输出")
                if args["status"] in workflow.RESERVED_STATUSES:
                    fail("invalid_arguments", "保留状态不能提交结构化输出")
            if (
                workflow.ticket_material(self.config) == material
                and args["status"] not in workflow.RESERVED_STATUSES
            ):
                output = workflow.validate_output(
                    self,
                    material,
                    old,
                    args.get("output"),
                    acl,
                    owner,
                    supplied="output" in args,
                )
            self._status(schema, old, args, acl, material)
            record = copy.deepcopy(old)
            if old.get("record_state") == "proposal":
                proposal_flow = schema.get("proposal", {})
                if (old["status"] != proposal_flow.get("pending") or
                        args["status"] not in [schema.get("initial_status"), *proposal_flow.get("returned", [])]):
                    fail("invalid_transition", "Only a pending proposal can be reviewed")
                execution = self._control()["executions"].get(principal.execution_id, {}) if principal.execution_id else {}
                event = self._control()["trigger_events"].get((execution.get("trigger") or {}).get("event_id"), {})
                expected = args.get("expected_revision")
                if event.get("source") == {"material": material, "id": old["id"]}:
                    expected = event["source_revision"]
                if expected != old["proposal_revision"]:
                    fail("conflict", "Review the current proposal revision before deciding")
                if args["status"] == schema["initial_status"]:
                    entry = {k: old[k] for k in ("record_type", "domain", "relation", "thread_ref", "reply_to", "topic_title", "content_ref", "category") if k in old}
                    self._entry(material, entry, acl, command, check_board=not legacy_board)
                    record["record_state"] = "active"
            elif schema.get("proposal") and args["status"] in [schema["proposal"]["pending"], *schema["proposal"]["returned"]]:
                fail("invalid_transition", "A formal record cannot re-enter the proposal workflow")
            if schema["kind"] == "project_goal":
                policy = self.config.project.get("completion", {})
                if args["status"] == "complete" and policy.get("goal") == material:
                    if principal.kind == "instance" and principal.role_id not in policy["writer_roles"]:
                        fail("permission_denied", "本角色不能确认项目完成")
                    goal_completion.require_evidence(self, acl, policy, args.get("evidence_refs", []))
                previous_roles = schema["phase_roles"].get(old["status"], ())
                next_roles = schema["phase_roles"].get(args["status"], ())
                for role_id in set(previous_roles) - set(next_roles):
                    record.setdefault("_phase_stops", {})[role_id] = command["operation_id"]
            record["status"] = args["status"]
            record["_status_writer"] = self._writer(command)
            record.pop("_result_writer", None)
            record.pop("status_note", None)
            note = {
                k: copy.deepcopy(args[k])
                for k in ("reason", "evidence_refs")
                if k in args
            }
            for ref in args.get("evidence_refs", []):
                self._reference(ref, acl, owner)
            if note:
                record["status_note"] = {**note, "author": self._author(principal)}
            if output is not None:
                record.setdefault("domain", {})
                record["domain"]["output"] = copy.deepcopy(output)
            records.append((material, owner, record))
            result["record_ids"] = [record["id"]]
        elif action == "invalidate":
            record = copy.deepcopy(old)
            record["record_state"] = "void"
            if args.get("reason"):
                record["invalidation_reason"] = args["reason"]
            for ref in args.get("evidence_refs", []):
                self._reference(ref, acl, owner)
            if args.get("evidence_refs"):
                record["invalidation_evidence_refs"] = copy.deepcopy(
                    args["evidence_refs"]
                )
            records.append((material, owner, record))
            result["record_ids"] = [record["id"]]
        completion = self.config.project.get("completion", {})
        if completion.get("goal") and action in ("append", "set_status", "replace", "update"):
            goal_completion.close_with_result(self, acl, completion, material, records, command)
        if self.config.raw.get("workflow"):
            # Conclusions and watcher conditions open their next tickets in this
            # same transaction, so the dispatch occurrences are registered below.
            acl._pending_records = {(name, record["id"]): record for name, _, record in records}
            try:
                tickets = workflow.follow_up_tickets(self, command, acl, records)
            finally:
                acl._pending_records = {}
            if tickets:
                records.extend(tickets)
                result["workflow_tickets"] = [ticket["id"] for _, _, ticket in tickets]
        if command.get("record_timestamps") == 1:
            for _, _, changed in records:
                changed["updated_at"] = command["time"]
                if command.get("record_actor") == 1:
                    changed["updated_by"] = self._author(principal)
        if self.config.raw.get("triggers"):
            discussions = []
            trigger_snapshot = self._control(itemized=itemized)
            trigger_control = record_events(self, trigger_snapshot, records, discussions)
            if resolved_handoff:
                trigger_control = trigger_snapshot
                trigger_control["trigger_events"][resolved_handoff]["resolution"] = {
                    "status": args["status"], "revision": old["_revision"] + 1,
                }
            if discussions:
                result["discussions"] = discussions
            if trigger_control is not None:
                shared, removed = control_changes(trigger_control, itemized)
                return {"records": records, "shared": shared, "removed_keys": removed, "result": result}
        return {"records": records, "shared": shared, "result": result}

    def apply_effects(self, effects):
        if "normalize_token" in effects:
            token_seats.normalize(self.store,effects["normalize_token"])
        if "token_seat" in effects:
            token_seats.consume(self.store,*effects["token_seat"])
        for material, owner, record in effects["records"]:
            self.store.put_record(material, owner, record)
        for key in effects.get("removed_keys", ()):
            self.store.delete_shared(key)
        self.store.put_shared_batch(effects["shared"])

    @staticmethod
    def _author(principal):
        # Public provenance is derived from the authenticated identity, never
        # from model-supplied domain fields. It carries no additional authority.
        return {
            "kind": principal.kind,
            "id": principal.actor_id,
            "role_id": principal.role_id,
            "node_id": principal.node_id,
        }

    @staticmethod
    def _writer(command):
        p = command["principal"]
        return {
            **{
                k: p.get(k)
                for k in ("role_id", "node_id", "instance_id", "kind", "subject_id")
            },
            "operation_id": command["operation_id"],
        }

    def _base(self, command, record_type, schema):
        p = Principal.from_dict(command["principal"])
        record = {
            "id": command["record_id"],
            "record_type": record_type,
            "record_state": "active",
            "author": self._author(p),
            "created_at": command["time"],
            "_status_writer": self._writer(command),
        }
        if "initial_status" in schema:
            record["status"] = schema["initial_status"]
        return record

    def _entry(self, material, entry, acl, command, *, check_board=True):
        schema = acl.definition(material)
        owner = acl.owner(material)
        if not isinstance(entry, dict) or set(entry) - {
            "record_type",
            "domain",
            "status",
            "relation",
            "thread_ref",
            "reply_to",
            "topic_title",
            "content_ref",
            "category",
        }:
            fail("invalid_record", "Entry contains unsupported or protected metadata. Put material-specific fields inside entry.domain (or replacement.domain).")
        if "topic_title" in entry:
            title = entry["topic_title"]
            if (schema.get("kind") != "message_board" or entry.get("thread_ref") or entry.get("reply_to")
                    or not isinstance(title, str) or not title.strip() or len(title) > 240):
                fail("invalid_record", "主题标题应为 1 到 240 字，仅用于主题首帖")
        expected = {
            "graph": ("node", "edge"),
            "list": ("item",),
            "folder": ("file", "item"),
            "other": ("file", "item"),
            "message_board": ("message",),
            "board": ("message",),
            "text": ("document",),
            "document": ("document",),
            "files": ("file",),
            "file": ("file",),
        }
        record_type = entry.get(
            "record_type", expected.get(schema.get("kind"), ("item",))[0]
        )
        allowed_types = schema.get(
            "record_types", expected.get(schema.get("kind"), ("item",))
        )
        if record_type not in allowed_types:
            fail("invalid_record", "Record type does not match material kind")
        domain = entry.get("domain", {})
        self._domain(schema, domain, acl, owner)
        prepared_domain = workflow.prepare_subject_input(self, material, domain)
        if prepared_domain is not domain:
            entry = {**entry, "domain": prepared_domain}
            domain = prepared_domain
        pins = workflow.validate_entry(self, material, entry, acl, owner)
        derived_domain = workflow.finalize_subject_input(
            self, material, domain, acl, owner
        )
        if derived_domain is not domain:
            entry = {**entry, "domain": derived_domain}
            domain = derived_domain
        if "status" in entry:
            if entry["status"] != schema.get("initial_status"):
                allowed = schema.get("creation_statuses", [])
                if entry["status"] not in allowed:
                    fail(
                        "invalid_status",
                        "Only configured initial statuses may be created",
                    )
        record = self._base(command, record_type, schema)
        record.update(copy.deepcopy(entry))
        if command.get("board_protocol") == 1 and boards.task_board(schema, self.config.states):
            # A new assignment with no explicit topic grants no posting rights, even if its evidence cites posts.
            record["_board_assignment"] = True
        record.setdefault("domain", {})
        if workflow.ticket_material(self.config) == material:
            if pins:
                record["domain"]["pins"] = copy.deepcopy(pins)
            else:
                record["domain"].pop("pins", None)
        if record_type == "edge":
            relation = record.get("relation")
            if (
                not isinstance(relation, dict)
                or set(relation) != {"from", "to", "type"}
                or not isinstance(relation["type"], str)
            ):
                fail("invalid_relation", "Edge requires from, to and type")
            for endpoint in ("from", "to"):
                target = self._reference(relation[endpoint], acl, owner)
                if target.get("record_state") == "proposal":
                    fail("invalid_reference", "Graph endpoints must be formal records")
        elif "relation" in record:
            fail("invalid_relation", "Only edges may have relation metadata")
        if check_board and schema["kind"] == "message_board":
            root = boards.allow_post(self, acl, material, entry, append=command["action"] == "append")
            if root and command.get("board_protocol") == 1:
                record["thread_ref"] = root
            if schema.get("topic_workflow") and root:
                if root["material"] != material or "status" in entry:
                    fail("invalid_record", "请回复本材料中的主题，科研状态由首帖记录")
                record.pop("status", None)
            boards.validate_thread_references(self, acl, material, record, root or {"material": material, "id": record["id"]})
        else:
            for field in ("thread_ref", "reply_to"):
                if field in record:
                    self._reference(record[field], acl, owner)
        if "content_ref" in record:
            self._content_authorized(record["content_ref"], acl, destination=owner)
        if record_type == "file" and "content_ref" not in record:
            fail("invalid_content", "File record requires controlled content_ref")
        return record

    def _domain(self, schema, domain, acl, owner):
        if not isinstance(domain, dict):
            fail("invalid_record", "domain must be an object")
        fields = schema.get("domain_fields", {})
        if set(domain) - set(fields):
            fail("invalid_record", "Unknown domain field")
        for key, definition in fields.items():
            if key not in domain:
                if definition.get("required"):
                    fail("invalid_record", "A required domain field is missing")
                continue
            self._value(domain[key], definition, acl, owner, graph_link=key in schema.get("graph_links", {}))

        self._domain_dependencies(schema, domain)

    @staticmethod
    def _domain_dependencies(schema, domain):
        for field in domain:
            if any(key not in domain for key in schema["domain_fields"][field].get("requires", ())):
                fail("invalid_record", "缺少与业务字段一同提交的必要信息")

    def _value(self, value, definition, acl, owner, *, graph_link=False):
        if isinstance(definition, str):
            definition = {"type": definition}
        typ = definition.get("type")
        valid = True
        if typ == "string":
            valid = isinstance(value, str)
        elif typ == "integer":
            valid = isinstance(value, int) and not isinstance(value, bool)
        elif typ == "number":
            valid = type(value) is int or (type(value) is float and math.isfinite(value))
        elif typ == "boolean":
            valid = isinstance(value, bool)
        elif typ == "array":
            valid = isinstance(value, list)
            if valid:
                if len(value) < definition.get("minItems", 0):
                    fail("invalid_record", "Domain array is shorter than minItems")
                if "maxItems" in definition and len(value) > definition["maxItems"]:
                    fail("invalid_record", "Domain array exceeds maxItems")
                if definition.get("uniqueItems") and len(set(map(json_value_key, value))) != len(value):
                    fail("invalid_record", "Domain array items must be distinct")
                item_definition = {"type": definition.get("items", "string")}
                if "reference_where" in definition:
                    item_definition["reference_where"] = definition["reference_where"]
                for item in value:
                    self._value(item, item_definition, acl, owner, graph_link=graph_link)
        elif typ == "object":
            valid = isinstance(value, dict)
        elif typ == "record_ref":
            record = self._reference(value, acl, owner)
            if graph_link and record.get("record_state") == "proposal":
                fail("invalid_reference", "Graph links must cite formal records")
            # This runs inside ordered mutation evaluation at every voter. It is
            # an explicit write precondition, never a blanket ban on historical
            # references and never an automatic cascade of scientific conclusions.
            conditions = definition.get("reference_where", {})
            if conditions:
                visible = acl.read(value["material"], record)
                absent = object()

                def matches_reference(branch):
                    for key, expected in branch.items():
                        actual = value["material"] if key == "material" else get_path(visible, key, absent)
                        if actual is absent:
                            return False
                        options = expected if isinstance(expected, list) else [expected]
                        if not any(json_value_key(actual) == json_value_key(option) for option in options):
                            return False
                    return True

                if not any(matches_reference(branch) for branch in conditions.get("any_of", [conditions])):
                    fail("invalid_reference", "Reference does not satisfy the declared field conditions")
        else:
            fail("invalid_schema", "Unknown domain type")
        if not valid:
            fail("invalid_record", "Domain field has the wrong type")
        if "enum" in definition:
            key = json_value_key(value)
            if not any(key == json_value_key(choice) for choice in definition["enum"]):
                fail("invalid_record", "Domain value is outside enum")
        if typ in ("integer", "number"):
            if "minimum" in definition and value < definition["minimum"]:
                fail("invalid_record", "Domain number is below minimum")
            if "maximum" in definition and value > definition["maximum"]:
                fail("invalid_record", "Domain number is above maximum")
        if typ == "string":
            if len(value) < definition.get("minLength", 0):
                fail("invalid_record", "Domain text is shorter than minLength")
            if "maxLength" in definition and len(value) > definition["maxLength"]:
                fail("invalid_record", "Domain text exceeds maxLength")
        canonical_json(value)

    def _wider_reference(self, material, owner, entry, evidence):
        """Do not send even a reference to a narrower partition into a shared command log."""
        if owner != "shared" and not owner.startswith("node:"):
            return False
        refs = list(evidence) if isinstance(evidence, list) else []
        if isinstance(entry, dict):
            refs.extend(entry.get(key) for key in ("thread_ref", "reply_to"))
            relation = entry.get("relation")
            if isinstance(relation, dict):
                refs.extend(relation.get(key) for key in ("from", "to"))
            domain = entry.get("domain")
            if isinstance(domain, dict):
                fields = self.config.states.get(material, {}).get("domain_fields", {})
                for name, field in fields.items():
                    value = domain.get(name)
                    if field.get("type") == "record_ref":
                        refs.append(value)
                    elif field.get("items") == "record_ref" and isinstance(value, list):
                        refs.extend(value)
        for ref in refs:
            if isinstance(ref, dict) and isinstance(ref.get("material"), str):
                scope = self.config.states.get(ref["material"], {}).get("scope", "shared")
                if scope == "instance_private" or (scope == "node_private" and owner == "shared"):
                    return True
        return False

    def _reference(self, ref, acl, source_owner, read=True):
        if (
            not isinstance(ref, dict)
            or set(ref) != {"material", "id"}
            or not all(isinstance(v, str) for v in ref.values())
        ):
            fail("invalid_reference", "Expected a material/id reference")
        owner = acl.owner(ref["material"])
        if source_owner == "shared" and owner != "shared":
            fail(
                "private_reference",
                "Shared state cannot reference private state",
            )
        if source_owner.startswith("node:") and owner not in ("shared", source_owner):
            fail("private_reference", "Node-private state cannot reference an instance-private record")
        record = self.store.get_record(ref["material"], ref["id"], owner)
        pending = False
        if record is None:
            # A ticket opened by this submission may cite a record it creates.
            # That framework-owned link does not need a separate read grant on
            # a record the same command is still committing.
            record = getattr(acl, "_pending_records", {}).get((ref["material"], ref["id"]))
            pending = record is not None
        if not record:
            fail("invalid_reference", "Reference is absent or inaccessible")
        if read and not pending:
            try:
                acl.read(ref["material"], record)
            except ResearchError:
                fail("invalid_reference", "Reference is absent or inaccessible")
        return record

    def _status(self, schema, record, args, acl, material):
        status = args["status"]
        if schema.get("topic_workflow") and (record.get("thread_ref") or record.get("reply_to") or record.get("board_removed")):
            fail("invalid_transition", "请在有效主题首帖上更新科研状态")
        if status not in schema.get("status_values", []):
            fail("invalid_status", "Unknown material status")
        if "expected_status" in args and args["expected_status"] != record.get(
            "status"
        ):
            fail("conflict", "Expected status does not match")
        if uses_status_transitions(schema) and not transition_allowed(
            schema.get("status_transitions", []), record.get("status"), status
        ):
            fail("invalid_transition", "Material does not permit this transition")
        acl.write(
            material,
            "set_status",
            record,
            {"status": status},
            (record.get("status"), status),
        )
        self._status_evidence(schema, status, args, acl, material, record["id"], record=record)

    def _status_evidence(self, schema, status, args, acl, material, record_id, *, record=None):
        required = schema.get("status_requirements", {}).get(status, {})
        if "where" in required:
            target = record if record is not None else self.store.get_record(material, record_id, acl.owner(material))
            if target is None:
                fail("invalid_status", "找不到业务条件对应的记录")
            visible = acl.read(material, target)
            acl.check_query_paths(material, required["where"].keys())
            if not matches(visible, required["where"]):
                fail("invalid_status", "当前业务字段不符合该结果所需条件")
        if required.get("reason") and not args.get("reason"):
            fail("invalid_status", "Status requires an explanation")
        if required.get("evidence_refs") and not args.get("evidence_refs"):
            fail("invalid_status", "Status requires evidence")
        subject = {"material": material, "id": record_id}
        if schema.get("topic_workflow") and required.get("evidence_refs"):
            for ref in args.get("evidence_refs", []):
                reply = self._reference(ref, acl, acl.owner(material))
                if (ref["material"] == material and ref != subject and not reply.get("board_removed")
                        and boards.canonical(self, acl, material, ref, visible_links=True) == subject):
                    break
            else:
                fail("invalid_reference", "请引用本主题中的有效依据回复")
        if "evidence_where" in required:
            for ref in args.get("evidence_refs", []):
                try:
                    self._value(ref, {"type": "record_ref", "reference_where": required["evidence_where"]}, acl, acl.owner(material))
                    if field := required.get("evidence_subject"):
                        evidence = acl.read(ref["material"], self._reference(ref, acl, acl.owner(material)))
                        if evidence.get("domain", {}).get(field) != subject:
                            continue
                except ResearchError as exc:
                    if exc.code != "invalid_reference":
                        raise
                else:
                    break
            else:
                fail("invalid_reference", "此状态需要引用已保存的指定成果")


    def _material_actions(self, material, schema, acl):
        if task_semantics.is_task_material(self.config, material):
            # Task lifecycle and framework-owned fields are written only through
            # task tools/commands; state.* exposes read-only inspection here.
            actions = []
            for action in ("get", "query", "export"):
                try:
                    s = acl.specs("read", material)
                    if action == "export" and not all(
                        x.get("allow_export", False) for x in s
                    ):
                        continue
                    actions.append(action)
                except ResearchError:
                    pass
            return actions, None
        actions = []
        for action in (
            "get",
            "query",
            "export",
            "append",
            "propose",
            "set_status",
            "update",
            "replace",
            "invalidate",
        ):
            if action == "update" and (schema["kind"] != "list" or schema.get("proposal")):
                continue
            try:
                if action in ("get", "query", "export"):
                    s = acl.specs("read", material)
                    if action == "export" and not all(
                        x.get("allow_export", False) for x in s
                    ):
                        continue
                elif action == "propose":
                    if not schema.get("proposal"):
                        continue
                    acl.specs("propose", material)
                else:
                    acl.specs("write", material, action)
                actions.append(action)
            except ResearchError:
                pass
        if schema["kind"] == "project_goal":
            actions = [a for a in actions if a in {"get", "query", "export", "set_status"}]
        board_rights = boards.capabilities(acl,material) if schema["kind"]=="message_board" else None
        if board_rights:
            if "append" not in actions and (board_rights["start_topic"] or board_rights["reply_scope"]):
                actions.append("append")
            if board_rights["edit_own"] or board_rights["manage_topics"]:
                actions.append("board")
        return actions, board_rights

    def _describe(self, material, acl):
        if material is None:
            descriptions = []
            for name in self.config.states:
                try:
                    descriptions.append(self._describe(name, acl))
                except ResearchError:
                    continue
            return {"materials": descriptions}
        schema = acl.definition(material)
        selected = acl.principal.selected_materials
        if selected is not None and not any(
            item.get("material") == material for item in selected
        ):
            fail(
                "not_found_or_not_visible",
                "Material is outside the selected reading scope",
            )
        try:
            specs = acl.specs("read", material)
        except ResearchError:
            if not schema.get("disclose_submission_schema", False):
                if not schema.get("proposal"):
                    raise
                specs = acl.specs("propose", material)
            else:
                try:
                    specs = acl.specs("write", material)
                except ResearchError:
                    specs = acl.specs("propose", material)
        selection = []
        if selected is not None:
            chosen = [item for item in selected if item.get("material") == material]
            if chosen and all("fields" in item for item in chosen):
                selection = [{"fields": sorted({field for item in chosen for field in item["fields"]})}]
        specs = specs + selection

        def field_definitions(grants):
            result = {
                k: copy.deepcopy(v) for k, v in schema.get("domain_fields", {}).items()
                if all(path_allowed("domain." + k, grant.get("fields")) for grant in grants)
            }

            for definition in result.values():
                if "requires" in definition:
                    definition["requires"] = [k for k in definition["requires"] if k in result]
            return result

        actions, board_rights = self._material_actions(material, schema, acl)
        fields = field_definitions(specs)
        submission = {}
        for category, disclose in (("write", schema.get("disclose_submission_schema")),
                                   ("propose", schema.get("proposal"))):
            if disclose:
                try:
                    grants = acl.specs(category, material)
                except ResearchError:
                    continue
                submission[category] = field_definitions(grants + selection)
        return {
            "material": material,
            "kind": schema.get("kind"),
            "name": schema.get("name") or material,
            "scope": schema.get("scope", "shared"),
            "show_in_web": schema.get("show_in_web", True),
            "allowed_actions": actions,
            **({"board_permissions":board_rights} if board_rights else {}),
            **({"topic_workflow": True} if schema.get("topic_workflow") else {}),
            **({"project_goal": {"id": "project_goal", "phase_roles": {**schema["phase_roles"], "complete": []},
                                  "status_transitions": copy.deepcopy(schema["status_transitions"])}}
               if schema["kind"] == "project_goal" and all(path_allowed("status", spec.get("fields")) for spec in specs)
               else {}),
            **({"proposal": copy.deepcopy(schema["proposal"])} if schema.get("proposal") else {}),
            "domain_fields": fields,
            **({"submission_domain_fields": submission} if submission else {}),
            "field_order": list(fields),
            **({"graph_links": {key: direction for key, direction in schema["graph_links"].items()
                                if key in fields}} if "graph_links" in schema else {}),
            **({"record_types": list(schema["record_types"])} if "record_types" in schema else {}),
            "status_values": (
                schema.get("status_values", [])
                if all(path_allowed("status", spec.get("fields")) for spec in specs)
                else []
            ),
            "body_update": schema.get("body_update", "immutable"),
        }

    def _read_authority(self, principal, material, *, cached=False, snapshot=False):
        acl = self._guard(principal, cached)
        acl.specs("read", material)
        control = self._control()
        execution = control["executions"].get(principal.execution_id, {}) if principal.execution_id else {}
        trigger = execution.get("trigger") or {}
        event = control["trigger_events"].get(trigger.get("event_id"), {}) if trigger else {}
        if snapshot:
            acl.bind_read_snapshot(execution, event)
        stamp = digest({"principal": principal.to_dict(), "version": self.common_version,
                        "config_version": self.config.version, "layers": acl.layers,
                        "node_policy": acl.node_policy, **boards.epoch(self,material,acl.owner(material)), "task_ref": execution.get("task_ref"),
                        "trigger": trigger, "source_state": event.get("source_state")})
        return acl, stamp

    def _query(self, args, acl, work):
        material = args["material"]
        acl.specs("read", material)
        if args.get("view","records") != "records":
            from .query_views import page
            return page(self, args, acl, work)
        owner = acl.owner(material)
        limit = args.get("limit", 100)
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 1000
        ):
            fail("invalid_query", "limit must be between 1 and 1000")
        auth = digest(
            {
                "principal": acl.principal.to_dict(),
                "common_version": self.common_version,
                **boards.epoch(self,material,owner),
            }
        )
        signature = digest(
            {k: v for k, v in args.items() if k not in ("cursor", "limit")}
        )
        first_page, pending = [], []
        with self.store.transaction():
            if args.get("cursor"):
                saved = self.store.get_local("query_cursors", args["cursor"])
                if not saved or saved.get("building") or self.store.cursor_clock.expired(saved):
                    fail(
                        "cursor_expired",
                        "Query snapshot has expired; issue a new query",
                    )
                if (
                    saved["auth"] != auth
                    or saved["signature"] != signature
                    or saved["owner"] != owner
                ):
                    fail(
                        "invalid_cursor",
                        "Cursor is not valid for this query and authorization",
                    )
                snapshot = saved["snapshot"]
                offset = saved["offset"]
                count = saved["count"]
                lease = {key:saved[key] for key in ("expires", "issued", "clock", "deadline") if key in saved}
            else:
                where = args.get("where", {})
                if not isinstance(where, dict):
                    fail("invalid_query", "filter must be an object")
                acl.check_query_paths(material, where.keys())
                from .querying import RecordFilter
                selection = RecordFilter(where)
                sort = args.get("sort", [{"field": "id", "direction": "asc"}])
                if isinstance(sort, str):
                    sort = [{"field": sort, "direction": "asc"}]
                if (
                    not isinstance(sort, list)
                    or not 1 <= len(sort) <= 4
                    or any(
                        not isinstance(x, dict)
                        or set(x) - {"field", "direction"}
                        or not isinstance(x.get("field"), str)
                        for x in sort
                    )
                ):
                    fail(
                        "invalid_query",
                        "sort supports one to four field/direction objects",
                    )
                if "sort" in args:
                    acl.check_query_paths(material, [s["field"] for s in sort])
                    reference_paths = [
                        "relation",
                        "thread_ref",
                        "reply_to",
                        "replaces",
                        "replaced_by",
                    ]
                    for name, definition in (
                        self.config.states[material].get("domain_fields", {}).items()
                    ):
                        if (
                            definition.get("type") == "record_ref"
                            or definition.get("type") == "array"
                            and definition.get("items") == "record_ref"
                        ):
                            reference_paths.append("domain." + name)
                    if any(
                        s["field"] == path or s["field"].startswith(path + ".") or path.startswith(s["field"] + ".")
                        for s in sort
                        for path in reference_paths
                    ):
                        fail(
                            "invalid_query",
                            "Sorting reference identities is not supported; use a readable scalar field",
                        )
                if "thread_ref" in args:
                    acl.check_query_paths(material, ["thread_ref"])
                    self._reference(args["thread_ref"], acl, owner)
                if "relation" in args:
                    acl.check_query_paths(material, ["relation"])
                snapshot = new_id("query")
                count = 0
                offset = 0
                lease = self.store.cursor_clock.lease(self._query_ttl)
                def collect(record, projected=None, *, body=None):
                    nonlocal count
                    if count < limit:
                        first_page.append(projected if projected is not None else acl.read(material, record, args.get("fields")))
                        if record.get("_revision") == 0:
                            pending.append(count)
                    else:
                        work.pin(snapshot, count, material, owner, record, {
                            "auth":auth, "signature":signature, "owner":owner, "snapshot":snapshot,
                            "offset":limit, "count":0, **lease, "building":True}, body=body)
                    count += 1

                relation_records = []
                include_local = self.config.states[material].get("offline_append", False)
                definitions = self.config.states[material].get("domain_fields", {})
                numeric_fields = set()
                for spec in sort:
                    parts = spec["field"].split(".",2)
                    if len(parts) >= 2 and parts[0] == "domain":
                        kind = definitions.get(parts[1], {}).get("type")
                        if (len(parts) == 2 and kind in {"number","integer"}) or (len(parts) == 3 and kind == "object"):
                            numeric_fields.add(spec["field"])
                for record, body in self.store.iter_records(material, owner, sort, include_local=include_local,
                                                            record_ids=selection.record_ids,
                                                            numeric_fields=numeric_fields, with_body=True):
                    work.check()
                    if record.get("record_state") == "proposal":
                        if not selection.include_proposals:
                            continue
                    elif (
                        not args.get("include_void", False)
                        and record.get("record_state") != "active"
                    ):
                        continue
                    try:
                        fields = args.get("fields")
                        readable = acl.read(material, record, None if where else fields)
                        if not selection.matches(readable):
                            continue
                        projected = acl.read(material, record, fields) if where and fields is not None else readable
                    except ResearchError:
                        continue
                    if (
                        "thread_ref" in args
                        and record.get("thread_ref") != args["thread_ref"]
                    ):
                        continue
                    if args.get("relation"):
                        if len(relation_records) >= 10000:
                            fail(
                                "query_too_broad",
                                "Graph query exceeds 10000 candidate records; narrow its filter",
                            )
                        relation_records.append({k:record[k] for k in ("id", "relation", "_revision") if k in record})
                        continue
                    collect(record,projected,body=body)
                if args.get("relation"):
                    for selected in self._relation(relation_records,args["relation"],acl,material):
                        record = (self.store.local_append(material, selected["id"]) if selected["_revision"] == 0
                                  else self.store.get_record(material, selected["id"], owner))
                        work.check()
                        collect(record)
                work.flush()
            if args.get("cursor"):
                items = []
                for index, record in enumerate(self.store.iter_query_page(snapshot, offset, limit)):
                    work.check()
                    items.append(acl.read(material, record, args.get("fields")))
                    if record.get("_revision") == 0:
                        pending.append(index)
            else:
                items = first_page
            result = {"items": items, "next_cursor": None}
            if pending:
                result["locally_saved_indices"] = pending
            if offset + limit < count:
                cursor = "cursor_" + digest([snapshot, offset + limit])[:32]
                work.next_cursor = (
                    cursor,
                    {
                        "auth": auth,
                        "signature": signature,
                        "owner": owner,
                        "snapshot": snapshot,
                        "offset": offset + limit,
                        "count": count,
                        **lease,
                    },
                )
                result["next_cursor"] = cursor
            return result

    def _relation(self, records, relation, acl, material):
        if not isinstance(relation, dict) or set(relation) - {
            "anchor",
            "direction",
            "types",
            "depth",
        }:
            fail("invalid_query", "Invalid relation query")
        depth = relation.get("depth", 1)
        if not isinstance(depth, int) or not 1 <= depth <= 4:
            fail("invalid_query", "Graph traversal depth must be between 1 and 4")
        anchor = relation.get("anchor")
        self._reference(anchor, acl, acl.owner(material))
        direction = relation.get("direction", "both")
        if direction not in ("in", "out", "both"):
            fail("invalid_query", "Invalid graph direction")
        visible = {canonical_json(anchor)}
        found = set()
        for _ in range(depth):
            next_set = set()
            for record in records:
                edge = record.get("relation")
                if (
                    not edge
                    or relation.get("types")
                    and edge["type"] not in relation["types"]
                ):
                    continue
                if (
                    direction in ("out", "both")
                    and canonical_json(edge["from"]) in visible
                ) or (
                    direction in ("in", "both")
                    and canonical_json(edge["to"]) in visible
                ):
                    try:
                        self._reference(edge["from"], acl, acl.owner(material))
                        self._reference(edge["to"], acl, acl.owner(material))
                    except ResearchError:
                        continue
                    found.add(record["id"])
                    next_set.update(
                        (canonical_json(edge["from"]), canonical_json(edge["to"]))
                    )
            visible |= next_set
        return [
            r
            for r in records
            if r["id"] in found
            or canonical_json({"material": material, "id": r["id"]}) in visible
        ]

    def _render_export(self, args, acl, stream=None, *, stopped=None):
        if args.get("format", "json") != "json":
            fail("invalid_export", "Supported export format is json")
        material = args["material"]
        specs = acl.specs("read", material)
        if not all(s.get("allow_export", False) for s in specs):
            fail("permission_denied", "Export is not granted")
        selection = args.get("selection")
        if selection is not None and (
            not isinstance(selection, list)
            or any(not isinstance(x, str) for x in selection)
        ):
            fail("invalid_export", "selection must be record IDs")
        hasher = hashlib.sha256()
        size = 0
        count = 0

        def emit(data):
            nonlocal size
            if stopped is not None and stopped.is_set():
                fail("export_cancelled", "Export was cancelled")
            if stream is not None:
                stream.write(data)
            hasher.update(data)
            size += len(data)

        emit(b'{"items":[')
        owner = acl.owner(material)
        records = (self.store.iter_records(material, owner) if selection is None
                   else self.store.iter_selected_records(material, owner, selection))
        for record in records:
            if stopped is not None and stopped.is_set():
                fail("export_cancelled", "Export was cancelled")
            if record.get("record_state") == "proposal" and selection is None:
                continue
            try:
                value = acl.read(material, record, args.get("fields"), export=True)
            except ResearchError:
                continue
            if count:
                emit(b",")
            emit(canonical_json(value).encode())
            count += 1
        emit(b'],"material":' + canonical_json(material).encode() + b"}")
        content = {"sha256": hasher.hexdigest(), "size": size, "mime_type": "application/json"}
        return {"content_ref": content, "record_count": count, "format": "json"}

    def _restore_export(self, args, acl, sha):
        path = self.store.ensure_content_staging() / new_id("export")
        try:
            with path.open("xb") as stream:
                result = self._render_export(args, acl, stream)
            if result["content_ref"]["sha256"] != sha:
                fail("export_expired", "Material changed; export again")
            path.replace(self.store.content_dir / sha)
        finally:
            path.unlink(missing_ok=True)

    def _register_export(self, args, principal, sha):
        self.store.grant_content_access(sha, {"kind": principal.kind, "id": principal.actor_id})
        self.store.put_local("exports", sha + ":" + digest(principal.to_dict()), {
            "principal": principal.to_dict(), "material": args["material"],
            "selection": args.get("selection"), "fields": args.get("fields"),
            "auth_version": self.common_version,
        })

    async def resolve_export_async(self, sha, principal):
        from .exporting import prepare
        return await prepare(self, principal, expected_sha=sha)

    def import_content(
        self, data, mime_type="application/octet-stream", principal=None
    ):
        """Trusted uploader; a model cannot supply an arbitrary filesystem path."""
        if not isinstance(data, bytes):
            fail("invalid_content", "Content must be bytes")
        return self.import_content_stream(io.BytesIO(data), mime_type, principal)

    def import_content_stream(
        self, stream, mime_type="application/octet-stream", principal=None
    ):
        """Trusted binary stream import with bounded memory, including large CLI files."""
        with self._import_activity():
            return self._import_content_stream(stream, mime_type, principal)

    def _import_content_stream(self, stream, mime_type, principal):
        path = self.store.ensure_content_staging() / new_id("upload")
        hasher = hashlib.sha256()
        size = 0
        try:
            with path.open("wb") as target:
                while True:
                    if self._closing:
                        fail("state_not_ready", "State service is closing")
                    chunk = stream.read(256 * 1024)
                    if self._closing:
                        fail("state_not_ready", "State service is closing")
                    if not chunk:
                        break
                    if not isinstance(chunk, bytes):
                        fail("invalid_content", "Upload stream must return bytes")
                    target.write(chunk)
                    hasher.update(chunk)
                    size += len(chunk)
            sha = hasher.hexdigest()
            path.replace(self.store.content_dir / sha)
        except BaseException:
            if path.exists():
                path.unlink()
            raise
        actor = (
            {"kind": principal.kind, "id": principal.actor_id}
            if principal
            else {"kind": "system", "id": "@uploader"}
        )
        self.store.grant_content_access(sha, actor)
        return {"sha256": sha, "size": size, "mime_type": mime_type}

    def _content_authorized(self, ref, acl, *, destination="shared"):
        self._content_exists(ref)
        actor = {"kind": acl.principal.kind, "id": acl.principal.actor_id}
        if (acl.principal.admin and acl.node_policy is None) or self.store.has_content_access(ref["sha256"], actor):
            return
        owners = ["shared"]
        if destination != "shared" and acl.principal.kind=="instance" and acl.principal.node_id==self.config.node_id:
            owners.append("node:"+self.config.node_id)
            if not destination.startswith("node:"):
                owners.append(destination)
        marks = ",".join("?" for _ in owners)
        for row in self.store.db.execute(
            f"SELECT material,body,revision FROM records WHERE owner IN ({marks}) AND json_extract(body,'$.content_ref.sha256')=?",
            (*owners,ref["sha256"]),
        ):
            record = json.loads(row["body"])
            record["_revision"] = row["revision"]
            try:
                visible = acl.read(row["material"], record)
                if visible.get("content_ref", {}).get("sha256") == ref["sha256"]:
                    return
            except ResearchError:
                pass
        fail(
            "content_not_authorized",
            "Content reference is not owned or currently readable by this caller",
        )

    _content_identity = staticmethod(content_identity)

    def _content_exists(self, ref, *, check=None):
        return self._content_verifier.verify(*self._content_identity(ref), check=check)

    def resolve_content(self, material, record_id, principal):
        """Trusted HTTP/file response helper; never return this path as a tool result."""
        acl = self._guard(principal)
        record = self.store.get_record(material, record_id, acl.owner(material))
        if not record:
            fail("not_found_or_not_visible", "Record is absent or not visible")
        visible = acl.read(material, record)
        if "content_ref" not in visible:
            fail("not_found_or_not_visible", "Content is absent or not visible")
        return self._content_exists(visible["content_ref"]), visible["content_ref"].get(
            "mime_type", "application/octet-stream"
        )

    def read_content(self, material, record_id, principal):
        path, mime = self.resolve_content(material, record_id, principal)
        return path.read_bytes(), mime

    def resolve_export(self, sha, principal):
        acl = self._guard(principal)
        meta = self.store.get_local("exports", sha + ":" + digest(principal.to_dict()))
        if (
            not meta
            or digest(meta["principal"]) != digest(principal.to_dict())
            or meta["auth_version"] != self.common_version
        ):
            fail("not_found_or_not_visible", "Export is absent or no longer authorized")
        with self.store.transaction():
            ref = self._render_export(meta, acl)["content_ref"]
            if ref["sha256"] != sha:
                fail("export_expired", "Material changed; export again")
            try:
                return self._content_exists(ref)
            except ResearchError as exc:
                if exc.code != "content_not_ready":
                    raise
                self._restore_export(meta, acl, sha)
                return self.store.content_dir / sha

    def read_export(self, sha, principal):
        return self.resolve_export(sha, principal).read_bytes()
