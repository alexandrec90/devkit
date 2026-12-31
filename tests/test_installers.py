"""`installers.py`: the pass that keeps every installer's work current on a machine.

What is asserted here is the *decisions*: which files count as installers, how an
installer's exit code is read, when `--yes` runs and with what, and what the artifact
and exit code say afterwards. Nothing here calls a real installer or `schtasks`; the
installers' own suites cover what each one registers.
"""

from __future__ import annotations

import datetime as _dt
import subprocess
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script, refuses_retired_flag

installers = load_script("scripts/installers.py")

WHEN = _dt.datetime(2026, 9, 8, 8, 45)
# What ships, read before `nothing_retired` empties it for every test.
SHIPPED_RETIRED = dict(installers.RETIRED)
# Read before `nothing_retired` stubs it out for every test.
ABANDONED = installers.abandoned


@pytest.fixture(autouse=True)
def nothing_retired(monkeypatch):
    """`main` also deletes every `RETIRED` and every abandoned job still registered,
    through the real `schtasks`: off here, so no test deletes a task on the PC it runs
    on. The tests of `retire` and `abandoned` name their own."""
    monkeypatch.setattr(installers, "RETIRED", {})
    monkeypatch.setattr(installers, "abandoned", lambda *_a, **_k: [])


def a_checkout(root: Path, *names: str) -> Path:
    """A directory shaped like a devkit checkout holding installers called `names`."""
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    for name in names:
        stem = name.removeprefix("install-").removesuffix(".py")
        (root / "scripts" / name).write_text(f'TASK_NAME = "devkit-{stem}"\n', encoding="utf-8")
    return root


class Answers:
    """A runner that answers each installer's `--check` and `--yes` from a table and
    records every argv it was handed."""

    def __init__(self, checks: dict[str, int], yeses: dict[str, int] | None = None):
        self.checks = checks
        self.yeses = yeses or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        script = Path(argv[1]).name
        mode = argv[2]
        code = self.checks[script] if mode == "--check" else self.yeses.get(script, 0)
        return subprocess.CompletedProcess(list(argv), code, f"{script} said {mode}\n", "")

    def modes_for(self, script: str) -> list[str]:
        return [argv[2] for argv in self.calls if Path(argv[1]).name == script]


# --- discovery -------------------------------------------------------------------


def test_installers_are_found_by_name_and_reported_in_order(tmp_path):
    root = a_checkout(tmp_path, "install-zed.py", "install-alpha.py")
    (root / "scripts" / "installed.py").write_text("", encoding="utf-8")
    (root / "scripts" / "install-notes.md").write_text("", encoding="utf-8")
    assert [p.name for p in installers.discover(root)] == ["install-alpha.py", "install-zed.py"]


def test_every_real_installer_is_discovered():
    """The property `tests/test_installer_contract.py` builds on: a new `install-*.py`
    is in scope the moment it exists, with no list to forget it in, bar `HELD_OUT`."""
    found = {p.name for p in installers.discover(REPO_ROOT)}
    every = {p.name for p in (REPO_ROOT / "scripts").glob("install-*.py")}
    assert found == every - installers.HELD_OUT
    assert "install-installers-schedule.py" in found


def test_the_elevated_installer_is_never_driven_by_the_pass(tmp_path):
    """It stays out of `maintain`, `status` and `uninstall` alike: all three start at
    `discover`, and each `--yes` would be an unelevated run that can only refuse."""
    root = a_checkout(tmp_path, "install-tray.py", "install-elevated-worker.py")
    runner = Answers({"install-tray.py": 1}, {"install-tray.py": 0})
    outcomes = installers.reconcile(root, True, {}, runner)
    assert [outcome.installer for outcome in outcomes] == ["install-tray.py"]
    assert not any("install-elevated-worker.py" in " ".join(argv) for argv in runner.calls)


def test_a_stood_down_elevated_job_is_not_an_orphan(tmp_path):
    """`HELD_OUT` is about driving it. It still has an installer here."""
    root = a_checkout(tmp_path, "install-elevated-worker.py")
    script = root / "scripts" / "install-elevated-worker.py"
    script.write_text('TASK_NAME = "devkit-elevated"\n', encoding="utf-8")
    assert installers.stood_down_without_installer(frozenset({"devkit-elevated"}), root) == []


