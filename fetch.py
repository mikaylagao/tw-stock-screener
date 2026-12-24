# -*- coding: utf-8 -*-
"""抓取證交所(TWSE)、櫃買中心(TPEx)每日行情、投信買賣超、處置公告，存成正規化 JSON。

用法：
  py fetch.py                       # 補到今天（自動從最後一個已存日期接續；首次從 2026-04-01 開始）
  py fetch.py --from 20260401 --to 20261106
  py fetch.py --refetch 20261105    # 重抓某日
"""
import argparse, datetime as dt, json, os, re, ssl, sys, time, urllib.request, urllib.error

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
DAILY = os.path.join(DATA, "daily")
DISPOSAL_FILE = os.path.join(DATA, "disposal.json")
HISTORY_START = "20260401"  # 與原平台相同的 MACD 歷史起點
UA = {"User-Agent": "Mozilla/5.0 (tw-stock-screener; personal use)"}
SLEEP = 2.5  # 官方網站有頻率限制，勿調太低
STOCK_RE = re.compile(r"^[1-9]\d{3}$")  # 一般股票（排除 ETF/權證/特別股等）

_last_call = {"twse": 0.0, "tpex": 0.0}


def log(*a):
    print(*a, flush=True)


def http_json(url, host):
    wait = SLEEP - (time.time() - _last_call[host])
    if wait > 0:
        time.sleep(wait)
    for attempt in range(4):
        try:
            _last_call[host] = time.time()
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=40) as r:
                txt = r.read(20_000_000).decode("utf-8", "replace")
            return json.loads(txt)
        except Exception as e:  # 網路中斷、被限流、回應不完整等皆重試
            log(f"  ! {host} 重試 {attempt + 1}: {e!r}")
            time.sleep(6 * (attempt + 1))
    return None


def num(s):
    if s is None:
        return None
    s = str(s).replace(",", "").strip()
    if s in ("", "--", "---", "----", "X", "除權息", "除息", "除權"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def roc(d):  # 20261105 -> 2026/11/05
    return f"{d[:4]}/{d[4:6]}/{d[6:]}"


def roc_to_ymd(s):  # 115/11/05 -> 20261105
    m = re.match(r"\s*(\d{2,3})/(\d{1,2})/(\d{1,2})", s)
    if not m:
        return None
    return f"{int(m.group(1)) + 1911:04d}{int(m.group(2)):02d}{int(m.group(3)):02d}"


# ---------------- 各資料源 ----------------

def fetch_twse_quotes(d):
    j = http_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d}&type=ALLBUT0999&response=json", "twse")
    if j is None:
        return {"ok": False, "err": "連線失敗"}
    if j.get("stat") != "OK":
        return {"ok": False, "nodata": True, "err": j.get("stat")}
    for tb in j.get("tables", []):
        f = tb.get("fields") or []
        if f and f[0] == "證券代號" and "收盤價" in f:
            rows = {}
            for r in tb.get("data", []):
                code = r[0].strip()
                if not STOCK_RE.match(code):
                    continue
                sign_raw = r[9]
                chg = num(r[10])
                if "X" in sign_raw:
                    chg = None  # 不比價，參考價無法由此推得
                elif "-" in sign_raw and chg is not None:
                    chg = -chg
                elif "+" not in sign_raw and chg is not None:
                    chg = 0.0 if chg == 0 else chg
                rows[code] = [r[1].strip(), num(r[5]), num(r[6]), num(r[7]), num(r[8]), num(r[2]), chg, None]
            return {"ok": True, "rows": rows}
    return {"ok": False, "nodata": True, "err": "找不到個股收盤行情表"}


