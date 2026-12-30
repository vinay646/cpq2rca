"""Catalog load into Revenue Cloud and rollback, rehearsed against a folder 'org'."""

import json
import shutil

import pytest
from openpyxl import load_workbook

from cpq2rca import catalog_load, practice_org
from cpq2rca.cli import SAMPLE, main
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.model import Dataset


@pytest.fixture(scope="module")
def run_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("cat")
    extract(FolderConnector(SAMPLE), d)
    return d


def rca_org(tmp_path, with_existing=True):
    t = tmp_path / "rca"
    t.mkdir()
    data = {
        "Pricebook2": [{"Id": "01sRCA1", "Name": "Standard Price Book", "IsStandard": True, "IsActive": True}],
        "ProductSellingModel": [{"Id": "0jPRCA1", "Name": "One Time", "SellingModelType": "OneTime",
                                 "Status": "Active"}],
        "Product2": [{"Id": "01tRCAold", "Name": "Theirs", "ProductCode": "LIC-CORE" if with_existing else "X",
                      "ExternalId": None, "IsActive": True}],
        "ProductRelationshipType": [{"Id": "0yoRCA1", "Name": "Bundle to Bundle Component",
                                     "MainProductRoleCat": "Bundle", "AssociatedProductRoleCat": "BundleComponent"}],
        "ProductSellingModelOption": [{"Id": "0iORCAold", "Product2Id": "01tRCAold", "ProductSellingModelId": "0jPRCA1",
                                       "IsDefault": True}],
        "PricebookEntry": [{"Id": "01uRCAold", "Product2Id": "01tRCAold", "Pricebook2Id": "01sRCA1", "UnitPrice": 5,
                            "ProductSellingModelId": "0jPRCA1", "IsActive": True, "CurrencyIsoCode": "USD"}],
        "ProductComponentGroup": [{"Id": "0zXold", "Name": "g", "ParentProductId": "01tRCAold", "Code": "x",
                                   "Sequence": 1, "MinBundleComponents": 0, "MaxBundleComponents": 1}],
        "ProductRelatedComponent": [{"Id": "0dSold", "ParentProductId": "01tRCAold", "ChildProductId": "01tRCAold",
                                     "ProductRelationshipTypeId": "0yoRCA1", "ProductComponentGroupId": "0zXold",
                                     "Quantity": 1, "MinQuantity": 0, "MaxQuantity": 1, "IsComponentRequired": False,
                                     "IsDefaultComponent": False, "IsQuantityEditable": True,
                                     "DoesBundlePriceIncludeChild": False, "Sequence": 1}],
    }
    data["Product2"][0].update({"Family": None, "Description": None, "Type": None, "ConfigureDuringSale": None,
                                "IsAssetizable": False})
    data["ProductSellingModel"][0].update({"PricingTerm": None, "PricingTermUnit": None})
    for k, v in data.items():
        (t / f"{k}.json").write_text(json.dumps(v))
    (t / "_org.json").write_text(json.dumps({"org_id": "00DRCA", "org_name": "RCA"}))
    return t


def load(t, obj):
    return json.loads((t / f"{obj}.json").read_text())


def test_plan(run_dir, tmp_path):
    t = rca_org(tmp_path)
    p = catalog_load.plan(Dataset(run_dir), catalog_load.read_target(FolderConnector(t)))
    acts = {r["code"]: r["action"] for r in p["products"]}
    assert acts["LIC-CORE"] == "Exists in target"  # same code in the org: never touched
    assert acts["BND-PRO"] == "Create"
    assert not any("One-Time" in it["record"]["Name"] for it in p["records"]["ProductSellingModel"])  # reused
    bnd = next(it["record"] for it in p["records"]["Product2"] if it["record"]["ProductCode"] == "BND-PRO")
    assert bnd["Type"] == "Bundle" and bnd["ExternalId"].startswith("cpq2rca:")
    assert p["counts"]["ProductRelatedComponent"] > 0 and p["counts"]["ProductComponentGroup"] > 0
    assert p["not_yet"]["product_rules"] == 9 and p["not_yet"]["price_rules"] == 6


