"""Trigger occurrences, bounded inputs and finite shared dispatch slots."""

from __future__ import annotations

import asyncio
import copy
import json
import unittest
from unittest.mock import patch

from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.runtime import Runtime
from cordate.state import SQLiteStore, StateService
from cordate.tools import ToolRegistry


class TriggerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from test_runtime import RuntimeTests, CAPS

        self.f = RuntimeTests()
        self.caps = CAPS
        await self.f.asyncSetUp()
        await self.f.runtime.stop_instance(self.f.iid)

    async def asyncTearDown(self):
        await self.f.asyncTearDown()

    async def configure(self, roles=None, capacity=5, completion=None):
        from test_runtime import dump

        roles = roles or {"researcher": 1}
        self.f.project["triggers"] = {
            "pending_notes": {
                "material": "notes",
                "where": {"status": "pending"},
                "roles": roles,
            }
        }
        group = self.f.project["deployment"]["instance_groups"]["workers"]
        group.pop("count", None)
        group["max_concurrent"] = capacity
        if completion is not None:
            self.f.role["task_completion"] = {"status_in": completion}
        for role_id in roles:
            if role_id == "researcher":
                continue
            role = copy.deepcopy(self.f.role)
            dump(self.f.root / "characters" / (role_id + ".yaml"), role)
            self.f.project["deployment"]["instance_groups"][role_id] = {
                **copy.deepcopy(group),
                "character": role_id,
            }
        await self.f.reload()

    def active(self):
        return [
            i
            for i in self.f.runtime.list_instances()
            if i.get("trigger") and i["status"] != "closed"
        ]

    async def events(self):
        return (await self.f.state.control_snapshot())["trigger_events"]

    async def test_one_free_slot_stops_checking_after_oldest_eligible_source(self):
        await self.configure(capacity=1)
        refs = [await self.f.append(str(i)) for i in range(120)]
        with patch.object(self.f.runtime,"_find",wraps=self.f.runtime._find) as find:
            await self.f.runtime.reconcile()
        self.assertEqual([refs[0]],[item["task_ref"] for item in self.active()])
        self.assertEqual(1,find.await_count)

    async def test_unreadable_first_queue_page_does_not_hide_later_work(self):
        from test_runtime import dump
        await self.configure(capacity=1)
        dump(self.f.root/"states/other.yaml", self.f.notes)
        for operation in ("read","write"):
            self.f.role["permissions"][operation]["other"] = copy.deepcopy(self.f.role["permissions"][operation]["notes"])
        self.f.project["triggers"]["pending_other"] = {"material":"other","where":{"status":"pending"},"roles":{"researcher":1}}
        await self.f.reload()
        for i in range(40):
            await self.f.state.call("state.append",{"material":"other","entry":{"domain":{"body":str(i)}}},self.f.operator)
        # One of the older local candidates may already be occupying the only slot at revocation.
        await self.f.runtime.reconcile()
        self.assertEqual("other",self.active()[0]["task_ref"]["material"])
        target = await self.f.append("readable after the first page")
        self.f.store.put_shared("node_policy:"+self.f.config.node_id, {
            "roles":["researcher"], "materials":{"notes":{"read":True,"write":True}}})
        await self.f.runtime.reconcile()
        self.assertEqual([target],[item["task_ref"] for item in self.active()])

    async def test_retargeted_rule_releases_old_candidate_and_schedules_new_source(self):
        from test_runtime import dump
        await self.configure(capacity=1)
        old = await self.f.append("old material")
        await self.f.runtime.reconcile()
        self.assertEqual([old],[item["task_ref"] for item in self.active()])
        dump(self.f.root/"states/other.yaml", self.f.notes)
        for operation in ("read","write"):
            self.f.role["permissions"][operation]["other"] = copy.deepcopy(self.f.role["permissions"][operation]["notes"])
        self.f.project["triggers"]["pending_notes"]["material"] = "other"
        await self.f.reload()
        result = await self.f.state.call("state.append",{"material":"other","entry":{"domain":{"body":"new material"}}},
                                         self.f.operator)
        ref = {"material":"other","id":result["result"]["record_ids"][0]}
        await self.f.runtime.reconcile()
        self.assertEqual([ref],[item["task_ref"] for item in self.active()])

    async def test_limited_capacity_prefers_source_time_over_event_id(self):
        await self.configure(capacity=1)
        await self.f.append("one queued paper")
        await self.f.append("another queued paper")
        events = sorted((await self.events()).values(), key=lambda event:event["id"])
        # Force opposite order on the real sources, independent of generated identifiers.
        for event, stamp in zip(events, ("2026-01-02", "2026-01-01")):
            ref=event["source"]
            record=self.f.store.get_record(ref["material"],ref["id"])
            self.f.store.put_record(ref["material"],"shared",{**record,"created_at":stamp})
        await self.f.runtime.reconcile()
        self.assertEqual([events[1]["source"]], [instance["task_ref"] for instance in self.active()])

    async def status(self, ref, status):
        receipt = await self.f.state.call(
            "state.set_status", {**ref, "status": status}, self.f.operator
        )
        self.assertEqual("committed", receipt["status"], receipt)

    async def test_one_occurrence_creates_multiple_roles_and_finite_slots(self):
        await self.configure({"researcher": 2, "checker": 1})
        ref = await self.f.append("one source")
        events = await self.events()
        self.assertEqual(1, len(events))
        event = next(iter(events.values()))
        self.assertEqual(ref, event["source"])
        self.assertNotIn("record", event)
        self.assertEqual({"researcher": 2, "checker": 1}, event["roles"])
        await self.f.runtime.reconcile()
        instances = self.active()
        self.assertEqual(3, len(instances))
        self.assertEqual(3, len({i["task_key"] for i in instances}))
        self.assertEqual({"researcher", "checker"}, {i["role_id"] for i in instances})
        await self.f.runtime.reconcile()
        self.assertEqual(3, len(self.active()))
        specs = [await self.f.begin(i["instance_id"]) for i in instances]
        self.assertEqual(3, len((await self.f.state.control_snapshot())["claims"]))
        for spec in specs:
            await self.f.finish(spec)

    async def test_input_and_tools_share_record_and_field_limits(self):
        from test_runtime import dump

        self.f.notes["domain_fields"]["secret"] = {
            "type": "string",
            "required": False,
            "description": "hidden field",
        }
        dump(self.f.root / "states/notes.yaml", self.f.notes)
        self.f.role["permissions"]["read"]["notes"] = {
            "records": "all",
            "fields": ["id", "status", "domain.body"],
        }
        await self.configure()
        receipt = await self.f.state.call(
            "state.append",
            {
                "material": "notes",
                "entry": {
                    "domain": {"body": "visible target", "secret": "HIDDEN SECRET"}
                },
            },
            self.f.operator,
        )
        ref = {"material": "notes", "id": receipt["result"]["record_ids"][0]}
        other = await self.f.append("OTHER TASK BODY")
        await self.f.runtime.reconcile()
        instance = next(i for i in self.active() if i["task_ref"] == ref)
        spec = await self.f.runtime.prepare_execution(
            instance["instance_id"], capabilities=self.caps
        )
        self.assertIn("visible target", spec["prompt"])
        self.assertNotIn("HIDDEN SECRET", spec["prompt"])
        self.assertNotIn("OTHER TASK BODY", spec["prompt"])
        self.assertNotIn(other["id"], spec["prompt"])
        principal = self.f.runtime.execution_principal(spec["execution_id"])
        result = await self.f.state.call(
            "state.query", {"material": "notes"}, principal
        )
        self.assertEqual([ref["id"]], [r["id"] for r in result["items"]])
        with self.assertRaises(ResearchError):
            await self.f.state.call("state.get", other, principal)
        denied = await self.f.state.call(
            "state.set_status", {**other, "status": "done"}, principal
        )
        self.assertEqual("rejected", denied["status"])

    async def test_large_input_uses_reference_and_actual_revision_is_explicit(self):
        await self.configure()
        ref = await self.f.append("X" * (70 * 1024))
        await self.f.runtime.reconcile()
        await self.status(ref, "done")
        spec = await self.f.runtime.prepare_execution(
            self.active()[0]["instance_id"], capabilities=self.caps
        )
        self.assertIn("这条记录较大，请用 state.get", spec["prompt"])
        self.assertIn("触发时的版本为 1，本次读取的版本为 2", spec["prompt"])
        self.assertNotIn("X" * 100, spec["prompt"])
        self.assertLess(len(spec["prompt"]), 4096)

    async def test_condition_exit_does_not_end_independent_sibling_slots(self):
        await self.configure({"researcher": 2})
        ref = await self.f.append("parallel work")
        await self.f.runtime.reconcile()
        first, second = self.active()
        spec = await self.f.begin(first["instance_id"])
        await self.status(ref, "done")
        await self.f.finish(spec)
        await self.f.runtime.stop_instance(first["instance_id"])
        await self.f.runtime.reconcile()
        other = await self.f.begin(second["instance_id"])
        self.assertEqual(ref, other["task_ref"])
        self.assertEqual(
            "running", self.f.runtime.get_execution(other["execution_id"])["status"]
        )
        self.assertEqual(1, len(next(iter((await self.events()).values()))["closed"]))
        await self.f.finish(other)

    async def test_reentry_creates_a_new_occurrence_but_matching_updates_do_not(self):
        from test_runtime import dump

        self.f.notes["status_transitions"] += [
            {"from": ["pending"], "to": "pending"},
            {"from": ["done"], "to": "pending"},
        ]
        dump(self.f.root / "states/notes.yaml", self.f.notes)
        await self.configure()
        ref = await self.f.append("reenter")
        await self.status(ref, "pending")
        self.assertEqual(1, len(await self.events()))
        await self.status(ref, "done")
        await self.status(ref, "pending")
        events = await self.events()
        self.assertEqual(2, len(events))
        self.assertEqual({1, 4}, {e["source_revision"] for e in events.values()})
        await self.f.runtime.reconcile()
        self.assertEqual(2, len(self.active()))

    async def test_count_change_applies_to_new_sources_without_replaying_old(self):
        await self.configure({"researcher": 1}, capacity=5)
        old = await self.f.append("old occurrence")
        await self.f.runtime.reconcile()
        self.f.project["triggers"]["pending_notes"]["roles"]["researcher"] = 3
        await self.f.reload()
        self.assertEqual(1, len(await self.events()))
        self.assertEqual(1, len(self.active()))
        await self.f.append("new occurrence")
        await self.f.runtime.reconcile()
        self.assertEqual(4, len(self.active()))
        event = next(e for e in (await self.events()).values() if e["source"] == old)
        self.assertEqual({"researcher": 1}, event["roles"])

    async def test_catch_up_and_restart_do_not_duplicate_completed_slots(self):
        old = await self.f.append("existed before trigger")
        await self.configure()
        event = next(iter((await self.events()).values()))
        self.assertEqual(old, event["source"])
        instance = self.active()[0]
        spec = await self.f.begin(instance["instance_id"])
        await self.f.finish(spec)
        await self.f.runtime.stop_instance(instance["instance_id"])
        self.f.store.close()
        self.f.store = SQLiteStore(self.f.root / "db.sqlite3")
        self.f.state = StateService(self.f.config, self.f.store)
        self.f.tools = ToolRegistry(self.f.config, self.f.state, self.f.store)
        self.f.runtime = Runtime(
            self.f.config, self.f.state, self.f.tools, self.f.store
        )
        await self.f.runtime.reconcile()
        self.assertFalse(self.active())
        self.assertEqual(1, len(await self.events()))
        await self.f.runtime.restart(instance["instance_id"])
        restarted = await self.f.begin(instance["instance_id"])
        self.assertEqual(1, restarted["trigger"]["attempt"])
        await self.f.finish(restarted)

    def catch_up_config(self, status):
        from test_runtime import dump

        self.f.project["triggers"] = {
            "existing_notes": {"material": "notes", "where": {"status": status},
                               "roles": {"researcher": 1}}
        }
        dump(self.f.root / "project.yaml", self.f.project)
        return load_project(self.f.root)

    async def test_old_catch_up_reply_cannot_finish_or_replace_new_pending_operation(self):
        state = self.f.state
        old_ref = await self.f.append("record for the old condition")
        new_ref = await self.f.append("record for the new condition")
        await self.status(new_ref, "done")
        old_config = self.catch_up_config("pending")
        new_config = self.catch_up_config("done")
        state.set_config(old_config)

        old_committed, new_pending = asyncio.Event(), asyncio.Event()
        release_old, release_new = asyncio.Event(), asyncio.Event()
        submit = state.submit_control_change
        new_operations = []

        async def delayed(command, operation_id):
            if state.common_version == old_config.common_version:
                receipt = await submit(command, operation_id)
                self.assertEqual("committed", receipt["status"])
                old_committed.set()
                await release_old.wait()
                return receipt
            new_operations.append(operation_id)
            if len(new_operations) == 1:
                new_pending.set()
                await release_new.wait()
                return {"status": "unknown", "operation_id": operation_id}
            return await submit(command, operation_id)

        tasks = []
        with patch.object(state, "submit_control_change", side_effect=delayed):
            try:
                tasks.append(asyncio.create_task(state.ensure_trigger_events()))
                await asyncio.wait_for(old_committed.wait(), 2)
                state.set_config(new_config)
                tasks.append(asyncio.create_task(state.ensure_trigger_events()))
                await asyncio.wait_for(new_pending.wait(), 2)
                release_old.set()
                await tasks[0]
                release_new.set()
                with self.assertRaisesRegex(ResearchError, "not confirmed"):
                    await tasks[1]
                await state.ensure_trigger_events()
            finally:
                release_old.set()
                release_new.set()
                await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(2, len(new_operations))
        self.assertEqual(new_operations[0], new_operations[1])
        self.assertCountEqual([old_ref, new_ref], [event["source"] for event in (await self.events()).values()])

    async def test_old_catch_up_reply_cannot_finish_after_returning_to_same_config_version(self):
        state = self.f.state
        old_ref = await self.f.append("record for the original configuration")
        old_config = self.catch_up_config("pending")
        alternate_config = self.catch_up_config("done")
        state.set_config(old_config)
        submit = state.submit_control_change
        alternate_ref = None

        async def switch_after_commit(command, operation_id):
            nonlocal alternate_ref
            receipt = await submit(command, operation_id)
            self.assertEqual("committed", receipt["status"])
            state.set_config(alternate_config)
            alternate_ref = await self.f.append("record created during the alternate policy")
            state.set_config(old_config)
            return receipt

        with patch.object(state, "submit_control_change", side_effect=switch_after_commit):
            await state.ensure_trigger_events()
        await state.ensure_trigger_events()
        self.assertCountEqual([old_ref, alternate_ref], [event["source"] for event in (await self.events()).values()])

    async def test_catch_up_proof_survives_reopen_but_not_different_material_snapshot(self):
        ref = await self.f.append("historical source")
        before = self.f.store.snapshot()
        await self.configure()
        self.f.store.close()
        self.f.store = SQLiteStore(self.f.root / "db.sqlite3")
        self.f.state = StateService(self.f.config, self.f.store)
        with patch.object(self.f.store, "iter_records", wraps=self.f.store.iter_records) as scans:
            await self.f.state.ensure_trigger_events()
        scans.assert_not_called()

        staging = SQLiteStore(self.f.root / "other-checkpoint.sqlite3")
        try:
            staging.install_snapshot(before)
            self.f.store.install_staged_store(staging.path)
        finally:
            staging.close()
        self.f.state = StateService(self.f.config, self.f.store)
        self.assertEqual({}, await self.events())
        await self.f.state.ensure_trigger_events()
        event, = (await self.events()).values()
        self.assertEqual(ref, event["source"])

    async def test_network_catch_up_proof_is_local_and_written_after_confirmation(self):
        from test_network import NetworkTests

        def configure(config):
            config.raw["triggers"] = {
                "existing_messages": {"material": "discussion", "roles": {"researcher": 1}}
            }

        network = NetworkTests()
        await network.asyncSetUp()
        self.addAsyncCleanup(network.asyncTearDown)
        author = await network.add("a", mutate=configure)
        replica = await network.add("b", author, mutate=configure)
        await network.write(author, "signed source record")
        apply_decision = author.committer.apply_decision
        seen = []

        def before_application(decision):
            for node in (author, replica):
                self.assertIsNone(node.store.get_local("trigger_catch_up", "checked"))
            seen.append(decision["outcome"])
            return apply_decision(decision)

        with patch.object(author.committer, "apply_decision", side_effect=before_application):
            receipt = await author.state.submit_control_change({"kind": "sync_triggers"})
        self.assertEqual(["committed"], seen)
        self.assertEqual("committed", receipt["status"])
        await replica.probe()
        for node in (author, replica):
            self.assertNotIn("trigger_catch_up", json.dumps(node.store.snapshot()))
            reopened = StateService(node.config, node.store)
            reopened.ready = True
            with patch.object(node.store, "iter_records", wraps=node.store.iter_records) as scans:
                await reopened.ensure_trigger_events()
            scans.assert_not_called()

    async def test_bulk_catch_up_certificate_replays_with_legacy_per_key_writes(self):
        from test_network import NetworkTests

        network = NetworkTests()
        await network.asyncSetUp()
        self.addAsyncCleanup(network.asyncTearDown)
        author = await network.add("a")
        count = 72
        for i in range(count):
            receipt = await network.write(author, f"past source {i}")
            self.assertEqual("committed", receipt["status"])
        replica = await network.add("b", author)
        for node in (author, replica):
            node.config.raw["triggers"] = {"backlog":{
                "material":"discussion", "roles":{"researcher":1}}}

        def legacy_apply(updates):
            for key, value in updates.items():
                replica.store.put_shared(key, value)

        with (patch.object(replica.store,"put_shared_batch", side_effect=legacy_apply) as old_apply,
              patch.object(author.store,"shared_digest_with_updates", wraps=author.store.shared_digest_with_updates) as new_vote,
              patch.object(author.state,"apply_effects", wraps=author.state.apply_effects) as new_apply):
            receipt = await author.state.submit_control_change({"kind":"sync_triggers"})
            self.assertEqual("committed", receipt["status"])
            self.assertEqual(count, receipt["result"]["created"])
            self.assertTrue(await replica.probe())
            old_apply.assert_called_once()
            new_vote.assert_called_once()
            new_apply.assert_called_once()  # Preparation computes its vote without applying rows.
        self.assertEqual(author.store.shared_digest(), replica.store.shared_digest())
        for node in (author, replica):
            self.assertEqual(count, node.store.db.execute("SELECT count(*) FROM open_trigger_roles").fetchone()[0])

    async def page_fixture(self):
        from test_network import NetworkTests

        network = NetworkTests()
        await network.asyncSetUp()
        self.addAsyncCleanup(network.asyncTearDown)
        author = await network.add("a")
        for i in range(11):
            self.assertEqual("committed", (await network.write(author, f"historical {i}"))["status"])
        replica = await network.add("b", author)
        for node in (author, replica):
            node.config.raw["triggers"] = {"backlog":{
                "material":"discussion", "roles":{"researcher":1}}}
        return network, author, replica

    async def test_negotiated_pages_cap_each_effect_and_retry_with_exact_operation(self):
        from cordate.state.triggers import TRIGGER_PAGE_KEY

        network, author, replica = await self.page_fixture()
        start = author._head_summary()["position"]
        pending = []
        submit = replica.state.submit_control_change

        async def lose_one_reply(command, operation_id):
            pending.append((command, operation_id))
            if len(pending) == 2:
                return {"status":"unknown", "operation_id":operation_id}
            result = await submit(command, operation_id)
            self.assertEqual("committed", result["status"], result)
            self.assertLessEqual(result["result"]["created"], 3)
            return result

        with (patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 3),
              patch.object(replica.state, "submit_control_change", side_effect=lose_one_reply)):
            with self.assertRaisesRegex(ResearchError, "not confirmed"):
                await replica.state.ensure_trigger_events()
            cursor = replica.store.get_shared(TRIGGER_PAGE_KEY)["next"]
            self.assertEqual(cursor, pending[1][0]["cursor"])
            replica.state.invalidate_trigger_catch_up()  # Lose all process-local scan state.
            await replica.state.ensure_trigger_events()
        self.assertEqual(pending[1], pending[2])
        self.assertEqual(5, len(pending))  # One timeout and four committed pages.
        self.assertTrue(await replica.probe())
        for node in (author, replica):
            self.assertIsNone(node.store.get_shared(TRIGGER_PAGE_KEY)["next"])
            events = (await node.state.control_snapshot("trigger_events"))["trigger_events"]
            self.assertEqual(11, len(events))
        self.assertEqual(start + 4, author._head_summary()["position"])
        self.assertEqual(author.store.shared_digest(), replica.store.shared_digest())

    async def test_trigger_page_batches_lookups_and_preserves_legacy_event_slots(self):
        from cordate.state.triggers import (
            TRIGGER_PAGE_KEY, _scan_trigger_batch, register_event, source_key, trigger_scan_boundary,
        )

        _, author, replica = await self.page_fixture()
        records = sorted(author.store.iter_records("discussion"), key=lambda record: record["id"])
        rule = author.config.raw["triggers"]["backlog"]
        retained = {}
        itemized = set()
        for node in (author, replica):
            inline = copy.deepcopy(node.store.get_shared("control"))
            for index in (0, 1, 2, 3):
                record = records[index]
                prior = {"trigger_sources": {}, "trigger_events": {}}
                event_id = register_event(prior, "backlog", rule, record, record["_revision"])
                event = prior["trigger_events"][event_id]
                event["closed"] = {"researcher:0": "finished"}
                source = source_key("backlog", "discussion", record["id"])
                retained[event_id] = event
                if index in (0, 3):
                    inline["trigger_events"][event_id] = event
                    if index == 0:
                        inline["trigger_sources"][source] = event_id
                else:
                    itemized.add(event_id)
                    node.store.put_shared("control/trigger_events/" + event_id, event)
                    if index == 2:
                        node.store.put_shared("control/trigger_sources/" + source, event_id)
            node.store.put_shared("control", inline)

        statements = []
        evaluate = author.state.evaluate
        evaluated = []

        def traced(*args, **kwargs):
            author.store.db.set_trace_callback(statements.append)
            try:
                effects = evaluate(*args, **kwargs)
                evaluated.append(effects["shared"])
                return effects
            finally:
                author.store.db.set_trace_callback(None)

        operation = "batched-trigger-lookup"
        command = {"kind": "sync_trigger_page", "view": author.membership_snapshot().digest,
                   "boundary": trigger_scan_boundary(author.state), "cursor": None}
        with (patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 5),
              patch("cordate.state.triggers.TRIGGER_LOOKUP_BATCH", 2, create=True)):
            with patch.object(author.state, "evaluate", side_effect=traced):
                receipt = await replica.state.submit_control_change(command, operation)
            self.assertEqual("committed", receipt["status"], receipt)
            self.assertEqual({"created": 3, "complete": False}, receipt["result"])
            self.assertEqual(["backlog", records[4]["id"]], replica.store.get_shared(TRIGGER_PAGE_KEY)["next"])
            source_queries = [sql for sql in statements if sql.startswith("SELECT key FROM shared WHERE key IN")]
            event_queries = [sql for sql in statements if sql.startswith("SELECT key,value FROM shared WHERE key IN")]
            bodies = [sql for sql in statements if sql.startswith("SELECT id,body,revision FROM records")]
            self.assertEqual(3, len(source_queries))
            self.assertEqual(2, len(event_queries))
            self.assertTrue(all(sql.count("control/trigger_") <= 2 for sql in source_queries + event_queries))
            self.assertEqual(2, len(bodies))
            for index in (0, 2):
                self.assertFalse(any(records[index]["id"] in sql for sql in bodies))
            for index in (1, 3, 4):
                self.assertTrue(any(records[index]["id"] in sql for sql in bodies))
            self.assertEqual(1, len(evaluated))
            for event_id in itemized:
                self.assertNotIn("control/trigger_events/" + event_id, evaluated[0])
            with (patch("cordate.state.triggers.TRIGGER_LOOKUP_BODY_CHARS", 1),
                  patch("cordate.state.triggers._scan_trigger_batch", wraps=_scan_trigger_batch) as scan):
                await replica.state.ensure_trigger_events()
            self.assertEqual([1] * 12, [len(call.args[3]) for call in scan.call_args_list])

        self.assertEqual(author.store.shared_digest(), replica.store.shared_digest())
        for node in (author, replica):
            self.assertEqual(receipt, node.store.operation_receipt(operation))
            self.assertIsNone(node.store.get_shared(TRIGGER_PAGE_KEY)["next"])
            control = await node.state.control_snapshot("trigger_events", "trigger_sources")
            self.assertEqual(len(records), len(control["trigger_events"]))
            for event_id, event in retained.items():
                self.assertEqual(event, control["trigger_events"][event_id])
                source = source_key("backlog", "discussion", event["source"]["id"])
                self.assertEqual(event_id, control["trigger_sources"][source])

    async def test_fresh_trigger_page_reads_bodies_with_one_ordered_cursor(self):
        from cordate.state.triggers import TRIGGER_PAGE_KEY, trigger_scan_boundary

        _, author, replica = await self.page_fixture()
        records = sorted(author.store.iter_records("discussion"), key=lambda record: record["id"])
        statements = []
        evaluate = author.state.evaluate

        def traced(*args, **kwargs):
            author.store.db.set_trace_callback(statements.append)
            try:
                return evaluate(*args, **kwargs)
            finally:
                author.store.db.set_trace_callback(None)

        command = {"kind": "sync_trigger_page", "view": author.membership_snapshot().digest,
                   "boundary": trigger_scan_boundary(author.state), "cursor": None}
        with (patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 5),
              patch("cordate.state.triggers.TRIGGER_LOOKUP_BATCH", 2),
              patch.object(author.state, "evaluate", side_effect=traced)):
            receipt = await replica.state.submit_control_change(command, "fresh-trigger-page")
        self.assertEqual("committed", receipt["status"])
        self.assertEqual({"created": 5, "complete": False}, receipt["result"])
        self.assertEqual(["backlog", records[4]["id"]], replica.store.get_shared(TRIGGER_PAGE_KEY)["next"])
        bodies = [sql for sql in statements if sql.startswith("SELECT id,body,revision FROM records")]
        self.assertEqual(1, len(bodies))
        self.assertIn("ORDER BY id", bodies[0])
        self.assertEqual(author.store.shared_digest(), replica.store.shared_digest())
        self.assertEqual(receipt, author.store.operation_receipt("fresh-trigger-page"))

    async def test_page_cursor_ignores_matching_common_version_from_an_earlier_publication(self):
        from cordate.state.triggers import TRIGGER_PAGE_KEY, trigger_scan_boundary, trigger_scan_progress

        state = self.f.state
        state.store.put_shared("config_publication", {"sha256":"old-publication"})
        scope = trigger_scan_boundary(state)
        progress = {"boundary":scope, "next":["pending_notes", "earlier-record"]}
        state.store.put_shared(TRIGGER_PAGE_KEY, progress)
        self.assertEqual(progress, trigger_scan_progress(state, scope))
        state.store.put_shared("config_publication", {"sha256":"new-publication"})
        current = trigger_scan_boundary(state)
        self.assertEqual(scope[0], current[0])
        self.assertNotEqual(scope[1], current[1])
        self.assertIsNone(trigger_scan_progress(state, current))

    async def test_absent_member_capability_falls_back_without_a_page_decision(self):
        from cordate.state.triggers import TRIGGER_PAGE_KEY

        _, author, replica = await self.page_fixture()
        status = replica._peer_status

        def legacy_status(*args):
            reply = status(*args)
            reply.pop("trigger_scan_pages", None)
            return reply

        start = author._head_summary()["position"]
        with (patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 3),
              patch.object(replica, "_peer_status", side_effect=legacy_status)):
            await replica.state.ensure_trigger_events()
        self.assertTrue(await replica.probe())
        self.assertEqual(start + 1, author._head_summary()["position"])
        for node in (author, replica):
            self.assertIsNone(node.store.get_shared(TRIGGER_PAGE_KEY))
            self.assertEqual(11, len((await node.state.control_snapshot("trigger_events"))["trigger_events"]))
        decision = author.store.get_local("protocol_decisions", str(start + 1))
        self.assertEqual("sync_triggers", decision["candidate"]["body"]["command"]["command"]["kind"])

    async def test_unreachable_capability_peer_keeps_bounded_retry_on_arbiter_and_replica(self):
        _, author, replica = await self.page_fixture()
        rpc = author.rpc

        async def unavailable(member, method, payload):
            if member == "b" and method == "status" and payload.get("trigger_scan_pages") is True:
                raise ResearchError("peer_unreachable", "held capability reply")
            return await rpc(member, method, payload)

        start = author._head_summary()["position"]
        requests = {}
        with patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 3):
            with patch.object(author, "rpc", side_effect=unavailable):
                for node in (author, replica):
                    with patch.object(node.state, "submit_control_change", wraps=node.state.submit_control_change) as submit:
                        with self.assertRaisesRegex(ResearchError, "not confirmed"):
                            await node.state.ensure_trigger_events()
                    self.assertEqual(1, submit.call_count)
                    attempt = submit.call_args
                    self.assertEqual("sync_trigger_page", attempt.args[0]["kind"])
                    requests[node.node_id] = attempt.kwargs["operation_id"]
                    self.assertIsNone(node.store.operation_receipt(requests[node.node_id]))
                    self.assertIsNone(node.state._trigger_sync_operation)
            self.assertEqual(start, author._head_summary()["position"])
            with patch.object(replica.state, "submit_control_change", wraps=replica.state.submit_control_change) as submit:
                await replica.state.ensure_trigger_events()
            self.assertEqual(requests["b"], submit.call_args_list[0].kwargs["operation_id"])
        self.assertEqual(requests["a"], requests["b"])
        self.assertEqual(start + 4, author._head_summary()["position"])
        self.assertEqual(author.store.shared_digest(), replica.store.shared_digest())

    async def test_legacy_status_from_a_stale_view_does_not_trigger_an_unbounded_scan(self):
        _, author, replica = await self.page_fixture()
        original = replica._peer_status

        def stale_status(sender, payload):
            reply = original(sender, payload)
            if payload.get("trigger_scan_pages"):
                reply.pop("trigger_scan_pages", None)
                if payload.get("probe"):
                    reply["view_digest"] = "stale-view"
            return reply

        start = author._head_summary()["position"]
        with (patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 3),
              patch.object(replica, "_peer_status", side_effect=stale_status),
              patch.object(replica.state, "submit_control_change", wraps=replica.state.submit_control_change) as submit):
            with self.assertRaisesRegex(ResearchError, "not confirmed"):
                await replica.state.ensure_trigger_events()
        self.assertEqual(["sync_trigger_page"], [call.args[0]["kind"] for call in submit.call_args_list])
        self.assertEqual(start, author._head_summary()["position"])

    async def test_previous_paged_arbiter_decline_is_not_evidence_of_a_legacy_peer(self):
        _, author, replica = await self.page_fixture()
        coordinate = author.committer.coordinate

        async def old_decline(command, *args, **kwargs):
            if command.get("command", {}).get("kind") == "sync_trigger_page":
                raise ResearchError("trigger_pages_unavailable", "previous undifferentiated decline")
            return await coordinate(command, *args, **kwargs)

        start = author._head_summary()["position"]
        with (patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 3),
              patch.object(author.committer, "coordinate", side_effect=old_decline),
              patch.object(replica.state, "submit_control_change", wraps=replica.state.submit_control_change) as submit):
            with self.assertRaisesRegex(ResearchError, "not confirmed"):
                await replica.state.ensure_trigger_events()
        self.assertEqual(["sync_trigger_page"], [call.args[0]["kind"] for call in submit.call_args_list])
        self.assertEqual(start, author._head_summary()["position"])

    async def test_legacy_arbiter_is_confirmed_with_a_signed_member_view_before_fallback(self):
        _, author, replica = await self.page_fixture()
        original = author._peer_status
        probes = []

        def legacy_status(sender, payload):
            reply = original(sender, payload)
            if payload.get("trigger_scan_pages"):
                probes.append(bool(payload.get("probe")))
                reply.pop("trigger_scan_pages", None)
            return reply

        start = author._head_summary()["position"]
        with (patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 3),
              patch.object(author, "_peer_status", side_effect=legacy_status),
              patch.object(replica.state, "submit_control_change", wraps=replica.state.submit_control_change) as submit):
            await replica.state.ensure_trigger_events()
        self.assertGreaterEqual(len(probes), 2)
        self.assertEqual([False, True], probes[:2])
        self.assertEqual(["sync_triggers"], [call.args[0]["kind"] for call in submit.call_args_list])
        self.assertEqual(start + 1, author._head_summary()["position"])
        self.assertEqual(author.store.shared_digest(), replica.store.shared_digest())

    async def test_membership_change_renegotiates_before_the_remaining_pages(self):
        from cordate.state.triggers import TRIGGER_PAGE_KEY

        network, author, replica = await self.page_fixture()
        submit = author.state.submit_control_change
        requests = []

        def legacy_peer(node, sender, payload):
            reply = status(node, sender, payload)
            if node.node_id == "c":
                reply.pop("trigger_scan_pages", None)
            return reply

        async def add_legacy_between_pages(command, operation_id):
            requests.append(command["kind"])
            reply = await submit(command, operation_id)
            if len(requests) == 1:
                position = author._head_summary()["position"]
                legacy = await author._dispatch("b", replica.key.public, "decision_batch", {"start":position,"end":position})
                self.assertEqual([], legacy["decisions"])
                current = await author._dispatch("b", replica.key.public, "decision_batch", {
                    "start":position,"end":position,"trigger_scan_pages":True})
                self.assertEqual(1, len(current["decisions"]))
                def configure(config):
                    config.raw["triggers"] = author.config.raw["triggers"]
                await network.add("c", author, mutate=configure)
            return reply

        status = type(author)._peer_status
        with (patch("cordate.state.triggers.TRIGGER_PAGE_RECORDS", 3),
              patch.object(type(author), "_peer_status", new=legacy_peer),
              patch.object(author.state, "submit_control_change", side_effect=add_legacy_between_pages)):
            await author.state.ensure_trigger_events()
        self.assertEqual(["sync_trigger_page", "sync_trigger_page", "sync_triggers"], requests)
        joining = network.nodes[-1]
        for node in (author, replica, joining):
            self.assertIsNotNone(node.store.get_shared(TRIGGER_PAGE_KEY)["next"])
            self.assertEqual(11, len((await node.state.control_snapshot("trigger_events"))["trigger_events"]))
        self.assertEqual(author.store.shared_digest(), joining.store.shared_digest())

    async def test_input_failure_keeps_real_prepared_grant_and_retries_once(self):
        await self.configure()
        await self.f.append("bound input")
        await self.f.runtime.reconcile()
        instance = self.active()[0]
        original = self.f.state.trigger_input
        calls = []

        def fail_once(binding, principal, *, include_record=True):
            grant = self.f.state._control()["executions"].get(principal.execution_id)
            self.assertIsNotNone(grant)
            calls.append(principal.execution_id)
            if len(calls) == 1:
                raise ResearchError("input_temporarily_unavailable", "test")
            return original(binding, principal, include_record=include_record)

        self.f.state.trigger_input = fail_once
        with self.assertRaises(ResearchError):
            await self.f.runtime.prepare_execution(
                instance["instance_id"], capabilities=self.caps
            )
        record = self.f.runtime._instance(instance["instance_id"])
        eid = record["current_execution"]
        self.assertEqual("prepared", self.f.runtime.get_execution(eid)["status"])
        spec = await self.f.runtime.prepare_execution(
            instance["instance_id"], capabilities=self.caps
        )
        again = await self.f.runtime.prepare_execution(
            instance["instance_id"], capabilities=self.caps
        )
        self.assertEqual(eid, spec["execution_id"])
        self.assertEqual(spec, again)
        self.assertEqual([eid, eid], calls)
        self.assertEqual(
            1, spec["prompt"].count("## 本次触发的任务")
        )

    async def test_explicit_void_condition_triggers_research_on_invalidated_source(
        self,
    ):
        await self.configure()
        self.f.project["triggers"]["pending_notes"]["where"] = {"record_state": "void"}
        await self.f.reload()
        ref = await self.f.append("fact to reconsider")
        self.assertFalse(await self.events())
        receipt = await self.f.state.call(
            "state.invalidate", {**ref, "reason": "counterexample"}, self.f.operator
        )
        self.assertEqual("committed", receipt["status"], receipt)
        event = next(iter((await self.events()).values()))
        self.assertEqual("void", event["source_state"])
        await self.f.runtime.reconcile()
        spec = await self.f.begin(self.active()[0]["instance_id"])
        self.assertIn("有效性：已作废", spec["prompt"])
        self.assertIn("fact to reconsider", spec["prompt"])
        await self.f.finish(spec)

    async def test_unqualified_group_does_not_monopolize_unclaimed_local_slot(self):
        await self.configure(capacity=1)
        self.f.project["model_policies"] = {
            "research_models": {
                "allowed_model_ids": ["test-model"],
                "allowed_sources": ["test-controller"],
            }
        }
        self.f.role["model_policy"] = "research_models"
        groups = self.f.project["deployment"]["instance_groups"]
        groups["alternative"] = copy.deepcopy(groups["workers"])
        await self.f.reload()
        await self.f.append("one slot, two possible local groups")
        await self.f.runtime.reconcile()
        self.assertEqual(2, len(self.active()))
        bad = next(i for i in self.active() if i["group_id"] == "workers")
        good = next(i for i in self.active() if i["group_id"] == "alternative")
        rejected_caps = copy.deepcopy(self.caps)
        rejected_caps["model_admission"]["source"] = "unapproved-source"
        await self.f.error(
            "source_not_allowed",
            self.f.runtime.prepare_execution(
                bad["instance_id"], capabilities=rejected_caps
            ),
        )
        self.assertFalse((await self.f.state.control_snapshot())["claims"])
        spec = await self.f.begin(good["instance_id"])
        await self.f.runtime.reconcile()
        self.assertEqual(
            "closed", self.f.runtime._instance(bad["instance_id"])["status"]
        )
        self.assertEqual(1, len((await self.f.state.control_snapshot())["claims"]))
        await self.f.finish(spec)

    async def test_foreign_completed_slot_releases_local_candidate_capacity(self):
        await self.configure(capacity=1)
        await self.f.append("already handled elsewhere")
        await self.f.runtime.reconcile()
        candidate = self.active()[0]
        command = {
            "kind": "admit",
            "execution_id": "foreign-execution",
            "instance_id": "foreign-instance",
            "node_id": "node-b",
            "role_id": "researcher",
            "owner": "local",
            "model_admission": self.caps["model_admission"],
            "task_key": candidate["task_key"],
            "task_ref": candidate["task_ref"],
            "trigger": candidate["trigger"],
        }
        self.assertEqual(
            "committed", (await self.f.state.submit_control_change(command))["status"]
        )
        self.assertEqual(
            "committed",
            (
                await self.f.state.submit_control_change(
                    {"kind": "end_execution", "execution_id": "foreign-execution"}
                )
            )["status"],
        )
        self.assertEqual(
            "committed",
            (
                await self.f.state.submit_control_change(
                    {
                        "kind": "release",
                        "instance_id": "foreign-instance",
                        "task_key": candidate["task_key"],
                    }
                )
            )["status"],
        )
        new = await self.f.append("next eligible source")
        await self.f.runtime.reconcile()
        self.assertEqual(
            "closed", self.f.runtime._instance(candidate["instance_id"])["status"]
        )
        self.assertEqual([new], [i["task_ref"] for i in self.active()])

    async def test_invalidated_unstarted_source_does_not_hold_group_capacity(self):
        await self.configure(capacity=1)
        stale = await self.f.append("obsolete source")
        await self.f.runtime.reconcile()
        candidate = self.active()[0]
        receipt = await self.f.state.call(
            "state.invalidate", {**stale, "reason": "withdrawn"}, self.f.operator
        )
        self.assertEqual("committed", receipt["status"])
        fresh = await self.f.append("replacement work")
        await self.f.runtime.reconcile()
        self.assertEqual(
            "closed", self.f.runtime._instance(candidate["instance_id"])["status"]
        )
        self.assertEqual([fresh], [i["task_ref"] for i in self.active()])

    async def test_unreadable_source_does_not_block_readable_events_or_take_grant(self):
        from test_runtime import dump

        other = copy.deepcopy(self.f.notes)
        dump(self.f.root / "states/other.yaml", other)
        self.f.role["permissions"]["read"]["other"] = {}
        await self.configure(capacity=1)
        self.f.project["triggers"]["other_event"] = {
            "material": "other",
            "roles": {"researcher": 1},
        }
        group = self.f.project["deployment"]["instance_groups"]["workers"]
        group["permissions"] = {
            "read": {"notes": {}},
            "write": {"notes": {"actions": ["set_status"]}},
        }
        await self.f.reload()
        receipt = await self.f.state.call(
            "state.append",
            {
                "material": "other",
                "entry": {"domain": {"body": "cannot be read by this group"}},
            },
            self.f.operator,
        )
        self.assertEqual("committed", receipt["status"])
        readable = await self.f.append("eligible later event")
        await self.f.runtime.reconcile()
        self.assertEqual([readable], [i["task_ref"] for i in self.active()])
        instance = self.active()[0]
        group["permissions"]["read"] = {}
        await self.f.reload()
        await self.f.error(
            "trigger_source_unreadable",
            self.f.runtime.prepare_execution(
                instance["instance_id"], capabilities=self.caps
            ),
        )
        snapshot = await self.f.state.control_snapshot()
        self.assertFalse(snapshot["claims"])
        self.assertFalse(snapshot["executions"])
        self.assertEqual(0, snapshot["budget"]["reserved_tokens"])

    async def test_flow_selection_does_not_reinject_excluded_source_content(self):
        await self.configure()
        await self.f.flow(
            [
                {
                    "id": "select",
                    "mode": "single_round",
                    "output": {"fields": ["material_refs"]},
                },
                {
                    "id": "think",
                    "mode": "single_round",
                    "input_from_step": "select",
                    "state_input": "selected_material_only",
                },
            ]
        )
        await self.f.append("SOURCE SHOULD BE ABSENT IN STEP TWO")
        await self.f.runtime.reconcile()
        instance = self.active()[0]
        first = await self.f.begin(instance["instance_id"])
        self.assertIn("SOURCE SHOULD BE ABSENT", first["prompt"])
        await self.f.finish(first, output={"material_refs": []})
        ended = self.f.runtime.get_execution(first["execution_id"])
        self.assertNotIn("prompt", ended["spec"])
        second = await self.f.begin(instance["instance_id"])
        self.assertNotIn("SOURCE SHOULD BE ABSENT", second["prompt"])
        self.assertIn("本步骤的读取范围不含来源记录正文", second["prompt"])
        await self.f.finish(second)
