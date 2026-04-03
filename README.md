# claude-rotate

Automatically alternate between multiple Claude Max accounts across Claude Code sessions to spread usage evenly.

Uses [claude-swap](https://github.com/realiti4/claude-swap) for credential management and Claude Code's async `SessionStart` hook to trigger — zero latency on session launch.

## How it works

A single bash script runs in the background every time you start a Claude Code session:

1. **Alternates sessions** — a toggle file flips on/off, so the script only acts every other session
2. **Checks usage** — queries the (undocumented) `/api/oauth/usage` endpoint to get 5-hour and 7-day utilization for each account
3. **Switches smartly** — won't switch to an account above 80% usage unless the current one is worse. If both are over 80%, it picks the one with more headroom

The switch takes effect on the *next* session (credentials swap on disk, but the running session keeps its original auth).

```
Session 1 (account A) → hook switches to B for next time
Session 2 (account B) → hook skips (toggle off)
Session 3 (account B) → hook switches to A for next time
Session 4 (account A) → hook skips (toggle off)
...
```

## Requirements

- macOS (uses Keychain for credential storage)
- [claude-swap](https://github.com/realiti4/claude-swap) (`cswap` CLI)
- `curl`, `jq`-free (uses `python3` for JSON parsing)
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

### 4. Add the Claude Code hook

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
            "command": "bash ~/.claude/scripts/claude-rotate.sh",
            "async": true
          }
        ]
      }
    ]
  }
}
```

### 5. Verify

Start a couple of Claude Code sessions and check the log:

```bash
tail -f ~/.claude-rotate.log
```

You should see alternating "Switch session" / "Skip session" entries with usage percentages.

## Configuration

Edit the top of `claude-rotate.sh`:

| Variable | Default | Description |
|---|---|---|
| `THRESHOLD` | `80` | Usage % above which an account is considered "hot" |
| `TOGGLE_FILE` | `~/.claude-rotate-toggle` | Toggle state file |
| `LOG_FILE` | `~/.claude-rotate.log` | Log output |

## Limitations

- **macOS only** — reads OAuth tokens from macOS Keychain via `security` CLI. Linux/Windows would need a different `get_token()` implementation.
- **Undocumented API** — the `/api/oauth/usage` endpoint is community-discovered and could change without notice. There's an [open feature request](https://github.com/anthropics/claude-code/issues/32796) for official access.
- **Two-account assumption** — `cswap --switch` rotates to the "next" account. With exactly 2 accounts, calling it twice returns to the original. With 3+, the revert logic would need `cswap --switch-to` instead.

## License

MIT
