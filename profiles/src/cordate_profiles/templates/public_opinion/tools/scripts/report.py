"""Render a reviewed Markdown attachment into a self-contained report, optionally print it locally."""

import asyncio
import base64
import shutil
import tempfile
from html import escape
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from cordate.errors import ResearchError
from cordate.shared_folder import io
from cordate.tools.shared_files import save, source


def chrome_path():
    for name in (
        "chromium",
        "chromium-browser",
        "google-chrome",
        "chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ):
        if path := shutil.which(name):
            return path
    raise ResearchError(
        "report_unconfigured", "请在报告节点安装 Chrome 或 Chromium 以打印 PDF"
    )


async def export_report(args, context):
    try:
        from markdown_it import MarkdownIt
    except ImportError as exc:
        raise ResearchError(
            "report_unconfigured", "请在节点安装 cordate-profiles[report]"
        ) from exc
    output = Path(args["output"])
    if output.suffix.lower() not in {".pdf", ".html"}:
        raise ResearchError("invalid_path", "报告输出需为 HTML 或 PDF")
    file, record = await source(context, args["source"])
    if record["content_ref"]["size"] > 1024 * 1024:
        raise ResearchError("file_size", "单份报告源文件上限为 1 MiB")
    parser = MarkdownIt("commonmark", {"html": False}).enable("table")
    blocks = parser.parse(await io(file.read_text, "utf-8"))
    inputs = [{"material": "shared_files", "id": record["id"]}]
    images = {}
    image_bytes = 0
    for block in blocks:
        for token in block.children or []:
            if token.type != "image":
                continue
            uri = urlsplit(token.attrGet("src") or "")
            if uri.scheme or uri.netloc:
                # Cite remote images as text without retrieving them on the rendering node.
                token.type = "text"
                token.content = token.content + " (" + uri.geturl() + ")"
                continue
            path = str(PurePosixPath(args["source"]).parent / unquote(uri.path))
            mime = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
            }.get(Path(path).suffix.lower())
            if not mime:
                raise ResearchError(
                    "invalid_media", "报告内嵌图片支持共享的 PNG、JPEG 和 WebP"
                )
            if path not in images:
                blob, pic = await source(context, path)
                image_bytes += pic["content_ref"]["size"]
                if image_bytes > 6 * 1024 * 1024:
                    raise ResearchError("file_size", "报告内嵌图片合计上限 6 MiB")
                images[path] = (
                    "data:"
                    + mime
                    + ";base64,"
                    + base64.b64encode(await io(blob.read_bytes)).decode()
                )
                inputs.append({"material": "shared_files", "id": pic["id"]})
            token.attrSet("src", images[path])
    style = """@page{size:A4;margin:18mm}*{box-sizing:border-box}body{max-width:52rem;margin:2.5rem auto;padding:0 1.5rem;font:16px/1.7 system-ui,sans-serif;color:#213831}h1,h2,h3{line-height:1.3;break-after:avoid}h1{border-bottom:2px solid #418469;padding-bottom:.5em}table{border-collapse:collapse}td,th{border:1px solid #becfc8;padding:.4em .7em}img{max-width:100%}pre{white-space:pre-wrap}a{overflow-wrap:anywhere;color:#266c55}@media print{body{padding:0;margin:0;font-size:11pt}}"""
    content = parser.renderer.render(blocks, parser.options, {})
    html = (
        "<!doctype html><html lang='zh-CN'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'\">"
        "<title>"
        + escape(args["title"])
        + "</title><style>"
        + style
        + "</style><body>"
        + content
        + "</body></html>"
    )
    if output.suffix.lower() == ".html":
        attachment = await save(
            context,
            args["output"],
            BytesIO(html.encode()),
            args.get("previous"),
            "text/html",
        )
    else:
        binary = chrome_path()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            page = root / "report.html"
            pdf = root / "report.pdf"
            await io(page.write_text, html, "utf-8")
            process = await asyncio.create_subprocess_exec(
                binary,
                "--headless",
                "--disable-gpu",
                "--no-first-run",
                "--disable-background-networking",
                "--no-pdf-header-footer",
                "--user-data-dir=" + str(root / "profile"),
                "--print-to-pdf=" + str(pdf),
                page.as_uri(),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                async with asyncio.timeout(60):
                    if await process.wait() or not pdf.exists():
                        raise ResearchError("render_failed", "浏览器未能完成报告排版")
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            with pdf.open("rb") as stream:
                attachment = await save(
                    context,
                    args["output"],
                    stream,
                    args.get("previous"),
                    "application/pdf",
                )
    return {"file": attachment, "inputs": inputs}
