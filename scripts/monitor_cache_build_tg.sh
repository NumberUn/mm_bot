#!/bin/bash
# Posts cache-rebuild progress + final report to Telegram every $INTERVAL.
# Detects log via glob pattern, parses trade_simulator.py progress prints,
# self-terminates when sim is no longer running.
#
# Usage:
#   nohup bash scripts/monitor_cache_build_tg.sh \
#     "logs/sim_config_btc_classic_1s_oneshot_validate_bnc2y_*.log" \
#     > logs/monitor_tg.log 2>&1 &
#
# Env overrides:
#   INTERVAL    poll/post interval in seconds (default 1800 = 30min)
#   TAG         label prepended to each message
#   SECRETS     ini file with [TELEGRAM] section (default config_eth.ini)
#   CHAT_FIELD  which chat_id field in [TELEGRAM] (default alert_chat_id)
#   PID_FILE    path to file containing sim pid (default .sim_state/sim_pid)

set -uo pipefail

LOG_GLOB="${1:-logs/sim_*.log}"
INTERVAL="${INTERVAL:-1800}"
TAG="${TAG:-[oneshot bnc2y]}"
SECRETS="${SECRETS:-config_eth.ini}"
CHAT_FIELD="${CHAT_FIELD:-alert_chat_id}"
PID_FILE="${PID_FILE:-.sim_state/sim_pid}"

