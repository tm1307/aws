"""CLI runner for the FogLine synthetic winter fog-day backtest (Naive vs. FogLine)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.backtest import run_fog_day_backtest  # noqa: E402


if __name__ == "__main__":
    res = run_fog_day_backtest()
    print(json.dumps(res, indent=2))
