"""
report_md.py — Helpers shared by the Portuguese Markdown reports (backtest.py, coverage.py).

Numbers in Portuguese style (12 345,6), Markdown tables with the first column left-aligned,
and a JSON encoder for numpy values. Standard library and numpy only.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np


def num(v, nd: int = 0) -> str:
    """A number in Portuguese style: 12 345,6; — when missing."""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return "—"
    return f"{v:,.{nd}f}".replace(",", " ").replace(".", ",")


def pct(v, nd: int = 0) -> str:
    """A share (0–1) as a percentage: 12,5%; — when missing."""
    s = num(None if v is None else 100 * v, nd)
    return s if s == "—" else f"{s}%"


def table(header: list[str], rows: list[list[str]], align: str = "") -> list[str]:
    """Markdown table lines (and a blank line). align: one 'l' or 'r' per column; by
    default the first column left and the others right (numbers)."""
    align = align or "l" + "r" * (len(header) - 1)
    out = ["| " + " | ".join(header) + " |",
           "| " + " | ".join(":---" if a == "l" else "---:" for a in align) + " |"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out + [""]


def json_default(o):
    """json.dumps default= for numpy scalars, paths and dates."""
    if isinstance(o, np.bool_):
        return bool(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    raise TypeError(f"not JSON serialisable: {type(o).__name__}")


def save(result: dict, markdown: str, out_dir: Path, prefix: str) -> tuple[Path, Path]:
    """Write <prefix>_<UTC stamp>.md and .json to out_dir."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    md_path, json_path = out_dir / f"{prefix}_{stamp}.md", out_dir / f"{prefix}_{stamp}.json"
    md_path.write_text(markdown, encoding="utf-8")
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=1, default=json_default),
                         encoding="utf-8")
    return md_path, json_path