def test_the_task_name_is_read_off_the_source_without_importing_it(tmp_path):
    root = a_checkout(tmp_path, "install-tray.py")
    assert installers.task_name(root / "scripts" / "install-tray.py") == "devkit-tray"


@pytest.mark.parametrize("text", ["", "TASK_NAME = other\n", "def f(:\n"])
def test_an_installer_with_no_task_name_reports_none(tmp_path, text):
    """`install-git-policy.py` registers no job; an unparsable file is not a reason for
    the pass to stop, since this only feeds a report line about the ledger."""
    script = tmp_path / "install-x.py"
    script.write_text(text, encoding="utf-8")
    assert installers.task_name(script) == ""
    assert installers.task_name(tmp_path / "absent.py") == ""


# --- the options an installer should keep ----------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        None,
        ["--merge"],
        {"install-x.py": "--merge"},
        {"install-x.py": ["--merge", 3]},
    ],
    ids=["unset", "not-a-map", "not-a-list", "not-strings"],
)
def test_anything_but_a_map_of_string_lists_yields_no_options(value):
    """A scheduled task whose stdout goes nowhere must not crash on a hand-edited file,
    and must not hand an installer an argument that is not a string either."""
    assert installers.options_of(value) == {}


def test_options_of_keeps_only_the_entries_that_are_string_lists():
    value = {"install-x.py": ["--a"], "install-y.py": "--b", "install-z.py": []}
    assert installers.options_of(value) == {"install-x.py": ["--a"], "install-z.py": []}


def test_a_checkout_without_projects_toml_has_no_options(tmp_path):
    root = tmp_path / "devkit"
    root.mkdir()
    assert installers.read_options(root) == {}


def test_options_are_read_from_projects_toml(tmp_path):
    root = tmp_path / "devkit"
    root.mkdir()
    (root / "projects.toml").write_text(
        '[settings."devkit.installers"]\n"a.py" = ["--merge"]\n', encoding="utf-8"
    )
    assert installers.read_options(root) == {"a.py": ["--merge"]}


def test_a_malformed_projects_toml_yields_no_options(tmp_path):
    root = tmp_path / "devkit"
    root.mkdir()
    (root / "projects.toml").write_text("[settings\n", encoding="utf-8")
    assert installers.read_options(root) == {}


def test_the_committed_registry_keeps_reconcile_off_merge():
    assert installers.read_options(REPO_ROOT)["install-reconcile-task.py"] == []


def test_the_options_follow_the_mode_on_both_spellings():
    """On `--check` as well as `--yes`: an option passed to the repair alone would be
    re-applied every pass by a check that never expected it."""
    script = Path("x/install-reconcile-task.py")
    assert installers.installer_argv("py", script, "--check", ["--merge"]) == [
        "py",
        str(script),
        "--check",
        "--merge",
    ]
    assert installers.installer_argv("py", script, "--yes", []) == ["py", str(script), "--yes"]


# --- reading one installer -------------------------------------------------------


def test_the_installer_s_last_word_is_what_the_report_carries():
    done = subprocess.CompletedProcess([], 1, "plan\nmore plan\n", "first\nthe cause\n")
    assert installers.last_line(done) == "the cause"
    assert installers.last_line(subprocess.CompletedProcess([], 1, "only out\n", "")) == "only out"
    assert installers.last_line(subprocess.CompletedProcess([], 7, "", "")) == "exit 7"


@pytest.mark.parametrize(
    ("code", "verdict"),
    [(0, installers.CURRENT), (1, installers.STALE), (2, installers.LEFT_ALONE)],
)
def test_the_three_contract_codes_are_read_as_verdicts(code, verdict):
    runner = Answers({"install-x.py": code})
    outcome = installers.check(Path("s/install-x.py"), "py", [], runner)
    assert outcome.verdict == verdict
    assert outcome.installer == "install-x.py"


