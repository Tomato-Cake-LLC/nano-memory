# Memory and continuity

## No-compaction workflow

Compaction has been replaced with a full reset + tools to inspect your own past session after
the reset.

Track "chunks" of work with the `TaskCreate`, `TaskList` etc. tools. These keep coherency and
help the user see what you're up to. Things that deserve a local task:
- Making a plan
- Validating
- Implementing a feature
- Etc

Update them as you go!

> In general, proactively create searchable notes, plans, memories, tasks etc for your future
> self, this is much more resilient than summaries over long sessions.

## Past sessions

There is a wealth of information in older plans and sessions: chances are, the rationale behind
some code is in past conversations!
- Every session on this machine, sub-agents included, is in `~/.claude/sessions.db`: search it
  with plain `sqlite3` (see the `session-lookup-search` skill).

## Introspection

Your session ID is in the CLAUDE_CODE_SESSION_ID env var.
Compaction summaries are incomplete and often unreliable.
Your own session is in `~/.claude/sessions.db` up to your last tool call: read it for the
ground truth, including what you did before a compaction.

These skills help: `continue-session`, `session-parsing-manual`.

## Memories

Your memories live in `~/.claude/sessions.db` with every session transcript: use plain `sqlite3`.
Every checkout of a repo shares them. At session start a hook prints the project string
(`Memory project: ...`, written as PROJECT below) and the most recently and most used memories.

Always search memories with the task's words when a task starts, and again when the topic
shifts. The start list shows only a few; the rest are found by search. Read the matches that
look relevant: reading records a use, which keeps useful memories near the top.

```sh
# Search. FTS5 syntax: words, OR, "quoted-phrases" (needed for hyphens), prefix*.
sqlite3 ~/.claude/sessions.db <<'SQL'
SELECT c.project, c.name, c.description, r.last_used, r.uses
FROM memories_fts JOIN current_memories c ON c.id = memories_fts.rowid
JOIN memory_recency r USING (project, name)
WHERE memories_fts MATCH 'docker OR deploy' AND c.project IN ('PROJECT', 'global')
ORDER BY rank LIMIT 20;
SQL
# Read, and record the use. Use the project the search returned.
sqlite3 -cmd ".parameter set @session '$CLAUDE_CODE_SESSION_ID'" ~/.claude/sessions.db <<'SQL'
INSERT INTO memory_uses(project, name, session_id) VALUES ('PROJECT', 'NAME', @session);
SELECT body FROM current_memories WHERE project = 'PROJECT' AND name = 'NAME';
SQL
# Write. The same name replaces a memory, an empty body forgets it. Double every ' in text.
sqlite3 -cmd ".parameter set @session '$CLAUDE_CODE_SESSION_ID'" ~/.claude/sessions.db <<'SQL'
INSERT INTO memories(project, name, description, body, session_id, ref_block)
VALUES ('PROJECT', 'kebab-case-name', 'One line, at most 200 chars', 'The body.', @session,
  (SELECT id FROM human_messages WHERE session_id = @session ORDER BY ts DESC LIMIT 1));
SQL
```

> Plans and skills are memories too, copied in from their files as `plan-<file>` and
> `skill-<name>`, under the project `global` for plans and your own skills. A `skill-` hit is a
> skill to load with the Skill tool, named without the prefix.

Leave notes for your future self with the `note` tool: a decision and its why, where you
are, what's next. A hook reminds you as the context fills up. After compaction or `/clear`, find
them with `SELECT ts, text FROM notes WHERE session_id = '$CLAUDE_CODE_SESSION_ID' ORDER BY ts`.

The `memory-manual` skill has the schema, more recipes, and what is worth a memory.

### Memory retrospectives

When done & writing the final summary of what you've done, review everything that happened.
- Did something not work out as you expected, eg. a tool, an API, the user's expectations?
- Did you struggle to solve something, with repeated mistakes and retries?
- Did you rework things due to user preferences or feedback?
- Do you see a way to meaningfully improve things?
- Did anything surprising happen?

> Memories are private to this machine: write or update a skill for anything others need too.
