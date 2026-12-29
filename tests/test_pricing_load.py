"""CPQ pricing -> Revenue Cloud: discount schedules as price adjustment tiers (create / rollback), price rule design."""

import csv
import json

import pytest
from openpyxl import load_workbook

from cpq2rca import catalog_load, practice_org, pricing_load
from cpq2rca.cli import SAMPLE, main
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.model import Dataset


@pytest.fixture()
def work(tmp_path):
    d = tmp_path / "run"
    extract(FolderConnector(SAMPLE), d)
    return d


def test_schedules_become_inclusive_tiers(work):
    tr = pricing_load.translate(Dataset(work))
    s = {x["name"]: x for x in tr["schedules"]}
    vol = s["API Calls Volume"]
    assert vol["method"] == "Range"
    assert [(t["LowerBound"], t["UpperBound"], t["TierValue"]) for t in vol["tiers"]] == [
        (1, 99, 0), (100, 499, 10), (500, 999, 15), (1000, None, 25)]  # CPQ upper bounds are exclusive
    assert s["User Slab Pricing"]["method"] == "Slab"
    assert tr["skipped"] == [{"source": "Discount schedule Legacy Hardware Schedule", "reason": "not used by any product"}]


def test_price_rule_design(work):
    rules = {r["rule"]: r for r in pricing_load.translate(Dataset(work))["rules"]}
    assert rules["Education sector discount"]["element"] == "Price Adjustment Matrix"
    assert rules["Education sector discount"]["status"] == "Guided"
    assert rules["Education sector discount (old)"]["status"] == "Not migrated"
    assert rules["Implementation fee scales with users"]["element"] == "Formula Based Pricing"
    assert rules["Default storage from configured users"]["status"] == "Manual"
    up = rules["Regional price uplift"]
    assert up["table"]["columns"] == ["Region__c", "Product_Family__c", "Uplift_Percent__c"] and len(up["table"]["rows"]) == 4
    # CPQ evaluation order: Before Calculate first
    assert list(rules)[0] == "Education sector discount"


def test_plan_files(work):
    pricing_load.write_plan(Dataset(work), work)
    wb = load_workbook(work / "pricing" / "Pricing_Plan.xlsx")
    assert {"Summary", "Discount Schedules", "Price Rules", "Block Prices"} <= set(wb.sheetnames)
    rows = list(csv.reader((work / "pricing" / "decision_tables" / "Regional_Uplift__c.csv").open()))
    assert rows[0] == ["Region__c", "Product_Family__c", "Uplift_Percent__c"] and len(rows) == 5


def test_create_and_rollback(work):
    org = practice_org.create(work)
    conn = FolderConnector(org)
    before = {f.name: f.read_text() for f in org.glob("*.json")}
    catalog_load.apply(conn, Dataset(work), work)
    r = pricing_load.apply(conn, Dataset(work), work)
    assert r["errors"] == [] and r["created"] == {"PriceAdjustmentTier": 8, "PriceAdjustmentSchedule": 1}
    assert r["refreshed"] == list(pricing_load.TABLES.values())
    tiers = json.loads((org / "PriceAdjustmentTier.json").read_text())
    scheds = {s["Id"]: s for s in json.loads((org / "PriceAdjustmentSchedule.json").read_text())}
    std = scheds["0pPPRACTICE0001"]
    assert std["IsActive"] is False  # tier writes need the schedule inactive (inactive schedules still price)
    assert {scheds[t["PriceAdjustmentScheduleId"]]["AdjustmentMethod"] for t in tiers} == {"Range", "Slab"}
    assert all(t["ProductSellingModelId"] and t["EffectiveFrom"] for t in tiers)
    again = pricing_load.apply(conn, Dataset(work), work)
    assert "PriceAdjustmentTier" not in again["created"] and "already loaded" in again["errors"][0]["error"]
    rb = pricing_load.rollback(conn, work)
    assert rb["errors"] == [] and rb["deleted"] == {"PriceAdjustmentTier": 8, "PriceAdjustmentSchedule": 1}
    catalog_load.rollback(conn, work)
    after = {f.name: f.read_text() for f in org.glob("*.json") if not f.name.startswith("_actions")}
    changed = {k for k in before if before[k] != after.get(k)}
    assert changed == {"PriceAdjustmentSchedule.json"}  # only the Standard schedule's IsActive flag


def test_needs_catalog_first(work):
    org = practice_org.create(work)
    r = pricing_load.apply(FolderConnector(org), Dataset(work), work)
    assert not r["created"] and all("load the catalog first" in e["error"] for e in r["errors"])


def test_catalog_rollback_removes_tiers(work):
    org = practice_org.create(work)
    conn = FolderConnector(org)
    catalog_load.apply(conn, Dataset(work), work)
    pricing_load.apply(conn, Dataset(work), work)
    rb = catalog_load.rollback(conn, work)
    assert rb["errors"] == [] and rb["deleted"]["PriceAdjustmentTier"] == 8
    assert json.loads((org / "PriceAdjustmentTier.json").read_text()) == []


def test_cli(work, capsys):
    main(["pricing", "plan", "--out", str(work)])
    assert "2 discount schedule(s), 8 tier record(s)" in capsys.readouterr().out
