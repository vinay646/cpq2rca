"""Pricing: CPQ discount schedules, price rules and block prices -> Revenue Cloud pricing.

What is created in the target org (and rolled back):
  CPQ discount schedule + tiers   -> Price Adjustment Tier records on a Volume price adjustment schedule
                                     (Range -> the org's Range schedule, read by the Volume Discount element of
                                     the pricing procedure; Slab -> a Slab schedule, read by a Tier Discount
                                     element), then the two tier decision tables are refreshed.

What is designed but not created (the pricing procedure itself is not edited: Salesforce's guidance is to
clone the active procedure, change the clone, simulate, then promote it, which is a person's call):
  CPQ price rule                  -> the pricing element to add, its inputs, outputs and position
  CPQ lookup price rule           -> a decision table (columns and rows written as CSV) + the element reading it
  CPQ block price                 -> listed for manual rebuild (no block-price element in Revenue Cloud)

Sources: Salesforce Labs revenue-cloud-foundations, skills pricing-setup/price-adjustment-schedules.md,
pricing-procedures/elements/*.md, decision-tables/lifecycle-and-refresh.md (Release 264, API v68.0).

Bounds: a CPQ tier's upper bound is exclusive, a Revenue Cloud tier's is inclusive, so whole-number upper
bounds become upper - 1 (CPQ 1-100, 100-500, 500- -> Revenue Cloud 1-99, 100-499, 500-). A schedule with any
decimal bound (usage or storage quantities) cannot be converted exactly and is listed for manual rebuild.
"""

from __future__ import annotations

import csv
import json
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from .connectors.base import ObjectNotFound

MARK = "cpq2rca:"
EFFECTIVE_FROM = "2000-01-01T00:00:00.000Z"  # tiers apply to every pricing date (quotes repriced after cut-over)
TABLES = {"Range": "Price_Adjustment_Tier_Decision_Table", "Slab": "Tiered_Adjustment_Tier_Decision_Table"}
ELEMENT = {"Range": "Volume Discount", "Slab": "Tier Discount"}
LINE_PRICE_FIELDS = {"SBQQ__SpecialPrice__c", "SBQQ__ListPrice__c", "SBQQ__CustomerPrice__c", "SBQQ__NetPrice__c",
                     "SBQQ__RegularPrice__c", "SBQQ__PartnerPrice__c", "SBQQ__OriginalPrice__c"}
LINE_DISCOUNT_FIELDS = {"SBQQ__AdditionalDiscount__c": "AdjustmentPercentage", "SBQQ__Discount__c":
                        "AdjustmentPercentage", "SBQQ__AdditionalDiscountAmount__c": "AdjustmentAmount",
                        "SBQQ__PartnerDiscount__c": "AdjustmentPercentage",
                        "SBQQ__DistributorDiscount__c": "AdjustmentPercentage"}
EVENT_ORDER = {"Before Calculate": 0, "On Calculate": 1, "After Calculate": 2, "On Initialization": -1}
# CPQ quote-line fields with a standard sales transaction context tag (others need a custom tag)
# Some CPQ orgs store field labels in price conditions / actions ("Product Code", "Discount (%)")
FIELD_ALIASES = {"product code": "SBQQ__ProductCode__c", "discount (%)": "SBQQ__Discount__c",
                 "discount": "SBQQ__Discount__c", "additional disc.": "SBQQ__AdditionalDiscount__c",
                 "additional discount": "SBQQ__AdditionalDiscount__c", "additional discount (%)":
                 "SBQQ__AdditionalDiscount__c", "additional disc. (amt)": "SBQQ__AdditionalDiscountAmount__c",
                 "discount (amt)": "SBQQ__AdditionalDiscountAmount__c", "quantity": "SBQQ__Quantity__c",
                 "list unit price": "SBQQ__ListPrice__c", "list price": "SBQQ__ListPrice__c",
                 "special price": "SBQQ__SpecialPrice__c", "product family": "SBQQ__ProductFamily__c",
                 "net unit price": "SBQQ__NetPrice__c", "product": "SBQQ__Product__c"}


def _field(f):
    return FIELD_ALIASES.get((f or "").strip().lower(), f)


# CPQ field -> Revenue Cloud pricing tag (RLM_SalesTransactionContext tag names, as procedures use them)
LINE_TAGS = {"SBQQ__ProductCode__c": "ItemProductCode", "SBQQ__Quantity__c": "LineItemQuantity",
             "SBQQ__ListPrice__c": "ListPrice", "SBQQ__Discount__c": "ItemDiscountPercentage",
             "SBQQ__AdditionalDiscount__c": "ItemDiscountPercentage",
             "SBQQ__AdditionalDiscountAmount__c": "ItemDiscountAmount", "SBQQ__NetPrice__c": "NetUnitPrice",
             "SBQQ__Product__c": "Product",
             # CPQ copies the quote's term to each line; Revenue Cloud prices on the line's term
             "SBQQ__SubscriptionTerm__c": "ItemSubscriptionTerm"}
HEADER_TAGS = {}  # quote fields: none map one-to-one by default; add them in pricing/tag_map.json
CRITERIA_OPS = {"equals": "Equals", "not equals": "NotEquals", "greater than": "GreaterThan", "less than": "LessThan"}
FORMULA_FUNCS = {"IF", "AND", "OR", "NOT", "MAX", "MIN", "ROUND", "ABS", "ISBLANK", "ISNULL", "CEILING", "FLOOR",
                 "TRUE", "FALSE", "NULL", "BLANKVALUE", "TEXT", "VALUE"}

