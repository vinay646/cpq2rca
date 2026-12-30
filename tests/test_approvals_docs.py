"""Approval process check, quote document template, and the guided two-phase order of the steps."""
import io
import json

import pytest
from docx import Document

from cpq2rca import steps
from cpq2rca.cli import SAMPLE
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.pipeline import analyse, build_documents
from cpq2rca.web import app as webapp


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "JOBS", {})
    monkeypatch.delenv("CPQ2RCA_WEB_PASSWORD", raising=False)
    d = tmp_path / "runs" / "demo"
    extract(FolderConnector(SAMPLE), d)
    r = analyse(d)
    return d, r


def test_approval_processes_explained(run):
    _, r = run
    ap = next(i for i in r["items"] if i["type"] == "Approval Process" and i["active"])
    assert ap["category"] == "Documents & Approvals" and "Quote" in ap["rca_target"]
    assert "Average Customer Discount (%) is greater than 15" in ap["when"]
    assert ap["actions"][0].startswith("Step 1 Sales manager: the submitter's manager")
    assert "otherwise approve" in ap["actions"][1] and ap["approach"] == "Redesign"
    off = next(i for i in r["items"] if i["type"] == "Approval Process" and not i["active"])
    assert off["approach"] == "Retire" and any("could not be read" in n for n in off["notes"])


def test_document_template_built_with_logo_lines_and_conditional_terms(run):
    d, r = run
    build_documents(d, r)
    doc = Document(d / "documents" / "Quote_Document_Template.docx")
    text = "\n".join(p.text for p in doc.paragraphs)
    cells = " ".join(c.text for t in doc.tables for row in t.rows for c in row.cells)
    assert "{{#Lines}}{{ProductName}}" in cells and "{{LineTotal}}{{/Lines}}" in cells
    assert "{{#Show_Term_2}}" in text and "Dear {{ContactName}}," in text
    assert doc.sections[0].header.paragraphs[0]._p.xpath(".//pic:pic")  # company logo in the header
    plan = json.loads((d / "documents" / "template_plan.json").read_text())
    assert any(t["token"] == "PaymentTerms" for t in plan["tokens"])


def test_approvals_page_review_and_two_phases(run):
    d, r = run
    c = webapp.create_app(d.parent).test_client()
    h = {"Origin": "http://localhost"}
    page = c.get("/run/demo/approvals").get_data(as_text=True)
    assert "Quote Discount Approval" in page and "Token table" in page and "Show_Term_2" in page
    docx = c.get("/run/demo/download/documents/Quote_Document_Template.docx")
    assert docx.status_code == 200 and Document(io.BytesIO(docx.data))
    c.post("/run/demo/review/approvals", data={"back": "/run/demo/approvals"}, headers=h)
    assert "Reviewed by" in c.get("/run/demo/approvals").get_data(as_text=True)
    st = {x["key"]: x for x in steps.steps(d, r)}
    assert st["approvals"]["status"] == steps.DONE and st["approvals"]["phase"] == 1
    assert all(st[k]["phase"] == 2 and st[k]["status"] == steps.LOCKED for k in ("accounts", "contracts", "reconcile"))
    page = c.get("/run/demo/steps").get_data(as_text=True)
    assert page.index("Phase 1: Configuration migration") < page.index("Phase 2: Data migration")
    assert "Next: Mapping" in c.get("/run/demo/fields").get_data(as_text=True)


def test_client_overview_and_migration_one_pager(run):
    from cpq2rca import overview

    d, r = run
    build_documents(d, r)
    works = Document(d / "How_Your_CPQ_Org_Works.docx")
    text = "\n".join(p.text for p in works.paragraphs)
    assert "How a quote works, step by step" in text and "Price the quote." in text and "Get approval." in text
    assert "__c" not in text and "`" not in text and "(s)" not in text  # client wording
    assert works.sections[0].header.paragraphs[0]._p.xpath(".//pic:pic")  # company logo
    assert len(text.split()) < 900  # about two pages
    mig = "\n".join(p.text for p in Document(d / "Migration_At_A_Glance.docx").paragraphs)
    assert "What the migration tool does automatically" in mig and "Next steps" in mig and len(mig.split()) < 450
    assert overview.plain("sets X to the formula `A*B` from lookup table Region_Map__c") == "sets X with a formula from the table Region Map"
    c = webapp.create_app(d.parent).test_client()
    page = c.get("/run/demo/overview").get_data(as_text=True)
    assert "How your CPQ org works" in page and "Moving to Revenue Cloud at a glance" in page and "Next: Dashboard" in page
    assert c.get("/run/demo/download/How_Your_CPQ_Org_Works.docx").status_code == 200
    assert c.get("/run/demo/download/Migration_At_A_Glance.docx").status_code == 200


def test_overview_wording_helpers():
    from cpq2rca.overview import _n, _name

    assert _name("Starter PKG-START (PKG-START)") == "Starter PKG-START"
    assert _name("Edge Appliance Kit (BND-EDGE)") == "Edge Appliance Kit (BND-EDGE)"
    assert _n(1, "month") == "1 month" and _n(12, "month") == "12 months"
