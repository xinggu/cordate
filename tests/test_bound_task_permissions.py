"""Native task-record ACLs, using real admissions and state transactions."""

from __future__ import annotations

from dataclasses import replace
import unittest

from cordate.errors import ResearchError


class BoundTaskPermissionsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from test_state import StateTests

        self.fixture = StateTests()
        await self.fixture.asyncSetUp()
        self.first = await self.fixture.proposal()
        self.second = await self.fixture.proposal(
            change={
                "action": "append",
                "entry": {
                    "record_type": "node",
                    "domain": {"statement": "Different candidate", "support_refs": []},
                },
            }
        )
        role = self.fixture.config.characters["reviewer"]
        role["project_concurrency_limit"] = 2
        for kind in ("read", "write"):
            role["permissions"][kind]["proposals"]["records"] = "bound_record"
        self.one = await self.admit("review-one", "reviewer-1", self.first)
        self.two = await self.admit("review-two", "reviewer-2", self.second)

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()

    async def admit(self, execution, instance, task_ref):
        receipt = await self.fixture.state.submit_control_change(
            {
                "kind": "admit",
                "model_admission": {
                    "model": "test-model",
                    "source": "test-controller",
                    "selection": "registered_host",
                },
                "execution_id": execution,
                "instance_id": instance,
                "node_id": "a",
                "role_id": "reviewer",
                "owner": "test-controller",
                "task_key": "review:" + task_ref["id"],
                "task_ref": task_ref,
                "tokens_reservation": 0,
                "seconds_reservation": 0,
            }
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return replace(
            self.fixture.reviewer, instance_id=instance, execution_id=execution
        )

    async def get(self, ref, principal):
        return await self.fixture.state.call("state.get", ref, principal)

    async def test_same_role_instances_only_see_their_bound_record(self):
        for principal, own, other in (
            (self.one, self.first, self.second),
            (self.two, self.second, self.first),
        ):
            result = await self.get(own, principal)
            self.assertEqual(own["id"], result["record"]["id"])
            with self.assertRaises(ResearchError) as caught:
                await self.get(other, principal)
            self.assertEqual("not_found_or_not_visible", caught.exception.code)
            page = await self.fixture.state.call(
                "state.query", {"material": "proposals"}, principal
            )
            self.assertEqual([own["id"]], [row["id"] for row in page["items"]])
            filtered = await self.fixture.state.call(
                "state.query",
                {"material": "proposals", "filter": {"id": other["id"]}},
                principal,
            )
            self.assertEqual([], filtered["items"])

    async def test_no_admission_or_wrong_execution_identity_cannot_read(self):
        for principal in (
            replace(self.one, execution_id=None),
            replace(self.one, execution_id="unknown"),
            replace(self.one, instance_id="unbound-instance"),
            replace(self.one, node_id="another-node"),
            replace(self.one, role_id="researcher"),
        ):
            with self.subTest(principal=principal):
                with self.assertRaises(ResearchError):
                    await self.get(self.first, principal)
        with self.assertRaises(ResearchError) as caught:
            await self.fixture.state.call(
                "state.get", {**self.second, "task_ref": self.second}, self.one
            )
        self.assertEqual("invalid_arguments", caught.exception.code)

    async def test_bound_reviewer_can_apply_and_accept_only_its_proposal(self):
        rejected = await self.fixture.state.call(
            "state.set_status",
            {
                **self.second,
                "status": "accepted",
                "reason": "Wrong task",
                "evidence_refs": [],
            },
            self.one,
        )
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertEqual(
            "pending",
            self.fixture.store.get_record("proposals", self.second["id"])["status"],
        )
        proposal = (await self.get(self.first, self.one))["record"]
        receipt = await self.fixture.state.call(
            "state.append",
            {
                "material": "facts",
                "entry": self.fixture.fact_entry(self.first),
            },
            self.one,
        )
        self.assertEqual("committed", receipt["status"], receipt)
        effect = {"material": "facts", "id": receipt["result"]["record_ids"][0]}
        finalized = await self.fixture.state.call(
            "state.set_status",
            {
                **self.first,
                "status": "accepted",
                "reason": "Verified current task",
                "evidence_refs": [effect],
            },
            self.one,
        )
        self.assertEqual("committed", finalized["status"], finalized)
        self.assertEqual(
            "accepted", (await self.get(self.first, self.one))["record"]["status"]
        )

    async def test_instance_fields_and_wider_scope_still_intersect_role_binding(self):
        restricted = replace(
            self.one,
            permission_layers=(
                {"read": {"proposals": {"records": "all", "fields": ["id", "status"]}}},
            ),
        )
        self.assertEqual(
            {"id": self.first["id"], "status": "pending"},
            (await self.get(self.first, restricted))["record"],
        )
        with self.assertRaises(ResearchError):
            await self.get(self.second, restricted)

    async def test_confirmed_exit_revokes_bound_record_access(self):
        receipt = await self.fixture.state.submit_control_change(
            {"kind": "end_execution", "execution_id": self.one.execution_id}
        )
        self.assertEqual("committed", receipt["status"], receipt)
        with self.assertRaises(ResearchError) as caught:
            await self.get(self.first, self.one)
        self.assertEqual("execution_not_active", caught.exception.code)


if __name__ == "__main__":
    unittest.main()
