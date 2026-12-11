"""Serialize legacy ordinary-material rules using only declared role destinations."""

import json
from pathlib import PurePosixPath

from .loader import _read_yaml, _transitions, uses_status_transitions, writable_statuses, yaml_bytes


def simplify_status_sources(files):
    """Return the same bytes for every unaffected document, including scientific assets."""
    candidates = (content for path, content in files.items() if path == "agents.yaml"
                  or path.startswith(("states/", "characters/", "flows/")))
    if not any(b"transitions" in content for content in candidates):
        return files
    documents = {}
    ordinary = {}
    for name, content in files.items():
        path = PurePosixPath(name)
        if len(path.parts) == 2 and path.parts[0] == "states" and path.suffix in {".yaml", ".yml"}:
            schema = _read_yaml(content, name)
            if isinstance(schema, dict) and not uses_status_transitions(schema):
                ordinary[path.stem] = schema
                if "status_transitions" in schema:
                    del schema["status_transitions"]
                    documents[name] = schema
    if not ordinary:
        return files

    def convert(grants, name):
        writes = grants.get("write") if isinstance(grants, dict) else None
        if not isinstance(writes, dict):
            return False
        changed = False
        for material, grant in writes.items():
            if material not in ordinary or not isinstance(grant, dict) or "transitions" not in grant:
                continue
            if "statuses" in grant:
                continue  # The loader reports conflicting declarations.
            _transitions(grant["transitions"], ordinary[material], name, check_source=False)
            grant["statuses"] = writable_statuses(grant)
            del grant["transitions"]
            changed = True
        return changed

    result = dict(files)
    for name, content in files.items():
        if b"transitions" not in content:
            continue
        path = PurePosixPath(name)
        if name == "characters/permission-limits.json":
            presets = _read_yaml(content, name)
            if isinstance(presets, dict):
                changes = [convert(grants, name) for grants in presets.values()]
                if any(changes):
                    result[name] = (json.dumps(presets, ensure_ascii=False, indent=2) + "\n").encode()
            continue
        if name != "agents.yaml" and not (
            len(path.parts) == 2 and path.parts[0] in {"flows", "characters"} and path.suffix in {".yaml", ".yml"}
        ):
            continue
        document = _read_yaml(content, name)
        if not isinstance(document, dict):
            continue
        if name == "agents.yaml":
            owners = document.get("deployment", {}).get("instance_groups", {}).values()
        elif path.parts[0] == "flows":
            owners = document.get("steps", [])
        else:
            owners = [document]
        changed = False
        for owner in owners:
            if isinstance(owner, dict):
                for field in ("permissions", "permission_limits"):
                    if convert(owner.get(field), name):
                        changed = True
        if changed:
            documents[name] = document
    result.update((name, yaml_bytes(document)) for name, document in documents.items())
    return result
