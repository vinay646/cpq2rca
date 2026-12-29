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


def test_nice_date():
    from cpq2rca.web.app import nice_date

    assert nice_date("2026-12-29T06:43:31+00:00") == "29 Dec 2026, 06:43 UTC"
    assert nice_date("2026-03-05T18:07:00") == "5 Mar 2026, 18:07"
    assert nice_date("not a date") == "not a date" and nice_date(None) == ""


def test_dashboard_readiness_and_field_tabs(run, tmp_path):
    from cpq2rca.web import app as webapp

    d, r = run
    runs = tmp_path / "runs"
    shutil.copytree(d, runs / "demo")
    c = webapp.create_app(runs).test_client()
    home = c.get("/").get_data(as_text=True)
    assert "T06:" not in home and " UTC" in home  # friendly date, not ISO
    dash = c.get("/run/demo").get_data(as_text=True)
    assert "RCA readiness" in dash and "Selling models to create" in dash and "Term Annual" in dash
    assert "/run/demo/fields?tab=rca" in dash
    rca = c.get("/run/demo/fields").get_data(as_text=True)  # first tab by default
    assert 'class="on">RCA target fields' in rca and "ProductRelationshipTypeId" in rca
    assert "Twin fields" not in rca
    objs = c.get("/run/demo/fields?tab=objects").get_data(as_text=True)
    assert "Custom fields on quote, product and order objects" in objs and "ProductRelationshipTypeId" not in objs
    logic = c.get("/run/demo/fields?tab=logic").get_data(as_text=True)
    assert "Custom fields referenced by CPQ logic" in logic
    assert c.get("/run/demo/fields?tab=bogus").status_code == 200


def test_dashboard_without_rca_fields(run, tmp_path):
    """Runs analysed by an older version have no rca_fields: no box, no RCA tab."""
    from cpq2rca.web import app as webapp

    d, r = run
    runs = tmp_path / "runs"
    shutil.copytree(d, runs / "old")
    a = json.loads((runs / "old" / "analysis.json").read_text())
    a.pop("rca_fields")
    (runs / "old" / "analysis.json").write_text(json.dumps(a))
    c = webapp.create_app(runs).test_client()
    assert "RCA readiness" not in c.get("/run/old").get_data(as_text=True)
    page = c.get("/run/old/fields").get_data(as_text=True)
    assert "RCA target fields" not in page and 'class="on">Custom &amp; twin fields' in page


def test_orphans_not_counted_as_missing_values(tmp_path):
    """Records with a blank required parent are reported as orphans only, not twice."""
    src = tmp_path / "src"
    shutil.copytree(SAMPLE, src)
    costs = json.loads((src / "SBQQ__Cost__c.json").read_text())
    for c in costs:
        c["SBQQ__Product__c"] = None  # every cost lost its product
    (src / "SBQQ__Cost__c.json").write_text(json.dumps(costs))
    run = tmp_path / "run"
    extract(FolderConnector(src), run)
    r = analyse(run)
    assert finding(r, "orphan record(s)")
    missing = finding(r, "value(s) missing")
    assert missing is None or not any("CostBookEntry" in x for x in missing["refs"])
    row = next(x for x in r["rca_fields"]["rows"] if (x["rca_object"], x["field"]) == ("CostBookEntry", "ProductId"))
    assert row["orphans_excluded"] == len(costs) and row["records"] == 0


def test_draft_quote_term_wording(run):
    _, r = run
    qt = next(i for i in r["items"] if i["name"] == "QT-0003")  # Draft in the sample
    assert qt["approach"] == "Retire" and "not printed in quote documents until it is approved" in qt["summary"]
    assert finding(r, "inactive or draft rule(s)")


def test_environment_label():
    from cpq2rca.report.docx_report import _environment

    assert _environment({"is_sandbox": True, "edition": "Enterprise Edition"}) == "Sandbox"
    assert _environment({"is_sandbox": False, "edition": "Developer Edition"}) == "Developer Edition (not production)"
    assert _environment({"is_sandbox": False, "edition": "Enterprise Edition"}) == "Production (Enterprise Edition)"
    assert _environment({}) == "-"
