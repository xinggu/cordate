"""Real state/SQLite and worker tests for trusted, bounded tool calls."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest

import yaml

from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.state import SQLiteStore, StateService
from cordate.tools import ToolRegistry
from cordate.util import digest

try:
    from .test_config import minimal_package, write_yaml
except ImportError:
    from test_config import minimal_package, write_yaml


def echo_handler(arguments, context):
    context.checkpoint()
    return {"value": arguments["value"] + 1}


def echo_v2(arguments, context):
    context.checkpoint()
    return {"value": arguments["value"] + 2}


async def echo_async(arguments, context):
    await context.checkpoint()
    return {"value": arguments["value"] + 3}


def process_identity(arguments, context):
    context.checkpoint()
    return {"value": os.getpid()}


def write_note(arguments, context):
    receipt = context.state.call(
        "state.append",
        {"material": "notes", "entry": {"domain": {"body": str(arguments["value"])}}},
    )
    if receipt["status"] != "committed":
        error = receipt["error"]
        raise ResearchError(error["code"], error["message"], error.get("details"))
    return {"value": arguments["value"]}


def bad_result_after_write(arguments, context):
    write_note(arguments, context)
    return {"not_in_schema": "A real write has already happened"}


class ToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "project"
        self.project, self.role, self.schema = minimal_package(self.root)
        spec = {
            "id": "custom.echo",
            "description": "Small deterministic test tool",
            "implementation": "trusted.echo",
            "input_schema": {
                "type": "object",
                "properties": {
                    "value": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Input value",
                    }
                },
                "required": ["value"],
                "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "value": {"type": "integer", "description": "Output value"}
                },
                "required": ["value"],
                "additionalProperties": False,
            },
        }
        (self.root / "tools").mkdir()
        (self.root / "tools" / "echo.md").write_text(
            "---\n"
            + yaml.safe_dump(spec, sort_keys=False)
            + "---\nTrusted test implementation.\n",
            encoding="utf-8",
        )
        self.config = load_project(self.root)
        self.store = SQLiteStore(Path(self.temporary.name) / "state.sqlite3")
        self.state = StateService(self.config, self.store)
        receipt = await self.state.submit_control_change(
            {
                "kind": "admit",
                "model_admission": {
                    "model": "test-model",
                    "source": "test-controller",
                    "selection": "registered_host",
                },
                "execution_id": "execution-a",
                "instance_id": "instance-a",
                "node_id": self.config.node_id,
                "role_id": "researcher",
                "owner": "test",
                "tokens_reservation": 0,
                "seconds_reservation": 0,
            }
        )
        self.assertEqual("committed", receipt["status"], receipt)
        self.principal = Principal(
            self.config.project_id,
            self.config.node_id,
            "researcher",
            "instance-a",
            "execution-a",
            permission_layers=tuple(
                self.config.resolve("workers")["permissions_layers"]
            ),
        )
        self.registry = ToolRegistry(self.config, self.state, self.store)

    async def asyncTearDown(self):
        await self.registry.aclose(timeout=0.2)
        await asyncio.sleep(0)
        self.store.close()
        self.temporary.cleanup()

    def toolset(self, **extra):
        resolved = self.config.resolve("workers")
        resolved.update(extra)
        return self.registry.resolve_tools(resolved, self.principal)

    async def invoke(self, value=2, call_id="call-a", **kw):
        return await self.registry.invoke(
            "custom.echo",
            {"value": value},
            self.principal,
            call_id,
            toolset=kw.pop("toolset", self.toolset()),
            **kw,
        )

    def error(self, code, fn):
        with self.assertRaises(ResearchError) as caught:
            fn()
        self.assertEqual(code, caught.exception.code)

    def test_script_binding_cache_follows_the_current_immutable_project_root(self):
        import shutil
        from unittest.mock import patch
        from cordate.tools import project_scripts
        source=self.root/"tools/scripts/probe.py"
        source.parent.mkdir(parents=True)
        source.write_text("def run(args, context):\n    return __file__\n")
        spec={"implementation":"script:tools/scripts/probe.py:run", "execution":"thread"}
        first=load_project(self.root)
        second_root=self.root.parent/"moved"
        shutil.copytree(self.root,second_root)
        second=load_project(second_root)
        self.assertEqual(first.version,second.version)
        self.registry.set_config(first)
        original=self.registry._script_binding(spec)
        with patch.object(project_scripts,"snapshot_digest",wraps=project_scripts.snapshot_digest) as checks:
            for _ in range(5):
                self.assertIs(original,self.registry._script_binding(spec))
        self.assertEqual(0,checks.call_count)
        self.registry.set_config(second)
        moved=self.registry._script_binding(spec)
        self.assertTrue(Path(moved.handler({},None)).is_relative_to(second_root.resolve()))
        self.assertTrue(Path(original.handler({},None)).is_relative_to(self.root.resolve()))

    async def test_optional_missing_implementation_and_explicit_required_selection(
        self,
    ):
        available = self.toolset()
        self.assertEqual(8, len(available.ids))
        self.assertEqual(
            "implementation_not_registered", available.unavailable["custom.echo"]
        )
        self.error(
            "required_tool_unavailable",
            lambda: self.toolset(required_tools=["custom.echo"]),
        )
        self.error(
            "required_tool_unavailable",
            lambda: self.toolset(tools_selections=["all", ["custom.echo"], "all"]),
        )
        empty = self.toolset(tools_selections=["all", [], "all"])
        self.assertEqual(frozenset(), empty.ids)
        self.registry.register_implementation("trusted.echo", echo_handler)
        self.assertIn("custom.echo", self.toolset().ids)

    async def test_removed_submission_tool_has_no_descriptor_or_dispatch_alias(self):
        toolset = self.toolset()
        self.assertNotIn("state.propose", toolset.ids)
        self.assertNotIn("state.propose", toolset.definitions)
        response = await self.registry.invoke(
            "state.propose",
            {"material": "notes", "change": {"action": "append"}},
            self.principal,
            "removed-submission-tool",
            toolset=toolset,
        )
        self.assertEqual("failed", response["status"], response)
        self.assertEqual("tool_forbidden", response["error"]["code"])
        self.assertEqual([], self.store.list_records("notes"))

    async def test_registration_is_explicit_and_validates_calling_convention(self):
        self.error(
            "tool_binding",
            lambda: self.registry.register_implementation("trusted.echo", "os.system"),
        )
        self.error(
            "tool_binding",
            lambda: self.registry.register_implementation(
                "trusted.echo", lambda one: one
            ),
        )
        self.error(
            "tool_binding",
            lambda: self.registry.register_implementation(
                "trusted.echo", echo_async, execution="thread"
            ),
        )
        self.error(
            "tool_binding",
            lambda: self.registry.register_implementation(
                "trusted.echo", echo_handler, execution="async"
            ),
        )
        self.registry.register_implementation("trusted.echo", echo_handler)
        self.error(
            "tool_binding",
            lambda: self.registry.register_implementation("trusted.echo", echo_v2),
        )

    async def test_exact_integer_and_schema_reject_identity_arguments(self):
        self.registry.register_implementation("trusted.echo", echo_handler)
        normal = await self.invoke(2.0)
        self.assertEqual({"value": 3}, normal["result"])
        for value in (True, 2.5, 101):
            result = await self.invoke(value, call_id="invalid-" + str(value))
            self.assertEqual("invalid_arguments", result["error"]["code"])
        injected = await self.registry.invoke(
            "state.append",
            {
                "material": "notes",
                "entry": {"domain": {"body": "x"}},
                "principal": {"admin": True},
            },
            self.principal,
            "identity-injection",
            toolset=self.toolset(),
        )
        self.assertEqual("invalid_arguments", injected["error"]["code"])
        self.assertEqual([], self.store.list_records("notes"))

    async def test_durable_call_id_executes_once_and_rejects_collision(self):
        count = []

        def handler(arguments, context):
            count.append(arguments["value"])
            return echo_handler(arguments, context)

        self.registry.register_implementation("trusted.echo", handler)
        selected = self.toolset()
        first = await self.invoke(call_id="stable", toolset=selected)
        second = await self.invoke(call_id="stable", toolset=selected)
        self.assertEqual(first, second)
        self.assertEqual([2], count)
        conflict = await self.invoke(3, call_id="stable", toolset=selected)
        self.assertEqual("call_conflict", conflict["error"]["code"])
        await self.invoke(call_id="another", toolset=selected)
        self.assertEqual([2, 2], count)
        restarted = ToolRegistry(self.config, self.state, self.store)
        restarted.register_implementation("trusted.echo", handler)
        reselected = restarted.resolve_tools(
            self.config.resolve("workers"), self.principal
        )
        replay = await restarted.invoke(
            "custom.echo", {"value": 2}, self.principal, "stable", reselected
        )
        self.assertEqual(first, replay)
        self.assertEqual([2, 2], count)

    async def test_async_and_spawn_process_execute_in_correct_worker(self):
        self.registry.register_implementation(
            "trusted.echo", echo_async, execution="async"
        )
        self.assertEqual(5, (await self.invoke())["result"]["value"])
        self.registry.register_implementation(
            "trusted.echo", process_identity, version="process", execution="process"
        )
        result = await self.invoke(call_id="process")
        self.assertEqual("completed", result["status"], result)
        self.assertNotEqual(os.getpid(), result["result"]["value"])

    async def test_wrapped_state_keeps_authority_even_when_direct_state_tool_not_exposed(
        self,
    ):
        self.registry.register_implementation("trusted.echo", write_note)
        selected = self.toolset(tools_selections=["all", ["custom.echo"], "all"])
        self.assertNotIn("state.append", selected.ids)
        result = await self.invoke(7, toolset=selected)
        self.assertEqual("completed", result["status"], result)
        records = self.store.list_records("notes")
        self.assertEqual(1, len(records))
        self.assertEqual("7", records[0]["domain"]["body"])
        self.assertEqual(self.principal.actor_id, records[0]["author"]["id"])
        restricted = replace(
            self.principal,
            permission_layers=(
                *self.principal.permission_layers,
                {"read": {"notes": {}}},
            ),
        )
        denied = await self.registry.invoke(
            "custom.echo", {"value": 8}, restricted, "denied", selected
        )
        self.assertEqual("failed", denied["status"], denied)
        self.assertEqual("permission_denied", denied["error"]["code"])
        self.assertEqual(1, len(self.store.list_records("notes")))

    async def test_process_state_rpc_uses_parent_authorization(self):
        self.registry.register_implementation(
            "trusted.echo", write_note, execution="process"
        )
        result = await self.invoke(4, call_id="process-write")
        self.assertEqual("completed", result["status"], result)
        self.assertEqual("4", self.store.list_records("notes")[0]["domain"]["body"])

    async def test_invalid_result_reports_existing_effect_without_rollback(self):
        self.registry.register_implementation("trusted.echo", bad_result_after_write)
        result = await self.invoke()
        self.assertEqual("invalid_tool_result", result["error"]["code"])
        self.assertEqual("committed", result["effects"][0]["status"])
        self.assertEqual(1, len(self.store.list_records("notes")))
        repeated = await self.invoke()
        self.assertEqual(result, repeated)
        self.assertEqual(1, len(self.store.list_records("notes")))

    async def test_cancelled_unknown_call_is_never_replayed(self):
        entered, release = asyncio.Event(), asyncio.Event()
        count = []

        async def handler(arguments, context):
            count.append(1)
            entered.set()
            await release.wait()
            return {"value": 9}

        self.registry.register_implementation(
            "trusted.echo", handler, execution="async"
        )
        selected = self.toolset()
        pending = asyncio.create_task(self.invoke(call_id="slow", toolset=selected))
        await asyncio.wait_for(entered.wait(), 1)
        pending.cancel()
        cancelled = await pending
        self.assertEqual("unknown", cancelled["status"])
        replay = await self.invoke(call_id="slow", toolset=selected)
        self.assertEqual("unknown", replay["status"])
        self.assertEqual([1], count)
        release.set()
        for task in list(self.registry._running.values()):
            await task
        result = await self.invoke(call_id="slow", toolset=selected)
        self.assertEqual({"value": 9}, result["result"])
        self.assertEqual([1], count)

    async def test_concurrent_shutdown_rejects_new_calls_and_preserves_registered_receipts(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(arguments, context):
            await context.state.call("state.append", {"material":"notes", "entry":{
                "domain":{"body":str(arguments["value"])},
            }})
            if arguments["value"] == 1:
                entered.set()
                await release.wait()
            return {"value":arguments["value"]}

        self.registry.register_implementation("trusted.echo", handler, execution="async")
        old = asyncio.create_task(self.invoke(value=1, call_id="registered"))
        closes = []
        try:
            await asyncio.wait_for(entered.wait(), 2)
            stop, = self.registry._cancel.values()
            closes = [asyncio.create_task(self.registry.aclose(timeout=3)) for _ in range(2)]
            await asyncio.sleep(0)
            self.assertTrue(stop.is_set())
            self.assertTrue(all(not task.done() for task in closes))
            refused = await self.invoke(value=2, call_id="closing-window")
            self.assertEqual(("failed", "tool_registry_closed"), (refused["status"], refused.get("error", {}).get("code")))
            self.assertIsNone(self.registry.call_status(self.principal, "closing-window"))
        finally:
            release.set()
            result, *_ = await asyncio.wait_for(asyncio.gather(old, *closes), 4)
        self.assertEqual("completed", result["status"])
        self.assertEqual("committed", result["effects"][0]["status"])
        self.assertEqual(1, len(self.store.list_records("notes")))
        await self.registry.aclose(timeout=0)
        self.assertEqual("completed", self.registry.call_status(self.principal, "registered")["status"])

    async def test_shutdown_fences_a_paused_admission_before_the_closed_database_is_touched(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def checkpoint():
            entered.set()
            await release.wait()

        async def handler(arguments, context):
            calls.append(arguments)
            return {"value":arguments["value"]}

        self.registry.register_implementation("trusted.echo", handler, execution="async")
        work = asyncio.create_task(self.invoke(call_id="preflight", checkpoint=checkpoint))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await self.registry.aclose(timeout=0)
            self.assertEqual({}, self.store.list_local("tool_calls"))
            self.store.close()
        finally:
            release.set()
            preflight, = await asyncio.gather(work, return_exceptions=True)
        self.assertIsInstance(preflight, dict)
        self.assertEqual(("failed", "tool_registry_closed"), (preflight["status"], preflight.get("error", {}).get("code")))
        fresh = await self.registry.invoke("custom.echo", {"value":7}, self.principal, "fully-closed")
        self.assertEqual(("failed", "tool_registry_closed"), (fresh["status"], fresh.get("error", {}).get("code")))
        self.assertEqual([], calls)

    @staticmethod
    def _hold_default_executor():
        from threading import Event

        loop = asyncio.get_running_loop()
        occupied = asyncio.Event()
        release = Event()

        def block_executor():
            loop.call_soon_threadsafe(occupied.set)
            if not release.wait(4):
                raise TimeoutError("fixture did not release its unrelated worker")

        return asyncio.create_task(asyncio.to_thread(block_executor)), occupied, release

    async def test_started_process_is_reaped_without_waiting_for_the_default_executor(self):
        from concurrent.futures import ThreadPoolExecutor
        import multiprocessing

        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        self.registry.register_implementation("trusted.echo", process_identity, execution="process")
        started = asyncio.Event()
        checkpoints = 0

        async def before_entry():
            nonlocal checkpoints
            checkpoints += 1
            if checkpoints == 3:  # This checkpoint runs after spawn and before the first command.
                started.set()
                await asyncio.Event().wait()

        prior = {p.pid for p in multiprocessing.active_children()}
        work = asyncio.create_task(self.invoke(call_id="spawned", checkpoint=before_entry))
        blocker = shutdown = release = None
        try:
            await asyncio.wait_for(started.wait(), 3)
            process, = (p for p in multiprocessing.active_children() if p.pid not in prior)
            blocker, occupied, release = self._hold_default_executor()
            await asyncio.wait_for(occupied.wait(), 2)
            shutdown = asyncio.create_task(self.registry.aclose(timeout=0))
            await asyncio.wait_for(asyncio.shield(shutdown), 2)
            self.assertFalse(blocker.done())
            with self.assertRaises(ValueError):
                process.is_alive()
            self.assertEqual("unknown", (await work)["status"])
        finally:
            if release is not None:
                release.set()
            if shutdown is None:
                await self.registry.aclose(timeout=0)
            await asyncio.gather(work, *(task for task in (blocker, shutdown) if task is not None),
                                 return_exceptions=True)

    async def test_cancelled_spawn_queued_in_default_executor_never_starts(self):
        from concurrent.futures import ThreadPoolExecutor
        from multiprocessing import get_context
        from unittest.mock import patch

        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        self.registry.register_implementation("trusted.echo", process_identity, execution="process")
        blocker, occupied, release = self._hold_default_executor()
        queued = asyncio.Event()
        checkpoints = 0
        process_type = get_context("spawn").Process
        start = process_type.start
        started = []

        def observed(process):
            started.append(process)
            return start(process)

        async def checkpoint():
            nonlocal checkpoints
            checkpoints += 1
            if checkpoints == 2:  # The next action in this task submits the spawn.
                queued.set()

        work = shutdown = None
        with patch.object(process_type, "start", new=observed):
            try:
                await asyncio.wait_for(occupied.wait(), 2)
                work = asyncio.create_task(self.invoke(call_id="queued-spawn", checkpoint=checkpoint))
                await asyncio.wait_for(queued.wait(), 2)
                shutdown = asyncio.create_task(self.registry.aclose(timeout=0))
                await asyncio.wait_for(asyncio.shield(shutdown), 2)
                self.assertFalse(blocker.done())
                self.assertEqual("unknown", (await work)["status"])
            finally:
                release.set()
                if work is not None and shutdown is None:
                    await self.registry.aclose(timeout=0)
                await asyncio.gather(*(task for task in (blocker, work, shutdown) if task is not None),
                                     return_exceptions=True)
            await asyncio.to_thread(lambda: None)
            self.assertEqual([], started)

    async def test_cancelled_pipe_receive_queued_in_default_executor_never_uses_its_handle(self):
        from concurrent.futures import ThreadPoolExecutor
        import multiprocessing
        from unittest.mock import patch
        from cordate.tools import registry

        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        self.registry.register_implementation("trusted.echo", process_identity, execution="process")
        spawned, proceed, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
        checkpoints = 0

        async def checkpoint():
            nonlocal checkpoints
            checkpoints += 1
            if checkpoints == 3:
                spawned.set()
                await proceed.wait()
            elif checkpoints == 4:  # The next action in this task submits the first receive.
                queued.set()

        prior = {p.pid for p in multiprocessing.active_children()}
        work = asyncio.create_task(self.invoke(call_id="queued-receive", checkpoint=checkpoint))
        blocker = shutdown = release = None
        with patch.object(registry, "_receive_process_message", wraps=registry._receive_process_message) as received:
            try:
                await asyncio.wait_for(spawned.wait(), 3)
                process, = (p for p in multiprocessing.active_children() if p.pid not in prior)
                blocker, occupied, release = self._hold_default_executor()
                await asyncio.wait_for(occupied.wait(), 2)
                proceed.set()
                await asyncio.wait_for(queued.wait(), 2)
                shutdown = asyncio.create_task(self.registry.aclose(timeout=0))
                await asyncio.wait_for(asyncio.shield(shutdown), 2)
                self.assertFalse(blocker.done())
                with self.assertRaises(ValueError):
                    process.is_alive()
                self.assertEqual("unknown", (await work)["status"])
            finally:
                if release is not None:
                    release.set()
                if shutdown is None:
                    await self.registry.aclose(timeout=0)
                await asyncio.gather(work, *(task for task in (blocker, shutdown) if task is not None),
                                     return_exceptions=True)
            await asyncio.to_thread(lambda: None)
            received.assert_not_called()

    def test_new_call_only_rechecks_changed_work_in_the_same_execution(self):
        from unittest.mock import patch
        record={"identity":{"execution_id":"long-run"},"tool_id":"custom.echo","status":"completed","handler_finished":True}
        with self.store.transaction():
            for i in range(1000):
                self.store.put_local("tool_calls",digest(["history",i]),{**record,"call_id":str(i)})
        self.assertTrue(self.registry.execution_effects_status("long-run")["ready"])
        key=digest(["next"])
        self.store.put_local("tool_calls",key,{**record,"call_id":"next"})
        with patch.object(self.registry,"_call_effects",wraps=self.registry._call_effects) as checked:
            self.assertTrue(self.registry.execution_effects_status("long-run")["ready"])
        self.assertEqual([key],[call.args[0] for call in checked.call_args_list])

    def test_effect_readiness_tracks_rollback_external_writes_and_receipt_repair(self):
        import sqlite3
        key=digest(["one-call"])
        self.store.put_local("tool_calls",key,{"identity":{"execution_id":"run"},"tool_id":"custom.echo","call_id":"one",
                             "status":"completed","handler_finished":True})
        ready=lambda:self.registry.execution_effects_status("run")["ready"]
        self.assertTrue(ready())
        with self.store.transaction():
            self.store.db.execute("SAVEPOINT trial")
            self.store.put_local("tool_effects",key+":0",{"operation_id":"op","status":"started"})
            self.assertFalse(ready())
            self.store.db.execute("ROLLBACK TO trial")
            self.store.db.execute("RELEASE trial")
            self.assertTrue(ready())
        with sqlite3.connect(self.store.path) as writer:
            writer.execute("INSERT INTO local VALUES('tool_effects',?,?)",
                           (key+":0",'{"operation_id":"op","status":"started"}'))
        writer.close()
        self.assertFalse(ready())
        self.store.register_operation("op",{})
        self.store.save_receipt("op",{"operation_id":"op","status":"committed"})
        self.assertTrue(ready())
        with self.store.transaction():
            self.store.db.execute("SAVEPOINT receipt_change")
            self.store.db.execute("UPDATE operations SET receipt=NULL WHERE id='op'")
            self.assertFalse(ready())
            self.store.db.execute("ROLLBACK TO receipt_change")
            self.store.db.execute("RELEASE receipt_change")
        self.assertTrue(ready())

    def test_unrelated_tool_history_does_not_increase_settlement_scan(self):
        target = digest(["node", "target"])
        self.store.put_local("tool_calls",target,{"identity":{"execution_id":"target"},"status":"failed",
                             "call_id":"target","tool_id":"custom.echo","handler_finished":True})
        self.store.put_local("tool_effects",target+":0",{"operation_id":"pending","status":"started"})
        def measured():
            steps = 0
            def step():
                nonlocal steps
                steps += 1
                return 0
            self.store.db.set_progress_handler(step,1)
            try:
                probe = self.registry.execution_effects_status("target")
            finally:
                self.store.db.set_progress_handler(None,0)
            self.assertFalse(probe["ready"])
            self.assertEqual(["pending"],[op["operation_id"] for op in probe["unresolved"][0]["operations"]])
            return steps
        before = measured()
        with self.store.transaction():
            for i in range(2000):
                key = digest(["other",i])
                self.store.put_local("tool_calls",key,{"identity":{"execution_id":"other"},"status":"completed",
                                     "response":{"result":"keep"},"call_id":str(i),"tool_id":"custom.echo"})
                self.store.put_local("tool_effects",key+":0",{"operation_id":str(i),"receipt":{"status":"committed"}})
        self.assertLess(measured(),before+120)
        self.registry.retire_execution("target")
        self.assertEqual("keep",self.store.get_local("tool_calls",key)["response"]["result"])
        self.assertIn("receipt",self.store.get_local("tool_effects",key+":0"))

    def test_failed_first_probe_remains_unverified_if_enclosing_transaction_continues(self):
        key = digest(["repair"])
        self.store.put_local("tool_calls",key,{"identity":{"execution_id":"first"},"call_id":"bad-receipt",
                             "tool_id":"custom.echo","status":"completed","handler_finished":True})
        self.store.register_operation("op",{})
        self.store.put_local("tool_effects",key+":0",{"operation_id":"op","status":"started"})
        self.store.save_receipt("op",{"operation_id":"different","status":"committed"})
        with self.store.transaction():
            for _ in range(2):
                with self.assertRaises(ResearchError) as invalid:
                    self.registry.execution_effects_status("first")
                self.assertEqual("receipt_mismatch",invalid.exception.code)
            self.store.save_receipt("op",{"operation_id":"op","status":"committed"})
            self.assertTrue(self.registry.execution_effects_status("first")["ready"])

    def test_readiness_probe_does_not_reserve_the_main_writer_for_settled_calls(self):
        import sqlite3
        key=digest(["ready"])
        self.store.put_local("tool_calls",key,{"identity":{"execution_id":"run"},"tool_id":"custom.echo",
                             "call_id":"ready","status":"completed","handler_finished":True})
        self.store.db.execute("PRAGMA busy_timeout=0")
        other=sqlite3.connect(self.store.path)
        try:
            other.execute("BEGIN IMMEDIATE")
            self.assertTrue(self.registry.execution_effects_status("run")["ready"])
            self.assertTrue(self.registry.execution_effects_status("run")["ready"])
        finally:
            other.rollback()
            other.close()

    async def test_receipt_repair_retries_against_a_fresh_wal_view(self):
        import sqlite3
        from unittest.mock import patch
        call_id="wal-repair"
        args={"material":"notes","entry":{"domain":{"body":"original"}}}
        first=await self.registry.invoke("state.append",args,self.principal,call_id,self.toolset())
        key=digest([self.config.project_id,call_id])
        record=self.store.get_local("tool_calls",key)
        self.store.put_local("tool_calls",key,{**record,"status":"running"})
        other=sqlite3.connect(self.store.path)
        advanced=False
        read=self.store.operation_receipt
        def overtake(op):
            nonlocal advanced
            receipt=read(op)
            if not advanced:
                other.execute("INSERT INTO local VALUES('fixture','external','1')")
                other.commit()
                advanced=True
            return receipt
        transactions=[]
        self.store.db.set_trace_callback(lambda sql: transactions.append(sql) if sql.startswith("BEGIN") else None)
        try:
            with patch.object(self.store,"operation_receipt",side_effect=overtake):
                self.assertTrue(self.registry.execution_effects_status("execution-a")["ready"])
        finally:
            self.store.db.set_trace_callback(None)
            other.close()
        self.assertTrue(advanced)
        self.assertIn("BEGIN IMMEDIATE",transactions)
        self.assertEqual(first["result"],self.store.get_local("tool_calls",key)["response"]["result"])
        self.assertEqual(1,len(self.store.list_records("notes")))

    async def test_permitting_a_concurrent_read_never_caches_a_live_handler_as_finished(self):
        started, finish = asyncio.Event(), asyncio.Event()
        async def delayed(arguments, context):
            started.set()
            await finish.wait()
            return {"value":arguments["value"]}
        self.registry.register_implementation("trusted.echo",delayed,execution="async")
        self.assertTrue(self.registry.execution_effects_status("execution-a")["ready"])
        call=asyncio.create_task(self.invoke(call_id="active-reader"))
        try:
            await asyncio.wait_for(started.wait(),2)
            self.assertTrue(self.registry._execution_effects_status("execution-a",include_running=False)["ready"])
            pending=self.registry.execution_effects_status("execution-a")["unresolved"]
            self.assertEqual(["active-reader"],[r["call_id"] for r in pending if r["handler_running"]])
        finally:
            finish.set()
            await call
        self.assertTrue(self.registry.execution_effects_status("execution-a")["ready"])

    async def test_state_validation_error_leaves_no_phantom_pending_operation(self):
        async def invalid_write(arguments, context):
            await context.state.call("state.append", {"material":"notes"})
        self.registry.register_implementation("trusted.echo",invalid_write,execution="async")
        failed=await self.invoke(call_id="bad-arguments")
        self.assertEqual("failed",failed["status"])
        self.assertEqual("invalid_arguments",failed["error"]["code"])
        self.assertTrue(self.registry.execution_effects_status("execution-a")["ready"])
        self.assertFalse(self.store.list_local("tool_effects"))
        following = await self.registry.invoke("state.query",{"material":"notes"},self.principal,"next",self.toolset())
        self.assertEqual("completed",following["status"])

    async def test_registration_and_effect_evidence_roll_back_as_one_unit(self):
        from unittest.mock import patch
        call_id="atomic-registration"
        op_id="toolop_"+digest([self.config.project_id,call_id,0])
        save=self.store.put_if_absent
        def interrupted(namespace,key,value):
            inserted=save(namespace,key,value)
            if namespace=="tool_effects":
                self.assertIsNotNone(self.store.operation(op_id))
                raise OSError("interrupted registration transaction")
            return inserted
        with patch.object(self.store,"put_if_absent",side_effect=interrupted):
            result=await self.registry.invoke("state.append",{"material":"notes","entry":{"domain":{"body":"test"}}},
                                              self.principal,call_id,self.toolset())
        self.assertEqual("failed",result["status"])
        self.assertFalse(self.store.list_local("tool_effects"))
        self.assertIsNone(self.store.operation(op_id))
        self.assertFalse(self.store.list_records("notes"))
        self.assertTrue(self.registry.execution_effects_status("execution-a")["ready"])

    async def test_submit_exception_keeps_registered_effect_until_real_receipt(self):
        from unittest.mock import patch
        call_id="interrupted-submit"
        op_id="toolop_"+digest([self.config.project_id,call_id,0])
        async def interrupted(command, operation_id):
            self.assertIsNotNone(self.store.operation(operation_id))
            raise OSError("unobserved submit result")
        with patch.object(self.state.committer,"submit",side_effect=interrupted):
            result=await self.registry.invoke("state.append",{"material":"notes","entry":{"domain":{"body":"later"}}},
                                              self.principal,call_id,self.toolset())
        self.assertEqual("failed",result["status"])
        evidence=self.registry.execution_effects_status("execution-a")
        self.assertEqual([op_id],[op["operation_id"] for op in evidence["unresolved"][0]["operations"]])
        self.assertEqual("committed",(await self.state.local_committer.submit(self.store.operation(op_id)["command"],op_id))["status"])
        self.assertTrue(self.registry.execution_effects_status("execution-a")["ready"])
        self.assertEqual(1,len(self.store.list_records("notes")))

    async def test_failed_receipt_save_releases_task_and_retry_keeps_original_effect(self):
        from unittest.mock import patch
        args={"material":"notes","entry":{"domain":{"body":"written once"}}}
        call_id="interrupted-save"
        key=digest([self.config.project_id,call_id])
        save=self.store.put_local
        def interrupted(namespace, item, value):
            if namespace=="tool_calls" and item==key and value.get("status")=="completed":
                raise OSError("interrupted tool result write")
            return save(namespace,item,value)
        with patch.object(self.store,"put_local",side_effect=interrupted), self.assertRaises(OSError):
            await self.registry.invoke("state.append",args,self.principal,call_id,self.toolset())
        self.assertNotIn(key,self.registry._running)
        self.assertNotIn(key,self.registry._cancel)
        self.assertEqual("running",self.store.get_local("tool_calls",key)["status"])
        recovered=await self.registry.invoke("state.append",args,self.principal,call_id,self.toolset())
        self.assertEqual("committed",recovered["result"]["status"])
        self.assertEqual(1,len(self.store.list_records("notes")))

    async def test_restart_recovers_builtin_receipt_without_repeating_state_write(self):
        selected = self.toolset()
        args = {
            "material": "notes",
            "entry": {"domain": {"body": "Known committed write"}},
        }
        first = await self.registry.invoke(
            "state.append", args, self.principal, "write-once", selected
        )
        self.assertEqual("committed", first["result"]["status"], first)
        key = digest([self.config.project_id, "write-once"])
        incomplete = self.store.get_local("tool_calls", key)
        incomplete["status"] = "running"
        incomplete.pop("response")
        # Simulate loss between durable state receipt and outer tool completion write.
        self.store.put_local("tool_calls", key, incomplete)
        self.store.close()
        self.store = SQLiteStore(Path(self.temporary.name) / "state.sqlite3")
        self.state = StateService(self.config, self.store)
        self.registry = ToolRegistry(self.config, self.state, self.store)
        recovered = await self.registry.invoke(
            "state.append", args, self.principal, "write-once", self.toolset()
        )
        self.assertEqual("completed", recovered["status"], recovered)
        self.assertEqual(first["result"], recovered["result"])
        self.assertEqual(1, len(self.store.list_records("notes")))

    async def test_unconfirmed_network_write_recovers_by_receipt_without_resubmit(self):
        class DelayedCommitter:
            def __init__(self):
                self.requests = []

            async def submit(self, command, operation_id):
                self.requests.append((command, operation_id))
                return {"status": "unknown", "operation_id": operation_id}

        delayed = DelayedCommitter()
        self.state.committer = delayed
        args = {
            "material": "notes",
            "entry": {"domain": {"body": "Awaiting confirmation"}},
        }
        first = await self.registry.invoke(
            "state.append", args, self.principal, "delayed", self.toolset()
        )
        self.assertEqual("unknown", first["status"], first)
        self.assertFalse(self.registry.execution_effects_status("execution-a")["ready"])
        blocked = await self.registry.invoke(
            "state.query",
            {"material": "notes"},
            self.principal,
            "another-action",
            self.toolset(),
        )
        self.assertEqual("effects_pending", blocked["error"]["code"])
        second = await self.registry.invoke(
            "state.append", args, self.principal, "delayed", self.toolset()
        )
        self.assertEqual("unknown", second["status"])
        self.assertEqual(1, len(delayed.requests))
        command, operation_id = delayed.requests[0]
        confirmed = await self.state.local_committer.submit(command, operation_id)
        self.assertEqual("committed", confirmed["status"])
        self.assertTrue(self.registry.execution_effects_status("execution-a")["ready"])
        recovered = await self.registry.invoke(
            "state.append", args, self.principal, "delayed", self.toolset()
        )
        self.assertEqual("completed", recovered["status"], recovered)
        self.assertEqual("committed", recovered["result"]["status"])
        self.assertEqual(1, len(delayed.requests))
        self.assertEqual(1, len(self.store.list_records("notes")))

    async def test_failed_handler_does_not_hide_its_unconfirmed_effect_at_settlement(
        self,
    ):
        class DelayedCommitter:
            def __init__(self):
                self.requests = []

            async def submit(self, command, operation_id):
                self.requests.append((command, operation_id))
                return {
                    "status": "unknown",
                    "operation_id": operation_id,
                    "error": {
                        "code": "awaiting_confirmation",
                        "message": "Not confirmed yet",
                    },
                }

        delayed = DelayedCommitter()
        self.state.committer = delayed
        self.registry.register_implementation("trusted.echo", write_note)
        result = await self.invoke()
        self.assertEqual("failed", result["status"])
        probe = self.registry.execution_effects_status("execution-a")
        self.assertFalse(probe["ready"])
        self.assertTrue(probe["unresolved"][0]["handler_finished"])
        command, operation_id = delayed.requests[0]
        await self.state.local_committer.submit(command, operation_id)
        self.assertTrue(self.registry.execution_effects_status("execution-a")["ready"])
        self.assertEqual(1, len(delayed.requests))

    async def test_hot_update_pins_old_implementation_but_applies_tool_revocation(self):
        self.registry.register_implementation("trusted.echo", echo_handler)
        old = self.toolset()
        self.registry.register_implementation("trusted.echo", echo_v2, version="2")
        self.assertEqual(
            3, (await self.invoke(call_id="old", toolset=old))["result"]["value"]
        )
        self.assertEqual(4, (await self.invoke(call_id="new"))["result"]["value"])
        conflict = await self.invoke(call_id="old")
        self.assertEqual("call_conflict", conflict["error"]["code"])
        self.project["deployment"]["instance_groups"]["workers"]["tools"] = []
        write_yaml(self.root / "project.yaml", self.project)
        current = load_project(self.root)
        self.registry.set_config(current)
        result = await self.invoke(call_id="revoked", toolset=old)
        self.assertEqual("tool_forbidden", result["error"]["code"])

    async def test_replayed_result_is_withheld_after_permission_restriction(self):
        self.registry.register_implementation("trusted.echo", echo_handler)
        selected = self.toolset()
        self.assertEqual("completed", (await self.invoke(toolset=selected))["status"])
        self.project["deployment"]["instance_groups"]["workers"]["permissions"] = {}
        write_yaml(self.root / "project.yaml", self.project)
        self.registry.set_config(load_project(self.root))
        replay = await self.invoke(toolset=selected)
        self.assertEqual("completed", replay["status"])
        self.assertNotIn("result", replay)
        self.assertEqual("result_delivery_restricted", replay["error"]["code"])

    async def test_inflight_write_observes_new_group_permission_without_restarting_handler(
        self,
    ):
        entered, release = asyncio.Event(), asyncio.Event()
        attempts = []

        async def handler(arguments, context):
            entered.set()
            await release.wait()
            receipt = await context.state.call(
                "state.append",
                {"material": "notes", "entry": {"domain": {"body": "denied"}}},
            )
            attempts.append(receipt)
            return {"value": 1}

        self.registry.register_implementation(
            "trusted.echo", handler, execution="async"
        )
        pending = asyncio.create_task(self.invoke(call_id="in-flight"))
        await asyncio.wait_for(entered.wait(), 1)
        self.project["deployment"]["instance_groups"]["workers"]["permissions"] = {
            "read": {"notes": {}}
        }
        write_yaml(self.root / "project.yaml", self.project)
        current = load_project(self.root)
        self.registry.set_config(current)
        self.state.set_config(current)
        release.set()
        result = await pending
        self.assertEqual("rejected", attempts[0]["status"])
        self.assertEqual("permission_denied", attempts[0]["error"]["code"])
        self.assertEqual([], self.store.list_records("notes"))
        self.assertNotIn("result", result)
        self.assertEqual("result_delivery_restricted", result["error"]["code"])

    async def test_prompt_and_instance_count_changes_keep_old_tool_binding_usable(self):
        self.registry.register_implementation("trusted.echo", write_note)
        old = self.toolset()
        original_principal = replace(self.principal, config_version=self.config.version)
        self.project["deployment"]["instance_groups"]["workers"]["count"] = 4
        write_yaml(self.root / "project.yaml", self.project)
        (self.root / "prompts" / "researcher.md").write_text(
            "Next round prompt", encoding="utf-8"
        )
        current = load_project(self.root)
        self.assertNotEqual(current.version, self.config.version)
        self.registry.set_config(current)
        self.state.set_config(current)
        result = await self.registry.invoke(
            "custom.echo", {"value": 4}, original_principal, "old-snapshot", old
        )
        self.assertEqual("completed", result["status"], result)
        self.assertEqual({"value": 4}, result["result"])
        self.assertEqual(1, len(self.store.list_records("notes")))

    async def test_disconnected_state_blocks_pure_custom_work_at_checkpoint(self):
        self.registry.register_implementation("trusted.echo", echo_handler)
        self.state.ready = False
        self.state.blocked_reason = "network_partition"
        result = await self.invoke()
        self.assertEqual("state_not_ready", result["error"]["code"])

    async def test_retired_execution_retains_deduplication_not_result_payload(self):
        self.registry.register_implementation("trusted.echo", echo_handler)
        await self.invoke()
        self.registry.retire_execution("execution-a")
        response = await self.invoke()
        self.assertNotIn("result", response)
        self.assertEqual("result_retired", response["error"]["code"])
        status = self.registry.call_status(self.principal, "call-a")
        self.assertEqual("completed", status["status"])
        wrong = replace(self.principal, instance_id="someone-else")
        self.error("call_forbidden", lambda: self.registry.call_status(wrong, "call-a"))

    async def test_retirement_compacts_only_final_calls_without_loading_result_bodies(self):
        from unittest.mock import patch

        selected = self.toolset()
        result = await self.registry.invoke(
            "state.append", {"material": "notes", "entry": {"domain": {"body": "still confirmed"}}},
            self.principal, "confirmed-call", selected,
        )
        self.assertEqual("completed", result["status"])
        operation_id = result["result"]["operation_id"]
        receipt = self.store.operation_receipt(operation_id)
        native_key = digest([self.principal.project_id, "confirmed-call"])
        native = self.store.get_local("tool_calls", native_key)
        native_effect = self.store.get_local("tool_effects", native_key + ":0")
        saved = {}
        for key, status, execution_id in (
            ("failed", "failed", self.principal.execution_id),
            ("unknown", "unknown", self.principal.execution_id),
            ("another", "completed", "another-execution"),
        ):
            record = {**native, "status": status, "call_id": "合成调用-" + key,
                      "identity": {**native["identity"], "execution_id": execution_id},
                      "response": {"status": status, "result": "大" * 50000}}
            self.store.put_local("tool_calls", key, record)
            self.store.put_local("tool_effects", key + ":0", native_effect)
            saved[key] = record

        with self.assertRaisesRegex(RuntimeError, "stop before commit"):
            with self.store.transaction():
                self.registry.retire_execution(self.principal.execution_id)
                raise RuntimeError("stop before commit")
        self.assertEqual(native, self.store.get_local("tool_calls", native_key))
        self.assertEqual(native_effect, self.store.get_local("tool_effects", native_key + ":0"))

        with (patch.object(self.store, "get_local", wraps=self.store.get_local) as record_reads,
              patch.object(self.registry, "_call_effects", wraps=self.registry._call_effects) as effect_reads):
            self.registry.retire_execution(self.principal.execution_id)
            record_reads.assert_not_called()
            effect_reads.assert_not_called()

        for key, original in ((native_key, native), ("failed", saved["failed"])):
            retired = self.store.get_local("tool_calls", key)
            response = retired.pop("response")
            self.assertEqual({k: v for k, v in original.items() if k != "response"}, retired)
            self.assertEqual({
                "call_id": original["call_id"], "tool_id": original["tool_id"], "status": original["status"],
                "error": {"code": "result_retired", "message": "Confirmed execution ended; result payload was retired"},
            }, response)
            self.assertEqual({k: v for k, v in native_effect.items() if k != "receipt"},
                             self.store.get_local("tool_effects", key + ":0"))

        for key in ("unknown", "another"):
            self.assertEqual(saved[key], self.store.get_local("tool_calls", key))
            self.assertEqual(native_effect, self.store.get_local("tool_effects", key + ":0"))
        self.assertEqual(receipt, self.store.operation_receipt(operation_id))
        changes = self.store.db.total_changes
        self.registry.retire_execution(self.principal.execution_id)
        self.assertEqual(changes, self.store.db.total_changes)

    async def test_query_design_names_match_actual_state_and_reject_alias_conflict(
        self,
    ):
        selected = self.toolset()
        await self.registry.invoke(
            "state.append",
            {"material": "notes", "entry": {"domain": {"body": "visible"}}},
            self.principal,
            "query-fixture",
            selected,
        )
        result = await self.registry.invoke(
            "state.query",
            {
                "material": "notes",
                "filter": {"domain.body": "visible"},
                "order_by": [{"field": "id", "direction": "asc"}],
            },
            self.principal,
            "query",
            selected,
        )
        self.assertEqual("completed", result["status"], result)
        self.assertEqual(1, len(result["result"]["items"]))
        conflict = await self.registry.invoke(
            "state.query",
            {"material": "notes", "filter": {"id": "one"}, "where": {"id": "two"}},
            self.principal,
            "alias-conflict",
            selected,
        )
        self.assertEqual("invalid_arguments", conflict["error"]["code"])


if __name__ == "__main__":
    unittest.main()
