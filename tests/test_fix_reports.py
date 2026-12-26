"""`scripts/fix_reports.py`: the stamp a dispatch leaves and the report a fixer writes back."""

from __future__ import annotations

import datetime as _dt
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_reports
import owner_presence

NOW = _dt.datetime(2026, 9, 19, 9, 0, tzinfo=_dt.UTC)


def test_the_stamp_round_trips_and_a_missing_or_corrupt_one_reads_as_empty(tmp_path):
    assert fix_reports.read_stamp(tmp_path) == {}
    fix_reports.stamp(
        tmp_path,
        "pr:carameli:412:abc:d:dispatch",
        "1 check failing",
        NOW,
        problem="p",
        agent="codex",
    )
    assert fix_reports.read_stamp(tmp_path) == {
        "key": "pr:carameli:412:abc:d:dispatch",
        "what": "1 check failing",
        "when": "2026-09-19T09:00:00+00:00",
        "problem": "p",
        "agent": "codex",
    }
    (tmp_path / fix_reports.STAMP_FILE).write_text("{not json", encoding="utf-8")
    assert fix_reports.read_stamp(tmp_path) == {}


def test_the_issue_a_dispatch_was_sent_at_is_what_its_pr_closes_and_a_restamp_forgets_it(
    tmp_path,
):
    assert fix_reports.closing_line(tmp_path) == "", "no stamp, nothing to close"
    fix_reports.stamp(tmp_path, "nightly:carameli:9:t:d:dispatch", "n", NOW)
    assert fix_reports.closing_line(tmp_path) == ""
    fix_reports.note_on_stamp(tmp_path, fix_reports.CLOSES, "9")
    assert fix_reports.closing_line(tmp_path) == "Closes #9"
    fix_reports.note_on_stamp(tmp_path, fix_reports.CLOSES, "#9; rm -rf")
    assert fix_reports.closing_line(tmp_path) == "", "only a number is ever written out"
    fix_reports.note_on_stamp(tmp_path, fix_reports.CLOSES, "9")
    fix_reports.stamp(tmp_path, "pr:carameli:412:abc:d:dispatch", "n", NOW)
    assert fix_reports.closing_line(tmp_path) == "", "the next dispatch in the tree is not for it"


def test_a_restamp_keeps_the_mark_of_a_tree_the_pass_cut(tmp_path):
    """A fixer sent back at a fixer's branch is still on the pass's branch; one sent at a
    person's never gains the mark. Only the dispatch that cut the tree writes it."""
    fix_reports.stamp(tmp_path, "a", "n", NOW)
    assert not (tmp_path / fix_reports.ORIGIN_FILE).exists()
    (tmp_path / fix_reports.ORIGIN_FILE).write_text("fix-pass\n", encoding="utf-8")
    fix_reports.stamp(tmp_path, "b", "n", NOW)
    assert (tmp_path / fix_reports.ORIGIN_FILE).is_file()


def test_a_new_stamp_clears_the_report_an_earlier_session_left_in_the_tree(tmp_path):
    """Read against the new key, the old report marked the new dispatch blocked before
    its session had started -- and a blocked entry never expires."""
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.BLOCKED_FILE).write_text("needs a database\n", encoding="utf-8")
    # An earlier launch's record too: a tab dispatch writes none, and must not inherit it.
    (tmp_path / fix_reports.LAUNCH_FILE).write_text("{}", encoding="utf-8")
    fix_reports.stamp(tmp_path, "pr:carameli:412:new:d:dispatch", "n", NOW)
    assert fix_reports.blocked_reason(tmp_path) == ""
    assert not (tmp_path / fix_reports.LAUNCH_FILE).exists()
    assert fix_reports.read_stamp(tmp_path)["key"] == "pr:carameli:412:new:d:dispatch"


def test_a_launch_record_reads_back_as_one_line_and_its_absence_as_nothing(tmp_path):
    assert fix_reports.launch_line(tmp_path) == ""
    done = subprocess.CompletedProcess(["claude"], 2, "", "error: unknown option\n  --bg x\n")
    fix_reports.record_launch(tmp_path, ["claude", "--bg", "--", "the prompt"], done)
    assert fix_reports.launch_line(tmp_path) == "launcher exited 2: error: unknown option --bg x"
    (tmp_path / fix_reports.LAUNCH_FILE).write_text("[", encoding="utf-8")
    assert fix_reports.launch_line(tmp_path) == ""


BANNER = (
    "backgrounded · d55ca143\n  claude agents             list sessions\n"
    "  claude attach d55ca143    open in this terminal\n"
)


def test_a_launch_record_keeps_the_session_id_the_launcher_printed(tmp_path):
    """f1826e43: nothing mapped a tree to its background session, so a sweep messaged
    two sessions to reach one. The id `claude attach` takes is now in the tree's record."""
    done = subprocess.CompletedProcess(["claude"], 0, BANNER, "Starting background service\n")
    fix_reports.record_launch(tmp_path, ["claude", "--bg", "--", "p"], done)
    record = json.loads((tmp_path / fix_reports.LAUNCH_FILE).read_text(encoding="utf-8"))
    assert record["session"] == "d55ca143"


@pytest.mark.parametrize("stdout", ["", "session abc123", "error: backgrounded nothing\n"])
def test_a_launch_that_printed_no_banner_records_no_session(tmp_path, stdout):
    assert fix_reports.launched_session(stdout) == ""
    fix_reports.record_launch(
        tmp_path, ["claude", "--"], subprocess.CompletedProcess([], 1, stdout)
    )
    record = json.loads((tmp_path / fix_reports.LAUNCH_FILE).read_text(encoding="utf-8"))
    assert "session" not in record


def test_a_blocked_report_is_its_first_lines_trimmed_and_absent_is_empty(tmp_path):
    assert fix_reports.blocked_reason(tmp_path) == ""
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.BLOCKED_FILE).write_text(
        "# Blocked\n\nThe fixture needs a database the runner lacks.\n" + "x" * 900,
        encoding="utf-8",
    )
    reason = fix_reports.blocked_reason(tmp_path)
    assert reason.startswith("Blocked The fixture needs a database")
    assert len(reason) <= fix_reports.REASON_LIMIT


STEP_COMMAND = "'A','B','C'|%{$a=(Get-ScheduledTask $_).Actions[0];Enable-ScheduledTask $_}"


def test_a_blocked_reports_person_step_survives_the_cut_whole(tmp_path):
    """2026-11-22: a host-scripts fixer's admin command was cut mid-word at 400."""
    import harness_triage as triage

    assert fix_reports.PERSON_STEP == triage.PERSON_STEP, "spelled twice, held equal here"
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.BLOCKED_FILE).write_text(
        "# Blocked\n\nAccess is denied on every task. " + "why " * 120 + "\n\n"
        f"{fix_reports.PERSON_STEP} in admin PowerShell run {STEP_COMMAND}\n",
        encoding="utf-8",
    )
    reason = fix_reports.blocked_reason(tmp_path)
    assert len(reason) <= fix_reports.REASON_LIMIT
    assert reason.startswith("Blocked Access is denied")
    step = triage.person_step(triage.Item("", "", {"cause": reason}))
    assert step == f"in admin PowerShell run {STEP_COMMAND}"


