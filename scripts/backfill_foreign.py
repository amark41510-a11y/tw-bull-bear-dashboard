#!/usr/bin/env python3
"""一次性回補外資每日買賣超到 data/foreign_flow.json。用法：python scripts/backfill_foreign.py 2017-12-01"""
import json
import sys
import time
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_data import TWSE_BFI, fetch, load_state, save_state  # noqa: E402

start = date.fromisoformat(sys.argv[1])
end = date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else date.today()
hist = load_state("foreign_flow.json")
d, n = start, 0
while d <= end:
    if d.weekday() < 5 and d.isoformat() not in hist:
        try:
            j = json.loads(fetch(TWSE_BFI.format(d=d.strftime("%Y%m%d"))))
        except Exception as e:  # noqa: BLE001
            print("warn", d, e, flush=True)
            time.sleep(30)
            continue
        if j.get("stat") == "OK":
            hist[d.isoformat()] = sum(int(r[3].replace(",", "")) for r in j["data"] if r[0].startswith("外資"))
        n += 1
        if n % 50 == 0:
            save_state("foreign_flow.json", hist)
            print(d, len(hist), flush=True)
        time.sleep(2)
    d += timedelta(days=1)
save_state("foreign_flow.json", hist)
print("done", len(hist), flush=True)