def test_apply_then_rollback_restores_org(run_dir, tmp_path, capsys):
    t = rca_org(tmp_path)
    before = {f.name: f.read_text() for f in t.glob("*.json")}
    work = tmp_path / "w"
    shutil.copytree(run_dir, work)
    main(["catalog", "plan", "--out", str(work), "--target", f"folder:{t}"])
    assert "Products" in load_workbook(work / "catalog" / "Catalog_Load_Plan.xlsx").sheetnames
    main(["catalog", "apply", "--out", str(work), "--target", f"folder:{t}"])
    out = capsys.readouterr().out
    assert "Catalog apply: created" in out and "errors 0" in out
    prods = load(t, "Product2")
    bnd = next(p for p in prods if p.get("ProductCode") == "BND-PRO")
    comps = [c for c in load(t, "ProductRelatedComponent") if c["ParentProductId"] == bnd["Id"]]
    assert comps and all(c["ProductComponentGroupId"] for c in comps)
    core = next(c for c in comps if c["ChildProductId"] == "01tRCAold")  # existing product reused as a component
    assert core["IsComponentRequired"] is True
    pbe = [e for e in load(t, "PricebookEntry") if e["Product2Id"] == bnd["Id"]]
    assert len(pbe) == 1 and pbe[0]["ProductSellingModelId"]
    # a second apply creates nothing new
    main(["catalog", "apply", "--out", str(work), "--target", f"folder:{t}"])
    assert "created {}" in capsys.readouterr().out
    main(["catalog", "rollback", "--out", str(work), "--target", f"folder:{t}"])
    assert "Catalog rollback: deleted" in capsys.readouterr().out
    after = {f.name: f.read_text() for f in t.glob("*.json")}
    for name, text in before.items():
        assert json.loads(after[name]) == json.loads(text), name  # the org is exactly as before


def test_failure_stops_dependents(run_dir, tmp_path):
    t = rca_org(tmp_path)

    class Failing(FolderConnector):
        def create(self, sobject, records):
            if sobject == "ProductSellingModelOption":
                return [{"success": False, "errors": [{"statusCode": "X", "message": "nope"}]} for _ in records]
            return super().create(sobject, records)

    r = catalog_load.apply(Failing(t), Dataset(run_dir), run_dir)
    assert r["created"]["Product2"] > 0 and "ProductSellingModelOption" not in r["created"]
    assert any(e["error"].startswith("X: nope") for e in r["errors"])


def test_refuses_without_external_id(run_dir, tmp_path):
    t = rca_org(tmp_path)
    prods = load(t, "Product2")
    for p in prods:
        p.pop("ExternalId")
    (t / "Product2.json").write_text(json.dumps(prods))
    with pytest.raises(SystemExit, match="rolled back"):
        catalog_load.apply(FolderConnector(t), Dataset(run_dir), run_dir)


