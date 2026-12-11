"""Endpoint-bound signatures, invitations and publisher-authenticated encrypted bundles."""

from __future__ import annotations
import base64
import hashlib
import io
import json
import os
import zipfile
from pathlib import Path, PurePosixPath
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    PrivateFormat,
    NoEncryption,
)
from cordate.errors import ResearchError
from cordate.util import canonical_json, digest


def b64(value):
    return base64.b64encode(value).decode("ascii")


def unb64(value):
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise ResearchError("invalid_signature", "Invalid binary encoding") from exc


class SigningKey:
    def __init__(self, secret=None):
        self.key = (
            Ed25519PrivateKey.from_private_bytes(secret)
            if secret
            else Ed25519PrivateKey.generate()
        )

    @property
    def secret(self):
        return self.key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())

    @property
    def public(self):
        return self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()

    def sign(self, value):
        return b64(self.key.sign(canonical_json(value).encode()))

    def envelope(self, value):
        return {"body": value, "signature": self.sign(value), "public_key": self.public}

    @classmethod
    def load(cls, path, create=False):
        path = Path(path)
        if path.exists():
            if not path.is_file() or path.stat().st_mode & 0o077:
                raise ResearchError(
                    "unsafe_key_file",
                    "Endpoint key must be a private regular file (mode 0600)",
                )
            return cls(path.read_bytes())
        if not create:
            raise ResearchError(
                "missing_endpoint_key",
                "Existing node identity key is missing; restore it rather than creating another identity",
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        key = cls()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(key.secret)
        return key


def verify(envelope, expected_public=None):
    try:
        public = envelope["public_key"]
        if expected_public is not None and public != expected_public:
            raise ValueError("Unexpected signing key")
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify(
            unb64(envelope["signature"]), canonical_json(envelope["body"]).encode()
        )
        return envelope["body"]
    except (KeyError, ValueError, TypeError) as exc:
        raise ResearchError(
            "invalid_signature", "Signature or trusted key does not match"
        ) from exc
    except Exception as exc:
        raise ResearchError("invalid_signature", "Signature validation failed") from exc


def create_invitation(
    key, project_id, node_id=None, endpoint_public=None, expires_at=None
):
    return key.envelope(
        {
            "type": "invitation",
            "project_id": project_id,
            "node_id": node_id,
            "endpoint_public": endpoint_public,
            "expires_at": expires_at,
        }
    )


def verify_invitation(invitation, publisher, project_id, node_id, endpoint_public, now):
    """Check the signed binding. Live authorization also needs the granting node's wall time."""
    body = verify(invitation, publisher)
    if body.get("type") != "invitation" or body.get("project_id") != project_id:
        raise ResearchError(
            "invalid_invitation", "Invitation belongs to another project"
        )
    if body.get("node_id") not in (None, node_id) or body.get(
        "endpoint_public"
    ) not in (None, endpoint_public):
        raise ResearchError(
            "invalid_invitation", "Invitation is bound to another node or endpoint"
        )
    deadline = body.get("expires_at")
    if deadline is not None and type(deadline) not in (int, float):
        raise ResearchError("invalid_invitation", "Invitation expiry must be a numeric timestamp")
    if deadline is not None and now is not None and now > deadline:
        raise ResearchError("invitation_expired", "Invitation expired")
    return body


def create_publication(files, project_id, common_version, key, encryption_key=None):
    """Return bundle + private joining key. Signature authenticates exact encrypted bytes."""
    encryption_key = encryption_key or AESGCM.generate_key(bit_length=256)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for path, data in sorted(files.items()):
            _safe_path(path)
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            z.writestr(info, data)
    header = {
        "format": "cordate-publication/1",
        "project_id": project_id,
        "common_version": common_version,
        "publisher": key.public,
    }
    nonce = os.urandom(12)
    ciphertext = AESGCM(encryption_key).encrypt(
        nonce, archive.getvalue(), canonical_json(header).encode()
    )
    payload = {
        **header,
        "nonce": b64(nonce),
        "ciphertext": b64(ciphertext),
        "sha256": digest(ciphertext),
        "md5": hashlib.md5(ciphertext, usedforsecurity=False).hexdigest(),
    }
    return key.envelope(payload), encryption_key


def open_publication(
    bundle,
    encryption_key,
    trusted_publisher,
    expected_md5,
    project_id,
    max_bytes=64 * 1024 * 1024,
    *,
    paths=None,
):
    payload = verify(bundle, trusted_publisher)
    if (
        payload.get("format") != "cordate-publication/1"
        or payload.get("project_id") != project_id
        or payload.get("publisher") != trusted_publisher
    ):
        raise ResearchError(
            "invalid_publication", "Publication identity does not match"
        )
    ciphertext = unb64(payload["ciphertext"])
    if len(ciphertext) > max_bytes:
        raise ResearchError(
            "publication_too_large", "Publication exceeds the configured bound"
        )
    md5 = hashlib.md5(ciphertext, usedforsecurity=False).hexdigest()
    if (
        not expected_md5
        or md5 != expected_md5
        or md5 != payload.get("md5")
        or digest(ciphertext) != payload.get("sha256")
    ):
        raise ResearchError(
            "publication_checksum", "Original encrypted publication checksum differs"
        )
    header = {
        k: payload[k] for k in ("format", "project_id", "common_version", "publisher")
    }
    try:
        plain = AESGCM(encryption_key).decrypt(
            unb64(payload["nonce"]), ciphertext, canonical_json(header).encode()
        )
    except Exception as exc:
        raise ResearchError(
            "publication_decryption", "Publication decryption failed"
        ) from exc
    try:
        result = {}
        seen = set()
        total = 0
        with zipfile.ZipFile(io.BytesIO(plain)) as z:
            for info in z.infolist():
                _safe_path(info.filename)
                if (
                    info.filename in seen
                    or info.is_dir()
                    or ((info.external_attr >> 16) & 0o170000) == 0o120000
                ):
                    raise ResearchError(
                        "invalid_publication",
                        "Duplicate or non-regular publication path",
                    )
                seen.add(info.filename)
                total += info.file_size
                if total > max_bytes:
                    raise ResearchError(
                        "publication_too_large",
                        "Decompressed publication exceeds bound",
                    )
                if paths is None or info.filename in paths:
                    result[info.filename] = z.read(info)
        return result, payload
    except (zipfile.BadZipFile, RuntimeError) as exc:
        raise ResearchError(
            "invalid_publication", "Invalid publication archive"
        ) from exc


def _safe_path(path):
    p = PurePosixPath(path)
    if (
        not path
        or p.is_absolute()
        or ".." in p.parts
        or "\\" in path
        or ":" in path
        or any(part.startswith(".") for part in p.parts)
    ):
        raise ResearchError("invalid_publication", "Unsafe publication path")
