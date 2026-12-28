"""Publish reviewed official reference prices and model capabilities as immutable local snapshots."""

from copy import deepcopy
from datetime import date, datetime, timezone
import json
import re
from urllib.parse import urlsplit

from . import pricing
from .config.sources import atomic_write
from .errors import ResearchError
from .executor_catalog import documented_models
from .util import digest, lock_exclusive

DOMAINS = {
    "google": {"ai.google.dev", "cloud.google.com"},
    "xai": {"docs.x.ai"},
    "alibaba": {"alibabacloud.com", "help.aliyun.com"},
    "openai": {"developers.openai.com", "openai.com", "platform.openai.com", "learn.chatgpt.com"},
    "anthropic": {"platform.claude.com", "docs.anthropic.com", "anthropic.com", "claude.com"},
    "deepseek": {"api-docs.deepseek.com"},
}
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\[\]-]{0,199}")
RATE = re.compile(r"(?:0|[1-9][0-9]{0,11})?(?:\.[0-9]{1,14})?|0")
CHARGES = {"input", "cache_read", "output", *pricing.TTL_KEYS}


def _invalid(message):
    raise ResearchError("invalid_catalog_review", message)


def _source(provider, url):
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or (parts.hostname or "").removeprefix("www.") not in DOMAINS[provider]
        or parts.port not in (443, None)
        or parts.username
        or parts.password
    ):
        _invalid("来源必须是对应供应商的官方 HTTPS 文档")
    return url


def effort_reference(catalog):
    _, base = documented_models()
    result = {"openai/" + model: info for model, info in base.items()}
    for model, info in catalog.get("effort_updates", {}).items():
        if info is None:
            result.pop(model, None)
        else:
            result[model] = info
    return result


def latest_review(catalog):
    snapshot = catalog.get("review")
    path = max(
        (pricing.local_catalog_directory() / "reviews").glob("????????T????????????Z.json"), default=None
    )
    if path is None:
        return snapshot
    report = pricing._load(path, path.stat().st_mtime_ns)
    return report if snapshot is None or report["applied_at"] > snapshot["applied_at"] else snapshot


def _revision(catalog, review):
    return digest([catalog, review["request"] if review else None])


def review_catalog():
    catalog = pricing.catalog_at()
    review = latest_review(catalog)
    return {
        "revision": _revision(catalog, review),
        "as_of": catalog["as_of"],
        "basis": catalog["basis"],
        "sources": catalog["sources"],
        "models": catalog["models"],
        "aliases": catalog["aliases"],
        "effort_reference": effort_reference(catalog),
        "last_review": review,
        "workflow": "核对官方定价、精确型号与档位。用 publish 一次提交本次核验结果，待核实项保留原价。",
    }


def _plan(plan, provider, source):
    if not isinstance(plan, dict) or set(plan) - {
        "USD",
        "CNY",
        "timing",
        "long_above",
        "recheck_on",
        "model_source",
    }:
        _invalid("费率结构不支持，请标记待核实")
    if not {"USD", "CNY"}.intersection(plan):
        _invalid("请提供官方币种和每百万 token 单价")
    if "timing" in plan and (plan["timing"] != "cn_peak" or "long_above" in plan):
        _invalid("分时规则无效")
    if "long_above" in plan and (type(plan["long_above"]) is not int or plan["long_above"] <= 0):
        _invalid("长上下文阈值无效")
    if "recheck_on" in plan:
        date.fromisoformat(plan["recheck_on"])
    if "model_source" in plan:
        _source(provider, plan["model_source"])
    expected = (
        {"peak", "off_peak"}
        if "timing" in plan
        else {"standard", "long"}
        if "long_above" in plan
        else {"standard"}
    )
    for cur in {"USD", "CNY"}.intersection(plan):
        bands = plan[cur]
        if not isinstance(bands, dict) or set(bands) != expected:
            _invalid("各币种必须提供适用的完整档位")
        for rates in bands.values():
            if (
                not isinstance(rates, dict)
                or not {"input", "output", "cache_read"} <= rates.keys() <= CHARGES
            ):
                _invalid("普通输入、输出、缓存命中和写入单价字段无效")
            if any(not isinstance(v, str) or not v or not RATE.fullmatch(v) for v in rates.values()):
                _invalid("单价须为非负十进制字符串")
    return {**plan, "source": source}