TOKEN=$(awk -F '=' -v field="token" '
    /^\[/ { in_tg = ($0 ~ /\[TELEGRAM\]/); next }
    in_tg && $1 ~ "^[[:space:]]*"field"[[:space:]]*$" {
        sub(/^[ \t]+/,"",$2); sub(/[ \t"]*$/,"",$2); print $2; exit
    }' "$SECRETS")

CHAT=$(awk -F '=' -v field="$CHAT_FIELD" '
    /^\[/ { in_tg = ($0 ~ /\[TELEGRAM\]/); next }
    in_tg && $1 ~ "^[[:space:]]*"field"[[:space:]]*$" {
        sub(/^[ \t]+/,"",$2); sub(/[ \t"]*$/,"",$2); print $2; exit
    }' "$SECRETS")

if [ -z "$TOKEN" ] || [ -z "$CHAT" ]; then
    echo "ABORT: could not parse token / $CHAT_FIELD from $SECRETS" >&2
    exit 1
fi

send_tg() {
    local text="$1"
    curl -sS -X POST "https://api.telegram.org/bot$TOKEN/sendMessage" \
        --data-urlencode "chat_id=$CHAT" \
        --data-urlencode "text=$text" \
        > /dev/null 2>&1
}

sim_alive() {
    [ -f "$PID_FILE" ] || return 1
    local pid
    pid=$(cat "$PID_FILE" 2>/dev/null)
    [ -n "$pid" ] || return 1
    kill -0 "$pid" 2>/dev/null
}

parse_log() {
    local log="$1"
    local total_days total_preds
    total_days=$(grep -oE 'Processing [0-9]+ days with [0-9]+ total predictions' "$log" 2>/dev/null | tail -1 | grep -oE '[0-9]+' | sed -n '1p')
    total_preds=$(grep -oE 'Processing [0-9]+ days with [0-9]+ total predictions' "$log" 2>/dev/null | tail -1 | grep -oE '[0-9]+' | sed -n '2p')

    local last_day_line cur_day cur_total cur_date
    last_day_line=$(grep -E 'Day [0-9]+/[0-9]+ \(' "$log" 2>/dev/null | tail -1)
    if [ -n "$last_day_line" ]; then
        cur_day=$(echo "$last_day_line" | grep -oE 'Day [0-9]+/' | grep -oE '[0-9]+')
        cur_total=$(echo "$last_day_line" | grep -oE '/[0-9]+ \(' | grep -oE '[0-9]+')
        cur_date=$(echo "$last_day_line" | grep -oE '\([0-9]{4}-[0-9]{2}-[0-9]{2}\)' | tr -d '()')
    fi

    local skipped_msg
    skipped_msg=$(grep -E 'All [0-9]+ predictions already cached' "$log" 2>/dev/null | tail -1)

    local final_balance pnl trades winrate dd
    final_balance=$(grep -oE 'Final Balance:[[:space:]]*\$[0-9.,]+' "$log" 2>/dev/null | tail -1 | sed 's/Final Balance:[[:space:]]*//')
    pnl=$(grep -oE 'Total P&L:[[:space:]]*\$-?[0-9.,]+' "$log" 2>/dev/null | tail -1 | sed 's/Total P&L:[[:space:]]*//')
    trades=$(grep -oE 'Total Trades:[[:space:]]*[0-9]+' "$log" 2>/dev/null | tail -1 | sed 's/Total Trades:[[:space:]]*//')
    winrate=$(grep -oE 'Win Rate:[[:space:]]*[0-9.]+%' "$log" 2>/dev/null | tail -1 | sed 's/Win Rate:[[:space:]]*//')
    dd=$(grep -oE 'Max Drawdown:[[:space:]]*[0-9.]+%' "$log" 2>/dev/null | tail -1 | sed 's/Max Drawdown:[[:space:]]*//')

    local size_mb age sim_progress sim_bal sim_dt
    size_mb=$(du -sh "$log" 2>/dev/null | awk '{print $1}')
    age=$(stat -f '%Sm' -t '%H:%M:%S' "$log" 2>/dev/null)
    sim_progress=$(grep -E '^Progress: [0-9]+%' "$log" 2>/dev/null | tail -1)
    sim_bal=$(grep -E 'bal=\$' "$log" 2>/dev/null | tail -1 | head -c 120)
    sim_dt=$(grep -E '^Dt [0-9]{4}-' "$log" 2>/dev/null | tail -1 | head -c 80)

    {
        printf '%s status\n' "$TAG"
        printf '\n'
        if [ -n "${cur_day:-}" ]; then
            local pct
            pct=$(python3 -c "print(f'{${cur_day}/${cur_total}*100:.1f}')" 2>/dev/null || echo "?")
            printf 'cache build: day %s/%s (%s%%)\n' "$cur_day" "$cur_total" "$pct"
            printf 'current date: %s\n' "${cur_date:-?}"
            printf 'total predictions: %s\n' "${total_preds:-?}"
        elif [ -n "$skipped_msg" ]; then
            printf 'cache: served from disk\n%s\n' "$skipped_msg"
        else
            printf 'cache build: not yet started (pre-init / data load)\n'
        fi
        if [ -n "$sim_progress" ]; then
            printf '\nsim loop: %s\n' "$sim_progress"
            [ -n "$sim_dt" ]  && printf '         %s\n' "$sim_dt"
            [ -n "$sim_bal" ] && printf '         %s\n' "$sim_bal"
        fi
        printf '\nlog: %s\n' "$(basename "$log")"
        printf 'size: %s  last write: %s\n' "${size_mb:-?}" "${age:-?}"
        if sim_alive; then
            printf 'pid alive: yes\n'
        else
            printf 'pid alive: NO (sim exited)\n'
        fi
        if [ -n "$final_balance" ]; then
            printf '\nFINAL RESULTS:\n'
            [ -n "$final_balance" ] && printf '  Final Balance: %s\n' "$final_balance"
            [ -n "$pnl" ]           && printf '  Total P&L:     %s\n' "$pnl"
            [ -n "$trades" ]        && printf '  Total Trades:  %s\n' "$trades"
            [ -n "$winrate" ]       && printf '  Win Rate:      %s\n' "$winrate"
            [ -n "$dd" ]            && printf '  Max Drawdown:  %s\n' "$dd"
        fi
    }
}

echo "$(date -u +'%FT%TZ') monitor started; log glob: $LOG_GLOB; interval: ${INTERVAL}s; secrets: $SECRETS; chat: $CHAT_FIELD"
send_tg "$TAG monitor started ($(date -u +'%FT%TZ')). Posting every ${INTERVAL}s. pid_file=$PID_FILE"

while true; do
    LOG=$(ls -t $LOG_GLOB 2>/dev/null | head -1)
    if [ -z "$LOG" ] || [ ! -f "$LOG" ]; then
        send_tg "$TAG no matching log yet ($(date -u +'%H:%M:%SZ'))"
    else
        MSG=$(parse_log "$LOG")
        send_tg "$MSG"
        if ! sim_alive; then
            send_tg "$TAG monitor stopping (sim no longer alive)"
            exit 0
        fi
    fi
    sleep "$INTERVAL"
done
