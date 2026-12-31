"""Flask web UI: start runs, browse explanations, findings and downloads.

Security:
  * Password protection (HTTP Basic auth) is switched on when a password is
    given or CPQ2RCA_WEB_PASSWORD is set. `cpq2rca serve` refuses to listen
    on anything but localhost without one, because runs contain client data.
  * POSTs from other sites are rejected (Origin/Referer check) so a page in
    the user's browser cannot start runs behind their back.
  * Run names are unique: starting a run never overwrites an existing one.
  * Job status is saved in each run folder (job.json) so it survives restarts.

Tester mode (SF_OAUTH_CLIENT_ID set, see web/oauth.py):
  * Testers click "Connect Salesforce org" and log in on Salesforce's own page.
    Tokens stay in server memory; the browser only holds a signed session id.
  * Each run records its owner (Salesforce org + user). Testers only see and
    open their own runs; everything else answers 404.
  * Testers can run against their connected org or the sample org only - not
    server folders, server CLI aliases or pasted tokens.
  * CPQ2RCA_WEB_PASSWORD becomes the admin password (/admin), which sees all runs.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import threading
import traceback
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, abort, flash, redirect, render_template, request, send_file, session, url_for

from .. import __version__, mapping, org_connections, pipeline
from ..catalog import BY_NAME, CATEGORY_ORDER
from ..report.branding import COMPANY, logo_path
from . import oauth

log = logging.getLogger(__name__)

JOBS: dict[str, dict] = {}
ORG_JOBS: dict[str, dict] = {}  # Connect orgs page: {slot: {"status", "message"}}
JOB_FILE = "job.json"
OWNER_FILE = "owner.json"
INTERNAL_FILES = {"step_job.json", "target.json", "reviews.json", "mapping.json", JOB_FILE, OWNER_FILE}
_LOCK = threading.Lock()
_NAME_RE = re.compile(r"[\w-][\w.-]{0,63}")  # no leading dot: blocks "." / ".." / hidden folders


def clean_run_name(raw: str | None) -> str:
    name = re.sub(r"[^\w.-]", "-", raw or "").lstrip(".-")[:64]
    return name or datetime.now().strftime("run-%Y%m%d-%H%M%S")


def nice_date(value) -> str:
    """'2026-12-29T06:43:31+00:00' -> '29 Dec 2026, 06:43 UTC'. Unparseable values are shown as they are."""
    if not value:
        return ""
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    tz = d.tzname() if d.tzinfo else ""
    tz = "UTC" if tz in ("UTC", "UTC+00:00") else tz
    return f"{d.day} {d:%b %Y, %H:%M}" + (f" {tz}" if tz else "")


def field_tabs(r: dict) -> list[dict]:
    """Tabs of the Fields page, in order; only those with content (at least one)."""
    rca = (r.get("rca_fields") or {}).get("rows") or []
    objs = (r.get("schema") or {}).get("objects") or {}
    tabs = []
    if rca:
        tabs.append({"key": "rca", "label": "RCA target fields",
                     "count": sum(1 for x in rca if x["importance"] != "Optional")})
    if objs:
        tabs.append({"key": "objects", "label": "Custom & twin fields",
                     "count": sum(len(v) for v in objs.values())})
    tabs.append({"key": "logic", "label": "Used by CPQ logic", "count": len(r.get("custom_fields") or [])})
    return tabs


REVIEW_KEYS = {"assess", "approvals"}


def _short_home(p: Path) -> str:
    """A path under the user's home folder shown as ~/... (no user names on screen)."""
    try:
        return str(Path("~") / Path(p).resolve().relative_to(Path.home().resolve()))
    except ValueError:
        return str(p)


def reviews(base: Path) -> dict:
    try:
        return json.loads((base / "reviews.json").read_text()) if (base / "reviews.json").exists() else {}
    except ValueError:
        return {}


def _conn_label(slot: str) -> str:
    o = (org_connections.public(slot) or {}).get("org") or {}
    return f"Connected Revenue Cloud org: {o.get('name') or 'see Connect orgs'} ({o.get('instance_url', '')})"


