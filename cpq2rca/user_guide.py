"""The step-by-step user guide: one source for the in-app Guide page and the Word guide (company logo in the header).

Each part has steps a person follows in order. "anchor" ties a Migration steps step to its part, so every step on that
page links to how to do it. Screenshots live in web/static/guide/ (taken from the synthetic sample org).
"""
from __future__ import annotations

from pathlib import Path

IMAGES = Path(__file__).parent / "web" / "static" / "guide"

PARTS = [
    {"id": "start", "title": "Part 1. Start the app (Windows)", "intro": "Do this once per day you work. The first start "
     "installs the app and takes a few minutes; after that it takes seconds.", "steps": [
        "Open PowerShell (Start menu, type PowerShell, press Enter).",
        "Go to the tool's folder: type `cd $HOME\\cpq2rca` and press Enter.",
        "Get the newest version: type `git pull` and press Enter.",
        "Start the app: type `.\\start-app.cmd` and press Enter. Your browser opens http://127.0.0.1:8080 by itself.",
        "Keep the PowerShell window open while you work. Closing it stops the app.",
     ], "tips": ["Install the Salesforce CLI (sf) once so that 'Log in with Salesforce' works. Without it, connect by "
                 "pasting an SFDX auth URL instead.",
                 "Messages about Device Guard: the start script already avoids the blocked programs. If it stops, send "
                 "the last lines of the PowerShell window."]},
    {"id": "connect", "anchor": "connect", "title": "Part 2. Connect your two orgs", "image": "orgs.png",
     "intro": "The CPQ org is the one you migrate from (the tool only reads it). The Revenue Cloud org is the one you "
              "migrate to. Use sandboxes for rehearsals.", "steps": [
        "Click Connect orgs (top right).",
        "In the CPQ org box, choose Sandbox (or Production / Developer, or My Domain and type the domain), then click "
        "Log in. Log in on the Salesforce page that opens, then come back to the app.",
        "Wait until the box shows ready with green ticks. A red cross says what is missing (usually a permission).",
        "Do the same in the Revenue Cloud org box.",
        "If both boxes say ready, the Start a rehearsal button at the bottom unlocks.",
     ], "tips": ["Never paste an SFDX auth URL into chat or email: it is a password. Paste it only into the app.",
                 "If the two boxes show the same org, the app warns you: connect the right one with Connect a "
                 "different org."]},
    {"id": "run", "title": "Part 3. Start a rehearsal (extract the CPQ org)", "intro": "This reads the whole CPQ "
     "configuration and explains it. It changes nothing in either org.", "steps": [
        "On Connect orgs, type a name in Start a rehearsal (for example rehearsal-2), then click Extract CPQ and start.",
        "Wait. The page shows progress; a small org takes a few minutes.",
        "When it finishes, the app opens Migration steps for this run. Everything from here is on that page.",
     ], "tips": ["Start a new rehearsal whenever the CPQ org changed, or after updating the tool (`git pull`): a fresh "
                 "extract uses the newest translations."]},
    {"id": "steps", "title": "Part 4. Use the Migration steps page", "image": "steps.png",
     "intro": "This page is your checklist. Work from top to bottom.", "steps": [
        "Read the DO THIS NEXT box at the top: it names the one step to do now and has its buttons.",
        "Phase 1 (configuration) comes first: products, rules, pricing, approvals and documents. Phase 2 (accounts, "
        "contracts, assets, orders, quotes) stays locked until every phase 1 step is done.",
        "Each step shows a status: Next (do it), Needs attention (something to fix, read the Next line), Done, Locked "
        "(waits for an earlier step).",
        "Grey buttons only read. Orange buttons change the Revenue Cloud org: tick 'I understand' first, and the app "
        "asks you to confirm.",
        "While a step runs, the page shows its log. Wait for it to finish before clicking another button.",
        "Each step has a How to do this step link that opens its part of this guide.",
     ]},
    {"id": "assess", "anchor": "assess", "title": "Step 1. Review the CPQ assessment", "image": "dashboard.png",
     "intro": "Understand what the CPQ org has before moving anything. Follow the order of the bar at the bottom of "
              "each page (Next button).", "steps": [
        "Overview: how the org works in two pages, written for the client - what it sells, how a quote goes from "
        "start to contract, what is special. Download it to share; the migration summary is a separate one-pager.",
        "Dashboard: the overall picture - how many items, how complex, effort estimate.",
        "Findings: what blocks the migration or needs a decision. Read every High finding.",
        "Configuration: every product rule, price rule, discount schedule and template explained in plain English, "
        "with what it becomes in Revenue Cloud.",
        "Fields: the Revenue Cloud fields you need, and which CPQ custom fields to recreate.",
        "Back on Migration steps, click Mark as reviewed on step 1.",
     ]},
    {"id": "mapping", "anchor": "mapping", "title": "Step 2. Review the migration mapping", "image": "mapping.png",
     "intro": "For every item and custom field, decide what happens to it. The create steps follow these decisions.",
     "steps": [
        "Open Mapping. Each row shows the CPQ item, its Revenue Cloud target and a decision: Migrate, Rebuild by hand, "
        "Do not migrate, or Decide later.",
        "Change a decision, an owner or a comment, then save. Use the boxes on the left and the buttons at the top to "
        "change many rows at once.",
        "To review with the client: Download Excel, send it, and Import the returned file. Only changed rows are updated.",
        "Mark rows Approved when agreed. Anything marked Do not migrate is skipped by the create steps.",
     ]},
    {"id": "connect_step", "anchor": "connect", "title": "Step 3. Connect the Revenue Cloud org", "intro":
     "A rehearsal started from Connect orgs has the Revenue Cloud org chosen already.", "steps": [
        "Check the box at the top of Migration steps shows your Revenue Cloud org. If not, choose it and click Use this "
        "org (Practice org works offline to try everything safely).",
        "Click Check the org on step 3. It reads the org only and shows what is already there.",
     ]},
    {"id": "catalog", "anchor": "catalog", "title": "Step 4. Products, selling models, prices and bundles",
     "image": "step_catalog.png", "intro": "Creates the catalog in Revenue Cloud: products, selling models, standard "
     "prices, bundles with their options, configuration attributes, and the catalog with one category per product family.",
     "steps": [
        "Click Plan (read-only). Open Catalog_Load_Plan.xlsx (link under the step) and check what will be created.",
        "Tick 'I understand the orange buttons change the org', click Create in Revenue Cloud and confirm.",
        "When it finishes, click Verify against CPQ (read-only). It compares every product, price and bundle option "
        "with CPQ.",
        "Open Verify_Catalog.xlsx: failed checks are at the top in red. The step shows Done only when everything passed.",
     ], "tips": ["Products the Revenue Cloud org already had (same product code) are never changed; verify lists their "
                 "differences as information.",
                 "To start again: Roll back removes everything the tool created (and its product rules), then create again."]},
    {"id": "rules", "anchor": "rules", "title": "Step 5. Product rules (constraint models)", "intro":
     "Translates CPQ product rules and option constraints into one Revenue Cloud constraint model per bundle.", "steps": [
        "Click Translate (read-only), then open Rule translation: each rule shows Translated, Partly (read the note) or "
        "Manual (rebuild by hand, with the reason).",
        "Tick the box, click Create in Revenue Cloud and confirm. The models are created and activated.",
        "Click Verify against CPQ: every model must exist, be active, and contain every translated rule.",
        "Open one bundle in the Revenue Cloud configurator and try a rule or two.",
     ]},
    {"id": "pricing", "anchor": "pricing", "title": "Step 6. Pricing", "image": "pricing.png", "intro":
     "Creates discount tiers, the context fields price rules need, and a copy of the pricing procedure with your price "
     "rules. Quotes keep using the original until you switch them.", "steps": [
        "Click Plan (read-only) and read Pricing design.",
        "Click Create tiers, context fields + procedure copy and confirm.",
        "Click Test prices: sample quote lines are priced by the copy and compared with CPQ.",
        "When the test matches, click Activate the copy, then Use the copy for quotes. The four stages above the "
        "buttons turn green one by one.",
        "To go back at any time: Use the original for quotes. Roll back switches quotes back first.",
     ]},
    {"id": "approvals", "anchor": "approvals", "title": "Step 7. Approvals and quote documents", "image": "approvals.png",
     "intro": "Shows every approval in CPQ with its Revenue Cloud rebuild, and generates the quote document template.",
     "steps": [
        "Open Approvals & docs. Read each approval: when it applies, its steps and approvers.",
        "Click Download Quote_Document_Template.docx and upload it in Revenue Cloud's Document Template Designer. The "
        "token table tells you which field fills each placeholder.",
        "Click Mark approvals and documents as reviewed. Phase 1 is done when all seven steps show Done.",
     ]},
    {"id": "phase2", "anchor": "accounts", "title": "Phase 2. Data migration (later)", "intro": "Accounts, "
     "opportunities, contracts, assets, orders and open quotes. These steps unlock after phase 1 and are being built "
     "next.", "steps": ["Finish and sign off phase 1 first."]},
    {"id": "help", "title": "If something goes wrong", "steps": [
        "A step says Needs attention: read its Next line and the log shown on the page.",
        "Verify failed: open the Verify workbook, fix the red rows (or roll back and create again), then verify again.",
        "'Connect your Salesforce org again' or login errors: on Connect orgs, click Check again or Log in again.",
        "Something looks wrong in Revenue Cloud: Roll back on that step removes only what the tool created. Roll back "
        "in reverse order: pricing, then product rules, then products.",
        "Still stuck: send a screenshot of the step and the last lines of the PowerShell window (no passwords or auth URLs).",
     ]},
]

