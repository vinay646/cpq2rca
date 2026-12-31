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
    before = {f.name: json.loads(f.read_text()) for f in org.glob("*.json")}
    catalog_load.apply(conn, Dataset(work), work)
    r = pricing_load.apply(conn, Dataset(work), work)
    assert r["errors"] == [] and r["created"] == {"PriceAdjustmentTier": 8, "PriceAdjustmentSchedule": 1,
                                                  "PricingProcedure": 1}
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
    assert rb["errors"] == [] and rb["deleted"] == {"PriceAdjustmentTier": 8, "PriceAdjustmentSchedule": 1,
                                                    "PricingProcedure": 1}
    catalog_load.rollback(conn, work)
    after = {f.name: json.loads(f.read_text()) for f in org.glob("*.json") if not f.name.startswith("_actions")}
    changed = {k for k in before if before[k] != after.get(k)}
    # the Standard schedule's IsActive flag, and context additions kept on purpose (Salesforce blocks deleting
    # from an active context)
    kept = {"ContextAttribute.json", "ContextTag.json", "ContextAttributeMapping.json",
            "ContextAttrHydrationDetail.json", "PermissionSet.json", "FieldPermissions.json",
            "PermissionSetAssignment.json", "_fields.json"}
    assert changed - kept == {"PriceAdjustmentSchedule.json"}


def test_needs_catalog_first(work):
    org = practice_org.create(work)
    r = pricing_load.apply(FolderConnector(org), Dataset(work), work)
    assert "PriceAdjustmentTier" not in r["created"]
    assert all("load the catalog first" in e["error"] for e in r["errors"])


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


def add_live_like_rule(work):
    """Like the live org: labels in the field picklists, a formula that sets the line discount."""
    ext = work / "extract"

    def put(obj, recs):
        f = ext / f"{obj}.json"
        f.write_text(json.dumps(json.loads(f.read_text()) + recs))
    put("SBQQ__PriceRule__c", [{"Id": "a26X1", "Name": "Large customer discount", "SBQQ__Active__c": True,
                                "SBQQ__TargetObject__c": "Calculator", "SBQQ__ConditionsMet__c": "All",
                                "SBQQ__EvaluationEvent__c": "On Calculate", "SBQQ__EvaluationOrder__c": 5}])
    put("SBQQ__PriceCondition__c", [{"Id": "a1XX1", "SBQQ__Rule__c": "a26X1", "SBQQ__Index__c": 1,
                                     "SBQQ__Object__c": "Quote Line", "SBQQ__Field__c": "Product Code",
                                     "SBQQ__Operator__c": "equals", "SBQQ__FilterType__c": "Value",
                                     "SBQQ__Value__c": "LIC-CORE"}])
    put("SBQQ__PriceAction__c", [{"Id": "a1VX1", "SBQQ__Rule__c": "a26X1", "SBQQ__TargetObject__c": "Quote Line",
                                  "SBQQ__Field__c": "Discount (%)", "SBQQ__Order__c": 1,
                                  "SBQQ__Formula__c": "IF(\r\n SBQQ__Quote__r.Employee_Count__c >= 500,\r\n 10,\r\n 5\r\n)"}])


