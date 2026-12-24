# -*- coding: utf-8 -*-
"""產生可放上 GitHub Pages 的靜態網站：site/（介面 + 預先算好的每日篩選資料）。

用法：py build.py [--days 60]
"""
import argparse, datetime as dt, hashlib, json, multiprocessing as mp, os, shutil, time
import engine

_E = None  # 載入一次後以 fork 共用給各 worker


def _screen_one(args):
    date, out = args
    res = _E.screen(date)
    with open(os.path.join(out, f"{date}.json"), "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False, separators=(",", ":"))
    return date

BASE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(BASE, "web")
SITE = os.path.join(BASE, "site")


def main(keep_days):
    global _E
    t0 = time.time()
    e = _E = engine.Engine()
    if os.path.exists(SITE):
        shutil.rmtree(SITE)
    shutil.copytree(WEB, SITE)
    # 介面版本：index.html 與 dates.json 各放一份，手機停在舊頁時會自己換成新版
    idx = os.path.join(SITE, "index.html")
    with open(idx, encoding="utf-8") as fh:
        html = fh.read()
    web_ver = hashlib.sha256(html.encode("utf-8")).hexdigest()[:12]
    with open(idx, "w", encoding="utf-8") as fh:
        fh.write(html.replace("__WEB_VER__", web_ver))
    out = os.path.join(SITE, "data", "screen")
    os.makedirs(out)
    dates = e.dates()[:keep_days]
    jobs = [(d["date"], out) for d in dates]
    try:  # 多核心平行計算（fork 共用已載入的引擎）；不支援時退回單程序
        with mp.get_context("fork").Pool(min(4, os.cpu_count() or 1)) as pool:
            pool.map(_screen_one, jobs, chunksize=1)
    except (ValueError, OSError):
        for j in jobs:
            _screen_one(j)
    tw = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    last_fetch = None  # 最近一次暫行版結果（沒寫入時網站以紅字說明）
    fs = os.path.join(BASE, "data", "fetch_status.json")
    if os.path.exists(fs):
        with open(fs, encoding="utf-8") as fh:
            last_fetch = json.load(fh)
    # 發布前完整度檢查：最新交易日有缺就在執行紀錄標紅（網站本身也會顯示紅字）
    if dates:
        st0 = e.status[dates[0]["date"]]
        miss = [n for k, n in (("twse", "上市行情"), ("tpex", "上櫃行情")) if not st0.get(k)]
        bad = miss + st0.get("short", [])
        if bad:
            print(f"::error::{dates[0]['date']} 資料不完整：{'、'.join(bad)}", flush=True)
    if last_fetch and not last_fetch.get("published") and not last_fetch.get("nodata") \
            and last_fetch.get("at", "")[11:16] >= "13:30" \
            and (not dates or last_fetch["date"] > dates[0]["date"]):
        print(f"::error::{last_fetch['date']} 暫行版不完整，未發布", flush=True)
    with open(os.path.join(SITE, "data", "dates.json"), "w", encoding="utf-8") as fh:
        json.dump({"dates": dates, "static": True, "generatedAt": tw.strftime("%Y/%m/%d %H:%M"),
                   "lastFetch": last_fetch, "webVer": web_ver}, fh, ensure_ascii=False)
    open(os.path.join(SITE, ".nojekyll"), "w").close()
    try:  # 兒子的股市學習遊戲 Star Trader：與選股網站同一份收盤資料；失敗不影響選股網站
        import star_trader_prices
        star_trader_prices.build(SITE)
    except Exception as ex:
        print(f"::warning::Star Trader 行情未更新：{ex!r}", flush=True)
    print(f"耗時 {time.time() - t0:.1f} 秒")
    print(f"site/ 已產生：{len(dates)} 個交易日（{dates[-1]['date']}～{dates[0]['date']}）" if dates else "無資料")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60)
    main(ap.parse_args().days)
