import hashlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cordate.errors import ResearchError
from cordate.state.content import ContentVerifier, verify_file_digest


class ContentFilesTests(unittest.TestCase):
    def test_cancelling_one_digest_reader_preserves_the_other_reader(self):
        for cancel_leader in (False, True):
            with self.subTest(cancel_leader=cancel_leader), tempfile.TemporaryDirectory() as tmp:
                data = b"verified content"
                sha = hashlib.sha256(data).hexdigest()
                path = Path(tmp) / sha
                path.write_bytes(data)
                verifier = ContentVerifier(Path(tmp))
                leader_stopped, waiter_stopped = threading.Event(), threading.Event()
                entered, waiting, release = threading.Event(), threading.Event(), threading.Event()
                hashes = []

                def check(event):
                    if event.is_set():
                        raise ResearchError("cancelled", "fixture cancelled")

                def gated(file, expected, stamp, *, check):
                    hashes.append(expected)
                    if len(hashes) == 1:
                        entered.set()
                        if not release.wait(3):
                            raise AssertionError("fixture did not release its digest reader")
                    return verify_file_digest(file, expected, stamp, check=check)

                with ThreadPoolExecutor(max_workers=2) as workers, patch(
                    "cordate.state.content.verify_file_digest", side_effect=gated
                ):
                    leader = workers.submit(verifier.verify, sha, len(data), check=lambda: check(leader_stopped))
                    try:
                        self.assertTrue(entered.wait(2))
                        with verifier._lock:
                            pending, = verifier._checking.values()
                        wait = pending.wait

                        def observed_wait(*args):
                            waiting.set()
                            return wait(*args)

                        with patch.object(pending, "wait", side_effect=observed_wait):
                            waiter = workers.submit(verifier.verify, sha, len(data), check=lambda: check(waiter_stopped))
                            self.assertTrue(waiting.wait(2))
                            stopped, cancelled, survivor = ((leader_stopped, leader, waiter) if cancel_leader
                                                            else (waiter_stopped, waiter, leader))
                            stopped.set()
                            if cancel_leader:
                                release.set()
                            with self.assertRaises(ResearchError) as caught:
                                cancelled.result(timeout=2)
                            self.assertEqual("cancelled", caught.exception.code)
                            if not cancel_leader:
                                self.assertFalse(survivor.done())
                            release.set()
                            self.assertEqual(path, survivor.result(timeout=2))
                    finally:
                        release.set()
                self.assertTrue(verifier.known_good(sha))
                self.assertEqual(2 if cancel_leader else 1, len(hashes))

    def test_concurrent_readers_share_success_and_failure_for_one_file_version(self):
        for valid in (True,False):
            with self.subTest(valid=valid), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                data = b"sample"
                sha = hashlib.sha256(data).hexdigest()
                path = root/sha
                path.write_bytes(data if valid else b"broken")
                verifier = ContentVerifier(root)
                workers = 8
                observed, guard = set(), threading.Lock()
                ready, release = threading.Event(), threading.Event()
                stat, file_digest = Path.stat, hashlib.file_digest
                def noticed(current,*args,**kwargs):
                    info = stat(current,*args,**kwargs)
                    if current == path:
                        with guard:
                            observed.add(threading.get_ident())
                            if len(observed) == workers:
                                ready.set()
                    return info
                def delayed(*args):
                    if not release.wait(5):
                        raise TimeoutError("Reader was not released")
                    return file_digest(*args)
                with ThreadPoolExecutor(max_workers=workers) as pool, patch.object(Path,"stat",noticed), patch(
                        "hashlib.file_digest",side_effect=delayed) as reads:
                    jobs = [pool.submit(verifier.verify,sha,len(data)) for _ in range(workers)]
                    try:
                        self.assertTrue(ready.wait(4))
                    finally:
                        release.set()
                    for job in jobs:
                        if valid:
                            self.assertEqual(path,job.result(2))
                        else:
                            with self.assertRaises(ResearchError) as bad:
                                job.result(2)
                            self.assertEqual("content_not_ready",bad.exception.code)
                self.assertEqual(1,reads.call_count)
                self.assertEqual({},verifier._checking)

    def test_replacement_can_be_verified_while_an_older_reader_is_still_running(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sha = hashlib.sha256(b"valid").hexdigest()
            path = root/sha
            path.write_bytes(b"wrong")
            inode = path.stat().st_ino
            verifier = ContentVerifier(root)
            entered, release = threading.Event(), threading.Event()
            def delayed(p,expected,stamp):
                if stamp[1] == inode:
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("Older reader was not released")
                verify_file_digest(p,expected,stamp)
            with ThreadPoolExecutor(max_workers=2) as pool, patch("cordate.state.content.verify_file_digest",
                    side_effect=delayed) as reads:
                old = pool.submit(verifier.verify,sha,5)
                try:
                    self.assertTrue(entered.wait(3))
                    fixed = root/"fixed"
                    fixed.write_bytes(b"valid")
                    fixed.replace(path)
                    self.assertEqual(path,pool.submit(verifier.verify,sha,5).result(2))
                finally:
                    release.set()
                with self.assertRaises(ResearchError):
                    old.result(2)
                self.assertEqual(path,verifier.verify(sha,5))
                self.assertEqual(2,reads.call_count)
            self.assertEqual({},verifier._checking)

    def test_stable_checksum_failure_is_cached_but_replaced_or_unreadable_files_are_rechecked(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sha = hashlib.sha256(b"valid").hexdigest()
            path = root / sha
            path.write_bytes(b"wrong")
            stamp = path.stat()
            verifier = ContentVerifier(root)
            with patch("hashlib.file_digest", wraps=hashlib.file_digest) as reads:
                for _ in range(8):
                    with self.assertRaises(ResearchError):
                        verifier.verify(sha, 5)
                self.assertEqual(1,reads.call_count)
                fixed = root / "fixed"
                fixed.write_bytes(b"valid")
                os.utime(fixed,ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                fixed.replace(path)
                with patch.object(Path, "open", side_effect=OSError("temporary I/O failure")), self.assertRaises(ResearchError):
                    verifier.verify(sha, 5)
                self.assertEqual(path,verifier.verify(sha, 5))
                self.assertEqual(2,reads.call_count)

    def test_cached_files_are_rechecked_after_edit_replace_or_removal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = b"original-content"
            sha = hashlib.sha256(data).hexdigest()
            path = root / sha
            path.write_bytes(data)
            verifier = ContentVerifier(root)
            hash_file = hashlib.file_digest
            with patch("hashlib.file_digest", wraps=hash_file) as hashed:
                for _ in range(20):
                    self.assertEqual(path, verifier.verify(sha, len(data)))
                self.assertEqual(1, hashed.call_count)
                before = path.stat()
                path.write_bytes(b"x" * len(data))
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                with self.assertRaises(ResearchError) as bad:
                    verifier.verify(sha, len(data))
                self.assertEqual("content_not_ready", bad.exception.code)
                path.write_bytes(data)
                verifier.verify(sha, len(data))
                replacement = root / "replacement"
                replacement.write_bytes(b"y" * len(data))
                replacement.replace(path)
                with self.assertRaises(ResearchError):
                    verifier.verify(sha, len(data))
                path.unlink()
                with self.assertRaises(ResearchError):
                    verifier.verify(sha, len(data))

    def test_changed_file_during_hash_cannot_enter_the_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = b"a" * 400
            sha = hashlib.sha256(data).hexdigest()
            path = root / sha
            path.write_bytes(data)
            verifier = ContentVerifier(root)
            hash_file = hashlib.file_digest
            def changed(stream, algorithm):
                value = hash_file(stream, algorithm)
                path.write_bytes(b"b" * len(data))
                return value
            with patch("hashlib.file_digest", side_effect=changed), self.assertRaises(ResearchError):
                verifier.verify(sha, len(data))
            with self.assertRaises(ResearchError):
                verifier.verify(sha, len(data))

    def test_integrity_cache_is_bounded_and_evicted_files_are_reverified(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            verifier = ContentVerifier(root, capacity=4)
            refs = []
            for index in range(20):
                data = str(index).encode()
                sha = hashlib.sha256(data).hexdigest()
                (root / sha).write_bytes(data)
                refs.append((sha, len(data)))
                verifier.verify(*refs[-1])
            self.assertEqual(4, len(verifier._verified))
            with patch("hashlib.file_digest", wraps=hashlib.file_digest) as hashed:
                verifier.verify(*refs[-1])
                self.assertEqual(0, hashed.call_count)
                verifier.verify(*refs[0])
                self.assertEqual(1, hashed.call_count)

