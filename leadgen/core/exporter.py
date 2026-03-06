"""Export leads to CSV (Clay-compatible), Excel, and JSON."""
from __future__ import annotations

import csv
import json
import logging
from pathlib import Path

from leadgen.core.models import Lead

logger = logging.getLogger(__name__)


def export_csv(leads: list[Lead], output_path: Path, min_score: float = 0.0) -> Path:
    """Export to CSV. Dynamically collects all columns from all leads."""
    filtered = [l for l in leads if l.score >= min_score]
    filtered.sort(key=lambda l: l.score, reverse=True)

    if not filtered:
        logger.warning("No leads to export")
        return output_path

    # Collect all keys across leads
    all_keys: list[str] = []
    seen_keys: set[str] = set()
    for lead in filtered:
        for k in lead.to_flat_dict():
            if k not in seen_keys:
                all_keys.append(k)
                seen_keys.add(k)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=all_keys, extrasaction="ignore")
        writer.writeheader()
        for lead in filtered:
            writer.writerow(lead.to_flat_dict())

    logger.info(f"Exported {len(filtered)} leads to {output_path}")
    return output_path


def export_json(leads: list[Lead], output_path: Path, min_score: float = 0.0) -> Path:
    """Export to JSON."""
    filtered = sorted(
        [l for l in leads if l.score >= min_score],
        key=lambda l: l.score, reverse=True,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump([l.to_flat_dict() for l in filtered], f, indent=2, ensure_ascii=False)
    logger.info(f"Exported {len(filtered)} leads to {output_path}")
    return output_path


def export_excel(leads: list[Lead], output_path: Path, min_score: float = 0.0) -> Path:
    """Export to Excel with formatting."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    filtered = sorted(
        [l for l in leads if l.score >= min_score],
        key=lambda l: l.score, reverse=True,
    )

    if not filtered:
        logger.warning("No leads to export")
        return output_path

    wb = Workbook()
    ws = wb.active
    ws.title = "All Leads"

    # Collect columns
    all_keys: list[str] = []
    seen: set[str] = set()
    for lead in filtered:
        for k in lead.to_flat_dict():
            if k not in seen:
                all_keys.append(k)
                seen.add(k)

    # Header
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="2F5496", end_color="2F5496", fill_type="solid")
    for col_idx, key in enumerate(all_keys, 1):
        cell = ws.cell(row=1, column=col_idx, value=key)
        cell.font = header_font
        cell.fill = header_fill

    # Data rows
    for row_idx, lead in enumerate(filtered, 2):
        flat = lead.to_flat_dict()
        for col_idx, key in enumerate(all_keys, 1):
            ws.cell(row=row_idx, column=col_idx, value=flat.get(key, ""))

    # Auto-filter and freeze
    ws.auto_filter.ref = ws.dimensions
    ws.freeze_panes = "A2"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(output_path))
    logger.info(f"Exported {len(filtered)} leads to {output_path}")
    return output_path
