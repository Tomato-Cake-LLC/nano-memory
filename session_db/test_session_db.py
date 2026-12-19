# Run with: uv run --no-project --with pytest --with pyyaml pytest "$NANO_MEMORY/session_db"
import itertools
import json
import os
import sqlite3
from pathlib import Path

import pytest
from session_db import (
    SCHEMA_VERSION,
    SESSION_START_LIMIT,
    FormatError,
    compute_global_id,
    compute_memories_start,
    compute_note_reply,
    find_folder_checkouts,
    find_skill_problems,
    get_db,
    run_import_memories,
    update_context_reminders,
    update_file,
    update_file_memories,
)

LINE_COUNTER = itertools.count()


def make_line(type_: str, content, **extra) -> bytes:
    line = {
        "type": type_, "sessionId": "s1", "uuid": f"u-{next(LINE_COUNTER)}",
        "timestamp": "2026-12-18T00:00:00.000Z", "cwd": "/repo", "gitBranch": "main", **extra,
    }
    if type_ in ("user", "assistant") and "message" not in extra:
        line["message"] = {"role": type_, "content": content}
    return json.dumps(line).encode() + b"\n"


@pytest.fixture
def db(tmp_path: Path) -> sqlite3.Connection:
    return get_db(tmp_path / "sessions.db")


def test_ingests_blocks_and_searches_tool_results(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(
        make_line("user", "turn the deck lights on")
        + make_line("assistant", [
            {"type": "thinking", "thinking": "need the switch", "signature": "x"},
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ha lights"}},
        ])
        + make_line("user", [{"type": "tool_result", "tool_use_id": "t1", "content": [
            {"type": "text", "text": "switch.deck_lighting is off"},
            {"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": "iVBORw=="}},
        ]}])
        + make_line("file-history-snapshot", None, sessionId=None)
        + json.dumps({"type": "last-prompt", "sessionId": "s1"}).encode() + b"\n"
    )
    assert update_file(db, transcript) == 5
    kinds = [r[0] for r in db.execute("SELECT kind FROM blocks ORDER BY seq")]
    assert kinds == ["text", "thinking", "tool_use", "tool_result"]
    # Lines without a sessionId inherit the file's.
    assert db.execute("SELECT count(*) FROM blocks WHERE session_id = 's1'").fetchone() == (4,)
    assert db.execute("SELECT idx, media_type, data FROM images").fetchall() == [
        (1, "image/png", bytes.fromhex("89504e47"))
    ]
    hit = db.execute(
        "SELECT tool_name, result FROM tool_calls JOIN blocks_fts f ON f.rowid = "
        "(SELECT id FROM blocks WHERE tool_use_id = 't1' AND kind = 'tool_result') "
        "WHERE blocks_fts MATCH 'lighting'"
    ).fetchone()
    assert hit == ("Bash", "switch.deck_lighting is off")


