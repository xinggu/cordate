"""Official Sign in with ChatGPT for open-source/local apps (November 2026).

Reference: https://developers.openai.com/siwc/token-sharing-open-source/sign-in
Registrations are per issued client and verified subject; host IDs persist. No
credentials are extracted from another application's login files.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from cordate.errors import ResearchError
from .oauth import Credentials

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
TOKEN_URL = ISSUER + "/api/accounts/oauth/token"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
_locks = {}


def _decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def verify_id_token(token, *, jwks, client_id, nonce, access_token, now=None):
    """Strict RS256 verification; an unrecognized algorithm fails closed."""
    now = time.time() if now is None else now
    try:
        head, payload, signature = token.split(".")
        header, claims = json.loads(_decode(head)), json.loads(_decode(payload))
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise ValueError("algorithm")
        keys = [
            k
            for k in jwks["keys"]
            if k.get("kid") == header["kid"]
            and k.get("kty") == "RSA"
            and k.get("use", "sig") == "sig"
            and k.get("alg", "RS256") == "RS256"
        ]
        if len(keys) != 1:
            raise ValueError("key")
        key = keys[0]
        public_key = rsa.RSAPublicNumbers(
            int.from_bytes(_decode(key["e"]), "big"),
            int.from_bytes(_decode(key["n"]), "big"),
        ).public_key()
        public_key.verify(
            _decode(signature),
            (head + "." + payload).encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        if claims.get("iss") != ISSUER:
            raise ValueError("issuer")
        audience = claims.get("aud")
        if audience != client_id and not (
            isinstance(audience, list) and client_id in audience
        ):
            raise ValueError("audience")
        if (
            isinstance(audience, list)
            and len(audience) > 1
            and claims.get("azp") != client_id
        ):
            raise ValueError("authorized party")
        for field in ("exp", "iat"):
            if type(claims.get(field)) not in (int, float):
                raise ValueError("time")
        if claims["exp"] <= now - 5 or claims["iat"] > now + 5:
            raise ValueError("expiry")
        if "nbf" in claims and (
            type(claims["nbf"]) not in (int, float) or claims["nbf"] > now + 5
        ):
            raise ValueError("not before")
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise ValueError("subject")
        if not isinstance(claims.get("nonce"), str) or not secrets.compare_digest(
            claims["nonce"], nonce
        ):
            raise ValueError("nonce")
        if claims.get("at_hash"):
            expected = (
                base64.urlsafe_b64encode(
                    hashlib.sha256(access_token.encode()).digest()[:16]
                )
                .decode()
                .rstrip("=")
            )
            if not secrets.compare_digest(expected, claims["at_hash"]):
                raise ValueError("access token binding")
        return claims
    except (ValueError, KeyError, TypeError, InvalidSignature) as exc:
        raise ResearchError(
            "oidc_validation", "OpenAI ID-token signature or claims are invalid"
        ) from exc


@asynccontextmanager
async def credential_lock(path):
    path = str(Path(path).resolve())
    lock = _locks.setdefault(path, asyncio.Lock())
    async with lock:
        lockfile = open(path + ".lock", "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                lockfile.write(b"0")
                lockfile.flush()
                lockfile.seek(0)
                await asyncio.to_thread(
                    msvcrt.locking, lockfile.fileno(), msvcrt.LK_LOCK, 1
                )
            else:
                import fcntl

                await asyncio.to_thread(fcntl.flock, lockfile.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            if os.name == "nt":
                lockfile.seek(0)
                msvcrt.locking(lockfile.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lockfile.fileno(), fcntl.LOCK_UN)
            lockfile.close()


class SIWCCredentials:
    def __init__(self, config, client):
        self.auth = config.get("options", {}).get("auth", {})
        self.path = Path(self.auth.get("token_file", ""))
        self.client = client

    def available(self):
        if not self.path.is_file():
            return False
        try:
            value = json.loads(self.path.read_text())
            return bool(value.get("access_token") or value.get("refresh_token"))
        except (OSError, ValueError):
            return False

    async def bearer(self):
        if not self.available():
            raise ResearchError(
                "credentials_missing",
                "Continue with ChatGPT to register this app first",
            )
        async with credential_lock(self.path):
            data = json.loads(self.path.read_text())
            if (
                not data.get("subject")
                or data.get("issuer") != ISSUER
                or data.get("client_id") in (None, "dynamic_agent_client")
            ):
                raise ResearchError(
                    "credentials_invalid", "Use a verified SIWC account registration"
                )
            scopes = set(data.get("scope", "").split()) | set(data.get("scopes", []))
            if "chatgpt.tokens.use.direct" not in scopes:
                raise ResearchError(
                    "plan_permission_missing",
                    "ChatGPT plan usage has not been authorized",
                )
            if data.get("expires_at", 0) <= time.time() + 30:
                if not data.get("refresh_token"):
                    raise ResearchError(
                        "credentials_expired",
                        "Sign in again to renew this registration",
                    )
                response = await self.client.post(
                    TOKEN_URL,
                    data={
                        "grant_type": "refresh_token",
                        "client_id": data["client_id"],
                        "refresh_token": data["refresh_token"],
                        "resource": RESOURCE,
                    },
                )
                if response.is_error:
                    raise ResearchError(
                        "oauth_refresh_failed",
                        "SIWC refresh failed; credentials were retained",
                        {"http_status": response.status_code},
                    )
                tokens = response.json()
                if not tokens.get("access_token") or not tokens.get("refresh_token"):
                    raise ResearchError(
                        "oauth_refresh_failed",
                        "Provider omitted the rotating token pair",
                    )
                data.update(tokens)
                if "scope" in tokens:
                    data["scopes"] = tokens["scope"].split()
                if "chatgpt.tokens.use.direct" not in data.get("scopes", []):
                    raise ResearchError(
                        "plan_permission_missing",
                        "Refreshed grant does not permit ChatGPT plan usage",
                    )
                Credentials.save_tokens(self.path, data)
            if (
                not isinstance(data.get("access_token"), str)
                or not data["access_token"]
            ):
                raise ResearchError(
                    "credentials_missing", "Sign in again to authorize this account"
                )
            return data["access_token"]


class SIWCAuth:
    def __init__(self, directory, *, app_name="Research Agent Framework"):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.app_name = app_name
        host = self.directory / "host.json"
        if not host.exists():
            try:
                fd = os.open(host, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump({"ext_agent_host_id": "urn:uuid:" + str(uuid.uuid4())}, f)
            except FileExistsError:
                pass
        self.host_id = json.loads(host.read_text())["ext_agent_host_id"]

    def accounts(self):
        values = []
        for path in sorted(self.directory.glob("account-*.json")):
            value = json.loads(path.read_text())
            values.append(
                {
                    k: value.get(k)
                    for k in ("account_id", "email", "subject", "client_id")
                }
            )
        return values

    def begin(self, redirect_uri, *, account_id=None):
        parsed = urlsplit(redirect_uri)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.path != "/auth/callback"
            or not parsed.port
        ):
            raise ResearchError(
                "oauth_callback", "Use http://127.0.0.1:<port>/auth/callback"
            )
        selected = None
        if account_id:
            if (
                not all(c in "0123456789abcdef" for c in account_id)
                or len(account_id) != 32
            ):
                raise ResearchError("oauth_account", "Unknown saved account")
            selected = json.loads(
                (self.directory / ("account-" + account_id + ".json")).read_text()
            )
        verifier = secrets.token_urlsafe(48)
        pending_id, state, nonce = (
            secrets.token_hex(16),
            secrets.token_urlsafe(24),
            secrets.token_urlsafe(24),
        )
        pending = {
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "created_at": time.time(),
            "client_id": selected["client_id"] if selected else "dynamic_agent_client",
            "selected_subject": selected["subject"] if selected else None,
        }
        Credentials.save_tokens(
            self.directory / ("pending-" + pending_id + ".json"), pending
        )
        query = {
            "client_id": pending["client_id"],
            "ext_agent_host_id": self.host_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": SCOPES,
            "resource": RESOURCE,
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode()).digest()
            )
            .decode()
            .rstrip("="),
        }
        if selected:
            if selected.get("id_token"):
                query["id_token_hint"] = selected["id_token"]
            if selected.get("email"):
                query["login_hint"] = selected["email"]
        else:
            query["agent_name_hint"] = self.app_name
        return {
            "pending_id": pending_id,
            "authorization_url": ISSUER + "/api/accounts/authorize?" + urlencode(query),
        }

    async def complete(self, pending_id, callback, *, client):
        if len(pending_id) != 32 or any(
            c not in "0123456789abcdef" for c in pending_id
        ):
            raise ResearchError("oauth_state", "Invalid pending authorization")
        path = self.directory / ("pending-" + pending_id + ".json")
        async with credential_lock(path):
            if not path.is_file():
                raise ResearchError(
                    "oauth_state", "Authorization was already consumed or never created"
                )
            pending = json.loads(path.read_text())
            if time.time() - pending["created_at"] > 600:
                raise ResearchError("oauth_state", "Authorization attempt expired")
            if not secrets.compare_digest(callback.get("state", ""), pending["state"]):
                raise ResearchError("oauth_state", "Authorization state mismatch")
            path.unlink()  # One-time callback consumption before any token request.
        if callback.get("error"):
            raise ResearchError("oauth_denied", "Authorization was not granted")
        issued = callback.get("client_id", pending["client_id"])
        if (
            issued == "dynamic_agent_client"
            or not isinstance(issued, str)
            or not issued
        ):
            raise ResearchError(
                "oauth_registration",
                "New registration did not return an issued client ID",
            )
        if (
            pending["client_id"] != "dynamic_agent_client"
            and issued != pending["client_id"]
        ):
            raise ResearchError(
                "oauth_registration", "Returning account changed client registration"
            )
        if not callback.get("code"):
            raise ResearchError(
                "oauth_registration", "Callback did not contain an authorization code"
            )
        response = await client.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": issued,
                "code": callback["code"],
                "code_verifier": pending["verifier"],
                "redirect_uri": pending["redirect_uri"],
                "resource": RESOURCE,
            },
        )
        if response.is_error:
            raise ResearchError(
                "oauth_exchange_failed",
                "SIWC authorization exchange failed",
                {"http_status": response.status_code},
            )
        tokens = response.json()
        if not tokens.get("access_token") or not tokens.get("refresh_token"):
            raise ResearchError(
                "oauth_exchange_failed", "SIWC did not return the required token pair"
            )
        discovery = await client.get(ISSUER + "/.well-known/openid-configuration")
        discovery.raise_for_status()
        metadata = discovery.json()
        if (
            metadata.get("issuer") != ISSUER
            or urlsplit(metadata["jwks_uri"]).netloc != "auth.openai.com"
            or urlsplit(metadata["jwks_uri"]).scheme != "https"
        ):
            raise ResearchError("oidc_metadata", "Unexpected OpenAI discovery metadata")
        keys = await client.get(metadata["jwks_uri"])
        keys.raise_for_status()
        claims = verify_id_token(
            tokens.get("id_token", ""),
            jwks=keys.json(),
            client_id=issued,
            nonce=pending["nonce"],
            access_token=tokens.get("access_token", ""),
        )
        if pending["selected_subject"] and claims["sub"] != pending["selected_subject"]:
            raise ResearchError(
                "oauth_account", "Reauthorization returned another account"
            )
        if "chatgpt.tokens.use.direct" not in tokens.get("scope", "").split():
            raise ResearchError(
                "plan_permission_missing",
                "Identity login succeeded but ChatGPT plan use was not granted",
            )
        account_id = hashlib.sha256(
            (issued + "\0" + claims["sub"]).encode()
        ).hexdigest()[:32]
        value = {
            **tokens,
            "issuer": ISSUER,
            "subject": claims["sub"],
            "email": claims.get("email"),
            "client_id": issued,
            "ext_agent_host_id": self.host_id,
            "account_id": account_id,
            "scopes": tokens["scope"].split(),
        }
        destination = self.directory / ("account-" + account_id + ".json")
        Credentials.save_tokens(destination, value)
        return {
            "account_id": account_id,
            "email": claims.get("email"),
            "credential_file": str(destination),
        }

    async def sign_out(self, account_id, *, client):
        """Clear the selected account locally, retaining its issued registration.

        Revocation is best-effort and reported separately; a failed remote request
        is never described as a server-side logout.
        """
        if len(account_id) != 32 or any(
            c not in "0123456789abcdef" for c in account_id
        ):
            raise ResearchError("oauth_account", "Unknown saved account")
        path = self.directory / ("account-" + account_id + ".json")
        async with credential_lock(path):
            if not path.is_file():
                raise ResearchError("oauth_account", "Unknown saved account")
            account = json.loads(path.read_text())
            revoked = False
            if account.get("refresh_token"):
                try:
                    discovery = await client.get(
                        ISSUER + "/.well-known/openid-configuration"
                    )
                    discovery.raise_for_status()
                    endpoint = discovery.json().get("revocation_endpoint", "")
                    parsed = urlsplit(endpoint)
                    if parsed.scheme != "https" or parsed.netloc != "auth.openai.com":
                        raise ResearchError(
                            "oidc_metadata", "Unexpected OpenAI revocation endpoint"
                        )
                    response = await client.post(
                        endpoint,
                        data={
                            "client_id": account["client_id"],
                            "token": account["refresh_token"],
                            "token_type_hint": "refresh_token",
                        },
                    )
                    revoked = not response.is_error
                except (httpx.HTTPError, ResearchError, ValueError):
                    pass
            for key in (
                "access_token",
                "refresh_token",
                "id_token",
                "expires_in",
                "expires_at",
                "scope",
                "scopes",
            ):
                account.pop(key, None)
            Credentials.save_tokens(path, account)
            return {
                "account_id": account_id,
                "local_signed_out": True,
                "remote_revoked": revoked,
            }

    async def login(self, *, port=0, account_id=None, on_authorize=None, timeout=600):
        """Start loopback callback before asking the caller to open its browser."""
        loop = asyncio.get_running_loop()
        arrived = loop.create_future()

        async def callback(reader, writer):
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
                target = head.decode("ascii").split(" ")[1]
                parsed = urlsplit(target)
                if parsed.path != "/auth/callback":
                    raise ValueError("path")
                values = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                if values.get("state") != expected_state:
                    raise ValueError("state")
                if not arrived.done():
                    arrived.set_result(values)
                body = b"Authorization received. Return to Research Agent Framework."
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )
                await writer.drain()
            except (ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                writer.write(
                    b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
                )
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(callback, "127.0.0.1", port, limit=16384)
        actual_port = server.sockets[0].getsockname()[1]
        pending = self.begin(
            f"http://127.0.0.1:{actual_port}/auth/callback", account_id=account_id
        )
        expected_state = json.loads(
            (
                self.directory / ("pending-" + pending["pending_id"] + ".json")
            ).read_text()
        )["state"]
        try:
            if on_authorize:
                result = on_authorize(pending["authorization_url"])
                if asyncio.iscoroutine(result):
                    await result
            else:
                import webbrowser

                await asyncio.to_thread(webbrowser.open, pending["authorization_url"])
            values = await asyncio.wait_for(arrived, timeout)
            async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                return await self.complete(pending["pending_id"], values, client=client)
        finally:
            server.close()
            await server.wait_closed()
