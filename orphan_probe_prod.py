"""Runs ON PROD via `ssh ... python3 - < this`. READ-ONLY: signed GETs to OKX
orders-pending + orders-algo-pending, plus tail of the bot's live grid trace.
Does NOT import OKXClient (whose __init__ cancels orders). Prints one JSON line.
"""
import json, time, hmac, base64, hashlib, datetime, configparser, urllib.request, os

cfg = configparser.ConfigParser()
creds = None
for p in (".live_pids/classic_BTC_1780733844.ini", "live_configs/secrets.ini", "live_configs/classic_BTC.ini"):
    if os.path.exists(p):
        c = configparser.ConfigParser(); c.read(p)
        if c.has_section("OKX") and c["OKX"].get("api_key", "fake-key") not in ("fake-key", "", None):
            creds = c["OKX"]; cfgpath = p; break
if creds is None:
    print(json.dumps({"err": "no real OKX creds found"})); raise SystemExit
KEY = creds["api_key"]; SEC = creds["api_secret"]; PAS = creds["passphrase"]
BASE = "https://www.okx.com"; INST = "BTC-USDT-SWAP"

def ts_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat("T", "milliseconds").split("+")[0] + "Z"

def sign(ts, method, path, body=""):
    msg = ts + method.upper() + path + body
    return base64.b64encode(hmac.new(SEC.encode(), msg.encode(), hashlib.sha256).digest()).decode()

def get(path):
    ts = ts_now(); sig = sign(ts, "GET", path)
    req = urllib.request.Request(BASE + path, headers={
        "OK-ACCESS-KEY": KEY, "OK-ACCESS-SIGN": sig, "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": PAS, "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except Exception as e:
        return {"code": "ERR", "msg": str(e), "data": []}

reg  = get(f"/api/v5/trade/orders-pending?instType=SWAP&instId={INST}")
trig = get(f"/api/v5/trade/orders-algo-pending?instType=SWAP&instId={INST}&ordType=trigger")
cond = get(f"/api/v5/trade/orders-algo-pending?instType=SWAP&instId={INST}&ordType=conditional")

def slim(d):
    out = []
    for o in (d.get("data") or []):
        out.append({k: o.get(k) for k in ("ordId", "clOrdId", "algoId", "algoClOrdId",
                    "side", "px", "sz", "triggerPx", "ordPx", "ordType", "state", "cTime")})
    return out

gt = {"err": "init"}
gp = "automation/pending_compliance/outputs/grid_trace_live.jsonl"
try:
    with open(gp, "rb") as f:
        f.seek(0, 2); end = f.tell(); pos = end; buf = b""
        while pos > 0 and buf.count(b"\n") < 2:
            rs = min(16384, pos); pos -= rs; f.seek(pos); buf = f.read(rs) + buf
        lines = [l for l in buf.splitlines() if l.strip()]
        gt = json.loads(lines[-1]) if lines else {"err": "empty"}
except Exception as e:
    gt = {"err": str(e)}

bot = {"err": gt["err"]} if "err" in gt else {
    "ts_ms": gt.get("ts_ms"), "trend_regime": gt.get("trend_regime"),
    "_trend_follow_active": gt.get("_trend_follow_active"),
    "last_executed_client_id": gt.get("last_executed_client_id"),
    "current_price": gt.get("current_price"), "position": gt.get("position"),
    "bids": gt.get("bids"), "asks": gt.get("asks")}

out = {"probe_ts": time.time(),
       "reg":  {"code": reg.get("code"),  "n": len(slim(reg)),  "orders": slim(reg)},
       "trig": {"code": trig.get("code"), "n": len(slim(trig)), "orders": slim(trig)},
       "cond": {"code": cond.get("code"), "n": len(slim(cond)), "orders": slim(cond)},
       "bot": bot}
print(json.dumps(out))
