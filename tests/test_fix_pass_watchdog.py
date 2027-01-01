"""`scripts/fix-pass-watchdog.py`: the pass's supervisor keeps it current and repairs it.

The judgement and the rationing are pure; `self_update` runs against real repositories
under `tmp_path`, since "fast-forward only when safe" is exactly what a stub would get
wrong; everything that would spawn a session is replaced.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

watchdog = load_script("scripts/fix-pass-watchdog.py")
triage = load_script("scripts/harness_triage.py")
ENDED_AT_LIMIT = watchdog.ended_at_limit  # the real one, which `quiet_log` replaces


@pytest.fixture(autouse=True)
def quiet_log(monkeypatch):
    """This PC's own scheduler log has no say in a test: read, and empty."""
    monkeypatch.setattr(watchdog, "ended_at_limit", lambda since: [])


NOW = _dt.datetime(2026, 9, 26, 12, 0, tzinfo=_dt.UTC)
TRACE = (
    "Traceback (most recent call last):\n  File x\nTypeError: run() got an unexpected keyword 'x'"
)


# --- the judgement ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "output", "kind"),
    [
        (0, "fix-pass: mode=dispatch", ""),
        (1, "shipped  x -- failed: push: no", ""),
        (1, TRACE, "pass-crashed"),
        (2, "fix-pass: not usable from this PATH: gh", "pass-refused"),
        (2, TRACE, "pass-crashed"),
        (3, "", "pass-crashed"),
        (None, "half a record", "pass-hung"),
    ],
)
def test_the_pass_reporting_is_told_from_the_pass_failing(code, output, kind):
    assert watchdog.judge(code, output)[0] == kind


def test_a_crash_is_named_by_its_last_line():
    assert watchdog.judge(1, TRACE)[1] == "TypeError: run() got an unexpected keyword 'x'"


# What the 01:30 fire of 2026-11-05 printed: a filed finding's detail, quoting a project's
# traceback on the one line of the record that names it.
QUOTED_TRACE = (
    "filed    productivity-tracker environment: ModuleNotFoundError: No module named 'psutil' "
    "Traceback (most recent call last): File\n"
    "ledger   7 open on the harness-defect ledger\n"
    "fix-pass: record at logs/fix-pass.log\n"
)


@pytest.mark.parametrize(("code", "kind"), [(0, ""), (1, ""), (2, "pass-refused")])
def test_a_traceback_quoted_in_the_record_is_not_the_pass_crashing(code, kind):
    """The pass finished, and a finding it filed quoted a traceback from a project. The
    watchdog read those words as the pass's own, called "record at ..." the crash, and
    cut a rescue at a pass that had nothing wrong with it. Python starts a traceback at
    column 0; a line of the record never does."""
    assert watchdog.judge(code, QUOTED_TRACE)[0] == kind


def test_a_crash_after_a_quoted_traceback_is_still_a_crash():
    assert watchdog.judge(1, QUOTED_TRACE + TRACE)[0] == "pass-crashed"
    assert watchdog.judge(2, QUOTED_TRACE + TRACE)[0] == "pass-crashed"


THREAD_TRACE = (
    "fix-pass: record at logs/fix-pass.log\n"
    "Exception in thread Thread-555 (_readerthread):\n"
    "Traceback (most recent call last):\n"
    '  File "subprocess.py", line 1599, in _readerthread\n'
    "UnicodeDecodeError: 'charmap' codec can't decode byte 0x9d in position 4001\n"
    "  provisioning C:/w/.worktrees/roguelike failed: npm ci could not run\n"
)


def test_a_background_threads_traceback_in_a_pass_that_reported_is_not_a_crash():
    """Round four: a reader thread failed to decode a child's output, its traceback
    landed mid-record, and the watchdog sent a rescue at a pass that had finished. It is
    a defect to file -- output was lost -- but the pass did not crash."""
    kind, detail = watchdog.judge(0, THREAD_TRACE)
    assert kind == "pass-thread-error"
    assert detail == "UnicodeDecodeError: 'charmap' codec can't decode byte 0x9d in position 4001"
    assert watchdog.judge(1, THREAD_TRACE + TRACE)[0] == "pass-crashed", "a crash after it"
    assert watchdog.judge(2, THREAD_TRACE)[0] == "pass-crashed", "the pass did not report"


def test_a_thread_error_is_filed_and_sent_no_rescue(watched):
    watched["outcome"] = (0, THREAD_TRACE)
    assert watchdog.watch(watched["argv"], NOW) == 0, "the pass itself reported"
    assert watched["rescues"] == []
    assert [f.detail.split(":")[0] for f in findings(watched["devkit"])] == ["pass-thread-error"]


def test_a_failure_signature_ignores_numbers_and_quoted_names_but_not_the_commit():
    one = watchdog.signature("pass-crashed", "KeyError: 'head' at line 12", "abc")
    assert one == watchdog.signature("pass-crashed", "KeyError: 'base' at line 40", "abc")
    assert one != watchdog.signature("pass-crashed", "KeyError: 'head' at line 12", "def"), (
        "a new devkit commit that still fails the same way gets another repair"
    )


def _switch(root: Path, mode: str | None) -> None:
    """This PC's machine file, setting the fix pass's switch to `mode` (None: unset)."""
    values = {} if mode is None else {"devkit.fixPass": mode}
    (root / ".devkit-machine.json").write_text(json.dumps(values), encoding="utf-8")


def test_the_mode_is_the_flag_else_the_machine_switch_else_off(tmp_path):
    _switch(tmp_path, "dispatch")
    assert watchdog.mode_of(["--mode", "plan"], tmp_path) == "plan"
    assert watchdog.mode_of(["--scheduled"], tmp_path) == "dispatch"
    assert watchdog.mode_of([], tmp_path / "missing") == "off"


def test_the_root_is_the_flag_and_nothing_else(tmp_path):
    assert watchdog.root_of(["--root", str(tmp_path / "r")]) == tmp_path / "r"
    assert watchdog.root_of(["--workspace", str(tmp_path / "w.code-workspace")]) is None
    assert watchdog.root_of(["--scheduled"]) is None
    assert watchdog.root_of(["--root"]) is None


def test_a_scheduled_interpreter_is_swapped_for_its_console_twin(tmp_path, monkeypatch):
    (tmp_path / "pythonw.exe").write_text("", encoding="utf-8")
    (tmp_path / "python.exe").write_text("", encoding="utf-8")
    monkeypatch.setattr(watchdog.sys, "executable", str(tmp_path / "pythonw.exe"))
    assert watchdog.console_python() == str(tmp_path / "python.exe")
    monkeypatch.setattr(watchdog.sys, "executable", str(tmp_path / "python.exe"))
    assert watchdog.console_python() == str(tmp_path / "python.exe")


# --- the watch ----------------------------------------------------------------------------


@pytest.fixture
def watched(tmp_path, monkeypatch):
    """A projects root in `dispatch`, a devkit checkout at a fixed commit, and a log of
    what the watchdog would have done."""
    _switch(tmp_path, "dispatch")
    devkit = tmp_path / "devkit"
    devkit.mkdir()
    seen: dict = {
        "rescues": [],
        "prompts": [],
        "updates": 0,
        "outcome": (0, "fix-pass: mode=dispatch\n"),
        # git's answer by its argv; anything unlisted reads as the fixed commit.
        "git": {("symbolic-ref", "--short", "refs/remotes/origin/HEAD"): "origin/main"},
    }
    monkeypatch.setattr(watchdog, "REPO_ROOT", devkit)
    monkeypatch.setattr(
        watchdog,
        "git",
        lambda root, *a: subprocess.CompletedProcess(a, 0, seen["git"].get(a, "abc123") + "\n", ""),
    )
    monkeypatch.setattr(watchdog, "run_pass", lambda argv, timeout: seen["outcome"])

    def update(root):
        seen["updates"] += 1
        return True, "current"

    monkeypatch.setattr(watchdog, "self_update", update)
    monkeypatch.setattr(
        watchdog,
        "rescue",
        lambda root, kind, detail, output, now, lag=watchdog.NO_LAG: (
            seen["rescues"].append(kind)
            or seen["prompts"].append(watchdog.rescue_prompt(kind, detail, "b", *lag))
            or "sent"
        ),
    )
    monkeypatch.setattr(watchdog, "ship_rescues", lambda root: [])
    seen["argv"] = ["--scheduled", "--root", str(tmp_path)]
    seen["devkit"] = devkit
    return seen


