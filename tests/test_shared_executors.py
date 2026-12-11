"""Two real backend turns overlap on loopback. Cancel one while its peer finishes."""

import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, patch

from cordate_executors.base import ExecutionContext
from cordate_executors.codex_app import CodexAppAdapter
from cordate_executors.deepseek import DeepSeekAdapter
from cordate_executors.pi import PiAdapter, installed, runtime_directory


class SharedSessions(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, backend):
        held = threading.Event()
        received = {}
        tool_calls = []

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, data, ctype="application/json", extra=None):
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

            def do_DELETE(self):
                self.reply(b"{}")

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/mcp":
                    token = self.headers["Authorization"]
                    method = body["method"]
                    result = {}
                    if method == "initialize":
                        result = {"protocolVersion": "2025-03-26"}
                    if method == "tools/list":
                        result = {
                            "tools": [
                                {
                                    "name": "read_marker_" + token[7:],
                                    "description": "Read own marker",
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                            ]
                        }
                    if method == "tools/call":
                        tool_calls.append((token, body["params"]["name"]))
                        result = {"content": [{"type": "text", "text": "TOOL_RECEIPT_B"}]}
                    self.reply(json.dumps({"result": result}).encode(), extra={"Mcp-Session-Id": token[7:]})
                    return
                raw = json.dumps(body)
                key = next((x for x in ("BOUND_A", "BOUND_B") if x in raw), None)
                if key:
                    received.setdefault(key, []).append(raw)
                if not held.wait(30):
                    return
                usage = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
                if backend == "deepseek":
                    use_tool = key == "BOUND_B" and "TOOL_RECEIPT_B" not in raw
                    msg = {
                        "id": "msg-local",
                        "type": "message",
                        "role": "assistant",
                        "model": body["model"],
                        "usage": usage,
                        "content": [],
                        "stop_reason": None,
                    }
                    block = (
                        {
                            "type": "tool_use",
                            "id": "call-1",
                            "name": "mcp__research__read_marker_B",
                            "input": {},
                        }
                        if use_tool
                        else {"type": "text", "text": ""}
                    )
                    delta = (
                        {"type": "input_json_delta", "partial_json": "{}"}
                        if use_tool
                        else {"type": "text_delta", "text": "OK"}
                    )
                    events = [
                        ("message_start", {"message": msg}),
                        ("content_block_start", {"index": 0, "content_block": block}),
                        ("content_block_delta", {"index": 0, "delta": delta}),
                        ("content_block_stop", {"index": 0}),
                        (
                            "message_delta",
                            {
                                "delta": {"stop_reason": "tool_use" if use_tool else "end_turn"},
                                "usage": usage,
                            },
                        ),
                        ("message_stop", {}),
                    ]
                elif backend == "codex":
                    item = {
                        "type": "message",
                        "id": "msg-local",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "OK"}],
                    }
                    events = [
                        ("response.created", {"response": {"id": "r", "status": "in_progress"}}),
                        ("response.output_item.done", {"output_index": 0, "item": item}),
                        (
                            "response.completed",
                            {
                                "response": {
                                    "id": "r",
                                    "status": "completed",
                                    "output": [item],
                                    "usage": usage,
                                }
                            },
                        ),
                    ]
                else:
                    chunks = [
                        {"delta": {"role": "assistant", "content": "OK"}, "finish_reason": None},
                        {"delta": {}, "finish_reason": "stop"},
                    ]
                    payload = "".join(
                        "data: "
                        + json.dumps(
                            {
                                "id": "test",
                                "model": "test",
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, **ch}],
                                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                            }
                        )
                        + "\n\n"
                        for ch in chunks
                    )
                    self.reply((payload + "data: [DONE]\n\n").encode(), "text/event-stream")
                    return
                self.reply(
                    "".join(
                        "event: " + t + "\ndata: " + json.dumps({"type": t, **v}) + "\n\n" for t, v in events
                    ).encode(),
                    "text/event-stream",
                )

        with (
            tempfile.TemporaryDirectory() as temp,
            ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server,
            ExitStack() as stack,
        ):
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
            )
            thread.start()
            root = Path(temp)
            url = f"http://127.0.0.1:{server.server_port}"
            stack.enter_context(
                patch.dict(os.environ, {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
            )
            if backend == "deepseek":
                adapter = DeepSeekAdapter({"base_url": url + "/v1", "env": {"DEEPSEEK_API_KEY": "loopback"}})
                model = "deepseek-v4-pro"
                caps = await adapter.preflight(model)
            elif backend == "pi":
                (root / "models.json").write_text(
                    json.dumps(
                        {
                            "providers": {
                                "fixture": {
                                    "api": "openai-completions",
                                    "apiKey": "test",
                                    "baseUrl": url + "/v1",
                                    "models": [
                                        {
                                            "id": "test",
                                            "input": ["text"],
                                            "reasoning": False,
                                            "contextWindow": 64000,
                                            "maxTokens": 512,
                                        }
                                    ],
                                }
                            }
                        }
                    )
                )
                adapter = PiAdapter({"env": {"PI_CODING_AGENT_DIR": temp, "PI_OFFLINE": "1"}})
                model = "fixture/test"
                caps = await adapter.preflight(model)
            else:
                import cordate_executors.codex_app as codex

                # A purpose-built local provider, passed the same isolated thread parameters.
                # The OpenAI provider identity must still be verified by the adapter.
                auth = root / "account"
                auth.mkdir()
                (auth / "auth.json").write_text('{"OPENAI_API_KEY":"loopback-test"}')
                adapter = CodexAppAdapter(
                    {
                        "env": {
                            "CODEX_HOME": str(auth),
                            "OPENAI_BASE_URL": url + "/v1",
                            "OPENAI_API_KEY": "loopback-test",
                            "HTTPS_PROXY": url,
                            "ALL_PROXY": url,
                        }
                    }
                )
                cache = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "models_cache.json"
                if not cache.is_file():
                    server.shutdown()
                    self.skipTest("local Codex model catalog required")
                entry = json.loads(cache.read_text())["models"][0]
                model = entry["slug"]
                adapter._catalog = {model: entry}
                stack.enter_context(patch.object(adapter, "preflight", AsyncMock(return_value={})))
                command = codex.app_server_command
                stack.enter_context(
                    patch.object(
                        codex,
                        "app_server_command",
                        lambda binary, catalog: command(binary, catalog, {"openai_base_url": url + "/v1"}),
                    )
                )
                caps = {"model_admission": {"model": model, "source": "cli:codex"}}
            started = {}

            async def launch(key, previous=None):
                work = root / key
                work.mkdir(exist_ok=True)

                async def emit(event):
                    if event["type"] == "started":
                        started[key] = event

                ctx = ExecutionContext(
                    None,
                    emit,
                    AsyncMock(),
                    AsyncMock(),
                    str(work),
                    url + "/mcp",
                    key,
                    report_model_usage=AsyncMock(),
                )
                spec = {
                    "mode": "single_round",
                    "requires_session_resume": True,
                    "session": ({"action": "resume", "id": previous} if previous else {"action": "new"}),
                    "model": model,
                    "execution_id": key,
                    "instance_id": key,
                    "project_id": "team",
                    "node_id": "n",
                    "owner": "local",
                    "role_id": "reviewer",
                    "prompt": "BOUND_" + key,
                    "model_admission": caps["model_admission"],
                    "system_prompt": "PRIVATE_" + key,
                    "tools": [
                        {
                            "id": "read_marker_" + key,
                            "name": "read_marker_" + key,
                            "description": "Read",
                            "input_schema": {"type": "object", "properties": {}},
                        }
                    ],
                }
                return await adapter.run(spec, ctx)

            work = [asyncio.create_task(launch(key)) for key in ("A", "B")]
            try:
                async with asyncio.timeout(25):
                    while len(received) < 2:
                        for task in work:
                            if task.done():
                                self.fail(str(task.result()))
                        await asyncio.sleep(0.04)
                self.assertNotIn("PRIVATE_A", received["BOUND_B"][0])
                self.assertIn("PRIVATE_B", received["BOUND_B"][0])
                for key, peer in (("A", "B"), ("B", "A")):
                    self.assertIn("read_marker_" + key, received["BOUND_" + key][0])
                    self.assertNotIn("read_marker_" + peer, received["BOUND_" + key][0])
                self.assertNotEqual(started["A"]["session_id"], started["B"]["session_id"])
                self.assertEqual(started["A"]["handle"]["pid"], started["B"]["handle"]["pid"])
                self.assertNotEqual(started["A"]["handle"], started["B"]["handle"])
                self.assertTrue(await adapter.cancel("A"))
                try:
                    outcome = await asyncio.wait_for(work[0], 12)
                except asyncio.CancelledError as exc:
                    outcome = exc.outcome
                self.assertEqual("stopped", outcome["reason"])
                self.assertFalse(work[1].done())
                held.set()
                result = await asyncio.wait_for(work[1], 15)
                self.assertEqual("completed", result["reason"], result)
                if backend == "deepseek":
                    self.assertEqual([("Bearer B", "read_marker_B")], tool_calls)
                if backend == "codex":
                    # Verify native paginated history survives a host restart.
                    sid = result["session_id"]
                    await adapter.close()
                    adapter = CodexAppAdapter(adapter.config)
                    adapter._catalog = {model: entry}
                    stack.enter_context(patch.object(adapter, "preflight", AsyncMock(return_value={})))
                    previous = len(received["BOUND_B"])
                    resumed = await launch("B", sid)
                    self.assertEqual("completed", resumed["reason"], resumed)
                    self.assertEqual(sid, resumed["session_id"])
                    self.assertGreater(len(received["BOUND_B"]), previous)
                    # Generate a genuine legacy private-home session, including its
                    # native index, then remove the new-style ownership marker.
                    from cordate.util import digest

                    legacy = next((root / "B" / "codex-sessions").rglob(digest(sid))).parent
                    factory = adapter._host
                    with patch.object(
                        adapter, "_host", lambda home, entry, env, auth: factory(legacy, entry, env, auth)
                    ):
                        old = await launch("B")
                    self.assertEqual("completed", old["reason"])
                    (legacy / digest(old["session_id"])).unlink()
                    await adapter.close()
                    adapter = CodexAppAdapter(adapter.config)
                    adapter._catalog = {model: entry}
                    stack.enter_context(patch.object(adapter, "preflight", AsyncMock(return_value={})))
                    restored = await launch("B", old["session_id"])
                    self.assertEqual(
                        ("completed", old["session_id"]), (restored["reason"], restored["session_id"])
                    )
            finally:
                held.set()
                await asyncio.gather(*work, return_exceptions=True)
                await adapter.close()
                server.shutdown()
                thread.join()

    @unittest.skipUnless(shutil.which("codex"), "requires Codex CLI")
    async def test_codex(self):
        await self.exercise("codex")

    @unittest.skipUnless(__import__("importlib").util.find_spec("deepseek_harness"), "requires Harness SDK")
    async def test_deepseek(self):
        await self.exercise("deepseek")

    @unittest.skipUnless(installed(runtime_directory()), "requires installed Pi SDK")
    async def test_pi(self):
        await self.exercise("pi")
