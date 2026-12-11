#!/usr/bin/env python3
"""Verify archived STORM bytes; this script never participates in research."""

import ast
import hashlib
import json
from pathlib import Path


def verify(root):
    provenance = json.loads((root / "assets/provenance.json").read_text())
    counts = {"files": 0, "prompts": 0, "pure_functions": 0}
    for category in ("files", "prompts"):
        for item in provenance[category]:
            data = (root / item["path"]).read_bytes()
            assert hashlib.sha256(data).hexdigest() == item["sha256"], item["path"]
            counts[category] += 1
    source = (root / "assets/upstream/knowledge_storm/utils.py").read_text()
    lines = source.splitlines(keepends=True)
    cls = next(
        n
        for n in ast.parse(source).body
        if isinstance(n, ast.ClassDef) and n.name == "ArticleTextProcessing"
    )
    functions = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    for item in provenance["pure_functions"]:
        node = functions[item["symbol"].split(".")[-1]]
        start = min([node.lineno] + [d.lineno for d in node.decorator_list]) - 1
        data = "".join(lines[start : node.end_lineno]).encode()
        assert hashlib.sha256(data).hexdigest() == item["sha256"], item["symbol"]
        counts["pure_functions"] += 1
    return {"ok": True, "commit": provenance["commit"], **counts}


if __name__ == "__main__":
    print(json.dumps(verify(Path(__file__).resolve().parents[1]), indent=2))
