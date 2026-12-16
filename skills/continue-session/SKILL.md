---
name: continue-session
description: "Resume a past session from ~/.claude/sessions.db after a context clear: open tasks, memories, plans, changed files, commits, resumable sub-agents. Invoke on the no-compaction resume message."
---

Set `S` to the session id from the resume message. Everything below reads
`~/.claude/sessions.db`; **session-parsing-manual** describes its tables.

Lead with your continuity tools (notes, tasks, plans, memories), then the conversation. They
carry more than any transcript snippet, and keeping them alive helps every later context too.

Fetch a little, then decide whether you need more. Every query below reads newest first and stops
at a total of about 3,000 chars (the `spent` budget); raise it, or add `AND ts < '<oldest ts>'`
for the page before, only when what you read points further back. Never dump a whole session.

## Read what you left for yourself first

Notes, memories and plans are anchors you left for exactly this moment:

```sh
sqlite3 ~/.claude/sessions.db "SELECT ts, kind, name, text FROM (
  SELECT ts, kind, name, substr(text, 1, 400) AS text,
    sum(min(length(text), 400)) OVER (ORDER BY ts DESC) AS spent
  FROM session_outputs WHERE session_id = 'S')
WHERE spent < 3000 ORDER BY ts"
```

A plan counts as yours when its file changed while the session ran.

## List your tasks

Always call `TaskList` first: the session keeps its ID across a clear, so the list survives.
Check them against the conversation: a long-running task's status is often stale.

## Read the conversation

- Read what the user asked first, then the end for where you stopped. The latest messages are
  the new request.
- Always cap each block to a few hundred chars: one tool result can be megabytes.

```sh
# What the user first asked for.
sqlite3 ~/.claude/sessions.db "SELECT ts, substr(text, 1, 300) FROM human_messages
  WHERE session_id = 'S' ORDER BY ts LIMIT 3"
# The tail of the conversation, both sides in order: where you stopped and what you promised.
sqlite3 ~/.claude/sessions.db "SELECT ts, role, text FROM (
  SELECT ts, role, substr(text, 1, 400) AS text,
    sum(min(length(text), 400)) OVER (ORDER BY ts DESC) AS spent
  FROM blocks WHERE session_id = 'S' AND agent_id IS NULL
    AND kind = 'text' AND (role = 'assistant' OR origin = 'human'))
WHERE spent < 3000 ORDER BY ts"
```

A long session has several clears: find the last resume message and read just before it.

```sh
sqlite3 ~/.claude/sessions.db "SELECT ts FROM blocks WHERE session_id = 'S'
  AND role = 'user' AND kind = 'text' AND text LIKE 'No-compaction workflow%' ORDER BY ts"
```

## Find your sub-agents and their specialties

Always list every past sub-agent, not just the running ones. `ListAgents` drops finished ones
after a clear, yet `SendMessage` to the raw agent id resumes one with its full context. Before
spawning, reuse the one that already knows the code.

```sh
sqlite3 ~/.claude/sessions.db <<'SQL'
-- Each sub-agent with its first prompt.
SELECT agent_id, started, substr(prompt, 1, 150) FROM sub_agents
WHERE session_id = 'S' ORDER BY started DESC LIMIT 15;
-- What else each one took on later.
SELECT ts, json_extract(input, '$.to'), substr(json_extract(input, '$.message'), 1, 150)
FROM tool_calls WHERE session_id = 'S' AND tool_name = 'SendMessage' ORDER BY ts DESC LIMIT 10;
SQL
```

## List the files and commits you changed

- Run `git status` for uncommitted changes.
- Run `git log --since=<start>` for commits, where `<start>` is
  `sqlite3 ~/.claude/sessions.db "SELECT started FROM sessions WHERE session_id = 'S'"`. Expect
  teammates' commits in the same window after a pull; tell them apart by author.

## Keep the thread going

Once caught up, leave a `note` with where you are and what's next, and bring the tasks up to
date. The next context starts from those.