def findings(devkit: Path) -> list:
    return triage.open_items(triage.load(devkit))


def test_a_pass_that_reports_is_passed_through_untouched(watched):
    watched["outcome"] = (1, "shipped  x -- failed: push: no\n")
    assert watchdog.watch(watched["argv"], NOW) == 1
    assert findings(watched["devkit"]) == [] and watched["rescues"] == []
    assert watched["updates"] == 1, "kept current before every pass"


def test_a_stale_pass_left_to_the_next_fire_is_no_failure(watched, monkeypatch):
    """`STALE` short of the budget to rerun means "the next fire routes it": nothing
    failed. Passed through as 75, the scheduler's Last Result read it as a failed run,
    and the pass filed `devkit-fix-pass: last run failed (exit 75)` off it."""
    monkeypatch.setattr(watchdog, "MIN_RERUN", watchdog.TIMEOUT * 2)
    watched["outcome"] = (watchdog.STALE, "held     carameli #395\n")
    assert watchdog.watch(watched["argv"], NOW) == 0
    assert findings(watched["devkit"]) == []


def test_exit_code_passes_a_report_through_and_a_self_failure_as_2():
    assert watchdog.exit_code(1, "") == 1
    assert watchdog.exit_code(watchdog.STALE, "") == 0
    assert watchdog.exit_code(None, "pass-hung") == 2


def test_the_watch_survives_the_none_stdout_pythonw_gives_it(watched, monkeypatch):
    """The scheduler runs this under `pythonw.exe`, whose `sys.stdout` is None: a
    `.write` there raised after the pass had run and before its outcome was judged.
    The fix pass now re-registers its task behind this watchdog within one pass (990856e5),
    so the watchdog must hold where the pass held (0b9c6b88)."""
    monkeypatch.setattr(watchdog.sys, "stdout", None)
    watched["outcome"] = (1, TRACE)
    assert watchdog.watch(watched["argv"], NOW) == 2
    [found] = findings(watched["devkit"])
    assert found.detail.startswith("pass-crashed: TypeError")


def test_a_crash_is_filed_and_repaired_once_per_signature(watched):
    watched["outcome"] = (1, TRACE)
    assert watchdog.watch(watched["argv"], NOW) == 2
    assert watchdog.watch(watched["argv"], NOW) == 2
    assert watched["rescues"] == ["pass-crashed"], "one repair per failure per devkit commit"
    [found] = findings(watched["devkit"])
    assert found.event == "fix-pass-finding" and found.detail.startswith("pass-crashed: TypeError")
    record = (watched["devkit"] / watchdog.ARTIFACT).read_text(encoding="utf-8")
    assert "watchdog: the pass failed (pass-crashed)" in record
    assert "Traceback" in (watched["devkit"] / watchdog.FAILURE_LOG).read_text(encoding="utf-8")


MAIN_TIP = ("rev-parse", "origin/main")
BEHIND = ("rev-list", "--count", "HEAD..origin/main")


def test_a_crash_that_outlives_its_rescue_is_rescued_again_once_main_moves(watched):
    """2026-11-27: the pass crashed on a `NameError`, its rescue merged the fix (#870) to a
    red `main`, `green` -- which the pass follows -- never moved, and with the rescue keyed
    on the pass's own commit alone every pass for twelve hours crashed with no one sent.
    The finding stays one row; the rescue is owed again when `origin/main` moves."""
    watched["outcome"] = (1, TRACE)
    watched["git"][MAIN_TIP] = "aaa111"
    watchdog.watch(watched["argv"], NOW)
    watchdog.watch(watched["argv"], NOW)
    assert watched["rescues"] == ["pass-crashed"], "the same tip is not rescued twice"
    watched["git"][MAIN_TIP] = "bbb222"
    watchdog.watch(watched["argv"], NOW)
    assert watched["rescues"] == ["pass-crashed", "pass-crashed"]
    assert len(findings(watched["devkit"])) == 1, "still one finding, not one per rescue"


def test_a_rescue_behind_a_red_main_is_told_main_s_gate_is_its_job(watched):
    watched["outcome"] = (1, TRACE)
    watched["git"][BEHIND] = "5"
    watchdog.watch(watched["argv"], NOW)
    [prompt] = watched["prompts"]
    assert "5 commit(s) behind origin/main" in prompt
    assert "make that gate green in the same PR" in prompt
    assert "--workflow 'PR Gate'" in prompt


def test_a_rescue_level_with_main_is_kept_to_the_crash():
    text = watchdog.rescue_prompt("pass-crashed", "NameError", "b", "", "main")
    assert "Nothing else is in scope" in text and "PR Gate" not in text


def test_behind_base_counts_what_the_checkout_lacks(monkeypatch):
    answers = iter(["3\n", "0\n", "fatal: bad revision\n"])
    monkeypatch.setattr(
        watchdog, "git", lambda root, *a: subprocess.CompletedProcess(a, 0, next(answers), "")
    )
    assert [watchdog.behind_base(Path("."), "main") for _ in range(3)] == ["3", "", ""]


def test_a_rescue_key_moves_with_either_commit_and_ignores_numbers():
    one = watchdog.rescue_key("pass-crashed", "KeyError: 'a' at line 1", "head", "tip")
    assert one == watchdog.rescue_key("pass-crashed", "KeyError: 'b' at line 9", "head", "tip")
    assert one != watchdog.rescue_key("pass-crashed", "KeyError: 'a' at line 1", "head2", "tip")
    assert one != watchdog.rescue_key("pass-crashed", "KeyError: 'a' at line 1", "head", "tip2")


def test_a_hang_is_repaired_too(watched):
    watched["outcome"] = (None, "half a record")
    assert watchdog.watch(watched["argv"], NOW) == 2
    assert watched["rescues"] == ["pass-hung"]


def _hung_outside_the_pass(watched, monkeypatch) -> None:
    """A run that stops in the watchdog's own code and is ended there, saying nothing."""

    def ended(root):
        raise KeyboardInterrupt

    with monkeypatch.context() as hung:
        hung.setattr(watchdog, "self_update", ended)
        with pytest.raises(KeyboardInterrupt):
            watchdog.watch(watched["argv"], NOW)


def test_a_run_ended_at_the_task_s_limit_is_filed_by_the_next(watched, monkeypatch):
    """#1402 left this to the scheduler, whose failure the next run overwrites: the limit
    is two intervals, so it is ended in the second that run starts."""
    _hung_outside_the_pass(watched, monkeypatch)
    ended = NOW + watchdog.TASK_LIMIT
    assert watchdog.watch(watched["argv"], ended) == 0
    [found] = findings(watched["devkit"])
    assert found.detail == f"pass-hung: {watchdog.LOST_RUN}"
    assert watchdog.watch(watched["argv"], ended + watchdog.TASK_LIMIT) == 0
    assert len(triage.load(watched["devkit"])) == 1, "that one finished"


def test_a_second_run_ended_at_the_limit_is_filed_too(watched):
    state: dict = {}
    for hours in (0, 5):
        began = (NOW + _dt.timedelta(hours=hours)).isoformat()
        assert watchdog.file_lost_runs(state, began, NOW + _dt.timedelta(hours=hours + 1)) == 1


# Two ends as the scheduler's log spells them.
ENDS = ["2026-09-26T11:00:05.4982657Z", "2026-09-26T11:59:59.9429583Z"]


def test_runs_that_hung_before_they_could_note_a_start_are_filed_from_the_log(watched, monkeypatch):
    """Stuck in an import, a run leaves nothing for the next one to read; the scheduler's
    log has its end all the same."""
    since: list = []
    monkeypatch.setattr(watchdog, "ended_at_limit", lambda at: since.append(at) or ENDS)
    state: dict = {}
    assert watchdog.file_lost_runs(state, None, NOW) == 2
    assert watchdog.file_lost_runs(state, None, NOW + watchdog.TASK_INTERVAL) == 0, "once each"
    assert since[0] <= NOW - watchdog.TASK_LIMIT and since[1] > since[0]
    assert {i.detail for i in findings(watched["devkit"])} == {f"pass-hung: {watchdog.LOST_RUN}"}


