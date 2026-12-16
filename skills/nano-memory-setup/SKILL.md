---
name: nano-memory-setup
description: Install or update nano-memory, the SQLite memory and session history in ~/.claude/sessions.db. Invoke when asked to set up, update or repair nano-memory.
---

# Set up nano-memory

nano-memory keeps every session transcript, memory and note in one SQLite file,
`~/.claude/sessions.db`, and replaces compaction with a reset that resumes from it. Tell the user
what you're doing before each step: it edits files in their home folder.

## The pieces

- `session_db/session_db.py`: one `uv` script. It creates and migrates the DB on first run; its
  `SCHEMA` string, with a comment per column, is the only copy of the schema.
- Hooks call its subcommands with the harness's hook JSON on stdin:

  | Event | Subcommand | Needs on stdin |
  | --- | --- | --- |
  | Session start, also after a clear or compaction | `memories-start` | `session_id`, `cwd` |
  | Before each shell call, turn end, session end | `hook` | `session_id`, `transcript_path` |
  | After each tool call | `context-reminder` | `session_id`, `transcript_path` |

  `memories-start` and `context-reminder` print text that must reach the model's context.
- `note-server`: an MCP stdio server with one tool, `note`.
- `no-compaction/`: a Claude Code mod that swaps the compaction summary for one message pointing
  at the session in the DB.
- `skills/`: how the agent uses all of it. `instructions.md`: the always-loaded summary.

Expect `hook` and `sync` to read Claude Code's `.jsonl` transcripts only. For another harness,
write its transcript reader into `update_file` first, and keep the tests passing.

## Install

1. Check the tools: `uv --version`, and that sqlite3 has FTS5:
   `sqlite3 :memory: "CREATE VIRTUAL TABLE t USING fts5(x); SELECT sqlite_version();"`.
   If one is missing, ask the user to install it (`brew install uv sqlite`, `scoop install uv
   sqlite`, or their package manager).
2. Run the tests from the clone, here called `<clone>`:
   `uv run --no-project --with pytest --with pyyaml pytest <clone>/session_db`.
3. Wire the harness. For Claude Code, load **claude-code-setup** and do all of it.
4. Link each folder in `<clone>/skills/` into the harness's user skills folder, as symlinks so
   `git pull` updates them: `ln -s <clone>/skills/memory-manual ~/.claude/skills/`. Copy instead
   where symlinks fail, e.g. Windows without developer mode.
5. Make the user's global instructions (CLAUDE.md, AGENTS.md...) load `<clone>/instructions.md`:
   without it, the agent never learns the DB exists. **claude-code-setup** imports it; harnesses
   without imports get a copy. Show the user first, and merge by hand with any memory
   instructions already there.
6. Copy existing transcripts in, in the background: a large history takes a few minutes.
   `uv run --script <clone>/session_db/session_db.py sync`
7. Import old memory files, if the harness had any (below).

## Import old memory files

Claude Code's auto-memory writes markdown files in `~/.claude/projects/*/memory/`. Back them up
first: `cd ~/.claude/projects && uv run python -m zipfile -c ~/claude-memory-backup.zip */memory`.

```sh
uv run --script <clone>/session_db/session_db.py memory-folders  # folder, checkout, remote
uv run --script <clone>/session_db/session_db.py import-memories --project PROJECT FOLDER...
```

- Group folders by their remote: PROJECT is the remote URL, as `memories-start` prints it.
- Ask the user about folders whose checkout is `gone`, instead of guessing.
- The import fails on a file it can't read. Fix that file by hand, then rerun:
  `name` must be a kebab-case slug, `description` one line of 1-200 chars, and every file needs
  a frontmatter block (`---` / `name:` / `description:` / `---`).

## Check it works

Start a new session, then:
- The session opens with `Memory project: ...` and a memory list (or "No memories yet.").
- `sqlite3 ~/.claude/sessions.db "SELECT count(*) FROM blocks WHERE session_id = '<id>'"` grows
  with each tool call.
- The `note` tool exists, and a call adds a row to `notes`.
- `uv run --script <clone>/session_db/session_db.py check-skills ~/.claude/skills` reports no
  problems.

## Update

`git -C <clone> pull`, then rerun the tests. The DB migrates itself on the next hook; a script
older than the DB refuses to open it, with a "schema vN" error.

## Back it up

The DB is primary data: memories and notes can't be rebuilt from transcripts. Copy it with
`sqlite3 ~/.claude/sessions.db "VACUUM INTO '/path/backup.db'"`, never by copying the live file
while a session runs.