def test_attached_pdfs_are_stored_with_the_images(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(make_line("user", [{"type": "document", "source": {
        "type": "base64", "media_type": "application/pdf", "data": "JVBERg=="}}]))
    assert update_file(db, transcript) == 1
    assert db.execute("SELECT kind, text FROM blocks").fetchall() == [("document", None)]
    assert db.execute("SELECT idx, media_type, data FROM images").fetchall() == [
        (0, "application/pdf", b"%PDF")
    ]


def test_partial_line_waits_and_reruns_add_nothing(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    full = make_line("user", "hello there")
    transcript.write_bytes(make_line("user", "first") + full[:10])
    assert update_file(db, transcript) == 1
    assert update_file(db, transcript) == 0
    with transcript.open("ab") as f:
        f.write(full[10:])
    assert update_file(db, transcript) == 1
    assert update_file(db, transcript) == 0
    rows = db.execute("SELECT text FROM blocks ORDER BY seq")
    assert rows.fetchall() == [("first",), ("hello there",)]


def test_unknown_block_fails_without_moving_the_read_position(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(make_line("user", "ok") + make_line("assistant", [{"type": "hologram"}]))
    with pytest.raises(ValueError, match="hologram"):
        update_file(db, transcript)
    assert db.execute("SELECT count(*) FROM blocks").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM files").fetchone() == (0,)


def test_rewritten_file_is_an_error(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(make_line("user", "a long first message"))
    update_file(db, transcript)
    transcript.write_bytes(b"\n")
    with pytest.raises(RuntimeError, match="shrank"):
        update_file(db, transcript)


def test_history_is_append_only(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(make_line("user", "keep me"))
    update_file(db, transcript)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM blocks")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("UPDATE blocks SET kind = 'x'")


PROJECT = "https://github.com/example/repo.git"


def write_memory(folder: Path, name: str, description: str, body: str, mtime: int) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\nmetadata:\n  type: feedback\n"
        f"  originSessionId: s-file\n---\n\n{body}\n"
    )
    os.utime(path, (mtime, mtime))
    return path


def test_schema_is_created_once(tmp_path):
    path = tmp_path / "sessions.db"
    get_db(path)
    # Rerunning the DDL would fail: a second connection must see the DB as ready.
    assert get_db(path).execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)


def test_import_keeps_newest_skips_copies_and_links_the_write(db, tmp_path):
    main, cow = tmp_path / "main" / "memory", tmp_path / "cow" / "memory"
    write_memory(cow, "rg-dash-r", "rg -r is replace", "old advice", mtime=1000)
    write_memory(main, "rg-dash-r", "rg -r is replace", "use --replace", mtime=2000)
    write_memory(cow, "rg-dash-r-copy", "rg -r is replace", "use --replace", mtime=500)
    copy = write_memory(main, "rg-dash-r-copy", "rg -r is replace", "use --replace", mtime=600)
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(make_line("assistant", [{
        "type": "tool_use", "id": "w1", "name": "Write",
        "input": {"file_path": str(copy), "content": "..."},
    }]))
    update_file(db, transcript)

    run_import_memories(tmp_path / "sessions.db", PROJECT, [cow, main])

    rows = db.execute(
        "SELECT name, body, versions, session_id, ref_block IS NOT NULL FROM current_memories"
        " ORDER BY name"
    ).fetchall()
    assert rows == [
        ("rg-dash-r", "use --replace", 2, "s-file", 0),
        ("rg-dash-r-copy", "use --replace", 1, "s1", 1),
    ]
    hits = db.execute(
        "SELECT c.name FROM memories_fts f JOIN current_memories c ON c.id = f.rowid"
        " WHERE memories_fts MATCH 'replace' ORDER BY rank"
    ).fetchall()
    assert {h[0] for h in hits} == {"rg-dash-r", "rg-dash-r-copy"}
    # A rerun adds only what changed since.
    write_memory(main, "rg-dash-r", "rg -r is replace", "use --replace, always", mtime=3000)
    run_import_memories(tmp_path / "sessions.db", PROJECT, [cow, main])
    versions = db.execute("SELECT name, versions FROM current_memories ORDER BY name").fetchall()
    assert versions == [("rg-dash-r", 3), ("rg-dash-r-copy", 1)]


def test_forgetting_and_recency(db):
    insert = "INSERT INTO memories(ts, project, name, description, body) VALUES (?, ?, ?, ?, ?)"
    db.execute(insert, ("2026-01-01T00:00:00.000Z", PROJECT, "kept", "d", "body"))
    db.execute(insert, ("2026-01-01T00:00:00.000Z", PROJECT, "gone", "d", "body"))
    db.execute(insert, ("2026-01-02T00:00:00.000Z", PROJECT, "gone", "d", ""))
    db.execute(
        "INSERT INTO memory_uses(ts, project, name) VALUES ('2026-03-01T00:00:00.000Z', ?, 'kept')",
        (PROJECT,),
    )
    assert db.execute("SELECT name, last_used, uses FROM memory_recency").fetchall() == [
        ("kept", "2026-03-01T00:00:00.000Z", 1)
    ]
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM memories")


def test_bad_memory_files_fail_the_whole_import(db, tmp_path):
    folder = tmp_path / "memory"
    write_memory(folder, "fine", "ok", "body", mtime=1000)
    (folder / "broken.md").write_text("# no frontmatter\n")
    with pytest.raises(ValueError, match="no frontmatter"):
        run_import_memories(tmp_path / "sessions.db", PROJECT, [folder])
    (folder / "broken.md").write_text("---\nname: Not A Slug\ndescription: d\n---\nbody\n")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        run_import_memories(tmp_path / "sessions.db", PROJECT, [folder])
    assert db.execute("SELECT count(*) FROM memories").fetchone() == (0,)


def test_start_list_shows_recent_then_most_used_within_the_limit(db):
    insert = "INSERT INTO memories(ts, project, name, description, body) VALUES (?, ?, ?, ?, ?)"
    for i in range(40):
        name = f"memory-{i:02d}-" + "x" * 60
        db.execute(insert, (f"2026-01-01T00:00:{i:02d}.000Z", PROJECT, name, "d" * 200, "b"))
    for _ in range(3):
        db.execute(
            "INSERT INTO memory_uses(ts, project, name) VALUES ('2025-01-01', ?, ?)",
            (PROJECT, "memory-00-" + "x" * 60),
        )
    text = compute_memories_start(db, PROJECT, [])
    assert len(text) < SESSION_START_LIMIT
    recent, most_used = text.split("Most used memories:")
    assert "memory-39-" in recent and "memory-24-" not in recent
    assert "memory-00-" in most_used
    assert "These are 16 of 40" in text
    assert compute_memories_start(db, "elsewhere", []).startswith("Memory project: elsewhere")


def test_human_messages_skip_injected_text(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(
        make_line("user", "typed by a human", origin={"kind": "human"})
        + make_line("user", "Base directory for this skill: ...", isMeta=True)
        + make_line("user", "a claude -p prompt", entrypoint="sdk-cli")
        + make_line("user", "an injected reminder", entrypoint="sdk-cli", isMeta=True)
        + make_line("user", "another session's message", origin={"kind": "peer"})
        + make_line("attachment", None, attachment={
            "type": "queued_command", "prompt": "sent mid-turn", "origin": {"kind": "human"}})
    )
    update_file(db, transcript)
    rows = db.execute("SELECT text FROM human_messages").fetchall()
    assert sorted(rows) == [("a claude -p prompt",), ("sent mid-turn",), ("typed by a human",)]


# Claude Code 2.1.352 dropped `origin` from prompts and queued messages.
NEW_FORMAT_LINES = (
    make_line("user", "typed", turnOrigin="human", promptSource="typed")
    + make_line("user", "headless", turnOrigin="sdk", promptSource="sdk", entrypoint="sdk-cli")
    + make_line("user", "[Request interrupted by user]")
    + make_line("attachment", None, attachment={
        "type": "queued_command", "prompt": "queued", "commandMode": "prompt", "humanTurn": True})
)


def test_new_format_prompts_are_human(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(NEW_FORMAT_LINES)
    update_file(db, transcript)
    rows = db.execute("SELECT text, origin FROM blocks ORDER BY ts, id").fetchall()
    assert sorted(rows, key=str) == sorted([
        ("typed", "human"), ("headless", "human"), ("queued", "human"),
        ("[Request interrupted by user]", None),
    ], key=str)


@pytest.mark.parametrize("line, problem", [
    (make_line("user", "hi", turnOrigin="telepathy"), "'turnOrigin' has the unknown value"),
    (make_line("user", "hi", origin={"kind": "human"}, turnOrigin="peer"), "but 'turnOrigin' says"),
    (make_line("user", "hi", timestamp=1766016000), "'timestamp' is a int, not a str"),
    (make_line("user", "hi", isMeta="yes"), "'isMeta' is a str, not a bool"),
    (make_line("attachment", None, attachment={"type": "queued_command", "prompt": "hi"}),
     "a queued message names no sender"),
    (json.dumps({"type": "user", "timestamp": "t", "message": {"role": "user", "content": "hi"}})
     .encode() + b"\n", "'uuid' is missing"),
])
def test_format_changes_fail_without_moving_the_read_position(db, tmp_path, line, problem):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(line)
    with pytest.raises(FormatError, match=problem):
        update_file(db, transcript)
    assert db.execute("SELECT count(*) FROM files").fetchone() == (0,)


def test_unknown_fields_are_ignored(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(make_line("user", "hi", turnOrigin="human", hologramMode=True))
    update_file(db, transcript)
    assert db.execute("SELECT text FROM human_messages").fetchall() == [("hi",)]


def test_a_v2_db_migrates_and_its_origins_are_patched(tmp_path):
    path = tmp_path / "sessions.db"
    db = get_db(path)
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(NEW_FORMAT_LINES)
    update_file(db, transcript)
    # What v2 stored: NULL for new-format prompts, the queue's mode for queued ones.
    db.execute("DROP TRIGGER blocks_no_update")
    db.execute("UPDATE blocks SET origin = NULL WHERE text IN ('typed', 'headless')")
    db.execute("UPDATE blocks SET origin = 'prompt' WHERE text = 'queued'")
    db.execute("CREATE TRIGGER blocks_no_update BEFORE UPDATE ON blocks"
               " BEGIN SELECT RAISE(ABORT, 'blocks are append-only'); END")
    db.execute("PRAGMA user_version = 2")
    db = get_db(path)
    assert sorted(db.execute("SELECT text FROM human_messages").fetchall()) == [
        ("headless",), ("queued",), ("typed",)]
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("UPDATE blocks SET origin = 'peer'")


def test_block_ids_are_global_and_copies_are_stored_once(db, tmp_path):
    reply = {"id": "msg_1", "role": "assistant"}
    lines = (
        make_line("assistant", None, message={**reply, "content": [
            {"type": "thinking", "thinking": "hmm", "signature": "x"}]})
        + make_line("assistant", None, message={**reply, "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Note", "input": {"text": "anchor"}}]})
    )
    (tmp_path / "a.jsonl").write_bytes(lines)
    (tmp_path / "b.jsonl").write_bytes(lines)
    update_file(db, tmp_path / "a.jsonl")
    update_file(db, tmp_path / "b.jsonl")
    rows = db.execute("SELECT id, message_id, kind FROM blocks ORDER BY ts, seq").fetchall()
    assert [r[2] for r in rows] == ["thinking", "tool_use"]
    # Both lines of the reply share its message id; a tool can compute its own block's id.
    assert rows[0][1] == rows[1][1] == compute_global_id("message:msg_1")
    assert rows[1][0] == compute_global_id("tool_use:toolu_1")


def test_a_different_block_with_a_taken_id_fails(db, tmp_path):
    (tmp_path / "a.jsonl").write_bytes(make_line("user", "first", uuid="same"))
    (tmp_path / "b.jsonl").write_bytes(make_line("user", "second", uuid="same"))
    update_file(db, tmp_path / "a.jsonl")
    with pytest.raises(RuntimeError, match="different text"):
        update_file(db, tmp_path / "b.jsonl")


def test_titles_store_changes_and_hooks_only_when_they_reach_the_context(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    hook = {"type": "hook_success", "content": "Memory project: x"}
    transcript.write_bytes(
        make_line("ai-title", None, aiTitle="First")
        + make_line("ai-title", None, aiTitle="First")
        + make_line("custom-title", None, customTitle="Mine")
        + make_line("ai-title", None, aiTitle="Second")
        + make_line("attachment", None, attachment={**hook, "hookEvent": "SessionStart"})
        + make_line("attachment", None, attachment={**hook, "hookEvent": "Stop"})
        + make_line("attachment", None, attachment={
            "type": "hook_additional_context", "hookEvent": "PostToolUse", "content": ["Note!"]})
        + make_line("user", "hello", timestamp="2026-01-01T00:00:00.000Z")
    )
    update_file(db, transcript)
    assert db.execute("SELECT kind, title FROM titles ORDER BY id").fetchall() == [
        ("ai", "First"), ("custom", "Mine"), ("ai", "Second")
    ]
    assert db.execute("SELECT title FROM sessions").fetchall() == [("Mine",)]
    rows = db.execute("SELECT tool_name, text FROM blocks WHERE kind = 'hook_output' ORDER BY seq")
    assert rows.fetchall() == [
        ("SessionStart", "Memory project: x"), ("PostToolUse", "Note!")
    ]


def test_a_note_returns_the_id_its_block_gets(db, tmp_path):
    reply = compute_note_reply({"method": "tools/call", "params": {
        "name": "note", "arguments": {"text": "chose hashes"},
        "_meta": {"claudecode/toolUseId": "toolu_9"}}})
    note_id = int(reply["content"][0]["text"].removeprefix("Noted: "))
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(make_line("assistant", [{
        "type": "tool_use", "id": "toolu_9", "name": "mcp__sessions__note",
        "input": {"text": "chose hashes"}}]))
    update_file(db, transcript)
    assert db.execute("SELECT id, text FROM notes").fetchall() == [(note_id, "chose hashes")]


def test_context_reminder_fires_once_per_quarter_and_again_after_a_clear(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    window = 100_000

    def reply(tokens: int, hook_ran: bool = True) -> str | None:
        """Append a reply of this size, then run the hook as if the reply had a tool call."""
        n = next(LINE_COUNTER)
        with transcript.open("ab") as f:
            f.write(make_line("assistant", None, timestamp=f"2026-01-01T00:{n:05}.000Z",
                message={"id": f"m{n}", "role": "assistant", "usage": {"input_tokens": tokens, "output_tokens": 1},
                         "content": [{"type": "text", "text": "hi"}]}))
        update_file(db, transcript)
        return update_context_reminders(db, "s1", None, window) if hook_ran else None

    assert reply(20_000) is None
    assert "past 1/4 of its" in reply(30_000)
    assert reply(35_000) is None  # already reminded for this quarter
    assert reply(5_000) is None  # a clear
    assert "past 1/4 of its" in reply(30_000)
    # The hook missed this reply, e.g. it ran before Claude Code wrote it.
    reply(80_000, hook_ran=False)
    assert "past 3/4 of its" in reply(81_000)
    assert reply(82_000) is None
    # A sub-agent's context is its own.
    assert update_context_reminders(db, "s1", "a1", window) is None


def test_a_folder_belongs_to_where_its_sessions_started(db, tmp_path):
    folder = tmp_path / "projects" / "-repo"
    folder.mkdir(parents=True)
    (folder / "s1.jsonl").write_bytes(
        make_line("user", "hi", cwd="/repo", timestamp="2026-01-01T00:00:01.000Z")
        + make_line("user", "after cd", cwd="/repo/sub", timestamp="2026-01-01T00:00:02.000Z")
    )
    update_file(db, folder / "s1.jsonl")
    assert find_folder_checkouts(db, folder) == ["/repo"]
    assert find_folder_checkouts(db, tmp_path / "projects" / "-rep") == []


def test_sub_agents_lists_each_with_its_first_prompt(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(
        make_line("user", "the main thread", timestamp="2026-01-01T00:00:01.000Z")
        + make_line("user", "go look", agentId="a1", timestamp="2026-01-01T00:00:02.000Z")
        + make_line("user", "and again", agentId="a1", timestamp="2026-01-01T00:00:03.000Z")
    )
    update_file(db, transcript)
    rows = db.execute("SELECT session_id, agent_id, started, ended, prompt FROM sub_agents")
    assert rows.fetchall() == [
        ("s1", "a1", "2026-01-01T00:00:02.000Z", "2026-01-01T00:00:03.000Z", "go look")
    ]


def write_skill(root: Path, name: str, body: str, mtime: int) -> Path:
    skill = root / name / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(f"---\nname: {name}\ndescription: How to {name}.\n---\n\n{body}\n")
    os.utime(skill, (mtime, mtime))
    return skill


def test_plans_and_skills_become_memories_with_a_version_per_change(db, tmp_path):
    plan = tmp_path / "plans" / "big-idea.md"
    plan.parent.mkdir()
    plan.write_text("# Big idea\nstep one")
    skills = tmp_path / "checkout" / ".claude" / "skills"
    write_skill(skills, "deploy-things", "Run it.", 1_900_000_000)
    assert update_file_memories(db, plan.parent, [(PROJECT, skills)]).added == 2
    assert update_file_memories(db, plan.parent, [(PROJECT, skills)]).added == 0
    # Another checkout of the same repo, edited later: a new version of the same memory.
    other = tmp_path / "other" / ".claude" / "skills"
    write_skill(other, "deploy-things", "Run it twice.", 2_000_000_000)
    assert update_file_memories(db, plan.parent, [(PROJECT, other)]).added == 1
    # The first checkout's older copy doesn't flip it back.
    assert update_file_memories(db, plan.parent, [(PROJECT, skills)]).added == 0
    rows = db.execute(
        "SELECT project, name, description, body, versions FROM current_memories ORDER BY name"
    ).fetchall()
    assert rows == [
        ("global", "plan-big-idea", "Big idea", "# Big idea\nstep one", 1),
        (PROJECT, "skill-deploy-things", "How to deploy-things.", "Run it twice.", 2),
    ]


def test_a_file_cannot_take_over_a_memory_claude_wrote(db, tmp_path):
    insert = "INSERT INTO memories(project, name, description, body) VALUES (?, ?, ?, ?)"
    db.execute(insert, (PROJECT, "skill-deploy-things", "d", "Claude wrote this."))
    skills = tmp_path / "skills"
    skill = write_skill(skills, "deploy-things", "Run it.", 1_900_000_000)
    sweep = update_file_memories(db, tmp_path / "no-plans", [(PROJECT, skills)])
    assert sweep.added == 0
    assert [(path, "already a memory" in problem) for path, problem in sweep.problems] == [
        (skill, True)
    ]
    db.execute(insert, (PROJECT, "skill-deploy-things", "Forgotten", ""))
    assert update_file_memories(db, tmp_path / "no-plans", [(PROJECT, skills)]).added == 1


def test_bad_files_are_skipped_with_their_problems(db, tmp_path):
    skills = tmp_path / "skills"
    bare = skills / "bare" / "SKILL.md"
    bare.parent.mkdir(parents=True)
    bare.write_text("Just text.\n")
    wordy = skills / "wordy" / "SKILL.md"
    wordy.parent.mkdir()
    wordy.write_text(f"---\nname: wordy\ndescription: {'x' * 201}\n---\n\nBody.\n")
    broken = skills / "broken" / "SKILL.md"
    broken.parent.mkdir()
    broken.write_text("---\nname: broken\ndescription: a: b: c\n---\n\nBody.\n")
    write_skill(skills, "fine", "Run it.", 1_900_000_000)
    plans = tmp_path / "plans"
    plans.mkdir()
    (plans / "untitled.md").write_text("no heading\n")
    sweep = update_file_memories(db, plans, [(PROJECT, skills)])
    assert sweep.added == 1
    problems = {path.parent.name if path.name == "SKILL.md" else path.name: problem
                for path, problem in sweep.problems}
    assert sorted(problems) == ["bare", "broken", "untitled.md", "wordy"]
    assert "frontmatter" in problems["bare"]
    assert "description" in problems["wordy"]
    assert "heading" in problems["untitled.md"]
    # A bad file stays a problem on every sweep, until it's fixed.
    assert len(update_file_memories(db, plans, [(PROJECT, skills)]).problems) == 4


def test_start_list_and_tool_hook_show_file_problems(db, tmp_path):
    problem = (tmp_path / "skills" / "wordy" / "SKILL.md", "description is 405 chars")
    text = compute_memories_start(db, PROJECT, [problem])
    assert f"- {problem[0]}: description is 405 chars" in text
    assert "Fix these" in text
    assert "Fix these" not in compute_memories_start(db, PROJECT, [])


def test_file_memories_count_reads_as_uses_not_their_writes(db, tmp_path):
    skills = tmp_path / "skills"
    skill = write_skill(skills, "deploy-things", "Run it.", 1_900_000_000)
    update_file_memories(db, tmp_path / "no-plans", [(PROJECT, skills)])
    assert db.execute("SELECT last_used, uses FROM memory_recency").fetchall() == [("", 0)]
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(b"".join(
        make_line("assistant", [{"type": "tool_use", "id": f"t{i}", "name": name, "input": input_}],
                  timestamp=f"2026-01-01T00:00:0{i}.000Z")
        for i, (name, input_) in enumerate([
            ("Skill", {"skill": "deploy-things"}),
            ("Read", {"file_path": str(skill)}),
        ])
    ))
    update_file(db, transcript)
    assert db.execute("SELECT last_used, uses FROM memory_recency").fetchall() == [
        ("2026-01-01T00:00:01.000Z", 2)
    ]


def test_global_memories_share_every_project_s_start_list(db):
    insert = "INSERT INTO memories(project, name, description, body) VALUES (?, ?, ?, ?)"
    db.execute(insert, ("global", "everywhere", "Shown everywhere", "b"))
    db.execute(insert, ("elsewhere", "not-here", "Shown elsewhere", "b"))
    text = compute_memories_start(db, PROJECT, [])
    assert "everywhere: Shown everywhere" in text and "not-here" not in text


def test_session_outputs_lists_notes_memories_and_plans(db, tmp_path):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(make_line("assistant", [{
        "type": "tool_use", "id": "t1", "name": "mcp__sessions__note",
        "input": {"text": "chose hashes"}}], timestamp="2026-01-01T00:00:01.000Z"))
    update_file(db, transcript)
    plans = tmp_path / "plans"
    plans.mkdir()
    (plans / "big-idea.md").write_text("# Big idea\nstep one")
    os.utime(plans / "big-idea.md", (1_767_225_602, 1_767_225_602))  # 2026-01-01T00:00:02Z
    update_file_memories(db, plans, [], "s1")
    (plans / "their-idea.md").write_text("# Their idea\n")
    update_file_memories(db, plans, [], "s2")
    db.execute(
        "INSERT INTO memories(ts, project, name, description, body, session_id)"
        " VALUES ('2026-01-01T00:00:09.000Z', 'p', 'a-fact', 'A fact', 'Body', 's1')"
    )
    rows = db.execute("SELECT kind, name, text FROM session_outputs WHERE session_id = 's1'"
                      " ORDER BY ts").fetchall()
    assert rows == [
        ("note", None, "chose hashes"),
        ("plan", "plan-big-idea", "Big idea"),
        ("memory", "a-fact", "A fact"),
    ]


def test_deleted_or_renamed_files_leave_tombstones(db, tmp_path):
    plans = tmp_path / "plans"
    plans.mkdir()
    (plans / "big-idea.md").write_text("# Big idea\n")
    skills = tmp_path / "checkout" / ".claude" / "skills"
    write_skill(skills, "deploy-things", "Run it.", 1_900_000_000)
    old_name = write_skill(skills, "old-name", "Keep it.", 1_900_000_000)
    gone_cow = tmp_path / "gone-cow" / ".claude" / "skills"
    write_skill(gone_cow, "cow-only", "Only here.", 1_900_000_000)
    update_file_memories(db, plans, [(PROJECT, skills), (PROJECT, gone_cow)])

    def live() -> list[str]:
        return [n for (n,) in db.execute("SELECT name FROM current_memories ORDER BY name")]

    assert live() == ["plan-big-idea", "skill-cow-only", "skill-deploy-things", "skill-old-name"]
    (plans / "big-idea.md").unlink()
    (skills / "deploy-things" / "SKILL.md").unlink()
    old_name.write_text("---\nname: new-name\ndescription: Renamed.\n---\n\nKeep it.\n")
    os.utime(old_name, (2_000_000_000, 2_000_000_000))
    # The gone cow isn't swept: its skill stays.
    assert update_file_memories(db, plans, [(PROJECT, skills)], "s1").added == 4
    assert live() == ["skill-cow-only", "skill-new-name"]
    tombstones = db.execute(
        "SELECT name, session_id FROM memories WHERE body = '' ORDER BY name").fetchall()
    assert tombstones == [
        ("plan-big-idea", "s1"), ("skill-deploy-things", "s1"), ("skill-old-name", "s1")
    ]
    assert update_file_memories(db, plans, [(PROJECT, skills)], "s1").added == 0
    # Bringing a file back revives it.
    write_skill(skills, "deploy-things", "Run it again.", 2_100_000_000)
    assert update_file_memories(db, plans, [(PROJECT, skills)]).added == 1
    assert "skill-deploy-things" in live()


def test_check_skills_lists_the_problems_the_hook_would_hit(tmp_path):
    skills = tmp_path / "skills"
    write_skill(skills, "fine", "Run it.", 1_900_000_000)
    assert find_skill_problems(skills) == []
    wordy = skills / "wordy" / "SKILL.md"
    wordy.parent.mkdir()
    wordy.write_text(f"---\nname: wordy\ndescription: {'x' * 201}\n---\n\nBody.\n")
    assert [(path, "201 chars" in problem) for path, problem in find_skill_problems(skills)] == [
        (wordy, True)
    ]


def make_recap(text: str) -> bytes:
    # `content` is make_line's own parameter, so a system line is built by hand.
    line = {"type": "system", "subtype": "away_summary", "sessionId": "s1",
            "uuid": f"u-{next(LINE_COUNTER)}", "timestamp": "2026-01-01T00:00:03.000Z",
            "content": text}
    return json.dumps(line).encode() + b"\n"


def test_recaps_and_usage_are_stored(db, tmp_path):
    usage = {"input_tokens": 2, "output_tokens": 360, "cache_read_input_tokens": 1000,
             "cache_creation_input_tokens": 50,
             "cache_creation": {"ephemeral_5m_input_tokens": 20, "ephemeral_1h_input_tokens": 30}}
    reply = {"id": "m1", "role": "assistant", "model": "opus", "usage": usage}
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(
        # One reply split over two lines, each repeating the usage.
        make_line("assistant", None, timestamp="2026-01-01T00:00:01.000Z",
                  message=reply | {"content": [{"type": "text", "text": "hi"}]})
        + make_line("assistant", None, timestamp="2026-01-01T00:00:02.000Z",
                    message=reply | {"content": [{"type": "text", "text": "there"}]})
        + make_recap("You asked me to fix the hook. (disable recaps in /config)")
    )
    update_file(db, transcript)
    assert db.execute("SELECT role, kind, text FROM blocks WHERE kind = 'recap'").fetchall() == [
        ("assistant", "recap", "You asked me to fix the hook. (disable recaps in /config)")
    ]
    assert db.execute(
        "SELECT session_id, model, input_tokens, output_tokens, cache_read_tokens,"
        " cache_write_5m_tokens, cache_write_1h_tokens FROM usage"
    ).fetchall() == [("s1", "opus", 2, 360, 1000, 20, 30)]


def test_a_v1_db_migrates_and_rereads_its_transcripts(tmp_path):
    path = tmp_path / "sessions.db"
    db = get_db(path)
    transcript = tmp_path / "s1.jsonl"
    transcript.write_bytes(make_recap("Recap."))
    # A v1 DB had no usage table, two more line ids, and had read past the recap.
    db.execute("DROP TABLE usage")
    db.execute("ALTER TABLE blocks ADD COLUMN uuid TEXT")
    db.execute("ALTER TABLE blocks ADD COLUMN parent_uuid TEXT")
    db.execute("PRAGMA user_version = 1")
    db.execute(
        "INSERT INTO files(path, session_id, offset, lines) VALUES (?, 's1', ?, 1)",
        (str(transcript), transcript.stat().st_size),
    )
    db = get_db(path)
    assert db.execute("SELECT count(*) FROM usage").fetchone() == (0,)
    update_file(db, transcript)
    assert db.execute("SELECT text FROM blocks").fetchall() == [("Recap.",)]
    columns = {name for (name,) in db.execute("SELECT name FROM pragma_table_info('blocks')")}
    assert not columns & {"uuid", "parent_uuid"}


def test_usage_keeps_the_last_line_of_a_streamed_reply(db, tmp_path):
    def line(output_tokens: int, text: str) -> bytes:
        usage = {"input_tokens": 2, "output_tokens": output_tokens}
        return make_line("assistant", None, agentId="a1", message={
            "id": "m1", "role": "assistant", "model": "opus", "usage": usage,
            "content": [{"type": "text", "text": text}]})

    transcript = tmp_path / "agent-a1.jsonl"
    # Sub-agent transcripts grow the output count on each line of one reply.
    transcript.write_bytes(line(1, "a") + line(1, "b") + line(218, "c"))
    update_file(db, transcript)
    assert db.execute("SELECT output_tokens FROM usage").fetchall() == [(218,)]
