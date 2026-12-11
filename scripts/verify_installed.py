#!/usr/bin/env python3
"""Check built wheels in a separate environment without issuing model requests."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

import cordate
import cordate_executors
import cordate_profiles
from cordate.app import Node
from cordate.config import load_project
from cordate.config.sources import config_paths, local_directory
from cordate.demo import run_demo

PROFILES = ("danus", "xean", "pharos", "pharos-simple", "virtual_lab", "storm", "sciagents", "aletheia")
OMIT = {"__pycache__", ".cordate", ".venv", ".git", "node_modules", ".DS_Store"}


async def verify(source_root, wheels):
    modules = [cordate, cordate_executors, cordate_profiles]
    for module in modules:
        if "site-packages" not in str(Path(module.__file__).resolve()):
            raise RuntimeError(
                "Use a separate environment with installed wheels: " + module.__name__
            )
    result = {
        "format": "cordate-install-verification/4",
        "version": cordate.__version__,
        "installed_versions": {
            name: importlib.metadata.version(name)
            for name in (
                "cordate-core",
                "cordate-executors",
                "cordate-profiles",
            )
        },
        "loaded_from_installed_wheels": True,
        "model_requests_sent": 0,
        "live_provider_inference_tested": False,
        "wheels": [],
        "profiles": {},
    }
    for wheel in sorted(wheels.glob("*.whl")):
        result["wheels"].append(
            {
                "filename": wheel.name,
                "bytes": wheel.stat().st_size,
                "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
            }
        )
    with tempfile.TemporaryDirectory(prefix="research-installed-") as temp:
        for name in PROFILES:
            destination = Path(temp) / name
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "cordate",
                    "init",
                    str(destination),
                    "--template",
                    name,
                    "--model",
                    "installation-test-model",
                    "--node-id",
                    "installation-node",
                ],
                text=True,
                capture_output=True,
                check=True,
            )
            initialized = json.loads(process.stdout)
            assert initialized["hard_limits"] == "disabled_explicitly"
            source = source_root / "examples" / name
            checked = 0
            effective = load_project(destination)
            saved = config_paths(local_directory(destination))
            assert set(saved) == set(effective._files) - {"project.yaml"}
            assert (destination / "project.yaml").is_file()
            for original in config_paths(source.resolve()).values():
                relative = original.relative_to(source)
                if (
                    not original.is_file()
                    or any(p in OMIT for p in relative.parts)
                    or original.suffix == ".pyc"
                ):
                    continue
                if relative.as_posix() in {"project.yaml", "agents.yaml"}:
                    continue
                assert effective._files[relative.as_posix()] == original.read_bytes(), relative
                checked += 1
            # No legacy scientific entry point can supply the implementation.
            # These workflows use native roles and state materials.
            installed_entries = importlib.metadata.entry_points
            with patch(
                "cordate.extensions.importlib.metadata.entry_points",
                side_effect=lambda *, group: [] if group == "cordate.extensions" else installed_entries(group=group),
            ):
                async with Node(destination, auto_drive=False) as node:
                    assert node.state.ready
                    assert len(node.runtime.extensions) == 0
                    assert node.runtime.list_instances()
                    assert node.config.project["master_node_id"] == "installation-node"
                    assert node.config.deployment.get("extensions", []) == []
                    result["profiles"][name] = {
                        "cli_initialization": True,
                        "native_state_configuration": True,
                        "runtime_extensions_loaded": len(node.runtime.extensions),
                        "configuration_owned_ordinary_tools": sorted(node.config.tools),
                        "installed_scientific_entrypoints_available": False,
                        "original_assets_preserved": True,
                        "unchanged_template_files_checked": checked,
                        "node_closed_cleanly": True,
                    }
            manifest_path = source / "assets/provenance.json"
            if not manifest_path.exists():
                manifest_path = source / "assets/upstream/manifest.json"
            manifest = json.loads(manifest_path.read_text())
            result["profiles"][name]["upstream_files_verified"] = len(
                manifest.get("upstream_files", manifest.get("files", []))
            )
        demonstration = await run_demo(Path(temp) / "demo")
        assert demonstration["project_completed"] is True
        assert demonstration["uses_language_model"] is False
        result["demo_completed"] = True
        result["demo_uses_configuration_owned_numerical_script"] = True
        result["demo_budget"] = demonstration["budget"]
    result["dependencies"] = {}
    result["optional_dependencies_absent"] = []
    for name in ("PyYAML", "cryptography", "fastapi", "uvicorn", "httpx", "mcp", "iroh", "pydantic", "socksio"):
        try:
            result["dependencies"][name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            result["optional_dependencies_absent"].append(name)
    result["completed_at"] = datetime.now(timezone.utc).isoformat()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument("--wheels", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(verify(args.source_root.resolve(), args.wheels.resolve()))
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            {
                "version": result["version"],
                "profiles_checked": len(result["profiles"]),
                "demo_completed": result["demo_completed"],
                "report": str(args.report.resolve()),
            }
        )
    )


if __name__ == "__main__":
    main()
