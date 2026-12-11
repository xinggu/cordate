"""Read and filter a versioned JSONL export of BettaFish QueryResult records, entirely on the node."""

import heapq
import json
import math
from datetime import date

from cordate.errors import ResearchError
from cordate.shared_folder import io
from cordate.tools.shared_files import source


def inspect_export(path, args):
    start = date.fromisoformat(args["start_date"]) if "start_date" in args else None
    end = date.fromisoformat(args["end_date"]) if "end_date" in args else None
    if start and end and start > end:
        raise ValueError("日期区间错误")
    keys = [k.casefold() for k in args.get("keywords", [])]
    weights = {
        "likes": 1,
        "comments": 5,
        "shares": 10,
        "favorites": 10,
        "coins": 10,
        "views": 0.1,
        "danmaku": 0.5,
    }
    found = scanned = 0
    top = []
    with path.open(encoding="utf-8-sig") as data:
        for line_number, line in enumerate(data, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(
                row.get("title_or_content"), str
            ):
                raise TypeError(f"第 {line_number} 行缺少 title_or_content")
            scanned += 1
            if args.get("platform") and row.get("platform") != args["platform"]:
                continue
            if args.get("comments_only") and row.get("content_type") != "comment":
                continue
            if start or end:
                text_date = row.get("publish_time")
                if not text_date:
                    continue
                when = date.fromisoformat(text_date[:10])
                if (start and when < start) or (end and when > end):
                    continue
            text = (
                row["title_or_content"] + " " + str(row.get("source_keyword") or "")
            ).casefold()
            if keys and not any(key in text for key in keys):
                continue
            found += 1
            score = 0
            if args.get("order") == "hot":
                score = row.get("hotness_score")
                if score is None:
                    metrics = row.get("engagement") or {}
                    score = sum(
                        weight * float(metrics.get(k) or 0)
                        for k, weight in weights.items()
                    )
                if type(score) not in (int, float) or not math.isfinite(score):
                    raise ValueError(f"第 {line_number} 行热度数据错误")
            item = (score, -line_number, row)
            if len(top) < args.get("limit", 20):
                heapq.heappush(top, item)
            elif item[:2] > top[0][:2]:
                heapq.heapreplace(top, item)
    return {
        "scanned": scanned,
        "matched": found,
        "outcome": "success" if found else "empty",
        "records": [
            {"line": -line, "data": row}
            for score, line, row in sorted(top, reverse=True)
        ],
    }


async def search_corpus(args, context):
    path, record = await source(context, args["path"])
    if record["content_ref"]["size"] > 32 * 1024 * 1024:
        raise ResearchError("file_size", "单次读取最多 32 MiB，请按平台或日期分文件")
    try:
        result = await io(inspect_export, path, args)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ResearchError(
            "invalid_corpus", "请核对 JSONL 行结构、互动数值和日期"
        ) from exc
    result["source"] = {"material": "shared_files", "id": record["id"]}
    return result
