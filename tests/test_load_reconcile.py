"""Load files (dry run) and the post-load reconciliation."""

import csv
import json
import shutil

import pytest
from openpyxl import load_workbook

from cpq2rca import loadfiles, reconcile
from cpq2rca.cli import SAMPLE, main
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.pipeline import analyse
from cpq2rca.web import app as webapp


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    d = tmp_path_factory.mktemp("load")
    extract(FolderConnector(SAMPLE), d)
    r = analyse(d)
    return d, r, json.loads((d / "load" / "manifest.json").read_text())


def payload(d, name):
    return json.loads((d / "load" / name).read_text())


def test_files_written(run):
    d, r, m = run
    files = {p["file"] for p in m["payloads"]}
    assert {"orders/ORDER-00001002.json", "orders/ORDER-00001003.json", "orders/ORDER-00001007.json",
            "quotes/RENEW-00001001.json", "quotes/QUOTE-Q-02001.json"} <= files
    assert not any("00001005" in f or "00001008" in f for f in files)  # blocked / nothing to load
    assert {s["source"] for s in m["skipped"]} >= {"Contract 00001005", "Contract 00001008"}
    assert [x["source"] for x in m["manual"]] == ["Quote Q-02003 (Amendment)", "Quote Q-02004 (Renewal)"]
    assert m["summary"]["by_status"]["blocked"] == 0 and r["load"]["summary"] == m["summary"]
    for f in ("lookups.csv", "xref.csv", "README.txt"):
        assert (d / "load" / f).exists()


def test_order_body(run):
    d, _, _ = run
    body = payload(d, "orders/ORDER-00001002.json")
    assert body["pricingPref"] == "Skip" and body["configurationPref"]["configurationMethod"] == "Skip"
    head, *items = [r["record"] for r in body["graph"]["records"]]
    assert head["OrderReferenceNumber"] == "CPQ-00001002" and head["Status"] == "Draft"
    assert head["EffectiveDate"] == "2026-01-01" and head["Pricebook2Id"].startswith("{{Pricebook2:")
    lic = next(i for i in items if "LIC-CORE" in i["PricebookEntryId"])
    assert lic["Quantity"] == 60 and lic["OrderId"] == "@{refOrder.id}"
    assert round(lic["UnitPrice"] * lic["Quantity"]) == 50 * 1150 + 10 * 980  # amendment folded in, value kept
    assert lic["EndDate"] == "2027-12-31" and lic["BillingFrequency2"] == "Annual"
    assert lic["PricebookEntryId"] == "{{PricebookEntry:LIC-CORE|Term Annual|USD}}"


def test_selling_model_rules(run):
    d, _, _ = run
    ever = payload(d, "orders/ORDER-00001006.json")["graph"]["records"][1]["record"]
    assert "Evergreen" in ever["ProductSellingModelId"] and "EndDate" not in ever and ever["BillingFrequency2"]
    assets = next(p for p in run[2]["payloads"] if p["file"].startswith("orders/ASSETS-"))
    one = payload(d, assets["file"])["graph"]["records"][1]["record"]
    assert "One-Time" in one["ProductSellingModelId"] and "EndDate" not in one and "BillingFrequency2" not in one


def test_renewal_and_open_quotes(run):
    d, _, _ = run
    head, *lines = [r["record"] for r in payload(d, "quotes/RENEW-00001001.json")["graph"]["records"]]
    assert head["StartDate"] == "2027-03-01" and head["Name"].endswith("(from CPQ)")
    assert all(ln["EndDate"] == "2028-02-29" for ln in lines if "EndDate" in ln)  # 12-month renewal term
    q = payload(d, "quotes/QUOTE-Q-02001.json")
    assert q["pricingPref"] == "System"  # recreated quotes are repriced
    assert next(p for p in run[2]["payloads"] if p["file"] == "quotes/QUOTE-Q-02001.json")["status"] == "standby"


def test_dry_check_catches_problems():
    body = {"graph": {"records": [
        {"referenceId": "refOrder", "record": {"attributes": {"type": "Order"}, "Status": "Open", "Bogus__x": 1}},
        {"referenceId": "l0", "record": {"attributes": {"type": "OrderItem"}, "OrderId": "@{refOrder.id}",
                                          "PricebookEntryId": "{{PricebookEntry:X}}", "Quantity": 0,
                                          "ProductSellingModelId": "{{ProductSellingModel:One-Time}}",
                                          "BillingFrequency2": "Monthly", "ServiceDate": "2026-05-01",
                                          "EndDate": "2026-04-01"}}]}}
    msgs = " | ".join(c["message"] for c in loadfiles.check(body))
    for expected in ("Order.Bogus__x is not a field", "'Open' is not an allowed value", "Required Order.EffectiveDate",
                     "Quantity must be above zero", "No unit price", "is before the start",
                     "One-time lines take no billing frequency"):
        assert expected in msgs, expected


