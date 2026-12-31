"""Opaque, least-scope bearer credentials kept outside project configuration."""

from __future__ import annotations
import hashlib
import os
from pathlib import Path
import secrets
from .errors import ResearchError
from .util import new_id, utc_now

CAPABILITY_NAMES = {
    "native_goal",
    "reasoning_effort",
    "resume_session",
    "context_isolation",
    "host_environment",
    "tools",
    "usage_tokens",
    "usage_time",
    "hard_token_limit",
    "hard_time_limit",
    "auto_start",
    "instant_message",
    "stream_recovery",
    "end_on_tool",
    "separate_system_prompt",
    "conversation_messages",
}


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Auth:
    def __init__(self, store, directory: Path):
        self.store, self.directory = store, directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt":
            directory.chmod(0o700)
        self.token_file = directory / "operator.token"
        if self.token_file.is_symlink():
            raise ResearchError(
                "unsafe_path", "Operator token must not be a symbolic link"
            )
        try:
            fd = os.open(self.token_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            token = self.token_file.read_text(encoding="utf-8").strip()
            if len(token) < 32:
                raise ResearchError(
                    "invalid_credential", "Operator token file is invalid"
                )
        else:
            token = secrets.token_urlsafe(48)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(token + "\n")
        self._operator_hash = token_hash(token)
        if os.name != "nt":
            self.token_file.chmod(0o600)

    def authenticate(self, token: str, scope: str) -> dict:
        if not token or len(token) > 4096:
            raise ResearchError("unauthorized", "A valid bearer credential is required")
        hashed = token_hash(token)
        if scope == "operator":
            if secrets.compare_digest(hashed, self._operator_hash):
                return {"kind": "user", "subject_id": "operator"}
        elif scope in {"host", "execution"}:
            with self.store.lock:
                saved = self.store.get_local("auth_" + scope, hashed)
                if saved and not saved.get("revoked"):
                    if (
                        scope == "execution"
                        and str(saved.get("owner", "")).startswith("host_")
                        and not self.store.has_active_auth_host(saved["owner"])
                    ):
                        raise ResearchError(
                            "unauthorized",
                            "The controlling host credential was revoked",
                        )
                    return saved
        raise ResearchError("unauthorized", "Credential is not valid for this endpoint")

    def issue_host(self, name: str, model: str, capabilities: dict) -> dict:
        if (
            not isinstance(name, str)
            or not isinstance(model, str)
            or not name.strip()
            or not model.strip()
            or len(name) > 128
            or len(model) > 256
            or any(ord(c) < 32 for c in name + model)
        ):
            raise ResearchError(
                "invalid_host", "Host name and actual model are required"
            )
        capabilities = self._host_capabilities(model, capabilities)
        token = secrets.token_urlsafe(48)
        record = {
            "host_id": new_id("host"),
            "name": name,
            "model": model,
            "model_admission": {
                "model": model,
                "source": "host:" + name,
                "selection": "registered_host",
            },
            "capabilities": capabilities,
            "created_at": utc_now(),
        }
        self.store.put_local("auth_host", token_hash(token), record)
        return {**record, "token": token}

    @staticmethod
    def _host_capabilities(model, capabilities):
        if not isinstance(capabilities, dict) or set(capabilities) - (
            CAPABILITY_NAMES | {"models", "reasoning_efforts"}
        ):
            raise ResearchError("invalid_capabilities", "Unknown host capability")
        for key, value in capabilities.items():
            if key in CAPABILITY_NAMES and type(value) is not bool:
                raise ResearchError("invalid_capabilities", f"{key} must be boolean")
        efforts = capabilities.get("reasoning_efforts")
        if efforts is not None and (
            not capabilities.get("reasoning_effort") or not isinstance(efforts, list)
            or not all(isinstance(value, str) and value for value in efforts)
        ):
            raise ResearchError("invalid_capabilities", "Expected supported reasoning effort levels")
        models = capabilities.get("models")
        if models is not None and (
            not isinstance(models, list)
            or not all(isinstance(x, str) for x in models)
            or model not in models
        ):
            raise ResearchError(
                "invalid_capabilities", "Actual model must be in host supported models"
            )
        return {**capabilities, "models": models or [model]}

    def update_host_capabilities(self, host_id, capabilities):
        with self.store.transaction():
            binding = self.store.auth_host_binding(host_id)
            if binding is None:
                raise ResearchError("not_found", "Active host identity does not exist")
            key, host = binding
            host["capabilities"] = self._host_capabilities(host["model"], capabilities)
            self.store.put_local("auth_host", key, host)
            return {"host_id": host_id, "capabilities": host["capabilities"]}

    def issue_execution(self, execution_id: str, owner: str = "local") -> str:
        token = secrets.token_urlsafe(48)
        self.store.put_local(
            "auth_execution",
            token_hash(token),
            {"execution_id": execution_id, "owner": owner, "created_at": utc_now()},
        )
        return token

    def issue_host_execution(self, host_token: str, execution_id: str) -> str:
        with self.store.transaction():
            identity = self.authenticate(host_token, "host")
            status, owner, _, _ = self.store.execution_dispatch_fields(execution_id)
            if owner != identity["host_id"]:
                raise ResearchError("permission_denied", "Execution belongs to another host")
            if status in {"finished", "rejected", "settling"}:
                raise ResearchError("execution_finished", "Execution authority has ended")
            return self.issue_execution(execution_id, owner)

    def revoke_host(self, host_id: str) -> None:
        self.store.revoke_auth_host(host_id)

    def rotate_host(self, host_id: str) -> dict:
        with self.store.transaction():
            binding = self.store.auth_host_binding(host_id)
            if binding is None:
                binding = self.store.auth_host_binding(host_id, include_revoked=True)
            if binding is None:
                raise ResearchError("not_found", "Host identity does not exist")
            _, old = binding
            self.revoke_host(host_id)
            token = secrets.token_urlsafe(48)
            record = {**old, "revoked": False, "created_at": utc_now()}
            self.store.put_local("auth_host", token_hash(token), record)
            return {**record, "token": token}