def test_procedure_copy_with_price_rules(work):
    add_live_like_rule(work)
    (work / "pricing").mkdir(exist_ok=True)
    (work / "pricing" / "tag_map.json").write_text(json.dumps({"Employee_Count__c": "EmployeeCount"}))
    org = practice_org.create(work)
    conn = FolderConnector(org)
    r = pricing_load.apply_procedure(conn, Dataset(work), work, "practice")
    assert r["errors"] == [] and r["base"] == "RLM_DefaultPricingProcedure"
    assert r["repairs"] == ["dropped parameter ValidStartDate from AdjustNetUnitPriceandSubtotalbyusingpricerevision "
                            "(refused by the org at create)"]  # live finding
    added = {a["rule"]: a for a in r["added"]}
    assert added["Large customer discount"]["formula"] == "IF(EmployeeCount >= 500, 10, 5)"
    skipped = {s["rule"]: s["reason"] for s in r["skipped"]}
    assert "Account_Industry__c" in skipped["Education sector discount"]  # no tag for a custom quote field
    assert "only a line discount or a line price" in skipped["Regional price uplift"]
    body = json.loads((org / f"_es_{r['created']['id']}.json").read_text())
    v = body["versions"][0]
    assert body["description"].startswith("cpq2rca:") and v["enabled"] is False  # left inactive
    tops = sorted((s for s in v["steps"] if not s.get("parentStep")), key=lambda s: s["sequenceNumber"])
    names = [s["name"] for s in tops]
    grp = added["Large customer discount"]["step"]
    assert names.index(grp) == names.index("Applymanualdiscountstolineswithoutderivedpricing") - 1
    flt = next(s for s in v["steps"] if s.get("parentStep") == grp and s["stepType"] == "AdvancedListFilter")
    assert flt["advancedCondition"]["criteria"][0] == {"operator": "Equals", "sequenceNumber": 1,
                                                       "sourceFieldName": "ItemProductCode", "value": "'LIC-CORE'",
                                                       "valueType": "Literal"}
    assert "&#39;" not in json.dumps(v)  # HTML entities from the GET are decoded before the POST
    again = pricing_load.apply_procedure(conn, Dataset(work), work)
    assert "earlier load" in again["errors"][0]["error"]
    rb = pricing_load.rollback(conn, work)
    assert rb["errors"] == [] and rb["deleted"]["PricingProcedure"] == 1
    assert [x["ApiName"] for x in json.loads((org / "ExpressionSet.json").read_text())] == ["RLM_DefaultPricingProcedure"]


def test_rule_without_tag_mapping_is_skipped_with_reason(work):
    add_live_like_rule(work)
    tr = pricing_load.translate(Dataset(work))
    it = next(r for r in tr["rules"] if r["rule"] == "Large customer discount")
    assert it["element"].startswith("Formula Based Pricing")
    steps, why = pricing_load.build_rule_steps(it, 1, pricing_load._tag_map(work))
    assert not steps and "Employee_Count__c" in why and "tag_map.json" in why


def test_formula_evaluation_for_the_price_test():
    f = "IF(ItemSubscriptionTerm >= 24, 0.1, 0.05)"
    assert pricing_load._eval_formula(f, {"ItemSubscriptionTerm": 36}) == 0.1
    assert pricing_load._eval_formula(f, {"ItemSubscriptionTerm": 12}) == 0.05
    assert pricing_load._eval_formula("IF(AND(LineItemQuantity = 1, ListPrice <> 0), 5, 0)",
                                      {"LineItemQuantity": 1, "ListPrice": 10}) == 5
    assert pricing_load._eval_formula("__import__('os')", {}) is None


def test_price_test_switches_the_copy_off_again(work):
    add_live_like_rule(work)
    (work / "pricing").mkdir(exist_ok=True)
    (work / "pricing" / "tag_map.json").write_text(json.dumps({"Employee_Count__c": "EmployeeCount"}))
    org = practice_org.create(work)
    conn = FolderConnector(org)
    assert "copy" in pricing_load.test_procedure(conn, Dataset(work), work)["errors"][0]  # nothing to test yet
    pricing_load.apply_procedure(conn, Dataset(work), work)
    r = pricing_load.test_procedure(conn, Dataset(work), work)
    assert r["errors"]  # the practice org has no pricing engine; the test reports it instead of failing
    vers = json.loads((org / "ExpressionSetVersion.json").read_text())
    assert not any(v["IsActive"] for v in vers if "CPQ2RCA" in (v.get("ApiName") or ""))
    lines = [{"NetUnitPrice": {"value": 90.0, "dataPath": ["CTX_Quote_1", "CTX_QuoteLineItem_2"]}}]
    assert pricing_load._line_values(lines, "NetUnitPrice") == {1: 90.0}  # header is _1: first line is 1


