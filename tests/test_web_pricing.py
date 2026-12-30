"""The pricing go-live flow in the web app, on the practice org: create, test, activate, check, use for quotes."""
import json
import time

import pytest

from cpq2rca.cli import SAMPLE
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.pipeline import analyse
from cpq2rca.web import app as webapp


@pytest.fixture
def app_run(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "JOBS", {})
    runs = tmp_path / "runs"
    extract(FolderConnector(SAMPLE), runs / "demo")
    analyse(runs / "demo")
    c = webapp.create_app(runs).test_client()
    h = {"Origin": "http://localhost"}

    def act(a, **form):
        c.post(f"/run/demo/action/{a}", data=form, headers=h)
        for _ in range(200):
            j = json.loads((runs / "demo" / "step_job.json").read_text())
            if j["status"] != "running":
                return j
            time.sleep(0.05)
        raise AssertionError("step did not finish")
    c.post("/run/demo/target", data={"kind": "practice"}, headers=h)
    return runs, c, act


def test_pricing_go_live_flow_in_the_app(app_run):
    runs, c, act = app_run
    assert act("resolve")["status"] == "done"
    assert act("catalog_apply", confirm="yes")["status"] == "done"
    page = c.get("/run/demo/steps").get_data(as_text=True)
    assert "Test prices" in page and "Use the copy for quotes" in page and "Check the pricing context" in page
    j = act("pricing_apply", confirm="yes")
    assert j["status"] == "done", j
    assert any(x.startswith("Context: ") for x in j["log"]), j["log"]
    page = c.get("/run/demo/steps").get_data(as_text=True)
    assert 'class="stages"' in page and "not tested yet" in page
    # writes need the box ticked
    c.post("/run/demo/action/pricing_activate", data={}, headers={"Origin": "http://localhost"})
    assert not (runs / "demo" / "pricing" / "procedure_activate.json").exists()
    j = act("pricing_test", confirm="yes")
    assert j["status"] in ("done", "failed") and "sample line(s) match CPQ" in j["log"][0], j
    # activating (and using the copy for quotes) needs a passing price test since the last pricing load
    tested = json.loads((runs / "demo" / "pricing" / "procedure_test.json").read_text())
    if not (tested["lines"] and all(x["verdict"].startswith("match") for x in tested["lines"]) and not tested["errors"]):
        r = c.post("/run/demo/action/pricing_activate", data={"confirm": "yes"}, headers={"Origin": "http://localhost"},
                   follow_redirects=True)
        assert "Test prices first" in r.get_data(as_text=True)
        assert not (runs / "demo" / "pricing" / "procedure_activate.json").exists()
        tested.update(errors=[], lines=[{"verdict": "match", "product": "X"}])  # as if every line matched
        (runs / "demo" / "pricing" / "procedure_test.json").write_text(json.dumps(tested))
    j = act("pricing_activate", confirm="yes")
    assert j["status"] == "done" and "active = True" in j["log"][0], j
    assert "&#10003;</span> <b>Activate the copy" in c.get("/run/demo/steps").get_data(as_text=True)
    j = act("pricing_check_context")
    assert j["status"] == "done" and any("SBQQ__ProductCode__c" in x for x in j["log"]), j
    # Revenue Settings needs a real org and a browser: the practice org says so instead of pretending
    j = act("pricing_use_copy", confirm="yes")
    assert j["status"] == "failed" and any("no API" in x for x in j["log"]), j
    page = c.get("/run/demo/pricing").get_data(as_text=True)
    assert "Pricing context check" in page and 'class="stages"' in page
    assert "no API" in page  # the Revenue Settings result is shown with its error
    j = act("pricing_rollback", confirm="yes")
    assert j["status"] == "done", j
    assert "Rolled back" in c.get("/run/demo/steps").get_data(as_text=True)
