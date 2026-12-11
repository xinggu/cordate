#!/usr/bin/env python3
"""Run source tests; optionally save a compact reproducible verification record."""

from __future__ import annotations
import argparse
from collections import Counter
from datetime import datetime, timezone
import importlib.metadata
import json
from pathlib import Path
import platform
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "executors" / "src"),
    str(ROOT / "profiles" / "src"),
]


class RecordedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.module_counts = Counter()

    def startTest(self, test):
        self.module_counts[test.id().split(".")[0]] += 1
        super().startTest(test)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pattern", nargs="?", default="test_*.py")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    suite = unittest.defaultTestLoader.discover(
        str(ROOT / "tests"), pattern=args.pattern
    )
    started = time.monotonic()
    result = unittest.TextTestRunner(verbosity=2, resultclass=RecordedResult).run(suite)
    if args.report:
        dependencies = {}
        for name in (
            "PyYAML",
            "cryptography",
            "fastapi",
            "uvicorn",
            "httpx",
            "mcp",
            "iroh",
            "pydantic",
            "deepseek-harness-sdk",
        ):
            try:
                dependencies[name] = importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                pass
        report = {
            "format": "cordate-verification/1",
            "version": "0.21.0",
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "python": platform.python_version(),
            "platform": platform.system(),
            "command": "python scripts/run_tests.py " + args.pattern,
            "tests_run": result.testsRun,
            "successful": result.wasSuccessful(),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "modules": dict(sorted(result.module_counts.items())),
            "skipped": [
                {"test": test.id(), "reason": reason} for test, reason in result.skipped
            ],
            "failures": [test.id() for test, _ in result.failures],
            "errors": [test.id() for test, _ in result.errors],
            "dependencies": dependencies,
            "live_provider_inference_tested": False,
            "cross_internet_nat_tested": False,
            "desktop_host_automation_tested": False,
        }
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