def add_live_like_lookup(work):
    """Like the live org: discount by employee tier and product, from SBQQ__LookupData__c."""
    ext = work / "extract"

    def put(obj, recs):
        f = ext / f"{obj}.json"
        f.write_text(json.dumps((json.loads(f.read_text()) if f.exists() else []) + recs))
    put("SBQQ__PriceRule__c", [{"Id": "a26L1", "Name": "Employee tier discount", "SBQQ__Active__c": True,
                                "SBQQ__TargetObject__c": "Calculator", "SBQQ__ConditionsMet__c": "Any",
                                "SBQQ__EvaluationEvent__c": "On Calculate", "SBQQ__EvaluationOrder__c": 7,
                                "SBQQ__LookupObject__c": "SBQQ__LookupData__c"}])
    put("SBQQ__PriceCondition__c", [
        {"Id": f"a1XL{i}", "SBQQ__Rule__c": "a26L1", "SBQQ__Index__c": i, "SBQQ__Object__c": "Quote Line",
         "SBQQ__Field__c": "Product Code", "SBQQ__Operator__c": "equals", "SBQQ__FilterType__c": "Value",
         "SBQQ__Value__c": code} for i, code in ((1, "LIC-CORE"), (2, "ADD-ANL"))])
    put("SBQQ__LookupQuery__c", [
        {"Id": "a1QL1", "SBQQ__PriceRule2__c": "a26L1", "SBQQ__TestedField__c": "Employee_Count__c",
         "SBQQ__Operator__c": "greater or equals", "SBQQ__LookupField__c": "Min_Employees__c"},
        {"Id": "a1QL2", "SBQQ__PriceRule2__c": "a26L1", "SBQQ__TestedField__c": "SBQQ__Product__c",
         "SBQQ__Operator__c": "equals", "SBQQ__LookupField__c": "SBQQ__Product__c"}])
    put("SBQQ__PriceAction__c", [{"Id": "a1VL1", "SBQQ__Rule__c": "a26L1", "SBQQ__TargetObject__c": "Quote Line",
                                  "SBQQ__Field__c": "Discount (%)", "SBQQ__SourceLookupField__c": "Discount__c"}])
    put("lookup__SBQQ__LookupData__c", [
        {"Id": "L1", "SBQQ__Product__c": "01t5g0000000004AAA", "Min_Employees__c": 0, "Discount__c": 5},
        {"Id": "L2", "SBQQ__Product__c": "01t5g0000000004AAA", "Min_Employees__c": 500, "Discount__c": 10},
        {"Id": "L3", "SBQQ__Product__c": "01t5g0000000004AAA", "Min_Employees__c": 1000, "Discount__c": 15},
        {"Id": "L4", "SBQQ__Product__c": "01t5g0000000005AAA", "Min_Employees__c": 0, "Discount__c": 3},
        {"Id": "L5", "SBQQ__Product__c": "01tNOTLOADED00001", "Min_Employees__c": 0, "Discount__c": 9}])


