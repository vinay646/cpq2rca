"""The Revenue Settings driver against a local page shaped like the Setup page (step <li>, pill, combobox)."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright")
CHROME = next((str(p) for p in Path("/opt/pw-browsers").glob("chromium-*/chrome-linux*/chrome")), None) \
    if Path("/opt/pw-browsers").exists() else None
if not CHROME and not os.environ.get("CPQ2RCA_CHROMIUM"):
    pytest.skip("no Chromium for Playwright here", allow_module_level=True)

from cpq2rca import revenue_settings as rs  # noqa: E402

PAGE = """<!doctype html><html><body><script>window.$A={getContext:function(){}};</script>
<ul><li><span>Set Up Usage Rating</span></li>
<li><span class="t">Set Up Salesforce Pricing</span><div id="c"></div></li></ul>
<script>
var OPTIONS = %s;
function render(v){
  var c = document.getElementById('c'); c.innerHTML = '';
  if (v) {
    c.innerHTML = '<span class="slds-pill"><span class="slds-pill__label">' + v +
      '</span><button class="slds-pill__remove">x</button></span>';
    c.querySelector('button').onclick = function(){ save(''); render(''); };
  } else {
    c.innerHTML = '<div role="combobox" class="slds-combobox">Select</div><div id="lb"></div>';
    c.querySelector('[role=combobox]').onclick = function(){
      var lb = document.getElementById('lb');
      OPTIONS.forEach(function(o){ var d = document.createElement('div'); d.setAttribute('role','option');
        d.textContent = o; d.onclick = function(){ save(o); render(o); }; lb.appendChild(d); });
    };
  }
}
function save(v){ var x = new XMLHttpRequest(); x.open('POST', '/save', false); x.send(v); }
render(%s);
</script></body></html>"""


def serve(state, options):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.startswith("/secur/frontdoor.jsp"):
                state["token_seen"] = "sid=TOKEN123" in self.path
                self.send_response(302)
                self.send_header("Location", "/lightning/setup/RevenueSettings/home")
                self.end_headers()
                return
            body = (PAGE % (json.dumps(options), json.dumps(state["value"]))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            state["value"] = self.rfile.read(n).decode()
            state["saves"].append(state["value"])
            self.send_response(200)
            self.end_headers()
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class Conn:
    def __init__(self, url):
        self.url = url

    def session_for_browser(self):
        return self.url, "TOKEN123"


@pytest.fixture(autouse=True)
def chrome(monkeypatch):
    if CHROME and not os.environ.get("CPQ2RCA_CHROMIUM"):
        monkeypatch.setenv("CPQ2RCA_CHROMIUM", CHROME)


def test_switch_to_the_copy_and_back(tmp_path):
    state = {"value": "RLM Default", "saves": []}
    srv = serve(state, ["RLM Default", "CPQ2RCA Pricing Procedure", "CPQ2RCA Pricing Procedure Clone"])
    conn = Conn(f"http://127.0.0.1:{srv.server_port}")
    r = rs.read_or_set(conn, None, tmp_path)
    assert r["before"] == "RLM Default" and not r["changed"] and state["saves"] == []  # read only
    r = rs.read_or_set(conn, "CPQ2RCA Pricing Procedure", tmp_path)
    assert r["errors"] == [] and r["before"] == "RLM Default" and r["after"] == "CPQ2RCA Pricing Procedure"
    assert state["value"] == "CPQ2RCA Pricing Procedure" and state["token_seen"]  # exact name, not the Clone
    again = rs.read_or_set(conn, "CPQ2RCA Pricing Procedure", tmp_path)
    assert not again["changed"] and state["saves"] == ["", "CPQ2RCA Pricing Procedure"]  # already set: no change
    back = rs.read_or_set(conn, "RLM Default", tmp_path)
    assert back["after"] == "RLM Default" and (tmp_path / "pricing" / "revenue_settings" / "3_after_reload.png").exists()
    srv.shutdown()


def test_failed_switch_restores_the_previous_procedure(tmp_path):
    state = {"value": "RLM Default", "saves": []}
    srv = serve(state, ["RLM Default"])  # the copy is not offered (e.g. inactive)
    conn = Conn(f"http://127.0.0.1:{srv.server_port}")
    r = rs.read_or_set(conn, "CPQ2RCA Pricing Procedure", tmp_path)
    assert any("not offered" in e for e in r["errors"]) and "restored 'RLM Default'" in r["errors"]
    assert state["value"] == "RLM Default" and r["after"] == "RLM Default"
    assert not any("TOKEN123" in e for e in r["errors"])
    srv.shutdown()
