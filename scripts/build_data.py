#!/usr/bin/env python3
"""台股多空儀表板：抓取五項指標、計算多空分數，輸出 docs/data.json。

規則（2026-12-18 由使用者訂定）：
1. 台灣製造業 PMI 新訂單指數：連續 2 個月上升 +1；連續 2 個月下降 -1；其他 0
2. 景氣對策信號：最近兩個月都是藍燈 +1；目前紅燈且紅燈已連續超過 3 個月 -1；其他 0
3. 新台幣匯率（USD/TWD）：最新收盤低於 20 日均線（台幣升值）+1；高於 20 日均線（台幣貶值）-1
4. 外資買賣超：近 5 個交易日累計買超超過 500 億 +1；累計賣超超過 500 億 -1；其他 0
5. M1B 年增率 − M2 年增率：連續 2 個月上升 +1；連續 2 個月下降 -1；其他 0
6-7. 美國 BBB／CCC 級公司債信用利差（ICE BofA OAS，FRED）：低於 10 日線（利差下降）+1；高於 10 日線（利差上升）-1
8. 加權指數月 KD(9,3,3)：月 K < 20 或 K > D +1；K < D -1
9. 上市融資維持率（融資餘額市值 / 融資金額）：低於 155% +1；高於 190% -1
10. 日本日經 225 與韓國 KOSPI：兩者都高於 60 日線 +1；兩者都低於 60 日線 -1；其他 0
11. 【長線】CCC 利差：高於 60 日線 -1；否則若已從近 120 日最高點回落超過 10% +1（兩者同時成立以 -1 為準）
（2026-12-18 依兩年回測調整：匯率、利差改 20 日線，外資門檻改 1,000 億，拿掉 AAA 利差）
總分 -N ~ +N（N = 指標數）：>= ceil(N/2) 多、正分 偏多、0 中性、負分 偏空、<= -ceil(N/2) 空

資料來源：
- 國發會 景氣指標及燈號 https://data.gov.tw/dataset/6099
- 國發會/中經院 台灣製造業 PMI 月報（ismworld.org 只保留最近兩期，所以程式把新訂單指數存在 data/ 累積）
- 中央銀行 新臺幣對美元收盤匯率 https://data.gov.tw/dataset/7232
- 中央銀行 貨幣總計數（日平均） https://data.gov.tw/dataset/6024
- 臺灣證券交易所 三大法人買賣金額統計表 BFI82U
- FRED（聖路易聯準銀行）ICE BofA 信用利差：BAMLC0A4CBBB、BAMLH0A3HYC
- 臺灣證券交易所 加權指數歷史 MI_5MINS_HIST、融資融券 MI_MARGN、每日收盤 MI_INDEX
"""
import bisect
import csv
import io
import json
import os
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
FRED_API = ("https://api.stlouisfed.org/fred/series/observations?series_id={sid}&api_key={key}"
            "&file_type=json&observation_start=2023-10-01")
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={start}"
TWSE_OHLC = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST?date={d}&response=json"
TWSE_MARGIN = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={d}&selectType=ALL&response=json"
TWSE_CLOSE = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d}&type=ALLBUT0999&response=json"
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=5y&interval=1d"
ASIA_MA = 60
TWSE_BFI = "https://www.twse.com.tw/rwd/zh/fund/BFI82U?type=day&dayDate={d}&response=json"

MONTHS = ["january", "february", "march", "april", "may", "june", "july",
          "august", "september", "october", "november", "december"]
