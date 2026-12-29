"""Reconciliation: compare what is in Revenue Cloud after the load with what the load
files intended (and so with CPQ). Read-only against the target org.

Orders are matched by OrderReferenceNumber = CPQ-<contract number> (see loadfiles.py),
lines and assets by product code (so it also works when the target is a different org),
recreated quotes by their name suffix " (from CPQ)".

Per order: Not loaded / Draft (not activated) / Match / Mismatch, with every difference
(missing or extra product, quantity, unit price x quantity, end date). Per account and
product: asset quantity after activation against the activated orders' quantity.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .connectors.base import ApiLimitExceeded, ObjectNotFound
from .loadfiles import ORDER_PREFIX, QUOTE_SUFFIX, TOKEN_RE

log = logging.getLogger(__name__)
TOLERANCE = 0.01  # 1% on values, to absorb rounding of unit prices

_ORDERS = f"OrderReferenceNumber LIKE '{ORDER_PREFIX}%'"
_QUOTES = f"Name LIKE '%{QUOTE_SUFFIX}'"
QUERIES = [
    ("Order", ["Id", "OrderReferenceNumber", "Name", "Status", "AccountId", "EffectiveDate", "ContractId"], _ORDERS),
    ("OrderItem", ["Id", "OrderId", "Product2Id", "Quantity", "UnitPrice", "ServiceDate", "EndDate"],
     f"OrderId IN (SELECT Id FROM Order WHERE {_ORDERS})"),
    ("Product2", ["Id", "ProductCode", "Name"], ""),
    ("Asset", ["Id", "AccountId", "Product2Id", "Quantity", "CurrentQuantity", "LifecycleStartDate",
               "LifecycleEndDate", "Status"], f"AccountId IN (SELECT AccountId FROM Order WHERE {_ORDERS})"),
    ("Quote", ["Id", "Name", "Status"], _QUOTES),
    ("QuoteLineItem", ["Id", "QuoteId"], f"QuoteId IN (SELECT Id FROM Quote WHERE {_QUOTES})"),
]


def read_target(conn) -> tuple[dict[str, list[dict]], list[str]]:
    data, notes = {}, []
    for obj, wanted, where in QUERIES:
        try:
            have = conn.describe_fields(obj)
            data[obj] = conn.query_all(obj, [f for f in wanted if f in have], where)
        except ObjectNotFound:
            data[obj] = []
            notes.append(f"{obj} not found in the target org")
        except ApiLimitExceeded:
            raise
        except Exception as e:  # noqa: BLE001 - report and carry on with the rest
            data[obj] = []
            notes.append(f"{obj} could not be read ({e.__class__.__name__}: {str(e)[:200]})")
    return data, notes


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(1.0, TOLERANCE * max(abs(a), abs(b)))


def reconcile(run_dir: str | Path, target: dict[str, list[dict]], notes: list[str] | None = None,
              target_label: str = "") -> dict:
    run_dir = Path(run_dir)
    load = run_dir / "load"
    manifest = json.loads((load / "manifest.json").read_text())
    analysis = json.loads((run_dir / "analysis.json").read_text())
    src_code = {}
    p = run_dir / "extract" / "Product2.json"
    if p.exists():
        src_code = {r["Id"]: r.get("ProductCode") or r.get("Name") or r["Id"] for r in json.loads(p.read_text())}
    cpq_value = {f"Contract {c['number']}": c["net_value"]
                 for c in ((analysis.get("transactions") or {}).get("contracts") or [])}
    tgt_code = {r["Id"]: r.get("ProductCode") or r.get("Name") or r["Id"] for r in target.get("Product2", [])}
    orders = {o.get("OrderReferenceNumber"): o for o in target.get("Order", [])}
    items_by_order = defaultdict(list)
    for it in target.get("OrderItem", []):
        items_by_order[it.get("OrderId")].append(it)

    def code_of(pid):
        if not pid:
            return "?"
        m = TOKEN_RE.fullmatch(str(pid))
        if m:  # cross-org: the token carries the CPQ product id
            return src_code.get(m.group(2)) or m.group(2)
        return src_code.get(pid) or tgt_code.get(pid) or pid

    order_rows, line_rows, expected_assets = [], [], defaultdict(float)
    for p in manifest["payloads"]:
        if p["kind"] != "order":
            continue
        body = json.loads((load / p["file"]).read_text())
        recs = body["graph"]["records"]
        head = recs[0]["record"]
        ref = head.get("OrderReferenceNumber")
        exp = defaultdict(lambda: {"qty": 0.0, "value": 0.0, "end": ""})
        for r in recs[1:]:
            rec = r["record"]
            e = exp[code_of(rec.get("Product2Id"))]
            e["qty"] += _f(rec.get("Quantity"))
            e["value"] += _f(rec.get("Quantity")) * _f(rec.get("UnitPrice"))
            e["end"] = max(e["end"], rec.get("EndDate") or "")
        o = orders.get(ref)
        diffs = []
        if not o:
            status = "Not loaded"
        else:
            act = defaultdict(lambda: {"qty": 0.0, "value": 0.0, "end": ""})
            for it in items_by_order.get(o["Id"], []):
                a = act[tgt_code.get(it.get("Product2Id")) or it.get("Product2Id")]
                a["qty"] += _f(it.get("Quantity"))
                a["value"] += _f(it.get("Quantity")) * _f(it.get("UnitPrice"))
                a["end"] = max(a["end"], str(it.get("EndDate") or "")[:10])
            for code in sorted(set(exp) | set(act)):
                e, a = exp.get(code), act.get(code)
                problem = []
                if not a:
                    problem.append("missing in Revenue Cloud")
                elif not e:
                    problem.append("not in the load file")
                else:
                    if not _close(e["qty"], a["qty"]):
                        problem.append(f"quantity {a['qty']:g} instead of {e['qty']:g}")
                    if not _close(e["value"], a["value"]):
                        problem.append(f"value {a['value']:,.2f} instead of {e['value']:,.2f}")
                    if e["end"] and a["end"] and e["end"] != a["end"]:
                        problem.append(f"ends {a['end']} instead of {e['end']}")
                line_rows.append({"order": ref, "product": code, "expected_qty": e["qty"] if e else 0,
                                  "loaded_qty": a["qty"] if a else 0, "expected_value": round(e["value"], 2) if e else 0,
                                  "loaded_value": round(a["value"], 2) if a else 0,
                                  "status": "Match" if not problem else "Mismatch", "difference": "; ".join(problem)})
                if problem:
                    diffs.append(f"{code}: {'; '.join(problem)}")
            if o.get("Status") != "Activated":
                status = "Draft (not activated)"
            else:
                status = "Mismatch" if diffs else "Match"
                for code, e in exp.items():
                    expected_assets[(o.get("AccountId"), code)] += e["qty"]
        order_rows.append({"order": ref, "source": p["source"], "account": p["account"], "file": p["file"],
                           "status": status, "expected_lines": len(recs) - 1,
                           "loaded_lines": len(items_by_order.get(o["Id"], [])) if o else 0,
                           "expected_value": round(sum(e["value"] for e in exp.values()), 2),
                           "cpq_net_value": cpq_value.get(p["source"]), "differences": diffs})

    loaded = defaultdict(float)
    for a in target.get("Asset", []):
        q = a.get("CurrentQuantity") if a.get("CurrentQuantity") is not None else a.get("Quantity")
        loaded[(a.get("AccountId"), tgt_code.get(a.get("Product2Id")) or a.get("Product2Id"))] += _f(q)
    asset_rows = []
    for (acct, code), qty in sorted(expected_assets.items(), key=lambda kv: (str(kv[0][0]), kv[0][1])):
        got = loaded.get((acct, code), 0.0)
        asset_rows.append({"account_id": acct, "product": code, "expected_qty": qty, "asset_qty": got,
                           "status": "Match" if _close(qty, got) else ("Missing" if not got else "Mismatch")})

    quotes = {q.get("Name"): q for q in target.get("Quote", [])}
    qlines = defaultdict(int)
    for ln in target.get("QuoteLineItem", []):
        qlines[ln.get("QuoteId")] += 1
    quote_rows = []
    for p in manifest["payloads"]:
        if p["kind"] != "quote":
            continue
        body = json.loads((load / p["file"]).read_text())
        name = body["graph"]["records"][0]["record"].get("Name")
        q = quotes.get(name)
        got = qlines.get(q["Id"], 0) if q else 0
        quote_rows.append({"quote": name, "source": p["source"], "account": p["account"], "load_status": p["status"],
                           "status": "Not loaded" if not q else ("Match" if got == p["lines"] else "Mismatch"),
                           "expected_lines": p["lines"], "loaded_lines": got})

    by = defaultdict(int)
    for r in order_rows:
        by[r["status"]] += 1
    loaded_any = any(r["status"] != "Not loaded" for r in order_rows)
    summary = {
        "orders": len(order_rows), "by_status": dict(by),
        "assets_checked": len(asset_rows), "asset_mismatches": sum(1 for r in asset_rows if r["status"] != "Match"),
        "quotes": len(quote_rows), "quotes_loaded": sum(1 for r in quote_rows if r["status"] != "Not loaded"),
        "expected_value": round(sum(r["expected_value"] for r in order_rows), 2),
        "loaded_value": round(sum(r["loaded_value"] for r in line_rows), 2),
        "verdict": ("Nothing loaded yet" if not loaded_any else
                    "All orders match" if by.get("Match") == len(order_rows) and not any(
                        r["status"] != "Match" for r in asset_rows) else "Differences to resolve"),
    }
    result = {"reconciled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "target": target_label,
              "notes": notes or [], "summary": summary, "orders": order_rows, "lines": line_rows,
              "assets": asset_rows, "quotes": quote_rows}
    (run_dir / "reconciliation.json").write_text(json.dumps(result, indent=1))
    return result


def write_workbook(result: dict, path: str | Path, org_name: str = "", logo=None) -> Path:
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Font, PatternFill

    from .report.branding import COMPANY, LIGHT, NAVY, logo_path
    from .report.xlsx_report import _sheet

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    lp = logo_path(logo, warn=True)
    if lp:
        img = XLImage(str(lp))
        img.height, img.width = 47, 200
        ws.add_image(img, "B2")
    ws["B6"] = "CPQ to Revenue Cloud Reconciliation"
    ws["B6"].font = Font(size=18, bold=True, color=NAVY)
    ws["B7"] = f"{org_name}  |  reconciled {result['reconciled_at']}  |  {COMPANY}"
    ws["B7"].font = Font(italic=True, color="5B6573")
    s = result["summary"]
    rows = [("Verdict", s["verdict"]), ("Orders in the load files", s["orders"]),
            *[(f"Orders: {k}", v) for k, v in s["by_status"].items()],
            ("Asset checks (account x product)", s["assets_checked"]), ("Asset differences", s["asset_mismatches"]),
            ("Quotes in the load files", s["quotes"]), ("Quotes found", s["quotes_loaded"]),
            ("Expected value (unit price x qty)", s["expected_value"]), ("Loaded value", s["loaded_value"])]
    for i, (k, v) in enumerate(rows, 9):
        ws.cell(row=i, column=2, value=k).font = Font(bold=True, color=NAVY)
        ws.cell(row=i, column=2).fill = PatternFill("solid", fgColor=LIGHT)
        ws.cell(row=i, column=3, value=v)
    for i, n in enumerate(result.get("notes") or [], 9 + len(rows) + 1):
        ws.cell(row=i, column=2, value=f"Note: {n}")
    ws.column_dimensions["B"].width = 38
    ws.column_dimensions["C"].width = 28
    _sheet(wb, "Orders", ["Order reference", "Source", "Account", "Status", "Expected lines", "Loaded lines",
                          "Expected value", "CPQ net value", "Differences", "Load file"],
           [(r["order"], r["source"], r["account"], r["status"], r["expected_lines"], r["loaded_lines"],
             r["expected_value"], r["cpq_net_value"], "; ".join(r["differences"]), r["file"]) for r in result["orders"]],
           [22, 26, 24, 20, 9, 9, 12, 12, 60, 30])
    _sheet(wb, "Order Lines", ["Order reference", "Product", "Expected qty", "Loaded qty", "Expected value",
                               "Loaded value", "Status", "Difference"],
           [(r["order"], r["product"], r["expected_qty"], r["loaded_qty"], r["expected_value"], r["loaded_value"],
             r["status"], r["difference"]) for r in result["lines"]], [22, 24, 10, 10, 12, 12, 10, 60])
    _sheet(wb, "Assets", ["Account (target id)", "Product", "Expected qty", "Asset qty", "Status"],
           [(r["account_id"], r["product"], r["expected_qty"], r["asset_qty"], r["status"]) for r in result["assets"]],
           [22, 24, 12, 12, 10])
    _sheet(wb, "Quotes", ["Quote", "Source", "Account", "Load status", "Status", "Expected lines", "Loaded lines"],
           [(r["quote"], r["source"], r["account"], r["load_status"], r["status"], r["expected_lines"],
             r["loaded_lines"]) for r in result["quotes"]], [36, 26, 24, 12, 12, 10, 10])
    path = Path(path)
    wb.save(path)
    return path


def run(conn, run_dir: str | Path, target_label: str = "", logo=None) -> dict:
    run_dir = Path(run_dir)
    if not (run_dir / "load" / "manifest.json").exists():
        raise SystemExit(f"No load files in {run_dir}: run 'cpq2rca run' or 'cpq2rca analyse' first")
    target, notes = read_target(conn)
    result = reconcile(run_dir, target, notes, target_label)
    org = json.loads((run_dir / "analysis.json").read_text())["summary"].get("org", {}).get("org_name", "")
    write_workbook(result, run_dir / "Reconciliation.xlsx", org, logo)
    return result