def test_lookup_rule_becomes_a_decision_table(work):
    add_live_like_lookup(work)
    org = practice_org.create(work)
    conn = FolderConnector(org)
    catalog_load.apply(conn, Dataset(work), work)
    r = pricing_load.apply_procedure(conn, Dataset(work), work)
    assert r["errors"] == []
    t = next(x for x in r["tables"] if x["rule"] == "Employee tier discount")
    assert t["done"] == ["created", "rows loaded", "active", "on the pricing recipe"] and t["rows"] == 4
    assert t["dropped"] == ["isVersioned"]  # refused on API 62.0 (live)
    assert t["skipped_rows"] == 1 and t["banded"]  # the product that is not in Revenue Cloud
    assert t["matched"] == ["Employee_Count__c -> EmployeeCount (same name in the pricing context)"]
    assert t["inputs"] == ["MinEmployees GreaterOrEqual EmployeeCount (SalesTransaction)",
                           "Product Equals Product (SalesTransactionItem)",
                           "MinEmployeesBelow LessThan EmployeeCount (SalesTransaction)"]
    rows = list(csv.DictReader((work / "pricing" / "CPQ2RCA_Lookup_1.csv").open()))
    core = sorted((int(x["MinEmployees"]), int(float(x["MinEmployeesBelow"])), x["Discount"]) for x in rows
                  if x["Product"] != rows[-1]["Product"] or len({y["Product"] for y in rows}) == 1)
    assert (0, 500, "5") in core and (500, 1000, "10") in core and (1000, int(pricing_load.OPEN_TOP), "15") in core
    assert {x["AdjustmentType"] for x in rows} == {"Percentage"} and {x["AdjustmentValue"] for x in rows} == {"0"}
    body = json.loads((org / f"_es_{r['created']['id']}.json").read_text())
    v = body["versions"][0]
    pam = next(s for s in v["steps"] if s.get("actionType") == "PriceAdjustmentMatrix")
    ps = {p["name"]: p for p in pam["customElement"]["parameters"]}
    assert ps["LookUpId"]["value"] == t["id"] and ps["Discount"]["value"] == "ItemDiscountPercentage"
    assert ps["MinEmployees"]["value"] == "EmployeeCount" and ps["Product"]["value"] == "Product"
    assert ps["AdjustmentTypeField"]["value"] in {x["name"] for x in v["variables"]}
    flt = next(s for s in v["steps"] if s.get("parentStep") == pam["parentStep"] and s["stepType"] == "AdvancedListFilter")
    assert flt["advancedCondition"]["conditionLogic"] == "1 OR 2"
    maps = json.loads((org / "PricingRecipeTableMapping.json").read_text())
    assert [m["PricingComponentType"] for m in maps] == ["PriceAdjustmentMatrix"]
    rb = pricing_load.rollback(conn, work)
    assert rb["errors"] == [] and rb["deleted"]["DecisionTable"] == 1
    assert json.loads((org / "PricingRecipeTableMapping.json").read_text()) == []
    assert json.loads((org / "_decision_tables.json").read_text()) == []


def test_lookup_rule_setting_the_list_price_becomes_override_rows(work):
    add_live_like_lookup(work)
    acts = json.loads((work / "extract" / "SBQQ__PriceAction__c.json").read_text())
    for a in acts:
        if a["Id"] == "a1VL1":
            a["SBQQ__Field__c"] = "List Unit Price"
    (work / "extract" / "SBQQ__PriceAction__c.json").write_text(json.dumps(acts))
    org = practice_org.create(work)
    conn = FolderConnector(org)
    catalog_load.apply(conn, Dataset(work), work)
    r = pricing_load.apply_procedure(conn, Dataset(work), work)
    assert r["errors"] == [] and "(override)" in next(a["formula"] for a in r["added"]
                                                       if a["rule"] == "Employee tier discount")
    rows = list(csv.DictReader((work / "pricing" / "CPQ2RCA_Lookup_1.csv").open()))
    assert {x["AdjustmentType"] for x in rows} == {"Override"}
    assert all(x["AdjustmentValue"] == x["Discount"] for x in rows)
    body = json.loads((org / f"_es_{r['created']['id']}.json").read_text())
    pam = next(s for s in body["versions"][0]["steps"] if s.get("actionType") == "PriceAdjustmentMatrix")
    assert "Discount" not in {p["name"] for p in pam["customElement"]["parameters"]}  # no discount written


def test_activate_and_deactivate_the_copy(work):
    org = practice_org.create(work)
    conn = FolderConnector(org)
    assert "apply first" in pricing_load.set_copy_active(conn, work, True)["errors"][0]
    add_live_like_rule(work)
    (work / "pricing").mkdir(exist_ok=True)
    (work / "pricing" / "tag_map.json").write_text(json.dumps({"Employee_Count__c": "EmployeeCount"}))
    catalog_load.apply(conn, Dataset(work), work)
    pricing_load.apply_procedure(conn, Dataset(work), work)
    r = pricing_load.set_copy_active(conn, work, True)
    assert r["errors"] == [] and r["active"] is True
    t = pricing_load.test_procedure(conn, Dataset(work), work)
    assert t["was_active"] is True and t["switched_off_again"] is None  # the test leaves an active copy active
    assert pricing_load.set_copy_active(conn, work, False)["active"] is False
    pricing_load.set_copy_active(conn, work, True)
    rb = pricing_load.rollback(conn, work)  # rollback deactivates, then deletes
    assert rb["errors"] == [] and rb["deleted"]["PricingProcedure"] == 1


