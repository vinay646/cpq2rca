"""Transaction detail extract and cut-over readiness (contracts, open quotes, assets)."""

import json
import shutil

import pytest
from docx import Document
from openpyxl import load_workbook

from cpq2rca import transactions
from cpq2rca.cli import SAMPLE
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.pipeline import analyse, build_documents
from cpq2rca.web import app as webapp


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    d = tmp_path_factory.mktemp("txn")
    m = extract(FolderConnector(SAMPLE), d)
    return d, m, analyse(d)


def contract(rd, number):
    return next(c for c in rd["contracts"] if c["number"] == number)


def quote(rd, name):
    return next(q for q in rd["quotes"] if q["name"] == name)


def test_detail_extracted(run):
    d, m, _ = run
    det = m["transaction_detail"]
    for key in ("Contract", "SBQQ__Subscription__c", "Asset", "SBQQ__Quote__c", "SBQQ__QuoteLine__c",
                "Opportunity", "Account"):
        assert det[key]["status"] == "extracted", key
        assert (d / "extract" / f"txn__{key}.json").exists()
    assert "SBQQ__NetPrice__c" in det["SBQQ__Subscription__c"]["fields"]


def test_as_of_from_snapshot_date(run):
    _, _, r = run
    assert r["transactions"]["as_of"] == "2026-12-01"  # declared by the sample, not the day of the run


def test_contract_decisions(run):
    rd = run[2]["transactions"]
    assert {c["number"] for c in rd["contracts"]} == {f"0000100{i}" for i in range(1, 9)}  # 00000999 has ended
    assert contract(rd, "00001001")["decision"] == "Renew in Revenue Cloud"
    assert contract(rd, "00001002")["decision"] == "Migrate automatically"
    assert contract(rd, "00001003")["decision"] == "Migrate with review"
    assert {"mdq", "amendment_in_progress"} <= set(contract(rd, "00001003")["flags"])
    assert "product_inactive" in contract(rd, "00001004")["flags"]
    assert contract(rd, "00001005")["decision"] == "Fix data first"
    assert "evergreen" in contract(rd, "00001006")["flags"] and contract(rd, "00001006")["end"] == ""
    assert contract(rd, "00001008")["decision"] == "Contract record only"  # every line terminated
    assert rd["contracts"][0]["decision"] == "Fix data first"  # most urgent first


def test_amendments_collapsed(run):
    rd = run[2]["transactions"]
    lic = [ln for ln in rd["lines"] if ln["contract"] == "00001002" and "LIC-CORE" in ln["product"]]
    assert len(lic) == 1 and lic[0]["quantity"] == 60 and lic[0]["source_records"] == 2
    assert lic[0]["start"] == "2026-01-01"
    steps = [ln for ln in rd["lines"] if ln["contract"] == "00001003"]
    assert [ln["segment"] for ln in steps] == ["Year 1", "Year 2", "Year 3"]  # price steps stay separate


def test_open_quote_actions(run):
    rd = run[2]["transactions"]
    assert quote(rd, "Q-02001")["action"] == "Close before cut-over, else recreate"
    assert any("MDQ" in n for n in quote(rd, "Q-02002")["notes"])
    assert quote(rd, "Q-02003")["action"] == "Recreate after contracts migrate"
    assert quote(rd, "Q-02004")["action"] == "Recreate after contracts migrate"
    assert quote(rd, "Q-02005")["action"] == "Order in CPQ before cut-over"
    assert quote(rd, "Q-02006")["action"] == "Archive (rejected or lost)"
    assert quote(rd, "Q-02007")["action"] == "Archive (expired)"
    assert quote(rd, "Q-02008")["action"] == "Archive (no lines)"
    assert not any(q["name"] == "Q-02009" for q in rd["quotes"])  # already ordered
    assert rd["summary"]["quotes_to_recreate"] == 4


def test_assets_and_summary(run):
    rd = run[2]["transactions"]
    assert len(rd["assets"]) == 3  # the obsolete one is out
    s = rd["summary"]
    assert s["contracts"] == 8 and s["by_decision"]["Migrate with review"] == 3
    assert s["currencies"] == ["USD"] and s["net_value"] > 0


def test_recommendation(run):
    assert run[2]["transactions"]["recommendation"]["option"] == "C"
    base = {"contracts": 100, "by_decision": {"Migrate automatically": 100, "Migrate with review": 0,
                                               "Renew in Revenue Cloud": 0, "Contract record only": 0,
                                               "Fix data first": 0}}
    assert transactions.recommend(base)["option"] == "B"
    hard = {**base, "by_decision": {**base["by_decision"], "Migrate automatically": 40, "Migrate with review": 60}}
    assert transactions.recommend(hard)["option"] == "A"
    assert transactions.recommend({**base, "contracts": 6000})["option"] == "A"
    assert transactions.recommend({**base, "contracts": 0})["option"] == "-"


