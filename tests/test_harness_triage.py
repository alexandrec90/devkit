"""The read half of the harness-events ledger: open vs resolved, and the grouping.

Every test here writes its own ledger under `tmp_path`. The live one is append-only and
machine-wide, so a test that touched it would both depend on and pollute a file the rest
of the workspace is writing to concurrently.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from support import load_script

triage = load_script("scripts/harness_triage.py")
harness_events = triage.harness_events

STAMP = "2026-08-24T12:00:00+00:00"
# Two stamps for the tests that need one defect recorded *twice*: an id is content-
# addressed, so two byte-identical lines are one record and would not exercise grouping.
_STAMPS = ("2026-08-24T12:00:01+00:00", "2026-08-24T12:00:02+00:00")


def _line(event: str, project: str = "carameli", stamp: str = STAMP, **fields: str) -> str:
    """One ledger line. `stamp` varies where a test needs two *distinct* records of the
    same defect -- byte-identical lines are one record by construction, since the id is
    content-addressed."""
    pairs = "".join(f"\t{k}={v}" for k, v in fields.items())
    return f"{stamp}\tevent={event}\tproject={project}{pairs}"


def _ledger(root, *lines: str):
    """The legacy, unsharded ledger -- every row written before a machine had a name."""
    (root / "logs").mkdir(parents=True, exist_ok=True)
    (root / "logs" / "harness-events.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root


def _shard(root, host: str, *lines: str):
    """One machine's shard. Two of these beside each other is a pooled `logs/`."""
    (root / "logs").mkdir(parents=True, exist_ok=True)
    path = root / "logs" / f"harness-events-{host}.log"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root


# --- parsing ------------------------------------------------------------------


def test_a_line_parses_into_its_fields():
    item = triage.parse_line(_line("agent-report", message="the guard blocked a grep"))
    assert item is not None
    assert item.event == "agent-report"
    assert item.stamp == STAMP
    assert item.detail == "the guard blocked a grep"


def test_a_blank_or_shapeless_line_is_none_rather_than_an_error():
    """The ledger is written by best-effort appenders in several processes, so a torn
    line is expected. One must not stop the read side."""
    assert triage.parse_line("") is None
    assert triage.parse_line("   \n") is None
    assert triage.parse_line("no tabs at all") is None
    assert triage.parse_line(f"{STAMP}\tproject=x") is None  # no event=
    assert triage.parse_line(f"{STAMP}\tevent=") is None


def test_detail_falls_through_to_the_first_field_that_has_substance():
    """`clean` writes "-" for an empty value, so a present-but-empty field is not a
    detail. Reading it as one put "-" in the group heading and hid the real text."""
    item = triage.parse_line(_line("guard-spawn-failed", message="-", detail="port slots"))
    assert item is not None
    assert item.detail == "port slots"


def test_an_event_with_no_detail_field_at_all_still_renders():
    item = triage.parse_line(_line("agent-report"))
    assert item is not None
    assert item.detail == "-"


# --- ids ----------------------------------------------------------------------


def test_the_id_is_content_addressed_not_positional():
    """The reversion check for using a line number.

    The ledger only ever grows, so a positional id is correct until the next append and
    a resolution recorded against one silently comes to name a different event.
    """
    first = _line("agent-report", message="a")
    second = _line("agent-report", message="b")
    assert triage.item_id(first) != triage.item_id(second)
    assert triage.item_id(first) == triage.item_id(first)
    # Same line, different position in the file: same id.
    early = triage.open_items(triage.read_items("\n".join([first, second])))
    late = triage.open_items(triage.read_items("\n".join([second, first])))
    assert {i.id for i in early} == {i.id for i in late}


def test_surrounding_whitespace_does_not_change_an_id():
    assert triage.item_id(_line("agent-report", message="a")) == triage.item_id(
        "  " + _line("agent-report", message="a") + "  \n"
    )


# --- open vs resolved ---------------------------------------------------------


def test_only_the_triage_events_are_open():
    """Routine guard redirects and capped-Bash blocks are forensics, not a backlog."""
    items = triage.read_items(
        "\n".join(
            [
                _line("guard-block", detail="x"),
                _line("capped-bash-block", command="ls"),
                _line("lint-fix-block", detail="F401"),
                _line("guard-route", detail="x"),
                _line("agent-report", message="real"),
            ]
        )
    )
    assert [i.event for i in triage.open_items(items)] == ["agent-report"]


def test_a_resolution_retires_exactly_the_item_it_names():
    report = _line("agent-report", message="one")
    other = _line("guard-spawn-failed", detail="two")
    resolved = _line("triage-resolved", ref=triage.item_id(report), note="fixed in 202")
    items = triage.read_items("\n".join([report, other, resolved]))
    assert [i.detail for i in triage.open_items(items)] == ["two"]


def test_a_pr_target_cannot_read_is_refused_before_anything_is_resolved(capsys):
    """c64300e8: a branch's `/tree/` URL printed "resolved" and named nothing to verify."""
    url = "https://github.com/o/social-scraper/tree/agent/x-1211"
    assert "names no PR or branch" in triage.unreadable_pr(url)
    for fine in ("", "-", "402", "agent/x-1211", "https://github.com/o/r/pull/3"):
        assert triage.unreadable_pr(fine) == "", fine
    assert triage.main(["--resolve", "abc", "--note", "n", "--pr", url]) == 2
    assert "names no PR or branch" in capsys.readouterr().out


def test_target_reads_the_project_and_the_pr_a_resolution_names():
    assert triage.target("#402") == ("devkit", "402")
    assert triage.target("https://github.com/o/carameli/pull/12.") == ("carameli", "12")
    assert triage.target("agent/fix-x-0919") == ("", "agent/fix-x-0919")
    assert triage.target("-") == ("", "")


def test_recent_returns_a_resolution_for_each_fix_still_to_verify():
    """Only a standing resolution naming a PR, from inside the window, is one to check."""
    named = _line("triage-resolved", ref="aaaabbbb", pr="agent/fix-x-0919", note="one")
    unnamed = _line("triage-resolved", ref="ccccdddd", pr="-", note="two")
    items = triage.read_items("\n".join([named, unnamed]))
    now = datetime.fromisoformat(STAMP) + timedelta(hours=1)
    made = triage.resolved_at(items[0])
    expected = triage.Resolution("aaaabbbb", made, "agent/fix-x-0919", "one")
    assert triage.recent(items, now) == [expected]
    assert triage.recent(items, now + timedelta(days=365)) == []


def test_resolved_refs_names_every_ref_and_ignores_the_refless():
    items = triage.read_items(
        "\n".join(
            [
                _line("triage-resolved", ref="aaaabbbb", note="one"),
                _line("triage-resolved", ref="ccccdddd", note="two"),
                _line("triage-resolved", note="no ref at all"),
                _line("agent-report", ref="notaresolution"),
            ]
        )
    )
    assert triage.resolved_refs(items) == {"aaaabbbb", "ccccdddd"}


def test_an_item_built_by_hand_behaves_like_a_parsed_one():
    """`Item` is the shape the rest of the tool passes around, so it has to be usable
    without a ledger line behind it -- a caller constructing one directly gets the same
    id, project and detail rules."""
    raw = _line("agent-report", "devkit--a-box-0824", message="hand built")
    made = triage.Item(
        stamp=STAMP,
        event="agent-report",
        fields={"project": "devkit--a-box-0824", "message": "hand built"},
        raw=raw,
    )
    assert made.id == triage.item_id(raw)
    assert made.project == "devkit"
    assert made.detail == "hand built"
    assert made == triage.parse_line(raw)


def test_a_resolution_naming_nothing_retires_nothing():
    report = _line("agent-report", message="one")
    items = triage.read_items("\n".join([report, _line("triage-resolved", note="oops")]))
    assert len(triage.open_items(items)) == 1


def test_open_items_are_newest_first():
    items = triage.read_items(
        "\n".join([_line("agent-report", message="old"), _line("agent-report", message="new")])
    )
    assert [i.detail for i in triage.open_items(items)] == ["new", "old"]


# --- the project field --------------------------------------------------------


def test_a_box_directory_reads_as_the_project_it_was_cut_from():
    """The ledger is append-only, so months of rows keep naming a box. Normalising on
    read is what lets one recurring defect group instead of splitting per box."""
    item = triage.parse_line(_line("agent-report", "devkit--guard-quoted-redirect-0823", m="x"))
    assert item is not None
    assert item.project == "devkit"


def test_a_plain_project_name_is_left_alone():
    item = triage.parse_line(_line("agent-report", "carameli", message="x"))
    assert item is not None
    assert item.project == "carameli"


# --- grouping -----------------------------------------------------------------


def test_one_defect_recorded_many_times_is_one_group():
    """24 of this machine's first 39 open items were a single spawn race. Listing them
    flat reads as 24 problems, which is how a backlog stops being read."""
    detail = "RegistryError: all 16 port slots are in use (4 pinned checkouts, 12 live boxes)"
    same = [_line("guard-spawn-failed", stamp=s, detail=detail) for s in _STAMPS]
    items = triage.read_items("\n".join(same))
    grouped = triage.groups(triage.open_items(items))
    assert len(grouped) == 1
    assert len(grouped[0][1]) == 2


def test_groups_split_on_project_and_event():
    items = triage.read_items(
        "\n".join(
            [
                _line("agent-report", "carameli", message="same text"),
                _line("agent-report", "devkit", message="same text"),
                _line("guard-spawn-failed", "devkit", detail="same text"),
            ]
        )
    )
    assert len(triage.groups(triage.open_items(items))) == 3


def test_the_signature_ignores_the_tail_of_a_long_detail():
    """Two recurrences of one defect differ in a path or a timestamp near the end. The
    ledger truncates at 300 characters; a signature that used all of it grouped nothing."""
    head = "the guard blocked a grep whose quoted pattern held a redirect operator, and "
    a = _line("agent-report", message=head + "box A")
    b = _line("agent-report", message=head + "box B")
    assert len(triage.groups(triage.open_items(triage.read_items(a + "\n" + b)))) == 1


def test_expand_like_reaches_every_recurrence_and_nothing_else():
    a = _line("agent-report", stamp=_STAMPS[0], message="port slots exhausted")
    b = _line("agent-report", stamp=_STAMPS[1], message="port slots exhausted")
    c = _line("agent-report", message="a different problem entirely")
    items = triage.read_items("\n".join([a, b, c]))
    reached = triage.expand_like([triage.item_id(a)], items)
    assert set(reached) == {triage.item_id(a), triage.item_id(b)}


