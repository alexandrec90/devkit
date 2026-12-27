"""checks/after_merge_let_go_span.py: whether the after-merge trees devkit #1170 lets go of
were let go, read from transcripts, which outlive the trees (f09cfea9)."""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

import acceptance as ac
import after_merge
import fix_reports
import session_trees
from support import load_script

span = load_script("checks/after_merge_let_go_span.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "after-merge-trees-let-go.toml"
NOW = _dt.datetime(2026, 12, 27, 12, tzinfo=_dt.UTC)
NAMES = {"let_go", "superseded_standing", "unmarked_past_let_go", "marked_unreaped"}


def _tree(home: Path, name: str, project: str = "app") -> Path:
    return home / "vs-code" / project / ".claude" / "worktrees" / name


def _spoke(home: Path, tree: Path, began: str, refused: bool = False, cwd: str = "") -> None:
    """A session's transcript, in the folder Claude Code names after `tree`, less the temp
    folder that would take its path past what Windows allows."""
    slug = fix_reports.transcript_dir(tree.relative_to(home / "vs-code"), Path()).name
    path = home / ".claude" / "projects" / slug / f"{began[:10]}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    reply: dict = {"type": "assistant", "timestamp": began}
    if refused:
        reply |= {"isApiErrorMessage": True, "error": fix_reports.LOGIN_REFUSED}
    rows = [{"type": "summary"}, {"type": "user", "cwd": cwd or str(tree), "timestamp": began}]
    text = "\n".join(json.dumps(row) for row in [*rows, reply])
    path.write_text(f"{text}\nnot json\n[]\n", encoding="utf-8")


def _stamped(tree: Path, when: str, dead: str = "", outcome: str = "") -> None:
    logs = tree / "logs"
    logs.mkdir(parents=True)
    stamp = {"when": when, **({"dead": dead} if dead else {})}
    (logs / "fix-dispatch.json").write_text(json.dumps(stamp), encoding="utf-8")
    if outcome:
        (logs / outcome).write_text("x", encoding="utf-8")


def test_the_audits_trees_are_let_go_once_gone_and_standing_until_then(tmp_path):
    first, second = (_tree(tmp_path, f"after-merge-restart-1126-{d}") for d in ("1214", "1216"))
    _spoke(tmp_path, first, "2026-12-14T04:51:00Z", refused=True)
    _spoke(tmp_path, second, "2026-12-17T04:55:00Z", refused=True)
    _spoke(tmp_path, _tree(tmp_path, "after-merge-restart-1126-1219"), "2026-12-19T08:01:00Z")
    second.mkdir(parents=True)
    read = span.readings(tmp_path, NOW)
    assert (read["let_go"], read["superseded_standing"]) == (1, 1)
    second.rmdir()
    read = span.readings(tmp_path, NOW)
    assert (read["let_go"], read["superseded_standing"]) == (2, 0)


def test_an_attempt_that_is_not_a_superseded_refused_one_past_the_clock_is_no_let_go(tmp_path):
    later = "2026-12-26T08:00:00Z"
    # Before the audit's trees: the queue read it back itself.
    _spoke(tmp_path, _tree(tmp_path, "after-merge-old-1210"), "2026-12-10T18:00:00Z", refused=True)
    _spoke(tmp_path, _tree(tmp_path, "after-merge-old-1226"), later)
    # Never replaced, though another project has a tree of its task's name.
    _spoke(tmp_path, _tree(tmp_path, "after-merge-lone-1215"), "2026-12-15T18:00:00Z", refused=True)
    _spoke(tmp_path, _tree(tmp_path, "after-merge-lone-1226", "other"), later)
    # It worked.
    _spoke(tmp_path, _tree(tmp_path, "after-merge-ran-1215"), "2026-12-15T18:00:00Z")
    _spoke(tmp_path, _tree(tmp_path, "after-merge-ran-1226"), later)
    # Four days old: the reaper still has its day.
    _spoke(tmp_path, _tree(tmp_path, "after-merge-new-1223"), "2026-12-23T11:00:00Z", refused=True)
    _spoke(tmp_path, _tree(tmp_path, "after-merge-new-1226"), later)
    assert span.superseded(tmp_path / ".claude" / "projects", NOW) == []


def test_a_session_is_its_trees_wherever_in_it_it_started_and_none_elsewhere(tmp_path):
    tree = _tree(tmp_path, "after-merge-restart-1126-1214-2")
    row = {"cwd": str(tree / "scripts"), "timestamp": "2026-12-14T04:51:00Z"}
    task, found, _, refused = span.attempt([row])
    assert (Path(task).name, Path(found), refused) == ("after-merge-restart-1126", tree, False)
    assert span.attempt([{**row, "cwd": str(tmp_path / "fix-main-1214")}]) is None
    assert span.attempt([{"cwd": str(tree)}]) is None
    assert span.attempt([]) is None


def test_the_stamps_say_which_trees_the_queue_and_the_reaper_left(tmp_path):
    old = "2026-12-20T00:00:00+00:00"
    _stamped(_tree(tmp_path, "after-merge-a-1220"), old)
    _stamped(_tree(tmp_path, "after-merge-b-1220"), old, dead=fix_reports.LOGGED_OUT)
    _stamped(_tree(tmp_path, "after-merge-c-1220"), old, dead=fix_reports.NO_OUTCOME)
    _stamped(_tree(tmp_path, "after-merge-d-1220"), old, outcome="ship-intent.shipped.md")
    _stamped(_tree(tmp_path, "after-merge-e-1220"), old, outcome="fix-blocked.md")
    _stamped(_tree(tmp_path, "after-merge-f-1226"), "2026-12-26T00:00:00+00:00")
    read = span.readings(tmp_path, NOW)
    assert (read["unmarked_past_let_go"], read["marked_unreaped"]) == (1, 1)


def test_the_script_agrees_with_the_code_it_cannot_import():
    """It runs alone on the other PC, so what it copies is held to its owner here."""
    assert span.STILLBORN == session_trees.STILLBORN
    assert span.LOGIN_REFUSED == fix_reports.LOGIN_REFUSED
    assert after_merge.UNCLAIMED_AFTER_DAYS + 1 == span.MARKED_BY_DAYS


def test_a_pc_with_nothing_waits_for_its_case(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(span.Path, "home", lambda: tmp_path)
    assert span.main() == 0
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    values = ac.readings(capsys.readouterr().out)
    assert not check.problems and {bound.name for bound in check.bounds} == set(values) == NAMES
    assert ac.judge(check, values).waiting
    assert ac.judge(check, {**values, "let_go": 1.0}).passed
    assert not ac.judge(check, {**values, "superseded_standing": 1.0}).waiting


def test_the_check_reads_the_other_pc_over_ssh_so_its_being_off_is_no_fail():
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert ac.never_connected(check.run[0], 255, "ssh: connect to host x port 22: timed out")
