"""RCA target fields: required / recommended fields from the Revenue Cloud
schema (Salesforce Labs Revenue Cloud Foundations), the CPQ field map, selling
models and custom fields that duplicate standard RCA fields."""

import importlib.util
import json
import shutil
from pathlib import Path

import pytest
from docx import Document
from openpyxl import load_workbook

from cpq2rca import rca_fields
from cpq2rca.cli import SAMPLE
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.pipeline import analyse, build_documents


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    d = tmp_path_factory.mktemp("rca")
    extract(FolderConnector(SAMPLE), d)
    return d, analyse(d)


def finding(r, start):
    return next((f for f in r["findings"] if start in f["title"]), None)


# ------------------------------------------------------------------ schema
def test_schema_source_and_required_fields():
    src = rca_fields.source_info()
    assert src["repository"].endswith("SalesforceLabs/revenue-cloud-foundations")
    assert src["license"] == "Apache-2.0" and src["api_version"]
    req = {n for n, f in rca_fields.rca_fields("QuoteLineItem").items() if f["i"] == "R"}
    assert {"PricebookEntryId", "Product2Id", "Quantity", "QuoteId"} <= req
    assert rca_fields.importance("PriceAdjustmentTier", "TierType") == "Required"
    assert rca_fields.importance("Quote", "OwnerId") == "Defaulted"
    # Optional in the schema, create-only, and needed by RCA pricing.
    assert rca_fields.importance("PricebookEntry", "ProductSellingModelId") == "Recommended (set once)"
    assert rca_fields.importance("Quote", "Description") == "Optional"


def test_field_map_matches_schema():
    """Guards the curated map against typos and against fields a schema refresh removes."""
    for (cpq_obj, rca_obj), mapping in rca_fields.FIELD_MAP.items():
        assert rca_obj in rca_fields.TARGETS[cpq_obj]
        fields = rca_fields.rca_fields(rca_obj)
        assert fields, rca_obj
        for name in mapping:
            assert name in fields, f"{rca_obj}.{name}"
    for rca_obj, name in rca_fields.RECOMMENDED:
        assert name in rca_fields.rca_fields(rca_obj), f"{rca_obj}.{name}"


