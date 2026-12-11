"""Query the configured public search services. Keep evidence selection and reporting in native state."""

import json
import os
from datetime import date

import httpx

from cordate.errors import ResearchError


async def request(context, endpoint, key_name, payload):
    key = os.environ.get(key_name)
    if not key:
        raise ResearchError("search_unconfigured", f"本节点需要配置 {key_name}")
    await context.checkpoint()
    async with httpx.AsyncClient(timeout=40) as client, client.stream(
        "POST", endpoint, headers={"Authorization": "Bearer " + key}, json=payload
    ) as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > 4 * 1024 * 1024:
                raise ResearchError(
                    "invalid_result", "检索响应超过 4 MiB，请缩小查询范围"
                )
    answer = json.loads(data)
    if not isinstance(answer, dict):
        raise ResearchError("invalid_result", "检索服务返回了无法识别的结果")
    return answer


async def news_search(args, context):
    mode = args.get("mode", "basic")
    payload = {
        "query": args["query"],
        "topic": "news",
        "max_results": args.get("limit", 7),
    }
    if mode == "deep":
        payload.update(
            search_depth="advanced",
            include_answer="advanced",
            max_results=args.get("limit", 20),
        )
    if mode in ("day", "week"):
        payload["time_range"] = mode
    if mode == "images":
        payload.update(include_images=True, include_image_descriptions=True)
    if mode == "dates" or "start_date" in args or "end_date" in args:
        try:
            if mode != "dates" or date.fromisoformat(
                args["start_date"]
            ) > date.fromisoformat(args["end_date"]):
                raise ValueError
        except (ValueError, KeyError) as exc:
            raise ResearchError(
                "invalid_window", "日期检索需提供有效的起止日期"
            ) from exc
        payload.update(start_date=args["start_date"], end_date=args["end_date"])
    data = await request(
        context, "https://api.tavily.com/search", "TAVILY_API_KEY", payload
    )
    if not isinstance(data.get("results"), list) or not isinstance(
        data.get("images", []), list
    ):
        raise ResearchError("invalid_result", "新闻检索缺少结果列表")
    return {
        "query": args["query"],
        "results": data["results"][: payload["max_results"]],
        "images": data.get("images", [])[: payload["max_results"]],
        "provider_summary": data.get("answer"),
        "outcome": "success" if data["results"] or data.get("images") else "empty",
    }


async def media_search(args, context):
    mode = args.get("mode", "all")
    payload = {
        "query": args["query"],
        "answer": mode != "web",
        "stream": False,
        "count": args.get("limit", 5 if mode == "cards" else 10),
    }
    if mode in ("day", "week"):
        payload["freshness"] = {"day": "oneDay", "week": "oneWeek"}[mode]
    data = await request(
        context, "https://api.bocha.cn/v1/ai-search", "BOCHA_API_KEY", payload
    )
    if data.get("code") != 200 or not isinstance(data.get("messages"), list):
        raise ResearchError("search_failed", "媒体检索服务未返回成功结果")
    sources = []
    summary = None
    for message in data["messages"]:
        if message.get("role") != "assistant":
            continue
        if message.get("type") == "answer":
            summary = message.get("content")
        if message.get("type") == "source":
            content = message.get("content")
            if isinstance(content, str):
                try:
                    content = json.loads(content)
                except ValueError:
                    pass
            sources.append({"kind": message.get("content_type"), "content": content})
    return {
        "query": args["query"],
        "sources": sources[: payload["count"]],
        "provider_summary": summary,
        "outcome": "success" if sources else "empty",
    }
