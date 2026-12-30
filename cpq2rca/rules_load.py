"""CPQ product rules -> Revenue Cloud constraint models (CML), with create and rollback.

    cpq2rca rules plan     --out RUN --target sf:ALIAS   (read-only: translation + CML per bundle)
    cpq2rca rules apply    --out RUN --target sf:ALIAS   (creates and activates the constraint models)
    cpq2rca rules rollback --out RUN --target sf:ALIAS   (deactivates and deletes what the tool created)

One constraint model per CPQ bundle (Revenue Cloud evaluates constraint models inside a bundle).
The bundle is a CML type with one relation per component, matching the Product Related
Components the catalog load created; each product gets a Type association and each component a
Port association (the four records a bundle member needs).

Translated automatically:
  Option constraint, Exclusion      constraint(a[A] > 0 -> b[B] == 0, "...")
  Option constraint, Dependency     constraint(b[B] > 0 -> a[A] > 0, "...")
  Validation rule                   constraint(!(conditions), "<error message>")
  Alert rule                        message(conditions, "<message>", "Warning")
  Selection rule, Add / Enable & Add / Show & Add   require(conditions, rel[T] == <qty>)
  Selection rule, Remove / Disable & Remove / Hide & Remove   exclude(conditions, rel[T])
  Selection rule, Hide / Disable          rule(conditions, "hide"|"disable", "relation", rel, "type", T)
  Selection rule, Show / Enable (and the visibility part of Enable & Add / Show & Add)
                                          rule(!(conditions), "hide"|"disable", ...)
Conditions translated: option product code (equals / not equals), option quantity of that
product, and summary variables over component quantity filtered by one product (code or name):
Sum compares the quantity; Count is exact for "selected or not" tests (0 / 1), else manual.

Not translated (listed with the reason, to rebuild by hand): conditions on quote, quote line or
configuration-attribute fields (need context tags), filter rules, quote-scope rules not tied to a
bundle, show / hide / enable / disable without remove, rules whose product is not a component of
the bundle.

Creating follows the Salesforce Labs revenue-cloud-foundations recipe (cml_tool.py): ExpressionSet
(UsageType Constraint) -> context definition link -> ExpressionSetConstraintObj rows -> model text
on ExpressionSetDefinitionVersion.ConstraintModel -> activate through
/industries/constraints/{set}/versions/{version}. Every set the tool creates has Description
"cpq2rca:<CPQ bundle id>", which is what rollback looks for.
"""

from __future__ import annotations

import base64
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .connectors.base import ObjectNotFound

MARK = "cpq2rca:"
OPS = {"equals": "==", "not equals": "!=", "less than": "<", "less or equals": "<=", "greater than": ">",
       "greater or equals": ">="}
