"""Exercise the assembled node across the CLI join/publication/restart seams."""

from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

import yaml

from cordate.config.sources import local_directory
from cordate.config import load_project
from cordate.app import Node
from cordate.state import token_seats
from cordate.scaffold import initialize_project, join_project, write_private_json


@unittest.skipIf(
    importlib.util.find_spec("iroh") is None, "optional iroh transport is not installed"
)
class NodeNetworkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.nodes = []

    async def asyncTearDown(self):
        try:
            for node in reversed(self.nodes):
                if node.started:
                    await asyncio.wait_for(node.close(), 15)
        finally:
            self.temporary.cleanup()

    @staticmethod
    def write_project(root, raw):
        (local_directory(root) / "agents.yaml").write_text(
            yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )

    async def start_node(self, root):
        node = Node(root, auto_drive=False)
        self.nodes.append(node)
        return await asyncio.wait_for(node.start(), 30)

    async def wait_ready(self, *nodes):
        async def wait():
            while not all(node.state.ready for node in nodes):
                await asyncio.sleep(0.05)

        try:
            await asyncio.wait_for(wait(), 25)
        except TimeoutError:
            self.fail(
                f"Nodes did not automatically become ready: {[n.network.status() for n in nodes]}"
            )

    async def shared_pair(self, template, project_id, *, active=False):
        cfg = initialize_project(self.root/"origin", template=template, project_id=project_id,
                                 node_id="a", lan=True, idle=not active,
                                 **({"model":"gpt-6-astra","node_profile":{"display_name":"验收节点","owner_name":"测试员","owner_email":"test@example.org"}} if active else {}))
        def local_port(config):
            raw = config.source_document("agents.yaml")
            raw["deployment"]["network"]["iroh"]["bind_addr"] = "127.0.0.1:0"
            self.write_project(config.root,raw)
        local_port(cfg)
        a = await self.start_node(cfg.root)
        await self.wait_ready(a)
        offer = write_private_json(self.root/"join.json", a.network.join_info(node_id="b",include_publication=True))
        replica = join_project(offer,self.root/"replica",node_id="b",lan=True)
        local_port(replica)
        b = await self.start_node(replica.root)
        await self.wait_ready(a,b)
        return a,b

    async def test_confirmed_delivery_and_complete_replicate_together(self):
        from test_builtin_goal_handoffs import TemplateHandoffs

        a,b=await self.shared_pair("software_team","atomic-goal",active=True)
        fixture=TemplateHandoffs()
        lead=await fixture.actor(a,"lead")
        answer=await fixture.commit(a,lead,"append",{"material":"answers","entry":{"domain":{"answer":"受控样本：预约可在生效前取消。"}}})
        self.assertEqual("committed",(await fixture.phase(a,lead,"交付验收"))["status"])
        delivery=await fixture.commit(a,lead,"append",{"material":"delivery","entry":{"domain":{"summary":"直接答复已归档","review":answer}}})
        self.assertFalse(a.state.project_complete())
        invalid=await fixture.phase(a,lead,"complete",evidence_refs=[delivery])
        self.assertEqual("rejected",invalid["status"])
        action=await a.state.call("set_status",{**delivery,"status":"accepted","evidence_refs":[answer]},lead,operation_id="confirmed-final-handoff")
        self.assertEqual("committed",action["status"],action)
        async with asyncio.timeout(15):
            while not b.state.project_complete():
                await asyncio.sleep(.05)
        for n in (a,b):
            archived=n.store.get_record("delivery",delivery["id"])
            goal=n.store.get_record("goal","project_goal")
            self.assertEqual("accepted",archived["status"])
            self.assertEqual([delivery],goal["status_note"]["evidence_refs"])
            self.assertEqual(archived["_status_writer"]["operation_id"],goal["_status_writer"]["operation_id"])
            self.assertEqual("confirmed-final-handoff",goal["_status_writer"]["operation_id"])

    async def test_board_closure_moderation_and_versions_replicate(self):
        a,b = await self.shared_pair("public_opinion","forum-network")
        async def call(node,tool,**args):
            return await node.state.call(tool,{"material":"discussion",**args},node.operator())
        async def visible(node,rid,version=1):
            async with asyncio.timeout(15):
                while True:
                    row=node.store.get_record("discussion",rid)
                    if row and row.get("board_version",1)>=version:
                        return row
                    await asyncio.sleep(.05)
        added=await call(a,"append",entry={"domain":{"body":"核对外部公告"},"topic_title":"公告日期"})
        rid=added["result"]["record_ids"][0]
        root={"material":"discussion","id":rid}
        await visible(b,rid)
        result=await call(b,"board",id=rid,operation="close",reason="已核对",expected_version=1)
        self.assertEqual("committed",result["status"],result)
        self.assertEqual("closed",(await visible(a,rid,2))["topic_status"])
        for node in (a,b):
            denied=await call(node,"append",entry={"domain":{"body":"晚到的回复"},"thread_ref":root})
            self.assertEqual("rejected",denied["status"])
        self.assertEqual("committed",(await call(a,"board",id=rid,operation="reopen",reason="补充公告"))["status"])
        await visible(b,rid,3)
        posted=await call(b,"append",entry={"domain":{"body":"补充原文"},"reply_to":root})
        mid=posted["result"]["record_ids"][0]
        await visible(a,mid)
        self.assertEqual("committed",(await call(a,"board",id=mid,operation="hide",reason="需要复核"))["status"])
        self.assertEqual({},(await visible(b,mid,2))["domain"])
        self.assertEqual("补充原文",(await call(b,"get",id=mid,board_version=1))["record"]["domain"]["body"])

    async def test_shared_folder_sync_between_idle_nodes(self):
        a,b = await self.shared_pair("film_crew","folder-network")
        await a.shared_folder.sync()
        await b.shared_folder.sync()
        file = "shot-01.bin"
        (a.shared_folder.root/file).write_bytes(b"shot-data"*50000)
        await a.shared_folder.sync()
        async with asyncio.timeout(15):
            while not await b.shared_folder.records():
                await asyncio.sleep(.05)
        await b.shared_folder.sync()
        self.assertEqual((a.shared_folder.root/file).read_bytes(),(b.shared_folder.root/file).read_bytes())
        (b.shared_folder.root/file).write_bytes(b"revised")
        await b.shared_folder.sync()
        async with asyncio.timeout(15):
            while (a.shared_folder.root/file).read_bytes() != b"revised":
                await a.shared_folder.sync()
                await asyncio.sleep(.05)

    async def test_named_file_material_replication_keeps_local_files_on_their_node(self):
        a, b = await self.shared_pair("film_crew", "named-file-materials")
        files = {
            "states/data_folder.yaml":{"kind":"folder","domain_fields":{}},
            "states/results.yaml":{"kind":"other","folder":"data_folder","domain_fields":{}},
            "states/local_raw.yaml":{"kind":"other","scope":"node_private","domain_fields":{}},
        }
        receipt = await a.publish_config({name:yaml.safe_dump(spec) for name,spec in files.items()}, a.config.version)
        self.assertEqual("committed", receipt["status"], receipt)
        async with asyncio.timeout(20):
            while "results" not in b.config.states or not b.state.ready:
                await asyncio.sleep(.05)
        original, replica = a.file_folder("results"), b.file_folder("results")
        local = a.file_folder("local_raw")
        await original.sync()
        await local.sync()
        (local.root / "private.bin").write_bytes(b"local-only")
        (original.root / "shared.bin").write_bytes(b"shared-data")
        await local.sync()
        await original.sync()
        async with asyncio.timeout(20):
            while not await replica.records():
                await asyncio.sleep(.05)
        await replica.sync()
        self.assertEqual(b"shared-data", (replica.root / "shared.bin").read_bytes())
        self.assertEqual({}, await b.file_folder("local_raw").records())
        self.assertEqual({}, await b.file_folder("data_folder").records())

    async def test_networking_an_adopted_scheme_preserves_its_state_and_publication_root(self):
        from cordate.spaces import load_spaces, save_catalog, write_profile, profile_path
        outer = initialize_project(self.root/"topic",template="blank",project_id="scheme-network",
                                   problem="original topic",node_id="a",model="test")
        catalog = load_spaces(outer.root)
        child = profile_path(outer.root,"second")
        write_profile(child,outer._files)
        catalog["profiles"]["second"]={"name":"child"}
        save_catalog(outer.root,catalog)
        old = await self.start_node(child)
        receipt = await old.state.call("state.append",{"material":"notes","entry":{"domain":{"body":"before networking"}}},old.operator())
        rid = receipt["result"]["record_ids"][0]
        await old.close()
        raw = old.config.source_document("agents.yaml")
        raw["project"]={"network":{"mode":"centralized","initial_node_id":"a"}}
        raw["deployment"]["network"]={"iroh":{"relay_profile":"disabled","bind_addr":"127.0.0.1:0"}}
        self.write_project(child,raw)
        a = await self.start_node(child)
        await self.wait_ready(a)
        info = write_private_json(self.root/"join.json",a.network.join_info(node_id="b",include_publication=True))
        peer = join_project(info,self.root/"peer",node_id="b",execution_source="host",lan=True)
        self.assertFalse((peer.root/".cordate/config-snapshots").exists())
        local = peer.source_document("agents.yaml")
        local["deployment"]["network"]["iroh"]["bind_addr"]="127.0.0.1:0"
        self.write_project(peer.root,local)
        b = await self.start_node(peer.root)
        await self.wait_ready(a,b)
        self.assertEqual("before networking",b.store.get_record("notes",rid)["domain"]["body"])
        raw["name"]="published child"
        self.assertEqual("committed",(await a.publish_config({"agents.yaml":yaml.safe_dump(raw)},a.config.version))["status"])
        await self.wait_ready(a,b)
        self.assertEqual(child,a.config.root)
        self.assertEqual("published child",load_project(child).raw["name"])
        self.assertEqual("published child",load_project(b.root).raw["name"])
        self.assertFalse((child/"project.yaml").exists())
        self.assertEqual("original topic",load_project(outer.root).problem)
        self.assertNotEqual("published child",load_project(outer.root).raw["name"])

    async def test_reconnected_iroh_replica_delivers_the_committed_instruction_without_resubmission(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from cordate.demo import DEMO_CAPABILITIES
        from cordate.errors import ResearchError
        cfg = initialize_project(self.root/"origin",template="demo",lan=True,model="demo-model",node_id="a")
        material = cfg.source_document("states/user_messages.yaml")
        material["offline_append"] = True
        (local_directory(cfg.root)/"states/user_messages.yaml").write_text(yaml.safe_dump(material))
        doc = cfg.source_document("agents.yaml")
        doc["deployment"]["network"]["iroh"]["bind_addr"] = "127.0.0.1:0"
        self.write_project(cfg.root,doc)
        a = await self.start_node(cfg.root)
        await self.wait_ready(a)
        offer = write_private_json(self.root/"join.json",a.network.join_info(node_id="b",include_publication=True))
        cfg = join_project(offer,self.root/"replica",node_id="b",lan=True)
        doc = cfg.source_document("agents.yaml")
        doc["deployment"]["network"]["iroh"]["bind_addr"] = "127.0.0.1:0"
        self.write_project(cfg.root,doc)
        b = await self.start_node(cfg.root)
        await self.wait_ready(a,b)
        instances = await b.runtime.reconcile(include_history=False)
        iid = next(i["instance_id"] for i in instances if i["role_id"] == "researcher")
        spec = await b.runtime.prepare_execution(iid,capabilities=DEMO_CAPABILITIES)
        eid = spec["execution_id"]
        await b.runtime.report_execution(eid,{"kind":"starting","report_seq":0})
        await b.runtime.report_execution(eid,{"kind":"started","report_seq":1,"handle":"bound-local-worker"})
        mid = "deferred-instruction"
        driver = SimpleNamespace(supports_immediate=AsyncMock(return_value=True),send_message=AsyncMock(return_value=True))
        rpc = b.network.rpc
        async def offline(peer,method,payload):
            if method == "submit" and payload["operation_id"] == mid:
                raise ResearchError("peer_unreachable","Test transport interruption")
            return await rpc(peer,method,payload)
        with patch.object(b,"driver",driver):
            with patch.object(b.network,"rpc",side_effect=offline):
                saved = await b.send_message(iid,"continue the derivation","immediate",expected_execution=eid,operation_id=mid)
                self.assertEqual("saved_locally",saved["receipt"]["status"],saved)
                self.assertIsNone(b.store.operation_receipt(mid))
                driver.send_message.assert_not_awaited()
            await b.network.probe()
            async with asyncio.timeout(8):
                while b.store.get_local("immediate_messages",mid)["status"] != "delivered":
                    await asyncio.sleep(.03)
        driver.send_message.assert_awaited_once_with(eid,"continue the derivation")
        receipt = a.store.operation_receipt(mid)
        self.assertEqual("committed",receipt["status"])
        self.assertEqual(receipt,b.store.operation_receipt(mid))

    async def test_default_mode_switch_both_directions_keeps_signed_history_under_clock_skew(self):
        from unittest.mock import patch
        cfg = initialize_project(self.root/"a",template="blank", lan=True, model="test", node_id="a")
        doc = cfg.source_document("agents.yaml")
        del doc["project"]["network"]["mode"]
        doc["deployment"]["network"]["iroh"]["bind_addr"] = "127.0.0.1:0"
        self.write_project(cfg.root,doc)
        a = await self.start_node(cfg.root)
        await self.wait_ready(a)
        self.assertEqual("centralized",a.network.mode)
        info = write_private_json(self.root/"b.json",a.network.join_info(node_id="b",include_publication=True))
        peer = join_project(info,self.root/"b",node_id="b",execution_source="host",lan=True)
        local = peer.source_document("agents.yaml")
        local["deployment"]["network"]["iroh"]["bind_addr"] = "127.0.0.1:0"
        self.write_project(peer.root,local)
        b = await self.start_node(peer.root)
        await self.wait_ready(a,b)
        for mode in ("decentralized","centralized"):
            doc = a.config.source_document("agents.yaml")
            doc["project"]["network"]["mode"] = mode
            applying, release = asyncio.Event(), asyncio.Event()
            original = b.network.on_config
            async def delayed(candidate):
                applying.set()
                await release.wait()
                await original(candidate)
            with patch.object(b.network, "on_config", side_effect=delayed) as adoption:
                publish = asyncio.create_task(a.publish_config({"agents.yaml":yaml.safe_dump(doc)},a.config.version))
                try:
                    await asyncio.wait_for(applying.wait(), 10)
                    self.assertEqual(a.network._head_summary(), b.network._head_summary())
                    self.assertEqual(a.state.common_version, b.state.common_version)
                    self.assertFalse(await b.network.probe())
                    self.assertTrue(await a.network.probe())
                    self.assertEqual("syncing", a.network.presence()["b"])
                finally:
                    release.set()
                    published = await asyncio.wait_for(publish, 15)
                adoption.assert_awaited_once()
            self.assertEqual("committed",published["status"],published)
            await self.wait_ready(a,b)
            self.assertEqual((mode,mode),(a.network.mode,b.network.mode))
            ahead, behind = "2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z"
            with patch("cordate.state.api.utc_now",return_value=ahead):
                receipt = await b.state.call("append",{"material":"notes","entry":{"domain":{"body":mode}}},b.operator())
            self.assertEqual("committed",receipt["status"],receipt)
            rid = receipt["result"]["record_ids"][0]
            ref = {"material":"notes","id":rid}
            read = await b.state.call("get",{**ref,"include_revision":True},b.operator())
            edit = {**ref,"expected_revision":read["revision"],"patch":{"domain":{"body":"revised "+mode}}}
            with patch("cordate.state.api.utc_now",return_value=behind):
                changed = await a.state.call("replace",edit,a.operator())
            self.assertEqual("committed",changed["status"],changed)
            with patch("cordate.state.api.utc_now",return_value=ahead):
                stale = await b.state.call("replace",edit,b.operator())
            self.assertEqual("rejected",stale["status"],stale)
            successor, = changed["result"]["record_ids"]
            for node in (a,b):
                original = node.store.get_record("notes",rid)
                self.assertEqual((ahead,behind,2,successor), (original["created_at"],original["updated_at"],
                                 original["_revision"],original["replaced_by"]["id"]))
                self.assertEqual("revised "+mode,node.store.get_record("notes",successor)["domain"]["body"])
            self.assertEqual(a.store.get_record("notes",successor),b.store.get_record("notes",successor))
            self.assertEqual(a.network._head_summary(),b.network._head_summary())
        self.assertEqual(4,len(a.store.list_records("notes")))
        self.assertEqual("centralized",load_project(b.root).project["network"]["mode"])

    async def test_role_token_preview_matches_signed_grant_and_role_edits(self):
        import httpx
        from cordate.network import join_token
        from cordate.network.security import SigningKey
        from cordate.web.server import create_app

        config = initialize_project(self.root / "owner", template="pharos", node_id="a", lan=True, idle=True)
        node = await self.start_node(config.root)
        app = create_app(node, manage_lifecycle=False)
        roles = ["worker", "helper"]
        preview = "/api/network/token-policy/preview"
        issue = "/api/network/node-token"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as http:
            self.assertEqual(401, (await http.post(preview, json={"roles": roles})).status_code)
            http.headers["Authorization"] = "Bearer " + node.auth.token_file.read_text().strip()
            for invalid in ([], ["missing"], ["worker", "worker"]):
                self.assertEqual(400, (await http.post(preview, json={"roles": invalid})).status_code)
            result = (await http.post(preview, json={"roles": roles})).json()
            grants = result["policy"]["materials"]
            self.assertEqual({"read": True, "write": False, "propose": True}, grants["facts"])
            self.assertTrue(grants["helper_tasks"]["write"])
            self.assertTrue(grants["local_memory"]["write"])
            self.assertNotIn("user_messages", grants)
            self.assertEqual([], (await http.get("/api/network/tokens")).json()["items"])
            stale = await http.post(issue, json={"policy": {"roles": roles}, "expected_config_version": "old"})
            self.assertEqual("version_conflict", stale.json()["error"]["code"])
            extra = {"roles": ["helper"], "materials": {"facts": {"write": True}}}
            self.assertEqual(400, (await http.post(issue, json={"policy": extra})).status_code)
            issued = (await http.post(issue, json={"policy": {"roles": roles},
                                                   "expected_config_version": result["version"]})).json()
            self.assertEqual(result["policy"], issued["policy"])
            grant = await join_token.redeem(issued["token"], "visitor", SigningKey(), lan=True)
            self.assertEqual(issued["policy"], grant["invitation"]["body"]["policy"])
            edit = "/api/network/tokens/" + issued["token_id"] + "/policy"
            payload = {"policy": {"roles": ["helper"]}, "expected_revision": 0}
            stale_edit = await http.post(edit, json={**payload, "expected_config_version": "old"})
            self.assertEqual("version_conflict", stale_edit.json()["error"]["code"])
            changed = (await http.post(edit, json=payload)).json()["policy"]
            self.assertNotIn("propose", changed["materials"]["facts"])
            self.assertNotIn("local_memory", changed["materials"])
            self.assertTrue(changed["materials"]["helper_tasks"]["write"])

    async def test_publisher_can_recover_saved_codes_after_restart(self):
        import httpx
        from cordate.network import join_token
        from cordate.web.server import create_app

        root = self.root / "publisher"
        initialize_project(root, template="blank", node_id="a", lan=True, model="fixture")
        node = await self.start_node(root)
        scoped = join_token.issue(node.network, 3, policy={"roles": ["researcher"]})
        trusted = join_token.issue(node.network, 1, trusted_replica=True)
        legacy = join_token.issue(node.network, 2, trusted_replica=True)
        node.store.delete_local("issued_join_codes", legacy["token_id"])
        key = scoped["token_id"]
        ciphertext = node.store.get_local("issued_join_codes", key)
        self.assertFalse(scoped["token"] in ciphertext)
        self.assertFalse(join_token.decode(scoped["token"])["secret"] in ciphertext)
        await node.close()
        restarted = await self.start_node(root)
        app = create_app(restarted, manage_lifecycle=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as http:
            path = "/api/network/tokens/" + key + "/code"
            self.assertEqual(401, (await http.get(path)).status_code)
            http.headers["Authorization"] = "Bearer " + restarted.auth.token_file.read_text().strip()
            listing = await http.get("/api/network/tokens")
            entries = {item["token_id"]: item for item in listing.json()["items"]}
            self.assertFalse(entries[legacy["token_id"]]["can_reveal"])
            for issued in (scoped, trusted):
                self.assertTrue(entries[issued["token_id"]]["can_reveal"])
                self.assertFalse(issued["token"] in listing.text)
                response = await http.get("/api/network/tokens/" + issued["token_id"] + "/code")
                self.assertTrue(response.json()["token"] == issued["token"])
                self.assertEqual("no-store", response.headers["Cache-Control"])
            missing = await http.get("/api/network/tokens/" + legacy["token_id"] + "/code")
            self.assertIn("旧版", missing.json()["error"]["message"])
            # Swapping two same-publisher ciphertexts must not reveal either code.
            restarted.store.put_local("issued_join_codes", trusted["token_id"], ciphertext)
            wrong = await http.get("/api/network/tokens/" + trusted["token_id"] + "/code")
            self.assertEqual("invalid_join_token", wrong.json()["error"]["code"])

    async def test_issued_token_permissions_update_future_grants_and_keep_existing_members(self):
        import httpx
        from cordate.errors import ResearchError
        from cordate.network import join_token
        from cordate.network.security import SigningKey
        from cordate.web.server import create_app

        config = initialize_project(self.root/"owner",template="blank",node_id="a",lan=True,model="test")
        node = await self.start_node(config.root)
        headers = {"Authorization":"Bearer "+node.auth.token_file.read_text().strip()}
        policy = {"roles":["researcher"],"materials":{"notes":{"read":True}}}
        app = create_app(node,manage_lifecycle=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://localhost") as http:
            self.assertEqual(401,(await http.get("/api/network/tokens")).status_code)
            issued = (await http.post("/api/network/node-token",headers=headers,json={"policy":policy,"max_nodes":2})).json()
            token, key = issued["token"], issued["token_id"]
            path = "/api/network/tokens/"+key+"/policy"
            await join_token.join_with_token(token,self.root/"first",node_id="first",lan=True,idle=True,
                                            node_profile={"display_name":"验证节点","owner_name":"测试","owner_email":"test@example.org"})
            first = await self.start_node(self.root/"first")
            await self.wait_ready(node,first)
            before = first.state.node_policy()
            listing = (await http.get("/api/network/tokens",headers=headers)).json()
            self.assertNotIn("secret",str(listing))
            self.assertNotIn(token,str(listing))
            entry, = listing["items"]
            self.assertEqual((key,1,2,0),(entry["token_id"],entry["used"],entry["max_nodes"],entry["revision"]))
            changed = {"roles":["researcher"],"materials":{"notes":{"read":True,"write":True}}}
            update = {"expected_revision":0,"policy":changed}
            self.assertEqual(401,(await http.post(path,json=update)).status_code)
            saved = await http.post(path,headers=headers,json=update)
            self.assertEqual(1,saved.json()["revision"],saved.text)
            self.assertEqual(saved.json(),(await http.post(path,headers=headers,json=update)).json())
            conflict = await http.post(path,headers=headers,json={"expected_revision":0,"policy":policy})
            self.assertEqual("version_conflict",conflict.json()["error"]["code"])
            self.assertEqual(before,first.state.node_policy())
            saved_code = await http.get("/api/network/tokens/" + key + "/code", headers=headers)
            self.assertTrue(saved_code.json()["token"] == token)
            grant = await join_token.redeem(token,"second",SigningKey(),lan=True)
            self.assertEqual(changed,grant["invitation"]["body"]["policy"])
            with self.assertRaises(ResearchError) as refused:
                join_token.issued_tokens(first.network)
            self.assertEqual("publisher_required",refused.exception.code)
            with self.assertRaises(ResearchError) as refused:
                join_token.issued_code(first.network, key)
            self.assertEqual("publisher_required",refused.exception.code)

    async def test_scoped_replica_runs_roles_and_enforces_material_access_over_iroh(self):
        from cordate.errors import ResearchError
        from cordate.network import join_token
        from cordate.network.security import SigningKey
        from cordate.web.server import create_app
        import httpx

        config = initialize_project(self.root / "publisher", template="blank", model="test-model",
                                    project_id="public-materials", node_id="a", lan=True)
        scheme = local_directory(config.root)
        rule = config.source_document("characters/researcher.yaml")
        rule["permissions"]["read"]["notes"]["allow_export"] = True
        for name, scope in (("submissions", "shared"), ("archive", "shared"), ("notebook", "node_private")):
            material = {**config.source_document("states/notes.yaml"), "scope": scope}
            (scheme / "states" / (name + ".yaml")).write_text(yaml.safe_dump(material))
            rule["permissions"]["read"][name] = {}
            rule["permissions"]["write"][name] = {"actions": ["append"]}
        (scheme / "characters/researcher.yaml").write_text(yaml.safe_dump(rule))
        # Two execution modes share the same allowed role. The third role is outside the token.
        inactive = {**rule, "prompt": "prompts/researcher.md"}
        (scheme / "characters" / "other.yaml").write_text(yaml.safe_dump(inactive))
        (scheme / "flows").mkdir(exist_ok=True)
        (scheme / "flows" / "check.yaml").write_text(yaml.safe_dump({"steps": [
            {"id": "review", "prompt": "prompts/researcher.md"}, {"id": "finish", "prompt": "prompts/researcher.md"}]}))
        raw = config.source_document("agents.yaml")
        raw["deployment"]["instance_groups"].update({
            "verify": {"character": "researcher", "count": 1, "execution": {"flow": "check"}},
            "other": {"character": "other", "count": 1},
        })
        self.write_project(config.root, raw)
        node = await self.start_node(config.root)
        policy = {"roles": ["researcher"], "materials": {
            "notes": {"read": True}, "submissions": {"write": True}, "notebook": {"read": True, "write": True}}}
        data = {"entry": {"domain": {"body": "research result"}}}
        await node.state.call("state.append", {"material": "notes", **data}, node.operator())
        await node.state.call("state.append", {"material": "archive", **data}, node.operator())
        app = create_app(node, manage_lifecycle=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as http:
            headers = {"Authorization": "Bearer " + node.auth.token_file.read_text().strip()}
            for invalid in ({}, {"policy": None}, {"policy": {"roles": ["unknown"], "materials": {}}},
                            {"policy": policy, "trusted_replica": True}, {"permissions": policy}):
                response = await http.post("/api/network/node-token", json=invalid, headers=headers)
                self.assertEqual(400, response.status_code, response.text)
            response = await http.post("/api/network/node-token", json={"policy": policy, "max_nodes": 1}, headers=headers)
            self.assertEqual(200, response.status_code)
            token = response.json()["token"]

        root = self.root / "replica"
        await join_token.join_with_token(token, root, node_id="visitor",node_profile={"display_name":"实验室","owner_name":"测试联系人","owner_email":"test@example.org"}, lan=True, model="test-model")
        peer = await self.start_node(root)
        await self.wait_ready(node, peer)
        self.assertIn("visitor", node.network.committer.view()["members"])
        self.assertEqual(node.state.node_policy("visitor"), peer.state.node_policy())
        # Both material bodies reach the trusted replica through the usual checkpoint.
        self.assertEqual("research result", next(iter(peer.store.iter_records("archive")))["domain"]["body"])
        self.assertEqual({"researcher","verify"}, {i["group_id"] for i in peer.runtime.list_instances()})
        with self.assertRaises(ResearchError):
            await peer.runtime.spawn("other")

        from test_runtime import CAPS
        for instance in peer.runtime.list_instances():
            iid = instance["instance_id"]
            spec = await peer.runtime.prepare_execution(iid, owner="test", capabilities=CAPS)
            self.assertEqual("check" if instance["group_id"]=="verify" else None, spec.get("flow_id"))
            eid = spec["execution_id"]
            await peer.runtime.report_execution(eid, {"kind":"starting","report_seq":0}, owner="test")
            await peer.runtime.report_execution(eid, {"kind":"started","report_seq":1,"handle":"test:"+eid}, owner="test")
            principal = peer.runtime.execution_principal(eid)
            visible = await peer.invoke_execution_tool(eid, "state.query", {"material":"notes"}, eid+"-notes")
            self.assertEqual("research result", visible["result"]["items"][0]["domain"]["body"])
            hidden = await peer.invoke_execution_tool(eid, "state.query", {"material":"archive"}, eid+"-archive")
            self.assertEqual("permission_denied", hidden["error"]["code"])
            for material in ("submissions", "archive"):
                with self.assertRaises(ResearchError):
                    await peer.state.call("query", {"material": material}, principal)
            self.assertEqual(1, len((await peer.state.call("query", {"material":"notes"}, principal))["items"]))
            with self.assertRaises(ResearchError):
                await peer.state.call("append", {"material":"notes", **data}, principal)
            receipt = await peer.state.call("append", {"material":"submissions", **data}, principal)
            self.assertEqual("committed", receipt["status"], receipt)
            row = node.store.get_record("submissions",receipt["result"]["record_ids"][0])
            self.assertEqual(("instance","visitor","researcher"),
                             (row["author"]["kind"],row["author"]["node_id"],row["author"]["role_id"]))
            self.assertEqual("committed", (await peer.state.call("append", {"material":"notebook", **data}, principal))["status"])
            await peer.runtime.report_execution(eid, {"kind":"finished","report_seq":2,"ended_confirmed":True,
                    "reason":"completed","usage":{"tokens":0,"execution_seconds":0}}, owner="test")
            next_spec = await peer.runtime.prepare_execution(iid, owner="test", capabilities=CAPS)
            self.assertNotEqual(eid, next_spec["execution_id"])
            if instance["group_id"] == "verify":
                self.assertEqual("finish", next_spec["step_id"])
            next_principal = peer.runtime.execution_principal(next_spec["execution_id"])
            with self.assertRaises(ResearchError):
                await peer.state.call("query", {"material":"archive"}, next_principal)
        denied_grant = await node.state.submit_control_change({
            "kind":"admit","node_id":"visitor","role_id":"other","instance_id":"unused","execution_id":"no-grant"})
        self.assertEqual("rejected", denied_grant["status"])
        self.assertIn("permission_denied", [error["code"] for error in denied_grant["error"]["details"]])
        self.assertEqual([], list(node.store.iter_records("notebook", "node:visitor")))

        api = create_app(peer, manage_lifecycle=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://localhost") as http:
            auth = {"Authorization":"Bearer "+peer.auth.token_file.read_text().strip()}
            self.assertEqual(403,(await http.post("/api/state/query", json={"material":"archive"},headers=auth)).status_code)
            self.assertEqual(403,(await http.post("/api/state/append", json={"material":"notes", **data},headers=auth)).status_code)
            overview=(await http.get("/api/workbench/overview",headers=auth)).json()
            self.assertEqual({"notes"}, set(overview["materials"]))
        await peer.close()
        restarted=await self.start_node(root)
        await self.wait_ready(node,restarted)
        with self.assertRaises(ResearchError):
            await restarted.state.call("export",{"material":"archive"},restarted.operator())
        with self.assertRaises(ResearchError) as full:
            await join_token.redeem(token, "second", SigningKey(), lan=True)
        self.assertEqual("join_token_full", full.exception.code)

    async def test_node_card_renames_do_not_change_or_expose_identity(self):
        import httpx
        from cordate.network import join_token
        from cordate.web.server import create_app
        cfg=initialize_project(self.root/"owner",template="blank",project_id="identity",model="test",node_id="a",lan=True)
        owner=await self.start_node(cfg.root)
        ticket=join_token.issue(owner.network,1,trusted_replica=True)
        peer_root=self.root/"peer"
        await join_token.join_with_token(ticket["token"],peer_root,node_id="b",node_profile={"display_name":"实验室","owner_name":"测试联系人","owner_email":"test@example.org"},display_name="实验室",lan=True)
        peer=await self.start_node(peer_root)
        uid=owner.node_info.uid
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(owner,manage_lifecycle=False)),
                                     base_url="http://localhost") as client:
            path="/api/workbench/node-profile"
            payload={"expected":{}, "profile":{"display_name":"实验室","description":"本机","owner_name":"测试联系人"}}
            self.assertEqual(401,(await client.post(path,json=payload)).status_code)
            client.headers["Authorization"]="Bearer "+owner.auth.token_file.read_text().strip()
            self.assertEqual(200,(await client.post(path,json=payload)).status_code)
            self.assertEqual(409,(await client.post(path,json=payload)).status_code)
            self.assertEqual(400,(await client.post(path,json={"expected":payload["profile"],"profile":{"uid":peer.node_info.uid}})).status_code)
            await owner.network.probe()
            summary=(await client.get("/api/workbench/summary")).json()
            self.assertEqual({"实验室 · 测试联系人（1）","实验室 · 测试联系人（2）"},set(summary["node_names"].values()))
            self.assertEqual(peer.node_info.uid,owner.network.member_uids()["b"])
            self.assertNotIn(uid,str(summary));self.assertNotIn(peer.node_info.uid,str(summary))
            owner.network._remember_uid(peer.network.key.public,uid)
            self.assertEqual(peer.node_info.uid,owner.network.member_uids()["b"])
        await owner.close()
        restarted=await self.start_node(cfg.root)
        self.assertEqual(uid,restarted.node_info.uid)
        self.assertEqual("实验室",restarted.local_profile()["display_name"])

    async def test_token_concurrent_admission_restart_and_exhaustion(self):
        from cordate.network import join_token
        from cordate.errors import ResearchError
        import httpx
        import socket
        from cordate.web.server import create_app

        initial = initialize_project(self.root / "a", template="demo", project_id="token-integration",
                                     node_id="a", lan=True)
        raw = initial.source_document("agents.yaml")
        # Token routes need a stable advertised port across publisher restarts.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            raw["deployment"]["network"]["iroh"]["bind_addr"] = f"127.0.0.1:{probe.getsockname()[1]}"
        self.write_project(initial.root, raw)
        a = await self.start_node(initial.root)
        endpoint = "/api/network/join-token"
        server = httpx.ASGITransport(app=create_app(a, manage_lifecycle=False))
        async with httpx.AsyncClient(transport=server, base_url="http://127.0.0.1:8765") as client:
            self.assertEqual(401, (await client.post(endpoint, json={})).status_code)
            headers={"Authorization":"Bearer "+a.auth.token_file.read_text().strip()}
            self.assertEqual(100, (await client.post(endpoint, json={"trusted_replica":True}, headers=headers)).json()["max_nodes"])
            for limit in [0, -1, True, "2", 1.5]:
                self.assertEqual(400,(await client.post(endpoint, json={"max_nodes":limit,"trusted_replica":True},headers=headers)).status_code)
            result=(await client.post(endpoint, json={"max_nodes":1,"trusted_replica":True},headers=headers)).json()
        token=result["token"]
        token_id=result["token_id"]
        roots=[self.root / "b", self.root / "c"]
        # Two callers can get configurations before either occupies the last seat.
        for root in roots:
            cfg=await join_token.join_with_token(token,root,node_id=root.name,node_profile={"display_name":"实验室","owner_name":"测试联系人","owner_email":"test@example.org"},lan=True)
            source=cfg.source_document("agents.yaml")
            source["deployment"]["network"]["iroh"]["bind_addr"]="127.0.0.1:0"
            self.write_project(root,source)
        self.assertFalse(token_seats.count(a.store,token_id))
        outcomes=await asyncio.gather(*(self.start_node(root) for root in roots),return_exceptions=True)
        winners=[n for n in outcomes if isinstance(n,Node)]
        self.assertEqual(len(winners),1,str(outcomes))
        winner=winners[0]
        denied=next(n for n in outcomes if isinstance(n,ResearchError))
        self.assertEqual(denied.code,"join_token_full")
        winning_id = winner.config.node_id
        key_file = winner.root / ".cordate/endpoint.key"
        from cordate.network.security import SigningKey
        # Editing a grant fails its signature, even if the new limit is well-formed.
        ticket = await join_token.redeem(token, winning_id, SigningKey.load(key_file), lan=True)
        ticket["invitation"]["body"]["max_nodes"] = 200
        with self.assertRaises(ResearchError) as tampered:
            a.network._verify_join_permission(ticket["invitation"], winning_id, winner.network.key.public)
        self.assertEqual(tampered.exception.code, "invalid_signature")
        await self.wait_ready(a,winner)
        self.assertEqual(1,token_seats.count(a.store,token_id))
        self.assertEqual(winner.network.key.public,token_seats.endpoint_for(a.store,token_id,winner.config.node_id))
        self.assertEqual(token_seats.count(a.store,token_id),token_seats.count(winner.store,token_id))
        winner_root=winner.root
        await winner.close()
        winner=await self.start_node(winner_root)
        await self.wait_ready(a,winner)
        self.assertEqual(token_seats.count(a.store,token_id),1)
        await winner.network.leave()
        await winner.close()
        await a.close()
        a=await self.start_node(initial.root)
        self.assertEqual(set(a.network.committer.view()["members"]),{"a"})
        with self.assertRaises(ResearchError) as full:
            await join_token.join_with_token(token,self.root/"new",node_id="new",node_profile={"display_name":"实验室","owner_name":"测试联系人","owner_email":"test@example.org"},lan=True)
        self.assertEqual(full.exception.code,"join_token_full")
        with self.assertRaises(ResearchError) as replacement:
            await join_token.join_with_token(token,self.root/"wrong-key",node_id=winning_id,node_profile={"display_name":"实验室","owner_name":"测试联系人","owner_email":"test@example.org"},lan=True)
        self.assertEqual(replacement.exception.code,"node_identity_mismatch")
        restored=await join_token.join_with_token(token,self.root/"restored",node_id=winning_id,node_profile={"display_name":"实验室","owner_name":"测试联系人","owner_email":"test@example.org"},lan=True,endpoint_key=key_file)
        recreated=await self.start_node(restored.root)
        await self.wait_ready(a,recreated)
        self.assertEqual(1,token_seats.count(a.store,token_id))
        self.assertEqual(recreated.network.key.public,token_seats.endpoint_for(a.store,token_id,winning_id))
        # A fresh token has its own allowance.
        second=join_token.issue(a.network,1,trusted_replica=True)
        await join_token.join_with_token(second["token"],self.root/"new",node_id="new",node_profile={"display_name":"实验室","owner_name":"测试联系人","owner_email":"test@example.org"},lan=True)
        self.assertNotEqual(second["token_id"],result["token_id"])

    async def test_interrupted_admission_resumes_with_original_token_and_database(self):
        from unittest.mock import patch
        from cordate.errors import ResearchError
        from cordate.network import join_token

        initial = initialize_project(self.root / "a", template="demo", project_id="resume-join",
                                     node_id="a", lan=True)
        raw = initial.source_document("agents.yaml")
        raw["deployment"]["network"]["iroh"]["bind_addr"] = "127.0.0.1:0"
        self.write_project(initial.root, raw)
        a = await self.start_node(initial.root)
        token = join_token.issue(a.network, 2, trusted_replica=True)
        token_id = token["token_id"]
        for node_id, stop_before_decision in [("b", True), ("c", False)]:
            with self.subTest(node_id=node_id):
                root = self.root / node_id
                cfg = await join_token.join_with_token(token["token"], root, node_id=node_id,node_profile={"display_name":"实验室","owner_name":"测试联系人","owner_email":"test@example.org"}, lan=True)
                raw = cfg.source_document("agents.yaml")
                raw["deployment"]["network"]["iroh"]["bind_addr"] = "127.0.0.1:0"
                self.write_project(root, raw)
                rpc = a.network.rpc_contact

                child_code = """
import asyncio, os, sys
from cordate.app import Node
from cordate.state import token_seats
from cordate.network import NetworkNode
dispatch = NetworkNode._dispatch
install = NetworkNode._install_manifest
async def stop_after_checkpoint(self, source, signed):
    await install(self, source, signed)
    if sys.argv[2] == "checkpoint":
        os._exit(73)
async def stop_at_boundary(self, sender, key, method, payload):
    if method == "decision" and sys.argv[2] == "decision":
        command = payload["decision"]["candidate"]["body"]["command"].get("command", {})
        proof = command.get("joining", {}).get("ready_proof", {}).get("body", {})
        if proof.get("node_id") == self.node_id:
            os._exit(74)
    return await dispatch(self, sender, key, method, payload)
NetworkNode._install_manifest = stop_after_checkpoint
NetworkNode._dispatch = stop_at_boundary
asyncio.run(Node(sys.argv[1], auto_drive=False).start())
"""
                child = await asyncio.create_subprocess_exec(
                    sys.executable, "-c", child_code, str(root),
                    "checkpoint" if stop_before_decision else "decision",
                    env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
                )
                try:
                    self.assertEqual(73 if stop_before_decision else 74, await asyncio.wait_for(child.wait(), 25))
                finally:
                    if child.returncode is None:
                        child.kill()
                        await child.wait()
                self.assertEqual(not stop_before_decision, node_id in a.network.committer.view()["members"])
                if stop_before_decision:
                    # A pre-upgrade interrupted node has the checkpoint but no pending marker.
                    db = sqlite3.connect(root / load_project(root).deployment["state_storage"]["directory"] / "state.sqlite3")
                    try:
                        db.execute("DELETE FROM local WHERE namespace='network_join' AND key='pending'")
                        db.commit()
                    finally:
                        db.close()
                    data = b"published during the interrupted admission" * 10000
                    ref = a.state.import_content(data, principal=a.operator())
                    write = asyncio.create_task(a.state.call("append", {"material": "discussion", "entry": {
                        "domain": {"contribution": "arrived while joining"}, "content_ref": ref,
                    }}, a.operator(), "during-join"))
                    await asyncio.sleep(0)  # Queue the write behind the interrupted transfer.

                async def no_old_route(peer, contact, method, payload):
                    if peer == node_id:
                        self.assertNotIn(method, {"install_checkpoint", "decision"})
                    return await rpc(peer, contact, method, payload)

                with patch.object(a.network, "rpc_contact", side_effect=no_old_route):
                    restored = await self.start_node(root)
                await self.wait_ready(a, restored)
                self.assertEqual(a.network._head_summary(), restored.network._head_summary())
                if stop_before_decision:
                    receipt = await write
                    self.assertEqual("committed", receipt["status"])
                    self.assertEqual(receipt, restored.store.operation("during-join")["receipt"])
                    self.assertEqual(data, (restored.store.content_dir / ref["sha256"]).read_bytes())
                self.assertEqual(restored.network.key.public, token_seats.endpoint_for(a.store,token_id,node_id))
                self.assertEqual("committed", (await restored.network.leave())["status"])
                await restored.close()
                with self.assertRaises(ResearchError) as departed:
                    await self.start_node(root)
                self.assertEqual("node_identity_mismatch", departed.exception.code)
        self.assertEqual(2,token_seats.count(a.store,token_id))
        self.assertTrue(all(token_seats.endpoint_for(a.store,token_id,m) for m in ("b","c")))

    async def test_cli_join_publication_local_choices_and_original_root_restart(self):
        a_root, b_root = self.root / "a", self.root / "b"
        initial = initialize_project(
            a_root,
            template="demo",
            project_id="node-integration",
            owner_name="Publisher", owner_email="publisher@example.org",
            node_id="node-a",
            lan=True,
        )
        raw = yaml.safe_load(initial.read_text("agents.yaml"))
        raw["deployment"]["network"]["iroh"]["bind_addr"] = "127.0.0.1:0"
        self.write_project(a_root, raw)
        a = await self.start_node(a_root)
        await self.wait_ready(a)

        # Use the same encrypted join artifact and helper as the public CLI.
        join_file = write_private_json(
            self.root / "join-b.json",
            a.network.join_info(node_id="node-b", include_publication=True),
        )
        joined = join_project(
            join_file, b_root, node_id="node-b", execution_source="host", lan=True
        )
        self.assertNotIn("node_profile", joined.deployment)
        raw = yaml.safe_load(joined.read_text("agents.yaml"))
        raw["deployment"]["node_profile"] = {"owner_name":"Peer", "owner_email":"peer@example.org"}
        raw["deployment"]["network"]["iroh"]["bind_addr"] = "127.0.0.1:0"
        raw["deployment"]["instance_groups"]["research"]["count"] = 3
        self.write_project(b_root, raw)
        local_prompt = (
            joined.read_text("prompts/researcher.md")
            + "\nNode B local research instructions.\n"
        )
        (local_directory(b_root) / "prompts").mkdir(exist_ok=True)
        (local_directory(b_root) / "prompts/researcher.md").write_text(local_prompt, encoding="utf-8")
        b = await self.start_node(b_root)
        await self.wait_ready(a, b)
        self.assertEqual(
            set(a.network.committer.view()["members"]), {"node-a", "node-b"}
        )
        self.assertIsNone(a.driver)
        self.assertIsNone(b.driver)
        await a.network.probe()
        self.assertEqual(a.member_profiles()["node-b"]["owner_name"], "Peer")
        self.assertEqual(b.member_profiles()["node-a"]["owner_email"], "publisher@example.org")
        operator_token = b.auth.token_file.read_text(encoding="utf-8").strip()
        self.assertEqual(
            b.auth.authenticate(operator_token, "operator")["kind"], "user"
        )

        written = await asyncio.wait_for(
            a.state.call(
                "state.append",
                {
                    "material": "discussion",
                    "entry": {
                        "record_type": "message",
                        "domain": {"contribution": "confirmed before restart"},
                    },
                },
                a.operator(),
                operation_id="assembled-shared-write",
            ),
            20,
        )
        self.assertEqual(written["status"], "committed", written)
        record_id = written["result"]["record_ids"][0]
        found = await b.state.call(
            "state.get", {"material": "discussion", "id": record_id}, b.operator()
        )
        self.assertEqual(
            found["record"]["domain"]["contribution"], "confirmed before restart"
        )

        previous_common = a.config.common_version
        raw = yaml.safe_load(a.read_config_file("agents.yaml"))
        raw["project"]["limits"]["token_limit"] = 20000
        raw["model_policies"]["reviewer_models"]["allowed_model_ids"] = [
            "demo-model",
            "demo-secondary",
        ]
        published = await asyncio.wait_for(
            a.publish_config(
                {
                    "agents.yaml": yaml.safe_dump(
                        raw, allow_unicode=True, sort_keys=False
                    )
                },
                a.config.version,
            ),
            30,
        )
        self.assertEqual(published["status"], "committed", published)
        await self.wait_ready(a, b)
        self.assertNotEqual(a.config.common_version, previous_common)
        self.assertEqual(a.config.common_version, b.config.common_version)
        for node in (a, b):
            self.assertEqual(node.state.config.version, node.config.version)
            self.assertEqual(node.runtime.config.version, node.config.version)
            self.assertEqual(
                (await node.state.control_snapshot())["budget"]["token_limit"], 20000
            )
            self.assertEqual(
                node.config.raw["model_policies"]["reviewer_models"][
                    "allowed_model_ids"
                ],
                ["demo-model", "demo-secondary"],
            )
            self.assertIsNone(node.config_error)

        self.assertEqual(b.config.groups["research"]["count"], 3)
        self.assertEqual(b.config.read_text("prompts/researcher.md"), local_prompt)
        self.assertEqual(b.config.root, b_root)
        active_root, active_version = b.config.root, b.config.version
        old_disk = yaml.safe_load((local_directory(b_root) / "agents.yaml").read_text(encoding="utf-8"))
        self.assertEqual(old_disk["project"]["limits"]["token_limit"], 20000)
        active_disk = yaml.safe_load(b.read_config_file("agents.yaml"))
        self.assertEqual(active_disk["project"]["limits"]["token_limit"], 20000)
        self.assertNotIn("participation", active_disk["project"])
        self.assertNotIn("transport", active_disk["project"]["network"])
        self.assertNotIn("state_storage", active_disk["deployment"])
        self.assertEqual(
            str(b.store.path.parent), active_disk["deployment"]["state_directory"]
        )
        self.assertEqual(
            str(b_root / ".cordate" / "endpoint.key"),
            active_disk["deployment"]["network"]["endpoint_key_ref"],
        )
        self.assertEqual(
            str(b_root / ".cordate" / "join.json"),
            active_disk["deployment"]["network"]["join_info_file"],
        )
        for role_id in b.config.characters:
            role = b.config.source_document("characters/" + role_id + ".yaml")
            self.assertNotIn("id", role)
            self.assertNotIn("private_states", role)
        for tool in b.config.tools.values():
            descriptor = b.config.source_document(tool["path"])
            self.assertNotIn("retry_safe", descriptor)
            self.assertNotIn("documentation", descriptor)
            self.assertNotIn("path", descriptor)
        self.assertEqual(b.read_config_file("prompts/researcher.md"), local_prompt)
        files = {entry["path"]: entry["bytes"] for entry in b.config_files()}
        self.assertIn("states/discussion.yaml", files)
        self.assertEqual(
            files["agents.yaml"], (local_directory(active_root) / "agents.yaml").stat().st_size
        )
        local_prompt += "\nUpdated after publication.\n"
        await b.edit_config({"prompts/researcher.md": local_prompt}, b.config.version)
        self.assertEqual(local_prompt, (local_directory(b_root) / "prompts/researcher.md").read_text())
        active_version = b.config.version
        database, endpoint_public = b.store.path, b.network.key.public

        # Restart through the original CLI directory, not its publication cache.
        await asyncio.wait_for(b.close(), 15)
        b = await self.start_node(b_root)
        await self.wait_ready(a, b)
        self.assertEqual(b.store.path, database)
        self.assertEqual(b.network.key.public, endpoint_public)
        self.assertEqual(b.config.root, active_root)
        self.assertEqual(b.config.version, active_version)
        self.assertEqual(b.config.common_version, a.config.common_version)
        self.assertEqual(b.config.groups["research"]["count"], 3)
        self.assertEqual(b.read_config_file("prompts/researcher.md"), local_prompt)
        self.assertEqual(
            b.auth.authenticate(operator_token, "operator")["kind"], "user"
        )
        found = await b.state.call(
            "state.get", {"material": "discussion", "id": record_id}, b.operator()
        )
        self.assertEqual(
            found["record"]["domain"]["contribution"], "confirmed before restart"
        )

        left = await asyncio.wait_for(b.network.leave(), 20)
        self.assertEqual(left["status"], "committed", left)
        self.assertEqual(set(a.network.committer.view()["members"]), {"node-a"})
        await self.wait_ready(a)


if __name__ == "__main__":
    unittest.main()
