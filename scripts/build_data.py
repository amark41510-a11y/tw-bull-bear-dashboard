#!/usr/bin/env python3
"""台股多空儀表板：抓取五項指標、計算多空分數，輸出 docs/data.json。

規則（2026-12-18 由使用者訂定）：
1. 台灣製造業 PMI 新訂單指數：連續 2 個月上升 +1；連續 2 個月下降 -1；其他 0
2. 景氣對策信號：最近兩個月都是藍燈 +1；目前紅燈且紅燈已連續超過 3 個月 -1；其他 0
3. 新台幣匯率（USD/TWD）：最新收盤低於 10 日均線（台幣升值）+1；高於 10 日均線（台幣貶值）-1
4. 外資買賣超：近 10 個交易日累計買超超過 500 億 +1；累計賣超超過 500 億 -1；其他 0
5. M1B 年增率 − M2 年增率：連續 2 個月上升 +1；連續 2 個月下降 -1；其他 0
6-8. 美國 AAA／BBB／CCC 級公司債信用利差（ICE BofA OAS，FRED）：低於 10 日線（利差下降）+1；高於 10 日線（利差上升）-1
總分 -N ~ +N（N = 指標數）：>= ceil(N/2) 多、正分 偏多、0 中性、負分 偏空、<= -ceil(N/2) 空

資料來源：
- 國發會 景氣指標及燈號 https://data.gov.tw/dataset/6099
- 國發會/中經院 台灣製造業 PMI 月報（ismworld.org 只保留最近兩期，所以程式把新訂單指數存在 data/ 累積）
- 中央銀行 新臺幣對美元收盤匯率 https://data.gov.tw/dataset/7232
- 中央銀行 貨幣總計數（日平均） https://data.gov.tw/dataset/6024
- 臺灣證券交易所 三大法人買賣金額統計表 BFI82U
- FRED（聖路易聯準銀行）ICE BofA 信用利差：BAMLC0A1CAAA、BAMLC0A4CBBB、BAMLH0A3HYC
"""
import csv
import io
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "data"
TPE = timezone(timedelta(hours=8))
UA = {"User-Agent": "bull-bear-dashboard/1.0"}

NDC_SIGNAL_ZIP = (
    "https://ws.ndc.gov.tw/Download.ashx?u=LzAwMS9hZG1pbmlzdHJhdG9yLzEwL3JlbGZpbGUvNTc4MS82MzkyL2VhMjM1YmQ5LWQwNTItNGE2OS1hYmZjLWQ1Yzc4NWQzZDBlMi56aXA%3d"
    "&n=5pmv5rCj5oyH5qiZ5Y%2bK54eI6JmfLnppcA%3d%3d&icon=.zip"
)
PMI_PDF = "https://www.ismworld.org/globalassets/pub/research-and-surveys/rob/taiwan/{m}-{y}-taiwan-manufacturing-pmi.pdf"
CBC_FX = "https://www.cbc.gov.tw/public/data/OpenData/" + urllib.parse.quote("外匯局") + "/FTDOpenData015.csv"
CBC_MS = "https://www.cbc.gov.tw/public/data/OpenData/" + urllib.parse.quote("經研處") + "/EF15M01.csv"
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={start}"
TWSE_BFI = "https://www.twse.com.tw/rwd/zh/fund/BFI82U?type=day&dayDate={d}&response=json"

MONTHS = ["january", "february", "march", "april", "may", "june", "july",
          "august", "september", "october", "november", "december"]
FOREIGN_THRESHOLD = 500e8  # 500 億


def fetch(url: str, ua: dict | None = None, tries: int = 3) -> bytes:
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=ua or UA), timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError:
            raise
        except Exception:  # noqa: BLE001 連線不穩時重試
            if k == tries - 1:
                raise
            time.sleep(5)


def load_state(name: str) -> dict:
    p = STATE / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_state(name: str, data: dict) -> None:
    STATE.mkdir(exist_ok=True)
    (STATE / name).write_text(json.dumps(dict(sorted(data.items())), ensure_ascii=False, indent=1), encoding="utf-8")


def streak(values: list[float], n: int) -> int:
    """最後 n 期是否連續上升(+1)或下降(-1)；需要 n+1 個值。"""
    if len(values) < n + 1:
        return 0
    tail = values[-(n + 1):]
    diffs = [b - a for a, b in zip(tail, tail[1:])]
    if all(d > 0 for d in diffs):
        return 1
    if all(d < 0 for d in diffs):
        return -1
    return 0


