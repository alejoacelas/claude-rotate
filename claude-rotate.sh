#!/bin/bash
# claude-rotate.sh [start|end]
#
# start (default): log session start, then maybe rotate accounts
# end:             log session end
#
# Alternates Claude accounts every other session, with two guards:
#   1. Won't switch TO an account above 80% (unless current is worse)
#   2. Won't switch AWAY from an account near its reset with room to spare
#
# Designed to run as an async Claude Code hook — non-blocking.

EVENT="${1:-start}"

TOGGLE_FILE="$HOME/.claude-rotate-toggle"
LOG_FILE="$HOME/.claude-rotate.log"
USAGE_LOG="$HOME/.claude-rotate-usage.tsv"
THRESHOLD=80              # usage % above which an account is "hot"
STICKY_5H_WINDOW=3600     # 1h before 5h reset → sticky
STICKY_7D_WINDOW=86400    # 1d before 7d reset → sticky
STICKY_THRESHOLD=50       # below this % → "has room", eligible for sticky

# Read hook JSON from stdin
HOOK_INPUT=$(cat)
SESSION_ID=$(echo "$HOOK_INPUT" | python3 -c "
import sys, json
try: print(json.loads(sys.stdin.read()).get('session_id', 'unknown'))
except: print('unknown')
" 2>/dev/null)

log() { echo "[$(date '+%H:%M:%S')] $*" >> "$LOG_FILE"; }

get_token() {
  security find-generic-password -s "Claude Code-credentials" -w 2>/dev/null \
    | python3 -c "import sys,json; print(json.loads(sys.stdin.read())['claudeAiOauth']['accessToken'])" 2>/dev/null
}

get_usage() {
  local token
  token=$(get_token) || return 1
  curl -sf "https://api.anthropic.com/api/oauth/usage" \
    -H "Authorization: Bearer $token" \
    -H "anthropic-beta: oauth-2025-04-20"
}

get_account() {
  cswap --status 2>/dev/null | python3 -c "
import sys, re
for line in sys.stdin:
    m = re.search(r'[\w.+-]+@[\w.-]+', line)
    if m: print(m.group()); break
else: print('unknown')
" 2>/dev/null || echo "unknown"
}

# Max of five_hour and seven_day utilization (plain %, 100 = 100%)
max_utilization() {
  echo "$1" | python3 -c "
import sys, json
d = json.loads(sys.stdin.read())
five = d.get('five_hour', {}).get('utilization', 0) or 0
seven = d.get('seven_day', {}).get('utilization', 0) or 0
print(max(five, seven))
"
}

# Check if account is near a reset window with room to spare
is_sticky() {
  echo "$1" | python3 -c "
import sys, json
from datetime import datetime, timezone
d = json.loads(sys.stdin.read())
now = datetime.now(timezone.utc)
for key, window in [('five_hour', $STICKY_5H_WINDOW), ('seven_day', $STICKY_7D_WINDOW)]:
    bucket = d.get(key) or {}
    util = bucket.get('utilization', 0) or 0
    reset = bucket.get('resets_at', '')
    if reset and util < $STICKY_THRESHOLD:
        secs = (datetime.fromisoformat(reset) - now).total_seconds()
        if 0 < secs < window:
            print('true'); exit()
print('false')
"
}

# TSV fields: 5h_util, 5h_reset_at, 7d_util, 7d_reset_at
usage_fields() {
  echo "$1" | python3 -c "
import sys, json
d = json.loads(sys.stdin.read())
five = d.get('five_hour') or {}
seven = d.get('seven_day') or {}
print(f\"{five.get('utilization', 0) or 0}\t{five.get('resets_at', '')}\t{seven.get('utilization', 0) or 0}\t{seven.get('resets_at', '')}\")
"
}

fmt_pct() { python3 -c "print(f'{float(\"$1\"):.0f}%')"; }
gt()  { python3 -c "exit(0 if float('$1') > float('$2') else 1)"; }
le()  { python3 -c "exit(0 if float('$1') <= float('$2') else 1)"; }
lt()  { python3 -c "exit(0 if float('$1') < float('$2') else 1)"; }

log_usage() {
  local event="$1" usage="$2" account="$3"
  if [ ! -f "$USAGE_LOG" ]; then
    printf 'session_id\taccount\tevent\ttimestamp\t5h_util\t5h_reset_at\t7d_util\t7d_reset_at\n' > "$USAGE_LOG"
  fi
  local fields
  fields=$(usage_fields "$usage")
  printf '%s\t%s\t%s\t%s\t%s\n' "$SESSION_ID" "$account" "$event" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$fields" >> "$USAGE_LOG"
}

# ======================== END EVENT ========================
if [ "$EVENT" = "end" ]; then
  USAGE=$(get_usage)
  ACCOUNT=$(get_account)
  if [ -n "$USAGE" ]; then
    log_usage "end" "$USAGE" "$ACCOUNT"
    log "Session end logged ($ACCOUNT)"
  else
    log "Session end: couldn't fetch usage"
  fi
  exit 0
fi

# ======================== START EVENT ========================
ACCOUNT=$(get_account)
USAGE=$(get_usage)

# Always log session start
if [ -n "$USAGE" ]; then
  log_usage "start" "$USAGE" "$ACCOUNT"
  log "Session start logged ($ACCOUNT)"
fi

# --- Toggle: only rotate every other session ---
if [ -f "$TOGGLE_FILE" ]; then
  rm -f "$TOGGLE_FILE"
  log "Skip session (toggle off)"
  exit 0
else
  touch "$TOGGLE_FILE"
  log "Switch session (toggle on)"
fi

# --- Guard: sticky near reset? ---
if [ -n "$USAGE" ]; then
  STICKY=$(is_sticky "$USAGE")
  if [ "$STICKY" = "true" ]; then
    log "Near reset with room to spare — staying on $ACCOUNT"
    exit 0
  fi
fi

# --- Get current utilization ---
if [ -z "$USAGE" ]; then
  log "ERROR: couldn't fetch current usage, aborting"
  exit 0
fi
CURRENT_UTIL=$(max_utilization "$USAGE")
log "Current account usage: $(fmt_pct "$CURRENT_UTIL")"

# --- Switch to next account ---
if ! cswap --switch >> "$LOG_FILE" 2>&1; then
  log "ERROR: cswap --switch failed, aborting"
  exit 0
fi
sleep 1

# --- Check new account ---
NEW_USAGE=$(get_usage)
if [ -z "$NEW_USAGE" ]; then
  log "ERROR: couldn't fetch new account usage, keeping switch"
  exit 0
fi
NEW_UTIL=$(max_utilization "$NEW_USAGE")
log "New account usage: $(fmt_pct "$NEW_UTIL")"

# --- Decision: undo switch? ---
if gt "$NEW_UTIL" "$THRESHOLD"; then
  if le "$CURRENT_UTIL" "$THRESHOLD"; then
    log "New over 80% ($(fmt_pct "$NEW_UTIL")), old is fine ($(fmt_pct "$CURRENT_UTIL")) — reverting"
    cswap --switch >> "$LOG_FILE" 2>&1
  elif lt "$CURRENT_UTIL" "$NEW_UTIL"; then
    log "Both over 80%, old has more headroom ($(fmt_pct "$CURRENT_UTIL") vs $(fmt_pct "$NEW_UTIL")) — reverting"
    cswap --switch >> "$LOG_FILE" 2>&1
  else
    log "Both over 80%, keeping new ($(fmt_pct "$NEW_UTIL") vs old $(fmt_pct "$CURRENT_UTIL"))"
  fi
else
  log "Switched OK — new account at $(fmt_pct "$NEW_UTIL")"
fi
