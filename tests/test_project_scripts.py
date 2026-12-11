"""Project Python snapshots, relative imports, caching and spawn execution."""

from __future__ import annotations

import asyncio
import copy
import gc
import multiprocessing
import os
from pathlib import Path
import pickle
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cordate.errors import ResearchError
from cordate.tools.project_scripts import (
    load_callable,
    load_module,
    parse_reference,
    process_handler,
    snapshot_digest,
)


def _spawn_call(connection, handler):
    try:
        connection.send(
            {
                "result": handler(
                    {"number": 6}, SimpleNamespace(identity="spawn-context")
                )
            }
        )
    except BaseException as exc:
        connection.send({"error": type(exc).__name__ + ": " + str(exc)})
    finally:
        connection.close()


def _hold_snapshot(connection, config):
    try:
        handler, version = load_callable(config, "script:tools/scripts/lazy.py:run", managed=True)
        connection.send(version)
        if connection.recv() == "read":
            connection.send(handler())
        del handler
    finally:
        connection.close()


def _hold_staging(connection, config):
    from cordate.tools import project_scripts

    make_stage = project_scripts.tempfile.mkdtemp

    def staged(*args, **kwargs):
        connection.send("leased")
        connection.recv()
        path = make_stage(*args, **kwargs)
        connection.send(path)
        connection.recv()
        return path

    try:
        with patch.object(project_scripts.tempfile, "mkdtemp", side_effect=staged):
            load_callable(config, "script:tools/scripts/calculate.py:calculate", managed=True)
    finally:
        connection.close()


SCRIPT = b"""from pathlib import Path
import json
import os
from .maths.helper import multiply

def calculate(arguments, context):
    data = json.loads((Path(__file__).parent / "parameters.json").read_text())
    return {"answer": multiply(arguments["number"], data["factor"]), "context": context.identity, "pid": os.getpid()}

async def calculate_async(arguments, context):
    return calculate(arguments, context)

constant = 12
"""


