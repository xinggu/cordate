#!/usr/bin/env python3
"""Measure loopback checkpoint distribution and write latency in isolated temporary projects."""

import argparse
import asyncio
import json
import math
from pathlib import Path
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "src")]
from test_network import NetworkTests
from test_state import make_config
from cordate.models import Principal
from cordate.state import SQLiteStore, StateService


def latency(samples):
    ordered = sorted(t * 1000 for t in samples)
    return {
        name: round(ordered[math.ceil(len(ordered) * q) - 1], 2)
        for name, q in (
            ("p50_ms", 0.5),
            ("p95_ms", 0.95),
            ("p99_ms", 0.99),
            ("max_ms", 1),
        )
    }


async def measure(mode, records, writes, interval):
    fixture = NetworkTests()
    await fixture.asyncSetUp()
    try:
        root = Path(fixture.tmp.name) / "a"
        store = SQLiteStore(root / "state.sqlite")
        principal = Principal("test-project", "a", "researcher", "seed-writer")
        try:
            state = StateService(make_config(root, mode=mode), store)
            attachment = b"measurement " * 100000
            ref = state.import_content(
                attachment, "application/octet-stream", principal
            )
            with store.transaction():
                for i in range(records):
                    receipt = await state.call(
                        "append",
                        {
                            "material": "discussion",
                            "entry": {
                                "domain": {"contribution": f"measurement {i}"},
                                **({"content_ref": ref} if i == 0 else {}),
                            },
                        },
                        principal,
                        f"seed-{i}",
                    )
                    assert receipt["status"] == "committed", receipt
        finally:
            store.close()
        a = await fixture.add("a", mode=mode, real=True)
        # B has received one snapshot and can already serve its immutable bytes to C.
        b = await fixture.add("b", a, mode=mode, real=True)
        counts = {
            "checkpoints": {"arbiter": 0, "replica": 0},
            "content": {"arbiter": 0, "replica": 0},
        }

        def counted(node, name):
            read = node._read_chunk

            def chunk(namespace, payload):
                response = read(namespace, payload)
                if namespace in counts:
                    counts[namespace][name] += 1
                return response

            return chunk

        async def write(i, prefix, scheduled):
            await asyncio.sleep(max(0, scheduled - time.perf_counter()))
            receipt = await fixture.write(a, str(i), f"{prefix}-{i}")
            assert receipt["status"] == "committed", receipt
            return time.perf_counter() - scheduled

        with patch.object(
            a, "_read_chunk", side_effect=counted(a, "arbiter")
        ), patch.object(b, "_read_chunk", side_effect=counted(b, "replica")):
            start = time.perf_counter()

            async def join():
                node = await fixture.add("c", a, mode=mode, real=True)
                return node, time.perf_counter()

            async with asyncio.TaskGroup() as group:
                joining = group.create_task(join())
                workers = []
                while not joining.done():
                    scheduled = start + len(workers) * interval
                    delay = scheduled - time.perf_counter()
                    if delay > 0:
                        await asyncio.wait([joining], timeout=delay)
                    if not joining.done():
                        workers.append(
                            group.create_task(write(len(workers), "joining", scheduled))
                        )
                        await asyncio.sleep(0)
                c, finish = joining.result()
                # Include arrivals due during an event-loop stall at the end of the join.
                while start + len(workers) * interval < finish:
                    workers.append(
                        group.create_task(
                            write(
                                len(workers), "joining", start + len(workers) * interval
                            )
                        )
                    )
            concurrent = [task.result() for task in workers]
            elapsed = finish - start
        start = time.perf_counter()
        stable = await asyncio.gather(
            *(write(i, "steady", start + i * interval) for i in range(writes))
        )
        for node in (b, c):
            assert await node.probe()
            assert a._head_summary() == node._head_summary()
            count = node.store.db.execute(
                "SELECT count(*) FROM records WHERE material='discussion' AND owner='shared'"
            ).fetchone()[0]
            assert count == records + len(concurrent) + writes
            assert node.store.operation("seed-0") == a.store.operation("seed-0")
            assert (node.store.content_dir / ref["sha256"]).read_bytes() == attachment
        return {
            "mode": mode,
            "seed_records": records,
            "arrival_interval_ms": interval * 1000,
            "iroh_loopback_nodes": 3,
            "join_seconds": round(elapsed, 3),
            "writes_during_join": len(concurrent),
            "during_join": latency(concurrent),
            "steady_writes": writes,
            "after_join": latency(stable),
            "checkpoint_chunks": counts["checkpoints"],
            "attachment_bytes": len(attachment),
            "attachment_chunks": counts["content"],
            "final_position": a._head_summary()["position"],
            "converged": True,
        }
    finally:
        await fixture.asyncTearDown()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", type=int, default=10000)
    parser.add_argument("--writes", type=int, default=100)
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument(
        "--interval-ms",
        type=int,
        default=50,
        help="fixed write arrival interval, including queuing in response times",
    )
    args = parser.parse_args()
    if min(args.records, args.writes, args.trials, args.interval_ms) < 1:
        parser.error("all parameters must be positive")
    for trial in range(1, args.trials + 1):
        for mode in ("centralized", "decentralized"):
            result = await measure(
                mode, args.records, args.writes, args.interval_ms / 1000
            )
            print(
                json.dumps({"trial": trial, **result}, ensure_ascii=False), flush=True
            )


if __name__ == "__main__":
    asyncio.run(main())
