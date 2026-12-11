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
        proposal = self.ref("glossary", await self.commit(node, main, "state.propose", {
            "material": "glossary", "entry": {"domain": {
                "symbol": "M_q", "definition": seed["M_q"], "namespace": "obstruction",
            }},
        }))
        denied = await self.raw(node, main, "state.propose", {"material": "facts", "entry": self.entry()})
        self.assertEqual("permission_denied", self.error_code(denied))
        definition, _ = await self.accept(node, proposal)
        self.assertEqual(proposal, definition)
        self.assertEqual("accepted", (await self.read(node, definition))["status"])
        worker = await self.begin(node, "worker")
        self.assertIn("The field of rational numbers.", worker["prompt"])
        self.assertEqual(seed["M_q"], (await self.invoke(node, worker, "state.get", definition))["record"]["domain"]["definition"])
        self.assertEqual(seed, json.loads(path.read_text()), "Runtime authority is native state; the seed is not overwritten")

    async def test_accepted_fact_definitions_flow_to_glossary_and_another_worker(self):
        for profile in ("danus", "pharos"):
            with self.subTest(profile=profile):
                node = await self.node(profile)
                worker = await self.begin(node, "worker")
                other = await self.begin(node, "worker")
                definition = "For each positive integer q, M_q is the explicitly specified obstruction set."
                entry = self.entry("Controlled fact introducing standing notation")
                entry["domain"]["definitions"] = {"M_q": definition}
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
        task = self.ref("helper_tasks", await self.commit(node, main, "task.delegate", {
            "rule": "bounded_helper_task",
            "fields": {"question": "Compare two textual proof mechanisms", "purpose": "Independent speculative exploration"},
        }))
        helper = await self.begin(node, "helper")
        self.assertEqual(task, helper["task_ref"])
        self.assertIn("Never execute programs", helper["system_prompt"])
        denied = await self.raw(node, helper, "task.reply", {"result": "done"})
        self.assertEqual("invalid_status", self.error_code(denied))
        for tool in ("state.append", "state.propose"):
            denied = await self.raw(node, helper, tool, {"material": "facts", "entry": self.entry()})
            self.assertIn(self.error_code(denied), {"tool_forbidden", "permission_denied"})
        result = await self.append(node, helper, "helper_results", {
            "task_ref": task, "body": "Two mechanisms compared; neither has a proof yet.", "evidence_status": "unverified",
        })
        await self.commit(node, helper, "task.reply", {"result": "done", "evidence_refs": [result]})
        self.assertEqual("unverified", (await self.invoke(node, main, "state.get", result))["record"]["domain"]["evidence_status"])
        await node.runtime.reconcile()
        self.assertEqual("stopping", node.runtime.get_execution(helper["execution_id"])["status"], "Default completion remains immediate")
        await self.finish(node, helper)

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
        proposal = await self.propose(node, worker)
        reviewer = await self.begin(node, "verifier")
        self.assertIn("expert_guidance", reviewer["system_prompt"])
        self.assertIn("Do not cite", (await self.invoke(node, reviewer, "state.get", digest))["record"]["domain"]["text"])
        self.assertIn("Do not cite / superseded", main["system_prompt"])

    async def test_load_bearing_upstream_scientific_passages_are_active_input(self):
        for profile in ("danus", "pharos"):
            node = await self.node(profile)
            worker = await self.begin(node, "worker")
            main = await self.begin(node, "main")
            for passage in ("Do not fix a skill order in advance", "Prefer a deep work block" if profile == "danus" else "Spend hours on your question", "An open conjecture is not a stopping condition"):
                self.assertTrue(passage.lower() in " ".join(worker["system_prompt"].split()).lower(), passage)
            for passage in ("Delegation expands your mathematical thought", "Do not create duplicate or ceremonial tasks", "Learn and imitate successful proof strategies"):
                self.assertTrue(passage.lower() in " ".join(main["system_prompt"].split()).lower(), passage)
            self.assertIn("state.propose", {t["name"] for t in worker["tools"]})
            self.assertNotIn("fact_submit", {t["name"] for t in worker["tools"]})
            self.assertNotIn("proposals", node.config.states)
