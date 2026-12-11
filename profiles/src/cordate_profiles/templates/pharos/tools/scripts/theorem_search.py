"""Optional mathematical literature search; no research-state storage or policy."""

import os
import httpx
from cordate.errors import ResearchError


async def search_arxiv_theorems(arguments, context):
    await context.checkpoint()
    endpoint = os.getenv("MATLAS_URL")
    if not endpoint:
        raise ResearchError(
            "matlas_unconfigured", "Set MATLAS_URL to the theorem-search endpoint"
        )
    query = arguments["query"].strip()
    if not query:
        raise ResearchError("empty_query", "Provide a nonempty mathematical statement")
    payload = {
        "query": query,
        "task": "Given a math statement, retrieve useful references, such as theorems, lemmas, and definitions, that are useful for solving the given problem.",
        "num_results": arguments.get("num_results", 10),
    }
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            response = await client.post(endpoint, json=payload, headers={"Accept": "application/json", "User-Agent": "cordate/0.21 mathematical-literature-retrieval"})
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, list) or any(
            not isinstance(item, dict) for item in data
        ):
            raise ValueError("Expected a JSON list of theorem records")
        results = [
            {
                key: str(item.get(key, ""))
                for key in ("title", "theorem", "arxiv_id", "theorem_id")
            }
            for item in data
        ]
    except (httpx.HTTPError, ValueError) as exc:
        raise ResearchError(
            "matlas_unavailable",
            "The theorem search did not return usable evidence",
            {"reason": type(exc).__name__},
        ) from exc
    await context.checkpoint()
    return {"query": query, "count": len(results), "results": results}
