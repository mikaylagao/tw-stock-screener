# -*- coding: utf-8 -*-
"""更新公司實收資本額 → data/capital.json（投信買超前 50 名剔除資本額 100 億元以上用）。

來源：證交所、櫃買中心 OpenAPI「公司基本資料」（公開資訊觀測站彙整），欄位為實收資本額，單位：元。
抓不到或檢查不過的市場沿用上一份並保留原日期；不用股數 × 10 推算（面額不一定是 10 元）。
"""
import datetime as dt, json, os, re, sys, time, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
FILE = os.path.join(BASE, "data", "capital.json")
UA = {"User-Agent": "Mozilla/5.0 (tw-stock-screener; personal use)", "Accept": "application/json"}
SRC = {
    "上市": ("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", 900, ("2330", 2000e8, 3500e8)),
    "上櫃": ("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O", 700, ("8299", 15e8, 30e8)),
}
CODE_KEYS = ("公司代號", "SecuritiesCompanyCode")
CAP_KEYS = ("實收資本額", "Paidin.Capital.NTDollars", "PaidinCapital.NTDollars")


def get(url):
    for k in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
                return json.loads(r.read().decode("utf-8-sig"))
        except Exception as ex:
            print(f"  第 {k + 1} 次失敗：{ex!r}", flush=True)
            time.sleep(2)
    return None


def parse(rows):
    out = {}
    for r in rows:
        code = next((str(r[k]).strip() for k in CODE_KEYS if r.get(k)), "")
        cap = next((str(r[k]).replace(",", "").strip() for k in CAP_KEYS if r.get(k)), "")
        if re.fullmatch(r"\d{4}", code) and re.fullmatch(r"\d+(\.\d+)?", cap) and float(cap) > 0:
            out[code] = int(float(cap))
    return out


def main():
    db = {"unit": "元", "asOf": {}, "stocks": {}}
    if os.path.exists(FILE):
        with open(FILE, encoding="utf-8") as fh:
            db = json.load(fh)
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y%m%d")
    bad = 0
    for mkt, (url, least, (code, lo, hi)) in SRC.items():
        if db["asOf"].get(mkt) == today:
            continue
        rows = get(url)
        got = parse(rows) if isinstance(rows, list) else {}
        # 檔數夠、且代表股的數字落在合理範圍（防單位或欄位改變）才採用
        if len(got) < least or not lo <= got.get(code, 0) <= hi:
            print(f"::warning::{mkt}資本額未更新（{len(got)} 檔，{code}={got.get(code)}），沿用 {db['asOf'].get(mkt)} 的資料", flush=True)
            if isinstance(rows, list) and rows:
                print("  欄位：", list(rows[0])[:40], flush=True)
            bad += 1
            continue
        db["stocks"].update(got)  # 已下市的公司保留最後一份，供查過去日期
        db["asOf"][mkt] = today
        print(f"{mkt} {len(got)} 檔", flush=True)
    db["stocks"] = dict(sorted(db["stocks"].items()))
    tmp = os.path.join(BASE, ".capital.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, FILE)
    return bad


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