def test_revision_check_reports_dropped_parameters(work):
    org = practice_org.create(work)
    conn = FolderConnector(org)
    add_live_like_rule(work)
    catalog_load.apply(conn, Dataset(work), work)
    pricing_load.apply_procedure(conn, Dataset(work), work)
    r = pricing_load.revision_check(conn, work)
    assert r["errors"] == [] and r["steps"]
    s = r["steps"][0]
    assert s["in_copy"] and "ValidStartDate" in s["missing_in_copy"]  # the practice org refuses it as the live one did


def test_revision_probe_leaves_nothing_behind(work):
    org = practice_org.create(work)
    conn = FolderConnector(org)
    before = {p["ApiName"] for p in pricing_load.procedures(conn)}
    r = pricing_load.revision_probe(conn, work)
    assert r["reordered"] and r["accepted"] is False and "ValidStartDate" in r["error"]  # practice org refuses
    assert {p["ApiName"] for p in pricing_load.procedures(conn)} == before


def test_context_check_lists_rule_fields(work):
    org = practice_org.create(work)
    conn = FolderConnector(org)
    add_live_like_rule(work)
    r = pricing_load.context_check(conn, Dataset(work), work)
    by = {x["cpq_field"]: x for x in r["fields"]}
    assert "SBQQ__ProductCode__c" in by and by["SBQQ__ProductCode__c"]["tag"] == "ItemProductCode"
    assert by["SBQQ__ProductCode__c"]["how"] == "built-in"
    assert any(x["custom"] for x in r["fields"])  # e.g. Employee_Count__c from the live-like rule


def _line_level_employee_count(work):
    """As in the live CPQ org: Employee_Count__c is a number on the quote line."""
    f = work / "extract" / "_schema.json"
    s = json.loads(f.read_text()) if f.exists() else {}
    s.setdefault("SBQQ__QuoteLine__c", []).append({"name": "Employee_Count__c", "label": "Employee Count",
                                                   "type": "double", "custom": True, "formula": False})
    f.write_text(json.dumps(s))


def test_line_field_is_not_matched_to_the_header_by_name(work):
    add_live_like_lookup(work)
    _line_level_employee_count(work)
    org = practice_org.create(work)
    conn = FolderConnector(org)
    catalog_load.apply(conn, Dataset(work), work)
    r = pricing_load.apply_procedure(conn, Dataset(work), work)
    assert not any(t.get("rule") == "Employee tier discount" and t.get("id") for t in r["tables"])
    assert any("other level" in s["reason"] for s in r["skipped"])


def test_context_apply_adds_the_field_attribute_tag_and_bindings(work):
    from cpq2rca import context_load
    add_live_like_lookup(work)
    _line_level_employee_count(work)
    org = practice_org.create(work)
    conn = FolderConnector(org)
    catalog_load.apply(conn, Dataset(work), work)
    cx = context_load.apply(conn, Dataset(work), work)
    assert cx["errors"] == [] and cx["tags"]["Employee_Count__c"] == "Employee_Count__c"
    lv = {x["field"]: x["level"] for x in cx["fields"]}
    assert lv["Employee_Count__c"] == "line"
    made = {c["type"] for c in cx["created"]}
    assert made >= {"CustomField", "ContextAttribute", "ContextTag", "ContextBinding", "PermissionSet"}
    assert "Employee_Count__c" in conn.describe_fields("QuoteLineItem") and \
        "Employee_Count__c" in conn.describe_fields("OrderItem")
    hyd = {(h["ObjectName"], h["QueryAttribute"]) for h in conn.query_all(
        "ContextAttrHydrationDetail", ["ObjectName", "QueryAttribute"])}
    assert {("QuoteLineItem", "Employee_Count__c"), ("OrderItem", "Employee_Count__c")} <= hyd
    again = context_load.apply(conn, Dataset(work), work)  # a rehearsal runs it again: nothing new
    assert again["errors"] == [] and again["created"] == [] and len(again["reused"]) >= 6
    # the procedure now reads the line field (exact name, line level), not the header EmployeeCount
    r = pricing_load.apply_procedure(conn, Dataset(work), work)
    t = next(x for x in r["tables"] if x["rule"] == "Employee tier discount")
    assert t["id"] and any(c.endswith("Employee_Count__c (SalesTransactionItem)") for c in t["inputs"])
    rb = pricing_load.rollback(conn, work)
    assert rb["errors"] == [] and rb["context_kept"]  # kept: Salesforce blocks deleting from an active context


