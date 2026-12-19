#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml"]
# ///
"""Copy Claude Code's .jsonl transcripts into one append-only SQLite file, searchable with FTS5.

`hook` ingests the current session, and copies changed plans and skills in as memories (Stop /
SessionEnd hook); `sync` ingests every transcript.
`import-memories` copies Claude Code's auto-memory files into the append-only `memories` table.
`memories-start` prints the project's recently and most used memories (SessionStart hook).
`note-server` serves the `note` MCP tool: Claude's notes to its future self.
`context-reminder` nudges Claude to leave a note as its context fills up (PostToolUse hook).
`check-skills` lists skills the hook couldn't copy in (run it after editing skills).
Query it with plain `sqlite3 ~/.claude/sessions.db`; `.schema` describes the tables and views.
"""

import argparse
import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import yaml

DEFAULT_DB = Path.home() / ".claude" / "sessions.db"
DEFAULT_ROOT = Path.home() / ".claude" / "projects"
DEFAULT_PLANS = Path.home() / ".claude" / "plans"
USER_SKILLS = Path.home() / ".claude" / "skills"
# The project of memories that apply everywhere: plans and the user's own skills.
GLOBAL_PROJECT = "global"
USAGE_TABLE = """
-- Token usage per API reply, for costs: every line of a reply repeats it, the last one final.
CREATE TABLE usage (
  message_id            INTEGER PRIMARY KEY,  -- blocks.message_id
  session_id            TEXT,
  agent_id              TEXT,
  ts                    TEXT,
  model                 TEXT,
  input_tokens          INTEGER NOT NULL,
  output_tokens         INTEGER NOT NULL,
  cache_read_tokens     INTEGER NOT NULL,
  cache_write_5m_tokens INTEGER NOT NULL,  -- cache writes are priced by how long they last
  cache_write_1h_tokens INTEGER NOT NULL
) STRICT;
CREATE INDEX usage_session ON usage(session_id, ts);

"""
SCHEMA = (
    """
-- Read position per transcript: only complete lines before `offset` have been ingested.
CREATE TABLE files (
  id         INTEGER PRIMARY KEY,
  path       TEXT NOT NULL UNIQUE,
  session_id TEXT,
  offset     INTEGER NOT NULL,
  lines      INTEGER NOT NULL
) STRICT;

-- One row per content block of a message: what was said, run and returned in the sessions.
-- `id` and `message_id` hash Claude Code's own ids, so they're the same on every machine.
CREATE TABLE blocks (
  seq            INTEGER PRIMARY KEY,      -- local insert order: keeps the table compact
  id             INTEGER NOT NULL UNIQUE,  -- global id: cite this one; order by ts, not id
  message_id     INTEGER NOT NULL,         -- global id of the API message; a reply spans lines
  idx            INTEGER NOT NULL,         -- position in that line's content
  session_id     TEXT,
  agent_id       TEXT,                     -- set in sub-agent transcripts
  ts             TEXT,                     -- UTC ISO-8601
  role           TEXT NOT NULL,            -- user | assistant
  kind           TEXT NOT NULL,            -- text | thinking | tool_use | tool_result | image
                                           -- | hook_output | recap (Claude's summary on return)
  origin         TEXT,                     -- who sent a user text: human | peer | coordinator
                                           -- | task-notification | auto-continuation
                                           -- | scheduled | meta | compact-summary
  model          TEXT,                     -- assistant only
  context_tokens INTEGER,                  -- assistant only: the context's size at that reply
  cwd            TEXT,
  git_branch     TEXT,
  tool_name      TEXT,                     -- tool_use: the tool; hook_output: the hook event
  tool_use_id    TEXT,                     -- tool_use and tool_result: joins a call to its result
  is_error       INTEGER,                  -- tool_result only
  text           TEXT                      -- tool_use: the input as JSON; image: NULL
) STRICT;
CREATE INDEX blocks_session ON blocks(session_id, ts);
CREATE INDEX blocks_tool_use ON blocks(tool_use_id);
CREATE INDEX blocks_message ON blocks(message_id);
CREATE INDEX blocks_tool_name ON blocks(tool_name) WHERE kind = 'tool_use';

CREATE VIRTUAL TABLE blocks_fts USING fts5(
  text, content = 'blocks', content_rowid = 'id', tokenize = 'porter unicode61');
CREATE TRIGGER blocks_index AFTER INSERT ON blocks BEGIN
  INSERT INTO blocks_fts(rowid, text) VALUES (new.id, new.text);
END;

"""
    + USAGE_TABLE
    + """
-- Images in an image block (idx 0) or inside a tool result (idx = position in the result).
CREATE TABLE images (
  block_id   INTEGER NOT NULL REFERENCES blocks(id),
  idx        INTEGER NOT NULL,
  media_type TEXT NOT NULL,
  data       BLOB NOT NULL,
  PRIMARY KEY (block_id, idx)
) STRICT;

-- Session titles as they change: Claude Code's generated ones and the user's /rename.
CREATE TABLE titles (
  id         INTEGER PRIMARY KEY,
  session_id TEXT NOT NULL,
  kind       TEXT NOT NULL CHECK (kind IN ('ai', 'custom')),
  title      TEXT NOT NULL
) STRICT;
CREATE INDEX titles_session ON titles(session_id, id);

CREATE TRIGGER blocks_no_update BEFORE UPDATE ON blocks
  BEGIN SELECT RAISE(ABORT, 'blocks are append-only'); END;
CREATE TRIGGER blocks_no_delete BEFORE DELETE ON blocks
  BEGIN SELECT RAISE(ABORT, 'blocks are append-only'); END;
CREATE TRIGGER images_no_update BEFORE UPDATE ON images
  BEGIN SELECT RAISE(ABORT, 'images are append-only'); END;
CREATE TRIGGER images_no_delete BEFORE DELETE ON images
  BEGIN SELECT RAISE(ABORT, 'images are append-only'); END;
CREATE TRIGGER titles_no_update BEFORE UPDATE ON titles
  BEGIN SELECT RAISE(ABORT, 'titles are append-only'); END;
CREATE TRIGGER titles_no_delete BEFORE DELETE ON titles
  BEGIN SELECT RAISE(ABORT, 'titles are append-only'); END;

-- A custom title beats a generated one; the latest of each wins.
CREATE VIEW sessions AS
SELECT
  b.session_id,
  min(b.ts) AS started,
  max(b.ts) AS ended,
  (SELECT c.cwd FROM blocks c WHERE c.session_id = b.session_id AND c.cwd IS NOT NULL
    ORDER BY c.ts DESC LIMIT 1) AS cwd,
  (SELECT t.title FROM titles t WHERE t.session_id = b.session_id
    ORDER BY t.kind = 'custom' DESC, t.id DESC LIMIT 1) AS title,
  count(*) AS blocks
FROM blocks b
WHERE b.session_id IS NOT NULL
GROUP BY b.session_id;

-- A tool call next to its result.
CREATE VIEW tool_calls AS
SELECT u.session_id, u.agent_id, u.ts, u.tool_name, u.text AS input,
       r.text AS result, r.is_error, u.tool_use_id
FROM blocks u
LEFT JOIN blocks r ON r.tool_use_id = u.tool_use_id AND r.kind = 'tool_result'
WHERE u.kind = 'tool_use';

-- Notes Claude left for its future self with the `note` tool (session_db.py note-server).
CREATE VIEW notes AS
SELECT id, session_id, agent_id, ts, json_extract(text, '$.text') AS text
FROM blocks WHERE kind = 'tool_use' AND tool_name = 'mcp__sessions__note';

-- Each sub-agent of a session, with its prompt: its first user text.
CREATE VIEW sub_agents AS
SELECT b.session_id, b.agent_id, min(b.ts) AS started, max(b.ts) AS ended,
  (SELECT f.text FROM blocks f WHERE f.session_id = b.session_id AND f.agent_id = b.agent_id
    AND f.role = 'user' AND f.kind = 'text' ORDER BY f.ts LIMIT 1) AS prompt
FROM blocks b WHERE b.agent_id IS NOT NULL
GROUP BY b.session_id, b.agent_id;

-- What the human typed, including headless `claude -p` prompts.
CREATE VIEW human_messages AS
SELECT id, session_id, ts, text FROM blocks WHERE origin = 'human' AND kind = 'text';

-- Reminders to leave a note, given as a context grew past 1/4, 1/2 and 3/4 of its window.
CREATE TABLE context_reminders (
  id         INTEGER PRIMARY KEY,
  session_id TEXT NOT NULL,
  agent_id   TEXT,
  ts         TEXT NOT NULL,      -- the reply that crossed the quarter
  quarter    INTEGER NOT NULL CHECK (quarter BETWEEN 1 AND 3)
) STRICT;
CREATE INDEX context_reminders_session ON context_reminders(session_id, agent_id, ts);

-- Append-only: the newest row per (project, name) is the memory; an empty body forgets it.
CREATE TABLE memories (
  id          INTEGER PRIMARY KEY,
  ts          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  project     TEXT NOT NULL,   -- git remote URL of the repo, a folder outside any repo,
                               -- or 'global' for every project
  name        TEXT NOT NULL CHECK (name <> '' AND name NOT GLOB '*[^a-z0-9-]*'),
  description TEXT NOT NULL CHECK (length(description) BETWEEN 1 AND 200),
  body        TEXT NOT NULL,
  session_id  TEXT,
  ref_block   INTEGER REFERENCES blocks(id),  -- the message or tool result it came from
  path        TEXT  -- a copy of this plan or skill file; NULL when Claude wrote the memory
) STRICT;
CREATE INDEX memories_name ON memories(project, name, id);

-- Reading a memory records a use, so search results can show what keeps proving useful.
CREATE TABLE memory_uses (
  id         INTEGER PRIMARY KEY,
  ts         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  project    TEXT NOT NULL,
  name       TEXT NOT NULL,
  session_id TEXT
) STRICT;
CREATE INDEX memory_uses_name ON memory_uses(project, name);

CREATE VIRTUAL TABLE memories_fts USING fts5(
  name, description, body, content = 'memories', content_rowid = 'id',
  tokenize = 'porter unicode61');
CREATE TRIGGER memories_index AFTER INSERT ON memories BEGIN
  INSERT INTO memories_fts(rowid, name, description, body)
  VALUES (new.id, new.name, new.description, new.body);
END;

CREATE TRIGGER memories_no_update BEFORE UPDATE ON memories
  BEGIN SELECT RAISE(ABORT, 'memories are append-only'); END;
CREATE TRIGGER memories_no_delete BEFORE DELETE ON memories
  BEGIN SELECT RAISE(ABORT, 'memories are append-only'); END;
CREATE TRIGGER memory_uses_no_update BEFORE UPDATE ON memory_uses
  BEGIN SELECT RAISE(ABORT, 'memory_uses are append-only'); END;
CREATE TRIGGER memory_uses_no_delete BEFORE DELETE ON memory_uses
  BEGIN SELECT RAISE(ABORT, 'memory_uses are append-only'); END;

-- The newest version of each memory that isn't forgotten. `id` joins memories_fts.
CREATE VIEW current_memories AS
SELECT m.id, m.project, m.name, m.description, m.body, m.ts, m.session_id,
       m.ref_block, m.path, v.versions
FROM memories m
JOIN (SELECT project, name, max(id) AS id, count(*) AS versions
        FROM memories GROUP BY project, name) v ON v.id = m.id
WHERE m.body <> '';

-- A use is a read through the recipes, or a Skill call or Read of a plan or skill's file.
-- last_used counts Claude's own writes, not file copies: git touches files it checks out.
CREATE VIEW memory_recency AS
WITH reads AS MATERIALIZED (
  SELECT ts, CASE tool_name WHEN 'Skill' THEN json_extract(text, '$.skill') END AS skill,
         CASE tool_name WHEN 'Read' THEN json_extract(text, '$.file_path') END AS file
  FROM blocks WHERE kind = 'tool_use' AND tool_name IN ('Skill', 'Read')
),
uses AS (
  SELECT project, name, ts FROM memory_uses
  UNION ALL
  SELECT c.project, c.name, r.ts FROM reads r
  JOIN current_memories c ON c.name = 'skill-' || r.skill AND c.path IS NOT NULL
  UNION ALL
  SELECT c.project, c.name, r.ts FROM reads r JOIN current_memories c ON c.path = r.file
)
SELECT c.project, c.name,
       max(CASE WHEN c.path IS NULL THEN c.ts ELSE '' END, coalesce(max(u.ts), '')) AS last_used,
       count(u.ts) AS uses
FROM current_memories c
LEFT JOIN uses u ON u.project = c.project AND u.name = c.name
GROUP BY c.project, c.name;

-- What a session left for later: its notes, and the memories, plans and skills it wrote.
-- A hook copies a changed file in with the session it runs for: nearly always the writer.
CREATE VIEW session_outputs AS
SELECT session_id, agent_id, ts, 'note' AS kind, NULL AS name, text FROM notes
UNION ALL
SELECT session_id, NULL, ts,
  CASE WHEN path IS NULL THEN 'memory' WHEN name GLOB 'skill-*' THEN 'skill' ELSE 'plan' END,
  name, description
FROM memories WHERE session_id IS NOT NULL;
"""
)

