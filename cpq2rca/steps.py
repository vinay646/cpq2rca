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


def pricing_stages(run_dir: Path) -> dict:
    """Where the pricing copy stands, from the results the pricing actions left in the run."""
    p = Path(run_dir) / "pricing"
    last, test = _read(p / "last_result.json"), _read(p / "procedure_test.json")
    act, deact = _read(p / "procedure_activate.json"), _read(p / "procedure_deactivate.json")
    rs = _read(p / "revenue_settings.json")
    applied = bool(last and last.get("action") == "apply")
    since = last["at"] if applied else "~"
    test = test if test and test.get("at", "") >= since else None
    lines = (test or {}).get("lines") or []
    test_ok = bool(lines) and all(str(x.get("verdict", "")).startswith("match") for x in lines) \
        and not (test or {}).get("errors")
    acts = [x for x in (act, deact) if x and x.get("at", "") >= since]
    state = max(acts, key=lambda x: x["at"]) if acts else None
    active = bool(state and state.get("active"))
    rs = rs if rs and rs.get("at", "") >= since else None
    uses_copy = bool(rs and not rs.get("errors") and rs.get("after") and rs.get("after") == rs.get("copy"))
    stages = [
        ("Create", applied, f"created {last['at'][:16].replace('T', ' ')}" if applied else "not yet"),
        ("Test prices", test_ok, (f"{sum(1 for x in lines if str(x.get('verdict', '')).startswith('match'))} of "
                                  f"{len(lines)} line(s) match CPQ" if lines else
                                  "test stopped: " + "; ".join(map(str, test.get("errors") or ["no lines"]))[:120])
         if test else "not tested yet"),
        ("Activate the copy", active, "active" if active else ("inactive" if state else "not activated yet")),
        ("Use it for quotes", uses_copy, (f"quotes use {rs.get('after')}" if rs and rs.get("after") else
                                          "not switched yet")),
    ]
    return {"tested": bool(test), "test_ok": test_ok, "test_lines": len(lines), "active": active, "quotes_use_copy": uses_copy,
            "list": [{"label": a, "done": b, "note": c} for a, b, c in stages]}



def _verified(ver: dict | None, last: dict) -> tuple[str, str, str]:
    """A load counts as done only when a verify run after it passed: (status, summary suffix, next)."""
    if not ver or (ver.get("at") or "") < (last.get("at") or ""):
        return ATTENTION, " Not verified yet.", "Click Verify against CPQ: it checks every record the load created."
    s = ver.get("summary") or {}
    if s.get("failed"):
        return ATTENTION, f" Verify: {s['failed']} check(s) failed, {s.get('passed', 0)} passed.", \
            "Open the Verify workbook (failed checks are at the top), fix them, and verify again."
    return DONE, f" Verified: all {s.get('passed', 0)} checks passed.", ""

