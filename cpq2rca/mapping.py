"""Migration mapping: the reviewed decision for every CPQ configuration item and custom field.

Kept in RUN/mapping.json. Starts from the tool's suggestion (analysis.json); people approve or change it in the web
app, or in the Excel workbook and import it back. The loads honour it: a rule, discount schedule or block price marked
"Do not migrate" is not created in Revenue Cloud, and a custom field marked "Do not migrate" is not added.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path

DECISIONS = ["Migrate", "Rebuild by hand", "Do not migrate", "Decide later"]
STATUSES = ["Proposed", "In review", "Approved"]
SKIP = "Do not migrate"
# Objects the loads create from CPQ records; "Do not migrate" on these removes the record from the load.
LOADED = {"SBQQ__PriceRule__c": "Pricing", "SBQQ__ProductRule__c": "Product rules",
          "SBQQ__OptionConstraint__c": "Product rules", "SBQQ__DiscountSchedule__c": "Pricing",
          "SBQQ__BlockPrice__c": "Pricing", "SBQQ__ConfigurationAttribute__c": "Product rules"}
# Created by a load, but "Do not migrate" is not applied (removing a bundle would orphan its options): note it instead.
LOADED_NO_SKIP = {"Product2": "Catalog"}
FILE = "mapping.json"
_LOCK = threading.Lock()


def default_decision(item: dict) -> str:
    return {"Retire": SKIP, "Redesign": "Rebuild by hand"}.get(item.get("approach"), "Migrate")


def load(run_dir: Path) -> dict:
    f = Path(run_dir) / FILE
    try:
        d = json.loads(f.read_text()) if f.exists() else {}
    except ValueError:
        d = {}
    d.setdefault("items", {})
    d.setdefault("fields", {})
    d.setdefault("history", [])
    return d


def _save(run_dir: Path, d: dict) -> None:
    f = Path(run_dir) / FILE
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(f)


def rows(run_dir: Path, analysis: dict) -> dict:
    """Items and fields merged with saved decisions (suggestion where nothing was saved yet)."""
    m = load(run_dir)
    items = []
    for it in analysis.get("items", []):
        s = m["items"].get(it["id"], {})
        items.append({
            "kind": "item", "key": it["id"], "name": it["name"], "category": it["category"], "type": it["type"],
            "object": it.get("object") or (it.get("source") or {}).get("object"), "active": it.get("active"),
            "summary": it.get("summary", ""), "suggested": it.get("rca_target", ""), "approach": it.get("approach"),
            "notes": it.get("notes") or [], "loaded_by": LOADED.get(it.get("object") or "") or LOADED_NO_SKIP.get(it.get("object") or ""),
            "skippable": (it.get("object") or "") in LOADED,
            "target": s.get("target", it.get("rca_target", "")), "decision": s.get("decision", default_decision(it)),
            "owner": s.get("owner", ""), "status": s.get("status", "Proposed"), "comment": s.get("comment", ""),
            "at": s.get("at"), "by": s.get("by"), "saved": bool(s)})
    fields = []
    for f in analysis.get("custom_fields", []):
        s = m["fields"].get(f["field"], {})
        fields.append({
            "kind": "field", "key": f["field"], "name": f["field"], "label": f.get("label", ""),
            "used_by": f.get("used_by") or [], "suggested": f.get("rca_note", ""),
            "target": s.get("target", _field_target(analysis, f["field"])), "decision": s.get("decision", "Migrate"),
            "owner": s.get("owner", ""), "status": s.get("status", "Proposed"), "comment": s.get("comment", ""),
            "at": s.get("at"), "by": s.get("by"), "saved": bool(s)})
    allr = items + fields
    summary = {"total": len(allr), "approved": sum(1 for r in allr if r["status"] == "Approved"),
               "in_review": sum(1 for r in allr if r["status"] == "In review"),
               "skipped": sum(1 for r in allr if r["decision"] == SKIP),
               "later": sum(1 for r in allr if r["decision"] == "Decide later")}
    return {"items": items, "fields": fields, "summary": summary, "history": m["history"][-50:]}


def _field_target(analysis: dict, field: str) -> str:
    """Same-name field on the Revenue Cloud object at the CPQ field's level (what the loads create)."""
    lvl = {"SBQQ__QuoteLine__c": "QuoteLineItem", "SBQQ__Quote__c": "Quote", "Product2": "Product2",
           "Order": "Order", "OrderItem": "OrderItem", "Opportunity": "Opportunity"}
    found = {}
    for obj, flds in ((analysis.get("schema") or {}).get("objects") or {}).items():
        for x in flds or []:
            if isinstance(x, dict) and x.get("name") == field:
                found[obj] = x.get("rca_object") or lvl.get(obj, obj)
    for obj in ("SBQQ__QuoteLine__c", "SBQQ__Quote__c", "Product2", "OrderItem", "Order", "Opportunity"):
        if obj in found:
            return f"{found[obj]}.{field}"
    return f"{next(iter(found.values()))}.{field}" if found else ""


def save(run_dir: Path, kind: str, updates: dict[str, dict], who: str = "") -> int:
    """updates: {key: {target, decision, owner, status, comment}}. Returns how many rows changed."""
    bucket = "items" if kind == "item" else "fields"
    n = 0
    with _LOCK:
        m = load(run_dir)
        now = datetime.now().isoformat(timespec="seconds")
        for key, u in updates.items():
            clean = {k: str(u.get(k, "") or "").strip()[:500] for k in ("target", "decision", "owner", "status", "comment")}
            if clean["decision"] not in DECISIONS:
                clean["decision"] = "Decide later"
            if clean["status"] not in STATUSES:
                clean["status"] = "Proposed"
            old = {k: v for k, v in m[bucket].get(key, {}).items() if k in clean}
            if old == clean:
                continue
            m[bucket][key] = {**clean, "at": now, "by": who}
            m["history"].append({"at": now, "by": who, "kind": kind, "key": key,
                                 "change": {k: [old.get(k), v] for k, v in clean.items() if old.get(k) != v}})
            n += 1
        m["history"] = m["history"][-2000:]
        _save(run_dir, m)
    return n