# Bump when SCHEMA changes, with a migration from the previous version.
SCHEMA_VERSION = 3
# Each is SQL, or a function for what SQL can't do; both run in the migration's transaction.
MIGRATIONS = {
    # v2 stores recaps and usage: rewind every transcript so they're read again, ids dedupe.
    # It also drops two line ids nothing reads.
    1: USAGE_TABLE
    + "UPDATE files SET offset = 0, lines = 0;"
    + "ALTER TABLE blocks DROP COLUMN uuid; ALTER TABLE blocks DROP COLUMN parent_uuid;",
    # v3 corrects origins that Claude Code 2.1.352's format change made NULL or 'prompt'.
    2: lambda db: repair_origins(db),
}

# Claude Code saves longer SessionStart output to a file and shows Claude only a preview.
SESSION_START_LIMIT = 10_000
START_LIST_LENGTH = 15
PROBLEM_LIST_LENGTH = 10

# tool_result content parts that carry no searchable text.
NON_TEXT_RESULT_PARTS = {"document", "tool_reference"}
# Hook events whose output Claude Code adds to the context; the rest only show in the UI.
CONTEXT_HOOK_EVENTS = {"SessionStart", "UserPromptSubmit", "PostToolUse"}
# Together they're the context's size at a reply.
CONTEXT_USAGE_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
TITLE_KINDS = {"ai-title": "ai", "custom-title": "custom"}
HOOK_ATTACHMENTS = {"hook_success", "hook_additional_context"}
# Closed sets, like serde enums: a value Claude Code adds fails the import until it's mapped.
ROLES = {"user": "user", "assistant": "assistant"}
ORIGINS = {k: k for k in ("human", "peer", "coordinator", "task-notification", "auto-continuation")}
TURN_ORIGINS = {
    "human": "human",
    "sdk": "human",  # a headless `claude -p` prompt
    "peer": "peer",
    "task_notification": "task-notification",
    "auto_continuation": "auto-continuation",
    "scheduled": "scheduled",
}
COMMAND_MODES = {"prompt": "prompt", "task-notification": "task-notification"}


