"""Public task records, scoped artifacts, and atomic work transitions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import re

from .errors import ResearchError
from .models import Principal
from .util import canonical_json, digest, new_id


TASKS = "@external_tasks"
PARTICIPATIONS = "@external_task_participations"
SUBMISSIONS = "@external_task_submissions"
VERSIONS = "@external_task_versions"
REVIEWS = "@external_task_reviews"
ARTIFACTS = "@external_task_artifacts"

REPORT_SECONDS = 180
CLAIM_SECONDS = 30 * 60
REVISION_SECONDS = 72 * 60 * 60
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
MAX_FILES = 32
MAX_TEXT = 100_000
MEDIA_TYPE = re.compile(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+")
SUBMISSION_STATES = {
    "in_review", "changes_requested", "accepted", "rejected", "revision_expired",
}


class ExternalMutationRejected(ResearchError):
    """A rejected mutation with a receipt that must outlive the HTTP error."""


def _invalid(message):
    raise ResearchError("invalid_arguments", message)


def _conflict(message):
    raise ResearchError("conflict", message)


def _not_found():
    raise ResearchError("not_found_or_not_visible", "The record is absent or unavailable")


def _object(value, required=(), optional=()):
    if not isinstance(value, dict) or set(value) - set((*required, *optional)) or set(required) - value.keys():
        _invalid("The request contains missing or unsupported fields")
    return value


def _text(value, field, limit=MAX_TEXT):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        _invalid(f"{field} must be a nonempty string of at most {limit} characters")
    return value


def _version(value, field):
    if type(value) is not int or value < 1:
        _invalid(f"{field} must be a positive integer")
    return value


def _array(value, field, *, empty=True):
    if not isinstance(value, list) or len(value) > MAX_FILES or not (empty or value):
        _invalid(f"{field} must be an array with at most {MAX_FILES} entries")
    return value


def _path(value):
    value = _text(value, "Path", 512)
    if any(part in {"", ".", ".."} for part in value.split("/")) or re.search(r"[\\:\x00-\x1f\x7f]", value):
        _invalid("File paths must be relative and may not contain traversal, colons or control characters")
    return value


def _media_type(value):
    if not isinstance(value, str) or len(value) > 200 or not MEDIA_TYPE.fullmatch(value):
        _invalid("A valid media type is required")
    return value.lower()


def _is_json(media_type):
    return media_type == "application/json" or media_type.endswith("+json")


def _json_validator(schema):
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError
    from referencing import Registry

    if not isinstance(schema, dict):
        _invalid("A file's JSON Schema must be an object")
    pending = [schema]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key in ("$ref", "$dynamicRef"):
                if key in value and (not isinstance(value[key], str) or not value[key].startswith("#")):
                    _invalid("JSON Schema references must refer to the same document")
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        _invalid("The file schema must be valid Draft 2020-12 JSON Schema")
    return Draft202012Validator(schema, registry=Registry())


def _json_constant(value):
    raise ValueError(f"Non-finite JSON number: {value}")


def _json_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON object keys")
    return result


def _now():
    return datetime.now(timezone.utc)


class ExternalTasks:
    """Operate the project owner's public desk in the existing native SQLite store."""

    def __init__(self, state):
        self.state = state
        self.store = state.store
        self.project_id = state.config.project_id
        self.owner = "node:" + state.config.node_id

    def _actor(self, actor_id, *, operator=False):
        return {
            "kind": "operator" if operator else "external_contributor",
            "id": _text(actor_id, "Actor identity", 256),
            "node_id": self.state.config.node_id,
        }

    def _create(self, material, prefix, domain, actor, now, *, status=None, record_state="active",
                content_ref=None, record_id=None):
        record = {
            "id": record_id or new_id(prefix),
            "record_type": "item",
            "record_state": record_state,
            "author": actor,
            "created_at": now.isoformat(),
            "domain": domain,
        }
        if status is not None:
            record["status"] = status
        if content_ref is not None:
            record["content_ref"] = content_ref
        self.store.put_record(material, self.owner, record)
        return record

    def _get(self, material, record_id):
        record = self.store.get_record(material, _text(record_id, "Record ID", 160), self.owner)
        if record is None:
            _not_found()
        return record

    def _records(self, material, *, task_id=None, actor_id=None, statuses=None,
                 after="", visibility=None, mode=None):
        sql = "SELECT body FROM records WHERE material=? AND owner=? AND id>?"
        args = [material, self.owner, after]
        if task_id is not None:
            sql += " AND json_extract(body,'$.domain.task_id')=?"
            args.append(task_id)
        if actor_id is not None:
            sql += " AND json_extract(body,'$.author.id')=?"
            args.append(actor_id)
        if statuses is not None:
            sql += " AND json_extract(body,'$.status') IN (SELECT value FROM json_each(?))"
            args.append(canonical_json(statuses))
        if visibility is not None:
            sql += " AND json_extract(body,'$.domain.visibility')=?"
            args.append(visibility)
        if mode is not None:
            sql += " AND json_extract(body,'$.domain.participation_mode')=?"
            args.append(mode)
        for row in self.store.db.execute(sql + " ORDER BY id", args):
            yield json.loads(row[0])

    def _mutate(self, action, actor, request_id, payload, apply):
        key = _text(request_id, "Idempotency-Key", 256)
        if re.search(r"[\x00-\x1f\x7f]", key):
            _invalid("Idempotency-Key may not contain control characters")
        operation_id = "external_task_" + digest([self.owner, self.project_id, actor, key])
        try:
            fingerprint = digest([action, payload])
        except (TypeError, ValueError, RecursionError, UnicodeError):
            _invalid("Request data must be finite UTF-8 JSON")
        command = {"kind": "external_task", "owner": self.owner, "intent_hash": fingerprint}
        with self.store.transaction():
            try:
                previous = self.store.register_operation(operation_id, command)
            except ResearchError as exc:
                if exc.code != "operation_conflict":
                    raise
                raise ResearchError("idempotency_conflict", "Idempotency-Key was used for another request") from None
            if previous is None:
                try:
                    with self.store.transaction(savepoint=True):
                        result = apply(_now())
                except ResearchError as exc:
                    previous = {"status": "rejected", "error": exc.to_dict(), "operation_id": operation_id}
                else:
                    previous = {"status": "committed", "result": result, "operation_id": operation_id}
                self.store.save_receipt(operation_id, previous)
        if previous["status"] == "rejected":
            error = previous["error"]
            raise ExternalMutationRejected(error["code"], error["message"], error.get("details"))
        return previous["result"]

    def _visible_task(self, task_id, actor_id=None, operator=False):
        task = self._get(TASKS, task_id)
        if task["domain"]["visibility"] != "public" and not (actor_id or operator):
            _not_found()
        return task

    def _task_available(self, task, now):
        return task["status"] == "open" and (
            task["domain"]["participation_mode"] == "parallel" or self._current_exclusive(task, now) is None
        )

    def _task_counts(self, tasks, now):
        task_ids = [task["id"] for task in tasks]
        if not task_ids:
            return {}, {}
        base = """SELECT json_extract(body,'$.domain.task_id'), count(*)
                  FROM records WHERE material=? AND owner=?
                  AND json_extract(body,'$.domain.task_id') IN (SELECT value FROM json_each(?))
                  AND json_extract(body,'$.status')=?"""
        reports = dict(self.store.db.execute(
            base + " AND json_extract(body,'$.domain.expires_at')>? GROUP BY 1",
            (PARTICIPATIONS, self.owner, canonical_json(task_ids), "active", now.isoformat()),
        ))
        reviews = dict(self.store.db.execute(
            base + " GROUP BY 1", (SUBMISSIONS, self.owner, canonical_json(task_ids), "in_review"),
        ))
        return reports, reviews

    def _task_view(self, task, now, counts=None, available=None):
        domain = task["domain"]
        if available is None:
            available = self._task_available(task, now)
        reports, reviews = counts if counts is not None else self._task_counts([task], now)
        meta = {
            "id": task["id"], "project_id": self.project_id,
            "task_revision": domain["task_revision"], "status": task["status"],
            "visibility": domain["visibility"], "participation_mode": domain["participation_mode"],
            "available": available, "published_at": task["created_at"],
            "active_reports": reports.get(task["id"], 0) if domain["participation_mode"] == "parallel" else 0,
            "pending_reviews": reviews.get(task["id"], 0),
        }
        window = self._revision_window(task)
        if window is not None:
            meta["revision_window_seconds"] = window
        for key in ("supersedes_task_id", "closed_at", "close_reason", "accepted_submission_id"):
            if key in domain:
                meta[key] = domain[key]
        return {
            "content": domain["content"], "instructions": domain["instructions"],
            "output_format": domain["output_format"], "meta": meta,
        }

    def list_tasks(self, actor_id=None, operator=False, params=None):
        unpaginated = params is None
        params = _object({} if unpaginated else params, optional=("status", "visibility", "participation_mode",
                                                                "available", "limit", "cursor"))
        limit = params.get("limit", 50)
        if isinstance(limit, str) and limit.isascii() and limit.isdigit() and len(limit) <= 3:
            limit = int(limit)
        if type(limit) is not int or not 1 <= limit <= 100:
            _invalid("limit must be between 1 and 100")
        available = params.get("available")
        if available in ("true", "false"):
            available = available == "true"
        if available is not None and type(available) is not bool:
            _invalid("available must be a boolean")
        cursor = params.get("cursor", "")
        if not isinstance(cursor, str) or len(cursor) > 160:
            _invalid("Invalid task cursor")
        for field, allowed in (
            ("status", ("open", "closed")), ("visibility", ("public", "restricted")),
            ("participation_mode", ("parallel", "exclusive")),
        ):
            if field in params and params[field] not in allowed:
                _invalid(f"Invalid {field}")
        visibility = params.get("visibility")
        if not (actor_id or operator):
            if visibility == "restricted":
                return {"items": [], "next_cursor": None}
            visibility = "public"
        with self.store.transaction(immediate=False):
            now = _now()
            selected = []
            statuses = [params["status"]] if "status" in params else None
            for task in self._records(TASKS, after=cursor, visibility=visibility, statuses=statuses,
                                      mode=params.get("participation_mode")):
                task_available = self._task_available(task, now)
                if available is not None and task_available != available:
                    continue
                selected.append((task, task_available))
                if not unpaginated and len(selected) > limit:
                    break
            page = selected if unpaginated else selected[:limit]
            counts = self._task_counts([task for task, _ in page], now)
            result = [self._task_view(task, now, counts, is_available) for task, is_available in page]
        if unpaginated:
            return result
        return {
            "items": result,
            "next_cursor": result[-1]["meta"]["id"] if len(selected) > limit else None,
        }

    def get_task(self, task_id, actor_id=None, operator=False):
        with self.store.transaction(immediate=False):
            return self._task_view(self._visible_task(task_id, actor_id, operator), _now())

    def publish_task(self, data, *, request_id, actor_id="operator"):
        actor = self._actor(actor_id, operator=True)
        return self._mutate("publish", actor, request_id, data, lambda now: self._publish(data, actor, now))

    def _publish(self, data, actor, now):
        _object(data, ("content", "instructions", "output_format", "meta"))
        content = _object(data["content"], ("description",), ("inputs",))
        _text(content["description"], "Task description")
        _text(data["instructions"], "Execution instructions")
        meta = _object(data["meta"], ("visibility",),
                       ("participation_mode", "supersedes_task_id", "revision_window_seconds"))
        if meta["visibility"] not in ("public", "restricted"):
            _invalid("visibility must be public or restricted")
        mode = meta.get("participation_mode", "parallel")
        if mode not in ("parallel", "exclusive"):
            _invalid("participation_mode must be parallel or exclusive")
        output_format = _object(data["output_format"], ("files",))
        paths = set()
        files = _array(output_format["files"], "Output files", empty=False)
        formats = []
        for file in files:
            _object(file, ("path", "media_type", "required"), ("schema",))
            path = _path(file["path"])
            media = _media_type(file["media_type"])
            if path in paths or type(file["required"]) is not bool:
                _invalid("Output paths must be unique and required must be a boolean")
            paths.add(path)
            if "schema" in file:
                if not _is_json(media):
                    _invalid("A JSON Schema is only supported for JSON output files")
                _json_validator(file["schema"])
            formats.append({**file, "path": path, "media_type": media})
        task_domain = {
            "content": content, "instructions": data["instructions"], "output_format": {"files": formats},
            "visibility": meta["visibility"], "participation_mode": mode, "task_revision": new_id("tr"),
        }
        if "revision_window_seconds" in meta:
            window = meta["revision_window_seconds"]
            if type(window) is not int or not 1 <= window <= 30 * 24 * 60 * 60:
                _invalid("revision_window_seconds must be between 1 second and 30 days")
            task_domain["revision_window_seconds"] = window
        if "supersedes_task_id" in meta:
            old = self._get(TASKS, meta["supersedes_task_id"])
            if meta["visibility"] == "public" and old["domain"]["visibility"] != "public":
                _invalid("A public task cannot reference a restricted predecessor")
            task_domain["supersedes_task_id"] = old["id"]
        inputs = []
        input_names = set()
        for entry in _array(content.get("inputs", []), "Input files"):
            _object(entry, ("name", "artifact_id"))
            name = _path(entry["name"])
            if name in input_names:
                _invalid("Input names must be unique")
            input_names.add(name)
            artifact = self._get(ARTIFACTS, entry["artifact_id"])
            if artifact["domain"]["kind"] != "input" or artifact["author"] != actor:
                _not_found()
            self.state._content_exists(artifact["content_ref"])
            inputs.append(artifact)
        task = self._create(TASKS, "task", task_domain, actor, now, status="open")
        for artifact in inputs:
            task_ids = artifact["domain"].setdefault("input_task_ids", [])
            if task["id"] not in task_ids:
                task_ids.append(task["id"])
                self.store.put_record(ARTIFACTS, self.owner, artifact)
        return self._task_view(task, now)

    def _require_open(self, task, task_revision=None):
        if task["status"] != "open":
            raise ResearchError("task_closed", "The task is closed")
        self._require_task_revision(task, task_revision)

    @staticmethod
    def _require_task_revision(task, task_revision):
        if task_revision is not None and task_revision != task["domain"]["task_revision"]:
            raise ResearchError("stale_version", "The task revision has changed")

    def _current_exclusive(self, task, now):
        holder = task["domain"].get("participation_id")
        if holder is None:
            return None
        participation = self.store.get_record(PARTICIPATIONS, holder, self.owner)
        if participation is None:
            return None
        if self._participation_active(participation, now):
            return participation
        if participation["status"] == "submitted":
            submission = self._get(SUBMISSIONS, participation["domain"]["submission_id"])
            if self._submission_status(submission, now) in {"in_review", "changes_requested"}:
                return participation
        return None

    @staticmethod
    def _participation_active(participation, now):
        return participation["status"] == "active" and participation["domain"]["expires_at"] > now.isoformat()

    @staticmethod
    def _participation_view(record):
        return {"participation_id": record["id"], **record["domain"], "status": record["status"]}

    def participate(self, task_id, actor_id, data, *, request_id):
        actor = self._actor(actor_id)
        return self._mutate("participate", actor, request_id, [task_id, data],
                            lambda now: self._participate(task_id, actor, data, now))

    def _participate(self, task_id, actor, data, now):
        _object(data, ("task_revision",))
        revision = _text(data["task_revision"], "task_revision", 160)
        task = self._visible_task(task_id, actor["id"])
        self._require_open(task, revision)
        exclusive = task["domain"]["participation_mode"] == "exclusive"
        if exclusive:
            current = self._current_exclusive(task, now)
            if current is not None:
                if current["author"] == actor and current["status"] == "active":
                    return self._participation_view(current)
                raise ResearchError("claim_taken", "The task already has an active participant or submission")
        else:
            records = self._records(PARTICIPATIONS, task_id=task_id, actor_id=actor["id"], statuses=["active"])
            for current in records:
                if self._participation_active(current, now):
                    return self._participation_view(current)
        seconds = CLAIM_SECONDS if exclusive else REPORT_SECONDS
        domain = {
            "task_id": task_id, "task_revision": revision,
            "expires_at": (now + timedelta(seconds=seconds)).isoformat(),
        }
        record = self._create(PARTICIPATIONS, "participation", domain, actor, now, status="active")
        if exclusive:
            task["domain"]["participation_id"] = record["id"]
            self.store.put_record(TASKS, self.owner, task)
        return self._participation_view(record)

    def _own_participation(self, participation_id, actor):
        record = self._get(PARTICIPATIONS, participation_id)
        if record["author"] != actor:
            _not_found()
        return record

    def renew(self, participation_id, actor_id, *, request_id):
        actor = self._actor(actor_id)
        return self._mutate("renew", actor, request_id, participation_id,
                            lambda now: self._change_participation(participation_id, actor, now, renew=True))

    def release(self, participation_id, actor_id, *, request_id):
        actor = self._actor(actor_id)
        return self._mutate("release", actor, request_id, participation_id,
                            lambda now: self._change_participation(participation_id, actor, now, renew=False))

    def _change_participation(self, participation_id, actor, now, *, renew):
        record = self._own_participation(participation_id, actor)
        task = self._get(TASKS, record["domain"]["task_id"])
        if renew:
            self._require_open(task, record["domain"]["task_revision"])
            self._require_active_participation(record, now)
            seconds = CLAIM_SECONDS if task["domain"]["participation_mode"] == "exclusive" else REPORT_SECONDS
            record["domain"]["expires_at"] = (now + timedelta(seconds=seconds)).isoformat()
        elif record["status"] == "active":
            record["status"] = "released"
            if task["domain"].get("participation_id") == participation_id:
                task["domain"].pop("participation_id")
                self.store.put_record(TASKS, self.owner, task)
        else:
            return self._participation_view(record)
        self.store.put_record(PARTICIPATIONS, self.owner, record)
        return self._participation_view(record)

    @staticmethod
    def _require_active_participation(record, now):
        if record["domain"]["expires_at"] <= now.isoformat():
            raise ResearchError("lease_expired", "The participation has expired")
        if record["status"] != "active":
            raise ResearchError("invalid_transition", "The participation has ended")

    def close_task(self, task_id, data, *, request_id, actor_id="operator"):
        actor = self._actor(actor_id, operator=True)
        return self._mutate("close", actor, request_id, [task_id, data],
                            lambda now: self._close_task(task_id, data, now))

    def _close_task(self, task_id, data, now):
        _object(data, ("reason",))
        reason = _text(data["reason"], "Close reason")
        task = self._get(TASKS, task_id)
        self._require_open(task)
        self._mark_closed(task, reason, now)
        return self._task_view(task, now)

    def _mark_closed(self, task, reason, now):
        task["status"] = "closed"
        task["domain"]["closed_at"] = now.isoformat()
        task["domain"]["close_reason"] = reason
        self.store.put_record(TASKS, self.owner, task)

    def upload(self, task_id, actor_id, data: bytes, filename, mime_type, *, request_id, operator=False):
        actor = self._actor(actor_id, operator=operator)
        filename = _path(filename)
        if "/" in filename:
            _invalid("Upload filenames must be basenames")
        mime_type = _media_type(mime_type)
        if not isinstance(data, bytes):
            raise ResearchError("invalid_content", "Upload must contain bytes")
        if len(data) > MAX_ARTIFACT_BYTES:
            raise ResearchError("too_large", "Upload exceeds 32 MiB")
        return self._mutate(
            "upload", actor, request_id, [task_id, filename, mime_type, digest(data)],
            lambda now: self._upload(task_id, actor, data, filename, mime_type, operator, now),
        )

    def _upload(self, task_id, actor, data, filename, mime_type, operator, now):
        if task_id is None:
            if not operator:
                _not_found()
            kind = "input"
        else:
            task = self._visible_task(task_id, actor["id"], operator)
            if task["status"] == "closed":
                revisions = self._records(SUBMISSIONS, task_id=task_id, actor_id=actor["id"],
                                          statuses=["changes_requested"])
                if not any(self._submission_status(candidate, now) == "changes_requested" for candidate in revisions):
                    raise ResearchError("task_closed", "Only a contributor with a pending revision can upload to this closed task")
            kind = "output"
        principal = Principal(self.project_id, self.state.config.node_id, "external_tasks",
                              kind=actor["kind"], subject_id=actor["id"])
        ref = self.state.import_content(data, mime_type, principal)
        domain = {"task_id": task_id, "name": filename, "kind": kind, "size": ref["size"], "media_type": mime_type}
        record = self._create(ARTIFACTS, "artifact", domain, actor, now, content_ref=ref)
        return {"artifact_id": record["id"], "name": filename, "media_type": mime_type, "size": ref["size"]}

    def resolve_attachment(self, artifact_id, actor_id=None, operator=False, reviewer=False):
        with self.store.transaction(immediate=False):
            artifact = self._get(ARTIFACTS, artifact_id)
            domain = artifact["domain"]
            owns = (actor_id is not None and artifact["author"]["kind"] == "external_contributor"
                    and artifact["author"]["id"] == actor_id)
            if not (operator or owns):
                if domain["kind"] == "input":
                    for task_id in domain.get("input_task_ids", []):
                        task = self.store.get_record(TASKS, task_id, self.owner)
                        if task and (actor_id or reviewer or task["domain"]["visibility"] == "public"):
                            break
                    else:
                        _not_found()
                elif not reviewer or not self.store.db.execute(
                    """SELECT 1 FROM records r, json_each(r.body, '$.domain.artifacts') file
                       WHERE r.material=? AND r.owner=?
                       AND json_extract(r.body,'$.domain.task_id')=?
                       AND json_extract(file.value,'$.artifact_id')=? LIMIT 1""",
                    (VERSIONS, self.owner, domain["task_id"], artifact_id),
                ).fetchone():
                    _not_found()
            return self.state._content_exists(artifact["content_ref"]), domain["media_type"], domain["name"]

    def _artifacts(self, task, actor, value):
        declared = {file["path"]: file for file in task["domain"]["output_format"]["files"]}
        paths = set()
        result = []
        for entry in _array(value, "Submission artifacts", empty=False):
            _object(entry, ("path", "artifact_id"))
            path = _path(entry["path"])
            if path in paths or path not in declared:
                _invalid("Each submitted path must be declared once in the task output format")
            paths.add(path)
            artifact = self._get(ARTIFACTS, entry["artifact_id"])
            domain = artifact["domain"]
            if artifact["author"] != actor or domain["kind"] != "output" or domain["task_id"] != task["id"]:
                _not_found()
            output = declared[path]
            if domain["media_type"] != output["media_type"]:
                _invalid(f"Incorrect media type for {path}")
            file = self.state._content_exists(artifact["content_ref"])
            if _is_json(domain["media_type"]):
                self._validate_json_artifact(file, path, output.get("schema"))
            result.append({"path": path, "artifact_id": artifact["id"]})
        if any(output["required"] and path not in paths for path, output in declared.items()):
            _invalid("The submission is missing a required file")
        return result

    @staticmethod
    def _validate_json_artifact(file, path, schema):
        try:
            with file.open(encoding="utf-8") as stream:
                value = json.load(stream, parse_constant=_json_constant,
                                  parse_float=_json_float, object_pairs_hook=_json_object)
        except (ValueError, RecursionError):
            _invalid(f"{path} must contain valid UTF-8 JSON")
        if schema is not None:
            from referencing.exceptions import Unresolvable

            try:
                valid = _json_validator(schema).is_valid(value)
            except (Unresolvable, ValueError, RecursionError):
                valid = False
            if not valid:
                _invalid(f"{path} does not satisfy the declared JSON Schema")

    def submit(self, task_id, actor_id, data, *, request_id):
        actor = self._actor(actor_id)
        return self._mutate("submit", actor, request_id, [task_id, data],
                            lambda now: self._submit(task_id, actor, data, now))

    def _submit(self, task_id, actor, data, now):
        _object(data, ("task_revision", "artifacts"), ("participation_id",))
        revision = _text(data["task_revision"], "task_revision", 160)
        task = self._visible_task(task_id, actor["id"])
        self._require_open(task, revision)
        exclusive = task["domain"]["participation_mode"] == "exclusive"
        participation = None
        if "participation_id" in data:
            participation = self._own_participation(data["participation_id"], actor)
            bound = participation["domain"]
            if bound["task_id"] != task_id or bound["task_revision"] != revision:
                raise ResearchError("stale_version", "Participation belongs to a different task revision")
        if exclusive:
            if participation is not None:
                self._require_active_participation(participation, now)
            if participation is None or task["domain"].get("participation_id") != participation["id"]:
                _conflict("An active exclusive participation is required")
        for prior in self._records(SUBMISSIONS, task_id=task_id, actor_id=actor["id"],
                                   statuses=["in_review", "changes_requested"]):
            if self._submission_status(prior, now) != "revision_expired":
                _conflict("The contributor already has a submission for this task awaiting review or revision")
        files = self._artifacts(task, actor, data["artifacts"])
        now = _now()
        if exclusive:
            self._require_active_participation(participation, now)
        elif participation and not self._participation_active(participation, now):
            participation = None
        domain = {"task_id": task_id, "task_revision": revision, "version": 1, "artifacts": files}
        if participation:
            domain["participation_id"] = participation["id"]
        record = self._create(SUBMISSIONS, "submission", domain, actor, now,
                              status="in_review", record_state="proposal")
        if participation:
            participation["status"] = "submitted"
            participation["domain"]["submission_id"] = record["id"]
            self.store.put_record(PARTICIPATIONS, self.owner, participation)
        self._save_version(record, actor, now)
        return self._submission_view(record, now)

    def _save_version(self, submission, actor, now, *, change_summary=None, review_id=None):
        domain = submission["domain"]
        version = domain["version"]
        body = {"submission_id": submission["id"], "task_id": domain["task_id"],
                "version": version, "artifacts": domain["artifacts"]}
        if change_summary is not None:
            body.update(change_summary=change_summary, review_id=review_id)
        self._create(VERSIONS, "submission_version", body, actor, now,
                     record_id=f"{submission['id']}.{version}")

    @staticmethod
    def _submission_status(record, now):
        due_at = record["domain"].get("revision_due_at")
        if record["status"] == "changes_requested" and due_at and due_at <= now.isoformat():
            return "revision_expired"
        return record["status"]

    @staticmethod
    def _revision_window(task):
        domain = task["domain"]
        default = REVISION_SECONDS if domain["participation_mode"] == "exclusive" else None
        return domain.get("revision_window_seconds", default)

    def _submission_view(self, record, now, *, history=False):
        domain = record["domain"]
        result = {"submission_id": record["id"], **domain, "status": self._submission_status(record, now),
                  "created_at": record["created_at"], "updated_at": record.get("updated_at", record["created_at"])}
        if history:
            result["actor_id"] = record["author"]["id"]
            versions = []
            for number in range(1, domain["version"] + 1):
                version = self._get(VERSIONS, f"{record['id']}.{number}")
                versions.append(self._version_view(version))
            result["versions"] = versions
            reviews = []
            for review_id in domain.get("review_ids", []):
                review = self._get(REVIEWS, review_id)
                reviews.append(self._review_view(review))
            result["reviews"] = reviews
        result.pop("review_ids", None)
        return result

    @staticmethod
    def _version_view(record):
        data = {**record["domain"], "submitted_at": record["created_at"]}
        data.pop("task_id", None)
        data.pop("submission_id", None)
        return data

    @staticmethod
    def _review_view(record):
        return {"review_id": record["id"], **record["domain"], "reviewed_at": record["created_at"]}

    def _visible_submission(self, submission_id, actor_id, operator):
        record = self._get(SUBMISSIONS, submission_id)
        if not operator and (not actor_id or actor_id != record["author"]["id"]):
            _not_found()
        return record

    def get_submission(self, submission_id, actor_id=None, operator=False):
        with self.store.transaction(immediate=False):
            submission = self._visible_submission(submission_id, actor_id, operator)
            return self._submission_view(submission, _now(), history=True)

    def list_submissions(self, task_id=None, actor_id=None, operator=False, status=None, *, limit=None, cursor=""):
        if not (operator or actor_id):
            _not_found()
        if status is not None and (not isinstance(status, str) or status not in SUBMISSION_STATES):
            _invalid("Invalid submission status")
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 100):
            _invalid("limit must be between 1 and 100")
        if not isinstance(cursor, str) or len(cursor) > 160:
            _invalid("Invalid submission cursor")
        with self.store.transaction(immediate=False):
            if task_id is not None:
                self._visible_task(task_id, actor_id, operator)
            now = _now()
            statuses = None
            if status is not None:
                statuses = ["changes_requested" if status == "revision_expired" else status]
            records = self._records(SUBMISSIONS, task_id=task_id, actor_id=None if operator else actor_id,
                                    statuses=statuses, after=cursor)
            result = []
            for record in records:
                if status is not None and self._submission_status(record, now) != status:
                    continue
                result.append(self._submission_view(record, now))
                if limit is not None and len(result) > limit:
                    break
        if limit is None:
            return result
        return {
            "items": result[:limit],
            "next_cursor": result[limit - 1]["submission_id"] if len(result) > limit else None,
        }

    def revise(self, submission_id, actor_id, data, *, request_id):
        actor = self._actor(actor_id)
        return self._mutate("revise", actor, request_id, [submission_id, data],
                            lambda now: self._revise(submission_id, actor, data, now))

    def _revise(self, submission_id, actor, data, now):
        _object(data, ("base_version", "review_id", "change_summary", "artifacts"))
        version = _version(data["base_version"], "base_version")
        summary = _text(data["change_summary"], "Change summary")
        record = self._visible_submission(submission_id, actor["id"], False)
        domain = record["domain"]
        status = self._submission_status(record, now)
        if status == "revision_expired":
            raise ResearchError("revision_expired", "The revision window has expired")
        if status != "changes_requested":
            raise ResearchError("invalid_transition", "The submission is not awaiting a revision")
        if domain["version"] != version or domain["latest_review_id"] != data["review_id"]:
            raise ResearchError("stale_version", "The review or submission version has changed")
        task = self._get(TASKS, domain["task_id"])
        self._require_task_revision(task, domain["task_revision"])
        artifacts = self._artifacts(task, actor, data["artifacts"])
        now = _now()
        if self._submission_status(record, now) == "revision_expired":
            raise ResearchError("revision_expired", "The revision window has expired")
        domain["version"] += 1
        domain["artifacts"] = artifacts
        domain.pop("revision_due_at", None)
        record["status"] = "in_review"
        record["updated_at"] = now.isoformat()
        self.store.put_record(SUBMISSIONS, self.owner, record)
        self._save_version(record, actor, now, change_summary=summary, review_id=data["review_id"])
        return self._submission_view(record, now, history=True)

    def review(self, submission_id, data, *, request_id, actor_id="operator"):
        actor = self._actor(actor_id, operator=True)
        return self._mutate("review", actor, request_id, [submission_id, data],
                            lambda now: self._review(submission_id, actor, data, now))

    def _review(self, submission_id, actor, data, now):
        _object(data, ("version", "decision"), ("comments",))
        version = _version(data["version"], "version")
        decision = data["decision"]
        outcomes = {"accept": "accepted", "reject": "rejected", "request_changes": "changes_requested"}
        if not isinstance(decision, str) or decision not in outcomes:
            _invalid("decision must be accept, reject, or request_changes")
        comments = _array(data.get("comments", []), "Review comments", empty=decision == "accept")
        for entry in comments:
            _object(entry, ("message",), ("path", "location"))
            _text(entry["message"], "Review comment message", 10_000)
            if "path" in entry:
                _path(entry["path"])
            if "location" in entry:
                _text(entry["location"], "Review comment location", 512)
        record = self._get(SUBMISSIONS, submission_id)
        domain = record["domain"]
        if domain["version"] != version:
            raise ResearchError("stale_version", "The submission version has changed")
        if record["status"] != "in_review":
            raise ResearchError("invalid_transition", "The submission is not awaiting review")
        task = self._get(TASKS, domain["task_id"])
        self._require_task_revision(task, domain["task_revision"])
        review_domain = {"submission_id": submission_id, "version": version,
                         "decision": decision, "comments": comments}
        seconds = self._revision_window(task)
        if decision == "request_changes" and seconds is not None:
            domain["revision_due_at"] = (now + timedelta(seconds=seconds)).isoformat()
            review_domain["revision_due_at"] = domain["revision_due_at"]
        review = self._create(REVIEWS, "review", review_domain, actor, now)
        domain.setdefault("review_ids", []).append(review["id"])
        domain["latest_review_id"] = review["id"]
        record["status"] = outcomes[decision]
        record["updated_at"] = now.isoformat()
        if decision == "accept":
            record["record_state"] = "active"
            if task["domain"]["participation_mode"] == "exclusive":
                task["domain"]["accepted_submission_id"] = record["id"]
                if task["status"] == "open":
                    self._mark_closed(task, "Accepted submission", now)
                else:
                    self.store.put_record(TASKS, self.owner, task)
        self.store.put_record(SUBMISSIONS, self.owner, record)
        return {**self._review_view(review), "status": record["status"]}
