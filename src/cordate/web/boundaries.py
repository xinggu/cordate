"""Limit HTTP bodies on demand, without buffering them before authentication."""

import re

from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

MAX_REQUEST_BYTES = 4 * 1024 * 1024
MAX_FILE_UPLOAD_BYTES = 256 * 1024 * 1024
MAX_EXTERNAL_UPLOAD_BYTES = 32 * 1024 * 1024
FILE_UPLOAD_PATH = re.compile(r"(?:/s/[^/]+)?/api/file-materials/[^/]+/upload")
EXTERNAL_UPLOAD_PATH = re.compile(r"(?:/s/[^/]+)?/api/external/v1/(?:tasks/[^/]+/)?artifacts")


class RequestTooLarge(HTTPException):
    def __init__(self, limit=MAX_REQUEST_BYTES):
        self.limit = limit
        super().__init__(413, f"Request exceeds {limit // (1024 * 1024)} MiB")


def body_limit_response(limit=MAX_REQUEST_BYTES):
    return JSONResponse({"error": {"code": "too_large", "message": f"Request exceeds {limit // (1024 * 1024)} MiB"}}, status_code=413)


class RequestBoundaries:
    def __init__(self, app, origins):
        self.app = app
        self.origins = frozenset(origins)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)

        async def protected_send(message):
            if message["type"] == "http.response.start":
                response = MutableHeaders(scope=message)
                response["X-Content-Type-Options"] = "nosniff"
                response["Referrer-Policy"] = "no-referrer"
                response["Cache-Control"] = "no-cache" if scope["path"].startswith("/static/") else "no-store"
                response["Content-Security-Policy"] = (
                    "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                    "img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'"
                )
            await send(message)

        if headers.get("origin") is not None and headers["origin"] not in self.origins:
            response = JSONResponse({"error": {"code": "origin_denied", "message": "Origin is not allowed"}}, status_code=403)
            return await response(scope, receive, protected_send)
        length = headers.get("content-length")
        maximum = MAX_REQUEST_BYTES
        if scope["method"] == "POST":
            if FILE_UPLOAD_PATH.fullmatch(scope["path"]):
                maximum = MAX_FILE_UPLOAD_BYTES
            elif EXTERNAL_UPLOAD_PATH.fullmatch(scope["path"]):
                maximum = MAX_EXTERNAL_UPLOAD_BYTES
        if length is not None:
            normalized = length.lstrip("0") or "0"
            limit = str(maximum)
            if (not length or any(c not in "0123456789" for c in length)
                    or len(normalized) > len(limit) or len(normalized) == len(limit) and normalized > limit):
                return await body_limit_response(maximum)(scope, receive, protected_send)
        total = 0

        async def limited_receive():
            nonlocal total
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > maximum:
                    raise RequestTooLarge(maximum)
            return message

        await self.app(scope, limited_receive, protected_send)