def get_db(db_path: Path) -> sqlite3.Connection:
    # autocommit=True: transactions are explicit, and executescript doesn't commit them early.
    db = sqlite3.connect(db_path, timeout=30, autocommit=True)
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA synchronous = NORMAL")
    db.execute("PRAGMA foreign_keys = ON")
    if get_schema_version(db) == 0:
        db.execute("BEGIN IMMEDIATE")
        try:
            # Read again under the lock: another hook may have created it meanwhile.
            if get_schema_version(db) == 0:
                db.executescript(SCHEMA)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    while (version := get_schema_version(db)) in MIGRATIONS:
        db.execute("BEGIN IMMEDIATE")
        try:
            # Read again under the lock: another hook may have migrated it meanwhile.
            if get_schema_version(db) == version:
                step = MIGRATIONS[version]
                if callable(step):
                    step(db)
                else:
                    db.executescript(step)
                db.execute(f"PRAGMA user_version = {version + 1}")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    if (version := get_schema_version(db)) != SCHEMA_VERSION:
        raise RuntimeError(f"{db_path} has schema v{version}, this script writes v{SCHEMA_VERSION}")
    return db


def get_schema_version(db: sqlite3.Connection) -> int:
    return db.execute("PRAGMA user_version").fetchone()[0]


def compute_global_id(key: str) -> int:
    """A positive 63-bit id, the same wherever it's computed: SQLite integers are signed."""
    digest = hashlib.blake2b(key.encode(), digest_size=8).digest()
    return int.from_bytes(digest) & (2**63 - 1)


def compute_block_id(line_uuid: str, idx: int, block: dict) -> int:
    # A tool call hashes its tool_use_id, so the tool can compute its own block's id. Results
    # can't: a forked agent's transcript records its own result for the parent's call.
    if block["kind"] == "tool_use":
        return compute_global_id(f"tool_use:{block['tool_use_id']}")
    return compute_global_id(f"block:{line_uuid}:{idx}")


class FormatError(ValueError):
    """A transcript line lacks a field we read, or holds it with another type or value."""

    def __init__(self, where: str, problem: str):
        super().__init__(f"{where}: {problem}. Did Claude Code change its transcript format?")


def get_optional[T](obj: dict, key: str, kind: type[T], where: str) -> T | None:
    """Like a serde `Option<T>`: absent and null are None, any other type is an error."""
    value = obj.get(key)
    # bool is an int subclass: True is no token count.
    if value is None or (isinstance(value, kind) and not (kind is int and isinstance(value, bool))):
        return value
    raise FormatError(where, f"{key!r} is a {type(value).__name__}, not a {kind.__name__}")


def get_required[T](obj: dict, key: str, kind: type[T], where: str) -> T:
    value = get_optional(obj, key, kind, where)
    if value is None:
        raise FormatError(where, f"{key!r} is missing")
    return value


def get_variant[T](obj: dict, key: str, variants: dict[str, T], where: str) -> T | None:
    """Like a serde enum: an optional string field mapped through a closed set of values."""
    value = get_optional(obj, key, str, where)
    if value is not None and value not in variants:
        raise FormatError(where, f"{key!r} has the unknown value {value!r}")
    return None if value is None else variants[value]


def compute_image(part: dict, where: str) -> tuple[str, bytes]:
    source = get_required(part, "source", dict, where)
    if get_required(source, "type", str, where) != "base64":
        raise FormatError(where, f"unknown image source type {source['type']!r}")
    media_type = get_required(source, "media_type", str, where)
    return media_type, base64.b64decode(get_required(source, "data", str, where))


def compute_result(content: str | list, where: str) -> tuple[str, list]:
    """A tool result's text, and its images as (idx, media_type, data)."""
    if isinstance(content, str):
        return content, []
    parts, images = [], []
    for idx, part in enumerate(content):
        kind = get_required(part, "type", str, where)
        if kind == "text":
            parts.append(get_required(part, "text", str, where))
        elif kind == "image":
            images.append((idx, *compute_image(part, where)))
        elif kind not in NON_TEXT_RESULT_PARTS:
            raise FormatError(where, f"unknown tool_result part type {kind!r}")
    return "\n".join(parts), images


def get_content(obj: dict, key: str, where: str) -> str | list:
    content = get_required(obj, key, object, where)
    if not isinstance(content, (str, list)):
        raise FormatError(where, f"{key!r} is a {type(content).__name__}, not a str or list")
    return content


