"""`scripts/fleet-audit.py`: the daily backstop that audits every PC and sends one session."""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
from pathlib import Path

import pytest
from support import load_script

audit = load_script("scripts/fleet-audit.py")

NOW = _dt.datetime(2026, 12, 2, 6, 30, tzinfo=_dt.UTC)


def done(code=0, out="", err=""):
    return subprocess.CompletedProcess(["x"], code, out, err)


# --- one machine ------------------------------------------------------------------------


def test_tail_keeps_the_end_and_an_unreadable_file_is_empty(tmp_path):
    path = tmp_path / "f.log"
    path.write_text("a" * 10 + "END", encoding="utf-8")
    assert audit.tail(path, 3) == "END"
    assert audit.tail(tmp_path / "missing.log") == ""


def test_recent_history_keeps_the_last_day_cut_to_what_a_reader_needs(tmp_path):
    path = tmp_path / "h.jsonl"
    rows = [
        {"when": (NOW - _dt.timedelta(hours=30)).isoformat(), "sent": ["old"]},
        {"when": (NOW - _dt.timedelta(hours=2)).isoformat(), "sent": [], "held": 9, "noise": "x"},
        {"when": "2026-12-02T05:00:00", "waiting": {"a #1": "held"}},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
    kept = audit.recent_history(path, NOW)
    assert [r.get("held") for r in kept] == [9, None]
    assert "noise" not in kept[0] and kept[1]["waiting"] == {"a #1": "held"}


def test_failed_artifacts_are_the_recent_ones_newest_first(tmp_path):
    failed = tmp_path / "failed"
    failed.mkdir()
    for name, hours in (("old.log", 72), ("new.log", 1), ("mid.log", 20)):
        path = failed / name
        path.write_text("x", encoding="utf-8")
        stamp = (NOW - _dt.timedelta(hours=hours)).timestamp()
        os.utime(path, (stamp, stamp))
    assert audit.failed_artifacts(tmp_path, NOW) == ["new.log", "mid.log"]
    assert audit.failed_artifacts(tmp_path / "none", NOW) == []


def test_job_logs_say_when_each_log_last_moved(tmp_path):
    (tmp_path / "fix-pass.log").write_text("x", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    assert list(audit.job_logs(tmp_path)) == ["fix-pass.log"]


def test_ledger_open_marks_a_persons_step(monkeypatch):
    class Item:
        def __init__(self, ident, signature):
            self.id, self.event, self.project, self.detail = (
                ident,
                "fix-pass-finding",
                "devkit",
                "d",
            )
            self.signature = signature

    items = [Item("a1", ("s1",)), Item("b2", ("s2",))]
    monkeypatch.setattr(audit.triage, "load", lambda root: items)
    monkeypatch.setattr(audit.triage, "open_items", lambda loaded: loaded)
    monkeypatch.setattr(audit.triage, "awaiting_person", lambda its: {("s2",): "step"})
    lines = audit.ledger_open(Path("."))
    assert lines[0].startswith("a1 fix-pass-finding devkit: ")
    assert "[AWAITS A PERSON]" in lines[1]


def test_ledger_open_says_so_when_it_cannot_read(monkeypatch):
    def broken(root):
        raise OSError("gone")

    monkeypatch.setattr(audit.triage, "load", broken)
    assert audit.ledger_open(Path(".")) == ["(the ledger could not be read)"]


def test_snapshot_gathers_each_part(monkeypatch, tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "fix-pass.log").write_text("harness RED", encoding="utf-8")
    monkeypatch.setattr(audit.fleet.config, "home", lambda root: tmp_path)
    monkeypatch.setattr(audit.projects_root, "projects_root", lambda base: tmp_path)
    monkeypatch.setattr(audit.fix_cycle, "mode_here", lambda ws: "dispatch")
    monkeypatch.setattr(audit, "checkout_state", lambda root: {"head": "abc"})
    monkeypatch.setattr(audit, "ledger_open", lambda base: ["x"])
    monkeypatch.setattr(audit, "session_rows", lambda: [{"name": "s"}])
    monkeypatch.setattr(audit.host_memory, "available_mb", lambda: 4096)
    monkeypatch.setattr(audit.handoff, "this_host", lambda: "desktop-a")
    monkeypatch.setattr(audit.schedule_health, "report", lambda: ["devkit-x: stale"])
    found = audit.snapshot(tmp_path, NOW)
    assert found["host"] == "desktop-a" and found["fix_pass_mode"] == "dispatch"
    # d0cf564c: raw log ages read as stopped jobs; the scheduler's own verdict rides along.
    assert found["scheduled_jobs"] == ["devkit-x: stale"]
    assert found["fix_pass_log"] == "harness RED" and found["sessions"] == [{"name": "s"}]
    assert json.loads(json.dumps(found)) == found, "the snapshot crosses SSH as JSON"


def test_session_rows_keep_the_liveness_fields(monkeypatch):
    rows = [
        {"name": "devkit/x", "state": "working", "cwd": "c", "secret": "no"},
        {"name": "old", "state": "blocked", "kind": "background"},
        {"name": "live", "state": "working", "kind": "background", "pid": 7},
    ]
    monkeypatch.setattr(audit.bg_sessions, "listed", lambda runner: rows)
    assert audit.session_rows() == [
        {"name": "devkit/x", "state": "working", "cwd": "c", "alive": True},
        {"name": "old", "state": "blocked", "kind": "background", "alive": False},
        {"name": "live", "state": "working", "kind": "background", "alive": True},
    ], "a listed background row with no process is a ghost, not a hung session"


def test_checkout_state_reads_git(monkeypatch, tmp_path):
    answers = {"rev-parse": "main", "rev-list": "3", "status": ""}
    monkeypatch.setattr(audit.fleet.config, "home", lambda root: tmp_path)
    monkeypatch.setattr(
        audit.sweep, "git_for", lambda path: lambda *a: done(0, answers.get(a[0], "") + "\n")
    )
    state = audit.checkout_state(tmp_path)
    assert state["branch"] == "main" and state["behind_origin"] == "3"
    monkeypatch.setattr(audit.sweep, "git_for", lambda path: lambda *a: done(1))
    assert audit.git_line(tmp_path, "status") == ""


# --- the fleet --------------------------------------------------------------------------


def runner(answers):
    """A `Runner` answering by the first word of the argv, recording each call."""
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        return answers(argv)

    run.calls = calls
    return run


@pytest.fixture
def checkout_under_home(monkeypatch, tmp_path):
    """This PC's devkit checkout at `<home>/vs-code/devkit`, as on every PC.

    `fleet.remote_script` names a peer's checkout by this one's path relative to the
    home, so a test that reaches it must not depend on where the suite's own checkout
    sits: CI's is not under the runner's home, which a desktop's always is."""
    base = tmp_path / "vs-code" / "devkit"
    monkeypatch.setattr(audit.fleet.config, "home", lambda root: base)
    monkeypatch.setattr(audit.fleet.Path, "home", staticmethod(lambda: tmp_path))
    return base


@pytest.mark.usefixtures("checkout_under_home")
def test_gather_reads_here_directly_each_peer_over_ssh_and_names_the_offline(monkeypatch):
    status = {
        "Self": {"HostName": "desktop-a", "Online": True, "OS": "windows"},
        "Peer": {"p": {"HostName": "desktop-b", "Online": True, "OS": "windows"}},
    }
    monkeypatch.setattr(audit.handoff, "this_host", lambda: "desktop-a")
    monkeypatch.setattr(
        audit.fleet, "tailnet_hosts", lambda out: (["desktop-a", "desktop-b"], ["laptop-c"])
    )
    monkeypatch.setattr(audit.fleet, "known_here", lambda root: audit.fleet.fleet_ssh.Known())
    monkeypatch.setattr(audit, "snapshot", lambda root: {"host": "desktop-a"})

    def answers(argv):
        if argv[0] == "tailscale":
            return 0, json.dumps(status)
        return 0, json.dumps({"host": "desktop-b", "fix_pass_mode": "dispatch"})

    run = runner(answers)
    found = audit.gather(Path("."), run)
    assert [m["host"] for m in found] == ["desktop-a", "desktop-b", "laptop-c"]
    assert found[2]["error"] == audit.fleet.OFFLINE
    assert any("fleet-audit.py" in " ".join(argv) for argv in run.calls)


def test_gather_without_tailscale_is_this_pc_and_says_why_no_other_was_asked(monkeypatch):
    """bdee9299: tailscaled in server mode refused this user (`401 Unauthorized`), and the
    bundle held this PC alone with nothing saying the others were never asked."""
    monkeypatch.setattr(audit.handoff, "this_host", lambda: "desktop-a")
    monkeypatch.setattr(audit, "snapshot", lambda root: {"host": "desktop-a"})
    monkeypatch.setattr(audit.fleet, "known_here", lambda root: audit.fleet.fleet_ssh.Known())
    refused = "failed to connect to local tailscaled ... 401 Unauthorized: Tailscale running in server mode"
    found = audit.gather(Path("."), runner(lambda argv: (1, refused)))
    assert found[0] == {"host": "desktop-a"}
    assert found[1]["host"] == audit.TAILNET_UNREAD
    assert "no other PC was asked" in found[1]["error"]
    assert "401 Unauthorized" in found[1]["error"]
    assert len(found) == 2
    assert audit.fleet_size(found) == "1 PC(s); the tailnet could not be read"
    assert audit.fleet_size([{"host": "desktop-a"}, {"host": "desktop-b"}]) == "2 PC(s)"


@pytest.mark.usefixtures("checkout_under_home")
def test_gather_with_tailscale_refusing_this_user_asks_each_pc_with_a_fleet_record(monkeypatch):
    """576c241f: desktop-900mt6f's tailscaled is in server mode for its Administrator and
    its jobs run as its user, so the audit failed daily with this PC alone in the bundle.
    The published SSH records name the peers, the tunnel still carries SSH, and the run
    is no failure."""
    record = audit.fleet.fleet_ssh.Record("desktop-b", "u", "ssh-ed25519 AAAA")
    known = audit.fleet.fleet_ssh.Known(records={"desktop-b": record})
    monkeypatch.setattr(audit.handoff, "this_host", lambda: "desktop-a")
    monkeypatch.setattr(audit, "snapshot", lambda root: {"host": "desktop-a"})
    monkeypatch.setattr(audit.fleet, "known_here", lambda root: known)
    refused = "401 Unauthorized: Tailscale running in server mode"

    def answers(argv):
        if argv[0] == "tailscale":
            return 1, refused
        return 0, json.dumps({"host": "desktop-b"})

    found = audit.gather(Path("."), runner(answers))
    assert [m["host"] for m in found] == ["desktop-a", "desktop-b", audit.TAILNET_UNREAD]
    assert "error" not in found[2] and refused in found[2]["note"]
    assert audit.fleet_size(found) == "2 PC(s)"


@pytest.mark.parametrize(
    ("code", "out", "said"),
    [
        (2, "python: can't open file 'fleet-audit.py'", "behind"),
        (255, "Connection timed out", "ssh exited 255"),
        (0, "not json", "answered oddly"),
        (0, "[1]", "answered oddly"),
    ],
)
@pytest.mark.usefixtures("checkout_under_home")
def test_a_peer_that_does_not_answer_says_why(monkeypatch, code, out, said):
    monkeypatch.setattr(audit.fleet.fleet_ssh, "diagnose", lambda *a: "")
    found = audit.ask("desktop-b", Path("."), runner(lambda argv: (code, out)), None)
    assert found["host"] == "desktop-b" and said in found["error"]


def test_a_peer_is_asked_at_its_checkout_relative_to_its_own_home(checkout_under_home):
    """The ssh argv names `vs-code/devkit/...` relative, so the peer's login resolves it
    under its own home rather than under this PC's absolute path."""
    run = runner(lambda argv: (0, json.dumps({"host": "desktop-b"})))
    assert audit.ask("desktop-b", Path("."), run, None) == {"host": "desktop-b"}
    assert "vs-code/devkit/scripts/fleet-audit.py" in run.calls[0]


@pytest.mark.usefixtures("checkout_under_home")
def test_a_peer_is_asked_as_the_login_it_published():
    """2026-12-11: ssh's first match took a hand-written `User administrator`, whose
    checkout had no fleet-audit.py, and the audit called a current laptop behind."""
    record = audit.fleet.fleet_ssh.Record("desktop-b", "alexa", "ssh-ed25519 AAAA")
    facts = audit.fleet.fleet_ssh.Known(records={"desktop-b": record})
    run = runner(lambda argv: (0, json.dumps({"host": "desktop-b"})))
    assert audit.ask("desktop-b", Path("."), run, facts) == {"host": "desktop-b"}
    argv = run.calls[0]
    assert argv[argv.index("-l") + 1] == "alexa"


def test_github_state_lists_trips_and_each_projects_open_prs_oldest_first(monkeypatch, tmp_path):
    for name in ("devkit", "roguelike", "data-lake"):
        (tmp_path / name).mkdir()
    trips = audit.fix_tripwires.Trips(read={"devkit", "roguelike"})
    trips.findings.append(
        audit.fix_tripwires.fix_findings.Finding("tripwire", "roguelike", "roguelike #1 x")
    )
    monkeypatch.setattr(audit.projects_root, "projects_root", lambda root: tmp_path)
    monkeypatch.setattr(audit.fix_tripwires, "tripped", lambda *a, **k: trips)
    prs = [
        {"number": 2, "title": "new", "createdAt": "2026-12-02T01:00:00Z"},
        {"number": 1, "title": "old", "createdAt": "2026-11-30T01:00:00Z"},
    ]

    def gh_for(path):
        code = 1 if path.name == "data-lake" else 0
        return lambda *a: done(code, json.dumps(prs))

    monkeypatch.setattr(audit.sweep, "gh_for", gh_for)
    state = audit.github_state(tmp_path, ["roguelike", "data-lake"], NOW)
    assert state["tripwires"] == ["tripwire: roguelike #1 x"]
    assert state["unread"] == ["data-lake"]
    assert [line.split()[0] for line in state["open_prs"]["roguelike"]] == ["#1", "#2"]
    assert state["open_prs"]["data-lake"] == ["(gh could not list this project's PRs)"]


def test_a_project_with_no_checkout_here_is_listed_by_owner_and_name(monkeypatch, tmp_path):
    """2026-12-20: book-scout, offline-ai, pathswitch and personal-website are checked out
    only on other PCs, and the audit left their PRs out without a word."""
    (tmp_path / "devkit").mkdir()
    monkeypatch.setattr(audit.projects_root, "projects_root", lambda root: tmp_path)
    monkeypatch.setattr(
        audit.fix_tripwires, "tripped", lambda *a, **k: audit.fix_tripwires.Trips(read=set())
    )
    monkeypatch.setattr(audit.fix_trigger, "slug_of", lambda path: "alex/devkit")
    asked: list[tuple[Path, tuple]] = []

    def gh_for(path):
        def gh(*args):
            asked.append((path, args))
            return done(0, json.dumps([{"number": 7, "title": "t", "createdAt": "2026-12-19"}]))

        return gh

    monkeypatch.setattr(audit.sweep, "gh_for", gh_for)
    state = audit.github_state(tmp_path, ["pathswitch"], NOW)
    assert state["open_prs"]["pathswitch"][0].startswith("#7")
    path, args = next(item for item in asked if "pathswitch" in " ".join(item[1]))
    assert path == tmp_path / "devkit" and args[1:3] == ("-R", "alex/pathswitch")
    monkeypatch.setattr(audit.fix_trigger, "slug_of", lambda path: "")
    state = audit.github_state(tmp_path, ["pathswitch"], NOW)
    assert "no checkout on this PC" in state["open_prs"]["pathswitch"][0]


def test_previous_audit_reads_the_newest_earlier_tree(monkeypatch, tmp_path):
    trees = tmp_path / ".claude" / "worktrees"
    for name in (
        "fleet-audit-2026-11-30",
        "fleet-audit-2026-12-01",
        "fleet-audit-2026-12-02",
        "other",
    ):
        (trees / name / "logs").mkdir(parents=True)
    (trees / "fleet-audit-2026-12-01" / audit.ship_intent.INTENT_FILE).write_text(
        "x", encoding="utf-8"
    )
    monkeypatch.setattr(audit, "git_line", lambda root, *a: "abc fix")
    found = audit.previous_tree(tmp_path, "2026-12-02")
    assert found["tree"] == "fleet-audit-2026-12-01" and found["intent_left"] is True
    assert "no earlier audit" in audit.previous_tree(tmp_path / "none", "2026-12-02")["note"]
    assert "note" not in found, "the 2026-12-01 tree is yesterday's"


def test_previous_audit_reads_a_shipped_intent_and_says_when_the_tree_is_older(
    monkeypatch, tmp_path
):
    """2026-12-19's audit merged and was reaped, so 2026-12-20's was handed 2026-12-18's
    tree as yesterday's, and would have read a shipped intent as no intent at all."""
    old = tmp_path / ".claude" / "worktrees" / "fleet-audit-2026-12-18"
    (old / "logs").mkdir(parents=True)
    (old / audit.ship_intent.SHIPPED_FILE).write_text("x", encoding="utf-8")
    monkeypatch.setattr(audit, "git_line", lambda root, *a: "")
    found = audit.previous_tree(tmp_path, "2026-12-20")
    assert (found["intent_left"], found["shipped"]) == (True, True)
    assert "no fleet-audit-2026-12-19 tree on this PC" in found["note"]


def _listing(monkeypatch, code: int, out: str, err: str = "") -> None:
    def gh(*args):
        assert args[:2] == ("pr", "list") and f"head:{audit.BRANCH_PREFIX}" in args
        return subprocess.CompletedProcess(args, code, out, err)

    monkeypatch.setattr(audit.sweep, "gh_for", lambda _path: gh)


def test_a_merged_audit_whose_tree_was_reaped_is_still_read(monkeypatch, tmp_path):
    """2026-12-23: the day before's audit had merged as #1206 and its tree was gone, so
    previous.json said only that no earlier audit was here."""
    rows = [
        {"number": 1230, "headRefName": "agent/fleet-audit-1223"},
        {"number": 1206, "headRefName": "agent/fleet-audit-1222", "state": "MERGED"},
    ]
    _listing(monkeypatch, 0, json.dumps(rows))
    found = audit.previous_audit(tmp_path, "2026-12-23")
    assert [row["number"] for row in found["prs"]] == [1206], "today's is not an earlier one"
    assert found["tree"] == ""


def test_earlier_prs_are_the_three_newest_bar_todays(monkeypatch, tmp_path):
    days = ("2026-12-23", "2026-12-22", "2026-12-21", "2026-12-20")
    rows = [{"number": n, "headRefName": audit.branch_of(day)} for n, day in enumerate(days)]
    _listing(monkeypatch, 0, json.dumps(rows))
    assert audit.earlier_prs(tmp_path, "2026-12-23") == rows[1:]
    assert audit.earlier_prs(tmp_path, "2026-12-24") == rows[:3], "none is today's: still three"
    _listing(monkeypatch, 0, "[]")
    assert audit.earlier_prs(tmp_path, "2026-12-23") == []


@pytest.mark.parametrize(("code", "out"), [(1, ""), (0, "not json")])
def test_earlier_audits_github_would_not_list_are_said_unreadable(monkeypatch, tmp_path, code, out):
    _listing(monkeypatch, code, out, "HTTP 502")
    assert audit.previous_audit(tmp_path, "2026-12-23")["prs"] == "unreadable: HTTP 502"


def test_earlier_prs_are_the_newest_three_before_today(monkeypatch, tmp_path):
    rows = [{"number": n, "headRefName": f"agent/fleet-audit-12{n}"} for n in (23, 22, 21, 20)]
    _listing(monkeypatch, 0, json.dumps(rows))
    assert [r["number"] for r in audit.earlier_prs(tmp_path, "2026-12-23")] == [22, 21, 20]
    assert [r["number"] for r in audit.earlier_prs(tmp_path, "2026-12-24")] == [23, 22, 21]
    _listing(monkeypatch, 0, "{}")
    assert audit.earlier_prs(tmp_path, "2026-12-23") == "unreadable: "


def test_an_audit_caught_up_late_is_still_an_earlier_one_the_next_morning(monkeypatch, tmp_path):
    """Its PR opens in the evening, which is already the next date in UTC."""
    late = {
        "number": 7,
        "headRefName": "agent/fleet-audit-1225",
        "createdAt": "2026-12-26T03:02:34Z",
    }
    _listing(monkeypatch, 0, json.dumps([late]))
    assert audit.earlier_prs(tmp_path, "2026-12-26") == [late]


def test_the_prompt_names_the_checks_to_run_before_shipping():
    """2026-12-23's audit was told to ship and of no check: #1230 merged with two public
    functions no test named, which turned main red."""
    text = audit.prompt("2026-12-23", "agent/fleet-audit-1223")
    for check in ("run-tests.py", "lint-all.py", "structure_check.py", "untested_symbols.py"):
        assert check in text
    assert text.index("untested_symbols.py") < text.index("Then ship")


def test_the_prompt_ships_an_all_clear_rather_than_ending_with_no_intent():
    """Seven audit trees on desktop-900mt6f ended with no intent and no commit: each read
    as dead to the next audit and the pass, and none was ever reaped."""
    text = audit.prompt("2026-12-20", "agent/fleet-audit-1220")
    assert "ship that too" in text and "say so in one line and stop" not in text


# --- the session ------------------------------------------------------------------------


def test_the_prompt_sends_it_to_fix_and_never_to_a_person():
    text = audit.prompt("2026-12-02", "agent/fleet-audit-1202")
    assert "agent/fleet-audit-1202" in text and audit.BUNDLE.as_posix() in text
    for must in (
        "regression test",
        "ship-intent.md",
        "logs/friction.md",
        "Never end at a report to a person",
    ):
        assert must in text


def test_cut_tree_adds_a_fresh_tree_off_origin(monkeypatch, tmp_path):
    calls = []

    def git(*args):
        calls.append(args)
        return done(0, "origin/main\n")

    monkeypatch.setattr(audit.sweep, "git_for", lambda path: git)
    tree, branch = audit.cut_tree(tmp_path, "2026-12-02")
    assert branch == "agent/fleet-audit-1202" and tree.name == "fleet-audit-2026-12-02"
    assert ("worktree", "add", "--no-track", "-b", branch, str(tree), "origin/main") in calls


def test_cut_tree_says_why_it_could_not(monkeypatch, tmp_path):
    monkeypatch.setattr(
        audit.sweep, "git_for", lambda path: lambda *a: done(128, "", "already exists")
    )
    said = audit.cut_tree(tmp_path, "2026-12-02")
    assert isinstance(said, str) and "already exists" in said


def test_write_bundle_writes_one_file_per_pc_and_the_rest(tmp_path):
    where = audit.write_bundle(
        tmp_path, [{"host": "desk/top a"}, {"error": "x"}], {"g": 1}, {"p": 2}
    )
    assert sorted(p.name for p in where.iterdir()) == [
        "desk_top_a.json",
        "github.json",
        "previous.json",
        "unknown.json",
    ]


def test_launch_runs_claude_bg_window_less_in_the_tree(monkeypatch, tmp_path):
    seen = {}

    def run(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        return done(0)

    monkeypatch.setattr(audit.shutil, "which", lambda name: "claude")
    assert audit.launch(tmp_path, "go", run).startswith("audit sent")
    assert seen["argv"][:2] == ["claude", "--bg"] and seen["argv"][-1] == "go"
    assert seen["cwd"] == tmp_path and seen["creationflags"] == audit.NO_WINDOW
    assert "AskUserQuestion" in seen["argv"]
    # 9347fab3: launched without it, the 2026-12-11 auditor patched a script through a
    # `python -` heredoc, as bypass mode's own system text advises.
    at = seen["argv"].index("--append-system-prompt")
    assert seen["argv"][at + 1] == audit.agent_tabs.system_rules(tmp_path)
    assert at < seen["argv"].index("--disallowedTools"), "the variadic flag would swallow it"
    assert (
        audit.launch(tmp_path, "go", lambda argv, **k: done(3)) == "no audit: claude --bg exited 3"
    )
    monkeypatch.setattr(audit.shutil, "which", lambda name: None)
    assert audit.launch(tmp_path, "go", run) == "no audit: claude is not on PATH"


# --- the job ----------------------------------------------------------------------------


@pytest.fixture
def job(monkeypatch, tmp_path):
    """`audit` with every outside call stubbed; returns what it did."""
    did = {"claimed": [], "finished": [], "launched": [], "bundles": []}
    monkeypatch.setattr(audit.projects_root, "projects_root", lambda root: tmp_path)
    monkeypatch.setattr(audit.fix_cycle, "mode_here", lambda ws: audit.fix_cycle.DISPATCH)
    monkeypatch.setattr(audit.agent_tabs, "is_elevated", lambda: False)
    monkeypatch.setattr(audit.fix_loop, "login_refused_here", lambda root: False)
    share = {**audit.session_budget.SHARE, audit.session_budget.AUDIT: 9}
    monkeypatch.setattr(audit.session_budget, "SHARE", share)
    monkeypatch.setattr(audit.handoff, "this_host", lambda: "desktop-a")
    monkeypatch.setattr(audit.sweep, "git_for", lambda path: lambda *a: done(0))

    class Attempt:
        won, outcome = True, "won"

    def claim(git, claim_id, kind, host, now):
        did["claimed"].append((claim_id, kind))
        return Attempt()

    monkeypatch.setattr(audit.job_claims, "claim", claim)
    monkeypatch.setattr(
        audit.job_claims,
        "finish",
        lambda git, cid, kind, host, now: did["finished"].append(cid) or True,
    )
    monkeypatch.setattr(audit, "gather", lambda root: [{"host": "desktop-a"}])
    monkeypatch.setattr(audit, "github_state", lambda root, projects, now: {"tripwires": []})
    monkeypatch.setattr(audit.devkit_project, "known_projects", lambda: ["roguelike"])
    monkeypatch.setattr(audit, "previous_audit", lambda root, today: {})
    monkeypatch.setattr(
        audit, "cut_tree", lambda root, today: (tmp_path / "tree", "agent/fleet-audit-1202")
    )
    monkeypatch.setattr(
        audit, "write_bundle", lambda tree, *a: did["bundles"].append(tree) or tree / audit.BUNDLE
    )
    monkeypatch.setattr(
        audit, "launch", lambda tree, text: did["launched"].append(tree) or f"audit sent in {tree}"
    )
    Attempt.won = True
    did["Attempt"] = Attempt
    return did


def test_the_winning_pc_claims_gathers_sends_and_marks_the_day_finished(job, tmp_path):
    line = audit.audit(tmp_path, NOW)
    assert job["claimed"] == [("audit-2026-12-02", audit.job_claims.AUDIT)]
    assert job["launched"] == [tmp_path / "tree"] and job["finished"] == ["audit-2026-12-02"]
    assert line == f"fleet audit: audit sent in {tmp_path / 'tree'} (1 PC(s))"


EASTERN = _dt.timezone(_dt.timedelta(hours=-5))


def test_a_fire_caught_up_late_claims_the_day_it_was_due(job, tmp_path):
    """5c3978fc: desktop-b9fc8vp, off at 06:30 on 2026-12-25, ran that fire at 21:45 local,
    already the 26th in UTC. It took the 26th's claim and branch, and the 26th's own fire
    then failed: "a branch named 'agent/fleet-audit-1226' already exists"."""
    audit.audit(tmp_path, _dt.datetime(2026, 12, 25, 21, 45, tzinfo=EASTERN))
    audit.audit(tmp_path, _dt.datetime(2026, 12, 26, 6, 30, tzinfo=EASTERN))
    assert [cid for cid, _ in job["claimed"]] == ["audit-2026-12-25", "audit-2026-12-26"]


def test_a_fire_caught_up_after_midnight_leaves_the_mornings_its_own_day():
    late = _dt.datetime(2026, 12, 26, 2, 0, tzinfo=EASTERN)
    assert audit.audit_day(late) == "2026-12-25"


def test_the_audits_day_begins_before_its_daily_fire():
    at = load_script("scripts/install-fleet-audit.py").DEFAULT_AT
    hours, minutes = map(int, at.split(":"))
    assert _dt.timedelta(hours=hours, minutes=minutes) > audit.DAY_STARTS


def test_main_hands_the_audit_this_pcs_local_time(monkeypatch, tmp_path):
    seen = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(audit, "audit", lambda root, now, plan: seen.append(now) or "ok")
    assert audit.main(["run"]) == 0
    assert seen[0].utcoffset() == seen[0].astimezone().utcoffset()
    assert seen[0].tzinfo is not _dt.UTC, "the UTC date is not the day the fire was due"


@pytest.mark.parametrize(("subject", "sent"), [("finished audit", False), ("claim audit", True)])
def test_a_day_this_pc_already_audited_is_not_audited_again(
    job, tmp_path, monkeypatch, subject, sent
):
    """`job_claims.claim` hands a host its own claim back even finished, for a retest. An
    unfinished one is a run that died before its launch, and is still retried."""
    held = audit.job_claims.Ref("r", "1", 0.0, f"{subject} by desktop-a at x")
    monkeypatch.setattr(audit.job_claims, "holder", lambda git, ref: held)
    line = audit.audit(tmp_path, NOW)
    assert bool(job["claimed"]) is sent and bool(job["launched"]) is sent
    assert sent or line == "fleet audit: 2026-12-02 already audited by desktop-a"


def test_a_pc_that_lost_the_claim_does_nothing(job, tmp_path):
    job["Attempt"].won, job["Attempt"].outcome = False, "lost"
    assert audit.audit(tmp_path, NOW) == "fleet audit: 2026-12-02 not claimed here (lost)"
    assert job["launched"] == [] and job["finished"] == []


def test_a_pc_whose_pass_does_not_dispatch_never_claims(job, tmp_path, monkeypatch):
    monkeypatch.setattr(audit.fix_cycle, "mode_here", lambda ws: "off")
    assert "does not dispatch" in audit.audit(tmp_path, NOW)
    assert job["claimed"] == []


def test_an_elevated_process_sends_nothing(job, tmp_path, monkeypatch):
    monkeypatch.setattr(audit.agent_tabs, "is_elevated", lambda: True)
    assert "elevated" in audit.audit(tmp_path, NOW) and job["launched"] == []
    assert job["claimed"] == [], "a claim it cannot use holds the day from every other PC"


def test_a_pc_whose_login_is_refused_leaves_the_day_to_another(job, tmp_path, monkeypatch):
    """2026-12-22: alex-pc, signed out, raced for the day's claim. Had it won, its session
    would have died at its first reply with the day marked finished on every PC."""
    monkeypatch.setattr(audit.fix_loop, "login_refused_here", lambda root: True)
    line = audit.audit(tmp_path, NOW)
    assert "login is refused" in line and "no audit" not in line, "a red run is a second row"
    assert job["claimed"] == [] and job["launched"] == [] and job["finished"] == []


def test_the_daily_session_budget_gives_the_audit_none(job, tmp_path, monkeypatch):
    share = {**audit.session_budget.SHARE, audit.session_budget.AUDIT: 0}
    monkeypatch.setattr(audit.session_budget, "SHARE", share)
    line = audit.audit(tmp_path, NOW)
    assert audit.session_budget.HELD in line and "no audit" not in line, "not a failed run"
    assert job["claimed"] == [] and job["launched"] == []


def test_a_plan_writes_the_bundle_here_and_claims_and_sends_nothing(job, tmp_path):
    line = audit.audit(tmp_path, NOW, plan=True)
    assert "--plan sends nothing" in line
    assert job["claimed"] == [] and job["launched"] == [] and job["bundles"] == [tmp_path]


def test_a_tree_that_cannot_be_cut_leaves_the_claim_to_expire_and_retry(job, tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "cut_tree", lambda root, today: "could not cut x: busy")
    assert audit.audit(tmp_path, NOW) == "fleet audit: could not cut x: busy"
    assert job["finished"] == [], "unfinished, the claim expires at its TTL and another PC retries"


def test_main_exits_red_on_a_failed_run_so_the_ledger_files_it(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(audit, "audit", lambda root, now, plan: "fleet audit: could not cut x")
    assert audit.main(["run"]) == 1
    assert (tmp_path / audit.LOG).read_text(encoding="utf-8").startswith("fleet audit: could not")
    monkeypatch.setattr(
        audit, "audit", lambda root, now, plan: "fleet audit: 2026-12-02 not claimed here (lost)"
    )
    assert audit.main(["run"]) == 0


def test_main_snapshot_prints_json(monkeypatch, capsys):
    monkeypatch.setattr(audit, "snapshot", lambda: {"host": "desktop-a"})
    assert audit.main(["snapshot"]) == 0
    assert json.loads(capsys.readouterr().out) == {"host": "desktop-a"}


def test_the_default_runners_are_window_less():
    """It runs under the scheduler: gathering goes through `fleet.spawn` and the launch
    through `sweep.run_windowless`, both of which carry `NO_WINDOW` (`test_fleet.py`,
    `test_scheduled_jobs.py`), rather than through a private copy of either."""
    assert audit.gather.__defaults__ == (audit.fleet.spawn,)
    assert audit.launch.__defaults__ == (audit.sweep.run_windowless,)


def test_the_audit_claim_has_a_ttl_that_outlives_its_launch():
    assert audit.job_claims.TTL[audit.job_claims.AUDIT] >= _dt.timedelta(hours=1)