# --- resolving ----------------------------------------------------------------


def test_resolving_without_a_note_is_refused():
    """The property that makes this debt rather than configuration.

    Ageing out was the silent laundering the window had; a resolution that needs no
    reason would be the same hole with a command in front of it.
    """
    for empty in ("", "   ", "\n"):
        try:
            triage.resolve(["abcd1234"], empty)
        except ValueError:
            continue
        raise AssertionError(f"a note of {empty!r} was accepted")


def test_the_ledger_is_the_machine_wide_one_not_the_cwd(tmp_path, monkeypatch):
    """`ledger_file` resolves `$DEVKIT_DIR` first, for the reason every writer does: run
    from a box, the local `logs/` is a directory nothing has ever appended to, so a tool
    reading it would report an empty backlog rather than the machine's."""
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    assert triage.ledger_file() == tmp_path / "logs" / "harness-events-laptop.log"
    monkeypatch.delenv("DEVKIT_DIR", raising=False)
    assert triage.ledger_file().name == "harness-events-laptop.log"


def test_an_absent_ledger_reads_as_empty_rather_than_raising(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    assert triage.load() == []


def test_resolving_appends_an_event_the_next_read_honours(tmp_path):
    report = _line("agent-report", message="one")
    _ledger(tmp_path, report)
    triage.resolve([triage.item_id(report)], "fixed in PR 202", pr="202", root=tmp_path)
    items = triage.load(tmp_path)
    assert triage.open_items(items) == []
    written = [i for i in items if i.event == triage.RESOLVED_EVENT]
    assert written[0].fields["note"] == "fixed in PR 202"
    assert written[0].fields["pr"] == "202"


def test_the_ledger_is_only_ever_appended_to(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    report = _line("agent-report", message="one")
    _shard(tmp_path, "laptop", report)
    triage.resolve([triage.item_id(report)], "done", root=tmp_path)
    text = (tmp_path / "logs" / "harness-events-laptop.log").read_text(encoding="utf-8")
    assert text.startswith(report)
    assert triage.RESOLVED_EVENT in text


# --- pooling two machines' shards ---------------------------------------------
#
# One ledger per machine was correct while there was one machine. Every test below is a
# regression test for the same defect in the two-machine case: a backlog that is only
# ever half-read, and -- because a resolution is itself an event -- a group retired on
# one machine that stays open on the other forever.


def test_ledger_files_lists_every_shard_load_will_read(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _shard(tmp_path, "desktop", _line("agent-report", message="x"))
    assert [p.name for p in triage.ledger_files()] == [
        "harness-events-desktop.log",
        "harness-events-laptop.log",
    ]


def test_ledger_files_falls_back_to_the_repo_when_there_is_no_seam(tmp_path, monkeypatch):
    """`ledger_file`'s fallback, kept in step: a checkout with no `$DEVKIT_DIR` reads its
    own `logs/` rather than reporting that it has no backlog."""
    monkeypatch.delenv("DEVKIT_DIR", raising=False)
    monkeypatch.setattr(triage.harness_events, "REPO_ROOT", tmp_path / "someproject")
    assert triage.ledger_files() == [triage.REPO_ROOT / harness_events.LEDGER]


def test_load_unions_every_machines_shard(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _shard(tmp_path, "laptop", _line("agent-report", message="from the laptop"))
    _shard(tmp_path, "desktop", _line("agent-report", message="from the desktop"))
    assert {i.detail for i in triage.load()} == {"from the laptop", "from the desktop"}


def test_the_legacy_unsharded_file_is_still_part_of_the_backlog(tmp_path, monkeypatch):
    """Most of the ledger's history predates the split, and it is append-only."""
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _ledger(tmp_path, _line("agent-report", message="written before the split"))
    assert [i.detail for i in triage.load()] == ["written before the split"]


def test_items_are_ordered_by_stamp_not_by_which_shard_they_came_from(tmp_path, monkeypatch):
    """Concatenating shards gives file order, which is chronological within one and
    meaningless across two -- and `open_items` reverses it to mean 'newest first'."""
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _shard(tmp_path, "desktop", _line("agent-report", stamp=_STAMPS[1], message="second"))
    _shard(tmp_path, "laptop", _line("agent-report", stamp=_STAMPS[0], message="first"))
    assert [i.detail for i in triage.load()] == ["first", "second"]
    assert [i.detail for i in triage.open_items(triage.load())] == ["second", "first"]


def test_one_defect_hit_on_two_machines_is_one_group(tmp_path, monkeypatch):
    """The host is deliberately not in the signature: this is one defect, not two."""
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _shard(tmp_path, "laptop", _line("agent-report", stamp=_STAMPS[0], host="laptop", message="x"))
    _shard(
        tmp_path, "desktop", _line("agent-report", stamp=_STAMPS[1], host="desktop", message="x")
    )
    assert len(triage.groups(triage.open_items(triage.load()))) == 1


def test_resolve_like_retires_the_other_machines_copy_too(tmp_path, monkeypatch):
    """The property the whole change exists for. Ids are content-addressed per line, so
    the two machines' rows for one defect have *different* ids and nothing else would
    connect them -- a fix triaged on one machine used to leave the other's row open
    forever, and the next pass there re-verified work that had already shipped."""
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    mine = _line("agent-report", stamp=_STAMPS[0], host="laptop", message="the same block")
    theirs = _line("agent-report", stamp=_STAMPS[1], host="desktop", message="the same block")
    _shard(tmp_path, "laptop", mine)
    _shard(tmp_path, "desktop", theirs)
    assert triage.item_id(mine) != triage.item_id(theirs)

    ids = triage.expand_like([triage.item_id(mine)], triage.load())
    triage.resolve(sorted(set(ids)), "fixed in #300", pr="300", root=tmp_path)
    assert triage.open_items(triage.load()) == []


def test_a_resolution_is_written_only_to_this_machines_shard(tmp_path, monkeypatch):
    """No machine ever writes to another's file -- that is what keeps a pooled directory
    conflict-free for any transport that syncs it."""
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    theirs = _line("agent-report", host="desktop", message="x")
    _shard(tmp_path, "desktop", theirs)
    before = (tmp_path / "logs" / "harness-events-desktop.log").read_text(encoding="utf-8")
    triage.resolve([triage.item_id(theirs)], "fixed here", root=tmp_path)
    after = (tmp_path / "logs" / "harness-events-desktop.log").read_text(encoding="utf-8")
    assert after == before
    mine = (tmp_path / "logs" / "harness-events-laptop.log").read_text(encoding="utf-8")
    assert triage.RESOLVED_EVENT in mine


def test_an_unreadable_shard_does_not_take_the_backlog_down(tmp_path, monkeypatch):
    """A half-synced file is the ordinary state of a directory two machines write into."""
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _shard(tmp_path, "laptop", _line("agent-report", message="readable"))
    (tmp_path / "logs" / "harness-events-desktop.log").mkdir()
    assert [i.detail for i in triage.load()] == ["readable"]


def test_the_rendering_names_the_machines_a_group_was_seen_on(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _shard(tmp_path, "laptop", _line("agent-report", stamp=_STAMPS[0], host="laptop", message="x"))
    _shard(
        tmp_path, "desktop", _line("agent-report", stamp=_STAMPS[1], host="desktop", message="x")
    )
    assert "  host   desktop laptop" in triage.render(triage.open_items(triage.load()))


def test_a_pre_field_row_reports_no_host_rather_than_guessing_one(tmp_path, monkeypatch):
    """The ledger is append-only, so rows written before `host=` existed have none and
    never will. `unknown-host` is honest; naming this machine would be a guess."""
    monkeypatch.setenv("DEVKIT_HOST", "laptop")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _ledger(tmp_path, _line("agent-report", message="written before the split"))
    rendered = triage.render(triage.open_items(triage.load()))
    assert triage.load()[0].host == harness_events.UNKNOWN_HOST
    assert "  host " not in rendered


# --- rendering and the artifact -----------------------------------------------


def test_an_empty_backlog_renders_as_nothing_open():
    assert "nothing open" in triage.render([])


def test_the_rendering_names_an_id_and_the_command_that_retires_it():
    items = triage.open_items(triage.read_items(_line("agent-report", message="the detail")))
    text = triage.render(items)
    assert items[0].id in text
    assert "the detail" in text
    assert "--resolve-like" in text


def test_a_defect_back_after_a_resolution_is_marked_as_a_fix_that_did_not_hold():
    """A missing `.venv` kept coming back: each session provisioned its own tree by hand
    and the group was retired, so every recurrence read as new. A group whose signature
    was resolved before now says so, with what that fix was, so the next one goes to the
    cause instead of repeating the instance."""
    first = _line("session-friction", stamp=_STAMPS[0], detail="No module named pytest")
    fixed = _line(
        "triage-resolved",
        stamp="2026-08-24T13:00:00+00:00",
        ref=triage.item_id(first),
        note="ran uv sync in the tree",
    )
    again = _line(
        "session-friction", stamp="2026-08-25T09:00:00+00:00", detail="No module named pytest"
    )
    history = triage.read_items("\n".join((first, fixed, again)))
    text = triage.render(triage.open_items(history), history)
    assert "  RECURRED after 1 resolution -- last: ran uv sync in the tree" in text
    assert "fix the cause" in text
    assert "RECURRED" not in triage.render(triage.open_items(history)), "no history, no claim"
    fresh = triage.read_items(_line("session-friction", detail="something new"))
    assert "RECURRED" not in triage.render(triage.open_items(fresh), fresh)


def test_a_row_from_a_run_begun_before_the_fix_was_resolved_is_not_a_recurrence():
    """a628005c: a release run began at 20:08, its fix was resolved at 20:29 and merged at
    20:31, and the run failed at 20:48 on the code it started with. The group read
    `RECURRED ... that fix did not hold`, sending a session after a fix nothing refuted."""
    first = _line("scheduled-job-failed", stamp=_STAMPS[0], message="release failed")
    fixed = _line(
        "triage-resolved",
        stamp="2026-08-24T20:29:00+00:00",
        ref=triage.item_id(first),
        note="rate limits are transient",
    )
    late = _line(
        "scheduled-job-failed",
        stamp="2026-08-24T20:48:00+00:00",
        message="release failed",
        started="2026-08-24T20:08:00+00:00",
    )
    history = triage.read_items("\n".join((first, fixed, late)))
    text = triage.render(triage.open_items(history), history)
    assert "  PREDATES the last of 1 resolution -- every open row's run began before" in text
    assert "RECURRED" not in text
    # Begun after the resolution, or with no start to read past the filing time: a
    # recurrence, as before.
    for started in ("2026-08-24T20:40:00+00:00", ""):
        again = _line(
            "scheduled-job-failed",
            stamp="2026-08-24T20:48:00+00:00",
            message="release failed",
            **({"started": started} if started else {}),
        )
        history = triage.read_items("\n".join((first, fixed, again)))
        assert "  RECURRED after 1 resolution" in triage.render(triage.open_items(history), history)


def test_predates_needs_every_row_old_and_every_time_readable():
    fixed = triage.read_items(
        _line("triage-resolved", stamp="2026-08-24T20:29:00+00:00", ref="r", note="n")
    )[0]
    old, new, unreadable = (
        triage.read_items(_line("scheduled-job-failed", stamp=s, message="m"))[0]
        for s in ("2026-08-24T20:00:00+00:00", "2026-08-24T21:00:00+00:00", "garbage")
    )
    assert triage.predates([old], fixed) is True
    assert triage.predates([old, new], fixed) is False
    assert triage.predates([unreadable], fixed) is False
    assert triage.predates([], fixed) is False


def test_a_reopened_row_says_why_and_which_resolution_it_undid():
    """3355a63a read `RECURRED ... last: <an older, unrelated note>`, while what had
    happened was that its own resolution named `agent/fix-harness-ledger-0927`, the fix
    merged as #439 from the name it was carried to, and `fix_verify` reopened it saying
    to resolve again with the PR's number. The session learned that from the raw ledger."""
    first = _line("scheduled-job-failed", stamp=_STAMPS[0], message="job failed")
    ref = triage.item_id(first)
    held = _line(
        "triage-resolved", stamp=_STAMPS[1], ref=ref, pr="agent/x", note="pushed past the gate"
    )
    undone = _line(
        "triage-reopened", stamp="2026-08-24T12:00:03+00:00", ref=ref, note="no PR from agent/x"
    )
    history = triage.read_items("\n".join((first, held, undone)))
    assert triage.reopened(history) == {
        ref: "no PR from agent/x; the resolution it undid (pr=agent/x): pushed past the gate"
    }
    text = triage.render(triage.open_items(history), history)
    assert f"  REOPENED {ref} -- no PR from agent/x; the resolution it undid" in text
    # Resolved again after the reopening: it stands, and nothing is reopened.
    again = _line("triage-resolved", stamp="2026-08-24T12:00:04+00:00", ref=ref, note="#439")
    assert triage.reopened(triage.read_items("\n".join((first, held, undone, again)))) == {}
    # A reopening with no resolution on record still says why.
    bare = triage.read_items("\n".join((first, undone)))
    assert triage.reopened(bare) == {
        ref: "no PR from agent/x; the resolution it undid: none on record"
    }


def test_verdict_lines_prefer_a_fix_in_flight_to_a_recurrence():
    old, a, b = (
        triage.read_items(_line("triage-resolved", stamp=_STAMPS[1], ref=r, pr=p, note=n))[0]
        for r, p, n in (("r0", "6", "old"), ("r1", "7", "a"), ("r2", "-", "b"))
    )
    assert triage.verdict_lines(None, None) == []
    assert triage.verdict_lines("", []) == []
    assert triage.verdict_lines("410", [old])[0].startswith("  PENDING on 410 --")
    assert triage.verdict_lines(None, [a, b]) == [
        "  RECURRED after 2 resolutions -- last: b -- that fix did not hold; "
        "fix the cause so it cannot come back",
        f"    tried  {_STAMPS[1]}  pr=7  refs r1 -- a",
        f"    tried  {_STAMPS[1]}  pr=-  refs r2 -- b",
    ]


def test_a_recurred_group_lists_every_fix_tried_with_its_refs_and_pr():
    """cab2dfdd: a group read `RECURRED after 10 resolutions -- last: ...`, and the
    session sent at it grepped the ledger for the group id to read the other nine. That
    id is a hash of the newest row and is written nowhere, so it matched nothing. Each
    fix tried is listed under the verdict -- once per `--resolve-like`, not once per row
    it wrote -- with the refs a grep does find, the PR and when it was made."""
    one = _line("session-friction", stamp=_STAMPS[0], detail="No module named pytest")
    two = _line("session-friction", stamp=_STAMPS[1], detail="No module named pytest")
    refs = [triage.item_id(one), triage.item_id(two)]
    first = [
        _line("triage-resolved", stamp=f"2026-08-24T13:00:0{n}+00:00", ref=r, pr="11", note="uv")
        for n, r in enumerate(refs)
    ]
    again = _line(
        "session-friction", stamp="2026-08-25T09:00:00+00:00", detail="No module named pytest"
    )
    later = _line(
        "triage-resolved",
        stamp="2026-08-26T09:00:00+00:00",
        ref=triage.item_id(again),
        pr="agent/y",
        note="provision in post-checkout",
        resolved="2026-08-25T23:00:00+00:00",
    )
    back = _line(
        "session-friction", stamp="2026-08-27T09:00:00+00:00", detail="No module named pytest"
    )
    history = triage.read_items("\n".join((one, two, *first, again, later, back)))
    text = triage.render(triage.open_items(history), history)
    assert "  RECURRED after 3 resolutions -- last: provision in post-checkout --" in text
    assert f"    tried  2026-08-24T13:00:00+00:00  pr=11  refs {' '.join(refs)} -- uv" in text
    assert (
        f"    tried  2026-08-25T23:00:00+00:00  pr=agent/y  refs {triage.item_id(again)} "
        "-- provision in post-checkout"
    ) in text, "a re-pointed fix is dated when it was made"
    assert text.index("pr=11") < text.index("pr=agent/y"), "oldest fix first"


def test_a_long_recurrence_lists_the_newest_fixes_and_points_at_the_rest():
    """This ledger's worst group had 13 fixes, one retiring 24 rows: listed whole, the
    verdict outgrew the group it describes."""
    shown, refs = triage.TRIED_SHOWN, triage.REFS_SHOWN
    rows = triage.read_items(
        "\n".join(
            _line(
                "triage-resolved",
                stamp=f"2026-08-{10 + n:02d}T00:00:00+00:00",
                ref=f"f{n}r{k}",
                pr=str(n),
                note=f"fix {n}",
            )
            for n in range(shown + 2)
            for k in range(refs + 1 if n == shown + 1 else 1)
        )
    )
    lines = triage.verdict_lines(None, rows)
    assert lines[1] == (
        "    ...    2 older fix(es) since 2026-08-10T00:00:00+00:00: grep the ledger for ref=f0r0"
    )
    assert len(lines) == 2 + shown
    assert lines[2].startswith("    tried  2026-08-12T00:00:00+00:00  pr=2  refs f2r0 -- fix 2")
    newest = " ".join(f"f{shown + 1}r{k}" for k in range(refs))
    assert lines[-1].endswith(f"refs {newest} +1 more -- fix {shown + 1}")


def test_fixes_tried_is_one_line_per_pr_and_per_note_without_one():
    """`fix_verify` retired 13 rows filed while PR 578 waited once per resolution in
    flight, each with its own note: keyed on the note, one merged PR read as six fixes."""
    stamps = (*_STAMPS, *(f"2026-08-24T12:00:0{n}+00:00" for n in range(3, 7)))
    rows = triage.read_items(
        "\n".join(
            _line("triage-resolved", stamp=stamps[i], ref=ref, pr=pr, note=note)
            for i, (ref, pr, note) in enumerate(
                (
                    ("r0", "578", "the fix"),
                    ("r1", "-", "same"),
                    ("r0", "578", "filed while the fix for [x] was in flight"),
                    ("r2", "578", "filed while the fix for [y] was in flight"),
                    ("r3", "", "same"),
                    ("r4", "", "other"),
                )
            )
        )
    )
    assert triage.fixes_tried(rows) == [
        (stamps[0], "578", ["r0", "r2"], "the fix"),
        (stamps[1], "", ["r1", "r3"], "same"),
        (stamps[5], "", ["r4"], "other"),
    ]
    assert triage.fixes_tried([]) == []


def test_past_fixes_counts_only_resolutions_still_standing():
    """A resolution the pass reopened (its branch never merged) was no fix at all."""
    first = _line("agent-report", stamp=_STAMPS[0], message="m")
    ref = triage.item_id(first)
    held = _line("triage-resolved", stamp=_STAMPS[1], ref=ref, note="fixed the hook")
    undone = _line("triage-reopened", stamp="2026-08-24T12:00:03+00:00", ref=ref, note="no merge")
    signature = triage.read_items(first)[0].signature
    found = triage.past_fixes(triage.read_items(first + "\n" + held))
    assert {sig: [r.fields["note"] for r in rows] for sig, rows in found.items()} == {
        signature: ["fixed the hook"]
    }
    assert triage.past_fixes(triage.read_items("\n".join((first, held, undone)))) == {}
    assert triage.past_fixes([]) == {}


def test_a_group_whose_fix_is_still_in_flight_is_pending_not_recurred():
    """d677ea57: #410 removes the isolation-guard detector, and until it merges the
    detector keeps filing rows -- which read as "RECURRED ... that fix did not hold", so
    each sweep re-proved a group whose fix was one open PR away. A resolution naming a
    PR that has not landed (`fix_verify.in_flight`) makes the group pending instead."""
    first = _line("session-friction", stamp=_STAMPS[0], detail="isolation-guard: x")
    ref = triage.item_id(first)
    held = _line("triage-resolved", stamp=_STAMPS[1], ref=ref, pr="410", note="#410 drops it")
    again = _line(
        "session-friction", stamp="2026-08-25T09:00:00+00:00", detail="isolation-guard: x"
    )
    other = _line("agent-report", stamp=_STAMPS[1], message="unrelated")
    history = triage.read_items("\n".join((first, held, again, other)))
    signature = triage.read_items(again)[0].signature
    assert triage.pending_groups(history, {ref: "410"}) == {signature: "410"}
    assert triage.pending_groups(history, {}) == {}, "landed: a real recurrence"
    text = triage.render(triage.open_items(history), history, {signature: "410"})
    assert "PENDING on 410" in text and "RECURRED" not in text
    # A later resolution that landed outranks an older one still in flight.
    later = _line("triage-resolved", stamp="2026-08-24T12:00:05+00:00", ref=ref, note="n")
    assert triage.pending_groups(triage.read_items("\n".join((first, held, later))), {}) == {}


def _in_flight_workspace(tmp_path, *, cache: bool):
    """A devkit checkout under a workspace whose one group recurred while its fix, a
    branch with no merge on record, is still in flight."""
    now = datetime.now(UTC)

    def stamp(hours: int) -> str:
        return (now - timedelta(hours=hours)).isoformat()

    first = _line("fix-pass-finding", project="devkit", stamp=stamp(5), detail="installer-failed")
    held = _line(
        "triage-resolved", stamp=stamp(4), ref=triage.item_id(first), pr="agent/x", note="n"
    )
    again = _line("fix-pass-finding", project="devkit", stamp=stamp(1), detail="installer-failed")
    devkit = _ledger(tmp_path / "devkit", first, held, again)
    if cache:
        (tmp_path / ".worktrees").mkdir()
        (tmp_path / ".worktrees" / "triage-verified.json").write_text("[]", encoding="utf-8")
    return devkit


def test_the_cli_shows_a_group_the_pass_holds_as_pending_not_open(tmp_path, monkeypatch, capsys):
    """The pass held 06bc9ef3 for its unmerged fix and sent nobody at it, while the CLI
    -- the count the triage skill ends a sweep on -- printed it as RECURRED and open."""
    monkeypatch.setenv("DEVKIT_DIR", str(_in_flight_workspace(tmp_path, cache=True)))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path / "devkit")
    assert triage.main([]) == 0
    out = capsys.readouterr().out
    assert "PENDING on agent/x" in out and "RECURRED" not in out
    assert "0 open, 1 pending an unmerged fix" in out
    artifact = (tmp_path / "devkit" / triage.ARTIFACT).read_text(encoding="utf-8")
    assert "PENDING on agent/x" in artifact
    assert "# open: 0 open, 1 pending an unmerged fix" in artifact


def test_the_cli_claims_nothing_pending_without_the_pass_cache(tmp_path, monkeypatch, capsys):
    """No cache means no settled refs, so a fix that merged would read as pending and
    hide a true recurrence: absent, the CLI says what it said before."""
    monkeypatch.setenv("DEVKIT_DIR", str(_in_flight_workspace(tmp_path, cache=False)))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path / "devkit")
    assert triage.main([]) == 0
    out = capsys.readouterr().out
    assert "RECURRED" in out and "1 open --" in out


def test_the_verified_cache_sits_in_the_workspace_box_root(tmp_path):
    shard = tmp_path / "devkit" / "logs" / "harness-events-host.log"
    assert triage.verified_cache(shard) == tmp_path / ".worktrees" / "triage-verified.json"


def test_in_flight_here_claims_nothing_without_a_cache(tmp_path):
    items = triage.read_items(
        _line("triage-resolved", stamp=datetime.now(UTC).isoformat(), ref="r", pr="12", note="n")
    )
    now = datetime.now(UTC)
    assert triage.in_flight_here(items, tmp_path / "absent.json", now) == {}
    cache = tmp_path / "triage-verified.json"
    cache.write_text("[]", encoding="utf-8")
    assert triage.in_flight_here(items, cache, now) == {"r": "12"}
    cache.write_text('["r"]', encoding="utf-8")
    assert triage.in_flight_here(items, cache, now) == {}, "settled: it merged"


def test_load_settled_reads_a_list_and_nothing_else(tmp_path):
    path = tmp_path / "cache.json"
    assert triage.load_settled(path) == set()
    path.write_text('["a", "b"]', encoding="utf-8")
    assert triage.load_settled(path) == {"a", "b"}
    path.write_text('{"a": 1}', encoding="utf-8")
    assert triage.load_settled(path) == set()
    path.write_text("not json", encoding="utf-8")
    assert triage.load_settled(path) == set()


def test_within_measures_from_the_stamp_and_rejects_a_bad_one():
    now = datetime(2026, 9, 27, tzinfo=UTC)
    day = timedelta(days=1)
    assert triage.within("2026-09-26T12:00:00+00:00", now, day)
    assert not triage.within("2026-09-20T00:00:00+00:00", now, day)
    assert not triage.within("not a stamp", now, day)


def test_the_count_line_splits_pending_from_open():
    a, b = triage.read_items(
        "\n".join((_line("agent-report", message="a"), _line("agent-report", message="b")))
    )
    assert triage.count_line([a, b], {}) == "2 open"
    assert triage.count_line([a, b], {a.signature: "9"}) == "1 open, 1 pending an unmerged fix"
    assert triage.count_line([a, b], {a.signature: "9"}, {a.signature: "reboot"}) == (
        "1 open, 1 awaiting a person"
    ), "a person's step outranks a fix in flight: no merge takes it"


POWER_ON = "power on desktop-x and let it rejoin the tailnet"


def test_a_group_whose_newest_row_names_a_persons_step_awaits_that_person():
    """A PC that is off: no process on the tailnet can switch it on."""
    step = triage.PERSON_STEP
    older = _line(
        "scheduled-job-failed", stamp=_STAMPS[0], message="job failed", cause="error: hung"
    )
    newer = _line(
        "scheduled-job-failed",
        stamp=_STAMPS[1],
        message="job failed",
        cause="error: hung",
        said=f"error: hung -- {step} {POWER_ON}",
    )
    other = _line("agent-report", stamp=_STAMPS[0], message="unrelated")
    items = triage.open_items(triage.read_items("\n".join((older, newer, other))))
    head = next(i for i in items if i.id == triage.item_id(newer))
    assert triage.person_step(head) == POWER_ON
    assert triage.awaiting_person(items) == {head.signature: POWER_ON}
    text = triage.render(items, items)
    block = next(blk for blk in text.split("\n\n") if "job failed" in blk)
    assert triage.awaiting_line(head.id, "reboot") in text.replace(POWER_ON, "reboot")
    assert "AWAITS A PERSON -- power on" in block
    assert f"--resolve-like {head.id}" in block
    assert "AWAITS" not in next(blk for blk in text.split("\n\n") if "unrelated" in blk)
    assert "1 open, 2 awaiting a person" in text
    # Only the newest row speaks for its group: a later failure no person is named for is
    # a fixer's again.
    later = _line(
        "scheduled-job-failed",
        stamp="2026-08-25T00:00:00+00:00",
        message="job failed",
        cause="error: hung",
    )
    assert triage.awaiting_person(triage.open_items(triage.read_items(f"{newer}\n{later}"))) == {}
    # `cause` alone is read when the run's line needed no `said`.
    bare = triage.read_items(_line("scheduled-job-failed", cause=f"x -- {step} start it"))[0]
    assert triage.person_step(bare) == "start it"


def test_an_agent_reports_person_step_is_read_off_its_message():
    """c480340e: an agent report says its step in `message=`, which the triage log prints
    as `detail`."""
    row = _line(
        "agent-report",
        message=f"login refused -- {triage.PERSON_STEP} run `claude auth login` on this machine",
    )
    items = triage.open_items(triage.read_items(row))
    assert triage.person_step(items[0]) == "run `claude auth login` on this machine"
    assert list(triage.awaiting_person(items).values()) == [triage.person_step(items[0])]


@pytest.mark.parametrize(
    "step",
    [
        'from an elevated terminal, run `rmdir /s /q "C:\\Users\\a\\AppData\\Local\\Temp\\x"`',
        "upgrade Git for Windows",
        "restart WslService from an elevated prompt, or reboot",
        "on pc-b, from an elevated terminal, run `python -I -S install-elevated-worker.py --yes`",
        "`[Environment]::SetEnvironmentVariable('DEVKIT_NTFY_TOPIC', '<topic>', 'User')`",
        "Start-Process pwsh -Verb RunAs -Wait -ArgumentList 'winget install Docker.DockerDesktop'",
        "run `claude` in C:\\x once and accept the trust prompt",
        "re-enable it if it should run",
    ],
)
def test_a_step_an_agent_can_take_never_awaits_the_owner(step):
    """2026-12-19: every one of the dashboard's six "your step" rows was of these kinds,
    two of them a fixer handing back the work it was sent to do. Every PC's SSH login is
    an administrator's, so none is the owner's, and the group goes to a fixer."""
    row = _line("fix-pass-finding", detail=f"fixer-blocked: x -- {triage.PERSON_STEP} {step}")
    items = triage.open_items(triage.read_items(row))
    assert triage.person_step(items[0]) == step, "still read: the fixer is told the step"
    assert not triage.person_only(step)
    assert triage.awaiting_person(items) == {}


@pytest.mark.parametrize(
    "step",
    [
        "run `claude auth login` on this machine",
        "run `gh auth login`",
        POWER_ON,
        "settle the GitHub account's Actions billing (Settings > Billing and plans)",
        "make homelab public (check its history holds no secret first) or archive it",
    ],
)
def test_only_a_sign_in_a_powered_off_pc_billing_or_publishing_is_the_owners(step):
    assert triage.person_only(step)


# social-scraper's step for a challenged X account, as its scheduled scrape files it.
X_CHALLENGE = (
    "run `uv run social-scraper login x` in social-scraper and clear what x.com asks "
    "(a captcha or a code)"
)


def test_a_sites_captcha_on_the_owners_account_awaits_the_owner():
    """106238c3: #1141 narrowed `PERSON_ONLY` to `auth login`, and a scrape whose X account
    x.com had challenged went to a fixer, which can answer neither the captcha nor the
    code sent to the owner."""
    said = f"FAILED -- x: challenged: account locked or challenged -- {triage.PERSON_STEP} {X_CHALLENGE}"
    row = _line("scheduled-job-failed", detail="unattended task 'x' failed", said=said)
    items = triage.open_items(triage.read_items(row))
    assert triage.person_only(X_CHALLENGE)
    assert list(triage.awaiting_person(items).values()) == [X_CHALLENGE]


def test_a_peers_step_read_here_says_which_pc_it_is_owed_on():
    """desktop-b9fc8vp's "run `claude auth login` on this machine", read on
    desktop-ml5f3pj, named the wrong PC (fleet audit 2026-12-11)."""
    step = f"{triage.PERSON_STEP} run `claude auth login` on this machine"
    items = triage.read_items(_line("fix-pass-finding", host="desktop-b9fc8vp", detail=step))
    owed = "on desktop-b9fc8vp: run `claude auth login` on this machine"
    assert list(triage.awaiting_person(items, "desktop-ml5f3pj").values()) == [owed]
    mine = "run `claude auth login` on this machine"
    assert list(triage.awaiting_person(items, "desktop-b9fc8vp").values()) == [mine]
    assert list(triage.awaiting_person(items).values()) == [mine]
    named = triage.read_items(
        _line("fix-pass-finding", host="pc-b", detail=f"{triage.PERSON_STEP} power on pc-b")
    )
    assert list(triage.awaiting_person(named, "pc-a").values()) == ["power on pc-b"]


# --- a peer's shard, mirrored over SSH (`ledger_mirror.py`) ------------------------------


def _peer(root, host: str, drains: bool | None, *lines: str):
    """One peer's shard as `ledger_mirror.keep` leaves it under `logs/peers/`."""
    where = root / triage.PEERS_DIR
    where.mkdir(parents=True, exist_ok=True)
    name = f"harness-events-{host}.log"
    (where / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    if drains is not None:
        (where / triage.DRAINS).write_text(f'{{"{name}": {str(drains).lower()}}}', "utf-8")
    return root


def test_a_peer_that_drains_nothing_has_its_rows_read_only_by_a_reader_that_asks(
    tmp_path, monkeypatch
):
    """alex-pc (fixPass off) held 7a4bf8a5 and no PC sent a fixer at it. Its rows are the
    backlog's now -- and never a close step's, which judges a row by this PC's evidence."""
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _shard(tmp_path, "pc-a", _line("agent-report", host="pc-a", message="mine"))
    _peer(tmp_path, "pc-b", False, _line("agent-report", host="pc-b", message="theirs"))
    assert {i.detail for i in triage.load(peers=True)} == {"mine", "theirs"}
    assert {i.detail for i in triage.load()} == {"mine"}


def test_a_peer_that_drains_its_own_ledger_adds_only_its_verdicts(tmp_path, monkeypatch):
    """Two PCs sending at one group is two branches at one defect."""
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _peer(tmp_path, "pc-b", True, _line("agent-report", host="pc-b", message="theirs"))
    assert triage.load(peers=True) == []
    _peer(tmp_path, "pc-c", None, _line("agent-report", host="pc-c", message="unsaid"))
    assert triage.load(peers=True) == [], "a peer that never said is read as draining"


def test_a_group_a_peer_retired_is_retired_here(tmp_path, monkeypatch):
    """A resolution is written to the resolver's own shard, so without its verdicts a
    peer's retirement left this PC's copy open for its own pass to send at again."""
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    mine = _line("agent-report", stamp=_STAMPS[0], host="pc-a", message="x")
    _shard(tmp_path, "pc-a", mine)
    verdict = _line(
        triage.RESOLVED_EVENT, "-", stamp=_STAMPS[1], ref=triage.item_id(mine), note="fixed"
    )
    _peer(tmp_path, "pc-b", True, verdict)
    assert triage.open_items(triage.load()) == []


def test_peer_items_reads_the_peers_dir_beside_the_ledger_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    assert triage.peers_dir(tmp_path) == tmp_path / triage.PEERS_DIR
    assert triage.peer_items(tmp_path, peers=True) == [], "no mirror yet"
    _peer(tmp_path, "pc-b", False, _line("agent-report", host="pc-b", message="x"))
    assert [i.host for i in triage.peer_items(tmp_path, peers=True)] == ["pc-b"]
    assert triage.peer_items(tmp_path) == []


def test_a_silent_peers_row_about_a_project_not_carried_here_is_not_sent_at(tmp_path, monkeypatch):
    """955decdd: desktop-b9fc8vp's stalled productivity-tracker adoption was sent at from
    desktop-ml5f3pj, which has no productivity-tracker checkout to cut a tree from."""
    devkit = tmp_path / "devkit"
    devkit.mkdir()
    (tmp_path / "carameli").mkdir()
    (devkit / "projects.toml").write_text(
        'projects = ["devkit", "carameli", "tracker"]\n', encoding="utf-8"
    )
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    monkeypatch.setenv("DEVKIT_DIR", str(devkit))
    mine = _line("agent-report", project="carameli", host="pc-b", message="carried")
    theirs = _line("agent-report", project="tracker", host="pc-b", message="not carried")
    verdict = _line(triage.RESOLVED_EVENT, "tracker", ref="abc", note="x")
    _peer(devkit, "pc-b", False, mine, theirs, verdict)
    assert triage.not_carried(devkit) == {"tracker"}
    got = triage.peer_items(devkit, peers=True)
    assert {i.detail for i in got if i.event == "agent-report"} == {"carried"}
    assert any(i.event == triage.RESOLVED_EVENT for i in got), "verdicts are kept"


def test_adopted_takes_verdicts_always_and_rows_only_from_a_silent_peer_carried_here():
    row = triage.read_items(_line("agent-report", project="tracker", message="x"))[0]
    verdict = triage.read_items(_line(triage.RESOLVED_EVENT, "tracker", ref="a", note="n"))[0]
    assert triage.adopted(verdict, False, {"tracker"})
    assert triage.adopted(row, True, set())
    assert not triage.adopted(row, False, set())
    assert not triage.adopted(row, True, {"tracker"})


def test_not_carried_keeps_every_row_when_the_registry_is_unreadable(tmp_path):
    assert triage.not_carried(tmp_path) == set()
    (tmp_path / "projects.toml").write_text("projects = [", encoding="utf-8")
    assert triage.not_carried(tmp_path) == set()


def test_rows_read_is_every_shard_with_every_else_the_undrained_with_peers(tmp_path):
    (tmp_path / triage.DRAINS).write_text('{"a.log": false, "b.log": true}', "utf-8")
    shards = [tmp_path / "a.log", tmp_path / "b.log"]
    assert triage.rows_read(tmp_path, shards, peers=False, every=True) == {"a.log", "b.log"}
    assert triage.rows_read(tmp_path, shards, peers=True, every=False) == {"a.log"}
    assert triage.rows_read(tmp_path, shards, peers=False, every=False) == set()


def test_undrained_names_only_the_peers_that_said_they_drain_nothing(tmp_path):
    (tmp_path / triage.DRAINS).write_text('{"a.log": false, "b.log": true}', encoding="utf-8")
    assert triage.undrained(tmp_path) == {"a.log"}
    assert triage.undrained(tmp_path / "missing") == set()


def test_where_owed_leaves_a_step_filed_here_or_unstamped_alone():
    here = triage.read_items(_line("agent-report", host="pc-a", message="x"))
    unstamped = triage.read_items(_line("agent-report", message="x"))
    assert triage.where_owed("reboot", here, "pc-a") == "reboot"
    assert triage.where_owed("reboot", unstamped, "pc-a") == "reboot"
    assert triage.where_owed("reboot", here, "pc-b") == "on pc-a: reboot"


def test_a_pooled_line_and_its_mirror_are_one_item(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    row = _line("agent-report", host="pc-b", message="x")
    _shard(tmp_path, "pc-b", row)
    _peer(tmp_path, "pc-b", False, row)
    assert len(triage.load(peers=True)) == 1


def test_an_unreadable_mirror_reads_as_none(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    _peer(tmp_path, "pc-b", False, _line("agent-report", host="pc-b", message="x"))
    (tmp_path / triage.PEERS_DIR / triage.DRAINS).write_text("[1]", encoding="utf-8")
    (tmp_path / triage.PEERS_DIR / "harness-events-pc-c.log").mkdir()
    assert triage.load(peers=True) == []


def test_a_friction_report_quoting_the_marker_asks_for_no_step():
    """d7296545: baca6a76 reported that nothing names the convention's writer, and read as
    awaiting a person for quoting it."""
    step = triage.PERSON_STEP
    quoted = f'reported: an agent files it as `report.py --message "... {step} <command>"` (docs)'
    row = triage.read_items(_line("session-friction", detail=quoted))[0]
    assert triage.person_step(row) == "" and triage.awaiting_person([row]) == {}
    asked = f'reported: "Access is denied." from `x` -- {step} run it elevated'
    row = triage.read_items(_line("session-friction", detail=asked))[0]
    assert triage.person_step(row) == "run it elevated"
    cut = f"fixer-blocked: the call `schtasks /cha {step} run it elevated"
    row = triage.read_items(_line("fix-pass-finding", detail=cut))[0]
    assert triage.person_step(row) == "run it elevated", "a finding's head may be cut mid-quote"


def test_a_group_reports_its_count_and_every_id(tmp_path):
    a = _line("agent-report", stamp=_STAMPS[0], message="same")
    b = _line("agent-report", stamp=_STAMPS[1], message="same")
    text = triage.render(triage.open_items(triage.read_items(a + "\n" + b)))
    assert "(x2" in text
    assert triage.item_id(a) in text and triage.item_id(b) in text


def test_the_backlog_is_persisted_as_an_artifact(tmp_path):
    """Per the failure-artifact rule: an agent fixes from a file, not from scrollback."""
    written = triage.write_artifact("body\n", root=tmp_path)
    assert written == tmp_path / triage.ARTIFACT
    assert written.read_text(encoding="utf-8") == "body\n"


# --- groups a dispatched session holds -----------------------------------------


def _handed(root, name: str, text: str):
    """A dispatched tree under `root` holding `text` as the backlog the pass handed it."""
    tree = root / ".claude" / "worktrees" / name
    slot = tree / "logs" / "gate" / "devkit-ledger-main"
    slot.mkdir(parents=True)
    (slot / triage.ARTIFACT.name).write_text(text, encoding="utf-8")
    return tree


def test_handed_ids_reads_every_head_and_every_recurrence_off_a_rendered_backlog():
    a = _line("agent-report", stamp=_STAMPS[0], message="same")
    b = _line("agent-report", stamp=_STAMPS[1], message="same")
    c = _line("session-friction", stamp=_STAMPS[0], detail="other")
    text = triage.render(triage.open_items(triage.read_items("\n".join([a, b, c]))))
    assert triage.handed_ids(text) == {triage.item_id(a), triage.item_id(b), triage.item_id(c)}
    assert triage.handed_ids("  detail mentions [abcd1234] in passing\n") == set()


def test_a_group_a_live_session_was_sent_at_is_in_hand_and_says_where(tmp_path):
    """a6c2b36e: a supervisor read the backlog fourteen minutes after the pass sent
    1010-7 at 62606423, saw it open, and fixed it a second time on another branch."""
    a = _line("session-friction", stamp=_STAMPS[0], detail="poll noise")
    b = _line("session-friction", stamp=_STAMPS[1], detail="poll noise")
    other = _line("session-friction", stamp=_STAMPS[0], detail="not handed")
    first = triage.render(triage.open_items(triage.read_items(a)))
    busy = _handed(tmp_path, "fix-harness-ledger-1010-7", first)
    gone = _handed(
        tmp_path,
        "fix-harness-ledger-1010-6",
        triage.render(triage.open_items(triage.read_items(other))),
    )
    held = triage.held_groups(tmp_path, live=lambda tree: tree == busy, own=tmp_path / "x")
    assert held == {triage.item_id(a): busy}, "a quiet tree holds nothing"
    assert gone not in held.values()
    # A later recurrence still reads as the group the session was sent at.
    text = triage.render(triage.open_items(triage.read_items(f"{a}\n{b}\n{other}")), held=held)
    blocks = text.split("\n\n")
    assert f"IN HAND at {busy}" in next(blk for blk in blocks if "poll noise" in blk)
    assert "IN HAND" not in next(blk for blk in blocks if "not handed" in blk)


def test_head_lines_names_the_group_its_newest_row_and_every_id():
    a = _line("agent-report", stamp=_STAMPS[0], message="same", cwd="C:/tree")
    b = _line("agent-report", stamp=_STAMPS[1], message="same", cwd="C:/tree")
    bucket = triage.open_items(triage.read_items(f"{a}\n{b}"))
    lines = triage.head_lines("agent-report  [claude]  carameli", bucket)
    assert lines[0] == (
        f"=== agent-report  [claude]  carameli  [{bucket[0].id}] (x2, since {_STAMPS[0]}) ==="
    )
    assert "  cwd    C:/tree" in lines
    assert lines[-1] == f"  ids    {bucket[0].id} {bucket[1].id}"
    alone = triage.open_items(triage.read_items(_line("agent-report", message="one")))
    assert triage.head_lines("t", alone)[-1] == "  detail one", "one row lists no ids"


def test_the_tree_asking_never_reads_its_own_groups_as_another_sessions(tmp_path):
    a = _line("session-friction", detail="mine")
    tree = _handed(tmp_path, "me", triage.render(triage.open_items(triage.read_items(a))))
    assert triage.held_groups(tmp_path, live=lambda _tree: True, own=tree) == {}
    assert triage.held_groups(tmp_path / "nowhere", live=lambda _tree: True) == {}


def test_the_cli_marks_a_group_in_hand(tmp_path, monkeypatch, capsys):
    a = _line("session-friction", detail="poll noise")
    monkeypatch.setenv("DEVKIT_DIR", str(_ledger(tmp_path, a)))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path / "asker")
    busy = _handed(tmp_path, "busy", triage.render(triage.open_items(triage.read_items(a))))
    monkeypatch.setattr(triage, "at_work", lambda _now: lambda tree: tree == busy)
    assert triage.main([]) == 0
    assert f"IN HAND at {busy}" in capsys.readouterr().out
    assert "IN HAND" in (tmp_path / "asker" / triage.ARTIFACT).read_text(encoding="utf-8")


def test_at_work_is_the_pass_s_own_live_transcript_test(tmp_path, monkeypatch):
    seen = []

    def active(tree, now):
        seen.append((tree, now))
        return tree if tree.name == "live" else None

    import fix_reports

    monkeypatch.setattr(fix_reports, "active_transcript", active)
    now = datetime(2026, 10, 11, tzinfo=UTC)
    live = triage.at_work(now)
    assert live(tmp_path / "live") is True and live(tmp_path / "quiet") is False
    assert seen[0] == (tmp_path / "live", now)


# --- the CLI ------------------------------------------------------------------


def test_main_lists_and_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEVKIT_DIR", str(_ledger(tmp_path, _line("agent-report", message="x"))))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)
    assert triage.main([]) == 0
    assert "1 open" in capsys.readouterr().out


def test_main_refuses_a_resolution_with_no_note(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEVKIT_DIR", str(_ledger(tmp_path, _line("agent-report", message="x"))))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)
    assert triage.main(["--resolve", "abcd1234"]) == 2
    assert "--note" in capsys.readouterr().out


def test_main_resolves_a_whole_group(tmp_path, monkeypatch, capsys):
    a = _line("agent-report", stamp=_STAMPS[0], message="same")
    b = _line("agent-report", stamp=_STAMPS[1], message="same")
    monkeypatch.setenv("DEVKIT_DIR", str(_ledger(tmp_path, a, b)))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)
    assert triage.main(["--resolve-like", triage.item_id(a), "--note", "fixed"]) == 0
    assert "0 open" in capsys.readouterr().out


def test_a_repeated_resolve_flag_adds_its_ids_rather_than_replacing_them(
    tmp_path, monkeypatch, capsys
):
    """A sweep passed `--resolve-like A --resolve-like B ...` and only the last group was
    retired: argparse's default `store` kept the last flag, and nothing said so."""
    a = _line("agent-report", stamp=_STAMPS[0], message="first")
    b = _line("agent-report", stamp=_STAMPS[1], message="second")
    c = _line("agent-report", message="third")
    monkeypatch.setenv("DEVKIT_DIR", str(_ledger(tmp_path, a, b, c)))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)
    argv = ["--resolve-like", triage.item_id(a), "--resolve-like", triage.item_id(b)]
    assert triage.main([*argv, "--resolve", triage.item_id(c), "--note", "fixed"]) == 0
    assert "resolved 3 item(s)" in capsys.readouterr().out


def test_a_resolution_prints_its_lines_and_not_the_backlog(tmp_path, monkeypatch, capsys):
    """4f483cb6: twelve resolutions in one call printed the whole backlog twelve times."""
    a = _line("agent-report", message="fixed one")
    other = _line("agent-report", message="still here")
    monkeypatch.setenv("DEVKIT_DIR", str(_ledger(tmp_path, a, other)))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)
    assert triage.main(["--resolve-like", triage.item_id(a), "--note", "fixed"]) == 0
    out = capsys.readouterr().out
    assert "resolved 1 item(s)" in out and "1 open" in out and "still here" not in out
    assert "still here" in (tmp_path / triage.ARTIFACT).read_text(encoding="utf-8")


def test_a_peers_row_resolves_after_that_peer_starts_draining_its_own(
    tmp_path, monkeypatch, capsys
):
    """4965658f: the pass sent desktop-900mt6f's row while that peer drained nothing; by
    the time the fixer resolved it the peer drained its own, the backlog no longer read
    its rows, and `--resolve-like` answered "no row on the ledger has this id"."""
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)
    _shard(tmp_path, "pc-a", _line("agent-report", host="pc-a", message="mine"))
    theirs = _line("agent-report", host="pc-b", message="theirs")
    _peer(tmp_path, "pc-b", True, theirs)
    assert triage.item_id(theirs) in {i.id for i in triage.load(peers=True, every=True)}
    assert triage.item_id(theirs) not in {i.id for i in triage.load(peers=True)}
    assert triage.main(["--resolve-like", triage.item_id(theirs), "--note", "fixed"]) == 0
    out = capsys.readouterr().out
    assert f"resolved 1 item(s): {triage.item_id(theirs)}" in out
    assert triage.UNKNOWN_ID not in out


def test_main_with_no_ledger_anywhere_still_exits_zero(tmp_path, monkeypatch, capsys):
    """Both roots are pinned, because there are now two ways to find the live ledger.

    `harness_events.ledger_path` falls back to its own checkout when `$DEVKIT_DIR` is
    unset and that checkout is devkit -- which this one is. Pinning only `triage`'s root
    left the *other* module resolving the real machine-wide ledger, so "no ledger
    anywhere" quietly became "the backlog this workstation happens to hold", and the
    test passed or failed on how many reports were open at the time.
    """
    monkeypatch.delenv("DEVKIT_DIR", raising=False)
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(triage.harness_events, "REPO_ROOT", tmp_path)
    assert triage.main([]) == 0
    assert "nothing open" in capsys.readouterr().out


def test_the_stamp_is_never_needed_to_decide_membership():
    """The reversion check for the seven-day window this replaced.

    Membership used to be "is the stamp recent", which made an unanswered report leave
    the backlog on day eight and a fixed one linger for a week. Nothing here reads the
    stamp, so an ancient event is open until someone writes down what fixed it.
    """
    ancient = "1999-01-01T00:00:00+00:00\tevent=agent-report\tproject=x\tmessage=old"
    assert len(triage.open_items(triage.read_items(ancient))) == 1


def test_an_unparseable_stamp_no_longer_drops_a_real_report():
    assert len(triage.open_items(triage.read_items("not a stamp\tevent=agent-report\tx=y"))) == 1


# --- which runtime wrote it ---------------------------------------------------
#
# The ledger records what the harness did to an agent; until `agent=` existed it did not
# record *which* agent, and the two are not interchangeable. The capped-Bash gate is
# deliberately unported to Codex; a PreToolUse response that re-aims a call under Claude
# is dropped under Codex. So a hook reporting an error for one says nothing about the
# other, and grouping them let one fix retire the other's evidence.


def test_a_row_without_the_field_reads_as_unknown_not_as_claude():
    """Every row written before the field existed is on an append-only file forever."""
    item = triage.parse_line(_line("agent-report", message="old"))
    assert item is not None
    assert item.agent == "unknown"


def test_the_recorded_runtime_is_what_is_reported():
    item = triage.parse_line(_line("agent-report", agent="codex", message="m"))
    assert item is not None and item.agent == "codex"


def test_the_same_defect_under_two_runtimes_is_two_groups():
    items = triage.read_items(
        "\n".join(
            (
                _line("agent-report", agent="codex", stamp=_STAMPS[0], message="guard blocked rg"),
                _line("agent-report", agent="claude", stamp=_STAMPS[1], message="guard blocked rg"),
            )
        )
    )
    assert len(triage.groups(triage.open_items(items))) == 2


def test_resolving_a_codex_report_does_not_retire_the_claude_one():
    """The user's case, stated exactly: one runtime's error is not the other's."""
    items = triage.read_items(
        "\n".join(
            (
                _line("agent-report", agent="codex", stamp=_STAMPS[0], message="same words"),
                _line("agent-report", agent="claude", stamp=_STAMPS[1], message="same words"),
            )
        )
    )
    opened = triage.open_items(items)
    codex_id = next(i.id for i in opened if i.agent == "codex")
    assert triage.expand_like([codex_id], items) == [codex_id]


def test_for_agent_filters_and_an_empty_filter_keeps_everything():
    items = triage.read_items(
        "\n".join(
            (
                _line("agent-report", agent="codex", stamp=_STAMPS[0], message="a"),
                _line("agent-report", agent="claude", stamp=_STAMPS[1], message="b"),
                _line("agent-report", stamp=STAMP, message="c"),
            )
        )
    )
    assert len(triage.for_agent(items, "")) == 3
    assert [i.agent for i in triage.for_agent(items, "CODEX ")] == ["codex"]
    assert [i.detail for i in triage.for_agent(items, "unknown")] == ["c"]


def test_the_rendering_names_the_runtime():
    text = triage.render(triage.open_items(triage.read_items(_line("agent-report", agent="codex"))))
    assert "[codex]" in text


def test_the_rendering_carries_the_fields_diagnosis_starts_from():
    """The 0926-8 sweep read four session-friction groups with no `evidence=` shown and
    grepped the raw ledger for the transcript line each one named."""
    rows = [
        _line("session-friction", detail="d", evidence="t.jsonl#L5312"),
        _line("agent-report", detail="e", command="git -C x status", version="abc"),
    ]
    text = triage.render(triage.open_items(triage.read_items("\n".join(rows))))
    assert "  evidence t.jsonl#L5312" in text
    assert "  command git -C x status" in text and "  version abc" in text


def test_the_rendering_names_the_tree_a_report_was_filed_from():
    """Five agent-reports cited `logs/fix-pass-supervise/...` relative to a worktree the
    group never showed, and each cited line cost the sweep a search."""
    row = _line("agent-report", message="m", cwd="C:/w/.claude/worktrees/t", command="logs/x")
    text = triage.render(triage.open_items(triage.read_items(row)))
    assert "  cwd    C:/w/.claude/worktrees/t" in text


def test_the_artifact_is_the_whole_backlog_even_under_a_filter(tmp_path, monkeypatch):
    """A filtered artifact would read as 'this is everything' while hiding a runtime."""
    _ledger(
        tmp_path,
        _line("agent-report", agent="codex", stamp=_STAMPS[0], message="codex one"),
        _line("agent-report", agent="claude", stamp=_STAMPS[1], message="claude one"),
    )
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)
    assert triage.main(["--agent", "codex"]) == 0
    artifact = (tmp_path / triage.ARTIFACT).read_text(encoding="utf-8")
    assert "codex one" in artifact
    assert "claude one" in artifact


def test_a_translation_gap_is_a_triage_event():
    """The adapter records one when Codex would drop a member nobody has classified."""
    assert "codex-translation-gap" in triage.TRIAGE_EVENTS
    items = triage.read_items(_line("codex-translation-gap", agent="codex", detail="novelMember"))
    assert len(triage.open_items(items)) == 1


def test_a_failed_scheduled_job_is_a_triage_event():
    """`log-wrap.py --always` records one. Nobody watches a scheduled job and its
    artifact is overwritten per run, so without this a job can fail every night and the
    only evidence is last night's -- which is how the nightly release failed three times
    before a person hit it by hand."""
    log_wrap = load_script("scripts/log-wrap.py")

    assert log_wrap.FAILED_EVENT in triage.TRIAGE_EVENTS
    items = triage.read_items(
        _line(log_wrap.FAILED_EVENT, message="unattended task 'Devkit: Cut Release' failed")
    )
    assert len(triage.open_items(items)) == 1


def test_a_session_friction_row_is_open_and_resolve_like_reaches_it(tmp_path, monkeypatch):
    """The fix pass files `session-friction` and `fix-pass-finding` rows on this machine's
    ledger. With neither event in `TRIAGE_EVENTS`, main printed "nothing open" over a
    backlog the pass had just sent a session to work, and `--resolve-like` retired
    nothing (`resolved 0 item(s)`) -- ledger groups 027445d7 and 2a88da15, filed twice."""
    first = _line("session-friction", project="devkit", detail="reported: X")
    again = _line("session-friction", project="devkit", detail="reported: X", stamp=_STAMPS[1])
    finding = _line("fix-pass-finding", project="devkit", detail="push keeps failing")
    monkeypatch.setenv("DEVKIT_DIR", str(_ledger(tmp_path, first, again, finding)))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)

    assert len(triage.open_items(triage.load(tmp_path))) == 3
    assert triage.main(["--resolve-like", triage.item_id(first), "--note", "fixed"]) == 0
    assert [i.event for i in triage.open_items(triage.load(tmp_path))] == ["fix-pass-finding"]


