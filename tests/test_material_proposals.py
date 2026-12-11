"""Generic graph workflow; no dependency on an example's reviewer or status names."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.state import SQLiteStore, StateService
from cordate.web.materials import graph_page, status_page
from test_state import make_config


class MaterialProposalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = make_config(tmp.name)
        self.schema = cfg.states["lemmas"] = {
            "id": "lemmas", "kind": "graph", "scope": "shared",
            "domain_fields": {"claim": {"type": "string", "required": True},
                              "parent": {"type": "record_ref"}}, "graph_links": {"parent": "in"},
            "initial_status": "verified", "status_values": ["pending", "returned", "verified"],
            "proposal": {"pending": "pending", "returned": ["returned"]},
            "status_transitions": [{"from": ["pending"], "to": end} for end in ("returned", "verified")],
        }
        self.author = Principal(cfg.project_id, "a", "writer", "one")
        self.referee = Principal(cfg.project_id, "a", "checker", "two")
        cfg.characters.update(writer={"permissions": {"read": {"lemmas": {}}, "propose": {"lemmas": {}}}},
                              checker={"permissions": {"read": {"lemmas": {}}, "write": {"lemmas": {"actions": ["set_status"]}}}})
        cfg.raw["triggers"] = {"review": {"material": "lemmas", "where": {"status": "pending", "record_state": "proposal"},
                                          "roles": {"checker": 1}}}
        self.store = SQLiteStore(Path(tmp.name)/"state.sqlite")
        self.addCleanup(self.store.close)
        self.state = StateService(cfg, self.store)

    async def call(self, tool, principal=None, op=None, **args):
        return await self.state.call("state."+tool, {"material": "lemmas", **args}, principal or self.author, op)

    async def denied(self, fn):
        try:
            result = await fn
        except ResearchError:
            return
        self.assertEqual("rejected", result["status"], result)

    async def test_return_revise_same_record_then_promote_and_close_review_queue(self):
        entry = {"domain": {"claim": "first"}}
        receipt = await self.call("propose", op="submit", entry=entry)
        self.assertEqual(receipt, await self.call("propose", op="submit", entry=entry))
        rid = receipt["result"]["record_ids"][0]
        prior = (await self.call("get", id=rid))["record"]
        self.assertEqual([], (await self.call("query"))["items"])
        for explicit in ("proposal",{"eq":"proposal"},{"in":["active","proposal"]}):
            query = {"where":{"record_state":explicit}}
            self.assertEqual([rid],[item["id"] for item in (await self.call("query",**query))["items"]])
            other = replace(self.author,instance_id="another-writer")
            self.assertEqual([], (await self.call("query",other,**query))["items"])
        self.assertEqual([], (await self.call("query",where={"record_state":{"ne":"active"}}))["items"])
        self.assertEqual(0, graph_page(self.store, "lemmas", self.schema)["total_nodes"])
        self.assertEqual(1, status_page(self.store, "lemmas", self.schema, proposals=True)["total"])
        other = replace(self.author, instance_id="another")
        await self.denied(self.call("get", other, id=rid))
        await self.denied(self.call("propose", other, id=rid, expected_revision=1, entry=entry))
        await self.denied(self.call("propose", entry={"domain": {"claim":"uses candidate", "parent":{"material":"lemmas","id":rid}}}))
        await self.denied(self.call("set_status", id=rid, status="verified", expected_revision=1))
        result = await self.call("set_status", self.referee, id=rid, status="returned", expected_revision=1)
        self.assertEqual("committed", result["status"], result)
        self.assertTrue(all(e.get("superseded") for e in self.state._control()["trigger_events"].values()))
        entry["domain"]["claim"] = "revised"
        revised = await self.call("propose", id=rid, expected_revision=1, entry=entry)
        self.assertEqual([rid], revised["result"]["record_ids"])
        events = list(self.state._control()["trigger_events"].values())
        self.assertEqual(2, len(events))
        self.assertEqual(1, sum(not e.get("superseded") for e in events))
        await self.denied(self.call("set_status", self.referee, id=rid, status="verified", expected_revision=1))
        rev = revised["result"]["proposal_revision"]
        accepted = await self.call("set_status", self.referee, id=rid, status="verified", expected_revision=rev)
        self.assertEqual("committed", accepted["status"], accepted)
        now = (await self.call("get", id=rid))["record"]
        self.assertEqual(("active","verified","revised"), (now["record_state"],now["status"],now["domain"]["claim"]))
        for name in ("id", "author", "created_at"):
            self.assertEqual(prior[name], now[name])
        self.assertEqual(1, graph_page(self.store,"lemmas",self.schema)["total_nodes"])
        self.assertEqual(0, status_page(self.store,"lemmas",self.schema,proposals=True)["total"])
        await self.denied(self.call("propose", id=rid, expected_revision=rev, entry=entry))

    async def test_token_and_bound_scope_do_not_authorize_a_new_proposal(self):
        entry = {"domain": {"claim": "s"}}
        policy = {"roles": ["writer"], "materials": {"lemmas": {"read": True, "write": True}}}
        self.store.put_shared("node_policy:a", policy)
        admission = await self.state.submit_control_change({
            "kind":"admit", "execution_id":"author-round", "instance_id":"one", "node_id":"a",
            "role_id":"writer", "owner":"controlled", "model_admission":{
                "model":"test-model","source":"controlled","selection":"pinned_backend"
            }, "tokens_reservation":0, "seconds_reservation":0,
        })
        self.assertEqual("committed", admission["status"], admission)
        self.author = replace(self.author, execution_id="author-round")
        await self.denied(self.call("propose", entry=entry))
        policy["materials"]["lemmas"] = {"propose": True}
        self.store.put_shared("node_policy:a", policy)
        await self.denied(self.call("propose", replace(self.author, permission_layers=({"propose":{"lemmas":{"records":"bound_record"}}},)), entry=entry))
        result = await self.call("propose", entry=entry)
        self.assertEqual("committed", result["status"], result)
        await self.denied(self.call("append", entry=entry))
