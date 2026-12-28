#!/usr/bin/env python3
"""Package only source, examples, documentation and tests; exclude runtime data."""

from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DIRECTORIES = ("src", "executors", "profiles", "examples", "docs", "scripts", "tests", "plugins", "assets")
TOP_FILES = (
    ".agents/plugins/marketplace.json",
    "plugins/cordate-workbench/bin/start",
    "README.md",
    "README.en.md",
    "LICENSE",
    "AGENTS.md",
    "IMPLEMENTATION_CONTRACT.md",
    "pyproject.toml",
    ".gitignore",
    "requirements-tested.txt",
)
SUFFIXES = {
    ".py",
    ".md",
    ".yaml",
    ".yml",
    ".toml",
    ".txt",
    ".json",
    ".html",
    ".css",
    ".js",
    ".csv",
    ".bib",
    ".mjs",
    ".ts",
    ".cff",
    ".template",
    ".tex",
    ".ipynb",
    ".png",
}
EXCLUDE = {
    "__pycache__",
    ".venv",
    ".git",
    ".cordate",
    "build",
    "dist",
    "node_modules",
    "runtime-demo-check",
}


def source_files():
    files = {ROOT / name for name in TOP_FILES if (ROOT / name).is_file()}
    for name in DIRECTORIES:
        for path in (ROOT / name).rglob("*"):
            parts = path.relative_to(ROOT).parts
            if any(part in EXCLUDE or part.endswith(".egg-info") for part in parts):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix in SUFFIXES or path.name in {"LICENSE", "NOTICE", "COPYING"}:
                files.add(path)
    return sorted(files)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT.parent / "cordate-v0.21.0.zip",
    )
    args = parser.parse_args()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    files = source_files()
    manifest = {"format": "cordate-source/1", "version": "0.21.0", "files": []}
    with zipfile.ZipFile(
        output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as archive:
        for path in files:
            relative = path.relative_to(ROOT).as_posix()
            data = path.read_bytes()
            info = zipfile.ZipInfo.from_file(path, "cordate/" + relative)
            archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
            manifest["files"].append(
                {
                    "path": relative,
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
        archive.writestr(
            "cordate/source-manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        )
    with zipfile.ZipFile(output) as archive:
        if archive.testzip() is not None:
            raise RuntimeError("ZIP integrity verification failed")
    print(
        json.dumps(
            {
                "path": str(output),
                "files": len(files) + 1,
                "bytes": output.stat().st_size,
                "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
