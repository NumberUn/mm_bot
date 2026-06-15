"""Read-only OKX forensics for a single order_id. Run ON PROD (uses live creds).
Usage: python3 forensic_order_query.py <ordId>
Reports: order details (reduceOnly, state, sz, accFillSz, avgPx, fee), per-fill
list (fillSz/fillPx/fee/ts), and recent position-history for the instrument."""
import json, hmac, base64, hashlib, datetime, urllib.request, configparser, sys, os, glob

INST = "BTC-USDT-SWAP"
OID = sys.argv[1] if len(sys.argv) > 1 else None

ok = None
cands = sorted(glob.glob(".live_pids/classic_BTC_*.ini")) + ["live_configs/secrets.ini"]
for p in cands:
    if os.path.exists(p):
        c = configparser.ConfigParser(); c.read(p)
        if c.has_section("OKX") and c["OKX"].get("api_key", "fake-key") not in ("fake-key", "fake", ""):
            ok = c["OKX"]; print(f"# creds from {p}"); break
if not ok:
    print("NO REAL OKX CREDS FOUND in .live_pids/*.ini or secrets.ini"); sys.exit(1)
K, S, P = ok["api_key"], ok["api_secret"], ok["passphrase"]
BASE = "https://www.okx.com"

def tnow():
    return datetime.datetime.now(datetime.timezone.utc).isoformat("T", "milliseconds").split("+")[0] + "Z"

def get(path):
    ts = tnow(); sig = base64.b64encode(hmac.new(S.encode(), (ts + "GET" + path).encode(), hashlib.sha256).digest()).decode()
    h = {"OK-ACCESS-KEY": K, "OK-ACCESS-SIGN": sig, "OK-ACCESS-TIMESTAMP": ts, "OK-ACCESS-PASSPHRASE": P, "User-Agent": "Mozilla/5.0"}
    try:
        with urllib.request.urlopen(urllib.request.Request(BASE + path, headers=h), timeout=25) as r:
            return json.load(r)
    except Exception as e:
        return {"code": "ERR", "msg": str(e)[:120], "data": []}

def fmt(m):
    try: return datetime.datetime.fromtimestamp(int(m)/1000, datetime.timezone.utc).strftime("%m-%d %H:%M:%S.%f")[:-3]
    except Exception: return m

print(f"=== ORDER {OID} details (/api/v5/trade/order) ===")
r = get(f"/api/v5/trade/order?instId={INST}&ordId={OID}")
print(f"code={r.get('code')} msg={r.get('msg','')[:80]}")
for o in (r.get("data") or []):
    keys = ("ordId","clOrdId","state","side","posSide","ordType","reduceOnly","sz","accFillSz",
            "avgPx","px","fee","feeCcy","fillSz","fillPx","cTime","uTime","category","cancelSource")
    for k in keys: print(f"   {k}: {o.get(k)}")
    print(f"   cTime={fmt(o.get('cTime'))} uTime={fmt(o.get('uTime'))}")

print(f"\n=== FILLS for {OID} (/api/v5/trade/fills-history, last 3mo) ===")
r = get(f"/api/v5/trade/fills-history?instType=SWAP&instId={INST}&ordId={OID}&limit=100")
d = r.get("data") or []
print(f"code={r.get('code')} fills={len(d)} msg={r.get('msg','')[:80]}")
tot_sz = 0.0; tot_fee = 0.0
for f in d:
    print("   ", fmt(f.get("ts")), {k: f.get(k) for k in ("side","fillPx","fillSz","fee","feeCcy","execType","fillPnl")})
    try: tot_sz += float(f.get("fillSz") or 0); tot_fee += float(f.get("fee") or 0)
    except Exception: pass
print(f"   Σ fillSz={tot_sz}  Σ fee={tot_fee}")

print(f"\n=== POSITIONS-HISTORY {INST} (recent closes) ===")
r = get(f"/api/v5/account/positions-history?instType=SWAP&instId={INST}&limit=15")
d = r.get("data") or []
print(f"code={r.get('code')} rows={len(d)} msg={r.get('msg','')[:80]}")
for o in d[:10]:
    print("   open=", fmt(o.get("openTime")), "close=", fmt(o.get("uTime")),
          {k: o.get(k) for k in ("posSide","openAvgPx","closeAvgPx","closeTotalPos","realizedPnl","pnl")})
