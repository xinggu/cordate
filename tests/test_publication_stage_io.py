"""The node stays responsive while it verifies and prepares a signed publication on disk."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import unittest
from unittest.mock import patch

import yaml
import cordate.config as configuration
import cordate.network.node as network
import test_attachment_config_races as assembled
from cordate.app import Node
from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.network.security import create_publication, unb64


class WorkGate:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.main_thread = threading.get_ident()
        self.threads = []
        self.entered = asyncio.Event()
        self.release = threading.Event()

    def hold(self):
        ident = threading.get_ident()
        self.threads.append(ident)
        self.loop.call_soon_threadsafe(self.entered.set)
        # Let the old synchronous implementation escape so the failure can be reported.
        if not self.release.wait(.3 if ident == self.main_thread else 8) and ident != self.main_thread:
            raise AssertionError("Test did not release the publication worker")

    async def wait(self, case):
        await asyncio.wait_for(self.entered.wait(),3)
        case.assertNotIn(self.main_thread,self.threads,"Publication preparation held the node's event loop")


class PublicationStageIOTests(unittest.IsolatedAsyncioTestCase):
    nodes = assembled.AttachmentConfigRaceTests.nodes

    async def test_terminal_candidate_deletion_does_not_delay_receipt_peer_work_or_next_publication(self):
        async with self.nodes() as (a,b):
            grant = {"kind":"admit","execution_id":"before-delete","instance_id":"candidate-worker","node_id":"b",
                     "role_id":"researcher","owner":"test","model_admission":{
                         "model":"test","source":"test-controller","selection":"registered_host"}}
            self.assertEqual("committed",(await b.state.submit_control_change(grant))["status"])
            rules = a.config.source_document("agents.yaml")
            rules["project"].setdefault("limits",{})["token_limit"] = 71101
            waiting = await a.publish_config({"agents.yaml":yaml.safe_dump(rules)},a.config.version)
            self.assertEqual("pending",waiting["status"])
            candidate = Path(a.store.pending_publications()[0]["local_candidate_directory"])
            self.assertEqual("committed",(await b.state.submit_control_change(
                {"kind":"end_execution","execution_id":"before-delete"}))["status"])
            gate,remove = WorkGate(),a.network._candidates._remove
            def slow(path,identity):
                gate.hold();return remove(path,identity)
            with patch.object(a.network._candidates,"_remove",slow):
                resume = asyncio.create_task(a.network._resume_publication())
                try:
                    await gate.wait(self)
                    await asyncio.wait_for(resume,2)
                    self.assertFalse(candidate.exists())
                    candidate.mkdir()
                    (candidate/"new.txt").write_text("new contents at the old name")
                    self.assertTrue(await asyncio.wait_for(b.network.probe(),2))
                    op = "while-old-directory-is-deleting"
                    note = await asyncio.wait_for(b.state.call("append",{"material":"notes","entry":{
                        "domain":{"body":op}}},b.operator(),op),2)
                    self.assertEqual(note,a.store.operation_receipt(op))
                    self.assertEqual("committed",note["status"])
                    rules["project"]["limits"]["token_limit"] = 71102
                    newer = await asyncio.wait_for(a.publish_config({"agents.yaml":yaml.safe_dump(rules)},a.config.version),2)
                    self.assertEqual("committed",newer["status"])
                    self.assertEqual(newer,b.store.operation_receipt(newer["operation_id"]))
                    self.assertEqual(1,len(gate.threads))
                finally:
                    gate.release.set()
                    await asyncio.wait_for(a.network._candidates.drain(),3)
            self.assertEqual("new contents at the old name",(candidate/"new.txt").read_text())
            self.assertEqual("committed",a.store.operation_receipt(waiting["operation_id"])["status"])

    async def test_source_copy_and_outgoing_package_allow_live_heartbeat_and_research_writes(self):
        async with self.nodes() as (a,b):
            rules = a.config.source_document("agents.yaml")
            rules["project"].setdefault("limits",{})["token_limit"] = 71000
            changes = {"agents.yaml":yaml.safe_dump(rules)}
            copy_gate,package_gate = WorkGate(),WorkGate()
            build,pack = a._build_publication_candidate,a.network._publications.prepare_outgoing
            def hold_copy(directory,*args):
                candidate = build(directory,*args)
                os.utime(directory,(1,1))  # Even an aged, currently owned candidate cannot be swept.
                copy_gate.hold()
                self.assertTrue(directory.is_dir())
                return candidate
            def hold_package(bundle):
                ref = pack(bundle)
                package_gate.hold()
                return ref
            with patch.object(a,"_build_publication_candidate",hold_copy),patch.object(
                    a.network._publications,"prepare_outgoing",hold_package):
                task = asyncio.create_task(a.publish_config(changes,a.config.version))
                try:
                    for phase,gate in (("copy",copy_gate),("package",package_gate)):
                        await gate.wait(self)
                        await a.network._prune_publication_candidates()
                        self.assertTrue(await asyncio.wait_for(b.network.probe(),2))
                        op = "while-preparing-"+phase
                        note = await asyncio.wait_for(b.state.call("append",{"material":"notes","entry":{
                            "domain":{"body":phase}}},b.operator(),op),2)
                        self.assertEqual("committed",note["status"])
                        self.assertEqual(note,a.store.operation_receipt(op))
                        self.assertFalse(task.done())
                        self.assertFalse(a.store.pending_publications())
                        gate.release.set()
                finally:
                    copy_gate.release.set();package_gate.release.set()
                    result = await asyncio.wait_for(task,6)
            self.assertEqual("committed",result["status"])
            self.assertEqual(result,b.store.operation_receipt(result["operation_id"]))
            self.assertFalse((a.store.content_dir/".outgoing-publication").exists())

    async def test_cancel_and_shutdown_drain_initial_preparation_before_cleaning_an_unregistered_candidate(self):
        for phase in ("copy","package"):
            for action in ("cancel","close"):
                with self.subTest(phase=phase,action=action):
                    async with self.nodes() as (a,b):
                        rules = a.config.source_document("agents.yaml")
                        rules["project"].setdefault("limits",{})["token_limit"] = 72000
                        gate = WorkGate()
                        target,name = ((a,"_build_publication_candidate") if phase=="copy" else
                                       (a.network._publications,"prepare_outgoing"))
                        original = getattr(target,name)
                        def slow(*args):
                            result = original(*args);gate.hold();return result
                        with patch.object(target,name,slow):
                            running = asyncio.create_task(a.publish_config({"agents.yaml":yaml.safe_dump(rules)},a.config.version))
                            closing_task = None
                            try:
                                await gate.wait(self)
                                candidate, = a.network.preparing_candidates
                                if action=="close":
                                    closing_task = asyncio.create_task(a.close())
                                    async with asyncio.timeout(2):
                                        while not a.network._closed: await asyncio.sleep(.005)
                                    self.assertFalse(closing_task.done())
                                    self.assertIsNotNone(a.network._lock_fd)
                                else:
                                    running.cancel()
                                    await asyncio.sleep(0)
                                    running.cancel()
                                self.assertTrue(candidate.is_dir())
                                self.assertFalse(running.done())
                            finally:
                                gate.release.set()
                                result, = await asyncio.wait_for(asyncio.gather(running,return_exceptions=True),6)
                                if closing_task: await asyncio.wait_for(closing_task,6)
                        if action=="cancel":
                            self.assertIsInstance(result,asyncio.CancelledError)
                        else:
                            self.assertIsInstance(result,ResearchError)
                            self.assertEqual("network_closed",result.code)
                        self.assertFalse(candidate.exists())
                        self.assertFalse((a.store.content_dir/".outgoing-publication").exists())
                        with closing(sqlite3.connect(a.store.path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
                            self.assertEqual(0,db.execute("SELECT count(*) FROM local WHERE namespace IN "
                                "('publication_jobs','publication_submissions')").fetchone()[0])

    def signed_package(self, a):
        node = a.network
        key = unb64(a.store.get_local("publication","encryption_key"))
        bundle,_ = create_publication(a.config._files,node.project_id,a.config.common_version,node.key,key)
        fields = ("sha256","md5","publisher","common_version")
        return {"metadata":{f:bundle["body"][f] for f in fields}, "transfer":node._publications.write(bundle)}

    async def edit_member(self, b, model="edited-locally"):
        raw = b.config.source_document("agents.yaml")
        raw["deployment"]["defaults"]["model"] = model
        result = await b.edit_config({"agents.yaml":yaml.safe_dump(raw,allow_unicode=True),
                                      "prompts/researcher.md":"Preserve the current member's proof notes.\n"},b.config.version)
        self.assertEqual("adopted_at_controllable_boundary",result["status"])
        return result["version"]

    async def test_concurrent_publisher_calls_pack_the_same_candidate_once(self):
        async with self.nodes() as (a,b):
            rules = a.config.source_document("agents.yaml")
            rules["project"].setdefault("limits",{})["token_limit"] = 73900
            changes = {"agents.yaml":yaml.safe_dump(rules)}
            candidate = await asyncio.to_thread(a._build_publication_candidate,a.private/"source-test",a.config,changes)
            gate,joined = WorkGate(),asyncio.Event()
            pack = a.network._publications.prepare_outgoing
            def hold(bundle):
                gate.hold();return pack(bundle)
            async def second():
                joined.set()
                return await a.network.publish_config(candidate,submitted_files=changes)
            with patch.object(a.network._publications,"prepare_outgoing",hold):
                first = asyncio.create_task(a.network.publish_config(candidate))
                try:
                    await gate.wait(self)
                    other = asyncio.create_task(second())
                    await joined.wait()
                finally:
                    gate.release.set()
                result,duplicate = await asyncio.wait_for(asyncio.gather(first,other),6)
            self.assertEqual("committed",result["status"])
            self.assertIn(duplicate["status"],("pending","committed"))
            self.assertEqual(result["operation_id"],duplicate["operation_id"])
            self.assertEqual(result,b.store.operation_receipt(result["operation_id"]))
            self.assertEqual(1,len(gate.threads))
            self.assertEqual(changes,(await a.network.submitted_config_files(result["operation_id"]))["files"])

    async def test_local_edit_during_outgoing_transfer_preparation_prevents_stale_registration(self):
        async with self.nodes() as (a,b):
            rules = a.config.source_document("agents.yaml")
            rules["project"].setdefault("limits",{})["token_limit"] = 74000
            changes = {"agents.yaml":yaml.safe_dump(rules)}
            candidate = await asyncio.to_thread(a._build_publication_candidate,a.private/"candidate-local-edit",a.config,changes)
            gate,pack = WorkGate(),a.network._publications.prepare_outgoing
            def hold(bundle):
                ref = pack(bundle);gate.hold();return ref
            with patch.object(a.network._publications,"prepare_outgoing",hold):
                request = asyncio.create_task(a.network.publish_config(candidate,submitted_files=changes))
                try:
                    await gate.wait(self)
                    edited = await self.edit_member(a)
                    self.assertEqual(edited,a.config.version)
                finally:
                    gate.release.set()
                    result, = await asyncio.wait_for(asyncio.gather(request,return_exceptions=True),5)
            self.assertIsInstance(result,ResearchError)
            self.assertEqual("version_conflict",result.code)
            self.assertFalse(a.store.pending_publications())
            self.assertFalse(a.store.publication_submissions(None,12)["items"])
            self.assertFalse((a.store.content_dir/".outgoing-publication").exists())

    async def test_failed_job_registration_rolls_back_the_promoted_file_and_operator_manifest(self):
        async with self.nodes() as (a,b):
            rules = a.config.source_document("agents.yaml")
            rules["project"].setdefault("limits",{})["token_limit"] = 73000
            files = {"agents.yaml":yaml.safe_dump(rules)}
            version = a.config.version
            local = a.store.put_local
            transfers = set(a.store.content_dir.glob("publication-*"))
            def fail_manifest(namespace,key,value):
                if namespace=="publication_submissions":
                    self.assertGreater(len(set(a.store.content_dir.glob("publication-*"))-transfers),0)
                    raise OSError("fixture registration failure")
                return local(namespace,key,value)
            with patch.object(a.store,"put_local",fail_manifest):
                with self.assertRaisesRegex(OSError,"fixture registration failure"):
                    await a.publish_config(files,version)
            self.assertFalse(a.store.pending_publications())
            self.assertEqual([],a.store.publication_submissions(None,12)["items"])
            self.assertIsNone(a.store.get_local("publication_cache","installing"))
            self.assertEqual(transfers,set(a.store.content_dir.glob("publication-*")))
            self.assertEqual(version,a.config.version)
            result = await a.publish_config(files,version)
            self.assertEqual("committed",result["status"])
            self.assertEqual(result,b.store.operation_receipt(result["operation_id"]))

    async def test_decryption_and_merge_allow_live_work_and_duplicate_requests_share_the_preparation(self):
        async with self.nodes() as (a,b):
            payload = self.signed_package(a)
            unpack_gate, merge_gate = WorkGate(), WorkGate()
            original_unpack, original_merge = network.open_publication, configuration.merge_published_config
            def unpack(*args,**kwargs):
                unpack_gate.hold()
                return original_unpack(*args,**kwargs)
            def merge(*args,**kwargs):
                merge_gate.hold()
                return original_merge(*args,**kwargs)
            dispatched = []
            all_arrived = asyncio.Event()
            dispatch, rpc = b.network._dispatch, b.network.rpc
            chunks, probes = [], []
            async def observe(sender,public,method,request):
                if method == "stage_config":
                    dispatched.append(request["metadata"]["sha256"])
                    if len(dispatched) == 3:
                        all_arrived.set()
                return await dispatch(sender,public,method,request)
            async def observe_wire(peer,method,request):
                if method == "publication_chunk":
                    chunks.append(request["offset"])
                if method == "status" and request.get("probe"):
                    probes.append(request["challenge"])
                return await rpc(peer,method,request)
            async def live_write(op):
                previous = len(probes)
                self.assertTrue(await asyncio.wait_for(b.network.probe(),2))
                self.assertGreater(len(probes),previous)
                result = await asyncio.wait_for(b.state.call("append",{"material":"notes","entry":{
                    "domain":{"body":op}}},b.operator(),op),2)
                self.assertEqual("committed",result["status"])
                self.assertEqual(result,a.store.operation_receipt(op))
                self.assertEqual(result,b.store.operation_receipt(op))
            with patch.object(network,"open_publication",unpack),patch.object(configuration,"merge_published_config",merge), \
                 patch.object(b.network,"_dispatch",observe),patch.object(b.network,"rpc",observe_wire):
                owner = asyncio.create_task(a.network.rpc("b","stage_config",payload))
                requests = [owner]
                try:
                    await unpack_gate.wait(self)
                    requests.extend(asyncio.create_task(a.network.rpc("b","stage_config",payload)) for _ in range(2))
                    await asyncio.wait_for(all_arrived.wait(),2)
                    requests[1].cancel()
                    await live_write("during-unpack")
                    self.assertFalse(owner.done())
                    unpack_gate.release.set()
                    await merge_gate.wait(self)
                    await live_write("during-merge")
                    self.assertFalse(owner.done())
                finally:
                    unpack_gate.release.set()
                    merge_gate.release.set()
                    results = await asyncio.wait_for(asyncio.gather(*requests,return_exceptions=True),5)
            self.assertIsInstance(results[1],asyncio.CancelledError)
            self.assertTrue(results[0]["staged"])
            self.assertEqual(results[0],results[2])
            self.assertGreaterEqual(len(set(probes)),2)
            self.assertEqual(list(range(0,payload["transfer"]["size"],network.CHUNK)),chunks)
            self.assertEqual(1,len(unpack_gate.threads))
            self.assertEqual(1,len(merge_gate.threads))

    async def test_staging_refresh_keeps_its_acknowledgement_when_retired_tree_cleanup_fails(self):
        async with self.nodes() as (a, b):
            payload = self.signed_package(a)
            sha = payload["metadata"]["sha256"]
            self.assertTrue((await a.network.rpc("b", "stage_config", payload))["staged"])
            previous = b.store.staged_publication_header(sha)
            edited = await self.edit_member(b)
            self.assertNotEqual(previous["baseline_version"], edited)

            gate = WorkGate()
            remove = shutil.rmtree
            retired = []

            def fail_retired_cleanup(path, *args, **kwargs):
                path = Path(path)
                if path.parent == b.store.content_dir and (
                    path.name == "config-previous-" + sha
                    or path.name.startswith("config-build-") and (path / "candidate").is_dir()
                ):
                    retired.append(path)
                    gate.hold()
                    raise OSError("Fixture could not remove the retired stage")
                return remove(path, *args, **kwargs)

            with patch.object(shutil, "rmtree", side_effect=fail_retired_cleanup), self.assertLogs(
                network.__name__, level="WARNING"
            ):
                staging = asyncio.create_task(a.network.rpc("b", "stage_config", payload))
                try:
                    await gate.wait(self)
                    reply = await asyncio.wait_for(asyncio.shield(staging), 2)
                    self.assertTrue(reply["staged"])
                    self.assertEqual(edited, b.store.staged_publication_header(sha)["baseline_version"])
                    self.assertTrue(await asyncio.wait_for(b.network.probe(), 2))
                    operation = "while-retired-stage-is-deleting"
                    result = await asyncio.wait_for(b.state.call("append", {"material": "notes", "entry": {
                        "domain": {"body": operation},
                    }}, b.operator(), operation), 2)
                    self.assertEqual("committed", result["status"])
                    self.assertEqual(result, a.store.operation_receipt(operation))
                finally:
                    gate.release.set()
                    await asyncio.wait_for(asyncio.gather(staging, return_exceptions=True), 5)
                    await asyncio.wait_for(b.network._candidates.drain(), 5)

            self.assertEqual({"staged": True, "common_version": payload["metadata"]["common_version"]}, reply)
            (directory,) = retired
            self.assertTrue(directory.is_dir())
            self.assertEqual("edited-locally", b.network._load_staged_config(sha).resolve("researcher")["model"])
            await b.close()
            reopened = Node(b.root, auto_drive=False)
            try:
                await reopened.start()
                self.assertFalse(directory.exists())
                self.assertEqual(edited, reopened.store.staged_publication_header(sha)["baseline_version"])
            finally:
                await reopened.close()

    async def test_local_edit_during_build_installs_only_the_new_local_baseline(self):
        async with self.nodes() as (a,b):
            payload = self.signed_package(a)
            sha = payload["metadata"]["sha256"]
            gate, rebuilding, builds = WorkGate(), WorkGate(), []
            actual = configuration.merge_published_config
            def after_build(local,published_files,destination,**kwargs):
                result = actual(local,published_files,destination,**kwargs)
                builds.append((local.version,Path(destination)))
                if len(builds) == 1:
                    gate.hold()
                elif len(builds) == 2:
                    rebuilding.hold()
                return result
            original = b.config.version
            with patch.object(configuration,"merge_published_config",after_build):
                staging = asyncio.create_task(a.network.rpc("b","stage_config",payload))
                try:
                    await gate.wait(self)
                    self.assertTrue(builds[0][1].is_dir())
                    edited = await asyncio.wait_for(self.edit_member(b),2)
                    self.assertNotEqual(original,edited)
                    self.assertIsNone(b.store.get_local("staged_publications",sha))
                    gate.release.set()
                    await rebuilding.wait(self)
                    self.assertIsNone(b.store.get_local("staged_publications",sha))
                    self.assertFalse((b.store.content_dir/("config-"+sha)).exists())
                finally:
                    gate.release.set()
                    rebuilding.release.set()
                    result = await asyncio.wait_for(staging,4)
            self.assertTrue(result["staged"])
            stored = b.store.get_local("staged_publications",sha)
            self.assertEqual(edited,stored["baseline_version"])
            staged = load_project(stored["directory"])
            self.assertEqual(stored["version"],staged.version)
            self.assertEqual("edited-locally",staged.resolve("researcher")["model"])
            self.assertEqual(b.config.read_text("prompts/researcher.md"),staged.read_text("prompts/researcher.md"))
            self.assertEqual([original,edited],[version for version,_ in builds])

    async def test_merge_error_from_an_obsolete_baseline_is_retried_against_the_members_correction(self):
        async with self.nodes() as (a,b):
            outdated = await self.edit_member(b,"old-local-model")
            doc = a.config.source_document("agents.yaml")
            doc["model_policies"] = {"research-models":{"allowed_model_ids":["test","edited-locally"]}}
            role = a.config.source_document("characters/researcher.yaml")
            role["model_policy"] = "research-models"
            changes = {"agents.yaml":yaml.safe_dump(doc,allow_unicode=True),
                       "characters/researcher.yaml":yaml.safe_dump(role,allow_unicode=True)}
            gate, baselines, errors = WorkGate(), [], []
            actual = configuration.merge_published_config
            def pause_on_error(local,published_files,destination,**kwargs):
                if local.node_id == "b":
                    baselines.append(local.version)
                try:
                    return actual(local,published_files,destination,**kwargs)
                except ResearchError as exc:
                    if local.node_id == "b":
                        errors.append((local.version,exc.code))
                        gate.hold()
                    raise
            with patch.object(configuration,"merge_published_config",pause_on_error):
                publishing = asyncio.create_task(a.publish_config(changes,a.config.version))
                try:
                    await gate.wait(self)
                    self.assertEqual([(outdated,"model_forbidden")],errors)
                    corrected = await asyncio.wait_for(self.edit_member(b),2)
                finally:
                    gate.release.set()
                    result = await asyncio.wait_for(publishing,5)
            self.assertEqual("committed",result["status"],result)
            self.assertEqual([outdated,corrected],baselines)
            self.assertTrue(await b.network.probe(),b.network.status())
            self.assertNotIn("publication_error",b.network.status())
            self.assertEqual(result,b.store.operation_receipt(result["operation_id"]))
            meta = a.store.get_shared("config_publication")
            stage = b.store.get_local("staged_publications",meta["sha256"])
            self.assertEqual(corrected,stage["baseline_version"])
            for cfg in (load_project(b.root),b.config,b.runtime.config):
                self.assertEqual(meta["common_version"],cfg.common_version)
                self.assertEqual("edited-locally",cfg.resolve("researcher")["model"])

    async def test_publisher_refresh_after_draining_allows_an_independent_ordered_write(self):
        async with self.nodes() as (a,b):
            grant = {"kind":"admit","execution_id":"prior-run","instance_id":"researcher","node_id":"a",
                     "role_id":"researcher","owner":"test","tokens_reservation":8,
                     "model_admission":{"model":"test","source":"test-controller","selection":"registered_host"}}
            self.assertEqual("committed",(await a.state.submit_control_change(grant,"grant"))["status"])
            doc = a.config.source_document("agents.yaml")
            doc["project"].setdefault("limits",{})["token_limit"] = 43210
            pending = await a.publish_config({"agents.yaml":yaml.safe_dump(doc,allow_unicode=True)},a.config.version)
            self.assertEqual("pending",pending["status"],pending)
            self.assertEqual("draining",pending["result"]["phase"])
            job, = a.store.pending_publications()
            stale = a.store.get_local("staged_publications",job["metadata"]["sha256"])
            edited = await self.edit_member(a)
            self.assertNotEqual(edited,stale["baseline_version"])
            settled = await a.state.submit_control_change({"kind":"settle","execution_id":"prior-run","finished":True,
                "report_seq":1,"usage":{"tokens":2,"execution_seconds":1},"release_slot":True},"settle")
            self.assertEqual("committed",settled["status"])
            gate, held_ordering = WorkGate(), []
            actual = configuration.merge_published_config
            def pause_publisher(local,published_files,destination,**kwargs):
                if local.node_id == "a":
                    held_ordering.append(a.network.committer.lock.locked())
                    gate.hold()
                return actual(local,published_files,destination,**kwargs)
            with patch.object(configuration,"merge_published_config",pause_publisher):
                publishing = asyncio.create_task(a.network._resume_publication())
                try:
                    await asyncio.wait_for(gate.entered.wait(),3)
                    self.assertEqual([False],held_ordering,"No arbiter lock may span the publisher's local rebuild")
                    await gate.wait(self)
                    independent = await asyncio.wait_for(b.state.call("append",{"material":"notes","entry":{
                        "domain":{"body":"While the publisher reparses its updated local configuration"}}},
                        b.operator(),"separate-note"),2)
                    self.assertEqual("committed",independent["status"])
                    self.assertEqual(independent,a.store.operation_receipt("separate-note"))
                    self.assertEqual(independent,b.store.operation_receipt("separate-note"))
                    self.assertIsNone(a.store.operation_receipt(job["operation_id"]))
                finally:
                    gate.release.set()
                    await asyncio.wait_for(publishing,5)
            self.assertTrue(await b.network.probe())
            receipt = a.store.operation_receipt(job["operation_id"])
            self.assertEqual("committed",receipt["status"],receipt)
            self.assertEqual(receipt,b.store.operation_receipt(job["operation_id"]))
            self.assertEqual(job["metadata"]["common_version"],a.state.common_version)
            self.assertEqual("edited-locally",a.runtime.config.resolve("researcher")["model"])

    async def test_cancel_and_close_drain_the_build_before_discarding_it_and_preserve_valid_staging(self):
        for action in ("cancel","close"):
            with self.subTest(action=action):
                async with self.nodes() as (a,b):
                    payload = self.signed_package(a)
                    sha = payload["metadata"]["sha256"]
                    self.assertTrue((await a.network.rpc("b","stage_config",payload))["staged"])
                    prior = b.store.get_local("staged_publications",sha)
                    directory, database = Path(prior["directory"]), b.store.path
                    await self.edit_member(b)
                    gate, paths = WorkGate(), []
                    actual = configuration.merge_published_config
                    def after_build(local,published_files,destination,**kwargs):
                        result = actual(local,published_files,destination,**kwargs)
                        paths.append(Path(destination))
                        gate.hold()
                        return result
                    with patch.object(configuration,"merge_published_config",after_build):
                        request = asyncio.create_task(a.network.rpc("b","stage_config",payload))
                        closing_task = None
                        try:
                            await gate.wait(self)
                            if action == "cancel":
                                request.cancel()
                                await asyncio.sleep(0)
                            else:
                                closing_task = asyncio.create_task(b.close())
                                async with asyncio.timeout(2):
                                    while not b.network._closed:
                                        await asyncio.sleep(.005)
                                self.assertFalse(closing_task.done())
                            self.assertTrue(paths[0].is_dir())
                            self.assertIsNotNone(b.network._lock_fd)
                            self.assertEqual(prior,b.store.get_local("staged_publications",sha))
                            self.assertEqual(prior["version"],load_project(directory).version)
                        finally:
                            gate.release.set()
                            outcome, = await asyncio.wait_for(asyncio.gather(request,return_exceptions=True),4)
                            if closing_task is not None:
                                await asyncio.wait_for(closing_task,4)
                    self.assertIsInstance(outcome,BaseException)
                    if action == "cancel":
                        self.assertIsInstance(outcome,asyncio.CancelledError)
                    else:
                        self.assertIsNone(b.network._lock_fd)
                    async with asyncio.timeout(2):
                        while paths[0].exists():
                            await asyncio.sleep(.005)
                    with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro",uri=True)) as connection:
                        raw, = connection.execute("SELECT value FROM local WHERE namespace='staged_publications' AND key=?",(sha,)).fetchone()
                        self.assertEqual(prior,json.loads(raw))
                    self.assertEqual(prior["version"],load_project(directory).version)
