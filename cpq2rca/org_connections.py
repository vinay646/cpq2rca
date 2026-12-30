"""Saved connections to the two orgs of a migration: the CPQ org (source) and the Revenue Cloud org (target).

Three ways to connect a slot:
  * browser: runs `sf org login web` on the machine that runs the app (works when the app runs on your computer)
  * sfdx:    an SFDX auth URL (the same value as the GitHub secrets); exchanged for an access token
  * sf:      an existing Salesforce CLI alias

Connections are kept in CPQ2RCA_HOME (default ~/.cpq2rca)/connections.json, readable by your user only. Tokens and
auth URLs are never shown in the app, written to a run folder or logged. "Forget" removes them.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime
from pathlib import Path

import requests

log = logging.getLogger(__name__)

SLOTS = {"cpq": "CPQ org (source)", "rca": "Revenue Cloud org (target)"}
ALIASES = {"cpq": "cpq2rca-cpq", "rca": "cpq2rca-rca"}
LOGIN_HOSTS = {"production": "https://login.salesforce.com", "sandbox": "https://test.salesforce.com"}
_LOCK = threading.RLock()  # load-modify-save of connections.json
AUTH_URL = re.compile(r"^force://([^:\s]+):([^:\s]*):([^@\s]+)@(\S+)$")


def home() -> Path:
    return Path(os.environ.get("CPQ2RCA_HOME") or Path.home() / ".cpq2rca")


def _file() -> Path:
    return home() / "connections.json"


def load() -> dict:
    try:
        return json.loads(_file().read_text()) if _file().exists() else {}
    except ValueError:
        return {}


def _save(data: dict) -> None:
    home().mkdir(parents=True, exist_ok=True)
    f = _file()
    tmp = f.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    os.chmod(tmp, 0o600)
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(f)


def public(slot: str) -> dict | None:
    """What the app may show: method, alias, org identity, last check. Never the token or auth URL."""
    c = load().get(slot)
    if not c:
        return None
    return {k: v for k, v in c.items() if k not in ("auth_url",)}


def _update(fn) -> None:
    with _LOCK:
        data = load()
        fn(data)
        _save(data)


def forget(slot: str) -> None:
    c = load().get(slot) or {}
    if c.get("secret") == "keyring":
        k = _keyring()
        try:
            if k:
                k.delete_password(KEYRING_SERVICE, slot)
        except Exception:  # noqa: BLE001 - already gone
            pass
    _update(lambda d: d.pop(slot, None))


def parse_auth_url(url: str) -> tuple[str, str, str, str]:
    m = AUTH_URL.match((url or "").strip())
    if not m:
        raise ValueError("That is not an SFDX auth URL (it starts with force:// and has no spaces).")
    client_id, secret, refresh, inst = m.groups()
    if not inst.startswith("http"):
        inst = "https://" + inst
    return client_id, secret, refresh, inst.rstrip("/")


def _exchange(url: str) -> tuple[str, str]:
    """(instance URL, access token) from an SFDX auth URL's refresh token."""
    client_id, secret, refresh, inst = parse_auth_url(url)
    data = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh}
    if secret:
        data["client_secret"] = secret
    try:
        r = requests.post(f"{inst}/services/oauth2/token", data=data, timeout=60)
    except requests.RequestException as e:
        raise RuntimeError(f"Could not reach {inst}: {e.__class__.__name__}") from None
    if r.status_code != 200:
        try:
            msg = r.json().get("error_description") or r.json().get("error")
        except ValueError:
            msg = r.text[:200]
        raise RuntimeError(f"Salesforce refused the auth URL ({r.status_code}): {msg}. Create a new one with "
                           "sf org display --verbose.")
    body = r.json()
    return body.get("instance_url") or inst, body["access_token"]


KEYRING_SERVICE = "cpq2rca"


