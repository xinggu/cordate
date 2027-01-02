"""Second-pass upstream scenarios: real runtime/ACL, controlled science and HTTP."""
from __future__ import annotations

import json
from pathlib import Path
import re
import yaml
import unittest


import test_factgraph_profiles as fg
import test_storm_profile as st
import test_xean_profile_invariants as xe
from cordate.errors import ResearchError


class MathematicalInputFidelity(unittest.IsolatedAsyncioTestCase):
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

    async def test_upstream_verifier_has_no_main_goal_preferences_or_user_message_input(self):
        for profile in ("danus", "pharos"):
            node = await self.node(profile)
            await node.edit_config({"assets/project/OPERATOR.md": "PRIVATE_MAIN_PREFERENCES"}, node.config.version)
            main = await self.begin(node, "main")
            self.assertIn("PRIVATE_MAIN_PREFERENCES", main["prompt"])
            worker = await self.begin(node, "worker")
            self.assertNotIn("PRIVATE_MAIN_PREFERENCES", worker["prompt"])
            if node.config.tasks:
                task_ref = await self.delegate_review_fact(node, worker)
                await node.runtime.reconcile()
                iid = next(
                    i["instance_id"]
                    for i in node.runtime.list_instances()
                    if i["role_id"] == "verifier" and i["status"] == "idle"
                )
                await node.send_message(
                    iid,
                    "UNRELATED_OPERATOR_CHAT",
                    operation_id="isolated-message",
                )
                reviewer = await self.begin(node, "verifier", iid)
                self.assertEqual(task_ref, reviewer["task_ref"])
                self.assertNotIn("PRIVATE_MAIN_PREFERENCES", reviewer["prompt"])
                self.assertNotIn("ALPHA-actual-project", reviewer["prompt"])
                self.assertNotIn("UNRELATED_OPERATOR_CHAT", reviewer["prompt"])
                denied = await self.raw(
                    node, reviewer, "state.query", {"material": "user_messages"}
                )
                self.assertEqual("permission_denied", self.error_code(denied))
                for material in ("global_memory", "project_status"):
                    denied = await self.raw(
                        node, reviewer, "state.query", {"material": material}
                    )
                    self.assertIn(
                        self.error_code(denied),
                        ("permission_denied", "not_found_or_not_visible"),
                    )
                denied = await self.raw(
                    node, reviewer, "custom.read_asset", {"path": "project.yaml"}
                )
                self.assertIn(
                    self.error_code(denied),
                    {"permission_denied", "asset_not_allowed"},
                )
                await self.finish(node, reviewer)
                await self.finish(node, worker)
                await self.finish(node, main)
            else:
                proposal = await self.propose(node, worker)
                await node.runtime.reconcile()
                iid = next(i["instance_id"] for i in node.runtime.list_instances() if i["role_id"] == "verifier" and i["status"] == "idle")
                await node.send_message(iid, "UNRELATED_OPERATOR_CHAT", operation_id="isolated-message")
                reviewer = await self.begin(node, "verifier", iid)
                self.assertEqual(proposal, reviewer["task_ref"])
                self.assertNotIn("PRIVATE_MAIN_PREFERENCES", reviewer["prompt"])
                self.assertNotIn("ALPHA-actual-project", reviewer["prompt"])
                self.assertNotIn("UNRELATED_OPERATOR_CHAT", reviewer["prompt"])
                denied = await self.raw(node, reviewer, "state.query", {"material": "user_messages"})
                self.assertEqual("permission_denied", self.error_code(denied))
                denied = await self.raw(node, reviewer, "custom.read_asset", {"path": "project.yaml"})
                self.assertIn(self.error_code(denied), {"permission_denied", "asset_not_allowed"})

    async def test_worker_can_match_its_specific_assignment_using_trusted_self_identity(self):
        for profile in ("danus", "pharos"):
            node = await self.node(profile)
            first = await self.begin(node, "worker")
            second = await self.begin(node, "worker")
            own_id = re.search(r"本轮实例编号为 (instance_[a-f0-9]+)", first["prompt"]).group(1)
            self.assertEqual(first["instance_id"], own_id)
            self.assertNotIn(second["instance_id"], first["prompt"])
            finding = self.ref("global_memory", await self.commit(node, first, "state.append", {
                "material": "global_memory", "entry": {"domain": {"kind": "obstacle", "claim": "A controlled obstacle in this branch", "evidence": "The missing implication is explicit"}},
            }))
            main = await self.begin(node, "main")
            author = (await self.invoke(node, main, "state.get", finding))["record"]["author"]["id"]
            self.assertEqual(own_id, author)
            if node.config.tasks:
                await self.finish(node, first)
                await self.finish(node, second)
                first_task = await self.delegate(
                    node,
                    main,
                    "research",
                    input={"task": "Resolve this exact worker's obstacle"},
                    target=author,
                )
                second_task = await self.delegate(
                    node,
                    main,
                    "research",
                    input={"task": "A different worker's assignment"},
                    target=second["instance_id"],
                )
                await node.runtime.reconcile()
                re_first = await self.begin(node, "worker", first["instance_id"])
                re_second = await self.begin(node, "worker", second["instance_id"])
                self.assertEqual(first_task, re_first["task_ref"])
                self.assertEqual(second_task, re_second["task_ref"])
                self.assertIn("Resolve this exact worker's obstacle", re_first["prompt"])
                self.assertNotIn("A different worker's assignment", re_first["prompt"])
                self.assertIn("A different worker's assignment", re_second["prompt"])
                hidden = await self.raw(node, re_first, "state.get", second_task)
                self.assertEqual("not_found_or_not_visible", self.error_code(hidden))
                await self.finish(node, re_first)
                await self.finish(node, re_second)
                await self.finish(node, main)
            else:
                for assignee, task in [(author, "Resolve this exact worker's obstacle"), (second["instance_id"], "A different worker's assignment")]:
                    await self.commit(node, main, "state.append", {"material": "assignments", "entry": {"domain": {"assignee": assignee, "task": task}}})
                matches = await self.invoke(node, first, "state.query", {"material": "assignments", "where": {"domain.assignee": {"in": [own_id, "workers", "*"]}}, "sort": [{"field": "created_at", "direction": "desc"}]})
                self.assertEqual(["Resolve this exact worker's obstacle"], [r["domain"]["task"] for r in matches["items"]])

    async def test_main_retains_its_thread_while_worker_rounds_start_fresh(self):
        for profile in ("danus", "pharos"):
            node = await self.node(profile)
            for role in ("main", "worker"):
                spec = await self.begin(node, role)
                self.assertEqual("new", spec["session"]["action"])
                await node.runtime.report_execution(spec["execution_id"], {
                    "kind": "finished", "report_seq": 2, "reason": "completed", "ended_confirmed": True,
                    "session_id": role + "-durable-session", "usage": {"tokens": 10, "execution_seconds": 0.01},
                })
                again = await self.begin(node, role, spec["instance_id"])
                self.assertEqual("resume" if role == "main" else "new", again["session"]["action"])
                if role == "main":
                    self.assertEqual("main-durable-session", again["session"]["id"])

    async def test_generic_paper_reading_is_delegated_to_the_executor_without_profile_tools(self):
        for profile in ("danus", "pharos"):
            node = await self.node(profile)
            worker = await self.begin(node, "worker")
            self.assertNotIn("read_arxiv", node.config.tools)
            self.assertNotIn("read_arxiv", {t["name"] for t in worker["tools"]})
            self.assertIn("provided by your executor", worker["system_prompt"])
            self.assertIn("exact paper version", worker["system_prompt"])
            self.assertIn("source gap", worker["system_prompt"])
            self.assertFalse((node.config.root / "tools/scripts/arxiv.py").exists())

    async def test_pharos_helper_can_read_assigned_route_reports_but_workers_only_their_own(self):
        node = await self.node("pharos")
        worker = await self.begin(node, "worker")
        other = await self.begin(node, "worker")
        main = await self.begin(node, "main")
        report = self.ref("worker_reports", await self.commit(node, worker, "state.append", {
            "material": "worker_reports", "entry": {"record_type": "message", "domain": {"body": "Route frontier and concrete obstruction", "continue_route": "uncertain"}},
        }))
        denied = await self.raw(node, other, "state.get", report)
        self.assertEqual("not_found_or_not_visible", self.error_code(denied))
        self.assertIsNone((await self.read(node, report)).get("thread_ref"))
        route = await self.commit(
            node,
            main,
            "state.append",
            {
                "material": "route_board",
                "entry": {
                    "domain": {
                        "text": "Route A frontier is blocked by the stated obstruction.",
                        "reason": "A controlled route snapshot for helper context.",
                    }
                },
            },
        )
        task = await self.delegate(
            node,
            main,
            "helper",
            input={
                "question": "Digest the route report " + report["id"],
                "purpose": "Read the actual worker evidence",
                "refs": [report, self.ref("route_board", route)],
            },
        )
        await node.runtime.reconcile()
        helper = await self.begin(node, "helper")
        self.assertEqual(task, helper["task_ref"])
        actual = await self.invoke(node, helper, "state.get", report)
        self.assertIn("concrete obstruction", actual["record"]["domain"]["body"])
        route_view = await self.invoke(
            node, helper, "state.get", self.ref("route_board", route)
        )
        self.assertIn("Route A frontier", route_view["record"]["domain"]["text"])
        await self.reply_task(
            node,
            helper,
            "done",
            output={
                "body": "The worker report names the exact obstruction; the route snapshot is consistent.",
                "evidence_status": "unverified",
                "refs": [report, self.ref("route_board", route)],
            },
            reason="Report read and digested",
        )
        await self.finish(node, helper)
        await node.runtime.reconcile()
        self.assertEqual("completed", (await self.read(node, task))["status"])
        await self.finish(node, worker)
        await self.finish(node, other)
        await self.finish(node, main)


