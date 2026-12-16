# nano-memory

Give Claude Code a memory it can search, and let it pick up where it left off when its context
fills up.

When Claude Code compacts a session, anything its summary didn't mention is gone. Its built-in
memory files have one index, and Claude only gets the first 200 lines of it. With nano-memory,
every session, memory and note goes into one SQLite file, `~/.claude/sessions.db`, and Claude
searches it with `sqlite3`. We use it every day at Tomato Cake.

What changes:
- When the context fills up, Claude resumes from its own notes and the full transcript, instead
  of a summary.
- Each session starts with the memories Claude has read most and most recently. It finds the
  rest by search.
- Claude can look up any past session, so you can ask it why you did something in March.
- Claude leaves itself notes as it works, and gets a reminder at each quarter of the context.

## Install

Clone it somewhere you'll keep it:

```sh
git clone https://github.com/Tomato-Cake-LLC/nano-memory ~/nano-memory
```

Then ask your agent:

> Read ~/nano-memory/skills/nano-memory-setup/SKILL.md and follow it to set up nano-memory.

You need [uv](https://docs.astral.sh/uv/) and `sqlite3` with FTS5. Claude tells you about each
change to your home folder before making it, and imports your old Claude Code memory files if
you have any.

## Other agents

The setup comes in two skills, so you can port it. `nano-memory-setup` explains each piece and
what it expects; `claude-code-setup` has everything specific to Claude Code. For another harness,
write your own version of the second, plus a reader for its transcript format.

## Update

Run `git pull`. The database upgrades itself in the next session.