def test_rollback_keeps_the_copy_when_revenue_settings_cannot_be_read(work, monkeypatch):
    org = practice_org.create(work)
    conn = FolderConnector(org)
    add_live_like_rule(work)
    catalog_load.apply(conn, Dataset(work), work)
    pricing_load.apply(conn, Dataset(work), work)
    monkeypatch.setattr(pricing_load, "_browser_ok", lambda c: True)
    monkeypatch.setattr(pricing_load, "revenue_settings",
                        lambda c, d, to: {"errors": ["Revenue Settings did not open"], "before": None})
    rb = pricing_load.rollback(conn, work)
    assert rb["deleted"] == {} and "not deleted" in rb["errors"][0]["error"]
    assert any(p["ours"] for p in pricing_load.procedures(conn))  # the copy is still there
    assert conn.query_all("PriceAdjustmentTier", ["Id"])  # and nothing else was touched


def test_decimal_tier_bounds_are_left_for_manual_rebuild(work):
    """CPQ upper bounds are exclusive, Revenue Cloud's inclusive: whole numbers convert (upper - 1), decimal
    quantities would overlap at the shared bound, so such a schedule is not created but listed with the reason."""
    tiers = json.loads((work / "extract" / "SBQQ__DiscountTier__c.json").read_text())
    vol = next(s for s in json.loads((work / "extract" / "SBQQ__DiscountSchedule__c.json").read_text())
               if s["Name"] == "API Calls Volume")
    mine = [t for t in tiers if t["SBQQ__Schedule__c"] == vol["Id"]]
    mine[0]["SBQQ__UpperBound__c"] = 99.5
    mine[1]["SBQQ__LowerBound__c"] = 99.5
    (work / "extract" / "SBQQ__DiscountTier__c.json").write_text(json.dumps(tiers))
    tr = pricing_load.translate(Dataset(work))
    assert "API Calls Volume" not in {x["name"] for x in tr["schedules"]}
    why = next(x["reason"] for x in tr["skipped"] if x["source"] == "Discount schedule API Calls Volume")
    assert "decimal tier bounds (e.g. 99.5)" in why and "by hand" in why
    assert "User Slab Pricing" in {x["name"] for x in tr["schedules"]}  # whole-number schedules unchanged


def test_field_access_retried_while_a_new_field_is_not_visible_yet(tmp_path, monkeypatch):
    """Right after a field is created Salesforce can refuse its FieldPermissions for a moment: retried, then fine."""
    from cpq2rca import context_load

    monkeypatch.setattr(context_load, "PERM_PAUSE", 0)
    calls = []

    class Org:
        def describe_fields(self, obj):
            return {"Id", "Name", "ParentId", "Field", "PermissionSetId", "AssigneeId"}

        def query_all(self, obj, fields, where=""):
            return [{"Id": "0PS1", "Name": context_load.PERMSET}] if obj == "PermissionSet" else []

        def create(self, obj, recs):
            if obj == "FieldPermissions":
                calls.append(len(recs))
                if len(calls) < 3:  # refused twice, as while the metadata cache lags
                    return [{"success": False, "errors": [{"message": "bad value for restricted picklist field"}]}
                            for _ in recs]
            return [{"success": True, "id": "x"} for _ in recs]

    res = {"created": [{"type": "CustomField", "id": "00N1", "name": "Quote.X__c"}], "reused": [], "errors": []}
    monkeypatch.setattr(context_load, "_user_id", lambda conn: None)
    context_load._ensure_access(Org(), ["Quote.X__c", "Order.X__c"], res)
    assert calls == [2, 2, 2] and res["errors"] == []
    calls.clear()
    res = {"created": [], "reused": [], "errors": []}  # no new field: a refusal is a real error, not retried
    context_load._ensure_access(Org(), ["Quote.X__c"], res)
    assert calls == [1] and len(res["errors"]) == 1


