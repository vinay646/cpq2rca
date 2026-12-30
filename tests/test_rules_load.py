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
    assert "has no product" in it["Product rule Region-specific add-ons"]["notes"][0]  # condition now translates
    assert "virtual quote root" in it["Product rule Partner discount cap"]["notes"][0]
    assert tr["counts"] == {"Translated": 7, "Partly": 1, "Manual": 5}
    # BND-ENT and BND-PRO share 9 component products: Revenue Cloud allows a product in one active model only
    assert [m["bundle"] for m in tr["models"]] == ["BND-EDGE", "BND-ENT + BND-PRO"]
    ent = next(m for m in tr["models"] if "BND-ENT" in m["bundle"])
    assert ent["api_name"] == "CPQ_BNDENT_BNDPRO" and len(ent["parts"]) == 2
    assert ent["cml"].count("relation ") == len(ent["relations"]) and "type SUPPREM : LineItem;" in ent["cml"]
    assert ent["cml"].count("type SUPPREM : LineItem;") == 1 and ent["cml"].count("type LineItem;") == 1


def test_create_and_rollback_on_practice_org(work, capsys):
    org = practice_org.create(work)
    conn = FolderConnector(org)
    catalog_load.apply(conn, Dataset(work), work)
    main(["rules", "plan", "--out", str(work)])
    assert "constraint model(s)" in capsys.readouterr().out
    assert "Rules" in load_workbook(work / "rules" / "Product_Rules_Plan.xlsx").sheetnames
    assert (work / "rules" / "CPQ_BNDENT_BNDPRO.cml").exists()
    r = rules_load.apply(FolderConnector(org), Dataset(work), work)
    assert r["errors"] == [] and r["created"]["Active models"] == 2
    sets = [x for x in json.loads((org / "ExpressionSet.json").read_text()) if x.get("UsageType") == "Constraint"]
    assert {s["ApiName"] for s in sets} == {"CPQ_BNDENT_BNDPRO", "CPQ_BNDEDGE"}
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
    assert rb["errors"] == [] and rb["deleted"]["ExpressionSet"] == 2
    for f in ("ExpressionSet", "ExpressionSetConstraintObj", "ExpressionSetVersion", "ExpressionSetDefinitionVersion"):
        left = [x for x in json.loads((org / f"{f}.json").read_text()) if "PRACTICE" not in x["Id"]]
        assert left == [], f  # only the org's own pricing procedure stays


def test_catalog_rollback_removes_rules_first(work):
    org = practice_org.create(work)
    catalog_load.apply(FolderConnector(org), Dataset(work), work)
    rules_load.apply(FolderConnector(org), Dataset(work), work)
    r = catalog_load.rollback(FolderConnector(org), work)
    assert r["errors"] == [] and r["deleted"]["ExpressionSet"] == 2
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


