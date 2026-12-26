"""`scripts/change_audit.py`: the trail of every change, brought up to date each fire."""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import change_audit  # noqa: E402 - after the sys.path insert, as every script test
import change_log  # noqa: E402 - after the sys.path insert, as every script test
import e2e_results  # noqa: E402 - after the sys.path insert, as every script test
import qa_state  # noqa: E402 - after the sys.path insert, as every script test

NOW = _dt.datetime(2026, 12, 14, 12, 0, tzinfo=_dt.UTC)
SHA = {n: str(n) * 40 for n in range(1, 6)}


def done(out: str = "", code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, "")


def pr(number: int, title: str, day: int, **fields) -> dict:
    return {
        "number": number,
        "title": title,
        "body": f"What #{number} changes.",
        "url": f"https://github.com/o/tv/pull/{number}",
        "headRefName": f"feature-{number}",
        "state": "MERGED",
        "createdAt": f"2026-12-{day:02d}T10:00:00Z",
        "mergedAt": f"2026-12-{day:02d}T11:00:00Z",
        "closedAt": f"2026-12-{day:02d}T11:00:00Z",
        "mergeCommit": {"oid": SHA[number]},
        "author": {"login": "alex"},
        **fields,
    }


PRS = [
    pr(1, "Add a leveller", 12),
    pr(2, "Make the guide faster", 13),
    pr(3, "Fix the guide's lint", 13, headRefName="agent/fix-ci-1213"),
    pr(4, "Lost idea", 13, state="CLOSED", mergeCommit=None),
]


class Repo:
    """A fake checkout of five commits and its GitHub."""

    def __init__(self, prs=None, runs=None, rev_list=True):
        self.prs = PRS if prs is None else prs
        self.runs = runs or []
        self.rev_list = rev_list
        self.calls: list[tuple] = []

    def git(self, *args, **_kw):
        if args[0] == "symbolic-ref":
            return done("refs/remotes/origin/main")
        if args[0] == "rev-list":
            return (
                done("\n".join(SHA[n] for n in (5, 4, 3, 2, 1))) if self.rev_list else done("", 128)
            )
        if args[0] == "log":
            return done(f"{SHA[5]}\t2026-12-13T12:00:00-05:00\tHotfix the tray\n")
        raise AssertionError(args)

    def gh(self, *args, **_kw):
        self.calls.append(args)
        if args[:2] == ("pr", "list"):
            return done(json.dumps(self.prs))
        if args[:2] == ("run", "list"):
            return done(json.dumps(self.runs))
        raise AssertionError(args)

    def seams(self, root: Path) -> change_audit.Seams:
        return change_audit.Seams(
            root=root, git_for=lambda _p: self.git, gh_for=lambda _p: self.gh, now=lambda: NOW
        )


def run(sha: int, conclusion: str) -> dict:
    return {
        "headSha": SHA[sha],
        "status": "completed",
        "conclusion": conclusion,
        "url": f"u{sha}",
        "createdAt": f"2026-12-13T0{sha}:00:00Z",
    }


# --- reading -----------------------------------------------------------------------------------------


def test_iso_stamps_in_utc_to_the_second():
    moment = _dt.datetime(2026, 12, 14, 7, 0, 0, 123, tzinfo=_dt.timezone(_dt.timedelta(hours=-5)))
    assert change_audit.iso(moment) == "2026-12-14T12:00:00+00:00"


def test_position_puts_the_oldest_commit_lowest_and_says_nothing_when_git_cannot():
    assert change_audit.position(Repo().git, "main") == {SHA[n]: n for n in range(1, 6)}
    assert change_audit.position(Repo(rev_list=False).git, "main") == {}


def test_read_prs_asks_for_every_state_since_a_day_and_survives_bad_output():
    repo = Repo()
    assert len(change_audit.read_prs(repo.gh, "2026-12-10T05:00:00+00:00")) == len(PRS)
    assert "updated:>=2026-12-10" in repo.calls[0] and "all" in repo.calls[0]

    def broken(*_a, **_k):
        return done("not json")

    assert change_audit.read_prs(broken, "2026-12-10") == []


def test_read_direct_keeps_only_commits_that_came_with_no_pr():
    def git(*_a, **_k):
        return done(f"{SHA[1]}\tw1\tAdd a thing (#1)\n{SHA[2]}\tw2\tTidy: format\n")

    assert change_audit.read_direct(git, "main", "2026-12-01") == [(SHA[2], "w2", "Tidy: format")]


def test_gather_starts_the_trail_a_backfill_back_and_keeps_older_prs_out(tmp_path):
    old = pr(5, "Ancient", 1)
    old["createdAt"] = old["mergedAt"] = "2026-10-01T00:00:00Z"
    repo = Repo(prs=[*PRS, old])
    log = change_log.empty("tv")
    assert change_audit.gather(log, repo.git, repo.gh, "main", NOW) == 5
    assert log["since"] == change_audit.iso(NOW - change_audit.BACKFILL)
    assert "#5" not in log["records"] and "#1" in log["records"]
    assert log["records"]["commit:" + SHA[5][:12]]["kind"] == change_log.DIRECT


# --- one project ---------------------------------------------------------------------------------------