TAGS = {"SBQQ__ProductCode__c": "ProductCode", "SBQQ__ProductFamily__c": "ProductFamily (via Product)",
        "SBQQ__Quantity__c": "Quantity", "SBQQ__ListPrice__c": "ListPrice", "SBQQ__NetPrice__c": "NetUnitPrice",
        "SBQQ__SubscriptionTerm__c": "SubscriptionTerm", "SBQQ__StartDate__c": "StartDate",
        "SBQQ__EndDate__c": "EndDate", "SBQQ__Product__c": "Product"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _q(conn, obj, fields, where=""):
    try:
        have = conn.describe_fields(obj)
    except ObjectNotFound:
        return None
    return conn.query_all(obj, [f for f in fields if f == "Id" or not have or f in have], where)


def _errors(r) -> str:
    return "; ".join(f"{e.get('statusCode', '')}: {e.get('message', '')}" for e in r.get("errors") or [])


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f == int(f) else f


# ------------------------------------------------------------------ discount schedules
def plan_schedules(ds) -> dict:
    """CPQ discount schedules -> tier rows per product. Products are CPQ ids (resolved at apply time)."""
    tiers = defaultdict(list)
    for t in ds.get("SBQQ__DiscountTier__c"):
        tiers[t.get("SBQQ__Schedule__c")].append(t)
    users = defaultdict(set)
    for p in ds.get("Product2"):
        if p.get("SBQQ__DiscountSchedule__c"):
            users[p["SBQQ__DiscountSchedule__c"]].add(p["Id"])
    out, skipped = [], []
    for s in ds.get("SBQQ__DiscountSchedule__c"):
        src = f"Discount schedule {s.get('Name')}"
        if s.get("SBQQ__Product__c"):
            users[s["Id"]].add(s["SBQQ__Product__c"])
        if not users[s["Id"]]:
            skipped.append({"source": src, "reason": "not used by any product"})
            continue
        method = "Slab" if (s.get("SBQQ__Type__c") or "").lower() == "slab" else "Range"
        unit = (s.get("SBQQ__DiscountUnit__c") or "Percent").lower()
        notes, rows = [], []
        if s.get("SBQQ__CrossProducts__c") or s.get("SBQQ__CrossOrders__c"):
            notes.append("CPQ adds quantities across products / orders: turn on Use Cumulative Pricing on the "
                         f"{ELEMENT[method]} element")
        if (s.get("SBQQ__AggregationScope__c") or "").lower() == "group":
            notes.append("CPQ aggregates by quote line group: Revenue Cloud tiers read the line quantity")
        ts = sorted(tiers[s["Id"]], key=lambda t: (_num(t.get("SBQQ__LowerBound__c")) or 0))
        if not ts:
            skipped.append({"source": src, "reason": "has no tiers"})
            continue
        bounds = [_num(t.get(f)) for t in ts for f in ("SBQQ__LowerBound__c", "SBQQ__UpperBound__c")]
        if any(isinstance(b, float) for b in bounds):
            # Revenue Cloud bounds are inclusive, CPQ's upper bounds exclusive: whole numbers convert exactly
            # (upper - 1), decimal quantities (usage, storage) do not: adjacent tiers would overlap at the
            # shared bound. Not guessed: the schedule is left for a person to rebuild.
            skipped.append({"source": src, "reason": "decimal tier bounds (e.g. "
                            + next(str(b) for b in bounds if isinstance(b, float)) + "): CPQ upper bounds are "
                            "exclusive and Revenue Cloud's inclusive, so the tiers cannot be converted exactly. "
                            "Rebuild this schedule by hand"})
            continue
        for t in ts:
            lo, hi = _num(t.get("SBQQ__LowerBound__c")), _num(t.get("SBQQ__UpperBound__c"))
            if t.get("SBQQ__Price__c") is not None:
                ttype, val = "OverrideAmount", _num(t["SBQQ__Price__c"])
            elif unit == "amount":
                ttype, val = "AdjustmentAmount", _num(t.get("SBQQ__DiscountAmount__c"))
            else:
                ttype, val = "AdjustmentPercentage", _num(t.get("SBQQ__Discount__c"))
            if val is None:
                notes.append(f"{t.get('Name')}: no discount value, skipped")
                continue
            lo = max(1, lo or 0)  # whole-number quantities: CPQ's 0 lower bound starts at 1
            if hi is not None:
                hi -= 1
            rows.append({"name": t.get("Name"), "LowerBound": lo, "UpperBound": hi, "TierType": ttype,
                         "TierValue": val})
        out.append({"id": s["Id"], "name": s.get("Name"), "source": src, "method": method,
                    "products": sorted(users[s["Id"]]), "tiers": rows, "notes": notes})
    return {"schedules": out, "skipped": skipped}


# ------------------------------------------------------------------ price rules -> procedure design
def _cond_text(c, svars) -> tuple[str, str]:
    """(text, kind) kind: line / header / aggregate / formula"""
    op = c.get("SBQQ__Operator__c") or "equals"
    val = c.get("SBQQ__Value__c")
    if c.get("SBQQ__FilterType__c") == "Variable":
        val = f"summary variable {(svars.get(c.get('SBQQ__FilterVariable__c')) or {}).get('Name', '?')}"
    elif c.get("SBQQ__FilterType__c") == "Formula":
        val = f"formula {c.get('SBQQ__FilterFormula__c')}"
    obj = c.get("SBQQ__Object__c") or ""
    if c.get("SBQQ__TestedVariable__c"):
        sv = svars.get(c["SBQQ__TestedVariable__c"]) or {}
        return (f"{sv.get('SBQQ__AggregateFunction__c', 'Sum')} of {sv.get('SBQQ__AggregateField__c', '?')} "
                f"(summary variable {sv.get('Name', '?')}) {op} {val}"), "aggregate"
    if c.get("SBQQ__TestedFormula__c"):
        return f"formula {c['SBQQ__TestedFormula__c']} {op} {val}", "formula"
    f = _field(c.get("SBQQ__Field__c")) or "?"
    if obj == "Quote":
        return f"quote {f} {op} {val}", "header"
    tag = TAGS.get(f)
    return f"line {tag or f} {op} {val}", "line"


def translate_price_rules(ds) -> list[dict]:
    conds, acts = defaultdict(list), defaultdict(list)
    for c in ds.get("SBQQ__PriceCondition__c"):
        conds[c.get("SBQQ__Rule__c")].append(c)
    for a in ds.get("SBQQ__PriceAction__c"):
        acts[a.get("SBQQ__Rule__c")].append(a)
    lqs = defaultdict(list)
    for q in ds.get("SBQQ__LookupQuery__c"):
        if q.get("SBQQ__PriceRule2__c"):
            lqs[q["SBQQ__PriceRule2__c"]].append(q)
    svars = {v["Id"]: v for v in ds.get("SBQQ__SummaryVariable__c")}
    rules = sorted(ds.get("SBQQ__PriceRule__c"), key=lambda r: (
        EVENT_ORDER.get(r.get("SBQQ__EvaluationEvent__c"), 1), _num(r.get("SBQQ__EvaluationOrder__c")) or 0))
    out = []
    for r in rules:
        it = {"id": r["Id"], "rule": r.get("Name"), "event": r.get("SBQQ__EvaluationEvent__c") or
              r.get("SBQQ__ConfiguratorEvaluationEvent__c") or "", "order": r.get("SBQQ__EvaluationOrder__c"),
              "status": "", "element": "", "when": [], "design": [], "notes": [], "table": None,
              "logic": r.get("SBQQ__ConditionsMet__c") or "All", "advanced": r.get("SBQQ__AdvancedCondition__c"),
              "conds": [], "actions": []}
        if not r.get("SBQQ__Active__c"):
            it.update(status="Not migrated", element="-", notes=["Inactive in CPQ"])
            out.append(it)
            continue
        cs = sorted(conds[r["Id"]], key=lambda c: _num(c.get("SBQQ__Index__c")) or 0)
        kinds = set()
        for c in cs:
            t, k = _cond_text(c, svars)
            it["when"].append(t)
            kinds.add(k)
            it["conds"].append({"kind": k, "object": c.get("SBQQ__Object__c"), "field": _field(c.get("SBQQ__Field__c")),
                                "op": (c.get("SBQQ__Operator__c") or "equals").lower(),
                                "filter": c.get("SBQQ__FilterType__c") or "Value", "value": c.get("SBQQ__Value__c")})
        if r.get("SBQQ__ConditionsMet__c") == "Any" and len(cs) > 1:
            it["notes"].append("Any condition (OR): use one decision-table row per condition")
        elif r.get("SBQQ__ConditionsMet__c") == "Custom":
            it["notes"].append(f"Custom condition logic {r.get('SBQQ__AdvancedCondition__c')}: rebuild in the "
                               "List Group filter")
        if r.get("SBQQ__TargetObject__c") == "Configurator":
            it.update(status="Manual", element="Product configurator (not the pricing procedure)")
            it["notes"].append("Runs in the configurator: rebuild as a constraint-model default or rule (step 4)")
            out.append(it)
            continue
        if "aggregate" in kinds:
            it["design"].append("Aggregate Price element first: SUM the summary variable's field into a context "
                                "tag, then test that tag")
        if "formula" in kinds:
            it["notes"].append("A condition tests a CPQ formula: recreate it as a Formula Based Pricing output tag")
        guided = True
        for a in sorted(acts[r["Id"]], key=lambda a: _num(a.get("SBQQ__Order__c")) or 0):
            f, obj = _field(a.get("SBQQ__Field__c")) or "?", a.get("SBQQ__TargetObject__c") or ""
            val, formula = a.get("SBQQ__Value__c"), a.get("SBQQ__Formula__c")
            it["actions"].append({"object": obj, "field": f, "value": val, "formula": formula,
                                  "lookup": bool(a.get("SBQQ__SourceLookupField__c") or r.get("SBQQ__LookupObject__c")),
                                  "value_field": a.get("SBQQ__ValueField__c")})
            if a.get("SBQQ__SourceLookupField__c") or r.get("SBQQ__LookupObject__c"):
                lo = r.get("SBQQ__LookupObject__c") or "?"
                cols = [(q.get("SBQQ__TestedField__c"), q.get("SBQQ__LookupField__c"), q.get("SBQQ__Operator__c"))
                        for q in lqs[r["Id"]]]
                out_f = a.get("SBQQ__SourceLookupField__c") or "?"
                it["lookup"] = {"object": lo, "cols": cols, "out": out_f, "target": f}
                it["element"] = it["element"] or "Decision Table Lookups (or Price Adjustment Matrix)"
                it["design"].append(f"Decision table over {lo}: inputs " + ", ".join(
                    f"{lf} ({op or 'equals'} the {tf} tag)" for tf, lf, op in cols) + f"; output {out_f} -> "
                    f"context tag for {f}")
                lf_file = ds.run_dir / "extract" / f"lookup__{lo}.json"
                rows = json.loads(lf_file.read_text()) if lf_file.exists() else []
                if rows:
                    keep = [lf for _, lf, _ in cols] + [out_f]
                    it["table"] = {"name": lo, "columns": keep, "rows": [[x.get(k) for k in keep] for x in rows]}
                else:
                    it["notes"].append(f"Lookup object {lo} data not in the extract: export its rows for the table")
                if f not in TAGS and obj == "Quote Line":
                    it["notes"].append(f"{f} has no standard context tag: add a custom tag mapped to the line field")
            elif obj == "Quote":
                it["element"] = it["element"] or "Aggregate Price / Formula Based Pricing (header)"
                it["design"].append(f"Header field {f} = {formula or val}: compute on the transaction header")
                it["notes"].append("Header-level charge: consider a fee product priced by the procedure instead")
                guided = False
            elif f in LINE_DISCOUNT_FIELDS and formula:
                it["element"] = it["element"] or "Formula Based Pricing (sets the line discount)"
                it["design"].append(f"{LINE_TAGS.get(f, f)} = {formula}, before the standard manual-discount step")
            elif f in LINE_DISCOUNT_FIELDS and not formula:
                ttype = LINE_DISCOUNT_FIELDS[f]
                if kinds <= {"line", "header"} and cs:
                    it["element"] = it["element"] or "Price Adjustment Matrix"
                    it["design"].append(f"Decision table with one column per condition field and result "
                                        f"AdjustmentType = {ttype}, AdjustmentValue = {val}")
                    it["table"] = it["table"] or {
                        "name": f"cpq2rca_{r['Id']}",
                        "columns": [(c.get("SBQQ__Field__c") or "?") for c in cs] + ["AdjustmentType",
                                                                                      "AdjustmentValue"],
                        "rows": [[f"{c.get('SBQQ__Operator__c')} {c.get('SBQQ__Value__c')}" for c in cs] +
                                 [ttype, val]]}
                else:
                    it["element"] = it["element"] or "Manual Discount"
                    it["design"].append(f"{ttype} {val} on every line")
            elif f in LINE_PRICE_FIELDS:
                it["element"] = it["element"] or ("Formula Based Pricing" if formula else "Price Adjustment Matrix")
                it["design"].append(f"{f} = {formula}" if formula else
                                    f"OverrideAmount {val} (decision table keyed on the conditions)")
                if formula:
                    it["notes"].append("Check each field in the formula has a context tag; output to NetUnitPrice "
                                       "(or an override tag read by a later element)")
            else:
                it["element"] = it["element"] or "Formula Based Pricing / Assignment"
                it["design"].append(f"{obj} {f} = {formula or val or a.get('SBQQ__ValueField__c')}")
                it["notes"].append(f"{f} needs a custom context tag")
        if not acts[r["Id"]]:
            it["notes"].append("No price actions")
            guided = False
        it["status"] = "Guided" if guided and it["design"] else "Manual"
        it["position"] = {"Before Calculate": "after List Price, before the discount elements",
                          "On Calculate": "with the discount elements",
                          "After Calculate": "after discounts, before Aggregate Price"}.get(r.get(
                              "SBQQ__EvaluationEvent__c"), "with the discount elements")
        out.append(it)
    return out


def translate(ds) -> dict:
    sch = plan_schedules(ds)
    rules = translate_price_rules(ds)
    blocks = [{"product": b.get("SBQQ__Product__c"), "lower": b.get("SBQQ__LowerBound__c"),
               "upper": b.get("SBQQ__UpperBound__c"), "price": b.get("SBQQ__Price__c")}
              for b in ds.get("SBQQ__BlockPrice__c")]
    codes = {p["Id"]: p.get("ProductCode") or p.get("Name") for p in ds.get("Product2")}
    for b in blocks:
        b["product"] = codes.get(b["product"], b["product"])
    return {"schedules": sch["schedules"], "skipped": sch["skipped"], "rules": rules, "blocks": blocks,
            "counts": {"schedules": len(sch["schedules"]),
                       "tiers": sum(len(s["tiers"]) * len(s["products"]) for s in sch["schedules"]),
                       "rules": dict(Counter(r["status"] for r in rules)), "block_prices": len(blocks)},
            "product_codes": codes}


# ------------------------------------------------------------------ apply / rollback
def _schedule(conn, method: str, ledger: dict) -> tuple[str | None, str]:
    """The Volume schedule for this method: an existing one (the shipped Standard one first), else create one."""
    have = _q(conn, "PriceAdjustmentSchedule", ["Id", "Name", "ScheduleType", "AdjustmentMethod", "IsActive",
                                                "Description"]) or []
    vol = [s for s in have if s.get("ScheduleType") == "Volume" and (s.get("AdjustmentMethod") or "Range") == method]
    vol.sort(key=lambda s: ("standard" not in (s.get("Name") or "").lower(), s.get("Name") or ""))
    if vol:
        s = vol[0]
        if s.get("IsActive"):  # tier writes fail on an active schedule; inactive schedules still price
            r = conn.update("PriceAdjustmentSchedule", [{"Id": s["Id"], "IsActive": False}])[0]
            if not r.get("success"):
                return None, f"could not deactivate schedule {s.get('Name')}: {_errors(r)}"
            ledger["deactivated"].append(s["Id"])
        return s["Id"], f"existing schedule {s.get('Name')}"
    r = conn.create("PriceAdjustmentSchedule", [{
        "Name": f"CPQ2RCA {'Tiered' if method == 'Slab' else 'Volume'} discounts", "ScheduleType": "Volume",
        "AdjustmentMethod": method, "IsActive": False, "Description": f"{MARK}schedule:{method}"}])[0]
    if not r.get("success"):
        return None, f"could not create a {method} schedule: {_errors(r)}"
    ledger["created"].append({"object": "PriceAdjustmentSchedule", "id": r["id"], "source": f"{method} schedule"})
    return r["id"], "new schedule (point the pricing element at it)"


def apply(conn, ds, run_dir: Path, target_label: str = "") -> dict:
    tr = translate(ds)
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    if _q(conn, "PriceAdjustmentTier", ["Id"]) is None:
        raise SystemExit("Price adjustment tiers are not available in the target org: is Salesforce Pricing on?")
    ledger = {"action": "apply", "at": _now(), "target": target_label, "created": [], "errors": [],
              "deactivated": [], "schedules": {}, "refreshed": []}
    prods = _q(conn, "Product2", ["Id", "ExternalId", "ProductCode"]) or []
    ours = {p["ExternalId"][len(MARK):]: p["Id"] for p in prods if (p.get("ExternalId") or "").startswith(MARK)}
    psmo = defaultdict(list)
    for o in _q(conn, "ProductSellingModelOption", ["Id", "Product2Id", "ProductSellingModelId"]) or []:
        psmo[o.get("Product2Id")].append(o.get("ProductSellingModelId"))
    existing = {(t.get("Product2Id"), t.get("PriceAdjustmentScheduleId"))
                for t in _q(conn, "PriceAdjustmentTier", ["Id", "Product2Id", "PriceAdjustmentScheduleId"]) or []}
    sched_id = {}
    codes = tr["product_codes"]
    recs, srcs = [], []
    for s in tr["schedules"]:
        for pid in s["products"]:
            src = f"{s['source']} / {codes.get(pid, pid)}"
            rca = ours.get(pid)
            if not rca:
                ledger["errors"].append({"object": "PriceAdjustmentTier", "source": src, "error": (
                    "Product not created by the catalog load (load the catalog first; products that already "
                    "existed in Revenue Cloud get their tiers by hand)")})
                continue
            if s["method"] not in sched_id:
                sid, how = _schedule(conn, s["method"], ledger)
                sched_id[s["method"]] = sid
                ledger["schedules"][s["method"]] = how
                if not sid:
                    ledger["errors"].append({"object": "PriceAdjustmentSchedule", "source": s["source"], "error": how})
            sid = sched_id[s["method"]]
            if not sid:
                continue
            if (rca, sid) in existing:
                ledger["errors"].append({"object": "PriceAdjustmentTier", "source": src,
                                         "error": "Tiers already loaded: roll back to reload"})
                continue
            for psm in psmo.get(rca) or [None]:
                for t in s["tiers"]:
                    rec = {"PriceAdjustmentScheduleId": sid, "Product2Id": rca, "ProductSellingModelId": psm,
                           "LowerBound": t["LowerBound"], "UpperBound": t["UpperBound"], "TierType": t["TierType"],
                           "TierValue": t["TierValue"], "EffectiveFrom": EFFECTIVE_FROM}
                    recs.append({k: v for k, v in rec.items() if v is not None})
                    srcs.append(f"{src} {t['name']}")
    if recs:
        for src, r in zip(srcs, conn.create("PriceAdjustmentTier", recs)):
            if r.get("success"):
                ledger["created"].append({"object": "PriceAdjustmentTier", "id": r["id"], "source": src})
            else:
                ledger["errors"].append({"object": "PriceAdjustmentTier", "source": src, "error": _errors(r)})
    made = {m for m, sid in sched_id.items() if sid}
    if any(c["object"] == "PriceAdjustmentTier" for c in ledger["created"]):
        for m in sorted(made):
            ok, msg = conn.invoke_action("refreshDecisionTable", {"DecisionTableApiName": TABLES[m]})
            (ledger["refreshed"] if ok else ledger["errors"]).append(
                TABLES[m] if ok else {"object": "DecisionTable", "source": TABLES[m], "error": msg})
    if hasattr(conn, "rest"):  # custom CPQ fields the rules read: Revenue Cloud fields + context attributes
        from . import context_load
        cx = context_load.apply(conn, ds, run_dir, target_label)
        ledger["context"] = {k: cx.get(k) for k in ("fields", "created", "reused", "skipped", "notes", "tags")}
        ledger["errors"] += [{"object": "Context", "source": "context apply", "error": e} for e in cx["errors"]]
    if hasattr(conn, "rest"):  # the pricing procedure copy with the price rules
        pr = apply_procedure(conn, ds, run_dir, target_label)
        ledger["procedure"] = {k: pr.get(k) for k in ("base", "inserted_before", "created", "added", "skipped",
                                                      "repairs", "tables")}
        for t in pr.get("tables") or []:
            if t.get("id"):
                ledger["created"].append({"object": "DecisionTable", "id": t["id"], "source": t["api"]})
        ledger["errors"] += pr["errors"]
        if pr.get("created"):
            ledger["created"].append({"object": "PricingProcedure", "id": pr["created"]["id"], "source": COPY_API})
    ledger["created_counts"] = dict(Counter(c["object"] for c in ledger["created"]))
    stem = f"ledger-{ledger['at'].replace(':', '')}"
    n = 1
    while (out / f"{stem}.json").exists():
        stem, n = f"ledger-{ledger['at'].replace(':', '')}-{n}", n + 1
    (out / f"{stem}.json").write_text(json.dumps(ledger, indent=1))
    result = {k: ledger.get(k) for k in ("action", "at", "target", "errors", "schedules", "refreshed", "procedure",
                                         "context")}
    result["created"] = ledger["created_counts"]
    (out / "last_result.json").write_text(json.dumps(result, indent=1))
    return result


def rollback(conn, run_dir: Path, target_label: str = "") -> dict:
    """Delete tiers on products the tool created, and schedules the tool created once empty."""
    deleted, errors = defaultdict(int), []
    if hasattr(conn, "session_for_browser") and not _browser_ok(conn):
        return {"action": "rollback", "at": _now(), "target": target_label, "deleted": {}, "errors": [
            {"object": "RevenueSettings", "error": "Playwright with Chromium is needed to check which procedure "
             "quotes use before deleting the copy; nothing was changed"}]}
    if hasattr(conn, "rest") and _browser_ok(conn):
        # quotes must not be left on a procedure that is about to be deleted
        rs_ = revenue_settings(conn, run_dir, None)
        if rs_["errors"] or not rs_.get("before"):
            # unknown which procedure quotes use: deleting the copy could leave quotes with none
            errors.append({"object": "RevenueSettings", "error": "could not read which procedure quotes use, so the "
                           f"copy was not deleted: {rs_['errors']}"})
            return {"action": "rollback", "at": _now(), "target": target_label, "deleted": dict(deleted),
                    "errors": errors}
        if rs_["before"] == rs_.get("copy"):
            back = revenue_settings(conn, run_dir, "base")
            if back["errors"] or back.get("after") != back.get("base"):
                errors.append({"object": "RevenueSettings", "error": "quotes still use the copy; it was not "
                               f"deleted: {back['errors']}"})
                result = {"action": "rollback", "at": _now(), "target": target_label, "deleted": dict(deleted),
                          "errors": errors}
                return result
            deleted["RevenueSettings (switched back)"] += 1
    tiers = _q(conn, "PriceAdjustmentTier", ["Id", "Product2Id", "PriceAdjustmentScheduleId"])
    if tiers is not None:
        prods = {p["Id"] for p in _q(conn, "Product2", ["Id", "ExternalId"]) or []
                 if (p.get("ExternalId") or "").startswith(MARK)}
        gone = [t for t in tiers if t.get("Product2Id") in prods]
        scheds = {s["Id"]: s for s in _q(conn, "PriceAdjustmentSchedule", ["Id", "IsActive", "Description"]) or []}
        active = sorted({t["PriceAdjustmentScheduleId"] for t in gone
                         if scheds.get(t.get("PriceAdjustmentScheduleId"), {}).get("IsActive")})
        if active:  # tier deletes fail on an active schedule
            conn.update("PriceAdjustmentSchedule", [{"Id": i, "IsActive": False} for i in active])
        mine = [i for i, s in scheds.items() if (s.get("Description") or "").startswith(MARK)]
        left = {t.get("PriceAdjustmentScheduleId") for t in tiers if t not in gone}
        for label, ids in (("PriceAdjustmentTier", [t["Id"] for t in gone]),
                           ("PriceAdjustmentSchedule", [i for i in mine if i not in left])):
            for r in conn.delete(ids) if ids else []:
                if r.get("success"):
                    deleted[label] += 1
                else:
                    errors.append({"object": label, "id": r.get("id"), "error": _errors(r)})
        if deleted.get("PriceAdjustmentTier"):
            for t in TABLES.values():
                ok, msg = conn.invoke_action("refreshDecisionTable", {"DecisionTableApiName": t})
                if not ok:
                    errors.append({"object": "DecisionTable", "id": t, "error": msg})
    if hasattr(conn, "rest"):
        pr = rollback_procedure(conn, run_dir)
        if pr["deleted"]:
            deleted["PricingProcedure"] += pr["deleted"]
        errors += pr["errors"]
        tb = rollback_tables(conn)  # after the procedure that reads them
        if tb["deleted"]:
            deleted["DecisionTable"] += tb["deleted"]
        errors += tb["errors"]
    result = {"action": "rollback", "at": _now(), "target": target_label, "deleted": dict(deleted), "errors": errors}
    if hasattr(conn, "rest"):
        from . import context_load
        result["context_kept"] = context_load.rollback(conn, run_dir)["notes"]
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / "last_result.json").write_text(json.dumps(result, indent=1))
    return result


