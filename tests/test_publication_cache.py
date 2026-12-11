import asyncio
import hashlib
import os
import shutil
from threading import Barrier
import unittest
from unittest.mock import patch

import test_network as fixtures
from cordate.config.sources import atomic_write
from cordate.errors import ResearchError
from cordate.network import join_token, SigningKey
from cordate.network.publication import PublicationCache
from cordate.network.security import create_publication, unb64
from cordate.state import SQLiteStore
from cordate.util import canonical_json, digest, file_stamp


class PublicationCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.NetworkTests()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        self.a = await self.fixture.add("a")

    async def test_restart_removes_only_an_unregistered_outgoing_install(self):
        a = self.a
        cache = a._publications
        bundle,_ = create_publication({"assets/notes.txt":b"study"},a.project_id,a.state.common_version,a.key)
        ref = cache.prepare_outgoing(bundle)
        scratch = a.store.content_dir/".outgoing-publication"
        target = a.store.content_dir/("publication-"+ref["sha256"])
        cache.begin_outgoing_install(ref)
        scratch.replace(target)  # Process stopped after rename and before the job transaction committed.
        self.assertFalse(a.store.get_local("publications",ref["sha256"]))
        with patch.object(cache,"transfer",side_effect=AssertionError("must not reconstruct another package")):
            await asyncio.to_thread(a._startup_housekeeping)
        self.assertFalse(target.exists())
        self.assertIsNone(a.store.get_local("publication_cache","installing"))
        self.assertEqual(ref,cache.prepare_outgoing(bundle))
        cache.begin_outgoing_install(ref)
        with a.store.transaction():
            cache.install_outgoing(ref,bundle["body"]["sha256"])
        scratch.write_bytes(b"unfinished next build")
        await asyncio.to_thread(a._startup_housekeeping)
        self.assertFalse(scratch.exists())
        self.assertEqual(ref["sha256"],digest(target.read_bytes()))
        self.assertEqual(bundle["body"]["sha256"],a.store.get_local("publications",ref["sha256"])["source"])

    async def test_transfer_reuses_bytes_and_recovers_lost_or_corrupted_file(self):
        a = self.a
        bundle,_ = create_publication({"assets/blob":os.urandom(1024**2)},a.project_id,a.state.common_version,a.key)
        a.store.put_local("publication","current",bundle)
        ref = a._publication_transfer()
        path = a.store.content_dir / ("publication-"+ref["sha256"])
        a.store.delete_local("publications",ref["sha256"])
        self.assertEqual(ref,a._publication_transfer())
        self.assertIsNotNone(a.store.get_local("publications",ref["sha256"]))
        stamp = path.stat().st_mtime_ns
        with patch("cordate.network.publication.atomic_write",side_effect=AssertionError("rewrote stable package")):
            for _ in range(5):
                self.assertEqual(ref,a._publication_transfer())
                a._read_chunk("publications",{**ref,"offset":31,"size":200})
        self.assertEqual(stamp,path.stat().st_mtime_ns)
        path.unlink()
        self.assertEqual(ref,a._publication_transfer())
        with path.open("r+b") as f:
            f.seek(100)
            f.write(b"CORRUPTED")
        result = a._read_chunk("publications",{**ref,"size":200})
        self.assertEqual(canonical_json(bundle).encode()[:200],unb64(result["data"]))
        self.assertEqual(ref["sha256"],digest(path.read_bytes()))
        cold = PublicationCache(a.store)
        with patch("cordate.network.publication.atomic_write",side_effect=AssertionError("rewrote intact file on restart")):
            self.assertEqual(ref,cold.transfer())

    async def test_revision_observes_savepoints_and_external_connection(self):
        a = self.a
        first = a._publication_transfer()
        second = SQLiteStore(a.store.path)
        self.addCleanup(second.close)
        original = a._publications.current()
        newer,_ = create_publication({"assets/changed":b"changed"},a.project_id,a.state.common_version,a.key)
        with self.assertRaises(RuntimeError):
            with a.store.transaction():
                a.store.put_local("publication","current",newer)
                other = a._publication_transfer()
                self.assertNotEqual(first,other)
                raise RuntimeError("rollback")
        self.assertFalse((a.store.content_dir / ("publication-" + other["sha256"])).exists())
        self.assertEqual(first,a._publication_transfer())
        self.assertEqual(original,a._publications.current())
        second.put_local("publication","current",newer)
        self.assertEqual(other,a._publication_transfer())
        second.delete_local("publication","current")
        with self.assertRaises(ResearchError):
            a._publication_transfer()

    async def test_concurrent_cache_writes_share_one_digest_target(self):
        a = self.a
        bundle, _ = create_publication({"assets/shared.txt":b"same bytes"}, a.project_id, a.state.common_version, a.key)
        ready = Barrier(2)

        def write():
            ready.wait(timeout=3)
            return a._publications.write(bundle)

        with patch("cordate.network.publication.atomic_write", wraps=atomic_write) as installed:
            first, second = await asyncio.gather(asyncio.to_thread(write), asyncio.to_thread(write))
        self.assertEqual(first, second)
        self.assertEqual(1, installed.call_count)
        self.assertEqual(first["sha256"], digest(a._publications.read_path(first["sha256"]).read_bytes()))
        self.assertFalse(list(a.store.content_dir.glob(".publication-installing-*")))

    async def test_access_sampling_does_not_trust_changed_publication_bytes(self):
        a = self.a
        for replace_file in (False, True):
            with self.subTest(replace_file=replace_file):
                bundle, _ = create_publication({"assets/example":str(replace_file).encode()},
                                               a.project_id, a.state.common_version, a.key)
                a.store.put_local("publication", "current", bundle)
                ref = a._publication_transfer()
                path = a.store.content_dir / ("publication-" + ref["sha256"])
                sampled_at = path.stat().st_mtime + 600
                changed = False
                touch, put = os.utime, a.store.put_local

                def change():
                    nonlocal changed
                    if changed:
                        return
                    changed = True
                    target = path.with_name("replacement") if replace_file else path
                    target.write_bytes(bytes(ref["size"]))
                    if replace_file:
                        target.replace(path)

                def touch_file(target, *args, **kwargs):
                    change()
                    return touch(target, *args, **kwargs)

                def save_sample(namespace, key, value):
                    if namespace == "publications" and key == ref["sha256"] and "access" in value:
                        change()
                    return put(namespace, key, value)

                with patch("cordate.network.publication.time.time", return_value=sampled_at), patch(
                    "cordate.network.publication.os.utime", side_effect=touch_file
                ), patch.object(a.store, "put_local", side_effect=save_sample):
                    trusted = a._publications.valid_file(ref)
                self.assertTrue(changed)
                self.assertFalse(trusted)
                self.assertFalse(a._publications.valid_file(ref))
                repaired = a._publications.read_path(ref["sha256"])
                self.assertEqual(ref["sha256"], digest(repaired.read_bytes()))

    async def test_publication_access_lease_survives_cold_cache_without_rehashing_stable_reads(self):
        a = self.a
        bundle, _ = create_publication({"assets/historical":b"reusable transfer"},
                                       a.project_id, a.state.common_version, a.key)
        source = bundle["body"]["sha256"]
        a.store.put_local("staged_publications", source, {"bundle":bundle})
        ref = a._publications.write(bundle)
        path = a.store.content_dir / ("publication-" + ref["sha256"])
        info = path.stat()
        sampled_at = info.st_mtime + 600
        with patch("cordate.network.publication.time.time", return_value=sampled_at), patch(
            "hashlib.file_digest", wraps=hashlib.file_digest
        ) as hashed, patch.object(a.store, "put_local", wraps=a.store.put_local) as sampled:
            for _ in range(8):
                self.assertTrue(a._publications.valid_file(ref))
            self.assertEqual(0, hashed.call_count)
            self.assertEqual(1, sampled.call_count)
        self.assertEqual(file_stamp(info), file_stamp(path.stat()))

        reopened = SQLiteStore(a.store.path)
        self.addCleanup(reopened.close)
        cold = PublicationCache(reopened)
        with patch("cordate.network.publication.time.time", return_value=sampled_at + 299), patch(
            "hashlib.file_digest", wraps=hashlib.file_digest
        ) as hashed, patch.object(reopened, "put_local", wraps=reopened.put_local) as sampled:
            for _ in range(8):
                self.assertTrue(cold.valid_file(ref))
            self.assertEqual(1, hashed.call_count)
            sampled.assert_not_called()
        with patch.object(a, "_publications", cold):
            # The latest read fell within the sampling interval.
            self.assertEqual(0, a._clean_transfer_batch([path], False, sampled_at + 1, 0))
            self.assertTrue(path.is_file())
            self.assertEqual(1, a._clean_transfer_batch([path], False, sampled_at + 301, 0))
            self.assertFalse(path.exists())

    async def test_interrupted_atomic_replace_retains_previous_transfer(self):
        a = self.a
        original = a._publication_transfer()
        bundle,_ = create_publication({"assets/new":b"new"},a.project_id,a.state.common_version,a.key)
        a.store.put_local("publication","current",bundle)
        with patch("cordate.config.sources.os.replace",side_effect=OSError("power loss")):
            with self.assertRaises(OSError):
                a._publication_transfer()
        old = a._read_chunk("publications",original)
        self.assertTrue(unb64(old["data"]))
        new = a._publication_transfer()
        self.assertNotEqual(original,new)
        self.assertEqual(new["sha256"],digest((a.store.content_dir/("publication-"+new["sha256"])).read_bytes()))
        self.assertFalse(list(a.store.content_dir.glob(".config-*")))

    async def test_interrupted_download_reuses_prefix_and_restarts_a_corrupt_prefix(self):
        a = self.a
        b = await self.fixture.add("b",a)
        bundle,_ = create_publication({"assets/binary":os.urandom(512*1024)},a.project_id,a.state.common_version,a.key)
        a.store.put_local("publication","current",bundle)
        ref = a._publication_transfer()
        request = b.rpc
        interrupted = False
        async def cut(peer,method,payload):
            nonlocal interrupted
            if method=="publication_chunk" and payload["offset"]>0 and not interrupted:
                interrupted = True
                raise ResearchError("peer_unreachable","controlled disconnect")
            return await request(peer,method,payload)
        with patch.object(b,"rpc",side_effect=cut), self.assertRaises(ResearchError):
            await b._download("a","publication_chunk",ref)
        partial = b.store.content_dir/("download-"+ref["sha256"])
        length = partial.stat().st_size
        self.assertEqual(256*1024,length)
        with patch.object(b,"rpc",wraps=b.rpc) as calls:
            received = await b._download("a","publication_chunk",ref)
            self.assertEqual(length,calls.await_args_list[0].args[2]["offset"])
        self.assertEqual(canonical_json(bundle).encode(),received)
        partial.write_bytes(b"damaged prefix")
        with patch.object(b,"rpc",wraps=b.rpc) as calls:
            received = await b._download("a","publication_chunk",ref)
        offsets = [c.args[2]["offset"] for c in calls.await_args_list]
        self.assertEqual(len(b"damaged prefix"),offsets[0])
        self.assertIn(0,offsets)
        self.assertEqual(ref["sha256"],digest(received))
        self.assertFalse(partial.exists())

    async def test_token_redeem_repairs_cache_and_switches_to_new_publication(self):
        a = self.a
        issued = join_token.issue(a,2,trusted_replica=True)
        args = join_token.decode(issued["token"])
        sender,key = "joining",SigningKey()
        payload = {"secret":args["secret"]}
        first = join_token.exchange(a,sender,key.public,payload)
        ref = first["transfer"]
        (a.store.content_dir/("publication-"+ref["sha256"])).unlink()
        second = join_token.exchange(a,sender,key.public,payload)
        self.assertEqual(ref,second["transfer"])
        chunk = join_token.exchange(a,sender,key.public,{**payload,**ref,"offset":0,"size":100},chunk=True)
        self.assertEqual(100,len(unb64(chunk["data"])))
        bundle,_ = create_publication({"assets/new":b"new"},a.project_id,a.state.common_version,a.key)
        a.store.put_local("publication","current",bundle)
        changed = join_token.exchange(a,sender,key.public,payload)
        self.assertNotEqual(ref,changed["transfer"])
        with self.assertRaises(ResearchError) as conflict:
            join_token.exchange(a,sender,key.public,{**payload,**ref,"offset":0},chunk=True)
        self.assertEqual("publication_changed",conflict.exception.code)

    async def test_concurrent_staging_transfers_once_and_restart_reuses_receipt(self):
        import test_node_network as assembled
        from cordate.scaffold import initialize_project
        fixture = assembled.NodeNetworkTests()
        await fixture.asyncSetUp()
        self.addAsyncCleanup(fixture.asyncTearDown)
        cfg = initialize_project(fixture.root/"publisher",template="blank",project_id="staging",
                                 node_id="a",model="test",lan=True)
        publisher = await fixture.start_node(cfg.root)
        code = join_token.issue(publisher.network,2,trusted_replica=True)
        joined = await join_token.join_with_token(code["token"],fixture.root/"peer",node_id="b",node_profile={"display_name":"实验室","owner_name":"测试联系人","owner_email":"test@example.org"},lan=True)
        peer = await fixture.start_node(joined.root)
        a,b = publisher.network, peer.network
        ref = a._publication_transfer()
        metadata = {k:a._publications.current()["body"][k] for k in ("sha256","md5","common_version","publisher")}
        payload = {"metadata":metadata,"transfer":ref}
        # The fixture was joined with this signed configuration. First staging binds its transfer hash.
        calls = 0
        download = b._download
        async def counted(*args,**kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            return await download(*args,**kwargs)
        with patch.object(b,"_download",side_effect=counted):
            result = await asyncio.gather(*(b._stage_config("a",a.key.public,payload) for _ in range(12)))
        self.assertEqual(1,calls)
        self.assertTrue(all(r["staged"] for r in result))
        b._staged_configs.clear()
        b._staged_receipts.clear()
        with patch.object(b,"_download",side_effect=AssertionError("redownloaded accepted package")):
            self.assertTrue((await b._stage_config("a",a.key.public,payload))["staged"])
        from dataclasses import replace
        destination = b.store.content_dir/("config-"+metadata["sha256"])
        original_version = b._load_staged_config(metadata["sha256"]).version
        original_config = b.config
        b.config = replace(b.config,version="changed-local-baseline")
        try:
            with patch("cordate.config.merge_published_config",side_effect=ResearchError("config_invalid","local merge failed")):
                with self.assertRaises(ResearchError):
                    await b._stage_config("a",a.key.public,payload)
        finally:
            b.config = original_config
        self.assertTrue(destination.is_dir())
        self.assertEqual(original_version,b._load_staged_config(metadata["sha256"]).version)
        # Simulate process death between directory replacement and the receipt commit.
        backup = b.store.content_dir/("config-previous-"+metadata["sha256"])
        destination.rename(backup)
        shutil.copytree(backup,destination)
        (destination/"project.yaml").write_text("broken: [")
        b._staged_configs.clear()
        b._staged_receipts.clear()
        with patch.object(b,"_download",side_effect=AssertionError("re-downloaded valid recovery bytes")):
            self.assertTrue((await b._stage_config("a",a.key.public,payload))["staged"])
        self.assertFalse(backup.exists())
        self.assertEqual(original_version,b._load_staged_config(metadata["sha256"]).version)
        with self.assertRaises(ResearchError) as bad:
            await b._stage_config("a",SigningKey().public,payload)
        self.assertEqual("publisher_required",bad.exception.code)
        with self.assertRaises(ResearchError):
            await b._stage_config("a",a.key.public,{**payload,"transfer":{**ref,"size":ref["size"]+1}})
