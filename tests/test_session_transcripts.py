"""`scripts/session_transcripts.py`: both CLIs' transcripts, read as one stream of events."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from support import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import session_transcripts as st


def call(command: str, call_id: str) -> dict:
    block = {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": command}}
    return {"type": "assistant", "message": {"content": [block]}}


def write(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_read_new_numbers_lines_as_the_file_has_them_and_skips_an_unfinished_one(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_bytes(b'{"n": 1}\nnot json\n{"n": 3}\n{"n": 4')
    assert st.read_new(path, 0) == st.Chunk(((1, {"n": 1}), (3, {"n": 3})), 27)
    assert st.read_new(path, 9) == st.Chunk(((3, {"n": 3}),), 27)
    assert st.read_new(path, 999).offset == 27, "a file shorter than the cursor is read again"
    assert st.read_new(tmp_path / "gone.jsonl", 5) == st.Chunk((), 5)


def test_a_ledger_evidence_line_is_read_back_as_the_audit_lines_around_it(tmp_path, capsys):
    """0929-6 and 0929-8 each wrote a transcript reader of their own to read a finding's
    `transcript#L<n>`; the module's own `render` had no command line."""
    path = tmp_path / "t.jsonl"
    write(path, [call(f"echo {i}", str(i)) for i in range(1, 101)])
    assert st.main([f"{path}#L50", "--around", "2"]) == 0
    out = capsys.readouterr().out
    assert [line.split()[0] for line in out.splitlines()] == ["L48", "L49", "L50", "L51", "L52"]
    assert st.main([str(path)]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 100, "no #L: the whole session"
    assert st.main([str(tmp_path / "gone.jsonl#L3")]) == 2
    assert "no transcript at" in capsys.readouterr().err
    assert st.window("L1 CALL: a\nL9 CALL: b\nnoise\n", 1, 3) == "L1 CALL: a\n"


def test_an_agent_reports_ranges_and_pairs_of_evidence_are_read_back_whole(tmp_path, capsys):
    """An `agent-report` row's evidence is `<a>#L82-L94; <b>#L62-L67`, and the reader took
    the whole string for one path and answered `no transcript at` it (1011-10)."""
    first, second = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    for path in (first, second):
        write(path, [call(f"echo {i}", str(i)) for i in range(1, 31)])
    assert st.main([f"{first}#L10-L12"]) == 0
    out = capsys.readouterr().out
    assert [line.split()[0] for line in out.splitlines()] == ["L10", "L11", "L12"], "no widening"
    assert st.main([f"{first}#L10-L12; {second}#L20", "--around", "1"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"== {first}" and f"== {second}" in out
    lines = [line.split()[0] for line in out if line.startswith("L")]
    assert lines == [f"L{n}" for n in (9, 10, 11, 12, 13, 19, 20, 21)]
    assert st.main([f"{first}#L10; {tmp_path / 'gone.jsonl'}#L3"]) == 2
    captured = capsys.readouterr()
    assert "L10 " in captured.out and "no transcript at" in captured.err
    assert st.evidence_path(f"{first}#L82-L94") == first
    assert st.read_evidence(f"{tmp_path / 'gone.jsonl'}#L1", None) is None
    assert st.read_evidence(str(first), None) == st.render(first), "no #L: the whole session"


def test_codex_rows_become_the_same_events():
    rows = [
        {"type": "session_meta", "payload": {"cwd": "C:/ws/devkit"}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "fix it"}},
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "c",
                "arguments": json.dumps({"command": ["git", "commit", "--no-verify"]}),
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "c",
                "output": "Exit code: 1\nNo module named x",
            },
        },
    ]
    assert st.cwd_of(rows[0]) == "C:/ws/devkit" and st.cwd_of(rows[1]) == ""
    events = [e for n, row in enumerate(rows, 1) for e in st.codex_events(row, n)]
    assert [e.kind for e in events] == ["user", "call", "result"]
    assert events[1].command == "git commit --no-verify" and events[2].error


