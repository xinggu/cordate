from __future__ import annotations
import copy
import asyncio
import json
import tempfile
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from dataclasses import replace
from cordate.config import load_project
from cordate.state import SQLiteStore, StateService
from cordate.state.permissions import project_fields
from cordate.models import Principal
from cordate.errors import ResearchError
from test_content_access import access_rows

ROOT = Path(__file__).resolve().parents[1]


def make_config(root, node="a", network=False, mode="decentralized"):
    class FixtureConfig(SimpleNamespace):
        @property
        def triggers(self):
            return self.raw.get("triggers", {})

    source = ROOT / "examples" / "research"
    normalized = load_project(source)
    states = copy.deepcopy(normalized.states)
    # This fixture defines its own legacy completion rule below, without a phase scheduler.
    states.pop("goal", None)
    characters = copy.deepcopy(normalized.characters)
    for role in characters.values():
        for grants in role["permissions"].values():
            grants.pop("goal", None)
    # These low-level state fixtures exercise general writes independently of
    # task activation. Bound-source authority is tested with real admissions in
    # test_bound_task_permissions and test_triggers.
    for category in ("read", "write"):
        characters["reviewer"]["permissions"][category]["proposals"]["records"] = "all"
    project = {
        "id": "test-project",
        "participation": "network" if network else "single_node",
        "master_node_id": "a" if mode == "centralized" else None,
        "limits": {"token_limit": 1000, "execution_time_limit": 1000},
        "completion": {
            "material": "tasks",
            "where": {
                "domain.task_kind": "project_completion",
                "status": "done",
                "record_state": "active",
            },
            "writer_roles": ["reviewer"],
        },
        "network": {"mode": mode, "initial_node_id": "a", "join": "invite"},
    }
    return FixtureConfig(
        root=Path(root),
        raw={
            "project": project,
            "deployment": {"node_id": node},
            "model_policies": {
                "reviewer_models": {
                    "allowed_model_ids": ["test-model"],
                    "allowed_sources": ["test-controller"],
                }
            },
        },
        project=project,
        states=states,
        characters=characters,
        flows={},
        tools={},
        project_id=project["id"],
        node_id=node,
        version="config-v1",
        common_version="shared-v1",
    )


