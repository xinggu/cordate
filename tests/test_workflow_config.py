"""Workflow compilation: authored tickets, handoff cards and watchers become native configuration."""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

import yaml

from cordate.config import load_project
from cordate.config.workflow import task_definition, task_material, watcher_rules
from cordate.errors import ResearchError
from cordate.util import digest

READ_FIELDS = [
    "id",
    "record_state",
    "status",
    "status_note",
    "domain.kind",
    "domain.subject",
    "domain.subject_revision",
    "domain.summary",
    "domain.parent",
    "domain.dispatch_mode",
    "domain.max_claims",
]

AGENTS = {
    "name": "工单与交接卡",
    "executors": {"api": {"kind": "custom_api"}},
    "deployment": {
        "node_id": "node-a",
        "defaults": {"model": "test-model"},
        "instance_groups": {
            "editing": {"character": "simplifier", "count": 1},
            "reviewing": {"character": "reviewer", "count": 1},
        },
    },
    "triggers": {
        "edit_section": {
            "material": "manuscript",
            "where": {"status": "draft"},
            "roles": {"simplifier": 1},
        }
    },
    "workflow": {
        "tasks": {
            "simplify_manuscript": {
                "assignee": "simplifier",
                "subject": "manuscript",
                "outcomes": ["submitted"],
                "on_result": {"submitted": "review_manuscript"},
            },
            "review_manuscript": {
                "assignee": "reviewer",
                "subject": "manuscript",
                "outcomes": ["accepted", "revise", "author_input"],
                "on_result": {
                    "accepted": "finish",
                    "revise": "simplify_manuscript",
                    "author_input": "wait",
                },
            },
        },
        "watchers": {
            "new_manuscript": {
                "material": "manuscript",
                "where": {"status": "draft"},
                "open": "simplify_manuscript",
            }
        },
    },
}

MANUSCRIPT = {
    "name": "稿件",
    "kind": "list",
    "initial_status": "draft",
    "status_values": ["draft", "submitted"],
    "domain_fields": {
        "text": {"type": "string", "required": True, "description": "稿件全文。"},
        "stage": {
            "type": "string",
            "enum": ["review", "author_input"],
            "description": "编辑阶段。",
        },
    },
}

NOTES = {
    "name": "笔记",
    "kind": "list",
    "domain_fields": {"body": {"type": "string", "description": "笔记正文。"}},
}

SCRATCH = {
    "name": "私有草稿",
    "kind": "list",
    "scope": "node_private",
    "domain_fields": {"body": {"type": "string", "description": "草稿正文。"}},
}

SIMPLIFIER = {
    "name": "简化员",
    "permissions": {
        "read": {"manuscript": {}},
        "write": {"manuscript": {"actions": ["update"]}},
    },
}

REVIEWER = {
    "name": "独立审核员",
    "permissions": {
        "read": {
            "manuscript": {
                "records": "bound_record",
                "fields": ["id", "status", "domain.text"],
            }
        },
        "write": {"manuscript": {"actions": ["set_status"]}},
    },
}

SIMPLIFY_FLOW = {
    "name": "逐节改写",
    "steps": [
        {
            "id": "simplify_proof",
            "prompt": "prompts/simplifier.md",
            "permissions": {
                "read": {
                    "manuscript": {"records": "subject"},
                    "tasks": {"records": "bound_record"},
                },
                "write": {},
            },
        },
        {
            "id": "rewrite_section",
            "prompt": "prompts/simplifier.md",
            "session": {"action": "resume", "step": "simplify_proof"},
            "permissions": {
                "read": {
                    "manuscript": {"records": "subject"},
                    "tasks": {"records": "bound_record"},
                },
                "write": {
                    "manuscript": {"records": "subject", "actions": ["update"]},
                    "tasks": {
                        "records": "bound_record",
                        "actions": ["set_status"],
                        "statuses": ["submitted"],
                    },
                },
            },
        },
    ],
}


