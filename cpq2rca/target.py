"""Target (Revenue Cloud) org check and lookup resolution. Read-only.

    cpq2rca resolve --out RUN --target sf:ALIAS

1. Same org or separate org? Compares the target's org id with the CPQ extract's. For a
   separate org the load files are rebuilt with tokens for Account, Product2 and Contract.
2. Catalog readiness: the price book, Product Selling Models, products and price book
   entries the load files need. Selling models are matched by name, or else by type, term
   and unit, so a differently named model with the same meaning still resolves.
3. Fills in load/lookups.csv and writes load/resolved/<file>.json for every file whose tokens
   all resolved (ready to post); the others list what is missing.
4. Required custom fields on Order, OrderItem, Quote and QuoteLineItem in the target that the
   load files do not set (a target org can add its own).

Writes target_check.json and Target_Check.xlsx in the run folder.
"""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import loadfiles
from .connectors.base import ApiLimitExceeded, ObjectNotFound
from .loadfiles import TOKEN_RE

LOAD_OBJECTS = ("Order", "OrderItem", "Quote", "QuoteLineItem")


def _query(conn, obj, wanted, where="", notes=None):
    try:
        have = conn.describe_fields(obj)
        return conn.query_all(obj, [f for f in wanted if f in have], where)
    except ObjectNotFound:
        if notes is not None:
            notes.append(f"{obj} not found in the target org")
        return []
    except ApiLimitExceeded:
        raise
    except Exception as e:  # noqa: BLE001
        if notes is not None:
            notes.append(f"{obj} could not be read ({e.__class__.__name__}: {str(e)[:200]})")
        return []


def _norm(s) -> str:
    return " ".join(str(s or "").lower().replace("-", " ").split())


def read_catalog(conn, notes: list[str]) -> dict:
    return {
        "Pricebook2": _query(conn, "Pricebook2", ["Id", "Name", "IsStandard", "IsActive"], "", notes),
        "ProductSellingModel": _query(conn, "ProductSellingModel",
                                      ["Id", "Name", "SellingModelType", "PricingTerm", "PricingTermUnit", "Status"],
                                      "", notes),
        "Product2": _query(conn, "Product2", ["Id", "ProductCode", "Name", "IsActive"], "", notes),
        "PricebookEntry": _query(conn, "PricebookEntry", ["Id", "Product2Id", "Pricebook2Id", "ProductSellingModelId",
                                                          "CurrencyIsoCode", "IsActive", "UnitPrice"], "", notes),
    }


def _psm_index(psms: list[dict]) -> dict[str, dict]:
    """Model name -> PSM record, by name, else by meaning (type, term, unit)."""
    out = {}
    for p in psms:
        if (p.get("Status") or "Active") != "Active":
            continue
        out.setdefault(_norm(p.get("Name")), p)
        kind = p.get("SellingModelType")
        if kind == "OneTime":
            out.setdefault(_norm("One-Time"), p)
        elif kind in ("TermDefined", "Evergreen"):
            term, unit = p.get("PricingTerm"), p.get("PricingTermUnit")
            try:
                term = int(float(term or 1))
            except (TypeError, ValueError):
                term = 1
            from .rca_fields import UNIT_NAME
            period = UNIT_NAME.get(unit, unit) if term == 1 else f"{term} {unit}"
            out.setdefault(_norm(f"{'Evergreen' if kind == 'Evergreen' else 'Term'} {period}"), p)
    return out


