"""Replay and checkpoint recovery must preserve receipts without sharing retired proposal files."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import unittest
from unittest.mock import patch

import yaml
import test_node_network as fixtures
from cordate.config.sources import local_directory
from cordate.errors import ResearchError
from cordate.network import MemoryTransport, NetworkNode, SigningKey
from cordate.network.security import unb64, verify
from cordate.scaffold import initialize_project, join_project, write_private_json
from test_content_access import access_rows


class JournalAttachmentRecoveryTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def project(self, mode):
        f = fixtures.NodeNetworkTests()
        await f.asyncSetUp()
        registry = {}
        class Loopback(MemoryTransport):
            def __init__(self, secret, settings):
                super().__init__(SigningKey(secret).public,registry)
        try:
            with patch("cordate.network.node.IrohTransport",Loopback):
                cfg = initialize_project(f.root/"a",template="blank",lan=True,model="test",node_id="a")
                doc = cfg.source_document("agents.yaml")
                doc["project"]["network"]["mode"] = mode
                f.write_project(cfg.root,doc)
                path = local_directory(cfg.root)/"states"/"claims.yaml"
                path.write_text(yaml.safe_dump({
                    "kind":"list","domain_fields":{"claim":{"type":"string","description":"Statement of this revision"}},
                    "initial_status":"accepted","status_values":["pending","returned","accepted"],
                    "proposal":{"pending":"pending","returned":["returned"]},
                    "status_transitions":[{"from":["pending"],"to":"accepted"},{"from":["pending"],"to":"returned"}],
                },allow_unicode=True))
                a = await f.start_node(cfg.root)
                async def join(name="b"):
                    root = f.root/name
                    if not root.exists():
                        invite = write_private_json(f.root/("join-"+name+".json"),a.network.join_info(node_id=name,include_publication=True))
                        join_project(invite,root,node_id=name,execution_source="host",model="test",lan=True)
                    return await f.start_node(root)
                yield a,join
        finally:
            await f.asyncTearDown()

    async def proposals(self, a, versions):
        rid, revision = None, None
        results = {}
        for key in versions:
            data = ("Observation: "+key).encode()
            ref = a.state.import_content(data,"text/plain",a.operator())
            args = {"material":"claims","entry":{"domain":{"claim":key},"content_ref":ref}}
            if rid is not None:
                args.update(id=rid,expected_revision=revision)
            result = await a.state.call("propose",args,a.operator(),key)
            self.assertEqual("committed",result["status"],result)
            if rid is None:
                rid, = result["result"]["record_ids"]
            self.assertEqual([rid],result["result"]["record_ids"])
            revision = result["result"]["proposal_revision"]
            results[key] = (data,ref,result)
        return rid, results

    @asynccontextmanager
    async def partition(self, a, b):
        a.network.transport.blocked.add(b.network.key.public)
        try:
            self.assertFalse(await b.network.probe())
            yield
        finally:
            a.network.transport.blocked.remove(b.network.key.public)

    async def check_current_only(self, a, b, rid, history):
        latest = next(reversed(history))
        self.assertEqual(a.network._head_summary(),b.network._head_summary())
        self.assertTrue(b.state.ready,b.network.status())
        for key,(data,ref,receipt) in history.items():
            self.assertEqual(receipt,b.store.operation_receipt(key))
            self.assertEqual(a.store.operation(key),b.store.operation(key))
            self.assertEqual(data,(a.store.content_dir/ref["sha256"]).read_bytes())
            local = b.store.content_dir/ref["sha256"]
            if key == latest:
                self.assertEqual(data,local.read_bytes())
                visible, _ = b.state.read_content("claims",rid,b.operator())
                self.assertEqual(data,visible)
            else:
                self.assertFalse(local.exists())
                self.assertFalse(any(row[0] == ref["sha256"] for row in access_rows(b.store)))
                with self.assertRaises(ResearchError) as denied:
                    await b.network.rpc("a","content_chunk",{"sha256":ref["sha256"],"offset":0,"size":len(data)})
                self.assertEqual("content_not_shared",denied.exception.code)
        row = b.store.get_record("claims",rid)
        self.assertEqual(history[latest][1],row["content_ref"])
        self.assertEqual(latest,row["domain"]["claim"])
        self.assertEqual(history[latest][2]["result"]["proposal_revision"],row["proposal_revision"])
        self.assertEqual(1,len(b.store.list_records("claims")))

    async def test_member_uses_current_checkpoint_when_the_only_shared_reference_was_revised(self):
        for mode in ("centralized","decentralized"):
            with self.subTest(mode=mode):
                async with self.project(mode) as (a,join):
                    b = await join()
                    async with self.partition(a,b):
                        rid, history = await self.proposals(a,("original","revised","current"))
                    target = a.network._head_summary()
                    checkpoints, pages = [], []
                    rpc = b.network.rpc
                    async def observe(peer,method,payload):
                        result = await rpc(peer,method,payload)
                        if method in ("decision_at","decision_batch"):
                            pages.append(method)
                        if method == "checkpoint_manifest":
                            checkpoints.append(verify(result,a.network.key.public)["head"])
                        return result
                    with patch.object(b.network,"rpc",observe):
                        self.assertTrue(await b.network.probe(),b.network.status())
                    self.assertTrue(pages)
                    self.assertIn(target,checkpoints)
                    await self.check_current_only(a,b,rid,history)

    async def test_older_member_gets_the_replayable_prefix_then_an_empty_page_for_either_read_method(self):
        for method in ("decision_batch","decision_at"):
            with self.subTest(method=method):
                async with self.project("centralized") as (a,join):
                    b = await join()
                    prefix = ["note-before","second-before"]
                    async def note(key):
                        receipt = await a.state.call("append",{"material":"notes","entry":{"domain":{"body":key}}},a.operator(),key)
                        self.assertEqual("committed",receipt["status"])
                    async with self.partition(a,b):
                        for key in prefix:
                            await note(key)
                        rid,history = await self.proposals(a,("retired","current"))
                        await note("note-after")
                    head = a.network._head_summary()
                    status, rpc = a.network._peer_status, b.network.rpc_contact
                    pages, chunks, selected = [], [], []
                    def advertise(member,request):
                        result = status(member,request)
                        if method == "decision_at":
                            result.pop("journal_batch",None)
                        return result
                    async def older_reader(peer,contact,requested,payload):
                        if requested in ("decision_batch","decision_at"):
                            self.assertEqual(method,requested)
                            payload = dict(payload)
                            payload.pop("journal_file_recovery",None)
                        if requested == "checkpoint_manifest":
                            self.assertTrue(all(b.store.operation_receipt(k) == a.store.operation_receipt(k) for k in prefix))
                            self.assertIsNone(b.store.operation_receipt("retired"))
                            self.assertIsNone(b.store.operation_receipt("note-after"))
                        if requested == "content_chunk":
                            chunks.append(payload["sha256"])
                        result = await rpc(peer,contact,requested,payload)
                        if requested == "checkpoint_manifest":
                            selected.append(verify(result,a.network.key.public)["head"])
                        if requested == method:
                            decisions = result["decisions"] if method == "decision_batch" else ([result] if result else [])
                            pages.append([d["candidate"]["body"]["operation_id"] for d in decisions])
                        return result
                    with patch.object(a.network,"_peer_status",advertise),patch.object(b.network,"rpc_contact",older_reader):
                        self.assertTrue(await b.network.probe())
                    self.assertEqual([prefix,[]] if method=="decision_batch" else [[key] for key in prefix]+[[]],pages)
                    self.assertIn(head,selected)
                    self.assertNotIn(history["retired"][1]["sha256"],chunks)
                    self.assertIn(history["current"][1]["sha256"],chunks)
                    self.assertEqual(a.store.operation("note-after"),b.store.operation("note-after"))
                    await self.check_current_only(a,b,rid,history)

    async def test_capable_reader_replays_certified_revisions_with_its_existing_bytes_without_a_checkpoint(self):
        for method in ("decision_batch","decision_at"):
            with self.subTest(method=method):
                async with self.project("centralized") as (a,join):
                    b = await join()
                    async with self.partition(a,b):
                        rid,history = await self.proposals(a,("cached-then-retired","final"))
                        old_data,old_ref,_ = history["cached-then-retired"]
                        owner = replace(b.operator(),subject_id="local-uploader")
                        self.assertEqual(old_ref,b.state.import_content(old_data,"text/plain",owner))
                        self.assertIsNone(b.store.operation_receipt("cached-then-retired"))
                    status, rpc = a.network._peer_status, b.network.rpc_contact
                    pages, files, manifests = [], [], []
                    def advertise(member,request):
                        result = status(member,request)
                        if method == "decision_at":
                            result.pop("journal_batch",None)
                        return result
                    async def observe(peer,contact,requested,payload):
                        if requested == "checkpoint_manifest":
                            manifests.append(peer)
                        if requested == "content_chunk":
                            files.append(payload["sha256"])
                        result = await rpc(peer,contact,requested,payload)
                        if requested in ("decision_batch","decision_at"):
                            self.assertEqual(method,requested)
                            self.assertIs(True,payload.get("journal_file_recovery"))
                            decisions = result["decisions"] if method == "decision_batch" else ([result] if result else [])
                            pages.extend(d["candidate"]["body"]["operation_id"] for d in decisions)
                        return result
                    with patch.object(a.network,"_peer_status",advertise),patch.object(b.network,"rpc_contact",observe):
                        self.assertTrue(await b.network.probe())
                    self.assertEqual(list(history),pages)
                    self.assertEqual([],manifests)
                    self.assertEqual([history["final"][1]["sha256"]],files)
                    self.assertEqual(old_data,(b.store.content_dir/old_ref["sha256"]).read_bytes())
                    self.assertEqual(history["final"][0],b.state.read_content("claims",rid,b.operator())[0])
                    self.assertEqual(a.network._head_summary(),b.network._head_summary())
                    for key in history:
                        self.assertEqual(a.store.operation(key),b.store.operation(key))
                    # The original independent upload still exists locally, but neither endpoint may serve it.
                    for node,other in ((a,b),(b,a)):
                        with self.assertRaises(ResearchError) as refused:
                            await node.network.rpc(other.config.node_id,"content_chunk",{"sha256":old_ref["sha256"],"offset":0,"size":1})
                        self.assertEqual("content_not_shared",refused.exception.code)

    async def join_while_writing(self, a, join, write):
        old, release = asyncio.Event(), asyncio.Event()
        install, installed = NetworkNode._install_manifest, []
        private = a.state.import_content(b"unpublished local file","text/plain",a.operator())
        async def pause_after_checkpoint(node,source,signed):
            result = await install(node,source,signed)
            if node.node_id == "b":
                installed.append(verify(signed,a.network.key.public)["head"])
                if len(installed) == 1:
                    # The guest can read its checkpoint and eligible shared files, never arbitrary uploads.
                    with self.assertRaises(ResearchError) as denied:
                        await node.rpc("a","content_chunk",{"sha256":private["sha256"],"offset":0,"size":1})
                    self.assertIn(denied.exception.code,{"not_member","content_not_shared"})
                    old.set()
                    await release.wait()
            return result
        with patch.object(NetworkNode,"_install_manifest",pause_after_checkpoint):
            starting = asyncio.create_task(join())
            try:
                await asyncio.wait_for(old.wait(),4)
                written = await asyncio.wait_for(write(),4)
                target = a.network._head_summary()
            finally:
                release.set()
                b = await asyncio.wait_for(starting,6)
        self.assertTrue(await b.network.probe(),b.network.status())
        return b,written,installed,target

    async def test_joining_member_can_move_past_retired_proposal_attachments_in_the_tail(self):
        for mode in ("centralized","decentralized"):
            with self.subTest(mode=mode):
                async with self.project(mode) as (a,join):
                    async def revisions():
                        return await self.proposals(a,("original","revised","current"))
                    b, (rid,history), installed,target = await self.join_while_writing(a,join,revisions)
                    self.assertLess(installed[0]["position"],target["position"])
                    self.assertIn(target,installed[1:])
                    await self.check_current_only(a,b,rid,history)

    async def test_growing_join_gap_uses_checkpoint_after_a_valid_page_precedes_the_retired_file(self):
        async with self.project("centralized") as (a,join):
            rpc, latest = NetworkNode.rpc_contact, {}
            async def first_tail():
                entry = {"material":"notes","entry":{"domain":{"body":"First confirmed page"}}}
                result = await a.state.call("append",entry,a.operator(),"first-tail")
                self.assertEqual("committed",result["status"])
                return result
            async def grow_gap(node,peer,contact,method,payload):
                if node.node_id=="b" and method=="join" and payload.get("previous_gap")==1 and not latest:
                    self.assertEqual(a.store.operation_receipt("first-tail"),node.store.operation_receipt("first-tail"))
                    self.assertNotIn("b",a.network.membership_snapshot().view["members"])
                    rid,history = await self.proposals(a,("before-lock","revised","current"))
                    latest.update(rid=rid,history=history,target=a.network._head_summary())
                return await rpc(node,peer,contact,method,payload)
            with patch.object(NetworkNode,"rpc_contact",grow_gap):
                b,first,installed,_ = await self.join_while_writing(a,join,first_tail)
            self.assertEqual(first,b.store.operation_receipt("first-tail"))
            self.assertIn(latest["target"],installed[1:])
            await self.check_current_only(a,b,latest["rid"],latest["history"])

    async def test_older_joiner_keeps_the_attachment_filter_across_locked_journal_pages(self):
        async with self.project("centralized") as (a, join):
            rpc = NetworkNode.rpc_contact
            push = a.network._push_join_checkpoint
            pushed, notes = [], {}
            latest = {}

            async def note(operation):
                receipt = await a.state.call("append", {"material": "notes", "entry": {
                    "domain": {"body": operation},
                }}, a.operator(), operation)
                self.assertEqual("committed", receipt["status"])
                notes[operation] = receipt

            async def first_tail():
                for operation in ("first-one", "first-two", "first-three"):
                    await note(operation)

            async def old_reader(node, peer, contact, method, payload):
                if node.node_id == "b" and method == "join":
                    payload = dict(payload)
                    payload.pop("journal_file_recovery", None)
                    if payload.get("previous_gap") == 3 and not latest:
                        await note("live-fourth")
                        rid, history = await self.proposals(a, ("retired-in-locked-tail", "valid-current"))
                        latest.update(rid=rid, history=history, head=a.network._head_summary())
                return await rpc(node, peer, contact, method, payload)

            async def observe_push(*args, **kwargs):
                decisions = kwargs.get("decisions")
                pushed.append([d["candidate"]["body"]["operation_id"] for d in decisions] if decisions else "checkpoint")
                return await push(*args, **kwargs)

            with (patch("cordate.network.node.JOURNAL_BATCH", 2),
                  patch.object(NetworkNode, "rpc_contact", old_reader),
                  patch.object(a.network, "_push_join_checkpoint", side_effect=observe_push)):
                b, _, installed, _ = await self.join_while_writing(a, join, first_tail)
            self.assertEqual([["first-three", "live-fourth"], "checkpoint"], pushed)
            self.assertIn(latest["head"], installed[1:])
            for operation, receipt in notes.items():
                self.assertEqual(receipt, b.store.operation_receipt(operation))
            await self.check_current_only(a, b, latest["rid"], latest["history"])

    async def test_join_tail_replays_an_explicit_replacement_and_a_patch_inheriting_that_file(self):
        async with self.project("centralized") as (a,join):
            prior = await a.state.call("append",{"material":"notes","entry":{"domain":{"body":"original"}}},a.operator(),"initial")
            rid, = prior["result"]["record_ids"]
            data = b"New measurement in the journal tail"
            ref = a.state.import_content(data,"text/plain",a.operator())
            async def changes():
                explicit = await a.state.call("replace",{"material":"notes","id":rid,"expected_revision":1,
                    "replacement":{"domain":{"body":"changed"},"content_ref":ref}},a.operator(),"replace-file")
                self.assertEqual("committed",explicit["status"],explicit)
                next_id, = explicit["result"]["record_ids"]
                partial = await a.state.call("replace",{"material":"notes","id":next_id,
                    "patch":{"domain":{"body":"retain evidence"}}},a.operator(),"retain-file")
                self.assertEqual("committed",partial["status"],partial)
                return partial["result"]["record_ids"][0]
            b,final,installed,_ = await self.join_while_writing(a,join,changes)
            self.assertEqual(1,len(installed))
            self.assertEqual(a.network._head_summary(),b.network._head_summary())
            for op in ("initial","replace-file","retain-file"):
                self.assertEqual(a.store.operation(op),b.store.operation(op))
            self.assertEqual(ref,b.store.get_record("notes",final)["content_ref"])
            self.assertEqual(data,(b.store.content_dir/ref["sha256"]).read_bytes())

    async def test_join_recovery_with_an_older_joiner_or_an_arbiter_ignoring_the_refresh_hint(self):
        for legacy in ("joiner","arbiter"):
            with self.subTest(legacy=legacy):
                async with self.project("centralized") as (a,join):
                    wire = NetworkNode.rpc_contact
                    refreshed, journal_ids, refused = [], [], []
                    async def old_protocol(node,peer,contact,method,payload):
                        if node.node_id != "b" or peer != "a":
                            return await wire(node,peer,contact,method,payload)
                        if method == "content_chunk":
                            try:
                                return await wire(node,peer,contact,method,payload)
                            except ResearchError as exc:
                                refused.append((payload["sha256"],exc.code))
                                raise
                        if method != "join":
                            return await wire(node,peer,contact,method,payload)
                        request = dict(payload)
                        if legacy == "joiner":
                            request.pop("journal_file_recovery",None)
                            self.assertNotIn("refresh_journal_checkpoint",request,
                                             "This client cannot retry an unservable journal page")
                        elif request.pop("refresh_journal_checkpoint",False):
                            # Such an arbiter offers the ordinary journal, then recognizes a refreshed
                            # join without ready_proof as its existing locked snapshot request.
                            refreshed.append(request.get("checkpoint_refreshed"))
                            self.assertNotIn("ready_proof",request)
                            self.assertNotIn("previous_gap",request)
                        result = await wire(node,peer,contact,method,request)
                        if result.get("status") == "journal_required":
                            journal_ids.extend(d["candidate"]["body"]["operation_id"] for d in result["decisions"])
                        return result
                    async def changes():
                        return await self.proposals(a,("first","second","final"))
                    with patch.object(NetworkNode,"rpc_contact",old_protocol):
                        b, (rid,history), installed,target = await self.join_while_writing(a,join,changes)
                    self.assertIn(target,installed[1:])
                    if legacy == "arbiter":
                        self.assertEqual([True],refreshed)
                        self.assertIn("first",journal_ids)
                        self.assertIn((history["first"][1]["sha256"],"content_not_shared"),refused)
                    else:
                        self.assertFalse(set(journal_ids) & {"first","second"})
                        self.assertFalse(any(sha == history["first"][1]["sha256"] for sha,_ in refused))
                    await self.check_current_only(a,b,rid,history)

    async def test_a_still_shared_file_can_be_replayed_but_a_missing_current_copy_cannot_complete_sync(self):
        async with self.project("centralized") as (a,join):
            b = await join()
            async with self.partition(a,b):
                rid,history = await self.proposals(a,("initial-version","current-version"))
                old_data,old_ref,_ = history["initial-version"]
                now_data,now_ref,_ = history["current-version"]
                keep = await a.state.call("append",{"material":"notes","entry":{
                    "domain":{"body":"independently retained"},"content_ref":old_ref}},a.operator(),"still-shared")
                self.assertEqual("committed",keep["status"])
            old_read = await b.network.rpc("a","content_chunk",{"sha256":old_ref["sha256"],"offset":0,"size":len(old_data)})
            self.assertEqual(old_data,unb64(old_read["data"]))
            current_file = a.store.content_dir/now_ref["sha256"]
            unavailable = current_file.with_name("temporarily-missing-observation")
            current_file.rename(unavailable)
            try:
                try:
                    ready = await b.network.probe()
                except ResearchError as exc:
                    self.assertEqual("content_not_ready",exc.code)
                    ready = False
                self.assertFalse(ready)
                self.assertFalse(b.state.ready)
                self.assertIsNone(b.store.operation_receipt("current-version"))
                self.assertFalse((b.store.content_dir/now_ref["sha256"]).is_file())
            finally:
                unavailable.rename(current_file)
            self.assertTrue(await b.network.probe())
            self.assertEqual(a.network._head_summary(),b.network._head_summary())
            self.assertEqual(a.store.operation("current-version"),b.store.operation("current-version"))
            self.assertEqual(keep,b.store.operation_receipt("still-shared"))
            self.assertEqual(old_data,(b.store.content_dir/old_ref["sha256"]).read_bytes())
            self.assertEqual(now_data,b.state.read_content("claims",rid,b.operator())[0])

    async def test_checkpoint_fallback_for_a_retired_file_stays_blocked_if_the_latest_file_is_missing(self):
        async with self.project("centralized") as (a,join):
            b = await join()
            async with self.partition(a,b):
                rid,history = await self.proposals(a,("retired","latest"))
            ref = history["latest"][1]
            path = a.store.content_dir/ref["sha256"]
            unavailable = path.with_name("missing-from-the-current-checkpoint")
            path.rename(unavailable)
            try:
                with patch.object(b.network,"rpc",wraps=b.network.rpc) as calls:
                    with self.assertRaises(ResearchError) as missing:
                        await b.network.probe()
                self.assertEqual("content_not_ready",missing.exception.code)
                self.assertFalse(b.state.ready)
                self.assertIn("checkpoint_manifest",[call.args[1] for call in calls.await_args_list])
                self.assertIsNone(b.store.operation_receipt("latest"))
                self.assertFalse((b.store.content_dir/ref["sha256"]).exists())
            finally:
                unavailable.rename(path)
            self.assertTrue(await b.network.probe())
            await self.check_current_only(a,b,rid,history)

    async def test_unavailable_current_file_prevents_admission_until_the_original_bytes_return(self):
        async with self.project("centralized") as (a,join):
            saved = {}
            async def current_but_missing():
                rid, history = await self.proposals(a,("retired-before-admission","only-current-file"))
                data,ref,receipt = history["only-current-file"]
                path = a.store.content_dir/ref["sha256"]
                unavailable = path.with_name("awaiting-current-file")
                path.rename(unavailable)
                saved.update(rid=rid,data=data,receipt=receipt,path=path,unavailable=unavailable)
            try:
                with self.assertRaises(ResearchError) as missing:
                    await self.join_while_writing(a,join,current_but_missing)
                self.assertEqual("content_not_ready",missing.exception.code)
                self.assertNotIn("b",a.network.membership_snapshot().view["members"])
            finally:
                if saved:
                    saved["unavailable"].rename(saved["path"])
            b = await join()
            self.assertTrue(await b.network.probe())
            self.assertEqual(saved["receipt"],b.store.operation_receipt("only-current-file"))
            self.assertEqual(saved["data"],b.state.read_content("claims",saved["rid"],b.operator())[0])
            self.assertEqual(a.network._head_summary(),b.network._head_summary())
