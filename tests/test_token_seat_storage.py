"""Token identity storage at the certified journal/checkpoint boundary."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_network as network_tests
from cordate.errors import ResearchError
from cordate.network import join_token, MemoryTransport, NetworkNode, SigningKey
from cordate.state import SQLiteStore, StateService, token_seats
from cordate.util import digest


class TokenSeatStorageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = SQLiteStore(self.root/"node.sqlite")
        self.addCleanup(self.store.close)
        self.token = digest("token")
        self.used = {f"member-{i:04}":digest(i) for i in range(5000)}

    def staging(self,name):
        store = SQLiteStore(self.root/name)
        self.addCleanup(store.close)
        return store

    def test_lookup_is_bounded_and_conflicts_and_limits_survive_checkpoint(self):
        token,store = self.token,self.store
        store.put_shared(token_seats.LEGACY+token,self.used)
        token_seats.normalize(store,token)
        self.assertIsNone(store.get_shared(token_seats.LEGACY+token))
        self.assertEqual(len(self.used),token_seats.count(store,token))
        before = store.shared_digest()
        store.rebuild_fingerprint()
        self.assertEqual(before,store.shared_digest())
        path = self.root/"seats"
        store.export_checkpoint(path,max_row_bytes=2048)
        self.assertLess(path.stat().st_size,len(self.used)*92)
        rebuilt = self.staging("import.sqlite")
        rebuilt.import_checkpoint(path,max_row_bytes=2048)
        self.assertEqual(store.shared_digest(),rebuilt.shared_digest())
        ticks=[]
        rebuilt.db.set_progress_handler(lambda:ticks.append(1) or 0,100)
        try:
            self.assertEqual((False,5000,False),token_seats.check(rebuilt,token,5000,"member-4999",digest(4999)))
            self.assertEqual((True,5000,False),token_seats.check(rebuilt,token,5001,"fresh",digest("fresh")))
            for name,key,code in [("fresh",digest(4999),"node_identity_mismatch"),
                                  ("member-4999",digest("other"),"node_identity_mismatch"),
                                  ("fresh",digest("fresh"),"join_token_full")]:
                with self.assertRaises(ResearchError) as denied:
                    token_seats.check(rebuilt,token,5000,name,key)
                self.assertEqual(code,denied.exception.code)
        finally:
            rebuilt.db.set_progress_handler(None,0)
        self.assertLess(len(ticks),6)
        changes = store.db.total_changes
        store.install_staged_store(rebuilt.path)
        self.assertLess(store.db.total_changes-changes,10)


    def test_checkpoint_replaces_token_dictionary_and_rows_as_one_unit(self):
        first, second = self.token, digest("second")
        store = self.store
        self.assertFalse(token_seats.has_tables(store.db))
        self.assertNotIn("token_seats",store.snapshot())
        token_seats.consume(store,first,"same-node",digest("old-first"))
        token_seats.consume(store,second,"same-node",digest("old-second"))
        initial = store.shared_digest()
        other = self.staging("other.sqlite")
        # The physical integer ids for these two tokens have opposite assignments.
        token_seats.consume(other,second,"same-node",digest("new-second"))
        token_seats.consume(other,first,"same-node",digest("new-first"))
        full = self.staging("snapshot.sqlite")
        full.install_snapshot(other.snapshot())
        self.assertEqual(other.shared_digest(),full.shared_digest())
        def interrupt():
            self.assertEqual(digest("new-first"),token_seats.endpoint_for(store,first,"same-node"))
            raise RuntimeError("interrupted install")
        with self.assertRaisesRegex(RuntimeError,"interrupted install"):
            store.install_staged_store(other.path,persist_evidence=interrupt)
        self.assertEqual(initial,store.shared_digest())
        self.assertEqual(digest("old-first"),token_seats.endpoint_for(store,first,"same-node"))
        store.install_staged_store(full.path)
        self.assertEqual(digest("new-second"),token_seats.endpoint_for(store,second,"same-node"))
        store.rebuild_fingerprint()
        self.assertEqual(full.shared_digest(),store.shared_digest())
        empty = self.staging("empty.sqlite")
        store.install_staged_store(empty.path)
        self.assertIsNone(token_seats.endpoint_for(store,first,"same-node"))
        self.assertEqual(empty.shared_digest(),store.shared_digest())

    def test_historical_map_roundtrip_and_failed_batch_leave_no_partial_seats(self):
        token,store = self.token,self.store
        store.put_shared(token_seats.LEGACY+token,self.used)
        path = self.root/"legacy"
        store.export_checkpoint(path,max_row_bytes=2048)
        rebuilt = self.staging("legacy.sqlite")
        rebuilt.import_checkpoint(path,max_row_bytes=2048)
        self.assertEqual(store.shared_digest(),rebuilt.shared_digest())
        self.assertEqual(self.used,rebuilt.get_shared(token_seats.LEGACY+token))
        self.assertIsNone(token_seats.count(rebuilt,token))
        before = rebuilt.shared_digest()
        with self.assertRaisesRegex(RuntimeError,"interrupted"):
            with rebuilt.transaction():
                token_seats.normalize(rebuilt,token)
                raise RuntimeError("interrupted")
        self.assertEqual(before,rebuilt.shared_digest())
        self.assertIsNone(token_seats.endpoint_for(rebuilt,token,"member-0000"))
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        pairs = next(row["items"] for row in rows if row.get("table")=="token_pairs")
        pairs[1][1] = pairs[0][1]
        path.write_text("".join(json.dumps(row,separators=(",",":"))+"\n" for row in rows))
        invalid = self.staging("invalid.sqlite")
        with self.assertRaises(ResearchError):
            invalid.import_checkpoint(path,max_row_bytes=2048)
        self.assertIsNone(invalid.get_shared(token_seats.LEGACY+token))


class SignedQuotaMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_join_can_convert_and_consume_last_seat_in_same_decision(self):
        f = network_tests.NetworkTests()
        await f.asyncSetUp()
        self.addAsyncCleanup(f.asyncTearDown)
        a = await f.add("a")
        code = join_token.issue(a, 2, trusted_replica=True)
        token = code["token_id"]
        a.store.put_shared(token_seats.LEGACY+token,{"previous":digest("previous endpoint")})
        key = SigningKey()
        member = "newcomer"
        invitation = join_token.exchange(a,member,key.public,{"secret":join_token.decode(code["token"])["secret"]})["join"]["invitation"]
        self.assertIsNone(token_seats.count(a.store,token))
        a.contacts[member] = {"endpoint_id":key.public,"public_key":key.public,"addresses":["memory:test"],"relay_url":None}
        before = a._head_summary()["position"]
        result = await a._admit_member(member,key.public,{"invitation":invitation,"common_version":a.state.common_version,
                          "checkpoint_receipts_by_id":True,"ready_proof":key.envelope(a._join_boundary(member))})
        self.assertEqual("joined",result["status"])
        self.assertEqual(before+1,a._head_summary()["position"])
        self.assertEqual(2,token_seats.count(a.store,token))
        self.assertEqual(key.public,token_seats.endpoint_for(a.store,token,member))
        self.assertIsNone(a.store.get_shared(token_seats.LEGACY+token))
        before = a.store.shared_digest()
        a.store.rebuild_fingerprint()
        self.assertEqual(before,a.store.shared_digest())

    async def test_signed_old_admission_and_interrupted_normalization_replay(self):
        f=network_tests.NetworkTests()
        await f.asyncSetUp()
        self.addAsyncCleanup(f.asyncTearDown)
        a=await f.add("a")
        b=await f.add("b",a)
        b.transport.blocked.add(a.key.public)
        issued=join_token.issue(a,1,trusted_replica=True)
        token=issued["token_id"]
        identity=SigningKey()
        member="registered"
        invitation=join_token.exchange(a,member,identity.public,{"secret":join_token.decode(issued["token"])["secret"]})["join"]["invitation"]
        a.contacts[member]={"endpoint_id":identity.public,"public_key":identity.public,"addresses":["memory:test"],"relay_url":None}
        payload={"invitation":invitation,"common_version":a.state.common_version,"checkpoint_receipts_by_id":True,
                 "ready_proof":identity.envelope(a._join_boundary(member))}
        sign=a.key.envelope
        def historical(body):
            if "token_layout" in body:
                body={k:v for k,v in body.items() if k!="token_layout"}
            return sign(body)
        with patch.object(a.key,"envelope",side_effect=historical):
            joined=await a._admit_member(member,identity.public,payload)
        self.assertEqual("joined",joined["status"])
        head=a._head_summary()
        legacy_key=token_seats.LEGACY+token
        self.assertEqual({member:identity.public},a.store.get_shared(legacy_key))
        b.transport.blocked.clear()
        self.assertTrue(await b.probe())
        self.assertEqual(head,b._head_summary())
        self.assertEqual({member:identity.public},b.store.get_shared(legacy_key))
        b.transport.blocked.add(a.key.public)

        # Interrupt application after the arbiter has durably certified the conversion.
        apply=a.state.apply_effects
        conversions=0
        def interrupted(effects):
            nonlocal conversions
            apply(effects)
            if effects.get("normalize_token")==token:
                conversions+=1
                if conversions==2:raise OSError("interrupted ledger conversion")
        with patch.object(a.state,"apply_effects",side_effect=interrupted), self.assertRaises(OSError):
            await a._normalize_token_usage()
        self.assertEqual(head,a._head_summary())
        self.assertEqual({member:identity.public},a.store.get_shared(legacy_key))
        self.assertIsNone(token_seats.count(a.store,token))
        config,key,path=a.config,a.key,a.store.path
        await a.close()
        f.nodes.remove(a)
        a.store.close()
        f.stores.remove(a.store)
        store=SQLiteStore(path)
        f.stores.append(store)
        recovered=NetworkNode(config,store,StateService(config,store),key,MemoryTransport(key.public,f.registry),heartbeat_interval=3600)
        f.nodes.append(recovered)
        await recovered.start()
        b.transport.blocked.clear()
        self.assertTrue(await b.probe())
        for node in (recovered,b):
            self.assertIsNone(node.store.get_shared(legacy_key))
            self.assertEqual((False,1,False),token_seats.check(node.store,token,1,member,identity.public))
            with self.assertRaises(ResearchError) as full:
                token_seats.check(node.store,token,1,"another",digest("other"))
            self.assertEqual("join_token_full",full.exception.code)
        self.assertEqual(recovered._head_summary(),b._head_summary())
        self.assertEqual(head["position"]+1,b._head_summary()["position"])