# ------------------------------------------------------------------ plan files
def write_plan(ds, run_dir: Path, logo=None) -> dict:
    tr = translate(ds)
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / "plan.json").write_text(json.dumps({"at": _now(), **tr}, indent=1, default=str))
    tdir = out / "decision_tables"
    if tdir.exists():
        for f in tdir.glob("*.csv"):
            f.unlink()
    for r in tr["rules"]:
        if r["table"]:
            tdir.mkdir(exist_ok=True)
            with (tdir / f"{r['table']['name']}.csv").open("w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(r["table"]["columns"])
                w.writerows(r["table"]["rows"])
    _workbook(tr, out / "Pricing_Plan.xlsx", logo)
    return tr["counts"]


def _workbook(tr: dict, path: Path, logo=None) -> None:
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Font

    from .report.branding import COMPANY, NAVY, logo_path
    from .report.xlsx_report import _sheet

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    lp = logo_path(logo, warn=True)
    if lp:
        img = XLImage(str(lp))
        img.height, img.width = 47, 200
        ws.add_image(img, "B2")
    ws["B6"] = "CPQ Pricing to Revenue Cloud Pricing"
    ws["B6"].font = Font(size=18, bold=True, color=NAVY)
    ws["B7"] = f"{COMPANY}  |  created {_now()}"
    c = tr["counts"]
    lines = [("Discount schedules (created as price adjustment tiers)", c["schedules"]),
             ("Tier records to create", c["tiers"]),
             *[(f"Price rules: {k.lower()}", v) for k, v in sorted(c["rules"].items())],
             ("Block prices (manual)", c["block_prices"]),
             ("", ""),
             ("The pricing procedure is not edited by the tool:", ""),
             ("clone the active procedure, add the elements on the Price Rules sheet,", ""),
             ("simulate, then activate the clone.", "")]
    for i, (k, v) in enumerate(lines, 9):
        ws.cell(row=i, column=2, value=k)
        ws.cell(row=i, column=3, value=v)
    ws.column_dimensions["B"].width = 60
    codes = tr["product_codes"]
    _sheet(wb, "Discount Schedules", ["CPQ schedule", "Revenue Cloud element", "Products", "Lower", "Upper",
                                      "Tier type", "Value", "Notes"],
           [(s["name"], f"{ELEMENT[s['method']]} ({s['method']} schedule)",
             ", ".join(codes.get(p, p) for p in s["products"]), t["LowerBound"], t["UpperBound"], t["TierType"],
             t["TierValue"], "; ".join(s["notes"])) for s in tr["schedules"] for t in s["tiers"]]
           + [(x["source"], "-", "", "", "", "", "", x["reason"]) for x in tr["skipped"]],
           [26, 30, 24, 8, 8, 20, 8, 50])
    _sheet(wb, "Price Rules", ["CPQ price rule", "CPQ event / order", "Status", "Revenue Cloud element",
                               "Position", "Applies when", "Design", "Notes"],
           [(r["rule"], f"{r['event']} {r['order'] or ''}".strip(), r["status"], r["element"], r.get("position", ""),
             "\n".join(r["when"]), "\n".join(r["design"]), "\n".join(r["notes"])) for r in tr["rules"]],
           [32, 18, 12, 30, 28, 40, 60, 50])
    _sheet(wb, "Block Prices", ["Product", "Lower", "Upper", "Price", "Revenue Cloud"],
           [(b["product"], b["lower"], b["upper"], b["price"], "Rebuild by hand: no block-price element")
            for b in tr["blocks"]], [20, 8, 8, 10, 50])
    wb.save(path)


# ------------------------------------------------------------------ pricing procedure (inspect / copy)
ES_PATH = "connect/business-rules/expression-set"


def procedures(conn) -> list[dict]:
    """Pricing procedures in the org with their active version, most likely default first."""
    sets = _q(conn, "ExpressionSet", ["Id", "ApiName", "Name", "InterfaceSourceType", "UsageType", "Description"]) or []
    vers = _q(conn, "ExpressionSetVersion", ["Id", "ApiName", "ExpressionSetId", "IsActive", "VersionNumber"]) or []
    out = []
    for s in sets:
        if (s.get("InterfaceSourceType") or "") != "PricingProcedure":
            continue
        vs = [v for v in vers if v.get("ExpressionSetId") == s["Id"]]
        act = next((v for v in vs if v.get("IsActive")), None)
        out.append({**s, "active_version": act and act["Id"], "versions": len(vs),
                    "ours": (s.get("Description") or "").startswith(MARK)})
    out.sort(key=lambda s: (s["ours"], not s["active_version"], "default" not in (s.get("ApiName") or "").lower(),
                            s.get("ApiName") or ""))
    return out


PLAN_OBJECTS = ("ProcedurePlanDefinition", "ProcedurePlanDefinitionVersion", "ProcedurePlanSection",
                "ProcedurePlanOption", "ProcedurePlanCriterion")


def procedure_plans(conn, run_dir: Path) -> dict:
    """Read-only: can this org route quotes to a pricing procedure through a procedure plan (records, an API)
    instead of Revenue Settings (a Setup page with no API, driven in a browser)? Reports which plan objects the
    org has, how many records, their fields, and whether a plan already points at a pricing procedure or our copy."""
    res = {"action": "check-plans", "at": _now(), "objects": {}, "errors": [], "uses_pricing_procedure": False,
           "uses_our_copy": False}
    procs = procedures(conn)
    proc_keys = {k for p in procs for k in (p.get("Id"), p.get("ApiName")) if k}
    ours = {k for p in procs if p["ours"] for k in (p.get("Id"), p.get("ApiName")) if k}
    for obj in PLAN_OBJECTS:
        try:
            fields = sorted(conn.describe_fields(obj))
        except ObjectNotFound:
            res["objects"][obj] = {"available": False}
            continue
        except Exception as e:  # noqa: BLE001 - one object must not stop the probe
            res["objects"][obj] = {"available": False}
            res["errors"].append(f"{obj}: {str(e)[:200]}")
            continue
        info = {"available": True, "fields": fields, "records": None}
        try:  # read only plain fields: text, ids, flags (long text and compound fields are left out)
            safe = [f for f in fields if f in ("Id", "DeveloperName", "MasterLabel", "Name", "IsActive", "Status",
                                               "PrimaryObject", "ProcessType", "SectionType", "ResolutionType",
                                               "Sequence", "Priority", "ExpressionSetDefinitionId",
                                               "ExpressionSetApiName", "ExpressionSetId", "ProcedurePlanSectionId",
                                               "ProcedurePlanDefinitionId", "ProcedurePlanDefinitionVersionId",
                                               "ProcedurePlanVersionId", "SubSectionType", "EffectiveFrom",
                                               "EffectiveTo", "ContextDefinition", "DefaultSequence")
                    or f.endswith("Id")]
            recs = conn.query_all(obj, safe or ["Id"])
            info["records"] = len(recs)
            vals = {str(v) for r in recs for v in r.values() if v}
            if vals & proc_keys or any("pricing" in v.lower() for r in recs for k, v in r.items()
                                       if isinstance(v, str) and k in ("SectionType", "SubSectionType")):
                res["uses_pricing_procedure"] = True
            if vals & ours:
                res["uses_our_copy"] = True
        except Exception as e:  # noqa: BLE001
            res["errors"].append(f"{obj} records: {str(e)[:200]}")
        res["objects"][obj] = info
    have = res["objects"].get("ProcedurePlanDefinition", {})
    if not have.get("available"):
        res["verdict"] = ("Procedure plans are not available in this org: Revenue Settings (the browser step) stays "
                          "the way to choose the pricing procedure.")
    elif not have.get("records"):
        res["verdict"] = ("Procedure plans are available but none is set up: a plan could choose the pricing procedure "
                          "through records instead of the Revenue Settings page. Worth a live test before relying on it.")
    else:
        res["verdict"] = (f"{have['records']} procedure plan(s) set up"
                          + (", one already points at a pricing procedure" if res["uses_pricing_procedure"] else "")
                          + (" (our copy)" if res["uses_our_copy"] else "")
                          + ": quotes may follow the plan rather than Revenue Settings. Check which one wins before "
                            "switching procedures.")
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / "procedure_plans.json").write_text(json.dumps(res, indent=1, default=str))
    return res


PLACE_PATH = "connect/rev/sales-transaction/actions/place"
QUOTE_PREFIX = "CPQ2RCA plan route test"


ESSENTIAL_LINE = {"attributes", "QuoteId", "Product2Id", "PricebookEntryId", "Quantity"}


def _place_quote(conn, name: str, pricebook: str, ln: dict, no_access: list | None = None) -> str:
    """One real quote with one line through Place Sales Transaction, priced by whatever the org routes quotes
    to (Revenue Settings or a procedure plan). Returns the quote id once its line has a net price."""
    item = {"attributes": {"type": "QuoteLineItem", "method": "POST"}, "QuoteId": "@{refQuote.id}",
            "Product2Id": ln["Product"], "PricebookEntryId": ln["PricebookEntry"],
            "ProductSellingModelId": ln["ProductSellingModel"], "Quantity": ln.get("Quantity") or 1,
            "StartDate": ln["StartDate"][:10]}
    if ln.get("SellingModelType") != "OneTime":
        item.update(PeriodBoundary="Anniversary", BillingFrequency="Monthly")
        if ln.get("EndDate"):
            item["EndDate"] = ln["EndDate"][:10]
    body = {"pricingPref": "Force", "catalogRatesPref": "Skip",
            "configurationPref": {"configurationMethod": "Skip"},
            "graph": {"graphId": "cpq2rcaPlanTest", "records": [
                {"referenceId": "refQuote", "record": {"attributes": {"type": "Quote", "method": "POST"},
                                                       "Name": name, "Pricebook2Id": pricebook}},
                {"referenceId": "refLine", "record": item}]}}
    for _ in range(8):
        try:
            r = conn.rest("POST", PLACE_PATH, body) or {}
            break
        except RuntimeError as e:
            m = re.search(r'Unrecognized field \\?"(\w+)\\?"', str(e))
            if m and m.group(1) in body:  # an option this API version does not know: drop it, send again
                body.pop(m.group(1))
                continue
            # a line field the API user cannot access: leave it out if Revenue Cloud can derive it (the selling
            # model comes from the price book entry), and report it (data loads need that access too)
            m = re.search(r"do not have the access on field (\w+) : (\w+)", str(e))
            if m and m.group(1) == "QuoteLineItem" and m.group(2) in item and m.group(2) not in ESSENTIAL_LINE:
                item.pop(m.group(2))
                if no_access is not None and f"QuoteLineItem.{m.group(2)}" not in no_access:
                    no_access.append(f"QuoteLineItem.{m.group(2)}")
                continue
            raise
    if r.get("success") is False or r.get("errors"):
        raise RuntimeError(f"place quote: {json.dumps(r.get('errors') or r)[:600]}")
    end = time.time() + 180  # placing is asynchronous: wait for the quote and its priced line
    while time.time() < end:
        qs = [q for q in _q(conn, "Quote", ["Id", "Name"], f"Name = '{name}'") or [] if q.get("Name") == name]
        if qs:
            lines = _q(conn, "QuoteLineItem", ["Id", "QuoteId", "NetUnitPrice"], f"QuoteId = '{qs[0]['Id']}'") or []
            lines = [x for x in lines if x.get("QuoteId") == qs[0]["Id"]]
            if lines and lines[0].get("NetUnitPrice") is not None:
                return qs[0]["Id"]
        time.sleep(PLACE_POLL)
    raise RuntimeError(f"place quote: no priced quote '{name}' after 3 minutes (response {json.dumps(r)[:300]})")


PLACE_POLL = 5


def _quote_net(conn, quote_id: str) -> float | None:
    lines = [x for x in _q(conn, "QuoteLineItem", ["Id", "QuoteId", "NetUnitPrice"], f"QuoteId = '{quote_id}'") or []
             if x.get("QuoteId") == quote_id]
    return _num(lines[0].get("NetUnitPrice")) if lines else None


def plan_route_test(conn, ds, run_dir: Path) -> dict:
    """Which decides the procedure real quotes are priced by: the procedure plan or Revenue Settings?
    CHANGES THE ORG FOR A FEW MINUTES, then puts everything back:
      1. the price test finds a line the copy prices differently from the org's procedure;
      2. quote A is placed as the org is set up now;
      3. the plan option that names the org's procedure is pointed at the copy, quote B is placed;
      4. always: the plan option is restored, the copy's active state restored, both test quotes deleted.
    A and B priced differently: the plan decides. Same price: the plan is ignored (Revenue Settings decides)."""
    res = {"action": "plan route test", "at": _now(), "errors": [], "steps": [], "restored": None,
           "quotes_deleted": None}
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)

    def save():
        (out / "plan_route_test.json").write_text(json.dumps(res, indent=1, default=str))
        return res

    procs = procedures(conn)
    copy = next((p for p in procs if p["ours"]), None)
    base = next((p for p in procs if not p["ours"] and p["active_version"]), None)
    if not copy or not base:
        res["errors"].append("no procedure copy (run pricing apply first) or no active procedure of the org's own")
        return save()
    defs = {d.get("DeveloperName"): d["Id"] for d in _q(conn, "ExpressionSetDefinition", ["Id", "DeveloperName"]) or []}
    opt_fields = conn.describe_fields("ProcedurePlanOption")
    want = [f for f in ("Id", "ExpressionSetApiName", "ExpressionSetDefinitionId", "ExpressionSetLabel",
                        "ProcedurePlanSectionId") if f in opt_fields]
    opts = conn.query_all("ProcedurePlanOption", want)
    keys = {base["ApiName"], base["Id"], defs.get(base["ApiName"])} - {None}
    target = [o for o in opts if {o.get("ExpressionSetApiName"), o.get("ExpressionSetDefinitionId")} & keys]
    if not target:
        res["errors"].append("no procedure plan option names the org's active pricing procedure: nothing to test")
        return save()
    res["plan_options"] = len(target)
    res["steps"].append("price test (the org's procedure and the copy, with sample lines)")
    t = test_procedure(conn, ds, run_dir)
    pick = next((x for x in t.get("lines") or [] if x.get("base_net") is not None and x.get("copy_net") is not None
                 and abs(float(x["base_net"]) - float(x["copy_net"])) > 0.01 and _sample_line(x)), None)
    if not pick:
        res["errors"].append("no sample line is priced differently by the copy and the org's procedure, so the "
                             "two cannot be told apart: " + "; ".join(map(str, t.get("errors") or []))[:300])
        return save()
    ln, book = _sample_line(pick)
    if not book:
        book = next((b["Id"] for b in _q(conn, "Pricebook2", ["Id", "IsStandard"]) or [] if b.get("IsStandard")), None)
    res["expected"] = {"base": pick["base_net"], "copy": pick["copy_net"]}
    was_active = _copy_active(conn, copy["Id"])
    made = []
    before = [{"Id": o["Id"], "ExpressionSetDefinitionId": o.get("ExpressionSetDefinitionId")} for o in target]
    res["plan_before"] = before
    try:
        if not was_active:
            err = _set_enabled(conn, copy["Id"], True)
            if err:
                raise RuntimeError(f"switch the copy on: {err}")
        res["steps"].append("quote A: as the org is set up now")
        res["no_field_access"] = []
        qa = _place_quote(conn, f"{QUOTE_PREFIX} A {res['at']}", book, ln, res["no_field_access"])
        made.append(qa)
        res["quote_a"] = _quote_net(conn, qa)
        # live: ExpressionSetApiName and ExpressionSetLabel are read-only (they follow the definition)
        if not defs.get(copy["ApiName"]):
            raise RuntimeError("the copy's expression set definition was not found")
        upd = [{"Id": o["Id"], "ExpressionSetDefinitionId": defs[copy["ApiName"]]} for o in target]
        r = conn.update("ProcedurePlanOption", upd)
        bad = [x for x in r if not x.get("success", True)]
        if bad:
            res["plan_editable"] = False
            raise RuntimeError(f"point the plan at the copy: {json.dumps(bad[0].get('errors'))[:400]}")
        res["plan_editable"] = True
        res["steps"].append("plan option pointed at the copy; quote B")
        qb = _place_quote(conn, f"{QUOTE_PREFIX} B {res['at']}", book, ln, res["no_field_access"])
        made.append(qb)
        res["quote_b"] = _quote_net(conn, qb)
    except Exception as e:  # noqa: BLE001 - always restore below
        res["errors"].append(str(e)[:800])
    finally:
        if res.get("plan_editable"):
            r = conn.update("ProcedurePlanOption", before)
            res["restored"] = all(x.get("success", True) for x in r)
            if not res["restored"]:
                res["errors"].append("RESTORE FAILED: set the plan option back by hand to " + json.dumps(before))
        if not was_active:
            err = _set_enabled(conn, copy["Id"], False)
            if err:
                res["errors"].append(f"switch the copy off again: {err}")
        left = [q["Id"] for q in _q(conn, "Quote", ["Id", "Name"]) or []
                if (q.get("Name") or "").startswith(f"{QUOTE_PREFIX} ") and res["at"] in (q.get("Name") or "")]
        ids = sorted(set(made) | set(left))
        if ids:
            r = conn.delete(ids)
            res["quotes_deleted"] = sum(1 for x in r if x.get("success", True))

    def which(v):
        if v is None:
            return "no price"
        if abs(v - float(pick["copy_net"])) <= 0.01:
            return "copy"
        if abs(v - float(pick["base_net"])) <= 0.01:
            return "org procedure"
        return "neither"
    res["quote_a_priced_by"], res["quote_b_priced_by"] = which(res.get("quote_a")), which(res.get("quote_b"))
    a, b = res["quote_a_priced_by"], res["quote_b_priced_by"]
    if res.get("quote_a") and res.get("quote_b"):  # ratios only (no prices in logs)
        res["b_over_a"] = round(res["quote_b"] / res["quote_a"], 4)
        res["a_over_test_base"] = round(res["quote_a"] / float(pick["base_net"]), 4) if pick["base_net"] else None
    if res.get("quote_a") is None or res.get("quote_b") is None:
        res["verdict"] = "Not decided: " + ("; ".join(res["errors"]) or "a quote was not priced")[:300]
    elif abs(res["quote_a"] - res["quote_b"]) > 0.01:
        res["verdict"] = (f"The procedure plan decides: quote A ({a}) and quote B, with the plan pointing at the "
                          f"copy ({b}), were priced differently (B/A = {res['b_over_a']}). Switch quotes to the copy "
                          "through the plan.")
        res["plan_decides"] = True
    else:
        res["verdict"] = (f"The procedure plan is ignored: both quotes got the same price ({a}). Revenue Settings "
                          "decides which procedure quotes use.")
        res["plan_decides"] = False
    return save()