def test_a_run_in_the_log_and_with_a_start_left_behind_is_filed_once(watched, monkeypatch):
    began = (NOW - watchdog.TASK_LIMIT).isoformat()
    monkeypatch.setattr(watchdog, "ended_at_limit", lambda at: ENDS[1:])
    assert watchdog.file_lost_runs({}, began, NOW) == 1


def test_only_a_time_with_its_offset_is_read_as_a_moment():
    assert watchdog.moment("2026-09-26T12:00:00Z") == NOW
    for stamp in (None, "", "not a time", "2026-09-26T12:00:00"):
        assert watchdog.moment(stamp) is None


def scheduler_log(monkeypatch) -> list[str]:
    """A stand-in for the log: the ends put in the list it returns, asked for as the real one is."""
    shown: list[str] = []
    monkeypatch.setattr(
        watchdog,
        "ended_at_limit",
        lambda since: [at for at in shown if _dt.datetime.fromisoformat(at) >= since],
    )
    return shown


def test_an_end_the_log_shows_only_after_the_next_run_looked_is_filed_by_the_one_after(
    watched, monkeypatch
):
    """The end is stamped milliseconds before that run began, and shown after it looked."""
    shown, state = scheduler_log(monkeypatch), {}
    assert watchdog.file_lost_runs(state, None, NOW) == 0
    shown.append(ENDS[1])
    later = [NOW + n * watchdog.TASK_INTERVAL for n in (1, 2)]
    assert [watchdog.file_lost_runs(state, None, now) for now in later] == [1, 0]


def test_an_end_the_log_shows_after_the_look_that_filed_it_is_not_filed_again(watched, monkeypatch):
    shown, state = scheduler_log(monkeypatch), {}
    assert watchdog.file_lost_runs(state, (NOW - watchdog.TASK_LIMIT).isoformat(), NOW) == 1
    shown.append(ENDS[1])
    # A run something red started seconds later, and the half-hourly ones after it.
    for after in (_dt.timedelta(seconds=30), watchdog.TASK_INTERVAL, watchdog.TASK_LIMIT):
        assert watchdog.file_lost_runs(state, None, NOW + after) == 0


def test_a_log_that_cannot_be_read_is_read_from_the_same_place_next_time(watched, monkeypatch):
    monkeypatch.setattr(watchdog, "ended_at_limit", lambda at: None)
    state = {watchdog.LOOK_FROM: "2026-09-26T10:00:00+00:00"}
    assert watchdog.file_lost_runs(state, None, NOW) == 0
    assert state == {watchdog.LOOK_FROM: "2026-09-26T10:00:00+00:00"}


def test_what_a_run_filed_stays_filed_when_it_hangs_itself(watched, monkeypatch, tmp_path):
    monkeypatch.setattr(watchdog, "ended_at_limit", lambda at: ENDS)
    path = tmp_path / "boxes" / "state.json"
    watchdog.run_began(["--scheduled"], path, {}, NOW)
    assert watchdog.file_lost_runs(watchdog.load_state(path), None, NOW) == 0


def test_the_scheduler_s_log_is_asked_for_this_task_s_ends_alone(monkeypatch):
    asked: list = []
    event = "<TimeCreated SystemTime='{}'/>"

    def said(argv, cwd):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, "".join(map(event.format, ENDS)), "")

    monkeypatch.setattr(watchdog, "bounded", said)
    assert ENDED_AT_LIMIT(NOW) == ENDS
    [argv] = asked
    query = next(arg for arg in argv if arg.startswith("/q:"))
    assert "EventID=329" in query and "@SystemTime>='2026-09-26T12:00:00.000Z'" in query
    assert "='\\devkit-fix-pass'" in query


def test_no_answer_from_the_scheduler_s_log_is_not_an_empty_one(monkeypatch):
    refused = subprocess.CompletedProcess([], 5, "", "Access is denied.")
    monkeypatch.setattr(watchdog, "bounded", lambda argv, cwd: refused)
    assert ENDED_AT_LIMIT(NOW) is None

    def missing(argv, cwd):
        raise FileNotFoundError("wevtutil")

    monkeypatch.setattr(watchdog, "bounded", missing)
    assert ENDED_AT_LIMIT(NOW) is None


@pytest.mark.parametrize(
    ("minutes", "filed"), [(30, False), (57, False), (59, True), (90, True), (93, False)]
)
def test_where_the_log_says_nothing_only_a_run_gone_for_the_limit_is_called_hung(minutes, filed):
    """Sooner is a restart or someone stopping it; later, the PC was off or asleep."""
    began, now = NOW.isoformat(), NOW + _dt.timedelta(minutes=minutes)
    assert watchdog.left_by_the_last(began, now) == ([began] if filed else [])


@pytest.mark.parametrize("began", [None, "", "not a time", "2026-09-26T12:00:00"])
def test_a_start_that_cannot_be_read_files_nothing(watched, began):
    assert watchdog.file_lost_runs({}, began, NOW + watchdog.TASK_LIMIT) == 0


def test_a_run_by_hand_leaves_the_scheduled_one_s_start_alone(watched, tmp_path):
    path = tmp_path / watchdog.worktree_tiers.BOXES_DIR_NAME / watchdog.STATE_NAME
    watchdog.save_state(path, {watchdog.RUNNING: NOW.isoformat()})
    watchdog.watch(["--root", str(tmp_path)], NOW + watchdog.TASK_LIMIT)
    assert watchdog.load_state(path)[watchdog.RUNNING] == NOW.isoformat()
    assert findings(watched["devkit"]) == []


def test_a_start_is_on_disk_while_the_run_goes_on_and_gone_once_it_is_over(tmp_path):
    path, argv, state = tmp_path / "boxes" / "state.json", ["--scheduled"], {"filed": {}}
    watchdog.run_began(argv, path, state, NOW)
    assert watchdog.load_state(path)[watchdog.RUNNING] == NOW.isoformat()
    watchdog.run_over(argv, path, state)
    left = watchdog.load_state(path)
    assert left.pop(watchdog.LOOK_FROM) and left == {"filed": {}}


def test_a_run_with_no_projects_root_keeps_no_start():
    state: dict = {}
    watchdog.run_began(["--scheduled"], None, state, NOW)
    watchdog.run_over(["--scheduled"], None, state)
    assert state == {}


def test_the_limit_and_interval_spelled_here_are_the_task_s():
    schtasks = load_script("scripts/devkit_schtasks.py")
    installer = load_script("scripts/install-fix-pass-task.py")
    assert schtasks.DEFAULT_TIME_LIMIT == "PT1H"
    assert _dt.timedelta(hours=1) == watchdog.TASK_LIMIT
    assert installer.TASK_NAME == watchdog.TASK_NAME
    assert _dt.timedelta(minutes=installer.DEFAULT_INTERVAL_MINUTES) == watchdog.TASK_INTERVAL


def test_a_refusal_is_filed_and_never_sent_a_session(watched):
    """A missing CLI or an expired `gh` login is outside the repository: no session can
    repair it, so it is filed -- the one thing the pass cannot hand to the devkit
    session -- and the scheduler's red result is what a person sees."""
    watched["outcome"] = (2, "fix-pass: not usable from this PATH: gh -- ... gh auth login")
    assert watchdog.watch(watched["argv"], NOW) == 2
    assert watched["rescues"] == []
    assert [f.detail.split(":")[0] for f in findings(watched["devkit"])] == ["pass-refused"]


STALE_REFUSAL = (
    "usage: fix-pass.py [-h]\n"
    "fix-pass.py: error: unrecognized arguments: --workspace C:\\x\\alex-projects.code-workspace"
)