def create_app(runs_dir="runs", password: str | None = None,
               oauth_config: "oauth.OAuthConfig | None" = None) -> Flask:
    runs = Path(runs_dir).resolve()
    runs.mkdir(parents=True, exist_ok=True)
    app = Flask(__name__)
    app.jinja_env.globals.update(company=COMPANY, version=__version__)
    app.jinja_env.filters["nicedate"] = nice_date
    password = password or os.environ.get("CPQ2RCA_WEB_PASSWORD") or None
    cfg = oauth_config or oauth.OAuthConfig.from_env()
    tester_mode = cfg is not None
    app.config["PASSWORD_PROTECTED"] = bool(password)
    app.config["TESTER_MODE"] = tester_mode
    app.config["TESTER_AI"] = os.environ.get("CPQ2RCA_TESTER_AI", "").lower() in ("1", "true", "yes")

    secret = os.environ.get("CPQ2RCA_SECRET_KEY")
    if not secret:
        secret = secrets.token_hex(32)
        if tester_mode:
            log.warning("CPQ2RCA_SECRET_KEY is not set: testers must reconnect after every server restart.")
    app.secret_key = secret
    app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # mapping workbook uploads
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=bool(cfg and (cfg.callback_url or "").startswith("https://")))

    # Connected orgs, server side only: {connection id: tokens + identity}
    connections: dict[str, dict] = {}

    def viewer() -> dict | None:
        cid = session.get("conn")
        return connections.get(cid) if cid else None

    def is_admin() -> bool:
        return not tester_mode or bool(session.get("admin"))

    def owner_of(name: str) -> str | None:
        f = runs / name / OWNER_FILE
        try:
            return json.loads(f.read_text()).get("owner") if f.exists() else None
        except ValueError:
            return None

    def visible(name: str) -> bool:
        if is_admin():
            return True
        v = viewer()
        return bool(v) and owner_of(name) == oauth.owner_key(v)

    @app.context_processor
    def identity():
        return {"tester_mode": tester_mode, "viewer": viewer(), "is_admin": is_admin(),
                "cpq_conn": org_connections.public("cpq") if is_admin() else None,
                "rca_conn": org_connections.public("rca") if is_admin() else None,
                "admin_login": tester_mode and bool(password)}

    # ------------------------------------------------------------ security
    @app.before_request
    def require_password():
        if not password or tester_mode:  # in tester mode the password is the admin login
            return None
        auth = request.authorization
        given = (auth.password or "") if auth else ""
        if not hmac.compare_digest(given.encode(), password.encode()):
            return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="cpq2rca", charset="UTF-8"'})
        return None

    PUBLIC = {"home", "logo", "static", "connect", "oauth_callback", "admin_login", "guide", "guide_docx"}

    @app.before_request
    def require_identity():
        if not tester_mode or request.endpoint in PUBLIC or is_admin() or viewer():
            return None
        return redirect(url_for("home"))

    @app.before_request
    def same_origin_posts_only():
        if request.method != "POST":
            return None
        source = request.headers.get("Origin") or request.headers.get("Referer")
        if source and urlsplit(source).netloc != request.host:
            abort(403)
        return None

    # ------------------------------------------------------------ jobs
    def save_job(name: str) -> None:
        job = JOBS.get(name)
        d = runs / name
        if job and d.is_dir():
            tmp = d / f"{JOB_FILE}.tmp"  # readers (the page, a restart) never see a half-written file
            tmp.write_text(json.dumps(job, indent=1))
            tmp.replace(d / JOB_FILE)

    def read_job(name: str) -> dict | None:
        if name in JOBS:
            return JOBS[name]
        f = runs / name / JOB_FILE
        if _NAME_RE.fullmatch(name) and f.exists():
            try:
                return json.loads(f.read_text())
            except ValueError:
                return None
        return None

    # A job still marked "running" on disk was cut off by a server restart.
    for f in runs.glob(f"*/{JOB_FILE}"):
        try:
            j = json.loads(f.read_text())
        except ValueError:
            continue
        if j.get("status") == "running":
            j["status"] = "interrupted"
            j["error"] = "The server stopped before this run finished. Start it again."
            f.write_text(json.dumps(j, indent=1))
        if j.get("status") != "done":
            JOBS.setdefault(f.parent.name, j)

    def reserve_run(base: str) -> str:
        """Create a new, empty run folder and return its name. Never reuses an existing one."""
        with _LOCK:
            name, i = base, 2
            while True:
                try:
                    (runs / name).mkdir()
                    return name
                except FileExistsError:
                    name = f"{base[:58]}-{i}"
                    i += 1

    def run_path(name: str) -> Path:
        if not _NAME_RE.fullmatch(name):
            abort(404)
        p = runs / name
        if not p.is_dir() or not visible(name):
            abort(404)  # 404, not 403: do not reveal other testers' run names
        return p

    def load(name: str) -> dict:
        p = run_path(name) / "analysis.json"
        if not p.exists():
            abort(404)
        return json.loads(p.read_text())

    @app.route("/logo.png")
    def logo():
        lp = logo_path()
        return send_file(lp) if lp else ("", 404)

    @app.route("/")
    def home():
        items, broken = [], []
        if tester_mode and not is_admin() and not viewer():
            return render_template("home.html", runs=[], jobs={}, broken=[])
        for d in sorted(runs.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            a = d / "analysis.json"
            if d.is_dir() and a.exists() and visible(d.name):
                try:
                    full = json.loads(a.read_text())
                    s = full["summary"]
                    items.append({"name": d.name, "org": s["org"].get("org_name", ""),
                                  "when": s.get("extracted_at", ""), "items": s["items"],
                                  "rating": s["complexity_rating"], "days": s["effort_days"],
                                  **_progress(d, full)})
                except (ValueError, KeyError, TypeError, AttributeError) as e:
                    log.warning("Run %s has an unreadable analysis.json: %s", d.name, e)
                    broken.append(d.name)
        jobs = {n: j for n, j in JOBS.items() if (runs / n).is_dir() and visible(n)}
        ready = {k: bool(((org_connections.public(k) or {}).get("check") or {}).get("ok")) for k in ("cpq", "rca")}
        return render_template("home.html", runs=items, jobs=jobs, broken=broken, ready=ready)

    def _progress(d: Path, analysis: dict) -> dict:
        """Phase 1 progress of a run, for the runs list: steps done and the step to do next."""
        from .. import steps as steps_mod
        try:
            st = [x for x in steps_mod.steps(d, analysis) if x.get("phase") == 1]
        except Exception as e:  # noqa: BLE001 - the list must still show the run
            log.debug("Steps of %s unreadable: %s", d.name, e)
            return {"done": 0, "total": 0, "next_step": ""}
        nxt = next((x for x in st if x.get("focus")), None)
        return {"done": sum(1 for x in st if x["status"] == steps_mod.DONE), "total": len(st),
                "next_step": nxt["title"] if nxt else ""}

    @app.post("/runs")
    def start_run():
        from ..cli import make_connector

        kind = request.form.get("source", "sample")
        me = viewer()
        if tester_mode and not is_admin():
            # Testers may only use their own connected org or the sample org: the
            # other sources read server folders, server CLI logins or pasted tokens.
            if kind not in ("org", "sample"):
                abort(403)
            if request.form.get("ai") and not app.config["TESTER_AI"]:
                abort(403)
        if kind == "org" and not me:
            flash("Connect a Salesforce org first.")
            return redirect(url_for("home"))
        if kind == "conn" and not org_connections.public("cpq"):
            flash("Connect the CPQ org first (Connect orgs).")
            return redirect(url_for("orgs_page"))
        name = reserve_run(clean_run_name(request.form.get("name")))
        if request.form.get("rehearsal") and org_connections.public("rca"):
            (runs / name / "target.json").write_text(json.dumps(
                {"kind": "conn", "slot": "rca", "label": _conn_label("rca")}, indent=1))
        if tester_mode and me:
            (runs / name / OWNER_FILE).write_text(json.dumps(
                {"owner": oauth.owner_key(me), "username": me.get("username"),
                 "org_id": me.get("org_id"), "created": datetime.now().isoformat(timespec="seconds")}, indent=1))
        if kind == "org":
            source = "org"
        elif kind == "conn":
            source = "conn"
        elif kind == "sample":
            source = "sample"
        elif kind == "folder":
            source = "folder:" + request.form.get("folder", "")
        elif kind == "sf":
            source = "sf:" + request.form.get("alias", "")
        else:
            source = None
        JOBS[name] = {"status": "running", "log": [], "started": datetime.now().isoformat(timespec="seconds")}
        save_job(name)

        def work():
            job = JOBS[name]
            try:
                if source == "conn":
                    conn = org_connections.connector("cpq")
                elif source == "org":
                    from ..connectors.salesforce import SalesforceConnector
                    conn = SalesforceConnector(me["instance_url"], me["access_token"],
                                               token_refresher=lambda: oauth.refresh(cfg, me))
                elif source:
                    conn = make_connector(source)
                else:
                    from ..connectors.salesforce import SalesforceConnector
                    conn = SalesforceConnector(request_form["instance_url"], request_form["access_token"])
                pipeline.run_all(conn, runs / name, ai=bool(request_form.get("ai")),
                                 progress=lambda m: job["log"].append(m))
                job["status"] = "done"
            except Exception as e:  # noqa: BLE001
                job["status"] = "failed"
                job["error"] = f"{e.__class__.__name__}: {e}"
                job["log"].append(traceback.format_exc(limit=3))
            finally:
                job["finished"] = datetime.now().isoformat(timespec="seconds")
                save_job(name)

        request_form = dict(request.form)
        threading.Thread(target=work, daemon=True).start()
        return redirect(url_for("job", name=name))

    @app.route("/jobs/<name>")
    def job(name):
        if not _NAME_RE.fullmatch(name) or not visible(name):
            abort(404)
        j = read_job(name)
        if j and j["status"] == "done":
            return redirect(url_for("steps_page", name=name))
        return render_template("job.html", name=name, job=j)

    @app.route("/run/<name>")
    def dashboard(name):
        r = load(name)
        return render_template("dashboard.html", name=name, r=r, s=r["summary"], BY_NAME=BY_NAME,
                               files=[f.name for f in run_path(name).iterdir() if f.suffix in (".docx", ".xlsx")])

    @app.route("/run/<name>/items")
    def items(name):
        r = load(name)
        cat, appr, q = request.args.get("category"), request.args.get("approach"), (request.args.get("q") or "").lower()
        rows = [it for it in r["items"]
                if (not cat or it["category"] == cat) and (not appr or it["approach"] == appr)
                and (not q or q in json.dumps([it["name"], it["summary"], it["conditions"], it["actions"]]).lower())]
        cats = [c for c in CATEGORY_ORDER if any(it["category"] == c for it in r["items"])]
        return render_template("items.html", name=name, rows=rows, cats=cats, cat=cat, appr=appr, q=q, s=r["summary"])

    @app.route("/run/<name>/item/<path:item_id>")
    def item(name, item_id):
        r = load(name)
        by_id = {it["id"]: it for it in r["items"]}
        it = by_id.get(item_id) or abort(404)
        ext = run_path(name) / "extract"
        raw = []
        ids = [it["source"]["id"]] + it["source"]["children"]
        objs = {it["source"]["object"]} | {o for o in BY_NAME}
        wanted = set(ids)
        for o in objs:
            f = ext / f"{o}.json"
            if wanted and f.exists():
                for rec in json.loads(f.read_text()):
                    if rec["Id"] in wanted:
                        raw.append((o, rec))
                        wanted.discard(rec["Id"])
        return render_template("item.html", name=name, it=it, by_id=by_id, raw=raw, s=r["summary"])

    @app.route("/run/<name>/findings")
    def findings(name):
        r = load(name)
        return render_template("findings.html", name=name, r=r, s=r["summary"])

    @app.route("/run/<name>/cutover")
    def cutover(name):
        from ..transactions import DECISION_TEXT, QUOTE_TEXT

        r = load(name)
        tabs = [{"key": "contracts", "label": "Contracts"}, {"key": "quotes", "label": "Open quotes"},
                {"key": "lines", "label": "Contract lines"}, {"key": "assets", "label": "Owned assets"}]
        rd = r.get("transactions")
        if rd:
            for t in tabs:
                t["count"] = len(rd[t["key"]])
        load_files = r.get("load")
        if load_files:
            tabs.append({"key": "load", "label": "Load files", "count": len(load_files["payloads"])})
        tc_file = run_path(name) / "target_check.json"
        target_check = json.loads(tc_file.read_text()) if tc_file.exists() else None
        recon_file = run_path(name) / "reconciliation.json"
        recon = json.loads(recon_file.read_text()) if recon_file.exists() else None
        if recon:
            tabs.append({"key": "recon", "label": "Reconciliation", "count": len(recon["orders"])})
        tab = request.args.get("tab")
        if tab not in {t["key"] for t in tabs}:
            tab = "contracts"
        decision = request.args.get("decision", "")
        return render_template("cutover.html", name=name, r=r, s=r["summary"], rd=rd, tabs=tabs, tab=tab,
                               load=load_files, recon=recon, tc=target_check,
                               decision=decision, DECISION_TEXT=DECISION_TEXT, QUOTE_TEXT=QUOTE_TEXT)

    @app.route("/run/<name>/steps")
    def steps_page(name):
        from .. import steps as steps_mod

        r = load(name)
        st = steps_mod.steps(run_path(name), r)
        done = sum(1 for x in st if x["status"] == steps_mod.DONE)
        return render_template("steps.html", name=name, r=r, s=r["summary"], steps=st, done=done,
                               target=read_target(name), action=read_action(name), ACTIONS=STEP_ACTIONS,
                               GUIDE=__import__("cpq2rca.user_guide", fromlist=["ANCHORS"]).ANCHORS)

    # ------------------------------------------------- step actions against the Revenue Cloud org
    STEP_ACTIONS = {"resolve": "Check the Revenue Cloud org", "catalog_plan": "Plan the catalog load",
                    "catalog_apply": "Create the catalog in Revenue Cloud",
                    "catalog_rollback": "Roll back the catalog (and its product rules)",
                    "catalog_verify": "Verify the catalog against CPQ",
                    "rules_plan": "Translate the product rules", "rules_apply": "Create the constraint models",
                    "rules_verify": "Verify the constraint models against CPQ",
                    "rules_rollback": "Roll back the constraint models", "pricing_plan": "Plan the pricing",
                    "pricing_apply": "Create discount tiers, context fields and the pricing procedure copy",
                    "pricing_check_context": "Check the pricing context",
                    "pricing_test": "Test prices with sample quotes",
                    "pricing_activate": "Activate the pricing procedure copy",
                    "pricing_deactivate": "Deactivate the pricing procedure copy",
                    "pricing_settings": "Read which procedure quotes use",
                    "pricing_use_copy": "Use the copy for quotes (Revenue Settings)",
                    "pricing_use_original": "Use the org's own procedure for quotes (Revenue Settings)",
                    "pricing_check_revision": "Check the renewal price increase step",
                    "pricing_check_plans": "Check for procedure plans (instead of Revenue Settings)",
                    "pricing_rollback": "Roll back the pricing",
                    "reconcile": "Reconcile"}
    PRICING_GATED = {"pricing_activate", "pricing_use_copy"}  # only after a passing price test
    # pricing_test switches an inactive copy on for the test, then off again: it changes the org briefly
    WRITES = {"catalog_apply", "catalog_rollback", "rules_apply", "rules_rollback", "pricing_apply",
              "pricing_rollback", "pricing_test", "pricing_activate", "pricing_deactivate", "pricing_use_copy",
              "pricing_use_original"}

    @app.route("/run/<name>/pricing")
    def pricing_page(name):
        from .. import pricing_load
        from ..model import Dataset

        r = load(name)
        tr = pricing_load.translate(Dataset(run_path(name), use_mapping=True))
        p = run_path(name) / "pricing"
        from ..steps import pricing_stages
        last = read_json(p / "last_result.json")
        return render_template("pricing.html", name=name, r=r, s=r["summary"], tr=tr, last=last,
                               stages=pricing_stages(run_path(name)), test=read_json(p / "procedure_test.json"),
                               rs=read_json(p / "revenue_settings.json"), cc=read_json(p / "context_check.json"),
                               rev=read_json(p / "revision_check.json"))

    @app.route("/run/<name>/rules")
    def rules_page(name):
        from .. import rules_load
        from ..model import Dataset

        r = load(name)
        tr = rules_load.translate(Dataset(run_path(name), use_mapping=True))
        last = read_json(run_path(name) / "rules" / "last_result.json")
        return render_template("rules.html", name=name, r=r, s=r["summary"], tr=tr, last=last)

    def read_json(p: Path):
        try:
            return json.loads(p.read_text()) if p.exists() else None
        except ValueError:
            return None

    def read_target(name: str) -> dict | None:
        f = run_path(name) / "target.json"
        try:
            return json.loads(f.read_text()) if f.exists() else None
        except ValueError:
            return None

    def read_action(name: str) -> dict | None:
        j = JOBS.get(f"{name}:step")
        if j:
            return j
        f = run_path(name) / "step_job.json"
        try:
            return json.loads(f.read_text()) if f.exists() else None
        except ValueError:
            return None

    @app.post("/run/<name>/target")
    def set_target(name):
        base = run_path(name)
        kind = request.form.get("kind", "")
        me = viewer()
        if kind == "practice":
            from .. import practice_org
            practice_org.create(base)
            t = {"kind": "practice", "label": "Practice Revenue Cloud org (offline, inside this run)"}
        elif kind == "org" and me:
            t = {"kind": "org", "label": f"My connected org ({me.get('instance_url', '')})"}
        elif kind == "conn" and is_admin() and org_connections.public("rca"):
            t = {"kind": "conn", "slot": "rca", "label": _conn_label("rca")}
        elif kind == "sf" and is_admin() and re.fullmatch(r"[A-Za-z0-9_.@-]{1,80}", request.form.get("alias", "")):
            t = {"kind": "sf", "alias": request.form["alias"], "label": f"Salesforce CLI alias {request.form['alias']}"}
        else:
            abort(400)
        (base / "target.json").write_text(json.dumps(t, indent=1))
        flash(f"Revenue Cloud org set: {t['label']}")
        return redirect(url_for("steps_page", name=name))

    def target_connector(name: str, t: dict, me):
        from ..cli import make_connector
        if t["kind"] == "practice":
            return make_connector(f"folder:{run_path(name) / 'practice_org'}")
        if t["kind"] == "org":
            if not me:
                raise RuntimeError("Connect your Salesforce org again (the login has expired)")
            from ..connectors.salesforce import SalesforceConnector
            return SalesforceConnector(me["instance_url"], me["access_token"],
                                       token_refresher=lambda: oauth.refresh(cfg, me))
        if t["kind"] == "sf" and is_admin():
            return make_connector(f"sf:{t['alias']}")
        if t["kind"] == "conn" and is_admin():
            return org_connections.connector(t["slot"])
        raise RuntimeError("Choose the Revenue Cloud org first")

    @app.post("/run/<name>/action/<action>")
    def step_action(name, action):
        base = run_path(name)
        if action not in STEP_ACTIONS:
            abort(404)
        t = read_target(name)
        if not t:
            flash("Choose the Revenue Cloud org first.")
            return redirect(url_for("steps_page", name=name))
        if action in WRITES and request.form.get("confirm") != "yes":
            flash("Tick the confirmation box to change the Revenue Cloud org.")
            return redirect(url_for("steps_page", name=name))
        if action in PRICING_GATED:
            from ..steps import pricing_stages
            if not pricing_stages(base)["test_ok"]:
                flash("Test prices first: the copy can be activated and used for quotes only after a price test "
                      "since the last pricing load matched CPQ on every line.")
                return redirect(url_for("steps_page", name=name))
        running = read_action(name)
        if running and running.get("status") == "running":
            flash("Another step is still running.")
            return redirect(url_for("steps_page", name=name))
        me = viewer()
        key = f"{name}:step"
        JOBS[key] = {"status": "running", "action": action, "label": STEP_ACTIONS[action], "target": t["label"],
                     "log": [], "started": datetime.now().isoformat(timespec="seconds")}

        def save():
            tmp = base / "step_job.json.tmp"  # readers never see a half-written file
            tmp.write_text(json.dumps(JOBS[key], indent=1, default=str))
            tmp.replace(base / "step_job.json")

        save()

        def work():
            import contextlib
            import io

            from .. import catalog_load, pricing_load, reconcile, rules_load, target
            from ..model import Dataset
            job = JOBS[key]
            buf = io.StringIO()
            try:
                conn = target_connector(name, t, me)
                with contextlib.redirect_stdout(buf):
                    if action == "resolve":
                        r = target.check(conn, base, t["label"])
                        job["log"].append(f"Lookups resolved {r['lookups']['resolved']} of {r['lookups']['total']}; "
                                          f"CPQ products in Revenue Cloud: {r['product_match']['by_status']}")
                    elif action == "catalog_plan":
                        r = catalog_load.write_plan(conn, Dataset(base, use_mapping=True), base, t["label"])
                        job["log"].append(f"To create: {r['counts']}")
                        job["log"] += [f"note: {n}" for n in r["notes"]]
                    elif action == "catalog_apply":
                        r = catalog_load.apply(conn, Dataset(base, use_mapping=True), base, t["label"])
                        catalog_load.write_plan(conn, Dataset(base, use_mapping=True), base, t["label"])
                        job["log"].append(f"Created: {r['created']}")
                        job["log"] += [f"error: {e['object']} {e['source']}: {e['error']}" for e in r["errors"][:50]]
                    elif action in ("catalog_verify", "rules_verify"):
                        from .. import verify
                        area = action.split("_")[0]
                        r = getattr(verify, area)(conn, Dataset(base, use_mapping=True), base, t["label"])
                        s = r["summary"]
                        job["log"].append(f"{s['verdict']}: {s['passed']} passed, {s['failed']} failed")
                        job["log"] += [f"{a}: {v['passed']} passed, {v['failed']} failed" for a, v in s["by_area"].items()]
                        job["log"] += [f"failed: {x['item']} - {x['check']}: expected {x['expected']}, found {x['found']}"
                                       for x in r["checks"] if x["ok"] is False][:50]
                        job["log"] += [f"note: {e}" for e in r["errors"]]
                    elif action == "rules_plan":
                        r = rules_load.write_plan(Dataset(base, use_mapping=True), base)
                        job["log"].append(f"{r['models']} constraint model(s); rules {r['counts']}")
                    elif action == "rules_apply":
                        rules_load.write_plan(Dataset(base, use_mapping=True), base)
                        r = rules_load.apply(conn, Dataset(base, use_mapping=True), base, t["label"])
                        job["log"].append(f"Created: {r['created']}")
                        job["log"] += [f"error: {e['source']}: {e['error']}" for e in r["errors"][:50]]
                    elif action == "rules_rollback":
                        r = rules_load.rollback(conn, base, t["label"])
                        job["log"].append(f"Deleted: {r['deleted']}")
                        job["log"] += [f"error: {e['object']} {e['id']}: {e['error']}" for e in r["errors"][:50]]
                    elif action == "pricing_plan":
                        r = pricing_load.write_plan(Dataset(base, use_mapping=True), base)
                        job["log"].append(f"{r['schedules']} discount schedule(s), {r['tiers']} tier(s); "
                                          f"price rules {r['rules']}")
                    elif action == "pricing_apply":
                        pricing_load.write_plan(Dataset(base, use_mapping=True), base)
                        r = pricing_load.apply(conn, Dataset(base, use_mapping=True), base, t["label"])
                        job["log"].append(f"Created: {r['created']}")
                        job["log"] += [f"{m} tiers: {how}" for m, how in r["schedules"].items()]
                        cx = r.get("context") or {}
                        job["log"] += [f"Context: {x['field']} ({x['level']}) -> tag {x['tag']} on {x['node']}"
                                       for x in cx.get("fields") or []]
                        job["log"] += [f"Context: created {c.get('type')} {c.get('name', '')}"
                                       for c in cx.get("created") or []]
                        if cx.get("reused"):
                            job["log"].append(f"Context: {len(cx['reused'])} item(s) already there, reused")
                        job["log"] += [f"Context: not added {x['field']} ({x['reason']})" for x in cx.get("skipped") or []]
                        pr = r.get("procedure") or {}
                        job["log"] += [f"Pricing procedure: added {a['rule']}" for a in pr.get("added") or []]
                        job["log"] += [f"Decision table {t.get('api')}: {t.get('rows')} row(s), {', '.join(t.get('done') or [])}"
                                       + (f"; error: {t['error']}" if t.get("error") else "")
                                       for t in pr.get("tables") or []]
                        job["log"] += [f"Changed in the copy: {x}" for x in pr.get("repairs") or []]
                        job["log"] += [f"Pricing procedure: manual {a['rule']} ({a['reason']})"
                                       for a in pr.get("skipped") or []]
                        job["log"] += [f"Refreshed decision table {x}" for x in r["refreshed"]]
                        job["log"] += [f"error: {e['source']}: {e['error']}" for e in r["errors"][:50]]
                    elif action == "pricing_rollback":
                        r = pricing_load.rollback(conn, base, t["label"])
                        job["log"].append(f"Deleted: {r['deleted']}")
                        job["log"] += [f"Context: {x}" for x in r.get("context_kept") or []]
                        job["log"] += [f"error: {e.get('object')} {e.get('id', '')}: {e.get('error')}"
                                       for e in r["errors"][:50]]
                    elif action == "pricing_check_context":
                        r = pricing_load.context_check(conn, Dataset(base, use_mapping=True), base)
                        job["log"].append(f"Context {r.get('context')} used by {r.get('procedure')}")
                        for x in r["fields"]:
                            job["log"].append(
                                f"{x['cpq_field']}: tag {x['tag'] or '(none)'} ({x['how'] or 'no match'}); "
                                f"{'on ' + str(x['node']) if x['on_context'] else 'NOT on the context'}; filled on "
                                f"quotes from {x['filled_from'] or 'nothing'}")
                        job["log"] += [f"error: {e}" for e in r["errors"]]
                    elif action == "pricing_test":
                        r = pricing_load.test_procedure(conn, Dataset(base, use_mapping=True), base)
                        ok = sum(1 for x in r["lines"] if str(x.get("verdict", "")).startswith("match"))
                        job["log"].append(f"{ok} of {len(r['lines'])} sample line(s) match CPQ")
                        job["log"] += [f"Line {x['line']}: rule {x['rule']}, {x['case']} -> {x['verdict']}"
                                       for x in r["lines"]]
                        job["log"] += [f"note: {n}" for n in r.get("notes") or []]
                        job["log"] += [f"error: {e}" for e in r["errors"]]
                    elif action in ("pricing_activate", "pricing_deactivate"):
                        r = pricing_load.set_copy_active(conn, base, action == "pricing_activate")
                        job["log"].append(f"{r.get('procedure')}: active = {r.get('active')}")
                        job["log"] += [f"error: {e}" for e in r["errors"]]
                    elif action in ("pricing_settings", "pricing_use_copy", "pricing_use_original"):
                        to = {"pricing_use_copy": "copy", "pricing_use_original": "base"}.get(action)
                        r = pricing_load.revenue_settings(conn, base, to)
                        job["log"].append(f"Quotes used: {r.get('before')}; now: {r.get('after')}")
                        job["log"] += [f"error: {e}" for e in r["errors"]]
                    elif action == "pricing_check_plans":
                        r = pricing_load.procedure_plans(conn, base)
                        for obj, i in r["objects"].items():
                            job["log"].append(f"{obj}: " + (f"available, {i.get('records')} record(s)"
                                                            if i.get("available") else "not in this org"))
                        job["log"].append(r["verdict"])
                        job["log"] += [f"error: {e}" for e in r["errors"]]
                    elif action == "pricing_check_revision":
                        r = pricing_load.revision_check(conn, base)
                        for s_ in r["steps"]:
                            lk = s_["lookup"]
                            job["log"].append(f"{s_['step']}: missing in the copy {s_['missing_in_copy'] or 'nothing'}; "
                                              f"lookup table {lk.get('name')} {lk.get('status')}, inputs "
                                              f"{', '.join(lk.get('inputs') or [])}")
                        job["log"].append(f"Index rates in the org: {r.get('IndexRate_rows')}")
                        job["log"] += [f"error: {e}" for e in r["errors"]]
                    elif action == "catalog_rollback":
                        r = catalog_load.rollback(conn, base, t["label"])
                        catalog_load.write_plan(conn, Dataset(base, use_mapping=True), base, t["label"])
                        job["log"].append(f"Deleted: {r['deleted']}")
                        job["log"] += [f"error: {e['object']} {e['id']}: {e['error']}" for e in r["errors"][:50]]
                    else:
                        r = reconcile.run(conn, base, t["label"])
                        job["log"].append(f"Reconciliation: {r['summary']['verdict']}")
                job["status"] = "failed" if any(x.startswith("error:") for x in job["log"]) else "done"
            except (Exception, SystemExit) as e:  # noqa: BLE001
                job["status"] = "failed"
                job["error"] = f"{e.__class__.__name__}: {e}"
                log.warning("Step %s on %s failed: %s", action, name, traceback.format_exc(limit=3))
            finally:
                job["log"] += [ln for ln in buf.getvalue().splitlines() if ln.strip()]
                job["finished"] = datetime.now().isoformat(timespec="seconds")
                save()

        threading.Thread(target=work, daemon=True).start()
        return redirect(url_for("steps_page", name=name))

    # ------------------------------------------------- Migration mapping (review every item and field)
    def who() -> str:
        v = viewer()
        return (v or {}).get("username") or ("admin" if tester_mode else "local user")

    @app.route("/run/<name>/mapping")
    def mapping_page(name):
        r = load(name)
        m = mapping.rows(run_path(name), r)
        tab = "fields" if request.args.get("tab") == "fields" else "items"
        return render_template("mapping.html", name=name, r=r, s=r["summary"], m=m, tab=tab,
                               decisions=mapping.DECISIONS, statuses=mapping.STATUSES,
                               targets=sorted({x["suggested"] for x in m["items"] if x["suggested"]}),
                               categories=sorted({x["category"] for x in m["items"]}))

    @app.post("/run/<name>/mapping")
    def mapping_save(name):
        base = run_path(name)
        kind = "field" if request.form.get("kind") == "field" else "item"
        bulk = request.form.get("bulk")
        sel = set(request.form.getlist("sel"))
        keys = request.form.getlist("key")
        ups = {}
        for k in keys:
            row = {f: request.form.get(f"{f}|{k}", "") for f in ("target", "decision", "owner", "status", "comment")}
            orig = {f: request.form.get(f"o_{f}|{k}", "") for f in row}
            if bulk and k in sel:
                if bulk == "approve":
                    row["status"] = "Approved"
                elif bulk == "review":
                    row["status"] = "In review"
                elif bulk in mapping.DECISIONS:
                    row["decision"] = bulk
                if bulk == "owner":
                    row["owner"] = request.form.get("bulk_owner", "")
                ups[k] = row
            elif row != orig:
                ups[k] = row
        n = mapping.save(base, kind, ups, who())
        flash(f"Saved {n} change(s)." if n else "Nothing changed.")
        return redirect(url_for("mapping_page", name=name, tab="fields" if kind == "field" else "items"))

    @app.route("/run/<name>/mapping.xlsx")
    def mapping_xlsx(name):
        base = run_path(name)
        p = mapping.write_xlsx(base, load(name), base / "mapping" / "Migration_Mapping.xlsx", logo=logo_path())
        return send_file(p, as_attachment=True, download_name=f"{name}-Migration_Mapping.xlsx")

    @app.post("/run/<name>/mapping/import")
    def mapping_import(name):
        base = run_path(name)
        f = request.files.get("file")
        if not f or not f.filename.lower().endswith(".xlsx"):
            flash("Choose the mapping workbook (.xlsx).")
        else:
            try:
                r = mapping.import_xlsx(base, f.stream, who())
                flash(f"Imported: {r['items']} item and {r['fields']} field change(s)."
                      + (" Problems: " + "; ".join(r["errors"][:5]) if r["errors"] else ""))
            except Exception as e:  # noqa: BLE001 - unreadable workbook, shown to the user
                flash(f"Could not read the workbook: {e.__class__.__name__}")
        return redirect(url_for("mapping_page", name=name))

    @app.route("/run/<name>/approvals")
    def approvals_page(name):
        r = load(name)
        base = run_path(name)
        from .. import doc_template
        from ..model import Dataset
        tp = doc_template.write(Dataset(base), base, logo_path())
        aps = [i for i in r["items"] if i["type"] in ("Approval Process", "Approval Rule", "Approval Chain")]
        auto = read_json(base / "extract" / "_automation.json") or {}
        return render_template("approvals.html", name=name, r=r, s=r["summary"], aps=aps, tp=tp,
                               auto_status=(r["summary"].get("automation") or {}).get("status")
                               or ("read" if auto else "not_available"),
                               auto_errors=[e for e in auto.get("errors", []) if e.startswith("Approval")],
                               reviewed=reviews(base).get("approvals"))

    @app.post("/run/<name>/review/<key>")
    def mark_reviewed(name, key):
        base = run_path(name)
        if key not in REVIEW_KEYS:
            abort(404)
        data = reviews(base)
        if request.form.get("undo"):
            data.pop(key, None)
        else:
            data[key] = {"by": who(), "at": datetime.now().isoformat(timespec="seconds")}
        (base / "reviews.json").write_text(json.dumps(data, indent=1))
        return redirect(request.form.get("back") or url_for("steps_page", name=name))

    @app.route("/run/<name>/fields")
    def fields(name):
        r = load(name)
        tabs = field_tabs(r)
        tab = request.args.get("tab")
        if tab not in {t["key"] for t in tabs}:
            tab = tabs[0]["key"]
        return render_template("fields.html", name=name, r=r, s=r["summary"], tabs=tabs, tab=tab)

    @app.route("/run/<name>/download/<path:fname>")
    def download(name, fname):
        base = run_path(name)
        allowed = {f.name: f for f in base.iterdir()
                   if f.suffix in (".docx", ".xlsx", ".json") and f.name not in INTERNAL_FILES}
        if fname == "extract.zip":
            import io
            import zipfile
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for f in (base / "extract").glob("*.json"):
                    z.write(f, f"extract/{f.name}")
            buf.seek(0)
            return send_file(buf, as_attachment=True, download_name=f"{name}-extract.zip")
        if fname == "load.zip" and (base / "load").is_dir():
            import io
            import zipfile
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for f in sorted((base / "load").rglob("*")):
                    if f.is_file():
                        z.write(f, f"load/{f.relative_to(base / 'load')}")
            buf.seek(0)
            return send_file(buf, as_attachment=True, download_name=f"{name}-load-files.zip")
        if fname.startswith("pricing/decision_tables/") and fname.endswith(".csv") and "/.." not in fname \
                and (base / fname).is_file():
            return send_file(base / fname, as_attachment=True)
        if fname == "documents/Quote_Document_Template.docx" and (base / fname).is_file():
            return send_file(base / fname, as_attachment=True, download_name=f"{name}-Quote_Document_Template.docx")
        if fname in ("catalog/Catalog_Load_Plan.xlsx", "rules/Product_Rules_Plan.xlsx", "pricing/Pricing_Plan.xlsx",
                     "catalog/Verify_Catalog.xlsx", "rules/Verify_Rules.xlsx") and (base / fname).is_file():
            return send_file(base / fname, as_attachment=True)
        if fname not in allowed:
            abort(404)
        return send_file(allowed[fname], as_attachment=True)

    # ------------------------------------------------- Connect orgs (CPQ source + Revenue Cloud target)
    def admin_only():
        if not is_admin():
            abort(403)

    def org_job(slot: str, fn, done_msg: str):
        ORG_JOBS[slot] = {"status": "running", "message": "Working..."}

        def work():
            try:
                fn()
                r = org_connections.check(slot)
                ORG_JOBS[slot] = {"status": "done" if r["ok"] else "failed",
                                  "message": done_msg if r["ok"] else "Connected, but some checks failed: see below."}
            except Exception as e:  # noqa: BLE001 - shown on the page
                ORG_JOBS[slot] = {"status": "failed", "message": str(e)[:400]}
        threading.Thread(target=work, daemon=True).start()

    @app.route("/run/<name>/overview")
    def overview(name):
        from .. import overview as ov
        from ..model import Dataset
        base = run_path(name)
        o = ov.build(Dataset(base), load(name))
        if not (base / "How_Your_CPQ_Org_Works.docx").exists():
            ov.write(Dataset(base), load(name), base)
        return render_template("overview.html", name=name, o=o)

    @app.route("/guide")
    def guide():
        from .. import user_guide
        return render_template("guide.html", parts=user_guide.PARTS, fmt=user_guide.html)

    @app.route("/guide.docx")
    def guide_docx():
        import tempfile

        from .. import user_guide
        p = user_guide.write_docx(Path(tempfile.mkdtemp()) / "CPQ2RCA_User_Guide.docx")
        return send_file(p, as_attachment=True, download_name="CPQ2RCA_User_Guide.docx")

    @app.route("/orgs")
    def orgs_page():
        admin_only()
        slots = [{"key": k, "title": v, "conn": org_connections.public(k), "job": ORG_JOBS.get(k)}
                 for k, v in org_connections.SLOTS.items()]
        return render_template("orgs.html", slots=slots, sf=bool(org_connections.sf_cli()),
                               aliases=org_connections.sf_aliases() if org_connections.sf_cli() else [],
                               busy=any((s["job"] or {}).get("status") == "running" for s in slots),
                               store=_short_home(org_connections.home()), where_secret=org_connections.where_secret)

    @app.post("/orgs/<slot>/connect")
    def orgs_connect(slot):
        admin_only()
        if slot not in org_connections.SLOTS:
            abort(404)
        how = request.form.get("method")
        try:
            if how == "browser":
                env, dom = request.form.get("env", "production"), request.form.get("domain", "")
                org_job(slot, lambda: org_connections.browser_login(slot, env, dom), "Logged in and checked.")
            elif how == "sfdx":
                org_connections.save_auth_url(slot, request.form.get("auth_url", ""))
                org_job(slot, lambda: None, "Connected and checked.")
            elif how == "sf":
                org_connections.save_alias(slot, request.form.get("alias", ""))
                org_job(slot, lambda: None, "Connected and checked.")
            else:
                abort(400)
        except ValueError as e:
            flash(str(e))
        return redirect(url_for("orgs_page"))

    @app.post("/orgs/<slot>/check")
    def orgs_check(slot):
        admin_only()
        if slot not in org_connections.SLOTS or not org_connections.public(slot):
            abort(404)
        org_job(slot, lambda: None, "Checked.")
        return redirect(url_for("orgs_page"))

    @app.post("/orgs/<slot>/forget")
    def orgs_forget(slot):
        admin_only()
        if slot not in org_connections.SLOTS:
            abort(404)
        org_connections.forget(slot)
        ORG_JOBS.pop(slot, None)
        flash(f"{org_connections.SLOTS[slot]}: connection removed from this computer.")
        return redirect(url_for("orgs_page"))

    # ------------------------------------------------- Salesforce connect (tester mode)
    def callback_url() -> str:
        return cfg.callback_url or url_for("oauth_callback", _external=True)

    @app.route("/connect")
    def connect():
        if not tester_mode:
            abort(404)
        try:
            host = oauth.login_host(request.args.get("env", "production"), request.args.get("domain"))
        except oauth.OAuthError as e:
            flash(str(e))
            return redirect(url_for("home"))
        verifier, challenge = oauth.pkce_pair()
        state = secrets.token_urlsafe(32)
        session["oauth"] = {"state": state, "verifier": verifier, "host": host}
        return redirect(oauth.authorize_url(cfg, host, callback_url(), state, challenge))

    @app.route("/oauth/callback")
    def oauth_callback():
        if not tester_mode:
            abort(404)
        pending = session.pop("oauth", None)  # single use
        if request.args.get("error"):
            flash(f"Salesforce login was cancelled or refused: "
                  f"{request.args.get('error_description') or request.args['error']}")
            return redirect(url_for("home"))
        if not pending or not hmac.compare_digest(pending["state"], request.args.get("state", "")):
            flash("The login link expired or was not started here. Click Connect Salesforce org again.")
            return redirect(url_for("home"))
        try:
            conn = oauth.exchange_code(cfg, pending["host"], request.args.get("code", ""),
                                       callback_url(), pending["verifier"])
        except oauth.OAuthError as e:
            flash(str(e))
            return redirect(url_for("home"))
        if not oauth.is_allowed(cfg, conn):
            oauth.revoke(conn)
            log.warning("Blocked Salesforce login from %s (org %s): not in CPQ2RCA_ALLOWED_USERS",
                        conn.get("username"), conn.get("org_id"))
            flash("This Salesforce user is not on the list of testers for this tool. Ask the person who "
                  "invited you to add you.")
            return redirect(url_for("home"))
        old = session.get("conn")
        if old:
            connections.pop(old, None)
        cid = secrets.token_urlsafe(32)
        connections[cid] = conn
        session["conn"] = cid
        log.info("Connected Salesforce org %s as %s", conn["org_id"], conn.get("username"))
        return redirect(url_for("home"))

    @app.post("/disconnect")
    def disconnect():
        conn = connections.pop(session.pop("conn", ""), None)
        if conn:
            oauth.revoke(conn)
        flash("Disconnected. Your runs are kept; connect the same org and user again to see them.")
        return redirect(url_for("home"))

    @app.route("/admin", methods=["GET", "POST"])
    def admin_login():
        if not tester_mode or not password:
            abort(404)
        if request.method == "POST":
            if hmac.compare_digest(request.form.get("password", "").encode(), password.encode()):
                session["admin"] = True
                return redirect(url_for("home"))
            flash("Wrong admin password.")
        return render_template("admin.html")

    @app.post("/admin/logout")
    def admin_logout():
        session.pop("admin", None)
        return redirect(url_for("home"))

    return app
