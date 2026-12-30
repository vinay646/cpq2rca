"""Transaction detail and cut-over readiness.

Extract (read-only, size-capped):
    txn__Contract.json, txn__SBQQ__Subscription__c.json, txn__Asset.json   - active only
    txn__SBQQ__Quote__c.json, txn__SBQQ__QuoteLine__c.json                 - not ordered,
                                                                            changed in 12 months
    txn__Account.json, txn__Opportunity.json                               - names / stages only

Readiness (no org access):
    every active contract gets a decision (migrate automatically, migrate with review,
    renew in Revenue Cloud, contract record only, fix data first) with the reasons;
    every open quote gets an action (close or recreate, order in CPQ first, archive...);
    the book as a whole gets a recommended cut-over option (A, B or C).

Why contracts become orders: Revenue Cloud can only amend, renew and cancel assets
that were created by activating an order (Salesforce Help, Winter '27, "Manage Assets
in Revenue Cloud"), so live subscriptions are rebuilt as one activated order per
contract from today's position, not inserted as assets.
"""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from .connectors.base import ApiLimitExceeded, ObjectNotFound

log = logging.getLogger(__name__)

MAX_RECORDS = 50_000  # per object; above this the detail is skipped (counts still exist)
RENEWAL_WINDOW_DAYS = 90

_ACTIVE_CONTRACT = "Status = 'Activated' AND (EndDate = null OR EndDate >= TODAY)"
_ACTIVE_SUB = "SBQQ__TerminatedDate__c = null AND (SBQQ__EndDate__c = null OR SBQQ__EndDate__c >= TODAY)"
_ACTIVE_ASSET = "Status NOT IN ('Obsolete', 'Returned') AND (UsageEndDate = null OR UsageEndDate >= TODAY)"

# (object, fields, [(fields the clause needs, clause)]) - a clause whose fields the org
# lacks is dropped, so older CPQ versions still give a (wider) result.
DETAIL = [
    ("Contract",
     ["Id", "ContractNumber", "Name", "AccountId", "Status", "StartDate", "EndDate", "ContractTerm",
      "SBQQ__Evergreen__c", "SBQQ__RenewalForecast__c", "SBQQ__RenewalQuoted__c", "SBQQ__RenewalTerm__c",
      "SBQQ__RenewalOpportunity__c", "SBQQ__Quote__c", "SBQQ__Opportunity__c", "CurrencyIsoCode"],
     [(("Status", "EndDate"), _ACTIVE_CONTRACT)]),
    ("SBQQ__Subscription__c",
     ["Id", "Name", "SBQQ__Contract__c", "SBQQ__Account__c", "SBQQ__Product__c", "SBQQ__Quantity__c",
      "SBQQ__NetPrice__c", "SBQQ__ListPrice__c", "SBQQ__RegularPrice__c", "SBQQ__CustomerPrice__c",
      "SBQQ__StartDate__c", "SBQQ__EndDate__c", "SBQQ__TerminatedDate__c", "SBQQ__SubscriptionType__c",
      "SBQQ__ProductSubscriptionType__c", "SBQQ__ChargeType__c", "SBQQ__BillingFrequency__c",
      "SBQQ__BillingType__c", "SBQQ__SegmentIndex__c", "SBQQ__SegmentKey__c", "SBQQ__SegmentLabel__c",
      "SBQQ__RevisedSubscription__c", "SBQQ__RequiredById__c", "SBQQ__RootId__c", "SBQQ__QuoteLine__c",
      "SBQQ__RenewalQuantity__c", "SBQQ__RenewalPrice__c", "SBQQ__ProrateMultiplier__c", "CurrencyIsoCode"],
     [(("SBQQ__TerminatedDate__c", "SBQQ__EndDate__c"), _ACTIVE_SUB)]),
    ("Asset",
     ["Id", "Name", "AccountId", "Product2Id", "Quantity", "Price", "PurchaseDate", "InstallDate",
      "UsageEndDate", "Status", "SBQQ__QuoteLine__c", "SBQQ__RequiredByAsset__c", "SBQQ__RootAsset__c",
      "SBQQ__SubscriptionStartDate__c", "SBQQ__SubscriptionEndDate__c", "CurrencyIsoCode"],
     [(("Status", "UsageEndDate"), _ACTIVE_ASSET)]),
    ("SBQQ__Quote__c",
     ["Id", "Name", "SBQQ__Status__c", "SBQQ__Type__c", "SBQQ__Primary__c", "SBQQ__Ordered__c",
      "SBQQ__Account__c", "SBQQ__Opportunity2__c", "SBQQ__MasterContract__c", "SBQQ__ExpirationDate__c",
      "SBQQ__StartDate__c", "SBQQ__EndDate__c", "SBQQ__SubscriptionTerm__c", "SBQQ__NetAmount__c",
      "SBQQ__LineItemCount__c", "CurrencyIsoCode", "CreatedDate", "LastModifiedDate"],
     [(("SBQQ__Ordered__c",), "SBQQ__Ordered__c = false"),
      (("LastModifiedDate",), "LastModifiedDate = LAST_N_DAYS:365")]),
]
# Children / names read through a semi-join on the quote or contract filter above.
QUOTE_LINE_FIELDS = ["Id", "Name", "SBQQ__Quote__c", "SBQQ__Product__c", "SBQQ__Quantity__c", "SBQQ__NetPrice__c",
                     "SBQQ__NetTotal__c", "SBQQ__ChargeType__c", "SBQQ__SubscriptionPricing__c",
                     "SBQQ__SegmentIndex__c", "SBQQ__SegmentKey__c", "SBQQ__RequiredBy__c",
                     "SBQQ__UpgradedSubscription__c", "SBQQ__RenewedSubscription__c",
                     "SBQQ__StartDate__c", "SBQQ__EndDate__c", "SBQQ__ProrateMultiplier__c"]


