"""Executor protocol tests with explicit fake provider/CLI/SDK transports.

These exercise real bridge code, SQLite recovery records and cryptographic token
verification; they do not assert live vendor credentials or billable service use.
"""

from __future__ import annotations

import asyncio
import base64
import copy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from cordate.errors import ResearchError
from cordate.state import SQLiteStore
from cordate_executors.base import ExecutionContext
from cordate_executors.cli import ClaudeAdapter, CodexAdapter
from cordate_executors.deepseek import DeepSeekAdapter, UsageMeter
from cordate_executors.driver import Driver
from cordate_executors.oauth import Credentials
from cordate_executors.own_api import ResponsesAdapter
from cordate_executors.siwc import (
    ISSUER,
    RESOURCE,
    SCOPES,
    SIWCAuth,
    SIWCCredentials,
    verify_id_token,
)

TOOL = {
    "id": "state.query",
    "name": "state.query",
    "description": "Read selected state",
    "input_schema": {
        "type": "object",
        "properties": {"material": {"type": "string"}},
        "required": ["material"],
        "additionalProperties": False,
    },
}


def spec(**updates):
    value = {
        "execution_id": "exec-one",
        "instance_id": "instance-one",
        "project_id": "project-one",
        "node_id": "node-one",
        "role_id": "researcher",
        "owner": "local",
        "mode": "single_round",
        "model": "test-model",
        "executor": "api",
        "config_version": "v1",
        "prompt": "Research the bound task.",
        "tools": [],
        "session": {"action": "new"},
        "limits": {},
    }
    value.update(updates)
    return value


def terminal(
    identifier="response-one", output=None, tokens=(10, 5), status="completed"
):
    return {
        "id": identifier,
        "status": status,
        "usage": {"input_tokens": tokens[0], "output_tokens": tokens[1]},
        "output": (
            output
            if output is not None
            else [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done."}],
                }
            ]
        ),
    }


def sse(*events):
    return "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()


def completed(response, seq=2):
    return {"type": "response.completed", "sequence_number": seq, "response": response}


class BrokenStream(httpx.AsyncByteStream):
    def __init__(self, data=b""):
        self.data = data

    async def __aiter__(self):
        if self.data:
            yield self.data
        raise httpx.ReadError("deliberate transport break")


class ExecutorFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.store = SQLiteStore(self.directory / "state.sqlite3")
        self.events, self.invocations, self.clients = [], [], []
        self.key_env = patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-api-key"})
        self.key_env.start()

        async def emit(event):
            self.events.append(copy.deepcopy(event))

        async def invoke(tool, args, call_id):
            self.invocations.append((tool, copy.deepcopy(args), call_id))
            return {"status": "completed", "result": {"items": []}}

        async def checkpoint():
            pass

        self.context = ExecutionContext(
            self.store,
            emit,
            invoke,
            checkpoint,
            str(self.directory / "execution"),
            "http://127.0.0.1:8888/mcp",
            "fixture-execution-token",
        )

    async def asyncTearDown(self):
        for client in self.clients:
            await client.aclose()
        self.store.close()
        self.key_env.stop()
        self.temp.cleanup()

    def client(self, handler):
        value = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.clients.append(value)
        return value

    async def error(self, code, awaitable):
        with self.assertRaises(ResearchError) as caught:
            await awaitable
        self.assertEqual(code, caught.exception.code, caught.exception.to_dict())

    def plan_config(self):
        path = self.directory / "plan-account.json"
        Credentials.save_tokens(
            path,
            {
                "access_token": "fixture-plan-access",
                "refresh_token": "fixture-plan-refresh",
                "expires_in": 3600,
                "issuer": ISSUER,
                "subject": "subject-one",
                "client_id": "issued-client-one",
                "scope": SCOPES,
                "scopes": SCOPES.split(),
            },
        )
        return {
            "kind": "custom_api",
            "options": {"auth": {"type": "chatgpt_plan", "token_file": str(path)}},
        }