def test_any_other_code_is_the_installer_failing_not_a_verdict():
    """A traceback exits neither 0, 1 nor 2. Reading it as "stale" would have `maintain`
    run `--yes` on a broken installer."""
    runner = Answers({"install-x.py": 3})
    outcome = installers.check(Path("s/install-x.py"), "py", [], runner)
    assert outcome.verdict == installers.FAILED
    assert "exited 3" in outcome.detail


def test_a_rejected_command_line_is_a_failure_not_a_job_left_alone():
    """`argparse` exits 2, which is the contract's "left alone". Seen live: the pass ran
    against installers that did not know `--check` yet and reported each as a verdict.
    An option in `devkit.installers` the installer does not take must not hide there."""
    usage = (
        "usage: install-x.py [-h] [--yes]\ninstall-x.py: error: unrecognized arguments: --merge\n"
    )

    def runner(argv):
        return subprocess.CompletedProcess(list(argv), 2, "", usage)

    outcome = installers.check(Path("s/install-x.py"), "py", ["--merge"], runner)
    assert outcome.verdict == installers.FAILED
    assert "unrecognized arguments: --merge" in outcome.detail
    assert installers.usage_error(subprocess.CompletedProcess([], 2, "", usage))
    assert not installers.usage_error(subprocess.CompletedProcess([], 2, "", "not installed here"))
    assert not installers.usage_error(subprocess.CompletedProcess([], 1, "", usage))


def test_a_repair_reports_what_the_installer_said_or_that_it_refused():
    ok = installers.repair(Path("s/install-x.py"), "py", [], Answers({}, {"install-x.py": 0}))
    assert ok.verdict == installers.REINSTALLED
    refused = installers.repair(Path("s/install-x.py"), "py", [], Answers({}, {"install-x.py": 2}))
    assert refused.verdict == installers.FAILED and "exited 2" in refused.detail


# --- the pass --------------------------------------------------------------------


def test_status_asks_every_installer_and_repairs_none(tmp_path):
    root = a_checkout(tmp_path, "install-a.py", "install-b.py")
    runner = Answers({"install-a.py": 0, "install-b.py": 1})
    outcomes = installers.reconcile(root, False, {}, runner)
    assert [o.verdict for o in outcomes] == [installers.CURRENT, installers.STALE]
    assert all(argv[2] == "--check" for argv in runner.calls)


def test_maintain_repairs_exactly_the_stale_ones(tmp_path):
    root = a_checkout(tmp_path, "install-a.py", "install-b.py", "install-c.py")
    runner = Answers({"install-a.py": 0, "install-b.py": 1, "install-c.py": 2})
    outcomes = installers.reconcile(root, True, {}, runner)
    assert [o.verdict for o in outcomes] == [
        installers.CURRENT,
        installers.REINSTALLED,
        installers.LEFT_ALONE,
    ]
    assert runner.modes_for("install-b.py") == ["--check", "--yes"]
    assert runner.modes_for("install-a.py") == ["--check"]
    assert runner.modes_for("install-c.py") == ["--check"]


def test_an_installer_s_options_reach_both_its_check_and_its_repair(tmp_path):
    root = a_checkout(tmp_path, "install-a.py", "install-b.py")
    runner = Answers({"install-a.py": 1, "install-b.py": 1})
    installers.reconcile(root, True, {"install-a.py": ["--merge"]}, runner)
    a_calls = [argv for argv in runner.calls if argv[1].endswith("install-a.py")]
    assert all(argv[3:] == ["--merge"] for argv in a_calls) and len(a_calls) == 2
    assert all(argv[3:] == [] for argv in runner.calls if argv[1].endswith("install-b.py"))


def test_the_task_running_the_pass_is_repaired_like_any_other(tmp_path):
    """5282d37c: 086329c7 read `Access is denied` as a task refusing to replace itself and
    handed the fix pass's own installer to the installers job. The refusal was the
    task's owner -- an elevated shell had registered it -- and the installers job was
    refused the same way. A running task the user may write re-registers itself, so the
    pass repairs its own task in place and schedules nothing else to do it."""
    root = a_checkout(tmp_path, "install-fix-pass.py", installers.MAINTAINER, "install-z.py")
    runner = Answers({"install-fix-pass.py": 1, installers.MAINTAINER: 1, "install-z.py": 0})
    outcomes = installers.reconcile(root, True, {}, runner)
    assert runner.modes_for("install-fix-pass.py") == ["--check", "--yes"]
    assert runner.modes_for(installers.MAINTAINER) == ["--check", "--yes"]
    assert all(argv[0] != "schtasks" for argv in runner.calls)
    assert installers.exit_code(outcomes) == 0