def test_procedure_plan_probe_is_read_only(work, tmp_path):
    """Are procedure plans (records, an API) available instead of the Revenue Settings page (no API)?"""
    org = practice_org.create(work)
    conn = FolderConnector(org)
    before = {f.name: f.read_text() for f in org.glob("*.json")}
    r = pricing_load.procedure_plans(conn, work)
    assert not r["objects"]["ProcedurePlanDefinition"]["available"] and "not available" in r["verdict"]
    assert {f.name: f.read_text() for f in org.glob("*.json")} == before  # nothing written to the org
    (org / "ProcedurePlanDefinition.json").write_text(json.dumps([{"Id": "1pd1", "DeveloperName": "Quote_Plan",
                                                                    "PrimaryObject": "Quote"}]))
    (org / "ProcedurePlanOption.json").write_text(json.dumps([{"Id": "1po1", "ProcedurePlanSectionId": "1ps1",
                                                                "ExpressionSetApiName": "Some_Pricing"}]))
    r = pricing_load.procedure_plans(conn, work)
    d = r["objects"]["ProcedurePlanDefinition"]
    assert d["available"] and d["records"] == 1 and {"DeveloperName", "PrimaryObject"} <= set(d["fields"])
    assert "1 procedure plan(s) set up" in r["verdict"] and not r["uses_our_copy"]
    assert json.loads((work / "pricing" / "procedure_plans.json").read_text())["verdict"] == r["verdict"]


def _plan_org(tmp_path, plan_decides: bool):
    """A folder org whose quotes are priced by the procedure its plan names (or always by the org's own)."""
    org = tmp_path / "planorg"
    org.mkdir()
    files = {
        "ExpressionSet": [{"Id": "9QMbase", "ApiName": "Org_Pricing", "Name": "Org Pricing",
                           "InterfaceSourceType": "PricingProcedure", "Description": ""},
                          {"Id": "9QMcopy", "ApiName": "Org_Pricing_CPQ", "Name": "Org Pricing CPQ",
                           "InterfaceSourceType": "PricingProcedure", "Description": "cpq2rca: copy"}],
        "ExpressionSetVersion": [{"Id": "9QLbase", "ExpressionSetId": "9QMbase", "IsActive": True},
                                 {"Id": "9QLcopy", "ExpressionSetId": "9QMcopy", "IsActive": False}],
        "ExpressionSetDefinition": [{"Id": "9QAbase", "DeveloperName": "Org_Pricing"},
                                    {"Id": "9QAcopy", "DeveloperName": "Org_Pricing_CPQ"}],
        "ProcedurePlanOption": [{"Id": "1po1", "ExpressionSetApiName": "Org_Pricing",
                                 "ExpressionSetDefinitionId": "9QAbase", "ExpressionSetLabel": "Org Pricing",
                                 "ProcedurePlanSectionId": "1ps1"}],
        "Pricebook2": [{"Id": "01sSTD", "IsStandard": True}], "Quote": [], "QuoteLineItem": [],
    }
    for k, v in files.items():
        (org / f"{k}.json").write_text(json.dumps(v))
    (org / "_org.json").write_text(json.dumps({"org_id": "00DPLAN"}))

    class PlanOrg(FolderConnector):
        def rest(self, method, path, body=None):
            if path == pricing_load.PLACE_PATH:
                head, line = (r["record"] for r in body["graph"]["records"])
                opt = self._load("ProcedurePlanOption")[0]["ExpressionSetApiName"]
                q = self.create("Quote", [{"Name": head["Name"]}])[0]["id"]
                net = 90.0 if plan_decides and opt == "Org_Pricing_CPQ" else 100.0
                self.create("QuoteLineItem", [{"QuoteId": q, "NetUnitPrice": net}])
                return {"success": True, "requestIdentifier": "x"}
            return super().rest(method, path, body)
    return org, PlanOrg(org)


