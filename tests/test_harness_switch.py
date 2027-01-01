"""Tests for the three-group harness switch.

The file-moving half lives in `harness_state.py` and is covered by
`test_harness_state.py`; what is asserted here is the *decisions* — which groups exist,
what each one writes, and what the CLI does when nobody names a verb.
"""

from __future__ import annotations

import json
import subprocess

import project_registry
import pytest
from support import harness_state, load_script

switch = load_script("scripts/harness-switch.py")


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """`apply` writes the ledger, so the state module's constants have to move even in a
    test that only cares about the hooks group."""
    monkeypatch.setattr(harness_state, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(harness_state, "LEDGER", tmp_path / "state" / "ledger.json")
    monkeypatch.setattr(harness_state, "STASH", tmp_path / "state" / "files")


def _never(*_args, **_kwargs):
    raise AssertionError("nothing should have run here")


# --- the hooks group -----------------------------------------------------------------


def test_setting_the_switch_leaves_every_other_env_key_alone():
    """This machine's user settings already carry five unrelated variables. A group that
    rewrote the block would take an operator's `MAX_THINKING_TOKENS` with it."""
    payload = {"theme": "dark", "env": {"MAX_THINKING_TOKENS": "63999"}}
    updated = switch.settings_with_env(payload, switch.HOOKS_OFF_ENV, "1")
    assert updated["env"] == {"MAX_THINKING_TOKENS": "63999", switch.HOOKS_OFF_ENV: "1"}
    assert updated["theme"] == "dark"


def test_clearing_the_switch_removes_only_that_key():
    payload = {"env": {"DEVKIT_HOOKS_OFF": "1", "OTHER": "x"}}
    assert switch.settings_with_env(payload, switch.HOOKS_OFF_ENV, None)["env"] == {"OTHER": "x"}


def test_clearing_the_last_key_removes_the_env_block_rather_than_leaving_it_empty():
    payload = {"env": {"DEVKIT_HOOKS_OFF": "1"}}
    assert "env" not in switch.settings_with_env(payload, switch.HOOKS_OFF_ENV, None)


def test_a_settings_file_with_no_env_block_gains_one():
    assert switch.settings_with_env({}, switch.HOOKS_OFF_ENV, "1") == {
        "env": {switch.HOOKS_OFF_ENV: "1"}
    }


def test_a_settings_file_that_is_not_an_object_is_replaced_rather_than_indexed():
    assert switch.settings_with_env(["nonsense"], switch.HOOKS_OFF_ENV, "1") == {
        "env": {switch.HOOKS_OFF_ENV: "1"}
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        ("all", True),
        ("stop,lint-fix", True),
        ("0", False),
        ("", False),
        ("off", False),
    ],
)
def test_hooks_are_off_reads_the_same_asymmetry_the_hooks_do(tmp_path, value, expected):
    """`agent-box.py` exports the variable into the terminal it opens on the strength of
    this, so it has to agree with `harness_config.hooks_off` about what "off" means --
    `DEVKIT_HOOKS_OFF=0` is somebody turning the harness back ON."""
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"env": {switch.HOOKS_OFF_ENV: value}}), encoding="utf-8")
    assert switch.hooks_are_off(path) is expected


def test_hooks_are_off_is_false_when_there_is_no_settings_file(tmp_path):
    assert switch.hooks_are_off(tmp_path / "absent.json") is False


@pytest.mark.parametrize("text", ["", "{", "not json at all"])
def test_a_settings_file_that_cannot_be_parsed_reads_as_empty(tmp_path, text):
    """A hand-edited settings file with a trailing comma must not stop the switch from
    writing the one key it owns -- the operator is mid-repair, and refusing here would
    make the repair need the switch it is trying to reach."""
    path = tmp_path / "settings.json"
    path.write_text(text, encoding="utf-8")
    assert switch.read_settings(path) == {}


# --- which roots the instruction group reaches ----------------------------------------