def test_build_script_importance():
    path = Path(__file__).resolve().parent.parent / "tools" / "build_rca_schema.py"
    spec = importlib.util.spec_from_file_location("build_rca_schema", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    f = {"createable": True, "updateable": True, "nillable": False, "type": "string"}
    assert mod.importance("Name", f, "") == "R"
    assert mod.importance("OwnerId", f, "") == "D"
    assert mod.importance("Status", f, "Create, Defaulted on create") == "D"
    assert mod.importance("Flag", {**f, "type": "boolean"}, "") == "O"
    assert mod.importance("X", {**f, "nillable": True, "updateable": False}, "") == "C"
    assert mod.importance("X", {**f, "createable": False}, "") == "RO"


# ---------------------------------------------------------------- analysis
def test_requirements_in_analysis(run):
    _, r = run
    rca = r["rca_fields"]
    rows = {(x["rca_object"], x["field"]): x for x in rca["rows"]}
    pbe = rows[("PricebookEntry", "UnitPrice")]
    assert pbe["importance"] == "Required" and pbe["source"] == "UnitPrice" and pbe["missing"] == 0
    assert rows[("ProductRelatedComponent", "ProductRelationshipTypeId")]["status"] == "Derive"
    assert rows[("AssetStatePeriod", "AssetId")]["status"] == "Linked"
    # Transactions are counted, not extracted: guidance only, no blank counts.
    assert rows[("QuoteLineItem", "QuoteId")]["missing"] is None
    assert rows[("PriceAdjustmentTier", "TierType")]["values"] == [
        "AdjustmentPercentage", "AdjustmentAmount", "OverrideAmount"]
    assert rca["counts"]["Required"] > 20


def test_selling_models(run):
    _, r = run
    psm = {m["name"]: m for m in r["rca_fields"]["selling_models"]}
    assert set(psm) == {"One-Time", "Term Annual"}
    assert psm["Term Annual"]["pricing_term"] == 1 and psm["Term Annual"]["pricing_term_unit"] == "Annual"
    assert psm["One-Time"]["count"] == 6 and psm["Term Annual"]["count"] == 11
    f = finding(r, "Product Selling Model(s) to create")
    assert f and f["severity"] == "Medium"


def test_no_equivalent_finding(run):
    _, r = run
    f = finding(r, "have no CPQ equivalent")
    assert f and any("ProductRelationshipTypeId" in x for x in f["refs"])
    assert not any("AssetStatePeriod.AssetId" in x for x in f["refs"])  # links are not gaps
    assert finding(r, "value(s) missing") is None  # sample data is complete


def test_missing_values_and_standard_overlap(tmp_path):
    src = tmp_path / "src"
    shutil.copytree(SAMPLE, src)
    pbe = json.loads((src / "PricebookEntry.json").read_text())
    pbe[0]["UnitPrice"] = None
    (src / "PricebookEntry.json").write_text(json.dumps(pbe))
    opts = json.loads((src / "SBQQ__ProductOption__c.json").read_text())
    opts[0]["SBQQ__Feature__c"] = None
    (src / "SBQQ__ProductOption__c.json").write_text(json.dumps(opts))
    schema = json.loads((src / "_schema.json").read_text())
    schema["SBQQ__QuoteLine__c"].append({"name": "Billing_Frequency__c", "label": "Billing Frequency",
                                         "type": "picklist", "custom": True})
    (src / "_schema.json").write_text(json.dumps(schema))

    run = tmp_path / "run"
    extract(FolderConnector(src), run)
    r = analyse(run)
    f = finding(r, "value(s) missing")
    assert f["severity"] == "High"
    assert any(x.startswith("PricebookEntry.UnitPrice (required)") and "1 of" in x for x in f["refs"])
    assert any(x.startswith("ProductRelatedComponent.ProductComponentGroupId") for x in f["refs"])
    ov = r["rca_fields"]["standard_overlaps"]
    assert {"object": "SBQQ__QuoteLine__c", "field": "Billing_Frequency__c", "rca_object": "QuoteLineItem",
            "standard_field": "BillingFrequency"}.items() <= ov[0].items()
    assert finding(r, "match a standard RCA field")


# ------------------------------------------------------------------ outputs
def test_reports(run, tmp_path):
    d, r = run
    docx, xlsx = build_documents(d, r)
    text = "\n".join(p.text for p in Document(docx).paragraphs)
    assert "RCA target fields: what is required" in text
    assert "Product Selling Models to create" in text
    assert "Extracted record inventory" in text
    wb = load_workbook(xlsx)
    assert {"RCA Target Fields", "Selling Models"} <= set(wb.sheetnames)
    ws = wb["RCA Target Fields"]
    assert [c.value for c in ws[1]][:6] == ["CPQ object", "RCA object", "RCA field", "Label", "Type", "Importance"]
    assert ws.max_row == len(r["rca_fields"]["rows"]) + 1


def test_older_analysis_without_rca_fields_still_renders(run):
    d, r = run
    old = {k: v for k, v in r.items() if k != "rca_fields"}
    docx, _ = build_documents(d, old)
    assert "RCA target fields" not in "\n".join(p.text for p in Document(docx).paragraphs)


def test_web_fields_page(run, tmp_path):
    from cpq2rca.web import app as webapp

    d, _ = run
    runs = tmp_path / "runs"
    shutil.copytree(d, runs / "demo")
    page = webapp.create_app(runs).test_client().get("/run/demo/fields")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "RCA target fields: what is required" in html and "ProductRelationshipTypeId" in html


def test_home_page_shows_item_count(run, tmp_path):
    """summary['items'] must render as a number, not Jinja's dict.items method."""
    from cpq2rca.web import app as webapp

    d, r = run
    runs = tmp_path / "runs"
    shutil.copytree(d, runs / "demo")
    html = webapp.create_app(runs).test_client().get("/").get_data(as_text=True)
    assert "built-in method" not in html
    assert f"<td>{r['summary']['items']}</td>" in html
