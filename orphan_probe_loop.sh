#!/bin/bash
KEY=/Users/botnet/Documents/HFTLab/amakeys/my_key_hongkong.pem
HOST=ubuntu@95.40.15.149
SCRIPT=/Users/botnet/Documents/HFTLab/code/mm_position_bot/orphan_probe_prod.py
RD="$1"; OUT="$RD/snaps.jsonl"
N=260; INT=42
for i in $(seq 1 $N); do
  line=$(ssh -i "$KEY" -o ConnectTimeout=20 -o BatchMode=yes "$HOST" 'cd /home/ubuntu/mm_position_bot && python3 -' < "$SCRIPT" 2>/dev/null)
  rt=$(date +%s)
  if [ -n "$line" ]; then printf '{"recv_ts":%s,"iter":%s,"payload":%s}\n' "$rt" "$i" "$line" >> "$OUT"; else printf '{"recv_ts":%s,"iter":%s,"err":"ssh_fail"}\n' "$rt" "$i" >> "$OUT"; fi
  sleep $INT
done
echo "ORPHAN_LOOP_DONE $(date +%s)" >> "$OUT"
