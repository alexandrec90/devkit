"""`scripts/acceptance.py`: a fix is closed by the numbers this script measured, not by its fixer."""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from support import load_script

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import acceptance as ac

NOON = _dt.datetime(2026, 12, 11, 12, 0)
TIP = "4b08806aaaabbbbccccdddd"
LATER_TIP = "c0ffee00aaaabbbbccccdddd"

# The first check, for the case that started this (tvshell, Bose Revolve II).
SPEAKER = r"""
request = "Even out the speaker volume: quiet speech and loud music should come out close"
symptom = "Speech is too quiet next to music on the Bose Revolve II"
asked = "2026-12-10"
run = [
  '{python} "{checkout}/checks/levels.py" make "{work}/in.wav"',
  '"C:\Program Files\EqualizerAPO\Benchmark.exe" -i "{work}/in.wav" -o "{work}/out.wav" --guid {077ff41c-d517-4090-8739-d579de5f4189} --nopause',
  '{python} "{checkout}/checks/levels.py" report "{work}/out.wav"',
]

[measure.step_gap_db]
max = 16

[measure.peak_dbfs]
below = 0
"""

# Pinned to the machine with the speaker. Top-level keys go above the first table: below
# one, TOML reads them as that table's keys.
PINNED = 'on = "TVPC"\n' + SPEAKER

GOOD = "step_gap_db = 14.3 dB\npeak_dbfs = -1.5 dBFS\n"
LOUDMAX = "step_gap_db = 28.5 dB\npeak_dbfs = -0.2 dBFS\n"


def speaker(text: str = SPEAKER) -> ac.Check:
    check = ac.parse("speaker-levels", text)
    assert not check.problems, check.problems
    return check


class Clock:
    def __init__(self, at: _dt.datetime = NOON):
        self.at = at

    def __call__(self) -> _dt.datetime:
        return self.at

    def advance(self, **delta) -> None:
        self.at += _dt.timedelta(**delta)


class Runner:
    """Each command exits 0; the last one prints `out`. `fail_at` makes that step fail."""

    def __init__(self, out: str = GOOD, fail_at: int = 0):
        self.out, self.fail_at = out, fail_at
        self.switch = "on = 1\n"  # what an `owner_switch` command prints
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, command, _timeout, **kwargs):
        self.calls.append((command, kwargs))
        if len(self.calls) == self.fail_at:
            return subprocess.CompletedProcess(command, 3, "", "device not found\n")
        printed = self.out if "report" in command else ""
        printed = self.switch if "switch" in command else printed
        return subprocess.CompletedProcess(command, 0, printed, "")


class World:
    """One machine's acceptance step, with every reach outside it recorded."""

    def __init__(self, tmp_path: Path, runner: Runner | None = None, host: str = "TVPC"):
        self.root = tmp_path / "devkit"
        self.checkout = tmp_path / "tvshell"
        self.clock = Clock()
        self.runner = runner or Runner()
        self.told: list[tuple[str, str]] = []
        self.attention: list[bool] = []
        self.behind = ""
        self.adopted = False
        # Whether a fixer is sent at each fail before the next run, as the dispatch ledger
        # beside this devkit has it, and whether this PC sends fixers at all.
        self.fixers = True
        self.dispatching("dispatch")
        self.seams = ac.Seams(
            root=self.root,
            runner=self.runner,
            notify=self._notify,
            now=self.clock,
            host=host,
            behind=lambda _checkout, _tip: self.behind,
            adopted=lambda _checkout, _judged, _tip: self.adopted,
        )

    def _notify(self, title: str, message: str, attention: bool = False) -> None:
        self.told.append((title, message))
        self.attention.append(attention)

    def dispatching(self, mode: str) -> None:
        machine = self.root.parent / ".devkit-machine.json"
        machine.write_text(json.dumps({"devkit.fixPass": mode}), encoding="utf-8")

    def send(self, check: ac.Check, **fields) -> None:
        """One session sent at `check` now, as `fix_ledger.record_sent` keeps it."""
        ledger = self.root.parent / ".worktrees" / "dispatch.json"
        ledger.parent.mkdir(exist_ok=True)
        when = self.clock().astimezone(_dt.timezone.utc).isoformat(timespec="seconds")
        entry = {"when": when, "sent": 1, "signature": [ac.finding_id("tvshell", check.id)]}
        ledger.write_text(json.dumps({"k": {**entry, **fields}}), encoding="utf-8")

    def tend(self, check: ac.Check, tip: str = TIP) -> tuple[ac.State, list[str]]:
        if self.fixers:
            self.send(check)
        state, lines = ac.tend("tvshell", self.checkout, check, tip, self.seams)
        ac.save_state("tvshell", check.id, state, self.root)
        return state, lines


def test_a_checkout_off_the_tip_is_not_judged_and_counts_no_fail(tmp_path):
    """801fca17: sports_betting's checkout was behind origin, and a run of its older code
    was counted as a fail of the fix."""
    world = World(tmp_path)
    world.behind = "the checkout is at 117ff16aa, not origin's tip df7b4e5aa"
    state, lines = world.tend(speaker())
    assert world.runner.calls == [] and lines == []
    assert (state.status, state.fails) == (ac.PENDING, 0) and world.behind in state.why
    world.behind = ""
    state, _ = world.tend(speaker())
    assert (state.status, state.why) == (ac.PASSED, "")


def test_a_failed_check_is_not_judged_at_a_new_tip_the_checkout_has_not_reached(tmp_path):
    world = World(tmp_path, Runner(LOUDMAX))
    world.tend(speaker())
    world.behind = "the checkout is at 117ff16aa, not origin's tip df7b4e5aa"
    state, lines = world.tend(speaker(), tip=LATER_TIP)
    assert (state.status, state.fails, lines) == (ac.PENDING, 1, [])
    world.behind = ""
    assert world.tend(speaker(), tip=LATER_TIP)[0].status == ac.REPORTED


def test_behind_names_a_checkout_not_at_the_tip(monkeypatch, tmp_path):
    def git(*_args):
        return subprocess.CompletedProcess([], code, "abc\n", "")

    monkeypatch.setattr(ac.sweep, "git_for", lambda _checkout: git)
    code = 0
    assert ac.behind_tip(tmp_path, "abc") == ""
    assert "at abc, not origin's tip def" in ac.behind_tip(tmp_path, "def")
    code = 128
    assert "an unreadable commit" in ac.behind_tip(tmp_path, "abc")


def test_a_passed_check_that_fails_again_names_the_tip_it_was_measured_at(tmp_path):
    world = World(tmp_path)
    world.tend(speaker())
    world.runner.out = LOUDMAX
    _state, lines = world.tend(speaker(), tip=LATER_TIP)
    assert f"  judged at {LATER_TIP[:9]}" in lines


# --- the check file ----------------------------------------------------------------------


def test_the_speaker_check_reads_as_its_request_commands_and_bounds():
    check = speaker()
    assert check.request.startswith("Even out the speaker volume")
    assert len(check.run) == 3
    assert [(b.name, b.limits) for b in check.bounds] == [
        ("step_gap_db", (("max", 16.0),)),
        ("peak_dbfs", (("below", 0.0),)),
    ]
    assert check.digest == ac.parse("speaker-levels", SPEAKER).digest


def test_a_check_with_no_request_or_numbers_says_so_and_never_raises():
    check = ac.parse("vague", 'run = ["echo hi"]\n')
    assert any("no request" in p for p in check.problems)
    assert any("condition with numbers" in p for p in check.problems)
    assert ac.parse("broken", "this is [not toml").problems[-1].startswith("not TOML")


def test_a_bound_must_be_a_known_comparison_with_a_number():
    text = 'request = "x"\nrun = ["echo"]\n[measure.gap]\nabout = 3\n[measure.peak]\nmax = "low"\n'
    problems = ac.parse("bad", text).problems
    assert any("measure.gap.about is not one of" in p for p in problems)
    assert any("measure.peak.max is not a number" in p for p in problems)


def test_a_check_id_is_a_slug():
    assert ac.parse("Speaker Levels", SPEAKER).problems
    assert ac.finding_id("tvshell", "speaker-levels") == "health::check::tvshell::speaker-levels"


def test_checks_are_read_from_the_ref_not_the_checkout():
    files = {"checks": "levels.py\nspeaker-levels.toml\n", "checks/speaker-levels.toml": SPEAKER}

    def git(*args):
        key = args[-1].split(":", 1)[1]  # `ls-tree <ref>:checks` and `show <ref>:<file>`
        if key not in files:
            return subprocess.CompletedProcess(args, 128, "", "fatal: not a tree")
        return subprocess.CompletedProcess(args, 0, files[key], "")

    [check] = ac.checks_at(git, "origin/main")
    assert check.id == "speaker-levels" and not check.problems
    assert ac.checks_at(lambda *a: subprocess.CompletedProcess(a, 128, "", ""), "origin/main") == []


