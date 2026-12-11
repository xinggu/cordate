"""Merge an authenticated common package while preserving node autonomy.

Network ingress authenticates and decrypts files before calling this helper.
Publication itself never executes code. Declared tools/scripts entries are
loaded from validated snapshots by the ordinary project startup/tool path.
"""

from __future__ import annotations

import copy
from contextlib import closing
import errno
import logging
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import tempfile

import yaml

from cordate.errors import ResearchError
from cordate.util import digest
from .sources import install_snapshot, local_directory, state_directory, write_reference
from .loader import (
    COMMON_ROLE_FIELDS,
    MAX_FILE_BYTES,
    ProjectConfig,
    load_project,
    validate_update,
)


def write_prepared_topic(path, contents):
    # This private file is disposable until the directory swap starts. A crash
    # during fsync must leave a file the next owner can identify and discard.
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd,"wb") as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())


def _topic_copy_path(private, topic):
    # Several profiles can share one research topic and have distinct node locks.
    owner = digest(os.fsencode(private.resolve()))
    return topic.with_name(".cordate-topic-" + owner + ".tmp")


def copy_publication_topic(prepared, topic):
    """Replace a topic across devices using a recoverable file on its volume."""
    temporary = _topic_copy_path(prepared.parent, topic)
    try:
        write_prepared_topic(temporary, prepared.read_bytes())
        os.replace(temporary, topic)
        prepared.unlink()
    finally:
        temporary.unlink(missing_ok=True)


def discard_install_temps(private, topic=None):
    """The incoming directory is disposable on either side of a completed swap."""
    incoming = private / "incoming-config"
    old_topic = private / "previous-project.yaml"
    try:
        if incoming.is_dir():
            shutil.rmtree(incoming)
        old_topic.unlink(missing_ok=True)
        (private / "incoming-project.yaml").unlink(missing_ok=True)
        if topic is not None:
            _topic_copy_path(private,topic).unlink(missing_ok=True)
    except OSError:
        logging.getLogger(__name__).warning("Temporary publication files still need cleanup", exc_info=True)


def _confirmed_install_on_disk(workspace, database):
    try:
        config = load_project(workspace)
    except (FileNotFoundError, ResearchError):
        return False
    if database is None:
        database = state_directory(workspace, config) / "state.sqlite3"
    # An older installer could stop partway through deleting previous-config.
    # Prefer the active files only when both their full local version and the
    # common version match the staged package selected by the committed decision.
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("""SELECT json_extract(s.value,'$.version'), json_extract(p.value,'$.common_version')
                FROM shared p JOIN local s ON s.namespace='staged_publications'
                    AND s.key=json_extract(p.value,'$.sha256') WHERE p.key='config_publication'""").fetchone()
    except sqlite3.Error as exc:
        raise ResearchError("publication_recovery_unavailable", "暂时无法读取配置发布记录，已保留当前配置和回滚目录") from exc
    if row is None or None in row:
        raise ResearchError("publication_recovery_unavailable", "缺少该次配置发布的版本记录，已保留当前配置和回滚目录")
    return row == (config.version, config.common_version)


def recover_publication_files(workspace, private, *, database=None):
    from ..spaces import location
    backup = private / "previous-config"
    incoming = private / "incoming-config"
    old_topic = private / "previous-project.yaml"
    if not any(p.exists() for p in (backup,incoming,old_topic,private / "incoming-project.yaml")):
        return
    project, space = location(workspace)
    topic = project / "project.yaml"
    if backup.exists():
        active = local_directory(workspace)
        if active == workspace and not space:
            active = workspace / "config"
        if active.is_dir() and _confirmed_install_on_disk(workspace, database):
            if incoming.exists():
                shutil.rmtree(incoming)
            backup.rename(incoming)
        else:
            if active.exists():
                shutil.rmtree(active)
            if old_topic.exists():
                try:
                    os.replace(old_topic, topic)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    copy_publication_topic(old_topic, topic)
            # Keep the rollback directory in place until the old topic is restored.
            backup.rename(active)
    discard_install_temps(private, topic)