def test_migration_steps_page(run_dir, tmp_path):
    from cpq2rca import steps
    from cpq2rca.pipeline import analyse
    from cpq2rca.web import app as webapp

    runs = tmp_path / "runs"
    shutil.copytree(run_dir, runs / "demo")
    shutil.rmtree(runs / "demo" / "catalog", ignore_errors=True)  # left by another test
    r = analyse(runs / "demo")
    st = {x["key"]: x["status"] for x in steps.steps(runs / "demo", r)}
    assert st["assess"] == steps.NEXT and st["connect"] == steps.NEXT and st["catalog"] == steps.LOCKED
    assert next(x for x in steps.steps(runs / "demo", r) if x.get("focus"))["key"] == "assess"  # review comes first
    t = rca_org(tmp_path)
    main(["resolve", "--out", str(runs / "demo"), "--target", f"folder:{t}"])
    main(["catalog", "plan", "--out", str(runs / "demo"), "--target", f"folder:{t}"])
    st = {x["key"]: x["status"] for x in steps.steps(runs / "demo", r)}
    assert st["connect"] == steps.DONE and st["catalog"] == steps.NEXT and st["rules"] == steps.LOCKED
    main(["catalog", "apply", "--out", str(runs / "demo"), "--target", f"folder:{t}"])
    st = {x["key"]: x["status"] for x in steps.steps(runs / "demo", r)}
    assert st["catalog"] == steps.ATTENTION and st["rules"] == steps.NEXT and st["pricing"] == steps.NEXT  # not verified
    main(["verify", "catalog", "--out", str(runs / "demo"), "--target", f"folder:{t}"])
    st = {x["key"]: x["status"] for x in steps.steps(runs / "demo", r)}
    assert st["catalog"] == steps.DONE
    c = webapp.create_app(runs).test_client()
    page = c.get("/run/demo/steps").get_data(as_text=True)
    assert "DO THIS NEXT" in page and "Step 1: Review the CPQ assessment" in page and "2 of 10 done" in page
    c.post("/run/demo/review/assess", headers={"Origin": "http://localhost"})
    page = c.get("/run/demo/steps").get_data(as_text=True)
    assert "Migration steps" in page and "Products, selling models" in page and "3 of 10 done" in page
    assert "Step 2: Review the migration mapping" in page
    assert "Next: Findings" in c.get("/run/demo").get_data(as_text=True)
    assert c.get("/run/demo/download/catalog/Catalog_Load_Plan.xlsx").status_code == 200


