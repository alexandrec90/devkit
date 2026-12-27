"""Tests for scripts/closed_sessions.py: what counts as "open when you last closed".

The property worth pinning is the one a browser gets for free and this has to reconstruct:
the group that went away together, not everything that has ever gone away. Every test
of `closed_batch` is one way of getting the ticks in the resume checklist wrong, and a
wrong tick either reopens a session you finished with or loses one you wanted.
"""

import json
from pathlib import Path

import pytest
from support import load_script

cs = load_script("scripts/closed_sessions.py")

FILETIME_SECOND = 10_000_000


def proc_start(epoch: float) -> str:
    """`procStart` as the CLI writes it: a FILETIME, as a string."""
    return str(int(epoch * FILETIME_SECOND) + cs.win_process_table.EPOCH_AS_FILETIME)


def write_entry(
    directory: Path,
    pid: int,
    session_id: str,
    *,
    started: float = 1000.0,
    kind: str = "interactive",
    entrypoint: str = "cli",
) -> None:
    """One registry file, shaped like `~/.claude/sessions/<pid>.json`."""
    directory.mkdir(parents=True, exist_ok=True)
    entry = {
        "pid": pid,
        "sessionId": session_id,
        "procStart": proc_start(started),
        "kind": kind,
        "entrypoint": entrypoint,
    }
    (directory / f"{pid}.json").write_text(json.dumps(entry), encoding="utf-8")


# --- the group that closed together -------------------------------------------


def test_a_window_closing_is_every_session_on_its_last_stamp():
    seen = {"a": 1000.0, "b": 1000.0, "c": 1000.0}
    assert cs.closed_batch(seen, []) == {"a", "b", "c"}


def test_a_tab_closed_days_ago_stays_closed():
    """The reason this is a group at all. "Everything no longer running" would reopen
    every session finished this month."""
    seen = {"tuesday": 1000.0, "a": 900_000.0, "b": 900_000.0}
    assert cs.closed_batch(seen, []) == {"a", "b"}


def test_a_second_window_closed_on_the_way_to_a_reboot_is_the_same_close():
    seen = {"first": 1000.0, "second": 1000.0 + cs.CLOSED_TOGETHER}
    assert cs.closed_batch(seen, []) == {"first", "second"}


def test_a_tab_closed_well_before_the_window_is_left_out():
    seen = {"earlier": 1000.0, "a": 1000.0 + cs.CLOSED_TOGETHER + 1}
    assert cs.closed_batch(seen, []) == {"a"}


def test_a_session_still_running_is_not_closed():
    """One window closed while another stays up: the group is only what went away."""
    seen = {"closed": 1000.0, "still-up": 1120.0}
    assert cs.closed_batch(seen, ["still-up"]) == {"closed"}


def test_a_resumed_session_drops_out_on_its_own():
    """Nothing clears the record after a resume, and nothing has to: the session is
    running again, so the next click does not offer to open it a second time."""
    seen = {"a": 1000.0, "b": 1000.0}
    assert cs.closed_batch(seen, ["a", "b"]) == set()


def test_no_record_is_no_group():
    assert cs.closed_batch({}, []) == set()


# --- is this entry's process really up ----------------------------------------


def test_an_entry_is_running_when_its_pid_and_start_time_both_match():
    entry = {"pid": 7, "procStart": proc_start(1000.0)}
    assert cs.is_running(entry, {7: 1000.0})


def test_a_reused_pid_is_not_the_session_that_had_it():
    """The reboot case exactly. A file left behind names a pid some other process now
    holds, and believing it would hide the session from the very list that restores it."""
    entry = {"pid": 7, "procStart": proc_start(1000.0)}
    assert not cs.is_running(entry, {7: 1000.0 + 3600})


def test_a_pid_that_is_gone_is_not_running():
    assert not cs.is_running({"pid": 7, "procStart": proc_start(1.0)}, {8: 1.0})


@pytest.mark.parametrize(
    "entry", [{"pid": 7}, {"pid": 7, "procStart": "not-a-number"}, {"pid": 7, "procStart": None}]
)
def test_an_entry_with_no_usable_start_time_falls_back_on_the_pid(entry):
    assert cs.is_running(entry, {7: 1000.0})


def test_a_process_whose_start_time_is_unknown_falls_back_on_the_pid():
    assert cs.is_running({"pid": 7, "procStart": proc_start(1000.0)}, {7: 0.0})


# --- which sessions are ours to track -----------------------------------------


def test_a_session_typed_into_a_terminal_is_tracked():
    assert cs.is_desk_session({"kind": "interactive", "entrypoint": "cli"})


@pytest.mark.parametrize(
    "entry",
    [
        {"kind": "interactive", "entrypoint": "sdk-cli"},
        {"kind": "background", "entrypoint": "cli"},
        {},
    ],
)
def test_anything_else_is_not(entry):
    assert not cs.is_desk_session(entry)


# --- reading the CLI's registry -----------------------------------------------


