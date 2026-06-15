#!/usr/bin/env python3
"""Send a message to TG_Groups.Reports (daily_report group) using real creds
from config_btc.ini. Usage: fx2_tg.py "message text" """
import sys, configparser, requests

cfg = configparser.ConfigParser()
cfg.read("config_btc.ini", "utf-8")
tg = cfg["TELEGRAM"]
token = tg["token"]
chat = int(tg["daily_report_chat_id"])
msg = sys.argv[1] if len(sys.argv) > 1 else "(empty)"
text = f"[fx2-tuning]\n{msg}"
try:
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": text}, timeout=25)
    ok = r.json().get("ok")
    print("TG", r.status_code, "ok=", ok)
    sys.exit(0 if ok else 1)
except Exception as e:
    print("TG FAIL", e)
    sys.exit(1)