NEG = {"==": "!=", "!=": "==", "<": ">=", "<=": ">", ">": "<=", ">=": "<"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ident(s: str, upper=True) -> str:
    words = re.findall(r"[A-Za-z0-9]+", str(s or "x"))
    out = "".join(w[:1].upper() + w[1:] for w in words) if upper else "_".join(w.lower() for w in words)
    if not out or out[0].isdigit():
        out = ("P" if upper else "c_") + out
    return out


def _str(v) -> str:
    return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _num(v):
    try:
        f = float(v)
        return int(f) if f == int(f) else f
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ translation
class Bundle:
    """The CML names of one CPQ bundle: its type, and one relation per option."""

    def __init__(self, bundle: dict, options: list[dict], products: dict, used_types: dict, attrs=None,
                 cfg_attrs=None):
        self.cpq = bundle
        self.attrs = {a["field"].lower(): a for a in attrs or []}  # product attributes of this bundle
        self.cfg_attrs = cfg_attrs or {}  # CPQ configuration attribute id -> record
        self.types = used_types  # cpq product id -> type name (shared across models for stable names)
        self.type = self.type_of(bundle["Id"], products)
        self.rel = {}  # option id -> (relation, type, option)
        seen = set()
        for o in sorted(options, key=lambda o: o.get("SBQQ__Number__c") or 0):
            child = o.get("SBQQ__OptionalSKU__c")
            if child not in products:
                continue
            base = _ident(products[child].get("ProductCode") or products[child].get("Name"), upper=False)
            name, n = base, 2
            while name in seen:
                name, n = f"{base}_{n}", n + 1
            seen.add(name)
            self.rel[o["Id"]] = (name, self.type_of(child, products), o)
        self.by_code = defaultdict(list)
        for _oid, (r, t, o) in self.rel.items():
            self.by_code[(products[o["SBQQ__OptionalSKU__c"]].get("ProductCode") or "").lower()].append((r, t, o))
        self.by_product = defaultdict(list)
        for _oid, (r, t, o) in self.rel.items():
            self.by_product[o["SBQQ__OptionalSKU__c"]].append((r, t, o))
        self.by_name = defaultdict(list)  # product name, also "CODE Name" as CPQ's option name formula shows it
        for _oid, (r, t, o) in self.rel.items():
            p = products[o["SBQQ__OptionalSKU__c"]]
            for k in {(p.get("Name") or "").lower(), f"{p.get('ProductCode') or ''} {p.get('Name') or ''}".strip().lower()}:
                if k:
                    self.by_name[k].append((r, t, o))

    def type_of(self, pid, products) -> str:
        if pid not in self.types:
            p = products.get(pid, {})
            base = _ident(p.get("ProductCode") or p.get("Name") or pid)
            name, n = base, 2
            while name in self.types.values():
                name, n = f"{base}{n}", n + 1
            self.types[pid] = name
        return self.types[pid]


def _qty_expr(rels: list) -> str:
    parts = [f"{r}[{t}]" for r, t, _ in rels]
    return parts[0] if len(parts) == 1 else "(" + " + ".join(parts) + ")"


SV_QTY = {"SBQQ__Quantity__c", "Quantity"}
SV_BY = {"SBQQ__ProductCode__c": "by_code", "ProductCode": "by_code", "SBQQ__ProductName__c": "by_name",
         "Name": "by_name", "ProductName": "by_name"}


def _summary_condition(v: dict | None, op: str, val, b: Bundle) -> tuple[str | None, str]:
    """Summary variable over component quantity, filtered by one product (code or name):
    Sum  -> the quantity of that component;
    Count -> how many lines of it: exact for 0 / 1 tests (selected or not), else left for manual rebuild."""
    if not v:
        return None, "summary variable not extracted"
    name = v.get("Name") or "summary variable"
    fn = (v.get("SBQQ__AggregateFunction__c") or "").lower()
    by = SV_BY.get(v.get("SBQQ__FilterField__c") or "")
    if v.get("SBQQ__AggregateField__c") not in SV_QTY or not by \
            or (v.get("SBQQ__Operator__c") or "").lower() != "equals" or v.get("SBQQ__CombineWith__c"):
        return None, f"summary variable '{name}' aggregates something other than component quantity by product"
    rels = getattr(b, by).get(str(v.get("SBQQ__FilterValue__c") or "").strip().lower())
    n = _num(val)
    if not rels or n is None:
        return None, f"summary variable '{name}': product {v.get('SBQQ__FilterValue__c')} is not a component of " \
                     "this bundle"
    scope = v.get("SBQQ__TargetObject__c") or ""
    note = "" if scope == "Product Option" and (v.get("SBQQ__Scope__c") or "Quote") != "Quote" else \
        "CPQ counted the whole quote; the model counts this bundle"
    qty = _qty_expr(rels)
    if fn == "sum":
        return f"{qty} {op} {n}", note
    if fn != "count":
        return None, f"summary variable '{name}' uses {fn}"
    # count of matching lines: > 0 exactly when the component is selected (quantity > 0)
    selected, none = f"{qty} > 0", f"{qty} == 0"
    exact = {("==", 0): none, ("<=", 0): none, ("<", 1): none, ("!=", 0): selected, (">", 0): selected,
             (">=", 1): selected}
    if len(rels) == 1:
        exact.update({("==", 1): selected, ("!=", 1): none})
    expr = exact.get((op, n))
    if not expr:
        return None, f"summary variable '{name}' counts lines and is compared with {val}: rebuild by hand"
    return expr, note


def _condition(c: dict, b: Bundle, svars: dict, rule_conds: list) -> tuple[str | None, str]:
    """One CPQ error condition -> CML boolean expression, or (None, reason)."""
    obj, field = c.get("SBQQ__TestedObject__c") or "", c.get("SBQQ__TestedField__c") or ""
    op = OPS.get((c.get("SBQQ__Operator__c") or "").lower())
    if not op:
        return None, f"operator '{c.get('SBQQ__Operator__c')}'"
    if (c.get("SBQQ__FilterType__c") or "Value") != "Value":
        return None, "compares with a variable, not a value"
    val = c.get("SBQQ__FilterValue__c")
    if obj == "Product Option" and field == "SBQQ__ProductCode__c":
        rels = b.by_code.get(str(val or "").lower())
        if not rels:
            return None, f"product {val} is not a component of this bundle"
        if op not in ("==", "!="):
            return None, f"operator '{c.get('SBQQ__Operator__c')}' on a product code"
        return f"{_qty_expr(rels)} {'>' if op == '==' else '=='} 0", ""
    if obj == "Product Option" and field == "SBQQ__Quantity__c":
        codes = [x.get("SBQQ__FilterValue__c") for x in rule_conds if x.get("SBQQ__TestedField__c") ==
                 "SBQQ__ProductCode__c" and x.get("SBQQ__TestedObject__c") == "Product Option"
                 and (x.get("SBQQ__Operator__c") or "").lower() == "equals"]
        rels = [r for code in codes for r in b.by_code.get(str(code or "").lower(), [])]
        if not rels or _num(val) is None:
            return None, "option quantity without a product code condition"
        return f"{_qty_expr(rels)} {op} {_num(val)}", ""
    if obj == "Summary Variable" or c.get("SBQQ__TestedVariable__c"):
        return _summary_condition(svars.get(c.get("SBQQ__TestedVariable__c")), op, val, b)
    if obj == "Configuration Attributes" or c.get("SBQQ__TestedAttribute__c"):
        from .attributes import cml_value
        if not field and c.get("SBQQ__TestedAttribute__c"):
            field = (b.cfg_attrs.get(c["SBQQ__TestedAttribute__c"]) or {}).get("SBQQ__TargetField__c") or ""
        a = b.attrs.get(field.lower())
        if not a:
            return None, (f"configuration attribute {field or '(unknown)'} is not an attribute of this bundle "
                          "(see the catalog plan's notes)")
        lit = cml_value(a, val)
        if lit is None:
            return None, f"value '{val}' does not fit the {a['type'].lower()} attribute {a['dev']}"
        if a["type"] in ("Picklist", "Text", "Checkbox") and op not in ("==", "!="):
            return None, f"operator '{c.get('SBQQ__Operator__c')}' on a {a['type'].lower()} attribute"
        if a["type"] == "Picklist" and lit != '""' and a["values"] and str(val) not in [str(v) for v in a["values"]]:
            return None, f"value '{val}' is not one of the picklist values of {a['dev']}"
        return f"{a['dev']} {op} {lit}", ""
    return None, f"tests {obj or 'an unknown object'} field {field or '?'}: needs a context tag in Revenue Cloud"


def _combine(rule: dict, exprs: dict[int, str]) -> str | None:
    if not exprs:
        return "true"
    how = (rule.get("SBQQ__ConditionsMet__c") or "All").lower()
    if how == "custom":
        adv = rule.get("SBQQ__AdvancedCondition__c") or ""
        out = re.sub(r"\bAND\b", "&&", re.sub(r"\bOR\b", "||", re.sub(r"\bNOT\b", "!", adv, flags=re.I), flags=re.I),
                     flags=re.I)
        missing = []

        def sub(m):
            i = int(m.group(0))
            if i not in exprs:
                missing.append(i)
                return "true"
            return f"({exprs[i]})"
        out = re.sub(r"\d+", sub, out)
        return None if missing else out
    joiner = " || " if how == "any" else " && "
    parts = [f"({e})" if len(exprs) > 1 else e for _, e in sorted(exprs.items())]
    return joiner.join(parts)


def translate_rule(rule: dict, conds: list, actions: list, b: Bundle, svars: dict) -> dict:
    kind = rule.get("SBQQ__Type__c") or ""
    res = {"source": f"Product rule {rule.get('Name')}", "kind": kind, "cml": [], "status": "", "notes": []}
    if kind == "Filter":
        res.update(status="Manual", notes=["Filter rules have no constraint-model equivalent: use catalog "
                                           "filtering or product qualification rules"])
        return res
    exprs, failed = {}, []
    for c in conds:
        e, note = _condition(c, b, svars, conds)
        if e is None:
            failed.append(note)
        else:
            exprs[int(c.get("SBQQ__Index__c") or len(exprs) + 1)] = e
            if note:
                res["notes"].append(note)
    how = (rule.get("SBQQ__ConditionsMet__c") or "All").lower()
    if failed and how != "any":
        res.update(status="Manual", notes=failed)
        return res
    if failed:
        res["notes"] += [f"condition left out: {f}" for f in failed]
    cond = _combine(rule, exprs)
    if cond is None:
        res.update(status="Manual", notes=failed or ["advanced condition refers to conditions that could not be "
                                                     "translated"])
        return res
    msg = rule.get("SBQQ__ErrorMessage__c") or rule.get("Name") or ""
    if kind == "Validation":
        if cond == "true":
            res.update(status="Manual", notes=["validation without conditions"])
            return res
        res["cml"].append(f"constraint(!({cond}), {_str(msg)});")
    elif kind == "Alert":
        res["cml"].append(f"message({cond}, {_str(msg)}, \"Warning\");")
    elif kind == "Selection":
        for a in actions:
            t = (a.get("SBQQ__Type__c") or "").lower()
            rels = b.by_product.get(a.get("SBQQ__Product__c")) or []
            if not rels:
                res["notes"].append(f"action '{a.get('SBQQ__Type__c')}': its product is not a component of this "
                                    "bundle" if a.get("SBQQ__Product__c") else
                                    f"action '{a.get('SBQQ__Type__c')}' has no product (uses a filter or lookup)")
                continue
            r, ty, o = rels[0]
            neg = "false" if cond == "true" else f"!({cond})"

            def vis(when, how):  # [Dev guide: cml-hide-disable-rule]
                res["cml"].append(f'rule({when}, "{how}", "relation", "{r}", "type", "{ty}");')
            if t in ("add", "enable & add", "show & add"):
                q = _num(o.get("SBQQ__Quantity__c")) or 1
                res["cml"].append(f"require({cond}, {r}[{ty}] == {q}, {_str(rule.get('Name') or '')});")
                if t == "enable & add":
                    vis(neg, "disable")
                elif t == "show & add":
                    vis(neg, "hide")
            elif t in ("hide", "disable"):
                vis(cond, t)
            elif t in ("show", "enable"):
                vis(neg, "hide" if t == "show" else "disable")
            elif t in ("remove", "disable & remove", "hide & remove"):
                res["cml"].append(f"exclude({cond}, {r}[{ty}]);")
                if f"{r}[{ty}]" in cond:
                    res["notes"].append(f"the rule removes {ty}, the product its condition tests: in Revenue Cloud "
                                        f"this means {ty} can never be chosen in this bundle - check that is intended")
            else:
                res["notes"].append(f"action '{a.get('SBQQ__Type__c')}' has no constraint-model equivalent")
    else:
        res.update(status="Manual", notes=[f"rule type '{kind}'"])
        return res
    res["status"] = "Translated" if res["cml"] and not res["notes"] else ("Partly" if res["cml"] else "Manual")
    return res


def translate(ds) -> dict:
    products = {p["Id"]: p for p in ds.get("Product2") if p.get("IsActive") is not False}
    options = ds.get("SBQQ__ProductOption__c")
    by_bundle = defaultdict(list)
    for o in options:
        by_bundle[o.get("SBQQ__ConfiguredSKU__c")].append(o)
    rules = {r["Id"]: r for r in ds.get("SBQQ__ProductRule__c") if r.get("SBQQ__Active__c") is not False}
    conds, acts = defaultdict(list), defaultdict(list)
    for c in ds.get("SBQQ__ErrorCondition__c"):
        conds[c.get("SBQQ__Rule__c")].append(c)
    for a in ds.get("SBQQ__ProductAction__c"):
        acts[a.get("SBQQ__Rule__c")].append(a)
    svars = {v["Id"]: v for v in ds.get("SBQQ__SummaryVariable__c")}
    links = defaultdict(set)  # rule -> bundles
    for cr in ds.get("SBQQ__ConfigurationRule__c"):
        if cr.get("SBQQ__Active__c") is not False:
            links[cr.get("SBQQ__ProductRule__c")].add(cr.get("SBQQ__Product__c"))
    from . import attributes
    ap = attributes.plan(ds)
    cfg_attrs = {a["Id"]: a for a in ds.get("SBQQ__ConfigurationAttribute__c")}
    types: dict = {}
    models, unplaced, built = [], [], {}
    for bid in sorted(by_bundle, key=lambda i: (products.get(i) or {}).get("ProductCode") or ""):
        if bid not in products:
            continue
        b = Bundle(products[bid], by_bundle[bid], products, types, ap["by_bundle"].get(bid), cfg_attrs)
        items = []
        for oc in ds.get("SBQQ__OptionConstraint__c"):
            if oc.get("SBQQ__ConfiguredSKU__c") != bid or oc.get("SBQQ__Active__c") is False:
                continue
            a, c = b.rel.get(oc.get("SBQQ__ConstrainingOption__c")), b.rel.get(oc.get("SBQQ__ConstrainedOption__c"))
            it = {"source": f"Option constraint {oc.get('Name')}", "kind": oc.get("SBQQ__Type__c"), "cml": [],
                  "notes": [], "status": "Translated"}
            if not a or not c:
                it.update(status="Manual", notes=["an option's product is inactive or missing"])
            elif oc.get("SBQQ__Type__c") == "Exclusion":
                it["cml"].append(f"constraint({a[0]}[{a[1]}] > 0 -> {c[0]}[{c[1]}] == 0, "
                                 f"{_str(oc.get('Name') + ': cannot be selected together')});")
            else:
                it["cml"].append(f"constraint({c[0]}[{c[1]}] > 0 -> {a[0]}[{a[1]}] > 0, "
                                 f"{_str(oc.get('Name') + ': needs the other option selected')});")
            items.append(it)
        for rid, r in rules.items():
            if bid in links.get(rid, set()):
                items.append(translate_rule(r, sorted(conds[rid], key=lambda c: c.get("SBQQ__Index__c") or 0),
                                            acts[rid], b, svars))
        models.append({"bundle_id": bid, "bundle": products[bid].get("ProductCode") or products[bid].get("Name"),
                       "bundle_name": products[bid].get("Name"), "api_name": "CPQ_" + _ident(products[bid].get(
                           "ProductCode") or products[bid].get("Name")), "type": b.type,
                       "relations": [{"option_id": oid, "relation": r, "type": t, "product_id": o["SBQQ__OptionalSKU__c"],
                                      "sequence": int(o.get("SBQQ__Number__c") or 0)} for oid, (r, t, o) in b.rel.items()],
                       "items": items, "cml": _model_text([(b, items)])})
        built[bid] = (b, items)
    placed = {rid for rid, bs in links.items() if bs & {m["bundle_id"] for m in models}}
    for rid, r in rules.items():
        if rid not in placed:
            why = ("Quote-scope rule: Revenue Cloud needs a virtual quote root model for cross-bundle rules"
                   if (r.get("SBQQ__Scope__c") or "") == "Quote" else "Not attached to a bundle (no configuration rule)")
            unplaced.append({"source": f"Product rule {r.get('Name')}", "kind": r.get("SBQQ__Type__c"),
                             "status": "Manual", "notes": [why], "cml": []})
    counts = defaultdict(int)
    for it in [i for m in models for i in m["items"]] + unplaced:
        counts[it["status"]] += 1
    grouped = _group([m for m in models if any(i["cml"] for i in m["items"])], built)
    return {"models": grouped, "all_models": models, "unplaced": unplaced, "counts": dict(counts),
            "warnings": [f"{m['api_name']}: {m['warning']}" for m in grouped if m.get("warning")]}


MERGE_WARN = 5  # more bundles than this in one model: warn (slower configurator, harder to test)


def merged_api_name(bundles: list[str], ids: list[str]) -> str:
    """API name of a model several bundles share: the bundle names joined while that fits in 70 characters
    (unchanged from earlier loads), else the first bundle, the count and a short hash of the CPQ bundle ids, so
    two different groups can never get the same name by truncation."""
    import hashlib
    api = "CPQ_" + "_".join(_ident(b) for b in bundles)
    if len(api) <= 70:
        return api
    h = hashlib.sha1(",".join(sorted(ids)).encode()).hexdigest()[:8].upper()
    tail = f"_PLUS{len(bundles) - 1}_{h}"
    return ("CPQ_" + _ident(bundles[0]))[:70 - len(tail)] + tail


def merge_warning(n: int) -> str:
    return (f"{n} bundles share this constraint model because their rules use the same component products "
            "(Revenue Cloud allows a product in one active model only). A large model loads more slowly in the "
            "configurator: test it with the biggest bundle, or take shared add-ons out of the rules.")


def _group(models: list, built: dict) -> list:
    """Revenue Cloud lets a product be in one active constraint model only (live: "The constraint model contains
    products that are included in other active models"), so bundles that share products share one model."""
    prods = {m["bundle_id"]: {m["bundle_id"]} | {r["product_id"] for r in m["relations"]} for m in models}
    groups: list[list[dict]] = []
    for m in models:
        hit = [g for g in groups if any(prods[m["bundle_id"]] & prods[x["bundle_id"]] for x in g)]
        merged = [m] + [x for g in hit for x in g]
        groups = [g for g in groups if g not in hit] + [merged]
    out = []
    for g in groups:
        g.sort(key=lambda m: m["bundle"] or "")
        parts = [{"bundle_id": m["bundle_id"], "bundle": m["bundle"], "type": m["type"], "relations": m["relations"]}
                 for m in g]
        if len(g) == 1:
            out.append({**g[0], "parts": parts})
            continue
        api = merged_api_name([m["bundle"] for m in g], [m["bundle_id"] for m in g])
        out.append({"bundle_id": g[0]["bundle_id"], "bundle": " + ".join(m["bundle"] for m in g),
                    "warning": merge_warning(len(g)) if len(g) > MERGE_WARN else "",
                    "bundle_name": " + ".join(m["bundle_name"] or "" for m in g), "api_name": api,
                    "type": g[0]["type"], "relations": [r for m in g for r in m["relations"]],
                    "items": [i for m in g for i in m["items"]], "parts": parts,
                    "cml": _model_text([built[m["bundle_id"]] for m in g])})
    out.sort(key=lambda m: m["bundle"] or "")
    return out


def _model_text(blocks: list) -> str:
    from .attributes import cml_declaration
    names = ", ".join(_str(b.cpq.get("Name")) for b, _ in blocks)
    lines = [f"// Generated by cpq2rca from the CPQ bundle(s) {names}; check in Constraint Builder", "type LineItem;"]
    for b, items in blocks:
        lines += ["", f"type {b.type} : LineItem {{"]
        for a in b.attrs.values():
            lines.append(f"    {cml_declaration(a)}  // product attribute {a['label']}")
        for _oid, (r, t, _o) in b.rel.items():
            lines.append(f"    relation {r} : {t};")
        for it in items:
            if it["cml"]:
                lines.append("")
                lines.append(f"    // {it['source']}")
                lines += [f"    {c}" for c in it["cml"]]
        lines.append("}")
    lines.append("")
    own = {b.type for b, _ in blocks}
    for t in sorted({t for b, _ in blocks for _, t, _ in b.rel.values()} - own):
        lines.append(f"type {t} : LineItem;")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ target org
def _q(conn, obj, fields, where=""):
    try:
        have = conn.describe_fields(obj)
    except ObjectNotFound:
        return None
    return conn.query_all(obj, [f for f in fields if f in have], where)


def _errors(r) -> str:
    return "; ".join(f"{e.get('statusCode', '')}: {e.get('message', '')}" for e in r.get("errors") or [])


def _context(conn) -> str | None:
    used = _q(conn, "ExpressionSetDefinitionContextDefinition", ["Id", "ContextDefinitionId"]) or []
    if used and used[0].get("ContextDefinitionId"):
        return used[0]["ContextDefinitionId"]
    ctx = _q(conn, "ContextDefinition", ["Id", "DeveloperName", "IsActive"]) or []
    for want in ("RLM_SalesTransactionContext", "SalesTransactionContext"):
        for c in ctx:
            if want.lower() in (c.get("DeveloperName") or "").lower() and c.get("IsActive") is not False:
                return c["Id"]
    return None


def apply(conn, ds, run_dir: Path, target_label: str = "") -> dict:
    tr = translate(ds)
    out = Path(run_dir) / "rules"
    out.mkdir(exist_ok=True)
    errors, created = [], defaultdict(int)
    if _q(conn, "ExpressionSet", ["Id"]) is None:
        raise SystemExit("Constraint models (ExpressionSet) are not available in the target org: is Revenue Cloud "
                         "product configuration enabled?")
    ctx = _context(conn)
    prods = _q(conn, "Product2", ["Id", "ProductCode", "ExternalId"]) or []
    by_marker = {p["ExternalId"][len(MARK):]: p["Id"] for p in prods if (p.get("ExternalId") or "").startswith(MARK)}
    by_code = {(p.get("ProductCode") or "").lower(): p["Id"] for p in prods if p.get("ProductCode")}
    cpq = {p["Id"]: p for p in ds.get("Product2")}

    def rca(pid):
        return by_marker.get(pid) or by_code.get((cpq.get(pid, {}).get("ProductCode") or "").lower())

    prcs = _q(conn, "ProductRelatedComponent", ["Id", "ParentProductId", "ChildProductId", "Sequence"]) or []
    existing = {s.get("ApiName"): s for s in _q(conn, "ExpressionSet", ["Id", "ApiName", "Description"]) or []}
    done = []
    try:
        es_fields = conn.describe_fields("ExpressionSet")
    except ObjectNotFound:
        es_fields = set()
    for m in tr["models"]:
        src = f"Bundle {m['bundle']}"
        parents = {p["bundle_id"]: rca(p["bundle_id"]) for p in m["parts"]}
        if not all(parents.values()):
            errors.append({"object": "ExpressionSet", "source": src, "error": "The bundle is not in Revenue Cloud: "
                                                                               "load the catalog first"})
            continue
        if m["api_name"] in existing:
            ours = (existing[m["api_name"]].get("Description") or "").startswith(MARK)
            errors.append({"object": "ExpressionSet", "source": src, "error": (
                "Already created by an earlier load: roll back to reload" if ours else
                f"A constraint model named {m['api_name']} already exists in the org: left untouched")})
            continue
        ports, missing = [], []
        for part, rel in [(p, r) for p in m["parts"] for r in p["relations"]]:
            parent = parents[part["bundle_id"]]
            child = rca(rel["product_id"])
            hit = next((p for p in prcs if p.get("ParentProductId") == parent and p.get("ChildProductId") == child
                        and int(p.get("Sequence") or 0) == rel["sequence"]), None) or \
                next((p for p in prcs if p.get("ParentProductId") == parent and p.get("ChildProductId") == child), None)
            if not hit:
                missing.append(rel["relation"])
            else:
                ports.append((rel, hit["Id"], child))
        if missing:
            errors.append({"object": "ExpressionSetConstraintObj", "source": src,
                           "error": f"No bundle component in Revenue Cloud for: {', '.join(missing)}"})
            continue
        es = {"ApiName": m["api_name"], "Name": f"CPQ {m['bundle_name']}"[:80], "UsageType": "Constraint",
              "InterfaceSourceType": "Constraint", "ResourceInitializationType": "Off",
              "Description": f"{MARK}{m['bundle_id']}"}
        if es_fields:  # not every org version has every field (live: no ResourceInitializationType)
            es = {k: v for k, v in es.items() if k in es_fields}
        r = conn.create("ExpressionSet", [es])[0]
        if not r.get("success"):
            errors.append({"object": "ExpressionSet", "source": src, "error": _errors(r)})
            continue
        es = r["id"]
        created["ExpressionSet"] += 1
        step_errors = []
        esd = (_q(conn, "ExpressionSetDefinition", ["Id", "DeveloperName"], f"DeveloperName = '{m['api_name']}'") or [])
        esd = next((d for d in esd if d.get("DeveloperName") == m["api_name"]), None)
        ver = next((v for v in _q(conn, "ExpressionSetVersion", ["Id", "ApiName", "ExpressionSetId"],
                                  f"ExpressionSetId = '{es}'") or [] if v.get("ExpressionSetId") == es), None)
        esdv = ver and next((v for v in _q(conn, "ExpressionSetDefinitionVersion", ["Id", "DeveloperName"],
                                           f"DeveloperName = '{ver['ApiName']}'") or []
                             if v.get("DeveloperName") == ver["ApiName"]), None)
        if not (esd and ver and esdv):
            step_errors.append("The org did not create the definition and version records for the new set")
        if not step_errors and ctx:
            r = conn.create("ExpressionSetDefinitionContextDefinition",
                            [{"ExpressionSetDefinitionId": esd["Id"], "ContextDefinitionId": ctx}])[0]
            if not r.get("success"):
                step_errors.append(f"context definition link: {_errors(r)}")
        elif not ctx:
            step_errors.append("No sales transaction context definition found in the org")
        if not step_errors:
            rows = [{"ExpressionSetId": es, "ReferenceObjectId": parents[p["bundle_id"]], "ConstraintModelTag": p["type"],
                     "ConstraintModelTagType": "Type"} for p in m["parts"]]
            seen = set(parents.values())
            for rel, prc, child in ports:
                if child not in seen:
                    rows.append({"ExpressionSetId": es, "ReferenceObjectId": child, "ConstraintModelTag": rel["type"],
                                 "ConstraintModelTagType": "Type"})
                    seen.add(child)
                rows.append({"ExpressionSetId": es, "ReferenceObjectId": prc, "ConstraintModelTag": rel["relation"],
                             "ConstraintModelTagType": "Port"})
            res = conn.create("ExpressionSetConstraintObj", rows)
            bad = [_errors(x) for x in res if not x.get("success")]
            created["ExpressionSetConstraintObj"] += len(res) - len(bad)
            if bad:
                step_errors.append(f"product associations: {bad[0]}")
        if not step_errors:
            r = conn.update("ExpressionSetDefinitionVersion", [{"Id": esdv["Id"], "ConstraintModel":
                                                               base64.b64encode(m["cml"].encode()).decode()}])[0]
            if not r.get("success"):
                step_errors.append(f"model text: {_errors(r)}")
        if not step_errors:
            ok, msg = conn.set_constraint_status(es, ver["Id"], "Active")
            if not ok:
                step_errors.append(f"activation (the model text may not compile): {msg}")
            else:
                created["Active models"] += 1
        for e in step_errors:
            errors.append({"object": "ExpressionSet", "source": src, "error": e})
        done.append({"bundle": m["bundle"], "api_name": m["api_name"], "expression_set": es,
                     "active": not step_errors})
    result = {"action": "apply", "at": _now(), "target": target_label, "created": dict(created), "models": done,
              "errors": errors, "translation": tr["counts"]}
    (out / "last_result.json").write_text(json.dumps(result, indent=1))
    return result


def rollback(conn, run_dir: Path, target_label: str = "") -> dict:
    sets = [s for s in _q(conn, "ExpressionSet", ["Id", "ApiName", "Description", "UsageType",
                                                  "InterfaceSourceType"]) or []
            if (s.get("Description") or "").startswith(MARK)
            and (s.get("InterfaceSourceType") or "Constraint") == "Constraint"]  # not the pricing procedure copy
    deleted, errors = defaultdict(int), []
    for s in sets:
        for v in _q(conn, "ExpressionSetVersion", ["Id", "ExpressionSetId", "IsActive"],
                    f"ExpressionSetId = '{s['Id']}'") or []:
            if v.get("ExpressionSetId") == s["Id"] and v.get("IsActive"):
                ok, msg = conn.set_constraint_status(s["Id"], v["Id"], "Inactive")
                if not ok:
                    errors.append({"object": "ExpressionSetVersion", "id": v["Id"], "error": msg})
        esc = [r["Id"] for r in _q(conn, "ExpressionSetConstraintObj", ["Id", "ExpressionSetId"],
                                   f"ExpressionSetId = '{s['Id']}'") or [] if r.get("ExpressionSetId") == s["Id"]]
        for label, ids in (("ExpressionSetConstraintObj", esc), ("ExpressionSet", [s["Id"]])):
            for r in conn.delete(ids) if ids else []:
                if r.get("success"):
                    deleted[label] += 1
                else:
                    errors.append({"object": label, "id": r.get("id"), "error": _errors(r)})
    result = {"action": "rollback", "at": _now(), "target": target_label, "deleted": dict(deleted), "errors": errors}
    out = Path(run_dir) / "rules"
    out.mkdir(exist_ok=True)
    (out / "last_result.json").write_text(json.dumps(result, indent=1))
    return result


def write_plan(ds, run_dir: Path, logo=None) -> dict:
    tr = translate(ds)
    out = Path(run_dir) / "rules"
    out.mkdir(exist_ok=True)
    (out / "plan.json").write_text(json.dumps({"at": _now(), **tr}, indent=1))
    for f in out.glob("*.cml"):
        f.unlink()
    for m in tr["models"]:
        (out / f"{m['api_name']}.cml").write_text(m["cml"])
    _workbook(tr, out / "Product_Rules_Plan.xlsx", logo)
    return {"models": len(tr["models"]), "counts": tr["counts"], "warnings": len(tr["warnings"])}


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
    ws["B6"] = "Product Rules to Revenue Cloud Constraint Models"
    ws["B6"].font = Font(size=18, bold=True, color=NAVY)
    ws["B7"] = f"{COMPANY}  |  created {_now()}"
    ws["B9"], ws["C9"] = "Constraint models (bundles sharing products share one)", len(tr["models"])
    for i, (k, v) in enumerate(sorted(tr["counts"].items()), 10):
        ws.cell(row=i, column=2, value=f"Rules {k.lower()}")
        ws.cell(row=i, column=3, value=v)
    ws.column_dimensions["B"].width = 44
    rows = [(m["bundle"], it["source"], it["kind"], it["status"], "\n".join(it["cml"]), "\n".join(it["notes"]))
            for m in tr["all_models"] for it in m["items"]]
    rows += [("(no bundle)", it["source"], it["kind"], it["status"], "", "\n".join(it["notes"])) for it in tr["unplaced"]]
    _sheet(wb, "Rules", ["Bundle", "CPQ rule", "Type", "Status", "Revenue Cloud CML", "Notes"], rows,
           [14, 40, 12, 12, 70, 60])
    _sheet(wb, "Models", ["Bundle", "Constraint model API name", "Bundles", "Warning", "CML"],
           [(m["bundle"], m["api_name"], len(m.get("parts") or [1]), m.get("warning", ""), m["cml"])
            for m in tr["models"]], [14, 26, 9, 40, 120])
    wb.save(path)