def test_a_short_blocked_report_with_a_person_step_is_left_as_it_is(tmp_path):
    (tmp_path / "logs").mkdir()
    text = f"Blocked. {fix_reports.PERSON_STEP} run {STEP_COMMAND}"
    (tmp_path / fix_reports.BLOCKED_FILE).write_text(text, encoding="utf-8")
    assert fix_reports.blocked_reason(tmp_path) == text


def test_a_blocked_reports_prompt_spelled_person_step_awaits_the_person(tmp_path):
    """2026-11-22: three data-lake fixers each stopped on the same admin step, unmarked.

    The prompt's exit cannot spell `PERSON_STEP` (no quotes cross a `wt` line), so it
    names `PROMPT_PERSON_STEP`, and the report's reader turns that into the marker."""
    import harness_triage as triage

    assert not set("\"'`") & set(fix_reports.PROMPT_PERSON_STEP)
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.BLOCKED_FILE).write_text(
        "# Blocked: an admin right\n\nThe task is Administrators-owned. "
        + "why " * 120
        + f"\n\n{fix_reports.PROMPT_PERSON_STEP} in admin PowerShell run {STEP_COMMAND}\n",
        encoding="utf-8",
    )
    reason = fix_reports.blocked_reason(tmp_path)
    assert len(reason) <= fix_reports.REASON_LIMIT
    step = triage.person_step(triage.Item("", "", {"detail": f"fixer-blocked: x: {reason}"}))
    assert step == f"in admin PowerShell run {STEP_COMMAND}"


def test_a_blocked_report_naming_no_person_step_is_a_fixers_again(tmp_path):
    import harness_triage as triage

    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.BLOCKED_FILE).write_text(
        "Blocked: admin right only a person has.", encoding="utf-8"
    )
    reason = fix_reports.blocked_reason(tmp_path)
    assert triage.person_step(triage.Item("", "", {"detail": reason})) == ""


def test_waits_on_reads_the_pr_a_blocked_report_names_on_its_own_line(tmp_path):
    assert fix_reports.waits_on(tmp_path) == ""
    (tmp_path / "logs").mkdir()
    url = "https://github.com/alexandrec90/data-lake/pull/66"
    report = tmp_path / fix_reports.BLOCKED_FILE
    report.write_text(f"# Fix blocked\n\n**Waits on:** {url}\n\nIt adds the columns.\n", "utf-8")
    assert fix_reports.waits_on(tmp_path) == url
    report.write_text(f"Waits on: `{url}`.\n", encoding="utf-8")
    assert fix_reports.waits_on(tmp_path) == url
    # Prose naming a PR is not the line: only a fixer that wrote it is waiting.
    report.write_text(f"It depends on {url}, which is open.\n", encoding="utf-8")
    assert fix_reports.waits_on(tmp_path) == ""
    report.write_text("Waits on: data-lake #66\n", encoding="utf-8")
    assert fix_reports.waits_on(tmp_path) == "", "a URL, so gh can read it from anywhere"


def test_waits_on_reads_the_site_an_outage_is_at_but_no_other_github_page(tmp_path):
    """9266f124: d2runewizard.com was down, and its correct report was escalated."""
    (tmp_path / "logs").mkdir()
    report = tmp_path / fix_reports.BLOCKED_FILE
    site = "https://d2runewizard.com/api/trackers/terror-zone"
    for line in (f"Waits on: {site}", f"**Waits on:** `{site}`.", f"- Waits on: <{site}>"):
        report.write_text(f"# Blocked\n\n{line}\n\nAn outage.\n", encoding="utf-8")
        assert fix_reports.waits_on(tmp_path) == site, line
    for line in (
        "Waits on: https://github.com/o/r/issues/5",  # answers whatever became of it
        "Waits on: http://plain.example/x",
        f"{site} is down.",
    ):
        report.write_text(line + "\n", encoding="utf-8")
        assert fix_reports.waits_on(tmp_path) == "", line


def test_waited_on_reads_a_report_the_pass_has_filed_away_and_the_last_one_in_it(tmp_path):
    (tmp_path / "logs").mkdir()
    url = "https://github.com/alexandrec90/devkit/pull/"
    report = tmp_path / fix_reports.BLOCKED_FILE
    assert fix_reports.waited_on(tmp_path) == ""
    for number in ("809", "813"):
        report.write_text(f"Waits on: {url}{number}\n", encoding="utf-8")
        assert fix_reports.waited_on(tmp_path) == url + number
        fix_reports.file_away(tmp_path, fix_reports.BLOCKED_FILE)
    assert fix_reports.waits_on(tmp_path) == ""
    assert fix_reports.waited_on(tmp_path) == f"{url}813"


def listing(*entries: tuple[Path, str]) -> str:
    return "".join(
        f"worktree {path.as_posix()}\nHEAD 1\nbranch refs/heads/{branch}\n\n"
        for path, branch in entries
    )


def test_agent_trees_walks_every_worktree_of_every_checkout_on_disk(tmp_path):
    (tmp_path / "carameli").mkdir()
    tree = tmp_path / "carameli" / ".claude" / "worktrees" / "x"
    detached = tmp_path / "carameli" / ".claude" / "worktrees" / "d"
    text = listing((tmp_path / "carameli", "main"), (tree, "agent/x")) + (
        f"worktree {detached.as_posix()}\nHEAD 3\ndetached\n"
    )

    def git_for(project_dir):
        def git(*args):
            code = 0 if project_dir.name == "carameli" else 1
            return subprocess.CompletedProcess(args, code, text if code == 0 else "", "")

        return git

    found = list(fix_reports.agent_trees(tmp_path, ["carameli", "devkit", "ghost"], git_for))
    assert found == [
        ("carameli", tmp_path / "carameli", "main"),
        ("carameli", tree, "agent/x"),
        ("carameli", detached, ""),
    ]


def test_every_tree_is_read_once_with_its_stamp_and_friction(tmp_path):
    """The pass walks the trees once and reads what each holds: the stamp that matches a
    report or a dead session back to its dispatch, and the friction a session wrote."""
    (tmp_path / "carameli").mkdir()
    stamped = tmp_path / "carameli" / ".claude" / "worktrees" / "x"
    quiet = tmp_path / "carameli" / ".claude" / "worktrees" / "z"
    for tree in (stamped, quiet):
        (tree / "logs").mkdir(parents=True)
    fix_reports.stamp(stamped, "pr:carameli:412:abc:d:dispatch", "n", NOW, problem="p")
    (stamped / fix_reports.FRICTION_FILE).write_text("no .venv\n", encoding="utf-8")
    text = listing((stamped, "agent/x"), (quiet, "agent/z"))

    def git_for(_project_dir):
        return lambda *a: subprocess.CompletedProcess(a, 0, text, "")

    found = fix_reports.read_trees(tmp_path, ["carameli"], git_for)
    assert [(t.branch, t.stamp.get("problem"), t.friction) for t in found] == [
        ("agent/x", "p", ("no .venv",)),
        ("agent/z", None, ()),
    ]
    assert found[0].path == stamped and found[0].project == "carameli"


