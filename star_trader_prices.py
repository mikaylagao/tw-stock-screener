# -*- coding: utf-8 -*-
"""Star Trader 星際操盤（兒子的股市學習遊戲）用的每日行情：site/star-trader/prices.json。

由 build.py 在產生網站時呼叫；任何錯誤都只印警告，不影響選股網站發布。
資料來源：data/daily（與選股網站同一份官方收盤資料）＋證交所 FMTQIK 加權指數（抓不到就用 star_trader_taiex.json 既有值）。
"""
import datetime as dt, glob, json, os, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
N = 60
UA = {"User-Agent": "Mozilla/5.0 (tw-stock-screener; personal use)"}


def _r2(x):
    return None if x is None else round(float(x), 2)


def _taiex(days):
    tx = {}
    seed = os.path.join(BASE, "star_trader_taiex.json")
    if os.path.exists(seed):
        with open(seed, encoding="utf-8") as fh:
            tx.update(json.load(fh))
    months = sorted({d[:6] for d in days})[-3:]
    for ym in months:
        try:
            url = f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={ym}01&response=json"
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
            f = j.get("fields") or []
            i = next(k for k, n in enumerate(f) if "加權" in n)
            for row in j.get("data") or []:
                y, m, d = row[0].strip().split("/")
                v = float(str(row[i]).replace(",", ""))
                if 5000 < v < 200000:
                    tx[f"{int(y) + 1911}{m}{d}"] = v
        except Exception as e:
            print(f"  ! Star Trader 加權指數 {ym} 抓取失敗（沿用既有值）：{e!r}", flush=True)
    return [[d, tx[d]] for d in sorted(tx)][-N:]


def build(site_dir):
    files = sorted(glob.glob(os.path.join(BASE, "data", "daily", "*.json")))
    days = []
    for f in files:
        try:
            with open(f, encoding="utf-8") as fh:
                j = json.load(fh)
        except Exception:
            continue
        t, p = j.get("twse") or {}, j.get("tpex") or {}
        if not (t.get("ok") and p.get("ok")):
            continue
        if len(t.get("rows") or {}) < 900 or len(p.get("rows") or {}) < 700:  # 不完整的暫行版不用
            continue
        days.append((j["date"], t["rows"], p["rows"], j.get("fetchedAt")))
    days = days[-N:]
    if not days:
        print("  ! Star Trader：沒有完整的每日行情，略過", flush=True)
        return
    last_date, lt, lp, fetched = days[-1]
    stocks = {}
    for mi, rows in ((0, lt), (1, lp)):
        for code, r in rows.items():
            name, o, h, l, c, vol, chg = r[:7]
            if c is None:
                continue
            hist = []
            for d in days:
                x = d[1 + mi].get(code)
                hist.append(_r2(x[4]) if x and x[4] is not None else None)
            prev = _r2(c - chg) if chg is not None else None
            stocks[code] = [name, mi, _r2(o), _r2(h), _r2(l), _r2(c), int((vol or 0) // 1000), prev, hist]
    up = sum(1 for s in stocks.values() if s[7] is not None and s[5] > s[7])
    down = sum(1 for s in stocks.values() if s[7] is not None and s[5] < s[7])
    res = {"date": last_date, "fetchedAt": fetched, "dates": [d[0] for d in days],
           "taiex": _taiex([d[0] for d in days]),
           "breadth": {"up": up, "down": down, "flat": len(stocks) - up - down}, "stocks": stocks}
    out = os.path.join(site_dir, "star-trader")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "prices.json"), "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"Star Trader 行情：{last_date}，{len(stocks)} 檔，加權指數到 {res['taiex'][-1][0] if res['taiex'] else '無'}", flush=True)


if __name__ == "__main__":
    build(os.path.join(BASE, "site"))
