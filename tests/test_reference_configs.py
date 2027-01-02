"""Reference assets and real template loading, without provider requests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import yaml
from unittest.mock import patch

from cordate.app import Node
from cordate.scaffold import initialize_project

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ("danus", "xean", "pharos", "pharos-simple", "virtual_lab", "storm", "sciagents", "aletheia")


class ReferenceAssetTests(unittest.TestCase):
    def test_every_bundled_role_follows_the_five_part_outline(self):
        headings = ["输入材料", "执行任务", "执行方法", "产出与完成条件", "约束"]
        for folder in ("src/cordate/templates", "profiles/src/cordate_profiles/templates"):
            for role in (ROOT / folder).glob("*/characters/*.yaml"):
                with self.subTest(role=role):
                    config = yaml.safe_load(role.read_text())
                    path = role.parent.parent / config.get("prompt", f"prompts/{role.stem}.md")
                    lines = path.read_text().splitlines()
                    positions = [lines.index("## " + heading) for heading in headings]
                    self.assertEqual(sorted(positions), positions)
                    for start, end in zip(positions, positions[1:] + [len(lines)]):
                        self.assertTrue(any(line.strip() for line in lines[start+1:end]))

    def check_manifest(self, name):
        root = ROOT / "examples" / name
        manifest_path = root / "assets/provenance.json"
        if not manifest_path.exists():
            manifest_path = root / "assets/upstream/manifest.json"
        manifest = json.loads(manifest_path.read_text())
        entries = []
        for group in manifest.values():
            if not isinstance(group, list):
                continue
            for item in group:
                if not isinstance(item, dict) or "sha256" not in item:
                    continue
                relative = item.get(
                    "saved_as", item.get("local_path", item.get("path"))
                )
                if relative:
                    entries.append((relative, item))
                    if "modified" in item:
                        self.assertIs(item["modified"], False)
        self.assertEqual(40, len(manifest["commit"]))
        self.assertTrue(entries)
        for relative, entry in entries:
            with self.subTest(profile=name, path=relative):
                data = (root / relative).read_bytes()
                self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
                if "bytes" in entry:
                    self.assertEqual(entry["bytes"], len(data))

    def test_aletheia_original_prompt_excerpts_are_unchanged(self):
        self.check_manifest("aletheia")

    def test_danus_original_files_are_unchanged(self):
        self.check_manifest("danus")

    def test_xean_original_and_rendered_prompts_are_unchanged(self):
        self.check_manifest("xean")

    def test_pharos_original_files_are_unchanged(self):
        self.check_manifest("pharos")

    def test_virtual_lab_original_files_and_rendered_prompts_are_unchanged(self):
        self.check_manifest("virtual_lab")

    def test_storm_original_files_and_signatures_are_unchanged(self):
        self.check_manifest("storm")

    def test_sciagents_original_files_and_twelve_prompt_templates_are_unchanged(self):
        self.check_manifest("sciagents")


class ReferenceTemplateTests(unittest.IsolatedAsyncioTestCase):
    def entries(self, *, group):
        if group == "cordate.templates":
            return [
                SimpleNamespace(
                    name=name,
                    load=lambda name=name: lambda: ROOT / "examples" / name,
                )
                for name in PROFILES
            ]
        # No scientific extension is available: all cases are native configurations.
        return []

    async def check_template(self, name):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / name
            with patch("importlib.metadata.entry_points", side_effect=self.entries):
                config = initialize_project(
                    destination,
                    template=name,
                    project_id="test-" + name,
                    node_id="chosen-node",
                    model="chosen-model",
                )
                self.assertEqual("chosen-node", config.project["master_node_id"])
                self.assertEqual([], config.deployment.get("extensions", []))
                self.assertEqual(
                    "configured_executor", config.deployment["execution_source"]
                )
                for role in config.characters.values():
                    self.assertNotIn("activation", role)
                    self.assertLessEqual(
                        set(role.get("permissions", {})), {"read", "write", "propose"}
                    )
                    if role.get("model_policy"):
                        self.assertEqual(
                            (["gpt-6-sol", "gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-astra", "gpt-6.2-astra"]
                             if name == "danus" else ["chosen-model"]),
                            config.raw["model_policies"][role["model_policy"]][
                                "allowed_model_ids"
                            ],
                        )
                task_profiles = {
                    "danus", "pharos", "pharos-simple", "xean",
                    "virtual_lab", "storm", "sciagents", "aletheia",
                }
                if name in task_profiles:
                    self.assertEqual({}, config.triggers)
                    self.assertTrue(
                        all(
                            "task_completion" not in role
                            for role in config.characters.values()
                        )
                    )
                    expected_states = {
                        "danus": {
                            "tasks", "facts", "global_memory", "glossary",
                            "project_status", "sources", "user_messages",
                        },
                        "pharos": {
                            "tasks", "facts", "global_memory", "glossary",
                            "project_status", "sources", "user_messages",
                            "route_board", "checkpoints", "expert_guidance",
                            "computations", "worker_reports",
                        },
                        "pharos-simple": {
                            "tasks", "facts", "global_memory", "glossary",
                            "project_status", "sources", "user_messages",
                            "route_board", "checkpoints", "expert_guidance",
                            "computations", "worker_reports", "conjectures",
                        },
                        "xean": {
                            "tasks", "notes", "facts", "proposals", "checks",
                            "proofs", "filings", "review_feedback", "campaign",
                            "search_runs", "user_messages",
                        },
                        "virtual_lab": {
                            "tasks", "meetings", "turns", "sources", "retrievals",
                            "summaries", "lab_status", "user_messages",
                        },
                        "storm": {
                            "tasks", "sources", "results", "retrievals", "articles",
                            "feedback", "campaign", "user_messages",
                        },
                        "sciagents": {
                            "tasks", "knowledge_graph", "paths", "sources", "results",
                            "hypotheses", "research_reports", "campaign", "user_messages",
                        },
                        "aletheia": {
                            "tasks", "problems", "candidates", "reviews", "solutions",
                            "unresolved",
                        },
                    }[name]
                    self.assertEqual(expected_states, set(config.states))
                    for removed in (
                        "assignments", "goal", "helper_tasks", "helper_results",
                        "local_memory", "recheck_tasks", "recheck_reports",
                        "review_feedback",
                    ) if name in {"danus", "pharos", "pharos-simple"} else ("goal",):
                        self.assertNotIn(removed, config.states)
                    if name in {"pharos", "pharos-simple"}:
                        self.assertNotIn("proposal", config.states["facts"])
                        self.assertNotIn("proposal", config.states["glossary"])
                        self.assertEqual(["verified", "needs_review"], config.states["facts"]["status_values"])
                        self.assertEqual(["accepted", "needs_review"], config.states["glossary"]["status_values"])
                        self.assertEqual("verified", config.states["facts"]["initial_status"])
                        self.assertEqual("accepted", config.states["glossary"]["initial_status"])
                    if name == "pharos-simple":
                        self.assertNotIn("conjecture_tasks", config.states)
                        self.assertEqual("message_board", config.states["conjectures"]["kind"])
                        self.assertEqual(["活跃", "已否定", "已证明"], config.states["conjectures"]["status_values"])
                    if name in {"danus", "pharos", "pharos-simple"}:
                        self.check_research_task_profile(name, config)
                    else:
                        self.check_migrated_task_profile(name, config)
                else:
                    self.assertTrue(config.triggers)
                    for trigger in config.triggers.values():
                        self.assertLessEqual(set(trigger), {"material", "where", "roles"})
                        for role_id, count in trigger["roles"].items():
                            self.assertEqual(1, count)
                            role = config.characters[role_id]
                            if config.states[trigger["material"]].get("proposal"):
                                # Proposal triggers hide other pending drafts while keeping formal premises readable.
                                self.assertEqual("all", role["permissions"]["read"][trigger["material"]].get("records", "all"))
                            else:
                                self.assertEqual("bound_record", role["permissions"]["read"][trigger["material"]]["records"])
                            self.assertTrue(role["task_completion"]["status_in"])
                for material in config.states.values():
                    self.assertFalse(
                        set(material)
                        & {
                            "purpose",
                            "proposal_collection",
                            "review_policy",
                            "finalization",
                        }
                    )
                for group_id in config.deployment["instance_groups"]:
                    effective = config.resolve(group_id)
                    fixed_review = name == "danus" and config.groups[group_id]["character"] == "verifier"
                    self.assertEqual("gpt-6.2-astra" if fixed_review else "chosen-model", effective["model"])
                    self.assertEqual("codex" if fixed_review or name in {"pharos", "pharos-simple"} else "pi", effective["executor"])
                async with Node(destination, auto_drive=False) as node:
                    self.assertEqual(0, len(node.runtime.extensions))
                    self.assertTrue(node.runtime.list_instances())
                    self.assertNotIn("policy", node.config.characters)
                    self.assertNotIn("fact_gate", node.config.characters)
                    self.assertTrue(
                        any(
                            "state.query" in role.get("tools", [])
                            for role in node.config.characters.values()
                        )
                    )
                    # Editing a task remains possible while original LICENSE,
                    # Python/TypeScript and other archived assets are present.
                    edited = "assets/template-test.md"
                    before = node.config.version
                    result = await node.edit_config({edited: "Task input\n"}, before)
                    self.assertNotEqual(before, result["version"])
                    self.assertEqual("Task input\n", node.read_config_file(edited))
                ReferenceAssetTests().check_manifest(name)

    def check_research_task_profile(self, name, config):
        completion = config.project["completion"]
        self.assertEqual("project_status", completion["material"])
        self.assertNotIn("goal", completion)
        self.assertEqual(["main"], completion["writer_roles"])
        self.assertEqual(
            {
                "domain.kind": "completion",
                "record_state": "active",
            },
            completion["where"],
        )
        self.assertEqual("tasks", config.tasks["material"])
        expected_types = {
            "danus": [
                "research",
                "helper",
                "review_fact",
                "review_definition",
                "recheck",
            ],
            "pharos": [
                "research",
                "helper",
                "review_fact",
                "review_definition",
                "recheck",
            ],
            "pharos-simple": [
                "research",
                "helper",
                "review_fact",
                "review_definition",
                "recheck",
                "conjecture_propose",
                "conjecture_check",
                "conjecture_refute",
                "conjecture_prove",
                "conjecture_subordinate",
                "conjecture_review",
            ],
        }[name]
        self.assertEqual(expected_types, list(config.tasks["types"]))
        review_fact_creators = {
            "danus": ["worker", "main"],
            "pharos": ["worker"],
            "pharos-simple": ["worker", "conjecture_prover", "conjecture_refuter"],
        }[name]
        type_rows = [
            ("research", "worker", "assigned", True, "P2", ["main"]),
            ("helper", "helper", "dedicated", False, "P2", ["main"]),
            ("review_fact", "verifier", "dedicated", False, "P1", review_fact_creators),
            ("review_definition", "verifier", "dedicated", False, "P1", ["worker", "main"]),
            ("recheck", "verifier", "dedicated", False, "P1", ["main", "worker"]),
        ]
        if name == "pharos-simple":
            type_rows += [
                ("conjecture_propose", "numeric_explorer", "dedicated", False, "P2", ["main", "independent_researcher"]),
                ("conjecture_check", "numeric_checker", "dedicated", False, "P2", ["main", "independent_researcher"]),
                ("conjecture_refute", "conjecture_refuter", "dedicated", False, "P2", ["main", "independent_researcher"]),
                ("conjecture_prove", "conjecture_prover", "dedicated", False, "P2", ["main", "independent_researcher"]),
                ("conjecture_subordinate", "subordinate_researcher", "dedicated", False, "P2", ["main", "independent_researcher"]),
                ("conjecture_review", "verifier", "dedicated", False, "P1", ["main", "independent_researcher"]),
            ]
        for kind, assignee, dispatch, preemptible, priority, creators in type_rows:
            definition = config.tasks["types"][kind]
            self.assertEqual(assignee, definition["assignee"], kind)
            self.assertEqual(dispatch, definition["dispatch"], kind)
            self.assertIs(preemptible, definition["preemptible"], kind)
            self.assertEqual(priority, definition["initial_priority"], kind)
            self.assertEqual(creators, definition["create_roles"], kind)
            self.assertEqual("default", definition["initial_stage"], kind)
        helper_result = config.tasks["types"]["helper"]["stages"]["default"]["result"]
        self.assertTrue(helper_result["body"]["required"])
        self.assertEqual(["unverified"], helper_result["evidence_status"]["enum"])
        for kind in ("review_fact", "review_definition"):
            accepted = config.tasks["types"][kind]["stages"]["default"]["outcomes"]["accepted"]
            self.assertIs(True, accepted["require_evidence"])
            self.assertIs(True, accepted["evidence_must_be_written"])
            self.assertEqual(
                ["needs_revision", "rejected"],
                [
                    outcome
                    for outcome in (
                        "needs_revision",
                        "rejected",
                    )
                    if outcome in config.tasks["types"][kind]["stages"]["default"]["outcomes"]
                ],
            )
        done_route = config.tasks["types"]["recheck"]["stages"]["default"]["outcomes"]["done"]
        self.assertIs(True, done_route["require_reason"])
        self.assertIn("blocked", config.tasks["types"]["recheck"]["stages"]["default"]["outcomes"])

        main = config.characters["main"]
        self.assertEqual(
            {
                "tasks",
                "global_memory",
                "project_status",
                "sources",
            }
            | ({"route_board", "checkpoints", "expert_guidance"} if name != "danus" else set())
            | ({"conjectures"} if name == "pharos-simple" else set()),
            set(main["permissions"]["write"]),
        )
        self.assertEqual(
            ["append", "update"],
            main["permissions"]["write"]["tasks"]["actions"],
        )
        self.assertEqual(
            ["append"],
            main["permissions"]["write"]["project_status"]["actions"],
        )
        self.assertNotIn("facts", main["permissions"]["write"])
        self.assertNotIn("glossary", main["permissions"]["write"])
        worker = config.characters["worker"]
        self.assertEqual(
            {"tasks", "global_memory", "sources"}
            | ({"computations", "worker_reports"} if name != "danus" else set())
            | ({"conjectures"} if name == "pharos-simple" else set()),
            set(worker["permissions"]["write"]),
        )
        self.assertNotIn("facts", worker["permissions"]["write"])
        self.assertNotIn("glossary", worker["permissions"]["write"])
        helper = config.characters["helper"]
        self.assertEqual(
            {"records": "bound_record", "actions": ["set_status"]},
            helper["permissions"]["write"]["tasks"],
        )
        if name == "pharos-simple":
            self.assertEqual(
                {"actions": ["reply"]},
                helper["permissions"]["write"]["conjectures"],
            )
            self.assertIn("state.append", helper["tools"])
        else:
            self.assertEqual({"tasks"}, set(helper["permissions"]["write"]))
            self.assertNotIn("state.append", helper["tools"])
        self.assertNotIn("state.set_status", helper["tools"])
        self.assertNotIn("state.propose", helper["tools"])
        self.assertIn("task.reply", helper["tools"])
        verifier = config.characters["verifier"]
        self.assertEqual(
            {"tasks", "facts", "glossary", "sources"}
            | ({"expert_guidance"} if name != "danus" else set())
            | ({"conjectures"} if name == "pharos-simple" else set()),
            set(verifier["permissions"]["read"]),
        )
        self.assertEqual(
            {"tasks", "facts", "glossary", "sources"}
            | ({"conjectures"} if name == "pharos-simple" else set()),
            set(verifier["permissions"]["write"]),
        )
        self.assertEqual(
            {"records": "bound_record"},
            verifier["permissions"]["read"]["tasks"],
        )
        self.assertEqual(
            {"records": "bound_record", "actions": ["set_status"]},
            verifier["permissions"]["write"]["tasks"],
        )
        for material in ("facts", "glossary"):
            self.assertEqual(
                ["append", "set_status", "replace", "invalidate"],
                verifier["permissions"]["write"][material]["actions"],
            )
        for tool in (
            "state.append",
            "state.set_status",
            "state.replace",
            "state.invalidate",
            "task.reply",
        ):
            self.assertIn(tool, verifier["tools"])
        self.assertNotIn("state.propose", verifier["tools"])
        self.assertNotIn("workspace.read", verifier["tools"])
        if name == "pharos-simple":
            self.assertIn("task.delegate", config.characters["independent_researcher"]["tools"])
            self.assertNotIn("task.reply", config.characters["independent_researcher"]["tools"])
            for extra_role in (
                "numeric_explorer", "numeric_checker", "conjecture_refuter",
                "conjecture_prover", "subordinate_researcher",
            ):
                self.assertIn("task.reply", config.characters[extra_role]["tools"])
                self.assertNotIn("state.propose", config.characters[extra_role]["tools"])
            self.assertIn("custom.polynomial_probe", config.characters["numeric_explorer"]["tools"])
            self.assertIn("custom.polynomial_probe", config.characters["numeric_checker"]["tools"])
            self.assertIn("custom.polynomial_probe", config.characters["conjecture_refuter"]["tools"])
            self.assertIn("custom.polynomial_probe", config.characters["subordinate_researcher"]["tools"])
            self.assertNotIn("custom.polynomial_probe", config.characters["conjecture_prover"]["tools"])
            self.assertEqual(
                {"tasks": {"records": "bound_record", "actions": ["append", "set_status"]},
                 "conjectures": {"actions": ["reply"]}},
                config.characters["conjecture_prover"]["permissions"]["write"],
            )
            self.assertNotIn(
                "computations",
                config.characters["conjecture_prover"]["permissions"]["write"],
            )
            self.assertEqual(
                {"tasks": {"records": "bound_record", "actions": ["append", "set_status"]},
                 "conjectures": {"actions": ["reply"]},
                 "computations": {"actions": ["append"]}},
                config.characters["conjecture_refuter"]["permissions"]["write"],
            )
        self.assertEqual(
            {
                "danus": {
                    "main": ("main", 1, None, None),
                    "workers": ("worker", 3, None, "high"),
                    "workers_xhigh": ("worker", 4, None, "xhigh"),
                    "verification": ("verifier", None, None, None),
                    "helpers": ("helper", None, 2, None),
                },
                "pharos": {
                    "main": ("main", 1, None, "ultra"),
                    "workers": ("worker", 3, None, "xhigh"),
                    "workers_max": ("worker", 4, None, "max"),
                    "verification": ("verifier", None, None, None),
                    "helpers": ("helper", None, 2, None),
                },
                "pharos-simple": {
                    "main": ("main", 1, None, "ultra"),
                    "workers": ("worker", 3, None, "xhigh"),
                    "workers_max": ("worker", 4, None, "max"),
                    "verification": ("verifier", None, None, None),
                    "helpers": ("helper", None, 2, None),
                    "numeric_explorer": ("numeric_explorer", None, 1, None),
                    "numeric_checker": ("numeric_checker", None, 1, None),
                    "conjecture_refuter": ("conjecture_refuter", None, 1, None),
                    "conjecture_prover": ("conjecture_prover", None, 1, None),
                    "independent_researcher": ("independent_researcher", 1, None, None),
                    "subordinate_researcher": ("subordinate_researcher", None, 1, None),
                },
            }[name],
            {
                group_id: (
                    group["character"],
                    group.get("count"),
                    group.get("max_concurrent"),
                    group.get("reasoning_effort"),
                )
                for group_id, group in config.groups.items()
            },
        )

    def check_migrated_task_profile(self, name, config):
        specs = {
            "xean": {
                "completion": ("search_runs", {"status": "finished", "record_state": "active"}),
                "types": {
                    "exploration": "explorer",
                    "review_source": "source",
                    "review_correctness": "correctness",
                    "review_requirements": "requirements",
                    "blind_review": "statement",
                },
            },
            "virtual_lab": {
                "completion": (
                    "lab_status",
                    {"domain.outcome": "completed", "record_state": "active"},
                ),
                "types": {
                    "principal_investigator_turn": "principal_investigator",
                    "scientific_critic_turn": "scientific_critic",
                    "statistician_turn": "statistician",
                    "signal_scientist_turn": "signal_scientist",
                },
            },
            "storm": {
                "completion": ("campaign", {"status": "completed", "record_state": "active"}),
                "types": {
                    kind: kind
                    for kind in (
                        "related_topics", "perspectives", "interviewer", "interviewer_plain",
                        "query_writer", "expert", "outline_drafter", "outline_refiner",
                        "section_writer", "lead_writer", "polisher",
                    )
                },
            },
            "sciagents": {
                "completion": (
                    "campaign",
                    {"domain.outcome": "protocol_complete", "record_state": "active"},
                ),
                "types": {
                    kind: kind
                    for kind in (
                        "ontologist", "scientist", "expander", "critic", "modeling",
                        "experimental",
                    )
                },
            },
            "aletheia": {
                "completion": ("problems", {"record_state": "active", "status": "finished"}),
                "types": {
                    "generate": "generator",
                    "revise": "reviser",
                    "verify": "verifier",
                },
            },
        }[name]
        completion = config.project["completion"]
        self.assertNotIn("goal", completion)
        self.assertEqual(specs["completion"][0], completion["material"])
        self.assertEqual(specs["completion"][1], completion["where"])
        self.assertEqual(["coordinator"], completion["writer_roles"])
        self.assertEqual("tasks", config.tasks["material"])
        types = config.tasks["types"]
        self.assertEqual(list(specs["types"]), list(types))
        for kind, assignee in specs["types"].items():
            definition = types[kind]
            self.assertEqual(assignee, definition["assignee"], kind)
            self.assertEqual("dedicated", definition["dispatch"], kind)
            self.assertIs(False, definition["preemptible"], kind)
            self.assertEqual("P2", definition["initial_priority"], kind)
            self.assertEqual(["coordinator"], definition["create_roles"], kind)

        coordinator = config.characters["coordinator"]
        for tool in (
            "task.delegate", "task.set_priority", "task.resume", "task.cancel",
        ):
            self.assertIn(tool, coordinator["tools"])
        self.assertEqual(
            ["append", "update"],
            coordinator["permissions"]["write"]["tasks"]["actions"],
        )
        for role_id, role in config.characters.items():
            if role_id == "coordinator":
                continue
            self.assertIn("task.reply", role["tools"], role_id)
            self.assertNotIn("task.delegate", role["tools"], role_id)
            self.assertEqual(
                "bound_record",
                role["permissions"]["read"]["tasks"]["records"],
                role_id,
            )
            self.assertEqual(
                {"records": "bound_record", "actions": ["set_status"]},
                role["permissions"]["write"]["tasks"],
                role_id,
            )

        if name == "xean":
            for kind in (
                "exploration", "review_source", "review_correctness",
                "review_requirements",
            ):
                stage = types[kind]["stages"]["default"]
                self.assertNotIn("result", stage)
                outcome = stage["outcomes"]["done"]
                self.assertIs(True, outcome["require_evidence"])
                self.assertIs(True, outcome["evidence_must_be_written"])
            blind = types["blind_review"]
            self.assertEqual("statement", blind["initial_stage"])
            self.assertEqual(
                ["statement", "proof", "reconstruction"], list(blind["stages"])
            )
            self.assertEqual(
                ["statement", "proof", "reconstruction"],
                [stage["assignee"] for stage in blind["stages"].values()],
            )
            self.assertEqual(
                "proof", blind["stages"]["statement"]["outcomes"]["ready"]["next"]
            )
            self.assertEqual(
                "reconstruction", blind["stages"]["proof"]["outcomes"]["proved"]["next"]
            )
            required = {
                key for key, value in blind["stages"]["statement"]["result"].items()
                if value.get("required")
            }
            self.assertEqual({"targets", "premises"}, required)
            proof_fields = config.characters["proof"]["permissions"]["read"]["tasks"]["fields"]
            self.assertIn("domain.stage_results", proof_fields)
            self.assertNotIn("domain.input.note_text", proof_fields)
        elif name == "virtual_lab":
            for kind, definition in types.items():
                stage = definition["stages"]["default"]
                self.assertIn("turn", stage["result"])
                self.assertIs(True, stage["result"]["turn"]["required"])
                self.assertEqual(
                    "turns", stage["result"]["turn"]["reference_where"]["material"]
                )
                self.assertIs(True, stage["outcomes"]["done"]["require_evidence"])
            for role_id in specs["types"].values():
                self.assertNotIn("state.set_status", config.characters[role_id]["tools"])
                fields = config.characters[role_id]["permissions"]["read"]["tasks"]["fields"]
                self.assertNotIn("domain.input.meeting_ref", fields)
                self.assertNotIn("domain.input.context_refs", fields)
        elif name == "storm":
            for definition in types.values():
                stage = definition["stages"]["default"]
                self.assertEqual(
                    {"summary", "result_refs"}, set(stage["result"])
                )
                self.assertIs(True, stage["result"]["summary"]["required"])
                self.assertIs(False, stage["result"]["result_refs"]["required"])
                done = stage["outcomes"]["done"]
                self.assertIs(True, done["require_evidence"])
                self.assertIs(True, done["evidence_must_be_written"])
                self.assertIs(True, stage["outcomes"]["blocked"]["require_reason"])
            for role_id in specs["types"].values():
                self.assertEqual(
                    {"results", "tasks"},
                    set(config.characters[role_id]["permissions"]["write"]),
                )
                self.assertNotIn("state.set_status", config.characters[role_id]["tools"])
        elif name == "sciagents":
            for kind, definition in types.items():
                stage = definition["stages"]["default"]
                self.assertEqual({"output_ref"}, set(stage["result"]))
                self.assertIs(True, stage["result"]["output_ref"]["required"])
                self.assertIs(True, stage["outcomes"]["done"]["require_evidence"])
                fields = config.characters[kind]["permissions"]["read"]["tasks"]["fields"]
                self.assertNotIn("domain.input.input_refs", fields)
                self.assertNotIn("domain.input.path_ref", fields)
            self.assertIn("target_field", types["expander"]["input"])
            self.assertEqual(
                {"hypotheses", "tasks"},
                set(config.characters["scientist"]["permissions"]["write"]),
            )
        elif name == "aletheia":
            self.assertEqual(
                {"candidate_ref"}, set(types["generate"]["stages"]["default"]["result"])
            )
            self.assertEqual(
                {"candidate_ref"}, set(types["revise"]["stages"]["default"]["result"])
            )
            self.assertIn("previous_text", types["revise"]["input"])
            verify = types["verify"]["stages"]["default"]
            self.assertEqual({"review_ref"}, set(verify["result"]))
            self.assertEqual(
                ["correct", "minor_fixes", "critically_flawed"],
                list(verify["outcomes"]),
            )
            for outcome in verify["outcomes"].values():
                self.assertIs(True, outcome["require_reason"])
                self.assertIs(True, outcome["require_evidence"])
            for role_id in ("generator", "reviser"):
                self.assertEqual(
                    {"candidates", "tasks"},
                    set(config.characters[role_id]["permissions"]["write"]),
                )
            self.assertEqual(
                {"candidates", "reviews", "tasks"},
                set(config.characters["verifier"]["permissions"]["write"]),
            )

    async def test_aletheia_initializes_without_a_runtime_extension(self):
        await self.check_template("aletheia")

    async def test_danus_initializes_without_a_runtime_extension(self):
        await self.check_template("danus")

    async def test_xean_initializes_without_a_runtime_extension(self):
        await self.check_template("xean")

    async def test_pharos_initializes_without_a_runtime_extension(self):
        await self.check_template("pharos")

    async def test_pharos_simple_initializes_without_a_runtime_extension(self):
        await self.check_template("pharos-simple")

    async def test_virtual_lab_initializes_without_a_runtime_extension(
        self,
    ):
        await self.check_template("virtual_lab")

    async def test_storm_initializes_without_a_runtime_extension(self):
        await self.check_template("storm")

    async def test_sciagents_initializes_without_a_runtime_extension(
        self,
    ):
        await self.check_template("sciagents")


if __name__ == "__main__":
    unittest.main()
