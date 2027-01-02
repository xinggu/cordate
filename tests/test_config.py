"""Configuration boundaries: no executor, network or model is contacted."""

from __future__ import annotations

import copy
from pathlib import Path
import shutil
import tempfile
import unittest

import yaml

from cordate.config import (
    ConfigManager,
    load_project,
    merge_published_config,
    validate_update,
)
from cordate.config.schema import validate_json_schema, validate_value
from cordate.errors import ResearchError

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "research"


def write_yaml(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def minimal_package(root):
    """A small usable package, keeping fixture fields independent of loader defaults."""
    root.mkdir(parents=True, exist_ok=True)
    project = {
        "project": {"id": "test-project"},
        "executors": {"api": {"kind": "custom_api"}},
        "deployment": {
            "node_id": "node-a",
            "defaults": {"model": "test-model"},
            "instance_groups": {
                "workers": {
                    "character": "researcher",
                    "count": 1,
                }
            },
        },
    }
    state = {
        "name": "Notes",
        "kind": "list",
        "domain_fields": {
            "body": {
                "type": "string",
                "required": True,
                "description": "Research note body",
            }
        },
    }
    role = {
        "name": "Researcher",
        "permissions": {
            "read": {"notes": {}},
            "write": {"notes": {"actions": ["append"]}},
        },
    }
    write_yaml(root / "project.yaml", project)
    write_yaml(root / "states" / "notes.yaml", state)
    write_yaml(root / "characters" / "researcher.yaml", role)
    (root / "prompts").mkdir(exist_ok=True)
    (root / "prompts" / "researcher.md").write_text(
        "Role instructions.", encoding="utf-8"
    )
    return project, role, state


class ConfigTests(unittest.TestCase):
    def test_old_adopted_protocol_is_trusted_only_at_the_reviewed_digest(self):
        from dataclasses import replace
        # Exercise the byte-identical release path with the untouched native
        # research core (migrated profiles no longer use instruction_assets).
        example = Path(__file__).resolve().parents[1] / "examples/research"
        cfg = load_project(example)
        role = dict(cfg.characters["researcher"])
        protocol = role.pop("instruction_assets")[0]
        role["required_assets"] = [protocol]
        legacy = replace(cfg, characters={**cfg.characters, "researcher": role})
        group = next(
            key
            for key, value in legacy.groups.items()
            if value["character"] == "researcher"
        )
        self.assertEqual(
            [protocol], legacy.resolve(group)["instruction_assets"]
        )
        changed = replace(legacy, _files={**legacy._files, protocol: b"Unreviewed paper content"})
        self.assertEqual([], changed.resolve(group)["instruction_assets"])
        self.assertIn(protocol, changed.resolve(group)["required_assets"])

    def test_relative_configuration_directory_uses_its_real_containment_boundary(self):
        import os
        from cordate.config.sources import config_paths
        relative = Path(os.path.relpath(EXAMPLE))
        self.assertEqual(set(config_paths(relative)), set(config_paths(EXAMPLE)))

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "project"
        self.project, self.role, self.state = minimal_package(self.root)

    def tearDown(self):
        self.temporary.cleanup()

    def save(self):
        write_yaml(self.root / "project.yaml", self.project)
        write_yaml(self.root / "characters" / "researcher.yaml", self.role)
        write_yaml(self.root / "states" / "notes.yaml", self.state)

    def error(self, code, fn):
        with self.assertRaises(ResearchError) as caught:
            fn()
        self.assertEqual(code, caught.exception.code, caught.exception.to_dict())

    def test_group_runtime_parameters_inherit_goal_and_allow_unlimited_cycles(self):
        group = self.project["deployment"]["instance_groups"]["workers"]
        self.assertIsNone(load_project(self.root).resolve("workers")["execution"]["loop"]["max_cycles"])
        self.role["execution"] = {"mode": "goal", "goal_duration_seconds": 120,
                                  "loop": {"max_cycles": 3}, "session": {"action": "resume"}}
        self.role["limits"] = {"round": {"token_limit": 60, "execution_time_limit": 90}}
        group["execution"] = {"goal_duration_seconds": 45, "loop": {"max_cycles": None}}
        group["limits"] = {"round": {"token_limit": 80, "execution_time_limit": 50}}
        self.save()
        config = load_project(self.root)
        resolved = config.resolve("workers")
        self.assertEqual("goal", resolved["mode"])
        self.assertEqual({"action": "resume"}, resolved["session"])
        self.assertEqual(45, resolved["goal_duration_seconds"])
        self.assertIsNone(resolved["execution"]["loop"]["max_cycles"])
        self.assertEqual({"token_limit": 60, "execution_time_limit": 50, "on_limit": "new_session"},
                         resolved["limits"]["round"])
        self.assertNotIn("mode", config.source_document("agents.yaml")["deployment"]["instance_groups"]["workers"]["execution"])

        del group["execution"]
        self.save()
        inherited = load_project(self.root).resolve("workers")
        self.assertEqual(120, inherited["goal_duration_seconds"])
        self.assertEqual(3, inherited["execution"]["loop"]["max_cycles"])

    def test_loop_interval_and_daily_schedule_inherit_and_validate(self):
        group = self.project["deployment"]["instance_groups"]["workers"]
        self.role["execution"] = {"loop": {
            "max_cycles": 5,
            "interval_seconds": 60,
            "daily_at": ["09:00", "18:00"],
            "timezone": "Asia/Shanghai",
        }}
        group["execution"] = {"loop": {"interval_seconds": 120, "daily_at": None}}
        self.save()
        resolved = load_project(self.root).resolve("workers")["execution"]["loop"]
        self.assertEqual(5, resolved["max_cycles"])
        self.assertEqual(120, resolved["interval_seconds"])
        self.assertIsNone(resolved["daily_at"])
        self.assertEqual("Asia/Shanghai", resolved["timezone"])
        self.assertEqual({"interval_seconds": 120, "daily_at": None},
                         load_project(self.root).source_document("agents.yaml")[
                             "deployment"]["instance_groups"]["workers"]["execution"]["loop"])

        for invalid in (-1, "60", True, 1.5):
            self.role["execution"] = {"loop": {"interval_seconds": invalid}}
            self.save()
            self.error("config_invalid", lambda: load_project(self.root))
        for invalid in ("9:00", "24:00", "09:60", ["09:00", "09:00"], 5, [""]):
            self.role["execution"] = {"loop": {"daily_at": invalid}}
            self.save()
            self.error("config_invalid", lambda: load_project(self.root))
        self.role["execution"] = {"loop": {"daily_at": "09:00", "timezone": "Mars/Olympus"}}
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def test_execution_environment_host_defaults_isolated_and_validates(self):
        group = self.project["deployment"]["instance_groups"]["workers"]
        initial = load_project(self.root)
        self.assertEqual("isolated", initial.resolve("workers")["execution"]["environment"])
        self.assertFalse(initial.deployment["allow_host_environment"])
        self.assertNotIn("allow_host_environment", initial.source_document("agents.yaml")["deployment"])

        self.role["execution"] = {"environment": "host"}
        group["execution"] = {"environment": "isolated"}
        self.save()
        self.assertEqual("isolated", load_project(self.root).resolve("workers")["execution"]["environment"])

        del group["execution"]
        self.project["deployment"]["allow_host_environment"] = True
        self.save()
        config = load_project(self.root)
        self.assertTrue(config.deployment["allow_host_environment"])
        self.assertEqual("host", config.resolve("workers")["execution"]["environment"])

        self.role["execution"] = {"environment": "sandbox"}
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))
        self.role["execution"] = {}
        self.project["deployment"]["allow_host_environment"] = "yes"
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def test_dormant_group_goal_duration_never_overrides_goal_inside_flow(self):
        flow = self.add_flow()
        flow["steps"][1]["goal_duration_seconds"] = 17
        write_yaml(self.root / "flows" / "cycle.yaml", flow)
        group = self.project["deployment"]["instance_groups"]["workers"]
        group["execution"] = {"goal_duration_seconds": 50, "loop": {"max_cycles": 2}}
        self.save()
        config = load_project(self.root)
        self.assertEqual(17, config.resolve("workers", "think")["goal_duration_seconds"])
        self.assertIsNone(config.resolve("workers", "select")["goal_duration_seconds"])
        self.assertEqual(2, config.resolve("workers", "think")["execution"]["loop"]["max_cycles"])
        self.assertEqual(50, config.source_document("agents.yaml")["deployment"]["instance_groups"]["workers"]["execution"]["goal_duration_seconds"])

    def test_nested_enum_preserves_json_types_and_numeric_equality(self):
        schema = {"type":"object","enum":[{"flag":[True],"amount":1}]}
        validate_json_schema(schema)
        self.assertEqual({"amount":1.0,"flag":[True]}, validate_value({"amount":1.0,"flag":[True]}, schema))
        self.error("invalid_arguments", lambda: validate_value({"amount":1,"flag":[1]}, schema))
        self.error("invalid_schema", lambda: validate_json_schema({"type":"array","items":{"type":"integer"},"enum":[[2],[2.0]]}))

    def test_web_visibility_is_an_optional_presentation_setting(self):
        original = load_project(self.root)
        self.assertTrue(original.states["notes"]["show_in_web"])
        self.assertNotIn("show_in_web", original.source_document("states/notes.yaml"))
        for value in (False, True):
            self.state["show_in_web"] = value
            self.save()
            changed = load_project(self.root, baseline=original)
            self.assertIs(changed.states["notes"]["show_in_web"], value)
            self.assertEqual(original.common_version, changed.common_version)
        for value in ("false", 1, None):
            self.state["show_in_web"] = value
            self.save()
            self.error("config_invalid", lambda: load_project(self.root))

    def test_local_node_default_stays_out_of_the_authored_yaml(self):
        del self.project["deployment"]["node_id"]
        self.save()
        local = load_project(self.root)
        self.assertEqual("local", local.node_id)
        self.assertNotIn("node_id", local.source_document("agents.yaml")["deployment"])
        self.project["project"]["network"] = {}
        self.save()
        with self.assertRaises(ResearchError) as missing:
            load_project(self.root)
        self.assertEqual("deployment.node_id", missing.exception.details["path"])

    def test_graph_link_directions_are_presentation_only(self):
        self.state["kind"] = "graph"
        self.state["domain_fields"]["cites"] = {"type": "record_ref", "description": "Referenced node"}
        self.save()
        original = load_project(self.root)
        self.state["graph_links"] = {"cites": "outgoing"}
        self.save()
        current = load_project(self.root, baseline=original)
        self.assertEqual(original.common_version, current.common_version)
        self.assertNotEqual(original.version, current.version)
        self.assertEqual("outgoing", current.states["notes"]["graph_links"]["cites"])
        for invalid in ({"missing": "incoming"}, {"cites": "reverse"}, ["cites"]):
            self.state["graph_links"] = invalid
            self.save()
            self.error("config_invalid", lambda: load_project(self.root))
        self.state.update(kind="list", graph_links={"cites": "incoming"})
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def test_complete_research_example_and_scope_specific_read_only_selector(self):
        config = load_project(EXAMPLE)
        selected = config.resolve("research_codex", "select")
        self.assertEqual("researcher", selected["character"])
        self.assertEqual("single_round", selected["mode"])
        self.assertEqual("flow", selected["execution_mode"])
        self.assertEqual(12000, selected["limits"]["round"]["token_limit"])
        self.assertEqual(80000, selected["limits"]["flow"]["token_limit"])
        self.assertEqual({"read"}, set(selected["permissions_layers"][-1]))
        self.assertNotIn("write", selected["permissions_layers"][-1])
        self.assertIn("custom.estimate_pi", config.tools)

    def test_defaults_and_snapshot_are_immutable_and_do_not_reread_prompt(self):
        config = load_project(self.root)
        resolved = config.resolve("workers")
        self.assertEqual("single_round", resolved["mode"])
        self.assertIsNone(resolved["execution"]["loop"]["max_cycles"])
        self.assertEqual(["all", "all", "all"], resolved["tools_selections"])
        self.assertEqual("sqlite", config.deployment["state_storage"]["adapter"])
        with self.assertRaises(TypeError):
            config.project["id"] = "other"
        with self.assertRaises(TypeError):
            config.characters["researcher"]["private_states"].append("x")
        (self.root / "prompts" / "researcher.md").write_text(
            "Changed content", encoding="utf-8"
        )
        self.assertEqual("Role instructions.", config.resolve("workers")["prompt"])
        updated = load_project(self.root)
        self.assertNotEqual(config.version, updated.version)
        self.assertEqual(config.common_version, updated.common_version)
        resolved["permissions_layers"][0].clear()
        self.assertTrue(config.characters["researcher"]["permissions"])

    def test_sparse_source_remains_editable_without_derived_runtime_fields(self):
        del self.state["name"]
        del self.state["domain_fields"]["body"]["required"]
        del self.role["name"]
        self.save()
        config = load_project(self.root)
        self.assertEqual("notes", config.states["notes"]["id"])
        self.assertEqual("notes", config.states["notes"]["name"])
        self.assertEqual("shared", config.states["notes"]["scope"])
        self.assertFalse(config.states["notes"]["domain_fields"]["body"]["required"])
        self.assertEqual("researcher", config.characters["researcher"]["name"])
        self.assertEqual("Role instructions.", config.resolve("workers")["prompt"])
        self.assertEqual("api", config.resolve("workers")["executor"])
        self.assertEqual("test-model", config.resolve("workers")["model"])
        self.assertEqual({"id": "test-project", "problem": ""}, config.source_document("project.yaml"))
        self.assertEqual({k:v for k,v in self.project.items() if k != "project"}, config.source_document("agents.yaml"))
        self.assertEqual(
            self.role, config.source_document("characters/researcher.yaml")
        )
        self.assertEqual(self.state, config.source_document("states/notes.yaml"))
        edited = config.source_document("agents.yaml")
        edited["deployment"]["defaults"]["model"] = "edited-model"
        self.assertEqual("test-model", config.resolve("workers")["model"])
        self.assertEqual({"id": "test-project", "problem": ""}, config.source_document("project.yaml"))
        self.assertEqual({k:v for k,v in self.project.items() if k != "project"}, config.source_document("agents.yaml"))
        # Round-trip exactly the authorable view, not the normalized dictionaries.
        for path in ("project.yaml", "agents.yaml", "characters/researcher.yaml", "states/notes.yaml"):
            write_yaml(self.root / path, config.source_document(path))
        self.assertEqual(config.version, load_project(self.root).version)

    def test_conventional_prompt_is_required_and_no_archive_is_guessed(self):
        (self.root / "prompts" / "researcher.md").rename(
            self.root / "prompts" / "archived.md"
        )
        self.error("config_invalid", lambda: load_project(self.root))
        self.role["prompt"] = "prompts/archived.md"
        self.save()
        self.assertEqual(
            "Role instructions.", load_project(self.root).resolve("workers")["prompt"]
        )

    def test_filename_identity_cannot_be_overridden_and_duplicate_stems_fail(self):
        for path, original in (
            ("states/notes.yaml", self.state),
            ("characters/researcher.yaml", self.role),
            ("flows/cycle.yaml", {"steps": [{"id": "think"}]}),
        ):
            with self.subTest(path=path):
                write_yaml(self.root / path, {**original, "id": Path(path).stem})
                self.error("unknown_field", lambda: load_project(self.root))
                write_yaml(self.root / path, original)
        write_yaml(self.root / "states" / "notes.yml", self.state)
        self.error("config_invalid", lambda: load_project(self.root))

    def test_model_and_executor_defaults_follow_explicit_precedence(self):
        self.project["executors"].update(
            {
                "role_api": {"kind": "custom_api"},
                "group_api": {"kind": "custom_api"},
                "step_api": {"kind": "custom_api"},
            }
        )
        self.project["deployment"]["defaults"]["executor"] = "api"
        self.save()
        first = load_project(self.root).resolve("workers")
        self.assertEqual(("test-model", "api"), (first["model"], first["executor"]))
        self.role.update(model="role-model", executor="role_api")
        self.save()
        second = load_project(self.root).resolve("workers")
        self.assertEqual(
            ("role-model", "role_api"), (second["model"], second["executor"])
        )
        group = self.project["deployment"]["instance_groups"]["workers"]
        group.update(model="group-model", executor="group_api")
        flow = self.add_flow()
        flow["steps"][1].update(model="step-model", executor="step_api")
        write_yaml(self.root / "flows" / "cycle.yaml", flow)
        config = load_project(self.root)
        inherited, overridden = config.resolve("workers", "select"), config.resolve(
            "workers", "think"
        )
        self.assertEqual(
            ("group-model", "group_api"), (inherited["model"], inherited["executor"])
        )
        self.assertEqual(
            ("step-model", "step_api"), (overridden["model"], overridden["executor"])
        )
        self.assertNotIn(
            "mode", config.source_document("characters/researcher.yaml")["execution"]
        )
        self.assertEqual({"action": "new"}, inherited["session"])

    def test_reasoning_effort_inherits_through_flow_and_preserves_source(self):
        self.project["deployment"]["defaults"]["reasoning_effort"] = "low"
        self.save()
        self.assertEqual("low", load_project(self.root).resolve("workers")["reasoning_effort"])
        self.role["reasoning_effort"] = "medium"
        self.save()
        self.assertEqual("medium", load_project(self.root).resolve("workers")["reasoning_effort"])
        self.project["deployment"]["instance_groups"]["workers"]["reasoning_effort"] = "high"
        flow = self.add_flow()
        flow["steps"][1]["reasoning_effort"] = "max"
        write_yaml(self.root / "flows/cycle.yaml", flow)
        conf = load_project(self.root)
        self.assertEqual("high", conf.resolve("workers", "select")["reasoning_effort"])
        self.assertEqual("max", conf.resolve("workers", "think")["reasoning_effort"])
        self.assertNotIn("reasoning_effort", conf.source_document("flows/cycle.yaml")["steps"][0])

    def test_executor_ambiguity_and_model_absence_are_not_guessed(self):
        self.project["executors"]["second"] = {"kind": "claude"}
        self.save()
        self.assertIsNone(load_project(self.root).resolve("workers")["executor"])
        self.project["deployment"]["defaults"]["executor"] = "api"
        self.save()
        self.assertEqual("api", load_project(self.root).resolve("workers")["executor"])
        del self.project["deployment"]["defaults"]["model"]
        self.project["model_policies"] = {
            "approved": {"allowed_model_ids": ["test-model"]}
        }
        self.role["model_policy"] = "approved"
        self.save()
        self.assertIsNone(load_project(self.root).resolve("workers")["model"])
        self.project["deployment"]["defaults"]["model"] = "not-approved"
        self.save()
        self.error("model_forbidden", lambda: load_project(self.root))

    def test_removing_explicit_defaults_does_not_change_common_constraints(self):
        sparse = load_project(self.root)
        self.project["project"].update(
            limits={"token_limit": None, "execution_time_limit": None},
            master_node_id="node-a",
        )
        self.state["scope"] = "shared"
        self.role["permissions"]["read"]["notes"] = {
            "records": "all",
            "allow_export": False,
        }
        self.role["permissions"]["write"]["notes"]["records"] = "all"
        self.save()
        explicit = load_project(self.root, baseline=sparse)
        self.assertNotEqual(sparse.version, explicit.version)
        self.assertEqual(sparse.common_version, explicit.common_version)
        # Normalization for a fingerprint must never mutate authored or live ACLs.
        self.assertEqual(
            "all",
            explicit.characters["researcher"]["permissions"]["read"]["notes"][
                "records"
            ],
        )
        self.assertEqual(
            self.role, explicit.source_document("characters/researcher.yaml")
        )
        self.role["permissions"]["read"] = {}
        self.save()
        denied = load_project(self.root)
        self.assertNotEqual(explicit.common_version, denied.common_version)
        self.error("common_config_change", lambda: validate_update(explicit, denied))
        self.role["permissions"]["read"] = {"notes": {}}
        self.project["project"]["limits"]["token_limit"] = 0
        self.save()
        capped = load_project(self.root)
        self.assertNotEqual(sparse.common_version, capped.common_version)
        self.error("common_config_change", lambda: validate_update(sparse, capped))

    def test_network_defaults_and_node_independent_common_identity(self):
        self.project["project"]["network"] = {
            "mode": "decentralized",
            "initial_node_id": "founder",
        }
        self.save()
        one = load_project(self.root)
        self.assertEqual("network", one.project["participation"])
        self.assertEqual("founder", one.project["master_node_id"])
        self.assertEqual("invite", one.project["network"]["join"])
        self.assertEqual("iroh", one.project["network"]["transport"]["adapter"])
        self.assertEqual(
            ".cordate/endpoint.key",
            one.deployment["network"]["endpoint_key_ref"],
        )
        self.assertEqual(
            "public_free", one.deployment["network"]["iroh"]["relay_profile"]
        )
        self.assertEqual(
            "public_default", one.deployment["network"]["iroh"]["address_lookup"]
        )
        self.project["deployment"]["node_id"] = "node-b"
        self.project["deployment"]["network"] = {"iroh": {"relay_profile": "disabled"}}
        self.save()
        two = load_project(self.root)
        self.assertEqual(one.common_version, two.common_version)
        self.assertEqual(
            "disabled", two.deployment["network"]["iroh"]["address_lookup"]
        )
        self.assertEqual("founder", two.project["master_node_id"])
        self.project["project"]["master_node_id"] = None
        self.save()
        self.assertIsNone(load_project(self.root).project["master_node_id"])
        self.project["project"]["network"]["mode"] = "centralized"
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def test_fixed_or_unused_public_settings_are_strictly_removed(self):
        for path, key, value in (
            ((), "design_status", "ready"),
            (("project",), "participation", "single_node"),
            (("project",), "publication", {}),
            (("project",), "artifacts", {}),
            (("deployment",), "state_storage", {"adapter": "sqlite"}),
            (("deployment",), "apply_local_changes", "next_boundary"),
            (("deployment",), "shutdown_modes", ["immediate"]),
            (("deployment",), "credential_refs", {}),
            (("deployment",), "local_files", []),
            (("executors", "api"), "example_provider", "openai_responses"),
        ):
            with self.subTest(path=path, key=key):
                raw = copy.deepcopy(self.project)
                target = raw
                for component in path:
                    target = target[component]
                target[key] = value
                write_yaml(self.root / "project.yaml", raw)
                self.error("unknown_field", lambda: load_project(self.root))
        self.save()
        for key, value in (
            ("body_update", "immutable"),
            ("correction", "void_then_append"),
            ("delivery_modes", []),
        ):
            with self.subTest(key=key):
                write_yaml(
                    self.root / "states" / "notes.yaml", {**self.state, key: value}
                )
                self.error("unknown_field", lambda: load_project(self.root))
        self.save()
        for key in ("on_exhaustion", "on_increase"):
            raw = copy.deepcopy(self.project)
            raw["project"]["limits"] = {key: "automatic"}
            write_yaml(self.root / "project.yaml", raw)
            self.error("unknown_field", lambda: load_project(self.root))

    def test_fixed_network_protocol_settings_cannot_enter_user_schema(self):
        self.project["project"]["network"] = {
            "mode": "decentralized",
            "initial_node_id": "node-a",
        }
        for key, value in {
            "transport": {"adapter": "iroh"},
            "state_replication": "full",
            "commit_confirmation": "all_active_nodes",
            "on_disconnect": "stop",
            "on_reconnect": "sync",
        }.items():
            raw = copy.deepcopy(self.project)
            raw["project"]["network"][key] = value
            write_yaml(self.root / "project.yaml", raw)
            self.error("unknown_field", lambda: load_project(self.root))

    def test_flow_fixed_fields_are_removed_but_round_limit_choices_remain(self):
        flow = self.add_flow()
        self.role["limits"] = {
            "round": {"on_limit": "resume_session"},
            "flow": {"token_limit": 100},
        }
        self.save()
        resolved = load_project(self.root).resolve("workers")
        self.assertEqual("resume_session", resolved["limits"]["round"]["on_limit"])
        self.assertEqual("new_flow", resolved["limits"]["flow"]["on_limit"])
        for candidate in (
            {**flow, "session_scope": "flow"},
            {**flow, "limits": {"flow": {"on_limit": "new_flow"}}},
            {"steps": [{"id": "think", "mode": "goal", "native_goal_required": True}]},
        ):
            write_yaml(self.root / "flows" / "cycle.yaml", candidate)
            self.error("unknown_field", lambda: load_project(self.root))
        write_yaml(self.root / "flows" / "cycle.yaml", flow)
        self.role["execution"]["mode"] = "single_round"
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def test_tool_filename_default_and_sparse_frontmatter_round_trip(self):
        spec = {
            "description": "Return a value",
            "implementation": "example.echo",
            "input_schema": {"type": "object", "properties": {}},
            "output_schema": {"type": "object"},
        }
        tool_path = self.root / "tools" / "echo.md"
        tool_path.parent.mkdir()

        def write_tool(value):
            tool_path.write_text(
                "---\n"
                + yaml.safe_dump(value, sort_keys=False)
                + "---\nTool documentation.\n",
                encoding="utf-8",
            )

        write_tool(spec)
        config = load_project(self.root)
        self.assertEqual("echo", config.tools["echo"]["id"])
        self.assertEqual(spec, config.source_document("tools/echo.md"))
        self.assertNotIn("documentation", config.source_document("tools/echo.md"))
        write_tool({**spec, "id": "custom.echo"})
        self.assertIn("custom.echo", load_project(self.root).tools)
        write_tool({**spec, "retry_safe": True})
        self.error("unknown_field", lambda: load_project(self.root))

    def test_status_requirements_expose_existing_native_transition_constraints(self):
        self.state.update(
            initial_status="pending",
            status_values=["pending", "done"],
            status_transitions=[{"from": ["pending"], "to": "done"}],
            status_requirements={"done": {"reason": True, "evidence_refs": True}},
        )
        self.save()
        config = load_project(self.root)
        self.assertEqual(
            {"reason": True, "evidence_refs": True},
            config.states["notes"]["status_requirements"]["done"],
        )
        for requirements, code in (
            ({"absent": {"reason": True}}, "config_invalid"),
            ({"done": {"reason": "yes"}}, "config_invalid"),
            ({"done": {"evidence_refs": []}}, "config_invalid"),
            ({"done": {"run_verifier": True}}, "unknown_field"),
            ([], "config_invalid"),
        ):
            with self.subTest(requirements=requirements):
                self.state["status_requirements"] = requirements
                self.save()
                self.error(code, lambda: load_project(self.root))

    def test_duplicate_yaml_keys_and_unknown_keys_fail_before_use(self):
        with (self.root / "project.yaml").open("a") as file:
            file.write("\nproject: {}\n")
        self.error("duplicate_key", lambda: load_project(self.root))
        self.save()
        self.project["deployment"]["instnce_groups"] = {}
        self.save()
        self.error("unknown_field", lambda: load_project(self.root))

    def test_trigger_rule_reuses_role_permissions_and_local_capacity(self):
        self.project["triggers"] = {
            "new_note": {"material": "notes", "roles": {"researcher": 2}}
        }
        group = copy.deepcopy(self.project["deployment"]["instance_groups"]["workers"])
        group.pop("count")
        group["max_concurrent"] = 3
        self.project["deployment"]["instance_groups"]["on_demand"] = group
        self.role["permissions"]["read"]["notes"] = {
            "records": "bound_record",
            "fields": ["id", "domain.body"],
        }
        self.save()
        config = load_project(self.root)
        self.assertEqual({"researcher": 2}, config.triggers["new_note"]["roles"])
        self.assertEqual({}, config.triggers["new_note"]["where"])
        self.assertNotIn("activation", config.characters["researcher"])
        self.assertEqual(1, config.groups["workers"]["count"])
        self.assertEqual(3, config.groups["on_demand"]["max_concurrent"])
        self.assertEqual(
            ["id", "domain.body"],
            config.resolve("on_demand")["permissions_layers"][0]["read"]["notes"][
                "fields"
            ],
        )

    def test_trigger_rules_reject_ambiguous_or_unreadable_targets(self):
        valid = {"material": "notes", "roles": {"researcher": 1}}
        invalid = [
            {"material": "absent", "roles": {"researcher": 1}},
            {"material": "notes", "roles": {}},
            {"material": "notes", "roles": {"absent": 1}},
            {"material": "notes", "roles": {"researcher": 0}},
            {"material": "notes", "roles": {"researcher": True}},
            {"material": "notes", "roles": {"researcher": 1.5}},
            {"material": "notes", "roles": ["researcher"]},
            {**valid, "where": []},
            {**valid, "where": {"domain.missing": "x"}},
            {**valid, "where": {"domain.body": {"bad_operator": "x"}}},
            {**valid, "where": {"record_state": "missing_state"}},
            {**valid, "where": {"status": "missing_status"}},
        ]
        for rule in invalid:
            with self.subTest(rule=rule):
                self.project["triggers"] = {"new_note": rule}
                self.save()
                self.error("config_invalid", lambda: load_project(self.root))
        self.project["triggers"] = {"new_note": valid}
        self.role["permissions"]["read"] = {}
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def test_old_activation_and_redundant_trigger_configuration_are_rejected(self):
        self.role["activation"] = {"kind": "persistent"}
        self.save()
        self.error("unknown_field", lambda: load_project(self.root))
        del self.role["activation"]
        self.role["permissions"]["read"]["notes"] = {"records": "bound_task"}
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))
        self.role["permissions"]["read"]["notes"] = {}
        for key, value in {
            "source": {"material": "notes"},
            "input": {"fields": ["domain.body"]},
            "source_access": "bound_record",
            "on": "enters_match",
            "targets": [{"character": "researcher", "count": 1}],
        }.items():
            with self.subTest(key=key):
                self.project["triggers"] = {
                    "new_note": {
                        "material": "notes",
                        "roles": {"researcher": 1},
                        key: value,
                    }
                }
                self.save()
                self.error("unknown_field", lambda: load_project(self.root))

    def test_trigger_counts_are_common_but_node_capacity_is_local(self):
        self.project["triggers"] = {
            "new_note": {"material": "notes", "roles": {"researcher": 2}}
        }
        group = self.project["deployment"]["instance_groups"]["workers"]
        group.pop("count")
        group["max_concurrent"] = 1
        self.save()
        before = load_project(self.root)
        group["max_concurrent"] = 4
        self.save()
        local = load_project(self.root)
        self.assertEqual(before.common_version, local.common_version)
        validate_update(before, local)
        self.project["triggers"]["new_note"]["roles"]["researcher"] = 3
        self.save()
        shared = load_project(self.root)
        self.assertNotEqual(local.common_version, shared.common_version)
        self.error("common_config_change", lambda: validate_update(local, shared))
        validate_update(local, shared, allow_common=True)

    def test_bound_completion_uses_source_statuses_without_repeating_material(self):
        self.state.update(initial_status="pending", status_values=["pending", "done"])
        self.project["triggers"] = {
            "pending_note": {
                "material": "notes",
                "where": {"status": "pending"},
                "roles": {"researcher": 1},
            }
        }
        self.role["task_completion"] = {"status_in": ["done"]}
        self.save()
        before = load_project(self.root)
        self.assertEqual(
            {"status_in": ["done"]}, before.characters["researcher"]["task_completion"]
        )
        self.role["task_completion"]["status_in"] = ["absent"]
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))
        self.role["task_completion"]["status_in"] = ["pending"]
        self.save()
        changed = load_project(self.root)
        self.assertNotEqual(before.common_version, changed.common_version)

    def test_reference_status_lists_allow_only_declared_distinct_statuses(self):
        self.state.update(initial_status="unreviewed", status_values=["unreviewed", "verified", "dead"])
        self.state["domain_fields"]["parent"] = {"type": "record_ref", "description": "Live premise", "reference_where": {"material": "notes", "status": ["unreviewed", "verified"]}}
        self.save()
        self.assertEqual(["unreviewed", "verified"], load_project(self.root).states["notes"]["domain_fields"]["parent"]["reference_where"]["status"])
        for bad in ([], ["absent"], ["verified", "verified"], ["verified", 1]):
            self.state["domain_fields"]["parent"]["reference_where"]["status"] = bad
            self.save()
            self.error("config_invalid", lambda: load_project(self.root))

    def test_completion_after_round_is_optional_boolean_common_configuration(self):
        self.state.update(initial_status="pending", status_values=["pending", "done"])
        self.role["task_completion"] = {"material": "notes", "status_in": ["done"]}
        self.save()
        before = load_project(self.root)
        self.assertNotIn("after_round", before.source_document("characters/researcher.yaml")["task_completion"])
        self.role["task_completion"]["after_round"] = True
        self.save()
        changed = load_project(self.root)
        self.assertTrue(changed.characters["researcher"]["task_completion"]["after_round"])
        self.assertNotEqual(before.common_version, changed.common_version)
        for invalid in ("true", 1, None):
            self.role["task_completion"]["after_round"] = invalid
            self.save()
            self.error("config_invalid", lambda: load_project(self.root))

    def test_group_requires_one_creation_quantity_and_nodes_may_omit_target_groups(
        self,
    ):
        group = self.project["deployment"]["instance_groups"]["workers"]
        group["max_concurrent"] = 2
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))
        del group["count"]
        del group["max_concurrent"]
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))
        self.project["deployment"]["instance_groups"] = {}
        self.project["triggers"] = {
            "new_note": {"material": "notes", "roles": {"researcher": 1}}
        }
        self.save()
        self.assertEqual({}, load_project(self.root).groups)

    def test_group_claimable_round_trips_and_is_not_backfilled_into_source(self):
        from cordate.config.runtime_defaults import runtime_summary

        group = self.project["deployment"]["instance_groups"]["workers"]
        config = load_project(self.root)
        self.assertNotIn("claimable", config.groups["workers"])
        self.assertNotIn(
            "claimable", config.raw["deployment"]["instance_groups"]["workers"]
        )
        self.assertNotIn("claimable", config.resolve("workers")["group_config"])
        source = config.source_document("agents.yaml")
        self.assertNotIn(
            "claimable", source["deployment"]["instance_groups"]["workers"]
        )
        # The runtime defaults view neither invents a default claimable flag
        # nor writes anything back into the authored source document.
        summary = runtime_summary(source)
        self.assertEqual({"workers": {"count": 1}}, summary["groups"])
        self.assertNotIn(
            "claimable", source["deployment"]["instance_groups"]["workers"]
        )

        for value in (True, False):
            with self.subTest(value=value):
                group["claimable"] = value
                self.save()
                loaded = load_project(self.root)
                self.assertIs(value, loaded.groups["workers"]["claimable"])
                self.assertIs(
                    value,
                    loaded.raw["deployment"]["instance_groups"]["workers"][
                        "claimable"
                    ],
                )
                self.assertIs(
                    value,
                    loaded.resolve("workers")["group_config"]["claimable"],
                )
                document = loaded.source_document("agents.yaml")
                self.assertIs(
                    value,
                    document["deployment"]["instance_groups"]["workers"][
                        "claimable"
                    ],
                )
                runtime_summary(document)
                self.assertIs(
                    value,
                    document["deployment"]["instance_groups"]["workers"][
                        "claimable"
                    ],
                )

        for value in ("yes", 1, None):
            with self.subTest(invalid=value):
                group["claimable"] = value
                self.save()
                with self.assertRaises(ResearchError) as caught:
                    load_project(self.root)
                self.assertEqual(
                    "config_invalid",
                    caught.exception.code,
                    caught.exception.to_dict(),
                )
                self.assertEqual(
                    "groups.workers.claimable",
                    caught.exception.details.get("path"),
                )

    def test_only_trigger_capacity_can_be_unlimited_and_still_requires_a_known_executor(self):
        group = self.project["deployment"]["instance_groups"]["workers"]
        group["count"] = None
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))
        del group["count"]
        group["max_concurrent"] = None
        self.save()
        self.assertIsNone(load_project(self.root).groups["workers"]["max_concurrent"])
        group["executor"] = "missing"
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))
        group["max_concurrent"] = 0
        self.save()
        self.assertEqual(0, load_project(self.root).groups["workers"]["max_concurrent"])

    def test_untrusted_paths_and_external_symlinks_are_rejected(self):
        outside = Path(self.temporary.name) / "outside.md"
        outside.write_text("Not part of this project", encoding="utf-8")
        (self.root / "prompts" / "outside.md").symlink_to(outside)
        self.error("config_invalid", lambda: load_project(self.root))
        (self.root / "prompts" / "outside.md").unlink()
        self.role["prompt"] = "../outside.md"
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def test_malformed_domain_definition_and_boolean_count_fail(self):
        del self.state["domain_fields"]["body"]["description"]
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))
        self.state["domain_fields"]["body"]["description"] = "Body"
        self.state["domain_fields"]["body"]["minimum"] = 0
        self.save()
        self.error("invalid_schema", lambda: load_project(self.root))
        del self.state["domain_fields"]["body"]["minimum"]
        self.project["deployment"]["instance_groups"]["workers"]["count"] = True
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def test_model_policy_is_common_constraint_even_for_flow_override(self):
        self.project["model_policies"] = {
            "approved": {"allowed_model_ids": ["test-model"]}
        }
        self.role["model_policy"] = "approved"
        self.project["deployment"]["instance_groups"]["workers"]["model"] = "unapproved"
        self.save()
        self.error("model_forbidden", lambda: load_project(self.root))

    def test_material_switches_enforce_independent_read_and_write(self):
        self.role["permissions"] = {"notes": {"read": False, "write": True}}
        self.save()
        config = load_project(self.root)
        permissions = config.characters["researcher"]["permissions"]
        self.assertNotIn("notes", permissions.get("read", {}))
        self.assertEqual({"append", "replace", "invalidate", "set_status"},
                         set(permissions["write"]["notes"]["actions"]))
        for invalid in ({"read": 1}, {"write": "false"}, {"delete": True}):
            self.role["permissions"]["notes"] = invalid
            self.save()
            with self.assertRaises(ResearchError):
                load_project(self.root)

    def test_proposal_permission_requires_a_workflow_and_rejects_legacy_aliases(self):
        self.role["permissions"]["propose"] = {"notes": {"actions": ["append"]}}
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))
        del self.role["permissions"]["propose"]
        self.role["tools"] = ["state.propose"]
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))
        del self.role["tools"]
        self.role["permissions"]["read"]["notes"] = {"records": "own_submission"}
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def test_materials_reject_removed_workflow_fields(self):
        for key, value in {
            "purpose": "proposal_inbox",
            "proposal_collection": "notes",
            "review_policy": {"require_proposal_ref": True},
            "finalization": {"done": {"require_result_refs": True}},
        }.items():
            with self.subTest(key=key):
                self.state[key] = value
                self.save()
                self.error("unknown_field", lambda: load_project(self.root))
                del self.state[key]

    def test_model_source_policy_is_nonempty_and_part_of_common_config(self):
        self.project["model_policies"] = {
            "approved": {
                "allowed_model_ids": ["test-model"],
                "allowed_sources": ["host:trusted-reviewer"],
            }
        }
        self.role["model_policy"] = "approved"
        self.save()
        original = load_project(self.root)
        self.project["model_policies"]["approved"]["allowed_sources"] = ["host:other"]
        self.save()
        self.assertNotEqual(
            original.common_version, load_project(self.root).common_version
        )
        for invalid in ([], "host:trusted-reviewer", [""], [True]):
            self.project["model_policies"]["approved"]["allowed_sources"] = invalid
            self.save()
            self.error("config_invalid", lambda: load_project(self.root))

    def test_permissions_omitted_inherit_empty_deny_and_escalation_is_rejected(self):
        first = load_project(self.root).resolve("workers")
        self.assertEqual(1, len(first["permissions_layers"]))
        self.project["deployment"]["instance_groups"]["workers"]["permissions"] = {}
        self.save()
        second = load_project(self.root).resolve("workers", instance_permissions={})
        self.assertEqual(
            [self.role["permissions"], {}, {}], second["permissions_layers"]
        )
        self.project["deployment"]["instance_groups"]["workers"]["permissions"] = {
            "write": {"notes": {"actions": ["replace"]}}
        }
        self.save()
        self.error("permission_escalation", lambda: load_project(self.root))

    def test_private_material_is_inferred_from_scope_and_actual_role_permissions(self):
        self.state["scope"] = "instance_private"
        self.save()
        config = load_project(self.root)
        self.assertEqual("instance_private", config.states["notes"]["scope"])
        self.assertEqual(["notes"], config.characters["researcher"]["private_states"])
        self.role["permissions"] = {}
        self.save()
        self.assertEqual(
            [], load_project(self.root).characters["researcher"]["private_states"]
        )
        self.role["private_states"] = ["notes"]
        self.save()
        self.error("unknown_field", lambda: load_project(self.root))
        del self.role["private_states"]
        self.state["scope"] = "role_private"
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def add_flow(self):
        self.role["execution"] = {"flow": "cycle"}
        flow = {
            "steps": [
                {"id": "select"},
                {
                    "id": "think",
                    "mode": "goal",
                    "session": {"action": "resume", "step": "select"},
                },
            ],
        }
        write_yaml(self.root / "flows" / "cycle.yaml", flow)
        self.save()
        return flow

    def test_flow_goal_and_previous_named_session_and_invalid_forward_reference(self):
        flow = self.add_flow()
        config = load_project(self.root)
        self.assertEqual("goal", config.resolve("workers", "think")["mode"])
        self.assertEqual(
            "select", config.resolve("workers", "think")["session"]["step"]
        )
        flow["steps"][0]["session"] = {"action": "resume", "step": "think"}
        write_yaml(self.root / "flows" / "cycle.yaml", flow)
        self.error("config_invalid", lambda: load_project(self.root))

    def test_selected_material_mode_requires_preceding_selector(self):
        flow = self.add_flow()
        flow["steps"][1]["state_input"] = "selected_material_only"
        write_yaml(self.root / "flows" / "cycle.yaml", flow)
        self.error("config_invalid", lambda: load_project(self.root))
        flow["steps"][1]["input_from_step"] = "select"
        write_yaml(self.root / "flows" / "cycle.yaml", flow)
        self.error("config_invalid", lambda: load_project(self.root))
        flow["steps"][1]["session"] = {"action": "new"}
        write_yaml(self.root / "flows" / "cycle.yaml", flow)
        self.assertEqual(
            "select",
            load_project(self.root).resolve("workers", "think")["input_from_step"],
        )

    def test_omitted_flow_step_session_starts_new_even_when_outer_role_resumes(self):
        flow = self.add_flow()
        self.role["execution"]["session"] = {"action": "resume"}
        flow["steps"][1].pop("session")
        flow["steps"][1].update(
            state_input="selected_material_only", input_from_step="select"
        )
        write_yaml(self.root / "flows" / "cycle.yaml", flow)
        self.save()
        config = load_project(self.root)
        self.assertEqual(
            {"action": "new"}, config.resolve("workers", "select")["session"]
        )
        self.assertEqual(
            {"action": "new"}, config.resolve("workers", "think")["session"]
        )

    def test_publication_merge_preserves_local_choices_and_path_meaning(self):
        self.project["project"]["network"] = {
            "mode": "decentralized",
            "initial_node_id": "node-a",
        }
        self.save()
        local = load_project(self.root)
        publisher_dir = Path(self.temporary.name) / "publisher"
        shutil.copytree(self.root, publisher_dir)
        remote_raw = copy.deepcopy(self.project)
        remote_raw["project"]["limits"] = {"token_limit": 40000}
        remote_raw["deployment"]["node_id"] = "publisher-node"
        remote_raw["deployment"]["instance_groups"]["workers"]["count"] = 12
        write_yaml(publisher_dir / "project.yaml", remote_raw)
        (publisher_dir / "prompts" / "researcher.md").write_text(
            "Publisher default prompt", encoding="utf-8"
        )
        published = load_project(publisher_dir)
        destination = Path(self.temporary.name) / "merged"
        merged = merge_published_config(local, dict(published._files), destination)
        self.assertEqual(local.node_id, merged.node_id)
        self.assertEqual(1, merged.groups["workers"]["count"])
        self.assertEqual("Role instructions.", merged.resolve("workers")["prompt"])
        self.assertEqual(40000, merged.project["limits"]["token_limit"])
        self.assertEqual(published.common_version, merged.common_version)
        self.assertEqual(destination.resolve(), merged.root)
        expected_storage = str(
            (local.root / local.deployment["state_storage"]["directory"]).resolve()
        )
        self.assertEqual(
            expected_storage, merged.deployment["state_storage"]["directory"]
        )
        self.assertEqual(local.version, load_project(self.root).version)

    def test_publication_that_disallows_local_model_cannot_silently_change_model(self):
        local = load_project(self.root)
        publisher_dir = Path(self.temporary.name) / "publisher"
        shutil.copytree(self.root, publisher_dir)
        remote_raw = copy.deepcopy(self.project)
        remote_raw["model_policies"] = {
            "approved": {"allowed_model_ids": ["new-model"]}
        }
        remote_raw["deployment"]["instance_groups"]["workers"]["model"] = "new-model"
        remote_role = copy.deepcopy(self.role)
        remote_role["model_policy"] = "approved"
        write_yaml(publisher_dir / "project.yaml", remote_raw)
        write_yaml(publisher_dir / "characters" / "researcher.yaml", remote_role)
        published = load_project(publisher_dir)
        destination = Path(self.temporary.name) / "rejected"
        self.error(
            "model_forbidden",
            lambda: merge_published_config(local, dict(published._files), destination),
        )
        self.assertFalse(destination.exists())
        self.assertEqual("test-model", local.groups["workers"]["model"])

    def test_publication_cannot_escape_or_overwrite_an_existing_directory(self):
        local = load_project(self.root)
        files = dict(local._files)
        files["../escaped.txt"] = b"unsafe"
        self.error(
            "publication_path",
            lambda: merge_published_config(
                local, files, Path(self.temporary.name) / "candidate"
            ),
        )
        self.assertFalse((Path(self.temporary.name) / "escaped.txt").exists())
        self.error(
            "publication_destination",
            lambda: merge_published_config(local, dict(local._files), self.root),
        )

    def test_limits_take_min_and_prompt_assets_append_without_duplicate_required(self):
        flow = self.add_flow()
        group = self.project["deployment"]["instance_groups"]["workers"]
        self.role["limits"] = {
            "round": {"token_limit": 100, "execution_time_limit": 100}
        }
        group["limits"] = {"round": {"token_limit": 70}}
        flow["limits"] = {"round": {"token_limit": 80}, "flow": {"token_limit": 200}}
        flow["steps"][1]["limits"] = {
            "round": {"execution_time_limit": 20, "on_limit": "continue_goal"}
        }
        (self.root / "assets").mkdir()
        (self.root / "assets" / "rule.md").write_text(
            "One required rule", encoding="utf-8"
        )
        (self.root / "prompts" / "extra.md").write_text(
            "Extra instructions", encoding="utf-8"
        )
        self.role["reference_assets"] = ["assets/rule.md"]
        group["required_assets"] = ["assets/rule.md"]
        flow["steps"][1]["required_assets"] = ["assets/rule.md"]
        group["prompt"] = "prompts/extra.md"
        self.save()
        write_yaml(self.root / "flows" / "cycle.yaml", flow)
        resolved = load_project(self.root).resolve("workers", "think")
        self.assertEqual(
            {
                "token_limit": 70,
                "execution_time_limit": 20,
                "on_limit": "continue_goal",
            },
            resolved["limits"]["round"],
        )
        self.assertEqual(["assets/rule.md"], resolved["required_assets"])
        self.assertEqual([], resolved["reference_assets"])
        self.assertEqual(1, resolved["prompt"].count("One required rule"))
        self.assertLess(
            resolved["prompt"].index("Role instructions"),
            resolved["prompt"].index("Extra instructions"),
        )

    def test_required_tool_cannot_be_removed_by_a_lower_selection(self):
        self.role["required_tools"] = ["state.get"]
        self.project["deployment"]["instance_groups"]["workers"]["tools"] = []
        self.save()
        self.error("config_invalid", lambda: load_project(self.root))

    def test_local_autonomy_keeps_common_fingerprint_but_cannot_change_common_policy(
        self,
    ):
        before = load_project(self.root)
        group = self.project["deployment"]["instance_groups"]["workers"]
        group["count"] = 7
        group["model"] = "another-local-model"
        self.save()
        after = load_project(self.root, baseline=before)
        self.assertNotEqual(before.version, after.version)
        self.assertEqual(before.common_version, after.common_version)
        self.role["permissions"]["write"]["notes"]["actions"].append("replace")
        self.save()
        changed = load_project(self.root)
        self.error("common_config_change", lambda: validate_update(after, changed))
        validate_update(after, changed, allow_common=True)

    def test_authorized_common_update_still_cannot_change_existing_field_type(self):
        before = load_project(self.root)
        self.state["domain_fields"]["body"]["type"] = "integer"
        self.save()
        after = load_project(self.root)
        self.error(
            "state_incompatible",
            lambda: validate_update(before, after, allow_common=True),
        )

    def test_failed_hot_update_leaves_original_snapshot_active(self):
        before = load_project(self.root)
        manager = ConfigManager(before)
        self.project["deployment"]["execution_source"] = "typo"
        self.save()
        self.error("config_invalid", manager.reload)
        self.assertIs(before, manager.current)
        self.assertEqual("config_invalid", manager.last_error["code"])
        self.project["deployment"]["execution_source"] = "host"
        self.project["deployment"]["instance_groups"]["workers"][
            "executor"
        ] = "ignored-host-setting"
        self.save()
        updated = manager.reload()
        self.assertIs(updated, manager.current)
        self.assertIsNone(manager.last_error)

    def test_complete_tool_schema_subset_normalizes_only_exact_integer(self):
        schema = {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "minimum": 1, "maximum": 4},
                "names": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                    "maxItems": 2,
                },
            },
            "required": ["count", "names"],
            "additionalProperties": False,
        }
        validate_json_schema(schema)
        self.assertEqual(
            2, validate_value({"count": 2.0, "names": ["a"]}, schema)["count"]
        )
        for count in (True, 1.2, -1, float("nan")):
            with self.subTest(count=count):
                self.error(
                    "invalid_arguments",
                    lambda: validate_value({"count": count, "names": ["a"]}, schema),
                )
        self.error(
            "invalid_arguments",
            lambda: validate_value({"count": 2, "names": [], "secret": 1}, schema),
        )
        unsupported = copy.deepcopy(schema)
        unsupported["allOf"] = []
        self.error("invalid_schema", lambda: validate_json_schema(unsupported))

    def test_complete_example_has_no_per_node_fingerprint_dependency(self):
        shutil.rmtree(self.root)
        shutil.copytree(EXAMPLE, self.root)
        one = load_project(self.root)
        raw = yaml.safe_load((self.root / "agents.yaml").read_text(encoding="utf-8"))
        raw["deployment"]["node_id"] = "node-b"
        raw["deployment"]["instance_groups"]["coordination"]["count"] = 0
        raw["deployment"]["instance_groups"]["research_codex"]["count"] = 9
        write_yaml(self.root / "agents.yaml", raw)
        two = load_project(self.root)
        self.assertEqual(one.common_version, two.common_version)
        self.assertNotEqual(one.version, two.version)


if __name__ == "__main__":
    unittest.main()
