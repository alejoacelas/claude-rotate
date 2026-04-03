#!/bin/bash
# claude-rotate.sh — Alternates Claude accounts every other session.
# Skips switching TO an account whose usage is above THRESHOLD,
# unless the current account is also above it (picks the one with more headroom).
#
# Designed to run as an async SessionStart hook — non-blocking.

TOGGLE_FILE="$HOME/.claude-rotate-toggle"
LOG_FILE="$HOME/.claude-rotate.log"
THRESHOLD=80  # percent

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

# Returns the max of five_hour and seven_day utilization as an integer percent
max_utilization() {
  echo "$1" | python3 -c "
import sys, json
d = json.loads(sys.stdin.read())
five = d.get('five_hour', {}).get('utilization', 0) or 0
seven = d.get('seven_day', {}).get('utilization', 0) or 0
print(int(max(five, seven) * 100))
"
}

# --- Toggle: only act every other session ---
if [ -f "$TOGGLE_FILE" ]; then
  rm -f "$TOGGLE_FILE"
  log "Skip session (toggle off)"
  exit 0
else
  touch "$TOGGLE_FILE"
  log "Switch session (toggle on)"
fi

# --- Get current account's usage ---
CURRENT_USAGE=$(get_usage)
if [ -z "$CURRENT_USAGE" ]; then
  log "ERROR: couldn't fetch current usage, aborting"
  exit 0
fi
CURRENT_PCT=$(max_utilization "$CURRENT_USAGE")
log "Current account usage: ${CURRENT_PCT}%"

# --- Switch to next account ---
if ! cswap --switch >> "$LOG_FILE" 2>&1; then
  log "ERROR: cswap --switch failed, aborting"
  exit 0
fi

# Brief pause for credentials to update in keychain
sleep 1

# --- Get new account's usage ---
NEW_USAGE=$(get_usage)
if [ -z "$NEW_USAGE" ]; then
  log "ERROR: couldn't fetch new account usage, keeping switch"
  exit 0
fi
NEW_PCT=$(max_utilization "$NEW_USAGE")
log "New account usage: ${NEW_PCT}%"

# --- Decision: should we undo the switch? ---
if [ "$NEW_PCT" -gt "$THRESHOLD" ]; then
  if [ "$CURRENT_PCT" -le "$THRESHOLD" ]; then
    # New account is hot, old one is fine — switch back
    log "New account over ${THRESHOLD}% (${NEW_PCT}%), old is fine (${CURRENT_PCT}%) — reverting"
    cswap --switch >> "$LOG_FILE" 2>&1
  elif [ "$CURRENT_PCT" -lt "$NEW_PCT" ]; then
    # Both over threshold, but old had more headroom — switch back
    log "Both over ${THRESHOLD}%, old has more headroom (${CURRENT_PCT}% vs ${NEW_PCT}%) — reverting"
    cswap --switch >> "$LOG_FILE" 2>&1
  else
    # Both over threshold, new has more (or equal) headroom — keep it
    log "Both over ${THRESHOLD}%, keeping new (${NEW_PCT}% vs old ${CURRENT_PCT}%)"
  fi
else
  log "Switched OK — new account at ${NEW_PCT}%"
fi
