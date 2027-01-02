"""Configuration compilation for the task-centric ``tasks`` layer."""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

import yaml

from cordate.config import load_project
from cordate.errors import ResearchError


def write_yaml(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(value, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


NOTES = {
    "name": "笔记",
    "kind": "list",
    "domain_fields": {"body": {"type": "string", "description": "正文。"}},
}

WORKER = {"name": "执行者", "permissions": {}}
COORD = {"name": "协调者", "permissions": {}}
SENIOR = {"name": "资深执行者", "permissions": {}}


def authored():
    return {
        "project": {"id": "tasks-project", "name": "任务系统"},
        "agents": {
            "name": "任务系统",
            "deployment": {
                "node_id": "node-a",
                "instance_groups": {
                    "workers": {"character": "worker", "count": 1},
                    "coordinators": {"character": "coord", "count": 1},
                    "seniors": {"character": "senior", "count": 1},
                },
            },
            "tasks": {
                "material": "task_items",
                "types": {
                    "review": {
                        "title": "审稿",
                        "description": "独立审核稿件。",
                        "guide": "核对定义与证明。",
                        "assignee": "worker",
                        "dispatch": "claimed",
                        "preemptible": False,
                        "initial_priority": "P1",
                        "create_roles": ["coord"],
                        "input": {
                            "manuscript": {
                                "type": "record_ref",
                                "required": True,
                                "description": "待审稿件。",
                                "pin": True,
                            },
                            "focus": {
                                "type": "string",
                                "description": "审核重点。",
                            },
                        },
                        "result": {
                            "finding": {
                                "type": "string",
                                "required": True,
                                "description": "审核发现。",
                            },
                            "score": {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": 100,
                                "description": "评分。",
                            },
                        },
                        "outcomes": {
                            "accepted": {"complete": "accepted"},
                            "revise": {
                                "next": "default",
                                "priority": "P0",
                                "require_reason": True,
                                "require_evidence": True,
                            },
                            "blocked": {"wait": "等待作者"},
                            "escalate": {
                                "transfer": {
                                    "role": "senior",
                                    "dispatch": "assigned",
                                    "stage": "default",
                                },
                                "priority": "P0",
                            },
                        },
                    },
                    "simple": {
                        "assignee": "worker",
                    },
                    "pipeline": {
                        "assignee": "worker",
                        "dispatch": "assigned",
                        "preemptible": True,
                        "initial_priority": "P3",
                        "create_roles": ["coord", "worker"],
                        "stages": {
                            "intake": {
                                "title": "受理",
                                "result": {
                                    "note": {
                                        "type": "string",
                                        "required": True,
                                        "description": "受理说明。",
                                    }
                                },
                                "outcomes": {
                                    "approved": {"next": "execute"},
                                    "rejected": {"complete": "rejected"},
                                },
                            },
                            "execute": {
                                "assignee": "senior",
                                "dispatch": "claimed",
                                "priority": "P1",
                                "outcomes": {
                                    "done": {
                                        "next": "intake",
                                        "evidence_must_be_written": True,
                                    },
                                    "finish": {"complete": "finished"},
                                    "return": {
                                        "transfer": {
                                            "role": "worker",
                                            "dispatch": "assigned",
                                            "stage": "intake",
                                        }
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
        "notes": NOTES,
        "worker": WORKER,
        "coord": COORD,
        "senior": SENIOR,
    }


class TasksConfigTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "project"
        self.docs = authored()
        self.save()

    def save(self):
        write_yaml(self.root / "project.yaml", self.docs["project"])
        write_yaml(self.root / "agents.yaml", self.docs["agents"])
        write_yaml(self.root / "states" / "notes.yaml", self.docs["notes"])
        for role in ("worker", "coord", "senior"):
            write_yaml(
                self.root / "characters" / (role + ".yaml"), self.docs[role]
            )
            prompt = self.root / "prompts" / (role + ".md")
            prompt.parent.mkdir(parents=True, exist_ok=True)
            prompt.write_text("Role instructions.", encoding="utf-8")

    def rejects(self, mutate, path, code="config_invalid"):
        self.docs = authored()
        mutate(self.docs)
        self.save()
        with self.assertRaises(ResearchError) as caught:
            load_project(self.root)
        self.assertEqual(code, caught.exception.code, caught.exception.to_dict())
        self.assertTrue(
            str((caught.exception.details or {}).get("path", "")).startswith(path),
            caught.exception.to_dict(),
        )
        self.docs = authored()
        self.save()

    def test_compiles_material_interfaces_and_normalized_metadata(self):
        config = load_project(self.root)
        material = config.states["task_items"]
        self.assertEqual("list", material["kind"])
        self.assertEqual("shared", material["scope"])
        self.assertEqual("pending", material["initial_status"])
        self.assertEqual(
            [
                "pending",
                "claimed",
                "active",
                "waiting",
                "suspended",
                "completed",
                "failed",
                "cancelled",
            ],
            list(material["status_values"]),
        )
        fields = material["domain_fields"]
        self.assertEqual(
            [
                "kind",
                "stage",
                "stage_attempt",
                "priority",
                "priority_history",
                "stage_results",
                "outcome",
                "waiting_reason",
                "assignee",
                "dispatch",
                "preemptible",
                "target",
                "input",
                "pins",
            ],
            list(fields),
        )
        self.assertEqual(
            ["review", "simple", "pipeline"], fields["kind"]["enum"]
        )
        self.assertIn("senior", fields["assignee"]["enum"])
        self.assertEqual(
            ["dedicated", "assigned", "claimed"], fields["dispatch"]["enum"]
        )
        self.assertEqual(["P0", "P1", "P2", "P3"], fields["priority"]["enum"])
        self.assertTrue(all(definition["description"] for definition in fields.values()))

        tasks = config.raw["tasks"]
        self.assertEqual(config.tasks, tasks)
        self.assertEqual("task_items", tasks["material"])
        self.assertEqual(["review", "simple", "pipeline"], list(tasks["types"]))
        review = tasks["types"]["review"]
        self.assertEqual("default", review["initial_stage"])
        self.assertEqual(["default"], list(review["stages"]))
        stage = review["stages"]["default"]
        self.assertEqual("worker", stage["assignee"])
        self.assertEqual("claimed", stage["dispatch"])
        self.assertIs(False, stage["preemptible"])
        self.assertEqual("P1", review["initial_priority"])
        self.assertEqual(["coord"], review["create_roles"])
        self.assertTrue(stage["result"]["finding"]["required"])
        self.assertEqual(
            {
                "complete": "accepted",
            },
            stage["outcomes"]["accepted"],
        )
        self.assertEqual(
            {
                "next": "default",
                "priority": "P0",
                "require_reason": True,
                "require_evidence": True,
            },
            stage["outcomes"]["revise"],
        )
        self.assertEqual({"wait": "等待作者"}, stage["outcomes"]["blocked"])
        self.assertEqual(
            {
                "transfer": {
                    "role": "senior",
                    "dispatch": "assigned",
                    "stage": "default",
                },
                "priority": "P0",
            },
            stage["outcomes"]["escalate"],
        )
        simple = tasks["types"]["simple"]
        self.assertEqual("default", simple["initial_stage"])
        self.assertEqual(
            {"done": {"complete": "done"}},
            simple["stages"]["default"]["outcomes"],
        )
        self.assertEqual("worker", simple["stages"]["default"]["assignee"])
        self.assertEqual("dedicated", simple["stages"]["default"]["dispatch"])
        self.assertIs(True, simple["stages"]["default"]["preemptible"])

        pipeline = tasks["types"]["pipeline"]
        self.assertEqual(["intake", "execute"], list(pipeline["stages"]))
        self.assertEqual("intake", pipeline["initial_stage"])
        self.assertEqual(
            {"assignee": "senior", "dispatch": "claimed", "preemptible": True},
            {
                "assignee": pipeline["stages"]["execute"]["assignee"],
                "dispatch": pipeline["stages"]["execute"]["dispatch"],
                "preemptible": pipeline["stages"]["execute"]["preemptible"],
            },
        )
        self.assertEqual("P1", pipeline["stages"]["execute"]["priority"])
        self.assertEqual(["coord", "worker"], pipeline["create_roles"])
        self.assertEqual(
            "task_items", config.tasks["material"]
        )
        # No triggers, watchers or completion rules are synthesized.
        self.assertNotIn("review", config.triggers)
        self.assertNotIn("pipeline", config.triggers)
        self.assertNotIn("completion", config.project)
        # Source documents keep the authored form.
        authored_agents = config.source_document("agents.yaml")
        self.assertEqual(self.docs["agents"]["tasks"], authored_agents["tasks"])

    def test_auto_grants_and_explicit_permissions_are_not_overwritten(self):
        config = load_project(self.root)
        worker = config.characters["worker"]["permissions"]
        # worker is both an assignee and (via pipeline.create_roles) a creator.
        self.assertEqual(
            {"records": "own_or_bound"}, worker["read"]["task_items"]
        )
        self.assertEqual(
            {
                "records": "own_or_bound",
                "actions": ["append", "set_status"],
            },
            worker["write"]["task_items"],
        )
        coord = config.characters["coord"]["permissions"]
        self.assertEqual(
            {"records": "own_or_bound"}, coord["read"]["task_items"]
        )
        self.assertEqual(
            {"records": "own_or_bound", "actions": ["append"]},
            coord["write"]["task_items"],
        )
        senior = config.characters["senior"]["permissions"]
        self.assertEqual(
            {"records": "bound_record"}, senior["read"]["task_items"]
        )
        self.assertEqual(
            {"records": "bound_record", "actions": ["set_status"]},
            senior["write"]["task_items"],
        )
        # A role that is both creator and assignee merges both grants.
        self.docs = authored()
        self.docs["agents"]["tasks"]["types"]["pipeline"]["create_roles"] = [
            "coord",
            "senior",
        ]
        self.save()
        config = load_project(self.root)
        senior = config.characters["senior"]["permissions"]
        self.assertEqual(
            {"records": "own_or_bound"}, senior["read"]["task_items"]
        )
        self.assertEqual(
            {
                "records": "own_or_bound",
                "actions": ["append", "set_status"],
            },
            senior["write"]["task_items"],
        )

    def test_explicit_tasks_permissions_are_preserved(self):
        self.docs["coord"]["permissions"] = {
            "read": {
                "task_items": {"records": "own_or_bound", "fields": ["id", "domain.kind"]}
            },
            "write": {
                "task_items": {
                    "records": "own_or_bound",
                    "actions": ["append", "update"],
                }
            },
        }
        self.save()
        config = load_project(self.root)
        coord = config.characters["coord"]["permissions"]
        self.assertEqual(
            {"records": "own_or_bound", "fields": ["id", "domain.kind"]},
            coord["read"]["task_items"],
        )
        self.assertEqual(
            {"records": "own_or_bound", "actions": ["append", "update"]},
            coord["write"]["task_items"],
        )

    def test_same_material_as_workflow_is_rejected(self):
        self.docs = authored()
        self.docs["agents"]["workflow"] = {
            "material": "task_items",
            "tasks": {"legacy": {"assignee": "worker"}},
        }
        self.save()
        with self.assertRaises(ResearchError) as caught:
            load_project(self.root)
        self.assertEqual("config_invalid", caught.exception.code)
        self.assertEqual(
            "tasks.material", caught.exception.details["path"]
        )

    def test_distinct_materials_coexist_and_share_policy_fingerprint(self):
        self.docs = authored()
        self.docs["agents"]["workflow"] = {
            "material": "legacy_tickets",
            "tasks": {"legacy": {"assignee": "worker"}},
        }
        self.save()
        baseline = load_project(self.root)
        self.assertIsNotNone(baseline.workflow)
        self.assertIsNotNone(baseline.tasks)
        self.docs["agents"]["tasks"]["types"]["review"]["initial_priority"] = "P0"
        self.save()
        changed = load_project(self.root)
        self.assertNotEqual(baseline.common_version, changed.common_version)

    def test_rejects_invalid_task_shapes_and_routes(self):
        self.rejects(
            lambda docs: docs["agents"]["tasks"].update(watchers={}),
            "tasks",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"].pop("types"),
            "tasks.types",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"].update(
                parent="review"
            ),
            "tasks.types.review",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"].update(
                stages={"default": {"outcomes": {"done": {"complete": "done"}}}},
                outcomes={"done": {"complete": "done"}},
            ),
            "tasks.types.review",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"].update(
                assignee="ghost"
            ),
            "tasks.types.review.assignee",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"].update(
                dispatch="eager"
            ),
            "tasks.types.review.dispatch",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"].update(
                preemptible="yes"
            ),
            "tasks.types.review.preemptible",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"].update(
                initial_priority="P4"
            ),
            "tasks.types.review.initial_priority",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"].update(
                create_roles=["ghost"]
            ),
            "tasks.types.review.create_roles",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"].update(
                create_roles=["coord", "coord"]
            ),
            "tasks.types.review.create_roles",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"]["outcomes"].update(
                accepted={"next": "ghost"}
            ),
            "tasks.types.review.stages.default.outcomes.accepted.next",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"]["outcomes"].update(
                accepted={"next": "default", "complete": "accepted"}
            ),
            "tasks.types.review.stages.default.outcomes.accepted",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"]["outcomes"].update(
                accepted={"complete": "accepted", "effects": []}
            ),
            "tasks.types.review.stages.default.outcomes.accepted",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"]["outcomes"].update(
                accepted={"wait": False}
            ),
            "tasks.types.review.stages.default.outcomes.accepted.wait",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"]["outcomes"].update(
                accepted={"transfer": {}}
            ),
            "tasks.types.review.stages.default.outcomes.accepted.transfer",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"]["outcomes"].update(
                accepted={"transfer": {"role": "ghost"}}
            ),
            "tasks.types.review.stages.default.outcomes.accepted.transfer.role",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"]["outcomes"].update(
                accepted={"complete": "accepted", "priority": "P9"}
            ),
            "tasks.types.review.stages.default.outcomes.accepted.priority",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"]["outcomes"].update(
                accepted={"complete": "accepted", "require_reason": "yes"}
            ),
            "tasks.types.review.stages.default.outcomes.accepted.require_reason",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"].update(
                outcomes={"blocked": {"wait": True}}
            ),
            "tasks.types.review.stages",
        )

    def test_rejects_incomplete_reachability_and_bad_contracts(self):
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"].update(
                outcomes={"blocked": {"wait": True}}
            ),
            "tasks.types.review.stages",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"]["input"].update(
                focus={"type": "string"}
            ),
            "tasks.types.review.input.focus",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"]["types"]["review"]["result"].update(
                finding={
                    "type": "record_ref",
                    "description": "不允许钉住。",
                    "pin": True,
                }
            ),
            "tasks.types.review.stages.default.result.finding",
        )
        self.rejects(
            lambda docs: docs["agents"]["tasks"].update(material="not a material"),
            "tasks.material",
        )

    def test_missing_or_empty_types_is_invalid(self):
        self.rejects(
            lambda docs: docs["agents"].update(tasks={}),
            "tasks.types",
        )
        self.rejects(
            lambda docs: docs["agents"].update(tasks={"types": {}}),
            "tasks.types",
        )


if __name__ == "__main__":
    unittest.main()
