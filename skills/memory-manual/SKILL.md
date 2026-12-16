---
name: memory-manual
description: "How memories work in ~/.claude/sessions.db: schema, and recipes to search, write, update and forget them. Invoke before writing a memory, when a search finds nothing, or on tools/session_db."
---

CLAUDE.md's "Memories" section has the core search / read / write recipes; this expands them.
PROJECT is the string the start-of-session hook prints (`Memory project: ...`): the repo's
`git remote get-url origin`, or the folder itself outside a repo.

## The schema

- `memories`: append-only. The newest row per (project, name) is the memory; an empty body
  forgets it. `ref_block` points at the `blocks` row it came from; `session_id` is the session
  that wrote it.
- `current_memories` (view): the live version of each memory, plus `versions`.
- `path`: set on plans and skills, which the hook copies in from their files as they change,
  named `plan-<file name>` and `skill-<skill name>`.
  Plans and `~/.claude/skills` use the project `global`; a repo's skills use the repo's.
  Deleting or renaming the file forgets the memory; edit the file, never the memory.
- `memory_uses`: one row per read. `memory_recency` (view) gives `last_used` and `uses`; a
  Skill call or a Read of a plan or skill file counts as a use too. Claude's writes count as a
  use, file copies don't: git touches every file it checks out.
- `memories_fts`: the full-text index over name, description and body. Join it on
  `memories_fts.rowid = current_memories.id`.
- The sessions live in the same DB: `blocks` (one row per text, thinking, tool call, tool
  result or hook output, with who sent it, model and context size), `blocks_fts`, `images`,
  `human_messages` (what the human typed), `sessions`, `titles`, `tool_calls`,
  `context_reminders`.
  Run `sqlite3 ~/.claude/sessions.db .schema` for the full schema with comments.
- `blocks.id` is global: a hash of Claude Code's own ids, the same on every machine.
  `message_id` groups the blocks of one API reply. Order blocks by `ts`, never by `id`.

## Search well

- Always search with several words for the same idea joined by OR: `'deploy OR lambda OR tofu'`.
- Quote anything with a hyphen or other punctuation: `MATCH '"session-db"'`. A bare `session-db`
  fails with `no such column: db`.
- Use `prefix*` for word families: `'migrat*'`.
- Drop the project filter to search every project's memories.
- Search the transcripts too when memories come up empty: the answer may sit in an old session.

```sh
sqlite3 ~/.claude/sessions.db <<'SQL'
SELECT b.session_id, b.ts, b.kind, substr(b.text, 1, 300)
FROM blocks_fts JOIN blocks b ON b.id = blocks_fts.rowid
WHERE blocks_fts MATCH '"memory_uses" OR reinforcement' ORDER BY rank LIMIT 20;
SQL
```

## What is worth a memory

Creating a memory is a bet: you are trying to anticipate which information will help you
improve your score on a future unknown task. Everything descends from imagining what will be
critical to future you. Will missing this bit of information lead to guaranteed failure?

Examples:

- Save corrections and confirmed approaches from the user, with the why.
- Save facts about the user (role, preferences) and project context that the code and git
  history don't record: decisions, deadlines, who wants what. Write absolute dates.
- Save pointers to outside resources: dashboards, tickets, URLs.
- Never save what the repo already records (code structure, past fixes, CLAUDE.md), or what
  only matters to this conversation.
- Prefer a skill for knowledge the whole team needs: the DB is per machine, never shared.

## Write a memory

Always start by searching for memories to update: a sharper existing memory beats a new
near-duplicate. Write a new one only when nothing covers the idea.

- Name it with a short kebab-case slug of the idea, never a type prefix like `feedback-`. The
  name is the key: reuse it to update a memory.
- Keep the description to one line that says the rule or fact itself, not its topic. It's
  what search results and the start list show.
- Start feedback and project memories with the rule or fact, then a **Why:** line and a
  **How to apply:** line. Link related memories with `[[their-name]]`.
- Never start a name with `plan-` or `skill-`: those are copies of files, and the hook fails
  when a file would replace a memory Claude wrote.
- Double every `'` inside SQL strings. Use the quoted heredoc (`<<'SQL'`) so `$` and backticks
  stay literal.

