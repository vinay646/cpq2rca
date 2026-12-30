"""In-memory view over an extract folder with id lookups and child indexes."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

from .catalog import BY_NAME


class Dataset:
    def __init__(self, run_dir: str | Path, use_mapping: bool = False):
        """use_mapping: leave out the records the reviewed mapping marks "Do not migrate" (for the loads)."""
        self.run_dir = Path(run_dir)
        skip: set[str] = set()
        self.mapping_skipped: list[str] = []
        if use_mapping:
            from .mapping import LOADED, skipped_ids
            skip = skipped_ids(self.run_dir)
        ext = self.run_dir / "extract"
        self.manifest = json.loads((ext / "manifest.json").read_text())
        # Optional inventories (absent in runs made by older tool versions).
        self.schema: dict[str, list[dict]] = self._optional(ext / "_schema.json", {})
        self.automation: dict | None = self._optional(ext / "_automation.json", None)
        self.records: dict[str, list[dict]] = {}
        self.by_id: dict[str, dict] = {}
        self.type_of: dict[str, str] = {}
        for obj, meta in self.manifest["objects"].items():
            if meta.get("status") != "extracted":
                self.records[obj] = []
                continue
            recs = json.loads((ext / f"{obj}.json").read_text())
            if skip and obj in LOADED:
                self.mapping_skipped += [r["Id"] for r in recs if r["Id"] in skip]
                recs = [r for r in recs if r["Id"] not in skip]
            self.records[obj] = recs
            for r in recs:
                self.by_id[r["Id"]] = r
                self.type_of[r["Id"]] = obj
        # child index: (child_obj, lookup_field, parent_id) -> [records]
        self._children: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
        for obj, recs in self.records.items():
            spec = BY_NAME.get(obj)
            if not spec:
                continue
            for r in recs:
                for f in spec.refs:
                    if r.get(f):
                        self._children[(obj, f, r[f])].append(r)

    @staticmethod
    def _optional(path: Path, default):
        return json.loads(path.read_text()) if path.exists() else default

    def get(self, obj: str) -> list[dict]:
        return self.records.get(obj, [])

    def children(self, obj: str, field: str, parent_id: str, sort: str | None = None) -> list[dict]:
        out = list(self._children.get((obj, field, parent_id), []))
        if sort:
            out.sort(key=lambda r: (r.get(sort) is None, r.get(sort)))
        return out

    def name(self, rid: str | None) -> str:
        if not rid:
            return ""
        r = self.by_id.get(rid)
        if not r:
            return f"[missing {rid}]"
        if self.type_of.get(rid) == "Product2" and r.get("ProductCode"):
            return f"{r['Name']} ({r['ProductCode']})"
        return r.get("Name") or rid

    def product_by_code(self) -> dict[str, dict]:
        return {p["ProductCode"]: p for p in self.get("Product2") if p.get("ProductCode")}


# ------------------------------------------------------------- field helpers
_LABEL_OVERRIDES = {
    "SBQQ__NetTotal__c": "Net Total", "SBQQ__AdditionalDiscount__c": "Additional Discount (%)",
    "SBQQ__CustomerDiscount__c": "Customer Discount (%)", "SBQQ__SpecialPrice__c": "Special Price",
    "SBQQ__ProductCode__c": "Product Code", "SBQQ__ProductFamily__c": "Product Family",
    "SBQQ__Quantity__c": "Quantity", "SBQQ__SubscriptionTerm__c": "Subscription Term",
    "SBQQ__AverageCustomerDiscount__c": "Average Customer Discount (%)",
    "SBQQ__UnitCost__c": "Unit Cost",
}


def field_label(api: str | None) -> str:
    if not api:
        return ""
    if api in _LABEL_OVERRIDES:
        return _LABEL_OVERRIDES[api]
    s = re.sub(r"^(SBQQ|sbaa)__", "", api)
    s = re.sub(r"__c$", "", s)
    s = s.replace("_", " ")
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    return s.strip()


def is_custom_field(api: str | None) -> bool:
    return bool(api) and api.endswith("__c") and not api.startswith(("SBQQ__", "sbaa__"))
