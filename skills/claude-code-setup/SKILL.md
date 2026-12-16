---
name: claude-code-setup
description: Wire nano-memory into Claude Code at user scope - hooks, the note MCP server, the no-compaction mod, settings. Invoke from nano-memory-setup, or when nano-memory's hooks or note tool are missing.
---

# Wire nano-memory into Claude Code

Everything goes in at user scope, so it works in every folder. `<clone>` is the absolute path of
the nano-memory clone.

## 1. Settings

Back up `~/.claude/settings.json` first, then merge these keys into it; never overwrite the file:

```json
{
  "autoMemoryEnabled": false,
  "env": {
    "NANO_MEMORY": "<clone>",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000"
  },
  "permissions": { "allow": ["mcp__sessions__note"] },
  "hooks": {
    "SessionStart": [{ "hooks": [{ "type": "command",
      "command": "uv run --script \"<clone>/session_db/session_db.py\" memories-start" }] }],
    "PreToolUse": [{ "matcher": "Bash", "hooks": [{ "type": "command",
      "command": "uv run --script \"<clone>/session_db/session_db.py\" hook" }] }],
    "PostToolUse": [{ "hooks": [{ "type": "command",
      "command": "uv run --script \"<clone>/session_db/session_db.py\" context-reminder" }] }],
    "Stop": [{ "hooks": [{ "type": "command",
      "command": "uv run --script \"<clone>/session_db/session_db.py\" hook" }] }],
    "SessionEnd": [{ "hooks": [{ "type": "command",
      "command": "uv run --script \"<clone>/session_db/session_db.py\" hook" }] }]
  }
}
```

- Append to existing hook arrays; keep the user's other hooks.
- Write `<clone>` out in hook commands. Skills reach it through `$NANO_MEMORY`.
- Set `CLAUDE_CODE_AUTO_COMPACT_WINDOW` to the context size the user wants per context, in
  tokens: the reminders fire at each quarter of it, and nothing fires without it. Ask the user.
- `autoMemoryEnabled: false` stops Claude Code's own memory files; the DB replaces them.
- Remove the same hooks from any project's `.claude/settings.json`: both would run, and every
  turn would be copied in twice.

## 2. The note tool

```sh
claude mcp add --scope user sessions -- uv run --script "<clone>/session_db/session_db.py" note-server
```

`claude mcp list` should show `sessions` as connected.

## 3. The no-compaction mod

```sh
ln -s "<clone>/no-compaction" ~/.claude/skills/no-compaction
```

From a folder outside any repo, `claude plugin list` should show `no-compaction@skills-dir`,
scope user, loaded. It replaces every compaction in the main conversation, `/compact`
included; sub-agents compact as usual.

## 4. The instructions

Add this line to `~/.claude/CLAUDE.md`, so Claude loads them in every session and `git pull`
updates them:

```
@<clone>/instructions.md
```

## 5. Restart

Hooks, MCP servers and mods load at session start: ask the user to restart running sessions.
Then do "Check it works" in **nano-memory-setup**.

## Gotchas

- SessionStart output over 10,000 chars reaches Claude only as a file preview, so
  `memories-start` fails instead of printing more.
- Claude Code may write a tool call to its transcript only after that call's PostToolUse hooks
  finish: `context-reminder` judges the newest reply already in the DB, not the current one.