@pytest.mark.parametrize("plan_decides", [True, False])
def test_plan_route_test_tells_who_decides_and_restores(work, tmp_path, monkeypatch, plan_decides):
    org, conn = _plan_org(tmp_path, plan_decides)
    monkeypatch.setattr(pricing_load, "PLACE_POLL", 0)
    line = {"base_net": 100.0, "copy_net": 90.0, "header": {"Pricebook": "01sSTD"},
            "input": {"Product": "01tP", "PricebookEntry": "01uE", "ProductSellingModel": "0jP1", "Quantity": 1,
                      "StartDate": "2027-01-01T00:00:00.000Z", "EndDate": "2028-01-01T00:00:00.000Z",
                      "SellingModelType": "TermDefined"}}
    monkeypatch.setattr(pricing_load, "test_procedure", lambda c, d, r: {"lines": [line], "errors": []})
    plan_before = json.loads((org / "ProcedurePlanOption.json").read_text())
    r = pricing_load.plan_route_test(conn, Dataset(work), work)
    assert r["errors"] == [], r
    assert r["plan_decides"] is plan_decides
    assert (r["quote_a_priced_by"], r["quote_b_priced_by"]) == (
        ("org procedure", "copy") if plan_decides else ("org procedure", "org procedure"))
    # everything put back: the plan option, the copy switched off again, no test quotes left
    assert json.loads((org / "ProcedurePlanOption.json").read_text()) == plan_before and r["restored"] is True
    assert not next(v for v in json.loads((org / "ExpressionSetVersion.json").read_text())
                    if v["Id"] == "9QLcopy")["IsActive"]
    assert json.loads((org / "Quote.json").read_text()) == [] and r["quotes_deleted"] == 2
    assert json.loads((work / "pricing" / "plan_route_test.json").read_text())["verdict"] == r["verdict"]


def test_place_quote_leaves_out_fields_the_user_cannot_access(tmp_path, monkeypatch):
    """Live: 'You do not have the access on field QuoteLineItem : ProductSellingModelId'. The selling model comes
    from the price book entry, so the field is left out and reported; essential fields are never dropped."""
    org, conn = _plan_org(tmp_path, False)
    monkeypatch.setattr(pricing_load, "PLACE_POLL", 0)
    sent = []
    inner = conn.rest

    def rest(method, path, body=None):
        if path == pricing_load.PLACE_PATH:
            line = body["graph"]["records"][1]["record"]
            sent.append(sorted(line))
            if "ProductSellingModelId" in line:
                raise RuntimeError('Salesforce API error 400: {"errorResponse":[{"errorCode":"INVALID_API_INPUT",'
                                   '"message":"You do not have the access on field QuoteLineItem : '
                                   'ProductSellingModelId. Ask your Salesforce admin for help."}]}')
        return inner(method, path, body)
    conn.rest = rest
    missing = []
    ln = {"Product": "01tP", "PricebookEntry": "01uE", "ProductSellingModel": "0jP1", "Quantity": 1,
          "StartDate": "2027-01-01", "EndDate": "2028-01-01", "SellingModelType": "TermDefined"}
    q = pricing_load._place_quote(conn, "T1", "01sSTD", ln, missing)
    assert q and missing == ["QuoteLineItem.ProductSellingModelId"] and len(sent) == 2
    assert "ProductSellingModelId" not in sent[1] and "PricebookEntryId" in sent[1]
