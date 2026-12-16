# nano-memory

Memory and continuity for Claude Code, in one SQLite file.

Compaction summaries lose things, and memory files pile up until only a slice of them fits in the
context. nano-memory copies every session into `~/.claude/sessions.db` as it runs, and keeps
memories and notes next to them. Claude finds all of it with plain `sqlite3` and full-text search.

- **Memories** are rows, versioned and searchable. Reading one records a use, so the ones that
  keep helping rise to the top of the list each session starts with.
- **No compaction.** When the context fills, it's cleared and Claude resumes from the DB: its
  notes, tasks and the real transcript instead of a summary.
- **Notes** are breadcrumbs Claude leaves for itself mid-task, with reminders as the context
  fills up.
- **Every past session** is searchable, so "why did we do it this way?" has an answer.

## Install

Clone it somewhere permanent, then ask your agent to set it up:

```sh
git clone https://github.com/tomatocake/nano-memory ~/nano-memory
```

> Read ~/nano-memory/skills/nano-memory-setup/SKILL.md and follow it to set up nano-memory.

It needs [uv](https://docs.astral.sh/uv/) and `sqlite3` with FTS5. The setup asks before each
change to your home folder, and imports Claude Code's old memory files if you have any.

## Other agents

The setup is split so you can adapt it: `nano-memory-setup` describes the pieces and their
contracts, and `claude-code-setup` holds everything specific to Claude Code. Another harness
needs its own version of the second, plus a reader for its transcript format.

## Update

`git pull`. The database migrates itself.
