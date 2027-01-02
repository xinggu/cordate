"""Generic reference-profile integration; controlled providers, no model calls."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from cordate.errors import ResearchError
from cordate.extensions import install_extensions
from cordate_executors.own_api import ResponsesAdapter


class TerminalToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from test_executors import ExecutorFixture, spec, terminal, sse, completed

        self.f = ExecutorFixture()
        await self.f.asyncSetUp()
        self.spec, self.terminal, self.sse, self.completed = (
            spec,
            terminal,
            sse,
            completed,
        )
        self.tool = {
            "id": "submit_notes",
            "name": "submit_notes",
            "description": "Submit this assignment",
            "input_schema": {"type": "object", "properties": {}},
            "ends_round": True,
        }

    async def asyncTearDown(self):
        await self.f.asyncTearDown()

    def call(self, call_id="submit-one"):
        return {
            "type": "function_call",
            "name": "submit_notes",
            "call_id": call_id,
            "arguments": "{}",
        }

    async def test_successful_terminal_tool_ends_without_a_second_provider_request(
        self,
    ):
        requests = []

        def transport(request):
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                content=self.sse(
                    self.completed(
                        self.terminal(
                            output=[self.call(), self.call("must-not-execute")]
                        )
                    )
                ),
            )

        adapter = ResponsesAdapter(
            {"kind": "custom_api"}, client=self.f.client(transport)
        )
        result = await adapter.run(self.spec(tools=[self.tool]), self.f.context)
        self.assertEqual(1, len(requests))
        self.assertEqual(1, len(self.f.invocations))
        self.assertTrue(result["ended_confirmed"])
        self.assertEqual("completed", result["reason"])
        self.assertEqual({"items": []}, json.loads(result["output"]))
        self.assertEqual(15, result["usage"]["tokens"])

    async def test_failed_terminal_submission_keeps_same_worker_tool_loop(self):
        requests = []
        invocations = []

        async def invoke(tool, arguments, call_id):
            invocations.append(call_id)
            return (
                {"status": "failed", "error": {"code": "invalid_submission"}}
                if len(invocations) == 1
                else {"status": "completed", "result": {"accepted": True}}
            )

        self.f.context.invoke = invoke

        def transport(request):
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                content=self.sse(
                    self.completed(
                        self.terminal(
                            "response-" + str(len(requests)), output=[self.call()]
                        )
                    )
                ),
            )

        adapter = ResponsesAdapter(
            {"kind": "custom_api"}, client=self.f.client(transport)
        )
        result = await adapter.run(self.spec(tools=[self.tool]), self.f.context)
        self.assertEqual(2, len(requests))
        self.assertEqual(2, len(invocations))
        self.assertEqual(30, result["usage"]["tokens"])
        self.assertEqual({"accepted": True}, json.loads(result["output"]))

    async def test_model_result_cannot_declare_an_ordinary_tool_terminal(self):
        requests = []

        async def invoke(*args):
            return {"status": "completed", "result": {"ends_round": True}}

        self.f.context.invoke = invoke

        def transport(request):
            requests.append(request)
            result = (
                self.terminal("response-" + str(len(requests)), output=[self.call()])
                if len(requests) == 1
                else self.terminal("response-two")
            )
            return httpx.Response(200, content=self.sse(self.completed(result)))

        adapter = ResponsesAdapter(
            {"kind": "custom_api"}, client=self.f.client(transport)
        )
        tool = copy.deepcopy(self.tool)
        tool.pop("ends_round")
        result = await adapter.run(self.spec(tools=[tool]), self.f.context)
        self.assertEqual(2, len(requests))
        self.assertEqual("Done.", result["output"])

    async def test_message_history_is_preserved_and_not_replayed_after_a_tool(self):
        history = [
            {"role": "user", "content": "Original meeting agenda."},
            {"role": "assistant", "content": "Scientist's previous contribution."},
            {"role": "user", "content": "Critic's follow-up question."},
        ]
        requests = []

        def transport(request):
            requests.append(json.loads(request.content))
            output = [self.call()] if len(requests) == 1 else None
            return httpx.Response(
                200,
                content=self.sse(
                    self.completed(
                        self.terminal("response-" + str(len(requests)), output=output)
                    )
                ),
            )

        adapter = ResponsesAdapter(
            {"kind": "custom_api"}, client=self.f.client(transport)
        )
        tool = copy.deepcopy(self.tool)
        tool.pop("ends_round")
        result = await adapter.run(
            self.spec(
                tools=[tool],
                input_messages=history,
                prompt="unused flattened text",
                system_prompt="Original scientist role.",
            ),
            self.f.context,
        )
        self.assertEqual("completed", result["reason"])
        self.assertEqual(history, requests[0]["input"])
        self.assertEqual("Original scientist role.", requests[0]["instructions"])
        self.assertEqual("Original scientist role.", requests[1]["instructions"])
        self.assertEqual("response-1", requests[1]["previous_response_id"])
        self.assertEqual(
            ["function_call_output"], [x["type"] for x in requests[1]["input"]]
        )


class ConversationPromptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from test_runtime import RuntimeTests, CAPS

        self.f = RuntimeTests()
        await self.f.asyncSetUp()
        self.caps = {
            **CAPS,
            "separate_system_prompt": True,
            "conversation_messages": True,
        }
        self.history = [
            {"role": "user", "content": "Discuss this research question."},
            {"role": "assistant", "content": "First scientific argument."},
            {"role": "user", "content": "Check the counterexample."},
        ]

    async def asyncTearDown(self):
        await self.f.asyncTearDown()

    def install(self, payload):
        self.f.runtime.extensions = [
            SimpleNamespace(prompt=lambda *args: payload, reconcile=lambda: None)
        ]

    async def test_snapshot_preserves_messages_and_retires_text_after_real_exit(self):
        self.install({"system": "Original role", "messages": self.history})
        spec = await self.f.begin(caps=self.caps)
        identity = {"role": "user", "content": "\n\n本轮实例编号为 " + self.f.iid + "。"}
        self.assertEqual(self.history, spec["input_messages"][:-1])
        context = spec["input_messages"][-1]
        self.assertEqual(identity["role"], context["role"])
        self.assertTrue(spec["system_prompt"].startswith("## 项目目标状态"))
        self.assertIn("## 材料目录", spec["system_prompt"])
        self.assertNotIn("## 材料使用权限", context["content"])
        self.assertTrue(context["content"].endswith(identity["content"]))
        self.assertTrue(spec["system_prompt"].endswith("Original role"))
        self.assertEqual("", spec["prompt"])
        await self.f.finish(spec, output="Conclusion")
        saved = self.f.runtime.get_execution(spec["execution_id"])
        self.assertNotIn("input_messages", saved["spec"])
        self.assertNotIn("system_prompt", saved["spec"])
        self.assertEqual(1, self.f.runtime.list_instances()[0]["cycles"])

    async def test_structured_role_keeps_required_assets_and_runtime_context(self):
        (self.f.root / "assets").mkdir(exist_ok=True)
        (self.f.root / "assets/protocol.md").write_text("Read the exact source version.")
        self.f.role["required_assets"] = ["assets/protocol.md"]
        await self.f.reload()
        self.install({"system": "Independent reviewer", "user": "Review the claim."})
        spec = await self.f.begin(caps=self.caps)
        self.assertTrue(spec["system_prompt"].endswith("Independent reviewer"))
        self.assertNotIn("Read the exact source version.", spec["system_prompt"])
        self.assertIn("Read the exact source version.", spec["prompt"])
        self.assertIn("## 材料使用权限", spec["system_prompt"])
        self.assertIn("Review the claim.", spec["prompt"])
        self.assertNotIn("Original role.", spec["prompt"])

    async def test_conversation_capability_is_required_before_admission(self):
        self.install({"system": "Original role", "messages": self.history})
        with self.assertRaises(ResearchError) as caught:
            await self.f.runtime.prepare_execution(
                self.f.iid, capabilities={**self.caps, "conversation_messages": False}
            )
        self.assertEqual("capability_mismatch", caught.exception.code)
        self.assertFalse(self.f.store.list_local("executions"))

    async def test_history_cannot_inject_system_roles_or_override_execution_fields(
        self,
    ):
        invalid = [
            {"system": "Role", "messages": [{"role": role, "content": "text"}]}
            for role in ("system", "developer", "tool", {}, None)
        ] + [
            {"system": "Role", "messages": []},
            {"system": "Role", "messages": [{"role": "user", "content": {}}]},
            {"system": "Role", "messages": self.history, "tools": []},
            {"system": "Role", "messages": self.history, "user": "duplicate"},
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                self.install(payload)
                with self.assertRaises(ResearchError) as caught:
                    await self.f.runtime.prepare_execution(
                        self.f.iid, capabilities=self.caps
                    )
                self.assertEqual("extension_protocol", caught.exception.code)
        self.assertFalse(self.f.store.list_local("executions"))

    async def test_text_hooks_append_user_input_without_changing_original_transcript(
        self,
    ):
        self.install({"system": "Role", "messages": self.history})
        self.f.runtime.extensions.insert(
            0,
            SimpleNamespace(
                prompt=lambda *args: "Earlier reference", reconcile=lambda: None
            ),
        )
        self.f.runtime.extensions.append(
            SimpleNamespace(
                prompt=lambda *args: "Later reference", reconcile=lambda: None
            )
        )
        spec = await self.f.runtime.prepare_execution(
            self.f.iid, capabilities=self.caps
        )
        self.assertEqual(self.history, spec["input_messages"][:3])
        self.assertEqual(
            ["user", "user"], [m["role"] for m in spec["input_messages"][3:]]
        )
        self.assertIn("Earlier reference", spec["input_messages"][3]["content"])
        self.assertEqual("Later reference", spec["input_messages"][4]["content"])


class ExtensionLoadingTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_explicitly_selected_installed_extension_loads(self):
        loaded = []
        instance = SimpleNamespace(reconcile=lambda: None, prompt=lambda *args: "")

        class Entry:
            def __init__(self, name):
                self.name = name

            def load(self):
                loaded.append(self.name)
                return lambda node: instance

        node = SimpleNamespace(
            config=SimpleNamespace(deployment={"extensions": ["chosen"]})
        )
        with patch(
            "cordate.extensions.importlib.metadata.entry_points",
            return_value=[Entry("chosen"), Entry("other")],
        ):
            self.assertEqual([instance], await install_extensions(node))
        self.assertEqual(["chosen"], loaded)

    async def test_missing_extension_fails_without_importing_project_files(self):
        node = SimpleNamespace(
            config=SimpleNamespace(deployment={"extensions": ["absent"]})
        )
        with patch(
            "cordate.extensions.importlib.metadata.entry_points", return_value=[]
        ):
            with self.assertRaises(ResearchError) as caught:
                await install_extensions(node)
        self.assertEqual("extension_unavailable", caught.exception.code)


if __name__ == "__main__":
    unittest.main()