def test_a_task_registered_by_the_retired_hand_off_still_starts(tmp_path, monkeypatch):
    """`devkit-installers` was registered passing `--running-under` (#427). Refusing the
    flag would stop that job at argparse, before its artifact, until a `maintain`
    re-registered it; accepted and ignored, the job runs and repairs itself."""
    seen = {}

    def reconcile(root, apply, options, runner=None, only=()):
        seen["apply"] = apply
        return []

    monkeypatch.setattr(installers, "reconcile", reconcile)
    monkeypatch.setattr(installers, "write_artifact", lambda text, root: None)
    code = installers.main(["maintain", "--devkit", str(tmp_path), "--running-under", "x"])
    assert code == 0 and seen["apply"] is True


def test_a_failed_repair_keeps_the_reason_the_check_gave():
    """The 086329c7 artifact said only `Access is denied`; why the task was stale at all
    had to be reconstructed from the ledger."""
    stale = installers.Outcome("install-x.py", installers.STALE, "runs `a`, not `b`")
    runner = Answers({}, {"install-x.py": 1})
    failed = installers.repair(Path("s/install-x.py"), "py", [], runner, stale)
    assert failed.verdict == installers.FAILED
    assert "exited 1" in failed.detail and "runs `a`, not `b`" in failed.detail


def test_the_interpreter_is_the_console_one_beside_this_process(tmp_path, monkeypatch):
    """Under the scheduled `pythonw.exe` a console-less child gets a visible console for
    every `schtasks` it runs; `sweep.console_python` is the spelling that does not."""
    root = a_checkout(tmp_path, "install-a.py")
    monkeypatch.setattr(installers.sweep, "console_python", lambda: r"C:\py\python.exe")
    runner = Answers({"install-a.py": 0})
    installers.reconcile(root, False, {}, runner)
    assert runner.calls[0][0] == r"C:\py\python.exe"


class Scheduler:
    """A `schtasks` that has the tasks `registered`, and deletes them unless `refuses`."""

    def __init__(self, registered: set[str], refuses: bool = False):
        self.registered, self.refuses = set(registered), refuses
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        verb, name = argv[1], argv[3]
        if verb == "/Query":
            code = 0 if name in self.registered else 1
        elif verb == "/Delete":
            code = 1 if self.refuses else 0
            if not self.refuses:
                self.registered.discard(name)
        else:
            code = 0
        return subprocess.CompletedProcess(list(argv), code, "", "Access is denied." * code)


def test_a_retired_job_still_registered_is_ended_and_deleted_by_maintain(monkeypatch):
    """Deleting `install-tray.py` left `devkit-tray` registered on every PC, firing at a
    `tray.py` that is gone at every logon."""
    monkeypatch.setattr(installers, "RETIRED", {"devkit-tray": "replaced", "devkit-gone": "x"})
    scheduler = Scheduler({"devkit-tray"})
    [outcome] = installers.retire(True, scheduler)
    assert (outcome.installer, outcome.verdict) == ("devkit-tray", installers.REMOVED)
    assert ["schtasks", "/End", "/TN", "devkit-tray"] in scheduler.calls
    assert scheduler.registered == set()
    assert installers.retire(True, scheduler) == [], "safe to run again"


def test_status_names_a_retired_job_and_deletes_nothing(monkeypatch):
    monkeypatch.setattr(installers, "RETIRED", {"devkit-tray": "replaced"})
    scheduler = Scheduler({"devkit-tray"})
    [outcome] = installers.retire(False, scheduler)
    assert outcome.verdict == installers.STALE and "replaced" in outcome.detail
    assert [argv[1] for argv in scheduler.calls] == ["/Query"]