def test_foreign_ledger_is_silent_on_this_checkouts_own_ledger(tmp_path):
    assert triage.foreign_ledger(tmp_path, tmp_path) == ""
    assert triage.foreign_ledger(None, tmp_path) == ""


def test_foreign_ledger_names_both_checkouts_and_how_to_read_this_one(tmp_path):
    theirs, own = tmp_path / "theirs", tmp_path / "own"
    line = triage.foreign_ledger(theirs, own)
    assert str(theirs) in line and f"DEVKIT_DIR={own}" in line


def test_an_unknown_id_on_another_clones_ledger_says_which_ledger_was_read(
    tmp_path, monkeypatch, capsys
):
    """db57b3c5: over SSH as `administrator`, whose `$DEVKIT_DIR` names its own clone,
    `--resolve-like caedacbe` run in alexa's checkout read the other ledger and answered
    only "no row on the ledger has this id"."""
    theirs = _ledger(tmp_path / "theirs", _line("agent-report", message="x"))
    own = tmp_path / "own"
    own.mkdir()
    monkeypatch.setenv("DEVKIT_DIR", str(theirs))
    monkeypatch.setattr(triage, "REPO_ROOT", own)
    assert triage.main(["--resolve-like", "caedacbe", "--note", "fixed"]) == 0
    out = capsys.readouterr().out
    assert f"caedacbe: {triage.UNKNOWN_ID}" in out
    assert f"DEVKIT_DIR={own}" in out


