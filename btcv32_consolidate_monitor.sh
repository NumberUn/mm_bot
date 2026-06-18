#!/bin/bash
# btcv32 auto-consolidation. Polls the 3 tracks every 10 min. When any track's
# best Calmar beats the current champion (baseline 232.001), snapshot that track
# as the champion archive+config and RESEED the other two tracks around it
# (btcv32_reseed.sh, which serializes parses via .btcv32/reparse.lock).
# The winning track keeps running on its own lineage. NEVER touches a track that
# is already the champion.
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
S=.btcv32; mkdir -p "$S"
PY=./venv/bin/python
[ -f "$S/champion.txt" ] || echo "232.001" > "$S/champion.txt"
[ -f "$S/champion_config.ini" ] || cp seed_btcv32/cfg_btcv32_seed.ini "$S/champion_config.ini"

bestscore(){ $PY -c "import json
try: print(round((json.load(open('tuning_state_btcv32_$1/state.json')).get('best') or {}).get('score') or -999,4))
except Exception: print('')" 2>/dev/null; }

# EPS = minimum Calmar gain over champion to count as a NEW_BEST worth reseeding
# on. Set above noise so marginal +0.05 wins don't trigger 5h reseeds.
EPS=${BTCV32_RESEED_EPS:-0.3}
echo "consolidate: started; champion=$(cat $S/champion.txt) EPS=$EPS"
while true; do
  champ=$(cat "$S/champion.txt" 2>/dev/null || echo 232.001)
  best_x=""; best_s="$champ"
  for X in a b c; do
    bs=$(bestscore "$X"); [ -z "$bs" ] && continue
    beat=$($PY -c "print(1 if float('$bs')>float('$best_s')+$EPS else 0)" 2>/dev/null || echo 0)
    [ "$beat" = "1" ] && { best_x="$X"; best_s="$bs"; }
  done
  if [ -n "$best_x" ]; then
    W="$best_x"
    echo "$(date -u +%FT%TZ) NEW_BEST [btcv32_$W] Calmar=$best_s > champ=$champ (EPS=$EPS) — consolidate"
    rm -rf "$S/champ_archive"; cp -R "tuning_state_btcv32_$W" "$S/champ_archive"
    cp "tuning_state_btcv32_$W/best_config.ini" "$S/champion_config.ini" 2>/dev/null
    echo "$best_s" > "$S/champion.txt"
    for L in a b c; do
      [ "$L" = "$W" ] && continue
      # anti-stack: never launch a 2nd reseed for a track already reseeding
      if pgrep -f "btcv32_reseed.sh $L " >/dev/null 2>&1; then
        echo "$(date -u +%FT%TZ)   skip $L: reseed already in progress"; continue; fi
      # skip losers already within EPS of the champion (nothing to gain)
      lbs=$(bestscore "$L")
      near=$($PY -c "print(1 if '$lbs' and float('$lbs')>=float('$best_s')-$EPS else 0)" 2>/dev/null || echo 0)
      [ "$near" = "1" ] && { echo "$(date -u +%FT%TZ)   skip $L: already at champion ($lbs)"; continue; }
      echo "$(date -u +%FT%TZ)   -> reseed loser $L from champion $W ($best_s)"
      bash btcv32_reseed.sh "$L" "$S/champ_archive" "$S/champion_config.ini" >> "logs/reseed_btcv32_$L.log" 2>&1 &
    done
  fi
  sleep 600
done
