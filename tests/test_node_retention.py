import asyncio
import gc
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import weakref
import yaml

import test_node_network as assembled
from test_runtime import CAPS
from cordate.app import Node
from cordate.errors import ResearchError
from cordate.scaffold import initialize_project


class NodeSnapshotRetentionTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_runtime_watcher_releases_the_reconciled_configuration(self):
        reconciled = asyncio.Event()

        class OneReconcileNode(Node):
            async def _watch(self, requested):
                requested.set()
                await self._stop.wait()

            def _prune_config_snapshots(self):
                super()._prune_config_snapshots()
                reconciled.set()

        with tempfile.TemporaryDirectory() as temporary:
            cfg = initialize_project(Path(temporary) / "topic", template="blank", model="test-model")
            node = await OneReconcileNode(cfg.root, auto_drive=False).start()
            try:
                original = weakref.ref(node.config)
                original_version = node.config.version
                await asyncio.wait_for(reconciled.wait(), 3)
                await node.edit_config({"assets/snapshot.txt": "Updated reference."}, original_version)
                node._prune_config_snapshots()
                self.assertEqual({node.config.version}, set(node._config_snapshots))
                gc.collect()
                self.assertIsNone(original())
            finally:
                await node.close()

    async def test_hot_reload_keeps_original_assets_until_execution_exits(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = initialize_project(Path(temporary) / "topic", template="blank", model="test-model")
            node = await Node(config.root, auto_drive=False).start()
            try:
                role = node.config.source_document("characters/researcher.yaml")
                asset = "assets/context.txt"
                role["reference_assets"] = [asset]
                old_text = "Original reference."
                await node.edit_config({"characters/researcher.yaml": yaml.safe_dump(role),
                                        asset: old_text}, node.config.version)
                original_version = node.config.version
                instance = node.runtime.list_instances()[0]
                spec = await node.runtime.prepare_execution(instance["instance_id"], capabilities=CAPS)
                eid = spec["execution_id"]
                await node.runtime.report_execution(eid, {"kind":"starting", "report_seq":0})
                await node.runtime.report_execution(eid, {"kind":"started", "report_seq":1, "handle":"test:reference"})
                await node.edit_config({asset: "Revised reference."}, original_version)

                with patch.object(node.store, "scheduling_instances") as instances, patch.object(node.store, "execution_record") as executions:
                    node._prune_config_snapshots()
                instances.assert_not_called()
                executions.assert_not_called()
                self.assertEqual({original_version, node.config.version}, set(node._config_snapshots))
                context = SimpleNamespace(checkpoint=AsyncMock(), identity=SimpleNamespace(execution_id=eid))
                self.assertEqual(old_text, (await node._read_asset({"path":asset}, context))["text"])
                self.assertEqual("Revised reference.", node.config.read_text(asset))

                result = await node.runtime.report_execution(eid, {
                    "kind":"finished", "report_seq":2, "reason":"completed", "ended_confirmed":True,
                    "usage":{"tokens":0, "execution_seconds":0},
                })
                self.assertEqual("finished", result["status"])
                node._prune_config_snapshots()
                self.assertEqual({node.config.version}, set(node._config_snapshots))
            finally:
                await node.close()

    async def test_snapshot_cleanup_checks_live_links_before_evicting_any_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            cfg = initialize_project(Path(temporary) / "topic", template="blank", model="test-model")
            node = await Node(cfg.root, auto_drive=False).start()
            try:
                node._config_snapshots.update({"unclaimed":cfg, "terminal":cfg, "live":cfg})
                for key, state in (("discarded", "rejected"), ("used", "finished"), ("unknown", "unknown")):
                    # A closed instance can still carry a live reference until recovery settles it.
                    node.store.put_local("instances", key, {"status":"closed", "current_execution":key})
                    node.store.put_local("executions", key, {"status":state, "spec":{
                        "config_version":"live" if key == "unknown" else "terminal"}})
                node.store.put_local("executions", "unclaimed", {"status":"running", "spec":{"config_version":"unclaimed"}})
                node.store.put_local("instances", "dangling", {"status":"closed", "current_execution":"missing"})
                before = dict(node._config_snapshots)
                with self.assertRaises(ResearchError) as error:
                    node._prune_config_snapshots()
                self.assertEqual("not_found", error.exception.code)
                self.assertEqual(before, node._config_snapshots)

                node.store.delete_local("instances", "dangling")
                node._prune_config_snapshots()
                self.assertEqual({node.config.version, "live"}, set(node._config_snapshots))
            finally:
                await node.close()

    async def test_published_config_cache_is_bounded_and_old_receipts_reload(self):
        fixture=assembled.NodeNetworkTests()
        await fixture.asyncSetUp()
        self.addAsyncCleanup(fixture.asyncTearDown)
        cfg=initialize_project(fixture.root/"topic",template="blank",node_id="a",project_id="retention",
                               model="test",lan=True)
        node=await fixture.start_node(cfg.root)
        first_sha=None
        first_version=None
        old=[]
        for i in range(6):
            raw=node.config.source_document("agents.yaml")
            raw.setdefault("project",{}).setdefault("limits",{})["token_limit"]=1000+i
            receipt=await node.publish_config({"agents.yaml":yaml.safe_dump(raw,sort_keys=False),
                       "assets/sample.txt":str(i)+"\n"+"sample"*20000},node.config.version)
            self.assertEqual("committed",receipt["status"],receipt)
            node._prune_config_snapshots()
            sha=node.store.get_shared("config_publication")["sha256"]
            if first_sha is None:
                first_sha=sha
                first_version=node.network._load_staged_config(sha).version
            old.append(weakref.ref(node.config))
            self.assertLessEqual(len(node.network._staged_configs),2)
        gc.collect()
        self.assertFalse(node.network._publication_local_choices)
        self.assertEqual(1,sum(ref() is not None for ref in old))
        self.assertNotIn(first_sha,node.network._staged_configs)
        recovered=node.network._load_staged_config(first_sha)
        self.assertEqual(first_version,recovered.version)
        self.assertTrue(recovered.read_text("assets/sample.txt").startswith("0\n"))
        self.assertLessEqual(len(node.network._staged_configs),2)
        await node.close()
        self.assertFalse(node._config_snapshots)
        self.assertFalse(node.network._staged_configs)
