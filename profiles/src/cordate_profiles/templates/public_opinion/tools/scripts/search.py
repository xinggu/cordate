"""SearXNG retrieval only: no state storage, research scheduler or citation policy."""

import json
import os
from urllib.parse import urlsplit

import httpx

from cordate.errors import ResearchError


async def searxng_search(arguments, context):
    await context.checkpoint()
    endpoint = os.environ.get("SEARXNG_URL", "")
    if not endpoint:
        raise ResearchError("search_unconfigured", "Set SEARXNG_URL on this node")
    token = os.environ.get("SEARXNG_API_KEY")
    headers = {"Authorization": "Bearer " + token} if token else {}
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            async with client.stream(
                "GET",
                endpoint,
                params={"q": arguments["query"], "format": "json"},
                headers=headers,
            ) as response:
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 4 * 1024 * 1024:
                        raise ValueError("Search response exceeds 4 MiB")
            payload = json.loads(data)
        if not isinstance(payload, dict) or not isinstance(
            payload.get("results"), list
        ):
            raise ValueError("Expected a results array")
        results = []
        for item in payload["results"]:
            if not isinstance(item, dict):
                raise ValueError("Expected result objects")
            url, title, excerpt = (item.get(k, "") for k in ("url", "title", "content"))
            if not all(isinstance(value, str) for value in (url, title, excerpt)):
                raise ValueError("Expected text search fields")
            if urlsplit(url).scheme not in {"https", "http"} or not excerpt.strip():
                continue
            results.append({"url": url, "title": title, "excerpt": excerpt})
            if len(results) >= arguments.get("max_results", 5):
                break
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise ResearchError(
            "search_unavailable",
            "Search failed; this is not evidence of no literature",
            {"reason": type(exc).__name__},
        ) from exc
    await context.checkpoint()
    return {
        "query": arguments["query"],
        "outcome": "success" if results else "empty",
        "results": results,
        "scope": "Search-result excerpts only; full pages were not fetched.",
    }
