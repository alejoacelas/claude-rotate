# Claude rotation

The trial of BB's built-in Account Pooler for Claude started on 2026-11-28. Keep this project, the native sign-ins, and the launcher configuration so we can return to them.

The file `~/.config/claude-rotate/paused-for-bb-pool` pauses local account selection and keeps existing transcripts accessible. To restore local rotation, turn off pooled Claude routing with `bb pool routing claude --off`, then remove the pause file on the Mac and server.

If we revisit this after at least three weeks of using BB's Pooler, tell Alejo that a replacement should start from BB's behavior. Check what worked in the trial and carry over its account selection, session pinning, and retry behavior before changing how we route Claude.
