"""A practice Revenue Cloud org: a folder inside the run that behaves like an empty Revenue Cloud
catalog (standard price book, the common selling models, the bundle relationship type).

Lets anyone click through check -> plan -> apply -> rollback in the web app without touching a real
org. Everything is written to <run>/practice_org/*.json.
"""

from __future__ import annotations

import json
from pathlib import Path

MODELS = [("One-Time", "OneTime", None, None), ("Term Monthly", "TermDefined", 1, "Months"),
          ("Term Annual", "TermDefined", 1, "Annual"), ("Evergreen Monthly", "Evergreen", 1, "Months"),
          ("Evergreen Annual", "Evergreen", 1, "Annual")]


def create(run_dir: Path) -> Path:
    d = Path(run_dir) / "practice_org"
    d.mkdir(exist_ok=True)
    data = {
        "Pricebook2": [{"Id": "01sPRACTICE0001", "Name": "Standard Price Book", "IsStandard": True, "IsActive": True}],
        "ProductSellingModel": [{"Id": f"0jPPRACTICE000{i}", "Name": n, "SellingModelType": t, "PricingTerm": term,
                                 "PricingTermUnit": unit, "Status": "Active"} for i, (n, t, term, unit) in enumerate(MODELS)],
        "ProductRelationshipType": [{"Id": "0yoPRACTICE0001", "Name": "Bundle to Bundle Component",
                                     "MainProductRoleCat": "Bundle", "AssociatedProductRoleCat": "BundleComponent"}],
        # one placeholder row per object so the folder connector knows the fields (removed below)
        "Product2": [{"Id": "x", "Name": "", "ProductCode": "", "ExternalId": "", "Family": "", "Description": "",
                      "IsActive": True, "Type": "", "ConfigureDuringSale": "", "IsAssetizable": False, "BasedOnId": ""}],
        "ProductCatalog": [{"Id": "x", "Name": "", "Code": "", "Description": ""}],
        "ProductCategory": [{"Id": "x", "Name": "", "Code": "", "CatalogId": "", "SortOrder": 0, "IsNavigational": True}],
        "ProductCategoryProduct": [{"Id": "x", "ProductCategoryId": "", "ProductId": "", "IsPrimaryCategory": True}],
        "PriceAdjustmentTier": [{"Id": "x", "PriceAdjustmentScheduleId": "", "Product2Id": "",
                                 "ProductSellingModelId": "", "LowerBound": 0, "UpperBound": 0, "TierType": "",
                                 "TierValue": 0, "EffectiveFrom": ""}],
        "AttributePicklist": [{"Id": "x", "Name": "", "Code": "", "DataType": "", "Status": ""}],
        "AttributePicklistValue": [{"Id": "x", "PicklistId": "", "Name": "", "Value": "", "DisplayValue": "", "Code": "",
                                    "Sequence": 0, "Status": ""}],
        "AttributeDefinition": [{"Id": "x", "Name": "", "DeveloperName": "", "Label": "", "DataType": "", "IsActive": True,
                                 "Code": "", "PicklistId": ""}],
        "ProductClassification": [{"Id": "x", "Name": "", "Code": "", "Status": ""}],
        "ProductClassificationAttr": [{"Id": "x", "Name": "", "ProductClassificationId": "", "AttributeDefinitionId": "",
                                       "Status": "", "IsRequired": False, "Sequence": 0}],
        "ProductSellingModelOption": [{"Id": "x", "Product2Id": "", "ProductSellingModelId": "", "IsDefault": True}],
        "PricebookEntry": [{"Id": "x", "Product2Id": "", "Pricebook2Id": "", "ProductSellingModelId": "",
                            "UnitPrice": 0, "IsActive": True, "CurrencyIsoCode": ""}],
        "ProductComponentGroup": [{"Id": "x", "Name": "", "ParentProductId": "", "Code": "", "Sequence": 0,
                                   "MinBundleComponents": 0, "MaxBundleComponents": 0}],
        "ProductRelatedComponent": [{"Id": "x", "ParentProductId": "", "ChildProductId": "",
                                     "ProductRelationshipTypeId": "", "ProductComponentGroupId": "", "Quantity": 0,
                                     "MinQuantity": 0, "MaxQuantity": 0, "IsComponentRequired": False,
                                     "IsDefaultComponent": False, "IsQuantityEditable": True,
                                     "DoesBundlePriceIncludeChild": False, "Sequence": 0}],
        "PriceAdjustmentSchedule": [{"Id": "0pPPRACTICE0001", "Name": "Standard Price Adjustment Tier",
                                     "ScheduleType": "Volume", "AdjustmentMethod": "Range", "IsActive": True,
                                     "Description": ""}],
        "ContextDefinition": [{"Id": "11OPRACTICE0001", "DeveloperName": "SalesTransactionContext", "IsActive": True}],
        "ExpressionSet": [{"Id": "x", "ApiName": "", "Name": "", "UsageType": "", "InterfaceSourceType": "",
                           "ResourceInitializationType": "", "Description": ""}],
        "ExpressionSetDefinition": [{"Id": "x", "DeveloperName": ""}],
        "ExpressionSetVersion": [{"Id": "x", "ApiName": "", "ExpressionSetId": "", "IsActive": False}],
        "ExpressionSetDefinitionVersion": [{"Id": "x", "DeveloperName": "", "ConstraintModel": ""}],
        "ExpressionSetDefinitionContextDefinition": [{"Id": "x", "ExpressionSetDefinitionId": "",
                                                      "ContextDefinitionId": ""}],
        "ExpressionSetConstraintObj": [{"Id": "x", "ExpressionSetId": "", "ReferenceObjectId": "",
                                        "ConstraintModelTag": "", "ConstraintModelTagType": ""}],
        "Account": [], "Order": [], "OrderItem": [], "Asset": [], "Quote": [], "QuoteLineItem": [],
        "PricingRecipeTableMapping": [{"Id": "x", "PricingRecipeId": "", "LookupTableId": "",
                                       "PricingComponentType": ""}],
        "ContentVersion": [{"Id": "x", "Title": "", "PathOnClient": "", "VersionData": "", "ContentDocumentId": ""}],
    }
    fields = {}
    for obj, recs in data.items():
        if recs and recs[0].get("Id") == "x":
            fields[obj] = list(recs[0])
            data[obj] = []
    for obj, recs in data.items():
        (d / f"{obj}.json").write_text(json.dumps(recs, indent=1))
    (d / "_fields.json").write_text(json.dumps(fields))
    _seed_pricing_procedure(d)
    _seed_context(d)
    (d / "PricingRecipe.json").write_text(json.dumps([{"Id": "12GPRACTICE0001", "DeveloperName": "NGPDefaultRecipe",
                                                        "IsActive": True}]))
    (d / "_org.json").write_text(json.dumps({"org_id": "00DPRACTICE", "org_name": "Practice Revenue Cloud org",
                                             "edition": "Practice (offline)", "is_sandbox": True}))
    return d