def test_a_check_pinned_to_one_machine_runs_only_there():
    pinned = speaker(PINNED)
    assert pinned.on == "TVPC"
    assert ac.runs_here(pinned, "tvpc")
    assert not ac.runs_here(pinned, "LAPTOP")
    assert ac.runs_here(speaker(), "LAPTOP")


def test_a_top_level_key_written_under_a_measure_table_says_where_it_belongs():
    """TOML files a key under the last table above it: an `on` at the end of the file is
    `measure.peak_dbfs.on`, and the check would have run on every machine. Two tests
    wrote it there before this message named the cause."""
    problems = ac.parse("speaker-levels", SPEAKER + '\non = "TVPC"\n').problems
    assert problems == (
        "measure.peak_dbfs.on: `on` is a top-level key; move it above the first "
        "[measure.<name>] table",
    )


def test_a_bound_holds_only_when_every_comparison_does():
    bound = ac.Bound("gap", (("min", 2.0), ("below", 16.0)))
    assert bound.holds(2) and bound.holds(15.9)
    assert not bound.holds(1.9) and not bound.holds(16)
    assert bound.said() == ">= 2 and < 16"


def test_a_timeout_is_capped_and_a_bad_one_falls_back_to_the_default():
    long = ac.parse("speaker-levels", "timeout = 99999\n" + SPEAKER)
    assert (long.timeout, long.problems) == (ac.MAX_TIMEOUT, ())
    bad = ac.parse("speaker-levels", "timeout = true\n" + SPEAKER)
    assert bad.timeout == ac.DEFAULT_TIMEOUT
    assert bad.problems == ("timeout is not a positive number of seconds",)
    one = ac.parse("gap", 'request = "r"\nrun = "echo one"\n[measure.gap]\nmax = 1\n')
    assert (one.run, one.problems) == (("echo one",), ())


# --- measuring -----------------------------------------------------------------------------


def test_readings_take_name_equals_value_lines_with_a_unit_and_keep_the_last():
    out = "step 2  -40.0 dBFS\ngap = 3\ngap = 14.3 dB\npeak_dbfs=-1 dBFS\ntime: 4\n"
    assert ac.readings(out) == {"gap": 14.3, "peak_dbfs": -1.0}


def test_the_loudmax_numbers_fail_and_todays_pass():
    check = speaker()
    assert ac.judge(check, ac.readings(GOOD)).passed
    failed = ac.judge(check, ac.readings(LOUDMAX))
    assert not failed.passed
    assert "step_gap_db=28.5 (needs <= 16) FAIL" in failed.lines


def test_a_missing_number_or_a_stopped_run_is_never_a_pass():
    check = speaker()
    missing = ac.judge(check, {"step_gap_db": 3.0})
    assert not missing.passed and "peak_dbfs not measured (needs < 0)" in missing.lines
    assert not ac.judge(check, ac.readings(GOOD), error="step 2 exited 3").passed


def test_placeholders_are_filled_and_other_braces_left_alone():
    places = {"checkout": "C:/tvshell", "work": "W", "python": "py", "home": "C:/Users/me"}
    line = ac.expand('{python} ~/TvShell/x.py "{work}/in.wav" --guid {077ff41c} {checkout}', places)
    assert line == 'py C:/Users/me/TvShell/x.py "W/in.wav" --guid {077ff41c} C:/tvshell'


def test_a_tree_runs_its_own_code_on_the_log_the_installed_program_keeps(tmp_path):
    """1c5032c4: data-lake's check read `{checkout}/logs/lake-dashboard-rounds.log`, which
    a fixer's worktree has not got, so the log was copied in by hand to measure the tree."""
    text = SPEAKER.replace('"{checkout}/checks/levels.py" make', '"{checkout}/c.py" "{deployed}/l"')
    check = ac.parse("speaker-levels", text)
    tree, installed = tmp_path / "tree", tmp_path / "tvshell"
    runner = Runner()
    ac.measure(ac.reading_installed(check, installed), tree, tmp_path / "work", runner, Clock())
    assert f'"{tree}/c.py" "{installed}/l"' in runner.calls[0][0]
    runner = Runner()
    ac.measure(check, installed, tmp_path / "work", runner, Clock())
    assert f'"{installed}/c.py" "{installed}/l"' in runner.calls[0][0]


def test_devkits_own_checks_read_logs_where_the_jobs_write_them():
    """A script that reads `logs/` is handed `{deployed}`: as `{checkout}`, a fixer's
    worktree, it finds none (1c5032c4)."""
    folder = Path(__file__).resolve().parents[1] / "checks"
    handed = [
        (path.name, script, command)
        for path in sorted(folder.glob("*.toml"))
        for command in ac.parse(path.stem, path.read_text(encoding="utf-8")).run
        for script in re.findall(r"\{checkout\}/checks/(\w+\.py)", command)
        if re.search(r"\blogs(/|\"\))|\"logs\"", (folder / script).read_text(encoding="utf-8"))
    ]
    assert [name for name, _, command in handed if "{deployed}" in command]
    # `{checkout}` with nothing after it is the folder itself, handed over as an argument.
    assert [name for name, _, command in handed if re.search(r"\{checkout\}(?!/)", command)] == []


def test_measure_runs_every_step_through_the_shell_in_a_fresh_work_folder(tmp_path):
    runner = Runner()
    work = tmp_path / "work"
    work.mkdir()
    (work / "out.wav").write_text("an earlier run", encoding="utf-8")
    result = ac.measure(speaker(), tmp_path / "tvshell", work, runner, Clock())
    assert result.passed and result.values == {"step_gap_db": 14.3, "peak_dbfs": -1.5}
    assert len(runner.calls) == 3
    assert all(k["shell"] and k["cwd"] == str(work) for _, k in runner.calls)
    assert "--guid {077ff41c-d517-4090-8739-d579de5f4189}" in runner.calls[1][0]
    assert not (work / "out.wav").exists(), "a file from the last run is not this one's"


def test_a_checks_commands_are_told_when_the_running_build_was_installed(tmp_path, monkeypatch):
    """96a98c8f: a check counting misses in a log had no moment to count from, so the one
    miss a deployed fix had ended kept it red for good."""
    monkeypatch.delenv(ac.SINCE_ENV, raising=False)
    dm = ac.deploy_merged
    assert ac.installed_at("tvshell", tmp_path) == ""
    dm.write(dm.Deployed("tvshell", "a", dm.PASSED, "2026-12-24T07:00:00"), "", tmp_path)
    assert ac.installed_at("tvshell", tmp_path) == "2026-12-24T07:00:00"
    red = dm.Deployed("tvshell", "b", dm.FAILED, "2026-12-24T09:00:00", "", "2026-12-24T07:00:00")
    dm.write(red, "", tmp_path)
    since = ac.installed_at("tvshell", tmp_path)
    assert since == "2026-12-24T07:00:00", "a failed deploy leaves the older build running"
    runner = Runner()
    ac.measure(speaker(), tmp_path, tmp_path / "work", runner, Clock(), since)
    assert {k["env"][ac.SINCE_ENV] for _, k in runner.calls} == {since}
    ac.measure(speaker(), tmp_path, tmp_path / "work", runner, Clock())
    assert ac.SINCE_ENV not in runner.calls[-1][1]["env"], "unset when never installed"


def test_a_failed_step_stops_the_run_and_fails_the_check(tmp_path):
    runner = Runner(fail_at=2)
    result = ac.measure(speaker(), tmp_path, tmp_path / "work", runner, Clock())
    assert not result.passed
    assert result.error == "step 2 exited 3: device not found"
    assert len(runner.calls) == 2


# --- judging -------------------------------------------------------------------------------


def test_a_new_check_is_closed_by_its_numbers_alone(tmp_path):
    """No Claude session: one judged each new or edited check until 2026-12-28."""
    world = World(tmp_path)
    state, lines = world.tend(speaker())
    assert (state.status, state.tip, state.fails, lines) == (ac.PASSED, TIP, 0, [])
    assert len(world.runner.calls) == 3, "the check's own commands and nothing else"
    [(title, message)] = world.told
    assert world.attention == [False], "a pass is shown, and needs nothing of the owner"
    assert "passed its check" in title
    assert "step_gap_db=14.3 (needs <= 16) ok" in message
    recorded = ac.check_dir("tvshell", "speaker-levels", world.root) / ac.MEASURED_FILE
    assert json.loads(recorded.read_text(encoding="utf-8"))["passed"] is True


def test_a_new_check_whose_step_broke_is_a_fail_naming_the_step(tmp_path):
    world = World(tmp_path, Runner(fail_at=2))
    state, lines = world.tend(speaker())
    assert (state.status, state.fails, state.why) == (ac.FAILED, 1, ac.MISSED)
    assert "  stopped: step 2 exited 3: device not found" in lines


