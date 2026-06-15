#!/bin/bash
# Consolidate on a new champion: sanity-gate the winner, build its archive,
# reseed the two laggards from it (at their boundaries), update champion file.
# Usage: fx2_consolidate_champion.sh <winner:a|b|c> <T_END "YYYY-MM-DD HH:MM:SS">
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
W="$1"; TEND="$2"
PY=./venv/bin/python
PERSIST=historical_1m/2y_binance_compute.csv

read CFG LOG SCORE TRADES DD <<EOF
$($PY - "$W" <<'PY'
import json,sys
X=sys.argv[1]; s=json.load(open(f"tuning_state_fx2_refine_{X}/state.json"))
b=s["best"]; bi=b["iter_id"]
he=[h for h in s["history"] if h.get("iter_id")==bi]
log=he[0].get("log_path") if he else ""
m=b.get("metrics") or {}
print(b.get("config_path",""), log, b.get("score"), m.get("total_trades") or 0, m.get("max_drawdown_pct") or 0)
PY
)
EOF

# sanity gate: real trading, real drawdown (not a balance artifact)
ok=$($PY -c "print(1 if (float('$TRADES')>50000 and float('$DD')>0) else 0)" 2>/dev/null)
if [ "$ok" != "1" ]; then
  $PY fx2_tg.py "CHAMPION REJECTED: track=$W score=$SCORE failed sanity (trades=$TRADES dd=$DD). Not consolidating." >/dev/null 2>&1
  echo "REJECTED $W"; exit 1
fi

A=champ_archive_$W
rm -rf "$A"; mkdir -p "$A"
cp tuning_state_fx2_refine_$W/best_config.ini "$A/champion_config.ini"
sed -i '' "s#^COMPUTE_CANDLES = .*#COMPUTE_CANDLES = $PERSIST#" "$A/champion_config.ini"
$PY - "$A" "$LOG" <<'PY'
import json,sys
A,LOG=sys.argv[1],sys.argv[2]
st={"version":1,"template_path":f"{A}/champion_config.ini","phase":"done","best":{"iter_id":2},
"history":[{"iter_id":2,"phase":"seed","param":"CHAMPION","status":"done","log_path":LOG,"config_path":f"{A}/champion_config.ini"}]}
open(f"{A}/state.json","w").write(json.dumps(st,indent=2))
PY

echo "$SCORE" > .fx2_health/champion.txt
$PY fx2_tg.py "NEW CHAMPION: track=$W Calmar=$SCORE (trades=$TRADES, maxDD=$DD%). Reseeding the 2 laggards from it at their boundaries." >/dev/null 2>&1

for L in a b c; do
  [ "$L" = "$W" ] && continue
  nohup ./fx2_reseed.sh "$L" "$A" "$A/champion_config.ini" "$TEND" > /tmp/fx2_reseed_$L.out 2>&1 &
done
echo "CONSOLIDATED winner=$W score=$SCORE"
