"""Pi admission, child lifetime and budget settlement without provider traffic."""
import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

from cordate.app import Node
from cordate.errors import ResearchError
from cordate.runtime.engine import Runtime
from cordate.scaffold import initialize_project
from cordate_executors.base import ConfirmedCancellation, ExecutionContext
from cordate_executors.driver import Driver
from cordate_executors.pi import WORKER, PiAdapter, _message_meter


MODELS = [
    {"id":"fixture/test", "levels":["off","low"], "supports_temperature":True},
    {"id":"relay/fixture/test", "levels":["off"], "supports_temperature":False},
    {"id":"relay/test", "levels":["off"], "supports_temperature":False},
]

FAKE_SDK_INDEX = r"""
import { writeFileSync } from 'node:fs';
const models = [{id:'fake', provider:'fixture', api:'openai-completions'}];
export function getAgentDir() { return process.cwd(); }
export class DefaultResourceLoader {
  constructor(options) { this.options = options; }
  async reload() {}
  getExtensions() { return { extensions: [], errors: [] }; }
}
export const SettingsManager = {
  inMemory() { return { getDefaultTools: () => undefined }; },
  create() { return { getGlobalSettings: () => ({}), getHttpIdleTimeoutMs: () => 0 }; },
};
export class SessionManager {
  static create(cwd, dir) { return { getSessionFile: () => dir + '/fake-session.jsonl' }; }
  static open(path) { return { getSessionFile: () => path }; }
}
export const ModelRuntime = {
  async create() { return { getAvailable: async () => models }; },
};
export async function createAgentSession(options) {
  if (process.env.PI_FAKE_CAPTURE)
    writeFileSync(process.env.PI_FAKE_CAPTURE, JSON.stringify({tools: options.tools || []}));
  const extra = process.env.PI_FAKE_EXTRA_TOOLS ? JSON.parse(process.env.PI_FAKE_EXTRA_TOOLS) : [];
  const drop = process.env.PI_FAKE_DROP_TOOLS ? JSON.parse(process.env.PI_FAKE_DROP_TOOLS) : [];
  const active = [...new Set([...(options.tools || []), ...extra])]
    .filter(name => !drop.includes(name));
  const listeners = [];
  const session = {
    agent: { streamFunction: async () => { throw new Error('fake transport'); } },
    sessionId: 'fake-session',
    model: options.model,
    thinkingLevel: options.thinkingLevel ?? 'off',
    getActiveToolNames: () => [...active],
    subscribe: listener => { listeners.push(listener); },
    bindExtensions: async () => {},
    async prompt() {
      for (const listener of [...listeners]) {
        listener({type:'message_end', message:{role:'assistant', stopReason:'completed',
          content:[{type:'text', text:'fake answer'}],
          usage:{input:3, output:1, cacheRead:0, cacheWrite:0, totalTokens:4}}});
      }
    },
    waitForIdle: async () => {},
    sendCustomMessage: async () => {},
    dispose: () => {},
    abort: async () => {},
  };
  return {session, extensionsResult:{errors:[]}, modelFallbackMessage: undefined};
}
"""


def fake_worker_runtime(directory):
    packages = {
        "@earendil-works/pi-coding-agent": (
            "1.5.2",
            {
                "dist/index.js": FAKE_SDK_INDEX,
                "dist/core/http-dispatcher.js":
                    "export function applyHttpProxySettings() {}\n"
                    "export function configureHttpDispatcher() {}\n",
            },
        ),
        "@earendil-works/pi-ai": (
            "1.5.2",
            {
                "dist/index.js":
                    "export function getSupportedThinkingLevels() { return ['off']; }\n"
            },
        ),
        "@kky42/pi-goal": ("1.0.11", {"index.ts": "export {};\n"}),
    }
    for name, (version, files) in packages.items():
        package = directory / "node_modules" / name
        package.mkdir(parents=True, exist_ok=True)
        (package / "package.json").write_text(
            json.dumps({"name": name, "version": version, "type": "module"})
        )
        for relative, content in files.items():
            entry = package / relative
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text(content)

