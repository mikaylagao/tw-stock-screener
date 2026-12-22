# 一次性檢查：抓目前即時行情原始欄位與官方收盤行情，存檔供比對（不影響網站）
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fetch
d = sys.argv[1]
codes = fetch._latest_official_codes()
out = {"at": time.strftime("%H:%M:%S"), "mis": {}, "official": {}}
for key, ex in (("twse", "tse"), ("tpex", "otc")):
    raw = {}
    cs = codes[key]
    for k in range(0, len(cs), 100):
        for attempt in range(6):
            j = fetch._mis_batch(ex, cs[k:k + 100])
            if j:
                for m in j["msgArray"]:
                    raw[m.get("c")] = m
                break
            time.sleep(2 + attempt)
        time.sleep(0.5)
    out["mis"][key] = raw
    print(key, "mis", len(raw), "/", len(cs), flush=True)
for key, fn in (("twse", fetch.fetch_twse_quotes), ("tpex", fetch.fetch_tpex_quotes)):
    r = fn(d)
    out["official"][key] = r
    print(key, "official", r.get("ok"), len(r.get("rows", {})), r.get("err"), flush=True)
json.dump(out, open(f"probe/out_{d}_{time.strftime('%H%M')}.json", "w"), ensure_ascii=False)