class ResponsesTests(ExecutorFixture):
    async def test_preflight_uses_catalog_only_and_rejects_missing_or_wrong_model(self):
        requests = []

        def catalog(request):
            requests.append((request.method, request.url.path))
            self.assertEqual("GET", request.method)
            return httpx.Response(200, json={"id": "test-model", "object": "model"})

        adapter = ResponsesAdapter({}, client=self.client(catalog))
        caps = await adapter.preflight("test-model")
        self.assertEqual(
            {
                "model": "test-model",
                "source": "responses:https://api.openai.com/v1",
                "selection": "provider_catalog",
            },
            caps["model_admission"],
        )
        self.assertEqual([("GET", "/v1/models/test-model")], requests)
        await self.error("model_not_supported", adapter.preflight("another-model"))
        await self.error("model_selection_required", adapter.preflight("auto"))
        self.assertFalse(self.events)
        self.assertFalse(self.store.list_local("responses_executions"))

    async def test_preflight_errors_never_fall_back_to_configured_model(self):
        for response in (
            httpx.Response(403, json={"error": "denied"}),
            httpx.Response(200, content=b"not json"),
        ):
            calls = []

            def failed_catalog(request):
                calls.append(request.method)
                return response

            adapter = ResponsesAdapter({}, client=self.client(failed_catalog))
            await self.error("model_preflight_failed", adapter.preflight("test-model"))
            self.assertEqual(["GET"], calls)
        for url in (
            "https://secret@example.org/v1",
            "https://example.org/v1?api_key=secret",
            "https://example.org/v1#secret",
        ):
            adapter = ResponsesAdapter(
                {"base_url": url},
                client=self.client(
                    lambda _: self.fail("Unsafe source must not request anything")
                ),
            )
            await self.error("executor_configuration", adapter.preflight("test-model"))

    async def test_break_after_id_retrieves_same_response_and_deduplicates_sequence(
        self,
    ):
        requests = []

        def transport(request):
            requests.append(request)
            if request.method == "POST":
                return httpx.Response(
                    200,
                    stream=BrokenStream(
                        sse(
                            {
                                "type": "response.created",
                                "sequence_number": 0,
                                "response": {
                                    "id": "response-one",
                                    "status": "in_progress",
                                },
                            },
                            {
                                "type": "response.output_text.delta",
                                "sequence_number": 1,
                                "delta": "A",
                            },
                            {"type": "keepalive", "sequence_number": 999},
                        )
                    ),
                )
            self.assertEqual("/v1/responses/response-one", request.url.path)
            self.assertEqual("1", request.url.params["starting_after"])
            return httpx.Response(
                200,
                content=sse(
                    {
                        "type": "response.output_text.delta",
                        "sequence_number": 1,
                        "delta": "A",
                    },
                    completed(terminal()),
                ),
            )

        adapter = ResponsesAdapter(
            {"kind": "custom_api"}, client=self.client(transport)
        )
        outcome = await adapter.run(spec(), self.context)
        self.assertEqual(["POST", "GET"], [r.method for r in requests])
        self.assertEqual(15, outcome["usage"]["tokens"])
        self.assertEqual("completed", outcome["reason"])
        self.assertEqual(
            ["A"], [e["text"] for e in self.events if e["type"] == "output"]
        )
        self.assertEqual(1, len([e for e in self.events if e["type"] == "started"]))

    async def test_ambiguous_post_without_id_is_never_retried_or_counted_zero(self):
        requests = []

        def transport(request):
            requests.append(request)
            return httpx.Response(200, stream=BrokenStream())

        adapter = ResponsesAdapter(
            {"kind": "custom_api"}, client=self.client(transport)
        )
        await self.error("execution_unknown", adapter.run(spec(), self.context))
        await self.error("execution_unknown", adapter.run(spec(), self.context))
        await self.error("recovery_unavailable", adapter.recover(spec(), self.context))
        self.assertEqual(1, len(requests))
        self.assertEqual(
            "submitting",
            self.store.get_local("responses_executions", "exec-one")["phase"],
        )
        self.assertFalse(any(e["type"] == "usage" for e in self.events))

    async def test_tool_loop_uses_bound_tool_and_stable_provider_call_id(self):
        bodies = []
        first = terminal(
            "response-one",
            [
                {
                    "type": "function_call",
                    "name": "state__query",
                    "call_id": "call-seven",
                    "arguments": '{"material":"notes"}',
                }
            ],
            (4, 2),
        )

        def transport(request):
            bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                content=sse(
                    completed(
                        first
                        if len(bodies) == 1
                        else terminal("response-two", tokens=(5, 3))
                    )
                ),
            )

        adapter = ResponsesAdapter(
            {"kind": "custom_api"}, client=self.client(transport)
        )
        value = spec(tools=[TOOL])
        outcome = await adapter.run(value, self.context)
        self.assertEqual(14, outcome["usage"]["tokens"])
        self.assertEqual("response-two", outcome["session_id"])
        self.assertEqual(
            [
                (
                    "state.query",
                    {"material": "notes"},
                    "exec-one:response-one:call-seven",
                )
            ],
            self.invocations,
        )
        self.assertEqual("response-one", bodies[1]["previous_response_id"])
        self.assertEqual("function_call_output", bodies[1]["input"][0]["type"])
        self.assertEqual("state__query", bodies[0]["tools"][0]["name"])
        self.assertTrue(bodies[0]["background"])
        # Recovery of a terminal handle reads persisted evidence, not a third POST.
        recovered = await adapter.recover(value, self.context)
        self.assertEqual(2, len(bodies))
        self.assertEqual(14, recovered["usage"]["tokens"])
        self.assertEqual(
            "response-one",
            [e for e in self.events if e["type"] == "started"][-1]["handle"],
        )

    async def test_terminal_without_usage_confirms_exit_and_retains_unknown_accounting(
        self,
    ):
        response = terminal()
        response.pop("usage")
        adapter = ResponsesAdapter(
            {"kind": "custom_api"},
            client=self.client(
                lambda r: httpx.Response(200, content=sse(completed(response)))
            ),
        )
        result = await adapter.run(spec(), self.context)
        self.assertTrue(result["ended_confirmed"])
        self.assertIsNone(result["usage"])
        self.assertEqual("usage_unknown", result["error"]["code"])
        self.assertFalse(any(e["type"] == "usage" for e in self.events))

    async def test_http_rejection_before_start_is_not_started(self):
        adapter = ResponsesAdapter(
            {"kind": "custom_api"},
            client=self.client(
                lambda r: httpx.Response(429, json={"error": {"code": "rate_limit"}})
            ),
        )
        outcome = await adapter.run(spec(), self.context)
        self.assertEqual("not_started", outcome["reason"])
        self.assertEqual({"tokens": 0, "execution_seconds": 0}, outcome["usage"])
        self.assertFalse(any(e["type"] == "started" for e in self.events))

    async def test_no_adapter_claims_total_hard_limit_from_output_token_setting(self):
        adapter = ResponsesAdapter(
            {"kind": "custom_api", "options": {"max_output_tokens": 64}},
            client=self.client(lambda r: httpx.Response(500)),
        )
        caps = await adapter.capabilities()
        self.assertTrue(caps["stream_recovery"])
        self.assertFalse(caps["native_goal"])
        self.assertFalse(caps["hard_token_limit"])
        self.assertFalse(caps["hard_time_limit"])

    async def test_responses_effort_override_preserves_provider_reasoning_options(self):
        bodies = []
        async def transport(request):
            bodies.append(json.loads(request.content))
            return httpx.Response(200, content=sse(completed(terminal())))
        adapter = ResponsesAdapter({"options": {"reasoning": {"effort": "low", "summary": "auto"}}},
                                   client=self.client(transport))
        await adapter.run(spec(reasoning_effort="high"), self.context)
        self.assertEqual({"effort": "high", "summary": "auto"}, bodies[0]["reasoning"])
        self.assertEqual("low", adapter.options["reasoning"]["effort"])

    async def test_siwc_uses_stateless_namespace_tools_and_local_session_history(self):
        bodies = []

        def transport(request):
            if request.url.path == "/v1/models":
                return httpx.Response(
                    200,
                    json={
                        "models": [
                            {"slug": "test-model", "visibility": "list"},
                            {"slug": "hidden", "visibility": "hidden"},
                        ]
                    },
                )
            self.assertEqual("POST", request.method)
            bodies.append(json.loads(request.content))
            return httpx.Response(
                200, content=sse(completed(terminal("plan-" + str(len(bodies)))))
            )

        adapter = ResponsesAdapter(self.plan_config(), client=self.client(transport))
        caps = await adapter.capabilities()
        self.assertEqual(["test-model"], caps["models"])
        self.assertFalse(caps["stream_recovery"])
        first = await adapter.run(spec(tools=[TOOL]), self.context)
        await adapter.run(
            spec(
                execution_id="exec-two",
                tools=[TOOL],
                session={"action": "resume", "id": first["session_id"]},
            ),
            self.context,
        )
        for body in bodies:
            self.assertFalse(body["store"])
            self.assertTrue(body["stream"])
            self.assertFalse(
                set(body)
                & {
                    "background",
                    "previous_response_id",
                    "max_output_tokens",
                    "temperature",
                }
            )
            self.assertEqual("namespace", body["tools"][0]["type"])
            self.assertEqual("research", body["tools"][0]["name"])
        self.assertEqual(3, len(bodies[1]["input"]))
        self.assertEqual("assistant", bodies[1]["input"][1]["role"])
        await self.error(
            "invalid_session",
            adapter.run(
                spec(
                    execution_id="exec-other-node",
                    node_id="other",
                    session={"action": "resume", "id": first["session_id"]},
                ),
                self.context,
            ),
        )

    async def test_siwc_broken_stream_does_not_get_or_repost_even_with_id(self):
        methods = []

        def transport(request):
            methods.append(request.method)
            return httpx.Response(
                200,
                stream=BrokenStream(
                    sse(
                        {
                            "type": "response.created",
                            "sequence_number": 0,
                            "response": {
                                "id": "plan-response",
                                "status": "in_progress",
                            },
                        }
                    )
                ),
            )

        adapter = ResponsesAdapter(self.plan_config(), client=self.client(transport))
        await self.error("execution_unknown", adapter.run(spec(), self.context))
        await self.error("recovery_unsupported", adapter.recover(spec(), self.context))
        self.assertEqual(["POST"], methods)

    async def test_siwc_rejects_unsupported_output_cap(self):
        config = self.plan_config()
        config["options"]["max_output_tokens"] = 10
        with self.assertRaises(ResearchError) as caught:
            ResponsesAdapter(config, client=self.client(lambda r: httpx.Response(500)))
        self.assertEqual("unsupported_parameter", caught.exception.code)


