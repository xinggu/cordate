import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import test_network as network_fixtures
from cordate.app import Node
from cordate.scaffold import initialize_project
from cordate.web.server import create_app


class WorkbenchDirectoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_summary_names_and_status_follow_one_member_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = initialize_project(Path(tmp)/"topic", template="blank", node_id="a", model="fixture")
            async with Node(config.root, auto_drive=False) as node:
                fixture = network_fixtures.NetworkTests()
                await fixture.asyncSetUp()
                try:
                    a = await fixture.add("a")
                    before = a.committer.view()
                    await fixture.add("b", a)
                    after = a.committer.view()
                    node.network = a
                    transport = httpx.ASGITransport(app=create_app(node, manage_lifecycle=False))
                    headers = {"Authorization":"Bearer "+node.auth.token_file.read_text().strip()}
                    async with httpx.AsyncClient(transport=transport, base_url="http://localhost", headers=headers) as client:
                        def join():
                            a.store.put_shared("network_view", after)
                            return {"display_name":"Local"}
                        a.store.put_shared("network_view", before)
                        with patch.object(node, "local_profile", side_effect=join):
                            summary = (await client.get("/api/workbench/summary")).json()
                        for field in ("member_profiles","node_names","member_presence"):
                            self.assertEqual({"a"}, set(summary[field]))
                        following = (await client.get("/api/workbench/summary")).json()
                        self.assertEqual({"a","b"}, set(following["node_names"]))
                        with patch.object(a, "local_profile", wraps=a.local_profile) as read:
                            status = (await client.get("/api/status")).json()
                        self.assertEqual(status["member_profiles"], status["network"]["member_profiles"])
                        read.assert_called_once()
                finally:
                    node.network = None
                    await fixture.asyncTearDown()

    async def test_summary_paging_author_names_and_identity_changes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = initialize_project(Path(tmp.name)/"topic", template="blank", node_id="a", model="test")
        node = await Node(cfg.root, auto_drive=False).start()
        self.addAsyncCleanup(node.close)
        fixture = network_fixtures.NetworkTests()
        await fixture.asyncSetUp()
        self.addAsyncCleanup(fixture.asyncTearDown)
        net = await fixture.add("a")
        node.network = net
        self.addCleanup(setattr, node, "network", None)
        net.local_profile = node.local_profile
        view = net.committer.view()
        profile = {"display_name": "Experiment", "description": "Test "*80}
        for i in range(65):
            member, key = f"lab-{i:04}", f"{i:064x}"
            view["members"][member] = {"public_key":key}
            net.peer_profiles[member] = profile
            net._profile_keys[member] = key
        net.store.put_shared("network_view", view)
        transport = httpx.ASGITransport(app=create_app(node, manage_lifecycle=False))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            url = "/api/workbench/members"
            lookup = "/api/workbench/member-names"
            summary = "/api/workbench/summary?local_only=true"
            self.assertEqual(401,(await client.get(url)).status_code)
            self.assertEqual(401,(await client.post(lookup,json={"ids":["a"]})).status_code)
            client.headers["Authorization"] = "Bearer "+node.auth.token_file.read_text().strip()
            start = (await client.get(summary)).json()
            self.assertEqual({"a"},set(start["member_profiles"]))
            whole = (await client.get("/api/workbench/summary")).json()
            self.assertEqual(66,len(whole["node_names"]))
            with (patch.object(node, "local_profile", return_value={"display_name":"Together"}) as read,
                  patch.object(net, "local_profile", side_effect=AssertionError("read the same card twice"))):
                snapshot = (await client.get("/api/workbench/summary")).json()
                self.assertEqual("Together", snapshot["node_names"]["a"])
                self.assertEqual("Together", snapshot["member_profiles"]["a"]["display_name"])
                read.assert_called_once()
            # Restore the original label cache before the bounded polling checks.
            start = (await client.get(summary)).json()
            # Both the page and the polling summary must avoid reading the whole
            # directory after initial name disambiguation.
            profile_reads = net.member_profiles
            def bounded(members=None, **kwargs):
                self.assertIsNotNone(members)
                self.assertLessEqual(len(members),24)
                return profile_reads(members, **kwargs)
            with patch.object(net,"member_profiles",side_effect=bounded):
                self.assertEqual(start,(await client.get(summary)).json())
                page = (await client.get(url)).json()
                self.assertEqual((66,24), (page["total"],len(page["items"])))
                other = (await client.get(url,params={"after":page["next"]})).json()
                self.assertEqual(24,other["start"])
                self.assertFalse({m["id"] for m in page["items"]} & {m["id"] for m in other["items"]})
                row = other["items"][-1]
                result = (await client.post(lookup,json={"ids":[row["id"],"absent"]})).json()
                self.assertEqual({row["id"]:row["name"]},result["names"])
                self.assertEqual({"version":page["version"],"unchanged":True},
                                 (await client.get(url,params={"known":page["version"]})).json())
                # A descriptive edit of another page leaves this page valid.
                key = view["members"][row["id"]]["public_key"]
                net._remember_peers([(row["id"],key,None,{**profile,"description":"Different"})])
                self.assertTrue((await client.get(url,params={"known":page["version"]})).json()["unchanged"])
                new_page = (await client.get(url,params={"after":page["next"],"known":other["version"]})).json()
                self.assertEqual("Different",new_page["items"][-1]["profile"]["description"])
            renamed = "Archive"
            net._remember_peers([(row["id"],key,None,{"display_name":renamed})])
            change = (await client.get(summary)).json()
            self.assertNotEqual(start["member_names_version"],change["member_names_version"])
            search = (await client.get(url,params={"q":"arCHive"})).json()
            self.assertEqual([row["id"]],[i["id"] for i in search["items"]])
            view["members"][row["id"]] = {"public_key":"f"*64}
            net.store.put_shared("network_view",view)
            self.assertEqual([], (await client.get(url,params={"q":"Archive"})).json()["items"])
            self.assertEqual(row["id"],(await client.post(lookup,json={"ids":[row["id"]]})).json()["names"][row["id"]])
