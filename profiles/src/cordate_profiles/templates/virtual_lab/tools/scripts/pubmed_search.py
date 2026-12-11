"""Optional PMC HTTP retrieval only; no meeting scheduler or state persistence.

Adapted from the pinned Virtual Lab retrieval method (MIT). The calling role
stores useful evidence through the framework's native state API.
"""

from __future__ import annotations

import httpx

from cordate.errors import ResearchError


async def search(arguments, context):
    await context.checkpoint()
    query, count = arguments["query"], arguments["num_articles"]
    articles = []
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            result = await client.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
                params={
                    "db": "pmc",
                    "term": query,
                    "retmax": 2 * count,
                    "retmode": "json",
                    "sort": "relevance",
                },
            )
            result.raise_for_status()
            for pmcid in result.json()["esearchresult"]["idlist"]:
                if len(articles) >= count:
                    break
                if not str(pmcid).isdigit():
                    raise ValueError("Invalid PMCID")
                await context.checkpoint()
                article_result = await client.get(
                    "https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/"
                    f"BioC_JSON/PMC{pmcid}/unicode"
                )
                article_result.raise_for_status()
                passages = article_result.json()[0]["documents"][0]["passages"]
                title = next(
                    p["text"]
                    for p in passages
                    if p["infons"]["section_type"] == "TITLE"
                )
                sections = (
                    {"ABSTRACT"}
                    if arguments.get("abstract_only", False)
                    else {"ABSTRACT", "INTRO", "RESULTS", "DISCUSS", "CONCL", "METHODS"}
                )
                paragraphs = [
                    p["text"]
                    for p in passages
                    if p["infons"].get("type") in {"abstract", "paragraph"}
                    and p["infons"].get("section_type") in sections
                ]
                articles.append(
                    {
                        "pmcid": str(pmcid),
                        "title": title,
                        "url": f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{pmcid}/",
                        "text": "\n\n".join(paragraphs),
                    }
                )
    except (
        httpx.HTTPError,
        ValueError,
        KeyError,
        IndexError,
        StopIteration,
        TypeError,
    ) as exc:
        raise ResearchError(
            "virtual_lab_pubmed",
            "PMC retrieval failed; this is not evidence that no articles exist",
            {"error": type(exc).__name__},
        ) from exc
    return {"query": query, "articles": articles}