# The integration test uses a real pipe and process. scripts/verify_pi.py separately
# checks both sides of the protocol with the pinned SDK and a local streaming model.
CHILD = """import json, os, sys
from pathlib import Path
work={}
def send(value): print(json.dumps({"id":key,"event":value}),flush=True)
def closed(code): print(json.dumps({"id":key,"closed":code}),flush=True)
for line in sys.stdin:
    msg=json.loads(line); key=msg["id"]
    if msg.get("catalog"):
        print(json.dumps({"id":key,"models":[{"id":"fixture/test","levels":["off"]}]}),flush=True)
    elif msg.get("open"):
        work[key]=Path(msg["cwd"])
    elif msg.get("stop"):
        closed(-1)
    elif "model" in msg["data"]:
        if os.environ["PI_TEST_CASE"]=="setup" and not (work[key]/"tested").exists():
            (work[key]/"tested").touch()
            send({"type":"error","code":"pi_session_missing"})
            closed(1)
        else: send({"type":"ready","session_id":"fixture.jsonl"})
    elif msg["data"]=={"type":"start"}:
        (work[key]/"dispatched").write_text(str(os.getpid()))
        send({"type":"message","text":"output","usage":{"input":9,"output":3,"cacheRead":0,"cacheWrite":0,"totalTokens":12}})
        # NEXT_DELTA
"""


def installed_fixture(directory):
    from cordate_executors.pi import PI_VERSION, GOAL_VERSION
    modules = directory / "node_modules"
    packages = {"@earendil-works/pi-coding-agent":(PI_VERSION, ["dist/index.js","dist/core/http-dispatcher.js","dist/bundle/cli.js"]),
                "@earendil-works/pi-ai":(PI_VERSION, ["dist/index.js"]),
                "@kky42/pi-goal":(GOAL_VERSION, ["index.ts"])}
    for name, (version, files) in packages.items():
        package = modules / name
        package.mkdir(parents=True, exist_ok=True)
        (package / "package.json").write_text(json.dumps({"name":name,"version":version,"type":"module"}))
        for file in files:
            entry = package / file
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text("export {};")
    (modules / ".bin").mkdir(exist_ok=True)
    for name in ("pi","pi.cmd"):
        (modules / ".bin" / name).write_text("fixture")


class PiNodeVersionTests(unittest.TestCase):
    def test_pinned_goal_engine_range_is_checked_before_install_and_on_an_installed_runtime(self):
        from cordate_executors import pi
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for version, allowed in (("22.18.9",False),("22.19.0",True),("24.0.0-rc.1",False),
                                     ("26.10.2+build.1",True),("27.0.0",False)):
                with self.subTest(version=version):
                    binary = root/("node-"+version)
                    binary.touch()
                    directory = root/("pi-"+version)
                    report = subprocess.CompletedProcess([],0,json.dumps([version,str(binary)]).encode())
                    with (patch.object(pi,"runtime_directory",return_value=directory),
                          patch.object(pi.shutil,"which",return_value=str(binary)),
                          patch.object(pi.subprocess,"run",return_value=report) as probe,
                          patch.object(pi,"_run_install") as npm):
                        if allowed:
                            installed_fixture(directory)
                            self.assertEqual(directory,pi.ensure_runtime())
                            self.assertEqual(directory,pi.ensure_runtime())
                            probe.assert_called_once()
                        else:
                            for installed in (False, True):
                                if installed:
                                    installed_fixture(directory)
                                with self.assertRaises(ResearchError) as refused:
                                    pi.ensure_runtime()
                                self.assertEqual("pi_node_version",refused.exception.code)
                        npm.assert_not_called()

    def test_version_manager_reselects_its_target_and_replacement_invalidates_cached_binary(self):
        from cordate_executors import pi
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shim, binary = root/"shim", root/"node"
            for p in (shim,binary):
                p.write_bytes(b"fixture")
            def version(v):
                return subprocess.CompletedProcess([],0,json.dumps([v,str(binary)]).encode())
            with (patch.object(pi.shutil,"which",return_value=str(shim)),
                  patch.object(pi.subprocess,"run",side_effect=[version("24.0.0"),version("27.0.0")]) as probe):
                self.assertEqual(str(binary),pi._compatible_node())
                with self.assertRaises(ResearchError) as bad:
                    pi._compatible_node()
                self.assertEqual("pi_node_version",bad.exception.code)
                self.assertEqual(2,probe.call_count)
            with (patch.object(pi.shutil,"which",return_value=str(binary)),
                  patch.object(pi.subprocess,"run",side_effect=[version("24.0.0"),version("27.0.0")]) as probe):
                self.assertEqual(str(binary),pi._compatible_node())
                self.assertEqual(str(binary),pi._compatible_node())
                replacement=root/"replaced"
                replacement.write_bytes(binary.read_bytes())
                replacement.replace(binary)
                with self.assertRaises(ResearchError):
                    pi._compatible_node()
                self.assertEqual(2,probe.call_count)


class PiInstallationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("cordate_executors.pi._compatible_node",return_value="node"))

    def test_completed_download_survives_a_check_interruption_and_recovers_without_npm(self):
        from cordate_executors.pi import ensure_runtime, installed
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)/"runtime"
            directory.mkdir()
            original = directory/"keep"
            original.write_text("previous installation")
            ready = directory.with_name(".runtime.ready")
            def download(args,**options):
                installed_fixture(Path(args[args.index("--prefix")+1]))
            with (patch("cordate_executors.pi.runtime_directory",return_value=directory),
                  patch("cordate_executors.pi.shutil.which",return_value="npm"),
                  patch("cordate_executors.pi._run_install",side_effect=download) as npm,
                  patch("cordate_executors.pi._loads_runtime",side_effect=ResearchError("pi_check_failed","interrupted"))):
                with self.assertRaises(ResearchError) as failed:
                    ensure_runtime()
                self.assertEqual("pi_check_failed",failed.exception.code)
                npm.assert_called_once()
            self.assertEqual("previous installation",original.read_text())
            self.assertTrue(installed(ready))
            evidence = (ready/"node_modules/@kky42/pi-goal/package.json").stat().st_ino
            with (patch("cordate_executors.pi.runtime_directory",return_value=directory),
                  patch("cordate_executors.pi.shutil.which",return_value=None),
                  patch("cordate_executors.pi._run_install") as npm,
                  patch("cordate_executors.pi._loads_runtime",return_value=True) as check):
                self.assertEqual(directory,ensure_runtime())
                check.assert_called_once_with(ready,"node")
                npm.assert_not_called()
            self.assertTrue(installed(directory))
            self.assertFalse(ready.exists())
            self.assertEqual(evidence,(directory/"node_modules/@kky42/pi-goal/package.json").stat().st_ino)

    def test_probe_distinguishes_an_explicit_package_rejection_from_an_interruption(self):
        from cordate_executors.pi import _loads_runtime
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            for code in (0,78,1,-15):
                with self.subTest(code=code), patch("cordate_executors.pi.subprocess.run",
                        return_value=subprocess.CompletedProcess([],code)):
                    if code in (0,78):
                        self.assertEqual(code==0,_loads_runtime(directory,"node"))
                    else:
                        with self.assertRaises(ResearchError) as interrupted:
                            _loads_runtime(directory,"node")
                        self.assertEqual("pi_check_failed",interrupted.exception.code)

    def test_normal_launch_finishes_interrupted_repair_even_if_old_package_files_still_exist(self):
        from cordate_executors import pi
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)/"runtime"
            installed_fixture(directory)
            (directory/"damaged").touch()
            ready = directory.with_name(".runtime.ready")
            def download(args,**options):
                installed_fixture(Path(args[args.index("--prefix")+1]))
            with (patch.object(pi,"runtime_directory",return_value=directory),
                  patch.object(pi.shutil,"which",return_value="npm"),
                  patch.object(pi,"_run_install",side_effect=download) as npm):
                with patch.object(pi,"_loads_runtime",side_effect=[False,ResearchError("pi_check_failed","interrupted")]):
                    with self.assertRaises(ResearchError):
                        pi.ensure_runtime(verify=True)
                self.assertTrue(pi.installed(directory) and pi.installed(ready))
                with patch.object(pi,"_loads_runtime",side_effect=lambda path,node:not (path/"damaged").exists()):
                    self.assertEqual(directory,pi.ensure_runtime())
                npm.assert_called_once()
            self.assertFalse((directory/"damaged").exists())
            self.assertFalse(ready.exists())
            self.assertEqual(1,len(list(Path(tmp).glob("runtime.previous-*/runtime/damaged"))))

    def test_npm_outliving_its_installer_does_not_block_another_publisher(self):
        from cordate.util import lock_exclusive
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            download = """from pathlib import Path
import sys,time
p=Path(sys.argv[1]);(p/'working').touch()
deadline=time.monotonic()+10
while not (p/'finish').exists() and time.monotonic()<deadline: time.sleep(.01)
(p/'done').touch()
"""
            installer = """from pathlib import Path
import sys
from cordate_executors.pi import _run_install,_lock_install
p=Path(sys.argv[1])
with (p/'lock').open('a+b') as lock:
    _lock_install(lock.fileno())
    _run_install([sys.executable,'-c',sys.argv[2],str(p)],cwd=p)
"""
            env = {**os.environ,"PYTHONPATH":os.pathsep.join(str(Path(p).resolve()) for p in sys.path)}
            with subprocess.Popen([sys.executable,"-c",installer,str(root),download],env=env) as process:
                try:
                    until=time.monotonic()+5
                    while not (root/"working").exists() and time.monotonic()<until:
                        time.sleep(.01)
                    self.assertTrue((root/"working").exists())
                    process.kill()
                    process.wait(timeout=3)
                    with (root/"lock").open("r+b") as lock:
                        lock_exclusive(lock.fileno(),blocking=False)
                        self.assertFalse((root/"done").exists())
                finally:
                    (root/"finish").touch()
                    if process.poll() is None:
                        process.kill()
                    until=time.monotonic()+3
                    while (root/"working").exists() and not (root/"done").exists() and time.monotonic()<until:
                        time.sleep(.01)

    def test_catalog_health_requires_pinned_versions_and_actual_worker_entries(self):
        from cordate_executors.pi import installed
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            installed_fixture(directory)
            self.assertTrue(installed(directory))
            goal = directory / "node_modules/@kky42/pi-goal/package.json"
            saved = goal.read_bytes()
            goal.write_text('{"version":"0.0.1"}')
            self.assertFalse(installed(directory))
            goal.write_bytes(saved)
            (directory / "node_modules/@earendil-works/pi-coding-agent/dist/core/http-dispatcher.js").unlink()
            self.assertFalse(installed(directory))

    def test_incomplete_directory_is_repairable_and_failed_download_preserves_it(self):
        from cordate_executors.pi import ensure_runtime, installed
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "runtime"
            directory.mkdir()
            original = directory / "previous-data"
            original.write_text("retain")
            def download(command, **kwargs):
                installed_fixture(Path(command[command.index("--prefix")+1]))
            with (patch("cordate_executors.pi.runtime_directory", return_value=directory),
                  patch("cordate_executors.pi.shutil.which", side_effect=lambda name:name),
                  patch("cordate_executors.pi._loads_runtime", return_value=True)):
                with patch("cordate_executors.pi._run_install", side_effect=subprocess.TimeoutExpired("npm", 180)):
                    with self.assertRaises(ResearchError):
                        ensure_runtime()
                self.assertEqual("retain", original.read_text())
                with patch("cordate_executors.pi._run_install", side_effect=download) as npm:
                    self.assertEqual(directory, ensure_runtime())
                    self.assertEqual(directory, ensure_runtime())
                    self.assertEqual(1, npm.call_count)
            self.assertTrue(installed(directory))
            previous, = Path(temp).rglob("previous-data")
            self.assertNotEqual(original, previous)
            self.assertEqual("retain", previous.read_text())

    def test_failed_switch_restores_original_and_retries_verified_download_without_npm(self):
        from cordate_executors.pi import ensure_runtime, installed
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "runtime"
            directory.mkdir()
            (directory/"incomplete").write_text("kept")
            ready = directory.with_name(".runtime.ready")
            installed_fixture(ready)
            rename = Path.rename
            def interrupted(path, destination):
                if path == ready and destination == directory:
                    raise OSError("interrupted directory switch")
                return rename(path, destination)
            with (patch("cordate_executors.pi.runtime_directory", return_value=directory),
                  patch("cordate_executors.pi.shutil.which", side_effect=lambda name:"node" if name=="node" else None),
                  patch("cordate_executors.pi._loads_runtime",return_value=True),
                  patch("cordate_executors.pi._run_install") as npm):
                with patch.object(Path,"rename",interrupted), self.assertRaises(ResearchError) as failure:
                    ensure_runtime()
                self.assertEqual("pi_install_failed", failure.exception.code)
                self.assertEqual("kept", (directory/"incomplete").read_text())
                self.assertTrue(installed(ready))
                self.assertEqual(directory, ensure_runtime())
                npm.assert_not_called()
            self.assertTrue(installed(directory))
            self.assertFalse(ready.exists())

    def test_explicit_check_repairs_unloadable_sdk_even_when_versions_and_entry_files_exist(self):
        from cordate_executors.pi import installed, ensure_runtime
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "runtime"
            installed_fixture(directory)
            self.assertTrue(installed(directory))
            def download(command, **kwargs):
                installed_fixture(Path(command[command.index("--prefix")+1]))
            with (patch("cordate_executors.pi.runtime_directory",return_value=directory),
                  patch("cordate_executors.pi.shutil.which", side_effect=lambda name:name),
                  patch("cordate_executors.pi._loads_runtime",side_effect=[False,True,True]) as checks,
                  patch("cordate_executors.pi._run_install",side_effect=download) as npm):
                self.assertEqual(directory, ensure_runtime(verify=True))
                self.assertEqual(directory, ensure_runtime(verify=True))
                self.assertEqual(1, npm.call_count)
                self.assertEqual(3, checks.call_count)

    def test_install_timeout_measures_idle_time_and_stops_a_silent_process(self):
        from cordate_executors.pi import _run_install
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            active = "import time;print('fetch 1',flush=True);time.sleep(.35);print('fetch 2',flush=True);time.sleep(.35)"
            _run_install([sys.executable, "-u", "-c", active], cwd=root, idle_timeout=.6)
            paused = "import time;from pathlib import Path;Path('started').touch();time.sleep(5);Path('finished').touch()"
            with self.assertRaises(subprocess.TimeoutExpired):
                _run_install([sys.executable,"-u","-c",paused], cwd=root, idle_timeout=.5)
            self.assertTrue((root/"started").exists())
            self.assertFalse((root/"finished").exists())

    def test_independent_setup_processes_share_one_install(self):
        child = """
import os,sys,time
from pathlib import Path
from unittest.mock import patch
from test_pi import installed_fixture
from cordate_executors.pi import ensure_runtime
root = Path(sys.argv[1])
def download(command, **kwargs):
    (root / ("install-" + str(os.getpid()))).touch()
    time.sleep(0.4)
    installed_fixture(Path(command[command.index("--prefix")+1]))
with patch("cordate_executors.pi._compatible_node",return_value="node"), patch("cordate_executors.pi.shutil.which", side_effect=lambda name:name), patch("cordate_executors.pi._run_install", side_effect=download), patch("cordate_executors.pi._loads_runtime",return_value=True):
    print("ready",flush=True)
    input()
    print(ensure_runtime(),flush=True)
"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = {**os.environ, "XDG_DATA_HOME":temp,
                   "PYTHONPATH":os.pathsep.join(str(Path(path).resolve()) for path in sys.path)}
            workers = []
            try:
                for _ in range(3):
                    workers.append(subprocess.Popen([sys.executable,"-u","-c",child,temp], env=env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
                for worker in workers:
                    self.assertEqual("ready", worker.stdout.readline().strip())
                for worker in workers:
                    worker.stdin.write("go\n")
                    worker.stdin.flush()
                installed_at = []
                for worker in workers:
                    out, err = worker.communicate(timeout=10)
                    self.assertEqual(0, worker.returncode, err)
                    installed_at.append(out.strip())
                self.assertEqual(1, len(set(installed_at)))
                self.assertEqual(1, len(list(root.glob("install-*"))))
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                    worker.communicate()


class PiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.install = self.enterContext(patch("cordate_executors.pi.ensure_runtime",return_value=self.root))
        self.enterContext(patch("cordate_executors.pi._compatible_node",return_value="node"))
        self.catalog = self.enterContext(patch("cordate_executors.pi.catalog",new_callable=AsyncMock))
        self.catalog.return_value = MODELS
        self.adapter = PiAdapter({"kind":"pi"})
        self.addAsyncCleanup(self.adapter.close)

    async def test_preflights_share_only_the_current_probe_and_preserve_other_waiters(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def directory(**kwargs):
            entered.set()
            await release.wait()
            return MODELS
        self.catalog.side_effect = directory
        jobs = [asyncio.create_task(self.adapter.preflight("fixture/test")) for _ in range(8)]
        await asyncio.wait_for(entered.wait(),2)
        jobs[0].cancel()
        with self.assertRaises(asyncio.CancelledError):
            await jobs[0]
        release.set()
        results = await asyncio.gather(*jobs[1:])
        self.assertEqual(1,self.catalog.await_count)
        self.assertEqual(1,self.install.call_count)
        for result in results:
            self.assertEqual("pi:fixture",result["model_admission"]["source"])
            self.assertEqual(["off","low"],result["reasoning_efforts"])
        self.catalog.side_effect = None
        with self.assertRaises(ResearchError) as ambiguous:
            await self.adapter.preflight("test")
        self.assertEqual("model_unavailable",ambiguous.exception.code)
        self.catalog.return_value = []
        with self.assertRaises(ResearchError) as removed:
            await self.adapter.preflight("fixture/test")
        self.assertEqual("model_unavailable",removed.exception.code)
        self.assertEqual(3,self.catalog.await_count)

    async def test_capabilities_follow_selected_model_and_effective_options(self):
        adapter = PiAdapter({"kind":"pi","options":{"reasoning_effort":"max","temperature":.2}})
        self.addAsyncCleanup(adapter.close)
        caps = await adapter.preflight("fixture/test")
        spec = {"mode":"single_round"}
        with self.assertRaises(ResearchError) as effort:
            Runtime._capability_check(caps,spec,{},{"action":"new"},[])
        self.assertEqual("unsupported_reasoning_effort",effort.exception.code)
        Runtime._capability_check(caps,{**spec,"reasoning_effort":"low"},{},{"action":"new"},[])
        with self.assertRaises(ResearchError) as temperature:
            await adapter.preflight("relay/test")
        self.assertEqual("pi_temperature_unsupported",temperature.exception.code)

    async def test_capabilities_advertise_host_environment(self):
        caps = await self.adapter.capabilities()
        self.assertTrue(caps["host_environment"])

    async def test_adapter_passes_environment_to_worker_and_keeps_wire_tool_names(self):
        child = self.root / "capture_worker.py"
        child.write_text("""import json, os, sys
