"""Model-visible tool checks must account for inline Responses tools."""

import asyncio
from collections import Counter
import json
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from cordate.errors import ResearchError
from cordate_executors.base import ConfirmedCancellation, ExecutionContext
from cordate_executors.codex_app import CodexAppAdapter, only_expected_tools
from cordate_executors.cli import CLIAdapter


class CodexToolSurface(unittest.TestCase):
    def test_extra_builtin_in_inline_namespace_blocks_isolation(self):
        approved = {"type": "function", "name": "state__query"}
        payload = {
            "tools": [],
            "input": [
                {
                    "type": "additional_tools",
                    "tools": [
                        {"type": "namespace", "name": "functions", "tools": [approved]}
                    ],
                }
            ],
        }
        self.assertTrue(only_expected_tools(payload, ["state__query"]))
        payload["input"][0]["tools"][0]["tools"].append(
            {"type": "custom", "name": "exec"}
        )
        self.assertFalse(only_expected_tools(payload, ["state__query"]))

    def test_top_level_tool_cannot_hide_behind_correct_inline_list(self):
        allowed = {"type": "function", "name": "state__get"}
        self.assertFalse(
            only_expected_tools(
                {
                    "tools": [{"type": "web_search"}],
                    "input": [{"type": "additional_tools", "tools": [allowed]}],
                },
                ["state__get"],
            )
        )

class CodexResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_pre_workspace_thread_keeps_original_optional_tool_set(self):
        from cordate.tools.workspace import specs
        adapter = CodexAppAdapter({"kind":"codex"})
        miss = {"reason":"not_started","error":{"code":"invalid_session","details":{"lookup":"missing_home"}}}
        success = {"reason":"completed","session_id":"old"}
        spec = {"session":{"action":"resume","id":"old"},"tools":list(specs().values()),
                "prompt":"## 材料目录\n\n- 智能体私有目录：workspace.write\n- artifacts 目录：不可用。\n\n## 角色提示词\n\n审核。"}
        with patch.object(adapter, "_run_bound", new=AsyncMock(side_effect=[miss,success])) as launch:
            self.assertEqual(success, await adapter.run(spec, None))
            self.assertEqual([], launch.await_args.args[0]["tools"])
            delivered = launch.await_args.args[0]["prompt"]
            self.assertNotIn("workspace.write", delivered)
            self.assertIn("此续接会话无私有文件工具", delivered)
            self.assertTrue(delivered.endswith("## 角色提示词\n\n审核。"))
        spec["required_tools"] = ["workspace.write"]
        with patch.object(adapter, "_run_bound", new=AsyncMock(return_value=miss)) as launch:
            self.assertEqual(miss, await adapter.run(spec, None))
            self.assertEqual(1, launch.await_count)

    async def test_account_catalog_model_is_eligible_only_after_its_tool_surface_is_verified(self):
        model = "account-model"
        adapter = CodexAppAdapter({"kind": "codex"})
        entry = {"slug": model, "supported_reasoning_levels": [{"effort": "low"}]}

        async def catalog(*args, **kwargs):
            models = [] if "--bundled" in args else [entry]
            proc = AsyncMock()
            proc.returncode = 0
            proc.communicate.return_value = (json.dumps({"models": models}).encode(), b"")
            return proc

        with (patch.object(CLIAdapter, "preflight", AsyncMock(return_value={
            "available": True, "context_isolation": True, "reasoning_effort": True,
        })), patch("asyncio.create_subprocess_exec", side_effect=catalog),
              patch("cordate_executors.codex_app.verify_tool_surface", new_callable=AsyncMock) as check):
            check.return_value = True
            report = await adapter.preflight(model)
            self.assertEqual(["low"], report["reasoning_efforts"])
            check.assert_awaited_once_with(adapter.command, entry)

    async def test_cold_preflights_share_probes_and_each_model_keeps_its_tool_gate(self):
        adapter = CodexAppAdapter({"kind":"codex", "command":sys.executable})
        models = ("fixture-a", "fixture-b")
        entries = [{"slug":model, "supported_reasoning_levels":[{"effort":effort}]}
                   for model, effort in zip(models, ("low", "high"), strict=True)]
        held, release = asyncio.Event(), asyncio.Event()
        surfaces = Counter()

        async def version(*args, **kwargs):
            self.assertEqual((sys.executable, "--version"), args)
            await asyncio.sleep(0)
            proc = AsyncMock(returncode=0)
            proc.communicate.return_value = (b"fixture-cli-version", b"")
            return proc

        async def schema():
            await asyncio.sleep(0)
            adapter._effort_protocol = adapter._resume_protocol = adapter._steer_protocol = True
            return True

        async def catalog(*args):
            await asyncio.sleep(0)
            return {"models":entries}

        async def surface(_command, entry):
            model = entry["slug"]
            surfaces[model] += 1
            if model == models[0]:
                held.set()
                await release.wait()
            return True

        with (patch("asyncio.create_subprocess_exec", side_effect=version) as versions,
              patch.object(adapter, "_supports_isolated_threads", side_effect=schema) as schemas,
              patch("cordate.executor_catalog.read_codex_directory", side_effect=catalog) as catalogs,
              patch("cordate_executors.codex_app.verify_tool_surface", side_effect=surface)):
            callers = [[asyncio.create_task(adapter.preflight(model)) for _ in range(16)] for model in models]
            tasks = [task for siblings in callers for task in siblings]
            try:
                await asyncio.wait_for(held.wait(), 2)
                callers[0][0].cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await callers[0][0]
                other = await asyncio.wait_for(asyncio.gather(*callers[1]), 2)
                self.assertTrue(all(r["model_admission"]["model"] == models[1] and r["reasoning_efforts"] == ["high"]
                                    for r in other))
                self.assertTrue(all(not task.done() for task in callers[0][1:]))
                release.set()
                same = await asyncio.wait_for(asyncio.gather(*callers[0][1:]), 2)
                self.assertTrue(all(r["model_admission"]["model"] == models[0] and r["reasoning_efforts"] == ["low"]
                                    for r in same))
                self.assertEqual(Counter({models[0]:1, models[1]:1}), surfaces)
                self.assertEqual((1, 1, 1), (versions.await_count, schemas.await_count, catalogs.await_count))
            finally:
                release.set()
                await asyncio.gather(*tasks, return_exceptions=True)
                await adapter.close()

    async def test_probe_failure_is_shared_and_retry_keeps_adapter_catalogs_separate(self):
        model = "fixture"
        first = CodexAppAdapter({"env":{"CODEX_HOME":"first-fixture"}})
        second = CodexAppAdapter({"env":{"CODEX_HOME":"second-fixture"}})
        opened, release = asyncio.Event(), asyncio.Event()
        attempts = Counter()

        async def catalog(_command, _directory, env):
            home = env["CODEX_HOME"]
            attempts[home] += 1
            if home == "first-fixture" and attempts[home] == 1:
                opened.set()
                await release.wait()
                raise OSError("probe failed")
            return {"models":[{"slug":model, "default_reasoning_level":home}]}

        base = {"available":True, "context_isolation":True, "reasoning_effort":False}
        with (patch.object(CLIAdapter, "preflight", AsyncMock(return_value=base)),
              patch("cordate.executor_catalog.read_codex_directory", side_effect=catalog),
              patch("cordate_executors.codex_app.verify_tool_surface", new_callable=AsyncMock) as check):
            check.side_effect = [True, False, True]
            callers = [asyncio.create_task(first.preflight(model)) for _ in range(8)]
            try:
                await asyncio.wait_for(opened.wait(), 2)
                await second.preflight(model)
                release.set()
                failures = await asyncio.gather(*callers, return_exceptions=True)
                self.assertTrue(all(isinstance(exc, ResearchError) and exc.code == "model_preflight_failed"
                                    for exc in failures))
                with self.assertRaises(ResearchError) as denied:
                    await first.preflight(model)
                self.assertEqual("capability_mismatch", denied.exception.code)
                await first.preflight(model)
                self.assertEqual(Counter({"first-fixture":2, "second-fixture":1}), attempts)
                self.assertEqual(["second-fixture", "first-fixture", "first-fixture"],
                                 [call.args[1]["default_reasoning_level"] for call in check.await_args_list])
            finally:
                release.set()
                await asyncio.gather(*callers, return_exceptions=True)
                await asyncio.gather(first.close(), second.close())

    async def test_shutdown_drains_a_probe_even_after_its_only_waiter_is_cancelled(self):
        adapter = CodexAppAdapter({})
        entered, release, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def catalog(*args):
            entered.set()
            await release.wait()
            exited.set()
            return {"models":[{"slug":"fixture"}]}

        with (patch.object(CLIAdapter, "preflight", AsyncMock(return_value={
                  "available":True, "context_isolation":True, "reasoning_effort":False})),
              patch("cordate.executor_catalog.read_codex_directory", side_effect=catalog),
              patch("cordate_executors.codex_app.verify_tool_surface", new_callable=AsyncMock) as check):
            waiter = asyncio.create_task(adapter.preflight("fixture"))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                waiter.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter
                closing = asyncio.create_task(adapter.close())
                try:
                    await asyncio.sleep(0)
                    self.assertFalse(closing.done())
                    with self.assertRaises(ResearchError) as closed:
                        await adapter.preflight("different-model")
                    self.assertEqual("driver_closed", closed.exception.code)
                finally:
                    release.set()
                    await asyncio.wait_for(closing, 2)
                self.assertTrue(exited.is_set())
                self.assertFalse(adapter._probes)
                check.assert_not_awaited()
            finally:
                release.set()
                await asyncio.gather(waiter, return_exceptions=True)
                await adapter.close()

    async def test_shared_host_death_unblocks_all_waiters_and_next_request_restarts_it(self):
        from cordate_executors.codex_host import CodexChannel
        script = """
import sys,json,os
for line in sys.stdin:
    r=json.loads(line)
    if r.get("method")=="fixture/crash":os._exit(7)
    if "id" in r:
        print(json.dumps({"id":r["id"],"result":{}}),flush=True)
"""
        with tempfile.TemporaryDirectory() as temp, patch(
            "cordate_executors.codex_app.app_server_command",return_value=[sys.executable,"-u","-c",script]
        ):
            home=Path(temp)/"shared"
            adapter=CodexAppAdapter({})
            self.addAsyncCleanup(adapter.close)
            host=await adapter._host(home,[{"slug":"fixture"}],{},Path(temp)/"absent")
            channels=[CodexChannel(host),CodexChannel(host)]
            for i,channel in enumerate(channels):
                channel.bind(str(i))
            tasks=[asyncio.create_task(c.receive()) for c in channels]
            with self.assertRaises(ResearchError):
                await asyncio.wait_for(host.request("fixture/crash",{}),4)
            results=await asyncio.wait_for(asyncio.gather(*tasks,return_exceptions=True),4)
            self.assertTrue(all(isinstance(r,ResearchError) for r in results))
            self.assertTrue(host.exited.is_set())
            hosts=await asyncio.gather(*(adapter._host(home,[{"slug":"fixture"}],{},Path(temp)/"absent") for _ in channels))
            self.assertIs(hosts[0],hosts[1])
            self.assertNotEqual(host.process.pid,hosts[0].process.pid)

    async def test_cancellation_during_process_creation_reaps_actual_child_without_a_turn(self):
        adapter = CodexAppAdapter({})
        adapter._catalog = {"test":{"slug":"test"}}
        spawned, release = asyncio.Event(), asyncio.Event()
        create_subprocess = asyncio.create_subprocess_exec
        child = None

        async def delayed_spawn(*args, **kwargs):
            nonlocal child
            child = await create_subprocess(sys.executable, "-c", "import sys; sys.stdin.read()", **kwargs)
            spawned.set()
            await release.wait()
            return child

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(adapter, "preflight", AsyncMock(return_value={})),
              patch("asyncio.create_subprocess_exec", side_effect=delayed_spawn)):
            adapter.config["env"] = {"CODEX_HOME":str(Path(tmp) / "empty-auth")}
            spec = {"execution_id":"e", "mode":"single_round", "session":{"action":"new"}, "model":"test"}
            ctx = ExecutionContext(None, AsyncMock(), AsyncMock(), AsyncMock(), tmp)
            task = asyncio.create_task(adapter.run(spec, ctx))
            try:
                await asyncio.wait_for(spawned.wait(), 3)
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                release.set()
                with self.assertRaises(ConfirmedCancellation) as stopped:
                    await asyncio.wait_for(task, 5)
                self.assertIsNotNone(child.returncode)
                self.assertEqual("not_started", stopped.exception.outcome["reason"])
                self.assertEqual(0, stopped.exception.outcome["usage"]["tokens"])
                self.assertFalse(adapter._processes)
                ctx.emit.assert_not_awaited()
            finally:
                release.set()
                if child and child.returncode is None:
                    child.kill()
                    await child.wait()

    async def test_cancellation_after_turn_dispatch_reaps_child_with_a_full_output_pipe(self):
        server = """
import json, sys
def emit(message):
    print(json.dumps(message), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    result = {}
    if method == "thread/start":
        result = {"model":"fixture", "modelProvider":"openai", "thread":{"id":"one"}}
    if method == "turn/start":
        result = {"turn":{"id":"two"}}
    emit({"id":request["id"], "result":result})
    if method == "turn/start":
        emit({"method":"item/agentMessage/delta", "params":{"threadId":"one", "turnId":"two",
              "itemId":"answer", "delta":"partial output"}})
        sys.stdout.buffer.write(b"x" * (1024 * 1024))
        sys.stdout.flush()
"""
        create_subprocess = asyncio.create_subprocess_exec
        child = None

        async def spawn(*args, **kwargs):
            nonlocal child
            kwargs["limit"] = 4096
            child = await create_subprocess(sys.executable, "-u", "-c", server, **kwargs)
            return child

        delivering = asyncio.Event()
        async def emit(event):
            if event["type"] == "output":
                delivering.set()
                await asyncio.Future()

        with tempfile.TemporaryDirectory() as tmp:
            adapter = CodexAppAdapter({"env":{"CODEX_HOME":str(Path(tmp) / "empty-auth")}})
            adapter._catalog = {"fixture":{"slug":"fixture"}}
            spec = {"execution_id":"e", "mode":"single_round", "session":{"action":"new"},
                    "model":"fixture", "prompt":"local fixture"}
            ctx = ExecutionContext(None, emit, AsyncMock(), AsyncMock(), tmp)
            with (patch.object(adapter, "preflight", AsyncMock(return_value={})),
                  patch("asyncio.create_subprocess_exec", side_effect=spawn)):
                task = asyncio.create_task(adapter.run(spec, ctx))
                try:
                    await asyncio.wait_for(delivering.wait(), 5)
                    task.cancel()
                    done, _ = await asyncio.wait({task}, timeout=5)
                    self.assertIn(task, done)
                    with self.assertRaises(ConfirmedCancellation) as stopped:
                        await task
                    self.assertEqual("stopped", stopped.exception.outcome["reason"])
                    self.assertIsNone(stopped.exception.outcome["usage"])
                    self.assertIsNotNone(child.returncode)
                    self.assertFalse(adapter._processes)
                finally:
                    if child and not task.done():
                        if child.returncode is None:
                            child.kill()
                        child._transport.get_pipe_transport(1).close()
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

    async def test_isolated_resume_reports_only_current_execution_and_keeps_history_instance_local(self):
        class RpcProcess:
            def __init__(self, *, replay=True, status="completed", missing=False, wrong_thread=False):
                self.wrong_thread = wrong_thread
                self.missing = missing
                self.replay = replay
                self.status = status
                self.stdout = asyncio.StreamReader()
                self.stdin = self
                self.returncode = None
                self.pid = 321
                self.sent = []
                self.count = 0
                self.current = "thread-one"

            def reply(self, data):
                self.stdout.feed_data((json.dumps(data) + "\n").encode())

            def usage(self, turn, total):
                usage = {"total": {"totalTokens": total}}
                if total == 47:
                    usage["last"] = {"totalTokens":7,"inputTokens":5,"cachedInputTokens":2,"outputTokens":2}
                self.reply({"method": "thread/tokenUsage/updated", "params": {
                    "threadId": self.current, "turnId": turn, "tokenUsage": usage
                }})

            def write(self, line):
                request = json.loads(line)
                method = request["method"]
                self.sent.append(request)
                if method == "initialized":
                    return
                if method == "thread/resume" and self.missing:
                    self.reply({"id":request["id"], "error":{"message":"thread absent from this home"}})
                    return
                result = {}
                if method=="thread/start":
                    self.count+=1
                    self.current="thread-"+str(self.count)
                if method=="thread/resume":
                    self.current=request["params"]["threadId"]
                if method in {"thread/start", "thread/resume"}:
                    result = {"model": "test", "modelProvider": "openai", "thread": {"id": self.current}}
                    if method == "thread/resume" and self.wrong_thread:
                        result["thread"]["id"] = "unexpected"
                if method == "thread/resume" and self.replay:
                    self.usage("old", 40)
                if method == "turn/start":
                    result = {"turn": {"id": "now"}}
                self.reply({"id": request["id"], "result": result})
                if method == "turn/start":
                    for total in [47, 47, 58]:
                        self.usage("now", total)
                    self.reply({"method": "turn/completed", "params": {
                        "threadId": self.current, "turn": {"id": "now", "status": self.status}
                    }})

            def close(self):
                self.returncode=0
                self.stdout.feed_eof()

            async def wait(self):
                return self.returncode

            async def drain(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            adapter = CodexAppAdapter({})
            adapter._catalog = {"test": {"slug": "test", "default_reasoning_level": "low"}}
            samples = Path(__file__).resolve().parents[1] / "src/cordate/web/developer_ui"
            messages = json.loads((samples / "pharos-pi-new.json").read_text())["messages"]
            instructions = messages[0]["content"].partition("\n\n<cwd>")[0]
            new_message = messages[1]["content"][0]["text"]
            next_message = json.loads((samples / "pharos-pi-resume.json").read_text())["messages"][-1]["content"][0]["text"]
            spec = {"execution_id": "exec1", "mode": "single_round", "model": "test",
                    "instance_id": "i", "project_id": "p", "node_id": "n", "role_id": "r",
                    "owner": "local", "model_admission": {"model": "test", "source": "cli:codex"},
                    "prompt": new_message, "system_prompt": instructions, "requires_session_resume": True,
                    "session": {"action": "new"}}
            emit = AsyncMock()
            remote_meter = AsyncMock()
            ctx = ExecutionContext(None, emit, AsyncMock(), AsyncMock(), tmp, report_model_usage=remote_meter)
            first=RpcProcess()
            with (patch.object(adapter,"preflight",AsyncMock(return_value={
                    "reasoning_effort":True,"reasoning_efforts":["low","high"]})),
                  patch("asyncio.create_subprocess_exec",AsyncMock(return_value=first)) as launch):
                spec["reasoning_effort"]="high"
                result=await adapter.run(spec,ctx)
                self.assertEqual("completed",result["reason"])
                self.assertEqual("high",first.sent[3]["params"]["effort"])
                self.assertFalse(first.sent[2]["params"]["ephemeral"])
                self.assertEqual(instructions, first.sent[3]["params"]["collaborationMode"]["settings"]["developer_instructions"])
                sid=result["session_id"]
                del spec["reasoning_effort"]
                spec.update(session={"action":"resume","id":sid},execution_id="exec2",
                            system_prompt=instructions+"\nCurrent turn only.",prompt=next_message)
                remote_meter.reset_mock()
                result=await adapter.run(spec,ctx)
                turn=next(r for r in reversed(first.sent) if r["method"]=="turn/start")
                self.assertEqual("low",turn["params"]["effort"])
                self.assertEqual(spec["system_prompt"],turn["params"]["collaborationMode"]["settings"]["developer_instructions"])
                self.assertEqual([{"type":"text","text":next_message}],turn["params"]["input"])
                self.assertEqual(18,result["usage"]["tokens"])
                one,total=remote_meter.await_args_list
                self.assertEqual({"total":7,"input":5,"output":2,"cached":2,"written":0},one.args[1])
                self.assertEqual({"total":11},total.args[1])
                first.replay=False
                self.assertIsNone((await adapter.run(spec,ctx))["usage"])
                first.status="interrupted"
                self.assertEqual("stopped",(await adapter.run(spec,ctx))["reason"])
                spec["instance_id"]="another"
                self.assertEqual("invalid_session",(await adapter.run(spec,ctx))["error"]["code"])
                spec["instance_id"]="i"
                from cordate.tools.workspace import specs
                spec["tools"]=list(specs().values())
                # The fallback uses the original bound tool set.
                self.assertEqual("stopped",(await adapter.run(spec,ctx))["reason"])
                first.wrong_thread=True
                self.assertEqual("invalid_session",(await adapter.run(spec,ctx))["error"]["code"])
                self.assertEqual(1,launch.await_count)
                await adapter.close()