def _keyring():
    """The system's secret store (Windows Credential Manager, macOS Keychain, Linux Secret Service), or None
    where there is none (a bare server): then the auth URL stays in connections.json, readable by this user only."""
    if os.environ.get("CPQ2RCA_NO_KEYRING"):
        return None
    try:
        import keyring
        from keyring.backends import fail
        k = keyring.get_keyring()
        if isinstance(k, fail.Keyring) or getattr(k, "priority", 1) <= 0:
            return None
        return keyring
    except Exception:  # noqa: BLE001 - no usable backend: fall back to the private file
        return None


def where_secret(c: dict) -> str:
    return {"keyring": "the system keychain", "file": "a private file on this computer"}.get(c.get("secret"), "")


def save_auth_url(slot: str, url: str) -> None:
    parse_auth_url(url)
    url = url.strip()
    rec = {"method": "sfdx", "saved": _now(), "secret": "file", "auth_url": url}
    k = _keyring()
    if k:
        try:
            k.set_password(KEYRING_SERVICE, slot, url)
            rec = {"method": "sfdx", "saved": _now(), "secret": "keyring"}
        except Exception as e:  # noqa: BLE001
            log.warning("System keychain refused the secret (%s): kept in the private file", type(e).__name__)
    _update(lambda d: d.__setitem__(slot, rec))


def _auth_url(slot: str, c: dict) -> str:
    """The slot's auth URL; one still in the file moves into the keychain when there is one."""
    if c.get("auth_url"):
        k = _keyring()
        if k:
            try:
                k.set_password(KEYRING_SERVICE, slot, c["auth_url"])
                url = c["auth_url"]

                def move(d):
                    d[slot] = {**{x: v for x, v in d.get(slot, c).items() if x != "auth_url"}, "secret": "keyring"}
                _update(move)
                return url
            except Exception:  # noqa: BLE001
                pass
        return c["auth_url"]
    k = _keyring()
    url = k.get_password(KEYRING_SERVICE, slot) if k else None
    if not url:
        raise RuntimeError(f"The saved login for the {SLOTS[slot]} is missing from the system keychain: connect it "
                           "again on the Connect orgs page.")
    return url


def save_alias(slot: str, alias: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,80}", alias or ""):
        raise ValueError("An alias has letters, digits and . _ @ - only.")
    _update(lambda d: d.__setitem__(slot, {"method": "sf", "alias": alias, "saved": _now()}))


def sf_cli() -> str | None:
    return shutil.which("sf")


def sf_aliases() -> list[str]:
    """Aliases (or usernames) the Salesforce CLI on this machine is logged in to."""
    sf = sf_cli()
    if not sf:
        return []
    try:
        p = subprocess.run([sf, "org", "list", "--json"], capture_output=True, text=True, timeout=60, check=False)
        res = json.loads(p.stdout or "{}").get("result") or {}
    except (subprocess.SubprocessError, ValueError, OSError):
        return []
    out = []
    for group in res.values():
        for o in group if isinstance(group, list) else []:
            a = o.get("alias") or o.get("username")
            if a and a not in out:
                out.append(a)
    return out


def browser_login(slot: str, env: str, domain: str = "") -> None:
    """Opens Salesforce's login page in the browser of the machine running the app; blocks until the user logs
    in (or 5 minutes pass), then saves the slot as that CLI alias."""
    sf = sf_cli()
    if not sf:
        raise RuntimeError("The Salesforce CLI (sf) is not installed on the machine that runs the app.")
    if env == "custom":
        d = (domain or "").strip().removeprefix("https://").rstrip("/")
        if not re.fullmatch(r"[A-Za-z0-9.-]+\.salesforce\.com", d):
            raise ValueError("Enter a My Domain host such as acme--uat.sandbox.my.salesforce.com")
        host = "https://" + d
    else:
        host = LOGIN_HOSTS.get(env) or LOGIN_HOSTS["production"]
    alias = ALIASES[slot]
    p = subprocess.run([sf, "org", "login", "web", "--alias", alias, "--instance-url", host, "--json"],
                       capture_output=True, text=True, timeout=300, check=False)
    try:
        body = json.loads(p.stdout or "{}")
    except ValueError:
        body = {}
    if p.returncode != 0 or body.get("status", 0) != 0:
        raise RuntimeError(f"Salesforce login did not finish: {body.get('message') or p.stderr.strip()[:200]}")
    save_alias(slot, alias)