def test_own_checkout_is_the_checkout_a_tree_was_cut_from(tmp_path, monkeypatch):
    main = tmp_path / "devkit"
    (main / ".git" / "worktrees" / "t").mkdir(parents=True)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 't'}\n", encoding="utf-8")
    monkeypatch.setattr(triage, "REPO_ROOT", tree)
    assert triage.own_checkout().resolve() == main.resolve()
    monkeypatch.setattr(triage, "REPO_ROOT", main)
    assert triage.own_checkout() == main


def test_unmatched_report_adds_the_ledger_line_only_for_an_unknown_id(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path / "theirs"))
    (tmp_path / "theirs").mkdir()
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)
    assert triage.unmatched_report([], []) == []
    [unknown, ledger] = triage.unmatched_report(["caedacbe"], [])
    assert unknown == f"caedacbe: {triage.UNKNOWN_ID}"
    assert f"DEVKIT_DIR={tmp_path}" in ledger


def test_an_unknown_id_on_this_checkouts_own_ledger_adds_no_ledger_line(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("DEVKIT_DIR", str(_ledger(tmp_path, _line("agent-report", message="x"))))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)
    assert triage.main(["--resolve-like", "caedacbe", "--note", "fixed"]) == 0
    assert "DEVKIT_DIR=" not in capsys.readouterr().out


