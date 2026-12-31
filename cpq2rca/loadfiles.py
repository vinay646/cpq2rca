"""Load files (dry run): Revenue Cloud request bodies built from the cut-over readiness.

Nothing here connects to an org. For every contract to migrate it writes one Place Sales
Transaction body (POST /connect/rev/sales-transaction/actions/place, Revenue Cloud
Winter '27) that creates a Draft order with one order item per collapsed subscription
line; activating that order is what creates assets Revenue Cloud can amend, renew and
cancel. Owned (one-time) assets get one order per account. Open quotes that may still
be open at cut-over, and contracts to renew directly in Revenue Cloud, get quote bodies.

Values only the target org knows (price book entries per selling model, the price book,
the selling models) are written as tokens such as {{PricebookEntry:LIC-CORE|Term Annual|USD}}
and listed in lookups.csv to be resolved at load time. In a same-org migration (Revenue
Cloud switched on in the CPQ org) Account, Product2 and Contract ids are kept as they are.

Every record is dry-checked against the Revenue Cloud schema (unknown fields, required
fields, picklist values) and the selling-model rules (Salesforce Labs: TermDefined lines
need BillingFrequency and may have an EndDate; Evergreen needs BillingFrequency and no
EndDate; OneTime takes neither), plus the API limit of 1,000 lines per transaction.
"""

from __future__ import annotations

import csv
import json
import re
import shutil
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import rca_fields

API_VERSION = "v68.0"
PLACE_ENDPOINT = f"/services/data/{API_VERSION}/connect/rev/sales-transaction/actions/place"
MAX_LINES = 1000
ORDER_PREFIX = "CPQ-"  # Order.OrderReferenceNumber = CPQ-<contract number>: the reconciliation key
QUOTE_SUFFIX = " (from CPQ)"
FREQ = {"monthly": "Monthly", "quarterly": "Quarterly", "semiannual": "Semi-Annual", "semi-annual": "Semi-Annual",
        "annual": "Annual"}
UNIT_FREQ = {"Months": "Monthly", "Quarterly": "Quarterly", "Semi-Annual": "Semi-Annual", "Annual": "Annual"}
SKIP_CONFIG = {"configurationMethod": "Skip",
               "configurationOptions": {"validateProductCatalog": False, "validateAmendRenewCancel": False,
                                        "executeConfigurationRules": False, "addDefaultConfiguration": False}}


def token(kind: str, key: str) -> str:
    return "{{" + f"{kind}:{key}" + "}}"


TOKEN_RE = re.compile(r"\{\{([A-Za-z0-9]+):([^}]*)\}\}")


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(s))[:60]


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    return date(d.year + y, m + 1, min(d.day, monthrange(d.year + y, m + 1)[1]))


class Builder:
    def __init__(self, products: dict[str, dict], same_org: bool = True):
        self.products = products
        self.same_org = same_org
        self.lookups: dict[str, dict] = {}
        self.xref: list[dict] = []

    # ---- ids and tokens
    def _tok(self, kind: str, key: str, note: str) -> str:
        t = token(kind, key)
        e = self.lookups.setdefault(t, {"token": t, "kind": kind, "key": key, "note": note, "used_by": 0})
        e["used_by"] += 1
        return t

    def same(self, kind: str, rid: str | None) -> str | None:
        if not rid:
            return None
        return rid if self.same_org else self._tok(kind, rid, f"{kind} in the target org for CPQ id {rid}")

    def model(self, product_id: str | None) -> dict:
        p = self.products.get(product_id) or {}
        return rca_fields.product_selling_model(p) if p else {"name": "?", "selling_model_type": "TermDefined",
                                                               "pricing_term": 1, "pricing_term_unit": "Annual"}

    def code(self, product_id: str | None) -> str:
        p = self.products.get(product_id) or {}
        return p.get("ProductCode") or p.get("Name") or str(product_id)

    def price_refs(self, product_id: str | None, currency: str, evergreen: bool = False) -> tuple[str, str, dict]:
        m = self.model(product_id)
        if evergreen and m["selling_model_type"] != "Evergreen":
            unit = m["pricing_term_unit"] or "Months"
            m = {**m, "selling_model_type": "Evergreen", "pricing_term": m["pricing_term"] or 1,
                 "pricing_term_unit": unit, "name": f"Evergreen {rca_fields.UNIT_NAME.get(unit, unit)}"}
        code = self.code(product_id)
        pbe = self._tok("PricebookEntry", f"{code}|{m['name']}|{currency or 'default'}",
                        f"Price book entry of {code} for the '{m['name']}' selling model"
                        + (f" in {currency}" if currency else ""))
        psm = self._tok("ProductSellingModel", m["name"], f"Product Selling Model '{m['name']}'")
        return pbe, psm, m

    def pricebook(self) -> str:
        return self._tok("Pricebook2", "Revenue Cloud price book",
                         "The price book the migrated price book entries are in (often the Standard Price Book)")

    # ---- lines
    def line_fields(self, m: dict, freq: str | None, start: str, end: str, line_obj: str) -> dict:
        kind = m["selling_model_type"]
        out = {}
        if kind != "OneTime":
            out["PeriodBoundary"] = "Anniversary"
            f = FREQ.get((freq or "").lower()) or UNIT_FREQ.get(m["pricing_term_unit"] or "", "Monthly")
            out["BillingFrequency2" if line_obj == "OrderItem" else "BillingFrequency"] = f
        if kind == "TermDefined" and end:
            out["EndDate"] = end
        return out