def test_click_through_steps_in_the_web_app(run_dir, tmp_path):
    import time

    from cpq2rca.pipeline import analyse
    from cpq2rca.web import app as webapp

    runs = tmp_path / "runs"
    shutil.copytree(run_dir, runs / "demo")
    shutil.rmtree(runs / "demo" / "catalog", ignore_errors=True)
    analyse(runs / "demo")
    c = webapp.create_app(runs).test_client()
    h = {"Origin": "http://localhost"}

    def act(a, **form):
        c.post(f"/run/demo/action/{a}", data=form, headers=h)
        for _ in range(100):
            j = json.loads((runs / "demo" / "step_job.json").read_text())
            if j["status"] != "running":
                return j
            time.sleep(0.05)
        raise AssertionError("step did not finish")

    assert "not chosen yet" in c.get("/run/demo/steps").get_data(as_text=True)
    c.post("/run/demo/target", data={"kind": "practice"}, headers=h)
    assert act("resolve")["status"] == "done"
    j = act("catalog_plan")
    assert j["status"] == "done" and "'Product2': 1" in j["log"][0]  # 17 of the sample products are new
    c.post("/run/demo/action/catalog_apply", data={}, headers=h)  # box not ticked: nothing happens
    assert json.loads((runs / "demo" / "practice_org" / "Product2.json").read_text()) == []
    page = c.get("/run/demo/steps").get_data(as_text=True)
    assert "Create in Revenue Cloud" in page and "Practice Revenue Cloud org" in page
    j = act("catalog_apply", confirm="yes")
    assert j["status"] == "done", j
    prods = json.loads((runs / "demo" / "practice_org" / "Product2.json").read_text())
    assert len(prods) > 10 and all(p["ExternalId"].startswith("cpq2rca:") for p in prods)
    assert "Not verified yet" in c.get("/run/demo/steps").get_data(as_text=True)
    j = act("catalog_verify")
    assert j["status"] == "done" and "All checks passed" in j["log"][0], j
    page = c.get("/run/demo/steps").get_data(as_text=True)
    assert "Verified: all" in page and "Verify_Catalog.xlsx" in page
    assert c.get("/run/demo/download/catalog/Verify_Catalog.xlsx").status_code == 200
    assert act("rules_plan")["status"] == "done"
    j = act("rules_apply", confirm="yes")
    assert j["status"] == "done" and "'Active models': 2" in j["log"][0], j
    assert "All checks passed" in act("rules_verify")["log"][0]
    org = runs / "demo" / "practice_org"  # break the org: verify must catch each change
    pbe = json.loads((org / "PricebookEntry.json").read_text())
    pbe[0]["UnitPrice"] = float(pbe[0]["UnitPrice"]) + 1
    (org / "PricebookEntry.json").write_text(json.dumps(pbe))
    prc = json.loads((org / "ProductRelatedComponent.json").read_text())
    (org / "ProductRelatedComponent.json").write_text(json.dumps(prc[1:]))
    ver_text = (org / "ExpressionSetVersion.json").read_text()
    (org / "ExpressionSetVersion.json").write_text(json.dumps([dict(v, IsActive=False) for v in json.loads(ver_text)]))
    j = act("catalog_verify")
    assert "2 check(s) failed" in j["log"][0] or "check(s) failed" in j["log"][0], j
    failed = [x for x in json.loads((runs / "demo" / "catalog" / "verify.json").read_text())["checks"] if x["ok"] is False]
    assert {x["check"] for x in failed} == {"Standard price", "Option in the bundle"}, failed
    assert "Needs attention" in c.get("/run/demo/steps").get_data(as_text=True)
    j = act("rules_verify")
    failed = [x for x in json.loads((runs / "demo" / "rules" / "verify.json").read_text())["checks"] if x["ok"] is False]
    assert {x["check"] for x in failed} == {"Active"} and len(failed) == 2, failed
    (org / "PricebookEntry.json").write_text(json.dumps(pbe[:0] + [dict(pbe[0], UnitPrice=pbe[0]["UnitPrice"] - 1)] + pbe[1:]))
    (org / "ProductRelatedComponent.json").write_text(json.dumps(prc))
    (org / "ExpressionSetVersion.json").write_text(ver_text)
    assert len([x for x in json.loads((runs / "demo" / "practice_org" / "ExpressionSet.json").read_text())
                if x.get("UsageType") == "Constraint"]) == 2
    assert act("pricing_plan")["status"] == "done"
    j = act("pricing_apply", confirm="yes")
    assert j["status"] == "done" and "'PriceAdjustmentTier': 8" in j["log"][0], j
    page = c.get("/run/demo/pricing").get_data(as_text=True)
    assert "Volume Discount" in page and "Regional price uplift" in page
    assert c.get("/run/demo/download/pricing/Pricing_Plan.xlsx").status_code == 200
    j = act("catalog_rollback", confirm="yes")
    assert j["status"] == "done", j
    assert json.loads((runs / "demo" / "practice_org" / "Product2.json").read_text()) == []
    assert json.loads((runs / "demo" / "practice_org" / "PricebookEntry.json").read_text()) == []
    assert json.loads((runs / "demo" / "practice_org" / "PriceAdjustmentTier.json").read_text()) == []


def test_products_get_a_catalog_and_category(run_dir, tmp_path):
    """Without a category link a product is hidden from product search, Quick Add and Browse Catalogs."""
    import shutil as sh

    work = tmp_path / "w"
    sh.copytree(run_dir, work)
    sh.rmtree(work / "catalog", ignore_errors=True)
    org = practice_org.create(work)
    conn = FolderConnector(org)
    r = catalog_load.apply(conn, Dataset(work), work)
    assert r["errors"] == [] and r["refreshed"] == ["Price_Book_Entry_Decision_Table_v2"]
    load = lambda o: json.loads((org / f"{o}.json").read_text())  # noqa: E731
    cats = load("ProductCatalog")
    assert [c["Name"] for c in cats] == ["CPQ Migrated Products"]
    fams = {c["Id"]: c["Name"] for c in load("ProductCategory")}
    assert all(c["CatalogId"] == cats[0]["Id"] for c in load("ProductCategory"))
    prods = load("Product2")
    links = {x["ProductId"]: fams[x["ProductCategoryId"]] for x in load("ProductCategoryProduct")}
    assert set(links) == {p["Id"] for p in prods}  # every new product is in a category
    assert all(links[p["Id"]] == (p.get("Family") or "Other products") for p in prods)
    assert any(a["DecisionTableApiName"] == "Price_Book_Entry_Decision_Table_v2" for a in load("_actions"))
    rb = catalog_load.rollback(conn, work)
    assert rb["errors"] == []
    for o in ("ProductCatalog", "ProductCategory", "ProductCategoryProduct", "Product2"):
        assert load(o) == [], o


