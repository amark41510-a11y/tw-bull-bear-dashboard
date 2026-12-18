#!/usr/bin/env python3
"""一次性回補上市融資維持率到 data/margin_ratio.json。用法：python scripts/backfill_margin.py 2023-11-01 2026-12-17"""
import sys
import time
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_data import load_state, margin_ratio_on, save_state  # noqa: E402

start, end = date.fromisoformat(sys.argv[1]), date.fromisoformat(sys.argv[2])
hist = load_state("margin_ratio.json")
d, n = start, 0
while d <= end:
    if d.weekday() < 5 and d.isoformat() not in hist:
        try:
            v = margin_ratio_on(d)
        except Exception as e:  # noqa: BLE001
            print("warn", d, e, flush=True)
            time.sleep(30)
            continue
        if v:
            hist[d.isoformat()] = v
        n += 1
        if n % 50 == 0:
            save_state("margin_ratio.json", hist)
            print(d, len(hist), flush=True)
        time.sleep(2)
    d += timedelta(days=1)
save_state("margin_ratio.json", hist)
print("done", len(hist), flush=True)
