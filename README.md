# nano-memory

Nano Memory is a 700-lines-of-markdown, minimalistic replacement for your harness' memory and compaction system.

Most harnesses run afoul of the bitter lesson: they try to "help" models structure their memory by guessing & summarizing what will be needed in the future.
This is pervasive in many ideas like RAG, compaction summaries, compaction agents, writing memories and so on.

It turns out, you don't need any of that, and Search Is All You Need :)

Nano-memory inverts the memory pattern by storing everything verbatim and losslessly. 
It stores everything as-is in a SQL db, then relies on the agent's superhuman search skills to make sense of it.
Computers have a lot of memory, so storing everything is not a big deal!

This was inspired by Arjun Kumar's [The bitter lesson for agent memory](https://hatchery.build/blog/the-bitter-lesson-for-agent-memory),
which measured the same thing on the big memory benchmarks:

> We argue that memory systems lose valuable task-relevant information during compression. In
> contrast, agentic search over an event log defers compression until query time.

> Stronger models are better at writing SQL queries and this translates directly into recall
> scores.

Nano-memory has 3 big components:

## The SQLite db

Every session, plan, skill, etc is stored in a single SQLite DB, so all models can rely on their knowledge of SQLite to get around.
Nano-memory also sets up Full Text Search to make keyword searches easier.

## No-compaction workflow

Instead of generating a lossy summary, Nano Memory relies on the `continue-session` skill to let the continuation agent find out wtf it was doing with natural search. 
In my experience this makes compaction almost instant and fully seamless, and the resumed agent knows how to look up anything from its session as it goes.

## "Introspection" skills

Like `continue-session`, Nano Memory is mostly a bunch of skills that help your agent find out what it can look up and how it should leave notes to help itself.

- `session-parsing-manual`: How to search and parse sessions.
- `memory-manual`: how to find memories and create new ones.
- `continue-session`: how to continue what a previous agent was doing.
- `session-lookup-search`: How to search in previous sessions as needed to find out wtf the user is talking about.
- `CLAUDE.md`: a summary of the whole thing.

The cool thing is that these skills "generalize in context", so any agent initialized like this becomes aware of the hive mind, so to speak, and seamlessly knows everything about everything :)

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
