"""Quote document template for Revenue Cloud, built from the CPQ quote template, its sections and the quote terms.

Writes RUN/documents/Quote_Document_Template.docx and RUN/documents/template_plan.json.

The Word file uses OmniStudio Document Generation style tokens: {{Token}} for a value, {{#Lines}} ... {{/Lines}} for
the repeating line rows and {{#Show_Term_N}} ... {{/Show_Term_N}} around a term that CPQ prints only when its
conditions are met. The token names are the JSON keys the document's data mapper must produce; template_plan.json
lists each one with the Revenue Cloud field it comes from (and, for conditional terms, the condition), so the data
mapper can be set up from it. Upload the file in the Document Template Designer and check it there.
"""
from __future__ import annotations

import html
import json
import re
from pathlib import Path

# token -> (Revenue Cloud source, description)
HEADER_TOKENS = {
    "QuoteNumber": ("Quote.QuoteNumber", "Quote number"),
    "QuoteName": ("Quote.Name", "Quote name"),
    "AccountName": ("Quote.Account.Name", "Customer"),
    "ContactName": ("Quote.Contact.Name", "Customer contact"),
    "OwnerName": ("Quote.Owner.Name", "Prepared by"),
    "CreatedDate": ("Quote.CreatedDate", "Quote date"),
    "ExpirationDate": ("Quote.ExpirationDate", "Valid until"),
    "Subtotal": ("Quote.Subtotal", "Subtotal"),
    "TotalDiscount": ("Quote.Discount", "Discount"),
    "GrandTotal": ("Quote.GrandTotal", "Total"),
}
LINE_TOKENS = {
    "Lines": ("Quote.QuoteLineItems", "Repeating: one row per quote line"),
    "ProductName": ("QuoteLineItem.Product2.Name", "Product"),
    "ProductCode": ("QuoteLineItem.Product2.ProductCode", "Code"),
    "Quantity": ("QuoteLineItem.Quantity", "Quantity"),
    "StartDate": ("QuoteLineItem.StartDate", "Start"),
    "EndDate": ("QuoteLineItem.EndDate", "End"),
    "UnitPrice": ("QuoteLineItem.UnitPrice", "Unit price"),
    "LineDiscount": ("QuoteLineItem.Discount", "Discount (%)"),
    "LineTotal": ("QuoteLineItem.TotalPrice", "Total"),
}
# CPQ quote / line fields in HTML merge fields -> token
CPQ_MERGE = {"Name": "QuoteNumber", "SBQQ__Account__c": "AccountName", "SBQQ__PrimaryContact__c": "ContactName",
             "SBQQ__SalesRep__c": "OwnerName", "SBQQ__ExpirationDate__c": "ExpirationDate",
             "SBQQ__NetAmount__c": "GrandTotal", "SBQQ__ListAmount__c": "Subtotal"}


