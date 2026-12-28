import asyncio
from contextlib import nullcontext
import errno
import os
import shutil
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
import test_node_network as assembled
from cordate.errors import ResearchError
from cordate.network.security import SigningKey, create_publication, open_publication, unb64
from cordate.scaffold import initialize_project
from test_runtime import CAPS


class PublicationDiskTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = assembled.NodeNetworkTests()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        cfg = initialize_project(self.fixture.root/"topic",template="blank",node_id="a",project_id="disk",
                                 model="test",lan=True)
        self.node = await self.fixture.start_node(cfg.root)

    async def publish(self, limit):
        raw = self.node.config.source_document("agents.yaml")
        raw.setdefault("project",{}).setdefault("limits",{})["token_limit"] = limit
        return await self.node.publish_config({"agents.yaml":yaml.safe_dump(raw,sort_keys=False)},
                                              self.node.config.version)

    async def test_overlapping_activation_and_an_older_probe_wait_for_runtime_adoption(self):
        network = self.node.network
        entered, finish = asyncio.Event(), asyncio.Event()
        sampled, deliver = asyncio.Event(), asyncio.Event()
        adopt, rpc = network.on_config, network.rpc
        calls = []
        async def busy(candidate):
            calls.append(candidate.version)
            entered.set()
            await finish.wait()
            await adopt(candidate)
        async def delayed(member, method, payload):
            reply = await rpc(member, method, payload)
            if method == "status" and payload.get("probe") and not sampled.is_set():
                sampled.set()
                await deliver.wait()
            return reply
        jobs = []
        with patch.object(network, "on_config", side_effect=busy), patch.object(network, "rpc", side_effect=delayed):
            try:
                poll = asyncio.create_task(network.probe())
                jobs.append(poll)
                await asyncio.wait_for(sampled.wait(), 4)
                publish = asyncio.create_task(self.publish(1700))
                jobs.append(publish)
                await asyncio.wait_for(entered.wait(), 6)
                jobs.extend(asyncio.create_task(network._activate_publication()) for _ in range(12))
                deliver.set()
                self.assertFalse(await asyncio.wait_for(poll, 4))
                self.assertFalse(await network.probe())
                self.assertFalse(network.status()["ready"])
                self.assertEqual("syncing", network.presence()["a"])
                self.assertTrue((await network.rpc("a","status",{"probe":True}))["config_activating"])
                self.assertEqual(1, len(calls))
            finally:
                deliver.set()
                finish.set()
                await asyncio.wait_for(asyncio.gather(*jobs), 12)
        self.assertEqual("committed", publish.result()["status"])
        self.assertEqual([self.node.config.version], calls)
        self.assertEqual(self.node.config.version, self.node.runtime.config.version)
        self.assertTrue(await network.probe())
        self.assertEqual("online", network.presence()["a"])

    async def test_failed_runtime_adoption_retries_on_probe_without_a_new_decision(self):
        network = self.node.network
        adopt = network.on_config
        calls = []
        async def interrupted(candidate):
            calls.append(candidate.version)
            if len(calls) == 1:
                raise OSError("interrupted runtime update")
            await adopt(candidate)
        with patch.object(network, "on_config", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted runtime"):
                await self.publish(1750)
            head = network._head_summary()
            self.assertFalse(network.status()["ready"])
            self.assertTrue((await network.rpc("a","status",{"probe":True}))["config_activating"])
            self.assertTrue(await network.probe())
            self.assertEqual(head, network._head_summary())
            self.assertEqual([self.node.config.version]*2, calls)
            self.assertEqual(self.node.config.version, self.node.runtime.config.version)
            await network.committer.recover()
            await network._resume_publication()
        self.assertEqual([], list(self.node.store.pending_publications()))
        self.assertEqual(1750,self.node.config.project["limits"]["token_limit"])

    async def test_disconnected_first_caller_leaves_adoption_running_without_waiters(self):
        n = self.node.network
        entered, release, accepted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        adopt = n.on_config
        async def delayed(candidate):
            entered.set()
            await release.wait()
            await adopt(candidate)
            accepted.set()
        with patch.object(n, "on_config", side_effect=delayed) as callback:
            first = asyncio.create_task(self.publish(1775))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                self.assertFalse(n.status()["ready"])
                self.assertFalse(await n.probe())
                self.assertFalse(accepted.is_set())
            finally:
                release.set()
                await asyncio.gather(first, return_exceptions=True)
            await asyncio.wait_for(accepted.wait(), 5)
            self.assertTrue(await n.probe())
            await n.committer.recover()
            await n._resume_publication()
            callback.assert_awaited_once()
        self.assertEqual(1775, self.node.config.project["limits"]["token_limit"])

    async def test_shutdown_drains_owned_activation_before_closing_database(self):
        node = self.node
        entered, drained = asyncio.Event(), asyncio.Event()
        async def closing_callback(candidate):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                self.assertEqual(1, node.store.db.execute("SELECT 1").fetchone()[0])
                drained.set()
        with patch.object(node.network, "on_config", side_effect=closing_callback):
            publisher = asyncio.create_task(self.publish(1790))
            try:
                await asyncio.wait_for(entered.wait(), 5)
            finally:
                publisher.cancel()
                await asyncio.gather(publisher, return_exceptions=True)
            self.assertFalse(drained.is_set())
            await asyncio.wait_for(node.close(), 5)
        self.assertTrue(drained.is_set())
        resumed = await self.fixture.start_node(node.root)
        self.assertTrue(await resumed.network.probe())
        self.assertEqual(1790, resumed.config.project["limits"]["token_limit"])

    async def test_restart_preserves_confirmed_install_beside_legacy_partial_rollback(self):
        from cordate.config.sources import local_directory
        node = self.node
        prior = self.fixture.root/"old-config"
        shutil.copytree(local_directory(node.root), prior)
        self.assertEqual("committed", (await self.publish(1800))["status"])
        version = node.config.version
        await node.close()
        prior.rename(node.private/"previous-config")
        (node.private/"previous-config"/"agents.yaml").unlink()
        (node.private/"previous-project.yaml").write_text("id: stale-recovery-copy\n")
        restarted = await self.fixture.start_node(node.root)
        self.assertEqual(version,restarted.config.version)
        self.assertEqual(1800,restarted.config.project["limits"]["token_limit"])
        self.assertFalse((node.private/"previous-config").exists())
        self.assertFalse((node.private/"incoming-config").exists())
        self.assertFalse((node.private/"previous-project.yaml").exists())

    async def test_incomplete_swap_requires_the_exact_staged_local_version(self):
        from cordate.config import load_project
        from cordate.config.publication import recover_publication_files
        from cordate.config.sources import local_directory
        node = self.node
        prior = self.fixture.root/"before-publication"
        old_version = node.config.version
        shutil.copytree(local_directory(node.root), prior)
        self.assertEqual("committed", (await self.publish(1850))["status"])
        confirmed = node.config
        await node.close()
        prior.rename(node.private/"previous-config")
        # Simulate a partial installation which has the new common fields but a different local file.
        doc = confirmed.source_document("agents.yaml")
        doc["deployment"]["node_profile"] = {"display_name":"Incomplete copy"}
        (local_directory(node.root)/"agents.yaml").write_text(yaml.safe_dump(doc,sort_keys=False))
        partial = load_project(node.root)
        self.assertEqual(confirmed.common_version, partial.common_version)
        self.assertNotEqual(confirmed.version, partial.version)
        recover_publication_files(node.root, node.private)
        self.assertEqual(old_version, load_project(node.root).version)
        restarted = await self.fixture.start_node(node.root)
        self.assertEqual(confirmed.version, restarted.config.version)
        self.assertEqual(1850,restarted.config.project["limits"]["token_limit"])

    async def test_missing_state_volume_preserves_both_configurations_until_it_returns(self):
        from cordate.config import load_project
        from cordate.config.sources import local_directory
        from cordate.config.publication import recover_publication_files
        node = self.node
        self.assertEqual("committed", (await self.publish(1820))["status"])
        current = node.config.version
        database = node.store.path
        await node.close()
        backup = node.private/"previous-config"
        backup.mkdir()
        (backup/"unfinished").write_text("old directory")
        offline = self.fixture.root/"detached.sqlite"
        database.rename(offline)
        try:
            with self.assertRaises(ResearchError) as error:
                recover_publication_files(node.root,node.private)
            self.assertEqual("publication_recovery_unavailable",error.exception.code)
            self.assertFalse(database.exists())
            self.assertTrue((local_directory(node.root)/"agents.yaml").is_file())
            self.assertEqual(current,load_project(node.root).version)
            self.assertEqual("old directory",(backup/"unfinished").read_text())
        finally:
            offline.rename(database)
        restored = await self.fixture.start_node(node.root)
        self.assertEqual(current,restored.config.version)
        self.assertFalse(backup.exists())

    async def test_activation_adopts_the_latest_confirmed_version_after_an_await(self):
        n = self.node.network
        self.assertEqual("committed", (await self.publish(1950))["status"])
        first = n.store.get_shared("config_publication")
        self.assertEqual("committed", (await self.publish(2000))["status"])
        latest = n.store.get_shared("config_publication")
        # Both stages and decisions are real. Move the observed DB row at the exact
        # point a later decision would become visible while the first callback is waiting.
        n.store.put_shared("config_publication", first)
        entered, release = asyncio.Event(), asyncio.Event()
        adopt = n.on_config
        versions = []
        async def delayed(candidate):
            versions.append(candidate.common_version)
            if len(versions) == 1:
                entered.set()
                await release.wait()
            await adopt(candidate)
        with patch.object(n, "on_config", side_effect=delayed):
            worker = asyncio.create_task(n._activate_publication())
            try:
                await asyncio.wait_for(entered.wait(), 5)
                n.store.put_shared("config_publication", latest)
                waiting = asyncio.create_task(n._activate_publication())
                await asyncio.sleep(0)
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                self.assertFalse(n.status()["ready"])
            finally:
                release.set()
                await asyncio.wait_for(worker, 6)
        self.assertEqual([first["common_version"],latest["common_version"]], versions)
        self.assertEqual(latest["common_version"], self.node.runtime.config.common_version)
        self.assertEqual(2000,self.node.config.project["limits"]["token_limit"])
        self.assertTrue(await n.probe())

    async def test_unchanged_topic_keeps_its_file_when_only_common_limits_change(self):
        from cordate.spaces import location
        topic = location(self.node.root)[0] / "project.yaml"
        previous = topic.stat()
        self.assertEqual("committed",(await self.publish(2020))["status"])
        current = topic.stat()
        self.assertEqual((previous.st_ino,previous.st_mtime_ns),(current.st_ino,current.st_mtime_ns))

    async def test_validation_failure_restores_the_topic_and_retries_the_signed_decision(self):
        from cordate.config import load_project
        from cordate.config.sources import atomic_write
        from cordate.spaces import location

        node = self.node
        project, _ = location(node.root)
        topic = project/"project.yaml"
        original = topic.read_bytes()
        original_version = node.config.version
        revised = {**node.config.source_document("project.yaml"),"problem":"Revised mathematical question",
                   "output_language":"en"}
        settings = node.config.source_document("agents.yaml")
        settings.setdefault("project",{}).setdefault("limits",{})["token_limit"] = 2021
        replace_file = os.replace
        moves = []
        def cross_volume(source, target):
            if Path(source).parent == node.private and Path(target) == topic:
                moves.append(Path(source).name)
                raise OSError(errno.EXDEV, "Different test volumes")
            return replace_file(source,target)
        def changed_before_verification(root, **kwargs):
            if Path(root) == node.network.workspace and (node.private/"previous-config").exists():
                atomic_write(topic,yaml.safe_dump({**revised,"problem":"Incomplete installation"}).encode())
            return load_project(root,**kwargs)

        with patch("os.replace",side_effect=cross_volume):
            with patch("cordate.config.load_project",side_effect=changed_before_verification):
                result = await node.publish_config({"project.yaml":yaml.safe_dump(revised),
                                                    "agents.yaml":yaml.safe_dump(settings)},original_version)
            self.assertEqual("publication_changed",result["error"]["code"])
            self.assertEqual("committed",node.store.operation_receipt(result["operation_id"])["status"])
            self.assertEqual(original,topic.read_bytes())
            self.assertEqual(original_version,load_project(node.root).version)
            self.assertFalse((node.private/"previous-config").exists())
            self.assertFalse((node.private/"incoming-project.yaml").exists())
            decision = node.store.get_shared("config_publication")
            self.assertNotEqual(decision["common_version"],node.state.common_version)
            self.assertTrue(await node.network.probe())
            self.assertIn("previous-project.yaml",moves)
            self.assertEqual("incoming-project.yaml",moves[-1])
        self.assertEqual(revised["problem"],load_project(node.root).problem)
        self.assertEqual("en",node.runtime.config.output_language)
        self.assertEqual(decision["common_version"],node.runtime.config.common_version)

    async def test_process_exit_during_retired_directory_cleanup_keeps_valid_install(self):
        await self._check_process_exit("cleanup")

    async def test_process_exit_between_directory_renames_recovers_the_signed_install(self):
        await self._check_process_exit("swap")

    async def test_exit_during_prepared_topic_fsync_recovers_without_leaving_a_copy(self):
        await self._check_process_exit("topic_fsync")

    async def test_exit_during_cross_device_topic_copy_recovers_without_leaving_a_copy(self):
        await self._check_process_exit("cross_device")

    async def _check_process_exit(self, phase):
        node = self.node
        await node.close()
        worker = """
import asyncio, errno, os, shutil, sys
from pathlib import Path
from unittest.mock import patch
import yaml
from cordate.app import Node
async def run():
    async with Node(sys.argv[1], auto_drive=False) as node:
        document = node.config.source_document("agents.yaml")
        document.setdefault("project",{}).setdefault("limits",{})["token_limit"] = 1900
        from cordate.spaces import location
        topic_root, _ = location(node.root)
        topic = topic_root/"project.yaml"
        edits = {"agents.yaml":yaml.safe_dump(document)}
        phase = sys.argv[2]
        if phase in ("topic_fsync", "cross_device"):
            revised = {**node.config.source_document("project.yaml"), "problem":"Recovered signed question"}
            edits["project.yaml"] = yaml.safe_dump(revised)
        remove, rename = shutil.rmtree, Path.rename
        sync, replace_file = os.fsync, os.replace
        def force_cross_device(source, target):
            if phase == "cross_device" and Path(source) == node.private/"incoming-project.yaml" and Path(target) == topic:
                raise OSError(errno.EXDEV,"Different test volumes")
            return replace_file(source,target)
        def during_fsync(fd):
            if phase == "topic_fsync":
                paths = [node.private/"incoming-project.yaml"]
            elif phase == "cross_device":
                paths = topic_root.glob(".cordate-topic-*.tmp")
            else:
                paths = ()
            if any(path.is_file() and os.path.samestat(path.stat(),os.fstat(fd)) for path in paths):
                os._exit(73)
            return sync(fd)
        def before_install(path, target):
            if sys.argv[2] == "swap" and path == node.private/"incoming-config":
                os._exit(73)
            return rename(path, target)
        def interrupted(path, *args, **kwargs):
            directory = Path(path)
            if sys.argv[2] == "cleanup" and directory.parent == node.private and directory.name in ("previous-config","incoming-config"):
                (directory/"agents.yaml").unlink()
                os._exit(73)
            return remove(path,*args,**kwargs)
        with patch("shutil.rmtree",side_effect=interrupted), patch.object(Path,"rename",before_install), \
                patch("os.fsync",side_effect=during_fsync), patch("os.replace",side_effect=force_cross_device):
            await node.publish_config(edits,node.config.version)
asyncio.run(run())
"""
        child = await asyncio.create_subprocess_exec(sys.executable, "-c", worker, str(node.root), phase,
                                                    env={**os.environ, "PYTHONPATH":os.pathsep.join(sys.path)},
                                                    stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)
        try:
            _, diagnostic = await asyncio.wait_for(child.communicate(), 20)
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
        self.assertEqual(73, child.returncode, diagnostic.decode())
        restarted = await self.fixture.start_node(node.root)
        self.assertEqual(1900, restarted.config.project["limits"]["token_limit"])
        self.assertTrue(await restarted.network.probe())
        self.assertFalse((restarted.private/"previous-config").exists())
        self.assertFalse((restarted.private/"incoming-config").exists())
        if phase in ("topic_fsync","cross_device"):
            from cordate.spaces import location
            project,_ = location(restarted.root)
            self.assertEqual("Recovered signed question",restarted.config.problem)
            self.assertFalse((restarted.private/"incoming-project.yaml").exists())
            self.assertFalse((restarted.private/"previous-project.yaml").exists())
            self.assertFalse(list(project.glob(".cordate-topic-*.tmp")))
            for folder in (project,restarted.private):
                self.assertFalse(list(folder.glob(".config-*")))

    async def test_signed_zip_compresses_text_without_changing_file_bytes(self):
        key = SigningKey()
        files = {"assets/text.md":("证明 条件和结论\n"*18000).encode(),"assets/random.bin":os.urandom(4096)}
        bundle,secret = create_publication(files,"test","v",key)
        self.assertLess(len(unb64(bundle["body"]["ciphertext"])),sum(map(len,files.values()))//10)
        decoded,_ = open_publication(bundle,secret,key.public,bundle["body"]["md5"],"test")
        self.assertEqual(files,decoded)

    async def test_restart_can_serve_while_deleting_a_fresh_orphan_and_keeps_a_registered_candidate(self):
        from cordate.network.candidates import PublicationCandidates
        from test_publication_stage_io import WorkGate
        node = self.node
        grant = {"kind":"admit","execution_id":"keep-grant","instance_id":"worker","node_id":"a",
                 "role_id":"researcher","owner":"test","model_admission":{
                     "model":"test","source":"test-controller","selection":"registered_host"}}
        self.assertEqual("committed",(await node.state.submit_control_change(grant))["status"])
        result = await self.publish(2150)
        self.assertEqual("pending",result["status"])
        pending = Path(node.store.pending_publications()[0]["local_candidate_directory"])
        root = pending.parent
        await node.close()
        orphan = root/("candidate_"+"a"*32)
        orphan.mkdir()
        external = self.fixture.root/"real-source"
        external.mkdir()
        (external/"keep.txt").write_text("keep")
        (root/("candidate_"+"b"*32)).symlink_to(external,target_is_directory=True)
        unknown = root/"operator-notes"
        unknown.mkdir()
        gate,remove = WorkGate(),PublicationCandidates._remove
        def slow(path,identity):
            gate.hold();return remove(path,identity)
        with patch.object(PublicationCandidates,"_remove",staticmethod(slow)):
            starting = asyncio.create_task(self.fixture.start_node(node.root))
            try:
                await gate.wait(self)
                reopened = await asyncio.wait_for(starting,2)
                self.assertTrue(await reopened.network.probe())
                self.assertTrue(pending.is_dir())
                self.assertFalse(orphan.exists())
                self.assertEqual([result["operation_id"]],[j["operation_id"] for j in reopened.store.pending_publications()])
                stopping = asyncio.create_task(reopened.close())
                async with asyncio.timeout(2):
                    while not reopened.network._closed: await asyncio.sleep(.005)
                self.assertFalse(stopping.done())
                self.assertIsNotNone(reopened.network._lock_fd)
            finally:
                gate.release.set()
            await asyncio.wait_for(stopping,3)
        self.assertFalse(list(root.glob("candidate_retired_*")))
        self.assertTrue(unknown.is_dir())
        self.assertEqual("keep",(external/"keep.txt").read_text())

    async def test_online_candidate_sweep_rechecks_discovered_identity_age_and_ownership(self):
        from test_publication_stage_io import WorkGate
        n = self.node.network
        root = self.node.private/"publication-candidates";root.mkdir(exist_ok=True)
        registered,pinned,renewed,replaced,unclaimed = [root/f"candidate_{i:032x}" for i in range(5)]
        for path in (registered,pinned,renewed,replaced,unclaimed):
            path.mkdir();os.utime(path,(1,1))
        gate,select = WorkGate(),n._candidates._page
        def slow(*args):
            page=select(*args);gate.hold();return page
        with patch.object(n._candidates,"_page",slow):
            sweep = asyncio.create_task(n._prune_publication_candidates())
            try:
                await gate.wait(self)
                self.node.store.put_local("publication_jobs","late-job",{
                    "phase":"draining","local_candidate_directory":str(registered)})
                n.preparing_candidates.add(pinned)
                os.utime(renewed,None)
                replaced.rename(root/"previous-directory")
                replaced.mkdir();os.utime(replaced,(1,1))
            finally:
                gate.release.set()
            await asyncio.wait_for(sweep,3)
        self.assertTrue(all(p.is_dir() for p in (registered,pinned,renewed,replaced)))
        self.assertFalse(unclaimed.exists())
        n.preparing_candidates.discard(pinned)
        self.node.store.delete_local("publication_jobs","late-job")

    async def test_pending_candidate_survives_cleanup_and_terminal_candidate_is_removed(self):
        node = self.node
        iid = node.runtime.list_instances()[0]["instance_id"]
        spec = await node.runtime.prepare_execution(iid,capabilities={
            **CAPS,"model_admission":{"model":"test","source":"test-controller","selection":"registered_host"}})
        eid = spec["execution_id"]
        self.assertTrue((await node.runtime.report_execution(eid,{"kind":"starting","report_seq":0}))["launch_allowed"])
        await node.runtime.report_execution(eid,{"kind":"started","report_seq":1,"handle":"controlled"})
        receipt = await self.publish(2000)
        self.assertEqual("pending",receipt["status"])
        job = node.store.pending_publications()[0]
        candidate = Path(job["local_candidate_directory"])
        os.utime(candidate,(time.time()-7200,)*2)
        await node.network._prune_publication_candidates()
        self.assertTrue(candidate.is_dir())
        await node.runtime.report_execution(eid,{"kind":"finished","report_seq":2,"reason":"completed",
                                       "ended_confirmed":True,"usage":{"tokens":1,"execution_seconds":1}})
        await node.network._resume_publication()
        self.assertFalse(node.store.pending_publications())
        self.assertFalse(candidate.exists())
        self.assertEqual(2000,node.config.project["limits"]["token_limit"])
        # Invalid edits have no durable job and do not retain an input directory.
        with self.assertRaises(ResearchError):
            await node.publish_config({"agents.yaml":"invalid: ["},node.config.version)
        root = node.private/"publication-candidates"
        self.assertFalse(list(root.glob("candidate_*")))

    async def test_rejected_staging_after_caller_disconnect_retires_candidate(self):
        node = self.node
        network = node.network
        staging = asyncio.Event()
        rpc = network.rpc

        async def wait_for_disconnect(member, method, payload):
            if method == "stage_config":
                staging.set()
                await asyncio.Future()
            return await rpc(member, method, payload)

        with patch.object(network, "rpc", side_effect=wait_for_disconnect):
            publishing = asyncio.create_task(self.publish(2175))
            try:
                await asyncio.wait_for(staging.wait(), 3)
                job, = node.store.pending_publications()
                candidate = Path(job["local_candidate_directory"])
                self.assertEqual("staging", job["phase"])
            finally:
                publishing.cancel()
                await asyncio.gather(publishing, return_exceptions=True)
        self.assertTrue(candidate.is_dir())

        async def reject_staging(member, method, payload):
            if method == "stage_config":
                raise ResearchError("config_mismatch", "Fixture rejected resumed staging")
            return await rpc(member, method, payload)

        with patch.object(network, "rpc", side_effect=reject_staging):
            await network._resume_publication()
        await network._candidates.drain()

        self.assertEqual([], node.store.pending_publications())
        self.assertFalse(candidate.exists())
        self.assertEqual([], list(candidate.parent.glob("candidate_retired_*")))
        receipt = node.store.publication_receipt(job["metadata"]["sha256"])
        self.assertEqual("rejected", receipt["status"])
        self.assertEqual("config_mismatch", receipt["error"]["code"])

    async def test_old_transfer_reclaimed_only_with_verified_durable_duplicate(self):
        node = self.node
        await self.publish(1000)
        first = node.network._publication_transfer()
        first_path = node.store.content_dir/("publication-"+first["sha256"])
        original = first_path.read_bytes()
        self.assertFalse(node.network._publications.discard_transfer(first["sha256"]))
        self.assertTrue(first_path.exists())
        self.assertEqual("committed",(await self.publish(2000))["status"])
        os.utime(first_path,(time.time()-7200,)*2)
        with patch.object(node.network._publications,"current",side_effect=AssertionError("pending transfers cannot be reclaimed")):
            node.store.put_local("publication_jobs","pending-test",{"phase":"staging","transfer":first})
            try:
                node.network._next_cache_sweep = 0
                await node.network._prune_transfer_cache()
                self.assertTrue(first_path.exists())
            finally:
                node.store.delete_local("publication_jobs","pending-test")
        node.network._next_cache_sweep = 0
        await node.network._prune_transfer_cache()
        self.assertFalse(first_path.exists())
        rebuilt = node.network._read_chunk("publications",{**first,"size":len(original)})
        self.assertEqual(original,unb64(rebuilt["data"]))
        self.assertTrue(first_path.exists())
        self.assertLess(time.time()-first_path.stat().st_mtime,60)
        # An arbitrary external source must not be treated as a generated candidate.
        external = self.fixture.root/"candidate_0123456789abcdef0123456789abcdef"
        external.mkdir()
        node.network.release_publication_candidate(external)
        self.assertTrue(external.is_dir())

    async def test_transfer_sweep_batches_directory_names_and_cleanup_candidates(self):
        directory = self.node.store.content_dir
        visited = 0

        def entries():
            nonlocal visited
            for index in range(4096):
                visited += 1
                name = f"{index:064x}"
                yield SimpleNamespace(name=name, path=str(directory / name))
            for index in range(257):
                visited += 1
                name = f"download-{index:064x}"
                yield SimpleNamespace(name=name, path=str(directory / name))

        with patch("cordate.network.node.os.scandir", return_value=nullcontext(entries())):
            batches = self.node.network._transfer_file_batches(False)
            self.assertEqual([], next(batches))
            self.assertEqual(4096, visited)
            self.assertEqual(256, len(next(batches)))
            self.assertEqual(4353, visited)
            self.assertEqual([directory / f"download-{256:064x}"], next(batches))
            self.assertEqual([], list(batches))

    async def test_reopen_discards_scratch_baselines_from_an_exited_process(self):
        node = self.node
        directory = node.store.content_dir
        live = directory / "publication-baseline-live0000"
        live.mkdir()
        (live / "submitted").write_bytes(b"in-progress baseline")
        partial = directory / ("download-" + "b" * 64)
        partial.write_bytes(b"resumable download")
        unrelated = directory / "publication-baseline-kept-not-reserved"
        unrelated.mkdir()
        linked = directory / "publication-baseline-link0000"
        linked.symlink_to(unrelated, target_is_directory=True)
        node.network._next_cache_sweep = 0
        await node.network._prune_transfer_cache()
        self.assertTrue((live / "submitted").is_file())
        shutil.rmtree(live)
        await node.close()

        script = """
import os
from pathlib import Path
import sys
import tempfile
baseline = tempfile.TemporaryDirectory(prefix="publication-baseline-", dir=sys.argv[1])
(Path(baseline.name) / "submitted").write_bytes(b"incomplete reconstructed baseline")
os._exit(17)
"""
        process = await asyncio.create_subprocess_exec(sys.executable, "-c", script, str(directory))
        self.assertEqual(17, await asyncio.wait_for(process.wait(), 5))
        abandoned, = [path for path in directory.glob("publication-baseline-*") if path not in (linked, unrelated)]
        self.assertTrue((abandoned / "submitted").is_file())
        await self.fixture.start_node(node.root)
        self.assertFalse(abandoned.exists())
        self.assertEqual(b"resumable download", partial.read_bytes())
        self.assertTrue(unrelated.is_dir())
        self.assertTrue(linked.is_symlink())

    async def test_reopen_recovers_publication_cache_files_at_each_crash_boundary(self):
        node = self.node
        directory, database = node.store.content_dir, node.store.path
        unmarked = directory / ("publication-" + "c" * 64)
        unmarked.write_bytes(b"preserve unmarked legacy file")
        os.utime(unmarked, (0, 0))
        legacy = directory / ".config-legacy00"
        legacy.write_bytes(b"old abandoned publication scratch")
        ordinary = directory / ".config-keep.md"
        ordinary.write_bytes(b"ordinary file")
        linked = directory / ".config-link0000"
        linked.symlink_to(ordinary)
        await node.close()

        script = """
import os
from pathlib import Path
import sys
from cordate.config import sources
from cordate.network import SigningKey, create_publication
from cordate.network.publication import PublicationCache
from cordate.state import SQLiteStore
from cordate.util import canonical_json, digest
store = SQLiteStore(sys.argv[1])
phase = sys.argv[2]
cache = PublicationCache(store)
bundle, _ = create_publication({"assets/fixture.txt": phase.encode()}, "disk", "fixture", SigningKey())
sha = digest(canonical_json(bundle).encode())
print(sha, flush=True)
if phase == "before_rename":
    replace = sources.os.replace
    def interrupted(source, target, *args, **kwargs):
        if Path(target).name == "publication-" + sha:
            os._exit(17)
        return replace(source, target, *args, **kwargs)
    sources.os.replace = interrupted
else:
    register = cache._register
    def interrupted(ref, source):
        if phase in {"before_commit", "after_registration"}:
            register(ref, source)
        os._exit(17)
    cache._register = interrupted
if phase == "before_commit":
    with store.transaction():
        cache.write(bundle)
else:
    cache.write(bundle)
"""
        targets = []
        for phase in ("before_rename", "before_registration", "before_commit", "after_registration"):
            process = await asyncio.create_subprocess_exec(sys.executable, "-c", script, str(database), phase,
                                                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(process.communicate(), 5)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.communicate()
            self.assertEqual(17, process.returncode, err.decode())
            targets.append(directory / ("publication-" + out.decode().strip()))
        pending, unregistered, uncommitted, registered = targets
        self.assertFalse(pending.exists())
        self.assertTrue(unregistered.is_file())
        self.assertTrue(uncommitted.is_file())
        expected = registered.read_bytes()
        scratch, = set(directory.glob(".config-*")) - {legacy, ordinary, linked}

        active = await self.fixture.start_node(node.root)
        self.assertFalse(scratch.exists())
        self.assertFalse(legacy.exists())
        self.assertFalse(unregistered.exists())
        self.assertFalse(uncommitted.exists())
        self.assertEqual([], list(directory.glob(".publication-installing-*")))
        retained = active.network._publications.read_path(registered.name.removeprefix("publication-"))
        self.assertEqual(expected, retained.read_bytes())
        self.assertEqual(b"preserve unmarked legacy file", unmarked.read_bytes())
        self.assertEqual(b"ordinary file", ordinary.read_bytes())
        self.assertTrue(linked.is_symlink())

    async def test_failed_cleanup_keeps_terminal_receipt_and_can_retry(self):
        node = self.node
        remove = shutil.rmtree
        def temporarily_busy(path,*args,**kwargs):
            if Path(path).parent.name=="publication-candidates":
                raise OSError("fixture directory temporarily busy")
            return remove(path,*args,**kwargs)
        with patch("cordate.network.node.shutil.rmtree",side_effect=temporarily_busy):
            with self.assertLogs("cordate.network.node",level="WARNING"):
                receipt = await self.publish(2000)
                await node.network._candidates.drain()
        self.assertEqual("committed",receipt["status"])
        self.assertEqual(2000,node.config.project["limits"]["token_limit"])
        folder = next((node.private/"publication-candidates").glob("candidate_*"))
        head = node.network._head_summary()
        self.assertTrue(node.network.release_publication_candidate(folder))
        self.assertFalse(folder.exists())
        self.assertEqual(head,node.network._head_summary())
        self.assertEqual(receipt,node.store.operation_receipt(receipt["operation_id"]))

    async def test_invalid_edit_does_not_create_a_permanent_base_snapshot(self):
        node = self.node
        root = node.root/".cordate/config-snapshots"
        before = set(root.iterdir()) if root.exists() else set()
        for _ in range(3):
            with self.assertRaises(ResearchError):
                await node.publish_config({"agents.yaml":"invalid: ["},node.config.version)
        after = set(root.iterdir()) if root.exists() else set()
        self.assertEqual(before,after)
