"""Native SciAgents scientific tasks, references and isolation.

A controlled model writes scientific results through real runtime-bound tools.
The tests establish native protocol boundaries, not scientific correctness or
byte-for-byte execution of the upstream program.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import yaml

import phase_driver
from cordate.app import Node
from cordate.errors import ResearchError

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/sciagents"
FIELDS = (
    "hypothesis",
    "outcome",
    "mechanisms",
    "design_principles",
    "unexpected_properties",
    "comparison",
    "novelty",
)
STAGES = (
    ("ontologist", "scientist")
    + tuple("expand:" + key for key in FIELDS)
    + (
        "critic",
        "modeling",
        "experimental",
    )
)
CAPS = {
    "available": True,
    "native_goal": False,
    "resume_session": True,
    "context_isolation": True,
    "tools": True,
    "usage_tokens": True,
    "usage_time": True,
    "hard_token_limit": False,
    "hard_time_limit": False,
    "separate_system_prompt": True,
    "end_on_tool": False,
    "model": "controlled-model",
}
CAPS["model_admission"] = {
    "model": CAPS["model"],
    "source": "test-backend",
    "selection": "pinned_backend",
}


class SciAgentsNative(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "project"
        shutil.copytree(
            EXAMPLE,
            self.root,
            ignore=shutil.ignore_patterns(".cordate", "__pycache__", "*.pyc"),
        )
        project_file = self.root / "agents.yaml"
        project = yaml.safe_load(project_file.read_text())
        project["deployment"]["defaults"]["model"] = CAPS["model"]
        project_file.write_text(yaml.safe_dump(project, sort_keys=False))
        with patch(
            "cordate.extensions.importlib.metadata.entry_points", return_value=[]
        ):
            self.node = await Node(self.root, auto_drive=False).start()
        for timer in self.node._tasks:
            timer.cancel()
        await asyncio.gather(*self.node._tasks, return_exceptions=True)
        self.node._tasks.clear()
        self.calls = 0

    async def asyncTearDown(self):
        await self.node.close()
        self.temp.cleanup()

    async def begin(self, role, task=None):
        await phase_driver.enter(self.node, role=role)
        await self.node.runtime.reconcile()
        choices = [
            i
            for i in self.node.runtime.list_instances()
            if i["role_id"] == role
            and i["status"] == "idle"
            and (task is None or i.get("task_ref") == task)
        ]
        self.assertEqual(1, len(choices), choices)
        spec = await self.node.runtime.prepare_execution(
            choices[0]["instance_id"], capabilities=CAPS
        )
        response = await self.node.runtime.report_execution(
            spec["execution_id"], {"kind": "starting", "report_seq": 0}
        )
        self.assertTrue(response["launch_allowed"], response)
        await self.node.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "started",
                "report_seq": 1,
                "handle": "controlled:" + spec["execution_id"],
            },
        )
        return spec

    async def finish(self, spec, *, reason="completed", confirmed=True, seq=2):
        return await self.node.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "finished",
                "report_seq": seq,
                "reason": reason,
                "ended_confirmed": confirmed,
                "usage": {"tokens": 10, "execution_seconds": 0.01},
                "output": "Scientific output is committed through state tools.",
            },
        )

    async def call(self, spec, tool, arguments):
        self.calls += 1
        return await self.node.invoke_execution_tool(
            spec["execution_id"],
            tool,
            arguments,
            f"{spec['execution_id']}:{self.calls}",
        )

    async def invoke(self, spec, tool, arguments):
        result = await self.call(spec, tool, arguments)
        self.assertEqual("completed", result["status"], result)
        return result["result"]

    async def mutate(self, spec, tool, arguments):
        result = await self.invoke(spec, tool, arguments)
        self.assertEqual("committed", result["status"], result)
        return result

    async def append(self, spec, material, domain, *, record_type="item", **extra):
        result = await self.mutate(
            spec,
            "state.append",
            {
                "material": material,
                "entry": {"record_type": record_type, "domain": domain, **extra},
            },
        )
        return {"material": material, "id": result["result"]["record_ids"][0]}

    async def read(self, spec, ref):
        return (await self.invoke(spec, "state.get", ref))["record"]

    def denied(self, result, code=None):
        if result["status"] == "failed":
            error = result["error"]
        else:
            self.assertEqual("rejected", result["result"]["status"], result)
            error = result["result"]["error"]
        if code:
            self.assertEqual(code, error["code"], result)
        return error

    async def native_graph(self, coordinator):
        response = await self.invoke(
            coordinator, "custom.read_asset", {"path": "assets/graph.json"}
        )
        value = json.loads(response["text"])
        sources, nodes, edges = {}, {}, {}
        for source in value["sources"]:
            sources[source["id"]] = await self.append(
                coordinator,
                "sources",
                {
                    "source_id": source["id"],
                    "title": source["title"],
                    "citation": source["citation"],
                    "evidence_status": source["evidence_status"],
                },
            )
        for node in value["nodes"]:
            nodes[node["id"]] = await self.append(
                coordinator,
                "knowledge_graph",
                {
                    "key": node["id"],
                    "label": node["label"],
                    "source_refs": [sources[key] for key in node["source_ids"]],
                    "evidence_status": node["evidence_status"],
                },
                record_type="node",
            )
        for edge in value["edges"]:
            edges[edge["id"]] = await self.append(
                coordinator,
                "knowledge_graph",
                {
                    "key": edge["id"],
                    "label": edge["label"],
                    "source_refs": [sources[key] for key in edge["source_ids"]],
                    "evidence_status": edge["evidence_status"],
                },
                record_type="edge",
                relation={
                    "type": edge["label"],
                    "from": nodes[edge["from"]],
                    "to": nodes[edge["to"]],
                },
            )
        selection = value["selection"]
        path = await self.append(
            coordinator,
            "paths",
            {
                "node_refs": [nodes[key] for key in selection["nodes"]],
                "edge_refs": [edges[key] for key in selection["edges"]],
                "source_refs": list(sources.values()),
                "selection": "explicit",
                "selection_reason": "Use the supplied connected demonstration path.",
                "demo_input": value["demo_input"],
            },
        )
        return path, sources, nodes, edges

    async def task(
        self,
        coordinator,
        path,
        stage,
        *,
        input_refs=(),
        research_input="",
        ordinal=None,
    ):
        role = "expander" if stage.startswith("expand:") else stage
        data = {
            "role": role,
            "ordinal": ordinal or STAGES.index(stage) + 1,
            "stage": stage,
            "path_ref": path,
            "input_refs": list(input_refs),
            "path_text": "cellulose fibers -- may form -- porous network -- may affect -- water uptake -- may change -- mechanical response",
            "source_summary": "Synthetic demonstration graph; no measured result or novelty is asserted.",
            "research_input": research_input,
        }
        if role == "expander":
            data["target_field"] = stage.split(":", 1)[1]
        result = await self.invoke(
            coordinator,
            "task.delegate",
            {"rule": role, "fields": {"input": data}},
        )
        self.assertEqual("committed", result["status"], result)
        return {"material": "tasks", "id": result["result"]["record_ids"][0]}

    async def output(self, spec, task, stage):
        if stage == "scientist":
            return await self.append(
                spec,
                "hypotheses",
                {
                    "task_ref": task,
                    **{
                        key: "ORIGINAL_"
                        + key
                        + ": a proposed, unverified research argument."
                        for key in FIELDS
                    },
                    "evidence_status": "unverified",
                },
            )
        return await self.append(
            spec,
            "results",
            {
                "task_ref": task,
                "text": "OUTPUT_"
                + stage
                + ": controlled scientific suggestion, unverified.",
                "evidence_status": "unverified",
            },
        )

    async def done(self, spec, task, output):
        result = await self.mutate(
            spec,
            "task.reply",
            {
                "result": "done",
                "reason": "Controlled stage output committed as evidence",
                "output": {"output_ref": output},
                "evidence_refs": [output],
            },
        )
        return result

    async def test_native_template_keeps_original_sources_without_runtime_scripts(self):
        self.assertEqual([], self.node.runtime.extensions)
        self.assertNotIn("policy", self.node.config.characters)
        self.assertEqual({"custom.read_asset"}, set(self.node.config.tools))
        self.assertFalse(list((self.root / "tools").rglob("*.py")))
        self.assertEqual(1, len(self.node.runtime.list_instances()))
        self.assertEqual(
            "coordinator", self.node.runtime.list_instances()[0]["role_id"]
        )
        self.assertEqual([], self.node.store.list_records("knowledge_graph"))
        self.assertNotIn("goal", self.node.config.states)
        self.assertNotIn("work_items", self.node.config.states)
        self.assertIn("tasks", self.node.config.states)
        self.assertEqual({}, self.node.config.triggers)
        manifest = json.loads((self.root / "assets/provenance.json").read_text())
        self.assertEqual("c5c30451b29cba813a11b5ce078909a214dad9f2", manifest["commit"])
        for group in (
            "upstream_files",
            "rendered_system_prompts",
            "user_prompt_templates",
        ):
            for item in manifest[group]:
                relative = item.get("saved_as", item.get("path"))
                value = (self.root / relative).read_bytes()
                self.assertEqual(
                    item["sha256"], hashlib.sha256(value).hexdigest(), relative
                )
                self.assertEqual(item["bytes"], len(value), relative)
        coordinator = await self.begin("coordinator")
        self.assertIn("## 角色提示词", coordinator["system_prompt"])

    async def test_twelve_scientific_stages_use_native_tasks_and_complete_unverified_report(
        self,
    ):
        coordinator = await self.begin("coordinator")
        path, sources, nodes, edges = await self.native_graph(coordinator)
        traversed = await self.invoke(
            coordinator,
            "state.query",
            {
                "material": "knowledge_graph",
                "relation": {
                    "anchor": nodes["cellulose"],
                    "direction": "out",
                    "depth": 3,
                },
            },
        )
        self.assertEqual(7, len(traversed["items"]))
        edge = await self.read(coordinator, edges["e2"])
        self.assertEqual("may affect", edge["relation"]["type"])
        outcomes, tasks, texts = {}, [], {}
        hypothesis = None
        reviewed_input = None
        for ordinal, stage in enumerate(STAGES, 1):
            if stage == "ontologist":
                refs, scientific_input = [], ""
            elif stage == "scientist":
                refs = [outcomes["ontologist"]]
                scientific_input = texts["ontologist"]
            elif stage.startswith("expand:"):
                refs = [outcomes["scientist"]]
                scientific_input = json.dumps(hypothesis, ensure_ascii=False)
            elif stage == "critic":
                refs = [outcomes[key] for key in STAGES[:9]]
                scientific_input = "\n".join(texts[key] for key in STAGES[:9])
            else:
                refs = [outcomes[key] for key in STAGES[:10]]
                scientific_input = "\n".join(texts[key] for key in STAGES[:10])
                if stage == "modeling":
                    reviewed_input = scientific_input
                else:
                    self.assertEqual(reviewed_input, scientific_input)
                    self.assertNotIn("OUTPUT_modeling", scientific_input)
            task = await self.task(
                coordinator,
                path,
                stage,
                input_refs=refs,
                research_input=scientific_input,
            )
            tasks.append(task)
            role = "expander" if stage.startswith("expand:") else stage
            spec = await self.begin(role, task)
            self.assertNotIn("path_ref", spec["prompt"])
            self.assertNotIn("input_refs", spec["prompt"])
            visible = await self.read(spec, task)
            self.assertEqual(ordinal, visible["domain"]["input"]["ordinal"])
            self.assertNotIn("input_refs", visible["domain"]["input"])
            self.assertNotIn("path_ref", visible["domain"]["input"])
            self.assertEqual(scientific_input, visible["domain"]["input"]["research_input"])
            self.denied(
                await self.call(spec, "state.query", {"material": "knowledge_graph"})
            )
            if stage.startswith("expand:"):
                self.assertNotIn("OUTPUT_expand:", visible["domain"]["input"]["research_input"])
            if stage == "experimental":
                self.denied(await self.call(spec, "state.get", outcomes["modeling"]))
            outcome = await self.output(spec, task, stage)
            await self.done(spec, task, outcome)
            await self.finish(spec)
            outcomes[stage] = outcome
            record = await self.read(coordinator, outcome)
            self.assertEqual(role, record["author"]["role_id"])
            self.assertEqual(task, record["domain"]["task_ref"])
            self.assertEqual("unverified", record["domain"]["evidence_status"])
            if stage == "scientist":
                hypothesis = {key: record["domain"][key] for key in FIELDS}
                texts[stage] = json.dumps(hypothesis)
            else:
                texts[stage] = record["domain"]["text"]
        report = await self.append(
            coordinator,
            "research_reports",
            {
                "markdown": "# Proposed research\n"
                + "\n\n".join(texts[key] for key in STAGES),
                "hypothesis_ref": outcomes["scientist"],
                "path_ref": path,
                "result_refs": [outcomes[key] for key in STAGES],
                "evidence_status": "unverified",
                "demo_input": True,
                "limitations": [
                    "Synthetic demonstration; no experiment or novelty validation performed."
                ],
            },
        )
        self.assertFalse(self.node.state.project_complete())
        await self.append(
            coordinator,
            "campaign",
            {"outcome": "protocol_complete", "report_ref": report},
        )
        await self.finish(coordinator)
        await self.node.runtime.reconcile()
        self.assertTrue((await self.node.runtime.status())["project_completed"])
        self.assertEqual(12, len(self.node.store.list_records("tasks")))
        self.assertEqual(11, len(self.node.store.list_records("results")))
        self.assertEqual(1, len(self.node.store.list_records("hypotheses")))
        self.assertEqual(
            "proposed",
            self.node.store.get_record("research_reports", report["id"])["status"],
        )
        self.assertTrue(
            all(
                self.node.store.get_record("tasks", t["id"])["status"] == "completed"
                and self.node.store.get_record("tasks", t["id"])["domain"]["outcome"] == "done"
                for t in tasks
            )
        )

    async def test_seven_hypothesis_fields_and_evidence_status_are_schema_constraints(
        self,
    ):
        coordinator = await self.begin("coordinator")
        path, *_ = await self.native_graph(coordinator)
        task = await self.task(
            coordinator, path, "scientist", research_input="Controlled ontology."
        )
        scientist = await self.begin("scientist", task)
        complete = {
            "task_ref": task,
            **{key: "Proposed " + key for key in FIELDS},
            "evidence_status": "unverified",
        }
        bad = dict(complete)
        del bad["novelty"]
        self.denied(
            await self.call(
                scientist,
                "state.append",
                {
                    "material": "hypotheses",
                    "entry": {"record_type": "item", "domain": bad},
                },
            ),
            "invalid_record",
        )
        for field, value in (
            ("hypothesis", ""),
            ("mechanisms", 3),
            ("evidence_status", "verified"),
        ):
            bad = {**complete, field: value}
            self.denied(
                await self.call(
                    scientist,
                    "state.append",
                    {
                        "material": "hypotheses",
                        "entry": {"record_type": "item", "domain": bad},
                    },
                ),
                "invalid_record",
            )
        self.denied(
            await self.call(
                coordinator,
                "state.append",
                {
                    "material": "hypotheses",
                    "entry": {"record_type": "item", "domain": complete},
                },
            ),
            "permission_denied",
        )
        self.denied(
            await self.call(
                scientist,
                "state.append",
                {
                    "material": "campaign",
                    "entry": {
                        "record_type": "item",
                        "domain": {"outcome": "protocol_complete", "report_ref": task},
                    },
                },
            ),
            "permission_denied",
        )
        output = await self.output(scientist, task, "scientist")
        self.denied(
            await self.call(
                scientist,
                "state.append",
                {
                    "material": "hypotheses",
                    "entry": {
                        "record_type": "item",
                        "domain": complete,
                        "author": {
                            "role_id": "coordinator",
                            "kind": "instance",
                            "id": "forged",
                        },
                    },
                },
            ),
            "invalid_record",
        )
        self.assertEqual(
            "scientist", (await self.read(scientist, output))["author"]["role_id"]
        )

    async def test_native_references_reject_absent_or_unreadable_scientific_sources(
        self,
    ):
        coordinator = await self.begin("coordinator")
        path, sources, nodes, edges = await self.native_graph(coordinator)
        missing = {"material": "sources", "id": "missing-source"}
        self.denied(
            await self.call(
                coordinator,
                "state.append",
                {
                    "material": "knowledge_graph",
                    "entry": {
                        "record_type": "node",
                        "domain": {
                            "key": "bad",
                            "label": "Unbacked",
                            "source_refs": [missing],
                            "evidence_status": "user_supplied",
                        },
                    },
                },
            )
        )
        missing_node = {"material": "knowledge_graph", "id": "missing-node"}
        self.denied(
            await self.call(
                coordinator,
                "state.append",
                {
                    "material": "knowledge_graph",
                    "entry": {
                        "record_type": "edge",
                        "domain": {
                            "key": "bad-edge",
                            "label": "claims",
                            "source_refs": list(sources.values()),
                            "evidence_status": "user_supplied",
                        },
                        "relation": {
                            "type": "claims",
                            "from": nodes["cellulose"],
                            "to": missing_node,
                        },
                    },
                },
            )
        )
        for field, reference in (
            ("node_refs", missing_node),
            ("edge_refs", missing_node),
            ("source_refs", missing),
        ):
            domain = dict((await self.read(coordinator, path))["domain"])
            domain[field] = [reference]
            self.denied(
                await self.call(
                    coordinator,
                    "state.append",
                    {
                        "material": "paths",
                        "entry": {"record_type": "item", "domain": domain},
                    },
                )
            )
        self.denied(
            await self.call(
                coordinator,
                "state.append",
                {
                    "material": "campaign",
                    "entry": {
                        "record_type": "item",
                        "domain": {
                            "outcome": "protocol_complete",
                            "report_ref": {
                                "material": "research_reports",
                                "id": "missing-report",
                            },
                        },
                    },
                },
            )
        )
        principal = self.node.runtime.execution_principal(coordinator["execution_id"])
        permissions = {
            "read": {},
            "write": {"knowledge_graph": {"actions": ["append"]}},
        }
        restricted = replace(principal, permission_layers=(permissions,))
        denied = await self.node.state.call(
            "state.append",
            {
                "material": "knowledge_graph",
                "entry": {
                    "record_type": "node",
                    "domain": {
                        "key": "no-access",
                        "label": "Restricted",
                        "source_refs": list(sources.values()),
                        "evidence_status": "unverified",
                    },
                },
            },
            restricted,
        )
        self.assertEqual("rejected", denied["status"])
        self.assertEqual("invalid_reference", denied["error"]["code"])

    async def test_same_role_tasks_and_previous_expansions_are_not_readable(self):
        coordinator = await self.begin("coordinator")
        path, *_ = await self.native_graph(coordinator)
        first = await self.task(
            coordinator,
            path,
            "expand:hypothesis",
            research_input="ORIGINAL hypothesis only",
        )
        second = await self.task(
            coordinator,
            path,
            "expand:outcome",
            research_input="ORIGINAL hypothesis only",
        )
        spec = await self.begin("expander")
        # Either pending same-role task may be admitted first; ACL isolation
        # must hold without assuming scheduling order for equal-time records.
        if spec["task_ref"] == second:
            first, second = second, first
        actual_stage = (await self.read(spec, first))["domain"]["input"]["stage"]
        self.denied(
            await self.call(spec, "state.get", second), "not_found_or_not_visible"
        )
        listed = await self.invoke(spec, "state.query", {"material": "tasks"})
        self.assertEqual([first["id"]], [r["id"] for r in listed["items"]])
        self.denied(
            await self.call(
                spec,
                "state.append",
                {
                    "material": "results",
                    "entry": {
                        "record_type": "item",
                        "domain": {
                            "task_ref": second,
                            "text": "wrong task",
                            "evidence_status": "unverified",
                        },
                    },
                },
            )
        )
        self.denied(
            await self.call(spec, "state.set_status", {**second, "status": "done"})
        )
        output = await self.output(spec, first, actual_stage)
        await self.done(spec, first, output)
        await self.finish(spec)
        next_spec = await self.begin("expander", second)
        self.denied(
            await self.call(next_spec, "state.get", output), "not_found_or_not_visible"
        )
        self.denied(
            await self.call(
                next_spec, "custom.read_asset", {"path": "assets/graph.json"}
            )
        )
        self.assertNotIn("OUTPUT_" + actual_stage, json.dumps(next_spec))
        self.assertEqual("pending", (await self.read(next_spec, second))["status"])

    async def test_coordinator_cancels_insufficient_done_task_and_reissues_phase(self):
        coordinator = await self.begin("coordinator")
        path, *_ = await self.native_graph(coordinator)
        original = await self.task(coordinator, path, "ontologist")
        # Coordination cannot manufacture a scientific completion.
        denied = self.denied(
            await self.call(
                coordinator,
                "state.set_status",
                {**original, "status": "completed", "reason": "coordinator completion"},
            )
        )
        self.assertIn(denied["code"], {"invalid_arguments", "permission_denied"})
        first = await self.begin("ontologist", original)
        bad_output = await self.append(
            first,
            "results",
            {
                "task_ref": original,
                "text": "INCOMPLETE: only one concept is defined.",
                "evidence_status": "unverified",
            },
        )
        await self.done(first, original, bad_output)
        # Even the original writer cannot withdraw a done task.
        denied = self.denied(
            await self.call(
                first,
                "state.set_status",
                {
                    **original,
                    "status": "cancelled",
                    "reason": "erase my prior task",
                    "evidence_refs": [bad_output],
                },
            )
        )
        self.assertIn(denied["code"], {"invalid_arguments", "permission_denied"})
        await self.finish(first)
        dependent = await self.task(
            coordinator,
            path,
            "scientist",
            input_refs=[bad_output],
            research_input="INCOMPLETE: only one concept is defined.",
        )
        cancelled_done = await self.call(
            coordinator,
            "task.cancel",
            {"task_id": original["id"], "reason": "attempt to cancel completed history"},
        )
        self.assertEqual("conflict", self.denied(cancelled_done)["code"])
        cancelled = await self.invoke(
            coordinator,
            "task.cancel",
            {
                "task_id": dependent["id"],
                "reason": "The required remaining concepts and relations are missing.",
            },
        )
        self.assertEqual("committed", cancelled["status"], cancelled)
        original_record = await self.read(coordinator, original)
        self.assertEqual("completed", original_record["status"])
        self.assertEqual("done", original_record["domain"]["outcome"])
        dependent_record = await self.read(coordinator, dependent)
        self.assertEqual("cancelled", dependent_record["status"])
        self.assertIn("missing", dependent_record["status_note"]["reason"])
        self.assertEqual(
            "coordinator", dependent_record["status_note"]["author"]["role_id"]
        )
        self.assertIn(
            "INCOMPLETE", (await self.read(coordinator, bad_output))["domain"]["text"]
        )
        valid_tasks = await self.invoke(
            coordinator,
            "state.query",
            {
                "material": "tasks",
            },
        )
        self.assertEqual(
            [],
            [
                row
                for row in valid_tasks["items"]
                if row["domain"]["input"].get("path_ref") == path
                and row["status"] in {"pending", "claimed", "active", "waiting"}
            ],
        )
        repaired = await self.task(coordinator, path, "ontologist")
        self.assertNotEqual(original, repaired)
        second = await self.begin("ontologist", repaired)
        self.assertNotEqual(first["instance_id"], second["instance_id"])
        self.denied(
            await self.call(second, "state.get", bad_output), "not_found_or_not_visible"
        )
        good_output = await self.output(second, repaired, "ontologist")
        await self.done(second, repaired, good_output)
        await self.finish(second)
        next_task = await self.task(
            coordinator,
            path,
            "scientist",
            input_refs=[good_output],
            research_input="Complete definitions and relationships from the repaired task.",
        )
        self.assertEqual(
            [good_output],
            (await self.read(coordinator, next_task))["domain"]["input"]["input_refs"],
        )
        scientist = await self.begin("scientist", next_task)
        self.assertNotIn(
            "INCOMPLETE",
            (await self.read(scientist, next_task))["domain"]["input"]["research_input"],
        )
        hypothesis = await self.output(scientist, next_task, "scientist")
        await self.done(scientist, next_task, hypothesis)
        await self.finish(scientist)
        self.assertEqual(
            "completed", self.node.store.get_record("tasks", next_task["id"])["status"]
        )
        self.assertEqual(
            "cancelled",
            self.node.store.get_record("tasks", dependent["id"])["status"],
        )
        self.assertEqual(4, len(self.node.store.list_records("tasks")))

    async def test_failed_round_retries_pending_task_only_after_confirmed_exit(self):
        coordinator = await self.begin("coordinator")
        path, *_ = await self.native_graph(coordinator)
        task = await self.task(coordinator, path, "ontologist")
        first = await self.begin("ontologist", task)
        await self.finish(first, reason="failed", confirmed=False)
        await self.node.runtime.reconcile()
        with self.assertRaises(ResearchError):
            await self.node.runtime.prepare_execution(
                first["instance_id"], capabilities=CAPS
            )
        self.assertEqual([], self.node.store.list_records("results"))
        self.assertEqual(
            "pending", self.node.store.get_record("tasks", task["id"])["status"]
        )
        await self.finish(first, reason="failed", confirmed=True, seq=3)
        second = await self.begin("ontologist", task)
        self.assertEqual(first["instance_id"], second["instance_id"])
        self.assertNotEqual(first["execution_id"], second["execution_id"])
        output = await self.output(second, task, "ontologist")
        await self.done(second, task, output)
        await self.finish(second)
        self.assertEqual(1, len(self.node.store.list_records("results")))
        self.assertNotIn("round_receipts", self.node.config.states)


if __name__ == "__main__":
    unittest.main()
