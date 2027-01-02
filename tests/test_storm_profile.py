"""Native STORM roles and state, with controlled research decisions and HTTP.

The tests establish state/permission/lifecycle contracts, not scientific truth or
byte-for-byte reproduction of the upstream deterministic controller.
"""

from __future__ import annotations

import ast
import asyncio
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import httpx
import yaml

from cordate.app import Node
from cordate.errors import ResearchError

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/storm"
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


class StormProvenance(unittest.TestCase):
    def test_original_sources_signatures_and_archived_functions_are_unchanged(self):
        manifest = json.loads((EXAMPLE / "assets/provenance.json").read_text())
        self.assertEqual("fb951af7744dab086e34962e9bc6fe878e145f83", manifest["commit"])
        self.assertEqual(16, len(manifest["files"]))
        self.assertEqual(11, len(manifest["prompts"]))
        for group in ("files", "prompts"):
            for item in manifest[group]:
                data = (EXAMPLE / item["path"]).read_bytes()
                self.assertEqual(item["sha256"], hashlib.sha256(data).hexdigest())
                if "bytes" in item:
                    self.assertEqual(item["bytes"], len(data))
        signatures = json.loads((EXAMPLE / "assets/signatures.json").read_text())
        for item in manifest["prompts"]:
            source = (EXAMPLE / "assets/upstream" / item["source_path"]).read_text()
            original = next(
                n
                for n in ast.parse(source).body
                if isinstance(n, ast.ClassDef) and n.name == item["symbol"]
            )
            self.assertEqual(
                ast.get_docstring(original), (EXAMPLE / item["path"]).read_text()
            )
            self.assertEqual(
                ast.get_docstring(original), signatures[item["symbol"]]["instructions"]
            )
        source = (EXAMPLE / "assets/upstream/knowledge_storm/utils.py").read_text()
        lines = source.splitlines(keepends=True)
        original = next(
            n
            for n in ast.parse(source).body
            if isinstance(n, ast.ClassDef) and n.name == "ArticleTextProcessing"
        )
        functions = {n.name: n for n in original.body if isinstance(n, ast.FunctionDef)}
        for item in manifest["pure_functions"]:
            fn = functions[item["symbol"].split(".")[-1]]
            start = min([fn.lineno] + [d.lineno for d in fn.decorator_list]) - 1
            self.assertEqual(
                item["sha256"],
                hashlib.sha256(
                    "".join(lines[start : fn.end_lineno]).encode()
                ).hexdigest(),
            )