def steps(run_dir: Path, analysis: dict) -> list[dict]:
    run_dir = Path(run_dir)
    tc = _read(run_dir / "target_check.json")
    cat_plan = _read(run_dir / "catalog" / "plan.json")
    cat_last = _read(run_dir / "catalog" / "last_result.json")
    cat_ver = _read(run_dir / "catalog" / "verify.json")
    recon = _read(run_dir / "reconciliation.json")
    s = analysis.get("summary", {})
    counts = s.get("record_counts") or {}
    rd = analysis.get("transactions")
    load = analysis.get("load")
    out = []

    # 1. Assess
    rv = _read(run_dir / "reviews.json") or {}
    a_sum = (f"{s.get('items', 0)} configuration items explained, complexity {s.get('complexity_rating', '-')}, "
             f"about {s.get('effort_days', '-')} days of effort.")
    if rv.get("assess"):
        a_st, a_next = DONE, ""
        a_sum += f" Reviewed by {rv['assess'].get('by')} on {str(rv['assess'].get('at'))[:10]}."
    else:
        a_st = NEXT
        a_next = ("Review in this order: 1 Overview (how the org works, two pages for the client), 2 Dashboard (the "
                  "overall picture), 3 Findings (what blocks or needs a decision), 4 Configuration (every rule "
                  "explained), 5 Fields (what Revenue Cloud needs). Then mark the assessment reviewed.")
    out.append({"key": "assess", "title": "Review the CPQ assessment", "status": a_st, "summary": a_sum,
                "next": a_next, "review": "assess", "reviewed": rv.get("assess"),
                "links": [("1 Overview", "overview"), ("2 Dashboard", "dashboard"), ("3 Findings", "findings"),
                          ("4 Configuration", "items"), ("5 Fields", "fields")]})

    # Mapping review (does not lock later steps: rehearsals can run while the mapping is reviewed)
    from . import mapping as mp
    ms = mp.rows(run_dir, analysis)["summary"]
    if ms["total"] and ms["approved"] == ms["total"]:
        mst, msum, mnext = DONE, f"All {ms['total']} items and fields approved ({ms['skipped']} not migrated).", ""
    else:
        mst = NEXT
        msum = (f"{ms['approved']} of {ms['total']} approved, {ms['in_review']} in review, {ms['skipped']} marked "
                f"Do not migrate, {ms['later']} to decide later.")
        mnext = ("Review each item's Revenue Cloud target and decision on the Mapping page (or send the Excel to the "
                 "client and import it back). The loads skip anything marked Do not migrate.")
    out.append({"key": "mapping", "title": "Review the migration mapping", "status": mst, "summary": msum,
                "next": mnext, "links": [("Mapping", "mapping_page")]})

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
                    "next": "Choose the Revenue Cloud org in the box above (connect it first on the Connect orgs page, "
                            "or use the practice org to try everything offline), then click Check the org.",
                    "links": []})
    connected = bool(tc)

    # 3. Catalog
    pm = (tc or {}).get("product_match") or {}
    created = (cat_last or {}).get("created") or {}
    loaded = created.get("Product2") or (cat_last or {}).get("products_loaded")  # a resumed load creates no product
    if not connected:
        st, summ, nxt = LOCKED, "Needs the Revenue Cloud org connected first (step 'Connect the Revenue Cloud org').", ""
    elif cat_last and cat_last.get("action") == "apply" and loaded and not cat_last.get("errors"):
        summ = f"Loaded {cat_last['at'][:10]}: " + (", ".join(f"{v} {k}" for k, v in created.items()) or
                                                    f"{loaded} product(s) already there, nothing missing") + "."
        if cat_last.get("resumed"):
            summ += f" Completed {cat_last['resumed']} product(s) an earlier load left unfinished."
        st, extra, nxt = _verified(cat_ver, cat_last)
        summ += extra
        nxt = nxt or "Open a few products and bundles in Revenue Cloud. To test again: roll back, then create."
    elif cat_last and cat_last.get("action") == "apply":
        st = ATTENTION
        summ = (f"Last load {cat_last['at'][:10]}: created " + (", ".join(f"{v} {k}" for k, v in created.items())
                                                                 or "nothing") + f", {len(cat_last['errors'])} error(s).")
        nxt = ("Fix the errors shown, then click Create again: products already created are kept and only what is "
               "missing is added (or roll back to start clean).")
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
                "links": ([("Catalog_Load_Plan.xlsx", "file:catalog/Catalog_Load_Plan.xlsx")] if cat_plan else [])
                + ([("Verify_Catalog.xlsx", "file:catalog/Verify_Catalog.xlsx")] if cat_ver else [])})
    catalog_done = bool(cat_last and cat_last.get("action") == "apply" and loaded
                        and not cat_last.get("errors"))  # loaded: later steps unlock; done also needs verify

    # 4. Product rules, 5. Pricing (not built yet)
    nr = sum(counts.get(o, 0) for o in ("SBQQ__ProductRule__c", "SBQQ__OptionConstraint__c",
                                         "SBQQ__ConfigurationRule__c"))
    r_plan = _read(run_dir / "rules" / "plan.json")
    r_last = _read(run_dir / "rules" / "last_result.json")
    r_ver = _read(run_dir / "rules" / "verify.json")
    links = [("Rule translation", "rules_page")]
    if r_plan:
        links.append(("Product_Rules_Plan.xlsx", "file:rules/Product_Rules_Plan.xlsx"))
    if r_ver:
        links.append(("Verify_Rules.xlsx", "file:rules/Verify_Rules.xlsx"))
    if not catalog_done:
        st, summ, nxt = LOCKED, f"{nr} CPQ product rule / option constraint record(s).", "Needs the products loaded first (step 'Products, selling models...')."
    elif r_last and r_last.get("action") == "apply":
        c = r_last.get("created") or {}
        ok = c.get("Active models") and not r_last["errors"]
        summ = (f"Loaded {r_last['at'][:10]}: {c.get('Active models', 0)} active constraint model(s), "
                f"{c.get('ExpressionSetConstraintObj', 0)} product associations, {len(r_last['errors'])} error(s).")
        if ok:
            st, extra, nxt = _verified(r_ver, r_last)
            summ += extra
            nxt = nxt or "Open each bundle in the Revenue Cloud configurator and try its rules."
        else:
            st, nxt = ATTENTION, "Fix the errors shown, roll back and create again."
    else:
        tc = (r_plan or {}).get("counts") or {}
        st = NEXT
        summ = (f"Plan ready: {len((r_plan or {}).get('models', []))} constraint model(s); rules translated "
                f"{tc.get('Translated', 0)}, partly {tc.get('Partly', 0)}, manual {tc.get('Manual', 0)}."
                if r_plan else f"{nr} CPQ product rule / option constraint record(s) to translate.")
        if r_last and r_last.get("action") == "rollback":
            summ += f" Rolled back {r_last['at'][:10]}."
        if (r_plan or {}).get("warnings"):
            summ += (f" {len(r_plan['warnings'])} model(s) merge more than 5 bundles that share component products:"
                     " test those in the configurator first.")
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
    stages = pricing_stages(run_dir)
    if not catalog_done:
        st, summ, nxt = LOCKED, f"{npr} CPQ pricing record(s).", "Needs the products loaded first (step 'Products, selling models...')."
    elif p_last and p_last.get("action") == "apply":
        c = p_last.get("created") or {}
        pr = p_last.get("procedure") or {}
        cx = p_last.get("context") or {}
        made = c.get("PriceAdjustmentTier") or c.get("PricingProcedure")
        summ = (f"Loaded {p_last['at'][:10]}: {c.get('PriceAdjustmentTier', 0)} discount tier(s); "
                f"{len(cx.get('fields') or [])} custom field(s) added to the pricing context; pricing procedure copy "
                f"{'created' if c.get('PricingProcedure') else 'not created'} with {len(pr.get('added') or [])} price "
                f"rule(s) ({len(pr.get('tables') or [])} as decision tables), {len(pr.get('skipped') or [])} left for "
                f"manual work; {len(p_last['errors'])} error(s).")
        if not made or p_last["errors"]:
            st, nxt = ATTENTION, "Fix the errors shown, roll back and create again."
        elif not stages["tested"]:
            st, nxt = NEXT, "Test prices: sample quotes are priced through the org's procedure and the copy."
        elif not stages["test_ok"]:
            st, nxt = ATTENTION, ("Some test lines do not match CPQ: see the price test on the pricing page."
                                  if stages["test_lines"] else "The price test could not run: see the reason above.")
        elif not stages["active"]:
            st, nxt = NEXT, "Activate the copy (quotes still use the org's own procedure until step 4)."
        elif not stages["quotes_use_copy"]:
            st, nxt = NEXT, ("Use the copy for quotes: Revenue Settings then names it, and every quote in the org "
                             "is priced by it. Assign the permission set CPQ2RCA_Migrated_Fields to sales users and "
                             "add the migrated fields to the quote line editor first.")
        else:
            st, nxt = DONE, ("Quotes use the copy. Price a real quote to check, and add the rules marked manual. "
                             "Use the original again at any time.")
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
                "summary": summ, "next": nxt, "links": links,
                "stages": stages["list"] if p_last and p_last.get("action") == "apply" else []})

    # Approvals and quote documents (review; does not lock later steps)
    aps = [i for i in analysis.get("items", []) if i.get("type") in ("Approval Process", "Approval Rule")]
    terms = [i for i in analysis.get("items", []) if i.get("type") == "Quote Term"]
    ap_sum = (f"{len(aps)} approval process(es) or rule(s) to rebuild as Revenue Cloud flow approvals; quote document "
              f"template generated with {len(terms)} quote term(s)." if aps else
              f"No approval processes or rules found; quote document template generated with {len(terms)} term(s).")
    if rv.get("approvals"):
        out.append({"key": "approvals", "title": "Approvals and quote documents", "status": DONE,
                    "summary": ap_sum + f" Reviewed {str(rv['approvals'].get('at'))[:10]}.", "next": "",
                    "review": "approvals", "reviewed": rv.get("approvals"),
                    "links": [("Approvals and documents", "approvals_page")]})
    else:
        out.append({"key": "approvals", "title": "Approvals and quote documents", "status": NEXT, "summary": ap_sum,
                    "next": "Open Approvals and documents: check each approval and its Revenue Cloud rebuild, download "
                            "the quote document template, then mark the step reviewed.",
                    "review": "approvals", "reviewed": None,
                    "links": [("Approvals and documents", "approvals_page")]})

    # ---------------- Phase 2: data migration (accounts, opportunities, contracts, assets, orders, quotes)
    def _n(obj):
        p = run_dir / "extract" / f"txn__{obj}.json"
        try:
            return len(json.loads(p.read_text())) if p.exists() else 0
        except ValueError:
            return 0
    same = (tc or {}).get("same_org")
    out.append({"key": "accounts", "title": "Accounts and opportunities", "status": NOT_BUILT,
                "summary": f"{_n('Account')} account(s) and {_n('Opportunity')} opportunity(ies) behind live contracts "
                           "and open quotes.",
                "next": ("Same org: accounts and opportunities stay as they are." if same else
                         "Separate org: they must exist in Revenue Cloud first; today the tool matches accounts by "
                         "name (see the target check). Loading them is the first part of phase 2."),
                "links": [("Cut-over", "cutover")]})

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
                    "next": ("Needs the products loaded first (step 'Products, selling models...')." if not catalog_done else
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

    phase2 = {"accounts", "contracts", "reconcile"}
    p1 = [x for x in out if x["key"] not in phase2]
    p1_done = all(x["status"] == DONE for x in p1)
    for x in out:
        x["phase"] = 2 if x["key"] in phase2 else 1
        if x["phase"] == 2 and not p1_done and x["status"] != DONE:
            x["status"] = LOCKED
            x["next"] = "Phase 2 starts when every phase 1 (configuration) step is done."
    for i, st in enumerate(out, 1):
        st["n"] = i
    # the one step to work on now: the first that is neither done nor locked
    focus = next((x for x in out if x["status"] in (NEXT, ATTENTION, TODO)), None)
    if focus:
        focus["focus"] = True
    return out
