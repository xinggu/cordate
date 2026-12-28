import unittest
import tempfile
from pathlib import Path
from decimal import Decimal
from unittest.mock import patch

from cordate import catalog_updates
from cordate.errors import ResearchError
from cordate.pricing import (catalog_at,claude_meter,meter,openai_meter,quotes,read_usage_report,record_request)
from cordate.state import SQLiteStore

DAY="2026-11-16T08:30:00+08:00"
UPDATED="2026-11-24T10:00:00+08:00"
TERRA="gpt-6.1-terra"

class PricingTests(unittest.TestCase):
    def test_bilingual_review_evidence_keeps_existing_price_and_evidence(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "cordate.pricing.local_catalog_directory", return_value=Path(temporary)
        ):
            before = catalog_at(DAY)
            reviewed = catalog_updates.review_catalog()
            item = {"model": "openai/" + TERRA, "status": "pending", "evidence": "等候核验"}
            with self.assertRaises(ResearchError):
                catalog_updates.publish_catalog(reviewed["revision"], [{**item, "evidence_en": " "}])
            bilingual = {**item, "evidence_en": "Awaiting verification"}
            report = catalog_updates.publish_catalog(reviewed["revision"], [bilingual])
            self.assertEqual(item["evidence"], report["changes"][0]["evidence"])
            self.assertEqual(bilingual["evidence_en"], report["changes"][0]["evidence_en"])
            self.assertEqual(report, catalog_updates.review_catalog()["last_review"])
            self.assertEqual(before, catalog_at(DAY))

    def test_conflicting_request_totals_discard_only_the_current_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=SQLiteStore(Path(tmp)/"usage.sqlite")
            try:
                for eid, total in (("a",10),("c",5)):
                    db.put_local("executions",eid,{"started_at":DAY,"usage":{"tokens":total},"usage_known":True,
                                 "spec":{"model":"fallback","model_admission":{"source":"unknown"}}})
                for eid, model, key, tokens in (("a","x","1",6),("a","x","2",4),("b","orphan","3",99),
                                                ("c","x","4",4),("c","y","5",9)):
                    db.put_local("model_usage",key,{"execution":eid,"model":model,"source":"unknown",
                                 "single":True,"tokens":{"total":tokens},"quotes":{}})
                report=read_usage_report(db.path)
                rows={row["model"]:row for row in report["models"]}
                self.assertEqual({"x","fallback"},set(rows))
                self.assertEqual((10,1,2),(rows["x"]["total"],rows["x"]["rounds"],rows["x"]["requests"]))
                self.assertEqual((5,1,0),(rows["fallback"]["total"],rows["fallback"]["rounds"],rows["fallback"]["requests"]))
                self.assertEqual(15,report["observed_tokens"])
            finally:
                db.close()

    def test_openai_disjoint_cache_and_reasoning(self):
        e=openai_meter({"input_tokens":12000,"output_tokens":1000,"output_tokens_details":{"reasoning_tokens":700},
                        "input_tokens_details":{"cached_tokens":4000,"cache_write_tokens":7000,
                                                "cache_write_tokens_details":{"ttl_30m_tokens":3000,"ttl_12h_tokens":4000}}})
        b=quotes("openai",TERRA,e,DAY)["USD"]
        self.assertEqual(Decimal(b["min"]),Decimal(".01995"))
        self.assertEqual(b["min"],b["max"])

    def test_request_tiers_and_uncertainty(self):
        for n,bands in [(272000,["standard"]),(272001,["long"])]:
            e=meter(n,input=n,output=0,cached=0,written=0)
            self.assertEqual(quotes("openai",TERRA,e,DAY)["USD"]["bands"],bands)
        self.assertEqual(quotes("openai",TERRA,e,DAY,single=False)["USD"]["bands"],["standard","long"])
        self.assertEqual(quotes(None,TERRA,e,DAY),{})
        self.assertEqual(quotes("openai",TERRA,e,DAY,tier="priority"),{})
        self.assertEqual(quotes("openai",TERRA,e,"2025-01-01T00:00:00Z"),{})
        b=quotes("openai",TERRA,meter(20000),DAY)["USD"]
        self.assertEqual((Decimal(b["min"]),Decimal(b["max"])),(Decimal(".001"),Decimal(".1")))

    def test_deepseek_clock_crossing_and_currencies(self):
        e=meter(1000000,input=1000000,output=0,cached=0,written=0)
        at="2026-11-16T10:00:00+08:00"
        b=quotes("deepseek","deepseek-v4-flash",e,at,since=DAY)
        self.assertEqual((b["CNY"]["min"],b["CNY"]["max"]),("1","2"))
        self.assertEqual(Decimal(b["USD"]["max"]),Decimal(".30"))
        self.assertEqual(quotes("deepseek","deepseek-flash",e,at)["CNY"]["min"],"2")
        with patch("cordate.pricing.catalog_at",return_value=catalog_at(DAY)):
            self.assertEqual(quotes("deepseek","deepseek-flash",e,"2027-01-01T10:00:00+08:00")["CNY"]["bands"],["off_peak","peak"])

    def test_current_deepseek_calendar(self):
        e=meter(1000000,input=1000000,output=0,cached=0,written=0)
        cases = {
            "2027-01-01T10:00:00+08:00": ("off_peak", "1", "0.15"),
            "2027-01-04T08:59:59+08:00": ("off_peak", "1", "0.15"),
            "2027-01-04T09:00:00+08:00": ("peak", "2", "0.3"),
            "2027-01-04T12:00:00+08:00": ("off_peak", "1", "0.15"),
            "2027-01-04T14:00:00+08:00": ("peak", "2", "0.3"),
            "2027-01-04T18:00:00+08:00": ("off_peak", "1", "0.15"),
            "2027-01-31T10:00:00+08:00": ("off_peak", "1", "0.15"),
            "2027-02-08T10:00:00+08:00": ("off_peak", "1", "0.15"),
        }
        with patch("cordate.pricing.catalog_at",return_value=catalog_at(UPDATED)):
            for timestamp, (band, cny, usd) in cases.items():
                with self.subTest(timestamp=timestamp):
                    prices=quotes("deepseek","deepseek-flash",e,timestamp)
                    self.assertEqual(prices["CNY"]["bands"],[band])
                    self.assertEqual(prices["CNY"]["min"],cny)
                    self.assertEqual(prices["USD"]["min"],usd)

    def test_current_catalog_cache_context_and_promotion(self):
        cached=meter(20000,input=12000,output=8000,cached=10000,written=0)
        standard=quotes("openai","gpt-6.2-astra",cached,UPDATED)["USD"]
        self.assertEqual((standard["min"],standard["max"],standard["price_date"]),
                         ("0.34","0.34","2026-11-24"))
        for input_tokens, band, price in ((272000,"standard","2.176"),(272001,"long","4.352016")):
            e=meter(input_tokens,input=input_tokens,output=0,cached=0,written=0)
            quote=quotes("openai","gpt-6.2-astra",e,UPDATED)["USD"]
            self.assertEqual((quote["bands"],quote["min"],quote["max"]),([band],price,price))
        self.assertEqual(quotes("openai","gpt-6.2-astra",cached,DAY),{})
        self.assertEqual(quotes("anthropic","claude-haiku-4-5",cached,UPDATED)["USD"]["min"],"0.043")
        with patch("cordate.pricing.catalog_at",return_value=catalog_at(UPDATED)):
            self.assertTrue(quotes("openai","gpt-5.6-sol",cached,"2026-11-30T23:59:59+08:00"))
            self.assertEqual(quotes("openai","gpt-5.6-sol",cached,"2026-12-01T00:00:00+08:00"),{})

    def test_request_window_includes_intermediate_tariff_versions(self):
        import json
        with tempfile.TemporaryDirectory() as tmp, patch("cordate.pricing.CATALOG",Path(tmp)):
            for date, rate in (("2026-11-16","1"),("2026-11-17","5"),("2026-11-18","2")):
                plan={"USD":{"standard":{"input":rate,"cache_read":"0","output":"1"}}}
                (Path(tmp)/(date+".json")).write_text(json.dumps(
                    {"as_of":date,"models":{"openai/test":plan},"aliases":{}}))
            tokens=meter(1000000,input=1000000,output=0,cached=0,written=0)
            end="2026-11-18T00:00:00+08:00"
            quoted=quotes("openai","test",tokens,end,since=DAY)["USD"]
            self.assertEqual(("1","5"),(quoted["min"],quoted["max"]))
            self.assertEqual(["2026-11-16","2026-11-17","2026-11-18"],quoted["price_dates"])
            self.assertEqual({},quotes("openai","test",tokens,end,since="2026-11-15T23:59:00+08:00"))

    def test_claude_writes_exclude_raw_input(self):
        e=claude_meter({"input_tokens":100,"output_tokens":10,"cache_read_input_tokens":50,"cache_creation_input_tokens":15,
                        "cache_creation":{"ephemeral_5m_input_tokens":10,"ephemeral_1h_input_tokens":5}})
        self.assertEqual(e["total"],175)
        b=quotes("anthropic","claude-opus-5-5",e,DAY)["USD"]
        self.assertEqual(Decimal(b["min"]),Decimal(".0007"))
        self.assertEqual(b["min"],b["max"])

    def test_detail_partial_totals_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=SQLiteStore(Path(tmp)/"state.sqlite3")
            try:
                spec={"execution_id":"round","model":TERRA,"model_admission":{"source":"cli:codex"}}
                db.put_local("executions","round",{"spec":spec,"started_at":DAY,"usage":{"tokens":106},"usage_known":False})
                for _ in range(2):
                    record_request(db,spec,"response",meter(100,input=90,output=10,cached=50,written=0),at=DAY)
                with self.subTest("pending remainder is not a second confirmed request"):
                    result=read_usage_report(db.path)
                    row=result["models"][0]
                    self.assertEqual((row["requests"],row["rounds"],row["total"]),(1,1,106))
                    self.assertEqual(row["volumes"]["ordinary"],40)
                    self.assertTrue(row["partial_requests"])
                    self.assertIn("cached",row["missing"])
                    self.assertEqual(result["pending_executions"],1)
            finally:
                db.close()