# --- what a tree says beyond a report -----------------------------------------------------


def _stamped(tree: Path, sent: _dt.datetime, agent: str = "claude") -> Path:
    (tree / "logs").mkdir(parents=True, exist_ok=True)
    fix_reports.stamp(tree, "pr:carameli:412:abc:d:dispatch", "n", sent, problem="p", agent=agent)
    return tree


def _transcript(projects: Path, tree: Path, age: _dt.timedelta, now: _dt.datetime) -> Path:
    import os

    path = fix_reports.transcript_dir(tree, projects) / "s.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    began = (now - age).isoformat()
    path.write_text(f'{{"type": "user", "timestamp": "{began}"}}\n', encoding="utf-8")
    when = (now - age).timestamp()
    os.utime(path, (when, when))
    return path


def test_the_transcript_dir_is_claude_codes_slug_of_the_tree(tmp_path):
    tree = Path(r"C:\Users\a\vs-code\devkit\.claude\worktrees\fix-vendored-0920")
    assert fix_reports.transcript_dir(tree, tmp_path) == (
        tmp_path / "C--Users-a-vs-code-devkit--claude-worktrees-fix-vendored-0920"
    )


def test_a_launch_the_launcher_refused_never_started_without_waiting_out_the_grace(tmp_path):
    """0927-2's launcher exited 1 ("Couldn't reach the background service"), and the pass
    held every ledger send behind it as a working devkit session for two iterations while
    the backlog grew 7 -> 8 -> 9: the grace is for a session starting, not one refused."""
    now = _dt.datetime.now(_dt.UTC)
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=2))
    failed = subprocess.CompletedProcess(["claude", "--bg", "p"], 1, "", "Couldn't reach it")
    assert not fix_reports.launch_refused(tree), "no record yet"
    fix_reports.record_launch(tree, ["claude", "--bg", "p"], failed)
    assert fix_reports.launch_refused(tree)
    assert fix_reports.session_state(tree, now, tmp_path / "projects") == (
        fix_reports.NEVER_STARTED,
        "",
    )
    started = subprocess.CompletedProcess(["claude", "--bg", "p"], 0, "session abc", "")
    fix_reports.record_launch(tree, ["claude", "--bg", "p"], started)
    assert fix_reports.session_state(tree, now, tmp_path / "projects")[0] == fix_reports.WORKING


def _claude_config(tmp_path, projects) -> Path:
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"projects": projects}), encoding="utf-8")
    return config


def test_a_checkout_is_trusted_by_its_own_answer_alone(tmp_path):
    """Claude Code keys its answers by directory, forward-slashed. A session tree under a
    checkout is covered by the checkout's own yes, and by nothing above it: with
    'C:/Users/alexa/vs-code' accepted and no entry for host-scripts, Claude Code 2.1.330
    refused four after-merge sessions there in 13 hours (2026-11-20/21), while this read
    called host-scripts trusted -- so nothing filed the person's step."""
    root = tmp_path / "vs-code"
    accepted = {"hasTrustDialogAccepted": True}
    config = _claude_config(
        tmp_path,
        {
            root.as_posix(): accepted,
            (tmp_path / "other").as_posix(): {"hasTrustDialogAccepted": False},
            (root / "own").as_posix(): accepted,
        },
    )
    assert fix_reports.trusted(root / "own", config)
    assert not fix_reports.trusted(root / "host-scripts", config)
    assert not fix_reports.trusted(tmp_path / "other", config)
    assert not fix_reports.trusted(tmp_path / "elsewhere", config)


def test_a_checkout_declined_under_a_trusted_parent_is_not_trusted(tmp_path):
    """Its own `False` is what any first visit writes, and the parent's yes does not
    reach a session started under it; the listing here is this workstation's shape."""
    root = tmp_path / "vs-code"
    config = _claude_config(
        tmp_path,
        {
            root.as_posix(): {"hasTrustDialogAccepted": True},
            (root / "photolab").as_posix(): {"hasTrustDialogAccepted": False},
        },
    )
    assert not fix_reports.trusted(root / "photolab", config)


@pytest.mark.parametrize("text", ["not json", "[]", '{"projects": 3}'])
def test_a_config_that_cannot_say_is_not_trust(tmp_path, text):
    config = tmp_path / ".claude.json"
    config.write_text(text, encoding="utf-8")
    assert not fix_reports.trusted(tmp_path, config)
    assert not fix_reports.trusted(tmp_path, tmp_path / "gone.json")


def test_trust_answers_the_prompt_for_a_checkout_and_keeps_everything_else(tmp_path):
    """ "run `claude` in <checkout> once and accept the trust prompt" stood on the tray as
    a person's step 8 times: the pass writes the same answer the prompt would."""
    checkout = tmp_path / "vs-code" / "photolab"
    (checkout / ".git").mkdir(parents=True)
    config = _claude_config(
        tmp_path, {checkout.as_posix(): {"hasTrustDialogAccepted": False, "history": [1]}}
    )
    raw = json.loads(config.read_text(encoding="utf-8"))
    config.write_text(json.dumps({**raw, "numStartups": 7}), encoding="utf-8")
    assert fix_reports.trust(checkout, config)
    assert fix_reports.trusted(checkout, config)
    written = json.loads(config.read_text(encoding="utf-8"))
    assert written["numStartups"] == 7
    assert written["projects"][checkout.as_posix()] == {
        "hasTrustDialogAccepted": True,
        "history": [1],
    }
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == [".claude.json"]


def test_trust_adds_an_entry_for_a_checkout_the_config_never_saw(tmp_path):
    checkout = tmp_path / "new-project"
    (checkout / ".git").mkdir(parents=True)
    config = tmp_path / ".claude.json"
    config.write_text("{}", encoding="utf-8")
    assert fix_reports.trust(checkout, config)
    assert fix_reports.trusted(checkout, config)


@pytest.mark.parametrize("text", ["not json", "[]"])
def test_trust_writes_nothing_over_a_config_it_cannot_read(tmp_path, text):
    checkout = tmp_path / "x"
    (checkout / ".git").mkdir(parents=True)
    config = tmp_path / ".claude.json"
    config.write_text(text, encoding="utf-8")
    assert not fix_reports.trust(checkout, config)
    assert config.read_text(encoding="utf-8") == text
    assert not fix_reports.trust(checkout, tmp_path / "gone.json")
    assert not (tmp_path / "gone.json").exists()