def test_unmatched_says_why_a_resolve_like_id_reached_nothing():
    """801ca260: `--resolve-like 2c8b77cd` printed `resolved 0 item(s): ` and no reason;
    the group had been retired and refiled as f3cddf68, which only rereading the log
    showed. Each id that matched nothing now names its state and the group to resolve."""
    old = _line("session-friction", project="devkit", detail="reported: X")
    retire = _line(
        triage.RESOLVED_EVENT, project="devkit", stamp=_STAMPS[0], ref=triage.item_id(old)
    )
    gone = _line("session-friction", project="devkit", detail="reported: Y")
    retire_gone = _line(
        triage.RESOLVED_EVENT, project="devkit", stamp=_STAMPS[0], ref=triage.item_id(gone)
    )
    again = _line("session-friction", project="devkit", detail="reported: X", stamp=_STAMPS[1])
    items = triage.read_items("\n".join((old, retire, gone, retire_gone, again)))
    new_id = triage.item_id(again)

    lines = triage.unmatched([triage.item_id(old), triage.item_id(gone), "deadbeef", new_id], items)

    assert lines == [
        f"{triage.item_id(old)}: already resolved at {_STAMPS[0]}; its group is open again"
        f" as [{new_id}] -- resolve that",
        f"{triage.item_id(gone)}: already resolved at {_STAMPS[0]}, and nothing with its"
        " signature is open",
        "deadbeef: no row on the ledger has this id",
    ]


