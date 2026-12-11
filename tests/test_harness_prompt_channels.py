"""Exercise the actual Harness Goal command and a resumable native session on loopback."""
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from cordate_executors.base import ExecutionContext
from cordate_executors.deepseek import DeepSeekAdapter


@unittest.skipUnless(importlib.util.find_spec("deepseek_harness"), "requires the Harness SDK")
class HarnessGoalChannels(unittest.IsolatedAsyncioTestCase):
    async def test_resumed_goal_receives_new_task_as_user_and_literal_current_system_rules(self):
        requests = []

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(request)
                usage = {"input_tokens": 10, "output_tokens": 5}
                msg = {"id": f"capture-{len(requests)}", "type": "message", "role": "assistant",
                       "model": request["model"], "content": [], "usage": usage, "stop_reason": None}
                events = [
                    ("message_start", {"message": msg}),
                    ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "Partial result."}}),
                    ("content_block_stop", {"index": 0}),
                    ("message_delta", {"delta": {"stop_reason": "max_tokens"}, "usage": usage}),
                    ("message_stop", {}),
                ]
                data = "".join("event: " + t + "\ndata: " + json.dumps({"type": t, **v}) + "\n\n" for t, v in events).encode()
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        async def noop(*args, **kwargs):
            pass

        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            adapter = DeepSeekAdapter({"base_url": f"http://127.0.0.1:{server.server_port}/v1",
                                       "api_key_env": "CORDATE_TEST_HARNESS_KEY"})
            context = ExecutionContext(None, noop, noop, noop, temp, report_model_usage=noop)
            session = {"action": "new"}
            try:
                with patch.dict(os.environ, {"CORDATE_TEST_HARNESS_KEY": "local-test", "NO_PROXY": "127.0.0.1,localhost"}):
                    for turn in (1, 2):
                        instructions = f"CURRENT_RULE_{turn} " + "{{literal}}"
                        task = f"USER_MATERIAL_{turn}"
                        before = len(requests)
                        result = await adapter.run({"execution_id": f"e{turn}", "model": "deepseek-v4-pro",
                            "mode": "goal", "project_id": "project", "node_id": "node", "instance_id": "instance",
                            "role_id": "verifier", "owner": "local", "requires_session_resume": True,
                            "session": session, "tools": [], "system_prompt": instructions, "prompt": task}, context)
                        self.assertEqual("limit", result["reason"])
                        self.assertGreater(len(requests), before)
                        body = requests[before]
                        self.assertIn(instructions, str(body["system"]))
                        self.assertNotIn("USER_MATERIAL_", str(body["system"]))
                        self.assertTrue(any(m["role"] == "user" and task in str(m["content"]) for m in body["messages"]))
                        if turn == 2:
                            self.assertEqual(session["id"], result["session_id"])
                        session = {"action": "resume", "id": result["session_id"]}
            finally:
                await adapter.close()
                server.shutdown()
                thread.join()