class FakeInput:
    def __init__(self):
        self.data = b""
        self.closed = False

    def write(self, data):
        self.data += data

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, events, pid=765432):
        self.pid, self.returncode = pid, None
        self.stdin = FakeInput()
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        for event in events:
            self.stdout.feed_data(json.dumps(event).encode() + b"\n")
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    async def wait(self):
        self.returncode = 0
        return 0


class CLITests(ExecutorFixture):
    async def test_cli_preflight_pins_model_without_launching_research_process(self):
        calls = []

        async def process(*args, **kwargs):
            calls.append(args)
            self.fail("Preflight must not start a research process")

        adapter = ClaudeAdapter({}, process_factory=process)
        caps = await adapter.preflight("test-model")
        self.assertEqual(
            {
                "model": "test-model",
                "source": "cli:claude",
                "selection": "pinned_backend",
            },
            caps["model_admission"],
        )
        await self.error("model_selection_required", adapter.preflight("default"))
        self.assertFalse(calls)

    async def test_codex_jsonl_and_mcp_identity_use_real_command_contract(self):
        process = FakeProcess(
            [
                {"type": "thread.started", "thread_id": "thread-original"},
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "answer"},
                },
                {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 100,
                        "cached_input_tokens": 40,
                        "output_tokens": 7,
                    },
                },
            ]
        )
        calls = []

        async def factory(*args, **kwargs):
            calls.append((args, kwargs))
            return process

        adapter = CodexAdapter({"kind": "codex"}, process_factory=factory)
        result = await adapter.run(spec(tools=[TOOL]), self.context)
        self.assertEqual(
            107,
            result["usage"]["tokens"],
            "Cached tokens are already part of Codex input_tokens",
        )
        self.assertEqual("thread-original", result["session_id"])
        args, kwargs = calls[0]
        self.assertEqual(("codex", "exec"), args[:2])
        self.assertIn("--ignore-user-config", args)
        self.assertIn("features.shell_tool=false", args)
        self.assertIn(
            'mcp_servers.research.bearer_token_env_var="CORDATE_EXECUTION_TOKEN"', args
        )
        self.assertNotIn("fixture-execution-token", args)
        self.assertEqual("fixture-execution-token", kwargs["env"]["CORDATE_EXECUTION_TOKEN"])
        self.assertIn(b"Research the bound task.", process.stdin.data)
        caps = await adapter.capabilities()
        self.assertFalse(caps["native_goal"])
        self.assertFalse(caps["context_isolation"])
        self.assertIn("ToolPolicy", caps["limitations"]["context_isolation"])

    async def test_claude_usage_and_temporary_mcp_credential_file(self):
        process = FakeProcess(
            [
                {
                    "type": "result",
                    "session_id": "claude-session",
                    "result": "answer",
                    "is_error": False,
                    "usage": {
                        "input_tokens": 8,
                        "output_tokens": 5,
                        "cache_creation_input_tokens": 2,
                        "cache_read_input_tokens": 3,
                    },
                }
            ]
        )
        observed = {}

        async def factory(*args, **kwargs):
            path = Path(args[args.index("--mcp-config") + 1])
            observed.update(
                args=args,
                path=path,
                document=json.loads(path.read_text()),
                mode=path.stat().st_mode & 0o777,
            )
            return process

        adapter = ClaudeAdapter({"kind": "claude"}, process_factory=factory)
        result = await adapter.run(spec(tools=[TOOL]), self.context)
        self.assertEqual(18, result["usage"]["tokens"])
        self.assertEqual("claude-session", result["session_id"])
        self.assertIn("--bare", observed["args"])
        self.assertEqual("", observed["args"][observed["args"].index("--tools") + 1])
        self.assertEqual(0o600, observed["mode"])
        self.assertFalse(observed["path"].exists())
        self.assertEqual(
            "Bearer fixture-execution-token",
            observed["document"]["mcpServers"]["research"]["headers"]["Authorization"],
        )

    async def test_claude_capabilities_expose_host_environment(self):
        adapter = ClaudeAdapter({"kind": "claude"}, process_factory=lambda *args, **kwargs: None)
        caps = await adapter.capabilities()
        self.assertTrue(caps["host_environment"])

    async def test_claude_host_enables_native_tools_and_preserves_isolated_contract(self):
        observed = []

        async def factory(*args, **kwargs):
            path = Path(args[args.index("--mcp-config") + 1])
            observed.append((list(args), json.loads(path.read_text())))
            return FakeProcess(
                [
                    {
                        "type": "result",
                        "session_id": "claude-session",
                        "result": "answer",
                        "is_error": False,
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                    }
                ]
            )

        adapter = ClaudeAdapter({"kind": "claude"}, process_factory=factory)
        await adapter.run(
            spec(execution_id="exec-host", environment="host", tools=[TOOL]), self.context
        )
        await adapter.run(
            spec(execution_id="exec-explicit", environment="isolated", tools=[TOOL]),
            self.context,
        )
        await adapter.run(spec(execution_id="exec-default", tools=[TOOL]), self.context)

        def normalized(args):
            value = list(args)
            value[value.index("--mcp-config") + 1] = "<mcp-config>"
            return value

        isolated = [
            "claude",
            "--print",
            "--bare",
            "--tools",
            "",
            "--strict-mcp-config",
            "--permission-mode",
            "dontAsk",
            "--input-format",
            "stream-json",
            "--replay-user-messages",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-chrome",
            "--disable-slash-commands",
            "--system-prompt-snapshot",
            "off",
            "--model",
            "test-model",
            "--allowedTools",
            "mcp__research__state__query",
            "--mcp-config",
            "<mcp-config>",
        ]
        host_args, host_mcp = observed[0]
        host_expected = list(isolated)
        host_expected[host_expected.index("--tools") + 1] = "default"
        host_expected[host_expected.index("--permission-mode") + 1] = "bypassPermissions"
        self.assertEqual(host_expected, normalized(host_args))
        self.assertEqual("default", host_args[host_args.index("--tools") + 1])
        self.assertEqual(
            "bypassPermissions", host_args[host_args.index("--permission-mode") + 1]
        )
        self.assertNotIn("dontAsk", host_args)
        self.assertIn("--bare", host_args)
        self.assertIn("--strict-mcp-config", host_args)
        self.assertEqual({"research"}, set(host_mcp["mcpServers"]))
        self.assertEqual(
            "http://127.0.0.1:8888/mcp", host_mcp["mcpServers"]["research"]["url"]
        )
        self.assertEqual(
            "Bearer fixture-execution-token",
            host_mcp["mcpServers"]["research"]["headers"]["Authorization"],
        )
        self.assertEqual(isolated, normalized(observed[1][0]))
        self.assertEqual(isolated, normalized(observed[2][0]))

    async def test_claude_rejects_unknown_execution_environment_before_launch(self):
        calls = []

        async def factory(*args, **kwargs):
            calls.append(args)
            self.fail("Unknown environment must not launch Claude")

        adapter = ClaudeAdapter({"kind": "claude"}, process_factory=factory)
        with self.assertRaises(ResearchError) as caught:
            await adapter.run(spec(environment="hosted", tools=[TOOL]), self.context)
        self.assertEqual("executor_configuration", caught.exception.code)
        self.assertFalse(calls)

    async def test_claude_resumed_process_uses_its_own_usage_and_mcp_credential(self):
        calls = []
        processes = []

        async def process(*args, **kwargs):
            cfg = json.loads(Path(args[args.index("--mcp-config") + 1]).read_text())
            calls.append((args, cfg["mcpServers"]["research"]["headers"]["Authorization"]))
            child = FakeProcess([{"type": "result", "session_id": "bound", "result": "next",
                                 "usage": {"input_tokens": 10 * len(calls), "output_tokens": 2}}])
            processes.append(child)
            return child

        adapter = ClaudeAdapter({}, process_factory=process)
        first = await adapter.run(spec(tools=[TOOL]), self.context)
        second = await adapter.run(
            spec(execution_id="exec-two", tools=[TOOL], session={"action": "resume", "id": first["session_id"]}),
            replace(self.context, mcp_token="second-token"),
        )
        self.assertNotIn("--resume", calls[0][0])
        self.assertEqual("bound", calls[1][0][calls[1][0].index("--resume") + 1])
        self.assertEqual("Bearer second-token", calls[1][1])
        sent = [json.loads(child.stdin.data) for child in processes]
        self.assertEqual(["", "bound"], [message["session_id"] for message in sent])
        self.assertNotEqual(sent[0]["uuid"], sent[1]["uuid"])
        self.assertEqual("Research the bound task.", sent[0]["message"]["content"])
        self.assertIn("--replay-user-messages", calls[0][0])
        self.assertEqual([12, 22], [first["usage"]["tokens"], second["usage"]["tokens"]])

    async def test_process_exit_without_terminal_usage_still_confirms_worker_exit(self):
        async def factory(*args, **kwargs):
            return FakeProcess([{"type": "thread.started", "thread_id": "thread-one"}])

        adapter = CodexAdapter({"kind": "codex"}, process_factory=factory)
        result = await adapter.run(spec(), self.context)
        self.assertTrue(result["ended_confirmed"])
        self.assertIsNone(result["usage"])
        self.assertEqual("usage_unknown", result["error"]["code"])
        self.assertEqual(1, len([e for e in self.events if e["type"] == "started"]))