def _payload(graph_id: str, records: list[dict], pricing: str) -> dict:
    # taxPref is refused by the API ("Unrecognized field", live test on v68.0)
    return {"pricingPref": pricing, "catalogRatesPref": "Skip",
            "configurationPref": SKIP_CONFIG, "graph": {"graphId": graph_id, "records": records}}


def order_for_contract(b: Builder, c: dict, lines: list[dict]) -> tuple[dict, list[str]]:
    notes = []
    starts = [ln["start"] for ln in lines if ln["start"]]
    head = {"attributes": {"type": "Order", "method": "POST"},
            "Name": f"CPQ migration {c['number']}", "OrderReferenceNumber": f"{ORDER_PREFIX}{c['number']}",
            "AccountId": b.same("Account", c.get("account_id")),
            "Pricebook2Id": b.pricebook(), "EffectiveDate": min(starts) if starts else None, "Status": "Draft"}
    if b.same_org:
        head["ContractId"] = c["id"]  # the CPQ Contract record stays and is linked
    else:
        notes.append("Separate target org: the Contract record is not linked (migrate Contract records separately)")
    if c.get("currency"):
        head["CurrencyIsoCode"] = c["currency"]
    records = [{"referenceId": "refOrder", "record": head}]
    for i, ln in enumerate(lines):
        pbe, psm, m = b.price_refs(ln["product_id"], ln.get("currency") or c.get("currency") or "",
                                   evergreen=bool(ln.get("evergreen")))
        item = {"attributes": {"type": "OrderItem", "method": "POST"}, "OrderId": "@{refOrder.id}",
                "Product2Id": b.same("Product2", ln["product_id"]), "PricebookEntryId": pbe,
                "ProductSellingModelId": psm, "Quantity": ln["quantity"], "UnitPrice": ln.get("unit_price"),
                "ServiceDate": ln["start"] or head["EffectiveDate"],
                "Description": ("CPQ " + ", ".join(ln["subscription_ids"]))[:255],
                **b.line_fields(m, ln.get("billing_frequency"), ln["start"], ln["end"], "OrderItem")}
        ref = f"refItem{i}"
        records.append({"referenceId": ref, "record": item})
        b.xref.append({"reference": ref, "target_object": "OrderItem", "cpq_object": "SBQQ__Subscription__c",
                       "cpq_ids": ln["subscription_ids"], "product": ln["product"], "quantity": ln["quantity"]})
    steps = sorted({ln["product"] for ln in lines if ln.get("segment")})
    if steps:
        notes.append(f"Price steps of {', '.join(steps)} are loaded as separate lines; convert to a ramp schedule "
                     "(Create Ramp Deal) if the steps must stay linked")
    return _payload(f"cpq2rca_{_safe(c['number'])}", records, "Skip"), notes


def order_for_assets(b: Builder, account_id: str, account: str, assets: list[dict]) -> dict:
    starts = [a["purchased"] for a in assets if a.get("purchased")]
    head = {"attributes": {"type": "Order", "method": "POST"}, "Name": f"CPQ owned assets {account}"[:80],
            "OrderReferenceNumber": f"{ORDER_PREFIX}ASSETS-{account_id}", "AccountId": b.same("Account", account_id),
            "Pricebook2Id": b.pricebook(), "EffectiveDate": min(starts) if starts else None, "Status": "Draft"}
    records = [{"referenceId": "refOrder", "record": head}]
    for i, a in enumerate(assets):
        pbe, psm, _ = b.price_refs(a["product_id"], a.get("currency") or "")
        item = {"attributes": {"type": "OrderItem", "method": "POST"}, "OrderId": "@{refOrder.id}",
                "Product2Id": b.same("Product2", a["product_id"]), "PricebookEntryId": pbe,
                "ProductSellingModelId": psm, "Quantity": a["quantity"] or 1,
                "UnitPrice": a["price"] if a.get("price") is not None else 0,
                "ServiceDate": a.get("purchased") or head["EffectiveDate"], "Description": f"CPQ asset {a['id']}"}
        records.append({"referenceId": f"refItem{i}", "record": item})
        b.xref.append({"reference": f"refItem{i}", "target_object": "OrderItem", "cpq_object": "Asset",
                       "cpq_ids": [a["id"]], "product": a["product"], "quantity": a["quantity"]})
    return _payload(f"cpq2rca_assets_{_safe(account_id)}", records, "Skip")


