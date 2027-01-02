"""Native Virtual Lab roles/state; controlled decisions are not scientific validation."""

from __future__ import annotations

import asyncio
import hashlib
import json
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
EXAMPLE = ROOT / "examples/virtual_lab"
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
    "conversation_messages": False,
    "end_on_tool": False,
    "model": "gpt-5.2",
}
CAPS["model_admission"] = {
    "model": CAPS["model"],
    "source": "test-backend",
    "selection": "pinned_backend",
}


class SourceFidelity(unittest.TestCase):
    def test_original_files_identities_and_scientific_fragments_are_unchanged(self):
        manifest = json.loads((EXAMPLE / "assets/provenance.json").read_text())
        self.assertEqual("8a3a4fd9ccc0cd297bd523751e03bc9527c91832", manifest["commit"])
        self.assertEqual("MIT", manifest["license"])
        self.assertEqual(9, len(manifest["files"]))
        for group in ("files", "rendered_prompts", "derived_assets"):
            for item in manifest[group]:
                name = item.get("local_path", item.get("path"))
                data = (EXAMPLE / name).read_bytes()
                self.assertEqual(item["sha256"], hashlib.sha256(data).hexdigest(), name)
                if "bytes" in item:
                    self.assertEqual(item["bytes"], len(data))
                if "modified" in item:
                    self.assertFalse(item["modified"])
        for entry in manifest["rendered_prompts"]:
            original = (EXAMPLE / entry["path"]).read_text()
            native = EXAMPLE / "prompts" / ("native_" + Path(entry["path"]).name)
            self.assertIn(original, native.read_text())