FOREIGN_THRESHOLD = 500e8  # 500 億
FOREIGN_DAYS = 5
FX_MA = 20
SPREAD_MA = 10
MARGIN_LOW, MARGIN_HIGH = 155, 190  # 2026-12-18 回測後由 140/175 調整
INCLUDE_MARGIN = True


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
    ma = lambda i: sum(vals[i - FX_MA + 1:i + 1]) / FX_MA
    pts = [{"x": f"{d[:4]}-{d[4:6]}-{d[6:]}", "y": v, "ma": round(ma(i), 3)}
           for i, (d, v) in enumerate(rows) if i >= FX_MA - 1][-120:]
    cur, m10 = vals[-1], ma(len(vals) - 1)
    if cur < m10:
        s, reason = 1, "低於 20 日均線，台幣偏升值"
    elif cur > m10:
        s, reason = -1, "高於 20 日均線，台幣偏貶值"
    else:
        s, reason = 0, "等於 20 日均線"
    return {
        "id": "fx", "name": "新台幣匯率（USD/TWD）", "period": pts[-1]["x"], "score": s, "reason": reason,
        "value": f"{cur:.3f}", "sub": f"20 日均線 {m10:.3f}",
        "chart": {"kind": "line", "fmt": ".3f", "ma_label": "20 日線", "points": pts},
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
    pts = [{"x": k, "y": round(sum(nets[i - FOREIGN_DAYS + 1:i + 1]) / 1e8, 1), "day": round(hist[k] / 1e8, 1)}
           for i, k in enumerate(days) if i >= FOREIGN_DAYS - 1][-40:]
    total10 = sum(nets[-FOREIGN_DAYS:])
    if total10 > FOREIGN_THRESHOLD:
        s, reason = 1, "近 5 日累計買超超過 500 億"
    elif total10 < -FOREIGN_THRESHOLD:
        s, reason = -1, "近 5 日累計賣超超過 500 億"
    else:
        s, reason = 0, "近 5 日累計買賣超未超過 ±500 億"
    return {
        "id": "foreign", "name": "外資買賣超（上市）", "period": days[-1], "score": s, "reason": reason,
        "value": f"{total10 / 1e8:+,.0f} 億", "sub": f"近 5 日累計｜最新一日 {nets[-1] / 1e8:+,.1f} 億",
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
def fred_series(sid: str) -> list:
    """FRED 序列（2023-10 起），成功時存到 data/fred_{sid}.json；FRED 暫時擋連線時改用快取。"""
    cache = load_state(f"fred_{sid}.json")
    rows = None
    key = os.environ.get("FRED_API_KEY")
    if key:  # 官方 API（需免費金鑰），比網頁下載穩定
        try:
            j = json.loads(fetch(FRED_API.format(sid=sid, key=key)))
            rows = {o["date"]: float(o["value"]) for o in j["observations"] if o["value"] not in (".", "")}
        except Exception as e:  # noqa: BLE001
            print(f"warn: FRED API {sid} {e}", file=sys.stderr)
    for ua in (() if rows else ("curl/8.5.0", "Wget/1.21")):
        try:
            text = fetch(FRED_CSV.format(sid=sid, start="2023-10-01"), {"User-Agent": ua}).decode("utf-8-sig")
        except Exception as e:  # noqa: BLE001
            print(f"warn: FRED {sid} ({ua}) {e}", file=sys.stderr)
            time.sleep(5)
            continue
        rows = {}
        for r in csv.reader(io.StringIO(text)):
            try:
                rows[r[0]] = float(r[1])
            except (ValueError, IndexError):
                continue  # 表頭或缺值（"."）
        break
    if rows:
        cache.update(rows)
        save_state(f"fred_{sid}.json", cache)
    elif not cache:
        raise RuntimeError(f"FRED {sid} 無法取得且沒有快取")
    return sorted(cache.items())


# 2026-12-19 使用者要求短線剔除 BBB，改用 Oracle 股價
SPREADS = [("BAMLH0A3HYC", "ccc", "美國 CCC 級信用利差")]


def credit_spread(sid: str, iid: str, name: str) -> dict:
    rows = fred_series(sid)[-270:]
    vals = [v for _, v in rows]
    ma = lambda i: sum(vals[i - SPREAD_MA + 1:i + 1]) / SPREAD_MA
    pts = [{"x": d, "y": v, "ma": round(ma(i), 3)} for i, (d, v) in enumerate(rows) if i >= SPREAD_MA - 1][-120:]
    cur, m10 = vals[-1], ma(len(vals) - 1)
    if cur < m10:
        s, reason = 1, f"低於 {SPREAD_MA} 日線，利差下降"
    elif cur > m10:
        s, reason = -1, f"高於 {SPREAD_MA} 日線，利差上升"
    else:
        s, reason = 0, f"等於 {SPREAD_MA} 日線"
    return {
        "id": iid, "name": name, "period": rows[-1][0], "score": s, "reason": reason,
        "value": f"{cur:.2f}%", "sub": f"{SPREAD_MA} 日線 {m10:.3f}%",
        "chart": {"kind": "line", "ma_label": f"{SPREAD_MA} 日線", "unit": "%", "points": pts},
        "freq": "美國每個營業日（FRED 約延遲 1–2 天）",
    }


# ---------- 8. 加權指數月 KD ----------
KD_START = (2015, 1)


def taiex_ohlc() -> dict:
    """日 OHLC 快取在 data/taiex_ohlc.json；每次重抓最近兩個月。"""
    cache = load_state("taiex_ohlc.json")
    today = datetime.now(TPE).date()
    recent = {(today.year, today.month), ((today.replace(day=1) - timedelta(days=1)).year,
                                         (today.replace(day=1) - timedelta(days=1)).month)}
    y, m = KD_START
    while (y, m) <= (today.year, today.month):
        if (y, m) in recent or not any(k.startswith(f"{y}-{m:02d}") for k in cache):
            j = json.loads(fetch(TWSE_OHLC.format(d=f"{y}{m:02d}01")))
            for r in j.get("data", []):
                ry, rm, rd = r[0].split("/")
                cache[f"{int(ry) + 1911}-{rm}-{rd}"] = [float(x.replace(",", "")) for x in r[1:5]]
            time.sleep(2)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    save_state("taiex_ohlc.json", cache)
    return cache


def monthly_kd(daily: list) -> list:
    """daily: 依日期排序的 (date, [o,h,l,c])。回傳 [(月份, K, D, 收盤)]，KD(9,3,3)。"""
    bars = {}
    for d, (o, h, l, c) in daily:
        b = bars.setdefault(d[:7], [h, l, c])
        b[0], b[1], b[2] = max(b[0], h), min(b[1], l), c
    months = sorted(bars)
    k = dd = 50.0
    out = []
    for i, mo in enumerate(months):
        win = [bars[x] for x in months[max(0, i - 8):i + 1]]
        hh, ll, c = max(b[0] for b in win), min(b[1] for b in win), bars[mo][2]
        rsv = 50.0 if hh == ll else (c - ll) / (hh - ll) * 100
        k = k * 2 / 3 + rsv / 3
        dd = dd * 2 / 3 + k / 3
        out.append((mo, k, dd, c))
    return out


def kd_score(k: float, d: float) -> int:
    return 1 if k < 20 or k > d else -1 if k < d else 0


def taiex_kd() -> dict:
    kd = monthly_kd(sorted(taiex_ohlc().items()))
    mo, k, d, _ = kd[-1]
    s = kd_score(k, d)
    reason = "月 K 值低於 20" if k < 20 else "月 K 值大於 D 值" if k > d else "月 K 值小於 D 值" if k < d else "K 等於 D"
    return {
        "id": "kd", "name": "加權指數月 KD", "period": mo, "score": s, "reason": reason + "（本月 K 棒尚未收完）",
        "value": f"K {k:.1f}", "sub": f"D {d:.1f}",
        "chart": {"kind": "line", "ma_label": "D 值", "ref": 20, "ref_label": "20", "ymin": 0, "ymax": 100,
                  "ticks": [0, 20, 50, 80, 100],
                  "points": [{"x": m, "y": round(a, 1), "ma": round(b, 1)} for m, a, b, _ in kd[-36:]]},
        "freq": "每個交易日（月線）",
    }


# ---------- 9. 融資維持率 ----------
def margin_ratio_on(d: date):
    m = json.loads(fetch(TWSE_MARGIN.format(d=d.strftime("%Y%m%d"))))
    if m.get("stat") != "OK" or len(m.get("tables", [])) < 2 or not m["tables"][1].get("data"):
        return None
    time.sleep(2)
    p = json.loads(fetch(TWSE_CLOSE.format(d=d.strftime("%Y%m%d"))))
    px = {}
    for t in p.get("tables", []):
        if "每日收盤行情" in (t.get("title") or ""):
            for r in t["data"]:
                try:
                    px[r[0].strip()] = float(r[8].replace(",", ""))
                except ValueError:
                    pass
    if not px:
        return None
    mv = sum(int(r[6].replace(",", "")) * 1000 * px[r[0].strip()]
             for r in m["tables"][1]["data"] if r[0].strip() in px)
    amt = next(int(r[5].replace(",", "")) for r in m["tables"][0]["data"] if r[0].startswith("融資金額")) * 1000
    return round(mv / amt * 100, 2)


def margin_ratio() -> dict:
    hist = load_state("margin_ratio.json")
    today = datetime.now(TPE).date()
    start = (date.fromisoformat(max(hist)) + timedelta(days=1)) if hist else today - timedelta(days=45)
    d = max(start, today - timedelta(days=45))
    while d <= today:
        if d.weekday() < 5:
            try:
                v = margin_ratio_on(d)
                if v:
                    hist[d.isoformat()] = v
            except Exception as e:  # noqa: BLE001
                print(f"warn: 融資維持率 {d} {e}", file=sys.stderr)
            time.sleep(2.5)
        d += timedelta(days=1)
    save_state("margin_ratio.json", hist)
    days = sorted(hist)
    v = hist[days[-1]]
    s = 1 if v < MARGIN_LOW else -1 if v > MARGIN_HIGH else 0
    reason = {1: f"低於 {MARGIN_LOW}%，散戶槓桿已被清洗", -1: f"高於 {MARGIN_HIGH}%，融資過熱",
              0: f"介於 {MARGIN_LOW}% 與 {MARGIN_HIGH}% 之間"}[s]
    return {
        "id": "margin", "name": "上市融資維持率", "period": days[-1], "score": s, "reason": reason,
        "value": f"{v:.1f}%", "sub": "融資餘額市值 ÷ 融資金額（估算）",
        "chart": {"kind": "line", "unit": "%", "refs": [{"v": MARGIN_HIGH, "label": f"{MARGIN_HIGH}%"},
                                                      {"v": MARGIN_LOW, "label": f"{MARGIN_LOW}%"}],
                  "points": [{"x": k, "y": hist[k]} for k in days[-250:]]},
        "freq": "每個交易日",
    }


# ---------- 10. 日韓股市 ----------
def yahoo_closes(sym: str) -> list:
    j = json.loads(fetch(YAHOO_CHART.format(sym=urllib.parse.quote(sym)), {"User-Agent": "Mozilla/5.0"}))
    r = j["chart"]["result"][0]
    off = r["meta"].get("gmtoffset", 0)
    out = {}
    for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
        if c is not None:
            out[datetime.fromtimestamp(t + off, timezone.utc).date().isoformat()] = round(c, 2)
    return sorted(out.items())


def asia_series() -> dict:
    return {"n225": yahoo_closes("^N225"), "kospi": yahoo_closes("^KS11")}


def above_ma(rows: list, upto: str | None = None):
    """回傳 (最新收盤, 60 日線, 日期)；upto 指定時只用該日之前（不含）的資料。"""
    if upto:
        rows = rows[:bisect.bisect_left([d for d, _ in rows], upto)]
    if len(rows) < ASIA_MA:
        return None
    v = [x for _, x in rows[-ASIA_MA:]]
    return rows[-1][1], sum(v) / ASIA_MA, rows[-1][0]


def asia_score(a, b) -> int:
    if a[0] > a[1] and b[0] > b[1]:
        return 1
    if a[0] < a[1] and b[0] < b[1]:
        return -1
    return 0


def asia_markets() -> dict:
    S = asia_series()
    n, k = above_ma(S["n225"]), above_ma(S["kospi"])
    s = asia_score(n, k)
    pos = lambda x: "高於" if x[0] > x[1] else "低於"
    reason = {1: "日、韓都在 60 日線之上", -1: "日、韓都在 60 日線之下", 0: "日、韓方向不一致"}[s]
    def pts(rows):
        v = [x for _, x in rows]
        return [{"x": d, "y": round((x / (sum(v[i - ASIA_MA + 1:i + 1]) / ASIA_MA) - 1) * 100, 2)}
                for i, (d, x) in enumerate(rows) if i >= ASIA_MA - 1]
    pn, pk = pts(S["n225"])[-120:], {p["x"]: p["y"] for p in pts(S["kospi"])}
    return {
        "id": "asia", "name": "日經 225 與韓國 KOSPI", "period": max(n[2], k[2]), "score": s, "reason": reason,
        "value": f"日 {pos(n)}・韓 {pos(k)}",
        "sub": f"日經 {n[0]:,.0f}（60 日線 {n[1]:,.0f}）｜KOSPI {k[0]:,.0f}（60 日線 {k[1]:,.0f}）",
        "chart": {"kind": "line", "unit": "%", "ref": 0, "ref_label": "60 日線", "ma_label": "KOSPI",
                  "points": [{"x": p["x"], "y": p["y"], "ma": pk.get(p["x"], p["y"])} for p in pn]},
        "chart_note": "實線：日經距 60 日線 %；虛線：KOSPI 距 60 日線 %",
        "freq": "每個交易日",
    }


# ---------- 12. Oracle 股價（短線） ----------
ORCL_FAST, ORCL_SLOW = 20, 60


def orcl_score(vals: list) -> int | None:
    """站上 60 日線 +1；跌破 20 日線 −1；介於兩線之間（含高於 60 日線但低於 20 日線）0。"""
    if len(vals) < ORCL_SLOW:
        return None
    c = vals[-1]
    m20, m60 = sum(vals[-ORCL_FAST:]) / ORCL_FAST, sum(vals[-ORCL_SLOW:]) / ORCL_SLOW
    if c > m60 and c >= m20:
        return 1
    if c < m20 and c <= m60:
        return -1
    return 0


def oracle() -> dict:
    rows = yahoo_closes("ORCL")
    vals = [v for _, v in rows]
    s = orcl_score(vals)
    c = vals[-1]
    m20, m60 = sum(vals[-ORCL_FAST:]) / ORCL_FAST, sum(vals[-ORCL_SLOW:]) / ORCL_SLOW
    reason = {1: "站上 60 日線", -1: "低於 20 日線", 0: "介於 20 日線與 60 日線之間"}[s]
    ma = lambda i, w: round(sum(vals[i - w + 1:i + 1]) / w, 2)
    pts = [{"x": d, "y": v, "ma": ma(i, ORCL_SLOW), "ma2": ma(i, ORCL_FAST)}
           for i, (d, v) in enumerate(rows) if i >= ORCL_SLOW - 1][-120:]
    return {
        "id": "orcl", "name": "Oracle（ORCL）股價", "period": rows[-1][0], "score": s, "reason": reason,
        "value": f"US${c:,.2f}", "sub": f"20 日線 {m20:,.2f}｜60 日線 {m60:,.2f}",
        "chart": {"kind": "line", "ma_label": "60 日線", "ma2_label": "20 日線", "unit": "美元", "points": pts},
        "chart_note": "實線：股價；長虛線：60 日線；短虛線：20 日線",
        "freq": "美股每個交易日",
    }


# ---------- 11. 長線 CCC ----------
def ccc_lt_score(vals: list) -> int | None:
    if len(vals) < 60:
        return None
    cur, m60, hi = vals[-1], sum(vals[-60:]) / 60, max(vals[-120:])
    return -1 if cur > m60 else 1 if cur <= hi * 0.9 else 0


def ccc_long() -> dict:
    rows = fred_series("BAMLH0A3HYC")[-400:]
    vals = [v for _, v in rows]
    s = ccc_lt_score(vals)
    cur, m60, hi = vals[-1], sum(vals[-60:]) / 60, max(vals[-120:])
    drop = (1 - cur / hi) * 100
    reason = {-1: "高於 60 日線", 1: f"低於 60 日線，且已從近 120 日高點回落 {drop:.1f}%",
              0: f"低於 60 日線，但距近 120 日高點只回落 {drop:.1f}%（未達 10%）"}[s]
    pts = [{"x": d, "y": v, "ma": round(sum(vals[i - 59:i + 1]) / 60, 3)} for i, (d, v) in enumerate(rows) if i >= 59][-180:]
    return {
        "id": "ccc_lt", "name": "美國 CCC 級信用利差（長線）", "period": rows[-1][0], "score": s, "reason": reason,
        "value": f"{cur:.2f}%", "sub": f"60 日線 {m60:.2f}%｜近 120 日高點 {hi:.2f}%",
        "chart": {"kind": "line", "ma_label": "60 日線", "unit": "%", "points": pts},
        "freq": "美國每個營業日（FRED 約延遲 1–2 天）",
    }


ORDER = ["foreign", "fx", "margin", "orcl", "ccc", "pmi_no", "light", "money", "kd", "asia", "ccc_lt"]
# 2026-12-18 使用者要求分成短線與長線兩個儀表板，各自計分
GROUPS = {
    "short": {"name": "台股短線儀表板", "ids": ["foreign", "fx", "margin", "orcl", "ccc"]},
    "long": {"name": "台股長線儀表板", "ids": ["pmi_no", "light", "money", "kd", "asia", "ccc_lt"]},
}


def group_scores(parts: dict) -> dict:
    out = {}
    for g, meta in GROUPS.items():
        ps = [parts[k] for k in meta["ids"] if k in parts]
        out[g] = {"score": sum(ps), "label": label(sum(ps), len(meta["ids"])), "max": len(meta["ids"])}
    return out


def label(total: int, n: int) -> str:
    big = (n + 1) // 2
    return "多" if total >= big else "偏多" if total > 0 else "中性" if total == 0 else "偏空" if total > -big else "空"


def main(out_path: str) -> None:
    inds, errors = [], []
    jobs = [(f.__name__, f) for f in (pmi_new_orders, business_signal, fx_rate, foreign_flow, money_gap)]
    jobs += [(iid, (lambda a=(sid, iid, name): credit_spread(*a))) for sid, iid, name in SPREADS]
    jobs += [("kd", taiex_kd), ("asia", asia_markets), ("ccc_lt", ccc_long), ("orcl", oracle)]
    if INCLUDE_MARGIN:
        jobs.append(("margin", margin_ratio))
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
            if k not in have and k in ORDER and (k != "margin" or INCLUDE_MARGIN):
                v["stale"] = True
                inds.append(v)
    inds.sort(key=lambda i: ORDER.index(i["id"]) if i["id"] in ORDER else 99)
    groups = group_scores({i["id"]: i["score"] for i in inds})
    for g, meta in GROUPS.items():
        groups[g].update(name=meta["name"], ids=meta["ids"])
    data = {
        "updated_at": datetime.now(TPE).isoformat(timespec="minutes"),
        "groups": groups,
        "indicators": inds,
        "errors": errors,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    for g in groups.values():
        print(f"{g['name']}：{g['score']:+d}（{g['label']}）")
    for i in inds:
        print(f"  {i['name']}: {i['score']:+d} {i['value']} {i['reason']}")
    if len(errors) == len(jobs):
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "docs" / "data.json"))