def publish_catalog(revision, entries):
    if not isinstance(entries, list) or not entries or not all(isinstance(i, dict) for i in entries):
        _invalid("请提交已核对或待核实的条目")
    folder = pricing.local_catalog_directory()
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (folder / ".publish.lock").open("a+b") as lock:
        lock_exclusive(lock.fileno(), blocking=True)
        current = pricing.catalog_at()
        request = digest([revision, entries])
        prior = latest_review(current)
        if prior and prior["request"] == request:
            return prior
        if _revision(current, prior) != revision:
            raise ResearchError("version_conflict", "价目已更新，请重新读取后合并核验结果")
        new = deepcopy(current)
        updates = new.setdefault("effort_updates", {})
        changes = []
        seen = set()
        now = datetime.now(timezone.utc)
        for entry in entries:
            key = entry.get("model")
            if not isinstance(key, str):
                _invalid("请填写完整型号")
            provider, sep, model = key.partition("/")
            if provider not in DOMAINS or not sep or not MODEL.fullmatch(model) or key in seen:
                _invalid("提交条目需要唯一的供应商/完整型号")
            seen.add(key)
            status = entry.get("status")
            if set(entry) - {
                "model",
                "status",
                "sources",
                "evidence",
                "evidence_en",
                "plan",
                "effort",
                "aliases",
                "effective_on",
            }:
                _invalid("核验条目含未知字段")
            if (
                status not in {"changed", "unchanged", "retired", "pending"}
                or not isinstance(entry.get("evidence"), str)
                or not entry["evidence"].strip()
            ):
                _invalid("请填写核验结论和依据")
            if "evidence_en" in entry and (not isinstance(entry["evidence_en"], str) or not entry["evidence_en"].strip()):
                _invalid("请填写有效的英文核验依据")
            sources = entry.get("sources", [])
            if not isinstance(sources, list) or not all(isinstance(u, str) for u in sources):
                _invalid("来源应为官方链接列表")
            urls = [_source(provider, u) for u in sources]
            if status != "pending" and not urls:
                _invalid("已核实条目需要官方出处")
            if (
                entry.get("effective_on")
                and date.fromisoformat(entry["effective_on"]) > now.astimezone(pricing.SHANGHAI).date()
                and status != "pending"
            ):
                _invalid("尚未生效的变更请标记为待复核")
            old = new["models"].get(key)
            before_effort = effort_reference(new).get(key)
            before_alias = sorted(a for a, k in new["aliases"].items() if k == key)
            if status != "changed" and any(k in entry for k in ("plan", "effort", "aliases")):
                _invalid("仅变更项可以修改价格、档位或别名")
            if status in {"unchanged", "retired"} and not old:
                _invalid("待核对的型号尚未收录")
            if status == "changed":
                if "plan" in entry:
                    ref = "review/" + key
                    new["models"][key] = _plan(entry["plan"], provider, ref)
                    new["sources"][ref] = urls[0]
                if key not in new["models"] or not any(k in entry for k in ("plan", "effort", "aliases")):
                    _invalid("新增型号需要完整费率；变更须提供具体内容")
                if "effort" in entry:
                    effort = entry["effort"]
                    levels = effort["levels"]
                    if (
                        not isinstance(levels, list)
                        or not all(isinstance(v, str) and re.fullmatch("[a-z0-9_-]{1,64}", v) for v in levels)
                        or len(set(levels)) != len(levels)
                        or effort.get("default") is not None
                        and effort["default"] not in levels
                    ):
                        _invalid("思考程度或默认档位无效")
                    updates[key] = {
                        "id": model,
                        "levels": levels,
                        "default": effort.get("default"),
                        "reference": _source(provider, effort["reference"]),
                    }
                if "aliases" in entry:
                    new["aliases"] = {a: k for a, k in new["aliases"].items() if k != key}
                    for a in entry["aliases"]:
                        alias = provider + "/" + a
                        if not MODEL.fullmatch(a) or alias in new["models"] or alias in new["aliases"]:
                            _invalid("别名重复或与型号冲突")
                        new["aliases"][alias] = key
            if status == "retired":
                del new["models"][key]
                updates[key] = None
                new["aliases"] = {a: k for a, k in new["aliases"].items() if k != key}
            changes.append(
                {
                    "model": key,
                    "status": status,
                    "sources": urls,
                    "evidence": entry["evidence"],
                    **({"evidence_en": entry["evidence_en"]} if "evidence_en" in entry else {}),
                    "official_effective_on": entry.get("effective_on"),
                    "before": old,
                    "after": new["models"].get(key),
                    "effort_before": before_effort,
                    "effort_after": effort_reference(new).get(key),
                    "aliases_before": before_alias,
                    "aliases_after": sorted(a for a, k in new["aliases"].items() if k == key),
                }
            )
        if set(new["aliases"]) & set(new["models"]):
            _invalid("正式型号与别名冲突")
        report = {"request": request, "applied_at": now.isoformat(), "changes": changes}
        if any(entry["status"] in {"changed", "retired"} for entry in entries):
            new.update(
                as_of=now.astimezone(pricing.SHANGHAI).date().isoformat(),
                effective_at=now.isoformat(),
                review=report,
            )
            document = new
        else:
            folder = folder / "reviews"
            folder.mkdir(mode=0o700, exist_ok=True)
            document = report
        atomic_write(
            folder / (now.strftime("%Y%m%dT%H%M%S%fZ") + ".json"),
            json.dumps(document, ensure_ascii=False, indent=2).encode(),
            replace=False,
        )
        return report