def test_an_edits_new_text_and_a_stopped_call_are_kept():
    edit = {
        "type": "tool_use",
        "id": "1",
        "name": "Edit",
        "input": {"file_path": "a.py", "new_string": "import x\n"},
    }
    [called] = st.claude_events({"type": "assistant", "message": {"content": [edit]}}, 4)
    assert (called.kind, called.line, called.path, called.text) == ("call", 4, "a.py", "import x")
    block = {"type": "tool_result", "tool_use_id": "1", "content": "no", "is_error": True}
    row = {
        "type": "user",
        "toolCallEnded": st.STOPPED_DURING_RUN,
        "message": {"content": [block]},
    }
    [ended] = st.claude_events(row, 5)
    assert ended.kind == "result" and ended.error and ended.stopped


def test_read_new_returns_only_complete_new_lines_numbered_on(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text('{"a": 1}\n{"b": 2}\n{"c": ', encoding="utf-8")
    chunk = st.read_new(path, 0)
    assert [n for n, _ in chunk.rows] == [1, 2]
    assert st.read_new(path, chunk.offset).rows == (), "the torn line waits"
    with path.open("a", encoding="utf-8") as handle:
        handle.write('3}\n{"d": 4}\n')
    later = st.read_new(path, chunk.offset)
    assert [(n, row) for n, row in later.rows] == [(3, {"c": 3}), (4, {"d": 4})]
    path.write_text('{"z": 0}\n', encoding="utf-8")
    assert st.read_new(path, later.offset).rows == ((1, {"z": 0}),), "rewritten: from the top"


def test_a_transcript_rewritten_under_the_cursor_is_numbered_by_its_own_lines(tmp_path):
    """e1aaca09's evidence named line 1119 of a transcript whose call was on line 1003:
    Claude Code rewrote it under the cursor (a session relocated into a worktree) without
    shrinking it below the offset, and a running line count went on from the old file.
    A row's number is its line in the file as it is read, whatever came before."""
    path = tmp_path / "t.jsonl"
    path.write_bytes(b'{"a": 1}\n{"b": 2}\n{"c": 3}\n')
    first = st.read_new(path, 0)
    path.write_bytes(b'{"abcdefgh": 1, "i": 2}\n{"c": 3}\n{"d": 4}\n')
    assert first.offset == len(b'{"a": 1}\n{"b": 2}\n{"c": 3}\n')
    later = st.read_new(path, first.offset)
    assert [n for n, _ in later.rows] == [3], "numbered by the file, not the cursor"
    assert later.rows[0][1] == {"d": 4}, "the torn line the offset landed in is skipped"
    numbered = [n for n, _ in st.read_new(path, 0).rows]
    assert numbered == [1, 2, 3] and st.read_new(path, path.stat().st_size).rows == ()


def test_the_reader_finds_both_stores_and_tells_them_apart(tmp_path):
    claude = tmp_path / "claude" / "slug" / "a.jsonl"
    codex = tmp_path / "codex" / "2026" / "09" / "rollout-x.jsonl"
    stray = tmp_path / "codex" / "notes.jsonl"
    for path in (claude, codex, stray):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    assert st.transcripts(tmp_path / "claude", tmp_path / "codex") == [claude, codex]
    assert st.is_codex(codex) and not st.is_codex(claude)
    assert st.transcripts(tmp_path / "none", tmp_path / "none") == []


def test_events_reads_each_format_with_its_own_reader(tmp_path):
    said = {"type": "user", "message": {"content": "hi"}}
    codex_rows = ((1, {"type": "event_msg", "payload": {"type": "user_message", "message": "hi"}}),)
    assert st.events(tmp_path / "a.jsonl", ((1, said),)) == [st.Event("user", 1, "hi")]
    assert st.events(tmp_path / "rollout-a.jsonl", codex_rows) == [st.Event("user", 1, "hi")]


def test_an_api_request_blob_is_not_a_second_call_or_result():
    """Supervision 2026-10-18: Claude Code began writing each message it sends the API
    again as an `api-request-blob` row, content blocks and all. Read as events, devkit
    #655's fixer made 15 calls where it made 10."""
    made = call("ls", "1")
    blob = {"type": "api-request-blob", "message": {"role": "assistant", **made["message"]}}
    events = st.events(Path("s.jsonl"), ((1, made), (2, blob)))
    assert [(e.kind, e.line) for e in events] == [("call", 1)]
