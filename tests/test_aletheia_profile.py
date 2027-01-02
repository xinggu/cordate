"""Exercise the Aletheia case with real, scoped execution grants and controlled outputs."""

import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import yaml
import unittest
from unittest.mock import patch

import httpx

import phase_driver
from cordate.app import Node
from cordate.scaffold import initialize_project


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/aletheia"
MODEL = "controlled-model"
CAPS = {
    "available": True, "tools": True, "context_isolation": True, "separate_system_prompt": True,
    "usage_tokens": True, "usage_time": True, "model": MODEL,
    "model_admission": {"model": MODEL, "source": "test-backend", "selection": "pinned_backend"},
}


class AletheiaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / "project"
        initialize_project(root, template="aletheia", model=MODEL)
        self.node = await Node(root, auto_drive=False).start()
        self.addAsyncCleanup(self.node.close)
        for timer in self.node._tasks:
            timer.cancel()
        await asyncio.gather(*self.node._tasks, return_exceptions=True)
        self.node._tasks.clear()
        self.seq = 0
        self.coordinator = await self.begin("coordinator")
        self.statement = yaml.safe_load((EXAMPLE / "project.yaml").read_text())["problem"]
        self.max_attempts = json.loads((EXAMPLE / "assets/limits.json").read_text())["max_attempts"]
        self.problem = await self.append(self.coordinator, "problems", {
            "statement": self.statement, "max_attempts": self.max_attempts,
        })

    async def begin(self, role, ref=None):
        await phase_driver.enter(self.node, role=role)
        runtime = self.node.runtime
        await runtime.reconcile()
        instance, = [i for i in runtime.list_instances() if i["role_id"] == role
                     and i["status"] == "idle" and i.get("task_ref") == ref]
        spec = await runtime.prepare_execution(instance["instance_id"], capabilities=CAPS)
        execution = spec["execution_id"]
        launch = await runtime.report_execution(execution, {"kind": "starting", "report_seq": 0})
        self.assertTrue(launch["launch_allowed"])
        await runtime.report_execution(execution, {"kind": "started", "report_seq": 1, "handle": execution})
        self.assertEqual("new", spec["session"]["action"])
        return spec

    async def end(self, spec, reason="completed"):
        await self.node.runtime.report_execution(spec["execution_id"], {
            "kind": "finished", "report_seq": 2, "reason": reason, "ended_confirmed": True,
            "usage": {"tokens": 10, "execution_seconds": 0.01},
        })

    async def tool(self, spec, name, args, *, deny=False):
        self.seq += 1
        res = await self.node.invoke_execution_tool(spec["execution_id"], name, args, str(self.seq))
        if deny:
            self.assertTrue(res["status"] == "failed" or res["result"].get("status") == "rejected", res)
            return res.get("error") or res["result"]["error"]
        self.assertEqual("completed", res["status"], res)
        self.assertNotEqual("rejected", res["result"].get("status"), res)
        return res["result"]

    async def append(self, spec, material, domain, *, deny=False):
        res = await self.tool(spec, "state.append", {"material": material, "entry": {"domain": domain}}, deny=deny)
        if deny:
            return res
        self.assertEqual("committed", res["status"], res)
        return {"material": material, "id": res["result"]["record_ids"][0]}

    async def status(self, spec, ref, status, evidence, *, deny=False, reason="controlled finding"):
        return await self.tool(spec, "state.set_status", {
            **ref, "status": status, "reason": reason, "evidence_refs": evidence,
        }, deny=deny)

    async def work(self, attempt=1, stage="generate", **details):
        rule = "revise" if stage == "revise" else "generate"
        result = await self.tool(
            self.coordinator,
            "task.delegate",
            {
                "rule": rule,
                "fields": {
                    "input": {
                        "stage": rule,
                        "problem_ref": self.problem,
                        "statement": self.statement,
                        "attempt": attempt,
                        **details,
                    }
                },
            },
        )
        self.assertEqual("committed", result["status"], result)
        return {"material": "tasks", "id": result["result"]["record_ids"][0]}

    async def propose(self, worker, work, solution):
        candidate = await self.append(worker, "candidates", {
            "work_ref": work, "statement": self.statement, "solution": solution,
        })
        await self.tool(worker, "task.reply", {
            "result": "done",
            "reason": "Candidate submitted for independent verification",
            "output": {"candidate_ref": candidate},
            "evidence_refs": [candidate],
        })
        await self.end(worker)
        return candidate

    async def check(self, candidate, verdict):
        candidate_record = (await self.tool(self.coordinator, "state.get", candidate))["record"]
        result = await self.tool(
            self.coordinator,
            "task.delegate",
            {
                "rule": "verify",
                "fields": {
                    "input": {
                        "candidate_ref": candidate,
                        "problem_ref": self.problem,
                        "statement": self.statement,
                        "solution": candidate_record["domain"]["solution"],
                    }
                },
            },
        )
        self.assertEqual("committed", result["status"], result)
        verify_task = {"material": "tasks", "id": result["result"]["record_ids"][0]}
        verifier = await self.begin("verifier", verify_task)
        self.assertNotIn("PREVIOUS_REVIEW_MARKER", verifier["prompt"])
        candidate_read = (await self.tool(verifier, "state.get", candidate))["record"]
        self.assertNotIn("work_ref", candidate_read.get("domain", {}))
        self.assertNotIn("solution", candidate_read.get("domain", {}))
        bound_tasks = (await self.tool(verifier, "state.query", {"material": "tasks"}))["items"]
        self.assertEqual([verify_task["id"]], [row["id"] for row in bound_tasks])
        await self.status(verifier, candidate, verdict, [], deny=True)
        await self.append(verifier, "reviews", {"candidate_ref": candidate, "verdict": verdict}, deny=True)
        report = await self.append(verifier, "reviews", {
            "candidate_ref": candidate, "verdict": verdict, "findings": "PREVIOUS_REVIEW_MARKER",
        })
        await self.status(verifier, candidate, verdict, [report])
        await self.tool(verifier, "task.reply", {
            "result": verdict,
            "reason": "Independent verification completed",
            "output": {"review_ref": report},
            "evidence_refs": [report],
        })
        await self.end(verifier)
        await self.node.runtime.reconcile()
        completed = self.node.store.get_record("tasks", verify_task["id"])
        self.assertEqual("completed", completed["status"])
        self.assertEqual(verdict, completed["domain"]["outcome"])
        return report

    async def close_problem(self, result):
        await self.status(self.coordinator, self.problem, "finished", [], deny=True)
        await self.status(self.coordinator, self.problem, "finished", [result],
                          reason="solved" if result["material"]=="solutions" else "exhausted")
        await self.end(self.coordinator)
        await self.node.runtime.reconcile()
        self.assertTrue((await self.node.runtime.status())["project_completed"])

    async def test_minor_revision_critical_restart_then_accept(self):
        work = await self.work()
        producer = await self.begin("generator", work)
        denied = await self.tool(producer, "task.reply", {"result": "done"}, deny=True)
        self.assertIn(denied["code"], {"invalid_arguments", "invalid_record"})
        first = await self.propose(producer, work, "FIRST_CANDIDATE")
        minor = await self.check(first, "minor_fixes")
        await self.append(self.coordinator, "solutions", {
            "problem_ref": self.problem, "candidate_ref": first, "review_ref": minor,
        }, deny=True)
        revision = await self.work(2, "revise", previous_ref=first, review_ref=minor,
                                   previous_text="FIRST_CANDIDATE", feedback="PREVIOUS_REVIEW_MARKER")
        reviser = await self.begin("reviser", revision)
        self.assertIn("PREVIOUS_REVIEW_MARKER", reviser["prompt"])
        await self.tool(reviser, "state.get", first, deny=True)
        second = await self.propose(reviser, revision, "SECOND_CANDIDATE")
        critical = await self.check(second, "critically_flawed")
        restart = await self.work(3, previous_ref=second, review_ref=critical)
        fresh = await self.begin("generator", restart)
        for hidden in ("PREVIOUS_REVIEW_MARKER", "SECOND_CANDIDATE"):
            self.assertNotIn(hidden, fresh["prompt"])
        await self.tool(fresh, "state.get", second, deny=True)
        third = await self.propose(fresh, restart, "A controlled final answer")
        accepted = await self.check(third, "correct")
        solution = await self.append(self.coordinator, "solutions", {
            "problem_ref": self.problem, "candidate_ref": third, "review_ref": accepted,
        })
        await self.close_problem(solution)
        self.assertEqual(3, len(self.node.store.list_records("candidates")))

    async def test_exhaustion_and_failed_worker_recovery(self):
        previous = {}
        for attempt in range(1, self.max_attempts + 1):
            work = await self.work(attempt, **previous)
            worker = await self.begin("generator", work)
            if attempt == 1:
                await self.end(worker, "failed")
                retry = await self.begin("generator", work)
                self.assertEqual(worker["instance_id"], retry["instance_id"])
                worker = retry
            candidate = await self.propose(worker, work, "Only finite examples were checked")
            report = await self.check(candidate, "critically_flawed")
            previous = {"previous_ref": candidate, "review_ref": report}
        await self.append(self.coordinator, "solutions", {
            "problem_ref": self.problem, "candidate_ref": candidate, "review_ref": report,
        }, deny=True)
        result = await self.append(self.coordinator, "unresolved", {
            "problem_ref": self.problem, "candidate_ref": candidate,
            "review_ref": report, "gap": "There is no general argument",
        })
        await self.close_problem(result)
        self.assertEqual([], self.node.store.list_records("solutions"))

    async def test_versioned_paper_tool_preserves_equations_and_distinguishes_missing_html(self):
        work = await self.work()
        worker = await self.begin("generator", work)
        paper = {"paper_id": "2602.10177v3"}
        html = '<article><p>Theorem 2: <math alttext="x^2"><mi>x</mi></math></p><p>' + "A" * 12100 + '</p></article>'
        client = httpx.AsyncClient

        def serve(request):
            if request.url.path == "/html/2602.10177v3":
                return httpx.Response(200, text=html, headers={"content-type": "text/html"})
            return httpx.Response(404)

        with patch("httpx.AsyncClient", side_effect=lambda **kw: client(transport=httpx.MockTransport(serve), **kw)):
            first = await self.tool(worker, "read_arxiv", paper)
            self.assertIn("$x^2$", first["text"])
            self.assertFalse(first["complete"])
            second = await self.tool(worker, "read_arxiv", {**paper, "offset": first["next_offset"]})
            self.assertTrue(second["complete"])
            self.assertEqual("A" * 12100, (first["text"] + second["text"]).splitlines()[-1])
            absent = await self.tool(worker, "read_arxiv", {"paper_id": "2602.10177v2"}, deny=True)
            self.assertEqual("paper_unavailable", absent["code"])
            invalid = await self.tool(worker, "read_arxiv", {"paper_id": "2602.10177"}, deny=True)
            self.assertEqual("invalid_paper_id", invalid["code"])

    def test_public_prompt_is_exact_and_archive_is_outside_role_contexts(self):
        manifest = json.loads((EXAMPLE / "assets/provenance.json").read_text())
        entries = manifest["prompt_excerpts"]
        self.assertEqual(41, len(entries))
        self.assertEqual(22, len({e["path"] for e in entries}))
        self.assertEqual(32, len({e["saved_as"] for e in entries}))
        for entry in entries:
            body = (EXAMPLE / entry["saved_as"]).read_bytes()
            self.assertEqual(entry["end_byte"] - entry["start_byte"], len(body))
            self.assertEqual(entry["sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual((EXAMPLE / "assets/upstream/prompts/ACGKMP-1.md").read_bytes(),
                         self.statement.encode("utf-8"))
        self.assertIn(self.statement, self.coordinator["prompt"])
        for group in self.node.config.groups:
            effective = self.node.config.resolve(group)
            self.assertFalse(any("/upstream/" in a for a in effective["required_assets"] + effective["reference_assets"]))
        self.assertNotIn("goal", self.node.config.states)
        self.assertNotIn("work", self.node.config.states)
        self.assertIn("tasks", self.node.config.states)
        self.assertEqual({}, self.node.config.triggers)
