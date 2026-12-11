from pathlib import Path
import tempfile
import unittest

from cordate.errors import ResearchError
from cordate.state import SQLiteStore


def access_rows(store):
    if not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='content_grants'").fetchone():
        return []
    return [(row[0].hex(), row[1], row[2]) for row in store.db.execute("SELECT sha,kind,actor FROM content_grants ORDER BY sha,kind,actor")]


class ContentAccessTests(unittest.TestCase):
    def test_same_digest_with_many_references_uses_size_and_owner_after_upgrading(self):
        from contextlib import closing
        sha = "a"*64
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/"state.sqlite"
            with closing(SQLiteStore(path)) as old:
                with old.transaction():
                    old.db.execute("DROP INDEX record_content_ref_sizes")
                    old.db.execute("""CREATE INDEX record_content_refs ON records(json_extract(body,'$.content_ref.sha256'),owner)
                        WHERE json_extract(body,'$.content_ref.sha256') IS NOT NULL""")
                    for index in range(2000):
                        old.put_record("notes","shared",{"id":str(index),"content_ref":{"sha256":sha,"size":100}})
                    old.put_record("notes","node:other",{"id":"private","content_ref":{"sha256":sha,"size":101}})
                signed_state = old.shared_digest()
            with closing(SQLiteStore(path)) as upgraded:
                self.assertEqual(signed_state,upgraded.shared_digest())
                self.assertTrue(upgraded.shared_content_referenced(sha))
                self.assertEqual(100,upgraded.shared_content_size(sha))
                self.assertTrue(upgraded.shared_content_matches(sha,100))
                # An indexed rejection takes far fewer steps than scanning the
                # records with this digest and checking the size of every one.
                upgraded.db.set_progress_handler(lambda: 1,500)
                try:
                    self.assertFalse(upgraded.shared_content_matches(sha,101))
                finally:
                    upgraded.db.set_progress_handler(None,0)

    def test_many_owners_use_indexed_queries_and_only_insert_new_grants(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteStore(Path(temp) / "state.sqlite")
            self.addCleanup(store.close)
            sha = "a" * 64
            self.assertFalse(store.has_content_access(sha, {"kind": "instance", "id": "absent"}))
            self.assertFalse(store.db.execute("SELECT 1 FROM sqlite_master WHERE name='content_grants'").fetchone())
            with store.transaction():
                for i in range(10000):
                    store.grant_content_access(sha, {"kind": "instance", "id": "owner-" + str(i)})
            before = store.db.total_changes
            instructions = 0
            def progress():
                nonlocal instructions
                instructions += 100
                return 0
            store.db.set_progress_handler(progress, 100)
            try:
                self.assertTrue(store.has_content_access(sha, {"kind": "instance", "id": "owner-9999"}))
                self.assertFalse(store.has_content_access(sha, {"kind": "instance", "id": "absent"}))
                store.grant_content_access(sha, {"kind": "instance", "id": "owner-9999"})
                self.assertEqual(before, store.db.total_changes)
                store.grant_content_access(sha, {"kind": "instance", "id": "new-owner"})
                self.assertEqual(before + 1, store.db.total_changes)
            finally:
                store.db.set_progress_handler(None, 0)
            self.assertLess(instructions, 1000)
            self.assertEqual({}, store.list_local("content_access"))

    def test_existing_grants_convert_once_and_stay_local_across_checkpoint_install(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "old.sqlite"
            old = SQLiteStore(path)
            sha = "b" * 64
            old.put_local("content_access", sha, [{"kind": "instance", "id": "作者 / 中文"}] * 2)
            old.close()
            store = SQLiteStore(path)
            self.addCleanup(store.close)
            self.assertEqual([(sha, "instance", "作者 / 中文")], access_rows(store))
            self.assertEqual({}, store.list_local("content_access"))
            remote = SQLiteStore(root / "remote.sqlite")
            self.addCleanup(remote.close)
            remote.grant_content_access(sha, {"kind": "instance", "id": "remote-private"})
            remote.put_shared("test", {"shared": True})
            store.install_staged_store(remote.path)
            self.assertEqual({"shared": True}, store.get_shared("test"))
            self.assertEqual([(sha, "instance", "作者 / 中文")], access_rows(store))
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with store.transaction():
                    store.grant_content_access(sha, {"kind": "operator", "id": "temporary"})
                    raise RuntimeError("rollback")
            self.assertEqual([(sha, "instance", "作者 / 中文")], access_rows(store))
            checkpoint = root / "checkpoint"
            store.export_checkpoint(checkpoint, 2**63 - 1)
            self.assertNotIn(b"content_grants", checkpoint.read_bytes())
            self.assertNotIn("作者".encode(), checkpoint.read_bytes())

    def test_interrupted_or_invalid_conversion_preserves_original_rows(self):
        from cordate.state.content import migrate_grants
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteStore(Path(temp) / "state.sqlite")
            self.addCleanup(store.close)
            valid = [{"kind": "instance", "id": "existing"}]
            store.put_local("content_access", "a" * 64, valid)
            for invalid in ([{"kind": "instance"}], [None], ["not an object"], {}, [4]):
                store.put_local("content_access", "b" * 64, invalid)
                with self.subTest(invalid=invalid), self.assertRaises(ResearchError):
                    migrate_grants(store)
                self.assertEqual(valid, store.get_local("content_access", "a" * 64))
                self.assertEqual([], access_rows(store))
            store.delete_local("content_access", "b" * 64)
            migrate_grants(store)
            self.assertEqual([("a" * 64, "instance", "existing")], access_rows(store))

    def test_first_grant_and_lazy_schema_roll_back_together(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteStore(Path(temp) / "state.sqlite")
            self.addCleanup(store.close)
            actor = {"kind": "instance", "id": "worker"}
            sha = "c" * 64
            with self.assertRaisesRegex(RuntimeError, "abort"):
                with store.transaction():
                    store.grant_content_access(sha, actor)
                    self.assertTrue(store.has_content_access(sha, actor))
                    raise RuntimeError("abort")
            self.assertFalse(store.has_content_access(sha, actor))
            self.assertFalse(store.db.execute("SELECT 1 FROM sqlite_master WHERE name='content_grants'").fetchone())
            store.grant_content_access(sha, actor)
            self.assertTrue(store.has_content_access(sha, actor))