class DeepSeekTests(ExecutorFixture):
    async def test_local_shutdown_waits_for_worker_exit_and_preserves_unknown_usage(self):
        entered, closed = threading.Event(), threading.Event()
        closures = []

        class Session:
            id = "interrupted-session"

            def run(self, prompt, on_notification):
                entered.set()
                if not closed.wait(5):
                    raise TimeoutError("No shutdown requested")
                raise EOFError("Runtime closed during prompt")

        class Harness:
            def __init__(self, **kwargs):
                pass

            def start(self):
                pass

            def start_session(self):
                return Session()

            def close(self):
                closures.append(True)
                closed.set()

        adapter = DeepSeekAdapter({}, harness_factory=Harness)
        request = spec()
        task = asyncio.create_task(adapter.run(request, self.context))
        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
        await adapter.cancel(request["execution_id"])
        result = await task
        self.assertEqual("stopped", result["reason"])
        self.assertTrue(result["ended_confirmed"])
        self.assertIsNone(result["usage"])
        self.assertEqual([True], closures)

    async def test_resumed_harness_uses_bound_id_and_deduplicates_this_round(self):
        starts = []
        events = [{"seq": 1, "type": "assistant/message", "data": {
            "turn": 2, "step": 1, "usage": {"inputTokens": 22, "outputTokens": 6}
        }}]

        class Session:
            id = "worker-session"

            def run(self, prompt, on_notification):
                on_notification({"method": "session.event", "payload": {"sessionId": self.id, "event": events[0]}})
                return SimpleNamespace(session_id=self.id, events=events, final_response="ok", finish_reason="completed")

        class Harness:
            def __init__(self, **kwargs):
                pass

            def start(self):
                pass

            def resume_session(self, sid):
                starts.append(sid)
                return Session()

            def close(self):
                pass

        result = await DeepSeekAdapter({}, harness_factory=Harness).run(
            spec(session={"action": "resume", "id": "worker-session"}), self.context
        )
        self.assertEqual(["worker-session"], starts)
        self.assertEqual(28, result["usage"]["tokens"])

    async def test_harness_preflight_pins_route_without_creating_session(self):
        calls = []

        def factory(**kwargs):
            calls.append(kwargs)
            self.fail("Preflight must not initialize a research session")

        adapter = DeepSeekAdapter({}, harness_factory=factory)
        caps = await adapter.preflight("test-model")
        self.assertEqual(
            {
                "model": "test-model",
                "source": "harness:deepseek-official@https://api.deepseek.com",
                "selection": "pinned_backend",
            },
            caps["model_admission"],
        )
        await self.error("model_selection_required", adapter.preflight("auto"))
        await self.error(
            "executor_configuration",
            DeepSeekAdapter({"provider": "custom"}, harness_factory=factory).preflight(
                "test-model"
            ),
        )
        self.assertFalse(calls)

    async def test_native_goal_is_one_sdk_run_with_explicit_isolated_composition(self):
        captured = {}
        events = [
            {
                "seq": 1,
                "type": "assistant/message",
                "data": {
                    "turn": 0,
                    "step": 0,
                    "usage": {
                        "inputTokens": 4,
                        "outputTokens": 2,
                        "cacheReadTokens": 1,
                        "cacheWriteTokens": 0,
                    },
                    "message": {"content": [{"type": "text", "text": "goal done"}]},
                },
            }
        ]

        class Session:
            id = "native-session"

            def run(_, prompt, on_notification=None):
                captured["prompt"] = prompt
                for event in events:
                    on_notification(
                        SimpleNamespace(
                            method="session.event",
                            payload={"sessionId": "native-session", "event": event},
                        )
                    )
                return SimpleNamespace(
                    session_id="native-session",
                    final_response="goal done",
                    finish_reason="completed",
                    events=events,
                )

        class Harness:
            def __init__(_, **kwargs):
                captured["kwargs"] = kwargs

            def start(_):
                captured["started"] = True

            def start_session(_):
                return Session()

            def close(_):
                captured["closed"] = True

        adapter = DeepSeekAdapter({"kind": "deepseek_harness"}, harness_factory=Harness)
        outcome = await adapter.run(spec(mode="goal", tools=[TOOL]), self.context)
        self.assertEqual("/goal Research the bound task.", captured["prompt"])
        self.assertTrue(captured["started"] and captured["closed"])
        self.assertEqual("sdk-minimal", captured["kwargs"]["profile"])
        self.assertEqual(
            7,
            outcome["usage"]["tokens"],
            "Notification and result copies of one event must not double count",
        )
        self.assertEqual("completed", outcome["reason"])
        rows = adapter.profile_patch(spec(mode="goal", tools=[TOOL]), self.context)
        self.assertTrue(
            any(r.get("id") == "persistent-bash" and r.get("disabled") for r in rows)
        )
        packages = {entry["name"] for r in rows for entry in r.get("insert", [])}
        self.assertIn("@deepseek-ai/dsh-goal-round-driver", packages)
        self.assertIn("@deepseek-ai/dsh-mcp-client", packages)
        self.assertFalse(Path(captured["kwargs"]["patches"][0]).exists())
        caps = await adapter.capabilities()
        self.assertTrue(caps["native_goal"])
        self.assertFalse(caps["hard_token_limit"])

    async def test_host_environment_enables_deepseek_native_tools_and_keeps_mcp(self):
        adapter = DeepSeekAdapter(
            {"kind": "deepseek_harness"},
            harness_factory=lambda **kwargs: SimpleNamespace(
                start=lambda: None, close=lambda: None
            ),
        )
        self.assertTrue((await adapter.capabilities())["host_environment"])
        isolated = adapter.profile_patch(spec(tools=[TOOL]), self.context)
        host_spec = spec(mode="goal", tools=[TOOL], environment="host")
        host = adapter.profile_patch(host_spec, self.context)
        isolated_disabled = {
            row["id"] for row in isolated
            if isinstance(row, dict) and row.get("disabled") is True
        }
        host_disabled = {
            row["id"] for row in host
            if isinstance(row, dict) and row.get("disabled") is True
        }
        self.assertTrue(
            {"tool-fs", "tool-working-directory", "persistent-bash", "persistent-pwsh"}
            <= isolated_disabled
        )
        self.assertFalse(
            {"tool-fs", "tool-working-directory", "persistent-bash", "persistent-pwsh"}
            & host_disabled
        )
        fs = next(row for row in host if row.get("id") == "tool-fs")
        self.assertEqual(
            {"read": True, "readImage": True, "write": True, "edit": True},
            fs["config"],
        )
        self.assertIn("session-log-deepseek", host_disabled)
        packages = {
            entry["name"]
            for row in host for entry in row.get("insert", [])
        }
        self.assertIn("@deepseek-ai/dsh-mcp-client", packages)
        self.assertIn("@deepseek-ai/dsh-goal-round-driver", packages)
        with self.assertRaises(ResearchError) as invalid:
            adapter.profile_patch(spec(environment="hosted"), self.context)
        self.assertEqual("executor_configuration", invalid.exception.code)

    def test_usage_tracks_retries_replacements_cache_and_compaction(self):
        meter = UsageMeter()

        def event(seq, kind, **data):
            meter.add("session", {"seq": seq, "type": kind, "data": data})

        first = {
            "inputTokens": 10,
            "outputTokens": 2,
            "cacheReadTokens": 4,
            "cacheWriteTokens": 1,
            "reasoningTokens": 1,
        }
        event(1, "assistant/attempt", turn=0, step=0, usage=first)
        event(
            2, "assistant/message", turn=0, step=0, usage={**first, "outputTokens": 3}
        )
        event(3, "llm/retry-started", turn=0, step=0)
        event(
            4,
            "assistant/message",
            turn=0,
            step=0,
            usage={"inputTokens": 2, "outputTokens": 1},
        )
        event(
            5,
            "compaction/summary",
            compactionId="compact",
            usage={"inputTokens": 5, "outputTokens": 2},
        )
        self.assertEqual(28, meter.tokens())
        event(6, "assistant/message", turn=1, step=0)
        with self.assertRaises(ResearchError) as caught:
            meter.tokens()
        self.assertEqual("usage_unknown", caught.exception.code)