def add_attribute_rules(work):
    """Like the live org: rules on configuration attributes (a checkbox and a picklist) of a bundle."""
    ext = work / "extract"

    def put(obj, recs):
        f = ext / f"{obj}.json"
        f.write_text(json.dumps(json.loads(f.read_text()) + recs))

    schema = json.loads((ext / "_schema.json").read_text())
    schema["SBQQ__QuoteLine__c"].append({"name": "Data_Migration_Required__c", "label": "Data Migration Required",
                                         "type": "boolean", "custom": True, "formula": False, "reference_to": []})
    (ext / "_schema.json").write_text(json.dumps(schema))
    ent = "01t5g0000000002AAA"
    put("SBQQ__ConfigurationAttribute__c", [{"Id": "a19X1", "Name": "Data Migration Required", "SBQQ__Product__c": ent,
                                              "SBQQ__TargetField__c": "Data_Migration_Required__c"}])
    put("SBQQ__ProductRule__c", [
        {"Id": "a21X1", "Name": "Migration needs premium support", "SBQQ__Active__c": True, "SBQQ__Type__c": "Selection",
         "SBQQ__Scope__c": "Product", "SBQQ__ConditionsMet__c": "All"},
        {"Id": "a21X2", "Name": "No APAC with migration", "SBQQ__Active__c": True, "SBQQ__Type__c": "Validation",
         "SBQQ__Scope__c": "Product", "SBQQ__ConditionsMet__c": "All",
         "SBQQ__ErrorMessage__c": "Data migration is not offered in APAC."}])
    put("SBQQ__ErrorCondition__c", [
        {"Id": "a1YX1", "SBQQ__Rule__c": "a21X1", "SBQQ__Index__c": 1, "SBQQ__TestedObject__c": "Configuration Attributes",
         "SBQQ__TestedAttribute__c": "a19X1", "SBQQ__Operator__c": "equals", "SBQQ__FilterType__c": "Value",
         "SBQQ__FilterValue__c": "true"},
        {"Id": "a1YX2", "SBQQ__Rule__c": "a21X2", "SBQQ__Index__c": 1, "SBQQ__TestedObject__c": "Configuration Attributes",
         "SBQQ__TestedField__c": "Data_Migration_Required__c", "SBQQ__Operator__c": "equals",
         "SBQQ__FilterType__c": "Value", "SBQQ__FilterValue__c": "true"},
        {"Id": "a1YX3", "SBQQ__Rule__c": "a21X2", "SBQQ__Index__c": 2, "SBQQ__TestedObject__c": "Configuration Attributes",
         "SBQQ__TestedField__c": "Deployment_Region__c", "SBQQ__Operator__c": "equals",
         "SBQQ__FilterType__c": "Value", "SBQQ__FilterValue__c": "APAC"}])
    put("SBQQ__ProductAction__c", [{"Id": "a1ZX1", "SBQQ__Rule__c": "a21X1", "SBQQ__Type__c": "Add",
                                    "SBQQ__Product__c": "01t5g0000000012AAA"}])
    put("SBQQ__ConfigurationRule__c", [
        {"Id": "a23X1", "SBQQ__Product__c": ent, "SBQQ__ProductRule__c": "a21X1", "SBQQ__Active__c": True},
        {"Id": "a23X2", "SBQQ__Product__c": ent, "SBQQ__ProductRule__c": "a21X2", "SBQQ__Active__c": True}])


def test_attribute_rules_translate(work):
    add_attribute_rules(work)
    tr = rules_load.translate(Dataset(work))
    it = by_source(tr)
    assert it["Product rule Migration needs premium support"]["cml"] == [
        'require(Data_Migration_Required == true, sup_prem[SUPPREM] == 1, "Migration needs premium support");']
    assert it["Product rule No APAC with migration"]["cml"] == [
        'constraint(!((Data_Migration_Required == true) && (Deployment_Region == "APAC")), '
        '"Data migration is not offered in APAC.");']
    ent = next(m for m in tr["models"] if "BND-ENT" in m["bundle"])["cml"]
    assert "boolean Data_Migration_Required;" in ent and 'string Deployment_Region = ["US", "EU", "APAC"];' in ent


def test_attributes_created_and_rolled_back(work):
    add_attribute_rules(work)
    org = practice_org.create(work)
    r = catalog_load.apply(FolderConnector(org), Dataset(work), work)
    assert r["errors"] == [] and r["created"]["AttributeDefinition"] == 2 and r["created"]["AttributePicklistValue"] == 3
    load = lambda o: json.loads((org / f"{o}.json").read_text())  # noqa: E731
    cls = load("ProductClassification")
    assert len(cls) == 1 and cls[0]["Status"] == "Active" and cls[0]["Code"].startswith("CPQ2RCA_")
    assert all(p["Status"] == "Active" for p in load("AttributePicklist"))
    ent = next(p for p in load("Product2") if p["ProductCode"] == "BND-ENT")
    assert ent["BasedOnId"] == cls[0]["Id"]
    assert {d["DeveloperName"] for d in load("AttributeDefinition")} == {"Deployment_Region", "Data_Migration_Required"}
    assert len(load("ProductClassificationAttr")) == 2
    rr = rules_load.apply(FolderConnector(org), Dataset(work), work)
    assert rr["errors"] == []
    rb = catalog_load.rollback(FolderConnector(org), work)
    assert rb["errors"] == []
    for o in ("Product2", "ProductClassification", "ProductClassificationAttr", "AttributeDefinition",
              "AttributePicklist", "AttributePicklistValue"):
        assert load(o) == [], o
    assert [x["ApiName"] for x in load("ExpressionSet")] == ["RLM_DefaultPricingProcedure"]