def _where(parts: list[tuple[tuple[str, ...], str]], have: set[str]) -> str:
    return " AND ".join(f"({c})" for need, c in parts if all(f in have for f in need))


def extract_detail(conn, out: Path, manifest: dict, progress=None) -> None:
    """Write txn__*.json and manifest["transaction_detail"]. Never fails the run."""
    detail = manifest.setdefault("transaction_detail", {})
    wheres: dict[str, str] = {}

    def pull(obj: str, wanted: list[str], where: str, label: str | None = None) -> None:
        key = label or obj
        if progress:
            progress(f"transaction detail: {key}")
        try:
            have = conn.describe_fields(obj)
            fields = [f for f in wanted if f in have]
            n = conn.count(obj, where)
            if n > MAX_RECORDS:
                detail[key] = {"status": "too_many", "count": n}
                manifest["warnings"].append(
                    f"{key}: {n:,} records is above the {MAX_RECORDS:,} limit, so the detail was not extracted")
                return
            records = conn.query_all(obj, fields, where)
        except ObjectNotFound:
            detail[key] = {"status": "missing", "count": 0}
            return
        except ApiLimitExceeded:
            raise
        except Exception as e:  # noqa: BLE001 - the detail is an add-on: never fail the run
            detail[key] = {"status": "error", "count": 0, "error": f"{e.__class__.__name__}: {str(e)[:300]}"}
            manifest["warnings"].append(f"{key} detail could not be extracted ({e.__class__.__name__})")
            return
        (out / f"txn__{key}.json").write_text(json.dumps(records, indent=1, default=str))
        detail[key] = {"status": "extracted", "count": len(records), "fields": fields}

    for obj, fields, parts in DETAIL:
        try:
            have = conn.describe_fields(obj)
        except ObjectNotFound:
            detail[obj] = {"status": "missing", "count": 0}
            continue
        except ApiLimitExceeded:
            raise
        except Exception:  # noqa: BLE001
            have = set()
        wheres[obj] = _where(parts, have)
        pull(obj, fields, wheres[obj])

    q = wheres.get("SBQQ__Quote__c")
    if detail.get("SBQQ__Quote__c", {}).get("status") == "extracted":
        sub = f"SELECT Id FROM SBQQ__Quote__c{' WHERE ' + q if q else ''}"
        pull("SBQQ__QuoteLine__c", QUOTE_LINE_FIELDS, f"SBQQ__Quote__c IN ({sub})")
        pull("Opportunity", ["Id", "Name", "StageName", "IsClosed", "IsWon", "CloseDate"],
             f"Id IN (SELECT SBQQ__Opportunity2__c FROM SBQQ__Quote__c{' WHERE ' + q if q else ''})")
    c = wheres.get("Contract")
    if detail.get("Contract", {}).get("status") == "extracted":
        pull("Account", ["Id", "Name"], f"Id IN (SELECT AccountId FROM Contract{' WHERE ' + c if c else ''})")