def test_a_refused_delete_is_a_failure_naming_why(monkeypatch):
    monkeypatch.setattr(installers, "RETIRED", {"devkit-tray": "replaced"})
    [outcome] = installers.retire(True, Scheduler({"devkit-tray"}, refuses=True))
    assert outcome.verdict == installers.FAILED and "Access is denied." in outcome.detail
    assert installers.exit_code([outcome]) == 2


@pytest.mark.parametrize("job", ["tray", "fleet-audit"])
def test_a_job_devkit_stopped_shipping_is_retired(job):
    """Its installer and scripts are gone; the task they registered is this list's."""
    assert f"devkit-{job}" in SHIPPED_RETIRED
    assert not (REPO_ROOT / "scripts" / f"install-{job}.py").exists()


def task_document(arguments: str) -> str:
    """A task document as `schtasks /Query /XML` hands one back."""
    return (
        "<Task><Settings><Enabled>true</Enabled></Settings><Actions><Exec>"
        r"<Command>C:\py\pythonw.exe</Command>"
        f"<Arguments>{arguments}</Arguments></Exec></Actions></Task>"
    )


class Registered(Scheduler):
    """A `schtasks` that also lists its tasks and hands back each one's document."""

    def __init__(self, documents: dict[str, str], refuses: bool = False):
        super().__init__(set(documents), refuses)
        self.documents = documents

    def __call__(self, argv):
        if argv[1:] == ["/Query", "/FO", "CSV", "/NH"]:
            self.calls.append(list(argv))
            rows = [f'"\\{name}","N/A","Ready"' for name in sorted(self.registered)]
            rows.append('"\\Microsoft\\devkit-nested","N/A","Ready"')
            return subprocess.CompletedProcess(list(argv), 0, "\n".join(rows) + "\n", "")
        if argv[-1] == "/XML":
            self.calls.append(list(argv))
            return subprocess.CompletedProcess(list(argv), 0, self.documents[argv[3]], "")
        return super().__call__(argv)


def test_a_job_a_reverted_installer_left_firing_at_a_missing_script_is_deleted(tmp_path):
    """770a2524: #957 reverted `install-fleet-audit.py` and `fleet-audit.py`, and
    `devkit-fleet-audit` stayed registered, failing every morning at a script that was
    gone. Nothing listed it in `RETIRED`, so nothing ever deleted it."""
    root = a_checkout(tmp_path, "install-kept.py")
    (root / "scripts" / "log-wrap.py").write_text("", encoding="utf-8")
    wrap = root / "scripts" / "log-wrap.py"
    gone = root / "scripts" / "fleet-audit.py"
    scheduler = Registered(
        {
            "devkit-fleet-audit": task_document(f'"{wrap}" --always -- python "{gone}" run'),
            "devkit-kept": task_document(f'"{root / "scripts" / "missing-too.py"}"'),
            "devkit-alive": task_document(f'"{wrap}" --always -- python {wrap}'),
        }
    )
    [outcome] = ABANDONED(root, True, scheduler)
    assert (outcome.installer, outcome.verdict) == ("devkit-fleet-audit", installers.REMOVED)
    assert str(gone) in outcome.detail
    assert scheduler.registered == {"devkit-kept", "devkit-alive"}, (
        "a job an installer still names is that installer's to repair; one whose scripts "
        "all exist may be anybody's"
    )
    assert ABANDONED(root, True, scheduler) == [], "safe to run again"


def test_status_names_an_abandoned_job_and_deletes_nothing(tmp_path):
    root = a_checkout(tmp_path)
    scheduler = Registered({"devkit-gone": task_document(f'"{root / "scripts" / "gone.py"}"')})
    [outcome] = ABANDONED(root, False, scheduler)
    assert outcome.verdict == installers.STALE and "gone.py" in outcome.detail
    assert scheduler.registered == {"devkit-gone"}


def test_a_scheduler_that_cannot_list_abandons_nothing(tmp_path):
    def refuses(argv):
        return subprocess.CompletedProcess(list(argv), 1, "", "ERROR: Access is denied.")

    assert ABANDONED(a_checkout(tmp_path), True, refuses) == []


def test_registered_jobs_are_the_root_folder_devkit_ones():
    scheduler = Registered({"devkit-b": "", "devkit-a": "", "OneDrive Update": ""})
    assert installers.registered_jobs(scheduler) == ["devkit-a", "devkit-b"]


