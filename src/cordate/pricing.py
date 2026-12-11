"""Official text API reference prices. All money is Decimal in the published currency."""
from __future__ import annotations

import json
from copy import deepcopy
from itertools import groupby
from operator import itemgetter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from .util import digest, utc_now

CATALOG = Path(__file__).with_name("prices")
MILLION = Decimal(1_000_000)
TTL_KEYS = ("write_5m", "write_1h", "write_30m", "write_12h")
VOLUMES = ("input", "ordinary", "cached", "written", "output")
SHANGHAI = ZoneInfo("Asia/Shanghai")


def amount(value):
    s = format(value, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


@lru_cache(maxsize=64)
def _load(path, stamp):
    return json.loads(path.read_text(encoding="utf-8"))


def instant(value):
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return when if when.tzinfo is not None else None
    except (AttributeError, ValueError):
        return None


def local_catalog_directory():
    from .config.sources import profile_library
    return profile_library().parent/"prices"


def _versions():
    versions = [(datetime.fromisoformat(p.stem).replace(tzinfo=SHANGHAI),p)
                for p in CATALOG.glob("????-??-??.json")]
    for path in local_catalog_directory().glob("????????T????????????Z.json"):
        try:
            versions.append((datetime.strptime(path.stem,"%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc),path))
        except ValueError:
            continue
    return sorted(versions)


def catalog_at(when=None):
    when = instant(utc_now() if when is None else when)
    if when is not None:
        for boundary,path in reversed(_versions()):
            if boundary <= when:
                return _load(path,path.stat().st_mtime_ns)
    return None


def provider_for(source):
    if source in {"pi-official:openai", "pi-official:anthropic", "pi-official:deepseek"}:
        return source.split(":", 1)[1]
    if source in {"cli:codex", "responses:https://api.openai.com/v1"}:
        return "openai"
    if source == "cli:claude":
        return "anthropic"
    if source in {"harness:deepseek-official@https://api.deepseek.com",
                  "harness:deepseek-official@https://api.deepseek.com/v1"}:
        return "deepseek"
    return None


def count(value):
    return value if type(value) is int and value >= 0 else None


def meter(total, *, input=None, output=None, cached=None, written=None, writes=None):
    """Preserve unknowns; never let an invalid split become an apparently exact bill."""
    total = count(total)
    if total is None:
        return None
    result = {"total": total}
    i, o = count(input), count(output)
    if i is None or o is None or i + o != total:
        return result
    result.update(input=i, output=o)
    c, w = count(cached), count(written)
    parts = {k: count(v) for k,v in (writes or {}).items() if k in TTL_KEYS}
    if None in parts.values() or (c or 0) + (w or 0) > i or sum(parts.values()) > (i if w is None else w):
        return result
    if (c or 0) + max(w or 0,sum(parts.values())) > i:
        return result
    if c is not None:
        result["cached"] = c
    if w is not None:
        result["written"] = w
    if parts:
        result["writes"] = parts
    return result


def openai_meter(usage, *, codex=False):
    if not isinstance(usage, dict):
        return None
    if codex:
        i,o = usage.get("inputTokens"),usage.get("outputTokens")
        # The Codex TokenUsageBreakdown schema gives omitted cacheWriteInputTokens a default of zero.
        return meter(usage.get("totalTokens"), input=i, output=o, cached=usage.get("cachedInputTokens"),
                     written=usage.get("cacheWriteInputTokens", 0))
    i,o = count(usage.get("input_tokens")), count(usage.get("output_tokens"))
    if i is None or o is None:
        return None
    detail = usage.get("input_tokens_details") or {}
    ttl = detail.get("cache_write_tokens_details") or {}
    return meter(usage.get("total_tokens",i+o), input=i, output=o,
                 cached=detail.get("cached_tokens",usage.get("cached_input_tokens")),
                 written=detail.get("cache_write_tokens"), writes={
                     k:ttl[s] for k,s in (("write_30m","ttl_30m_tokens"),("write_12h","ttl_12h_tokens")) if s in ttl})


def claude_meter(usage):
    if not isinstance(usage, dict):
        return None
    # Messages API base input excludes both cache reads and cache creation.
    i,o= count(usage.get("input_tokens")),count(usage.get("output_tokens"))
    c,w= count(usage.get("cache_read_input_tokens")),count(usage.get("cache_creation_input_tokens"))
    if None in (i,o,c,w):
        return None
    ttl = usage.get("cache_creation") or {}
    return meter(i+c+w+o,input=i+c+w,output=o,cached=c,written=w,writes={
        key:ttl[field] for key,field in (("write_5m","ephemeral_5m_input_tokens"),("write_1h","ephemeral_1h_input_tokens"))
        if field in ttl})


def _peak_options(when, catalog):
    local = when.astimezone(SHANGHAI)
    if local.weekday() >= 5 or not (9 <= local.hour < 12 or 14 <= local.hour < 18):
        return ["off_peak"]
    holidays = catalog["cn_holidays"].get(str(local.year))
    if holidays is None:
        return ["off_peak","peak"]
    return ["off_peak" if local.date().isoformat() in holidays else "peak"]


def _rate_options(plan, currency, evidence, when, single, catalog, since=None):
    if plan.get("timing") == "cn_peak":
        # An aggregate can span both windows.
        if not single:
            return ["off_peak","peak"]
        if since is None:
            return _peak_options(when,catalog)
        start = instant(since)
        if not start or start > when or when-start >= timedelta(days=2):
            return ["off_peak","peak"]
        bands = set(_peak_options(start,catalog) + _peak_options(when,catalog))
        hour = start.astimezone(SHANGHAI).replace(minute=0,second=0,microsecond=0)+timedelta(hours=1)
        while hour < when and len(bands)==1:
            bands.update(_peak_options(hour,catalog))
            hour += timedelta(hours=1)
        return sorted(bands)
    threshold = plan.get("long_above")
    if threshold is None or evidence.get("input",evidence["total"]) <= threshold:
        return ["standard"]
    return ["long"] if single and "input" in evidence else ["standard","long"]


def _price(e, rates):
    rates = {k:Decimal(v) for k,v in rates.items()}
    if "input" not in e:
        return e["total"]*min(rates.values()), e["total"]*max(rates.values())
    fixed = e["output"]*rates["output"] + e.get("cached",0)*rates["cache_read"]
    write_rates = {k:v for k,v in rates.items() if k.startswith("write_")}
    parts = e.get("writes", {})
    known_write = sum(parts.values())
    fixed += sum(n*write_rates.get(k,rates["input"]) for k,n in parts.items())
    unidentified_write = e.get("written",known_write) - known_write
    possible_writes = list(write_rates.values()) or [rates["input"]]
    remaining = e["input"] - e.get("cached",0) - e.get("written",known_write)
    possible = [rates["input"]]
    if "cached" not in e:
        possible.append(rates["cache_read"])
    if "written" not in e:
        possible.extend(possible_writes)
    return (fixed + remaining*min(possible) + unidentified_write*min(possible_writes),
            fixed + remaining*max(possible) + unidentified_write*max(possible_writes))


def _catalog_quote(catalog, key, e, when, single, since):
    key = catalog["aliases"].get(key,key)
    plan = catalog["models"].get(key)
    if plan is None:
        return {}
    recheck_on = plan.get("recheck_on")
    if recheck_on and when.astimezone(SHANGHAI).date().isoformat() >= recheck_on:
        return {}
    result = {}
    for currency in ("USD","CNY"):
        if currency not in plan:
            continue
        bands = _rate_options(plan,currency,e,when,single,catalog,since)
        bounds = [_price(e,plan[currency][band]) for band in bands]
        result[currency] = {"min":amount(min(lo for lo,hi in bounds)/MILLION),
                            "max":amount(max(hi for lo,hi in bounds)/MILLION),
                            "bands":bands, "price_date":catalog["as_of"],
                            **({"price_version":catalog["effective_at"]} if "effective_at" in catalog else {})}
    return result


def quotes(provider, model, e, timestamp, *, single=True, tier="standard", since=None):
    when = instant(timestamp)
    if when is None or tier not in ("standard","default","auto"):
        return {}
    catalog = catalog_at(timestamp)
    if catalog is None:
        return {}
    key = f"{provider}/{model}"
    start = instant(since)
    effective = instant(catalog.get("effective_at")) or datetime.fromisoformat(catalog["as_of"]).replace(tzinfo=SHANGHAI)
    if start is None or start >= effective:
        return _catalog_quote(catalog, key, e, when, single, since)
    current = catalog_at(since)
    if current is None:
        return {}
    segments = []
    for boundary,path in _versions():
        if not start < boundary <= when:
            continue
        segments.append(_catalog_quote(current, key, e, boundary - timedelta(microseconds=1), single, since))
        current = _load(path, path.stat().st_mtime_ns)
        since = boundary.isoformat()
    segments.append(_catalog_quote(current, key, e, when, single, since))
    result = {}
    for currency in segments[-1]:
        if all(currency in segment for segment in segments):
            rows = [segment[currency] for segment in segments]
            result[currency] = {"min":min((r["min"] for r in rows), key=Decimal),
                                "max":max((r["max"] for r in rows), key=Decimal),
                                "bands":sorted({band for r in rows for band in r["bands"]}),
                                "price_date":rows[-1]["price_date"],
                                "price_dates":[r["price_date"] for r in rows],
                                **({"price_versions":[r.get("price_version",r["price_date"]) for r in rows]}
                                   if any("price_version" in r for r in rows) else {})}
    return result


def record_request(store, spec, request_id, e, *, at=None, model=None, single=True, tier="standard", since=None, price_source=None):
    if store is None or not e:
        return
    eid = spec["execution_id"]
    source = (spec.get("model_admission") or {}).get("source","")
    model = model or spec.get("model")
    key = digest([eid,request_id])
    with store.transaction():
        old = store.get_local("model_usage",key) or {}
        timestamp = old.get("at") or at or utc_now()
        row = {"execution":eid,"request":request_id,"model":model,"source":source,"at":timestamp,
               "single":single,"tier":tier,"tokens":e,"since":old.get("since",since),
               "price_source":price_source or source}
        if old and all(old.get(k)==v for k,v in row.items()):
            return
        provider = provider_for(row["price_source"])
        catalog_model = model.removeprefix(provider + "/") if provider and source == "pi:" + provider else model
        row["quotes"] = quotes(provider,catalog_model,e,timestamp,single=single,tier=tier,since=row["since"])
        store.put_local("model_usage",key,row)


def usage_report(db, *, deepseek_currency="CNY"):
    """Aggregate only meter fields from this node. The caller provides a consistent database view."""
    request_rows = db.execute(
        "SELECT json_extract(value,'$.execution') AS execution_id,value FROM local "
        "WHERE namespace='model_usage' ORDER BY execution_id,key")
    request_groups = groupby(request_rows, key=itemgetter(0))
    group = next(request_groups, None)
    models = {}
    pending = observed = executions = 0

    def add(updated, model, source, e, prices, single):
        model = model or "unknown"
        key = (source, model)
        if key not in updated:
            # Keep changes for one execution provisional until its final meter is reconciled.
            if key in models:
                row = deepcopy(models[key])
            else:
                row = dict(model=model, source=source, rounds=0, requests=0, partial_requests=False,
                           total=0, volumes={}, missing=set(), currencies={}, unpriced_tokens=0)
            row["rounds"] += 1
            updated[key] = row
        row = updated[key]
        if single:
            row["requests"] += 1
        else:
            row["partial_requests"] = True
        row["total"] += e["total"]
        for key in VOLUMES:
            n = (e["input"]-e["cached"]-e["written"] if key == "ordinary" and
                 {"input","cached","written"} <= e.keys() else e.get(key))
            if n is None:
                row["missing"].add(key)
            else:
                row["volumes"][key] = row["volumes"].get(key,0)+n
        currency = deepseek_currency if "CNY" in prices else "USD"
        if currency not in prices:
            row["unpriced_tokens"] += e["total"]
            return
        bounds = row["currencies"].setdefault(currency, [Decimal(0),Decimal(0)])
        bounds[0] += Decimal(prices[currency]["min"])
        bounds[1] += Decimal(prices[currency]["max"])

    query = """SELECT key,json_extract(value,'$.spec.model'),json_extract(value,'$.spec.model_admission.source'),
               json_extract(value,'$.started_at'),json_extract(value,'$.usage.tokens'),json_extract(value,'$.usage_known')
               FROM local WHERE namespace='executions' ORDER BY key"""
    for eid,model,source,at,total,known in db.execute(query):
        # Meter rows from a run absent on this node have no execution to account against.
        while group is not None and group[0] < eid:
            group = next(request_groups, None)
        has_evidence = group is not None and group[0] == eid
        if not at and not has_evidence and not total:
            continue
        executions += 1
        pending += int(not known)
        updated = {}
        measured = 0
        if has_evidence:
            for _, encoded in group[1]:
                entry = json.loads(encoded)
                measured += entry["tokens"]["total"]
                if known and type(total) is int and measured > total:
                    # The authoritative total invalidates all splits from this execution.
                    updated.clear()
                    measured = 0
                    has_evidence = False
                    break
                add(updated,entry["model"],entry["source"],entry["tokens"],entry["quotes"],entry["single"])
            group = next(request_groups, None)
        residual = max(0,(total or 0)-measured)
        if residual or not has_evidence:
            e = meter(residual)
            add(updated,model,source,e,quotes(provider_for(source),model,e,at,single=False) if at else {},False)
        observed += measured + residual
        models.update(updated)

    for row in models.values():
        row["missing"] = sorted(row["missing"])
        row["currencies"] = {k:{"min":amount(v[0]),"max":amount(v[1])} for k,v in row["currencies"].items()}
    return {"scope":"local_project_node","executions":executions,"pending_executions":pending,
            "observed_tokens":observed,"models":sorted(models.values(),key=lambda x:-x["total"])}


def read_usage_report(path, currency="CNY"):
    import sqlite3
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        return usage_report(db, deepseek_currency=currency)
