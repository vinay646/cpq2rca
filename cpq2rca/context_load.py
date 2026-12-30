"""Custom CPQ fields the price rules use -> Revenue Cloud fields + pricing-context attributes.

For each custom field a migratable price rule reads (for example a quote-line Employee_Count__c that a lookup
tests), at the same level as in CPQ (quote or quote line):

1. the field on the Revenue Cloud objects (Quote + Order, or QuoteLineItem + OrderItem), created through the
   Tooling API if missing, with read/edit access through the permission set CPQ2RCA_Migrated_Fields;
2. an attribute with the same name on the pricing context's node (SalesTransaction or SalesTransactionItem),
   and a tag with that name (what a pricing procedure reads);
3. the attribute bound to the field in QuoteEntitiesMapping and OrderEntitiesMapping, so real quotes and orders
   fill it.

Salesforce allows adding to an active context but blocks changing or deleting (and the context cannot be
deactivated while a pricing procedure uses it), so additions are made one row at a time (never a whole-mapping
PATCH, which drops sibling bindings) and are kept by rollback, which reports them. Apply reuses what exists, so
it can be run again. The fields are kept too (they may already hold data).
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .connectors.base import ObjectNotFound

PERMSET = "CPQ2RCA_Migrated_Fields"
LEVELS = {
    "line": {"objects": ["QuoteLineItem", "OrderItem"], "node": "SalesTransactionItem",
             "maps": {"QuoteEntitiesMapping": "QuoteLineItem", "OrderEntitiesMapping": "OrderItem"}},
    "header": {"objects": ["Quote", "Order"], "node": "SalesTransaction",
               "maps": {"QuoteEntitiesMapping": "Quote", "OrderEntitiesMapping": "Order"}},
}
CPQ_LEVEL = {"SBQQ__QuoteLine__c": "line", "SBQQ__Quote__c": "header"}
# CPQ describe type -> (Tooling CustomField metadata, context dataType)
TYPES = {
    "double": ({"type": "Number", "precision": 18, "scale": 2}, "NUMBER"),
    "int": ({"type": "Number", "precision": 18, "scale": 0}, "NUMBER"),
    "currency": ({"type": "Currency", "precision": 18, "scale": 2}, "CURRENCY"),
    "percent": ({"type": "Percent", "precision": 18, "scale": 2}, "PERCENT"),
    "boolean": ({"type": "Checkbox", "defaultValue": "false"}, "BOOLEAN"),
    "date": ({"type": "Date"}, "DATE"),
    "datetime": ({"type": "DateTime"}, "DATETIME"),
}
TEXT = ({"type": "Text", "length": 255}, "STRING")  # strings and picklists (values are not copied)


PERM_RETRIES, PERM_PAUSE = 3, 2  # new fields: retry their access grants (metadata cache lag)

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _title(r: dict) -> str:
    return r.get("Title") or r.get("DeveloperName") or r.get("Name") or ""


def _q(conn, obj, fields, where=""):
    try:
        have = conn.describe_fields(obj)
    except ObjectNotFound:
        return []
    return conn.query_all(obj, [f for f in fields if f == "Id" or f in have], where) or []


def _id(r) -> str | None:
    if isinstance(r, list):
        r = r[0] if r else {}
    return (r or {}).get("id") or (r or {}).get("Id")


def plan(ds, run_dir: Path) -> list[dict]:
    """Custom fields used by migratable price rules, with their level and type from the CPQ schema."""
    from .pricing_load import rule_fields
    schema_f = Path(ds.run_dir) / "extract" / "_schema.json"
    schema = json.loads(schema_f.read_text()) if schema_f.exists() else {}
    where = {}
    for cpq_obj, level in CPQ_LEVEL.items():
        for f in schema.get(cpq_obj) or []:
            where.setdefault(f["name"], {})[level] = f
    from .mapping import skipped_fields
    out = {}
    no = skipped_fields(run_dir)
    for f in rule_fields(ds, run_dir):
        name = f["field"]
        if not name.endswith("__c") or name.startswith("SBQQ__") or name in out:
            continue
        if name in no:
            out[name] = {"field": name, "level": None, "rules": f["rules"], "reason": "mapping: Do not migrate"}
            continue
        if set(f["use"]) <= {"sets"}:  # only what the rules read: a custom target is not built as a step anyway
            continue
        found = where.get(name) or {}
        hinted = {"QuoteLineItem": "line", "Quote": "header"}.get(f["object"])
        level = hinted if hinted in found else ("line" if "line" in found else "header" if "header" in found
                                                 else None)
        if not level:
            out[name] = {"field": name, "level": None, "rules": f["rules"],
                         "reason": "not on the CPQ quote or quote line (from another object): map it by hand"}
            continue
        desc = found[level]
        meta, ctype = TYPES.get(desc.get("type"), TEXT)
        if desc.get("formula"):
            reason = "a formula in CPQ: the value is copied as a plain field; rebuild the formula if needed"
        else:
            reason = ""
        lv = LEVELS[level]
        out[name] = {"field": name, "level": level, "label": desc.get("label") or name, "cpq_type": desc.get("type"),
                     "meta": meta, "context_type": ctype, "objects": lv["objects"], "node": lv["node"],
                     "attribute": name, "tag": name, "rules": f["rules"], "reason": reason}
    return list(out.values())


def _context(conn) -> dict:
    """The pricing context (from the org's active pricing procedure): definition id, version, nodes, mappings."""
    from .pricing_load import ES_PATH, procedures
    procs = procedures(conn)
    base = next((p for p in procs if not p["ours"] and p["active_version"]), None) or \
        next((p for p in procs if p["active_version"]), None)
    if not base:
        raise RuntimeError("no active pricing procedure: its context is the one to extend")
    d = conn.rest("GET", f"{ES_PATH}/{base['Id']}")
    cref = (d.get("contextDefinitions") or [{}])[0]
    def_id = cref.get("id")
    vers = [v for v in _q(conn, "ContextDefinitionVersion", ["Id", "ContextDefinitionId", "IsActive"])
            if (v.get("ContextDefinitionId") or "")[:15] == (def_id or "")[:15]]
    ver_ids = {v["Id"] for v in vers if v.get("IsActive")} or {v["Id"] for v in vers}
    nodes = {_title(n): n["Id"] for n in _q(conn, "ContextNode", ["Id", "Title", "ContextDefinitionVersionId"])
             if n.get("ContextDefinitionVersionId") in ver_ids}
    maps = {_title(m): m["Id"] for m in _q(conn, "ContextMapping", ["Id", "Title", "ContextDefinitionVersionId"])
            if m.get("ContextDefinitionVersionId") in ver_ids}
    return {"definition_id": def_id, "name": cref.get("name"), "versions": sorted(ver_ids), "nodes": nodes,
            "mappings": maps, "procedure": base["ApiName"]}


def _user_id(conn) -> str | None:
    try:
        return (conn.rest("GET", "chatter/users/me") or {}).get("id")
    except RuntimeError:
        return None


def _ensure_field(conn, obj: str, spec: dict, res: dict) -> bool:
    try:
        have = conn.describe_fields(obj)
    except ObjectNotFound:
        res["errors"].append(f"{obj} is not in this org")
        return False
    if spec["field"] in have:
        res["reused"].append(f"field {obj}.{spec['field']}")
        return True
    body = {"FullName": f"{obj}.{spec['field']}",
            "Metadata": {**spec["meta"], "label": spec["label"][:40],
                         "description": f"cpq2rca: migrated from CPQ {spec['field']} ({spec['level']})"}}
    try:
        r = conn.rest("POST", "tooling/sobjects/CustomField", body)
        res["created"].append({"type": "CustomField", "id": _id(r), "name": f"{obj}.{spec['field']}"})
        cache = getattr(conn, "_describe_cache", None)
        if isinstance(cache, dict):
            cache.pop(obj, None)
        return True
    except RuntimeError as e:
        res["errors"].append(f"create {obj}.{spec['field']}: {e}"[:500])
        return False


def _ensure_access(conn, fields: list[str], res: dict) -> None:
    """Read/edit on the new fields for the running user (pricing and the context read them as that user)."""
    ps = next((p for p in _q(conn, "PermissionSet", ["Id", "Name"]) if p.get("Name") == PERMSET), None)
    if ps:
        ps_id = ps["Id"]
        res["reused"].append(f"permission set {PERMSET}")
    else:
        r = conn.create("PermissionSet", [{"Name": PERMSET, "Label": "CPQ2RCA Migrated Fields",
                                           "Description": "cpq2rca: access to fields migrated from CPQ"}])[0]
        if not r.get("success", True):
            res["errors"].append(f"permission set: {r.get('errors')}"[:300])
            return
        ps_id = r["id"]
        res["created"].append({"type": "PermissionSet", "id": ps_id, "name": PERMSET})
    have = {fp.get("Field") for fp in _q(conn, "FieldPermissions", ["Id", "ParentId", "Field"])
            if fp.get("ParentId") == ps_id}
    new = [{"ParentId": ps_id, "SobjectType": f.split(".")[0], "Field": f, "PermissionsRead": True,
            "PermissionsEdit": True} for f in fields if f not in have]
    # A field created a moment ago can be refused for a second or two ("bad value for restricted picklist
    # field" on FieldPermissions.Field) until Salesforce's metadata cache catches up: retry those, with a pause.
    fresh = any(c.get("type") == "CustomField" for c in res["created"])
    for attempt in range(PERM_RETRIES + 1):
        failed = []
        for r, rec in zip(conn.create("FieldPermissions", new) if new else [], new):
            if not r.get("success", True):
                failed.append((rec, r))
        if not failed or not fresh or attempt == PERM_RETRIES:
            break
        time.sleep(PERM_PAUSE * (attempt + 1))
        new = [rec for rec, _ in failed]
    for rec, r in failed:
        res["errors"].append(f"access to {rec['Field']}: {r.get('errors')}"[:300])
    uid = _user_id(conn)
    if uid and not any(a.get("PermissionSetId") == ps_id and a.get("AssigneeId") == uid
                       for a in _q(conn, "PermissionSetAssignment", ["Id", "PermissionSetId", "AssigneeId"])):
        r = conn.create("PermissionSetAssignment", [{"PermissionSetId": ps_id, "AssigneeId": uid}])[0]
        if not r.get("success", True):
            res["errors"].append(f"assign {PERMSET}: {r.get('errors')}"[:300])
    res["permission_set"] = PERMSET


def _ensure_attribute(conn, ctx: dict, spec: dict, res: dict) -> str | None:
    node_id = ctx["nodes"].get(spec["node"])
    if not node_id:
        res["errors"].append(f"node {spec['node']} not on {ctx['name']}")
        return None
    attrs = [a for a in _q(conn, "ContextAttribute", ["Id", "Title", "ContextNodeId"])
             if a.get("ContextNodeId") == node_id and _title(a) == spec["attribute"]]
    if attrs:
        res["reused"].append(f"attribute {spec['node']}.{spec['attribute']}")
        return attrs[0]["Id"]
    try:
        r = conn.rest("POST", f"connect/context-nodes/{node_id}/context-attributes",
                      {"contextAttributes": [{"name": spec["attribute"], "dataType": spec["context_type"],
                                              "fieldType": "INPUTOUTPUT"}]})
    except RuntimeError as e:
        res["errors"].append(f"add attribute {spec['attribute']}: {e}"[:500])
        return None
    aid = next((a.get("contextAttributeId") or a.get("id") for a in
                (r or {}).get("contextAttributes", []) or [] if a.get("name") == spec["attribute"]), None) or next(
        (a["Id"] for a in _q(conn, "ContextAttribute", ["Id", "Title", "ContextNodeId"])
         if a.get("ContextNodeId") == node_id and _title(a) == spec["attribute"]), None)
    res["created"].append({"type": "ContextAttribute", "id": aid, "name": f"{spec['node']}.{spec['attribute']}"})
    return aid


def _ensure_tag(conn, ctx: dict, spec: dict, aid: str, res: dict) -> None:
    tags = [t for t in _q(conn, "ContextTag", ["Id", "Title", "ContextAttributeId"]) if t.get("ContextAttributeId") == aid]
    if any(_title(t) == spec["tag"] for t in tags):
        res["reused"].append(f"tag {spec['tag']}")
        return
    try:
        conn.rest("POST", f"connect/context-definitions/{ctx['definition_id']}/context-tags",
                  {"contextTags": [{"contextAttributeId": aid, "name": spec["tag"]}]})
        res["created"].append({"type": "ContextTag", "name": spec["tag"]})
    except RuntimeError as e:
        res["errors"].append(f"add tag {spec['tag']}: {e}"[:500])


def _ensure_binding(conn, ctx: dict, spec: dict, aid: str, mapping: str, obj: str, res: dict) -> None:
    map_id = ctx["mappings"].get(mapping)
    if not map_id:
        res["notes"].append(f"{mapping} not on {ctx['name']}: {obj} not bound")
        return
    node_id = ctx["nodes"][spec["node"]]
    nm = next((n for n in _q(conn, "ContextNodeMapping", ["Id", "ContextMappingId", "ContextNodeId", "Object"])
               if n.get("ContextMappingId") == map_id and n.get("ContextNodeId") == node_id), None)
    if not nm:
        res["errors"].append(f"{mapping} has no {spec['node']} node mapping")
        return
    cams = [c for c in _q(conn, "ContextAttributeMapping", ["Id", "ContextNodeMappingId", "ContextAttributeId"])
            if c.get("ContextNodeMappingId") == nm["Id"] and c.get("ContextAttributeId") == aid]
    cam_id = cams[0]["Id"] if cams else None
    if cam_id and any(h.get("ContextAttributeMappingId") == cam_id for h in
                      _q(conn, "ContextAttrHydrationDetail", ["Id", "ContextAttributeMappingId"])):
        res["reused"].append(f"binding {mapping} {obj}.{spec['field']}")
        return
    if not cam_id:  # one row at a time: a whole-mapping PATCH would drop the sibling bindings
        r = conn.create("ContextAttributeMapping", [{"ContextNodeMappingId": nm["Id"], "ContextAttributeId": aid,
                                                     "ContextInputAttributeName": spec["attribute"]}])[0]
        if not r.get("success", True) or not r.get("id"):
            res["errors"].append(f"bind {spec['attribute']} on {mapping}: {r.get('errors')}"[:400])
            return
        cam_id = r["id"]
    r = conn.create("ContextAttrHydrationDetail", [{"ContextAttributeMappingId": cam_id, "ObjectName": obj,
                                                    "QueryAttribute": spec["field"]}])[0]
    if not r.get("success", True):
        res["errors"].append(f"bind {spec['attribute']} to {obj}.{spec['field']}: {r.get('errors')} (the mapping row "
                             "is kept; apply again to finish it)"[:400])
        return
    res["created"].append({"type": "ContextBinding", "name": f"{mapping}: {spec['node']}.{spec['attribute']} <- "
                                                             f"{obj}.{spec['field']}"})


def apply(conn, ds, run_dir: Path, target_label: str = "") -> dict:
    res = {"action": "context apply", "at": _now(), "target": target_label, "fields": [], "created": [],
           "reused": [], "skipped": [], "errors": [], "notes": []}
    specs = plan(ds, run_dir)
    res["skipped"] = [{"field": s["field"], "reason": s["reason"]} for s in specs if not s.get("level")]
    specs = [s for s in specs if s.get("level")]
    res["fields"] = [{k: s[k] for k in ("field", "level", "cpq_type", "objects", "node", "tag", "rules", "reason")}
                     for s in specs]
    tag_file = Path(run_dir) / "pricing" / "context_tags.json"
    if not specs:
        res["notes"].append("no custom CPQ fields in the migratable price rules")
        return _save(run_dir, res)
    try:
        ctx = _context(conn)
    except RuntimeError as e:
        res["errors"].append(f"pricing context: {e}"[:400])
        return _save(run_dir, res)
    res["context"] = {k: ctx[k] for k in ("name", "procedure")}
    done = {}
    for s in specs:
        ok = all([_ensure_field(conn, o, s, res) for o in s["objects"]])  # noqa: C419 - try every object
        if not ok:
            continue
        aid = _ensure_attribute(conn, ctx, s, res)
        if not aid:
            continue
        _ensure_tag(conn, ctx, s, aid, res)
        for mapping, obj in LEVELS[s["level"]]["maps"].items():
            _ensure_binding(conn, ctx, s, aid, mapping, obj, res)
        done[s["field"]] = s["tag"]
    _ensure_access(conn, [f"{o}.{s['field']}" for s in specs for o in s["objects"]], res)
    tag_file.parent.mkdir(parents=True, exist_ok=True)
    tag_file.write_text(json.dumps(done, indent=1))  # read by pricing (before name matching)
    res["tags"] = done
    return _save(run_dir, res)


def rollback(conn, run_dir: Path) -> dict:
    """Nothing is deleted: Salesforce blocks deleting from an active context, the context cannot be deactivated
    while the org's pricing procedure uses it, and the fields may hold data. Reports what stays."""
    f = Path(run_dir) / "pricing" / "context_apply.json"
    prev = json.loads(f.read_text()) if f.exists() else {}
    note = ("Kept on purpose: context additions cannot be deleted while the context is active (the org's pricing "
            "procedure uses it), and the fields may hold data. They are unused once the procedure copy is gone; "
            "apply reuses them.")
    return {"action": "context rollback", "at": _now(), "kept": list(prev.get("created", [])), "errors": [],
            "notes": [note]}


def _save(run_dir: Path, res: dict) -> dict:
    out = Path(run_dir) / "pricing"
    out.mkdir(parents=True, exist_ok=True)
    (out / "context_apply.json").write_text(json.dumps(res, indent=1))
    return res


def cpq_level(ds, field: str) -> str | None:
    """'line' or 'header': where the field is in CPQ (from the extract's schema); None if unknown."""
    schema_f = Path(ds.run_dir) / "extract" / "_schema.json"
    if not schema_f.exists():
        return None
    schema = json.loads(schema_f.read_text())
    for cpq_obj, level in CPQ_LEVEL.items():
        if any(f.get("name") == field for f in schema.get(cpq_obj) or []):
            return level
    return None
