"""Tests for the scheduled-task document builder.

The document is the artifact, not the argv, and these tests exist because the failure
it prevents is invisible: a task registered with the wrong power settings looks
completely healthy in `schtasks /Query` and simply does not run. Nothing goes red, no
log is written, and the first symptom is whatever the job was supposed to prevent
happening for a week.

`test_the_settings_block_is_in_schema_order` is the reversion check for the whole
module. Task Scheduler validates `<Settings>` as a sequence rather than a set, so a
plausible-looking reordering is rejected at registration time -- on the installing
machine, which is the one place a unit test cannot reach.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
from support import load_script

schtasks = load_script("scripts/devkit_schtasks.py")

# The order Windows itself accepted when this document shape was registered and read
# back. Not a preference -- a schema sequence.
SETTINGS_ORDER = (
    "MultipleInstancesPolicy",
    "DisallowStartIfOnBatteries",
    "StopIfGoingOnBatteries",
    "AllowHardTerminate",
    "StartWhenAvailable",
    "RunOnlyIfNetworkAvailable",
    "IdleSettings",
    "AllowStartOnDemand",
    "Enabled",
    "Hidden",
    "RunOnlyIfIdle",
    "WakeToRun",
    "ExecutionTimeLimit",
    "Priority",
)


def document(**kwargs) -> str:
    return schtasks.task_xml(
        r"C:\py\pythonw.exe", "script.py --all", schtasks.repeating_trigger(15), **kwargs
    )


# --- the three settings this module exists for -------------------------------


def test_a_job_runs_on_battery():
    """`schtasks.exe` cannot express this at all, which is why the module exists: the
    default skips every fire while the laptop is unplugged."""
    assert "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>" in document()


def test_unplugging_does_not_kill_a_running_job():
    assert "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>" in document()


def test_a_missed_run_is_caught_up():
    """Without this a daily 03:00 job loses the entire day every night the lid is shut,
    and reports nothing at all about the days it skipped."""
    assert "<StartWhenAvailable>true</StartWhenAvailable>" in document()


def settings_block(body: str) -> str:
    """Just the `<Settings>` element.

    Scoped rather than searched whole because `<Enabled>` is a legal child of both
    `<Settings>` and a trigger, and the trigger's copy comes first in the document --
    an order assertion over the whole string compares the wrong element and fails on a
    correct document.
    """
    start = body.index("<Settings>")
    return body[start : body.index("</Settings>", start)]


def test_the_settings_block_is_in_schema_order():
    """Task Scheduler validates the sequence, so a reordering fails at registration --
    on the installing machine, where no test here can catch it."""
    body = settings_block(document())
    found = [name for name in SETTINGS_ORDER if f"<{name}>" in body]
    positions = [body.index(f"<{name}>") for name in found]
    assert found == list(SETTINGS_ORDER)
    assert positions == sorted(positions)


def test_a_task_is_enabled_by_default():
    assert "<Enabled>true</Enabled>" in settings_block(document())


def test_a_task_can_be_registered_already_disabled():
    """For an installer run while `harness-switch.py` has the jobs tier stood down. A
    document flag rather than a `/Change /DISABLE` afterwards, because the gap between
    the two commands is one a 15-minute job can fire in."""
    assert "<Enabled>false</Enabled>" in settings_block(document(enabled=False))


def test_disabling_the_task_does_not_disable_its_trigger():
    """`<Enabled>` is a legal child of both, and the trigger's copy comes first. A
    document whose trigger was switched off instead would register, look right, and
    never fire again once the task was re-enabled."""
    body = document(enabled=False)
    assert "<Enabled>true</Enabled>" in body[: body.index("<Settings>")]


def test_a_disabled_task_is_still_in_schema_order():
    """The value moves; the position must not. A reordering is rejected at registration
    on the installing machine, where no test here can reach it."""
    body = settings_block(document(enabled=False))
    found = [name for name in SETTINGS_ORDER if f"<{name}>" in body]
    assert found == list(SETTINGS_ORDER)
    assert [body.index(f"<{name}>") for name in found] == sorted(
        body.index(f"<{name}>") for name in found
    )


def test_a_job_runs_where_it_was_told_to():
    """A scheduled task's cwd is `system32`, so a job that resolves `logs/` from the cwd
    -- which every runner following the failure-artifact rule does -- writes its report
    into a Windows system directory. `<WorkingDirectory>` is what makes an unattended
    job's artifact land where anyone can read it."""
    assert "<WorkingDirectory>C:\\ws\\devkit</WorkingDirectory>" in document(
        working_dir=r"C:\ws\devkit"
    )


def test_a_job_that_names_no_directory_emits_no_element():
    """Absent, not empty: an empty `<WorkingDirectory>` is not the same as omitting it,
    and the two jobs that predate this parameter pass absolute paths instead."""
    assert "<WorkingDirectory>" not in document()


