"""Optional execution adapters. Core scheduling never imports this package."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from cordate.errors import ResearchError
from cordate.pricing import record_request
from cordate.util import digest, utc_now


def capabilities(**overrides):
    result = {
        "available": True,
        "native_goal": False,
        "resume_session": False,
        "context_isolation": False,
        "host_environment": False,
        "tools": False,
        "usage_tokens": False,
        "usage_time": True,
        "hard_token_limit": False,
        "hard_time_limit": False,
        "auto_start": True,
        "instant_message": False,
        "stream_recovery": False,
        "end_on_tool": False,
        "separate_system_prompt": False,
        "conversation_messages": False,
        "models": None,
    }
    result.update(overrides)
    return result


async def maybe_await(value):
    return await value if inspect.isawaitable(value) else value


def fixed_model(model):
    if (
        not isinstance(model, str)
        or not model.strip()
        or model != model.strip()
        or len(model) > 256
        or model.lower() in {"auto", "default", "latest", "unknown", "your_model_id"}
        or any(c in model for c in "*?\n\r")
    ):
        raise ResearchError(
            "model_selection_required", "Choose one concrete model before execution"
        )
    return model


def source_url(value):
    """A credential-free endpoint identifier safe to put in a shared grant."""
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ResearchError(
            "executor_configuration",
            "Model source endpoint must not contain credentials, query or fragment",
        )
    return urlunsplit(
        (parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), "", "")
    )


@dataclass
class ExecutionContext:
    store: Any
    emit: Callable
    invoke: Callable
    checkpoint: Callable
    work_directory: str
    mcp_endpoint: str | None = None
    mcp_token: str | None = None
    report_model_usage: Callable | None = None

    async def record_usage(self, spec, request_id, tokens, *, single=True, price_source=None):
        if not tokens:
            return
        if self.report_model_usage is not None:
            # The host API accepts a bounded string, including for compound provider ids.
            await self.report_model_usage(digest(request_id), tokens, at=utc_now(),
                                          single=single, price_source=price_source)
        else:
            record_request(self.store, spec, request_id, tokens, single=single, price_source=price_source)


class ConfirmedCancellation(asyncio.CancelledError):
    """A cancelled adapter reaped its worker and can settle this original execution."""
    def __init__(self, outcome):
        super().__init__("Worker exit confirmed")
        self.outcome = outcome


class Adapter:
    async def capabilities(self):
        return capabilities(available=False, reason="No concrete adapter selected")

    async def preflight(self, model):
        raise ResearchError(
            "model_admission_required",
            "Adapter does not implement pre-execution model admission",
        )

    async def run(self, spec: dict, context: ExecutionContext) -> dict:
        raise ResearchError("executor_unavailable", "No concrete adapter selected")

    async def recover(self, spec: dict, context: ExecutionContext) -> dict:
        raise ResearchError(
            "recovery_unsupported",
            "This adapter cannot reattach to the original execution",
        )

    async def cancel(self, execution_id: str) -> bool:
        """Request cancellation; true means request accepted, not settled usage."""
        return False

    async def send_message(self, execution_id: str, text: str) -> bool:
        return False

    async def close(self):
        pass


def tool_name(tool_id: str) -> str:
    return tool_id.replace(".", "__")


def tool_mapping(descriptors):
    mapping = {}
    for descriptor in descriptors:
        identifier = descriptor.get("id", descriptor["name"])
        name = tool_name(identifier)
        if name in mapping and mapping[name] != identifier:
            raise ResearchError(
                "tool_name_collision", "Tool IDs collide in the executor protocol"
            )
        mapping[name] = identifier
    return mapping