def test_a_check_left_mid_checker_by_an_older_devkit_is_measured(tmp_path):
    """The states on disk when the checker session went: `checking`, with fields gone."""
    world = World(tmp_path)
    path = ac.check_dir("tvshell", "speaker-levels", world.root) / ac.STATE_FILE
    path.parent.mkdir(parents=True)
    old = {"status": "checking", "digest": speaker().digest, "fails": 1, "verdict": {}}
    path.write_text(json.dumps({**old, "dispatched": "2026-12-28T04:00:00"}), encoding="utf-8")
    state, _ = world.tend(speaker())
    assert (state.status, state.fails) == (ac.PASSED, 1)


def test_a_fail_goes_to_the_fixer_with_the_numbers_until_the_tip_moves(tmp_path):
    world = World(tmp_path, Runner(LOUDMAX))
    _state, first = world.tend(speaker())
    _state, again = world.tend(speaker())
    assert first == again
    assert "  measured: step_gap_db=28.5 (needs <= 16) FAIL; peak_dbfs=-0.2 (needs < 0) ok" in again
    assert "  owner asked: " + speaker().request in again
    state, lines = world.tend(speaker(), tip=LATER_TIP)
    assert (state.status, state.fails, state.tip, lines) == (ac.REPORTED, 2, LATER_TIP, [])


def test_a_devkit_adoption_is_no_attempt_at_a_failed_check(tmp_path):
    """82be234e: an adoption merged after d2-trader's first fail, the check was judged
    at its tip, and reported as failed twice with no fixer ever sent."""
    world = World(tmp_path, Runner(LOUDMAX))
    world.tend(speaker())
    world.adopted = True
    state, lines = world.tend(speaker(), tip=LATER_TIP)
    assert (state.status, state.fails, state.tip) == (ac.FAILED, 1, TIP)
    assert lines, "still red for the project's fixer"
    world.adopted = False
    state, _ = world.tend(speaker(), tip=LATER_TIP)
    assert (state.status, state.tip) == (ac.REPORTED, LATER_TIP)


@pytest.mark.parametrize(
    ("changed", "receipt", "expected"),
    [
        ("DEVKIT_VERSION\n.claude/fixer.md\n.github/workflows/pr-gate.yml\n", 0, True),
        ("DEVKIT_VERSION\napp/filter.py\n", 0, False),
        ("DEVKIT_VERSION\nchecks/levels.toml\n", 0, False),
        # d2-trader #160: a second adoption of one release moves the tip and changes nothing.
        ("", 0, True),
        ("DEVKIT_VERSION\n", 128, False),
    ],
)
def test_adoption_only_reads_the_paths_against_the_receipt(
    monkeypatch, tmp_path, changed, receipt, expected
):
    def git(*args):
        if args[0] == "show":
            files = '{"files": {".claude/fixer.md": "35cd"}}'
            return subprocess.CompletedProcess(args, receipt, files, "")
        return subprocess.CompletedProcess(args, 0, changed, "")

    monkeypatch.setattr(ac.sweep, "git_for", lambda _checkout: git)
    assert ac.adoption_only(tmp_path, TIP, LATER_TIP) is expected
    assert not ac.adoption_only(tmp_path, "", LATER_TIP)


ADOPTS_TWO = "Adopt devkit v0.11.172 (2 vendored file(s)) (#1)"


@pytest.mark.parametrize(
    ("merged", "expected"),
    [
        # d2-trader #147: an adoption also refreshes files the project owns.
        ([(ADOPTS_TWO, "DEVKIT_VERSION", "ruff.toml")], True),
        # More files than it says it wrote: a fixer's work was merged with it.
        ([(ADOPTS_TWO, "DEVKIT_VERSION", "ruff.toml", "app/filter.py")], False),
        # The same file, changed by somebody too.
        ([("Fix the lint", "ruff.toml"), (ADOPTS_TWO, "DEVKIT_VERSION", "ruff.toml")], False),
        ([("Fix the filter", "app/a.py"), (ADOPTS_TWO, "DEVKIT_VERSION", "ruff.toml")], False),
        ([("Refresh the runner", "ruff.toml")], False),
    ],
)
def test_a_file_the_project_owns_is_an_adoptions_only_where_no_other_merge_changed_it(
    monkeypatch, tmp_path, merged, expected
):
    def git(*args):
        said = {
            "show": '{"files": {}}',
            "diff": "\n".join(sorted({path for _s, *paths in merged for path in paths})),
            "log": "".join(f"\0{subject}\n\n" + "\n".join(p) + "\n" for subject, *p in merged),
        }
        return subprocess.CompletedProcess(args, 0, said[args[0]], "")

    monkeypatch.setattr(ac.sweep, "git_for", lambda _checkout: git)
    assert ac.adoption_only(tmp_path, TIP, LATER_TIP) is expected


def test_the_subject_an_adoption_is_known_by_is_the_one_it_commits_with():
    upgrade = load_script("scripts/upgrade-project.py")
    said = ac.ADOPTED.match(upgrade.commit_message("v0.11.172", 7) + " (#162)")
    assert said and said[1] == "7"


def test_a_diff_git_cannot_make_is_not_an_empty_one(monkeypatch, tmp_path):
    def git(*args):
        return subprocess.CompletedProcess(args, 128, "", "fatal: bad object")

    monkeypatch.setattr(ac.sweep, "git_for", lambda _checkout: git)
    assert not ac.adoption_only(tmp_path, TIP, LATER_TIP)


def test_a_fail_that_measures_as_passing_at_the_same_tip_is_closed(tmp_path):
    """5a96047f: pathswitch's old tray was read minutes before a fixer installed the new
    one over SSH, and the red at that tip kept sending fixers at a check that now
    measured PASS."""
    world = World(tmp_path, Runner(LOUDMAX))
    state, lines = world.tend(speaker())
    assert (state.status, state.why) == (ac.FAILED, ac.MISSED) and lines
    state, again = world.tend(speaker())
    assert (state.status, state.fails, again) == (ac.FAILED, 1, lines), "one fail a tip"
    world.runner.out = GOOD  # the install landed without a merge
    state, lines = world.tend(speaker())
    assert (state.status, state.tip, lines) == (ac.PASSED, TIP, [])
    assert "passed its check" in world.told[-1][0]


def test_a_wait_does_not_end_the_fail_of_a_case_never_seen():
    """Or the wait would begin again at once, a fail and a notice every two weeks for good."""
    short = ac.judge(waits(), ac.readings(NOT_YET))
    held = ac.judge(waits(), ac.readings(HELD_ON))
    missed = ac.judge(waits(), ac.readings(WENT_DARK))
    never, on_numbers = ac.State(why=ac.CASE_NEVER_SEEN), ac.State(why=ac.MISSED)
    assert not ac.closes(short, never) and ac.closes(short, on_numbers)
    assert ac.closes(held, never) and not ac.closes(missed, on_numbers)


def _twice_failed(world: World) -> ac.State:
    """`speaker()` failed twice, at two tips."""
    world.tend(speaker())
    return world.tend(speaker(), tip=LATER_TIP)[0]


def test_the_second_fail_is_reported_and_sends_no_further_fixer(tmp_path):
    world = World(tmp_path, Runner(LOUDMAX))
    state = _twice_failed(world)
    assert (state.status, state.fails) == (ac.REPORTED, 2)
    [(title, message)] = world.told
    assert world.attention == [False], "it is on the harness ledger, not the owner's"
    assert "failed its check 2 times" in title and "step_gap_db=28.5" in message
    state, lines = world.tend(speaker(), tip="f" * 24)
    assert (state.status, lines) == (ac.REPORTED, [])


def test_a_merge_with_no_fixer_sent_is_no_attempt(tmp_path):
    """ibkr_trader's questrade-every-pc, 2026-12-29: two unrelated merges landed half an hour
    after its first fail, on a PC whose login was gone, and it was written off as failed
    twice with no fixer ever sent."""
    world = World(tmp_path, Runner(LOUDMAX))
    world.fixers = False
    world.tend(speaker())
    world.clock.advance(minutes=30)
    state, lines = world.tend(speaker(), tip=LATER_TIP)
    assert (state.status, state.fails) == (ac.FAILED, 1)
    assert any(line.startswith("FAILED ") for line in lines), "still red, so one is sent"
    world.clock.advance(minutes=30)
    world.send(speaker(), dead="ended without an outcome")
    assert world.tend(speaker(), tip="d" * 24)[0].fails == 1, "a session that died is none"
    world.send(speaker())
    world.clock.advance(hours=1)
    assert world.tend(speaker(), tip="e" * 24)[0].status == ac.REPORTED


