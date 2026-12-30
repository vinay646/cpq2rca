"""Plain-English overview of a CPQ org, written for the client, plus a one-page migration summary.

    How_Your_CPQ_Org_Works.docx   about two pages: what the org sells, how a quote works step by step,
                                  what makes it special, what runs behind the scenes, things to tidy up
    Migration_At_A_Glance.docx    one page: what moves automatically, what needs people, risks, next steps

Every sentence comes from the extract and the analysis (no guessing): a feature the org does not use is left out,
so a small org gets a short story. Long lists are capped (top items, "and N more") to keep the page count.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

TOP = 5  # longest list in the documents


def _n(k: int, one: str, many: str | None = None) -> str:
    return f"{k} {one if k == 1 else (many or one + 's')}"


def _join(xs: list[str]) -> str:
    xs = [x for x in xs if x]
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1] if xs else ""


def _cap(xs: list[str], k: int = TOP) -> list[str]:
    return xs[:k] + ([f"... and {len(xs) - k} more (see the configuration document)"] if len(xs) > k else [])


def plain(text: str) -> str:
    """Client wording: no formulas, no '(s)', no internal terms."""
    import re
    t = re.sub(r" to the formula `[^`]*`", " with a formula", text or "")
    t = re.sub(r"`[^`]*`", "a formula", t)
    t = re.sub(r"summary variable '([^']+)'", r"the '\1' total", t)
    t = re.sub(r"\b1 (\w+)\(s\)", r"1 \1", t)
    t = re.sub(r"(\w+)\(s\)", r"\1s", t)
    t = re.sub(r"\s*\(evaluation order \d+\)", "", t)
    t = re.sub(r"\b(?:SBQQ__|sbaa__)?([A-Za-z0-9_]+?)__c\b", lambda m: m.group(1).replace("_", " "), t)
    t = t.replace("lookup table ", "the table ")
    return t.replace("Quote Line", "quote line").replace("Product Option", "option")


def _behind(i: dict) -> str:
    k, name, summ = i["type"], i["name"], plain(i.get("summary") or "")
    if k.startswith("Quote Calculator Plugin"):
        return "Custom pricing code runs inside every price calculation and changes some prices and fields."
    if k.startswith("Apex Trigger"):
        return f"Custom code runs {(i.get('when') or 'when records are saved').rstrip('.').lower()}."
    if k.startswith("Flow"):
        what = summ.split(": ", 1)[1] if ": " in summ else f"An automated process runs on {summ.split(' on ')[-1].rstrip('.').lower()}s."
        return f"Automation: {what}"
    if k.startswith("Custom Action"):
        return f"A button in the quote line editor: {name}."
    return summ


def _name(name: str) -> str:
    """'Starter PKG-START (PKG-START)' -> 'Starter PKG-START': the code once is enough."""
    import re
    m = re.match(r"^(.*\S)\s+\(([^()]+)\)$", name or "")
    return m.group(1) if m and m.group(2) in m.group(1) else name


def _active(items, *types):
    return [i for i in items if i.get("active", True) and any(i["type"].startswith(t) for t in types)]


def build(ds, result: dict) -> dict:
    """{"title", "org", "works": [section], "migration": [section]}; a section is {heading, text, steps, bullets, table}."""
    from .rca_fields import product_selling_model

    s = result["summary"]
    items = result["items"]
    org = (s.get("org") or {}).get("org_name") or "Your org"
    products = [p for p in ds.get("Product2") if p.get("IsActive") is not False]
    fam = Counter(p.get("Family") or "Other" for p in products)
    kinds = Counter(product_selling_model(p)["selling_model_type"] for p in products)
    subs = kinds.get("TermDefined", 0) + kinds.get("Evergreen", 0)
    terms = Counter(_n(int(float(p.get("SBQQ__SubscriptionTerm__c") or 12)), "month") for p in products
                    if product_selling_model(p)["selling_model_type"] != "OneTime")
    bundles = _active(items, "Bundle")
    works = []

    # ---- at a glance
    sell = (f"{org} sells {_n(len(products), 'active product')} in {_n(len(fam), 'family', 'families')} "
            f"({_join([f'{k} {v}' for k, v in fam.most_common(6)])}).")
    if subs:
        sell += (f" {_n(subs, 'product is a subscription', 'products are subscriptions')}"
                 f" (usually {terms.most_common(1)[0][0]}, renewed at the end of the term)"
                 + (f" and {_n(kinds.get('OneTime', 0), 'is', 'are')} sold once." if kinds.get("OneTime") else "."))
    if bundles:
        sell += (f" Customers buy {_n(len(bundles), 'configurable package')} "
                 f"({_join([_name(b['name']) for b in bundles[:4]])}{' and more' if len(bundles) > 4 else ''}), "
                 "each with options to choose from.")
    cur = s.get("currencies") or []
    if len(cur) > 1:
        sell += f" Quotes are priced in {_n(len(cur), 'currency', 'currencies')} ({_join(cur[:6])})."
    tx, seg = s.get("transactions") or {}, s.get("transaction_segments") or {}
    num = [("Active products", len(products)), ("Configurable packages", len(bundles)),
           ("Product rules", len(_active(items, "Product Rule", "Option Constraint"))),
           ("Pricing rules", len(_active(items, "Price Rule"))),
           ("Volume discount schedules", len(_active(items, "Discount Schedule"))),
           ("Approval steps", len(_active(items, "Approval"))),
           ("Quotes in the last 12 months", (seg.get("SBQQ__Quote__c") or {}).get("last_12_months", tx.get("SBQQ__Quote__c", 0))),
           ("Active contracts", (seg.get("Contract") or {}).get("active", 0)),
           ("Active subscriptions", (seg.get("SBQQ__Subscription__c") or {}).get("active", 0))]
    works.append({"heading": "At a glance", "text": sell, "table": [(k, str(v)) for k, v in num if v]})

    # ---- the life of a quote
    steps = []
    gs = _active(items, "Guided Selling")
    sf = _active(items, "Search Filter")
    start = "A sales rep creates a quote, usually from an opportunity, and adds products."
    if gs:
        q = plain(gs[0]["summary"]).split(" with ")[-1].split(" that")[0]
        start += f" A short questionnaire ({q}) narrows the product list."
    if sf:
        start += f" The product search hides some products automatically ({_n(len(sf), 'hidden filter')})."
    steps.append(("Start the quote", start))
    if bundles:
        from .attributes import plan as attr_plan
        qs = sorted({a["label"] for v in attr_plan(ds)["by_bundle"].values() for a in v})
        t = ("Packages open a configuration screen where the rep picks options in groups; some options are included "
             "by default.")
        if qs:
            t += f" The rep also answers questions such as {_join(qs[:4])}."
        pr = Counter()
        for i in _active(items, "Product Rule", "Option Constraint"):
            k = i["type"].split(" - ")[-1]
            pr[{"Validation": "stop", "Exclusion": "stop", "Dependency": "stop", "Selection": "add",
                "Alert": "warn", "Filter": "filter"}.get(k, "other")] += 1
        parts = [x for x in (pr["stop"] and f"{pr['stop']} stop combinations that are not allowed",
                             pr["add"] and f"{pr['add']} add or remove products automatically",
                             pr["warn"] and f"{pr['warn']} warn the rep",
                             pr["filter"] and f"{pr['filter']} limit which products can be picked") if x]
        if parts:
            t += f" Rules check the choices as the rep works: {_join(parts)}."
        steps.append(("Configure the packages", t))
    t = "Each product starts from its list price in the price book."
    ds_ = _active(items, "Discount Schedule")
    if ds_:
        t += f" Volume discounts lower the price as quantities grow ({_n(len(ds_), 'discount schedule')})."
    if _active(items, "Block Pricing"):
        t += " Some products are priced per block of units instead of per unit."
    cp = _active(items, "Contracted Pricing")
    if cp:
        t += f" Some customers have their own agreed prices ({plain(cp[0]['summary']).split(' override')[0]})."
    prs = sorted(_active(items, "Price Rule"), key=lambda i: ("`" in (i.get("summary") or ""), -i.get("score", 0)))
    if prs:
        t += (f" {_n(len(prs), 'pricing rule adjusts', 'pricing rules adjust')} prices automatically, for example: "
              f"{plain(prs[0]['summary']).rstrip('.')}.")
    if _active(items, "Quote Calculator Plugin"):
        t += " Custom code also changes prices during every calculation."
    steps.append(("Price the quote", t))
    ap = _active(items, "Approval")
    if ap:
        why = [plain(i["summary"]).split(": ", 1)[-1].rstrip(".") for i in ap]
        steps.append(("Get approval", f"Quotes need approval before they go out when: {_join(why[:3])}"
                      + (f" (and {len(why) - 3} more)." if len(why) > 3 else ".")))
    else:
        steps.append(("Approval", "There is no approval step: reps send quotes without approval."))
    tpl = _active(items, "Quote Template")
    terms_i = _active(items, "Quote Term")
    if tpl:
        t = f"The rep generates the quote document from the template {tpl[0]['name']}"
        if terms_i:
            cond = sum(1 for i in terms_i if "only" in (i.get("summary") or "").lower() or i.get("conditions"))
            t += f", which prints {_n(len(terms_i), 'standard term')}" + (f" ({cond} only in certain cases)" if cond else "")
        steps.append(("Send the quote", t + "."))
    after = "When the customer accepts, the quote becomes an order"
    if subs:
        after += (" and a contract. Subscriptions are tracked on the contract and renewed or amended from it at the "
                  "end of the term")
        a = (seg.get("Contract") or {}).get("active", 0)
        if a:
            after += f" ({_n(a, 'contract is', 'contracts are')} active today)"
    steps.append(("After the sale", after + "."))
    works.append({"heading": "How a quote works, step by step", "steps": steps})

    # ---- what makes it special: the most involved active rules, one per kind, not already in the story above
    seen, special = set(), []
    for i in sorted(items, key=lambda i: -i.get("score", 0)):
        k = i["type"]
        if not i.get("active", True) or k in seen or not k.startswith(
                ("Price Rule", "Product Rule", "Option Constraint", "Discount Schedule", "Block Pricing", "Contracted")):
            continue
        seen.add(k)
        special.append(f"{_name(i['name'])}: {plain(i['summary'])}")
    if special:
        works.append({"heading": "What makes this org work the way it does", "bullets": special[:TOP]})

    # ---- behind the scenes
    behind = [_behind(i) for i in sorted(
        _active(items, "Quote Calculator Plugin", "Apex Trigger", "Flow", "Validation Rule", "Custom Action"),
        key=lambda i: -i.get("score", 0))]
    if behind:
        works.append({"heading": "What runs behind the scenes",
                      "text": "Besides the rules above, these run automatically or on a button:", "bullets": _cap(behind)})

    # ---- things to tidy up
    off = [i for i in items if not i.get("active", True)]
    unused = [f for f in result.get("findings", []) if "unused" in f["title"].lower()]
    tidy = []
    if off:
        tidy.append(f"{_n(len(off), 'rule or setting is', 'rules or settings are')} switched off and could be removed.")
    if unused:
        tidy.append(f"{_n(len(unused), 'item is', 'items are')} not used by anything.")
    dup = [f for f in result.get("findings", []) if "named like" in f["title"] or "share evaluation order" in f["title"]]
    if dup:
        tidy.append(f"{_n(len(dup), 'group', 'groups')} of rules look alike or run at the same moment: worth checking.")
    if tidy:
        works.append({"heading": "Worth tidying up", "bullets": tidy})

    return {"title": "How your CPQ org works", "org": org, "as_of": (s.get("org") or {}).get("data_as_of") or
            (s.get("extracted_at") or "")[:10], "works": works, "migration": migration(ds, result)}


def migration(ds, result: dict) -> list[dict]:
    s = result["summary"]
    ap = s.get("by_approach") or {}
    secs = [{"heading": "In one sentence", "text": (
        f"Moving this configuration to Revenue Cloud is a "
        f"{ {'low': 'small', 'medium': 'medium-sized', 'high': 'large'}.get(str(s.get('complexity_rating', '')).lower(), 'medium-sized')} project of "
        f"about {round(s.get('effort_days') or 0)} working days, covering {s.get('items', 0)} configuration items.")}]
    secs.append({"heading": "What happens to each item", "table_head": ("Item", "How many"), "table": [
        ("Moves as it is", str(ap.get("Direct", 0))), ("Moves with small changes", str(ap.get("Adapt", 0))),
        ("Rebuilt the Revenue Cloud way", str(ap.get("Redesign", 0))),
        ("Not needed any more (switched off or unused)", str(ap.get("Retire", 0)))]})
    auto = ["Products, prices, packages and their options, and the product catalog"]
    try:
        from .rules_load import translate
        c = translate(ds)["counts"]
        done, total = c.get("Translated", 0) + c.get("Partly", 0), sum(c.values())
        if total:
            auto.append(f"Product rules: {done} of {total} translated automatically")
    except Exception as e:  # noqa: BLE001 - the summary still works without the rule count
        import logging
        logging.getLogger(__name__).debug("rule translation skipped: %s", e)
    if _active(result["items"], "Discount Schedule", "Price Rule"):
        auto.append("Volume discounts and pricing rules, tested against CPQ prices before quotes use them")
    if _active(result["items"], "Quote Template"):
        auto.append("A first version of the quote document")
    auto.append("A check of everything created, compared with CPQ, and a way to undo it")
    secs.append({"heading": "What the migration tool does automatically", "bullets": auto})
    people = [f"{i['name']} ({i['type'].split(' (')[0].lower()})" for i in result["items"]
              if i.get("approach") == "Redesign" and i.get("active", True)]
    if people:
        secs.append({"heading": "What needs your team", "bullets": _cap(people)})
    risks = [f["title"] for f in result.get("findings", []) if f["severity"] == "High"]
    if risks:
        secs.append({"heading": "Biggest risks", "bullets": _cap(risks)})
    secs.append({"heading": "Next steps", "steps": [
        ("Agree the mapping", "Confirm for each item whether it moves, is rebuilt or is dropped."),
        ("Rehearse", "Load the configuration into a Revenue Cloud sandbox and test real quotes."),
        ("Sign off", "Check the verification report and sign off the configuration."),
        ("Move the business data", "Accounts, contracts, subscriptions and open quotes follow in phase 2.")]})
    return secs


# ------------------------------------------------------------------ Word
def _docx(title: str, org: str, as_of: str, sections: list[dict], path: Path, logo=None) -> Path:
    from docx import Document
    from docx.shared import Cm, Pt, RGBColor

    from .report.branding import logo_path

    doc = Document()
    sec = doc.sections[0]
    sec.top_margin = sec.bottom_margin = Cm(1.6)
    sec.left_margin = sec.right_margin = Cm(2)
    st = doc.styles["Normal"]
    st.font.name, st.font.size = "Calibri", Pt(10)
    st.paragraph_format.space_after = Pt(3)
    lg = logo_path(logo)
    if lg:
        sec.header.paragraphs[0].add_run().add_picture(str(lg), height=Cm(1))
    h = doc.add_heading(title, 0)
    h.runs[0].font.size = Pt(20)
    h.runs[0].font.color.rgb = RGBColor(0x16, 0x36, 0x5C)
    doc.add_paragraph(f"{org} - based on the configuration as of {as_of}").runs[0].italic = True
    for s in sections:
        hh = doc.add_heading(s["heading"], 2)
        hh.paragraph_format.space_before = Pt(8)
        if s.get("text"):
            doc.add_paragraph(s["text"])
        if s.get("table"):
            t = doc.add_table(rows=1, cols=2)
            t.style = "Light List Accent 1"
            t.rows[0].cells[0].text, t.rows[0].cells[1].text = s.get("table_head", ("What", "How many"))
            for k, v in s["table"]:
                r = t.add_row().cells
                r[0].text, r[1].text = k, v
                r[0].width, r[1].width = Cm(9), Cm(3)
        for i, (k, v) in enumerate(s.get("steps") or [], 1):
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Cm(0.6)
            p.add_run(f"{i}. {k}. ").bold = True
            p.add_run(v)
        for b in s.get("bullets") or []:
            doc.add_paragraph(b, style="List Bullet")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    return path


def write(ds, result: dict, run_dir: Path, logo=None) -> dict:
    o = build(ds, result)
    run_dir = Path(run_dir)
    o["files"] = [
        _docx(o["title"], o["org"], o["as_of"], o["works"], run_dir / "How_Your_CPQ_Org_Works.docx", logo).name,
        _docx("Moving to Revenue Cloud at a glance", o["org"], o["as_of"], o["migration"],
              run_dir / "Migration_At_A_Glance.docx", logo).name]
    return o
