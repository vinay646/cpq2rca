"""Command line interface.

Examples
  cpq2rca run   --source sample                 --out runs/demo
  cpq2rca run   --source sf:my-cpq-sandbox      --out runs/acme-2026-11
  cpq2rca run   --source folder:/path/to/export --out runs/acme
  cpq2rca extract --source sf:alias --out runs/acme       (extract only)
  cpq2rca analyse --out runs/acme [--ai]                   (re-explain an extract)
  cpq2rca docs    --out runs/acme                          (rebuild Word/Excel)
  cpq2rca serve   [--runs runs] [--port 8080]              (web UI)

Token source: --source token with env SF_INSTANCE_URL and SF_ACCESS_TOKEN.
Web UI password: env CPQ2RCA_WEB_PASSWORD (required when --host is not localhost, unless tester mode).
Tester mode ("Connect Salesforce org" login): env SF_OAUTH_CLIENT_ID etc., see cpq2rca/web/oauth.py.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from pathlib import Path

SAMPLE = Path(__file__).resolve().parent / "sample_data" / "northwind"


def make_connector(source: str):
    from .connectors.mock import FolderConnector
    from .connectors.salesforce import SalesforceConnector

    if source == "sample":
        if not SAMPLE.exists():
            import runpy
            runpy.run_path(str(SAMPLE.parent / "generate.py"), run_name="__main__")
        return FolderConnector(SAMPLE)
    if source.startswith("folder:"):
        return FolderConnector(source.split(":", 1)[1])
    if source.startswith("sf:"):
        return SalesforceConnector.from_sf_cli(source.split(":", 1)[1])
    if source == "token":
        return SalesforceConnector(os.environ["SF_INSTANCE_URL"], os.environ["SF_ACCESS_TOKEN"])
    raise SystemExit(f"Unknown source '{source}'. Use sample | folder:PATH | sf:ALIAS | token")


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def serve(runs: str, host: str, port: int) -> None:
    """Start the web UI. Run outputs contain client data, so listening beyond
    this machine requires a password (CPQ2RCA_WEB_PASSWORD)."""
    from .web.app import create_app

    password = os.environ.get("CPQ2RCA_WEB_PASSWORD")
    tester_mode = bool(os.environ.get("SF_OAUTH_CLIENT_ID"))
    if tester_mode:
        print("Tester mode: users connect their own Salesforce org and see only their own runs.",
              file=sys.stderr)
        allowed = os.environ.get("CPQ2RCA_ALLOWED_USERS", "").strip()
        if not allowed:
            print("WARNING: CPQ2RCA_ALLOWED_USERS is not set, so NOBODY can connect yet. Set it to the testers' "
                  "emails, @domains or org IDs ('*' lets any Salesforce user connect).", file=sys.stderr)
        elif "*" in [a.strip() for a in allowed.split(",")]:
            print("WARNING: CPQ2RCA_ALLOWED_USERS is '*', so ANY Salesforce user can connect and run analyses on "
                  "this server.", file=sys.stderr)
        if not os.environ.get("CPQ2RCA_SECRET_KEY"):
            print("WARNING: CPQ2RCA_SECRET_KEY is not set: testers must reconnect after every restart.",
                  file=sys.stderr)
        if not password:
            print("Note: no CPQ2RCA_WEB_PASSWORD, so there is no admin login (/admin).", file=sys.stderr)
    if host not in LOCAL_HOSTS:
        if not password and not tester_mode:
            raise SystemExit(
                f"Refusing to serve on {host}: other machines could read client data. "
                "Set CPQ2RCA_WEB_PASSWORD to require a password, set up tester mode "
                "(SF_OAUTH_CLIENT_ID), or use --host 127.0.0.1."
            )
        print(f"WARNING: serving on {host} over plain HTTP. Put it behind HTTPS (a reverse proxy) "
              "so passwords, sessions and data are encrypted.", file=sys.stderr)
    create_app(runs, password=password).run(host=host, port=port)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="cpq2rca", description="CPQ to RCA migration tool - Phase 1")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "extract"):
        p = sub.add_parser(name)
        p.add_argument("--source", required=True)
        p.add_argument("--out", required=True)
        p.add_argument("--ai", action="store_true", help="polish explanations with Claude (needs API key)")
        p.add_argument("--logo", help="logo image for documents (default: bundled company logo)")
        p.add_argument("--no-transactions", action="store_true",
                       help="skip the detail of active contracts, subscriptions, assets and open quotes "
                            "(counts are still taken)")
    for name in ("analyse", "docs"):
        p = sub.add_parser(name)
        p.add_argument("--out", required=True)
        p.add_argument("--ai", action="store_true")
        p.add_argument("--logo")
    p = sub.add_parser("reconcile", help="compare Revenue Cloud after the load with the load files (read-only)")
    p.add_argument("--out", required=True, help="the run folder that holds load/")
    p.add_argument("--target", required=True, help="Revenue Cloud org: sf:ALIAS | token | folder:PATH")
    p.add_argument("--logo")
    p = sub.add_parser("resolve", help="check the Revenue Cloud org's catalog and fill in the load-file lookups "
                                       "(read-only)")
    p.add_argument("--out", required=True, help="the run folder that holds load/")
    p.add_argument("--target", required=True, help="Revenue Cloud org: sf:ALIAS | token | folder:PATH")
    p.add_argument("--logo")
    p = sub.add_parser("catalog", help="load the CPQ catalog into Revenue Cloud (plan / apply / rollback)")
    p.add_argument("action", choices=["plan", "apply", "rollback"])
    p.add_argument("--out", required=True, help="the run folder (holds the CPQ extract)")
    p.add_argument("--target", required=True, help="Revenue Cloud org: sf:ALIAS | token | folder:PATH")
    p.add_argument("--logo")
    p = sub.add_parser("rules", help="CPQ product rules -> Revenue Cloud constraint models (plan / apply / rollback)")
    p.add_argument("action", choices=["plan", "apply", "rollback"])
    p.add_argument("--out", required=True)
    p.add_argument("--target", help="Revenue Cloud org (apply / rollback): sf:ALIAS | token | folder:PATH")
    p.add_argument("--logo")
    p = sub.add_parser("pricing", help="CPQ discount schedules / price rules -> Revenue Cloud pricing "
                                       "(plan / apply / rollback / inspect)")
    p.add_argument("action", choices=["plan", "apply", "rollback", "inspect", "test", "activate", "deactivate",
                                      "use-copy", "use-original", "settings", "check-revision", "probe-revision", "check-context",
                                      "check-plans", "test-plan-route"])
    p.add_argument("--force", action="store_true",
                   help="activate / use-copy even though no passing price test followed the last pricing load")
    p.add_argument("--out", required=True)
    p.add_argument("--target", help="Revenue Cloud org (apply / rollback): sf:ALIAS | token | folder:PATH")
    p.add_argument("--logo")
    p = sub.add_parser("verify", help="check what the loads created in Revenue Cloud against CPQ (read-only)")
    p.add_argument("area", choices=["catalog", "rules"])
    p.add_argument("--out", required=True)
    p.add_argument("--target", required=True, help="Revenue Cloud org: sf:ALIAS | token | folder:PATH")
    p.add_argument("--logo")
    p = sub.add_parser("serve")
    p.add_argument("--runs", default="runs")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    from . import pipeline
    from .extract import extract

    def say(msg):
        print(f"  {msg}", file=sys.stderr)

    if args.cmd == "serve":
        serve(args.runs, args.host, args.port)
        return
    if args.cmd == "verify":
        from collections import Counter

        from . import verify
        from .model import Dataset

        out = Path(args.out)
        r = getattr(verify, args.area)(make_connector(args.target), Dataset(out, use_mapping=True), out, args.target,
                                       logo=args.logo)
        s = r["summary"]
        print(f"Verify {args.area}: {s['verdict']} | passed {s['passed']} failed {s['failed']} -> {out / args.area}")
        for a, v in s["by_area"].items():
            print(f"  {a}: {v}")
        for (a, chk, why), n in Counter((x["area"], x["check"], x["found"] if x["found"] in ("yes", "no", "model text not readable")
                                         else "differs") for x in r["checks"] if x["ok"] is False).most_common(15):
            print(f"  failed ({n}x) {a}: {chk} (found: {why})")  # no product codes or values in logs
        for x in r["checks"]:
            if x["check"] == "Model text readable":
                print(f"  model text readable: {x['found'] if x['found'] == 'no' else 'yes, ' + x['found']}")
        for e in r["errors"]:
            print(f"  note: {re.sub(r'of [A-Za-z0-9_]+', 'of a model', e)}")
        if s["failed"]:
            raise SystemExit(1)
        return
    if args.cmd == "rules":
        from collections import Counter

        from . import rules_load
        from .model import Dataset

        out = Path(args.out)
        s = rules_load.write_plan(Dataset(out, use_mapping=True), out, logo=args.logo)
        print(f"Product rules: {s['models']} constraint model(s) | rules {s['counts']} -> {out / 'rules'}")
        if s["warnings"]:
            print(f"  warning: {s['warnings']} model(s) merge more than {rules_load.MERGE_WARN} bundles "
                  "(see the plan's Models sheet)")
        plan = json.loads((out / "rules" / "plan.json").read_text())
        why = Counter(re.sub(r"'[^']*'|\b[A-Z0-9][A-Z0-9_-]{2,}\b", "X", n)  # reasons without names or codes
                      for it in [i for m in plan["all_models"] for i in m["items"]] + plan["unplaced"]
                      if it["status"] != "Translated" for n in it["notes"][:1])
        for n, k in why.most_common(8):
            print(f"  not translated ({k}x): {n}")
        if args.action != "plan":
            if not args.target:
                raise SystemExit("--target is required for apply and rollback")
            conn = make_connector(args.target)
            if args.action == "apply":
                r = rules_load.apply(conn, Dataset(out, use_mapping=True), out, args.target)
                print(f"Rules apply: created {r['created']} | errors {len(r['errors'])}")
            else:
                r = rules_load.rollback(conn, out, args.target)
                print(f"Rules rollback: deleted {r['deleted']} | errors {len(r['errors'])}")
            for (obj, msg), n in Counter((e["object"], e["error"]) for e in r["errors"]).most_common(10):
                print(f"  error ({n}x) {obj}: {msg[:300]}")
        return
    if args.cmd == "pricing":
        from collections import Counter

        from . import pricing_load
        from .model import Dataset

        out = Path(args.out)
        s = pricing_load.write_plan(Dataset(out, use_mapping=True), out, logo=args.logo)
        print(f"Pricing: {s['schedules']} discount schedule(s), {s['tiers']} tier record(s) | price rules "
              f"{s['rules']} | block prices {s['block_prices']} -> {out / 'pricing'}")
        plan = json.loads((out / "pricing" / "plan.json").read_text())
        mask = re.compile(r"(?<![A-Za-z_])'[^']*'|\b(?:equals|not equals|less than|greater than|starts with|contains)"
                          r" [^;]*")
        for i, r in enumerate(plan["rules"], 1):  # no rule names or values in logs: element, fields, kinds
            if r["status"] == "Not migrated":
                continue
            when = [mask.sub(lambda m: m.group(0).split(" ")[0] + " X" if " " in m.group(0) else "X", w)
                    for w in r["when"]]
            when = [re.sub(r"\(summary variable [^)]*\)", "(summary variable)", w) for w in when]
            what = [re.sub(r"(=|OverrideAmount|Percentage|Amount) [^,;)]+", r"\1 X", d)[:160] for d in r["design"]]
            print(f"  price rule {i}: {r['status']} | {r['element']} | {r.get('event')} | when {when} | sets {what}")
        if args.action == "inspect":
            r = pricing_load.inspect(make_connector(args.target))
            for p in r["procedures"]:
                print(f"  procedure {p['ApiName']} usage={p['UsageType']} active={bool(p['active_version'])} "
                      f"versions={p['versions']}{' (cpq2rca copy)' if p['ours'] else ''}")
            if r.get("base"):
                print(f"  base: {r['base']}")
            for line in r["outline"]:
                print(f"    {line}")
            for line in r.get("detail") or []:
                print(f"  step detail: {line}")
            print(f"  variables: {r.get('variables')}")
            for line in r.get("lookups") or []:
                print(f"  lookup: {line}")
            for line in r.get("recipes") or []:
                print(f"  {line}")
            for node, attrs in ((r.get("context") or {}).get("nodes") or {}).items():
                print(f"  context node {node}: {len(attrs)} tags: {', '.join(attrs)[:1500]}")
            if r.get("context"):
                print(f"  context keys: {r['context']['keys']}")
            for e in r["errors"]:
                print(f"  error: {e}")
            return
        if args.action == "check-context":
            r = pricing_load.context_check(make_connector(args.target), Dataset(out, use_mapping=True), out)
            print(f"Context check: {r.get('context')} for {r.get('procedure')}; {r.get('counts')}; "
                  f"mappings {r.get('mappings')}; errors {len(r['errors'])}")
            print(f"  ctx info: {r.get('context_info')} missing fields {r.get('missing_fields')}")
            for o, fs in (r.get("available") or {}).items():
                print(f"  ctx fields of {o}: {fs}")
            for x in r["fields"]:
                print(f"  ctx field {x['cpq_field']} ({x['cpq_object'] or 'quote or line'}; {', '.join(x['use'])}; "
                      f"{len(x['rules'])} rule(s)) -> tag {x['tag']} via {x['how']}; on context {x['on_context']} "
                      f"node {x['node']} attr {x['attribute']} tags {x['tags_on_attribute']}; filled from "
                      f"{x['filled_from']}; field in RCA {x['field_in_rca']}")
            for e in r["errors"]:
                print(f"  error: {e}")
            return
        if args.action == "test-plan-route":  # changes the org for minutes, then restores; prints no prices
            r = pricing_load.plan_route_test(make_connector(args.target), Dataset(out, use_mapping=True), out)
            for s in r["steps"]:
                print(f"  step: {s}")
            print(f"Plan route test: quote A priced by {r.get('quote_a_priced_by')}, quote B (plan -> copy) priced by "
                  f"{r.get('quote_b_priced_by')}; plan editable {r.get('plan_editable')}, restored {r.get('restored')}, "
                  f"test quotes deleted {r.get('quotes_deleted')}, errors {len(r['errors'])}")
            print(f"  {r.get('verdict', '')}")
            if r.get("b_over_a") is not None:
                print(f"  price ratios: B/A {r['b_over_a']}, A / sample price of the org's procedure "
                      f"{r.get('a_over_test_base')}")
            if r.get("no_field_access"):
                print(f"  left out, no field access for the API user: {', '.join(r['no_field_access'])}")
            for e in r["errors"]:
                print(f"  error: {e}")
            if any("RESTORE FAILED" in e for e in r["errors"]):
                raise SystemExit(1)
            return
        if args.action == "check-plans":  # read-only; prints object names, counts and field names, no values
            r = pricing_load.procedure_plans(make_connector(args.target), out)
            for obj, i in r["objects"].items():
                print(f"  {obj}: " + (f"available, {i.get('records')} record(s); fields {', '.join(i['fields'])}"
                                      if i.get("available") else "not in this org"))
            print(f"Procedure plans: uses a pricing procedure {r['uses_pricing_procedure']}, uses our copy "
                  f"{r['uses_our_copy']}, errors {len(r['errors'])}")
            print(f"  {r['verdict']}")
            for e in r["errors"]:
                print(f"  error: {e}")
            return
        if args.action == "probe-revision":
            r = pricing_load.revision_probe(make_connector(args.target), out)
            print(f"Revision probe: accepted {r.get('accepted')} kept {r.get('kept')} reordered {r.get('reordered')} "
                  f"deleted {r.get('deleted')} errors {len(r['errors'])}")
            if r.get("error"):
                print(f"  error: {r['error']}")
            for e in r["errors"]:
                print(f"  error: {e}")
            return
        if args.action == "check-revision":
            r = pricing_load.revision_check(make_connector(args.target), out)
            print(f"Revision check: {len(r['steps'])} step(s), policies {r.get('PriceRevisionPolicy_rows')}, "
                  f"index rates {r.get('IndexRate_rows')}, errors {len(r['errors'])}")
            for s in r["steps"]:
                print(f"  rev step {s['step']}: in copy {s['in_copy']}; missing {s['missing_in_copy']}; "
                      f"changed {s['changed_in_copy']}")
                print(f"  rev lookup: {s['lookup']}")
                print(f"  rev params: {s['base_params']}")
                print(f"  rev group: {s['group']} {s['group_condition']}")
            for m in r.get("recipe_mappings") or []:
                print(f"  rev mapping: {m}")
            for e in r["errors"]:
                print(f"  error: {e}")
            return
        if args.action in ("activate", "use-copy") and not args.force:
            from .steps import pricing_stages
            if not pricing_stages(out)["test_ok"]:
                raise SystemExit(f"Pricing {args.action} refused: run 'pricing test' first (every line must match CPQ "
                                 "after the last pricing apply), or pass --force if you have checked the prices yourself.")
        if args.action in ("use-copy", "use-original", "settings"):
            to = {"use-copy": "copy", "use-original": "base"}.get(args.action)
            r = pricing_load.revenue_settings(make_connector(args.target), out, to)
            print(f"Revenue Settings ({args.action}): before '{r.get('before')}' -> after '{r.get('after')}' "
                  f"changed={r.get('changed')} errors {len(r['errors'])}")
            for e in r["errors"]:
                print(f"  error: {e}")
            if r["errors"]:
                raise SystemExit(1)
            return
        if args.action in ("activate", "deactivate"):
            r = pricing_load.set_copy_active(make_connector(args.target), out, args.action == "activate")
            print(f"Pricing {args.action}: {r.get('procedure')} active={r.get('active')} errors {len(r['errors'])}")
            for e in r["errors"]:
                print(f"  error: {e}")
            return
        if args.action == "test":
            r = pricing_load.test_procedure(make_connector(args.target), Dataset(out, use_mapping=True), out)
            print(f"Pricing test: {len(r['lines'])} line(s), copy switched off again: {r.get('switched_off_again')}, "
                  f"errors {len(r['errors'])}")
            for ln in r["lines"]:  # no product codes or prices in logs
                print(f"  line {ln['line']} (quote {ln['quote']}): rule {ln['rule']}, {ln['case']} -> {ln['verdict']}; discount set by "
                      f"the rule: {ln['discount_set']}; copy price lower than base: "
                      f"{None if None in (ln['copy_net'], ln['base_net']) else ln['copy_net'] < ln['base_net']}; "
                      f"{ {k: v for k, v in ln['shape'].items() if k != 'waterfall'} }")
                print(f"    waterfall: {ln['shape']['waterfall']}")
            for k, v in (r.get("process_errors") or {}).items():
                print(f"  pricing errors ({k}): {re.sub(r'01t[0-9A-Za-z]{12,15}', '01t...', v)[:600]}")
            for x in r["notes"] + r["errors"]:
                print(f"  {'error' if x in r['errors'] else 'note'}: {re.sub(r'01t[0-9A-Za-z]{12,15}', '01t...', x)}")
            return
        if args.action != "plan":
            if not args.target:
                raise SystemExit("--target is required for apply and rollback")
            conn = make_connector(args.target)
            if args.action == "apply":
                r = pricing_load.apply(conn, Dataset(out, use_mapping=True), out, args.target)
                print(f"Pricing apply: created {r['created']} | schedules {r['schedules']} | refreshed "
                      f"{r['refreshed']} | errors {len(r['errors'])}")
                cx = r.get("context") or {}
                if cx:
                    print(f"  context: fields {[(x['field'], x['level']) for x in cx.get('fields') or []]} created "
                          f"{[c.get('type') + ' ' + c.get('name', '') for c in cx.get('created') or []]} reused "
                          f"{len(cx.get('reused') or [])} skipped {cx.get('skipped')} tags {cx.get('tags')}")
                    for x in cx.get("notes") or []:
                        print(f"  context note: {x}")
                pr = r.get("procedure") or {}
                if pr:
                    print(f"  procedure copy of {pr.get('base')} (inactive), rules inserted before "
                          f"{pr.get('inserted_before')}: {pr.get('created')}")
                    for i, a in enumerate(pr.get("added") or [], 1):  # no names or values in logs
                        print(f"  added rule {i}: formula {re.sub(r'[0-9.]+', 'N', a['formula'])}")
                    for i, t in enumerate(pr.get("tables") or [], 1):  # names and values stay out of logs
                        print(f"  lookup table {i}: {t.get('api')} rows {t.get('rows')} (skipped {t.get('skipped_rows')}) "
                              f"banded={t.get('banded')} done={t.get('done')} inputs={t.get('inputs')} "
                              f"matched={len(t.get('matched') or [])} dropped={t.get('dropped')} versions={t.get('versions')} api={t.get('api_version')}"
                              + (f" error: {re.sub(r'01t[0-9A-Za-z]{12,15}', '01t...', t['error'])}"
                                 if t.get("error") else ""))
                    for x in pr.get("repairs") or []:
                        print(f"  repair: {x}")
                    for i, a in enumerate(pr.get("skipped") or [], 1):
                        print(f"  skipped rule {i}: {re.sub(chr(39) + '[^' + chr(39) + ']*' + chr(39), 'X', a['reason'])}")
            else:
                r = pricing_load.rollback(conn, out, args.target)
                print(f"Pricing rollback: deleted {r['deleted']} | errors {len(r['errors'])}")
                for x in r.get("context_kept") or []:
                    print(f"  context: {x}")
            for (obj, msg), n in Counter((e["object"], e["error"]) for e in r["errors"]).most_common(10):
                print(f"  error ({n}x) {obj}: {msg[:300]}")
        return
    if args.cmd == "catalog":
        from . import catalog_load
        from .model import Dataset

        conn, out = make_connector(args.target), Path(args.out)
        if args.action == "plan":
            s = catalog_load.write_plan(conn, Dataset(out, use_mapping=True), out, args.target, logo=args.logo)
        elif args.action == "apply":
            s = catalog_load.apply(conn, Dataset(out, use_mapping=True), out, args.target)
        else:
            s = catalog_load.rollback(conn, out, args.target)
        if args.action in ("plan", "apply"):
            pl = s if args.action == "plan" else s["plan"]
            print(f"Catalog plan: products {pl['products']} | to create {pl['counts']}")
            print(f"  not in this load yet: {pl['not_yet']}")
            for n in pl["notes"]:
                print(f"  note: {n}")
        if args.action == "apply":
            print(f"Catalog apply: created {s['created']} | errors {len(s['errors'])}"
                  + (f" | {s['stopped']}" if s["stopped"] else ""))
        if args.action == "rollback":
            print(f"Catalog rollback: deleted {s['deleted']} | errors {len(s['errors'])} | selling models kept "
                  f"(still used) {s['kept_selling_models']}")
        from collections import Counter

        for (obj, msg), n in Counter((e["object"], e["error"]) for e in s.get("errors", [])).most_common(10):
            print(f"  error ({n}x) {obj}: {msg[:300]}")
        if args.action == "plan":
            print(f"Wrote {out / 'catalog' / 'Catalog_Load_Plan.xlsx'}")
        return
    if args.cmd == "resolve":
        from . import target

        r = target.check(make_connector(args.target), args.out, args.target, logo=args.logo)
        t, lk = r["target_org"], r["lookups"]
        print(f"Target: {t.get('edition') or ''}{' sandbox' if t.get('is_sandbox') else ''} | "
              f"{'same org as CPQ' if r['same_org'] else 'separate org from CPQ'} | price book "
              f"{'found' if r['catalog']['pricebook'] else 'NOT found'} | {len(r['catalog']['selling_models'])} "
              f"selling models, {r['catalog']['products']} products, {r['catalog']['price_book_entries']} "
              "price book entries")
        print(f"Lookups resolved {lk['resolved']} of {lk['total']} | load files ready to post "
              f"{r['resolved_files']} of {len(r['files'])} | required custom fields not set: "
              f"{len(r['required_custom_fields'])}")
        pm = r["product_match"]
        print(f"Product codes: {pm['cpq_products']} CPQ products {pm['by_status']} | in use on live business "
              f"{pm['in_use']} | {pm['target_only']} Revenue Cloud product codes not in CPQ")
        for g in r["catalog_gaps"][:10]:
            print(f"  to fix: {g}")
        for n in r["notes"]:
            print(f"  note: {n}")
        print(f"Wrote {Path(args.out) / 'Target_Check.xlsx'}")
        return
    if args.cmd == "reconcile":
        from . import reconcile

        r = reconcile.run(make_connector(args.target), args.out, args.target, logo=args.logo)
        s = r["summary"]
        print(f"Reconciliation: {s['verdict']} | orders {s['by_status']} | asset differences "
              f"{s['asset_mismatches']} of {s['assets_checked']} | quotes found {s['quotes_loaded']} of {s['quotes']}")
        for n in r["notes"]:
            print(f"  note: {n}")
        print(f"Wrote {Path(args.out) / 'Reconciliation.xlsx'}")
        return
    if args.cmd in ("run", "extract"):
        conn = make_connector(args.source)
        print(f"Extracting from {args.source} -> {args.out}")
        m = extract(conn, args.out, progress=say, transaction_detail=not args.no_transactions)
        print(f"Extracted {sum(o.get('count', 0) for o in m['objects'].values())} records "
              f"from {sum(1 for o in m['objects'].values() if o['status'] == 'extracted')} objects")
        if args.cmd == "extract":
            return
    if args.cmd in ("run", "analyse"):
        r = pipeline.analyse(args.out, ai=args.ai, progress=say)
        if r.get("load"):
            ls = r["load"]["summary"]
            print(f"Load files: {ls['orders']} orders ({ls['order_lines']} lines), {ls['quotes']} quotes "
                  f"{ls['by_status']} | {ls['lookups']} target values to look up -> {Path(args.out) / 'load'}")
            from collections import Counter

            errors = Counter(c["message"] for p in r["load"]["payloads"] for c in p["checks"] if c["level"] == "error")
            for m, n in errors.most_common(5):
                print(f"  dry-check error ({n}x): {m}")
            skipped = Counter(x["reason"].split(":")[0] for x in r["load"]["skipped"])
            if skipped:
                print(f"  not loaded: {dict(skipped)}")
        s = r["summary"]
        print(f"Explained {s['items']} items | complexity {s['complexity_rating']} | "
              f"effort ~{s['effort_days']} days | approach {s['by_approach']}")
        t = r.get("transactions")
        if t:
            ts = t["summary"]
            print(f"Cut-over readiness: {ts['contracts']} active contracts {ts['by_decision']} | "
                  f"{ts['quotes_to_recreate']} open quotes to close or recreate | "
                  f"recommended option {t['recommendation']['option']}")
            print(f"  contracts per reason: {ts['contract_flags']}")
            for w in t.get("warnings") or []:
                print(f"  warning: {w}")
    files = pipeline.build_documents(args.out, logo=getattr(args, "logo", None))
    for f in files:
        print(f"Wrote {f}")


if __name__ == "__main__":
    main()