def test_findings(run):
    titles = [f["title"] for f in run[2]["findings"]]
    assert "1 active contract(s) cannot migrate until data is fixed" in titles
    assert "3 active contract(s) need review before migration" in titles
    assert "4 open quote(s) to close before cut-over or recreate" in titles
    assert any(t.startswith("Recommended cut-over: option C") for t in titles)


def test_reports(run, tmp_path):
    d, _, r = run
    out = tmp_path / "docs"
    shutil.copytree(d, out)
    docx, xlsx = build_documents(out, r)
    text = "\n".join(p.text for p in Document(docx).paragraphs)
    assert "Cut-over readiness: contracts and open quotes" in text
    assert "4. Catalog" in text  # configuration sections renumbered after the new section 3
    wb = load_workbook(xlsx)
    assert {"Contract Readiness", "Contract Lines", "Open Quotes", "Owned Assets"} <= set(wb.sheetnames)
    rows = list(wb["Contract Readiness"].values)
    assert rows[0][9] == "Decision" and len(rows) == 9


def test_web_cutover(run, tmp_path):
    d, _, _ = run
    runs = tmp_path / "runs"
    shutil.copytree(d, runs / "demo")
    c = webapp.create_app(runs).test_client()
    page = c.get("/run/demo/cutover").get_data(as_text=True)
    assert "Recommended: option C" in page and "00001005" in page and "Fix data first" in page
    page = c.get("/run/demo/cutover?decision=Fix+data+first").get_data(as_text=True)
    assert "00001005" in page and "00001002" not in page
    assert "Q-02003" in c.get("/run/demo/cutover?tab=quotes").get_data(as_text=True)
    assert "Year 2" in c.get("/run/demo/cutover?tab=lines").get_data(as_text=True)
    assert "Option C" in c.get("/run/demo").get_data(as_text=True)


def test_skip_and_older_runs(tmp_path):
    d = tmp_path / "skip"
    m = extract(FolderConnector(SAMPLE), d, transaction_detail=False)
    assert "transaction_detail" not in m and not list((d / "extract").glob("txn__*"))
    r = analyse(d)
    assert r["transactions"] is None
    runs = tmp_path / "runs"
    shutil.copytree(d, runs / "old")
    c = webapp.create_app(runs).test_client()
    assert "has no transaction detail" in c.get("/run/old/cutover").get_data(as_text=True)
    assert c.get("/run/old").status_code == 200


def test_where_drops_clauses_for_missing_fields():
    parts = [(("SBQQ__Ordered__c",), "SBQQ__Ordered__c = false"),
             (("LastModifiedDate",), "LastModifiedDate = LAST_N_DAYS:365")]
    assert transactions._where(parts, {"LastModifiedDate"}) == "(LastModifiedDate = LAST_N_DAYS:365)"
    assert transactions._where(parts, set()) == ""


def test_detail_cap_and_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(transactions, "MAX_RECORDS", 5)

    class Flaky(FolderConnector):
        def query_all(self, sobject, fields, where=""):
            if sobject == "Asset":
                raise RuntimeError("boom")
            return super().query_all(sobject, fields, where)

    m = extract(Flaky(SAMPLE), tmp_path)
    det = m["transaction_detail"]
    assert det["Contract"]["status"] == "too_many"  # 9 > 5
    assert det["Asset"]["status"] == "error"
    assert any("above the 5 limit" in w for w in m["warnings"])
    r = analyse(tmp_path)  # still analyses
    assert r["transactions"]["summary"]["contracts"] == 0


def test_sample_counts_match_detail():
    counts = json.loads((SAMPLE / "_counts.json").read_text())
    assert counts["Contract"] == len(json.loads((SAMPLE / "Contract.json").read_text()))
    assert counts["Contract.active"] == 8


def test_line_without_product(tmp_path):
    src = tmp_path / "src"
    shutil.copytree(SAMPLE, src)
    subs = json.loads((src / "SBQQ__Subscription__c.json").read_text())
    for s in subs:
        if s["Name"] == "SUB-0015":  # contract 00001007 (otherwise clean)
            s["SBQQ__Product__c"] = None
    (src / "SBQQ__Subscription__c.json").write_text(json.dumps(subs))
    extract(FolderConnector(src), tmp_path / "run")
    rd = analyse(tmp_path / "run")["transactions"]
    c = contract(rd, "00001007")
    assert c["decision"] == "Fix data first" and "no_product" in c["flags"]
    assert any("Fix the data behind the 2 blocked" in w for w in rd["recommendation"]["why"])


def test_unreadable_fields_are_not_blamed_on_data(tmp_path):
    class NoProductField(FolderConnector):
        def describe_fields(self, sobject):
            f = super().describe_fields(sobject)
            return f - {"SBQQ__Product__c"} if sobject == "SBQQ__Subscription__c" else f

    extract(NoProductField(SAMPLE), tmp_path)
    rd = analyse(tmp_path)["transactions"]
    assert not any("no_product" in c["flags"] for c in rd["contracts"])
    assert any("SBQQ__Product__c not readable" in w for w in rd["warnings"])
