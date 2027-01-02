"""Pinned upstream behavior through actual native runtime tools.

Scientific decisions are controlled here; no test establishes LLM mathematical
correctness or guarantees that a model obeys every instruction.
"""
from __future__ import annotations

import json
import unittest

import test_factgraph_profiles as fg


class UpstreamProfileFidelity(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fg.NativeFactGraphProfiles.asyncSetUp
    asyncTearDown = fg.NativeFactGraphProfiles.asyncTearDown
    node = fg.NativeFactGraphProfiles.node
    begin = fg.NativeFactGraphProfiles.begin
    finish = fg.NativeFactGraphProfiles.finish
    raw = fg.NativeFactGraphProfiles.raw
    invoke = fg.NativeFactGraphProfiles.invoke
    commit = fg.NativeFactGraphProfiles.commit
    ref = fg.NativeFactGraphProfiles.ref
    error_code = fg.NativeFactGraphProfiles.error_code
    read = fg.NativeFactGraphProfiles.read
    entry = fg.NativeFactGraphProfiles.entry
    propose = fg.NativeFactGraphProfiles.propose
    feedback = fg.NativeFactGraphProfiles.feedback
    accept = fg.NativeFactGraphProfiles.accept
    FACT_DOMAIN_FIELDS = fg.NativeFactGraphProfiles.FACT_DOMAIN_FIELDS
    review_input = fg.NativeFactGraphProfiles.review_input
    review_report = fg.NativeFactGraphProfiles.review_report
    delegate = fg.NativeFactGraphProfiles.delegate
    delegate_review_fact = fg.NativeFactGraphProfiles.delegate_review_fact
    reply_task = fg.NativeFactGraphProfiles.reply_task
    accept_task_fact = fg.NativeFactGraphProfiles.accept_task_fact
    accept_task_definition = fg.NativeFactGraphProfiles.accept_task_definition

    async def append(self, node, spec, material, domain):
        return self.ref(material, await self.commit(node, spec, "state.append", {
            "material": material, "entry": {"domain": domain},
        }))

    async def test_nonempty_seed_and_universal_glossary_reach_real_main_context(self):
        node = await self.node()
        path = node.config.root / "assets/project/GLOSSARY.json"
        seed = {"M_q": "The q-th project obstruction set, q a positive integer."}
        await node.edit_config({"assets/project/GLOSSARY.json": json.dumps(seed)}, node.config.version)
        main = await self.begin(node, "main")
        self.assertIn(seed["M_q"], main["prompt"])
        self.assertIn("The natural numbers. Convention: N starts at 0", main["prompt"])
        self.assertIn("macro_audit", main["system_prompt"])
        denied = await self.raw(
            node,
            main,
            "state.append",
            {"material": "facts", "entry": self.entry()},
        )
        self.assertEqual("permission_denied", self.error_code(denied))
        denied = await self.raw(
            node,
            main,
            "state.propose",
            {"material": "facts", "entry": self.entry()},
        )
        self.assertEqual("tool_forbidden", self.error_code(denied))
        task = await self.delegate(
            node,
            main,
            "review_definition",
            input={
                "symbol": "M_q",
                "definition": seed["M_q"],
                "namespace": "obstruction",
            },
        )
        definition, _ = await self.accept_task_definition(node, task)
        self.assertEqual("accepted", (await self.read(node, definition))["status"])
        self.assertEqual("verifier", (await self.read(node, definition))["author"]["role_id"])
        worker = await self.begin(node, "worker")
        self.assertIn("The field of rational numbers.", worker["prompt"])
        self.assertEqual(seed["M_q"], (await self.invoke(node, worker, "state.get", definition))["record"]["domain"]["definition"])
        self.assertEqual(seed, json.loads(path.read_text()), "Runtime authority is native state; the seed is not overwritten")
        await self.finish(node, worker)
        await self.finish(node, main)

    async def test_accepted_fact_definitions_flow_to_glossary_and_another_worker(self):
        for profile in ("danus", "pharos"):
            with self.subTest(profile=profile):
                node = await self.node(profile)
                worker = await self.begin(node, "worker")
                other = await self.begin(node, "worker")
                definition = "For each positive integer q, M_q is the explicitly specified obstruction set."
                entry = self.entry("Controlled fact introducing standing notation")
                entry["domain"]["definitions"] = {"M_q": definition}
                if node.config.tasks:
                    task_ref = await self.delegate_review_fact(
                        node, worker, entry
                    )
                    pending = await self.invoke(
                        node, other, "state.query", {"material": "facts"}
                    )
                    self.assertEqual([], pending["items"])
                    self.assertEqual(
                        [],
                        (
                            await self.invoke(
                                node,
                                worker,
                                "state.query",
                                {"material": "glossary"},
                            )
                        )["items"],
                    )
                    reviewer = await self.begin(node, "verifier")
                    self.assertEqual(task_ref, reviewer["task_ref"])
                    self.assertIn("_merge_glossary", reviewer["system_prompt"])
                    self.assertIn(
                        "zero errors AND zero gaps", reviewer["system_prompt"]
                    )
                    task = await self.read(node, task_ref)
                    candidate = task["domain"]["input"]
                    domain = {
                        key: candidate[key]
                        for key in self.FACT_DOMAIN_FIELDS
                        if key in candidate
                    }
                    fact_receipt = await self.commit(
                        node,
                        reviewer,
                        "state.append",
                        {
                            "material": "facts",
                            "entry": {"record_type": "node", "domain": domain},
                        },
                    )
                    fact_ref = self.ref("facts", fact_receipt)
                    self.assertEqual(
                        "pending", (await self.read(node, task_ref))["status"]
                    )
                    self.assertEqual(
                        [],
                        (
                            await self.invoke(
                                node,
                                worker,
                                "state.query",
                                {"material": "glossary"},
                            )
                        )["items"],
                    )
                    # Completion must not interrupt the glossary handoff.
                    self.assertEqual(
                        "running",
                        node.runtime.get_execution(reviewer["execution_id"])[
                            "status"
                        ],
                    )
                    glossary_receipt = await self.commit(
                        node,
                        reviewer,
                        "state.append",
                        {
                            "material": "glossary",
                            "entry": {
                                "domain": {
                                    "symbol": "M_q",
                                    "definition": definition,
                                    "namespace": "obstruction",
                                    "source_refs": [fact_ref],
                                }
                            },
                        },
                    )
                    glossary = self.ref("glossary", glossary_receipt)
                    self.assertEqual(
                        "pending", (await self.read(node, task_ref))["status"]
                    )
                    await self.reply_task(
                        node,
                        reviewer,
                        "accepted",
                        output=self.review_report(),
                        reason="Controlled complete symbol and proof review",
                        evidence_refs=[fact_ref, glossary],
                    )
                    self.assertEqual(
                        "running",
                        node.runtime.get_execution(reviewer["execution_id"])[
                            "status"
                        ],
                    )
                    await self.finish(node, reviewer)
                    await node.runtime.reconcile()
                    self.assertEqual(
                        "closed",
                        node.runtime._instance(reviewer["instance_id"])["status"],
                    )
                    fact = await self.read(node, fact_ref)
                    self.assertEqual(entry["domain"], fact["domain"])
                    self.assertEqual("active", fact["record_state"])
                    self.assertEqual("verified", fact["status"])
                    stored = (
                        await self.invoke(node, other, "state.get", glossary)
                    )["record"]
                    self.assertEqual(definition, stored["domain"]["definition"])
                    self.assertEqual([fact_ref], stored["domain"]["source_refs"])
                    self.assertEqual("verifier", stored["author"]["role_id"])
                    second = self.entry("Controlled downstream use", [fact_ref])
                    second["domain"]["glossary_refs"] = [glossary]
                    downstream, _ = await self.accept_task_fact(
                        node,
                        await self.delegate_review_fact(node, other, second),
                    )
                    self.assertEqual(
                        [glossary],
                        (await self.read(node, downstream))["domain"][
                            "glossary_refs"
                        ],
                    )
                    self.assertNotIn("proposals", node.config.states)
                    self.assertEqual([], node.runtime.extensions)
                    await self.finish(node, other)
                    await self.finish(node, worker)
                else:
                    proposal = await self.propose(node, worker, entry=entry)
                    pending = await self.invoke(node, other, "state.query", {"material": "facts"})
                    self.assertEqual([], pending["items"])
                    self.assertEqual([], (await self.invoke(node, worker, "state.query", {"material": "glossary"}))["items"])
                    reviewer = await self.begin(node, "verifier")
                    self.assertIn("_merge_glossary", reviewer["system_prompt"])
                    self.assertIn("zero errors AND zero gaps", reviewer["system_prompt"])
                    report = await self.feedback(node, reviewer, proposal, "accepted")
                    revision = (await self.read(node, proposal))["proposal_revision"]
                    await self.commit(node, reviewer, "state.set_status", {
                        **proposal, "status": "verified", "expected_revision": revision,
                        "reason": "Controlled complete symbol and proof review", "evidence_refs": [report],
                    })
                    # Completion must not interrupt the remaining native glossary handoff.
                    await node.runtime.reconcile()
                    self.assertEqual("running", node.runtime.get_execution(reviewer["execution_id"])["status"])
                    # This is the verifier's documented native action, not a hidden automatic hook.
                    glossary = await self.append(node, reviewer, "glossary", {
                        "symbol": "M_q", "definition": definition, "namespace": "obstruction", "source_refs": [proposal],
                    })
                    await self.finish(node, reviewer)
                    await node.runtime.reconcile()
                    self.assertEqual("closed", node.runtime._instance(reviewer["instance_id"])["status"])
                    fact = await self.read(node, proposal)
                    self.assertEqual(entry["domain"], fact["domain"])
                    self.assertEqual("active", fact["record_state"])
                    stored = (await self.invoke(node, other, "state.get", glossary))["record"]
                    self.assertEqual(definition, stored["domain"]["definition"])
                    self.assertEqual([proposal], stored["domain"]["source_refs"])
                    self.assertEqual("verifier", stored["author"]["role_id"])
                    second = self.entry("Controlled downstream use", [proposal])
                    second["domain"]["glossary_refs"] = [glossary]
                    downstream, _ = await self.accept(node, await self.propose(node, other, entry=second))
                    self.assertEqual([glossary], (await self.read(node, downstream))["domain"]["glossary_refs"])
                    self.assertNotIn("proposals", node.config.states)
                    self.assertEqual([], node.runtime.extensions)

    async def test_pending_definitions_are_not_formal_fact_dependencies(self):
        for profile in ("danus", "pharos"):
            node = await self.node(profile)
            worker = await self.begin(node, "worker")
            if node.config.tasks:
                task = await self.delegate(
                    node,
                    worker,
                    "review_definition",
                    input={
                        "symbol": "M_q",
                        "definition": "A not-yet-reviewed shared definition.",
                    },
                )
                self.assertEqual(
                    [],
                    (
                        await self.invoke(
                            node,
                            worker,
                            "state.query",
                            {"material": "glossary"},
                        )
                    )["items"],
                )
                entry = self.entry()
                entry["domain"]["glossary_refs"] = [task]
                denied = await self.raw(
                    node,
                    worker,
                    "task.delegate",
                    {
                        "rule": "review_fact",
                        "fields": {"input": self.review_input(entry)},
                    },
                )
                self.assertEqual("invalid_reference", self.error_code(denied))
                reviewer = await self.begin(node, "verifier")
                self.assertEqual(task, reviewer["task_ref"])
                await self.reply_task(
                    node,
                    reviewer,
                    "needs_revision",
                    output={
                        "summary": "Definition lacks its domain",
                        "critical_errors": [],
                        "gaps": ["M_q: Domain and range are missing"],
                        "repair_hints": "State the domain and range explicitly.",
                    },
                    reason="Definition lacks its domain",
                )
                await self.finish(node, reviewer)
                await node.runtime.reconcile()
                self.assertEqual(
                    [],
                    (
                        await self.invoke(
                            node,
                            worker,
                            "state.query",
                            {"material": "glossary"},
                        )
                    )["items"],
                )
                self.assertEqual([], node.store.list_records("facts"))
                await self.finish(node, worker)
            else:
                pending = await self.propose(node, worker, target_material="glossary", entry={"domain": {
                    "symbol": "M_q", "definition": "A not-yet-reviewed shared definition.",
                }})
                entry = self.entry()
                entry["domain"]["glossary_refs"] = [pending]
                denied = await self.raw(node, worker, "state.propose", {"material": "facts", "entry": entry})
                self.assertEqual("invalid_reference", self.error_code(denied))
                reviewer = await self.begin(node, "verifier")
                report = await self.feedback(node, reviewer, pending, "needs_revision")
                await self.commit(node, reviewer, "state.set_status", {
                    **pending, "status": "needs_revision", "reason": "Definition lacks its domain", "evidence_refs": [report],
                })
                self.assertEqual([], (await self.invoke(node, worker, "state.query", {"material": "glossary"}))["items"])

    async def test_old_review_cannot_promote_a_revised_candidate(self):
        for profile in ("danus", "pharos"):
            node = await self.node(profile)
            worker = await self.begin(node, "worker")
            if node.config.tasks:
                original_task = await self.delegate_review_fact(
                    node, worker, self.entry("Original candidate statement")
                )
                original = await self.read(node, original_task)
                reviewer = await self.begin(node, "verifier")
                self.assertEqual(original_task, reviewer["task_ref"])
                changed_task = await self.delegate_review_fact(
                    node,
                    worker,
                    self.entry(
                        "A changed statement requires a new scientific review"
                    ),
                )
                self.assertNotEqual(original_task, changed_task)
                # Task inputs are immutable after creation; the changed candidate
                # is a new flat task rather than an in-place revision.
                denied = await self.raw(
                    node,
                    worker,
                    "state.update",
                    {
                        "material": "tasks",
                        "id": original_task["id"],
                        "fields": {
                            "domain": {
                                "input": {
                                    "statement": "Mutated after creation",
                                    "proof": "A complete written argument for this controlled test.",
                                }
                            }
                        },
                    },
                )
                self.assertIn(
                    self.error_code(denied),
                    {"tool_forbidden", "permission_denied", "invalid_arguments"},
                )
                self.assertEqual(
                    "Original candidate statement",
                    (await self.read(node, original_task))["domain"]["input"][
                        "statement"
                    ],
                )
                other = await self.raw(node, reviewer, "state.get", changed_task)
                self.assertEqual(
                    "not_found_or_not_visible", self.error_code(other)
                )
                mistaken = await self.raw(
                    node,
                    reviewer,
                    "state.set_status",
                    {**changed_task, "status": "completed"},
                )
                self.assertEqual("invalid_arguments", self.error_code(mistaken))
                self.assertEqual(
                    "pending", (await self.read(node, changed_task))["status"]
                )
                fact, _ = await self.accept_task_fact(
                    node, original_task, reviewer, finish=False
                )
                self.assertEqual(
                    "Original candidate statement",
                    (await self.read(node, fact))["domain"]["statement"],
                )
                self.assertEqual(
                    "pending", (await self.read(node, changed_task))["status"]
                )
                await self.finish(node, reviewer)
                await node.runtime.reconcile()
                self.assertEqual(
                    1,
                    len(
                        (
                            await self.invoke(
                                node,
                                worker,
                                "state.query",
                                {"material": "facts"},
                            )
                        )["items"]
                    ),
                )
                second, _ = await self.accept_task_fact(
                    node,
                    changed_task,
                    await self.begin(node, "verifier"),
                )
                statements = {
                    (await self.read(node, fact))["domain"]["statement"],
                    (await self.read(node, second))["domain"]["statement"],
                }
                self.assertEqual(
                    {
                        "Original candidate statement",
                        "A changed statement requires a new scientific review",
                    },
                    statements,
                )
                await self.finish(node, worker)
            else:
                proposal = await self.propose(node, worker)
                original = await self.read(node, proposal)
                reviewer = await self.begin(node, "verifier")
                report = await self.feedback(node, reviewer, proposal, "accepted")
                changed = self.entry("A changed statement requires a new scientific review")
                await self.commit(node, worker, "state.propose", {
                    **proposal, "expected_revision": original["proposal_revision"], "entry": changed,
                })
                stale = await self.raw(node, reviewer, "state.set_status", {
                    **proposal, "status": "verified", "expected_revision": original["proposal_revision"],
                    "reason": "Stale report must not approve the changed claim", "evidence_refs": [report],
                })
                self.assertIn(self.error_code(stale), {"conflict", "trigger_disabled", "execution_not_active"})
                current = await self.read(node, proposal)
                self.assertEqual(("proposal", "pending"), (current["record_state"], current["status"]))
                self.assertGreater(current["proposal_revision"], original["proposal_revision"])
                self.assertEqual([], (await self.invoke(node, worker, "state.query", {"material": "facts"}))["items"])

    async def test_danus_exploration_helpers_cannot_publish_facts_or_finish_without_report(self):
        node = await self.node()
        main = await self.begin(node, "main")
        task = await self.delegate(
            node,
            main,
            "helper",
            input={
                "question": "Compare two textual proof mechanisms",
                "purpose": "Independent speculative exploration",
            },
        )
        await node.runtime.reconcile()
        helper = await self.begin(node, "helper")
        self.assertEqual(task, helper["task_ref"])
        self.assertIn("Never execute programs", helper["system_prompt"])
        self.assertIn("All mathematics is text-only", helper["system_prompt"])
        denied = await self.raw(node, helper, "task.reply", {"result": "done"})
        self.assertEqual("invalid_record", self.error_code(denied))
        wrong_status = await self.raw(
            node,
            helper,
            "task.reply",
            {
                "result": "done",
                "output": {
                    "body": "Report claiming verified status",
                    "evidence_status": "verified",
                },
            },
        )
        self.assertEqual("invalid_record", self.error_code(wrong_status))
        for tool in ("state.append", "state.propose"):
            for material in ("facts", "glossary"):
                denied = await self.raw(
                    node,
                    helper,
                    tool,
                    {"material": material, "entry": self.entry()},
                )
                self.assertIn(
                    self.error_code(denied),
                    {"tool_forbidden", "permission_denied"},
                )
        self.assertEqual("pending", (await self.read(node, task))["status"])
        result = {
            "body": "Two mechanisms compared; neither has a proof yet.",
            "evidence_status": "unverified",
            "refs": [],
        }
        await self.reply_task(
            node,
            helper,
            "done",
            output=result,
            reason="Bounded comparison completed",
        )
        completed = await self.read(node, task)
        self.assertEqual("completed", completed["status"])
        self.assertEqual("done", completed["domain"]["outcome"])
        stage = completed["domain"]["stage_results"][-1]
        self.assertEqual(result, stage["result"])
        self.assertEqual("unverified", stage["result"]["evidence_status"])
        viewed = await self.invoke(node, main, "state.get", task)
        self.assertEqual(
            "unverified",
            viewed["record"]["domain"]["stage_results"][-1]["result"][
                "evidence_status"
            ],
        )
        self.assertEqual(
            [],
            (await self.invoke(node, main, "state.query", {"material": "facts"}))[
                "items"
            ],
        )
        downstream = self.entry("A downstream claim may not rely on advice")
        downstream["domain"]["predecessors"] = [task]
        denied = await self.raw(
            node,
            main,
            "task.delegate",
            {
                "rule": "review_fact",
                "fields": {"input": self.review_input(downstream)},
            },
        )
        self.assertEqual("invalid_reference", self.error_code(denied))
        denied = await self.raw(
            node,
            main,
            "state.append",
            {"material": "facts", "entry": self.entry()},
        )
        self.assertEqual("permission_denied", self.error_code(denied))
        await self.finish(node, helper)
        await node.runtime.reconcile()
        self.assertEqual(
            "closed", node.runtime._instance(helper["instance_id"])["status"]
        )
        await self.finish(node, main)

    async def test_pharos_guidance_and_checkpoints_have_original_scientific_separation(self):
        node = await self.node("pharos")
        main = await self.begin(node, "main")
        worker = await self.begin(node, "worker")
        self.assertIn("all nine upstream sections", main["system_prompt"])
        self.assertIn("Before redirecting a particular worker", main["system_prompt"])
        instruction = await self.append(node, main, "expert_guidance", {
            "kind": "instruction", "text": "Use version 2; version 1 has a missing hypothesis.",
        })
        digest = await self.append(node, main, "expert_guidance", {
            "kind": "digest", "text": "Papers the expert named: version 2. Do not cite / superseded: version 1.", "refs": [instruction],
        })
        checkpoint = await self.append(node, main, "checkpoints", {
            "trigger": "Recovery audit", "text": "Complete controlled nine-section scientific snapshot; original goal preserved.",
        })
        self.assertEqual("digest", (await self.invoke(node, worker, "state.get", digest))["record"]["domain"]["kind"])
        denied = await self.raw(node, worker, "state.get", checkpoint)
        self.assertIn(self.error_code(denied), {"permission_denied", "not_found_or_not_visible"})
        for material in ("expert_guidance", "checkpoints"):
            denied = await self.raw(node, worker, "state.append", {"material": material, "entry": {"domain": {"text": "Forged instruction"}}})
            self.assertEqual("permission_denied", self.error_code(denied))
        task_ref = await self.delegate_review_fact(node, worker)
        reviewer = await self.begin(node, "verifier")
        self.assertEqual(task_ref, reviewer["task_ref"])
        self.assertIn("expert_guidance", reviewer["system_prompt"])
        self.assertIn("Do not cite", (await self.invoke(node, reviewer, "state.get", digest))["record"]["domain"]["text"])
        self.assertIn("Do not cite / superseded", main["system_prompt"])
        fact, _ = await self.accept_task_fact(node, task_ref, reviewer)
        self.assertEqual("verified", (await self.read(node, fact))["status"])
        await self.finish(node, worker)
        await self.finish(node, main)

    async def test_load_bearing_upstream_scientific_passages_are_active_input(self):
        for profile in ("danus", "pharos"):
            node = await self.node(profile)
            worker = await self.begin(node, "worker")
            main = await self.begin(node, "main")
            for passage in ("Do not fix a skill order in advance", "Prefer a deep work block" if profile == "danus" else "Spend hours on your question", "An open conjecture is not a stopping condition"):
                self.assertTrue(passage.lower() in " ".join(worker["system_prompt"].split()).lower(), passage)
            for passage in ("Delegation expands your mathematical thought", "Do not create duplicate or ceremonial tasks", "Learn and imitate successful proof strategies"):
                self.assertTrue(passage.lower() in " ".join(main["system_prompt"].split()).lower(), passage)
            worker_tools = {t["name"] for t in worker["tools"]}
            main_tools = {t["name"] for t in main["tools"]}
            self.assertNotIn("fact_submit", {t["name"] for t in worker["tools"]})
            self.assertNotIn("proposals", node.config.states)
            self.assertNotIn("state.propose", worker_tools)
            self.assertNotIn("state.propose", main_tools)
            self.assertIn("task.delegate", worker_tools)
            self.assertIn("task.reply", worker_tools)
            self.assertIn("state.append", worker_tools)
            verifier_tools = set(node.config.characters["verifier"]["tools"])
            self.assertIn("state.append", verifier_tools)
            self.assertIn("state.set_status", verifier_tools)
            self.assertIn("state.replace", verifier_tools)
            self.assertIn("state.invalidate", verifier_tools)
            self.assertIn("task.reply", verifier_tools)
            self.assertNotIn("state.propose", verifier_tools)
            self.assertNotIn("workspace.read", verifier_tools)
            helper_tools = set(node.config.characters["helper"]["tools"])
            self.assertNotIn("state.propose", helper_tools)
            self.assertIn("task.reply", helper_tools)
            verifier_prompt = (
                node.config.root
                / node.config.characters["verifier"]["prompt"]
            ).read_text()
            helper_prompt = (
                node.config.root
                / node.config.characters["helper"]["prompt"]
            ).read_text()
            self.assertIn("Verification is text-only reasoning", verifier_prompt)
            self.assertIn("All mathematics is text-only", helper_prompt)
            if profile == "danus":
                self.assertNotIn("state.append", helper_tools)
                self.assertIn("Text-only mathematics", worker["system_prompt"])
                self.assertIn("所有数学工作只用文本推理", main["system_prompt"])
            else:
                self.assertIn("custom.polynomial_probe", worker_tools)
                self.assertNotIn("custom.polynomial_probe", verifier_tools)
                self.assertNotIn("custom.polynomial_probe", helper_tools)
                self.assertIn("no finite probe proves a universal claim", main["system_prompt"])
            await self.finish(node, worker)
            await self.finish(node, main)