def test_the_exec_block_is_in_schema_order():
    """`<Exec>` children are a sequence like `<Settings>`. `<WorkingDirectory>` before
    `<Arguments>` is rejected at registration, on the installing machine, where nothing
    in this suite can reach it."""
    body = document(working_dir=r"C:\ws\devkit")
    order = [body.index(f"<{name}>") for name in ("Command", "Arguments", "WorkingDirectory")]
    assert order == sorted(order)


def test_a_working_directory_with_an_ampersand_is_escaped_like_every_other_path():
    assert "C:\\ws\\a &amp; b" in document(working_dir=r"C:\ws\a & b")


def test_a_wedged_run_cannot_suppress_every_later_one_forever():
    """`IgnoreNew` plus the three-day default limit means one hang silently disables the
    job for three days -- the exact failure shape being fixed."""
    assert "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>" in document()
    assert "<ExecutionTimeLimit>PT1H</ExecutionTimeLimit>" in document()
    assert "<ExecutionTimeLimit>PT2H</ExecutionTimeLimit>" in document(time_limit="PT2H")


def test_a_sleeping_laptop_is_not_woken():
    """Catching up on the next wake is strictly better than waking at 03:00 to open
    dependency PRs."""
    assert "<WakeToRun>false</WakeToRun>" in document()


# --- triggers ----------------------------------------------------------------


def test_a_repeating_trigger_carries_no_duration():
    """The element is optional and absent means forever; any value present is a
    stopping point, so a plausible `P1D` turns the job off after a day."""
    trigger = schtasks.repeating_trigger(15)
    assert "<Interval>PT15M</Interval>" in trigger
    assert "<Duration>" not in trigger


def test_a_repeating_trigger_starts_in_the_past():
    """A start boundary in the future means the first repetition is not due yet, which
    reads as a task that was installed and never ran."""
    assert "<StartBoundary>2020-01-01T00:00:00</StartBoundary>" in schtasks.repeating_trigger(15)


def test_a_daily_trigger_fires_once_a_day_at_the_time_given():
    trigger = schtasks.daily_trigger("03:00")
    assert "T03:00:00</StartBoundary>" in trigger
    assert "<DaysInterval>1</DaysInterval>" in trigger


# --- the mechanics that fail confusingly -------------------------------------


def test_the_file_is_written_as_utf16(tmp_path):
    """`schtasks /XML` honours the declared encoding, and a UTF-8 file claiming UTF-16
    is rejected with a parse error naming neither."""
    path = schtasks.write_task_file(document(), tmp_path)
    assert path.read_bytes()[:2] in (b"\xff\xfe", b"\xfe\xff")
    assert path.read_text(encoding="utf-16").startswith("<?xml")


def test_a_path_with_an_ampersand_produces_valid_xml():
    """A generator that can emit invalid XML is one you cannot trust with a path you
    did not choose."""
    body = schtasks.task_xml(r"C:\a&b\py.exe", "--x", schtasks.repeating_trigger(15))
    assert "C:\\a&amp;b\\py.exe" in body
    assert "&b\\py" not in body.replace("&amp;", "&amp;")


def test_registration_replaces_rather_than_erroring_on_a_second_run():
    """Re-running an installer after the checkout moves is the natural thing to do, and
    is what keeps these idempotent."""
    argv = schtasks.register_argv("devkit-x", Path("t.xml"))
    assert argv[:2] == ["schtasks", "/Create"]
    assert "/XML" in argv and "/F" in argv


def test_the_task_file_is_removed_even_when_registration_fails(tmp_path, monkeypatch):
    """It holds a full command line; leaving copies in the temp directory reads as a
    leak the first time anyone looks."""
    seen: list[Path] = []

    def runner(argv):
        if "/XML" in argv:
            seen.append(Path(argv[argv.index("/XML") + 1]))
        return subprocess.CompletedProcess(list(argv), 1, "", "denied")

    monkeypatch.setattr(schtasks.tempfile, "gettempdir", lambda: str(tmp_path))
    ok, message = schtasks.register("devkit-x", document(), runner)

    assert ok is False
    assert "denied" in message
    assert seen and not seen[0].exists()


# --- the interpreter a task is registered against -------------------------------
#
# `windowless` lives in this module rather than in each installer because six copies of
# it were wrong in the same way at once: they resolved `pythonw.exe` *beside* the
# interpreter they were handed, and inside a virtualenv that file is a stub for the base
# install rather than an interpreter. uv's stub spawns the base as a child process, and
# Windows hands the child of a console-less scheduled task a brand new visible console --
# so the task was GUI-subsystem, the file was named right, and a window opened anyway.


def venv(tmp_path, *, base_has_gui: bool = True, home: bool = True) -> Path:
    """A virtualenv layout, and return its `Scripts/python.exe`."""
    base = tmp_path / "base"
    scripts = tmp_path / "venv" / "Scripts"
    base.mkdir()
    scripts.mkdir(parents=True)
    for stem in ("python.exe", "pythonw.exe"):
        (scripts / stem).write_text("", encoding="utf-8")
    (base / "python.exe").write_text("", encoding="utf-8")
    if base_has_gui:
        (base / "pythonw.exe").write_text("", encoding="utf-8")
    lines = ["uv = 0.11.29", "include-system-site-packages = false"]
    if home:
        lines.insert(0, f"home = {base}")
    (tmp_path / "venv" / "pyvenv.cfg").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return scripts / "python.exe"


