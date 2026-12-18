#!/usr/bin/env python3
"""抓取國發會「景氣對策信號」與「台灣製造業 PMI」，計算多空分數，輸出 docs/data.json。

資料來源（政府開放資料平台，國發會提供）：
- 景氣指標及燈號 https://data.gov.tw/dataset/6099 （ZIP，內含 景氣指標與燈號.csv）
- 臺灣採購經理人指數 https://data.gov.tw/dataset/6100 （CSV）

多空規則（2026-12-18 與使用者確認）：
- PMI：>50 且較上月上升 = +1；<50 且較上月下降 = -1；其他 = 0
- 景氣燈號（逆勢，藍燈買紅燈賣）：藍、黃藍 = +1；綠 = 0；黃紅、紅 = -1
- 總分 = 兩者相加：+2 多、+1 偏多、0 中性、-1 偏空、-2 空
"""
import csv
import io
import json
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

NDC_SIGNAL_ZIP = (
    "https://ws.ndc.gov.tw/Download.ashx?u=LzAwMS9hZG1pbmlzdHJhdG9yLzEwL3JlbGZpbGUvNTc4MS82MzkyL2VhMjM1YmQ5LWQwNTItNGE2OS1hYmZjLWQ1Yzc4NWQzZDBlMi56aXA%3d"
    "&n=5pmv5rCj5oyH5qiZ5Y%2bK54eI6JmfLnppcA%3d%3d&icon=.zip"
)
NDC_PMI_CSV = (
    "https://ws.ndc.gov.tw/Download.ashx?u=LzAwMS9hZG1pbmlzdHJhdG9yLzEwL3JlbGZpbGUvNTc4MS82MzkxL2JmOGE0ZWI3LTEwZmUtNGZhMC1iNjQ2LTMwZTg5MGQwMjE4YS5jc3Y%3d"
    "&n=6Ie654Gj5o6h6LO857aT55CG5Lq65oyH5pW4KHBtaeWPim5taSkuY3N2&icon=.csv"
)
HISTORY_MONTHS = 24
TPE = timezone(timedelta(hours=8))

SIGNAL_SCORE = {"藍": 1, "黃藍": 1, "綠": 0, "黃紅": -1, "紅": -1}
TOTAL_LABEL = {2: "多", 1: "偏多", 0: "中性", -1: "偏空", -2: "空"}


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "bull-bear-dashboard/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def ym(s: str) -> str:
    s = s.strip()
    return f"{s[:4]}-{s[4:6]}"


def load_signal() -> list[dict]:
    z = zipfile.ZipFile(io.BytesIO(fetch(NDC_SIGNAL_ZIP)))
    for info in z.infolist():
        text = z.read(info).decode("utf-8-sig")
        if "景氣對策信號綜合分數" in text.splitlines()[0]:
            rows = []
            for r in csv.DictReader(io.StringIO(text)):
                score, light = r["景氣對策信號綜合分數"].strip(), r["景氣對策信號"].strip()
                if score in ("", "-") or light in ("", "-"):
                    continue
                rows.append({"month": ym(r["Date"]), "score": int(float(score)), "light": light})
            return rows
    raise RuntimeError("景氣指標與燈號.csv not found in NDC zip")


def load_pmi() -> list[dict]:
    text = fetch(NDC_PMI_CSV).decode("utf-8-sig")
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        v = r["PMI"].strip()
        if v in ("", "-"):
            continue
        rows.append({"month": ym(r["Date"]), "value": float(v)})
    return rows


def pmi_signal(rows: list[dict]) -> dict:
    cur, prev = rows[-1], rows[-2]
    v, change = cur["value"], round(cur["value"] - prev["value"], 1)
    if v > 50 and change > 0:
        s, why = 1, "高於 50 榮枯線且較上月上升"
    elif v < 50 and change < 0:
        s, why = -1, "低於 50 榮枯線且較上月下降"
    else:
        s, why = 0, ("高於 50 但較上月下降" if v >= 50 else "低於 50 但較上月回升")
    return {"month": cur["month"], "value": v, "change": change, "score": s, "reason": why}


def light_signal(rows: list[dict]) -> dict:
    cur, prev = rows[-1], rows[-2]
    s = SIGNAL_SCORE[cur["light"]]
    why = {1: "低檔燈號，逆勢視為偏多（藍燈買）", 0: "綠燈，景氣穩定", -1: "高檔燈號，逆勢視為偏空（紅燈賣）"}[s]
    return {"month": cur["month"], "value": cur["score"], "light": cur["light"],
            "change": cur["score"] - prev["score"], "score": s, "reason": why}


def main(out_path: str) -> None:
    signal, pmi = load_signal(), load_pmi()
    p, l = pmi_signal(pmi), light_signal(signal)
    total = p["score"] + l["score"]
    data = {
        "updated_at": datetime.now(TPE).isoformat(timespec="minutes"),
        "total": {"score": total, "label": TOTAL_LABEL[total]},
        "indicators": {
            "pmi": {**p, "name": "台灣製造業 PMI", "history": pmi[-HISTORY_MONTHS:]},
            "light": {**l, "name": "景氣對策信號", "history": signal[-HISTORY_MONTHS:]},
        },
    }
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"總分 {total}（{TOTAL_LABEL[total]}）｜PMI {p['month']} {p['value']}｜燈號 {l['month']} {l['value']} {l['light']}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "docs/data.json")
