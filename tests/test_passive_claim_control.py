"""Shared control semantics for passive-claim task claims."""

from __future__ import annotations

import copy
import unittest

from cordate.errors import ResearchError
from cordate.state.triggers import slot_key

import test_runtime
from test_runtime import CAPS, dump


class PassiveClaimControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        case = self.case = test_runtime.RuntimeTests()
        await case.asyncSetUp()
        self.addAsyncCleanup(case.asyncTearDown)
        case.notes["domain_fields"].update(
            {
                "dispatch_mode": {
                    "type": "string",
                    "description": "Dispatch mode",
                },
                "allowed_roles": {
                    "type": "array",
                    "items": "string",
                    "description": "Allowed role IDs",
                },
                "max_claims": {
                    "type": "integer",
                    "description": "Maximum concurrent passive claims",
                },
            }
        )
        self._slot = 100
        self._operation = 0

    async def configure(self, *, completion=None, roles=None):
        case = self.case
        case.project["triggers"] = {
            "pending_notes": {
                "material": "notes",
                "where": {"status": "pending"},
                "roles": {"researcher": 1} if roles is None else roles,
            }
        }
        if completion is not None:
            case.role["task_completion"] = completion
        dump(case.root / "states/notes.yaml", case.notes)
        await case.reload()

    def next_slot(self):
        self._slot += 1
        return self._slot

    async def append_task(self, body="task", **domain):
        case = self.case
        receipt = await case.state.call(
            "state.append",
            {
                "material": "notes",
                "entry": {
                    "record_type": "item",
                    "domain": {"body": body, **domain},
                },
            },
            case.operator,
        )
        self.assertEqual("committed", receipt["status"], receipt)
        ref = {"material": "notes", "id": receipt["result"]["record_ids"][0]}
        await case.state.ensure_trigger_events()
        return ref

    async def event_for(self, ref):
        events = (await self.snapshot("trigger_events"))["trigger_events"]
        matches = [event for event in events.values() if event["source"] == ref]
        self.assertEqual(1, len(matches), matches)
        return copy.deepcopy(matches[0])

    async def begin_unbound(self):
        instance = self.case.runtime._new_instance(
            "workers", slot=self.next_slot()
        )
        return await self.case.begin(instance["instance_id"])

    def bound_instance(self, event, *, index=0):
        task_key = slot_key(event["id"], "researcher", index)
        binding = {"event_id": event["id"], "index": index, "attempt": 0}
        return self.case.runtime._new_instance(
            "workers",
            slot=self.next_slot(),
            task_key=task_key,
            task_ref=copy.deepcopy(event["source"]),
            trigger=copy.deepcopy(binding),
        )

    def claim_command(
        self,
        spec,
        event,
        *,
        role_id="researcher",
        index=0,
        attempt=0,
        claim_id=None,
    ):
        command = {
            "kind": "claim_task",
            "execution_id": spec["execution_id"],
            "instance_id": spec["instance_id"],
            "node_id": spec["node_id"],
            "role_id": role_id,
            "task_key": slot_key(event["id"], role_id, index),
            "task_ref": copy.deepcopy(event["source"]),
            "trigger": {
                "event_id": event["id"],
                "index": index,
                "attempt": attempt,
            },
        }
        if claim_id is not None:
            command["claim_id"] = claim_id
        return command

    async def submit(self, command, operation_id=None):
        if operation_id is None:
            self._operation += 1
            operation_id = f"passive-control-op-{self._operation}"
        return await self.case.state.submit_control_change(
            command, operation_id=operation_id
        )

    async def committed(self, command, operation_id=None):
        receipt = await self.submit(command, operation_id)
        self.assertEqual("committed", receipt["status"], receipt)
        return receipt

    async def rejected(self, code, command, operation_id=None):
        receipt = await self.submit(command, operation_id)
        self.assertEqual("rejected", receipt["status"], receipt)
        self.assertEqual(code, receipt["error"]["code"], receipt)
        return receipt

    async def snapshot(self, *sections):
        return await self.case.state.control_snapshot(*sections)

    async def end_execution(self, execution_id, operation_id=None):
        return await self.committed(
            {"kind": "end_execution", "execution_id": execution_id},
            operation_id,
        )

    def put_event(self, event):
        self.case.store.put_shared(
            "control/trigger_events/" + event["id"], copy.deepcopy(event)
        )

    def set_project_status(self, status):
        header = self.case.store.get_shared("control")
        header["project"]["status"] = status
        self.case.store.put_shared("control", header)

    def delete_record(self, ref):
        with self.case.store.transaction():
            self.case.store.db.execute(
                "DELETE FROM records WHERE material=? AND owner='shared' AND id=?",
                (ref["material"], ref["id"]),
            )

    async def test_claim_task_writes_passive_claim_without_touching_shared_resources(
        self,
    ):
        await self.configure()
        ref = await self.append_task("claimable", dispatch_mode="passive_claim")
        event = await self.event_for(ref)
        spec = await self.begin_unbound()
        before = await self.snapshot()

        receipt = await self.committed(
            self.claim_command(spec, event), "claim-basic"
        )
        task_key = slot_key(event["id"], "researcher", 0)
        claim = receipt["result"]["claim"]
        self.assertEqual(task_key, receipt["result"]["task_key"])
        self.assertEqual(spec["instance_id"], claim["instance_id"])
        self.assertEqual(spec["node_id"], claim["node_id"])
        self.assertEqual("researcher", claim["role_id"])
        self.assertEqual(f"claim:{spec['execution_id']}", claim["claim_id"])
        self.assertEqual(ref, claim["task_ref"])
        self.assertEqual(
            {"event_id": event["id"], "index": 0, "attempt": 0},
            claim["trigger"],
        )
        self.assertEqual("passive_claim", claim["mode"])
        self.assertIsInstance(claim["claimed_at"], str)
        self.assertTrue(claim["claimed_at"])

        after = await self.snapshot()
        self.assertEqual(claim, after["claims"][task_key])
        execution = after["executions"][spec["execution_id"]]
        self.assertFalse(execution["finished"])
        self.assertIsNone(execution.get("trigger"))
        self.assertIsNone(execution.get("task_ref"))
        self.assertIsNone(execution.get("task_key"))
        self.assertEqual(before["executions"], after["executions"])
        self.assertEqual(before["slots"], after["slots"])
        self.assertEqual(before["budget"], after["budget"])

    async def test_claim_task_idempotency_and_conflicts(self):
        await self.configure()
        ref = await self.append_task("first", dispatch_mode="passive_claim")
        event = await self.event_for(ref)
        spec = await self.begin_unbound()
        command = self.claim_command(spec, event, claim_id="claim-stable")
        task_key = slot_key(event["id"], "researcher", 0)

        first = await self.committed(command, "claim-idempotent-1")
        retry = await self.committed(
            {**copy.deepcopy(command), "claim_id": "claim-other"},
            "claim-idempotent-2",
        )
        self.assertEqual(first["result"]["claim"], retry["result"]["claim"])
        self.assertEqual("claim-stable", retry["result"]["claim"]["claim_id"])
        claims = (await self.snapshot("claims"))["claims"]
        self.assertEqual(1, len(claims))
        self.assertEqual(first["result"]["claim"], claims[task_key])

        other_spec = await self.begin_unbound()
        await self.rejected(
            "task_claimed", self.claim_command(other_spec, event)
        )

        second_ref = await self.append_task(
            "second", dispatch_mode="passive_claim"
        )
        second_event = await self.event_for(second_ref)
        await self.rejected(
            "instance_already_claimed",
            self.claim_command(spec, second_event),
        )
        claims = (await self.snapshot("claims"))["claims"]
        self.assertEqual({task_key}, set(claims))

    async def test_claim_task_validates_execution_grant_and_binding(self):
        await self.configure()
        ref = await self.append_task("execution checks", dispatch_mode="passive_claim")
        event = await self.event_for(ref)
        spec = await self.begin_unbound()
        base = self.claim_command(spec, event)
        task_key = slot_key(event["id"], "researcher", 0)
        binding = {"event_id": event["id"], "index": 0, "attempt": 0}

        await self.rejected(
            "unknown_execution",
            {**copy.deepcopy(base), "execution_id": "missing-execution"},
        )
        for field, value in (
            ("instance_id", "other-instance"),
            ("node_id", "other-node"),
            ("role_id", "other-role"),
        ):
            await self.rejected(
                "execution_conflict",
                {**copy.deepcopy(base), field: value},
            )

        finished = await self.begin_unbound()
        await self.end_execution(finished["execution_id"], "end-finished-grant")
        await self.rejected(
            "execution_finished", self.claim_command(finished, event)
        )

        fenced = await self.begin_unbound()
        await self.committed(
            {
                "kind": "expire_leases",
                "executions": [fenced["execution_id"]],
                "instances": [],
            },
            "fence-for-claim",
        )
        await self.rejected(
            "execution_not_active", self.claim_command(fenced, event)
        )

        bound_instance = self.case.runtime._new_instance(
            "workers",
            slot=self.next_slot(),
            task_key=task_key,
            task_ref=copy.deepcopy(ref),
            trigger=copy.deepcopy(binding),
        )
        bound = await self.case.begin(bound_instance["instance_id"])
        await self.rejected(
            "execution_already_bound", self.claim_command(bound, event)
        )

    async def test_claim_task_rejects_invalid_or_completed_trigger_slot(self):
        await self.configure()
        ref = await self.append_task("slot checks", dispatch_mode="passive_claim")
        event = await self.event_for(ref)
        spec = await self.begin_unbound()
        base = self.claim_command(spec, event)

        missing_trigger = copy.deepcopy(base)
        missing_trigger.pop("trigger")
        await self.rejected("invalid_trigger", missing_trigger)
        for trigger in (
            {"event_id": event["id"], "index": 0},
            {"event_id": event["id"], "index": 0, "attempt": 0, "extra": 1},
            {"event_id": "missing-event", "index": 0, "attempt": 0},
            {"event_id": event["id"], "index": -1, "attempt": 0},
        ):
            await self.rejected(
                "invalid_trigger",
                {**copy.deepcopy(base), "trigger": trigger},
            )
        await self.rejected(
            "invalid_trigger", {**copy.deepcopy(base), "task_key": "wrong-slot"}
        )
        bad_ref = copy.deepcopy(event["source"])
        bad_ref["id"] = "another-task"
        await self.rejected(
            "invalid_trigger", {**copy.deepcopy(base), "task_ref": bad_ref}
        )
        await self.rejected(
            "invalid_trigger", self.claim_command(spec, event, index=1)
        )

        closed = copy.deepcopy(event)
        closed["closed"] = {
            "researcher:0": {
                "instance_id": "other-instance",
                "node_id": "other-node",
                "attempt": 0,
            }
        }
        self.put_event(closed)
        await self.rejected("trigger_completed", base)

        with_results = copy.deepcopy(event)
        with_results["results"] = {
            "researcher:0": {"status": "done", "role": "researcher"}
        }
        self.put_event(with_results)
        await self.rejected("trigger_completed", base)

        resolved = copy.deepcopy(event)
        resolved["resolution"] = {"status": "done", "revision": 2}
        self.put_event(resolved)
        await self.rejected("trigger_completed", base)
        self.put_event(event)

    async def test_claim_task_rejects_ineligible_or_changed_source_record(self):
        await self.configure()
        spec = await self.begin_unbound()

        active_ref = await self.append_task("active trigger task")
        active_event = await self.event_for(active_ref)
        await self.rejected(
            "task_not_claimable", self.claim_command(spec, active_event)
        )

        restricted_ref = await self.append_task(
            "restricted role",
            dispatch_mode="passive_claim",
            allowed_roles=["analyst"],
        )
        restricted_event = await self.event_for(restricted_ref)
        await self.rejected(
            "task_not_claimable", self.claim_command(spec, restricted_event)
        )

        void_ref = await self.append_task(
            "withdrawn", dispatch_mode="passive_claim"
        )
        void_event = await self.event_for(void_ref)
        invalidated = await self.case.state.call(
            "state.invalidate",
            {**void_ref, "reason": "withdrawn"},
            self.case.operator,
        )
        self.assertEqual("committed", invalidated["status"], invalidated)
        await self.rejected(
            "invalid_task", self.claim_command(spec, void_event)
        )

        changed_ref = await self.append_task(
            "changed state", dispatch_mode="passive_claim"
        )
        changed_event = await self.event_for(changed_ref)
        record = self.case.store.get_record("notes", changed_ref["id"])
        record["record_state"] = "archived"
        self.case.store.put_record("notes", "shared", record)
        await self.rejected(
            "invalid_task", self.claim_command(spec, changed_event)
        )

        missing_ref = await self.append_task(
            "missing record", dispatch_mode="passive_claim"
        )
        missing_event = await self.event_for(missing_ref)
        self.delete_record(missing_ref)
        await self.rejected(
            "invalid_task", self.claim_command(spec, missing_event)
        )

    async def test_passive_release_returns_unfinished_task_to_pool(self):
        await self.configure()
        ref = await self.append_task("pooled", dispatch_mode="passive_claim")
        event = await self.event_for(ref)
        task_key = slot_key(event["id"], "researcher", 0)

        first_spec = await self.begin_unbound()
        await self.committed(
            self.claim_command(first_spec, event), "pool-claim-1"
        )
        await self.rejected(
            "execution_active",
            {"kind": "release", "instance_id": first_spec["instance_id"]},
        )
        await self.end_execution(
            first_spec["execution_id"], "pool-end-1"
        )
        await self.committed(
            {"kind": "release", "instance_id": first_spec["instance_id"]},
            "pool-release-1",
        )
        self.assertNotIn(
            task_key, (await self.snapshot("claims"))["claims"]
        )
        current = (await self.snapshot("trigger_events"))["trigger_events"][
            event["id"]
        ]
        self.assertNotIn("researcher:0", current.get("closed", {}))

        second_spec = await self.begin_unbound()
        await self.committed(
            self.claim_command(second_spec, event), "pool-claim-2"
        )
        await self.end_execution(
            second_spec["execution_id"], "pool-end-2"
        )
        await self.committed(
            {
                "kind": "release",
                "instance_id": second_spec["instance_id"],
                "task_key": "unrelated-task",
            },
            "pool-release-unrelated",
        )
        self.assertIn(
            task_key, (await self.snapshot("claims"))["claims"]
        )
        await self.committed(
            {
                "kind": "release",
                "instance_id": second_spec["instance_id"],
                "task_key": task_key,
            },
            "pool-release-2",
        )
        self.assertNotIn(
            task_key, (await self.snapshot("claims"))["claims"]
        )
        current = (await self.snapshot("trigger_events"))["trigger_events"][
            event["id"]
        ]
        self.assertNotIn("researcher:0", current.get("closed", {}))

        third_spec = await self.begin_unbound()
        reclaimed = await self.committed(
            self.claim_command(third_spec, event, claim_id="reclaimed"),
            "pool-claim-3",
        )
        self.assertEqual(
            "reclaimed", reclaimed["result"]["claim"]["claim_id"]
        )
        current = (await self.snapshot("trigger_events"))["trigger_events"][
            event["id"]
        ]
        self.assertNotIn("researcher:0", current.get("closed", {}))

    async def test_passive_release_closes_terminal_claims(self):
        await self.configure(completion={"status_in": ["done"]})

        async def scenario(
            name, *, mutate_event=None, mutate_record=None, delete_source=False
        ):
            ref = await self.append_task(name, dispatch_mode="passive_claim")
            event = await self.event_for(ref)
            spec = await self.begin_unbound()
            await self.committed(
                self.claim_command(spec, event), f"terminal-claim-{name}"
            )
            await self.end_execution(
                spec["execution_id"], f"terminal-end-{name}"
            )
            if mutate_event is not None:
                changed = copy.deepcopy(event)
                mutate_event(changed)
                self.put_event(changed)
            if mutate_record is not None:
                record = self.case.store.get_record("notes", ref["id"])
                mutate_record(record)
                self.case.store.put_record("notes", "shared", record)
            if delete_source:
                self.delete_record(ref)
            task_key = slot_key(event["id"], "researcher", 0)
            await self.committed(
                {
                    "kind": "release",
                    "instance_id": spec["instance_id"],
                    "task_key": task_key,
                },
                f"terminal-release-{name}",
            )
            self.assertNotIn(
                task_key, (await self.snapshot("claims"))["claims"]
            )
            current = (await self.snapshot("trigger_events"))[
                "trigger_events"
            ][event["id"]]
            self.assertIn("researcher:0", current["closed"])
            self.assertEqual(
                {
                    "instance_id": spec["instance_id"],
                    "node_id": spec["node_id"],
                    "attempt": 0,
                },
                current["closed"]["researcher:0"],
            )

        await scenario(
            "resolution",
            mutate_event=lambda event: event.__setitem__(
                "resolution", {"status": "done"}
            ),
        )
        await scenario(
            "results",
            mutate_event=lambda event: event.__setitem__(
                "results", {"researcher:0": {"status": "done"}}
            ),
        )
        await scenario(
            "completion",
            mutate_record=lambda record: record.__setitem__("status", "done"),
        )
        await scenario(
            "void",
            mutate_record=lambda record: record.__setitem__(
                "record_state", "void"
            ),
        )
        await scenario("missing", delete_source=True)

    async def test_expire_leases_drops_passive_claim_without_closing_event(self):
        await self.configure()
        ref = await self.append_task("expired", dispatch_mode="passive_claim")
        event = await self.event_for(ref)
        spec = await self.begin_unbound()
        task_key = slot_key(event["id"], "researcher", 0)
        await self.committed(
            self.claim_command(spec, event), "expire-claim"
        )
        await self.committed(
            {
                "kind": "expire_leases",
                "executions": [spec["execution_id"]],
                "instances": [spec["instance_id"]],
            },
            "expire-passive",
        )
        after = await self.snapshot()
        self.assertNotIn(task_key, after["claims"])
        self.assertNotIn(spec["instance_id"], after["slots"])
        self.assertTrue(after["executions"][spec["execution_id"]]["fenced"])
        current = after["trigger_events"][event["id"]]
        self.assertNotIn("researcher:0", current.get("closed", {}))

    async def test_settle_release_claim_uses_passive_terminal_rule(self):
        await self.configure(completion={"status_in": ["done"]})
        ref = await self.append_task("settle pooled", dispatch_mode="passive_claim")
        event = await self.event_for(ref)
        task_key = slot_key(event["id"], "researcher", 0)
        binding = {"event_id": event["id"], "index": 0, "attempt": 0}

        first_instance = self.case.runtime._new_instance(
            "workers",
            slot=self.next_slot(),
            task_key=task_key,
            task_ref=copy.deepcopy(ref),
            trigger=copy.deepcopy(binding),
        )
        first = await self.case.begin(first_instance["instance_id"])
        await self.committed(
            {
                "kind": "settle",
                "execution_id": first["execution_id"],
                "report_seq": 0,
                "usage": {"tokens": 0, "execution_seconds": 0},
                "finished": True,
                "release_claim": True,
                "release_slot": True,
            },
            "settle-passive-open",
        )
        after = await self.snapshot("claims", "trigger_events")
        self.assertNotIn(task_key, after["claims"])
        self.assertNotIn(
            "researcher:0",
            after["trigger_events"][event["id"]].get("closed", {}),
        )

        record = self.case.store.get_record("notes", ref["id"])
        record["status"] = "done"
        self.case.store.put_record("notes", "shared", record)
        second_instance = self.case.runtime._new_instance(
            "workers",
            slot=self.next_slot(),
            task_key=task_key,
            task_ref=copy.deepcopy(ref),
            trigger=copy.deepcopy(binding),
        )
        second = await self.case.begin(second_instance["instance_id"])
        await self.committed(
            {
                "kind": "settle",
                "execution_id": second["execution_id"],
                "report_seq": 0,
                "usage": {"tokens": 0, "execution_seconds": 0},
                "finished": True,
                "release_claim": True,
                "release_slot": True,
            },
            "settle-passive-terminal",
        )
        after = await self.snapshot("claims", "trigger_events")
        self.assertNotIn(task_key, after["claims"])
        self.assertEqual(
            {
                "instance_id": second_instance["instance_id"],
                "node_id": second["node_id"],
                "attempt": 0,
            },
            after["trigger_events"][event["id"]]["closed"]["researcher:0"],
        )

    async def test_active_trigger_release_keeps_original_close_behavior(self):
        await self.configure()
        ref = await self.append_task("active task")
        event = await self.event_for(ref)
        task_key = slot_key(event["id"], "researcher", 0)
        binding = {"event_id": event["id"], "index": 0, "attempt": 0}
        instance = self.case.runtime._new_instance(
            "workers",
            slot=self.next_slot(),
            task_key=task_key,
            task_ref=copy.deepcopy(ref),
            trigger=copy.deepcopy(binding),
        )
        spec = await self.case.begin(instance["instance_id"])
        claim = (await self.snapshot("claims"))["claims"][task_key]
        self.assertNotIn("mode", claim)

        await self.end_execution(spec["execution_id"], "active-end")
        await self.committed(
            {"kind": "release", "instance_id": instance["instance_id"]},
            "active-release",
        )
        after = await self.snapshot()
        self.assertNotIn(task_key, after["claims"])
        current = after["trigger_events"][event["id"]]
        self.assertEqual(
            {
                "instance_id": instance["instance_id"],
                "node_id": spec["node_id"],
                "attempt": 0,
            },
            current["closed"]["researcher:0"],
        )

    async def test_admit_creates_passive_claim_with_mode(self):
        await self.configure()
        ref = await self.append_task(
            "admitted passive", dispatch_mode="passive_claim"
        )
        event = await self.event_for(ref)
        task_key = slot_key(event["id"], "researcher", 0)
        binding = {"event_id": event["id"], "index": 0, "attempt": 0}
        instance = self.case.runtime._new_instance(
            "workers",
            slot=self.next_slot(),
            task_key=task_key,
            task_ref=copy.deepcopy(ref),
            trigger=copy.deepcopy(binding),
        )
        spec = await self.case.begin(instance["instance_id"])
        claim = (await self.snapshot("claims"))["claims"][task_key]
        self.assertEqual("passive_claim", claim["mode"])
        self.assertEqual(f"claim:{spec['execution_id']}", claim["claim_id"])
        self.assertEqual(ref, claim["task_ref"])
        self.assertEqual(binding, claim["trigger"])
        self.assertEqual(
            {
                "instance_id",
                "node_id",
                "role_id",
                "claim_id",
                "task_ref",
                "trigger",
                "mode",
            },
            set(claim),
        )

    async def test_admit_reuses_existing_passive_claim_without_rewriting(self):
        await self.configure()
        ref = await self.append_task(
            "existing passive", dispatch_mode="passive_claim"
        )
        event = await self.event_for(ref)
        task_key = slot_key(event["id"], "researcher", 0)
        binding = {"event_id": event["id"], "index": 0, "attempt": 0}
        spec = await self.begin_unbound()
        claimed = await self.committed(
            self.claim_command(spec, event, claim_id="keep-this-claim"),
            "reuse-initial-claim",
        )
        original = claimed["result"]["claim"]
        await self.end_execution(spec["execution_id"], "reuse-end")

        admit = {
            "kind": "admit",
            "execution_id": "passive-admit-reuse",
            "instance_id": spec["instance_id"],
            "node_id": spec["node_id"],
            "role_id": "researcher",
            "owner": "local",
            "task_key": task_key,
            "task_ref": copy.deepcopy(ref),
            "trigger": copy.deepcopy(binding),
            "tokens_reservation": 0,
            "seconds_reservation": 0,
            "model_admission": copy.deepcopy(CAPS["model_admission"]),
        }
        await self.committed(admit, "reuse-admit")
        after = await self.snapshot("claims", "executions")
        self.assertEqual(1, len(after["claims"]))
        self.assertEqual(original, after["claims"][task_key])
        self.assertEqual("keep-this-claim", after["claims"][task_key]["claim_id"])
        self.assertEqual("passive_claim", after["claims"][task_key]["mode"])
        self.assertIn("passive-admit-reuse", after["executions"])

    async def test_claim_task_checks_project_status(self):
        await self.configure()
        ref = await self.append_task("project status", dispatch_mode="passive_claim")
        event = await self.event_for(ref)
        spec = await self.begin_unbound()
        self.set_project_status("paused")
        await self.rejected(
            "project_stopped", self.claim_command(spec, event)
        )
        self.set_project_status("budget_exhausted")
        receipt = await self.committed(
            self.claim_command(spec, event), "claim-budget-exhausted"
        )
        self.assertEqual("passive_claim", receipt["result"]["claim"]["mode"])

    async def test_claim_task_max_claims_one_enforces_total_and_idempotent_retry(
        self,
    ):
        await self.configure(roles={"researcher": 2})
        ref = await self.append_task(
            "limited", dispatch_mode="passive_claim", max_claims=1
        )
        event = await self.event_for(ref)
        self.assertEqual(2, event["roles"]["researcher"])
        first_spec = await self.begin_unbound()
        second_spec = await self.begin_unbound()

        first = await self.committed(
            self.claim_command(
                first_spec, event, index=0, claim_id="first-claim"
            ),
            "max-one-first",
        )
        claim = first["result"]["claim"]
        first_key = slot_key(event["id"], "researcher", 0)
        self.assertEqual(first_key, first["result"]["task_key"])

        # Same instance and slot retry returns the original claim even at limit.
        retry = await self.committed(
            self.claim_command(
                first_spec, event, index=0, claim_id="ignored-claim"
            ),
            "max-one-retry",
        )
        self.assertEqual(claim, retry["result"]["claim"])
        self.assertEqual("first-claim", retry["result"]["claim"]["claim_id"])
        self.assertEqual(
            {first_key}, set((await self.snapshot("claims"))["claims"])
        )

        # Another slot on the same task still consumes the shared total limit.
        rejected = await self.rejected(
            "claim_limit_reached",
            self.claim_command(second_spec, event, index=1),
            "max-one-second-slot",
        )
        self.assertEqual({"max_claims": 1}, rejected["error"]["details"])
        self.assertEqual(
            {first_key}, set((await self.snapshot("claims"))["claims"])
        )

        # Ending and releasing A's claim frees the limit for B to reclaim.
        await self.end_execution(first_spec["execution_id"], "max-one-end")
        await self.committed(
            {"kind": "release", "instance_id": first_spec["instance_id"]},
            "max-one-release",
        )
        self.assertEqual({}, (await self.snapshot("claims"))["claims"])
        reclaimed = await self.committed(
            self.claim_command(
                second_spec, event, index=1, claim_id="second-claim"
            ),
            "max-one-reclaim",
        )
        second_key = slot_key(event["id"], "researcher", 1)
        self.assertEqual(second_key, reclaimed["result"]["task_key"])
        self.assertEqual("second-claim", reclaimed["result"]["claim"]["claim_id"])
        self.assertEqual(
            {second_key}, set((await self.snapshot("claims"))["claims"])
        )

    async def test_claim_task_max_claims_zero_rejects_even_the_first_claim(self):
        await self.configure()
        ref = await self.append_task(
            "zero claims", dispatch_mode="passive_claim", max_claims=0
        )
        event = await self.event_for(ref)
        spec = await self.begin_unbound()
        receipt = await self.rejected(
            "claim_limit_reached",
            self.claim_command(spec, event),
            "max-zero-claim",
        )
        self.assertEqual({"max_claims": 0}, receipt["error"]["details"])
        self.assertEqual({}, (await self.snapshot("claims"))["claims"])

    async def test_claim_task_max_claims_two_allows_two_then_rejects_third(self):
        await self.configure(roles={"researcher": 3})
        ref = await self.append_task(
            "two claims", dispatch_mode="passive_claim", max_claims=2
        )
        event = await self.event_for(ref)
        specs = [await self.begin_unbound() for _ in range(3)]

        first = await self.committed(
            self.claim_command(specs[0], event, index=0), "max-two-first"
        )
        second = await self.committed(
            self.claim_command(specs[1], event, index=1), "max-two-second"
        )
        first_key = slot_key(event["id"], "researcher", 0)
        second_key = slot_key(event["id"], "researcher", 1)
        self.assertEqual(first_key, first["result"]["task_key"])
        self.assertEqual(second_key, second["result"]["task_key"])

        receipt = await self.rejected(
            "claim_limit_reached",
            self.claim_command(specs[2], event, index=2),
            "max-two-third",
        )
        self.assertEqual({"max_claims": 2}, receipt["error"]["details"])
        self.assertEqual(
            {first_key, second_key},
            set((await self.snapshot("claims"))["claims"]),
        )

    async def test_admit_enforces_task_max_claims_when_creating_passive_claim(
        self,
    ):
        await self.configure(roles={"researcher": 2})
        ref = await self.append_task(
            "admit limited", dispatch_mode="passive_claim", max_claims=1
        )
        event = await self.event_for(ref)
        task_key = slot_key(event["id"], "researcher", 0)

        first_instance = self.bound_instance(event, index=0)
        first_spec = await self.case.begin(first_instance["instance_id"])
        claims = (await self.snapshot("claims"))["claims"]
        self.assertEqual({task_key}, set(claims))
        self.assertEqual("passive_claim", claims[task_key]["mode"])
        self.assertEqual(
            f"claim:{first_spec['execution_id']}",
            claims[task_key]["claim_id"],
        )

        second_instance = self.bound_instance(event, index=1)
        with self.assertRaises(ResearchError) as caught:
            await self.case.begin(second_instance["instance_id"])
        self.assertEqual(
            "admission_rejected", caught.exception.code, caught.exception.to_dict()
        )
        error = caught.exception.details["error"]
        self.assertEqual("claim_limit_reached", error["code"])
        self.assertEqual({"max_claims": 1}, error["details"])
        after = await self.snapshot("claims", "executions")
        self.assertEqual({task_key: claims[task_key]}, after["claims"])
        self.assertEqual(1, len(after["executions"]))
        self.assertFalse(
            any(
                execution["instance_id"] == second_instance["instance_id"]
                for execution in after["executions"].values()
            )
        )

    async def test_claim_task_rejects_invalid_max_claims_on_source_record(self):
        await self.configure()
        ref = await self.append_task(
            "invalid max claims", dispatch_mode="passive_claim", max_claims=1
        )
        event = await self.event_for(ref)
        spec = await self.begin_unbound()
        record = self.case.store.get_record("notes", ref["id"])
        for value in (-1, True, "1", 1.5):
            with self.subTest(value=value):
                record["domain"]["max_claims"] = value
                self.case.store.put_record("notes", "shared", record)
                receipt = await self.rejected(
                    "invalid_task_requirements",
                    self.claim_command(spec, event),
                )
                self.assertEqual(
                    {"field": "max_claims"}, receipt["error"]["details"]
                )
        self.assertEqual({}, (await self.snapshot("claims"))["claims"])


if __name__ == "__main__":
    unittest.main()
