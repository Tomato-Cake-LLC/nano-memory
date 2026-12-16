---
name: session-lookup-search
description: Search past Claude Code sessions and plans in ~/.claude/sessions.db with SQL. Invoke when the user mentions a past session, you need the why behind code, or you may be repeating earlier work.
---

# Searching Past Sessions and Plans

Most code in this repo was written in Claude Code sessions, and they record *why* code exists, what
alternatives were considered, what failed, and what the user intended. Every session on this
machine is in `~/.claude/sessions.db`, searchable with full-text search in plain `sqlite3`.
Plans from `~/.claude/plans/` are in there too, as memories with a `path`.

## Default to searching

Search whenever:
- the user references a past session ("we discussed this", "remember when", "last time");
- you're unsure how or why something works;
- you're about to implement something that may have been discussed, attempted, or rejected;
- you're debugging something that may have come up before;
- a memory or skill mentions a decision but lacks detail;
- you're planning and want prior art.

## Search

1. **Search plans first**: they're small, structured summaries of decisions and approaches.

```sh
sqlite3 ~/.claude/sessions.db <<'SQL'
SELECT c.name, c.description, snippet(memories_fts, 2, '[', ']', '…', 12)
FROM memories_fts JOIN current_memories c ON c.id = memories_fts.rowid
WHERE memories_fts MATCH 'search OR term' AND c.name GLOB 'plan-*'
ORDER BY rank LIMIT 10;
SQL
```

2. Then search the sessions. Each row is one block: a message's text, Claude's thinking, a tool
   call or a tool result.

```sh
sqlite3 ~/.claude/sessions.db <<'SQL'
SELECT s.title, b.session_id, substr(b.ts, 1, 10) AS day, b.kind,
       substr(replace(b.text, char(10), ' '), 1, 200) AS text
FROM blocks_fts JOIN blocks b ON b.id = blocks_fts.rowid JOIN sessions s USING (session_id)
WHERE blocks_fts MATCH 'posthog AND backfill' ORDER BY rank LIMIT 20;
SQL
```

- **Try several search terms**: if `'posthog AND backfill'` misses, try `'backfill OR posthog*'`.
- Quote anything with a hyphen or other punctuation: `MATCH '"posthog-rust"'`; a bare hyphen
  fails with `no such column`.
- Narrow the hits: `AND b.kind = 'text'` skips tool output; `AND b.origin = 'human'` keeps what
  the user typed; `AND s.cwd LIKE '%my-repo%'` keeps one checkout's sessions.
- Search sessions by title: `SELECT session_id, started, title FROM sessions WHERE title LIKE
  '%deploy%' ORDER BY started DESC`.

## Read a session

Read the conversation, never the raw tool output first: it can be megabytes.

```sh
# What the user asked, in order: the fastest way to learn what a session was about.
sqlite3 ~/.claude/sessions.db "SELECT ts, substr(text, 1, 300) FROM human_messages
  WHERE session_id = 'SESSION' ORDER BY ts"
# The whole conversation without tool output, around a hit.
sqlite3 ~/.claude/sessions.db "SELECT ts, role, substr(text, 1, 500) FROM blocks
  WHERE session_id = 'SESSION' AND kind = 'text' AND agent_id IS NULL
  AND ts BETWEEN '2026-10-13T09:00' AND '2026-10-13T10:00' ORDER BY ts"
```

- Read plans whole: `cat ~/.claude/plans/PLANNAME.md`.
- Use the `tool_calls` view for a tool call next to its result, and `notes` for notes Claude
  left itself. **session-parsing-manual** describes every table and column.