def test_lookups_and_xref(run):
    d, _, _ = run
    rows = list(csv.DictReader((d / "load" / "lookups.csv").read_text().splitlines()))
    kinds = {r["kind"] for r in rows}
    assert kinds == {"Pricebook2", "PricebookEntry", "ProductSellingModel"}  # same-org: ids kept
    xref = list(csv.DictReader((d / "load" / "xref.csv").read_text().splitlines()))
    lic = next(x for x in xref if x["file"] == "orders/ORDER-00001002.json" and "LIC-CORE" in x["product"])
    assert len(lic["CPQ ids"].split()) == 2


def test_cross_org_tokens(run, tmp_path):
    d, _, _ = run
    from cpq2rca.model import Dataset

    shutil.copytree(d, tmp_path / "x")
    ds = Dataset(tmp_path / "x")
    r = json.loads((tmp_path / "x" / "analysis.json").read_text())
    loadfiles.build(ds, r, same_org=False)
    head = payload(tmp_path / "x", "orders/ORDER-00001002.json")["graph"]["records"][0]["record"]
    assert head["AccountId"].startswith("{{Account:") and "ContractId" not in head


# ------------------------------------------------------------------ reconciliation
def simulate_target(d, tmp_path, activate=True, tweak=None):
    """A Revenue Cloud org into which the load files were loaded as they are."""
    tgt = tmp_path / "target"
    tgt.mkdir()
    products = json.loads((SAMPLE / "Product2.json").read_text())
    orders, items, assets = [], [], []
    for f in sorted((d / "load" / "orders").glob("*.json")):
        recs = [r["record"] for r in json.loads(f.read_text())["graph"]["records"]]
        oid = f"801{len(orders):015d}"
        orders.append({"Id": oid, "OrderReferenceNumber": recs[0]["OrderReferenceNumber"], "Name": recs[0]["Name"],
                       "Status": "Activated" if activate else "Draft", "AccountId": recs[0]["AccountId"]})
        for rec in recs[1:]:
            items.append({"Id": f"802{len(items):015d}", "OrderId": oid, "Product2Id": rec["Product2Id"],
                          "Quantity": rec["Quantity"], "UnitPrice": rec["UnitPrice"], "EndDate": rec.get("EndDate")})
            if activate:
                assets.append({"Id": f"02i{len(assets):015d}", "AccountId": recs[0]["AccountId"],
                               "Product2Id": rec["Product2Id"], "CurrentQuantity": rec["Quantity"]})
    data = {"Order": orders, "OrderItem": items, "Asset": assets, "Product2": products, "Quote": [],
            "QuoteLineItem": []}
    if tweak:
        tweak(data)
    for k, v in data.items():
        (tgt / f"{k}.json").write_text(json.dumps(v))
    return tgt


def test_nothing_loaded(run, tmp_path):
    d, _, _ = run
    empty = tmp_path / "empty"
    empty.mkdir()
    for k in ("Order", "OrderItem", "Asset", "Product2", "Quote", "QuoteLineItem"):
        (empty / f"{k}.json").write_text("[]")
    res = reconcile.reconcile(d, reconcile.read_target(FolderConnector(empty))[0])
    assert res["summary"]["verdict"] == "Nothing loaded yet"
    assert all(o["status"] == "Not loaded" for o in res["orders"])


def test_perfect_load_matches(run, tmp_path):
    d, _, _ = run
    tgt = simulate_target(d, tmp_path)
    res = reconcile.reconcile(d, reconcile.read_target(FolderConnector(tgt))[0])
    assert res["summary"]["verdict"] == "All orders match", [o for o in res["orders"] if o["status"] != "Match"]
    assert res["summary"]["asset_mismatches"] == 0 and res["summary"]["assets_checked"] > 0