def segments(text: str) -> list[tuple[str, bool]]:
    """Split on `backticks`: [(text, is_command)]."""
    parts = text.split("`")
    return [(p, i % 2 == 1) for i, p in enumerate(parts) if p]


def html(text: str):
    from markupsafe import Markup, escape
    return Markup("".join(f"<code>{escape(t)}</code>" if c else str(escape(t)) for t, c in segments(text)))


ANCHORS = {p["anchor"]: p["id"] for p in PARTS if p.get("anchor")} | {"contracts": "phase2", "reconcile": "phase2"}


def write_docx(path: Path, logo=None) -> Path:
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor

    from .report.branding import logo_path

    doc = Document()
    st = doc.styles["Normal"]
    st.font.name, st.font.size = "Calibri", Pt(10.5)
    lg = logo_path(logo)
    if lg:
        doc.sections[0].header.paragraphs[0].add_run().add_picture(str(lg), height=Inches(0.45))
    t = doc.add_heading("CPQ to Revenue Cloud Migration Tool", 0)
    t.runs[0].font.color.rgb = RGBColor(0x16, 0x36, 0x5C)
    doc.add_paragraph("Step-by-step user guide. Work through the parts in order.")
    for p in PARTS:
        doc.add_heading(p["title"], 1)
        if p.get("intro"):
            doc.add_paragraph(p["intro"])
        num = _new_list(doc)
        for s in p["steps"]:
            par = doc.add_paragraph(style="List Number")
            for text, code in segments(s):
                r = par.add_run(text)
                if code:
                    r.font.name, r.bold = "Consolas", True
            _numbered(par, num)
        for tip in p.get("tips", []):
            r = doc.add_paragraph().add_run(f"Tip: {tip.replace('`', '')}")
            r.italic = True
        img = IMAGES / p["image"] if p.get("image") else None
        if img and img.exists():
            doc.add_picture(str(img), width=Inches(6.3))
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    return path