def fetch_tpex_quotes(d):
    j = http_json(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={roc(d)}&type=EW&response=json", "tpex")
    if j is None:
        return {"ok": False, "err": "連線失敗"}
    tbs = [t for t in j.get("tables", []) if t and t.get("data")]
    if not tbs or str(j.get("date")) != d:
        return {"ok": False, "nodata": True, "err": "無資料"}
    tb = tbs[0]
    rows = {}
    for r in tb["data"]:
        code = r[0].strip()
        if not STOCK_RE.match(code):
            continue
        chg_s = str(r[3]).strip().replace(",", "")
        try:
            chg = float(chg_s)
        except ValueError:
            chg = None
        rows[code] = [r[1].strip(), num(r[4]), num(r[5]), num(r[6]), num(r[2]), num(r[7]), chg, num(r[15])]
    return {"ok": True, "rows": rows}


def _fidx(fields, *names):
    """依欄位名稱找索引（官方欄位名稱可能微調，找不到回 None）。"""
    for n in names:
        for k, f in enumerate(fields):
            if n in str(f).replace(" ", ""):
                return k
    return None


def fetch_twse_inst(d):
    j = http_json(f"https://www.twse.com.tw/rwd/zh/fund/T86?date={d}&selectType=ALLBUT0999&response=json", "twse")
    if j is None:
        return {"ok": False, "err": "連線失敗"}
    if j.get("stat") != "OK":
        return {"ok": False, "nodata": True, "err": j.get("stat")}
    fields = j.get("fields", [])
    idx = fields.index("投信買賣超股數") if "投信買賣超股數" in fields else 10
    # 外資 = 外陸資買賣超(不含外資自營商) + 外資自營商買賣超
    f1 = _fidx(fields, "外陸資買賣超股數(不含外資自營商)", "外資買賣超股數(不含外資自營商)")
    f2 = _fidx(fields, "外資自營商買賣超股數")
    rows, fi = {}, {}
    for r in j.get("data", []):
        code = r[0].strip()
        if STOCK_RE.match(code):
            rows[code] = num(r[idx])
            a = num(r[f1]) if f1 is not None else None
            b = num(r[f2]) if f2 is not None else 0.0
            fi[code] = None if a is None else a + (b or 0.0)
    out = {"ok": True, "rows": rows}
    if f1 is not None:
        out["fi"] = fi
    return out


def fetch_tpex_inst(d):
    j = http_json(f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={roc(d)}&response=json", "tpex")
    if j is None:
        return {"ok": False, "err": "連線失敗"}
    tbs = [t for t in j.get("tables", []) if t and t.get("data")]
    if not tbs or str(j.get("date")) != d:
        return {"ok": False, "nodata": True, "err": "無資料"}
    rows, fi = {}, {}
    for r in tbs[0]["data"]:
        code = r[0].strip()
        if STOCK_RE.match(code) and len(r) >= 24:
            rows[code] = num(r[13])  # 投信買賣超股數（第4組：外資不含自營/外資自營/外資合計/投信）
            fi[code] = num(r[10])    # 外資及陸資合計買賣超股數（第3組）
    return {"ok": True, "rows": rows, "fi": fi, "fields": (tbs[0].get("fields") or [])[:14]}


# ---------------- 處置公告 ----------------

def _period(s):
    parts = re.split(r"[~～]", s or "")
    if len(parts) != 2:
        return None, None
    return roc_to_ymd(parts[0]), roc_to_ymd(parts[1])


def fetch_disposal(start, end):
    out = []
    j = http_json(f"https://www.twse.com.tw/rwd/zh/announcement/punish?startDate={start}&endDate={end}&response=json", "twse")
    ok_twse = bool(j and j.get("stat") == "OK")
    if ok_twse:
        f = j.get("fields", [])
        for r in j.get("data", []):
            code = str(r[f.index("證券代號")]).strip()
            if not STOCK_RE.match(code):
                continue
            s, e = _period(r[f.index("處置起迄時間")])
            out.append({"mkt": "上市", "code": code, "name": str(r[3]).strip(), "pub": roc_to_ymd(r[1]),
                        "start": s, "end": e, "kind": str(r[f.index("處置措施")]).strip()})
    j = http_json(f"https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate={roc(start)}&endDate={roc(end)}&response=json", "tpex")
    tbs = [t for t in (j or {}).get("tables", []) if t and t.get("data")]
    ok_tpex = bool(j and j.get("stat") == "ok")
    for tb in tbs:
        for r in tb["data"]:
            code = str(r[2]).strip()
            if not STOCK_RE.match(code):
                continue
            s, e = _period(r[5])
            name = re.sub(r"\(.*", "", str(r[3])).strip()
            out.append({"mkt": "上櫃", "code": code, "name": name, "pub": roc_to_ymd(r[1]),
                        "start": s, "end": e, "kind": str(r[7]).strip()})
    return ok_twse, ok_tpex, out


def update_disposal(start, end):
    db = {"records": [], "covered": {}}
    if os.path.exists(DISPOSAL_FILE):
        with open(DISPOSAL_FILE, encoding="utf-8") as fh:
            db = json.load(fh)
    s = dt.datetime.strptime(start, "%Y%m%d").date()
    e = dt.datetime.strptime(end, "%Y%m%d").date()
    keyset = {(r["mkt"], r["code"], r["pub"], r["start"], r["end"]) for r in db["records"]}
    cur = s
    while cur <= e:
        nxt = min(cur + dt.timedelta(days=30), e)
        a, b = cur.strftime("%Y%m%d"), nxt.strftime("%Y%m%d")
        log(f"處置公告 {a}~{b}")
        ok1, ok2, recs = fetch_disposal(a, b)
        for r in recs:
            k = (r["mkt"], r["code"], r["pub"], r["start"], r["end"])
            if k not in keyset:
                keyset.add(k)
                db["records"].append(r)
        if ok1:
            db["covered"]["上市"] = max(db["covered"].get("上市", ""), b)
        if ok2:
            db["covered"]["上櫃"] = max(db["covered"].get("上櫃", ""), b)
        cur = nxt + dt.timedelta(days=1)
    db["fetchedAt"] = dt.datetime.now().isoformat(timespec="seconds")
    with open(DISPOSAL_FILE, "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False)


# ---------------- 每日主流程 ----------------

def day_path(d):
    return os.path.join(DAILY, f"{d}.json")


def load_day(d):
    p = day_path(d)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    return None


PARTS = [("twse", fetch_twse_quotes), ("tpex", fetch_tpex_quotes),
         ("inst_twse", fetch_twse_inst), ("inst_tpex", fetch_tpex_inst)]


def _official_ok(part):
    return bool(part.get("ok")) and not part.get("provisional")


PROV_CHECK_FILE = os.path.join(DATA, "prov_check.json")


def _record_prov_check(d, key, prov, off):
    """官方收盤行情公布時，比對同日暫行版（開、高、低、收、量），結果存 data/prov_check.json 供追蹤。"""
    diff = []
    for c, r in prov.get("rows", {}).items():
        q = off["rows"].get(c)
        if q and any((r[i] is None) != (q[i] is None) or (r[i] is not None and abs(r[i] - q[i]) > 1e-6)
                     for i in (1, 2, 3, 4, 5)):
            diff.append(c)
    missing = [c for c in off["rows"] if c not in prov.get("rows", {})]
    log(f"  {d} {key} 暫行版與官方比對：{len(diff)}/{len(prov.get('rows', {}))} 檔不同，暫行版缺 {len(missing)} 檔")
    if diff:
        print(f"::warning::{d} {key} 暫行版有 {len(diff)} 檔與官方收盤不同（{'、'.join(diff[:10])}）", flush=True)
    db = {}
    if os.path.exists(PROV_CHECK_FILE):
        with open(PROV_CHECK_FILE, encoding="utf-8") as fh:
            db = json.load(fh)
    db.setdefault(d, {})[key] = {"checkedAt": dt.datetime.now().isoformat(timespec="seconds"),
                                 "closeChecked": bool(prov.get("closeChecked")), "n": len(prov.get("rows", {})),
                                 "diff": len(diff), "diffCodes": diff[:50], "missing": missing[:50]}
    for old_d in sorted(db)[:-30]:
        db.pop(old_d)
    with open(PROV_CHECK_FILE, "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, indent=1)


def fetch_day(d, force=False):
    cur = None if force else load_day(d)
    if cur and (cur.get("holiday") or all(_official_ok(cur.get(k, {})) for k, _ in PARTS)):
        return cur
    cur = cur or {"date": d}
    # 先抓上市行情判斷是否休市；暫行資料（收盤後即時行情快照）會在官方資料公布後被取代
    for key, fn in PARTS:
        old = cur.get(key, {})
        if _official_ok(old):
            continue
        res = fn(d)
        res.pop("fields", None)
        if res.get("ok") and old.get("provisional") and key in ("twse", "tpex"):
            _record_prov_check(d, key, old, res)
        if res.get("ok") or not old.get("provisional"):
            cur[key] = res
        log(f"  {d} {key}: {'OK ' + str(len(res.get('rows', {}))) if res.get('ok') else res.get('err')}")
        if key == "tpex" and not cur["twse"].get("ok") and cur["twse"].get("nodata") and res.get("nodata") \
                and not cur.get("tpex", {}).get("provisional"):
            # 兩市場都無資料
            today = dt.date.today().strftime("%Y%m%d")
            if d < today:
                cur = {"date": d, "holiday": True}
            else:
                cur = None  # 今天尚未收盤或尚未公布，不存
            break
    if cur is not None:
        cur["fetchedAt"] = dt.datetime.now().isoformat(timespec="seconds")
        with open(day_path(d), "w", encoding="utf-8") as fh:
            json.dump(cur, fh, ensure_ascii=False, separators=(",", ":"))
    return cur


# ---------------- 收盤後即時行情暫行版，15:30以官方資料校正（證交所基本市況報導即時行情）----------------
FETCH_STATUS_FILE = os.path.join(os.path.dirname(DAILY), "fetch_status.json")  # 最近一次暫行版結果
PROV_EARLIEST = "1330"       # 收盤時間；此前即時行情還不是當日收盤，不執行暫行版
OFFICIAL_EARLIEST = "1350"   # 官方收盤行情最早約 14:00 公布；此前不浪費時間嘗試
PROV_DISPOSAL_DAYS = 10      # 暫行版只補最近 10 天處置公告（單一區段，2 次請求）；完整 45 天由官方版更新

def _latest_official_codes():
    """取最近一個官方交易日的代號清單，作為即時行情查詢名單。"""
    for f in sorted(os.listdir(DAILY), reverse=True):
        d = load_day(f[:8])
        if d and _official_ok(d.get("twse", {})) and _official_ok(d.get("tpex", {})):
            return {"twse": list(d["twse"]["rows"]), "tpex": list(d["tpex"]["rows"])}
    return {"twse": [], "tpex": []}


MIS_WORKERS = 1   # 即時行情同時請求數；12/17 實測 13:30 並行請求幾乎全被擋，改為逐批循序（正常約 10 秒一個市場）
MIS_GAP = 0.2     # 同一執行緒兩批之間的間隔
MIS_TIMEOUT = 6          # 單次請求逾時秒數（正常 1 秒內回應；12/17 每次逾時白等 30 秒）
MIS_RETRY_ROUNDS = 20    # 失敗或短少的批次，逐批循序重試的最多輪數（實際由時限決定）
MIS_RETRY_GAP = 0.5      # 循序重試時，每批之間的間隔（秒）
MIS_BACKOFF = 1.0        # 第 n 輪重試前先等 n × 2 秒（被限流時讓伺服器喘口氣）
MIS_BACKOFF_MAX = 3.0    # 每輪等待上限
MIS_OMIT_GIVEUP = 2      # 請求成功但回應裡一直沒有的代號（停牌、轉板等），被略過幾次就不再重抓
MIS_DEADLINE = 120       # 單獨呼叫 fetch_mis 時的時限（秒）
MIS_BUDGET = 360         # 暫行版晚開始時（例如 14:05 補跑）兩市場合計時限（秒）；準時開始時以 MIS_END 為準
MIS_TWSE_SHARE = 0.45    # 第一輪上市最多用掉剩餘時間的 45%，其餘留給上櫃；沒抓齊的之後輪流補抓
MIS_RESERVE = 20         # 第一輪上櫃先留 20 秒，讓兩市場還能輪流補抓
MIS_MIN_COVERAGE = 0.99  # 抓到的檔數低於名單 99% 視為不完整，不寫入（歷來官方日間檔數變動都在 0.3% 內）
# 收盤價判定：即時行情每檔的資料時間 t 要 ≥ 13:30:00 才是收盤撮合後的最終價。
# 12/17～12/22 實測：13:30:10～13:32:30 之間抓到的多數股票仍是 13:25 前的盤中價（t < 13:30:00），
# 約 13:32 後才陸續換成收盤價；收盤後數值與官方收盤行情完全一致（12/22 上市 1,095 檔 0 差異）。
MIS_CLOSE_T = "13:30:00"
MIS_READY_SHARE = 0.9    # 第一批（哨兵）有 9 成以上已是收盤價，才開始抓全部
MIS_READY_POLL = 4       # 等收盤價時每幾秒看一次哨兵
MIS_END = "13:37:50"     # 暫行版抓取最晚結束時間（12/23 實測抓完到部署完成 64 秒，13:39 前上線，部署重試一次仍在 13:40 前）
MIS_QUICK_RETRY = 3      # 斷線（DNS 查不到、連線被切、回應不是 JSON）同一批馬上重試幾次；逾時不在此重試


def _mis_request(url):
    req = urllib.request.Request(url, headers={**UA, "Referer": "https://mis.twse.com.tw/stock/index.jsp"})
    with urllib.request.urlopen(req, timeout=MIS_TIMEOUT) as r:
        return json.loads(r.read(5_000_000).decode("utf-8", "replace"))


def _mis_batch(ex, batch_codes):
    """單次請求一批代號；失敗回傳 None（由 fetch_mis 決定何時、如何重試）。"""
    batch = "|".join(f"{ex}_{c}.tw" for c in batch_codes)
    url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch={batch}"
    for attempt in range(1, MIS_QUICK_RETRY + 1):
        try:
            j = _mis_request(url)
            if not isinstance(j, dict) or not isinstance(j.get("msgArray"), list):
                raise ValueError(f"回應格式不符：{str(j)[:80]}")
            return j
        except Exception as e:
            timeout = isinstance(e, TimeoutError) or "timed out" in str(e)
            log(f"  ! mis {ex} 批次（{batch_codes[0]}…，{len(batch_codes)} 檔）失敗（第 {attempt} 次）: {e!r}")
            if timeout or attempt == MIS_QUICK_RETRY:
                return None
            time.sleep(0.3 * attempt)  # 斷線多半一兩秒內就恢復（12/23 上櫃連續 DNS 失敗），馬上再試
    return None


def _mis_row(m):
    z = num(m.get("z"))
    if z is None and isinstance(m.get("trade"), dict):
        z = num(m["trade"].get("z"))
    y, v = num(m.get("y")), num(m.get("v"))
    return [m.get("n", "").strip(), num(m.get("o")), num(m.get("h")), num(m.get("l")), z,
            v * 1000 if v is not None else None,
            round(z - y, 4) if (z is not None and y is not None) else None, None, num(m.get("u"))]


def fetch_mis(d, codes, ex, deadline=None, prev=None):
    """回傳暫行版行情。收盤價取最後成交價（z，若無則取最近一筆成交 trade.z）。

    第一輪並行抓取（正常情況約數秒完成）；請求失敗、或回傳檔數短少的代號，
    改為逐批循序、逐輪拉長等待再抓，直到補齊、用完輪數或超過時限。
    請求成功、但回應裡連續 MIS_OMIT_GIVEUP 次都沒有的代號（停牌、轉板等）不再重抓，免得把時間耗在抓不到的股票。
    deadline：絕對時間（time.time()），不給則為現在起 MIS_DEADLINE 秒。
    prev：前一次已確認是收盤價的資料（代號 → 列），這次只補抓其餘代號，結果合併。
    最後檢查覆蓋率：低於 MIS_MIN_COVERAGE 回傳 ok=False（partial=True），不當成完整資料。
    """
    from concurrent.futures import ThreadPoolExecutor
    t0 = time.time()
    deadline = deadline or (t0 + MIS_DEADLINE)
    rows, seen, stale, as_of = dict(prev or {}), set(prev or {}), set(), ""
    omitted = {}
    todo = [c for c in codes if c not in rows]  # 代號 → 請求成功但回應沒有它的次數

    def absorb(j):
        nonlocal as_of
        for m in (j or {}).get("msgArray", []):
            c = m.get("c")
            if c:
                seen.add(c)
            if m.get("d") != d or not c:
                continue  # 非當日資料（休市或尚未開盤）
            if not _mis_final(m):
                stale.add(c)        # 還是盤中價：不收、之後重抓；抓不到就缺值，不拿盤中價代替
                seen.discard(c)
                continue
            stale.discard(c)
            rows[c] = _mis_row(m)
            as_of = max(as_of, m.get("t") or "")

    chunks = [todo[k:k + 100] for k in range(0, len(todo), 100)]

    def take(batch_codes, j):
        absorb(j)
        if j is not None:
            got = {m.get("c") for m in j.get("msgArray", [])}
            for c in batch_codes:
                if c not in got:
                    omitted[c] = omitted.get(c, 0) + 1

    def first(c):
        if time.time() > deadline:
            return None
        j = _mis_batch(ex, c)
        time.sleep(MIS_GAP)
        return j

    with ThreadPoolExecutor(max_workers=MIS_WORKERS) as pool:
        for c, j in zip(chunks, pool.map(first, chunks)):  # 依批次順序回傳，結果與循序相同
            take(c, j)

    for rnd in range(1, MIS_RETRY_ROUNDS + 1):
        lost = [c for c in codes if c not in seen]  # 沒被回傳過的代號（請求失敗、回應短少或仍是盤中價）
        missing = [c for c in lost if omitted.get(c, 0) < MIS_OMIT_GIVEUP]
        if not missing:
            if lost:
                log(f"  mis {ex} 有 {len(lost)} 檔證交所一直沒有回傳（{'、'.join(lost[:5])}），不再重抓")
            break
        wait = min(MIS_BACKOFF * rnd, MIS_BACKOFF_MAX)
        if time.time() + wait > deadline:
            log(f"  ! mis {ex} 已達時限（耗時 {time.time() - t0:.0f} 秒），停止重試，仍缺 {len(missing)} 檔")
            break
        log(f"  mis {ex} 第 {rnd} 輪補抓：缺 {len(missing)} 檔（其中 {len(stale & set(missing))} 檔還是盤中價），先等 {wait:.0f} 秒")
        time.sleep(wait)
        for k in range(0, len(missing), 100):  # 逐批循序，避免再次被限流
            if time.time() > deadline:
                break
            take(missing[k:k + 100], _mis_batch(ex, missing[k:k + 100]))
            time.sleep(MIS_RETRY_GAP)

    if stale:
        log(f"  ! mis {ex} 有 {len(stale)} 檔到時限仍未出現收盤價（{'、'.join(sorted(stale)[:10])}），列為缺值，不用盤中價代替")
    if not rows and stale:
        return {"ok": False, "partial": True, "count": 0, "stale": sorted(stale), "rows_partial": rows,
                "err": f"收盤價尚未公布（{len(stale)} 檔仍是盤中價），不寫入"}
    if not rows and not seen:
        # 一筆回應都沒拿到：連線或限流問題，不是休市
        return {"ok": False, "partial": True, "count": 0, "rows_partial": rows,
                "err": f"即時行情連不上（{len(codes)} 檔都沒有回應）"}
    if not rows:
        return {"ok": False, "nodata": True, "err": "即時行情無當日資料（尚未收盤或休市）"}
    cover = len(rows) / len(codes) if codes else 1.0
    info = f"{len(rows)}/{len(codes)} 檔（{cover:.0%}），耗時 {time.time() - t0:.0f} 秒"
    if cover < MIS_MIN_COVERAGE:
        return {"ok": False, "partial": True, "count": len(rows), "stale": sorted(stale), "rows_partial": rows,
                "asOf": as_of, "err": f"收盤價不完整：只抓到 {info}，不寫入"}
    return {"ok": True, "provisional": True, "closeChecked": True, "asOf": as_of, "rows": rows,
            "coverage": round(cover, 4), "stale": sorted(stale), "fetchedAt": dt.datetime.now().isoformat(timespec="seconds")}


def _mis_final(m):
    """即時行情這一檔是否已是收盤撮合後的最終價（資料時間 ≥ 13:30:00）。"""
    return (m.get("t") or "") >= MIS_CLOSE_T


def wait_for_close(d, codes, ex, until):
    """收盤後即時行情要等一兩分鐘才換成收盤價：先反覆抓第一批（哨兵），
    9 成以上是收盤價才回傳 True；到 until 仍未就緒回傳 False。"""
    batch = codes[:100]
    n = 0
    while True:
        n += 1
        j = _mis_batch(ex, batch)
        if j is not None:
            today = [m for m in j["msgArray"] if m.get("d") == d]
            fin = sum(1 for m in today if _mis_final(m))
            ts = sorted({m.get("t") or "" for m in today})
            log(f"  等收盤價 {ex} 第 {n} 次 {dt.datetime.now():%H:%M:%S}：{fin}/{len(today)} 檔已是收盤價"
                f"（資料時間 {ts[0] if ts else '-'}～{ts[-1] if ts else '-'}）")
            if today and fin >= len(today) * MIS_READY_SHARE:
                return True
            if j["msgArray"] and not today:
                return True  # 非當日資料（休市）：交給 fetch_mis 判斷
        if time.time() + MIS_READY_POLL > until:
            return False
        time.sleep(MIS_READY_POLL)


def fetch_markets(d, codes, need, end_t):
    """在 end_t 前抓齊需要的市場。第一輪：上市最多用剩餘時間的 MIS_TWSE_SHARE，上櫃用到結束前
    MIS_RESERVE 秒；之後還沒抓齊的市場輪流補抓（只抓缺的代號），把剩下的時間平分，不讓某一市場獨占。"""
    res = {}
    t0 = time.time()
    for key, ex in need:
        if key == "twse" and len(need) == 2:
            dl = t0 + (end_t - t0) * MIS_TWSE_SHARE
        else:
            dl = max(time.time() + 5, end_t - MIS_RESERVE)
        res[key] = fetch_mis(d, codes[key], ex, deadline=dl)
    for rnd in range(1, 4):
        todo = [(k, ex) for k, ex in need if res[k].get("partial") and res[k].get("rows_partial") is not None]
        left = end_t - time.time()
        if not todo or left < 5:
            break
        for i, (key, ex) in enumerate(todo):
            share = (end_t - time.time()) / (len(todo) - i)
            log(f"  {key} 補抓第 {rnd} 次：已有 {len(res[key]['rows_partial'])}/{len(codes[key])} 檔，可用 {share:.0f} 秒")
            res[key] = fetch_mis(d, codes[key], ex, deadline=time.time() + share, prev=res[key]["rows_partial"])
    return res


def run_provisional():
    os.makedirs(DAILY, exist_ok=True)
    d = dt.date.today().strftime("%Y%m%d")
    if dt.date.today().weekday() >= 5:
        log("週末，不抓暫行版"); return
    if dt.datetime.now().strftime("%H%M") < PROV_EARLIEST:
        # GitHub 排程常延遲十幾小時，13:31 的排程可能半夜才跑；收盤前不抓，也不記錄成「未發布」
        log(f"現在 {dt.datetime.now():%H:%M} 尚未收盤（{PROV_EARLIEST[:2]}:{PROV_EARLIEST[2:]} 前），暫行版不執行"); return
    codes = _latest_official_codes()
    if dt.datetime.now().strftime("%H%M") >= OFFICIAL_EARLIEST:
        log(f"== 暫行版 {d}：先嘗試官方收盤行情")
        cur = fetch_day(d) or load_day(d) or {"date": d}
    else:
        log(f"== 暫行版 {d}：官方收盤行情尚未公布，直接抓即時行情")
        cur = load_day(d) or {"date": d}
    if cur.get("holiday"):
        log("休市"); return
    changed = False
    detail = {}
    # 抓取最晚結束時間：準時開始（13:30 左右）以 13:36:40 為準；晚開始（補跑）則給 MIS_BUDGET 秒
    end_abs = dt.datetime.combine(dt.date.today(), dt.time.fromisoformat(MIS_END)).timestamp()
    end_t = max(end_abs, time.time() + MIS_BUDGET)
    need = [(k, ex) for k, ex in (("twse", "tse"), ("tpex", "otc")) if not _official_ok(cur.get(k, {}))]
    if need:
        k0, ex0 = need[0]
        # 等哨兵出現收盤價；最多等到結束前 90 秒（留時間抓全部）
        if not wait_for_close(d, codes[k0], ex0, end_t - 90):
            log("  ! 等不到收盤價，仍照常抓取：盤中價的股票會列為缺值、不寫入盤中價")
    for key in ("twse", "tpex"):
        if (key, "tse" if key == "twse" else "otc") not in need:
            log(f"  {key} 已有官方資料")
    results = fetch_markets(d, codes, need, end_t)
    for key, ex in need:
        res = results[key]
        detail[key] = {"ok": bool(res.get("ok")), "n": len(res.get("rows", {})) or res.get("count", 0),
                       "expected": len(codes[key]), "nodata": bool(res.get("nodata")),
                       "stale": res.get("stale", [])}
        log(f"  {key} 即時快照: {'OK ' + str(len(res['rows'])) + ' 檔，資料時間 ' + res['asOf'] if res.get('ok') else res.get('err')}")
        if not res.get("ok"):
            # 不完整的快照不寫入，以免篩選結果漏股；GitHub 執行紀錄顯示警告
            print(f"::warning::暫行版 {key} {res.get('err')}", flush=True)
        old = cur.get(key, {})
        if res.get("ok") and old.get("provisional") and old.get("closeChecked") \
                and len(old.get("rows", {})) > len(res["rows"]):
            # 只保留「已確認是收盤價」的舊暫行版；修正前的暫行版可能混有盤中價，一律換掉
            log(f"  {key} 既有暫行版檔數較多（{len(old['rows'])}），保留既有資料")
            continue
        if res.get("ok"):
            cur[key] = res; changed = True
    if changed and not all(cur.get(k, {}).get("ok") for k in ("twse", "tpex")):
        # 只有一個市場完整時不寫入，避免網站只列出半個市場
        print("::warning::暫行版只有一個市場完整，今天的暫行版不寫入", flush=True)
        changed = False
    if changed:
        for k, _ in PARTS:
            cur.setdefault(k, {"ok": False, "err": "尚未公布"})
        cur["fetchedAt"] = dt.datetime.now().isoformat(timespec="seconds")
        with open(day_path(d), "w", encoding="utf-8") as fh:
            json.dump(cur, fh, ensure_ascii=False, separators=(",", ":"))
    # 記錄這次暫行版的結果；沒寫入時網站會以紅字說明「今天資料不完整、尚未發布」
    published = all(cur.get(k, {}).get("ok") for k in ("twse", "tpex"))
    # 兩個市場都回「無當日資料」＝休市（或盤後資料尚未產生），不是抓取失敗
    nodata = bool(detail) and all(v.get("nodata") for v in detail.values())
    with open(FETCH_STATUS_FILE, "w", encoding="utf-8") as fh:
        json.dump({"date": d, "at": dt.datetime.now().isoformat(timespec="seconds"),
                   "published": published, "nodata": nodata, "detail": detail}, fh, ensure_ascii=False)
    update_disposal((dt.date.today() - dt.timedelta(days=PROV_DISPOSAL_DAYS)).strftime("%Y%m%d"), d)


# ---------------- 外資買賣超回補（舊資料只存投信）----------------
FOREIGN_DIR = os.path.join(DATA, "foreign")


def has_foreign(d):
    """該日兩市場是否都已有外資資料（存在當日檔的 fi 欄，或 data/foreign/ 回補檔）。"""
    cur = load_day(d) or {}
    p = os.path.join(FOREIGN_DIR, f"{d}.json")
    fb = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
    return all("fi" in cur.get(k, {}) or fb.get(k, {}).get("ok") for k in ("inst_twse", "inst_tpex"))


def backfill_foreign(limit=30, part=None):
    """為已存的官方交易日補抓外資買賣超，寫到 data/foreign/YYYYMMDD.json（不改動每日檔）。"""
    os.makedirs(FOREIGN_DIR, exist_ok=True)
    days = []
    for f in sorted(os.listdir(DAILY)):
        d = f[:8]
        cur = load_day(d)
        if not cur or cur.get("holiday") or not _official_ok(cur.get("twse", {})):
            continue
        if not has_foreign(d):
            days.append(d)
    if part:  # "k/n"：多台機器分工，各抓 1/n 的日期
        k, n = map(int, part.split("/"))
        days = [d for d in days if int(d) % n == k]
    days = days[-limit:] if limit else days
    log(f"== 外資回補：{len(days)} 天")
    shown = False
    for d in days:
        p = os.path.join(FOREIGN_DIR, f"{d}.json")
        old = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {"date": d}
        for key, fn in (("inst_twse", fetch_twse_inst), ("inst_tpex", fetch_tpex_inst)):
            if old.get(key, {}).get("ok"):
                continue
            res = fn(d)
            if res.get("ok") and "fi" in res:
                if not shown and res.get("fields"):
                    log("  上櫃欄位：", res["fields"]); shown = True
                old[key] = {"ok": True, "rows": res["fi"]}
            else:
                old[key] = {"ok": False, "err": res.get("err") or "無外資欄位"}
            log(f"  {d} 外資 {key}: {'OK ' + str(len(old[key]['rows'])) if old[key].get('ok') else old[key]['err']}")
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(old, fh, ensure_ascii=False, separators=(",", ":"))


def run(start=None, end=None, refetch=None, progress=None):
    os.makedirs(DAILY, exist_ok=True)
    today = dt.date.today()
    end = end or today.strftime("%Y%m%d")
    if refetch:
        fetch_day(refetch, force=True)
        days = []
    else:
        start = start or HISTORY_START
        s = dt.datetime.strptime(start, "%Y%m%d").date()
        e = dt.datetime.strptime(end, "%Y%m%d").date()
        days = []
        while s <= e:
            if s.weekday() < 5:
                days.append(s.strftime("%Y%m%d"))
            s += dt.timedelta(days=1)
    for i, d in enumerate(days):
        if progress:
            progress(f"抓取 {d}（{i + 1}/{len(days)}）")
        fetch_day(d)
    # 處置公告：首次抓全區間，之後只更新最近 45 天（含已公告的未來處置期間）
    if progress:
        progress("抓取處置公告")
    db_exists = os.path.exists(DISPOSAL_FILE)
    ds = (today - dt.timedelta(days=45)).strftime("%Y%m%d") if db_exists else (start or HISTORY_START)
    update_disposal(ds, today.strftime("%Y%m%d"))
    # 舊資料沒有外資：每次補最近 30 天，數次之後補齊（首次可用 --backfill-foreign 0 一次補完）
    if progress:
        progress("補外資買賣超")
    backfill_foreign(30)
    if progress:
        progress("完成")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start")
    ap.add_argument("--to", dest="end")
    ap.add_argument("--refetch")
    ap.add_argument("--provisional", action="store_true", help="收盤後即時行情暫行版（15:30以官方資料校正）")
    ap.add_argument("--backfill-foreign", type=int, default=None, help="補抓外資買賣超（天數，0=全部）")
    ap.add_argument("--part", default=None, help="外資回補分工，例如 0/4")
    a = ap.parse_args()
    if a.backfill_foreign is not None:
        backfill_foreign(a.backfill_foreign, a.part)
    elif a.provisional:
        run_provisional()
    else:
        run(a.start, a.end, a.refetch, progress=lambda m: log("==", m))