def _sample_line(pick: dict):
    """The price test's input line for the picked result, as (line, price book id). Only lines without header
    values (quote-level fields a lookup rule tests) are used: a real quote would not carry those."""
    ln = pick.get("input") or {}
    if not ln.get("Product") or not ln.get("PricebookEntry") or pick.get("header", {}).keys() - {
            "Pricebook", "CurrencyIsoCode"}:
        return None
    return ln, (pick.get("header") or {}).get("Pricebook")


def inspect(conn) -> dict:
    """Read-only look at the org's pricing procedures, the default one's step outline and its context."""
    procs = procedures(conn)
    res = {"procedures": [{k: p.get(k) for k in ("ApiName", "Name", "UsageType", "active_version", "versions", "ours")}
                          for p in procs], "outline": [], "context": None, "errors": []}
    base = next((p for p in procs if not p["ours"] and p["active_version"]), None)
    if not base or not hasattr(conn, "rest"):
        return res
    try:
        d = conn.rest("GET", f"{ES_PATH}/{base['Id']}")
    except RuntimeError as e:
        res["errors"].append(f"read {base['ApiName']}: {e}"[:400])
        return res
    v = next((x for x in d.get("versions", []) if x.get("enabled")), (d.get("versions") or [{}])[0])
    res["base"] = {"apiName": d.get("apiName"), "usageType": d.get("usageType"),
                   "resourceInitializationType": d.get("resourceInitializationType"),
                   "context": [c.get("name") for c in d.get("contextDefinitions") or []],
                   "steps": len(v.get("steps") or []), "variables": len(v.get("variables") or [])}
    for s in sorted([s for s in v.get("steps") or [] if not s.get("parentStep")], key=lambda s: s.get("sequenceNumber", 0)):
        kids = [k for k in v.get("steps") or [] if k.get("parentStep") == s["name"]]
        acts = [k.get("actionType") for k in sorted(kids, key=lambda k: k.get("sequenceNumber", 0)) if k.get("actionType")]
        res["outline"].append(f"{s.get('sequenceNumber')}. {s['name']} [{s.get('stepType')}"
                              f"{': ' + s['actionType'] if s.get('actionType') else ''}"
                              f"{': ' + ', '.join(acts) if acts else ''}]")
    res["detail"] = [json.dumps({k: s.get(k) for k in ("name", "parentStep", "actionType", "customElement")})[:3000]
                     for s in v.get("steps") or [] if s.get("actionType") in ("PriceRevision",)]
    res["variables"] = [f"{x.get('name')}:{x.get('type')}:{x.get('dataType')}" for x in v.get("variables") or []]
    res["lookups"] = []
    for s in v.get("steps") or []:
        ps = {p["name"]: p.get("value") for p in (s.get("customElement") or {}).get("parameters", [])}
        if ps.get("LookUpId"):
            cols = _q(conn, "DecisionTableParameter", ["Id", "DecisionTableId", "FieldName", "Usage", "Operator",
                                                       "DataType"], f"DecisionTableId = '{ps['LookUpId']}'") or []
            cols = [c for c in cols if c.get("DecisionTableId") == ps["LookUpId"]]
            dts = _q(conn, "DecisionTable", ["Id", "DeveloperName", "Status"], f"Id = '{ps['LookUpId']}'") or []
            res["lookups"].append(f"{s['name']} -> {ps.get('LookUpApiName')} found={bool(dts)} "
                                  f"status={(dts or [{}])[0].get('Status')} columns="
                                  + ", ".join(f"{c.get('FieldName')}({c.get('Usage')} {c.get('Operator') or ''} "
                                              f"{c.get('DataType') or ''})" for c in cols))
    res["recipes"] = []
    for label, path in (("recipe", "tooling/query?q=" + quote("SELECT Id, DeveloperName, IsActive FROM PricingRecipe")),
                        ("mapping", "query?q=" + quote("SELECT Id, PricingRecipeId, LookupTableId, PricingComponentType, "
                                                       "FileBasedDecisionTableName FROM PricingRecipeTableMapping")),
                        ("table", "tooling/query?q=" + quote("SELECT Id, DeveloperName, Status, Type, UsageType, "
                                                             "SourceObject FROM DecisionTable"))):
        try:
            for rec in (conn.rest("GET", path) or {}).get("records", []):
                res["recipes"].append(f"{label}: " + ", ".join(f"{k}={v}" for k, v in rec.items() if k != "attributes"))
        except RuntimeError as e:
            res["recipes"].append(f"{label}: error {str(e)[:300]}")
    ctx = (d.get("contextDefinitions") or [{}])[0]
    if ctx.get("id"):
        try:
            c = conn.rest("GET", f"connect/context-definitions/{ctx['id']}")
            res["context"] = _context_summary(c)
        except RuntimeError as e:
            res["errors"].append(f"read context {ctx.get('name')}: {e}"[:400])
    return res


def _context_summary(c: dict) -> dict:
    """Node -> attribute (tag) names, from a context-definition GET (shape varies by release: walk it)."""
    nodes = {}

    def walk(x, node=None):
        if isinstance(x, dict):
            name = x.get("name") or x.get("developerName")
            if "attributes" in x or "contextAttributes" in x:
                attrs = x.get("attributes") or x.get("contextAttributes") or []
                nodes[name or "?"] = sorted({(a.get("name") or a.get("developerName") or "?") for a in attrs
                                             if isinstance(a, dict)})
            for k, val in x.items():
                if k not in ("attributes", "contextAttributes"):
                    walk(val, name)
        elif isinstance(x, list):
            for i in x:
                walk(i, node)
    walk(c)
    return {"keys": sorted(c.keys())[:20], "nodes": {k: v for k, v in nodes.items()}}


# ------------------------------------------------------------------ price rules -> procedure steps
def _tag_map(run_dir) -> dict:
    """CPQ field -> context tag. Defaults plus pricing/tag_map.json (e.g. {"Employee_Count__c": "EmployeeCount"})."""
    m = {**LINE_TAGS, **HEADER_TAGS}
    ctx_tags = Path(run_dir) / "pricing" / "context_tags.json"  # fields added to the context by context apply
    if ctx_tags.exists():
        m.update(json.loads(ctx_tags.read_text()))
    f = Path(run_dir) / "pricing" / "tag_map.json"
    if f.exists():
        m.update(json.loads(f.read_text()))
    return m


def _step_name(n: int, rule: str) -> str:
    import re
    words = re.findall(r"[A-Za-z0-9]+", rule or "")
    return (f"CPQ2RCA{n}" + "".join(w.capitalize() for w in words))[:60]


def _formula(text: str, tags: dict) -> tuple[str | None, list[str]]:
    """CPQ formula -> pricing formula: field references become tags; unknown references are returned."""
    import re
    unknown = []

    def sub(m):
        tok = m.group(0)
        if tok.upper() in FORMULA_FUNCS:
            return tok.upper()
        base = tok.split(".")[-1]  # SBQQ__Quote__r.Field__c -> Field__c
        tag = tags.get(tok) or tags.get(base) or tags.get(_field(base))
        if not tag:
            unknown.append(tok)
            return tok
        return tag
    out = re.sub(r"'[^']*'|\"[^\"]*\"", lambda m: "\0" + str(len(m.group(0))), text or "")  # keep strings intact
    strings = re.findall(r"'[^']*'|\"[^\"]*\"", text or "")
    out = re.sub(r"(?<![\w.])[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*", sub, out)
    for s in strings:
        out = re.sub(r"\0\d+", s.replace("\\", "\\\\"), out, count=1)
    out = " ".join(out.split()).replace("( ", "(").replace(" )", ")")
    return (None if unknown else out), sorted(set(unknown))


def build_rule_steps(it: dict, n: int, tags: dict, allow_empty: bool = False) -> tuple[list[dict], str]:
    """One ListGroup (filter + formula) per price rule that sets a line discount or price. Returns (steps, reason).
    allow_empty: only the group and its filter (a lookup rule adds its own step)."""
    if it["status"] in ("Not migrated",) or it.get("element", "").startswith("Product configurator"):
        return [], "not a quote-pricing rule"
    acts = [a for a in it["actions"] if a["object"] in ("Quote Line", "") and not a["lookup"]]
    if not allow_empty and (not acts or len(acts) != len(it["actions"])):
        return [], ("uses a lookup table: needs a decision table in Revenue Cloud (CSV in the plan)"
                    if any(a["lookup"] for a in it["actions"]) else "action is not on the quote line")
    if it["logic"] == "Custom":
        return [], "custom condition logic"
    criteria, missing = [], []
    for i, c in enumerate(it["conds"], 1):
        if c["kind"] not in ("line", "header") or c["filter"] != "Value":
            return [], "a condition tests a summary variable or formula"
        tag = tags.get(c["field"])
        op = CRITERIA_OPS.get(c["op"])
        if not tag:
            missing.append(c["field"])
            continue
        if not op:
            return [], f"operator '{c['op']}' not supported in a list filter yet"
        v = c["value"]
        lit = v if _num(v) is not None else "'" + str(v or "").replace("'", "\\'") + "'"
        criteria.append({"operator": op, "sequenceNumber": i, "sourceFieldName": tag, "value": lit,
                         "valueType": "Literal"})
    params, k = [], 0
    for a in acts:
        out = tags.get(a["field"])
        if not out:
            missing.append(a["field"])
            continue
        if a["formula"]:
            expr, unknown = _formula(a["formula"], tags)
            missing += unknown
        elif a["value"] is not None:
            expr = str(a["value"]) if _num(a["value"]) is not None else None
        else:
            expr = a.get("value_field") and tags.get(_field(a["value_field"]))
        if not expr:
            continue
        params += [{"input": True, "name": f"formula-section-{k}-input", "output": False, "type": "Formula",
                    "value": expr},
                   {"input": False, "name": f"formula-section-{k}-output", "output": True, "type": "Parameter",
                    "value": out}]
        k += 1
    if missing:
        return [], "no Revenue Cloud tag for " + ", ".join(sorted(set(missing))) + " (add it in pricing/tag_map.json)"
    if not k and not allow_empty:
        return [], "nothing to set"
    group = _step_name(n, it["rule"])
    common = {"failedMessageTokenMappings": [], "hasNestedExplainability": False, "noResultMessageTokenMappings": [],
              "passedMessageTokenMappings": [], "resultIncluded": False, "shouldExposeConditionDetails": False,
              "shouldExposeExecPathMsgOnly": True, "shouldShowExplExternally": False}
    steps = [{**common, "name": group, "stepType": "ListGroup", "description": f"cpq2rca: CPQ price rule {it['rule']}"[:255]}]
    seq = 1
    if criteria:
        logic = (" OR " if it["logic"] == "Any" else " AND ").join(str(c["sequenceNumber"]) for c in criteria)
        steps.append({**common, "name": f"{group}Filter", "parentStep": group, "sequenceNumber": seq,
                      "stepType": "AdvancedListFilter",
                      "advancedCondition": {"conditionLogic": logic, "criteria": criteria}})
        seq += 1
    if allow_empty:
        return steps, ""
    params += [{"input": True, "name": "formulaSectionCount", "output": False, "type": "Literal", "value": str(k)},
               {"input": True, "name": "HideWaterfall", "output": False, "type": "Literal", "value": "false"},
               {"input": True, "name": "sectionCount", "output": False, "type": "Literal", "value": "0"},
               {"input": True, "name": "selectedFunction", "output": False, "type": "Literal", "value": "Get"},
               {"input": True, "name": "IsRealTime", "output": False, "type": "Literal", "value": "false"}]
    steps.append({**common, "name": f"{group}Formula", "parentStep": group, "sequenceNumber": seq,
                  "stepType": "BusinessKnowledgeModel", "actionType": "FormulaBasedPricing",
                  "description": "Formula Based Pricing", "customElement": {"parameters": params}})
    return steps, ""


def _unescape(x):
    import html
    if isinstance(x, str):
        return html.unescape(x)
    if isinstance(x, list):
        return [_unescape(i) for i in x]
    if isinstance(x, dict):
        return {k: _unescape(v) for k, v in x.items()}
    return x


COPY_API = "CPQ2RCA_PricingProcedure"