def test_the_roots_are_the_user_tier_the_projects_root_and_every_checkout(tmp_path, monkeypatch):
    """The first two come first because they are the ones that reach a session running in
    an ephemeral box, where the checkout tier is the box's own copy."""
    (tmp_path / "ws" / "proj").mkdir(parents=True)
    (tmp_path / "home" / ".claude").mkdir(parents=True)
    monkeypatch.setattr(switch.Path, "home", classmethod(lambda _cls: tmp_path / "home"))
    # Off the registry: only the projects root's own directory counts.
    monkeypatch.setattr(project_registry, "all_projects", lambda *_a, **_k: ["proj"])

    assert switch.default_roots(tmp_path / "ws") == [
        tmp_path / "home" / ".claude",
        tmp_path / "ws",
        tmp_path / "ws" / "proj",
    ]


def test_a_registered_checkout_that_is_not_on_disk_is_skipped(tmp_path, monkeypatch):
    """`projects.toml` outlives an unplugged clone, and a root that does not exist would
    make the whole group fail rather than switch the ones that do."""
    (tmp_path / "ws").mkdir(parents=True)
    monkeypatch.setattr(switch.Path, "home", classmethod(lambda _cls: tmp_path / "absent"))
    monkeypatch.setattr(switch.devkit_project, "known_projects", lambda: ["nope"])
    assert switch.default_roots(tmp_path / "ws") == [tmp_path / "ws"]


def test_switching_hooks_writes_the_file_and_the_user_environment(tmp_path, monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(switch, "WINDOWS", True)
    path = tmp_path / "settings.json"

    switch.switch_hooks(True, path, runner=lambda argv, **_: calls.append(argv))
    assert switch.hooks_are_off(path) is True
    assert calls == [["setx", switch.HOOKS_OFF_ENV, switch.HOOKS_OFF_VALUE]]

    calls.clear()
    switch.switch_hooks(False, path, runner=lambda argv, **_: calls.append(argv))
    assert switch.hooks_are_off(path) is False
    assert calls[0][:2] == ["reg", "delete"]


def test_off_windows_the_hooks_group_says_what_it_cannot_do(tmp_path, monkeypatch):
    monkeypatch.setattr(switch, "WINDOWS", False)
    lines = switch.switch_hooks(True, tmp_path / "s.json", runner=_never)
    assert any("shell profile" in line for line in lines)


# --- the jobs group ------------------------------------------------------------------


def test_jobs_are_disabled_not_deleted():
    """The registration carries the trigger, the windowless interpreter and the time limit
    its installer chose; re-creating one from memory is how those are lost."""
    assert switch.job_change_argv("devkit-release", False) == [
        "schtasks",
        "/Change",
        "/TN",
        "devkit-release",
        "/DISABLE",
    ]
    assert switch.job_change_argv("devkit-release", True)[-1] == "/ENABLE"


def test_the_jobs_group_names_only_the_branch_delivery_jobs():
    """Docker prune, the tray and the global-tools pass are machine maintenance that has
    nothing to do with whether an agent is running."""
    assert set(switch.BRANCH_DELIVERY_JOBS) == {
        "devkit-worktree-reconcile",
        "devkit-upgrade-projects",
        "devkit-release",
        "devkit-fix-pass",
        "devkit-fix-trigger",
        "devkit-ship",
        "devkit-after-merge",
    }


def test_a_job_that_is_not_registered_is_reported_as_such(monkeypatch):
    """`changed` is what `schtasks` actually did, and must not claim a task it could not
    find. What gets *recorded* is a separate question -- see the intent tests below."""
    monkeypatch.setattr(switch, "WINDOWS", True)

    def runner(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "ERROR: cannot find the file")

    lines, changed = switch.switch_jobs(True, ("devkit-release",), runner=runner)
    assert changed == []
    assert any("not registered" in line for line in lines)


def test_off_windows_the_jobs_group_changes_nothing(monkeypatch):
    monkeypatch.setattr(switch, "WINDOWS", False)
    lines, changed = switch.switch_jobs(True, runner=_never)
    assert changed == []
    assert lines


# --- the groups together ---------------------------------------------------------------


def test_the_group_list_is_the_order_off_applies_them():
    """Cheapest and most reversible first, so a run interrupted halfway has stood down a
    prefix of the list rather than an arbitrary subset."""
    assert switch.GROUPS == ("hooks", "instructions", "jobs")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("all", ["hooks", "instructions", "jobs"]),
        ("", ["hooks", "instructions", "jobs"]),
        ("hooks", ["hooks"]),
        (" jobs , hooks ", ["jobs", "hooks"]),
        ("hookz", None),
        ("hooks,nope", None),
    ],
)
def test_the_group_argument_is_parsed_or_refused(raw, expected):
    assert switch.selected_groups(raw) == expected