def test_differences_found(run, tmp_path):
    d, _, _ = run

    def tweak(data):
        lic = next(i for i in data["OrderItem"] if i["Quantity"] == 60)  # 00001002 LIC-CORE
        lic["Quantity"] = 50
        data["Order"][0]["Status"] = "Draft"
        data["Asset"] = data["Asset"][:-1]  # an asset of an activated order is missing

    tgt = simulate_target(d, tmp_path, tweak=tweak)
    res = reconcile.reconcile(d, reconcile.read_target(FolderConnector(tgt))[0])
    assert res["summary"]["verdict"] == "Differences to resolve"
    o = next(o for o in res["orders"] if o["order"] == "CPQ-00001002")
    assert o["status"] == "Mismatch" and any("quantity 50 instead of 60" in x for x in o["differences"])
    assert any(o["status"] == "Draft (not activated)" for o in res["orders"])
    assert any(a["status"] != "Match" for a in res["assets"])


def test_cli_reconcile_and_web(run, tmp_path, capsys):
    d, _, _ = run
    work = tmp_path / "run"
    shutil.copytree(d, work)
    tgt = simulate_target(d, tmp_path)
    main(["reconcile", "--out", str(work), "--target", f"folder:{tgt}"])
    assert "All orders match" in capsys.readouterr().out
    wb = load_workbook(work / "Reconciliation.xlsx")
    assert {"Summary", "Orders", "Order Lines", "Assets", "Quotes"} <= set(wb.sheetnames)
    runs = tmp_path / "runs"
    shutil.copytree(work, runs / "demo")
    c = webapp.create_app(runs).test_client()
    page = c.get("/run/demo/cutover?tab=load").get_data(as_text=True)
    assert "ORDER-00001002.json" in page and "initiateAmendment" in page
    page = c.get("/run/demo/cutover?tab=recon").get_data(as_text=True)
    assert "All orders match" in page and "CPQ-00001002" in page
    assert c.get("/run/demo/download/load.zip").status_code == 200
    assert c.get("/run/demo/download/Reconciliation.xlsx").status_code == 200


def test_reports_mention_load_files(run, tmp_path):
    from docx import Document

    from cpq2rca.pipeline import build_documents

    d, r, _ = run
    shutil.copytree(d, tmp_path / "docs")
    docx, xlsx = build_documents(tmp_path / "docs", r)
    assert "Load files (dry run)" in "\n".join(p.text for p in Document(docx).paragraphs)
    assert "Load Files" in load_workbook(xlsx).sheetnames


# ------------------------------------------------------------------ target check (resolve)
def make_rca_target(tmp_path, org_id="00DRCA000000001AAA", drop_pbe=None):
    """A Revenue Cloud org with the sample catalog loaded (new ids), selling models and price book entries."""
    tgt = tmp_path / "rca"
    tgt.mkdir()
    products = json.loads((SAMPLE / "Product2.json").read_text())
    prods = [{"Id": f"01tRCA{i:012d}", "ProductCode": p["ProductCode"], "Name": p["Name"], "IsActive": True}
             for i, p in enumerate(products)]
    psms = [{"Id": "0jPRCA000000001", "Name": "Term Annual", "SellingModelType": "TermDefined", "PricingTerm": 1,
             "PricingTermUnit": "Annual", "Status": "Active"},
            {"Id": "0jPRCA000000002", "Name": "One Time", "SellingModelType": "OneTime", "Status": "Active"},
            {"Id": "0jPRCA000000003", "Name": "Evergreen Yearly", "SellingModelType": "Evergreen", "PricingTerm": 1,
             "PricingTermUnit": "Annual", "Status": "Active"}]
    book = {"Id": "01sRCA000000001", "Name": "Standard Price Book", "IsStandard": True, "IsActive": True}
    pbes = [{"Id": f"01uRCA{i:03d}{j}", "Product2Id": p["Id"], "Pricebook2Id": book["Id"],
             "ProductSellingModelId": m["Id"], "CurrencyIsoCode": "USD", "IsActive": True}
            for i, p in enumerate(prods) for j, m in enumerate(psms) if p["ProductCode"] != drop_pbe]
    accounts = [{"Id": f"001RCA{i:012d}", "Name": a["Name"]}
                for i, a in enumerate(json.loads((SAMPLE / "Account.json").read_text()))]
    data = {"Pricebook2": [book], "ProductSellingModel": psms, "Product2": prods, "PricebookEntry": pbes,
            "Account": accounts, "Order": [], "OrderItem": [], "Quote": [], "QuoteLineItem": []}
    for k, v in data.items():
        (tgt / f"{k}.json").write_text(json.dumps(v))
    (tgt / "_org.json").write_text(json.dumps({"org_id": org_id, "org_name": "RCA sandbox", "is_sandbox": True}))
    return tgt


