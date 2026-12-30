"""Verify against CPQ on a real-org shape: the constraint model text comes back as a blob link."""
import json

from cpq2rca import catalog_load, practice_org, rules_load, verify
from cpq2rca.cli import SAMPLE, make_connector
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.model import Dataset


def test_rules_verify_reads_the_model_text_through_its_blob_link(tmp_path):
    d = tmp_path / "demo"
    extract(FolderConnector(SAMPLE), d)
    practice_org.create(d)
    ds = Dataset(d, use_mapping=True)
    conn = make_connector(f"folder:{d / 'practice_org'}")
    catalog_load.apply(conn, ds, d)
    rules_load.apply(conn, ds, d)
    f = d / "practice_org" / "ExpressionSetDefinitionVersion.json"
    rows = json.loads(f.read_text())
    texts = {}
    for r in rows:
        if r.get("ConstraintModel"):
            link = f"/services/data/v66.0/sobjects/ExpressionSetDefinitionVersion/{r['Id']}/ConstraintModel"
            texts[link], r["ConstraintModel"] = r["ConstraintModel"], link
    f.write_text(json.dumps(rows))
    assert texts

    class Org(type(conn)):
        def get_blob(self, path):
            import base64
            return base64.b64decode(texts[path]).decode()  # a real org serves the raw model text

    conn.__class__ = Org
    r = verify.rules(conn, ds, d)
    assert r["summary"]["failed"] == 0 and r["summary"]["by_area"]["Rules"]["passed"] >= 8, r["summary"]
    assert all(x["found"] != "no" for x in r["checks"] if x["check"] == "Model text readable")