def test_a_group_nobody_selected_does_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(switch, "switch_hooks", _never)
    monkeypatch.setattr(switch, "switch_jobs", _never)
    monkeypatch.setattr(switch, "switch_instructions", _never)
    assert switch.apply([], True, tmp_path) == ["nothing selected"]


def test_switching_off_the_jobs_group_records_the_whole_group(tmp_path, monkeypatch):
    """It used to record only the tasks `schtasks` could reach, and that was the bug.

    A job missing at switch time is a job whose installer may run tomorrow, so the
    outcome is the wrong thing to persist -- intent is a property of the group and
    outlives which tasks happen to exist. Lived: this machine had one of the three
    registered, so `--off jobs` recorded one name and `--status` went on reporting the
    tier as off while `install-release-schedule.py` would have produced a task that
    cuts and pushes releases, enabled, authorised by nobody.
    """
    monkeypatch.setattr(switch, "WINDOWS", True)

    def runner(argv, **_kwargs):
        code = 0 if "devkit-release" in argv else 1
        return subprocess.CompletedProcess(argv, code, "", "")

    lines = switch.apply(["jobs"], True, tmp_path, runner=runner)
    assert set(harness_state.Ledger.load().jobs) == set(switch.BRANCH_DELIVERY_JOBS)
    # The record is the group; the report still says what actually happened to each.
    assert any("not registered here, skipped" in line for line in lines)


def test_a_job_absent_at_switch_time_is_still_stood_down_for_its_installer(tmp_path, monkeypatch):
    """The whole point of recording intent: `harness_state.stood_down` is what an
    installer consults, so a task that did not exist when the tier went down still
    lands disabled when someone installs it later."""
    monkeypatch.setattr(switch, "WINDOWS", True)

    def runner(argv, **_kwargs):
        code = 1 if "devkit-release" in argv else 0
        return subprocess.CompletedProcess(argv, code, "", "")

    switch.apply(["jobs"], True, tmp_path, runner=runner)
    assert "devkit-release" in harness_state.stood_down()


def test_switching_the_jobs_group_back_on_empties_the_record(tmp_path, monkeypatch):
    monkeypatch.setattr(switch, "WINDOWS", True)
    root = tmp_path
    switch.apply(["jobs"], True, root, runner=lambda argv, **_: _ok(argv))
    switch.apply(["jobs"], False, root, runner=lambda argv, **_: _ok(argv))
    assert harness_state.Ledger.load().jobs == ()


def _ok(argv):
    return subprocess.CompletedProcess(argv, 0, "", "")


# --- one job by name ------------------------------------------------------------------


def test_a_job_can_be_stood_down_by_name_from_any_group(tmp_path, monkeypatch):
    """The tray is maintenance, which no group stands down; `--job` is how one job is."""
    monkeypatch.setattr(switch, "WINDOWS", True)
    seen: list[list[str]] = []

    def runner(argv, **_kwargs):
        seen.append(list(argv))
        return _ok(argv)

    switch.apply([], True, tmp_path, runner=runner, jobs=("devkit-tray",))
    assert harness_state.Ledger.load().jobs == ("devkit-tray",)
    assert seen == [switch.job_change_argv("devkit-tray", False)]


def test_a_job_absent_at_switch_time_is_still_recorded_by_name(tmp_path, monkeypatch):
    """Same intent rule as the group: the record is what its installer reads tomorrow."""
    monkeypatch.setattr(switch, "WINDOWS", True)

    def runner(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "ERROR: cannot find the file")

    lines = switch.apply([], True, tmp_path, runner=runner, jobs=("devkit-tray",))
    assert "devkit-tray" in harness_state.stood_down()
    assert any("not registered here, skipped" in line for line in lines)


