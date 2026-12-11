"""Thin trusted host controller and model-only MCP proxy.

A host controller must report measured backend facts. Do not give its token to
the model or derive capabilities/usage from model-written text.
"""

from __future__ import annotations
import asyncio
import copy
import inspect
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
import ipaddress

from .errors import ResearchError


def validate_url(url: str):
    parsed = urlsplit(url)
    try:
        local = (
            parsed.hostname == "localhost"
            or ipaddress.ip_address(parsed.hostname or "").is_loopback
        )
    except ValueError:
        local = parsed.hostname == "localhost"
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.scheme not in {"https", "http"}
        or (parsed.scheme == "http" and not local)
    ):
        raise ResearchError(
            "insecure_endpoint",
            "Host credentials require HTTPS, or HTTP on loopback only",
        )
    return url


class HostClient:
    def __init__(self, url: str, token: str, *, transport=None):
        import httpx

        self.url = validate_url(url).rstrip("/")
        self.client = httpx.AsyncClient(
            base_url=self.url,
            headers={"Authorization": "Bearer " + token},
            timeout=120,
            transport=transport,
            trust_env=urlsplit(self.url).scheme != "http",
        )

    async def _request(self, method: str, path: str, body=None):
        response = await self.client.request(method, path, json=body)
        value = response.json()
        if response.is_error:
            error = value.get("error", {})
            raise ResearchError(
                error.get("code", "http_error"),
                error.get("message", response.reason_phrase),
                error.get("details"),
            )
        return value

    async def instances(self, *, include_history=True, ready_only=False, dispatch_candidates=False):
        options = []
        if not include_history:
            options.append("include_history=false")
        if ready_only:
            options.append("ready_only=true")
        if dispatch_candidates:
            options.append("dispatch_candidates=true")
        route = "/api/host/instances" + ("?" + "&".join(options) if options else "")
        return (await self._request("GET", route))["items"]

    async def prepare(self, instance_id: str) -> "HostExecution":
        value = await self._request(
            "POST", "/api/host/prepare", {"instance_id": instance_id}
        )
        return HostExecution(self, value)

    async def execution_status(self, execution_id):
        value = await self._request("GET", "/api/host/executions/" + execution_id + "?status_only=true")
        if "spec" in value:  # Older nodes return the full recovery response.
            return {"execution_id":execution_id, "status":value["status"], "model":value["spec"]["model"]}
        return value

    async def recover(self, execution_id: str) -> "HostExecution":
        value = await self._request("GET", "/api/host/executions/" + execution_id)
        prepared = {
            "spec": value["spec"],
            "execution_token": value["execution_token"],
            "mcp_url": value.get("mcp_url"),
            "supports_output": value.get("supports_output", False),
        }
        execution = HostExecution(self, prepared)
        execution.sequence = value["report_seq"]
        execution.status = value["status"]
        return execution

    async def submit_report(self, execution_id, report):
        return await self._request("POST", "/api/host/executions/" + execution_id + "/report", report)

    async def close(self):
        await self.client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.close()