def test_a_task_registered_by_older_code_is_re_registered_not_filed(watched, monkeypatch):
    """eb071f34: desktop-b9fc8vp's tasks still passed `--workspace` a month after #901,
    and the pass's own installers step, which would re-register them, was the pass
    refused. Renewed once; refused again after that, it is the refusal it says."""
    runs: list[str] = []
    monkeypatch.setattr(
        watchdog, "reregister", lambda: runs.append("maintain") or "re-registered every job"
    )
    watched["outcome"] = (2, STALE_REFUSAL)
    assert watchdog.watch(watched["argv"], NOW) == 2
    assert runs == ["maintain"]
    assert findings(watched["devkit"]) == [] and watched["rescues"] == []
    assert watchdog.watch(watched["argv"], NOW) == 2
    assert runs == ["maintain"], "renewed once"
    assert [f.detail.split(":")[0] for f in findings(watched["devkit"])] == ["pass-refused"]


def test_a_renewal_that_failed_is_filed_and_a_pass_that_ran_forgets_the_last(monkeypatch):
    state: dict = {}
    notes: list[str] = []
    failed = watchdog.renew_task(state, "pass-refused", "d", notes, run=lambda: "exited 1: no")
    assert failed == "pass-refused" and watchdog.RENEWED not in state
    assert "exited 1" in notes[0]
    assert watchdog.renew_task(state, "pass-refused", "d", notes, run=lambda: "re-registered") == ""
    assert state[watchdog.RENEWED] == "d"


def test_judge_renewing_forgets_a_renewal_once_the_pass_reports(monkeypatch):
    monkeypatch.setattr(watchdog, "reregister", lambda: "re-registered")
    state: dict = {}
    notes: list[str] = []
    assert watchdog.judge_renewing(state, 2, STALE_REFUSAL, notes)[0] == ""
    assert watchdog.RENEWED in state
    assert watchdog.judge_renewing(state, 0, "fix-pass: mode=dispatch\n", notes) == ("", "")
    assert watchdog.RENEWED not in state, "the next stale task is renewed again"


def test_only_an_argparse_refusal_reads_as_a_stale_task():
    assert watchdog.stale_task("pass-refused", watchdog.judge(2, STALE_REFUSAL)[1])
    assert not watchdog.stale_task("pass-refused", "fix-pass: not usable from this PATH: gh")
    assert not watchdog.stale_task("pass-crashed", "error: unrecognized arguments: x")


def test_reregister_runs_maintain_from_this_checkout_and_says_how_it_went():
    seen: list = []

    def run(argv, cwd, timeout):
        seen.append((argv[1:], cwd, timeout))
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert watchdog.reregister(run).startswith("re-registered")
    assert seen == [([str(watchdog.INSTALLERS), "maintain"], watchdog.REPO_ROOT, 600)]

    def failing(argv, cwd, timeout):
        return subprocess.CompletedProcess(argv, 2, "checking\n", "boom\n")

    assert watchdog.reregister(failing) == "installers.py maintain exited 2: boom"


def test_plan_mode_files_a_crash_but_sends_no_one(watched, tmp_path):
    _switch(tmp_path, "plan")
    watched["outcome"] = (1, TRACE)
    assert watchdog.watch(watched["argv"], NOW) == 2
    assert watched["rescues"] == [] and len(findings(watched["devkit"])) == 1


def test_off_neither_updates_nor_judges_beyond_the_exit(watched, tmp_path):
    _switch(tmp_path, None)
    assert watchdog.watch(watched["argv"], NOW) == 0
    assert watched["updates"] == 0


def test_a_pass_whose_code_moved_is_updated_and_run_once_more(watched, monkeypatch):
    """carameli #395 was misrouted by a pass that started 21s before the routing fix
    merged. The pass now holds its sessions and exits STALE; the rerun routes them."""
    outcomes = [(watchdog.STALE, "held     carameli #395\n"), (0, "sent     carameli #395\n")]
    timeouts: list = []

    def run(argv, timeout=watchdog.TIMEOUT):
        timeouts.append(timeout)
        return outcomes.pop(0)

    monkeypatch.setattr(watchdog, "run_pass", run)
    assert watchdog.watch(watched["argv"], NOW) == 0
    assert watched["updates"] == 2 and outcomes == []
    assert timeouts[1] <= watchdog.TIMEOUT, "the rerun spends what is left, never a fresh 25 min"
    assert findings(watched["devkit"]) == [], "a stale pass is the pass reporting, not failing"
    record = (watched["devkit"] / watchdog.ARTIFACT).read_text(encoding="utf-8")
    assert "the pass's code moved under it -- self-update current; ran it again" in record


def test_a_stale_pass_is_not_rerun_past_the_fires_budget_or_off_its_branch(watched, monkeypatch):
    runs: list = []
    first = (watchdog.STALE, "held\n")
    monkeypatch.setattr(watchdog, "run_pass", lambda *a: runs.append(a) or first)
    monkeypatch.setattr(watchdog, "MIN_RERUN", watchdog.TIMEOUT * 2)
    notes: list[str] = []
    assert watchdog.run_current([], "dispatch", notes) == first and len(runs) == 1
    assert "the next fire routes" in notes[0] and watched["updates"] == 0
    monkeypatch.setattr(watchdog, "MIN_RERUN", _dt.timedelta(0))
    monkeypatch.setattr(watchdog, "self_update", lambda root: (False, "on agent/x, not main"))
    assert watchdog.run_current([], "dispatch", notes) == first and len(runs) == 2
    assert notes[1].endswith("self-update on agent/x, not main; not rerun")
    assert watchdog.run_current([], "off", notes) == first and len(notes) == 2


def test_a_checkout_that_cannot_be_kept_current_is_filed(watched, monkeypatch):
    monkeypatch.setattr(
        watchdog, "self_update", lambda root: (False, "main has diverged from origin/green")
    )
    assert watchdog.watch(watched["argv"], NOW) == 0
    [found] = findings(watched["devkit"])
    assert found.detail == "pass-stale: main has diverged from origin/green"


BUSY_BRANCH = f"{watchdog.BUSY}is on machine-apps-retry-when-idle, not main"


def test_a_checkout_busy_with_a_session_for_one_fire_files_nothing(watched, monkeypatch):
    """55b2de76: a person's session switched the main checkout to its own branch, and the
    next fire filed it four minutes later. A session at work there is not a stale pass."""
    outcomes = iter([(False, BUSY_BRANCH), (False, f"{watchdog.BUSY}has uncommitted changes")])
    monkeypatch.setattr(watchdog, "self_update", lambda root: next(outcomes))
    for _ in range(2):
        assert watchdog.watch(watched["argv"], NOW) == 0
    assert findings(watched["devkit"]) == []


def test_a_checkout_left_busy_fire_after_fire_is_filed(watched, monkeypatch):
    monkeypatch.setattr(watchdog, "self_update", lambda root: (False, BUSY_BRANCH))
    for _ in range(watchdog.BUSY_FIRES):
        assert watchdog.watch(watched["argv"], NOW) == 0
    [found] = findings(watched["devkit"])
    assert found.detail == f"pass-stale: {BUSY_BRANCH}"
    assert watchdog.BUSY_FIRES * 30 >= 2 * 60, "minutes of half-hourly fires before it files"


def test_a_busy_streak_restarts_once_the_checkout_is_current():
    state: dict = {}
    for _ in range(watchdog.BUSY_FIRES - 1):
        assert not watchdog.worth_filing(state, False, BUSY_BRANCH)
    assert not watchdog.worth_filing(state, True, "current")
    assert watchdog.BUSY_STREAK not in state
    assert not watchdog.worth_filing(state, False, BUSY_BRANCH), "the count restarted"


FETCH_DOWN = "could not fetch origin/main -- timed out after 120s; ended it and its children"


def test_worth_filing_counts_only_fetches_and_only_in_a_row(monkeypatch):
    monkeypatch.setattr(watchdog.harness_events, "resolves", lambda **_: True)
    state: dict = {}
    assert not watchdog.worth_filing(state, False, FETCH_DOWN)
    assert not watchdog.worth_filing(state, True, "current")
    for _ in range(watchdog.FETCH_FIRES - 1):
        assert not watchdog.worth_filing(state, False, FETCH_DOWN), "the count restarted"
    assert watchdog.worth_filing(state, False, FETCH_DOWN)
    assert watchdog.worth_filing({}, False, "on agent/x, not main"), "no network in that one"