def compute_blocks(message: dict, where: str) -> list[dict]:
    """The blocks of one message; each may carry `images` as (idx, media_type, data)."""
    role = get_variant(message, "role", ROLES, where)
    if role is None:
        raise FormatError(where, "'role' is missing")
    content = get_content(message, "content", where)
    if isinstance(content, str):
        return [{"role": role, "kind": "text", "text": content}]
    blocks = []
    for block in content:
        kind = get_required(block, "type", str, where)
        row = {"role": role, "kind": kind}
        if kind == "text":
            row["text"] = get_required(block, "text", str, where)
        elif kind == "thinking":
            row["text"] = get_required(block, "thinking", str, where)
        elif kind == "tool_use":
            row["tool_name"] = get_required(block, "name", str, where)
            row["tool_use_id"] = get_required(block, "id", str, where)
            tool_input = get_required(block, "input", dict, where)
            row["text"] = json.dumps(tool_input, ensure_ascii=False)
        elif kind == "tool_result":
            row["tool_use_id"] = get_required(block, "tool_use_id", str, where)
            row["is_error"] = int(bool(get_optional(block, "is_error", bool, where)))
            content = get_content(block, "content", where) if "content" in block else ""
            row["text"], row["images"] = compute_result(content, where)
        # A user-attached PDF is shaped like an image, so it shares the images table.
        elif kind in ("image", "document"):
            row["text"] = None
            row["images"] = [(0, *compute_image(block, where))]
        else:
            raise FormatError(where, f"unknown content block type {kind!r}")
        blocks.append(row)
    return blocks


def find_line_blocks(line: dict, where: str) -> tuple[dict, list[dict]]:
    """The message a transcript line carries and its blocks; most lines carry none."""
    line_type = get_required(line, "type", str, where)
    attachment = get_optional(line, "attachment", dict, where) or {}
    attachment_type = get_optional(attachment, "type", str, where)
    if line_type in ("user", "assistant"):
        message = get_required(line, "message", dict, where)
    # Messages sent while Claude works arrive as attachments, not user lines.
    elif line_type == "attachment" and attachment_type == "queued_command":
        message = {"role": "user", "content": get_content(attachment, "prompt", where)}
    elif line_type == "attachment" and attachment_type in HOOK_ATTACHMENTS:
        event = get_required(attachment, "hookEvent", str, where)
        content = attachment.get("content")
        # Plain output is a string, additionalContext a list of strings.
        if isinstance(content, list) and all(isinstance(part, str) for part in content):
            content = "\n".join(content)
        elif content is not None and not isinstance(content, str):
            raise FormatError(where, "hook 'content' is neither a str nor a list of str")
        if not content or (attachment_type == "hook_success" and event not in CONTEXT_HOOK_EVENTS):
            return {}, []
        return {}, [{"role": "user", "kind": "hook_output", "tool_name": event, "text": content}]
    elif line_type == "system" and get_optional(line, "subtype", str, where) == "away_summary":
        recap = get_required(line, "content", str, where)
        return {}, [{"role": "assistant", "kind": "recap", "text": recap}]
    else:
        return {}, []
    return message, compute_blocks(message, where)


def compute_origin(line: dict, where: str) -> str | None:
    """Who sent a user line's text; None for Claude Code's own (interrupts, `!` commands)."""
    if get_optional(line, "isCompactSummary", bool, where):
        return "compact-summary"
    if get_optional(line, "isMeta", bool, where):
        return "meta"
    attachment = get_optional(line, "attachment", dict, where) or {}
    if get_optional(attachment, "type", str, where) == "queued_command":
        return compute_queued_origin(attachment, where)
    # Claude Code once wrote `origin`, now `turnOrigin`, and for a while both: they must agree.
    origin = get_variant(get_optional(line, "origin", dict, where) or {}, "kind", ORIGINS, where)
    turn = get_variant(line, "turnOrigin", TURN_ORIGINS, where)
    if origin and turn and origin != turn:
        raise FormatError(where, f"'origin' says {origin!r} but 'turnOrigin' says {turn!r}")
    if origin or turn:
        return origin or turn
    # Older headless `claude -p` prompts carry neither.
    if get_optional(line, "entrypoint", str, where) == "sdk-cli":
        return "human"
    return None


def compute_queued_origin(attachment: dict, where: str) -> str:
    """Who sent a message queued while Claude worked: every one has a sender."""
    if origin := get_variant(get_optional(attachment, "origin", dict, where) or {}, "kind",
                             ORIGINS, where):
        return origin
    mode = get_variant(attachment, "commandMode", COMMAND_MODES, where)
    if mode == "task-notification":
        return mode
    if get_optional(attachment, "humanTurn", bool, where):
        return "human"
    raise FormatError(where, "a queued message names no sender")


def compute_context_tokens(message: dict, where: str) -> int | None:
    usage = get_optional(message, "usage", dict, where)
    if not usage:
        return None
    return sum(get_optional(usage, k, int, where) or 0 for k in CONTEXT_USAGE_KEYS)


def put_line(db: sqlite3.Connection, line: dict, session_id: str | None, where: str) -> None:
    line_type = get_required(line, "type", str, where)
    if line_type in TITLE_KINDS:
        put_title(db, TITLE_KINDS[line_type], line, where)
        return
    message, blocks = find_line_blocks(line, where)
    if not blocks:
        return
    line_uuid = get_required(line, "uuid", str, where)
    fields = {
        "agent_id": get_optional(line, "agentId", str, where),
        "ts": get_required(line, "timestamp", str, where),
        "model": get_optional(message, "model", str, where),
        "context_tokens": compute_context_tokens(message, where),
        "cwd": get_optional(line, "cwd", str, where),
        "git_branch": get_optional(line, "gitBranch", str, where),
    }
    # An assistant reply is split over one line per block; they share message.id.
    message_key = get_optional(message, "id", str, where) or line_uuid
    message_id = compute_global_id(f"message:{message_key}")
    if usage := get_optional(message, "usage", dict, where):
        put_usage(db, message_id, session_id, fields, usage, where)
    user_text = [block["role"] == "user" and block["kind"] in ("text", "image") for block in blocks]
    origin = compute_origin(line, where) if any(user_text) else None
    for idx, block in enumerate(blocks):
        block_id = compute_block_id(line_uuid, idx, block)
        inserted = db.execute(
            "INSERT INTO blocks(id, message_id, idx, session_id, agent_id,"
            " ts, role, kind, origin, model, context_tokens, cwd, git_branch, tool_name,"
            " tool_use_id, is_error, text)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (id) DO NOTHING",
            (
                block_id, message_id, idx, session_id, fields["agent_id"], fields["ts"],
                block["role"], block["kind"], origin if user_text[idx] else None,
                fields["model"], fields["context_tokens"], fields["cwd"], fields["git_branch"],
                block.get("tool_name"), block.get("tool_use_id"), block.get("is_error"),
                block.get("text"),
            ),
        ).rowcount
        # The same line copied into two transcripts is the same block; anything else is a bug.
        if not inserted:
            (existing,) = db.execute("SELECT text FROM blocks WHERE id = ?", (block_id,)).fetchone()
            if existing != block.get("text"):
                raise RuntimeError(f"{where}: block id {block_id} already holds different text")
            continue
        for image_idx, media_type, data in block.get("images", []):
            db.execute(
                "INSERT INTO images(block_id, idx, media_type, data) VALUES (?, ?, ?, ?)",
                (block_id, image_idx, media_type, data),
            )


