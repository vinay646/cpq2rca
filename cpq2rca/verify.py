"""Verify what the loads created in Revenue Cloud against CPQ. Read-only.

    cpq2rca verify catalog --out RUN --target sf:ALIAS
    cpq2rca verify rules   --out RUN --target sf:ALIAS

Catalog: every active CPQ product is in Revenue Cloud with the same name, family, product type and selling model,
its standard price matches CPQ's, it is in a catalog category (or product search cannot find it), and every bundle
has its options with the same group, quantity, required / selected-by-default and price-included settings.

Product rules: every bundle with translated rules has its constraint model, the model is active, its product
associations are complete, and the model text in the org holds every translated rule.

Each check is a row with expected and found values. Writes RUN/<area>/verify.json and Verify_<Area>.xlsx.
CPQ values in the reports are client data: the CLI prints counts only.
"""
from __future__ import annotations

import base64
import binascii
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .catalog_load import MARK, _norm, _q
from .rca_fields import product_selling_model


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class _Checks:
    def __init__(self):
        self.rows: list[dict] = []

    def add(self, area: str, item: str, check: str, expected, found, ok: bool | None, note: str = ""):
        self.rows.append({"area": area, "item": item, "check": check, "expected": "" if expected is None else expected,
                          "found": "" if found is None else found, "ok": ok, "note": note})

    def eq(self, area, item, check, expected, found, note="", soft=False):
        ok = _same(expected, found)
        if soft and not ok:  # a record the org already had: the tool did not create or change it
            self.add(area, item, check, expected, found, None, "existing record in the org, not changed by the tool: "
                                                              "differs from CPQ, decide whether to update it")
            return
        self.add(area, item, check, expected, found, ok, note)

    def summary(self) -> dict:
        by = defaultdict(lambda: {"passed": 0, "failed": 0, "info": 0})
        for r in self.rows:
            by[r["area"]]["passed" if r["ok"] else "info" if r["ok"] is None else "failed"] += 1
        failed = sum(v["failed"] for v in by.values())
        return {"passed": sum(v["passed"] for v in by.values()), "failed": failed,
                "by_area": dict(by), "verdict": "All checks passed" if not failed else f"{failed} check(s) failed"}