def write_yaml(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def authored():
    return copy.deepcopy(
        {
            "agents": AGENTS,
            "manuscript": MANUSCRIPT,
            "notes": NOTES,
            "scratch": SCRATCH,
            "simplifier": SIMPLIFIER,
            "reviewer": REVIEWER,
        }
    )


class WorkflowConfigTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "project"
        self.docs = authored()
        self.save()

    def save(self):
        write_yaml(self.root / "project.yaml", {"id": "workflow-project"})
        write_yaml(self.root / "agents.yaml", self.docs["agents"])
        write_yaml(self.root / "states" / "manuscript.yaml", self.docs["manuscript"])
        write_yaml(self.root / "states" / "notes.yaml", self.docs["notes"])
        write_yaml(self.root / "states" / "scratch.yaml", self.docs["scratch"])
        write_yaml(self.root / "characters" / "simplifier.yaml", self.docs["simplifier"])
        write_yaml(self.root / "characters" / "reviewer.yaml", self.docs["reviewer"])
        for role in ("simplifier", "reviewer"):
            prompt = self.root / "prompts" / (role + ".md")
            prompt.parent.mkdir(parents=True, exist_ok=True)
            prompt.write_text("Role instructions.", encoding="utf-8")

    def error(self, code, fn):
        with self.assertRaises(ResearchError) as caught:
            fn()
        self.assertEqual(code, caught.exception.code, caught.exception.to_dict())
        return caught.exception

    def rejects(self, mutate, path):
        """Apply one authored change, expect a workflow error, then restore."""
        mutate(self.docs)
        self.save()
        error = self.error("config_invalid", lambda: load_project(self.root))
        self.assertTrue(
            str((error.details or {}).get("path", "")).startswith(path),
            error.to_dict(),
        )
        self.docs = authored()
        self.save()

    def test_workflow_compiles_material_triggers_grants_and_completion(self):
        config = load_project(self.root)
        material = config.states["tasks"]
        self.assertEqual("list", material["kind"])
        self.assertEqual("shared", material["scope"])
        self.assertEqual("pending", material["initial_status"])
        self.assertEqual(
            ["pending", "cancelled", "submitted", "accepted", "revise", "author_input"],
            list(material["status_values"]),
        )
        fields = material["domain_fields"]
        self.assertEqual(
            [
                "kind",
                "subject",
                "subject_revision",
                "summary",
                "parent",
                "dispatch_mode",
                "max_claims",
            ],
            list(fields),
        )
        self.assertEqual(
            {"type": "string", "required": True, "enum": ["simplify_manuscript", "review_manuscript"]},
            {k: v for k, v in fields["kind"].items() if k != "description"},
        )
        self.assertTrue(fields["kind"]["description"].strip())
        self.assertEqual(
            {"type": "record_ref", "required": False},
            {k: v for k, v in fields["subject"].items() if k != "description"},
        )
        self.assertEqual(
            {"type": "integer", "required": False},
            {k: v for k, v in fields["subject_revision"].items() if k != "description"},
        )
        self.assertEqual(
            {"type": "string", "required": False},
            {k: v for k, v in fields["summary"].items() if k != "description"},
        )
        self.assertEqual(
            {"type": "record_ref", "required": False},
            {k: v for k, v in fields["parent"].items() if k != "description"},
        )
        self.assertEqual(
            {
                "type": "string",
                "required": False,
                "enum": ["active_trigger", "passive_claim"],
            },
            {k: v for k, v in fields["dispatch_mode"].items() if k != "description"},
        )
        self.assertEqual(
            {"type": "integer", "required": False, "minimum": 0},
            {k: v for k, v in fields["max_claims"].items() if k != "description"},
        )
        self.assertTrue(all(field["description"].strip() for field in fields.values()))

        self.assertEqual(
            {
                "material": "tasks",
                "where": {"domain.kind": "simplify_manuscript", "status": "pending"},
                "roles": {"simplifier": 1},
                "result": ["submitted"],
            },
            config.triggers["simplify_manuscript"],
        )
        self.assertEqual(
            {
                "material": "tasks",
                "where": {"domain.kind": "review_manuscript", "status": "pending"},
                "roles": {"reviewer": 1},
                "result": ["accepted", "revise", "author_input"],
            },
            config.triggers["review_manuscript"],
        )
        # The authored trigger keeps its own identity and shape.
        self.assertEqual(
            {
                "material": "manuscript",
                "where": {"status": "draft"},
                "roles": {"simplifier": 1},
            },
            config.triggers["edit_section"],
        )

        simplifier = config.characters["simplifier"]["permissions"]
        reviewer = config.characters["reviewer"]["permissions"]
        self.assertEqual(
            {"records": "bound_record", "fields": READ_FIELDS},
            simplifier["read"]["tasks"],
        )
        self.assertEqual(
            {
                "records": "bound_record",
                "actions": ["set_status"],
                "statuses": ["submitted"],
            },
            simplifier["write"]["tasks"],
        )
        self.assertEqual(
            {"records": "bound_record", "fields": READ_FIELDS},
            reviewer["read"]["tasks"],
        )
        self.assertEqual(
            {
                "records": "bound_record",
                "actions": ["set_status"],
                "statuses": ["accepted", "author_input", "revise"],
            },
            reviewer["write"]["tasks"],
        )
        # Authored grants on other materials are untouched.
        self.assertEqual({}, simplifier["read"]["manuscript"])
        self.assertEqual({"actions": ["update"]}, simplifier["write"]["manuscript"])
        self.assertEqual(
            {"records": "bound_record", "fields": ["id", "status", "domain.text"]},
            reviewer["read"]["manuscript"],
        )
        self.assertEqual({"actions": ["set_status"]}, reviewer["write"]["manuscript"])

        self.assertEqual(
            {
                "material": "tasks",
                "where": {"domain.kind": "review_manuscript", "status": "accepted"},
                "writer_roles": ["reviewer"],
            },
            config.project["completion"],
        )

        expected = {
            "material": "tasks",
            "tasks": {
                "simplify_manuscript": {
                    "assignee": "simplifier",
                    "subject": "manuscript",
                    "outcomes": ["submitted"],
                    "on_result": {"submitted": "review_manuscript"},
                    "claim": "active",
                    "max_claims": None,
                },
                "review_manuscript": {
                    "assignee": "reviewer",
                    "subject": "manuscript",
                    "outcomes": ["accepted", "revise", "author_input"],
                    "on_result": {
                        "accepted": "finish",
                        "revise": "simplify_manuscript",
                        "author_input": "wait",
                    },
                    "claim": "active",
                    "max_claims": None,
                },
            },
            "watchers": {
                "new_manuscript": {
                    "material": "manuscript",
                    "where": {"status": "draft"},
                    "open": "simplify_manuscript",
                }
            },
        }
        self.assertEqual(expected, config.raw["workflow"])
        self.assertEqual(expected, config.workflow)
        self.assertEqual("tasks", task_material(config.workflow))
        self.assertEqual(
            "simplifier", task_definition(config.workflow, "simplify_manuscript")["assignee"]
        )
        self.assertIsNone(task_definition(config.workflow, "unknown_ticket"))
        self.assertEqual(
            [
                (
                    "new_manuscript",
                    {
                        "material": "manuscript",
                        "where": {"status": "draft"},
                        "open": "simplify_manuscript",
                    },
                )
            ],
            [(name, dict(rule)) for name, rule in watcher_rules(config.workflow)],
        )
        self.assertIsNone(task_material(None))
        self.assertIsNone(task_definition(None, "simplify_manuscript"))
        self.assertEqual((), watcher_rules(None))

        for group in ("editing", "reviewing"):
            resolved = config.resolve(group)
            self.assertIn("tasks", resolved["permissions_layers"][0]["read"])
            self.assertIn("tasks", resolved["permissions_layers"][0]["write"])

    def test_authored_source_and_version_stay_free_of_generated_content(self):
        config = load_project(self.root)
        authored_agents = config.source_document("agents.yaml")
        self.assertEqual(self.docs["agents"]["workflow"], authored_agents["workflow"])
        self.assertEqual(self.docs["agents"]["triggers"], authored_agents["triggers"])
        self.assertNotIn("completion", authored_agents.get("project", {}))
        self.assertNotIn("tasks", config.source_document("states/manuscript.yaml"))
        self.assertNotIn("states/tasks.yaml", config._files)
        self.assertEqual(
            digest({name: digest(content) for name, content in sorted(config._files.items())}),
            config.version,
        )
        again = load_project(self.root)
        self.assertEqual(config.version, again.version)
        self.assertEqual(config.common_version, again.common_version)
        self.assertEqual(config.workflow, again.workflow)

    def test_compiled_completion_accepts_a_reviewed_accepted_ticket(self):
        from cordate.state.goal_completion import result_writer_matches
        from cordate.state.permissions import matches

        config = load_project(self.root)
        completion = dict(config.project["completion"])
        self.assertEqual("tasks", completion["material"])
        self.assertEqual(["reviewer"], completion["writer_roles"])
        self.assertEqual(
            {"domain.kind": "review_manuscript", "status": "accepted"},
            dict(completion["where"]),
        )
        ticket = {
            "id": "task_1",
            "record_type": "item",
            "record_state": "active",
            "status": "accepted",
            "domain": {"kind": "review_manuscript"},
            "_status_writer": {"role_id": "reviewer"},
        }
        self.assertTrue(matches(ticket, completion["where"]))
        self.assertTrue(
            result_writer_matches(ticket, completion, completion["writer_roles"])
        )
        self.assertFalse(
            result_writer_matches(
                {**ticket, "_status_writer": {"role_id": "simplifier"}},
                completion,
                completion["writer_roles"],
            )
        )
        self.assertFalse(matches({**ticket, "status": "revise"}, completion["where"]))
        self.assertFalse(
            matches({**ticket, "domain": {"kind": "simplify_manuscript"}}, completion["where"])
        )

    def test_passive_claim_pool_is_visible_and_keeps_its_claim_limit(self):
        self.docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
            claim="passive", max_claims=2
        )
        self.save()
        config = load_project(self.root)
        definition = task_definition(config.workflow, "simplify_manuscript")
        self.assertEqual("passive", definition["claim"])
        self.assertEqual(2, definition["max_claims"])
        self.assertIsNone(task_definition(config.workflow, "review_manuscript")["max_claims"])
        self.assertEqual(
            {"records": "all", "fields": READ_FIELDS},
            config.characters["simplifier"]["permissions"]["read"]["tasks"],
        )
        self.assertEqual(
            "bound_record",
            config.characters["reviewer"]["permissions"]["read"]["tasks"]["records"],
        )

    def test_step_layers_may_narrow_the_compiled_ticket_grants(self):
        write_yaml(self.root / "flows" / "simplify_section.yaml", SIMPLIFY_FLOW)
        self.docs["simplifier"]["execution"] = {"mode": "flow", "flow": "simplify_section"}
        self.save()
        config = load_project(self.root)
        read_only = config.resolve("editing", "simplify_proof")["permissions_layers"]
        self.assertEqual(2, len(read_only))
        self.assertIn("tasks", read_only[0]["read"])
        self.assertEqual({}, read_only[-1]["write"])
        self.assertEqual(
            {"records": "bound_record"}, read_only[-1]["read"]["tasks"]
        )
        concluding = config.resolve("editing", "rewrite_section")["permissions_layers"]
        self.assertEqual(
            ["set_status"], concluding[-1]["write"]["tasks"]["actions"]
        )
        self.assertEqual(["submitted"], concluding[-1]["write"]["tasks"]["statuses"])

        # A step layer may only narrow what the compiled role grant already allows.
        escalation = copy.deepcopy(SIMPLIFY_FLOW)
        escalation["steps"][1]["permissions"]["write"]["tasks"] = {
            "records": "bound_record",
            "actions": ["append"],
        }
        write_yaml(self.root / "flows" / "simplify_section.yaml", escalation)
        error = self.error("permission_escalation", lambda: load_project(self.root))
        self.assertTrue(
            str((error.details or {}).get("path", "")).endswith("step.permissions"),
            error.to_dict(),
        )

    def test_projects_without_workflow_keep_their_native_configuration(self):
        del self.docs["agents"]["workflow"]
        self.save()
        config = load_project(self.root)
        self.assertIsNone(config.workflow)
        self.assertNotIn("tasks", config.states)
        self.assertEqual(self.docs["agents"]["triggers"], config.triggers)
        self.assertNotIn("completion", config.project)
        self.assertNotIn("tasks", config.characters["simplifier"]["permissions"]["read"])
        self.assertNotIn("tasks", config.characters["reviewer"]["permissions"]["write"])
        self.assertEqual({}, config.characters["simplifier"]["permissions"]["read"]["manuscript"])
        self.assertEqual(
            self.docs["agents"], config.source_document("agents.yaml")
        )
        self.assertIsNone(task_material(config.workflow))

    def test_native_completion_and_triggers_survive_a_workflow_without_finish(self):
        self.docs["agents"]["project"] = {
            "completion": {
                "material": "manuscript",
                "where": {"status": "submitted"},
                "writer_roles": ["reviewer"],
            }
        }
        del self.docs["agents"]["workflow"]["tasks"]["review_manuscript"]["on_result"]["accepted"]
        self.save()
        config = load_project(self.root)
        self.assertEqual(
            {
                "material": "manuscript",
                "where": {"status": "submitted"},
                "writer_roles": ["reviewer"],
            },
            config.project["completion"],
        )
        self.assertIn("simplify_manuscript", config.triggers)
        self.assertIn("edit_section", config.triggers)
        self.assertEqual(
            self.docs["agents"]["project"], config.source_document("agents.yaml")["project"]
        )

    def test_workflow_null_is_treated_as_absent(self):
        self.docs["agents"]["workflow"] = None
        self.save()
        config = load_project(self.root)
        self.assertIsNone(config.workflow)
        self.assertNotIn("tasks", config.states)

    def test_unknown_assignee_is_rejected(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                assignee="ghost"
            ),
            "workflow.tasks.simplify_manuscript.assignee",
        )

    def test_unknown_subject_is_rejected(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                subject="ghost_material"
            ),
            "workflow.tasks.simplify_manuscript.subject",
        )

    def test_non_shared_subject_is_rejected(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                subject="scratch"
            ),
            "workflow.tasks.simplify_manuscript.subject",
        )

    def test_reserved_and_malformed_outcomes_are_rejected(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                outcomes=["pending"]
            ),
            "workflow.tasks.simplify_manuscript.outcomes",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                outcomes=["cancelled"]
            ),
            "workflow.tasks.simplify_manuscript.outcomes",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                outcomes=[]
            ),
            "workflow.tasks.simplify_manuscript.outcomes",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                outcomes=["submitted", "submitted"]
            ),
            "workflow.tasks.simplify_manuscript.outcomes",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                outcomes=[""]
            ),
            "workflow.tasks.simplify_manuscript.outcomes",
        )

    def test_unknown_on_result_target_is_rejected(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"][
                "on_result"
            ].update(submitted="ghost_ticket"),
            "workflow.tasks.simplify_manuscript.on_result.submitted",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"][
                "on_result"
            ].update(ghost="wait"),
            "workflow.tasks.simplify_manuscript.on_result.ghost",
        )

    def test_at_most_one_finish_conclusion(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"][
                "on_result"
            ].update(submitted="finish"),
            "workflow.tasks.",
        )

    def test_finish_conflicts_with_an_authored_project_completion(self):
        self.rejects(
            lambda docs: docs["agents"].update(
                project={
                    "completion": {
                        "material": "manuscript",
                        "where": {"status": "submitted"},
                        "writer_roles": ["reviewer"],
                    }
                }
            ),
            "workflow.tasks.review_manuscript.on_result.accepted",
        )

    def test_ticket_type_may_not_reuse_a_trigger_name(self):
        self.rejects(
            lambda docs: docs["agents"]["triggers"].update(
                simplify_manuscript={
                    "material": "manuscript",
                    "where": {"status": "draft"},
                    "roles": {"simplifier": 1},
                }
            ),
            "workflow.tasks.simplify_manuscript",
        )

    def test_ticket_material_may_not_reuse_an_existing_material(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"].update(material="manuscript"),
            "workflow.material",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"].update(material="not a name"),
            "workflow.material",
        )

    def test_watcher_open_must_be_a_declared_ticket_type(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"]["new_manuscript"].update(
                open="ghost_ticket"
            ),
            "workflow.watchers.new_manuscript.open",
        )

    def test_watcher_open_must_match_the_declared_subject(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"]["new_manuscript"].update(
                material="notes", where={}
            ),
            "workflow.watchers.new_manuscript.open",
        )
        # A ticket type without a declared subject accepts the watched record.
        self.docs["agents"]["workflow"]["tasks"]["triage_note"] = {"assignee": "reviewer"}
        self.docs["agents"]["workflow"]["watchers"]["new_manuscript"].update(
            material="notes", where={}, open="triage_note"
        )
        self.save()
        config = load_project(self.root)
        self.assertEqual(
            {"material": "notes", "where": {}, "open": "triage_note"},
            config.workflow["watchers"]["new_manuscript"],
        )
        self.assertIsNone(task_definition(config.workflow, "triage_note")["subject"])

    def test_watcher_material_must_be_a_shared_material(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"]["new_manuscript"].update(
                material="scratch", open="triage_note"
            ),
            "workflow.watchers.new_manuscript.material",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"]["new_manuscript"].update(
                material="ghost_material"
            ),
            "workflow.watchers.new_manuscript.material",
        )

    def test_watcher_conditions_must_be_equality_on_declared_fields(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"]["new_manuscript"].update(
                where={"status": {"eq": "draft"}}
            ),
            "workflow.watchers.new_manuscript.where.status",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"]["new_manuscript"].update(
                where={"domain.ghost": "draft"}
            ),
            "workflow.watchers.new_manuscript.where.domain.ghost",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"]["new_manuscript"].update(
                where={"ghost_field": "draft"}
            ),
            "workflow.watchers.new_manuscript.where.ghost_field",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"]["new_manuscript"].update(
                where={"status": "ghost_status"}
            ),
            "workflow.watchers.new_manuscript.where.status",
        )
        # An omitted condition means "any valid record".
        del self.docs["agents"]["workflow"]["watchers"]["new_manuscript"]["where"]
        self.save()
        config = load_project(self.root)
        self.assertEqual({}, dict(config.workflow["watchers"]["new_manuscript"]["where"]))

    def test_claim_and_max_claims_are_validated(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                max_claims=2
            ),
            "workflow.tasks.simplify_manuscript.max_claims",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                claim="eager"
            ),
            "workflow.tasks.simplify_manuscript.claim",
        )
        for invalid in (-1, True, "2", 1.5, None):
            self.rejects(
                lambda docs, value=invalid: docs["agents"]["workflow"]["tasks"][
                    "simplify_manuscript"
                ].update(claim="passive", max_claims=value),
                "workflow.tasks.simplify_manuscript.max_claims",
            )

    def test_workflow_shape_is_validated(self):
        self.rejects(
            lambda docs: docs["agents"]["workflow"].update(ghost=1),
            "workflow",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"].update(tasks={}),
            "workflow.tasks",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"].pop("tasks"),
            "workflow.tasks",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].update(
                ghost=1
            ),
            "workflow.tasks.simplify_manuscript",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"]["simplify_manuscript"].pop(
                "assignee"
            ),
            "workflow.tasks.simplify_manuscript",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"]["new_manuscript"].update(
                ghost=1
            ),
            "workflow.watchers.new_manuscript",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"]["new_manuscript"].pop("open"),
            "workflow.watchers.new_manuscript",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["tasks"].update({"not a name": {"assignee": "simplifier"}}),
            "workflow.tasks.not a name",
        )
        self.rejects(
            lambda docs: docs["agents"]["workflow"]["watchers"].update(
                {"not a name": {"material": "manuscript", "open": "simplify_manuscript"}}
            ),
            "workflow.watchers.not a name",
        )

    def test_studio_round_trip_does_not_write_compiled_ticket_grants_into_roles(self):
        from cordate.config import agent_profiles

        view = agent_profiles.source_view("paper-handoffs")
        self.assertEqual(["manuscript"], sorted(view["permissions"]["simplifier"]))
        files = agent_profiles.draft_files(
            {
                "base": "paper-handoffs",
                "base_version": view["version"],
                "documents": {},
                "permissions": view["permissions"],
            },
            None,
        )
        self.assertIn(b"workflow:", files["agents.yaml"])
        self.assertNotIn(b"tasks:", files["characters/simplifier.yaml"])

    def test_routing_and_watchers_belong_to_the_shared_policy_fingerprint(self):
        baseline = load_project(self.root)
        self.docs["agents"]["workflow"]["tasks"]["review_manuscript"]["on_result"][
            "revise"
        ] = "wait"
        self.save()
        rerouted = load_project(self.root)
        self.assertNotEqual(baseline.common_version, rerouted.common_version)

        self.docs = authored()
        self.docs["agents"]["workflow"]["watchers"]["new_manuscript"]["where"] = {
            "status": "submitted"
        }
        self.save()
        rewired_watch = load_project(self.root)
        self.assertNotEqual(baseline.common_version, rewired_watch.common_version)


if __name__ == "__main__":
    unittest.main()