def put_usage(
    db: sqlite3.Connection, message_id: int, session_id: str | None, fields: dict, usage: dict,
    where: str,
) -> None:
    cache_writes = get_optional(usage, "cache_creation", dict, where) or {}
    # Older replies only have the total, which was all 5-minute writes then.
    cache_write_5m = get_optional(cache_writes, "ephemeral_5m_input_tokens", int, where)
    if cache_write_5m is None:
        cache_write_5m = get_optional(usage, "cache_creation_input_tokens", int, where) or 0
    db.execute(
        "INSERT INTO usage(message_id, session_id, agent_id, ts, model, input_tokens,"
        " output_tokens, cache_read_tokens, cache_write_5m_tokens, cache_write_1h_tokens)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (message_id) DO UPDATE SET"
        # A streamed reply's counts can grow line by line: the last line has the totals.
        " input_tokens = excluded.input_tokens, output_tokens = excluded.output_tokens,"
        " cache_read_tokens = excluded.cache_read_tokens,"
        " cache_write_5m_tokens = excluded.cache_write_5m_tokens,"
        " cache_write_1h_tokens = excluded.cache_write_1h_tokens",
        (
            message_id, session_id, fields["agent_id"], fields["ts"], fields["model"],
            get_required(usage, "input_tokens", int, where),
            get_required(usage, "output_tokens", int, where),
            get_optional(usage, "cache_read_input_tokens", int, where) or 0, cache_write_5m,
            get_optional(cache_writes, "ephemeral_1h_input_tokens", int, where) or 0,
        ),
    )


def put_title(db: sqlite3.Connection, kind: str, line: dict, where: str) -> None:
    """Claude Code repeats titles on every resume: store only changes."""
    session_id = get_required(line, "sessionId", str, where)
    title = get_required(line, "aiTitle" if kind == "ai" else "customTitle", str, where)
    latest = db.execute(
        "SELECT title FROM titles WHERE session_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (session_id, kind),
    ).fetchone()
    if latest != (title,):
        db.execute(
            "INSERT INTO titles(session_id, kind, title) VALUES (?, ?, ?)", (session_id, kind, title)
        )


def update_file(db: sqlite3.Connection, path: Path) -> int:
    """Ingest the complete lines appended to `path` since the last run. Returns lines added."""
    db.execute("BEGIN IMMEDIATE")
    try:
        added = update_file_in_transaction(db, path)
        db.execute("COMMIT")
        return added
    except BaseException:
        db.execute("ROLLBACK")
        raise


def update_file_in_transaction(db: sqlite3.Connection, path: Path) -> int:
    key = str(path.resolve())
    row = db.execute(
        "SELECT id, session_id, offset, lines FROM files WHERE path = ?", (key,)
    ).fetchone()
    if row is None:
        file_id = db.execute(
            "INSERT INTO files(path, offset, lines) VALUES (?, 0, 0)", (key,)
        ).lastrowid
        file_session, offset, line_no = None, 0, 0
    else:
        file_id, file_session, offset, line_no = row

    with path.open("rb") as f:
        size = f.seek(0, 2)
        if size < offset:
            raise RuntimeError(f"{path} shrank from {offset} to {size} bytes: it was rewritten")
        f.seek(offset)
        data = f.read()
    # A line still being written has no newline yet: leave it for the next run.
    end = data.rfind(b"\n") + 1
    added = 0
    for raw in data[:end].splitlines():
        line_no += 1
        where = f"{path}:{line_no}"
        if not raw.strip():
            continue
        line = json.loads(raw)
        if not isinstance(line, dict):
            raise FormatError(where, "the line is not a JSON object")
        line_session = get_optional(line, "sessionId", str, where)
        file_session = file_session or line_session
        session_id = line_session or file_session
        put_line(db, line, session_id, where)
        added += 1
    db.execute(
        "UPDATE files SET session_id = ?, offset = ?, lines = ? WHERE id = ?",
        (file_session, offset + end, line_no, file_id),
    )
    return added


def repair_origins(db: sqlite3.Connection) -> None:
    """A one-off patch: recompute every user block's origin from the transcripts still on disk."""
    (trigger,) = db.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'blocks_no_update'"
    ).fetchone()
    db.execute("DROP TRIGGER blocks_no_update")
    for path, offset in db.execute("SELECT path, offset FROM files").fetchall():
        if not Path(path).exists():
            continue
        with open(path, "rb") as f:
            data = f.read(offset)
        for line_no, raw in enumerate(data.splitlines(), 1):
            if not raw.strip():
                continue
            where = f"{path}:{line_no}"
            line = json.loads(raw)
            _, blocks = find_line_blocks(line, where)
            user_text = [b["role"] == "user" and b["kind"] in ("text", "image") for b in blocks]
            if not any(user_text):
                continue
            origin = compute_origin(line, where)
            line_uuid = get_required(line, "uuid", str, where)
            for idx, block in enumerate(blocks):
                if user_text[idx]:
                    db.execute(
                        "UPDATE blocks SET origin = ? WHERE id = ? AND origin IS NOT ?",
                        (origin, compute_block_id(line_uuid, idx, block), origin),
                    )
    # Transcripts since deleted: a queued message without a sender was a person's.
    db.execute("UPDATE blocks SET origin = 'human' WHERE origin = 'prompt'")
    db.execute(trigger)


def find_session_files(transcript: Path) -> list[Path]:
    """The session's transcript plus its sub-agents' (`<session>/subagents/*.jsonl`)."""
    subagents = transcript.with_suffix("") / "subagents"
    return [transcript, *sorted(subagents.glob("*.jsonl"))]


def run_hook(db_path: Path) -> None:
    hook_input = json.load(sys.stdin)
    transcript = Path(hook_input["transcript_path"])
    # A session that ended before its first message never wrote a transcript.
    if not transcript.exists():
        return
    db = get_db(db_path)
    for path in find_session_files(transcript):
        update_file(db, path)
    # Its problems reach Claude through the SessionStart and PostToolUse hooks instead.
    update_file_memories(db, DEFAULT_PLANS, get_skill_roots(), hook_input.get("session_id"))


def run_sync(db_path: Path, root: Path) -> None:
    db = get_db(db_path)
    paths = sorted(root.rglob("*.jsonl"))
    total = 0
    for i, path in enumerate(paths, 1):
        added = update_file(db, path)
        total += added
        if added:
            print(f"[{i}/{len(paths)}] {added:>7} lines  {path}", file=sys.stderr)
    print(f"{total} new lines from {len(paths)} transcripts into {db_path}", file=sys.stderr)
    sweep = update_file_memories(db, DEFAULT_PLANS, get_skill_roots())
    print(f"{sweep.added} plan and skill memory versions from their files", file=sys.stderr)
    for line in compute_problem_lines(sweep.problems):
        print(line, file=sys.stderr)