def _write_files(root, files):
    total = 0
    for name, contents in files.items():
        if not isinstance(name, str) or "\\" in name:
            raise ResearchError(
                "publication_path",
                "Package paths must be canonical relative POSIX paths",
            )
        path = PurePosixPath(name)
        if (
            path.is_absolute()
            or ".." in path.parts
            or str(path) != name
            or not path.parts
        ):
            raise ResearchError(
                "publication_path", "Package path escapes its configuration directory"
            )
        if name not in {"project.yaml", "agents.yaml"} and path.parts[0] not in {
            "states",
            "characters",
            "flows",
            "prompts",
            "assets",
            "tools",
        }:
            raise ResearchError(
                "publication_path",
                "Only the seven configuration categories may be published",
            )
        if not isinstance(contents, bytes) or len(contents) > MAX_FILE_BYTES:
            raise ResearchError("publication_size", "Package file is not bounded bytes")
        total += len(contents)
        if total > 64 * 1024 * 1024:
            raise ResearchError(
                "publication_size", "Decoded configuration package exceeds 64 MiB"
            )
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents)


def _yaml(value):
    return yaml.safe_dump(
        copy.deepcopy(value), allow_unicode=True, sort_keys=False
    ).encode("utf-8")


def _local_path(value, root):
    if value is None:
        return None
    path = Path(value).expanduser()
    return str(path if path.is_absolute() else (root / path).resolve())


def _network_file_paths(network, root):
    paths = {}
    for field in ("endpoint_key_ref","join_info_file"):
        if network.get(field):
            path = root / network[field]
            # The endpoint lock sits beside the named key. Keep a leaf symlink's
            # name when moving the settings into a staged directory.
            paths[field] = str(path.parent.resolve() / path.name)
    return paths


def same_live_deployment_setting(current, candidate, field):
    """Interpret a staged document at the workspace where it will actually run."""
    old, new = current.deployment.get(field), candidate.deployment.get(field)
    if old == new:
        return True
    root = current.root
    if field == "network" and old and new:
        return {**old, **_network_file_paths(old,root)} == {**new, **_network_file_paths(new,root)}
    if field == "state_storage" and old and new:
        from ..spaces import location
        from .sources import state_directory
        if location(root)[1]:
            requested = candidate.source_document("agents.yaml")["deployment"].get("state_directory")
            previous = current.source_document("agents.yaml")["deployment"].get("state_directory")
            if requested is None or requested == previous:
                return True  # An adopted scheme defaults to its dedicated live database.
            return (root / requested).resolve() == state_directory(root,current)
        return state_directory(root,current) == state_directory(root,candidate)
    return False


def _preserve_path_meaning(deployment, executors, root, effective_deployment):
    """These fields are filesystem paths, unlike arbitrary credential locators."""
    deployment["state_directory"] = str((root / effective_deployment["state_storage"]["directory"]).resolve())
    from ..spaces import location, STATE
    project,key=location(root)
    if key:
        deployment["state_directory"]=str(project/STATE/key)
    paths = _network_file_paths(effective_deployment.get("network",{}),root)
    if paths:
        deployment.setdefault("network",{}).update(paths)
    for executor in executors.values():
        command = executor.get("command")
        if command and ("/" in command or "\\" in command):
            executor["command"] = _local_path(command, root)
        auth = executor.get("options", {}).get("auth", {})
        if auth.get("token_file"):
            auth["token_file"] = _local_path(auth["token_file"], root)


def _local_choices(config, paths=None):
    names = config._files if paths is None else paths & config._files.keys()
    agents = config.source_document("agents.yaml") if "agents.yaml" in names else {}
    roles, files = {}, {}
    for name in names:
        if name.startswith(("prompts/","assets/","flows/")):
            files[name] = config._files[name]
        elif name.startswith("characters/"):
            role = PurePosixPath(name)
            if role.parent.as_posix()=="characters" and role.suffix in (".yaml",".yml") and role.stem in config.characters:
                roles[role.stem] = {k:v for k,v in config.source_document(name).items() if k not in COMMON_ROLE_FIELDS}
    docs = {key:spec.get("documentation","") for key,spec in config.tools.items() if spec["path"] in names}
    return {"deployment":agents.get("deployment",{}),"executors":agents.get("executors",{}),
            "roles":roles,"files":files,"documentation":docs}


_MISSING = object()


def _choice_digest(value):
    if value is _MISSING:
        return None
    return digest(value if isinstance(value,bytes) else ["yaml",value])


def publisher_choice_changes(current, candidate):
    """Remember only the baselines of local choices the submitted publication actually edits."""
    names = {name for name in current._files.keys() | candidate._files.keys()
             if current._files.get(name) != candidate._files.get(name)}
    changes = []
    def compare(path, before, desired):
        if isinstance(before,dict) and isinstance(desired,dict):
            for key in sorted(before.keys() | desired.keys()):
                compare([*path,key],before.get(key,_MISSING),desired.get(key,_MISSING))
        else:
            original = _choice_digest(before)
            if original != _choice_digest(desired):
                changes.append([path,original])
    compare([],_local_choices(current,names),_local_choices(candidate,names))
    return changes


