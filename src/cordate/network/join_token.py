"""Portable join tokens and publisher-issued, endpoint-bound admission grants."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from cordate.errors import ResearchError
from cordate.util import canonical_json, digest, utc_now
from cordate.state import token_seats
from .security import SigningKey, unb64, verify
from . import token_policy
from .protocol import PROTOCOL
from .transport import IrohTransport

PREFIX = "cordate-join1."
DEFAULT_MAX_NODES = 100
GRANT_TYPE = "join_token_grant"
SCOPED_GRANT_TYPE = "scoped_node_grant"
CHUNK = 256 * 1024
MAX_TOKEN_LENGTH = 32768
MAX_PACKAGE_BYTES = 100 * 1024 * 1024


def validate_limit(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= 2**31 - 1
    ):
        raise ResearchError(
            "invalid_join_limit",
            "max_nodes must be a positive integer up to 2147483647",
        )
    return value


def _require_publisher(node):
    genesis = verify(node.store.get_shared("network_genesis"))
    if node.key.public != genesis["publisher"]:
        raise ResearchError("publisher_required", "请在课题的原发布节点管理节点 token")


def _code_cipher(node, token_id):
    context = canonical_json(["cordate/join-code/v1", node.project_id, node.node_id, token_id]).encode()
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=context).derive(node.key.secret)
    return Fernet(base64.urlsafe_b64encode(key))


def issue(node, max_nodes, *, policy=None, trusted_replica=False):
    validate_limit(max_nodes)
    _require_publisher(node)
    if type(trusted_replica) is not bool or trusted_replica == (policy is not None):
        raise ResearchError("invalid_token_policy", "指定参与权限或明确选择受信完整副本")
    info = {"max_nodes": max_nodes, "issued_at": utc_now()}
    if policy is not None:
        if node.network_config.get("join", "invite") != "invite":
            raise ResearchError("invite_required", "公开受限 token 需要将正式节点的加入方式设为 invite")
        info["policy"] = token_policy.validate_policy(policy, node.config)
        info["grant_type"] = SCOPED_GRANT_TYPE
    secret = secrets.token_urlsafe(32)
    token_id = digest(secret.encode())
    profile = node.config.raw.get("deployment", {}).get("network", {}).get("iroh", {})
    route = {
        k: v
        for k, v in profile.items()
        if k in ("relay_profile", "address_lookup", "relay_urls")
    }
    payload = {
        "project": node.project_id,
        "issuer": node.node_id,
        "contact": node.transport.contact(),
        "route": route,
        "secret": secret,
    }
    encoded = (
        base64.urlsafe_b64encode(canonical_json(payload).encode()).rstrip(b"=").decode()
    )
    token = PREFIX + encoded
    if len(token) > MAX_TOKEN_LENGTH:
        raise ResearchError("invalid_join_token", "Publisher contact is too large")
    saved_code = _code_cipher(node, token_id).encrypt(token.encode()).decode("ascii")
    with node.store.transaction(savepoint=True):
        node.store.put_local("join_tokens", token_id, info)
        node.store.put_local("issued_join_codes", token_id, saved_code)
    return {"token": token, "token_id": token_id, **info}


def issued_tokens(node, after="", limit=30):
    _require_publisher(node)
    if after and not token_seats.TOKEN.fullmatch(after):
        raise ResearchError("invalid_cursor", "无效的 token 分页位置")
    with node.store.transaction(immediate=False):
        rows = node.store.db.execute(
            "SELECT t.key,t.value,EXISTS(SELECT 1 FROM local AS c WHERE c.namespace='issued_join_codes' AND c.key=t.key) "
            "FROM local AS t WHERE t.namespace='join_tokens' AND t.key>? ORDER BY t.key LIMIT ?",
            (after, limit+1)).fetchall()
        items = []
        for key, value, has_code in rows[:limit]:
            info = json.loads(value)
            used = token_seats.count(node.store, key)
            if used is None:
                used = len(node.store.get_shared(token_seats.LEGACY+key, {}))
            items.append({"token_id":key, "max_nodes":info["max_nodes"], "used":used,
                          "policy":info.get("policy"), "revision":info.get("revision",0),
                          "issued_at":info.get("issued_at"), "can_reveal":bool(has_code)})
    return {"items":items, "next":items[-1]["token_id"] if len(rows)>limit else None}


def issued_code(node, token_id):
    _require_publisher(node)
    if not token_seats.TOKEN.fullmatch(token_id) or node.store.get_local("join_tokens", token_id) is None:
        raise ResearchError("not_found", "找不到此节点签发的 Token")
    saved = node.store.get_local("issued_join_codes", token_id)
    if saved is None:
        raise ResearchError("not_found", "旧版签发时只保存了摘要，无法还原完整邀请码。")
    try:
        token = _code_cipher(node, token_id).decrypt(saved.encode("ascii")).decode("ascii")
    except (InvalidToken, UnicodeError) as exc:
        raise ResearchError("invalid_join_token", "无法读取此邀请码的加密副本") from exc
    return {"token": token}


def update_token_policy(node, token_id, policy, expected_revision):
    _require_publisher(node)
    if not token_seats.TOKEN.fullmatch(token_id) or type(expected_revision) is not int or expected_revision<0:
        raise ResearchError("invalid_token_policy", "请提供 token 标识及当前权限版本")
    if node.network_config.get("join","invite") != "invite":
        raise ResearchError("invite_required", "受限节点 token 需要邀请加入模式")
    rules = token_policy.validate_policy(policy,node.config)
    with node.store.transaction():
        info = node.store.get_local("join_tokens",token_id)
        if info is None:
            raise ResearchError("not_found", "找不到此节点签发的 token")
        if info.get("grant_type") != SCOPED_GRANT_TYPE:
            raise ResearchError("invalid_token_policy", "受信完整副本使用方案原有权限。要限制权限，请签发按角色授权的 token。")
        revision = info.get("revision",0)
        if revision != expected_revision and info["policy"] != rules:
            raise ResearchError("version_conflict", "此 token 的权限已更改，请重新读取后编辑")
        if info["policy"] != rules:
            info.update(policy=rules, revision=revision+1)
            node.store.put_local("join_tokens",token_id,info)
    return {"token_id":token_id,"revision":info.get("revision",0),"policy":rules}


def decode(token):
    try:
        if (
            not isinstance(token, str)
            or not token.startswith(PREFIX)
            or len(token) > MAX_TOKEN_LENGTH
        ):
            raise ValueError
        s = token[len(PREFIX) :]
        raw = base64.b64decode(s + "=" * (-len(s) % 4), altchars=b"-_", validate=True)
        args = json.loads(raw)
        if (
            not isinstance(args, dict)
            or set(args) != {"project", "issuer", "contact", "route", "secret"}
            or not isinstance(args["route"], dict)
            or set(args["route"]) - {"relay_profile", "address_lookup", "relay_urls"}
            or not isinstance(args["contact"], dict)
            or not re.fullmatch(r"[0-9a-f]{64}", args["contact"]["public_key"])
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", args["secret"])
        ):
            raise ValueError
        for field in ("project", "issuer"):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", args[field]):
                raise ValueError
        return args
    except (KeyError, ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise ResearchError("invalid_join_token", "Invalid network join token") from exc


def record_identity(used, limit, node_id, public_key):
    """Return new per-token usage for a confirmed id/key pair. Leaves never refund a slot."""
    if node_id in used:
        if used[node_id] != public_key:
            raise ResearchError(
                "node_identity_mismatch",
                "This node ID was used with another endpoint key",
            )
        return used
    if public_key in used.values():
        raise ResearchError(
            "node_identity_mismatch", "This endpoint key was used with another node ID"
        )
    if len(used) >= validate_limit(limit):
        raise ResearchError(
            "join_token_full", "This join token has reached its node limit"
        )
    return {**used, node_id: public_key}


def verify_grant(envelope, publisher, project_id, node_id, public_key):
    grant = verify(envelope, publisher)
    if (
        grant.get("type") not in (GRANT_TYPE, SCOPED_GRANT_TYPE)
        or (grant["type"] == SCOPED_GRANT_TYPE) != isinstance(grant.get("policy"), dict)
        or grant.get("project_id") != project_id
        or grant.get("node_id") != node_id
        or grant.get("endpoint_public") != public_key
        or not isinstance(grant.get("token_id"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", grant["token_id"])
    ):
        raise ResearchError(
            "invalid_invitation",
            "Token grant does not match this node, key and project",
        )
    validate_limit(grant.get("max_nodes"))
    return grant


def grant_from(envelope):
    return (
        isinstance(envelope, dict)
        and isinstance(envelope.get("body"), dict)
        and envelope["body"].get("type") in (GRANT_TYPE, SCOPED_GRANT_TYPE)
    )


def usage_key(grant):
    return token_seats.LEGACY + grant["token_id"]


def check_seat(store, grant, node, endpoint):
    return token_seats.check(store,grant["token_id"],validate_limit(grant["max_nodes"]),node,endpoint)


def exchange(node, sender, public_key, payload, *, chunk=False):
    secret = payload.get("secret")
    if not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret):
        raise ResearchError("invalid_join_token", "Unknown network join token")
    token_id = digest(secret.encode())
    info = node.store.get_local("join_tokens", token_id)
    if info is None:
        raise ResearchError("invalid_join_token", "Unknown network join token")
    if not isinstance(sender, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", sender
    ):
        raise ResearchError("invalid_node_id", "Invalid joining node ID")
    view = node.membership_snapshot().view
    if not view:
        raise ResearchError("not_joined", "Node has no confirmed member view")
    members = view["members"]
    if sender in members and members[sender]["public_key"] != public_key:
        raise ResearchError(
            "node_identity_mismatch", "This node ID belongs to another endpoint"
        )
    if "policy" in info and info.get("grant_type") != SCOPED_GRANT_TYPE:
        raise ResearchError("invalid_join_token", "请由发布者重新签发节点 token")
    if sender in members and node.state.node_policy(sender) != info.get("policy"):
        raise ResearchError("membership_conflict", "该节点已用另一组权限加入")
    grant = {
        "type": info.get("grant_type", GRANT_TYPE),
        "project_id": node.project_id,
        "token_id": token_id,
        "max_nodes": info["max_nodes"],
        "node_id": sender,
        "endpoint_public": public_key,
    }
    if "policy" in info:
        grant["policy"] = info["policy"]
    check_seat(node.store,grant,sender,public_key)
    if chunk:
        transfer = node.store.get_local("publication", "token_transfer")
        if not transfer or payload.get("sha256") != transfer["ref"]["sha256"]:
            raise ResearchError(
                "publication_changed", "Configuration changed; retry the token exchange"
            )
        return node._read_chunk("publications", payload)
    join = node.join_info(grant=node.key.envelope(grant))
    ref = node._publication_transfer()
    node.store.put_local("publication","token_transfer",{"version":join["publication_sha256"],"ref":ref})
    return {"join": join, "transfer": ref}


async def redeem(token, node_id, key, *, lan=False, transport=None):
    """Fetch current signed config over the same authenticated iroh link used at runtime."""
    args = decode(token)
    route = (
        {"relay_profile": "disabled", "address_lookup": "disabled"}
        if lan
        else args["route"]
    )
    transport = transport or IrohTransport(key.secret, route)

    async def reject(*unused):
        raise ResearchError("not_member", "Bootstrap client does not serve requests")

    async def request(method, payload):
        message = key.envelope(
            {
                "project_id": args["project"],
                "sender": node_id,
                "protocol": PROTOCOL,
                "method": method,
                "contact": transport.contact(),
                "payload": {**payload, "secret": args["secret"]},
            }
        )
        body = verify(
            await transport.request(args["contact"], message),
            args["contact"]["public_key"],
        )
        if (
            body.get("project_id") != args["project"]
            or body.get("sender") != args["issuer"]
        ):
            raise ResearchError(
                "peer_identity", "Token exchange returned another project or issuer"
            )
        if "error" in body:
            e = body["error"]
            raise ResearchError(e["code"], e["message"])
        return body["result"]

    try:
        await transport.start(reject)
        response = await request("redeem_join_token", {})
        ref, info = response["transfer"], response["join"]
        size = ref.get("size")
        if type(size) is not int or not 0 < size <= MAX_PACKAGE_BYTES:
            raise ResearchError("invalid_transfer", "Invalid token publication size")
        data = bytearray()
        while len(data) < size:
            amount = min(CHUNK, size - len(data))
            part = await request(
                "join_token_chunk",
                {"sha256": ref["sha256"], "offset": len(data), "size": amount},
            )
            raw = unb64(part["data"])
            if (
                part["offset"] != len(data)
                or len(raw) != amount
                or digest(raw) != part["sha256"]
            ):
                raise ResearchError(
                    "invalid_chunk", "Incomplete token publication transfer"
                )
            data.extend(raw)
        if (
            digest(bytes(data)) != ref["sha256"]
            or info["publisher"] != args["contact"]["public_key"]
        ):
            raise ResearchError(
                "publication_mismatch", "Token publication or publisher differs"
            )
        info["publication"] = json.loads(data)
        return info
    finally:
        await transport.close()


async def join_with_token(token, destination, *, node_id, **options):
    from cordate.scaffold import (
        _empty_destination,
        join_project,
        write_private_json,
    )

    from cordate.network_card import require
    fields=dict(options.get("node_profile") or {})
    for k in ("display_name","owner_name","owner_email"):
        if options.get(k) is not None:
            fields[k]=options[k]
    options["node_profile"]=require(supplied=fields,remember=False)
    endpoint = options.pop("endpoint_key", None)
    _empty_destination(destination)
    key = SigningKey.load(Path(endpoint).expanduser()) if endpoint else SigningKey()
    info = await redeem(token, node_id, key, lan=options.get("lan", False))
    with tempfile.TemporaryDirectory(prefix="research-token-") as tmp:
        base = Path(tmp)
        secret = base / "endpoint.key"
        with os.fdopen(
            os.open(secret, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb"
        ) as stream:
            stream.write(key.secret)
        path = write_private_json(base / "join.json", info)
        return join_project(
            path, destination, node_id=node_id, endpoint_key=secret, **options
        )
