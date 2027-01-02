import asyncio
import base64
from contextlib import asynccontextmanager, closing, contextmanager
import hashlib
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from cordate import progress
from cordate.app import Node
from cordate.config.sources import local_directory
from cordate.errors import ResearchError
from cordate.scaffold import initialize_project
from cordate.spaces import load_spaces
from cordate.state import SQLiteStore
from cordate.web.spaces import ProjectSpaces
from test_state import make_config

CAPS={"available":True,"tools":True,"context_isolation":True,"separate_system_prompt":True,"usage_tokens":True,"usage_time":True,
      "model_admission":{"model":"fixture","source":"test-backend","selection":"pinned_backend"}}


class ProgressTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def spaces_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "topic"
            initialize_project(root, template="blank", model="fixture")
            async with Node(root, auto_drive=False) as source:
                spaces = ProjectSpaces(source)
                try:
                    target = await spaces.get(await spaces.add("aletheia", "fixture", "codex", None))
                    yield root, source, spaces, target
                finally:
                    await spaces.close()

    async def test_cancelled_capture_drains_the_wal_reader_and_preserves_the_previous_version(self):
        async with self.spaces_fixture() as (root, source, spaces, target):
            request = {"source":spaces.key_for(source)}
            old = (await spaces.initial_input(target, request))["input"]["id"]
            ref = source.state.import_content(b"progress evidence\n" * 4096, principal=source.operator())
            await source.state.call("state.append", {"material":"notes", "entry":{
                "domain":{"body":"Source with attachment"}, "content_ref":ref,
            }}, source.operator())
            entered, release, finished = Event(), Event(), Event()
            copyfile, capture = progress.shutil.copyfile, progress.capture

            def hold(original, staged):
                copyfile(original, staged)
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("fixture did not release its attachment copy")

            def observe(*args, **kwargs):
                try:
                    return capture(*args, **kwargs)
                finally:
                    finished.set()

            with patch.object(progress.shutil, "copyfile", side_effect=hold), patch.object(
                progress, "capture", side_effect=observe
            ), closing(sqlite3.connect(source.store.path, timeout=0)) as maintenance:
                work = asyncio.create_task(spaces.initial_input(target, request))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    newer = await source.state.call("state.append", {"material":"notes", "entry":{
                        "domain":{"body":"Committed during capture"},
                    }}, source.operator())
                    self.assertEqual("committed", newer["status"])
                    for _ in range(2):
                        work.cancel()
                        await asyncio.sleep(0)
                        self.assertFalse(work.done())
                        self.assertTrue(spaces.lock.locked())
                    self.assertEqual(1, maintenance.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
                finally:
                    release.set()
                    outcome, = await asyncio.gather(work, return_exceptions=True)
                    self.assertTrue(await asyncio.to_thread(finished.wait, 2))
                self.assertIsInstance(outcome, asyncio.CancelledError)
                self.assertEqual(0, maintenance.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
            self.assertEqual([old], [item["id"] for item in progress.versions(root)["items"]])
            profile = spaces.catalog()["profiles"][spaces.key_for(target)]
            self.assertEqual(old, profile["progress_input"])
            self.assertEqual([], list((progress.directory(root) / "attachments").iterdir()))
            newer_id, = newer["result"]["record_ids"]
            self.assertIsNotNone(source.store.get_record("notes", newer_id))

    async def test_cancelled_request_closes_snapshot_even_before_capture_starts(self):
        async with self.spaces_fixture() as (root, source, spaces, target):
            entered, release = asyncio.Event(), asyncio.Event()
            to_thread, source_view = asyncio.to_thread, progress.source_view
            opened = []

            async def queued(operation, *args, **kwargs):
                if operation is progress.capture:
                    entered.set()
                    await release.wait()
                return await to_thread(operation, *args, **kwargs)

            def remember(store):
                view = source_view(store)
                opened.append(view)
                return view

            with patch("cordate.web.spaces.asyncio.to_thread", new=queued), patch.object(
                progress, "source_view", side_effect=remember
            ):
                work = asyncio.create_task(spaces.initial_input(target, {"source":spaces.key_for(source)}))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    work.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(work.done())
                    self.assertTrue(spaces.lock.locked())
                finally:
                    release.set()
                    outcome, = await asyncio.gather(work, return_exceptions=True)
            self.assertIsInstance(outcome, asyncio.CancelledError)
            view, = opened
            with self.assertRaises(sqlite3.ProgrammingError):
                view.execute("SELECT 1")
            self.assertEqual([], progress.versions(root)["items"])

    async def test_cancellation_at_commit_boundaries_keeps_only_complete_progress_versions(self):
        for phase in ("before_commit", "committing", "manifest"):
            with self.subTest(phase=phase):
                async with self.spaces_fixture() as (root, source, spaces, target):
                    await source.state.call("state.append", {"material":"notes", "entry":{
                        "domain":{"body":"Pinned notes"},
                    }}, source.operator())
                    folder = progress.directory(root)
                    database = folder / "progress.sqlite3"
                    entered, release, finished = Event(), Event(), Event()
                    connect, atomic_write, capture = sqlite3.connect, progress.atomic_write, progress.capture

                    def pause():
                        entered.set()
                        if not release.wait(3):
                            raise TimeoutError("fixture did not release the commit boundary")

                    class Destination(sqlite3.Connection):
                        def execute(self, sql, *args, **kwargs):
                            result = super().execute(sql, *args, **kwargs)
                            if phase == "before_commit" and sql.startswith("INSERT OR IGNORE INTO versions"):
                                pause()
                            return result

                        def commit(self):
                            if phase == "committing":
                                pause()
                            return super().commit()

                    def opened(path, *args, **kwargs):
                        if path == database:
                            kwargs["factory"] = Destination
                        return connect(path, *args, **kwargs)

                    def publish(path, data, *args, **kwargs):
                        if phase == "manifest" and path.name == "manifest.md":
                            pause()
                        return atomic_write(path, data, *args, **kwargs)

                    def observe(*args, **kwargs):
                        try:
                            return capture(*args, **kwargs)
                        finally:
                            finished.set()

                    with patch.object(progress.sqlite3, "connect", side_effect=opened), patch.object(
                        progress, "atomic_write", side_effect=publish
                    ), patch.object(progress, "capture", side_effect=observe):
                        work = asyncio.create_task(spaces.initial_input(target, {"source":spaces.key_for(source)}))
                        try:
                            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                            work.cancel()
                            await asyncio.sleep(0)
                            self.assertFalse(work.done())
                            self.assertTrue(spaces.lock.locked())
                            if phase == "manifest":
                                with closing(sqlite3.connect(source.store.path, timeout=0)) as maintenance:
                                    self.assertEqual(0, maintenance.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
                        finally:
                            release.set()
                            outcome, = await asyncio.gather(work, return_exceptions=True)
                            self.assertTrue(await asyncio.to_thread(finished.wait, 2))
                    self.assertIsInstance(outcome, asyncio.CancelledError)
                    profile = spaces.catalog()["profiles"][spaces.key_for(target)]
                    self.assertNotIn("progress_input", profile)
                    versions = progress.versions(root)["items"]
                    if phase == "before_commit":
                        self.assertEqual([], versions)
                        self.assertEqual([], list(folder.glob("*/manifest.json")))
                    else:
                        version, = versions
                        output = folder / version["id"]
                        self.assertTrue((output / "manifest.md").is_file())
                        self.assertTrue((output / "manifest.json").is_file())
                        self.assertEqual(1, progress.manifest_for(root, version["id"])["records"])

    @contextmanager
    def archive_fixture(self):
        with tempfile.TemporaryDirectory() as tmp, closing(SQLiteStore(Path(tmp) / "source.sqlite")) as store:
            root = Path(tmp).resolve()
            config = make_config(root)
            data = b"captured attachment\n" * 2048
            sha = hashlib.sha256(data).hexdigest()
            source = store.ensure_content_dir() / sha
            source.write_bytes(data)
            target = progress.directory(root) / "attachments" / sha
            store.put_record("discussion", "shared", {
                "id":"r", "record_type":"entry", "record_state":"active",
                "domain":{"contribution":"see attachment"},
                "content_ref":{"sha256":sha, "size":len(data)},
            })

            def capture():
                return progress.capture(root, "source", "Source", config, store,
                                        progress.source_view(store), "fixture")["id"]

            def read(version):
                result = progress.read(root, version, {"action":"attachment", "material":"discussion", "id":"r"})
                return base64.b64decode(result["base64"])

            yield source, target, data, capture, read

    def test_captured_progress_has_one_independent_file_per_digest(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), self.archive_fixture() as (source, target, data, capture, read):
                if legacy:
                    target.parent.mkdir(parents=True)
                    target.hardlink_to(source)
                version = capture()
                self.assertFalse(target.samefile(source))
                inode = target.stat().st_ino
                with patch.object(progress.shutil, "copyfile", side_effect=AssertionError("copied an existing archive")):
                    self.assertEqual(version, capture())
                self.assertEqual(inode, target.stat().st_ino)
                self.assertEqual([target], list(target.parent.iterdir()))
                source.write_bytes(b"x" * len(data))
                self.assertEqual(data[:progress.CHUNK], read(version))

    def test_failed_or_racing_detachment_preserves_valid_archive(self):
        for failure in ("verification", "incomplete_copy", "concurrent_replacement"):
            with self.subTest(failure=failure), self.archive_fixture() as (source, target, data, capture, _):
                target.parent.mkdir(parents=True)
                target.hardlink_to(source)
                inode = target.stat().st_ino
                copyfile = progress.shutil.copyfile

                def stage_bytes(original, staged):
                    nonlocal inode
                    if failure == "incomplete_copy":
                        staged.write_bytes(data[:32])
                    else:
                        copyfile(original, staged)
                        replacement = target.with_name("replacement")
                        replacement.write_bytes(data)
                        replacement.replace(target)
                        inode = target.stat().st_ino

                fault = (patch.object(progress, "_verified_file", side_effect=ValueError("file version changed"))
                         if failure == "verification" else patch.object(progress.shutil, "copyfile", side_effect=stage_bytes))
                with fault, self.assertRaises(ResearchError) as caught:
                    capture()
                self.assertEqual("invalid_content", caught.exception.code)
                self.assertEqual(data, target.read_bytes())
                self.assertEqual(inode, target.stat().st_ino)
                self.assertEqual([target], list(target.parent.iterdir()))

    def test_attachment_read_and_recapture_verify_the_pinned_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            store=SQLiteStore(root/"source.sqlite")
            try:
                config=make_config(root)
                data=b"first page\n"*2000
                sha=hashlib.sha256(data).hexdigest()
                ref={"sha256":sha,"size":len(data)}
                (store.ensure_content_dir()/sha).write_bytes(data)
                store.put_record("discussion","shared",{"id":"r","record_type":"entry","record_state":"active",
                                 "domain":{"contribution":"see attachment"},"content_ref":ref})
                def capture():
                    return progress.capture(root,"source","Source",config,store,progress.source_view(store),"t")["id"]
                version=capture()
                args={"action":"attachment","material":"discussion","id":"r"}
                self.assertEqual(data[:progress.CHUNK],base64.b64decode(progress.read(root,version,args)["base64"]))
                pinned=progress.directory(root)/"attachments"/sha
                for bad in (b"x"*len(data), data[:10]):
                    replacement=root/"replacement"
                    replacement.write_bytes(bad)
                    replacement.replace(pinned)
                    with self.assertRaises(ResearchError):
                        progress.read(root,version,{**args,"offset":10})
                    self.assertEqual(version,capture())
                    self.assertEqual(data,pinned.read_bytes())
                bad = bytes(len(data))
                (store.content_dir/sha).write_bytes(bad)
                pinned.write_bytes(bad)
                with self.assertRaises(ResearchError) as unavailable:
                    capture()
                self.assertEqual("invalid_content", unavailable.exception.code)
                self.assertEqual(bad, pinned.read_bytes())
            finally:
                store.close()
    async def test_full_state_as_versioned_initial_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()/"topic"
            initialize_project(root,template="danus",model="fixture",project_name="共享题面",problem="ORIGINAL TOPIC",execution_source="host")
            definitions=local_directory(root)/"states"
            (definitions/"debate.yaml").write_text("kind: message_board\nname: 讨论\ndomain_fields: {note: {type: string, description: 讨论正文}}\n")
            async with Node(root,auto_drive=False) as source:
                spaces=ProjectSpaces(source)
                try:
                    sk=spaces.key_for(source)
                    def record(mat,rid,typ,domain,owner="shared",**other):
                        source.store.put_record(mat,owner,dict(id=rid,record_type=typ,record_state="active",domain=domain,**other))
                    record("facts","a","node",{"statement":"pinned claim","proof":"old proof"},status="verified")
                    record("facts","b","node",{"predecessors":[{"material":"facts","id":"a"}]})
                    record("facts","edge","edge",{},relation={"from":{"material":"facts","id":"a"},"to":{"material":"facts","id":"b"},"type":"depends"})
                    record("facts","private","node",{"statement":"secret"},owner="example-instance")
                    source.store.put_record("facts","shared",dict(id="withdrawn",record_type="node",record_state="void",domain={}))
                    record("debate","m","message",{"note":"open objection"},reply_to={"material":"debate","id":"parent"})
                    target=await spaces.get(await spaces.add("aletheia","fixture","codex",None))
                    data=await spaces.initial_input(target,{"source":sk,"activate":True})
                    version=data["input"]["id"]
                    self.assertEqual(data["input"],(await spaces.initial_input(target,{"source":sk}))["input"])
                    index=progress.manifest_for(root,version)
                    # Danus migrated to 7 native materials without a goal record.
                    self.assertEqual(5,index["records"])
                    by={m["material"]:m for m in index["materials"]}
                    self.assertNotIn("goal",by)
                    self.assertEqual(
                        {"tasks","facts","global_memory","glossary",
                         "project_status","sources","user_messages","debate"},
                        set(by),
                    )
                    for material in ("tasks","global_memory","glossary",
                                     "project_status","sources","user_messages"):
                        self.assertEqual(0,by[material]["records"],material)
                    self.assertEqual(0,by["sources"]["records"])
                    shown=progress.read(root,version,{"action":"inventory","limit":50},for_web=True)
                    self.assertIn("debate",{m["material"] for m in shown["materials"]})
                    self.assertIn("tasks",{m["material"] for m in shown["materials"]})
                    self.assertNotIn("sources",{m["material"] for m in shown["materials"]})
                    with self.assertRaises(ResearchError):
                        progress.read(root,version,{"action":"schema","material":"sources"},for_web=True)
                    order=list(source.config.states["facts"]["domain_fields"])
                    self.assertEqual(order,by["facts"]["field_order"])
                    fact=progress.read(root,version,{"action":"get","material":"facts","id":"a"})
                    self.assertEqual(["statement","proof"],list(fact["record"]["domain"]))
                    self.assertEqual(order,fact["field_order"])
                    self.assertEqual(1,by["facts"]["void"])
                    self.assertEqual(1,by["facts"]["types"]["edge"])
                    self.assertEqual("incoming",by["facts"]["graph_links"]["predecessors"])
                    self.assertIn("讨论正文",(progress.directory(root)/version/"manifest.md").read_text())
                    self.assertEqual("parent",progress.read(root,version,{"action":"get","material":"debate","id":"m"})["record"]["reply_to"]["id"])
                    r=progress.read(root,version,{"action":"query","material":"facts","limit":1})
                    self.assertNotEqual(r["items"],progress.read(root,version,{"action":"query","material":"facts","limit":1,"after":r["after"]})["items"])
                    role=next(i for i in target.runtime.list_instances() if i["role_id"]=="coordinator")
                    spec=await target.runtime.prepare_execution(role["instance_id"],capabilities=CAPS)
                    self.assertIn("ORIGINAL TOPIC",spec["prompt"])
                    self.assertIn(version,spec["prompt"]);self.assertNotIn("old proof",spec["prompt"])
                    self.assertIn(progress.READER,{t["id"] for t in spec["tools"]})
                    eid=spec["execution_id"]
                    self.assertTrue((await target.runtime.report_execution(eid,{"kind":"starting","report_seq":0}))["launch_allowed"])
                    await target.runtime.report_execution(eid,{"kind":"started","report_seq":1,"handle":"test"})
                    record("facts","a","node",{"proof":"new revision"},status="needs_review")
                    new=(await spaces.initial_input(target,{"source":sk}))["input"]["id"]
                    self.assertNotEqual(version,new)
                    result=await target.invoke_execution_tool(eid,progress.READER,{"action":"get","material":"facts","id":"a"},"read-1")
                    self.assertEqual("old proof",result["result"]["record"]["domain"]["proof"],result)
                    self.assertEqual([],target.store.list_records("facts"))
                    forbidden=await target.invoke_execution_tool(eid,progress.READER,{"action":"get","material":"facts","id":"private"},"read-2")
                    self.assertEqual("failed",forbidden["status"])
                    fewer=progress.read(root,new,{"action":"query","material":"facts","status":"needs_review"})
                    self.assertEqual(["a"],[r["id"] for r in fewer["items"]])
                    await target.runtime.report_execution(eid,{"kind":"finished","report_seq":2,"reason":"completed",
                        "ended_confirmed":True,"usage":{"tokens":10,"execution_seconds":1}})
                    # A verifier bound to a native candidate must not inherit the full project snapshot.
                    async def append(material, domain):
                        result=await target.state.call("append",{"material":material,"entry":{"domain":domain}},target.operator())
                        return {"material":material,"id":result["result"]["record_ids"][0]}
                    problem=await append("problems",{"statement":"p","max_attempts":1})
                    generated=await target.state.call("state.task_create",{
                        "material":"tasks","kind":"generate",
                        "input":{"stage":"generate","statement":"p","attempt":1,"problem_ref":problem},
                    },target.operator())
                    work={"material":"tasks","id":generated["result"]["record_ids"][0]}
                    candidate=await append("candidates",{"work_ref":work,"statement":"p","solution":"proof"})
                    verifying=await target.state.call("state.task_create",{
                        "material":"tasks","kind":"verify",
                        "input":{"candidate_ref":candidate,"problem_ref":problem,
                                 "statement":"p","solution":"proof"},
                    },target.operator())
                    self.assertEqual("committed",verifying["status"],verifying)
                    verify_task={"material":"tasks","id":verifying["result"]["record_ids"][0]}
                    await target.runtime.reconcile()
                    worker=next(i for i in target.runtime.list_instances() if i.get("role_id")=="verifier"
                                and i.get("task_ref")==verify_task)
                    isolated=await target.runtime.prepare_execution(worker["instance_id"],capabilities=CAPS)
                    self.assertNotIn("progress_input",isolated)
                    self.assertNotIn(progress.READER,{t["id"] for t in isolated["tools"]})
                    source.store.put_shared("node_policy:"+source.config.node_id, {
                        "roles":["researcher"], "materials":{"debate":{"read":True,"write":False}}})
                    with self.assertRaises(ResearchError):
                        progress.read(root,version,{"action":"get","material":"facts","id":"a"})
                    limited=(await spaces.initial_input(target,{"source":sk}))["input"]["id"]
                    self.assertEqual(["debate"],[m["material"] for m in progress.manifest_for(root,limited)["materials"]])
                    await spaces.initial_input(target,{"source":None})
                    self.assertNotIn("progress_input",load_spaces(root)["profiles"][spaces.key_for(target)])
                finally:
                    await spaces.close()

    async def test_pharos_progress_snapshot_has_tasks_without_goal_material(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "topic"
            initialize_project(root, template="pharos", model="fixture")
            async with Node(root, auto_drive=False) as source:
                spaces = ProjectSpaces(source)
                try:
                    target = await spaces.get(
                        await spaces.add("aletheia", "fixture", "codex", None)
                    )
                    data = await spaces.initial_input(
                        target, {"source": spaces.key_for(source)}
                    )
                    index = progress.manifest_for(root, data["input"]["id"])
                    by = {m["material"]: m for m in index["materials"]}
                    self.assertNotIn("goal", by)
                    self.assertIn("tasks", by)
                    for material in (
                        "facts", "glossary", "route_board", "checkpoints",
                        "expert_guidance", "computations", "worker_reports",
                        "sources", "project_status", "user_messages",
                    ):
                        self.assertIn(material, by)
                    self.assertNotIn(
                        "goal", source.config.project["completion"]
                    )
                    self.assertEqual({}, source.config.triggers)
                    self.assertNotIn("proposal", source.config.states["facts"])
                finally:
                    await spaces.close()
