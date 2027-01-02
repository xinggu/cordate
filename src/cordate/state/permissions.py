"""Read and write permissions, always intersected with trusted instance scope."""

from __future__ import annotations
import copy
from cordate.errors import ResearchError
from cordate.config.loader import BOARD_ACTIONS, FILE_MATERIAL_KINDS, expanded_actions, uses_status_transitions, writable_statuses
from cordate.util import get_path
from . import messages


def fail(code, message):
    raise ResearchError(code, message)


def path_allowed(path, allowed):
    if allowed is None:
        return True
    parts = tuple(path.split(".")) if isinstance(path, str) else path
    for field in allowed:
        prefix = tuple(field.split("."))
        if parts[:len(prefix)] == prefix:
            return True
    return False


def flatten(value, prefix=()):
    if isinstance(value, dict) and value:
        for k, v in value.items():
            yield from flatten(v, prefix + (k,))
    else:
        yield prefix, value


def project_fields(record, field_sets):
    """Projection uses leaves; a permitted child never reveals its parent siblings."""
    result = {}
    for parts, value in flatten(record):
        if not parts or any(part.startswith("_") for part in parts):
            continue
        if not all(path_allowed(parts, fields) for fields in field_sets):
            continue
        cursor = result
        for p in parts[:-1]:
            cursor = cursor.setdefault(p, {})
        cursor[parts[-1]] = copy.deepcopy(value)
    return result


def matches(record, where):
    """Evaluate existing state rules, including rules in certified journal entries."""
    if not isinstance(where, dict):
        fail("invalid_query", "where must be an object")
    for path, wanted in where.items():
        value = get_path(record, path)
        if isinstance(wanted, dict):
            for op, rhs in wanted.items():
                if op not in ("eq", "ne", "in", "contains", "lt", "lte", "gt", "gte"):
                    fail("invalid_query", "Unsupported query operator")
                try:
                    ok = {
                        "eq": lambda: value == rhs,
                        "ne": lambda: value != rhs,
                        "in": lambda: value in rhs,
                        "contains": lambda: rhs in value,
                        "lt": lambda: value < rhs,
                        "lte": lambda: value <= rhs,
                        "gt": lambda: value > rhs,
                        "gte": lambda: value >= rhs,
                    }[op]()
                except (TypeError, ValueError):
                    ok = False
                if not ok:
                    return False
        elif value != wanted:
            return False
    return True


