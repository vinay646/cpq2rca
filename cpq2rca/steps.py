"""The migration as ordered steps, with each step's status read from the run folder.

Shown on the web app's Migration steps page, so a team can see what is done, what is next and
what is still locked. A step is "locked" until the steps it depends on are done.
"""

from __future__ import annotations

import json
from pathlib import Path

DONE, NEXT, ATTENTION, LOCKED, TODO, NOT_BUILT = (
    "Done", "Next", "Needs attention", "Locked", "To do", "Coming next in the tool")


def _read(p: Path):
    try:
        return json.loads(p.read_text()) if p.exists() else None
    except (OSError, ValueError):
        return None


def steps(run_dir: Path, analysis: dict) -> list[dict]:
    run_dir = Path(run_dir)
    tc = _read(run_dir / "target_check.json")
    cat_plan = _read(run_dir / "catalog" / "plan.json")
    cat_last = _read(run_dir / "catalog" / "last_result.json")
    recon = _read(run_dir / "reconciliation.json")
    s = analysis.get("summary", {})
    counts = s.get("record_counts") or {}
    rd = analysis.get("transactions")
    load = analysis.get("load")
    out = []

    # 1. Assess
    out.append({"key": "assess", "title": "Assess the CPQ org", "status": DONE,
                "summary": f"{s.get('items', 0)} configuration items explained, complexity "
                           f"{s.get('complexity_rating', '-')}, about {s.get('effort_days', '-')} days of effort.",
                "next": "", "links": [("Dashboard", "dashboard"), ("Findings", "findings")]})

    # 2. Connect Revenue Cloud
    if tc:
        lk = tc["lookups"]
        out.append({"key": "connect", "title": "Connect the Revenue Cloud org", "status": DONE,
                    "summary": f"Checked {tc['checked_at'][:10]}: {'same org as CPQ' if tc['same_org'] else 'separate org'}"
                               f", price book {'found' if tc['catalog']['pricebook'] else 'missing'}, "
                               f"{len(tc['catalog']['selling_models'])} selling models, {tc['catalog']['products']} "
                               f"products. Lookups resolved {lk['resolved']} of {lk['total']}.",
                    "next": "", "links": [("Target_Check.xlsx", "file:Target_Check.xlsx")]})
    else:
        out.append({"key": "connect", "title": "Connect the Revenue Cloud org", "status": NEXT,
                    "summary": "Not checked yet.",
                    "next": "Add the Revenue Cloud org's SFDX auth URL as a GitHub secret and run the workflow with "
                            "rca_auth_secret set (or run: cpq2rca resolve --out RUN --target sf:ALIAS).",
                    "links": []})
    connected = bool(tc)

    # 3. Catalog
    pm = (tc or {}).get("product_match") or {}
    created = (cat_last or {}).get("created") or {}
    if not connected:
        st, summ, nxt = LOCKED, "Needs the Revenue Cloud org (step 2).", ""
    elif cat_last and cat_last.get("action") == "apply" and created.get("Product2") and not cat_last.get("errors"):
        st = DONE
        summ = f"Loaded {cat_last['at'][:10]}: " + ", ".join(f"{v} {k}" for k, v in created.items()) + "."
        nxt = "Check the products in Revenue Cloud. To test again: rollback, then apply."
    elif cat_last and cat_last.get("action") == "apply":
        st = ATTENTION
        summ = (f"Last load {cat_last['at'][:10]}: created " + (", ".join(f"{v} {k}" for k, v in created.items())
                                                                 or "nothing") + f", {len(cat_last['errors'])} error(s).")
        nxt = "Fix the errors (see the workflow log), roll back, and apply again."
    elif cat_last and cat_last.get("action") == "rollback":
        st = NEXT
        summ = f"Rolled back {cat_last['at'][:10]}: deleted " + (", ".join(
            f"{v} {k}" for k, v in (cat_last.get("deleted") or {}).items()) or "nothing") + "."
        nxt = "Apply again when ready (workflow catalog_action = apply)."
    else:
        st = NEXT
        c = (cat_plan or {}).get("counts") or {}
        summ = ((f"Plan ready: {c.get('Product2', 0)} products, {c.get('PricebookEntry', 0)} price book entries, "
                 f"{c.get('ProductRelatedComponent', 0)} bundle components to create.") if cat_plan else
                f"{pm.get('by_status', {}).get('Ready', 0)} of {pm.get('cpq_products', 0)} CPQ products already "
                "in Revenue Cloud.")
        nxt = ("Run the workflow with catalog_action = plan, review Catalog_Load_Plan.xlsx, then catalog_action = "
               "apply. Rollback removes everything the tool created.")
    out.append({"key": "catalog", "title": "Products, selling models, price book entries and bundles", "status": st,
                "summary": summ, "next": nxt,
                "links": [("Catalog_Load_Plan.xlsx", "file:catalog/Catalog_Load_Plan.xlsx")] if cat_plan else []})
    catalog_done = st == DONE

    # 4. Product rules, 5. Pricing (not built yet)
    nr = sum(counts.get(o, 0) for o in ("SBQQ__ProductRule__c", "SBQQ__OptionConstraint__c",
                                         "SBQQ__ConfigurationRule__c"))
    r_plan = _read(run_dir / "rules" / "plan.json")
    r_last = _read(run_dir / "rules" / "last_result.json")
    links = [("Rule translation", "rules_page")]
    if r_plan:
        links.append(("Product_Rules_Plan.xlsx", "file:rules/Product_Rules_Plan.xlsx"))
    if not catalog_done:
        st, summ, nxt = LOCKED, f"{nr} CPQ product rule / option constraint record(s).", "Needs the catalog loaded (step 3)."
    elif r_last and r_last.get("action") == "apply":
        c = r_last.get("created") or {}
        st = DONE if c.get("Active models") and not r_last["errors"] else ATTENTION
        summ = (f"Loaded {r_last['at'][:10]}: {c.get('Active models', 0)} active constraint model(s), "
                f"{c.get('ExpressionSetConstraintObj', 0)} product associations, {len(r_last['errors'])} error(s).")
        nxt = ("Open a bundle in the Revenue Cloud configurator and try each rule. To test again: roll back, then "
               "create." if st == DONE else "Fix the errors shown, roll back and create again.")
    else:
        tc = (r_plan or {}).get("counts") or {}
        st = NEXT
        summ = (f"Plan ready: {len((r_plan or {}).get('models', []))} constraint model(s); rules translated "
                f"{tc.get('Translated', 0)}, partly {tc.get('Partly', 0)}, manual {tc.get('Manual', 0)}."
                if r_plan else f"{nr} CPQ product rule / option constraint record(s) to translate.")
        if r_last and r_last.get("action") == "rollback":
            summ += f" Rolled back {r_last['at'][:10]}."
        nxt = "Plan, read the translation, then create the constraint models in Revenue Cloud."
    out.append({"key": "rules", "title": "Product rules (Revenue Cloud constraint models)", "status": st,
                "summary": summ, "next": nxt, "links": links})
    npr = sum(counts.get(o, 0) for o in ("SBQQ__PriceRule__c", "SBQQ__DiscountSchedule__c", "SBQQ__BlockPrice__c",
                                          "SBQQ__ContractedPrice__c"))
    p_plan = _read(run_dir / "pricing" / "plan.json")
    p_last = _read(run_dir / "pricing" / "last_result.json")
    links = [("Pricing design", "pricing_page")]
    if p_plan:
        links.append(("Pricing_Plan.xlsx", "file:pricing/Pricing_Plan.xlsx"))
    if not catalog_done:
        st, summ, nxt = LOCKED, f"{npr} CPQ pricing record(s).", "Needs the catalog loaded (step 3)."
    elif p_last and p_last.get("action") == "apply":
        c = p_last.get("created") or {}
        st = DONE if (c.get("PriceAdjustmentTier") or c.get("PricingProcedure")) and not p_last["errors"] else ATTENTION
        pr = p_last.get("procedure") or {}
        summ = (f"Loaded {p_last['at'][:10]}: {c.get('PriceAdjustmentTier', 0)} discount tier(s); pricing procedure "
                f"copy {'created (inactive)' if c.get('PricingProcedure') else 'not created'} with "
                f"{len(pr.get('added') or [])} price rule(s), {len(pr.get('skipped') or [])} left for manual work; "
                f"{len(p_last['errors'])} error(s).")
        nxt = ("Open CPQ2RCA_PricingProcedure in Revenue Cloud, simulate a quote, add the rules marked manual, then "
               "activate it (or point Revenue Settings at it)." if st == DONE else
               "Fix the errors shown, roll back and create again.")
    else:
        pc = (p_plan or {}).get("counts") or {}
        st = NEXT
        summ = (f"Plan ready: {pc.get('schedules', 0)} discount schedule(s) as {pc.get('tiers', 0)} tier record(s); "
                f"price rules {pc.get('rules', {})}; {pc.get('block_prices', 0)} block price(s) to rebuild by hand."
                if p_plan else f"{npr} CPQ pricing record(s) to plan.")
        if p_last and p_last.get("action") == "rollback":
            summ += f" Rolled back {p_last['at'][:10]}."
        nxt = ("Plan, read the pricing design, then create: discount tiers and an inactive copy of the pricing "
               "procedure with the price rules added.")
    out.append({"key": "pricing", "title": "Pricing (discount schedules, price rules, block prices)", "status": st,
                "summary": summ, "next": nxt, "links": links})

    # 6. Contracts and open quotes
    if not rd:
        out.append({"key": "contracts", "title": "Contracts, subscriptions and open quotes", "status": TODO,
                    "summary": "This run has no transaction detail.", "next": "Re-run the assessment.", "links": []})
    else:
        ts = rd["summary"]
        fix = ts.get("by_decision", {}).get("Fix data first", 0)
        ls = (load or {}).get("summary") or {}
        st = LOCKED if not catalog_done else (ATTENTION if fix else NEXT)
        out.append({"key": "contracts", "title": "Contracts, subscriptions and open quotes", "status": st,
                    "summary": f"{ts['contracts']} active contract(s), {fix} need a data fix first; "
                               f"{ls.get('orders', 0)} order file(s) and {ls.get('quotes', 0)} quote file(s) prepared.",
                    "next": ("Needs the catalog loaded (step 3)." if not catalog_done else
                             "Fix the contracts marked 'Fix data first' in CPQ, then rerun." if fix else
                             "Rehearse the order load in the Revenue Cloud sandbox."),
                    "links": [("Cut-over", "cutover")]})

    # 7. Reconcile
    if recon and recon["summary"]["verdict"] != "Nothing loaded yet":
        good = recon["summary"]["verdict"] == "All orders match"
        out.append({"key": "reconcile", "title": "Reconcile Revenue Cloud with CPQ", "status": DONE if good else ATTENTION,
                    "summary": f"{recon['summary']['verdict']} ({recon['reconciled_at'][:10]}).", "next": "",
                    "links": [("Reconciliation.xlsx", "file:Reconciliation.xlsx")]})
    else:
        out.append({"key": "reconcile", "title": "Reconcile Revenue Cloud with CPQ", "status": LOCKED,
                    "summary": "Runs after the orders are loaded and activated.", "next": "", "links": []})

    for i, st in enumerate(out, 1):
        st["n"] = i
    return out
