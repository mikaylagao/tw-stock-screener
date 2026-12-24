# -*- coding: utf-8 -*-
"""篩選引擎：讀取 data/daily/*.json，計算所有指標與條件（三態：True／False／None=未判定）。

回看歷史日期時，只使用截至該日已知的資料（指標皆由 <= t 的資料計算；處置公告只看公布日 <= t）。
"""
import datetime as dt, glob, json, math, os
from decimal import Decimal, ROUND_FLOOR

BASE = os.path.dirname(os.path.abspath(__file__))
DAILY = os.path.join(BASE, "data", "daily")
DISPOSAL_FILE = os.path.join(BASE, "data", "disposal.json")
FOREIGN_DIR = os.path.join(BASE, "data", "foreign")  # 外資買賣超回補（舊的每日檔只存投信）
ATH_FILE = os.path.join(BASE, "data", "ath_base.json")  # 資料起點之前的歷史最高價（backfill_ath.py 產生）
TOL = 1e-8
MACD_MIN = 120

COND_KEYS = ["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8", "c9", "c10", "c11", "c12", "luPrev", "mS", "mG", "mT", "disp"]
STRAT_KEYS = [f"s{i}" for i in range(1, 21)]
TOP_LU20 = 50  # s14：近 20 日收盤漲停次數前 N 名
TOP_LU20_MIN_CLOSE = 100  # s14：先篩收盤價 ≥ 100 元，再取前 N 名
TRUST_TOP = {"s17": 2, "s18": 5, "s19": 10, "s20": 20}  # 投信近 N 個交易日合計淨買超前 50 名
TOP_TRUST = 50
TOP_TRUST_MIN_CLOSE = 100  # 先篩收盤價 ≥ 100 元，再取前 50 名
TOP_TRUST_MAX_CAP = 100e8  # 先剔除實收資本額 100 億元以上（含）的公司
CAPITAL_FILE = os.path.join(BASE, "data", "capital.json")  # fetch_capital.py 產生（官方公司基本資料，單位元）
RANK_KEYS = {"s14", *TRUST_TOP}  # 需與其他股票比較名次，於 screen() 才判定（逐日條件字串中一律為未判定）
ALL_KEYS = COND_KEYS + STRAT_KEYS
ENC = {True: "1", False: "0", None: "?"}
PICKS_NOTICE = "照你的條件篩：近20日漲停過、由弱轉強、沒破前低、量縮、外資＋投信買超、位階不高。回測 2026/5/11～12/16：買進名單隔日平均 -0.18%、五日 -0.75%，和全部股票（-0.14%、-0.84%）差不多，目前看不出優勢；跌破防守價就出場。這是篩選工具，不是投資建議。"
DEC = {"1": True, "0": False, "?": None}


def fmtd(d):  # 20261216 -> 12/16
    return f"{int(d[4:6])}/{int(d[6:8])}"


def AND(*xs):
    if any(x is False for x in xs):
        return False
    if any(x is None for x in xs):
        return None
    return True


def OR(*xs):
    if any(x is True for x in xs):
        return True
    if any(x is None for x in xs):
        return None
    return False


def tick(p):
    if p < 10: return Decimal("0.01")
    if p < 50: return Decimal("0.05")
    if p < 100: return Decimal("0.1")
    if p < 500: return Decimal("0.5")
    if p < 1000: return Decimal("1")
    return Decimal("5")


def calc_limit_up(ref):
    """依官方參考價 ×1.1，按升降單位無條件捨去。"""
    raw = Decimal(str(ref)) * Decimal("1.1")
    t = tick(raw)
    return float((raw / t).to_integral_value(rounding=ROUND_FLOOR) * t)


def calc_limit_down(ref):
    """參考價 ×0.9，按升降單位無條件進位。"""
    raw = Decimal(str(ref)) * Decimal("0.9")
    t = tick(raw)
    return float((raw / t).to_integral_value(rounding="ROUND_CEILING") * t)


def ema_series(vals, n):
    """SMA 初始化的 EMA；回傳與 vals 等長，前 n-1 筆為 None。"""
    out = [None] * len(vals)
    if len(vals) < n:
        return out
    k = 2.0 / (n + 1)
    e = sum(vals[:n]) / n
    out[n - 1] = e
    for i in range(n, len(vals)):
        e = vals[i] * k + e * (1 - k)
        out[i] = e
    return out


def macd_series(closes):
    e12, e26 = ema_series(closes, 12), ema_series(closes, 26)
    dif = [a - b if a is not None and b is not None else None for a, b in zip(e12, e26)]
    valid = [(i, d) for i, d in enumerate(dif) if d is not None]
    dea = [None] * len(closes)
    if valid:
        sig = ema_series([d for _, d in valid], 9)
        for (i, _), s in zip(valid, sig):
            dea[i] = s
    hist = [2 * (d - s) if d is not None and s is not None else None for d, s in zip(dif, dea)]
    return dif, dea, hist