def _seed_context(d: Path) -> None:
    """The sales transaction context the pricing procedure uses: two nodes, the quote and order mappings, the
    header EmployeeCount attribute with no field behind it (as in the live org)."""
    v = "11XPRACTICE0001"
    seed = {
        "ContextDefinitionVersion": [{"Id": v, "ContextDefinitionId": "11OPRACTICE0001", "IsActive": True}],
        "ContextNode": [{"Id": "11oPRACTICE0001", "Title": "SalesTransaction", "ContextDefinitionVersionId": v},
                        {"Id": "11oPRACTICE0002", "Title": "SalesTransactionItem", "ContextDefinitionVersionId": v}],
        "ContextMapping": [{"Id": "11jPRACTICE0001", "Title": "QuoteEntitiesMapping", "ContextDefinitionVersionId": v,
                            "IsDefault": True},
                           {"Id": "11jPRACTICE0002", "Title": "OrderEntitiesMapping", "ContextDefinitionVersionId": v,
                            "IsDefault": False}],
        "ContextNodeMapping": [
            {"Id": f"11bPRACTICE000{i}", "ContextMappingId": m, "ContextNodeId": n, "Object": o}
            for i, (m, n, o) in enumerate([("11jPRACTICE0001", "11oPRACTICE0001", "Quote"),
                                           ("11jPRACTICE0001", "11oPRACTICE0002", "QuoteLineItem"),
                                           ("11jPRACTICE0002", "11oPRACTICE0001", "Order"),
                                           ("11jPRACTICE0002", "11oPRACTICE0002", "OrderItem")], 1)],
        "ContextAttribute": [{"Id": "11nPRACTICE0001", "Title": "EmployeeCount", "ContextNodeId": "11oPRACTICE0001",
                              "DataType": "NUMBER"},
                             {"Id": "11nPRACTICE0002", "Title": "Product", "ContextNodeId": "11oPRACTICE0002",
                              "DataType": "LOOKUP"}],
        "ContextTag": [{"Id": "11kPRACTICE0001", "Title": "EmployeeCount", "ContextAttributeId": "11nPRACTICE0001"},
                       {"Id": "11kPRACTICE0002", "Title": "Product", "ContextAttributeId": "11nPRACTICE0002"}],
        "ContextAttributeMapping": [{"Id": "11RPRACTICE0001", "ContextNodeMappingId": "11bPRACTICE0001",
                                     "ContextAttributeId": "11nPRACTICE0001",
                                     "ContextInputAttributeName": "EmployeeCount"}],
        "ContextAttrHydrationDetail": [],
        "PermissionSet": [], "FieldPermissions": [], "PermissionSetAssignment": [],
    }
    for obj, recs in seed.items():
        (d / f"{obj}.json").write_text(json.dumps(recs, indent=1))
    fields = json.loads((d / "_fields.json").read_text())
    fields.update({"ContextAttrHydrationDetail": ["Id", "ContextAttributeMappingId", "QueryAttribute", "ObjectName",
                                                  "ParentHydrationDetailId"],
                   "PermissionSet": ["Id", "Name", "Label"], "FieldPermissions": ["Id", "ParentId", "Field"],
                   "PermissionSetAssignment": ["Id", "PermissionSetId", "AssigneeId"]})
    (d / "_fields.json").write_text(json.dumps(fields))