def test_the_base_install_behind_a_virtualenv_is_read_from_its_config(tmp_path):
    python = venv(tmp_path)
    assert schtasks.venv_home(python) == tmp_path / "base"


def test_a_real_install_reports_no_base_to_defer_to(tmp_path):
    """No `pyvenv.cfg` anywhere above `Scripts/`, which is every system Python."""
    python = tmp_path / "python.exe"
    python.write_text("", encoding="utf-8")
    assert schtasks.venv_home(python) is None


def test_a_config_without_a_home_key_is_not_guessed_at(tmp_path):
    """`home` is what makes the answer knowable. Without it there is nothing to return,
    and inventing a path would send a scheduled task at a file that does not exist."""
    python = venv(tmp_path, home=False)
    assert schtasks.venv_home(python) is None


def test_the_task_command_escapes_the_virtualenv_stub(tmp_path):
    python = venv(tmp_path)
    assert schtasks.windowless(str(python)) == str((tmp_path / "base" / "pythonw.exe").resolve())


def test_the_stub_beside_it_is_still_better_than_a_console_when_the_base_has_none(tmp_path):
    """An embedded or POSIX-shaped base install has no `pythonw.exe`. A CPython stub
    loads the base in-process and opens no window, so it beats registering `python.exe`."""
    python = venv(tmp_path, base_has_gui=False)
    assert schtasks.windowless(str(python)) == str(python.with_name("pythonw.exe").resolve())


def test_the_twin_beside_a_real_install_is_taken_unchanged(tmp_path):
    """The ordinary case, and the reversion check for the two above."""
    for stem in ("python.exe", "pythonw.exe"):
        (tmp_path / stem).write_text("", encoding="utf-8")
    expected = str((tmp_path / "pythonw.exe").resolve())
    assert schtasks.windowless(str(tmp_path / "python.exe")) == expected


def directory_link(link: Path, target: Path) -> None:
    """`link` -> `target`, as a symlink where this login may make one, else as the
    junction uv itself makes on Windows, which needs no privilege."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert made.returncode == 0, made.stderr or made.stdout


def test_the_task_command_names_the_install_not_uvs_minor_version_junction(tmp_path):
    """uv reaches `cpython-3.14.11-windows-x86_64-none` through the junction
    `cpython-3.14-windows-x86_64-none`, and a uv venv's `pyvenv.cfg` names the junction.
    An SSH login cannot traverse a junction an unelevated user made, so on
    desktop-ml5f3pj the `devkit-local-e2e` task's `<Command>` would not start over SSH,
    and a session reading the task for its interpreter hit "entity not found"
    (3ffee2a5). The task names the install itself."""
    real = tmp_path / "cpython-3.14.11-windows-x86_64-none"
    real.mkdir()
    for stem in ("python.exe", "pythonw.exe"):
        (real / stem).write_text("", encoding="utf-8")
    alias = tmp_path / "cpython-3.14-windows-x86_64-none"
    directory_link(alias, real)
    assert schtasks.windowless(str(alias / "python.exe")) == str((real / "pythonw.exe").resolve())


def test_a_venv_whose_home_is_the_junction_names_the_install_behind_it(tmp_path):
    python = venv(tmp_path)
    alias = tmp_path / "cpython-3.14-windows-x86_64-none"
    directory_link(alias, tmp_path / "base")
    config = tmp_path / "venv" / "pyvenv.cfg"
    config.write_text(f"home = {alias}\n", encoding="utf-8")
    assert schtasks.windowless(str(python)) == str((tmp_path / "base" / "pythonw.exe").resolve())


def test_there_is_no_window_question_to_answer_off_windows(tmp_path):
    """`/usr/bin/python3` has no `pythonw` twin and needs none. Falling back rather than
    raising is what lets one installer serve both platforms."""
    python = tmp_path / "python"
    python.write_text("", encoding="utf-8")
    assert schtasks.windowless(str(python)) == str(python)


def test_the_wrapped_command_takes_the_console_twin(tmp_path):
    """The inverse of `windowless`: `log-wrap.py` spawns it with `CREATE_NO_WINDOW`,
    which Windows ignores for a GUI-subsystem child."""
    for stem in ("python.exe", "pythonw.exe"):
        (tmp_path / stem).write_text("", encoding="utf-8")
    assert schtasks.console(str(tmp_path / "pythonw.exe")) == str(tmp_path / "python.exe")
    assert schtasks.console(str(tmp_path / "python.exe")) == str(tmp_path / "python.exe")


def test_a_pythonw_with_no_twin_is_kept_rather_than_invented(tmp_path):
    (tmp_path / "pythonw.exe").write_text("", encoding="utf-8")
    assert schtasks.console(str(tmp_path / "pythonw.exe")) == str(tmp_path / "pythonw.exe")


def test_a_logged_command_runs_the_job_under_the_ledger_wrapper(tmp_path):
    """Wrapper first, `--always` before the label (it is consumed only from the front),
    then the console interpreter and the job's own arguments, untouched."""
    for stem in ("python.exe", "pythonw.exe"):
        (tmp_path / stem).write_text("", encoding="utf-8")
    root = tmp_path / "devkit"
    arguments = schtasks.logged(
        "Scheduled: Thing", str(tmp_path / "pythonw.exe"), '"x.py" maintain', root
    )
    wrapper = root / "scripts" / "log-wrap.py"
    console = tmp_path / "python.exe"
    assert arguments == f'"{wrapper}" --always "Scheduled: Thing" -- "{console}" "x.py" maintain'


