"""Revenue Cloud Advanced (RCA) target fields: which are required, how important
each one is, and where the value comes from in CPQ.

Field metadata (type, required / create-only flags, picklist values) comes from
cpq2rca/knowledge/rca_schema.json, built by tools/build_rca_schema.py from the
describe snapshot in Salesforce Labs' Revenue Cloud Foundations repository
(Apache-2.0, https://github.com/SalesforceLabs/revenue-cloud-foundations).

The CPQ-to-RCA field map and the "recommended" list below are this tool's own
migration guidance. Recommended fields are optional in the schema but needed
for the migrated data to behave like it did in CPQ; the reasons follow the
modelling rules in that repository's product-catalog-modeling and
pricing-setup skills.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

from .catalog import REQUIRED_PARENTS

SCHEMA_FILE = Path(__file__).resolve().parent / "knowledge" / "rca_schema.json"

IMPORTANCE = {"R": "Required", "D": "Defaulted", "C": "Set once (create-only)", "O": "Optional",
              "RO": "Read-only"}
# Sort order for reports: most important first.
RANK = {"Required": 0, "Recommended": 1, "Recommended (set once)": 1, "Set once (create-only)": 2,
        "Defaulted": 3, "Optional": 4, "Read-only": 5}


@lru_cache(maxsize=1)
def schema() -> dict:
    return json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))


def source_info() -> dict:
    return dict(schema()["source"])


def rca_fields(obj: str) -> dict:
    return schema()["objects"].get(obj, {}).get("fields", {})


def has_object(obj: str) -> bool:
    return obj in schema()["objects"]


# ---------------------------------------------------------------- curated map
# CPQ object -> RCA objects its records become (in load order).
TARGETS: dict[str, list[str]] = {
    "Pricebook2": ["Pricebook2"],
    "Product2": ["Product2", "ProductSellingModelOption"],
    "PricebookEntry": ["PricebookEntry"],
    "SBQQ__ProductFeature__c": ["ProductComponentGroup"],
    "SBQQ__ProductOption__c": ["ProductRelatedComponent"],
    "SBQQ__ConfigurationAttribute__c": ["AttributeDefinition", "ProductClassificationAttr"],
    "SBQQ__DiscountSchedule__c": ["PriceAdjustmentSchedule"],
    "SBQQ__DiscountTier__c": ["PriceAdjustmentTier"],
    "SBQQ__ContractedPrice__c": ["ContractItemPrice"],
    "SBQQ__Cost__c": ["CostBookEntry"],
    "Contract": ["Contract", "Order"],
    "SBQQ__Quote__c": ["Quote"],
    "SBQQ__QuoteLine__c": ["QuoteLineItem"],
    "SBQQ__Subscription__c": ["Asset", "AssetStatePeriod"],
}

# Optional in the schema, but needed for migrated data to work as it did in CPQ.
RECOMMENDED: dict[tuple[str, str], str] = {
    ("Product2", "ProductCode"): "Used as the key to match products across loads, price books and documents.",
    ("Product2", "Type"): "Set Bundle on configurable products. Simple can become Bundle later, never the reverse.",
    ("Product2", "ConfigureDuringSale"): "Controls whether the configurator opens, like CPQ's configuration type.",
    ("Product2", "IsAssetizable"): "Must be true for anything that will be amended, renewed or cancelled.",
    ("ProductSellingModelOption", "IsDefault"): "At most one default selling model per product.",
    ("PricebookEntry", "ProductSellingModelId"): "RCA prices per selling model. It cannot be changed after insert: "
                                                 "deactivate and re-create the entry instead.",
    ("ProductComponentGroup", "MinBundleComponents"): "Carries CPQ's feature minimum option count.",
    ("ProductComponentGroup", "MaxBundleComponents"): "Carries CPQ's feature maximum option count.",
    ("ProductComponentGroup", "Sequence"): "Keeps the CPQ feature order.",
    ("ProductRelatedComponent", "ChildProductId"): "The option product. Cannot be changed after insert.",
    ("ProductRelatedComponent", "ProductComponentGroupId"): "Configurable bundle components belong in a group, "
                                                            "not directly under the bundle.",
    ("ProductRelatedComponent", "Quantity"): "Default quantity of the option.",
    ("ProductRelatedComponent", "IsComponentRequired"): "CPQ 'Required' option.",
    ("ProductRelatedComponent", "IsDefaultComponent"): "CPQ 'Selected' (pre-selected) option.",
    ("ProductRelatedComponent", "DoesBundlePriceIncludeChild"): "CPQ 'Bundled' options are included in the bundle price.",
    ("PriceAdjustmentTier", "UpperBound"): "Leave blank only on the last tier.",
    ("QuoteLineItem", "StartDate"): "Needed for term-based (subscription) lines.",
    ("QuoteLineItem", "EndDate"): "Needed for term-based (subscription) lines.",
    ("QuoteLineItem", "SubscriptionTerm"): "Needed for term-based (subscription) lines.",
    ("Asset", "Product2Id"): "Assets without a product cannot be amended or renewed.",
    ("Asset", "AccountId"): "Amend and renew work per account.",
    ("Asset", "HasLifecycleManagement"): "Must be true for RCA to manage the asset's lifecycle.",
    ("Order", "ContractId"): "The only link from the contract to its subscriptions: Revenue Cloud assets have no "
                             "contract field, they come from the order. Set it so contracts, orders and assets stay "
                             "connected for renewals, amendments and reporting.",
    ("Quote", "ContractId"): "Open amendment and renewal quotes point at the contract they change.",
}

# (CPQ object, RCA object) -> {RCA field: (source, how to fill)}. The source is a
# CPQ field, several fields separated by "|" (first non-blank wins), "@" for a link
# to the record created from the same CPQ record, or None when it must be derived.
FIELD_MAP: dict[tuple[str, str], dict[str, tuple[str | None, str]]] = {
    ("Pricebook2", "Pricebook2"): {
        "Name": ("Name", ""), "IsActive": ("IsActive", ""), "Description": ("Description", ""),
    },
    ("Product2", "Product2"): {
        "Name": ("Name", ""), "ProductCode": ("ProductCode", ""), "Family": ("Family", ""),
        "IsActive": ("IsActive", ""), "Description": ("Description", ""),
        "Type": ("SBQQ__ConfigurationType__c", "Bundle when the product has options; otherwise blank."),
        "ConfigureDuringSale": ("SBQQ__ConfigurationType__c", "Allowed / Required -> configure during sale."),
        "IsAssetizable": ("SBQQ__AssetConversion__c", "Also true for subscriptions (they become assets)."),
    },
    ("Product2", "ProductSellingModelOption"): {
        "Product2Id": ("Id", "The migrated product."),
        "ProductSellingModelId": (None, "One-Time, Term-Defined (Renewable) or Evergreen, from CPQ's "
                                        "subscription type and charge type. See the selling models list."),
        "IsDefault": (None, "True on the product's main selling model."),
    },
    ("PricebookEntry", "PricebookEntry"): {
        "Pricebook2Id": ("Pricebook2Id", ""), "Product2Id": ("Product2Id", ""), "UnitPrice": ("UnitPrice", ""),
        "IsActive": ("IsActive", ""), "CurrencyIsoCode": ("CurrencyIsoCode", "Multi-currency orgs only."),
        "ProductSellingModelId": (None, "The product's selling model (one entry per selling model)."),
    },
    ("SBQQ__ProductFeature__c", "ProductComponentGroup"): {
        "Name": ("Name", ""), "ParentProductId": ("SBQQ__ConfiguredSKU__c", ""),
        "MinBundleComponents": ("SBQQ__MinOptionCount__c", ""),
        "MaxBundleComponents": ("SBQQ__MaxOptionCount__c", ""),
        "Sequence": ("SBQQ__Number__c", ""),
    },
    ("SBQQ__ProductOption__c", "ProductRelatedComponent"): {
        "ParentProductId": ("SBQQ__ConfiguredSKU__c", ""),
        "ChildProductId": ("SBQQ__OptionalSKU__c", ""),
        "ProductRelationshipTypeId": (None, "Create one Bundle / BundleComponent relationship type and use it "
                                            "for every option."),
        "ProductComponentGroupId": ("SBQQ__Feature__c", "Options without a feature need a group created."),
        "Quantity": ("SBQQ__Quantity__c", ""), "MinQuantity": ("SBQQ__MinQuantity__c", ""),
        "MaxQuantity": ("SBQQ__MaxQuantity__c", ""), "IsComponentRequired": ("SBQQ__Required__c", ""),
        "IsDefaultComponent": ("SBQQ__Selected__c", ""),
        "IsQuantityEditable": ("SBQQ__QuantityEditable__c", ""),
        "DoesBundlePriceIncludeChild": ("SBQQ__Bundled__c", ""),
        "Sequence": ("SBQQ__Number__c", ""),
    },
    ("SBQQ__ConfigurationAttribute__c", "AttributeDefinition"): {
        "Name": ("Name", ""), "Label": ("Name", ""),
        "DeveloperName": ("SBQQ__TargetField__c", "API-safe name, unique in the org."),
        "DataType": (None, "From the type of the CPQ target field (Picklist, Text, Number, Checkbox...)."),
        "IsRequired": ("SBQQ__Required__c", ""),
    },
    ("SBQQ__ConfigurationAttribute__c", "ProductClassificationAttr"): {
        "Name": ("Name", ""),
        "ProductClassificationId": (None, "Attributes reach products only through a product classification: "
                                          "create one per family of configurable products."),
        "AttributeDefinitionId": ("@", "The attribute definition created from the same CPQ record."),
        "Status": (None, "Active."),
        "IsRequired": ("SBQQ__Required__c", ""),
    },
    ("SBQQ__DiscountSchedule__c", "PriceAdjustmentSchedule"): {
        "Name": ("Name", ""), "Description": ("SBQQ__Description__c", ""),
        "ScheduleType": ("SBQQ__Type__c", "Volume for quantity schedules, Term for term schedules."),
        "AdjustmentMethod": ("SBQQ__Type__c", "Range -> Range, Slab -> Slab."),
        "CurrencyIsoCode": ("CurrencyIsoCode", "Multi-currency orgs only."),
    },
    ("SBQQ__DiscountTier__c", "PriceAdjustmentTier"): {
        "PriceAdjustmentScheduleId": ("SBQQ__Schedule__c", ""),
        "LowerBound": ("SBQQ__LowerBound__c", ""), "UpperBound": ("SBQQ__UpperBound__c", ""),
        "TierType": (None, "Percent discount -> AdjustmentPercentage, amount -> AdjustmentAmount, "
                           "price -> OverrideAmount."),
        "TierValue": ("SBQQ__Discount__c|SBQQ__DiscountAmount__c|SBQQ__Price__c", "Whichever the tier uses."),
    },
    ("SBQQ__ContractedPrice__c", "ContractItemPrice"): {
        "ContractId": (None, "CPQ contracted prices hang off the account; RCA needs a contract. Use the "
                             "account's active contract or create a pricing contract."),
        "ItemId": ("SBQQ__Product__c", ""),
        "StartDate": ("SBQQ__EffectiveDate__c", "Blank in CPQ means 'always' - pick a start date."),
        "EndDate": ("SBQQ__ExpirationDate__c", ""),
        "Price": ("SBQQ__Price__c", ""), "DiscountValue": ("SBQQ__Discount__c", ""),
    },
    ("SBQQ__Cost__c", "CostBookEntry"): {
        "ProductId": ("SBQQ__Product__c", ""), "Cost": ("SBQQ__UnitCost__c", ""),
        "CostBookId": (None, "Create a cost book (CostBook needs a Name and EffectiveFrom)."),
        "EffectiveFrom": (None, "CPQ costs have no dates - pick the go-live date."),
        "CurrencyIsoCode": ("CurrencyIsoCode", "Multi-currency orgs only."),
    },
    ("Contract", "Contract"): {
        "AccountId": ("AccountId", ""), "Status": ("Status", "Load as Draft, activate after lines/assets exist."),
        "StartDate": ("StartDate", ""), "ContractTerm": ("ContractTerm", ""),
    },
    ("Contract", "Order"): {
        "ContractId": ("@", "The migration order of this contract points at the contract created from it. Same org: "
                            "the CPQ contract itself. Separate org: create the contract in the target first."),
        "AccountId": ("AccountId", ""),
        "EffectiveDate": ("StartDate", "Earliest start of the contract's live subscriptions."),
        "Status": (None, "Draft, then Activated: activation creates the assets and their state periods."),
        "Pricebook2Id": (None, "The Revenue Cloud price book (resolved by the target check)."),
    },
    ("SBQQ__Quote__c", "Quote"): {
        "Name": ("Name", ""), "OpportunityId": ("SBQQ__Opportunity2__c", ""),
        "QuoteAccountId": ("SBQQ__Account__c", ""), "Pricebook2Id": ("SBQQ__PriceBook__c", ""),
        "Status": ("SBQQ__Status__c", "Map CPQ status values to RCA quote statuses."),
        "ExpirationDate": ("SBQQ__ExpirationDate__c", ""), "StartDate": ("SBQQ__StartDate__c", ""),
        "ContractId": ("SBQQ__MasterContract__c", "Amendment quotes: the contract being amended."),
    },
    ("SBQQ__QuoteLine__c", "QuoteLineItem"): {
        "QuoteId": ("SBQQ__Quote__c", ""), "Product2Id": ("SBQQ__Product__c", ""),
        "PricebookEntryId": ("SBQQ__PricebookEntryId__c", "Must point at the entry for the line's selling model."),
        "Quantity": ("SBQQ__Quantity__c", ""), "UnitPrice": ("SBQQ__NetPrice__c", "Re-price in RCA where possible."),
        "Discount": ("SBQQ__Discount__c", ""),
        "StartDate": ("SBQQ__StartDate__c", "Quote start date when the line has none."),
        "EndDate": ("SBQQ__EndDate__c", ""), "SubscriptionTerm": ("SBQQ__SubscriptionTerm__c", ""),
    },
    ("SBQQ__Subscription__c", "Asset"): {
        "Name": ("SBQQ__ProductName__c", ""), "Product2Id": ("SBQQ__Product__c", ""),
        "AccountId": ("SBQQ__Account__c", ""), "Quantity": ("SBQQ__Quantity__c", ""),
        "HasLifecycleManagement": (None, "True. Created by Revenue Cloud when the migration order is activated "
                                         "(not inserted directly); the asset has no contract field."),
    },
    ("SBQQ__Subscription__c", "AssetStatePeriod"): {
        "AssetId": ("@", "Created by Revenue Cloud with the asset when the order is activated; check after "
                         "activation that each subscription has its period."),
        "StartDate": ("SBQQ__StartDate__c", ""),
        "EndDate": ("SBQQ__EndDate__c", ""), "Quantity": ("SBQQ__Quantity__c", ""),
        "Amount": ("SBQQ__NetPrice__c", "Net price x quantity for the period."),
        "Mrr": (None, "Monthly recurring revenue: amount / months in the period."),
        "PricingContractId": (None, "Only with contracted prices (ContractItemPrice): the pricing contract whose "
                                    "prices apply. Not the subscription's contract."),
    },
}


def importance(obj: str, field: str) -> str:
    f = rca_fields(obj).get(field)
    base = IMPORTANCE.get(f["i"], "Optional") if f else "Optional"
    if (obj, field) in RECOMMENDED and base in ("Optional", "Set once (create-only)"):
        return "Recommended (set once)" if base.startswith("Set once") else "Recommended"
    return base


# -------------------------------------------------------------- requirements
def _blank(v) -> bool:
    return v is None or v == ""


# Recommended fields where a blank CPQ value is a real problem (for the others a
# blank simply means "not used", e.g. a product without a configuration type).
CHECK_BLANKS = {("Product2", "ProductCode"), ("ProductRelatedComponent", "ChildProductId"),
                ("ProductRelatedComponent", "ProductComponentGroupId")}


def _orphan(cpq_obj: str, rec: dict) -> bool:
    """A required parent lookup is blank (parent usually deleted). Orphans are
    reported by their own finding and left out of the migration, so they are
    not counted as missing values here."""
    return any(_blank(rec.get(f)) for f in REQUIRED_PARENTS.get(cpq_obj, ()) if f in rec)


def _missing(recs: list[dict], src: str) -> int | None:
    """Records with no value in any of the '|'-separated source fields, or None
    when the source fields were not extracted."""
    fields = [s for s in src.split("|") if any(s in r for r in recs)]
    if not fields:
        return None
    return sum(1 for r in recs if all(_blank(r.get(s)) for s in fields))


def field_requirements(ds) -> list[dict]:
    """One row per RCA target field that matters: every required field, every
    recommended field and every field CPQ supplies, for the CPQ objects this
    org actually uses. Config rows carry how many records lack a value."""
    rows = []
    transactions = ds.manifest.get("transactions") or {}
    for cpq_obj, targets in TARGETS.items():
        all_recs = ds.records.get(cpq_obj) or []
        recs = [r for r in all_recs if not _orphan(cpq_obj, r)]
        n_txn = transactions.get(cpq_obj)
        if not all_recs and not n_txn:
            continue
        for rca_obj in targets:
            fields = rca_fields(rca_obj)
            if not fields:
                continue
            mapping = FIELD_MAP.get((cpq_obj, rca_obj), {})
            names = {n for n, f in fields.items() if f["i"] == "R"}
            names |= {n for (o, n) in RECOMMENDED if o == rca_obj and n in fields}
            names |= {n for n in mapping if n in fields}
            for name in names:
                f = fields[name]
                imp = importance(rca_obj, name)
                src, how = mapping.get(name, (None, ""))
                missing = None
                check = imp == "Required" or (rca_obj, name) in CHECK_BLANKS
                if recs and src and src != "Id" and check:
                    missing = _missing(recs, src)
                note = how or RECOMMENDED.get((rca_obj, name), "")
                if imp == "Recommended" and how and (rca_obj, name) in RECOMMENDED:
                    note = f"{how} {RECOMMENDED[(rca_obj, name)]}"
                if src == "@":
                    status, src = "Linked", ""
                else:
                    status = "Mapped" if src else ("Derive" if how else "Gap")
                rows.append({
                    "cpq_object": cpq_obj, "rca_object": rca_obj, "field": name, "label": f.get("l", name),
                    "type": f.get("t", ""), "importance": imp, "source": src or "", "note": note,
                    "status": status, "records": len(recs) if all_recs else n_txn, "missing": missing,
                    "values": f.get("v", []), "refers_to": f.get("r", []), "description": f.get("d", ""),
                    "data_checked": bool(recs), "orphans_excluded": len(all_recs) - len(recs),
                })
    rows.sort(key=lambda r: (list(TARGETS).index(r["cpq_object"]),
                             TARGETS[r["cpq_object"]].index(r["rca_object"]),
                             RANK.get(r["importance"], 9), r["field"]))
    return rows


# ------------------------------------------------------------- selling models
# CPQ subscription term (months the list price covers) -> RCA pricing term and unit.
_TERM_UNITS = {1: "Months", 3: "Quarterly", 6: "Semi-Annual", 12: "Annual"}
UNIT_NAME = {"Months": "Monthly", "Quarterly": "Quarterly", "Semi-Annual": "Semi-Annual", "Annual": "Annual"}


def _pricing_term(months) -> tuple[int, str]:
    try:
        m = int(float(months)) if months not in (None, "") else 12
    except (TypeError, ValueError):
        m = 12
    return (1, _TERM_UNITS[m]) if m in _TERM_UNITS else (m, "Months")


def product_selling_model(p: dict) -> dict:
    """The RCA Product Selling Model a CPQ product maps to:
    {"name", "selling_model_type" (OneTime / TermDefined / Evergreen), "pricing_term", "pricing_term_unit"}."""
    sub = p.get("SBQQ__SubscriptionPricing__c")
    stype = (p.get("SBQQ__SubscriptionType__c") or "").lower()
    if not sub or (p.get("SBQQ__ChargeType__c") or "").lower() == "one-time":
        return {"name": "One-Time", "selling_model_type": "OneTime", "pricing_term": None, "pricing_term_unit": None}
    term, unit = _pricing_term(p.get("SBQQ__SubscriptionTerm__c"))
    kind = "Evergreen" if "evergreen" in stype else "TermDefined"
    period = UNIT_NAME.get(unit, unit) if term == 1 else f"{term} {unit}"
    return {"name": f"{'Evergreen' if kind == 'Evergreen' else 'Term'} {period}", "selling_model_type": kind,
            "pricing_term": term, "pricing_term_unit": unit}


def selling_models(ds) -> list[dict]:
    """Product Selling Models the CPQ products need, derived from subscription
    settings. Every RCA price book entry carries one."""
    groups: dict[tuple, list[str]] = {}
    for p in ds.records.get("Product2", []):
        if p.get("IsActive") is False:
            continue
        m = product_selling_model(p)
        key = (m["selling_model_type"], m["pricing_term"], m["pricing_term_unit"], m["name"])
        groups.setdefault(key, []).append(p.get("ProductCode") or p.get("Name") or p["Id"])
    out = []
    for (kind, term, unit, name), codes in sorted(groups.items(), key=lambda kv: (kv[0][0], str(kv[0][1:3]))):
        out.append({"name": name, "selling_model_type": kind, "pricing_term": term, "pricing_term_unit": unit,
                    "products": sorted(codes), "count": len(codes)})
    return out


# ------------------------------------------------------- custom field overlap
def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower().removesuffix("__c"))


def standard_overlaps(custom_fields: dict[str, list[dict]], rca_object_of) -> list[dict]:
    """Custom fields whose name or label matches a standard field on the RCA
    object the records land on: map to the standard field instead of
    recreating the custom one."""
    out = []
    for obj, fields in custom_fields.items():
        target = rca_object_of(obj)
        std = rca_fields(target)
        if not std:
            continue
        by_name = {_norm(n): n for n in std}
        by_label = {_norm(f.get("l", "")): n for n, f in std.items()}
        for f in fields:
            hit = by_name.get(_norm(f["name"])) or by_label.get(_norm(f.get("label", "")))
            if hit:
                out.append({"object": obj, "field": f["name"], "label": f.get("label") or f["name"],
                            "rca_object": target, "standard_field": hit,
                            "standard_label": std[hit].get("l", hit), "standard_type": std[hit].get("t", ""),
                            "custom_type": f.get("type", "")})
    return out


def summary_counts(rows: list[dict]) -> Counter:
    return Counter(r["importance"] for r in rows)
