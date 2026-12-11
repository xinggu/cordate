import asyncio
import importlib.util
import unittest
from unittest.mock import patch

from cordate.errors import ResearchError
from cordate.network import IrohTransport, SigningKey


@unittest.skipIf(importlib.util.find_spec("iroh") is None,"optional iroh binding is not installed")
class TransportLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        profile = {"relay_profile":"disabled","address_lookup":"disabled","bind_addr":"127.0.0.1:0"}
        self.server=IrohTransport(SigningKey().secret,profile,timeout=1)
        self.client=IrohTransport(SigningKey().secret,profile,timeout=1)
        self.addAsyncCleanup(self.server.close)
        self.addAsyncCleanup(self.client.close)
        async def unused(*args):
            return {}
        await self.client.start(unused)

    async def test_replica_build_can_run_past_the_connection_deadline_after_connecting(self):
        handled = []
        entered, release = asyncio.Event(), asyncio.Event()
        async def build(peer,payload):
            handled.append(payload)
            if payload.get("wait"):
                entered.set()
                await release.wait()
            return {"built":True}
        await self.server.start(build)
        contact = self.server.contact()
        await self.client.request(contact,{"body":{"method":"status"}})
        self.client.timeout = .12
        address = self.client.endpoint
        connect = type(address).connect
        async def delayed(endpoint,*args,**kwargs):
            if endpoint is address:
                await asyncio.sleep(.35)
            return await connect(endpoint,*args,**kwargs)
        request = {"body":{"method":"checkpoint_replica"}}
        with patch.object(type(address),"connect",delayed):
            with self.assertRaises(ResearchError) as failure:
                await self.client.request(contact,request,timeout=2)
            self.assertEqual("peer_unreachable",failure.exception.code)
            self.assertEqual([{"body":{"method":"status"}}],handled)
            # Mandatory requests keep the caller's original dial budget.
            self.assertEqual({"built":True},await self.client.request(contact,{"body":{"method":"join"}},timeout=2))
        job = asyncio.create_task(self.client.request(contact,{**request,"wait":True},timeout=2))
        try:
            await asyncio.wait_for(entered.wait(),1)
            await asyncio.sleep(.2)
            self.assertFalse(job.done())
        finally:
            release.set()
            self.assertEqual({"built":True},await job)
        self.assertFalse(self.client._requests)

    async def test_recover_content_has_a_long_reply_budget_after_a_normal_dial(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def recover(peer,payload):
            if payload["body"]["method"] == "recover_content":
                entered.set()
                await release.wait()
            return {"available":True}
        await self.server.start(recover)
        contact = self.server.contact()
        await self.client.request(contact,{"body":{"method":"status"}})
        self.client.timeout = self.server.timeout = .12
        request = {"body":{"method":"recover_content"}}
        address = self.client.endpoint
        connect = type(address).connect
        async def slow_dial(endpoint,*args,**kwargs):
            if endpoint is address:
                await asyncio.sleep(.35)
            return await connect(endpoint,*args,**kwargs)
        with patch.object(type(address),"connect",slow_dial):
            with self.assertRaises(ResearchError) as failed:
                await self.client.request(contact,request,timeout=3)
            self.assertEqual("peer_unreachable",failed.exception.code)
        self.assertFalse(entered.is_set())
        work = asyncio.create_task(self.client.request(contact,request,timeout=3))
        try:
            await asyncio.wait_for(entered.wait(),1)
            await asyncio.sleep(.35)
            self.assertFalse(work.done())
        finally:
            release.set()
            self.assertEqual({"available":True},await work)

    async def test_peer_disconnect_cancels_work_and_drains_its_cleanup(self):
        entered=asyncio.Event()
        cleaning=asyncio.Event()
        finish=asyncio.Event()
        async def handler(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await finish.wait()
        await self.server.start(handler)
        request=asyncio.create_task(self.client.request(self.server.contact(),{"body":{"method":"stage_config"}}))
        await asyncio.wait_for(entered.wait(),2)
        request.cancel()
        await asyncio.gather(request,return_exceptions=True)
        try:
            await asyncio.wait_for(cleaning.wait(),2)
            self.assertTrue(self.server._tasks)
        finally:
            finish.set()
        await asyncio.wait_for(asyncio.gather(*list(self.server._tasks)),2)
        await asyncio.sleep(0)
        self.assertFalse(self.server._tasks)
        self.assertFalse(self.client._requests)

    async def test_disconnect_then_shutdown_does_not_interrupt_cleanup_twice(self):
        entered,cleaning,finish = asyncio.Event(),asyncio.Event(),asyncio.Event()
        interruptions=[]
        async def handler(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                try:
                    await finish.wait()
                except asyncio.CancelledError:
                    interruptions.append(True)
                    raise
        await self.server.start(handler)
        request=asyncio.create_task(self.client.request(self.server.contact(),{"body":{"method":"stage_config"}}))
        await asyncio.wait_for(entered.wait(),2)
        request.cancel()
        await asyncio.gather(request,return_exceptions=True)
        await asyncio.wait_for(cleaning.wait(),2)
        closing=asyncio.create_task(self.server.close())
        try:
            await asyncio.sleep(.02)
            self.assertFalse(closing.done())
            self.assertFalse(interruptions)
        finally:
            finish.set()
            await asyncio.wait_for(closing,2)
        self.assertFalse(self.server._tasks)

    async def test_cancelled_checkpoint_import_is_drained_before_its_database_closes(self):
        import threading
        from unittest.mock import patch
        import test_network as fixtures
        from cordate.state import SQLiteStore
        f=fixtures.NetworkTests()
        await f.asyncSetUp()
        self.addAsyncCleanup(f.asyncTearDown)
        a=await f.add("a",real=True)
        b=await f.add("b",a,real=True)
        manifest=await a._checkpoint_manifest()
        b._joining=True
        b._source_contact={"node_id":"a","contact":a.transport.contact()}
        entered=asyncio.Event()
        release=threading.Event()
        loop=asyncio.get_running_loop()
        rolled_back=[]
        original=SQLiteStore.import_checkpoint
        def held(store,*args,**kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(4):
                raise TimeoutError("import was not released")
            try:
                original(store,*args,**kwargs)
            except InterruptedError:
                rolled_back.append((kwargs["stopped"].is_set(),store.db.in_transaction,store.get_shared("protocol_head")))
                raise
        before=b._head_summary()
        with patch.object(SQLiteStore,"import_checkpoint",new=held):
            request=asyncio.create_task(a.rpc("b","install_checkpoint",{"manifest":manifest}))
            await asyncio.wait_for(entered.wait(),3)
            request.cancel()
            await asyncio.gather(request,return_exceptions=True)
            closing=asyncio.create_task(b.close())
            try:
                await asyncio.sleep(.03)
                self.assertFalse(closing.done())
            finally:
                release.set()
                await asyncio.wait_for(closing,3)
        self.assertEqual([(True,False,None)],rolled_back)
        self.assertEqual(before,b._head_summary())
        self.assertFalse(list(b.store.content_dir.glob("checkpoint-import-*")))

    async def test_queue_deadline_does_not_acquire_a_later_connection(self):
        async def handler(*args):
            self.fail("An expired queued request reached the server")
        await self.server.start(handler)
        for _ in range(32):
            await self.client._semaphore.acquire()
        try:
            with self.assertRaises(ResearchError) as caught:
                await asyncio.wait_for(self.client.request(self.server.contact(),{},timeout=.02),.4)
            self.assertEqual("peer_unreachable",caught.exception.code)
        finally:
            for _ in range(32):
                self.client._semaphore.release()
        self.assertFalse(self.client._requests)

    async def test_lease_heartbeat_uses_its_reserved_egress_when_ordinary_queue_is_full(self):
        calls = []

        async def heartbeat(peer, payload):
            calls.append(payload)
            return {"confirmed": payload["body"]["method"]}

        await self.server.start(heartbeat)
        for _ in range(32):
            await self.client._semaphore.acquire()
        contact = self.server.contact()
        payload = {"body": {"method": "status"}}
        try:
            ordinary = asyncio.create_task(self.client.request(contact, payload, timeout=2))
            try:
                result = await asyncio.wait_for(self.client.request_lease_heartbeat(contact, payload, timeout=1), 2)
                self.assertEqual({"confirmed": "status"}, result)
                self.assertFalse(ordinary.done())
                self.assertEqual([payload], calls)
            finally:
                ordinary.cancel()
                await asyncio.gather(ordinary, return_exceptions=True)
        finally:
            for _ in range(32):
                self.client._semaphore.release()
        self.assertFalse(self.client._requests)

    async def test_accept_loop_interruption_is_visible_and_endpoint_restarts(self):
        async def echo(peer,payload):
            return payload
        await self.server.start(echo)
        self.server._accept_task.cancel()
        await asyncio.gather(self.server._accept_task,return_exceptions=True)
        self.assertTrue(self.server.closed)
        await self.server.start(echo)
        self.assertFalse(self.server.closed)
        self.assertEqual({"again":True},await self.client.request(self.server.contact(),{"again":True}))

    async def test_close_cancels_queued_and_running_calls_then_allows_restart(self):
        entered=asyncio.Event()
        async def handler(*args):
            entered.set()
            await asyncio.Event().wait()
        await self.server.start(handler)
        first=asyncio.create_task(self.client.request(self.server.contact(),{},timeout=60))
        await asyncio.wait_for(entered.wait(),2)
        for _ in range(31):
            await self.client._semaphore.acquire()
        second=asyncio.create_task(self.client.request(self.server.contact(),{},timeout=60))
        await asyncio.sleep(0)
        await self.client.close()
        self.assertTrue(first.cancelled())
        self.assertTrue(second.cancelled())
        for _ in range(31):
            self.client._semaphore.release()
        self.assertFalse(self.client._requests)
        async def echo(peer,payload):
            return payload
        await self.server.start(echo)
        await self.client.start(echo)
        self.assertFalse(self.client.closed)
        self.assertEqual({"hello":"again"},await self.client.request(self.server.contact(),{"hello":"again"}))
