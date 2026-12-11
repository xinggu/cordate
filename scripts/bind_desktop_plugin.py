#!/usr/bin/env python3
"""Bind the local macOS research workbench to one running host-mode node."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from urllib.parse import unquote, urlsplit

from cordate.auth import CAPABILITY_NAMES
from cordate.cli import operator_request
from cordate.config import load_project
from cordate.config.sources import workspace_root
from cordate.host import validate_url
from cordate.scaffold import write_private_json
from cordate.spaces import load_spaces, location, private_directory, profile_path
from cordate_executors.driver import create_adapter

BUNDLED_CODEX = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"


async def bind(args):
    import httpx

    root = workspace_root(args.node)
    url = validate_url(args.url).rstrip("/")
    topic, key = location(root)
    parts = urlsplit(url).path.rstrip("/").split("/")
    mounted = len(parts) >= 2 and parts[-2] == "s"
    if mounted:
        selected = unquote(parts[-1])
        catalog = load_spaces(topic)
        if (not catalog or selected not in catalog["profiles"] or selected == catalog["primary"]
                or (root != topic and selected != key)):
            raise ValueError("The mounted URL and local agent configuration do not match")
        root = profile_path(topic, selected)
    private = private_directory(root)
    operator_token = (private_directory(topic) if mounted else private) / "operator.token"
    config = load_project(root)
    target = (
        Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        / "cordate/desktop-plugin.json"
    )
    binary = Path(args.desktop_codex).resolve(strict=True)
    if config.deployment["execution_source"] != "host":
        raise ValueError("Choose a node configured with execution_source: host")
    if args.refresh_capabilities:
        current = json.loads(target.read_text())
        if (
            Path(current["private_directory"]).resolve() != private
            or current["url"] != url
            or Path(current["desktop_codex"]).resolve() != binary
            or current["model"] != args.model
        ):
            raise ValueError("Capability refresh requires the same bound node, model and binary")
    elif target.exists():
        raise ValueError(f"Desktop plugin already bound. Existing binding: {target}")
    async with httpx.AsyncClient(trust_env=False) as client:
        response = await client.get(
            url + "/api/status",
            headers={
                "Authorization": "Bearer "
                + operator_token.read_text().strip()
            },
        )
        response.raise_for_status()
        status = response.json()
        if (status["node_id"], status["project_id"], status["execution_source"], status["version"]) != (
            config.node_id,
            config.project_id,
            "host",
            config.version,
        ):
            raise ValueError("The running node and local project do not match")
    adapter = create_adapter(
        {"kind": "codex", "command": str(binary), "options": {"protocol": "app_server"}}
    )
    try:
        caps = await adapter.preflight(args.model)
        if not all(caps.get(k) for k in ("available", "context_isolation", "tools")):
            raise ValueError("Desktop backend did not pass tool and isolation checks")
        capabilities = {k: v for k, v in caps.items() if k in CAPABILITY_NAMES or k == "reasoning_efforts"}
        capabilities["models"] = [args.model]
        registration = private / "desktop-host.json"
        if args.refresh_capabilities:
            identity = json.loads(registration.read_text())
            await operator_request(
                url, operator_token,
                f"/api/hosts/{identity['host_id']}/capabilities",
                {"capabilities": capabilities},
            )
            print(f"Refreshed capabilities for {identity['host_id']}")
            return
        if registration.exists():
            raise ValueError(f"Host registration already exists: {registration}")
        result = await operator_request(
            url,
            operator_token,
            "/api/hosts",
            {
                "name": "mac-desktop-plugin",
                "model": args.model,
                "capabilities": capabilities,
            },
        )
        write_private_json(registration, result)
        write_private_json(
            target,
            {
                "python": sys.executable,
                "url": url,
                "private_directory": str(private),
                "desktop_codex": str(binary),
                "model": args.model,
            },
        )
        from cordate.desktop_plugin import ensure_scheduler

        ensure_scheduler(target)
        print(
            f"Bound {config.node_id} to the Research Node plugin ({result['host_id']})."
        )
    finally:
        await adapter.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("node", type=Path)
    parser.add_argument("--url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--refresh-capabilities", action="store_true")
    parser.add_argument("--desktop-codex", default=BUNDLED_CODEX)
    asyncio.run(bind(parser.parse_args()))
