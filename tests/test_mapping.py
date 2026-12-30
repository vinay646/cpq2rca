"""Migration mapping: review in the app, Excel round trip, and the loads honouring "Do not migrate"."""
import io
import json

import pytest

from cpq2rca import mapping, pricing_load
from cpq2rca.cli import SAMPLE
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.model import Dataset
from cpq2rca.pipeline import analyse
from cpq2rca.web import app as webapp


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "JOBS", {})
    monkeypatch.delenv("CPQ2RCA_WEB_PASSWORD", raising=False)
    d = tmp_path / "runs" / "demo"
    extract(FolderConnector(SAMPLE), d)
    analyse(d)
    return d, json.loads((d / "analysis.json").read_text())


def test_suggestions_then_saved_decisions_with_history(run):
    d, a = run
    m = mapping.rows(d, a)
    assert m["summary"]["approved"] == 0 and len(m["items"]) == len(a["items"])
    retire = next(x for x in m["items"] if x["approach"] == "Retire")
    assert retire["decision"] == "Do not migrate" and not retire["saved"]
    f = next(x for x in m["fields"] if x["key"] == "Deployment_Region__c")
    assert f["target"].endswith(".Deployment_Region__c")
    it = m["items"][0]
    n = mapping.save(d, "item", {it["key"]: {**it, "status": "Approved", "owner": "Pricing lead"}}, "tester")
    assert n == 1 and mapping.save(d, "item", {it["key"]: {**it, "status": "Approved", "owner": "Pricing lead"}}) == 0
    m = mapping.rows(d, a)
    assert m["summary"]["approved"] == 1 and m["history"][-1]["change"]["status"] == [None, "Approved"]
    assert mapping.save(d, "item", {it["key"]: {**it, "decision": "nonsense"}}) == 1
    assert mapping.load(d)["items"][it["key"]]["decision"] == "Decide later"


def test_do_not_migrate_is_left_out_of_the_loads(run):
    d, _a = run
    rule = next(r for r in Dataset(d).get("SBQQ__PriceRule__c") if r.get("SBQQ__Active__c"))
    mapping.save(d, "item", {rule["Id"]: {"target": "", "decision": "Do not migrate", "status": "Approved"}})
    full, mapped = Dataset(d), Dataset(d, use_mapping=True)
    assert rule["Id"] in {r["Id"] for r in full.get("SBQQ__PriceRule__c")}
    assert rule["Id"] not in {r["Id"] for r in mapped.get("SBQQ__PriceRule__c")}
    assert mapped.mapping_skipped == [rule["Id"]]
    names = json.dumps(pricing_load.translate(mapped), default=str)
    assert rule["Name"] not in names
    mapping.save(d, "field", {"Deployment_Region__c": {"decision": "Do not migrate"}})
    from cpq2rca import context_load
    p = {x["field"]: x for x in context_load.plan(mapped, d)}
    if "Deployment_Region__c" in p:
        assert p["Deployment_Region__c"]["reason"] == "mapping: Do not migrate"


def test_excel_round_trip(run, tmp_path):
    d, a = run
    p = mapping.write_xlsx(d, a, tmp_path / "m.xlsx")
    from openpyxl import load_workbook
    wb = load_workbook(p)
    ws = wb["Configuration Items"]
    hdr = [c.value for c in ws[1]]
    ws.cell(2, hdr.index("Review status") + 1, "Approved")
    ws.cell(2, hdr.index("Owner") + 1, "Client architect")
    ws.cell(3, hdr.index("Decision") + 1, "Bogus")
    wf = wb["Custom Fields"]
    fh = [c.value for c in wf[1]]
    wf.cell(2, fh.index("Decision") + 1, "Rebuild by hand")
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    r = mapping.import_xlsx(d, buf, "client")
    assert r["fields"] == 1 and any("Bogus" in e for e in r["errors"])
    first = ws.cell(2, 1).value
    assert mapping.load(d)["items"][first]["owner"] == "Client architect"


def test_mapping_page_save_bulk_and_steps(run):
    d, a = run
    c = webapp.create_app(d.parent).test_client()
    h = {"Origin": "http://localhost"}
    page = c.get("/run/demo/mapping").get_data(as_text=True)
    assert "Migration mapping" in page and "Save changes" in page and "loaded by the tool" in page
    m = mapping.rows(d, a)
    form = {"kind": "item", "key": [x["key"] for x in m["items"][:3]]}
    for x in m["items"][:3]:
        for f in ("target", "decision", "owner", "status", "comment"):
            form[f"{f}|{x['key']}"] = form[f"o_{f}|{x['key']}"] = x[f]
    form[f"comment|{m['items'][0]['key']}"] = "checked with the client"
    c.post("/run/demo/mapping", data=form, headers=h)
    saved = mapping.load(d)["items"]
    assert list(saved) == [m["items"][0]["key"]]  # only the changed row is saved
    form["sel"] = [x["key"] for x in m["items"][:3]]
    form["bulk"] = "approve"
    c.post("/run/demo/mapping", data=form, headers=h)
    assert mapping.rows(d, a)["summary"]["approved"] == 3
    assert "Review the migration mapping" in c.get("/run/demo/steps").get_data(as_text=True)
    assert c.get("/run/demo/mapping.xlsx").status_code == 200