def test_a_stall_across_two_half_hourly_fires_files_nothing():
    """bb04d04d: two fires running timed out on 2026-11-05, the next one's fetch went
    through, and the filing sent a session to find nothing. A stale pass that lasts is
    what this finding is for, and three hours is that."""
    state: dict = {}
    assert not any(watchdog.worth_filing(state, False, FETCH_DOWN) for _ in range(2))
    assert watchdog.FETCH_FIRES * 30 >= 3 * 60, "minutes of half-hourly fires before it files"


def test_a_fetch_that_fails_on_one_fire_alone_files_nothing(watched, monkeypatch):
    """6d06634e: the same fetch went through at the next fire, as each of its forebears
    had. The note is in the pass's record; the ledger waits for a fire that repeats it."""
    outcomes = iter([(False, FETCH_DOWN), (True, "current"), (False, FETCH_DOWN)])
    monkeypatch.setattr(watchdog, "self_update", lambda root: next(outcomes))
    for _ in range(3):
        assert watchdog.watch(watched["argv"], NOW) == 0
    assert findings(watched["devkit"]) == [], "a success between two failures restarts the count"


def test_a_fetch_that_fails_fire_after_fire_is_filed(watched, monkeypatch):
    monkeypatch.setattr(watchdog, "self_update", lambda root: (False, FETCH_DOWN))
    for _ in range(watchdog.FETCH_FIRES):
        assert watchdog.watch(watched["argv"], NOW) == 0
    [found] = findings(watched["devkit"])
    assert found.detail == f"pass-stale: {FETCH_DOWN}"


FETCH_UNRESOLVED = (
    "could not fetch origin/main -- fatal: unable to access "
    "'https://github.com/o/devkit.git/': Could not resolve host: github.com"
)


def test_a_fetch_failing_fire_after_fire_on_a_machine_cut_off_is_not_filed(watched, monkeypatch):
    """fc172488: six fires of a night without DNS filed a stale pass no session could act
    on. Offline, a failed fetch neither counts nor files; back online, the count starts
    from nothing."""
    monkeypatch.setattr(watchdog, "self_update", lambda root: (False, FETCH_UNRESOLVED))
    monkeypatch.setattr(watchdog.harness_events, "resolves", lambda **_: False)
    for _ in range(watchdog.FETCH_FIRES + 1):
        assert watchdog.watch(watched["argv"], NOW) == 0
    assert findings(watched["devkit"]) == []
    state: dict = {}
    assert not watchdog.worth_filing(state, False, FETCH_UNRESOLVED, cut_off=lambda what: True)
    assert watchdog.FETCH_STREAK not in state, "nothing counted"


# --- repair -------------------------------------------------------------------------------


def test_an_elevated_watchdog_sends_no_rescue(tmp_path, monkeypatch):
    """The service a `claude --bg` starts runs as whoever asked; started elevated, it
    shut every scheduled launch out for eight hours on 2026-09-27. `agent_tabs` refuses
    that launch, and this was the one `--bg` in devkit that did not."""

    def explode(*_a, **_k):
        raise AssertionError("nothing should be cut or spawned")

    monkeypatch.setattr(watchdog.shutil, "which", lambda _c: "claude")
    monkeypatch.setattr(watchdog, "is_elevated", lambda: True)
    monkeypatch.setattr(watchdog, "git", explode)
    monkeypatch.setattr(watchdog.subprocess, "run", explode)
    note = watchdog.rescue(tmp_path, "pass-crashed", "x", "out", NOW)
    assert note.startswith("no rescue:") and "elevated" in note


def test_elevation_is_a_windows_question(monkeypatch):
    monkeypatch.setattr(watchdog.sys, "platform", "linux")
    assert watchdog.is_elevated() is False


def test_a_rescue_cuts_a_fresh_tree_and_sends_one_background_session(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "is_elevated", lambda: False)
    monkeypatch.setattr(watchdog.shutil, "which", lambda _c: None)
    assert (
        watchdog.rescue(tmp_path, "pass-crashed", "x", "out", NOW)
        == "no rescue: claude is not on PATH"
    )
    monkeypatch.setattr(watchdog.shutil, "which", lambda _c: "claude")
    gits = []
    monkeypatch.setattr(
        watchdog,
        "git",
        lambda root, *a: gits.append(a) or subprocess.CompletedProcess(a, 0, "", ""),
    )
    spawned = []
    monkeypatch.setattr(
        watchdog.subprocess,
        "run",
        lambda argv, **k: spawned.append((argv, k["cwd"])) or subprocess.CompletedProcess(argv, 0),
    )
    note = watchdog.rescue(tmp_path, "pass-crashed", "TypeError: x", TRACE, NOW)
    tree = tmp_path / ".claude" / "worktrees" / "fix-pass-rescue-0926-1200"
    assert note == f"rescue sent in {tree}"
    assert (
        "worktree",
        "add",
        "--no-track",
        "-b",
        "agent/fix-pass-rescue-0926-1200",
        str(tree),
        "origin/main",
    ) in gits
    [(argv, cwd)] = spawned
    assert argv[:2] == ["claude", "--bg"] and cwd == tree
    assert "fix pass itself is failing (pass-crashed): TypeError: x" in argv[-1]
    assert (tree / watchdog.FAILURE_LOG).read_text(encoding="utf-8") == TRACE
    # Launched like every other background session (`agent_tabs.background_argv`), which
    # this stdlib-only file may not import: it may not ask, loads no MCP server, and the
    # variadic flag cannot swallow the prompt.
    assert "--strict-mcp-config" in argv and argv[-2] == "--"
    assert argv[argv.index("--disallowedTools") + 1] == "AskUserQuestion"
    assert argv[argv.index("--name") + 1] == f"{tmp_path.name}/fix-pass-rescue-0926-1200"
    assert (tree / watchdog.ORIGIN_FILE).is_file(), "fixer work: its PR merges once green"


@pytest.mark.parametrize(("code", "cleared"), [(watchdog.TIMED_OUT, True), (128, False)])
def test_a_rescue_cut_ended_part_way_is_cleared(tmp_path, monkeypatch, code, cleared):
    """2026-12-27 00:45: the cut was ended at 24% after two minutes and left a tree locked
    `initializing`, which no reaper takes. One git itself refused made nothing to clear."""
    monkeypatch.setattr(watchdog, "is_elevated", lambda: False)
    monkeypatch.setattr(watchdog.shutil, "which", lambda _c: "claude")
    gits = []

    def git(_root, *args):
        gits.append(args)
        refused = args[:2] == ("worktree", "add")
        return subprocess.CompletedProcess(args, code if refused else 0, "", "Updating files")

    monkeypatch.setattr(watchdog, "git", git)
    note = watchdog.rescue(tmp_path, "pass-hung", "x", "out", NOW)
    assert note.startswith("no rescue: could not cut")
    tree = tmp_path / ".claude" / "worktrees" / "fix-pass-rescue-0926-1200"
    remove = ("worktree", "remove", "--force", "--force", str(tree))
    drop = ("branch", "-D", "agent/fix-pass-rescue-0926-1200")
    assert [call for call in gits if call in (remove, drop)] == ([remove, drop] if cleared else [])


def test_a_rescue_behind_its_base_is_cut_off_that_base_and_says_how_far_behind(
    tmp_path, monkeypatch
):
    """`Lag` carries the count and the base together: the tree is cut off that base, and
    the prompt names both, so the session goes at the base's red first."""
    monkeypatch.setattr(watchdog, "is_elevated", lambda: False)
    monkeypatch.setattr(watchdog.shutil, "which", lambda _c: "claude")
    gits = []
    monkeypatch.setattr(
        watchdog,
        "git",
        lambda root, *a: gits.append(a) or subprocess.CompletedProcess(a, 0, "", ""),
    )
    spawned = []
    monkeypatch.setattr(
        watchdog.subprocess,
        "run",
        lambda argv, **k: spawned.append(argv) or subprocess.CompletedProcess(argv, 0),
    )
    lag = watchdog.Lag("5", "trunk")
    watchdog.rescue(tmp_path, "pass-crashed", "x", "out", NOW, lag)
    assert ("fetch", "--quiet", "origin", "trunk") in gits
    assert any(a[:2] == ("worktree", "add") and a[-1] == "origin/trunk" for a in gits)
    [argv] = spawned
    assert "5 commit(s) behind origin/trunk" in argv[-1]
    assert watchdog.NO_LAG == ("", ""), "no lag: the tree's own default branch"


