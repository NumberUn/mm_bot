"""Read-only OKX query: night-window algo history + actual fills. Run ON PROD."""
import json, hmac, base64, hashlib, datetime, urllib.request, configparser, sys, os
cfg = configparser.ConfigParser()
for p in (".live_pids/classic_BTC_1780866138.ini", ".live_pids/classic_BTC_1780876968.ini", "live_configs/secrets.ini"):
    if os.path.exists(p):
        c = configparser.ConfigParser(); c.read(p)
        if c.has_section("OKX") and c["OKX"].get("api_key", "fake-key") != "fake-key":
            ok = c["OKX"]; break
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
        return {"code": "ERR", "msg": str(e)[:90], "data": []}

def ms(y, mo, d, h, mi):
    return int(datetime.datetime(y, mo, d, h, mi, tzinfo=datetime.timezone.utc).timestamp() * 1000)

def fmt(m):
    try:
        return datetime.datetime.fromtimestamp(int(m) / 1000, datetime.timezone.utc).strftime("%m-%d %H:%M:%S")
    except Exception:
        return m

B0, B1 = ms(2026, 6, 7, 1, 0), ms(2026, 6, 7, 9, 0)  # night trigger window

print("=== orders-algo-history (trigger) ===")
for state in ("effective", "canceled", "order_failed"):
    r = get(f"/api/v5/trade/orders-algo-history?instType=SWAP&instId=BTC-USDT-SWAP&ordType=trigger&state={state}&limit=100")
    d = r.get("data") or []
    win = [o for o in d if B0 <= int(o.get("cTime", 0) or 0) <= B1]
    print(f"  state={state}: code={r.get('code')} returned={len(d)} in_night={len(win)} msg={r.get('msg','')[:50]}")
    for o in win[:6]:
        print("    ", {k: o.get(k) for k in ("algoClOrdId", "state", "triggerPx", "actualPx", "actualSz", "sz", "ordId", "cTime")}, "cT=" + fmt(o.get("cTime")))

print("=== fills-history (actual trades) in night window ===")
r = get(f"/api/v5/trade/fills-history?instType=SWAP&instId=BTC-USDT-SWAP&begin={B0}&end={B1}&limit=100")
d = r.get("data") or []
print(f"  code={r.get('code')} returned={len(d)} msg={r.get('msg','')[:60]}")
for o in d[:10]:
    print("    ", fmt(o.get("ts")), {k: o.get(k) for k in ("side", "fillPx", "fillSz", "fee", "ordId", "execType")})

print("=== account bills (trade type) in night ===")
r = get(f"/api/v5/account/bills-archive?instType=SWAP&type=2&begin={B0}&end={B1}&limit=50")
d = r.get("data") or []
print(f"  code={r.get('code')} returned={len(d)} msg={r.get('msg','')[:60]}")
for o in d[:8]:
    print("    ", fmt(o.get("ts")), {k: o.get(k) for k in ("subType", "sz", "px", "pnl", "bal", "fee")})