# ---------- 1. PMI 新訂單 ----------
UP = r"(increased|rose|climbed|grew|edged up|ticked up|rebounded|jumped|expanded|picked up|accelerated)"
DOWN = r"(decreased|fell|declined|dropped|edged down|ticked down|slipped|slid|eased|contracted|plunged)"


def parse_new_orders(text: str):
    text = re.sub(r"\s+", " ", text)
    m = re.search(r"New Orders Index(.{0,160}?)([\d.]+) percentage points? to ([\d.]+) percent", text)
    if m:
        lead, chg, val = m.group(1), float(m.group(2)), float(m.group(3))
        ups = [x.end() for x in re.finditer(UP, lead)]
        downs = [x.end() for x in re.finditer(DOWN, lead)]
        if ups or downs:
            sign = 1 if max(ups or [-1]) > max(downs or [-1]) else -1
            return val, round(val - sign * chg, 1)
    m = re.search(r"New Orders Index[^.]{0,80}?unchanged at ([\d.]+) percent", text)
    if m:
        v = float(m.group(1))
        return v, v
    return None


def pdf_text(data: bytes) -> str:
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(data)
        f.flush()
        return subprocess.run(["pdftotext", "-layout", f.name, "-"], capture_output=True, text=True, check=True).stdout


def pmi_new_orders() -> dict:
    hist = load_state("pmi_new_orders.json")
    today = datetime.now(TPE).date()
    y, m = today.year, today.month
    for _ in range(3):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        key = f"{y}-{m:02d}"
        try:
            parsed = parse_new_orders(pdf_text(fetch(PMI_PDF.format(m=MONTHS[m - 1], y=y))))
        except urllib.error.HTTPError:
            continue
        if not parsed:
            print(f"warn: 無法解析 {key} PMI 新訂單", file=sys.stderr)
            continue
        cur, prev = parsed
        hist[key] = cur
        pm = f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"
        hist.setdefault(pm, prev)
    save_state("pmi_new_orders.json", hist)
    months = sorted(hist)
    vals = [hist[k] for k in months]
    s = streak(vals, 2)
    last = months[-1]
    reason = {1: "新訂單指數連續 2 個月上升", -1: "新訂單指數連續 2 個月下降", 0: "新訂單指數未連續 2 個月同方向"}[s]
    if len(vals) < 3:
        reason += "（歷史資料不足 3 期）"
    return {
        "id": "pmi_no", "name": "PMI 新訂單指數", "period": last, "score": s, "reason": reason,
        "value": f"{vals[-1]:.1f}", "sub": f"較上月 {vals[-1] - vals[-2]:+.1f}" if len(vals) > 1 else "",
        "chart": {"kind": "line", "ref": 50, "ref_label": "榮枯線 50", "fmt": ".1f",
                  "points": [{"x": k, "y": hist[k]} for k in months[-24:]]},
        "freq": "每月初公布",
    }


# ---------- 2. 景氣對策信號 ----------
LIGHT_ORDER = {"藍": 1, "黃藍": 2, "綠": 3, "黃紅": 4, "紅": 5}


def business_signal() -> dict:
    z = zipfile.ZipFile(io.BytesIO(fetch(NDC_SIGNAL_ZIP)))
    rows = []
    for info in z.infolist():
        text = z.read(info).decode("utf-8-sig")
        if "景氣對策信號綜合分數" in text.splitlines()[0]:
            for r in csv.DictReader(io.StringIO(text)):
                sc, li = r["景氣對策信號綜合分數"].strip(), r["景氣對策信號"].strip()
                if sc not in ("", "-") and li not in ("", "-"):
                    d = r["Date"].strip()
                    rows.append({"x": f"{d[:4]}-{d[4:6]}", "y": int(float(sc)), "light": li})
    if not rows:
        raise RuntimeError("找不到 景氣指標與燈號.csv")
    lights = [r["light"] for r in rows]
    red_run = 0
    for li in reversed(lights):
        if li != "紅":
            break
        red_run += 1
    if lights[-2:] == ["藍", "藍"]:
        s, reason = 1, "連續兩個月藍燈"
    elif lights[-1] == "紅" and red_run > 3:
        s, reason = -1, f"紅燈已連續 {red_run} 個月（超過 3 個月）"
    else:
        s = 0
        reason = f"紅燈連續 {red_run} 個月，未超過 3 個月" if lights[-1] == "紅" else f"目前{lights[-1]}燈"
    cur = rows[-1]
    return {
        "id": "light", "name": "景氣對策信號", "period": cur["x"], "score": s, "reason": reason,
        "value": f"{cur['y']} 分", "sub": f"{cur['light']}燈",
        "chart": {"kind": "bar", "ymin": 9, "ymax": 45, "ticks": [9, 17, 23, 32, 38, 45],
                  "points": rows[-24:]},
        "freq": "每月下旬公布",
    }


