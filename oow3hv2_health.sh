#!/bin/bash
# oow3hv2 health monitor — every 15 min. Per track: tuner alive, sim progress
# growing, best score, errors. Data files present. Swap pressure. TG heartbeat
# hourly or on anomaly. NEVER stops a tuner (alert only — run full 23h budget).
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
PY="/opt/homebrew/bin/timeout 120 ./venv/bin/python"
TUNER=.claude/skills/auto-tune-config/scripts/tuner.py
CACHE=pred_cache_BTC_1-15-60-240_2y_binance.db
SEC=historical_1s/1s_BTC_2y_binance.csv
S=.oow3hv2_health; mkdir -p "$S"
[ -f "$S/last_hb.txt" ] || echo 0 > "$S/last_hb.txt"
tg(){ /opt/homebrew/bin/timeout 30 ./venv/bin/python fx2_tg.py "$1" >/dev/null 2>&1; }

while true; do
  NOW=$(date +%s); NOWH=$(date '+%m-%d %H:%M'); alerts=""; line=""
  for f in "$CACHE" "$SEC"; do [ -e "$f" ] || alerts+="MISSING $f"$'\n'; done
  swfree=$(sysctl -n vm.swapusage 2>/dev/null | grep -oE "free = [0-9.]+M" | grep -oE "[0-9.]+" | head -1)
  if [ -n "${swfree:-}" ]; then
    low=$(./venv/bin/python -c "print(1 if float('$swfree')<350 else 0)" 2>/dev/null || echo 0)
    [ "$low" = "1" ] && alerts+="SWAP CRITICAL ${swfree}M free"$'\n'
  fi
  for X in a c; do   # b intentionally replaced by the combo sim (tracked below)
    ST=$($PY $TUNER --session oow3hv2_refine_$X status 2>/dev/null)
    ph=$(echo "$ST"|grep -E "phase:"|head -1|awk '{print $2}')
    bs=$(echo "$ST"|grep -iE "best score|best:"|head -1|grep -oE "[0-9.]+"|head -1)
    if pgrep -f "session oow3hv2_refine_$X run" >/dev/null 2>&1; then tu=ok; else tu=DEAD; alerts+="[$X] tuner DEAD"$'\n'; fi
    SL=$(cat .sim_state_oow3hv2_refine_$X/log_path 2>/dev/null || true)
    prog=""; errs=0; bal=""
    if [ -n "$SL" ] && [ -f "$SL" ]; then
      prog=$(grep -E "Progress:" "$SL" 2>/dev/null | tail -1 | grep -oE "[0-9.]+" | head -1)
      # exclude benign local-creds WARNs (no real OKX key in backtests)
      errs=$(grep -iE "Traceback|Error:" "$SL" 2>/dev/null | grep -ivE "OK-ACCESS-KEY|update_fee_rates|get_http_position" | grep -c . | tr -dc '0-9'); errs=${errs:-0}
      bal=$(grep -E "Bal [0-9]" "$SL" 2>/dev/null | tail -1 | grep -oE "Bal [0-9.]+" | grep -oE "[0-9.]+")
    fi
    [ "${errs:-0}" -gt 0 ] 2>/dev/null && alerts+="[$X] $errs errors in trial log"$'\n'
    line+="[$X]${tu} ph=${ph:-?} best=${bs:-?} prog=${prog:-?}% bal=${bal:-?} "
  done
  # combo sim (replaces b): plain eval sim, not a tuner session
  if pgrep -f "trade_simulator.py cfg_oow3hv2_combo" >/dev/null 2>&1; then
    cprog=$(grep -E "Progress:" /tmp/sim_oow3hv2_combo.log 2>/dev/null | tail -1 | grep -oE "[0-9.]+" | head -1)
    cbal=$(grep -E "Bal [0-9]" /tmp/sim_oow3hv2_combo.log 2>/dev/null | tail -1 | grep -oE "Bal [0-9.]+" | grep -oE "[0-9.]+")
    line+="[combo]ok prog=${cprog:-?}% bal=${cbal:-?} "
  elif grep -q "ENHANCED MARKET MAKING SIMULATION RESULTS" /tmp/sim_oow3hv2_combo.log 2>/dev/null; then
    line+="[combo]DONE "
  else
    line+="[combo]DEAD "; alerts+="[combo] sim not running"$'\n'
  fi
  last_hb=$(cat "$S/last_hb.txt"); due=$(( NOW - last_hb > 3600 ? 1 : 0 ))
  if [ -n "$alerts" ]; then
    tg "oow3hv2 HEALTH ${NOWH}: ALERTS"$'\n'"$alerts"$'\n'"$line"; echo "$NOW" > "$S/last_hb.txt"
  elif [ "$due" = "1" ]; then
    tg "oow3hv2 ${NOWH} ok: $line"; echo "$NOW" > "$S/last_hb.txt"
  fi
  echo "$NOWH $line${alerts:+ ALERTS:$alerts}" > "$S/last_snapshot.txt"
  sleep 900
done