The CLAUDE.md recipe links the memory to the human's latest message. Link it to a tool result
instead when that is where the fact came from:

```sh
sqlite3 -cmd ".parameter set @session '$CLAUDE_CODE_SESSION_ID'" ~/.claude/sessions.db <<'SQL'
INSERT INTO memories(project, name, description, body, session_id, ref_block)
VALUES ('PROJECT', 'kebab-case-name', 'One line, at most 200 chars', 'The body.', @session,
  (SELECT b.id FROM blocks_fts JOIN blocks b ON b.id = blocks_fts.rowid
   WHERE blocks_fts MATCH '"words from the result"' AND b.session_id = @session
     AND b.kind = 'tool_result' ORDER BY b.ts DESC LIMIT 1));
SQL
```

The current Bash call's own result is never in the DB yet: the PreToolUse hook copies the
transcript as each Bash call starts, so link to an earlier result.

## Update or forget

```sh
# Forget: an empty body. The old versions stay in the table.
sqlite3 -cmd ".parameter set @session '$CLAUDE_CODE_SESSION_ID'" ~/.claude/sessions.db <<'SQL'
INSERT INTO memories(project, name, description, body, session_id)
VALUES ('PROJECT', 'NAME', 'Forgotten: wrong', '', @session);
SQL
# Every version of a memory, oldest first.
sqlite3 ~/.claude/sessions.db "SELECT ts, description, body FROM memories
  WHERE project = 'PROJECT' AND name = 'NAME' ORDER BY id"
```

## Read the conversation a memory came from

```sh
sqlite3 ~/.claude/sessions.db <<'SQL'
SELECT b.role, b.kind, substr(replace(b.text, char(10), ' '), 1, 300)
FROM current_memories c JOIN blocks r ON r.id = c.ref_block
JOIN blocks b ON b.session_id = r.session_id AND b.ts <= r.ts
WHERE c.project = 'PROJECT' AND c.name = 'NAME' AND b.kind IN ('text', 'tool_result')
ORDER BY b.ts DESC LIMIT 20;
SQL
```

## Follow links between memories and sessions

```sh
sqlite3 ~/.claude/sessions.db <<'SQL'
-- Sessions that wrote memories (use memory_uses instead for sessions that read them).
SELECT m.session_id, s.title, count(*) FROM memories m JOIN sessions s USING (session_id)
GROUP BY 1 ORDER BY 3 DESC LIMIT 20;
-- [[name]] links: what each memory points at. Swap i and c for backlinks.
SELECT i.name AS from_memory, c.name AS to_memory
FROM current_memories i JOIN current_memories c
  ON c.project = i.project AND c.id <> i.id AND instr(i.body, '[[' || c.name || ']]') > 0
WHERE i.project = 'PROJECT' AND i.name = 'NAME';
SQL
```

- Write an index memory as a short body of `[[name]]` links; the join above resolves it.

## Notes: anchors in a session

- Leave a note with the `note` tool at decisions, finished chunks and surprises. It stores
  nothing itself: the call lands in `blocks`, and the `notes` view lists them.
- Cite a note by the id it returns: `SELECT * FROM notes WHERE id = N` finds it in any session.
- Prefer a memory over a note for anything useful beyond this task.

## Hooks (`$NANO_MEMORY/session_db`)

- `SessionStart` runs `session_db.py memories-start`: it prints the start list on every start,
  `/clear` and compaction. Claude Code saves output over 10,000 chars to a file, so the script
  fails instead of printing more.
- `Stop`, `SessionEnd` and `PreToolUse(Bash)` run `session_db.py hook`, which copies the new
  transcript lines in (~50 ms).
- `PostToolUse` runs `session_db.py context-reminder`: once the context passes 1/4, 1/2 or 3/4
  of `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, it asks Claude to leave a note, once per quarter, logged
  in `context_reminders`. It judges the newest reply in the DB: Claude Code can write the hook's
  own call late. Without that variable it does nothing.
- Run `session_db.py sync` to copy every transcript under `~/.claude/projects`, e.g. after hooks
  were off.
- Tests: `uv run --no-project --with pytest --with pyyaml pytest "$NANO_MEMORY/session_db"`.
