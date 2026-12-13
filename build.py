# -*- coding: utf-8 -*-
"""產生可放上 GitHub Pages 的靜態網站：site/（介面 + 預先算好的每日篩選資料）。

用法：py build.py [--days 60]
"""
import argparse, datetime as dt, json, multiprocessing as mp, os, shutil, time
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
    with open(os.path.join(SITE, "data", "dates.json"), "w", encoding="utf-8") as fh:
        json.dump({"dates": dates, "static": True, "generatedAt": tw.strftime("%Y/%m/%d %H:%M")}, fh, ensure_ascii=False)
    open(os.path.join(SITE, ".nojekyll"), "w").close()
    print(f"耗時 {time.time() - t0:.1f} 秒")
    print(f"site/ 已產生：{len(dates)} 個交易日（{dates[-1]['date']}～{dates[0]['date']}）" if dates else "無資料")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60)
    main(ap.parse_args().days)
