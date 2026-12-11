"""OpenAI Responses tool loop with durable same-response stream recovery.

Protocol: https://developers.openai.com/api/docs/guides/background
Never retry an ambiguous POST. GET continuation uses the recorded response ID and
sequence number; model tool calls retain their originating provider call_id.
"""

from __future__ import annotations

import asyncio
import copy
import json
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

import httpx

from cordate.errors import ResearchError
from cordate.pricing import openai_meter, record_request
from cordate.util import digest, new_id
from .base import (
    Adapter,
    capabilities,
    fixed_model,
    source_url,
    tool_mapping,
    tool_name,
)
from .oauth import Credentials

TERMINAL = {"completed", "failed", "cancelled", "incomplete"}


class ResponsesAdapter(Adapter):
    uses_mcp_bridge = False
    def __init__(self, config, *, client=None):
        self.config = dict(config)
        self.options = self.config.get("options", {})
        self.plan = self.options.get("auth", {}).get("type") == "chatgpt_plan"
        self.base_url = self.config.get("base_url", "https://api.openai.com/v1").rstrip(
            "/"
        )
        parsed = urlsplit(self.base_url)
        if parsed.scheme != "https" and not (
            parsed.scheme == "http"
            and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        ):
            raise ResearchError(
                "executor_configuration",
                "Responses endpoints require HTTPS or local loopback",
            )
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(60, connect=20), follow_redirects=False
        )
        self._owns_client = client is None
        if self.plan:
            if self.base_url != "https://api.openai.com/v1":
                raise ResearchError(
                    "executor_configuration",
                    "ChatGPT plan usage requires the public OpenAI API endpoint",
                )
            if any(key in self.options for key in ("max_output_tokens", "temperature")):
                raise ResearchError(
                    "unsupported_parameter",
                    "SIWC HTTP does not support max_output_tokens or temperature",
                )
            from .siwc import SIWCCredentials

            self.credentials = SIWCCredentials(config, self.client)
        else:
            self.credentials = Credentials(config, self.client)
        self._active = {}
        self._streams = {}

    async def capabilities(self):
        caps = capabilities(
            available=self.credentials.available(),
            reason="Set the configured API-key or authorized OAuth credential",
            context_isolation=True,
            tools=True,
            resume_session=True,
            reasoning_effort=True,
            usage_tokens=True,
            stream_recovery=not self.plan,
            end_on_tool=True,
            separate_system_prompt=True,
            conversation_messages=True,
        )
        if self.plan and caps["available"]:
            response = await self.client.get(
                self.base_url + "/models", headers=await self._headers()
            )
            if response.is_error:
                caps.update(
                    available=False,
                    reason="Unable to obtain this ChatGPT account's model catalog",
                )
            else:
                caps["models"] = [
                    m["slug"]
                    for m in response.json().get("models", [])
                    if m.get("visibility") == "list"
                ]
        return caps

    async def _headers(self):
        return {
            "Authorization": "Bearer " + await self.credentials.bearer(),
            "Content-Type": "application/json",
        }

    async def preflight(self, model):
        """Read the account's model catalog before any research request is sent."""
        model = fixed_model(model)
        source = "responses:" + source_url(self.base_url)
        try:
            caps = await self.capabilities()
            if not caps.get("available"):
                raise ResearchError(
                    "executor_unavailable",
                    caps.get("reason", "Executor is unavailable before admission"),
                )
            if self.plan:
                if model not in (caps.get("models") or []):
                    raise ResearchError(
                        "model_not_supported",
                        "Model is absent from this account's catalog",
                    )
            else:
                response = await self.client.get(
                    self.base_url + "/models/" + quote(model, safe=""),
                    headers=await self._headers(),
                )
                if response.is_error:
                    raise ResearchError(
                        "model_preflight_failed",
                        "Model catalog lookup failed before execution",
                        {"http_status": response.status_code},
                    )
                result = response.json()
                if not isinstance(result, dict) or result.get("id") != model:
                    raise ResearchError(
                        "model_not_supported",
                        "Model catalog did not confirm the selected model",
                    )
                caps["models"] = [model]
        except (httpx.HTTPError, ValueError) as exc:
            raise ResearchError(
                "model_preflight_failed",
                "Model catalog could not be verified before execution",
            ) from exc
        return {
            **caps,
            "model_admission": {
                "model": model,
                "source": source,
                "selection": "provider_catalog",
            },
        }

    def _save(self, context, spec, record):
        context.store.put_local("responses_executions", spec["execution_id"], record)

    async def _consume(self, spec, context, record, *, body=None):
        method = "POST" if body is not None else "GET"
        attempts = 0
        while True:
            if record.get("terminal"):
                return record["terminal"]
            if method == "POST":
                url, params = self.base_url + "/responses", None
            else:
                if not record.get("response_id"):
                    raise ResearchError(
                        "execution_unknown",
                        "A request lost its connection before its response ID was observed; it will not be retried",
                    )
                url = self.base_url + "/responses/" + record["response_id"]
                params = {"stream": "true"}
                if record.get("cursor") is not None:
                    params["starting_after"] = record["cursor"]
            try:
                async with self.client.stream(
                    method,
                    url,
                    headers=await self._headers(),
                    json=body if method == "POST" else None,
                    params=params,
                ) as response:
                    self._streams[spec["execution_id"]] = response
                    if response.is_error:
                        await response.aread()
                        if method == "POST" and response.status_code in {
                            400,
                            401,
                            403,
                            404,
                            422,
                            429,
                        }:
                            raise ResearchError(
                                "request_rejected",
                                "Responses API refused the request",
                                {"http_status": response.status_code},
                            )
                        raise ResearchError(
                            "execution_unknown",
                            "Unable to recover Responses stream",
                            {
                                "http_status": response.status_code,
                                "response_id": record.get("response_id"),
                            },
                        )
                    data_lines = []
                    async for line in response.aiter_lines():
                        if line.startswith("data:"):
                            data_lines.append(line[5:].lstrip())
                        elif not line and data_lines:
                            data = "\n".join(data_lines)
                            data_lines = []
                            if data == "[DONE]":
                                continue
                            event = json.loads(data)
                            terminal = await self._event(spec, context, record, event)
                            if terminal is not None:
                                return terminal
                    if data_lines:
                        data = "\n".join(data_lines)
                        if data != "[DONE]":
                            terminal = await self._event(
                                spec, context, record, json.loads(data)
                            )
                            if terminal is not None:
                                return terminal
            except ResearchError:
                raise
            except (httpx.TransportError, asyncio.TimeoutError, ValueError) as exc:
                record["stream_error"] = type(exc).__name__
            # A clean EOF before a terminal event also requires same-response recovery.
            self._save(context, spec, record)
            if self.plan:
                raise ResearchError(
                    "execution_unknown",
                    "SIWC HTTP stream ended without a terminal result; this route cannot retrieve/resume that response",
                )
            if not record.get("response_id"):
                raise ResearchError(
                    "execution_unknown",
                    "Response ID unavailable after interrupted request",
                )
            attempts += 1
            if attempts > self.options.get("reconnect_attempts", 5):
                raise ResearchError(
                    "execution_unknown",
                    "Same-response recovery exhausted",
                    {
                        "response_id": record["response_id"],
                        "cursor": record.get("cursor"),
                    },
                )
            method, body = "GET", None
            await context.checkpoint()
            await asyncio.sleep(min(0.1 * 2 ** (attempts - 1), 2))

    async def _event(self, spec, context, record, event):
        event_type = event.get("type", "")
        if event_type.endswith("keepalive") or event_type == "keepalive":
            return None
        sequence = event.get("sequence_number")
        if (
            sequence is not None
            and record.get("cursor") is not None
            and sequence <= record["cursor"]
        ):
            return None
        response = event.get("response")
        if isinstance(response, dict) and response.get("id"):
            if record.get("response_id") and record["response_id"] != response["id"]:
                raise ResearchError(
                    "response_identity", "Stream changed response identity"
                )
            record["response_id"] = response["id"]
            record.setdefault("handle", response["id"])
            self._save(context, spec, record)
            if not record.get("started"):
                await context.emit({"type": "started", "handle": record["handle"]})
                record["started"] = True
        if event_type == "response.output_text.delta":
            await context.emit({"type": "output", "text": event.get("delta", ""),
                                "item": event.get("item_id") or record.get("response_id"), "delta": True})
        if sequence is not None:
            record["cursor"] = sequence
        if response and response.get("status") in TERMINAL:
            record["terminal"] = copy.deepcopy(response)
            record["terminal_seen_at"] = time.time()
        self._save(context, spec, record)
        return record.get("terminal")

    async def run(self, spec, context):
        eid = spec["execution_id"]
        if context.store.get_local("responses_executions", eid):
            raise ResearchError(
                "execution_unknown",
                "Existing Responses intent must be recovered, never submitted again",
            )
        record = {
            "response_id": None,
            "cursor": None,
            "tokens": 0,
            "seconds": 0,
            "started": False,
            "previous_response_id": (
                spec["session"].get("id")
                if spec["session"]["action"] == "resume"
                else None
            ),
            "input": (
                copy.deepcopy(spec["input_messages"])
                if "input_messages" in spec
                else [{"role": "user", "content": spec["prompt"]}]
            ),
            "settled_responses": [],
            "phase": "new",
            "began_at": time.time(),
        }
        if self.plan:
            sid = (
                spec["session"].get("id")
                if spec["session"]["action"] == "resume"
                else new_id("responses_session")
            )
            history = []
            if spec["session"]["action"] == "resume":
                previous = context.store.get_local("responses_sessions", sid)
                if not previous or any(
                    previous.get(k) != spec.get(k)
                    for k in ("instance_id", "node_id", "model")
                ):
                    raise ResearchError(
                        "invalid_session",
                        "No compatible local SIWC session history exists",
                    )
                history = previous["history"]
            record.update(
                session_id=sid,
                history=copy.deepcopy(history) + record["input"],
                previous_response_id=None,
            )
        return await self._run(spec, context, record, recovering=False)

    async def recover(self, spec, context):
        if self.plan:
            raise ResearchError(
                "recovery_unsupported", "SIWC HTTP has no same-response stream recovery"
            )
        record = context.store.get_local("responses_executions", spec["execution_id"])
        if not record or not record.get("response_id"):
            raise ResearchError(
                "recovery_unavailable", "No original response handle exists"
            )
        await context.emit(
            {"type": "started", "handle": record.get("handle", record["response_id"])}
        )
        record["started"] = True
        return await self._run(spec, context, record, recovering=True)

    async def _run(self, spec, context, record, *, recovering):
        eid = spec["execution_id"]
        self._active[eid] = (spec, context, record)
        start = time.monotonic()
        mapping = tool_mapping(spec.get("tools", []))
        terminal_tools = {
            item["id"] for item in spec.get("tools", []) if item.get("ends_round")
        }
        try:
            while True:
                if record.get("terminal"):
                    response = record["terminal"]
                elif recovering:
                    response = await self._consume(spec, context, record)
                else:
                    await context.checkpoint()
                    body = {
                        "model": spec["model"],
                        "input": record["input"],
                        "background": True,
                        "stream": True,
                        "store": True,
                        "tools": [
                            {
                                "type": "function",
                                "name": tool_name(d.get("id", d["name"])),
                                "description": d.get("description", ""),
                                "parameters": d["input_schema"],
                                "strict": False,
                            }
                            for d in spec.get("tools", [])
                        ],
                    }
                    if spec.get("system_prompt"):
                        body["instructions"] = spec["system_prompt"]
                    if record.get("previous_response_id"):
                        body["previous_response_id"] = record["previous_response_id"]
                    if self.options.get("max_output_tokens") is not None:
                        body["max_output_tokens"] = self.options["max_output_tokens"]
                    for key in ("reasoning", "text", "temperature"):
                        if key in self.options:
                            body[key] = copy.deepcopy(self.options[key])
                    if spec.get("reasoning_effort"):
                        body.setdefault("reasoning", {})["effort"] = spec["reasoning_effort"]
                    if self.plan:
                        body.pop("background", None)
                        body.pop("previous_response_id", None)
                        body["store"] = False
                        body["input"] = record["history"]
                        body["include"] = ["reasoning.encrypted_content"]
                        if body["tools"]:
                            body["tools"] = [
                                {
                                    "type": "namespace",
                                    "name": "research",
                                    "description": "Authorized tools for the bound research execution",
                                    "tools": body["tools"],
                                }
                            ]
                    # Persistent submission intent precedes every POST. Ambiguous submissions are never replayed.
                    record.update(phase="submitting", body_digest=digest(body))
                    self._save(context, spec, record)
                    response = await self._consume(spec, context, record, body=body)
                recovering = False
                rid = response["id"]
                if rid not in record["settled_responses"]:
                    usage = response.get("usage")
                    if (
                        not isinstance(usage, dict)
                        or "input_tokens" not in usage
                        or "output_tokens" not in usage
                    ):
                        raise ResearchError(
                            "usage_unknown",
                            "Provider terminal response did not include complete token usage",
                        )
                    with context.store.transaction():
                        created = response.get("created_at")
                        at = (datetime.fromtimestamp(created,timezone.utc).isoformat()
                              if type(created) in (int,float) and 0<created<253402300799 else None)
                        record_request(context.store, spec, rid, openai_meter(usage),
                                       model=response.get("model"), tier=response.get("service_tier") or "standard",at=at)
                        record["tokens"] += int(usage["input_tokens"]) + int(usage["output_tokens"])
                        record["settled_responses"].append(rid)
                        self._save(context, spec, record)
                elapsed = max(
                    record.get("seconds", 0),
                    record.get("terminal_seen_at", time.time()) - record["began_at"],
                )
                await context.emit(
                    {
                        "type": "usage",
                        "usage": {
                            "tokens": record["tokens"],
                            "execution_seconds": elapsed,
                        },
                    }
                )
                output = response.get("output", [])
                calls = [item for item in output if item.get("type") == "function_call"]
                if response.get("status") != "completed" or not calls:
                    text = "".join(
                        c.get("text", "")
                        for item in output
                        if item.get("type") == "message"
                        for c in item.get("content", [])
                        if c.get("type") == "output_text"
                    )
                    reason = {
                        "completed": "completed",
                        "incomplete": "limit",
                        "cancelled": "stopped",
                        "failed": "failed",
                    }.get(response["status"], "unknown")
                    record.update(phase="finished", seconds=elapsed)
                    self._save(context, spec, record)
                    if self.plan:
                        context.store.put_local(
                            "responses_sessions",
                            record["session_id"],
                            {
                                "instance_id": spec["instance_id"],
                                "node_id": spec["node_id"],
                                "model": spec["model"],
                                "history": record["history"] + copy.deepcopy(output),
                            },
                        )
                    return {
                        "reason": reason,
                        "output": text,
                        "session_id": record.get("session_id", rid),
                        "ended_confirmed": True,
                        "usage": {
                            "tokens": record["tokens"],
                            "execution_seconds": elapsed,
                        },
                    }
                results = []
                submitted = None
                for call in calls:
                    await context.checkpoint()
                    identifier = mapping.get(call.get("name"))
                    if self.plan and call.get("namespace", "research") != "research":
                        identifier = None
                    if identifier is None:
                        result = {
                            "status": "rejected",
                            "error": {
                                "code": "unknown_tool",
                                "message": "Tool not offered by this execution",
                            },
                        }
                    else:
                        try:
                            arguments = json.loads(call["arguments"])
                        except (ValueError, KeyError, TypeError):
                            result = {
                                "status": "rejected",
                                "error": {
                                    "code": "invalid_arguments",
                                    "message": "Expected JSON arguments",
                                },
                            }
                        else:
                            result = await context.invoke(
                                identifier,
                                arguments,
                                eid + ":" + rid + ":" + call["call_id"],
                            )
                    results.append(
                        {
                            "type": "function_call_output",
                            "call_id": call["call_id"],
                            "output": json.dumps(result, ensure_ascii=False),
                        }
                    )
                    if (
                        identifier in terminal_tools
                        and result.get("status") == "completed"
                    ):
                        submitted = {
                            "tool_id": identifier,
                            "result": result.get("result"),
                        }
                        break
                if submitted is not None:
                    # The provider response has a verified terminal event and
                    # the declared submission tool has completed. No follow-up
                    # model request is needed for this fresh-session assignment.
                    record.update(
                        phase="finished",
                        seconds=time.time() - record["began_at"],
                        submission=submitted,
                    )
                    self._save(context, spec, record)
                    return {
                        "reason": "completed",
                        "output": json.dumps(submitted["result"], ensure_ascii=False),
                        "session_id": record.get("session_id", rid),
                        "ended_confirmed": True,
                        "usage": {
                            "tokens": record["tokens"],
                            "execution_seconds": record["seconds"],
                        },
                    }
                if self.plan:
                    record["history"] += copy.deepcopy(output) + results
                record.pop("terminal_seen_at", None)
                record.update(
                    previous_response_id=None if self.plan else rid,
                    input=results,
                    response_id=None,
                    cursor=None,
                    terminal=None,
                    phase="new",
                )
                self._save(context, spec, record)
        except ResearchError as exc:
            record["seconds"] = max(
                record.get("seconds", 0), time.time() - record["began_at"]
            )
            self._save(context, spec, record)
            if exc.code == "request_rejected" and not record.get("started"):
                return {
                    "reason": "not_started",
                    "ended_confirmed": True,
                    "usage": {"tokens": 0, "execution_seconds": 0},
                    "error": exc.to_dict(),
                }
            # Known terminal model result plus a local stop before another request is an actual end.
            terminal = record.get("terminal")
            if (
                exc.code == "usage_unknown"
                and terminal
                and terminal.get("status") in TERMINAL
            ):
                record.update(phase="finished", usage_pending=True)
                self._save(context, spec, record)
                return {
                    "reason": "failed",
                    "ended_confirmed": True,
                    "usage": None,
                    "session_id": terminal["id"],
                    "error": exc.to_dict(),
                }
            if (
                (
                    exc.code
                    in {
                        "stop_requested",
                        "not_ready",
                        "round_limit",
                        "execution_not_running",
                        "permission_denied",
                    }
                    or exc.code.startswith("project_")
                )
                and terminal
                and terminal["id"] in record["settled_responses"]
            ):
                return {
                    "reason": "limit" if exc.code == "round_limit" else "stopped",
                    "ended_confirmed": True,
                    "session_id": terminal["id"],
                    "usage": {
                        "tokens": record["tokens"],
                        "execution_seconds": record["seconds"],
                    },
                }
            raise
        finally:
            self._active.pop(eid, None)
            self._streams.pop(eid, None)

    async def cancel(self, execution_id):
        item = self._active.get(execution_id)
        if not item:
            return False
        spec, context, record = item
        if self.plan:
            stream = self._streams.get(execution_id)
            if stream is None:
                return False
            await stream.aclose()
            return True
        if not record.get("response_id"):
            return False
        response = await self.client.post(
            self.base_url + "/responses/" + record["response_id"] + "/cancel",
            headers=await self._headers(),
        )
        if response.is_error:
            return False
        data = response.json()
        if data.get("id") != record["response_id"]:
            return False
        if data.get("status") in TERMINAL:
            record["terminal"] = data
            self._save(context, spec, record)
        return True

    async def close(self):
        for eid in list(self._active):
            try:
                await self.cancel(eid)
            except (ResearchError, httpx.HTTPError):
                pass
        if self._owns_client:
            await self.client.aclose()