from pathlib import Path
for line in sys.stdin:
    msg = json.loads(line); key = msg["id"]
    if msg.get("open"):
        continue
    data = msg.get("data")
    if isinstance(data, dict) and "model" in data:
        Path(os.environ["PI_COMMAND_FILE"]).write_text(json.dumps(data))
        print(json.dumps({"id":key,"event":{"type":"ready","session_id":"fixture.jsonl"}}),flush=True)
    elif data == {"type":"start"}:
        print(json.dumps({"id":key,"event":{"type":"message","text":"ok",
              "usage":{"input":2,"output":1,"cacheRead":0,"cacheWrite":0,"totalTokens":3}}}),flush=True)
        print(json.dumps({"id":key,"event":{"type":"end","reason":"completed"}}),flush=True)
        print(json.dumps({"id":key,"closed":0}),flush=True)
""")
        command_file = self.root / "command.json"
        spawn = asyncio.create_subprocess_exec

        async def local(*args, **options):
            options["env"] = {**options["env"], "PI_COMMAND_FILE": str(command_file)}
            return await spawn(sys.executable, "-u", str(child), **options)

        tool = {"id":"state.query","name":"state.query","description":"Read state",
                "input_schema":{"type":"object","properties":{}}}
        for execution_id, environment in (
            ("host-exec","host"), ("isolated-exec","isolated"), ("default-exec",None)
        ):
            command_file.unlink(missing_ok=True)
            adapter = PiAdapter({"kind":"pi"})
            self.addAsyncCleanup(adapter.close)
            spec = {"execution_id":execution_id,"mode":"single_round","session":{"action":"new"},
                    "prompt":"fixture","model":"fixture/test",
                    "model_admission":{"source":"pi:fixture"},"tools":[tool]}
            if environment is not None:
                spec["environment"] = environment
            context = ExecutionContext(
                None,AsyncMock(),AsyncMock(),AsyncMock(),str(self.root),
                report_model_usage=AsyncMock(),
            )
            with patch("cordate_executors.pi.asyncio.create_subprocess_exec",side_effect=local):
                result = await adapter.run(spec,context)
            self.assertEqual("completed",result["reason"])
            command = json.loads(command_file.read_text())
            self.assertEqual(environment or "isolated",command["environment"])
            self.assertEqual(["state__query"],[t["wire_name"] for t in command["tools"]])

    def test_missing_and_inconsistent_meters_do_not_assert_zero_consumption(self):
        for raw in [None,{},{"input":0,"output":0,"cacheRead":0,"cacheWrite":0,"totalTokens":0},
                    {"input":1,"output":0,"cacheRead":0,"cacheWrite":0,"totalTokens":True},
                    {"input":1,"output":3,"cacheRead":2,"cacheWrite":4,"totalTokens":6}]:
            self.assertIsNone(_message_meter(raw))
        usage = _message_meter({"input":1,"output":3,"cacheRead":2,"cacheWrite":4,"totalTokens":10})
        self.assertEqual({"input":7,"output":3,"cached":2,"written":4,"total":10},usage)

    async def test_cancelled_close_drains_install_and_never_creates_a_worker(self):
        release, entered = threading.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        def installing(**_):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(4):
                raise TimeoutError("Installation did not finish")
            return self.root
        self.install.side_effect = installing
        context = ExecutionContext(None,AsyncMock(),AsyncMock(),AsyncMock(),str(self.root))
        spec = {"execution_id":"first","mode":"single_round","session":{"action":"new"},"prompt":"fixture",
                "model":"fixture/test","model_admission":{"source":"pi:fixture"}}
        with patch("cordate_executors.pi.asyncio.create_subprocess_exec",new_callable=AsyncMock) as spawn:
            work = asyncio.create_task(self.adapter.run(spec,context))
            await asyncio.wait_for(entered.wait(),2)
            closing = asyncio.create_task(self.adapter.close())
            try:
                async with asyncio.timeout(2):
                    while not self.adapter._workers["first"].stopping:
                        await asyncio.sleep(0)
                closing.cancel()
                await asyncio.sleep(.01)
                closing.cancel()
                await asyncio.sleep(.01)
                self.assertFalse(closing.done())
            finally:
                release.set()
                result, stopped = await asyncio.gather(work,closing,return_exceptions=True)
            self.assertIsInstance(stopped,asyncio.CancelledError)
            self.assertEqual("not_started",result["reason"])
            self.assertEqual(0,result["usage"]["tokens"])
            spawn.assert_not_awaited()
        self.assertFalse(self.adapter._workers)

    async def test_cancel_after_live_text_preserves_received_public_draft_and_partial_meter(self):
        child = self.root / "stream.py"
        child.write_text(CHILD.replace("# NEXT_DELTA", 'send({"type":"text_delta","text":"next draft"})'))
        received = asyncio.Event()
        async def observe(event):
            if event.get("type") == "output" and event.get("delta"):
                self.assertEqual(("2","next draft"), (event["item"],event["text"]))
                received.set()
        meter = AsyncMock()
        context = ExecutionContext(None,observe,AsyncMock(),AsyncMock(),str(self.root),report_model_usage=meter)
        spec = {"execution_id":"live","mode":"single_round","session":{"action":"new"},"prompt":"fixture",
                "model":"fixture/test","model_admission":{"source":"pi:fixture"}}
        spawn = asyncio.create_subprocess_exec
        async def local(*args, **options):
            options["env"] = {**options["env"], "PI_TEST_CASE":"hold"}
            return await spawn(sys.executable, "-u", str(child), **options)
        with patch("cordate_executors.pi.asyncio.create_subprocess_exec",side_effect=local):
            work = asyncio.create_task(self.adapter.run(spec,context))
            try:
                await asyncio.wait_for(received.wait(), 5)
            finally:
                work.cancel()
                with self.assertRaises(ConfirmedCancellation) as stopped:
                    await work
        self.assertEqual("next draft", stopped.exception.outcome["output"])
        self.assertIsNone(stopped.exception.outcome["usage"])
        meter.assert_awaited_once()
        self.assertEqual(12, meter.await_args.args[1]["total"])

    async def test_driver_settles_setup_failure_and_reaped_cancellation(self):
        child = self.root/"worker.py"
        child.write_text(CHILD)
        config = initialize_project(self.root/"project",template="blank",model="fixture/test",executor="pi",unbounded=True)
        node = Node(config.root,auto_drive=False)
        await node.start()
        self.addAsyncCleanup(node.close)
        driver = Driver(node.config,node.runtime,node.tools)
        self.addAsyncCleanup(driver.close)
        slots = await node.runtime.reconcile(include_history=False)
        iid = slots[0]["instance_id"]
        spawn = asyncio.create_subprocess_exec
        case = "setup"
        children = []
        async def local(*args,**options):
            options["env"] = {**options["env"],"PI_TEST_CASE":case}
            proc = await spawn(sys.executable,"-u",str(child),**options)
            children.append(proc)
            return proc
        with patch("cordate_executors.pi.asyncio.create_subprocess_exec",side_effect=local):
            receipt = await driver.run_instance(iid)
            first = node.runtime.get_execution(receipt["execution_id"])
            self.assertEqual("finished",first["status"],receipt)
            self.assertTrue(first["usage_known"])
            self.assertEqual(0,first["usage"]["tokens"])
            self.assertEqual("not_started",first["finish_report"]["reason"])
            self.assertEqual("pi_session_missing",first["finish_report"]["error"]["code"])
            self.assertFalse(first.get("accounting_pending"))

            case = "hold"
            work = asyncio.create_task(driver.run_instance(iid))
            try:
                async with asyncio.timeout(5):
                    while not (driver.work_root/iid/"dispatched").exists() or not node.store.list_local("model_usage"):
                        if work.done():
                            self.fail(f"Worker ended before dispatch: {work.result()}")
                        await asyncio.sleep(.01)
                eid = node.runtime._instance(iid)["current_execution"]
            finally:
                work.cancel()
                outcome, = await asyncio.gather(work,return_exceptions=True)
            self.assertIsInstance(outcome,asyncio.CancelledError)
            self.assertEqual(1,len(children))
            self.assertIsNone(children[0].returncode)
            finished = node.runtime.get_execution(eid)
            self.assertEqual("finished",finished["status"])
            self.assertTrue(finished["ended_confirmed"])
            self.assertEqual("stopped",finished["finish_report"]["reason"])
            self.assertFalse(finished["usage_known"])
            self.assertTrue(finished["accounting_pending"])
            recorded = list(node.store.list_local("model_usage").values())
            self.assertEqual([12],[row["tokens"]["total"] for row in recorded])
            self.assertIsNone(node.runtime._instance(iid)["current_execution"])


class PiWorkerHostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = self.root / "runtime"
        fake_worker_runtime(self.runtime)
        self.node = shutil.which("node")
        if not self.node:
            self.skipTest("Node.js is required to execute pi_worker.mjs")

    def worker_spec(self, **updates):
        value = {
            "model":"fixture/fake",
            "mode":"single_round",
            "session":{"action":"new"},
            "prompt":"fixture",
            "source":"pi:fixture",
            "system_prompt":"",
            "tools":[{
                "id":"state.query","name":"state.query","description":"Read state",
                "input_schema":{"type":"object","properties":{}},
                "wire_name":"state__query",
            }],
        }
        value.update(updates)
        return value

    async def write(self, process, message):
        process.stdin.write((json.dumps(message) + "\n").encode())
        await process.stdin.drain()

    async def read(self, process):
        line = await asyncio.wait_for(process.stdout.readline(), 10)
        if not line:
            diagnostic = ""
            if process.stderr is not None:
                try:
                    diagnostic = (await asyncio.wait_for(process.stderr.read(), 2)).decode(
                        errors="replace"
                    )
                except asyncio.TimeoutError:
                    pass
            self.fail("Pi worker exited before replying: " + diagnostic)
        return json.loads(line)

    async def exchange(self, spec, *, extra=(), drop=()):
        capture = self.root / f"capture-{time.monotonic_ns()}.json"
        env = {
            key: os.environ[key]
            for key in ("PATH", "HOME", "TMPDIR", "SystemRoot", "WINDIR")
            if key in os.environ
        }
        env.update(
            PI_FAKE_CAPTURE=str(capture),
            PI_FAKE_EXTRA_TOOLS=json.dumps(list(extra)),
            PI_FAKE_DROP_TOOLS=json.dumps(list(drop)),
        )
        process = await asyncio.create_subprocess_exec(
            self.node,
            str(WORKER),
            str(self.runtime),
            "host",
            cwd=str(self.root),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=8 * 1024 * 1024,
        )
        try:
            await self.write(process, {"id":"exec","open":True,"cwd":str(self.root)})
            await self.write(process, {"id":"exec","data":spec})
            events, error, closed = [], None, None
            while True:
                message = await self.read(process)
                if "event" in message:
                    events.append(message["event"])
                    if message["event"].get("type") == "ready":
                        break
                    if message["event"].get("type") == "error":
                        error = message["event"]
                        break
                elif "closed" in message:
                    closed = message["closed"]
                    break
            if error is None:
                await self.write(process, {"id":"exec","data":{"type":"start"}})
            while closed is None:
                message = await self.read(process)
                if "event" in message:
                    events.append(message["event"])
                elif "closed" in message:
                    closed = message["closed"]
            captured = json.loads(capture.read_text()) if capture.exists() else None
            return events, closed, captured, error
        finally:
            if process.stdin is not None and not process.stdin.is_closing():
                process.stdin.close()
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()

    async def test_host_worker_enables_native_tools_with_research_and_goal(self):
        events, closed, captured, error = await self.exchange(
            self.worker_spec(environment="host")
        )
        self.assertIsNone(error)
        self.assertEqual(0, closed)
        self.assertIn("ready", [event["type"] for event in events])
        self.assertEqual(
            {"state__query", "read", "bash", "edit", "write", "grep", "find", "ls"},
            set(captured["tools"]),
        )
        events, closed, captured, error = await self.exchange(
            self.worker_spec(environment="host", mode="goal")
        )
        self.assertIsNone(error)
        self.assertEqual(0, closed)
        self.assertIn("ready", [event["type"] for event in events])
        self.assertEqual(
            {
                "state__query", "update_goal",
                "read", "bash", "edit", "write", "grep", "find", "ls",
            },
            set(captured["tools"]),
        )

    async def test_host_worker_allows_extra_native_but_requires_cordate_and_goal_tools(self):
        events, closed, captured, error = await self.exchange(
            self.worker_spec(environment="host"), extra=["powershell"]
        )
        self.assertIsNone(error)
        self.assertEqual(0, closed)
        self.assertIn("ready", [event["type"] for event in events])

        for drop, mode in (("state__query", "single_round"), ("update_goal", "goal")):
            with self.subTest(drop=drop):
                events, closed, captured, error = await self.exchange(
                    self.worker_spec(environment="host", mode=mode), drop=[drop]
                )
                self.assertEqual("pi_session_configuration", error["code"])
                self.assertEqual(1, closed)
                self.assertNotIn("ready", [event["type"] for event in events])

    async def test_isolated_worker_stays_strict_and_missing_environment_defaults_isolated(self):
        for fields in ({"environment":"isolated"}, {}):
            with self.subTest(fields=fields):
                events, closed, captured, error = await self.exchange(
                    self.worker_spec(**fields)
                )
                self.assertIsNone(error)
                self.assertEqual(0, closed)
                self.assertEqual(["state__query"], captured["tools"])

                events, closed, captured, error = await self.exchange(
                    self.worker_spec(**fields), extra=["bash"]
                )
                self.assertEqual("pi_session_configuration", error["code"])
                self.assertEqual(1, closed)
                self.assertNotIn("ready", [event["type"] for event in events])
