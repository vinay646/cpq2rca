"""Offline connector reading a folder of <Object>.json files.

Used for demos, tests, and for clients who hand over an export instead of
granting API access. Expected layout:
    folder/_org.json            (optional org metadata)
    folder/<SObjectApiName>.json  (list of records)
    folder/_counts.json         (optional {sobject: count} for transactional objects;
                                 "<sobject>.<segment>" keys for segment counts)
    folder/_schema.json         (optional {sobject: [field metadata]} for custom fields)
    folder/_automation.json     (optional flows / Apex triggers / validation rules)
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from .base import Connector, ObjectNotFound


class FolderConnector(Connector):
    def __init__(self, folder: str | Path):
        self.folder = Path(folder)
        if not self.folder.is_dir():
            raise FileNotFoundError(self.folder)
        self._cache: dict[str, list[dict]] = {}

    def _load(self, sobject: str) -> list[dict]:
        if sobject not in self._cache:
            p = self.folder / f"{sobject}.json"
            if not p.exists():
                raise ObjectNotFound(sobject)
            self._cache[sobject] = json.loads(p.read_text())
        return self._cache[sobject]

    def org_info(self) -> dict:
        p = self.folder / "_org.json"
        info = json.loads(p.read_text()) if p.exists() else {}
        info.setdefault("source", f"folder:{self.folder.name}")
        return info

    def describe_fields(self, sobject: str) -> set[str]:
        recs = self._load(sobject)
        fields = {"Id", "Name"}
        declared = self.folder / "_fields.json"  # optional {sobject: [field names]} for empty objects
        if declared.exists():
            fields.update(json.loads(declared.read_text()).get(sobject, []))
        for r in recs:
            fields.update(r.keys())
        return fields

    def query_all(self, sobject: str, fields: list[str], where: str = "") -> list[dict]:
        return [{f: r.get(f) for f in fields} for r in self._load(sobject)]

    # Writes go to the folder's JSON files (used to rehearse catalog loads and rollbacks offline).
    def _save(self, sobject: str, recs: list[dict]) -> None:
        self._cache[sobject] = recs
        (self.folder / f"{sobject}.json").write_text(json.dumps(recs, indent=1))

    def create(self, sobject: str, records: list[dict]) -> list[dict]:
        try:
            recs = list(self._load(sobject))
        except ObjectNotFound:
            recs = []
        out = []
        for r in records:
            rid = f"{sobject[:3].upper()}F{uuid.uuid4().hex[:11]}"
            recs.append({"Id": rid, **r})
            out.append({"id": rid, "success": True, "errors": []})
        self._save(sobject, recs)
        if sobject == "ExpressionSet":  # like the org: a set comes with its definition and first version
            for (rid, r) in [(o["id"], rec) for o, rec in zip(out, records)]:
                api = r.get("ApiName")
                self._add("ExpressionSetDefinition", {"Id": f"9QA{rid}", "DeveloperName": api, "_set": rid})
                self._add("ExpressionSetVersion", {"Id": f"9QL{rid}", "ApiName": f"{api}_V1", "ExpressionSetId": rid,
                                                   "IsActive": False, "_set": rid})
                self._add("ExpressionSetDefinitionVersion", {"Id": f"9QB{rid}", "DeveloperName": f"{api}_V1",
                                                             "ConstraintModel": None, "_set": rid})
        return out

    def _add(self, sobject: str, rec: dict) -> None:
        try:
            recs = list(self._load(sobject))
        except ObjectNotFound:
            recs = []
        self._save(sobject, recs + [rec])

    def set_constraint_status(self, expression_set_id: str, version_id: str, status: str) -> tuple[bool, str]:
        recs = self._load("ExpressionSetVersion")
        if status == "Active":  # like Revenue Cloud: a product may be in one active model only
            objs = self._safe("ExpressionSetConstraintObj")
            active = {v.get("ExpressionSetId") for v in recs if v.get("IsActive")} - {expression_set_id}
            mine = {o["ReferenceObjectId"] for o in objs if o.get("ExpressionSetId") == expression_set_id
                    and o.get("ConstraintModelTagType") == "Type"}
            clash = {o["ReferenceObjectId"] for o in objs if o.get("ExpressionSetId") in active
                     and o.get("ConstraintModelTagType") == "Type"} & mine
            if clash:
                return False, ("The constraint model contains products that are included in other active models: "
                               + ", ".join(sorted(clash)))
        for v in recs:
            if v["Id"] == version_id:
                v["IsActive"] = status == "Active"
        self._save("ExpressionSetVersion", recs)
        return True, ""

    def rest(self, method: str, path: str, body=None):
        """The few Connect resources the tool uses, against files in the folder (expression sets are kept as
        _es_<id>.json). POST checks the step graph like the org does: parents exist, formulas name tags."""
        es = "connect/business-rules/expression-set"
        path = path.strip("/")
        if path.startswith(("tooling/query", "query?")):  # SELECT ... FROM Obj [WHERE DeveloperName LIKE 'X%']
            import re
            from urllib.parse import unquote
            q = unquote(path.split("q=", 1)[1])
            obj = re.search(r"FROM (\w+)", q).group(1)
            recs = self._safe(obj) if obj != "DecisionTable" else self._tables()
            like = re.search(r"DeveloperName LIKE '([^%']*)%'", q)
            if like:
                recs = [r for r in recs if (r.get("DeveloperName") or "").startswith(like.group(1))]
            return {"records": [{k: v for k, v in r.items() if k != "Metadata"} for r in recs]}
        dt = "connect/business-rules/decision-table"
        if path.startswith(("tooling/sobjects/DecisionTable", dt)):
            return self._decision_table(method, path, body)
        if path == "tooling/sobjects/CustomField" and method == "POST":
            obj, fld = body["FullName"].split(".", 1)
            fields = json.loads((self.folder / "_fields.json").read_text())
            if fld in fields.get(obj, []):
                raise RuntimeError("Salesforce API error 400: DUPLICATE_DEVELOPER_NAME")
            fields.setdefault(obj, ["Id"]).append(fld)
            (self.folder / "_fields.json").write_text(json.dumps(fields))
            self._add("_custom_fields", {"Id": f"00NF{uuid.uuid4().hex[:11]}", **body})
            return {"id": self._safe("_custom_fields")[-1]["Id"], "success": True}
        if path == "chatter/users/me":
            return {"id": "005PRACTICE0001"}
        if path.startswith("connect/context-nodes/") and path.endswith("/context-attributes") and method == "POST":
            node = path.split("/")[2]
            out = []
            for a in body["contextAttributes"]:
                if not a["name"].endswith("__c"):
                    raise RuntimeError("Salesforce API error 400: custom attributes must end in __c")
                aid = f"11nF{uuid.uuid4().hex[:11]}"
                self._add("ContextAttribute", {"Id": aid, "Title": a["name"], "ContextNodeId": node,
                                               "DataType": a.get("dataType")})
                out.append({"contextAttributeId": aid, "name": a["name"]})
            return {"contextAttributes": out}
        if path.startswith("connect/context-definitions/") and path.endswith("/context-tags") and method == "POST":
            for t in body["contextTags"]:
                if any(x.get("Title") == t["name"] for x in self._safe("ContextTag")):
                    raise RuntimeError("Salesforce API error 400: DUPLICATE_VALUE Tag name already exists")
                self._add("ContextTag", {"Id": f"11kF{uuid.uuid4().hex[:11]}", "Title": t["name"],
                                         "ContextAttributeId": t["contextAttributeId"]})
            return {"success": True}
        if path.startswith("connect/context-definitions/") and self._safe("ContextNode"):
            nodes = [{"name": n["Title"], "attributes": [{"name": a["Title"]} for a in self._safe("ContextAttribute")
                                                         if a.get("ContextNodeId") == n["Id"]]}
                     for n in self._safe("ContextNode")]
            if nodes and nodes[1]["attributes"] and len(nodes[1]["attributes"]) < 6:  # standard line attributes too
                nodes[1]["attributes"] += [{"name": x} for x in ("ItemProductCode", "LineItemQuantity",
                                                                 "ItemDiscountPercentage", "NetUnitPrice")]
            return {"developerName": "RLM_SalesTransactionContext", "contextDefinitionVersionList": [{
                "contextNodes": nodes,
                "contextMappings": [{"name": "QuoteEntitiesMapping", "contextMappingId": "11jPRACTICE0001"}]}]}
        if path.startswith("connect/context-definitions/"):
            return {"developerName": "RLM_SalesTransactionContext", "contextDefinitionVersionList": [{"contextNodes": [
                {"name": "SalesTransaction", "attributes": [{"name": "EmployeeCount"}, {"name": "Account"}]},
                {"name": "SalesTransactionItem", "attributes": [{"name": n} for n in (
                    "Product", "ItemProductCode", "LineItemQuantity", "ItemDiscountPercentage", "NetUnitPrice")]}],
                "contextMappings": [{"name": "QuoteEntitiesMapping", "contextMappingId": "11jPRACTICE0001"}]}]}
        if not path.startswith(es):
            raise RuntimeError(f"Salesforce API error 404: {path}")
        rid = path[len(es):].strip("/")
        f = self.folder / f"_es_{rid}.json"
        if method == "GET":
            if not f.exists():
                raise RuntimeError("Salesforce API error 404: NOT_FOUND")
            return json.loads(f.read_text())
        if method == "DELETE":
            for obj in ("ExpressionSet", "ExpressionSetVersion"):
                self._save(obj, [r for r in self._safe(obj) if rid not in (r.get("Id"), r.get("ExpressionSetId"))])
            f.unlink(missing_ok=True)
            return None
        if method == "POST":
            v = body["versions"][0]
            names = {s["name"] for s in v["steps"]}
            for s in v["steps"]:  # like the live org (older API): unknown step fields are refused
                if "hasNestedExplainability" in s:
                    raise RuntimeError('Salesforce API error 400: [{"errorCode":"JSON_PARSER_ERROR","message":'
                                       '"Unrecognized field \\"hasNestedExplainability\\""}]')
            if len(names) != len(v["steps"]):
                raise RuntimeError("Salesforce API error 400: duplicate step name")
            for s in v["steps"]:
                if s.get("parentStep") and s["parentStep"] not in names:
                    raise RuntimeError(f"Salesforce API error 400: parent step {s['parentStep']} not found")
                for p in (s.get("customElement") or {}).get("parameters", []):
                    if s.get("actionType") == "PriceRevision" and p.get("name") == "ValidStartDate":  # as live
                        raise RuntimeError('Salesforce API error 400: [{"errorCode":"INVALID_INPUT","message":'
                                           '"ValidStartDate isn\'t a valid variable name. Specify a valid variable '
                                           'name."}]')
                    if "&#39;" in str(p.get("value")) or "&quot;" in str(p.get("value")):
                        raise RuntimeError("Salesforce API error 400: Syntax error. Found '&'")
            if any(r.get("ApiName") == body["apiName"] for r in self._safe("ExpressionSet")):
                raise RuntimeError("Salesforce API error 400: DUPLICATE_DEVELOPER_NAME")
            new = f"9QLF{uuid.uuid4().hex[:11]}"
            self._add("ExpressionSet", {"Id": new, "ApiName": body["apiName"], "Name": body.get("name"),
                                        "InterfaceSourceType": body.get("interfaceSourceType"),
                                        "UsageType": body.get("usageType"), "Description": body.get("description")})
            self._add("ExpressionSetVersion", {"Id": f"9QM{new[3:]}", "ApiName": v.get("apiName"),
                                               "ExpressionSetId": new, "IsActive": bool(v.get("enabled"))})
            (self.folder / f"_es_{new}.json").write_text(json.dumps({**body, "id": new}))
            return {"id": new}
        raise RuntimeError(f"Salesforce API error 405: {method}")

    def _tables(self) -> list[dict]:
        f = self.folder / "_decision_tables.json"
        return json.loads(f.read_text()) if f.exists() else []

    def _decision_table(self, method: str, path: str, body):
        """Tooling DecisionTable + Connect file / version resources (CSV tables), kept in _decision_tables.json."""
        tables = self._tables()
        def save():
            (self.folder / "_decision_tables.json").write_text(json.dumps(tables))
        if path == "tooling/sobjects/DecisionTable" and method == "POST":
            md = body["Metadata"]
            if "isVersioned" in md:  # like the live org on API 62.0
                raise RuntimeError("Salesforce API error 400: [{\"message\":\"Property 'isVersioned' not valid in "
                                   "version 62.0\",\"errorCode\":\"FIELD_INTEGRITY_EXCEPTION\"}]")
            ins = [p for p in md["decisionTableParameters"] if p["usage"] == "INPUT"]
            if not any(p.get("operator") == "Equals" and p.get("isRequired") for p in ins):  # as live
                raise RuntimeError("Salesforce API error 400: Select Required Input as the column type and Equals "
                                   "as the operator for at least one column.")
            if any(p.get("operator") not in ("Equals", "NotEquals", "GreaterOrEqual", "GreaterThan", "LessOrEqual",
                                              "LessThan") for p in ins):
                raise RuntimeError("Salesforce API error 400: invalid operator")
            new = f"0lDF{uuid.uuid4().hex[:11]}"
            tables.append({"Id": new, "DeveloperName": body["FullName"], "Status": "Draft",
                           "Metadata": {**md, "uploadStatus": None,
                                        "status": "Draft", "decisionTableFileImportVersions": []}})
            save()
            return {"id": new, "success": True}
        rid = path.split("/")[3] if path.startswith("tooling") else path.split("/")[3 if "/definitions/" not in path else 4]
        rid = rid.split("?")[0]
        t = next((x for x in tables if x["Id"] == rid), None)
        if not t:
            raise RuntimeError("Salesforce API error 404: NOT_FOUND")
        if method == "GET":
            return t
        if method == "DELETE":
            if t["Status"] == "Active":
                raise RuntimeError("Salesforce API error 400: deactivate the table first")
            tables.remove(t)
            save()
            return None
        if "/file" in path:
            if "versionNumber=" not in path:
                raise RuntimeError("rows without a version are never read")
            t["Metadata"]["uploadStatus"] = "Completed"
        elif "/versions/" in path:  # API 62.0 (as live): tables are not versioned
            raise RuntimeError('Salesforce API error 404: [{"errorCode":"NOT_FOUND"}]')
        elif method == "PATCH":
            t["Metadata"] = body["Metadata"]
            t["Status"] = body["Metadata"]["status"]
        save()
        return {}

    def invoke_action(self, name: str, inputs: dict) -> tuple[bool, str]:
        self._add("_actions", {"Id": f"act{len(self._safe('_actions')) + 1}", "action": name, **inputs})
        return True, ""

    def _safe(self, sobject):
        try:
            return self._load(sobject)
        except ObjectNotFound:
            return []

    def update(self, sobject: str, records: list[dict]) -> list[dict]:
        recs = self._load(sobject)
        by_id = {r["Id"]: r for r in recs}
        for r in records:
            by_id[r["Id"]].update(r)
        self._save(sobject, recs)
        return [{"id": r["Id"], "success": True, "errors": []} for r in records]

    def delete(self, ids: list[str]) -> list[dict]:
        gone = set(ids)
        for f in self.folder.glob("*.json"):  # records created with a deleted set go with it
            if not f.name.startswith("_"):
                gone |= {r["Id"] for r in self._load(f.stem) if r.get("_set") in gone}
        for f in self.folder.glob("*.json"):
            if f.name.startswith("_"):
                continue
            recs = self._load(f.stem)
            keep = [r for r in recs if r.get("Id") not in gone]
            if len(keep) != len(recs):
                self._save(f.stem, keep)
        return [{"id": i, "success": True, "errors": []} for i in ids]

    def _counts(self) -> dict:
        p = self.folder / "_counts.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def count(self, sobject: str, where: str = "") -> int:
        counts = self._counts()
        if sobject in counts:
            return counts[sobject]
        return len(self._load(sobject))

    def count_segment(self, sobject: str, segment: str, where: str) -> int:
        key = f"{sobject}.{segment}"
        counts = self._counts()
        if key not in counts:
            raise ObjectNotFound(key)
        return counts[key]

    def describe(self, sobject: str) -> list[dict]:
        p = self.folder / "_schema.json"
        if p.exists():
            schema = json.loads(p.read_text())
            if sobject in schema:
                return schema[sobject]
        if not (self.folder / f"{sobject}.json").exists():
            raise ObjectNotFound(sobject)
        return super().describe(sobject)

    def automation(self, objects: list[str]) -> dict | None:
        p = self.folder / "_automation.json"
        if not p.exists():
            return None
        data = json.loads(p.read_text())
        wanted = set(objects)
        for key in ("apex_triggers", "validation_rules", "flows", "approval_processes"):
            data[key] = [r for r in data.get(key, []) if r.get("object") in wanted]
        data.setdefault("errors", [])
        return data
