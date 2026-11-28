# Claude rotation

We are trying BB's built-in Account Pooler for Claude. Keep this project, the native sign-ins, and the launcher configuration so we can return to them.

To restore local rotation, turn off Claude routing with `bb pool routing claude --off`. Point `~/.local/share/claude-rotate/bin/claude` back to this checkout's `claude_rotate.py` on the Mac and to `~/.local/share/claude-rotate/claude_rotate.py` on the server.

If we revisit this after at least three weeks of using BB's Pooler, tell Alejo that a replacement should start from BB's behavior. Check what worked in the trial and carry over its account selection, session pinning, and retry behavior before changing how we route Claude.