def test_trust_answers_only_for_a_git_checkout(tmp_path):
    config = _claude_config(tmp_path, {})
    assert not fix_reports.trust(tmp_path / "not-a-checkout", config)
    assert json.loads(config.read_text(encoding="utf-8")) == {"projects": {}}


def test_the_config_is_where_claude_code_reads_it(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert fix_reports.claude_config() == tmp_path / ".claude.json"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert fix_reports.claude_config() == Path.home() / ".claude.json"


def test_a_launch_refused_for_an_untrusted_checkout_is_its_own_dead_state(tmp_path):
    """10a9810d, 18e737b9: `claude --bg` exits 1 in a checkout nobody trusted, a step only
    a person can take, so it is told apart from a launcher that failed on its own."""
    now = _dt.datetime.now(_dt.UTC)
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=2))
    said = (
        "Workspace not trusted. Run `claude` in C:\\x once and accept the trust prompt, then retry."
    )
    assert fix_reports.untrusted(said) and not fix_reports.untrusted("Couldn't reach it")
    refused = subprocess.CompletedProcess(["claude", "--bg", "p"], 1, "", said)
    fix_reports.record_launch(tree, ["claude", "--bg", "p"], refused)
    assert fix_reports.launch_untrusted(tree)
    assert fix_reports.session_state(tree, now, tmp_path / "projects") == (
        fix_reports.UNTRUSTED,
        "",
    )
    assert fix_reports.UNTRUSTED in fix_reports.DEAD
    other = subprocess.CompletedProcess(["claude", "--bg", "p"], 1, "", "Couldn't reach it")
    fix_reports.record_launch(tree, ["claude", "--bg", "p"], other)
    assert not fix_reports.launch_untrusted(tree)
    (tree / fix_reports.LAUNCH_FILE).unlink()
    assert not fix_reports.launch_untrusted(tree), "no record, no refusal"


def test_a_session_is_working_done_or_dead(tmp_path):
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=10))
    assert fix_reports.session_state(tree, now, projects) == (fix_reports.WORKING, ""), (
        "in its grace"
    )
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(hours=1))
    assert fix_reports.session_state(tree, now, projects)[0] == fix_reports.NEVER_STARTED
    log = _transcript(projects, tree, _dt.timedelta(minutes=5), now)
    assert fix_reports.session_state(tree, now, projects) == (fix_reports.WORKING, str(log))
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(hours=4))
    log = _transcript(projects, tree, _dt.timedelta(hours=2), now)
    assert fix_reports.session_state(tree, now, projects)[0] == fix_reports.NO_OUTCOME
    (tree / "logs" / "ship-intent.md").write_text("S\n", encoding="utf-8")
    assert fix_reports.session_state(tree, now, projects) == (fix_reports.DONE, str(log))


def test_a_session_last_heard_before_the_machine_started_was_stopped_by_it(tmp_path):
    """No process outlives a restart, so the 90-minute quiet is not waited out: the three
    fixers a power-off killed on 2026-09-30 were each filed as a dead fixer instead."""
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=10))
    log = _transcript(projects, tree, _dt.timedelta(minutes=5), now)
    booted = now - _dt.timedelta(minutes=2)
    assert fix_reports.session_state(tree, now, projects, booted) == (
        fix_reports.INTERRUPTED,
        str(log),
    )
    assert fix_reports.INTERRUPTED in fix_reports.DEAD
    assert fix_reports.session_state(tree, now, projects)[0] == fix_reports.WORKING, "unknown"
    earlier = now - _dt.timedelta(minutes=8)
    assert fix_reports.session_state(tree, now, projects, earlier)[0] == fix_reports.WORKING, (
        "it spoke after the boot"
    )
    later = now + _dt.timedelta(minutes=1)
    assert fix_reports.session_state(tree, now, projects, later)[0] == fix_reports.WORKING, (
        "a boot past the pass's own clock is not one it can judge by"
    )
    (tree / "logs" / "ship-intent.md").write_text("S\n", encoding="utf-8")
    assert fix_reports.session_state(tree, now, projects, booted)[0] == fix_reports.DONE


def test_a_session_sent_just_before_a_restart_never_spoke_and_was_stopped_by_it(tmp_path):
    now = _dt.datetime.now(_dt.UTC)
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=10))
    booted = now - _dt.timedelta(minutes=2)
    projects = tmp_path / "projects"
    assert fix_reports.session_state(tree, now, projects, booted) == (fix_reports.INTERRUPTED, "")
    refused = subprocess.CompletedProcess(["claude", "--bg", "p"], 1, "", "Couldn't reach it")
    fix_reports.record_launch(tree, ["claude", "--bg", "p"], refused)
    assert fix_reports.session_state(tree, now, projects, booted)[0] == fix_reports.NEVER_STARTED


def _reply(when: _dt.datetime, error: str = "") -> str:
    """An assistant record as Claude Code writes one; with `error`, its synthetic API-error
    reply -- `Login expired - Please run /login` is `fix_reports.LOGIN_REFUSED`."""
    failed = f', "error": "{error}", "isApiErrorMessage": true' if error else ""
    return f'{{"type": "assistant", "timestamp": "{when.isoformat()}"{failed}}}\n'


def test_a_session_refused_at_login_is_logged_out_without_waiting_out_the_quiet(tmp_path):
    """social-scraper #90 and #91's fixers each ended at their first turn on 2026-10-18 on
    Claude Code's `Login expired` reply, and were judged by silence: working for 90
    minutes, then filed as fixers that ended without an outcome."""
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=10))
    log = _transcript(projects, tree, _dt.timedelta(minutes=9), now)
    assert not fix_reports.login_refused(log), "no reply yet"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(_reply(now - _dt.timedelta(minutes=9), fix_reports.LOGIN_REFUSED))
        handle.write('{"type": "cost-state"}\n')
    assert fix_reports.login_refused(log)
    assert fix_reports.session_state(tree, now, projects) == (fix_reports.LOGGED_OUT, str(log))
    assert fix_reports.LOGGED_OUT in fix_reports.DEAD
    (tree / "logs" / "ship-intent.md").write_text("S\n", encoding="utf-8")
    assert fix_reports.session_state(tree, now, projects)[0] == fix_reports.DONE, "an outcome wins"


def test_a_session_whose_last_reply_was_the_api_unreachable_is_offline(tmp_path):
    """1f71e4cf and three before it: ledger fixers that ended on "API Error: Can't reach
    the API server -- check your internet or DNS (ENOTFOUND)" during a night without DNS."""
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=10))
    log = _transcript(projects, tree, _dt.timedelta(minutes=9), now)
    assert not fix_reports.api_unreachable(log), "no reply yet"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(
            f'{{"type": "assistant", "timestamp": "{(now - _dt.timedelta(minutes=9)).isoformat()}", '
            f'"error": "server_error", "apiError": "{fix_reports.API_UNREACHABLE}", '
            '"isApiErrorMessage": true}\n'
        )
        handle.write('{"type": "cost-state"}\n')
    assert fix_reports.api_unreachable(log)
    assert not fix_reports.login_refused(log)
    assert fix_reports.session_state(tree, now, projects) == (fix_reports.OFFLINE, str(log))
    assert fix_reports.OFFLINE in fix_reports.DEAD