# ---------- 3. 新台幣匯率 ----------
def fx_rate() -> dict:
    text = fetch(CBC_FX).decode("utf-8-sig")
    rows = []
    for r in csv.reader(io.StringIO(text)):
        if len(r) >= 2 and r[0].strip().isdigit():
            try:
                rows.append((r[0].strip(), float(r[1])))
            except ValueError:
                pass
    vals = [v for _, v in rows]
    ma = lambda i: sum(vals[i - 9:i + 1]) / 10
    pts = [{"x": f"{d[:4]}-{d[4:6]}-{d[6:]}", "y": v, "ma": round(ma(i), 3)}
           for i, (d, v) in enumerate(rows) if i >= 9][-120:]
    cur, m10 = vals[-1], ma(len(vals) - 1)
    if cur < m10:
        s, reason = 1, "低於 10 日均線，台幣偏升值"
    elif cur > m10:
        s, reason = -1, "高於 10 日均線，台幣偏貶值"
    else:
        s, reason = 0, "等於 10 日均線"
    return {
        "id": "fx", "name": "新台幣匯率（USD/TWD）", "period": pts[-1]["x"], "score": s, "reason": reason,
        "value": f"{cur:.3f}", "sub": f"10 日均線 {m10:.3f}",
        "chart": {"kind": "line", "fmt": ".3f", "ma_label": "10 日線", "points": pts},
        "freq": "每個營業日",
    }


# ---------- 4. 外資買賣超 ----------
def foreign_flow() -> dict:
    hist = load_state("foreign_flow.json")
    today = datetime.now(TPE).date()
    start = max((date.fromisoformat(max(hist)) + timedelta(days=1)) if hist else today - timedelta(days=75),
                today - timedelta(days=75))
    d = start
    while d <= today:
        if d.weekday() < 5:
            try:
                j = json.loads(fetch(TWSE_BFI.format(d=d.strftime("%Y%m%d"))))
            except Exception as e:  # noqa: BLE001
                print(f"warn: TWSE {d} {e}", file=sys.stderr)
                j = {}
            if j.get("stat") == "OK":
                net = 0
                for row in j["data"]:
                    if row[0].startswith("外資"):
                        net += int(row[3].replace(",", ""))
                hist[d.isoformat()] = net
            time.sleep(2.5)  # 證交所限制請求頻率
        d += timedelta(days=1)
    save_state("foreign_flow.json", hist)
    days = sorted(hist)
    nets = [hist[k] for k in days]
    pts = [{"x": k, "y": round(sum(nets[i - 9:i + 1]) / 1e8, 1), "day": round(hist[k] / 1e8, 1)}
           for i, k in enumerate(days) if i >= 9][-40:]
    total10 = sum(nets[-10:])
    if total10 > FOREIGN_THRESHOLD:
        s, reason = 1, "近 10 日累計買超超過 500 億"
    elif total10 < -FOREIGN_THRESHOLD:
        s, reason = -1, "近 10 日累計賣超超過 500 億"
    else:
        s, reason = 0, "近 10 日累計買賣超未超過 ±500 億"
    return {
        "id": "foreign", "name": "外資買賣超（上市）", "period": days[-1], "score": s, "reason": reason,
        "value": f"{total10 / 1e8:+,.0f} 億", "sub": f"近 10 日累計｜最新一日 {nets[-1] / 1e8:+,.1f} 億",
        "chart": {"kind": "bar_pm", "unit": "億", "refs": [{"v": 500, "label": "+500 億"}, {"v": -500, "label": "−500 億"}],
                  "points": pts},
        "freq": "每個交易日",
    }