class Permissions:
    def __init__(self, service, principal, *, confirmed=False):
        self.service, self.principal = service, principal
        self._snapshot_execution = None
        # Records this very submission creates, for references checked before commit.
        self._pending_records = {}
        if principal.project_id != service.config.project_id:
            fail("wrong_project", "Identity belongs to another project")
        self.node_policy = service.node_policy(principal.node_id, confirmed=confirmed)
        if self.node_policy is not None and principal.kind == "instance" and principal.role_id not in self.node_policy["roles"]:
            fail("permission_denied", "节点 token 未授予这个执行角色")
        self.character = service.config.characters.get(principal.role_id, {})
        control = service._control()
        master = control.get("project", {}).get(
            "master_node_id", service.config.project.get("master_node_id")
        )
        if (
            self.character.get("placement") == "master_only"
            and principal.node_id != master
        ):
            fail("role_placement", "This role is restricted to the current master node")
        self.layers = [self.character.get("permissions", {})] + [
            x for x in principal.permission_layers if x is not None
        ]
        if principal.kind != "instance" and principal.permission_layers:
            # Authenticated non-agent ingresses supply their explicit baseline.
            self.layers = list(principal.permission_layers)

    def bind_read_snapshot(self, execution, trigger_event):
        """Reuse authority read from the same pinned SQLite view as the records."""
        self._snapshot_execution = (execution, trigger_event)

    def definition(self, material):
        schema = self.service.config.states.get(material)
        if schema is None:
            fail("not_found_or_not_visible", "Material is absent or not visible")
        self.owner(material)
        return schema

    def owner(self, material):
        schema = self.service.config.states.get(material, {})
        scope = schema.get("scope", "shared")
        p = self.principal
        if p.kind == "local_file_operator":
            if (p.admin and p.node_id == self.service.config.node_id
                    and scope == "node_private" and schema.get("kind") in FILE_MATERIAL_KINDS):
                return "node:" + p.node_id
            fail("not_found_or_not_visible", "Material is absent or not visible")
        if scope == "node_private":
            if (p.kind != "instance" or p.admin or not p.instance_id or p.node_id != self.service.config.node_id
                    or not self.character):
                fail("not_found_or_not_visible", "Material is absent or not visible")
            return "node:" + p.node_id
        if scope == "instance_private":
            if (
                not self.principal.instance_id
                or self.principal.instance_id == "shared"
                or self.principal.instance_id.startswith("node:")
                or material not in self.character.get("private_states", [])
            ):
                fail("not_found_or_not_visible", "Material is absent or not visible")
            return self.principal.instance_id
        return "shared"

    def specs(self, category, material, action=None):
        if category not in {"read", "write", "propose"}:
            fail("invalid_permission", "Unknown material permission")
        schema = self.definition(material)
        if category == "propose" and not schema.get("proposal"):
            fail("invalid_permission", "Material has no proposal workflow")
        if self.node_policy is not None and not self.node_policy["materials"].get(material, {}).get(category):
            fail("permission_denied", "节点 token 未授予这项材料权限")
        if self.principal.admin:
            return [
                {
                    "records": "all",
                    "actions": ["append", "set_status", "replace", "invalidate"],
                    "allow_export": True,
                }
            ]
        specs = []
        for layer in self.layers:
            spec = layer.get(category, {}).get(material)
            if not isinstance(spec, dict):
                fail("permission_denied", "This material capability is not granted")
            actions = spec.get("actions", ())
            if action and action not in (expanded_actions(actions) if action in BOARD_ACTIONS else actions):
                fail("permission_denied", "This action is not granted")
            specs.append(spec)
        if not specs:
            fail("permission_denied", "No material grant")
        return specs

    def own(self, record):
        author = record.get("author", {})
        return (
            author.get("kind") == self.principal.kind
            and author.get("id") == self.principal.actor_id
        )

    def own_proposal(self, record):
        author = record.get("author", {})
        return (self.own(record) and author.get("node_id") == self.principal.node_id
                and (self.principal.kind != "instance" or author.get("role_id") == self.principal.role_id))

    def _bound_record_allowed(self, material, record, execution):
        """Whether this execution's trusted task_ref is the given record."""
        return bool(
            self.principal.kind == "instance"
            and isinstance(execution, dict)
            and not execution.get("finished")
            and all(
                execution.get(key) == getattr(self.principal, key)
                for key in ("node_id", "role_id", "instance_id")
            )
            and execution.get("task_ref")
            == {"material": material, "id": record.get("id")}
        )

    def record_allowed(self, material, record, specs, *, writing=False):
        schema = self.definition(material)
        if record.get("record_type")=="board_internal":
            return False
        if (material == messages.MATERIAL and messages.is_local_mailbox(schema)
                and not messages.visible_to(self.principal, record)):
            return False
        if not writing and self._snapshot_execution is not None:
            execution, trigger_event = self._snapshot_execution
        else:
            execution = (self.service._control()["executions"].get(self.principal.execution_id)
                         if self.principal.execution_id is not None else None)
            trigger_event = None
        proposal = record.get("record_state") == "proposal"
        if proposal and not self.principal.admin and not self.own_proposal(record):
            if (execution or {}).get("task_ref") != {"material": material, "id": record.get("id")}:
                if (execution or {}).get("trigger"):
                    return False
                try:
                    reviewers = self.specs("write", material, "set_status")
                except ResearchError:
                    return False
                if any(s.get("records", "all") != "all" for s in reviewers):
                    return False
        if execution and execution.get("trigger") and not self.principal.admin:
            source = execution.get("task_ref") or {}
            if material == source.get("material") and record.get("id") != source.get(
                "id"
            ):
                if trigger_event is None:
                    trigger_event = self.service._control()["trigger_events"].get(
                        execution["trigger"]["event_id"], {}
                    )
                if writing or proposal or trigger_event.get("source_state") != "proposal":
                    return False
        for spec in specs:
            scope = spec.get("records", "all")
            if scope == "all":
                continue
            if scope == "own_authored":
                if not self.own(record):
                    return False
            elif scope == "bound_record":
                # The task comes from the trusted, shared execution admission,
                # never from a tool argument, model output or local role name.
                if not self._bound_record_allowed(material, record, execution):
                    return False
            elif scope == "own_or_bound":
                # Creators can read their own authored tasks (and any task bound
                # to the current execution); assignees reach only a bound task.
                if not (
                    self.own(record)
                    or self._bound_record_allowed(material, record, execution)
                ):
                    return False
            elif scope == "subject":
                if not self._subject_allowed(material, record, execution, writing=writing):
                    return False
            else:
                fail("invalid_permission", "Unknown record scope")
        return True

    def _subject_allowed(self, material, record, execution, *, writing):
        """`records: subject` reaches only the record this execution's ticket is about.

        The ticket comes from the trusted execution admission, exactly like
        `bound_record`; a role can never widen it to other records of the
        material. A concluded ticket no longer authorizes rewriting its target.
        """
        from . import workflow

        if (
            self.principal.kind != "instance"
            or not execution
            or execution.get("finished")
            or any(
                execution.get(key) != getattr(self.principal, key)
                for key in ("node_id", "role_id", "instance_id")
            )
        ):
            return False
        task_ref = execution.get("task_ref") or {}
        if not isinstance(task_ref.get("material"), str) or not isinstance(task_ref.get("id"), str):
            return False
        task = self.service.store.get_record(task_ref["material"], task_ref["id"])
        subject = workflow.subject_ref(task)
        if subject is None or subject["material"] != material or record.get("id") != subject["id"]:
            return False
        return not writing or task.get("status") == "pending"

    def selections(self, material, record):
        selected = self.principal.selected_materials
        if selected is None:
            return None
        matching = [
            s
            for s in selected
            if s.get("material") == material and s.get("id") == record["id"]
        ]
        if not matching:
            fail("not_found_or_not_visible", "Record is absent or not visible")
        if any("fields" not in s for s in matching):
            return None
        return list({f for s in matching for f in s["fields"]})

    def read(self, material, record, fields=None, export=False):
        specs = self.specs("read", material)
        if not self.record_allowed(material, record, specs):
            fail("not_found_or_not_visible", "Record is absent or not visible")
        if export and not all(s.get("allow_export", False) for s in specs):
            fail("permission_denied", "Export is not granted")
        field_sets = [s.get("fields") for s in specs]
        field_sets.append(self.selections(material, record))
        if fields is not None:
            if not isinstance(fields, list) or any(
                not isinstance(f, str) for f in fields
            ):
                fail("invalid_fields", "fields must be a list of paths")
            for field in fields:
                if not all(
                    path_allowed(field, fs)
                    or (fs is not None and any(f.startswith(field + ".") for f in fs))
                    for fs in field_sets
                ):
                    fail(
                        "permission_denied",
                        "Requested field is outside the current scope",
                    )
            field_sets.append(fields)
        projected = project_fields(record, field_sets)
        # Reference fields do not grant the target's existence or identity.
        for field in (
            "thread_ref",
            "reply_to",
            "replaces",
            "replaced_by",
        ):
            if field in projected and not self.reference_visible(record.get(field)):
                projected.pop(field)
        for original, visible, key in (
            (record, projected, "invalidation_evidence_refs"),
            (record.get("status_note", {}), projected.get("status_note", {}), "evidence_refs"),
        ):
            if isinstance(visible, dict) and key in visible:
                visible[key] = [ref for ref in original[key] if self.reference_visible(ref)]
        relation = projected.get("relation")
        if relation:
            original = record.get("relation", {})
            for endpoint in ("from", "to"):
                if endpoint in relation and not self.reference_visible(
                    original.get(endpoint)
                ):
                    relation.pop(endpoint)
        domain = projected.get("domain", {})
        for name, definition in (
            self.definition(material).get("domain_fields", {}).items()
        ):
            if name not in domain:
                continue
            if definition.get("type") == "record_ref" and not self.reference_visible(
                record.get("domain", {}).get(name)
            ):
                domain.pop(name)
            elif (
                definition.get("type") == "array"
                and definition.get("items") == "record_ref"
            ):
                domain[name] = [
                    ref for ref in domain[name] if self.reference_visible(ref)
                ]
        return projected

    def reference_visible(self, ref, *, target=None):
        if not isinstance(ref, dict) or set(ref) != {"material", "id"}:
            return False
        try:
            owner = self.owner(ref["material"])
            specs = self.specs("read", ref["material"])
            if target is None:
                target = self.service.store.get_record(ref["material"], ref["id"], owner)
            if not target or not self.record_allowed(ref["material"], target, specs):
                return False
            fields = [s.get("fields") for s in specs] + [
                self.selections(ref["material"], target)
            ]
            return all(path_allowed("id", fs) for fs in fields)
        except ResearchError:
            return False

    def check_query_paths(self, material, paths):
        specs = self.specs("read", material)
        for path in paths:
            if (
                not isinstance(path, str)
                or path.startswith("_")
                or not all(path_allowed(path, s.get("fields")) for s in specs)
            ):
                fail("permission_denied", "A query field is outside the readable scope")
            selections = self.principal.selected_materials
            if selections is not None:
                relevant = [s for s in selections if s.get("material") == material]
                if not relevant or any(
                    not path_allowed(path, s.get("fields")) for s in relevant
                ):
                    fail(
                        "permission_denied", "A query field is outside selected fields"
                    )

    def write(self, material, action, record=None, payload=None, transition=None):
        specs = self.specs("propose", material) if action == "propose" else self.specs("write", material, action)
        if action == "propose" and record is None and any(s.get("records") == "bound_record" for s in specs):
            fail("permission_denied", "Bound proposal permission cannot create a new record")
        if record is not None and not self.record_allowed(material, record, specs, writing=True):
            fail("not_found_or_not_visible", "Record is absent or not visible")
        if payload is not None:
            for path, _ in flatten(payload):
                if not all(path_allowed(path, s.get("fields")) for s in specs):
                    fail(
                        "permission_denied",
                        "A submitted field is outside the writable scope",
                    )
        if transition is not None:
            before, after = transition
            schema = self.definition(material)
            for spec in specs:
                if not grant_allows_status(spec, schema, before, after):
                    fail("permission_denied", "此角色无权写入该状态")
        return specs


def grant_allows_status(grant, schema, before, after):
    if "transitions" in grant and uses_status_transitions(schema):
        return transition_allowed(grant["transitions"], before, after)
    allowed = writable_statuses(grant)
    return allowed is None or after in allowed


def transition_allowed(transitions, before, after):
    return any(
        before
        in (t.get("from") if isinstance(t.get("from"), list) else [t.get("from")])
        and after == t.get("to")
        for t in transitions
    )