def test_resume_a_load_that_stopped_part_way(run_dir, tmp_path):
    """A load that failed half-way leaves products without prices, options, components or category links.
    The next Create adds only what is missing (no duplicates, the catalog is reused) and verify then passes."""
    import shutil as sh

    from cpq2rca import verify

    work = tmp_path / "w"
    sh.copytree(run_dir, work)
    sh.rmtree(work / "catalog", ignore_errors=True)
    org = practice_org.create(work)

    class Broken(FolderConnector):  # the connection drops after the products and selling-model options
        def create(self, sobject, records):
            if sobject in ("PricebookEntry", "ProductComponentGroup", "ProductRelatedComponent",
                           "ProductCategoryProduct"):
                return [{"success": False, "errors": [{"statusCode": "UNAVAILABLE", "message": "timeout"}]}
                        for _ in records]
            return super().create(sobject, records)

    first = catalog_load.apply(Broken(org), Dataset(work), work)
    assert first["errors"] and first["created"]["Product2"] > 0
    load = lambda o: json.loads((org / f"{o}.json").read_text())  # noqa: E731
    assert load("PricebookEntry") == [] or all(e["Product2Id"] not in {p["Id"] for p in load("Product2")}
                                                for e in load("PricebookEntry"))
    conn = FolderConnector(org)
    p = catalog_load.plan(Dataset(work), catalog_load.read_target(conn))
    assert p["counts"]["Product2"] == 0 and p["counts"]["ProductCatalog"] == 0  # nothing duplicated
    assert p["counts"]["PricebookEntry"] > 0 and p["counts"]["ProductRelatedComponent"] > 0
    assert p["counts"]["ProductSellingModelOption"] == 0  # those were created the first time
    assert any(r["action"] == "Resume" and "price" in r["detail"] for r in p["products"])
    second = catalog_load.apply(conn, Dataset(work), work)
    assert second["errors"] == [] and not second["stopped"], second
    assert second["resumed"] > 0 and second["products_loaded"] == len(load("Product2"))
    from cpq2rca import steps as steps_mod
    from cpq2rca import target as target_mod
    from cpq2rca.pipeline import analyse
    a = analyse(work)
    target_mod.check(conn, work)
    st = next(x for x in steps_mod.steps(work, a) if x["key"] == "catalog")
    assert "left unfinished" in st["summary"] and "Not verified yet" in st["summary"], st
    prods = {x["Id"] for x in load("Product2")}
    assert {e["Product2Id"] for e in load("PricebookEntry")} >= prods
    assert len(load("ProductCatalog")) == 1 and {x["ProductId"] for x in load("ProductCategoryProduct")} == prods
    v = verify.catalog(conn, Dataset(work), work)
    assert v["summary"]["failed"] == 0 and not v["errors"], [c for c in v["checks"] if c["ok"] is False][:3]
    assert next(x for x in steps_mod.steps(work, a) if x["key"] == "catalog")["status"] == "Done"
    third = catalog_load.plan(Dataset(work), catalog_load.read_target(conn))  # complete: nothing left to add
    assert sum(third["counts"].values()) == 0 and not any(r["action"] == "Resume" for r in third["products"])