HOOK_SAID = (
    '[python "C:/Users/Administrator/vs-code/devkit/scripts/task_slug.py"]: '
    "C:\\Python314\\python.exe: can't open file 'task_slug.py': [Errno 13] Permission denied"
)


def _hook_refused(when: _dt.datetime, said: str = HOOK_SAID, ending: bool = True) -> str:
    """The `system` row Claude Code writes for a prompt a UserPromptSubmit hook refused."""
    record: dict = {
        "type": "system",
        "subtype": "informational",
        "timestamp": when.isoformat(),
        "content": f"UserPromptSubmit operation blocked by hook:\n{said}\r\n\n\nOriginal prompt: x",
    }
    if ending:
        record["promptSubmitEnding"] = {"ending": {"kind": fix_reports.HOOK_REFUSED}}
    return json.dumps(record) + "\n"


def test_a_session_whose_prompt_a_hook_refused_is_hook_blocked_at_once(tmp_path):
    """2a1ea923, 31ba56f2 and 18 more on 2026-12-01: every dispatched fixer's prompt was
    refused by a user-level hook naming a script this user could not read, and each was
    judged by silence -- working for 90 minutes, then a fixer with no outcome."""
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=10))
    log = _transcript(projects, tree, _dt.timedelta(minutes=9), now)
    assert fix_reports.hook_refusal(log) == ""
    with log.open("a", encoding="utf-8") as handle:
        handle.write(_hook_refused(now - _dt.timedelta(minutes=9)))
        handle.write('{"type": "cost-state"}\n')
    assert fix_reports.hook_refusal(log) == HOOK_SAID
    assert fix_reports.session_state(tree, now, projects) == (fix_reports.HOOK_BLOCKED, str(log))
    assert fix_reports.HOOK_BLOCKED in fix_reports.DEAD


def test_a_hook_refusal_is_read_from_its_content_where_no_ending_is_recorded(tmp_path):
    log = tmp_path / "s.jsonl"
    log.write_text(_hook_refused(_dt.datetime.now(_dt.UTC), ending=False), encoding="utf-8")
    assert fix_reports.hook_refusal(log) == HOOK_SAID


def test_a_hook_refusal_naming_nothing_still_reads_as_one(tmp_path):
    log = tmp_path / "s.jsonl"
    log.write_text(_hook_refused(_dt.datetime.now(_dt.UTC), said=""), encoding="utf-8")
    assert fix_reports.hook_refusal(log) == "a UserPromptSubmit hook refused the prompt"


def test_refused_by_hook_reads_one_system_row_and_ignores_any_other():
    row = json.loads(_hook_refused(_dt.datetime.now(_dt.UTC)))
    assert fix_reports.refused_by_hook(row) == HOOK_SAID
    assert fix_reports.refused_by_hook({"type": "system", "content": "Compacted"}) == ""
    assert fix_reports.refused_by_hook({"type": "system", "promptSubmitEnding": "x"}) == ""


def test_a_reply_after_a_hook_refusal_is_not_hook_blocked(tmp_path):
    """A later prompt the session got through: its last reply is what counts."""
    now = _dt.datetime.now(_dt.UTC)
    log = tmp_path / "s.jsonl"
    log.write_text(_hook_refused(now) + _reply(now), encoding="utf-8")
    assert fix_reports.hook_refusal(log) == ""
    assert fix_reports.hook_refusal(tmp_path / "missing.jsonl") == ""


def test_a_reply_after_an_unreachable_api_is_not_offline(tmp_path):
    """A blip the session recovered from: its last reply is what counts."""
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=10))
    log = _transcript(projects, tree, _dt.timedelta(minutes=9), now)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(
            f'{{"type": "assistant", "apiError": "{fix_reports.API_UNREACHABLE}", '
            '"isApiErrorMessage": true}\n'
        )
        handle.write(_reply(now - _dt.timedelta(minutes=8)))
    assert not fix_reports.api_unreachable(log)


def test_the_boot_is_read_off_the_machine_and_unknown_where_it_cannot_be(monkeypatch):
    now = _dt.datetime.now(_dt.UTC)
    booted = fix_reports.booted_at(now)
    # What the machine can answer from, not what it calls itself: the POSIX rehearsal is
    # a Windows host reporting `linux`, with no `/proc/uptime` to read.
    if sys.platform == "win32" or Path("/proc/uptime").is_file():
        assert booted is not None and booted < now
    monkeypatch.setattr(fix_reports, "_uptime", lambda: 90.0)
    assert fix_reports.booted_at(now) == now - _dt.timedelta(seconds=90)
    monkeypatch.setattr(fix_reports, "_uptime", lambda: None)
    assert fix_reports.booted_at(now) is None


# The two records 0929-7's transcript held around its early ship, as Claude Code writes
# them: the Bash result that started the suite, and the notification that it ended.
LAUNCH = (
    '{"type":"user","message":{"content":[{"type":"tool_result","content":"Command running '
    'in background with ID: b172nyn6g. Output is being written to: C:\\\\t.output"}]}}\n'
)
NOTIFY = (
    '{"type":"user","message":{"content":"<task-notification>\\n<task-id>b172nyn6g'
    '</task-id>\\n<status>killed</status>"}}\n'
)


def test_a_session_waiting_on_its_own_background_task_is_not_done_with_an_intent(tmp_path):
    """8d2f56f5: 0929-7 wrote its intent, started the suite in the background and ended
    its turn to wait for it. `claude agents` listed it idle, so the 21:30 pass shipped
    the tree mid-test, and the commit carried a test that hung."""
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=30))
    log = _transcript(projects, tree, _dt.timedelta(minutes=17), now)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(LAUNCH)
    (tree / "logs" / "ship-intent.md").write_text("S\n", encoding="utf-8")
    assert fix_reports.pending_tasks(log) == {"b172nyn6g"}
    assert fix_reports.awaiting_task(tree, now, projects)
    assert fix_reports.session_state(tree, now, projects) == (fix_reports.WORKING, str(log))

    # Gone quiet past QUIET_AFTER with the task still out: stopped mid-task, not waiting.
    later = now + fix_reports.QUIET_AFTER + _dt.timedelta(minutes=18)
    assert not fix_reports.awaiting_task(tree, later, projects)
    assert fix_reports.session_state(tree, later, projects)[0] == fix_reports.DONE

    with log.open("a", encoding="utf-8") as handle:
        handle.write(NOTIFY)
    assert fix_reports.pending_tasks(log) == frozenset()
    assert not fix_reports.awaiting_task(tree, now, projects)
    assert fix_reports.session_state(tree, now, projects) == (fix_reports.DONE, str(log))