def _new_list(doc) -> int:
    """A new numbering instance of the List Number style's list, so each part's steps start at 1."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    numbering = doc.part.numbering_part.numbering_definitions._numbering
    style_num = doc.styles["List Number"].element.pPr.numPr.numId.val
    nums = numbering.findall(qn("w:num"))
    abstract = next(n for n in nums if n.get(qn("w:numId")) == str(style_num)).find(qn("w:abstractNumId")).get(qn("w:val"))
    new_id = max(int(n.get(qn("w:numId"))) for n in nums) + 1
    num = OxmlElement("w:num")
    num.set(qn("w:numId"), str(new_id))
    a = OxmlElement("w:abstractNumId")
    a.set(qn("w:val"), abstract)
    num.append(a)
    ov = OxmlElement("w:lvlOverride")
    ov.set(qn("w:ilvl"), "0")
    so = OxmlElement("w:startOverride")
    so.set(qn("w:val"), "1")
    ov.append(so)
    num.append(ov)
    numbering.append(num)
    return new_id


def _numbered(par, num_id: int) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    ppr = par._p.get_or_add_pPr()
    numpr = OxmlElement("w:numPr")
    for tag, val in (("w:ilvl", "0"), ("w:numId", str(num_id))):
        e = OxmlElement(tag)
        e.set(qn("w:val"), val)
        numpr.append(e)
    ppr.append(numpr)