# Frontmatter keys Claude Code's auto-memory files use. Only name, description and the
# session are kept: the file's mtime already dates it, and types aren't worth a column.
MEMORY_KEYS = {"name", "description", "metadata", "type", "originSessionId"}
MEMORY_METADATA_KEYS = {"type", "originSessionId", "node_type", "modified"}


def get_mtime(path: Path) -> str:
    """The file's mtime in the transcripts' timestamp format."""
    mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return mtime.strftime("%Y-%m-%dT%H:%M:%S.") + f"{mtime.microsecond // 1000:03d}Z"


def find_memory_files(plans: Path, skill_roots: list[tuple[str, Path]]) -> list[tuple]:
    """(project, path, compute) for each plan and each skill under the (project, root) pairs."""
    files = [(GLOBAL_PROJECT, f, compute_plan_memory) for f in sorted(plans.glob("*.md"))]
    for project, root in skill_roots:
        files += [(project, f, compute_skill_memory) for f in sorted(root.glob("*/SKILL.md"))]
    return files


def get_skill_roots() -> list[tuple[str, Path]]:
    """The user's skills and the checkout's; hooks get the checkout in CLAUDE_PROJECT_DIR."""
    checkout = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd())
    return [(GLOBAL_PROJECT, USER_SKILLS), (find_project(checkout), checkout / ".claude" / "skills")]


# Names start with plan- or skill-: every query shows the name, so a hit says what it is.
def compute_plan_memory(path: Path) -> tuple[str, str, str]:
    """(name, description, body): plan-<file name>, its `# ` heading, and the whole file."""
    body = path.read_text(encoding="utf-8")
    first_line = body.split("\n", 1)[0]
    if not first_line.startswith("# "):
        raise ValueError("a plan must start with a `# ` heading")
    return f"plan-{path.stem}", first_line.removeprefix("# ").strip(), body


def compute_skill_memory(path: Path) -> tuple[str, str, str]:
    """(name, description, body): skill-<its name>, its description, and the text after them."""
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n") or "\n---\n" not in text[3:]:
        raise ValueError("no frontmatter")
    frontmatter, body = text[4:].split("\n---\n", 1)
    fields = yaml.safe_load(frontmatter)
    if not fields.get("name") or not fields.get("description"):
        raise ValueError("the frontmatter lacks a name or description")
    return f"skill-{fields['name']}", fields["description"].strip(), body.strip()


class FileSweep(NamedTuple):
    added: int  # new versions, tombstones included
    problems: list[tuple[Path, str]]  # files that couldn't be copied, and why


def update_file_memories(
    db: sqlite3.Connection, plans: Path, skill_roots: list[tuple[str, Path]],
    session_id: str | None = None,
) -> FileSweep:
    """Sync plans and skills on disk into memories; returns how many versions it added.

    Only files newer than their last copy get read. A bad file is skipped, and stays a problem on
    every sweep until it's fixed. Checkouts of one repo share its skills, so an
    older copy never replaces a newer one. A file gone from a swept folder, or now under another
    name, leaves a tombstone.
    """
    latest = {
        (project, name): (ts, path, description, body)
        for project, name, ts, path, description, body in db.execute(
            "SELECT m.project, m.name, m.ts, m.path, m.description, m.body FROM memories m"
            " JOIN (SELECT max(id) AS id FROM memories GROUP BY project, name) v USING (id)"
        )
    }
    copied = {(project, path): ts for (project, _), (ts, path, _, _) in latest.items() if path}
    names_on_disk: dict[str, str] = {}  # path -> name, for the files read in this sweep
    problems: list[tuple[Path, str]] = []
    added = 0

    def put(ts: str | None, project: str, name: str, path: str, description: str, body: str):
        nonlocal added
        db.execute(
            "INSERT INTO memories(ts, project, name, description, body, path, session_id)"
            " VALUES (coalesce(?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), ?, ?, ?, ?, ?, ?)",
            (ts, project, name, description, body, path, session_id),
        )
        added += 1

    db.execute("BEGIN IMMEDIATE")
    try:
        for project, path, compute in find_memory_files(plans, skill_roots):
            ts = get_mtime(path)
            if ts <= copied.get((project, str(path)), ""):
                continue
            try:
                name, description, body = compute(path)
            except (ValueError, yaml.YAMLError) as error:
                problems.append((path, " ".join(str(error).split())))
                continue
            names_on_disk[str(path)] = name
            previous = latest.get((project, name))
            if previous and previous[1] is None and previous[3]:
                problems.append((path, f"{name!r} is already a memory Claude wrote; rename one"))
                continue
            if previous and (ts <= previous[0] or previous[2:] == (description, body)):
                continue
            try:
                put(ts, project, name, str(path), description, body)
            except sqlite3.IntegrityError as error:
                problems.append((
                    path, f"{error}: name {name!r}, description {len(description)} chars"
                ))
                continue
            latest[(project, name)] = (ts, str(path), description, body)
        swept = {plans, *(root for _, root in skill_roots)}
        for (project, name), (_, path, _, body) in latest.items():
            if not path or not body or not {Path(path).parent, Path(path).parent.parent} & swept:
                continue
            if not Path(path).exists() or names_on_disk.get(path, name) != name:
                put(None, project, name, path, "Forgotten: its file is gone or renamed", "")
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return FileSweep(added, problems)


def compute_memory_file(path: Path) -> dict:
    """The fields of one auto-memory file; raises on anything unexpected."""
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise ValueError("no frontmatter")
    frontmatter, body = text[4:].split("\n---\n", 1)
    fields = yaml.safe_load(frontmatter)
    metadata = fields.get("metadata") or {}
    if unknown := (fields.keys() - MEMORY_KEYS) | (metadata.keys() - MEMORY_METADATA_KEYS):
        raise ValueError(f"{path}: unknown frontmatter keys {sorted(unknown)}")
    return {
        "ts": get_mtime(path),
        "name": fields["name"],
        "description": fields["description"],
        "body": body.strip(),
        "session_id": metadata.get("originSessionId") or fields.get("originSessionId"),
    }


def find_memory_writes(db: sqlite3.Connection) -> dict[str, tuple[int, str]]:
    """Resolved file path -> (block id, session id) of the last Write/Edit call on it."""
    rows = db.execute(
        "SELECT id, session_id, json_extract(text, '$.file_path') FROM blocks"
        " WHERE kind = 'tool_use' AND tool_name IN ('Write', 'Edit')"
        " AND text LIKE '%/memory/%' ORDER BY ts"
    )
    return {str(Path(fp).resolve()): (id_, session) for id_, session, fp in rows if fp}