# ====================================================================== readiness
def _d(v) -> date | None:
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _n(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def load(run_dir: Path) -> dict[str, list[dict]] | None:
    ext = Path(run_dir) / "extract"
    try:
        manifest = json.loads((ext / "manifest.json").read_text())
    except (OSError, ValueError):
        return None
    detail = manifest.get("transaction_detail")
    if not detail:
        return None
    out = {}
    for key, meta in detail.items():
        f = ext / f"txn__{key}.json"
        out[key] = json.loads(f.read_text()) if meta.get("status") == "extracted" and f.exists() else []
    return out


def as_of_date(manifest: dict) -> date:
    """The day 'active' and 'renews soon' are measured from: the extract day, or the
    snapshot date a demo/export folder declares (so sample data does not go stale)."""
    return (_d((manifest.get("org") or {}).get("data_as_of")) or _d(manifest.get("extracted_at"))
            or datetime.now(timezone.utc).date())


FLAG_TEXT = {
    "no_product": ("block", "Line has no product (the product was probably deleted)"),
    "product_missing": ("block", "Product not in the extracted catalog"),
    "no_price": ("block", "Line without a net price"),
    "product_inactive": ("review", "Inactive product: reactivate in Revenue Cloud or swap"),
    "mdq": ("review", "Multi-year price steps (MDQ): build as a ramp schedule"),
    "usage": ("review", "Usage-based: cannot be backdated, start usage at cut-over"),
    "evergreen": ("review", "Evergreen: needs an Evergreen selling model"),
    "renewal_in_progress": ("review", "Renewal already quoted in CPQ: finish it there or recreate in Revenue Cloud"),
    "amendment_in_progress": ("review", "Amendment quote open in CPQ: finish or cancel before cut-over"),
    "amended": ("info", "Amended: collapsed to today's quantities"),
    "bundle": ("info", "Bundle: needs the bundle structure in the Revenue Cloud catalog"),
    "renews_soon": ("info", f"Ends within {RENEWAL_WINDOW_DAYS} days"),
}

DECISIONS = ["Migrate automatically", "Migrate with review", "Renew in Revenue Cloud",
             "Contract record only", "Fix data first"]
DECISION_TEXT = {
    "Migrate automatically": "Rebuilt as one activated Revenue Cloud order from today's position.",
    "Migrate with review": "Migrated as an order once each flagged case has an agreed treatment.",
    "Renew in Revenue Cloud": f"Ends within {RENEWAL_WINDOW_DAYS} days: create the renewal in Revenue Cloud "
                              "instead of migrating the current term.",
    "Contract record only": "No live subscription lines: keep the Contract record, nothing to assetize.",
    "Fix data first": "Blocked: correct the CPQ data, then re-run the extract.",
}
QUOTE_TEXT = {
    "Close before cut-over, else recreate": "Win or close it before the quote freeze; if still open at "
                                            "cut-over, recreate and reprice it in Revenue Cloud.",
    "Recreate after contracts migrate": "Amendment or renewal of a CPQ contract: redo it on the migrated asset.",
    "Order in CPQ before cut-over": "Accepted or won: order it in CPQ so the contract exists before cut-over.",
    "Archive (expired)": "Past its expiration date: not migrated.",
    "Archive (rejected or lost)": "Rejected, denied or the opportunity is lost: not migrated.",
    "Archive (no lines)": "Empty quote: not migrated.",
}
URGENCY = ["Fix data first", "Migrate with review", "Renew in Revenue Cloud", "Contract record only",
           "Migrate automatically"]
QUOTE_ACTIONS = ["Close before cut-over, else recreate", "Recreate after contracts migrate",
                 "Order in CPQ before cut-over", "Archive (expired)", "Archive (rejected or lost)",
                 "Archive (no lines)"]


def readiness(ds) -> dict | None:
    data = load(ds.run_dir)
    if data is None:
        return None
    today = as_of_date(ds.manifest)
    products = {p["Id"]: p for p in ds.get("Product2")}
    sub_fields = set((ds.manifest.get("transaction_detail") or {}).get("SBQQ__Subscription__c", {}).get("fields") or [])
    accounts = {a["Id"]: a.get("Name") or a["Id"] for a in data.get("Account", [])}
    opps = {o["Id"]: o for o in data.get("Opportunity", [])}

    def pname(pid):
        p = products.get(pid)
        return (f"{p.get('Name')} ({p['ProductCode']})" if p and p.get("ProductCode") else
                (p or {}).get("Name") or f"[not in catalog {pid}]")

    # ---- open quotes first (contracts look at amendment / renewal quotes)
    lines_by_quote = defaultdict(list)
    for ln in data.get("SBQQ__QuoteLine__c", []):
        lines_by_quote[ln.get("SBQQ__Quote__c")].append(ln)
    quotes = []
    open_amendments = Counter()
    for q in data.get("SBQQ__Quote__c", []):
        if q.get("SBQQ__Ordered__c"):
            continue
        lines = lines_by_quote.get(q["Id"], [])
        n_lines = int(_n(q.get("SBQQ__LineItemCount__c"))) if q.get("SBQQ__LineItemCount__c") is not None else len(lines)
        status = q.get("SBQQ__Status__c") or ""
        opp = opps.get(q.get("SBQQ__Opportunity2__c")) or {}
        exp = _d(q.get("SBQQ__ExpirationDate__c"))
        typ = q.get("SBQQ__Type__c") or "Quote"
        notes = []
        if opp.get("IsClosed") and opp.get("IsWon") or status == "Accepted":
            action = "Order in CPQ before cut-over"
            notes.append("Won or accepted but not ordered yet")
        elif opp.get("IsClosed") or status in ("Rejected", "Denied"):
            action = "Archive (rejected or lost)"
        elif exp and exp < today:
            action = "Archive (expired)"
        elif not n_lines:
            action = "Archive (no lines)"
        elif typ in ("Amendment", "Renewal"):
            action = "Recreate after contracts migrate"
            notes.append(f"{typ} of a CPQ contract: redo it on the migrated Revenue Cloud asset")
        else:
            action = "Close before cut-over, else recreate"
        if action.startswith(("Close", "Recreate")):
            if typ == "Amendment" and q.get("SBQQ__MasterContract__c"):
                open_amendments[q["SBQQ__MasterContract__c"]] += 1
            if any(ln.get("SBQQ__SegmentKey__c") or ln.get("SBQQ__SegmentIndex__c") for ln in lines):
                notes.append("Has multi-year price steps (MDQ): rebuild as a ramp")
            missing = {ln.get("SBQQ__Product__c") for ln in lines} - set(products) - {None}
            if missing:
                notes.append(f"{len(missing)} product(s) not in the extracted catalog")
        quotes.append({
            "id": q["Id"], "name": q.get("Name"), "account": accounts.get(q.get("SBQQ__Account__c"))
            or q.get("SBQQ__Account__c") or "", "type": typ, "status": status,
            "primary": bool(q.get("SBQQ__Primary__c")), "lines": n_lines,
            "net_amount": _n(q.get("SBQQ__NetAmount__c")), "currency": q.get("CurrencyIsoCode") or "",
            "expires": str(exp or ""), "opportunity": opp.get("Name") or "",
            "opportunity_stage": opp.get("StageName") or "", "action": action, "notes": notes,
            "account_id": q.get("SBQQ__Account__c"), "start": str(_d(q.get("SBQQ__StartDate__c")) or ""),
            "end": str(_d(q.get("SBQQ__EndDate__c")) or ""), "term": q.get("SBQQ__SubscriptionTerm__c"),
            "line_detail": [{"product_id": ln.get("SBQQ__Product__c"), "product": pname(ln.get("SBQQ__Product__c")),
                             "quantity": _n(ln.get("SBQQ__Quantity__c")), "net_price": ln.get("SBQQ__NetPrice__c"),
                             "unit_price": None if ln.get("SBQQ__NetPrice__c") is None else round(
                                 _n(ln["SBQQ__NetPrice__c"]) / (_n(ln.get("SBQQ__ProrateMultiplier__c")) or 1), 4),
                             "start": str(_d(ln.get("SBQQ__StartDate__c")) or ""),
                             "end": str(_d(ln.get("SBQQ__EndDate__c")) or ""),
                             "segment": ln.get("SBQQ__SegmentIndex__c")} for ln in lines]})

    # ---- contracts and their subscriptions
    subs_by_contract = defaultdict(list)
    for s in data.get("SBQQ__Subscription__c", []):
        term = _d(s.get("SBQQ__TerminatedDate__c"))
        end = _d(s.get("SBQQ__EndDate__c"))
        if (term and term <= today) or (end and end < today):
            continue
        subs_by_contract[s.get("SBQQ__Contract__c")].append(s)
    sub_by_id = {s["Id"]: s for s in data.get("SBQQ__Subscription__c", [])}

    def root(s):
        seen = set()
        while s.get("SBQQ__RevisedSubscription__c") and s["SBQQ__RevisedSubscription__c"] in sub_by_id \
                and s["Id"] not in seen:
            seen.add(s["Id"])
            s = sub_by_id[s["SBQQ__RevisedSubscription__c"]]
        return s.get("SBQQ__RevisedSubscription__c") or s["Id"]

    contracts, lines_out = [], []
    for c in data.get("Contract", []):
        end = _d(c.get("EndDate"))
        if (c.get("Status") and c["Status"] != "Activated") or (end and end < today):
            continue
        subs = subs_by_contract.get(c["Id"], [])
        flags = Counter()
        groups = defaultdict(list)
        for s in subs:
            groups[(root(s), s.get("SBQQ__SegmentKey__c") or "", s.get("SBQQ__SegmentIndex__c") or "")].append(s)
            p = products.get(s.get("SBQQ__Product__c"))
            if "SBQQ__Product__c" not in sub_fields:
                pass  # field not readable: reported in "warnings", not blamed on the data
            elif not s.get("SBQQ__Product__c"):
                flags["no_product"] += 1
            elif not p:
                flags["product_missing"] += 1
            elif p.get("IsActive") is False:
                flags["product_inactive"] += 1
            if s.get("SBQQ__NetPrice__c") is None and "SBQQ__NetPrice__c" in sub_fields:
                flags["no_price"] += 1
            if s.get("SBQQ__SegmentKey__c") or s.get("SBQQ__SegmentIndex__c"):
                flags["mdq"] += 1
            if "usage" in str(s.get("SBQQ__ChargeType__c") or (p or {}).get("SBQQ__ChargeType__c") or "").lower():
                flags["usage"] += 1
            if "evergreen" in str(s.get("SBQQ__SubscriptionType__c") or s.get("SBQQ__ProductSubscriptionType__c")
                                  or "").lower():
                flags["evergreen"] += 1
            if s.get("SBQQ__RevisedSubscription__c"):
                flags["amended"] += 1
            if s.get("SBQQ__RequiredById__c"):
                flags["bundle"] += 1
        if c.get("SBQQ__Evergreen__c") or (subs and not end):
            flags["evergreen"] = max(flags["evergreen"], 1)
        if c.get("SBQQ__RenewalQuoted__c"):
            flags["renewal_in_progress"] += 1
        if open_amendments.get(c["Id"]):
            flags["amendment_in_progress"] += open_amendments[c["Id"]]
        if end and (end - today).days <= RENEWAL_WINDOW_DAYS:
            flags["renews_soon"] += 1

        value, n_lines = 0.0, 0
        for (_rid, _seg_key, seg_idx), grp in groups.items():
            qty = sum(_n(s.get("SBQQ__Quantity__c")) for s in grp)
            val = sum(_n(s.get("SBQQ__NetPrice__c")) * _n(s.get("SBQQ__Quantity__c")) for s in grp)
            first = min(grp, key=lambda s: str(s.get("SBQQ__StartDate__c") or ""))
            value += val
            if qty <= 0:
                continue  # fully removed by amendments
            n_lines += 1
            lines_out.append({
                "contract": c.get("ContractNumber") or c["Id"], "contract_id": c["Id"],
                "account": accounts.get(c.get("AccountId")) or c.get("AccountId") or "",
                "product": pname(first.get("SBQQ__Product__c")), "quantity": qty,
                "net_value": round(val, 2), "start": str(_d(first.get("SBQQ__StartDate__c")) or ""),
                "end": str(max((_d(s.get("SBQQ__EndDate__c")) for s in grp if s.get("SBQQ__EndDate__c")),
                               default="") or ""),
                "segment": first.get("SBQQ__SegmentLabel__c") or (seg_idx and f"Segment {seg_idx}") or "",
                "source_records": len(grp), "billing_frequency": first.get("SBQQ__BillingFrequency__c") or "",
                "charge_type": first.get("SBQQ__ChargeType__c") or "",
                # for the load files: ids, and the price per pricing term (CPQ net prices are prorated
                # over the line's dates; SBQQ__ProrateMultiplier__c = line length / product term)
                "product_id": first.get("SBQQ__Product__c"), "account_id": c.get("AccountId"),
                "subscription_ids": [s["Id"] for s in grp],
                "unit_price": round(sum(_n(s.get("SBQQ__NetPrice__c")) / (_n(s.get("SBQQ__ProrateMultiplier__c")) or 1)
                                        * _n(s.get("SBQQ__Quantity__c")) for s in grp) / qty, 4),
                "currency": c.get("CurrencyIsoCode") or "",
                "evergreen": "evergreen" in str(first.get("SBQQ__SubscriptionType__c")
                                                or first.get("SBQQ__ProductSubscriptionType__c") or "").lower()
                             or (not first.get("SBQQ__EndDate__c") and bool(c.get("SBQQ__Evergreen__c"))),
            })

        severities = {FLAG_TEXT[f][0] for f in flags}
        if "block" in severities:
            decision = "Fix data first"
        elif not subs:
            decision = "Contract record only"
        elif flags.get("renews_soon"):
            decision = "Renew in Revenue Cloud"
        elif "review" in severities:
            decision = "Migrate with review"
        else:
            decision = "Migrate automatically"
        contracts.append({
            "id": c["Id"], "number": c.get("ContractNumber") or c.get("Name") or c["Id"],
            "account": accounts.get(c.get("AccountId")) or c.get("AccountId") or "",
            "start": str(_d(c.get("StartDate")) or ""), "end": str(end or ""),
            "days_left": (end - today).days if end else None,
            "subscriptions": len(subs), "lines": n_lines, "net_value": round(value, 2),
            "account_id": c.get("AccountId"), "renewal_term": c.get("SBQQ__RenewalTerm__c") or c.get("ContractTerm"),
            "currency": c.get("CurrencyIsoCode") or "",
            "flags": {f: n for f, n in flags.items()},
            "reasons": [FLAG_TEXT[f][1] + (f" ({n})" if n > 1 else "") for f, n in
                        sorted(flags.items(), key=lambda kv: ["block", "review", "info"].index(FLAG_TEXT[kv[0]][0]))],
            "decision": decision,
        })

    # ---- active assets (products owned outright: one-time sales)
    assets = []
    for a in data.get("Asset", []):
        end = _d(a.get("UsageEndDate"))
        if a.get("Status") in ("Obsolete", "Returned") or (end and end < today):
            continue
        p = products.get(a.get("Product2Id"))
        assets.append({
            "id": a["Id"], "name": a.get("Name"), "account": accounts.get(a.get("AccountId"))
            or a.get("AccountId") or "", "product": pname(a.get("Product2Id")) if a.get("Product2Id") else "",
            "quantity": _n(a.get("Quantity")), "status": a.get("Status") or "",
            "child": bool(a.get("SBQQ__RequiredByAsset__c")), "product_id": a.get("Product2Id"),
            "account_id": a.get("AccountId"), "price": a.get("Price"), "currency": a.get("CurrencyIsoCode") or "",
            "purchased": str(_d(a.get("PurchaseDate")) or ""),
            "decision": "Fix data first" if a.get("Product2Id") and not p else
                        "Migrate with its account's order" if a.get("Product2Id") else "Review (no product)",
        })

    by_decision = Counter(c["decision"] for c in contracts)
    by_action = Counter(q["action"] for q in quotes)
    flag_totals = Counter()
    for c in contracts:
        flag_totals.update({f: 1 for f in c["flags"]})
    warnings = []
    det = ds.manifest.get("transaction_detail") or {}
    for key, needed in (("SBQQ__Subscription__c", ("SBQQ__Contract__c", "SBQQ__Product__c", "SBQQ__Quantity__c",
                                                    "SBQQ__NetPrice__c", "SBQQ__EndDate__c")),
                        ("Contract", ("AccountId", "EndDate", "Status")),
                        ("SBQQ__Quote__c", ("SBQQ__Status__c", "SBQQ__ExpirationDate__c"))):
        meta = det.get(key) or {}
        if meta.get("status") != "extracted":
            if meta:
                warnings.append(f"{key} detail not available ({meta.get('status')}): readiness is incomplete")
            continue
        unread = [f for f in needed if f not in (meta.get("fields") or [])]
        if unread:
            warnings.append(f"{key}: {', '.join(unread)} not readable by the integration user, so checks "
                            "that need them were skipped")
    result = {
        "as_of": str(today),
        "warnings": warnings,
        "detail": ds.manifest.get("transaction_detail", {}),
        # most urgent first: data fixes, then review, then renewals by end date
        "contracts": sorted(contracts, key=lambda c: (URGENCY.index(c["decision"]), c["days_left"] or 10**6)),
        "lines": lines_out,
        "quotes": sorted(quotes, key=lambda q: (QUOTE_ACTIONS.index(q["action"]), q["expires"] or "9999")),
        "assets": assets,
        "summary": {
            "contracts": len(contracts),
            "by_decision": {d: by_decision.get(d, 0) for d in DECISIONS},
            "contract_flags": {f: flag_totals[f] for f in FLAG_TEXT if flag_totals.get(f)},
            "subscriptions": sum(c["subscriptions"] for c in contracts),
            "lines": len(lines_out),
            "net_value": round(sum(c["net_value"] for c in contracts), 2),
            "currencies": sorted({c["currency"] for c in contracts if c["currency"]}),
            "quotes": len(quotes),
            "by_action": {a: by_action.get(a, 0) for a in QUOTE_ACTIONS},
            "quotes_to_recreate": sum(by_action.get(a, 0) for a in QUOTE_ACTIONS[:2]),
            "assets": len(assets),
        },
    }
    result["recommendation"] = recommend(result["summary"])
    return result


def recommend(s: dict) -> dict:
    n = s["contracts"]
    dec = s["by_decision"]
    hard = dec["Fix data first"] + dec["Migrate with review"]
    soon = dec["Renew in Revenue Cloud"]
    if not n:
        return {"option": "-", "title": "No active contracts",
                "why": ["Nothing is live in CPQ, so Revenue Cloud starts with new business only."]}
    share = hard / n
    why = [(f"{n:,} active contract(s); {hard:,} ({share:.0%}) need review or a data fix; "
            f"{soon:,} end within {RENEWAL_WINDOW_DAYS} days.")]
    blocked = dec["Fix data first"]
    if blocked:
        why.append(f"Fix the data behind the {blocked:,} blocked contract(s) first: they cannot be migrated as they are.")
    if n > 5000 or (share > 0.3 and hard >= 50):  # a handful of review cases can be done by hand
        why.append("A large or complex book is safer to move contract by contract at renewal than in one weekend.")
        return {"option": "A", "title": "Migrate at renewal", "why": why}
    if soon:
        why.append(f"Migrate the rest in one cut-over; renew the {soon:,} contract(s) ending soon directly in "
                   "Revenue Cloud instead of migrating and renewing them straight away.")
        return {"option": "C", "title": "Hybrid: one cut-over, near-term renewals in Revenue Cloud", "why": why}
    why.append("The book is small and clean enough to rebuild every contract as an activated order in one cut-over.")
    return {"option": "B", "title": "One-time cut-over", "why": why}


def findings(rd: dict | None, finding) -> list[dict]:
    """Findings for assess.findings(); `finding` is assess._finding."""
    if not rd:
        return []
    s, out = rd["summary"], []
    dec = s["by_decision"]
    blocked = [c for c in rd["contracts"] if c["decision"] == "Fix data first"]
    if blocked:
        out.append(finding("High", "Transactions", f"{len(blocked)} active contract(s) cannot migrate until data is fixed",
                           "Lines have no product, point at a product missing from the catalog, or have no net "
                           "price.",
                           [f"{c['number']} ({c['account']}): {'; '.join(c['reasons'][:2])}" for c in blocked],
                           "Fix the subscription data in CPQ, then re-run the extract."))
    if dec["Migrate with review"]:
        flags = s["contract_flags"]
        out.append(finding("Medium", "Transactions",
                           f"{dec['Migrate with review']} active contract(s) need review before migration",
                           "They can be migrated, but each needs a decision (price steps, usage, evergreen, "
                           "quotes in progress...).",
                           [f"{FLAG_TEXT[f][1]}: {n} contract(s)" for f, n in flags.items()
                            if FLAG_TEXT[f][0] == "review"],
                           "Agree the treatment per case in the cut-over plan."))
    if s["quotes_to_recreate"]:
        out.append(finding("Medium", "Transactions",
                           f"{s['quotes_to_recreate']} open quote(s) to close before cut-over or recreate",
                           "Open CPQ quotes do not move by themselves: close them before the quote freeze, or "
                           "recreate them in Revenue Cloud so they are repriced.",
                           [f"{a}: {n}" for a, n in s["by_action"].items() if n], "Set a quote freeze date."))
    r = rd["recommendation"]
    if r["option"] != "-":
        out.append(finding("Low", "Transactions", f"Recommended cut-over: option {r['option']} - {r['title']}",
                           " ".join(r["why"]), [], "Confirm with the client."))
    return out