def test_a_live_session_waiting_past_the_quiet_bound_is_working_not_dead(tmp_path):
    """807cd4ac: a QA session backgrounded the two-hour wait for a free PC its brief asks
    for, and was filed as dead at 90 minutes, eight before its notice woke it."""
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(hours=8))
    live = frozenset({"s"})

    def waiting(age: _dt.timedelta) -> None:
        log = _transcript(projects, tree, age, now)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(LAUNCH)

    def state(ids: frozenset[str] = live, booted: _dt.datetime | None = None) -> str:
        return fix_reports.session_state(tree, now, projects, booted, live=ids)[0]

    waiting(_dt.timedelta(minutes=110))
    assert state() == fix_reports.WORKING
    assert state(frozenset()) == fix_reports.NO_OUTCOME, "its process is gone: stopped mid-task"
    assert state(frozenset({"another"})) == fix_reports.NO_OUTCOME
    assert state(booted=now - _dt.timedelta(minutes=5)) == fix_reports.INTERRUPTED
    intent = tree / "logs" / "ship-intent.md"
    intent.write_text("S\n", encoding="utf-8")
    assert state() == fix_reports.WORKING, "an intent left before its last task came back"
    intent.unlink()

    # A task that never ends does not hold its tree for ever.
    waiting(fix_reports.TASK_HOLD + _dt.timedelta(minutes=1))
    assert state() == fix_reports.NO_OUTCOME
    # Alive with nothing out is a session that stopped without an outcome.
    _transcript(projects, tree, _dt.timedelta(minutes=110), now)
    assert state() == fix_reports.NO_OUTCOME


def test_waiting_needs_a_task_out_and_allows_a_live_session_longer(tmp_path):
    now = _dt.datetime.now(_dt.UTC)
    log = _transcript(tmp_path / "p", tmp_path / "t", _dt.timedelta(minutes=110), now)
    assert not fix_reports.waiting(log, now, frozenset({"s"})), "no task out"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(LAUNCH)
    assert fix_reports.waiting(log, now, frozenset({"s"}))
    assert not fix_reports.waiting(log, now)
    assert not fix_reports.waiting(None, now, frozenset({"s"}))
    assert not fix_reports.waiting(tmp_path / "missing" / "s.jsonl", now, frozenset({"s"}))


def test_the_wait_a_brief_asks_for_fits_inside_the_hold():
    """The two bounds disagreed: a brief said wait 120 minutes, the judge allowed 90."""
    asked = re.search(r"--wait-minutes (\d+)", owner_presence.rule("python", "x"))
    assert asked and _dt.timedelta(minutes=int(asked[1])) < fix_reports.TASK_HOLD


def test_a_call_moved_to_the_background_is_a_task_out_until_it_reports(tmp_path):
    """fbf4aebc: the prompt tells a fixer it may end its turn on one, so the pass must see
    it. A result that only quotes the words names no task."""
    log = tmp_path / "s.jsonl"
    moved = "was moved to the background (ID: b0ysilsms). Output is being written to x."
    timed_out = f"Command did not complete within its 600s timeout and {moved}"
    for said in (f"Command {moved}", timed_out):
        log.write_text(json.dumps({"content": said}) + "\n", encoding="utf-8")
        assert fix_reports.pending_tasks(log) == {"b0ysilsms"}
    with log.open("a", encoding="utf-8") as handle:
        handle.write("<task-id>b0ysilsms</task-id>\n")
    assert fix_reports.pending_tasks(log) == frozenset()
    log.write_text(json.dumps({"content": f'x = "{timed_out}"'}) + "\n", encoding="utf-8")
    assert fix_reports.pending_tasks(log) == frozenset()


def test_a_task_quoted_from_another_sessions_transcript_is_not_this_ones(tmp_path):
    """1223-7 read a QA session's transcript to judge a `poll` row, and the seven launches
    quoted in it held its finished tree from shipping for `QUIET_AFTER`."""
    log = tmp_path / "s.jsonl"
    printed = f"L207 RESULT: Command running in background with ID: b6sxhb27u. Output\n{LAUNCH}"
    row = {"type": "tool_result", "content": printed}
    log.write_text(json.dumps({"message": {"content": [row]}}) + "\n", encoding="utf-8")
    assert fix_reports.pending_tasks(log) == frozenset()


def test_a_call_that_printed_before_it_was_moved_is_still_a_task_out(tmp_path):
    """Its output comes first in the result, so only the record's own field names it."""
    log = tmp_path / "s.jsonl"
    said = "tests/a.py ...\nCommand was moved to the background (ID: bpp7a4nu9). Output"
    row = {"content": said, "toolUseResult": {"backgroundTaskId": "bpp7a4nu9"}}
    log.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert fix_reports.pending_tasks(log) == {"bpp7a4nu9"}


def test_a_task_the_session_stopped_itself_is_not_still_out(tmp_path):
    """1c591e27: a QA session ended its own wait with `TaskStop`, which sends no
    notification, and its finished tree was held from shipping for `QUIET_AFTER`."""
    log = tmp_path / "s.jsonl"
    said = {"message": "Successfully stopped task: b172nyn6g (until ! ssh x)"}
    stopped = json.dumps({"type": "user", "toolUseResult": said}) + "\n"
    log.write_text(LAUNCH + stopped, encoding="utf-8")
    assert fix_reports.pending_tasks(log) == frozenset()
    # Only read about in another transcript, the stop is not this session's.
    log.write_text(LAUNCH + json.dumps({"content": stopped}) + "\n", encoding="utf-8")
    assert fix_reports.pending_tasks(log) == {"b172nyn6g"}


def test_only_the_stamped_live_session_is_asked_about_background_tasks(tmp_path):
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    assert not fix_reports.awaiting_task(tmp_path / "unstamped", now, projects)
    assert fix_reports.pending_tasks(tmp_path / "missing.jsonl") == frozenset()
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(minutes=30))
    log = _transcript(projects, tree, _dt.timedelta(minutes=17), now)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(LAUNCH)
    fix_reports.note_on_stamp(tree, "dead", "never started")
    assert not fix_reports.awaiting_task(tree, now, projects), "a session judged dead"


