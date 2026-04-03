# claude-rotate

Automatically alternate between multiple Claude Max accounts across Claude Code sessions to spread usage evenly.

Uses [claude-swap](https://github.com/realiti4/claude-swap) for credential management and Claude Code's async hooks to trigger — zero latency on session launch.

## How it works

A single bash script runs in the background on every session start and end:

**Rotation (every other session start):**

1. A toggle file flips on/off, so rotation only happens every other session
2. Queries the `/api/oauth/usage` endpoint to get 5-hour and 7-day utilization
3. Won't switch TO an account above 80% usage unless the current one is worse
4. Won't switch AWAY from an account that's near its reset window with room to spare (< 50% usage within 1h of 5h reset or 1d of 7d reset)

The switch takes effect on the *next* session (credentials swap on disk, but the running session keeps its original auth).

```
Session 1 (account A) → hook switches to B for next time
Session 2 (account B) → hook skips (toggle off)
Session 3 (account B) → hook switches to A for next time
Session 4 (account A) → hook skips (toggle off)
...
```

**Usage logging (every session start + end):**

Every session records a TSV row in `~/.claude-rotate-usage.tsv`:

```
session_id	account	event	timestamp	5h_util	5h_reset_at	7d_util	7d_reset_at
```

Pairing start/end rows by `session_id` gives you per-session consumption deltas per account. If a session end is missed (e.g., `kill -9`), the next session start serves as a fallback close-out.

## Requirements

- macOS (uses Keychain for credential storage)
- [claude-swap](https://github.com/realiti4/claude-swap) (`cswap` CLI)
- `curl`, `python3` (no `jq` needed)
- Two or more Claude accounts with Max plans

## Setup

### 1. Install claude-swap

```bash
# with uv (recommended)
uv tool install claude-swap

# or with pipx
pipx install claude-swap
```

### 2. Register your accounts

```bash
# Add whichever account is currently logged in
cswap --add-account

# Log into your other account, then add it too
claude login
cswap --add-account

# Verify both are registered
cswap --list
```

### 3. Install the script

```bash
mkdir -p ~/.claude/scripts
cp claude-rotate.sh ~/.claude/scripts/claude-rotate.sh
chmod +x ~/.claude/scripts/claude-rotate.sh
```

### 4. Add the Claude Code hooks

Add this to your `~/.claude/settings.json` under `"hooks"`:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "bash ~/.claude/scripts/claude-rotate.sh start",
            "async": true
          }
        ]
      }
    ],
    "SessionEnd": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "bash ~/.claude/scripts/claude-rotate.sh end",
            "async": true
          }
        ]
      }
    ]
  }
}
```

### 5. Verify

Start a couple of Claude Code sessions and check the logs:

```bash
# Rotation decisions
tail -f ~/.claude-rotate.log

# Per-session usage data
column -t -s $'\t' ~/.claude-rotate-usage.tsv
```

## Configuration

Edit the top of `claude-rotate.sh`:

| Variable | Default | Description |
|---|---|---|
| `THRESHOLD` | `80` | Usage % above which an account is considered "hot" |
| `STICKY_5H_WINDOW` | `3600` | Seconds before 5h reset to become sticky (1h) |
| `STICKY_7D_WINDOW` | `86400` | Seconds before 7d reset to become sticky (1d) |
| `STICKY_THRESHOLD` | `50` | Below this %, account "has room" and can be sticky |
| `TOGGLE_FILE` | `~/.claude-rotate-toggle` | Toggle state file |
| `LOG_FILE` | `~/.claude-rotate.log` | Human-readable log |
| `USAGE_LOG` | `~/.claude-rotate-usage.tsv` | Machine-readable usage data |

## Analyzing usage

The TSV log is designed for easy analysis:

```bash
# View formatted
column -t -s $'\t' ~/.claude-rotate-usage.tsv

# Load in Python
import pandas as pd
df = pd.read_csv("~/.claude-rotate-usage.tsv", sep="\t")
```

Per-session consumption: group by `session_id`, compute `end - start` deltas for `5h_util` and `7d_util`. Negative deltas indicate a rate limit reset happened mid-session.

## Limitations

- **macOS only** — reads OAuth tokens from macOS Keychain via `security` CLI. Linux/Windows would need a different `get_token()` implementation.
- **Undocumented API** — the `/api/oauth/usage` endpoint is community-discovered and could change without notice. There's an [open feature request](https://github.com/anthropics/claude-code/issues/32796) for official access.
- **Two-account assumption** — `cswap --switch` rotates to the "next" account. With exactly 2 accounts, calling it twice returns to the original. With 3+, the revert logic would need `cswap --switch-to` instead.

## License

MIT
