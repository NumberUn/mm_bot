#!/bin/bash
# fx2 health monitor — every 15 min. Checks (a) tuner+sim alive & Progress growing,
# (b) consecutive-fail rate, (c) errors in fresh logs, (d) data files present,
# (e) new champion -> alert + consolidation. TG alerts to Reports.
# Heartbeat: on status-change/anomaly each 15min; else hourly.
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
# timeout-wrap every python call so a swap-stuck invocation can't hang the loop
PY="/opt/homebrew/bin/timeout 120 ./venv/bin/python"
TUNER=.claude/skills/auto-tune-config/scripts/tuner.py
PERSIST=historical_1m/2y_binance_compute.csv
SEC=historical_1s/1s_BTC_2y_binance.csv
CACHE=pred_cache_BTC_1-15-60-240_2y_binance.db
TEND="2027-01-01 00:00:00"
S=.fx2_health
mkdir -p "$S"
[ -f "$S/champion.txt" ] || echo "225.253" > "$S/champion.txt"
[ -f "$S/last_hb.txt" ]   || echo 0 > "$S/last_hb.txt"
[ -f "$S/done_seen.txt" ] || echo "" > "$S/done_seen.txt"
tg(){ $PY fx2_tg.py "$1" >/dev/null 2>&1; }

while true; do
  NOW=$(date +%s); NOWH=$(date '+%m-%d %H:%M')
  CHAMP=$(cat "$S/champion.txt")
  alerts=""; status=""; sig=""

  # (d) data files
  for f in "$PERSIST" "$SEC" "$CACHE"; do
    [ -e "$f" ] || alerts+="MISSING $f"$'\n'
  done

  # (f) swap pressure (8GB box; near-full swap = OOM/crash risk)
  swfree=$(sysctl -n vm.swapusage 2>/dev/null | grep -oE "free = [0-9.]+M" | grep -oE "[0-9.]+" | head -1)
  if [ -n "${swfree:-}" ]; then
    low=$($PY -c "print(1 if float('$swfree')<350 else 0)" 2>/dev/null || echo 0)
    [ "$low" = "1" ] && alerts+="SWAP CRITICAL: only ${swfree}M free swap (OOM risk)"$'\n'
  fi

  for X in a b c; do
    ST=$($PY $TUNER --session fx2_refine_$X status 2>/dev/null)
    ph=$(echo "$ST"|grep -E "phase:"|head -1|awk '{print $2}')
    bs=$(echo "$ST"|grep -E "best score:"|head -1|grep -oE "[0-9.]+"|head -1)
    if pgrep -f "session fx2_refine_$X run" >/dev/null 2>&1; then tu=ok; else tu=DEAD; alerts+="[$X] tuner DEAD"$'\n'; fi
    SL=$(cat .sim_state_fx2_refine_$X/log_path 2>/dev/null || true)
    prog=$(grep -E "Progress:" "$SL" 2>/dev/null | tail -1 | grep -oE "[0-9.]+" | head -1)
    # stuck detection (same % > 20 min)
    pf="$S/prog_$X.txt"
    if [ -f "$pf" ]; then read oldp oldt < "$pf" 2>/dev/null || { oldp=""; oldt=$NOW; }; else oldp=""; oldt=$NOW; fi
    if [ "${prog:-x}" = "${oldp:-y}" ]; then
      [ $((NOW-oldt)) -gt 1200 ] && alerts+="[$X] Progress STUCK ${prog}% >20m"$'\n'
    else
      echo "${prog:-} $NOW" > "$pf"
    fi
    # (c) fresh errors
    if [ -n "${SL:-}" ] && [ -f "$SL" ]; then
      e=$(grep -hE "FileNotFoundError|Traceback|[A-Za-z]+Error:" "$SL" 2>/dev/null | head -1)
      [ -n "$e" ] && alerts+="[$X] err $(basename "$SL"): ${e:0:110}"$'\n'
    fi
    # (b) last 3 non-seed trials all failed/aborted, no done
    fr=$($PY - "$X" 2>/dev/null <<'PY'
import json,sys
X=sys.argv[1]
try:
    s=json.load(open(f"tuning_state_fx2_refine_{X}/state.json"))
    h=[t for t in s.get("history",[]) if t.get("phase")!="seed"]
    l=h[-3:]
    # CRITICAL only on consecutive crashes (failed=traceback). Consecutive
    # 'aborted' is normal: mutations that don't beat a strong champion get
    # early-killed by the checkpoint rule -> not an anomaly.
    print("BAD" if len(l)>=3 and all(t.get("status")=="failed" for t in l) else "OK")
except Exception:
    print("OK")
PY
)
    [ "$fr" = "BAD" ] && alerts+="[$X] CRITICAL: last 3 trials failed/aborted, no done"$'\n'
    status+="$X(ph=$ph,best=${bs:-?},prog=${prog:-?}%,$tu) "
    sig+="$X:$ph:${bs:-?}:$tu "

    # (e) champion
    if [ -n "${bs:-}" ]; then
      better=$($PY -c "print(1 if float('$bs')>float('$CHAMP') else 0)" 2>/dev/null || echo 0)
      if [ "$better" = "1" ]; then
        # throttle: one consolidation per champion level
        if [ "$(cat "$S/consolidating.txt" 2>/dev/null || echo)" != "$bs" ]; then
          echo "$bs" > "$S/consolidating.txt"
          nohup ./fx2_consolidate_champion.sh "$X" "$TEND" > /tmp/fx2_consolidate_$X.out 2>&1 &
          alerts+="[$X] NEW CHAMPION best=$bs > champ=$CHAMP -> consolidating"$'\n'
        fi
      fi
    fi
  done

  # recovery confirmation: once each track has >=1 done
  if [ "$(cat "$S/recovery_confirmed.txt" 2>/dev/null || echo)" != "yes" ]; then
    allshown=$($PY - <<'PY'
import json
ok=True; out=[]
for X in "abc":
    try:
        s=json.load(open(f"tuning_state_fx2_refine_{X}/state.json"))
        d=[t for t in s.get("history",[]) if t.get("phase")!="seed" and t.get("status")=="done"]
        if d: out.append(f"{X}:done score={round(d[-1].get('score') or 0,2)}")
        else: ok=False
    except Exception: ok=False
print(("YES|"+", ".join(out)) if ok else "NO")
PY
)
    if [[ "$allshown" == YES* ]]; then
      tg "RECOVERY CONFIRMED — all 3 tracks completing trials again. ${allshown#YES|}. champion=$CHAMP. /tmp migrated to persistent compute path; 15-min health monitor active; wall-clock 24h (ends ~$TEND)."
      echo "yes" > "$S/recovery_confirmed.txt"
    fi
  fi

  # alerts / heartbeat (sig excludes volatile progress% to avoid 15-min spam)
  sig+="champ=$CHAMP"
  lastsig=$(cat "$S/last_sig.txt" 2>/dev/null || echo)
  lasthb=$(cat "$S/last_hb.txt" 2>/dev/null || echo 0)
  if [ -n "$alerts" ]; then
    tg "ANOMALY @ $NOWH"$'\n'"$alerts"$'\n'"status: $status"
    echo "$NOW" > "$S/last_hb.txt"
  elif [ "$sig" != "$lastsig" ]; then
    tg "hb @ $NOWH (status change): $status champ=$CHAMP"
    echo "$NOW" > "$S/last_hb.txt"
  elif [ $((NOW-lasthb)) -ge 3600 ]; then
    tg "hb @ $NOWH (hourly, all normal): $status champ=$CHAMP"
    echo "$NOW" > "$S/last_hb.txt"
  fi
  echo "$sig" > "$S/last_sig.txt"
  echo "$NOWH | champ=$CHAMP | $status | alerts=${alerts:-none}" > "$S/last_snapshot.txt"

  sleep 900
done