def test_main_prints_why_a_resolve_like_reached_nothing(tmp_path, monkeypatch, capsys):
    """The reason reaches the terminal, beside the count, where the session reads it."""
    monkeypatch.setenv("DEVKIT_DIR", str(_ledger(tmp_path, _line("agent-report", message="x"))))
    monkeypatch.setattr(triage, "REPO_ROOT", tmp_path)

    assert triage.main(["--resolve-like", "deadbeef", "--note", "fixed"]) == 0

    out = capsys.readouterr().out
    assert "resolved 0 item(s)" in out
    assert "deadbeef: no row on the ledger has this id" in out


def test_the_same_job_failing_nightly_stays_one_open_defect():
    """Three bad nights are one thing to fix. The exit code and artifact path are kept
    off the signature so a job whose failure mode shifts does not fork into two items
    nobody recognises as the same job."""
    log_wrap = load_script("scripts/log-wrap.py")
    message = "unattended task 'Devkit: Cut Release' failed"
    items = triage.read_items(
        "\n".join(
            _line(
                log_wrap.FAILED_EVENT,
                stamp=stamp,
                message=message,
                exit=code,
                artifact="logs/r.log",
            )
            for stamp, code in (("2026-09-12T06:00:04Z", "2"), ("2026-09-13T06:00:03Z", "2"))
        )
    )

    assert len(items) == 2
    assert len({item.signature for item in items}) == 1