def copy_payload(base: dict, rule_steps: list[dict], variables: list[dict] | None = None) -> tuple[dict, str]:
    """POST body for a new pricing procedure: the base procedure's active version plus the rule groups, inserted
    before the first manual-discount group (they set the line discount it applies). Left inactive."""
    d = _unescape(base)
    v = next((x for x in d.get("versions", []) if x.get("enabled")), (d.get("versions") or [None])[0])
    if not v:
        raise ValueError("the base procedure has no version")
    v = {k: val for k, val in v.items() if k not in ("id", "error")}
    steps = [dict(s) for s in v.get("steps") or []]
    tops = sorted([s for s in steps if not s.get("parentStep")], key=lambda s: s.get("sequenceNumber", 0))
    kids = {s.get("parentStep") for s in steps if s.get("actionType") == "ManualDiscount"}
    anchor = next((s for s in tops if s["name"] in kids or s.get("actionType") == "ManualDiscount"), None)
    at = anchor["sequenceNumber"] if anchor else (tops[-1]["sequenceNumber"] + 1 if tops else 1)
    # the org's API version decides which step fields exist: give the added steps only fields its own steps carry
    known = set().union(*(s.keys() for s in steps)) if steps else None
    if known:
        core = {"name", "stepType", "parentStep", "sequenceNumber", "actionType", "customElement", "description",
                "advancedCondition"}
        rule_steps = [{k: v for k, v in s.items() if k in known or k in core} for s in rule_steps]
    groups = [s for s in rule_steps if not s.get("parentStep")]
    for s in tops:
        if s.get("sequenceNumber", 0) >= at:
            s["sequenceNumber"] += len(groups)
    for i, g in enumerate(groups):
        g["sequenceNumber"] = at + i
    known_vars = {x.get("name") for x in v.get("variables") or []}
    v["variables"] = (v.get("variables") or []) + [x for x in variables or [] if x["name"] not in known_vars]
    v.update(steps=steps + rule_steps, enabled=False, apiName=f"{COPY_API}_V1", versionNumber=1, rank=1,
             name="CPQ2RCA Pricing Procedure V1")
    body = {k: val for k, val in d.items() if k not in ("id", "error", "versions")}
    body.update(apiName=COPY_API, name="CPQ2RCA Pricing Procedure",
                description=f"{MARK}pricing copy of {d.get('apiName')}: CPQ price rules added", versions=[v])
    return body, (anchor or {}).get("name", "(end)")


def _repair(body: dict, err: str) -> str | None:
    """Revenue Cloud refuses, at create, a step parameter it does not register ("X isn't a valid variable name";
    Salesforce Labs measured the same for other elements, fix: drop the parameter). Drop it from steps of the
    copied procedure (never from the rule steps the tool adds) and say so."""
    import re
    m = re.search(r"(\w+) isn't a valid variable name", err)
    if not m:
        return None
    name, hit = m.group(1), []
    for s in body["versions"][0]["steps"]:
        if (s.get("name") or "").startswith("CPQ2RCA"):
            continue
        ps = (s.get("customElement") or {}).get("parameters")
        if ps and any(p.get("name") == name for p in ps):
            s["customElement"]["parameters"] = [p for p in ps if p.get("name") != name]
            hit.append(s["name"])
    return f"dropped parameter {name} from {', '.join(hit)} (refused by the org at create)" if hit else None


def apply_procedure(conn, ds, run_dir: Path, target_label: str = "") -> dict:
    """Create the inactive copy of the org's pricing procedure with the CPQ price rules added."""
    tr = translate(ds)
    tags = _tag_map(run_dir)
    res = {"action": "procedure", "at": _now(), "target": target_label, "added": [], "skipped": [], "errors": []}
    procs = procedures(conn)
    if any(p["ApiName"] == COPY_API for p in procs):
        res["errors"].append({"object": "ExpressionSet", "source": COPY_API,
                              "error": "Already created by an earlier load: roll back to create it again"})
        return res
    base = next((p for p in procs if not p["ours"] and p["active_version"]), None)
    if not base:
        res["errors"].append({"object": "ExpressionSet", "source": "pricing procedure",
                              "error": "No active pricing procedure in the org to copy"})
        return res
    try:
        d = conn.rest("GET", f"{ES_PATH}/{base['Id']}")
    except RuntimeError as e:
        res["errors"].append({"object": "ExpressionSet", "source": base["ApiName"], "error": str(e)[:800]})
        return res
    lookups = [it for it in tr["rules"] if it["status"] != "Not migrated" and it.get("lookup")]
    ctx, products, recipe = {}, {}, None
    try:
        cid = (d.get("contextDefinitions") or [{}])[0].get("id")
        ctx = _context_tags(_context_summary(conn.rest("GET", f"connect/context-definitions/{cid}"))["nodes"])
        tags = {**_custom_tags(ctx, ds), **tags}
    except RuntimeError as e:
        res["errors"].append({"object": "ContextDefinition", "source": "pricing context", "error": str(e)[:300]})
    if lookups:
        left = rollback_tables(conn)  # tables an earlier, unfinished load left (the copy does not exist)
        if left["deleted"]:
            res.setdefault("repairs", []).append(f"removed {left['deleted']} lookup table(s) left by an earlier load")
        products = {p["ExternalId"][len(MARK):]: p["Id"] for p in _q(conn, "Product2", ["Id", "ExternalId"]) or []
                    if (p.get("ExternalId") or "").startswith(MARK)}
        try:
            recs = (conn.rest("GET", "tooling/query?q=" + quote(
                "SELECT Id, DeveloperName, IsActive FROM PricingRecipe")) or {}).get("records", [])
            recipe = next((x["Id"] for x in recs if x.get("IsActive")), None)
        except RuntimeError as e:
            res["errors"].append({"object": "PricingRecipe", "source": "recipe", "error": str(e)[:300]})
    steps, variables, n = [], [], 0
    res["tables"] = []
    for it in tr["rules"]:
        if it["status"] == "Not migrated":
            continue
        n += 1
        if it.get("lookup"):
            spec, why = build_lookup_table(it, len(res["tables"]) + 1, tags, ctx, ds, products)
            st = []
            if spec:
                (Path(run_dir) / "pricing").mkdir(parents=True, exist_ok=True)
                (Path(run_dir) / "pricing" / f"{spec['api']}.csv").write_text(table_csv(spec))
                # check the procedure side first, so a rule that cannot be read creates no table
                st, var, why = lookup_steps(spec, it, n, tags, "0lD000000000000")
                if st:
                    t = create_table(conn, spec, recipe)
                    t.update(rule=it["rule"], banded=spec["banded"], skipped_rows=spec["skipped_rows"],
                             matched=spec["matched"], inputs=[f"{c['name']} {c['operator']} {c['tag']}"
                                                              + (f" ({c['node']})" if c.get("node") else "")
                                                              for c in spec["inputs"]])
                    res["tables"].append(t)
                    if t.get("error"):
                        st, why = [], f"decision table: {t['error']}"
                    else:
                        st, var, why = lookup_steps(spec, it, n, tags, t["id"])
                        variables += var
            res["added" if st else "skipped"].append(
                {"rule": it["rule"], "step": st[0]["name"] if st else "", "reason": why,
                 "formula": f"decision table {spec['api']} ({spec['mode']})" if st else ""})
            steps += st
            continue
        st, why = build_rule_steps(it, n, tags)
        (res["added"] if st else res["skipped"]).append(
            {"rule": it["rule"], "step": st[0]["name"] if st else "", "reason": why,
             "formula": next((p["value"] for s in st for p in (s.get("customElement") or {}).get("parameters", [])
                              if p["name"].endswith("-input") and p["type"] == "Formula"), "")})
        steps += st
    try:
        body, anchor = copy_payload(d, steps, variables)
        res["base"], res["inserted_before"] = base["ApiName"], anchor
        res.setdefault("repairs", [])
        r = None
        for _ in range(10):
            try:
                r = conn.rest("POST", ES_PATH, body)
                break
            except RuntimeError as e:
                fix = _repair(body, str(e))
                if not fix:
                    raise
                res["repairs"].append(fix)
        res["created"] = {"id": (r or {}).get("id"), "apiName": COPY_API}
    except (RuntimeError, ValueError) as e:
        res["errors"].append({"object": "ExpressionSet", "source": COPY_API, "error": str(e)[:1500]})
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / "procedure_result.json").write_text(json.dumps(res, indent=1))
    return res


def rollback_procedure(conn, run_dir: Path) -> dict:
    deleted, errors = 0, []
    for p in procedures(conn):
        if not p["ours"]:
            continue
        for v in _q(conn, "ExpressionSetVersion", ["Id", "ExpressionSetId", "IsActive"]) or []:
            if v.get("ExpressionSetId") == p["Id"] and v.get("IsActive"):
                conn.update("ExpressionSetVersion", [{"Id": v["Id"], "IsActive": False}])
        try:
            conn.rest("DELETE", f"{ES_PATH}/{p['Id']}")
            deleted += 1
        except RuntimeError as e:
            errors.append({"object": "ExpressionSet", "id": p["Id"], "error": str(e)[:500]})
    return {"deleted": deleted, "errors": errors}


# ------------------------------------------------------------------ test price: base procedure vs the copy
def _eval_formula(expr: str, values: dict):
    """Evaluate a translated formula (IF/AND/OR/MAX/MIN/ROUND, comparisons) with tag values. None if it can't."""
    import re
    py = re.sub(r"(?<![<>!=])=(?!=)", "==", expr).replace("<>", "!=")
    py = re.sub(r"\b(IF|AND|OR|NOT|MAX|MIN|ROUND|ABS)\(", lambda m: f"_{m.group(1)}(", py)
    env = {"_IF": lambda c, a, b: a if c else b, "_AND": lambda *a: all(a), "_OR": lambda *a: any(a),
           "_NOT": lambda a: not a, "_MAX": max, "_MIN": min, "_ROUND": lambda x, n=0: round(x, int(n)),
           "_ABS": abs, "TRUE": True, "FALSE": False, **values}
    try:
        return eval(py, {"__builtins__": {}}, env)  # expression built by the tool from CPQ formulas, no builtins
    except Exception:  # noqa: BLE001
        return None


def _find_mapping(x, name="QuoteEntitiesMapping"):
    if isinstance(x, dict):
        if name in (x.get("name"), x.get("developerName"), x.get("contextMappingName")):
            return x.get("contextMappingId") or x.get("id")
        for v in x.values():
            r = _find_mapping(v, name)
            if r:
                return r
    elif isinstance(x, list):
        for v in x:
            r = _find_mapping(v, name)
            if r:
                return r
    return None


def _line_values(result, key) -> dict:
    """pricingResult -> {line number: value} for one attribute (values carry a dataPath like CTX_QuoteLineItem_2)."""
    import re
    out = {}

    def walk(x, k=None):
        if isinstance(x, dict):
            path = x.get("dataPath")
            if k == key and path is not None and "value" in x:
                m = re.findall(r"QuoteLineItem_(\d+)", json.dumps(path))
                if m:
                    out[int(m[-1])] = x["value"]
            for kk, v in x.items():
                walk(v, kk if kk != "dataPath" else k)
        elif isinstance(x, list):
            for v in x:
                walk(v, k)
    walk(result)
    # generated ids count the header too (CTX_Quote_1, CTX_QuoteLineItem_2, ...): number lines in payload order
    return {i: out[k] for i, k in enumerate(sorted(out), 1)}


def _set_enabled(conn, set_id: str, on: bool) -> str:
    vers = [v for v in _q(conn, "ExpressionSetVersion", ["Id", "ExpressionSetId", "IsActive"]) or []
            if v.get("ExpressionSetId") == set_id]
    errs = []
    for v in vers:
        try:
            for r in conn.update("ExpressionSetVersion", [{"Id": v["Id"], "IsActive": on}]) or []:
                if not r.get("success", True):
                    errs.append(_errors(r)[:300])
        except RuntimeError as e:
            errs.append(str(e)[:300])
    return "; ".join(errs)


def _copy_active(conn, set_id: str) -> bool:
    return any(v.get("IsActive") for v in _q(conn, "ExpressionSetVersion", ["Id", "ExpressionSetId", "IsActive"]) or []
               if v.get("ExpressionSetId") == set_id)


def set_copy_active(conn, run_dir: Path, on: bool) -> dict:
    """Activate (or deactivate) the procedure copy's version. Quotes use it only once Revenue Settings (or a
    procedure plan) names it; activating makes it selectable there and lets Simulate run it."""
    res = {"action": "activate" if on else "deactivate", "at": _now(), "errors": []}
    copy = next((p for p in procedures(conn) if p["ours"]), None)
    if not copy:
        res["errors"].append("no procedure copy in the org: run pricing apply first")
        return res
    res["procedure"] = copy["ApiName"]
    err = _set_enabled(conn, copy["Id"], on)
    if err:
        res["errors"].append(err)
    res["active"] = _copy_active(conn, copy["Id"])
    if res["active"] != on and not res["errors"]:
        res["errors"].append("the version did not change state")
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"procedure_{res['action']}.json").write_text(json.dumps(res, indent=1))
    return res


def _waterfall_steps(wf) -> list[str]:
    wf = json.loads(wf) if isinstance(wf, str) and wf.startswith(("[", "{")) else wf
    steps: list[str] = []

    def walk(x):
        if isinstance(x, dict):
            nm = x.get("pricingElement") or x.get("elementName") or x.get("stepName") or x.get("name")
            if nm and isinstance(nm, str):
                err = x.get("errorMessage") or x.get("error")
                steps.append(nm + (" !" + str(err)[:120] if err else ""))
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(wf)
    return steps[:40]


