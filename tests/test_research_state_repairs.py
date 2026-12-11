"""Regression tests for the audited scientific-state gaps.

Real SQLite, Runtime, permissions and tools, with controlled model decisions.
No test claims that a language model has proved a mathematical result.
"""
from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

import yaml

from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.models import Principal
import test_config as cfg
import test_factgraph_profiles as fg
import test_virtual_lab_profile as vl
import test_xean_profile_invariants as xe
import test_sciagents_profile as sa
import test_network as net

ROOT = Path(__file__).resolve().parents[1]


class MathematicalStateRepairs(unittest.IsolatedAsyncioTestCase):
    # Reuse protocol helpers, not their tests; test counts remain nonduplicated.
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

    async def definition(self, node, worker, symbol="lambda", namespace="spectrum"):
        proposal = await self.propose(node, worker, target_material="glossary", entry={"domain": {
            "symbol": symbol, "definition": "The largest eigenvalue of the specified real symmetric matrix.",
            "namespace": namespace,
        }})
        return (await self.accept(node, proposal))[0]

    async def test_glossary_is_shared_reviewed_and_precisely_referenced(self):
        for profile in ("danus", "pharos"):
            with self.subTest(profile=profile):
                node = await self.node(profile)
                worker = await self.begin(node, "worker")
                other = await self.begin(node, "worker")
                denied = await self.raw(node, worker, "state.append", {"material": "glossary", "entry": {"domain": {
                    "symbol": "lambda", "definition": "Unauthorized definition",
                }}})
                self.assertEqual("permission_denied", self.error_code(denied))
                definition = await self.definition(node, worker)
                visible = await self.invoke(node, other, "state.get", definition)
                self.assertEqual("spectrum", visible["record"]["domain"]["namespace"])
                entry = self.entry("Spectral conclusion")
                entry["domain"].update(glossary_refs=[definition], definitions={"i": "a local index"})
                fact, _ = await self.accept(node, await self.propose(node, worker, entry=entry))
                self.assertEqual([definition], (await self.read(node, fact))["domain"]["glossary_refs"])
                self.assertNotIn("assets/project/GLOSSARY.json", node.config.characters["worker"].get("required_assets", []))
                self.assertEqual([], node.runtime.extensions)

    async def test_replacing_definition_preserves_old_fact_meaning_and_blocks_new_use(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        old = await self.definition(node, worker)
        entry = self.entry("Fact using the old definition")
        entry["domain"]["glossary_refs"] = [old]
        fact, _ = await self.accept(node, await self.propose(node, worker, entry=entry))
        replacement = {"domain": {"symbol": "lambda", "definition": "A corrected explicit domain for this symbol.", "namespace": "spectrum"}}
        update = await self.propose(node, worker, target_material="glossary", change={
            "action": "replace", "id": old["id"], "replacement": replacement, "reason": "Correct definition domain",
        })
        new, _ = await self.accept(node, update)
        self.assertNotEqual(old, new)
        self.assertEqual("void", (await self.read(node, old))["record_state"])
        self.assertEqual([old], (await self.read(node, fact))["domain"]["glossary_refs"])
        result = await self.raw(node, worker, "state.propose", {"material":"facts", "entry":entry})
        self.assertEqual("invalid_reference", self.error_code(result))
        # Historical scientific records are allowed to cite the superseded version.
        history = await self.append(node, worker, "global_memory", {
            "kind": "obstacle", "claim": "The original definition was ambiguous.", "evidence": "See the two exact versions.", "refs": [old, new],
        })
        self.assertEqual([old, new], (await self.read(node, history))["domain"]["refs"])

    async def test_bibliography_correction_does_not_replace_fact_or_descendants(self):
        node = await self.node("pharos")
        worker = await self.begin(node, "worker")
        source = await self.append(node, worker, "sources", {"citation": "Misspelled title", "locator": "Theorem 3", "version": "v1"})
        entry = self.entry("Bibliographic test")
        entry["domain"]["source_refs"] = [source]
        fact, _ = await self.accept(node, await self.propose(node, worker, entry=entry))
        child, _ = await self.accept(node, await self.propose(node, worker, entry=self.entry("Dependent", [fact])))
        before = node.store.get_record("facts", fact["id"])
        corrected = await self.append(node, worker, "sources", {
            "citation": "Correctly spelled title", "locator": "Theorem 3", "version": "v1", "corrects": source,
            "correction_reason": "Bibliography typo only; the cited theorem and argument are unchanged.",
        })
        self.assertEqual(before, node.store.get_record("facts", fact["id"]))
        self.assertEqual([fact], (await self.read(node, child))["domain"]["predecessors"])
        self.assertEqual("active", (await self.read(node, source))["record_state"])
        corrections = await self.invoke(node, worker, "state.query", {"material": "sources", "where": {"domain.corrects": {"eq": source}}})
        self.assertEqual([corrected["id"]], [r["id"] for r in corrections["items"]])
        denied = await self.raw(node, worker, "state.replace", {**source, "replacement": {"domain": {"citation": "Hidden rewrite"}}})
        self.assertEqual("permission_denied", self.error_code(denied))

    async def test_shared_memory_judgments_have_evidence_and_authorship_boundaries(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        other = await self.begin(node, "worker")
        main = await self.begin(node, "main")
        memo = await self.append(node, worker, "global_memory", {
            "kind": "dead_end", "claim": "This route appears blocked.", "evidence": "An initial obstruction.",
        })
        source = await self.append(node, worker, "sources", {"citation": "Actual contrary evidence"})
        denied = await self.raw(node, worker, "state.set_status", {**memo, "status": "refuted", "reason": "Unsupported label"})
        self.assertEqual("invalid_status", self.error_code(denied))
        denied = await self.raw(node, other, "state.set_status", {**memo, "status": "refuted", "reason": "Other writer", "evidence_refs": [source]})
        self.assertIn(self.error_code(denied), ("permission_denied", "not_found_or_not_visible"))
        await self.commit(node, worker, "state.set_status", {**memo, "status": "refuted", "reason": "The obstruction was mistaken", "evidence_refs": [source]})
        self.assertEqual("refuted", (await self.read(node, memo))["status"])
        await self.commit(node, main, "state.set_status", {**memo, "status": "unverified", "reason": "Reopen this direction with the revised conditions"})
        self.assertEqual("unverified", (await self.read(node, memo))["status"])
        self.assertEqual([], node.store.list_records("facts"))

    async def test_full_review_fields_are_required_not_a_single_accept_label(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        proposal = await self.propose(node, worker)
        reviewer = await self.begin(node, "verifier")
        complete = {"proposal_ref": proposal, "outcome": "accepted", "reason": "Written argument inspected",
                    "summary": "All explicit assumptions and steps inspected", "critical_errors": [], "gaps": []}
        for missing in ("summary", "critical_errors", "gaps"):
            domain = {k: v for k, v in complete.items() if k != missing}
            result = await self.raw(node, reviewer, "state.append", {"material": "review_feedback", "entry": {"domain": domain}})
            self.assertEqual("invalid_record", self.error_code(result))
        for key, value in (("summary", ""), ("gaps", {}), ("critical_errors", None)):
            domain = {**complete, key: value}
            result = await self.raw(node, reviewer, "state.append", {"material": "review_feedback", "entry": {"domain": domain}})
            self.assertEqual("invalid_record", self.error_code(result))
        report = await self.append(node, reviewer, "review_feedback", complete)
        self.assertEqual([], (await self.read(node, report))["domain"]["gaps"])
        # A report alone does not admit a fact.
        self.assertEqual([], (await self.invoke(node, worker, "state.query", {"material":"facts"}))["items"])
        self.assertEqual("pending", (await self.read(node, proposal))["status"])

    async def test_stale_direct_premise_is_rejected_but_historical_evidence_is_allowed(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        parent, _ = await self.accept(node, await self.propose(node, worker, entry=self.entry("Premise")))
        child, _ = await self.accept(node, await self.propose(node, worker, entry=self.entry("Child", [parent])))
        await self.accept(node, await self.propose(node, worker, change={"action": "invalidate", "id": parent["id"], "reason": "Counterexample"}))
        entry = self.entry("No new fact may use this invalid premise", [parent])
        rejected = await self.raw(node, worker, "state.propose", {"material":"facts", "entry":entry})
        self.assertEqual("invalid_reference", self.error_code(rejected))
        self.assertEqual(2, len(node.store.list_records("facts")))
        self.assertEqual("verified", (await self.read(node, child))["status"], "No silent global scientific cascade")

    async def test_dependency_recheck_uses_ordinary_tasks_and_the_same_review_role(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        parent, _ = await self.accept(node, await self.propose(node, worker, entry=self.entry("Premise")))
        child, _ = await self.accept(node, await self.propose(node, worker, entry=self.entry("Child", [parent])))
        grandchild, _ = await self.accept(node, await self.propose(node, worker, entry=self.entry("Grandchild", [child])))
        await self.accept(node, await self.propose(node, worker, change={"action": "invalidate", "id": parent["id"], "reason": "A counterexample invalidates the premise"}))
        main = await self.begin(node, "main")
        task = await self.append(node, main, "recheck_tasks", {"source_ref": parent, "reason": "Inspect dependent facts", "affected_refs": [child]})
        reviewer = await self.begin(node, "verifier")
        self.assertEqual(task, reviewer["task_ref"])
        # Since trigger source is a separate list, the reviewer can inspect all facts.
        rows = await self.invoke(node, reviewer, "state.query", {"material": "facts", "filter": {"domain.predecessors": {"contains": child}}})
        self.assertEqual([grandchild["id"]], [r["id"] for r in rows["items"]])
        for affected in (child, grandchild):
            await self.commit(node, reviewer, "state.set_status", {**affected, "status": "needs_review", "reason": "Depends on withdrawn premise", "evidence_refs": [parent]})
        missing = await self.raw(node, reviewer, "state.set_status", {**task, "status": "accepted", "reason": "No report yet"})
        self.assertEqual("invalid_status", self.error_code(missing))
        report = await self.append(node, reviewer, "recheck_reports", {
            "task_ref": task, "source_ref": parent, "affected_refs": [child, grandchild],
            "outcome": "marked_for_review", "reason": "Queried predecessors with pagination; both depend on the invalid premise.",
            "result_refs": [child, grandchild],
        })
        await self.commit(node, reviewer, "state.set_status", {**task, "status": "accepted", "reason": "Requested dependency inspection completed", "evidence_refs": [report]})
        await self.finish(node, reviewer)
        for ref in (child, grandchild):
            self.assertEqual("needs_review", (await self.read(node, ref))["status"])
        self.assertIsNone(node.config.characters["verifier"].get("project_concurrency_limit"))
        self.assertEqual({"verifier": 1}, node.config.raw["triggers"]["review_dependency_changes"]["roles"])
        self.assertFalse((await node.runtime.status())["project_completed"])

    async def test_reference_conditions_do_not_accept_wrong_materials(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        source = await self.append(node, worker, "sources", {"citation": "Actual source"})
        entry = self.entry()
        entry["domain"]["glossary_refs"] = [source]
        result = await self.raw(node, worker, "state.propose", {"material":"facts", "entry":entry})
        self.assertEqual("invalid_reference", self.error_code(result))

    async def test_reference_constraints_do_not_probe_hidden_target_status(self):
        node = await self.node()
        worker = await self.begin(node, "worker")
        parent, _ = await self.accept(node, await self.propose(node, worker))
        entry = self.entry("Constrained child", [parent])
        proposal = await self.propose(node, worker, entry=entry)
        reviewer = await self.begin(node, "verifier")
        report = await self.feedback(node, reviewer, proposal, "accepted")
        principal = node.runtime.execution_principal(reviewer["execution_id"])
        narrowed = replace(principal, permission_layers=(*principal.permission_layers, {
            "read": {"facts": {"fields": ["id", "domain.statement"]}, "review_feedback": {}},
            "write": {"facts": {"actions": ["set_status"]}},
        }))
        result = await node.state.call("state.set_status", {**proposal, "status":"verified",
            "reason":"checked", "evidence_refs":[report]}, narrowed)
        self.assertEqual("rejected", result["status"])
        self.assertEqual("invalid_reference", result["error"]["code"])
        self.assertEqual("proposal", (await self.read(node, proposal))["record_state"])

    async def test_pharos_real_polynomial_computation_is_not_an_automatic_fact(self):
        node = await self.node("pharos")
        worker = await self.begin(node, "worker")
        expanded = await self.invoke(node, worker, "custom.polynomial_probe", {"operation": "expand", "factors": [["-1", "1"], ["1", "1"]]})
        self.assertEqual(["-1", "0", "1"], expanded["coefficients"])
        grid_args = {"operation": "grid_check", "coefficients": ["0", "-1", "1"], "start": -2, "stop": 3, "relation": "ge_zero"}
        grid = await self.invoke(node, worker, "custom.polynomial_probe", grid_args)
        self.assertTrue(grid["passed_on_grid"])
        evaluation = await self.invoke(node, worker, "custom.polynomial_probe", {"operation": "evaluate", "coefficients": ["0", "-1", "1"], "points": ["1/2"]})
        self.assertEqual("-1/4", evaluation["values"][0]["value"])
        record = await self.append(node, worker, "computations", {"question": "Does x(x-1)>=0 on this integer grid?", "method": "custom.polynomial_probe", "inputs": grid_args, "results": grid, "limitations": "Finite integer grid; not all real numbers."})
        self.assertTrue((await self.read(node, record))["domain"]["results"]["passed_on_grid"])
        self.assertEqual([], node.store.list_records("facts"))
        proposal = await self.propose(node, worker)
        reviewer = await self.begin(node, "verifier")
        self.assertNotIn("custom.polynomial_probe", {t["name"] for t in reviewer["tools"]})
        denied = await self.raw(node, reviewer, "state.get", record)
        self.assertIn(self.error_code(denied), ("permission_denied", "not_found_or_not_visible"))
        bad = await self.raw(node, worker, "custom.polynomial_probe", {"operation": "evaluate", "coefficients": ["__import__('os')"], "points": ["1"]})
        self.assertEqual("invalid_arguments", self.error_code(bad))
        self.assertEqual(1, len(node.store.list_records("computations")), "The tool never writes research state on its own")

    async def test_pharos_helper_cannot_finish_without_a_real_result_reference(self):
        node = await self.node("pharos")
        main = await self.begin(node, "main")
        task = await self.append(node, main, "helper_tasks", {"question": "Inspect a bounded subcase"})
        helper = await self.begin(node, "helper")
        result = await self.raw(node, helper, "state.set_status", {**task, "status": "done"})
        self.assertEqual("invalid_status", self.error_code(result))
        self.assertEqual("pending", (await self.read(node, task))["status"])


class HandoffRepairs(unittest.IsolatedAsyncioTestCase):
    async def test_virtual_lab_completion_and_individual_citation_records(self):
        case = vl.VirtualLabNative("runTest")
        await case.asyncSetUp()
        try:
            coordinator = await case.begin("coordinator")
            meeting = await case.meeting(coordinator)
            task = await case.turn_task(coordinator, meeting)
            speaker = await case.begin("statistician", task)
            bad = await case.call(speaker, "state.set_status", {**task, "status": "done"})
            self.assertEqual("invalid_status", bad["result"]["error"]["code"])
            source_refs = []
            for i in range(2):
                source_refs.append(await case.append(speaker, "sources", {
                    "task_ref": task, "title": f"Observed source {i}", "url": f"provided:source-{i}",
                    "excerpt": f"Actual evidence fragment {i}", "excerpt_kind": "provided_excerpt",
                }))
            retrieval = await case.append(speaker, "retrievals", {
                "task_ref": task, "query": "actual query", "outcome": "results", "source_refs": source_refs,
            })
            turn = await case.append(speaker, "turns", {"task_ref": task, "response": "Supported by the second document only.", "source_refs": [source_refs[1]]})
            await case.done(speaker, task, [turn])
            bad = await case.call(coordinator, "state.set_status", {**meeting, "status": "done"})
            self.assertEqual("invalid_status", bad["result"]["error"]["code"])
            summary = await case.summarize(coordinator, meeting, turn)
            self.assertEqual("done", (await case.read(coordinator, meeting))["status"])
            self.assertEqual(source_refs, (await case.read(coordinator, retrieval))["domain"]["source_refs"])
            self.assertEqual([source_refs[1]], (await case.read(speaker, turn))["domain"]["source_refs"])
        finally:
            await case.asyncTearDown()

    async def test_virtual_lab_empty_and_error_are_not_empty_document_rows(self):
        case = vl.VirtualLabNative("runTest")
        await case.asyncSetUp()
        try:
            coordinator = await case.begin("coordinator")
            task = await case.turn_task(coordinator, await case.meeting(coordinator))
            speaker = await case.begin("statistician", task)
            for outcome in ("empty", "error"):
                ref = await case.append(speaker, "retrievals", {"task_ref": task, "query": "query", "outcome": outcome, "source_refs": [], **({"error": "Observed transport failure"} if outcome == "error" else {})})
                self.assertEqual(outcome, (await case.read(coordinator, ref))["domain"]["outcome"])
            self.assertEqual([], case.node.store.list_records("sources"))
        finally:
            await case.asyncTearDown()

    async def test_xean_checks_and_blind_proof_require_outputs(self):
        case = xe.XeanNativeConfiguration("runTest")
        await case.asyncSetUp()
        try:
            note, proposal, _ = await case.candidate()
            coordinator = await case.begin("coordinator")
            task = await case.review_task(coordinator, "source", note, proposal)
            checker = await case.begin("source", task)
            bad = await case.call(checker, "state.set_status", {**task, "status": "done"})
            self.assertEqual("invalid_status", bad["result"]["error"]["code"])
            await case.check(checker, task, note, proposal, "INCONCLUSIVE")
            await case.done(checker, task)
            await case.finish(checker)
            packet, _ = await case.statement_packet(coordinator, note, proposal)
            prover = await case.begin("proof", packet)
            bad = await case.call(prover, "state.set_status", {**packet, "status": "done"})
            self.assertEqual("invalid_status", bad["result"]["error"]["code"])
            await case.append(prover, "proofs", {"proof_task_ref": packet, "joint_proof": "Explicit controlled proof attempt and limitations."})
            await case.done(prover, packet)
            self.assertEqual("done", case.node.store.get_record("proof_tasks", packet["id"])["status"])
        finally:
            await case.asyncTearDown()

    async def test_sciagents_scientific_phase_cannot_finish_without_output(self):
        case = sa.SciAgentsNative("runTest")
        await case.asyncSetUp()
        try:
            coordinator = await case.begin("coordinator")
            path, *_ = await case.native_graph(coordinator)
            task = await case.task(coordinator, path, "ontologist")
            scientist = await case.begin("ontologist", task)
            bad = await case.call(scientist, "state.set_status", {**task, "status": "done"})
            self.assertEqual("invalid_status", bad["result"]["error"]["code"])
            result = await case.output(scientist, task, "ontologist")
            await case.done(scientist, task, result)
            self.assertEqual("done", (await case.read(scientist, task))["status"])
        finally:
            await case.asyncTearDown()


class ReferenceConditionConfiguration(unittest.TestCase):
    def test_conditions_are_optional_narrow_and_visible_in_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, _, state = cfg.minimal_package(root)
            state["domain_fields"]["parent"] = {"type": "record_ref", "description": "Prior note", "reference_where": {"material": "notes", "record_state": "active"}}
            cfg.write_yaml(root / "states/notes.yaml", state)
            loaded = load_project(root)
            self.assertEqual("active", loaded.states["notes"]["domain_fields"]["parent"]["reference_where"]["record_state"])
            for bad in ({"status": []}, {"domain.secret": "x"}, {"material": "absent"}, {"record_state": "maybe"}, {}):
                state["domain_fields"]["parent"]["reference_where"] = bad
                cfg.write_yaml(root / "states/notes.yaml", state)
                with self.assertRaises(ResearchError):
                    load_project(root)
            state["domain_fields"]["parent"] = {"type": "string", "description": "Not a reference", "reference_where": {"record_state": "active"}}
            cfg.write_yaml(root / "states/notes.yaml", state)
            with self.assertRaises(ResearchError):
                load_project(root)

    def test_archived_originals_are_not_runtime_definition_sources(self):
        for profile in ("danus", "pharos"):
            c = load_project(ROOT / "examples" / profile)
            self.assertEqual({"read", "write"}, set(c.characters["verifier"]["permissions"]))
            self.assertIn("glossary", c.states)
            self.assertIn("sources", c.states)
            self.assertNotIn("external_refs", c.states["facts"]["domain_fields"])
            self.assertNotIn("verification_report", c.states["review_feedback"]["domain_fields"])
            self.assertIn("recheck_tasks", c.characters["verifier"]["permissions"]["read"])
            self.assertEqual("bound_record", c.characters["verifier"]["permissions"]["read"]["recheck_tasks"]["records"])
        self.assertNotIn("custom.polynomial_probe", load_project(ROOT / "examples/danus").tools)


class ReplicatedReferenceConditions(unittest.IsolatedAsyncioTestCase):
    async def test_both_nodes_reject_a_new_write_after_premise_revocation(self):
        case = net.NetworkTests("runTest")
        await case.asyncSetUp()
        try:
            def configure(c):
                c.states["premises"] = {"kind": "list", "scope": "shared", "domain_fields": {"text": {"type": "string", "required": True, "description": "premise"}}, "initial_status": "valid", "status_values": ["valid", "withdrawn"], "status_transitions": [{"from": ["valid"], "to": "withdrawn"}]}
                c.states["conclusions"] = {"kind": "list", "scope": "shared", "domain_fields": {"parent": {"type": "record_ref", "required": True, "description": "Direct premise", "reference_where": {"material": "premises", "record_state": "active", "status": "valid"}}}}
                for material in ("premises", "conclusions"):
                    c.characters["researcher"]["permissions"]["read"][material] = {}
                    c.characters["researcher"]["permissions"]["write"][material] = {"actions": ["append", "set_status", "invalidate"]}
            a = await case.add("a", mutate=configure)
            b = await case.add("b", a, mutate=configure)
            pa = Principal("test-project", "a", "researcher", "a-r")
            pb = Principal("test-project", "b", "researcher", "b-r")
            created = await a.state.call("state.append", {"material": "premises", "entry": {"domain": {"text": "Controlled premise"}}}, pa)
            self.assertEqual("committed", created["status"])
            parent = {"material": "premises", "id": created["result"]["record_ids"][0]}
            args = {"material": "conclusions", "entry": {"domain": {"parent": parent}}}
            self.assertEqual("committed", (await b.state.call("state.append", args, pb))["status"])
            self.assertEqual("committed", (await a.state.call("state.set_status", {**parent, "status": "withdrawn"}, pa))["status"])
            rejected = await b.state.call("state.append", args, pb, "new-conclusion-after-withdrawal")
            self.assertEqual("rejected", rejected["status"])
            self.assertIn(rejected["error"]["code"], ("invalid_reference", "candidate_rejected"), rejected)
            self.assertEqual(a.committer.head(), b.committer.head())
            self.assertEqual(1, len(a.store.list_records("conclusions")))
            self.assertEqual(1, len(b.store.list_records("conclusions")))
        finally:
            await case.asyncTearDown()