def quote_body(b: Builder, name: str, account_id: str | None, start: str, currency: str,
               lines: list[dict], graph_id: str) -> dict:
    head = {"attributes": {"type": "Quote", "method": "POST"}, "Name": name[:80],
            "QuoteAccountId": b.same("Account", account_id), "Pricebook2Id": b.pricebook(), "Status": "Draft"}
    if start:
        head["StartDate"] = start
    if currency:
        head["CurrencyIsoCode"] = currency
    records = [{"referenceId": "refQuote", "record": head}]
    for i, ln in enumerate(lines):
        pbe, psm, m = b.price_refs(ln["product_id"], currency)
        item = {"attributes": {"type": "QuoteLineItem", "method": "POST"}, "QuoteId": "@{refQuote.id}",
                "Product2Id": b.same("Product2", ln["product_id"]), "PricebookEntryId": pbe,
                "ProductSellingModelId": psm, "Quantity": ln["quantity"], "StartDate": ln["start"] or start or None,
                "Description": ln.get("description", "")[:255],
                **b.line_fields(m, ln.get("billing_frequency"), ln["start"], ln["end"], "QuoteLineItem")}
        records.append({"referenceId": f"refLine{i}", "record": {k: v for k, v in item.items() if v not in ("", None)}})
    # Recreated quotes are repriced by Revenue Cloud: the CPQ price is kept in the line description.
    return _payload(graph_id, records, "System")


# ================================================================ dry check
def check(payload: dict) -> list[dict]:
    """Errors stop a load; warnings need a look. Tokens are expected (resolved at load)."""
    out = []
    records = payload["graph"]["records"]

    def msg(level, ref, text):
        out.append({"level": level, "record": ref, "message": text})

    lines = [r for r in records if r["record"]["attributes"]["type"] in ("OrderItem", "QuoteLineItem")]
    if len(lines) > MAX_LINES:
        msg("error", "graph", f"{len(lines)} lines: the API takes at most {MAX_LINES} per transaction; split it")
    if not lines:
        msg("error", "graph", "No lines")
    for r in records:
        rec, ref = r["record"], r["referenceId"]
        obj = rec["attributes"]["type"]
        schema = rca_fields.rca_fields(obj)
        for f, v in rec.items():
            if f == "attributes":
                continue
            if schema and f not in schema:
                msg("error", ref, f"{obj}.{f} is not a field in the Revenue Cloud schema")
                continue
            vals = (schema.get(f) or {}).get("v")
            if vals and isinstance(v, str) and not TOKEN_RE.fullmatch(v) and v not in vals:
                msg("error", ref, f"{obj}.{f} = '{v}' is not an allowed value ({', '.join(vals)})")
        for f, meta in schema.items():
            if meta.get("i") == "R" and rec.get(f) in (None, ""):
                msg("error", ref, f"Required {obj}.{f} is empty")
        if obj in ("OrderItem", "QuoteLineItem"):
            if not isinstance(rec.get("Quantity"), (int, float)) or rec["Quantity"] <= 0:
                msg("error", ref, "Quantity must be above zero")
            if obj == "OrderItem" and rec.get("UnitPrice") is None:
                msg("error", ref, "No unit price")
            start = rec.get("ServiceDate") or rec.get("StartDate")
            if rec.get("EndDate") and start and rec["EndDate"] < start:
                msg("error", ref, f"EndDate {rec['EndDate']} is before the start {start}")
            psm = rec.get("ProductSellingModelId", "")
            freq = rec.get("BillingFrequency2") or rec.get("BillingFrequency")
            if "One-Time" in psm and (freq or rec.get("EndDate")):
                msg("error", ref, "One-time lines take no billing frequency or end date")
            if "Evergreen" in psm and rec.get("EndDate"):
                msg("error", ref, "Evergreen lines take no end date")
            if ("Term " in psm or "Evergreen" in psm) and not freq:
                msg("error", ref, "Term and evergreen lines need a billing frequency")
            if "Term " in psm and not rec.get("EndDate") and obj == "OrderItem":
                msg("warning", ref, "Term line without an end date")
            if "{{ProductSellingModel:?}}" in psm:
                msg("error", ref, "Product not in the extracted catalog: no selling model")
    return out


