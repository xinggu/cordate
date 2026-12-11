"""Identify the owner and client application of a direct macOS browser connection."""

import asyncio
import secrets
import time
from fastapi import Request
from ..auth import token_hash
from ..errors import ResearchError

import ctypes
import os
from pathlib import Path
import plistlib
import subprocess
import sys


def _endpoint(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


_BROWSER_SIGNATURES = {
    "2DC432GLL2": {"com.openai.codex", "com.openai.chat"},
    "EQHXZ8M8AV": {"com.google.Chrome", "com.google.Chrome.beta", "com.google.Chrome.dev", "com.google.Chrome.canary"},
    "43AQ936H96": {"org.mozilla.firefox", "org.mozilla.nightly", "org.mozilla.firefoxdeveloperedition"},
    "UBF8T346G9": {"com.microsoft.edgemac", "com.microsoft.edgemac.Beta", "com.microsoft.edgemac.Dev"},
    "KL8N8XSYF4": {"com.brave.Browser", "com.brave.Browser.beta", "com.brave.Browser.nightly"},
}


def _browser_process(pid: int) -> bool:
    proc = ctypes.CDLL("/usr/lib/libproc.dylib")
    path = ctypes.create_string_buffer(4096)
    if proc.proc_pidpath(pid, path, len(path)) <= 0:
        return False
    executable = Path(os.fsdecode(path.value))
    # Safari and embedded WebKit views use the system networking service.
    webkit = Path("/System/Library/Frameworks/WebKit.framework/Versions/A/XPCServices/"
                  "com.apple.WebKit.Networking.xpc/Contents/MacOS/com.apple.WebKit.Networking")
    if executable in {webkit, Path("/System/Volumes/Preboot/Cryptexes/OS") / webkit.relative_to("/")}:
        return True
    # Chromium uses helper apps nested inside the containing browser bundle.
    bundles = [parent for parent in executable.parents if parent.suffix == ".app"]
    if not bundles:
        return False
    with (bundles[-1] / "Contents/Info.plist").open("rb") as source:
        info = plistlib.load(source)
    schemes = {scheme for entry in info.get("CFBundleURLTypes", [])
               for scheme in entry.get("CFBundleURLSchemes", [])}
    if not {"http", "https"} <= schemes:
        return False
    # Verify the connecting executable, including browser network helpers. A
    # locally created .app or URL registration alone does not identify a browser.
    identifier = info.get("CFBundleIdentifier", "")
    team = next((team for team, apps in _BROWSER_SIGNATURES.items() if identifier in apps), None)
    if not team:
        return False
    requirement = (f'anchor apple generic and certificate leaf[subject.OU] = "{team}" and '
                   f'(identifier "{identifier}" or identifier "{identifier}.helper")')
    verified = subprocess.run(
        ["/usr/bin/codesign", "--verify", "-R", "=" + requirement, str(executable)],
        capture_output=True, timeout=4,
    )
    return verified.returncode == 0


def is_owner_browser(host: str, client_port: int, server_port: int) -> bool:
    if sys.platform != "darwin" or host not in {"127.0.0.1", "::1"}:
        return False
    expected = _endpoint(host, client_port) + "->" + _endpoint(host, server_port)
    try:
        result = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", f"-iTCP:{client_port}", "-sTCP:ESTABLISHED", "-Fpun"],
            capture_output=True, text=True, timeout=2, check=True,
        )
        pid, uid = None, None
        for line in result.stdout.splitlines():
            if line.startswith("p"):
                pid, uid = int(line[1:]), None
            elif line.startswith("u"):
                uid = int(line[1:])
            elif line == "n" + expected and pid is not None and uid == os.geteuid():
                return _browser_process(pid)
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.SubprocessError):
        pass
    return False


def register_browser_sessions(app, port, check_local_view, verify_browser):
    browser_sessions = {}

    def browser_origin(request):
        check_local_view(request)
        origin = f"{request.url.scheme}://{request.headers['host']}"
        supplied = request.headers.get("origin")
        if (request.headers.get("sec-fetch-site") != "same-origin"
                or (supplied is not None and supplied != origin)
                or (request.method != "GET" and supplied is None)):
            raise ResearchError("unauthorized", "Local browser session requires a same-origin request")
        return origin

    def authorized(request):
        session_id = request.headers.get("x-workbench-session")
        if session_id and len(session_id) <= 128:
            session = browser_sessions.get(token_hash(session_id))
            if session and session[1] > time.monotonic() and browser_origin(request) == session[0]:
                return True
        return False

    @app.post("/api/workbench/session")
    async def open_browser_session(request: Request):
        origin = browser_origin(request)
        if (request.headers.get("x-workbench-client") != "browser"
                or not await asyncio.to_thread(verify_browser, request.client.host, request.client.port, port)):
            raise ResearchError("unauthorized", "Operator authentication required")
        now = time.monotonic()
        for key in [key for key, session in browser_sessions.items() if session[1] <= now]:
            del browser_sessions[key]
        sid = secrets.token_urlsafe(32)
        browser_sessions[token_hash(sid)] = (origin, now + 8 * 3600)
        return {"session": sid}

    @app.delete("/api/workbench/session")
    async def close_browser_session(request: Request):
        browser_origin(request)
        sid = request.headers.get("x-workbench-session", "")
        browser_sessions.pop(token_hash(sid), None)
        return {"closed": True}

    return authorized