def test_standing_one_delivery_job_back_up_leaves_the_rest_of_the_group_down(tmp_path, monkeypatch):
    """The case this was built for: the branch tier off, and two of its jobs wanted back."""
    monkeypatch.setattr(switch, "WINDOWS", True)
    root = tmp_path
    switch.apply(["jobs"], True, root, runner=lambda argv, **_: _ok(argv))
    switch.apply(
        [],
        False,
        root,
        runner=lambda argv, **_: _ok(argv),
        jobs=("devkit-upgrade-projects", "devkit-release"),
    )
    assert harness_state.Ledger.load().jobs == (
        "devkit-after-merge",
        "devkit-fix-pass",
        "devkit-fix-trigger",
        "devkit-ship",
        "devkit-worktree-reconcile",
    )


def _run_ok(argv, **_kwargs):
    return _ok(argv)


def test_switch_named_jobs_records_every_name_and_reports_what_schtasks_did(monkeypatch):
    """The two halves the function keeps apart: the ledger gets every name asked for,
    the report gets what actually happened to each."""
    monkeypatch.setattr(switch, "WINDOWS", True)
    ledger = harness_state.Ledger(jobs=("devkit-tray",))

    def runner(argv, **_kwargs):
        code = 1 if "devkit-release" in argv else 0
        return subprocess.CompletedProcess(argv, code, "", "")

    lines = switch.switch_named_jobs(True, ("devkit-release", "devkit-rc-servers"), ledger, runner)
    assert ledger.jobs == ("devkit-rc-servers", "devkit-release", "devkit-tray")
    assert any("not registered here, skipped: devkit-release" in line for line in lines)
    assert any("disabled: devkit-rc-servers" in line for line in lines)

    switch.switch_named_jobs(False, ("devkit-tray",), ledger, runner)
    assert ledger.jobs == ("devkit-rc-servers", "devkit-release")


def test_a_stand_down_records_when_and_a_second_off_keeps_the_first_date(monkeypatch):
    """desktop-900mt6f stood four jobs down on 2026-11-30 and nothing said so for three
    weeks: the ledger had no date for `harness_state.overdue` to read."""
    import datetime as dt

    monkeypatch.setattr(switch, "WINDOWS", True)

    def ok(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, "", "")

    ledger = harness_state.Ledger()
    first = dt.datetime(2026, 11, 30, 22, 32, tzinfo=dt.UTC)
    reconcile = "devkit-worktree-reconcile"
    switch.switch_named_jobs(True, (reconcile,), ledger, ok, now=first)
    later = first + dt.timedelta(days=3)
    switch.switch_named_jobs(True, (reconcile, "devkit-release"), ledger, ok, now=later)
    assert ledger.since == {
        reconcile: first.isoformat(timespec="seconds"),
        "devkit-release": later.isoformat(timespec="seconds"),
    }
    switch.switch_named_jobs(False, (reconcile,), ledger, ok, now=later)
    assert ledger.since == {"devkit-release": later.isoformat(timespec="seconds")}


def test_the_group_going_back_on_forgets_only_its_own_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(switch, "WINDOWS", True)
    root = tmp_path
    switch.apply([], True, root, runner=_run_ok, jobs=("devkit-tray",))
    switch.apply(["jobs"], True, root, runner=_run_ok)
    switch.apply(["jobs"], False, root, runner=_run_ok)
    assert harness_state.Ledger.load().jobs == ("devkit-tray",)


def test_switching_a_job_by_name_does_not_touch_the_other_groups(tmp_path, monkeypatch):
    monkeypatch.setattr(switch, "WINDOWS", True)
    monkeypatch.setattr(switch, "switch_hooks", _never)
    monkeypatch.setattr(switch, "switch_instructions", _never)
    lines = switch.apply(
        [],
        True,
        tmp_path,
        runner=lambda argv, **_: _ok(argv),
        jobs=("devkit-tray",),
    )
    assert lines[0] == "jobs, by name:"


def test_standing_the_instructions_group_down_warns_about_the_drift_check(tmp_path, monkeypatch):
    """`sync-devkit.py --check` is vendored and cannot import this tier, so it reports the
    held rules as drift. Said at the time rather than discovered later."""
    monkeypatch.setattr(switch, "default_roots", lambda _w: [])
    lines = switch.switch_instructions(True, harness_state.Ledger(), tmp_path)
    assert any("sync-devkit.py --check" in line for line in lines)