def test_procedure(conn, ds, run_dir: Path) -> dict:
    """Price sample quotes through the org's procedure and the copy, and check each line against CPQ:
    formula rules with 12- and 36-month lines, lookup rules with one quote per table row (its tier and product).
    The copy is switched on only for the test (Salesforce refuses to price with an inactive procedure) and
    switched off again; quotes keep using the procedure set in Revenue Settings."""
    res = {"action": "test", "at": _now(), "lines": [], "errors": [], "notes": []}
    procs = procedures(conn)
    copy = next((p for p in procs if p["ours"]), None)
    base = next((p for p in procs if not p["ours"] and p["active_version"]), None)
    if not copy or not base:
        res["errors"].append("no procedure copy (run pricing apply first) or no active base procedure")
        return _test_save(run_dir, res)
    tags = _tag_map(run_dir)
    try:
        d = conn.rest("GET", f"{ES_PATH}/{base['Id']}")
        ctx_id = (d.get("contextDefinitions") or [{}])[0].get("id")
        cdef = conn.rest("GET", f"connect/context-definitions/{ctx_id}")
        mapping = _find_mapping(cdef)
        ctx = _context_tags(_context_summary(cdef)["nodes"])
        tags = {**_custom_tags(ctx, ds), **tags}
    except RuntimeError as e:
        res["errors"].append(f"read context: {e}"[:500])
        return _test_save(run_dir, res)
    all_prods = _q(conn, "Product2", ["Id", "ProductCode", "ExternalId"]) or []
    ours = [p for p in all_prods if (p.get("ExternalId") or "").startswith(MARK)]
    prods = {p.get("ProductCode"): p for p in ours}
    by_id = {p["Id"]: p for p in ours}
    cpq_ids = {p["ExternalId"][len(MARK):]: p["Id"] for p in ours}
    pbes = defaultdict(list)
    for e in (_q(conn, "PricebookEntry", ["Id", "Product2Id", "ProductSellingModelId", "UnitPrice", "IsActive",
                                          "Pricebook2Id", "CurrencyIsoCode"])
              or _q(conn, "PricebookEntry", ["Id", "Product2Id", "ProductSellingModelId", "UnitPrice", "IsActive",
                                             "Pricebook2Id"]) or []):
        if e.get("IsActive") and e.get("ProductSellingModelId"):
            pbes[e["Product2Id"]].append(e)
    psms = {m["Id"]: m for m in _q(conn, "ProductSellingModel", ["Id", "SellingModelType", "PricingTermUnit"]) or []}

    def line(p, term):
        e = (pbes.get(p["Id"]) or [None])[0]
        if not e:
            return None, None
        m = psms.get(e["ProductSellingModelId"], {})
        ln = {"businessObjectType": "QuoteLineItem", "Product": p["Id"], "ProductCode": p.get("ProductCode"),
              "ProductSellingModel": e["ProductSellingModelId"], "PricebookEntry": e["Id"], "Quantity": 1,
              "UnitPrice": e["UnitPrice"], "StartDate": "2027-01-01T00:00:00.000Z", "SubscriptionTerm": term,
              "SubscriptionTermUnit": "Months", "SellingModelType": m.get("SellingModelType"),
              "PricingTermUnit": m.get("PricingTermUnit") or "Months", "PeriodBoundary": "Anniversary",
              "SalesTransactionItemSource": f"CPQ2RCA_TEST_{p['Id'][-6:]}_{term}"}
        if m.get("SellingModelType") != "OneTime":
            ln["EndDate"] = f"{2027 + term // 12}-01-01T00:00:00.000Z"
        if e.get("CurrencyIsoCode"):
            ln["STICurrencyIsoCode"] = e["CurrencyIsoCode"]
        return ln, {"Pricebook": e.get("Pricebook2Id"), "CurrencyIsoCode": e.get("CurrencyIsoCode")}

    scenarios = []  # {"header": {...}, "lines": [...], "meta": [...]}
    formula_rules = []  # (product code, formula) in evaluation order: the last one that matches sets the discount
    formula = {"header": {}, "lines": [], "meta": []}
    n = 0
    for it in translate(ds)["rules"]:
        if it["status"] == "Not migrated":
            continue
        n += 1
        if it.get("lookup"):
            spec, why = build_lookup_table(it, 1, tags, ctx, ds, cpq_ids)
            if not spec:
                res["notes"].append(f"rule {n}: lookup not testable: {why}")
                continue
            codes = {c["value"] for c in it["conds"] if c["op"] == "equals" and c["field"] == "SBQQ__ProductCode__c"}
            prod_col = next((c["name"] for c in spec["inputs"] if c["product"]), None)
            picked = 0
            for row in spec["rows"]:
                p = by_id.get(row.get(prod_col)) if prod_col else None
                if not p or (codes and p.get("ProductCode") not in codes):
                    continue
                ln, head = line(p, 12)
                if not ln:
                    continue
                hdr, ok = dict(head), True
                for c in spec["inputs"]:
                    if c["product"]:
                        continue
                    if c["node"] == "SalesTransaction":
                        if c["operator"] in ("GreaterOrEqual", "Equals", "LessOrEqual"):
                            hdr[c["tag"]] = row[c["name"]]
                    elif c["node"] == "SalesTransactionItem" and c["tag"].endswith("__c"):
                        # a field context apply added: attribute and tag share its name
                        if c["operator"] in ("GreaterOrEqual", "Equals", "LessOrEqual"):
                            ln[c["tag"]] = row[c["name"]]
                    elif c["tag"] not in ("Product",):
                        ok = False  # a line input other than the product: not covered by the sample yet
                if not ok:
                    continue
                scenarios.append({"header": hdr, "lines": [ln], "meta": [
                    {"rule": n, "term": 12, "case": f"table row {picked + 1} ({spec['mode']})", "list": ln["UnitPrice"],
                     "expected_discount": row[spec["result"]] if spec["mode"] == "discount" else None,
                     "expected_price": row[spec["result"]] if spec["mode"] == "override" else None}]})
                picked += 1
                if picked == 3:
                    break
            if not picked:
                res["notes"].append(f"rule {n}: no table row with a loaded, priced product to test")
            continue
        st, _ = build_rule_steps(it, n, tags)
        if not st:
            continue
        crit = next((s["advancedCondition"]["criteria"] for s in st if s.get("advancedCondition")), [])
        code = next((c["value"].strip("'") for c in crit if c["sourceFieldName"] == "ItemProductCode"
                     and c["operator"] == "Equals"), None)
        form = next((p["value"] for s in st for p in (s.get("customElement") or {}).get("parameters", [])
                     if p["name"].endswith("-input") and p["type"] == "Formula"), "")
        formula_rules.append((code, form))
        p = prods.get(code)
        for term in (12, 36):
            ln, head = line(p, term) if p else (None, None)
            if not ln:
                res["notes"].append(f"rule {n}: no loaded product with its product code and a selling-model price")
                break
            formula["header"] = head
            formula["lines"].append(ln)
            formula["meta"].append({"rule": n, "term": term, "case": f"term {term}", "list": ln["UnitPrice"],
                                    "expected_discount": _eval_formula(form, {"ItemSubscriptionTerm": term,
                                                                              "LineItemQuantity": 1,
                                                                              "ListPrice": ln["UnitPrice"]})})
    if formula["lines"]:
        scenarios.insert(0, formula)
    for sc in scenarios:  # every rule that matches a line counts, as in CPQ (a tier price and a discount together)
        for ln, mt in zip(sc["lines"], sc["meta"]):
            ds_ = [_eval_formula(f_, {"ItemSubscriptionTerm": ln["SubscriptionTerm"], "LineItemQuantity": 1,
                                      "ListPrice": ln["UnitPrice"]}) for c_, f_ in formula_rules
                   if c_ == ln.get("ProductCode")]
            if ds_:
                mt["expected_discount"] = ds_[-1]
    if not scenarios:
        res["errors"].append("no sample lines could be built")
        return _test_save(run_dir, res)
    if not mapping:
        res["errors"].append("QuoteEntitiesMapping not found on the pricing context")
        return _test_save(run_dir, res)

    def price(api, sc):
        head = {k: v for k, v in sc["header"].items() if v not in (None, "")}
        data = json.dumps({"SalesTransaction": {"businessObjectType": "Quote", **head,
                                                "SalesTransactionItem": sc["lines"]}})
        body = {"inputs": [{"contextDefinitionId": ctx_id, "contextMappingId": mapping, "pricingProcedureId": api,
                            "pricingData": data, "skipDiscovery": True, "isSkipWaterfall": True,
                            "persistContext": False, "useSessionScopedContext": False, "displayContext": False,
                            "taggedData": False}]}
        r = (conn.rest("POST", "actions/standard/runSalesforceHeadlessPricing", body) or [{}])[0]
        if not r.get("isSuccess", True):
            raise RuntimeError(json.dumps(r.get("errors"))[:800])
        ov = r.get("outputValues") or {}
        pr = ov.get("pricingResult")
        return (json.loads(pr) if isinstance(pr, str) else pr) or {}, ov.get("pricingProcessErrors")

    def keyed(pr, lines):
        """line number -> values, matched on product + term (a procedure returns only the tags it uses)"""
        prods_, terms = _line_values(pr, "Product"), _line_values(pr, "SubscriptionTerm")
        want = {(ln["Product"], ln["SubscriptionTerm"]): i for i, ln in enumerate(lines, 1)}
        remap = {g: want.get((prods_.get(g), _num(terms.get(g)) and int(_num(terms.get(g))))) for g in prods_}
        return {a: {remap[g]: v for g, v in _line_values(pr, a).items() if remap.get(g)}
                for a in ("NetUnitPrice", "ListPrice", "Discount", "PriceWaterFall")}

    raw, res["process_errors"] = [], {}
    was_active = _copy_active(conn, copy["Id"])
    err = "" if was_active else _set_enabled(conn, copy["Id"], True)
    if err:
        res["errors"].append(f"switch the copy on for the test: {err}")
    try:
        for si, sc in enumerate(scenarios, 1):
            out = {}
            for label, api in (("base", base["ApiName"]), ("copy", copy["ApiName"])):
                try:
                    out[label] = price(api, sc)
                except RuntimeError as e:
                    res["errors"].append(f"quote {si}, price with {label}: {e}"[:900])
            raw.append({k: v[0] for k, v in out.items()})
            for k, v in out.items():
                if v[1] not in (None, "", "[]", []):
                    res["process_errors"][f"quote {si} {k}"] = str(v[1])[:800]
            vals = {k: keyed(v[0], sc["lines"]) for k, v in out.items()}
            for i, mt in enumerate(sc["meta"], 1):
                b = vals.get("base", {}).get("NetUnitPrice", {}).get(i)
                c = vals.get("copy", {}).get("NetUnitPrice", {}).get(i)
                lp = vals.get("copy", {}).get("ListPrice", {}).get(i) or mt["list"]
                disc = vals.get("copy", {}).get("Discount", {}).get(i)
                x = mt["expected_discount"]
                verdict = "no result"
                # the original procedure prices the line without the rule: the copy should be that less the discount
                xp = mt.get("expected_price")
                if c is not None and b and xp is not None and lp:
                    # override: the line is priced at the row's value (term multipliers apply to both), then any
                    # discount the other rules set
                    f_ = xp / lp * (1 - (x or 0) / 100)
                    verdict = (("match (row price" + (" and rule discount" if x else "") + ")")
                               if abs(c - b * f_) <= max(0.01, abs(b) * 1e-6) else "mismatch")
                elif c is not None and b and x is not None:
                    if abs(c - b * (1 - x / 100)) <= max(0.01, abs(b) * 1e-6):
                        verdict = "match (discount read as percent)"
                    elif abs(c - b * (1 - x)) <= max(0.01, abs(b) * 1e-6):
                        verdict = "match (discount read as a fraction)"
                    else:
                        verdict = "mismatch"
                shape = {"list": "none" if lp is None else ("zero" if not lp else "set"),
                         "base": "none" if b is None else ("zero" if not b else "set"),
                         "copy": "none" if c is None else ("zero" if not c else "set"), "same": b == c,
                         "waterfall": _waterfall_steps(vals.get("copy", {}).get("PriceWaterFall", {}).get(i))}
                res["lines"].append({**mt, "line": len(res["lines"]) + 1, "quote": si, "base_net": b,
                                     "input": {k: sc["lines"][i - 1].get(k) for k in (
                                         "Product", "ProductCode", "PricebookEntry", "ProductSellingModel",
                                         "Quantity", "StartDate", "EndDate", "SellingModelType")},
                                     "header": sc["header"],
                                     "copy_net": c, "list_used": lp, "copy_discount": disc, "shape": shape,
                                     "discount_set": disc is not None and x is not None
                                     and abs(float(disc) - float(x)) < 1e-9, "verdict": verdict})
    finally:
        res["was_active"] = was_active
        if was_active:  # it was active before the test: leave it so
            res["switched_off_again"] = None
        else:
            err = _set_enabled(conn, copy["Id"], False)
            res["switched_off_again"] = not err
            if err:
                res["errors"].append(f"switch the copy off again: {err}")
    out_dir = Path(run_dir) / "pricing"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "procedure_test.json").write_text(json.dumps({**res, "raw": raw}, indent=1, default=str))
    return res


# ------------------------------------------------------------------ lookup price rules -> decision tables
DT_PREFIX = "CPQ2RCA_Lookup_"
DT_PATH = "connect/business-rules/decision-table"
LOOKUP_OPS = {"equals": "Equals", "not equals": "NotEquals", "greater or equals": "GreaterOrEqual",
              "greater than": "GreaterThan", "less or equals": "LessOrEqual", "less than": "LessThan"}
OPEN_TOP = 1e12  # upper bound of the highest band



def _test_save(run_dir: Path, res: dict) -> dict:
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / "procedure_test.json").write_text(json.dumps(res, indent=1, default=str))
    return res

def _colname(field: str, taken: set) -> str:
    import re
    base = re.sub(r"^SBQQ__", "", field or "Col")
    base = "".join(w.capitalize() if w.islower() else w for w in re.findall(r"[A-Za-z0-9]+", base.replace("__c", "")))
    name, i = base or "Col", 2
    while name in taken:
        name, i = f"{base}{i}", i + 1
    taken.add(name)
    return name


def _norm(s: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]", "", re.sub(r"__c$", "", (s or "").lower()).replace("sbqq__", ""))


def _context_tags(ctx_nodes: dict) -> dict:
    """normalized name -> (tag, node) for the pricing context's tags; custom (__c) ones only under "@<exact name>"
    (normalizing drops __c, so Employee_Count__c would collide with the standard EmployeeCount)."""
    out = {}
    for node, ts in (ctx_nodes or {}).items():
        for t in ts:
            out["@" + t] = (t, node)
            if not t.endswith("__c"):
                out.setdefault(_norm(t), (t, node))
    return out


def _custom_tags(ctx: dict, ds) -> dict:
    """CPQ custom field -> context attribute of exactly that name at the same level (what context apply adds)."""
    from .context_load import cpq_level
    out = {}
    for k, (t, node) in ctx.items():
        if k.startswith("@") and t.endswith("__c"):
            lvl = cpq_level(ds, t)
            if (lvl, node) in (("line", "SalesTransactionItem"), ("header", "SalesTransaction")):
                out[t] = t
    return out


def build_lookup_table(it: dict, n: int, tags: dict, ctx: dict, ds, products: dict) -> tuple[dict | None, str]:
    """CPQ lookup price rule -> a CSV decision table spec (columns, rows) + how the procedure reads it.
    products: CPQ product id -> Revenue Cloud Product2 id. ctx: normalized tag name -> (tag, node)."""
    lk = it.get("lookup")
    if not lk:
        return None, "not a lookup rule"
    target = _field(lk["target"])
    if tags.get(target) in ("ItemDiscountPercentage", "ItemDiscountAmount"):
        mode = "discount"  # the row's value goes to the line discount; the price is not changed here
    elif target in ("SBQQ__ListPrice__c", "SBQQ__SpecialPrice__c", "SBQQ__CustomerPrice__c", "SBQQ__NetPrice__c"):
        mode = "override"  # the row's value becomes the line's unit price; later discounts apply on top
    else:
        return None, f"lookup sets {lk['target']}: only a line discount or a line price is built as a table so far"
    f = Path(ds.run_dir) / "extract" / f"lookup__{lk['object']}.json"
    data = json.loads(f.read_text()) if f.exists() else []
    if not data:
        return None, f"no rows for {lk['object']} in the extract"
    taken, cols, matched = set(), [], []
    for tf, lf, op in lk["cols"]:
        tag = tags.get(tf) or tags.get(_field(tf))
        node = (ctx.get("@" + tag) or ctx.get(_norm(tag)) or (None, None))[1] if tag else None
        if not tag and _norm(tf) in ctx:
            tag, node = ctx[_norm(tf)]
            from .context_load import cpq_level
            lvl = cpq_level(ds, tf)
            if (lvl, node) in (("line", "SalesTransaction"), ("header", "SalesTransactionItem")):
                return None, (f"{tf} is on the CPQ quote {'line' if lvl == 'line' else 'header'}, but the context field "
                              f"with that name ({tag}) is on the other level: add it with pricing context apply")
            matched.append(f"{tf} -> {tag} (same name in the pricing context)")
        if not tag:
            return None, f"no Revenue Cloud tag for {tf} (add it in pricing/tag_map.json)"
        o = LOOKUP_OPS.get((op or "equals").lower())
        if not o:
            return None, f"lookup operator '{op}' not supported"
        vals = [r.get(lf) for r in data]
        is_product = tag == "Product"
        num = not is_product and all(_num(v) is not None for v in vals if v not in (None, ""))
        cols.append({"name": _colname(lf, taken), "field": lf, "tag": tag, "node": node, "operator": o,
                     "dataType": "Number" if num else "String", "product": is_product})
    # minimum-only tiers (input >= column) match every lower tier too: add the next tier as an upper bound
    lower = [c for c in cols if c["operator"] in ("GreaterOrEqual", "GreaterThan") and c["dataType"] == "Number"]
    bands = None
    if len(lower) == 1 and not any(c["operator"] in ("LessOrEqual", "LessThan") and c["tag"] == lower[0]["tag"]
                                   for c in cols):
        lo_c = lower[0]
        bands = {"name": _colname(lo_c["field"] + "Below", taken), "field": None, "tag": lo_c["tag"],
                 "node": lo_c["node"], "operator": "LessThan", "dataType": "Number", "product": False}
    out_col = _colname(lk["out"], taken)
    rows, skipped = [], 0
    for r in data:
        row = {}
        for c in cols:
            v = r.get(c["field"])
            if c["product"]:
                v = products.get(v)
                if not v:
                    break
            row[c["name"]] = v
        else:
            if _num(r.get(lk["out"])) is None:
                skipped += 1
                continue
            row[out_col] = _num(r.get(lk["out"]))
            rows.append(row)
            continue
        skipped += 1
    if bands:
        key = [c["name"] for c in cols if c is not lower[0]]
        groups = defaultdict(list)
        for row in rows:
            groups[tuple(str(row[k]) for k in key)].append(row)
        for g in groups.values():
            mins = sorted({_num(x[lower[0]["name"]]) for x in g})
            for row in g:
                m = _num(row[lower[0]["name"]])
                nxt = [x for x in mins if x > m]
                row[bands["name"]] = nxt[0] if nxt else OPEN_TOP
        cols.append(bands)
    if not rows:
        return None, "no lookup row could be built (its products are not loaded in Revenue Cloud)"
    for c in cols:
        if c["dataType"] == "Number":
            for row in rows:
                row[c["name"]] = _num(row[c["name"]])
    api = f"{DT_PREFIX}{n}"
    spec = {"api": api, "label": f"CPQ2RCA lookup {n}", "inputs": cols, "result": out_col, "mode": mode,
            "result_tag": tags.get(target), "rows": rows, "skipped_rows": skipped, "banded": bool(bands),
            "matched": matched,
            "columns": [c["name"] for c in cols] + ["AdjustmentType", "AdjustmentValue", out_col]}
    for row in rows:
        if mode == "discount":  # zero adjustment: the step only writes the row's discount to the line (like CPQ)
            row["AdjustmentType"], row["AdjustmentValue"] = "Percentage", 0
        else:
            row["AdjustmentType"], row["AdjustmentValue"] = "Override", row[out_col]
    return spec, ""


