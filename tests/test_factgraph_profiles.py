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

    # ------------------------------------------------------------------
    # Danus task-system helpers (task.delegate / state.append / task.reply)

    FACT_DOMAIN_FIELDS = (
        "statement",
        "proof",
        "predecessors",
        "definitions",
        "glossary_refs",
        "source_refs",
        "intuition",
        "conjecture",
        "verdict",
    )

    def review_input(self, entry=None, *, input=None, definitions=None):
        if input is not None:
            data = copy.deepcopy(input)
        else:
            domain = (entry or self.entry()).get("domain", {})
            data = {
                key: copy.deepcopy(domain[key])
                for key in self.FACT_DOMAIN_FIELDS
                if key in domain
            }
        if definitions is not None:
            data["definitions"] = copy.deepcopy(definitions)
        return data

    def review_report(
        self,
        *,
        summary="Controlled complete review",
        critical_errors=None,
        gaps=None,
        undefined_symbols=None,
        repair_hints="",
    ):
        return {
            "summary": summary,
            "critical_errors": list(critical_errors or []),
            "gaps": list(gaps or []),
            "undefined_symbols": list(undefined_symbols or []),
            "repair_hints": repair_hints,
        }

    async def delegate(self, node, spec, rule, *, input=None, target=None, priority=None):
        fields = {}
        if input is not None:
            fields["input"] = input
        if target is not None:
            fields["target"] = target
        if priority is not None:
            fields["priority"] = priority
        receipt = await self.commit(
            node, spec, "task.delegate", {"rule": rule, "fields": fields}
        )
        return self.ref("tasks", receipt)

    async def delegate_review_fact(self, node, spec, entry=None, *, input=None):
        return await self.delegate(
            node,
            spec,
            "review_fact",
            input=self.review_input(entry, input=input),
        )

    async def reply_task(
        self,
        node,
        spec,
        result,
        *,
        output=None,
        reason=None,
        evidence_refs=None,
    ):
        args = {"result": result}
        if output is not None:
            args["output"] = output
        if reason is not None:
            args["reason"] = reason
        if evidence_refs is not None:
            args["evidence_refs"] = evidence_refs
        return await self.commit(node, spec, "task.reply", args)

    async def accept_task_fact(
        self,
        node,
        task_ref,
        verifier=None,
        *,
        definitions=None,
        report=None,
        finish=True,
    ):
        if verifier is None:
            verifier = await self.begin(node, "verifier")
        self.assertEqual(task_ref, verifier["task_ref"])
        task = await self.read(node, task_ref)
        candidate = copy.deepcopy(task["domain"].get("input") or {})
        domain = {
            key: copy.deepcopy(candidate[key])
            for key in self.FACT_DOMAIN_FIELDS
            if key in candidate
        }
        fact_ref = self.ref(
            "facts",
            await self.commit(
                node,
                verifier,
                "state.append",
                {
                    "material": "facts",
                    "entry": {"record_type": "node", "domain": domain},
                },
            ),
        )
        introduced = definitions
        if introduced is None:
            introduced = []
            raw_definitions = candidate.get("definitions")
            if isinstance(raw_definitions, dict):
                for symbol, value in raw_definitions.items():
                    if isinstance(value, dict):
                        introduced.append(
                            {
                                "symbol": symbol,
                                "definition": value.get("definition", ""),
                                "namespace": value.get("namespace", "project"),
                            }
                        )
                    elif isinstance(value, str):
                        introduced.append(
                            {
                                "symbol": symbol,
                                "definition": value,
                                "namespace": "project",
                            }
                        )
        glossary_refs = []
        for item in introduced:
            domain = {
                "symbol": item["symbol"],
                "definition": item["definition"],
                "source_refs": [fact_ref],
            }
            if item.get("namespace"):
                domain["namespace"] = item["namespace"]
            glossary_refs.append(
                self.ref(
                    "glossary",
                    await self.commit(
                        node,
                        verifier,
                        "state.append",
                        {"material": "glossary", "entry": {"domain": domain}},
                    ),
                )
            )
        report = report or self.review_report()
        await self.reply_task(
            node,
            verifier,
            "accepted",
            output=report,
            reason="Controlled complete review",
            evidence_refs=[fact_ref, *glossary_refs],
        )
        if finish:
            await self.finish(node, verifier)
            await node.runtime.reconcile()
        return fact_ref, report

    async def accept_task_definition(
        self, node, task_ref, verifier=None, *, report=None, finish=True
    ):
        if verifier is None:
            verifier = await self.begin(node, "verifier")
        self.assertEqual(task_ref, verifier["task_ref"])
        task = await self.read(node, task_ref)
        candidate = copy.deepcopy(task["domain"].get("input") or {})
        domain = {
            "symbol": candidate["symbol"],
            "definition": candidate["definition"],
        }
        if candidate.get("namespace"):
            domain["namespace"] = candidate["namespace"]
        if candidate.get("source_refs") is not None:
            domain["source_refs"] = copy.deepcopy(candidate["source_refs"])
        definition_ref = self.ref(
            "glossary",
            await self.commit(
                node,
                verifier,
                "state.append",
                {"material": "glossary", "entry": {"domain": domain}},
            ),
        )
        report = report or self.review_report()
        # review_definition's declared result contract has no undefined_symbols.
        definition_report = {
            key: report[key]
            for key in ("summary", "critical_errors", "gaps", "repair_hints")
            if key in report
        }
        await self.reply_task(
            node,
            verifier,
            "accepted",
            output=definition_report,
            reason="Controlled definition review",
            evidence_refs=[definition_ref],
        )
        if finish:
            await self.finish(node, verifier)
            await node.runtime.reconcile()
        return definition_ref, definition_report

    async def accept_task_edge(
        self, node, task_ref, relation, verifier=None, *, report=None, finish=True
    ):
        if verifier is None:
            verifier = await self.begin(node, "verifier")
        self.assertEqual(task_ref, verifier["task_ref"])
        task = await self.read(node, task_ref)
        candidate = copy.deepcopy(task["domain"].get("input") or {})
        domain = {
            key: copy.deepcopy(candidate[key])
            for key in self.FACT_DOMAIN_FIELDS
            if key in candidate
        }
        edge_ref = self.ref(
            "facts",
            await self.commit(
                node,
                verifier,
                "state.append",
                {
                    "material": "facts",
                    "entry": {
                        "record_type": "edge",
                        "relation": copy.deepcopy(relation),
                        "domain": domain,
                    },
                },
            ),
        )
        report = report or self.review_report()
        await self.reply_task(
            node,
            verifier,
            "accepted",
            output=report,
            reason="Controlled dependency edge review",
            evidence_refs=[edge_ref],
        )
        if finish:
            await self.finish(node, verifier)
            await node.runtime.reconcile()
        return edge_ref, report

    async def test_templates_have_only_native_data_and_preserve_upstream_bytes(self):
        for name in ("danus", "pharos"):
            with self.subTest(profile=name):
                node = await self.node(name)
                visible = {mat for mat, schema in node.config.states.items() if schema["show_in_web"]}
                expected = (
                    {"tasks", "facts", "global_memory"}
                    if name == "danus"
                    else {"tasks", "facts", "route_board", "checkpoints"}
                )
                self.assertEqual(expected, visible)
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
                    self.assertNotIn("state.propose", tool_ids)
                    self.assertIn("state.append", tool_ids)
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
                if node.config.tasks:
                    worker = await self.begin(node, "worker")
                    tasks = [
                        await self.delegate_review_fact(
                            node, worker, self.entry(statement)
                        )
                        for statement in (
                            "First independent lemma",
                            "Second independent lemma",
                        )
                    ]
                    await node.runtime.reconcile()
                    reviews = [
                        await self.begin(node, "verifier") for _ in tasks
                    ]
                    self.assertCountEqual(
                        tasks, [review["task_ref"] for review in reviews]
                    )
                    await node.runtime.reconcile()
                    active = [
                        i
                        for i in node.runtime.list_instances()
                        if i["role_id"] == "verifier" and i["status"] != "closed"
                    ]
                    self.assertEqual(2, len(active))
                    first_fact = None
                    for review in reviews:
                        if first_fact is not None:
                            # Evidence must come from the verifier execution that
                            # commits this acceptance, not from a peer verifier.
                            borrowed = await self.raw(
                                node,
                                review,
                                "task.reply",
                                {
                                    "result": "accepted",
                                    "output": self.review_report(),
                                    "evidence_refs": [first_fact],
                                },
                            )
                            self.assertEqual(
                                "invalid_reference", self.error_code(borrowed)
                            )
                            self.assertEqual(
                                "pending",
                                (await self.read(node, review["task_ref"]))["status"],
                            )
                        fact, _ = await self.accept_task_fact(
                            node, review["task_ref"], review
                        )
                        first_fact = first_fact or fact
                    await self.finish(node, worker)
                else:
                    worker = await self.begin(node, "worker")
                    proposals = [
                        await self.propose(node, worker, entry=self.entry(statement))
                        for statement in (
                            "First independent lemma",
                            "Second independent lemma",
                        )
                    ]
                    reviews = [
                        await self.begin(node, "verifier") for _ in proposals
                    ]
                    self.assertCountEqual(
                        proposals, [review["task_ref"] for review in reviews]
                    )
                    await node.runtime.reconcile()
                    active = [
                        i
                        for i in node.runtime.list_instances()
                        if i["role_id"] == "verifier" and i["status"] != "closed"
                    ]
                    self.assertEqual(2, len(active))
                    for review in reviews:
                        await self.accept(node, review["task_ref"], review)

    async def test_pharos_simple_conjecture_topics_tasks_and_verified_verdicts(self):
        node = await self.node("pharos-simple")
        independent = await self.begin(node, "independent_researcher")

        async def post(actor, text, topic=None, refs=None):
            domain = {"body": text}
            if refs:
                domain["refs"] = list(refs)
            entry = {"domain": domain}
            if topic:
                entry["thread_ref"] = topic
            else:
                entry["topic_title"] = text
            return self.ref(
                "conjectures",
                await self.commit(
                    node,
                    actor,
                    "state.append",
                    {"material": "conjectures", "entry": entry},
                ),
            )

        async def computation(actor, question, coefficients):
            args = {
                "operation": "grid_check",
                "coefficients": coefficients,
                "start": -2,
                "stop": 3,
                "relation": "ge_zero",
            }
            result = await self.invoke(node, actor, "custom.polynomial_probe", args)
            return self.ref(
                "computations",
                await self.commit(
                    node,
                    actor,
                    "state.append",
                    {
                        "material": "computations",
                        "entry": {
                            "domain": {
                                "question": question,
                                "method": "custom.polynomial_probe",
                                "inputs": args,
                                "results": result,
                                "limitations": "Finite integer grid; not all integers or all reals.",
                            }
                        },
                    },
                ),
            )

        async def assign(rule, role, topic=None, question="Test the stated claim"):
            data = {"question": question}
            if topic:
                data["topic"] = topic
            ref = await self.delegate(node, independent, rule, input=data)
            spec = await self.begin(node, role)
            self.assertEqual(ref, spec["task_ref"])
            return spec, ref

        self.assertIn("task.delegate", {t["name"] for t in independent["tools"]})
        self.assertEqual(
            [],
            (await self.invoke(node, independent, "state.query", {"material": "tasks"}))[
                "items"
            ],
        )

        explorer, task = await assign("conjecture_propose", "numeric_explorer")
        initial_comp = await computation(
            explorer, "Does x(x-1) stay non-negative on the test grid?", ["0", "-1", "1"]
        )
        first = await post(
            explorer,
            "All positive integers are odd (controlled candidate claim).",
            refs=[initial_comp],
        )
        self.assertEqual("活跃", (await self.read(node, first))["status"])
        denied = await self.raw(
            node,
            explorer,
            "state.set_status",
            {**first, "status": "已证明", "reason": "self-verdict", "evidence_refs": [first]},
        )
        self.assertIn(self.error_code(denied), {"permission_denied", "tool_forbidden"})
        await self.reply_task(
            node,
            explorer,
            "done",
            reason="Proposed a precise conjecture from a bounded probe",
            output={
                "topic": first,
                "summary": "The bounded probe motivated the candidate claim; global truth is untested.",
                "computations": [initial_comp],
                "refs": [initial_comp],
            },
            evidence_refs=[first, initial_comp],
        )
        await self.finish(node, explorer)
        await node.runtime.reconcile()
        self.assertEqual("completed", (await self.read(node, task))["status"])
        self.assertEqual(
            "closed", node.runtime._instance(explorer["instance_id"])["status"]
        )

        second = await post(
            independent, "Every even integer is divisible by two (controlled true claim)."
        )
        other = await post(
            independent, "An unrelated active topic for evidence checks."
        )
        for rule, role in (
            ("conjecture_check", "numeric_checker"),
            ("conjecture_subordinate", "subordinate_researcher"),
        ):
            researcher, task = await assign(rule, role, first)
            denied = await self.raw(
                node,
                researcher,
                "state.append",
                {"material": "facts", "entry": self.entry()},
            )
            self.assertEqual("permission_denied", self.error_code(denied))
            comp = await computation(
                researcher,
                "Independent finite check for " + rule,
                ["0", "-1", "1"],
            )
            reply = await post(
                researcher,
                "Sampled a different grid and recorded the exact limitations.",
                topic=first,
                refs=[comp],
            )
            self.assertNotIn("status", await self.read(node, reply))
            await self.reply_task(
                node,
                researcher,
                "done",
                reason="Independent check recorded",
                output={
                    "topic": first,
                    "reply": reply,
                    "summary": "Finite samples do not settle the universal claim.",
                    "computations": [comp],
                    "refs": [reply, comp],
                },
                evidence_refs=[reply, comp],
            )
            await self.finish(node, researcher)
            await node.runtime.reconcile()
            self.assertEqual("completed", (await self.read(node, task))["status"])
            self.assertEqual(
                "closed", node.runtime._instance(researcher["instance_id"])["status"]
            )

        async def complete_verdict(review_task, topic, verdict):
            verifier = await self.begin(node, "verifier")
            self.assertEqual(review_task, verifier["task_ref"])
            task_record = await self.read(node, review_task)
            candidate = copy.deepcopy(task_record["domain"]["input"])
            domain = {
                key: copy.deepcopy(candidate[key])
                for key in self.FACT_DOMAIN_FIELDS
                if key in candidate
            }
            fact = self.ref(
                "facts",
                await self.commit(
                    node,
                    verifier,
                    "state.append",
                    {"material": "facts", "entry": {"record_type": "node", "domain": domain}},
                ),
            )
            review_reply = await post(
                verifier,
                "Independent verification completed for " + verdict,
                topic=topic,
                refs=[fact],
            )
            extra_reply = await post(
                verifier,
                "Additional commentary in the same topic.",
                topic=topic,
            )
            denied = await self.raw(
                node,
                verifier,
                "state.set_status",
                {
                    **topic,
                    "status": verdict,
                    "reason": "missing matching fact",
                    "evidence_refs": [extra_reply],
                },
            )
            self.assertEqual("invalid_reference", self.error_code(denied))
            denied = await self.raw(
                node,
                verifier,
                "state.set_status",
                {
                    **topic,
                    "status": verdict,
                    "reason": "evidence from another thread",
                    "evidence_refs": [other],
                },
            )
            self.assertEqual("invalid_reference", self.error_code(denied))
            await self.commit(
                node,
                verifier,
                "state.set_status",
                {
                    **topic,
                    "status": verdict,
                    "reason": "Independent verifier confirmed " + verdict,
                    "evidence_refs": [review_reply, fact],
                },
            )
            report = self.review_report()
            await self.reply_task(
                node,
                verifier,
                "accepted",
                output=report,
                reason="Controlled complete review",
                evidence_refs=[fact, review_reply],
            )
            await self.finish(node, verifier)
            await node.runtime.reconcile()
            self.assertEqual("closed", node.runtime._instance(verifier["instance_id"])["status"])
            return fact, review_reply, report

        verdict_rows = [
            (first, "conjecture_refute", "conjecture_refuter", "已否定",
             "The positive integer 2 is even, so not every positive integer is odd.",
             "2 = 2*1 is a positive even integer, contradicting the universal claim."),
            (second, "conjecture_prove", "conjecture_prover", "已证明",
             "Every even integer is divisible by two.",
             "By definition an even integer equals 2k for an integer k, so it is divisible by two."),
        ]
        for topic, rule, role, status, statement, proof in verdict_rows:
            scientist, task = await assign(rule, role, topic)
            candidate_input = {
                "statement": statement,
                "proof": proof,
                "predecessors": [],
                "conjecture": topic,
                "verdict": status,
                "source_refs": [],
                "glossary_refs": [],
            }
            review_task = await self.delegate(
                node, scientist, "review_fact", input=candidate_input
            )
            claim = await post(
                scientist,
                "Submitted the controlled argument for independent review.",
                topic=topic,
            )
            # Bound workers cannot decide the conjecture status themselves.
            denied = await self.raw(
                node,
                scientist,
                "state.set_status",
                {
                    **topic,
                    "status": status,
                    "reason": "worker self verdict",
                    "evidence_refs": [claim, review_task],
                },
            )
            self.assertIn(self.error_code(denied), {"permission_denied", "tool_forbidden"})
            await self.reply_task(
                node,
                scientist,
                "done",
                reason="Candidate submitted to the verifier",
                output={
                    "topic": topic,
                    "reply": claim,
                    "summary": "Submitted a complete candidate for independent review.",
                    "refs": [review_task, claim],
                },
                evidence_refs=[claim, review_task],
            )
            await self.finish(node, scientist)
            await node.runtime.reconcile()
            self.assertEqual("completed", (await self.read(node, task))["status"])
            fact, review_reply, report = await complete_verdict(
                review_task, topic, status
            )
            self.assertEqual(
                (status, "active", "verified"),
                (
                    (await self.read(node, topic))["status"],
                    (await self.read(node, fact))["record_state"],
                    (await self.read(node, fact))["status"],
                ),
            )
            self.assertEqual(report, (await self.read(node, review_task))["domain"]["stage_results"][-1]["result"])

        # A dedicated verifier can reopen a topic whose verdict basis is questioned.
        auditor, task = await assign("conjecture_review", "verifier", first, question="Review the verdict")
        correction = await post(
            auditor,
            "The controlled verdict basis is reopened for further review.",
            topic=first,
        )
        await self.commit(
            node,
            auditor,
            "state.set_status",
            {
                **first,
                "status": "活跃",
                "reason": "Review reopened the conjecture for further evidence",
                "evidence_refs": [correction],
            },
        )
        self.assertEqual("活跃", (await self.read(node, first))["status"])
        self.assertEqual("已证明", (await self.read(node, second))["status"])
        await self.reply_task(
            node,
            auditor,
            "done",
            reason="Conjecture review completed",
            output={
                "topic": first,
                "decision": "reopened",
                "report": "Reopened the topic and recorded the review reply as evidence.",
                "reply": correction,
                "affected_refs": [first],
                "result_refs": [correction],
            },
            evidence_refs=[correction],
        )
        await self.finish(node, auditor)
        await node.runtime.reconcile()
        self.assertEqual("completed", (await self.read(node, task))["status"])
        self.assertEqual(
            "reopened",
            (await self.read(node, task))["domain"]["stage_results"][-1]["result"]["decision"],
        )
        await self.finish(node, independent)
        await node.runtime.reconcile()
        self.assertEqual(
            [],
            [
                i
                for i in node.runtime.list_instances()
                if i["role_id"] in {
                    "numeric_explorer",
                    "numeric_checker",
                    "subordinate_researcher",
                    "conjecture_refuter",
                    "conjecture_prover",
                    "verifier",
                }
                and i["status"] != "closed"
            ],
        )

    async def test_worker_proposes_bound_fresh_reviewer_alone_can_write_fact(self):
        for name in ("danus", "pharos", "pharos-simple"):
            with self.subTest(profile=name):
                node = await self.node(name)
                if node.config.tasks:
                    worker = await self.begin(node, "worker")
                    for material in ("facts", "glossary"):
                        denied = await self.raw(
                            node,
                            worker,
                            "state.append",
                            {"material": material, "entry": self.entry()},
                        )
                        self.assertEqual("permission_denied", self.error_code(denied))
                    first = await self.delegate_review_fact(node, worker)
                    second = await self.delegate_review_fact(
                        node, worker, self.entry("Another candidate")
                    )
                    await node.runtime.reconcile()
                    verifier = await self.begin(node, "verifier")
                    first, second = (
                        (first, second)
                        if verifier["task_ref"] == first
                        else (second, first)
                    )
                    self.assertEqual("new", verifier["session"]["action"])
                    bound = await self.invoke(
                        node, verifier, "state.query", {"material": "tasks"}
                    )
                    self.assertEqual(
                        [first["id"]], [r["id"] for r in bound["items"]]
                    )
                    other = await self.raw(node, verifier, "state.get", second)
                    self.assertEqual(
                        "not_found_or_not_visible", self.error_code(other)
                    )
                    for material in (
                        "global_memory",
                        "user_messages",
                        "project_status",
                    ):
                        denied = await self.raw(
                            node, verifier, "state.query", {"material": material}
                        )
                        self.assertIn(
                            self.error_code(denied),
                            ("permission_denied", "not_found_or_not_visible"),
                        )
                    denied = await self.raw(
                        node,
                        verifier,
                        "custom.read_asset",
                        {"path": "project.yaml"},
                    )
                    self.assertIn(
                        self.error_code(denied),
                        ("permission_denied", "asset_not_allowed"),
                    )
                    # Accepted work must cite a record written by this verifier.
                    unwritten = await self.raw(
                        node,
                        verifier,
                        "task.reply",
                        {
                            "result": "accepted",
                            "output": self.review_report(),
                            "evidence_refs": [first],
                        },
                    )
                    self.assertEqual("invalid_reference", self.error_code(unwritten))
                    self.assertEqual(
                        [],
                        (
                            await self.invoke(
                                node, worker, "state.query", {"material": "facts"}
                            )
                        )["items"],
                    )
                    self.assertEqual("pending", (await self.read(node, first))["status"])
                    result, report = await self.accept_task_fact(
                        node, first, verifier, finish=False
                    )
                    stored = await self.read(node, result)
                    self.assertEqual(
                        ("active", "verified"),
                        (stored["record_state"], stored["status"]),
                    )
                    self.assertEqual("verifier", stored["author"]["role_id"])
                    self.assertEqual(verifier["instance_id"], stored["author"]["id"])
                    self.assertNotIn("proposal_ref", stored["domain"])
                    completed = await self.read(node, first)
                    self.assertEqual("completed", completed["status"])
                    self.assertEqual("accepted", completed["domain"]["outcome"])
                    stage = completed["domain"]["stage_results"][-1]
                    self.assertEqual("accepted", stage["outcome"])
                    self.assertEqual(report, stage["result"])
                    self.assertEqual([result], stage["evidence_refs"])
                    own = await self.invoke(node, worker, "state.get", first)
                    self.assertEqual(
                        "accepted", own["record"]["domain"]["outcome"]
                    )
                    await self.finish(node, verifier)
                    await node.runtime.reconcile()
                    await self.finish(node, worker)
                else:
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
                        node,
                        verifier,
                        "state.query",
                        {
                            "material": first["material"],
                            **(
                                {"where": {"record_state": "proposal"}}
                                if first["material"] == "facts"
                                else {}
                            ),
                        },
                    )
                    self.assertEqual(
                        [first["id"]], [r["id"] for r in bound["items"]]
                    )
                    other = await self.raw(node, verifier, "state.get", second)
                    self.assertEqual(
                        "not_found_or_not_visible", self.error_code(other)
                    )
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
                    self.assertEqual(
                        ("active", "verified"),
                        (stored["record_state"], stored["status"]),
                    )
                    self.assertNotIn("proposal_ref", stored["domain"])
                    own = await self.invoke(node, worker, "state.get", report)
                    self.assertEqual(
                        "accepted", own["record"]["domain"]["outcome"]
                    )
                    await self.finish(node, worker)

    async def test_ordinary_permissions_initial_status_and_required_evidence(self):
        node = await self.node()
        facts = node.config.states["facts"]
        glossary = node.config.states["glossary"]
        self.assertEqual("verified", facts["initial_status"])
        self.assertEqual(["verified", "needs_review"], facts["status_values"])
        self.assertNotIn("proposal", facts)
        self.assertEqual("accepted", glossary["initial_status"])
        self.assertEqual(["accepted", "needs_review"], glossary["status_values"])
        self.assertNotIn("proposal", glossary)
        worker = await self.begin(node, "worker")
        for material in ("facts", "glossary"):
            denied = await self.raw(
                node,
                worker,
                "state.append",
                {"material": material, "entry": self.entry()},
            )
            self.assertEqual("permission_denied", self.error_code(denied))
        task_ref = await self.delegate_review_fact(node, worker)
        self.assertEqual(
            [],
            (await self.invoke(node, worker, "state.query", {"material": "facts"}))[
                "items"
            ],
        )
        self_accept = await self.raw(
            node,
            worker,
            "task.reply",
            {
                "result": "accepted",
                "output": self.review_report(),
                "evidence_refs": [task_ref],
            },
        )
        self.assertEqual("task_not_bound", self.error_code(self_accept))
        verifier = await self.begin(node, "verifier")
        missing_output = await self.raw(
            node,
            verifier,
            "task.reply",
            {"result": "accepted"},
        )
        self.assertEqual("invalid_record", self.error_code(missing_output))
        missing_fields = await self.raw(
            node,
            verifier,
            "task.reply",
            {
                "result": "accepted",
                "output": {"summary": "Only a summary", "critical_errors": []},
            },
        )
        self.assertEqual("invalid_record", self.error_code(missing_fields))
        no_evidence = await self.raw(
            node,
            verifier,
            "task.reply",
            {"result": "accepted", "output": self.review_report()},
        )
        self.assertEqual("invalid_arguments", self.error_code(no_evidence))
        unwritten = await self.raw(
            node,
            verifier,
            "task.reply",
            {
                "result": "accepted",
                "output": self.review_report(),
                "evidence_refs": [task_ref],
            },
        )
        self.assertEqual("invalid_reference", self.error_code(unwritten))
        missing = await self.raw(
            node,
            verifier,
            "task.reply",
            {
                "result": "accepted",
                "output": self.review_report(),
                "evidence_refs": [{"material": "facts", "id": "missing"}],
            },
        )
        self.assertIn(
            self.error_code(missing), {"invalid_reference", "not_found_or_not_visible"}
        )
        self.assertEqual(
            [],
            (await self.invoke(node, worker, "state.query", {"material": "facts"}))[
                "items"
            ],
        )
        self.assertEqual("pending", (await self.read(node, task_ref))["status"])
        fact, report = await self.accept_task_fact(node, task_ref, verifier)
        stored = await self.read(node, fact)
        self.assertEqual(
            ("active", "verified"), (stored["record_state"], stored["status"])
        )
        self.assertEqual("verifier", stored["author"]["role_id"])
        self.assertNotIn("proposal_ref", stored["domain"])
        completed = await self.read(node, task_ref)
        self.assertEqual("completed", completed["status"])
        self.assertEqual("accepted", completed["domain"]["outcome"])
        self.assertEqual(report, completed["domain"]["stage_results"][-1]["result"])
        self.assertEqual(
            [fact],
            completed["domain"]["stage_results"][-1]["evidence_refs"],
        )
        await self.finish(node, worker)

    async def test_own_candidate_retains_review_reason_and_can_be_resubmitted(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        other = await self.begin(node, "worker")
        first_task = await self.delegate_review_fact(node, worker)
        verifier = await self.begin(node, "verifier")
        self.assertEqual(first_task, verifier["task_ref"])
        needs_revision = self.review_report(
            summary="The induction step is unsupported",
            gaps=["induction: Missing implication"],
            repair_hints="Supply the missing induction implication.",
        )
        await self.reply_task(
            node,
            verifier,
            "needs_revision",
            output=needs_revision,
            reason="The induction step is unsupported",
        )
        await self.finish(node, verifier)
        await node.runtime.reconcile()
        own = (await self.invoke(node, worker, "state.get", first_task))["record"]
        self.assertEqual("completed", own["status"])
        self.assertEqual("needs_revision", own["domain"]["outcome"])
        stage = own["domain"]["stage_results"][-1]
        self.assertEqual("needs_revision", stage["outcome"])
        self.assertEqual(needs_revision, stage["result"])
        self.assertEqual([], stage["evidence_refs"])
        self.assertEqual(
            [],
            (await self.invoke(node, worker, "state.query", {"material": "facts"}))[
                "items"
            ],
        )
        denied = await self.raw(node, other, "state.get", first_task)
        self.assertEqual("not_found_or_not_visible", self.error_code(denied))
        # A rejected candidate is also never promoted into the fact graph.
        rejected_task = await self.delegate_review_fact(
            node,
            worker,
            self.entry("A fundamentally invalid candidate"),
        )
        verifier = await self.begin(node, "verifier")
        self.assertEqual(rejected_task, verifier["task_ref"])
        rejection = self.review_report(
            summary="The candidate contradicts its own hypotheses",
            critical_errors=["claim: Contradicts the stated hypotheses"],
            repair_hints="Replace the claim.",
        )
        await self.reply_task(
            node,
            verifier,
            "rejected",
            output=rejection,
            reason="Fundamentally invalid claim",
        )
        await self.finish(node, verifier)
        await node.runtime.reconcile()
        rejected = await self.read(node, rejected_task)
        self.assertEqual("completed", rejected["status"])
        self.assertEqual("rejected", rejected["domain"]["outcome"])
        self.assertEqual(rejection, rejected["domain"]["stage_results"][-1]["result"])
        self.assertEqual(
            [],
            (await self.invoke(node, worker, "state.query", {"material": "facts"}))[
                "items"
            ],
        )
        # Revision is a new flat review_fact task; the terminal task stays intact.
        fresh = await self.delegate_review_fact(
            node, worker, self.entry("Repaired lemma")
        )
        self.assertNotEqual(first_task, fresh)
        self.assertNotEqual(rejected_task, fresh)
        self.assertEqual("pending", (await self.read(node, fresh))["status"])
        self.assertEqual("completed", (await self.read(node, first_task))["status"])
        self.assertEqual("needs_revision", (await self.read(node, first_task))["domain"]["outcome"])
        self.assertEqual("completed", (await self.read(node, rejected_task))["status"])
        self.assertEqual("rejected", (await self.read(node, rejected_task))["domain"]["outcome"])
        self.assertEqual(
            [],
            (await self.invoke(node, worker, "state.query", {"material": "facts"}))[
                "items"
            ],
        )
        fact, _ = await self.accept_task_fact(node, fresh)
        self.assertEqual("Repaired lemma", (await self.read(node, fact))["domain"]["statement"])
        self.assertEqual(
            1,
            len(
                (
                    await self.invoke(
                        node, worker, "state.query", {"material": "facts"}
                    )
                )["items"]
            ),
        )
        await self.finish(node, worker)
        await self.finish(node, other)

    async def test_native_graph_edges_and_explicit_invalidation_review(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        first, _ = await self.accept_task_fact(
            node,
            await self.delegate_review_fact(
                node, worker, self.entry("Premise")
            ),
        )
        child, _ = await self.accept_task_fact(
            node,
            await self.delegate_review_fact(
                node, worker, self.entry("Consequence", [first])
            ),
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
        self.assertEqual(
            {"predecessors": "incoming"},
            node.config.states["facts"]["graph_links"],
        )
        edge_task = await self.delegate_review_fact(
            node,
            worker,
            self.entry(
                "Premise supports consequence "
                f"({first['id']} -> {child['id']})"
            ),
        )
        edge_ref, _ = await self.accept_task_edge(
            node,
            edge_task,
            {"from": first, "to": child, "type": "supports"},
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
        main = await self.begin(node, "main")
        invalidation = await self.delegate(
            node,
            main,
            "recheck",
            input={
                "reason": "Counterexample to premise found",
                "source_ref": first,
                "action": "invalidate",
                "affected_refs": [first, child],
            },
        )
        verifier = await self.begin(node, "verifier")
        self.assertEqual(invalidation, verifier["task_ref"])
        # Creating the recheck task never mutates the fact graph by itself.
        self.assertEqual("active", (await self.read(node, first))["record_state"])
        await self.commit(
            node,
            verifier,
            "state.invalidate",
            {
                **first,
                "reason": "Counterexample to premise found",
                "evidence_refs": [first],
            },
        )
        await self.reply_task(
            node,
            verifier,
            "done",
            reason="Counterexample confirmed; premise revoked",
            output={
                "outcome": "revoked",
                "report": "Checked the premise and its direct dependents; premise revoked.",
                "affected_refs": [first, child],
                "result_refs": [first],
            },
            evidence_refs=[first],
        )
        await self.finish(node, verifier)
        await node.runtime.reconcile()
        self.assertNotEqual("active", (await self.read(node, first))["record_state"])
        # Native graph does not implement a hidden cascade. The scientific review
        # workflow explicitly marks descendants and must not keep relying on them.
        self.assertEqual("verified", (await self.read(node, child))["status"])
        recheck = await self.delegate(
            node,
            main,
            "recheck",
            input={
                "reason": "Its premise is invalidated",
                "source_ref": first,
                "action": "set_status",
                "requested_status": "needs_review",
                "affected_refs": [child],
            },
        )
        verifier = await self.begin(node, "verifier")
        self.assertEqual(recheck, verifier["task_ref"])
        await self.commit(
            node,
            verifier,
            "state.set_status",
            {
                **child,
                "status": "needs_review",
                "reason": "Its premise is invalidated",
                "evidence_refs": [first],
            },
        )
        await self.reply_task(
            node,
            verifier,
            "done",
            reason="Dependent fact marked for review",
            output={
                "outcome": "marked_for_review",
                "report": "Child fact depends on the revoked premise and was marked needs_review.",
                "affected_refs": [child],
                "result_refs": [child],
            },
            evidence_refs=[first, child],
        )
        await self.finish(node, verifier)
        await node.runtime.reconcile()
        self.assertEqual("needs_review", (await self.read(node, child))["status"])
        self.assertNotIn("recheck_reports", node.config.states)
        await self.finish(node, main)
        await self.finish(node, worker)

    async def test_failed_confirmed_exit_continues_review_but_unknown_exit_cannot_overlap(
        self,
    ):
        node = await self.node()
        worker = await self.begin(node, "worker")
        task_ref = await self.delegate_review_fact(node, worker)
        first = await self.begin(node, "verifier")
        self.assertEqual(task_ref, first["task_ref"])
        await self.finish(node, first, reason="failed", confirmed=False)
        with self.assertRaises(ResearchError):
            await node.runtime.prepare_execution(
                first["instance_id"], capabilities=CAPS
            )
        self.assertEqual("pending", (await self.read(node, task_ref))["status"])
        self.assertEqual([], node.store.list_records("facts"))
        await self.finish(node, first, reason="failed", seq=3)
        second = await self.begin(node, "verifier", first["instance_id"])
        self.assertNotEqual(first["execution_id"], second["execution_id"])
        self.assertEqual(task_ref, second["task_ref"])
        await self.accept_task_fact(node, task_ref, second)
        await self.finish(node, worker, reason="failed")
        again = await self.begin(node, "worker", worker["instance_id"])
        self.assertNotEqual(worker["execution_id"], again["execution_id"])
        await self.finish(node, again)

    async def test_instance_notes_are_private_and_only_verifier_can_write_facts(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        other = await self.begin(node, "worker")
        main = await self.begin(node, "main")
        await self.invoke(
            node,
            worker,
            "workspace.write",
            {"path": "notes/plan.txt", "text": "private proof plan"},
        )
        self.assertEqual(
            "private proof plan",
            (
                await self.invoke(
                    node, worker, "workspace.read", {"path": "notes/plan.txt"}
                )
            )["text"],
        )
        for spec in (other, main):
            denied = await self.raw(
                node, spec, "workspace.read", {"path": "notes/plan.txt"}
            )
            self.assertIn(
                self.error_code(denied),
                ("workspace_file", "not_found_or_not_visible"),
            )
        for spec in (main, worker, other):
            for material in ("facts", "glossary"):
                denied = await self.raw(
                    node,
                    spec,
                    "state.append",
                    {"material": material, "entry": self.entry()},
                )
                self.assertEqual("permission_denied", self.error_code(denied))
        # Main can request re-review of a real fact without supplying new mathematics.
        fact, _ = await self.accept_task_fact(
            node, await self.delegate_review_fact(node, worker)
        )
        request = await self.delegate(
            node,
            main,
            "recheck",
            input={
                "reason": "Recheck the induction step",
                "source_ref": fact,
                "action": "set_status",
                "requested_status": "needs_review",
                "affected_refs": [fact],
            },
        )
        self.assertEqual("main", (await self.read(node, request))["author"]["role_id"])
        self.assertEqual("verified", (await self.read(node, fact))["status"])
        verifier = await self.begin(node, "verifier")
        self.assertEqual(request, verifier["task_ref"])
        await self.commit(
            node,
            verifier,
            "state.set_status",
            {
                **fact,
                "status": "needs_review",
                "reason": "Recheck the induction step",
                "evidence_refs": [fact],
            },
        )
        await self.reply_task(
            node,
            verifier,
            "done",
            reason="Recheck completed",
            output={
                "outcome": "marked_for_review",
                "report": "Inspected the fact after main's recheck request.",
                "affected_refs": [fact],
                "result_refs": [fact],
            },
            evidence_refs=[fact],
        )
        await self.finish(node, verifier)
        await node.runtime.reconcile()
        self.assertEqual("needs_review", (await self.read(node, fact))["status"])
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
        # Global route deliberations stay with the coordinator; the worker gets
        # only the bounded assignment in its bound research task input.
        research = await self.delegate(
            node,
            main,
            "research",
            input={
                "task": "Study the induction obstruction",
                "reason": "Advance route A",
            },
        )
        await node.runtime.reconcile()
        bound_worker = next(
            i
            for i in node.runtime.list_instances()
            if i["role_id"] == "worker" and i.get("task_ref") == research
        )
        worker = await self.begin(node, "worker", instance=bound_worker["instance_id"])
        self.assertEqual(research, worker["task_ref"])
        self.assertIn("Study the induction obstruction", worker["prompt"])
        hidden = await self.raw(node, worker, "state.get", self.ref("route_board", route))
        self.assertEqual("not_found_or_not_visible", self.error_code(hidden))
        self.assertEqual(
            "Study the induction obstruction",
            (await self.invoke(node, worker, "state.get", research))["record"]["domain"]["input"]["task"],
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
        await self.reply_task(
            node,
            worker,
            "done",
            output={
                "summary": "Two direct attempts exposed a missing hypothesis.",
                "refs": [self.ref("worker_reports", report)],
            },
            reason="Assigned exploration completed",
        )
        await self.finish(node, worker)
        await node.runtime.reconcile()
        self.assertEqual("completed", (await self.read(node, research))["status"])
        self.assertEqual(
            "uncertain",
            (
                await self.invoke(
                    node, main, "state.get", self.ref("worker_reports", report)
                )
            )["record"]["domain"]["continue_route"],
        )
        task = await self.delegate(
            node,
            main,
            "helper",
            input={
                "question": "Does strengthening the induction hypothesis address the gap?",
                "purpose": "Independent route assessment",
                "refs": [self.ref("route_board", route), self.ref("worker_reports", report)],
            },
        )
        await node.runtime.reconcile()
        helper = await self.begin(node, "helper")
        self.assertEqual(task, helper["task_ref"])
        denied = await self.raw(
            node, helper, "state.append", {"material": "facts", "entry": self.entry()}
        )
        self.assertIn(self.error_code(denied), {"permission_denied", "tool_forbidden"})
        self.assertIn(
            "obstacle is the induction step",
            (
                await self.invoke(node, helper, "state.get", self.ref("route_board", route))
            )["record"]["domain"]["text"],
        )
        result = {
            "body": "A stronger invariant may work; its crucial implication remains to be proved",
            "evidence_status": "unverified",
            "refs": [self.ref("route_board", route), self.ref("worker_reports", report)],
        }
        await self.reply_task(
            node,
            helper,
            "done",
            output=result,
            reason="Bounded route assessment completed",
        )
        await self.finish(node, helper)
        await node.runtime.reconcile()
        self.assertEqual("closed", node.runtime._instance(helper["instance_id"])["status"])
        obtained = await self.invoke(node, main, "state.get", task)
        self.assertEqual(
            "unverified",
            obtained["record"]["domain"]["stage_results"][-1]["result"]["evidence_status"],
        )
        self.assertEqual("completed", (await self.read(node, task))["status"])
        self.assertEqual(
            [],
            (await self.invoke(node, main, "state.query", {"material": "facts"}))[
                "items"
            ],
        )
        await self.finish(node, main)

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
                if node.config.tasks:
                    self.assertNotIn("goal", node.config.states)
                    self.assertEqual(
                        {
                            "material": "project_status",
                            "where": {
                                "domain.kind": "completion",
                                "record_state": "active",
                            },
                            "writer_roles": ["main"],
                        },
                        node.config.project["completion"],
                    )
                    self.assertIsNone(node.state.goal_material)
                    self.assertIsNone(node.state.goal_phase())
                    self.assertEqual({}, node.config.triggers)
                    task1 = await self.delegate_review_fact(
                        node, worker, self.entry("Claim covering the project target")
                    )
                    fact1, _ = await self.accept_task_fact(node, task1)
                    task2 = await self.delegate_review_fact(
                        node, worker, self.entry("Second verified fact")
                    )
                    fact2, _ = await self.accept_task_fact(node, task2)
                    await self.finish(node, worker)
                    main = await self.begin(node, "main")
                    for material in ("facts", "glossary"):
                        denied = await self.raw(
                            node,
                            main,
                            "state.append",
                            {"material": material, "entry": self.entry()},
                        )
                        self.assertEqual(
                            "permission_denied", self.error_code(denied)
                        )
                    recheck = await self.delegate(
                        node,
                        main,
                        "recheck",
                        input={
                            "reason": "A later review found a gap",
                            "source_ref": fact2,
                            "action": "set_status",
                            "requested_status": "needs_review",
                            "affected_refs": [fact2],
                        },
                    )
                    verifier = await self.begin(node, "verifier")
                    self.assertEqual(recheck, verifier["task_ref"])
                    await self.commit(
                        node,
                        verifier,
                        "state.set_status",
                        {
                            **fact2,
                            "status": "needs_review",
                            "reason": "A later review found a gap",
                            "evidence_refs": [fact2],
                        },
                    )
                    await self.reply_task(
                        node,
                        verifier,
                        "done",
                        reason="Marked fact for review",
                        output={
                            "outcome": "marked_for_review",
                            "report": "The second fact no longer qualifies as verified.",
                            "affected_refs": [fact2],
                            "result_refs": [fact2],
                        },
                        evidence_refs=[fact2],
                    )
                    await self.finish(node, verifier)
                    await node.runtime.reconcile()
                    for refs, code in (
                        ([], "invalid_record"),
                        (
                            [{"material": "tasks", "id": task1["id"]}],
                            "invalid_reference",
                        ),
                        ([fact2], "invalid_reference"),
                    ):
                        args["entry"]["domain"]["fact_refs"] = refs
                        denied = await self.raw(node, main, "state.append", args)
                        self.assertEqual(code, self.error_code(denied))
                    args["entry"]["domain"]["fact_refs"] = [fact1]
                    await self.commit(node, main, "state.append", args)
                    archived = node.store.list_records("project_status")
                    self.assertEqual(1, len(archived))
                    self.assertEqual(
                        {
                            "kind": "completion",
                            "fact_refs": [fact1],
                            "summary": "Controlled project stop",
                        },
                        archived[0]["domain"],
                    )
                    self.assertEqual("main", archived[0]["author"]["role_id"])
                    self.assertTrue(node.state.project_complete())
                    self.assertTrue(
                        (await node.runtime.status())["project_completed"]
                    )
                    self.assertIsNone(node.state.goal_phase())
                    self.assertNotIn("goal", node.config.states)
                    await self.finish(node, main)
                    await node.runtime.reconcile()
                    self.assertTrue(
                        all(
                            i["status"] == "closed"
                            for i in node.runtime.list_instances()
                        )
                    )
                else:
                    proposal = await self.propose(node, worker)
                    fact, report = await self.accept(node, proposal)
                    await self.finish(node, worker)
                    main = await self.begin(node, "main")
                    original = (await self.read(node, proposal))["domain"]
                    denied = await self.raw(
                        node,
                        main,
                        "state.propose",
                        {"material": "facts", "entry": {"domain": original}},
                    )
                    self.assertEqual(
                        "permission_denied", self.error_code(denied)
                    )
                    await phase_driver.final_review(node)
                    for refs, code in (
                        ([], "invalid_record"),
                        ([report], "invalid_reference"),
                    ):
                        args["entry"]["domain"]["fact_refs"] = refs
                        denied = await self.raw(node, main, "state.append", args)
                        self.assertEqual(code, self.error_code(denied))
                    args["entry"]["domain"]["fact_refs"] = [fact]
                    await self.commit(node, main, "state.append", args)
                    phase_driver.verify_archived_goal(node)
                    await self.finish(node, main)
                    await node.runtime.reconcile()
                    self.assertTrue(
                        all(
                            i["status"] == "closed"
                            for i in node.runtime.list_instances()
                        )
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
