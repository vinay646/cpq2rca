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
bounds become upper - 1 (CPQ 1-100, 100-500, 500- -> Revenue Cloud 1-99, 100-499, 500-).
"""

from __future__ import annotations

import csv
import json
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
            lo = max(1, lo or 0)
            if hi is not None and isinstance(hi, int):
                hi -= 1
            elif hi is not None:
                notes.append(f"{t.get('Name')}: fractional upper bound {hi} kept (Revenue Cloud bounds are inclusive)")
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
    if hasattr(conn, "rest"):  # the pricing procedure copy with the price rules
        pr = apply_procedure(conn, ds, run_dir, target_label)
        ledger["procedure"] = {k: pr.get(k) for k in ("base", "inserted_before", "created", "added", "skipped",
                                                      "repairs")}
        ledger["errors"] += pr["errors"]
        if pr.get("created"):
            ledger["created"].append({"object": "PricingProcedure", "id": pr["created"]["id"], "source": COPY_API})
    ledger["created_counts"] = dict(Counter(c["object"] for c in ledger["created"]))
    stem = f"ledger-{ledger['at'].replace(':', '')}"
    n = 1
    while (out / f"{stem}.json").exists():
        stem, n = f"ledger-{ledger['at'].replace(':', '')}-{n}", n + 1
    (out / f"{stem}.json").write_text(json.dumps(ledger, indent=1))
    result = {k: ledger.get(k) for k in ("action", "at", "target", "errors", "schedules", "refreshed", "procedure")}
    result["created"] = ledger["created_counts"]
    (out / "last_result.json").write_text(json.dumps(result, indent=1))
    return result


def rollback(conn, run_dir: Path, target_label: str = "") -> dict:
    """Delete tiers on products the tool created, and schedules the tool created once empty."""
    deleted, errors = defaultdict(int), []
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
    result = {"action": "rollback", "at": _now(), "target": target_label, "deleted": dict(deleted), "errors": errors}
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


def build_rule_steps(it: dict, n: int, tags: dict) -> tuple[list[dict], str]:
    """One ListGroup (filter + formula) per price rule that sets a line discount or price. Returns (steps, reason)."""
    if it["status"] in ("Not migrated",) or it.get("element", "").startswith("Product configurator"):
        return [], "not a quote-pricing rule"
    acts = [a for a in it["actions"] if a["object"] in ("Quote Line", "") and not a["lookup"]]
    if not acts or len(acts) != len(it["actions"]):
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
    if not k:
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


def copy_payload(base: dict, rule_steps: list[dict]) -> tuple[dict, str]:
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
    steps, n = [], 0
    for it in tr["rules"]:
        if it["status"] == "Not migrated":
            continue
        n += 1
        st, why = build_rule_steps(it, n, tags)
        (res["added"] if st else res["skipped"]).append(
            {"rule": it["rule"], "step": st[0]["name"] if st else "", "reason": why,
             "formula": next((p["value"] for s in st for p in (s.get("customElement") or {}).get("parameters", [])
                              if p["name"].endswith("-input") and p["type"] == "Formula"), "")})
        steps += st
    try:
        d = conn.rest("GET", f"{ES_PATH}/{base['Id']}")
        body, anchor = copy_payload(d, steps)
        res["base"], res["inserted_before"] = base["ApiName"], anchor
        res["repairs"] = []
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
            conn.update("ExpressionSetVersion", [{"Id": v["Id"], "IsActive": on}])
        except RuntimeError as e:
            errs.append(str(e)[:300])
    return "; ".join(errs)


def test_procedure(conn, ds, run_dir: Path) -> dict:
    """Price sample lines (one per added rule, two subscription terms) through the org's procedure and the copy.
    The copy is switched on only for the test (Salesforce refuses to price with an inactive procedure) and
    switched off again; quotes keep using the procedure set in Revenue Settings."""
    res = {"action": "test", "at": _now(), "lines": [], "errors": [], "notes": []}
    procs = procedures(conn)
    copy = next((p for p in procs if p["ours"]), None)
    base = next((p for p in procs if not p["ours"] and p["active_version"]), None)
    if not copy or not base:
        res["errors"].append("no procedure copy (run pricing apply first) or no active base procedure")
        return res
    tags = _tag_map(run_dir)
    rules = []
    for it in translate(ds)["rules"]:
        if it["status"] == "Not migrated":
            continue
        st, _ = build_rule_steps(it, len(rules) + 1, tags)
        if not st:
            continue
        crit = next((s["advancedCondition"]["criteria"] for s in st if s.get("advancedCondition")), [])
        code = next((c["value"].strip("'") for c in crit if c["sourceFieldName"] == "ItemProductCode"
                     and c["operator"] == "Equals"), None)
        form = next((p for s in st for p in (s.get("customElement") or {}).get("parameters", [])
                     if p["name"].endswith("-input") and p["type"] == "Formula"), None)
        out = next((p["value"] for s in st for p in (s.get("customElement") or {}).get("parameters", [])
                    if p["name"].endswith("-output")), None)
        rules.append({"code": code, "formula": form and form["value"], "out": out})
    prods = {p.get("ProductCode"): p for p in _q(conn, "Product2", ["Id", "ProductCode", "ExternalId"]) or []
             if (p.get("ExternalId") or "").startswith(MARK)}
    pbes = defaultdict(list)
    for e in (_q(conn, "PricebookEntry", ["Id", "Product2Id", "ProductSellingModelId", "UnitPrice", "IsActive",
                                          "Pricebook2Id", "CurrencyIsoCode"])
              or _q(conn, "PricebookEntry", ["Id", "Product2Id", "ProductSellingModelId", "UnitPrice", "IsActive",
                                             "Pricebook2Id"]) or []):
        if e.get("IsActive") and e.get("ProductSellingModelId"):
            pbes[e["Product2Id"]].append(e)
    psms = {m["Id"]: m for m in _q(conn, "ProductSellingModel", ["Id", "SellingModelType", "PricingTermUnit"]) or []}
    lines, meta = [], []
    for i, r in enumerate(rules, 1):
        p = prods.get(r["code"])
        e = p and (pbes.get(p["Id"]) or [None])[0]
        if not e:
            res["notes"].append(f"rule {i}: no loaded product with its product code and a selling-model price")
            continue
        m = psms.get(e["ProductSellingModelId"], {})
        for term in (12, 36):
            n = len(lines) + 1
            end = f"{2027 + term // 12}-01-01T00:00:00.000Z" if m.get("SellingModelType") != "OneTime" else None
            ln = {"businessObjectType": "QuoteLineItem", "Product": p["Id"], "ProductCode": r["code"],
                  "ProductSellingModel": e["ProductSellingModelId"], "PricebookEntry": e["Id"], "Quantity": 1,
                  "UnitPrice": e["UnitPrice"], "StartDate": "2027-01-01T00:00:00.000Z", "SubscriptionTerm": term,
                  "SubscriptionTermUnit": "Months", "SellingModelType": m.get("SellingModelType"),
                  "PricingTermUnit": m.get("PricingTermUnit") or "Months", "PeriodBoundary": "Anniversary",
                  "SalesTransactionItemSource": f"CPQ2RCA_TEST_{n}"}
            if end:
                ln["EndDate"] = end
            if e.get("CurrencyIsoCode"):
                ln["STICurrencyIsoCode"] = e["CurrencyIsoCode"]
            header = {"Pricebook": e.get("Pricebook2Id"), "CurrencyIsoCode": e.get("CurrencyIsoCode")}
            lines.append(ln)
            meta.append({"line": n, "rule": i, "term": term, "list": e["UnitPrice"],
                         "expected_discount": _eval_formula(r["formula"] or "", {"ItemSubscriptionTerm": term,
                                                                                  "LineItemQuantity": 1,
                                                                                  "ListPrice": e["UnitPrice"]})})
    if not lines:
        res["errors"].append("no sample lines could be built")
        return res
    try:
        d = conn.rest("GET", f"{ES_PATH}/{base['Id']}")
        ctx = (d.get("contextDefinitions") or [{}])[0].get("id")
        mapping = _find_mapping(conn.rest("GET", f"connect/context-definitions/{ctx}"))
    except RuntimeError as e:
        res["errors"].append(f"read context: {e}"[:500])
        return res
    if not mapping:
        res["errors"].append("QuoteEntitiesMapping not found on the pricing context")
        return res
    head = {k: v for k, v in header.items() if v}  # the price book the loaded prices are in (list price lookup)
    data = json.dumps({"SalesTransaction": {"businessObjectType": "Quote", **head, "SalesTransactionItem": lines}})

    def price(api):
        body = {"inputs": [{"contextDefinitionId": ctx, "contextMappingId": mapping, "pricingProcedureId": api,
                            "pricingData": data, "skipDiscovery": True, "isSkipWaterfall": True,
                            "persistContext": False, "useSessionScopedContext": False, "displayContext": False,
                            "taggedData": False}]}
        r = (conn.rest("POST", "actions/standard/runSalesforceHeadlessPricing", body) or [{}])[0]
        if not r.get("isSuccess", True):
            raise RuntimeError(json.dumps(r.get("errors"))[:800])
        ov = r.get("outputValues") or {}
        pr = ov.get("pricingResult")
        pr = json.loads(pr) if isinstance(pr, str) else pr
        errs = ov.get("pricingProcessErrors")
        return pr or {}, errs
    out = {}
    err = _set_enabled(conn, copy["Id"], True)
    if err:
        res["errors"].append(f"switch the copy on for the test: {err}")
    try:
        for label, api in (("base", base["ApiName"]), ("copy", copy["ApiName"])):
            try:
                out[label] = price(api)
            except RuntimeError as e:
                res["errors"].append(f"price with {label}: {e}"[:900])
    finally:
        err = _set_enabled(conn, copy["Id"], False)
        res["switched_off_again"] = not err
        if err:
            res["errors"].append(f"switch the copy off again: {err}")
    def keyed(pr):
        """line number (payload order) -> attribute values, matched on product + term, not on generated ids
        (a procedure returns only the tags it uses: the base one has no product code)"""
        codes, terms = _line_values(pr, "Product"), _line_values(pr, "SubscriptionTerm")
        want = {(ln["Product"], ln["SubscriptionTerm"]): i for i, ln in enumerate(lines, 1)}
        remap = {g: want.get((codes.get(g), _num(terms.get(g)) and int(_num(terms.get(g))))) for g in codes}
        return {a: {remap[g]: v for g, v in _line_values(pr, a).items() if remap.get(g)}
                for a in ("NetUnitPrice", "ListPrice", "Discount", "NetTotalPrice", "PriceWaterFall", "TotalPrice",
                          "Subtotal")}
    vals = {k: keyed(v[0]) for k, v in out.items()}
    # per result attribute (line 1): is it set, and does the copy differ from the base? (no values)
    res["fields"] = {}
    if "base" in out and "copy" in out and isinstance(out["copy"][0], dict):
        for a in sorted(out["copy"][0]):
            bv, cv = _line_values(out["base"][0], a).get(1), _line_values(out["copy"][0], a).get(1)
            if cv is None and bv is None:
                continue
            kind = "zero" if cv in (0, 0.0, "0") else ("set" if cv not in (None, "") else "empty")
            res["fields"][a] = kind + (" DIFFERS" if bv != cv else "")
    res["process_errors"] = {k: str(v[1])[:800] for k, v in out.items() if v[1] not in (None, "", "[]", [])}
    res["result_keys"] = {k: sorted(v[0].keys())[:30] if isinstance(v[0], dict) else type(v[0]).__name__
                          for k, v in out.items()}
    for mt in meta:
        n = mt["line"]
        b = vals.get("base", {}).get("NetUnitPrice", {}).get(n)
        c = vals.get("copy", {}).get("NetUnitPrice", {}).get(n)
        lp = vals.get("copy", {}).get("ListPrice", {}).get(n) or mt["list"]
        disc = vals.get("copy", {}).get("Discount", {}).get(n)
        x = mt["expected_discount"]
        verdict = "no result"
        # the original procedure prices the same line without the rule: the copy should be that less the discount
        if c is not None and b and x is not None:
            if abs(c - b * (1 - x / 100)) <= max(0.01, abs(b) * 1e-6):
                verdict = "match (discount read as percent)"
            elif abs(c - b * (1 - x)) <= max(0.01, abs(b) * 1e-6):
                verdict = "match (discount read as a fraction)"
            else:
                verdict = "mismatch"
        wf = vals.get("copy", {}).get("PriceWaterFall", {}).get(n)
        wf = json.loads(wf) if isinstance(wf, str) and wf.startswith(("[", "{")) else wf
        steps = []

        def walk(x):
            if isinstance(x, dict):
                nm = x.get("pricingElement") or x.get("elementName") or x.get("stepName") or x.get("name")
                if nm and isinstance(nm, str):
                    steps.append(nm + (" !" + str(x.get("errorMessage") or x.get("error"))[:120]
                                       if x.get("errorMessage") or x.get("error") else ""))
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
        walk(wf)
        shape = {"list": "none" if lp is None else ("zero" if not lp else "set"),
                 "base": "none" if b is None else ("zero" if not b else "set"),
                 "copy": "none" if c is None else ("zero" if not c else "set"),
                 "same": b == c, "waterfall": steps[:40]}
        res["lines"].append({**mt, "base_net": b, "copy_net": c, "list_used": lp, "copy_discount": disc, "shape": shape,
                             "discount_set": disc is not None and x is not None and abs(float(disc) - x) < 1e-9,
                             "verdict": verdict})
    out_dir = Path(run_dir) / "pricing"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "procedure_test.json").write_text(json.dumps({**res, "raw": {k: v[0] for k, v in out.items()}},
                                                            indent=1, default=str))
    return res