def test_a_job_failing_for_a_new_cause_is_a_new_group_not_a_recurrence():
    """950c4a96: keyed on the task alone, a job's new failure read `RECURRED` and quoted
    an unrelated earlier fix as what not to repeat, which sent the session the wrong way.
    The `cause` `log-wrap.py` records splits causes; the same cause stays one group."""
    log_wrap = load_script("scripts/log-wrap.py")
    message = "unattended task 'Scheduled: Devkit Release' failed"
    stamps = [f"2026-09-2{day}T06:00:00+00:00" for day in range(4)]
    old = _line(
        log_wrap.FAILED_EVENT, stamp=stamps[0], message=message, cause="RuntimeError: diverged"
    )
    fixed = _line(
        "triage-resolved", stamp=stamps[1], ref=triage.item_id(old), note="pull_to_fixpoint"
    )
    new = _line(log_wrap.FAILED_EVENT, stamp=stamps[2], message=message, cause="KeyError: 'tag'")
    again = _line(log_wrap.FAILED_EVENT, stamp=stamps[3], message=message, cause="KeyError: 'tag'")
    history = triage.read_items("\n".join((old, fixed, new, again)))

    open_now = triage.open_items(history)
    assert len(open_now) == 2 and len({i.signature for i in open_now}) == 1
    assert triage.item_id(old) not in {i.id for i in open_now}
    rendered = triage.render(open_now, history)
    assert "RECURRED" not in rendered
    assert "cause  KeyError: 'tag'" in rendered