class XeanSearchFidelity(unittest.IsolatedAsyncioTestCase):
    async def fixture(self):
        case = xe.XeanNativeConfiguration("runTest")
        await case.asyncSetUp(); self.addAsyncCleanup(case.asyncTearDown)
        return case

    async def test_explorer_is_assigned_not_a_concurrent_persistent_loop_and_failure_reuses_turn(self):
        case = await self.fixture()
        self.assertFalse(any(i["role_id"] == "explorer" for i in case.node.runtime.list_instances()))
        settings = json.loads((case.root / "assets/research.json").read_text())
        original = (xe.EXAMPLE / "assets/upstream/src/policy/settings.ts").read_text()
        cap = int(re.search(r"maxExplorerTurns:.*?default\((\d+)\)", original).group(1))
        self.assertEqual(cap, settings["max_explorer_turns"])
        worker = await case.explorer_round()
        task = worker["task_ref"]
        no_output = await case.call(worker, "state.set_status", {**task, "status": "done"})
        self.assertEqual("invalid_arguments", no_output["result"]["error"]["code"])
        await case.finish(worker, reason="failed")
        retry = await case.begin("explorer", task)
        self.assertEqual(worker["instance_id"], retry["instance_id"])
        self.assertEqual(
            1,
            sum(
                record["domain"].get("kind") == "exploration"
                for record in case.node.store.list_records("tasks")
            ),
        )
        note = await case.append(retry, "notes", {"text": "A controlled partial result", "summary": "A partial result, not a solution", "kind": "claim", "support_refs": []}, record_type="node")
        await case.done(retry, task); await case.finish(retry)
        await case.node.runtime.reconcile()
        self.assertFalse(any(i["role_id"] == "explorer" and i["status"] != "closed" for i in case.node.runtime.list_instances()))
        coordinator = await case.begin("coordinator")
        # The original coordinator chooses verification from notes without needing explorer proposals.
        proposal = await case.append(coordinator, "proposals", {"target_material": "facts", "action": "append", "candidate": {"record_type": "node", "domain": {"text": "A controlled partial result", "note_ref": note, "support_refs": [], "completion_candidate": False}}})
        review = await case.review_task(coordinator, "source", note, proposal)
        self.assertEqual("pending", case.node.store.get_record("tasks", review["id"])["status"])
        self.assertFalse(any(i["role_id"] == "explorer" and i["status"] != "closed" for i in case.node.runtime.list_instances()))

    async def test_checker_reads_exact_packet_without_unrelated_proofs_or_hot_edited_goal(self):
        case = await self.fixture()
        note, proposal, _ = await case.candidate()
        coordinator = await case.begin("coordinator")
        original_goal = case.node.store.get_record("search_runs", case.run_ref["id"])["domain"]["problem"]
        project = yaml.safe_load(case.node.read_config_file("project.yaml"))
        project["problem"] = "UNRELATED_HOT_EDITED_GOAL"
        await case.node.edit_config({"project.yaml": yaml.safe_dump(project)}, case.node.config.version)
        review = await case.review_task(coordinator, "source", note, proposal)
        checker = await case.begin("source", review)
        self.assertNotIn("UNRELATED_HOT_EDITED_GOAL", checker["prompt"])
        packet = await case.read(checker, "tasks", review["id"])
        self.assertEqual(original_goal, packet["domain"]["input"]["problem"])
        self.assertIn(xe.ORIGINAL, packet["domain"]["input"]["note_text"])
        note_metadata = await case.read(checker, "notes", note["id"])
        self.assertNotIn("text", note_metadata["domain"])
        extra = await case.node.state.call("state.append", {"material": "notes", "entry": {"record_type": "node", "domain": {
            "text": "UNRELATED_CERTIFIED_PROOF", "kind": "source", "support_refs": [],
            "external_verification": {"source": "Other system", "report": "UNRELATED_CERTIFICATION_ARGUMENT"},
        }}}, case.node.operator())
        unrelated = await case.read(checker, "notes", extra["result"]["record_ids"][0])
        self.assertNotIn("UNRELATED_CERTIFICATION_ARGUMENT", json.dumps(unrelated))
        candidate_metadata = await case.read(checker, "proposals", proposal["id"])
        self.assertNotIn("candidate", candidate_metadata.get("domain", {}))
        hidden = await case.call(checker, "state.get", {**note, "fields": ["domain.text"]})
        self.assertIn(case.assert_denied(hidden)["code"], {"permission_denied", "read_denied", "not_found_or_not_visible"})

    async def test_external_certification_cannot_be_forged_by_explorer(self):
        case = await self.fixture()
        worker = await case.explorer_round()
        domain = {"text": "An externally supplied mathematical premise", "summary": "Exact declared premise", "detailed_summary": "All its hypotheses and limitations", "kind": "source", "support_refs": [], "external_verification": {"source": "Trusted external system", "report": "Its actual signed review"}}
        denied = await case.call(worker, "state.append", {"material": "notes", "entry": {"record_type": "node", "domain": domain}})
        self.assertEqual("permission_denied", case.assert_denied(denied)["code"])
        receipt = await case.node.state.call("state.append", {"material": "notes", "entry": {"record_type": "node", "domain": domain}}, case.node.operator())
        self.assertEqual("committed", receipt["status"])
        coordinator = await case.begin("coordinator")
        record = await case.read(coordinator, "notes", receipt["result"]["record_ids"][0])
        self.assertEqual(domain["external_verification"], record["domain"]["external_verification"])
        self.assertNotEqual("explorer", record["author"].get("role_id"))

    async def test_exploration_accepts_unreviewed_support_but_rejects_dead_support(self):
        case = await self.fixture()
        explorer = await case.explorer_round()
        parent = await case.append(explorer, "notes", {"text": "A provisional premise", "kind": "claim", "support_refs": []}, record_type="node")
        child = await case.append(explorer, "notes", {"text": "Exploration depending on a provisional premise", "kind": "claim", "support_refs": [parent]}, record_type="node")
        self.assertEqual([parent], (await case.read(explorer, "notes", child["id"]))["domain"]["support_refs"])
        coordinator = await case.begin("coordinator")
        await case.mutate(coordinator, "state.set_status", {**parent, "status": "dead", "reason": "Controlled independent counterexample"})
        denied = await case.call(explorer, "state.append", {"material": "notes", "entry": {"record_type": "node", "domain": {"text": "Invalid new use of a dead premise", "kind": "claim", "support_refs": [parent]}}})
        self.assertEqual("invalid_reference", case.assert_denied(denied)["code"])
        self.assertEqual([parent], (await case.read(explorer, "notes", child["id"]))["domain"]["support_refs"], "Historical bodies are not silently rewritten")

    async def test_requirements_failure_preserves_mathematical_verification(self):
        case = await self.fixture()
        note, proposal, entry = await case.candidate()
        coordinator = await case.begin("coordinator")
        verified_by = []
        for role in ("source", "correctness"):
            task = await case.review_task(coordinator, role, note, proposal)
            checker = await case.begin(role, task)
            verified_by.append(await case.check(checker, task, note, proposal, "PASS"))
            await case.done(checker, task); await case.finish(checker)
        await case.mutate(coordinator, "state.set_status", {**note, "status": "verified", "reason": "Source and correctness pass over valid support", "evidence_refs": verified_by})
        task = await case.review_task(coordinator, "requirements", note, proposal)
        checker = await case.begin("requirements", task)
        failure = await case.check(checker, task, note, proposal, "FAIL")
        await case.done(checker, task); await case.finish(checker)
        await case.mutate(coordinator, "state.set_status", {**proposal, "status": "rejected", "reason": "Correct mathematics does not meet the full task", "evidence_refs": [failure]})
        self.assertEqual("verified", (await case.read(coordinator, "notes", note["id"]))["status"])
        self.assertEqual([], case.node.store.list_records("campaign"))
        self.assertFalse((await case.node.runtime.status())["project_completed"])

    async def test_turn_limit_is_unresolved_completion_after_last_review_not_a_fake_solution(self):
        case = await self.fixture()
        settings = {"max_explorer_turns": 1, "verify_on_solution": True}
        await case.node.edit_config({"assets/research.json": json.dumps(settings)}, case.node.config.version)
        note, proposal, _ = await case.candidate()
        coordinator = await case.begin("coordinator")
        run = case.node.store.get_record("search_runs", case.run_ref["id"])
        self.assertEqual(1, run["domain"]["max_explorer_turns"])
        self.assertTrue(run["domain"]["verify_on_solution"])
        review = await case.review_task(coordinator, "source", note, proposal)
        checker = await case.begin("source", review)
        self.assertFalse((await case.node.runtime.status())["project_completed"])
        report = await case.check(checker, review, note, proposal, "INCONCLUSIVE")
        await case.done(checker, review); await case.finish(checker)
        await case.mutate(coordinator, "state.set_status", {**proposal, "status": "needs_revision", "reason": "Unresolved source applicability", "evidence_refs": [report]})
        exploration = next(
            record
            for record in case.node.store.list_records("tasks")
            if record["domain"].get("kind") == "exploration"
        )
        await case.mutate(coordinator, "state.set_status", {**case.run_ref, "status": "finished", "reason": "turn-limit: exact source applicability remains unresolved", "evidence_refs": [report, {"material": "tasks", "id": exploration["id"]}]})
        await case.finish(coordinator); await case.node.runtime.reconcile()
        self.assertTrue((await case.node.runtime.status())["project_completed"])
        self.assertEqual([], case.node.store.list_records("campaign"))
        self.assertEqual([], case.node.store.list_records("facts"))