def test_a_rescue_is_cut_beside_the_main_checkout_not_inside_a_linked_worktree(tmp_path):
    """Run from the supervisor's worktree, the watchdog cut its rescue tree *inside*
    that worktree, where the pass then found and shipped it as a devkit branch."""
    main = tmp_path / "devkit"
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
    subprocess.run(
        ["git", "-C", str(main), "commit", "-q", "--allow-empty", "-m", "x"],
        check=True,
        env={
            **__import__("os").environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    linked = main / ".claude" / "worktrees" / "supervisor"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(linked)], check=True)
    assert watchdog.home(linked).resolve() == main.resolve()
    assert watchdog.home(main).resolve() == main.resolve()
    assert watchdog.home(tmp_path / "not-a-repo") == tmp_path / "not-a-repo"


def test_a_rescue_another_pc_went_on_with_is_held(tmp_path, monkeypatch):
    import carried_sessions

    tree = tmp_path / ".claude" / "worktrees" / "fix-pass-rescue-0926-1200"
    (tree / "logs").mkdir(parents=True)
    (tree / watchdog.INTENT).write_text("Stop the pass crashing\n", encoding="utf-8")
    steps = []

    def git(root, *args):
        steps.append(args[0])
        return subprocess.CompletedProcess(args, 0, "agent/r\n", "")

    monkeypatch.setattr(watchdog, "git", git)
    gone = carried_sessions.Gone(carried_sessions.OLDER, "away went on")
    monkeypatch.setattr(carried_sessions, "gone_on", lambda tree: gone)
    assert watchdog.ship_rescues(tmp_path) == ["agent/r: held: away went on"]
    assert steps == ["rev-parse"]


def test_a_module_that_does_not_load_never_stops_a_rescue(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "carried_sessions", None)  # what makes an import raise
    assert watchdog.carried_on(tmp_path) == ""
    assert "carried sessions not asked" in capsys.readouterr().out


def test_a_rescue_intent_is_shipped_by_the_watchdog_while_the_pass_cannot(tmp_path, monkeypatch):
    tree = tmp_path / ".claude" / "worktrees" / "fix-pass-rescue-0926-1200"
    (tree / "logs").mkdir(parents=True)
    (tree / watchdog.INTENT).write_text("Stop the pass crashing on x\n\nWhy.\n", encoding="utf-8")
    (tmp_path / ".claude" / "worktrees" / "fix-pass-rescue-idle").mkdir()
    steps = []

    def git(root, *args):
        steps.append(args[0])
        out = "agent/fix-pass-rescue-0926-1200\n" if args[0] == "rev-parse" else ""
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(watchdog, "git", git)
    made = []
    monkeypatch.setattr(
        watchdog,
        "bounded",
        lambda argv, cwd: made.append(argv) or subprocess.CompletedProcess(argv, 0),
    )
    assert watchdog.ship_rescues(tmp_path) == ["agent/fix-pass-rescue-0926-1200: shipped"]
    assert steps == ["rev-parse", "add", "commit", "push"]
    assert made[0][:3] == ["gh", "pr", "create"] and "Stop the pass crashing on x" in made[0]
    assert made[0][made[0].index("--label") + 1] == "automerge", "fixer PRs merge themselves"
    assert (tree / "logs" / "ship-intent.shipped.md").exists() and not (
        tree / watchdog.INTENT
    ).exists()


# --- keeping current, against real repositories ------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _quiet(repo: Path, tmp_path: Path) -> None:
    """An author, no signing, and no hooks: `install-git-policy.py` sets `core.hooksPath`
    globally, and its branch policy refuses a commit on `main` in a throwaway repo."""
    empty = tmp_path / "no-hooks"
    empty.mkdir(exist_ok=True)
    for key, value in (
        ("user.email", "t@t"),
        ("user.name", "t"),
        ("commit.gpgsign", "false"),
        ("core.hooksPath", str(empty)),
    ):
        _git(repo, "config", key, value)


@pytest.fixture
def checkout(tmp_path):
    """A static checkout on `main` whose origin has moved one commit ahead of it."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    author = tmp_path / "author"
    _git(tmp_path, "clone", str(origin), str(author))
    _quiet(author, tmp_path)
    (author / "a.txt").write_text("1\n", encoding="utf-8")
    _git(author, "add", "a.txt")
    _git(author, "commit", "-m", "one")
    _git(author, "push", "origin", "main")
    static = tmp_path / "devkit"
    _git(tmp_path, "clone", str(origin), str(static))
    _git(static, "remote", "set-head", "origin", "main")
    _quiet(static, tmp_path)
    (author / "a.txt").write_text("2\n", encoding="utf-8")
    _git(author, "commit", "-am", "two")
    _git(author, "push", "origin", "main")
    return static


def test_a_clean_checkout_on_its_default_branch_is_fast_forwarded(checkout):
    ok, what = watchdog.self_update(checkout)
    assert ok and what.startswith("updated")
    assert (checkout / "a.txt").read_text(encoding="utf-8") == "2\n"
    assert watchdog.self_update(checkout) == (True, "current")


def _publish_green(checkout: Path, sha: str) -> None:
    _git(checkout, "push", "--quiet", "origin", f"{sha}:refs/heads/green")


def test_a_checkout_follows_green_and_not_the_tip(checkout):
    """Merging no longer means tested, and the pass is what repairs a bad merge. Running
    one would break the repair of itself."""
    start = _git(checkout, "rev-parse", "HEAD")
    _publish_green(checkout, start)
    ok, what = watchdog.self_update(checkout)
    # c6c538d9: a bare "current" read as running main's code while a fix waited behind green.
    assert (ok, what) == (
        True,
        "current with origin/green; 1 commit(s) on origin/main wait for its gate",
    )
    assert (checkout / "a.txt").read_text(encoding="utf-8") == "1\n", "main is ahead, unjudged"


def test_a_checkout_current_with_green_at_mains_tip_is_plainly_current(checkout):
    _git(checkout, "fetch", "--quiet", "origin", "main")
    _publish_green(checkout, _git(checkout, "rev-parse", "origin/main"))
    watchdog.self_update(checkout)
    assert watchdog.self_update(checkout) == (True, "current")
    assert watchdog.trailing(checkout, "main", "origin/main") == "", "main itself trails nothing"


def test_a_checkout_moves_when_green_does(checkout):
    _git(checkout, "fetch", "--quiet", "origin", "main")
    tip = _git(checkout, "rev-parse", "origin/main")
    _publish_green(checkout, tip)
    ok, what = watchdog.self_update(checkout)
    assert ok and what.startswith("updated")
    assert (checkout / "a.txt").read_text(encoding="utf-8") == "2\n"


def test_no_green_yet_follows_the_default_branch(checkout):
    assert watchdog.update_target(checkout, "main") == "origin/main"


def test_a_failed_green_fetch_stays_on_the_last_green(checkout, monkeypatch):
    """A moment's network trouble must not move the pass onto a commit nobody judged."""
    start = _git(checkout, "rev-parse", "HEAD")
    _publish_green(checkout, start)
    watchdog.update_target(checkout, "main")
    real = watchdog.git

    def down(root, *args):
        if args[0] == "fetch":
            return subprocess.CompletedProcess(args, 1, "", "fatal: unable to access\n")
        return real(root, *args)

    monkeypatch.setattr(watchdog, "git", down)
    assert watchdog.update_target(checkout, "main") == "origin/green"


def test_a_green_a_day_behind_is_filed_while_the_checkout_stays_on_it(checkout):
    start = _git(checkout, "rev-parse", "HEAD")
    _publish_green(checkout, start)
    watchdog.update_target(checkout, "main")
    _git(checkout, "fetch", "--quiet", "origin", "main")
    assert watchdog.stale_green(checkout, "main") == "", "a commit minutes old is just waiting"
    a_day_on = time.time() + watchdog.GREEN_STALE_SECONDS + 60
    said = watchdog.stale_green(checkout, "main", clock=lambda: a_day_on)
    assert "has not reached" in said
    assert watchdog.self_update(checkout)[0] is True, "filed apart, or the rerun would stop"


