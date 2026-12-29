"""Build cpq2rca/knowledge/rca_schema.json from Salesforce Labs' Revenue Cloud
Foundations repository (Apache-2.0):

    https://github.com/SalesforceLabs/revenue-cloud-foundations

It reads the describe snapshot in scripts/erd/schema_diff/<release>-schema.json
(real createable / updateable / nillable flags from a live Revenue Cloud org)
and the ERD files in docs/erds/data/*.json (field descriptions and the
"Defaulted on create" property), and writes a compact per-field importance:

    R   required        - must be supplied on insert
    D   defaulted       - required, but Salesforce fills a default
    C   create-only     - optional, but cannot be changed after insert
    O   optional
    RO  read-only       - system / calculated, never loaded

Usage:
    git clone --depth 1 https://github.com/SalesforceLabs/revenue-cloud-foundations /tmp/rcf
    python tools/build_rca_schema.py /tmp/rcf
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "cpq2rca" / "knowledge" / "rca_schema.json"

# Not nillable in describe, but always filled by the platform on insert.
ALWAYS_DEFAULTED = {"OwnerId", "CurrencyIsoCode", "RecordTypeId"}


def importance(name: str, f: dict, erd_props: str) -> str:
    if not f.get("createable"):
        return "RO"
    if not f.get("nillable") and f.get("type") != "boolean":
        if name in ALWAYS_DEFAULTED or "Defaulted on create" in erd_props:
            return "D"
        return "R"
    if not f.get("updateable"):
        return "C"
    return "O"


def short(text: str, n: int = 220) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…"


def build(repo: Path) -> dict:
    snaps = sorted((repo / "scripts/erd/schema_diff").glob("[0-9]*-schema.json"))
    snap_path = snaps[-1]
    snap = json.loads(snap_path.read_text())
    erd, domains = {}, {}
    for f in sorted((repo / "docs/erds/data").glob("*.json")):
        if f.name in ("_meta.json", "relationships.json"):
            continue
        for name, obj in json.loads(f.read_text())["objects"].items():
            erd[name] = obj
            domains[name] = obj.get("domain", "")
    meta = json.loads((repo / "docs/erds/data/_meta.json").read_text())["metadata"]
    try:
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        commit = ""

    objects = {}
    for name, obj in sorted(snap["objects"].items()):
        erd_fields = erd.get(name, {}).get("fields", {})
        fields = {}
        for fname, f in sorted(obj["fields"].items()):
            props = erd_fields.get(fname, {}).get("properties") or ""
            imp = importance(fname, f, props)
            entry = {"l": f.get("label") or fname, "t": f.get("type") or "", "i": imp}
            if f.get("referenceTo"):
                entry["r"] = f["referenceTo"]
            if imp in ("R", "D", "C"):
                desc = short(erd_fields.get(fname, {}).get("description", ""))
                if desc:
                    entry["d"] = desc
                if f.get("type") in ("picklist", "multipicklist") and f.get("picklistValues"):
                    entry["v"] = f["picklistValues"][:40]
            fields[fname] = entry
        objects[name] = {"domain": domains.get(name, ""), "fields": fields}
    return {
        "source": {
            "repository": "https://github.com/SalesforceLabs/revenue-cloud-foundations",
            "license": "Apache-2.0",
            "commit": commit,
            "snapshot": str(snap_path.relative_to(repo)),
            "release": meta.get("release"),
            "release_label": meta.get("releaseLabel"),
            "api_version": meta.get("apiVersion"),
            "extracted_at": snap.get("metadata", {}).get("extracted_at"),
        },
        "objects": objects,
    }


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    data = build(Path(argv[1]))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, separators=(",", ":"), ensure_ascii=False, sort_keys=True))
    n = sum(len(o["fields"]) for o in data["objects"].values())
    print(f"Wrote {OUT} ({len(data['objects'])} objects, {n} fields, {OUT.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