def table_metadata(spec: dict) -> dict:
    # the org requires at least one Equals column marked required (e.g. the product)
    params = [{"dataType": c["dataType"], "fieldName": c["name"], "fieldPath": c["name"], "isGroupByField": False,
               "isRequired": c["operator"] == "Equals", "usage": "INPUT", "operator": c["operator"], "sequence": i}
              for i, c in enumerate(spec["inputs"], 1)]
    params += [{"dataType": dt, "fieldName": nm, "fieldPath": nm, "isGroupByField": False, "isRequired": False,
                "usage": "OUTPUT"} for nm, dt in (("AdjustmentType", "String"), ("AdjustmentValue", "Number"),
                                                   (spec["result"], "Number"))]
    return {"FullName": spec["api"], "Metadata": {
        "setupName": spec["label"], "description": f"{MARK}pricing lookup table from a CPQ lookup price rule",
        "dataSourceType": "CsvUpload", "sourceObject": "CSV", "filterResultBy": "FirstMatch",
        "type": "MediumVolume", "usageType": "DefaultPricing", "status": "Draft", "conditionType": "All",
        "conditionCriteria": " AND ".join(str(i) for i in range(1, len(spec["inputs"]) + 1)),
        "doesConsiderNullValue": False, "hasIncrementalSyncFailed": False, "isIncrementalSyncEnabled": False,
        "isVersioned": True, "decisionTableParameters": params}}


def table_csv(spec: dict) -> str:
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(spec["columns"])
    for row in spec["rows"]:
        w.writerow(["" if row.get(c) is None else (int(row[c]) if isinstance(row[c], float) and row[c].is_integer()
                                                    else row[c]) for c in spec["columns"]])
    return buf.getvalue()


def _dtrest(conn):
    """Decision-table calls go to the org's newest API version (versioned CSV tables need it)."""
    return getattr(conn, "rest_latest", conn.rest)


def _tooling_dt(conn, dt_id):
    return _dtrest(conn)("GET", f"tooling/sobjects/DecisionTable/{dt_id}") or {}


def _set_table_status(conn, dt: str, status: str) -> None:
    """Versioned CSV tables change status on their file-import version; on older API versions (no versions)
    the table's own Metadata status is set (a full-Metadata PATCH)."""
    md = dict(_tooling_dt(conn, dt).get("Metadata") or {})
    vers = [v.get("versionNumber") for v in md.get("decisionTableFileImportVersions") or [] if v.get("versionNumber")]
    path = f"{DT_PATH}/definitions/{dt}/versions/{(vers or [1])[-1]}"
    for call in [_dtrest(conn)]:
        try:
            call("PATCH", path, {"versionStatus": status})
            return
        except RuntimeError as e:
            last = e
            if "404" not in str(e) and "NOT_FOUND" not in str(e):
                raise
    if vers:
        raise RuntimeError(f"version status change: {last}")
    md["status"] = status
    _dtrest(conn)("PATCH", f"tooling/sobjects/DecisionTable/{dt}", {"Metadata": md})


def _wait(fn, ok, timeout=180, step=4):
    import time
    end, last = time.time() + timeout, None
    while True:
        last = fn()
        if ok(last) or time.time() > end:
            return last
        time.sleep(step)


def create_table(conn, spec: dict, recipe_id: str | None) -> dict:
    """Create, fill, activate and register one CSV decision table. Returns {id, steps done, error}."""
    import base64
    out = {"api": spec["api"], "rows": len(spec["rows"]), "done": [],
           "api_version": conn.latest_version() if hasattr(conn, "latest_version") else None}
    try:
        import re
        body, out["dropped"] = table_metadata(spec), []
        for _ in range(6):  # older API versions refuse newer table properties: drop them and say so
            try:
                r = _dtrest(conn)("POST", "tooling/sobjects/DecisionTable", body)
                break
            except RuntimeError as e:
                m = re.search(r"Property '(\w+)' not valid", str(e))
                if not m or m.group(1) not in body["Metadata"]:
                    raise
                body["Metadata"].pop(m.group(1))
                out["dropped"].append(m.group(1))
        out["id"] = dt = (r or {}).get("id")
        out["done"].append("created")
        cv = conn.create("ContentVersion", [{"Title": spec["api"], "PathOnClient": f"{spec['api']}.csv",
                                            "VersionData": base64.b64encode(table_csv(spec).encode()).decode()}])[0]
        if not cv.get("success"):
            raise RuntimeError(f"file: {_errors(cv)}")
        rec = _tooling_dt(conn, dt)
        vers = [v.get("versionNumber") for v in (rec.get("Metadata") or {}).get("decisionTableFileImportVersions") or []]
        _dtrest(conn)("POST", f"{DT_PATH}/{dt}/file?versionNumber={(vers or [1])[-1]}", {"fileId": cv["id"]})
        rec = _wait(lambda: _tooling_dt(conn, dt), lambda x: (x.get("Metadata") or {}).get("uploadStatus") in
                    ("Completed", "CompletedWithErrors", "Failed"))
        st = (rec.get("Metadata") or {}).get("uploadStatus")
        out["upload"] = st
        out["versions"] = [(v.get("versionNumber"), v.get("versionStatus"))
                           for v in (rec.get("Metadata") or {}).get("decisionTableFileImportVersions") or []]
        if st != "Completed":
            raise RuntimeError(f"row upload ended {st} (rows the table could not read are dropped silently)")
        out["done"].append("rows loaded")
        _set_table_status(conn, dt, "Active")
        rec = _wait(lambda: _tooling_dt(conn, dt), lambda x: (x.get("Status") or (x.get("Metadata") or {})
                                                               .get("status")) == "Active")
        out["status"] = rec.get("Status") or (rec.get("Metadata") or {}).get("status")
        if out["status"] != "Active":
            raise RuntimeError(f"activation did not finish (status {out['status']})")
        out["done"].append("active")
        if recipe_id:
            m = conn.create("PricingRecipeTableMapping", [{"PricingRecipeId": recipe_id, "LookupTableId": dt,
                                                           "PricingComponentType": "PriceAdjustmentMatrix"}])[0]
            if not m.get("success"):
                raise RuntimeError(f"recipe mapping: {_errors(m)}")
            out["done"].append("on the pricing recipe")
    except (RuntimeError, IndexError, KeyError) as e:
        out["error"] = str(e)[:800]
    return out


def lookup_steps(spec: dict, it: dict, n: int, tags: dict, dt_id: str) -> tuple[list[dict], list[dict], str]:
    """A list group (the rule's conditions) + a Price Adjustment Matrix step reading the table."""
    base, why = build_rule_steps({**it, "actions": []}, n, tags, allow_empty=True)
    if why:
        return [], [], why
    group = base[0]["name"]
    kt, kv = f"Constant_AdjustmentType_{spec['api']}_PAM", f"Constant_AdjustmentValue_{spec['api']}_PAM"
    variables = [{"collection": False, "dataType": "Text", "decimalPlaces": 2, "description": nm, "input": False,
                  "name": nm, "output": False, "type": "Constant", "value": val}
                 for nm, val in ((kt, "AdjustmentType"), (kv, "AdjustmentValue"))]
    p = [{"input": True, "name": "LookUpName", "output": False, "type": "Literal", "value": spec["label"]},
         {"input": True, "name": "LookUpApiName", "output": False, "type": "Literal", "value": spec["api"]},
         {"input": True, "name": "LookUpId", "output": False, "type": "Literal", "value": dt_id}]
    p += [{"input": True, "name": c["name"], "output": False, "type": "Parameter", "value": c["tag"]}
          for c in spec["inputs"]]
    p += [{"input": True, "name": "AdjustmentTypeField", "output": False, "type": "Parameter", "value": kt},
          {"input": True, "name": "AdjustmentValueField", "output": False, "type": "Parameter", "value": kv},
          {"input": True, "name": "Quantity", "output": False, "type": "Parameter", "value": "LineItemQuantity"},
          {"input": True, "name": "InputUnitPrice", "output": False, "type": "Parameter", "value": "NetUnitPrice"},
          {"input": True, "name": "IsOutputResolutionEnabled", "output": False, "type": "Literal", "value": "false"},
          {"input": True, "name": "IsContractEnabled", "output": False, "type": "Literal", "value": "false"},
          {"input": True, "name": "HideWaterfall", "output": False, "type": "Literal", "value": "false"},
          {"input": True, "name": "IsRealTime", "output": False, "type": "Literal", "value": "false"},
          {"input": True, "name": "sectionCount", "output": False, "type": "Literal", "value": "0"},
          {"input": True, "name": "selectedFunction", "output": False, "type": "Literal", "value": "Get"},
          {"input": False, "name": "NetUnitPrice", "output": True, "type": "Parameter", "value": "NetUnitPrice"}]
    if spec.get("mode", "discount") == "discount":
        p.insert(-1, {"input": False, "name": spec["result"], "output": True, "type": "Parameter",
                      "value": spec["result_tag"]})
    seq = len(base)
    step = {**{k: v for k, v in base[-1].items() if k in ("failedMessageTokenMappings", "hasNestedExplainability",
                                                           "noResultMessageTokenMappings", "passedMessageTokenMappings",
                                                           "resultIncluded", "shouldExposeConditionDetails",
                                                           "shouldExposeExecPathMsgOnly", "shouldShowExplExternally")},
            "name": f"{group}Lookup", "parentStep": group, "sequenceNumber": seq, "stepType": "BusinessKnowledgeModel",
            "actionType": "PriceAdjustmentMatrix", "description": "Price Adjustment Matrix",
            "customElement": {"parameters": p}}
    return base + [step], variables, ""


def rollback_tables(conn) -> dict:
    deleted, errors = 0, []
    try:
        recs = (conn.rest("GET", "tooling/query?q=" + quote(
            f"SELECT Id, DeveloperName FROM DecisionTable WHERE DeveloperName LIKE '{DT_PREFIX}%'")) or {}).get("records", [])
    except RuntimeError as e:
        return {"deleted": 0, "errors": [{"object": "DecisionTable", "error": str(e)[:300]}]}
    ids = {r["Id"] for r in recs}
    if ids:
        maps = [m for m in _q(conn, "PricingRecipeTableMapping", ["Id", "LookupTableId"]) or []
                if (m.get("LookupTableId") or "")[:15] in {i[:15] for i in ids}]
        if maps:
            conn.delete([m["Id"] for m in maps])
    for r in recs:
        try:
            if (_tooling_dt(conn, r["Id"]).get("Metadata") or {}).get("status") in ("Active",
                                                                                   "ActivationInProgress"):
                _set_table_status(conn, r["Id"], "Inactive")
            _dtrest(conn)("DELETE", f"tooling/sobjects/DecisionTable/{r['Id']}")
            deleted += 1
        except RuntimeError as e:
            errors.append({"object": "DecisionTable", "id": r["Id"], "error": str(e)[:400]})
    docs = [c.get("ContentDocumentId") for c in _q(conn, "ContentVersion", ["Id", "Title", "ContentDocumentId"],
                                                    f"Title LIKE '{DT_PREFIX}%'") or []
            if (c.get("Title") or "").startswith(DT_PREFIX) and c.get("ContentDocumentId")]
    if docs:
        conn.delete(sorted(set(docs)))
    return {"deleted": deleted, "errors": errors}


# ------------------------------------------------------------------ Revenue Settings (quotes use the copy)
def _browser_ok(conn) -> bool:
    if not hasattr(conn, "session_for_browser"):
        return False
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return True


def revenue_settings(conn, run_dir: Path, to: str | None) -> dict:
    """to: "copy" (quotes use the copy), "base" (back to the org's own procedure) or None (read only)."""
    res = {"action": f"revenue settings {to or 'read'}", "at": _now(), "errors": []}
    procs = procedures(conn)
    copy = next((p for p in procs if p["ours"]), None)
    base = next((p for p in procs if not p["ours"] and p["active_version"]), None)
    res["copy"], res["base"] = copy and copy.get("Name"), base and base.get("Name")
    if to == "copy" and not (copy and copy["active_version"]):
        res["errors"].append("the procedure copy is missing or inactive: run pricing apply and activate first")
        return _rs_save(run_dir, res)
    if to == "base" and not base:
        res["errors"].append("no active procedure of the org's own to switch back to")
        return _rs_save(run_dir, res)
    if not _browser_ok(conn):
        res["errors"].append("Revenue Settings has no API: this needs a Salesforce org and Playwright with Chromium")
        return _rs_save(run_dir, res)
    from . import revenue_settings as rs
    label = {"copy": res["copy"], "base": res["base"]}.get(to)
    r = rs.read_or_set(conn, label, run_dir, fallback=res["base"] if to == "copy" else None)
    res.update(r)
    return _rs_save(run_dir, res)


# ------------------------------------------------------------------ Price Revision (renewal uplift) check

def _rs_save(run_dir: Path, res: dict) -> dict:
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / "revenue_settings.json").write_text(json.dumps(res, indent=1))
    return res

def _revision_steps(conn, set_id: str) -> tuple[list[dict], list[dict]]:
    d = conn.rest("GET", f"{ES_PATH}/{set_id}")
    v = next((x for x in d.get("versions", []) if x.get("enabled")), (d.get("versions") or [{}])[0])
    return [s for s in v.get("steps") or [] if s.get("actionType") == "PriceRevision"], v.get("steps") or []


