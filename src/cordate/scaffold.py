"""Create projects backed by shared configuration directories or signed snapshots."""

from __future__ import annotations
import json
import os
from pathlib import Path
import tempfile
import yaml
from .errors import ResearchError
from .config.loader import group_enabled, validate_output_language, yaml_bytes
from .config.sources import install_snapshot, is_user_template, profile_layout_lock, suggested_template, template_directory, write_reference

EXECUTORS = {
    "pi": "pi",
    "codex": "codex",
    "claude": "claude",
    "deepseek": "deepseek_harness",
}


def _empty_destination(destination):
    destination = Path(destination).expanduser().absolute()
    if destination.is_symlink() or (
        destination.exists()
        and (not destination.is_dir() or any(destination.iterdir()))
    ):
        raise ResearchError(
            "destination_not_empty",
            "Choose an empty destination; no existing files are overwritten",
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    return destination


def _write_yaml(path, value):
    path.write_text(
        yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def _clear_hard_limits(owner, *, project=False):
    """Remove only a known execution/project limits block, never business data."""
    limits = owner.get("limits")
    if not isinstance(limits, dict):
        return
    scopes = [limits] if project else [limits.get("round"), limits.get("flow")]
    for scope in scopes:
        if isinstance(scope, dict):
            scope.pop("token_limit", None)
            scope.pop("execution_time_limit", None)
    if not project:
        for scope in ("round", "flow"):
            if limits.get(scope) == {}:
                limits.pop(scope)
    if not limits:
        owner.pop("limits")


def _execution_default(raw, field, value, characters):
    raw["deployment"].setdefault("defaults", {})[field] = value
    for group in raw["deployment"]["instance_groups"].values():
        role = characters.get(group["character"], {})
        if role.get("model_policy") and field in role:
            group.pop(field, None)
        elif role.get(field, value) != value:
            group[field] = value
        else:
            group.pop(field, None)


def _select_executor(raw, executor, characters):
    if executor is None:
        return
    if executor not in EXECUTORS:
        raise ResearchError(
            "unknown_executor", "Choose pi, codex, claude or deepseek"
        )
    raw.setdefault("executors", {}).setdefault(executor, {"kind": EXECUTORS[executor]})
    _execution_default(raw, "executor", executor, characters)


def needs_model_binding(config):
    for group in config.groups.values():
        if not group_enabled(group):
            continue
        execution = {**config.characters[group["character"]]["execution"], **group.get("execution", {})}
        steps = config.flows[execution["flow"]]["steps"] if execution.get("mode") == "flow" else [{}]
        if any(step.get("model", group.get("model")) in (None, "", "YOUR_MODEL_ID") for step in steps):
            return True
    return False


def write_private_json(path, value):
    """Create one secret-bearing file atomically without replacing another file."""
    path = Path(path).expanduser().absolute()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise ResearchError(
            "file_exists", "Destination already exists; choose a new output file"
        ) from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _set_node_profile(deployment, name, email, display_name, prepared=None):
    # A new node supplies its own contact details, even when joining via a publication.
    deployment.pop("node_profile", None)
    profile = {key: value for key, value in (("owner_name", name), ("owner_email", email),
                                               ("display_name", display_name)) if value is not None}
    from .config.workbench import preferences
    profile = dict(prepared) if prepared is not None else {**preferences()["profile"], **profile}
    if profile:
        deployment["node_profile"] = profile


def initialize_project(
    destination,
    *,
    template=None,
    project_id=None,
    project_name=None,
    problem=None,
    output_language=None,
    node_id="node-a",
    owner_name=None, owner_email=None, display_name=None, node_profile=None,
    participation="single_node",
    execution_source=None,
    model=None,
    executor=None,
    lan=False,
    unbounded=False,
    _staging=False,
    use_config_defaults=False,
    idle=False,
    creation=None,
):
    if output_language is not None:
        validate_output_language(output_language)
    if template is None:
        template = suggested_template(problem) or "research"
    destination = _empty_destination(destination)
    reusable = is_user_template(template) or template.startswith("path:")
    if not use_config_defaults and not reusable and template not in {"research", "api", "demo", "blank"}:
        from .config.agent_profiles import profile_runtime_defaults
        preset = profile_runtime_defaults(template)
        if model is None and preset["model"]:
            use_config_defaults = True
        elif preset["executor"] in EXECUTORS:
            executor = executor or preset["executor"]
        else:
            executor = executor or "pi"
    if not use_config_defaults and not reusable and template != "demo" and (not isinstance(model, str) or not model.strip()):
        raise ResearchError(
            "model_required",
            "Specify the actual model with --model; templates do not guess an available model",
        )
    if lan:
        participation = "network"
    if template == "api":
        executor = executor or "pi"
        unbounded = True
    if not use_config_defaults and execution_source is None and (executor or not reusable):
        execution_source = "configured_executor" if executor else "host"
    temporary = tempfile.TemporaryDirectory(
        prefix="research-init-", dir=destination.parent
    )
    staged = Path(temporary.name) / "project"
    try:
        staged.mkdir()
        local = staged / "config"
        write_reference(local, {"template": template})
        if reusable:
            _write_yaml(staged / "project.yaml", {"id":project_id or "my-research"})
        with profile_layout_lock(is_user_template(template)):
            source = template_directory(template)
            config = _initialize_staged(
                local,
                source=source,
                template=template,
                project_id=project_id,
                project_name=project_name,
                problem=problem,
                output_language=output_language,
                node_id=node_id,
                owner_name=owner_name, owner_email=owner_email, display_name=display_name,node_profile=node_profile,
                participation=participation,
                execution_source=execution_source,
                model=model,
                executor=executor,
                lan=lan,
                unbounded=unbounded,
                use_config_defaults=use_config_defaults,
                creation=creation,
            )
        if not _staging:
            from .spaces import finish_new_project
            finish_new_project(staged,config,idle=idle or needs_model_binding(config))
        os.replace(staged, destination)
    finally:
        temporary.cleanup()
    from .config import load_project

    return load_project(destination)


def _initialize_staged(
    destination,
    *,
    source,
    template,
    project_id,
    project_name,
    problem,
    output_language,
    node_id,
    owner_name, owner_email, display_name, node_profile,
    participation,
    execution_source,
    model,
    executor,
    lan,
    unbounded,
    use_config_defaults,
    creation=None,
):
    from .config import load_project
    reusable = is_user_template(template) or template.startswith("path:")
    template_config = load_project(destination.parent if reusable else source)
    topic = template_config.source_document("project.yaml")
    raw = template_config.source_document("agents.yaml")
    if use_config_defaults and model is None and executor is None:
        from .config.agent_profiles import _portable
        design = _portable(template_config._files, creation=creation)
        raw = yaml.safe_load(design["agents.yaml"])
        for path, content in design.items():
            if path.startswith(("characters/", "flows/")) and content != template_config._files[path]:
                target = destination / path
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(content)
    if "name" not in raw:
        if template.startswith("path:"):
            raw["name"] = source.name
        elif reusable:
            from .config.agent_profiles import METADATA
            raw["name"] = json.loads((source / METADATA).read_text())["profile"]["name"]
        else:
            raw["name"] = template
    if reusable and model and not executor and not raw.get("executors") and execution_source is None:
        execution_source = "host"
    raw.setdefault("project", {})
    characters = {
        file.stem: yaml.safe_load(file.read_text(encoding="utf-8"))
        for file in (source / "characters").iterdir()
        if file.suffix in {".yaml", ".yml"}
    }
    topic["id"] = project_id or (
        "research-demo" if template == "demo" else "my-research"
    )
    if project_name is not None:
        topic["name"] = project_name
    if problem is not None:
        topic["problem"] = problem
    if output_language is not None:
        topic["output_language"] = output_language
    if raw["project"].get("master_node_id"):
        raw["project"].pop("master_node_id")
    if "network" in raw["project"]:
        raw["project"]["network"]["initial_node_id"] = node_id
    raw["deployment"]["node_id"] = node_id
    _set_node_profile(raw["deployment"], owner_name, owner_email, display_name,node_profile)
    if execution_source == "configured_executor":
        raw["deployment"].pop("execution_source", None)
    elif execution_source is not None:
        raw["deployment"]["execution_source"] = execution_source
    raw["deployment"].pop("state_directory", None)
    raw["deployment"].pop("allow_host_environment", None)
    for field in ("endpoint_key_ref", "join_info_file"):
        raw["deployment"].get("network", {}).pop(field, None)
    if participation == "network" and "network" not in raw["project"]:
        raw["project"]["network"] = {
            "mode": "centralized",
            "initial_node_id": node_id,
        }
    if lan:
        raw["deployment"].setdefault("network", {})["iroh"] = {
            "relay_profile": "disabled",
        }
    if participation == "single_node":
        raw["project"].pop("network", None)
        raw["deployment"].pop("network", None)
    if reusable and model:
        raw["deployment"].setdefault("defaults", {})["model"] = model
        for group in raw["deployment"]["instance_groups"].values():
            if group.get("model") == "YOUR_MODEL_ID":
                group["model"] = model
        for policy in raw.get("model_policies", {}).values():
            policy["allowed_model_ids"] = list(dict.fromkeys(
                model if name == "YOUR_MODEL_ID" else name for name in policy["allowed_model_ids"]
            ))
        for name in template_config._files:
            if not (name.startswith(("characters/", "flows/")) and name.endswith((".yaml", ".yml"))):
                continue
            doc = template_config.source_document(name)
            owners = doc["steps"] if name.startswith("flows/") else [doc]
            if any(owner.get("model") == "YOUR_MODEL_ID" for owner in owners):
                for owner in owners:
                    if owner.get("model") == "YOUR_MODEL_ID":
                        owner["model"] = model
                target = destination / name
                target.parent.mkdir(exist_ok=True)
                _write_yaml(target, doc)
    elif model:
        _execution_default(raw, "model", model, characters)
        pinned = {role["model_policy"] for role in characters.values()
                  if "model_policy" in role and role.get("model")}
        for policy_id, policy in raw.get("model_policies", {}).items():
            if policy_id not in pinned:
                policy["allowed_model_ids"] = [model]
    _select_executor(raw, executor, characters)
    if template == "demo":
        # The demo controller supplies the plan and tasks before starting a worker.
        goal_file = "states/goal.yaml"
        goal = template_config.source_document(goal_file)
        goal["initial_status"] = "研究与核验"
        (destination / "states").mkdir(exist_ok=True)
        _write_yaml(destination / goal_file, goal)
        raw["project"].setdefault("limits", {}).update(
            token_limit=10000, execution_time_limit=300
        )
        raw["model_policies"]["reviewer_models"]["allowed_model_ids"] = ["demo-model"]
        raw["deployment"]["defaults"] = {
            "executor": executor or "pi",
            "model": "demo-model",
        }
        raw["deployment"]["instance_groups"] = {
            "research": {
                "character": "researcher",
                "count": 1,
                "limits": {
                    "round": {
                        "token_limit": 1000,
                        "execution_time_limit": 60,
                    },
                    "flow": {
                        "token_limit": 2000,
                        "execution_time_limit": 120,
                    },
                },
            },
            "review": {
                "character": "reviewer",
                "max_concurrent": 1,
                "limits": {
                    "round": {
                        "token_limit": 1000,
                        "execution_time_limit": 60,
                    }
                },
            },
        }
        role_path = destination / "characters" / "researcher.yaml"
        role_path.parent.mkdir(exist_ok=True)
        role = characters["researcher"]
        role.setdefault("execution", {}).setdefault("loop", {})["max_cycles"] = 1
        role_path.write_text(
            yaml.safe_dump(role, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
    if unbounded:
        _clear_hard_limits(raw["project"], project=True)
        for group in raw["deployment"]["instance_groups"].values():
            _clear_hard_limits(group)
        for directory in ("characters", "flows"):
            for file in (source / directory).glob("*"):
                if file.suffix not in {".yaml", ".yml"}:
                    continue
                target = destination / directory / file.name
                text = (target if target.exists() else file).read_text(encoding="utf-8")
                value = yaml.safe_load(text)
                before = yaml.safe_dump(value)
                _clear_hard_limits(value)
                if directory == "flows":
                    for step in value.get("steps", []):
                        _clear_hard_limits(step)
                if yaml.safe_dump(value) != before:
                    target.parent.mkdir(exist_ok=True)
                    _write_yaml(target, value)
    if not raw.get("project"):
        raw.pop("project", None)
    _write_yaml(destination / "agents.yaml", raw)
    (destination.parent / "project.yaml").write_bytes(yaml_bytes(topic))

    from .config.prompt_library import scheme_edits
    for name, value in scheme_edits(template, template_config._files).items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(value)
    config = load_project(destination)
    return config


def join_project(
    join_info_file,
    destination,
    *,
    node_id,
    owner_name=None, owner_email=None, display_name=None, node_profile=None,
    execution_source="host",
    executor=None,
    model=None,
    lan=False,
    endpoint_key=None,
    idle=False,
):
    """Verify the original encrypted package, then materialize only configuration."""
    from .config import load_project
    from .network.security import SigningKey, open_publication, unb64, verify_invitation

    destination = _empty_destination(destination)
    source = Path(join_info_file).expanduser()
    if not source.is_file() or source.stat().st_size > 100 * 1024 * 1024:
        raise ResearchError(
            "invalid_join_file", "Join information is missing or exceeds 100 MiB"
        )
    try:
        info = json.loads(source.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise ResearchError(
            "invalid_join_file", "Join information must be JSON"
        ) from exc
    if (
        not isinstance(info, dict)
        or info.get("format") != "cordate-join/1"
        or "publication" not in info
    ):
        raise ResearchError(
            "invalid_join_file",
            "Export joining information with its embedded publication",
        )
    try:
        files, metadata = open_publication(
            info["publication"],
            unb64(info["encryption_key"]),
            info["publisher"],
            info["publication_md5"],
            info["project_id"],
        )
        if (
            metadata["sha256"] != info["publication_sha256"]
            or metadata["common_version"] != info["common_version"]
        ):
            raise ResearchError(
                "publication_mismatch",
                "Join metadata does not match the signed original package",
            )
    except KeyError as exc:
        raise ResearchError(
            "invalid_join_file", "Required joining metadata is missing"
        ) from exc
    key = (
        SigningKey.load(Path(endpoint_key).expanduser())
        if endpoint_key
        else SigningKey()
    )
    with tempfile.TemporaryDirectory(
        prefix="research-join-", dir=destination.parent
    ) as temporary:
        staged = Path(temporary) / "project"
        staged.mkdir()
        (staged / ".cordate/config-snapshots").mkdir(parents=True)
        write_reference(staged / "config", install_snapshot(files,staged))
        published = load_project(staged)
        if (
            published.project_id != info["project_id"]
            or published.common_version != info["common_version"]
            or published.project["participation"] != "network"
        ):
            raise ResearchError(
                "publication_mismatch",
                "Published configuration does not match this research network",
            )
        if node_id == published.project["network"]["initial_node_id"] or any(
            peer.get("node_id") == node_id for peer in info.get("peers", [])
        ):
            raise ResearchError(
                "node_identity_conflict", "A new joining node needs a distinct node ID"
            )
        from .network.join_token import grant_from, verify_grant
        if grant_from(info.get("invitation")):
            verify_grant(info["invitation"], info["publisher"], info["project_id"], node_id, key.public)
        elif published.project["network"].get("join", "invite") == "invite":
            verify_invitation(
                info.get("invitation"),
                info["publisher"],
                info["project_id"],
                node_id,
                key.public,
                None,  # Offline preparation verifies the binding. The issuing network checks expiry online.
            )
        raw = published.source_document("agents.yaml")
        _set_node_profile(raw["deployment"], owner_name, owner_email, display_name,node_profile)
        raw["deployment"].update(
            node_id=node_id,
        )
        if execution_source == "configured_executor":
            raw["deployment"].pop("execution_source", None)
        elif execution_source is not None:
            raw["deployment"]["execution_source"] = execution_source
        raw["deployment"].pop("state_directory", None)
        raw["deployment"].pop("allow_host_environment", None)
        raw["deployment"].setdefault("network", {}).pop("endpoint_key_ref", None)
        raw["deployment"]["network"].update(
            join_info_file=".cordate/join.json",
        )
        # A listener address belongs to the publisher's machine.
        raw["deployment"]["network"].get("iroh", {}).pop("bind_addr", None)
        if lan:
            raw["deployment"]["network"]["iroh"] = {
                "relay_profile": "disabled",
            }
        for group in raw["deployment"]["instance_groups"].values():
            role = published.characters[group["character"]]
            if (
                role["placement"] == "master_only"
                and node_id != published.project["master_node_id"]
            ):
                group["count" if "count" in group else "max_concurrent"] = 0
        if model:
            _execution_default(raw, "model", model, published.characters)
        _select_executor(raw, executor, published.characters)
        _write_yaml(staged / "config" / "agents.yaml", raw)
        (staged / "project.yaml").write_bytes(published._files["project.yaml"])
        candidate = load_project(staged)
        if candidate.common_version != published.common_version:
            raise ResearchError(
                "publication_mismatch",
                "Joining choices may not alter common constraints",
            )
        private = staged / ".cordate"
        private.mkdir(mode=0o700,exist_ok=True)
        write_private_json(private / "join.json", info)
        fd = os.open(
            private / "endpoint.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(key.secret)
        from .spaces import finish_new_project
        finish_new_project(staged,candidate,idle=idle)
        # The new workspace now owns its full config. Keep the authenticated
        # invitation for recovery; discard the scratch source with this build.
        os.replace(staged / ".cordate/config-snapshots", Path(temporary) / "verified-source")
        if load_project(staged).version != candidate.version:
            raise ResearchError("publication_mismatch", "Installed configuration differs from the verified join")
        os.replace(staged, destination)
    return load_project(destination)