def skipped_ids(run_dir: Path) -> set[str]:
    """CPQ record ids marked "Do not migrate" whose object the loads create."""
    m = load(run_dir)
    return {k for k, v in m["items"].items() if v.get("decision") == SKIP}


def skipped_fields(run_dir: Path) -> set[str]:
    return {k for k, v in load(run_dir)["fields"].items() if v.get("decision") == SKIP}


# ------------------------------------------------------------------ Excel round trip
def write_xlsx(run_dir: Path, analysis: dict, path: Path, logo=None) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    r = rows(run_dir, analysis)
    wb = Workbook()
    head = Font(bold=True, color="FFFFFF")
    fill = PatternFill("solid", fgColor="16365C")
    edit = PatternFill("solid", fgColor="FFF8E1")
    for title, data, cols in (
            ("Configuration Items", r["items"], [("key", "Id"), ("name", "CPQ item"), ("category", "Category"),
                                                  ("type", "Type"), ("suggested", "Suggested RCA target")]),
            ("Custom Fields", r["fields"], [("key", "Field"), ("label", "Label"), ("suggested", "Suggestion")])):
        ws = wb.active if title == "Configuration Items" else wb.create_sheet(title)
        ws.title = title
        start = 1
        if logo and Path(logo).exists():
            from openpyxl.drawing.image import Image
            img = Image(str(logo))
            img.height, img.width = 40, int(40 * img.width / max(img.height, 1))
            ws.add_image(img, "A1")
            ws.row_dimensions[1].height = 34
            start = 3
        hdr = [c[1] for c in cols] + ["Approved RCA target", "Decision", "Owner", "Review status", "Comments"]
        for j, h in enumerate(hdr, 1):
            c = ws.cell(start, j, h)
            c.font, c.fill = head, fill
        for i, x in enumerate(data, start + 1):
            vals = [x.get(k, "") for k, _ in cols] + [x["target"], x["decision"], x["owner"], x["status"], x["comment"]]
            for j, v in enumerate(vals, 1):
                c = ws.cell(i, j, v)
                c.alignment = Alignment(wrap_text=True, vertical="top")
                if j > len(cols):
                    c.fill = edit
        n = len(cols)
        last = start + max(len(data), 1)
        for col, opts in ((n + 2, DECISIONS), (n + 4, STATUSES)):
            dv = DataValidation(type="list", formula1='"' + ",".join(opts) + '"', allow_blank=True)
            ws.add_data_validation(dv)
            letter = ws.cell(1, col).column_letter
            dv.add(f"{letter}{start + 1}:{letter}{last}")
        for j, w in enumerate([22, 40, 16, 18, 40][:n] + [40, 18, 18, 14, 40], 1):
            ws.column_dimensions[ws.cell(1, j).column_letter].width = w
        ws.freeze_panes = ws.cell(start + 1, 3)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def import_xlsx(run_dir: Path, file, who: str = "", analysis: dict | None = None) -> dict:
    """Reads the decision columns back from the mapping workbook (or the assessment workbook's
    Configuration Items sheet). Returns {"items": n, "fields": n, "errors": [...]}."""
    from openpyxl import load_workbook

    wb = load_workbook(file, read_only=True, data_only=True)
    out = {"items": 0, "fields": 0, "errors": []}
    if analysis is None:
        af = Path(run_dir) / "analysis.json"
        analysis = json.loads(af.read_text()) if af.exists() else {}
    cur = rows(run_dir, analysis)
    shown = {(r["kind"], r["key"]): {k: str(r[k] or "") for k in ("target", "decision", "owner", "status", "comment")}
             for r in cur["items"] + cur["fields"]}
    for title, kind, keycol in (("Configuration Items", "item", "Id"), ("Custom Fields", "field", "Field")):
        if title not in wb.sheetnames:
            continue
        rows_ = list(wb[title].iter_rows(values_only=True))
        hi = next((i for i, rw in enumerate(rows_) if rw and keycol in rw and "Decision" in rw), None)
        if hi is None:
            out["errors"].append(f"{title}: header row with '{keycol}' and 'Decision' not found")
            continue
        h = [str(c or "") for c in rows_[hi]]
        col = {name: h.index(name) for name in (keycol, "Approved RCA target", "Decision", "Owner", "Review status",
                                                "Comments") if name in h}
        ups = {}
        for rw in rows_[hi + 1:]:
            key = rw[col[keycol]] if rw and col[keycol] < len(rw) else None
            if not key:
                continue

            def g(name, rw=rw, col=col):
                i = col.get(name)
                return rw[i] if i is not None and i < len(rw) and rw[i] is not None else ""
            dec = str(g("Decision")).strip()
            if dec and dec not in DECISIONS:
                out["errors"].append(f"{title} {key}: unknown decision '{dec}'")
                continue
            if not dec and not g("Approved RCA target"):
                continue  # untouched row
            new = {"target": g("Approved RCA target"), "decision": dec or "Decide later", "owner": g("Owner"),
                   "status": g("Review status") or "Proposed", "comment": g("Comments")}
            if {k: str(v or "").strip() for k, v in new.items()} != shown.get((kind, str(key))):
                ups[str(key)] = new
        out["items" if kind == "item" else "fields"] = save(run_dir, kind, ups, who)
    return out
