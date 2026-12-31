"""Coordinator dispatch stays inside the ordinary state/task channel."""

from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock

from cordate.coordinator import dispatch_research_task
from cordate.errors import ResearchError

import test_runtime
from test_runtime import dump


class _NodeStub:
    """The slice of Node used by coordinator dispatch, backed by RuntimeTests."""

    def __init__(self, case):
        self._case = case

    @property
    def config(self):
        return self._case.config

    @property
    def state(self):
        return self._case.state

    @property
    def runtime(self):
        return self._case.runtime

    def operator(self):
        return self._case.operator


class CoordinatorDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        case = self.case = test_runtime.RuntimeTests()
        await case.asyncSetUp()
        self.addAsyncCleanup(case.asyncTearDown)
        self.node = _NodeStub(case)

    async def configure(self, triggers, *, notes_fields=None):
        self.case.project["triggers"] = triggers
        if notes_fields:
            self.case.notes["domain_fields"].update(notes_fields)
            dump(self.case.root / "states/notes.yaml", self.case.notes)
        await self.case.reload()

    def counts(self):
        records = self.case.store.list_records("notes")
        events = self.case.state._control()["trigger_events"].snapshot()
        return len(records), len(events)

    async def dispatch(self, payload, operation_id):
        return await dispatch_research_task(
            self.node, payload, operation_id=operation_id
        )

    async def test_committed_dispatch_creates_record_and_event_idempotently(self):
        await self.configure({
            "new_note": {"material": "notes", "roles": {"researcher": 1}},
        })
        payload = {"rule": "new_note", "fields": {"body": "coordinator proof"}}
        result = await self.dispatch(payload, "coordinator-op-1")

        self.assertEqual("committed", result["status"])
        self.assertEqual("coordinator-op-1", result["operation_id"])
        self.assertEqual("committed", result["receipt"]["status"])
        self.assertEqual("coordinator-op-1", result["receipt"]["operation_id"])
        self.assertEqual("active_trigger", result["dispatch"]["mode"])
        self.assertEqual(["workers"], result["eligible_groups"])
        self.assertTrue(result["reconcile_requested"])
        self.assertEqual("active_trigger", result["requirements"]["dispatch_mode"])

        record_id = result["result"]["record_ids"][0]
        record = self.case.store.get_record("notes", record_id)
        self.assertEqual("coordinator proof", record["domain"]["body"])
        events = self.case.state._control()["trigger_events"].snapshot()
        matching = [
            event for event in events.values()
            if event["trigger_id"] == "new_note"
            and event["source"] == {"material": "notes", "id": record_id}
        ]
        self.assertEqual(1, len(matching))
        records_before, events_before = self.counts()

        replay = await self.dispatch(payload, "coordinator-op-1")
        self.assertEqual(result["receipt"], replay["receipt"])
        self.assertEqual((records_before, events_before), self.counts())

        with self.assertRaises(ResearchError) as caught:
            await self.dispatch(
                {"rule": "new_note", "fields": {"body": "different"}},
                "coordinator-op-1",
            )
        self.assertEqual("operation_conflict", caught.exception.code)
        self.assertEqual((records_before, events_before), self.counts())

    async def test_review_rule_is_rejected_without_writing(self):
        await self.configure({
            "note_review": {
                "material": "notes",
                "roles": {"researcher": 1},
                "result": ["done"],
            },
        })
        before = self.counts()
        with self.assertRaises(ResearchError) as caught:
            await self.dispatch(
                {"rule": "note_review", "fields": {"body": "please review"}},
                "coordinator-review",
            )
        self.assertEqual("review_rule_not_dispatchable", caught.exception.code)
        self.assertEqual(before, self.counts())

    async def test_replace_draft_reads_requirements_from_translated_replacement(self):
        self.case.project["deployment"]["instance_groups"]["workers"]["capabilities"] = [
            "ui_design"
        ]
        await self.configure({
            "new_note": {"material": "notes", "roles": {"researcher": 1}},
        }, notes_fields={
            "required_capabilities": {
                "type": "array", "items": "string", "description": "capabilities",
            },
        })
        receipt = await self.case.state.call(
            "state.append",
            {"material": "notes", "entry": {"domain": {"body": "draft"}}},
            self.case.operator,
            operation_id="coordinator-replace-seed",
        )
        old_id = receipt["result"]["record_ids"][0]
        result = await self.dispatch(
            {
                "rule": "new_note",
                "fields": {
                    "body": "replacement",
                    "required_capabilities": ["ui_design"],
                },
                "replace_id": old_id,
                "expected_revision": self.case.store.get_record(
                    "notes", old_id
                )["_revision"],
            },
            "coordinator-replace-op",
        )
        self.assertEqual("committed", result["status"])
        self.assertEqual(["ui_design"], result["requirements"]["required_capabilities"])
        new_id = result["result"]["record_ids"][0]
        self.assertNotEqual(old_id, new_id)
        record = self.case.store.get_record("notes", new_id)
        self.assertEqual("replacement", record["domain"]["body"])
        self.assertEqual("void", self.case.store.get_record("notes", old_id)["record_state"])

    async def test_unknown_rule_fixed_conflict_and_no_eligible_instance_write_nothing(self):
        await self.configure({
            "fixed_note": {
                "material": "notes",
                "where": {"domain.body": "fixed"},
                "roles": {"researcher": 1},
            },
            "capability_note": {
                "material": "notes",
                "roles": {"researcher": 1},
            },
            "bad_mode_note": {
                "material": "notes",
                "roles": {"researcher": 1},
            },
        }, notes_fields={
            "required_capabilities": {
                "type": "array", "items": "string", "description": "capabilities",
            },
            "dispatch_mode": {"type": "string", "description": "dispatch mode"},
        })
        before = self.counts()
        with self.assertRaises(ResearchError) as caught:
            await self.dispatch(
                {"rule": "does_not_exist", "fields": {"body": "x"}},
                "coordinator-unknown",
            )
        self.assertEqual("task_rule", caught.exception.code)

        with self.assertRaises(ResearchError) as caught:
            await self.dispatch(
                {"rule": "fixed_note", "fields": {"body": "different"}},
                "coordinator-fixed-conflict",
            )
        self.assertEqual("task_rule_conflict", caught.exception.code)

        with self.assertRaises(ResearchError) as caught:
            await self.dispatch(
                {
                    "rule": "capability_note",
                    "fields": {
                        "body": "needs unavailable capability",
                        "required_capabilities": ["ui_design"],
                    },
                },
                "coordinator-no-eligible",
            )
        self.assertEqual("no_eligible_instance", caught.exception.code)
        self.assertIn("ui_design", caught.exception.details["requirements"]["required_capabilities"])

        with self.assertRaises(ResearchError) as caught:
            await self.dispatch(
                {
                    "rule": "bad_mode_note",
                    "fields": {"body": "bad mode", "dispatch_mode": "push"},
                },
                "coordinator-bad-mode",
            )
        self.assertEqual("invalid_task_requirements", caught.exception.code)
        self.assertEqual(before, self.counts())

    async def test_capability_group_can_receive_matching_task(self):
        self.case.project["deployment"]["instance_groups"]["workers"]["capabilities"] = [
            "ui_design"
        ]
        await self.configure({
            "capability_note": {"material": "notes", "roles": {"researcher": 1}},
        }, notes_fields={
            "required_capabilities": {
                "type": "array", "items": "string", "description": "capabilities",
            },
        })
        result = await self.dispatch(
            {
                "rule": "capability_note",
                "fields": {
                    "body": "design task",
                    "required_capabilities": ["ui_design"],
                },
            },
            "coordinator-capable",
        )
        self.assertEqual("committed", result["status"])
        self.assertEqual(["workers"], result["eligible_groups"])
        self.assertEqual(["ui_design"], result["requirements"]["required_capabilities"])

    async def test_passive_claim_is_reported_without_claiming_an_execution(self):
        await self.configure({
            "passive_note": {"material": "notes", "roles": {"researcher": 1}},
        }, notes_fields={
            "dispatch_mode": {"type": "string", "description": "dispatch mode"},
        })
        result = await self.dispatch(
            {
                "rule": "passive_note",
                "fields": {"body": "waiting in pool", "dispatch_mode": "passive_claim"},
            },
            "coordinator-passive",
        )
        self.assertEqual("committed", result["status"])
        self.assertEqual("passive_claim", result["dispatch"]["mode"])
        self.assertIn("note", result["dispatch"])
        self.assertNotIn("execution", result["dispatch"])

    async def test_passive_claim_dispatch_requires_matching_resident_group(self):
        self.case.project["deployment"]["instance_groups"]["workers"] = {
            "character": "researcher",
            "max_concurrent": 2,
            "model": "test-model",
            "executor": "api",
            "limits": {"round": {"token_limit": 100}},
        }
        await self.configure({
            "passive_note": {"material": "notes", "roles": {"researcher": 1}},
            "active_note": {"material": "notes", "roles": {"researcher": 1}},
        }, notes_fields={
            "dispatch_mode": {"type": "string", "description": "dispatch mode"},
            "max_claims": {"type": "integer", "description": "claim limit"},
        })
        before = self.counts()

        with self.assertRaises(ResearchError) as caught:
            await self.dispatch(
                {
                    "rule": "passive_note",
                    "fields": {
                        "body": "no resident group",
                        "dispatch_mode": "passive_claim",
                    },
                },
                "coordinator-passive-transient",
            )
        self.assertEqual("no_eligible_instance", caught.exception.code)
        self.assertEqual(
            "claim_not_enabled",
            caught.exception.details["reason"],
        )
        self.assertEqual("passive_claim", caught.exception.details["dispatch_mode"])
        self.assertEqual(before, self.counts())

        # Active-trigger dispatch with the same transient group still works.
        active = await self.dispatch(
            {"rule": "active_note", "fields": {"body": "active transient"}},
            "coordinator-active-transient",
        )
        self.assertEqual("committed", active["status"])
        self.assertEqual("active_trigger", active["dispatch"]["mode"])
        self.assertEqual(["workers"], active["eligible_groups"])

        # Opting the transient group in makes it eligible for passive claims.
        self.case.project["deployment"]["instance_groups"]["workers"][
            "claimable"
        ] = True
        await self.case.reload()
        passive = await self.dispatch(
            {
                "rule": "passive_note",
                "fields": {
                    "body": "waiting with opt-in group",
                    "dispatch_mode": "passive_claim",
                    "max_claims": 2,
                },
            },
            "coordinator-passive-transient-claimable",
        )
        self.assertEqual("committed", passive["status"])
        self.assertEqual("passive_claim", passive["dispatch"]["mode"])
        self.assertEqual(["workers"], passive["eligible_groups"])
        self.assertEqual("passive_claim", passive["requirements"]["dispatch_mode"])
        self.assertEqual(2, passive["requirements"]["max_claims"])
        self.assertIn("note", passive["dispatch"])
        self.assertNotIn("execution", passive["dispatch"])
        record_id = passive["result"]["record_ids"][0]
        record = self.case.store.get_record("notes", record_id)
        self.assertEqual(2, record["domain"]["max_claims"])

    async def test_count_group_can_explicitly_opt_out_of_passive_claims(self):
        self.case.project["deployment"]["instance_groups"]["workers"] = {
            "character": "researcher",
            "count": 1,
            "claimable": False,
            "model": "test-model",
            "executor": "api",
            "limits": {"round": {"token_limit": 100}},
        }
        await self.configure({
            "passive_note": {"material": "notes", "roles": {"researcher": 1}},
            "active_note": {"material": "notes", "roles": {"researcher": 1}},
        }, notes_fields={
            "dispatch_mode": {"type": "string", "description": "dispatch mode"},
            "max_claims": {"type": "integer", "description": "claim limit"},
        })
        before = self.counts()

        with self.assertRaises(ResearchError) as caught:
            await self.dispatch(
                {
                    "rule": "passive_note",
                    "fields": {
                        "body": "resident group opted out",
                        "dispatch_mode": "passive_claim",
                        "max_claims": 2,
                    },
                },
                "coordinator-passive-count-disabled",
            )
        self.assertEqual("no_eligible_instance", caught.exception.code)
        self.assertEqual(
            "claim_not_enabled", caught.exception.details["reason"]
        )
        self.assertEqual("passive_claim", caught.exception.details["dispatch_mode"])
        self.assertEqual(before, self.counts())

        # claimable only gates passive claims, never active-trigger tasks.
        active = await self.dispatch(
            {"rule": "active_note", "fields": {"body": "active still allowed"}},
            "coordinator-active-count-disabled",
        )
        self.assertEqual("committed", active["status"])
        self.assertEqual("active_trigger", active["dispatch"]["mode"])
        self.assertEqual(["workers"], active["eligible_groups"])

    async def test_reconcile_failure_does_not_roll_back_committed_task(self):
        await self.configure({
            "new_note": {"material": "notes", "roles": {"researcher": 1}},
        })
        self.node.runtime.reconcile = AsyncMock(
            side_effect=ResearchError("reconcile_unavailable", "runtime unavailable")
        )
        result = await self.dispatch(
            {"rule": "new_note", "fields": {"body": "still committed"}},
            "coordinator-reconcile-error",
        )
        self.assertEqual("committed", result["status"])
        self.assertEqual("committed", result["receipt"]["status"])
        self.assertTrue(result["reconcile_requested"])
        self.assertEqual("reconcile_unavailable", result["reconcile_error"]["code"])
        record_id = result["result"]["record_ids"][0]
        self.assertIsNotNone(self.case.store.get_record("notes", record_id))

    async def test_response_does_not_expose_prompt_or_credentials(self):
        await self.configure({
            "new_note": {"material": "notes", "roles": {"researcher": 1}},
        })
        result = await self.dispatch(
            {"rule": "new_note", "fields": {"body": "public result"}},
            "coordinator-no-leak",
        )
        blob = json.dumps(result, ensure_ascii=False)
        for secret in ("system_prompt", "execution_token", "Original role."):
            self.assertNotIn(secret, blob)
        self.assertNotIn("prompt", blob.lower())
        self.assertNotIn("token", blob.lower())
