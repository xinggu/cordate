"""Passive-claim pool tools, grant binding, and runtime dispatch integration."""

from __future__ import annotations

import asyncio
import copy
import unittest

from cordate.config import load_project
from cordate.config.loader import CLAIM_TOOLS
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.state.triggers import slot_key, slot_label
from cordate.task_center import decode_task_id, encode_task_id, task_center_detail
from cordate.task_requirements import requirements_from_record
from cordate.tools import tasks as task_tools
from cordate.util import canonical_json

import test_runtime
from test_runtime import CAPS, dump


class PassiveClaimTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.case = test_runtime.RuntimeTests()
        await self.case.asyncSetUp()
        self.addAsyncCleanup(self.case.asyncTearDown)
        self.call_number = 0
        self.case.notes["domain_fields"].update(
            {
                "required_capabilities": {
                    "type": "array",
                    "items": "string",
                    "description": "Required capability labels",
                },
                "allowed_roles": {
                    "type": "array",
                    "items": "string",
                    "description": "Allowed role IDs",
                },
                "allowed_models": {
                    "type": "array",
                    "items": "string",
                    "description": "Allowed model IDs",
                },
                "allowed_executors": {
                    "type": "array",
                    "items": "string",
                    "description": "Allowed executor IDs or kinds",
                },
                "dispatch_mode": {
                    "type": "string",
                    "description": "Dispatch mode",
                },
                "max_claims": {
                    "type": "integer",
                    "description": "Maximum live passive claims for one task",
                },
                "prompt": {
                    "type": "string",
                    "description": "Optional visible prompt field",
                },
                "token": {
                    "type": "string",
                    "description": "Optional sensitive-looking field",
                },
            }
        )
        dump(self.case.root / "states/notes.yaml", self.case.notes)

    # ------------------------------------------------------------------
    # Fixtures

    async def save_and_reload(self):
        case = self.case
        dump(case.root / "project.yaml", case.project)
        dump(case.root / "characters/researcher.yaml", case.role)
        dump(case.root / "states/notes.yaml", case.notes)
        case.config = load_project(case.root)
        await case.runtime.reload(case.config)

    def resident_group(self, count=1, capabilities=("ui_design",), **extra):
        group = {
            "character": "researcher",
            "count": count,
            "model": "test-model",
            "executor": "api",
            "capabilities": list(capabilities),
            "limits": {"round": {"token_limit": 100}},
        }
        group.update(extra)
        return group

    def max_concurrent_group(
        self,
        max_concurrent=1,
        *,
        claimable=True,
        capabilities=("ui_design",),
        tools=None,
        **extra,
    ):
        group = {
            "character": "researcher",
            "max_concurrent": max_concurrent,
            "model": "test-model",
            "executor": "api",
            "capabilities": list(capabilities),
            "limits": {"round": {"token_limit": 100}},
        }
        if claimable is not None:
            group["claimable"] = claimable
        if tools is not None:
            group["tools"] = list(tools)
        group.update(extra)
        return group

    def active_group_instances(self, group_id):
        return [
            instance
            for instance in self.case.runtime.list_instances(include_history=False)
            if instance["group_id"] == group_id and instance["status"] != "closed"
        ]

    def configure_role(self):
        case = self.case
        case.role["capabilities"] = ["ui_design", "analysis", "math"]
        case.role["tools"] = [
            "state.get",
            "state.query",
            "state.append",
            "state.update",
            "state.set_status",
            "task.reply",
            "task.available",
            "task.claim",
        ]
        case.role["permissions"] = {
            "read": {"notes": {}},
            "write": {"notes": {"actions": ["append", "set_status"]}},
        }

    def configure_trigger(self, *, material="notes", result=None):
        rule = {
            "material": material,
            "where": {"status": "pending"},
            "roles": {"researcher": 1},
        }
        if result is not None:
            rule["result"] = list(result)
        return rule

    async def append_task(self, body="task", material="notes", **domain):
        receipt = await self.case.state.call(
            "state.append",
            {
                "material": material,
                "entry": {"record_type": "item", "domain": {"body": body, **domain}},
            },
            self.case.operator,
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return {"material": material, "id": receipt["result"]["record_ids"][0]}

    async def ensure_events(self):
        await self.case.state.ensure_trigger_events()

    async def event_for(self, ref, trigger_id="pending_notes"):
        snapshot = await self.case.state.control_snapshot("trigger_events")
        matches = [
            event
            for event in snapshot["trigger_events"].values()
            if event.get("source") == ref
            and event.get("trigger_id") == trigger_id
            and not event.get("superseded")
        ]
        self.assertEqual(1, len(matches), matches)
        return matches[0]

    def instance_by_slot(self, slot):
        matches = [
            instance
            for instance in self.case.runtime.list_instances(include_history=False)
            if instance.get("slot") == slot and instance["status"] != "closed"
        ]
        self.assertEqual(1, len(matches), matches)
        return matches[0]

    async def begin(self, instance_id):
        return await self.case.begin(instance_id)

    async def call(self, spec, tool, arguments, call_id=None):
        if call_id is None:
            self.call_number += 1
            call_id = f"passive-{self.call_number}"
        runtime = self.case.runtime
        execution_id = spec["execution_id"]
        return await self.case.tools.invoke(
            tool,
            arguments,
            runtime.execution_principal(execution_id),
            call_id,
            toolset=runtime.execution_toolset(execution_id),
        )

    async def claim(self, spec, task_id, call_id=None):
        response = await self.call(spec, "task.claim", {"task_id": task_id}, call_id)
        self.assertEqual("completed", response["status"], response)
        self.assertEqual("committed", response["result"]["status"], response)
        self.assertTrue(response["result"]["next_round"])
        return response

    def assert_error_code(self, response, expected):
        if response.get("status") == "failed":
            code = response.get("error", {}).get("code")
        else:
            self.assertEqual("rejected", response.get("result", {}).get("status"), response)
            code = response.get("result", {}).get("error", {}).get("code")
        self.assertEqual(expected, code, response)

    # ------------------------------------------------------------------
    # Tests

    async def test_reconcile_skips_passive_claim_and_keeps_active_trigger(self):
        case = self.case
        case.role["capabilities"] = ["ui_design"]
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(1)
        case.project["deployment"]["instance_groups"]["triggered"] = {
            "character": "researcher",
            "max_concurrent": 2,
            "model": "test-model",
            "executor": "api",
            "capabilities": ["ui_design"],
        }
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()
        passive = await self.append_task(
            "passive", dispatch_mode="passive_claim", required_capabilities=["ui_design"]
        )
        active = await self.append_task("active", required_capabilities=["ui_design"])
        await case.runtime.reconcile()
        instances = case.runtime.list_instances(include_history=False)
        self.assertEqual(
            [],
            [
                instance
                for instance in instances
                if instance.get("task_ref") == passive and instance["status"] != "closed"
            ],
        )
        candidates = [
            instance
            for instance in instances
            if instance.get("task_ref") == active and instance["status"] != "closed"
        ]
        self.assertTrue(candidates, instances)
        self.assertTrue(all(item["group_id"] == "triggered" for item in candidates))
        event = await self.event_for(passive)
        snapshot = await case.state.control_snapshot()
        self.assertIn(event["id"], snapshot["trigger_events"])
        self.assertNotIn(slot_key(event["id"], "researcher", 0), snapshot["claims"])

    async def test_claim_tools_require_explicit_selection_resident_group_and_triggers(self):
        case = self.case
        case.role["capabilities"] = ["ui_design"]
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(1)
        case.project["deployment"]["instance_groups"]["triggered"] = {
            "character": "researcher",
            "max_concurrent": 2,
            "model": "test-model",
            "executor": "api",
            "capabilities": ["ui_design"],
        }
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        def principal_for(resolved):
            return Principal(
                case.config.project_id,
                case.config.node_id,
                "researcher",
                "gate-instance",
                "gate-execution",
                permission_layers=tuple(resolved["permissions_layers"]),
            )

        resolved = case.config.resolve("workers")
        principal = principal_for(resolved)
        all_tools = case.tools.resolve_tools(resolved, principal)
        self.assertFalse(CLAIM_TOOLS & all_tools.ids)

        case.role["tools"] = ["task.available", "task.claim", "state.get"]
        await self.save_and_reload()
        resolved = case.config.resolve("workers")
        principal = principal_for(resolved)
        selected = case.tools.resolve_tools(resolved, principal)
        self.assertTrue(CLAIM_TOOLS <= selected.ids)
        descriptors = case.tools.configured_descriptors(resolved)
        self.assertTrue(CLAIM_TOOLS <= {item["id"] for item in descriptors})

        triggered = case.tools.resolve_tools(case.config.resolve("triggered"), principal)
        self.assertFalse(CLAIM_TOOLS & triggered.ids)

        case.project["triggers"] = {}
        await self.save_and_reload()
        no_triggers = case.tools.resolve_tools(case.config.resolve("workers"), principal)
        self.assertFalse(CLAIM_TOOLS & no_triggers.ids)

        case.role["tools"] = "all"
        case.project["deployment"]["instance_groups"]["workers"]["tools"] = [
            "task.available",
            "task.claim",
        ]
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()
        group_selected = case.tools.resolve_tools(
            case.config.resolve("workers"), principal
        )
        self.assertTrue(CLAIM_TOOLS <= group_selected.ids)

        case.project["deployment"]["instance_groups"]["workers"].pop("tools", None)
        case.role["tools"] = "all"
        case.role["required_tools"] = ["task.claim"]
        await self.save_and_reload()
        with self.assertRaises(ResearchError) as caught:
            case.tools.resolve_tools(case.config.resolve("workers"), principal)
        self.assertEqual("required_tool", caught.exception.code)
        case.role.pop("required_tools", None)

        case.role["tools"] = ["task.available", "task.claim", "state.get"]
        await self.save_and_reload()
        resolved = case.config.resolve("workers")
        principal = principal_for(resolved)
        live = case.tools.resolve_tools(resolved, principal)
        self.assertTrue(CLAIM_TOOLS <= case.tools._current_allowed(principal, live))

        original_config = case.config
        case.role["tools"] = "all"
        dump(case.root / "characters/researcher.yaml", case.role)
        case.tools.set_config(load_project(case.root))
        self.assertFalse(CLAIM_TOOLS & case.tools._current_allowed(principal, live))

        case.role["tools"] = ["task.available", "task.claim", "state.get"]
        case.project["triggers"] = {}
        dump(case.root / "characters/researcher.yaml", case.role)
        dump(case.root / "project.yaml", case.project)
        case.tools.set_config(load_project(case.root))
        self.assertFalse(CLAIM_TOOLS & case.tools._current_allowed(principal, live))
        case.tools.set_config(original_config)

    async def test_available_lists_only_eligible_readable_open_passive_seats(self):
        case = self.case
        self.configure_role()
        case.role["task_completion"] = {
            "material": "notes",
            "status_in": ["done"],
        }
        dump(
            case.root / "states/secret_notes.yaml",
            {
                "name": "Secret Notes",
                "kind": "list",
                "scope": "shared",
                "status_values": ["pending", "done"],
                "initial_status": "pending",
                "status_transitions": [{"from": ["pending"], "to": "done"}],
                "domain_fields": {
                    "body": {
                        "type": "string",
                        "required": True,
                        "description": "body",
                    },
                    "required_capabilities": {
                        "type": "array",
                        "items": "string",
                        "description": "Required capability labels",
                    },
                    "dispatch_mode": {
                        "type": "string",
                        "description": "Dispatch mode",
                    },
                },
            },
        )
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(
            3, capabilities=["ui_design"]
        )
        case.role["permissions"]["read"]["secret_notes"] = {"records": "own_authored"}
        case.project["triggers"] = {
            "pending_notes": self.configure_trigger(),
            "secret_notes": self.configure_trigger(material="secret_notes"),
        }
        await self.save_and_reload()

        eligible1 = await self.append_task(
            "Eligible UI task 1",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            prompt="SECRET_PROMPT_X",
            token="SECRET_TOKEN_Y",
        )
        eligible2 = await self.append_task(
            "Eligible UI task 2",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            allowed_roles=["researcher"],
        )
        wrong_cap = await self.append_task(
            "Math task",
            dispatch_mode="passive_claim",
            required_capabilities=["math"],
        )
        wrong_role = await self.append_task(
            "Analyst task", dispatch_mode="passive_claim", allowed_roles=["analyst"]
        )
        active = await self.append_task("Active task")
        claimed = await self.append_task(
            "Claimed task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        completed = await self.append_task(
            "Completed task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        secret = await self.append_task(
            "Secret task",
            material="secret_notes",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.ensure_events()

        inst_a = self.instance_by_slot(0)
        inst_b = self.instance_by_slot(1)
        inst_c = self.instance_by_slot(2)

        spec_a = await self.begin(inst_a["instance_id"])
        await self.claim(spec_a, encode_task_id("notes", claimed["id"]))

        spec_b = await self.begin(inst_b["instance_id"])
        await self.claim(spec_b, encode_task_id("notes", completed["id"]))
        await case.finish(spec_b)
        await case.runtime.reconcile()
        spec_b2 = await self.begin(inst_b["instance_id"])
        reply = await self.call(spec_b2, "task.reply", {"result": "done"})
        self.assertEqual("completed", reply["status"], reply)
        self.assertEqual("committed", reply["result"]["status"], reply)
        await case.finish(spec_b2)
        await case.runtime.reconcile()
        self.assertEqual("closed", case.runtime._instance(inst_b["instance_id"])["status"])

        spec_c = await self.begin(inst_c["instance_id"])
        before_claims = (await case.state.control_snapshot("claims"))["claims"]
        response = await self.call(spec_c, "task.available", {})
        self.assertEqual("completed", response["status"], response)
        items = response["result"]["items"]
        self.assertEqual({eligible1["id"], eligible2["id"]}, {item["record_id"] for item in items})
        self.assertEqual(2, len(items))
        item = next(row for row in items if row["record_id"] == eligible1["id"])
        self.assertEqual("notes", item["material"])
        self.assertEqual("Eligible UI task 1", item["title"])
        self.assertEqual("pending_notes", item["rule_id"])
        self.assertEqual("researcher", item["role_id"])
        self.assertEqual(0, item["index"])
        self.assertEqual(
            {
                "required_capabilities",
                "allowed_roles",
                "allowed_models",
                "allowed_executors",
                "dispatch_mode",
                "max_claims",
            },
            set(item["requirements"]),
        )
        self.assertEqual(["ui_design"], item["requirements"]["required_capabilities"])
        self.assertEqual("passive_claim", item["requirements"]["dispatch_mode"])
        self.assertIsNone(item["requirements"]["max_claims"])
        self.assertIn("created_at", item)
        self.assertEqual(("notes", eligible1["id"]), decode_task_id(item["task_id"]))
        event = await self.event_for(eligible1)
        self.assertEqual(event["id"], item["event_id"])
        for absent in (wrong_cap, wrong_role, active, claimed, completed, secret):
            self.assertNotIn(absent["id"], {row["record_id"] for row in items})
        encoded = canonical_json(response)
        self.assertNotIn("SECRET_PROMPT_X", encoded)
        self.assertNotIn("SECRET_TOKEN_Y", encoded)
        after_claims = (await case.state.control_snapshot("claims"))["claims"]
        self.assertEqual(before_claims, after_claims)
        limited = await self.call(spec_c, "task.available", {"limit": 1})
        self.assertEqual(1, len(limited["result"]["items"]))
        principal = case.runtime.execution_principal(spec_c["execution_id"])
        clamped_low = task_tools.available_claimable(case.state, principal, {"limit": 0})
        self.assertEqual(1, len(clamped_low["items"]))
        clamped_high = task_tools.available_claimable(case.state, principal, {"limit": 500})
        self.assertEqual(2, len(clamped_high["items"]))

    async def test_claim_commits_binds_local_instance_and_arbitrates_race(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(
            3, capabilities=["ui_design"]
        )
        case.project["deployment"]["instance_groups"]["volatile"] = {
            "character": "researcher",
            "max_concurrent": 2,
            "model": "test-model",
            "executor": "api",
            "capabilities": ["ui_design"],
        }
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        eligible = await self.append_task(
            "Eligible task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        other = await self.append_task(
            "Other task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        active = await self.append_task("Active task")
        ineligible = await self.append_task(
            "Math task",
            dispatch_mode="passive_claim",
            required_capabilities=["math"],
        )
        wrong_role = await self.append_task(
            "Analyst task", dispatch_mode="passive_claim", allowed_roles=["analyst"]
        )
        wrong_model = await self.append_task(
            "Other model task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            allowed_models=["other-model"],
        )
        race = await self.append_task(
            "Race task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.ensure_events()

        def task_id(ref):
            return encode_task_id(ref["material"], ref["id"])

        inst_a = self.instance_by_slot(0)
        inst_b = self.instance_by_slot(1)
        inst_c = self.instance_by_slot(2)
        spec_a = await self.begin(inst_a["instance_id"])
        self.assertEqual({}, (await case.state.control_snapshot("claims"))["claims"])

        self.assert_error_code(
            await self.call(spec_a, "task.claim", {"task_id": task_id(active)}),
            "task_not_claimable",
        )
        self.assert_error_code(
            await self.call(spec_a, "task.claim", {"task_id": task_id(ineligible)}),
            "eligibility_denied",
        )
        self.assert_error_code(
            await self.call(spec_a, "task.claim", {"task_id": task_id(wrong_role)}),
            "eligibility_denied",
        )
        self.assert_error_code(
            await self.call(spec_a, "task.claim", {"task_id": task_id(wrong_model)}),
            "eligibility_denied",
        )
        with self.assertRaises(ResearchError) as caught:
            task_tools.available_claimable(case.state, case.operator, {})
        self.assertEqual("claim_requires_resident_instance", caught.exception.code)
        with self.assertRaises(ResearchError) as caught:
            await task_tools.claim_passive_task(
                case.state,
                case.operator,
                {"task_id": task_id(eligible)},
                operation_id="op-operator",
            )
        self.assertEqual("claim_requires_resident_instance", caught.exception.code)
        self.assert_error_code(
            await self.call(
                spec_a,
                "task.claim",
                {"task_id": task_id(eligible), "task_key": "forged"},
            ),
            "invalid_arguments",
        )
        principal_a = case.runtime.execution_principal(spec_a["execution_id"])
        with self.assertRaises(ResearchError) as caught:
            await task_tools.claim_passive_task(
                case.state,
                principal_a,
                {"task_id": task_id(eligible), "task_key": "forged"},
                operation_id="op-extra",
            )
        self.assertEqual("invalid_arguments", caught.exception.code)

        stored_a = copy.deepcopy(case.store.get_local("instances", inst_a["instance_id"]))
        stored_a["group_id"] = "volatile"
        case.store.put_local("instances", inst_a["instance_id"], stored_a)
        unavailable = task_tools.available_claimable(case.state, principal_a, {})
        self.assertEqual([], unavailable["items"])
        self.assertEqual("claim_not_enabled", unavailable["reason"])
        with self.assertRaises(ResearchError) as caught:
            await task_tools.claim_passive_task(
                case.state,
                principal_a,
                {"task_id": task_id(eligible)},
                operation_id="op-volatile",
            )
        self.assertEqual("claim_not_enabled", caught.exception.code)
        stored_a["group_id"] = "workers"
        case.store.put_local("instances", inst_a["instance_id"], stored_a)
        self.assertEqual({}, (await case.state.control_snapshot("claims"))["claims"])

        before_claim = copy.deepcopy(case.runtime._instance(inst_a["instance_id"]))
        response = await self.claim(
            spec_a, task_id(eligible), call_id="claim-a-eligible"
        )
        self.assertEqual(task_id(eligible), response["result"]["task_id"])
        event = await self.event_for(eligible)
        key = slot_key(event["id"], "researcher", 0)
        trigger = {"event_id": event["id"], "index": 0, "attempt": 0}
        snapshot = await case.state.control_snapshot()
        self.assertEqual([key], list(snapshot["claims"]))
        claim = snapshot["claims"][key]
        self.assertEqual(inst_a["instance_id"], claim["instance_id"])
        self.assertEqual(case.config.node_id, claim["node_id"])
        self.assertEqual("researcher", claim["role_id"])
        self.assertEqual("passive_claim", claim["mode"])
        self.assertEqual(eligible, claim["task_ref"])
        self.assertEqual(trigger, claim["trigger"])
        self.assertTrue(claim["claim_id"])

        local_a = case.runtime._instance(inst_a["instance_id"])
        self.assertEqual(key, local_a["task_key"])
        self.assertEqual(eligible, local_a["task_ref"])
        self.assertEqual(trigger, local_a["trigger"])
        self.assertEqual(eligible, local_a["current_task"])
        self.assertEqual(before_claim["slot"], local_a["slot"])
        self.assertEqual(before_claim["status"], local_a["status"])
        self.assertEqual(spec_a["execution_id"], local_a["current_execution"])
        self.assertNotIn("next_run_at", local_a)
        execution = snapshot["executions"][spec_a["execution_id"]]
        self.assertIsNone(execution["trigger"])
        self.assertIsNone(execution["task_ref"])
        self.assertIsNone(execution["task_key"])
        self.assertFalse(execution["finished"])

        replay = await self.call(
            spec_a,
            "task.claim",
            {"task_id": task_id(eligible)},
            call_id="claim-a-eligible",
        )
        self.assertEqual(response, replay)
        self.assertEqual(1, len((await case.state.control_snapshot("claims"))["claims"]))
        second = await self.call(
            spec_a, "task.claim", {"task_id": task_id(other)}, call_id="claim-a-other"
        )
        self.assert_error_code(second, "task_already_bound")
        self.assertEqual(1, len((await case.state.control_snapshot("claims"))["claims"]))

        spec_b = await self.begin(inst_b["instance_id"])
        spec_c = await self.begin(inst_c["instance_id"])
        race_id = task_id(race)

        async def outcome(spec, call_id):
            response = await self.call(
                spec, "task.claim", {"task_id": race_id}, call_id=call_id
            )
            if response["status"] == "failed":
                return "failed:" + response["error"]["code"]
            result = response["result"]
            if result["status"] == "committed":
                return "committed"
            if result["status"] == "rejected":
                return "rejected:" + result.get("error", {}).get("code", "")
            return str(result.get("status"))

        results = await asyncio.gather(
            outcome(spec_b, "race-b"), outcome(spec_c, "race-c")
        )
        self.assertEqual(1, results.count("committed"), results)
        loser = next(row for row in results if row != "committed")
        self.assertIn("task_claimed", loser, results)
        race_event = await self.event_for(race)
        race_key = slot_key(race_event["id"], "researcher", 0)
        claims = (await case.state.control_snapshot("claims"))["claims"]
        self.assertIn(race_key, claims)
        winner_id = claims[race_key]["instance_id"]
        self.assertIn(winner_id, {inst_b["instance_id"], inst_c["instance_id"]})
        loser_id = (
            inst_c["instance_id"]
            if winner_id == inst_b["instance_id"]
            else inst_b["instance_id"]
        )
        loser_local = case.runtime._instance(loser_id)
        self.assertIsNone(loser_local.get("task_key"))
        self.assertIsNone(loser_local.get("task_ref"))
        self.assertIsNone(loser_local.get("trigger"))
        other_event = await self.event_for(other)
        self.assertNotIn(slot_key(other_event["id"], "researcher", 0), claims)
        self.assertFalse(other_event.get("closed"))
        self.assertFalse(other_event.get("results"))

    async def test_claimed_task_binds_next_round_and_completes(self):
        case = self.case
        self.configure_role()
        case.role["task_completion"] = {
            "material": "notes",
            "status_in": ["done"],
        }
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(1)
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        task = await self.append_task(
            "Next round task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.ensure_events()
        event = await self.event_for(task)
        key = slot_key(event["id"], "researcher", 0)
        trigger = {"event_id": event["id"], "index": 0, "attempt": 0}
        instance = self.instance_by_slot(0)
        instance_id = instance["instance_id"]

        before_claim = task_center_detail(
            case.state,
            case.runtime,
            principal=case.operator,
            task_id=encode_task_id("notes", task["id"]),
        )
        self.assertEqual(
            {"mode": "passive_claim", "claim_state": "claimable"},
            before_claim["dispatch"],
        )
        first = await self.begin(instance_id)
        available = await self.call(first, "task.available", {})
        self.assertEqual(
            [task["id"]],
            [row["record_id"] for row in available["result"]["items"]],
        )
        await self.claim(first, encode_task_id("notes", task["id"]))
        claimed_detail = task_center_detail(
            case.state,
            case.runtime,
            principal=case.operator,
            task_id=encode_task_id("notes", task["id"]),
        )
        self.assertEqual("claimed", claimed_detail["dispatch"]["claim_state"])
        await case.finish(first)
        await case.runtime.reconcile()

        stored = case.runtime._instance(instance_id)
        self.assertEqual("idle", stored["status"])
        self.assertIsNone(stored["current_execution"])
        self.assertEqual(key, stored["task_key"])
        self.assertEqual(task, stored["task_ref"])
        self.assertEqual(trigger, stored["trigger"])
        self.assertEqual("pending", case.store.get_record("notes", task["id"])["status"])
        claims = (await case.state.control_snapshot("claims"))["claims"]
        self.assertIn(key, claims)
        claim_id = claims[key]["claim_id"]

        second = await self.begin(instance_id)
        self.assertEqual(task, second["task_ref"])
        self.assertEqual(trigger, second["trigger"])
        self.assertIn("本次触发的任务", second["prompt"])
        self.assertIn("Next round task", second["prompt"])
        self.assertTrue(
            case.state.check_trigger_input(
                second["trigger"],
                case.runtime.execution_principal(second["execution_id"]),
            )
        )
        snapshot = await case.state.control_snapshot()
        self.assertEqual(claim_id, snapshot["claims"][key]["claim_id"])
        grant = snapshot["executions"][second["execution_id"]]
        self.assertEqual(key, grant["task_key"])
        self.assertEqual(task, grant["task_ref"])
        self.assertEqual(trigger, grant["trigger"])
        self.assertTrue(
            CLAIM_TOOLS <= {item["id"] for item in second["tools"]}
        )
        bound_available = await self.call(second, "task.available", {})
        self.assertEqual(
            {"items": [], "reason": "task_already_bound"}, bound_available["result"]
        )
        bound_claim = await self.call(
            second, "task.claim", {"task_id": encode_task_id("notes", task["id"])}
        )
        self.assert_error_code(bound_claim, "task_already_bound")

        reply = await self.call(second, "task.reply", {"result": "done"})
        self.assertEqual("completed", reply["status"], reply)
        self.assertEqual("committed", reply["result"]["status"], reply)
        self.assertEqual("done", case.store.get_record("notes", task["id"])["status"])
        await case.finish(second)
        await case.runtime.reconcile()

        closed = case.runtime._instance(instance_id)
        self.assertEqual("closed", closed["status"])
        final = await case.state.control_snapshot()
        self.assertNotIn(key, final["claims"])
        self.assertNotIn(instance_id, final["slots"])
        final_event = final["trigger_events"][event["id"]]
        self.assertIn(slot_label("researcher", 0), final_event["closed"])
        self.assertEqual(
            instance_id,
            final_event["closed"][slot_label("researcher", 0)]["instance_id"],
        )

    async def test_release_returns_unfinished_claim_to_pool_and_closes_terminal(self):
        case = self.case
        self.configure_role()
        case.role.pop("task_completion", None)
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(
            2, capabilities=["ui_design"]
        )
        rule = self.configure_trigger(result=["done"])
        rule["roles"] = {"researcher": 2}
        case.project["triggers"] = {"pending_notes": rule}
        await self.save_and_reload()

        task = await self.append_task(
            "Pooled task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.ensure_events()
        event = await self.event_for(task)
        key = slot_key(event["id"], "researcher", 0)
        slot = slot_label("researcher", 0)
        inst_a = self.instance_by_slot(0)
        inst_b = self.instance_by_slot(1)

        spec_a = await self.begin(inst_a["instance_id"])
        await self.claim(spec_a, encode_task_id("notes", task["id"]))
        await case.finish(spec_a)
        await case.runtime.reconcile()
        self.assertIn(key, (await case.state.control_snapshot("claims"))["claims"])

        await case.runtime.stop_instance(inst_a["instance_id"], "immediate")
        self.assertEqual("closed", case.runtime._instance(inst_a["instance_id"])["status"])
        released = await case.state.control_snapshot()
        self.assertNotIn(key, released["claims"])
        self.assertNotIn(slot, released["trigger_events"][event["id"]].get("closed", {}))
        self.assertNotIn(slot, released["trigger_events"][event["id"]].get("results", {}))
        self.assertIsNone(released["trigger_events"][event["id"]].get("resolution"))

        spec_b = await self.begin(inst_b["instance_id"])
        available = await self.call(spec_b, "task.available", {})
        items = available["result"]["items"]
        self.assertEqual({task["id"]}, {row["record_id"] for row in items})
        self.assertEqual([0, 1], [row["index"] for row in items])
        await self.claim(spec_b, encode_task_id("notes", task["id"]))
        reclaimed = (await case.state.control_snapshot("claims"))["claims"]
        self.assertEqual(inst_b["instance_id"], reclaimed[key]["instance_id"])
        await case.finish(spec_b)
        await case.runtime.reconcile()

        bound = await self.begin(inst_b["instance_id"])
        reply = await self.call(bound, "task.reply", {"result": "done"})
        self.assertEqual("completed", reply["status"], reply)
        self.assertEqual("committed", reply["result"]["status"], reply)
        voted = (await case.state.control_snapshot("trigger_events"))["trigger_events"][
            event["id"]
        ]
        self.assertIn(slot, voted.get("results", {}))
        self.assertEqual("done", voted["results"][slot]["status"])
        await case.finish(bound)
        await case.runtime.reconcile()

        final = await case.state.control_snapshot()
        self.assertEqual("closed", case.runtime._instance(inst_b["instance_id"])["status"])
        self.assertNotIn(key, final["claims"])
        final_event = final["trigger_events"][event["id"]]
        self.assertIn(slot_label("researcher", 0), final_event["results"])
        self.assertEqual("done", final_event["results"][slot]["status"])
        self.assertIn(slot, final_event["closed"])
        self.assertEqual(
            inst_b["instance_id"], final_event["closed"][slot]["instance_id"]
        )

    async def test_claim_security_isolation_and_output_redaction(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(1)
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        first = await self.append_task(
            "Visible title 1",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            prompt="SECRET_PROMPT_X",
            token="SECRET_TOKEN_Y",
        )
        second = await self.append_task(
            "Visible title 2",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            prompt="SECRET_PROMPT_Z",
            token="SECRET_TOKEN_W",
        )
        await self.ensure_events()
        raw = case.store.get_record("notes", first["id"])
        self.assertEqual("SECRET_PROMPT_X", raw["domain"]["prompt"])
        self.assertEqual("SECRET_TOKEN_Y", raw["domain"]["token"])

        instance = self.instance_by_slot(0)
        spec = await self.begin(instance["instance_id"])
        principal = case.runtime.execution_principal(spec["execution_id"])
        first_id = encode_task_id("notes", first["id"])
        second_id = encode_task_id("notes", second["id"])

        with self.assertRaises(ResearchError) as caught:
            task_tools.available_claimable(case.state, case.operator, {})
        self.assertEqual("claim_requires_resident_instance", caught.exception.code)
        with self.assertRaises(ResearchError) as caught:
            await task_tools.claim_passive_task(
                case.state,
                case.operator,
                {"task_id": first_id},
                operation_id="op-operator",
            )
        self.assertEqual("claim_requires_resident_instance", caught.exception.code)
        operator_toolset = case.tools.resolve_tools(
            case.config.resolve("workers"), case.operator
        )
        denied = await case.tools.invoke(
            "task.claim",
            {"task_id": first_id},
            case.operator,
            "operator-claim",
            toolset=operator_toolset,
        )
        self.assertEqual("failed", denied["status"], denied)
        self.assertIn(
            denied["error"]["code"],
            {
                "role_forbidden",
                "tool_forbidden",
                "execution_identity",
                "claim_requires_resident_instance",
            },
        )
        ghost = Principal(
            case.config.project_id,
            case.config.node_id,
            "researcher",
            "ghost-instance",
            "ghost-execution",
            permission_layers=tuple(case.config.resolve("workers")["permissions_layers"]),
        )
        with self.assertRaises(ResearchError) as caught:
            task_tools.available_claimable(case.state, ghost, {})
        self.assertEqual("execution_not_active", caught.exception.code)

        available = await self.call(spec, "task.available", {})
        self.assertEqual("completed", available["status"], available)
        items = available["result"]["items"]
        self.assertEqual({first["id"], second["id"]}, {row["record_id"] for row in items})
        self.assertEqual(
            {
                "task_id",
                "material",
                "record_id",
                "title",
                "rule_id",
                "event_id",
                "role_id",
                "index",
                "requirements",
                "created_at",
            },
            set(items[0]),
        )
        encoded_available = canonical_json(available)
        for secret in (
            "SECRET_PROMPT_X",
            "SECRET_TOKEN_Y",
            "SECRET_PROMPT_Z",
            "SECRET_TOKEN_W",
        ):
            self.assertNotIn(secret, encoded_available)

        for forged in (
            {"task_id": first_id, "task_key": "forged"},
            {"task_id": first_id, "instance_id": "forged"},
            {"task_id": first_id, "execution_id": "forged"},
        ):
            bad = await self.call(spec, "task.claim", forged)
            self.assert_error_code(bad, "invalid_arguments")
        bad_id = await self.call(spec, "task.claim", {"task_id": "not-a-task"})
        self.assert_error_code(bad_id, "invalid_task_id")
        with self.assertRaises(ResearchError) as caught:
            await task_tools.claim_passive_task(
                case.state,
                principal,
                {"task_id": first_id, "task_key": "forged"},
                operation_id="op-forged",
            )
        self.assertEqual("invalid_arguments", caught.exception.code)
        self.assertEqual({}, (await case.state.control_snapshot("claims"))["claims"])

        claimed = await self.claim(spec, first_id)
        self.assertNotIn("SECRET_PROMPT_X", canonical_json(claimed))
        self.assertNotIn("SECRET_TOKEN_Y", canonical_json(claimed))
        snapshot = await case.state.control_snapshot()
        first_event = await self.event_for(first)
        second_event = await self.event_for(second)
        first_key = slot_key(first_event["id"], "researcher", 0)
        second_key = slot_key(second_event["id"], "researcher", 0)
        self.assertEqual([first_key], list(snapshot["claims"]))
        self.assertNotIn(second_key, snapshot["claims"])
        second_live = snapshot["trigger_events"][second_event["id"]]
        self.assertFalse(second_live.get("closed"))
        self.assertFalse(second_live.get("results"))
        self.assertIsNone(second_live.get("resolution"))
        local = case.runtime._instance(instance["instance_id"])
        self.assertEqual(first_event["id"], local["trigger"]["event_id"])

    # ------------------------------------------------------------------
    # max_claims

    async def test_max_claims_limits_live_claims_and_reopens_after_release(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(
            2, capabilities=["ui_design"]
        )
        rule = self.configure_trigger()
        rule["roles"] = {"researcher": 2}
        case.project["triggers"] = {"pending_notes": rule}
        await self.save_and_reload()

        task = await self.append_task(
            "Bounded pooled task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            max_claims=1,
        )
        await self.ensure_events()
        task_id = encode_task_id("notes", task["id"])
        inst_a = self.instance_by_slot(0)
        inst_b = self.instance_by_slot(1)

        spec_a = await self.begin(inst_a["instance_id"])
        await self.claim(spec_a, task_id)
        await case.finish(spec_a)
        await case.runtime.reconcile()
        self.assertEqual(
            1, len((await case.state.control_snapshot("claims"))["claims"])
        )

        spec_b = await self.begin(inst_b["instance_id"])
        available = await self.call(spec_b, "task.available", {})
        self.assertEqual("completed", available["status"], available)
        self.assertEqual([], available["result"]["items"])
        principal_b = case.runtime.execution_principal(spec_b["execution_id"])
        direct = task_tools.available_claimable(case.state, principal_b, {})
        self.assertEqual([], direct["items"])
        self.assert_error_code(
            await self.call(spec_b, "task.claim", {"task_id": task_id}),
            "claim_limit_reached",
        )
        with self.assertRaises(ResearchError) as caught:
            await task_tools.claim_passive_task(
                case.state,
                principal_b,
                {"task_id": task_id},
                operation_id="op-max-claims",
            )
        self.assertEqual("claim_limit_reached", caught.exception.code)

        # The shared control layer remains authoritative even for a direct caller.
        event = await self.event_for(task)
        command = {
            "kind": "claim_task",
            "execution_id": spec_b["execution_id"],
            "instance_id": inst_b["instance_id"],
            "node_id": case.config.node_id,
            "role_id": "researcher",
            "task_key": slot_key(event["id"], "researcher", 1),
            "task_ref": copy.deepcopy(task),
            "trigger": {"event_id": event["id"], "index": 1, "attempt": 0},
        }
        receipt = await case.state.submit_control_change(
            command, operation_id="op-control-max-claims"
        )
        self.assertEqual("rejected", receipt["status"], receipt)
        self.assertEqual("claim_limit_reached", receipt["error"]["code"])
        self.assertEqual({"max_claims": 1}, receipt["error"].get("details"))

        # Stopping the claimant releases its claim and reopens the pool.
        await case.runtime.stop_instance(inst_a["instance_id"], "immediate")
        self.assertEqual(
            {}, (await case.state.control_snapshot("claims"))["claims"]
        )
        available_again = await self.call(spec_b, "task.available", {})
        items = available_again["result"]["items"]
        self.assertEqual({task["id"]}, {item["record_id"] for item in items})
        self.assertEqual(2, len(items))
        await self.claim(spec_b, task_id)
        self.assertEqual(
            1, len((await case.state.control_snapshot("claims"))["claims"])
        )

    async def test_zero_max_claims_is_not_claimable(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(1)
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        task = await self.append_task(
            "Zero limit task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            max_claims=0,
        )
        await self.ensure_events()
        task_id = encode_task_id("notes", task["id"])
        instance = self.instance_by_slot(0)
        spec = await self.begin(instance["instance_id"])
        available = await self.call(spec, "task.available", {})
        self.assertEqual([], available["result"]["items"])
        self.assert_error_code(
            await self.call(spec, "task.claim", {"task_id": task_id}),
            "claim_limit_reached",
        )
        self.assertEqual(
            {}, (await case.state.control_snapshot("claims"))["claims"]
        )

    async def test_max_claims_two_allows_two_instances_and_rejects_third(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(
            3, capabilities=["ui_design"]
        )
        rule = self.configure_trigger()
        rule["roles"] = {"researcher": 2}
        case.project["triggers"] = {"pending_notes": rule}
        await self.save_and_reload()

        task = await self.append_task(
            "Two live limits",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            max_claims=2,
        )
        await self.ensure_events()
        task_id = encode_task_id("notes", task["id"])
        inst_a = self.instance_by_slot(0)
        inst_b = self.instance_by_slot(1)
        inst_c = self.instance_by_slot(2)

        spec_a = await self.begin(inst_a["instance_id"])
        await self.claim(spec_a, task_id)
        spec_b = await self.begin(inst_b["instance_id"])
        available_b = await self.call(spec_b, "task.available", {})
        items_b = available_b["result"]["items"]
        self.assertEqual([task["id"]], [item["record_id"] for item in items_b])
        self.assertEqual([1], [item["index"] for item in items_b])
        await self.claim(spec_b, task_id)

        spec_c = await self.begin(inst_c["instance_id"])
        available_c = await self.call(spec_c, "task.available", {})
        self.assertEqual([], available_c["result"]["items"])
        self.assert_error_code(
            await self.call(spec_c, "task.claim", {"task_id": task_id}),
            "claim_limit_reached",
        )
        claims = (await case.state.control_snapshot("claims"))["claims"]
        self.assertEqual(2, len(claims))
        self.assertEqual(
            {inst_a["instance_id"], inst_b["instance_id"]},
            {claim["instance_id"] for claim in claims.values()},
        )
        self.assertEqual(
            {task["id"]},
            {claim["task_ref"]["id"] for claim in claims.values()},
        )

    async def test_invalid_max_claims_is_rejected_without_affecting_other_tasks(self):
        for value in (-1, True, False, "1", 1.5):
            with self.assertRaises(ResearchError) as caught:
                requirements_from_record({"domain": {"max_claims": value}})
            self.assertEqual("invalid_task_requirements", caught.exception.code)
            self.assertEqual({"field": "max_claims"}, caught.exception.details)

        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"] = {
            "volatile": self.max_concurrent_group(
                2, tools=case.role["tools"]
            )
        }
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        bad = await self.append_task(
            "Invalid limit task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            max_claims=-1,
        )
        good = await self.append_task(
            "Valid sibling task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            max_claims=1,
        )
        await self.ensure_events()
        await case.runtime.reconcile()

        active = self.active_group_instances("volatile")
        self.assertEqual(1, len(active), active)
        self.assertIsNone(active[0].get("trigger"))
        self.assertTrue(active[0].get("claim_candidate"))
        self.assertIsNone(active[0].get("close_mode"))

        spec = await self.begin(active[0]["instance_id"])
        available = await self.call(spec, "task.available", {})
        items = available["result"]["items"]
        self.assertEqual([good["id"]], [item["record_id"] for item in items])
        self.assert_error_code(
            await self.call(
                spec,
                "task.claim",
                {"task_id": encode_task_id("notes", bad["id"])},
            ),
            "task_not_claimable",
        )
        await self.claim(spec, encode_task_id("notes", good["id"]))
        claims = (await case.state.control_snapshot("claims"))["claims"]
        self.assertEqual(1, len(claims))
        self.assertEqual(good, next(iter(claims.values()))["task_ref"])

    # ------------------------------------------------------------------
    # Group claimability policy

    async def test_count_group_with_claimable_false_hides_and_rejects_claim_tools(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"]["workers"] = self.resident_group(
            1, claimable=False
        )
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        resolved = case.config.resolve("workers")
        principal = Principal(
            case.config.project_id,
            case.config.node_id,
            "researcher",
            "gate-instance",
            "gate-execution",
            permission_layers=tuple(resolved["permissions_layers"]),
        )
        self.assertFalse(CLAIM_TOOLS & case.tools.resolve_tools(resolved, principal).ids)
        self.assertFalse(
            CLAIM_TOOLS
            & {item["id"] for item in case.tools.configured_descriptors(resolved)}
        )

        task = await self.append_task(
            "Disabled pool task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.ensure_events()
        instance = self.instance_by_slot(0)
        spec = await self.begin(instance["instance_id"])
        self.assertFalse(CLAIM_TOOLS & {item["id"] for item in spec["tools"]})
        live_principal = case.runtime.execution_principal(spec["execution_id"])
        available = task_tools.available_claimable(case.state, live_principal, {})
        self.assertEqual([], available["items"])
        self.assertEqual("claim_not_enabled", available["reason"])
        task_id = encode_task_id("notes", task["id"])
        with self.assertRaises(ResearchError) as caught:
            await task_tools.claim_passive_task(
                case.state,
                live_principal,
                {"task_id": task_id},
                operation_id="op-disabled-group",
            )
        self.assertEqual("claim_not_enabled", caught.exception.code)
        denied = await self.call(spec, "task.claim", {"task_id": task_id})
        self.assertEqual("failed", denied["status"], denied)
        self.assertEqual("tool_forbidden", denied["error"]["code"])

    # ------------------------------------------------------------------
    # max_concurrent work instances

    async def test_max_concurrent_claimable_spawns_unbound_work_and_runs_task(self):
        case = self.case
        self.configure_role()
        case.role["task_completion"] = {
            "material": "notes",
            "status_in": ["done"],
        }
        case.project["deployment"]["instance_groups"] = {
            "volatile": self.max_concurrent_group(
                1, tools=case.role["tools"]
            )
        }
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        task = await self.append_task(
            "On-demand task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            max_claims=1,
        )
        await self.ensure_events()
        await case.runtime.reconcile()

        active = self.active_group_instances("volatile")
        self.assertEqual(1, len(active), active)
        work = active[0]
        self.assertIsNone(work.get("trigger"))
        self.assertIsNone(work.get("task_key"))
        self.assertIsNone(work.get("task_ref"))
        self.assertTrue(work.get("claim_candidate"))
        self.assertIsNone(work.get("close_mode"))
        self.assertEqual("idle", work["status"])
        self.assertEqual(
            {}, (await case.state.control_snapshot("claims"))["claims"]
        )

        first = await self.begin(work["instance_id"])
        self.assertTrue(CLAIM_TOOLS <= {item["id"] for item in first["tools"]})
        available = await self.call(first, "task.available", {})
        items = available["result"]["items"]
        self.assertEqual([task["id"]], [item["record_id"] for item in items])
        self.assertEqual(1, len(items))
        self.assertEqual(1, items[0]["requirements"]["max_claims"])
        task_id = encode_task_id("notes", task["id"])
        await self.claim(first, task_id)
        local = case.runtime._instance(work["instance_id"])
        self.assertEqual(task, local["task_ref"])
        self.assertEqual(task, local["current_task"])
        self.assertEqual("researcher", local["role_id"])
        self.assertIsInstance(local["trigger"].get("event_id"), str)
        await case.finish(first)
        await case.runtime.reconcile()

        still_open = case.runtime._instance(work["instance_id"])
        self.assertEqual("idle", still_open["status"])
        self.assertNotIn("claim_candidate", still_open)
        self.assertIsNone(still_open.get("close_mode"))
        self.assertEqual(
            1, len((await case.state.control_snapshot("claims"))["claims"])
        )

        second = await self.begin(work["instance_id"])
        self.assertEqual(task, second["task_ref"])
        self.assertEqual(local["trigger"], second["trigger"])
        self.assertIn("On-demand task", second["prompt"])
        reply = await self.call(second, "task.reply", {"result": "done"})
        self.assertEqual("completed", reply["status"], reply)
        self.assertEqual("committed", reply["result"]["status"], reply)
        await case.finish(second)
        await case.runtime.reconcile()

        closed = case.runtime._instance(work["instance_id"])
        self.assertEqual("closed", closed["status"])
        final = await case.state.control_snapshot()
        self.assertEqual({}, final["claims"])
        self.assertNotIn(work["instance_id"], final["slots"])

        # Fresh work produces a fresh unbound work instance after capacity frees.
        await self.append_task(
            "Second on-demand task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.ensure_events()
        await case.runtime.reconcile()
        following = self.active_group_instances("volatile")
        self.assertEqual(1, len(following), following)
        self.assertNotEqual(work["instance_id"], following[0]["instance_id"])
        self.assertIsNone(following[0].get("trigger"))
        self.assertTrue(following[0].get("claim_candidate"))
        self.assertIsNone(following[0].get("close_mode"))

    async def test_unclaimed_work_instance_closes_when_seat_is_taken(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"] = {
            "workers": self.resident_group(1, capabilities=["ui_design"]),
            "volatile": self.max_concurrent_group(
                1, tools=case.role["tools"]
            ),
        }
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        task = await self.append_task(
            "Treasured task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.ensure_events()
        await case.runtime.reconcile()
        work_instances = self.active_group_instances("volatile")
        self.assertEqual(1, len(work_instances), work_instances)
        work = work_instances[0]

        spec = await self.begin(work["instance_id"])
        worker = self.instance_by_slot(0)
        worker_spec = await self.begin(worker["instance_id"])
        task_id = encode_task_id("notes", task["id"])
        await self.claim(worker_spec, task_id)

        available = await self.call(spec, "task.available", {})
        self.assertEqual([], available["result"]["items"])
        self.assert_error_code(
            await self.call(spec, "task.claim", {"task_id": task_id}),
            "task_claimed",
        )
        await case.finish(spec)
        await case.runtime.reconcile()
        closed = case.runtime._instance(work["instance_id"])
        self.assertEqual("closed", closed["status"])
        self.assertEqual("no_bound_task", closed.get("close_reason"))

        for _ in range(3):
            await case.runtime.reconcile()
        self.assertEqual([], self.active_group_instances("volatile"))
        self.assertEqual(
            1, len((await case.state.control_snapshot("claims"))["claims"])
        )

    async def test_claim_work_instance_stops_when_group_disables_claiming(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"] = {
            "volatile": self.max_concurrent_group(
                1, tools=case.role["tools"]
            )
        }
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        await self.append_task(
            "Task before disabling claims",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.ensure_events()
        await case.runtime.reconcile()
        workers = self.active_group_instances("volatile")
        self.assertEqual(1, len(workers), workers)
        self.assertTrue(workers[0].get("claim_candidate"))

        case.project["deployment"]["instance_groups"]["volatile"]["claimable"] = False
        await self.save_and_reload()
        self.assertEqual([], self.active_group_instances("volatile"))
        closed = case.runtime._instance(workers[0]["instance_id"])
        self.assertEqual("closed", closed["status"])
        self.assertEqual("claim_disabled", closed.get("close_reason"))

    async def test_max_concurrent_null_reconcile_does_not_spawn_unbounded_work(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"] = {
            "volatile": self.max_concurrent_group(
                None, tools=case.role["tools"]
            )
        }
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        await self.append_task(
            "Unbounded group task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.ensure_events()
        await case.runtime.reconcile()
        first = self.active_group_instances("volatile")
        self.assertEqual(1, len(first), first)
        for _ in range(3):
            await case.runtime.reconcile()
            self.assertEqual(1, len(self.active_group_instances("volatile")))
        self.assertEqual(
            {first[0]["instance_id"]},
            {
                instance["instance_id"]
                for instance in self.active_group_instances("volatile")
            },
        )

    async def test_max_concurrent_capacity_is_not_exceeded_by_multiple_passive_events(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"] = {
            "volatile": self.max_concurrent_group(
                2, tools=case.role["tools"]
            )
        }
        case.project["triggers"] = {"pending_notes": self.configure_trigger()}
        await self.save_and_reload()

        await self.append_task(
            "First pool task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.append_task(
            "Second pool task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
        )
        await self.ensure_events()
        await case.runtime.reconcile()
        self.assertEqual(2, len(self.active_group_instances("volatile")))
        for _ in range(3):
            await case.runtime.reconcile()
            self.assertEqual(2, len(self.active_group_instances("volatile")))

    async def test_max_concurrent_reconcile_respects_max_claims(self):
        case = self.case
        self.configure_role()
        case.project["deployment"]["instance_groups"] = {
            "volatile": self.max_concurrent_group(
                3, tools=case.role["tools"]
            )
        }
        rule = self.configure_trigger()
        rule["roles"] = {"researcher": 2}
        case.project["triggers"] = {"pending_notes": rule}
        await self.save_and_reload()

        task = await self.append_task(
            "Bounded transient task",
            dispatch_mode="passive_claim",
            required_capabilities=["ui_design"],
            max_claims=1,
        )
        await self.ensure_events()
        await case.runtime.reconcile()
        active = self.active_group_instances("volatile")
        self.assertEqual(1, len(active), active)
        spec = await self.begin(active[0]["instance_id"])
        await self.claim(spec, encode_task_id("notes", task["id"]))
        await case.finish(spec)
        await case.runtime.reconcile()
        for _ in range(3):
            await case.runtime.reconcile()
            self.assertEqual(1, len(self.active_group_instances("volatile")))


if __name__ == "__main__":
    unittest.main()