# ---------- 5. M1B − M2 ----------
def money_gap() -> dict:
    text = fetch(CBC_MS).decode("utf-8-sig")
    rd = csv.reader(io.StringIO(text))
    header = [h.replace(" ", "") for h in next(rd)]
    i1 = next(i for i, h in enumerate(header) if "Ｍ１Ｂ" in h and "年增率" in h)
    i2 = next(i for i, h in enumerate(header) if "Ｍ２" in h and "年增率" in h)
    pts = []
    for r in rd:
        try:
            a, b = float(r[i1]), float(r[i2])
        except (ValueError, IndexError):
            continue
        per = r[0].replace("M", "-")
        pts.append({"x": per, "y": round(a - b, 2), "m1b": round(a, 2), "m2": round(b, 2), "raw": a - b})
    vals = [p.pop("raw") for p in pts]
    s = streak(vals, 2)
    reason = {1: "M1B−M2 連續 2 個月上升", -1: "M1B−M2 連續 2 個月下降", 0: "未連續 2 個月同方向"}[s]
    cur = pts[-1]
    return {
        "id": "money", "name": "M1B 年增率 − M2 年增率", "period": cur["x"], "score": s, "reason": reason,
        "value": f"{cur['y']:+.2f} 個百分點", "sub": f"M1B {cur['m1b']:.2f}%｜M2 {cur['m2']:.2f}%",
        "chart": {"kind": "line", "ref": 0, "ref_label": "0（黃金交叉線）", "fmt": ".2f", "points": pts[-24:]},
        "freq": "每月下旬公布",
    }


# ---------- 6-8. 美國信用利差 ----------
SPREADS = [("BAMLC0A1CAAA", "aaa", "美國 AAA 級信用利差"),
           ("BAMLC0A4CBBB", "bbb", "美國 BBB 級信用利差"),
           ("BAMLH0A3HYC", "ccc", "美國 CCC 級信用利差")]


def credit_spread(sid: str, iid: str, name: str) -> dict:
    start = (datetime.now(TPE).date() - timedelta(days=270)).isoformat()
    rows = []
    for r in csv.reader(io.StringIO(fetch(FRED_CSV.format(sid=sid, start=start), {"User-Agent": "curl/8.5.0"}).decode("utf-8-sig"))):
        try:
            rows.append((r[0], float(r[1])))
        except (ValueError, IndexError):
            continue  # 表頭或缺值（"."）
    vals = [v for _, v in rows]
    ma = lambda i: sum(vals[i - 9:i + 1]) / 10
    pts = [{"x": d, "y": v, "ma": round(ma(i), 3)} for i, (d, v) in enumerate(rows) if i >= 9][-120:]
    cur, m10 = vals[-1], ma(len(vals) - 1)
    if cur < m10:
        s, reason = 1, "低於 10 日線，利差下降"
    elif cur > m10:
        s, reason = -1, "高於 10 日線，利差上升"
    else:
        s, reason = 0, "等於 10 日線"
    return {
        "id": iid, "name": name, "period": rows[-1][0], "score": s, "reason": reason,
        "value": f"{cur:.2f}%", "sub": f"10 日線 {m10:.3f}%",
        "chart": {"kind": "line", "ma_label": "10 日線", "unit": "%", "points": pts},
        "freq": "美國每個營業日（FRED 約延遲 1–2 天）",
    }


def label(total: int, n: int) -> str:
    big = (n + 1) // 2
    return "多" if total >= big else "偏多" if total > 0 else "中性" if total == 0 else "偏空" if total > -big else "空"


def main(out_path: str) -> None:
    inds, errors = [], []
    jobs = [(f.__name__, f) for f in (pmi_new_orders, business_signal, fx_rate, foreign_flow, money_gap)]
    jobs += [(iid, (lambda a=(sid, iid, name): credit_spread(*a))) for sid, iid, name in SPREADS]
    for jname, fn in jobs:
        try:
            inds.append(fn())
        except Exception as e:  # noqa: BLE001 一項失敗不影響其他項
            errors.append(f"{jname}: {e}")
            print(f"error: {jname}: {e}", file=sys.stderr)
    out = Path(out_path)
    if errors and out.exists():
        # 失敗的指標沿用上次結果，避免網頁少一張卡
        old = {i["id"]: i for i in json.loads(out.read_text(encoding="utf-8")).get("indicators", [])}
        have = {i["id"] for i in inds}
        for k, v in old.items():
            if k not in have:
                v["stale"] = True
                inds.append(v)
    order = ["pmi_no", "light", "fx", "foreign", "money", "aaa", "bbb", "ccc"]
    inds.sort(key=lambda i: order.index(i["id"]) if i["id"] in order else 99)
    total = sum(i["score"] for i in inds)
    n = len(inds)
    data = {
        "updated_at": datetime.now(TPE).isoformat(timespec="minutes"),
        "total": {"score": total, "label": label(total, n), "max": n},
        "indicators": inds,
        "errors": errors,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"總分 {total:+d}（{label(total, n)}）")
    for i in inds:
        print(f"  {i['name']}: {i['score']:+d} {i['value']} {i['reason']}")
    if len(errors) == len(jobs):
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "docs" / "data.json"))
