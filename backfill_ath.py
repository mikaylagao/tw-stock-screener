# -*- coding: utf-8 -*-
"""回補「上市以來歷史最高價」基準 → data/ath_base.json

只需偶爾執行（可分批、可續跑）。資料來源：FinMind TaiwanStockPrice（未還原價格，每檔一次請求取得完整歷史）。
每檔只取「專案資料起點之前」的最高價；起點之後的資料由 data/daily 提供。
用法：python backfill_ath.py [--limit 250]      # 每次最多處理 250 檔，重跑會接續
環境變數 FINMIND_TOKEN（選填）：有 token 額度較高。
"""
import argparse, glob, json, os, sys, time, urllib.parse, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "data", "ath_base.json")
API = "https://api.finmindtrade.com/api/v4/data"


def first_day():
    fs = sorted(glob.glob(os.path.join(BASE, "data", "daily", "*.json")))
    return os.path.basename(fs[0])[:8] if fs else None


def latest_codes():
    for f in sorted(glob.glob(os.path.join(BASE, "data", "daily", "*.json")), reverse=True):
        d = json.load(open(f, encoding="utf-8"))
        codes = set()
        for k in ("twse", "tpex"):
            if d.get(k, {}).get("ok"):
                codes |= set(d[k]["rows"])
        if codes:
            return sorted(c for c in codes if len(c) == 4 and c.isdigit())
    return []


def fetch_max_high(code, end):
    q = {"dataset": "TaiwanStockPrice", "data_id": code, "start_date": "1990-01-01",
         "end_date": f"{end[:4]}-{end[4:6]}-{end[6:]}"}
    tok = os.environ.get("FINMIND_TOKEN")
    if tok:
        q["token"] = tok
    req = urllib.request.Request(API + "?" + urllib.parse.urlencode(q), headers={"User-Agent": "tw-screener"})
    with urllib.request.urlopen(req, timeout=60) as r:
        j = json.load(r)
    if j.get("status") != 200:
        raise RuntimeError(j.get("msg", "error"))
    best = None
    for row in j.get("data", []):
        h = row.get("max")
        if h and h > 0 and (best is None or h > best[0]):
            best = (h, row["date"].replace("-", ""))
    return best  # None = 資料起點之前無交易（新上市）


def main(limit):
    start = first_day()
    if not start:
        sys.exit("無每日資料")
    import datetime as dt
    d0 = dt.datetime.strptime(start, "%Y%m%d").date() - dt.timedelta(days=1)
    end = d0.strftime("%Y%m%d")
    db = {"asOf": end, "stocks": {}}
    if os.path.exists(OUT):
        db = json.load(open(OUT, encoding="utf-8"))
    todo = [c for c in latest_codes() if c not in db["stocks"]][:limit]
    print(f"待處理 {len(todo)} 檔（基準截止 {end}）")
    for n, code in enumerate(todo, 1):
        try:
            best = fetch_max_high(code, end)
        except Exception as e:  # 額度用完或網路錯誤 → 存檔後停止，下次續跑
            print(f"停止於 {code}：{e}")
            break
        db["stocks"][code] = {"h": best[0], "d": best[1]} if best else {"h": None, "d": None}
        if n % 25 == 0:
            json.dump(db, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
            print(f"{n}/{len(todo)}")
        time.sleep(1.5)
    json.dump(db, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    print(f"完成，累計 {len(db['stocks'])} 檔")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=250)
    main(ap.parse_args().limit)
