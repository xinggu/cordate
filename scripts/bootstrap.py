#!/usr/bin/env python3
"""Create an isolated environment and install the requested framework parts."""

from __future__ import annotations
import argparse
import os
from pathlib import Path
import subprocess
import sys
import venv


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--core-only",
        action="store_true",
        help="Install core only, without executors, web, MCP or iroh",
    )
    parser.add_argument(
        "--host-only",
        action="store_true",
        help="Install web and host bridge, without executors or iroh",
    )
    parser.add_argument("--venv", type=Path)
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("Python 3.11 or later is required")
    if args.core_only and args.host_only:
        parser.error("Choose at most one of --core-only and --host-only")
    root = Path(__file__).resolve().parents[1]
    target = (args.venv or root / ".venv").resolve()
    if not target.exists():
        venv.EnvBuilder(with_pip=True).create(target)
    python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    features = "" if args.core_only else "[web,host]" if args.host_only else "[all]"
    subprocess.run(
        [str(python), "-m", "pip", "install", "-e", str(root) + features], check=True
    )
    if not args.core_only and not args.host_only:
        subprocess.run(
            [str(python), "-m", "pip", "install", "-e", str(root / "executors")],
            check=True,
        )
    if not args.core_only and (root / "profiles" / "pyproject.toml").exists():
        subprocess.run(
            [str(python), "-m", "pip", "install", "-e", str(root / "profiles")],
            check=True,
        )
    if not args.core_only:
        subprocess.run([str(python),"-c","from cordate.config.workbench import remember_interpreter; remember_interpreter()"],check=True)
    print("Installed. Run:")
    print(
        f'  "{python}" -m cordate demo --workspace "{root / "workspace" / "demo"}"'
    )
    if not args.core_only:
        print(f'  "{python}" -m cordate run "{root / "workspace" / "demo"}"')


if __name__ == "__main__":
    main()