# --- the CLI -------------------------------------------------------------------------


@pytest.fixture
def root(tmp_path):
    return tmp_path


def test_workspace_is_no_longer_a_flag(root):
    """The retired workspace file's `--workspace` is a usage error, not a silent alias."""
    with pytest.raises(SystemExit) as exc:
        switch.main(["--status", "--workspace", str(root / "w.code-workspace")])
    assert exc.value.code == 2


def test_an_unknown_group_is_a_usage_error(root, capsys):
    assert switch.main(["--off", "--group", "hookz", "--root", str(root)]) == (switch.EXIT_USAGE)
    assert "unknown group" in capsys.readouterr().err


def test_an_unsubstituted_picker_literal_is_no_longer_a_cancel(root, monkeypatch, capsys):
    """The VS Code task that could pass `${input:harnessGroups}` is gone, so the literal
    is an unknown group like any other -- refused, and nothing applied."""
    monkeypatch.setattr(switch, "apply", _never)
    argv = ["--off", "--group", "${input:harnessGroups}", "--root", str(root)]
    assert switch.main(argv) == switch.EXIT_USAGE
    assert "unknown group" in capsys.readouterr().err


def test_no_verb_reports_rather_than_acts(root, monkeypatch, capsys):
    """Read-only by default, the same shape as `global-tools.py` and `upgrade-project.py`:
    the destructive spelling is the one you have to type."""
    monkeypatch.setattr(switch, "apply", _never)
    assert switch.main(["--root", str(root)]) == switch.EXIT_OK
    assert "instructions:" in capsys.readouterr().out


def test_an_explicit_status_reports_and_acts_on_nothing(root, monkeypatch, capsys):
    """The picker offers three literal flags, so `--status` has to mean what no verb does
    rather than being rejected as an unknown argument."""
    monkeypatch.setattr(switch, "apply", _never)
    assert switch.main(["--status", "--root", str(root)]) == switch.EXIT_OK
    assert "hooks:" in capsys.readouterr().out


def test_the_report_names_every_group_whether_or_not_it_is_off(root):
    lines = switch.status_lines(harness_state.Ledger(), root)
    assert [line.split(":")[0] for line in lines[:3]] == ["hooks", "instructions", "jobs"]


def test_the_report_names_the_jobs_this_pc_never_runs(root, monkeypatch):
    """Off by choice is not the kill switch, so the group still reads on."""
    monkeypatch.setattr(switch.machine_jobs, "off_here", lambda: frozenset({"devkit-collectors"}))
    line = switch.status_lines(harness_state.Ledger(), root)[2]
    assert line.split()[1] == "on" and "devkit-collectors" in line


def test_a_job_named_on_the_command_line_switches_that_job_alone(root, monkeypatch):
    """`--job` with no `--group` must not mean `--group all` as well, or standing one job
    down would take the hooks and every instruction file with it."""
    seen = {}

    def apply(groups, off, ws, jobs=()):
        seen.update(groups=list(groups), off=off, jobs=tuple(jobs))
        return ["ok"]

    monkeypatch.setattr(switch, "apply", apply)
    argv = [
        "--off",
        "--job",
        "devkit-tray",
        "--job",
        "devkit-release",
        "--root",
        str(root),
    ]
    assert switch.main(argv) == switch.EXIT_OK
    assert seen == {"groups": [], "off": True, "jobs": ("devkit-tray", "devkit-release")}


def test_a_group_and_a_job_together_switch_both(root, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        switch, "apply", lambda groups, off, ws, jobs=(): seen.update(g=list(groups), j=jobs) or []
    )
    switch.main(["--on", "--group", "hooks", "--job", "devkit-tray", "--root", str(root)])
    assert seen == {"g": ["hooks"], "j": ("devkit-tray",)}


def test_a_job_that_is_not_a_devkit_job_is_a_usage_error(root, monkeypatch, capsys):
    monkeypatch.setattr(switch, "apply", _never)
    assert switch.main(["--off", "--job", "tray", "--root", str(root)]) == switch.EXIT_USAGE
    assert "devkit-" in capsys.readouterr().err
