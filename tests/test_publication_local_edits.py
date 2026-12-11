"""Applying a signed common package must honor member choices made after staging."""
import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
import test_node_network as fixtures
from cordate.config import load_project
from cordate.config.sources import local_directory
from cordate.errors import ResearchError
from cordate.network import MemoryTransport, NetworkNode, SigningKey
from cordate.scaffold import initialize_project, join_project, write_private_json


class PublicationLocalEditTests(unittest.IsolatedAsyncioTestCase):
    async def test_checkpoint_for_same_common_version_fetches_the_exact_new_publication(self):
        a,b = await self.project(("b",))
        original = a.config._files["agents.yaml"].decode()
        alternate = a.config.source_document("agents.yaml")
        alternate["project"]["network"]["mode"] = "decentralized"
        other = yaml.safe_dump(alternate,allow_unicode=True,sort_keys=False)
        async def publish(text):
            result = await a.publish_config({"agents.yaml":text},a.config.version)
            self.assertEqual("committed",result["status"])
            return result
        first = await publish(other)
        self.assertTrue(await b.network.probe())
        previous = b.store.get_shared("config_publication")
        a.network.transport.blocked.add(b.network.key.public)
        self.assertFalse(await b.network.probe())
        prompt = "Setting saved on an isolated member.\n"
        await self.edit(b,"approved",prompt)
        await publish(original)
        final = await publish(other)
        latest = a.store.get_shared("config_publication")
        self.assertEqual(previous["common_version"],latest["common_version"])
        self.assertNotEqual(previous["sha256"],latest["sha256"])
        self.assertIsNone(b.store.get_local("staged_publications",latest["sha256"]))
        a.network.transport.blocked.clear()
        with patch.object(b.network,"rpc_contact",wraps=b.network.rpc_contact) as transport:
            self.assertTrue(await b.network.probe())
        self.assertIn("current_config",[call.args[2] for call in transport.await_args_list])
        self.assertEqual(latest,b.store.get_shared("config_publication"))
        self.assertEqual(latest["sha256"],b.network._activated_sha)
        self.assertEqual(first,b.store.operation_receipt(first["operation_id"]))
        self.assertEqual(final,b.store.operation_receipt(final["operation_id"]))
        self.assert_local(b,latest["common_version"],"approved",prompt)

    async def test_publisher_releases_ordering_while_its_local_save_finishes(self):
        a,b = await self.project(("b",))
        job = await self.start_publication(a)
        ready, release = asyncio.Event(),asyncio.Event()
        reload = a.runtime.reload
        async def pause(*args,**kwargs):
            if not kwargs.get("control_already_applied"):
                ready.set()
                await release.wait()
            return await reload(*args,**kwargs)
        with patch.object(a.runtime,"reload",pause):
            saving = asyncio.create_task(self.edit(a,"approved","Publisher edit while draining.\n"))
            try:
                await asyncio.wait_for(ready.wait(),3)
                await self.finish_publication(a)
                self.assertIsNone(a.store.operation_receipt(job["operation_id"]))
                self.assertEqual(1,len(a.store.pending_publications()))
            finally:
                release.set()
                await asyncio.wait_for(saving,3)
        await a.network._resume_publication()
        self.assertTrue(await b.network.probe())
        result = a.store.operation_receipt(job["operation_id"])
        self.assertEqual("committed",result["status"])
        self.assertEqual(result,b.store.operation_receipt(job["operation_id"]))
        self.assert_local(a,job["metadata"]["common_version"],"approved","Publisher edit while draining.\n")

    async def test_unrecoverable_legacy_publisher_baseline_preserves_local_configuration(self):
        a,b = await self.project(("b",))
        await self.edit(a,"baseline","Local baseline absent from the signed genesis.\n")
        job = await self.start_publication(a)
        sha = job["metadata"]["sha256"]
        baseline = a.store.get_local("staged_publications",sha)["baseline_version"]
        old_common = a.state.common_version
        # Older pending jobs retain their candidate directory and full version,
        # but did not persist the original hashes of changed local choices.
        job.pop("publisher_choices")
        job.pop("local_baseline_version")
        a.store.put_local("publication_jobs",job["metadata"]["common_version"],job)
        a.network._publication_local_choices.clear()
        prompt = "Locally saved after staging.\n"
        await self.edit(a,"approved",prompt)
        await self.finish_publication(a)
        receipt = a.store.operation_receipt(job["operation_id"])
        self.assertEqual("rejected",receipt["status"])
        self.assertEqual("local_configuration_changed",receipt["error"]["details"][0]["code"])
        self.assert_local(a,old_common,"approved",prompt)
        self.assertEqual(receipt,b.store.operation_receipt(job["operation_id"]))
        self.assertEqual("running",a.state._control()["project"]["status"])
        self.assertEqual(baseline,a.store.get_local("staged_publications",sha)["baseline_version"])

    async def test_already_confirmed_legacy_publication_with_missing_base_can_adopt_current_choices(self):
        a,b = await self.project(("b",))
        await self.edit(a,"baseline","Unpublished original baseline.\n")
        job = await self.start_publication(a)
        sha = job["metadata"]["sha256"]
        job.pop("publisher_choices")
        job.pop("local_baseline_version")
        a.store.put_local("publication_jobs",job["metadata"]["common_version"],job)
        # Preserve the old-format signed decision, interrupting before its filesystem handoff.
        with patch.object(a.network,"_apply_publication",side_effect=RuntimeError("interrupt before activation")):
            with self.assertRaisesRegex(RuntimeError,"interrupt before activation"):
                await self.finish_publication(a)
        receipt = a.store.operation_receipt(job["operation_id"])
        self.assertEqual("committed",receipt["status"])
        root = a.root
        prompt = "Local choice made before reopening the publisher.\n"
        await a.close()
        (local_directory(root)/"prompts"/"researcher.md").write_text(prompt)
        reopened = await self.f.start_node(root)
        self.assertTrue(await reopened.network.probe())
        self.assertTrue(await b.network.probe())
        self.assert_local(reopened,job["metadata"]["common_version"],"baseline",prompt)
        self.assertEqual(receipt,reopened.store.operation_receipt(job["operation_id"]))
        self.assertEqual(receipt,b.store.operation_receipt(job["operation_id"]))
        self.assertTrue(reopened.store.get_local("staged_publications",sha)["legacy_local_choices_retained"])

    async def test_checkpoint_refreshes_member_settings_and_rechecks_after_contents_arrive(self):
        a,b = await self.project(("b",))
        job = await self.start_publication(a)
        a.network.transport.blocked.add(b.network.key.public)
        await self.finish_publication(a)
        self.assertEqual("committed",a.store.operation_receipt(job["operation_id"])["status"])
        a.network.transport.blocked.clear()
        # Force a checkpoint, then change the local selection while its signed contents are in transit.
        a.store.delete_local("protocol_decisions",str(b.network._head_summary()["position"]+1))
        first, release = asyncio.Event(),asyncio.Event()
        rpc, downloads = b.network.rpc_contact, []
        async def held(peer,contact,method,payload):
            value = await rpc(peer,contact,method,payload)
            if method == "publication_chunk":
                downloads.append(payload["offset"])
            if method == "checkpoint_chunk":
                first.set()
                await release.wait()
            return value
        with patch.object(b.network,"rpc_contact",held):
            recovery = asyncio.create_task(b.network.probe())
            try:
                await asyncio.wait_for(first.wait(),4)
                await self.edit(b,"approved","Saved during the checkpoint.\n")
            finally:
                release.set()
            self.assertTrue(await asyncio.wait_for(recovery,5))
        self.assertEqual([],downloads)
        self.assert_local(b,a.state.common_version,"approved","Saved during the checkpoint.\n")
        self.assertEqual(a.network._head_summary(),b.network._head_summary())

    async def asyncSetUp(self):
        self.f = fixtures.NodeNetworkTests()
        await self.f.asyncSetUp()
        registry = {}
        class Loopback(MemoryTransport):
            def __init__(self, secret, settings):
                super().__init__(SigningKey(secret).public, registry)
        self.enterContext(patch("cordate.network.node.IrohTransport",Loopback))
        self.addAsyncCleanup(self.f.asyncTearDown)

    async def project(self, members):
        root = self.f.root/"a"
        cfg = initialize_project(root,template="blank",lan=True,node_id="a",model="baseline")
        doc = cfg.source_document("agents.yaml")
        doc["model_policies"] = {"research-policy":{"allowed_model_ids":["baseline","approved","old-choice"]}}
        self.f.write_project(root,doc)
        role = cfg.source_document("characters/researcher.yaml")
        role["model_policy"] = "research-policy"
        path = local_directory(root)/"characters"/"researcher.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(yaml.safe_dump(role,allow_unicode=True))
        a = await self.f.start_node(root)
        nodes = [a]
        for name in members:
            invite = write_private_json(self.f.root/(name+".json"),a.network.join_info(node_id=name,include_publication=True))
            cfg = join_project(invite,self.f.root/name,node_id=name,execution_source="host",model="baseline",lan=True)
            nodes.append(await self.f.start_node(cfg.root))
        await self.f.wait_ready(*nodes)
        return nodes

    async def start_publication(self, a, *, candidate_defaults=None, candidate_profile=None):
        grant = {"kind":"admit","execution_id":"run-before-publication","instance_id":"researcher",
                 "node_id":"a","role_id":"researcher","owner":"test","tokens_reservation":10,
                 "model_admission":{"model":"baseline","source":"test-controller","selection":"registered_host"}}
        self.assertEqual("committed",(await a.state.submit_control_change(grant,"grant"))["status"])
        doc = a.config.source_document("agents.yaml")
        doc["model_policies"]["research-policy"]["allowed_model_ids"] = ["baseline","approved"]
        if candidate_defaults:
            doc["deployment"]["defaults"].update(candidate_defaults)
        if candidate_profile:
            doc["deployment"].setdefault("node_profile",{}).update(candidate_profile)
        result = await a.publish_config({"agents.yaml":yaml.safe_dump(doc,allow_unicode=True)},a.config.version)
        self.assertEqual("pending",result["status"],result)
        self.assertEqual("draining",result["result"]["phase"])
        job, = a.store.pending_publications()
        self.assertNotEqual(a.state.common_version,job["metadata"]["common_version"])
        self.assertEqual(job["operation_id"],result["operation_id"])
        return job

    async def test_operator_can_follow_a_pending_publication_by_its_original_id(self):
        import httpx
        from cordate.web.server import create_app
        a,b = await self.project(("b",))
        job = await self.start_publication(a)
        op = job["operation_id"]
        url = "/api/config/publications/"+op
        headers = {"Authorization":"Bearer "+a.auth.token_file.read_text().strip()}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(a,manage_lifecycle=False)),
                                     base_url="http://127.0.0.1") as client:
            self.assertEqual(401,(await client.get(url)).status_code)
            head = a.network._head_summary()
            for _ in range(2):
                waiting = (await client.get(url,headers=headers)).json()
                self.assertEqual({"status":"pending","operation_id":op,"result":{"phase":"draining"}},waiting)
            self.assertEqual(head,a.network._head_summary())
            await self.finish_publication(a)
            actual = (await client.get(url,headers=headers)).json()
            self.assertEqual("committed",actual["status"])
            self.assertEqual(a.store.operation_receipt(op),actual)
            self.assertEqual(b.store.operation_receipt(op),actual)
            missing = 'publication:'+'0'*64
            self.assertEqual({"status":"unknown","operation_id":missing},
                             (await client.get("/api/config/publications/"+missing,headers=headers)).json())

    async def finish_publication(self, a):
        settled = await a.state.submit_control_change({
            "kind":"settle","execution_id":"run-before-publication","report_seq":1,"usage":{"tokens":3,"execution_seconds":1},
            "finished":True,"release_slot":True}, "settle")
        self.assertEqual("committed",settled["status"])
        await asyncio.wait_for(a.network._resume_publication(),5)

    async def test_preparing_web_candidate_preserves_a_publication_confirmed_while_it_was_copying(self):
        from test_publication_stage_io import WorkGate
        a,b = await self.project(("b",))
        base = a.config.version
        first = await self.start_publication(a)
        changes = a.config.source_document("agents.yaml")
        changes["project"].setdefault("limits",{})["token_limit"] = 72001
        gate, build = WorkGate(),a._build_publication_candidate
        def slow(*args):
            gate.hold();return build(*args)
        with patch.object(a,"_build_publication_candidate",slow):
            request = asyncio.create_task(a.publish_config({"agents.yaml":yaml.safe_dump(changes)},base))
            try:
                await gate.wait(self)
                await self.finish_publication(a)
                self.assertEqual(first["metadata"]["common_version"],a.state.common_version)
                self.assertFalse(request.done())
            finally:
                gate.release.set()
                result, = await asyncio.wait_for(asyncio.gather(request,return_exceptions=True),5)
        self.assertIsInstance(result,ResearchError)
        self.assertEqual("version_conflict",result.code)
        history = a.store.publication_submissions(None,12)["items"]
        self.assertEqual([first["operation_id"]],[entry["operation_id"] for entry in history])
        self.assertEqual("committed",history[0]["receipt"]["status"])
        self.assertEqual(history[0]["receipt"],b.store.operation_receipt(first["operation_id"]))

    async def test_orderly_publisher_shutdown_while_staging_resumes_the_registered_job_after_reopen(self):
        from test_publication_stage_io import WorkGate
        import cordate.network.node as network
        a,b = await self.project(("b",))
        rules = a.config.source_document("agents.yaml")
        rules["project"].setdefault("limits",{})["token_limit"] = 73001
        gate,unpack = WorkGate(),network.open_publication
        def at_staging(*args,**kwargs):
            gate.hold()
            return unpack(*args,**kwargs)
        with patch.object(network,"open_publication",at_staging):
            task = asyncio.create_task(a.publish_config({"agents.yaml":yaml.safe_dump(rules)},a.config.version))
            try:
                await gate.wait(self)
                job, = a.store.pending_publications()
                closing = asyncio.create_task(a.close())
                async with asyncio.timeout(2):
                    while not a.network._closed: await asyncio.sleep(.005)
            finally:
                gate.release.set()
            result = await asyncio.wait_for(task,5)
            await asyncio.wait_for(closing,5)
        self.assertEqual("pending",result["status"],result)
        self.assertEqual(job["operation_id"],result["operation_id"])
        a = await self.f.start_node(a.root)
        await asyncio.wait_for(a.network._resume_publication(),5)
        receipt = a.store.operation_receipt(job["operation_id"])
        self.assertEqual("committed",receipt["status"])
        self.assertEqual(receipt,b.store.operation_receipt(job["operation_id"]))

    async def test_member_shutting_down_in_preflight_can_catch_up_with_the_same_publication(self):
        from test_publication_stage_io import WorkGate
        a,b = await self.project(("b",))
        rules = a.config.source_document("agents.yaml")
        rules["project"].setdefault("limits",{})["token_limit"] = 73002
        gate,build = WorkGate(),b.network._build_publication
        def slow(*args):
            gate.hold();return build(*args)
        with patch.object(b.network,"_build_publication",slow):
            request=asyncio.create_task(a.publish_config({"agents.yaml":yaml.safe_dump(rules)},a.config.version))
            try:
                await gate.wait(self)
                stopping=asyncio.create_task(b.close())
                async with asyncio.timeout(2):
                    while not b.network._closed: await asyncio.sleep(.005)
            finally:
                gate.release.set()
            receipt=await asyncio.wait_for(request,6)
            await asyncio.wait_for(stopping,5)
        self.assertEqual("committed",receipt["status"],receipt)
        b=await self.f.start_node(b.root)
        self.assertTrue(await b.network.probe())
        self.assertEqual(receipt,b.store.operation_receipt(receipt["operation_id"]))
        self.assertEqual(73002,b.config.project["limits"]["token_limit"])

    async def test_workbench_submission_keeps_original_text_and_rejection_across_retry_and_restart(self):
        import httpx
        import zipfile
        from cordate.web.server import create_app
        a,b = await self.project(("b",))
        root,base = a.root,a.config.version
        doc = a.config.source_document("agents.yaml")
        doc["project"]["network"]["mode"] = "decentralized"
        submitted = {"agents.yaml":("# 本次发布须保留的备注\n"+yaml.safe_dump(doc)).replace("\n","\r\n"),
                     "prompts/researcher.md":"给实验室的说明。\n\n"}
        problem = ResearchError("model_forbidden","该节点仍在使用旧模型",{"path":"researcher"})
        with patch.object(b.network,"_stage_config",side_effect=problem):
            failed = await a.publish_config(submitted,base)
        self.assertEqual("rejected",failed["status"])
        self.assertIsNone(a.store.operation_receipt(failed["operation_id"]))
        accepted = await a.publish_config(submitted,base)
        self.assertEqual("committed",accepted["status"])
        self.assertNotEqual(failed["operation_id"],accepted["operation_id"])
        self.assertEqual(accepted,b.store.operation_receipt(accepted["operation_id"]))
        old = a.store.get_local("publication_submissions",failed["operation_id"])
        self.assertTrue(a.network._publications.discard_transfer(old["transfer"]["sha256"]))
        await a.close()
        a = await self.f.start_node(root)
        def client(node):
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(node,manage_lifecycle=False)),
                                     base_url="http://127.0.0.1")
        def headers(node):
            return {"Authorization":"Bearer "+node.auth.token_file.read_text().strip()}
        endpoint = "/api/config/publications"
        async with client(a) as editor,client(b) as member:
            self.assertEqual(401,(await editor.get(endpoint)).status_code)
            self.assertEqual(403,(await member.get(endpoint,headers=headers(b))).status_code)
            selected = []
            read = zipfile.ZipFile.read
            def count_read(archive,info,*args,**kwargs):
                selected.append(info.filename)
                return read(archive,info,*args,**kwargs)
            with patch.object(zipfile.ZipFile,"read",count_read):
                first = (await editor.get(endpoint,params={"limit":1},headers=headers(a))).json()
                second = (await editor.get(endpoint,params={"limit":1,"before":first["next_cursor"]},headers=headers(a))).json()
                self.assertEqual(accepted,first["items"][0]["receipt"])
                self.assertEqual(failed,second["items"][0]["receipt"])
                self.assertIsNone(second["next_cursor"])
                self.assertEqual([],selected)
                for receipt in (failed,accepted):
                    url=endpoint+"/"+receipt["operation_id"]+"/files"
                    self.assertEqual(403,(await member.get(url,headers=headers(b))).status_code)
                    result=(await editor.get(url,headers=headers(a))).json()
                    self.assertEqual({"operation_id":receipt["operation_id"],"base_version":base,"files":submitted},result)
                self.assertCountEqual(list(submitted)*2,selected)

    async def edit(self, member, model, prompt=None):
        doc = member.config.source_document("agents.yaml")
        doc["deployment"]["defaults"]["model"] = model
        files = {"agents.yaml":yaml.safe_dump(doc,allow_unicode=True)}
        if prompt is not None:
            files["prompts/researcher.md"] = prompt
        result = await member.edit_config(files,member.config.version)
        self.assertEqual("adopted_at_controllable_boundary",result["status"])
        return result["version"]

    def assert_local(self, node, common, model, prompt):
        snapshots = (load_project(node.root),node.config,node.runtime.config,node.state.config)
        self.assertEqual({node.config.version},{cfg.version for cfg in snapshots})
        for cfg in snapshots:
            self.assertEqual(common,cfg.common_version)
            selection = cfg.resolve("researcher")
            self.assertEqual(model,selection["model"])
            self.assertIn(prompt,selection["prompt"])
            self.assertEqual(prompt,cfg.read_text("prompts/researcher.md"))

    async def test_rebuild_uses_verified_bytes_only_for_member_edited_during_drain(self):
        a,b,c = await self.project(("b","c"))
        job = await self.start_publication(a)
        sha, common = job["metadata"]["sha256"], job["metadata"]["common_version"]
        before = {node.config.node_id:node.store.get_local("staged_publications",sha) for node in (a,b,c)}
        pristine = Path(before["c"]["directory"]).stat().st_ino
        c_prompt = c.config.read_text("prompts/researcher.md")
        prompt = "Keep the local research question and proof notes.\n"
        edited = await self.edit(b,"approved",prompt)
        self.assertNotEqual(before["b"]["baseline_version"],edited)
        self.assert_local(b,a.state.common_version,"approved",prompt)

        fetched = []
        rpc = NetworkNode.rpc_contact
        async def observe(node,peer,contact,method,payload):
            if method == "publication_chunk":
                fetched.append((node.node_id,peer))
            return await rpc(node,peer,contact,method,payload)
        with patch.object(NetworkNode,"rpc_contact",observe):
            await self.finish_publication(a)
            for node in (a,b,c):
                self.assertTrue(await node.network.probe(),node.network.status())
            applied = a.store.operation_receipt(job["operation_id"])
            self.assertEqual("committed",applied["status"])
            for member in (a,b,c):
                self.assertEqual(applied,member.store.operation_receipt(job["operation_id"]))
                self.assertEqual(a.network._head_summary(),member.network._head_summary())
            self.assert_local(b,common,"approved",prompt)
            self.assert_local(c,common,"baseline",c_prompt)
            staged_c = c.store.get_local("staged_publications",sha)
            self.assertEqual(before["c"]["version"],staged_c["version"])
            self.assertEqual(pristine,Path(staged_c["directory"]).stat().st_ino)
            self.assertEqual([],fetched)
            root = b.root
            await b.close()
            reopened = await self.f.start_node(root)
            self.assertTrue(await reopened.network.probe())
            self.assert_local(reopened,common,"approved",prompt)
            self.assertEqual(applied,reopened.store.operation_receipt(job["operation_id"]))
            self.assertEqual([],fetched)

    async def test_incompatible_local_model_is_preserved_and_correctable_under_the_old_config(self):
        a,b,c = await self.project(("b","c"))
        job = await self.start_publication(a)
        old, common = b.state.common_version, job["metadata"]["common_version"]
        prompt = "The member's local laboratory instructions.\n"
        await self.edit(b,"old-choice",prompt)
        downloaded = []
        wire = b.network.rpc_contact
        async def observe(peer,contact,method,payload):
            if method == "publication_chunk":
                downloaded.append(payload["offset"])
            return await wire(peer,contact,method,payload)
        with patch.object(b.network,"rpc_contact",observe):
            await self.finish_publication(a)
            self.assertEqual(common,a.state.common_version)
            self.assertTrue(await c.network.probe())
            self.assertEqual(common,c.state.common_version)
            try:
                ready = await b.network.probe()
            except ResearchError:
                ready = False
            self.assertFalse(ready)
            self.assert_local(b,old,"old-choice",prompt)
            status = await b.status()
            self.assertEqual("model_forbidden",status["state"]["blocked_reason"])
            error = status["network"]["publication_error"]
            self.assertEqual("model_forbidden",error["code"])
            self.assertEqual("researcher",error["details"]["path"])
            from cordate.web.server import create_app
            import httpx
            headers = {"Authorization":"Bearer "+b.auth.token_file.read_text().strip()}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(b,manage_lifecycle=False)),
                                         base_url="http://127.0.0.1") as client:
                response = await client.get("/api/workbench/summary?local_only=true",headers=headers)
                self.assertEqual(200,response.status_code)
                self.assertEqual("researcher",response.json()["state"]["model_policy_group"])
            with patch("cordate.config.merge_published_config",side_effect=AssertionError("rebuilt unchanged incompatible inputs")):
                with self.assertRaises(ResearchError) as unchanged:
                    await b.network.probe()
                self.assertEqual("model_forbidden",unchanged.exception.code)
            self.assertTrue(error["message"])
            await self.edit(b,"approved")
            self.assertTrue(await b.network.probe(),b.network.status())
            self.assertIsNone(b.state.blocked_reason)
            self.assertNotIn("publication_error",b.network.status())
            self.assert_local(b,common,"approved",prompt)
            receipt = a.store.operation_receipt(job["operation_id"])
            self.assertEqual("committed",receipt["status"])
            self.assertEqual(receipt,b.store.operation_receipt(job["operation_id"]))
            self.assertEqual(a.network._head_summary(),b.network._head_summary())
            self.assertEqual([],downloaded)

    async def test_offline_former_master_recovers_from_the_same_offer_after_local_repair(self):
        import httpx
        from cordate.web.server import create_app
        a,b = await self.project(("b",))
        rules = a.config.source_document("agents.yaml")
        rules["project"]["master_node_id"] = "b"
        rules["deployment"]["instance_groups"]["researcher"]["count"] = 0
        role = a.config.source_document("characters/researcher.yaml")
        role["placement"] = "master_only"
        initial = await a.publish_config({"agents.yaml":yaml.safe_dump(rules),
                                         "characters/researcher.yaml":yaml.safe_dump(role)},a.config.version)
        self.assertEqual("committed",initial["status"])
        self.assertTrue(await b.network.probe())
        self.assertGreater(b.config.groups["researcher"]["count"],0)
        a.network.transport.blocked.add(b.network.key.public)
        self.assertFalse(await b.network.probe())
        headers = {"Authorization":"Bearer "+b.auth.token_file.read_text().strip()}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(b,manage_lifecycle=False)),
                                     base_url="http://127.0.0.1",headers=headers) as offline:
            state = (await offline.get("/api/workbench/summary?local_only=true")).json()["state"]
            self.assertFalse(state["ready"])
            self.assertTrue(state["materials_readable"])
            self.assertEqual(200,(await offline.post("/api/state/describe",json={})).status_code)
        await b.close()
        a.network.transport.blocked.clear()
        rules["project"]["master_node_id"] = "a"
        moved = await a.publish_config({"agents.yaml":yaml.safe_dump(rules)},a.config.version)
        self.assertEqual("committed",moved["status"])
        b = await self.f.start_node(b.root)
        self.assertEqual("placement_forbidden",b.state.blocked_reason)
        ref = a.network._publication_transfer()
        self.assertIsNotNone(b.store.get_local_json("publication_retry",ref["sha256"]))
        self.assertIsNone(b.store.operation_receipt(moved["operation_id"]))
        with patch.object(b.network,"rpc_contact",wraps=b.network.rpc_contact) as wire:
            for _ in range(2):
                with self.assertRaises(ResearchError) as conflict:
                    await b.network.probe()
                self.assertEqual("placement_forbidden",conflict.exception.code)
            self.assertNotIn("current_config",[call.args[2] for call in wire.await_args_list])
            self.assertNotIn("publication_chunk",[call.args[2] for call in wire.await_args_list])
        await b.close()
        with patch.object(NetworkNode,"_download",side_effect=AssertionError("downloaded a retained package")):
            b = await self.f.start_node(b.root)
            self.assertEqual("placement_forbidden",b.state.blocked_reason)
            # An older arbiter returns a normal signed status with no package metadata.
            old_status = a.network._peer_status
            def legacy_status(sender,payload):
                status = old_status(sender,payload)
                status.pop("publication_metadata",None)
                return status
            with patch.object(a.network,"_peer_status",legacy_status):
                with self.assertRaises(ResearchError) as conflict:
                    await b.network.probe()
                self.assertEqual("placement_forbidden",conflict.exception.code)
            headers = {"Authorization":"Bearer "+b.auth.token_file.read_text().strip()}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(b,manage_lifecycle=False)),
                                         base_url="http://127.0.0.1",headers=headers) as client:
                status = await client.get("/api/workbench/summary?local_only=true")
                state = status.json()["state"]
                self.assertEqual("researcher",state["placement_policy_group"])
                self.assertFalse(state["materials_readable"])
                local = b.config.source_document("agents.yaml")
                local["deployment"]["instance_groups"]["researcher"]["count"] = 0
                saved = await client.post("/api/config",json={"files":{"agents.yaml":yaml.safe_dump(local)},
                                                              "expected_version":b.config.version})
                self.assertEqual(200,saved.status_code,saved.text)
                self.assertTrue(await b.network.probe())
                ready = (await client.get("/api/workbench/summary?local_only=true")).json()["state"]
                self.assertTrue(ready["materials_readable"])
                self.assertNotIn("placement_policy_group",ready)
        self.assertEqual(moved,b.store.operation_receipt(moved["operation_id"]))
        self.assertEqual("a",b.config.project["master_node_id"])
        self.assertIsNone(b.store.get_local_json("publication_retry",ref["sha256"]))

    async def test_publisher_keeps_candidate_choices_and_later_edits_at_their_own_fields(self):
        a,b,c = await self.project(("b","c"))
        member_prompt = "Individual member B research instructions.\n"
        await self.edit(b,"baseline",member_prompt)
        original_c_prompt = c.config.read_text("prompts/researcher.md")
        queued_name = "Publisher laboratory"
        self.assertNotIn("node_profile",a.config.source_document("agents.yaml")["deployment"])
        job = await self.start_publication(a,candidate_defaults={"model":"approved","reasoning_effort":"high"},
                                           candidate_profile={"display_name":queued_name})
        common = job["metadata"]["common_version"]
        prompt = "Later publisher instructions after submitting the common package.\n"
        description = "Local instrument records on node A"
        local = a.config.source_document("agents.yaml")
        self.assertEqual("baseline",local["deployment"]["defaults"]["model"])
        local["deployment"]["defaults"]["reasoning_effort"] = "max"
        local["deployment"].setdefault("node_profile",{})["description"] = description
        result = await a.edit_config({"agents.yaml":yaml.safe_dump(local,allow_unicode=True),
                                      "prompts/researcher.md":prompt},a.config.version)
        self.assertEqual("adopted_at_controllable_boundary",result["status"])
        self.assert_local(a,a.state.common_version,"baseline",prompt)
        await self.finish_publication(a)
        receipt = a.store.operation_receipt(job["operation_id"])
        self.assertEqual("committed",receipt["status"],receipt)
        for node, model, expected_prompt in ((a,"approved",prompt),(b,"baseline",member_prompt),
                                             (c,"baseline",original_c_prompt)):
            self.assertTrue(await node.network.probe(),node.network.status())
            self.assert_local(node,common,model,expected_prompt)
            self.assertEqual(receipt,node.store.operation_receipt(job["operation_id"]))
            for cfg in (load_project(node.root),node.config,node.runtime.config):
                self.assertEqual("max" if node is a else None,cfg.resolve("researcher")["reasoning_effort"])
                self.assertEqual(description if node is a else None,cfg.deployment.get("node_profile",{}).get("description"))
                self.assertEqual(queued_name if node is a else None,cfg.deployment.get("node_profile",{}).get("display_name"))

    async def test_successful_save_is_preserved_when_a_signed_decision_arrives_after_the_disk_write(self):
        a,b,c = await self.project(("b","c"))
        job = await self.start_publication(a)
        old, common = b.config.common_version, job["metadata"]["common_version"]
        prompt = "This edit was saved while the signed publication was arriving.\n"
        local_files_written, decision_seen, reply_finished, allow_save = (asyncio.Event() for _ in range(4))
        apply_local, dispatch = b._apply_config, b.network._dispatch
        async def pause_save(candidate):
            # edit_config already installed its journaled files; runtime adoption is the remaining step.
            local_files_written.set()
            await allow_save.wait()
            return await apply_local(candidate)
        async def observe_decision(sender,public,method,payload):
            if method != "decision" or payload["decision"]["candidate"]["body"]["operation_id"] != job["operation_id"]:
                return await dispatch(sender,public,method,payload)
            decision_seen.set()
            try:
                return await dispatch(sender,public,method,payload)
            finally:
                reply_finished.set()
        async def save_and_check():
            version = await self.edit(b,"approved",prompt)
            self.assertEqual(version,b.config.version)
            self.assert_local(b,b.config.common_version,"approved",prompt)
        with patch.object(b,"_apply_config",pause_save), patch.object(b.network,"_dispatch",observe_decision):
            saving = asyncio.create_task(save_and_check())
            publishing = None
            try:
                await asyncio.wait_for(local_files_written.wait(),2)
                self.assertEqual("approved",load_project(b.root).resolve("researcher")["model"])
                self.assertEqual("baseline",b.runtime.config.resolve("researcher")["model"])
                publishing = asyncio.create_task(self.finish_publication(a))
                await asyncio.wait_for(decision_seen.wait(),3)
                # The live handler may either finish or wait for the save to release its boundary.
                try:
                    await asyncio.wait_for(reply_finished.wait(),.15)
                except TimeoutError:
                    pass
            finally:
                allow_save.set()
                await asyncio.wait_for(saving,3)
                if publishing is not None:
                    await asyncio.wait_for(publishing,4)
        self.assertIn(b.config.common_version,(old,common))
        self.assert_local(b,b.config.common_version,"approved",prompt)
        for node in (a,b,c):
            self.assertTrue(await node.network.probe(),node.network.status())
        self.assert_local(b,common,"approved",prompt)
        receipt = a.store.operation_receipt(job["operation_id"])
        self.assertEqual("committed",receipt["status"],receipt)
        self.assertEqual(receipt,b.store.operation_receipt(job["operation_id"]))
        self.assertEqual(receipt,c.store.operation_receipt(job["operation_id"]))