def test_only_absolute_missing_scripts_count(tmp_path):
    here = tmp_path / "here.py"
    here.write_text("", encoding="utf-8")
    spaced, bare = tmp_path / "such dir" / "x.py", tmp_path / "y.pyw"
    registration = installers.devkit_schtasks.Registration(
        "python", f'relative.py "{spaced}" {bare} "{here}" {here}c --flag', True
    )
    assert installers.missing_scripts(registration) == [str(spaced), str(bare)]


def test_a_ledger_name_no_installer_registers_is_reported(tmp_path):
    root = a_checkout(tmp_path, "install-tray.py")
    names = frozenset({"devkit-tray", "devkit-retired-job"})
    assert installers.stood_down_without_installer(names, root) == ["devkit-retired-job"]


# --- the artifact and the exit code ----------------------------------------------


def outcomes(*verdicts: str) -> list:
    return [installers.Outcome(f"install-{i}.py", v, f"detail {i}") for i, v in enumerate(verdicts)]


def test_the_report_counts_what_needs_attention_and_names_each_installer():
    text = installers.render(
        outcomes(installers.CURRENT, installers.STALE, installers.FAILED, installers.REINSTALLED),
        ["devkit-gone"],
        WHEN,
        "maintain",
    )
    head, *lines = text.splitlines()
    assert head.startswith("# installers 2026-09-08T08:45:00 [maintain] -- 2 need attention")
    assert lines[1] == "install-1.py: stale -- detail 1"
    assert any("devkit-gone" in line and "--on --job devkit-gone" in line for line in lines)
    assert text.endswith("\n")


@pytest.mark.parametrize(
    ("verdicts", "code"),
    [
        ((installers.CURRENT, installers.LEFT_ALONE, installers.REINSTALLED), 0),
        ((installers.CURRENT, installers.STALE), 1),
        ((installers.STALE, installers.FAILED), 2),
    ],
)
def test_the_exit_code_ranks_failure_over_pending_over_clean(verdicts, code):
    assert installers.exit_code(outcomes(*verdicts)) == code


def test_the_artifact_lands_under_the_checkout(tmp_path):
    installers.write_artifact("# x\n", tmp_path)
    assert (tmp_path / installers.ARTIFACT).read_text(encoding="utf-8") == "# x\n"


def test_only_maintain_writes_the_static_checkout_s_artifact(tmp_path, monkeypatch):
    """1ef5ea5f: a fixer's `status` from its worktree wrote over the static checkout's
    `installers.log` -- the file a finding cited, and the mtime `schedule_health` reads as
    the job being alive. Only the job's own mode writes there now."""
    static, box = tmp_path / "devkit", tmp_path / "box"
    for mode, expected in (("maintain", static), ("status", box), ("uninstall", box)):
        assert installers.artifact_root(mode, box, static) == expected
    written = []
    monkeypatch.setattr(installers.sweep, "source_checkout", lambda _root: static)
    monkeypatch.setattr(installers, "reconcile", lambda *a, **k: [])
    monkeypatch.setattr(installers, "write_artifact", lambda text, root: written.append(root))
    installers.main(["status", "--devkit", str(box)])
    installers.main(["maintain", "--devkit", str(box)])
    assert written == [box.resolve(), static]


# --- the CLI ---------------------------------------------------------------------


def test_the_default_mode_is_read_only(monkeypatch):
    args = installers.parse_args([])
    assert args.mode == "status"


def test_main_reconciles_the_static_checkout_and_writes_its_artifact(tmp_path, monkeypatch, capsys):
    """Run from a `claude --worktree` checkout, the pass works on the static checkout it
    belongs to: that is the checkout the registered command lines name."""
    static = a_checkout(tmp_path / "devkit", "install-a.py", "install-b.py")
    worktree = static / ".claude" / "worktrees" / "lovely-lake"
    a_checkout(worktree, "install-only-here.py")
    runner = Answers({"install-a.py": 0, "install-b.py": 1})
    monkeypatch.setattr(installers, "run_command", runner)
    monkeypatch.setattr(installers.harness_state, "stood_down", lambda: frozenset())

    assert installers.main(["maintain", "--devkit", str(worktree)]) == 0
    assert runner.modes_for("install-b.py") == ["--check", "--yes"]
    assert runner.modes_for("install-only-here.py") == []
    assert (static / installers.ARTIFACT).is_file()
    assert "install-b.py: reinstalled" in capsys.readouterr().out