class VirtualLabNative(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory()
        self.nodes = []
        self.calls = 0
        self.node = await self.make_node()

    async def asyncTearDown(self):
        for node in self.nodes:
            await node.close()
        self.temp.cleanup()

    async def make_node(self, pubmed=False):
        destination = Path(self.temp.name) / ("lab-" + str(len(self.nodes)))
        shutil.copytree(
            EXAMPLE,
            destination,
            ignore=shutil.ignore_patterns(".cordate", "__pycache__", "*.pyc"),
        )
        project_path = destination / "agents.yaml"
        project = yaml.safe_load(project_path.read_text())
        project["deployment"]["defaults"]["model"] = CAPS["model"]
        project_path.write_text(yaml.safe_dump(project, sort_keys=False))
        if pubmed:
            role_path = destination / "characters/statistician.yaml"
            role = yaml.safe_load(role_path.read_text())
            role["tools"].append("pubmed_search")
            role_path.write_text(yaml.safe_dump(role, sort_keys=False))
        with patch(
            "cordate.extensions.importlib.metadata.entry_points", return_value=[]
        ):
            node = await Node(destination, auto_drive=False).start()
        self.nodes.append(node)
        for task in node._tasks:
            task.cancel()
        await asyncio.gather(*node._tasks, return_exceptions=True)
        node._tasks.clear()
        return node

    async def begin(self, role, task=None):
        await self.node.runtime.reconcile()
        instances = [
            item
            for item in self.node.runtime.list_instances()
            if item["role_id"] == role
            and item["status"] == "idle"
            and (task is None or item.get("task_ref") == task)
        ]
        self.assertEqual(1, len(instances), instances)
        spec = await self.node.runtime.prepare_execution(
            instances[0]["instance_id"], capabilities=CAPS
        )
        start = await self.node.runtime.report_execution(
            spec["execution_id"], {"kind": "starting", "report_seq": 0}
        )
        self.assertTrue(start["launch_allowed"], start)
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

    async def call(self, spec, tool, arguments):
        self.calls += 1
        return await self.node.invoke_execution_tool(
            spec["execution_id"], tool, arguments, "controlled-" + str(self.calls)
        )

    async def successful(self, spec, tool, arguments):
        reply = await self.call(spec, tool, arguments)
        self.assertEqual("completed", reply["status"], reply)
        return reply["result"]

    async def commit(self, spec, tool, arguments):
        reply = await self.successful(spec, tool, arguments)
        self.assertEqual("committed", reply["status"], reply)
        return reply

    async def append(self, spec, material, domain):
        result = await self.commit(
            spec,
            "state.append",
            {"material": material, "entry": {"record_type": "item", "domain": domain}},
        )
        return {"material": material, "id": result["result"]["record_ids"][0]}

    async def done(self, spec, ref, evidence=()):
        return await self.commit(
            spec,
            "state.set_status",
            {**ref, "status": "done", "evidence_refs": list(evidence)},
        )

    async def reply(self, spec, task, turn, *, reason="Completed"):
        return await self.commit(
            spec,
            "task.reply",
            {
                "result": "done",
                "output": {"turn": turn},
                "reason": reason,
                "evidence_refs": [turn],
            },
        )

    async def read(self, spec, ref):
        return (await self.successful(spec, "state.get", ref))["record"]

    async def admin_rows(self, material):
        return (
            await self.node.state.call(
                "state.query", {"material": material}, self.node.operator()
            )
        )["items"]

    async def meeting(
        self, coordinator, key="study/0", summary_refs=(), definition=None
    ):
        return await self.append(
            coordinator,
            "meetings",
            {
                "run_key": key,
                "meeting_id": key.split("/")[0],
                "definition": definition
                or {"agenda": "Compare two proposed experiments.", "type": "team"},
                "source_summary_refs": list(summary_refs),
            },
        )

    async def turn_task(
        self,
        coordinator,
        meeting,
        role="statistician",
        index=0,
        stage="member",
        context=(),
        context_refs=(),
        run_key="study/0",
        pubmed=False,
    ):
        rule = {
            "principal_investigator": "principal_investigator_turn",
            "scientific_critic": "scientific_critic_turn",
            "statistician": "statistician_turn",
            "signal_scientist": "signal_scientist_turn",
        }[role]
        receipt = await self.commit(
            coordinator,
            "task.delegate",
            {
                "rule": rule,
                "fields": {
                    "input": {
                        "meeting_ref": meeting,
                        "run_key": run_key,
                        "turn_index": index,
                        "stage": stage,
                        "instruction": "Perform the configured scientific stage.",
                        "agenda": "Compare two proposed experiments; do not invent observations.",
                        "questions": ["Which controls?"],
                        "rules": ["Separate evidence and assumptions."],
                        "context": list(context),
                        "context_refs": list(context_refs),
                        "pubmed_allowed": pubmed,
                    }
                },
            },
        )
        return {"material": "tasks", "id": receipt["result"]["record_ids"][0]}

    async def respond(self, role, task, text, source_refs=()):
        spec = await self.begin(role, task)
        visible = await self.read(spec, task)
        self.assertEqual(role, visible["domain"]["assignee"])
        turn = await self.append(
            spec,
            "turns",
            {"task_ref": task, "response": text, "source_refs": list(source_refs)},
        )
        await self.reply(spec, task, turn)
        await self.finish(spec)
        return turn

    async def summarize(self, coordinator, meeting, last_turn, sources=()):
        summary = await self.append(
            coordinator,
            "summaries",
            {
                "meeting_ref": meeting,
                "source_turn_ref": last_turn,
                "source_summary_refs": list(sources),
                "scientific_status": "discussion_output_not_validated_fact",
            },
        )
        await self.done(coordinator, meeting, [summary])
        return summary

    def assert_denied(self, result):
        if result["status"] == "completed":
            result = result["result"]
        self.assertIn(result["status"], ("rejected", "failed"), result)
        self.assertIn(
            result["error"]["code"],
            (
                "permission_denied",
                "not_found_or_not_visible",
                "invalid_reference",
                "invalid_record",
                "tool_forbidden",
            ),
        )

    async def test_native_configuration_loads_without_extension_or_message_adapter(
        self,
    ):
        self.assertEqual([], self.node.runtime.extensions)
        self.assertEqual([], self.node.config.deployment.get("extensions", []))
        self.assertNotIn("policy", self.node.config.characters)
        self.assertNotIn("lab_definition", self.node.config.states)
        self.assertFalse((EXAMPLE / "tools/scripts/virtual_lab.py").exists())
        self.assertNotIn("goal", self.node.config.states)
        self.assertNotIn("turn_tasks", self.node.config.states)
        self.assertEqual({}, self.node.config.triggers)
        self.assertEqual(
            {
                "tasks", "meetings", "turns", "sources", "retrievals",
                "summaries", "lab_status", "user_messages",
            },
            set(self.node.config.states),
        )
        self.assertEqual(
            [
                "principal_investigator_turn",
                "scientific_critic_turn",
                "statistician_turn",
                "signal_scientist_turn",
            ],
            list(self.node.config.tasks["types"]),
        )
        self.assertIsNone(self.node.state.goal_material)
        self.assertIsNone(self.node.state.goal_phase())
        coordinator = await self.begin("coordinator")
        self.assertNotIn("input_messages", coordinator)
        self.assertIn("assets/lab.json", coordinator["prompt"])
        meeting = await self.meeting(coordinator)
        task = await self.turn_task(coordinator, meeting)
        scientist = await self.begin("statistician", task)
        self.assertNotIn("input_messages", scientist)
        self.assertNotIn("pubmed_search", {tool["id"] for tool in scientist["tools"]})
        self.assertIn(
            (EXAMPLE / "prompts/statistician.md").read_text(), scientist["system_prompt"]
        )
        # A bound participant cannot finish without the declared turn result.
        missing = await self.call(scientist, "task.reply", {"result": "done"})
        self.assert_denied(missing)
        wrong_result = await self.call(
            scientist,
            "task.reply",
            {
                "result": "done",
                "output": {"turn": task},
                "evidence_refs": [task],
            },
        )
        self.assert_denied(wrong_result)
        self.assertEqual("pending", (await self.read(coordinator, task))["status"])
        await self.finish(scientist)
        await self.finish(coordinator)

    async def test_default_scientific_meetings_merge_and_dependencies_use_native_records(
        self,
    ):
        coordinator = await self.begin("coordinator")
        settings = json.loads((EXAMPLE / "assets/lab.json").read_text())
        study, analysis = settings["meetings"]
        summaries = []
        count = 0
        for repeat in range(study["repeats"]):
            key = study["id"] + "/" + str(repeat)
            meeting = await self.meeting(coordinator, key, definition=study)
            context, previous = [], []
            plan = [(study["lead"], "lead_initial")]
            plan += [(role, "member") for role in study["members"]]
            plan += [(study["lead"], "lead_final")]
            for index, (role, stage) in enumerate(plan):
                task = await self.turn_task(
                    coordinator, meeting, role, index, stage, context, previous, key
                )
                turn = await self.respond(
                    role, task, f"run-{repeat}: scientific {stage} response {index}"
                )
                record = await self.read(coordinator, turn)
                self.assertEqual(role, record["author"]["role_id"])
                self.assertEqual(task, record["domain"]["task_ref"])
                context.append(role + ": " + record["domain"]["response"])
                previous.append(turn)
                count += 1
            summaries.append(await self.summarize(coordinator, meeting, previous[-1]))
        merge_context = []
        for summary in summaries:
            item = await self.read(coordinator, summary)
            final_turn = await self.read(coordinator, item["domain"]["source_turn_ref"])
            merge_context.append(final_turn["domain"]["response"])
        self.assertTrue(all("lead_final" in text for text in merge_context))
        merge = await self.meeting(coordinator, "study_design/merge", summaries)
        task = await self.turn_task(
            coordinator,
            merge,
            study["lead"],
            0,
            "merge",
            merge_context,
            summaries,
            "study_design/merge",
        )
        merged_turn = await self.respond(
            study["lead"], task, "Merged recommendation with attributed components."
        )
        merged = await self.summarize(coordinator, merge, merged_turn, summaries)
        count += 1
        next_meeting = await self.meeting(
            coordinator, "analysis_plan/0", [merged], analysis
        )
        context, refs = ["Merged recommendation with attributed components."], [merged]
        for index, (role, stage) in enumerate(
            [
                (analysis["member"], "individual_start"),
                ("scientific_critic", "critic"),
                (analysis["member"], "revision"),
            ]
        ):
            task = await self.turn_task(
                coordinator,
                next_meeting,
                role,
                index,
                stage,
                context,
                refs,
                "analysis_plan/0",
            )
            last = await self.respond(role, task, "Analysis plan " + stage)
            context.append("Analysis plan " + stage)
            refs.append(last)
            count += 1
        analysis_summary = await self.summarize(
            coordinator, next_meeting, last, [merged]
        )
        self.assertEqual(14, count)
        self.assertEqual(14, len(await self.admin_rows("turns")))
        status = await self.append(
            coordinator,
            "lab_status",
            {
                "outcome": "completed",
                "summary_refs": [merged, analysis_summary],
                "meaning": "Discussions complete; experimental claims remain unvalidated.",
            },
        )
        await self.node.runtime.reconcile()
        self.assertTrue((await self.node.runtime.status())["project_completed"])
        self.assertTrue(status["id"])
        await self.finish(coordinator)

    async def test_independent_repetitions_and_source_context_are_not_readable_by_participants(
        self,
    ):
        coordinator = await self.begin("coordinator")
        meeting_a = await self.meeting(coordinator, "study/0")
        task_a = await self.turn_task(
            coordinator, meeting_a, context=["SECRET_REPEAT_A"]
        )
        turn_a = await self.respond("statistician", task_a, "SECRET_RESPONSE_A")
        summary_a = await self.summarize(coordinator, meeting_a, turn_a)
        meeting_b = await self.meeting(coordinator, "study/1")
        task_b = await self.turn_task(
            coordinator,
            meeting_b,
            context=["Only supplied background B"],
            run_key="study/1",
        )
        actor = await self.begin("statistician", task_b)
        self.assertIn("Only supplied background B", actor["prompt"])
        self.assertNotIn(meeting_b["id"], json.dumps(actor))
        visible = await self.read(actor, task_b)
        self.assertEqual(
            ["Only supplied background B"], visible["domain"]["input"]["context"]
        )
        self.assertNotIn("meeting_ref", visible["domain"]["input"])
        self.assertNotIn("context_refs", visible["domain"]["input"])
        self.assertNotIn(meeting_b["id"], json.dumps(visible))
        self.assertNotIn("SECRET", json.dumps(actor))
        for ref in (task_a, turn_a, summary_a, meeting_a):
            self.assert_denied(await self.call(actor, "state.get", ref))
        tasks = await self.successful(actor, "state.query", {"material": "tasks"})
        self.assertEqual([task_b["id"]], [row["id"] for row in tasks["items"]])
        own = await self.successful(actor, "state.query", {"material": "turns"})
        self.assertEqual([], own["items"])
        self.assert_denied(
            await self.call(
                actor, "state.get", {**task_b, "fields": ["domain.input.context_refs"]}
            )
        )
        self.assert_denied(
            await self.call(actor, "state.set_status", {**task_a, "status": "done"})
        )
        self.assert_denied(
            await self.call(
                actor,
                "state.append",
                {
                    "material": "turns",
                    "entry": {
                        "domain": {
                            "task_ref": task_a,
                            "response": "Forged turn",
                            "source_refs": [],
                        }
                    },
                },
            )
        )
        await self.finish(actor)
        await self.finish(coordinator)

    async def test_role_can_reference_only_current_task_and_own_evidence(self):
        coordinator = await self.begin("coordinator")
        meeting = await self.meeting(coordinator)
        first_task = await self.turn_task(coordinator, meeting, "signal_scientist")
        first = await self.begin("signal_scientist", first_task)
        source = await self.append(
            first,
            "sources",
            {"task_ref": first_task, "title": "Real provided source", "url": "provided:test", "excerpt": "Observed evidence for the first meeting", "excerpt_kind": "provided_excerpt"},
        )
        first_turn = await self.append(
            first,
            "turns",
            {
                "task_ref": first_task,
                "response": "First response",
                "source_refs": [source],
            },
        )
        await self.reply(first, first_task, first_turn)
        await self.finish(first)
        task = await self.turn_task(
            coordinator,
            meeting,
            "statistician",
            1,
            context=["Supplied evidence excerpt"],
            context_refs=[source],
        )
        second = await self.begin("statistician", task)
        record = await self.read(second, task)
        self.assertEqual(
            ["Supplied evidence excerpt"], record["domain"]["input"]["context"]
        )
        self.assertNotIn("context_refs", record["domain"]["input"])
        self.assertNotIn(source["id"], json.dumps(record))
        self.assert_denied(await self.call(second, "state.get", source))
        self.assert_denied(
            await self.call(
                second,
                "state.append",
                {
                    "material": "turns",
                    "entry": {
                        "domain": {
                            "task_ref": task,
                            "response": "Unjustified evidence link",
                            "source_refs": [source],
                        }
                    },
                },
            )
        )
        await self.finish(second)
        await self.finish(coordinator)

    async def test_only_coordinator_can_record_completion_and_summary_refs_are_native(
        self,
    ):
        coordinator = await self.begin("coordinator")
        meeting = await self.meeting(coordinator)
        task = await self.turn_task(coordinator, meeting)
        scientist = await self.begin("statistician", task)
        self.assert_denied(
            await self.call(
                scientist,
                "state.append",
                {
                    "material": "lab_status",
                    "entry": {
                        "domain": {
                            "outcome": "completed",
                            "summary_refs": [],
                            "meaning": "Forged completion",
                        }
                    },
                },
            )
        )
        bad = await self.successful(
            coordinator,
            "state.append",
            {
                "material": "summaries",
                "entry": {
                    "domain": {
                        "meeting_ref": meeting,
                        "source_turn_ref": {"material": "turns", "id": "absent"},
                        "source_summary_refs": [],
                        "scientific_status": "discussion_output_not_validated_fact",
                    }
                },
            },
        )
        self.assertEqual("rejected", bad["status"])
        self.assertFalse((await self.node.runtime.status())["project_completed"])
        await self.finish(scientist)
        await self.finish(coordinator)

    async def test_failed_worker_requires_confirmed_exit_then_restarts_same_pending_task(
        self,
    ):
        coordinator = await self.begin("coordinator")
        meeting = await self.meeting(coordinator)
        task = await self.turn_task(coordinator, meeting)
        first = await self.begin("statistician", task)
        await self.finish(first, reason="failed", confirmed=False)
        with self.assertRaises(ResearchError):
            await self.node.runtime.prepare_execution(
                first["instance_id"], capabilities=CAPS
            )
        await self.finish(first, reason="failed", confirmed=True, seq=3)
        second = await self.begin("statistician", task)
        self.assertNotEqual(first["execution_id"], second["execution_id"])
        self.assertEqual(first["instance_id"], second["instance_id"])
        self.assertEqual("pending", (await self.read(second, task))["status"])
        self.assertEqual([], await self.admin_rows("turns"))
        await self.finish(second, reason="failed")
        third = await self.begin("statistician", task)
        self.assertEqual(task, third["task_ref"])
        await self.finish(third)
        await self.finish(coordinator)

    async def test_committed_response_remains_available_for_same_task_next_round(self):
        coordinator = await self.begin("coordinator")
        meeting = await self.meeting(coordinator)
        task = await self.turn_task(coordinator, meeting)
        first = await self.begin("statistician", task)
        turn = await self.append(
            first,
            "turns",
            {
                "task_ref": task,
                "response": "A committed result before worker failure.",
                "source_refs": [],
            },
        )
        await self.finish(first, reason="failed")
        second = await self.begin("statistician", task)
        page = await self.successful(
            second,
            "state.query",
            {"material": "turns", "filter": {"domain.task_ref": {"eq": task}}},
        )
        self.assertEqual([turn["id"]], [row["id"] for row in page["items"]])
        await self.reply(second, task, turn)
        await self.finish(second)
        self.assertEqual(1, len(await self.admin_rows("turns")))
        await self.finish(coordinator)

    async def test_pubmed_tool_returns_structured_evidence_and_does_not_manage_state(
        self,
    ):
        self.node = await self.make_node(pubmed=True)
        coordinator = await self.begin("coordinator")
        meeting = await self.meeting(coordinator)
        task = await self.turn_task(coordinator, meeting, pubmed=True)
        scientist = await self.begin("statistician", task)
        requested = []

        def handler(request):
            requested.append(request)
            if request.url.path.endswith("esearch.fcgi"):
                self.assertEqual("pmc", request.url.params["db"])
                return httpx.Response(200, json={"esearchresult": {"idlist": ["123"]}})
            return httpx.Response(
                200,
                json=[
                    {
                        "documents": [
                            {
                                "passages": [
                                    {
                                        "infons": {"section_type": "TITLE"},
                                        "text": "A controlled article",
                                    },
                                    {
                                        "infons": {
                                            "section_type": "ABSTRACT",
                                            "type": "abstract",
                                        },
                                        "text": "Observed in this source.",
                                    },
                                    {
                                        "infons": {
                                            "section_type": "METHODS",
                                            "type": "paragraph",
                                        },
                                        "text": "Methods paragraph.",
                                    },
                                ]
                            }
                        ]
                    }
                ],
            )

        factory = httpx.AsyncClient
        with patch.object(
            httpx,
            "AsyncClient",
            side_effect=lambda **kw: factory(
                transport=httpx.MockTransport(handler), **kw
            ),
        ):
            evidence = await self.successful(
                scientist,
                "pubmed_search",
                {"query": "signal detection", "num_articles": 1, "abstract_only": True},
            )
        self.assertEqual(2, len(requested))
        self.assertEqual("123", evidence["articles"][0]["pmcid"])
        self.assertEqual("Observed in this source.", evidence["articles"][0]["text"])
        self.assertEqual([], await self.admin_rows("sources"))
        article = evidence["articles"][0]
        source = await self.append(scientist, "sources", {
            "task_ref": task, "title": article["title"], "url": article["url"],
            "pmcid": article["pmcid"], "excerpt": article["text"], "excerpt_kind": "abstract",
        })
        retrieval = await self.append(scientist, "retrievals", {
            "task_ref": task, "query": evidence["query"],
            "outcome": "results", "source_refs": [source],
        })
        self.assertEqual([source], (await self.read(coordinator, retrieval))["domain"]["source_refs"])
        turn = await self.append(
            scientist,
            "turns",
            {
                "task_ref": task,
                "response": "The article is evidence, not proof of the proposal.",
                "source_refs": [source],
            },
        )
        await self.reply(scientist, task, turn)
        await self.finish(scientist)
        self.assertEqual(
            source, (await self.read(coordinator, turn))["domain"]["source_refs"][0]
        )
        await self.finish(coordinator)

    async def test_empty_retrieval_is_distinct_from_http_failure(self):
        self.node = await self.make_node(pubmed=True)
        coordinator = await self.begin("coordinator")
        meeting = await self.meeting(coordinator)
        task = await self.turn_task(coordinator, meeting, pubmed=True)
        scientist = await self.begin("statistician", task)
        factory = httpx.AsyncClient
        for status in (200, 503):

            def handler(request):
                return httpx.Response(status, json={"esearchresult": {"idlist": []}})

            with patch.object(
                httpx,
                "AsyncClient",
                side_effect=lambda **kw: factory(
                    transport=httpx.MockTransport(handler), **kw
                ),
            ):
                response = await self.call(
                    scientist,
                    "pubmed_search",
                    {"query": "empty query", "num_articles": 1},
                )
            if status == 200:
                self.assertEqual("completed", response["status"], response)
                self.assertEqual([], response["result"]["articles"])
            else:
                self.assertEqual("failed", response["status"], response)
                self.assertEqual("virtual_lab_pubmed", response["error"]["code"])
        self.assertEqual([], await self.admin_rows("sources"))
        await self.finish(scientist)
        await self.finish(coordinator)


if __name__ == "__main__":
    unittest.main()