def test_existing_attribute_is_reused_not_deleted(work):
    add_attribute_rules(work)
    org = practice_org.create(work)
    (org / "AttributeDefinition.json").write_text(json.dumps([{
        "Id": "0tjTHEIRS", "Name": "Deployment_Region", "DeveloperName": "Deployment_Region", "Label": "Region",
        "DataType": "Picklist", "IsActive": True, "Code": "REGION", "PicklistId": ""}]))
    r = catalog_load.apply(FolderConnector(org), Dataset(work), work)
    assert r["created"]["AttributeDefinition"] == 1 and "AttributePicklist" not in r["created"]
    pca = json.loads((org / "ProductClassificationAttr.json").read_text())
    assert "0tjTHEIRS" in {x["AttributeDefinitionId"] for x in pca}
    catalog_load.rollback(FolderConnector(org), work)
    assert [d["Id"] for d in json.loads((org / "AttributeDefinition.json").read_text())] == ["0tjTHEIRS"]


def test_attribute_failure_does_not_block_products(work):
    add_attribute_rules(work)
    org = practice_org.create(work)

    class NoClasses(FolderConnector):
        def create(self, sobject, records):
            if sobject == "ProductClassification":
                return [{"success": False, "errors": [{"statusCode": "X", "message": "no"}]} for _ in records]
            return super().create(sobject, records)

    r = catalog_load.apply(NoClasses(org), Dataset(work), work)
    codes = {p["ProductCode"] for p in json.loads((org / "Product2.json").read_text())}
    assert "BND-ENT" in codes and any("without its attributes" in e["error"] for e in r["errors"])


def test_show_hide_enable_disable(work):
    add_attribute_rules(work)
    f = work / "extract" / "SBQQ__ProductAction__c.json"
    acts = json.loads(f.read_text())
    a = next(x for x in acts if x["Id"] == "a1ZX1")
    out = {}
    for kind in ("Hide", "Show", "Disable", "Enable", "Enable & Add"):
        a["SBQQ__Type__c"] = kind
        f.write_text(json.dumps(acts))
        out[kind] = by_source(rules_load.translate(Dataset(work)))["Product rule Migration needs premium support"]
    c = "Data_Migration_Required == true"
    assert out["Hide"]["cml"] == [f'rule({c}, "hide", "relation", "sup_prem", "type", "SUPPREM");']
    assert out["Show"]["cml"] == [f'rule(!({c}), "hide", "relation", "sup_prem", "type", "SUPPREM");']
    assert out["Disable"]["cml"] == [f'rule({c}, "disable", "relation", "sup_prem", "type", "SUPPREM");']
    assert out["Enable"]["cml"] == [f'rule(!({c}), "disable", "relation", "sup_prem", "type", "SUPPREM");']
    assert len(out["Enable & Add"]["cml"]) == 2 and out["Enable & Add"]["status"] == "Translated"


def test_attribute_shared_by_two_bundles_created_once(work):
    """Live finding: two bundles with the same configuration-attribute field -> one attribute definition."""
    add_attribute_rules(work)
    f = work / "extract" / "SBQQ__ConfigurationAttribute__c.json"
    f.write_text(json.dumps(json.loads(f.read_text()) + [{
        "Id": "a19X2", "Name": "Data Migration Required", "SBQQ__Product__c": "01t5g0000000001AAA",
        "SBQQ__TargetField__c": "Data_Migration_Required__c"}]))
    org = practice_org.create(work)
    r = catalog_load.apply(FolderConnector(org), Dataset(work), work)
    assert r["errors"] == []
    defs = json.loads((org / "AttributeDefinition.json").read_text())
    assert sorted(d["DeveloperName"] for d in defs) == ["Data_Migration_Required", "Deployment_Region"]
    pca = json.loads((org / "ProductClassificationAttr.json").read_text())
    mig = next(d["Id"] for d in defs if d["DeveloperName"] == "Data_Migration_Required")
    assert sum(1 for x in pca if x["AttributeDefinitionId"] == mig) == 2


