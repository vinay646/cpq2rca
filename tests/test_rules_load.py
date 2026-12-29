"""CPQ product rules -> Revenue Cloud constraint models: translation, create, rollback."""

import base64
import json
import shutil

import pytest
from openpyxl import load_workbook

from cpq2rca import catalog_load, practice_org, rules_load
from cpq2rca.cli import SAMPLE, main
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.model import Dataset


@pytest.fixture()
def work(tmp_path):
    d = tmp_path / "run"
    extract(FolderConnector(SAMPLE), d)
    return d


def by_source(tr):
    return {it["source"]: it for m in tr["all_models"] for it in m["items"]} | {it["source"]: it for it in tr["unplaced"]}


def test_translation(work):
    tr = rules_load.translate(Dataset(work))
    it = by_source(tr)
    assert it["Option constraint BND-PRO support exclusive"]["cml"] == [
        'constraint(sup_prem[SUPPREM] > 0 -> sup_std[SUPSTD] == 0, "BND-PRO support exclusive: cannot be selected '
        'together");']
    assert "add_ai[ADDAI] > 0 -> add_anl[ADDANL] > 0" in it["Option constraint BND-PRO AI needs Analytics"]["cml"][0]
    v = it["Product rule Enterprise minimum 50 users"]  # summary variable on option quantity
    assert v["status"] == "Translated" and v["cml"][0].startswith("constraint(!(lic_core[LICCORE] < 50)")
    s = it["Product rule Redundant PSU for 10+ appliances"]  # code + quantity conditions, Add action
    assert s["cml"] == ['require((hw_edge[HWEDGE] > 0) && (hw_edge[HWEDGE] >= 10), hw_psu[HWPSU] == 1, '
                        '"Redundant PSU for 10+ appliances");']
    sel = it["Product rule Enterprise includes Premium Support"]
    assert sel["status"] == "Partly" and "can never be chosen" in sel["notes"][0]
    assert it["Product rule Storage options for regulated industries"]["status"] == "Manual"  # filter rule
    assert "context tag" in it["Product rule Region-specific add-ons"]["notes"][0]
    assert "virtual quote root" in it["Product rule Partner discount cap"]["notes"][0]
    assert tr["counts"] == {"Translated": 7, "Partly": 1, "Manual": 5}
    ent = next(m for m in tr["models"] if m["bundle"] == "BND-ENT")
    assert ent["cml"].count("relation ") == len(ent["relations"]) and "type SUPPREM : LineItem;" in ent["cml"]


def test_create_and_rollback_on_practice_org(work, capsys):
    org = practice_org.create(work)
    conn = FolderConnector(org)
    catalog_load.apply(conn, Dataset(work), work)
    main(["rules", "plan", "--out", str(work)])
    assert "constraint model(s)" in capsys.readouterr().out
    assert "Rules" in load_workbook(work / "rules" / "Product_Rules_Plan.xlsx").sheetnames
    assert (work / "rules" / "CPQ_BNDENT.cml").exists()
    r = rules_load.apply(FolderConnector(org), Dataset(work), work)
    assert r["errors"] == [] and r["created"]["Active models"] == 3
    sets = json.loads((org / "ExpressionSet.json").read_text())
    assert {s["ApiName"] for s in sets} == {"CPQ_BNDENT", "CPQ_BNDPRO", "CPQ_BNDEDGE"}
    assert all(s["Description"].startswith("cpq2rca:") and s["UsageType"] == "Constraint" for s in sets)
    esc = json.loads((org / "ExpressionSetConstraintObj.json").read_text())
    prc = {p["Id"] for p in json.loads((org / "ProductRelatedComponent.json").read_text())}
    ports = [e for e in esc if e["ConstraintModelTagType"] == "Port"]
    assert ports and all(e["ReferenceObjectId"] in prc for e in ports)  # every component has its Port
    model = json.loads((org / "ExpressionSetDefinitionVersion.json").read_text())[0]["ConstraintModel"]
    assert "type LineItem;" in base64.b64decode(model).decode()
    assert all(v["IsActive"] for v in json.loads((org / "ExpressionSetVersion.json").read_text()))
    again = rules_load.apply(FolderConnector(org), Dataset(work), work)  # no duplicates
    assert again["created"] == {} and all("earlier load" in e["error"] for e in again["errors"])
    rb = rules_load.rollback(FolderConnector(org), work)
    assert rb["errors"] == [] and rb["deleted"]["ExpressionSet"] == 3
    for f in ("ExpressionSet", "ExpressionSetConstraintObj", "ExpressionSetVersion", "ExpressionSetDefinitionVersion"):
        assert json.loads((org / f"{f}.json").read_text()) == [], f


def test_catalog_rollback_removes_rules_first(work):
    org = practice_org.create(work)
    catalog_load.apply(FolderConnector(org), Dataset(work), work)
    rules_load.apply(FolderConnector(org), Dataset(work), work)
    r = catalog_load.rollback(FolderConnector(org), work)
    assert r["errors"] == [] and r["deleted"]["ExpressionSet"] == 3
    assert json.loads((org / "Product2.json").read_text()) == []


def test_needs_catalog_first(work):
    org = practice_org.create(work)
    r = rules_load.apply(FolderConnector(org), Dataset(work), work)
    assert r["created"] == {} and all("load the catalog first" in e["error"] for e in r["errors"])


def test_failed_activation_is_reported(work):
    org = practice_org.create(work)
    catalog_load.apply(FolderConnector(org), Dataset(work), work)

    class Refuses(FolderConnector):
        def set_constraint_status(self, *a):
            return False, '{"success": false, "errorMessage": "Syntax error"}'

    r = rules_load.apply(Refuses(org), Dataset(work), work)
    assert "Active models" not in r["created"] and any("Syntax error" in e["error"] for e in r["errors"])


def test_rules_page_and_steps(work, tmp_path):
    from cpq2rca.pipeline import analyse
    from cpq2rca.web import app as webapp

    runs = tmp_path / "runs"
    shutil.move(str(work), runs / "demo")
    analyse(runs / "demo")
    c = webapp.create_app(runs).test_client()
    page = c.get("/run/demo/rules").get_data(as_text=True)
    assert "constraint models" in page and "sup_prem[SUPPREM]" in page and "virtual quote root" in page