def test_the_registry_honours_the_config_home(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert cs.registry_dir() == tmp_path / "sessions"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert cs.registry_dir() == Path.home() / ".claude" / "sessions"
    assert cs.registry_dir("elsewhere") == Path("elsewhere") / "sessions"


def test_a_half_written_or_foreign_registry_file_is_skipped(tmp_path):
    write_entry(tmp_path, 1, "good")
    (tmp_path / "2.json").write_text('{"pid": 2, "sessi', encoding="utf-8")
    (tmp_path / "3.json").write_text("[1, 2]", encoding="utf-8")
    (tmp_path / "4.json").write_text('{"pid": 4}', encoding="utf-8")
    assert [entry["sessionId"] for entry in cs.read_registry(tmp_path)] == ["good"]


def test_a_moved_registry_is_an_empty_one(tmp_path):
    assert cs.read_registry(tmp_path / "absent") == []


def test_running_ids_covers_every_kind_of_session(tmp_path):
    """A server is not tracked for reopening, but opening a second window on it is still
    wrong, so "running" is wider than "tracked"."""
    write_entry(tmp_path, 1, "desk")
    write_entry(tmp_path, 2, "server", entrypoint="sdk-cli")
    write_entry(tmp_path, 3, "dead")
    assert cs.running_ids(tmp_path, {1: 1000.0, 2: 1000.0}) == {"desk", "server"}


def test_running_ids_trusts_the_registry_when_no_table_can_be_read(tmp_path, monkeypatch):
    """Off Windows. Wrongly hiding a row costs a line; wrongly ticking one opens a second
    window on a live session."""
    write_entry(tmp_path, 1, "desk")
    monkeypatch.setattr(cs, "process_starts", lambda: None)
    assert cs.running_ids(tmp_path) == {"desk"}


# --- the record ---------------------------------------------------------------


def test_one_look_stamps_what_is_open_and_keeps_what_is_not():
    assert cs.observed({"old": 5.0}, ["a"], 10.0) == {"old": 5.0, "a": 10.0}


def test_a_look_forgets_what_has_been_gone_for_a_month():
    now = cs.KEEP_SECONDS + 100.0
    assert cs.observed({"ancient": 1.0, "recent": 200.0}, [], now) == {"recent": 200.0}


def test_noting_records_only_running_terminal_sessions(tmp_path):
    registry, ledger = tmp_path / "sessions", tmp_path / "logs" / "open.json"
    write_entry(registry, 1, "desk")
    write_entry(registry, 2, "server", entrypoint="sdk-cli")
    write_entry(registry, 3, "dead")
    count = cs.note_open_sessions(ledger, registry, {1: 1000.0, 2: 1000.0}, now=50.0)
    assert count == 1
    assert cs.load_seen(ledger) == {"desk": 50.0}


def test_two_looks_leave_the_closed_session_on_its_last_stamp(tmp_path):
    """The whole mechanism in one test: nothing observes the close. The session simply
    stops being stamped, while the one still open moves on."""
    registry, ledger = tmp_path / "sessions", tmp_path / "open.json"
    write_entry(registry, 1, "stays")
    write_entry(registry, 2, "closes")
    cs.note_open_sessions(ledger, registry, {1: 1000.0, 2: 1000.0}, now=50.0)
    cs.note_open_sessions(ledger, registry, {1: 1000.0}, now=170.0)
    assert cs.load_seen(ledger) == {"stays": 170.0, "closes": 50.0}


def test_a_look_with_nothing_open_leaves_the_record_alone(tmp_path):
    """The moment after the close, and every poll until the next session starts."""
    registry, ledger = tmp_path / "sessions", tmp_path / "open.json"
    cs.save_seen(ledger, {"a": 50.0})
    assert cs.note_open_sessions(ledger, registry, {}, now=500.0) == 0
    assert cs.load_seen(ledger) == {"a": 50.0}


def test_an_unread_process_table_records_nothing(tmp_path, monkeypatch):
    """Stamping from the registry alone would keep a dead session's stale file fresh, so
    that session could never read as closed."""
    registry, ledger = tmp_path / "sessions", tmp_path / "open.json"
    write_entry(registry, 1, "desk")
    monkeypatch.setattr(cs, "process_starts", lambda: None)
    assert cs.note_open_sessions(ledger, registry) == 0
    assert not ledger.exists()


def test_a_record_that_cannot_be_written_never_reaches_the_message_loop(tmp_path, monkeypatch):
    registry = tmp_path / "sessions"
    write_entry(registry, 1, "desk")

    def refuse(_path, _seen):
        raise OSError("disk full")

    monkeypatch.setattr(cs, "save_seen", refuse)
    assert cs.note_open_sessions(tmp_path / "open.json", registry, {1: 1000.0}) == 0


@pytest.mark.parametrize("text", ["not json", "[1, 2]"])
def test_an_unusable_record_reads_as_none(tmp_path, text):
    path = tmp_path / "open.json"
    path.write_text(text, encoding="utf-8")
    assert cs.load_seen(path) == {}


def test_a_record_drops_a_value_that_is_not_a_time(tmp_path):
    path = tmp_path / "open.json"
    path.write_text('{"a": 1.5, "b": "x", "c": true}', encoding="utf-8")
    assert cs.load_seen(path) == {"a": 1.5}


def test_a_missing_record_reads_as_none(tmp_path):
    assert cs.load_seen(tmp_path / "absent.json") == {}


def test_the_record_is_replaced_whole_and_leaves_no_partial_behind(tmp_path):
    path = tmp_path / "deep" / "open.json"
    cs.save_seen(path, {"a": 1.0})
    assert cs.load_seen(path) == {"a": 1.0}
    assert [item.name for item in path.parent.iterdir()] == ["open.json"]


def test_the_process_table_comes_back_keyed_by_pid(monkeypatch):
    row = cs.win_process_table.Row(7, 1, "claude.exe", created=1000.0)
    monkeypatch.setattr(cs.win_process_table, "read", lambda **_kwargs: ([row], ""))
    assert cs.process_starts() == {7: 1000.0}


def test_no_process_table_is_none_rather_than_empty(monkeypatch):
    """Empty would read as "nothing is running", and that is a claim about the machine."""
    monkeypatch.setattr(cs.win_process_table, "read", lambda **_kwargs: (None, "off Windows"))
    assert cs.process_starts() is None
