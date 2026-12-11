"""Installing a confirmed publication should leave the member responsive until adoption."""
import asyncio
import base64
from contextlib import asynccontextmanager, contextmanager
import json
import os
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import yaml
import test_attachment_config_races as assembled
from test_publication_stage_io import WorkGate
from cordate.app import Node
from cordate.config import load_project
from cordate.config import sources
from cordate.config.publication import _write_files
from cordate.config.sources import local_directory
from cordate.errors import ResearchError
from cordate.network.node import CHUNK
from cordate.network.security import create_publication, open_publication, unb64, verify
from cordate.util import digest


class PublicationInstallIOTests(unittest.IsolatedAsyncioTestCase):
    nodes = assembled.AttachmentConfigRaceTests.nodes

    def limit_document(self, node, limit):
        doc = node.config.source_document("agents.yaml")
        doc["project"].setdefault("limits",{})["token_limit"] = limit
        return yaml.safe_dump(doc,allow_unicode=True)

    async def publish(self, a, limit, *, topic=None):
        changes = {"agents.yaml":self.limit_document(a,limit)}
        if topic is not None:
            document = a.config.source_document("project.yaml")
            document["problem"] = topic
            changes["project.yaml"] = yaml.safe_dump(document,allow_unicode=True)
        return await a.publish_config(changes,a.config.version)

    def pause_file(self, node, phase):
        gate, left = WorkGate(), threading.Event()
        if phase == "topic_fsync":
            prepared = node.private/"incoming-project.yaml"
            target_paths = (node.root/"project.yaml",prepared)
            current = threading.local()
            atomic, sync = sources.atomic_write, os.fsync
            def track_topic(path,contents,**kwargs):
                previous = getattr(current,"topic",False)
                current.topic = path in target_paths and node.network._activation_pending
                try:
                    return atomic(path,contents,**kwargs)
                finally:
                    current.topic = previous
            def slow_sync(fd):
                if not node.network._activation_pending or gate.threads:
                    return sync(fd)
                try:
                    writing_prepared_topic = os.path.samestat(os.fstat(fd),prepared.stat())
                except FileNotFoundError:
                    writing_prepared_topic = False
                # Older versions fsync a randomly named file before atomic_write renames it.
                if writing_prepared_topic or getattr(current,"topic",False):
                    try:
                        gate.hold()
                        return sync(fd)
                    finally:
                        left.set()
                return sync(fd)
            @contextmanager
            def intercept():
                with patch.object(sources,"atomic_write",track_topic), patch.object(os,"fsync",slow_sync):
                    yield
            return intercept(),gate,left
        if phase == "incoming_write":
            method = "write_bytes"
            target = node.private/"incoming-config"/"agents.yaml"
        else:
            method = "read_bytes"
            target = local_directory(node.root)/"agents.yaml"
        disk_call = getattr(Path,method)
        def observe(path,*args,**kwargs):
            result = disk_call(path,*args,**kwargs)
            if (path == target and node.network._activation_pending and not gate.threads and
                    (phase == "incoming_write" or (node.private/"previous-config").is_dir())):
                try:
                    gate.hold()
                finally:
                    left.set()
            return result
        return patch.object(Path,method,observe),gate,left

    async def test_signed_status_during_install_and_an_editor_waiting_for_the_new_version(self):
        for phase in ("incoming_write","topic_fsync","workspace_read"):
            with self.subTest(phase=phase):
                async with self.nodes() as (a,b):
                    old = b.config.version
                    disk, gate, left = self.pause_file(b,phase)
                    status_at_receiver, edit_submitted = asyncio.Event(), asyncio.Event()
                    dispatch = b.network._dispatch
                    original_save = b._local_config_save
                    editing = None
                    async def independent_rpc(sender,public,method,payload):
                        if method=="status" and payload.get("challenge")=="during-install":
                            status_at_receiver.set()
                            await gate.entered.wait()
                        return await dispatch(sender,public,method,payload)
                    async def get_status():
                        result = await a.network.rpc("b","status",{"probe":True,"challenge":"during-install"})
                        return result,not left.is_set()
                    @asynccontextmanager
                    async def at_save_boundary():
                        if asyncio.current_task() is editing:
                            edit_submitted.set()
                        async with original_save():
                            yield
                    with disk, patch.object(b.network,"_dispatch",independent_rpc), patch.object(b,"_local_config_save",at_save_boundary):
                        observing = asyncio.create_task(get_status())
                        await asyncio.wait_for(status_at_receiver.wait(),2)
                        topic = "Revised problem with the new 5911 limit." if phase == "topic_fsync" else None
                        publishing = asyncio.create_task(self.publish(a,5911,topic=topic))
                        try:
                            reply, during_io = await asyncio.wait_for(observing,4)
                            self.assertTrue(during_io,"The status request finished only after the disk wait ended")
                            self.assertEqual("during-install",reply["challenge"])
                            self.assertIs(reply.get("config_activating"),True)
                            self.assertFalse(b.state.ready)
                            confirmed = b.store.get_shared("config_publication")
                            self.assertEqual(a.store.get_shared("config_publication"),confirmed)
                            self.assertNotEqual(b.config.common_version,confirmed["common_version"])
                            editing = asyncio.create_task(b.edit_config({"prompts/researcher.md":"Edit based on the old version.\n"},old))
                            await asyncio.wait_for(edit_submitted.wait(),2)
                            self.assertFalse(editing.done())
                            self.assertFalse(b.network.local_config_editing)
                        finally:
                            gate.release.set()
                            result = await asyncio.wait_for(publishing,6)
                            if editing is not None:
                                edit_result, = await asyncio.wait_for(asyncio.gather(editing,return_exceptions=True),3)
                    self.assertEqual("committed",result["status"],result)
                    self.assertIsInstance(edit_result,ResearchError)
                    self.assertEqual("version_conflict",edit_result.code)
                    self.assertEqual(result,b.store.operation_receipt(result["operation_id"]))
                    self.assertTrue(await b.network.probe())
                    prompt = "Edit saved against the newly adopted publication.\n"
                    accepted = await b.edit_config({"prompts/researcher.md":prompt},b.config.version)
                    for config in (b.config,b.state.config,b.runtime.config,load_project(b.root)):
                        self.assertEqual(accepted["version"],config.version)
                        self.assertEqual(5911,config.project["limits"]["token_limit"])
                        if topic is not None:
                            self.assertEqual(topic,config.source_document("project.yaml")["problem"])
                        self.assertEqual(prompt,config.read_text("prompts/researcher.md"))

    async def stage_unconfirmed(self, a, b):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            files = {**a.config._files,"agents.yaml":self.limit_document(a,7777).encode()}
            _write_files(root,files)
            candidate = load_project(root)
            key = unb64(a.store.get_local("publication","encryption_key"))
            bundle,_ = create_publication(candidate._files,a.config.project_id,candidate.common_version,a.network.key,key)
        fields = ("sha256","md5","publisher","common_version")
        metadata = {key:bundle["body"][key] for key in fields}
        staged = await a.network.rpc("b","stage_config",{"metadata":metadata,"transfer":a.network._publications.write(bundle)})
        self.assertTrue(staged["staged"])
        self.assertIsNotNone(b.store.get_local("staged_publications",metadata["sha256"]))
        self.assertNotEqual(metadata,b.store.get_shared("config_publication"))
        return metadata

    async def test_close_drains_install_io_and_reopen_uses_the_confirmed_publication(self):
        for phase in ("incoming_write","topic_fsync","workspace_read"):
            with self.subTest(phase=phase):
                async with self.nodes() as (a,b):
                    unconfirmed = await self.stage_unconfirmed(a,b)
                    disk, gate, left = self.pause_file(b,phase)
                    waiting, called = asyncio.Event(), asyncio.Event()
                    evidence = {}
                    async def close_during_install():
                        waiting.set()
                        await gate.entered.wait()
                        evidence["while_held"] = not left.is_set()
                        evidence["publication"] = b.store.get_shared("config_publication")
                        called.set()
                        await b.close()
                    with disk:
                        closing = asyncio.create_task(close_during_install())
                        await asyncio.wait_for(waiting.wait(),2)
                        topic = "Confirmed revised problem at node restart." if phase == "topic_fsync" else None
                        publishing = asyncio.create_task(self.publish(a,6822,topic=topic))
                        try:
                            await asyncio.wait_for(called.wait(),4)
                            self.assertTrue(evidence["while_held"],"The close caller could not run during disk I/O")
                            metadata = evidence["publication"]
                            self.assertEqual(a.store.get_shared("config_publication"),metadata)
                            self.assertNotEqual(unconfirmed["common_version"],metadata["common_version"])
                            operation = a.store.get_local("publication_jobs",metadata["common_version"])["operation_id"]
                            official = a.store.operation_receipt(operation)
                            self.assertEqual("committed",official["status"])
                            async with asyncio.timeout(3):
                                while not b.network._closed:
                                    await asyncio.sleep(.005)
                            self.assertFalse(closing.done())
                            self.assertIsNotNone(b.network._lock_fd)
                            self.assertIsNotNone(b._lock)
                        finally:
                            gate.release.set()
                            if not called.is_set():
                                closing.cancel()
                            close_result, = await asyncio.wait_for(asyncio.gather(closing,return_exceptions=True),5)
                            await asyncio.wait_for(asyncio.gather(publishing,return_exceptions=True),6)
                    self.assertIsNone(close_result)
                    self.assertIsNone(b.network._lock_fd)
                    reopened = Node(b.root,auto_drive=False)
                    try:
                        await asyncio.wait_for(reopened.start(),8)
                        self.assertTrue(await reopened.network.probe())
                        self.assertEqual(metadata,reopened.store.get_shared("config_publication"))
                        self.assertEqual(official,reopened.store.operation_receipt(operation))
                        self.assertIsNotNone(reopened.store.get_local("staged_publications",unconfirmed["sha256"]))
                        self.assertEqual(metadata["sha256"],reopened.store.get_local("publication","active_digest"))
                        self.assertEqual(metadata["sha256"],reopened.network._activated_sha)
                        for config in (reopened.config,reopened.runtime.config,reopened.state.config,load_project(reopened.root)):
                            self.assertEqual(metadata["common_version"],config.common_version)
                            self.assertEqual(6822,config.project["limits"]["token_limit"])
                            if topic is not None:
                                self.assertEqual(topic,config.source_document("project.yaml")["problem"])
                        self.assertFalse((reopened.private/"previous-config").exists())
                        self.assertFalse((reopened.private/"incoming-config").exists())
                        self.assertFalse((reopened.private/"incoming-project.yaml").exists())
                    finally:
                        await reopened.close()

    async def test_current_config_serves_the_exact_signed_bundle_while_arbiter_activation_waits(self):
        async with self.nodes() as (a,b):
            # Keep the signed transfer larger than two chunks after ZIP compression.
            asset = base64.b64encode(random.Random(7041).randbytes(2*CHUNK+19)).decode("ascii")
            path = "assets/publication-observations.txt"
            change = {"agents.yaml":self.limit_document(a,7041),path:asset}
            before, apply = a.state.common_version, a.network._apply_publication
            entered, release = asyncio.Event(), asyncio.Event()
            async def after_confirmation(metadata):
                entered.set()
                await release.wait()
                return await apply(metadata)
            with patch.object(a.network,"_apply_publication",after_confirmation):
                publishing = asyncio.create_task(a.publish_config(change,a.config.version))
                try:
                    await asyncio.wait_for(entered.wait(),6)
                    metadata = a.store.get_shared("config_publication")
                    self.assertNotEqual(before,metadata["common_version"])
                    self.assertEqual(before,a.state.common_version)
                    confirmed = a.store.get_local("publication_jobs",metadata["common_version"])["operation_id"]
                    self.assertEqual("committed",a.store.operation_receipt(confirmed)["status"])
                    page = await asyncio.wait_for(b.network.rpc("a","current_config",{}),3)
                    self.assertEqual(metadata,page["metadata"])
                    ref = page["transfer"]
                    reads = []
                    wire = b.network.rpc
                    async def read(peer,method,payload):
                        if method == "publication_chunk":
                            reads.append((peer,payload["sha256"],payload["offset"]))
                        return await wire(peer,method,payload)
                    with patch.object(b.network,"rpc",read):
                        raw = await asyncio.wait_for(b.network._download("a","publication_chunk",ref),5)
                    self.assertEqual(ref["size"],len(raw))
                    self.assertEqual(ref["sha256"],digest(raw))
                    expected = [("a",ref["sha256"],offset) for offset in range(0,len(raw),CHUNK)]
                    self.assertEqual(expected,reads)
                    envelope = json.loads(raw)
                    body = verify(envelope,a.network.key.public)
                    self.assertEqual(metadata,{key:body[key] for key in metadata})
                    files,_ = open_publication(envelope,unb64(b.store.get_local("publication","encryption_key")),
                                               a.network.key.public,metadata["md5"],b.config.project_id)
                    self.assertGreaterEqual(len(reads),3)
                    self.assertEqual(digest(asset.encode()),digest(files[path]))
                    self.assertEqual(7041,yaml.safe_load(files["agents.yaml"])["project"]["limits"]["token_limit"])
                finally:
                    release.set()
                    receipt = await asyncio.wait_for(publishing,8)
            self.assertEqual("committed",receipt["status"],receipt)
            self.assertEqual(metadata["common_version"],b.state.common_version)

    async def test_earlier_watcher_read_spanning_a_confirmed_swap_does_not_report_a_configuration_fault(self):
        for phase in ("during_adoption","after_adoption"):
            with self.subTest(phase=phase):
                async with self.nodes() as (a,b):
                    await self.check_watcher_read(a,b,phase)

    async def check_watcher_read(self, a, b, phase):
        agents, topic = local_directory(b.root)/"agents.yaml", b.root/"project.yaml"
        old_limit = b.config.project.get("limits",{}).get("token_limit")
        new_limit, new_topic = 9183, "Revised evidence for the confirmed common problem."
        early, installed, scan_finished, resume_adoption = (asyncio.Event() for _ in range(4))
        resume_scan = threading.Event()
        loop, scanning = asyncio.get_running_loop(), threading.local()
        first_scan = threading.Event()
        read, stable_load, adopt, emit = Path.read_bytes, b._load_stable_config, b.network.on_config, b.events.emit
        old_agents, mixed_topics, reported = [], [], []
        def watch_load(workspace,stamp=None):
            scanning.first = not first_scan.is_set()
            first_scan.set()
            try:
                return stable_load(workspace,stamp)
            finally:
                if scanning.first:
                    loop.call_soon_threadsafe(scan_finished.set)
                scanning.first = False
        def read_in_place(path):
            data = read(path)
            if getattr(scanning,"first",False):
                if path == agents and not old_agents:
                    old_agents.append((yaml.safe_load(data).get("project",{}).get("limits") or {}).get("token_limit"))
                    loop.call_soon_threadsafe(early.set)
                    if not resume_scan.wait(8):
                        raise AssertionError("The test failed to release the directory watcher")
                if path == topic and old_agents:
                    mixed_topics.append(yaml.safe_load(data)["problem"])
            return data
        async def adopt_new(candidate):
            installed.set()
            await resume_adoption.wait()
            return await adopt(candidate)
        async def record_event(kind,data):
            if kind in ("configuration_blocked","node_watch_error"):
                reported.append((kind,data))
            return await emit(kind,data)
        with patch.object(b,"_load_stable_config",watch_load),patch.object(Path,"read_bytes",read_in_place), \
             patch.object(b.network,"on_config",adopt_new),patch.object(b.events,"emit",record_event):
            stat = topic.stat()
            os.utime(topic,ns=(stat.st_atime_ns,stat.st_mtime_ns+2_000_000_000))
            publishing = None
            try:
                await asyncio.wait_for(early.wait(),4)
                self.assertFalse(b.network._activation_pending)
                publishing = asyncio.create_task(self.publish(a,new_limit,topic=new_topic))
                await asyncio.wait_for(installed.wait(),5)
                if phase == "after_adoption":
                    resume_adoption.set()
                    await asyncio.wait_for(asyncio.shield(publishing),5)
                    self.assertFalse(b.network._activation_pending)
                resume_scan.set()
                await asyncio.wait_for(scan_finished.wait(),3)
                # The watcher owns this lock through its background read. Wait until it has processed the result.
                async with asyncio.timeout(2):
                    async with b._edit_lock:
                        pass
                self.assertEqual([old_limit],old_agents)
                self.assertIn(new_topic,mixed_topics)
                self.assertEqual([],reported)
                self.assertIsNone(b.config_error)
                self.assertIsNone(b.runtime.configuration_error)
            finally:
                resume_scan.set()
                resume_adoption.set()
                if publishing is not None:
                    receipt = await asyncio.wait_for(publishing,6)
        self.assertEqual("committed",receipt["status"],receipt)
        self.assertEqual(new_topic,b.config.source_document("project.yaml")["problem"])
        self.assertEqual(new_limit,b.runtime.config.project["limits"]["token_limit"])
        if phase == "after_adoption":
            original = topic.read_bytes()
            try:
                topic.write_text("id: [invalid YAML",encoding="utf-8")
                async with asyncio.timeout(4):
                    while b.runtime.configuration_error is None:
                        await asyncio.sleep(.02)
                self.assertEqual("config_yaml",b.config_error["code"])
                self.assertEqual("project.yaml",b.config_error["details"]["path"])
            finally:
                topic.write_bytes(original)
            async with asyncio.timeout(4):
                while b.runtime.configuration_error is not None:
                    await asyncio.sleep(.02)
