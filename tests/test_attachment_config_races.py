"""Only an effective common configuration can retire an otherwise valid in-flight attachment."""
import asyncio
from contextlib import asynccontextmanager
import unittest
from unittest.mock import patch

import yaml
import test_node_network as fixtures
from cordate.config.sources import local_directory
from cordate.network import MemoryTransport, SigningKey
from cordate.scaffold import initialize_project, join_project, write_private_json
from test_content_access import access_rows


class AttachmentConfigRaceTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def nodes(self, *, signed=False, relay=False):
        f = fixtures.NodeNetworkTests()
        await f.asyncSetUp()
        registry = {}
        class LoopbackTransport(MemoryTransport):
            def __init__(self, secret, settings):
                super().__init__(SigningKey(secret).public, registry)
        try:
            with patch("cordate.network.node.IrohTransport",LoopbackTransport):
                cfg = initialize_project(f.root/"a",template="blank",lan=True,model="test",node_id="a")
                if relay:
                    doc = cfg.source_document("agents.yaml")
                    doc["project"]["network"]["mode"] = "decentralized"
                    f.write_project(cfg.root,doc)
                if signed:
                    path = local_directory(cfg.root)/"states"/"notes.yaml"
                    schema = yaml.safe_load(path.read_text())
                    schema["offline_append"] = True
                    path.write_text(yaml.safe_dump(schema,allow_unicode=True))
                a = await f.start_node(cfg.root)
                nodes = [a]
                for name in (("b","c") if relay else ("b",)):
                    invite = write_private_json(f.root/(name+".json"),a.network.join_info(node_id=name,include_publication=True))
                    cfg = join_project(invite,f.root/name,node_id=name,execution_source="host",lan=True)
                    nodes.append(await f.start_node(cfg.root))
                await f.wait_ready(*nodes)
                yield tuple(nodes)
        finally:
            await f.asyncTearDown()

    async def publish(self, node):
        doc = node.config.source_document("agents.yaml")
        doc.setdefault("project",{}).setdefault("limits",{})["token_limit"] = 54321
        result = await node.publish_config({"agents.yaml":yaml.safe_dump(doc,allow_unicode=True)},node.config.version)
        self.assertEqual("committed",result["status"],result)
        return result

    @staticmethod
    def entry(text, ref=None):
        result = {"domain":{"body":text}}
        if ref is not None:
            result["content_ref"] = ref
        return result

    async def test_unsigned_append_and_replacements_get_config_receipt_before_blocked_transfer_finishes(self):
        for kind in ("append","supplied-replace","inherited-patch"):
            with self.subTest(kind=kind):
                async with self.nodes() as (a,b):
                    old_version = a.state.common_version
                    inherited = kind == "inherited-patch"
                    writer = a if inherited else b
                    actor = writer.operator()
                    ref = writer.state.import_content(b"pending evidence","text/plain",actor)
                    tool, args = "append", {"material":"notes","entry":self.entry("observation",ref)}
                    if kind != "append":
                        source = await a.state.call("append",{"material":"notes","entry":self.entry(
                            "original",ref if inherited else None)},a.operator(),"initial")
                        rid, = source["result"]["record_ids"]
                        tool, args = "replace", {"material":"notes","id":rid,"expected_revision":1}
                        if inherited:
                            (a.store.content_dir/ref["sha256"]).unlink()
                            args["patch"] = {"domain":{"body":"new interpretation"}}
                        else:
                            args["replacement"] = self.entry("replacement evidence",ref)
                    grants = [access_rows(node.store) for node in (a,b)]
                    held, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
                    wire, offsets = a.network.rpc_contact, []
                    async def wait_for_file(peer,contact,method,payload):
                        if method == "content_chunk" and payload["sha256"] == ref["sha256"]:
                            self.assertEqual("b",peer)
                            offsets.append(payload["offset"])
                            held.set()
                            try:
                                await release.wait()
                            except asyncio.CancelledError:
                                stopped.set()
                                raise
                        return await wire(peer,contact,method,payload)
                    with patch.object(a.network,"rpc_contact",wait_for_file):
                        task = asyncio.create_task(writer.state.call(tool,args,actor,"pending"))
                        try:
                            await asyncio.wait_for(held.wait(),3)
                            self.assertNotIn("author_proof",writer.store.operation("pending")["command"])
                            await asyncio.wait_for(self.publish(a),5)
                            self.assertNotEqual(old_version,a.state.common_version)
                            self.assertEqual(a.state.common_version,b.state.common_version)
                            done,_ = await asyncio.wait((task,),timeout=2)
                            self.assertTrue(done,"The published version must retire the old transfer")
                            self.assertTrue(stopped.is_set())
                            receipt = task.result()
                            self.assertEqual("rejected",receipt["status"])
                            self.assertEqual("config_mismatch",receipt["error"]["details"][0]["code"])
                            self.assertEqual(receipt,writer.store.operation_receipt("pending"))
                            if b.store.operation_receipt("pending") is None:
                                # A replica activating a publication can miss a live decision and recover on its next probe.
                                self.assertTrue(await b.network.probe(wait_for_outbox=False))
                            self.assertEqual(receipt,b.store.operation_receipt("pending"))
                        finally:
                            release.set()
                            result = await asyncio.wait_for(task,3)
                        self.assertEqual("rejected",result["status"])
                        self.assertEqual("config_mismatch",result["error"]["details"][0]["code"])
                        self.assertEqual(result,await writer.state.call(tool,args,actor,"pending"))
                    self.assertEqual([0],offsets)
                    self.assertFalse((a.store.content_dir/ref["sha256"]).exists())
                    for node, original_grants in zip((a,b),grants):
                        self.assertEqual(result,node.store.operation_receipt("pending"))
                        self.assertEqual(old_version,node.store.operation("pending")["command"]["common_version"])
                        self.assertEqual(original_grants,access_rows(node.store))

    async def test_local_edit_and_prepared_but_unpublished_common_config_do_not_cancel_the_file(self):
        async with self.nodes() as (a,b):
            common = a.state.common_version
            actor = b.operator()
            data = b"valid under the current shared configuration"
            ref = b.state.import_content(data,"text/plain",actor)
            args = {"material":"notes","entry":self.entry("in progress",ref)}
            held, file_release, staged, stage_release = (asyncio.Event() for _ in range(4))
            lost = asyncio.Event()
            wire, rpc, reads = a.network.rpc_contact, a.network.rpc, []
            async def wait_for_file(peer,contact,method,payload):
                if method == "content_chunk" and payload["sha256"] == ref["sha256"]:
                    reads.append(payload["offset"])
                    held.set()
                    try:
                        await file_release.wait()
                    except asyncio.CancelledError:
                        lost.set()
                        raise
                return await wire(peer,contact,method,payload)
            async def delay_ack(peer,method,payload):
                result = await rpc(peer,method,payload)
                if peer == "b" and method == "stage_config":
                    staged.set()
                    await stage_release.wait()
                return result
            with patch.object(a.network,"rpc_contact",wait_for_file),patch.object(a.network,"rpc",delay_ack):
                pending = asyncio.create_task(b.state.call("append",args,actor,"valid"))
                publication = None
                try:
                    await asyncio.wait_for(held.wait(),3)
                    doc = a.config.source_document("agents.yaml")
                    doc["deployment"]["defaults"]["model"] = "local-model"
                    local_version = a.config.version
                    await a.edit_config({"agents.yaml":yaml.safe_dump(doc,allow_unicode=True)},local_version)
                    self.assertNotEqual(local_version,a.config.version)
                    self.assertEqual(common,a.state.common_version)
                    publication = asyncio.create_task(self.publish(a))
                    await asyncio.wait_for(staged.wait(),3)
                    for node in (a,b):
                        self.assertEqual(common,node.state.common_version)
                        self.assertTrue(any(row["metadata"]["common_version"] != common for row
                                            in node.store.list_local("staged_publications").values()))
                    self.assertFalse(pending.done())
                    self.assertFalse(lost.is_set())
                    file_release.set()
                    result = await asyncio.wait_for(pending,3)
                    self.assertEqual("committed",result["status"])
                    self.assertEqual(common,a.state.common_version)
                finally:
                    file_release.set()
                    stage_release.set()
                    await asyncio.wait_for(asyncio.gather(pending,*([publication] if publication is not None else [])),5)
            self.assertFalse(lost.is_set())
            self.assertEqual([0],reads)
            self.assertNotEqual(common,a.state.common_version)
            for node in (a,b):
                self.assertEqual(a.state.common_version,node.state.common_version)
                self.assertEqual(data,(node.store.content_dir/ref["sha256"]).read_bytes())
                self.assertEqual(result,node.store.operation_receipt("valid"))

    async def test_signed_offline_draft_in_flight_under_a_still_permitted_material_keeps_its_operation(self):
        async with self.nodes(signed=True) as (a,b):
            old_version = b.state.common_version
            actor = b.operator()
            data = b"signed offline observation"
            ref = b.state.import_content(data,"text/plain",actor)
            args = {"material":"notes","entry":self.entry("offline result",ref)}
            a.network.transport.blocked.add(b.network.key.public)
            self.assertFalse(await b.network.probe())
            saved = await b.state.call("append",args,actor,"signed")
            self.assertEqual("saved_locally",saved["status"])
            original = b.store.operation("signed")["command"]
            self.assertIn("author_proof",original)
            self.assertEqual(old_version,original["common_version"])
            a.network.transport.blocked.clear()
            held, release, lost = asyncio.Event(), asyncio.Event(), asyncio.Event()
            wire, reads = a.network.rpc_contact, []
            async def transfer(peer,contact,method,payload):
                if method == "content_chunk" and payload["sha256"] == ref["sha256"]:
                    reads.append(payload["offset"])
                    held.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        lost.set()
                        raise
                return await wire(peer,contact,method,payload)
            with patch.object(a.network,"rpc_contact",transfer):
                pending = asyncio.create_task(b.state.call("append",args,actor,"signed"))
                try:
                    await asyncio.wait_for(held.wait(),3)
                    self.assertTrue(await b.network.probe(wait_for_outbox=False))
                    await asyncio.wait_for(self.publish(a),5)
                    self.assertNotEqual(old_version,a.state.common_version)
                    self.assertEqual(a.state.common_version,b.state.common_version)
                    self.assertFalse(pending.done())
                    self.assertFalse(lost.is_set())
                finally:
                    release.set()
                    receipt = await asyncio.wait_for(pending,3)
                self.assertEqual("committed",receipt["status"])
                self.assertEqual([saved["record_id"]],receipt["result"]["record_ids"])
                self.assertEqual(receipt,await b.state.call("append",args,actor,"signed"))
            self.assertEqual([0],reads)
            for node in (a,b):
                self.assertEqual(original,node.store.operation("signed")["command"])
                self.assertEqual(receipt,node.store.operation_receipt("signed"))
                self.assertEqual(data,(node.store.content_dir/ref["sha256"]).read_bytes())
                self.assertEqual(1,len(node.store.list_records("notes")))
                self.assertFalse(node.store.list_local("network_outbox"))

    async def test_retry_of_queued_draft_shares_sender_after_offline_append_is_disabled(self):
        async with self.nodes(signed=True) as (a,b):
            a.network.transport.blocked.add(b.network.key.public)
            self.assertFalse(await b.network.probe())
            args = {"material":"notes","entry":self.entry("queued before the policy change")}
            actor = b.operator()
            saved = await b.state.call("append",args,actor,"queued")
            self.assertEqual("saved_locally",saved["status"])
            original = b.store.operation("queued")["command"]

            with patch.object(b.network,"_start_outbox",return_value=None):
                a.network.transport.blocked.clear()
                self.assertTrue(await b.network.probe())
                schema = a.config.source_document("states/notes.yaml")
                schema["offline_append"] = False
                publication = await a.publish_config({"states/notes.yaml":yaml.safe_dump(schema)},a.config.version)
                self.assertEqual("committed",publication["status"],publication)
                self.assertTrue(await b.network.probe())
            self.assertFalse(b.config.states["notes"]["offline_append"])
            self.assertEqual(a.state.common_version,b.state.common_version)

            entered, release = asyncio.Event(), asyncio.Event()
            rpc, submitted = b.network.rpc, []

            async def hold(peer,method,payload):
                if method == "submit" and payload["operation_id"] == "queued":
                    submitted.append(payload["command"])
                    entered.set()
                    await release.wait()
                return await rpc(peer,method,payload)

            with patch.object(b.network,"rpc",hold):
                self.assertTrue(await b.network.probe(wait_for_outbox=False))
                replay = b.network._outbox_task
                retries = []
                try:
                    await asyncio.wait_for(entered.wait(),3)
                    retries = [asyncio.create_task(b.state.call("append",args,actor,"queued")) for _ in range(2)]
                    await asyncio.sleep(0)
                finally:
                    release.set()
                    results = await asyncio.wait_for(asyncio.gather(replay,*retries),3)
            self.assertEqual(1,len(submitted))
            self.assertEqual(original,submitted[0])
            receipt = a.store.operation_receipt("queued")
            self.assertEqual("rejected",receipt["status"])
            self.assertEqual("invalid_author_proof",receipt["error"]["details"][0]["code"])
            self.assertEqual([receipt,receipt],results[1:])
            self.assertEqual(receipt,b.store.operation_receipt("queued"))
            self.assertEqual(original,b.store.operation("queued")["command"])
            self.assertFalse(b.store.list_local("network_outbox"))

    async def test_third_party_relay_defers_a_stalled_file_when_publication_disables_the_material(self):
        async with self.nodes(signed=True,relay=True) as (a,b,c):
            a.network.transport.blocked.update((b.network.key.public,c.network.key.public))
            self.assertFalse(await b.network.probe())
            keys = ("in-flight","after-publication")
            files, originals = {}, {}
            for key in keys:
                files[key] = b.state.import_content(key.encode(),"text/plain",b.operator())
                saved = await b.state.call("append",{"material":"notes","entry":self.entry(key,files[key])},b.operator(),key)
                self.assertEqual("saved_locally",saved["status"])
                originals[key] = b.store.operation(key)["command"]
                self.assertIn("author_proof",originals[key])
            self.assertFalse(await c.network.probe())
            for key in keys:
                self.assertEqual(originals[key],c.store.operation(key)["command"])
                self.assertEqual(key.encode(),(c.store.content_dir/files[key]["sha256"]).read_bytes())
            def pending_diagnostics():
                return {item["id"]:(item.get("last_deferred_code"),item["receipt"])
                        for item in c.store.pending_network_operations(["notes"])}
            self.assertEqual(dict.fromkeys(keys,(None,None)),pending_diagnostics())

            async def publish_policy(enabled):
                schema = a.config.source_document("states/notes.yaml")
                schema["offline_append"] = enabled
                result = await asyncio.wait_for(a.publish_config({"states/notes.yaml":yaml.safe_dump(schema,allow_unicode=True)},
                                                                 a.config.version),5)
                self.assertEqual("committed",result["status"],result)
                for node in (a,b,c):
                    self.assertEqual(enabled,node.config.states["notes"]["offline_append"])
                    self.assertEqual(a.state.common_version,node.state.common_version)

            held, stopped, release, policy_disabled = (asyncio.Event() for _ in range(4))
            wire = a.network.rpc_contact
            reads, outcomes = [], {}
            flush, submit = c.network.committer.flush_outbox, c.network.committer._submit_saved
            async def hold_first(peer,contact,method,payload):
                if method == "content_chunk" and payload["sha256"] in {f["sha256"] for f in files.values()}:
                    self.assertEqual("c",peer)
                    reads.append(payload["sha256"])
                    if not held.is_set():
                        self.assertEqual(files["in-flight"]["sha256"],payload["sha256"])
                        held.set()
                        try:
                            await release.wait()
                        except asyncio.CancelledError:
                            stopped.set()
                            raise
                return await wire(peer,contact,method,payload)
            async def observe(command,op,coordinator):
                if op == "after-publication":
                    await policy_disabled.wait()
                result = await submit(command,op,coordinator)
                outcomes[op] = result
                return result
            # Drive the actual two-item outbox pass; periodic flushing on the author must not win this relay race.
            with patch.object(b.network.committer,"flush_outbox",return_value=None), \
                 patch.object(c.network.committer,"flush_outbox",return_value=None), \
                 patch.object(c.network.committer,"_submit_saved",observe),patch.object(a.network,"rpc_contact",hold_first):
                a.network.transport.blocked.clear()
                for node in (b,c):
                    self.assertTrue(await node.network.probe())
                delivering = asyncio.create_task(flush())
                try:
                    await asyncio.wait_for(held.wait(),3)
                    await publish_policy(False)
                    policy_disabled.set()
                    done,_ = await asyncio.wait((delivering,),timeout=2)
                    self.assertTrue(done,"An ineligible relay should return while the old file reply is still held")
                    self.assertTrue(stopped.is_set())
                    await delivering
                    self.assertEqual([files["in-flight"]["sha256"]],reads)
                    for key in keys:
                        result = outcomes[key]
                        self.assertEqual("saved_locally",result["status"],(key,result))
                        self.assertTrue(result.get("draft_deferred"),(key,result))
                        self.assertEqual("invalid_author_proof",result["error"]["code"])
                        self.assertEqual(key,result["error"]["details"]["deferred_draft"])
                        self.assertEqual(a.state.common_version,result["error"]["details"]["deferred_common_version"])
                        self.assertFalse((a.store.content_dir/files[key]["sha256"]).exists())
                        self.assertIsNone(a.store.operation_receipt(key))
                    self.assertEqual(dict.fromkeys(keys,("invalid_author_proof",None)),pending_diagnostics())
                    await publish_policy(True)
                    self.assertEqual(dict.fromkeys(keys,("invalid_author_proof",None)),pending_diagnostics())
                finally:
                    policy_disabled.set()
                    release.set()
                    await asyncio.wait_for(delivering,3)
                self.assertTrue(await c.network.probe())
                outcomes.clear()
                for _ in range(3):
                    await flush()
                    if not c.store.list_local("network_outbox"):
                        break
                self.assertEqual({},pending_diagnostics(),(outcomes,reads,c.state.blocked_reason))
                for node in (b,c):
                    await node.network.probe()
                for key in keys:
                    confirmed = a.store.operation(key)
                    self.assertEqual("committed",confirmed["receipt"]["status"])
                    self.assertEqual(outcomes[key],confirmed["receipt"])
                    self.assertEqual([originals[key]["record_id"]],confirmed["receipt"]["result"]["record_ids"])
                    self.assertEqual(originals[key],confirmed["command"])
                    self.assertEqual(confirmed,b.store.operation(key))
                    self.assertEqual(confirmed,c.store.operation(key))
                self.assertEqual(2,len(a.store.list_records("notes")))
