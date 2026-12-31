"""Task capability metadata and group eligibility boundaries."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.state.triggers import slot_key
from cordate.task_requirements import (
    claim_tools_selected,
    claimable_group,
    effective_capabilities,
    group_claimable,
    has_restrictions,
    matched_group_ids,
    requirements_from_record,
)

import test_config
import test_runtime
from test_runtime import CAPS, dump


def write_yaml(path, value):
    test_config.write_yaml(path, value)


class CapabilityConfigTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "project"
        self.project, self.role, self.state = test_config.minimal_package(self.root)

    def tearDown(self):
        self.temporary.cleanup()

    def save(self):
        write_yaml(self.root / "project.yaml", self.project)
        write_yaml(self.root / "characters" / "researcher.yaml", self.role)
        write_yaml(self.root / "states" / "notes.yaml", self.state)

    def assert_config_invalid(self, *, path=None):
        with self.assertRaises(ResearchError) as caught:
            load_project(self.root)
        self.assertEqual("config_invalid", caught.exception.code, caught.exception.to_dict())
        if path is not None:
            self.assertEqual(path, caught.exception.details.get("path"), caught.exception.to_dict())
        return caught.exception

    def test_old_config_without_capabilities_loads_unchanged(self):
        config = load_project(self.root)
        self.assertNotIn("capabilities", config.characters["researcher"])
        self.assertNotIn("capabilities", config.groups["workers"])
        self.assertNotIn(
            "capabilities",
            config.raw["deployment"]["instance_groups"]["workers"],
        )
        resolved = config.resolve("workers")
        self.assertNotIn("capabilities", resolved["role_config"])
        self.assertNotIn("capabilities", resolved["group_config"])
        self.assertEqual([], effective_capabilities(config, "workers"))
        self.assertEqual(
            self.role, config.source_document("characters/researcher.yaml")
        )
        self.assertEqual(
            self.project["deployment"]["instance_groups"]["workers"],
            config.source_document("agents.yaml")["deployment"]["instance_groups"]["workers"],
        )

    def test_role_and_group_capabilities_round_trip_and_inherit(self):
        self.role["capabilities"] = ["ui_design", "analysis"]
        self.project["deployment"]["instance_groups"]["workers"]["capabilities"] = [
            "ui_design"
        ]
        self.save()
        config = load_project(self.root)
        self.assertEqual(
            ["ui_design", "analysis"], config.characters["researcher"]["capabilities"]
        )
        self.assertEqual(
            ["ui_design"], config.groups["workers"]["capabilities"]
        )
        self.assertEqual(
            ["ui_design"],
            config.raw["deployment"]["instance_groups"]["workers"]["capabilities"],
        )
        resolved = config.resolve("workers")
        self.assertEqual(
            ["ui_design", "analysis"], resolved["role_config"]["capabilities"]
        )
        self.assertEqual(["ui_design"], resolved["group_config"]["capabilities"])
        self.assertEqual(["ui_design"], effective_capabilities(config, "workers"))
        self.assertEqual(
            ["ui_design", "analysis"],
            config.source_document("characters/researcher.yaml")["capabilities"],
        )
        self.assertEqual(
            ["ui_design"],
            config.source_document("agents.yaml")["deployment"]["instance_groups"][
                "workers"
            ]["capabilities"],
        )

        # An explicit empty group list overrides the role and declares no capability.
        self.project["deployment"]["instance_groups"]["workers"]["capabilities"] = []
        self.save()
        explicit_empty = load_project(self.root)
        self.assertEqual([], effective_capabilities(explicit_empty, "workers"))
        self.assertEqual(
            [], explicit_empty.resolve("workers")["group_config"]["capabilities"]
        )

        # Omitting the group field inherits the character's capabilities.
        del self.project["deployment"]["instance_groups"]["workers"]["capabilities"]
        self.save()
        inherited = load_project(self.root)
        self.assertNotIn("capabilities", inherited.groups["workers"])
        self.assertEqual(
            ["ui_design", "analysis"], effective_capabilities(inherited, "workers")
        )

    def test_role_capabilities_are_common_but_group_narrowing_is_local(self):
        before = load_project(self.root)
        self.role["capabilities"] = ["ui_design", "analysis"]
        self.save()
        role_changed = load_project(self.root)
        self.assertNotEqual(before.common_version, role_changed.common_version)
        self.assertEqual(
            ["ui_design", "analysis"],
            role_changed._common["characters"]["researcher"]["capabilities"],
        )

        group = self.project["deployment"]["instance_groups"]["workers"]
        group["capabilities"] = ["ui_design"]
        self.save()
        first_group = load_project(self.root)
        group["capabilities"] = ["analysis"]
        self.save()
        second_group = load_project(self.root)
        self.assertEqual(
            role_changed.common_version, first_group.common_version
        )
        self.assertEqual(
            first_group.common_version, second_group.common_version
        )

    def test_group_capabilities_require_a_role_upper_bound(self):
        group = self.project["deployment"]["instance_groups"]["workers"]
        self.role["capabilities"] = ["ui_design"]
        group["capabilities"] = ["ui_design", "deployment"]
        self.save()
        self.assert_config_invalid(path="groups.workers.capabilities")

        self.role["capabilities"] = []
        group["capabilities"] = ["ui_design"]
        self.save()
        self.assert_config_invalid(path="groups.workers.capabilities")

        # Without an authored role capability list, the group is unrestricted.
        del self.role["capabilities"]
        group["capabilities"] = ["ui_design", "deployment"]
        self.save()
        config = load_project(self.root)
        self.assertEqual(
            ["ui_design", "deployment"], effective_capabilities(config, "workers")
        )

    def test_invalid_capability_values_are_rejected_without_rewriting(self):
        group = self.project["deployment"]["instance_groups"]["workers"]
        invalid_values = (
            "ui_design",
            None,
            {"ui_design": True},
            [1],
            [""],
            ["   "],
            [" ui_design"],
            ["ui_design "],
            ["ui\ndesign"],
            ["a" * 65],
            ["ui_design", "ui_design"],
        )
        for value in invalid_values:
            with self.subTest(scope="role", value=value):
                self.role["capabilities"] = value
                self.save()
                self.assert_config_invalid()
                del self.role["capabilities"]
            with self.subTest(scope="group", value=value):
                group["capabilities"] = value
                self.save()
                self.assert_config_invalid(path="groups.workers.capabilities")
                del group["capabilities"]

        # Boundary values that satisfy the declared rules are preserved verbatim.
        self.role["capabilities"] = ["a" * 64, "ui design"]
        self.save()
        config = load_project(self.root)
        self.assertEqual(
            ["a" * 64, "ui design"], config.characters["researcher"]["capabilities"]
        )


class TaskRequirementsHelperTests(unittest.TestCase):
    def test_missing_requirements_keep_permissive_defaults(self):
        requirements = requirements_from_record({"domain": {}})
        self.assertEqual([], requirements["required_capabilities"])
        self.assertEqual([], requirements["allowed_roles"])
        self.assertEqual([], requirements["allowed_models"])
        self.assertEqual([], requirements["allowed_executors"])
        self.assertEqual("active_trigger", requirements["dispatch_mode"])
        self.assertIsNone(requirements["max_claims"])
        self.assertFalse(has_restrictions(requirements))

    def test_malformed_requirements_raise_invalid_task_requirements(self):
        for domain in (
            {"required_capabilities": "ui_design"},
            {"required_capabilities": [""]},
            {"allowed_roles": [1]},
            {"allowed_models": "test-model"},
            {"allowed_executors": ["  "]},
            {"dispatch_mode": "bogus"},
        ):
            with self.subTest(domain=domain):
                with self.assertRaises(ResearchError) as caught:
                    requirements_from_record({"domain": domain})
                self.assertEqual(
                    "invalid_task_requirements", caught.exception.code
                )

    def test_malformed_max_claims_raise_invalid_task_requirements(self):
        for value in (-1, True, "1", 1.5):
            with self.subTest(value=value):
                with self.assertRaises(ResearchError) as caught:
                    requirements_from_record({"domain": {"max_claims": value}})
                self.assertEqual(
                    "invalid_task_requirements", caught.exception.code
                )
                self.assertEqual(
                    {"field": "max_claims"}, caught.exception.details
                )

    def test_max_claims_accepts_none_and_nonnegative_integers(self):
        for value in (None, 0, 1, 2):
            with self.subTest(value=value):
                domain = {} if value is None else {"max_claims": value}
                requirements = requirements_from_record({"domain": domain})
                self.assertEqual(value, requirements["max_claims"])

    def test_claimable_group_defaults_and_explicit_overrides(self):
        self.assertTrue(
            claimable_group({"character": "researcher", "count": 1})
        )
        self.assertFalse(
            claimable_group({"character": "researcher", "max_concurrent": 2})
        )
        self.assertFalse(
            claimable_group(
                {"character": "researcher", "count": 1, "claimable": False}
            )
        )
        self.assertTrue(
            claimable_group(
                {
                    "character": "researcher",
                    "max_concurrent": 2,
                    "claimable": True,
                }
            )
        )

    def test_claim_tools_selected_requires_both_tools_in_every_explicit_layer(
        self,
    ):
        both = ["task.available", "task.claim"]
        self.assertFalse(claim_tools_selected({"tools_selections": ["all"]}))
        self.assertFalse(claim_tools_selected({"tools_selections": []}))
        self.assertFalse(claim_tools_selected({}))
        # One explicit layer that names both claim tools enables them.
        self.assertTrue(
            claim_tools_selected(
                {"tools_selections": [[*both, "state.get"]]}
            )
        )
        self.assertFalse(
            claim_tools_selected({"tools_selections": [["task.available"]]})
        )
        self.assertFalse(
            claim_tools_selected({"tools_selections": [["task.claim"]]})
        )
        # Intersecting multiple layers must retain both claim tools.
        self.assertFalse(
            claim_tools_selected(
                {"tools_selections": [both, ["task.available"]]}
            )
        )
        self.assertFalse(
            claim_tools_selected(
                {"tools_selections": [both, ["state.get"]]}
            )
        )
        # Role explicitly selects both and group keeps "all".
        self.assertTrue(
            claim_tools_selected({"tools_selections": [both, "all"]})
        )
        # Role keeps "all" and group explicitly selects both.
        self.assertTrue(
            claim_tools_selected({"tools_selections": ["all", both]})
        )


class ClaimGroupSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "project"
        self.project, self.role, self.state = test_config.minimal_package(
            self.root
        )

    def tearDown(self):
        self.temporary.cleanup()

    def save(self):
        write_yaml(self.root / "project.yaml", self.project)
        write_yaml(self.root / "characters" / "researcher.yaml", self.role)
        write_yaml(self.root / "states" / "notes.yaml", self.state)

    def test_group_claimable_reads_loader_defaults_and_overrides(self):
        config = load_project(self.root)
        self.assertTrue(group_claimable(config, "workers"))
        self.assertFalse(group_claimable(config, "missing"))

        group = self.project["deployment"]["instance_groups"]["workers"]
        del group["count"]
        group["max_concurrent"] = 2
        self.save()
        self.assertFalse(group_claimable(load_project(self.root), "workers"))

        group["claimable"] = True
        self.save()
        self.assertTrue(group_claimable(load_project(self.root), "workers"))

        del group["max_concurrent"]
        group["count"] = 1
        group["claimable"] = False
        self.save()
        self.assertFalse(group_claimable(load_project(self.root), "workers"))

    def test_matched_group_ids_filters_only_passive_claim_by_claimable(self):
        groups = self.project["deployment"]["instance_groups"]
        groups["resident"] = {"character": "researcher", "count": 1}
        groups["transient"] = {
            "character": "researcher",
            "max_concurrent": 2,
        }
        groups["transient_claimable"] = {
            "character": "researcher",
            "max_concurrent": 2,
            "claimable": True,
        }
        groups["resident_disabled"] = {
            "character": "researcher",
            "count": 1,
            "claimable": False,
        }
        groups["transient_capable"] = {
            "character": "researcher",
            "max_concurrent": 2,
            "claimable": True,
            "capabilities": ["ui_design"],
        }
        groups["transient_capable_disabled"] = {
            "character": "researcher",
            "max_concurrent": 2,
            "capabilities": ["ui_design"],
        }
        self.save()
        config = load_project(self.root)

        passive = matched_group_ids(
            config,
            {"dispatch_mode": "passive_claim"},
            allowed_roles={"researcher"},
        )
        self.assertEqual(
            [
                "resident",
                "transient_capable",
                "transient_claimable",
                "workers",
            ],
            sorted(passive),
        )
        self.assertNotIn("transient", passive)
        self.assertNotIn("resident_disabled", passive)
        self.assertNotIn("transient_capable_disabled", passive)

        capability_passive = matched_group_ids(
            config,
            {
                "dispatch_mode": "passive_claim",
                "required_capabilities": ["ui_design"],
            },
            allowed_roles={"researcher"},
        )
        self.assertEqual(["transient_capable"], capability_passive)

        active = matched_group_ids(
            config,
            {"dispatch_mode": "active_trigger"},
            allowed_roles={"researcher"},
        )
        self.assertEqual(
            [
                "resident",
                "resident_disabled",
                "transient",
                "transient_capable",
                "transient_capable_disabled",
                "transient_claimable",
                "workers",
            ],
            sorted(active),
        )
        override = matched_group_ids(
            config,
            {"dispatch_mode": "passive_claim"},
            allowed_roles={"researcher"},
            dispatch_mode="active_trigger",
        )
        self.assertEqual(sorted(active), sorted(override))


class TaskEligibilityRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.case = case = test_runtime.RuntimeTests()
        await case.asyncSetUp()
        self.addAsyncCleanup(case.asyncTearDown)
        case.notes["domain_fields"].update(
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
            }
        )
        dump(case.root / "states/notes.yaml", case.notes)
        self.extra_characters = {}

    async def reload(self):
        case = self.case
        dump(case.root / "project.yaml", case.project)
        dump(case.root / "characters/researcher.yaml", case.role)
        dump(case.root / "states/notes.yaml", case.notes)
        for role_id, role in self.extra_characters.items():
            dump(case.root / "characters" / f"{role_id}.yaml", role)
        config = load_project(case.root)
        await case.runtime.reload(config)
        case.config = config
        self.config = config

    async def append(self, **domain):
        case = self.case
        receipt = await case.state.call(
            "state.append",
            {
                "material": "notes",
                "entry": {
                    "record_type": "item",
                    "domain": {"body": "task", **domain},
                },
            },
            case.operator,
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return {"material": "notes", "id": receipt["result"]["record_ids"][0]}

    def add_group(self, name, *, character="researcher", **extra):
        group = {
            "character": character,
            "max_concurrent": 2,
            "model": "test-model",
            "executor": "api",
        }
        group.update(extra)
        self.case.project["deployment"]["instance_groups"][name] = group

    def configure_trigger(self, roles=None):
        self.case.project["triggers"] = {
            "pending_notes": {
                "material": "notes",
                "where": {"status": "pending"},
                "roles": roles or {"researcher": 1},
            }
        }

    def candidates(self, ref=None):
        return [
            instance
            for instance in self.case.runtime.list_instances(include_history=False)
            if instance.get("trigger")
            and (ref is None or instance.get("task_ref") == ref)
        ]

    async def event_for(self, ref):
        snapshot = await self.case.state.control_snapshot("trigger_events")
        matches = [
            event
            for event in snapshot["trigger_events"].values()
            if event["source"] == ref
        ]
        self.assertEqual(1, len(matches), matches)
        return matches[0]

    async def test_required_capabilities_gate_groups_but_unrestricted_tasks_keep_legacy_behavior(
        self,
    ):
        case = self.case
        self.add_group("designers", capabilities=["ui_design"])
        self.add_group("generalists")
        self.configure_trigger()
        await self.reload()

        restricted = await self.append(required_capabilities=["ui_design"])
        await case.runtime.reconcile()
        self.assertEqual(
            ["designers"],
            [item["group_id"] for item in self.candidates(restricted)],
        )

        unrestricted = await self.append()
        await case.runtime.reconcile()
        self.assertEqual(
            ["designers", "generalists"],
            sorted(item["group_id"] for item in self.candidates(unrestricted)),
        )

    async def test_group_explicit_empty_capabilities_override_role_inheritance(self):
        case = self.case
        case.role["capabilities"] = ["ui_design"]
        self.add_group("inherits")
        self.add_group("empty", capabilities=[])
        self.configure_trigger()
        await self.reload()

        ref = await self.append(required_capabilities=["ui_design"])
        await case.runtime.reconcile()
        self.assertEqual(
            ["inherits"],
            [item["group_id"] for item in self.candidates(ref)],
        )

    async def test_allowed_models_filter_groups(self):
        case = self.case
        self.add_group("model-a", model="test-model")
        self.add_group("model-b", model="alt-model")
        self.configure_trigger()
        await self.reload()

        first = await self.append(allowed_models=["test-model"])
        await case.runtime.reconcile()
        self.assertEqual(
            ["model-a"],
            [item["group_id"] for item in self.candidates(first)],
        )

        second = await self.append(allowed_models=["alt-model"])
        await case.runtime.reconcile()
        self.assertEqual(
            ["model-b"],
            [item["group_id"] for item in self.candidates(second)],
        )

        denied = await self.append(allowed_models=["missing-model"])
        await case.runtime.reconcile()
        self.assertEqual([], self.candidates(denied))

    async def test_allowed_executors_filter_groups_by_id_and_kind(self):
        case = self.case
        case.project["executors"]["codex"] = {"kind": "codex"}
        self.add_group("api-group", executor="api")
        self.add_group("codex-group", executor="codex")
        self.configure_trigger()
        await self.reload()

        by_id = await self.append(allowed_executors=["api"])
        await case.runtime.reconcile()
        self.assertEqual(
            ["api-group"],
            [item["group_id"] for item in self.candidates(by_id)],
        )

        other_id = await self.append(allowed_executors=["codex"])
        await case.runtime.reconcile()
        self.assertEqual(
            ["codex-group"],
            [item["group_id"] for item in self.candidates(other_id)],
        )

        by_kind = await self.append(allowed_executors=["custom_api"])
        await case.runtime.reconcile()
        self.assertEqual(
            ["api-group"],
            [item["group_id"] for item in self.candidates(by_kind)],
        )

        denied = await self.append(allowed_executors=["pi"])
        await case.runtime.reconcile()
        self.assertEqual([], self.candidates(denied))

    async def test_allowed_roles_intersect_event_slots(self):
        case = self.case
        self.extra_characters["analyst"] = {
            "name": "Analyst",
            "prompt": "prompts/role.md",
            "permissions": {
                "read": {"notes": {}},
                "write": {"notes": {"actions": ["append"]}},
            },
        }
        self.add_group("researchers", character="researcher")
        self.add_group("analysts", character="analyst")
        self.configure_trigger({"researcher": 1, "analyst": 1})
        await self.reload()

        analyst_only = await self.append(allowed_roles=["analyst"])
        await case.runtime.reconcile()
        self.assertEqual(
            ["analysts"],
            [item["group_id"] for item in self.candidates(analyst_only)],
        )

        researcher_only = await self.append(allowed_roles=["researcher"])
        await case.runtime.reconcile()
        self.assertEqual(
            ["researchers"],
            [item["group_id"] for item in self.candidates(researcher_only)],
        )

        no_event_slot = await self.append(allowed_roles=["nobody"])
        await case.runtime.reconcile()
        self.assertEqual([], self.candidates(no_event_slot))

    async def test_invalid_requirements_fail_closed_without_breaking_scheduling(self):
        case = self.case
        self.add_group("designers", capabilities=["ui_design"])
        self.configure_trigger()
        await self.reload()

        invalid_capability = await self.append(required_capabilities=[""])
        invalid_mode = await self.append(dispatch_mode="unsupported_mode")
        valid = await self.append(required_capabilities=["ui_design"])
        await case.runtime.reconcile()

        self.assertEqual([], self.candidates(invalid_capability))
        self.assertEqual([], self.candidates(invalid_mode))
        self.assertEqual(
            ["designers"],
            [item["group_id"] for item in self.candidates(valid)],
        )

    async def test_prepare_execution_rejects_ineligible_candidate_without_reserving(
        self,
    ):
        case = self.case
        self.add_group("designers", capabilities=["ui_design"])
        self.add_group("generalists")
        self.configure_trigger()
        await self.reload()

        ref = await self.append(required_capabilities=["ui_design"])
        event = await self.event_for(ref)
        instance = case.runtime._new_instance(
            "generalists",
            task_key=slot_key(event["id"], "researcher", 0),
            task_ref=ref,
            trigger={"event_id": event["id"], "index": 0, "attempt": 0},
        )

        with self.assertRaises(ResearchError) as caught:
            await case.runtime.prepare_execution(
                instance["instance_id"], capabilities=CAPS
            )
        self.assertEqual("eligibility_denied", caught.exception.code)
        reasons = caught.exception.details["reasons"]
        self.assertTrue(
            any(
                reason["code"] == "missing_capabilities"
                and reason["params"]["capabilities"] == ["ui_design"]
                for reason in reasons
            ),
            reasons,
        )
        snapshot = await case.state.control_snapshot()
        self.assertEqual({}, snapshot["executions"])
        self.assertEqual({}, snapshot["claims"])
        self.assertEqual({}, snapshot["slots"])
        self.assertEqual(0, snapshot["budget"]["reserved_tokens"])
        self.assertEqual(0, snapshot["budget"]["used_tokens"])
        stored = case.runtime._instance(instance["instance_id"])
        self.assertEqual("idle", stored["status"])
        self.assertIsNone(stored["current_execution"])

    async def test_prepare_execution_rejects_after_configuration_change(self):
        case = self.case
        self.add_group("designers", capabilities=["ui_design"])
        self.configure_trigger()
        await self.reload()

        ref = await self.append(required_capabilities=["ui_design"])
        await case.runtime.reconcile()
        candidate, = self.candidates(ref)
        case.project["deployment"]["instance_groups"]["designers"]["capabilities"] = []
        await self.reload()

        with self.assertRaises(ResearchError) as caught:
            await case.runtime.prepare_execution(
                candidate["instance_id"], capabilities=CAPS
            )
        self.assertEqual("eligibility_denied", caught.exception.code)
        self.assertTrue(
            any(
                reason["code"] == "missing_capabilities"
                for reason in caught.exception.details["reasons"]
            )
        )
        snapshot = await case.state.control_snapshot()
        self.assertEqual({}, snapshot["executions"])
        self.assertEqual({}, snapshot["claims"])
        self.assertEqual({}, snapshot["slots"])
        self.assertEqual(0, snapshot["budget"]["reserved_tokens"])

    async def test_prepare_execution_accepts_eligible_triggered_group(self):
        case = self.case
        self.add_group("designers", capabilities=["ui_design"])
        self.configure_trigger()
        await self.reload()

        ref = await self.append(required_capabilities=["ui_design"])
        event = await self.event_for(ref)
        instance = case.runtime._new_instance(
            "designers",
            task_key=slot_key(event["id"], "researcher", 0),
            task_ref=ref,
            trigger={"event_id": event["id"], "index": 0, "attempt": 0},
        )
        spec = await case.runtime.prepare_execution(
            instance["instance_id"], capabilities=CAPS
        )
        self.assertEqual(instance["instance_id"], spec["instance_id"])
        self.assertEqual(ref, spec["task_ref"])
        snapshot = await case.state.control_snapshot()
        self.assertIn(spec["execution_id"], snapshot["executions"])


if __name__ == "__main__":
    unittest.main()