def test_the_stamped_session_is_told_from_another_session_in_the_same_tree(tmp_path):
    """The first supervised run sent a fixer into a worktree an interactive session also
    lived in, and judged the fixer by the interactive session's transcript -- the newest
    file there. The dispatched session is the first one to start after the stamp."""
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(hours=2))
    folder = fix_reports.transcript_dir(tree, projects)
    folder.mkdir(parents=True)
    resident = folder / "resident.jsonl"
    resident.write_text(
        f'{{"timestamp": "{(now - _dt.timedelta(days=1)).isoformat()}"}}\n'
        f'{{"timestamp": "{(now - _dt.timedelta(minutes=5)).isoformat()}"}}\n',
        encoding="utf-8",
    )
    fixer = folder / "fixer.jsonl"
    fixer.write_text(
        '{"type": "file-history-snapshot"}\n'
        f'{{"type": "user", "timestamp": "{(now - _dt.timedelta(hours=2)).isoformat()}"}}\n',
        encoding="utf-8",
    )
    import os

    old = (now - _dt.timedelta(hours=2)).timestamp()
    os.utime(fixer, (old, old))
    sent = now - _dt.timedelta(hours=2)
    assert fix_reports.session_transcript(tree, sent, projects) == fixer
    assert fix_reports.newest_transcript(tree, projects) == resident, "the resident spoke last"
    assert fix_reports.session_state(tree, now, projects) == (fix_reports.NO_OUTCOME, str(fixer))
    assert fix_reports.active_transcript(tree, now, projects) == resident
    assert fix_reports.active_transcript(tree, now + _dt.timedelta(hours=3), projects) is None
    assert fix_reports.started_at(tmp_path / "missing.jsonl") is None


def test_bookkeeping_appended_after_a_session_ended_is_not_the_session_speaking(tmp_path):
    """`claude stop` appends `last-prompt`/`cost-state` rows to a finished session's file,
    which refreshed its mtime and held its tree as "a session is working in" for another
    90 minutes. Activity is the last record that carries a `timestamp`."""
    now = _dt.datetime.now(_dt.UTC)
    projects = tmp_path / "projects"
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(hours=4))
    log = _transcript(projects, tree, _dt.timedelta(hours=2), now)
    with log.open("a", encoding="utf-8") as handle:
        handle.write('{"type": "last-prompt", "sessionId": "s"}\n{"type": "cost-state"}\n')
    assert fix_reports.last_spoke(log) == now - _dt.timedelta(hours=2)
    assert fix_reports.active_transcript(tree, now, projects) is None
    assert fix_reports.session_state(tree, now, projects) == (fix_reports.NO_OUTCOME, str(log))


def test_the_last_record_is_found_past_a_line_split_by_the_read_window(tmp_path, monkeypatch):
    now = _dt.datetime.now(_dt.UTC)
    path = tmp_path / "s.jsonl"
    path.write_text(
        f'{{"type": "user", "timestamp": "{now.isoformat()}", "pad": "{"x" * 400}"}}\n'
        '{"type": "last-prompt"}\nnot json\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(fix_reports, "TAIL_BYTES", 100)
    assert fix_reports.last_spoke(path) is not None, "falls back to the file's mtime"
    monkeypatch.setattr(fix_reports, "TAIL_BYTES", 10_000)
    assert fix_reports.last_spoke(path) == now
    assert fix_reports.last_spoke(tmp_path / "missing.jsonl") is None


# The record Claude Code wrote as each of 2026-10-18's five dead fixers' only reply.
REFUSED_REPLY = json.dumps(
    {
        "type": "assistant",
        "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Login expired"}]},
        "error": fix_reports.LOGIN_REFUSED,
        "isApiErrorMessage": True,
    }
)


def test_a_transcript_whose_last_reply_is_a_refused_login_says_so(tmp_path):
    """2621edbf, 5eae232b, 8c96282b, b50ced67, 742cfe40: each read as a fixer that died."""
    path = tmp_path / "s.jsonl"
    path.write_text(
        '{"type": "user", "message": {"content": "fix it"}}\n'
        f"{REFUSED_REPLY}\n"
        '{"type": "system", "subtype": "turn_duration"}\n{"type": "last-prompt"}\nnot json\n',
        encoding="utf-8",
    )
    assert fix_reports.login_refused(path)


def test_a_refused_login_the_session_got_past_or_another_api_error_is_not_one(tmp_path):
    later = tmp_path / "later.jsonl"
    reply = '{"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}}'
    later.write_text(f"{REFUSED_REPLY}\n{reply}\n", encoding="utf-8")
    assert not fix_reports.login_refused(later), "only the last reply speaks"
    other = tmp_path / "other.jsonl"
    other.write_text(
        json.dumps({"type": "assistant", "error": "rate_limit", "isApiErrorMessage": True}),
        encoding="utf-8",
    )
    assert not fix_reports.login_refused(other)
    silent = tmp_path / "silent.jsonl"
    silent.write_text('{"type": "user"}\n', encoding="utf-8")
    assert not fix_reports.login_refused(silent)
    assert not fix_reports.login_refused(tmp_path / "missing.jsonl")


def test_a_session_judged_once_or_one_that_leaves_no_transcript_is_not_judged(tmp_path):
    now = _dt.datetime.now(_dt.UTC)
    tree = _stamped(tmp_path / "t", now - _dt.timedelta(hours=4), agent="codex")
    assert fix_reports.session_state(tree, now, tmp_path) == ("", ""), "a Codex tab has a person"
    tree = _stamped(tmp_path / "u", now - _dt.timedelta(hours=4))
    fix_reports.note_on_stamp(tree, "dead", "never started")
    assert fix_reports.session_state(tree, now, tmp_path) == ("", "")
    assert fix_reports.session_state(tmp_path / "nothing", now, tmp_path) == ("", "")


def test_friction_lines_drop_markup_and_blanks_and_filing_away_reads_them_once(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.FRICTION_FILE).write_text(
        "# Friction\n\n- the evidence dir was empty\n* 2. no .venv in the tree\n", encoding="utf-8"
    )
    assert fix_reports.friction_lines(tmp_path) == (
        "the evidence dir was empty",
        "no .venv in the tree",
    ), "a heading is not a thing the harness cost"
    fix_reports.file_away(tmp_path, fix_reports.FRICTION_FILE)
    assert fix_reports.friction_lines(tmp_path) == ()
    assert (tmp_path / "logs" / "friction.filed.md").exists()
    fix_reports.file_away(tmp_path, fix_reports.FRICTION_FILE)  # nothing there: no error


def test_a_friction_line_that_opens_on_a_date_or_a_number_keeps_it(tmp_path):
    """Stripping list markers as a set of characters ate `- 2026-10-10, desktop-ml5f3pj:`
    down to `, desktop-ml5f3pj:`, and the 2026-10-11 rehearsal would have filed that."""
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.FRICTION_FILE).write_text(
        "- 2026-10-10, desktop-ml5f3pj: collectors overlapped\n- 3 sessions waited\n",
        encoding="utf-8",
    )
    assert fix_reports.friction_lines(tmp_path) == (
        "2026-10-10, desktop-ml5f3pj: collectors overlapped",
        "3 sessions waited",
    )


def test_a_label_over_listed_entries_is_not_an_entry(tmp_path):
    """b25fcfe9: the file opened on `supervise-fix-pass`, the bare name of what the session
    was doing, over two bulleted reports, and the label was filed as a third report. In
    a file that lists its entries, only the items are entries; a wrapped tail goes too."""
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.FRICTION_FILE).write_text(
        "supervise-fix-pass\n"
        "- `claude stop c476bac3` refused twice\n"
        "  with a wrapped tail\n"
        "1) the rehearsal was not run\n",
        encoding="utf-8",
    )
    assert fix_reports.friction_lines(tmp_path) == (
        "`claude stop c476bac3` refused twice",
        "the rehearsal was not run",
    )