def test_refs_this_fire_could_not_refresh_say_nothing_about_the_gate(checkout, monkeypatch):
    """72e07b86: a PC back after a month read the `green` and `main` it fetched then."""
    start = _git(checkout, "rev-parse", "HEAD")
    _publish_green(checkout, start)
    watchdog.update_target(checkout, "main")
    _git(checkout, "fetch", "--quiet", "origin", "main")
    a_day_on = time.time() + watchdog.GREEN_STALE_SECONDS + 60
    real = watchdog.git

    def down(root, *args):
        if args[0] == "fetch":
            return subprocess.CompletedProcess(args, 128, "", "fatal: unable to access\n")
        return real(root, *args)

    monkeypatch.setattr(watchdog, "git", down)
    assert watchdog.stale_green(checkout, "main", clock=lambda: a_day_on) == ""


def test_a_quiet_weekend_before_one_merge_is_not_stale(checkout):
    """Measured between the two commits, Friday's green and Monday's merge read as 63 hours
    behind while Monday's gate was still running."""
    start = _git(checkout, "rev-parse", "HEAD")
    _publish_green(checkout, start)
    watchdog.update_target(checkout, "main")
    _git(checkout, "fetch", "--quiet", "origin", "main")
    tip = int(_git(checkout, "log", "-1", "--format=%ct", "origin/main"))
    an_hour_on = tip + 3600
    assert watchdog.stale_green(checkout, "main", clock=lambda: an_hour_on) == ""


def test_no_green_or_nothing_waiting_is_never_stale(checkout):
    assert watchdog.stale_green(checkout, "main", limit=-1, clock=lambda: 1e12) == ""
    _git(checkout, "fetch", "--quiet", "origin", "main")
    _publish_green(checkout, _git(checkout, "rev-parse", "origin/main"))
    watchdog.update_target(checkout, "main")
    assert watchdog.stale_green(checkout, "main", limit=-1, clock=lambda: 1e12) == ""


def test_a_dirty_checkout_is_left_and_said(checkout):
    (checkout / "a.txt").write_text("local\n", encoding="utf-8")
    assert watchdog.self_update(checkout) == (
        False,
        "the checkout the pass runs from has uncommitted changes",
    )


def test_a_checkout_on_another_branch_is_left_and_said(checkout):
    _git(checkout, "switch", "-c", "agent/x")
    ok, what = watchdog.self_update(checkout)
    assert not ok and what == "the checkout the pass runs from is on agent/x, not main"


def test_a_fetch_that_fails_once_is_tried_again(checkout, monkeypatch):
    """7599a153: a fixer fetching into the same refs at the same moment failed the
    watchdog's fetch once, and it was filed as a stale pass. A second try after a pause
    finds the lock released."""
    monkeypatch.setattr(watchdog, "FETCH_PAUSE_SECONDS", 0)
    real, fetches = watchdog.git, []

    def flaky(root, *args):
        if args[:3] == ("fetch", "--quiet", "origin") and args[-1] == "main":
            fetches.append(args)
            if len(fetches) == 1:
                lock = "error: cannot lock ref 'refs/remotes/origin/main': is at 1a2b3c4d5e6f7a8b"
                return subprocess.CompletedProcess(args, 1, "", lock + "\n")
        return real(root, *args)

    monkeypatch.setattr(watchdog, "git", flaky)
    ok, what = watchdog.self_update(checkout)
    assert ok and what.startswith("updated") and len(fetches) == 2


def test_a_fetch_that_timed_out_is_not_tried_again(checkout, monkeypatch):
    """The retry is for a lock released in seconds. A second two-minute wait came out of
    the pass's window on the evening 6d06634e was filed, and the deadline cut it short."""
    monkeypatch.setattr(watchdog, "FETCH_PAUSE_SECONDS", 0)
    real, fetches = watchdog.git, []

    def hung(root, *args):
        if args[0] == "fetch":
            fetches.append(args)
            said = "timed out after 120s; ended it and its children"
            return subprocess.CompletedProcess(args, watchdog.TIMED_OUT, "", said)
        return real(root, *args)

    monkeypatch.setattr(watchdog, "git", hung)
    assert watchdog.self_update(checkout)[1] == FETCH_DOWN
    assert len(fetches) == 1


def test_a_fetch_that_keeps_failing_says_why_without_its_shas(checkout, monkeypatch):
    """The detail is the ledger's signature, so git's reason is kept and its shas are not."""
    monkeypatch.setattr(watchdog, "FETCH_PAUSE_SECONDS", 0)
    real = watchdog.git

    def locked(root, *args):
        if args[0] == "fetch":
            said = "fatal: x\nerror: cannot lock ref 'refs/remotes/origin/main': is at 1a2b3c4d5e\n"
            return subprocess.CompletedProcess(args, 1, "", said)
        return real(root, *args)

    monkeypatch.setattr(watchdog, "git", locked)
    assert watchdog.self_update(checkout) == (
        False,
        "could not fetch origin/main -- error: cannot lock ref "
        "'refs/remotes/origin/main': is at <sha>",
    )


def test_every_git_call_asks_github_s_credentials_up_front(tmp_path, monkeypatch):
    """902dad3f: self-update's fetch got GitHub's 403 for an anonymous request, which git
    never retries with its helper. The key is the one `git_trust` sets for the pass."""
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import git_trust

    argvs = []
    monkeypatch.setattr(
        watchdog,
        "bounded",
        lambda argv, cwd: argvs.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
    )
    watchdog.git(tmp_path, "fetch", "--quiet", "origin", "main")
    assert argvs == [
        [
            "git",
            "-c",
            f"{git_trust.AUTH_SETTING}={git_trust.AUTH}",
            "fetch",
            "--quiet",
            "origin",
            "main",
        ]
    ]


def test_a_call_whose_child_holds_its_output_ends_at_its_bound(tmp_path):
    """ebf74c37: the 20:30 fire spent 41 minutes in its own git calls before its pass
    started, and the 21:00 fire was skipped. A `git fetch` hands its pipes to
    `git-remote-https`; here a grandchild holds the output for 30 s, and the call comes
    back at its bound, saying so, with what was said before it."""
    holder = "import time; time.sleep(30)"
    script = (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {holder!r}])\n"
        "print('fetching', flush=True)\n"
        f"exec({holder!r})\n"
    )
    started = time.monotonic()
    done = watchdog.bounded([sys.executable, "-c", script], tmp_path, timeout=2)
    assert time.monotonic() - started < 20, "waited on the grandchild's pipe"
    assert done.returncode == watchdog.TIMED_OUT
    assert done.stdout.strip() == "fetching"
    assert done.stderr == "timed out after 2s; ended it and its children"