def test_the_cause_as_said_is_printed_and_splits_no_group():
    """718f71c4: the folded cause dropped the host and the 403, and the sweep went to the
    kept log for them. `said` is printed under it and stays out of the signature."""
    message = "unattended task 'Scheduled: Devkit Release' failed"
    cause = "fatal: unable to access 'https:/p.git/': error: N"
    first = _line("scheduled-job-failed", message=message, cause=cause, said="error: 403")
    second = _line(
        "scheduled-job-failed",
        stamp="2026-09-29T00:00:00+00:00",
        message=message,
        cause=cause,
        said="error: 502",
    )
    items = triage.read_items("\n".join((first, second)))
    assert len({item.signature for item in items}) == 1
    assert "  said   error: 403" in triage.render(items, items)


# --- a resolution that did not hold -------------------------------------------------------


def test_a_later_reopening_undoes_a_resolution_and_a_later_resolution_redoes_it():
    """`fix_verify` reopens a group whose fix never merged. Stamp order decides, not
    file order: shards are unioned, and the verdicts may sit in two machines' files."""
    report = _line("agent-report", message="one")
    ref = triage.item_id(report)
    resolved = _line("triage-resolved", stamp="2026-08-25T00:00:00+00:00", ref=ref, note="fixed")
    reopened = _line(
        triage.REOPENED_EVENT, stamp="2026-08-26T00:00:00+00:00", ref=ref, note="closed unmerged"
    )
    again = _line(
        "triage-resolved", stamp="2026-08-27T00:00:00+00:00", ref=ref, note="fixed for real"
    )
    assert triage.open_items(triage.read_items("\n".join([report, resolved]))) == []
    [back] = triage.open_items(triage.read_items("\n".join([reopened, report, resolved])))
    assert back.id == ref
    assert (
        triage.open_items(triage.read_items("\n".join([report, resolved, reopened, again]))) == []
    )
    assert triage.verdicts(triage.read_items(reopened))[ref][0] == triage.REOPENED_EVENT


def test_carried_names_the_resolutions_written_on_the_retired_branch_after_the_cut():
    """A session in a tree cut on `agent/x-0928` -- a name whose PR had merged the day
    before -- resolved its groups `pr=agent/x-0928`, and its fix went out as
    `agent/x-0928-6` when the ship carried the intent. `fix_verify` rightly discounts the
    old PR, which merged before those resolutions, so they sat pending until reopened."""
    ours = _line("agent-report", message="ours")
    theirs = _line("agent-report", message="theirs")
    elsewhere = _line("agent-report", message="elsewhere")
    undone = _line("agent-report", message="undone")
    lines = [
        _line(
            "triage-resolved",
            stamp="2026-09-28T10:00:00+00:00",
            ref=triage.item_id(theirs),
            pr="agent/x-0928",
            note="the merged PR's own fix",
        ),
        _line(
            "triage-resolved",
            stamp="2026-09-29T02:00:00+00:00",
            ref=triage.item_id(ours),
            pr="agent/x-0928",
            note="ours",
        ),
        _line(
            "triage-resolved",
            stamp="2026-09-29T02:00:00+00:00",
            ref=triage.item_id(elsewhere),
            pr="agent/y-0928",
            note="another branch",
        ),
        _line(
            "triage-resolved",
            stamp="2026-09-29T02:00:00+00:00",
            ref=triage.item_id(undone),
            pr="agent/x-0928",
            note="undone",
        ),
        _line(
            triage.REOPENED_EVENT,
            stamp="2026-09-29T03:00:00+00:00",
            ref=triage.item_id(undone),
            note="closed",
        ),
    ]
    items = triage.read_items("\n".join(lines))
    # The cut: main's tip when the tree was made, after the old PR merged -- in another
    # zone, as `git log %cI` gives it.
    since = "2026-09-28T20:00:00-04:00"
    assert triage.carried(items, "agent/x-0928", since) == [
        (triage.item_id(ours), "ours", "2026-09-29T02:00:00+00:00")
    ]
    assert triage.carried(items, "agent/x-0928", "not a time") == []


def test_repoint_resolves_again_on_the_new_branch_so_its_pr_settles_it(tmp_path):
    report = _line("agent-report", message="one")
    ref = triage.item_id(report)
    resolved = _line(
        "triage-resolved", stamp="2026-09-29T02:00:00+00:00", ref=ref, pr="agent/x-0928", note="n"
    )
    _ledger(tmp_path, report, resolved)
    assert triage.repoint(
        "agent/x-0928", "agent/x-0928-6", "2026-09-29T00:00:00+00:00", root=tmp_path
    ) == [ref]
    items = triage.load(tmp_path)
    assert triage.open_items(items) == []
    now = datetime.now(UTC)
    [latest] = triage.recent(items, now, timedelta(days=3650))
    # Written again now, but still the resolution of 02:00: `fix_verify.covered` retires
    # the rows filed between it and the merge, and would otherwise start at the carry.
    assert (latest.ref, latest.pr, latest.note, latest.stamp) == (
        ref,
        "agent/x-0928-6",
        "n",
        "2026-09-29T02:00:00+00:00",
    )


def test_a_resolution_carried_twice_keeps_the_time_it_was_first_made(tmp_path):
    report = _line("agent-report", message="one")
    ref = triage.item_id(report)
    first = _line(
        "triage-resolved", stamp="2026-09-29T02:00:00+00:00", ref=ref, pr="agent/x-0928", note="n"
    )
    carried = _line(
        "triage-resolved",
        stamp="2026-09-29T05:00:00+00:00",
        ref=ref,
        pr="agent/x-0928-6",
        note="n",
        resolved="2026-09-29T02:00:00+00:00",
    )
    _ledger(tmp_path, report, first, carried)
    assert triage.repoint(
        "agent/x-0928-6", "agent/x-0928-7", "2026-09-29T00:00:00+00:00", root=tmp_path
    ) == [ref]
    [again] = triage.recent(triage.load(tmp_path), datetime.now(UTC), timedelta(days=3650))
    assert (again.pr, again.stamp) == ("agent/x-0928-7", "2026-09-29T02:00:00+00:00")


def test_reopen_appends_one_event_per_id(tmp_path):
    report = _line("agent-report", message="one")
    _ledger(tmp_path, report)
    ref = triage.item_id(report)
    triage.resolve([ref], "fixed on agent/x", root=tmp_path)
    assert triage.open_items(triage.load(tmp_path)) == []
    assert triage.reopen([ref], "no PR was ever opened from agent/x", root=tmp_path) == [ref]
    [back] = triage.open_items(triage.load(tmp_path))
    assert back.id == ref


# d32ffcc2's own row, cut down: it named the open #629's branch in its detail, and the
# evidence path holds a tree's slug that is not a branch.
_NAMES_A_BRANCH = _line(
    "agent-report",
    project="devkit",
    message="toolchain.align_path_sources (agent/fix-harness-ledger-1011-9) re-aligns per "
    "run, which closes the sequential case only; seen on data-lake and in #116.",
    evidence="C:/p/C--Users-alexa-vs-code-ibkr-trader--claude-worktrees-stateless-weaving-"
    "feather/f0.jsonl#L82-L94",
)


def test_named_branches_reads_task_and_worktree_branches_out_of_a_groups_text():
    said = _line("session-friction", detail="see worktree-gentle-shimmying-phoenix.", cause="-")
    bucket = triage.open_items(triage.read_items(f"{_NAMES_A_BRANCH}\n{said}"))
    assert sorted(triage.named_branches(bucket)) == [
        "agent/fix-harness-ledger-1011-9",
        "worktree-gentle-shimmying-phoenix",
    ], "no hyphenated word, PR number or path slug reads as a branch"
    plain = triage.open_items(triage.read_items(_line("agent-report", message="re-aligns")))
    assert triage.named_branches(plain) == []


def test_a_group_naming_a_branch_with_an_open_pr_names_the_pr():
    """e3d8cb27: the text handed to d32ffcc2's session named #629's branch and never
    said it was an open PR -- red on its own diff, and the fix the group extended."""
    items = triage.open_items(triage.read_items(_NAMES_A_BRANCH))
    prs = {"agent/fix-harness-ledger-1011-9": "#629 https://x/pull/629 -- its gate is red"}
    text = triage.render(items, prs=prs)
    assert (
        "  OPEN PR  #629 https://x/pull/629 -- its gate is red on "
        "agent/fix-harness-ledger-1011-9 -- this group names a fix not merged yet"
    ) in text
    assert "OPEN PR" not in triage.render(items), "no lookup, no line"
    assert triage.open_pr_lines(items, {"agent/other": "#1"}) == []


def test_cited_path_drops_only_a_transcript_line_number():
    assert triage.cited_path(r"C:\x\s.jsonl#L577") == r"C:\x\s.jsonl"
    assert triage.cited_path("logs/failed/a#Lb.log") == "logs/failed/a#Lb.log"
    assert triage.cited_path("  logs/x.log ") == "logs/x.log"


def test_cited_key_never_climbs_out_of_its_folder():
    """65830821: the key is where a peer's file lands on this PC."""
    assert triage.cited_key(r"C:\c\devkit\logs\findings\f.txt") == "findings/f.txt"
    assert triage.cited_key(r"C:\h\.claude\projects\p\s.jsonl#L3") == "transcripts/p/s.jsonl"
    assert triage.cited_key("logs/../../etc/passwd") is None
    assert triage.cited_key(r"C:\Windows\win.ini") is None


def test_mirrored_names_only_the_copies_that_exist(tmp_path):
    folder = tmp_path / triage.PEER_FILES / "harness-events-pc-b"
    (folder / "failed").mkdir(parents=True)
    (folder / "failed" / "job.log").write_text("x", encoding="utf-8")
    item = triage.Item(
        "2026-12-11T10:00:00+00:00",
        "scheduled-job-failed",
        {"artifact": "logs/failed/job.log", "evidence": "logs/findings/gone.txt"},
    )
    found = triage.mirrored(tmp_path, "harness-events-pc-b.log", item)
    assert found == [folder / "failed" / "job.log"]
