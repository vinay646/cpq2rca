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
    }
    fields = {}
    for obj, recs in data.items():
        if recs and recs[0].get("Id") == "x":
            fields[obj] = list(recs[0])
            data[obj] = []
    for obj, recs in data.items():
        (d / f"{obj}.json").write_text(json.dumps(recs, indent=1))
    (d / "_fields.json").write_text(json.dumps(fields))
    (d / "_org.json").write_text(json.dumps({"org_id": "00DPRACTICE", "org_name": "Practice Revenue Cloud org",
                                             "edition": "Practice (offline)", "is_sandbox": True}))
    return d
