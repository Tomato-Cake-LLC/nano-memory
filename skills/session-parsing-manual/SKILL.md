---
name: session-parsing-manual
description: "Reference for ~/.claude/sessions.db: tables, columns, ids, recipes for turns, sub-agents, compaction summaries, tool calls, images. Invoke for past-session queries beyond search, or session_db work."
---

# The sessions database

To *find* the right session first, use **session-lookup-search**; for memories, see
**memory-manual**. `sqlite3 ~/.claude/sessions.db .schema` prints the full schema with comments.

Hooks copy each session in as it runs (`$NANO_MEMORY/session_db`, ~50 ms per turn). Claude
Code's own `.jsonl` logs in `~/.claude/projects/` are only read by that import: use them for
Claude Code debugging, never for recall.

## Tables

- `blocks`: one row per piece of a message. `kind` is `text`, `thinking`, `tool_use`,
  `tool_result`, `image`, `hook_output` (hook text that reached the context) or `recap` (the
  summary Claude writes when the user comes back).
- `usage`: token counts per API reply (`message_id`), with cache writes split by 5m and 1h, for
  costs.
- `sessions` (view): title, cwd, start and end per session.
- `human_messages` (view): what the user typed, mid-turn messages and `claude -p` prompts
  included.
- `tool_calls` (view): each call next to its result. `notes` (view): notes from the `note` tool.
  `sub_agents` (view): each sub-agent of a session with its prompt.
- `session_outputs` (view): what a session left for later: its notes, memories and plans.
- `context_reminders`: the hook's nudges to leave a note.
- `images`: the bytes of image blocks and of images inside tool results.
- `titles`: session titles as they changed. `files`: the import's read position per transcript.
- `memories`, `memory_uses`, `current_memories`, `memory_recency`: see **memory-manual**.
- `tasks` and `current_tasks` (view): an agent's to-do list, append-only; the newest row per
  `(session_id, task_id)` is the task. Claude Code's own task tools don't write it.

## Columns worth knowing

- Cite a block by `id`: a hash of Claude Code's ids, the same on every machine.
- Order by `ts`, never by `id` or `seq`.
- Group a reply's blocks by `message_id`: Claude Code writes one line per block, and the lines
  of one API reply share it.
- Filter user text by `origin`: `human`, `peer` (another session), `coordinator`,
  `task-notification`, `meta` (skill bodies and other injected text), `compact-summary`.
- Expect real thinking to be missing: `thinking` blocks are mostly empty, and the rest are
  summaries.
- Find the context size at a reply in `context_tokens`; `model` names the model.
- Tell sub-agents apart by `agent_id`; the main thread has `agent_id IS NULL`.

## Recipes

```sh
# Turns: each human message with what followed it, up to the next one.
sqlite3 ~/.claude/sessions.db <<'SQL'
WITH turns AS (
  SELECT id, ts, lead(ts, 1, '9999') OVER (ORDER BY ts) AS next_ts, text
  FROM human_messages WHERE session_id = 'SESSION')
SELECT substr(t.text, 1, 60) AS asked, count(b.id) AS blocks,
       sum(b.kind = 'tool_use') AS tool_calls, max(b.context_tokens) AS context
FROM turns t JOIN blocks b ON b.session_id = 'SESSION' AND b.agent_id IS NULL
  AND b.ts >= t.ts AND b.ts < t.next_ts
GROUP BY t.id ORDER BY t.ts;
SQL
# Compaction summaries: what a session started from after each compaction.
sqlite3 ~/.claude/sessions.db "SELECT ts, text FROM blocks
  WHERE session_id = 'SESSION' AND origin = 'compact-summary' ORDER BY ts"
# A sub-agent's work: its prompt is its first user text.
sqlite3 ~/.claude/sessions.db "SELECT ts, role, kind, substr(text, 1, 300) FROM blocks
  WHERE session_id = 'SESSION' AND agent_id = 'AGENT' ORDER BY ts"
# Failed tool calls.
sqlite3 ~/.claude/sessions.db "SELECT ts, tool_name, substr(input, 1, 120),
  substr(result, 1, 200) FROM tool_calls WHERE session_id = 'SESSION' AND is_error ORDER BY ts"
# Save an image to look at it with the Read tool.
sqlite3 ~/.claude/sessions.db "SELECT writefile('/tmp/image.png', data), media_type
  FROM images WHERE block_id = BLOCK"
```

Run `uv run --script "$NANO_MEMORY/session_db/session_db.py" sync` to copy in sessions the hooks
missed: sessions started from a subfolder get no repo hooks.