def test_resolve_separate_org(run, tmp_path):
    from cpq2rca import target

    d, _, _ = run
    work = tmp_path / "w"
    shutil.copytree(d, work)
    res = target.check(FolderConnector(make_rca_target(tmp_path, drop_pbe="SUP-STD")), work)
    assert res["same_org"] is False
    lk = res["lookups"]
    unresolved = {u["token"] for u in lk["unresolved"]}
    # selling models resolved by meaning: "One Time" / "Evergreen Yearly" have other names in the target
    assert "{{ProductSellingModel:One-Time}}" not in unresolved
    assert "{{ProductSellingModel:Evergreen Annual}}" not in unresolved
    assert unresolved == {"{{PricebookEntry:SUP-STD|Term Annual|USD}}"}  # the one entry we left out
    body = json.loads((work / "load" / "resolved" / "orders" / "ORDER-00001002.json").read_text())
    head, item = body["graph"]["records"][0]["record"], body["graph"]["records"][1]["record"]
    assert head["AccountId"].startswith("001RCA") and head["Pricebook2Id"] == "01sRCA000000001"
    assert item["Product2Id"].startswith("01tRCA") and item["PricebookEntryId"].startswith("01uRCA")
    assert "{{" not in json.dumps(body)
    assert not (work / "load" / "resolved" / "quotes" / "RENEW-00001001.json").exists()  # needs SUP-STD
    assert any("SUP-STD" in g for g in res["catalog_gaps"])
    assert not any("Contoso" in g for g in res["catalog_gaps"])  # no account names in printed gaps
    rows = list(csv.DictReader((work / "load" / "lookups.csv").read_text().splitlines()))
    assert all(r["target id (fill in)"] for r in rows if r["kind"] == "Account")
    assert "Load Files" in load_workbook(work / "Target_Check.xlsx").sheetnames


def test_resolve_same_org_and_cli(run, tmp_path, capsys):
    d, _, _ = run
    work = tmp_path / "w"
    shutil.copytree(d, work)
    tgt = make_rca_target(tmp_path, org_id="00D5g0000000NWCAA2")  # the sample's own org id
    main(["resolve", "--out", str(work), "--target", f"folder:{tgt}"])
    out = capsys.readouterr().out
    assert "same org as CPQ" in out and "Lookups resolved" in out
    head = json.loads((work / "load" / "orders" / "ORDER-00001002.json").read_text())["graph"]["records"][0]["record"]
    assert head["ContractId"] == "8005g0000000002AAA"  # same org: the Contract stays linked


def test_web_shows_target_check(run, tmp_path):
    from cpq2rca import target

    d, _, _ = run
    runs = tmp_path / "runs"
    shutil.copytree(d, runs / "demo")
    target.check(FolderConnector(make_rca_target(tmp_path)), runs / "demo")
    page = webapp.create_app(runs).test_client().get("/run/demo/cutover?tab=load").get_data(as_text=True)
    assert "Revenue Cloud org checked" in page and "separate org" in page


def test_product_code_match(run, tmp_path):
    from cpq2rca import target

    d, _, _ = run
    work = tmp_path / "w"
    shutil.copytree(d, work)
    tgt = make_rca_target(tmp_path, drop_pbe="SUP-STD")
    prods = json.loads((tgt / "Product2.json").read_text())
    gone = prods.pop(0)["ProductCode"]  # one CPQ product not built in Revenue Cloud
    prods[0]["IsActive"] = False
    prods.append({"Id": "01tRCAextra", "ProductCode": "RCA-ONLY", "Name": "New", "IsActive": True})
    (tgt / "Product2.json").write_text(json.dumps(prods))
    pm = target.check(FolderConnector(tgt), work)["product_match"]
    st = {r["code"]: r["status"] for r in pm["rows"]}
    assert st[gone] == "Missing" and st[prods[0]["ProductCode"]] == "Inactive in target"
    assert st["SUP-STD"] == "No price book entry" and "Ready" in pm["by_status"]
    assert pm["target_only"] == 1 and pm["cpq_products"] == len(st)
    assert any(r["in_use"] for r in pm["rows"])
    assert "Product Match" in load_workbook(work / "Target_Check.xlsx").sheetnames
