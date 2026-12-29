"""Business-readable CPQ Configuration Document (.docx)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from docx import Document
from docx.enum.section import WD_ORIENT  # noqa: F401
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from ..catalog import BY_NAME, CATEGORY_ORDER
from .branding import BLUE, COMPANY, GREY, LIGHT, NAVY, logo_path

APPROACH_HELP = {
    "Direct": "maps to an RCA equivalent with little change",
    "Adapt": "has an RCA equivalent but needs restructuring",
    "Redesign": "no direct equivalent; needs a new RCA design",
    "Retire": "inactive or unused; confirm and leave out of scope",
}
SEV_COLOR = {"High": "C0392B", "Medium": "D68910", "Low": "5B6573"}


def _rgb(h):
    return RGBColor.from_string(h)


def _shade(cell, hex_color):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color)
    tcPr.append(shd)


def _cell_margins(table, top=60, bottom=60, left=100, right=100):
    tblPr = table._tbl.tblPr
    mar = OxmlElement("w:tblCellMar")
    for k, v in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        e = OxmlElement(f"w:{k}")
        e.set(qn("w:w"), str(v))
        e.set(qn("w:type"), "dxa")
        mar.append(e)
    tblPr.append(mar)


def _table(doc, headers, rows, widths=None, font=9):
    t = doc.add_table(rows=1, cols=len(headers))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    _cell_margins(t)
    for i, h in enumerate(headers):
        c = t.rows[0].cells[i]
        c.text = ""
        run = c.paragraphs[0].add_run(h)
        run.bold = True
        run.font.size = Pt(font)
        run.font.color.rgb = _rgb("FFFFFF")
        _shade(c, NAVY)
    for ri, row in enumerate(rows):
        r = t.add_row()
        # Keep each row on one page (otherwise a row's bottom edge can spill onto the next page).
        r._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
        cells = r.cells
        for i, v in enumerate(row):
            cells[i].text = ""
            p = cells[i].paragraphs[0]
            if isinstance(v, list):  # [(text, bold), ...] runs, e.g. bold title + detail
                for text, bold in v:
                    run = p.add_run(text)
                    run.bold = bold
                    run.font.size = Pt(font)
            elif isinstance(v, tuple):  # (text, color, bold)
                run = p.add_run(str(v[0]))
                run.font.color.rgb = _rgb(v[1])
                run.bold = v[2] if len(v) > 2 else False
            else:
                run = p.add_run("" if v is None else str(v))
            run.font.size = Pt(font)
            if ri % 2:
                _shade(cells[i], "F5F8FB")
    # Repeat the header row when a table continues on the next page.
    t.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    if widths:
        t.autofit = False
        grid = t._tbl.tblGrid
        for i, gc in enumerate(grid.findall(qn("w:gridCol"))):
            if i < len(widths):
                gc.set(qn("w:w"), str(int(widths[i] * 567)))
        for row in t.rows:
            for i, w in enumerate(widths):
                row.cells[i].width = Cm(w)
    doc.add_paragraph()
    return t


def _environment(org: dict) -> str:
    if org.get("is_sandbox"):
        return "Sandbox"
    edition = org.get("edition") or ""
    if "developer" in edition.lower():
        return "Developer Edition (not production)"
    if org.get("is_sandbox") is False:
        return f"Production ({edition})" if edition else "Production"
    return "-"


def _field_page(paragraph):
    run = paragraph.add_run()
    for tag, text in (("begin", None), (None, "PAGE"), ("end", None)):
        if tag:
            el = OxmlElement("w:fldChar")
            el.set(qn("w:fldCharType"), tag)
        else:
            el = OxmlElement("w:instrText")
            el.set(qn("xml:space"), "preserve")
            el.text = text
        run._r.append(el)
    run.font.size = Pt(8)


def _styles(doc):
    st = doc.styles
    st["Normal"].font.name = "Calibri"
    st["Normal"].font.size = Pt(10)
    st["Normal"].paragraph_format.space_after = Pt(4)
    for name, size, color in (("Title", 26, NAVY), ("Heading 1", 16, NAVY), ("Heading 2", 13, NAVY),
                              ("Heading 3", 11, BLUE)):
        s = st[name]
        s.font.name = "Calibri"
        s.font.size = Pt(size)
        s.font.color.rgb = _rgb(color)
        s.font.bold = True
        s.element.rPr.rFonts.set(qn("w:asciiTheme"), "")  # let Calibri win over theme
    st["Heading 3"].paragraph_format.space_before = Pt(10)


def _label_para(doc, label, text, italic=False):
    p = doc.add_paragraph()
    r = p.add_run(f"{label}: ")
    r.bold = True
    r.font.color.rgb = _rgb(NAVY)
    r2 = p.add_run(text)
    r2.italic = italic
    p.paragraph_format.space_after = Pt(2)
    return p


def _bullets(doc, lines, size=9.5):
    for line in lines:
        nested = line.startswith("    - ")
        p = doc.add_paragraph(style="List Bullet 2" if nested else "List Bullet")
        r = p.add_run(line.strip()[2:] if nested else line.strip())
        r.font.size = Pt(size)
        p.paragraph_format.space_after = Pt(0)


def _example_box(doc, text):
    t = doc.add_table(rows=1, cols=1)
    _cell_margins(t, 80, 80, 140, 140)
    c = t.rows[0].cells[0]
    _shade(c, LIGHT)
    c.text = ""
    r = c.paragraphs[0].add_run(text)
    r.italic = True
    r.font.size = Pt(9.5)
    r.font.color.rgb = _rgb("1F2D3D")


def _item_block(doc, it):
    doc.add_heading(it["name"], level=3)
    meta = doc.add_paragraph()
    status = "Active" if it["active"] else "Inactive"
    for i, (txt, color) in enumerate(((it["type"], GREY), (status, GREY),
                                      (f"Approach: {it['approach']}", BLUE),
                                      (f"Suggested RCA target: {it['rca_target']}", GREY))):
        if i:
            meta.add_run("  |  ").font.color.rgb = _rgb("B0B8C1")
        r = meta.add_run(txt)
        r.font.size = Pt(8.5)
        r.font.color.rgb = _rgb(color)
    _label_para(doc, "Purpose", it["summary"])
    if it["when"]:
        _label_para(doc, "When it runs", it["when"])
    if it["applies_to"]:
        _label_para(doc, "Applies to", ", ".join(it["applies_to"]))
    if it["conditions"]:
        _label_para(doc, "Conditions", it["logic"] or "")
        _bullets(doc, it["conditions"])
    if it["actions"]:
        _label_para(doc, "What it does", "")
        _bullets(doc, it["actions"])
    if it["details"]:
        _label_para(doc, "Details", "")
        _bullets(doc, it["details"][:40])
        if len(it["details"]) > 40:
            _bullets(doc, [f"... {len(it['details']) - 40} more (see Excel inventory)"])
    if it["example"]:
        _example_box(doc, it["example"])
    deps = [f"{d['name']} ({d['relation']})" for d in it["dependencies"]]
    if deps:
        _label_para(doc, "Depends on", "; ".join(deps[:15]) + (" ..." if len(deps) > 15 else ""))
    if it["notes"]:
        _label_para(doc, "Migration notes", "")
        _bullets(doc, it["notes"])
    src = doc.add_paragraph()
    r = src.add_run(f"Source: {it['source']['object']} {it['source']['id']}"
                    + (f" (+{len(it['source']['children'])} child records)" if it["source"]["children"] else ""))
    r.font.size = Pt(7.5)
    r.font.color.rgb = _rgb("8A95A3")


def _readiness_section(doc, rd: dict, load: dict | None = None) -> None:
    from ..transactions import DECISION_TEXT, QUOTE_TEXT

    s, rec = rd["summary"], rd["recommendation"]
    doc.add_page_break()
    doc.add_heading("3. Cut-over readiness: contracts and open quotes", level=1)
    as_of = rd.get("as_of", "")
    doc.add_paragraph(
        f"Live business in CPQ as of {as_of}. Revenue Cloud can only amend, renew and cancel assets that were "
        "created by activating an order, so each active contract is rebuilt as one activated order from "
        "today's position (amendments collapsed), and billing is brought forward with a catch-up run. "
        "Open quotes are closed before a quote freeze or recreated so they are repriced.")
    for w in rd.get("warnings") or []:
        doc.add_paragraph(f"Note: {w}")
    p = doc.add_paragraph()
    r = p.add_run(f"Recommended cut-over: option {rec['option']} - {rec['title']}")
    r.bold = True
    r.font.color.rgb = _rgb(NAVY)
    for w in rec["why"]:
        doc.add_paragraph(w, style="List Bullet")
    money = f"{s['net_value']:,.2f}" + (f" {s['currencies'][0]}" if len(s["currencies"]) == 1 else "")
    doc.add_paragraph(f"{s['contracts']:,} active contract(s), {s['subscriptions']:,} active subscription record(s) "
                      f"collapsed to {s['lines']:,} line(s), net value {money}; {s['assets']:,} owned asset(s).")

    doc.add_heading("Decision per contract", level=2)
    _table(doc, ["Decision", "Contracts", "What happens"],
           [(d, n, DECISION_TEXT[d]) for d, n in s["by_decision"].items() if n], widths=[4.2, 2, 10.8])
    attention = [c for c in rd["contracts"] if c["decision"] != "Migrate automatically"]
    if attention:
        doc.add_heading("Contracts that need attention", level=2)
        _table(doc, ["Contract", "Account", "Ends", "Lines", "Net value", "Decision", "Why"],
               [(c["number"], c["account"], c["end"] or "Evergreen", c["lines"], f"{c['net_value']:,.0f}",
                 c["decision"], "; ".join(c["reasons"])) for c in attention[:60]],
               widths=[2.2, 3, 2, 1.2, 2, 2.8, 5.3], font=8)
        if len(attention) > 60:
            doc.add_paragraph(f"First 60 of {len(attention)}; the full list is in the Excel workbook.")

    if s["quotes"]:
        doc.add_heading("Open quotes", level=2)
        _table(doc, ["Action", "Quotes", "Meaning"],
               [(a, n, QUOTE_TEXT[a]) for a, n in s["by_action"].items() if n], widths=[5, 1.8, 10.2])
        todo = [q for q in rd["quotes"] if not q["action"].startswith("Archive")]
        if todo:
            _table(doc, ["Quote", "Account", "Type", "Status", "Lines", "Expires", "Action", "Notes"],
                   [(q["name"], q["account"], q["type"], q["status"], q["lines"], q["expires"], q["action"],
                     "; ".join(q["notes"])) for q in todo[:60]],
                   widths=[2, 2.8, 1.8, 1.8, 1.1, 2, 3, 3], font=8)

    if load:
        ls = load["summary"]
        doc.add_heading("Load files (dry run)", level=2)
        doc.add_paragraph(
            f"{ls['orders']} order(s) with {ls['order_lines']} line(s) and {ls['quotes']} quote(s) are ready as "
            "Revenue Cloud Place Sales Transaction request bodies in the load folder, checked against the Revenue "
            f"Cloud schema. {ls['lookups']} value(s) only the target org knows (price book entries, selling models, "
            "price book) are listed in lookups.csv. Nothing has been loaded.")
        _table(doc, ["Status", "Files", "Meaning"],
               [(k, v, {"ready": "Can be loaded once the lookups are filled in",
                        "review": "Load after the flagged points are agreed",
                        "standby": "Load only if the quote is still open at cut-over",
                        "blocked": "Fails the dry check: fix before loading"}[k])
                for k, v in ls["by_status"].items() if v], widths=[2.5, 1.8, 12.7])
        if load.get("manual"):
            doc.add_paragraph("Manual steps after the orders are activated:")
            for x in load["manual"]:
                doc.add_paragraph(f"{x['source']}: {x['step']}", style="List Bullet")


def write_configuration_document(result: dict, path: str | Path, logo=None) -> Path:
    path = Path(path)
    s, items = result["summary"], result["items"]
    logo = logo_path(logo, warn=True)
    org = s.get("org", {})
    doc = Document()
    _styles(doc)
    sec = doc.sections[0]
    sec.left_margin = sec.right_margin = Cm(2)
    sec.top_margin, sec.bottom_margin = Cm(2.2), Cm(2)
    sec.different_first_page_header_footer = True

    # header / footer (pages 2+)
    hp = sec.header.paragraphs[0]
    if logo:
        hp.add_run().add_picture(str(logo), height=Cm(0.75))
    hr = hp.add_run("\tCPQ Configuration Document")
    hr.font.size = Pt(8)
    hr.font.color.rgb = _rgb(GREY)
    fp = sec.footer.paragraphs[0]
    fr = fp.add_run(f"{COMPANY}  |  CPQ to RCA Migration  |  {org.get('org_name', '')}  |  Page ")
    fr.font.size = Pt(8)
    fr.font.color.rgb = _rgb(GREY)
    _field_page(fp)

    # ------------------------------------------------------------ cover page
    if logo:
        p = doc.add_paragraph()
        p.add_run().add_picture(str(logo), width=Cm(7))
    for _ in range(5):
        doc.add_paragraph()
    doc.add_paragraph("CPQ Configuration Document", style="Title")
    p = doc.add_paragraph()
    r = p.add_run("Phase 1 - Extract and explain  |  Salesforce CPQ to Revenue Cloud Advanced")
    r.font.size = Pt(12)
    r.font.color.rgb = _rgb(BLUE)
    doc.add_paragraph()
    extracted = s.get("extracted_at") or ""
    try:
        extracted = datetime.fromisoformat(extracted).strftime("%d %B %Y, %H:%M UTC")
    except ValueError:
        pass
    for k, v in (("Organisation", org.get("org_name", "-")), ("Org ID", org.get("org_id", "-")),
                 ("Environment", _environment(org)),
                 ("CPQ package", ", ".join(f"{p['name']} {p['version']}" for p in org.get("packages", [])) or "-"),
                 ("Currencies", ", ".join(s.get("currencies") or []) or "Single currency"),
                 ("Extracted", extracted), ("Prepared by", COMPANY)):
        _label_para(doc, k, str(v))
    doc.add_page_break()

    # ------------------------------------------------------ executive summary
    doc.add_heading("1. Executive summary", level=1)
    doc.add_paragraph(
        f"This document explains the Salesforce CPQ configuration extracted from {org.get('org_name', 'the source org')}. "
        f"It covers {s['items']} configuration items built from {s['total_records']:,} CPQ records, and shows "
        "what each one does, when it runs, a business example, and a suggested migration approach. Use it with the "
        "Excel inventory to agree Phase 2 mappings. RCA targets are suggestions to confirm during mapping.")
    _table(doc, ["Measure", "Value"], [
        ("Overall migration complexity", (s["complexity_rating"], {"High": "C0392B", "Medium": "D68910", "Low": "1E8449"}[s["complexity_rating"]], True)),
        ("Configuration items explained", s["items"]),
        *([("Standard CPQ buttons excluded (retired)", s["standard_actions_excluded"])]
          if s.get("standard_actions_excluded") else []),
        *([("Active contracts / open quotes to act on",
            f"{result['transactions']['summary']['contracts']:,} / "
            f"{result['transactions']['summary']['quotes_to_recreate']:,}"),
           ("Recommended cut-over", f"Option {result['transactions']['recommendation']['option']}: "
                                    f"{result['transactions']['recommendation']['title']}")]
          if result.get("transactions") else []),
        ("Products (active / total)", f"{s['active_products']} / {s['products']}"),
        ("CPQ configuration records extracted", f"{s['total_records']:,}"),
        ("Indicative configuration effort", f"{s['effort_days']} person-days ({s['effort_hours']} h)"),
        ("Findings (high / medium / low)", f"{s['findings'].get('High', 0)} / {s['findings'].get('Medium', 0)} / {s['findings'].get('Low', 0)}"),
    ], widths=[8, 9])

    doc.add_heading("Migration approach by area", level=2)
    rows = [(cat, d["items"], d["Direct"], d["Adapt"], d["Redesign"], d["Retire"], f"{d['hours']:.0f}")
            for cat, d in s["by_category"].items()]
    ba = s["by_approach"]
    rows.append((("Total", NAVY, True), s["items"], ba["Direct"], ba["Adapt"], ba["Redesign"], ba["Retire"],
                 f"{s['effort_hours']:.0f}"))
    _table(doc, ["Area", "Items", "Direct", "Adapt", "Redesign", "Retire", "Effort (h)"], rows,
           widths=[4.5, 1.8, 1.8, 1.8, 2, 1.8, 2.3])
    for k, v in APPROACH_HELP.items():
        p = doc.add_paragraph()
        r = p.add_run(f"{k}: ")
        r.bold = True
        r.font.size = Pt(8.5)
        p.add_run(v).font.size = Pt(8.5)
        p.paragraph_format.space_after = Pt(0)
    p = doc.add_paragraph()
    r = p.add_run("Effort covers configuration rebuild only and excludes data migration, testing, "
                  "integration and project management. Calibrate the rates after the first migration.")
    r.italic = True
    r.font.size = Pt(8.5)

    tx = {k: v for k, v in (s.get("transactions") or {}).items() if v}
    if tx:
        doc.add_heading("Transactional data in scope for cut-over planning", level=2)
        segs = s.get("transaction_segments") or {}

        def _subset(k):
            parts = [f"{v:,} {lbl.replace('_', ' ')}" for lbl, v in (segs.get(k) or {}).items() if v is not None]
            return ", ".join(parts) or "-"

        _table(doc, ["Object", "Records", "Of which", "Suggested RCA target"],
               [(BY_NAME[k].label, f"{v:,}", _subset(k), BY_NAME[k].rca_target) for k, v in tx.items()],
               widths=[3.5, 2.2, 3.8, 7.5])

    # --------------------------------------------------------------- findings
    doc.add_heading("2. Key findings", level=1)
    if result["findings"]:
        _table(doc, ["Severity", "Area", "Finding", "Recommended action"],
               [((f["severity"], SEV_COLOR[f["severity"]], True), f["area"],
                 [(f["title"], True)] + ([("\n" + f["detail"], False)] if f["detail"] else []), f["action"])
                for f in result["findings"]], widths=[1.8, 2.8, 7.6, 4.8], font=8.5)
    else:
        doc.add_paragraph("No issues detected.")

    # ---------------------------------------------------- cut-over readiness
    n = 3
    rd = result.get("transactions")
    if rd:
        _readiness_section(doc, rd, result.get("load"))
        n = 4

    # ----------------------------------------------------- config by category
    for cat in CATEGORY_ORDER:
        cat_items = [it for it in items if it["category"] == cat]
        if not cat_items:
            continue
        doc.add_page_break()
        doc.add_heading(f"{n}. {cat}", level=1)
        n += 1
        _table(doc, ["Item", "Type", "Status", "Approach"],
               [(it["name"], it["type"], "Active" if it["active"] else "Inactive", it["approach"])
                for it in cat_items], widths=[7, 5, 2, 3], font=8.5)
        for it in cat_items:
            _item_block(doc, it)

    # -------------------------------------------------------------- appendices
    doc.add_page_break()
    doc.add_heading("Appendix A. Custom fields referenced by CPQ logic", level=1)
    doc.add_paragraph("These fields must exist in RCA (on Quote / Quote Line Item or via the context definition) "
                      "for migrated rules to work.")
    if result["custom_fields"]:
        _table(doc, ["Field", "Used by"], [(f["field"], ", ".join(f["used_by"])) for f in result["custom_fields"]],
               widths=[5.5, 11.5], font=8.5)
    schema = result.get("schema") or {}
    if schema.get("objects"):
        doc.add_heading("Appendix B. Custom fields on quote, product and order objects", level=1)
        doc.add_paragraph("Custom fields found on each object. Fields on CPQ quote objects must be recreated on the "
                          "RCA object shown. Twin fields are copied automatically by CPQ; RCA has no such sync.")
        _table(doc, ["Object", "RCA object", "Custom fields", "Used by CPQ logic", "Twin fields"],
               [(BY_NAME[o].label if o in BY_NAME else o, fs[0]["rca_object"] if fs else o, len(fs),
                 sum(1 for f in fs if f["used_by"]), sum(1 for f in fs if f["twins"]))
                for o, fs in schema["objects"].items()], widths=[4, 4, 3, 3, 3], font=8.5)
        if schema.get("twins"):
            doc.add_heading("Twin fields", level=2)
            _table(doc, ["Field", "Copied from", "Copied to", "Types"],
                   [(t["field"], t["from"], t["to"],
                     t["from_type"] if t["type_match"] else f"{t['from_type']} -> {t['to_type']} (mismatch)")
                    for t in schema["twins"]], widths=[4.5, 4, 4.5, 4], font=8.5)
    letters = iter("BCDEFG" if schema.get("objects") else "CDEFG")
    if schema.get("objects"):
        next(letters)
    rca = result.get("rca_fields") or {}
    if rca.get("rows"):
        src = rca.get("source") or {}
        doc.add_page_break()
        doc.add_heading(f"Appendix {next(letters)}. RCA target fields: what is required", level=1)
        doc.add_paragraph(
            "For each RCA object the CPQ data moves to: the fields Revenue Cloud requires, the fields this migration "
            "recommends setting, and where each value comes from in CPQ. Set once = cannot be changed after the "
            "record is created. Required and set-once flags come from the Revenue Cloud "
            f"{src.get('release_label') or ''} (API {src.get('api_version') or '?'}) schema published by Salesforce "
            "Labs (Revenue Cloud Foundations).")
        if rca.get("selling_models"):
            doc.add_heading("Product Selling Models to create", level=2)
            _table(doc, ["Selling model", "Type", "Pricing term", "Products"],
                   [(m["name"], m["selling_model_type"],
                     f"{m['pricing_term']} {m['pricing_term_unit']}" if m["pricing_term"] else "-",
                     f"{m['count']}: " + ", ".join(m["products"][:12]) + (" ..." if m["count"] > 12 else ""))
                    for m in rca["selling_models"]], widths=[3.5, 2.8, 2.7, 8], font=8.5)
        key = [r for r in rca["rows"] if r["importance"] != "Optional"]
        doc.add_heading("Required and recommended fields", level=2)
        _table(doc, ["CPQ object -> RCA object", "RCA field", "Importance", "CPQ source / how to fill", "Blank"],
               [(f"{BY_NAME[r['cpq_object']].label if r['cpq_object'] in BY_NAME else r['cpq_object']} -> "
                 f"{r['rca_object']}", r["field"], r["importance"],
                 (r["source"] + (" - " if r["source"] and r["note"] else "") + r["note"]) or "-",
                 "" if r["missing"] is None else str(r["missing"]))
                for r in key], widths=[4, 3.6, 2.4, 6, 1.2], font=7.5)
        if rca.get("standard_overlaps"):
            doc.add_heading("Custom fields that match a standard RCA field", level=2)
            _table(doc, ["Custom field", "Standard RCA field", "Types"],
                   [(f"{o['object']}.{o['field']}", f"{o['rca_object']}.{o['standard_field']}",
                     f"{o['custom_type']} / {o['standard_type']}") for o in rca["standard_overlaps"]],
                   widths=[6, 6, 5], font=8.5)
    doc.add_heading(f"Appendix {next(letters)}. Extracted record inventory", level=1)
    _table(doc, ["CPQ object", "API name", "Records", "Suggested RCA target"],
           [(BY_NAME[o].label if o in BY_NAME else o, o, c, BY_NAME[o].rca_target if o in BY_NAME else "")
            for o, c in s["record_counts"].items()], widths=[3.8, 5, 1.7, 6.5], font=8)
    doc.save(path)
    return path