def resolve(run_dir: str | Path, cat: dict, accounts: dict[str, str], same_org: bool,
            account_names: dict[str, str], product_codes: dict[str, str]) -> dict:
    """accounts: target account name -> id (separate org only)."""
    load = Path(run_dir) / "load"
    manifest = json.loads((load / "manifest.json").read_text())
    books = [b for b in cat["Pricebook2"] if b.get("IsActive") is not False]
    book = next((b for b in books if b.get("IsStandard")), books[0] if books else None)
    psm = _psm_index(cat["ProductSellingModel"])
    prod_by_code = {p["ProductCode"]: p for p in cat["Product2"] if p.get("ProductCode")}
    pbe = defaultdict(list)
    for e in cat["PricebookEntry"]:
        if e.get("IsActive") is not False:
            pbe[(e.get("Product2Id"), e.get("ProductSellingModelId"))].append(e)

    values, why = {}, {}
    for x in manifest["lookups"]:
        t, kind, key = x["token"], x["kind"], x["key"]
        v, reason = None, ""
        if kind == "Pricebook2":
            v, reason = (book["Id"], "") if book else (None, "No active price book in the target")
        elif kind == "ProductSellingModel":
            p = psm.get(_norm(key))
            v, reason = (p["Id"], "") if p else (None, f"No active selling model '{key}'")
        elif kind == "PricebookEntry":
            code, model, cur = (key.split("|") + ["", "", ""])[:3]
            prod, p = prod_by_code.get(code), psm.get(_norm(model))
            if not prod:
                reason = f"Product {code} not in the target catalog"
            elif not p:
                reason = f"No active selling model '{model}'"
            else:
                cands = [e for e in pbe.get((prod["Id"], p["Id"]), [])
                         if not book or e.get("Pricebook2Id") == book["Id"]]
                cands = [e for e in cands if cur in ("", "default") or (e.get("CurrencyIsoCode") or cur) == cur] or []
                v, reason = (cands[0]["Id"], "") if cands else (
                    None, f"No active price book entry for {code} with '{model}'" + (f" in {cur}" if cur else ""))
        elif kind == "Product2":
            code = product_codes.get(key)
            prod = prod_by_code.get(code) if code else None
            v, reason = (prod["Id"], "") if prod else (None, f"Product {code or key} not in the target catalog")
        elif kind == "Account":
            name = account_names.get(key)
            v = accounts.get(name) if name else None
            reason = "" if v else f"Account '{name or key}' not found by name in the target"
        values[t] = v
        if not v:
            why[t] = reason

    # lookups.csv with the target ids filled in
    with open(load / "lookups.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["token", "kind", "key", "what it is", "used by", "target id (fill in)", "not resolved because"])
        for x in manifest["lookups"]:
            w.writerow([x["token"], x["kind"], x["key"], x["note"], x["used_by"], values.get(x["token"]) or "",
                        why.get(x["token"], "")])

    out_dir = load / "resolved"
    if out_dir.exists():
        for f in out_dir.glob("**/*.json"):
            f.unlink()
    files = []
    for p in manifest["payloads"]:
        text = (load / p["file"]).read_text()
        missing = sorted({m.group(0) for m in TOKEN_RE.finditer(text) if not values.get(m.group(0))})
        if not missing:
            for t, v in values.items():
                if v:
                    text = text.replace(t, v)
            dest = out_dir / p["file"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text)
        files.append({"file": p["file"], "source": p["source"], "account": p["account"], "status": p["status"],
                      "resolved": not missing, "missing": [f"{t}: {why.get(t, '')}" for t in missing]})
    # catalog gaps are printed in CI logs: no account names there (they stay in lookups.csv)
    gaps = defaultdict(int)
    for t, r in why.items():
        gaps["Accounts not found by name in the target" if t.startswith("{{Account:") else r] += 1
    return {"pricebook": book, "values": values, "unresolved": why, "files": files,
            "catalog_gaps": [f"{g} ({n})" if n > 1 else g for g, n in sorted(gaps.items())],
            "resolved_files": sum(1 for f in files if f["resolved"])}


def _in_use(run_dir: Path) -> set[str]:
    """CPQ product ids on live subscriptions, assets and quote lines (from the transaction extract)."""
    used = set()
    for name, field in (("SBQQ__Subscription__c", "SBQQ__Product__c"), ("Asset", "Product2Id"),
                        ("SBQQ__QuoteLine__c", "SBQQ__Product__c")):
        f = run_dir / "extract" / f"txn__{name}.json"
        if f.exists():
            used |= {r.get(field) for r in json.loads(f.read_text()) if r.get(field)}
    return used


def catalog_match(products: list[dict], cat: dict, in_use: set[str]) -> dict:
    """Every CPQ product compared with the Revenue Cloud catalog by product code:
    found? active? a selling model of the kind it needs? an active price book entry with that model?"""
    from .rca_fields import product_selling_model

    books = [b for b in cat["Pricebook2"] if b.get("IsActive") is not False]
    book = next((b for b in books if b.get("IsStandard")), books[0] if books else None)
    psm_by_id = {p["Id"]: p for p in cat["ProductSellingModel"]}
    psm = _psm_index(cat["ProductSellingModel"])
    by_code = defaultdict(list)
    for p in cat["Product2"]:
        if p.get("ProductCode"):
            by_code[_norm(p["ProductCode"])].append(p)
    pbes = defaultdict(list)
    for e in cat["PricebookEntry"]:
        if e.get("IsActive") is not False and (not book or e.get("Pricebook2Id") == book["Id"]):
            pbes[e.get("Product2Id")].append(e)
    rows = []
    for p in products:
        code = p.get("ProductCode")
        need = product_selling_model(p)
        row = {"code": code or "", "name": p.get("Name") or "", "cpq_active": p.get("IsActive") is not False,
               "in_use": p["Id"] in in_use, "selling_model": need["name"], "target_id": "", "status": "", "detail": ""}
        hits = by_code.get(_norm(code)) if code else None
        if not code:
            row["status"], row["detail"] = "No product code", "Give it a product code in CPQ so it can be matched"
        elif not hits:
            row["status"], row["detail"] = "Missing", "Not in the Revenue Cloud catalog"
        else:
            t = next((h for h in hits if h.get("IsActive") is not False), hits[0])
            row["target_id"] = t["Id"]
            entries = pbes.get(t["Id"], [])
            models = {psm_by_id[e["ProductSellingModelId"]].get("Name") for e in entries
                      if e.get("ProductSellingModelId") in psm_by_id}
            want = psm.get(_norm(need["name"]))
            if len(hits) > 1:
                row["detail"] = f"{len(hits)} products share this code in the target; "
            if t.get("IsActive") is False:
                row["status"] = "Inactive in target"
                row["detail"] += "Activate it in Revenue Cloud"
            elif not want:
                row["status"] = "Selling model missing"
                row["detail"] += f"No active selling model '{need['name']}' in the target"
            elif not any(e.get("ProductSellingModelId") == want["Id"] for e in entries):
                row["status"] = "No price book entry"
                row["detail"] += (f"No active entry with '{want.get('Name')}' in "
                                  f"{(book or {}).get('Name') or 'the price book'}"
                                  + (f" (has: {', '.join(sorted(m for m in models if m))})" if models else ""))
            else:
                row["status"] = "Ready"
                row["detail"] = row["detail"].rstrip("; ")
        rows.append(row)
    order = ["Missing", "No product code", "Selling model missing", "No price book entry", "Inactive in target",
             "Ready"]
    rows.sort(key=lambda r: (not r["in_use"], order.index(r["status"]), r["code"]))
    target_codes = {_norm(c) for c in by_code}
    cpq_codes = {_norm(p.get("ProductCode")) for p in products if p.get("ProductCode")}
    counts = defaultdict(int)
    for r in rows:
        counts[r["status"]] += 1
    return {"rows": rows, "by_status": {k: counts[k] for k in order if counts[k]},
            "in_use": {k: sum(1 for r in rows if r["in_use"] and r["status"] == k) for k in order
                       if any(r["in_use"] and r["status"] == k for r in rows)},
            "cpq_products": len(rows), "target_only": len(target_codes - cpq_codes)}


def required_fields(conn, notes: list[str]) -> list[dict]:
    """Required custom fields the target adds on the load objects, that the load files do not set."""
    out = []
    for obj in LOAD_OBJECTS:
        try:
            fields = conn.describe(obj)
        except ObjectNotFound:
            continue
        except ApiLimitExceeded:
            raise
        except Exception as e:  # noqa: BLE001
            notes.append(f"{obj} could not be described ({e.__class__.__name__})")
            continue
        for f in fields:
            if f.get("required") and f.get("custom"):
                out.append({"object": obj, "field": f["name"], "label": f.get("label"), "type": f.get("type")})
    return out


def check(conn, run_dir: str | Path, target_label: str = "", logo=None) -> dict:
    from .model import Dataset

    run_dir = Path(run_dir)
    if not (run_dir / "load" / "manifest.json").exists():
        raise SystemExit(f"No load files in {run_dir}: run 'cpq2rca run' or 'cpq2rca analyse' first")
    notes: list[str] = []
    org = conn.org_info()
    src = json.loads((run_dir / "extract" / "manifest.json").read_text())["org"]
    same_org = bool(org.get("org_id")) and org.get("org_id") == src.get("org_id")
    analysis = json.loads((run_dir / "analysis.json").read_text())
    ds = Dataset(run_dir)
    m = loadfiles.build(ds, analysis, same_org=same_org)  # tokens for ids when the target is another org
    analysis["load"] = {k: m[k] for k in ("summary", "payloads", "skipped", "manual", "same_org")}
    (run_dir / "analysis.json").write_text(json.dumps(analysis, indent=1, default=str))

    cat = read_catalog(conn, notes)
    txn_accounts = run_dir / "extract" / "txn__Account.json"
    account_names = ({a["Id"]: a.get("Name") for a in json.loads(txn_accounts.read_text())}
                     if txn_accounts.exists() else {})
    accounts = {}
    if not same_org and account_names:
        names = sorted({n for n in account_names.values() if n})
        for i in range(0, len(names), 100):
            chunk = ", ".join("'" + n.replace("\\", "\\\\").replace("'", "\\'") + "'" for n in names[i:i + 100])
            for a in _query(conn, "Account", ["Id", "Name"], f"Name IN ({chunk})", notes):
                accounts.setdefault(a.get("Name"), a["Id"])
    product_codes = {p["Id"]: p.get("ProductCode") for p in ds.get("Product2")}
    res = resolve(run_dir, cat, accounts, same_org, account_names, product_codes)
    match = catalog_match(ds.get("Product2"), cat, _in_use(run_dir))
    req = required_fields(conn, notes)
    set_fields = set()
    for p in m["payloads"]:
        for r in json.loads((run_dir / "load" / p["file"]).read_text())["graph"]["records"]:
            set_fields |= {(r["record"]["attributes"]["type"], f) for f in r["record"]}
    req = [r for r in req if (r["object"], r["field"]) not in set_fields]

    result = {
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "target": target_label,
        "target_org": {k: org.get(k) for k in ("org_id", "org_name", "edition", "is_sandbox", "instance_url")},
        "same_org": same_org, "notes": notes,
        "catalog": {"pricebook": (res["pricebook"] or {}).get("Name"),
                    "selling_models": [p.get("Name") for p in cat["ProductSellingModel"]],
                    "products": len(cat["Product2"]), "price_book_entries": len(cat["PricebookEntry"])},
        "lookups": {"total": len(res["values"]), "resolved": sum(1 for v in res["values"].values() if v),
                    "unresolved": [{"token": t, "reason": r} for t, r in sorted(res["unresolved"].items())]},
        "files": res["files"], "resolved_files": res["resolved_files"],
        "catalog_gaps": res["catalog_gaps"], "required_custom_fields": req, "product_match": match,
    }
    (run_dir / "target_check.json").write_text(json.dumps(result, indent=1))
    write_workbook(result, run_dir / "Target_Check.xlsx", logo)
    return result


def write_workbook(result: dict, path: Path, logo=None) -> Path:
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
    ws["B6"] = "Revenue Cloud Target Check"
    ws["B6"].font = Font(size=18, bold=True, color=NAVY)
    t = result["target_org"]
    ws["B7"] = f"{t.get('org_name') or ''}  |  checked {result['checked_at']}  |  {COMPANY}"
    ws["B7"].font = Font(italic=True, color="5B6573")
    c, lk = result["catalog"], result["lookups"]
    rows = [("Target org", f"{t.get('org_name') or ''} ({'sandbox' if t.get('is_sandbox') else t.get('edition') or ''})"),
            ("Same org as CPQ", "Yes" if result["same_org"] else "No - ids are matched by product code and account name"),
            ("Price book used", c["pricebook"] or "none found"), ("Selling models in the target", len(c["selling_models"])),
            ("Products / price book entries", f"{c['products']} / {c['price_book_entries']}"),
            ("Lookups resolved", f"{lk['resolved']} of {lk['total']}"),
            ("CPQ products ready in Revenue Cloud",
             f"{result['product_match']['by_status'].get('Ready', 0)} of {result['product_match']['cpq_products']}"),
            ("Load files ready to post", f"{result['resolved_files']} of {len(result['files'])}"),
            ("Required custom fields not in the load files", len(result["required_custom_fields"]))]
    for i, (k, v) in enumerate(rows, 9):
        ws.cell(row=i, column=2, value=k).font = Font(bold=True, color=NAVY)
        ws.cell(row=i, column=2).fill = PatternFill("solid", fgColor=LIGHT)
        ws.cell(row=i, column=3, value=v)
    for i, n in enumerate(result["catalog_gaps"] + result["notes"], 9 + len(rows) + 1):
        ws.cell(row=i, column=2, value=f"To fix: {n}")
    ws.column_dimensions["B"].width = 44
    ws.column_dimensions["C"].width = 50
    _sheet(wb, "Load Files", ["File", "Source", "Account", "Status", "Ready to post", "Missing"],
           [(f["file"], f["source"], f["account"], f["status"], "Yes" if f["resolved"] else "No",
             "\n".join(f["missing"])) for f in result["files"]], [34, 28, 24, 10, 10, 90])
    _sheet(wb, "Product Match", ["Product code", "Product", "Active in CPQ", "In use", "Selling model needed",
                                 "Status", "Revenue Cloud product id", "Detail"],
           [(r["code"], r["name"], "Yes" if r["cpq_active"] else "No", "Yes" if r["in_use"] else "No",
             r["selling_model"], r["status"], r["target_id"], r["detail"]) for r in result["product_match"]["rows"]],
           [18, 34, 10, 8, 20, 20, 22, 60])
    _sheet(wb, "Unresolved", ["Token", "Why"], [(u["token"], u["reason"]) for u in lk["unresolved"]], [60, 80])
    _sheet(wb, "Required Fields", ["Object", "Field", "Label", "Type"],
           [(r["object"], r["field"], r["label"], r["type"]) for r in result["required_custom_fields"]],
           [16, 34, 30, 12])
    wb.save(path)
    return path
