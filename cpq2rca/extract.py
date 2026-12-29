"""Phase 1 extractor: pull every catalogued CPQ object into JSON.

Output (run_dir/extract/):
    <SObject>.json     records with original Ids and lookup values intact
    manifest.json      org info, timestamp, per-object counts, fields requested /
                       missing, transactional counts (and active/recent subsets),
                       file checksums
    _schema.json       custom fields on quote, product and order objects
    _automation.json   Flows, Apex triggers and validation rules on CPQ objects
    txn__*.json        active contracts, subscriptions and assets, open quotes
                       (see transactions.py; skip with transaction_detail=False)

A failure on one object (permissions, query error, timeout) is recorded in the
manifest as status "error" and the extract carries on with the other objects.
Only an exhausted API limit stops the run, because every later call would fail.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .catalog import AUTOMATION_OBJECTS, CATALOG, CONDITIONAL_FIELDS, SCHEMA_OBJECTS, load_order
from .connectors.base import ApiLimitExceeded, Connector, ObjectNotFound

log = logging.getLogger(__name__)


def extract(conn: Connector, run_dir: str | Path, include_inactive_products: bool = True,
            progress=None, transaction_detail: bool = True) -> dict:
    run_dir = Path(run_dir)
    out = run_dir / "extract"
    out.mkdir(parents=True, exist_ok=True)

    manifest = {
        "tool_version": __version__,
        "extracted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "org": conn.org_info(),
        "objects": {},
        "transactions": {},
        "transaction_segments": {},
        "load_order": load_order(),
        "warnings": [],
    }

    for spec in CATALOG:
        if progress:
            progress(spec.name)
        try:
            _extract_one(conn, spec, out, manifest, include_inactive_products)
        except ApiLimitExceeded:
            raise
        except Exception as e:  # noqa: BLE001 - isolate per-object failures
            msg = f"{e.__class__.__name__}: {str(e)[:500]}"
            log.warning("%s: extraction failed - %s", spec.name, msg)
            manifest["warnings"].append(f"{spec.name} could not be extracted ({msg})")
            if spec.kind == "transaction":
                manifest["transactions"][spec.name] = None
            else:
                manifest["objects"][spec.name] = {"status": "error", "count": 0, "error": msg}

    if progress:
        progress("Custom fields (schema)")
    _extract_schema(conn, out, manifest)
    if progress:
        progress("Automation (flows, Apex triggers, validation rules)")
    _extract_automation(conn, out, manifest)

    _extract_lookup_objects(conn, out, manifest, progress)
    if transaction_detail:
        from .transactions import extract_detail
        extract_detail(conn, out, manifest, progress)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return manifest


def _write(path: Path, data) -> str:
    payload = json.dumps(data, indent=1, default=str)
    path.write_text(payload)
    return hashlib.sha256(payload.encode()).hexdigest()


def _extract_schema(conn: Connector, out: Path, manifest: dict) -> None:
    """Custom fields (not CPQ's own) on the objects that quoting touches."""
    schema, status = {}, {}
    # the product option holds configuration-attribute target fields (read for product attributes only)
    for obj in [*SCHEMA_OBJECTS, "SBQQ__ProductOption__c"]:
        try:
            fields = conn.describe(obj)
        except ObjectNotFound:
            status[obj] = "not_found"
            continue
        except ApiLimitExceeded:
            raise
        except Exception as e:  # noqa: BLE001
            status[obj] = "error"
            manifest["warnings"].append(f"Custom fields on {obj} could not be read ({e.__class__.__name__}: {e})")
            continue
        schema[obj] = [f for f in fields
                       if f.get("custom") and not f["name"].startswith(("SBQQ__", "sbaa__"))]
        status[obj] = len(schema[obj])
    manifest["schema"] = {"objects": status, "sha256": _write(out / "_schema.json", schema)}


def _extract_automation(conn: Connector, out: Path, manifest: dict) -> None:
    try:
        data = conn.automation(AUTOMATION_OBJECTS)
    except ApiLimitExceeded:
        raise
    except Exception as e:  # noqa: BLE001
        data = {"apex_triggers": [], "validation_rules": [], "flows": [],
                "errors": [f"{e.__class__.__name__}: {e}"]}
    if data is None:
        manifest["automation"] = {"status": "not_available"}
        return
    manifest["automation"] = {
        "status": "partial" if data.get("errors") else "extracted",
        "counts": {k: len(data.get(k, [])) for k in ("apex_triggers", "validation_rules", "flows")},
        "errors": data.get("errors", []),
        "sha256": _write(out / "_automation.json", data),
    }
    for e in data.get("errors", []):
        manifest["warnings"].append(f"Automation inventory incomplete - {e}")


def _extract_one(conn: Connector, spec, out: Path, manifest: dict, include_inactive_products: bool) -> None:
    if spec.kind == "transaction":
        try:
            manifest["transactions"][spec.name] = conn.count(spec.name)
        except ObjectNotFound:
            manifest["transactions"][spec.name] = None
            return
        segs = manifest["transaction_segments"].setdefault(spec.name, {})
        for label, where in spec.segments.items():
            try:
                segs[label] = conn.count_segment(spec.name, label, where)
            except ApiLimitExceeded:
                raise
            except Exception as e:  # noqa: BLE001 - e.g. field missing in older orgs
                segs[label] = None
                log.info("%s %s count unavailable: %s", spec.name, label, e)
        return

    try:
        available = conn.describe_fields(spec.name)
    except ObjectNotFound:
        manifest["objects"][spec.name] = {"status": "not_installed" if spec.optional else "missing", "count": 0}
        if not spec.optional:
            manifest["warnings"].append(f"{spec.name} not found in org")
        return

    fields = [f for f in spec.fields if f in available]
    missing = [f for f in spec.fields if f not in available and f not in CONDITIONAL_FIELDS]
    where = spec.where
    if spec.name == "Product2" and not include_inactive_products:
        where = "IsActive = true"
    records = conn.query_all(spec.name, fields, where)

    path = out / f"{spec.name}.json"
    payload = json.dumps(records, indent=1, default=str)
    path.write_text(payload)
    manifest["objects"][spec.name] = {
        "status": "extracted",
        "count": len(records),
        "fields": fields,
        "missing_fields": missing,
        "sha256": hashlib.sha256(payload.encode()).hexdigest(),
    }
    if missing:
        log.info("%s: %d catalogued fields not present: %s", spec.name, len(missing), missing)

def _extract_lookup_objects(conn: Connector, out: Path, manifest: dict, progress=None):
    """Extract the data of lookup tables used by price/product rules
    (e.g. SBQQ__LookupData__c or custom objects) - it becomes RCA decision tables."""
    names = set()
    for obj in ("SBQQ__PriceRule__c", "SBQQ__ProductRule__c"):
        f = out / f"{obj}.json"
        if f.exists():
            names |= {r.get("SBQQ__LookupObject__c") for r in json.loads(f.read_text())}
    manifest["lookup_objects"] = {}
    for name in sorted(n for n in names if n):
        if progress:
            progress(f"lookup table {name}")
        try:
            fields = sorted(conn.describe_fields(name))
            records = conn.query_all(name, fields)
        except ObjectNotFound:
            manifest["lookup_objects"][name] = {"status": "missing", "count": 0}
            manifest["warnings"].append(f"Lookup table {name} used by rules was not found")
            continue
        except ApiLimitExceeded:
            raise
        except Exception as e:  # noqa: BLE001 - never fail the run on a lookup table
            manifest["lookup_objects"][name] = {"status": "error", "count": 0, "error": str(e)[:300]}
            manifest["warnings"].append(f"Lookup table {name} could not be read: {e.__class__.__name__}")
            continue
        payload = json.dumps(records, indent=1, default=str)
        (out / f"lookup__{name}.json").write_text(payload)
        manifest["lookup_objects"][name] = {"status": "extracted", "count": len(records), "fields": fields,
                                            "file": f"lookup__{name}.json"}