def test_a_session_sent_before_the_fail_is_no_attempt_at_it(tmp_path):
    world = World(tmp_path, Runner(LOUDMAX))
    world.fixers = False
    world.send(speaker())
    world.clock.advance(hours=1)
    world.tend(speaker())
    world.clock.advance(hours=1)
    assert world.tend(speaker(), tip=LATER_TIP)[0].status == ac.FAILED


def test_a_session_sent_at_another_check_is_none_at_this_one(tmp_path):
    world = World(tmp_path, Runner(LOUDMAX))
    finding = ac.finding_id("tvshell", speaker().id)
    assert not ac.fixer_sent(world.root, finding), "no ledger yet"
    world.send(speaker())
    assert ac.fixer_sent(world.root, finding)
    assert not ac.fixer_sent(world.root, ac.finding_id("tvshell", "another"))


def test_a_check_written_off_with_no_fixer_ever_sent_is_red_again(tmp_path):
    world = World(tmp_path, Runner(LOUDMAX))
    assert _twice_failed(world).status == ac.REPORTED
    world.fixers = False
    (tmp_path / ".worktrees" / "dispatch.json").unlink()
    state, lines = world.tend(speaker(), tip="f" * 24)
    assert (state.status, state.fails) == (ac.FAILED, 1) and lines


def test_a_pc_that_sends_no_fixer_reports_a_check_at_its_first_fail(tmp_path):
    """Its reds are its own to send at and it sends nobody, so the one road to a session is
    the harness ledger, which the PC that does send reads."""
    world = World(tmp_path, Runner(LOUDMAX))
    world.fixers = False
    world.dispatching("off")
    state, lines = world.tend(speaker())
    assert (state.status, state.fails, lines) == (ac.REPORTED, 1, [])
    assert world.tend(speaker())[0].status == ac.REPORTED


def test_an_edited_reported_check_is_judged_again_with_a_fresh_count(tmp_path):
    """The fleet audit of 2026-12-27: a rewrite of a reported check was never read."""
    world = World(tmp_path, Runner(LOUDMAX))
    assert _twice_failed(world).status == ac.REPORTED
    edited = speaker(SPEAKER.replace("max = 16", "max = 12"))
    state, _ = world.tend(edited, tip="f" * 24)
    assert (state.status, state.fails, state.digest) == (ac.FAILED, 1, edited.digest)


def test_a_reported_check_is_measured_again_once_a_day_and_a_pass_closes_it(tmp_path):
    """Three checks last failed because `gh` had not answered, one naming its rate limit,
    and stood three days with nothing asking again."""
    world = World(tmp_path, Runner(LOUDMAX))
    _twice_failed(world)
    runs = len(world.runner.calls)
    world.runner.out = GOOD
    world.tend(speaker(), tip=LATER_TIP)
    assert len(world.runner.calls) == runs, "not on every health run"
    world.runner.out = LOUDMAX
    world.clock.at += ac.REPORTED_RETRY
    state, lines = world.tend(speaker(), tip=LATER_TIP)
    assert (state.status, state.retried, lines) == (
        ac.REPORTED,
        ac.now_stamp(world.clock()),
        [],
    )
    world.runner.out = GOOD
    world.clock.at += ac.REPORTED_RETRY
    state, _ = world.tend(speaker(), tip=LATER_TIP)
    assert (state.status, state.fails) == (ac.PASSED, 0)
    assert "passed its check" in world.told[-1][0]


def test_reopen_sends_a_reported_check_back_with_a_fresh_count(monkeypatch):
    args = ac.build_parser().parse_args(["reopen", "tvshell", "speaker-levels"])
    monkeypatch.setattr(ac, "load_state", lambda _p, _i: ac.State(ac.REPORTED, fails=2))
    saved: list[ac.State] = []
    monkeypatch.setattr(ac, "save_state", lambda _p, _i, state: saved.append(state))
    assert ac.cmd_reopen(args) == 0
    assert (saved[0].status, saved[0].fails, saved[0].digest) == (ac.PENDING, 0, "")


def test_the_owner_hears_the_numbers_never_a_fixers_account():
    measured = {"lines": ["step_gap_db=14.3 (needs <= 16) ok"], "error": ""}
    passed = ac.State(ac.PASSED, measured=measured)
    title, message = ac.owner_message("tvshell", speaker(), passed)
    assert title == "tvshell: fix passed its check (speaker-levels)"
    assert message.startswith("Passed. Asked: Even out the speaker volume")
    assert "Measured: step_gap_db=14.3" in message
    failed = ac.State(ac.REPORTED, fails=2, measured={"error": "step 2 exited 1: no device"})
    title, message = ac.owner_message("tvshell", speaker(), failed)
    assert title == "tvshell: fix failed its check 2 times (speaker-levels)"
    assert "Measured: nothing measured (step 2 exited 1: no device)" in message
    assert "Nothing for you to do" in message, "2026-12-25: twenty of these read as chores"


def test_failed_lines_give_the_fixer_the_request_numbers_and_never_to_loosen_it():
    state = ac.State(
        ac.FAILED,
        fails=1,
        measured={"lines": ["step_gap_db=28.5 (needs <= 16) FAIL"], "error": "step 3 exited 2"},
    )
    lines = ac.failed_lines("tvshell", speaker(), state, "the numbers miss")
    assert lines[0] == "FAILED health::check::tvshell::speaker-levels - the numbers miss"
    assert "  measured: step_gap_db=28.5 (needs <= 16) FAIL" in lines
    assert "  stopped: step 3 exited 2" in lines
    assert "never loosen the check" in lines[-1]
    assert "repairing that command is the fix" in lines[-1]
    bare = ac.failed_lines("tvshell", speaker(), ac.State(ac.FAILED, fails=1), "why")
    assert "  measured: nothing measured" in bare
    assert not any(line.startswith("  stopped") for line in bare)


def test_failed_lines_carry_what_the_check_printed_for_its_reader():
    """8a6b7a02: `delayed_by = syncthing.exe` named the program and so the project to fix,
    and the red said only `programs_in_the_way=1`."""
    output = (
        "$ python steam_shutdown.py --since 2026-12-22\n"
        "step_gap_db = 28.5\ndelayed_by = steam.exe\ndelayed_by = syncthing.exe, tvshell.exe\n"
        "a sentence = is not one\nstarts = 3\n"
    )
    assert ac.said_unbounded(speaker(), output) == [
        "delayed_by = syncthing.exe, tvshell.exe",
        "starts = 3",
    ]
    state = ac.State(ac.FAILED, fails=1, measured={"lines": [], "output": output})
    lines = ac.failed_lines("tvshell", speaker(), state, "why")
    assert "  also printed: delayed_by = syncthing.exe, tvshell.exe; starts = 3" in lines
    silent = ac.failed_lines("tvshell", speaker(), ac.State(ac.FAILED, fails=1), "why")
    assert not any(line.startswith("  also printed") for line in silent)


def test_a_measurement_summary_names_what_stopped_it():
    assert ac.Measurement(True, lines=("a=1 ok", "b=2 ok")).summary() == "a=1 ok; b=2 ok"
    assert ac.Measurement(False, error="step 1 exited 1").summary() == (
        "nothing measured -- step 1 exited 1"
    )


def test_check_on_origin_reads_the_default_branch_and_refuses_an_unknown_id(tmp_path, monkeypatch):
    files = {"checks": "speaker-levels.toml\n", "checks/speaker-levels.toml": SPEAKER}
    refs: list[str] = []

    def git(*args):
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(args, 0, "5d994d4aaaa\n", "")
        ref, key = args[-1].split(":", 1)
        refs.append(ref)
        return subprocess.CompletedProcess(args, 0, files.get(key, ""), "")

    monkeypatch.setattr(ac, "_checkout", lambda project, _root: tmp_path / project)
    monkeypatch.setattr(ac.sweep, "git_for", lambda _checkout: git)
    monkeypatch.setattr(ac.tb, "detect_default_branch", lambda _git, fallback: "trunk")
    checkout, check = ac.check_on_origin("tvshell", "speaker-levels", tmp_path)
    assert (checkout, check.id, set(refs)) == (
        tmp_path / "tvshell",
        "speaker-levels",
        {"origin/trunk"},
    )
    try:
        ac.check_on_origin("tvshell", "missing", tmp_path)
    except SystemExit as exc:
        assert "no checks/missing.toml on origin/trunk" in str(exc)
    else:
        raise AssertionError("an unknown check id must stop the command")


