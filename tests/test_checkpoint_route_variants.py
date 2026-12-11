"""Serve both signed checkpoint formats at one boundary while member addresses move."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
import importlib.util
import json
import sqlite3
import unittest
from unittest.mock import patch

import yaml
import test_attachment_config_races as assembled
import test_node_network as fixtures
from test_publication_stage_io import WorkGate
from cordate.errors import ResearchError
from cordate.network.security import verify
from cordate.scaffold import initialize_project, join_project, write_private_json
from cordate.util import digest


class CheckpointRouteVariantTests(unittest.IsolatedAsyncioTestCase):
    nodes = assembled.AttachmentConfigRaceTests.nodes

    @contextmanager
    def reader(self, client, authority):
        # The older reader supports receipt IDs, but does not advertise separate route pages.
        legacy = ContextVar("inline_checkpoint_request",default=False)
        sign = client.network._request_envelope
        def request_envelope(method,payload):
            if method=="checkpoint_manifest" and legacy.get():
                payload = dict(payload)
                payload.pop("checkpoint_route_pages",None)
            return sign(method,payload)
        async def manifest(*, inline):
            token = legacy.set(inline)
            try:
                response = await client.network.rpc(authority.config.node_id,"checkpoint_manifest",{})
            finally:
                legacy.reset(token)
            contents = verify(response,authority.network.key.public)
            self.assertEqual(authority.network._head_summary(),contents["head"])
            self.assertEqual(not inline,contents.get("route_pages",False))
            return contents
        with patch.object(client.network,"_request_envelope",request_envelope):
            yield manifest

    async def download(self, client, manifest):
        raw = await client.network._download("a","checkpoint_chunk",manifest)
        self.assertEqual(manifest["size"],len(raw))
        self.assertEqual(manifest["sha256"],digest(raw))
        return raw

    @staticmethod
    def routes(raw):
        return {row["id"]:row["contact"] for row in map(json.loads,raw.splitlines()) if row.get("table")=="network_route"}

    async def note(self, a, key):
        result = await a.state.call("append",{"material":"notes","entry":{"domain":{"body":key}}},a.operator(),key)
        self.assertEqual("committed",result["status"])
        return result

    async def publish(self, a, limit):
        doc = a.config.source_document("agents.yaml")
        doc["project"].setdefault("limits",{})["token_limit"] = limit
        return await a.publish_config({"agents.yaml":yaml.safe_dump(doc,allow_unicode=True)},a.config.version)

    @staticmethod
    def loopback(f, cfg):
        doc = cfg.source_document("agents.yaml")
        doc["deployment"]["network"]["iroh"] = {
            "bind_addr":"127.0.0.1:0","address_lookup":"disabled","relay_profile":"disabled"}
        f.write_project(cfg.root,doc)

    @asynccontextmanager
    async def iroh_nodes(self):
        f = fixtures.NodeNetworkTests()
        await f.asyncSetUp()
        try:
            cfg = initialize_project(f.root/"a",template="blank",node_id="a",model="test",lan=True)
            self.loopback(f,cfg)
            a = await f.start_node(cfg.root)
            members = [a]
            for name in ("b","c"):
                invitation = write_private_json(f.root/(name+".json"),a.network.join_info(node_id=name,include_publication=True))
                cfg = join_project(invitation,f.root/name,node_id=name,execution_source="host",model="test",lan=True)
                self.loopback(f,cfg)
                members.append(await f.start_node(cfg.root))
            await f.wait_ready(*members)
            yield f,*members
        finally:
            await f.asyncTearDown()

    async def move_endpoint(self, f, a, b):
        original = b.network.transport.contact()
        admission = a.network.membership_snapshot().view["members"]["b"]["contact"]
        root = b.root
        for _ in range(3):
            await b.close()
            b = await f.start_node(root)
            changed = b.network.transport.contact()
            if changed["addresses"] not in (original["addresses"],admission["addresses"]):
                break
        self.assertNotEqual(original["addresses"],changed["addresses"])
        self.assertNotEqual(admission["addresses"],changed["addresses"])
        self.assertEqual(original["public_key"],changed["public_key"])
        self.assertTrue(any("127.0.0.1:" in address for address in changed["addresses"]))
        status = await b.network.rpc("a","status",{"probe":True,"challenge":"new-port"})
        self.assertEqual("new-port",status["challenge"])
        self.assertEqual(changed,a.store.get_local("network_contacts","b"))
        return b,changed

    @unittest.skipUnless(importlib.util.find_spec("iroh"),"Requires the actual loopback Iroh transport")
    async def test_signed_port_change_replaces_only_the_inline_file_and_old_files_remain_readable(self):
        async with self.iroh_nodes() as (f,a,b,c):
            note = await self.note(a,"fixed-boundary")
            head = a.network._head_summary()
            b,first_port = await self.move_endpoint(f,a,b)
            self.assertEqual(head,a.network._head_summary())
            with self.reader(c,a) as manifest:
                modern = await manifest(inline=False)
                inline = await manifest(inline=True)
                self.assertNotEqual(modern["sha256"],inline["sha256"])
                canonical = await self.download(c,modern)
                first = await self.download(c,inline)
                self.assertEqual({},self.routes(canonical))
                self.assertEqual(first_port,self.routes(first)["b"])
                path = a.store.content_dir/("checkpoint-"+modern["sha256"])
                original = path.stat()
                b,second_port = await self.move_endpoint(f,a,b)
                self.assertEqual(head,a.network._head_summary())
                current = await manifest(inline=False)
                updated = await manifest(inline=True)
                self.assertEqual(modern,current)
                self.assertNotEqual(inline["sha256"],updated["sha256"])
                self.assertEqual(second_port,self.routes(await self.download(c,updated))["b"])
                self.assertEqual(first,await self.download(c,inline))
                self.assertEqual(canonical,await self.download(c,current))
                stat = path.stat()
                self.assertEqual((original.st_dev,original.st_ino,original.st_mtime_ns),
                                 (stat.st_dev,stat.st_ino,stat.st_mtime_ns))
                route_page = await c.network.rpc("a","checkpoint_routes",{
                    "sha256":modern["sha256"],"view_digest":modern["view_digest"],"after":""})
                self.assertEqual(second_port,route_page["routes"]["b"])
            for node in (a,b,c):
                self.assertEqual(note,node.store.operation_receipt("fixed-boundary"))
                self.assertEqual(head,node.network._head_summary())

    async def test_concurrent_formats_export_shared_state_once_and_share_bytes_when_no_routes_differ(self):
        async with self.nodes(relay=True) as (a,b,c):
            for changed in (False,True):
                with self.subTest(routes_differ=changed):
                    if changed:
                        route = {**b.network.transport.contact(),"addresses":["127.0.0.1:41002"]}
                        with patch.object(b.network.transport,"contact",return_value=route):
                            await b.network.rpc("a","status",{"summary_only":True})
                    await self.note(a,"with-new-routes" if changed else "all-routes-original")
                    with self.reader(c,a) as manifest, patch.object(a.store,"export_checkpoint",wraps=a.store.export_checkpoint) as exports:
                        flags = [True,False,False,True,False,True]
                        results = await asyncio.gather(*(manifest(inline=legacy) for legacy in flags))
                        self.assertEqual(1,exports.call_count)
                    old,modern = results[:2]
                    self.assertTrue(all(result==(old if flag else modern) for flag,result in zip(flags,results)))
                    old_bytes, modern_bytes = await self.download(c,old),await self.download(c,modern)
                    self.assertEqual({},self.routes(modern_bytes))
                    if changed:
                        self.assertEqual(route,self.routes(old_bytes)["b"])
                        self.assertNotEqual(modern["sha256"],old["sha256"])
                        state_lines = (line for line in old_bytes.splitlines(keepends=True)
                                       if json.loads(line).get("table")!="network_route")
                        self.assertEqual(modern_bytes,b"".join(state_lines))
                    else:
                        self.assertEqual({},self.routes(old_bytes))
                        self.assertEqual(modern["sha256"],old["sha256"])
                        self.assertEqual(modern_bytes,old_bytes)

    async def test_available_paged_manifest_returns_while_inline_route_rows_are_being_written(self):
        async with self.nodes(relay=True) as (a,b,c):
            route = {**b.network.transport.contact(),"addresses":["127.0.0.1:41319"]}
            with patch.object(b.network.transport,"contact",return_value=route):
                await b.network.rpc("a","status",{"summary_only":True})
            await self.note(a,"concurrent-readers")
            gate = WorkGate()
            # Previous cores assembled the inline rows in the full exporter.
            build = "export_checkpoint_routes" if hasattr(a.store,"export_checkpoint_routes") else "export_checkpoint"
            operation = getattr(a.store,build)
            def slow_route_export(*args,**kwargs):
                if build=="export_checkpoint_routes":
                    source,_,base,layout = args[:4]
                    self.assertEqual(current["head"],base["head"])
                    with source.open("rb") as verified_base:
                        verified_base.seek(layout["members"])
                        self.assertEqual("network_view",json.loads(verified_base.readline())["table"])
                        verified_base.seek(layout["routes"])
                        self.assertEqual("operations",json.loads(verified_base.readline())["table"])
                    gate.hold()
                elif kwargs.get("include_routes"):
                    gate.hold()
                return operation(*args,**kwargs)
            with self.reader(c,a) as manifest:
                current = await manifest(inline=False)
                with patch.object(a.store,build,slow_route_export):
                    slower = asyncio.create_task(manifest(inline=True))
                    try:
                        await gate.wait(self)
                        self.assertEqual(current,await asyncio.wait_for(manifest(inline=False),2))
                        self.assertFalse(slower.done())
                    finally:
                        gate.release.set()
                        legacy = await asyncio.wait_for(slower,4)
                self.assertEqual(route,self.routes(await self.download(c,legacy))["b"])

    async def test_no_route_delta_reuses_the_existing_canonical_file_in_place(self):
        async with self.nodes(relay=True) as (a,_,c):
            await self.note(a,"no-route-delta")
            with self.reader(c,a) as manifest:
                current = await manifest(inline=False)
                path = a.store.content_dir/("checkpoint-"+current["sha256"])
                initial = path.stat()
                legacy = await manifest(inline=True)
                self.assertEqual(current["sha256"],legacy["sha256"])
                self.assertEqual(current["size"],legacy["size"])
                final = path.stat()
                self.assertEqual((initial.st_dev,initial.st_ino,initial.st_mtime_ns),
                                 (final.st_dev,final.st_ino,final.st_mtime_ns))
                self.assertEqual({},self.routes(await self.download(c,legacy)))

    async def test_a_later_inline_request_observes_a_move_during_an_earlier_route_build(self):
        async with self.nodes(relay=True) as (a,b,c):
            route = b.network.transport.contact()
            first = {**route,"addresses":["127.0.0.1:41501"]}
            second = {**route,"addresses":["127.0.0.1:41502"]}
            with patch.object(b.network.transport,"contact",return_value=first):
                await b.network.rpc("a","status",{"summary_only":True})
            await self.note(a,"concurrent-move")
            gate, later_arrived = WorkGate(), asyncio.Event()
            build = "export_checkpoint_routes" if hasattr(a.store,"export_checkpoint_routes") else "export_checkpoint"
            create, receive = getattr(a.store,build), a.network._dispatch
            def after_copy(*args,**kwargs):
                result = create(*args,**kwargs)
                if (build=="export_checkpoint_routes" or kwargs.get("include_routes")) and not gate.threads:
                    output = args[1] if build=="export_checkpoint_routes" else args[0]
                    self.assertEqual(first,self.routes(output.read_bytes())["b"])
                    gate.hold()
                return result
            async def dispatch(sender,public,method,payload):
                if method=="checkpoint_manifest" and gate.entered.is_set() and not payload.get("checkpoint_route_pages"):
                    later_arrived.set()
                return await receive(sender,public,method,payload)
            with self.reader(c,a) as manifest:
                current = await manifest(inline=False)
                with patch.object(a.store,build,after_copy),patch.object(a.network,"_dispatch",dispatch):
                    pending = [asyncio.create_task(manifest(inline=True))]
                    try:
                        await gate.wait(self)
                        with patch.object(b.network.transport,"contact",return_value=second):
                            await b.network.rpc("a","status",{"summary_only":True})
                        self.assertEqual(second,a.store.get_local("network_contacts","b"))
                        pending.append(asyncio.create_task(manifest(inline=True)))
                        await asyncio.wait_for(later_arrived.wait(),2)
                        self.assertEqual(current,await asyncio.wait_for(manifest(inline=False),2))
                    finally:
                        gate.release.set()
                        ready = await asyncio.wait_for(asyncio.gather(*pending),4)
                earlier, newer = ready
                self.assertEqual(current["head"],newer["head"])
                self.assertIn(self.routes(await self.download(c,earlier))["b"],(first,second))
                self.assertEqual(second,self.routes(await self.download(c,newer))["b"])
                self.assertEqual(newer,await manifest(inline=True))

    async def test_readers_wait_for_running_activation_before_exporting_the_newly_confirmed_head_once(self):
        async with self.nodes(relay=True) as (a,b,c):
            before = a.state.common_version
            held, release, both_arrived, repeated = (asyncio.Event() for _ in range(4))
            loop = asyncio.get_running_loop()
            install, dispatch, export = a.network._install_confirmed_files,a.network._dispatch,a.store.export_checkpoint
            formats, exports = set(), []
            async def before_disk(metadata,*args,**kwargs):
                self.assertEqual(a.store.get_shared("config_publication"),metadata)
                held.set()
                await release.wait()
                return await install(metadata,*args,**kwargs)
            async def record_reader(sender,public,method,payload):
                if sender=="c" and method=="checkpoint_manifest" and held.is_set():
                    formats.add(payload.get("checkpoint_route_pages") is True)
                    if len(formats)==2:
                        both_arrived.set()
                return await dispatch(sender,public,method,payload)
            def cap_export(*args,**kwargs):
                past_gate = release.is_set()
                if not past_gate and exports.count(False)>=2:
                    # Keep the faulty implementation from exporting the same real SQLite data indefinitely.
                    raise ResearchError("test_export_limit","Repeated state export before adoption")
                exports.append(past_gate)
                result = export(*args,**kwargs)
                if not past_gate and exports.count(False)>=2:
                    loop.call_soon_threadsafe(repeated.set)
                return result
            with self.reader(c,a) as manifest, patch.object(a.network,"_install_confirmed_files",before_disk), \
                 patch.object(a.network,"_dispatch",record_reader),patch.object(a.store,"export_checkpoint",cap_export):
                publishing = asyncio.create_task(self.publish(a,9321))
                requests = []
                try:
                    await asyncio.wait_for(held.wait(),4)
                    common = a.store.get_shared("config_publication")["common_version"]
                    target = a.network._head_summary()
                    operation = a.store.get_local("publication_jobs",common)["operation_id"]
                    self.assertEqual("committed",a.store.operation_receipt(operation)["status"])
                    self.assertNotEqual(before,common)
                    self.assertEqual(before,a.state.common_version)
                    requests = [asyncio.create_task(manifest(inline=flag)) for flag in (False,True)]
                    await asyncio.wait_for(both_arrived.wait(),2)
                    try:
                        await asyncio.wait_for(repeated.wait(),.20)
                    except TimeoutError:
                        pass
                    self.assertEqual([],exports,"Wait for the confirmed version to be installed before exporting its state")
                    self.assertTrue(all(not request.done() for request in requests))
                finally:
                    release.set()
                    results = await asyncio.wait_for(asyncio.gather(*requests,return_exceptions=True),5)
                    receipt = await asyncio.wait_for(publishing,6)
            self.assertEqual("committed",receipt["status"],receipt)
            self.assertEqual([True],exports)
            for body in results:
                self.assertIsInstance(body,dict,body)
                self.assertEqual(common,body["common_version"])
                self.assertEqual(target,body["head"])
            self.assertEqual(results[0]["sha256"],results[1]["sha256"])
            self.assertEqual(await self.download(c,results[0]),await self.download(c,results[1]))

    async def test_missing_or_failed_activation_returns_a_sync_error_without_exporting(self):
        for phase in ("not-started","failed","fails-while-waiting"):
            with self.subTest(phase=phase):
                async with self.nodes(relay=True) as (a,b,c):
                    old = a.state.common_version
                    observed, recover = asyncio.Event(),asyncio.Event()
                    fail_now, readers_seen = asyncio.Event(),asyncio.Event()
                    formats = set()
                    arrivals_count = 0
                    stage = "_activate_publication" if phase=="not-started" else "_install_confirmed_files"
                    original = getattr(a.network,stage)
                    async def stopped(*args,**kwargs):
                        selected = a.store.get_shared("config_publication")
                        if selected and selected["common_version"]!=old and not recover.is_set():
                            observed.set()
                            if phase=="fails-while-waiting":
                                await fail_now.wait()
                            if phase!="not-started":
                                raise ResearchError("publication_changed","Controlled installation failure")
                            await recover.wait()
                        return await original(*args,**kwargs)
                    exports = []
                    actual_export = a.store.export_checkpoint
                    def cap_export(*args,**kwargs):
                        exports.append(True)
                        if len(exports)>2:
                            raise ResearchError("test_export_limit","Repeated export without a running activation")
                        return actual_export(*args,**kwargs)
                    with patch.object(a.network,stage,stopped):
                        publishing = asyncio.create_task(self.publish(a,9322))
                        try:
                            await asyncio.wait_for(observed.wait(),4)
                            if phase=="failed":
                                async with asyncio.timeout(2):
                                    while a.network._activation_task is not None and not a.network._activation_task.done():
                                        await asyncio.sleep(0)
                            new = a.store.get_shared("config_publication")["common_version"]
                            self.assertNotEqual(old,new)
                            self.assertEqual(old,a.state.common_version)
                            running = a.network._activation_task is not None and not a.network._activation_task.done()
                            self.assertEqual(phase=="fails-while-waiting",running)
                            dispatch = a.network._dispatch
                            async def arrivals(sender,public,method,payload):
                                nonlocal arrivals_count
                                if sender=="c" and method=="checkpoint_manifest":
                                    arrivals_count += 1
                                    formats.add(payload.get("checkpoint_route_pages") is True)
                                    if len(formats)==2 and arrivals_count==3:
                                        readers_seen.set()
                                return await dispatch(sender,public,method,payload)
                            with self.reader(c,a) as manifest, patch.object(a.store,"export_checkpoint",cap_export), \
                                 patch.object(a.network,"_dispatch",arrivals):
                                readers = [asyncio.create_task(manifest(inline=flag)) for flag in (False,True)]
                                if running:
                                    readers.append(asyncio.create_task(manifest(inline=True)))
                                try:
                                    if running:
                                        await asyncio.wait_for(readers_seen.wait(),2)
                                        self.assertTrue(all(not reader.done() for reader in readers))
                                        readers[2].cancel()
                                        with self.assertRaises(asyncio.CancelledError):
                                            await readers[2]
                                        self.assertFalse(a.network._activation_task.done())
                                        self.assertFalse(any(reader.done() for reader in readers[:2]))
                                finally:
                                    fail_now.set()
                                    results = await asyncio.wait_for(asyncio.gather(*readers,return_exceptions=True),3)
                            self.assertEqual([],exports,"Neither checkpoint format can use the unadopted head")
                            if running:
                                self.assertIsInstance(results[2],asyncio.CancelledError)
                            for result in results[:2]:
                                self.assertIsInstance(result,ResearchError,result)
                                self.assertEqual("synchronization_required",result.code)
                        finally:
                            fail_now.set()
                            recover.set()
                            await asyncio.wait_for(asyncio.gather(publishing,return_exceptions=True),5)
                    await a.network._activate_publication()
                    self.assertEqual(new,a.state.common_version)
                    with self.reader(c,a) as manifest:
                        for inline in (False,True):
                            self.assertEqual(new,(await manifest(inline=inline))["common_version"])

    async def test_close_after_every_reader_cancels_drains_the_actual_inline_file_worker(self):
        async with self.nodes(relay=True) as (a,b,c):
            route = {**b.network.transport.contact(),"addresses":["127.0.0.1:41521"]}
            with patch.object(b.network.transport,"contact",return_value=route):
                await b.network.rpc("a","status",{"summary_only":True})
            await self.note(a,"drain-inline-worker")
            gate, delivered, staged = WorkGate(), asyncio.Event(), []
            build = "export_checkpoint_routes" if hasattr(a.store,"export_checkpoint_routes") else "export_checkpoint"
            export, dispatch = getattr(a.store,build), a.network._dispatch
            requests_received = []
            def after_disk_write(*args,**kwargs):
                result = export(*args,**kwargs)
                if build=="export_checkpoint_routes" or kwargs.get("include_routes"):
                    path = args[1] if build=="export_checkpoint_routes" else args[0]
                    with path.open("rb") as opened:
                        self.assertEqual(route,self.routes(opened.read())["b"])
                        staged.append(path)
                        gate.hold()
                return result
            async def observe(sender,public,method,payload):
                if sender=="c" and method=="checkpoint_manifest" and not payload.get("checkpoint_route_pages"):
                    requests_received.append(method)
                    if len(requests_received)==3:
                        delivered.set()
                return await dispatch(sender,public,method,payload)
            with self.reader(c,a) as manifest:
                await manifest(inline=False)
                with patch.object(a.store,build,after_disk_write),patch.object(a.network,"_dispatch",observe):
                    readers = [asyncio.create_task(manifest(inline=True))]
                    closing = None
                    try:
                        await gate.wait(self)
                        readers.extend(asyncio.create_task(manifest(inline=True)) for _ in range(2))
                        await asyncio.wait_for(delivered.wait(),2)
                        for reader in readers:
                            reader.cancel()
                        cancelled = await asyncio.wait_for(asyncio.gather(*readers,return_exceptions=True),2)
                        self.assertTrue(all(isinstance(result,asyncio.CancelledError) for result in cancelled))
                        self.assertEqual(1,len(staged))
                        self.assertTrue(staged[0].exists())
                        closing = asyncio.create_task(a.close())
                        async with asyncio.timeout(3):
                            while not a.network._closed:
                                await asyncio.sleep(.005)
                        self.assertFalse(closing.done())
                        self.assertIsNotNone(a.network._lock_fd)
                        self.assertIsNotNone(a._storage_lock)
                        self.assertIsNotNone(a._lock)
                        self.assertEqual(1,a.store.db.execute("SELECT 1").fetchone()[0])
                        self.assertTrue(staged[0].is_file())
                    finally:
                        gate.release.set()
                        await asyncio.wait_for(asyncio.gather(*readers,return_exceptions=True),4)
                        if closing is not None:
                            await asyncio.wait_for(closing,4)
            self.assertIsNone(a.network._lock_fd)
            self.assertIsNone(a._storage_lock)
            self.assertIsNone(a._lock)
            with self.assertRaises(sqlite3.ProgrammingError):
                a.store.db.execute("SELECT 1")
            self.assertFalse(staged[0].exists())
            self.assertFalse(list(a.store.content_dir.glob("checkpoint-stage_*")))
