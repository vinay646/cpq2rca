"""Connect orgs page: saved CPQ / Revenue Cloud connections, checks, rehearsal start. No real org is called."""
import json
import os
import stat

import pytest

from cpq2rca import org_connections as oc
from cpq2rca.cli import SAMPLE
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.web import app as webapp

URL = "force://PlatformCLI::5Aep861.secret-refresh@acme--uat.sandbox.my.salesforce.com"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CPQ2RCA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(webapp, "JOBS", {})
    monkeypatch.setattr(webapp, "ORG_JOBS", {})
    monkeypatch.delenv("CPQ2RCA_WEB_PASSWORD", raising=False)
    monkeypatch.delenv("SF_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.setenv("CPQ2RCA_NO_KEYRING", "1")  # tests never touch the real keychain
    return tmp_path


def test_auth_url_parsed_and_never_shown(home):
    assert oc.parse_auth_url(URL) == ("PlatformCLI", "", "5Aep861.secret-refresh",
                                      "https://acme--uat.sandbox.my.salesforce.com")
    with pytest.raises(ValueError):
        oc.parse_auth_url("https://not-an-auth-url")
    oc.save_auth_url("rca", URL)
    f = home / "home" / "connections.json"
    if os.name != "nt":  # Windows has no mode bits: the user profile's own permissions protect it
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    assert "auth_url" not in oc.public("rca")
    c = webapp.create_app(home / "runs").test_client()
    page = c.get("/orgs").get_data(as_text=True)
    assert "secret-refresh" not in page and "Revenue Cloud org (target)" in page
    oc.forget("rca")
    assert oc.public("rca") is None


def test_connect_check_and_rehearsal(home, monkeypatch):
    monkeypatch.setattr(oc, "connector", lambda slot: FolderConnector(SAMPLE))
    monkeypatch.setattr(FolderConnector, "count", lambda self, o, w="": 3, raising=False)
    monkeypatch.setattr(FolderConnector, "rest", lambda self, m, p, b=None: {"username": "u"}, raising=False)
    c = webapp.create_app(home / "runs").test_client()
    h = {"Origin": "http://localhost"}
    c.post("/orgs/cpq/connect", data={"method": "sfdx", "auth_url": "bad"}, headers=h)
    assert oc.public("cpq") is None  # refused, nothing saved
    for slot in ("cpq", "rca"):
        c.post(f"/orgs/{slot}/connect", data={"method": "sfdx", "auth_url": URL}, headers=h)
    import time
    for _ in range(100):
        if all((webapp.ORG_JOBS.get(s) or {}).get("status") not in (None, "running") for s in ("cpq", "rca")):
            break
        time.sleep(0.05)
    assert oc.public("cpq").get("check"), webapp.ORG_JOBS
    assert oc.public("cpq")["check"]["checks"][0]["label"] == "Logged in"
    page = c.get("/orgs").get_data(as_text=True)
    assert "Start a rehearsal" in page
    r = c.post("/runs", data={"source": "conn", "rehearsal": "1", "name": "reh"}, headers=h)
    assert r.status_code == 302
    for _ in range(200):
        j = json.loads((home / "runs" / "reh" / "job.json").read_text()) if (home / "runs" / "reh" / "job.json").exists() else {}
        if j.get("status") in ("done", "failed"):
            break
        time.sleep(0.05)
    assert j.get("status") == "done", j
    t = json.loads((home / "runs" / "reh" / "target.json").read_text())
    assert t["kind"] == "conn" and t["slot"] == "rca"
    assert "Connected Revenue Cloud org" in c.get("/run/reh/steps").get_data(as_text=True)


def test_testers_cannot_use_saved_connections(home, monkeypatch):
    from cpq2rca.web import oauth
    cfg = oauth.OAuthConfig(client_id="x", client_secret="", callback_url="http://localhost/cb", allowed=())
    c = webapp.create_app(home / "runs", oauth_config=cfg).test_client()
    assert c.get("/orgs").status_code in (302, 403)  # testers are sent to log in or refused


def test_auth_url_kept_in_the_system_keychain(home, monkeypatch):
    import sys
    import types

    vault = {}
    fake = types.ModuleType("keyring")
    fake.get_keyring = lambda: types.SimpleNamespace(priority=5)
    fake.set_password = lambda svc, k, v: vault.__setitem__((svc, k), v)
    fake.get_password = lambda svc, k: vault.get((svc, k))
    fake.delete_password = lambda svc, k: vault.pop((svc, k))
    backends = types.ModuleType("keyring.backends")
    backends.fail = types.SimpleNamespace(Keyring=type("Fail", (), {}))
    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.setitem(sys.modules, "keyring.backends", backends)
    monkeypatch.delenv("CPQ2RCA_NO_KEYRING", raising=False)
    oc.save_auth_url("cpq", URL)
    text = (home / "home" / "connections.json").read_text()
    assert "secret-refresh" not in text and vault[("cpq2rca", "cpq")] == URL.strip()
    assert oc.public("cpq")["secret"] == "keyring" and oc._auth_url("cpq", oc.load()["cpq"]) == URL.strip()
    # a login saved in the file by an earlier version moves into the keychain when it is used
    monkeypatch.setenv("CPQ2RCA_NO_KEYRING", "1")
    oc.save_auth_url("rca", URL)
    assert "secret-refresh" in (home / "home" / "connections.json").read_text()
    monkeypatch.delenv("CPQ2RCA_NO_KEYRING")
    assert oc._auth_url("rca", oc.load()["rca"]) == URL.strip()
    assert "secret-refresh" not in (home / "home" / "connections.json").read_text()
    oc.forget("cpq")
    assert ("cpq2rca", "cpq") not in vault and oc.public("cpq") is None