def test_check_on_origin_refuses_a_checkout_not_yet_at_the_tip(tmp_path, monkeypatch):
    """d8dde0d1: a checker dispatched at photolab's tip 5d994d4 measured the checkout
    while it was still on 284a810, and judged the old code's error as the fix's fail."""
    files = {"checks": "speaker-levels.toml\n", "checks/speaker-levels.toml": SPEAKER}
    shas = {"HEAD^{commit}": "284a810bbbb", "origin/main^{commit}": "5d994d4aaaa"}

    def git(*args):
        if args[0] == "rev-parse":
            sha = shas.get(args[-1], "")
            return subprocess.CompletedProcess(args, 0 if sha else 128, sha + "\n", "")
        return subprocess.CompletedProcess(args, 0, files.get(args[-1].split(":", 1)[1], ""), "")

    monkeypatch.setattr(ac, "_checkout", lambda project, _root: tmp_path / project)
    monkeypatch.setattr(ac.sweep, "git_for", lambda _checkout: git)
    monkeypatch.setattr(ac.tb, "detect_default_branch", lambda _git, fallback: "main")
    with pytest.raises(SystemExit, match=r"at 284a810bb, not origin/main 5d994d4aa: nothing"):
        ac.check_on_origin("photolab", "speaker-levels", tmp_path)
    shas["HEAD^{commit}"] = ""
    with pytest.raises(SystemExit, match="an unreadable commit"):
        ac.check_on_origin("photolab", "speaker-levels", tmp_path)
    shas["HEAD^{commit}"] = shas["origin/main^{commit}"]
    assert ac.check_on_origin("photolab", "speaker-levels", tmp_path)[1].id == "speaker-levels"


def test_off_tip_is_empty_only_when_head_and_origin_name_one_commit():
    def git_at(head, tip):
        def git(*args):
            sha = head if args[-1].startswith("HEAD") else tip
            return subprocess.CompletedProcess(args, 0 if sha else 128, sha, "")

        return git

    assert ac.off_tip(git_at("abc", "abc"), "main") == ""
    assert "not origin/main abc" in ac.off_tip(git_at("old", "abc"), "main")
    assert "(unreadable)" in ac.off_tip(git_at("abc", ""), "main")
    assert ac.off_tip(git_at("", ""), "main") != ""


def test_cmd_measure_records_the_numbers_itself_and_exits_on_the_verdict(
    tmp_path, monkeypatch, capsys
):
    recorded: list[ac.Measurement] = []
    monkeypatch.setattr(ac, "check_on_origin", lambda _p, _i: (tmp_path, speaker()))
    monkeypatch.setattr(ac, "record_measured", lambda _p, _i, result: recorded.append(result))
    args = ac.build_parser().parse_args(["measure", "tvshell", "speaker-levels"])
    monkeypatch.setattr(ac, "installed_at", lambda project: f"installed {project}")
    since: list[str] = []
    answers = iter(
        [ac.Measurement(True, lines=("a=1 ok",)), ac.Measurement(False, lines=("a=9 FAIL",))]
    )
    monkeypatch.setattr(ac, "measure", lambda *_a, **k: since.append(k["since"]) or next(answers))
    assert ac.cmd_measure(args) == 0
    assert ac.cmd_measure(args) == 1
    assert [r.passed for r in recorded] == [True, False]
    assert since == ["installed tvshell"] * 2, "by hand counts from what the health run does"
    assert "FAIL: a=9 FAIL" in capsys.readouterr().out
    broken = ac.parse("speaker-levels", 'request = "x"\n')
    monkeypatch.setattr(ac, "check_on_origin", lambda _p, _i: (tmp_path, broken))
    assert ac.cmd_measure(args) == 2 and len(recorded) == 2


