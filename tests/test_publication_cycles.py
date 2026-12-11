"""Repeated publication and in-flight writes use the configuration that is actually active."""
import asyncio
import copy
import os
import unittest
from unittest.mock import patch

import yaml
import test_attachment_config_races as fixtures
from cordate.errors import ResearchError


class PublicationCycleTests(unittest.IsolatedAsyncioTestCase):
    def documents(self, node):
        original = node.config._files["agents.yaml"].decode()
        alternate = node.config.source_document("agents.yaml")
        alternate["project"]["network"]["mode"] = "decentralized"
        return original, yaml.safe_dump(alternate, allow_unicode=True, sort_keys=False)

    async def publish(self, node, other, text):
        result = await node.publish_config({"agents.yaml":text}, node.config.version)
        self.assertEqual("committed",result["status"])
        self.assertTrue(await node.network.probe())
        self.assertTrue(await other.network.probe())
        return result

    async def test_republish_saved_relative_documents_issues_new_receipts_and_preserves_connections(self):
        async with fixtures.AttachmentConfigRaceTests().nodes() as (a,b):
            original, alternate = self.documents(a)
            initial = a.state.common_version
            previous = a.network._head_summary()
            receipts = {}
            versions = {}
            files = [(n.store.path.stat().st_ino,n.network.key.public) for n in (a,b)]
            for mode, document in [("decentralized",alternate),("centralized",original)]*3:
                result = await self.publish(a,b,document)
                op = result["operation_id"]
                self.assertNotIn(op,receipts)
                receipts[op] = result
                self.assertEqual((mode,mode),(a.network.mode,b.network.mode))
                self.assertEqual(a.state.common_version,b.state.common_version)
                self.assertEqual(versions.setdefault(mode,a.state.common_version),a.state.common_version)
                head = a.network._head_summary()
                self.assertGreater(head["position"],previous["position"])
                self.assertEqual(head,b.network._head_summary())
                previous = head
            self.assertEqual(initial,a.state.common_version)
            for node in (a,b):
                self.assertTrue(all(node.store.operation_receipt(op)==receipt for op,receipt in receipts.items()))
            self.assertEqual(files,[(n.store.path.stat().st_ino,n.network.key.public) for n in (a,b)])

            # The joiner can also resave its equivalent, originally relative connection paths locally.
            local = b.config.source_document("agents.yaml")
            for field in ("join_info_file","endpoint_key_ref"):
                local["deployment"]["network"][field] = os.path.relpath(b.config.deployment["network"][field],b.config.root)
            await b.edit_config({"agents.yaml":yaml.safe_dump(local)},b.config.version)
            self.assertEqual(initial,b.state.common_version)
            self.assertTrue(await b.network.probe())
            desired = yaml.safe_load(alternate)
            alias = a.config.root/"other-key-name"
            try:
                alias.symlink_to(a.network.key_path)
            except OSError:
                pass  # Creating a file symlink can require extra privileges on Windows.
            for field in ("endpoint_key_ref","join_info_file","state_directory","iroh"):
                with self.subTest(field=field):
                    bad = copy.deepcopy(desired)
                    network = bad["deployment"].setdefault("network",{})
                    if field == "state_directory":
                        bad["deployment"][field] = "other-db"
                    elif field == "iroh":
                        network.setdefault("iroh",{})["bind_addr"] = "127.0.0.1:45711"
                    elif field == "endpoint_key_ref":
                        network[field] = alias.name
                    else:
                        network[field] = "other-file"
                    with self.assertRaises(ResearchError) as exc:
                        await a.publish_config({"agents.yaml":yaml.safe_dump(bad)},a.config.version)
                    self.assertEqual("restart_required",exc.exception.code)
            self.assertEqual(previous,a.network._head_summary())

    async def test_restored_configuration_restarts_file_before_taking_the_ordering_lock(self):
        async with fixtures.AttachmentConfigRaceTests().nodes() as (a,b):
            original, alternate = self.documents(a)
            version = a.state.common_version
            actor = b.operator()
            ref = b.state.import_content(b"appendix from original configuration","text/plain",actor)
            args = {"material":"notes","entry":{"domain":{"body":"original write"},"content_ref":ref}}
            wire = a.network.rpc_contact
            entered, cancelled, clean, again, release = (asyncio.Event() for _ in range(5))
            offsets = []
            async def wait_for_chunk(peer,contact,method,payload):
                if method == "content_chunk" and payload["sha256"] == ref["sha256"]:
                    offsets.append(payload["offset"])
                    if not entered.is_set():
                        entered.set()
                        try:
                            await release.wait()
                        except asyncio.CancelledError:
                            cancelled.set()
                            await clean.wait()
                            raise
                    else:
                        again.set()
                        await release.wait()
                return await wire(peer,contact,method,payload)
            with patch.object(a.network,"rpc_contact",wait_for_chunk):
                submit = asyncio.create_task(b.state.call("append",args,actor,"in-flight"))
                try:
                    await asyncio.wait_for(entered.wait(),3)
                    await self.publish(a,b,alternate)
                    await asyncio.wait_for(cancelled.wait(),3)
                    await self.publish(a,b,original)
                    self.assertEqual(version,a.state.common_version)
                    self.assertFalse(submit.done())
                    clean.set()
                    await asyncio.wait_for(again.wait(),3)
                    independent = await asyncio.wait_for(a.state.call("append",{"material":"notes",
                        "entry":{"domain":{"body":"parallel write"}}},a.operator(),"independent"),2)
                    self.assertEqual("committed",independent["status"])
                finally:
                    clean.set()
                    release.set()
                    completed = await asyncio.wait_for(submit,3)
            self.assertEqual("committed",completed["status"])
            self.assertEqual([0,0],offsets)
            self.assertEqual(completed,a.store.operation_receipt("in-flight"))
            self.assertEqual(completed,b.store.operation_receipt("in-flight"))

    async def test_settled_relay_returns_original_receipt_after_policy_is_withdrawn(self):
        async with fixtures.AttachmentConfigRaceTests().nodes(signed=True,relay=True) as (a,b,c):
            receipt = await b.state.call("append",{"material":"notes","entry":{"domain":{"body":"known note"}}},
                                         b.operator(),"known")
            self.assertEqual("committed",receipt["status"])
            cmd = b.store.operation("known")["command"]
            self.assertIn("author_proof",cmd)
            schema = a.config.source_document("states/notes.yaml")
            schema["offline_append"] = False
            await a.publish_config({"states/notes.yaml":yaml.safe_dump(schema)},a.config.version)
            self.assertFalse(c.state.config.states["notes"]["offline_append"])
            head = a.network._head_summary()
            retried = await c.network.rpc("a","submit",{"command":cmd,"operation_id":"known"})
            self.assertEqual(receipt,retried)
            self.assertEqual(head,a.network._head_summary())

    async def test_signed_append_can_continue_from_an_unsigned_edits_prefix_after_publication(self):
        f = fixtures.AttachmentConfigRaceTests()
        async with f.nodes(signed=True) as (a,b):
            from cordate.network.node import CHUNK
            seed = await a.state.call("append",{"material":"notes","entry":{"domain":{"body":"seed"}}},a.operator(),"seed")
            rid, = seed["result"]["record_ids"]
            data = b"f"*(2*CHUNK+15)
            ref = b.state.import_content(data,"application/octet-stream",b.operator())
            entry = {"domain":{"body":"with file"},"content_ref":ref}
            args = {"material":"notes","id":rid,"expected_revision":1,"replacement":entry}
            held, retired, resumed, release = (asyncio.Event() for _ in range(4))
            reads = []
            rpc = a.network.rpc_contact
            async def files(peer,contact,method,payload):
                if method == "content_chunk" and payload["sha256"] == ref["sha256"]:
                    offset = payload["offset"]
                    reads.append(offset)
                    if offset == CHUNK:
                        if not held.is_set():
                            held.set()
                            try:
                                await release.wait()
                            except asyncio.CancelledError:
                                retired.set()
                                raise
                        else:
                            resumed.set()
                            await release.wait()
                return await rpc(peer,contact,method,payload)
            with patch.object(a.network,"rpc_contact",files):
                stale = asyncio.create_task(b.state.call("replace",args,b.operator(),"unsigned"))
                valid = None
                try:
                    await asyncio.wait_for(held.wait(),3)
                    valid = asyncio.create_task(b.state.call("append",{"material":"notes","entry":entry},b.operator(),"signed"))
                    async with asyncio.timeout(3):
                        while a.store.operation("signed") is None:
                            await asyncio.sleep(.005)
                    await f.publish(a)
                    await asyncio.wait_for(retired.wait(),3)
                    await asyncio.wait_for(resumed.wait(),3)
                    outcome = await asyncio.wait_for(stale,3)
                    self.assertEqual("config_mismatch",outcome["error"]["details"][0]["code"])
                    self.assertFalse(valid.done())
                    self.assertEqual(CHUNK,(a.store.content_dir/("download-"+ref["sha256"])).stat().st_size)
                finally:
                    release.set()
                    await asyncio.gather(stale, *([valid] if valid is not None else []), return_exceptions=True)
                self.assertEqual("committed",valid.result()["status"])
                self.assertEqual([0,CHUNK,CHUNK,2*CHUNK],reads)
            for node in (a,b):
                self.assertEqual(outcome,node.store.operation_receipt("unsigned"))
                self.assertEqual(valid.result(),node.store.operation_receipt("signed"))
                self.assertEqual(data,(node.store.content_dir/ref["sha256"]).read_bytes())

    async def test_delayed_legacy_deferral_does_not_start_a_new_backoff_after_reenable(self):
        async with fixtures.AttachmentConfigRaceTests().nodes(signed=True,relay=True) as (a,b,c):
            a.network.transport.blocked.update((b.network.key.public,c.network.key.public))
            self.assertFalse(await b.network.probe())
            saved = await b.state.call("append",{"material":"notes","entry":{"domain":{"body":"temporarily held"}}},
                                       b.operator(),"queued")
            self.assertEqual("saved_locally",saved["status"])
            self.assertFalse(await c.network.probe())
            cmd = c.store.operation("queued")["command"]
            flush = c.network.committer.flush_outbox
            arrived, release = asyncio.Event(), asyncio.Event()
            original = a.config._files["states/notes.yaml"].decode()
            old_version = a.state.common_version
            schema = a.config.source_document("states/notes.yaml")
            schema["offline_append"] = False
            rpc = c.network.rpc
            async def hold_error(member, method, payload):
                try:
                    return await rpc(member,method,payload)
                except ResearchError as exc:
                    if method != "submit" or exc.code != "invalid_author_proof":
                        raise
                    arrived.set()
                    await release.wait()
                    raise ResearchError(exc.code,exc.message,{"deferred_draft":"queued"}) from exc
            with patch.object(b.network.committer,"flush_outbox",return_value=None), \
                 patch.object(c.network.committer,"flush_outbox",return_value=None):
                a.network.transport.blocked.clear()
                for node in (b,c):
                    self.assertTrue(await node.network.probe())
                await a.publish_config({"states/notes.yaml":yaml.safe_dump(schema)},a.config.version)
                self.assertTrue(await c.network.probe())
                with patch.object(c.network,"rpc",hold_error):
                    sending = asyncio.create_task(flush())
                    try:
                        await asyncio.wait_for(arrived.wait(),3)
                        await a.publish_config({"states/notes.yaml":original},a.config.version)
                        self.assertEqual(old_version,c.state.common_version)
                    finally:
                        release.set()
                        await asyncio.wait_for(sending,3)
                self.assertIsNone(a.store.operation_receipt("queued"))
                self.assertEqual("invalid_author_proof",c.store.get_local("network_outbox","queued")["last_deferred_code"])
                self.assertTrue(await c.network.probe())
                await flush()
                receipt = a.store.operation_receipt("queued")
                self.assertEqual("committed",receipt["status"])
                self.assertEqual(receipt,c.store.operation_receipt("queued"))
                self.assertEqual(cmd,c.store.operation("queued")["command"])