def test_a_bounded_call_keeps_its_exit_and_both_streams(tmp_path):
    script = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    done = watchdog.bounded([sys.executable, "-c", script], tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (3, "out\n", "err\n")


def test_the_pass_is_given_what_self_update_left_of_the_fire(watched, monkeypatch):
    """The 25 minutes are the fire's, not the pass's: a self-update that took ten of them
    leaves fifteen, so a slow fetch cannot carry the run past the next fire. The pass
    always gets `MIN_RERUN`."""
    timeouts: list = []
    monkeypatch.setattr(
        watchdog, "run_pass", lambda argv, timeout: timeouts.append(timeout) or (0, "")
    )
    began = time.monotonic() - 10 * 60
    watchdog.run_current([], "dispatch", [], began)
    assert watchdog.TIMEOUT - _dt.timedelta(minutes=11) < timeouts[0]
    assert timeouts[0] <= watchdog.TIMEOUT - _dt.timedelta(minutes=10)
    watchdog.run_current([], "dispatch", [], time.monotonic() - 60 * 60)
    assert timeouts[1] == watchdog.MIN_RERUN


def test_a_fetch_that_says_nothing_is_named_by_its_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(
        watchdog, "git", lambda root, *a: subprocess.CompletedProcess(a, 128, "", "")
    )
    monkeypatch.setattr(watchdog, "FETCH_PAUSE_SECONDS", 0)
    assert watchdog.fetch(tmp_path, "main") == "git exited 128"


def test_a_linked_worktree_is_someone_running_by_hand_and_left_alone(tmp_path):
    (tmp_path / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    assert watchdog.self_update(tmp_path) == (True, "a linked worktree -- left as it is")


CUTOFF = _dt.timedelta(seconds=2)


def cut_off_once_started(monkeypatch, marker: Path) -> None:
    """Start `CUTOFF`'s clock when the pass has written `marker`, not when it is spawned.
    On a loaded PC the interpreter alone took longer than the cutoff, so the stop came
    before the pass had said a word and the medium tier was red (1135f4e2, 2026-12-25)."""

    class Popen(subprocess.Popen):
        def wait(self, timeout=None):
            if timeout == CUTOFF.total_seconds():
                give_up = time.monotonic() + 120
                while not marker.exists() and self.poll() is None and time.monotonic() < give_up:
                    time.sleep(0.05)
                timeout = 0.1
            return super().wait(timeout)

    monkeypatch.setattr(watchdog.subprocess, "Popen", Popen)


def test_the_pass_is_run_and_a_hang_is_cut_off(tmp_path, monkeypatch):
    script = tmp_path / "pass.py"
    script.write_text("import sys\nprint('record')\nsys.exit(3)\n", encoding="utf-8")
    monkeypatch.setattr(watchdog, "PASS", script)
    assert watchdog.run_pass([]) == (3, "record\n")
    marker = tmp_path / "started"
    script.write_text(
        "import pathlib, time\nprint('started', flush=True)\n"
        f"pathlib.Path({str(marker)!r}).touch()\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    cut_off_once_started(monkeypatch, marker)
    code, output = watchdog.run_pass([], CUTOFF)
    assert code is None
    assert output == "started\n", "what it said before the stop is kept"


def test_a_pass_stopped_at_its_timeout_is_not_waited_on_through_an_orphan(tmp_path, monkeypatch):
    """fd5af1b1: `subprocess.run(timeout=)` ended the pass alone and then read its pipes
    with no bound, held open by a process the pass had started whose own parent had
    exited -- so no kill reached it -- and the watchdog ran on for hours, skipping fires.
    The orphan here holds the pass's output for 30 s; the stop comes back well before."""
    script, marker = tmp_path / "pass.py", tmp_path / "started"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        'orphaner = \'import subprocess, sys; subprocess.Popen([sys.executable, "-c", '
        '"import time; time.sleep(30)"])\'\n'
        "subprocess.run([sys.executable, '-c', orphaner])\n"
        "print('started', flush=True)\n"
        f"pathlib.Path({str(marker)!r}).touch()\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(watchdog, "PASS", script)
    cut_off_once_started(monkeypatch, marker)
    code, output = watchdog.run_pass([], CUTOFF)
    assert code is None and "started" in output
    assert time.time() - marker.stat().st_mtime < 20, "waited on the orphan's pipe"


def test_ending_a_tree_that_is_already_gone_raises_nothing():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    watchdog.end_tree(process)


def test_the_pass_runs_in_utf8_mode_so_no_runner_decodes_with_the_console_page(
    tmp_path, monkeypatch
):
    """Dozens of the pass's runners use `text=True` with no encoding; on a cp1252 console
    a child's `\u201d` (0x9d in UTF-8) killed their reader thread twice in one evening.
    UTF-8 mode fixes every one at the process that starts them all."""
    script = tmp_path / "pass.py"
    script.write_text(
        "import subprocess, sys\n"
        "out = subprocess.run([sys.executable, '-c', \"import sys; sys.stdout.buffer.write("
        "'\\u201d'.encode())\"], capture_output=True, text=True).stdout\n"
        "print(sys.flags.utf8_mode, ascii(out))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(watchdog, "PASS", script)
    assert watchdog.run_pass([]) == (0, "1 '\\u201d'\n")


def test_the_pass_is_told_how_long_it_has(tmp_path, monkeypatch):
    """The pass stops launching sessions before this stop rather than being killed in the
    middle of one (2026-10-08 01:00), so it has to know the stop -- a rerun's included,
    which gets only what is left of the fire. `fix-pass.WINDOW_ENV`, spelled here."""
    script = tmp_path / "pass.py"
    script.write_text("import os\nprint(os.environ['DEVKIT_FIX_PASS_SECONDS'])\n", encoding="utf-8")
    monkeypatch.setattr(watchdog, "PASS", script)
    assert watchdog.run_pass([], _dt.timedelta(minutes=7)) == (0, "420\n")
    assert load_script("scripts/fix-pass.py").WINDOW_ENV == watchdog.WINDOW_ENV


def test_a_signature_is_filed_once_and_the_state_survives_corruption(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "REPO_ROOT", tmp_path)
    state = watchdog.load_state(tmp_path / "missing.json")
    assert state == {}
    assert watchdog.file_once(state, "s1", "pass-crashed", "x", "e", NOW)
    assert not watchdog.file_once(state, "s1", "pass-crashed", "x", "e", NOW)
    assert len(findings(tmp_path)) == 1
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    assert watchdog.load_state(tmp_path / "bad.json") == {}


def test_the_default_branch_falls_back_to_main(monkeypatch, tmp_path):
    answers = iter(["origin/master\n", ""])
    monkeypatch.setattr(
        watchdog, "git", lambda root, *a: subprocess.CompletedProcess(a, 0, next(answers), "")
    )
    assert watchdog.default_branch(tmp_path) == "master"
    assert watchdog.default_branch(tmp_path) == "main"


def test_the_rescue_prompt_names_the_failure_the_log_and_the_one_way_out():
    text = watchdog.rescue_prompt("pass-hung", "ran past 25 minutes", "agent/fix-pass-rescue-x")
    assert "(pass-hung): ran past 25 minutes" in text
    assert "logs/fix-pass.watchdog.log" in text and "agent/fix-pass-rescue-x" in text
    assert "regression test" in text and "ship-intent.md" in text


def test_the_rescue_retires_its_own_finding_against_its_branch():
    """755ee62b: the pass sent a ledger sweep at a `pass-hung` finding whose fix (#564)
    the rescue had already shipped, because nothing marked the group as in hand."""
    text = watchdog.rescue_prompt("pass-hung", "ran past 25 minutes", "agent/fix-pass-rescue-x")
    assert f"retire the {watchdog.EVENT} group whose detail starts `pass-hung:`" in text
    assert "--resolve-like <id>" in text and "--pr agent/fix-pass-rescue-x" in text
    assert text.index("ship-intent.md") < text.index("--resolve-like"), "after the fix, not before"


def test_the_marks_spelled_here_are_the_ones_the_pass_reads():
    """Stdlib-only, so it cannot import them; this is what keeps the copies equal."""
    fix_reports = load_script("scripts/fix_reports.py")
    sweep = load_script("scripts/sweep.py")
    assert watchdog.ORIGIN_FILE == fix_reports.ORIGIN_FILE
    assert watchdog.AUTOMERGE_LABEL == sweep.AUTOMERGE_LABEL
    # 9347fab3: a rescue is a background session like any other, told the same rule.
    assert watchdog.FILE_WRITES == load_script("scripts/agent_tabs.py").FILE_WRITES


def test_a_rescue_runs_on_the_token_the_pass_hands_its_fixers(monkeypatch):
    fixer_token = load_script("scripts/fixer_token.py")
    assert watchdog.token_flags() == fixer_token.flags() == []
    fixer_token.save("sk-ant-oat01-" + "x" * 40)
    assert watchdog.token_flags() == fixer_token.flags() != []
    old = NOW.timestamp() - 366 * 24 * 3600
    os.utime(fixer_token.path(), (old, old))
    assert watchdog.token_flags() == fixer_token.flags() == [], "a year is all it is good for"
    monkeypatch.delenv(fixer_token.FILE_ENV)
    monkeypatch.setattr(watchdog.time, "time", lambda: 0.0)
    monkeypatch.setattr(watchdog.Path, "stat", lambda _p: os.stat_result([0] * 10))
    assert watchdog.token_flags() == ["--settings", str(fixer_token.path())], "the same file"