# ================================================================ build
def build(ds, result: dict, same_org: bool = True) -> dict | None:
    rd = result.get("transactions")
    if not rd:
        return None
    out = Path(ds.run_dir) / "load"
    if out.exists():
        shutil.rmtree(out)
    (out / "orders").mkdir(parents=True)
    (out / "quotes").mkdir()
    b = Builder({p["Id"]: p for p in ds.get("Product2")}, same_org)
    payloads, skipped, manual = [], [], []
    lines_by_contract: dict[str, list[dict]] = {}
    for ln in rd["lines"]:
        lines_by_contract.setdefault(ln["contract_id"], []).append(ln)

    def write(kind, fname, body, source, account, status, notes, xref_from):
        checks = check(body)
        for n in notes:
            level = "info" if n.startswith(("One-time products", "Load only", "Separate target org")) else "warning"
            checks.append({"level": level, "record": "graph", "message": n})
        if any(c["level"] == "error" for c in checks):
            status = "blocked"
        elif status == "ready" and any(c["level"] == "warning" for c in checks):
            status = "review"
        (out / kind / fname).write_text(json.dumps(body, indent=1))
        for x in b.xref[xref_from:]:
            x["file"] = f"{kind}/{fname}"
        payloads.append({"file": f"{kind}/{fname}", "kind": kind[:-1], "source": source, "account": account,
                         "lines": len(body["graph"]["records"]) - 1, "status": status, "checks": checks})

    for c in rd["contracts"]:
        d = c["decision"]
        lines = lines_by_contract.get(c["id"], [])
        if d == "Fix data first":
            skipped.append({"source": f"Contract {c['number']}", "account": c["account"],
                            "reason": "Fix data first: " + "; ".join(c["reasons"])})
        elif d == "Contract record only" or not lines:
            skipped.append({"source": f"Contract {c['number']}", "account": c["account"],
                            "reason": "No live lines: nothing to load"})
        elif d == "Renew in Revenue Cloud":
            end = date.fromisoformat(c["end"]) if c["end"] else None
            start = end + timedelta(days=1) if end else None
            term = int(float(c.get("renewal_term") or 12))
            r_end = (_add_months(start, term) - timedelta(days=1)) if start else None
            latest: dict = {}  # with price steps, renew the last step of each product
            for ln in sorted(lines, key=lambda x: x["start"]):
                latest[(ln["product_id"], bool(ln.get("segment")) or ln["start"])] = ln
            rlines = [{"product_id": ln["product_id"], "quantity": ln["quantity"], "start": str(start or ""),
                       "end": str(r_end or ""), "billing_frequency": ln.get("billing_frequency"),
                       "description": f"Renews CPQ {', '.join(ln['subscription_ids'])} at "
                                      f"{ln['unit_price']} per term"[:255]}
                      for ln in latest.values()]
            n0 = len(b.xref)
            body = quote_body(b, f"Renewal of CPQ contract {c['number']}{QUOTE_SUFFIX}", c.get("account_id"),
                              str(start or ""), c.get("currency") or "", rlines, f"cpq2rca_renew_{_safe(c['number'])}")
            write("quotes", f"RENEW-{_safe(c['number'])}.json", body, f"Contract {c['number']} (renewal)",
                  c["account"], "ready", [], n0)
        else:
            n0 = len(b.xref)
            body, notes = order_for_contract(b, c, lines)
            write("orders", f"ORDER-{_safe(c['number'])}.json", body, f"Contract {c['number']}", c["account"],
                  "ready" if d == "Migrate automatically" else "review",
                  notes + ([] if d == "Migrate automatically" else ["Contract needs review: " + "; ".join(
                      r for r in c["reasons"] if not r.startswith(("Amended", "Bundle")))]), n0)

    by_account: dict[str, list[dict]] = {}
    for a in rd["assets"]:
        if a["decision"].startswith("Migrate") and a.get("account_id"):
            by_account.setdefault(a["account_id"], []).append(a)
        else:
            skipped.append({"source": f"Asset {a['name']}", "account": a["account"], "reason": a["decision"]})
    for acct_id, assets in by_account.items():
        n0 = len(b.xref)
        body = order_for_assets(b, acct_id, assets[0]["account"], assets)
        write("orders", f"ASSETS-{_safe(acct_id)}.json", body, f"Owned assets ({len(assets)})", assets[0]["account"],
              "ready", ["One-time products already invoiced in CPQ: make sure billing does not invoice them again"], n0)

    for q in rd["quotes"]:
        if q["action"] == "Close before cut-over, else recreate":
            qlines = [{"product_id": ln["product_id"], "quantity": ln["quantity"], "start": ln["start"] or q["start"],
                       "end": ln["end"] or q["end"], "billing_frequency": None,
                       "description": f"CPQ {q['name']}: net unit price {ln.get('unit_price')}"}
                      for ln in q.get("line_detail") or []]
            if not qlines:
                skipped.append({"source": f"Quote {q['name']}", "account": q["account"],
                                "reason": "Lines not extracted"})
                continue
            n0 = len(b.xref)
            body = quote_body(b, f"{q['name']}{QUOTE_SUFFIX}", q.get("account_id"), q.get("start") or "",
                              q.get("currency") or "", qlines, f"cpq2rca_{_safe(q['name'])}")
            write("quotes", f"QUOTE-{_safe(q['name'])}.json", body, f"Quote {q['name']}", q["account"], "standby",
                  ["Load only if the quote is still open at cut-over"], n0)
        elif q["action"] == "Recreate after contracts migrate":
            how = "initiateRenewal" if q["type"] == "Renewal" else "initiateAmendment"
            manual.append({"source": f"Quote {q['name']} ({q['type']})", "account": q["account"],
                           "step": f"After the contract's order is activated, redo it with the {how} action on the "
                                   "migrated assets (the place API cannot create amendment or renewal quotes)"})

    lookups = sorted(b.lookups.values(), key=lambda x: (x["kind"], x["key"]))
    with open(out / "lookups.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["token", "kind", "key", "what it is", "used by", "target id (fill in)"])
        for x in lookups:
            w.writerow([x["token"], x["kind"], x["key"], x["note"], x["used_by"], ""])
    with open(out / "xref.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["file", "reference", "target object", "CPQ object", "CPQ ids", "product", "quantity"])
        for x in b.xref:
            w.writerow([x.get("file"), x["reference"], x["target_object"], x["cpq_object"], " ".join(x["cpq_ids"]),
                        x["product"], x["quantity"]])
    status = {s: sum(1 for p in payloads if p["status"] == s) for s in ("ready", "review", "standby", "blocked")}
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "endpoint": PLACE_ENDPOINT, "same_org": same_org, "order_reference_prefix": ORDER_PREFIX,
        "payloads": payloads, "skipped": skipped, "manual": manual,
        "lookups": [{k: x[k] for k in ("token", "kind", "key", "note", "used_by")} for x in lookups],
        "summary": {"orders": sum(1 for p in payloads if p["kind"] == "order"),
                    "quotes": sum(1 for p in payloads if p["kind"] == "quote"),
                    "order_lines": sum(p["lines"] for p in payloads if p["kind"] == "order"),
                    "by_status": status, "skipped": len(skipped), "manual": len(manual), "lookups": len(lookups)},
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    (out / "README.txt").write_text(README.format(endpoint=PLACE_ENDPOINT, prefix=ORDER_PREFIX))
    return manifest


README = """Revenue Cloud load files (generated by cpq2rca - nothing has been loaded)

orders/   one Place Sales Transaction body per contract (and per account for owned assets)
quotes/   renewal quotes for contracts ending soon, and open quotes to load only if still open at cut-over
lookups.csv  values only the target org knows; fill in the target id for each token
xref.csv     which CPQ records each line comes from
manifest.json  every file with its status (ready / review / standby / blocked) and dry-check results

Order of work (rehearse in a sandbox first):
 1. Load the catalog, selling models and price book entries; fill in lookups.csv.
 2. Replace the tokens and POST each orders/*.json body to {endpoint}
    (one request per transaction, never two at once for the same order). Check the response for
    errorResponse: the API can return HTTP 200 with per-record errors.
 3. Activate each order (Status Draft -> Activated); activation creates the assets.
 4. Run a billing catch-up run up to the date CPQ last invoiced, so nothing is billed twice.
 5. Redo open amendment and renewal quotes with the amend / renew actions on the new assets (manifest "manual").
 6. Reconcile: cpq2rca reconcile --out <run> --target sf:<alias>
    Orders are matched by OrderReferenceNumber = {prefix}<contract number>.

Order bodies use pricingPref "Skip" so the negotiated CPQ price (per pricing term) is kept as the unit
price; confirm in the rehearsal that your pricing setup accepts this, and compare with the reconciliation.
"""