def compute_memory_versions(files: list[Path], writes: dict[str, tuple[int, str]]) -> list[dict]:
    """One version per change of each name, oldest first. Identical copies of a version (cow
    folders) merge into one, which keeps the Write link of whichever copy has it."""
    memories = sorted((compute_memory_file(f) | {"path": f} for f in files), key=lambda m: m["ts"])
    versions: list[dict] = []
    latest: dict[str, dict] = {}
    for m in memories:
        ref_block, ref_session = writes.get(str(m["path"].resolve()), (None, None))
        previous = latest.get(m["name"])
        if previous and (previous["description"], previous["body"]) == (
            m["description"], m["body"]
        ):
            m = previous
        else:
            m |= {"ref_block": None}
            versions.append(m)
            latest[m["name"]] = m
        if ref_block is not None:
            m |= {"ref_block": ref_block, "session_id": ref_session}
    return versions


def run_import_memories(db_path: Path, project: str, folders: list[Path]) -> None:
    db = get_db(db_path)
    files = [f for folder in folders for f in folder.glob("*.md") if f.name != "MEMORY.md"]
    versions = compute_memory_versions(files, find_memory_writes(db))
    db.execute("BEGIN IMMEDIATE")
    try:
        added = 0
        for m in versions:
            # Rerunning picks up only what changed: files keep changing in sessions still running.
            current = db.execute(
                "SELECT description, body, ts FROM memories WHERE project = ? AND name = ?"
                " ORDER BY id DESC LIMIT 1",
                (project, m["name"]),
            ).fetchone()
            if current and (current[:2] == (m["description"], m["body"]) or current[2] >= m["ts"]):
                continue
            added += 1
            db.execute(
                "INSERT INTO memories(ts, project, name, description, body, session_id,"
                " ref_block) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    m["ts"], project, m["name"], m["description"], m["body"],
                    m["session_id"], m["ref_block"],
                ),
            )
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    print(f"{added} new memory versions from {len(files)} files", file=sys.stderr)


def find_project(cwd: Path) -> str:
    """Memories are shared by every checkout of a repo: the key is its origin URL."""
    # Failing = not a repo, or no origin: then the folder itself is the project.
    remote = subprocess.run(
        ["git", "-C", str(cwd), "remote", "get-url", "origin"],
        check=False, capture_output=True, text=True,
    )
    return remote.stdout.strip() if remote.returncode == 0 else str(cwd.resolve())


def compute_memories_start(
    db: sqlite3.Connection, project: str, problems: list[tuple[Path, str]]
) -> str:
    rows = db.execute(
        "SELECT c.name, c.description, r.uses FROM memory_recency r"
        " JOIN current_memories c USING (project, name) WHERE c.project IN (?, 'global')"
        " ORDER BY r.last_used DESC",
        (project,),
    ).fetchall()
    recent = rows[:START_LIST_LENGTH]
    shown = {name for name, _, _ in recent}
    most_used = sorted(
        (r for r in rows if r[2] > 0 and r[0] not in shown), key=lambda r: -r[2]
    )[:START_LIST_LENGTH]
    lines = [f"Memory project: {project}"]
    if not rows:
        lines.append("No memories yet.")
    for title, part in (("Recently used memories:", recent), ("Most used memories:", most_used)):
        if part:
            lines.append(title)
            lines.extend(f"- {name}: {description}" for name, description, _ in part)
    lines.append(
        f"These are {len(recent) + len(most_used)} of {len(rows)}: search the rest"
        " (CLAUDE.md, Memories)."
    )
    lines.extend(compute_problem_lines(problems))
    text = "\n".join(lines)
    if len(text) > SESSION_START_LIMIT:
        raise RuntimeError(f"memory list is {len(text)} chars, over {SESSION_START_LIMIT}")
    return text


def compute_problem_lines(problems: list[tuple[Path, str]]) -> list[str]:
    if not problems:
        return []
    lines = ["Plan and skill files that couldn't be copied in as memories. Fix these:"]
    lines += [f"- {path}: {problem}" for path, problem in problems[:PROBLEM_LIST_LENGTH]]
    if len(problems) > PROBLEM_LIST_LENGTH:
        lines.append(f"- and {len(problems) - PROBLEM_LIST_LENGTH} more")
    return lines


def run_memories_start(db_path: Path) -> None:
    hook_input = json.load(sys.stdin)
    db = get_db(db_path)
    sweep = update_file_memories(db, DEFAULT_PLANS, get_skill_roots(), hook_input["session_id"])
    project = find_project(Path(hook_input["cwd"]))
    print(compute_memories_start(db, project, sweep.problems))


NOTE_TOOL = {
    "name": "note",
    "description": (
        "Leave a note for your future self: a decision and its why, where you are, what's next,"
        " a surprise. The call itself is the note: it's stored in ~/.claude/sessions.db and"
        " survives compaction and /clear. Returns the note's id; cite it to point back here."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"text": {"type": "string", "description": "The note, in plain words."}},
        "required": ["text"],
    },
}


def compute_note_reply(request: dict) -> dict:
    """The JSON-RPC result for one request of Claude Code's MCP client."""
    method, params = request["method"], request.get("params") or {}
    if method == "initialize":
        return {
            "protocolVersion": params["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "sessions", "version": "1"},
        }
    if method == "tools/list":
        return {"tools": [NOTE_TOOL]}
    if method == "tools/call" and params["name"] == "note":
        # The note's block is the tool call itself, so its id is computable before it's stored.
        tool_use_id = params["_meta"]["claudecode/toolUseId"]
        note_id = compute_global_id(f"tool_use:{tool_use_id}")
        return {"content": [{"type": "text", "text": f"Noted: {note_id}"}]}
    if method == "ping":
        return {}
    raise ValueError(f"unsupported request {method!r}")


def run_note_server() -> None:
    """A stdio MCP server whose only tool, `note`, stores nothing itself."""
    for raw in sys.stdin:
        request = json.loads(raw)
        if "id" not in request:
            continue  # a notification: nothing to answer
        try:
            reply = {"result": compute_note_reply(request)}
        except (KeyError, ValueError) as error:
            reply = {"error": {"code": -32601, "message": f"{type(error).__name__}: {error}"}}
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}), flush=True)


def update_context_reminders(
    db: sqlite3.Connection, session_id: str, agent_id: str | None, window: int
) -> str | None:
    """A nudge to leave a note, once per quarter of the window the newest reply has passed.

    It judges the newest reply in the DB, not the hook's own: Claude Code can write that one late.
    """
    db.execute("BEGIN IMMEDIATE")  # parallel tool calls run their hooks at the same time
    try:
        reminder = compute_context_reminder(db, session_id, agent_id, window)
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return reminder


