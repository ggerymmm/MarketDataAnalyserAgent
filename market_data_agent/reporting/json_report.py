"""`run.json` — the machine-readable record of a run.

Deliberately lossless: every decision, every source attempt (including failures),
the full cost derivation, and the config that produced it. If a figure appears in
the terminal output it is derivable from this file, so the report can be audited
without re-running the agent.
"""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any


def to_jsonable(value: Any) -> Any:
    """Recursively convert to JSON-safe types.

    `Decimal` becomes `float` only at this boundary — all arithmetic upstream is
    exact, and this is purely a serialisation concern.
    """
    if is_dataclass(value) and not isinstance(value, type):
        return to_jsonable(asdict(value))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable(v) for v in value]
    return value


def write_json(report: Any, out_dir: Path, filename: str = "run.json") -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / filename
    path.write_text(
        json.dumps(to_jsonable(report), indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return path