def _same(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    try:
        return abs(float(a) - float(b)) < 0.005
    except (TypeError, ValueError):
        return _norm(a) == _norm(b)


def _save(run_dir: Path, area: str, res: dict, logo=None) -> dict:
    out = Path(run_dir) / area
    out.mkdir(parents=True, exist_ok=True)
    (out / "verify.json").write_text(json.dumps(res, indent=1, default=str))
    _workbook(res, out / f"Verify_{area.capitalize()}.xlsx", logo)
    return res


# ------------------------------------------------------------------ catalog
def catalog(conn, ds, run_dir: Path, target_label: str = "", logo=None) -> dict:
    c = _Checks()
    errors: list[str] = []
    prods = _q(conn, "Product2", ["Id", "Name", "ProductCode", "ExternalId", "Family", "IsActive", "Type",
                                  "IsAssetizable"])
    if prods is None:
        errors.append("Product2 could not be read in the target org")
        prods = []
    by_marker = {p["ExternalId"][len(MARK):]: p for p in prods if (p.get("ExternalId") or "").startswith(MARK)}
    by_code = {_norm(p["ProductCode"]): p for p in prods if p.get("ProductCode")}
    psm = {m["Id"]: m for m in _q(conn, "ProductSellingModel", ["Id", "Name", "SellingModelType", "PricingTerm",
                                                                 "PricingTermUnit"]) or []}
    psmo = defaultdict(list)
    for o in _q(conn, "ProductSellingModelOption", ["Id", "Product2Id", "ProductSellingModelId", "IsDefault"]) or []:
        psmo[o["Product2Id"]].append(o)
    books = _q(conn, "Pricebook2", ["Id", "IsStandard", "IsActive"]) or []
    std = next((b for b in books if b.get("IsStandard")), None)
    pbes = defaultdict(list)
    for e in _q(conn, "PricebookEntry", ["Id", "Product2Id", "Pricebook2Id", "ProductSellingModelId", "UnitPrice",
                                         "IsActive", "CurrencyIsoCode"]) or []:
        if std and e.get("Pricebook2Id") == std["Id"] and e.get("IsActive") is not False:
            pbes[e["Product2Id"]].append(e)
    in_cat = {x.get("ProductId") for x in _q(conn, "ProductCategoryProduct", ["Id", "ProductId"]) or []}
    groups = {g["Id"]: g for g in _q(conn, "ProductComponentGroup", ["Id", "Name", "Code", "ParentProductId",
                                                                     "MinBundleComponents", "MaxBundleComponents"])
              or []}
    prcs = defaultdict(list)
    for r in _q(conn, "ProductRelatedComponent", ["Id", "ParentProductId", "ChildProductId", "ProductComponentGroupId",
                                                  "Quantity", "MinQuantity", "MaxQuantity", "IsComponentRequired",
                                                  "IsDefaultComponent", "DoesBundlePriceIncludeChild"]) or []:
        prcs[r.get("ParentProductId")].append(r)

    cpq_std = next((b for b in ds.get("Pricebook2") if b.get("IsStandard")), None)
    cpq_price = {e["Product2Id"]: e for e in ds.get("PricebookEntry")
                 if cpq_std and e.get("Pricebook2Id") == cpq_std["Id"] and e.get("IsActive") is not False}
    options = ds.get("SBQQ__ProductOption__c")
    bundles = {o.get("SBQQ__ConfiguredSKU__c") for o in options}
    products = [p for p in ds.get("Product2") if p.get("IsActive") is not False]
    rca_of = {}
    for p in products:
        label = f"{p.get('ProductCode') or p.get('Name')}"
        t = by_marker.get(p["Id"]) or (by_code.get(_norm(p.get("ProductCode"))) if p.get("ProductCode") else None)
        c.add("Products", label, "In Revenue Cloud", "yes", "yes" if t else "no", bool(t),
              "" if t else "not loaded: run Products > Create")
        if not t:
            continue
        rca_of[p["Id"]] = t["Id"]
        ours = (t.get("ExternalId") or "").startswith(MARK)
        soft = not ours
        if not ours:
            c.add("Products", label, "Created by the tool", "yes", "no (already in the org)", None,
                  "the org had this product code: not changed by the tool")
        c.eq("Products", label, "Name", p.get("Name"), t.get("Name"), soft=soft)
        if p.get("Family") or t.get("Family"):
            c.eq("Products", label, "Family", p.get("Family"), t.get("Family"), soft=soft)
        c.eq("Products", label, "Active", True, t.get("IsActive"), soft=soft)
        if p["Id"] in bundles and "Type" in t:
            c.eq("Products", label, "Product type", "Bundle", t.get("Type"), soft=soft)
        m = product_selling_model(p)
        opts = psmo.get(t["Id"]) or []
        models = [psm.get(o.get("ProductSellingModelId")) or {} for o in opts]
        want = (m["selling_model_type"], None if m["selling_model_type"] == "OneTime" else m["pricing_term_unit"])
        hit = next((x for x in models if x.get("SellingModelType") == want[0]
                    and (want[1] is None or _norm(x.get("PricingTermUnit")) == _norm(want[1]))), None)
        c.add("Selling models", label, "Selling model", m["name"],
              ", ".join(x.get("Name") or "?" for x in models) or "none", bool(hit) or (None if soft else False))
        if m["selling_model_type"] != "OneTime" and "IsAssetizable" in t:
            c.eq("Products", label, "Assetizable (amend, renew, cancel)", True, t.get("IsAssetizable"), soft=soft)
        e = cpq_price.get(p["Id"])
        rows = pbes.get(t["Id"]) or []
        pick = next((r for r in rows if hit and r.get("ProductSellingModelId") == hit.get("Id")), rows[0] if rows else None)
        if not std:
            c.add("Prices", label, "Standard price", (e or {}).get("UnitPrice"), "no standard price book", False)
        elif not pick:
            c.add("Prices", label, "Standard price", (e or {}).get("UnitPrice"), "no active entry", None if soft else False,
                  "price book entry missing")
        else:
            c.eq("Prices", label, "Standard price", float((e or {}).get("UnitPrice") or 0), pick.get("UnitPrice"),
                 "" if e else "no CPQ standard price: 0 expected", soft=soft)
            if hit and pick.get("ProductSellingModelId") != hit.get("Id"):
                c.add("Prices", label, "Price uses the product's selling model", hit.get("Name"),
                      psm.get(pick.get("ProductSellingModelId"), {}).get("Name"), None if soft else False)
        if in_cat or ours:
            c.add("Catalog", label, "In a catalog category (findable in product search)", "yes",
                  "yes" if t["Id"] in in_cat else "no", (t["Id"] in in_cat) or (None if soft else False),
                  "" if t["Id"] in in_cat else "product search, Quick Add and Browse Catalogs cannot find it")

    feats = {f["Id"]: f for f in ds.get("SBQQ__ProductFeature__c")}
    by_bundle = defaultdict(list)
    for o in options:
        by_bundle[o.get("SBQQ__ConfiguredSKU__c")].append(o)
    cpq_prod = {p["Id"]: p for p in ds.get("Product2")}
    for b, opts in by_bundle.items():
        parent = rca_of.get(b)
        bp = cpq_prod.get(b) or {}
        blabel = bp.get("ProductCode") or bp.get("Name") or b
        if not parent:
            continue
        found = prcs.get(parent) or []
        for o in opts:
            child = rca_of.get(o.get("SBQQ__OptionalSKU__c"))
            cp = cpq_prod.get(o.get("SBQQ__OptionalSKU__c")) or {}
            olabel = f"{blabel} > {cp.get('ProductCode') or cp.get('Name') or o.get('Name')}"
            if not child:
                c.add("Bundles", olabel, "Option in the bundle", "yes", "product not in Revenue Cloud", None,
                      "inactive or missing option product: left out on purpose")
                continue
            r = next((x for x in found if x.get("ChildProductId") == child), None)
            c.add("Bundles", olabel, "Option in the bundle", "yes", "yes" if r else "no", bool(r))
            if not r:
                continue
            f = feats.get(o.get("SBQQ__Feature__c")) or {}
            g = groups.get(r.get("ProductComponentGroupId")) or {}
            c.eq("Bundles", olabel, "Group (CPQ feature)", f.get("Name") or "Components", g.get("Name"))
            c.eq("Bundles", olabel, "Quantity", float(o.get("SBQQ__Quantity__c") or 1), r.get("Quantity"))
            c.eq("Bundles", olabel, "Required", bool(o.get("SBQQ__Required__c")), r.get("IsComponentRequired"))
            c.eq("Bundles", olabel, "Selected by default", bool(o.get("SBQQ__Selected__c") or o.get("SBQQ__Required__c")),
                 r.get("IsDefaultComponent"))
            c.eq("Bundles", olabel, "Price included in the bundle", bool(o.get("SBQQ__Bundled__c")),
                 r.get("DoesBundlePriceIncludeChild"))
            for fld, rf in (("SBQQ__MinQuantity__c", "MinQuantity"), ("SBQQ__MaxQuantity__c", "MaxQuantity")):
                if o.get(fld) is not None:
                    c.eq("Bundles", olabel, rf.replace("Quantity", " quantity"), float(o[fld]), r.get(rf))
        for fid, f in {o.get("SBQQ__Feature__c"): feats.get(o.get("SBQQ__Feature__c")) for o in opts}.items():
            if not f:
                continue
            g = next((x for x in groups.values() if x.get("ParentProductId") == parent
                      and (x.get("Code") == f"{MARK}{fid}" or _norm(x.get("Name")) == _norm(f.get("Name")))), None)
            glabel = f"{blabel} > {f.get('Name')}"
            c.add("Bundles", glabel, "Group exists", "yes", "yes" if g else "no", bool(g))
            if g:
                for fld, rf in (("SBQQ__MinOptionCount__c", "MinBundleComponents"),
                                ("SBQQ__MaxOptionCount__c", "MaxBundleComponents")):
                    if f.get(fld) is not None:
                        c.eq("Bundles", glabel, "Min options" if "Min" in fld else "Max options", int(f[fld]), g.get(rf))
    res = {"area": "catalog", "at": _now(), "target": target_label, "summary": c.summary(), "checks": c.rows,
           "errors": errors}
    return _save(run_dir, "catalog", res, logo)


# ------------------------------------------------------------------ product rules
def _model_text(raw) -> str:
    if not raw:
        return ""
    try:
        txt = base64.b64decode(raw, validate=True).decode()
        if "type " in txt or "constraint(" in txt:
            return txt
    except (binascii.Error, ValueError, UnicodeDecodeError):
        pass
    return str(raw)


def rules(conn, ds, run_dir: Path, target_label: str = "", logo=None) -> dict:
    from .rules_load import translate

    c = _Checks()
    errors: list[str] = []
    tr = translate(ds)
    sets = {(s.get("Description") or "")[len(MARK):]: s
            for s in _q(conn, "ExpressionSet", ["Id", "ApiName", "Description"]) or []
            if (s.get("Description") or "").startswith(MARK)}
    versions = defaultdict(list)
    for v in _q(conn, "ExpressionSetVersion", ["Id", "ApiName", "ExpressionSetId", "IsActive"]) or []:
        versions[v.get("ExpressionSetId")].append(v)

    def text_of(api_name):  # long-text / base64 field: read one version at a time, never fail the whole check
        if not api_name:
            return ""
        try:
            rows = _q(conn, "ExpressionSetDefinitionVersion", ["Id", "DeveloperName", "ConstraintModel"],
                      f"DeveloperName = '{api_name}'") or []
        except Exception as e:  # noqa: BLE001
            errors.append(f"Model text of {api_name} could not be read: {str(e)[:120]}")
            return ""
        raw = next((r.get("ConstraintModel") for r in rows if r.get("DeveloperName") == api_name), "") or ""
        if isinstance(raw, str) and raw.startswith("/services/data/") and hasattr(conn, "get_blob"):
            try:  # a blob field: the query gives its link
                raw = conn.get_blob(raw)
            except Exception as e:  # noqa: BLE001
                errors.append(f"Model text of {api_name} could not be read: {str(e)[:120]}")
                return ""
        return _model_text(raw)
    objs = defaultdict(list)
    for o in _q(conn, "ExpressionSetConstraintObj", ["Id", "ExpressionSetId", "ConstraintModelTag",
                                                    "ConstraintModelTagType"]) or []:
        objs[o.get("ExpressionSetId")].append(o)
    for m in tr["models"]:
        label = f"Bundle {m['bundle']}"
        s = sets.get(m["bundle_id"])
        c.add("Constraint models", label, "Constraint model exists", m["api_name"], (s or {}).get("ApiName") or "no",
              bool(s), "" if s else "run Product rules > Create")
        if not s:
            continue
        vs = versions.get(s["Id"]) or []
        active = next((v for v in vs if v.get("IsActive")), None)
        c.add("Constraint models", label, "Active", "yes", "yes" if active else "no", bool(active),
              "" if active else "activate it in Constraint Builder (the model text may not compile)")
        want = {p["type"] for p in m["parts"]} | {r["relation"] for p in m["parts"] for r in p["relations"]}
        have = {o.get("ConstraintModelTag") for o in objs.get(s["Id"]) or []}
        miss = sorted(want - have)
        c.add("Constraint models", label, "Product associations (types and ports)", len(want),
              len(want & have), not miss, ("missing: " + ", ".join(miss)) if miss else "")
        text = text_of((active or (vs[0] if vs else {})).get("ApiName"))
        c.add("Constraint models", label, "Model text readable", "yes",
              f"{len(text)} characters" if text else "no", None if not text else True,
              "" if text else "the org did not return the model text: rule checks are skipped")
        if text and "constraint(" not in text and "type " not in text:
            errors.append(f"Model text of a model does not look like CML (starts {text[:12]!r}...)")
        for it in m["items"]:
            if it["status"] not in ("Translated", "Partly"):
                c.add("Rules", f"{label}: {it['source']}", "Rule in the model", "manual", "not translated", None,
                      "; ".join(it.get("notes") or []) or "rebuild by hand")
                continue
            stmts = [x for x in it.get("cml") or [] if x.strip()]
            present = bool(text) and all(" ".join(x.split()) in " ".join(text.split()) for x in stmts)
            c.add("Rules", f"{label}: {it['source']}", "Rule in the model", "yes",
                  "yes" if present else ("model text not readable" if not text else "no"),
                  present if text else None)
    for u in tr.get("unplaced") or []:
        c.add("Rules", u.get("source", "rule"), "Rule in a model", "manual", "not translated", None,
              "; ".join(u.get("notes") or []) or "rebuild by hand")
    res = {"area": "rules", "at": _now(), "target": target_label, "summary": c.summary(), "checks": c.rows,
           "errors": errors,
           "note": "Checks the models, their associations and rule text. Behaviour (each rule firing in the "
                   "configurator) is checked by opening the bundles in Revenue Cloud."}
    return _save(run_dir, "rules", res, logo)


# ------------------------------------------------------------------ report
def _workbook(res: dict, path: Path, logo=None) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    from .report.branding import logo_path

    wb = Workbook()
    ws = wb.active
    ws.title = "Checks"
    start = 1
    lg = logo_path(logo)
    if lg:
        from openpyxl.drawing.image import Image
        img = Image(str(lg))
        img.height, img.width = 40, int(40 * img.width / max(img.height, 1))
        ws.add_image(img, "A1")
        ws.row_dimensions[1].height = 34
        start = 3
    s = res["summary"]
    ws.cell(start, 1, f"Verify {res['area']}: {s['verdict']} ({s['passed']} passed, {s['failed']} failed)").font = \
        Font(bold=True, size=12)
    ws.cell(start + 1, 1, f"{res['at']} {res.get('target') or ''}")
    hdr = ["Result", "Area", "Item", "Check", "Expected (CPQ)", "Found (Revenue Cloud)", "Note"]
    for j, h in enumerate(hdr, 1):
        cell = ws.cell(start + 3, j, h)
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="16365C")
    red, green = PatternFill("solid", fgColor="FDE2E1"), PatternFill("solid", fgColor="E3F4EA")
    rows = sorted(res["checks"], key=lambda r: (r["ok"] is not False, r["area"], r["item"]))
    for i, r in enumerate(rows, start + 4):
        vals = ["FAIL" if r["ok"] is False else "pass" if r["ok"] else "info", r["area"], r["item"], r["check"],
                str(r["expected"]), str(r["found"]), r["note"]]
        for j, v in enumerate(vals, 1):
            ws.cell(i, j, v)
        if r["ok"] is not None:
            ws.cell(i, 1).fill = green if r["ok"] else red
    for j, w in enumerate([8, 16, 40, 34, 26, 26, 50], 1):
        ws.column_dimensions[ws.cell(1, j).column_letter].width = w
    ws.freeze_panes = ws.cell(start + 4, 1)
    wb.save(path)
