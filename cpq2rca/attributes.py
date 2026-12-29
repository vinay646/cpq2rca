"""CPQ configuration attributes -> Revenue Cloud product attributes.

A CPQ configuration attribute is a field (its target field exists on the product option and the
quote line) shown on a bundle's configuration page. In Revenue Cloud the same question is a product
attribute: an AttributeDefinition (with an AttributePicklist for a picklist), grouped in a
ProductClassification that the bundle product is based on (Product2.BasedOnId). Constraint models
read it as a variable named after the definition's DeveloperName.

The data type and picklist values come from the target field's describe on the quote line
(extract/_schema.json).
"""

from __future__ import annotations

import re
from collections import defaultdict

TYPES = {"picklist": "Picklist", "boolean": "Checkbox", "double": "Number", "int": "Number", "long": "Number",
         "currency": "Number", "percent": "Number", "string": "Text", "textarea": "Text", "email": "Text",
         "phone": "Text", "url": "Text", "date": "Date", "datetime": "Datetime"}
CODE = "CPQ2RCA_"  # marker on every attribute record the tool creates (Code, or Name for picklists)


def dev_name(field: str) -> str:
    base = re.sub(r"__c$", "", field or "")
    base = re.sub(r"[^A-Za-z0-9_]", "_", base).strip("_") or "Attribute"
    return ("A_" + base) if base[0].isdigit() else base


def plan(ds) -> dict:
    """{bundle cpq id: [attribute]}, plus skipped attributes with the reason."""
    fields = {}
    for obj in ("SBQQ__QuoteLine__c", "SBQQ__ProductOption__c", "Product2"):
        for f in ds.schema.get(obj, []):
            fields.setdefault(f["name"], f)
    by_bundle, skipped, seen = defaultdict(list), [], defaultdict(set)
    for a in ds.get("SBQQ__ConfigurationAttribute__c"):
        field = a.get("SBQQ__TargetField__c") or ""
        src = f"Configuration attribute {a.get('Name')}"
        if field.startswith("SBQQ__"):
            skipped.append({"source": src, "reason": f"{field} is a CPQ field; in Revenue Cloud it is a field of "
                                                     "the line itself (for example the term), not an attribute"})
            continue
        f = fields.get(field)
        if not f:
            skipped.append({"source": src, "reason": f"the field {field or '(none)'} was not found on the quote line "
                                                     "(re-run the extract with this version of the tool)"})
            continue
        typ = TYPES.get(f.get("type"))
        if not typ:
            skipped.append({"source": src, "reason": f"field type {f.get('type')} has no Revenue Cloud attribute type"})
            continue
        values = f.get("picklist_values") or []
        notes = []
        if typ == "Picklist" and not values:
            typ = "Text"
            notes.append("no picklist values were extracted: created as a text attribute")
        dev = dev_name(field)
        bundle = a.get("SBQQ__Product__c")
        if dev in seen[bundle]:
            continue
        seen[bundle].add(dev)
        by_bundle[bundle].append({"cpq_id": a["Id"], "field": field, "dev": dev,
                                  "label": f.get("label") or a.get("Name"), "type": typ, "values": values,
                                  "required": bool(a.get("SBQQ__Required__c")), "notes": notes, "source": src})
    return {"by_bundle": dict(by_bundle), "skipped": skipped,
            "by_id": {x["cpq_id"]: x for xs in by_bundle.values() for x in xs}}


def cml_declaration(a: dict) -> str:
    if a["type"] == "Picklist":
        vals = ", ".join('"' + str(v).replace('"', '\\"') + '"' for v in a["values"])
        return f"string {a['dev']} = [{vals}];"
    if a["type"] == "Checkbox":
        return f"boolean {a['dev']};"
    if a["type"] == "Number":
        return f"decimal(2) {a['dev']} = [0..999999999];"
    return f"string {a['dev']};"


def cml_value(a: dict, value) -> str | None:
    """A CPQ filter value as a CML literal for this attribute, or None if it does not fit."""
    if a["type"] == "Checkbox":
        v = str(value or "").strip().lower()
        return {"true": "true", "false": "false", "1": "true", "0": "false", "": "false"}.get(v)
    if a["type"] == "Number":
        try:
            f = float(value)
        except (TypeError, ValueError):
            return None
        return str(int(f)) if f == int(f) else str(f)
    return '"' + str(value or "").replace('"', '\\"') + '"'
