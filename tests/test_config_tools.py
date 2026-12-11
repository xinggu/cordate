"""Real script tools through Registry, StateService and Node configuration edits."""

from __future__ import annotations

from dataclasses import replace
import asyncio
import gc
from multiprocessing.context import SpawnProcess
from multiprocessing.connection import Connection
import os
from pathlib import Path
import pickle
import shutil
import threading
import unittest
from unittest.mock import patch

import yaml

from cordate.app import Node
from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.tools.project_scripts import snapshot_digest
from cordate.tools.registry import MAX_RESULT_BYTES
from cordate.util import canonical_json

try:
    from . import test_tools as fixture_module
    from .test_runtime import CAPS
except ImportError:
    import test_tools as fixture_module
    from test_runtime import CAPS


SOURCE = """import os
from cordate.errors import ResearchError
from .offset import DELTA

def thread(arguments, context):
    context.checkpoint()
    return {"value": arguments["value"] + DELTA}

async def asynchronous(arguments, context):
    await context.checkpoint()
    return {"value": arguments["value"] + 3}

def process(arguments, context):
    context.checkpoint()
    receipt = context.state.call("state.append", {
        "material": "notes", "entry": {"domain": {"body": str(arguments["value"])}}
    })
    if receipt["status"] != "committed":
        error = receipt["error"]
        raise ResearchError(error["code"], error["message"], error.get("details"))
    return {"value": os.getpid()}

def identity(arguments, context):
    context.checkpoint()
    return {"value": os.getpid()}

def invalid_result(arguments, context):
    return {"value": "This violates the declared output schema"}

def raise_error(arguments, context):
    raise RuntimeError("Controlled scientific script failure")
"""

EXTENSION = """class ProjectProtocol:
    def __init__(self, node):
        self.node = node

    async def reconcile(self):
        self.node.store.put_local("test_protocol", "observed", {"version": 1})

    async def prompt(self, spec, instance, resolved):
        return "Project protocol prompt."

def install(node):
    return ProjectProtocol(node)
"""


class ConfigurationScriptIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Use the real fixture by composition. Inheriting ToolTests would make
        # unittest rediscover its entire existing suite a second time.
        self.fixture = fixture_module.ToolTests()
        await self.fixture.asyncSetUp()
        self.nodes = []
        directory = self.fixture.root / "tools/scripts"
        directory.mkdir(parents=True)
        (directory / "echo.py").write_text(SOURCE)
        (directory / "offset.py").write_text("DELTA = 1\n")

    async def asyncTearDown(self):
        for node in self.nodes:
            await node.close()
        await self.fixture.asyncTearDown()

    def reload(self):
        fixture = self.fixture
        fixture.config = load_project(fixture.root)
        fixture.state.set_config(fixture.config)
        fixture.registry.set_config(fixture.config)

    def select(self, export="thread", execution="thread"):
        file = self.fixture.root / "tools/echo.md"
        spec = yaml.safe_load(file.read_text().split("---", 2)[1])
        spec["implementation"] = "script:tools/scripts/echo.py:" + export
        spec["execution"] = execution
        file.write_text(
            "---\n"
            + yaml.safe_dump(spec, sort_keys=False)
            + "---\nProject tool fixture.\n"
        )
        self.reload()
        return self.fixture.toolset()

    async def test_real_thread_and_async_scripts_are_called_without_registration(self):
        fixture = self.fixture
        thread = self.select()
        self.assertIn("custom.echo", thread.ids)
        result = await fixture.invoke(2, "thread", toolset=thread)
        self.assertEqual("completed", result["status"], result)
        self.assertEqual({"value": 3}, result["result"])
        asynchronous = self.select("asynchronous", "async")
        result = await fixture.invoke(2, "async", toolset=asynchronous)
        self.assertEqual("completed", result["status"], result)
        self.assertEqual({"value": 5}, result["result"])

    async def test_spawn_uses_checked_local_files_and_keeps_the_prepared_version(self):
        fixture = self.fixture
        scripts = fixture.root / "tools/scripts"
        resource = scripts / "weights.bin"
        resource.write_bytes(b"a" * (2 * 1024 * 1024))
        (scripts / "echo.py").write_text(
            "from pathlib import Path\ndef read(arguments, context):\n"
            "    from .offset import DELTA\n"
            "    with Path(__file__).with_name('weights.bin').open('rb') as f:\n"
            "        return {'value': f.read(1)[0] + DELTA}\n"
        )
        old = self.select("read", "process")
        cache = fixture.root / ".cordate/script-cache" / snapshot_digest(fixture.config)
        resource.write_bytes(b"b" * resource.stat().st_size)
        (scripts / "offset.py").write_text("DELTA = 9\n")
        self.reload()
        new = fixture.toolset()
        sizes = []
        original_start = SpawnProcess.start
        def observed_start(process):
            sizes.append(len(pickle.dumps(process._args[1])))
            return original_start(process)
        with patch.object(SpawnProcess, "start", observed_start):
            self.assertEqual({"value": 98}, (await fixture.invoke(1, "old", toolset=old))["result"])
            self.assertEqual({"value": 107}, (await fixture.invoke(1, "new", toolset=new))["result"])
            with (cache / "weights.bin").open("r+b") as damaged:
                damaged.seek(-1, 2)
                damaged.write(b"c")
            failed = await fixture.invoke(1, "damaged", toolset=old)
            self.assertEqual("script_cache_changed", failed["error"]["code"])
            # If the entire disposable copy is gone, the retained binding can rebuild it.
            shutil.rmtree(cache)
            self.assertEqual({"value": 98}, (await fixture.invoke(1, "restore", toolset=old))["result"])
            self.assertEqual({"value": 98}, (await fixture.invoke(1, "restored", toolset=old))["result"])
        self.assertTrue(all(size < 4096 for size in sizes[:3] + sizes[4:]), sizes)
        self.assertGreater(sizes[3], resource.stat().st_size)

    async def test_shutdown_during_spawn_never_enters_handler_and_reaps_child(self):
        fixture = self.fixture
        marker = fixture.root / "called"
        (fixture.root / "tools/scripts/echo.py").write_text(
            f"from pathlib import Path\ndef run(args, context):\n    Path({str(marker)!r}).touch()\n"
            "    return {'value': 1}\n"
        )
        selected = self.select("run", "process")
        starting, resume = threading.Event(), threading.Event()
        original = SpawnProcess.start
        children = []
        def delayed(process):
            children.append(process)
            starting.set()
            if not resume.wait(5):
                raise TimeoutError("event loop did not run during startup")
            original(process)
        with patch.object(SpawnProcess, "start", delayed):
            call = asyncio.create_task(fixture.invoke(1, "cancel-start", toolset=selected))
            try:
                self.assertTrue(await asyncio.to_thread(starting.wait, 3))
                execution, = fixture.registry._running.values()
                closing = asyncio.create_task(fixture.registry.aclose(timeout=.01))
                async with asyncio.timeout(3):
                    while not execution.cancelling():
                        await asyncio.sleep(.005)
                execution.cancel()
            finally:
                resume.set()
            await closing
            self.assertEqual("unknown", (await call)["status"])
        self.assertFalse(marker.exists())
        self.assertTrue(children[0]._closed)

    async def test_spawn_checks_normalized_utf8_result_limit_before_reply(self):
        fixture = self.fixture
        schema_file = fixture.root / "tools/echo.md"
        _, front, body = schema_file.read_text().split("---", 2)
        spec = yaml.safe_load(front)
        spec["output_schema"]["properties"]["value"]["type"] = "string"
        spec["output_schema"]["properties"]["n"] = {"type": "integer", "description": "Normalized number"}
        schema_file.write_text("---\n" + yaml.safe_dump(spec) + "---" + body)
        overhead = len(canonical_json({"value": "", "n": 1}).encode())
        count, rest = divmod(MAX_RESULT_BYTES - overhead, len("界".encode()))
        (fixture.root / "tools/scripts/echo.py").write_text(
            "def report(a, context):\n"
            f"    text = '界' * {count} + 'x' * {rest}\n"
            "    if a['value']:\n"
            "        context.state.call('state.append', {'material':'notes','entry':{'domain':{'body':'measured'}}})\n"
            "        text += '界'\n"
            "    return {'n': 1.0, 'value': text}\n"
        )
        toolset = self.select("report", "process")
        good = await fixture.invoke(0, "at-boundary", toolset=toolset)
        self.assertEqual("completed", good["status"], good.get("error"))
        self.assertIs(type(good["result"]["n"]), int)
        self.assertEqual(MAX_RESULT_BYTES, len(canonical_json(good["result"]).encode()))
        terminal = []
        original = Connection.recv
        def received(conn):
            message = original(conn)
            if isinstance(message, dict) and message.get("kind") in {"result", "error"}:
                terminal.append((message["kind"], len(pickle.dumps(message))))
            return message
        with patch.object(Connection, "recv", received):
            rejected = await fixture.invoke(1, "too-large", toolset=toolset)
            self.assertEqual("tool_result_size", rejected["error"]["code"])
            self.assertEqual(rejected, await fixture.invoke(1, "too-large", toolset=toolset))
        self.assertEqual(["error"], [kind for kind, _ in terminal])
        self.assertLess(terminal[0][1], 4096)
        self.assertEqual(1, len(rejected["effects"]))
        self.assertEqual(1, len(fixture.store.list_records("notes")))

    async def test_revocation_after_process_creation_prevents_handler_entry(self):
        fixture = self.fixture
        marker = fixture.root / "entered-handler"
        (fixture.root / "tools/scripts/echo.py").write_text(
            f"from pathlib import Path\ndef run(a,c):\n    Path({str(marker)!r}).touch()\n    return {{'value':1}}\n"
        )
        toolset = self.select("run", "process")
        spawned, resume = threading.Event(), threading.Event()
        original = SpawnProcess.start
        def delayed_return(process):
            original(process)
            spawned.set()
            if not resume.wait(5):
                raise TimeoutError("node did not finish the configuration change")
        with patch.object(SpawnProcess, "start", delayed_return):
            call = asyncio.create_task(fixture.invoke(1, "revoked-during-start", toolset=toolset))
            try:
                self.assertTrue(await asyncio.to_thread(spawned.wait, 4))
                (fixture.root / "tools/echo.md").unlink()
                self.reload()
            finally:
                resume.set()
            response = await call
        self.assertNotEqual("completed", response["status"])
        self.assertFalse(marker.exists())

    async def test_script_diagnostics_remain_durable_and_replayable(self):
        fixture = self.fixture
        (fixture.root / "tools/scripts/echo.py").write_text(
            "from pathlib import Path\nfrom cordate.errors import ResearchError\n"
            "def measure(a, context):\n"
            "    if a['value'] == 0:\n"
            "        context.state.call('state.append', {'material':'notes','entry':{'domain':{'body':'attempt'}}})\n"
            "        details = {'file': Path('measurement.csv')}\n"
            "    elif a['value'] == 1: details = {'log': 'x' * (2 * 1024**2)}\n"
            "    else: details = {'file': 'measurement.csv'}\n"
            "    raise ResearchError('measurement_missing', 'Missing measurement', details)\n"
        )
        for mode in ("thread", "process"):
            selected = self.select("measure", mode)
            for i in range(3):
                call_id = f"diagnostic-{mode}-{i}"
                failed = await fixture.invoke(i, call_id, toolset=selected)
                self.assertEqual("failed", failed["status"])
                error = {"code": "measurement_missing", "message": "Missing measurement"}
                if i == 2:
                    error["details"] = {"file": "measurement.csv"}
                self.assertEqual(error, failed["error"])
                self.assertEqual(failed, await fixture.invoke(i, call_id, toolset=selected))
        self.assertEqual(2, len(fixture.store.list_records("notes")))

    async def test_slow_state_reader_does_not_block_the_node_or_hold_the_pipe_after_shutdown(self):
        fixture = self.fixture
        length = 900 * 1024
        receipt = await fixture.state.call("append", {"material": "notes", "entry": {"domain": {"body": "n" * length}}},
                                           fixture.principal, "large-note")
        self.assertEqual("committed", receipt["status"])
        key = fixture.store.list_records("notes")[0]["id"]
        release = fixture.root / "read-reply"
        (fixture.root / "tools/scripts/echo.py").write_text(
            "import time\nfrom pathlib import Path\nfrom multiprocessing.connection import Connection\n"
            "from unittest.mock import patch\ndef read(a, context):\n"
            "    original = Connection.recv\n    def receive(conn):\n        deadline = time.monotonic() + 5\n"
            f"        while not Path({str(release)!r}).exists():\n"
            "            if time.monotonic() >= deadline: raise TimeoutError('node did not resume reader')\n"
            "            time.sleep(.01)\n        return original(conn)\n"
            "    with patch.object(Connection, 'recv', receive):\n"
            f"        r = context.state.call('state.get', {{'material': 'notes', 'id': {key!r}}})\n"
            "    return {'value': len(r['record']['domain']['body'])}\n"
        )
        selected = self.select("read", "process")
        sending = threading.Event()
        original_send = Connection.send
        def observed_send(conn, data):
            if isinstance(data, dict) and isinstance(data.get("result"), dict) and "record" in data["result"]:
                sending.set()
            return original_send(conn, data)
        with patch.object(Connection, "send", observed_send):
            try:
                first = asyncio.create_task(fixture.invoke(1, "resume-reader", toolset=selected))
                self.assertTrue(await asyncio.to_thread(sending.wait, 4))
                release.touch()
                self.assertEqual({"value": length}, (await first)["result"])
                release.unlink()
                sending.clear()
                second = asyncio.create_task(fixture.invoke(1, "stop-reader", toolset=selected))
                self.assertTrue(await asyncio.to_thread(sending.wait, 4))
                async with asyncio.timeout(3):
                    await fixture.registry.aclose(timeout=.01)
                    self.assertEqual("unknown", (await second)["status"])
            finally:
                release.touch()

    async def test_busy_thread_keeps_old_files_after_rotation_and_registry_shutdown(self):
        fixture = self.fixture
        scripts = fixture.root / "tools/scripts"
        (scripts / "echo.py").write_text(
            "from pathlib import Path\ndef thread(arguments, context):\n"
            "    entered.set()\n    if not resume.wait(10): raise TimeoutError()\n"
            "    from .offset import DELTA\n"
            "    results.append((DELTA, Path(__file__).with_name('factor.txt').read_text()))\n"
            "    done.set()\n    return {'value': DELTA}\n"
        )
        (scripts / "factor.txt").write_text("original")
        toolset = self.select()
        handler = toolset.bindings["custom.echo"].handler
        directory = Path(handler.__wrapped__.__globals__["__file__"]).parent
        entered, resume, done = (threading.Event() for _ in range(3))
        results = []
        handler.__wrapped__.__globals__.update(entered=entered, resume=resume, done=done, results=results)
        task = asyncio.create_task(fixture.invoke(2, "long-thread", toolset=toolset))
        del handler, toolset
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            (scripts / "factor.txt").write_text("changed")
            (scripts / "offset.py").write_text("DELTA = 9\n")
            self.reload()
            await fixture.registry.aclose(timeout=0.01)
            self.assertEqual("unknown", (await task)["status"])
            gc.collect()
            self.assertTrue(directory.is_dir())
        finally:
            resume.set()
        self.assertTrue(await asyncio.to_thread(done.wait, 5))
        self.assertEqual([(1, "original")], results)
        async with asyncio.timeout(5):
            while directory.exists():
                await asyncio.sleep(.01)

    async def test_node_shutdown_releases_prepared_tools_after_config_edit(self):
        self.select()
        await self.fixture.registry.aclose()
        node = await Node(self.fixture.root, auto_drive=False).start()
        try:
            instance = node.runtime.list_instances(include_history=False)[0]
            spec = await node.runtime.prepare_execution(instance["instance_id"], capabilities=CAPS)
            self.assertIn("custom.echo", node.runtime.execution_toolset(spec["execution_id"]).ids)
            version = snapshot_digest(node.config)
            cache = node.private / "script-cache" / version
            await node.edit_config({"tools/scripts/offset.py": "DELTA = 8\n"}, node.config.version)
            self.assertTrue(cache.exists())
        finally:
            await node.close()
        self.assertFalse(cache.exists())

    async def test_real_spawn_process_and_state_rpc_retain_the_original_authority(self):
        fixture = self.fixture
        self.select("process", "process")
        selected = fixture.toolset(tools_selections=["all", ["custom.echo"], "all"])
        self.assertNotIn("state.append", selected.ids)
        result = await fixture.invoke(4, "process-write", toolset=selected)
        self.assertEqual("completed", result["status"], result)
        self.assertNotEqual(os.getpid(), result["result"]["value"])
        records = fixture.store.list_records("notes")
        self.assertEqual(1, len(records))
        self.assertEqual("4", records[0]["domain"]["body"])
        self.assertEqual(fixture.principal.actor_id, records[0]["author"]["id"])
        restricted = replace(
            fixture.principal,
            permission_layers=(
                *fixture.principal.permission_layers,
                {"read": {"notes": {}}},
            ),
        )
        denied = await fixture.registry.invoke(
            "custom.echo", {"value": 5}, restricted, "process-denied", selected
        )
        self.assertEqual("failed", denied["status"], denied)
        self.assertEqual("permission_denied", denied["error"]["code"])
        self.assertEqual(1, len(fixture.store.list_records("notes")))

    async def test_old_toolset_keeps_old_dependency_and_call_id_cannot_switch_code(
        self,
    ):
        fixture = self.fixture
        old = self.select()
        first = await fixture.invoke(2, "bound-call", toolset=old)
        self.assertEqual({"value": 3}, first["result"])
        (fixture.root / "tools/scripts/offset.py").write_text("DELTA = 9\n")
        self.reload()
        new = fixture.toolset()
        self.assertNotEqual(
            old.bindings["custom.echo"].version, new.bindings["custom.echo"].version
        )
        self.assertEqual(
            {"value": 3},
            (await fixture.invoke(2, "old-new-call", toolset=old))["result"],
        )
        self.assertEqual(
            {"value": 11}, (await fixture.invoke(2, "new-call", toolset=new))["result"]
        )
        self.assertEqual(first, await fixture.invoke(2, "bound-call", toolset=old))
        conflict = await fixture.invoke(2, "bound-call", toolset=new)
        self.assertEqual("failed", conflict["status"], conflict)
        self.assertEqual("call_conflict", conflict["error"]["code"])

    async def test_execution_mode_change_is_a_distinct_binding_with_old_toolset_retained(
        self,
    ):
        fixture = self.fixture
        old = self.select("identity", "thread")
        source_digest = snapshot_digest(fixture.config)
        self.assertEqual(
            os.getpid(),
            (await fixture.invoke(2, "mode-bound", toolset=old))["result"]["value"],
        )
        new = self.select("identity", "process")
        self.assertEqual(source_digest, snapshot_digest(fixture.config))
        self.assertNotEqual(
            old.bindings["custom.echo"].version, new.bindings["custom.echo"].version
        )
        self.assertNotEqual(
            old.bindings["custom.echo"].fingerprint,
            new.bindings["custom.echo"].fingerprint,
        )
        self.assertNotEqual(
            os.getpid(),
            (await fixture.invoke(2, "new-process", toolset=new))["result"]["value"],
        )
        self.assertEqual(
            os.getpid(),
            (await fixture.invoke(2, "old-thread", toolset=old))["result"]["value"],
        )
        conflict = await fixture.invoke(2, "mode-bound", toolset=new)
        self.assertEqual("call_conflict", conflict["error"]["code"])

    async def test_tool_revocation_schema_rejection_and_script_errors_are_not_success(
        self,
    ):
        fixture = self.fixture
        selected = self.select()
        invalid = await fixture.invoke(True, "bad-arguments", toolset=selected)
        self.assertEqual("failed", invalid["status"], invalid)
        self.assertEqual("invalid_arguments", invalid["error"]["code"])
        bad_result = self.select("invalid_result")
        invalid = await fixture.invoke(1, "bad-output", toolset=bad_result)
        self.assertEqual("failed", invalid["status"], invalid)
        self.assertEqual("invalid_tool_result", invalid["error"]["code"])
        self.assertNotIn("result", invalid)
        failing = self.select("raise_error")
        failure = await fixture.invoke(1, "script-exception", toolset=failing)
        self.assertEqual("failed", failure["status"], failure)
        self.assertEqual("tool_exception", failure["error"]["code"])
        fixture.project["deployment"]["instance_groups"]["workers"]["tools"] = []
        fixture_module.write_yaml(fixture.root / "project.yaml", fixture.project)
        self.reload()
        denied = await fixture.invoke(2, "revoked", toolset=selected)
        self.assertEqual("failed", denied["status"], denied)
        self.assertEqual("tool_forbidden", denied["error"]["code"])
        self.assertEqual([], fixture.store.list_records("notes"))

    async def test_node_editor_accepts_project_scripts_and_refuses_asset_python(self):
        self.select()
        node = await Node(self.fixture.root, auto_drive=False).start()
        self.nodes.append(node)
        before = node.config.version
        result = await node.edit_config(
            {"tools/scripts/offset.py": "DELTA = 12\n"}, before
        )
        self.assertNotEqual(before, result["version"])
        self.assertEqual(
            "DELTA = 12\n", node.config.read_text("tools/scripts/offset.py")
        )
        self.assertEqual(
            "DELTA = 12\n", node.read_config_file("tools/scripts/offset.py")
        )
        with self.assertRaises(ResearchError) as error:
            await node.edit_config(
                {"assets/execute.py": "raise RuntimeError('not allowed here')\n"},
                node.config.version,
            )
        self.assertEqual("unsafe_path", error.exception.code)
        self.assertFalse((self.fixture.root / "assets/execute.py").exists())

    async def test_local_script_extension_loads_without_installed_entry_points(self):
        fixture = self.fixture
        (fixture.root / "tools/scripts/protocol.py").write_text(EXTENSION)
        fixture.project["deployment"]["extensions"] = [
            "script:tools/scripts/protocol.py:install"
        ]
        fixture_module.write_yaml(fixture.root / "project.yaml", fixture.project)
        # No installed extension can satisfy the project; source is carried by
        # the project's explicitly referenced tools/scripts module alone.
        with patch(
            "cordate.extensions.importlib.metadata.entry_points", return_value=[]
        ):
            node = await Node(fixture.root, auto_drive=False).start()
        self.nodes.append(node)
        self.assertEqual(1, len(node.runtime.extensions))
        self.assertEqual(
            {"version": 1}, node.store.get_local("test_protocol", "observed")
        )
        extension = node.runtime.extensions[0]
        self.assertEqual("Project protocol prompt.", await extension.prompt({}, {}, {}))
        before = node.config.version
        with self.assertRaises(ResearchError) as error:
            await node.edit_config(
                {
                    "tools/scripts/protocol.py": EXTENSION.replace(
                        '"version": 1', '"version": 2'
                    )
                },
                before,
            )
        self.assertEqual("restart_required", error.exception.code)
        self.assertEqual(before, node.config.version)
        self.assertEqual(
            EXTENSION, (fixture.root / "tools/scripts/protocol.py").read_text()
        )
        result = await node.edit_config(
            {"prompts/researcher.md": "A hot-updated role prompt."}, before
        )
        self.assertNotEqual(before, result["version"])
        self.assertEqual(
            "A hot-updated role prompt.", node.config.read_text("prompts/researcher.md")
        )

    async def test_execution_field_is_restricted_to_explicit_script_tools(self):
        file = self.fixture.root / "tools/echo.md"
        spec = yaml.safe_load(file.read_text().split("---", 2)[1])
        spec["execution"] = "process"
        self.assertEqual("trusted.echo", spec["implementation"])
        file.write_text(
            "---\n" + yaml.safe_dump(spec, sort_keys=False) + "---\nInvalid binding.\n"
        )
        with self.assertRaises(ResearchError):
            load_project(self.fixture.root)


if __name__ == "__main__":
    unittest.main()