class StateTests(unittest.IsolatedAsyncioTestCase):
    async def test_research_discussion_uses_task_topics_and_reviewer_only_replies(self):
        task = await self.append("tasks", {"domain":{"task_kind":"research","goal":"Check a bound"}}, self.admin)
        subject = {"material":"tasks","id":task["result"]["record_ids"][0]}
        entry = {"domain":{"contribution":"Estimate the error term"}}
        first = await self.append("discussion", {**entry,"thread_ref":subject})
        post = {"material":"discussion","id":first["result"]["record_ids"][0]}
        denied = await self.call("append", {"material":"discussion","entry":entry}, self.reviewer)
        self.assertEqual("permission_denied", denied["error"]["code"])
        await self.append("discussion", {**entry,"thread_ref":subject,"reply_to":post}, self.reviewer)
        page = await self.call("query", {"material":"discussion","thread_ref":subject})
        self.assertEqual(2, len(page["items"]))
        edited = await self.call("board", {**post,"operation":"edit","domain":{"contribution":"Refined estimate"}})
        self.assertEqual("committed",edited["status"])
        closed = await self.call("board", {**post,"operation":"close","reason":"Finished"})
        self.assertEqual("permission_denied",closed["error"]["code"])

    async def test_concurrent_identical_uploads_preserve_each_uploaders_authority(self):
        import threading
        from unittest.mock import patch
        from cordate.state.permissions import Permissions
        first = self.researcher
        second = Principal(first.project_id, first.node_id, first.role_id, "second-uploader")
        barrier = threading.Barrier(2)
        original = self.store.get_local
        def overlapping_reads(namespace, key, default=None):
            value = original(namespace, key, default)
            if namespace == "content_access":
                barrier.wait(timeout=3)
            return value
        with patch.object(self.store, "get_local", side_effect=overlapping_reads):
            refs = await asyncio.gather(*(asyncio.to_thread(self.state.import_content, b"same file", "text/plain", principal)
                                          for principal in (first, second)))
        self.assertEqual(refs[0], refs[1])
        for principal in (first, second):
            with self.subTest(actor=principal.actor_id):
                self.state._content_authorized(refs[0], Permissions(self.state, principal))

    def test_protocol_head_projection_tracks_transactions_and_excludes_certificate_from_digest(self):
        store = self.store
        initial = store.shared_digest()
        empty = {"position": 0, "hash": "genesis", "state_digest": None}
        self.assertEqual(empty, store.protocol_head_summary())
        head = {"position": 3, "hash": "three", "state_digest": initial,
                "certificate": {"body": "资料" * 40000}}
        summary = {key: head[key] for key in empty}
        store.put_shared("protocol_head", head)
        peer = SQLiteStore(store.path)
        self.addCleanup(peer.close)
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with store.transaction():
                store.put_shared("protocol_head", {**head, "position": 4, "hash": "four"})
                self.assertEqual(4, store.protocol_head_summary()["position"])
                self.assertEqual(summary, peer.protocol_head_summary())
                raise RuntimeError("abort")
        self.assertEqual(summary, store.protocol_head_summary())
        peer.put_shared("protocol_head", {**head, "position": 5, "hash": "five"})
        self.assertEqual({**summary, "position": 5, "hash": "five"}, store.protocol_head_summary())
        peer.delete_shared("protocol_head")
        self.assertEqual(empty, store.protocol_head_summary())
        self.assertEqual(initial, store.shared_digest())
        store.rebuild_fingerprint()
        self.assertEqual(initial, store.shared_digest())

    def test_missing_drafts_uses_queue_and_bound_receipts_across_commits(self):
        store = self.store
        for op in ("queued", "unsettled", "done", "wrong"):
            store.register_operation(op, {"owner": "shared", "operation_id": op})
        store.put_local("network_outbox", "queued", {"type": "append", "record": {"id": "draft"}})
        store.save_receipt("done", {"status": "rejected", "operation_id": "done"})
        ids = ["done", "new", "queued", "unsettled", "new"]
        self.assertEqual(["new", "unsettled"], store.missing_drafts(ids))
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with store.transaction():
                store.delete_local("network_outbox", "queued")
                self.assertEqual(["new", "queued", "unsettled"], store.missing_drafts(ids))
                raise RuntimeError("abort")
        self.assertEqual(["new", "unsettled"], store.missing_drafts(ids))
        store.save_receipt("wrong", {"status": "committed", "operation_id": "another"})
        with self.assertRaises(ResearchError) as mismatch:
            store.missing_drafts(["wrong"])
        self.assertEqual("receipt_mismatch", mismatch.exception.code)

    def test_receipt_repair_probe_tracks_rollback_and_checks_only_mismatches(self):
        store = self.store
        with store.transaction():
            for i in range(1000):
                op = f"history-{i}"
                store.register_operation(op, {"owner": "shared", "operation_id": op})
                store.save_receipt(op, {"operation_id": op, "status": "committed"})
        ticks = []
        store.db.set_progress_handler(lambda: ticks.append(True) or 0, 100)
        try:
            self.assertFalse(store.has_misbound_receipts())
        finally:
            store.db.set_progress_handler(None, 0)
        self.assertLess(len(ticks), 5)
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with store.transaction():
                store.save_receipt("history-999", {"operation_id": "other", "status": "committed"})
                self.assertTrue(store.has_misbound_receipts())
                raise RuntimeError("abort")
        self.assertFalse(store.has_misbound_receipts())
        store.save_receipt("history-999", {"status": "committed"})
        store.db.execute("DROP INDEX misbound_receipt_ids")
        store.db.execute("""CREATE INDEX misbound_receipts ON operations(id)
            WHERE receipt IS NOT NULL AND json_extract(receipt,'$.operation_id') IS NOT id""")
        reopened = SQLiteStore(store.path)
        self.addCleanup(reopened.close)
        self.assertTrue(reopened.has_misbound_receipts())
        reopened.save_receipt("history-999", {"operation_id": "history-999", "status": "committed"})
        self.assertFalse(store.has_misbound_receipts())

    def test_completion_cache_tracks_material_and_transaction_boundaries(self):
        from unittest.mock import patch

        record = {"id":"signal","record_state":"active","status":"done",
                  "domain":{"task_kind":"project_completion"},"_status_writer":{"role_id":"reviewer"}}
        with patch.object(self.store,"iter_records",wraps=self.store.iter_records) as scans:
            self.assertFalse(self.state.project_complete())
            self.store.put_shared("unrelated", 1)
            self.store.put_record("notes","shared",{"id":"note"})
            self.store.put_record("tasks","private",record)
            self.assertFalse(self.state.project_complete())
            self.assertEqual(1,scans.call_count)
            with self.store.transaction():
                self.store.db.execute("SAVEPOINT trial")
                self.store.put_record("tasks","shared",record)
                self.assertTrue(self.state.project_complete())
                self.store.db.execute("ROLLBACK TO trial")
                self.store.db.execute("RELEASE trial")
                self.assertFalse(self.state.project_complete())
            self.assertEqual(1,scans.call_count)
        other = SQLiteStore(self.store.path)
        try:
            other.put_record("tasks","shared",record)
            self.assertTrue(self.state.project_complete())
        finally:
            other.close()

    def test_completion_recovers_another_matching_record_and_caps_dirty_tracking(self):
        from cordate.state.store import COMPLETION_CHANGE_LIMIT
        from unittest.mock import patch
        completed = {"record_state":"active","status":"done","domain":{"task_kind":"project_completion"},
                     "_status_writer":{"role_id":"reviewer"}}
        for key in ("a","b"):
            self.store.put_record("tasks","shared",{**completed,"id":key})
        self.assertTrue(self.state.project_complete())
        self.store.put_record("tasks","shared",{**completed,"id":"a","record_state":"void"})
        self.assertTrue(self.state.project_complete())
        with self.store.transaction():
            self.store.put_record("tasks","shared",{**completed,"id":"b","record_state":"void"})
            for i in range(COMPLETION_CHANGE_LIMIT + 7):
                self.store.put_record("tasks","shared",{"id":str(i),"status":"pending"})
        tracked = self.store.db.execute("SELECT count(*) FROM temp.completion_dirty").fetchone()[0]
        self.assertLessEqual(tracked,COMPLETION_CHANGE_LIMIT)
        with patch.object(self.store,"iter_records",wraps=self.store.iter_records) as scan:
            self.assertFalse(self.state.project_complete())
            self.assertEqual(1,scan.call_count)
            self.store.put_record("tasks","shared",{**completed,"id":"b"})
            self.assertTrue(self.state.project_complete())
            self.assertEqual(1,scan.call_count)

    def test_completion_ignores_unrelated_foreign_commits_but_detects_relevant_ones(self):
        from unittest.mock import patch
        for index in range(500):
            self.store.put_record("tasks", "shared", {"id":str(index), "record_state":"active", "status":"pending"})
        other = SQLiteStore(self.store.path)
        self.addCleanup(other.close)
        completed = {"id":"signal", "record_state":"active", "status":"done",
                     "domain":{"task_kind":"project_completion"}, "_status_writer":{"role_id":"reviewer"}}
        with patch.object(self.store, "iter_records", wraps=self.store.iter_records) as scans:
            self.assertFalse(self.state.project_complete())
            self.assertEqual(1, scans.call_count)
            other.put_local("model_usage", "usage", {"tokens":100})
            other.put_shared("unrelated-control", {"value":1})
            other.put_record("discussion", "shared", {"id":"unrelated"})
            other.put_record("tasks", "private", completed)
            self.assertFalse(self.state.project_complete())
            self.assertEqual(1, scans.call_count, "Unrelated foreign writes rescanned completion material")
            other.put_record("tasks", "shared", completed)
            self.assertTrue(self.state.project_complete())
            self.assertEqual(2, scans.call_count)
            other.put_local("query_cursors", "maintenance", {"expires":0, "snapshot":"empty"})
            other.checkpoint_idle()
            self.assertTrue(self.state.project_complete())
            self.assertEqual(2, scans.call_count)
            with other.transaction():
                other.db.execute("DELETE FROM records WHERE material='tasks' AND owner='shared' AND id='signal'")
            self.assertFalse(self.state.project_complete())
            self.assertEqual(3, scans.call_count)

    def test_completion_foreign_change_cannot_be_masked_by_a_later_local_change(self):
        other = SQLiteStore(self.store.path)
        self.addCleanup(other.close)
        self.assertFalse(self.state.project_complete())
        other.put_record("tasks", "shared", {"id":"signal", "record_state":"active", "status":"done",
                                             "domain":{"task_kind":"project_completion"}, "_status_writer":{"role_id":"reviewer"}})
        self.store.put_record("tasks", "shared", {"id":"local-pending", "record_state":"active", "status":"pending"})
        self.assertTrue(self.state.project_complete())

    def test_completion_repeated_local_changes_keep_one_dirty_record(self):
        from unittest.mock import patch
        pending = {"id":"signal", "record_state":"active", "status":"pending"}
        with patch.object(self.store, "iter_records", wraps=self.store.iter_records) as scans:
            self.assertFalse(self.state.project_complete())
            for i in range(30):
                self.store.put_record("tasks", "shared", {**pending, "domain":{"counter":i}})
            self.assertEqual(1, self.store.db.execute("SELECT count(*) FROM temp.completion_dirty WHERE material='tasks'").fetchone()[0])
            self.assertFalse(self.state.project_complete())
            self.assertEqual(1, scans.call_count)
            self.store.put_record("tasks", "shared", {**pending, "status":"done", "domain":{"task_kind":"project_completion"},
                                                     "_status_writer":{"role_id":"reviewer"}})
            self.assertTrue(self.state.project_complete())
            self.assertEqual(1, scans.call_count)

    def test_completion_handles_shared_private_and_material_moves(self):
        completed = {"id":"signal", "record_state":"active", "status":"done", "domain":{"task_kind":"project_completion"},
                     "_status_writer":{"role_id":"reviewer"}}
        self.store.put_record("tasks", "private", completed)
        self.assertFalse(self.state.project_complete())
        other = SQLiteStore(self.store.path)
        self.addCleanup(other.close)
        with other.transaction():
            other.db.execute("UPDATE records SET owner='shared' WHERE material='tasks' AND owner='private' AND id='signal'")
        self.assertTrue(self.state.project_complete())
        with self.store.transaction():
            self.store.db.execute("UPDATE records SET material='discussion' WHERE material='tasks' AND id='signal'")
        self.assertFalse(self.state.project_complete())
        with other.transaction():
            other.db.execute("UPDATE records SET material='tasks' WHERE material='discussion' AND id='signal'")
        self.assertTrue(self.state.project_complete())
        with self.store.transaction():
            self.store.db.execute("UPDATE records SET id='moved',body=json_set(body,'$.id','moved') WHERE material='tasks' AND id='signal'")
        self.assertTrue(self.state.project_complete())
        with other.transaction():
            other.db.execute("UPDATE records SET owner='private' WHERE material='tasks' AND id='moved'")
        self.assertFalse(self.state.project_complete())

    def test_completion_cache_follows_an_arbitrary_material_and_changed_rule(self):
        config = copy.deepcopy(self.config)
        config.project["completion"] = {"material":"custom_progress", "where":{"domain.phase":"settled", "record_state":"active"},
                                        "writer_roles":["reviewer"]}
        config.states["custom_progress"] = {"id":"custom_progress", "kind":"list", "scope":"shared", "record_types":["item"],
                                             "domain_fields":{"phase":{"type":"string"}, "confirmed":{"type":"boolean"}}}
        self.state.set_config(config)
        record = {"id":"target", "record_state":"active", "domain":{"phase":"settled", "confirmed":False},
                  "_status_writer":{"role_id":"researcher"}}
        self.assertFalse(self.state.project_complete())
        self.store.put_record("custom_progress", "shared", record)
        self.assertFalse(self.state.project_complete())
        record["_status_writer"]["role_id"] = "reviewer"
        self.store.put_record("custom_progress", "shared", record)
        self.assertTrue(self.state.project_complete())
        config = copy.deepcopy(config)
        config.project["completion"]["where"]["domain.confirmed"] = True
        self.state.set_config(config)
        self.assertFalse(self.state.project_complete())
        record["domain"]["confirmed"] = True
        self.store.put_record("custom_progress", "shared", record)
        self.assertTrue(self.state.project_complete())

    def test_completion_generations_follow_checkpoint_rollback_and_stay_local(self):
        completed = {"id":"signal", "record_state":"active", "status":"done", "domain":{"task_kind":"project_completion"},
                     "_status_writer":{"role_id":"reviewer"}}
        staged = SQLiteStore(Path(self.tmp.name) / "completion-stage.sqlite")
        self.addCleanup(staged.close)
        staged.put_shared("control", self.store.get_shared("control"))
        staged.put_record("tasks", "shared", completed)
        self.assertFalse(self.state.project_complete())
        before = self.store.db.execute("SELECT generation FROM completion_generations WHERE material='tasks'").fetchone()[0]
        original_digest = self.store.shared_digest()
        def interrupted():
            self.assertTrue(self.state.project_complete())
            raise OSError("interrupted checkpoint")
        with self.assertRaises(OSError):
            self.store.install_staged_store(staged.path, persist_evidence=interrupted)
        self.assertFalse(self.state.project_complete())
        self.assertEqual(before, self.store.db.execute("SELECT generation FROM completion_generations WHERE material='tasks'").fetchone()[0])
        self.assertEqual(original_digest, self.store.shared_digest())
        self.store.install_staged_store(staged.path)
        self.assertTrue(self.state.project_complete())
        checkpoint = Path(self.tmp.name) / "completion.ndjson"
        self.store.export_checkpoint(checkpoint)
        with checkpoint.open() as rows:
            self.assertNotIn("completion_generations", {json.loads(row).get("table") for row in rows})

    async def test_query_defers_committed_bodies_and_preserves_each_snapshot_revision(self):
        for key in ("a","b","c"):
            self.store.put_record("discussion","shared",{"id":key,"record_type":"entry","record_state":"active",
                                  "domain":{"contribution":key+" old"}})
        args={"material":"discussion","limit":1}
        early=await self.call("query",args)
        self.assertEqual(0,self.store.db.execute("SELECT sum(length(body)) FROM query_rows").fetchone()[0])
        b=self.store.get_record("discussion","b")
        self.store.put_record("discussion","shared",{**b,"domain":{"contribution":"b new"}})
        later=await self.call("query",args)
        with self.store.transaction():
            self.store.db.execute("DELETE FROM records WHERE material='discussion' AND owner='shared' AND id='b'")
            self.store.put_record("discussion","shared",{**b,"domain":{"contribution":"replacement"}})
        one=await self.call("query",{**args,"cursor":early["next_cursor"],"limit":4})
        two=await self.call("query",{**args,"cursor":later["next_cursor"],"limit":4})
        self.assertEqual(["b old","c old"],[r["domain"]["contribution"] for r in one["items"]])
        self.assertEqual(["b new","c old"],[r["domain"]["contribution"] for r in two["items"]])

    def test_query_pins_survive_checkpoint_rollback_and_release_after_last_reader(self):
        staged=SQLiteStore(Path(self.tmp.name)/"stage.sqlite")
        self.addCleanup(staged.close)
        self.store.ensure_query_versions()
        for key in ("same","changed","removed"):
            self.store.put_record("m","shared",{"id":key,"text":"original"})
            for snapshot in ("early","other"):
                self.store.pin_query_record(snapshot,("same","changed","removed").index(key),"m","shared",
                                            self.store.get_record("m",key))
        staged.put_record("m","shared",{"id":"same","text":"original"})
        staged.put_record("m","shared",{"id":"changed","text":"modified at the same revision"})
        def interrupted():
            raise OSError("fixture interrupted checkpoint")
        with self.assertRaises(OSError):
            self.store.install_staged_store(staged.path,persist_evidence=interrupted)
        def stored():
            return self.store.db.execute("SELECT count(*),count(body) FROM query_versions").fetchone()[:]
        self.assertEqual((3,0),stored())
        self.store.install_staged_store(staged.path)
        self.assertEqual((3,2),stored())
        for snapshot in ("early","other"):
            self.store.put_local("query_cursors",snapshot,{"snapshot":snapshot,"expires":0})
            self.assertEqual(["original"]*3,[r["text"] for r in self.store.query_page(snapshot,0,3)])
            with self.store.transaction():
                self.store.prune_query_snapshots(self.store.db)
            self.assertEqual((3,2) if snapshot=="early" else (0,0),stored())

    async def test_cursor_keeps_an_offline_draft_after_its_operation_is_confirmed(self):
        self.config.states["discussion"]["offline_append"] = True
        public={"id":"a","record_type":"entry","record_state":"active","domain":{"contribution":"first"}}
        draft={**public,"id":"z","domain":{"contribution":"local text"}}
        self.store.put_record("discussion","shared",public)
        self.store.register_operation("offline",{"owner":"shared"})
        self.store.put_local("network_outbox","offline",{"type":"append","material":"discussion","record":draft})
        args={"material":"discussion","limit":1}
        first=await self.call("query",args)
        with self.store.transaction():
            self.store.put_record("discussion","shared",{**draft,"domain":{"contribution":"confirmed text"}})
            self.store.save_receipt("offline",{"operation_id":"offline","status":"committed"})
            self.store.delete_local("network_outbox","offline")
        page=await self.call("query",{**args,"cursor":first["next_cursor"]})
        self.assertEqual("local text",page["items"][0]["domain"]["contribution"])
        self.assertEqual([0],page["locally_saved_indices"])
        newer=await self.call("query",{**args,"limit":3})
        self.assertEqual("confirmed text",newer["items"][1]["domain"]["contribution"])
        self.assertNotIn("locally_saved_indices",newer)

    def test_publication_lookup_reads_only_its_job_and_does_not_reuse_a_superseding_result(self):
        sha = "a"*64
        op = "publication:"+sha
        job = {"operation_id":op,"metadata":{"sha256":sha},"phase":"staging",
               "publisher_choices":[["prompts/very-large-file", "x"*10000]]}
        self.store.db.execute("DROP INDEX IF EXISTS publication_job_receipts")
        self.store.put_local("publication_jobs","common-version",job)
        reader = SQLiteStore(self.store.path)
        self.addCleanup(reader.close)
        reader.db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,4096)
        self.assertEqual({"status":"pending","operation_id":op,"result":{"phase":"staging"}},
                         reader.publication_receipt(sha))
        error = {"code":"placement_forbidden","message":"role moved"}
        self.store.put_local("publication_jobs","common-version",{**job,"phase":"rejected","error":error})
        self.assertEqual({"status":"rejected","operation_id":op,"error":error},reader.publication_receipt(sha))
        other = "b"*64
        self.store.put_local("publication_jobs","common-version",{
            **job,"metadata":{"sha256":other},"operation_id":"publication:"+other})
        self.assertEqual({"status":"unknown","operation_id":op},reader.publication_receipt(sha))
        self.assertEqual("pending",reader.publication_receipt(other)["status"])

    def test_publication_submission_cursor_survives_concurrent_inserts_and_equal_clock_times(self):
        def submit(i):
            sha = f"{i:064x}"
            self.store.put_local("publication_submissions","publication:"+sha,
                                 {"metadata":{"sha256":sha},"created_at":"2026-01-01","paths":["agents.yaml"]})
        with self.store.transaction():
            for i in range(1200):
                submit(i)
        def page(before=None):
            self.store.db.set_progress_handler(lambda:1,2400)
            try:
                return self.store.publication_submissions(before,5)
            finally:
                self.store.db.set_progress_handler(None,0)
        first = page()
        submit(1200)
        second = page(int(first["next_cursor"]))
        ids = lambda result: [int(item["operation_id"].split(":")[1],16) for item in result["items"]]
        self.assertEqual(list(range(1199,1189,-1)),ids(first)+ids(second))
        self.assertEqual(1200,ids(page())[0])

    def test_large_staging_receipt_headers_survive_upgrade_rollback_and_external_updates(self):
        # Represent a receipt written before the covering index existed.
        self.store.db.execute("DROP INDEX IF EXISTS staged_publication_headers")
        summary = {"metadata":{"sha256":"offer","common_version":"new"}, "baseline_version":"old",
                   "limits":{"token_limit":2**65}, "master_node_id":None}
        full = {**summary,"bundle":{"data":"x"*300000},"publisher_choices":[["y"*8000,"z"]]}
        self.store.put_local("staged_publications","offer",full)
        reader = SQLiteStore(self.store.path)
        self.addCleanup(reader.close)
        # SQLite cannot materialize the package at this limit, even to call a JSON function.
        reader.db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,4096)
        self.assertEqual(summary,reader.staged_publication_header("offer"))
        self.assertEqual(full,self.store.get_local("staged_publications","offer"))
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.store.put_local("staged_publications","offer",{**full,"master_node_id":"temporary"})
                self.assertEqual("temporary",self.store.staged_publication_header("offer")["master_node_id"])
                self.assertEqual(summary,reader.staged_publication_header("offer"))
                raise RuntimeError("roll back staging")
        self.assertEqual(summary,reader.staged_publication_header("offer"))
        self.store.put_local("staged_publications","offer",{**full,"master_node_id":"b"})
        self.assertEqual({**summary,"master_node_id":"b"},reader.staged_publication_header("offer"))
        self.store.delete_local("staged_publications","offer")
        self.assertIsNone(reader.staged_publication_header("offer"))

    def test_membership_and_publication_check_only_relevant_unfinished_work(self):
        from cordate.state.control_rows import ControlItems, has_unfinished_execution
        def grant(owner, finished=False, fenced=False):
            return {"node_id":owner,"finished":finished,"fenced":fenced}
        with self.store.transaction():
            for i in range(1200):
                self.store.put_shared(f"control/executions/unrelated-{i}",grant("busy-peer", fenced=True))
            self.store.put_shared("control/executions/old",grant("departing", finished=True))
            self.store.put_shared("control/executions/open",grant("retired-peer", fenced=True))
        # A legacy database gains the ownership index before its first membership check.
        self.store.db.execute("DROP INDEX control_active_node")
        reopened = SQLiteStore(self.store.path)
        try:
            rows = ControlItems(reopened, "executions", {})
            reopened.db.set_progress_handler(lambda: 1, 800)
            try:
                self.assertFalse(has_unfinished_execution(rows, node_id="departing"))
                self.assertFalse(has_unfinished_execution(rows, node_id="idle-peer"))
                self.assertTrue(has_unfinished_execution(rows, node_id="retired-peer"))
                self.assertFalse(has_unfinished_execution(rows, require_unfenced=True))
            finally:
                reopened.db.set_progress_handler(None,0)
            reopened.put_shared("control/executions/old",grant("departing"))
            self.assertTrue(has_unfinished_execution(rows, require_unfenced=True))
            # A signed inline row takes precedence over its older itemized value.
            inline = {"old":grant("departing",finished=True)}
            for legacy in (inline, ControlItems(reopened,"executions",inline)):
                self.assertFalse(has_unfinished_execution(legacy,node_id="departing"))
                self.assertFalse(has_unfinished_execution(legacy,require_unfenced=True))
        finally:
            reopened.close()

    def test_expiry_lookup_scales_with_affected_nodes_and_reads_legacy_inline_grants(self):
        from cordate.state.control_rows import lease_resources
        expired = {"lost-a","lost-b"}
        def run():
            steps = []
            self.store.db.set_progress_handler(lambda: steps.append(1) or 0, 100)
            try:
                result = lease_resources(self.state._control(),expired)
            finally:
                self.store.db.set_progress_handler(None,0)
            return result,len(steps)
        with self.store.transaction():
            for eid, owner, finished, fenced in (("z","lost-a",False,False), ("a","lost-b",False,False),
                                                 ("fenced","lost-a",False,True), ("done","lost-b",True,False)):
                self.store.put_shared("control/executions/"+eid,{"execution_id":eid,"node_id":owner,
                                      "finished":finished,"fenced":fenced})
            self.store.put_shared("control/slots/slot",{"instance_id":"slot","node_id":"lost-b"})
        expected = (["a","z"],["slot"])
        actual, before = run()
        self.assertEqual(expected,actual)
        with self.store.transaction():
            for index in range(1200):
                key = str(index)
                self.store.put_shared("control/slots/"+key,{"instance_id":key,"node_id":"healthy"})
                self.store.put_shared("control/executions/"+key,{"execution_id":key,"node_id":"healthy","finished":False})
        actual, after = run()
        self.assertEqual(expected,actual)
        self.assertLessEqual(after,before+5, "Healthy instances caused work during expiry")
        self.assertEqual(expected,lease_resources(self.state._control(),expired | {f"idle-{n}" for n in range(1200)}))
        # A previously certified control header may still store some entries inline.
        header = self.store.get_shared("control", {})
        header.update(executions={"old":{"execution_id":"old","node_id":"lost-b","finished":False},
                                  "a":{"execution_id":"a","node_id":"lost-b","finished":True}},
                      slots={"slot":{"instance_id":"slot","node_id":"healthy"},
                             "legacy":{"instance_id":"legacy","node_id":"lost-a"}})
        self.store.put_shared("control",header)
        self.assertEqual((["old","z"],["legacy"]),run()[0])

    def test_trigger_queue_migrates_and_follows_source_updates_with_rollback(self):
        import sqlite3
        from cordate.state.control_rows import ControlItems
        path = Path(self.tmp.name)/"prior.sqlite"
        db = sqlite3.connect(path)
        try:
            db.executescript("""
                CREATE TABLE open_trigger_roles(event_key TEXT,role TEXT,PRIMARY KEY(event_key,role));
                CREATE TABLE shared(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE records(material TEXT,owner TEXT,id TEXT,body TEXT,revision INTEGER,PRIMARY KEY(material,owner,id));
            """)
            for eid, created in (("a","2"),("z","1")):
                event = {"id":eid,"trigger_id":"t","source":{"material":"tasks","id":eid},"source_state":"active",
                         "roles":{"worker":1},"closed":{}}
                key="control/trigger_events/"+eid
                db.execute("INSERT INTO shared VALUES(?,?)",(key,json.dumps(event)))
                db.execute("INSERT INTO open_trigger_roles VALUES(?,?)",(key,"worker"))
                db.execute("INSERT INTO records VALUES('tasks','shared',?,?,1)",
                           (eid,json.dumps({"id":eid,"record_state":"active","created_at":created})))
            db.commit()
        finally:
            db.close()
        store=SQLiteStore(path)
        self.addCleanup(store.close)
        def queue():
            return [event["id"] for event in ControlItems(store,"trigger_events",{}).pending_events("worker")]
        self.assertEqual(["z","a"],queue())
        with store.transaction():
            store.db.execute("SAVEPOINT trial")
            store.put_record("tasks","shared",{"id":"a","record_state":"active","created_at":"0"})
            self.assertEqual(["a","z"],queue())
            store.db.execute("ROLLBACK TO trial")
            store.db.execute("RELEASE trial")
        self.assertEqual(["z","a"],queue())
        store.put_record("tasks","shared",{"id":"z","record_state":"void","created_at":"1"})
        store.put_record("tasks","private",{"id":"z","record_state":"active","created_at":"1"})
        self.assertEqual(["a"],queue())
        store.db.execute("DELETE FROM records WHERE owner='shared' AND id='a'")
        self.assertEqual([],queue())
        store.put_record("tasks","shared",{"id":"a","record_state":"active","created_at":"3"})
        self.assertEqual(["a"],queue())

    def test_shared_batches_preserve_fingerprint_and_roles_across_multiple_chunks(self):
        from cordate.state.store import SHARED_WRITE_BATCH

        legacy = SQLiteStore(Path(self.tmp.name) / "legacy.sqlite")
        current = SQLiteStore(Path(self.tmp.name) / "batched.sqlite")
        self.addCleanup(legacy.close)
        self.addCleanup(current.close)
        events = {}
        for i in range(SHARED_WRITE_BATCH + 7):
            key = f"control/trigger_events/{i:05}"
            events[key] = {"source":{"material":"tasks", "id":str(i)}, "source_state":"active",
                           "roles":{"worker":2, "reviewer":1}, "closed":{}}

        for store in (legacy, current):
            with store.transaction():
                for i in range(7):
                    store.put_record("tasks", "shared", {"id":str(i), "record_state":"active" if i != 4 else "void",
                                                          "created_at":str(i) if i != 6 else None})
                    key = f"control/trigger_events/{i:05}"
                    store.put_shared(key, events[key])
                store.db.execute("INSERT INTO shared VALUES(?,?)", ('λ "legacy"', '{ "text" : "前" }'))
                store.rebuild_fingerprint()

        updates = {**events, 'λ "legacy"':{"text":"后"}, "protocol_head":{"position":2}}
        for i, changes in ((1, {"closed":{"worker:0":{}, "worker:1":{}}}),
                           (2, {"closed":{"worker:0":{}}}), (3, {"superseded":True})):
            key = f"control/trigger_events/{i:05}"
            updates[key] = {**updates[key], **changes}

        def rows(store):
            with store.transaction():
                shared = list(store.iter_shared_rows())
                queue = [tuple(row) for row in store.db.execute("SELECT * FROM open_trigger_roles ORDER BY event_key,role")]
                return shared, queue, store.shared_digest()

        expected_before = rows(current)
        preview = current.shared_digest_with_updates(updates)
        self.assertEqual(expected_before, rows(current))
        with current.transaction():
            with self.assertRaises(ValueError):
                # A failure beyond the first batch rolls back rows and indexes even
                # if this transaction's caller catches the error and continues.
                current.put_shared_batch({**updates,"invalid":float("nan")})
            self.assertEqual(expected_before, rows(current))
        with legacy.transaction():
            for key, value in updates.items():
                legacy.put_shared(key, value)
        current.put_shared_batch(updates)
        self.assertEqual(rows(legacy), rows(current))
        self.assertEqual(preview, current.shared_digest())
        current.rebuild_fingerprint()
        self.assertEqual(preview, current.shared_digest())

    def test_large_shared_batch_restores_writer_cache_on_success_and_rollback(self):
        from unittest.mock import patch
        from cordate.state.store import LARGE_SHARED_WRITE_CACHE_KIB, LARGE_SHARED_WRITE_KEYS

        def pragma(name):
            return self.store.db.execute(f"PRAGMA main.{name}").fetchone()[0]

        self.store.db.execute("PRAGMA main.cache_size=16")
        original = tuple(map(pragma, ("cache_size", "synchronous", "wal_autocheckpoint")))
        updates = {f"control/trigger_sources/{i:05}":str(i) for i in range(LARGE_SHARED_WRITE_KEYS)}
        before = self.store.shared_digest()
        changes = self.store._changed_shared_batches
        budgets = []

        def observe(values):
            budgets.append(pragma("cache_size"))
            yield from changes(values)

        with patch.object(self.store, "_changed_shared_batches", side_effect=observe):
            with self.store.transaction():
                with self.assertRaises(ValueError):
                    self.store.put_shared_batch({**updates,"zz":float("nan")})
                self.assertEqual(before, self.store.shared_digest())
                self.assertEqual(original[0], pragma("cache_size"))
                # Later ordinary batches still use the connection's original budget.
                self.store.put_shared_batch({f"normal-{i}":i for i in range(16)})
            self.store.put_shared_batch(updates)
            self.assertEqual(original, tuple(map(pragma, ("cache_size", "synchronous", "wal_autocheckpoint"))))
            self.store.db.execute(f"PRAGMA main.cache_size=-{LARGE_SHARED_WRITE_CACHE_KIB*2}")
            self.store.put_shared_batch(updates)

        self.assertEqual([-LARGE_SHARED_WRITE_CACHE_KIB, 16, -LARGE_SHARED_WRITE_CACHE_KIB,
                          -LARGE_SHARED_WRITE_CACHE_KIB*2], budgets)
        self.assertEqual(-LARGE_SHARED_WRITE_CACHE_KIB*2, pragma("cache_size"))
        committed = self.store.shared_digest()
        self.store.rebuild_fingerprint()
        self.assertEqual(committed, self.store.shared_digest())

    def test_existing_inline_query_cache_reopens(self):
        import sqlite3
        path=Path(self.tmp.name)/"existing.sqlite"
        db=sqlite3.connect(path)
        try:
            db.execute("CREATE TABLE query_rows(snapshot TEXT,ordinal INTEGER,body TEXT NOT NULL,PRIMARY KEY(snapshot,ordinal))")
            db.execute("""INSERT INTO query_rows VALUES('existing',1,'{"id":"saved","_revision":7}')""")
            db.commit()
        finally:
            db.close()
        migrated=SQLiteStore(path)
        self.addCleanup(migrated.close)
        self.assertEqual([{"id":"saved","_revision":7}], migrated.query_page("existing",1,10))

    def test_object_projection_preserves_literal_mathematical_keys(self):
        definitions = {"1+2+...+n": "finite sum", "a.b": "one symbol", "a": {"b": "nested"}}
        record = {"domain": {"definitions": definitions}}
        self.assertEqual(record, project_fields(record, [["domain.definitions"]]))
        self.assertEqual({"domain": {"definitions": {"a": {"b": "nested"}}}},
                         project_fields(record, [["domain.definitions.a.b"]]))

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.tmp = tempfile.TemporaryDirectory()
        self.config = make_config(self.tmp.name)
        self.store = SQLiteStore(Path(self.tmp.name) / "state.sqlite")
        self.state = StateService(self.config, self.store)
        self.researcher = Principal("test-project", "a", "researcher", "researcher-1")
        self.reviewer = Principal("test-project", "a", "reviewer", "reviewer-1")
        self.admin = Principal(
            "test-project",
            "a",
            "operator",
            kind="user",
            subject_id="operator",
            admin=True,
        )

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def call(self, name, args, who=None, op=None):
        principal = who or self.researcher
        action = name.removeprefix("state.")
        if (
            action in {"append", "set_status", "replace", "invalidate"}
            and not principal.admin
            and not principal.execution_id
            and self.config.characters.get(principal.role_id, {}).get("model_policy")
        ):
            # The fixture acts as a trusted controller and admits the chosen
            # reviewer before the state call. No execution is inferred by state.
            execution_id = "fixture-" + principal.actor_id
            receipt = await self.state.submit_control_change(
                {
                    "kind": "admit",
                    "execution_id": execution_id,
                    "instance_id": principal.instance_id,
                    "node_id": principal.node_id,
                    "role_id": principal.role_id,
                    "owner": "test-controller",
                    "model_admission": {
                        "model": "test-model",
                        "source": "test-controller",
                        "selection": "registered_host",
                    },
                    "tokens_reservation": 0,
                    "seconds_reservation": 0,
                }
            )
            self.assertEqual("committed", receipt["status"], receipt)
            principal = replace(principal, execution_id=execution_id)
        return await self.state.call(name, args, principal, op)

    async def append(self, material, entry, who=None, op=None):
        return await self.call(
            "append", {"material": material, "entry": entry}, who, op
        )

    async def proposal(self, target="facts", change=None):
        change = change or {
            "action": "append",
            "entry": {
                "record_type": "node",
                "domain": {"statement": "2+2=4", "support_refs": []},
            },
        }
        domain = {"target_material": target, "action": change["action"]}
        if change.get("entry") or change.get("replacement"):
            domain["candidate"] = copy.deepcopy(
                change.get("entry") or change["replacement"]
            )
        if "id" in change:
            domain["target_ref"] = {"material": target, "id": change["id"]}
        if "status" in change:
            domain["requested_status"] = change["status"]
        if "reason" in change:
            domain["reason"] = change["reason"]
        result = await self.append("proposals", {"domain": domain})
        self.assertEqual(result["status"], "committed", result)
        return {"material": "proposals", "id": result["result"]["record_ids"][0]}

    def fact_entry(self, proposal_ref):
        record = self.store.get_record(proposal_ref["material"], proposal_ref["id"])
        entry = copy.deepcopy(record["domain"]["candidate"])
        entry["domain"]["proposal_ref"] = proposal_ref
        return entry

    async def test_candidate_append_does_not_grant_fact_or_decision_write(self):
        entry = {
            "record_type": "node",
            "domain": {"statement": "2+2=4", "support_refs": []},
        }
        denied = await self.append("facts", entry)
        self.assertEqual(denied["status"], "rejected")
        ref = await self.proposal()
        self.assertEqual(self.store.list_records("facts"), [])
        record = (await self.call("get", ref))["record"]
        self.assertEqual("pending", record["status"])
        self.assertEqual(entry, record["domain"]["candidate"])
        decision = await self.call(
            "set_status",
            {
                **ref,
                "status": "accepted",
                "reason": "self approval",
                "evidence_refs": [ref],
            },
        )
        self.assertEqual("permission_denied", decision["error"]["code"])
        forged = await self.append(
            "proposals", {"domain": record["domain"], "status": "accepted"}
        )
        self.assertEqual("invalid_status", forged["error"]["code"])
        rewritten = await self.call(
            "replace", {**ref, "replacement": {"domain": record["domain"]}}
        )
        self.assertEqual("permission_denied", rewritten["error"]["code"])

    async def test_record_provenance_is_derived_from_trusted_identity(self):
        from cordate.state.permissions import Permissions

        ref = await self.proposal()
        record = (await self.call("get", ref))["record"]
        self.assertEqual(
            {
                "kind": "instance",
                "id": "researcher-1",
                "role_id": "researcher",
                "node_id": "a",
            },
            record["author"],
        )
        acl = Permissions(self.state, self.researcher)
        self.assertTrue(acl.own(record))
        forged = await self.append(
            "working_notes",
            {
                "record_type": "item",
                "domain": {"text": "ordinary note"},
                "author": {
                    "kind": "instance",
                    "id": "reviewer-1",
                    "role_id": "reviewer",
                },
            },
        )
        self.assertEqual("rejected", forged["status"])
        self.assertEqual("invalid_record", forged["error"]["code"])

    async def test_review_is_two_native_writes_with_operation_idempotence(self):
        ref = await self.proposal()
        args = {"material": "facts", "entry": self.fact_entry(ref)}
        first = await self.call("append", args, self.reviewer, "same-operation")
        again = await self.call("append", args, self.reviewer, "same-operation")
        self.assertEqual("committed", first["status"], first)
        self.assertEqual(first, again)
        self.assertEqual(len(self.store.list_records("facts")), 1)
        # A committed fact survives interruption before a separate status write.
        self.assertEqual(
            "pending", self.store.get_record("proposals", ref["id"])["status"]
        )
        fact = {"material": "facts", "id": first["result"]["record_ids"][0]}
        done = await self.call(
            "set_status",
            {
                **ref,
                "status": "accepted",
                "reason": "Checked the candidate proof",
                "evidence_refs": [fact],
            },
            self.reviewer,
        )
        self.assertEqual("committed", done["status"], done)
        self.assertEqual(
            [fact],
            self.store.get_record("proposals", ref["id"])["status_note"][
                "evidence_refs"
            ],
        )
        self.assertEqual(
            ref, self.store.get_record("facts", fact["id"])["domain"]["proposal_ref"]
        )

    async def test_model_restricted_writer_cannot_bypass_execution_admission(self):
        ref = await self.proposal()
        receipt = await self.state.call(
            "state.append",
            {"material": "facts", "entry": self.fact_entry(ref)},
            self.reviewer,
        )
        self.assertEqual("rejected", receipt["status"], receipt)
        self.assertEqual("execution_required", receipt["error"]["code"])
        self.assertEqual([], self.store.list_records("facts"))
        self.assertEqual({}, (await self.state.control_snapshot())["executions"])

    async def test_configured_status_requires_reason_and_valid_evidence(self):
        ref = await self.proposal()
        for extra, error in [
            ({"evidence_refs": [ref]}, "invalid_status"),
            ({"reason": "Checked", "evidence_refs": []}, "invalid_status"),
            (
                {
                    "reason": "Checked",
                    "evidence_refs": [{"material": "facts", "id": "missing"}],
                },
                "invalid_reference",
            ),
        ]:
            with self.subTest(extra=extra):
                result = await self.call(
                    "set_status", {**ref, "status": "accepted", **extra}, self.reviewer
                )
                self.assertEqual(error, result["error"]["code"], result)
        self.assertEqual(
            "pending", self.store.get_record("proposals", ref["id"])["status"]
        )

    async def test_removed_submission_interfaces_and_arguments_are_rejected(self):
        from cordate.state.permissions import Permissions

        for principal in (self.researcher, self.admin):
            with self.assertRaises(ResearchError) as permission:
                Permissions(self.state, principal).specs("propose", "facts")
            self.assertEqual("invalid_permission", permission.exception.code)
        with self.assertRaises(ResearchError) as unknown:
            await self.call(
                "state.propose",
                {
                    "material": "facts",
                    "change": {"action": "append", "entry": {"domain": {}}},
                },
            )
        self.assertEqual("unknown_tool", unknown.exception.code)
        ref = await self.proposal()
        calls = [
            (
                "append",
                {
                    "material": "facts",
                    "entry": self.fact_entry(ref),
                    "source_proposal": ref,
                },
            ),
            ("set_status", {**ref, "status": "accepted", "result_refs": []}),
            ("set_status", {**ref, "status": "rejected", "feedback_refs": []}),
            ("replace", {**ref, "replacement": {"domain": {}}, "source_proposal": ref}),
            ("invalidate", {**ref, "source_proposal": ref}),
        ]
        for action, args in calls:
            with self.subTest(action=action, args=args):
                with self.assertRaises(ResearchError) as invalid:
                    await self.call(action, args, self.reviewer)
                self.assertEqual("invalid_arguments", invalid.exception.code)
        old_record = await self.append(
            "proposals",
            {
                "domain": {"target_material": "facts", "action": "append"},
                "proposal": {"change": {}},
            },
        )
        self.assertEqual("invalid_record", old_record["error"]["code"])

    async def test_rejection_is_status_and_evidence_on_original_candidate(self):
        ref = await self.proposal()
        response = await self.append(
            "review_feedback",
            {
                "domain": {
                    "proposal_ref": ref,
                    "outcome": "rejected",
                    "reason": "Needs a proof",
                }
            },
            self.reviewer,
        )
        feedback = {
            "material": "review_feedback",
            "id": response["result"]["record_ids"][0],
        }
        rejected = await self.call(
            "set_status",
            {
                **ref,
                "status": "rejected",
                "reason": "Needs a proof",
                "evidence_refs": [feedback],
            },
            self.reviewer,
        )
        self.assertEqual("committed", rejected["status"], rejected)
        own = (await self.call("get", ref))["record"]
        self.assertEqual("rejected", own["status"])
        self.assertEqual("Needs a proof", own["status_note"]["reason"])
        self.assertEqual([feedback], own["status_note"]["evidence_refs"])
        report = (await self.call("get", feedback))["record"]
        self.assertEqual(ref, report["domain"]["proposal_ref"])
        self.assertEqual([], self.store.list_records("facts"))

    async def test_ordinary_status_writes_check_owner_destination_evidence_and_optional_expected_status(self):
        ref = await self.proposal()
        other = replace(self.researcher, instance_id="other-researcher")
        denied = await self.call("set_status", {**ref, "status": "withdrawn"}, other)
        self.assertEqual("not_found_or_not_visible", denied["error"]["code"])
        withdrawn = await self.call("set_status", {**ref, "status": "withdrawn"})
        self.assertEqual("committed", withdrawn["status"], withdrawn)
        verdict = {**ref, "status": "accepted", "reason": "Reviewed after withdrawal", "evidence_refs": [ref]}
        stale = await self.call("set_status", {**verdict, "expected_status": "pending"}, self.reviewer)
        self.assertEqual("conflict", stale["error"]["code"])
        denied = await self.call("set_status", verdict, self.researcher)
        self.assertEqual("permission_denied", denied["error"]["code"])
        missing = await self.call("set_status", {**verdict, "evidence_refs":[]}, self.reviewer)
        self.assertEqual("invalid_status", missing["error"]["code"])
        allowed = await self.call("set_status", verdict, self.reviewer)
        self.assertEqual("committed", allowed["status"], allowed)
        unknown = await self.call("set_status", {**ref, "status":"undeclared"}, self.reviewer)
        self.assertEqual("invalid_status", unknown["error"]["code"])

    async def test_private_owner_and_shared_reference_isolation(self):
        response = await self.append("working_notes", {"domain": {"content": "secret"}})
        rid = response["result"]["record_ids"][0]
        other = replace(self.researcher, instance_id="researcher-2")
        self.assertEqual(
            (await self.call("query", {"material": "working_notes"}, other))["items"],
            [],
        )
        with self.assertRaises(ResearchError):
            await self.call("get", {"material": "working_notes", "id": rid}, other)
        result = await self.append(
            "discussion",
            {
                "domain": {
                    "contribution": "publish",
                    "evidence_refs": [{"material": "working_notes", "id": rid}],
                }
            },
        )
        self.assertEqual(result["error"]["code"], "private_reference")
        self.assertEqual(self.store.snapshot()["records"], [])

    async def test_field_selection_and_empty_restriction(self):
        response = await self.append(
            "discussion", {"domain": {"contribution": "readable", "evidence_refs": []}}
        )
        rid = response["result"]["record_ids"][0]
        selected = replace(
            self.researcher,
            selected_materials=[
                {
                    "material": "discussion",
                    "id": rid,
                    "fields": ["id", "domain.contribution"],
                }
            ],
        )
        result = await self.call("get", {"material": "discussion", "id": rid}, selected)
        self.assertEqual(
            result["record"], {"id": rid, "domain": {"contribution": "readable"}}
        )
        with self.assertRaises(ResearchError):
            await self.call(
                "get",
                {"material": "discussion", "id": rid, "fields": ["author"]},
                selected,
            )
        denied = replace(self.researcher, permission_layers=({},))
        with self.assertRaises(ResearchError):
            await self.call("query", {"material": "discussion"}, denied)
        write = await self.append(
            "discussion", {"domain": {"contribution": "denied"}}, denied
        )
        self.assertEqual(write["status"], "rejected")

    async def test_replaying_a_page_reuses_its_next_cursor(self):
        for i in range(4):
            await self.append("discussion", {"domain":{"contribution":str(i)}})
        args = {"material":"discussion","limit":1}
        first = await self.call("query",args)
        page = {**args, "cursor":first["next_cursor"]}
        second = await self.call("query",page)
        again = await self.call("query",page)
        self.assertEqual(second,again)
        self.assertEqual(2,len(self.store.list_local("query_cursors")))
        self.assertEqual(3,self.store.db.execute("SELECT count(*) FROM query_rows").fetchone()[0])

    async def test_idle_node_discards_only_expired_query_snapshots(self):
        for i in range(4):
            await self.append("discussion", {"domain":{"contribution":str(i)}})
        args = {"material":"discussion","limit":1}
        live = await self.call("query",args)
        expired = await self.call("query",args)
        cursor = expired["next_cursor"]
        saved = self.store.get_local("query_cursors",cursor)
        self.store.put_local("query_cursors",cursor,{**saved,"expires":0})
        self.store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.store.checkpoint_idle()
        self.assertIsNone(self.store.get_local("query_cursors",cursor))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM query_rows WHERE snapshot=?", (saved["snapshot"],)).fetchone())
        self.assertEqual(1,len((await self.call("query",{**args,"cursor":live["next_cursor"]}))["items"]))

    async def test_cursor_binds_snapshot_and_identity(self):
        for i in range(3):
            await self.append("discussion", {"domain": {"contribution": str(i)}})
        args = {
            "material": "discussion",
            "limit": 1,
            "filter": {},
            "order_by": [{"field": "id", "direction": "asc"}],
        }
        first = await self.call("query", args)
        cursor = first["next_cursor"]
        self.assertTrue(cursor)
        await self.append("discussion", {"domain": {"contribution": "later"}})
        second = await self.call("query", {**args, "cursor": cursor})
        self.assertEqual(len(second["items"]), 1)
        with self.assertRaises(ResearchError):
            await self.call(
                "query",
                {**args, "cursor": cursor},
                replace(self.researcher, instance_id="other"),
            )

    async def test_atomic_replace_and_idempotence(self):
        response = await self.append("working_notes", {"domain": {"content": "old"}})
        old = response["result"]["record_ids"][0]
        args = {
            "material": "working_notes",
            "id": old,
            "replacement": {"domain": {"content": "new"}},
        }
        result = await self.call("replace", args, op="replace-once")
        again = await self.call("replace", args, op="replace-once")
        self.assertEqual(result, again)
        records = self.store.list_records("working_notes", self.researcher.instance_id)
        self.assertEqual(len(records), 2)
        self.assertEqual(sum(r["record_state"] == "void" for r in records), 1)
        self.assertEqual(
            self.store.get_record("working_notes", old, self.researcher.instance_id)[
                "replaced_by"
            ]["id"],
            result["result"]["record_ids"][0],
        )

    def test_import_collects_full_content_refs_in_staging_only(self):
        sha = "a"*64
        first = {"sha256":sha,"size":8,"mime_type":"text/plain"}
        different_mime = {**first,"mime_type":"application/octet-stream"}
        different_size = {**first,"size":9}
        different_large_sizes = [{**first,"size":size} for size in (2**63,2**63+1)]
        incomplete = {"size":8}
        malformed = {**first,"unexpected":True}
        boolean_size = {**first,"size":True}
        with self.store.transaction():
            for i, ref in enumerate((first,dict(reversed(list(first.items()))),different_mime,different_size,
                                     *different_large_sizes,incomplete,malformed,boolean_size,None)):
                record = {"id":str(i),"record_type":"item","domain":{}}
                if ref is not None:
                    record["content_ref"] = ref
                self.store.put_record("notes","shared",record)
        root = Path(self.tmp.name)
        path = root/"refs.ndjson"
        self.store.export_checkpoint(path)
        target = SQLiteStore(root/"refs.sqlite")
        try:
            target.import_checkpoint(path)
            refs = [json.loads(row[0]) for row in target.db.execute("SELECT ref FROM temp.checkpoint_content_refs")]
            self.assertCountEqual([first,different_size,*different_large_sizes,incomplete,malformed,boolean_size],refs)
            self.assertIsNone(target.db.execute(
                "SELECT name FROM main.sqlite_master WHERE name='checkpoint_content_refs'").fetchone())
            self.assertEqual(self.store.shared_digest(),target.shared_digest())
        finally:
            target.close()

    def test_local_observation_selection_probes_the_smaller_key_set(self):
        store = self.store
        with store.transaction():
            for i in range(8000):
                store.put_local("old-routes",f"member-{i}",{"observation":i})
            store.put_local("rare-uids","member-7","one")
        many = {f"member-{i}" for i in range(12000)}
        store.db.set_progress_handler(lambda:1,500)
        try:
            self.assertEqual({"member-7":{"observation":7}},store.local_for_keys("old-routes",{"member-7"}))
            self.assertEqual({"member-7":"one"},store.local_for_keys("rare-uids",many))
            self.assertEqual({},store.local_for_keys("empty-observations",many))
        finally:
            store.db.set_progress_handler(None,0)

    def test_shared_checkpoint_work_does_not_grow_with_unrelated_private_history(self):
        root = Path(self.tmp.name)
        source = self.store
        source.put_record("discussion", "shared", {"id":"public"})
        # Legacy control commands can have no owner field.
        source.register_operation("public", {"kind":"control"})
        source.save_receipt("public", {"operation_id":"public", "status":"committed"})
        first = root/"before.ndjson"
        source.export_checkpoint(first)
        stage = SQLiteStore(root/"stage.sqlite")
        self.addCleanup(stage.close)
        stage.import_checkpoint(first)

        # Upgrade an existing store, including a pending shared request and both private scopes.
        source.db.execute("DROP INDEX shared_record_order")
        source.db.execute("DROP INDEX shared_final_receipts")
        source.register_operation("pending", {"owner":"shared"})
        with source.transaction():
            for i in range(1600):
                key = f"local-{i}"
                owner = "node:a" if i % 2 else "researcher-1"
                source.put_record("notes",owner,{"id":key})
                source.register_operation(key,{"owner":owner,"record_id":key})
                source.save_receipt(key,{"operation_id":key,"status":"committed"})
        reopened = SQLiteStore(source.path)
        self.addCleanup(reopened.close)
        after = root/"after.ndjson"
        ticks = []
        reopened.db.set_progress_handler(lambda: ticks.append(True) or 0,100)
        try:
            reopened.export_checkpoint(after)
            self.assertFalse(reopened.has_multiple_shared_receipts())
            reopened.install_staged_store(stage.path)
        finally:
            reopened.db.set_progress_handler(None,0)
        self.assertLess(len(ticks),70)
        self.assertEqual(first.read_bytes(),after.read_bytes())
        self.assertIsNotNone(reopened.operation("pending"))
        self.assertIsNone(reopened.operation_receipt("pending"))
        self.assertEqual("committed",reopened.operation_receipt("local-1599")["status"])
        self.assertEqual(1600,reopened.db.execute("SELECT count(*) FROM records WHERE material='notes'").fetchone()[0])
        self.assertEqual(source.shared_digest(),stage.shared_digest())
        stage.register_operation("local-1599",{"owner":"shared","record_id":"collision"})
        stage.save_receipt("local-1599",{"operation_id":"local-1599","status":"committed"})
        with self.assertRaisesRegex(ResearchError,"conflicts with local operation evidence"):
            reopened.install_staged_store(stage.path)
        self.assertEqual("node:a",reopened.operation("local-1599")["command"]["owner"])

    def test_checkpoint_receipt_comparison_preserves_json_types_and_ignores_object_key_order(self):
        stage = SQLiteStore(Path(self.tmp.name)/"incoming.sqlite")
        self.addCleanup(stage.close)
        command = {"owner":"shared","record_id":"observation"}
        receipt = {"operation_id":"observation","status":"committed","result":{"values":[True,0]}}
        for store in (self.store,stage):
            store.register_operation("observation", command)
            store.save_receipt("observation",receipt)
        stage.put_record("notes","shared",{"id":"incoming"})
        local_receipt = json.dumps(receipt)
        installers = (lambda: self.store.install_staged_store(stage.path),
                      lambda: self.store.install_snapshot(stage.snapshot()))
        for install in installers:
            self.store.db.execute("UPDATE operations SET receipt=? WHERE id='observation'",(local_receipt,))
            for values in ([1,0],[True,False]):
                stage.save_receipt("observation",{**receipt,"result":{"values":values}})
                with self.assertRaisesRegex(ResearchError,"Conflicting final operation receipt"):
                    install()
                self.assertEqual(local_receipt,self.store.db.execute(
                    "SELECT receipt FROM operations WHERE id='observation'").fetchone()[0])
                self.assertFalse(self.store.list_records("notes"))
            stage.save_receipt("observation", receipt)
        for install in installers:
            reordered = json.dumps(dict(reversed(list(receipt.items()))), indent=2)
            self.store.db.execute("UPDATE operations SET receipt=? WHERE id='observation'",(reordered,))
            install()
            self.assertEqual(receipt,self.store.operation_receipt("observation"))
            self.assertEqual(["incoming"],[row["id"] for row in self.store.list_records("notes")])

    def test_import_rejects_mistyped_operation_ids_before_sqlite_coerces_them(self):
        self.store.register_operation("1",{"owner":"shared"})
        self.store.save_receipt("1",{"operation_id":"1","status":"committed"})
        path = Path(self.tmp.name)/"receipt.ndjson"
        self.store.export_checkpoint(path)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        row = next(item["row"] for item in rows if item.get("table") == "operations")
        stage = SQLiteStore(Path(self.tmp.name)/"receipt.sqlite")
        self.addCleanup(stage.close)
        for key, payload in ((1,{"operation_id":1,"status":"committed"}),("1",None),("1",["1"])):
            row.update(id=key,receipt=json.dumps(payload))
            path.write_text("".join(json.dumps(item)+"\n" for item in rows))
            with self.assertRaises(ResearchError) as rejected:
                stage.import_checkpoint(path)
            self.assertEqual("invalid_checkpoint",rejected.exception.code)
            self.assertIsNone(stage.operation("1"))
            self.assertFalse(stage.has_misbound_receipts())
        self.store.db.execute("UPDATE operations SET receipt='null' WHERE id='1'")
        self.assertTrue(self.store.has_misbound_receipts())
        with self.assertRaises(ResearchError) as mismatch:
            self.store.operation_receipt("1")
        self.assertEqual("receipt_mismatch",mismatch.exception.code)

    def test_explicit_checkpoint_sees_its_callers_transaction(self):
        path=Path(self.tmp.name)/"local.ndjson"
        with self.store.transaction():
            self.store.put_shared("in-progress",{"step":1})
            self.store.export_checkpoint(path)
        target=SQLiteStore(Path(self.tmp.name)/"reader.sqlite")
        try:
            target.import_checkpoint(path)
            self.assertEqual({"step":1},target.get_shared("in-progress"))
        finally:
            target.close()

    async def test_control_history_larger_than_checkpoint_row_round_trips(self):
        header=self.store.get_shared("control")
        header["executions"] = {str(i):{"execution_id":str(i),"instance_id":"old","finished":True,
                                "note":"x"*4096} for i in range(2100)}
        header["trigger_events"]["event"]={"roles":{"worker":1},"closed":{"worker:0":{"attempt":0}}}
        header["trigger_sources"]["source"]="event"
        self.store.put_shared("control",header)
        with self.assertRaises(ResearchError) as too_large:
            self.store.export_checkpoint(Path(self.tmp.name)/"old.ndjson")
        self.assertEqual("checkpoint_row_too_large",too_large.exception.code)
        restored=StateService(self.config,self.store)
        self.assertEqual({},self.store.get_shared("control")["executions"])
        self.assertEqual([], list(restored._control()["trigger_events"].pending_events("worker")))
        command={"kind":"admit","execution_id":"live","instance_id":"new","role_id":"reviewer","node_id":"a",
                 "owner":"local","tokens_reservation":12,"model_admission":{
                 "model":"test-model","source":"test-controller","selection":"registered_host"}}
        self.assertEqual("committed",(await restored.submit_control_change(command))["status"])
        path=Path(self.tmp.name)/"new.ndjson"
        restored.store.export_checkpoint(path)
        self.assertGreater(path.stat().st_size,8*1024*1024)
        with path.open("rb") as stream:
            self.assertLess(max(map(len,stream)),8192)
        other=SQLiteStore(Path(self.tmp.name)/"import.sqlite")
        try:
            other.import_checkpoint(path)
            reader=StateService(self.config,other)
            self.assertEqual(self.store.shared_digest(),other.shared_digest())
            self.assertEqual(2101, len((await reader.control_snapshot("executions"))["executions"]))
            self.assertEqual(12,(await reader.control_snapshot("budget"))["budget"]["reserved_tokens"])
            self.assertEqual("event",reader._control()["trigger_sources"]["source"])
        finally:
            other.close()

    async def test_admission_claim_slot_budget_and_unique_execution(self):
        command = {
            "kind": "admit",
            "model_admission": {
                "model": "test-model",
                "source": "test-controller",
                "selection": "registered_host",
            },
            "execution_id": "ex1",
            "instance_id": "reviewer1",
            "node_id": "a",
            "role_id": "reviewer",
            "owner": "local",
            "tokens_reservation": 600,
            "seconds_reservation": 30,
        }
        first = await self.state.submit_control_change(command, "admit1")
        self.assertEqual(first["status"], "committed", first)
        same = await self.state.submit_control_change(command, "admit2")
        self.assertEqual(same["status"], "committed")
        conflict = await self.state.submit_control_change(
            {**command, "execution_id": "ex2"}
        )
        self.assertEqual(conflict["error"]["code"], "execution_conflict")
        slot = await self.state.submit_control_change(
            {
                **command,
                "execution_id": "ex3",
                "instance_id": "reviewer2",
                "tokens_reservation": 1,
            }
        )
        self.assertEqual(slot["error"]["code"], "role_busy")
        settled = await self.state.submit_control_change(
            {
                "kind": "settle",
                "execution_id": "ex1",
                "report_seq": 1,
                "usage": {"tokens": 1200, "execution_seconds": 20},
                "finished": True,
                "release_slot": True,
            }
        )
        self.assertEqual(settled["status"], "committed")
        snap = await self.state.control_snapshot()
        self.assertEqual(snap["budget"]["used_tokens"], 1200)
        self.assertEqual(snap["budget"]["reserved_tokens"], 0)
        self.assertEqual(snap["project"]["status"], "budget_exhausted")
        await self.state.submit_control_change(
            {"kind": "set_limits", "token_limit": 2000}
        )
        self.assertEqual(
            (await self.state.control_snapshot())["project"]["status"], "running"
        )

    async def test_completion_request_is_an_ordinary_list_record_without_a_fact(self):
        task = await self.append(
            "tasks",
            {
                "domain": {
                    "task_kind": "project_completion",
                    "goal": "Negative results justify stopping",
                }
            },
            self.admin,
        )
        rid = task["result"]["record_ids"][0]
        ref = await self.proposal(
            "tasks", {"action": "set_status", "id": rid, "status": "done"}
        )
        candidate = (await self.call("get", ref))["record"]
        self.assertEqual(
            {"material": "tasks", "id": rid}, candidate["domain"]["target_ref"]
        )
        effect = await self.call(
            "set_status",
            {
                "material": "tasks",
                "id": rid,
                "status": "done",
                "reason": "The requested completion criteria are met",
                "evidence_refs": [ref],
            },
            self.reviewer,
        )
        self.assertEqual("committed", effect["status"], effect)
        self.assertTrue(self.state.project_complete())
        self.assertEqual([], self.store.list_records("facts"))
        self.assertEqual("reviewer", self.state.status_writer("tasks", rid)["role_id"])
        done = await self.call(
            "set_status",
            {
                **ref,
                "status": "accepted",
                "reason": "Completion recorded",
                "evidence_refs": [{"material": "tasks", "id": rid}],
            },
            self.reviewer,
        )
        self.assertEqual("committed", done["status"], done)

    async def test_selected_export_preserves_order_across_batches_and_ignores_other_records(self):
        with self.store.transaction():
            for i in range(270):
                self.store.put_record("discussion","shared",{"id":f"k{i:03}","record_type":"entry",
                                      "record_state":"active","domain":{"contribution":str(i)}})
        selection = [f"k{i:03}" for i in range(269,0,-1)] + ["absent", "k010"]
        exported = await self.call("export",{"material":"discussion","selection":selection,"fields":["id"]})
        sha = exported["content_ref"]["sha256"]
        self.store.put_record("discussion","shared",{"id":"k000","domain":{"contribution":"unselected change"}})
        rows = json.loads(self.state.read_export(sha,self.researcher))["items"]
        self.assertEqual([f"k{i:03}" for i in range(1,270)],[r["id"] for r in rows])

    async def test_export_requires_explicit_permission(self):
        await self.append("discussion", {"domain": {"contribution": "export me"}})
        result = await self.call("export", {"material": "discussion"})
        content = self.state.read_export(
            result["content_ref"]["sha256"], self.researcher
        )
        self.assertEqual(
            json.loads(content)["items"][0]["domain"]["contribution"], "export me"
        )
        with self.assertRaises(ResearchError):
            await self.call("export", {"material": "tasks"})

    async def test_failure_applying_effects_rolls_back_and_can_retry(self):
        from unittest.mock import patch
        apply = self.state.apply_effects
        def fail_after_write(effects):
            apply(effects)
            raise ResearchError("storage_interrupted", "injected after material write")
        args = {"material":"discussion","entry":{"domain":{"contribution":"one result"}}}
        with patch.object(self.state, "apply_effects", side_effect=fail_after_write):
            with self.assertRaises(ResearchError):
                await self.call("append", args, op="retry-write")
        self.assertEqual([], self.store.list_records("discussion"))
        self.assertEqual("committed", (await self.call("append", args, op="retry-write"))["status"])
        self.assertEqual(1, len(self.store.list_records("discussion")))

    async def test_failed_commit_releases_transaction_for_retry(self):
        db = self.store.db
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("CREATE TABLE parent_row(id INTEGER PRIMARY KEY)")
        db.execute("CREATE TABLE child_row(id INTEGER REFERENCES parent_row(id) DEFERRABLE INITIALLY DEFERRED)")
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store.transaction():
                db.execute("INSERT INTO child_row VALUES(1)")
        with self.store.transaction():
            db.execute("INSERT INTO parent_row VALUES(2)")
            db.execute("INSERT INTO child_row VALUES(2)")
        self.assertEqual([2], [row[0] for row in db.execute("SELECT id FROM child_row")])

    async def test_reading_an_old_export_does_not_publish_another_copy(self):
        await self.append("discussion", {"domain": {"contribution": "first"}})
        ref = (await self.call("export", {"material": "discussion"}))["content_ref"]
        sha = ref["sha256"]
        path = self.store.content_dir / sha
        original = path.read_bytes()
        path.write_bytes(b"interrupted local copy")
        self.assertEqual(original, self.state.read_export(sha, self.researcher))
        owners = access_rows(self.store)
        exports = self.store.list_local("exports")
        files = set(self.store.content_dir.iterdir())
        await self.append("discussion", {"domain": {"contribution": "second"}})
        with self.assertRaises(ResearchError) as expired:
            self.state.read_export(sha, self.researcher)
        self.assertEqual("export_expired", expired.exception.code)
        self.assertEqual(files, set(self.store.content_dir.iterdir()))
        self.assertEqual(owners, access_rows(self.store))
        self.assertEqual(exports, self.store.list_local("exports"))

    async def test_checkpoint_duplicate_after_null_rolls_back_staging(self):
        path = Path(self.tmp.name) / "duplicate.ndjson"
        entries = [{"format":"cordate-checkpoint/1"},
                   {"table":"shared","key":"node_policy:peer","value":None},
                   {"table":"shared","key":"node_policy:peer","value":{}}]
        path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
        other = SQLiteStore(Path(self.tmp.name) / "staging.sqlite")
        try:
            old_digest = other.shared_digest()
            with self.assertRaises(ResearchError) as rejected:
                other.import_checkpoint(path)
            self.assertEqual("invalid_checkpoint", rejected.exception.code)
            self.assertEqual(old_digest, other.shared_digest())
            self.assertFalse(other.db.execute("SELECT 1 FROM shared").fetchone())
        finally:
            other.close()

    async def test_stream_checkpoint_keeps_local_and_private(self):
        await self.append("discussion", {"domain": {"contribution": "shared"}})
        await self.append("working_notes", {"domain": {"content": "private"}})
        self.store.put_local("runtime", "execution", {"secret": "local"})
        path = Path(self.tmp.name) / "checkpoint.ndjson"
        self.store.export_checkpoint(path)
        text = path.read_text()
        self.assertNotIn("private", text)
        self.assertNotIn("secret", text)
        other = SQLiteStore(Path(self.tmp.name) / "other.sqlite")
        try:
            other.import_checkpoint(path)
            self.assertEqual(other.shared_digest(), self.store.shared_digest())
            self.store.install_staged_store(other.path)
            self.assertIsNotNone(self.store.get_local("runtime", "execution"))
            self.assertEqual(
                len(
                    self.store.list_records(
                        "working_notes", self.researcher.instance_id
                    )
                ),
                1,
            )
        finally:
            other.close()

    def test_completion_finds_authorized_writer_after_first_thousand_matches(self):
        self.config.project["completion"] = {"material":"tasks", "where":{"status":"done"},
                                             "writer_roles":["reviewer"]}
        def finished(key, role):
            return {"id":key,"status":"done","_status_writer":{"role_id":role}}
        with self.store.transaction():
            for i in range(1000):
                self.store.put_record("tasks","shared",finished(f"a{i:04}", "other"))
        self.assertFalse(self.state.project_complete())
        self.store.put_record("tasks","shared",finished("z-final","reviewer"))
        self.assertTrue(self.state.project_complete())

    async def test_redelivery_uses_the_initial_revision_without_loading_the_body_during_preparation(self):
        from unittest.mock import AsyncMock, patch
        created = await self.append("conjectures", {"domain":{"statement":"x" * 200000,"assumptions":[]}})
        rid = created["result"]["record_ids"][0]
        ref = {"material":"conjectures", "id":rid}
        args = {**ref, "patch":{"domain":{"assumptions":["finite"]}}}
        with (patch.object(self.state.committer,"submit",AsyncMock(return_value={"status":"unknown"})),
              patch.object(self.store,"get_record",wraps=self.store.get_record) as read_body):
            result = await self.call("replace", args, self.admin, "pending-edit")
            self.assertEqual("unknown", result["status"])
            self.assertFalse(any(call.args[:2] == ("conjectures",rid) for call in read_body.call_args_list))
        original = self.store.operation("pending-edit")["command"]
        self.assertEqual(1, original["expected_revision"])
        await self.call("set_status", {**ref,"status":"confirmed"}, self.reviewer)
        replay = await self.call("replace", args, self.admin, "pending-edit")
        self.assertEqual(("rejected","conflict"), (replay["status"],replay["error"]["code"]))
        self.assertEqual(original, self.store.operation("pending-edit")["command"])
        self.assertEqual("active", self.store.get_record("conjectures",rid)["record_state"])

    async def test_review_after_read_preserves_old_record_when_guarded_patch_is_retried(self):
        created = await self.append("conjectures", {"domain":{"statement":"original","assumptions":["finite"]}})
        rid = created["result"]["record_ids"][0]
        ref = {"material":"conjectures", "id":rid}
        read = await self.call("get", {**ref, "fields":["domain.statement"], "include_revision":True}, self.admin)
        self.assertEqual({"domain":{"statement":"original"}}, read["record"])
        self.assertEqual(1, read["revision"])
        self.assertNotIn("revision", await self.call("get", ref, self.admin))
        with self.assertRaises(ResearchError):
            await self.call("get", {**ref, "include_revision":True}, self.researcher)
        changed = await self.call("set_status", {**ref,"status":"confirmed"}, self.reviewer)
        self.assertEqual("committed", changed["status"])
        patch = {**ref, "expected_revision":read["revision"], "patch":{"domain":{"statement":"corrected"}}}
        conflict = await self.call("replace", patch, self.admin, "stale-patch")
        self.assertEqual(("rejected","conflict"), (conflict["status"],conflict["error"]["code"]))
        full = await self.call("replace", {**ref, "expected_revision":read["revision"],
                              "replacement":{"domain":{"statement":"rewritten","assumptions":[]}}}, self.admin)
        self.assertEqual(("rejected","conflict"), (full["status"],full["error"]["code"]))
        for invalid in (True, 0, -1, "1"):
            with self.assertRaises(ResearchError):
                await self.call("replace", {**patch, "expected_revision":invalid}, self.admin)
        self.assertEqual(conflict, await self.call("replace", patch, self.admin, "stale-patch"))
        self.assertEqual("confirmed", self.store.get_record("conjectures",rid)["status"])
        version = (await self.call("get", {**ref,"include_revision":True},self.admin))["revision"]
        self.assertGreater(version, read["revision"])
        patch["expected_revision"] = version
        with self.assertRaises(ResearchError) as different:
            await self.call("replace", patch, self.admin, "stale-patch")
        self.assertEqual("operation_conflict", different.exception.code)
        receipt = await self.call("replace", patch, self.admin, "reviewed-patch")
        self.assertEqual("committed", receipt["status"])
        self.assertEqual(receipt, await self.call("replace", patch, self.admin, "reviewed-patch"))
        new = self.store.get_record("conjectures", receipt["result"]["record_ids"][0])
        self.assertEqual({"statement":"corrected","assumptions":["finite"]}, new["domain"])
        self.assertEqual(rid, new["replaces"]["id"])
        self.assertEqual("void", self.store.get_record("conjectures",rid)["record_state"])
        self.assertEqual(2, len(self.store.list_records("conjectures")))
        cmd = self.store.operation("reviewed-patch")["command"]
        self.assertEqual(version, cmd["expected_revision"])
        self.assertNotIn("expected_revision", cmd["args"])

    async def test_patch_keeps_large_integer_measurements_and_uses_exact_paged_order(self):
        material = "discussion"
        self.config.states[material]["domain_fields"].update({
            "count":{"type":"number","description":"Exact count"},
            "coordinates":{"type":"object","description":"Chart and precision"}})
        from unittest.mock import patch
        coords = {"chart":{"unit":"cm","origin":[0,1]},"literal.with.dots":"kept"}
        values = sorted([-(10**400),-(10**100+1),-(10**100),-(2**63)-1,-(2**63),-1,0,1,
                         4503599627370495.5,4503599627370495,-4503599627370495.5,-4503599627370495,
                         2**63-1,2**63,10**70,10**70+1,10**100,float(10**100),10**400])
        for i,n in enumerate(reversed(values)):
            with patch("cordate.state.api.new_id",return_value=f"entry-{i:02}"):
                added = await self.state.call("append",{"material":material,"entry":{"domain":{
                    "contribution":"evidence","count":n,"coordinates":coords}}}, self.admin,f"create-{i}")
            self.assertEqual("committed",added["status"],added)
        ref = {"material":material,"id":"entry-00"}
        update = {**ref,"expected_revision":1,"patch":{"domain":{"count":10**400+1}}}
        corrected = await self.state.call("replace",update,self.admin,"updated-count")
        self.assertEqual("committed",corrected["status"])
        self.assertEqual(corrected,await self.state.call("replace",update,self.admin,"updated-count"))
        rid, = corrected["result"]["record_ids"]
        record = (await self.state.call("get",{"material":material,"id":rid},self.admin))["record"]
        self.assertEqual(coords,record["domain"]["coordinates"])
        self.assertEqual(10**400+1,record["domain"]["count"])
        self.assertEqual("void",self.store.get_record(material,ref["id"])["record_state"])
        for reverse in (False,True):
            args = {"material":material,"limit":2,"sort":[{"field":"domain.count","direction":"desc" if reverse else "asc"}]}
            counts = []
            while True:
                page = await self.state.call("query",args,self.admin)
                counts.extend(item["domain"]["count"] for item in page["items"])
                if not page.get("next_cursor"):
                    break
                args["cursor"] = page["next_cursor"]
            self.assertEqual(sorted([*values[:-1],10**400+1],reverse=reverse),counts)
        # The fallback for SQLite versions before the -> JSON operator uses the same numeric order.
        with patch("cordate.state.store.sqlite3.sqlite_version_info",(3,37,0)):
            legacy = await self.state.call("query",{"material":material,"sort":"domain.count"},self.admin)
        self.assertEqual([*values[:-1],10**400+1],[item["domain"]["count"] for item in legacy["items"]])
        for bad in (float("nan"),float("inf"),"\ud800"):
            with self.assertRaises(ResearchError) as rejected:
                await self.state.call("replace",{"material":material,"id":rid,"patch":{"domain":{
                    "coordinates":{"measured":bad}}}},self.admin,"bad-observation")
            self.assertEqual("invalid_arguments",rejected.exception.code)
            self.assertIsNone(self.store.operation("bad-observation"))
        edit = await self.state.call("replace",{"material":material,"id":rid,"patch":{"domain":{
            "coordinates":{"chart":{"unit":"m"}}}}},self.admin,"new-chart")
        successor = self.store.get_record(material,edit["result"]["record_ids"][0])["domain"]
        self.assertEqual({"chart":{"unit":"m"}},successor["coordinates"])
        self.assertEqual(10**400+1,successor["count"])

    async def test_correction_reuses_readable_attachment_without_scanning_unrelated_records(self):
        material = "discussion"
        grants = self.config.characters["researcher"]["permissions"]
        grants["read"][material] = {}
        grants["write"][material] = {"actions":["replace"],"fields":["domain.contribution"]}
        attachment = self.state.import_content(b"measurement notes","text/plain",self.admin)
        original = await self.state.call("append",{"material":material,"entry":{
            "domain":{"contribution":"before"},"content_ref":attachment}},self.admin)
        rid, = original["result"]["record_ids"]
        def lookup_steps():
            steps = []
            self.store.db.set_progress_handler(lambda:steps.append(1) or 0,100)
            try:
                self.state._content_authorized(attachment,self.state._guard(self.researcher))
            finally:
                self.store.db.set_progress_handler(None,0)
            return len(steps)
        before = lookup_steps()
        with self.store.transaction():
            for i in range(1400):
                self.store.put_record("other-material","shared",{"id":str(i),"record_state":"active","domain":{"text":"other"}})
        self.assertLessEqual(lookup_steps(),before+4)
        result = await self.state.call("replace",{"material":material,"id":rid,
            "patch":{"domain":{"contribution":"after"}}},self.researcher)
        self.assertEqual("committed",result["status"],result)
        new = self.store.get_record(material,result["result"]["record_ids"][0])
        self.assertEqual(attachment,new["content_ref"])
        self.assertEqual("after",new["domain"]["contribution"])
        self.assertEqual(rid,new["replaces"]["id"])

    async def test_partial_replace_preserves_fields_evidence_and_write_boundaries(self):
        created = await self.append("conjectures", {"domain":{"statement":"original","assumptions":["finite"]}})
        original = created["result"]["record_ids"][0]
        ref = {"material":"conjectures", "id":original}
        args = {**ref, "patch":{"domain":{"statement":"corrected"}}}
        denied = await self.call("replace", args, self.researcher)
        self.assertEqual("permission_denied", denied["error"]["code"])
        result = await self.call("replace", args, self.admin, "correct-1")
        self.assertEqual(result, await self.call("replace", args, self.admin, "correct-1"))
        old = self.store.get_record("conjectures",original)
        new = self.store.get_record("conjectures",result["result"]["record_ids"][0])
        self.assertEqual("original",old["domain"]["statement"])
        self.assertEqual("void",old["record_state"])
        self.assertEqual({"statement":"corrected","assumptions":["finite"]},new["domain"])
        self.assertEqual(ref,new["replaces"])
        self.assertEqual(new["created_at"],old["updated_at"])
        self.assertEqual(new["created_at"],new["updated_at"])
        with self.assertRaises(ResearchError):
            await self.call("replace",{**args, "replacement":{}},self.admin)
        with self.assertRaises(ResearchError):
            await self.call("replace",{**ref,"patch":{"author":{}}},self.admin)

    async def test_incremental_fingerprint_matches_rebuild_and_transaction_rollback(
        self,
    ):
        initial = self.store.shared_digest()
        await self.append(
            "working_notes", {"domain": {"content": "private fingerprint exclusion"}}
        )
        self.store.put_local("runtime", "private-report", {"tokens": 10})
        self.assertEqual(initial, self.store.shared_digest())
        record = await self.append(
            "conjectures",
            {
                "record_type": "node",
                "domain": {"statement": "n conjecture", "assumptions": []},
            },
        )
        rid = record["result"]["record_ids"][0]
        await self.call(
            "set_status",
            {"material": "conjectures", "id": rid, "status": "confirmed"},
            self.reviewer,
        )
        replacement = await self.call(
            "replace",
            {
                "material": "conjectures",
                "id": rid,
                "replacement": {
                    "domain": {"statement": "corrected", "assumptions": []}
                },
            },
            self.reviewer,
        )
        await self.call(
            "invalidate",
            {"material": "conjectures", "id": replacement["result"]["record_ids"][0]},
            self.reviewer,
        )
        await self.state.submit_control_change(
            {"kind": "set_limits", "token_limit": 5000}
        )
        expected = self.store.shared_digest()
        self.store.rebuild_fingerprint()
        self.assertEqual(expected, self.store.shared_digest())
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.store.put_shared("control-test", {"must": "roll back"})
                self.store.put_record(
                    "discussion",
                    "shared",
                    {"id": "temporary", "record_state": "active", "domain": {}},
                )
                self.assertNotEqual(self.store.shared_digest(), expected)
                raise RuntimeError("simulate a crash before commit")
        self.assertEqual(self.store.shared_digest(), expected)
        self.assertIsNone(self.store.get_record("discussion", "temporary"))
        self.store.rebuild_fingerprint()
        self.assertEqual(self.store.shared_digest(), expected)

    async def test_database_cannot_be_rebound_to_another_project(self):
        config = copy.deepcopy(self.config)
        config.project_id = "another-project"
        config.project["id"] = "another-project"
        with self.assertRaises(ResearchError) as wrong:
            StateService(config, self.store)
        self.assertEqual(wrong.exception.code, "wrong_project")
        with self.assertRaises(ResearchError):
            self.store.delete_private("shared")

    async def test_hidden_reference_is_not_disclosed_or_used_as_a_filter(self):
        ref = await self.proposal()
        applied = await self.append("facts", self.fact_entry(ref), self.reviewer)
        fid = applied["result"]["record_ids"][0]
        other = replace(self.researcher, instance_id="unrelated-researcher")
        record = (await self.call("get", {"material": "facts", "id": fid}, other))[
            "record"
        ]
        self.assertNotIn("proposal_ref", record["domain"])
        result = await self.call(
            "query",
            {"material": "facts", "filter": {"domain.proposal_ref.id": ref["id"]}},
            other,
        )
        self.assertEqual([], result["items"])

    async def test_budget_overrun_keeps_other_reservations_until_confirmed_settlement(
        self,
    ):
        base = {
            "kind": "admit",
            "model_admission": {
                "model": "test-model",
                "source": "test-controller",
                "selection": "registered_host",
            },
            "node_id": "a",
            "role_id": "researcher",
            "owner": "local",
            "seconds_reservation": 10,
        }
        await self.state.submit_control_change(
            {**base, "execution_id": "a", "instance_id": "a", "tokens_reservation": 100}
        )
        await self.state.submit_control_change(
            {**base, "execution_id": "b", "instance_id": "b", "tokens_reservation": 900}
        )
        await self.state.submit_control_change(
            {
                "kind": "settle",
                "execution_id": "a",
                "report_seq": 1,
                "usage": {"tokens": 200, "execution_seconds": 1},
                "finished": True,
            }
        )
        snapshot = await self.state.control_snapshot()
        self.assertEqual(snapshot["budget"]["reserved_tokens"], 900)
        self.assertEqual(snapshot["project"]["status"], "budget_exhausted")
        self.assertEqual(snapshot["executions"]["a"]["overrun_tokens"], 100)
        await self.state.submit_control_change(
            {"kind": "set_limits", "token_limit": 1050}
        )
        self.assertEqual(
            (await self.state.control_snapshot())["project"]["status"],
            "budget_exhausted",
        )
        await self.state.submit_control_change(
            {
                "kind": "settle",
                "execution_id": "b",
                "report_seq": 1,
                "usage": {"tokens": 0, "execution_seconds": 0},
                "finished": True,
            }
        )
        self.assertEqual(
            (await self.state.control_snapshot())["project"]["status"], "running"
        )


if __name__ == "__main__":
    unittest.main()
