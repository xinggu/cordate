"""Attachment reads follow the confirmed revision of the record being edited."""
import asyncio
from contextlib import asynccontextmanager
import unittest
from unittest.mock import patch

import test_network as fixtures
from test_attachment_corrections import correction, operator
from test_content_access import access_rows
from cordate.network.node import CHUNK
from cordate.state import SQLiteStore


class AttachmentRevisionRaceTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def pair(self, mode, mutate=None, *, observer=False):
        fixture = fixtures.NetworkTests()
        await fixture.asyncSetUp()
        try:
            a = await fixture.add("a", mode=mode, mutate=mutate)
            b = await fixture.add("b", a, mode=mode, mutate=mutate)
            if observer:
                yield a, b, await fixture.add("c",a,mode=mode,mutate=mutate)
            else:
                yield a, b
        finally:
            await fixture.asyncTearDown()

    async def original(self, node, key, ref=None):
        entry = {"domain":{"contribution":key}}
        if ref is not None:
            entry["content_ref"] = ref
        receipt = await node.state.call("append",{"material":"discussion","entry":entry},operator(node.node_id,"owner"),key)
        self.assertEqual("committed",receipt["status"])
        return receipt["result"]["record_ids"][0]

    def replacement(self, rid, text, ref=None):
        body = {"domain":{"contribution":text}}
        if ref is not None:
            body["content_ref"] = ref
        return {"material":"discussion","id":rid,"expected_revision":1,"replacement":body}

    async def test_batched_decision_rechecks_only_after_the_outer_transaction_settles(self):
        async with self.pair("centralized") as (a,b):
            rid = await self.original(a,"record")
            actor = operator("b","author")
            ref = b.state.import_content(b"new measurements","text/plain",actor)
            entered, stop, release = (asyncio.Event() for _ in range(3))
            rpc = a.rpc_contact
            async def held(member,contact,method,payload):
                if method == "content_chunk":
                    entered.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        stop.set()
                        raise
                return await rpc(member,contact,method,payload)
            winner = self.replacement(rid,"new version")
            with patch.object(a,"rpc_contact",held):
                edit = asyncio.create_task(b.state.call("replace",self.replacement(rid,"waiting",ref),actor,"waiting"))
                try:
                    await asyncio.wait_for(entered.wait(),2)
                    # Keep the tentative batch local. Rolling back its outer transaction
                    # discards the signed decision and its revision and must not abort the read.
                    with patch.object(a,"replicate"), self.assertRaises(RuntimeError), a.store.transaction():
                        await a.state.call("replace",winner,operator("a","winner"),"winner")
                        await asyncio.sleep(0)
                        self.assertFalse(stop.is_set())
                        raise RuntimeError("rollback this batch")
                    await asyncio.sleep(0)
                    self.assertFalse(stop.is_set())
                    self.assertEqual(1,a.store.record_revision("discussion",rid,"shared"))
                    self.assertIsNone(a.store.operation_receipt("winner"))
                    with patch.object(a,"replicate"), a.store.transaction():
                        result = await a.state.call("replace",winner,operator("a","winner"),"winner")
                        self.assertEqual("committed",result["status"])
                        await asyncio.sleep(0)
                        self.assertFalse(stop.is_set())
                    await asyncio.wait_for(stop.wait(),2)
                    stale = await asyncio.wait_for(edit,3)
                    self.assertEqual("conflict",stale["error"]["details"][0]["code"])
                finally:
                    release.set()
                    await asyncio.gather(edit,return_exceptions=True)

    async def test_rolled_back_apply_does_not_retire_staging_until_the_decision_is_recovered(self):
        async with self.pair("decentralized") as (a,b):
            rid = await self.original(a,"original")
            actor = operator("b","author")
            ref = b.state.import_content(b"attachment in flight","text/plain",actor)
            entry = self.replacement(rid,"still pending",ref)
            started, stopped, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
            rpc = a.rpc_contact
            async def held(member,contact,method,payload):
                if method == "content_chunk":
                    started.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        stopped.set()
                        raise
                return await rpc(member,contact,method,payload)
            save = a.store.save_receipt
            def interrupt(op,receipt):
                if op == "winner":
                    raise RuntimeError("interrupted receipt transaction")
                return save(op,receipt)
            with patch.object(a,"rpc_contact",held):
                waiting = asyncio.create_task(b.state.call("replace",entry,actor,"waiting"))
                try:
                    await asyncio.wait_for(started.wait(),2)
                    with patch.object(a.store,"save_receipt",interrupt), self.assertRaises(RuntimeError):
                        await a.state.call("replace",self.replacement(rid,"confirmed later"),operator("a","winner"),"winner")
                    self.assertEqual(1,a.store.record_revision("discussion",rid,"shared"))
                    self.assertFalse(stopped.is_set())
                    self.assertIsNone(a.store.operation_receipt("winner"))
                    await a.committer.recover()
                    await asyncio.wait_for(stopped.wait(),2)
                    result = await asyncio.wait_for(waiting,2)
                finally:
                    release.set()
                    await asyncio.gather(waiting,return_exceptions=True)
            self.assertEqual("conflict",result["error"]["details"][0]["code"])
            self.assertEqual(result,b.store.operation_receipt("waiting"))
            self.assertEqual("committed",a.store.operation_receipt("winner")["status"])

    async def test_shutdown_drains_revision_staging_before_releasing_the_node(self):
        async with self.pair("decentralized") as (a,b):
            rid = await self.original(a,"old")
            actor = operator("b","author")
            ref = b.state.import_content(b"not yet committed","text/plain",actor)
            started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
            rpc = a.rpc_contact
            async def delayed(member,contact,method,payload):
                if method == "content_chunk":
                    reply = await rpc(member,contact,method,payload)
                    started.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        cancelled.set()
                        await release.wait()
                    return reply
                return await rpc(member,contact,method,payload)
            with patch.object(a,"rpc_contact",delayed):
                sending = asyncio.create_task(b.state.call("replace",self.replacement(rid,"pending",ref),actor,"pending"))
                closing = None
                try:
                    await asyncio.wait_for(started.wait(),2)
                    closing = asyncio.create_task(a.close())
                    await asyncio.wait_for(cancelled.wait(),2)
                    self.assertFalse(closing.done())
                    self.assertIsNotNone(a._lock_fd)
                finally:
                    release.set()
                    if closing is not None:
                        await closing
                    result = await asyncio.wait_for(sending,2)
            self.assertEqual("unknown",result["status"])
            self.assertFalse(a.committer._attachment_stages)
            self.assertIsNone(a._lock_fd)
            self.assertIsNone(a.store.operation_receipt("pending"))
            self.assertFalse((a.store.content_dir/ref["sha256"]).exists())
            self.assertFalse(a.store.has_content_access(ref["sha256"],{"kind":actor.kind,"id":actor.actor_id}))

    async def test_staged_yes_keeps_attachment_access_pending_until_apply_commits(self):
        async with self.pair("centralized",observer=True) as (a,b,c):
            actor = operator("b","author")
            ref = b.state.import_content(b"appendix","text/plain",actor)
            entry = {"material":"discussion","entry":{"domain":{"contribution":"attached"},"content_ref":ref}}
            grant = (ref["sha256"],actor.kind,actor.actor_id)
            old = {node.node_id:access_rows(node.store) for node in (a,b,c)}
            with patch.object(a.store,"save_receipt",side_effect=RuntimeError("interrupt before applying")), self.assertRaises(RuntimeError):
                await b.state.call("append",entry,actor,"staged")
            observer = SQLiteStore(a.store.path)
            try:
                self.assertEqual(old["a"],access_rows(observer))
                self.assertIsNone(observer.operation_receipt("staged"))
                pos = str(a.committer.head()["position"]+1)
                self.assertEqual("YES",observer.get_local("protocol_votes",pos)["body"]["vote"])
                self.assertEqual(ref["sha256"],observer.get_local("protocol_effects",pos)["content_access"]["sha"])
                await a.committer.recover()
                result = await b.state.call("append",entry,actor,"staged")
                self.assertEqual("committed",result["status"])
                self.assertEqual(result,observer.operation_receipt("staged"))
                self.assertIsNone(observer.get_local("protocol_effects",pos))
                for node in (a,b,c):
                    self.assertEqual(result,node.store.operation_receipt("staged"))
                    self.assertEqual(1,len(node.store.list_records("discussion")))
                    self.assertEqual(set(old[node.node_id])|{grant},set(access_rows(node.store)))
            finally:
                observer.close()

    async def test_winning_edit_retires_stalled_first_or_later_chunk_before_any_late_reply(self):
        cases = (("centralized","inherited","a",0), ("decentralized","inherited","b",CHUNK),
                 ("centralized","supplied","b",0), ("decentralized","supplied","b",CHUNK))
        for mode, kind, origin, offset in cases:
            with self.subTest(mode=mode, kind=kind, origin=origin, offset=offset):
                async with self.pair(mode) as (a,b):
                    actor = operator(origin,"editor")
                    data = b"a"*CHUNK + b"b"*CHUNK + b"tail"
                    writer = a if origin == "a" else b
                    if kind == "inherited":
                        ref = a.state.import_content(data,"application/octet-stream",operator("a","owner"))
                        rid = await self.original(a,"initial",ref)
                        (a.store.content_dir/ref["sha256"]).unlink()
                        edit = correction(rid,"inherited attachment")
                    else:
                        ref = b.state.import_content(data,"application/octet-stream",actor)
                        rid = await self.original(a,"initial")
                        edit = self.replacement(rid,"new attachment",ref)
                    grants = [access_rows(n.store) for n in (a,b)]
                    entered, cancelled, release, cleanup = (asyncio.Event() for _ in range(4))
                    wire, reads = a.rpc_contact, []

                    async def pause(peer,contact,method,payload):
                        if method == "content_chunk" and payload["sha256"] == ref["sha256"]:
                            self.assertEqual("b",peer)
                            reads.append(payload["offset"])
                            if payload["offset"] == offset:
                                entered.set()
                                try:
                                    await release.wait()
                                except asyncio.CancelledError:
                                    cancelled.set()
                                    await cleanup.wait()
                                    raise
                        return await wire(peer,contact,method,payload)

                    with patch.object(a,"rpc_contact",pause), patch.object(a,"_heartbeat_interval",.04):
                        stale = asyncio.create_task(writer.state.call("replace",edit,actor,"losing-edit"))
                        try:
                            await asyncio.wait_for(entered.wait(),2)
                            won = await asyncio.wait_for(a.state.call("replace",self.replacement(rid,"supersedes"),
                                                                      operator("a","winner"),"winning-edit"),2)
                            self.assertEqual("committed",won["status"])
                            await asyncio.wait_for(cancelled.wait(),2)
                            self.assertFalse(stale.done())
                            self.assertIsNone(a.store.operation_receipt("losing-edit"))
                            cleanup.set()
                            done,_ = await asyncio.wait((stale,),timeout=2)
                            self.assertTrue(done,"The original caller needs a receipt while the old source is still held")
                        finally:
                            cleanup.set()
                            release.set()
                            receipt = await asyncio.wait_for(stale,3)
                        self.assertEqual("rejected",receipt["status"])
                        self.assertEqual("conflict",receipt["error"]["details"][0]["code"])
                        self.assertEqual(receipt,await writer.state.call("replace",edit,actor,"losing-edit"))
                    self.assertEqual([0,CHUNK] if offset else [0],reads)
                    self.assertFalse((a.store.content_dir/ref["sha256"]).exists())
                    for node, original_grants in zip((a,b),grants):
                        self.assertEqual(receipt,node.store.operation_receipt("losing-edit"))
                        self.assertEqual(won,node.store.operation_receipt("winning-edit"))
                        self.assertEqual(original_grants,access_rows(node.store))
                        self.assertEqual(2,len(node.store.list_records("discussion")))

    async def test_unconfirmed_same_record_write_and_another_committed_record_leave_read_running(self):
        async with self.pair("centralized") as (a,b):
            target = await self.original(a,"target")
            other = await self.original(a,"unrelated")
            actor = operator("b","editor")
            data = b"new content"
            ref = b.state.import_content(data,"application/octet-stream",actor)
            edit = self.replacement(target,"valid edit",ref)
            held, release, registered, abandon = (asyncio.Event() for _ in range(4))
            wire, submit, reads, cancelled = a.rpc_contact, a.committer.submit, [], asyncio.Event()

            async def hold_file(peer,contact,method,payload):
                if method == "content_chunk":
                    reads.append(payload["offset"])
                    held.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        cancelled.set()
                        raise
                return await wire(peer,contact,method,payload)

            async def hold_registered(command, op):
                if op == "unconfirmed":
                    registered.set()
                    await abandon.wait()
                return await submit(command,op)

            with patch.object(a,"rpc_contact",hold_file), patch.object(a.committer,"submit",hold_registered), \
                 patch.object(a,"_heartbeat_interval",.04):
                valid = asyncio.create_task(b.state.call("replace",edit,actor,"valid"))
                awaiting = None
                try:
                    await asyncio.wait_for(held.wait(),2)
                    awaiting = asyncio.create_task(a.state.call("replace",self.replacement(target,"unconfirmed draft"),
                                                               operator("a","writer"),"unconfirmed"))
                    await asyncio.wait_for(registered.wait(),2)
                    self.assertIsNotNone(a.store.operation("unconfirmed"))
                    self.assertIsNone(a.store.operation_receipt("unconfirmed"))
                    independent = await a.state.call("replace",self.replacement(other,"other result"),
                                                     operator("a","writer"),"independent")
                    self.assertEqual("committed",independent["status"])
                    await asyncio.sleep(.12)
                    self.assertFalse(cancelled.is_set())
                    self.assertFalse(valid.done())
                finally:
                    if awaiting is not None:
                        awaiting.cancel()
                        await asyncio.gather(awaiting,return_exceptions=True)
                    release.set()
                    receipt = await asyncio.wait_for(valid,3)
            self.assertEqual("committed",receipt["status"])
            self.assertEqual(receipt,a.store.operation_receipt("valid"))
            self.assertEqual(receipt,b.store.operation_receipt("valid"))
            self.assertEqual([0],reads)
            self.assertEqual(data,(a.store.content_dir/ref["sha256"]).read_bytes())

    async def test_other_valid_revision_using_same_digest_completes_from_the_existing_prefix(self):
        for owner in ("stale","valid"):
            with self.subTest(first_reader=owner):
                await self.check_shared_file(owner)

    async def check_shared_file(self, owner):
        async with self.pair("decentralized") as (a,b):
            data = b"x"*CHUNK + b"y"*CHUNK + b"tail"
            ref = a.state.import_content(data,"application/octet-stream",operator("a","owner"))
            replaced = await self.original(a,"to-replace",ref)
            retained = await self.original(a,"to-retain",ref)
            destination = a.store.content_dir/ref["sha256"]
            destination.unlink()
            grants = [access_rows(n.store) for n in (a,b)]
            held, release, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
            wire, register = a.rpc_contact, a.committer.submit
            served = []

            async def pause_tail(peer,contact,method,payload):
                if method == "content_chunk" and payload["offset"] == CHUNK:
                    held.set()
                    await release.wait()
                result = await wire(peer,contact,method,payload)
                if method == "content_chunk":
                    served.append(payload["offset"])
                return result

            async def observe_second(command, operation_id):
                if operation_id in ("stale","valid") and operation_id != owner:
                    second_started.set()
                return await register(command,operation_id)

            def start(op):
                record = retained if op == "valid" else replaced
                return asyncio.create_task(a.state.call("replace",correction(record,op),operator("a",op),op))

            with patch.object(a,"rpc_contact",pause_tail), patch.object(a.committer,"submit",observe_second), \
                 patch.object(a,"_heartbeat_interval",.04):
                tasks = {owner:start(owner)}
                try:
                    await asyncio.wait_for(held.wait(),2)
                    other = "stale" if owner == "valid" else "valid"
                    tasks[other] = start(other)
                    await asyncio.wait_for(second_started.wait(),2)
                    won = await a.state.call("replace",self.replacement(replaced,"without attachment"),operator("a","winner"),"won")
                    self.assertEqual("committed",won["status"])
                    done,_ = await asyncio.wait((tasks["stale"],),timeout=2)
                    self.assertTrue(done,"The obsolete edit cannot wait on the other record's file")
                    self.assertFalse(tasks["valid"].done())
                    self.assertFalse(destination.exists())
                finally:
                    release.set()
                    await asyncio.wait_for(asyncio.gather(*tasks.values()),3)
            stale, complete = tasks["stale"].result(), tasks["valid"].result()
            self.assertEqual("rejected",stale["status"])
            self.assertEqual("conflict",stale["error"]["details"][0]["code"])
            self.assertEqual("committed",complete["status"])
            self.assertEqual([0,CHUNK,2*CHUNK],served)
            self.assertEqual(data,destination.read_bytes())
            for node, original_grants in zip((a,b),grants):
                self.assertEqual(original_grants,access_rows(node.store))
                self.assertEqual(complete,node.store.operation_receipt("valid"))
                self.assertEqual(stale,node.store.operation_receipt("stale"))
                self.assertEqual(4,len(node.store.list_records("discussion")))

    @staticmethod
    def proposals(config):
        config.states["claims"] = {
            "id":"claims", "scope":"shared", "kind":"list", "domain_fields":{"claim":{"type":"string"}},
            "initial_status":"accepted", "status_values":["pending","returned","accepted"],
            "proposal":{"pending":"pending","returned":["returned"]},
            "status_transitions":[{"from":["pending"],"to":"accepted"},{"from":["pending"],"to":"returned"}],
        }

    async def test_author_revision_during_promotion_does_not_restore_the_superseded_file(self):
        async with self.pair("centralized",mutate=self.proposals) as (a,b):
            author, reviewer = operator("a","author"), operator("b","reviewer")
            ref = a.state.import_content(b"earlier appendix","text/plain",author)
            initial = await a.state.call("propose",{"material":"claims","entry":{
                "domain":{"claim":"first version"},"content_ref":ref}},author,"propose")
            rid, = initial["result"]["record_ids"]
            path = a.store.content_dir/ref["sha256"]
            path.unlink()
            original_grants = [access_rows(n.store) for n in (a,b)]
            promote = {"material":"claims","id":rid,"status":"accepted","expected_revision":1}
            entered, release = asyncio.Event(), asyncio.Event()
            wire = a.rpc_contact
            async def pause(peer,contact,method,payload):
                if method == "content_chunk" and payload["sha256"] == ref["sha256"]:
                    entered.set()
                    await release.wait()
                return await wire(peer,contact,method,payload)
            with patch.object(a,"rpc_contact",pause), patch.object(a,"_heartbeat_interval",.04):
                task = asyncio.create_task(b.state.call("set_status",promote,reviewer,"approval"))
                try:
                    await asyncio.wait_for(entered.wait(),2)
                    change = await a.state.call("propose",{"material":"claims","id":rid,"expected_revision":1,
                                                "entry":{"domain":{"claim":"revised evidence"}}},author,"revise")
                    self.assertEqual([rid],change["result"]["record_ids"])
                    self.assertEqual(2,change["result"]["proposal_revision"])
                    done,_ = await asyncio.wait((task,),timeout=2)
                    self.assertTrue(done,"A review of revision one must finish once revision two is confirmed")
                finally:
                    release.set()
                    result = await asyncio.wait_for(task,3)
            self.assertEqual("rejected",result["status"])
            self.assertEqual("conflict",result["error"]["details"][0]["code"])
            self.assertFalse(path.exists())
            for n, grants in zip((a,b),original_grants):
                self.assertEqual(result,n.store.operation_receipt("approval"))
                self.assertEqual(grants,access_rows(n.store))
                current = n.store.get_record("claims",rid)
                self.assertEqual(("proposal","pending",2),(current["record_state"],current["status"],current["proposal_revision"]))
                self.assertNotIn("content_ref", current)

    async def test_proposal_file_transfer_uses_the_authors_submitted_revision_even_after_return(self):
        async with self.pair("centralized",mutate=self.proposals,observer=True) as (a,b,c):
            author, reviewer = operator("b","author"), operator("a","reviewer")
            initial = await b.state.call("propose",{"material":"claims","entry":{"domain":{"claim":"first"}}},author,"propose")
            rid, = initial["result"]["record_ids"]
            args = {"material":"claims","id":rid}
            previous = b.state.import_content(b"version two","text/plain",author)
            second = await b.state.call("propose",{**args,"expected_revision":1,
                "entry":{"domain":{"claim":"second"},"content_ref":previous}},author,"second")
            self.assertEqual(2,second["result"]["proposal_revision"])
            stale_file = b.state.import_content(b"discarded edit from version one","text/plain",author)
            stale = {**args,"expected_revision":1,"entry":{"domain":{"claim":"outdated"},"content_ref":stale_file}}
            grants = {n.node_id:access_rows(n.store) for n in (a,b,c)}
            reads = []
            wire = type(a).rpc_contact
            async def observe(node,peer,contact,method,payload):
                if method == "content_chunk" and payload["sha256"] == stale_file["sha256"]:
                    reads.append((node.node_id,peer,payload["offset"]))
                return await wire(node,peer,contact,method,payload)
            with patch.object(type(a),"rpc_contact",observe):
                rejected = await b.state.call("propose",stale,author,"stale-other-file")
                self.assertEqual(rejected,await b.state.call("propose",stale,author,"stale-other-file"))
            self.assertEqual("rejected",rejected["status"])
            self.assertEqual("conflict",rejected["error"]["details"][0]["code"])
            with self.subTest(transfer="obsolete proposal"):
                self.assertEqual([],reads)
            for node in (a,b,c):
                with self.subTest(stale_file_at=node.node_id):
                    self.assertEqual(rejected,node.store.operation_receipt("stale-other-file"))
                    self.assertEqual(grants[node.node_id],access_rows(node.store))
                    self.assertEqual(node is b,(node.store.content_dir/stale_file["sha256"]).is_file())

            returned = await a.state.call("set_status",{**args,"status":"returned","expected_revision":2},reviewer,"send-back")
            self.assertEqual("committed",returned["status"])
            proposal = (await b.state.call("get",args,author))["record"]
            self.assertEqual(("returned",2),(proposal["status"],proposal["proposal_revision"]))
            self.assertGreater(b.store.record_revision("claims",rid,"shared"),proposal["proposal_revision"])
            data = b"complete revised appendix"
            updated_file = b.state.import_content(data,"text/plain",author)
            updated = {**args,"expected_revision":proposal["proposal_revision"],
                       "entry":{"domain":{"claim":"corrected on return"},"content_ref":updated_file}}
            fixed = await b.state.call("propose",updated,author,"returned-revision")
            self.assertEqual("committed",fixed["status"])
            self.assertEqual([rid],fixed["result"]["record_ids"])
            self.assertGreater(fixed["result"]["proposal_revision"],proposal["proposal_revision"])
            for node in (a,b,c):
                self.assertEqual(fixed,node.store.operation_receipt("returned-revision"))
                row = node.store.get_record("claims",rid)
                self.assertEqual(("proposal","pending",updated_file),(row["record_state"],row["status"],row["content_ref"]))
                self.assertEqual(data,(node.store.content_dir/updated_file["sha256"]).read_bytes())

    async def test_rejected_shared_append_keeps_the_original_attachment_grant_only_at_the_uploader(self):
        async with self.pair("decentralized",observer=True) as (a,b,c):
            actor = operator("b","uploader")
            data = b"rejected observation"
            ref = b.state.import_content(data,"text/plain",actor)
            grants = {n.node_id:access_rows(n.store) for n in (a,b,c)}
            self.assertIn((ref["sha256"],"operator","uploader"),grants["b"])
            entry = {"material":"discussion","entry":{"domain":{"contribution":"result","undeclared":"invalid"},
                                                      "content_ref":ref}}
            receipt = await b.state.call("append",entry,actor,"invalid-note")
            self.assertEqual("rejected",receipt["status"])
            self.assertEqual("invalid_record",receipt["error"]["details"][0]["code"])
            self.assertEqual(receipt,await b.state.call("append",entry,actor,"invalid-note"))
            self.assertEqual(data,(b.store.content_dir/ref["sha256"]).read_bytes())
            for node in (a,b,c):
                with self.subTest(member=node.node_id):
                    self.assertEqual(receipt,node.store.operation_receipt("invalid-note"))
                    self.assertFalse(node.store.list_records("discussion"))
                    self.assertEqual(grants[node.node_id],access_rows(node.store))