class StormNativeNode(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "project"
        shutil.copytree(
            EXAMPLE,
            self.root,
            ignore=shutil.ignore_patterns(".cordate", "__pycache__", "*.pyc"),
        )
        project = yaml.safe_load((self.root / "agents.yaml").read_text())
        project["deployment"]["defaults"]["model"] = "controlled-model"
        (self.root / "agents.yaml").write_text(
            yaml.safe_dump(project, sort_keys=False)
        )
        with patch(
            "cordate.extensions.importlib.metadata.entry_points", return_value=[]
        ):
            self.node = await Node(self.root, auto_drive=False).start()
        for task in self.node._tasks:
            task.cancel()
        await asyncio.gather(*self.node._tasks, return_exceptions=True)
        self.node._tasks.clear()
        self.calls = 0

    async def asyncTearDown(self):
        await self.node.close()
        self.temp.cleanup()

    async def begin(self, role, task=None):
        await self.node.runtime.reconcile()
        instances = [
            i
            for i in self.node.runtime.list_instances()
            if i["role_id"] == role
            and i["status"] == "idle"
            and (task is None or i.get("task_ref") == task)
        ]
        self.assertEqual(1, len(instances), instances)
        spec = await self.node.runtime.prepare_execution(
            instances[0]["instance_id"], capabilities=CAPS
        )
        result = await self.node.runtime.report_execution(
            spec["execution_id"], {"kind": "starting", "report_seq": 0}
        )
        self.assertTrue(result["launch_allowed"])
        await self.node.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "started",
                "report_seq": 1,
                "handle": "controlled:" + spec["execution_id"],
            },
        )
        return spec

    async def finish(self, spec, reason="completed", confirmed=True, seq=2):
        return await self.node.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "finished",
                "report_seq": seq,
                "reason": reason,
                "ended_confirmed": confirmed,
                "usage": {"tokens": 10, "execution_seconds": 0.01},
            },
        )

    async def raw(self, spec, tool, args):
        self.calls += 1
        return await self.node.invoke_execution_tool(
            spec["execution_id"], tool, args, "test:" + str(self.calls)
        )

    async def tool(self, spec, tool, args):
        result = await self.raw(spec, tool, args)
        self.assertEqual("completed", result["status"], result)
        return result["result"]

    async def mutate(self, spec, tool, args):
        result = await self.tool(spec, tool, args)
        self.assertEqual("committed", result["status"], result)
        return result

    async def append(self, spec, material, domain):
        receipt = await self.mutate(
            spec,
            "state.append",
            {"material": material, "entry": {"record_type": "item", "domain": domain}},
        )
        return {"material": material, "id": receipt["result"]["record_ids"][0]}

    async def read(self, ref):
        return (await self.node.state.call("state.get", ref, self.node.operator()))[
            "record"
        ]

    async def task(
        self,
        coordinator,
        role,
        inputs=(),
        sources=(),
        perspective="general",
        turn=0,
        instruction="Controlled scientific assignment",
    ):
        selected = [await self.tool(coordinator, "state.get", ref) for ref in inputs]
        input_text = "\n\n".join(
            json.dumps(item["record"]["domain"], ensure_ascii=False)
            for item in selected
        )
        placement = await self.mutate(
            coordinator,
            "task.delegate",
            {
                "rule": role,
                "fields": {
                    "input": {
                        "input_text": input_text,
                        "evidence_text": "\n\n".join(
                            json.dumps(
                                self.node.store.get_record(r["material"], r["id"])["domain"],
                                ensure_ascii=False,
                            )
                            for r in sources
                        ),
                        "topic": "Controlled evidence synthesis",
                        "perspective": perspective,
                        "turn": turn,
                        "instruction": instruction,
                        "input_refs": list(inputs),
                        "source_refs": list(sources),
                    }
                },
            },
        )
        return {"material": "tasks", "id": placement["result"]["record_ids"][0]}

    async def result(
        self, spec, task, output="Controlled scientific result", sources=(), **extra
    ):
        return await self.append(
            spec,
            "results",
            {"task_ref": task, "output": output, "source_refs": list(sources), **extra},
        )

    async def execute(
        self,
        coordinator,
        role,
        *,
        inputs=(),
        sources=(),
        perspective="general",
        turn=0,
        output="Controlled scientific result",
        **extra,
    ):
        task = await self.task(coordinator, role, inputs, sources, perspective, turn)
        spec = await self.begin(role, task)
        record = (await self.tool(spec, "state.get", task))["record"]
        self.assertEqual(role, record["domain"]["kind"])
        self.assertNotIn("input_refs", record["domain"].get("input", {}))
        if inputs:
            self.assertTrue(record["domain"]["input"]["input_text"])
        result = await self.result(spec, task, output, sources, **extra)
        await self.complete(spec, task, result, summary=output)
        await self.finish(spec)
        return result

    async def complete(self, spec, task, result, *, summary="Controlled scientific result"):
        self.assertTrue(summary)
        return await self.mutate(
            spec,
            "task.reply",
            {
                "result": "done",
                "reason": "Scientific result committed",
                "output": {"summary": summary, "result_refs": [result]},
                "evidence_refs": [result],
            },
        )

    async def source(self, coordinator, name="alpha"):
        return await self.append(
            coordinator,
            "sources",
            {
                "url": "urn:test:" + name,
                "title": "Synthetic " + name,
                "excerpt": name + " observations have explicitly bounded uncertainty.",
                "origin": "provided",
                "description": "Controlled test evidence",
            },
        )

    def code(self, result):
        if result["status"] == "completed":
            result = result["result"]
        self.assertIn(result["status"], ("failed", "rejected"), result)
        return result["error"]["code"]

    async def test_native_start_has_no_controller_and_asset_import_uses_existing_tool(
        self,
    ):
        self.assertEqual([], self.node.runtime.extensions)
        self.assertNotIn("policy", self.node.config.characters)
        self.assertNotIn("goal", self.node.config.states)
        self.assertNotIn("work_items", self.node.config.states)
        self.assertEqual({}, self.node.config.triggers)
        self.assertEqual(
            {"tasks", "sources", "results", "retrievals", "feedback", "articles",
             "campaign", "user_messages"},
            set(self.node.config.states),
        )
        self.assertEqual(
            [
                "related_topics", "perspectives", "interviewer", "interviewer_plain",
                "query_writer", "expert", "outline_drafter", "outline_refiner",
                "section_writer", "lead_writer", "polisher",
            ],
            list(self.node.config.tasks["types"]),
        )
        for role, definition in self.node.config.tasks["types"].items():
            self.assertEqual(role, definition["assignee"])
            self.assertEqual("dedicated", definition["dispatch"])
            self.assertEqual(["coordinator"], definition["create_roles"])
            self.assertIs(False, definition["preemptible"])
            self.assertIs(True, definition["stages"]["default"]["outcomes"]["done"]["require_evidence"])
            self.assertIs(
                True,
                definition["stages"]["default"]["outcomes"]["done"]["evidence_must_be_written"],
            )
            self.assertIs(True, definition["stages"]["default"]["outcomes"]["blocked"]["require_reason"])
        self.assertEqual(
            {"search.py"}, {p.name for p in (self.root / "tools/scripts").glob("*.py")}
        )
        self.assertEqual([], self.node.store.list_records("sources"))
        coordinator = await self.begin("coordinator")
        page = await self.tool(
            coordinator, "custom.read_asset", {"path": "assets/corpus.json"}
        )
        corpus = json.loads(page["text"])
        self.assertEqual(2, len(corpus))
        imported = await self.append(
            coordinator,
            "sources",
            {
                "url": corpus[0]["url"],
                "title": corpus[0]["title"],
                "excerpt": corpus[0]["snippets"][0],
                "origin": "provided",
                "description": corpus[0]["description"],
            },
        )
        self.assertEqual(
            corpus[0]["snippets"][0], (await self.read(imported))["domain"]["excerpt"]
        )

    async def test_complete_native_multi_perspective_workflow_and_article_references(
        self,
    ):
        coordinator = await self.begin("coordinator")
        campaign = await self.append(
            coordinator,
            "campaign",
            {
                "topic": "Controlled evidence synthesis",
                "description": "A source-grounded report",
            },
        )
        alpha, beta = await self.source(coordinator), await self.source(
            coordinator, "beta"
        )
        related = await self.execute(
            coordinator,
            "related_topics",
            output="Supplied related topics, no invented page outline",
        )
        personas = await self.execute(
            coordinator,
            "perspectives",
            inputs=[related],
            output="Two complementary perspectives",
            items=["methods", "limitations"],
        )
        answers = []
        for index, (perspective, source) in enumerate(
            (("methods", alpha), ("limitations", beta))
        ):
            question = await self.execute(
                coordinator,
                "interviewer",
                inputs=[personas],
                perspective=perspective,
                turn=1,
                output="What evidence supports this " + perspective + " question?",
                stop_interview=False,
            )
            queries = await self.execute(
                coordinator,
                "query_writer",
                inputs=[question],
                perspective=perspective,
                turn=1,
                output="Actual selected search terms",
                items=[perspective],
            )
            retrieval = await self.append(
                coordinator,
                "retrievals",
                {
                    "query_result_ref": queries,
                    "queries": [perspective],
                    "backend": "provided",
                    "outcome": "success",
                    "source_refs": [source],
                    "note": "Selected actual provided excerpt",
                },
            )
            answer = await self.execute(
                coordinator,
                "expert",
                inputs=[question, retrieval],
                sources=[source],
                perspective=perspective,
                turn=1,
                output="Evidence-limited answer.[1]",
            )
            answers.append(answer)
            await self.execute(
                coordinator,
                "interviewer",
                inputs=[question, answer],
                perspective=perspective,
                turn=2,
                output="Thank you so much for your help!",
                stop_interview=True,
            )
        outline = await self.execute(
            coordinator,
            "outline_drafter",
            output="# Methods\n# Limitations",
            items=["Methods", "Limitations"],
        )
        refined = await self.execute(
            coordinator,
            "outline_refiner",
            inputs=[outline, *answers],
            output="# Methods\n# Limitations",
            items=["Methods", "Limitations"],
        )
        sections = [
            await self.execute(
                coordinator,
                "section_writer",
                inputs=[refined, answer],
                sources=[source],
                output="# " + title + "\nSupported material.[1]",
            )
            for title, answer, source in zip(
                ("Methods", "Limitations"), answers, (alpha, beta)
            )
        ]
        lead = await self.execute(
            coordinator,
            "lead_writer",
            inputs=sections,
            sources=[alpha, beta],
            output="Overview with limits.[1][2]",
        )
        polished = await self.execute(
            coordinator,
            "polisher",
            inputs=sections,
            sources=[alpha, beta],
            output="# Methods\nSupported alpha.[1]\n# Limitations\nSupported beta.[2]",
        )
        article = await self.append(
            coordinator,
            "articles",
            {
                "title": "Controlled evidence synthesis",
                "body": (await self.read(polished))["domain"]["output"],
                "primary_source_ref": alpha,
                "reference_refs": [alpha, beta],
                "section_refs": [*sections, lead, polished],
                "limitations": "Controlled inputs are not a real scientific finding.",
            },
        )
        await self.mutate(
            coordinator,
            "state.set_status",
            {**campaign, "status": "completed", "evidence_refs": [article]},
        )
        await self.finish(coordinator)
        self.assertTrue((await self.node.runtime.status())["project_completed"])
        self.assertEqual(
            [alpha, beta], (await self.read(article))["domain"]["reference_refs"]
        )
        writers = {
            r["author"]["role_id"] for r in self.node.store.list_records("results")
        }
        self.assertEqual(set(self.node.config.characters) - {"coordinator", "interviewer_plain"}, writers)
        tasks = self.node.store.list_records("tasks")
        self.assertEqual(16, len(tasks))
        self.assertTrue(all(task["status"] == "completed" for task in tasks), tasks)

    async def test_task_input_contract_and_coordinator_management(self):
        coordinator = await self.begin("coordinator")
        missing = await self.raw(
            coordinator,
            "task.delegate",
            {"rule": "expert", "fields": {"input": {"topic": "Only a topic"}}},
        )
        self.assertEqual("invalid_record", self.code(missing))
        unknown = await self.raw(
            coordinator,
            "task.delegate",
            {
                "rule": "expert",
                "fields": {
                    "input": {
                        "instruction": "Read only the bound task",
                        "topic": "Controlled topic",
                        "perspective": "general",
                        "turn": 0,
                        "input_text": "",
                        "evidence_text": "",
                        "input_refs": [],
                        "source_refs": [],
                        "unexpected": True,
                    }
                },
            },
        )
        self.assertEqual("invalid_record", self.code(unknown))
        task = await self.task(coordinator, "expert")
        await self.mutate(
            coordinator,
            "task.set_priority",
            {"task_id": task["id"], "priority": "P0", "reason": "Urgent evidence check"},
        )
        self.assertEqual(
            "P0", self.node.store.get_record("tasks", task["id"])["domain"]["priority"]
        )
        await self.mutate(
            coordinator,
            "task.cancel",
            {"task_id": task["id"], "reason": "Evidence already obtained"},
        )
        record = self.node.store.get_record("tasks", task["id"])
        self.assertEqual("cancelled", record["status"])
        self.assertEqual("Evidence already obtained", record["status_note"]["reason"])
        await self.node.runtime.reconcile()
        self.assertEqual(
            [],
            [
                i
                for i in self.node.runtime.list_instances()
                if i["role_id"] == "expert" and i["status"] != "closed"
            ],
        )
        await self.finish(coordinator)

    async def test_task_binding_blocks_other_task_and_coordinator_cannot_forge_result(
        self,
    ):
        coordinator = await self.begin("coordinator")
        one = await self.task(coordinator, "expert")
        two = await self.task(coordinator, "expert", perspective="different")
        expert = await self.begin("expert", one)
        self.assertEqual(
            "not_found_or_not_visible",
            self.code(await self.raw(expert, "state.get", two)),
        )
        self.assertEqual(
            "invalid_reference",
            self.code(
                await self.raw(
                    expert,
                    "state.append",
                    {
                        "material": "results",
                        "entry": {
                            "domain": {
                                "task_ref": two,
                                "output": "wrong task",
                                "source_refs": [],
                            }
                        },
                    },
                )
            ),
        )
        self.assertEqual(
            "permission_denied",
            self.code(
                await self.raw(
                    coordinator,
                    "state.append",
                    {
                        "material": "results",
                        "entry": {
                            "domain": {
                                "task_ref": one,
                                "output": "forged expert",
                                "source_refs": [],
                            }
                        },
                    },
                )
            ),
        )
        self.assertEqual([], self.node.store.list_records("results"))
        missing_output = await self.raw(expert, "task.reply", {"result": "done"})
        self.assertEqual("invalid_record", self.code(missing_output))
        no_evidence = await self.raw(
            expert,
            "task.reply",
            {"result": "done", "output": {"summary": "No evidence yet"}},
        )
        self.assertEqual("invalid_arguments", self.code(no_evidence))
        first_result = await self.result(
            expert, one, "FIRST_PERSPECTIVE_PRIVATE_HISTORY"
        )
        not_written = await self.raw(
            expert,
            "task.reply",
            {
                "result": "done",
                "output": {"summary": "Uses a record this execution did not write"},
                "evidence_refs": [one],
            },
        )
        self.assertEqual("invalid_reference", self.code(not_written))
        missing = await self.raw(
            expert,
            "task.reply",
            {
                "result": "done",
                "output": {"summary": "Missing evidence"},
                "evidence_refs": [{"material": "results", "id": "missing-result"}],
            },
        )
        self.assertEqual("invalid_reference", self.code(missing))
        self.assertEqual("pending", (await self.read(one))["status"])
        await self.complete(expert, one, first_result, summary="First perspective completed")
        await self.finish(expert)
        completed_one = await self.read(one)
        self.assertEqual("completed", completed_one["status"])
        stage = completed_one["domain"]["stage_results"][-1]
        self.assertEqual("done", stage["outcome"])
        self.assertEqual([first_result], stage["evidence_refs"])
        self.assertEqual("First perspective completed", stage["result"]["summary"])
        self.assertEqual([first_result], stage["result"]["result_refs"])

        other = await self.begin("expert", two)
        self.assertEqual(
            "not_found_or_not_visible",
            self.code(await self.raw(other, "state.get", first_result)),
        )
        own_input = (await self.tool(other, "state.get", two))["record"]
        self.assertNotIn("FIRST_PERSPECTIVE_PRIVATE_HISTORY", json.dumps(own_input))
        self.assertNotIn("input_refs", own_input["domain"]["input"])
        no_summary = await self.raw(
            other, "task.reply", {"result": "blocked", "reason": "Missing evidence"}
        )
        self.assertEqual("invalid_record", self.code(no_summary))
        no_reason = await self.raw(
            other,
            "task.reply",
            {"result": "blocked", "output": {"summary": "Missing evidence"}},
        )
        self.assertEqual("invalid_arguments", self.code(no_reason))
        await self.mutate(
            other,
            "task.reply",
            {
                "result": "blocked",
                "reason": "Actual evidence unavailable",
                "output": {"summary": "Blocked pending actual evidence"},
            },
        )
        await self.finish(other)
        completed = await self.read(two)
        self.assertEqual("completed", completed["status"])
        self.assertEqual("blocked", completed["domain"]["outcome"])
        self.assertEqual("blocked", completed["domain"]["stage_results"][-1]["outcome"])
        await self.finish(coordinator)

    async def test_native_reference_checks_missing_and_unreadable_evidence(self):
        coordinator = await self.begin("coordinator")
        source = await self.source(coordinator)
        task = await self.task(coordinator, "section_writer", sources=[source])
        writer = await self.begin("section_writer", task)
        missing = {"material": "sources", "id": "not-a-record"}
        args = {
            "material": "results",
            "entry": {
                "domain": {
                    "task_ref": task,
                    "output": "claim",
                    "source_refs": [missing],
                }
            },
        }
        self.assertEqual(
            "invalid_reference", self.code(await self.raw(writer, "state.append", args))
        )
        principal = self.node.runtime.execution_principal(writer["execution_id"])
        restricted = replace(
            principal,
            permission_layers=principal.permission_layers
            + (
                {
                    "read": {"tasks": {"records": "bound_record"}, "results": {}},
                    "write": {"results": {"actions": ["append"]}},
                },
            ),
        )
        result = await self.node.state.call(
            "state.append",
            {
                "material": "results",
                "entry": {
                    "domain": {
                        "task_ref": task,
                        "output": "claim",
                        "source_refs": [source],
                    }
                },
            },
            restricted,
        )
        self.assertEqual("invalid_reference", result["error"]["code"])
        record = await self.result(writer, task, "Supported claim.[1]", [source])
        projected = await self.node.state.call("state.get", record, restricted)
        self.assertEqual([], projected["record"]["domain"]["source_refs"])
        await self.complete(writer, task, record, summary="Supported claim")
        await self.finish(writer)
        await self.finish(coordinator)

    async def test_controlled_no_evidence_branch_keeps_project_incomplete(self):
        coordinator = await self.begin("coordinator")
        campaign = await self.append(
            coordinator,
            "campaign",
            {"topic": "No sources", "description": "Do not fabricate evidence"},
        )
        queries = await self.execute(
            coordinator, "query_writer", output="missing topic", items=["missing topic"]
        )
        observation = await self.append(
            coordinator,
            "retrievals",
            {
                "query_result_ref": queries,
                "queries": ["missing topic"],
                "backend": "provided",
                "outcome": "empty",
                "source_refs": [],
                "note": "No matching supplied material",
            },
        )
        answer = await self.execute(
            coordinator,
            "expert",
            inputs=[observation],
            output="I cannot answer this question based on the available information.",
        )
        await self.mutate(
            coordinator,
            "state.set_status",
            {
                **campaign,
                "status": "no_evidence",
                "reason": "Actual empty evidence",
                "evidence_refs": [observation, answer],
            },
        )
        self.assertFalse((await self.node.runtime.status())["project_completed"])
        incomplete_article = await self.raw(
            coordinator,
            "state.append",
            {
                "material": "articles",
                "entry": {
                    "domain": {
                        "title": "unsupported",
                        "body": "unsupported",
                        "reference_refs": [],
                        "section_refs": [answer],
                        "limitations": "none",
                    }
                },
            },
        )
        self.assertEqual("invalid_record", self.code(incomplete_article))
        self.assertEqual([], self.node.store.list_records("articles"))

    async def test_failed_worker_restarts_only_after_confirmed_exit(self):
        coordinator = await self.begin("coordinator")
        task = await self.task(coordinator, "expert")
        first = await self.begin("expert", task)
        await self.finish(first, reason="failed", confirmed=False)
        with self.assertRaises(ResearchError):
            await self.node.runtime.prepare_execution(
                first["instance_id"], capabilities=CAPS
            )
        await self.finish(first, reason="failed", confirmed=True, seq=3)
        second = await self.begin("expert", task)
        self.assertEqual(first["instance_id"], second["instance_id"])
        self.assertNotEqual(first["execution_id"], second["execution_id"])
        self.assertEqual("pending", (await self.read(task))["status"])
        self.assertEqual([], self.node.store.list_records("results"))

    async def test_retrieval_error_and_recovery_use_native_observations(self):
        coordinator = await self.begin("coordinator")
        campaign = await self.append(
            coordinator,
            "campaign",
            {
                "topic": "Recover actual evidence",
                "description": "Do not replace error with absence",
            },
        )
        queries = await self.execute(
            coordinator, "query_writer", output="actual query", items=["actual query"]
        )
        with patch.dict(os.environ, {}, clear=True):
            failure = await self.raw(
                coordinator, "searxng_search", {"query": "actual query"}
            )
        self.assertEqual("search_unconfigured", self.code(failure))
        error = await self.append(
            coordinator,
            "retrievals",
            {
                "query_result_ref": queries,
                "queries": ["actual query"],
                "backend": "searxng",
                "outcome": "error",
                "source_refs": [],
                "note": "search_unconfigured",
            },
        )
        await self.mutate(
            coordinator,
            "state.set_status",
            {
                **campaign,
                "status": "blocked",
                "reason": "Endpoint needs configuration",
                "evidence_refs": [error],
            },
        )
        self.assertFalse((await self.node.runtime.status())["project_completed"])
        self.assertEqual("error", (await self.read(error))["domain"]["outcome"])
        source = await self.source(coordinator, "new-supplied-evidence")
        await self.mutate(
            coordinator,
            "state.set_status",
            {
                **campaign,
                "status": "running",
                "reason": "User supplied actual material",
            },
        )
        recovered = await self.append(
            coordinator,
            "retrievals",
            {
                "query_result_ref": queries,
                "queries": ["actual query"],
                "backend": "provided",
                "outcome": "success",
                "source_refs": [source],
                "note": "New actual source supplied",
            },
        )
        self.assertEqual(2, len(self.node.store.list_records("retrievals")))
        self.assertEqual("error", (await self.read(error))["domain"]["outcome"])
        self.assertEqual(
            [source], (await self.read(recovered))["domain"]["source_refs"]
        )
        self.assertEqual("running", (await self.read(campaign))["status"])

    async def test_search_is_only_external_io_and_distinguishes_empty_from_failure(
        self,
    ):
        coordinator = await self.begin("coordinator")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                "search_unconfigured",
                self.code(
                    await self.raw(coordinator, "searxng_search", {"query": "alpha"})
                ),
            )
        requests = []
        mode = "success"
        original = httpx.AsyncClient

        def handle(request):
            requests.append(request)
            if mode == "failure":
                return httpx.Response(503)
            if mode == "malformed":
                return httpx.Response(200, json={"results": "not a list"})
            return httpx.Response(
                200,
                json={
                    "results": (
                        []
                        if mode == "empty"
                        else [
                            {
                                "url": "https://example.org/paper",
                                "title": "" if mode == "untitled" else "Actual title",
                                "content": "Actual excerpt",
                            }
                        ]
                    )
                },
            )

        with patch.dict(
            os.environ,
            {
                "SEARXNG_URL": "https://search.example/search",
                "SEARXNG_API_KEY": "controlled-token",
            },
        ), patch(
            "httpx.AsyncClient",
            side_effect=lambda **kw: original(
                transport=httpx.MockTransport(handle), **kw
            ),
        ):
            result = await self.tool(
                coordinator, "searxng_search", {"query": "alpha", "max_results": 1}
            )
            self.assertEqual("success", result["outcome"])
            self.assertEqual("Actual excerpt", result["results"][0]["excerpt"])
            self.assertEqual("alpha", requests[0].url.params["q"])
            self.assertEqual("json", requests[0].url.params["format"])
            self.assertEqual(
                "Bearer controlled-token", requests[0].headers["authorization"]
            )
            mode = "untitled"
            untitled = await self.tool(
                coordinator, "searxng_search", {"query": "untitled"}
            )
            self.assertEqual("", untitled["results"][0]["title"])
            mode = "empty"
            self.assertEqual(
                "empty",
                (await self.tool(coordinator, "searxng_search", {"query": "empty"}))[
                    "outcome"
                ],
            )
            for mode in ("failure", "malformed"):
                self.assertEqual(
                    "search_unavailable",
                    self.code(
                        await self.raw(coordinator, "searxng_search", {"query": mode})
                    ),
                )
        for material in ("sources", "retrievals", "results", "tasks"):
            self.assertEqual([], self.node.store.list_records(material), material)
        source = await self.append(
            coordinator, "sources", {**result["results"][0], "origin": "searxng"}
        )
        self.assertEqual(
            "Actual excerpt", (await self.read(source))["domain"]["excerpt"]
        )
        untitled_ref = await self.append(
            coordinator, "sources", {**untitled["results"][0], "origin": "searxng"}
        )
        self.assertEqual("", (await self.read(untitled_ref))["domain"]["title"])


if __name__ == "__main__":
    unittest.main()
