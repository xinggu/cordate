"""Handoff-level outcomes drive the existing task, material, and Flow paths."""

import copy
import unittest

from cordate.config import load_project
from cordate.errors import ResearchError

import test_runtime
from test_runtime import CAPS, dump


class HandoffResults(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        case = self.case = test_runtime.RuntimeTests()
        await case.asyncSetUp()
        self.addAsyncCleanup(case.asyncTearDown)
        self.call_number = 0
        case.notes["status_values"].append("other")
        dump(case.root / "states/notes.yaml", case.notes)
        dump(case.root / "states/facts.yaml", {
            "kind": "graph", "domain_fields": case.notes["domain_fields"],
            "status_values": ["accepted", "pending_review", "needs_revision"],
            "initial_status": "accepted", "proposal": {"pending": "pending_review", "returned": ["needs_revision"]},
            "status_transitions": [
                {"from": ["pending_review"], "to": "accepted"},
                {"from": ["pending_review"], "to": "needs_revision"},
            ],
        })
        case.role["permissions"]["read"]["facts"] = {}
        case.role["permissions"]["propose"] = {"facts": {}}
        dump(case.root / "characters/verifier.yaml", {
            "prompt": "prompts/role.md",
            "permissions": {
                "read": {material: {} for material in ("notes", "facts")},
                "write": {material: {"records": "bound_record", "actions": ["set_status"]} for material in ("notes", "facts")},
            },
            "task_completion": {"material": "notes", "status_in": ["other"]},
        })
        case.project["deployment"]["defaults"] = {"model": "test-model"}
        case.project["deployment"]["instance_groups"]["verification"] = {
            "character": "verifier", "max_concurrent": 2, "executor": "api",
            "limits": {"round": {"token_limit": 100}},
        }
        case.project["triggers"] = {
            "facts_review": {"material": "facts", "roles": {"verifier": 1}, "result": "review"},
            "review_notes": {"material": "notes", "where": {"status": "pending"},
                             "roles": {"verifier": 1}, "result": ["done"]},
        }

    async def call(self, spec, tool, args):
        self.call_number += 1
        runtime, eid = self.case.runtime, spec["execution_id"]
        return await self.case.tools.invoke(tool, args, runtime.execution_principal(eid),
                                            f"handoff-result-{self.call_number}", toolset=runtime.execution_toolset(eid))

    def committed(self, receipt):
        self.assertEqual("completed", receipt["status"], receipt)
        self.assertEqual("committed", receipt["result"]["status"], receipt)
        return receipt["result"]["result"]

    def rejected(self, receipt):
        if receipt["status"] == "failed":
            return receipt["error"]["code"]
        self.assertEqual("rejected", receipt["result"]["status"], receipt)
        return receipt["result"]["error"]["code"]

    async def delegate(self, spec, rule, **changes):
        result = self.committed(await self.call(spec, "task.delegate", {
            "rule": rule, "fields": {"body": "New proof"}, **changes,
        }))
        return result["record_ids"][0]

    async def workers(self, ref):
        await self.case.runtime.reconcile()
        return [await self.case.begin(row["instance_id"]) for row in self.case.runtime.list_instances()
                if row.get("task_ref") == ref and row["status"] == "idle"]

    async def test_same_role_resolves_notes_and_review_without_rewriting_legacy_completion(self):
        case = self.case
        await case.flow([
            {"id": "submit"},
            {"id": "revise_or_finish", "wait_for": {
                "trigger": "facts_review", "required": True,
                "repeat_on": ["needs_revision"], "finish_on": ["accepted"],
            }},
            {"id": "publish"},
        ])
        self.assertEqual({"record_state": "proposal", "status": "pending_review"},
                         dict(case.config.triggers["facts_review"]["where"]))
        self.assertNotIn("where", case.config.source_document("agents.yaml")["triggers"]["facts_review"])
        self.assertEqual("test-model", case.config.resolve("verification")["model"])
        self.assertEqual(["other"], case.config.characters["verifier"]["task_completion"]["status_in"])

        author = await case.begin()
        fact_id = await self.delegate(author, "facts_review")
        fact = {"material": "facts", "id": fact_id}
        self.assertEqual("permission_denied", self.rejected(await self.call(author, "state.set_status", {
            **fact, "status": "accepted",
        })))
        await case.finish(author)
        notes = await case.append()
        reviewer, = await self.workers(fact)
        verifier, = await self.workers(notes)
        self.assertIn("needs_revision", reviewer["prompt"])
        self.assertIn("用 task.reply 提交本次正式结论", verifier["prompt"])

        self.assertEqual("task_result", self.rejected(await self.call(reviewer, "task.reply", {"result": "done"})))
        self.assertEqual("task_result", self.rejected(await self.call(verifier, "state.set_status", {
            **notes, "status": "other",
        })))
        self.assertEqual("not_found_or_not_visible", self.rejected(await self.call(verifier, "state.set_status", {
            **fact, "status": "accepted",
        })))
        self.committed(await self.call(verifier, "task.reply", {"result": "done"}))
        await case.finish(verifier)
        self.assertEqual("done", case.store.get_record("notes", notes["id"])["status"])

        self.committed(await self.call(reviewer, "task.reply", {"result": "needs_revision"}))
        await case.runtime.reconcile()
        self.assertEqual("running", case.runtime.get_execution(reviewer["execution_id"])["status"])
        await case.error("waiting_feedback", case.runtime.prepare_execution(case.iid, capabilities=CAPS))
        await case.finish(reviewer)
        revision = await case.begin()
        self.assertEqual("repeat_on", revision["feedback"]["branch"])
        returned = case.store.get_record("facts", fact_id)
        self.assertEqual("proposal", returned["record_state"])
        self.assertEqual(fact_id, await self.delegate(
            revision, "facts_review", replace_id=fact_id, expected_revision=returned["proposal_revision"],
        ))
        await case.finish(revision)

        checked, = await self.workers(fact)
        self.committed(await self.call(checked, "task.reply", {"result": "accepted"}))
        await case.finish(checked)
        processed = await case.begin()
        self.assertEqual("finish_on", processed["feedback"]["branch"])
        self.assertEqual(fact, processed["feedback"]["record"])
        self.assertEqual("active", case.store.get_record("facts", fact_id)["record_state"])
        await case.finish(processed)
        self.assertEqual("publish", (await case.begin())["step_id"])

    async def test_explicit_join_keeps_single_seat_outcome_independent_and_limited(self):
        case = self.case
        await case.flow([
            {"id": "submit"},
            {"id": "result", "wait_for": {"trigger": "review_notes", "join": "first", "finish_on": ["done"]}},
        ])
        request = await case.begin()
        record_id = await self.delegate(request, "review_notes")
        await case.finish(request)
        worker, = await self.workers({"material": "notes", "id": record_id})
        self.assertEqual("task_result", self.rejected(await self.call(worker, "task.reply", {"result": "other"})))
        self.committed(await self.call(worker, "task.reply", {"result": "done"}))
        self.assertEqual("pending", case.store.get_record("notes", record_id)["status"])
        resumed = await case.begin()
        self.assertEqual("done", resumed["feedback"]["results"][0]["status"])

    async def test_waits_for_ambiguous_status_receipt_without_retiring_its_bound_grant(self):
        case = self.case
        await case.reload()
        notes = await case.append()
        worker, = await self.workers(notes)
        pending = []
        local = case.state.local_committer

        class DelayedResultCommit:
            async def submit(self, command, operation_id):
                if command.get("action") == "set_status":
                    pending.append((copy.deepcopy(command), operation_id))
                    return {"status": "unknown", "operation_id": operation_id}
                return await local.submit(command, operation_id)

        case.state.committer = DelayedResultCommit()
        receipt = await self.call(worker, "task.reply", {"result": "done"})
        self.assertEqual("unknown", receipt["status"], receipt)
        self.assertEqual("settling", (await case.finish(worker))["status"])
        await case.error("settlement_pending", case.runtime.prepare_execution(worker["instance_id"], capabilities=CAPS))
        original, = pending
        result = await local.submit(*original)
        self.assertEqual("committed", result["status"], result)
        await case.runtime.reconcile()
        self.assertEqual("closed", case.runtime._instance(worker["instance_id"])["status"])
        self.assertEqual("done", case.store.get_record("notes", notes["id"])["status"])

    async def test_two_handoffs_to_same_material_limit_the_same_role_per_binding(self):
        case = self.case
        case.project["triggers"]["review_notes"]["where"]["domain.body"] = "first"
        case.project["triggers"]["check_notes"] = {
            "material": "notes", "where": {"status": "pending", "domain.body": "second"},
            "roles": {"verifier": 1}, "result": ["other"],
        }
        await case.reload()
        first = await case.append("first")
        second = await case.append("second")
        proof, = await self.workers(first)
        check, = await self.workers(second)

        self.assertEqual("task_result", self.rejected(await self.call(proof, "state.set_status", {
            **first, "status": "other",
        })))
        self.assertEqual("task_result", self.rejected(await self.call(check, "task.reply", {"result": "done"})))
        self.assertEqual("not_found_or_not_visible", self.rejected(await self.call(proof, "state.set_status", {
            **second, "status": "other",
        })))
        self.committed(await self.call(proof, "task.reply", {"result": "done"}))
        self.committed(await self.call(check, "state.set_status", {**second, "status": "other"}))
        await case.finish(proof)
        await case.finish(check)
        self.assertEqual("done", case.store.get_record("notes", first["id"])["status"])
        self.assertEqual("other", case.store.get_record("notes", second["id"])["status"])

    async def test_proposal_review_cannot_masquerade_as_independent_join(self):
        with self.assertRaisesRegex(ResearchError, "提案通过入库使用材料状态等待"):
            await self.case.flow([
                {"id": "submit"},
                {"id": "result", "wait_for": {"trigger": "facts_review", "join": "first", "finish_on": ["accepted"]}},
            ])
        self.case.project["triggers"]["facts_review"]["roles"]["verifier"] = 2
        dump(self.case.root / "project.yaml", self.case.project)
        dump(self.case.root / "flows/cycle.yaml", {"steps": [{"id": "submit"}]})
        with self.assertRaisesRegex(ResearchError, "提案的正式入库决议需指定一个核验席位"):
            load_project(self.case.root)
