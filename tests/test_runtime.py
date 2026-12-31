"""Real SQLite/state/tool integration tests; controller reports are test evidence."""

from __future__ import annotations
import asyncio
import copy
import json
from pathlib import Path
from unittest.mock import patch
import tempfile
import uuid
import unittest

import yaml

from cordate.config import load_project
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.runtime import Runtime
from cordate.state import SQLiteStore, StateService
from cordate.tools import ToolRegistry

CAPS = {
    "available": True,
    "native_goal": True,
    "resume_session": True,
    "context_isolation": True, "separate_system_prompt": True,
    "tools": True,
    "usage_tokens": True,
    "usage_time": True,
    "hard_token_limit": True,
    "hard_time_limit": True,
    "model_admission": {
        "model": "test-model",
        "source": "test-controller",
        "selection": "registered_host",
    },
}


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(value, sort_keys=False))


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_running_reports_finish_during_catch_up_but_admissions_wait(self):
        self.project["triggers"] = {"pending_notes": {
            "material": "notes", "where": {"status": "pending"}, "roles": {"researcher": 1},
        }}
        await self.reload()
        running = await self.begin()
        prepared_instance = await self.runtime.spawn("workers")
        prepared = await self.runtime.prepare_execution(prepared_instance["instance_id"], capabilities=CAPS)
        waiting_instance = await self.runtime.spawn("workers")
        self.state.invalidate_trigger_catch_up()

        entered, release = asyncio.Event(), asyncio.Event()
        sync = self.state.ensure_trigger_events

        async def held_sync():
            entered.set()
            await release.wait()
            await sync()

        async def report_running():
            observed = await self.runtime.report_execution(running["execution_id"], {
                "kind": "output", "report_seq": 2, "item": "result", "text": "proof in progress",
            })
            self.assertEqual("running",observed["status"])
            return await self.finish(running, output="final proof", seq=3)

        tasks = []
        with patch.object(self.state, "ensure_trigger_events", side_effect=held_sync) as catch_up:
            tasks.append(asyncio.create_task(self.runtime.reconcile()))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                second = asyncio.create_task(self.runtime.reconcile())
                admitting = asyncio.create_task(self.runtime.prepare_execution(waiting_instance["instance_id"], capabilities=CAPS))
                launching = asyncio.create_task(self.runtime.report_execution(prepared["execution_id"], {"kind":"starting", "report_seq":0}))
                reporting = asyncio.create_task(report_running())
                tasks.extend((second,admitting,launching,reporting))
                self.assertEqual("finished",(await asyncio.wait_for(asyncio.shield(reporting), 1))["status"])
                self.assertFalse(second.done() or admitting.done() or launching.done())
                self.assertEqual(1, catch_up.await_count)
            finally:
                release.set()
                await asyncio.gather(*tasks)
            self.assertEqual(1, catch_up.await_count)
        self.assertTrue(launching.result()["launch_allowed"])
        self.assertEqual(waiting_instance["instance_id"], admitting.result()["instance_id"])

    async def test_reconcile_rechecks_catch_up_after_adopting_a_new_policy(self):
        self.project["triggers"] = {"old_rule":{"material":"notes", "roles":{"researcher":1}}}
        await self.reload()
        self.state.invalidate_trigger_catch_up()
        old_version = self.state.common_version
        self.project["triggers"] = {"new_rule":{"material":"notes", "roles":{"researcher":1}}}
        dump(self.root / "project.yaml", self.project)
        candidate = load_project(self.root)
        self.assertNotEqual(old_version, candidate.common_version)

        entered, release = asyncio.Event(), asyncio.Event()
        sync = self.state.ensure_trigger_events
        checked = []

        async def sync_each_policy():
            checked.append(self.state.common_version)
            if len(checked) == 1:
                entered.set()
                await release.wait()
                return  # The old reply settles after its epoch has been replaced.
            await sync()

        with patch.object(self.state, "ensure_trigger_events", side_effect=sync_each_policy):
            reconciling = asyncio.create_task(self.runtime.reconcile())
            try:
                await asyncio.wait_for(entered.wait(),1)
                await asyncio.wait_for(self.runtime.reload(candidate, control_already_applied=True),1)
                self.assertIs(self.runtime.config,candidate)
            finally:
                release.set()
                await reconciling
        self.assertEqual([old_version,candidate.common_version],checked)

    async def test_cancelled_catch_up_leaves_scheduling_available_to_retry(self):
        self.project["triggers"] = {"notes":{"material":"notes", "roles":{"researcher":1}}}
        await self.reload()
        self.state.invalidate_trigger_catch_up()
        entered = asyncio.Event()

        async def held_sync():
            entered.set()
            await asyncio.Future()

        with patch.object(self.state, "ensure_trigger_events", side_effect=held_sync):
            reconciling = asyncio.create_task(self.runtime.reconcile())
            await asyncio.wait_for(entered.wait(),1)
            reconciling.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await reconciling
        await asyncio.wait_for(self.runtime.reconcile(),1)
        self.assertEqual(self.iid,(await self.begin())["instance_id"])

    async def test_completion_writer_beyond_first_thousand_stops_the_runtime(self):
        self.project["project"]["completion"] = {
            "material":"notes", "where":{"status":"done"}, "writer_roles":["researcher"],
        }
        await self.reload()
        with self.store.transaction():
            for i in range(1001):
                role = "researcher" if i == 1000 else "observer"
                self.store.put_record("notes", "shared", {
                    "id":f"note-{i:04}", "record_type":"entry", "record_state":"active",
                    "status":"done", "domain":{"body":"finished"}, "_status_writer":{"role_id":role},
                })
        self.assertTrue(self.state.project_complete())
        await self.runtime.reconcile()
        self.assertEqual("closed",self.runtime.list_instances()[0]["status"])

    async def test_report_sequence_reads_exact_newer_cursor_without_execution_metadata(self):
        spec = await self.begin()
        eid = spec["execution_id"]

        def sequence():
            with patch.object(self.store, "execution_record", side_effect=AssertionError("unexpected execution metadata read")):
                return self.runtime.report_sequence(eid)

        self.assertEqual(1, sequence())
        self.store.put_local("execution_report_cursor", eid, {"report_seq":0, "report_digest":"older"})
        self.assertEqual(1, sequence())
        wide = 2**64 + 17
        await self.runtime.report_execution(eid, {
            "kind":"output", "report_seq":wide, "item":"answer", "text":"public text",
        })
        self.assertEqual(wide, sequence())
        self.assertIs(type(sequence()), int)
        await self.runtime.report_execution(eid, {
            "kind":"usage", "report_seq":wide + 1, "usage":{"tokens":1, "execution_seconds":1},
        })
        self.assertIsNone(self.store.get_local("execution_report_cursor", eid))
        self.assertEqual(wide + 1, sequence())
        self.assertEqual(wide + 1, self.runtime.get_execution(eid, header=True)["report_seq"])
        new_output = await self.runtime.report_execution(eid, {
            "kind":"output", "report_seq":wide + 2, "item":"answer", "text":"another chunk", "delta":True,
        })
        self.assertFalse(new_output.get("ignored"))
        self.assertEqual(wide + 2, sequence())
        for legacy_id, fields in (("no-sequence", {}), ("null-sequence", {"report_seq":None})):
            self.store.put_local("executions", legacy_id, {"status":"finished", **fields})
            self.assertIsNone(self.runtime.report_sequence(legacy_id))
            self.assertIsNone(self.runtime.get_execution(legacy_id, header=True)["report_seq"])
        with self.assertRaises(ResearchError) as missing:
            self.runtime.report_sequence("missing")
        self.assertEqual("not_found", missing.exception.code)

    async def test_reconcile_groups_instances_once_and_keeps_closed_resident_slots(self):
        count = 32
        groups = self.project["deployment"]["instance_groups"]
        resident = groups["workers"]
        triggered = {**resident, "max_concurrent":1}
        triggered.pop("count")
        for index in range(count):
            if index:
                groups[f"resident-{index}"] = dict(resident)
            groups[f"trigger-{index}"] = dict(triggered)
        await self.reload()
        await self.runtime.stop_instance(self.iid)
        read = self.store.scheduling_instances
        expected = {item["instance_id"]:item["status"] for item in read()}
        group_reads = 0

        class MeasuredInstance(dict):
            def __getitem__(self, key):
                nonlocal group_reads
                if key == "group_id":
                    group_reads += 1
                return super().__getitem__(key)

        with patch.object(self.store, "scheduling_instances", side_effect=lambda: [MeasuredInstance(item) for item in read()]):
            reconciled = await self.runtime.reconcile(include_history=False)
        self.assertEqual(count, len(reconciled))
        self.assertEqual(expected, {item["instance_id"]:item["status"] for item in reconciled})
        self.assertEqual("closed", expected[self.iid])
        self.assertLessEqual(group_reads, 2 * count)

    async def test_reconcile_checks_running_status_without_loading_full_specs(self):
        group = self.project["deployment"]["instance_groups"]["workers"]
        group["count"] = 24
        group["limits"]["round"]["token_limit"] = 10
        prompt = "Research context for controlled scaling tests. " * 2800
        (self.root / "prompts/role.md").write_text(prompt)
        await self.reload()
        executions = {i["instance_id"]:(await self.begin(i["instance_id"]))["execution_id"]
                      for i in self.runtime.list_instances(include_history=False)}
        with (patch.object(self.store, "execution_record", wraps=self.store.execution_record) as reads,
              patch.object(self.store, "execution_status", wraps=self.store.execution_status) as statuses):
            active = await self.runtime.reconcile(include_history=False)
        self.assertEqual(executions, {i["instance_id"]:i["current_execution"] for i in active})
        self.assertTrue(all(self.runtime.get_execution(eid, header=True)["status"] == "running"
                            for eid in executions.values()))
        reads.assert_not_called()
        self.assertEqual(len(executions), statuses.call_count)
        self.assertEqual(set(executions.values()), {call.args[0] for call in statuses.call_args_list})

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = {
            "project": {
                "id": "test",
                "limits": {"token_limit": 1000},
            },
            "executors": {"api": {"kind": "custom_api"}},
            "deployment": {
                "node_id": "node-a",
                "execution_source": "configured_executor",
                "instance_groups": {
                    "workers": {
                        "character": "researcher",
                        "count": 1,
                        "model": "test-model",
                        "executor": "api",
                        "limits": {"round": {"token_limit": 100}},
                    }
                },
            },
        }
        self.role = {
            "name": "Researcher",
            "prompt": "prompts/role.md",
            "permissions": {
                "read": {"notes": {}},
                "write": {"notes": {"actions": ["append", "set_status"]}},
            },
        }
        self.notes = {
            "name": "Notes",
            "kind": "list",
            "scope": "shared",
            "status_values": ["pending", "done"],
            "initial_status": "pending",
            "status_transitions": [{"from": ["pending"], "to": "done"}],
            "domain_fields": {
                "body": {"type": "string", "required": True, "description": "note"}
            },
        }
        dump(self.root / "project.yaml", self.project)
        dump(self.root / "characters/researcher.yaml", self.role)
        dump(self.root / "states/notes.yaml", self.notes)
        (self.root / "prompts").mkdir(exist_ok=True)
        (self.root / "prompts/role.md").write_text("Original role.")
        self.config = load_project(self.root)
        self.store = SQLiteStore(self.root / "db.sqlite3")
        self.state = StateService(self.config, self.store)
        self.tools = ToolRegistry(self.config, self.state, self.store)
        self.runtime = Runtime(self.config, self.state, self.tools, self.store)
        await self.runtime.reconcile()
        self.iid = self.runtime.list_instances()[0]["instance_id"]
        self.operator = Principal(
            self.config.project_id,
            self.config.node_id,
            "operator",
            kind="operator",
            admin=True,
        )

    async def asyncTearDown(self):
        self.store.close()
        self.temp.cleanup()

    async def reload(self):
        dump(self.root / "project.yaml", self.project)
        dump(self.root / "characters/researcher.yaml", self.role)
        self.config = load_project(self.root)
        await self.runtime.reload(self.config)

    async def begin(self, iid=None, caps=None):
        spec = await self.runtime.prepare_execution(
            iid or self.iid, capabilities=caps or CAPS
        )
        self.assertTrue(
            (
                await self.runtime.report_execution(
                    spec["execution_id"], {"kind": "starting", "report_seq": 0}
                )
            )["launch_allowed"]
        )
        await self.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "started",
                "report_seq": 1,
                "handle": "test:" + spec["execution_id"],
            },
        )
        return spec

    async def finish(
        self,
        spec,
        *,
        tokens=10,
        seconds=1,
        reason="completed",
        output=None,
        session="s1",
        seq=2,
    ):
        return await self.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "finished",
                "report_seq": seq,
                "reason": reason,
                "ended_confirmed": True,
                "usage": {"tokens": tokens, "execution_seconds": seconds},
                "output": output,
                "session_id": session,
            },
        )

    async def error(self, code, awaitable):
        with self.assertRaises(ResearchError) as caught:
            await awaitable
        self.assertEqual(code, caught.exception.code, caught.exception.to_dict())

    async def append(self, body="a"):
        receipt = await self.state.call(
            "state.append",
            {
                "material": "notes",
                "entry": {"record_type": "item", "domain": {"body": body}},
            },
            self.operator,
        )
        self.assertEqual("committed", receipt["status"], receipt)
        return {"material": "notes", "id": receipt["result"]["record_ids"][0]}

    async def flow(self, steps, limits=None):
        self.role["execution"] = {"flow": "cycle"}
        value = {"steps": steps}
        if limits:
            value["limits"] = limits
        dump(self.root / "flows/cycle.yaml", value)
        await self.reload()

    async def test_wait_for_feedback_tracks_exact_submission_and_confirmed_review_exit(self):
        self.notes["status_values"].append("revise")
        self.notes["status_transitions"].append({"from":["pending"],"to":"revise"})
        dump(self.root / "states/notes.yaml", self.notes)
        reviewer = {**self.role, "task_completion": {"status_in": ["done", "revise"], "after_round": True}}
        dump(self.root / "characters/reviewer.yaml", reviewer)
        self.project["deployment"]["instance_groups"]["review"] = {
            "character": "reviewer", "max_concurrent": 2, "model": "test-model", "executor": "api",
        }
        self.project["triggers"] = {"review": {"material":"notes","where":{"status":"pending"},"roles":{"reviewer":1}}}
        await self.flow([{"id":"draft"},{"id":"feedback","wait_for":{
            "trigger":"review","repeat_on":["revise"],"finish_on":["done"]}}])
        caps = {**CAPS, "native_goal":False}

        async def write(spec, tool, args, key):
            eid = spec["execution_id"]
            response = await self.runtime.tools.invoke(tool, args, self.runtime.execution_principal(eid),
                key, toolset=self.runtime.execution_toolset(eid))
            self.assertEqual("completed", response["status"], response)
            self.assertEqual("committed", response["result"]["status"])
            return response["result"]["result"]["record_ids"][0]

        async def draft(spec, title):
            return await write(spec, "state.append", {"material":"notes","entry":{"domain":{"body":title}}}, title)

        async def review(ref, status):
            await self.runtime.reconcile()
            instance = next(i for i in self.runtime.list_instances() if (i.get("task_ref") or {}).get("id") == ref)
            spec = await self.begin(instance["instance_id"], caps=caps)
            await write(spec, "state.set_status", {"material":"notes","id":ref,"status":status}, ref)
            return spec

        async def parked():
            await self.runtime.reconcile()
            self.assertEqual("waiting_feedback", self.runtime._instance(self.iid)["status"])
            await self.error("waiting_feedback", self.runtime.prepare_execution(self.iid, capabilities=caps))

        # An ordinary section creates no submission and skips the waiting step.
        await self.finish(await self.begin(caps=caps))
        first = await self.begin(caps=caps)
        self.assertEqual("draft", first["step_id"])
        target = await draft(first, "paper-1")
        await self.finish(first)
        other = await self.append("unrelated")
        await self.finish(await review(other["id"], "done"))
        await parked()
        verifier = await review(target, "revise")
        await parked()
        await self.finish(verifier)
        await self.runtime.reconcile()
        edit = await self.begin(caps=caps)
        self.assertEqual(("feedback","single_round",target), (edit["step_id"], edit["mode"],edit["feedback"]["record"]["id"]))
        resubmitted = await draft(edit, "paper-2")
        # A fast reviewer can finish before the editing step even exits.
        await self.finish(await review(resubmitted, "done"))
        await self.finish(edit)
        await self.runtime.reconcile()
        archive = await self.begin(caps=caps)
        self.assertEqual((resubmitted,"finish_on"),(archive["feedback"]["record"]["id"],archive["feedback"]["branch"]))
        await self.finish(archive)
        self.assertEqual("draft", (await self.begin(caps=caps))["step_id"])

    async def test_native_task_tools_submit_before_spawn_and_resume_exact_feedback(self):
        self.notes["domain_fields"]["stage"] = {
            "type": "string", "enum": ["draft", "review"], "description": "Draft or review",
        }
        dump(self.root / "states/notes.yaml", self.notes)
        self.role["tools"] = ["task.delegate", "task.reply"]
        self.role["permissions"]["write"]["notes"]["actions"].append("replace")
        reviewer = {
            **self.role, "tools": ["task.reply", "task.delegate"],
            "permissions": {
                "read": {"notes": {"records": "bound_record"}},
                "write": {"notes": {"actions": ["set_status"], "records": "bound_record"}},
            },
            "task_completion": {"status_in": ["done"], "after_round": True},
        }
        dump(self.root / "characters/reviewer.yaml", reviewer)
        self.project["deployment"]["instance_groups"]["review"] = {
            "character": "reviewer", "max_concurrent": 1, "model": "test-model", "executor": "api",
        }
        self.project["triggers"] = {
            "review": {"material": "notes", "where": {"status": "pending", "domain.stage": "review"},
                       "roles": {"reviewer": 1}},
        }
        await self.flow([{"id": "draft"}, {"id": "feedback", "wait_for": {
            "trigger": "review", "finish_on": ["done"],
        }}])
        caps = {**CAPS, "native_goal": False}
        original = await self.append("working draft")

        async def call(spec, tool, args, key):
            eid = spec["execution_id"]
            return await self.tools.invoke(tool, args, self.runtime.execution_principal(eid),
                key, toolset=self.runtime.execution_toolset(eid))

        async def reviewers():
            return [i for i in self.runtime.list_instances() if i["role_id"] == "reviewer"]

        draft = await self.begin(caps=caps)
        self.assertEqual([], await reviewers())
        wrong = await call(draft, "task.reply", {"result": "done"}, "unbound-reply")
        self.assertEqual("task_not_bound", wrong["error"]["code"])
        wrong = await call(draft, "task.delegate", {"rule": "review", "fields": {"body": "not sent", "stage": "draft"}}, "conflicting-input")
        self.assertEqual("task_rule_conflict", wrong["error"]["code"])
        payload = {"rule": "review", "fields": {"body": "ready to review"}, "replace_id": original["id"]}
        submission = await call(draft, "task.delegate", payload, "submission")
        self.assertEqual("committed", submission["result"]["status"], submission)
        self.assertEqual(submission, await call(draft, "task.delegate", payload, "submission"))
        target = submission["result"]["result"]["record_ids"][0]
        self.assertEqual([], await reviewers())
        new = await self.state.call("state.get", {"material": "notes", "id": target}, self.operator)
        self.assertEqual("review", new["record"]["domain"]["stage"])
        self.assertEqual(original, new["record"]["replaces"])
        control = await self.state.control_snapshot("trigger_events")
        self.assertEqual(1, len(control["trigger_events"]))

        await self.finish(draft)
        await self.runtime.reconcile()
        self.assertEqual("waiting_feedback", self.runtime._instance(self.iid)["status"])
        verifier = await self.begin((await reviewers())[0]["instance_id"], caps=caps)
        wrong = await call(verifier, "task.delegate", {"rule": "review", "fields": {"body": "unauthorized"}}, "blocked")
        self.assertEqual("permission_denied", wrong["result"]["error"]["code"], wrong)
        wrong = await call(verifier, "task.reply", {"result": "pending"}, "invalid-result")
        self.assertEqual("task_result", wrong["error"]["code"])
        wrong = await call(verifier, "task.reply", {"result": "done", "expected_revision": 2}, "wrong-revision")
        self.assertEqual("conflict", wrong["error"]["code"])
        response = await call(verifier, "task.reply", {"result": "done", "reason": "Review passed"}, "verdict")
        self.assertEqual("committed", response["result"]["status"], response)
        self.assertEqual([target], response["result"]["result"]["record_ids"])
        self.assertEqual(response, await call(verifier, "task.reply", {"result": "done", "reason": "Review passed"}, "verdict"))
        await self.runtime.reconcile()
        self.assertEqual("waiting_feedback", self.runtime._instance(self.iid)["status"])
        await self.finish(verifier)
        await self.runtime.reconcile()
        archive = await self.begin(caps=caps)
        self.assertEqual(("feedback", "finish_on", target), (
            archive["step_id"], archive["feedback"]["branch"], archive["feedback"]["record"]["id"],
        ))

    async def test_native_task_tools_retry_same_proposal_with_fresh_instance(self):
        self.notes["initial_status"] = "done"
        self.notes["status_values"].append("revise")
        self.notes["status_transitions"].append({"from": ["pending"], "to": "revise"})
        self.notes["proposal"] = {"pending": "pending", "returned": ["revise"]}
        dump(self.root / "states/notes.yaml", self.notes)
        self.role["tools"] = ["task.delegate"]
        self.role["permissions"] = {"read": {"notes": {}}, "propose": {"notes": {}}}
        dump(self.root / "characters/reviewer.yaml", {
            **self.role, "tools": ["task.reply"],
            "permissions": {"read": {"notes": {"records": "bound_record"}},
                            "write": {"notes": {"actions": ["set_status"], "records": "bound_record"}}},
            "task_completion": {"status_in": ["done", "revise"]},
        })
        self.project["deployment"]["instance_groups"]["review"] = {
            "character": "reviewer", "max_concurrent": 1, "model": "test-model", "executor": "api",
        }
        self.project["triggers"] = {"review": {
            "material": "notes", "where": {"record_state": "proposal", "status": "pending"}, "roles": {"reviewer": 1},
        }}
        await self.reload()

        async def call(spec, tool, args, key):
            eid = spec["execution_id"]
            value = await self.tools.invoke(tool, args, self.runtime.execution_principal(eid),
                key, toolset=self.runtime.execution_toolset(eid))
            self.assertEqual("completed", value["status"], value)
            self.assertEqual("committed", value["result"]["status"], value)
            return value["result"]["result"]

        async def review():
            await self.runtime.reconcile()
            instance = next(i for i in self.runtime.list_instances()
                            if i["role_id"] == "reviewer" and i["status"] != "closed")
            return await self.begin(instance["instance_id"])

        researcher = await self.begin()
        first = await call(researcher, "task.delegate", {"rule": "review", "fields": {"body": "draft"}}, "first")
        ref = {"material": "notes", "id": first["record_ids"][0]}
        prior_review = await review()
        await call(prior_review, "task.reply", {"result": "revise"}, "revise")
        # Explicit resubmission keeps the business record and opens a distinct review.
        revised = await call(researcher, "task.delegate", {"rule": "review", "fields": {"body": "revised"},
            "replace_id": ref["id"], "expected_revision": first["proposal_revision"]}, "revised")
        self.assertEqual([ref["id"]], revised["record_ids"])
        self.assertNotEqual(first["proposal_revision"], revised["proposal_revision"])
        await self.finish(prior_review)
        # Review now resumes from confirmed state and the already registered request.
        self.runtime = Runtime(self.config, self.state, self.tools, self.store)
        new_review = await review()
        self.assertNotEqual(prior_review["instance_id"], new_review["instance_id"])
        await call(new_review, "task.reply", {"result": "done"}, "approve")
        accepted = await self.state.call("state.get", ref, self.operator)
        self.assertEqual(("active", "done", "revised"), (accepted["record"]["record_state"],
            accepted["record"]["status"], accepted["record"]["domain"]["body"]))

    async def test_prepare_idempotent_and_single_start_grant(self):
        spec = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertEqual(
            spec, await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        )
        self.assertEqual(
            100, (await self.state.control_snapshot())["budget"]["reserved_tokens"]
        )
        first, second = await asyncio.gather(
            *[
                self.runtime.report_execution(
                    spec["execution_id"], {"kind": "starting", "report_seq": 0}
                )
                for _ in range(2)
            ]
        )
        self.assertEqual(1, sum(x["launch_allowed"] for x in (first, second)))
        await self.error(
            "conflicting_report",
            self.runtime.report_execution(
                spec["execution_id"],
                {"kind": "starting", "report_seq": 0, "extra": True},
            ),
        )

    async def test_prepared_cancellation_seals_before_shared_release(self):
        spec = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        await self.runtime.stop_instance(self.iid)
        self.assertEqual(
            "finished", self.runtime.get_execution(spec["execution_id"])["status"]
        )
        await self.error(
            "execution_finished",
            self.runtime.report_execution(
                spec["execution_id"], {"kind": "starting", "report_seq": 5}
            ),
        )
        snap = await self.state.control_snapshot()
        self.assertEqual(0, snap["budget"]["reserved_tokens"])
        self.assertFalse(snap["slots"])

    async def test_report_cumulative_dedup_and_quota_released_once(self):
        spec = await self.begin()
        await self.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "usage",
                "report_seq": 2,
                "usage": {"tokens": 20, "execution_seconds": 0.5},
            },
        )
        await self.error(
            "usage_regression",
            self.runtime.report_execution(
                spec["execution_id"],
                {
                    "kind": "usage",
                    "report_seq": 3,
                    "usage": {"tokens": 19, "execution_seconds": 1},
                },
            ),
        )
        await self.finish(spec, tokens=25, seq=3)
        await self.finish(spec, tokens=25, seq=3)
        self.assertEqual(1, self.runtime._instance(self.iid)["cycles"])
        snap = await self.state.control_snapshot()
        self.assertEqual(25, snap["budget"]["used_tokens"])
        self.assertEqual(0, snap["budget"]["reserved_tokens"])

    async def test_unknown_retains_allowance_and_restart_never_launches_again(self):
        spec = await self.begin()
        await self.runtime.report_execution(
            spec["execution_id"],
            {"kind": "finished", "report_seq": 2, "reason": "unknown"},
        )
        self.assertEqual(
            100, (await self.state.control_snapshot())["budget"]["reserved_tokens"]
        )
        await self.error(
            "execution_unknown",
            self.runtime.prepare_execution(self.iid, capabilities=CAPS),
        )
        await self.error("execution_unresolved", self.runtime.restart(self.iid))
        recovered = Runtime(self.config, self.state, self.tools, self.store)
        self.assertEqual(
            "unknown", recovered.get_execution(spec["execution_id"])["status"]
        )
        await self.finish(spec, tokens=30, seq=3)
        self.assertEqual(
            30, (await self.state.control_snapshot())["budget"]["used_tokens"]
        )

    async def test_node_restart_without_an_observed_start_cannot_accept_output_or_request_usage(self):
        spec = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        eid = spec["execution_id"]
        await self.runtime.report_execution(eid, {"kind":"starting", "report_seq":0})
        runtime = Runtime(self.config, self.state, self.tools, self.store)
        for kind in ("model_usage","output"):
            await self.error("invalid_transition", runtime.report_execution(eid, {"kind":kind,"report_seq":1}))
        self.assertEqual(0, runtime.report_sequence(eid))
        self.assertEqual("unknown", runtime.get_execution(eid)["status"])

    async def test_end_requires_boolean_evidence_even_after_restart_and_for_late_usage(self):
        spec = await self.begin()
        eid = spec["execution_id"]
        runtime = Runtime(self.config, self.state, self.tools, self.store)
        bad = {"kind":"finished", "report_seq":2, "reason":"failed", "ended_confirmed":"false"}
        for value in ("false", 1, None):
            await self.error("invalid_report", runtime.report_execution(eid, {**bad, "ended_confirmed":value}))
        self.assertEqual("unknown", runtime.get_execution(eid)["status"])
        self.assertEqual(0, runtime._instance(self.iid)["cycles"])
        self.assertEqual(100, (await self.state.control_snapshot())["budget"]["reserved_tokens"])
        await runtime.report_execution(eid, {**bad, "ended_confirmed":True})
        meter = {"tokens":13, "execution_seconds":1.0}
        await self.error("invalid_report", runtime.report_execution(eid, {**bad, "report_seq":3, "usage":meter}))
        self.assertTrue(runtime.get_execution(eid)["accounting_pending"])
        await runtime.report_execution(eid, {**bad, "report_seq":3, "usage":meter, "ended_confirmed":True})
        self.assertEqual(1, runtime._instance(self.iid)["cycles"])
        self.assertEqual(13, (await self.state.control_snapshot())["budget"]["used_tokens"])
        duplicate = await runtime.report_execution(eid, {**bad, "ended_confirmed":True})
        self.assertTrue(duplicate["duplicate"])
        stale = await runtime.report_execution(eid, {**bad, "ended_confirmed":True, "output":"different"})
        self.assertTrue(stale["ignored"])

    async def test_reconnecting_same_handle_preserves_original_start(self):
        spec = await self.begin()
        eid = spec["execution_id"]
        before = self.runtime.get_execution(eid)
        runtime = Runtime(self.config, self.state, self.tools, self.store)
        await runtime.report_execution(eid, {"kind":"started", "report_seq":2, "handle":before["handle"],
                                              "started_at":"2099-12-31T00:00:00+00:00"})
        self.assertEqual(before["started_at"], runtime.get_execution(eid)["started_at"])

    async def test_running_process_restart_preserves_unknown(self):
        spec = await self.begin()
        recovered = Runtime(self.config, self.state, self.tools, self.store)
        await self.error(
            "execution_unknown",
            recovered.prepare_execution(self.iid, capabilities=CAPS),
        )
        self.assertEqual(
            "owner_process_restarted",
            recovered.get_execution(spec["execution_id"])["unknown_reason"],
        )

    async def test_capability_mismatch_does_not_reserve_or_claim(self):
        await self.error(
            "capability_mismatch",
            self.runtime.prepare_execution(
                self.iid, capabilities={**CAPS, "hard_token_limit": False}
            ),
        )
        self.assertEqual({}, (await self.state.control_snapshot())["executions"])
        await self.error(
            "model_mismatch",
            self.runtime.prepare_execution(
                self.iid,
                capabilities={
                    **CAPS,
                    "model_admission": {
                        **CAPS["model_admission"],
                        "model": "different",
                    },
                },
            ),
        )

    async def test_missing_model_admission_never_creates_execution_or_reservation(self):
        caps = {k: v for k, v in CAPS.items() if k != "model_admission"}
        await self.error(
            "model_admission_required",
            self.runtime.prepare_execution(self.iid, capabilities=caps),
        )
        self.assertFalse(self.store.list_local("executions"))
        snapshot = await self.state.control_snapshot()
        self.assertEqual({}, snapshot["executions"])
        self.assertEqual({}, snapshot["claims"])
        self.assertEqual({}, snapshot["slots"])
        self.assertEqual(0, snapshot["budget"]["reserved_tokens"])

    async def test_preparation_checks_config_version_after_waiting_for_runtime_lock(
        self,
    ):
        original_version = self.runtime.config.version
        self.project["executors"]["api"]["base_url"] = "https://new.example/v1"
        async with self.runtime._lock:
            reloading = asyncio.create_task(self.reload())
            await asyncio.sleep(0)
            preparing = asyncio.create_task(
                self.runtime.prepare_execution(
                    self.iid,
                    capabilities=CAPS,
                    expected_config_version=original_version,
                )
            )
            await asyncio.sleep(0)
        await reloading
        await self.error("configuration_changed", preparing)
        self.assertFalse(self.store.list_local("executions"))
        snapshot = await self.state.control_snapshot()
        self.assertFalse(snapshot["executions"])
        self.assertFalse(snapshot["claims"])
        self.assertFalse(snapshot["slots"])
        self.assertEqual(0, snapshot["budget"]["reserved_tokens"])

    async def test_shared_admission_rejects_remote_model_and_source_before_claim(self):
        self.project["model_policies"] = {
            "review": {
                "allowed_model_ids": ["test-model"],
                "allowed_sources": ["test-controller"],
            }
        }
        self.role["model_policy"] = "review"
        await self.reload()
        task = await self.append("review this")
        command = {
            "kind": "admit",
            "execution_id": "remote-execution",
            "instance_id": "remote-instance",
            "node_id": "node-b",
            "role_id": "researcher",
            "owner": "local",
            "task_key": "notes:" + task["id"],
            "task_ref": task,
            "tokens_reservation": 100,
            "seconds_reservation": 0,
            "config_version": self.config.version,
        }
        for update, code in (
            ({"model": "unapproved-model"}, "model_not_allowed"),
            ({"source": "unapproved-controller"}, "source_not_allowed"),
        ):
            receipt = await self.state.submit_control_change(
                {**command, "model_admission": {**CAPS["model_admission"], **update}}
            )
            self.assertEqual("rejected", receipt["status"], receipt)
            self.assertEqual(code, receipt["error"]["code"])
            snapshot = await self.state.control_snapshot()
            self.assertFalse(snapshot["executions"])
            self.assertFalse(snapshot["claims"])
            self.assertFalse(snapshot["slots"])
            self.assertEqual(0, snapshot["budget"]["reserved_tokens"])
        receipt = await self.state.submit_control_change(
            {**command, "model_admission": CAPS["model_admission"]}
        )
        self.assertEqual("committed", receipt["status"], receipt)
        saved = (await self.state.control_snapshot())["executions"]["remote-execution"]
        self.assertEqual(CAPS["model_admission"], saved["model_admission"])

    async def test_prepared_execution_cannot_rebind_source_or_start_after_revocation(
        self,
    ):
        self.project["model_policies"] = {
            "review": {
                "allowed_model_ids": ["test-model"],
                "allowed_sources": ["test-controller", "other-controller"],
            }
        }
        self.role["model_policy"] = "review"
        await self.reload()
        value = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        changed = {
            **CAPS,
            "model_admission": {
                **CAPS["model_admission"],
                "source": "other-controller",
            },
        }
        await self.error(
            "model_admission_changed",
            self.runtime.prepare_execution(self.iid, capabilities=changed),
        )
        self.project["model_policies"]["review"]["allowed_sources"] = [
            "other-controller"
        ]
        await self.reload()
        await self.error(
            "source_not_allowed",
            self.runtime.report_execution(
                value["execution_id"], {"kind": "starting", "report_seq": 0}
            ),
        )
        self.assertEqual(
            "prepared", self.runtime.get_execution(value["execution_id"])["status"]
        )

    async def test_continuing_conversation_survives_restart_and_flow_session_switch(self):
        await self.flow([
            {"id": "draft"},
            {"id": "other"},
            {"id": "refine", "session": {"action": "resume", "step": "draft"}},
        ])
        draft = await self.begin()
        eid = draft["execution_id"]
        event = {"kind": "output", "item": "draft-msg", "delta": True,
                 "text": "first ", "report_seq": 2}
        await self.runtime.report_execution(eid, event)
        await self.runtime.report_execution(eid, event)
        await self.runtime.report_execution(eid, {**event, "report_seq": 3, "text": "answer"})
        await self.finish(draft, session="sA", seq=4, output="first answer")
        other = await self.begin()
        await self.finish(other, session="sB", output="unrelated")
        self.runtime = Runtime(self.config, self.state, self.tools, self.store)
        refine = await self.begin()
        await self.finish(refine, session="sA", output="revised answer")
        sessions = self.runtime.history.sessions(self.iid)
        self.assertEqual([eid], [v["id"] for v in sessions])
        messages = self.runtime.history.page(self.iid, eid, None, 30)["items"]
        self.assertEqual(["assistant", "assistant"], [m["role"] for m in messages])
        self.assertEqual(["first answer", "revised answer"], [m["content"] for m in messages if m["role"] == "assistant"])
        self.assertNotIn("first answer", str(self.store.snapshot()))

    async def test_reasoning_setting_is_checked_and_pinned_before_launch(self):
        self.role["reasoning_effort"] = "high"
        await self.reload()
        await self.error("capability_mismatch", self.runtime.prepare_execution(self.iid, capabilities=CAPS))
        caps = {**CAPS, "reasoning_effort": True, "reasoning_efforts": ["low"]}
        await self.error("unsupported_reasoning_effort", self.runtime.prepare_execution(self.iid, capabilities=caps))
        caps["reasoning_efforts"].append("high")
        execution = await self.begin(caps=caps)
        self.assertEqual("high", execution["reasoning_effort"])
        await self.finish(execution)

    async def test_continuing_loop_bootstraps_then_resumes_after_runtime_restart(self):
        self.role["execution"] = {"session": {"action": "resume"}}
        await self.reload()
        await self.error("capability_mismatch", self.runtime.prepare_execution(
            self.iid, capabilities={**CAPS, "resume_session": False}
        ))
        first = await self.begin()
        self.assertEqual({"action": "new"}, first["session"])
        self.assertTrue(first["requires_session_resume"])
        await self.finish(first, session="worker-history", tokens=14)
        self.runtime = Runtime(self.config, self.state, self.tools, self.store)
        second = await self.begin()
        self.assertEqual({"action": "resume", "id": "worker-history"}, second["session"])
        await self.finish(second, session="worker-history", tokens=28)
        self.assertEqual(42, (await self.state.control_snapshot())["budget"]["used_tokens"])
        self.role["permissions"] = {}
        await self.reload()
        await self.error("invalid_session", self.runtime.prepare_execution(self.iid, capabilities=CAPS))

    async def test_switching_from_an_explicitly_ephemeral_session_bootstraps_once(self):
        spec = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        eid = spec["execution_id"]
        await self.runtime.report_execution(eid, {"kind": "starting", "report_seq": 0})
        await self.runtime.report_execution(eid, {
            "kind": "started", "report_seq": 1, "handle": "temporary",
            "session_id": "temporary-id", "session_resumable": False,
        })
        await self.finish(spec, session="temporary-id")
        self.role["execution"] = {"session": {"action": "resume"}}
        await self.reload()
        first = await self.begin()
        self.assertEqual({"action": "new"}, first["session"])
        await self.finish(first, session="persistent-id")
        following = await self.begin()
        self.assertEqual({"action": "resume", "id": "persistent-id"}, following["session"])
        await self.finish(following, session="persistent-id")

    async def test_legacy_session_uses_the_read_scope_of_its_original_execution(self):
        first = await self.begin()
        await self.finish(first, session="legacy")
        instance = self.runtime._instance(self.iid)
        del instance["last_session"]["read_scope"]
        self.store.put_local("instances", self.iid, instance)
        self.role["execution"] = {"session": {"action": "resume"}}
        previous_permissions = self.role["permissions"]
        self.role["permissions"] = {}
        await self.reload()
        await self.error("invalid_session", self.runtime.prepare_execution(self.iid, capabilities=CAPS))
        self.role["permissions"] = previous_permissions
        await self.reload()
        resumed = await self.begin()
        self.assertEqual({"action": "resume", "id": "legacy"}, resumed["session"])
        await self.finish(resumed)

    async def test_resumed_session_requires_same_admitted_source(self):
        first = await self.begin()
        await self.finish(first, session="bound-session")
        self.role["execution"] = {
            "mode": "single_round",
            "session": {"action": "resume"},
        }
        await self.reload()
        changed = {
            **CAPS,
            "model_admission": {
                **CAPS["model_admission"],
                "source": "another-controller",
            },
        }
        await self.error(
            "invalid_session",
            self.runtime.prepare_execution(self.iid, capabilities=changed),
        )
        next_spec = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertEqual(
            {"action": "resume", "id": "bound-session"}, next_spec["session"]
        )

    async def test_reserved_all_is_not_exhausted_but_pause_blocks_start_and_tools(self):
        await self.state.submit_control_change(
            {"kind": "set_limits", "token_limit": 100, "execution_time_limit": None}
        )
        spec = await self.begin()
        self.assertEqual(
            100, (await self.state.control_snapshot())["budget"]["reserved_tokens"]
        )
        await self.runtime.checkpoint(spec["execution_id"])
        await self.state.submit_control_change(
            {"kind": "project_status", "status": "paused"}
        )
        await self.error(
            "project_paused", self.runtime.checkpoint(spec["execution_id"])
        )
        await self.state.submit_control_change(
            {"kind": "project_status", "status": "running"}
        )
        await self.runtime.checkpoint(spec["execution_id"])

    async def test_goal_deadline_applies_only_to_this_goal_after_confirmed_start(self):
        await self.flow([{"id":"draft", "mode":"goal", "goal_duration_seconds":12}, {"id":"review","mode":"goal"}])
        with patch("cordate.runtime.engine.time") as clock:
            clock.monotonic.return_value = 100
            first = await self.begin(caps={**CAPS, "hard_time_limit":False})
            self.assertIsNone(first["limits"]["execution_time_limit"])
            clock.monotonic.return_value = 111
            await self.runtime.checkpoint(first["execution_id"])
            clock.monotonic.return_value = 112
            await self.error("goal_duration_reached", self.runtime.checkpoint(first["execution_id"]))
            self.assertEqual(first["execution_id"], self.runtime._instance(self.iid)["current_execution"])
            await self.finish(first, reason="stopped")
            second = await self.begin()
            self.assertEqual("review", second["step_id"])
            self.assertNotIn("goal_duration_seconds", second)
            clock.monotonic.return_value = 10000
            await self.runtime.checkpoint(second["execution_id"])

    async def test_goal_role_uses_local_group_duration_and_cycle_count(self):
        self.role["execution"] = {"mode": "goal", "goal_duration_seconds": 60, "loop": {"max_cycles": 1}}
        self.project["deployment"]["instance_groups"]["workers"]["execution"] = {
            "goal_duration_seconds": 12, "loop": {"max_cycles": 2},
        }
        await self.reload()
        for _ in range(2):
            spec = await self.begin()
            self.assertEqual("goal", spec["mode"])
            self.assertEqual(12, spec["goal_duration_seconds"])
            await self.finish(spec)
        await self.error("loop_exhausted", self.runtime.prepare_execution(self.iid, capabilities=CAPS))

    async def test_loop_interval_waits_between_cycles_and_stops_before_next_round(self):
        self.role["execution"] = {"mode": "single_round", "loop": {"interval_seconds": 30}}
        await self.reload()
        with patch("cordate.runtime.engine.time.time", return_value=1000.0):
            spec = await self.begin()
            await self.finish(spec)
            self.assertEqual(1030.0, self.runtime._instance(self.iid)["next_run_at"])
            await self.error(
                "loop_not_due",
                self.runtime.prepare_execution(self.iid, capabilities=CAPS),
            )
        with patch("cordate.runtime.engine.time.time", return_value=1029.0):
            await self.error(
                "loop_not_due",
                self.runtime.prepare_execution(self.iid, capabilities=CAPS),
            )
            self.assertEqual(1030.0, self.runtime._instance(self.iid)["next_run_at"])
        with patch("cordate.runtime.engine.time.time", return_value=1030.0):
            second = await self.begin()
            self.assertNotIn("next_run_at", self.runtime._instance(self.iid))
            await self.finish(second)
            self.assertEqual(1060.0, self.runtime._instance(self.iid)["next_run_at"])

    async def test_loop_interval_does_not_delay_intermediate_flow_steps(self):
        await self.flow([{"id": "draft"}, {"id": "review"}])
        self.role["execution"]["loop"] = {"interval_seconds": 30}
        await self.reload()
        with patch("cordate.runtime.engine.time.time", return_value=2000.0):
            first = await self.begin()
            await self.finish(first)
            instance = self.runtime._instance(self.iid)
            self.assertEqual(1, instance["step_index"])
            self.assertNotIn("next_run_at", instance)
            second = await self.begin()
            await self.finish(second)
            instance = self.runtime._instance(self.iid)
            self.assertEqual(1, instance["cycles"])
            self.assertEqual(2030.0, instance["next_run_at"])
            await self.error(
                "loop_not_due",
                self.runtime.prepare_execution(self.iid, capabilities=CAPS),
            )

    async def test_final_allowed_cycle_does_not_wait_for_loop_interval(self):
        self.role["execution"] = {
            "mode": "single_round",
            "loop": {"max_cycles": 1, "interval_seconds": 30},
        }
        await self.reload()
        with patch("cordate.runtime.engine.time.time", return_value=3000.0):
            spec = await self.begin()
            await self.finish(spec)
            self.assertNotIn("next_run_at", self.runtime._instance(self.iid))
            await self.error(
                "loop_exhausted",
                self.runtime.prepare_execution(self.iid, capabilities=CAPS),
            )

    async def test_daily_schedule_sets_the_first_resident_cycle_boundary(self):
        self.role["execution"] = {
            "mode": "single_round",
            "loop": {"daily_at": "09:00", "timezone": "Asia/Shanghai"},
        }
        await self.reload()
        from datetime import datetime
        from zoneinfo import ZoneInfo

        shanghai = ZoneInfo("Asia/Shanghai")

        def at(hour, minute):
            return datetime(2026, 1, 1, hour, minute, tzinfo=shanghai).timestamp()

        with patch("cordate.runtime.engine.time.time", return_value=at(8, 30)):
            instance = await self.runtime.restart(self.iid)
            self.assertEqual(at(9, 0), instance["next_run_at"])
            await self.error(
                "loop_not_due",
                self.runtime.prepare_execution(self.iid, capabilities=CAPS),
            )
        with patch("cordate.runtime.engine.time.time", return_value=at(9, 0)):
            spec = await self.begin()
            self.assertNotIn("next_run_at", self.runtime._instance(self.iid))
            await self.finish(spec)
            self.assertEqual(at(9, 0) + 86400, self.runtime._instance(self.iid)["next_run_at"])

    async def test_host_environment_requires_local_opt_in_and_executor_capability(self):
        host_caps = {**CAPS, "host_environment": True}
        self.role["execution"] = {"mode": "single_round", "environment": "host"}
        await self.reload()
        await self.error(
            "host_environment_disabled",
            self.runtime.prepare_execution(self.iid, capabilities=host_caps),
        )
        self.project["deployment"]["allow_host_environment"] = True
        await self.reload()
        await self.error(
            "capability_mismatch",
            self.runtime.prepare_execution(self.iid, capabilities=CAPS),
        )
        spec = await self.begin(caps=host_caps)
        self.assertEqual("host", spec["environment"])
        self.assertEqual("host", self.runtime.get_execution(spec["execution_id"])["spec"]["environment"])
        self.assertIn("完全放开的 host 环境", spec["system_prompt"])
        await self.finish(spec)
        instance = self.runtime._instance(self.iid)
        self.assertEqual("host", instance["last_session"]["environment"])
        self.assertEqual("idle", instance["status"])

    async def test_host_session_is_not_resumed_after_switching_back_to_isolated(self):
        host_caps = {**CAPS, "host_environment": True}
        self.role["execution"] = {
            "mode": "single_round", "environment": "host",
            "session": {"action": "resume"},
        }
        self.project["deployment"]["allow_host_environment"] = True
        await self.reload()
        first = await self.begin(caps=host_caps)
        await self.finish(first)
        self.role["execution"] = {
            "mode": "single_round", "environment": "isolated",
            "session": {"action": "resume"},
        }
        await self.reload()
        await self.error(
            "invalid_session",
            self.runtime.prepare_execution(self.iid, capabilities=CAPS),
        )

    async def test_resident_files_persist_across_rounds_and_isolate_instances_and_read_scopes(self):
        self.project["deployment"]["instance_groups"]["workers"]["count"] = 2
        await self.reload()
        await self.runtime.reconcile()
        first, second = [i["instance_id"] for i in self.runtime.list_instances()]

        async def file(spec, action, **args):
            eid = spec["execution_id"]
            principal, toolset = self.runtime.execution_tool_binding(eid)
            return await self.tools.invoke("workspace."+action, args, principal, uuid.uuid4().hex,
                                           toolset=toolset, checkpoint=lambda:self.runtime.checkpoint(eid))

        name = "推导/草稿.tex"
        for iid, body in ((first,"A"),(second,"B")):
            run = await self.begin(iid)
            self.assertEqual("completed",(await file(run,"write",path=name,text=body))["status"])
            self.assertEqual("failed",(await file(run,"write",path="../escape",text="x"))["status"])
            await file(run,"write",path="sample.bin",text="AP8=",encoding="base64")
            data = await file(run,"read",path="sample.bin",encoding="base64")
            self.assertEqual("AP8=", data["result"]["text"])
            if iid == first:
                stored = next((self.root/"instance-files"/first).rglob("草稿.tex"))
                (stored.parent/"outside").symlink_to(self.root)
                denied = await file(run,"read",path="推导/outside/project.yaml")
                self.assertEqual("failed",denied["status"])
            await self.finish(run)
        self.runtime = Runtime(self.config, self.state, self.tools, self.store)
        for iid, body in ((first,"A"),(second,"B")):
            run = await self.begin(iid)
            self.assertEqual(body,(await file(run,"read",path=name))["result"]["text"])
            await self.finish(run)
        self.role["permissions"]["read"] = {}
        await self.reload()
        run = await self.begin(first)
        self.assertEqual([], (await file(run,"list"))["result"]["files"])

    async def test_round_time_counts_active_intervals_and_keeps_reported_meter_separate(self):
        self.project["deployment"]["instance_groups"]["workers"]["limits"]["round"]["execution_time_limit"] = 10
        await self.reload()
        with patch("cordate.runtime.engine.time") as clock:
            clock.monotonic.return_value = 100
            spec = await self.begin()
            eid = spec["execution_id"]
            clock.monotonic.return_value = 103
            pause = {"kind":"usage","report_seq":2,"paused":True}
            await self.runtime.report_execution(eid, pause)
            clock.monotonic.return_value = 703
            self.assertTrue((await self.runtime.report_execution(eid, pause))["duplicate"])
            await self.error("execution_paused",self.runtime.checkpoint(eid))
            await self.runtime.report_execution(eid, {"kind":"usage","report_seq":3,"paused":False})
            clock.monotonic.return_value = 709
            await self.runtime.report_execution(eid, {"kind":"usage","report_seq":4,"usage":{"tokens":3,"execution_seconds":2}})
            await self.runtime.checkpoint(eid)
            clock.monotonic.return_value = 710
            await self.error("round_limit",self.runtime.checkpoint(eid))
            await self.finish(spec, tokens=4, seconds=5, seq=5)
        budget = (await self.state.control_snapshot("budget"))["budget"]
        self.assertEqual((4,5),(budget["used_tokens"],budget["used_seconds"]))
        self.assertNotIn(eid,self.runtime._clock_starts)

    async def test_paused_time_floor_survives_restart_and_owner_recovery(self):
        self.project["deployment"]["instance_groups"]["workers"]["limits"]["round"]["execution_time_limit"] = 10
        await self.reload()
        with patch("cordate.runtime.engine.time") as clock:
            clock.monotonic.return_value = 100
            spec = await self.begin()
            eid = spec["execution_id"]
            clock.monotonic.return_value = 106
            await self.runtime.report_execution(eid, {"kind":"usage","report_seq":2,"paused":True})
            clock.monotonic.return_value = 5  # A new monotonic origin after reboot.
            self.runtime = Runtime(self.config,self.state,self.tools,self.store)
            await self.error("execution_not_running",self.runtime.checkpoint(eid))
            await self.runtime.report_execution(eid, {"kind":"started","report_seq":3,"handle":"test:"+eid,
                                                     "started_at":"2000-01-01T00:00:00Z"})
            await self.error("execution_paused",self.runtime.checkpoint(eid))
            clock.monotonic.return_value = 50
            await self.runtime.report_execution(eid, {"kind":"usage","report_seq":4,"paused":False})
            clock.monotonic.return_value = 53
            await self.runtime.checkpoint(eid)
            clock.monotonic.return_value = 54
            await self.error("round_limit",self.runtime.checkpoint(eid))

    async def test_failed_pause_write_does_not_freeze_live_clock(self):
        self.project["deployment"]["instance_groups"]["workers"]["limits"]["round"]["execution_time_limit"] = 10
        await self.reload()
        with patch("cordate.runtime.engine.time") as clock:
            clock.monotonic.return_value = 100
            spec = await self.begin()
            eid = spec["execution_id"]
            clock.monotonic.return_value = 108
            with patch.object(self.store,"put_local",side_effect=OSError("write interrupted")):
                with self.assertRaises(OSError):
                    await self.runtime.report_execution(eid, {"kind":"usage","report_seq":2,"paused":True})
            clock.monotonic.return_value = 110
            await self.error("round_limit",self.runtime.checkpoint(eid))
            self.assertFalse(self.runtime.get_execution(eid).get("paused"))

    async def test_checkpoint_observes_pause_during_project_check_without_loading_prompts(self):
        eid = (await self.begin())["execution_id"]
        snapshot = self.state.control_snapshot
        async def pause_after_read(*sections):
            result = await snapshot(*sections)
            await self.runtime.report_execution(eid, {"kind":"usage","report_seq":2,"paused":True})
            return result
        with patch.object(self.state,"control_snapshot",side_effect=pause_after_read):
            await self.error("execution_paused",self.runtime.checkpoint(eid))
        await self.runtime.report_execution(eid, {"kind":"usage","report_seq":3,"paused":False})
        with (patch.object(self.store,"execution_record",side_effect=AssertionError("read full execution")),
              patch.object(self.runtime,"_instance",side_effect=AssertionError("read full instance"))):
            await self.runtime.checkpoint(eid)

    async def test_checkpoint_cache_rechecks_another_connection_and_ignores_rolled_back_state(self):
        spec = await self.begin()
        eid = spec["execution_id"]
        await self.runtime.checkpoint(eid)
        other = SQLiteStore(self.store.path)
        self.addCleanup(other.close)
        run = other.execution_record(eid)
        other.put_local("executions",eid,{**run,"paused":True})
        await self.error("execution_paused",self.runtime.checkpoint(eid))
        other.put_local("executions",eid,run)
        await self.runtime.checkpoint(eid)
        instance = self.runtime._instance(self.iid)
        with self.assertRaisesRegex(RuntimeError,"rollback"):
            with self.store.transaction():
                self.store.put_local("instances",self.iid,{**instance,"close_mode":"immediate"})
                await self.error("stop_requested",self.runtime.checkpoint(eid))
                raise RuntimeError("rollback")
        await self.runtime.checkpoint(eid)
        # The cached projection is returned detached even if a caller edits it.
        projected, _ = self.store.checkpoint_context(eid)
        projected["spec"]["model_admission"]["source"] = "changed"
        await self.runtime.checkpoint(eid)

    async def test_last_observed_output_survives_restart_without_billing_downtime(self):
        self.project["deployment"]["instance_groups"]["workers"]["limits"]["round"]["execution_time_limit"] = 10
        await self.reload()
        with patch("cordate.runtime.engine.time") as clock:
            clock.monotonic.return_value = 100
            spec = await self.begin()
            eid = spec["execution_id"]
            clock.monotonic.return_value = 108
            original = self.store.get_local_json("executions",eid)
            await self.runtime.report_execution(eid, {"kind":"output", "report_seq":2,"item":"body","text":"partial"})
            self.assertEqual(original,self.store.get_local_json("executions",eid))
            self.assertEqual(8,self.store.get_local("execution_report_cursor",eid)["observed_active_seconds"])
            self.runtime = Runtime(self.config,self.state,self.tools,self.store)
            clock.monotonic.return_value = 10
            await self.runtime.report_execution(eid, {"kind":"started","report_seq":3,"handle":"test:"+eid})
            await self.runtime.checkpoint(eid)
            clock.monotonic.return_value = 12
            await self.error("round_limit",self.runtime.checkpoint(eid))
            self.assertEqual(0,self.runtime.get_execution(eid)["usage"]["execution_seconds"])

    async def test_budget_increase_automatically_allows_next_round(self):
        await self.state.submit_control_change(
            {"kind": "set_limits", "token_limit": 100, "execution_time_limit": None}
        )
        spec = await self.begin()
        await self.finish(spec, tokens=100)
        await self.error(
            "project_budget_exhausted",
            self.runtime.prepare_execution(self.iid, capabilities=CAPS),
        )
        await self.state.submit_control_change(
            {"kind": "set_limits", "token_limit": 200, "execution_time_limit": None}
        )
        newer = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertNotEqual(spec["execution_id"], newer["execution_id"])

    async def test_goal_is_a_whole_flow_step_and_nonadjacent_session_scope(self):
        await self.flow(
            [
                {"id": "select", "mode": "single_round"},
                {"id": "goal", "mode": "goal"},
                {
                    "id": "summary",
                    "mode": "single_round",
                    "session": {"action": "resume", "step": "select"},
                },
            ]
        )
        one = await self.begin()
        self.assertTrue(one["requires_session_resume"])
        await self.finish(one, session="select-session")
        two = await self.begin()
        self.assertEqual("goal", two["mode"])
        await self.finish(two, session="goal-session")
        three = await self.begin()
        self.assertEqual({"action": "resume", "id": "select-session"}, three["session"])
        await self.finish(three, session="select-session")
        four = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertEqual("select", four["step_id"])
        self.assertEqual({"action": "new"}, four["session"])

    async def test_flow_steps_keep_their_execution_settings_and_resume_target(self):
        self.project["executors"]["review_api"] = {"kind": "custom_api"}
        steps = [
            {"id": "draft", "mode": "goal", "executor": "api", "model": "writer-model", "reasoning_effort": "high"},
            {"id": "review", "executor": "review_api", "model": "reviewer-model", "reasoning_effort": "low", "input_from_step": "draft"},
            {"id": "revise", "executor": "api", "model": "writer-model", "reasoning_effort": "high",
             "input_from_step": "review", "session": {"action": "resume", "step": "draft"}},
        ]
        for step in steps:
            step["prompt"] = "prompts/" + step["id"] + ".md"
            (self.root / step["prompt"]).write_text("Only this step: " + step["id"])
        await self.flow(steps)
        for index, step in enumerate(steps):
            caps = {**CAPS, "reasoning_effort": True, "reasoning_efforts": ["low", "high"],
                    "model_admission": {**CAPS["model_admission"], "model": step["model"]}}
            spec = await self.begin(caps=caps)
            for key in ("executor", "model", "reasoning_effort"):
                self.assertEqual(step[key], spec[key])
            self.assertEqual(step.get("mode", "single_round"), spec["mode"])
            self.assertEqual(step["id"], spec["step_id"])
            self.assertIn("Only this step: " + step["id"], spec["system_prompt"])
            for other in steps:
                if other is not step:
                    self.assertNotIn("Only this step: " + other["id"], spec["system_prompt"])
            self.assertEqual({"action": "resume", "id": "writer-session"} if index == 2 else {"action": "new"}, spec["session"])
            if index:
                self.assertIn("result-" + steps[index - 1]["id"], spec["prompt"])
            await self.finish(spec, session="review-session" if index == 1 else "writer-session", output="result-" + step["id"])
        # A new flow cycle never reuses a session from the preceding cycle.
        first = await self.runtime.prepare_execution(self.iid, capabilities={**caps, "model_admission": {**caps["model_admission"], "model": "writer-model"}})
        self.assertEqual("draft", first["step_id"])
        self.assertEqual({"action": "new"}, first["session"])

    async def test_flow_handoff_and_session_can_reference_different_steps(self):
        await self.flow([
            {"id": "draft", "mode": "goal"}, {"id": "review", "input_from_step": "draft"},
            {"id": "revise", "input_from_step": "review", "session": {"action": "resume", "step": "draft"}},
        ])
        one = await self.begin()
        await self.finish(one, session="writer", output="original argument")
        two = await self.begin()
        self.assertEqual({"action": "new"}, two["session"])
        self.assertIn("original argument", two["prompt"])
        await self.finish(two, session="independent", output={"criticism": "missing domain condition"})
        three = await self.begin()
        self.assertEqual({"action": "resume", "id": "writer"}, three["session"])
        self.assertIn("missing domain condition", three["prompt"])
        self.assertNotIn("original argument", three["prompt"])

    async def test_flow_handoff_does_not_forward_text_across_read_scopes(self):
        await self.flow([{"id": "wide"}, {"id": "narrow", "permissions": {}, "input_from_step": "wide"}])
        await self.finish(await self.begin(), output="private unstructured result")
        two = await self.begin()
        self.assertNotIn("private unstructured result", two["prompt"])
        self.assertIn("两步的读取范围不同", two["prompt"])

    async def test_selected_material_input_is_enforced_in_real_state_tools(self):
        a, b = await self.append("selected"), await self.append("not selected")
        await self.flow(
            [
                {
                    "id": "select",
                    "mode": "single_round",
                    "output": {"fields": ["material_refs", "selected_input"]},
                },
                {
                    "id": "think",
                    "mode": "single_round",
                    "input_from_step": "select",
                    "state_input": "selected_material_only",
                },
            ]
        )
        one = await self.begin()
        await self.finish(one, output={"material_refs": [a], "selected_input": "think"})
        two = await self.begin()
        self.assertIn("selected", two["prompt"])
        self.assertNotIn("not selected", two["prompt"])
        principal = self.runtime.execution_principal(two["execution_id"])
        self.assertEqual(
            a["id"], (await self.state.call("state.get", a, principal))["record"]["id"]
        )
        with self.assertRaises(ResearchError):
            await self.state.call("state.get", b, principal)

    async def test_limit_repeats_step_without_requiring_incomplete_structured_output(
        self,
    ):
        await self.flow(
            [
                {
                    "id": "select",
                    "mode": "single_round",
                    "output": {"fields": ["material_refs"]},
                },
                {"id": "think", "mode": "goal"},
            ]
        )
        one = await self.begin()
        await self.finish(one, tokens=100, reason="limit", output="partial")
        self.assertEqual("idle", self.runtime._instance(self.iid)["status"])
        newer = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertEqual("select", newer["step_id"])

    async def test_flow_limit_opens_new_flow_and_clears_sessions(self):
        await self.flow(
            [{"id": "a", "mode": "single_round"}, {"id": "b", "mode": "goal"}],
            {"flow": {"token_limit": 20}},
        )
        one = await self.begin()
        self.assertEqual(20, one["limits"]["token_limit"])
        await self.finish(one, tokens=20, reason="limit")
        self.assertEqual(1, self.runtime._instance(self.iid)["cycles"])
        self.assertEqual(
            "a",
            (await self.runtime.prepare_execution(self.iid, capabilities=CAPS))[
                "step_id"
            ],
        )

    async def test_hot_prompt_preserves_bound_spec_and_revoked_acl_intersects(self):
        spec = await self.begin()
        (self.root / "prompts/role.md").write_text("Changed role.")
        self.role["permissions"] = {"read": {"notes": {}}}
        await self.reload()
        self.assertIn("Original role.", spec["system_prompt"])
        self.assertEqual(
            spec["system_prompt"],
            self.runtime.get_execution(spec["execution_id"])["spec"]["system_prompt"],
        )
        principal = self.runtime.execution_principal(spec["execution_id"])
        denied = await self.state.call(
            "state.append",
            {
                "material": "notes",
                "entry": {"record_type": "item", "domain": {"body": "denied"}},
            },
            principal,
        )
        self.assertEqual("rejected", denied["status"])
        await self.finish(spec)
        self.assertIn(
            "Changed role.",
            (await self.runtime.prepare_execution(self.iid, capabilities=CAPS))[
                "system_prompt"
            ],
        )

    async def test_invalid_candidate_config_blocks_new_prepare_and_recovers(self):
        self.runtime.set_config_error({"code": "invalid_yaml"})
        await self.error(
            "configuration_invalid",
            self.runtime.prepare_execution(self.iid, capabilities=CAPS),
        )
        self.runtime.set_config_error(None)
        self.assertTrue(
            (await self.runtime.prepare_execution(self.iid, capabilities=CAPS))[
                "execution_id"
            ]
        )

    async def test_rejected_stopped_admission_retires_access_and_releases_prior_slot(self):
        (self.root / "prompts/role.md").write_text("Large synthetic research prompt. " * 3600)
        await self.reload()
        for resolver in ("reconcile", "prepare"):
            with self.subTest(resolver=resolver):
                iid = self.iid if resolver == "reconcile" else (await self.runtime.spawn("workers"))["instance_id"]
                first = await self.begin(iid)
                await self.finish(first)
                self.assertIn(iid, self.state._control()["slots"])
                with patch.object(self.state, "submit_control_change", return_value={"status":"unknown"}):
                    await self.error("admission_pending", self.runtime.prepare_execution(iid, capabilities=CAPS))
                eid = self.runtime._instance(iid)["current_execution"]
                self.assertIn(eid, self.runtime._toolsets)
                self.assertGreater(len(self.runtime.get_execution(eid)["spec"]["system_prompt"]), 100_000)
                self.store.put_local("auth_execution", eid, {"execution_id":eid, "owner":"local"})
                self.store.put_local("mcp_sessions", eid, {"execution_id":eid})

                await self.runtime.stop_instance(iid)
                pause = await self.state.submit_control_change({"kind":"project_status", "status":"paused"})
                self.assertEqual("committed", pause["status"])
                if resolver == "prepare":
                    await self.error("admission_rejected", self.runtime.prepare_execution(iid, capabilities=CAPS))
                await self.runtime.reconcile(include_history=False)
                instance = self.runtime._instance(iid)
                self.assertEqual("closed", instance["status"])
                self.assertIsNone(instance["current_execution"])
                self.assertNotIn("pending_release", instance)
                self.assertNotIn(iid, self.state._control()["slots"])
                record = self.runtime.get_execution(eid)
                self.assertEqual("rejected", record["status"])
                self.assertEqual("test-model", record["spec"]["model"])
                self.assertNotIn("prompt", record["spec"])
                self.assertNotIn("resolved", record)
                self.assertNotIn(eid, self.runtime._toolsets)
                self.assertIsNone(self.store.get_local("auth_execution", eid))
                self.assertIsNone(self.store.get_local("mcp_sessions", eid))
                self.assertEqual("rejected", self.store.operation_receipt(record["admission_operation"])["status"])

                resume = await self.state.submit_control_change({"kind":"project_status", "status":"running"})
                self.assertEqual("committed", resume["status"])
                await self.error("instance_closed", self.runtime.prepare_execution(iid, capabilities=CAPS))

    async def test_restart_releases_preexisting_closed_slot_without_reopening_instance(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                iid = self.iid if not legacy else (await self.runtime.spawn("workers"))["instance_id"]
                spec = await self.begin(iid)
                await self.finish(spec)
                instance = self.runtime._instance(iid)
                instance.update(status="closed", close_mode="immediate")
                self.store.put_local("instances", iid, instance)
                if legacy:
                    slot_key = "control/slots/" + iid
                    header = self.store.get_shared("control")
                    header["slots"] = {iid: self.store.get_shared(slot_key)}
                    with self.store.transaction():
                        self.store.put_shared("control", header)
                        self.store.delete_shared(slot_key)

                prior_history = self.runtime.history
                self.runtime = Runtime(self.config, self.state, self.tools, self.store, history=prior_history)
                pending = self.runtime._instance(iid)["pending_release"]
                self.runtime = Runtime(self.config, self.state, self.tools, self.store, history=prior_history)
                self.assertEqual(pending, self.runtime._instance(iid)["pending_release"])
                await self.runtime.reconcile(include_history=False)

                self.assertEqual("closed", self.runtime._instance(iid)["status"])
                self.assertNotIn(iid, self.state._control()["slots"])
                self.assertEqual("committed", self.store.operation_receipt(pending)["status"])

    async def test_task_waiting_does_not_take_slot_and_single_claim_then_completion(
        self,
    ):
        self.project["triggers"] = {
            "pending_notes": {
                "material": "notes",
                "where": {"status": "pending"},
                "roles": {"researcher": 1},
            }
        }
        self.role["task_completion"] = {"status_in": ["done"]}
        self.role["project_concurrency_limit"] = 1
        group = self.project["deployment"]["instance_groups"]["workers"]
        group.pop("count")
        group["max_concurrent"] = 2
        await self.runtime.stop_instance(self.iid)
        a, b = await self.append("first"), await self.append("second")
        await self.reload()
        instances = [
            i for i in self.runtime.list_instances() if i["status"] != "closed"
        ]
        self.assertEqual(2, len(instances))
        self.assertFalse((await self.state.control_snapshot())["claims"])
        first = await self.begin(instances[0]["instance_id"])
        await self.error(
            "admission_rejected",
            self.runtime.prepare_execution(
                instances[1]["instance_id"], capabilities=CAPS
            ),
        )
        ref = instances[0]["task_ref"]
        await self.state.call(
            "state.set_status",
            {**ref, "status": "done"},
            self.runtime.execution_principal(first["execution_id"]),
        )
        await self.finish(first)
        self.assertEqual(
            "closed", self.runtime._instance(instances[0]["instance_id"])["status"]
        )
        self.assertFalse((await self.state.control_snapshot())["claims"])
        await self.begin(instances[1]["instance_id"])

    async def enable_round_messages(self, read=None):
        message = {
            "name": "User messages",
            "kind": "list",
            "scope": "shared",
            "domain_fields": {
                k: {"type": "string", "description": k, "required": True}
                for k in (
                    "content",
                    "target_instance_id",
                    "target_node_id",
                    "delivery_mode",
                )
            },
        }
        dump(self.root / "states/user_messages.yaml", message)
        self.role["permissions"]["read"]["user_messages"] = {} if read is None else read
        await self.reload()

    async def test_local_agent_messages_deliver_privately_through_next_round(self):
        material = "user_messages"
        domain_fields = {
            field: {"type": "string", "description": field, "required": True}
            for field in ("content", "target_instance_id", "target_node_id", "delivery_mode", "delivery_state")
        }
        dump(self.root / f"states/{material}.yaml", {
            "kind": "list", "scope": "node_private", "domain_fields": domain_fields,
        })
        self.role["permissions"]["write"][material] = {"actions": ["append"]}
        read = {"read": {material: {"allow_export": True}}}
        for name in ("recipient", "observer"):
            dump(self.root / f"characters/{name}.yaml", {
                "name": name, "prompt": self.role["prompt"], "permissions": read,
            })
            self.project["deployment"]["instance_groups"][name] = {
                "count": 1, "character": name, "executor": "api", "model": "test-model",
                "limits": {"round": {"token_limit": 100}},
            }
        await self.reload()
        await self.runtime.reconcile()
        local = {i["role_id"]: i["instance_id"] for i in self.runtime.list_instances()}
        sender = await self.begin()
        sender_id = sender["execution_id"]
        identity = self.runtime.execution_principal(sender_id)
        toolset = self.runtime.execution_toolset(sender_id)
        self.assertIn("agent.send", toolset.ids)

        async def send(target, content, call):
            return await self.tools.invoke(
                "agent.send", {"instance_id": target, "content": content}, identity, call, toolset=toolset,
            )

        body = "请核对第二节的系数。"
        response = await send(local["recipient"], body, "message")
        self.assertEqual("completed", response["status"], response)
        receipt = response["result"]
        self.assertEqual("committed", receipt["status"], response)
        message_id = receipt["result"]["record_ids"][0]
        self.assertEqual(response, await send(local["recipient"], body, "message"))
        self.assertNotIn(body, json.dumps(self.store.snapshot(), ensure_ascii=False))
        self.assertIsNone(self.store.get_record(material, message_id, "shared"))
        unrelated = await self.begin(local["observer"])
        observer = self.runtime.execution_principal(unrelated["execution_id"])
        self.assertNotIn("agent.send", self.runtime.execution_toolset(unrelated["execution_id"]).ids)
        self.assertNotIn(body, unrelated["prompt"])
        await self.error("not_found_or_not_visible", self.state.call("state.get", {
            "material": material, "id": message_id,
        }, observer))
        for view in ("records", "history"):
            listing = await self.state.call("state.query", {"material": material, "view": view}, observer)
            self.assertEqual([], listing["items"])
        export = await self.state.call("state.export", {
            "material": material, "selection": [message_id],
        }, observer)
        self.assertEqual(0, export["record_count"])
        wrong_node = await self.state.call("state.append", {"material": material, "entry": {
            "domain": {"content": "blocked", "target_instance_id": local["recipient"],
                       "target_node_id": "other-node", "delivery_mode": "next_round", "delivery_state": "saved"},
        }}, identity)
        self.assertEqual("invalid_message", wrong_node["error"]["code"])
        unauthorized_target = await send("missing", body, "unknown-target")
        self.assertEqual("message_target", unauthorized_target["result"]["error"]["code"])

        target = await self.begin(local["recipient"])
        self.assertIn(body, target["prompt"])
        self.assertIn("本轮收到的智能体私信", target["prompt"])
        self.assertIn(local["researcher"], target["prompt"])
        self.assertEqual([message_id], target["message_ids"])
        await self.finish(target)
        second_round = await self.begin(local["recipient"])
        self.assertEqual([], second_round["message_ids"])

        self.role["tools"] = ["state.get"]
        await self.reload()
        revoked = await send(local["recipient"], body, "revoked")
        self.assertEqual("tool_forbidden", revoked["error"]["code"])

    async def test_native_send_is_absent_when_the_yaml_cannot_store_its_message(self):
        material = "user_messages"
        path = self.root / f"states/{material}.yaml"
        self.role["permissions"]["write"][material] = {"actions": ["append"]}
        dump(self.root / "characters/researcher.yaml", self.role)
        fields = {
            name: {"type": "string", "description": name, "required": True}
            for name in ("content", "target_instance_id", "target_node_id", "delivery_mode")
        }
        variants = [
            {**fields, "delivery_mode": {**fields["delivery_mode"], "enum": ["immediate"]}},
            {**fields, "purpose": {"type": "string", "description": "用途", "required": True}},
        ]
        for definition in variants:
            dump(path, {"kind": "list", "scope": "node_private", "domain_fields": definition})
            config = load_project(self.root)
            tools = ToolRegistry(config, self.state, self.store).configured_descriptors(config.resolve("workers"))
            self.assertNotIn("agent.send", [tool["id"] for tool in tools])

    async def test_messages_are_delivered_at_actual_start_once(self):
        await self.enable_round_messages()
        receipt = await self.state.call(
            "state.append",
            {
                "material": "user_messages",
                "entry": {
                    "record_type": "item",
                    "domain": {
                        "content": "Review this message",
                        "target_instance_id": self.iid,
                        "target_node_id": "node-a",
                        "delivery_mode": "next_round",
                    },
                },
            },
            self.operator,
        )
        self.assertEqual("committed", receipt["status"])
        spec = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertIn("Review this message", spec["prompt"])
        self.assertFalse(self.store.list_local("message_deliveries"))
        await self.runtime.report_execution(
            spec["execution_id"], {"kind": "starting", "report_seq": 0}
        )
        eid = spec["execution_id"]
        started = {"kind":"started", "report_seq":1, "handle":"actual"}
        await self.error("invalid_report", self.runtime.report_execution(eid, {**started, "session_resumable":"false"}))
        self.assertFalse(self.store.list_local("message_deliveries"))
        self.assertNotIn(eid, self.runtime._clock_starts)
        with patch.object(self.runtime.history, "started", side_effect=OSError("interrupted write")):
            with self.assertRaises(OSError):
                await self.runtime.report_execution(eid, started)
        self.assertFalse(self.store.list_local("message_deliveries"))
        self.assertNotIn(eid, self.runtime._clock_starts)
        self.assertEqual("starting", self.runtime.get_execution(eid)["status"])
        statements = []
        self.store.db.set_trace_callback(statements.append)
        try:
            await self.runtime.report_execution(eid, started)
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(1, statements.count("COMMIT"))
        self.assertEqual(1, len(self.store.list_local("message_deliveries")))
        await self.finish(spec)
        self.assertNotIn(
            "Review this message",
            (await self.runtime.prepare_execution(self.iid, capabilities=CAPS))[
                "system_prompt"
            ],
        )

    async def test_next_round_keeps_registration_order_across_clock_rollback_and_checkpoint(self):
        await self.enable_round_messages()
        ids = ["z-first","a-correction"]
        for rid, content, stamp in zip(ids,["先检查定义","再采用更正后的定义"],["2099-01-01","2001-01-01"]):
            domain = {"content":content,"target_instance_id":self.iid,"target_node_id":"node-a","delivery_mode":"next_round"}
            with (patch("cordate.state.api.new_id", return_value=rid),
                  patch("cordate.state.api.utc_now", return_value=stamp)):
                result = await self.state.call("state.append",{"material":"user_messages","entry":{"domain":domain}},
                                               self.operator,operation_id="send-"+rid)
            self.assertEqual("committed",result["status"],result)
        self.store.install_snapshot(self.store.snapshot())
        spec = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertEqual(ids,spec["message_ids"])
        self.assertLess(spec["prompt"].index("先检查定义"),spec["prompt"].index("再采用更正后的定义"))

    async def test_unreadable_message_text_waits_and_hidden_metadata_stays_out_of_prompt(self):
        routing = ["domain.target_instance_id","domain.target_node_id","domain.delivery_mode"]
        await self.enable_round_messages({"fields":routing})
        domain = {"content":"Deliver once readable","target_instance_id":self.iid,
                  "target_node_id":"node-a","delivery_mode":"next_round"}
        sent = await self.state.call("append",{"material":"user_messages","entry":{"domain":domain}},self.operator)
        rid, = sent["result"]["record_ids"]
        first = await self.begin()
        self.assertEqual([],first["message_ids"])
        self.assertNotIn(domain["content"],first["prompt"])
        await self.finish(first)
        self.assertIsNone(self.store.get_local("message_deliveries",rid))
        self.role["permissions"]["read"]["user_messages"] = {"fields":[*routing,"domain.content"]}
        await self.reload()
        second = await self.begin()
        self.assertEqual([rid],second["message_ids"])
        self.assertIn(domain["content"],second["prompt"])
        self.assertNotIn(rid,second["prompt"])
        self.assertNotIn("创建时间", second["prompt"].split("以下是本轮收到的用户留言", 1)[1])
        self.assertIsNotNone(self.store.get_local("message_deliveries",rid))

    async def test_message_selection_filters_old_and_other_targets_without_cursor_snapshots(self):
        await self.enable_round_messages()
        base = {"record_type":"item","record_state":"active"}
        route = {"target_instance_id":self.iid,"target_node_id":"node-a","delivery_mode":"next_round"}
        expected = []
        with self.store.transaction():
            for i in range(310):
                rid = f"message-{i:03}"
                domain = {**route,"content":rid}
                record = {**base,"id":rid,"domain":domain}
                if i < 135:
                    self.store.put_local("message_deliveries",rid,{"instance_id":self.iid})
                elif i < 174:
                    domain.update(target_instance_id="another")
                elif i == 174:
                    domain.update(target_node_id="another")
                elif i == 175:
                    domain.update(delivery_mode="immediate")
                elif i == 176:
                    record.update(record_state="void")
                else:
                    expected.append(rid)
                self.store.put_record("user_messages","shared",record)
        spec = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertEqual(expected,spec["message_ids"])
        self.assertEqual({},self.store.list_local("query_cursors"))

    async def test_host_ignores_executor_but_model_and_session_owner_are_real(self):
        self.project["deployment"]["execution_source"] = "host"
        self.project["deployment"]["instance_groups"]["workers"][
            "executor"
        ] = "not-installed"
        await self.reload()
        spec = await self.runtime.prepare_execution(
            self.iid, owner="host-one", capabilities=CAPS
        )
        self.assertEqual("host:host-one", spec["executor"])
        await self.error(
            "execution_owned",
            self.runtime.prepare_execution(
                self.iid, owner="host-two", capabilities=CAPS
            ),
        )

    async def test_finite_loop_completed_slot_is_not_automatically_recreated(self):
        self.role["execution"] = {"mode": "single_round", "loop": {"max_cycles": 1}}
        await self.reload()
        spec = await self.begin()
        await self.finish(spec)
        await self.error(
            "loop_exhausted",
            self.runtime.prepare_execution(self.iid, capabilities=CAPS),
        )
        await self.runtime.reconcile()
        self.assertEqual(1, len(self.runtime.list_instances()))
        self.assertEqual("closed", self.runtime._instance(self.iid)["status"])
        await self.runtime.restart(self.iid)
        await self.begin()

    async def test_worker_exit_advances_while_original_state_receipt_is_pending(
        self,
    ):
        spec = await self.begin()
        pending = []
        local = self.state.local_committer

        class DelayedStateCommit:
            async def submit(_, command, operation_id):
                if command["kind"] == "state":
                    pending.append((copy.deepcopy(command), operation_id))
                    return {"status": "unknown", "operation_id": operation_id}
                return await local.submit(command, operation_id)

        self.state.committer = DelayedStateCommit()
        principal = self.runtime.execution_principal(spec["execution_id"])
        arguments = {
            "material": "notes",
            "entry": {"record_type": "item", "domain": {"body": "once"}},
        }
        result = await self.tools.invoke(
            "state.append",
            arguments,
            principal,
            "effect-one",
            toolset=self.runtime.execution_toolset(spec["execution_id"]),
            checkpoint=lambda: self.runtime.checkpoint(spec["execution_id"]),
        )
        self.assertEqual("unknown", result["status"])
        denied = await self.tools.invoke(
            "state.append",
            arguments,
            principal,
            "different-call",
            toolset=self.runtime.execution_toolset(spec["execution_id"]),
            checkpoint=lambda: self.runtime.checkpoint(spec["execution_id"]),
        )
        self.assertNotEqual("completed", denied["status"])
        self.assertEqual(
            1,
            len(pending),
            "Unknown side effects must not be replayed with a fresh call identity",
        )
        self.assertEqual("finished", (await self.finish(spec))["status"])
        snapshot = await self.state.control_snapshot()
        self.assertEqual(0, snapshot["budget"]["reserved_tokens"])
        self.assertTrue(snapshot["executions"][spec["execution_id"]]["finished"])
        self.assertIn(
            pending[0][1],
            snapshot["executions"][spec["execution_id"]]["pending_operations"],
        )
        self.assertEqual(1, self.runtime._instance(self.iid)["cycles"])
        next_spec = await self.begin()
        self.assertNotEqual(spec["execution_id"], next_spec["execution_id"])
        self.assertEqual("committed", (await local.submit(*pending[0]))["status"])
        await self.runtime.reconcile()
        await self.runtime.reconcile()
        await self.finish(spec)
        self.assertEqual(1, self.runtime._instance(self.iid)["cycles"])
        self.assertEqual(
            next_spec["execution_id"],
            self.runtime._instance(self.iid)["current_execution"],
        )
        self.assertEqual(1, len(self.store.list_records("notes")))
        self.assertEqual(
            1, len(pending), "The framework must not replay the original state call"
        )

    async def test_settlement_retries_keep_original_command_if_close_condition_changes(
        self,
    ):
        spec = await self.begin()
        local = self.state.local_committer
        submissions = []

        class DelayedSettlement:
            async def submit(_, command, operation_id):
                if (
                    command["kind"] == "control"
                    and command["command"]["kind"] == "settle"
                ):
                    submissions.append(copy.deepcopy(command))
                    if len(submissions) == 1:
                        return {"status": "unknown", "operation_id": operation_id}
                return await local.submit(command, operation_id)

        self.state.committer = DelayedSettlement()
        self.assertEqual("finished", (await self.finish(spec))["status"])
        self.assertTrue(
            self.runtime.get_execution(spec["execution_id"])["accounting_pending"]
        )
        next_spec = await self.begin()
        self.assertNotEqual(spec["execution_id"], next_spec["execution_id"])
        await self.finish(next_spec)
        await self.runtime.stop_instance(self.iid)
        await self.runtime.reconcile()
        first_submissions = [
            c
            for c in submissions
            if c["command"]["execution_id"] == spec["execution_id"]
        ]
        self.assertEqual(2, len(first_submissions))
        self.assertEqual(first_submissions[0], first_submissions[1])
        self.assertEqual("closed", self.runtime._instance(self.iid)["status"])
        self.assertFalse((await self.state.control_snapshot())["slots"])

    async def test_task_worker_failure_continues_without_framework_retry_policy(self):
        self.project["triggers"] = {
            "pending_notes": {
                "material": "notes",
                "where": {"status": "pending"},
                "roles": {"researcher": 1},
            }
        }
        self.role["task_completion"] = {"status_in": ["done"]}
        group = self.project["deployment"]["instance_groups"]["workers"]
        group.pop("count")
        group["max_concurrent"] = 1
        await self.runtime.stop_instance(self.iid)
        await self.append("pending target")
        await self.reload()
        instance = next(i for i in self.runtime.list_instances() if i.get("task_key"))
        iid = instance["instance_id"]
        for cycle in range(3):
            spec = await self.begin(iid)
            await self.finish(spec, reason="failed")
            await self.runtime.reconcile()
            current = self.runtime._instance(iid)
            self.assertEqual("idle", current["status"])
            self.assertEqual(cycle + 1, current["cycles"])
            self.assertEqual(0, current["attempt"])
        self.assertEqual(
            1, len([i for i in self.runtime.list_instances() if i.get("task_key")])
        )
        self.assertEqual(
            30, (await self.state.control_snapshot())["budget"]["used_tokens"]
        )

    async def test_verified_failed_rounds_continue_until_configured_cycle_limit(self):
        self.role["execution"] = {"mode": "single_round", "loop": {"max_cycles": 3}}
        await self.reload()
        ids = []
        for cycle in range(3):
            spec = await self.begin()
            ids.append(spec["execution_id"])
            await self.finish(spec, reason="failed")
            self.assertEqual("idle", self.runtime._instance(self.iid)["status"])
            self.assertEqual(cycle + 1, self.runtime._instance(self.iid)["cycles"])
        self.assertEqual(3, len(set(ids)))
        await self.error(
            "loop_exhausted",
            self.runtime.prepare_execution(self.iid, capabilities=CAPS),
        )
        self.assertEqual("closed", self.runtime._instance(self.iid)["status"])

    async def test_verified_not_started_round_advances_and_manual_stop_still_closes(
        self,
    ):
        spec = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        for facts in ({"usage":"unknown"}, {"usage":{"tokens":8, "execution_seconds":0}}, {"paused":False}):
            report = {"kind":"finished", "report_seq":0, "reason":"not_started", "ended_confirmed":True, **facts}
            await self.error("invalid_report", self.runtime.report_execution(spec["execution_id"], report))
            self.assertEqual("prepared", self.runtime.get_execution(spec["execution_id"])["status"])
        outcome = await self.runtime.report_execution(
            spec["execution_id"],
            {
                "kind": "finished",
                "report_seq": 0,
                "reason": "not_started",
                "ended_confirmed": True,
                "usage": {"tokens": 0, "execution_seconds": 0},
            },
        )
        self.assertEqual("finished", outcome["status"])
        self.assertEqual("idle", self.runtime._instance(self.iid)["status"])
        self.assertEqual(1, self.runtime._instance(self.iid)["cycles"])
        next_spec = await self.begin()
        self.assertNotEqual(spec["execution_id"], next_spec["execution_id"])
        await self.runtime.stop_instance(self.iid)
        await self.finish(next_spec, reason="failed")
        self.assertEqual("closed", self.runtime._instance(self.iid)["status"])

    async def test_failed_flow_step_advances_to_next_step_then_new_flow(self):
        await self.flow(
            [
                {"id": "research", "mode": "single_round"},
                {"id": "review", "mode": "single_round"},
            ]
        )
        first = await self.begin()
        await self.finish(first, reason="failed")
        second = await self.begin()
        self.assertEqual("review", second["step_id"])
        await self.finish(second, reason="failed")
        third = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertEqual("research", third["step_id"])
        self.assertEqual(1, self.runtime._instance(self.iid)["cycles"])

    async def test_local_exit_and_bill_survive_disconnection(self):
        from unittest.mock import patch

        spec = await self.begin()
        eid = spec["execution_id"]
        original = self.state.committer.submit
        async def save(command, op):
            return {"status": "saved_locally", "operation_id": op}
        with patch.object(self.state.committer, "submit", side_effect=save):
            result = await self.finish(spec, tokens=13)
        self.assertEqual("finished", result["status"])
        self.assertEqual(1, self.runtime._instance(self.iid)["cycles"])
        self.assertTrue(self.runtime.get_execution(eid)["accounting_pending"])
        for op in ["end_" + eid, "settle_" + eid + "_2"]:
            command = self.store.operation(op)["command"]
            self.assertEqual("committed", (await original(command, op))["status"])
        await self.runtime.reconcile()
        execution = self.runtime.get_execution(eid)
        self.assertFalse(execution["accounting_pending"])
        self.assertEqual("committed", execution["end_receipt"]["status"])
        self.assertEqual(13, self.state._control()["budget"]["used_tokens"])

    async def test_queued_accounting_replay_does_not_hold_reconciliation_or_stop(self):
        import time
        from types import SimpleNamespace
        from cordate.network.protocol import NetworkCommitter

        group = self.project["deployment"]["instance_groups"]["workers"]
        group.update(count=3, limits={"round":{"token_limit":10}})
        await self.reload()
        slots = self.runtime.list_instances(include_history=False)
        rounds = [await self.begin(instance["instance_id"]) for instance in slots[:-1]]
        spare = slots[-1]["instance_id"]
        entered, release = asyncio.Event(), asyncio.Event()
        committer = NetworkCommitter(SimpleNamespace(
            state=self.state, store=self.store, node_id=self.config.node_id,
            _closed=False, _activation_pending=False, _notified_position=None,
            _clock=time.monotonic, _heartbeat_interval=5,
        ))
        sends = []

        async def transport(envelope, opid, coordinator, *, locally_saved):
            if not self.state.ready:
                self.assertTrue(locally_saved)
                return {"status":"saved_locally", "operation_id":opid, "record_id":None}
            if envelope["command"]["kind"] == "settle":
                sends.append(opid)
                entered.set()
                await release.wait()
            receipt = await self.state.local_committer.submit(envelope, opid)
            self.store.delete_local("network_outbox", opid)
            return receipt

        with (patch.object(self.state, "committer", committer),
              patch.object(committer, "coordinator", return_value="fixture-arbiter"),
              patch.object(committer, "_submit_registered", side_effect=transport)):
            with patch.object(self.state, "ready", False):
                for spec in rounds:
                    self.assertEqual("finished", (await self.finish(spec, tokens=2))["status"])
                self.assertEqual(4, len(self.store.list_local("network_outbox")))
                with (patch.object(committer, "submit", wraps=committer.submit) as submissions,
                      patch.object(self.store, "put_local", wraps=self.store.put_local) as writes):
                    for _ in range(2):
                        await self.runtime.reconcile(include_history=False)
                submissions.assert_not_awaited()
                self.assertFalse(any(call.args[0] == "executions" for call in writes.call_args_list))
                retry = f"settle_{rounds[0]['execution_id']}_2"
                self.store.delete_local("network_outbox", retry)
                with patch.object(committer, "submit", wraps=committer.submit) as submissions:
                    await self.runtime.reconcile(include_history=False)
                self.assertEqual([retry], [call.args[1] for call in submissions.await_args_list])
                self.assertEqual({"type":"accounting"}, self.store.get_local("network_outbox", retry))

            background = asyncio.create_task(committer.flush_outbox())
            owners = [background]
            try:
                await asyncio.wait_for(entered.wait(), 2)
                reconcile = asyncio.create_task(self.runtime.reconcile(include_history=False))
                stop = asyncio.create_task(self.runtime.stop_instance(spare))
                owners.extend((reconcile, stop))
                _, stopped = await asyncio.wait_for(asyncio.shield(asyncio.gather(reconcile, stop)), 2)
                self.assertEqual("closed", stopped["status"])
                self.assertFalse(background.done())
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(*owners, return_exceptions=True), 5)
            await self.runtime.reconcile(include_history=False)
            self.assertCountEqual([f"settle_{spec['execution_id']}_2" for spec in rounds], sends)
            self.assertFalse(self.store.list_local("network_outbox"))
            for spec in rounds:
                execution = self.runtime.get_execution(spec["execution_id"])
                self.assertFalse(execution["accounting_pending"])
                self.assertEqual("committed", execution["settlement_receipt"]["status"])
            self.assertEqual(4, self.state._control()["budget"]["used_tokens"])
            next_round = await self.begin(rounds[0]["instance_id"])
            self.assertNotEqual(rounds[0]["execution_id"], next_round["execution_id"])

    async def test_confirmed_exit_with_unknown_result_and_usage_allows_next_round(self):
        await self.state.submit_control_change(
            {"kind": "set_limits", "token_limit": 200, "execution_time_limit": None}
        )
        ids = []
        for _ in range(2):
            spec = await self.begin()
            ids.append(spec["execution_id"])
            result = await self.runtime.report_execution(
                spec["execution_id"],
                {
                    "kind": "finished",
                    "report_seq": 2,
                    "reason": "unknown",
                    "ended_confirmed": True,
                },
            )
            self.assertEqual("finished", result["status"])
            self.assertTrue(
                self.runtime.get_execution(spec["execution_id"])["accounting_pending"]
            )
        budget = (await self.state.control_snapshot())["budget"]
        self.assertEqual(
            0, budget["used_tokens"], "Unknown usage must not be fabricated"
        )
        self.assertEqual(200, budget["reserved_tokens"])
        await self.error(
            "budget_unavailable",
            self.runtime.prepare_execution(self.iid, capabilities=CAPS),
        )
        await self.runtime.report_execution(
            ids[0],
            {
                "kind": "finished",
                "report_seq": 3,
                "reason": "failed",
                "ended_confirmed": True,
                "usage": {"tokens": 30, "execution_seconds": 1},
            },
        )
        budget = (await self.state.control_snapshot())["budget"]
        self.assertEqual(30, budget["used_tokens"])
        self.assertEqual(100, budget["reserved_tokens"])
        next_spec = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertEqual(70, next_spec["limits"]["token_limit"])
        self.assertEqual(
            2,
            self.runtime._instance(self.iid)["cycles"],
            "Late accounting must not advance again",
        )
        await self.error("execution_not_running", self.runtime.checkpoint(ids[0]))

    async def test_worker_exit_still_waits_for_live_tool_handler_not_receipt(self):
        entered, release = asyncio.Event(), asyncio.Event()
        (self.root / "tools").mkdir(exist_ok=True)
        (self.root / "tools/wait.md").write_text("""---
id: custom.wait
description: Wait for a controlled live handler
implementation: fixture:wait
input_schema:
  type: object
  properties: {}
  additionalProperties: false
output_schema:
  type: object
---
A real async tool used to verify the worker exit boundary.
""")

        async def handler(args, context):
            entered.set()
            await release.wait()
            return {"done": True}

        self.tools.register_implementation("fixture:wait", handler, execution="async")
        await self.reload()
        spec = await self.begin()
        work = asyncio.create_task(
            self.tools.invoke(
                "custom.wait",
                {},
                self.runtime.execution_principal(spec["execution_id"]),
                "live-handler",
                toolset=self.runtime.execution_toolset(spec["execution_id"]),
                checkpoint=lambda: self.runtime.checkpoint(spec["execution_id"]),
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.assertEqual(
                "settling", (await self.finish(spec, reason="failed"))["status"]
            )
            await self.error(
                "settlement_pending",
                self.runtime.prepare_execution(self.iid, capabilities=CAPS),
            )
            self.assertFalse(
                (await self.state.control_snapshot())["executions"][
                    spec["execution_id"]
                ]["finished"]
            )
        finally:
            release.set()
            await asyncio.wait_for(work, 2)
        await self.runtime.reconcile()
        self.assertEqual("idle", self.runtime._instance(self.iid)["status"])
        self.assertNotEqual(spec["execution_id"], (await self.begin())["execution_id"])

    async def test_missing_usage_keeps_flow_allowance_separate_from_known_usage(self):
        await self.flow(
            [
                {"id": "first", "mode": "single_round"},
                {"id": "second", "mode": "single_round"},
            ],
            {"flow": {"token_limit": 150}},
        )
        first = await self.begin()
        await self.runtime.report_execution(
            first["execution_id"],
            {
                "kind": "finished",
                "report_seq": 2,
                "reason": "failed",
                "ended_confirmed": True,
            },
        )
        second = await self.begin()
        self.assertEqual("second", second["step_id"])
        self.assertEqual(50, second["limits"]["token_limit"])
        await self.finish(second, tokens=40, reason="failed")
        self.assertEqual(1, self.runtime._instance(self.iid)["cycles"])
        self.assertEqual(
            40, (await self.state.control_snapshot())["budget"]["used_tokens"]
        )
        self.assertEqual(
            100, (await self.state.control_snapshot())["budget"]["reserved_tokens"]
        )

    async def test_interrupted_tool_retirement_retries_without_advancing_twice(self):
        from unittest.mock import patch
        spec=await self.begin()
        eid=spec["execution_id"]
        with patch.object(self.tools,"retire_execution",side_effect=OSError("interrupted cleanup")), self.assertRaises(OSError):
            await self.finish(spec,tokens=7)
        self.assertEqual("settling",self.runtime.get_execution(eid)["status"])
        self.assertEqual(0,self.runtime._instance(self.iid)["cycles"])
        await self.runtime.reconcile()
        self.assertEqual("finished",self.runtime.get_execution(eid)["status"])
        self.assertEqual(1,self.runtime._instance(self.iid)["cycles"])
        self.assertEqual(7,(await self.state.control_snapshot("budget"))["budget"]["used_tokens"])

    async def test_late_flow_usage_survives_interrupted_local_settlement(self):
        from unittest.mock import patch
        await self.flow([{"id":"first","mode":"single_round"}, {"id":"second","mode":"single_round"}],
                        {"flow":{"token_limit":150}})
        first = await self.begin()
        eid = first["execution_id"]
        await self.runtime.report_execution(eid, {"kind":"finished", "report_seq":2,
            "reason":"failed", "ended_confirmed":True})
        before = self.runtime._instance(self.iid)
        self.assertEqual(100,before["flow_reserved"]["tokens"])
        save = self.store.put_local
        def fail_once(namespace, key, value):
            if namespace == "executions" and key == eid and "settlement_command" in value:
                raise OSError("interrupted local settlement")
            return save(namespace, key, value)
        late = {"kind":"finished", "report_seq":3, "reason":"failed", "ended_confirmed":True,
                "usage":{"tokens":30,"execution_seconds":1}}
        with patch.object(self.store,"put_local",side_effect=fail_once), self.assertRaises(OSError):
            await self.runtime.report_execution(eid,late)
        self.assertEqual(before["flow_usage"],self.runtime._instance(self.iid)["flow_usage"])
        self.assertEqual(before["flow_reserved"],self.runtime._instance(self.iid)["flow_reserved"])
        await self.runtime.report_execution(eid,late)
        self.assertEqual(30,self.runtime._instance(self.iid)["flow_usage"]["tokens"])
        self.assertEqual(30,(await self.state.control_snapshot("budget"))["budget"]["used_tokens"])

    async def test_hot_switch_into_flow_does_not_resume_a_previous_single_round(self):
        self.project["deployment"]["instance_groups"]["workers"]["limits"]["round"][
            "on_limit"
        ] = "resume_session"
        await self.reload()
        previous = await self.begin()
        await self.finish(previous, reason="limit", session="old-single-session")
        self.assertTrue(self.runtime._instance(self.iid).get("next_session"))
        await self.flow(
            [{"id": "first", "mode": "single_round", "session": {"action": "new"}}]
        )
        new = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        self.assertEqual({"action": "new"}, new["session"])

    async def test_driver_shutdown_records_start_race_without_permanently_closing_instance(
        self,
    ):
        value = await self.runtime.prepare_execution(self.iid, capabilities=CAPS)
        eid = value["execution_id"]
        await self.runtime.report_execution(eid, {"kind": "starting", "report_seq": 0})
        await self.runtime.request_execution_stop(eid)
        await self.runtime.report_execution(
            eid, {"kind": "started", "report_seq": 1, "handle": "late-process-handle"}
        )
        self.assertEqual("stopping", self.runtime.get_execution(eid)["status"])
        self.assertEqual(
            "late-process-handle", self.runtime.get_execution(eid)["handle"]
        )
        await self.error("execution_not_running", self.runtime.checkpoint(eid))
        await self.finish(value, reason="stopped")
        self.assertEqual("idle", self.runtime._instance(self.iid)["status"])
        self.assertIsNone(self.runtime._instance(self.iid)["close_mode"])
        self.assertTrue(
            (await self.runtime.prepare_execution(self.iid, capabilities=CAPS))[
                "execution_id"
            ]
        )


if __name__ == "__main__":
    unittest.main()
