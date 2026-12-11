"""Read a bounded passage from a versioned arXiv HTML article."""

from html.parser import HTMLParser
import re

import httpx

from cordate.errors import ResearchError


class ArticleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.article = False
        self.skip_until = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "article":
            self.article = True
        if not self.article or self.skip_until:
            return
        if tag in {"style", "script", "annotation", "nav"}:
            self.skip_until = tag
        elif tag == "math":
            tex = dict(attrs).get("alttext")
            if tex:
                self.parts.append(" $" + tex + "$ ")
                self.skip_until = "math"
        elif tag in {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "section"}:
            self.parts.append("\n")
        elif tag in {"th", "td"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.skip_until == tag:
            self.skip_until = None
        if tag == "article":
            self.article = False

    def handle_data(self, data):
        if self.article and not self.skip_until:
            self.parts.append(data)

    def text(self):
        lines = (" ".join(x.split()) for x in "".join(self.parts).splitlines())
        return "\n".join(line for line in lines if line)


async def read_arxiv(arguments, context):
    paper = arguments["paper_id"]
    if not re.fullmatch(r"(?:[0-9]{4}\.[0-9]{4,5}|[A-Za-z][A-Za-z0-9.-]*/[0-9]{7})v[1-9][0-9]*", paper):
        raise ResearchError("invalid_paper_id", "Provide a versioned arXiv identifier")
    url = "https://arxiv.org/html/" + paper
    await context.checkpoint()
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                if "text/html" not in response.headers.get("content-type", ""):
                    raise ValueError("Expected HTML")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 8 * 1024 * 1024:
                        raise ValueError("HTML exceeds 8 MiB")
        article = ArticleText()
        article.feed(body.decode("utf-8"))
        article.close()
        text = article.text()
        if not text:
            raise ValueError("No readable article")
    except (httpx.HTTPError, ValueError) as exc:
        raise ResearchError("paper_unavailable", "Could not read the versioned arXiv HTML article", {"reason": str(exc)}) from exc
    await context.checkpoint()
    offset = arguments.get("offset", 0)
    if offset > len(text):
        raise ResearchError("invalid_offset", "Offset exceeds the article length")
    excerpt = text[offset:offset + 12000]
    end = offset + len(excerpt)
    return {"url": url, "offset": offset, "text": excerpt, "next_offset": end, "complete": end == len(text)}