def _apply_publisher_choices(live, published, changes):
    # Newer live edits win at the same field. Arrays and file contents are atomic.
    def combine_additions(current, desired):
        if not isinstance(current,dict) or not current or not isinstance(desired,dict):
            return current  # An explicitly empty local map can carry a restrictive meaning.
        result = dict(desired)
        for key,value in current.items():
            result[key] = combine_additions(value,desired.get(key)) if key in desired else value
        return result

    for path, original in changes:
        current, proposed = live, published
        for key in path[:-1]:
            current = current.get(key) if isinstance(current,dict) else None
            proposed = proposed.get(key) if isinstance(proposed,dict) else None
        field = path[-1]
        if not isinstance(current,dict) or not isinstance(proposed,dict):
            continue
        if _choice_digest(current.get(field,_MISSING)) == original:
            if field in proposed:
                current[field] = proposed[field]
            else:
                current.pop(field,None)
        elif original is None and field in current and field in proposed:
            current[field] = combine_additions(current[field],proposed[field])


def merge_published_config(
    local: ProjectConfig, published_files: dict[str, bytes], destination: Path, *, publisher_changes=None
) -> ProjectConfig:
    """Stage one valid common update; activation requires network confirmation.

    Invalid local model/ACL choices and groups referring to a removed role block
    the candidate explicitly. There is no silent fallback or privilege expansion.
    A successfully staged directory is owned by the caller until activation.
    """
    if not isinstance(published_files, dict):
        raise ResearchError(
            "publication_files", "Decoded package must map paths to file bytes"
        )
    destination = Path(destination).expanduser().absolute()
    if destination.exists() and (
        not destination.is_dir() or any(destination.iterdir())
    ):
        raise ResearchError(
            "publication_destination", "Staging destination must be absent or empty"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="research-config-", dir=destination.parent
    ) as temporary:
        workspace = Path(temporary)
        original_root = workspace / "published"
        original_root.mkdir()
        ref = install_snapshot(published_files, original_root)
        write_reference(original_root / "config", ref)
        published = load_project(original_root)
        if published.project_id != local.project_id:
            raise ResearchError(
                "identity_change", "Publication belongs to a different project"
            )
        files = dict(published._files)
        raw = published.source_document("agents.yaml")
        choices = _local_choices(local)
        if publisher_changes:
            _apply_publisher_choices(choices,_local_choices(published),publisher_changes)
        raw["deployment"] = choices["deployment"]
        executors = choices["executors"]
        if executors:
            raw["executors"] = executors
        else:
            raw.pop("executors", None)
        _preserve_path_meaning(
            raw["deployment"], executors, local.root, local.deployment
        )
        files["agents.yaml"] = _yaml(raw)
        # Existing local running content wins; new published paths provide defaults.
        files.update(choices["files"])
        for name in published._files:
            path = PurePosixPath(name)
            if path.parent.as_posix() != "characters" or path.suffix not in (".yaml",".yml") or path.stem not in choices["roles"]:
                continue
            original = published.source_document(name)
            role = {k:v for k,v in original.items() if k in COMMON_ROLE_FIELDS}
            role.update(choices["roles"][path.stem])
            if role != original:
                files[name] = _yaml(role)
        for tool_id, spec in published.tools.items():
            documentation = choices["documentation"].get(tool_id,spec.get("documentation",""))
            if documentation != spec.get("documentation", ""):
                files[spec["path"]] = (
                    b"---\n" + _yaml(published.source_document(spec["path"]))
                    + b"---\n" + documentation.encode("utf-8") + b"\n"
                )
        merged_root = workspace / "merged"
        merged_root.mkdir()
        write_reference(merged_root / "config", ref)
        (merged_root / "project.yaml").write_bytes(files.pop("project.yaml"))
        _write_files(merged_root / "config", {name: value for name, value in files.items()
                                   if name == "agents.yaml" or published._files.get(name) != value})
        merged = load_project(merged_root)
        validate_update(local, merged, allow_common=True)
        if merged.common_version != published.common_version:
            raise ResearchError(
                "publication_common_mismatch",
                "Local choices altered a published common constraint",
            )
        os.replace(merged_root, destination)
    return load_project(destination)
