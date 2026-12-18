#!/usr/bin/env python3
"""回推 2024 年起每個交易日的多空總分，輸出 docs/history.json。

為了避免「用到當天還不知道的資料」，月資料只在預估公布日之後才採用：
- PMI 新訂單：M 月資料在 M+1 月 2 日後可用
- M1B／M2：M 月資料在 M+1 月 26 日後可用
- 景氣對策信號：M 月資料在 M+1 月 28 日後可用
- 美國信用利差：只用台股交易日「前一天以前」的美國資料
- 日韓股市：只用台股交易日前一天以前的收盤
- 月 KD：用到當天為止的日 K 組成本月 K 棒（與盤中看月 KD 相同）
規則與 build_data.py 相同。
"""
import bisect
import csv
import io
import json
import sys
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_data import (CBC_FX, CBC_MS, FOREIGN_DAYS, FOREIGN_THRESHOLD, FRED_CSV, FX_MA, MARGIN_HIGH,  # noqa: E402
                        MARGIN_LOW, NDC_SIGNAL_ZIP, SPREAD_MA, SPREADS, fetch, kd_score, label,
                        load_state, monthly_kd, save_state, streak, taiex_ohlc, INCLUDE_MARGIN,
                        above_ma, asia_score, asia_series, GROUPS, group_scores, ccc_lt_score)

START = date(2024, 1, 1)
TWSE_INDEX = "https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={d}&response=json"


def avail(month: str, day: int) -> date:
    y, m = int(month[:4]), int(month[5:7])
    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return date(y, m, day)


def monthly_asof(series: list[tuple[str, float]], day: int):
    """回傳 [(可用日, 到該月為止的序列)]，供二分搜尋。"""
    return [avail(mo, day) for mo, _ in series], [v for _, v in series]


def taiex() -> dict:
    cache = load_state("taiex.json")
    today = date.today()
    y, m = START.year, START.month
    while (y, m) <= (today.year, today.month):
        key = f"{y}-{m:02d}"
        if not any(k.startswith(key) for k in cache) or (y, m) >= ((today - timedelta(days=40)).year, (today - timedelta(days=40)).month):
            j = json.loads(fetch(TWSE_INDEX.format(d=f"{y}{m:02d}01")))
            for r in j.get("data", []):
                ry, rm, rd = r[0].split("/")
                cache[f"{int(ry) + 1911}-{rm}-{rd}"] = float(r[4].replace(",", ""))
            time.sleep(2)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    save_state("taiex.json", cache)
    return cache