def revision_check(conn, run_dir: Path) -> dict:
    """Read-only: compare the Price Revision steps of the org's procedure and the copy (parameters, lookup table
    and its input columns, the group filter that decides which lines they run on)."""
    res = {"action": "revision check", "at": _now(), "steps": [], "errors": []}
    procs = procedures(conn)
    copy = next((p for p in procs if p["ours"]), None)
    base = next((p for p in procs if not p["ours"] and p["active_version"]), None)
    if not copy or not base:
        res["errors"].append("no procedure copy or no base procedure")
        return res
    try:
        b_steps, b_all = _revision_steps(conn, base["Id"])
        c_steps, _ = _revision_steps(conn, copy["Id"])
    except RuntimeError as e:
        res["errors"].append(str(e)[:500])
        return res
    c_by = {s["name"]: s for s in c_steps}
    for s in b_steps:
        bp = {p["name"]: p for p in (s.get("customElement") or {}).get("parameters", [])}
        c = c_by.get(s["name"])
        cp = {p["name"]: p for p in ((c or {}).get("customElement") or {}).get("parameters", [])}
        lid = (bp.get("LookUpId") or {}).get("value")
        cols, table = [], {}
        if lid:
            cols = [x for x in _q(conn, "DecisionTableParameter", ["DecisionTableId", "FieldName", "Usage", "Operator",
                                                                    "DataType", "IsRequired"],
                                  f"DecisionTableId = '{lid}'") or [] if x.get("DecisionTableId") == lid]
            table = (_q(conn, "DecisionTable", ["Id", "DeveloperName", "Status", "SourceObject"], f"Id = '{lid}'")
                     or [{}])[0]
        parent = next((g for g in b_all if g.get("name") == s.get("parentStep")), {})
        cond = parent.get("conditionLogic") or parent.get("condition") or parent.get("conditions")
        res["steps"].append({
            "step": s["name"], "in_copy": bool(c), "group": s.get("parentStep"),
            "group_condition": json.dumps(cond)[:800] if cond else None,
            "base_params": {k: f"{p.get('type')}:{p.get('value')}" for k, p in bp.items()},
            "missing_in_copy": sorted(set(bp) - set(cp)),
            "changed_in_copy": sorted(k for k in set(bp) & set(cp) if bp[k].get("value") != cp[k].get("value")),
            "lookup": {"id": lid, "id_set": bool(lid), "name": (bp.get("LookUpApiName") or {}).get("value"),
                       "found": bool(table), "status": table.get("Status"), "source": table.get("SourceObject"),
                       "inputs": [f"{x.get('FieldName')}({x.get('Operator') or ''}"
                                  f"{', required' if x.get('IsRequired') else ''})"
                                  for x in cols if (x.get("Usage") or "").lower() == "input"],
                       "outputs": [x.get("FieldName") for x in cols if (x.get("Usage") or "").lower() == "output"]},
        })
    for model in ("PriceRevisionPolicy", "IndexRate"):
        rows = _q(conn, model, ["Id"])
        res[f"{model}_rows"] = None if rows is None else len(rows)
    try:  # which tables the pricing recipes register (the org resolves lookup columns through them)
        recs = conn.rest("GET", "tooling/query?q=" + quote("SELECT Id, DeveloperName, IsActive FROM PricingRecipe"))
        maps = conn.rest("GET", "query?q=" + quote("SELECT PricingRecipeId, LookupTableId, PricingComponentType "
                                                   "FROM PricingRecipeTableMapping"))
        active = {r["Id"][:15] for r in (recs or {}).get("records", []) if r.get("IsActive")}
        lids = {(s["lookup"].get("id") or "")[:15] for s in res["steps"]}
        res["recipe_mappings"] = [{"type": m.get("PricingComponentType"), "active_recipe":
                                   (m.get("PricingRecipeId") or "")[:15] in active,
                                   "is_revision_table": (m.get("LookupTableId") or "")[:15] in lids}
                                  for m in (maps or {}).get("records", [])]
    except RuntimeError as e:
        res["errors"].append(f"recipes: {e}"[:300])
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / "revision_check.json").write_text(json.dumps(res, indent=1))
    return res


LOOKUP_FIRST = ("LookUpName", "LookUpApiName", "LookUpId")


def lookup_params_first(body: dict) -> list[str]:
    """Put a lookup step's table parameters before its other parameters. The org reads the table's input columns
    from LookUpId; column parameters listed before it (as the org's own GET returns them) were refused at create
    with "<column> isn't a valid variable name"."""
    hit = []
    for s in body["versions"][0]["steps"]:
        ps = (s.get("customElement") or {}).get("parameters")
        if ps and any(p.get("name") == "LookUpId" for p in ps):
            first = [p for n in LOOKUP_FIRST for p in ps if p.get("name") == n]
            rest = [p for p in ps if p.get("name") not in LOOKUP_FIRST]
            if ps[:len(first)] != first:
                s["customElement"]["parameters"] = first + rest
                hit.append(s["name"])
    return hit


def revision_probe(conn, run_dir: Path) -> dict:
    """Create a throwaway copy of the org's procedure (no rules, inactive, never selectable by quotes), with lookup
    parameters first, to see whether the org keeps the renewal step's lookup inputs; then delete it."""
    res = {"action": "revision probe", "at": _now(), "errors": []}
    base = next((p for p in procedures(conn) if not p["ours"] and p["active_version"]), None)
    if not base:
        res["errors"].append("no base procedure")
        return res
    body, _ = copy_payload(conn.rest("GET", f"{ES_PATH}/{base['Id']}"), [])
    body.update(apiName="CPQ2RCA_Probe", name="CPQ2RCA Probe", description="cpq2rca-probe: deleted after the check")
    body["versions"][0].update(apiName="CPQ2RCA_Probe_V1", name="CPQ2RCA Probe V1")
    res["reordered"] = lookup_params_first(body)
    want = {s["name"]: {p["name"] for p in s["customElement"]["parameters"]}
            for s in body["versions"][0]["steps"] if s.get("actionType") == "PriceRevision"}
    new_id = None
    try:
        r = conn.rest("POST", ES_PATH, body)
        new_id = (r or {}).get("id")
        res["accepted"] = True
        steps, _ = _revision_steps(conn, new_id)
        res["kept"] = {s["name"]: sorted(want.get(s["name"], set())
                                         - {p["name"] for p in s["customElement"]["parameters"]}) == []
                       for s in steps}
    except RuntimeError as e:
        res["accepted"] = False
        res["error"] = str(e)[:600]
    finally:
        if new_id:
            try:
                conn.rest("DELETE", f"{ES_PATH}/{new_id}")
                res["deleted"] = True
            except RuntimeError as e:
                res["errors"].append(f"DELETE THE PROBE BY HAND (CPQ2RCA_Probe): {e}"[:400])
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / "revision_probe.json").write_text(json.dumps(res, indent=1))
    return res


# ------------------------------------------------------------------ context definition check (read-only)
CTX_OBJECTS = {  # object -> fields wanted (those the org does not have are left out and reported)
    "ContextMapping": ["Id", "Title", "ContextDefinitionVersionId", "IsDefault"],
    "ContextNodeMapping": ["Id", "ContextMappingId", "ContextNodeId", "Object"],
    "ContextAttributeMapping": ["Id", "ContextNodeMappingId", "ContextAttributeId", "ContextInputAttributeName"],
    "ContextAttrHydrationDetail": ["Id", "ContextAttributeMappingId", "QueryAttribute", "ObjectName",
                                   "ParentHydrationDetailId"],
    "ContextNode": ["Id", "Title", "ContextDefinitionVersionId"],
    "ContextAttribute": ["Id", "Title", "ContextNodeId", "DataType", "FieldType"],
    "ContextTag": ["Id", "Title", "ContextAttributeId"],
}
OBJ_KIND = {"quote": "Quote", "sbqq__quote__c": "Quote", "quote line": "QuoteLineItem",
            "sbqq__quoteline__c": "QuoteLineItem"}


def _nm(r: dict) -> str:
    return r.get("Title") or r.get("DeveloperName") or r.get("Name") or ""


def rule_fields(ds, run_dir: Path) -> list[dict]:
    """CPQ fields the price rules read or write: {field, object (Quote / QuoteLineItem / None), rules, use}."""
    import re
    seen: dict = {}

    def add(field, obj, rule, use):
        if not field:
            return
        base = field.split(".")[-1]
        if "__r." in field and obj is None:
            obj = "Quote" if field.lower().startswith("sbqq__quote__r.") else None
        k = (base, obj)
        e = seen.setdefault(k, {"field": base, "object": obj, "rules": set(), "use": set()})
        e["rules"].add(rule)
        e["use"].add(use)
    for i, it in enumerate(translate(ds)["rules"], 1):
        if it["status"] == "Not migrated":
            continue
        label = f"rule {i}"
        for c in it["conds"]:
            add(_field(c["field"]), OBJ_KIND.get((c.get("object") or "").lower(), None), label, "condition")
        for a in it["actions"]:
            add(_field(a["field"]), OBJ_KIND.get((a.get("object") or "").lower(), "QuoteLineItem"), label, "sets")
            for tok in re.findall(r"[A-Za-z_][\w.]*__[cr]\w*|[A-Za-z_][\w.]*__c", re.sub(r"'[^']*'", "", a.get("formula")
                                                                                         or "")):
                add(tok, None, label, "formula")
        for tf, _lf, _op in (it.get("lookup") or {}).get("cols", []):
            add(_field(tf), None, label, "lookup input")
    return [{**e, "rules": sorted(e["rules"]), "use": sorted(e["use"])} for e in seen.values()]


def context_check(conn, ds, run_dir: Path) -> dict:
    """Read-only: for each CPQ field the price rules use, the tag the tool picks and why, whether the pricing
    context has it, which Quote / QuoteLineItem field fills it on a real quote, and whether the CPQ field exists
    in the Revenue Cloud org."""
    res = {"action": "context check", "at": _now(), "fields": [], "errors": [], "missing_fields": {}}
    procs = procedures(conn)
    proc = next((p for p in procs if p["ours"]), None) or next((p for p in procs if p["active_version"]), None)
    if not proc:
        res["errors"].append("no pricing procedure")
        return res
    try:
        d = conn.rest("GET", f"{ES_PATH}/{proc['Id']}")
        cref = (d.get("contextDefinitions") or [{}])[0]
        cdef = conn.rest("GET", f"connect/context-definitions/{cref.get('id')}")
    except RuntimeError as e:
        res["errors"].append(f"read context: {e}"[:400])
        return res
    res["procedure"], res["context"] = proc["ApiName"], cref.get("name")
    res["context_info"] = {k: cdef.get(k) for k in ("developerName", "baseReference", "contextDefinitionType",
                                                     "isActive", "isExtended", "customizationType") if k in cdef}
    nodes_attrs = _context_summary(cdef)["nodes"]
    rows = {}
    for obj, fields in CTX_OBJECTS.items():
        try:
            have = conn.describe_fields(obj)
        except Exception as e:  # noqa: BLE001 - not queryable here
            res["errors"].append(f"{obj}: {str(e)[:150]}")
            rows[obj] = []
            continue
        res["missing_fields"][obj] = [f for f in fields if f not in have]
        res.setdefault("available", {})[obj] = sorted(
            f for f in have if f not in ("Id", "IsDeleted", "CreatedDate", "CreatedById", "LastModifiedDate",
                                         "LastModifiedById", "SystemModstamp", "LastViewedDate",
                                         "LastReferencedDate"))
        rows[obj] = conn.query_all(obj, [f for f in fields if f in have]) or []
    vers = {r.get("ContextDefinitionVersionId") for r in rows["ContextNode"]}
    # the version(s) of this definition: nodes whose names are this context's nodes
    names = set(nodes_attrs)
    our_nodes = {r["Id"]: r for r in rows["ContextNode"] if _nm(r) in names}
    vers = {r.get("ContextDefinitionVersionId") for r in our_nodes.values()} - {None}
    maps = [m for m in rows["ContextMapping"] if m.get("ContextDefinitionVersionId") in vers or not vers]
    qmap = next((m for m in maps if _nm(m) == "QuoteEntitiesMapping"), None)
    res["mappings"] = sorted({_nm(m) for m in maps})
    attrs = {a["Id"]: a for a in rows["ContextAttribute"] if a.get("ContextNodeId") in our_nodes}
    tags_by_attr = defaultdict(list)
    for t in rows["ContextTag"]:
        if t.get("ContextAttributeId") in attrs:
            tags_by_attr[t["ContextAttributeId"]].append(_nm(t))
    tag_attr = {tg: aid for aid, ts in tags_by_attr.items() for tg in ts}
    nmaps = {m["Id"]: m for m in rows["ContextNodeMapping"] if qmap and m.get("ContextMappingId") == qmap["Id"]}
    hyd = defaultdict(list)
    hyd_by_id = {h["Id"]: h for h in rows["ContextAttrHydrationDetail"]}
    for h in rows["ContextAttrHydrationDetail"]:
        hyd[h.get("ContextAttributeMappingId")].append(h)

    def chain(h):  # parent hops first: Quote.AccountId > Account.NumberOfEmployees
        out_, seen_ = [], set()
        while h and h["Id"] not in seen_:
            seen_.add(h["Id"])
            out_.insert(0, f"{h.get('ObjectName') or '?'}.{h.get('QueryAttribute')}")
            h = hyd_by_id.get(h.get("ParentHydrationDetailId"))
        return " > ".join(out_)
    bound = {}  # attribute id -> "Object.Field"
    for am in rows["ContextAttributeMapping"]:
        nm_ = nmaps.get(am.get("ContextNodeMappingId"))
        if not nm_:
            continue
        sobj = nm_.get("Object") or "?"
        hs = hyd.get(am["Id"]) or []
        leaves = [h for h in hs if not any(x.get("ParentHydrationDetailId") == h["Id"] for x in hs)]
        bound[am.get("ContextAttributeId")] = ", ".join(chain(h) for h in leaves) or f"{sobj} (no field)"
    res["counts"] = {"nodes": len(our_nodes), "attributes": len(attrs), "tags": len(tag_attr),
                     "quote_node_mappings": len(nmaps), "bound_attributes": len(bound),
                     "versions": len(vers)}
    tags = _tag_map(run_dir)
    tag_file = set(json.loads((Path(run_dir) / "pricing" / "tag_map.json").read_text())) \
        if (Path(run_dir) / "pricing" / "tag_map.json").exists() else set()
    ctx_norm = _context_tags(nodes_attrs)
    norm_tags = {_norm(t): t for t in tag_attr}
    rca_fields = {}
    for o in ("Quote", "QuoteLineItem"):
        try:
            rca_fields[o] = conn.describe_fields(o)
        except Exception:  # noqa: BLE001
            rca_fields[o] = set()
    added = set(json.loads((Path(run_dir) / "pricing" / "context_tags.json").read_text())) \
        if (Path(run_dir) / "pricing" / "context_tags.json").exists() else set()
    tags = {**_custom_tags(ctx_norm, ds), **tags}
    merged: dict = {}
    for f in rule_fields(ds, run_dir):  # one row per field (a field can be a condition and a lookup input)
        m = merged.setdefault(f["field"], {**f, "use": [], "rules": []})
        m["object"] = m["object"] or f["object"]
        m["use"] = sorted(set(m["use"]) | set(f["use"]))
        m["rules"] = sorted(set(m["rules"]) | set(f["rules"]))
    for f in merged.values():
        fld, how = f["field"], None
        tag = tags.get(fld)
        if tag:
            how = ("tag_map.json" if fld in tag_file else
                   "added by this tool" if fld in added or (fld.endswith("__c") and tag == fld) else "built-in")
        elif _norm(fld) in norm_tags:
            tag, how = norm_tags[_norm(fld)], "name match (tag)"
        elif _norm(fld) in ctx_norm:
            tag, how = ctx_norm[_norm(fld)][0], "name match (attribute)"
        aid = tag_attr.get(tag)
        if not aid and tag:  # an attribute name, not a tag name
            aid = next((i for i, a in attrs.items() if _nm(a) == tag), None)
        a = attrs.get(aid) or {}
        node = (our_nodes.get(a.get("ContextNodeId")) or {})
        exists = [o for o in ("Quote", "QuoteLineItem") if fld in rca_fields[o] and (f["object"] in (None, o))]
        res["fields"].append({
            "cpq_field": fld, "cpq_object": f["object"], "use": f["use"], "rules": f["rules"],
            "tag": tag, "how": how, "on_context": bool(aid), "node": _nm(node) or None,
            "attribute": _nm(a) or None, "tags_on_attribute": tags_by_attr.get(aid, []),
            "filled_from": bound.get(aid), "field_in_rca": exists,
            "custom": fld.endswith("__c") and not fld.startswith("SBQQ__"),
        })
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / "context_check.json").write_text(json.dumps(res, indent=1, default=list))
    return res