class ProjectScriptLoading(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.files = {
            "tools/scripts/calculate.py": SCRIPT,
            "tools/scripts/maths/helper.py": b"def multiply(a, b):\n    return a * b\n",
            "tools/scripts/parameters.json": b'{"factor": 7}',
            "tools/scripts/LICENSE": b"Test fixture, no external implementation.\n",
            "tools/scripts/unused.py": b'raise AssertionError("Undeclared script must not execute")\n',
            "assets/upstream/evil.py": b'raise AssertionError("Archive must not execute")\n',
        }
        self.config = SimpleNamespace(root=self.root, _files=copy.deepcopy(self.files))

    def tearDown(self):
        self.temp.cleanup()

    async def test_running_coroutine_pins_its_lazy_import_and_resource(self):
        self.files["tools/scripts/wait.py"] = (
            b"from pathlib import Path\nasync def read(gate):\n    await gate.wait()\n"
            b"    from .maths.helper import multiply\n"
            b"    return multiply(2,3), Path(__file__).with_name('parameters.json').read_bytes()\n"
        )
        cfg = SimpleNamespace(root=self.root, _files=self.files)
        handler, version = load_callable(cfg, "script:tools/scripts/wait.py:read", managed=True)
        namespace = handler.__module__.split(".")[0]
        cache = self.root / ".cordate/script-cache"
        gate = asyncio.Event()
        task = asyncio.create_task(handler(gate))
        del handler
        await asyncio.sleep(0)
        cfg._files["tools/scripts/parameters.json"] = b'{"factor":9}'
        current, changed = load_callable(cfg, "script:tools/scripts/wait.py:read", managed=True)
        self.assertNotEqual(version, changed)
        self.assertTrue((cache / version).is_dir())
        gate.set()
        self.assertEqual((6, b'{"factor": 7}'), await task)
        self.assertEqual((6, b'{"factor":9}'), await current(gate))
        del current
        gc.collect()
        self.assertFalse(any(name == namespace or name.startswith(namespace + ".") for name in sys.modules))
        self.assertEqual([".usage"], sorted(p.name for p in cache.iterdir()))

    def test_failed_managed_import_and_parallel_raw_import_ownership(self):
        self.config._files["tools/scripts/broken.py"] = (
            b"from .maths.helper import multiply\nraise RuntimeError('initialization failed')\n"
        )
        cache = self.root / ".cordate/script-cache"
        before = {name for name in sys.modules if name.startswith("_research_project_")}
        with self.assertRaisesRegex(RuntimeError, "initialization failed"):
            load_callable(self.config, "script:tools/scripts/broken.py:run", managed=True)
        self.assertEqual(before, {name for name in sys.modules if name.startswith("_research_project_")})
        self.assertEqual([".usage"], sorted(p.name for p in cache.iterdir()))
        handler, version = load_callable(self.config, "script:tools/scripts/calculate.py:calculate", managed=True)
        module = load_module(self.config, "tools/scripts/calculate.py")
        self.assertIs(module.calculate, handler.__wrapped__)
        del handler
        self.assertFalse((cache / (version + ".use")).exists())
        self.assertTrue((cache / version).is_dir())
        self.assertEqual(21, module.calculate({"number":3}, SimpleNamespace(identity="raw"))["answer"])

    def test_finalizer_can_release_another_version_inside_cache_maintenance(self):
        from cordate.tools import project_scripts
        handler, old = load_callable(self.config, "script:tools/scripts/calculate.py:calculate", managed=True)
        held = [handler]
        held.append(held)
        self.config._files["tools/scripts/parameters.json"] = b'{"factor":9}'
        enabled = gc.isenabled()
        gc.disable()
        try:
            del handler, held
            with patch.object(project_scripts, "_sweep_orphans", side_effect=lambda *_: gc.collect()):
                current, _ = load_callable(self.config, "script:tools/scripts/calculate.py:calculate", managed=True)
            self.assertFalse((self.root / ".cordate/script-cache" / old).exists())
            self.assertEqual(27, current({"number":3}, SimpleNamespace(identity="new"))["answer"])
        finally:
            if enabled:
                gc.enable()

    def test_loading_many_live_versions_does_not_reprobe_each_previous_reader(self):
        from cordate.tools import project_scripts
        live = []
        with patch.object(project_scripts, "monotonic", return_value=600), patch.object(
            project_scripts, "_can_prune_version", wraps=project_scripts._can_prune_version
        ) as probes:
            for i in range(24):
                self.config._files["tools/scripts/parameters.json"] = ('{"factor":%d}' % i).encode()
                handler, _ = load_callable(self.config, "script:tools/scripts/calculate.py:calculate", managed=True)
                live.append(handler)
            self.assertLessEqual(probes.call_count, 1)
        self.assertEqual([2*i for i in range(24)],
                         [fn({"number":2}, SimpleNamespace(identity="held"))["answer"] for fn in live])

    def test_orphan_sweep_enumerates_flat_stages_once_and_keeps_raw_versions(self):
        from cordate.tools import project_scripts

        cache = project_scripts._cache_directory(self.root)
        for index in range(65):
            version = f"{index:064x}"
            (cache / (version + ".use")).touch()
            (cache / version).mkdir()
            (cache / ("." + version + "-fixture0")).mkdir()
        raw = f"{64:064x}"
        (cache / (raw + ".raw-import")).touch()
        unmarked = cache / ("." + "a" * 64 + "-unmarked")
        unmarked.mkdir()
        scan = os.scandir
        opens = 0

        def counted(path):
            nonlocal opens
            if path in (cache, str(cache)):
                opens += 1
            return scan(path)

        with patch("os.scandir", side_effect=counted), project_scripts._cache_guard(cache):
            project_scripts._sweep_orphans(cache, 1)
        self.assertEqual(2, opens)
        self.assertEqual({".usage", raw, unmarked.name}, {path.name for path in cache.iterdir()})

    def test_orphan_sweep_preserves_live_stage_and_finds_late_stage_after_exit(self):
        from cordate.tools import project_scripts

        ctx = multiprocessing.get_context("spawn")
        cache = project_scripts._cache_directory(self.root)
        parent, child = ctx.Pipe()
        process = ctx.Process(target=_hold_staging, args=(child, self.config))
        process.start()
        child.close()
        scan = os.scandir
        opens = 0

        def counted(path):
            nonlocal opens
            if path in (cache, str(cache)):
                opens += 1
            return scan(path)

        try:
            self.assertTrue(parent.poll(10))
            self.assertEqual("leased", parent.recv())
            marker, = cache.glob("*.use")
            original_stage = cache / ("." + marker.stem + "-present0")
            original_stage.mkdir()
            with patch("os.scandir", side_effect=counted), project_scripts._cache_guard(cache):
                project_scripts._sweep_orphans(cache, 1)
            self.assertEqual(1, opens)
            self.assertTrue(marker.exists())
            self.assertTrue(original_stage.is_dir())
            can_prune = project_scripts._can_prune_version
            staged = None

            def exit_during_probe(directory, current):
                nonlocal staged
                if current == marker:
                    parent.send("stage")
                    self.assertTrue(parent.poll(10))
                    staged = Path(parent.recv())
                    self.assertTrue(staged.is_dir())
                    process.terminate()
                    process.join(10)
                    self.assertFalse(process.is_alive())
                return can_prune(directory, current)

            with patch.object(project_scripts, "_can_prune_version", side_effect=exit_during_probe):
                with project_scripts._cache_guard(cache):
                    project_scripts._sweep_orphans(cache, 2)
            self.assertIsNotNone(staged)
            self.assertFalse(staged.exists())
            self.assertFalse(original_stage.exists())
            self.assertFalse(marker.exists())
        finally:
            parent.close()
            if process.is_alive():
                process.terminate()
            process.join(10)

    def test_spawned_readers_survive_release_and_orphans_are_reclaimed(self):
        self.config._files["tools/scripts/lazy.py"] = (
            b"from pathlib import Path\ndef run():\n    from .maths.helper import multiply\n"
            b"    return multiply(2,3), Path(__file__).with_name('parameters.json').read_bytes()\n"
        )
        ctx = multiprocessing.get_context("spawn")
        cache = self.root / ".cordate/script-cache"
        for terminate in (False, True):
            parent, child = ctx.Pipe()
            process = ctx.Process(target=_hold_snapshot, args=(child, self.config))
            process.start()
            child.close()
            try:
                self.assertTrue(parent.poll(10))
                version = parent.recv()
                handler, same = load_callable(self.config, "script:tools/scripts/lazy.py:run", managed=True)
                self.assertEqual(version, same)
                del handler
                gc.collect()
                self.assertTrue((cache / version).is_dir())
                if terminate:
                    process.terminate()
                else:
                    parent.send("read")
                    self.assertTrue(parent.poll(10))
                    self.assertEqual((6, b'{"factor": 7}'), parent.recv())
                process.join(10)
                self.assertFalse(process.is_alive())
                if terminate:
                    self.config._files["tools/scripts/parameters.json"] = b'{"factor":8}'
                    # Resume in a new loader process. Its first bind sweeps the abandoned version.
                    new_parent, new_child = ctx.Pipe()
                    restarted = ctx.Process(target=_hold_snapshot, args=(new_child, self.config))
                    restarted.start()
                    new_child.close()
                    try:
                        self.assertTrue(new_parent.poll(10))
                        self.assertNotEqual(version, new_parent.recv())
                        new_parent.send("read")
                        self.assertTrue(new_parent.poll(10))
                        self.assertEqual((6, b'{"factor":8}'), new_parent.recv())
                        restarted.join(10)
                        self.assertEqual(0, restarted.exitcode)
                    finally:
                        new_parent.close()
                        if restarted.is_alive():
                            restarted.kill()
                        restarted.join(5)
                else:
                    self.assertEqual(0, process.exitcode)
                self.assertFalse((cache / version).exists())
            finally:
                parent.close()
                if process.is_alive():
                    process.kill()
                process.join(5)

    async def test_thread_async_relative_imports_and_adjacent_resources(self):
        before = list(sys.path)
        handler, code_digest = load_callable(
            self.config, "script:tools/scripts/calculate.py:calculate"
        )
        output = await asyncio.to_thread(
            handler, {"number": 3}, SimpleNamespace(identity="thread-context")
        )
        self.assertEqual(21, output["answer"])
        self.assertEqual("thread-context", output["context"])
        self.assertEqual(os.getpid(), output["pid"])
        async_handler, other_digest = load_callable(
            self.config, "script:tools/scripts/calculate.py:calculate_async"
        )
        self.assertEqual(code_digest, other_digest)
        self.assertEqual(
            28,
            (
                await async_handler(
                    {"number": 4}, SimpleNamespace(identity="async-context")
                )
            )["answer"],
        )
        self.assertEqual(before, sys.path)
        module = load_module(self.config, "tools/scripts/calculate.py")
        self.assertIs(module.calculate, handler)
        self.assertTrue(module.__name__.startswith("_research_project_"))
        self.assertEqual(64, len(code_digest))

    async def test_editing_local_source_does_not_mutate_old_snapshot(self):
        live = self.root / "tools/scripts/maths/helper.py"
        live.parent.mkdir(parents=True)
        live.write_text("def multiply(a, b):\n    return 1000\n")
        old, old_digest = load_callable(
            self.config, "script:tools/scripts/calculate.py:calculate"
        )
        context = SimpleNamespace(identity="snapshot")
        self.assertEqual(14, old({"number": 2}, context)["answer"])
        new_files = copy.deepcopy(self.files)
        new_files["tools/scripts/maths/helper.py"] = live.read_bytes()
        changed = SimpleNamespace(root=self.root, _files=new_files)
        new, new_digest = load_callable(
            changed, "script:tools/scripts/calculate.py:calculate"
        )
        self.assertNotEqual(old_digest, new_digest)
        self.assertEqual(1000, new({"number": 2}, context)["answer"])
        self.assertEqual(14, old({"number": 2}, context)["answer"])
        old_again, _ = load_callable(
            self.config, "script:tools/scripts/calculate.py:calculate"
        )
        self.assertIs(old_again, old)
        self.assertNotEqual(old.__module__, new.__module__)

    async def test_whole_script_snapshot_includes_data_but_excludes_archives(self):
        original = snapshot_digest(self.config)
        changed = copy.deepcopy(self.files)
        changed["assets/upstream/evil.py"] = b"Not part of runtime code."
        self.assertEqual(original, snapshot_digest(SimpleNamespace(_files=changed)))
        changed["tools/scripts/parameters.json"] = b'{"factor": 8}'
        self.assertNotEqual(original, snapshot_digest(SimpleNamespace(_files=changed)))
        # An unused Python file is retained for imports, never eagerly executed.
        handler, _ = load_callable(
            self.config, "script:tools/scripts/calculate.py:calculate"
        )
        self.assertEqual(
            7, handler({"number": 1}, SimpleNamespace(identity="ok"))["answer"]
        )
        namespace = handler.__module__.rsplit(".", 1)[0]
        self.assertNotIn(namespace + ".unused", sys.modules)

    async def test_cache_tampering_and_injected_dependencies_are_rejected(self):
        _, code_digest = load_callable(
            self.config, "script:tools/scripts/calculate.py:calculate"
        )
        cache = self.root / ".cordate/script-cache" / code_digest
        source = cache / "maths/helper.py"
        source.write_text("def multiply(a,b): return -9000\n")
        with self.assertRaises(ResearchError) as error:
            load_callable(self.config, "script:tools/scripts/calculate.py:calculate")
        self.assertEqual("script_cache_changed", error.exception.code)
        source.write_bytes(self.files["tools/scripts/maths/helper.py"])
        (cache / "injected.py").write_text("raise RuntimeError('injected')")
        with self.assertRaises(ResearchError):
            load_callable(self.config, "script:tools/scripts/calculate.py:calculate")

    async def test_missing_dependency_cannot_fall_back_to_cache_files(self):
        # The finder is the only importer for its namespace, even for imports
        # requested after module construction rather than during initial load.
        self.config._files["tools/scripts/lazy.py"] = (
            b"def run(arguments, context):\n    from .missing import value\n    return value\n"
        )
        handler, code_digest = load_callable(
            self.config, "script:tools/scripts/lazy.py:run"
        )
        cache = self.root / ".cordate/script-cache" / code_digest
        (cache / "missing.py").write_text("value = 'injected outside snapshot'\n")
        with self.assertRaises(ModuleNotFoundError):
            handler({}, None)

    async def test_cache_symlink_is_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / ".cordate").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ResearchError) as error:
            load_callable(self.config, "script:tools/scripts/calculate.py:calculate")
        self.assertEqual("script_cache_changed", error.exception.code)
        self.assertEqual([], list(outside.iterdir()))

    async def test_package_init_and_nested_relative_imports(self):
        self.config._files.update(
            {
                "tools/scripts/package/__init__.py": b"VALUE = 31\n",
                "tools/scripts/package/entry.py": b"from . import VALUE\nfrom ..maths.helper import multiply\ndef call(a, c): return multiply(VALUE, a['n'])\n",
            }
        )
        handler, _ = load_callable(
            self.config, "script:tools/scripts/package/entry.py:call"
        )
        self.assertEqual(62, handler({"n": 2}, None))
        module = load_module(self.config, "tools/scripts/package/__init__.py")
        self.assertEqual(31, module.VALUE)

    async def test_spawn_handler_is_pickleable_and_rebuilds_immutable_source(self):
        handler = process_handler(
            self.config, "script:tools/scripts/calculate.py:calculate"
        )
        handler = pickle.loads(pickle.dumps(handler))
        # Mutation after wrapper creation cannot change the child process code.
        self.config._files["tools/scripts/maths/helper.py"] = (
            b"def multiply(a,b): return -1\n"
        )
        context = multiprocessing.get_context("spawn")
        receive, send = context.Pipe(duplex=False)
        process = context.Process(target=_spawn_call, args=(send, handler))
        process.start()
        send.close()
        try:
            self.assertTrue(
                await asyncio.to_thread(receive.poll, 10), "Spawn child did not respond"
            )
            output = receive.recv()
            self.assertNotIn("error", output, output)
            self.assertEqual(42, output["result"]["answer"])
            self.assertEqual("spawn-context", output["result"]["context"])
            self.assertNotEqual(os.getpid(), output["result"]["pid"])
            await asyncio.to_thread(process.join, 5)
            self.assertEqual(0, process.exitcode)
        finally:
            receive.close()
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 5)

    def test_local_spawn_descriptor_stays_small_as_file_inventory_grows(self):
        reference = "script:tools/scripts/calculate.py:calculate"
        held, digest = load_callable(self.config, reference, managed=True)
        small = process_handler(self.config, reference).pinned_worker(digest)
        for i in range(300):
            self.config._files[f"tools/scripts/数据/参数-{i:04d}.txt"] = b"1"
        current, digest = load_callable(self.config, reference, managed=True)
        many = process_handler(self.config, reference).pinned_worker(digest)
        self.assertLess(abs(len(pickle.dumps(small)) - len(pickle.dumps(many))), 8)
        self.assertEqual(42, current({"number":6}, SimpleNamespace(identity="current"))["answer"])
        original = many.directory / "数据/参数-0000.txt"
        original.rename(original.with_name("另一个参数.txt"))
        with self.assertRaises(ResearchError) as changed:
            many({"number":6}, SimpleNamespace(identity="changed"))
        self.assertEqual("script_cache_changed", changed.exception.code)
        self.assertEqual(42, held({"number":6}, SimpleNamespace(identity="prior"))["answer"])

    async def test_process_wrapper_rejects_async_callable(self):
        handler = process_handler(
            self.config, "script:tools/scripts/calculate.py:calculate_async"
        )
        with self.assertRaises(ResearchError) as error:
            handler({"number": 1}, SimpleNamespace(identity="sync"))
        self.assertEqual("tool_contract", error.exception.code)

    async def test_bad_references_and_non_callable_exports(self):
        self.assertEqual(
            ("tools/scripts/a/b.py", "call"),
            parse_reference("script:tools/scripts/a/b.py:call"),
        )
        invalid = [
            "tools/scripts/a.py:run",
            "script:/tmp/a.py:run",
            "script:tools/scripts/../other.py:run",
            "script:tools/scripts/a/../../x.py:run",
            "script:tools/scripts/a\\b.py:run",
            "script:tools/scripts/a-b.py:run",
            "script:tools/scripts/a.b.py:run",
            "script:tools/scripts/class.py:run",
            "script:tools/scripts/a.py:obj.run",
            "script:assets/upstream/evil.py:run",
            "script:tools/scripts//a.py:run",
            "script:tools/scripts/./a.py:run",
            "script:tools/scripts/a.pyc:run",
            "script:tools/scripts/a.py:",
            "script:tools/scripts/a.py:run:extra",
        ]
        for reference in invalid:
            with self.subTest(reference=reference), self.assertRaises(ResearchError):
                parse_reference(reference)
        with self.assertRaises(ResearchError) as error:
            load_callable(self.config, "script:tools/scripts/calculate.py:constant")
        self.assertEqual("script_export", error.exception.code)
        with self.assertRaises(ResearchError) as error:
            load_module(self.config, "tools/scripts/not_there.py")
        self.assertEqual("script_missing", error.exception.code)


if __name__ == "__main__":
    unittest.main()