def compute_context_reminder(
    db: sqlite3.Connection, session_id: str, agent_id: str | None, window: int
) -> str | None:
    newest = db.execute(
        "SELECT ts, context_tokens FROM blocks WHERE session_id = ? AND agent_id IS ?"
        " AND context_tokens IS NOT NULL ORDER BY ts DESC LIMIT 1",
        (session_id, agent_id),
    ).fetchone()
    if newest is None:
        return None
    ts, tokens = newest
    quarter = min(3, tokens * 4 // window)
    if quarter == 0:
        return None
    # Since the context was last below this quarter: a clear or compaction starts it over.
    (below,) = db.execute(
        "SELECT coalesce(max(ts), '') FROM blocks WHERE session_id = ? AND agent_id IS ?"
        " AND context_tokens < ?",
        (session_id, agent_id, window * quarter / 4),
    ).fetchone()
    reminded = db.execute(
        "SELECT 1 FROM context_reminders WHERE session_id = ? AND agent_id IS ? AND ts > ?"
        " AND quarter >= ?",
        (session_id, agent_id, below, quarter),
    ).fetchone()
    if reminded:
        return None
    db.execute(
        "INSERT INTO context_reminders(session_id, agent_id, ts, quarter) VALUES (?, ?, ?, ?)",
        (session_id, agent_id, ts, quarter),
    )
    return (
        "# Context management reminder\n\n"
        f"Your context is past {quarter}/4 of its {window:,}-token window. This is a routine"
        " reminder to manage your external context in Memories, Notes and Tasks.\n"
        "After compaction, you will need these references to continue seamlessly.\n\n"
        "For example, write down:\n"
        "- Summaries of what you've been working on.\n"
        "- The decisions so far and their sources.\n"
        "- References to important user messages and existing memories.\n"
        "- Groom your TaskList for missing or stale tasks.\n\n"
        "NOTE: this session will continue as long as needed to let you finish your tasks."
        ' Do not "wrap up".'
    )


def run_context_reminder(db_path: Path) -> None:
    hook_input = json.load(sys.stdin)
    session_id = hook_input["session_id"]
    db = get_db(db_path)
    for path in find_session_files(Path(hook_input["transcript_path"])):
        update_file(db, path)
    sweep = update_file_memories(db, DEFAULT_PLANS, get_skill_roots(), session_id)
    # Only files changed during this session: likely its own, and older ones show at its start.
    (started,) = db.execute(
        "SELECT coalesce(min(ts), '') FROM blocks WHERE session_id = ?", (session_id,)
    ).fetchone()
    problems = [(path, p) for path, p in sweep.problems if get_mtime(path) >= started]
    context = compute_problem_lines(problems)
    # Claude Code compacts at this size; without it there is no window to measure against.
    if window := os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"):
        reminder = update_context_reminders(db, session_id, hook_input.get("agent_id"), int(window))
        context += [reminder] if reminder else []
    if context:
        output = {"hookEventName": "PostToolUse", "additionalContext": "\n".join(context)}
        print(json.dumps({"hookSpecificOutput": output}))


def find_skill_problems(skills: Path) -> list[tuple[Path, str]]:
    """What would stop the hook from copying these skills in, checked against a scratch DB."""
    db = get_db(Path(":memory:"))
    return update_file_memories(db, skills / "no-plans", [("check", skills)]).problems


def run_check_skills(skills: Path) -> None:
    problems = find_skill_problems(skills)
    for path, problem in problems:
        print(f"{path}: {problem}")
    if problems:
        sys.exit(1)


def find_folder_checkouts(db: sqlite3.Connection, folder: Path) -> list[str]:
    """Where the sessions whose transcripts live in a ~/.claude/projects folder started."""
    prefix = f"{folder.resolve()}{os.sep}"
    # The first cwd: later ones follow every `cd` inside the session.
    rows = db.execute(
        "SELECT DISTINCT (SELECT b.cwd FROM blocks b WHERE b.session_id = f.session_id"
        "   AND b.cwd IS NOT NULL ORDER BY b.ts LIMIT 1) AS cwd"
        " FROM files f WHERE substr(f.path, 1, length(?)) = ? AND cwd IS NOT NULL ORDER BY cwd",
        (prefix, prefix),
    )
    return [cwd for (cwd,) in rows]


def run_memory_folders(db_path: Path, root: Path) -> None:
    """Print each memory folder with the checkouts its sessions ran in and their remotes."""
    db = get_db(db_path)
    for memory in sorted(root.glob("*/memory")):
        count = sum(1 for f in memory.glob("*.md") if f.name != "MEMORY.md")
        if not count:
            continue
        print(f"{memory}  ({count} memories)")
        for cwd in find_folder_checkouts(db, memory.parent) or ["(no transcripts)"]:
            remote = find_project(Path(cwd)) if Path(cwd).is_dir() else "gone"
            print(f"    {cwd}  ->  {remote}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("hook", help="ingest the session named by hook JSON on stdin")
    sync = commands.add_parser("sync", help="ingest every transcript under a folder")
    sync.add_argument("root", type=Path, nargs="?", default=DEFAULT_ROOT)
    memories = commands.add_parser(
        "import-memories", help="copy auto-memory folders into the memories table"
    )
    memories.add_argument("--project", required=True, help="git remote URL the folders belong to")
    memories.add_argument("folders", type=Path, nargs="+")
    commands.add_parser(
        "memories-start", help="print the project's key memories (SessionStart hook JSON on stdin)"
    )
    folders = commands.add_parser(
        "memory-folders", help="list memory folders with the checkouts and remotes they belong to"
    )
    folders.add_argument("root", type=Path, nargs="?", default=DEFAULT_ROOT)
    commands.add_parser("note-server", help="serve the `note` MCP tool over stdio")
    check = commands.add_parser("check-skills", help="list skills the hook couldn't copy in")
    check.add_argument("skills", type=Path, nargs="?", default=Path(".claude/skills"))
    commands.add_parser(
        "context-reminder", help="nudge Claude to leave a note at 1/4, 1/2, 3/4 of the context"
    )
    args = parser.parse_args()
    if args.command == "note-server":
        run_note_server()
    elif args.command == "check-skills":
        run_check_skills(args.skills)
    elif args.command == "memory-folders":
        run_memory_folders(args.db, args.root)
    elif args.command == "context-reminder":
        run_context_reminder(args.db)
    elif args.command == "hook":
        run_hook(args.db)
    elif args.command == "memories-start":
        run_memories_start(args.db)
    elif args.command == "sync":
        run_sync(args.db, args.root)
    else:
        run_import_memories(args.db, args.project, args.folders)


if __name__ == "__main__":
    main()
