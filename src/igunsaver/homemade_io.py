"""Homemade launcher protocol helpers and report/backup export."""

from __future__ import annotations

import csv
import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass
class SavedPostRecord:
    media_id: str
    shortcode: str
    url: str
    owner_username: str = ""
    caption_preview: str = ""
    media_type: str = ""
    status: str = "discovered"  # discovered | unsaved | failed | skipped
    error: str = ""
    processed_at: str = ""


def get_output_dir() -> Path:
    """Resolve output directory from HOMEMADE_OUTPUT_DIR or fallback to ./outputs."""
    raw = os.environ.get("HOMEMADE_OUTPUT_DIR", "").strip()
    out = Path(raw) if raw else Path("./outputs").resolve()
    out.mkdir(parents=True, exist_ok=True)
    return out


def emit_progress(percent: float, message: str) -> None:
    pct = max(0.0, min(100.0, float(percent)))
    safe_msg = message.replace('"', "'").replace("\n", " ").strip()
    print(f'@homemade:progress {pct:.1f} "{safe_msg}"', flush=True)


def emit_metric(metrics: dict[str, Any]) -> None:
    print(f"@homemade:metric {json.dumps(metrics)}", flush=True)


def emit_artifact(path: Path) -> None:
    print(f'@homemade:artifact "{path.resolve()}"', flush=True)


def export_records(
    records: list[SavedPostRecord],
    *,
    output_dir: Path,
    prefix: str = "igunsaver_report",
    summary: dict[str, Any] | None = None,
) -> tuple[Path, Path]:
    """Write JSON and CSV reports to output_dir and emit @homemade:artifact."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    json_path = output_dir / f"{prefix}_{ts}.json"
    csv_path = output_dir / f"{prefix}_{ts}.csv"

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary or {},
        "posts": [asdict(r) for r in records],
    }
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    fieldnames = [
        "media_id",
        "shortcode",
        "url",
        "owner_username",
        "media_type",
        "status",
        "error",
        "processed_at",
        "caption_preview",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for rec in records:
            writer.writerow(asdict(rec))

    emit_artifact(json_path)
    emit_artifact(csv_path)
    return json_path, csv_path