def connector(slot: str):
    """A live connector for the slot, refreshing its token when it expires."""
    from .connectors.salesforce import SalesforceConnector

    c = load().get(slot)
    if not c:
        raise RuntimeError(f"Connect the {SLOTS[slot]} first (Connect orgs page).")
    if c["method"] == "sfdx":
        url = _auth_url(slot, c)
        inst, tok = _exchange(url)
        return SalesforceConnector(inst, tok, token_refresher=lambda: _exchange(url)[1])
    return SalesforceConnector.from_sf_cli(c["alias"])


def _browser_ready() -> bool:
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    if os.environ.get("CPQ2RCA_CHROMIUM"):
        return True
    cache = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache" / "ms-playwright")
    return any(cache.glob("chromium*"))


def check(slot: str) -> dict:
    """Read-only readiness check. Saves identity and results on the slot (no secrets)."""
    res = {"at": _now(), "ok": False, "org": {}, "checks": []}

    def add(label, ok, note=""):
        res["checks"].append({"label": label, "ok": ok, "note": note})

    try:
        conn = connector(slot)
        info = conn.org_info()
        me = conn.rest("GET", "chatter/users/me") or {}
        res["org"] = {"org_id": info.get("org_id"), "name": info.get("org_name"), "sandbox": info.get("is_sandbox"),
                      "edition": info.get("edition"), "instance_url": conn.instance_url,
                      "user": me.get("username") or me.get("name")}
        add("Logged in", True, f"as {res['org']['user']}")
        add("Sandbox", bool(info.get("is_sandbox")),
            "" if info.get("is_sandbox") else "this is a production org: rehearse in a sandbox first")
    except Exception as e:  # noqa: BLE001 - shown to the user as the reason
        add("Logged in", False, str(e)[:300])
        _record(slot, res)
        return res

    def cnt(obj, where=""):
        try:
            return conn.count(obj, where)
        except Exception:  # noqa: BLE001 - missing object or no access
            return None

    if slot == "cpq":
        n = cnt("SBQQ__Quote__c")
        add("Salesforce CPQ installed and readable", n is not None,
            f"{n} quote(s)" if n is not None else "SBQQ objects not found or no read access")
        for obj, label in (("Product2", "products"), ("SBQQ__PriceRule__c", "price rules"),
                           ("SBQQ__ProductRule__c", "product rules"), ("SBQQ__DiscountSchedule__c", "discount schedules")):
            v = cnt(obj)
            add(f"Read {label}", v is not None, f"{v}" if v is not None else "no access")
    else:
        for obj, label in (("ProductSellingModel", "Revenue Cloud catalog (selling models)"),
                           ("ExpressionSet", "Pricing procedures and rules (expression sets)"),
                           ("ContextDefinition", "Context definitions"),
                           ("PriceAdjustmentSchedule", "Price adjustment schedules")):
            v = cnt(obj)
            add(label, v is not None, f"{v} record(s)" if v is not None else "not found: is Revenue Cloud enabled?")
        add("Can switch Revenue Settings from the app", _browser_ready(),
            "" if _browser_ready() else "optional: pip install 'cpq2rca[browser]' and python -m playwright install "
            "chromium on this machine")
    other = public("rca" if slot == "cpq" else "cpq") or {}
    oid = (other.get("org") or {}).get("org_id")
    if oid and oid == res["org"].get("org_id"):
        add("Separate from the other org", False, "both slots point at the same org")
    res["ok"] = all(c["ok"] for c in res["checks"] if c["label"] not in ("Sandbox", "Can switch Revenue Settings from the app"))
    _record(slot, res)
    return res


def _record(slot: str, res: dict) -> None:
    def put(data):
        if slot in data:
            data[slot]["check"] = res
            if res.get("org"):
                data[slot]["org"] = res["org"]
    _update(put)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