def _seed_pricing_procedure(d: Path) -> None:
    """A small stand-in for the org's default pricing procedure (same shape as Salesforce's, fewer steps)."""
    sid = "9QLPRACTICE0001"

    def step(name, seq, typ, parent=None, action=None, params=None, crit=None):
        s = {"name": name, "sequenceNumber": seq, "stepType": typ, "failedMessageTokenMappings": [],
             "passedMessageTokenMappings": [], "noResultMessageTokenMappings": [], "resultIncluded": False}
        if parent:
            s["parentStep"] = parent
        if action:
            s["actionType"] = action
            s["customElement"] = {"parameters": params or []}
        if crit:
            s["advancedCondition"] = {"conditionLogic": "1", "criteria": crit}
        return s
    steps = [
        step("Mapcontexttagstocommonpricingvariables", 1, "BusinessKnowledgeModel", action="PricingSettings"),
        step("Getbasepricesfrompricebook", 2, "BusinessKnowledgeModel", action="ListPrice"),
        step("Applymanualdiscountstolineswithoutderivedpricing", 3, "ListGroup"),
        step("Filterlineswithoutderivedpricingandwithdiscount", 1, "AdvancedListFilter",
             parent="Applymanualdiscountstolineswithoutderivedpricing",
             crit=[{"operator": "NotEquals", "sequenceNumber": 1, "sourceFieldName": "ItemPricingSource",
                    "value": "&#39;LastTransaction&#39;", "valueType": "Literal"}]),
        step("Calculatenetunitanditemnettotalpricesaftermanualdiscount", 2, "BusinessKnowledgeModel",
             parent="Applymanualdiscountstolineswithoutderivedpricing", action="ManualDiscount",
             params=[{"input": True, "name": "AdjustmentValue", "output": False, "type": "Parameter",
                      "value": "ItemDiscountPercentage"}]),
        step("Applypricerevision", 4, "ListGroup"),
        step("AdjustNetUnitPriceandSubtotalbyusingpricerevision", 1, "BusinessKnowledgeModel",
             parent="Applypricerevision", action="PriceRevision",
             params=[{"input": True, "name": "ValidStartDate", "output": False, "type": "Parameter",
                      "value": "ItemConsumerPriceIndexDate__std"},
                     {"input": False, "name": "LookUpId", "output": False, "type": "Literal",
                      "value": "0lDPRACTICE0001"}]),
        step("Calculatetotalamountbyaddingitemnettotalpricesofallthelines", 5, "BusinessKnowledgeModel",
             action="GroupingAndAggregatePricing"),
    ]
    body = {"id": sid, "apiName": "RLM_DefaultPricingProcedure", "name": "RLM Revenue Management Default Pricing "
            "Procedure", "interfaceSourceType": "PricingProcedure", "usageType": "DefaultPricing",
            "contextDefinitions": [{"id": "11OPRACTICE0001", "name": "RLM_SalesTransactionContext"}],
            "versions": [{"id": "9QMPRACTICE0001", "apiName": "RLM_DefaultPricingProcedure_V1", "enabled": True,
                          "rank": 1, "versionNumber": 1, "steps": steps, "variables": []}]}
    (d / f"_es_{sid}.json").write_text(json.dumps(body))
    for obj, rec in (("ExpressionSet", {"Id": sid, "ApiName": "RLM_DefaultPricingProcedure",
                                        "Name": body["name"], "InterfaceSourceType": "PricingProcedure",
                                        "UsageType": "DefaultPricing", "Description": ""}),
                     ("ExpressionSetVersion", {"Id": "9QMPRACTICE0001", "ApiName": "RLM_DefaultPricingProcedure_V1",
                                               "ExpressionSetId": sid, "IsActive": True})):
        f = d / f"{obj}.json"
        recs = json.loads(f.read_text()) if f.exists() else []
        f.write_text(json.dumps(recs + [rec]))