def test_a_logged_command_is_what_log_wrap_parses():
    """The wrapper's own parser is the judge of the shape, not a regex here."""
    log_wrap = load_script("scripts/log-wrap.py")
    arguments = schtasks.logged("Scheduled: Thing", "python.exe", "x.py maintain", "C:/ws")
    # Windows command-line quoting, for arguments holding no quote or backslash-quote:
    # a quoted run is one token, anything else splits on whitespace.
    argv = [quoted or bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', arguments)]
    assert argv[0].replace("\\", "/") == "C:/ws/scripts/log-wrap.py"
    title, command, always = log_wrap.parse_argv(argv[1:])
    assert (always, command) == (True, ["python.exe", "x.py", "maintain"])
    assert title == "Scheduled: Thing"


def test_there_is_no_boot_trigger_to_build():
    """A non-elevated `/Create` of a `BootTrigger` answers `Access is denied.` (probed), so
    a job carrying one can be kept current by no scheduled `--yes` -- devkit-rc-servers
    was deleted by one repair and never re-registered by the next (9385b3d7)."""
    assert not hasattr(schtasks, "boot_trigger")


def test_a_logon_trigger_is_built_without_a_user():
    """The builder stays pure: the SID is the registering process's, and `secured` adds
    it where `register` and `run_check` both see it."""
    trigger = schtasks.logon_trigger()
    assert "<LogonTrigger>" in trigger
    assert "<UserId>" not in trigger


def test_securing_scopes_every_logon_trigger_to_the_user():
    """An unscoped logon trigger fires on anyone's logon, and only an administrator may
    register one: `devkit-tray` and `devkit-installers` failed every scheduled `--yes`
    with `Access is denied.` until a user was named (9385b3d7)."""
    body = schtasks.task_xml(
        "py.exe", "--x", schtasks.daily_trigger("08:45") + schtasks.logon_trigger()
    )
    trigger = schtasks.secured(body, SID).split("<LogonTrigger>")[1].split("</LogonTrigger>")[0]
    assert f"<UserId>{SID}</UserId>" in trigger
    assert trigger.index("<UserId>") < trigger.index("<Enabled>")


def test_scoping_a_logon_trigger_happens_once_and_leaves_other_triggers_alone():
    body = schtasks.task_xml("py.exe", "--x", schtasks.repeating_trigger(15))
    assert "<UserId>" not in schtasks.secured(body, SID)
    logon = schtasks.task_xml("py.exe", "--x", schtasks.logon_trigger())
    once = schtasks.secured(logon, SID)
    assert schtasks.secured(once, "S-1-5-9").count("<UserId>") == 1
    assert schtasks.secured(logon, "") == logon


def test_two_triggers_concatenate_into_one_valid_document():
    """`<Triggers>` holds an unordered choice, which is what lets a job have both a
    repetition and a logon trigger without a second task."""
    body = schtasks.task_xml(
        "py.exe", "--x", schtasks.repeating_trigger(15) + schtasks.logon_trigger()
    )
    assert body.count("<Triggers>") == 1
    assert "<TimeTrigger>" in body and "<LogonTrigger>" in body


# --- the check every installer answers -------------------------------------------
#
# Six installers each parsed `schtasks /Query /FO LIST /V` for a `Task To Run:` label and
# asked one question of it; four had no check at all. One implementation now, comparing
# the document the scheduler holds against the one the installer would register, and
# these pin what that comparison sees.


def as_the_scheduler_returns_it(document: str) -> str:
    """What `schtasks /Query /XML` hands back on a pipe for a task registered from
    `document`: the same XML with CRCRLF line endings, a UTF-16 declaration over 8-bit
    bytes, and a byte-order mark. Measured on this machine, not assumed."""
    return "\ufeff" + document.replace("\n", "\r\r\n")


def test_a_task_document_round_trips_through_the_parser():
    assert schtasks.parse_task(document()) == schtasks.Registration(
        r"C:\py\pythonw.exe",
        "script.py --all",
        True,
        triggers=("TimeTrigger StartBoundary=2020-01-01T00:00:00 Interval=PT15M",),
    )


def test_the_scheduler_s_own_shape_of_the_document_parses_the_same():
    """An XML parser refuses a `str` carrying an encoding declaration, and the line
    endings are nobody's idea of XML; both are the pipe's doing, not the task's, which
    is why the parse is a regex over the document's three fields."""


def test_an_entity_in_the_registered_arguments_is_decoded():
    """A checkout path with `&` in it is escaped on the way in; the comparison has to
    see the path, not the entity."""
    registered = document().replace("script.py --all", "&quot;C:\\a &amp; b\\s.py&quot; --all")
    parsed = schtasks.parse_task(registered)
    assert parsed is not None and parsed.arguments == '"C:\\a & b\\s.py" --all'
    assert schtasks.parse_task(as_the_scheduler_returns_it(document())) == schtasks.parse_task(
        document()
    )


def test_a_disabled_document_reads_as_disabled():
    parsed = schtasks.parse_task(document(enabled=False))
    assert parsed is not None and parsed.enabled is False


@pytest.mark.parametrize(
    "text",
    [
        "",
        "ERROR: The system cannot find the file specified.",
        "<Task>not a task document</Task>",
        f'<?xml version="1.0"?><Task xmlns="{schtasks.TASK_NS}"><Actions><Exec/></Actions></Task>',
    ],
    ids=["empty", "not-found", "wrong-shape", "no-command"],
)
def test_anything_that_is_not_a_task_document_is_nothing_registered(text):
    assert schtasks.parse_task(text) is None
    assert schtasks.task_commands(text) == []


def test_every_action_of_a_document_is_named_in_order():
    more = (
        "<Exec><Command>b.exe</Command></Exec>\n"
        "    <ComHandler><ClassId>{B2FE}</ClassId></ComHandler>\n  </Actions>"
    )
    text = document().replace("</Actions>", more).replace("script.py", "&quot;a &amp; b.py&quot;")
    assert schtasks.task_commands(as_the_scheduler_returns_it(text)) == [
        r'C:\py\pythonw.exe "a & b.py" --all',
        "b.exe",
        "ComHandler",
    ]


def test_the_same_registration_is_not_drift():
    expected = schtasks.parse_task(document())
    assert schtasks.drift(expected, expected) == []


def test_nothing_registered_is_drift():
    assert schtasks.drift(None, schtasks.parse_task(document())) == ["nothing is scheduled"]


def test_a_different_interpreter_is_drift():
    """The reversal of what the six copies did. `scripts/CLAUDE.md` says the interpreter
    is part of "which checkout", and the venv trampoline `schedule_health` reports is a
    task whose interpreter drifted -- a re-register is the fix, so the check must see it."""
    registered = schtasks.Registration(r"C:\venv\Scripts\pythonw.exe", "script.py --all", True)
    reasons = schtasks.drift(registered, schtasks.parse_task(document()))
    assert len(reasons) == 1 and "pythonw.exe" in reasons[0]


def test_another_live_base_interpreter_is_not_drift(tmp_path):
    """3559b8a1: `--check` from a `.venv` on a 3.12 base called a task on the machine's
    3.14 stale, so the verdict was the caller's interpreter, not the task's. A base
    `pythonw.exe` that still exists runs the job; a venv's stub or a console one does not."""
    base = tmp_path / "cpython-3.14" / "pythonw.exe"
    base.parent.mkdir()
    base.write_bytes(b"")
    live = schtasks.Registration(str(base), "script.py --all", True)
    assert schtasks.drift(live, schtasks.parse_task(document())) == []

    venv = tmp_path / "venv"
    (venv / "Scripts").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(f"home = {base.parent}\n", encoding="utf-8")
    (venv / "Scripts" / "pythonw.exe").write_bytes(b"")
    stub = schtasks.Registration(str(venv / "Scripts" / "pythonw.exe"), "script.py --all", True)
    assert len(schtasks.drift(stub, schtasks.parse_task(document()))) == 1

    (base.parent / "python.exe").write_bytes(b"")
    console = schtasks.Registration(str(base.parent / "python.exe"), "script.py --all", True)
    assert len(schtasks.drift(console, schtasks.parse_task(document()))) == 1


def test_a_live_interpreter_reached_through_a_junction_is_drift(tmp_path):
    """#1197 QA, desktop-ml5f3pj: the scheduled `maintain` read `devkit-dashboards`,
    `devkit-fix-pass` and `devkit-notify` as current while their `<Command>` still named
    uv's `cpython-3.14-windows-x86_64-none` junction. Under the scheduler's own token the
    junction is live, so "another live base" excused it and nothing re-registered it.
    An SSH login cannot traverse it, which is the defect `windowless` resolves away."""
    real = tmp_path / "cpython-3.14.11-windows-x86_64-none"
    real.mkdir()
    (real / "pythonw.exe").write_bytes(b"")
    alias = tmp_path / "cpython-3.14-windows-x86_64-none"
    directory_link(alias, real)
    expected = schtasks.Registration(str((real / "pythonw.exe").resolve()), "script.py", True)
    through = schtasks.Registration(str(alias / "pythonw.exe"), "script.py", True)
    reasons = schtasks.drift(through, expected)
    assert len(reasons) == 1 and "cpython-3.14-windows" in reasons[0]


def test_a_different_argument_is_drift():
    """An installer that gained a flag: the registered task keeps the old command line
    until somebody re-registers it, and this is how anybody finds out."""
    registered = schtasks.Registration(r"C:\py\pythonw.exe", "script.py", True)
    reasons = schtasks.drift(registered, schtasks.parse_task(document()))
    assert reasons == ["runs with `script.py`, not `script.py --all`"]


def test_enablement_is_drift_in_both_directions():
    on = schtasks.parse_task(document())
    off = schtasks.parse_task(document(enabled=False))
    assert schtasks.drift(off, on) == ["is disabled, and nobody stood it down"]
    assert schtasks.drift(on, off) == ["is enabled, and it was stood down"]


def test_case_quoting_and_whitespace_are_not_drift():
    """Windows hands a path back in whatever case it was registered with, and the
    document builder quotes the command it is given."""
    registered = schtasks.Registration(r'"c:\PY\pythonw.EXE"', "script.py   --all", True)
    assert schtasks.drift(registered, schtasks.parse_task(document())) == []


# What `schtasks /Query /XML` held for `devkit-machine-apps` on DESKTOP-900MT6F on
# 2026-12-19, after #1161 merged and every pass called it current: the daily trigger and
# the repetition from midnight, `<Enabled>` dropped, the user named as the scheduler names
# it. Read off the machine, not built here.
TWO_TRIGGERS = (
    "    <CalendarTrigger>\n"
    "      <StartBoundary>2020-01-01T05:00:00</StartBoundary>\n"
    "      <ScheduleByDay>\n"
    "        <DaysInterval>1</DaysInterval>\n"
    "      </ScheduleByDay>\n"
    "    </CalendarTrigger>\n"
    "    <TimeTrigger>\n"
    "      <StartBoundary>2020-01-01T00:00:00</StartBoundary>\n"
    "      <Repetition>\n"
    "        <Interval>PT15M</Interval>\n"
    "      </Repetition>\n"
    "    </TimeTrigger>\n"
)


def test_a_trigger_the_installer_dropped_is_drift():
    """QA of #1161: the installer registered one trigger, the scheduler still held two,
    and `--check` said current on every PC, so the installers pass never re-registered."""
    one = schtasks.repeating_trigger(15, start="2020-01-01T05:00:00")
    expected = schtasks.task_xml(r"C:\py\pythonw.exe", "script.py --all", one)
    held = schtasks.task_xml(r"C:\py\pythonw.exe", "script.py --all", TWO_TRIGGERS)
    code, message = schtasks.run_check(
        "devkit-x", expected, _answering(0, as_the_scheduler_returns_it(held))
    )
    assert code == schtasks.CHECK_STALE
    assert "CalendarTrigger StartBoundary=2020-01-01T05:00:00 DaysInterval=1" in message
    assert "not `TimeTrigger StartBoundary=2020-01-01T05:00:00 Interval=PT15M`" in message


def test_a_moved_start_or_interval_is_drift():
    expected = schtasks.parse_task(document())
    for trigger in (
        schtasks.repeating_trigger(15, start="2020-01-01T05:00:00"),
        schtasks.repeating_trigger(30),
    ):
        held = schtasks.parse_task(
            schtasks.task_xml(r"C:\py\pythonw.exe", "script.py --all", trigger)
        )
        assert len(schtasks.drift(held, expected)) == 1


def test_the_scheduler_s_spelling_of_the_same_triggers_is_not_drift():
    """The scheduler drops a true `<Enabled>`, names a logon trigger's user `PC\\user`
    where `secured` wrote the SID, and hands the triggers back in its own order."""
    ours = schtasks.secured(
        schtasks.task_xml(
            r"C:\py\pythonw.exe",
            "script.py --all",
            schtasks.repeating_trigger(15) + schtasks.logon_trigger(),
        ),
        SID,
    )
    theirs = schtasks.task_xml(
        r"C:\py\pythonw.exe",
        "script.py --all",
        "    <LogonTrigger>\n      <Delay>PT30S</Delay>\n"
        "      <UserId>PC\\me</UserId>\n    </LogonTrigger>\n"
        + schtasks.repeating_trigger(15).replace("      <Enabled>true</Enabled>\n", ""),
    )
    held = schtasks.parse_task(as_the_scheduler_returns_it(theirs))
    expected = schtasks.parse_task(ours)
    assert held.triggers == expected.triggers
    assert len(expected.triggers) == 2


@pytest.mark.parametrize(
    ("minutes", "held"),
    [(60, "PT1H"), (240, "PT4H"), (90, "PT1H30M"), (1440, "P1D"), (15, "PT15M")],
)
def test_the_scheduler_s_spelling_of_an_interval_is_not_drift(minutes, held):
    """Read off alex-pc on 2026-12-30: registered as `PT60M` and `PT240M`, the scheduler
    handed back `PT1H` and `PT4H`, so `--check` was stale the moment `--yes` returned."""
    expected = schtasks.task_xml(
        r"C:\py\pythonw.exe", "script.py --all", schtasks.repeating_trigger(minutes)
    )
    registered = expected.replace(f"PT{minutes}M", held)
    code, message = schtasks.run_check(
        "devkit-x", expected, _answering(0, as_the_scheduler_returns_it(registered))
    )
    assert code == schtasks.CHECK_CURRENT, message


@pytest.mark.parametrize("duration", ["PT30S", "PT1M30S", "PT", "P", "P1M", "soon"])
def test_a_duration_that_is_not_whole_minutes_is_left_as_written(duration):
    assert schtasks.in_minutes(duration) == duration


def test_when_it_fires_reads_each_trigger_kind_the_builders_write():
    assert schtasks.when_it_fires(
        schtasks.daily_trigger("05:00") + schtasks.logon_trigger("PT1M")
    ) == (
        "CalendarTrigger StartBoundary=2020-01-01T05:00:00 DaysInterval=1",
        "LogonTrigger Delay=PT1M",
    )
    assert schtasks.when_it_fires("<Task><Triggers/></Task>") == ()


def test_a_registration_nobody_read_triggers_for_has_no_opinion_on_them():
    held = schtasks.Registration(r"C:\py\pythonw.exe", "script.py --all", True)
    assert schtasks.drift(held, schtasks.parse_task(document())) == []


def test_the_query_asks_for_the_document():
    assert schtasks.query_xml_argv("devkit-x") == ["schtasks", "/Query", "/TN", "devkit-x", "/XML"]


def _answering(returncode: int, stdout: str):
    return lambda argv: subprocess.CompletedProcess(list(argv), returncode, stdout, "")


def test_run_check_is_current_when_the_scheduler_holds_the_same_document():
    code, message = schtasks.run_check("devkit-x", document(), _answering(0, document()))
    assert code == schtasks.CHECK_CURRENT
    assert "devkit-x" in message


def test_run_check_is_stale_when_nothing_is_registered():
    code, message = schtasks.run_check("devkit-x", document(), _answering(1, ""))
    assert code == schtasks.CHECK_STALE
    assert "nothing is scheduled" in message and "--yes" in message


def test_run_check_names_every_reason_at_once():
    """A reader fixing one drift should not discover the second on the next pass."""
    other = schtasks.task_xml(
        r"C:\other\pythonw.exe", "script.py", schtasks.repeating_trigger(15), enabled=False
    )
    code, message = schtasks.run_check("devkit-x", document(), _answering(0, other))
    assert code == schtasks.CHECK_STALE
    assert "pythonw.exe" in message and "--all" in message and "disabled" in message


# --- who may replace a task ---------------------------------------------------------
#
# 5282d37c: three jobs were registered by an elevated fixer session, which made them
# Administrators' with the user left read access, and every `--yes` either scheduled job
# made on them after that answered `Access is denied`.

SID = "S-1-5-21-1-2-3-1001"


def whoami_then(query_code: int, query_out: str, calls: list | None = None):
    """A runner answering `whoami` with `SID` and anything else with the query's answer."""

    def run(argv):
        if calls is not None:
            calls.append(list(argv))
        if list(argv) == list(schtasks.WHOAMI_ARGV):
            return subprocess.CompletedProcess(list(argv), 0, f'"pc\\me","{SID}"\r\n', "")
        return subprocess.CompletedProcess(list(argv), query_code, query_out, "")

    return run


def test_the_user_s_sid_is_read_off_whoami():
    assert schtasks.user_sid(whoami_then(0, "")) == SID


@pytest.mark.parametrize(
    "answer",
    [
        subprocess.CompletedProcess([], 1, "", "ERROR"),
        subprocess.CompletedProcess([], 0, "not csv", ""),
        subprocess.CompletedProcess([], 0, '"pc\\me","not-a-sid"', ""),
    ],
    ids=["failed", "not-csv", "not-a-sid"],
)
def test_a_sid_that_cannot_be_read_is_none(answer):
    """No SID registers the document as it was before the descriptor existed, rather
    than failing an install over a lookup."""
    assert schtasks.user_sid(lambda argv: answer) == ""


def test_a_missing_whoami_is_no_sid():
    def run(argv):
        raise FileNotFoundError(argv[0])

    assert schtasks.user_sid(run) == ""


def test_the_descriptor_gives_the_user_full_access_beside_system_and_administrators():
    assert schtasks.security_descriptor(SID) == f"D:(A;;FA;;;BA)(A;;FA;;;SY)(A;;FA;;;{SID})"


def test_a_secured_document_carries_the_descriptor_in_its_registration_info():
    secured = schtasks.secured(document(), SID)
    info = secured.split("<RegistrationInfo>")[1].split("</RegistrationInfo>")[0]
    assert f"<SecurityDescriptor>{schtasks.security_descriptor(SID)}</SecurityDescriptor>" in info
    parsed = schtasks.parse_task(secured)
    assert parsed is not None and parsed.security == schtasks.security_descriptor(SID)


def test_securing_needs_a_sid_and_happens_once():
    assert schtasks.secured(document(), "") == document()
    once = schtasks.secured(document(), SID)
    assert schtasks.secured(once, "S-1-5-9") == once
    assert schtasks.secured("<Task/>", SID) == "<Task/>"


def test_an_unsecured_registration_is_drift_and_says_how_to_clear_it():
    expected = schtasks.parse_task(schtasks.secured(document(), SID))
    (reason,) = schtasks.drift(schtasks.parse_task(document()), expected)
    assert "elevated" in reason and schtasks.security_descriptor(SID) in reason
    assert schtasks.drift(expected, expected) == []


def test_run_check_reads_a_task_registered_without_the_descriptor_as_stale():
    """The existing Administrators' task is named, instead of refusing every repair in
    silence; one registered by this module is current."""
    code, message = schtasks.run_check("devkit-x", document(), whoami_then(0, document()))
    assert code == schtasks.CHECK_STALE and "elevated" in message
    held = schtasks.secured(document(), SID)
    assert schtasks.run_check("devkit-x", document(), whoami_then(0, held))[0] == (
        schtasks.CHECK_CURRENT
    )


def test_a_registration_is_secured_for_the_user_registering_it(tmp_path, monkeypatch):
    monkeypatch.setattr(schtasks.tempfile, "gettempdir", lambda: str(tmp_path))
    registered: list[str] = []
    calls: list[list[str]] = []
    base = whoami_then(0, "SUCCESS", calls)

    def run(argv):
        if argv[:2] == ["schtasks", "/Create"]:
            registered.append(Path(argv[argv.index("/XML") + 1]).read_text(encoding="utf-16"))
        return base(argv)

    ok, _message = schtasks.register("devkit-x", document(), run)
    assert ok and calls[0] == list(schtasks.WHOAMI_ARGV)
    assert registered == [schtasks.secured(document(), SID)]


class Held:
    """A scheduler holding `held` for the task, answering a delete with `delete_code` and
    a create with `create_code`."""

    def __init__(self, held: str, delete_code: int = 0, create_code: int = 0):
        self.held, self.delete_code, self.create_code = held, delete_code, create_code
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        if argv == list(schtasks.WHOAMI_ARGV):
            return subprocess.CompletedProcess(argv, 0, f'"pc\\me","{SID}"', "")
        if argv[:2] == ["schtasks", "/Query"]:
            return subprocess.CompletedProcess(argv, 0 if self.held else 1, self.held, "")
        if argv[:2] == ["schtasks", "/Delete"]:
            return subprocess.CompletedProcess(argv, self.delete_code, "", "ERROR: denied")
        return subprocess.CompletedProcess(argv, self.create_code, "SUCCESS", "ERROR: denied")

    def verbs(self) -> list[str]:
        return [argv[1] if argv[0] == "schtasks" else argv[0] for argv in self.calls]


def test_a_task_registered_without_the_descriptor_is_recreated_not_overwritten(
    tmp_path, monkeypatch
):
    """`/F` over an existing task keeps the access it was created with, so overwriting an
    Administrators' task with a secured document leaves it Administrators' -- and the
    check, reading the descriptor in the document, would call it current. Probed: only a
    delete and a fresh create change who may write it."""
    monkeypatch.setattr(schtasks.tempfile, "gettempdir", lambda: str(tmp_path))
    scheduler = Held(document())
    assert schtasks.register("devkit-x", document(), scheduler)[0] is True
    assert scheduler.verbs() == ["whoami", "/Query", "/Delete", "/Create"]
    assert schtasks.delete_argv("devkit-x") == ["schtasks", "/Delete", "/TN", "devkit-x", "/F"]


def test_a_secured_or_absent_task_is_registered_in_place(tmp_path, monkeypatch):
    monkeypatch.setattr(schtasks.tempfile, "gettempdir", lambda: str(tmp_path))
    for held in (schtasks.secured(document(), SID), ""):
        scheduler = Held(held)
        assert schtasks.register("devkit-x", document(), scheduler)[0] is True
        assert scheduler.verbs() == ["whoami", "/Query", "/Create"]


def test_a_locked_task_says_the_elevated_shell_is_what_can_clear_it(tmp_path, monkeypatch):
    """The ordinary job's view of 5282d37c: it may neither delete nor overwrite the task,
    and the message says what can, rather than a bare `Access is denied`."""
    monkeypatch.setattr(schtasks.tempfile, "gettempdir", lambda: str(tmp_path))
    scheduler = Held(document(), delete_code=1, create_code=1)
    ok, message = schtasks.register("devkit-x", document(), scheduler)
    assert ok is False and "denied" in message and "elevated" in message
    refused = Held(schtasks.secured(document(), SID), create_code=1)
    assert "elevated" not in schtasks.register("devkit-x", document(), refused)[1]


def test_run_check_leaves_alone_a_document_it_cannot_read():
    """That is a bug in the caller, not a state of the machine, and `--yes` on it would
    register the same unreadable thing."""
    code, _message = schtasks.run_check("devkit-x", "<nonsense", _answering(0, document()))
    assert code == schtasks.CHECK_LEFT_ALONE