def _text(markup: str | None) -> list[str]:
    """HTML to paragraphs (keeps paragraph, line break and list item boundaries)."""
    s = markup or ""
    s = re.sub(r"(?i)<\s*(br|/p|/div|/li|/h\d)\s*/?>", "\n", s)
    s = re.sub(r"(?i)<\s*li[^>]*>", "\u2022 ", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return [re.sub(r"[ \t]+", " ", p).strip() for p in s.split("\n") if p.strip()]


def _merge_fields(paras: list[str], tokens: dict, unknown: set) -> list[str]:
    """CPQ merge fields {!SBQQ__Quote__c.Field} -> {{Token}}."""
    def sub(m):
        field = m.group(1).split(".")[-1]
        tok = CPQ_MERGE.get(field)
        if not tok:
            tok = re.sub(r"\W", "", field.replace("SBQQ__", "").replace("__c", ""))
            unknown.add(field)
            tokens.setdefault(tok, (f"Quote.{field} (map to the Revenue Cloud field)", f"From CPQ merge field {field}"))
        return "{{" + tok + "}}"
    return [re.sub(r"\{!([\w.]+)\}", sub, p) for p in paras]


def plan(ds) -> dict:
    from .explain import _condition_text

    templates = ds.get("SBQQ__QuoteTemplate__c")
    tpl = next((t for t in templates if t.get("SBQQ__Default__c")), templates[0] if templates else None)
    contents = {c["Id"]: c for c in ds.get("SBQQ__TemplateContent__c")}
    sections = sorted((s for s in ds.get("SBQQ__TemplateSection__c") if tpl and s.get("SBQQ__Template__c") == tpl["Id"]),
                      key=lambda s: (s.get("SBQQ__DisplayOrder__c") is None, s.get("SBQQ__DisplayOrder__c") or 0))
    tokens = {**HEADER_TOKENS, **LINE_TOKENS}
    unknown: set = set()
    terms = []
    for t in ds.get("SBQQ__QuoteTerm__c"):
        if t.get("SBQQ__Quote__c"):
            continue  # an edited copy on one quote, not configuration
        status = t.get("SBQQ__Status__c")
        if t.get("SBQQ__Active__c") is False or (status and status not in ("Approved", "Active")):
            continue
        conds = ds.children("SBQQ__TermCondition__c", "SBQQ__QuoteTerm__c", t["Id"], sort="SBQQ__Index__c")
        texts = [_condition_text(ds, "Quote", c.get("SBQQ__TestedField__c"), c.get("SBQQ__TestedVariable__c"),
                                 c.get("SBQQ__Operator__c"), c.get("SBQQ__Value__c"))[0] for c in conds]
        terms.append({"id": t["Id"], "name": t.get("Name"), "order": t.get("SBQQ__PrintOrder__c"),
                      "paragraphs": _merge_fields(_text(t.get("SBQQ__Body__c")), tokens, unknown),
                      "conditions": texts, "logic": t.get("SBQQ__ConditionsMet__c") or ("All" if texts else ""),
                      "locked": bool(t.get("SBQQ__Locked__c"))})
    terms.sort(key=lambda x: (x["order"] is None, x["order"] or 0))
    for n, t in enumerate(terms, 1):
        if t["conditions"]:
            t["show_token"] = f"Show_Term_{n}"
            joiner = " or " if str(t["logic"]).lower() == "any" else " and "
            tokens[t["show_token"]] = ("true when " + joiner.join(t["conditions"]),
                                       f"Conditional term {t['name']}: compute in the data mapper")
    secs = []
    for s in sections:
        c = contents.get(s.get("SBQQ__Content__c")) or {}
        typ = c.get("SBQQ__Type__c") or "HTML"
        secs.append({"name": s.get("Name") or c.get("Name"), "type": typ,
                     "paragraphs": _merge_fields(_text(c.get("SBQQ__Markup__c")), tokens, unknown)
                     if typ == "HTML" else []})
    if not secs:  # no CPQ sections: the usual proposal layout
        secs = [{"name": "Quote", "type": "Template Top", "paragraphs": []},
                {"name": "Line Items", "type": "Line Items", "paragraphs": []},
                {"name": "Terms & Conditions", "type": "Quote Terms", "paragraphs": []}]
    if not any(s["type"] == "Quote Terms" for s in secs) and terms:
        secs.append({"name": "Terms & Conditions", "type": "Quote Terms", "paragraphs": []})
    notes = []
    if not tpl:
        notes.append("No CPQ quote template was found: the standard proposal layout is used.")
    elif not sections:
        notes.append(f"CPQ template '{tpl.get('Name')}' has no sections: the standard proposal layout is used.")
    for s in secs:
        if s["type"] == "HTML" and not s["paragraphs"]:
            notes.append(f"Section '{s['name']}': its HTML content was not extracted; copy the text in by hand.")
        if s["type"] not in ("HTML", "Line Items", "Quote Terms", "Template Top"):
            notes.append(f"Section '{s['name']}' ({s['type']}): no automatic equivalent; rebuild it in the designer.")
    if unknown:
        notes.append("CPQ merge fields to map to Revenue Cloud fields: " + ", ".join(sorted(unknown)))
    if any(t["conditions"] for t in terms):
        notes.append("Conditional terms are wrapped in Show_Term_N sections: the data mapper must set each one to "
                     "true when the CPQ conditions (listed in the token table) are met.")
    return {"template": tpl.get("Name") if tpl else None, "sections": secs, "terms": terms,
            "tokens": [{"token": k, "source": v[0], "what": v[1]} for k, v in tokens.items()], "notes": notes}


def write(ds, run_dir: Path, logo=None) -> dict:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt, RGBColor

    from .report.branding import COMPANY, NAVY, logo_path

    p = plan(ds)
    out = Path(run_dir) / "documents"
    out.mkdir(parents=True, exist_ok=True)
    doc = Document()
    st = doc.styles["Normal"]
    st.font.name, st.font.size = "Calibri", Pt(10)
    sec = doc.sections[0]
    sec.left_margin = sec.right_margin = Cm(2)
    lg = logo_path(logo, warn=True)
    hp = sec.header.paragraphs[0]
    if lg:
        hp.add_run().add_picture(str(lg), height=Cm(1))
    hp.add_run("    Quote {{QuoteNumber}}").bold = True
    fp = sec.footer.paragraphs[0]
    fp.text = "Quote {{QuoteNumber}} \u00b7 valid until {{ExpirationDate}}"
    fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    navy = RGBColor.from_string(NAVY.lstrip("#")) if isinstance(NAVY, str) else NAVY

    def heading(text):
        h = doc.add_heading(text, level=1)
        for r in h.runs:
            r.font.color.rgb = navy

    for s in p["sections"]:
        if s["type"] == "Template Top":
            t = doc.add_heading("Quote {{QuoteNumber}}", level=0)
            for r in t.runs:
                r.font.color.rgb = navy
            tbl = doc.add_table(rows=0, cols=2)
            for label, tok in (("Customer", "AccountName"), ("Contact", "ContactName"), ("Prepared by", "OwnerName"),
                               ("Quote date", "CreatedDate"), ("Valid until", "ExpirationDate")):
                row = tbl.add_row().cells
                row[0].text, row[1].text = label, "{{" + tok + "}}"
                row[0].paragraphs[0].runs[0].bold = True
        elif s["type"] == "HTML":
            heading(s["name"])
            for para in s["paragraphs"] or ["[Copy the text of this CPQ section here]"]:
                doc.add_paragraph(para)
        elif s["type"] == "Line Items":
            heading(s["name"] if s["name"] != "Line Items" else "Products and services")
            cols = [("Product", "ProductName"), ("Code", "ProductCode"), ("Qty", "Quantity"), ("Start", "StartDate"),
                    ("End", "EndDate"), ("Unit price", "UnitPrice"), ("Disc. %", "LineDiscount"),
                    ("Total", "LineTotal")]
            tbl = doc.add_table(rows=2, cols=len(cols))
            tbl.style = "Light Grid Accent 1"
            for i, (label, tok) in enumerate(cols):
                tbl.rows[0].cells[i].text = label
                tbl.rows[1].cells[i].text = ("{{#Lines}}" if i == 0 else "") + "{{" + tok + "}}" + (
                    "{{/Lines}}" if i == len(cols) - 1 else "")
            tot = doc.add_table(rows=3, cols=2)
            for i, (label, tok) in enumerate((("Subtotal", "Subtotal"), ("Discount", "TotalDiscount"),
                                              ("Total", "GrandTotal"))):
                tot.rows[i].cells[0].text, tot.rows[i].cells[1].text = label, "{{" + tok + "}}"
                tot.rows[i].cells[1].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT
            tot.rows[2].cells[0].paragraphs[0].runs[0].bold = True
        elif s["type"] == "Quote Terms":
            heading(s["name"])
            for n, t in enumerate(p["terms"], 1):
                if t.get("show_token"):
                    doc.add_paragraph("{{#" + t["show_token"] + "}}")
                for i, para in enumerate(t["paragraphs"] or [""]):
                    doc.add_paragraph(f"{n}. {para}" if i == 0 else para)
                if t.get("show_token"):
                    doc.add_paragraph("{{/" + t["show_token"] + "}}")
            if not p["terms"]:
                doc.add_paragraph("[No active quote terms in CPQ]")
        else:
            heading(s["name"])
            doc.add_paragraph(f"[CPQ section type '{s['type']}': rebuild in the Document Template Designer]")
    doc.core_properties.author = COMPANY
    doc.core_properties.title = "Quote document template (migrated from CPQ)"
    path = out / "Quote_Document_Template.docx"
    doc.save(path)
    (out / "template_plan.json").write_text(json.dumps(p, indent=1))
    return {**p, "file": str(path.relative_to(run_dir))}