def test_main_in_status_mode_exits_one_on_a_pending_install(tmp_path, monkeypatch):
    root = a_checkout(tmp_path, "install-a.py")
    monkeypatch.setattr(installers, "run_command", Answers({"install-a.py": 1}))
    monkeypatch.setattr(installers.harness_state, "stood_down", lambda: frozenset())
    assert installers.main(["--devkit", str(root)]) == 1
    assert "install-a.py: stale" in (root / installers.ARTIFACT).read_text(encoding="utf-8")


def test_main_passes_the_registry_s_options_through(tmp_path, monkeypatch):
    root = a_checkout(tmp_path, "install-a.py")
    (root / "projects.toml").write_text(
        '[settings."devkit.installers"]\n"install-a.py" = ["--merge"]\n', encoding="utf-8"
    )
    runner = Answers({"install-a.py": 0})
    monkeypatch.setattr(installers, "run_command", runner)
    monkeypatch.setattr(installers.harness_state, "stood_down", lambda: frozenset())
    assert installers.main(["--devkit", str(root)]) == 0
    assert runner.calls[0][2:] == ["--check", "--merge"]


def test_main_refuses_the_retired_workspace_flag(tmp_path, monkeypatch):
    """No caller or registration passes `--workspace` since the VS Code workspace file
    was retired, so naming it is a usage error, not an argument quietly dropped."""
    root = a_checkout(tmp_path, "install-a.py")
    runner = Answers({"install-a.py": 0})
    monkeypatch.setattr(installers, "run_command", runner)
    refuses_retired_flag(
        monkeypatch,
        installers.main,
        ["--devkit", str(root), "--workspace", str(tmp_path / "w")],
        "--workspace",
    )
    assert runner.calls == []


def test_run_command_captures_and_reports_a_spawn_failure_as_a_code(tmp_path):
    """A missing interpreter is a returncode the pass reports, not a traceback that
    ends it with nine installers unchecked."""
    missing = installers.run_command([str(tmp_path / "no-such-python"), "x", "--check"])
    assert missing.returncode == 3 and missing.stderr


# --- uninstall ------------------------------------------------------------------


class Removals:
    """A runner that answers `--uninstall` from a table and records every argv."""

    def __init__(self, codes: dict[str, int] | None = None):
        self.codes = codes or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        script = Path(argv[1]).name
        return subprocess.CompletedProcess(
            list(argv), self.codes.get(script, 0), f"{script} removed\n", ""
        )


def test_short_name_is_what_a_person_ticks(tmp_path):
    """The file name is the stable identifier -- `TASK_NAME` is not, because two
    installers register no job at all -- but nobody wants to type `install-` and `.py`
    into `--only`."""
    assert installers.short_name(Path("scripts/install-reap-schedule.py")) == "reap-schedule"
    assert installers.short_name(Path("scripts/install-tray.py")) == "tray"


def test_remove_passes_yes_through_and_reports_the_installers_last_word(tmp_path):
    root = a_checkout(tmp_path, "install-alpha.py")
    script = root / "scripts" / "install-alpha.py"
    runner = Removals()
    outcome = installers.remove(script, "py", [], True, runner)
    assert outcome.verdict == installers.REMOVED
    assert "install-alpha.py removed" in outcome.detail
    assert runner.calls == [["py", str(script), "--uninstall", "--yes"]]


def test_remove_without_apply_asks_for_a_plan_only(tmp_path):
    root = a_checkout(tmp_path, "install-alpha.py")
    script = root / "scripts" / "install-alpha.py"
    runner = Removals()
    assert installers.remove(script, "py", [], False, runner).verdict == installers.WOULD_REMOVE
    assert runner.calls == [["py", str(script), "--uninstall"]]


