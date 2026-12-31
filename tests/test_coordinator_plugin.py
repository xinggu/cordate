"""Operator-side task center and controlled dispatch MCP coverage."""

from __future__ import annotations

import json
import unittest
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

from cordate import workbench_projects
from cordate.errors import ResearchError


class _FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = {} if data is None else data
        self.is_error = status_code >= 400

    def json(self):
        return self._data


class _FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.response


def _row(key="local:alpha", *, url="http://127.0.0.1:9001", **extra):
    row = {
        "key": key,
        "project_id": "project-alpha",
        "name": "Alpha",
        "node_id": "node-alpha",
        "node_name": "Alpha node",
        "root": "/tmp/alpha",
        **extra,
    }
    if url is not None:
        row["url"] = url
    return row


class WorkbenchProjectsTaskCenterTests(unittest.IsolatedAsyncioTestCase):
    TOKEN = "operator-token-secret"

    def wire(self, stack, rows, response, *, base="http://127.0.0.1:9001"):
        client = _FakeClient(response)
        context = AsyncMock(return_value=(base, {"spaces": {}}, self.TOKEN))
        stack.enter_context(patch.object(workbench_projects, "_projects", return_value=rows))
        stack.enter_context(patch.object(workbench_projects, "_node_context", new=context))
        stack.enter_context(
            patch.object(workbench_projects.httpx, "AsyncClient", return_value=client)
        )
        return client, context

    async def test_empty_project_with_multiple_projects_is_ambiguous(self):
        rows = [
            _row("local:alpha"),
            _row("local:beta", url="http://127.0.0.1:9002", project_id="project-beta", name="Beta"),
        ]
        context = AsyncMock()
        with patch.object(workbench_projects, "_projects", return_value=rows), patch.object(
            workbench_projects, "_node_context", new=context
        ):
            with self.assertRaises(ResearchError) as caught:
                await workbench_projects.task_center()
        self.assertEqual("ambiguous_selection", caught.exception.code)
        self.assertEqual(
            {"local:alpha", "local:beta"},
            {choice["key"] for choice in caught.exception.details["choices"]},
        )
        context.assert_not_awaited()

    async def test_empty_project_auto_selects_the_only_running_project(self):
        rows = [
            _row("local:alpha"),
            _row(
                "local:beta",
                url=None,
                project_id="project-beta",
                name="Beta",
            ),
        ]
        page = {"items": [{"task_id": "tasks/one"}], "next_cursor": None}
        with ExitStack() as stack:
            client, context = self.wire(stack, rows, _FakeResponse(200, page))
            result = await workbench_projects.task_center(action="list")
        self.assertEqual(page, result)
        self.assertEqual("local:alpha", context.await_args.args[1]["key"])
        self.assertEqual("http://127.0.0.1:9001/api/workbench/tasks", client.calls[0]["url"])

    async def test_node_not_running_is_reported_before_http(self):
        rows = [_row("local:alpha", url=None)]
        for project in ("local:alpha", ""):
            with self.subTest(project=project), ExitStack() as stack:
                context = AsyncMock()
                stack.enter_context(
                    patch.object(workbench_projects, "_projects", return_value=rows)
                )
                stack.enter_context(patch.object(workbench_projects, "_node_context", new=context))
                client = _FakeClient(_FakeResponse(200, {}))
                stack.enter_context(
                    patch.object(
                        workbench_projects.httpx, "AsyncClient", return_value=client
                    )
                )
                with self.assertRaises(ResearchError) as caught:
                    await workbench_projects.task_center(project, action="list")
                self.assertEqual("node_not_running", caught.exception.code)
                self.assertEqual("项目节点未启动", caught.exception.message)
                context.assert_not_awaited()
                self.assertEqual([], client.calls)

    async def test_list_forwards_only_nonempty_filters_and_token(self):
        page = {"items": [], "next_cursor": "next", "facets": {"status": {}}}
        with ExitStack() as stack:
            client, context = self.wire(stack, [_row()], _FakeResponse(200, page))
            result = await workbench_projects.task_center(
                "local:alpha",
                action="list",
                status="active",
                kind="task",
                role="researcher",
                dispatch_mode="active_trigger",
                eligibility="eligible",
                q="proof",
                cursor="cursor-1",
                limit=50,
            )
        self.assertEqual(page, result)
        self.assertEqual(1, len(client.calls))
        call = client.calls[0]
        self.assertEqual("GET", call["method"])
        self.assertEqual("http://127.0.0.1:9001/api/workbench/tasks", call["url"])
        self.assertEqual(
            {
                "q": "proof",
                "status": "active",
                "kind": "task",
                "role": "researcher",
                "dispatch_mode": "active_trigger",
                "eligibility": "eligible",
                "cursor": "cursor-1",
                "limit": 50,
            },
            call["params"],
        )
        self.assertEqual({"Authorization": "Bearer " + self.TOKEN}, call["headers"])
        self.assertNotIn(self.TOKEN, json.dumps(result))
        self.assertTrue(context.await_args.kwargs["detail"])
        self.assertEqual("", context.await_args.kwargs["configuration"])

    async def test_list_omits_empty_filters_and_passes_default_limit(self):
        with ExitStack() as stack:
            client, _ = self.wire(stack, [_row()], _FakeResponse(200, {"items": []}))
            await workbench_projects.task_center("local:alpha", action="list")
        self.assertEqual({"limit": 30}, client.calls[0]["params"])

    async def test_get_url_encodes_task_id(self):
        task_id = "tasks/记录 1?x=y#frag"
        detail = {"task_id": task_id, "title": "示例"}
        with ExitStack() as stack:
            client, _ = self.wire(stack, [_row()], _FakeResponse(200, detail))
            result = await workbench_projects.task_center(
                "local:alpha", action="get", task_id=task_id
            )
        self.assertEqual(detail, result)
        call = client.calls[0]
        self.assertEqual("GET", call["method"])
        self.assertEqual(
            "http://127.0.0.1:9001/api/workbench/tasks/" + quote(task_id, safe=""),
            call["url"],
        )
        self.assertIn("%2F", call["url"])
        self.assertEqual({"Authorization": "Bearer " + self.TOKEN}, call["headers"])
        self.assertIsNone(call.get("json"))
        self.assertNotIn(self.TOKEN, json.dumps(result))

    async def test_get_requires_task_id(self):
        with patch.object(workbench_projects, "_projects") as projects:
            with self.assertRaises(ResearchError) as caught:
                await workbench_projects.task_center("local:alpha", action="get")
        self.assertEqual("invalid_arguments", caught.exception.code)
        projects.assert_not_called()

    async def test_preview_only_posts_requirements_without_task_writes(self):
        requirements = {
            "required_capabilities": ["proof"],
            "allowed_roles": ["researcher"],
            "dispatch_mode": "passive_claim",
        }
        preview = {"status": "eligible", "eligible_count": 1, "reasons": []}
        with ExitStack() as stack:
            client, _ = self.wire(stack, [_row()], _FakeResponse(200, preview))
            first = await workbench_projects.task_center(
                "local:alpha", action="preview", requirements=requirements
            )
            second = await workbench_projects.task_center("local:alpha", action="preview")
        self.assertEqual(preview, first)
        self.assertEqual(preview, second)
        self.assertEqual(2, len(client.calls))
        self.assertEqual(["POST", "POST"], [call["method"] for call in client.calls])
        self.assertEqual(
            ["http://127.0.0.1:9001/api/workbench/tasks/eligibility-preview"] * 2,
            [call["url"] for call in client.calls],
        )
        self.assertEqual(requirements, client.calls[0]["json"])
        self.assertEqual({}, client.calls[1]["json"])
        self.assertEqual(
            {"Authorization": "Bearer " + self.TOKEN}, client.calls[0]["headers"]
        )
        self.assertNotIn("/api/coordinator/tasks/dispatch", [c["url"] for c in client.calls])
        self.assertNotIn(self.TOKEN, json.dumps(first))

    async def test_preview_rejects_non_object_requirements(self):
        with patch.object(workbench_projects, "_projects") as projects:
            with self.assertRaises(ResearchError) as caught:
                await workbench_projects.task_center(
                    "local:alpha", action="preview", requirements=["proof"]
                )
        self.assertEqual("invalid_arguments", caught.exception.code)
        projects.assert_not_called()

    async def test_task_center_error_response_is_converted_to_research_error(self):
        error = {
            "error": {
                "code": "invalid_task_requirements",
                "message": "未知的资格条件字段",
                "details": {"fields": ["unexpected"]},
            }
        }
        with ExitStack() as stack:
            client, _ = self.wire(stack, [_row()], _FakeResponse(400, error))
            with self.assertRaises(ResearchError) as caught:
                await workbench_projects.task_center(
                    "local:alpha", action="preview", requirements={"unexpected": True}
                )
        self.assertEqual("invalid_task_requirements", caught.exception.code)
        self.assertEqual({"fields": ["unexpected"]}, caught.exception.details)
        self.assertEqual(1, len(client.calls))