def main(out_path: str) -> None:
    # 月資料
    pmi = sorted(load_state("pmi_new_orders.json").items())
    z = zipfile.ZipFile(io.BytesIO(fetch(NDC_SIGNAL_ZIP)))
    lights = []
    for info in z.infolist():
        t = z.read(info).decode("utf-8-sig")
        if "景氣對策信號綜合分數" in t.splitlines()[0]:
            for r in csv.DictReader(io.StringIO(t)):
                li = r["景氣對策信號"].strip()
                if li not in ("", "-"):
                    d = r["Date"].strip()
                    lights.append((f"{d[:4]}-{d[4:6]}", li))
    rd = csv.reader(io.StringIO(fetch(CBC_MS).decode("utf-8-sig")))
    header = [h.replace(" ", "") for h in next(rd)]
    i1 = next(i for i, h in enumerate(header) if "Ｍ１Ｂ" in h and "年增率" in h)
    i2 = next(i for i, h in enumerate(header) if "Ｍ２" in h and "年增率" in h)
    money = []
    for r in rd:
        try:
            money.append((r[0].replace("M", "-"), float(r[i1]) - float(r[i2])))
        except (ValueError, IndexError):
            pass
    # 日資料
    fx = []
    for r in csv.reader(io.StringIO(fetch(CBC_FX).decode("utf-8-sig"))):
        if len(r) >= 2 and r[0].strip().isdigit():
            try:
                d = r[0].strip()
                fx.append((f"{d[:4]}-{d[4:6]}-{d[6:]}", float(r[1])))
            except ValueError:
                pass
    flows = sorted(load_state("foreign_flow.json").items())
    spreads = {}
    for sid, iid, _ in SPREADS:
        rows = []
        text = fetch(FRED_CSV.format(sid=sid, start="2023-10-01"), {"User-Agent": "curl/8.5.0"}).decode("utf-8-sig")
        for r in csv.reader(io.StringIO(text)):
            try:
                rows.append((r[0], float(r[1])))
            except (ValueError, IndexError):
                pass
        spreads[iid] = rows
    idx = taiex()
    ohlc = sorted(taiex_ohlc().items())
    oh_d = [d for d, _ in ohlc]
    margin = load_state("margin_ratio.json")
    asia = asia_series()

    pmi_av, pmi_v = monthly_asof(pmi, 2)
    li_av, li_v = monthly_asof(lights, 28)
    mo_av, mo_v = monthly_asof(money, 26)
    fx_d, fx_v = [d for d, _ in fx], [v for _, v in fx]
    fl_d, fl_v = [d for d, _ in flows], [v for _, v in flows]

    def ma_score(dates, vals, upto: str, strict: bool, w: int):
        k = bisect.bisect_left(dates, upto) if strict else bisect.bisect_right(dates, upto)
        if k < w:
            return None
        cur, m = vals[k - 1], sum(vals[k - w:k]) / w
        return 1 if cur < m else -1 if cur > m else 0

    out = []
    for d in sorted(idx):
        if d < START.isoformat():
            continue
        day = date.fromisoformat(d)
        parts = {}
        k = bisect.bisect_right(pmi_av, day)
        parts["pmi_no"] = streak(pmi_v[:k], 2) if k >= 3 else None
        k = bisect.bisect_right(li_av, day)
        if k >= 2:
            ls = li_v[:k]
            run = 0
            for x in reversed(ls):
                if x != "紅":
                    break
                run += 1
            parts["light"] = 1 if ls[-2:] == ["藍", "藍"] else -1 if ls[-1] == "紅" and run > 3 else 0
        k = bisect.bisect_right(mo_av, day)
        parts["money"] = streak(mo_v[:k], 2) if k >= 3 else None
        parts["fx"] = ma_score(fx_d, fx_v, d, strict=False, w=FX_MA)
        k = bisect.bisect_right(fl_d, d)
        if k >= FOREIGN_DAYS:
            s10 = sum(fl_v[k - FOREIGN_DAYS:k])
            parts["foreign"] = 1 if s10 > FOREIGN_THRESHOLD else -1 if s10 < -FOREIGN_THRESHOLD else 0
        for iid, rows in spreads.items():
            parts[iid] = ma_score([r[0] for r in rows], [r[1] for r in rows], d, strict=True, w=SPREAD_MA)
        k = bisect.bisect_right(oh_d, d)
        if k:
            _, kk, dd, _ = monthly_kd(ohlc[:k])[-1]
            parts["kd"] = kd_score(kk, dd)
        if INCLUDE_MARGIN and d in margin:
            v = margin[d]
            parts["margin"] = 1 if v < MARGIN_LOW else -1 if v > MARGIN_HIGH else 0
        rows = spreads["ccc"]
        k = bisect.bisect_left([r[0] for r in rows], d)
        v = ccc_lt_score([r[1] for r in rows[:k]])
        if v is not None:
            parts["ccc_lt"] = v
        a, b = above_ma(asia["n225"], d), above_ma(asia["kospi"], d)
        if a and b:
            parts["asia"] = asia_score(a, b)
        parts = {k: v for k, v in parts.items() if v is not None}
        g = group_scores(parts)
        out.append({"d": d, "taiex": idx[d], "parts": parts,
                    "short": g["short"]["score"], "long": g["long"]["score"],
                    "short_label": g["short"]["label"], "long_label": g["long"]["label"]})
    mx = {k: len(v["ids"]) for k, v in GROUPS.items()}
    Path(out_path).write_text(json.dumps({"start": START.isoformat(), "max": mx, "days": out},
                                         ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{len(out)} 天，{out[0]['d']} ~ {out[-1]['d']}，最新 短線 {out[-1]['short']:+d}／長線 {out[-1]['long']:+d}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).resolve().parent.parent / "docs" / "history.json"))
