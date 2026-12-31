#!/usr/bin/env python3
"""Mirror reviewed example configurations into the optional profile wheel."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ("danus", "xean", "pharos", "pharos-simple", "virtual_lab", "storm", "sciagents", "aletheia", "software_team", "film_crew", "public_opinion", "paper-simplification", "paper-handoffs")
OMIT = {"__pycache__", ".cordate", ".venv", ".git", "node_modules", ".DS_Store"}


def files(root):
    result = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if any(part in OMIT for part in relative.parts) or path.suffix == ".pyc":
            continue
        if path.is_symlink():
            raise ValueError("A reference template must not include symbolic links")
        if path.is_file():
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    for name in PROFILES:
        source = ROOT / "examples" / name
        target = ROOT / "profiles/src/cordate_profiles/templates" / name
        expected = files(source)
        if not expected:
            raise ValueError("The source template is missing: " + name)
        if not args.check:
            if target.exists():
                shutil.rmtree(target)
            for relative in expected:
                path = target / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / relative, path)
        if files(target) != expected:
            raise ValueError("The bundled template differs from examples/" + name)
        print(name + ": " + str(len(expected)) + " files match")


if __name__ == "__main__":
    main()
