"""Read explicitly supplied attachments during replay of a signed decision."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_journal_attachment_recovery as assembled
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.network import NetworkNode
from cordate.network import node as network
from cordate.network.node import CHECKPOINT_TTL, CHUNK
from cordate.network.security import verify
from test_content_access import access_rows


class LocalWallClock:
    def __init__(self, label):
        self.fast = ContextVar(label,default=False)

    def time(self):
        return time.time() + (2*CHECKPOINT_TTL if self.fast.get() else 0)

    def __getattr__(self, name):
        return getattr(time,name)


class CertifiedAttachmentSourceTests(unittest.IsolatedAsyncioTestCase):
    project = assembled.JournalAttachmentRecoveryTests.project
    partition = assembled.JournalAttachmentRecoveryTests.partition
    join_while_writing = assembled.JournalAttachmentRecoveryTests.join_while_writing

    @contextmanager
    def trace(self):
        calls = []
        wire = NetworkNode.rpc_contact
        async def observe(node,peer,contact,method,payload):
            if method not in ("decision_batch","decision_at","checkpoint_manifest","checkpoint_chunk","content_chunk","recover_content"):
                return await wire(node,peer,contact,method,payload)
            call = {"reader":node.node_id,"source":peer,"method":method,"sha":payload.get("sha256")}
            if method == "content_chunk":
                call["offset"] = payload["offset"]
            calls.append(call)
            try:
                result = await wire(node,peer,contact,method,payload)
            except ResearchError as exc:
                call["error"] = exc.code
                raise
            call["received"] = True
            return result
        with patch.object(NetworkNode,"rpc_contact",observe):
            yield calls

    @contextmanager
    def legacy_chunk_reader(self, node):
        sign = node.network._request_envelope
        def older_request(method,payload):
            if method == "content_chunk":
                payload = {key:value for key,value in payload.items() if key != "direct_read"}
            self.assertNotEqual("recover_content",method,"The old reader only knows content_chunk")
            return sign(method,payload)
        with patch.object(node.network,"_request_envelope",older_request):
            yield

    async def missed_file(self, a, b, c, action, *, actor=None, data=None):
        actor = actor or replace(a.operator(),subject_id="measurement-author")
        if data is None:
            data = (b"Archived observation " + action.encode()) * 128
        ref = a.state.import_content(data,"application/octet-stream",actor)
        if action == "replace":
            initial = await a.state.call("append",{"material":"notes","entry":{
                "domain":{"body":"earlier interpretation"}}},actor,"initial-record")
            self.assertEqual("committed",initial["status"])
            self.assertEqual(initial,b.store.operation_receipt("initial-record"))
            base, = initial["result"]["record_ids"]
        if action == "propose":
            args = {"material":"claims","entry":{"domain":{"claim":"new claim"},"content_ref":ref}}
        elif action == "replace":
            args = {"material":"notes","id":base,"expected_revision":1,"replacement":{
                "domain":{"body":"corrected with new file"},"content_ref":ref}}
        else:
            args = {"material":"notes","entry":{"domain":{"body":"new note"},"content_ref":ref}}
        async with self.partition(a,b):
            receipt = await a.state.call(action,args,actor,"published-file")
            self.assertEqual("committed",receipt["status"])
            self.assertEqual(receipt,c.store.operation_receipt("published-file"))
            self.assertEqual(data,(c.store.content_dir/ref["sha256"]).read_bytes())
            self.assertIsNone(b.store.operation_receipt("published-file"))
            self.assertFalse((b.store.content_dir/ref["sha256"]).exists())
        return args,actor,data,ref,receipt

    async def test_signed_append_proposal_and_replacement_use_an_intact_confirmed_member_copy(self):
        for mode in ("decentralized","centralized"):
            for damage in ("missing","corrupt"):
                for action in ("append","propose","replace"):
                    with self.subTest(mode=mode,damage=damage,action=action):
                        async with self.project(mode) as (a,join):
                            b,c = await join("b"),await join("c")
                            args,actor,data,ref,receipt = await self.missed_file(a,b,c,action)
                            sha = ref["sha256"]
                            original_grants = {n.config.node_id:access_rows(n.store) for n in (a,b,c)}
                            local = a.store.content_dir/sha
                            if damage == "missing":
                                local.unlink()
                            else:
                                local.write_bytes(bytes([data[0]^1])+data[1:])
                            # In peer mode only B can reach the intact member. In central mode A can repair its own copy.
                            if mode == "decentralized":
                                a.network.transport.blocked.add(c.network.key.public)
                            try:
                                with self.trace() as calls:
                                    self.assertTrue(await asyncio.wait_for(b.network.probe(),4),b.network.status())
                                self.assertTrue(any(call["reader"]=="b" and call["method"] in
                                                    ("decision_batch","decision_at") for call in calls))
                                self.assertFalse(any(call["method"]=="checkpoint_manifest" for call in calls),calls)
                                reads = [call for call in calls if call["sha"]==sha and call["method"]=="content_chunk"]
                                if mode == "centralized":
                                    self.assertEqual({"a"},{call["source"] for call in reads if call["reader"]=="b"})
                                    self.assertTrue(any(call["reader"]=="a" and call["source"]=="c" and
                                                        call.get("received") for call in reads),reads)
                                    self.assertEqual(data,local.read_bytes())
                                else:
                                    self.assertTrue(any(call["reader"]=="b" and call["source"]=="c" and
                                                        call.get("received") for call in reads),reads)
                                record_id, = receipt["result"]["record_ids"]
                                self.assertEqual(data,b.state.read_content(args["material"],record_id,b.operator())[0])
                                for node in (b,c):
                                    self.assertEqual(a.store.operation("published-file"),node.store.operation("published-file"))
                                    self.assertEqual(a.network._head_summary(),node.network._head_summary())
                                self.assertEqual(original_grants["a"],access_rows(a.store))
                                self.assertEqual(original_grants["c"],access_rows(c.store))
                                expected = {(sha,actor.kind,actor.actor_id)}
                                self.assertEqual(expected,set(access_rows(b.store))-set(original_grants["b"]))
                                self.assertEqual(receipt,await a.state.call(action,args,actor,"published-file"))
                            finally:
                                a.network.transport.blocked.discard(c.network.key.public)

    async def test_retired_shared_file_is_not_restored_from_a_member_that_missed_the_revision(self):
        async with self.project("decentralized") as (a,join):
            b,c = await join("b"),await join("c")
            actor = a.operator()
            old_data = b"retired source evidence"
            old = a.state.import_content(old_data,"text/plain",actor)
            new = a.state.import_content(b"latest evidence","text/plain",actor)
            async with self.partition(a,b):
                first = await a.state.call("propose",{"material":"claims","entry":{
                    "domain":{"claim":"old"},"content_ref":old}},actor,"retire-me")
                self.assertEqual("committed",first["status"])
                rid, = first["result"]["record_ids"]
                self.assertEqual(old_data,c.state.read_content("claims",rid,c.operator())[0])
                a.network.transport.blocked.add(c.network.key.public)
                final = await a.state.call("propose",{"material":"claims","id":rid,"expected_revision":1,
                    "entry":{"domain":{"claim":"revised"},"content_ref":new}},actor,"current")
                self.assertEqual("committed",final["status"])
            try:
                self.assertIsNone(c.store.operation_receipt("current"))
                with self.trace() as calls:
                    self.assertTrue(await b.network.probe(),b.network.status())
                self.assertTrue(any(call["method"]=="checkpoint_manifest" for call in calls))
                self.assertFalse(any(call["source"]=="c" and call["method"]=="content_chunk" and
                                     call["sha"]==old["sha256"] for call in calls),calls)
                self.assertFalse((b.store.content_dir/old["sha256"]).exists())
                self.assertFalse(any(row[0]==old["sha256"] for row in access_rows(b.store)))
                self.assertEqual(first,b.store.operation_receipt("retire-me"))
                self.assertEqual(final,b.store.operation_receipt("current"))
                self.assertEqual(b"latest evidence",b.state.read_content("claims",rid,b.operator())[0])
                self.assertEqual(a.network._head_summary(),b.network._head_summary())
            finally:
                a.network.transport.blocked.remove(c.network.key.public)

    async def test_an_unshared_local_upload_cannot_start_a_repair_or_give_the_requester_access(self):
        for mode in ("centralized","decentralized"):
            with self.subTest(mode=mode):
                async with self.project(mode) as (a,join):
                    b,c = await join("b"),await join("c")
                    secret = c.state.import_content(b"unshared local data","text/plain",c.operator())
                    sha = secret["sha256"]
                    for present_at_arbiter in (False,True):
                        if present_at_arbiter:
                            self.assertEqual(secret,a.state.import_content(b"unshared local data","text/plain",a.operator()))
                        before = [access_rows(n.store) for n in (a,b,c)]
                        for method,payload in (("content_chunk",{"sha256":sha,"offset":0,"size":1}),
                                               ("recover_content",{"sha256":sha,"size":secret["size"]})):
                            with self.trace() as calls, patch.object(a.network,"_ensure_content",wraps=a.network._ensure_content) as work:
                                with self.assertRaises(ResearchError) as denied:
                                    await b.network.rpc("a",method,payload)
                            work.assert_not_awaited()
                            self.assertEqual("content_not_shared",denied.exception.code)
                            self.assertEqual([("b","a")],[(call["reader"],call["source"]) for call in calls])
                        with self.legacy_chunk_reader(b),self.trace() as legacy_reads:
                            with self.assertRaises(ResearchError) as denied:
                                await b.network.rpc("a","content_chunk",{"sha256":sha,"offset":0,"size":1})
                        self.assertEqual("content_not_shared",denied.exception.code)
                        self.assertEqual([("b","a")],[(q["reader"],q["source"]) for q in legacy_reads])
                        self.assertEqual(present_at_arbiter,(a.store.content_dir/sha).exists())
                        self.assertFalse((b.store.content_dir/sha).exists())
                        self.assertEqual(before,[access_rows(n.store) for n in (a,b,c)])

    async def test_no_verified_replica_leaves_member_blocked_until_the_current_file_is_restored(self):
        for mode in ("centralized","decentralized"):
            with self.subTest(mode=mode):
                async with self.project(mode) as (a,join):
                    b,c = await join("b"),await join("c")
                    args,_,data,ref,receipt = await self.missed_file(a,b,c,"append")
                    sha = ref["sha256"]
                    (a.store.content_dir/sha).unlink()
                    replica = c.store.content_dir/sha
                    replica.write_bytes(b"?"*len(data))
                    grants = access_rows(b.store)
                    try:
                        try:
                            ready = await asyncio.wait_for(b.network.probe(),4)
                        except ResearchError as exc:
                            self.assertIn(exc.code,{"content_not_ready","checkpoint_checksum"})
                            ready = False
                        self.assertFalse(ready)
                        self.assertFalse(b.state.ready)
                        self.assertIsNone(b.store.operation_receipt("published-file"))
                        self.assertFalse((b.store.content_dir/sha).exists())
                        self.assertFalse((a.store.content_dir/sha).exists())
                        self.assertEqual(grants,access_rows(b.store))
                    finally:
                        replica.write_bytes(data)
                    self.assertTrue(await asyncio.wait_for(b.network.probe(),4))
                    self.assertEqual(receipt,b.store.operation_receipt("published-file"))
                    rid, = receipt["result"]["record_ids"]
                    self.assertEqual(data,b.state.read_content(args["material"],rid,b.operator())[0])

    async def test_parallel_arbiter_recoveries_share_io_and_recheck_a_reference_retired_during_the_read(self):
        for retire in (False,True):
            with self.subTest(last_reference_removed=retire):
                async with self.project("centralized") as (a,join):
                    b,c,d = await join("b"),await join("c"),await join("d")
                    data = b"published appendix"
                    ref = a.state.import_content(data,"text/plain",a.operator())
                    op = await a.state.call("propose",{"material":"claims","entry":{
                        "domain":{"claim":"version one"},"content_ref":ref}},a.operator(),"version-one")
                    self.assertEqual("committed",op["status"])
                    rid, = op["result"]["record_ids"]
                    request = {"sha256":ref["sha256"],"size":ref["size"]}
                    for node in (a,b,d):
                        self.assertEqual(op,node.store.operation_receipt("version-one"))
                        (node.store.content_dir/ref["sha256"]).unlink()
                    nodes = (a,b,c,d)
                    grants = [access_rows(n.store) for n in nodes]
                    first_chunk, all_waiting, release = (asyncio.Event() for _ in range(3))
                    requests, delivered, builds = [], [], []
                    dispatch_a, dispatch_c, ensure = a.network._dispatch,c.network._dispatch,a.network._ensure_content
                    async def at_arbiter(sender,public,method,payload):
                        if method == "recover_content":
                            requests.append(sender)
                            if len(requests) == 3:
                                all_waiting.set()
                        return await dispatch_a(sender,public,method,payload)
                    async def hold_valid_bytes(sender,public,method,payload):
                        result = await dispatch_c(sender,public,method,payload)
                        if sender=="a" and method=="content_chunk" and payload["sha256"]==ref["sha256"]:
                            delivered.append(payload["offset"])
                            first_chunk.set()
                            await release.wait()
                        return result
                    async def count_build(reference,fetch,**options):
                        if reference["sha256"] == ref["sha256"]:
                            builds.append(asyncio.current_task())
                        return await ensure(reference,fetch,**options)
                    with patch.object(a.network,"_dispatch",at_arbiter),patch.object(c.network,"_dispatch",hold_valid_bytes), \
                         patch.object(a.network,"_ensure_content",count_build):
                        pending = [asyncio.create_task(b.network.rpc("a","recover_content",request))]
                        try:
                            await asyncio.wait_for(first_chunk.wait(),3)
                            pending.extend(asyncio.create_task(node.network.rpc("a","recover_content",request))
                                           for node in (b,d))
                            await asyncio.wait_for(all_waiting.wait(),3)
                            self.assertTrue(all(not task.done() for task in pending))
                            self.assertEqual(1,len(builds))
                            if retire:
                                revised = await a.state.call("propose",{"material":"claims","id":rid,"expected_revision":1,
                                    "entry":{"domain":{"claim":"withdrawn appendix"}}},a.operator(),"version-two")
                                self.assertEqual("committed",revised["status"])
                                for n in nodes:
                                    self.assertEqual(revised,n.store.operation_receipt("version-two"))
                                for method,args in (("recover_content",request),
                                                    ("content_chunk",{"sha256":ref["sha256"],"offset":0,"size":1})):
                                    with self.assertRaises(ResearchError) as gone:
                                        await asyncio.wait_for(d.network.rpc("a",method,args),2)
                                    self.assertEqual("content_not_shared",gone.exception.code)
                                self.assertFalse((a.store.content_dir/ref["sha256"]).exists())
                        finally:
                            release.set()
                            results = await asyncio.wait_for(asyncio.gather(*pending,return_exceptions=True),4)
                    self.assertEqual([0],delivered)
                    self.assertEqual(1,len(builds))
                    self.assertFalse(a.network._serving_repairs)
                    for result in results:
                        if retire:
                            self.assertIsInstance(result,ResearchError,result)
                            self.assertEqual("content_not_shared",result.code)
                        else:
                            self.assertEqual({"at_arbiter":True},result)
                    path = a.store.content_dir/ref["sha256"]
                    if retire:
                        self.assertFalse(path.exists())
                    else:
                        self.assertEqual(data,path.read_bytes())
                    self.assertEqual(grants,[access_rows(n.store) for n in nodes])

    async def test_damaged_explicit_file_gains_no_replica_grant_before_applying_its_certificate(self):
        async with self.project("decentralized") as (a,join):
            b,c = await join("b"),await join("c")
            writer = Principal(a.config.project_id,"a","researcher","source-researcher")
            _,actor,data,ref,receipt = await self.missed_file(a,b,c,"append",actor=writer)
            sha = ref["sha256"]
            (a.store.content_dir/sha).write_bytes(b"?"*len(data))
            old_grants = access_rows(b.store)
            prepared, release = asyncio.Event(),asyncio.Event()
            prepare = b.network.prepare_contents
            async def delay_application(command,**kwargs):
                result = await prepare(command,**kwargs)
                if command.get("operation_id")=="published-file" and kwargs.get("certified"):
                    prepared.set()
                    await release.wait()
                return result
            with patch.object(b.network,"prepare_contents",delay_application):
                replay = asyncio.create_task(b.network.probe())
                try:
                    await asyncio.wait_for(prepared.wait(),3)
                    self.assertEqual(data,(b.store.content_dir/sha).read_bytes())
                    self.assertEqual(old_grants,access_rows(b.store))
                    self.assertIsNone(b.store.operation_receipt("published-file"))
                    self.assertIsNone(b.store.get_record("notes",receipt["result"]["record_ids"][0]))
                finally:
                    release.set()
                    ready = await asyncio.wait_for(replay,4)
            self.assertTrue(ready)
            self.assertEqual(receipt,b.store.operation_receipt("published-file"))
            self.assertEqual({(sha,actor.kind,actor.actor_id)},set(access_rows(b.store))-set(old_grants))

    async def test_uncertified_submission_uses_the_author_and_has_no_permanent_arbiter_grant_before_ordering(self):
        async with self.project("decentralized") as (a,join):
            b,c = await join("b"),await join("c")
            actor = Principal(b.config.project_id,"b","researcher","uploading-researcher")
            data = b"new experimental measurement"
            ref = b.state.import_content(data,"text/plain",actor)
            sha = ref["sha256"]
            # C happens to have independently uploaded identical bytes; the live submission must use its author.
            self.assertEqual(ref,c.state.import_content(data,"text/plain",replace(c.operator(),subject_id="own-copy")))
            (a.store.content_dir/sha).write_bytes(b"x"*len(data))
            old_grants = [access_rows(n.store) for n in (a,b,c)]
            prepared, release = asyncio.Event(),asyncio.Event()
            coordinate = a.network.committer.coordinate
            async def before_ordering(command,op,**kwargs):
                if op == "pending-measurement":
                    prepared.set()
                    await release.wait()
                return await coordinate(command,op,**kwargs)
            with patch.object(a.network.committer,"coordinate",before_ordering),self.trace() as calls:
                work = asyncio.create_task(b.state.call("append",{"material":"notes","entry":{
                    "domain":{"body":"new"},"content_ref":ref}},actor,"pending-measurement"))
                try:
                    await asyncio.wait_for(prepared.wait(),3)
                    self.assertEqual(data,(a.store.content_dir/sha).read_bytes())
                    self.assertTrue(all(n.store.operation_receipt("pending-measurement") is None for n in (a,b,c)))
                    self.assertEqual(old_grants,[access_rows(n.store) for n in (a,b,c)])
                    self.assertEqual([("a","b")],[(q["reader"],q["source"]) for q in calls if q["method"]=="content_chunk"])
                    self.assertFalse(any(q["method"]=="recover_content" for q in calls))
                finally:
                    release.set()
                    result = await asyncio.wait_for(work,4)
            self.assertEqual("committed",result["status"],result)
            for node in (a,b,c):
                self.assertEqual(result,node.store.operation_receipt("pending-measurement"))

    async def test_centralized_signed_checkpoint_repairs_the_file_at_the_arbiter_for_members_and_joiners(self):
        for receiver in ("member","joiner"):
            with self.subTest(receiver=receiver):
                async with self.project("centralized") as (a,join):
                    c = await join("c")
                    data = b"Evidence available on an admitted source"
                    ref = a.state.import_content(data,"text/plain",a.operator())
                    args = {"material":"notes","entry":{"domain":{"body":"Included in checkpoint"},"content_ref":ref}}
                    if receiver == "member":
                        b = await join("b")
                        async with self.partition(a,b):
                            receipt = await a.state.call("append",args,a.operator(),"checkpoint-file")
                        # The decision is confirmed at A and C. A no longer retains this raw replay entry.
                        position = a.network._head_summary()["position"]
                        a.store.delete_local("protocol_decisions",str(position))
                    else:
                        receipt = await a.state.call("append",args,a.operator(),"checkpoint-file")
                    self.assertEqual("committed",receipt["status"])
                    self.assertEqual(receipt,c.store.operation_receipt("checkpoint-file"))
                    sha = ref["sha256"]
                    self.assertEqual(data,(c.store.content_dir/sha).read_bytes())
                    (a.store.content_dir/sha).unlink()
                    with self.trace() as calls:
                        if receiver == "joiner":
                            b = await asyncio.wait_for(join("b"),6)
                        self.assertTrue(await asyncio.wait_for(b.network.probe(),4),b.network.status())
                    self.assertTrue(any(q["method"]=="checkpoint_chunk" and q["reader"]=="b" and
                                        q["source"]=="a" and q.get("received") for q in calls),calls)
                    chunks = [q for q in calls if q["method"]=="content_chunk" and q["sha"]==sha]
                    self.assertEqual({"a"},{q["source"] for q in chunks if q["reader"]=="b"})
                    received = {(q["reader"],q["source"]) for q in chunks if q.get("received")}
                    self.assertTrue({("b","a"),("a","c")} <= received,chunks)
                    rid, = receipt["result"]["record_ids"]
                    for node in (a,b,c):
                        self.assertEqual(data,(node.store.content_dir/sha).read_bytes())
                        self.assertEqual(data,node.state.read_content("notes",rid,node.operator())[0])
                        self.assertEqual(a.store.operation("checkpoint-file"),node.store.operation("checkpoint-file"))
                        self.assertEqual(a.network._head_summary(),node.network._head_summary())

    async def test_unmarked_legacy_chunk_reads_get_verified_bytes_from_the_arbiter_in_one_signed_log_replay(self):
        for mode in ("centralized","decentralized"):
            for damage in ("missing","corrupt"):
                with self.subTest(mode=mode,damage=damage):
                    async with self.project(mode) as (a,join):
                        b,c = await join("b"),await join("c")
                        sample = b"M"*CHUNK + b"final measurement"
                        _,_,data,ref,receipt = await self.missed_file(a,b,c,"propose",data=sample)
                        sha = ref["sha256"]
                        path = a.store.content_dir/sha
                        if damage == "missing":
                            path.unlink()
                        else:
                            path.write_bytes(b"x"*len(data))
                        dispatch = a.network._dispatch
                        requests = []
                        async def check_legacy(sender,public,method,payload):
                            if sender=="b" and method=="content_chunk" and payload["sha256"]==sha:
                                self.assertNotIn("direct_read",payload)
                                self.assertNotIn("transfer_ticket",payload)
                                requests.append(payload["offset"])
                            return await dispatch(sender,public,method,payload)
                        with self.legacy_chunk_reader(b),patch.object(a.network,"_dispatch",check_legacy),self.trace() as calls:
                            self.assertTrue(await asyncio.wait_for(b.network.probe(),4))
                        self.assertEqual([0,CHUNK],requests)
                        self.assertFalse(any(q["reader"]=="b" and q["method"] in ("recover_content","checkpoint_manifest")
                                             for q in calls),calls)
                        sources = {(q["reader"],q["source"]) for q in calls if q["method"]=="content_chunk"
                                   and q["sha"]==sha and q.get("received")}
                        self.assertEqual({("b","a"),("a","c")},sources)
                        self.assertEqual([0,CHUNK],[q["offset"] for q in calls if q["reader"]=="a" and q["source"]=="c"
                                                    and q["method"]=="content_chunk" and q.get("received")])
                        self.assertEqual(data,path.read_bytes())
                        self.assertEqual(data,(b.store.content_dir/sha).read_bytes())
                        self.assertEqual(receipt,b.store.operation_receipt("published-file"))
                        self.assertEqual(a.store.operation("published-file"),b.store.operation("published-file"))
                        self.assertEqual(a.network._head_summary(),b.network._head_summary())

    async def test_fast_guest_clock_does_not_reject_a_fresh_content_grant_but_the_donor_rejects_an_expired_one(self):
        async with self.project("decentralized") as (a,join):
            c = await join("c")
            data = b"Archived measurements with a signed file grant"
            ref = a.state.import_content(data,"application/octet-stream",a.operator())
            sha = ref["sha256"]
            local_times = LocalWallClock("fast_guest_adjustment")
            reader_clock = local_times.fast
            dispatch, wire = NetworkNode._dispatch, NetworkNode.rpc_contact
            fresh_receipts, expired_receipts, delivered = [], [], []
            async def guest_applies(node,sender,public,method,payload):
                if (node.node_id=="b" and method=="decision" and
                        payload["decision"]["candidate"]["body"]["operation_id"]=="join-file"):
                    saved = reader_clock.set(True)
                    try:
                        return await dispatch(node,sender,public,method,payload)
                    finally:
                        reader_clock.reset(saved)
                return await dispatch(node,sender,public,method,payload)
            async def separate_hosts(node,peer,contact,method,payload):
                # The in-memory transport dispatches in the caller's task. Restore the destination's
                # actual wall clock for the entire signed request/response exchange.
                saved = reader_clock.set(False)
                try:
                    if node.node_id=="b" and peer=="c" and method=="content_chunk" and payload["sha256"]==sha:
                        self.assertNotIn("b",c.network.membership_snapshot().view["members"])
                        valid = verify(payload["transfer_ticket"],a.network.key.public)
                        self.assertGreater(valid["expires"],local_times.time())
                        self.assertEqual((valid["reader"],valid["public_key"],valid["sha256"]),("b",node.key.public,sha))
                        # The authority issued this otherwise identical grant two lifetimes earlier.
                        with patch.object(local_times,"time",return_value=time.time()-2*CHECKPOINT_TTL):
                            expired = a.network._transfer_ticket("content_read/1","b",node.key.public,sha)
                        with self.assertRaises(ResearchError) as refused:
                            await wire(node,peer,contact,method,{**payload,"transfer_ticket":expired})
                        expired_receipts.append(refused.exception.code)
                        delivered.append(payload["offset"])
                    result = await wire(node,peer,contact,method,payload)
                finally:
                    reader_clock.reset(saved)
                if node.node_id=="b" and method=="recover_content" and payload["sha256"]==sha:
                    self.assertTrue(reader_clock.get())
                    expires = verify(result["transfer_ticket"],a.network.key.public)["expires"]
                    fresh_receipts.append((time.time(),expires,local_times.time()))
                return result
            async def write_after_first_checkpoint():
                receipt = await a.state.call("append",{"material":"notes","entry":{
                    "domain":{"body":"new observation"},"content_ref":ref}},a.operator(),"join-file")
                self.assertEqual("committed",receipt["status"])
                self.assertEqual(receipt,c.store.operation_receipt("join-file"))
                self.assertEqual(data,(c.store.content_dir/sha).read_bytes())
                (a.store.content_dir/sha).unlink()
                return receipt
            with patch.object(network,"time",local_times),patch.object(NetworkNode,"_dispatch",guest_applies), \
                 patch.object(NetworkNode,"rpc_contact",separate_hosts):
                b,receipt,installed,_ = await self.join_while_writing(a,join,write_after_first_checkpoint)
            self.assertEqual(1,len(installed))
            self.assertEqual(1,len(fresh_receipts))
            issued_wall,expires,fast_wall = fresh_receipts[0]
            self.assertLess(issued_wall,expires)
            self.assertLess(expires,fast_wall)
            self.assertEqual(["not_member"],expired_receipts)
            self.assertEqual([0],delivered)
            self.assertEqual(data,(b.store.content_dir/sha).read_bytes())
            self.assertEqual(receipt,b.store.operation_receipt("join-file"))
            self.assertEqual(a.network._head_summary(),b.network._head_summary())

    async def test_guest_tries_second_donor_when_the_first_donor_rejects_the_renewed_grant(self):
        await self.check_donor_renewal(withdraw=False)

    async def test_guest_stops_donor_reads_if_the_arbiter_withdraws_the_reference_at_renewal(self):
        await self.check_donor_renewal(withdraw=True)

    async def check_donor_renewal(self, *, withdraw):
        async with self.project("decentralized") as (a,join):
            c,d = await join("c"),await join("d")
            data = b"Shared evidence stored at two live donors"
            ref = a.state.import_content(data,"text/plain",a.operator())
            sha = ref["sha256"]
            clock = LocalWallClock("first_donor_clock")
            wire, verify_at_donor = NetworkNode.rpc_contact, NetworkNode._verify_transfer_ticket
            attempts, renewals, proposal = [], [], {}
            async def create_proposal():
                submitted = await a.state.call("propose",{"material":"claims","entry":{
                    "domain":{"claim":"version one"},"content_ref":ref}},a.operator(),"version-one")
                self.assertEqual("committed",submitted["status"])
                proposal["id"], = submitted["result"]["record_ids"]
                for donor in (c,d):
                    self.assertEqual(submitted,donor.store.operation_receipt("version-one"))
                    self.assertEqual(data,(donor.store.content_dir/sha).read_bytes())
                    self.assertNotIn("b",donor.network.membership_snapshot().view["members"])
                (a.store.content_dir/sha).unlink()
                return submitted
            def check_ticket(node,sender,public,payload,kind="checkpoint_read/1"):
                scoped = (sender=="b" and kind=="content_read/1" and payload.get("sha256")==sha and
                          bool(attempts) and node.node_id==attempts[0]["donor"])
                saved = clock.fast.set(scoped)
                try:
                    return verify_at_donor(node,sender,public,payload,kind)
                finally:
                    clock.fast.reset(saved)
            async def observe(node,peer,contact,method,payload):
                if node.node_id!="b" or payload.get("sha256")!=sha:
                    return await wire(node,peer,contact,method,payload)
                if peer=="a" and method=="recover_content":
                    if withdraw and renewals and "revised" not in proposal:
                        changed = await a.state.call("propose",{"material":"claims","id":proposal["id"],
                            "expected_revision":1,"entry":{"domain":{"claim":"appendix withdrawn"}}},a.operator(),"version-two")
                        self.assertEqual("committed",changed["status"])
                        self.assertTrue(all(n.store.operation_receipt("version-two")==changed for n in (a,c,d)))
                        proposal["revised"] = changed
                    try:
                        result = await wire(node,peer,contact,method,payload)
                    except ResearchError as exc:
                        renewals.append(exc.code)
                        raise
                    self.assertEqual(sha,verify(result["transfer_ticket"],a.network.key.public)["sha256"])
                    renewals.append("granted")
                    return result
                if peer in ("c","d") and method=="content_chunk":
                    donor = c if peer=="c" else d
                    self.assertNotIn("b",donor.network.membership_snapshot().view["members"])
                    ticket = payload.get("transfer_ticket")
                    attempt = {"donor":peer,"has_ticket":bool(ticket),"after_withdrawal":"revised" in proposal}
                    attempts.append(attempt)
                    if ticket:
                        body = verify(ticket,a.network.key.public)
                        self.assertEqual(("b",node.key.public,sha),(body["reader"],body["public_key"],body["sha256"]))
                        self.assertGreater(body["expires"],time.time())
                    try:
                        result = await wire(node,peer,contact,method,payload)
                    except ResearchError as exc:
                        attempt["outcome"] = exc.code
                        raise
                    attempt["outcome"] = "received"
                    return result
                return await wire(node,peer,contact,method,payload)
            with patch.object(network,"time",clock),patch.object(NetworkNode,"_verify_transfer_ticket",check_ticket), \
                 patch.object(NetworkNode,"rpc_contact",observe):
                b,submitted,installed,_ = await self.join_while_writing(a,join,create_proposal)
            self.assertEqual(submitted,b.store.operation_receipt("version-one"))
            self.assertTrue(all(item["has_ticket"] and not item["after_withdrawal"] for item in attempts),attempts)
            if withdraw:
                self.assertEqual(["not_member"],[item["outcome"] for item in attempts])
                self.assertEqual("granted",renewals[0])
                self.assertTrue(renewals[1:] and all(r=="content_not_shared" for r in renewals[1:]),renewals)
                self.assertGreater(len(installed),1)
                self.assertFalse((b.store.content_dir/sha).exists())
                self.assertFalse(any(row[0]==sha for row in access_rows(b.store)))
                self.assertEqual(proposal["revised"],b.store.operation_receipt("version-two"))
                self.assertNotIn("content_ref",b.store.get_record("claims",proposal["id"]))
            else:
                self.assertEqual(["granted","granted"],renewals)
                self.assertEqual(["not_member","not_member","received"],[item["outcome"] for item in attempts])
                self.assertEqual(attempts[0]["donor"],attempts[1]["donor"])
                self.assertNotEqual(attempts[0]["donor"],attempts[2]["donor"])
                self.assertEqual(1,len(installed))
                self.assertEqual(data,b.state.read_content("claims",proposal["id"],b.operator())[0])
            self.assertEqual(a.network._head_summary(),b.network._head_summary())

    async def test_wrong_size_for_a_current_digest_cannot_authorize_a_replica_read_or_start_repair(self):
        for mode in ("centralized","decentralized"):
            with self.subTest(mode=mode):
                async with self.project(mode) as (a,join):
                    b,c = await join("b"),await join("c")
                    args,_,data,ref,receipt = await self.missed_file(a,b,c,"append")
                    sha = ref["sha256"]
                    (a.store.content_dir/sha).unlink()
                    before = [access_rows(n.store) for n in (a,b,c)]
                    with self.trace() as calls, patch.object(a.network,"_ensure_content",wraps=a.network._ensure_content) as work:
                        with self.assertRaises(ResearchError) as refused:
                            await b.network.rpc("a","recover_content",{"sha256":sha,"size":ref["size"]+1})
                    work.assert_not_awaited()
                    self.assertEqual("content_not_shared",refused.exception.code)
                    self.assertEqual([("b","a","recover_content")],[(q["reader"],q["source"],q["method"]) for q in calls])
                    self.assertFalse((a.store.content_dir/sha).exists())
                    self.assertFalse((b.store.content_dir/sha).exists())
                    self.assertEqual(before,[access_rows(n.store) for n in (a,b,c)])
                    self.assertTrue(await b.network.probe())
                    self.assertEqual(receipt,b.store.operation_receipt("published-file"))
                    self.assertEqual(data,b.state.read_content(args["material"],receipt["result"]["record_ids"][0],b.operator())[0])

    async def test_arbiter_close_cancels_queued_repairs_and_drains_active_donor_reads_before_sqlite_and_identity_close(self):
        async with self.project("centralized") as (a,join):
            b,c = await join("b"),await join("c")
            refs = {}
            for n in range(10):
                key = f"repair-{n:02d}"
                data = key.encode()
                ref = a.state.import_content(data,"text/plain",a.operator())
                published = await a.state.call("append",{"material":"notes","entry":{
                    "domain":{"body":key},"content_ref":ref}},a.operator(),key)
                self.assertEqual("committed",published["status"])
                self.assertEqual(published,c.store.operation_receipt(key))
                self.assertEqual(data,(c.store.content_dir/ref["sha256"]).read_bytes())
                refs[ref["sha256"]] = ref
                for node in (a,b):
                    (node.store.content_dir/ref["sha256"]).unlink()
            all_started, slots_full, cancelling, hold, cleanup = (asyncio.Event() for _ in range(5))
            attempted, arrived, stopping, exited = set(), set(), set(), set()
            ensure, donor = a.network._ensure_content, c.network._dispatch
            async def preparing(reference,fetch,**kwargs):
                async def before_fetch(destination):
                    attempted.add(reference["sha256"])
                    if len(attempted)==len(refs):
                        all_started.set()
                    return await fetch(destination)
                return await ensure(reference,before_fetch,**kwargs)
            async def serving(sender,public,method,payload):
                result = await donor(sender,public,method,payload)
                if sender == "a" and method == "content_chunk" and payload["sha256"] in refs:
                    sha = payload["sha256"]
                    self.assertNotIn(sha,arrived)
                    arrived.add(sha)
                    if len(arrived)==8:
                        slots_full.set()
                    try:
                        await hold.wait()
                    except asyncio.CancelledError:
                        stopping.add(sha)
                        if len(stopping)==8:
                            cancelling.set()
                        await cleanup.wait()
                        raise
                    finally:
                        exited.add(sha)
                return result
            with patch.object(a.network,"_ensure_content",preparing),patch.object(c.network,"_dispatch",serving):
                requests = [asyncio.create_task(b.network.rpc("a","recover_content",{"sha256":sha,"size":ref["size"]}))
                            for sha,ref in refs.items()]
                closing = None
                try:
                    await asyncio.wait_for(all_started.wait(),3)
                    await asyncio.wait_for(slots_full.wait(),3)
                    self.assertEqual(8,len(arrived))
                    self.assertEqual(set(refs),set(a.network._serving_repairs))
                    queued = set(refs)-arrived
                    self.assertEqual(2,len(queued))
                    self.assertTrue(all(not req.done() for req in requests))
                    closing = asyncio.create_task(a.close())
                    await asyncio.wait_for(cancelling.wait(),3)
                    self.assertFalse(closing.done())
                    self.assertFalse(exited)
                    self.assertEqual(arrived,stopping)
                    self.assertTrue(queued.isdisjoint(arrived))
                    self.assertIsNotNone(a.network._lock_fd)
                    self.assertIsNotNone(a._lock)
                    self.assertIsNotNone(a._storage_lock)
                    self.assertEqual(1,a.store.db.execute("SELECT 1").fetchone()[0])
                finally:
                    hold.set()
                    cleanup.set()
                    results = await asyncio.wait_for(asyncio.gather(*requests,return_exceptions=True),5)
                    if closing is not None:
                        await asyncio.wait_for(closing,5)
            self.assertEqual(arrived,exited)
            self.assertTrue(queued.isdisjoint(arrived))
            self.assertTrue(all(isinstance(r,(ResearchError,asyncio.CancelledError)) for r in results),results)
            self.assertFalse(a.network._serving_repairs)
            self.assertTrue(all(not (a.store.content_dir/sha).exists() for sha in refs))
            self.assertIsNone(a.network._lock_fd)
            self.assertIsNone(a._storage_lock)
            self.assertIsNone(a._lock)
            with self.assertRaises(sqlite3.ProgrammingError):
                a.store.db.execute("SELECT 1")

    async def test_receiver_of_a_forwarded_valid_decision_confirms_file_availability_with_the_actual_arbiter(self):
        for mode in ("centralized","decentralized"):
            for forwarder_state in ("missing","retired"):
                with self.subTest(mode=mode,forwarder=forwarder_state):
                    async with self.project(mode) as (a,join):
                        b,c = await join("b"),await join("c")
                        data = b"Evidence still referenced at the arbiter"
                        ref = a.state.import_content(data,"text/plain",a.operator())
                        sha = ref["sha256"]
                        receipts = {}
                        async with self.partition(a,b):
                            receipts["forwarded"] = await a.state.call("propose",{"material":"claims","entry":{
                                "domain":{"claim":"first"},"content_ref":ref}},a.operator(),"forwarded")
                            first = receipts["forwarded"]
                            self.assertEqual("committed",first["status"])
                            self.assertEqual(first,c.store.operation_receipt("forwarded"))
                            rid, = first["result"]["record_ids"]
                            position = a.network._head_summary()["position"]
                            decision = c.store.get_local("protocol_decisions",str(position))
                            self.assertEqual(a.store.get_local("protocol_decisions",str(position)),decision)
                            if forwarder_state=="missing":
                                (c.store.content_dir/sha).unlink()
                            else:
                                receipts["revision"] = await a.state.call("propose",{"material":"claims","id":rid,
                                    "expected_revision":1,"entry":{"domain":{"claim":"updated"}}},a.operator(),"revision")
                                self.assertEqual("committed",receipts["revision"]["status"])
                                self.assertEqual(receipts["revision"],c.store.operation_receipt("revision"))
                                self.assertNotIn("content_ref",c.store.get_record("claims",rid))
                                self.assertEqual(data,(c.store.content_dir/sha).read_bytes())
                                a.network.transport.blocked.add(c.network.key.public)
                                receipts["independent-reference"] = await a.state.call("append",{"material":"notes","entry":{
                                    "domain":{"body":"independent observation"},"content_ref":ref}},a.operator(),"independent-reference")
                                self.assertEqual("committed",receipts["independent-reference"]["status"])
                                self.assertIsNone(c.store.operation_receipt("independent-reference"))
                        try:
                            self.assertIsNone(b.store.operation_receipt("forwarded"))
                            with self.trace() as calls:
                                original = await asyncio.wait_for(c.network.rpc("b","decision",{"decision":decision}),3)
                            self.assertEqual(first,original)
                            self.assertEqual(first,b.store.operation_receipt("forwarded"))
                            self.assertEqual(position,b.network._head_summary()["position"])
                            self.assertEqual(data,(b.store.content_dir/sha).read_bytes())
                            self.assertFalse(any(q["method"]=="checkpoint_manifest" for q in calls),calls)
                            readers = [q for q in calls if q["reader"]=="b" and q["method"]=="content_chunk" and q["sha"]==sha]
                            self.assertTrue(any(q["source"]=="a" and q.get("received") for q in readers),calls)
                            if mode=="centralized":
                                self.assertEqual({"a"},{q["source"] for q in readers})
                            else:
                                self.assertFalse(any(q["source"]=="c" and q.get("received") for q in readers))
                            self.assertTrue(await b.network.probe())
                        finally:
                            a.network.transport.blocked.discard(c.network.key.public)
                        self.assertTrue(await c.network.probe())
                        for node in (a,b,c):
                            for key,receipt in receipts.items():
                                self.assertEqual(receipt,node.store.operation_receipt(key))
                            self.assertEqual(a.network._head_summary(),node.network._head_summary())
