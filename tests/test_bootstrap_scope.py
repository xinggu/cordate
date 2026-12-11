import asyncio
from unittest.mock import patch
import unittest

import test_network as fixtures
from cordate.network import SigningKey
from cordate.network.node import CHECKPOINT_TTL
from cordate.network.protocol import PROTOCOL
from cordate.network.security import create_publication, verify


class BootstrapScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f=fixtures.NetworkTests()
        await self.f.asyncSetUp()
        self.addAsyncCleanup(self.f.asyncTearDown)
        self.a=await self.f.add("a")
        self.key=SigningKey()
        self.name="joining"

    async def ask(self,method,payload):
        key=self.key
        message=key.envelope({"project_id":self.a.project_id,"sender":self.name,"protocol":PROTOCOL,
            "method":method,"payload":payload,"contact":{"endpoint_id":key.public,"public_key":key.public,
                                                      "addresses":["memory:test"],"relay_url":None}})
        return verify(await self.a._handle(key.public,message),self.a.key.public)

    async def test_only_offered_publication_is_readable_and_idle_permission_expires(self):
        info=self.a.join_info(self.name,self.key.public)
        credentials={"invitation":info["invitation"],"common_version":self.a.state.common_version}
        initial=await self.ask("bootstrap",credentials)
        offered=initial["result"]["publication"]
        another,_=create_publication({"assets/draft.txt":b"unpublished"},self.a.project_id,"future",self.a.key)
        unrelated=self.a._publications.write(another)
        self.assertEqual("not_member",(await self.ask("publication_chunk",{**unrelated,"size":30}))["error"]["code"])
        self.a._syncing_joiner=(self.name,self.key.public)
        try:
            self.assertEqual("not_member",(await self.ask("publication_chunk",{**unrelated,"size":30}))["error"]["code"])
        finally:
            self.a._syncing_joiner=None
        self.assertIn("result",await self.ask("publication_chunk",{**offered,"size":30}))
        self.a._bootstrap_peers[self.key.public]["time"]=self.a._clock()-CHECKPOINT_TTL-1
        self.assertEqual("not_member",(await self.ask("publication_chunk",{**offered,"size":30}))["error"]["code"])
        self.a._prune_bootstrap_peers()
        self.assertNotIn(self.key.public,self.a._bootstrap_peers)
        self.assertNotIn(self.name,self.a.contacts)
        self.assertIsNone(self.a.store.get_local("network_contacts",self.name))
        renewed=await self.ask("bootstrap",credentials)
        self.assertEqual(offered,renewed["result"]["publication"])
        self.assertIn("result",await self.ask("publication_chunk",{**offered,"size":30}))

    async def test_expiring_old_guest_keeps_a_new_identity_route_under_the_same_name(self):
        prior=self.key
        info=self.a.join_info(self.name,prior.public)
        await self.ask("bootstrap",{"invitation":info["invitation"],"common_version":self.a.state.common_version})
        self.a._bootstrap_peers[prior.public]["time"]=self.a._clock()-CHECKPOINT_TTL-1
        self.key=SigningKey()
        info=self.a.join_info(self.name,self.key.public)
        await self.ask("bootstrap",{"invitation":info["invitation"],"common_version":self.a.state.common_version})
        self.a._prune_bootstrap_peers()
        self.assertEqual(self.key.public,self.a.contacts[self.name]["public_key"])
        self.assertNotIn(prior.public,self.a._bootstrap_peers)

    async def test_guest_grant_expires_by_elapsed_time_across_wall_clock_jumps(self):
        info = self.a.join_info(self.name,self.key.public)
        credentials = {"invitation":info["invitation"],"common_version":self.a.state.common_version}
        now = 100.0
        self.a._clock = lambda: now
        initial = await self.ask("bootstrap",credentials)
        ref = initial["result"]["publication"]
        with patch("cordate.network.node.time.time",return_value=10**12):
            now += CHECKPOINT_TTL - 1
            self.assertTrue(self.a._may_fetch_join_chunk(self.name,self.key.public,"publication_chunk",ref))
        with patch("cordate.network.node.time.time",return_value=1):
            now += CHECKPOINT_TTL
            self.assertFalse(self.a._may_fetch_join_chunk(self.name,self.key.public,"publication_chunk",ref))
            self.a._prune_bootstrap_peers()
        self.assertNotIn(self.key.public,self.a._bootstrap_peers)

    async def test_checkpoint_read_checks_guest_lease_again_after_disk_verification(self):
        import os
        import threading
        import time
        from cordate.state.content import verify_file_digest
        info = self.a.join_info(self.name,self.key.public)
        now = self.a._clock()
        self.a._clock = lambda: now
        payload = {"invitation":info["invitation"],"common_version":self.a.state.common_version,
                   "checkpoint_receipts_by_id":True}
        offered = (await self.ask("join",payload))["result"]["manifest"]["body"]
        sha = offered["sha256"]
        path = self.a.store.content_dir/("checkpoint-"+sha)
        os.utime(path,(time.time()-10,)*2)
        entered,release = asyncio.Event(),threading.Event()
        loop = asyncio.get_running_loop()
        def held(*args):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(4):
                raise TimeoutError("Read did not resume")
            verify_file_digest(*args)
        with patch("cordate.network.node.verify_file_digest",side_effect=held):
            request = asyncio.create_task(self.ask("checkpoint_chunk",{"sha256":sha,"size":1}))
            try:
                await asyncio.wait_for(entered.wait(),2)
                now += CHECKPOINT_TTL+1
            finally:
                release.set()
                reply = await request
        self.assertEqual("not_member",reply["error"]["code"])
        self.assertNotIn("result",reply)

    async def test_checkpoint_build_can_outlive_an_idle_guest_grant(self):
        info = self.a.join_info(self.name,self.key.public)
        payload = {"invitation":info["invitation"], "common_version":self.a.state.common_version,
                   "checkpoint_receipts_by_id":True}
        build = self.a._checkpoint_manifest
        now = self.a._clock()
        self.a._clock = lambda: now
        async def slow_build(**options):
            nonlocal now
            result = await build(**options)
            now += CHECKPOINT_TTL + 1
            self.a._prune_bootstrap_peers()
            self.assertNotIn(self.key.public,self.a._bootstrap_peers)
            return result
        with patch.object(self.a,"_checkpoint_manifest",side_effect=slow_build):
            reply = await self.ask("join",payload)
        manifest = reply["result"]["manifest"]["body"]
        self.assertTrue(self.a._may_fetch_join_chunk(self.name,self.key.public,"checkpoint_chunk",manifest))

    async def test_route_pages_follow_the_offered_checkpoint_and_member_view(self):
        info = self.a.join_info(self.name,self.key.public)
        payload = {"invitation":info["invitation"],"common_version":self.a.state.common_version,
                   "checkpoint_receipts_by_id":True,"checkpoint_route_pages":True}
        reply = await self.ask("join",payload)
        manifest = reply["result"]["manifest"]["body"]
        page = {"sha256":manifest["sha256"],"view_digest":manifest["view_digest"],"after":""}
        self.assertIn("routes",(await self.ask("checkpoint_routes",page))["result"])
        for altered in ({**page,"sha256":"0"*64},{**page,"view_digest":"older"}):
            self.assertEqual("not_member",(await self.ask("checkpoint_routes",altered))["error"]["code"])
        self.a._bootstrap_peers[self.key.public]["time"] -= CHECKPOINT_TTL+1
        self.assertEqual("not_member",(await self.ask("checkpoint_routes",page))["error"]["code"])

    async def test_attachment_ticket_page_issues_individual_grants_for_current_shared_references(self):
        actor = fixtures.Principal("test-project","a","researcher","files")
        refs = [self.a.state.import_content(data,"text/plain",actor) for data in (b"one",b"two",b"local only")]
        for index,ref in enumerate(refs[:2]):
            rc = await self.a.state.call("append",{"material":"discussion","entry":{
                "domain":{"contribution":str(index)},"content_ref":ref}},actor,f"file-{index}")
            self.assertEqual("committed",rc["status"])
        await self.f.add("b",self.a)
        info = self.a.join_info(self.name,self.key.public)
        offer = await self.ask("join",{"invitation":info["invitation"],"common_version":self.a.state.common_version,
                                      "checkpoint_receipts_by_id":True,"checkpoint_route_pages":True})
        manifest = offer["result"]["manifest"]["body"]
        self.assertEqual(32,manifest["content_ticket_batch"])
        self.assertTrue(manifest["checkpoint_ticket_renewal"])
        renewal = {"checkpoint":manifest["sha256"]}
        renewed = await self.ask("checkpoint_read_ticket",renewal)
        renewed_body = verify(renewed["result"],self.a.key.public)
        self.assertEqual(("checkpoint_read/1",self.key.public,manifest["sha256"]),
                         (renewed_body["type"],renewed_body["public_key"],renewed_body["sha256"]))
        first,second,local = [ref["sha256"] for ref in refs]
        request = {"checkpoint":manifest["sha256"],"hashes":[first,local,first,second]}
        reply = await self.ask("checkpoint_content_tickets",request)
        self.assertEqual({first,second},set(reply["result"]))
        for sha,ticket in reply["result"].items():
            body = verify(ticket,self.a.key.public)
            self.assertEqual(("content_read/1",self.name,self.key.public,sha,self.a.state.common_version),
                             (body["type"],body["reader"],body["public_key"],body["sha256"],body["common_version"]))
        for invalid in ([],[first]*33,[None]):
            reply = await self.ask("checkpoint_content_tickets",{**request,"hashes":invalid})
            self.assertEqual("invalid_content",reply["error"]["code"])
        self.a._bootstrap_peers[self.key.public]["time"] -= CHECKPOINT_TTL+1
        self.assertEqual("not_member",(await self.ask("checkpoint_content_tickets",request))["error"]["code"])
        self.assertEqual("not_member",(await self.ask("checkpoint_read_ticket",renewal))["error"]["code"])

    async def test_simultaneous_applicants_bind_the_winning_identity_to_its_own_route(self):
        first = self.key
        info = self.a.join_info(self.name,first.public)
        ready = self.a._join_boundary(self.name)
        payload = {"common_version":self.a.state.common_version, "invitation":info["invitation"],
                   "checkpoint_receipts_by_id":True, "ready_proof":first.envelope(ready)}
        checking = asyncio.Event()
        verify_payload = self.a._check_invite
        def checked(*args):
            result = verify_payload(*args)
            checking.set()
            return result
        with patch.object(self.a,"_check_invite",side_effect=checked):
            async with self.a.committer.lock:
                committing = asyncio.create_task(self.ask("join",payload))
                await asyncio.wait_for(checking.wait(),2)
                self.key = SigningKey()
                other = self.a.join_info(self.name,self.key.public)
                overlap = await self.ask("bootstrap",{**payload,"invitation":other["invitation"]})
                self.assertIn("result",overlap)
                self.assertEqual(self.key.public,self.a.contacts[self.name]["public_key"])
            joined = await committing
        self.assertEqual("joined",joined["result"]["status"])
        entry = self.a.membership_snapshot().view["members"][self.name]
        self.assertEqual(first.public,entry["public_key"])
        self.assertEqual(first.public,entry["contact"]["public_key"])
        self.assertEqual(first.public,self.a.contacts[self.name]["public_key"])

    async def test_confirmed_admission_releases_the_temporary_permission(self):
        member=await self.f.add("b",self.a)
        self.assertNotIn(member.key.public,self.a._bootstrap_peers)
        # A fully admitted member continues using its confirmed identity.
        ref=self.a._publication_transfer()
        result=await member.rpc("a","publication_chunk",{**ref,"size":20})
        self.assertIn("data",result)
