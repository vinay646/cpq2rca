"""Catalog load into Revenue Cloud and rollback, rehearsed against a folder 'org'."""

import json
import shutil

import pytest
from openpyxl import load_workbook

from cpq2rca import catalog_load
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