class HostExecution:
    def __init__(self, client: HostClient, prepared: dict):
        self.client = client
        self.spec = prepared["spec"]
        self.token = prepared["execution_token"]
        self.mcp_url = prepared.get("mcp_url")
        self.supports_output = prepared.get("supports_output", False)
        self.sequence = -1
        self.status = "prepared"
        self._pending = None
        self._report_lock = asyncio.Lock()

    @property
    def execution_id(self):
        return self.spec["execution_id"]

    async def report(self, kind: str, **facts):
        async with self._report_lock:
            return await self._report_locked({"kind": kind, **facts})

    async def _report_locked(self, body):
        if self._pending is not None:
            pending_body = {k: v for k, v in self._pending.items() if k != "report_seq"}
            if body != pending_body:
                raise ResearchError(
                    "report_pending",
                    "Retry or recover the previous report before sending a different report",
                )
        else:
            self._pending = {**copy.deepcopy(body), "report_seq": self.sequence + 1}
        import httpx
        try:
            result = await self.client.submit_report(self.execution_id, self._pending)
        except httpx.TransportError:
            if body["kind"] not in ("output", "model_usage"):
                raise
            # A lost response may follow a successful commit. Resend exactly
            # the same sequence, timestamp and payload before accepting new work.
            result = await self.client.submit_report(self.execution_id, self._pending)
        self.sequence = self._pending["report_seq"]
        self._pending = None
        self.status = result["status"]
        return result

    async def claim_start(self) -> bool:
        result = await self.report("starting")
        return result.get("launch_allowed") is True

    async def started(self, handle: str, session_id: str | None = None, *, session_resumable=None, conversation_input=None):
        facts = {"handle": handle}
        if conversation_input is not None:
            facts["conversation_input"] = conversation_input
        if session_resumable is not None:
            facts["session_resumable"] = session_resumable
        if session_id is not None:
            facts["session_id"] = session_id
        return await self.report("started", **facts)

    async def usage(self, tokens: int, execution_seconds: float):
        return await self.report(
            "usage", usage={"tokens": tokens, "execution_seconds": execution_seconds}
        )

    async def model_usage(self, request_id, tokens, *, at, price_source=None, service_tier="standard", single=True):
        """Optional per-request counters from the trusted backend; usage() remains cumulative."""
        return await self.report("model_usage", request_id=request_id, tokens=tokens, at=at,
                                 price_source=price_source, service_tier=service_tier, single=single)

    async def finish(
        self,
        *,
        tokens: int | None = None,
        execution_seconds: float | None = None,
        output: Any = None,
        session_id: str | None = None,
        reason="completed",
    ):
        facts = self.finish_body(tokens=tokens, execution_seconds=execution_seconds, output=output,
                                 session_id=session_id, reason=reason)
        return await self.report(**facts)

    @staticmethod
    def finish_body(*, tokens=None, execution_seconds=None, output=None, session_id=None, reason="completed"):
        facts = {
            "kind": "finished",
            "usage": (
                {"tokens": tokens, "execution_seconds": execution_seconds}
                if tokens is not None and execution_seconds is not None
                else None
            ),
            "output": output,
            "reason": reason,
            "ended_confirmed": True,
        }
        if session_id is not None:
            facts["session_id"] = session_id
        return facts

    def outstanding_reports(self, final):
        """Snapshot after the adapter has exited, including any report whose acknowledgement was lost."""
        prior = copy.deepcopy(self._pending)
        next_sequence = (prior["report_seq"] if prior is not None else self.sequence) + 1
        return ([prior] if prior is not None else []) + [{**final, "report_seq":next_sequence}]

    async def unknown(self, reason: str, *, ended_confirmed: bool = False):
        return await self.report(
            "finished",
            reason="unknown",
            usage=None,
            error=reason,
            ended_confirmed=ended_confirmed,
        )

    async def checkpoint(self, *, timeout: float = 5):
        async with asyncio.timeout(timeout):
            return await self.client._request("GET", "/api/host/executions/" + self.execution_id + "/checkpoint")

    async def watch_control(
        self, cancel_backend, *, interval: float = 0.5, timeout: float = 5
    ):
        """Ask the real backend to stop on lost authority or network connection.

        A successful cancellation request is not a verified terminal/usage report.
        Keep awaiting the original backend result and report its facts separately.
        """
        if interval <= 0 or timeout <= 0:
            raise ValueError("Control interval and timeout must be positive")
        while True:
            try:
                await self.checkpoint(timeout=timeout)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                reason = (
                    error.code
                    if isinstance(error, ResearchError)
                    else "control_connection_lost"
                )
                result = cancel_backend(reason)
                if inspect.isawaitable(result):
                    await result
                return {"stop_requested": True, "reason": reason}
            await asyncio.sleep(interval)

    async def messages(self):
        """Poll only committed messages bound to this actual running execution."""
        value = await self.client._request(
            "GET", "/api/host/executions/" + self.execution_id + "/messages"
        )
        return value["items"]

    async def acknowledge_message(self, message_id: str, *, delivery="delivered"):
        """Call after the trusted host really inserted the message into its session."""
        return await self.client._request(
            "POST",
            "/api/host/executions/"
            + self.execution_id
            + "/messages/"
            + message_id
            + "/ack",
            {"delivery": delivery},
        )

    async def invoke(self, tool_id: str, arguments: dict, *, call_id: str):
        # This execution credential is the only one an agent tool bridge needs.
        if self.token is None:
            raise ResearchError("execution_finished", "This execution no longer has tool access")
        response = await self.client.client.post(
            "/api/execution/tools/" + tool_id,
            json=arguments,
            headers={
                "Authorization": "Bearer " + self.token,
                "X-Tool-Call-Id": call_id,
            },
        )
        value = response.json()
        if response.is_error:
            error = value.get("error", {})
            raise ResearchError(
                error.get("code", "http_error"),
                error.get("message", "Tool call failed"),
            )
        return value


async def run_stdio_proxy(url: str, token: str, *, timeout: float = 120):
    """Proxy MCP only. It never offers lifecycle/usage reporting as model tools."""
    import httpx

    validate_url(url)
    session = None
    protocol = None
    async with httpx.AsyncClient(
        timeout=timeout,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/json, text/event-stream",
        },
    ) as client:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            if len(line.encode("utf-8")) > 4_194_304:
                print("MCP message exceeds 4 MiB", file=sys.stderr)
                continue
            request_id = None
            try:
                message = json.loads(line)
                request_id = message.get("id")
                headers = {}
                if session:
                    headers["Mcp-Session-Id"] = session
                if protocol:
                    headers["MCP-Protocol-Version"] = protocol
                response = await client.post(url, json=message, headers=headers)
                if response.headers.get("mcp-session-id"):
                    session = response.headers["mcp-session-id"]
                if response.status_code == 202:
                    continue
                value = response.json()
                if message.get("method") == "initialize" and "result" in value:
                    protocol = value["result"].get("protocolVersion")
                if response.is_error and "jsonrpc" not in value:
                    value = {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32000,
                            "message": value.get("error", {}).get(
                                "message", "HTTP error"
                            ),
                        },
                    }
            except Exception as exc:
                if request_id is None:
                    print(str(exc), file=sys.stderr)
                    continue
                value = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32000, "message": str(exc)},
                }
            if request_id is not None:
                print(
                    json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True
                )
