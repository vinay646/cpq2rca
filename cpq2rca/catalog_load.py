"""Catalog load into Revenue Cloud, with rollback.

    cpq2rca catalog plan     --out RUN --target sf:ALIAS   (read-only: what would be created)
    cpq2rca catalog apply    --out RUN --target sf:ALIAS   (creates the records)
    cpq2rca catalog rollback --out RUN --target sf:ALIAS   (deletes what the tool created)

What is created, in this order (Revenue Cloud Product Catalog Management):
  1. ProductSellingModel     only the models the CPQ products need that the target lacks
                             (matched by name or by type, term and unit)
  2. Product2                one per active CPQ product; Type = Bundle for CPQ bundles
  3. ProductSellingModelOption   product <-> its selling model (the default option)
  4. PricebookEntry          standard price book, CPQ list price, with the selling model
  5. ProductComponentGroup   one per CPQ product feature (plus "Components" for options
                             without a feature); min/max option counts as cardinality
  6. ProductRelatedComponent one per CPQ product option: quantity, min/max, required,
                             selected by default, bundled (price included in the bundle)

Rollback safety: every product the tool creates carries ExternalId "cpq2rca:<CPQ product
id>" and every component group Code "cpq2rca:<CPQ feature id>". Rollback finds them by
those markers in the target org (it does not need the run folder's ledger), deletes their
components, groups, price book entries and selling-model options first, then the products,
then the selling models the ledger says were created here and nothing uses any more.
Records the org already had (same product code) are never changed or deleted.

Resume: if a load stops part-way (a timeout, a limit, a record rejected), running Create again does not
duplicate anything. Products created earlier are kept and only their missing parts are added: selling-model
option, price book entry, component groups and components, catalog category link. The catalog and its
categories are reused. The plan shows these products as "Resume" with what will be added.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .connectors.base import ObjectNotFound
from .rca_fields import product_selling_model

MARK = "cpq2rca:"
ACODE = "CPQ2RCA_"  # attribute records: Code (Name for picklists) starts with this
# records created as Draft and activated once their children exist (Help: picklists, classifications)
ACTIVATE_AFTER = {"AttributePicklistValue": "AttributePicklist", "ProductClassificationAttr": "ProductClassification"}
CATALOG_NAME = "CPQ Migrated Products"
PBE_TABLE = "Price_Book_Entry_Decision_Table_v2"  # new products fail in the configurator until it is refreshed
STEPS = ("ProductSellingModel", "ProductCatalog", "ProductCategory", "AttributePicklist", "AttributePicklistValue", "AttributeDefinition",
         "ProductClassification", "ProductClassificationAttr", "Product2", "ProductSellingModelOption", "PricebookEntry",
         "ProductComponentGroup", "ProductRelatedComponent", "ProductCategoryProduct")


def _ident(s) -> str:
    return "_".join(w.upper() for w in __import__("re").findall(r"[A-Za-z0-9]+", str(s or ""))) or "X"


def _norm(s) -> str:
    return " ".join(str(s or "").lower().replace("-", " ").split())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _q(conn, obj, fields, where=""):
    try:
        have = conn.describe_fields(obj)
    except ObjectNotFound:
        return []
    return conn.query_all(obj, [f for f in fields if f in have], where)


def _fields(conn, obj) -> set[str]:
    try:
        return conn.describe_fields(obj)
    except ObjectNotFound:
        return set()


# ------------------------------------------------------------------ target state
def read_target(conn) -> dict:
    t = {
        "psm": _q(conn, "ProductSellingModel", ["Id", "Name", "SellingModelType", "PricingTerm", "PricingTermUnit",
                                                "Status"]),
        "products": _q(conn, "Product2", ["Id", "Name", "ProductCode", "ExternalId", "IsActive"]),
        "books": _q(conn, "Pricebook2", ["Id", "Name", "IsStandard", "IsActive"]),
        "rel_types": _q(conn, "ProductRelationshipType", ["Id", "Name", "MainProductRoleCat",
                                                          "AssociatedProductRoleCat"]),
        "attr_defs": _q(conn, "AttributeDefinition", ["Id", "DeveloperName", "Code", "DataType"]),
    }
    t["fields"] = {o: _fields(conn, o) for o in STEPS}
    t["existing"] = _existing_parts(conn, t["products"])
    return t


def _existing_parts(conn, products: list[dict]) -> dict:
    """What an earlier load already created under the products it made (ExternalId marker), so a load that
    stopped part-way can be resumed: only the missing selling-model options, price book entries, component
    groups, components and category links are created. Read only when such products exist."""
    pid = {p["Id"] for p in products if (p.get("ExternalId") or "").startswith(MARK)}
    out = {"psmo": set(), "pbe": set(), "groups": {}, "components": set(), "category_links": set(),
           "catalog": None, "categories": {}}
    cat = next((c for c in _q(conn, "ProductCatalog", ["Id", "Code"]) if c.get("Code") == f"{ACODE}CATALOG"), None)
    if cat:
        out["catalog"] = cat["Id"]
        out["categories"] = {c["Code"]: c["Id"] for c in _q(conn, "ProductCategory", ["Id", "Code", "CatalogId"])
                             if (c.get("Code") or "").startswith(ACODE)}
    if not pid:
        return out
    out["psmo"] = {r["Product2Id"] for r in _q(conn, "ProductSellingModelOption", ["Id", "Product2Id"])
                   if r.get("Product2Id") in pid}
    out["pbe"] = {(r["Product2Id"], r.get("Pricebook2Id")) for r in _q(conn, "PricebookEntry",
                  ["Id", "Product2Id", "Pricebook2Id"]) if r.get("Product2Id") in pid}
    out["groups"] = {(g.get("ParentProductId"), g["Code"]): g["Id"] for g in _q(
        conn, "ProductComponentGroup", ["Id", "Code", "ParentProductId"]) if (g.get("Code") or "").startswith(MARK)
        and g.get("ParentProductId") in pid}
    out["components"] = {(c.get("ParentProductId"), c.get("ChildProductId"), c.get("ProductComponentGroupId"))
                         for c in _q(conn, "ProductRelatedComponent", ["Id", "ParentProductId", "ChildProductId",
                                                                         "ProductComponentGroupId"])
                         if c.get("ParentProductId") in pid}
    out["category_links"] = {r.get("ProductId") for r in _q(conn, "ProductCategoryProduct", ["Id", "ProductId"])
                             if r.get("ProductId") in pid}
    return out


def _psm_key(kind, term, unit) -> str:
    if kind == "OneTime":
        return "OneTime"
    try:
        term = int(float(term or 1))
    except (TypeError, ValueError):
        term = 1
    return f"{kind}|{term}|{_norm(unit)}"


# ------------------------------------------------------------------ plan
def plan(ds, target: dict) -> dict:
    """Records to create, with local references ("@Product2:<cpq id>") resolved at apply time."""
    notes: list[str] = []
    products = [p for p in ds.get("Product2") if p.get("IsActive") is not False]
    std = next((b for b in ds.get("Pricebook2") if b.get("IsStandard")), None)
    tbook = next((b for b in target["books"] if b.get("IsStandard")), None)
    if not tbook:
        notes.append("The target has no standard price book: price book entries cannot be created")

    # existing target records
    by_name = {_norm(p["Name"]): p for p in target["psm"] if (p.get("Status") or "Active") != "Inactive"}
    by_key = {}
    for p in target["psm"]:
        if (p.get("Status") or "Active") != "Inactive":
            by_key.setdefault(_psm_key(p.get("SellingModelType"), p.get("PricingTerm"), p.get("PricingTermUnit")), p)
    ours = {p["ExternalId"][len(MARK):]: p for p in target["products"] if (p.get("ExternalId") or "").startswith(MARK)}
    by_code = {_norm(p["ProductCode"]): p for p in target["products"] if p.get("ProductCode")}

    recs = {s: [] for s in STEPS}
    rows = []  # one per CPQ product, for the report

    # 1. selling models
    psm_ref = {}
    for p in products:
        m = product_selling_model(p)
        key = _psm_key(m["selling_model_type"], m["pricing_term"], m["pricing_term_unit"])
        if key in psm_ref:
            continue
        hit = by_name.get(_norm(m["name"])) or by_key.get(key)
        if hit:
            psm_ref[key] = hit["Id"]
            continue
        rec = {"Name": m["name"], "SellingModelType": m["selling_model_type"], "Status": "Active"}
        if m["selling_model_type"] != "OneTime":
            rec.update(PricingTerm=m["pricing_term"], PricingTermUnit=m["pricing_term_unit"])
        recs["ProductSellingModel"].append({"ref": f"@ProductSellingModel:{key}", "record": rec,
                                            "source": f"selling model {m['name']}"})
        psm_ref[key] = f"@ProductSellingModel:{key}"

    options = ds.get("SBQQ__ProductOption__c")
    features = ds.get("SBQQ__ProductFeature__c")
    bundles = {o.get("SBQQ__ConfiguredSKU__c") for o in options}

    # 2. configuration attributes of new bundles -> product attributes and a classification per bundle
    from . import attributes

    ap = attributes.plan(ds)
    defs = {_norm(d.get("DeveloperName")): d for d in target.get("attr_defs") or []}
    class_ref = {}
    attr_rows = []
    shared: dict[str, str] = {}
    for p in products:
        attrs = ap["by_bundle"].get(p["Id"]) or []
        code = p.get("ProductCode")
        if not attrs or p["Id"] in ours or (code and _norm(code) in by_code):
            continue
        tag = _ident(code or p["Id"])
        cls = f"@ProductClassification:{p['Id']}"
        recs["ProductClassification"].append({"ref": cls, "source": f"Bundle {code}", "record": {
            "Name": f"{p.get('Name')} attributes"[:80], "Code": f"{ACODE}{tag}", "Status": "Draft"}})
        class_ref[p["Id"]] = cls
        for i, a in enumerate(attrs, 1):
            existing = defs.get(_norm(a["dev"]))
            if existing:
                dref = existing["Id"]
                note = "existing attribute in Revenue Cloud reused"
            elif a["dev"] in shared:  # one attribute per field, shared by every bundle that uses it
                dref = shared[a["dev"]]
                note = "shared with another bundle"
            else:
                dref = shared[a["dev"]] = f"@AttributeDefinition:{a['dev']}"
                rec = {"Name": a["dev"], "DeveloperName": a["dev"], "Label": a["label"], "DataType": a["type"],
                       "IsActive": True, "Code": f"{ACODE}{a['dev']}"[:80]}
                if a["type"] == "Picklist":
                    pl = f"@AttributePicklist:{a['dev']}"
                    recs["AttributePicklist"].append({"ref": pl, "source": a["source"], "record": {
                        "Name": f"CPQ2RCA {a['label']}"[:80], "Code": f"{ACODE}{a['dev']}_PL"[:80],
                        "DataType": "Text", "Status": "Draft"}})
                    for j, v in enumerate(a["values"], 1):
                        recs["AttributePicklistValue"].append({
                            "ref": f"@AttributePicklistValue:{a['dev']}:{j}", "source": a["source"],
                            "record": {"PicklistId": pl, "Name": str(v)[:80], "Value": str(v), "DisplayValue": str(v),
                                       "Code": f"{ACODE}{a['dev']}_{j}"[:80], "Sequence": j, "Status": "Active"}})
                    rec["PicklistId"] = pl
                recs["AttributeDefinition"].append({"ref": dref, "source": a["source"], "record": rec})
                note = "; ".join(a["notes"])
            recs["ProductClassificationAttr"].append({"ref": f"@ProductClassificationAttr:{p['Id']}:{a['dev']}",
                                                      "source": a["source"], "record": {
                "Name": a["label"][:80], "ProductClassificationId": cls, "AttributeDefinitionId": dref,
                "Status": "Active", "IsRequired": a["required"], "Sequence": i}})
            attr_rows.append({"bundle": code, "attribute": a["dev"], "type": a["type"], "values": len(a["values"]),
                              "note": note})
    for s in ap["skipped"]:
        notes.append(f"{s['source']}: not created ({s['reason']})")

    # 3. products
    prod_ref = {}
    for p in products:
        code = p.get("ProductCode")
        row = {"code": code or "", "name": p.get("Name"), "action": "", "detail": ""}
        if p["Id"] in ours:
            prod_ref[p["Id"]] = ours[p["Id"]]["Id"]
            row.update(action="Already loaded", detail="Created by an earlier load: skipped (roll back to reload)")
        elif code and _norm(code) in by_code:
            prod_ref[p["Id"]] = by_code[_norm(code)]["Id"]
            row.update(action="Exists in target", detail="Same product code already in Revenue Cloud: left untouched")
        else:
            rec = {"Name": p.get("Name"), "ProductCode": code, "Family": p.get("Family"),
                   "Description": p.get("Description"), "IsActive": True, "ExternalId": f"{MARK}{p['Id']}"}
            if p["Id"] in bundles:
                rec.update(Type="Bundle", ConfigureDuringSale="Allowed")
            if p["Id"] in class_ref:
                rec["BasedOnId"] = class_ref[p["Id"]]
            m = product_selling_model(p)
            if m["selling_model_type"] != "OneTime":
                rec["IsAssetizable"] = True
            recs["Product2"].append({"ref": f"@Product2:{p['Id']}", "record": {k: v for k, v in rec.items()
                                                                               if v is not None},
                                     "source": f"Product {code or p.get('Name')}"})
            prod_ref[p["Id"]] = f"@Product2:{p['Id']}"
            row.update(action="Create", detail="Bundle" if p["Id"] in bundles else "")
        rows.append(row)
    new = {p["Id"] for p in products if prod_ref.get(p["Id"], "").startswith("@")}
    # products an earlier load created: their missing parts are added (resume after a load that stopped part-way)
    have = target.get("existing") or {}
    resume = {p["Id"] for p in products if p["Id"] in ours}
    added: dict[str, list[str]] = defaultdict(list)

    # 3 + 4. selling-model option and standard price book entry, for new products (and missing ones of earlier loads)
    prices = {e["Product2Id"]: e for e in ds.get("PricebookEntry")
              if std and e.get("Pricebook2Id") == std["Id"] and e.get("IsActive") is not False}
    for p in products:
        if p["Id"] not in new and p["Id"] not in resume:
            continue
        old = p["Id"] in resume
        m = product_selling_model(p)
        psm = psm_ref[_psm_key(m["selling_model_type"], m["pricing_term"], m["pricing_term_unit"])]
        src = f"Product {p.get('ProductCode') or p.get('Name')}"
        if not (old and prod_ref[p["Id"]] in have.get("psmo", set())):
            recs["ProductSellingModelOption"].append({
                "ref": f"@ProductSellingModelOption:{p['Id']}", "source": src,
                "record": {"Product2Id": prod_ref[p["Id"]], "ProductSellingModelId": psm, "IsDefault": True}})
            if old:
                added[p["Id"]].append("selling model")
        e = prices.get(p["Id"])
        if not tbook or (old and (prod_ref[p["Id"]], tbook["Id"]) in have.get("pbe", set())):
            continue
        if old:
            added[p["Id"]].append("price")
        if not e:
            next(r for r in rows if r["name"] == p.get("Name"))["detail"] += " no CPQ standard price: price 0"
        rec = {"Product2Id": prod_ref[p["Id"]], "Pricebook2Id": tbook["Id"], "ProductSellingModelId": psm,
               "UnitPrice": float((e or {}).get("UnitPrice") or 0), "IsActive": True}
        if (e or {}).get("CurrencyIsoCode"):
            rec["CurrencyIsoCode"] = e["CurrencyIsoCode"]
        recs["PricebookEntry"].append({"ref": f"@PricebookEntry:{p['Id']}", "record": rec, "source": src})

    # 5 + 6. bundle structure, for new bundles only
    rel = next((t for t in target["rel_types"] if t.get("MainProductRoleCat") == "Bundle"
                and t.get("AssociatedProductRoleCat") in ("BundleComponent", None)), None)
    if not rel and any(b in new or b in resume for b in bundles):
        notes.append("No Bundle / BundleComponent product relationship type in the target: bundle components "
                     "cannot be created")
    feat = {f["Id"]: f for f in features}
    by_bundle = defaultdict(list)
    for o in options:
        by_bundle[o.get("SBQQ__ConfiguredSKU__c")].append(o)
    for b, opts in by_bundle.items():
        if (b not in new and b not in resume) or not rel:
            continue
        old = b in resume
        groups = {}
        for o in sorted(opts, key=lambda o: o.get("SBQQ__Number__c") or 0):
            fid = o.get("SBQQ__Feature__c") or f"{b}-default"
            if fid not in groups and old and (prod_ref[b], f"{MARK}{fid}") in have.get("groups", {}):
                groups[fid] = have["groups"][(prod_ref[b], f"{MARK}{fid}")]
            if fid not in groups:
                if old:
                    added[b].append("component group")
                f = feat.get(fid, {})
                g = {"Name": f.get("Name") or "Components", "ParentProductId": prod_ref[b], "Code": f"{MARK}{fid}",
                     "Sequence": int(f.get("SBQQ__Number__c") or len(groups) + 1)}
                if f.get("SBQQ__MinOptionCount__c") is not None:
                    g["MinBundleComponents"] = int(f["SBQQ__MinOptionCount__c"])
                if f.get("SBQQ__MaxOptionCount__c") is not None:
                    g["MaxBundleComponents"] = int(f["SBQQ__MaxOptionCount__c"])
                recs["ProductComponentGroup"].append({"ref": f"@ProductComponentGroup:{fid}", "record": g,
                                                      "source": f"Feature {g['Name']}"})
                groups[fid] = f"@ProductComponentGroup:{fid}"
            child = o.get("SBQQ__OptionalSKU__c")
            if child not in prod_ref:
                notes.append(f"Option {o.get('Name')}: its product is inactive or missing, not added to the bundle")
                continue
            qty = o.get("SBQQ__Quantity__c")
            c = {"ParentProductId": prod_ref[b], "ChildProductId": prod_ref[child], "ProductRelationshipTypeId": rel["Id"],
                 "ProductComponentGroupId": groups[fid], "Quantity": float(qty or 1),
                 "IsComponentRequired": bool(o.get("SBQQ__Required__c")),
                 "IsDefaultComponent": bool(o.get("SBQQ__Selected__c") or o.get("SBQQ__Required__c")),
                 "IsQuantityEditable": bool(o.get("SBQQ__QuantityEditable__c", True)),
                 "DoesBundlePriceIncludeChild": bool(o.get("SBQQ__Bundled__c")),
                 "Sequence": int(o.get("SBQQ__Number__c") or 0)}
            if o.get("SBQQ__MinQuantity__c") is not None:
                c["MinQuantity"] = float(o["SBQQ__MinQuantity__c"])
            if o.get("SBQQ__MaxQuantity__c") is not None:
                c["MaxQuantity"] = float(o["SBQQ__MaxQuantity__c"])
            if old and (prod_ref[b], prod_ref[child], groups[fid]) in have.get("components", set()):
                continue
            if old:
                added[b].append("component")
            recs["ProductRelatedComponent"].append({"ref": f"@ProductRelatedComponent:{o['Id']}", "record": c,
                                                    "source": f"Option {o.get('Name')}"})

    # 6. catalog and categories: a product with no category link is hidden from product search, Quick Add and
    # Browse Catalogs [Salesforce Labs, product-catalog-modeling/discovery-and-clone.md, measured on 264].
    # One catalog for the migrated products, one category per CPQ product family.
    # The catalog and categories of an earlier load are reused, never duplicated.
    new_products = [p for p in products if prod_ref.get(p["Id"], "").startswith("@")]
    unlinked = [p for p in products if p["Id"] in resume and prod_ref[p["Id"]] not in have.get("category_links", set())]
    to_link = new_products + unlinked
    if to_link:
        cat_ref = have.get("catalog")
        if not cat_ref:
            recs["ProductCatalog"].append({"ref": "@ProductCatalog:main", "source": "Catalog", "record": {
                "Name": CATALOG_NAME, "Code": f"{ACODE}CATALOG",
                "Description": "Products migrated from Salesforce CPQ by cpq2rca"}})
            cat_ref = "@ProductCatalog:main"
        cat_of = {}
        fams = sorted({p.get("Family") or "Other products" for p in to_link})
        start = len(have.get("categories") or {})
        for i, fam in enumerate(fams, 1):
            code = f"{ACODE}CAT_{_ident(fam)}"[:80]
            if code in (have.get("categories") or {}):
                cat_of[fam] = have["categories"][code]
                continue
            recs["ProductCategory"].append({"ref": f"@ProductCategory:{fam}", "source": f"Category {fam}", "record": {
                "Name": fam[:80], "Code": code, "CatalogId": cat_ref, "SortOrder": start + i, "IsNavigational": True}})
            cat_of[fam] = f"@ProductCategory:{fam}"
        for p in to_link:
            if p["Id"] in resume:
                added[p["Id"]].append("catalog category")
            recs["ProductCategoryProduct"].append({
                "ref": f"@ProductCategoryProduct:{p['Id']}", "source": f"Product {p.get('ProductCode') or p.get('Name')}",
                "record": {"ProductCategoryId": cat_of[p.get("Family") or "Other products"],
                           "ProductId": prod_ref[p["Id"]], "IsPrimaryCategory": True}})
    for p in products:
        if added.get(p["Id"]):
            row = next(r for r in rows if r["action"] == "Already loaded" and r["name"] == p.get("Name")
                       and r["code"] == (p.get("ProductCode") or ""))
            parts = sorted(set(added[p["Id"]]))
            row.update(action="Resume", detail="Created by an earlier load that stopped part-way: adds the missing "
                                               + ", ".join(parts))

    # drop fields the target org does not have
    for step, items in recs.items():
        have = target["fields"].get(step) or set()
        if not have:
            if items:
                notes.append(f"{step} is not available in the target org: {len(items)} record(s) cannot be created")
            continue
        dropped = set()
        for it in items:
            for k in [k for k in it["record"] if k not in have]:
                dropped.add(k)
                it["record"].pop(k)
        if dropped:
            notes.append(f"{step}: field(s) not in the target, left out: {', '.join(sorted(dropped))}")
    rules = {"product_rules": len(ds.get("SBQQ__ProductRule__c")), "option_constraints":
             len(ds.get("SBQQ__OptionConstraint__c")), "price_rules": len(ds.get("SBQQ__PriceRule__c")),
             "discount_schedules": len(ds.get("SBQQ__DiscountSchedule__c")),
             "block_prices": len(ds.get("SBQQ__BlockPrice__c"))}
    return {"records": recs, "products": rows, "notes": notes, "not_yet": rules, "attributes": attr_rows,
            "counts": {s: len(v) for s, v in recs.items()}}


# ------------------------------------------------------------------ apply
def apply(conn, ds, run_dir: Path, target_label: str = "") -> dict:
    target = read_target(conn)
    if "ExternalId" not in target["fields"].get("Product2", set()):
        raise SystemExit("Product2.ExternalId is not available in the target org: the load could not be rolled back "
                         "safely, so nothing was created")
    p = plan(ds, target)
    org = conn.org_info()
    ids: dict[str, str] = {}
    ledger = {"started_at": _now(), "target": target_label, "org_id": org.get("org_id"), "created": [],
              "errors": []}
    stopped = None
    for step in STEPS:
        items = p["records"][step]
        if not items:
            continue
        ready, skipped = [], []
        for it in items:
            rec = {}
            for k, v in it["record"].items():
                if isinstance(v, str) and v.startswith("@"):
                    v = ids.get(v)
                    if v is None and k == "BasedOnId":  # attributes failed: still create the product
                        ledger["errors"].append({"object": step, "source": it["source"],
                                                 "error": "Created without its attributes (classification failed)"})
                        continue
                    if v is None:
                        skipped.append(it)
                        break
                rec[k] = v
            else:
                ready.append((it, rec))
        for it in skipped:
            ledger["errors"].append({"object": step, "source": it["source"],
                                     "error": "Not created: a record it depends on failed"})
        if not ready:
            continue
        res = conn.create(step, [r for _, r in ready])
        for (it, _), r in zip(ready, res):
            if r.get("success"):
                ids[it["ref"]] = r["id"]
                ledger["created"].append({"object": step, "id": r["id"], "source": it["source"]})
            else:
                msg = "; ".join(f"{e.get('statusCode', '')}: {e.get('message', '')}" for e in r.get("errors") or [])
                ledger["errors"].append({"object": step, "source": it["source"], "error": msg})
        if step in ACTIVATE_AFTER:
            parent = ACTIVATE_AFTER[step]
            made = [c["id"] for c in ledger["created"] if c["object"] == parent]
            if made and "Status" in target["fields"].get(parent, set()):
                for c, r in zip(made, conn.update(parent, [{"Id": i, "Status": "Active"} for i in made])):
                    if not r.get("success"):
                        msg = "; ".join(f"{e.get('statusCode', '')}: {e.get('message', '')}"
                                        for e in r.get("errors") or [])
                        ledger["errors"].append({"object": parent, "source": f"activate {c}", "error": msg})
        if step == "Product2" and not any(c["object"] == "Product2" for c in ledger["created"]) and items:
            stopped = "No product could be created: stopped"
            break
    if any(c["object"] == "PricebookEntry" for c in ledger["created"]) and hasattr(conn, "invoke_action"):
        ok, msg = conn.invoke_action("refreshDecisionTable", {"DecisionTableApiName": PBE_TABLE})
        ledger["refreshed"] = [PBE_TABLE] if ok else []
        if not ok:
            ledger["errors"].append({"object": "DecisionTable", "source": PBE_TABLE,
                                     "error": f"refresh failed (refresh it in Setup > Decision Tables): {msg}"})
    ledger["finished_at"] = _now()
    ledger["stopped"] = stopped
    out = run_dir / "catalog"
    out.mkdir(exist_ok=True)
    stem, n = f"ledger-{ledger['started_at'].replace(':', '')}", 1
    while (out / f"{stem}.json").exists():
        stem, n = f"ledger-{ledger['started_at'].replace(':', '')}-{n}", n + 1
    (out / f"{stem}.json").write_text(json.dumps(ledger, indent=1))
    by = defaultdict(int)
    for c in ledger["created"]:
        by[c["object"]] += 1
    result = {"action": "apply", "at": ledger["started_at"], "target": target_label, "plan": _plan_summary(p),
              "created": dict(by), "errors": ledger["errors"], "stopped": stopped,
              "resumed": sum(1 for r in p["products"] if r["action"] == "Resume"),
              "products_loaded": by.get("Product2", 0) + sum(1 for r in p["products"]
                                                             if r["action"] in ("Already loaded", "Resume")),
              "refreshed": ledger.get("refreshed", [])}
    (out / "last_result.json").write_text(json.dumps(result, indent=1))
    return result


# ------------------------------------------------------------------ rollback
def rollback(conn, run_dir: Path, target_label: str = "") -> dict:
    """Delete everything the tool created in the target, children first. Read the markers in the org.
    Constraint models the tool created reference these products, so they are removed first."""
    from . import pricing_load, rules_load

    rules_first = rules_load.rollback(conn, run_dir, target_label)
    pricing_first = pricing_load.rollback(conn, run_dir, target_label)
    for k, v in pricing_first["deleted"].items():
        rules_first["deleted"][k] = rules_first["deleted"].get(k, 0) + v
    rules_first["errors"] += pricing_first["errors"]
    prods = [p for p in _q(conn, "Product2", ["Id", "ExternalId", "ProductCode"], f"ExternalId LIKE '{MARK}%'")
             if (p.get("ExternalId") or "").startswith(MARK)]
    pid = {p["Id"] for p in prods}
    plan_del = []

    def children(obj, field):
        return [r["Id"] for r in _q(conn, obj, ["Id", field]) if r.get(field) in pid] if pid else []

    plan_del.append(("ProductCategoryProduct", children("ProductCategoryProduct", "ProductId")))
    plan_del.append(("ProductRelatedComponent",
                     sorted(set(children("ProductRelatedComponent", "ParentProductId")
                                + children("ProductRelatedComponent", "ChildProductId")))))
    plan_del.append(("ProductComponentGroup", children("ProductComponentGroup", "ParentProductId")))
    entries = [e for e in _q(conn, "PricebookEntry", ["Id", "Product2Id", "Pricebook2Id"]) if e.get("Product2Id") in pid]
    books = {b["Id"]: b for b in _q(conn, "Pricebook2", ["Id", "IsStandard"])}
    plan_del.append(("PricebookEntry (custom price books)",
                     [e["Id"] for e in entries if not books.get(e.get("Pricebook2Id"), {}).get("IsStandard")]))
    plan_del.append(("PricebookEntry", [e["Id"] for e in entries if books.get(e.get("Pricebook2Id"), {}).get("IsStandard")]))
    plan_del.append(("ProductSellingModelOption", children("ProductSellingModelOption", "Product2Id")))
    plan_del.append(("Product2", sorted(pid)))
    cats = [c for c in _q(conn, "ProductCategory", ["Id", "Code", "CatalogId"]) if (c.get("Code") or "").startswith(ACODE)]
    plan_del.append(("ProductCategory", [c["Id"] for c in cats]))
    plan_del.append(("ProductCatalog", [c["Id"] for c in _q(conn, "ProductCatalog", ["Id", "Code"])
                                        if (c.get("Code") or "").startswith(ACODE)]))
    # attribute records the tool created (found by their code / name marker)
    classes = [c for c in _q(conn, "ProductClassification", ["Id", "Code"]) if (c.get("Code") or "").startswith(ACODE)]
    cids = {c["Id"] for c in classes}
    plan_del.append(("ProductClassificationAttr", [r["Id"] for r in _q(conn, "ProductClassificationAttr",
                                                                         ["Id", "ProductClassificationId"])
                                                   if r.get("ProductClassificationId") in cids]))
    plan_del.append(("ProductClassification", sorted(cids)))
    plan_del.append(("AttributeDefinition", [r["Id"] for r in _q(conn, "AttributeDefinition", ["Id", "Code"])
                                             if (r.get("Code") or "").startswith(ACODE)]))
    plan_del.append(("AttributePicklistValue", [r["Id"] for r in _q(conn, "AttributePicklistValue", ["Id", "Code"])
                                                if (r.get("Code") or "").startswith(ACODE)]))
    plan_del.append(("AttributePicklist", [r["Id"] for r in _q(conn, "AttributePicklist", ["Id", "Name", "Code"])
                                           if (r.get("Code") or r.get("Name") or "").startswith(("CPQ2RCA", ACODE))]))

    # selling models created by earlier loads (ledgers in this run folder), once nothing uses them
    made = set()
    for f in (run_dir / "catalog").glob("ledger-*.json") if (run_dir / "catalog").exists() else []:
        made |= {c["id"] for c in json.loads(f.read_text())["created"] if c["object"] == "ProductSellingModel"}
    gone_options = set(dict(plan_del)["ProductSellingModelOption"])
    used = {o.get("ProductSellingModelId") for o in _q(conn, "ProductSellingModelOption",
                                                       ["Id", "ProductSellingModelId"]) if o["Id"] not in gone_options}
    existing_psm = {p["Id"] for p in _q(conn, "ProductSellingModel", ["Id"])}
    plan_del.append(("ProductSellingModel", sorted((made & existing_psm) - used)))

    deleted, errors = defaultdict(int), []
    for label, ids in plan_del:
        if not ids:
            continue
        if label in ("ProductClassification", "AttributePicklist"):  # active ones may refuse deletion
            conn.update(label, [{"Id": i, "Status": "Inactive" if label == "ProductClassification" else "Draft"}
                                for i in ids])
        for r in conn.delete(ids):
            if r.get("success"):
                deleted[label.split(" ")[0]] += 1
            else:
                msg = "; ".join(f"{e.get('statusCode', '')}: {e.get('message', '')}" for e in r.get("errors") or [])
                errors.append({"object": label, "id": r.get("id"), "error": msg})
    for k, v in rules_first["deleted"].items():
        deleted[k] += v
    errors = rules_first["errors"] + errors
    result = {"action": "rollback", "at": _now(), "target": target_label, "deleted": dict(deleted), "errors": errors,
              "kept_selling_models": len(made & used)}
    out = run_dir / "catalog"
    out.mkdir(exist_ok=True)
    (out / "last_result.json").write_text(json.dumps(result, indent=1))
    return result


def _plan_summary(p: dict) -> dict:
    acts = defaultdict(int)
    for r in p["products"]:
        acts[r["action"]] += 1
    return {"counts": p["counts"], "products": dict(acts), "notes": p["notes"], "not_yet": p["not_yet"]}


def write_plan(conn, ds, run_dir: Path, target_label: str = "", logo=None) -> dict:
    p = plan(ds, read_target(conn))
    out = run_dir / "catalog"
    out.mkdir(exist_ok=True)
    (out / "plan.json").write_text(json.dumps({"at": _now(), "target": target_label, **p}, indent=1, default=str))
    _workbook(p, out / "Catalog_Load_Plan.xlsx", logo)
    return _plan_summary(p)


def _workbook(p: dict, path: Path, logo=None) -> None:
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
    ws["B6"] = "Revenue Cloud Catalog Load Plan"
    ws["B6"].font = Font(size=18, bold=True, color=NAVY)
    ws["B7"] = f"{COMPANY}  |  created {_now()}"
    for i, (k, v) in enumerate(p["counts"].items(), 9):
        ws.cell(row=i, column=2, value=f"{k} to create").font = Font(bold=True, color=NAVY)
        ws.cell(row=i, column=3, value=v)
    r = 9 + len(p["counts"]) + 1
    for k, v in p["not_yet"].items():
        ws.cell(row=r, column=2, value=f"Not in this load yet: {k.replace('_', ' ')}")
        ws.cell(row=r, column=3, value=v)
        r += 1
    for n in p["notes"]:
        ws.cell(row=r + 1, column=2, value=f"Note: {n}")
        r += 1
    ws.column_dimensions["B"].width = 48
    ws.column_dimensions["C"].width = 14
    _sheet(wb, "Attributes", ["Bundle", "Attribute (CML name)", "Type", "Picklist values", "Note"],
           [(x["bundle"], x["attribute"], x["type"], x["values"], x["note"]) for x in p.get("attributes", [])],
           [16, 30, 12, 14, 50])
    _sheet(wb, "Products", ["Product code", "Product", "Action", "Detail"],
           [(x["code"], x["name"], x["action"], x["detail"]) for x in p["products"]], [18, 40, 18, 60])
    for step, items in p["records"].items():
        cols = sorted({k for it in items for k in it["record"]})
        _sheet(wb, step[:31], ["Source"] + cols,
               [[it["source"]] + [str(it["record"].get(c, "")) for c in cols] for it in items],
               [30] + [18] * len(cols))
    wb.save(path)