def test_expression_set_fields_the_org_lacks_are_not_sent(work):
    """Live finding: an org without ExpressionSet.ResourceInitializationType."""
    org = practice_org.create(work)
    fl = json.loads((org / "_fields.json").read_text())
    fl["ExpressionSet"] = [k for k in fl["ExpressionSet"] if k != "ResourceInitializationType"]
    (org / "_fields.json").write_text(json.dumps(fl))
    catalog_load.apply(FolderConnector(org), Dataset(work), work)
    r = rules_load.apply(FolderConnector(org), Dataset(work), work)
    assert r["errors"] == []
    assert all("ResourceInitializationType" not in s for s in json.loads((org / "ExpressionSet.json").read_text()))


def test_practice_org_refuses_a_product_in_two_active_models(work):
    """Live finding, enforced offline: a model whose products are in another active model does not activate."""
    org = practice_org.create(work)
    conn = FolderConnector(org)
    catalog_load.apply(conn, Dataset(work), work)
    real = rules_load._group
    rules_load._group = lambda models, built: [{**m, "parts": [{"bundle_id": m["bundle_id"], "bundle": m["bundle"],
                                                                 "type": m["type"], "relations": m["relations"]}]}
                                               for m in models]  # the old one-model-per-bundle behaviour
    try:
        r = rules_load.apply(conn, Dataset(work), work)
    finally:
        rules_load._group = real
    assert any("included in other active models" in e["error"] for e in r["errors"])


def test_count_summary_variables_by_product_name():
    from types import SimpleNamespace

    from cpq2rca.rules_load import _summary_condition

    B = lambda: SimpleNamespace(by_name={"training": [("training", "TRAIN", {})]}, by_code={})  # noqa: E731

    v = {"Name": "Training lines", "SBQQ__AggregateFunction__c": "Count", "SBQQ__AggregateField__c": "Quantity",
         "SBQQ__FilterField__c": "SBQQ__ProductName__c", "SBQQ__Operator__c": "equals",
         "SBQQ__FilterValue__c": "Training", "SBQQ__TargetObject__c": "Product Option", "SBQQ__Scope__c": "Quote"}
    assert _summary_condition(v, "==", "1", B())[0] == "training[TRAIN] > 0"
    assert _summary_condition(v, "==", "0", B())[0] == "training[TRAIN] == 0"
    assert _summary_condition(v, ">", "2", B())[0] is None  # not exact: left for manual rebuild
    assert "whole quote" in _summary_condition(v, "!=", "0", B())[1]
    assert _summary_condition(dict(v, SBQQ__AggregateFunction__c="Sum"), ">=", "3", B())[0] == "training[TRAIN] >= 3"
    assert _summary_condition(dict(v, SBQQ__FilterValue__c="Other"), "==", "1", B())[0] is None


def test_merged_models_get_unique_short_names_and_a_warning():
    from cpq2rca import rules_load as rl

    few = rl.merged_api_name(["BND-A", "BND-B"], ["a1", "b1"])
    assert few == "CPQ_" + rl._ident("BND-A") + "_" + rl._ident("BND-B")  # short joins keep the earlier name
    many = [f"PLATFORM-BUNDLE-{i:02d}" for i in range(12)]
    one = rl.merged_api_name(many, [f"id{i}" for i in range(12)])
    other = rl.merged_api_name(many[:11] + ["PLATFORM-BUNDLE-99"], [f"id{i}" for i in range(11)] + ["idX"])
    assert len(one) <= 70 and len(other) <= 70 and one != other  # truncation can no longer collide
    assert one.startswith("CPQ_" + rl._ident(many[0])[:20]) and "_PLUS11_" in one
    assert "6 bundles share" in rl.merge_warning(6)
