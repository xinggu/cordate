"""Explicit API-key or authorized OAuth credentials; no subscription-token scraping.

OAuth endpoints/client registration must belong to an API provider that authorizes
the caller to use that grant. Official ChatGPT plan sign-in has a separate SIWC
implementation and its own inference restrictions in siwc.py.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from cordate.errors import ResearchError


def _secure_url(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    ):
        raise ResearchError(
            "auth_configuration",
            "Authentication endpoints require HTTPS (or loopback for local tests)",
        )
    return url


class Credentials:
    def __init__(self, config, client):
        self.config, self.client = config, client
        self.auth = config.get("options", {}).get("auth", {"type": "api_key"})

    def available(self):
        if self.auth.get("type", "api_key") == "api_key":
            return bool(
                os.environ.get(self.config.get("api_key_env", "OPENAI_API_KEY"))
            )
        if self.auth.get("type") != "oauth":
            return False
        return bool(os.environ.get(self.auth.get("access_token_env", ""))) or bool(
            self.auth.get("token_file") and Path(self.auth["token_file"]).is_file()
        )

    async def bearer(self):
        kind = self.auth.get("type", "api_key")
        if kind == "api_key":
            token = os.environ.get(self.config.get("api_key_env", "OPENAI_API_KEY"))
        elif kind == "oauth":
            token = os.environ.get(self.auth.get("access_token_env", ""))
            if not token:
                path = Path(self.auth.get("token_file", ""))
                if not path.is_file():
                    raise ResearchError(
                        "credentials_missing", "OAuth token file is unavailable"
                    )
                data = json.loads(path.read_text())
                if data.get("expires_at", float("inf")) <= time.time() + 30:
                    if not data.get("refresh_token") or not self.auth.get("token_url"):
                        raise ResearchError(
                            "credentials_expired",
                            "Refresh or sign in through the configured provider",
                        )
                    form = {
                        "grant_type": "refresh_token",
                        "refresh_token": data["refresh_token"],
                        "client_id": self.auth["client_id"],
                    }
                    secret = os.environ.get(self.auth.get("client_secret_env", ""))
                    if secret:
                        form["client_secret"] = secret
                    response = await self.client.post(
                        _secure_url(self.auth["token_url"]), data=form
                    )
                    if response.is_error:
                        raise ResearchError(
                            "oauth_refresh_failed",
                            "Provider rejected OAuth refresh",
                            {"http_status": response.status_code},
                        )
                    refreshed = response.json()
                    refreshed.setdefault("refresh_token", data["refresh_token"])
                    self.save_tokens(path, refreshed)
                    data = refreshed
                token = data.get("access_token")
        else:
            raise ResearchError("auth_configuration", "Unknown authentication type")
        if not token:
            raise ResearchError(
                "credentials_missing", "No authorized API credential was provided"
            )
        return token

    @staticmethod
    def save_tokens(path, tokens):
        value = dict(tokens)
        if value.get("expires_in") is not None:
            value["expires_at"] = time.time() + float(value["expires_in"])
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + "." + secrets.token_hex(8))
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(value, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)


def begin_oauth(auth):
    """Return URL plus private PKCE state; caller handles the local redirect."""
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(24)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    params = {
        "response_type": "code",
        "client_id": auth["client_id"],
        "redirect_uri": auth["redirect_uri"],
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if auth.get("scope"):
        params["scope"] = auth["scope"]
    separator = "&" if "?" in auth["authorization_url"] else "?"
    return {
        "url": _secure_url(auth["authorization_url"]) + separator + urlencode(params),
        "state": state,
        "verifier": verifier,
    }


async def complete_oauth(auth, pending, *, code, state, client):
    if not secrets.compare_digest(pending["state"], state):
        raise ResearchError("oauth_state", "OAuth state mismatch")
    form = {
        "grant_type": "authorization_code",
        "client_id": auth["client_id"],
        "redirect_uri": auth["redirect_uri"],
        "code": code,
        "code_verifier": pending["verifier"],
    }
    secret = os.environ.get(auth.get("client_secret_env", ""))
    if secret:
        form["client_secret"] = secret
    response = await client.post(_secure_url(auth["token_url"]), data=form)
    if response.is_error:
        raise ResearchError(
            "oauth_exchange_failed",
            "Provider rejected the authorization code",
            {"http_status": response.status_code},
        )
    tokens = response.json()
    if not tokens.get("access_token"):
        raise ResearchError(
            "oauth_exchange_failed", "Provider returned no access token"
        )
    Credentials.save_tokens(auth["token_file"], tokens)
    return {"authenticated": True, "expires_in": tokens.get("expires_in")}