def test_a_file_of_plain_lines_is_one_entry_per_line(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.FRICTION_FILE).write_text(
        "the evidence dir was empty\n\nno .venv in the tree\n", encoding="utf-8"
    )
    assert fix_reports.friction_lines(tmp_path) == (
        "the evidence dir was empty",
        "no .venv in the tree",
    )


def test_a_line_the_tree_already_had_filed_is_not_read_again(tmp_path):
    """a174d816: the session wrote its friction file whole after the pass had filed the
    first copy away, so the same line came back, was filed a second time, and reopened a
    group already retired with its fix as a recurrence. A new line beside it still reads."""
    (tmp_path / "logs").mkdir()
    friction = tmp_path / fix_reports.FRICTION_FILE
    friction.write_text("- no .venv in the tree\n", encoding="utf-8")
    fix_reports.file_away(tmp_path, fix_reports.FRICTION_FILE)
    friction.write_text("- no .venv in the tree\n- the rehearsal exited 1\n", encoding="utf-8")
    assert fix_reports.friction_lines(tmp_path) == ("the rehearsal exited 1",)
    friction.write_text("* no .venv in the tree\n", encoding="utf-8")  # markup aside, same
    assert fix_reports.friction_lines(tmp_path) == ()


def test_a_line_about_claude_codes_worktree_guard_is_not_filed(tmp_path):
    """ced1c085: the guard is Claude Code's, `.claude/rules/engineering.md` already says
    so and names the spellings that pass it, and `session_friction` never files its
    refusals -- but written into a friction file, one still became a group to retire."""
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.FRICTION_FILE).write_text(
        "- a compound Bash line was refused by Claude Code's worktree isolation guard as "
        '"names git in a form too complex to verify"; PowerShell ran it\n'
        "- the command cannot be shown not to be git\n"
        "- `harness_triage.py --resolve-like` crashed on a group with no host\n",
        encoding="utf-8",
    )
    assert fix_reports.friction_lines(tmp_path) == (
        "`harness_triage.py --resolve-like` crashed on a group with no host",
    )


def test_a_line_about_the_powershell_tools_protected_path_check_is_not_filed(tmp_path):
    """9a2a5478: Claude Code's PowerShell tool refused an `rm` inside `docker exec`'s
    `sh -c` text as a host path. Nothing in devkit changes what it accepts, and
    `.claude/rules/engineering.md` now names the spelling that passes it."""
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.FRICTION_FILE).write_text(
        '- PowerShell `docker exec ... mutmut-probe sh -c "rm -rf mutants; ..."` refused: '
        "\"Remove-Item on system path '/work' is blocked. This path is protected from "
        'removal." The `rm` ran inside a container, not on the host\n'
        "- `run-tests.py --changed` skipped its only target\n",
        encoding="utf-8",
    )
    assert fix_reports.friction_lines(tmp_path) == (
        "`run-tests.py --changed` skipped its only target",
    )


def test_the_rule_names_the_spelling_that_passes_both_tools():
    """The filter above is only honest while the rule carries the way past the refusal."""
    root = Path(__file__).resolve().parents[1]
    rule = (root / ".claude/rules/engineering.md").read_text(encoding="utf-8")
    row = next(line for line in rule.splitlines() if 'sh -c "' in line)
    assert "either tool" in row and "script file" in row
    assert '"protected" host path' in rule


def test_a_line_about_claude_codes_rm_check_is_not_filed(tmp_path):
    """b945aedf: Claude Code's built-in check refused an `rm` whose target was built from
    variables. Nothing in devkit changes what it accepts, its refusal names the rewrite,
    and the rule below now carries it, so one more line could only be retired again."""
    (tmp_path / "logs").mkdir()
    (tmp_path / fix_reports.FRICTION_FILE).write_text(
        '- a `for` loop was refused: "Dangerous rm operation detected in `rm -f $B/$p/x`. '
        "The target '$B/$p/x' is a shell variable expansion\"\n"
        "- `run-tests.py --changed` skipped its only target\n",
        encoding="utf-8",
    )
    assert fix_reports.friction_lines(tmp_path) == (
        "`run-tests.py --changed` skipped its only target",
    )


def test_the_rule_names_the_rewrite_the_rm_check_accepts():
    """The filter above is only honest while the rule carries the way past the refusal,
    and that way is the refusal's own: it forbids re-issuing through another tool, which
    the table's "PowerShell for a compound statement" would otherwise read as allowing."""
    root = Path(__file__).resolve().parents[1]
    rule = (root / ".claude/rules/engineering.md").read_text(encoding="utf-8")
    row = next(line for line in rule.splitlines() if "Dangerous rm operation" in line)
    assert '`"${A:?}/${f:?}/x"`' in row and "literal path" in row
    assert "never another tool" in row
    evidence = (root / ".claude/engineering-evidence.md").read_text(encoding="utf-8")
    assert "Dangerous rm operation" in evidence, "the reproduction the rule points at"


@pytest.mark.parametrize(
    ("line", "fixed"),
    [
        ("evidence rewritten; fixed on this branch (`fix_findings.kept`)", True),
        ("the prompt was wrong -- Fixed in this tree", True),
        ("refusal lost, fixed it on this branch", True),
        ("no .venv", False),
        ("fixed on main by #420, but the prompt still named the old flag", False),
        ("this branch could not be fixed", False),
    ],
)
def test_a_line_saying_its_session_fixed_it_here_is_told_apart(line, fixed):
    assert fix_reports.fixed_here(line) is fixed


def test_the_newest_transcript_is_the_latest_written(tmp_path):
    now = _dt.datetime.now(_dt.UTC)
    tree = tmp_path / "t"
    assert fix_reports.newest_transcript(tree, tmp_path / "p") is None
    older = _transcript(tmp_path / "p", tree, _dt.timedelta(hours=2), now)
    newer = older.with_name("b.jsonl")
    newer.write_text("{}\n", encoding="utf-8")
    assert fix_reports.newest_transcript(tree, tmp_path / "p") == newer


def test_inherit_origin_copies_only_a_mark_that_exists(tmp_path):
    """What `agent-worktree.py new` calls, so a sibling tree a fixer cuts is fixer work."""
    home, tree = tmp_path / "home", tmp_path / "tree"
    assert fix_reports.inherit_origin(tree, home) is False and not tree.exists()
    (home / "logs").mkdir(parents=True)
    (home / fix_reports.ORIGIN_FILE).write_text("fix-pass\n", encoding="utf-8")
    assert fix_reports.inherit_origin(tree, home) is True
    assert (tree / fix_reports.ORIGIN_FILE).read_text(encoding="utf-8") == "fix-pass\n"