def b64(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


class SIWCTests(ExecutorFixture):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = cls.key.public_key().public_numbers()
        cls.jwks = {
            "keys": [
                {
                    "kty": "RSA",
                    "kid": "test-key",
                    "alg": "RS256",
                    "use": "sig",
                    "e": b64(
                        numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")
                    ),
                    "n": b64(
                        numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")
                    ),
                }
            ]
        }

    @classmethod
    def token(cls, claims):
        head = b64(json.dumps({"alg": "RS256", "kid": "test-key"}).encode())
        body = b64(json.dumps(claims).encode())
        message = (head + "." + body).encode()
        return (
            head
            + "."
            + body
            + "."
            + b64(cls.key.sign(message, padding.PKCS1v15(), hashes.SHA256()))
        )

    def claims(self, **updates):
        value = {
            "iss": ISSUER,
            "aud": "issued-client",
            "sub": "verified-subject",
            "iat": time.time(),
            "exp": time.time() + 3600,
            "nonce": "nonce-one",
            "email": "fixture@example.invalid",
        }
        value.update(updates)
        return value

    def test_jwt_signature_audience_expiry_and_nonce_are_verified(self):
        valid = self.token(self.claims())
        self.assertEqual(
            "verified-subject",
            verify_id_token(
                valid,
                jwks=self.jwks,
                client_id="issued-client",
                nonce="nonce-one",
                access_token="access",
            )["sub"],
        )
        for overrides in (
            {"aud": "wrong-client"},
            {"exp": 1},
            {"nonce": "wrong"},
            {"iss": "https://attacker.invalid"},
        ):
            with self.assertRaises(ResearchError):
                verify_id_token(
                    self.token(self.claims(**overrides)),
                    jwks=self.jwks,
                    client_id="issued-client",
                    nonce="nonce-one",
                    access_token="access",
                )
        pieces = valid.split(".")
        pieces[1] = b64(json.dumps(self.claims(sub="altered")).encode())
        with self.assertRaises(ResearchError):
            verify_id_token(
                ".".join(pieces),
                jwks=self.jwks,
                client_id="issued-client",
                nonce="nonce-one",
                access_token="access",
            )

    async def test_first_registration_uses_issued_client_and_saved_verified_subject(
        self,
    ):
        auth = SIWCAuth(self.directory / "auth")
        self.assertEqual(auth.host_id, SIWCAuth(self.directory / "auth").host_id)
        begin = auth.begin("http://127.0.0.1:8745/auth/callback")
        query = {
            k: v[0]
            for k, v in parse_qs(urlsplit(begin["authorization_url"]).query).items()
        }
        self.assertEqual("dynamic_agent_client", query["client_id"])
        self.assertEqual(RESOURCE, query["resource"])
        forms = []

        def transport(request):
            if request.method == "POST":
                form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
                forms.append(form)
                return httpx.Response(
                    200,
                    json={
                        "access_token": "access",
                        "refresh_token": "refresh",
                        "expires_in": 3600,
                        "scope": SCOPES,
                        "id_token": self.token(self.claims(nonce=query["nonce"])),
                    },
                )
            if request.url.path.endswith("openid-configuration"):
                return httpx.Response(
                    200,
                    json={
                        "issuer": ISSUER,
                        "jwks_uri": ISSUER + "/.well-known/jwks.json",
                    },
                )
            return httpx.Response(200, json=self.jwks)

        client = self.client(transport)
        account = await auth.complete(
            begin["pending_id"],
            {"state": query["state"], "code": "code-one", "client_id": "issued-client"},
            client=client,
        )
        saved = json.loads(Path(account["credential_file"]).read_text())
        self.assertEqual("verified-subject", saved["subject"])
        self.assertEqual("issued-client", forms[0]["client_id"])
        self.assertEqual(RESOURCE, forms[0]["resource"])
        self.assertNotIn("client_secret", forms[0])
        self.assertEqual(0o600, Path(account["credential_file"]).stat().st_mode & 0o777)
        await self.error(
            "oauth_state",
            auth.complete(
                begin["pending_id"],
                {
                    "state": query["state"],
                    "code": "again",
                    "client_id": "issued-client",
                },
                client=client,
            ),
        )
        again = auth.begin(
            "http://127.0.0.1:8746/auth/callback", account_id=account["account_id"]
        )
        self.assertEqual(
            "issued-client",
            parse_qs(urlsplit(again["authorization_url"]).query)["client_id"][0],
        )

    async def test_state_mismatch_makes_no_token_request(self):
        auth = SIWCAuth(self.directory / "auth")
        begin = auth.begin("http://127.0.0.1:8745/auth/callback")
        calls = []
        client = self.client(
            lambda request: (calls.append(request) or httpx.Response(500))
        )
        await self.error(
            "oauth_state",
            auth.complete(
                begin["pending_id"],
                {"state": "wrong", "code": "code", "client_id": "issued-client"},
                client=client,
            ),
        )
        self.assertFalse(calls)

    async def test_rotating_refresh_is_serialized_and_uses_resource(self):
        config = self.plan_config()
        path = Path(config["options"]["auth"]["token_file"])
        value = json.loads(path.read_text())
        value.pop("expires_in", None)
        value["expires_at"] = 1
        Credentials.save_tokens(path, value)
        forms = []

        async def transport(request):
            forms.append(
                {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            )
            await asyncio.sleep(0.01)
            return httpx.Response(
                200,
                json={
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                    "expires_in": 3600,
                    "scope": SCOPES,
                },
            )

        credentials = SIWCCredentials(config, self.client(transport))
        self.assertEqual(
            ["new-access", "new-access"],
            await asyncio.gather(credentials.bearer(), credentials.bearer()),
        )
        self.assertEqual(1, len(forms))
        self.assertEqual(RESOURCE, forms[0]["resource"])
        self.assertEqual("new-refresh", json.loads(path.read_text())["refresh_token"])

    async def test_sign_out_retains_registration_and_reports_remote_failure(self):
        auth = SIWCAuth(self.directory / "auth")
        account_id = hashlib.sha256(b"fixture").hexdigest()[:32]
        path = auth.directory / ("account-" + account_id + ".json")
        Credentials.save_tokens(
            path,
            {
                "account_id": account_id,
                "client_id": "issued-client",
                "subject": "verified-subject",
                "issuer": ISSUER,
                "access_token": "access",
                "refresh_token": "refresh",
            },
        )
        result = await auth.sign_out(
            account_id, client=self.client(lambda request: httpx.Response(503))
        )
        self.assertTrue(result["local_signed_out"])
        self.assertFalse(result["remote_revoked"])
        value = json.loads(path.read_text())
        self.assertEqual("issued-client", value["client_id"])
        self.assertFalse(set(value) & {"access_token", "refresh_token", "id_token"})


class DriverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Reuse a real SQLite/config/state fixture without mocking Runtime's
        # admission, tool authorization or cumulative budget transactions.
        from test_runtime import RuntimeTests, CAPS

        self.fixture = RuntimeTests()
        await self.fixture.asyncSetUp()
        self.caps = {**CAPS, "stream_recovery": True}
        self.drivers = []

    async def asyncTearDown(self):
        for driver in self.drivers:
            await driver.close()
        await self.fixture.tools.aclose()
        await self.fixture.asyncTearDown()

    def driver(self, adapter):
        f = self.fixture
        driver = Driver(f.config, f.runtime, f.tools, adapter_factory=lambda _: adapter)
        self.drivers.append(driver)
        return driver

    async def test_driver_shutdown_reaps_backend_if_stop_record_is_unavailable(self):
        from unittest.mock import AsyncMock
        adapter = SimpleNamespace(cancel=AsyncMock(), close=AsyncMock())
        driver = self.driver(adapter)
        driver._active["owned"] = adapter
        driver._adapters["backend"] = adapter
        try:
            with patch.object(driver.runtime,"request_execution_stop",side_effect=ResearchError("offline","fixture")):
                await driver.close()
            adapter.cancel.assert_awaited_once_with("owned")
            adapter.close.assert_awaited_once()
        finally:
            driver._active.clear()
            driver._adapters.clear()

    async def test_task_completion_allows_codex_terminal_receipt_but_manual_stop_cancels(self):
        driver = self.driver(None)
        checked = asyncio.Event()
        cancelled = []
        async def check(_):
            checked.set()
            raise ResearchError("execution_not_running","stopping")
        async def cancel(eid):
            cancelled.append(eid)
        instance = {"close_reason":"task_completed"}
        driver.runtime = SimpleNamespace(checkpoint=check,get_execution=lambda _:{"status":"stopping","instance_id":"slot"},
                                         store=SimpleNamespace(get_local=lambda *_:instance))
        adapter = SimpleNamespace(completion_grace_seconds=3,cancel=cancel)
        done = asyncio.Event()
        watcher = asyncio.create_task(driver._watch_execution("execution",adapter,done))
        await asyncio.wait_for(checked.wait(),2)
        done.set()
        await watcher
        self.assertEqual([],cancelled)
        instance["close_reason"]="manual"
        await asyncio.wait_for(driver._watch_execution("execution",adapter,asyncio.Event()),2)
        self.assertEqual(["execution"],cancelled)

    async def test_no_model_admission_or_mismatch_never_calls_run(self):
        f = self.fixture
        for admission, code in (
            (None, "model_admission_required"),
            (
                {**self.caps["model_admission"], "model": "wrong-model"},
                "model_mismatch",
            ),
        ):
            caps = {**self.caps, "model_admission": admission}

            class Ineligible:
                async def preflight(_, model):
                    self.assertEqual("test-model", model)
                    return caps

                async def run(_, value, context):
                    self.fail("Ineligible execution must not reach the backend")

                async def close(_):
                    pass

            with self.assertRaises(ResearchError) as caught:
                await self.driver(Ineligible()).run_instance(f.iid)
            self.assertEqual(code, caught.exception.code)
            self.assertFalse(f.store.list_local("executions"))
            snapshot = await f.state.control_snapshot()
            self.assertFalse(snapshot["executions"])
            self.assertFalse(snapshot["claims"])
            self.assertEqual(0, snapshot["budget"]["reserved_tokens"])

    async def test_api_catalog_precedes_grant_and_grant_precedes_research_request(self):
        f = self.fixture
        f.project["project"]["limits"] = {}
        f.project["deployment"]["instance_groups"]["workers"]["limits"] = {"round": {}}
        await f.reload()
        await f.state.submit_control_change(
            {"kind": "set_limits", "token_limit": None, "execution_time_limit": None}
        )
        order = []

        async def handler(request):
            snapshot = await f.state.control_snapshot()
            if request.method == "GET":
                order.append("catalog")
                self.assertFalse(snapshot["executions"])
                return httpx.Response(200, json={"id": "test-model", "object": "model"})
            order.append("research")
            self.assertEqual("POST", request.method)
            self.assertEqual(1, len(snapshot["executions"]))
            grant = next(iter(snapshot["executions"].values()))
            self.assertEqual("test-model", grant["model_admission"]["model"])
            self.assertEqual("provider_catalog", grant["model_admission"]["selection"])
            self.assertEqual(
                "starting", f.runtime.get_execution(grant["execution_id"])["status"]
            )
            return httpx.Response(200, content=sse(completed(terminal())))

        with patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-key"}):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                outcome = await self.driver(
                    ResponsesAdapter({}, client=client)
                ).run_instance(f.iid)
        self.assertEqual("finished", outcome["status"])
        self.assertEqual(["catalog", "research"], order)

    async def test_hot_reload_during_preflight_never_mixes_adapter_and_grant(self):
        f = self.fixture
        old_url, new_url = "https://old.example/v1", "https://new.example/v1"
        f.project["executors"]["api"]["base_url"] = old_url
        await f.reload()
        entered, release = asyncio.Event(), asyncio.Event()
        launches = []

        class PinnedAdapter:
            def __init__(_, options):
                _.endpoint = options["base_url"]

            async def preflight(_, model):
                if _.endpoint == old_url:
                    entered.set()
                    await release.wait()
                return {
                    **self.caps,
                    "model_admission": {
                        "model": model,
                        "source": "responses:" + _.endpoint,
                        "selection": "provider_catalog",
                    },
                }

            async def run(_, value, context):
                execution = f.runtime.get_execution(value["execution_id"])
                self.assertEqual(_.endpoint, execution["executor_config"]["base_url"])
                self.assertEqual(
                    "responses:" + _.endpoint, value["model_admission"]["source"]
                )
                launches.append(_.endpoint)
                await context.emit({"type": "started", "handle": "fixed-source"})
                return {
                    "reason": "completed",
                    "ended_confirmed": True,
                    "usage": {"tokens": 1, "execution_seconds": 0.01},
                }

            async def close(_):
                pass

        driver = Driver(f.config, f.runtime, f.tools, adapter_factory=PinnedAdapter)
        self.drivers.append(driver)
        starting = asyncio.create_task(driver.run_instance(f.iid))
        await entered.wait()
        f.project["executors"]["api"]["base_url"] = new_url
        await f.reload()
        release.set()
        with self.assertRaises(ResearchError) as caught:
            await starting
        self.assertEqual("configuration_changed", caught.exception.code)
        self.assertFalse(launches)
        self.assertFalse(f.store.list_local("executions"))
        snapshot = await f.state.control_snapshot()
        self.assertFalse(snapshot["executions"])
        self.assertFalse(snapshot["claims"])
        self.assertEqual(0, snapshot["budget"]["reserved_tokens"])
        outcome = await driver.run_instance(f.iid)
        self.assertEqual("finished", outcome["status"])
        self.assertEqual([new_url], launches)

    async def test_stock_codex_missing_complete_tool_policy_blocks_before_launch(self):
        f = self.fixture
        f.project["project"]["limits"] = {}
        f.project["deployment"]["instance_groups"]["workers"]["limits"] = {"round": {}}
        await f.reload()
        await f.state.submit_control_change(
            {"kind": "set_limits", "token_limit": None, "execution_time_limit": None}
        )
        launches = []

        async def process(*args, **kwargs):
            launches.append(args)
            raise AssertionError("A blocked adapter must not launch")

        driver = self.driver(CodexAdapter({"kind": "codex"}, process_factory=process))
        with self.assertRaises(ResearchError) as caught:
            await driver.run_instance(f.iid)
        self.assertEqual("capability_mismatch", caught.exception.code)
        self.assertEqual(["context_isolation"], caught.exception.details["missing"])
        self.assertFalse(launches)
        self.assertFalse(f.store.list_local("executions"))

    async def test_execution_directory_survives_published_config_root_change(self):
        f = self.fixture
        driver = self.driver(None)
        value = await f.runtime.prepare_execution(f.iid, capabilities=self.caps)
        before, _ = await driver._context(value)
        f.runtime.adopt_config(replace(f.config, root=f.root / "published-version"))
        driver.config = f.runtime.config
        after, _ = await driver._context(value)
        self.assertEqual(before.work_directory, after.work_directory)
        self.assertEqual(
            f.root.resolve() / ".cordate" / "executors" / f.iid, Path(after.work_directory)
        )

    async def test_driver_close_and_reopen_keeps_persistent_instance_available(self):
        f = self.fixture
        caps = self.caps
        entered, cancelled = asyncio.Event(), asyncio.Event()

        class WaitForCancel:
            async def capabilities(_):
                return caps

            async def preflight(_, model):
                return caps

            async def run(_, value, context):
                await context.emit({"type": "started", "handle": "original-process"})
                entered.set()
                await cancelled.wait()
                return {
                    "reason": "stopped",
                    "ended_confirmed": True,
                    "usage": {"tokens": 3, "execution_seconds": 0.1},
                }

            async def cancel(_, execution_id):
                cancelled.set()
                return True

            async def close(_):
                pass

        driver = self.driver(WaitForCancel())
        work = asyncio.create_task(driver.run_instance(f.iid))
        await entered.wait()
        await driver.close()
        self.assertEqual("finished", (await work)["status"])
        self.assertEqual("idle", f.runtime._instance(f.iid)["status"])
        self.assertIsNone(f.runtime._instance(f.iid)["close_mode"])
        from cordate.runtime import Runtime

        reopened = Runtime(f.config, f.state, f.tools, f.store)
        await reopened.reconcile()
        self.assertEqual([f.iid], [i["instance_id"] for i in reopened.list_instances()])
        self.assertTrue(
            (await reopened.prepare_execution(f.iid, capabilities=caps))["execution_id"]
        )

    async def test_driver_only_launches_once_and_tools_use_core_execution_identity(
        self,
    ):
        f = self.fixture
        entered, release = asyncio.Event(), asyncio.Event()
        caps = self.caps

        class FakeAdapter:
            runs = 0

            async def capabilities(_):
                return caps

            async def preflight(_, model):
                return caps

            async def run(adapter, value, context):
                adapter.runs += 1
                await context.emit({"type": "started", "handle": "provider-handle"})
                entered.set()
                await release.wait()
                receipt = await context.invoke(
                    "state.append",
                    {
                        "material": "notes",
                        "entry": {
                            "record_type": "item",
                            "domain": {"body": "bound write"},
                        },
                    },
                    value["execution_id"] + ":call-one",
                )
                if receipt["status"] != "completed":
                    raise AssertionError(receipt)
                await context.emit(
                    {"type": "usage", "usage": {"tokens": 12, "execution_seconds": 0.1}}
                )
                return {
                    "reason": "completed",
                    "ended_confirmed": True,
                    "usage": {"tokens": 12, "execution_seconds": 0.1},
                    "session_id": "session-original",
                }

            async def cancel(_, execution_id):
                return False

            async def close(_):
                pass

        adapter = FakeAdapter()
        driver = self.driver(adapter)
        first = asyncio.create_task(driver.run_instance(f.iid))
        await entered.wait()
        self.assertEqual("busy", (await driver.run_instance(f.iid))["status"])
        release.set()
        result = await first
        self.assertEqual("finished", result["status"])
        self.assertEqual(1, adapter.runs)
        row = f.store.list_records("notes")[0]
        self.assertEqual(f.iid, row["_status_writer"]["instance_id"])
        operation = f.store.operation(row["_status_writer"]["operation_id"])
        self.assertEqual(
            result["execution_id"], operation["command"]["principal"]["execution_id"]
        )
        self.assertEqual(
            12, (await f.state.control_snapshot())["budget"]["used_tokens"]
        )
        self.assertNotIn(
            "prompt", f.runtime.get_execution(result["execution_id"])["spec"]
        )

    async def test_unknown_execution_recovers_same_handle_without_another_launch(self):
        f = self.fixture
        caps = self.caps

        class Recoverable:
            runs = 0
            recoveries = 0

            async def capabilities(_):
                return caps

            async def preflight(_, model):
                return caps

            async def run(adapter, value, context):
                adapter.runs += 1
                context.store.put_local(
                    "responses_executions",
                    value["execution_id"],
                    {"response_id": "original"},
                )
                await context.emit({"type": "started", "handle": "original"})
                raise ResearchError(
                    "execution_unknown", "deliberate interrupted stream"
                )

            async def recover(adapter, value, context):
                adapter.recoveries += 1
                await context.emit({"type": "started", "handle": "original"})
                return {
                    "reason": "completed",
                    "ended_confirmed": True,
                    "usage": {"tokens": 8, "execution_seconds": 0.1},
                }

            async def cancel(_, execution_id):
                return False

            async def close(_):
                pass

        adapter = Recoverable()
        driver = self.driver(adapter)
        unknown = await driver.run_instance(f.iid)
        self.assertEqual("unknown", unknown["status"])
        await f.error("execution_unknown", driver.run_instance(f.iid))
        self.assertEqual(
            100, (await f.state.control_snapshot())["budget"]["reserved_tokens"]
        )
        recovered = await driver.recover_execution(unknown["execution_id"])
        self.assertEqual("finished", recovered["status"])
        self.assertEqual((1, 1), (adapter.runs, adapter.recoveries))
        self.assertEqual(8, (await f.state.control_snapshot())["budget"]["used_tokens"])

    async def test_adapter_returning_nonboolean_exit_cannot_release_or_queue_a_terminal_receipt(self):
        from unittest.mock import AsyncMock
        f = self.fixture
        async def run(spec, context):
            await context.emit({"type":"started", "handle":"original"})
            return {"reason":"stopped", "ended_confirmed":"false"}
        adapter = SimpleNamespace(preflight=AsyncMock(return_value=self.caps), run=run, close=AsyncMock())
        driver = self.driver(adapter)
        outcome = await driver.run_instance(f.iid)
        eid = outcome["execution_id"]
        self.assertEqual("unknown", outcome["status"])
        self.assertEqual("invalid_report", outcome["error"]["code"])
        self.assertIsNone(f.store.get_local("execution_outcomes", eid))
        await f.error("execution_unknown", driver.run_instance(f.iid))
        self.assertEqual(100, (await f.state.control_snapshot())["budget"]["reserved_tokens"])

    async def test_saved_terminal_receipt_recovers_without_a_vendor_reconnect_capability(
        self,
    ):
        f = self.fixture
        value = await f.begin()
        f.store.put_local(
            "execution_outcomes",
            value["execution_id"],
            {
                "reason": "completed",
                "ended_confirmed": True,
                "usage": {"tokens": 11, "execution_seconds": 0.1},
            },
        )
        await f.runtime.report_execution(
            value["execution_id"],
            {
                "kind": "finished",
                "report_seq": 2,
                "reason": "unknown",
                "error": "owner_restarted",
            },
        )
        driver = self.driver(None)
        outcome = await driver.recover_execution(value["execution_id"])
        self.assertEqual("finished", outcome["status"])
        self.assertFalse(
            driver._adapters,
            "Local terminal evidence must not launch or reconnect any vendor adapter",
        )
        self.assertFalse(f.store.get_local("execution_outcomes", value["execution_id"]))
        self.assertEqual(
            11, (await f.state.control_snapshot())["budget"]["used_tokens"]
        )

    async def test_network_error_after_verified_provider_end_keeps_settling_evidence(
        self,
    ):
        f = self.fixture
        caps = self.caps

        class FinishedAdapter:
            async def capabilities(_):
                return caps

            async def preflight(_, model):
                return caps

            async def run(_, value, context):
                await context.emit({"type": "started", "handle": "original"})
                return {
                    "reason": "completed",
                    "ended_confirmed": True,
                    "usage": {"tokens": 9, "execution_seconds": 0.1},
                }

            async def cancel(_, execution_id):
                return False

            async def close(_):
                pass

        local = f.state.local_committer

        class BrokenOnce:
            broken = False

            async def submit(self, command, operation_id):
                if (
                    command["kind"] == "control"
                    and command["command"]["kind"] == "settle"
                    and not self.broken
                ):
                    self.broken = True
                    raise ConnectionError("deliberate unavailable transport")
                return await local.submit(command, operation_id)

        f.state.committer = BrokenOnce()
        driver = self.driver(FinishedAdapter())
        outcome = await driver.run_instance(f.iid)
        self.assertEqual("finished", outcome["status"])
        execution = f.runtime.get_execution(outcome["execution_id"])
        self.assertTrue(execution["ended_confirmed"])
        self.assertTrue(execution["accounting_pending"])
        self.assertEqual("idle", f.runtime._instance(f.iid)["status"])
        self.assertEqual("completed", execution["finish_report"]["reason"])
        await f.runtime.reconcile()
        self.assertEqual(
            "finished", f.runtime.get_execution(outcome["execution_id"])["status"]
        )
        self.assertEqual(9, (await f.state.control_snapshot())["budget"]["used_tokens"])

    async def test_forever_loop_attempts_same_response_recovery_before_new_work(self):
        f = self.fixture
        caps = self.caps
        f.role["execution"] = {"mode": "single_round", "loop": {"max_cycles": 1}}
        await f.reload()

        class Recoverable:
            runs = 0
            recoveries = 0

            async def capabilities(_):
                return caps

            async def preflight(_, model):
                return caps

            async def run(adapter, value, context):
                adapter.runs += 1
                context.store.put_local(
                    "responses_executions",
                    value["execution_id"],
                    {"response_id": "original"},
                )
                await context.emit({"type": "started", "handle": "original"})
                raise ResearchError("execution_unknown", "interrupted")

            async def recover(adapter, value, context):
                adapter.recoveries += 1
                await context.emit({"type": "started", "handle": "original"})
                return {
                    "reason": "completed",
                    "ended_confirmed": True,
                    "usage": {"tokens": 4, "execution_seconds": 0.1},
                }

            async def cancel(_, execution_id):
                return False

            async def close(_):
                pass

        adapter = Recoverable()
        driver = self.driver(adapter)
        initial = await driver.run_instance(f.iid)
        stop = asyncio.Event()

        async def event(value):
            if value["type"] == "finished" and value["status"] == "finished":
                stop.set()

        driver.on_event = event
        await asyncio.wait_for(driver.run_forever(stop, poll_interval=0.01), 2)
        self.assertEqual(
            "finished", f.runtime.get_execution(initial["execution_id"])["status"]
        )
        self.assertEqual((1, 1), (adapter.runs, adapter.recoveries))


if __name__ == "__main__":
    unittest.main()