class Engine:
    def __init__(self):
        self.load()

    # ------------------------------------------------------------
    # 資料完整度：每個市場的檔數與前一個官方交易日比較；明顯短少即列為不完整（網站以紅字警示）
    COVER_MIN = {"twse": 0.99, "tpex": 0.99, "inst_twse": 0.90, "inst_tpex": 0.90}
    COVER_NAME = {"twse": "上市行情", "tpex": "上櫃行情", "inst_twse": "上市投信", "inst_tpex": "上櫃投信"}

    def _check_completeness(self, raw):
        last = {}  # 各來源最近一個官方交易日的檔數
        for i, d in enumerate(raw):
            st = self.status[self.days[i]]
            st["cover"], st["short"] = {}, []
            for k in ("twse", "tpex", "inst_twse", "inst_tpex"):
                part = d.get(k, {})
                n = len(part.get("rows", {})) if part.get("ok") else 0
                exp = last.get(k)
                st["cover"][k] = [n, exp]
                if part.get("ok") and exp and n < exp * self.COVER_MIN[k]:
                    st["short"].append(f"{self.COVER_NAME[k]} {n}/{exp} 檔")
                if part.get("ok") and not part.get("provisional"):
                    last[k] = n
            # 暫行版沿用前一、前二日正式投信：那兩天的投信也必須完整
            if st.get("instPending"):
                for dd in st["instPending"]:
                    for k in ("inst_twse", "inst_tpex"):
                        ps = self.status[dd]
                        if not ps.get(k):
                            st["short"].append(f"{fmtd(dd)} {self.COVER_NAME[k]} 缺")
                        elif any(x.startswith(self.COVER_NAME[k]) for x in ps.get("short", [])):
                            st["short"].append(f"{fmtd(dd)} {self.COVER_NAME[k]} 不完整")

    # ------------------------------------------------------------
    def load(self):
        files = sorted(glob.glob(os.path.join(DAILY, "*.json")))
        self.days, self.status, raw = [], {}, []
        for f in files:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
            if d.get("holiday"):
                continue
            if not (d.get("twse", {}).get("ok") or d.get("tpex", {}).get("ok")):
                continue
            self.days.append(d["date"])
            st = {k: bool(d.get(k, {}).get("ok")) for k in ("twse", "tpex", "inst_twse", "inst_tpex")}
            prov = [d[k].get("asOf", "") for k in ("twse", "tpex") if d.get(k, {}).get("provisional")]
            st["provisional"] = bool(prov)
            st["asOf"] = max(prov) if prov else None
            self.status[d["date"]] = st
            raw.append(d)
        self.didx = {d: i for i, d in enumerate(self.days)}
        N = len(self.days)
        # bars[code][i] = (mkt, name, o, h, l, c, v, chg, nextLU, limitToday)
        # limitToday 只有暫行版（即時行情）提供：證交所公布之當日漲停價
        self.bars, self.inst = {}, {}
        for i, d in enumerate(raw):
            for mkt_key, mkt in (("twse", "上市"), ("tpex", "上櫃")):
                part = d.get(mkt_key, {})
                if not part.get("ok"):
                    continue
                for code, r in part["rows"].items():
                    self.bars.setdefault(code, [None] * N)[i] = (mkt, r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7],
                                                                 r[8] if len(r) > 8 else None)
            for ik in ("inst_twse", "inst_tpex"):
                part = d.get(ik, {})
                if part.get("ok"):
                    for code, f in part["rows"].items():
                        self.inst.setdefault(code, {})[i] = f
        self.inst_ok = [(self.status[dd]["inst_twse"], self.status[dd]["inst_tpex"]) for dd in self.days]
        # 暫行版當日投信尚未公布 → 改用前一、前二交易日的正式投信報表，標示「待更新」
        for i, dd in enumerate(self.days):
            st = self.status[dd]
            st["instPending"] = None
            if st["provisional"] and not (st["inst_twse"] and st["inst_tpex"]) and i >= 2:
                st["instPending"] = [self.days[i - 1], self.days[i - 2]]
        self._check_completeness(raw)
        self._load_foreign(raw)
        # 處置
        self.disp_db = {"records": [], "covered": {}}
        if os.path.exists(DISPOSAL_FILE):
            with open(DISPOSAL_FILE, encoding="utf-8") as fh:
                self.disp_db = json.load(fh)
        self.disp_by_code = {}
        for r in self.disp_db["records"]:
            if r.get("start") and r.get("end") and r.get("pub"):
                self.disp_by_code.setdefault(r["code"], []).append(r)
        # 上市以來歷史最高價基準（資料起點之前）
        self.ath_base = {}
        if os.path.exists(ATH_FILE):
            with open(ATH_FILE, encoding="utf-8") as fh:
                self.ath_base = json.load(fh).get("stocks", {})
        # 實收資本額（元）；只有最近一份，過去日期也用同一份
        self.capital, self.capital_asof = {}, None
        if os.path.exists(CAPITAL_FILE):
            with open(CAPITAL_FILE, encoding="utf-8") as fh:
                cj = json.load(fh)
            self.capital, self.capital_asof = cj.get("stocks", {}), min(cj.get("asOf", {}).values(), default=None)
        self._prep()

    # ------------------------------------------------------------
    def _load_foreign(self, raw):
        """外資買賣超：每日檔投信報表的 fi 欄，或 data/foreign/ 回補檔。缺值 None，不補 0。"""
        N = len(self.days)
        self.fi, self.fi_ok = {}, [[False, False] for _ in range(N)]
        last = [None, None]
        for i, d in enumerate(raw):
            p = os.path.join(FOREIGN_DIR, f"{self.days[i]}.json")
            fb = {}
            if os.path.exists(p):
                with open(p, encoding="utf-8") as fh:
                    fb = json.load(fh)
            st = self.status[self.days[i]]
            for m, k in enumerate(("inst_twse", "inst_tpex")):
                part = d.get(k, {})
                if part.get("ok") and "fi" in part:
                    rows = part["fi"]
                elif fb.get(k, {}).get("ok"):
                    rows = fb[k]["rows"]
                else:
                    continue
                self.fi_ok[i][m] = True
                for code, v in rows.items():
                    self.fi.setdefault(code, {})[i] = v
                name = ("上市外資", "上櫃外資")[m]
                if last[m] and len(rows) < last[m] * self.COVER_MIN[k]:
                    st["short"].append(f"{name} {len(rows)}/{last[m]} 檔")
                last[m] = len(rows)
        # 暫行版：買進／出場名單的外資投信用前一交易日正式資料，該日必須齊全
        for i, dd in enumerate(self.days):
            st = self.status[dd]
            if st["provisional"] and i > 0:
                for m, name in ((0, "上市外資"), (1, "上櫃外資")):
                    if not (self.inst_ok[i][m] and self.fi_ok[i][m]) and not self.fi_ok[i - 1][m]:
                        st["short"].append(f"{fmtd(self.days[i - 1])} {name} 缺")

    # ------------------------------------------------------------
    def _prep(self):
        N = len(self.days)
        first = self.days[0] if self.days else "99999999"
        self.pre = {}
        for code, bars in self.bars.items():
            closes, cidx = [], []
            for i, b in enumerate(bars):
                if b and b[5] is not None:
                    closes.append(b[5]); cidx.append(i)
            dif, dea, hist = macd_series(closes)
            pos = {i: k for k, i in enumerate(cidx)}  # day index -> position in closes
            # 每日之前（含）最後一筆有效收盤位置
            upto, k = [-1] * N, -1
            for i in range(N):
                if k + 1 < len(cidx) and cidx[k + 1] == i:
                    k += 1
                upto[i] = k
            # 漲停判定
            lim = [None] * N
            limit_px = [None] * N
            for i, b in enumerate(bars):
                if not b:
                    continue
                mkt, c, chg = b[0], b[5], b[7]
                lp = None
                if b[9]:
                    lp = b[9]  # 暫行版：即時行情的當日漲停價
                elif mkt == "上櫃" and i > 0 and bars[i - 1] and bars[i - 1][0] == "上櫃" and bars[i - 1][8]:
                    lp = bars[i - 1][8]  # 櫃買中心前一日公告之「次日漲停價」
                elif c is not None and chg is not None:
                    ref = round(c - chg, 4)
                    if ref > 0:
                        lp = calc_limit_up(ref)
                limit_px[i] = lp
                if c is None:
                    lim[i] = False if b[6] == 0 else None  # 無成交 → 非收盤漲停
                elif lp is None:
                    lim[i] = None
                else:
                    lim[i] = abs(c - lp) < 1e-6
            # 月 K：各月首次成交開盤、最後收盤（含日期索引）
            mopen, mclose = {}, {}
            for i, b in enumerate(bars):
                if b and b[2] is not None and b[5] is not None:
                    ym = self.days[i][:6]
                    if ym not in mopen:
                        mopen[ym] = (i, b[2])
                    mclose[ym] = (i, b[5])
            # 截至各日（含）之累計最高價
            hmax, m = [None] * N, None
            for i, b in enumerate(bars):
                if b and b[3] is not None and (m is None or b[3] > m):
                    m = b[3]
                hmax[i] = m
            self.pre[code] = dict(hmax=hmax, closes=closes, cidx=cidx, pos=pos, upto=upto, dif=dif, dea=dea, hist=hist,
                                  lim=lim, limit_px=limit_px, mopen=mopen, mclose=mclose)
        self.first_day = first
        # 預先計算每檔每日的條件字串，供「前次符合日」使用
        self.flagstr = {}
        for code in self.bars:
            s = []
            for i in range(N):
                r = self.metrics(code, i) if self.bars[code][i] else None
                s.append("".join(ENC[r["f"][k]] for k in ALL_KEYS) if r else "")
            self.flagstr[code] = s

    # ------------------------------------------------------------
    def _ma5(self, P, i):
        k = P["upto"][i]
        if k < 4:
            return None
        return sum(P["closes"][k - 4:k + 1]) / 5

    def _F(self, code, i, mkt):
        ok = self.inst_ok[i][0 if mkt == "上市" else 1]
        if not ok:
            return None
        return self.inst.get(code, {}).get(i)  # 報表有出但個股未列出 → 缺值 None，不補 0

    def _inst_fallback(self, i, mkt):
        """暫行版且該市場當日投信未公布 → 回傳 (前一, 前二) 交易日索引；否則 None。"""
        if i < 2 or not self.status[self.days[i]]["provisional"]:
            return None
        if self.inst_ok[i][0 if mkt == "上市" else 1]:
            return None
        return (i - 1, i - 2)

    def _trust_window(self, i, n):
        """投信近 n 個交易日的統計期間 [起, 迄] 索引。

        兩市場當日投信都公布才含當日；否則迄日用前一交易日並標示待更新（兩市場用同一期間，名次才能比較）。
        期間內任一天、任一市場的投信報表缺 → 回傳 None（未判定，不當成 0）。
        """
        pending = not all(self.inst_ok[i])
        end = i - 1 if pending else i
        start = end - n + 1
        if start < 0 or not all(all(self.inst_ok[j]) for j in range(start, end + 1)):
            return None, pending
        return (start, end), pending

    def _trust_absent(self, code, j, mkt):
        """報表有出但個股未列出：官方報表只列當天三大法人有買賣的股票，未列出＝投信當天沒有買賣（0 股）。

        該日報表檔數明顯短少時，無法分辨是沒買賣還是漏抓 → None（未判定）。
        """
        b = self.bars[code][j]
        k = "inst_twse" if (b[0] if b else mkt) == "上市" else "inst_tpex"
        n, exp = self.status[self.days[j]]["cover"][k]
        return None if exp and n < exp * self.COVER_MIN[k] else 0

    def _trust_sums(self, code, end, spans, mkt):
        """截至 end（含）往前各期間的投信買賣超股數合計（淨額）；期間內有未判定的日子則為 None。"""
        it, tot, out = self.inst.get(code, {}), 0, {}
        far = max(spans)
        for k in range(1, far + 1):
            j = end - k + 1
            v = it[j] if j in it else self._trust_absent(code, j, mkt)
            if v is None:
                break
            tot += v
            if k in spans:
                out[k] = tot
        return out

    def _rank_trust(self, rows, i):
        """s17～s20：收盤價 ≥100 元、實收資本額未滿 100 億元、近 N 日投信合計淨買超 > 0，取數量最多的前 50 檔；
        同數量收盤價高者在前。查不到資本額的股票列為未判定，並列在 capUnknown 供畫面標示。"""
        wins = {n: self._trust_window(i, n) for n in TRUST_TOP.values()}
        spans = {n: w[1] for n, (w, _) in wins.items() if w}  # 各期間迄日相同，一次累加算完
        allsum = {r["code"]: self._trust_sums(r["code"], max(spans.values()), set(spans), r["mkt"]) if spans else {} for r in rows}
        meta = {}
        for sk, n in TRUST_TOP.items():
            win, pending = wins[n]
            meta[sk] = {"n": n, "from": self.days[win[0]] if win else None, "to": self.days[win[1]] if win else None,
                        "pending": pending}
            sums = {c: x.get(n) for c, x in allsum.items()}
            cand = sorted((r for r in rows if (sums[r["code"]] or 0) > 0 and r["c"] is not None and r["c"] >= TOP_TRUST_MIN_CLOSE),
                          key=lambda r: (-sums[r["code"]], -r["c"], r["code"]))
            unknown = {r["code"] for r in cand if not self.capital.get(r["code"])}
            cand = [r for r in cand if (self.capital.get(r["code"]) or TOP_TRUST_MAX_CAP) < TOP_TRUST_MAX_CAP]
            top = {r["code"] for r in cand[:TOP_TRUST]}
            meta[sk].update(capAsOf=self.capital_asof, capUnknown=[f'{r["code"]} {r["name"]}' for r in rows if r["code"] in unknown])
            for r in rows:
                t = sums[r["code"]]
                r["f"][sk] = None if t is None or r["code"] in unknown else r["code"] in top
                if r["code"] in top:
                    r["cap"] = self.capital[r["code"]]
                    r[f"T{n}"] = t  # 只有上榜的股票附合計股數，避免每日檔變大
        return meta

    def _prev_month_covered(self, ym_prev):
        """資料起點是否涵蓋上個月第一個交易日。"""
        y, m = int(ym_prev[:4]), int(ym_prev[4:])
        d = dt.date(y, m, 1)
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        return self.first_day <= d.strftime("%Y%m%d")

    def _disposal(self, code, i, traded):
        t = self.days[i]
        recs = [r for r in self.disp_by_code.get(code, []) if r["pub"] <= t]
        hit = [r for r in recs if r["end"] == t]
        info = None
        cur = [r for r in recs if r["start"] <= t <= r["end"]]
        if cur:
            r = max(cur, key=lambda r: (r["pub"], r["end"]))
            info = {"start": r["start"], "end": r["end"], "kind": r["kind"], "pub": r["pub"]}
        if not hit:
            return False, info
        # 再次處置：已公告、起始日晚於 t 且與 t 相接的新處置期間 → 未出關
        if any(r["start"] > t and r["pub"] <= t for r in recs):
            return False, info
        # 若期間內曾因停牌順延，可能另有調整後迄日較晚的公告
        if any(r["end"] > t and r["start"] <= t for r in recs):
            return False, info
        if not traded:
            return None, info  # 當日無成交／停牌，可能順延 → 待核對
        return True, info

    # ------------------------------------------------------------
    def metrics(self, code, i):
        bars = self.bars[code]
        b = bars[i]
        if not b:
            return None
        P = self.pre[code]
        mkt, name, o, h, l, c, v, chg = b[:8]
        bp = bars[i - 1] if i > 0 else None
        hp = bp[3] if bp else None
        bpp = bars[i - 2] if i > 1 else None
        hpp = bpp[3] if bpp else None  # 前二交易日最高
        lp_ = bp[4] if bp else None
        vp = bp[6] if bp else None
        cp = bp[5] if bp else None
        op = bp[2] if bp else None
        traded = c is not None
        ref = round(c - chg, 4) if (c is not None and chg is not None) else None
        chg_pct = (c / ref - 1) * 100 if ref else None
        ma5 = self._ma5(P, i) if traded else None
        ma5p = self._ma5(P, i - 1) if i > 0 else None
        vinc = (v / vp - 1) * 100 if (v is not None and vp) else None

        def gt(a, b_):
            return None if a is None or b_ is None else a > b_

        def ge(a, b_):  # 大於等於（含相等；容許浮點誤差）
            return None if a is None or b_ is None else a >= b_ - TOL

        c1 = gt(h, hp)
        c2 = gt(v, vp)
        # 近 20 個交易日曾收盤漲停
        lu20d, lu20n = None, None
        if i >= 19:
            win = [P["lim"][j] if bars[j] else None for j in range(i - 19, i + 1)]
            hits = [j for j, x in zip(range(i - 19, i + 1), win) if x is True]
            lu20n = len(hits) if not any(x is None for x in win) or hits else None
            if hits:
                c3, lu20d = True, self.days[hits[-1]]
            elif any(x is None for x in win):
                c3 = None
            else:
                c3 = False
        else:
            c3 = None
        c4 = None if (o is None or c is None) else round(o, 4) == round(c, 4)
        c5 = gt(ma5, ma5p)
        c6 = None if (v is None or vp is None) else v <= vp * 0.5
        c7 = None if (c is None or ma5 is None) else c < ma5
        fb = self._inst_fallback(i, mkt)
        Fsrc = None
        if fb:
            # 暫行版：投信改用前一、前二日正式報表（待更新），15:30 後官方資料校正
            j1, j2 = fb
            F = self._F(code, j1, bars[j1][0] if bars[j1] else mkt)
            Fp = self._F(code, j2, bars[j2][0] if bars[j2] else mkt)
            Fsrc = [self.days[j1], self.days[j2]]
        else:
            F = self._F(code, i, mkt)
            Fp = self._F(code, i - 1, bp[0]) if (i > 0 and bp) else None
        c8 = AND(None if F is None else F > 0, None if Fp is None else Fp > 0)
        # 月 K
        ym = self.days[i][:6]
        y, m = int(ym[:4]), int(ym[4:])
        pym = f"{y - 1:04d}12" if m == 1 else f"{y:04d}{m - 1:02d}"
        pmO = P["mopen"].get(pym, (None, None))[1]
        pmC = P["mclose"].get(pym, (None, None))[1]
        cm = P["mopen"].get(ym)
        cmO = cm[1] if cm and cm[0] <= i else None
        if not self._prev_month_covered(pym):
            c9 = None
        elif pmO is None or pmC is None:
            # 上月無成交（如新上市）→ 未判定
            c9 = None
        elif not pmC < pmO:
            c9 = False
        else:
            c9 = gt(c, cmO)
        # 成交量放大一倍以上：今日量 ≥ 前一交易日 2 倍（大於等於）
        c11 = None if (v is None or not vp) else v >= vp * 2
        # 創上市以來歷史新高：今日最高價 > 資料起點前的歷史最高價 與 前日以前所有已記錄最高價
        prior = P["hmax"][i - 1] if i > 0 else None
        base = self.ath_base.get(code)
        base_h = base["h"] if base else None
        athp = max([x for x in (base_h, prior) if x is not None], default=None)
        if h is None:
            c12 = None
        elif base is None and self.bars[code][0] is not None:
            c12 = None  # 資料起點即已上市卻無歷史基準 → 未判定
        else:
            ref_h = max([x for x in (base_h, prior) if x is not None], default=None)
            c12 = None if ref_h is None else h > ref_h
        # 低點墊高・量縮：今日最低價 ≥ 前一交易日最低價，且今日量 < 前一交易日
        c10 = AND(ge(l, lp_), None if (v is None or vp is None) else v < vp)
        lu_prev = P["lim"][i - 1] if (i > 0 and bp) else None
        # MACD
        k = P["pos"].get(i)
        mn = P["upto"][i] + 1
        dif = dea = hist = histp = None
        if k is not None and cp is not None and k >= 1 and mn >= MACD_MIN:
            dif, dea, hist, histp = P["dif"][k], P["dea"][k], P["hist"][k], P["hist"][k - 1]
        if hist is None or histp is None:
            mS = mG = mT = None
        else:
            mS = histp < -TOL and hist < -TOL and hist > histp
            mG = histp > TOL and hist > TOL and hist > histp
            mT = histp <= TOL and hist > TOL
        disp, dinfo = self._disposal(code, i, traded and v is not None and v > 0)
        f = dict(c1=c1, c2=c2, c3=c3, c4=c4, c5=c5, c6=c6, c7=c7, c8=c8, c9=c9, c10=c10, c11=c11, c12=c12,
                 luPrev=lu_prev, mS=mS, mG=mG, mT=mT, disp=disp)
        f.update(s1=c1, s2=AND(c3, c7), s3=AND(OR(gt(cp, op), lu_prev), c4), s4=AND(c5, c6), s5=c10, s6=c8,
                 s7=disp, s8=c9, s9=mS, s10=mG, s11=mT, s12=c11, s13=c12, **{k: None for k in RANK_KEYS},
                 s15=AND(c1, gt(o, c)),  # 突破收黑K：今日最高 > 前日最高，且今日收盤 < 今日開盤
                 s16=AND(gt(hp, hpp), gt(hp, h), gt(l, lp_)))  # 突破後回測：昨日最高 > 前天最高、今日最高 < 昨日最高、今日最低 > 昨日最低
        return dict(code=code, name=name, mkt=mkt, o=o, h=h, l=l, c=c, v=v, ref=ref, chg=chg_pct,
                    hp=hp, hpp=hpp, lp=lp_, op=op, cp=cp, vp=vp, lu20n=lu20n, athp=athp, ma5=ma5, ma5p=ma5p, vinc=vinc, lu20d=lu20d,
                    limit=P["limit_px"][i], F=F, Fp=Fp, Fsrc=Fsrc, pmO=pmO, pmC=pmC, cmO=cmO,
                    dif=dif, dea=dea, hist=hist, histp=histp, mn=mn, disp=dinfo, f=f)

    # ------------------------------------------------------------
    def screen(self, date):
        if date not in self.didx:
            return None
        i = self.didx[date]
        rows = []
        for code, bars in self.bars.items():
            if not bars[i]:
                continue
            r = self.metrics(code, i)
            fs = self.flagstr[code]
            last = {}
            for si, sk in enumerate(STRAT_KEYS):
                pos = len(COND_KEYS) + si
                if r["f"][sk] is True:  # 含當天
                    last[sk] = date
                    continue
                if sk in RANK_KEYS:
                    continue
                for j in range(i - 1, -1, -1):
                    if fs[j] and fs[j][pos] == "1":
                        last[sk] = self.days[j]
                        break
            r["last"] = last
            # JSON 不接受 NaN
            for kk, vv in list(r.items()):
                if isinstance(vv, float) and (math.isnan(vv) or math.isinf(vv)):
                    r[kk] = None
            rows.append(r)
        # s14 近 20 日收盤漲停次數前 N 名：先篩收盤價 ≥100 元，再取前 N 名；次數多者在前，同次數以收盤價高者在前
        cand = sorted((r for r in rows if r.get("lu20n") and r["c"] is not None and r["c"] >= TOP_LU20_MIN_CLOSE),
                      key=lambda r: (-r["lu20n"], -r["c"], r["code"]))
        top = {r["code"] for r in cand[:TOP_LU20]}
        for r in rows:
            if r.get("lu20n") is None:
                r["f"]["s14"] = None
            else:
                r["f"]["s14"] = r["code"] in top
        trust_top = self._rank_trust(rows, i)
        cov = self.disp_db.get("covered", {})
        picks, alerts, market, comment = self._picks(rows, date)
        return {
            "picksNotice": PICKS_NOTICE,
            "buyRules": [{"k": k, "n": n, "d": d} for k, n, d in self.BUY_RULES],
            "exitRules": [{"k": k, "n": n, "d": d} for k, n, d in self.EXIT_RULES],
            "trustTop": trust_top,
            "picks": picks,
            "alerts": alerts,
            "market": market,
            "comment": comment,
            "date": date,
            "prevDate": self.days[i - 1] if i > 0 else None,
            "status": self.status[date],
            "prevStatus": self.status[self.days[i - 1]] if i > 0 else None,
            "historyStart": self.days[0],
            "historyCount": i + 1,
            "disposalCovered": cov,
            "disposalFetchedAt": self.disp_db.get("fetchedAt"),
            "rows": rows,
        }

    # ------------------------------------------------------------
    PICK_MIN_CLOSE = 100
    PICK_MIN_LOTS = 500
    PICK_TOP = 12

    ALERT_TOP = 12

    def _nh(self, code, i):
        """(收盤創前 60 日新高, 創前 60 日新低, 創資料期間新高)，結果快取。"""
        cache = self.__dict__.setdefault("_nh_cache", {})
        key = (code, i)
        if key in cache:
            return cache[key]
        bars = self.bars[code]
        b = bars[i]
        res = (None, None, None)
        if b and b[5] is not None:
            c = b[5]
            prev_c = [bars[j][5] for j in range(max(0, i - 60), i) if bars[j] and bars[j][5] is not None]
            nh = nl = na = None
            if len(prev_c) >= 40:
                nh, nl = c > max(prev_c), c < min(prev_c)
            P = self.pre[code]
            k = P["upto"][i - 1] if i > 0 else -1  # 前一日（含）之前的收盤筆數-1
            if k + 1 >= 100:
                if "cmax" not in P:
                    m, acc = float("-inf"), []
                    for x in P["closes"]:
                        m = max(m, x); acc.append(m)
                    P["cmax"] = acc
                na = c > P["cmax"][k]
            res = (nh, nl, na)
        cache[key] = res
        return res

    def _price_state(self, code, i):
        """純價格強弱狀態（只看收盤價、漲跌停，不用均線/MACD/籌碼）。"""
        bars, P = self.bars[code], self.pre[code]
        b = bars[i]
        if not b or b[5] is None:
            return None
        c, h = b[5], b[3]
        nh, nl, na = self._nh(code, i)
        st = {"nh60": nh, "nl60": nl, "nhAll": na}
        # 連漲天數（收盤 > 前一日收盤）
        up, j = 0, i
        while j > 0 and bars[j] and bars[j - 1] and bars[j][5] is not None and bars[j - 1][5] is not None and bars[j][5] > bars[j - 1][5]:
            up += 1; j -= 1
        st["upDays"] = up
        c3 = bars[i - 3][5] if i >= 3 and bars[i - 3] else None
        st["gain3"] = (c / c3 - 1) * 100 if c3 else None
        lim, lp = P["lim"], P["limit_px"][i]
        st["lu"] = lim[i] is True
        st["luPrev"] = i > 0 and lim[i - 1] is True
        st["touchLU"] = bool(lp and h is not None and h >= lp - 1e-6 and c < lp - 1e-6)
        ref = round(c - b[7], 4) if b[7] is not None else None
        st["ld"] = bool(ref and ref > 0 and abs(c - calc_limit_down(ref)) < 1e-6)
        lows5 = [bars[j][4] for j in range(max(0, i - 5), i) if bars[j] and bars[j][4] is not None]
        st["breakLow5"] = bool(lows5) and c < min(lows5)
        # 近 10 日內是否曾創 60 日收盤新高
        st["recentNH"] = any(self._nh(code, k)[0] for k in range(max(1, i - 10), i))
        # 突破整數關卡
        pc = bars[i - 1][5] if i > 0 and bars[i - 1] else None
        step = 10 if c < 100 else 50 if c < 1000 else 100 if c < 5000 else 500
        lvl = int(c // step) * step
        st["round"] = lvl if (pc is not None and lvl > 0 and pc < lvl <= c) else None
        return st

    # 買進名單「跌不下去」與出場名單「漲不上去」的規則（網頁逐條顯示，回測見 PR 說明）
    BUY_RULES = [
        ("lu20", "近20日漲停過", "前 20 個交易日內至少一天收盤漲停；今天收盤漲停的不列入（不追漲停）。"),
        ("turn", "由弱轉強", "前 3 個交易日內曾收在 5 日均線下（拉回過），今天收盤站回 5 日均線、而且比昨天收盤高。"),
        ("nolow", "沒破前低", "近 3 日最低價，高於再往前 10 個交易日的最低價（拉回沒有跌破前面的低點）。"),
        ("vol", "量縮", "近 5 日平均成交量，低於 20 日平均量的 8 成（拉回時賣壓變小）。"),
        ("chip", "外資投信買超", "外資＋投信合計買超（股數 > 0）。13:40 暫行版還沒有當天法人資料，用前一交易日正式資料，卡片上會寫日期。"),
        ("pos", "位階不高", "收盤價在近 60 個交易日高低區間的 80% 以下（不買在相對高檔）。"),
    ]
    EXIT_RULES = [
        ("lu20", "近20日漲停過", "前 20 個交易日內至少一天收盤漲停（近期強勢、可能還抱著的股票）。"),
        ("weak", "由強轉弱", "今天收黑（比昨天收盤低），而且收盤跌破 5 日均線。"),
        ("nohigh", "漲不上去", "近 3 日最高價，沒有超過再往前 10 個交易日的最高價（過不了前高）。"),
        ("vol", "帶量", "今天成交量大於近 5 日平均量（有人在賣）。"),
        ("chip", "外資投信賣超", "外資＋投信合計賣超（股數 < 0）；資料日期同買進名單。"),
    ]
    POS_MAX = 0.8
    VOL_SHRINK = 0.8

    def _chip(self, code, i, mkt):
        """外資＋投信：當天兩者都公布就用當天，否則用前一交易日正式資料。回傳 (日期, 外資, 投信, 合計)。"""
        m = 0 if mkt == "上市" else 1
        for j in (i, i - 1):
            if j >= 0 and self.inst_ok[j][m] and self.fi_ok[j][m]:
                it = self.inst.get(code, {}).get(j)
                fi = self.fi.get(code, {}).get(j)
                tot = None if it is None or fi is None else it + fi
                return self.days[j], fi, it, tot
        return None, None, None, None

    def _swing(self, code, i, mkt):
        """買進／出場規則所需的價量數字；近 21 個交易日有缺 → None（未判定）。"""
        bars, P = self.bars[code], self.pre[code]
        if i < 23:
            return None
        win = [bars[j] for j in range(i - 22, i + 1)]
        if any(b is None or None in (b[3], b[4], b[5]) for b in win):
            return None
        cl = [b[5] for b in win]; hi = [b[3] for b in win]; lo = [b[4] for b in win]; vo = [b[6] or 0 for b in win]
        ma5 = lambda k: sum(cl[k - 4:k + 1]) / 5  # k = win 內索引
        n = len(win) - 1
        h60 = [bars[j][3] for j in range(max(0, i - 60), i + 1) if bars[j] and bars[j][3] is not None]
        l60 = [bars[j][4] for j in range(max(0, i - 60), i + 1) if bars[j] and bars[j][4] is not None]
        lim = P["lim"]
        lu_days = [j for j in range(i - 20, i) if lim[j] is True]
        lu_unknown = any(lim[j] is None for j in range(i - 20, i))
        return dict(c=cl[n], cp=cl[n - 1], ma5=ma5(n), below5=any(cl[n - k] < ma5(n - k) for k in (1, 2, 3)),
                    low3=min(lo[n - 2:]), lowPrev=min(lo[n - 12:n - 2]), high3=max(hi[n - 2:]), highPrev=max(hi[n - 12:n - 2]),
                    v=vo[n], v5=sum(vo[n - 4:]) / 5, v20=sum(vo[n - 19:]) / 20,
                    h60=max(h60), l60=min(l60), lu=lim[i], lu20n=len(lu_days),
                    lu20d=self.days[lu_days[-1]] if lu_days else None, luUnknown=lu_unknown)

    def _picks(self, rows, date):
        """買在跌不下去、賣在漲不上去：技術面、籌碼面、大盤強弱、個股位階。規則固定、可重現。"""
        i = self.didx[date]
        traded = [r for r in rows if r["c"] is not None and r["chg"] is not None]
        up = sum(1 for r in traded if r["chg"] > 0)
        down = sum(1 for r in traded if r["chg"] < 0)
        states = {r["code"]: self._price_state(r["code"], i) for r in traded}
        cnt = lambda key: sum(1 for s in states.values() if s and s.get(key))
        nh, nl, lu, ld = cnt("nh60"), cnt("nl60"), cnt("lu"), cnt("ld")
        nh_prev = sum(1 for code in self.bars if self._nh(code, i - 1)[0]) if i > 0 else None
        weak = down > up * 1.5
        strong_mkt = up > down * 1.5
        market = {"traded": len(traded), "up": up, "down": down, "flat": len(traded) - up - down,
                  "limitUp": lu, "limitDown": ld, "newHigh": nh, "newLow": nl, "newHighPrev": nh_prev,
                  "tone": "弱" if weak else "強" if strong_mkt else "中性"}
        picks, alerts, chip_days = [], [], set()
        for r in traded:
            if r["c"] < self.PICK_MIN_CLOSE or (r["v"] or 0) < self.PICK_MIN_LOTS * 1000:
                continue
            w = self._swing(r["code"], i, r["mkt"])
            if not w:
                continue
            cday, fi, it, tot = self._chip(r["code"], i, r["mkt"])
            rng = w["h60"] - w["l60"]
            pos = (w["c"] - w["l60"]) / rng if rng > 0 else None
            in_disp = bool(r["disp"] and r["disp"]["start"] <= date <= r["disp"]["end"] and r["f"]["s7"] is not True)
            lu20 = True if w["lu20n"] else (None if w["luUnknown"] else False)
            base = {"code": r["code"], "name": r["name"], "mkt": r["mkt"], "c": r["c"], "chg": r["chg"], "v": r["v"],
                    "vinc": r["vinc"], "inDisp": in_disp, "lu20n": w["lu20n"], "lu20d": w["lu20d"],
                    "ma5": round(w["ma5"], 2), "pos": None if pos is None else round(pos * 100, 1),
                    "fi": fi, "it": it, "chip": tot, "chipDay": cday,
                    "v5": w["v5"], "v20": w["v20"]}
            # ---- 買進：跌不下去 ----
            b = {"lu20": AND(lu20, w["lu"] is False),
                 "turn": w["below5"] and w["c"] > w["ma5"] and w["c"] > w["cp"],
                 "nolow": w["low3"] > w["lowPrev"],
                 "vol": w["v5"] < w["v20"] * self.VOL_SHRINK,
                 "chip": None if tot is None else tot > 0,
                 "pos": None if pos is None else pos <= self.POS_MAX}
            if all(v is True for v in b.values()):
                chip_days.add(cday)
                picks.append({**base, "stop": w["low3"], "lowPrev": w["lowPrev"],
                              "why": [f"近20日漲停 {w['lu20n']} 次（最近 {fmtd(w['lu20d'])}）",
                                      f"站回5日均線 {w['ma5']:,.2f}",
                                      f"近3日低 {w['low3']:,.2f} > 前低 {w['lowPrev']:,.2f}",
                                      f"5日均量 {w['v5'] / 1000:,.0f} 張 / 20日均量 {w['v20'] / 1000:,.0f} 張",
                                      f"外資＋投信 {tot / 1000:+,.0f} 張（{fmtd(cday)}）",
                                      f"位階 {pos * 100:.0f}%"]})
            # ---- 出場：漲不上去 ----
            x = {"lu20": lu20,
                 "weak": w["c"] < w["cp"] and w["c"] < w["ma5"],
                 "nohigh": w["high3"] <= w["highPrev"],
                 "vol": w["v"] > w["v5"],
                 "chip": None if tot is None else tot < 0}
            if all(v is True for v in x.values()):
                chip_days.add(cday)
                alerts.append({**base, "highPrev": w["highPrev"],
                               "warn": [f"跌破5日均線 {w['ma5']:,.2f}", f"近3日高 {w['high3']:,.2f} 沒過前高 {w['highPrev']:,.2f}",
                                        f"量 {r['v'] / 1000:,.0f} 張 > 5日均量 {w['v5'] / 1000:,.0f} 張",
                                        f"外資＋投信 {tot / 1000:+,.0f} 張（{fmtd(cday)}）"]})
        # 畫面一律依收盤價由高到低排序
        picks.sort(key=lambda x: (-x["c"], x["code"]))
        alerts.sort(key=lambda x: (-x["c"], x["code"]))
        market["chipDays"] = sorted(d for d in chip_days if d)
        # ---- 盤勢評語 ----
        tone = {"弱": "賣壓明顯、市場偏弱", "強": "買盤積極、市場偏強", "中性": "多空互見"}[market["tone"]]
        cm = [f"今日上漲 {up} 家、下跌 {down} 家，{tone}。收盤創 60 日新高 {nh} 檔、創新低 {nl} 檔；漲停 {lu} 檔、跌停 {ld} 檔。"]
        if nh_prev is not None:
            diff = nh - nh_prev
            cm.append(f"創新高家數較前一交易日{'增加' if diff > 0 else '減少' if diff < 0 else '持平'}"
                      f"{'' if diff == 0 else f' {abs(diff)} 檔'}（{nh_prev} → {nh}）。")
        if weak:
            cm.append("大盤偏弱：買進名單照列，但建議減少張數、嚴守防守價。")
        elif strong_mkt:
            cm.append("大盤偏強：買進名單可正常布局，仍以防守價控管。")
        else:
            cm.append("大盤多空互見：買進名單小量布局。")
        cm.append(f"買進（跌不下去）{len(picks)} 檔、出場（漲不上去）{len(alerts)} 檔。" if (picks or alerts)
                  else "今天沒有符合買進或出場條件的100元以上股票。")
        return picks, alerts, market, cm

    def dates(self):
        return [{"date": d, **self.status[d]} for d in reversed(self.days)]
