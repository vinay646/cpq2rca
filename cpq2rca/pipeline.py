"""Orchestrates extract -> explain -> assess -> documents for a run folder."""

from __future__ import annotations

import json
from pathlib import Path

from . import assess, explain, loadfiles, transactions
from .extract import extract
from .model import Dataset


def analyse(run_dir: str | Path, ai: bool = False, progress=None) -> dict:
    run_dir = Path(run_dir)
    ds = Dataset(run_dir)
    items = explain.explain_all(ds)
    if ai:
        from .ai import enrich
        enrich(items, progress=progress)
    readiness = transactions.readiness(ds)
    fnds = assess.findings(ds, items, readiness)
    result = {
        "summary": assess.summary(ds, items, fnds),
        "items": items,
        "findings": fnds,
        "custom_fields": assess.custom_fields(items),
        "schema": assess.schema_inventory(ds, items),
        "rca_fields": assess.rca_target_fields(ds),
        "transactions": readiness,
        "graph": assess.graph(ds, items),
    }
    manifest = loadfiles.build(ds, result)
    result["load"] = ({k: manifest[k] for k in ("summary", "payloads", "skipped", "manual", "same_org")}
                      if manifest else None)
    (run_dir / "analysis.json").write_text(json.dumps(result, indent=1, default=str))
    return result


def build_documents(run_dir: str | Path, result: dict | None = None, logo: str | Path | None = None) -> list[Path]:
    from .report.docx_report import write_configuration_document
    from .report.xlsx_report import write_inventory

    run_dir = Path(run_dir)
    if result is None:
        result = json.loads((run_dir / "analysis.json").read_text())
    from . import doc_template
    from .model import Dataset

    docs = [write_configuration_document(result, run_dir / "CPQ_Configuration_Document.docx", logo),
            write_inventory(result, run_dir / "CPQ_Inventory_and_Assessment.xlsx", logo)]
    if (run_dir / "extract" / "manifest.json").exists():  # also documents/Quote_Document_Template.docx
        doc_template.write(Dataset(run_dir), run_dir, logo)
        from . import overview  # How_Your_CPQ_Org_Works.docx and Migration_At_A_Glance.docx
        overview.write(Dataset(run_dir), result, run_dir, logo)
    return docs


def run_all(conn, run_dir: str | Path, ai: bool = False, logo=None, progress=None) -> dict:
    extract(conn, run_dir, progress=progress)
    result = analyse(run_dir, ai=ai, progress=progress)
    build_documents(run_dir, result, logo)
    return result