class StormInputFidelity(unittest.IsolatedAsyncioTestCase):
    async def fixture(self):
        case = st.StormNativeNode("runTest")
        await case.asyncSetUp(); self.addAsyncCleanup(case.asyncTearDown)
        return case

    async def test_actual_plain_branch_omits_persona_instruction_and_other_sources(self):
        case = await self.fixture(); coordinator = await case.begin("coordinator")
        selected = await case.source(coordinator, "SELECTED")
        other = await case.source(coordinator, "UNRELATED_SECRET_EVIDENCE")
        task = await case.task(coordinator, "interviewer_plain", sources=[selected], perspective="")
        interviewer = await case.begin("interviewer_plain", task)
        self.assertIn((st.EXAMPLE / "prompts/AskQuestion.md").read_text().strip(), interviewer["system_prompt"])
        self.assertNotIn("you have specific focus", interviewer["system_prompt"])
        self.assertNotIn("UNRELATED_SECRET_EVIDENCE", interviewer["prompt"])
        packet = (await case.tool(interviewer, "state.get", task))["record"]
        self.assertIn("SELECTED", packet["domain"]["input"]["evidence_text"])
        unrelated = (await case.tool(interviewer, "state.get", other))["record"]
        self.assertNotIn("excerpt", unrelated.get("domain", {}))
        with_persona = await case.task(coordinator, "interviewer", sources=[selected], perspective="A numerical analyst")
        writer = await case.begin("interviewer", with_persona)
        self.assertIn((st.EXAMPLE / "prompts/AskQuestionWithPersona.md").read_text().strip(), writer["system_prompt"])
        self.assertIn("max_perspectives + 1", coordinator["system_prompt"])

    async def test_related_outlines_use_executor_reading_not_an_added_profile_tool(self):
        case = await self.fixture(); coordinator = await case.begin("coordinator")
        self.assertNotIn("wikipedia_outline", case.node.config.tools)
        self.assertIn("native browsing/reading capabilities", coordinator["system_prompt"])
        self.assertIn("no invented outline", coordinator["system_prompt"])
        self.assertIn("pass N/A", coordinator["system_prompt"])
        self.assertFalse((case.root / "tools/scripts/wikipedia.py").exists())

    async def test_upstream_defaults_and_independent_lead_polish_inputs(self):
        import ast
        case = await self.fixture()
        settings = json.loads((case.root / "assets/research.json").read_text())
        tree = ast.parse((st.EXAMPLE / "assets/upstream/knowledge_storm/storm_wiki/engine.py").read_text())
        args = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "STORMWikiRunnerArguments")
        original = {n.target.id: next(k.value.value for k in n.value.keywords if k.arg == "default") for n in args.body
                    if isinstance(n, ast.AnnAssign) and isinstance(n.value, ast.Call) and any(k.arg == "default" for k in n.value.keywords)}
        for adapted, upstream in {"max_perspectives": "max_perspective", "max_turns": "max_conv_turn", "max_search_queries": "max_search_queries_per_turn", "search_top_k": "search_top_k", "retrieve_top_k": "retrieve_top_k"}.items():
            self.assertEqual(original[upstream], settings[adapted])
        self.assertFalse(settings["remove_duplicate"])
        coordinator = await case.begin("coordinator")
        self.assertIn("EXACT SAME original body", coordinator["system_prompt"])
        section = await case.execute(coordinator, "section_writer", output="# Original body\nA supported conditional statement.")
        lead = await case.execute(coordinator, "lead_writer", inputs=[section], output="LEAD_ONLY_DISTINCT_OUTPUT")
        polish_task = await case.task(coordinator, "polisher", inputs=[section])
        polisher = await case.begin("polisher", polish_task)
        self.assertNotIn("LEAD_ONLY_DISTINCT_OUTPUT", polisher["prompt"])
        denied = await case.raw(polisher, "state.get", lead)
        self.assertEqual("not_found_or_not_visible", case.code(denied))
        tasks = case.node.store.list_records("tasks")
        lead_task = next(t for t in tasks if t["domain"]["kind"] == "lead_writer")
        actual = case.node.store.get_record("tasks", polish_task["id"])
        self.assertEqual(
            lead_task["domain"]["input"]["input_text"],
            actual["domain"]["input"]["input_text"],
        )
