"""Native Danus/Pharos research protocols, exercised through real runtime tools.

Controlled executor lifecycle events are not model inference or mathematical proof.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import httpx
import yaml

import phase_driver
from cordate.app import Node
from cordate.errors import ResearchError

ROOT = Path(__file__).resolve().parents[1]
CAPS = {
    "available": True,
    "native_goal": False,
    "reasoning_effort": True,
    "reasoning_efforts": ["high", "xhigh", "max", "ultra"],
    "resume_session": True,
    "context_isolation": True,
    "tools": True,
    "usage_tokens": True,
    "usage_time": True,
    "hard_token_limit": False,
    "hard_time_limit": False,
    "separate_system_prompt": True,
    "end_on_tool": False,
    "model": "test-model",
}
CAPS["model_admission"] = {
    "model": CAPS["model"],
    "source": "test-backend",
    "selection": "pinned_backend",
}


class NativeFactGraphProfiles(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory()
        self.nodes = []
        self.counter = 0

    async def asyncTearDown(self):
        for node in self.nodes:
            await node.close()
        self.temp.cleanup()

    async def node(self, name="danus", node_id=None):
        path = Path(self.temp.name) / (name + str(len(self.nodes)))
        shutil.copytree(
            ROOT / "examples" / name,
            path,
            ignore=shutil.ignore_patterns(".cordate", "__pycache__"),
        )
        project = yaml.safe_load((path / "agents.yaml").read_text())
        project["deployment"]["defaults"]["model"] = "test-model"
        if name != "danus":
            for policy in project.get("model_policies", {}).values():
                policy["allowed_model_ids"] = ["test-model"]
        if node_id:
            project["deployment"]["node_id"] = node_id
        (path / "agents.yaml").write_text(yaml.safe_dump(project, sort_keys=False))
        topic = yaml.safe_load((path / "project.yaml").read_text())
        topic["problem"] = "Prove the configured theorem ALPHA-actual-project.\n"
        (path / "project.yaml").write_text(yaml.safe_dump(topic))
        node = await Node(path, auto_drive=False).start()
        self.nodes.append(node)
        return node

    async def begin(self, node, role, instance=None):
        await phase_driver.enter(node, role=role)
        await node.runtime.reconcile()
        if instance is None:
            instance = next(
                i
                for i in node.runtime.list_instances()
                if i["role_id"] == role and i["status"] == "idle"
            )
        iid = instance if isinstance(instance, str) else instance["instance_id"]
        model = node.config.resolve(node.runtime._instance(iid)["group_id"])["model"]
        caps = {**CAPS, "model": model, "model_admission": {**CAPS["model_admission"], "model": model}}
        spec = await node.runtime.prepare_execution(iid, capabilities=caps)
        start = await node.runtime.report_execution(
            spec["execution_id"], {"kind": "starting", "report_seq": 0}
        )
        self.assertTrue(start["launch_allowed"], start)
        await node.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "started",
                "report_seq": 1,
                "handle": "controlled:" + spec["execution_id"],
            },
        )
        return spec

    async def finish(self, node, spec, *, reason="completed", confirmed=True, seq=2):
        return await node.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "finished",
                "report_seq": seq,
                "reason": reason,
                "ended_confirmed": confirmed,
                "usage": {"tokens": 10, "execution_seconds": 0.01},
            },
        )

    async def raw(self, node, spec, tool, args):
        self.counter += 1
        return await node.tools.invoke(
            tool,
            args,
            node.runtime.execution_principal(spec["execution_id"]),
            "controlled-call-" + str(self.counter),
            toolset=node.runtime.execution_toolset(spec["execution_id"]),
        )

    async def invoke(self, node, spec, tool, args):
        result = await self.raw(node, spec, tool, args)
        self.assertEqual("completed", result["status"], result)
        return result["result"]

    async def commit(self, node, spec, tool, args):
        result = await self.invoke(node, spec, tool, args)
        self.assertEqual("committed", result["status"], result)
        return result

    def ref(self, material, receipt):
        return {"material": material, "id": receipt["result"]["record_ids"][0]}

    def error_code(self, result):
        if result["status"] == "completed":
            result = result["result"]
        self.assertIn(result["status"], ("failed", "rejected"), result)
        return result["error"]["code"]

    async def read(self, node, ref):
        return (await node.state.call("state.get", ref, node.operator()))["record"]

    def entry(self, statement="Controlled lemma", predecessors=None):
        return {
            "record_type": "node",
            "domain": {
                "statement": statement,
                "proof": "A complete written argument for this controlled test.",
                "predecessors": predecessors or [],
            },
        }

    async def propose(self, node, worker, *, entry=None, change=None, resubmits=None, target_material="facts"):
        requested = change or {"action": "append", "entry": entry or self.entry()}
        if node.config.states[target_material].get("proposal"):
            if requested["action"] == "append":
                args = {"material":target_material, "entry":requested["entry"]}
                if resubmits:
                    args.update(id=resubmits["id"], expected_revision=(await self.read(node, resubmits))["proposal_revision"])
                return self.ref(target_material, await self.commit(node, worker, "state.propose", args))
            task = {"source_ref":{"material":target_material, "id":requested["id"]},
                    "reason":requested.get("reason","Review this correction"), "action":requested["action"]}
            if "replacement" in requested:
                task["candidate"] = requested["replacement"]
            if "status" in requested:
                task["requested_status"] = requested["status"]
            return self.ref("recheck_tasks", await self.commit(node, worker, "state.append",
                            {"material":"recheck_tasks", "entry":{"domain":task}}))
        raise AssertionError("Fact-graph profiles require the native proposal workflow")

    async def feedback(self, node, verifier, proposal, outcome):
        receipt = await self.commit(
            node,
            verifier,
            "state.append",
            {
                "material": "review_feedback",
                "entry": {
                    "domain": {
                        "proposal_ref": proposal,
                        **({"proposal_revision": (await self.read(node, proposal))["proposal_revision"]} if proposal["material"] in ("facts", "glossary") else {}),
                        "undefined_symbols": [],
                        "outcome": outcome,
                        "reason": (
                            "Complete argument checked"
                            if outcome == "accepted"
                            else "The induction step is unsupported"
                        ),
                        "summary": "Controlled review",
                        "critical_errors": [],
                        "gaps": [] if outcome == "accepted" else ["induction: Missing implication"],
                    }
                },
            },
        )
        return self.ref("review_feedback", receipt)

    async def accept(self, node, proposal, verifier=None):
        verifier = verifier or await self.begin(node, "verifier")
        self.assertEqual(proposal, verifier["task_ref"])
        candidate = await self.read(node, proposal)
        report = await self.feedback(node, verifier, proposal, "accepted")
        request = candidate["domain"]
        if node.config.states[proposal["material"]].get("proposal"):
            await self.commit(node, verifier, "state.set_status", {**proposal,
                "status":node.config.states[proposal["material"]]["initial_status"],
                "reason":"Proof and references checked", "evidence_refs":[report]})
            await self.finish(node, verifier)
            return proposal, report
        if proposal["material"] == "recheck_tasks":
            request = {**request, "target_material":request["source_ref"]["material"], "target_ref":request["source_ref"]}
        action = request["action"]
        args = {"material": request["target_material"]}
        if action in ("append", "replace"):
            entry = copy.deepcopy(request["candidate"])
            if request["target_material"] == "facts" and not node.config.states["facts"].get("proposal"):
                entry["domain"]["proposal_ref"] = proposal
            args["entry" if action == "append" else "replacement"] = entry
        if action != "append":
            args["id"] = request["target_ref"]["id"]
            args["reason"] = request.get("reason", "Controlled scientific decision")
            if action != "replace":
                args["evidence_refs"] = [proposal, report]
        if action == "set_status":
            args["status"] = request["requested_status"]
        effect = await self.commit(node, verifier, "state." + action, args)
        result_refs = [
            {"material": request["target_material"], "id": rid} for rid in effect["result"]["record_ids"]
        ]
        await self.commit(
            node,
            verifier,
            "state.set_status",
            {
                **proposal,
                "status": "accepted",
                "reason": "Controlled review accepted the actual scientific result",
                "evidence_refs": result_refs + [report],
            },
        )
        await self.finish(node, verifier)
        return result_refs[0], report

    async def test_templates_have_only_native_data_and_preserve_upstream_bytes(self):
        for name in ("danus", "pharos"):
            with self.subTest(profile=name):
                node = await self.node(name)
                visible = {mat for mat, schema in node.config.states.items() if schema["show_in_web"]}
                expected = {"facts", "global_memory", "review_feedback"} if name == "danus" else {"facts", "route_board", "checkpoints"}
                self.assertEqual(expected | {"goal"}, visible)
                self.assertEqual([], node.runtime.extensions)
                self.assertEqual([], node.config.deployment.get("extensions", []))
                self.assertNotIn("fact_gate", node.config.characters)
                self.assertEqual(
                    (["polynomial_probe.py", "theorem_search.py"] if name == "pharos" else ["theorem_search.py"]),
                    sorted(
                        p.name
                        for p in (node.config.root / "tools/scripts").glob("*.py")
                    ),
                )
                self.assertFalse((node.config.root / "tools/scripts/_vendor").exists())
                for role in ("main", "worker"):
                    spec = await self.begin(node, role)
                    self.assertIn("ALPHA-actual-project", spec["prompt"])
                    self.assertIn("state.append", spec["system_prompt"])
                    self.assertEqual("new", spec["session"]["action"])
                    tool_ids = {t["name"] for t in spec["tools"]}
                    self.assertIn("state.query", tool_ids)
                    self.assertNotIn("fact_submit", tool_ids)
                    self.assertNotIn("work_write", tool_ids)
                    await self.finish(node, spec)
                source = ROOT / "examples" / name
                manifest = json.loads(
                    (source / "assets/upstream/manifest.json").read_text()
                )
                for row in manifest["files"]:
                    self.assertEqual(
                        row["sha256"],
                        hashlib.sha256(
                            (source / row["local_path"]).read_bytes()
                        ).hexdigest(),
                        row["local_path"],
                    )

    async def test_distinct_proposals_run_concurrent_reviews_with_one_slot_each(self):
        for profile in ("danus", "pharos"):
            with self.subTest(profile=profile):
                node = await self.node(profile)
                worker = await self.begin(node, "worker")
                proposals = [await self.propose(node, worker, entry=self.entry(statement))
                             for statement in ("First independent lemma", "Second independent lemma")]
                reviews = [await self.begin(node, "verifier") for _ in proposals]
                self.assertCountEqual(proposals, [review["task_ref"] for review in reviews])
                await node.runtime.reconcile()
                active = [i for i in node.runtime.list_instances()
                          if i["role_id"] == "verifier" and i["status"] != "closed"]
                self.assertEqual(2, len(active))
                for review in reviews:
                    await self.accept(node, review["task_ref"], review)

    async def test_pharos_simple_conjecture_topics_tasks_and_verified_verdicts(self):
        node = await self.node("pharos-simple")
        independent = await self.begin(node, "independent_researcher")

        async def post(actor, text, topic=None, **extra):
            entry = {"domain": {"body": text}, **({"thread_ref": topic} if topic else {"topic_title": text}), **extra}
            return self.ref("conjectures", await self.commit(node, actor, "state.append", {"material": "conjectures", "entry": entry}))

        async def assign(stage, role, topic=None):
            domain = {"question": "Test the stated claim", "stage": stage}
            if topic:
                domain["topic"] = topic
            ref = self.ref("conjecture_tasks", await self.commit(node, independent, "state.append",
                           {"material": "conjecture_tasks", "entry": {"domain": domain}}))
            spec = await self.begin(node, role)
            self.assertEqual(ref, spec["task_ref"])
            return spec, ref

        explorer, task = await assign("propose", "numeric_explorer")
        first = await post(explorer, "All positive integers are odd")
        second = await post(independent, "Every even integer is divisible by two")
        self.assertEqual("活跃", (await self.read(node, first))["status"])
        await self.commit(node, explorer, "state.set_status", {**task, "status": "done", "reason": "posted", "evidence_refs": [first]})
        await self.finish(node, explorer)

        for stage, role in [("check", "numeric_checker"), ("subordinate", "subordinate_researcher")]:
            researcher, task = await assign(stage, role, first)
            wrong = await self.raw(node, researcher, "state.append", {"material": "conjectures",
                                   "entry": {"domain": {"body": "Wrong assignment"}, "thread_ref": second}})
            self.assertEqual("permission_denied", self.error_code(wrong))
            reply = await post(researcher, "Sampled positive integers", first)
            self.assertNotIn("status", await self.read(node, reply))
            await self.commit(node, researcher, "state.set_status", {**task, "status":"done","reason":"reported","evidence_refs":[reply]})
            await self.finish(node, researcher)

        other = await post(independent, "Distinct unresolved claim")
        for topic, stage, role, status in [(first, "refute", "conjecture_refuter", "已否定"),
                                          (second, "prove", "conjecture_prover", "已证明")]:
            scientist, task = await assign(stage, role, topic)
            entry = self.entry("Controlled evidence for " + status)
            entry["domain"].update(conjecture=topic, verdict=status)
            candidate = await self.propose(node, scientist, entry=entry)
            claim = await post(scientist, "Submitted argument", topic)
            denied = await self.raw(node, scientist, "state.set_status",
                                    {**topic, "status":status,"reason":"self-review","evidence_refs":[claim,candidate]})
            self.assertEqual("permission_denied", self.error_code(denied))
            await self.commit(node, scientist, "state.set_status", {**task, "status":"done","reason":"submitted","evidence_refs":[claim]})
            await self.finish(node, scientist)
            verifier = await self.begin(node, "verifier")
            reviewed = await post(verifier, "Independent review", topic)
            foreign = await post(verifier, "A different thread", other)
            verdict = {**topic, "status":status, "reason":"independently checked"}
            denied = await self.raw(node, verifier, "state.set_status", {**verdict, "evidence_refs":[reviewed,candidate]})
            self.assertEqual("invalid_reference", self.error_code(denied))
            feedback = await self.feedback(node, verifier, candidate, "accepted")
            await self.commit(node, verifier, "state.set_status", {**candidate, "status":"verified","reason":"checked","evidence_refs":[feedback]})
            for wrong in ({**verdict,"evidence_refs":[candidate,foreign]},
                          {**verdict,**other,"evidence_refs":[candidate,foreign]},
                          {**verdict,"evidence_refs":[reviewed]}):
                denied = await self.raw(node, verifier, "state.set_status", wrong)
                self.assertEqual("invalid_reference", self.error_code(denied))
            await self.commit(node, verifier, "state.set_status", {**verdict, "evidence_refs":[reviewed,candidate]})
            self.assertEqual(status, (await self.read(node, topic))["status"])
            await self.finish(node, verifier)
        auditor, task = await assign("review", "verifier", first)
        correction = await post(auditor, "Review reopened", first)
        await self.commit(node, auditor, "state.set_status", {**first, "status":"活跃","reason":"recheck","evidence_refs":[correction]})
        self.assertEqual("活跃", (await self.read(node, first))["status"])
        self.assertEqual("已证明", (await self.read(node, second))["status"])
        await self.commit(node, auditor, "state.set_status", {**task, "status":"done","reason":"reviewed","evidence_refs":[correction]})

    async def test_worker_proposes_bound_fresh_reviewer_alone_can_write_fact(self):
        for name in ("danus", "pharos", "pharos-simple"):
            with self.subTest(profile=name):
                node = await self.node(name)
                worker = await self.begin(node, "worker")
                denied = await self.raw(
                    node,
                    worker,
                    "state.append",
                    {"material": "facts", "entry": self.entry()},
                )
                self.assertEqual("permission_denied", self.error_code(denied))
                first = await self.propose(node, worker)
                second = await self.propose(
                    node, worker, entry=self.entry("Another candidate")
                )
                verifier = await self.begin(node, "verifier")
                first, second = (
                    (first, second)
                    if verifier["task_ref"] == first
                    else (second, first)
                )
                self.assertEqual("new", verifier["session"]["action"])
                bound = await self.invoke(
                    node, verifier, "state.query", {"material": first["material"],
                        **({"where":{"record_state":"proposal"}} if first["material"] == "facts" else {})}
                )
                self.assertEqual([first["id"]], [r["id"] for r in bound["items"]])
                other = await self.raw(node, verifier, "state.get", second)
                self.assertEqual("not_found_or_not_visible", self.error_code(other))
                for material in ("global_memory", "local_memory", "assignments"):
                    denied = await self.raw(
                        node, verifier, "state.query", {"material": material}
                    )
                    self.assertIn(
                        self.error_code(denied),
                        ("permission_denied", "not_found_or_not_visible"),
                    )
                result, report = await self.accept(node, first, verifier)
                stored = await self.read(node, result)
                self.assertEqual(first, result)
                self.assertEqual(("active", "verified"), (stored["record_state"], stored["status"]))
                self.assertNotIn("proposal_ref", stored["domain"])
                own = await self.invoke(node, worker, "state.get", report)
                self.assertEqual("accepted", own["record"]["domain"]["outcome"])
                await self.finish(node, worker)

    async def test_ordinary_permissions_initial_status_and_required_evidence(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        proposal = await self.propose(node, worker)
        denied = await self.raw(
            node,
            worker,
            "state.set_status",
            {
                **proposal,
                "status": "accepted",
                "reason": "Self acceptance",
                "evidence_refs": [proposal],
            },
        )
        self.assertEqual("permission_denied", self.error_code(denied))
        candidate = await self.read(node, proposal)
        denied = await self.raw(
            node,
            worker,
            "state.propose",
            {
                "material": "facts",
                "entry": {"domain": candidate["domain"], "status": "accepted"},
            },
        )
        self.assertIn(self.error_code(denied), {"invalid_status", "invalid_record"})
        verifier = await self.begin(node, "verifier")
        no_evidence = await self.raw(
            node,
            verifier,
            "state.set_status",
            {
                **proposal,
                "status": "verified",
                "reason": "A label without an actual result",
                "evidence_refs": [],
            },
        )
        self.assertEqual("invalid_status", self.error_code(no_evidence))
        missing = await self.raw(
            node,
            verifier,
            "state.set_status",
            {
                **proposal,
                "status": "verified",
                "reason": "Missing target",
                "evidence_refs": [{"material": "facts", "id": "missing"}],
            },
        )
        self.assertIn(
            self.error_code(missing), {"invalid_reference", "not_found_or_not_visible"}
        )
        await self.accept(node, proposal, verifier)
        await self.finish(node, worker)

    async def test_own_candidate_retains_review_reason_and_can_be_resubmitted(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        other = await self.begin(node, "worker")
        proposal = await self.propose(node, worker)
        verifier = await self.begin(node, "verifier")
        report = await self.feedback(node, verifier, proposal, "needs_revision")
        await self.commit(
            node,
            verifier,
            "state.set_status",
            {
                **proposal,
                "status": "needs_revision",
                "reason": "The induction step is unsupported",
                "evidence_refs": [report],
            },
        )
        await self.finish(node, verifier)
        own = (await self.invoke(node, worker, "state.get", proposal))["record"]
        self.assertIn("induction", own["status_note"]["reason"])
        self.assertEqual([report], own["status_note"]["evidence_refs"])
        denied = await self.raw(node, other, "state.get", proposal)
        self.assertEqual("not_found_or_not_visible", self.error_code(denied))
        # Reports are ordinary shared research material; no submitter-derived ACL exists.
        self.assertEqual(
            "needs_revision",
            (await self.invoke(node, other, "state.get", report))["record"]["domain"][
                "outcome"
            ],
        )
        fresh = await self.propose(
            node, worker, entry=self.entry("Repaired lemma"), resubmits=proposal
        )
        self.assertEqual(proposal, fresh)
        self.assertEqual("pending", (await self.read(node, proposal))["status"])
        self.assertGreater((await self.read(node, fresh))["proposal_revision"], own["proposal_revision"])
        self.assertEqual(
            [],
            (await self.invoke(node, worker, "state.query", {"material": "facts"}))[
                "items"
            ],
        )
        await self.accept(node, fresh)
        await self.finish(node, worker)
        await self.finish(node, other)

    async def test_native_graph_edges_and_explicit_invalidation_review(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        first, _ = await self.accept(
            node, await self.propose(node, worker, entry=self.entry("Premise"))
        )
        child, _ = await self.accept(
            node,
            await self.propose(node, worker, entry=self.entry("Consequence", [first])),
        )
        # The declared dependency is authoritative; graph_links also displays it on the web.
        unlinked = await self.invoke(
            node,
            worker,
            "state.query",
            {
                "material": "facts",
                "filter": {"domain.predecessors": {"contains": first}},
            },
        )
        self.assertEqual([child["id"]], [record["id"] for record in unlinked["items"]])
        edge = {
            "record_type": "edge",
            "relation": {"from": first, "to": child, "type": "supports"},
            "domain": {
                "statement": "Premise supports consequence",
                "proof": "Uses the declared premise.",
            },
        }
        edge_ref, _ = await self.accept(
            node, await self.propose(node, worker, entry=edge)
        )
        related = await self.invoke(
            node,
            worker,
            "state.query",
            {
                "material": "facts",
                "relation": {
                    "anchor": first,
                    "direction": "out",
                    "types": ["supports"],
                    "depth": 4,
                },
            },
        )
        self.assertIn(edge_ref["id"], [record["id"] for record in related["items"]])
        invalidation = await self.propose(
            node,
            worker,
            change={
                "action": "invalidate",
                "id": first["id"],
                "reason": "Counterexample to premise found",
            },
        )
        await self.accept(node, invalidation)
        self.assertNotEqual("active", (await self.read(node, first))["record_state"])
        # Native graph does not implement a hidden cascade. The scientific review
        # workflow explicitly marks descendants and must not keep relying on them.
        self.assertEqual("verified", (await self.read(node, child))["status"])
        recheck = await self.propose(
            node,
            worker,
            change={
                "action": "set_status",
                "id": child["id"],
                "status": "needs_review",
                "reason": "Its premise is invalidated",
            },
        )
        await self.accept(node, recheck)
        self.assertEqual("needs_review", (await self.read(node, child))["status"])
        await self.finish(node, worker)

    async def test_failed_confirmed_exit_continues_review_but_unknown_exit_cannot_overlap(
        self,
    ):
        node = await self.node()
        worker = await self.begin(node, "worker")
        proposal = await self.propose(node, worker)
        first = await self.begin(node, "verifier")
        await self.finish(node, first, reason="failed", confirmed=False)
        with self.assertRaises(ResearchError):
            await node.runtime.prepare_execution(
                first["instance_id"], capabilities=CAPS
            )
        self.assertEqual("pending", (await self.read(node, proposal))["status"])
        await self.finish(node, first, reason="failed", seq=3)
        second = await self.begin(node, "verifier", first["instance_id"])
        self.assertNotEqual(first["execution_id"], second["execution_id"])
        self.assertEqual(proposal, second["task_ref"])
        await self.accept(node, proposal, second)
        await self.finish(node, worker, reason="failed")
        again = await self.begin(node, "worker", worker["instance_id"])
        self.assertNotEqual(worker["execution_id"], again["execution_id"])
        await self.finish(node, again)

    async def test_instance_notes_are_private_and_only_verifier_can_write_facts(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        other = await self.begin(node, "worker")
        main = await self.begin(node, "main")
        note = self.ref(
            "local_memory",
            await self.commit(
                node,
                worker,
                "state.append",
                {
                    "material": "local_memory",
                    "entry": {
                        "domain": {
                            "label": "private scratch",
                            "text": "private proof plan",
                        }
                    },
                },
            ),
        )
        self.assertEqual(
            "private proof plan",
            (await self.invoke(node, worker, "state.get", note))["record"]["domain"][
                "text"
            ],
        )
        for spec in (other, main):
            denied = await self.raw(node, spec, "state.get", note)
            self.assertEqual("not_found_or_not_visible", self.error_code(denied))
        for spec in (main, worker):
            denied = await self.raw(
                node, spec, "state.append", {"material": "facts", "entry": self.entry()}
            )
            self.assertEqual("permission_denied", self.error_code(denied))
        # Main can request re-review of a real fact without supplying new mathematics.
        fact, _ = await self.accept(node, await self.propose(node, worker))
        request = await self.propose(
            node, main, change={"action": "set_status", "id": fact["id"],
                                "status": "needs_review", "reason": "Recheck the induction step"}
        )
        self.assertEqual("main", (await self.read(node, request))["author"]["role_id"])
        for spec in (main, worker, other):
            await self.finish(node, spec)

    async def test_pharos_round_reports_share_one_worker_thread(self):
        node = await self.node("pharos")
        main = await self.begin(node, "main")
        alice = await self.begin(node, "worker")
        bob = await self.begin(node, "worker")
        board = "worker_reports"
        entry = {"domain": {"body": "First round", "continue_route": "uncertain"}}
        root = self.ref(board, await self.commit(node, alice, "state.append", {
            "material": board, "entry": {**entry, "topic_title": "My round reports"}}))
        await self.finish(node, alice)
        alice = await self.begin(node, "worker", instance=alice["instance_id"])
        followup = {**entry, "thread_ref": root, "domain": {"body": "Second round", "continue_route": "yes"}}
        await self.commit(node, alice, "state.append", {"material": board, "entry": followup})
        replies = await self.invoke(node, main, "state.query", {"material": board, "thread_ref": root})
        self.assertEqual(["Second round"], [r["domain"]["body"] for r in replies["items"]])
        hidden = await self.raw(node, bob, "state.get", root)
        self.assertEqual("not_found_or_not_visible", self.error_code(hidden))
        blocked = await self.raw(node, bob, "state.append", {"material": board, "entry": followup})
        self.assertEqual("invalid_reference", self.error_code(blocked))
        blocked = await self.raw(node, main, "state.append", {"material": board, "entry": entry})
        self.assertEqual("permission_denied", self.error_code(blocked))

    async def test_pharos_route_report_and_bound_helper_use_native_state(self):
        node = await self.node("pharos")
        main = await self.begin(node, "main")
        worker = await self.begin(node, "worker")
        route = await self.commit(
            node,
            main,
            "state.append",
            {
                "material": "route_board",
                "entry": {
                    "domain": {
                        "text": "Route A: active; obstacle is the induction step",
                        "reason": "A genuine difficulty reduction",
                    }
                },
            },
        )
        assignment = await self.commit(
            node,
            main,
            "state.append",
            {
                "material": "assignments",
                "entry": {
                    "domain": {
                        "assignee": "workers",
                        "task": "Study the induction obstruction",
                        "reason": "Advance route A",
                    }
                },
            },
        )
        # Global route deliberations stay with the coordinator; the worker
        # receives the relevant direction through its assignment.
        hidden = await self.raw(node, worker, "state.get", self.ref("route_board", route))
        self.assertEqual("not_found_or_not_visible", self.error_code(hidden))
        self.assertTrue(
            (
                await self.invoke(
                    node, worker, "state.get", self.ref("assignments", assignment)
                )
            )["record"]
        )
        report = await self.commit(
            node,
            worker,
            "state.append",
            {
                "material": "worker_reports",
                "entry": {
                    "domain": {
                        "body": "Two direct attempts exposed a missing hypothesis",
                        "continue_route": "uncertain",
                        "refs": [],
                    }
                },
            },
        )
        self.assertEqual(
            "uncertain",
            (
                await self.invoke(
                    node, main, "state.get", self.ref("worker_reports", report)
                )
            )["record"]["domain"]["continue_route"],
        )
        task = self.ref(
            "helper_tasks",
            await self.commit(
                node,
                main,
                "state.append",
                {
                    "material": "helper_tasks",
                    "entry": {
                        "domain": {
                            "question": "Does strengthening the induction hypothesis address the gap?",
                            "purpose": "Independent route assessment",
                        }
                    },
                },
            ),
        )
        helper = await self.begin(node, "helper")
        self.assertEqual(task, helper["task_ref"])
        denied = await self.raw(
            node, helper, "state.append", {"material": "facts", "entry": self.entry()}
        )
        self.assertEqual("permission_denied", self.error_code(denied))
        result = self.ref(
            "helper_results",
            await self.commit(
                node,
                helper,
                "state.append",
                {
                    "material": "helper_results",
                    "entry": {
                        "domain": {
                            "task_ref": task,
                            "body": "A stronger invariant may work; its crucial implication remains to be proved",
                            "evidence_status": "unverified",
                            "refs": [],
                        }
                    },
                },
            ),
        )
        await self.commit(
            node,
            helper,
            "state.set_status",
            {**task, "status": "done", "evidence_refs": [result]},
        )
        await self.finish(node, helper)
        obtained = await self.invoke(node, main, "state.get", result)
        self.assertEqual("unverified", obtained["record"]["domain"]["evidence_status"])
        self.assertEqual("done", (await self.read(node, task))["status"])
        self.assertEqual(
            [],
            (await self.invoke(node, main, "state.query", {"material": "facts"}))[
                "items"
            ],
        )
        await self.finish(node, main)
        await self.finish(node, worker)

    async def test_only_main_can_signal_completion_in_shared_state(self):
        for name in ("danus", "pharos", "pharos-simple"):
            with self.subTest(profile=name):
                node = await self.node(name)
                worker = await self.begin(node, "worker")
                args = {
                    "material": "project_status",
                    "entry": {
                        "domain": {
                            "kind": "completion",
                            "fact_refs": [],
                            "summary": "Controlled project stop",
                        }
                    },
                }
                denied = await self.raw(node, worker, "state.append", args)
                self.assertEqual("permission_denied", self.error_code(denied))
                proposal = await self.propose(node, worker)
                fact, report = await self.accept(node, proposal)
                await self.finish(node, worker)
                main = await self.begin(node, "main")
                original = (await self.read(node, proposal))["domain"]
                denied = await self.raw(node, main, "state.propose", {"material": "facts", "entry": {"domain": original}})
                self.assertEqual("permission_denied", self.error_code(denied))
                await phase_driver.final_review(node)
                for refs, code in (([], "invalid_record"), ([report], "invalid_reference")):
                    args["entry"]["domain"]["fact_refs"] = refs
                    denied = await self.raw(node, main, "state.append", args)
                    self.assertEqual(code, self.error_code(denied))
                args["entry"]["domain"]["fact_refs"] = [fact]
                await self.commit(node, main, "state.append", args)
                phase_driver.verify_archived_goal(node)
                await self.finish(node, main)
                await node.runtime.reconcile()
                self.assertTrue(
                    all(i["status"] == "closed" for i in node.runtime.list_instances())
                )

    async def test_matlas_script_queries_external_evidence_without_writing_state(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        with patch.dict("os.environ", {"MATLAS_URL": ""}):
            failure = await self.raw(
                node, worker, "search_arxiv_theorems", {"query": "invariant"}
            )
        self.assertEqual("matlas_unconfigured", self.error_code(failure))
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                json=[
                    {
                        "title": "A theorem",
                        "theorem": "A useful statement",
                        "arxiv_id": "test-only",
                        "theorem_id": "1",
                    }
                ],
            )

        client = httpx.AsyncClient
        with patch.dict(
            "os.environ", {"MATLAS_URL": "https://controlled.invalid/search"}
        ), patch(
            "httpx.AsyncClient",
            side_effect=lambda **kw: client(
                transport=httpx.MockTransport(handle), **kw
            ),
        ):
            found = await self.invoke(
                node,
                worker,
                "search_arxiv_theorems",
                {"query": "invariant", "num_results": 3},
            )
        self.assertEqual(1, found["count"])
        self.assertEqual(3, requests[0]["num_results"])
        self.assertIn("useful references", requests[0]["task"])

        def failing(request):
            return httpx.Response(503, text="unavailable")

        with patch.dict(
            "os.environ", {"MATLAS_URL": "https://controlled.invalid/search"}
        ), patch(
            "httpx.AsyncClient",
            side_effect=lambda **kw: client(
                transport=httpx.MockTransport(failing), **kw
            ),
        ):
            failure = await self.raw(
                node, worker, "search_arxiv_theorems", {"query": "another question"}
            )
        self.assertEqual("matlas_unavailable", self.error_code(failure))
        self.assertEqual(
            [],
            (await self.invoke(node, worker, "state.query", {"material": "facts"}))[
                "items"
            ],
        )
        await self.finish(node, worker)


if __name__ == "__main__":
    unittest.main()