def test_cmd_measure_of_a_tree_runs_its_own_check_there_and_records_nothing(
    tmp_path, monkeypatch, capsys
):
    """f3c2b614: a fixer told to measure its change got origin's check, run in the
    project's main checkout, and ran its edited check's command by hand instead."""
    tree = tmp_path / "tree"
    (tree / "checks").mkdir(parents=True)
    text = SPEAKER.replace('levels.py" make', 'levels.py" "{deployed}/x.log" make')
    (tree / "checks" / "speaker-levels.toml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(ac, "check_on_origin", lambda *_a: pytest.fail("read origin"))
    monkeypatch.setattr(ac, "record_measured", lambda *_a: pytest.fail("recorded"))
    ran: list[tuple] = []

    def measured(check, checkout, work, since):
        ran.append((check.id, checkout, work.name))
        assert str(tmp_path / "tvshell" / "x.log") in check.run[0].replace("/", os.sep)
        return ac.Measurement(True, lines=("a=1 ok",))

    monkeypatch.setattr(ac, "measure", measured)
    monkeypatch.setattr(ac, "_checkout", lambda project, _root: tmp_path / project)
    command = ["measure", "tvshell", "speaker-levels", "--checkout", str(tree)]
    assert ac.cmd_measure(ac.build_parser().parse_args(command)) == 0
    assert ran == [("speaker-levels", tree.resolve(), ac.TREE_WORK_DIR)]
    assert "PASS: a=1 ok" in capsys.readouterr().out
    with pytest.raises(SystemExit, match=r"missing\.toml"):
        ac.check_in_tree(tree, "missing")


def test_cmd_list_prints_every_check_on_this_machine(tmp_path, monkeypatch, capsys):
    ac.save_state("tvshell", "speaker-levels", ac.State(ac.FAILED, fails=1, why="missed"), tmp_path)
    real = ac.load_state
    monkeypatch.setattr(ac, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(ac, "load_state", lambda p, i: real(p, i, tmp_path))
    assert ac.cmd_list(ac.build_parser().parse_args(["list"])) == 0
    assert capsys.readouterr().out.strip() == "tvshell/speaker-levels: failed (fails 1)  missed"


# --- after the pass ------------------------------------------------------------------------


def test_a_passed_check_is_measured_again_on_every_run(tmp_path):
    world = World(tmp_path)
    world.tend(speaker())
    state, lines = world.tend(speaker())
    assert (state.status, lines) == (ac.PASSED, [])
    assert len(world.runner.calls) == 6 and len(world.told) == 1, "told once"
    assert state.measured["values"] == {"step_gap_db": 14.3, "peak_dbfs": -1.5}


def test_a_passed_check_that_breaks_later_is_red_under_its_id(tmp_path):
    world = World(tmp_path)
    world.tend(speaker())
    world.runner.out = LOUDMAX
    state, lines = world.tend(speaker())
    assert state.status == ac.PASSED, "a regression is a health red, not a reopened request"
    assert lines[0] == (
        "FAILED health::check::tvshell::speaker-levels - a passed check fails again"
    )


def test_an_edited_check_is_judged_again_and_keeps_its_fail_count(tmp_path):
    """A pass under the old text does not carry over, and an edit cannot buy a fixer a
    fresh count."""
    world = World(tmp_path, Runner(LOUDMAX))
    world.tend(speaker())
    edited = speaker(SPEAKER.replace("max = 16", "max = 20"))
    state, _ = world.tend(edited)
    assert (state.status, state.fails, state.digest) == (ac.REPORTED, 2, edited.digest)


def test_an_unusable_check_is_red_naming_what_is_wrong(tmp_path):
    world = World(tmp_path)
    broken = ac.parse("speaker-levels", 'request = "x"\nrun = ["echo"]\n')
    _state, lines = world.tend(broken)
    assert lines == [
        "FAILED health::check::tvshell::speaker-levels - check file unusable: "
        "no [measure.<name>] table: a pass needs a condition with numbers"
    ]
    assert world.runner.calls == []


def test_tend_project_passes_over_a_check_another_machine_measures(tmp_path):
    world = World(tmp_path, host="LAPTOP")
    files = {"checks": "a.toml\n", "checks/a.toml": PINNED}

    def git(*args):
        key = args[-1].split(":", 1)[1]
        return subprocess.CompletedProcess(args, 0, files.get(key, ""), "")

    assert ac.tend_project("tvshell", world.checkout, git, "origin/main", TIP, world.seams) == (
        False,
        [],
    )
    assert world.runner.calls == []


def test_checks_here_on_a_pc_not_the_project_s_takes_only_the_checks_pinned_to_it():
    files = {"checks": "a.toml\nb.toml\n", "checks/a.toml": PINNED, "checks/b.toml": SPEAKER}

    def git(*args):
        key = args[-1].split(":", 1)[1]
        return subprocess.CompletedProcess(args, 0, files.get(key, ""), "")

    def ids(host: str, pinned_only: bool) -> list[str]:
        found = ac.checks_here(git, "origin/main", host, pinned_only=pinned_only)
        return [check.id for check in found]

    assert ids("tvpc", pinned_only=False) == ["a", "b"]
    assert ids("tvpc", pinned_only=True) == ["a"], "an unpinned check is its owner's"
    assert ids("LAPTOP", pinned_only=False) == ["b"]
    assert ids("LAPTOP", pinned_only=True) == []


def test_tend_checks_tends_each_check_handed_it_and_says_whether_there_was_any(tmp_path):
    world = World(tmp_path, host="TVPC")
    assert ac.tend_checks("tvshell", world.checkout, [], TIP, world.seams) == (False, [])
    has, _ = ac.tend_checks("tvshell", world.checkout, [speaker(PINNED)], TIP, world.seams)
    assert has
    assert ac.load_state("tvshell", "speaker-levels", world.root).status == ac.PASSED


# --- the owner's switch --------------------------------------------------------------------

# tvshell's leveller, which the owner turns off from a tray icon (6977cdae): the check
# measured the live chain, and was red while the owner had it off on purpose.
SWITCHED = "owner_switch = '{python} \"{checkout}/tvshell/speaker.py\" switch'\n" + SPEAKER


def test_an_owner_switch_is_read_as_its_commands_and_a_bad_one_says_so():
    check = speaker(SWITCHED)
    assert check.owner_switch == ('{python} "{checkout}/tvshell/speaker.py" switch',)
    assert speaker().owner_switch == ()
    bad = ac.parse("speaker-levels", "owner_switch = 3\n" + SPEAKER)
    assert bad.problems == ("owner_switch is not a list of commands",)
    under = ac.parse("speaker-levels", SPEAKER + "owner_switch = 'x'\n")
    assert "`owner_switch` is a top-level key" in under.problems[0]


def test_only_a_switch_that_ran_and_printed_on_0_reads_as_off(tmp_path):
    check, work = speaker(SWITCHED), tmp_path / "work"
    runner = Runner()
    runner.switch = "on = 0\n"
    assert ac.switched_off(check, tmp_path, work, runner)
    for printed in ("on = 1\n", "leveller: unknown\n", ""):
        runner.switch = printed
        assert not ac.switched_off(check, tmp_path, work, runner), printed
    runner = Runner(fail_at=1)
    runner.switch = "on = 0\n"
    assert not ac.switched_off(check, tmp_path, work, runner), "a failed switch never quiets"
    assert not ac.switched_off(speaker(), tmp_path, work, Runner())


def test_a_check_the_owner_switched_off_is_neither_red_nor_measured(tmp_path):
    world = World(tmp_path, Runner(LOUDMAX))
    check = speaker(SWITCHED)
    state, lines = world.tend(check)
    assert state.status == ac.FAILED and lines[0].startswith("FAILED ")
    world.runner.switch = "on = 0\n"
    world.runner.calls.clear()
    state, lines = world.tend(check)
    assert state.status == ac.FAILED, "the fail stands for when it is switched back on"
    assert lines == ["acceptance tvshell/speaker-levels: switched off by the owner -- not measured"]
    [(command, _kwargs)] = world.runner.calls
    assert command.endswith(f'"{world.checkout}/tvshell/speaker.py" switch'), "only the switch"
    world.runner.switch = "on = 1\n"
    _state, lines = world.tend(check)
    assert lines[0].startswith("FAILED health::check::tvshell::speaker-levels")


def test_a_new_check_switched_off_stays_pending(tmp_path):
    world = World(tmp_path)
    world.runner.switch = "on = 0\n"
    state, lines = world.tend(speaker(SWITCHED))
    assert state.status == ac.PENDING
    assert lines[0].endswith("switched off by the owner -- not measured")


def test_the_fixer_is_told_what_an_owner_switch_is_for():
    said = " ".join(ac.failed_lines("tvshell", speaker(), ac.State(fails=1), "missed"))
    assert "owner_switch" in said and "never loosen the check" in said


# --- waiting for the owner's case -----------------------------------------------------------

# tvshell's desk-media (c06c9924): a pass needs the owner to leave a video playing with
# nobody at the PC, and a `min` on those minutes failed the fix on an evening they used it.
WAITS = r"""
request = "I don't want monitors to turn off when there's any media playing on them"
case = "idle_video_minutes"
run = ['{python} "{checkout}/checks/desk_media.py" report']

[measure.standby_under_media]
max = 0

[measure.idle_video_minutes]
min = 3
"""
NOT_YET = "standby_under_media = 0\nidle_video_minutes = 1\n"
HELD_ON = "standby_under_media = 0\nidle_video_minutes = 4\n"
WENT_DARK = "standby_under_media = 2\nidle_video_minutes = 1\n"


def waits(text: str = WAITS) -> ac.Check:
    check = ac.parse("desk-media", text)
    assert not check.problems, check.problems
    return check


def _waiting(world: World) -> ac.State:
    world.runner.out = NOT_YET
    return world.tend(waits())[0]


def test_a_case_names_a_measure_with_a_least_count():
    assert waits().case == "idle_video_minutes"
    assert speaker().case == ""
    for named in ("standby_under_media", "unmeasured"):
        bad = ac.parse(
            "desk-media", WAITS.replace('case = "idle_video_minutes"', f"case = '{named}'")
        )
        assert any(p.startswith(f"case {named!r} ") for p in bad.problems), bad.problems
    under = ac.parse("desk-media", WAITS + 'case = "idle_video_minutes"\n')
    assert any("`case` is a top-level key" in p for p in under.problems)


def test_only_a_case_short_of_its_count_waits_and_every_other_miss_is_a_fail():
    def judged(out: str, error: str = "") -> tuple[bool, bool]:
        result = ac.judge(waits(), ac.readings(out), error)
        return result.passed, result.waiting

    assert judged(NOT_YET) == (False, True)
    assert judged(HELD_ON) == (True, False)
    assert judged(WENT_DARK) == (False, False), "the symptom seen is a fail, waited for or not"
    assert judged("standby_under_media = 0\n") == (False, False), "an unread case is no wait"
    assert judged("idle_video_minutes = 1\n") == (False, False)
    assert judged(NOT_YET, "step 1 exited 1") == (False, False)
    lines = ac.judge(waits(), ac.readings(NOT_YET)).lines
    assert "idle_video_minutes=1 (needs >= 3) not yet" in lines


def test_a_case_that_has_not_happened_is_shown_waiting_and_counts_no_fail(tmp_path):
    world = World(tmp_path)
    state = _waiting(world)
    assert (state.status, state.fails) == (ac.WAITING, 0)
    [(title, message)] = world.told
    assert title == "tvshell: fix waits for its case (desk-media)"
    assert "idle_video_minutes=1 (needs >= 3) not yet" in message
    for _ in range(6):
        world.clock.advance(hours=2)
        state, lines = world.tend(waits(), tip=LATER_TIP)
        assert (state.status, state.fails) == (ac.WAITING, 0)
        [line] = lines
        assert line.startswith("acceptance tvshell/desk-media: waiting for its case")
    assert len(world.told) == 1, "one notice"


def test_a_waiting_check_closes_by_itself_once_the_case_happens(tmp_path):
    world = World(tmp_path)
    _waiting(world)
    world.runner.out = HELD_ON
    state, lines = world.tend(waits())
    assert (state.status, lines) == (ac.PASSED, [])
    assert "passed its check" in world.told[-1][0]
    world.runner.out = NOT_YET
    state, lines = world.tend(waits())
    assert (state.status, lines) == (ac.PASSED, []), "no new case is no regression"
    world.runner.out = WENT_DARK
    assert world.tend(waits())[1][0].startswith("FAILED health::check::tvshell::desk-media")


def test_the_symptom_seen_while_waiting_is_a_fail_for_the_fixer(tmp_path):
    world = World(tmp_path)
    _waiting(world)
    world.runner.out = WENT_DARK
    state, lines = world.tend(waits(), tip=LATER_TIP)
    assert (state.status, state.fails, state.tip) == (ac.FAILED, 1, LATER_TIP)
    assert lines[0].startswith("FAILED health::check::tvshell::desk-media - the measured numbers")
    state, _ = world.tend(waits(), tip=LATER_TIP)
    assert (state.status, state.fails) == (ac.FAILED, 1), "one fail until a fix moves the tip"


def test_a_case_never_seen_is_a_fail_at_the_check_after_its_deadline(tmp_path):
    world = World(tmp_path)
    _waiting(world)
    world.clock.at += ac.CASE_DEADLINE
    state, lines = world.tend(waits())
    assert (state.status, state.fails, state.why) == (ac.FAILED, 1, ac.CASE_NEVER_SEEN)
    assert lines[-1] == ac.FIND_THE_CASE


def test_a_rarer_case_is_waited_for_as_long_as_its_check_says(tmp_path):
    rare = waits("case_days = 45\n" + WAITS)
    world = World(tmp_path)
    world.runner.out = NOT_YET
    assert world.tend(rare)[0].status == ac.WAITING
    world.clock.at += ac.CASE_DEADLINE
    assert world.tend(rare)[0].status == ac.WAITING
    world.clock.at += _dt.timedelta(days=45) - ac.CASE_DEADLINE
    assert world.tend(rare)[0].why == ac.CASE_NEVER_SEEN


def test_case_days_is_capped_and_a_bad_one_is_a_problem():
    assert waits().case_days == ac.CASE_DEADLINE.days
    assert waits("case_days = 999\n" + WAITS).case_days == ac.MAX_CASE_DAYS
    for wrong in ("0", "true", "nan", '"30"'):
        bad = ac.parse("desk-media", f"case_days = {wrong}\n{WAITS}")
        assert bad.problems == ("case_days is not a positive number of days",)
        assert bad.case_days == ac.CASE_DEADLINE.days


def test_a_second_short_count_of_the_case_fails():
    """f21e2f1e: pathswitch's fixer added a `min` on `logins_seen` beside the `case`, and
    the check went from WAITING to FAIL -- only the one measure `case` names waits."""
    second = waits(WAITS + "\n[measure.videos_seen]\nmin = 1\n")
    judged = ac.judge(second, ac.readings(NOT_YET + "videos_seen = 0\n"))
    assert judged.verdict() == "FAIL"


def test_cmd_measure_says_waiting_and_exits_on_neither_pass_nor_fail(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ac, "check_on_origin", lambda _p, _i: (tmp_path, waits()))
    monkeypatch.setattr(ac, "record_measured", lambda *_a: None)
    waiting = ac.judge(waits(), ac.readings(NOT_YET))
    monkeypatch.setattr(ac, "measure", lambda *_a, **_k: waiting)
    args = ac.build_parser().parse_args(["measure", "tvshell", "desk-media"])
    assert ac.cmd_measure(args) == 3
    assert "WAITING: " in capsys.readouterr().out


# --- a peer that cannot be reached ------------------------------------------------------------

# after-merge-trees-let-go (2026-12-24): its one command reads desktop-b9fc8vp over ssh,
# and that PC was off, so the fix was failed on a run that measured nothing.
AWAY = "ssh: connect to host 100.64.0.1 port 22: Connection timed out"
HUNG = "timed out after 300s; ended it and its children"
REMOTE = WAITS.replace(
    """'{python} "{checkout}/checks/desk_media.py" report'""", "'ssh peer report'"
)


class Peer:
    """The peer's ssh: `said` on stderr at exit `code`, or `out` once `code` is 0."""

    def __init__(self, said: str = AWAY, code: int = 255):
        self.said, self.code, self.out, self.calls = said, code, NOT_YET, 0

    def __call__(self, command, _timeout, **_kwargs):
        self.calls += 1
        if self.code:
            return subprocess.CompletedProcess(command, self.code, "", f"{self.said}\n")
        return subprocess.CompletedProcess(command, 0, self.out, "")


def _peer_check() -> ac.Check:
    check = waits(REMOTE)
    assert check.run == ("ssh peer report",)
    return check


@pytest.mark.parametrize(
    ("said", "code", "unreached"),
    [
        (AWAY, 255, True),
        ("ssh: Could not resolve hostname peer: No such host is known.", 255, True),
        (AWAY, 1, False),
        ("me@peer: Permission denied (publickey).", 255, False),
        ("Host key verification failed.", 255, False),
        ("the remote command's own 255", 255, False),
        (HUNG, 124, True),
        (f"{HUNG}\nand more", 124, False),
        ("the remote command's own 124", 124, False),
    ],
)
def test_only_sshs_own_failure_to_connect_reads_as_unreached(tmp_path, said, code, unreached):
    result = ac.measure(_peer_check(), tmp_path, tmp_path / "work", Peer(said, code), Clock())
    assert result.unreached is unreached
    assert not result.passed and not result.waiting, "unreached is never a pass"


def test_a_step_that_is_not_ssh_is_never_unreached(tmp_path):
    """A script that prints ssh's words still says for itself what it could not read."""
    result = ac.measure(waits(), tmp_path, tmp_path / "work", Peer(), Clock())
    assert not result.unreached
    assert ac.never_connected("ssh.exe peer report", 255, AWAY)
    assert not ac.never_connected("", 255, AWAY)
    assert not ac.never_connected("python slow.py", 124, HUNG)


def test_the_runner_says_what_a_hung_ssh_is_told_by(tmp_path):
    """The words `never_connected` waits for are the ones the real runner prints."""
    slow = [sys.executable, "-c", "import time; time.sleep(60)"]
    done = ac.sweep.run_bounded(slow, 1, cwd=str(tmp_path))
    assert ac.never_connected("ssh peer report", done.returncode, f"{done.stdout}{done.stderr}")


def test_a_reported_check_whose_peer_hangs_is_asked_again_and_not_filed_again(tmp_path):
    """2367be02: `retried` is what files a reported check again as a fix that did not hold."""
    world = World(tmp_path, Peer(HUNG, 124))
    held = ac.State(ac.REPORTED, _peer_check().digest, fails=2, concluded="2020-01-01T00:00:00")
    ac.save_state("tvshell", "desk-media", held, world.root)
    for calls in (1, 2):
        state, lines = world.tend(_peer_check())
        assert (state.status, state.retried, lines) == (ac.REPORTED, "", [])
        assert world.runner.calls == calls


@pytest.mark.parametrize(
    ("said", "unreached"),
    [
        ("GraphQL: API rate limit already exceeded for user ID 1.", True),
        ("HTTP 403: API rate limit exceeded for user ID 1.", True),
        ("HTTP 404: Not Found (https://api.github.com/repos/o/r)", False),
        ("HTTP 502: Bad Gateway (https://api.github.com/graphql)", True),
        ("gh: Bad Gateway (HTTP 502)", True),
        # `gh` with no network: its reason is not the last line it prints.
        (
            "error connecting to api.github.com\n"
            "check your internet connection or https://githubstatus.com",
            True,
        ),
        ("fatal: unable to access 'https://github.com/o/r/': Failed to connect to it", True),
        ("subprocess.TimeoutExpired: Command '['gh', 'api']' timed out after 60 seconds", True),
        # An outage of anything else is what the check may be there to see.
        ("HTTP 502: Bad Gateway (http://localhost:8080/health)", False),
        ("the dashboard timed out", False),
        # A traceback quotes the script's source, and a script names its own timeouts.
        (
            "    fetch(\"https://api.github.com/zen\", timeout=30)\nKeyError: 'zen'",
            False,
        ),
        # Words from long before the end are not why the step failed.
        ("HTTP 502: Bad Gateway (https://api.github.com/graphql)\n" + "row\n" * 20, False),
    ],
)
def test_github_away_measures_nothing(tmp_path, said, unreached):
    """GitHub refusing, failing or out of reach says nothing about the check (263478b1)."""
    result = ac.measure(waits(), tmp_path, tmp_path / "work", Peer(said, 1), Clock())
    assert result.unreached is unreached and not result.passed


# What agent-terminal's and d2r-tools' hook-bump checks printed on 2026-12-24 (cd4d9140,
# 00da2bf9), in the minute host-scripts' printed the refusal itself (3e2c8078).
SWALLOWED = (
    "subprocess.CalledProcessError: Command '['gh', 'pr', 'list']' returned non-zero exit status 1."
)


class SwallowedGh:
    """A step that raises `said` for its first `fails` runs, and a GitHub whose quota and
    GraphQL questions get `quota` and `graphql`: `(exit code, stdout, stderr)`."""

    def __init__(self, said=SWALLOWED, quota=(0, "4999\n4100\n", ""), graphql=(0, "", ""), fails=9):
        self.said, self.quota, self.graphql, self.fails = said, quota, graphql, fails
        self.asked, self.steps = 0, 0

    def __call__(self, command, _timeout, **_kwargs):
        if isinstance(command, list):
            self.asked += 1
            answer = self.graphql if "graphql" in command else self.quota
            return subprocess.CompletedProcess(command, *answer)
        self.steps += 1
        if self.steps > self.fails:
            return subprocess.CompletedProcess(command, 0, HELD_ON, "")
        return subprocess.CompletedProcess(command, 1, "", f"{self.said}\n")


BAD_GATEWAY = (1, "", "gh: Bad Gateway (HTTP 502)\n")


@pytest.mark.parametrize(
    ("github", "unreached", "asked"),
    [
        (SwallowedGh(quota=(0, "4999\n0\n", "")), True, 1),
        (SwallowedGh(quota=BAD_GATEWAY), True, 1),
        # `gh pr list` asks GraphQL, which can be down while the quota's REST answers.
        (SwallowedGh(graphql=BAD_GATEWAY), True, 2),
        (SwallowedGh(), False, 2),
        (SwallowedGh(quota=(1, "", "HTTP 401: Bad credentials"), graphql=(1, "", "")), False, 2),
        (SwallowedGh(SWALLOWED.replace("'gh'", "'git'"), quota=(0, "0\n0\n", "")), False, 0),
    ],
)
def test_a_swallowed_gh_refusal_is_asked_of_github(tmp_path, github, unreached, asked):
    """A script that raised on `gh` without its stderr hid why, so a check whose PRs were
    never listed was failed as one whose numbers missed."""
    result = ac.measure(waits(), tmp_path, tmp_path / "work", github, Clock())
    assert result.unreached is unreached and not result.passed
    assert github.asked == asked


def test_a_swallowed_gh_failure_that_was_over_at_once_is_measured(tmp_path):
    """GitHub answers by the time it is asked, so nothing can say what failed the step."""
    github = SwallowedGh(fails=1)
    result = ac.measure(waits(), tmp_path, tmp_path / "work", github, Clock())
    assert result.passed and not result.error
    assert github.steps == 2


def test_only_a_swallowed_gh_failure_is_run_again_and_only_once(tmp_path):
    github = SwallowedGh()
    ac.measure(waits(), tmp_path, tmp_path / "work", github, Clock())
    assert github.steps == 2
    broken = SwallowedGh("KeyError: 'zen'")
    ac.measure(waits(), tmp_path, tmp_path / "work", broken, Clock())
    assert broken.steps == 1


def test_a_pc_that_cannot_run_gh_does_not_read_github_as_away(tmp_path):
    def runner(*_args, **_kwargs):
        raise OSError("no gh")

    assert not ac.github_away(SWALLOWED, tmp_path, runner)


def test_a_new_check_whose_peer_is_away_counts_no_fail(tmp_path):
    world = World(tmp_path, Peer())
    for _ in range(2):
        state, [line] = world.tend(_peer_check())
        assert (state.status, state.fails) == (ac.PENDING, 0)
        assert "not measured" in line and AWAY in line and not line.startswith("FAILED")
        world.clock.advance(minutes=30)
    world.runner.code = 0
    state, _ = world.tend(_peer_check())
    assert (state.status, state.unreached) == (ac.WAITING, "")


@pytest.mark.parametrize("status", [ac.PASSED, ac.WAITING])
def test_a_peer_away_reddens_neither_a_passed_check_nor_a_waiting_one(tmp_path, status):
    peer = Peer(code=0)
    world = World(tmp_path, peer)
    peer.out = HELD_ON if status == ac.PASSED else NOT_YET
    assert world.tend(_peer_check())[0].status == status
    peer.code = 255
    state, lines = world.tend(_peer_check())
    assert (state.status, state.fails) == (status, 0)
    assert not any(line.startswith("FAILED") for line in lines)
    peer.code, peer.out = 0, WENT_DARK
    state, lines = world.tend(_peer_check())
    assert state.unreached == "" and lines[0].startswith("FAILED"), "a real miss is still red"


@pytest.mark.parametrize("status", [ac.PENDING, ac.PASSED, ac.WAITING])
def test_a_peer_away_past_the_deadline_is_red(tmp_path, status):
    world = World(tmp_path, Peer())
    began = ac.now_stamp(world.clock())
    held = ac.State(status=status, digest=_peer_check().digest, unreached=began)
    ac.save_state("tvshell", "desk-media", held, world.root)
    world.clock.at += ac.UNREACHED_DEADLINE - _dt.timedelta(minutes=1)
    assert not world.tend(_peer_check())[1][0].startswith("FAILED")
    world.clock.advance(minutes=1)
    state, lines = world.tend(_peer_check())
    assert lines[0].startswith("FAILED health::check::tvshell::desk-media")
    assert any(AWAY in line for line in lines)
    assert state.unreached == began, "the outage is one outage until the peer answers"


NEEDY = 'needs = ["ibkr_trader-db-1"]\n' + SPEAKER


class Containers(Runner):
    """`Runner`, with a Docker engine whose inspect prints `up`, at exit `code`."""

    def __init__(self, out: str = LOUDMAX, up: str = "", code: int = 0):
        super().__init__(out)
        self.up, self.code, self.asked = up, code, 0

    def __call__(self, command, timeout, **kwargs):
        if command[0] != "docker":
            return super().__call__(command, timeout, **kwargs)
        self.asked += 1
        return subprocess.CompletedProcess(command, self.code, self.up, "No such object\n")


LONG_UP = "/ibkr_trader-db-1 true 2026-01-01T00:00:00.123456789Z\n"
STOPPED = "/ibkr_trader-db-1 false 2026-01-01T00:00:00Z\n"
JUST_BACK = "/ibkr_trader-db-1 true 2999-01-01T00:00:00Z\n"


def test_needs_is_read_as_container_names_and_a_bad_one_says_so():
    assert speaker(NEEDY).needs == ("ibkr_trader-db-1",)
    assert speaker().needs == ()
    assert ac.parse("x", "needs = 3\n" + SPEAKER).problems == ("needs is not a list of commands",)


@pytest.mark.parametrize(
    ("up", "code", "unreached"),
    [(LONG_UP, 0, False), (STOPPED, 0, True), (JUST_BACK, 0, True), ("", 1, True)],
)
def test_a_miss_while_a_needed_container_was_down_measured_nothing(tmp_path, up, code, unreached):
    """bbb44442: ibkr_trader's database was off for its move to PostgreSQL 18, and
    data-lake's checks of a page that reads it were red for data-lake's fixer."""
    runner = Containers(up=up, code=code)
    result = ac.measure(speaker(NEEDY), tmp_path, tmp_path / "w", runner, Clock())
    assert result.unreached is unreached and not result.passed
    assert ("ibkr_trader-db-1" in result.error) is unreached


def test_a_pass_never_asks_what_it_needed_and_no_needs_asks_nothing(tmp_path):
    runner = Containers(out=GOOD, up=STOPPED)
    assert ac.measure(speaker(NEEDY), tmp_path, tmp_path / "w", runner, Clock()).passed
    runner.out = LOUDMAX
    assert not ac.measure(speaker(), tmp_path, tmp_path / "w", runner, Clock()).unreached
    assert runner.asked == 0


def test_a_pc_with_no_docker_measured_nothing_that_needs_a_container(tmp_path):
    def runner(command, _timeout, **_kwargs):
        raise FileNotFoundError("docker")

    assert "docker" in ac.needs_down(speaker(NEEDY), tmp_path, runner, 0.0)


@pytest.mark.parametrize(("into_the_run", "noticed"), [(0.5, True), (-0.5, False)])
def test_a_container_back_within_the_runs_first_second_is_noticed(tmp_path, into_the_run, noticed):
    """Robo QA of #1355: started 0.54 s into a run, it was read as up all along."""
    started = _dt.datetime(2026, 12, 27, 14, 20, 17, 761299, tzinfo=_dt.UTC).timestamp()
    runner = Containers(up="/ibkr_trader-db-1 true 2026-12-27T14:20:17.761299348Z\n")
    down = ac.needs_down(speaker(NEEDY), tmp_path, runner, started - into_the_run)
    assert ("started only during the run" in down) is noticed


def test_a_passed_check_is_held_while_what_it_needs_is_off_and_red_after_a_day(tmp_path):
    runner = Containers(out=GOOD, up=LONG_UP)
    world, check = World(tmp_path, runner), speaker(NEEDY)
    assert world.tend(check)[0].status == ac.PASSED
    runner.out, runner.up = LOUDMAX, STOPPED
    state, [line] = world.tend(check)
    assert state.status == ac.PASSED and not line.startswith("FAILED")
    assert "not measured" in line and "ibkr_trader-db-1" in line
    world.clock.at += ac.UNREACHED_DEADLINE
    assert world.tend(check)[1][0].startswith("FAILED")


def test_every_check_devkit_commits_parses_clean():
    """A broken check file shows only at the next health run on its PC, as a red nobody
    asked for; parsing it here puts the mistake on the change that made it."""
    checks = sorted((Path(__file__).resolve().parents[1] / ac.CHECKS_DIR).glob("*.toml"))
    assert checks, "devkit commits at least one check"
    for path in checks:
        check = ac.parse(path.stem, path.read_text(encoding="utf-8"))
        assert not check.problems, (path.name, check.problems)
        assert check.run and check.bounds, path.name


def test_record_measured_writes_the_numbers_beside_the_checks_state(tmp_path):
    path = ac.record_measured("p", "c", ac.judge(speaker(), ac.readings(LOUDMAX)), tmp_path)
    assert path == ac.check_dir("p", "c", tmp_path) / ac.MEASURED_FILE
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["passed"] is False and written["values"]["step_gap_db"] == 28.5


def test_state_round_trips_and_an_unknown_status_reads_as_pending(tmp_path):
    state = ac.State(status=ac.PASSED, fails=1, measured={"passed": True, "lines": ["a=1"]})
    ac.save_state("p", "c", state, tmp_path)
    assert ac.load_state("p", "c", tmp_path) == state
    ac.save_state("p", "c", ac.State(status="lost"), tmp_path)
    assert ac.load_state("p", "c", tmp_path).status == ac.PENDING