def test_audit_records_each_pr_its_stages_and_the_fix_that_turned_a_red(tmp_path):
    repo = Repo(runs=[run(3, "success"), run(2, "failure"), run(1, "success")])
    e2e_results.write(
        e2e_results.Result("tv", "passed", sha=SHA[3], finished="f"), tmp_path, e2e_results.E2E
    )
    qa_state.save("tv", qa_state.State(qa_through=SHA[1]), tmp_path)
    log, line = change_audit.audit("tv", tmp_path / "tv", repo.seams(tmp_path))
    records = log["records"]
    assert records["#2"]["stages"]["ci"]["status"] == "passed"
    assert records["#2"]["stages"]["ci"]["history"][0]["status"] == "failed"
    assert records["#2"]["stages"]["ci"]["fixed_by"] == "#3"
    assert records["#3"]["follows"] == "#2" and records["#3"]["link_why"].startswith("CI red at")
    assert records["#2"]["stages"]["e2e"]["status"] == "passed"
    assert records["#1"]["qa_note"] == "before robo QA started here"
    assert records["#4"]["state"] == change_log.CLOSED and records["#4"]["superseded_by"] == ""
    on = {"e2e", "ci", "qa"}
    assert log["tiers"] == {stage: stage in on for stage in change_log.STAGES}
    assert log["fetched"] == change_audit.iso(NOW) and "5 PR(s) read" not in line
    assert line == "tv: 4 PR(s) read, 5 in the trail"


def test_a_second_fire_reads_only_since_its_last_read_and_keeps_what_it_saw(tmp_path):
    repo = Repo(runs=[run(1, "success")])
    seams = repo.seams(tmp_path)
    log, _ = change_audit.audit("tv", tmp_path / "tv", seams)
    change_log.save(log, tmp_path)
    repo.prs, repo.calls = [], []
    log, _ = change_audit.audit("tv", tmp_path / "tv", seams)
    since = change_audit.iso(NOW - change_audit.OVERLAP)[:10]
    assert f"updated:>={since}" in repo.calls[0]
    assert log["records"]["#1"]["stages"]["ci"]["status"] == "passed", "kept from the first fire"


def test_an_unread_branch_leaves_the_trail_as_it_was(tmp_path):
    log, line = change_audit.audit("tv", tmp_path / "tv", Repo(rev_list=False).seams(tmp_path))
    assert log == change_log.empty("tv") and "waits" in line


def test_audit_all_saves_each_checkout_and_one_failure_is_only_its_line(
    tmp_path, monkeypatch, capsys
):
    for name in ("tv", "lake", "plain"):
        (tmp_path / name).mkdir()
    (tmp_path / "tv" / ".git").mkdir()
    (tmp_path / "lake" / ".git").mkdir()

    def audit(name, _checkout, _seams):
        if name == "lake":
            raise OSError("disk")
        return change_log.empty(name), f"{name}: fine"

    monkeypatch.setattr(change_audit, "audit", audit)
    lines = change_audit.audit_all(
        tmp_path, ["tv", "lake", "plain", "absent"], Repo().seams(tmp_path)
    )
    assert lines[0] == "tv: fine" and lines[1].startswith(
        "lake: the trail was not brought up to date"
    )
    assert len(lines) == 2, "no checkout, no trail"
    assert change_log.projects(tmp_path) == ["tv"]
    assert "changes tv: fine" in capsys.readouterr().out


# --- the CLI -------------------------------------------------------------------------------------------


def test_ack_marks_a_chains_flags_as_seen_and_refuses_what_is_not_there(tmp_path, capsys):
    log = change_log.empty("tv")
    log["records"] = {
        "#1": {
            "key": "#1",
            "title": "Lost",
            "state": change_log.CLOSED,
            "kind": "change",
            "stages": {},
        }
    }
    change_log.save(log, tmp_path)
    args = argparse.Namespace(project="tv", number=1, why="dropped on purpose")
    assert change_audit.cmd_ack(args, tmp_path) == 0
    acked = change_log.load("tv", tmp_path)["records"]["#1"]["acked"]
    assert acked["why"] == "dropped on purpose" and acked["flags"] == [
        "#1 was closed without being merged, so its change is not in the project."
    ]
    assert change_audit.cmd_ack(argparse.Namespace(project="tv", number=9, why="x"), tmp_path) == 2


def test_cmd_list_prints_flagged_changes_first_and_only_the_named_project(monkeypatch, capsys):
    stages = {s: {"status": "passed"} for s in change_log.STAGES}
    revert = {"key": "#3", "kind": "revert", "title": "Revert", "link_why": "reverts #1"}
    fine = {"project": "tv", "key": "#2", "state": "ok", "title": "Fine", "flags": [], "last": "2"}
    reverted = {"project": "tv", "key": "#1", "state": "fail", "title": "Reverted", "last": "1"}
    flag = {"text": "#1 was reverted", "detail": "Revert"}
    chains = [
        {**fine, "stages": stages, "members": [{}]},
        {**reverted, "stages": stages, "members": [{}, revert], "flags": [flag]},
    ]
    monkeypatch.setattr(change_audit.change_log, "view", lambda: {"changes": chains})
    assert change_audit.main(["list"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("tv #1 [fail] Reverted") and "FLAG #1 was reverted" in out[2]
    assert out[3].startswith("tv #2 [ok] Fine")
    assert change_audit.cmd_list(argparse.Namespace(project="other")) == 0
    assert capsys.readouterr().out == ""


def test_run_audits_the_named_projects_or_every_registered_one(monkeypatch):
    seen = []
    monkeypatch.setattr(
        change_audit, "audit_all", lambda root, names, seams: seen.append(names) or []
    )
    monkeypatch.setattr(change_audit.devkit_project, "known_projects", lambda: ["tv", "lake"])
    assert change_audit.cmd_run(argparse.Namespace(projects=["tv"])) == 0
    assert change_audit.cmd_run(argparse.Namespace(projects=[])) == 0
    assert seen == [["tv"], ["tv", "lake"]]


def test_the_parser_requires_a_reason_to_ack():
    parser = change_audit.build_parser()
    assert parser.parse_args(["ack", "tv", "12", "--why", "ok"]).number == 12
    try:
        parser.parse_args(["ack", "tv", "12"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("--why is required")