class WorkbenchProjectsDispatchTests(unittest.IsolatedAsyncioTestCase):
    TOKEN = "operator-token-secret"

    def wire(self, stack, rows, response, *, base="http://127.0.0.1:9001/s/alternate"):
        client = _FakeClient(response)
        context = AsyncMock(return_value=(base, {"spaces": {}}, self.TOKEN))
        stack.enter_context(patch.object(workbench_projects, "_projects", return_value=rows))
        stack.enter_context(patch.object(workbench_projects, "_node_context", new=context))
        stack.enter_context(
            patch.object(workbench_projects.httpx, "AsyncClient", return_value=client)
        )
        return client, context

    async def test_dispatch_sends_only_provided_body_fields_and_headers(self):
        server_result = {
            "status": "committed",
            "operation_id": "op-1",
            "receipt": {"status": "committed", "operation_id": "op-1"},
            "result": {"record_ids": ["r1"]},
            "requirements": {"dispatch_mode": "active_trigger"},
            "eligible_groups": ["workers"],
            "dispatch": {"mode": "active_trigger"},
            "reconcile_requested": True,
        }
        fields = {"body": "verify the lemma"}
        with ExitStack() as stack:
            client, context = self.wire(stack, [_row()], _FakeResponse(200, server_result))
            with patch.object(workbench_projects, "new_id") as new_id:
                result = await workbench_projects.dispatch_task(
                    "local:alpha",
                    "note_task",
                    fields,
                    request_id="op-1",
                    replace_id="draft-9",
                    expected_revision=4,
                    configuration="alternate",
                )
        self.assertEqual(server_result, result)
        new_id.assert_not_called()
        self.assertEqual(1, len(client.calls))
        call = client.calls[0]
        self.assertEqual("POST", call["method"])
        self.assertEqual(
            "http://127.0.0.1:9001/s/alternate/api/coordinator/tasks/dispatch",
            call["url"],
        )
        self.assertEqual(
            {
                "rule": "note_task",
                "fields": fields,
                "replace_id": "draft-9",
                "expected_revision": 4,
            },
            call["json"],
        )
        self.assertEqual(
            {
                "Authorization": "Bearer " + self.TOKEN,
                "X-Operation-ID": "op-1",
            },
            call["headers"],
        )
        self.assertTrue(context.await_args.kwargs["detail"])
        self.assertEqual("alternate", context.await_args.kwargs["configuration"])
        self.assertNotIn(self.TOKEN, json.dumps(result))

    async def test_dispatch_generates_operation_id_and_omits_unset_optional_fields(self):
        with ExitStack() as stack:
            client, _ = self.wire(
                stack, [_row()], _FakeResponse(200, {"status": "committed"})
            )
            with patch.object(
                workbench_projects, "new_id", return_value="coordinator_generated"
            ) as new_id:
                await workbench_projects.dispatch_task("local:alpha", "note_task", {})
        new_id.assert_called_once_with("coordinator")
        call = client.calls[0]
        self.assertEqual({"rule": "note_task", "fields": {}}, call["json"])
        self.assertEqual("coordinator_generated", call["headers"]["X-Operation-ID"])
        self.assertEqual("Bearer " + self.TOKEN, call["headers"]["Authorization"])

    async def test_dispatch_reuses_request_id_on_retries(self):
        committed = {
            "status": "committed",
            "operation_id": "fixed-op",
            "receipt": {"status": "committed", "operation_id": "fixed-op"},
        }
        with ExitStack() as stack:
            client, _ = self.wire(stack, [_row()], _FakeResponse(200, committed))
            with patch.object(workbench_projects, "new_id") as new_id:
                first = await workbench_projects.dispatch_task(
                    "local:alpha", "note_task", {"body": "same"}, request_id="fixed-op"
                )
                second = await workbench_projects.dispatch_task(
                    "local:alpha", "note_task", {"body": "same"}, request_id="fixed-op"
                )
        new_id.assert_not_called()
        self.assertEqual(first, second)
        self.assertEqual(2, len(client.calls))
        self.assertEqual(
            ["fixed-op", "fixed-op"],
            [call["headers"]["X-Operation-ID"] for call in client.calls],
        )
        self.assertEqual(
            [{"rule": "note_task", "fields": {"body": "same"}}] * 2,
            [call["json"] for call in client.calls],
        )

    async def test_dispatch_validates_rule_and_fields_before_network(self):
        for rule, fields in (("", {"body": "x"}), ("   ", {"body": "x"}), ("note_task", ["x"])):
            with self.subTest(rule=rule, fields=fields), patch.object(
                workbench_projects, "_projects"
            ) as projects:
                with self.assertRaises(ResearchError) as caught:
                    await workbench_projects.dispatch_task("local:alpha", rule, fields)
                self.assertEqual("invalid_arguments", caught.exception.code)
                projects.assert_not_called()

    async def test_server_error_is_converted_to_research_error(self):
        error = {
            "error": {
                "code": "operation_conflict",
                "message": "operation_id 已被不同的请求使用",
                "details": {"operation_id": "op-1"},
            }
        }
        with ExitStack() as stack:
            client, _ = self.wire(stack, [_row()], _FakeResponse(409, error))
            with self.assertRaises(ResearchError) as caught:
                await workbench_projects.dispatch_task(
                    "local:alpha", "note_task", {"body": "x"}, request_id="op-1"
                )
        self.assertEqual("operation_conflict", caught.exception.code)
        self.assertEqual("operation_id 已被不同的请求使用", caught.exception.message)
        self.assertEqual({"operation_id": "op-1"}, caught.exception.details)
        self.assertEqual(1, len(client.calls))


class CoordinatorPluginToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_tools_registered_with_bilingual_safety_descriptions_and_schema(self):
        from cordate.workbench_plugin import create_server

        for language in ("zh-CN", "en"):
            with self.subTest(language=language):
                server = create_server(language=language)
                tools = {tool.name: tool for tool in await server.list_tools()}
                self.assertTrue(
                    {
                        "open_workbench",
                        "project_status",
                        "task_center",
                        "dispatch_task",
                        "manage_project",
                        "configuration_directories",
                        "configure_environment",
                        "update_model_catalog",
                    }.issubset(tools)
                )
                task_desc = tools["task_center"].description
                dispatch_desc = tools["dispatch_task"].description
                self.assertTrue(task_desc)
                self.assertTrue(dispatch_desc)

                task_schema = tools["task_center"].inputSchema
                self.assertEqual(
                    ["list", "get", "preview"], task_schema["properties"]["action"]["enum"]
                )
                self.assertEqual(30, task_schema["properties"]["limit"]["default"])
                self.assertIn("requirements", task_schema["properties"])
                dispatch_schema = tools["dispatch_task"].inputSchema
                self.assertEqual(
                    ["project", "rule", "fields"], dispatch_schema["required"]
                )
                self.assertEqual(
                    "integer",
                    dispatch_schema["properties"]["expected_revision"]["anyOf"][0]["type"],
                )

                if language == "zh-CN":
                    for needle in ("只读", "默认 30", "无副作用", "不写状态", "不启动执行"):
                        self.assertIn(needle, task_desc)
                    for needle in (
                        "确认",
                        "request_id",
                        "不得自动",
                        "审核",
                        "result",
                        "replace_id",
                        "required_capabilities",
                        "allowed_roles",
                        "allowed_models",
                        "allowed_executors",
                        "dispatch_mode",
                        "伪造能力标签",
                    ):
                        self.assertIn(needle, dispatch_desc)
                else:
                    for needle in (
                        "default 30",
                        "without side effects",
                        "never writes state",
                        "starts execution",
                    ):
                        self.assertIn(needle, task_desc)
                    for needle in (
                        "confirm",
                        "request_id",
                        "Never retry",
                        "result",
                        "replace_id",
                        "required_capabilities",
                        "allowed_roles",
                        "allowed_models",
                        "allowed_executors",
                        "dispatch_mode",
                        "fabricate capability labels",
                    ):
                        self.assertIn(needle, dispatch_desc)

    async def test_tool_wrappers_delegate_and_map_research_errors(self):
        from cordate.workbench_plugin import create_server

        server = create_server(language="en")
        page = {"items": [], "next_cursor": None}
        committed = {"status": "committed", "operation_id": "op-1"}
        with patch.object(
            workbench_projects, "task_center", new=AsyncMock(return_value=page)
        ) as center, patch.object(
            workbench_projects, "dispatch_task", new=AsyncMock(return_value=committed)
        ) as dispatch:
            listed = json.loads(
                (
                    await server.call_tool(
                        "task_center",
                        {
                            "project": "local:alpha",
                            "action": "list",
                            "q": "proof",
                            "limit": 10,
                            "requirements": {"allowed_roles": ["researcher"]},
                            "configuration": "alternate",
                        },
                    )
                )[0].text
            )
            sent = json.loads(
                (
                    await server.call_tool(
                        "dispatch_task",
                        {
                            "project": "local:alpha",
                            "rule": "note_task",
                            "fields": {"body": "proof"},
                            "request_id": "op-1",
                            "replace_id": "draft-9",
                            "expected_revision": 2,
                            "configuration": "alternate",
                        },
                    )
                )[0].text
            )
        self.assertEqual(page, listed)
        self.assertEqual(committed, sent)
        self.assertEqual(("local:alpha",), center.await_args.args)
        self.assertEqual(
            {
                "action": "list",
                "task_id": "",
                "status": "",
                "kind": "",
                "role": "",
                "dispatch_mode": "",
                "eligibility": "",
                "q": "proof",
                "cursor": "",
                "limit": 10,
                "requirements": {"allowed_roles": ["researcher"]},
                "configuration": "alternate",
            },
            center.await_args.kwargs,
        )
        self.assertEqual(("local:alpha", "note_task", {"body": "proof"}), dispatch.await_args.args)
        self.assertEqual(
            {
                "request_id": "op-1",
                "replace_id": "draft-9",
                "expected_revision": 2,
                "configuration": "alternate",
            },
            dispatch.await_args.kwargs,
        )

        with patch.object(
            workbench_projects,
            "task_center",
            new=AsyncMock(
                side_effect=ResearchError(
                    "ambiguous_selection", "请用列表中的标识选择", {"choices": [{"key": "local:alpha"}]}
                )
            ),
        ):
            ambiguous = json.loads(
                (await server.call_tool("task_center", {"project": ""}))[0].text
            )
        self.assertEqual("needs_selection", ambiguous["status"])
        self.assertEqual("ambiguous_selection", ambiguous["error"]["code"])

        with patch.object(
            workbench_projects,
            "dispatch_task",
            new=AsyncMock(
                side_effect=ResearchError(
                    "node_not_running", "项目节点未启动", {"project": "local:alpha"}
                )
            ),
        ):
            blocked = json.loads(
                (
                    await server.call_tool(
                        "dispatch_task",
                        {
                            "project": "local:alpha",
                            "rule": "note_task",
                            "fields": {"body": "proof"},
                        },
                    )
                )[0].text
            )
        self.assertEqual("blocked", blocked["status"])
        self.assertEqual("node_not_running", blocked["error"]["code"])
        self.assertEqual("The project node is offline.", blocked["error"]["message"])


if __name__ == "__main__":
    unittest.main()