def test_the_maintainer_comes_off_first(tmp_path):
    """It registers the job whose `maintain` pass re-registers everything else, so taking
    it last would have the next logon quietly undo the uninstall -- indistinguishable, to
    the operator, from an uninstall that never worked."""
    root = a_checkout(tmp_path, "install-zed.py", installers.MAINTAINER, "install-alpha.py")
    order = [p.name for p in installers.uninstall_order(installers.discover(root))]
    assert order[0] == installers.MAINTAINER
    assert order[1:] == ["install-alpha.py", "install-zed.py"], "the rest lost their order"


def test_uninstall_is_dry_until_yes(tmp_path):
    root = a_checkout(tmp_path, "install-alpha.py")
    runner = Removals()
    outcomes = installers.decommission(root, False, {}, runner)
    assert [o.verdict for o in outcomes] == [installers.WOULD_REMOVE]
    assert runner.calls[0][2:] == ["--uninstall"], "a dry run passed --yes"


def test_uninstall_with_yes_confirms_each_installer(tmp_path):
    root = a_checkout(tmp_path, "install-alpha.py", "install-beta.py")
    runner = Removals()
    outcomes = installers.decommission(root, True, {}, runner)
    assert [o.verdict for o in outcomes] == [installers.REMOVED, installers.REMOVED]
    assert all(argv[2:] == ["--uninstall", "--yes"] for argv in runner.calls)


def test_a_failed_removal_is_reported_and_does_not_stop_the_rest(tmp_path):
    root = a_checkout(tmp_path, "install-alpha.py", "install-beta.py")
    runner = Removals({"install-alpha.py": 2})
    outcomes = installers.decommission(root, True, {}, runner)
    assert [o.verdict for o in outcomes] == [installers.FAILED, installers.REMOVED]
    assert installers.exit_code(outcomes) == 2


def test_nothing_named_means_everything_not_nothing(tmp_path):
    """An empty `--only` is every installer: a run that silently did nothing would be
    read as "there was nothing to do"."""
    assert installers.parse_only("") == []
    root = a_checkout(tmp_path, "install-alpha.py", "install-beta.py")
    chosen, missing = installers.select(installers.discover(root), [])
    assert [p.name for p in chosen] == ["install-alpha.py", "install-beta.py"]
    assert missing == []


def test_a_tick_may_be_spelled_short_or_long(tmp_path):
    root = a_checkout(tmp_path, "install-alpha.py")
    for spelling in ("alpha", "install-alpha", "install-alpha.py"):
        chosen, missing = installers.select(installers.discover(root), [spelling])
        assert [p.name for p in chosen] == ["install-alpha.py"], spelling
        assert missing == []


def test_the_list_separator_and_stray_spaces_survive():
    assert installers.parse_only(" tray , reap-schedule ,, ") == ["tray", "reap-schedule"]


def test_a_tick_that_matches_nothing_is_reported_rather_than_ignored(tmp_path):
    """Five boxes ticked, four run, and a report that reads as a complete success is the
    exact failure a checklist is supposed to prevent."""
    root = a_checkout(tmp_path, "install-alpha.py")
    outcomes = installers.decommission(root, True, {}, Removals(), python="py", only=["ghost"])
    assert [(o.installer, o.verdict) for o in outcomes] == [("ghost", installers.FAILED)]
    assert installers.exit_code(outcomes) == 2


def test_a_narrowed_status_only_checks_what_was_ticked(tmp_path):
    root = a_checkout(tmp_path, "install-alpha.py", "install-beta.py")
    runner = Answers({"install-alpha.py": 0, "install-beta.py": 0})
    outcomes = installers.reconcile(root, False, {}, runner, only=["beta"])
    assert [o.installer for o in outcomes] == ["install-beta.py"]
    assert runner.modes_for("install-alpha.py") == []


def test_uninstall_carries_the_same_per_installer_options_the_check_does(tmp_path):
    """An option that changes *what* was registered has to reach the removal too, or the
    uninstall addresses a different task than the install created."""
    root = a_checkout(tmp_path, "install-alpha.py")
    runner = Removals()
    installers.decommission(root, True, {"install-alpha.py": ["--merge"]}, runner)
    assert runner.calls[0][2:] == ["--uninstall", "--yes", "--merge"]
