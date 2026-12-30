"""`scripts/elevated_worker.py`: the one thing devkit runs as an administrator.

Each `# ---` block below is one line of the threat model, in the order the module states
them, then the recovery itself. Every test here drives `cycle` over a temporary layout:
nothing touches `C:\\ProgramData` or a service, and the real `main` is never entered on a
machine that could be running the real thing.
"""

from __future__ import annotations

import ast
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

worker = load_script("scripts/elevated_worker.py")
request = load_script("scripts/elevated_request.py")

SOURCE = (REPO_ROOT / "scripts" / "elevated_worker.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)
NOW = 1_800_000_000.0
RESTART = "restart-wsl-service"
FLEET = "fleet-authorize"
APPS = "upgrade-machine-apps"
PYTEST = "clear-pytest-roots"
DEFENDER = "defender-exclusions"
SCHEDULER = "scheduler-log"
RECOVERY = [worker.WSL_KILL, worker.WSL_UPDATE, worker.WSL_LIST]
# Real NTFS and Win32: the local tier, which CI deselects and `scripts/e2e.py` runs nightly.
windows_only = pytest.mark.local


def listing(state: str) -> str:
    return f"\r\nSERVICE_NAME: WSLService \r\n        STATE              : 3  {state}  \r\n"


class Rig:
    """A temporary layout, and a `Machine` over a service that is stuck until it is killed."""

    def __init__(self, tmp_path: Path, stuck: bool = True, cured: bool = True):
        self.root = tmp_path / "devkit"
        self.spool = self.root / "requests"
        self.home = self.root / "elevated"
        self.spool.mkdir(parents=True)
        self.home.mkdir()
        (self.spool / worker.SENTINEL).touch()
        self.winget_settings = tmp_path / "systemprofile" / "settings.json"
        self.layout = worker.Layout(
            str(self.root),
            str(self.spool),
            str(self.home),
            winget_settings=str(self.winget_settings),
        )
        self.ran: list[tuple[str, ...]] = []
        self.timeouts: list[int] = []
        self.clock = NOW
        self.stuck = stuck
        self.cured = cured
        self.hung = False

    def run(self, argv, timeout):
        self.ran.append(tuple(argv))
        self.timeouts.append(timeout)
        if tuple(argv) == worker.WSL_KILL and self.cured:
            self.stuck = self.hung = False
        if tuple(argv) == worker.WSL_LIST and (self.stuck or self.hung):
            return worker.TIMED_OUT
        return 0

    def query(self, argv, timeout):
        assert tuple(argv) == worker.WSL_QUERY
        self.timeouts.append(timeout)
        return listing("STOP_PENDING" if self.stuck else "RUNNING")

    @property
    def machine(self):
        return worker.Machine(self.run, self.query, lambda: self.clock, lambda _s: None)

    def ask(self, verb: str = RESTART, content: bytes = b"") -> Path:
        path = self.spool / f"{verb}.request"
        path.write_bytes(content)
        return path

    def cycle(self):
        return worker.cycle(self.layout, self.machine)

    def fire(self) -> int:
        return worker.guarded(self.layout, self.machine)

    @property
    def killed(self) -> int:
        return self.ran.count(worker.WSL_KILL)

    @property
    def left(self) -> list[str]:
        return sorted(name for name in os.listdir(self.spool) if name != worker.SENTINEL)

    @property
    def results(self) -> dict:
        return json.loads((self.home / worker.RESULTS_NAME).read_text(encoding="utf-8"))


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_there_are_six_verbs_and_they_are_the_request_modules():
    assert list(worker.VERBS) == [RESTART, FLEET, APPS, PYTEST, DEFENDER, SCHEDULER]
    assert worker.VERBS.keys() == set(request.VERBS)


def test_the_layout_is_the_request_modules():
    assert worker.SPOOL == r"C:\ProgramData\devkit\requests" == request.SPOOL
    assert worker.HOME == r"C:\ProgramData\devkit\elevated" == request.HOME
    assert worker.REQUEST_SUFFIX == request.REQUEST_SUFFIX == ".request"
    assert worker.RESULTS_NAME == Path(request.RESULTS.replace("\\", "/")).name
    assert (worker.FAILED, worker.REFUSED) == (request.FAILED, request.REFUSED)


def test_the_copies_of_the_recovery_match_what_they_were_copied_from():
    """It cannot import them, and a worker drifting from `recover-wsl` is one nobody sees
    until the service sticks."""
    tasks = load_script("scripts/collector_tasks.py")
    maint = load_script("scripts/docker-maint.py")
    assert worker.WSL_SERVICE == tasks.WSL_QUERY[-1] == maint.WSL_SERVICE
    assert worker.WSL_QUERY[1:] == tasks.WSL_QUERY[1:]
    assert worker.WSL_SETTLE == tasks.WSL_SETTLE
    assert worker.SERVICE_STATE.pattern == tasks.SERVICE_STATE.pattern
    assert list(worker.WSL_KILL[1:]) == maint.WSL_KILL[1:]
    assert worker.WSL_SETTLED == maint.WSL_SETTLED
    assert worker.WSL_SETTLE_WAIT == maint.WSL_SETTLE_WAIT
    assert worker.WSL_ANSWER_TIMEOUT == maint.WSL_ANSWER_TIMEOUT
    assert worker.WSL_UPDATE_TIMEOUT == maint.WSL_UPDATE_TIMEOUT
    assert worker.TIMED_OUT == maint.TIMED_OUT


# --- 1. a fixed argv, and only an exact name selects a verb --------------------------


def test_a_stuck_service_gets_exactly_its_literal_argvs(rig):
    rig.ask()
    report = rig.cycle()
    assert rig.ran == RECOVERY
    assert not report.failed
    assert rig.left == []


@pytest.mark.parametrize(
    "argv",
    [
        worker.WSL_QUERY,
        worker.WSL_KILL,
        worker.WSL_LIST,
        worker.WSL_UPDATE,
        worker.WSL_INSTALLED,
    ],
)
def test_every_program_is_a_literal_absolute_path_under_system32(argv):
    """A bare `sc` would be found through the user's PATH or cwd, and `%SystemRoot%` is an
    environment value the user sets. Every argument is a literal for the same reason."""
    assert argv[0].startswith("C:\\Windows\\System32\\") and argv[0].endswith(".exe")
    assert all(isinstance(part, str) and "%" not in part for part in argv)


def test_the_argvs_are_data_built_from_constants():
    """No function builds one: each module-level `WSL_*` argv takes module constants."""
    names = {
        node.id
        for assign in TREE.body
        if isinstance(assign, ast.Assign)
        and getattr(assign.targets[0], "id", "")
        in {"WSL_QUERY", "WSL_KILL", "WSL_LIST", "WSL_UPDATE"}
        for node in ast.walk(assign.value)
        if isinstance(node, ast.Name)
    }
    assert names == {"SC", "TASKKILL", "WSL", "WSL_SERVICE"}


def test_a_requests_content_is_never_opened(rig, monkeypatch):
    """Not merely unused: a parser that looks at it is one bug from obeying it."""
    rig.ask(content=b"& calc.exe\n--service evil\n")
    opened: list[str] = []
    real_open, real_os_open = open, os.open

    def spy(file, *args, **kwargs):
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    def os_spy(path, *args, **kwargs):
        opened.append(str(path))
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", spy)
    monkeypatch.setattr(os, "open", os_spy)
    rig.cycle()
    assert rig.ran == RECOVERY, "it still ran"
    assert not [path for path in opened if "request" in Path(path).name], opened


def test_content_changes_nothing(tmp_path):
    def ran_with(content: bytes, name: str):
        rig = Rig(tmp_path / name)
        rig.ask(content=content)
        rig.cycle()
        return rig.ran

    assert ran_with(b"", "empty") == ran_with(b"--update --web-download", "hostile")


@pytest.mark.parametrize(
    "name",
    [
        "restart-wsl-service",
        "restart-wsl-service.req",
        "restart-wsl-service.request.txt",
        "restart-wsl-service.request.",
        "restart-wsl-service.request ",
        " restart-wsl-service.request",
        "RESTART-WSL-SERVICE.REQUEST",
        "reboot-when-idle.request",
        "restart-docker-service.request",
        "..\\restart-wsl-service.request",
        "../restart-wsl-service.request",
        "sub\\restart-wsl-service.request",
        "C:\\Windows\\restart-wsl-service.request",
        "\\\\?\\C:\\ProgramData\\devkit\\requests\\restart-wsl-service.request",
        "restart-wsl-service.request:evil",
        "restart-wsl-service.request::$DATA",
        "x:restart-wsl-service.request",
        "r\N{CYRILLIC SMALL LETTER IE}start-wsl-service.request",
        "restart\N{EN DASH}wsl-service.request",
        "restart-wsl-service.request\N{ZERO WIDTH SPACE}",
        "RESTAR~1.REQ",
        "NUL",
        "",
    ],
)
def test_only_the_exact_name_selects_a_verb(name):
    assert worker.verb_of(name) is None


def test_the_exact_name_does_select_it():
    assert worker.verb_of(f"{RESTART}.request") == RESTART


def test_anything_else_in_the_spool_is_deleted_logged_and_ignored(rig):
    (rig.spool / "whoami.request").write_bytes(b"x")
    (rig.spool / "restart-wsl-service.req").touch()
    (rig.spool / "notes.txt").touch()
    (rig.spool / "a-folder").mkdir()
    (rig.spool / "restart-wsl-service.request").mkdir()
    report = rig.cycle()
    assert rig.ran == [], "a directory with a verb's name is not a request"
    assert rig.left == []
    assert sum(line.endswith(": deleted") for line in report.lines) == 5
    assert "'whoami.request'" in " ".join(report.lines)
    assert not report.failed


def test_a_failed_delete_is_not_logged_as_deleted(rig, monkeypatch):
    (rig.spool / "junk").touch()
    monkeypatch.setattr(worker, "remove", lambda _entry: False)
    report = rig.cycle()
    assert report.lines == ["ignored 'junk': could not be deleted"]
    assert report.failed


def test_a_folder_with_something_in_it_stays_and_says_so(rig):
    """Never recursive: a walk could be sent through a junction swapped in under it."""
    folder = rig.spool / "full"
    folder.mkdir()
    (folder / "x").touch()
    report = rig.cycle()
    assert report.failed
    assert "could not be deleted" in report.lines[0]
    assert (folder / "x").exists()


def test_a_name_cannot_forge_a_log_line():
    assert "\n" not in worker.shown("x\nrestart-wsl-service: ok")
    assert len(worker.shown("y" * 10_000)) <= 120


@windows_only
def test_a_stream_on_a_valid_request_is_neither_read_nor_left(rig):
    path = rig.ask()
    with open(f"{path}:payload", "w", encoding="utf-8") as handle:
        handle.write("something else")
    rig.cycle()
    assert rig.ran == RECOVERY
    assert rig.left == []


@windows_only
def test_a_stream_named_like_a_request_selects_nothing(rig):
    host = rig.spool / "junk"
    host.touch()
    with open(f"{host}:restart-wsl-service.request", "w", encoding="utf-8") as handle:
        handle.write("x")
    with open(f"{rig.spool}:restart-wsl-service.request", "w", encoding="utf-8") as handle:
        handle.write("x")
    report = rig.cycle()
    assert rig.ran == []
    assert rig.left == []
    assert "'junk'" in " ".join(report.lines)


@windows_only
def test_a_name_win32_would_rewrite_is_that_name(rig):
    """`\\\\?\\` makes this entry reachable, and a Win32 path would strip its dot and hit
    the real request beside it."""
    real = rig.ask()
    dotted = "\\\\?\\" + str(rig.spool / "restart-wsl-service.request.")
    with open(dotted, "w", encoding="utf-8"):
        pass
    entries = {entry.name: entry for entry in worker.scan(str(rig.spool))}
    assert worker.remove(entries["restart-wsl-service.request."])
    assert real.exists()


# --- a read-only request cannot jam the spool --------------------------------------


@windows_only
def test_a_read_only_request_runs_and_goes(rig):
    """Review, 2026-11-06: `0o444` on the create needs nothing but `(WD)`, and a read-only
    file refuses a delete even to an administrator, so the verb never ran again."""
    path = "\\\\?\\" + str(rig.spool / f"{RESTART}.request")
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o444))
    assert os.stat(path).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    report = rig.cycle()
    assert rig.ran == RECOVERY
    assert rig.left == []
    assert not report.failed


@windows_only
def test_read_only_junk_goes_too(rig):
    path = "\\\\?\\" + str(rig.spool / "junk")
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o444))
    assert rig.cycle().lines == ["ignored 'junk': deleted"]
    assert rig.left == []


def test_the_attribute_is_only_cleared_on_a_plain_file(rig, monkeypatch):
    """A link's attribute call could land on what it names."""
    cleared = []
    monkeypatch.setattr(worker, "clear_readonly", cleared.append)
    plain = rig.spool / "a"
    plain.touch()
    assert worker.remove(worker.Entry("a", str(plain), regular=True, directory=False))
    link = rig.spool / "b"
    link.touch()
    assert worker.remove(worker.Entry("b", str(link), regular=False, directory=False))
    assert cleared == [str(plain)]


def test_off_windows_clearing_the_attribute_touches_nothing(tmp_path, monkeypatch):
    held = tmp_path / "a"
    held.touch()
    held.chmod(0o444)
    monkeypatch.setattr(worker.sys, "platform", "linux")
    worker.clear_readonly(str(held))
    assert not held.stat().st_mode & stat.S_IWRITE
    held.chmod(0o666)


# --- 2. no command, path, environment or parameter from an unelevated process ------


def test_main_takes_nothing():
    main = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    assert not main.args.args and not main.args.posonlyargs and not main.args.kwonlyargs


@pytest.mark.parametrize(
    ("owner", "attribute"),
    [
        ("sys", "argv"),
        ("os", "environ"),
        ("os", "getenv"),
        ("os", "environb"),
        ("os", "getcwd"),
        ("os", "expanduser"),
        ("path", "expanduser"),
        ("path", "expandvars"),
        ("Path", "home"),
    ],
)
def test_nothing_reads_the_callers_world(owner, attribute):
    """The task runs with the user's environment, so each of these is unelevated input."""
    for node in ast.walk(TREE):
        if isinstance(node, ast.Attribute) and node.attr == attribute:
            assert getattr(node.value, "id", getattr(node.value, "attr", "")) != owner


def test_no_builtin_takes_input():
    called = {
        node.func.id
        for node in ast.walk(TREE)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert not called & {"input", "eval", "exec", "compile", "__import__"}


def test_no_shell_anywhere():
    for node in ast.walk(TREE):
        if isinstance(node, ast.keyword) and node.arg == "shell":
            pytest.fail("a shell would parse an argument")


@pytest.mark.parametrize("spawn", ["run_step", "query_step"])
def test_a_child_gets_the_fixed_environment_not_this_one(monkeypatch, spawn):
    monkeypatch.setenv("PATH", r"C:\evil")
    monkeypatch.setenv("SystemRoot", r"C:\evil")
    monkeypatch.setenv("TEMP", r"C:\evil")
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs, argv=argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(worker.subprocess, "run", fake_run)
    getattr(worker, spawn)((worker.SC, "query", "x"), 5)
    assert seen["env"] == worker.CHILD_ENV
    assert seen["cwd"] == worker.SYSTEM32
    assert seen["stdin"] == subprocess.DEVNULL
    assert seen["timeout"] == 5
    assert "shell" not in seen


def test_the_update_downloads_only_into_the_admin_only_folder():
    assert worker.CHILD_ENV["TEMP"] == worker.CHILD_ENV["TMP"] == worker.SCRATCH
    assert worker.SCRATCH.startswith(worker.HOME)


def test_a_step_captures_nothing_so_a_grandchild_cannot_outlast_its_timeout(monkeypatch):
    """A killed `wsl.exe` whose child still holds a pipe would hold the wait open."""
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(worker.subprocess, "run", fake_run)
    worker.run_step(worker.WSL_LIST, 5)
    assert seen["stdout"] == seen["stderr"] == subprocess.DEVNULL


def test_a_timeout_and_a_spawn_failure_are_told_apart(monkeypatch):
    def expired(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 5)

    def refused(*_a, **_k):
        raise OSError("no")

    monkeypatch.setattr(worker.subprocess, "run", expired)
    assert worker.run_step(worker.WSL_LIST, 5) == worker.TIMED_OUT
    assert worker.query_step(worker.WSL_QUERY, 5) == ""
    monkeypatch.setattr(worker.subprocess, "run", refused)
    assert worker.run_step(worker.WSL_LIST, 5) == worker.SPAWN_FAILED
    assert worker.query_step(worker.WSL_QUERY, 5) == ""


def test_the_worker_imports_nothing_of_ours():
    """It runs from a copy under an interpreter with no devkit on its path."""
    imported = set()
    for node in ast.walk(TREE):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported - sys.stdlib_module_names == set()


# --- 3. the reparse points of a spool the user can write ---------------------------


@windows_only
def test_a_spool_that_is_a_junction_is_refused_and_its_target_untouched(tmp_path):
    """The attack that matters: "delete anything else" pointed at a system folder."""
    import _winapi

    rig = Rig(tmp_path / "rig")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious.dll").touch()
    os.unlink(rig.spool / worker.SENTINEL)
    os.rmdir(rig.spool)
    _winapi.CreateJunction(str(victim), str(rig.spool))
    report = rig.cycle()
    assert report.failed
    assert (victim / "precious.dll").exists()
    assert rig.ran == []


@windows_only
def test_a_junction_in_the_spool_goes_and_its_target_stays(rig, tmp_path):
    import _winapi

    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious.dll").touch()
    _winapi.CreateJunction(str(victim), str(rig.spool / "restart-wsl-service.request"))
    report = rig.cycle()
    assert rig.ran == [], "a reparse point with a verb's name is not a request"
    assert rig.left == []
    assert (victim / "precious.dll").exists()
    assert not report.failed


def test_an_entry_that_is_not_a_regular_file_never_runs(rig, monkeypatch):
    """A symlink wearing a verb's name, as `scan` reports it. Portable, since creating a
    real one takes a privilege most tokens lack; the junction above is the real thing."""
    gone = []
    link = worker.Entry("restart-wsl-service.request", "x", regular=False, directory=False)
    monkeypatch.setattr(worker, "scan", lambda _spool: [link])
    monkeypatch.setattr(worker, "remove", lambda entry: gone.append(entry) or True)
    rig.cycle()
    assert rig.ran == []
    assert gone == [link]


def test_a_directory_carrying_the_reparse_flag_is_not_plain(monkeypatch):
    """What `cycle` refuses a spool on, whichever kind of link it is."""

    class Info:
        st_mode = stat.S_IFDIR
        st_file_attributes = stat.FILE_ATTRIBUTE_REPARSE_POINT

    monkeypatch.setattr(worker.os, "lstat", lambda _path: Info())
    assert not worker.plain_directory("x")


def test_a_missing_spool_is_refused_and_says_so_to_the_pass(tmp_path):
    rig = Rig(tmp_path)
    os.unlink(rig.spool / worker.SENTINEL)
    os.rmdir(rig.spool)
    assert rig.fire() == 1
    assert rig.results[worker.WORKER]["result"] == worker.REFUSED


def test_the_sentinel_stays_and_runs_nothing(rig):
    assert rig.cycle().lines == []
    assert (rig.spool / worker.SENTINEL).exists()


def test_nothing_is_deleted_by_a_walk():
    """`shutil.rmtree` and `os.walk` are path-based, so a swap under them escapes."""
    assert "shutil" not in SOURCE
    assert "os.walk" not in SOURCE


# --- 4. it writes only under `ROOT` ------------------------------------------------


def test_a_full_cycle_writes_only_in_its_folder(rig):
    rig.ask()
    before = set(rig.root.parent.iterdir())
    assert rig.fire() == 0
    assert set(rig.root.parent.iterdir()) == before
    assert {path.name for path in rig.home.iterdir()} == {
        worker.LOG_NAME,
        worker.LIMITS_NAME,
        worker.RESULTS_NAME,
    }


def test_every_path_literal_is_its_own_folder_or_the_system():
    literals = {
        node.value
        for node in ast.walk(TREE)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.match(r"^[A-Za-z]:\\", node.value)
    }
    # `C:\Users`, which only `clear-pytest-roots` reads, and only to take a stranded
    # pytest root out of it (the module docstring's fourth verb).
    assert literals == {
        worker.ROOT,
        r"C:\Windows\System32",
        r"C:\Windows",
        r"C:\ProgramData",
        r"C:\Program Files",
        r"C:\Users",
    }


def test_the_worker_never_starts_docker_desktop_or_the_cli():
    """Desktop would run its backend elevated, and `docker` loads plugins from `~/.docker`."""
    assert not re.search(r"Docker Desktop\.exe|docker\.exe", SOURCE.split('"""', 2)[2])


# --- 5. a healthy service is left alone ---------------------------------------------


def test_a_healthy_service_is_left_alone_and_that_is_logged(tmp_path):
    rig = Rig(tmp_path, stuck=False)
    rig.ask()
    assert rig.fire() == 0
    assert worker.WSL_KILL not in rig.ran
    assert worker.WSL_UPDATE not in rig.ran
    assert rig.left == [], "the request is answered, not held"
    assert "healthy; left alone" in (rig.home / worker.LOG_NAME).read_text(encoding="utf-8")
    assert rig.results[RESTART]["result"] == worker.HEALTHY


def test_a_healthy_service_spends_no_window(tmp_path):
    rig = Rig(tmp_path, stuck=False)
    rig.ask()
    rig.cycle()
    assert not (rig.home / worker.LIMITS_NAME).exists()
    rig.stuck = True
    rig.ask()
    rig.cycle()
    assert rig.killed == 1


@pytest.mark.parametrize(
    ("states", "code", "unhealthy"),
    [
        (["RUNNING"], 0, ""),
        (["STOPPED"], 0, ""),
        ([""], 0, ""),
        (["RUNNING"], 1, ""),
        (["RUNNING"], worker.SPAWN_FAILED, ""),
        (["START_PENDING", "RUNNING"], 0, ""),
        (["STOP_PENDING", "STOPPED"], 0, ""),
        (["STOP_PENDING", "STOP_PENDING"], 0, "WSLService is stuck in STOP_PENDING"),
        (["START_PENDING", "START_PENDING"], 0, "WSLService is stuck in START_PENDING"),
        (
            ["RUNNING"],
            worker.TIMED_OUT,
            "WSLService is RUNNING and wsl --list does not answer",
        ),
        (
            [""],
            worker.TIMED_OUT,
            "WSLService is in an unknown state and wsl --list does not answer",
        ),
    ],
)
def test_what_reads_as_unhealthy(states, code, unhealthy):
    """`docker-maint.wsl_stuck`'s verdicts: a start in progress is not stuck, and only
    silence is hung, since any exit code is WSL answering."""
    answers = iter(states)
    pauses = []
    machine = worker.Machine(
        lambda argv, timeout: code,
        lambda argv, timeout: listing(next(answers)),
        lambda: NOW,
        pauses.append,
    )
    assert worker.wsl_unhealthy(machine) == unhealthy
    if len(states) == 2:
        assert pauses == [worker.WSL_SETTLE]


def test_each_query_has_a_bound(rig):
    rig.stuck = False
    rig.hung = True
    assert worker.wsl_unhealthy(rig.machine)
    assert sorted(rig.timeouts) == [worker.QUERY_TIMEOUT, worker.WSL_ANSWER_TIMEOUT]


def test_nothing_in_the_health_check_changes_anything(tmp_path):
    rig = Rig(tmp_path, stuck=False)
    worker.wsl_unhealthy(rig.machine)
    assert rig.ran == [worker.WSL_LIST]
    assert "--list" in worker.WSL_LIST and "--quiet" in worker.WSL_LIST


# --- 6. a rate limit, kept where a loop cannot reset it -----------------------------


def test_the_limit_is_six_hours():
    assert worker.RESTART_EVERY == 6 * 60 * 60
    assert worker.VERBS[RESTART].every == worker.RESTART_EVERY


def test_a_loop_restarts_once_while_the_service_stays_stuck(tmp_path):
    """An unelevated bug writing the request every cycle for most of the limit, on a
    service the restart did not cure."""
    rig = Rig(tmp_path, cured=False)
    for _cycle in range(60):
        rig.ask()
        rig.cycle()
        rig.clock += 300
    assert rig.killed == 1


def test_it_runs_again_once_the_window_has_passed(tmp_path):
    rig = Rig(tmp_path, cured=False)
    rig.ask()
    rig.cycle()
    rig.clock += worker.RESTART_EVERY
    rig.ask()
    rig.cycle()
    assert rig.killed == 2


def test_a_limited_request_is_dropped_and_reported_refused(tmp_path):
    """Held, a restart would fire hours later into whatever is running by then."""
    rig = Rig(tmp_path, cured=False)
    rig.ask()
    rig.cycle()
    rig.ran.clear()
    rig.clock += 60
    rig.ask()
    assert rig.fire() == 0, "a refusal is not the job failing"
    assert worker.WSL_KILL not in rig.ran
    assert rig.left == []
    held = rig.results[RESTART]
    assert held["result"] == worker.REFUSED
    assert held["detail"] == "WSLService is stuck in STOP_PENDING, inside its 6-hour rate limit"


def test_the_limit_is_kept_in_the_admin_only_folder_across_runs(tmp_path):
    rig = Rig(tmp_path, cured=False)
    rig.ask()
    rig.cycle()
    saved = json.loads((rig.home / worker.LIMITS_NAME).read_text(encoding="utf-8"))
    assert saved == {RESTART: NOW}
    assert worker.LIMITS_NAME not in os.listdir(rig.spool)
    rig.ran.clear()
    rig.clock += 60
    rig.ask()
    worker.cycle(rig.layout, rig.machine)
    assert worker.WSL_KILL not in rig.ran, "a new process read the same window"


@pytest.mark.parametrize("broken", ["not json", "[1]", '{"restart-wsl-service": "soon"}'])
def test_a_broken_record_fails_closed_for_one_window(tmp_path, broken):
    rig = Rig(tmp_path, cured=False)
    (rig.home / worker.LIMITS_NAME).write_text(broken, encoding="utf-8")
    rig.ask()
    rig.cycle()
    assert rig.killed == 0, "unreadable reads as just ran"
    rig.clock += worker.RESTART_EVERY
    rig.ask()
    rig.cycle()
    assert rig.killed == 1, "and it heals, rather than locking the verb for good"


def test_a_clock_set_back_does_not_open_the_window():
    assert worker.limited(NOW + 1000, 60, NOW)
    assert not worker.limited(None, 60, NOW)
    assert not worker.limited(NOW - 60, 60, NOW)


def test_a_window_that_cannot_be_saved_means_it_does_not_run(rig, monkeypatch):
    def refused(*_a, **_k):
        raise PermissionError("no")

    monkeypatch.setattr(worker, "write_limits", refused)
    rig.ask()
    assert rig.fire() == 1
    assert rig.killed == 0
    assert rig.results[RESTART]["result"] == worker.REFUSED


def test_a_broken_record_that_will_not_rewrite_runs_nothing(rig, monkeypatch):
    def refused(*_a, **_k):
        raise PermissionError("no")

    (rig.home / worker.LIMITS_NAME).write_text("not json", encoding="utf-8")
    monkeypatch.setattr(worker, "write_limits", refused)
    rig.ask()
    with pytest.raises(PermissionError):
        rig.cycle()
    assert rig.killed == 0


def test_the_window_is_saved_before_anything_runs(rig):
    """So a run that dies half way leaves the verb spent, not ready to go again."""
    seen = []

    def run(argv, timeout):
        if tuple(argv) == worker.WSL_KILL:
            seen.append(json.loads((rig.home / worker.LIMITS_NAME).read_text(encoding="utf-8")))
        return 0

    machine = worker.Machine(run, rig.query, lambda: NOW, lambda _s: None)
    rig.ask()
    worker.cycle(rig.layout, machine)
    assert seen == [{RESTART: NOW}]


def test_a_request_that_will_not_delete_does_not_run(rig, monkeypatch):
    """Or it would run again every window, for as long as it would not go."""
    monkeypatch.setattr(worker, "remove", lambda _entry: False)
    rig.ask()
    assert rig.fire() == 1
    assert rig.killed == 0
    assert rig.results[RESTART]["detail"] == "its request could not be deleted"


# --- 7. the recovery, and what the pass hears ----------------------------------------


def test_the_recovery_runs_in_recover_wsls_order(rig):
    """End it, wait for it, then update, so Windows Update has nothing left to retry."""
    rig.ask()
    rig.cycle()
    assert rig.ran == [worker.WSL_KILL, worker.WSL_UPDATE, worker.WSL_LIST]


def test_the_update_gets_recover_wsls_timeout(rig):
    rig.ask()
    rig.cycle()
    assert worker.WSL_UPDATE_TIMEOUT in rig.timeouts


def test_it_polls_until_the_service_settles(rig):
    """Up to `WSL_SETTLE_WAIT`, and no further: it goes on to the update regardless."""
    states = iter(["STOP_PENDING", "STOP_PENDING", "STOPPED"])
    pauses = []
    machine = worker.Machine(
        rig.run, lambda argv, timeout: listing(next(states)), lambda: NOW, pauses.append
    )
    worker.wsl_recover(machine)
    assert pauses == [worker.WSL_POLL, worker.WSL_POLL]


def test_a_service_that_never_settles_is_bounded(tmp_path):
    rig = Rig(tmp_path, cured=False)
    pauses = []
    machine = worker.Machine(rig.run, rig.query, lambda: NOW, pauses.append)
    recovered, lines = worker.wsl_recover(machine)
    assert sum(pauses) == worker.WSL_SETTLE_WAIT
    assert not recovered
    assert "WSLService after the kill: STOP_PENDING" in lines


def test_a_recovered_run_is_reported(rig):
    rig.ask()
    assert rig.fire() == 0
    assert rig.results[RESTART]["result"] == worker.RECOVERED


def test_a_failed_run_is_the_exit_code_and_lasts_past_it(tmp_path):
    """The next fire overwrites the exit code; the pass reads `RESULTS`."""
    rig = Rig(tmp_path, cured=False)
    rig.ask()
    assert rig.fire() == 1
    held = rig.results[RESTART]
    assert held["result"] == worker.FAILED
    assert held["detail"] == (
        "WSLService is stuck in STOP_PENDING, and a restart did not bring it back"
    )
    assert rig.fire() == 0
    assert rig.results[RESTART]["result"] == worker.FAILED, "a quiet fire does not clear it"


def test_a_failed_update_alone_is_not_a_failed_recovery(tmp_path):
    """`recover-wsl` judges by whether WSL answers, and offline the update just fails."""
    rig = Rig(tmp_path)
    real = rig.run
    machine = worker.Machine(
        lambda argv, timeout: 5 if tuple(argv) == worker.WSL_UPDATE else real(argv, timeout),
        rig.query,
        lambda: NOW,
        lambda _s: None,
    )
    assert worker.wsl_recover(machine)[0] is True


def test_a_wsl_that_cannot_be_started_afterwards_is_not_recovered(rig):
    real = rig.run
    machine = worker.Machine(
        lambda argv, timeout: (
            worker.SPAWN_FAILED if tuple(argv) == worker.WSL_LIST else real(argv, timeout)
        ),
        rig.query,
        lambda: NOW,
        lambda _s: None,
    )
    assert worker.wsl_recover(machine)[0] is False


def test_a_result_is_written_only_when_it_changed(rig):
    rig.fire()
    first = (rig.home / worker.RESULTS_NAME).stat().st_mtime_ns
    held = rig.results
    rig.clock += 300
    rig.fire()
    assert rig.results == held
    assert (rig.home / worker.RESULTS_NAME).stat().st_mtime_ns == first


def test_a_result_the_pass_can_read_is_what_is_written(rig):
    rig.ask()
    rig.fire()
    read = request.results(str(rig.home / worker.RESULTS_NAME))
    assert read[RESTART] == (worker.RECOVERED, "answers again")
    assert read[worker.WORKER][0] == worker.HEALTHY


# --- the run -----------------------------------------------------------------------


def test_a_crash_is_logged_and_left_to_be_the_exit_code(rig, monkeypatch):
    def boom(*_a):
        raise RuntimeError("the unexpected")

    monkeypatch.setattr(worker, "cycle", boom)
    with pytest.raises(RuntimeError):
        worker.guarded(rig.layout, rig.machine)
    assert "the unexpected" in (rig.home / worker.LOG_NAME).read_text(encoding="utf-8")
    assert rig.results[worker.WORKER]["detail"] == "it crashed: RuntimeError"


def test_a_log_that_cannot_be_written_is_a_failure(rig, monkeypatch):
    def refused(*_a, **_k):
        raise OSError("no")

    monkeypatch.setattr(worker, "append_log", refused)
    assert rig.fire() == 1


def test_a_quiet_cycle_leaves_no_log(rig):
    assert rig.fire() == 0
    assert not (rig.home / worker.LOG_NAME).exists()


def test_the_log_is_bounded_and_keeps_the_newest_line(tmp_path):
    log = str(tmp_path / "worker.log")
    for index in range(50):
        worker.append_log(log, [f"line {index} " + "x" * 40], NOW, keep=200)
    text = Path(log).read_text(encoding="utf-8")
    assert len(text) <= 200
    assert "line 49 " in text
    assert text.startswith("20"), "cut at a line, not inside one"


def test_a_plain_directory_is_not_a_file_or_nothing(tmp_path):
    (tmp_path / "f").touch()
    assert worker.plain_directory(str(tmp_path))
    assert not worker.plain_directory(str(tmp_path / "f"))
    assert not worker.plain_directory(str(tmp_path / "absent"))


def test_a_reparse_flag_is_read_off_the_attributes():
    class Info:
        st_file_attributes = stat.FILE_ATTRIBUTE_REPARSE_POINT

    assert worker.is_reparse(Info())


def test_it_says_windows_only_and_exits_clean_elsewhere(monkeypatch, capsys):
    monkeypatch.setattr(worker.os, "name", "posix")
    assert worker.main() == 0
    assert "Windows-only" in capsys.readouterr().out


@windows_only
def test_the_fixed_environment_is_enough_for_the_health_check_here():
    """Read-only, under exactly what a child is given. `wsl --update` is not run here: it
    changes the machine, and that it works under `CHILD_ENV` is unproven until a real run."""
    assert worker.service_state(worker.query_step(worker.WSL_QUERY, worker.QUERY_TIMEOUT))
    assert worker.run_step(worker.WSL_LIST, worker.WSL_ANSWER_TIMEOUT) == 0
    for program in (worker.SC, worker.TASKKILL, worker.WSL):
        assert os.path.isfile(program)


# --- the pieces a cycle is built from ------------------------------------------------


def test_a_report_collects_lines_failure_and_each_subjects_latest_result():
    report = worker.Report()
    report.say("first")
    assert not report.failed
    report.result(RESTART, worker.HEALTHY, "left alone")
    other = worker.Report()
    other.say("second", failed=True)
    other.result(RESTART, worker.FAILED, "why")
    other.result(worker.WORKER, worker.HEALTHY, "")
    report.absorb(other)
    assert report.lines == ["first", "second"]
    assert report.failed, "a failure absorbed is not forgotten"
    assert report.results == {RESTART: (worker.FAILED, "why"), worker.WORKER: (worker.HEALTHY, "")}
    report.absorb(worker.Report())
    assert report.failed


def test_the_service_state_is_read_with_its_own_query_and_bound():
    seen = []

    def query(argv, timeout):
        seen.append((tuple(argv), timeout))
        return listing("STOP_PENDING")

    machine = worker.Machine(lambda _a, _t: pytest.fail("ran"), query)
    assert worker.wsl_state(machine) == "STOP_PENDING"
    assert seen == [(worker.WSL_QUERY, worker.QUERY_TIMEOUT)]


def test_a_query_that_said_nothing_is_no_state():
    machine = worker.Machine(lambda _a, _t: 0, lambda _a, _t: "")
    assert worker.wsl_state(machine) == ""


def test_verbatim_turns_win32_name_rewriting_off_only_on_windows(monkeypatch):
    path = r"C:\ProgramData\devkit\requests"
    monkeypatch.setattr(worker.os, "name", "nt")
    rewritten = worker.verbatim(path)
    already = worker.verbatim("\\\\?\\" + path)
    monkeypatch.setattr(worker.os, "name", "posix")
    elsewhere = worker.verbatim(path)
    monkeypatch.undo()
    assert rewritten == "\\\\?\\" + path
    assert already == "\\\\?\\" + path, "never prefixed twice"
    assert elsewhere == path


def test_json_is_replaced_whole_and_leaves_no_temporary(tmp_path):
    path = str(tmp_path / "x.json")
    worker.write_json(path, {"a": 1})
    worker.write_json(path, {"b": 2})
    assert json.loads(Path(path).read_text(encoding="utf-8")) == {"b": 2}
    assert os.listdir(tmp_path) == ["x.json"]


def test_limits_written_are_the_limits_read(tmp_path):
    path = str(tmp_path / worker.LIMITS_NAME)
    worker.write_limits(path, {RESTART: NOW})
    assert worker.read_limits(path, NOW + 5) == {RESTART: NOW}


def test_no_limits_record_is_no_window_spent(tmp_path):
    path = tmp_path / worker.LIMITS_NAME
    assert worker.read_limits(str(path), NOW) == {}
    assert not path.exists(), "nothing to rewrite"


def test_a_limits_record_that_will_not_read_is_every_verb_just_run(tmp_path):
    path = tmp_path / worker.LIMITS_NAME
    path.write_text("not json", encoding="utf-8")
    verbs = (RESTART, FLEET, APPS, PYTEST, DEFENDER, SCHEDULER)
    every = dict.fromkeys(verbs, NOW)
    assert set(worker.VERBS) == set(every)
    assert worker.read_limits(str(path), NOW) == every
    assert json.loads(path.read_text(encoding="utf-8")) == every, "and rewritten"


def test_results_are_written_only_for_a_subject_that_changed(tmp_path):
    path = tmp_path / worker.RESULTS_NAME
    worker.write_results(str(path), {RESTART: (worker.FAILED, "why")}, NOW)
    worker.write_results(str(path), {RESTART: (worker.FAILED, "why")}, NOW + 300)
    held = json.loads(path.read_text(encoding="utf-8"))
    assert held == {RESTART: {"result": worker.FAILED, "detail": "why", "at": NOW}}
    worker.write_results(str(path), {worker.WORKER: (worker.HEALTHY, "")}, NOW + 600)
    held = json.loads(path.read_text(encoding="utf-8"))
    assert held[RESTART]["at"] == NOW, "another subject is kept as it was"
    assert held[worker.WORKER] == {"result": worker.HEALTHY, "detail": "", "at": NOW + 600}


def test_nothing_new_writes_no_results_file(tmp_path):
    path = tmp_path / worker.RESULTS_NAME
    worker.write_results(str(path), {}, NOW)
    assert not path.exists()


@pytest.mark.parametrize("text", ["not json", "[1]"])
def test_a_results_file_that_will_not_read_is_started_again(tmp_path, text):
    path = tmp_path / worker.RESULTS_NAME
    path.write_text(text, encoding="utf-8")
    worker.write_results(str(path), {RESTART: (worker.HEALTHY, "left alone")}, NOW)
    assert json.loads(path.read_text(encoding="utf-8")) == {
        RESTART: {"result": worker.HEALTHY, "detail": "left alone", "at": NOW}
    }


def entry_for(path: Path):
    return worker.Entry(path.name, str(path), regular=True, directory=False)


def test_serving_a_stuck_service_spends_the_window_then_recovers(rig):
    limits: dict[str, float] = {}
    request_file = rig.ask()
    report = worker.serve(entry_for(request_file), RESTART, limits, rig.layout, rig.machine)
    assert report.results == {RESTART: (worker.RECOVERED, "answers again")}
    assert not report.failed
    assert limits == {RESTART: NOW}
    assert json.loads((rig.home / worker.LIMITS_NAME).read_text(encoding="utf-8")) == limits
    assert not request_file.exists()
    assert report.lines[0] == f"{RESTART}: WSLService is stuck in STOP_PENDING"


def test_serving_a_healthy_service_spends_nothing(tmp_path):
    rig = Rig(tmp_path, stuck=False)
    limits: dict[str, float] = {}
    request_file = rig.ask()
    report = worker.serve(entry_for(request_file), RESTART, limits, rig.layout, rig.machine)
    assert report.results == {RESTART: (worker.HEALTHY, "left alone")}
    assert limits == {}
    assert not request_file.exists()


def test_serving_inside_the_window_refuses_and_runs_nothing(rig):
    limits = {RESTART: NOW - 60}
    report = worker.serve(entry_for(rig.ask()), RESTART, limits, rig.layout, rig.machine)
    assert report.results[RESTART][0] == worker.REFUSED
    assert rig.killed == 0
    assert limits == {RESTART: NOW - 60}


def test_serving_a_verb_runs_its_own_recovery_and_reports_its_failure(rig, monkeypatch):
    """Whatever the verb: the order is the same, and a recovery that did not take fails."""
    tried = []

    def recover(machine, layout):
        tried.append(machine)
        return False, ["tried once"]

    verb = worker.Verb(lambda _machine, _layout: "it is sick", recover, 60)
    monkeypatch.setitem(worker.VERBS, "probe", verb)
    limits: dict[str, float] = {}
    request_file = rig.spool / "probe.request"
    request_file.touch()
    report = worker.serve(entry_for(request_file), "probe", limits, rig.layout, rig.machine)
    assert len(tried) == 1
    assert report.lines == ["probe: it is sick", "probe: tried once"]
    assert report.failed
    assert report.results == {
        "probe": (worker.FAILED, "it is sick, and a restart did not bring it back")
    }
    assert limits == {"probe": NOW}
    assert verb.every == 60


# --- the second verb: fleet-authorize --------------------------------------------------

PEER, OTHER = "desktop-far", "desktop-other"
PEER_IP = "100.64.0.2"


def ed_key(fill: int = 1) -> str:
    import base64

    blob = worker.ED25519_BLOB + bytes([fill]) * 32
    return f"ssh-ed25519 {base64.b64encode(blob).decode()}"


def record_body(host: str, key: str, address: str = PEER_IP) -> str:
    payload = json.dumps({"host": host, "user": "alexa", "key": key, "address": address})
    return f"{payload}\n\nnonce abc\n"


class FleetRig(Rig):
    """A `Rig` whose git serves `records` and whose Tailscale lists `peers`."""

    def __init__(self, tmp_path: Path):
        super().__init__(tmp_path)
        self.ssh = tmp_path / "ssh"
        self.ssh.mkdir()
        self.layout = worker.Layout(str(self.root), str(self.spool), str(self.home), str(self.ssh))
        self.records: dict[str, str] = {PEER: record_body(PEER, ed_key())}
        self.peers: dict[str, list[str]] = {PEER: [PEER_IP, "fd7a::2"]}
        self.git_calls: list[tuple[str, ...]] = []
        self.fetch_fails = False

    def git(self, argv, timeout):
        argv = tuple(argv)
        self.git_calls.append(argv)
        assert argv[0] == worker.GIT
        if "init" in argv:
            Path(argv[-1]).mkdir()
            return ""
        if "fetch" in argv:
            assert worker.FLEET_ORIGIN in argv
            return None if self.fetch_fails else ""
        return "".join(f"{worker.FLEET_REFS}{h}\0{body}\0\n" for h, body in self.records.items())

    def query(self, argv, timeout):
        if tuple(argv) == worker.TAILSCALE_STATUS:
            peers = {
                f"n{i}": {"HostName": host.upper(), "TailscaleIPs": ips}
                for i, (host, ips) in enumerate(self.peers.items())
            }
            return json.dumps({"Self": {"HostName": "HERE"}, "Peer": peers})
        return super().query(argv, timeout)

    @property
    def machine(self):
        return worker.Machine(self.run, self.query, lambda: self.clock, lambda _s: None, self.git)

    @property
    def keys(self) -> str:
        path = self.ssh / worker.ADMIN_KEYS_NAME
        return path.read_bytes().decode("utf-8") if path.exists() else ""

    @property
    def seen(self) -> dict:
        return json.loads((self.home / worker.FLEET_SEEN_NAME).read_text(encoding="utf-8"))


@pytest.fixture
def fleet(tmp_path):
    return FleetRig(tmp_path)


def test_fleet_programs_are_literal_paths_and_the_origin_is_devkits():
    assert worker.GIT == r"C:\Program Files\Git\cmd\git.exe"
    assert worker.TAILSCALE == r"C:\Program Files\Tailscale\tailscale.exe"
    assert worker.ICACLS == r"C:\Windows\System32\icacls.exe"
    assert worker.SSH_DIR == r"C:\ProgramData\ssh"
    sync = load_script("scripts/sync-devkit.py")
    assert worker.FLEET_ORIGIN == f"{sync.DEVKIT_REPO}.git"
    fleet_ssh = load_script("scripts/fleet_ssh.py")
    assert worker.FLEET_REFS == fleet_ssh.FLEET
    assert worker.ADMIN_KEYS_NAME == fleet_ssh.ADMIN_KEYS


def test_git_runs_with_no_user_config_and_no_prompt(monkeypatch):
    monkeypatch.setenv("HOME", r"C:\evil")
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "out", "")

    monkeypatch.setattr(worker.subprocess, "run", fake_run)
    assert worker.git_step((worker.GIT, "--version"), 5) == "out"
    assert seen["env"] == worker.GIT_ENV and seen["env"]["HOME"] == worker.SCRATCH
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0" and seen["cwd"] == worker.SYSTEM32
    monkeypatch.setattr(
        worker.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, 1, "", "")
    )
    assert worker.git_step((worker.GIT, "fetch"), 5) is None


@pytest.mark.parametrize(
    "bad",
    [
        f'command="evil" {ed_key()}',
        f"{ed_key()}\nssh-ed25519 AAAA",
        f"{ed_key()} two words",
        "ssh-rsa " + ed_key().split()[1],
        "ssh-ed25519 notbase64!!",
        "ssh-ed25519 " + __import__("base64").b64encode(b"\0\0\0\x07ssh-rsa" + bytes(40)).decode(),
        3,
    ],
)
def test_only_one_bare_ed25519_key_is_a_key(bad):
    assert worker.ed25519_key(bad) == ""


def test_a_bare_key_with_or_without_a_comment_is_one():
    assert worker.ed25519_key(ed_key()) == ed_key()
    assert worker.ed25519_key(f"{ed_key()} me@far") == ed_key()


def test_a_record_counts_only_for_a_peer_at_the_address_it_claims():
    records = {
        PEER: (ed_key(1), PEER_IP),
        OTHER: (ed_key(2), "100.64.0.3"),
        "desktop-moved": (ed_key(3), "100.64.0.9"),
        "desktop-badkey": (f"from=x {ed_key(4)}", "100.64.0.4"),
    }
    peers = {
        PEER: frozenset({PEER_IP}),
        "desktop-moved": frozenset({"100.64.0.8"}),
        "desktop-badkey": frozenset({"100.64.0.4"}),
    }
    keys, refused = worker.admitted(records, peers)
    assert keys == {PEER: ed_key(1)}
    assert refused[OTHER] == "not a peer on this tailnet"
    assert "address" in refused["desktop-moved"] and "key" in refused["desktop-badkey"]


def test_a_record_naming_another_host_than_its_ref_is_dropped():
    listing = (
        f"{worker.FLEET_REFS}{PEER}\0{record_body(OTHER, ed_key())}\0\n"
        f"refs/heads/main\0{record_body(PEER, ed_key())}\0\n"
        f"{worker.FLEET_REFS}{OTHER}\0{record_body(OTHER, ed_key(2), '100.64.0.3')}\0\n"
    )
    assert worker.fleet_records(listing) == {OTHER: (ed_key(2), "100.64.0.3")}


def test_tailnet_peers_leaves_this_machine_out():
    status = json.dumps(
        {
            "Self": {"HostName": "HERE", "TailscaleIPs": ["100.64.0.1"]},
            "Peer": {"a": {"HostName": "Desktop-Far", "TailscaleIPs": [PEER_IP]}},
        }
    )
    assert worker.tailnet_peers(status) == {PEER: frozenset({PEER_IP})}
    assert worker.tailnet_peers("not json") == {}


def test_a_missing_key_is_added_with_its_acl_and_the_receipt_written(fleet):
    fleet.ask(FLEET)
    assert fleet.fire() == 0
    assert f"{ed_key()} devkit-fleet:{PEER}\r\n" == fleet.keys
    acl = [argv for argv in fleet.ran if argv[0] == worker.ICACLS]
    assert acl and acl[0][1] == fleet.layout.admin_keys and "/inheritance:r" in acl[0]
    assert fleet.results[FLEET]["result"] == worker.RECOVERED
    assert fleet.seen["keys"] == [ed_key()]
    assert fleet.left == []


def test_keys_are_only_added_never_removed_or_rewritten(fleet):
    held = "ssh-rsa AAAAB3old someone\r\n# a note\r\nssh-ed25519 AAAAothers"
    (fleet.ssh / worker.ADMIN_KEYS_NAME).write_text(held, encoding="utf-8", newline="")
    fleet.ask(FLEET)
    fleet.fire()
    assert fleet.keys.startswith(held + "\r\n")
    assert fleet.keys.endswith(f"{ed_key()} devkit-fleet:{PEER}\r\n")
    assert not [argv for argv in fleet.ran if argv[0] == worker.ICACLS], "an existing file's ACL"


def test_a_key_already_there_is_healthy_and_spends_no_window(fleet):
    (fleet.ssh / worker.ADMIN_KEYS_NAME).write_text(f"{ed_key()} mine\n", encoding="utf-8")
    fleet.ask(FLEET)
    assert fleet.fire() == 0
    assert fleet.results[FLEET]["result"] == worker.HEALTHY
    assert not (fleet.home / worker.LIMITS_NAME).exists()
    assert fleet.seen["keys"] == [ed_key()]


def test_a_refused_record_adds_nothing_and_is_named_in_the_receipt(fleet):
    fleet.peers = {PEER: ["100.64.0.99"]}
    fleet.ask(FLEET)
    assert fleet.fire() == 0
    assert fleet.keys == ""
    assert fleet.seen["refused"][PEER]["address"] == PEER_IP


def test_an_unreachable_origin_fails_and_reaches_the_pass(fleet):
    fleet.fetch_fails = True
    fleet.ask(FLEET)
    assert fleet.fire() == 1
    held = fleet.results[FLEET]
    assert held["result"] == worker.FAILED and "origin could not be fetched" in held["detail"]
    assert fleet.keys == ""


def test_no_git_fails_closed(fleet):
    machine = worker.Machine(fleet.run, fleet.query, lambda: NOW, lambda _s: None)
    assert "no git" in worker.fleet_unhealthy(machine, fleet.layout)
    assert fleet.keys == ""


def test_a_second_request_inside_the_window_is_refused(fleet):
    fleet.ask(FLEET)
    fleet.fire()
    fleet.records[OTHER] = record_body(OTHER, ed_key(2), "100.64.0.3")
    fleet.peers[OTHER] = ["100.64.0.3"]
    fleet.ask(FLEET)
    fleet.clock += 60
    fleet.fire()
    assert fleet.results[FLEET]["result"] == worker.REFUSED
    assert ed_key(2) not in fleet.keys
    assert "15-minute rate limit" in fleet.results[FLEET]["detail"]
    fleet.clock += worker.FLEET_EVERY
    fleet.ask(FLEET)
    fleet.fire()
    assert ed_key(2) in fleet.keys and fleet.keys.count(ed_key()) == 1


def test_held_keys_reads_every_key_line_with_or_without_options():
    text = f'# note\nfrom="1.2.3.4" {ed_key()} x\r\n{ed_key(2)}\nssh-rsa\n'
    assert worker.held_keys(text) == {ed_key(), ed_key(2)}
    assert worker.held_keys("") == frozenset()


def test_fleet_plan_names_what_is_missing_and_what_is_refused(fleet):
    fleet.records[OTHER] = record_body(OTHER, ed_key(2), "100.64.0.3")
    (fleet.ssh / worker.ADMIN_KEYS_NAME).write_text(f"{ed_key(3)} old\n", encoding="utf-8")
    plan = worker.fleet_plan(fleet.machine, fleet.layout)
    assert isinstance(plan, worker.FleetPlan) and plan.error == ""
    assert plan.missing == {PEER: ed_key()}
    assert OTHER in plan.refused, "not a Tailscale peer"
    assert plan.held == {ed_key(3)}


def test_fleet_plan_stops_at_the_first_thing_it_cannot_read(fleet):
    fleet.peers = {}
    assert worker.fleet_plan(fleet.machine, fleet.layout).error == "Tailscale names no peer"


def test_write_seen_keeps_the_refused_record_as_it_was_claimed(fleet):
    plan = worker.FleetPlan(
        refused={PEER: "not a peer"}, records={PEER: (ed_key(), PEER_IP)}, held=frozenset()
    )
    worker.write_seen(fleet.layout, plan, frozenset({ed_key(2)}))
    assert fleet.seen == {
        "keys": [ed_key(2)],
        "refused": {PEER: {"key": ed_key(), "address": PEER_IP, "why": "not a peer"}},
    }


def test_fleet_recover_adds_nothing_when_nothing_is_missing(fleet):
    (fleet.ssh / worker.ADMIN_KEYS_NAME).write_text(f"{ed_key()} mine\n", encoding="utf-8")
    assert worker.fleet_recover(fleet.machine, fleet.layout) == (True, ["nothing to add"])
    fleet.fetch_fails = True
    done, lines = worker.fleet_recover(fleet.machine, fleet.layout)
    assert not done and lines[-1] == "devkit's origin could not be fetched"


def test_shown_line_is_one_bounded_log_line():
    assert worker.shown_line("refused a\r\nb\tc") == "refused a b c"
    assert len(worker.shown_line("x" * 1000)) == 300


def test_a_window_is_said_in_hours_or_minutes():
    assert worker.window(worker.RESTART_EVERY) == "6-hour"
    assert worker.window(worker.FLEET_EVERY) == "15-minute"


# --- the third verb: per-machine apps ----------------------------------------------

WINGET = (
    r"C:\Program Files\WindowsApps"
    r"\Microsoft.DesktopAppInstaller_1.29.380.0_x64__8wekyb3d8bbwe\winget.exe"
)
# Real `winget upgrade` output from 2026-11-30, trimmed: a wide name, a range for an
# installed version, apps of ours on the same major, and WSL a major behind.
APPS_LISTING = (
    "   - \r   \\ \r\r\n"
    "Name                     Id                            Version       Available     Source\r\n"
    "-----------------------------------------------------------------------------------------\r\n"
    "7-Zip 22.01 (x64)        7zip.7zip                     22.01         26.06         winget\r\n"
    "Docker Desktop           Docker.DockerDesktop          4.98.0        4.100.1       winget\r\n"
    "GitHub CLI               GitHub.cli                    2.101.0       2.106.0       winget\r\n"
    "Node.js                  OpenJS.NodeJS.18              18.15.0       18.20.8       winget\r\n"
    "Python Launcher          Python.Launcher               < 3.14.7      3.15.2        winget\r\n"
    "uv                       astral-sh.uv                  0.12.18       0.13.10       winget\r\n"
    "Windows Subsystem for Linux Microsoft.WSL              2.6.3.0       3.0.5         winget\r\n"
    "23 upgrades available.\r\n"
)
# What `--scope machine` lists of that machine, with no source column: uv is per-user and
# WSL is listed only unscoped.
MACHINE_LISTING = "".join(
    line.removesuffix("winget\r\n").rstrip() + "\r\n"
    for line in APPS_LISTING.splitlines(keepends=True)
    if "astral-sh.uv" not in line and "Microsoft.WSL" not in line
)
MACHINE_APPS = [
    "7zip.7zip",
    "Docker.DockerDesktop",
    "GitHub.cli",
    "OpenJS.NodeJS.18",
    "Python.Launcher",
]
DOCKER_UP = '"com.docker.backend.exe","4242","Console","1","80,000 K"\r\n'
DOCKER_DOWN = "INFO: No tasks are running which match the specified criteria.\r\n"


CLAUDE = "Anthropic.Claude"
NODE_LTS = "OpenJS.NodeJS.LTS"


class AppsRig(Rig):
    """A machine whose winget, asked as SYSTEM, lists `listing` for its per-machine apps,
    whose installed WSL is `wsl` with 3.0.5 out, and whose Docker is up or down."""

    def __init__(
        self,
        tmp_path: Path,
        listing: str = MACHINE_LISTING,
        docker: str = DOCKER_DOWN,
        wsl: str | None = None,
    ):
        super().__init__(tmp_path)
        self.listing = listing
        if wsl is None:
            wsl = "2.6.3.0" if listing == MACHINE_LISTING else "3.0.5.0"
        # As its installer records it, what `winget show` names, and what an update leaves.
        self.wsl = wsl
        self.wsl_shown = "Found Windows Subsystem for Linux [Microsoft.WSL]\r\nVersion: 3.0.5\r\n"
        self.wsl_after = "3.0.5.0"
        self.wsl_code = 0
        self.docker = docker
        self.processes = '"explorer.exe","1","Console","1","1 K"\r\n'
        self.codes: dict[str, int] = {}
        # Codes an app's next runs answer with, before `codes` has its say.
        self.then: dict[str, list[int]] = {}
        # `PACKAGED_APPS` as installed here, and the newest `winget show` names.
        self.packaged: dict[str, str] = {}
        self.shown = ""
        # The one-major Node installed here, as `winget list` prints it, and the newest LTS.
        self.node_listed = self.node_shown = ""
        # Everything installed per machine, and what a lookup of one name there answers.
        self.inventory = ""
        self.named: dict[str, str] = {}
        self.looked_up: list[str] = []
        self.lookup_takes = 0.0
        self.slept: list[float] = []
        self.step = 0.0
        self.run_timeouts: list[int] = []

    def run(self, argv, timeout):
        self.ran.append(tuple(argv))
        self.timeouts.append(timeout)
        self.run_timeouts.append(timeout)
        self.clock += self.step
        if tuple(argv) == worker.WSL_UPDATE:
            self.wsl = self.wsl_after
            return self.wsl_code
        app = argv[argv.index("--id") + 1] if "--id" in argv else ""
        if self.then.get(app):
            return self.then[app].pop(0)
        return self.codes.get(app, 0)

    def query(self, argv, timeout):
        self.timeouts.append(timeout)
        if tuple(argv) == worker.show_argv(WINGET, CLAUDE):
            return self.shown
        if tuple(argv) == worker.installed_argv(WINGET, NODE_LTS):
            return self.node_listed
        if tuple(argv) == worker.show_argv(WINGET, NODE_LTS):
            return self.node_shown
        if tuple(argv) == worker.DOCKER_RUNNING:
            return self.docker
        if tuple(argv) == worker.PROCESSES:
            return self.processes
        if tuple(argv) == worker.WSL_INSTALLED:
            return f"\r\n{worker.WSL_KEY}\r\n    Version    REG_SZ    {self.wsl}\r\n\r\n"
        if tuple(argv) == worker.show_argv(WINGET, worker.WSL_APP):
            return self.wsl_shown
        if tuple(argv) == worker.inventory_argv(WINGET):
            return self.inventory
        if "--name" in argv:
            name = argv[argv.index("--name") + 1]
            assert tuple(argv) == worker.named_argv(WINGET, name)
            self.looked_up.append(name)
            self.clock += self.lookup_takes
            return self.named.get(name, "No installed package found matching input criteria.\r\n")
        assert tuple(argv) == worker.listing_argv(WINGET, worker.MACHINE_SCOPE)
        return self.listing

    @property
    def machine(self):
        return worker.Machine(
            self.run,
            self.query,
            lambda: self.clock,
            self.slept.append,
            winget=lambda: WINGET,
            packaged=lambda app: self.packaged.get(app, ""),
        )

    @property
    def upgraded(self) -> list[str]:
        return [argv[argv.index("--id") + 1] for argv in self.ran if "--id" in argv]

    @property
    def log(self) -> str:
        return (self.home / worker.LOG_NAME).read_text(encoding="utf-8")


def test_every_row_of_the_listing_is_read_by_its_id_whatever_the_names_width():
    assert worker.parse_listing(APPS_LISTING) == {
        "7zip.7zip": ("22.01", "26.06"),
        "Docker.DockerDesktop": ("4.98.0", "4.100.1"),
        "GitHub.cli": ("2.101.0", "2.106.0"),
        "OpenJS.NodeJS.18": ("18.15.0", "18.20.8"),
        "Python.Launcher": ("<3.14.7", "3.15.2"),
        "astral-sh.uv": ("0.12.18", "0.13.10"),
        "Microsoft.WSL": ("2.6.3.0", "3.0.5"),
    }
    assert worker.parse_listing(MACHINE_LISTING) == {
        app: found
        for app, found in worker.parse_listing(APPS_LISTING).items()
        if app in MACHINE_APPS
    }


def test_an_installed_range_and_an_unknown_version_are_kept_whole():
    found = worker.parse_listing(
        "Python Launcher   Python.Launcher     < 3.14.7   3.15.2\r\n"
        "Battle.net        Blizzard.BattleNet  Unknown    2.0.0.4232\r\n"
    )
    assert found == {
        "Python.Launcher": ("<3.14.7", "3.15.2"),
        "Blizzard.BattleNet": ("Unknown", "2.0.0.4232"),
    }


def test_a_version_with_a_note_in_parentheses_is_read_whole():
    """2026-12-27: Build Tools on desktop-900mt6f and Zoom on desktop-b9fc8vp were behind,
    and neither row was read, so nothing upgraded them and no line named them."""
    build_tools = "Microsoft.VisualStudio.2022.BuildTools"
    found = worker.parse_listing(
        "Name                           Id   Version  Available\r\n"
        f"Visual Studio Build Tools 2022 {build_tools} 17.14.25 (January 2026) 17.14.47\r\n"
        "Zoom Workplace Zoom.Zoom.EXE 7.1.9 (48550) 7.3.0 (55624)\r\n"
        "TigerVNC 1.16.2 () TigerVNC.TigerVNC 1.16.2 1.17.0 winget\r\n"
    )
    assert found == {
        build_tools: ("17.14.25 (January 2026)", "17.14.47"),
        "Zoom.Zoom.EXE": ("7.1.9 (48550)", "7.3.0 (55624)"),
        "TigerVNC.TigerVNC": ("1.16.2", "1.17.0"),
    }
    argv = worker.upgrade_argv(WINGET, "Zoom.Zoom.EXE", "7.3.0 (55624)", worker.USER_SCOPE)
    assert argv[argv.index("--version") + 1] == "7.3.0 (55624)"


def test_a_version_that_opens_with_a_letter_is_read_and_may_be_asked_for():
    """1be69cb9: desktop-ml5f3pj's FFmpeg sat behind every night with no line naming it."""
    old, new = "N-127043-g5a54fcf75e-20260930", "N-129398-gbfce5ca571-20261129"
    listing = (
        "Name              Id            Version                       Available\r\n"
        "------------------------------------------------------------------------\r\n"
        f"FFmpeg for yt-dlp yt-dlp.FFmpeg {old} {new}\r\n"
        "1 upgrades available.\r\n"
    )
    assert worker.parse_listing(listing) == {"yt-dlp.FFmpeg": (old, new)}
    argv = worker.upgrade_argv(WINGET, "yt-dlp.FFmpeg", new, worker.USER_SCOPE)
    assert argv[argv.index("--version") + 1] == new


@pytest.mark.parametrize(
    "version", ["7.3.0 (5&calc)", "7.3.0 (5", "7.3.0 --override", '7.3.0 (5")', "7.3.0 (5) x"]
)
def test_a_note_is_no_way_into_the_argv(version):
    assert worker.parse_listing(f"Zoom  Zoom.Zoom.EXE  7.1.9  {version}\r\n") == {}
    with pytest.raises(ValueError, match="not an upgrade this may run"):
        worker.upgrade_argv(WINGET, "Zoom.Zoom.EXE", version)


INVENTORY = (
    "Name                 Id                                 Version  Source\r\n"
    "-----------------------------------------------------------------------\r\n"
    "Git                  Git.Git                            2.56.1   winget\r\n"
    "Microsoft.MSPaint    MSIX\\Microsoft.MSPaint_2020_x64    2020.1   \r\n"
    "qBittorrent 5.2.4    ARP\\Machine\\X86\\qBittorrent        5.2.4    \r\n"
    "RustDesk             ARP\\Machine\\X64\\{1954B9E4-C410}    1.5.5    \r\n"
    "--override           ARP\\Machine\\X64\\evil               1.0      \r\n"
    "NVIDIA Graphics Dri\N{HORIZONTAL ELLIPSIS}  ARP\\Machine\\X64\\nvidia  581.95  \r\n"
)


def test_the_machine_apps_winget_gives_no_id_are_named_without_their_versions():
    assert worker.unidentified(INVENTORY) == ["qBittorrent", "RustDesk"]


def test_an_app_the_upgrade_listing_leaves_out_is_looked_up_by_name_and_upgraded(tmp_path):
    """desktop-b9fc8vp, 2026-12: SYSTEM's upgrade listing had no qBittorrent row while the
    owner's did, so for nights the worker found nothing behind and nobody was told."""
    rig = AppsRig(tmp_path, listing="No installed package found.\r\n")
    rig.inventory = INVENTORY
    rig.named["qBittorrent"] = (
        "Name        Id                      Version Available\r\n"
        "-----------------------------------------------------\r\n"
        "qBittorrent qBittorrent.qBittorrent 5.2.4   5.3.2\r\n"
    )
    # Current, so there is no `Available` column, and the row must not be read as one.
    rig.named["RustDesk"] = (
        "Name Id Version\r\n---\r\nRustDesk.RustDesk RustDesk.RustDesk 1.5.5\r\n"
    )
    plan = worker.apps_plan(rig.machine)
    assert plan.upgrades == (("qBittorrent.qBittorrent", "5.2.4", "5.3.2"),)
    assert rig.looked_up == ["qBittorrent", "RustDesk"]


def test_the_lookups_stop_at_their_budget(tmp_path):
    rig = AppsRig(tmp_path)
    rig.inventory = INVENTORY
    rig.lookup_takes = worker.LOOKUPS_BUDGET
    assert worker.unlisted(rig.machine, WINGET) == ""
    assert rig.looked_up == ["qBittorrent"]


def test_an_id_is_matched_whole_never_as_a_prefix():
    assert worker.parse_upgrades(APPS_LISTING, ["OpenJS.NodeJS", "Docker"]) == {}
    assert worker.parse_upgrades(APPS_LISTING, ["GitHub.cli"]) == {
        "GitHub.cli": ("2.101.0", "2.106.0")
    }


@pytest.mark.parametrize("available", ["--override", "x", "", "4.1&&calc"])
def test_an_available_version_not_shaped_like_one_is_no_line_of_ours(available):
    line = f"Docker Desktop  Docker.DockerDesktop  4.98.0  {available}  winget\n"
    assert worker.parse_listing(line) == {}


@pytest.mark.parametrize(
    "line",
    [
        "Name  Id  Version  Available  Source\r\n",
        "-----------------------------------------\r\n",
        "17 upgrades available.\r\n",
        "Visual Studio Build Tools  Microsoft.VisualStudio.2019.Bui\N{HORIZONTAL ELLIPSIS}  16.11.25  16.11.64\r\n",
        "Evil  --override.x  1.0  2.0\r\n",
        "Evil  a.b&calc  1.0  2.0\r\n",
        "No installed package found matching input criteria.\r\n",
    ],
)
def test_a_row_whose_id_is_not_shaped_like_one_is_no_row(line):
    """A header, a footer, a cell winget cut short, or anything that could be a flag."""
    assert worker.parse_listing(line) == {}


def test_a_new_major_moves_like_any_release_and_wsl_is_seen_behind():
    """2026-12-14: holding majors for a person left WSL a major behind on every PC."""
    plan = worker.plan_apps(APPS_LISTING.replace("2.101.0", "1.9.0"), WINGET)
    assert ("GitHub.cli", "1.9.0", "2.106.0") in plan.upgrades
    assert plan.held == ()
    assert plan.wsl_behind
    assert worker.WSL_APP not in [app for app, *_ in plan.upgrades]


def test_the_plan_leaves_what_it_is_told():
    plan = worker.plan_apps(MACHINE_LISTING, WINGET, leave=("7zip.7zip",))
    assert [app for app, *_ in plan.upgrades] == MACHINE_APPS[1:]
    assert not plan.wsl_behind


def test_an_app_that_cuts_the_network_is_upgraded_last():
    listing = (
        "Tailscale  Tailscale.Tailscale  1.104.7  1.106.4\r\n"
        "WARP       Cloudflare.Warp      26.8     26.9\r\n"
        "7-Zip      7zip.7zip            22.01    26.06\r\n"
    )
    plan = worker.plan_apps(listing)
    assert [app for app, *_ in plan.upgrades] == [
        "7zip.7zip",
        "Tailscale.Tailscale",
        "Cloudflare.Warp",
    ]


@pytest.mark.parametrize(
    ("app", "version", "scope"),
    [
        ("Docker.DockerDesktop", "--override", ""),
        ("GitHub.cli", "", ""),
        ("--override", "1.0", ""),
        ("Docker", "1.0", ""),
        ("a.b c", "1.0", ""),
        ("-x.y", "1.0", ""),
        ("GitHub.cli", "2.106.0", "system"),
    ],
)
def test_an_upgrade_argv_takes_only_an_id_a_version_and_a_scope(app, version, scope):
    with pytest.raises(ValueError):
        worker.upgrade_argv(WINGET, app, version, scope)


def test_an_upgrade_argv_is_exact_pinned_and_silent():
    argv = worker.upgrade_argv(WINGET, "GitHub.cli", "2.106.0")
    assert argv[:7] == (WINGET, "upgrade", "--id", "GitHub.cli", "--exact", "--version", "2.106.0")
    assert {"--silent", "--disable-interactivity", "--accept-package-agreements"} <= set(argv)
    assert argv[argv.index("--source") + 1] == "winget"
    assert "--scope" not in argv
    scoped = worker.upgrade_argv(WINGET, "7zip.7zip", "26.06", worker.MACHINE_SCOPE)
    assert scoped[scoped.index("--scope") + 1] == "machine"


def test_a_listing_argv_names_its_scope_and_includes_unknown_versions():
    assert "--scope" not in worker.listing_argv(WINGET)
    argv = worker.listing_argv(WINGET, worker.USER_SCOPE)
    assert argv[argv.index("--scope") + 1] == "user"
    assert "--include-unknown" in argv
    with pytest.raises(ValueError):
        worker.listing_argv(WINGET, "--all")


def test_an_idle_docker_is_upgraded_and_wsl_updated_after_the_apps(tmp_path):
    rig = AppsRig(tmp_path)
    rig.ask(APPS)
    assert rig.fire() == 0
    assert rig.upgraded == MACHINE_APPS
    assert rig.ran[-1] == worker.WSL_UPDATE
    assert rig.results[APPS]["result"] == worker.RECOVERED
    assert "upgrade-machine-apps: upgraded Docker.DockerDesktop 4.98.0 -> 4.100.1" in rig.log
    assert all(argv[argv.index("--scope") + 1] == "machine" for argv in rig.ran if "--id" in argv)


def test_a_running_docker_holds_docker_and_wsl_and_upgrades_the_rest(tmp_path):
    rig = AppsRig(tmp_path, docker=DOCKER_UP)
    rig.ask(APPS)
    assert rig.fire() == 0
    assert rig.upgraded == [app for app in MACHINE_APPS if app != worker.DOCKER_APP]
    assert worker.WSL_UPDATE not in rig.ran
    assert "held Docker.DockerDesktop 4.98.0 -> 4.100.1: Docker is running" in rig.log
    assert "held Microsoft.WSL: Docker is running" in rig.log


def test_a_tasklist_that_does_not_answer_reads_as_docker_running(tmp_path):
    rig = AppsRig(tmp_path, docker="")
    rig.ask(APPS)
    rig.fire()
    assert worker.DOCKER_APP not in rig.upgraded
    assert worker.WSL_UPDATE not in rig.ran


def test_no_step_starts_past_the_budget(tmp_path):
    rig = AppsRig(tmp_path)
    rig.step = worker.APPS_BUDGET + 1
    rig.ask(APPS)
    assert rig.fire() == 0
    assert rig.upgraded == ["7zip.7zip"]
    assert worker.WSL_UPDATE not in rig.ran
    assert "out of time, left for the next request" in rig.log


def test_the_worst_run_fits_inside_the_tasks_time_limit():
    """Past `TIME_LIMIT` the scheduler kills the run, perhaps mid-install."""
    installer = load_script("scripts/install-elevated-worker.py")
    minutes = re.fullmatch(r"PT(\d+)M", installer.TIME_LIMIT)
    assert minutes is not None
    longest = max(worker.WSL_UPDATE_TIMEOUT, worker.UPGRADE_TIMEOUT)
    # What `unhealthy` reads. `recover` reads it all again, but on `APPS_BUDGET`'s own clock,
    # which `test_the_second_reading_is_on_the_budgets_clock` holds it to.
    assert worker.LISTINGS == 2
    # WSL and each packaged app are described once for each time the listing is read.
    shown = 1 + len(worker.PACKAGED_APPS)
    listings = (1 + shown) * worker.LISTING_TIMEOUT
    # WSL's installed version: once there, and on either side of its update.
    listings += 3 * worker.QUERY_TIMEOUT
    # Each app followed out of its major is asked about twice.
    listings += 2 * len(worker.SUCCESSORS) * worker.SUCCESSOR_TIMEOUT
    # And the machine's apps winget gives no id, the last lookup starting inside the budget.
    listings += worker.LOOKUPS_BUDGET + worker.LOOKUP_TIMEOUT
    # Git's watch for a quiet moment starts inside the budget and may end past it, and so
    # may the waits for another install to finish, whose refused runs take seconds.
    git_wait = worker.GIT_SAMPLES * worker.GIT_POLL
    busy = (worker.BUSY_TRIES - 1) * worker.BUSY_WAIT
    assert listings + worker.APPS_BUDGET + git_wait + busy + longest < int(minutes[1]) * 60
    # A replacement is an uninstall, the wait for it, and two installs, but starts sooner.
    gone = worker.GONE_READS * (worker.LOOKUP_TIMEOUT + worker.QUERY_TIMEOUT + worker.GONE_POLL)
    gone += 2 * worker.QUERY_TIMEOUT * max(len(paths) for paths in worker.USER_PATHS.values())
    replaced = worker.REMOVE_TIMEOUT + gone + 2 * (worker.UPGRADE_TIMEOUT + busy)
    assert listings + worker.REPLACE_BEFORE + replaced < int(minutes[1]) * 60


def test_the_second_reading_is_on_the_budgets_clock(tmp_path):
    """A slow reading in `recover` leaves less of `APPS_BUDGET`, never a later end."""
    rig = AppsRig(tmp_path)
    rig.inventory = INVENTORY
    rig.lookup_takes = worker.APPS_BUDGET + 1
    fine, lines = worker.apps_recover(rig.machine, rig.layout)
    assert fine and rig.upgraded == []
    assert all("out of time" in line for line in lines if line.startswith("held"))


def test_a_request_reads_the_listings_it_counts(tmp_path):
    rig = AppsRig(tmp_path)
    asked = []
    query = rig.query
    rig.query = lambda argv, timeout: asked.append(tuple(argv)) or query(argv, timeout)
    rig.ask(APPS)
    rig.fire()
    listings = [argv for argv in asked if argv[1:2] == ("upgrade",)]
    assert len(listings) == worker.LISTINGS


def test_every_app_gets_the_time_a_slow_download_takes(tmp_path):
    """2026-12-11: Docker's 605 MB installer took 15.5 minutes to download. 2026-12-15 the
    .NET SDK took 9.3 and was killed 41 s into its install, which went on without winget
    and blocked the next one (50679cf8): ten minutes is enough for no app."""
    rig = AppsRig(tmp_path)
    rig.ask(APPS)
    assert rig.fire() == 0
    upgrades = [
        (argv[3], t) for argv, t in zip(rig.ran, rig.run_timeouts, strict=False) if "--id" in argv
    ]
    assert dict(upgrades) == dict.fromkeys(MACHINE_APPS, worker.UPGRADE_TIMEOUT)
    assert worker.UPGRADE_TIMEOUT > 15.5 * 60


def test_an_install_already_running_is_waited_for_and_then_tried_again(tmp_path):
    """The OLE DB driver failed 0x8a150102 behind Azure CLI's orphaned installer."""
    rig = AppsRig(tmp_path)
    rig.then["GitHub.cli"] = [worker.WINGET_INSTALL_BUSY, worker.WINGET_INSTALL_BUSY - (1 << 32)]
    fine, line = worker.upgrade_app(rig.machine, WINGET, "GitHub.cli", "2.101.0", "2.106.0")
    assert fine and line == "upgraded GitHub.cli 2.101.0 -> 2.106.0"
    assert rig.slept == [worker.BUSY_WAIT] * 2


def test_an_install_that_never_ends_is_a_failure_after_the_last_try(tmp_path):
    rig = AppsRig(tmp_path)
    rig.codes["GitHub.cli"] = worker.WINGET_INSTALL_BUSY
    argv = worker.upgrade_argv(WINGET, "GitHub.cli", "2.106.0", worker.MACHINE_SCOPE)
    assert worker.run_upgrade(rig.machine, argv) == worker.WINGET_INSTALL_BUSY
    assert len(rig.ran) == worker.BUSY_TRIES
    fine, line = worker.upgrade_app(rig.machine, WINGET, "GitHub.cli", "2.101.0", "2.106.0")
    assert not fine and line.startswith("FAILED (exit 0x8a150102)")


@pytest.mark.parametrize(("installed", "fine"), [("Unknown", True), ("1.2", False)])
def test_an_app_that_needs_a_folder_is_skipped_only_when_its_version_is_unknown(
    tmp_path, installed, fine
):
    """Battle.net updates itself and reads as `Unknown`, so winget lists it every night."""
    rig = AppsRig(tmp_path)
    app = "Blizzard.BattleNet"
    rig.codes[app] = worker.WINGET_NEEDS_FOLDER
    went, line = worker.upgrade_app(rig.machine, WINGET, app, installed, "1.18.10")
    assert went is fine
    assert line.startswith("skipped Blizzard.BattleNet:" if fine else "FAILED (exit 0x8a15005f)")


def test_an_app_whose_manifest_names_no_scope_is_upgraded_unscoped(tmp_path):
    """desktop-ml5f3pj, 2026-12-15 to 12-18: Microsoft.XNARedist failed 0x8a150010 every
    night. Its manifest names no `Scope`, which no `--scope machine` matches."""
    rig = AppsRig(tmp_path)
    app = "Microsoft.XNARedist"
    rig.then[app] = [worker.WINGET_NO_INSTALLER - (1 << 32)]
    fine, line = worker.upgrade_app(rig.machine, WINGET, app, "4.0.20823.0", "4.0.30901.0")
    assert fine and line == "upgraded Microsoft.XNARedist 4.0.20823.0 -> 4.0.30901.0"
    scoped, unscoped = rig.ran
    assert scoped == worker.upgrade_argv(WINGET, app, "4.0.30901.0", worker.MACHINE_SCOPE)
    assert unscoped == worker.upgrade_argv(WINGET, app, "4.0.30901.0")


def test_an_app_no_installer_fits_even_unscoped_is_a_failure(tmp_path):
    rig = AppsRig(tmp_path)
    app = "Microsoft.XNARedist"
    rig.codes[app] = worker.WINGET_NO_INSTALLER
    fine, line = worker.upgrade_app(rig.machine, WINGET, app, "4.0.20823.0", "4.0.30901.0")
    assert not fine and line.startswith("FAILED (exit 0x8a150010)")
    assert len(rig.ran) == 2


def test_a_failed_upgrade_names_where_winget_logged_why():
    """6e7dbce1: worker.log holds only exit codes, and as SYSTEM winget logs to the
    system's temp folder, not the `TEMP` the worker hands it, so finding the cause behind
    an exit took a SYSTEM reproduction. The failed result names that folder."""
    unfixed = worker.VERBS["upgrade-machine-apps"].unfixed
    assert worker.WINGET_LOGS == r"C:\Windows\SystemTemp\WinGet\defaultState"
    assert worker.WINGET_LOGS in unfixed and "worker.log" in unfixed
    assert worker.WINGET_LOGS != worker.SCRATCH and not worker.WINGET_LOGS.startswith(worker.ROOT)


def test_a_packaged_app_no_installer_fits_is_not_asked_again_unscoped(tmp_path):
    """`upgrade` unscoped is the user's verb for it, which `upgrade_argv` never builds."""
    rig = AppsRig(tmp_path)
    rig.codes[CLAUDE] = worker.WINGET_NO_INSTALLER
    fine, _line = worker.upgrade_app(rig.machine, WINGET, CLAUDE, "1.0", "2.0")
    assert not fine
    assert rig.ran == [worker.upgrade_argv(WINGET, CLAUDE, "2.0", worker.MACHINE_SCOPE)]


# --- an app whose installer refuses to upgrade --------------------------------------

STUDIO = "Google.AndroidStudio"
STUDIO_MOVED = f"{STUDIO} 2025.2 -> 2026.2.3.7"


STUDIO_KEY = r"HKLM\SOFTWARE\Android Studio"


class StudioRig(AppsRig):
    """An installed Android Studio, answering by verb: `answers` are each verb's next codes,
    and a `list` with none left says it is gone once its uninstaller has run. `registry` is
    what its installer wrote, `kept` what will not be deleted there."""

    def __init__(self, tmp_path: Path, **answers: list[int]):
        super().__init__(tmp_path)
        self.answers = answers
        self.registry = {
            "Path": r"C:\Program Files\Android\Android Studio",
            "SdkPath": r"C:\Users\x\AppData\Local\Android\Sdk",
            "UserSettingsPath": r"C:\Users\x\.android",
        }
        self.kept: set[str] = set()

    def query(self, argv, timeout):
        if tuple(argv) != (worker.REG, "query", STUDIO_KEY):
            return super().query(argv, timeout)
        rows = [f"    {name}    REG_SZ    {held}\r\n" for name, held in self.registry.items()]
        return f"\r\n{STUDIO_KEY}\r\n{''.join(rows)}\r\n" if rows else ""

    def run(self, argv, timeout):
        if tuple(argv) == worker.UNINSTALL[STUDIO]:
            self.left_to_uninstaller = dict(self.registry)
            self.ran.append((argv[0], "uninstall", STUDIO))
            return (self.answers.get("uninstall") or [0]).pop(0)
        if argv[:3] == (worker.REG, "delete", STUDIO_KEY):
            assert argv[3] == "/v" and argv[5] == "/f"
            if argv[4] not in self.kept:
                self.registry.pop(argv[4], None)
            return 0
        if STUDIO not in argv:
            return super().run(argv, timeout)
        act = argv[1]
        self.ran.append(tuple(argv))
        if self.answers.get(act):
            return self.answers[act].pop(0)
        if act == "upgrade":
            return worker.WINGET_UPGRADE_DENIED
        gone = act == "list" and "uninstall" in self.acts
        return worker.WINGET_NOT_INSTALLED - (1 << 32) if gone else 0

    @property
    def acts(self) -> list[str]:
        return [argv[1] for argv in self.ran if STUDIO in argv]

    def replace(self) -> tuple[bool, str]:
        return worker.replace_app(self.machine, WINGET, STUDIO, "2025.2", "2026.2.3.7")


def test_an_app_that_refuses_upgrades_is_taken_off_and_installed(tmp_path):
    """desktop-ml5f3pj, five nights to 2026-12-27: `FAILED (exit 0x8a150114)
    Google.AndroidStudio 2025.2 -> 2026.2.3.7`, its manifest saying `UpgradeBehavior: deny`."""
    rig = StudioRig(tmp_path)
    rig.listing = MACHINE_LISTING.rstrip() + f"\r\nAndroid Studio {STUDIO} 2025.2 2026.2.3.7\r\n"
    rig.ask(APPS)
    assert rig.fire() == 0
    assert rig.acts == ["uninstall", "list", "install"]
    assert f"upgraded {STUDIO_MOVED}" in rig.log


def test_every_replaced_app_is_taken_off_silently_by_its_own_uninstaller():
    """c5f4c1ee, 2026-12-28: `winget uninstall --silent` started Android Studio's with no
    argument, as the app registers no quiet uninstall. It waited, as SYSTEM, on a window
    nobody could see: `exit 0x0 taking the old one off, still there`."""
    assert worker.UNINSTALL.keys() == worker.REPLACED.keys() == worker.USER_PATHS.keys()
    for program, *flags in worker.UNINSTALL.values():
        assert program.startswith(worker.PROGRAM_FILES + "\\") and flags == ["/S"]


def test_the_uninstaller_is_never_told_of_the_users_folders(tmp_path):
    """Silent, it deletes the SDK and settings folders the registry names."""
    rig = StudioRig(tmp_path)
    assert rig.replace()[0]
    assert list(rig.left_to_uninstaller) == ["Path"]


@pytest.mark.parametrize("value", ["SdkPath", "UserSettingsPath"])
def test_an_app_whose_uninstaller_would_still_find_them_is_left_on(tmp_path, value):
    rig = StudioRig(tmp_path)
    rig.kept = {value}
    fine, line = rig.replace()
    assert not fine and value in line and rig.acts == []


def test_a_registry_that_does_not_answer_is_not_a_folder_forgotten(tmp_path):
    rig = StudioRig(tmp_path)
    assert worker.forget_user_paths(rig.machine, STUDIO) == ""
    rig.registry = {}
    assert worker.forget_user_paths(rig.machine, STUDIO) == "SdkPath"
    assert not rig.replace()[0] and rig.acts == []


def test_an_unlisted_app_that_refuses_upgrades_says_where_to_list_it(tmp_path):
    rig = AppsRig(tmp_path)
    rig.codes["GitHub.cli"] = worker.WINGET_UPGRADE_DENIED
    fine, line = worker.upgrade_app(rig.machine, WINGET, "GitHub.cli", "1.0", "2.0")
    assert not fine and "0x8a150114" in line and "REPLACED" in line


def test_the_uninstaller_is_waited_for_before_the_install(tmp_path):
    rig = StudioRig(tmp_path, list=[0, 0])
    assert rig.replace() == (True, f"upgraded {STUDIO_MOVED}")
    assert rig.slept == [worker.GONE_POLL] * 2
    rig.processes = '"Un_A.exe","1","Services","0","1 K"\r\n'
    rig.slept.clear()
    # Already off the list, so it is owed back whatever still runs.
    assert worker.taken_off(rig.machine, WINGET, STUDIO)
    assert len(rig.slept) == worker.GONE_READS - 1
    assert worker.holder_among(rig.machine, worker.UNINSTALLERS) == "un_a.exe"


def test_an_app_that_would_not_come_off_is_not_installed_over(tmp_path):
    rig = StudioRig(tmp_path, uninstall=[5], list=[0] * worker.GONE_READS)
    fine, line = rig.replace()
    assert not fine and "still there" in line and "0x5" in line
    assert "install" not in rig.acts


def test_an_install_that_fails_is_tried_again_and_then_says_the_app_is_gone(tmp_path):
    rig = StudioRig(tmp_path, install=[1])
    assert rig.replace() == (True, f"upgraded {STUDIO_MOVED}")
    rig.answers = {"install": [1, worker.TIMED_OUT]}
    fine, line = rig.replace()
    assert not fine and "the old one is off" in line and f"install {STUDIO} again" in line
    rig.answers = {"install": [worker.WINGET_NO_INSTALLER]}
    assert rig.replace()[0]
    assert "--scope" in rig.ran[-2] and "--scope" not in rig.ran[-1]


def test_an_app_in_use_or_late_in_the_run_is_left_alone(tmp_path):
    rig = StudioRig(tmp_path)
    assert worker.replace_waits(rig.machine, STUDIO, rig.clock) == ""
    late = rig.clock - worker.REPLACE_BEFORE - 1
    assert "too late in this run" in worker.replace_waits(rig.machine, STUDIO, late)
    rig.processes = '"studio64.exe","1","Console","1","1 K"\r\n'
    assert worker.replace_waits(rig.machine, STUDIO, rig.clock) == "studio64.exe is running"
    assert worker.in_use(rig.machine, STUDIO, rig.clock) == "studio64.exe is running"
    assert worker.in_use(rig.machine, "GitHub.cli", rig.clock) == ""
    rig.processes = ""
    assert "did not answer" in worker.replace_waits(rig.machine, STUDIO, rig.clock)


@pytest.mark.parametrize(
    ("act", "app", "version"),
    [("install", STUDIO, "--force"), ("list", "GitHub.cli", ""), ("uninstall", STUDIO, "")],
)
def test_nothing_else_can_be_taken_off(act, app, version):
    with pytest.raises(ValueError, match="not a"):
        worker.replaced_argv(WINGET, act, app, version)


# --- winget's settings under SYSTEM ------------------------------------------------


def settings_of(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_a_request_sets_systems_winget_to_extract_archives_with_tar(tmp_path):
    """desktop-ml5f3pj, 2026-12-15 to 12-18: Microsoft.GameInput, a zip, failed 0x8a15005c
    every night. Its log: `Archive.cpp(48) ... 80010105 The server threw an exception`,
    the shell's extraction under SYSTEM. With `tar` the same install as SYSTEM went."""
    rig = AppsRig(tmp_path)
    rig.ask(APPS)
    assert rig.fire() == 0
    assert settings_of(rig.winget_settings) == {
        "installBehavior": {"archiveExtractionMethod": "tar"}
    }


def test_the_tar_setting_keeps_every_other_setting(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"visual": {"progressBar": "rainbow"}, "installBehavior": {"preferences": 1}}),
        encoding="utf-8",
    )
    assert worker.extract_by_tar(str(path)) == ""
    assert settings_of(path) == {
        "visual": {"progressBar": "rainbow"},
        "installBehavior": {"preferences": 1, "archiveExtractionMethod": "tar"},
    }


def test_settings_already_saying_tar_are_not_rewritten(tmp_path):
    path = tmp_path / "settings.json"
    said = '{"installBehavior": {"archiveExtractionMethod": "tar"}}  '
    path.write_text(said, encoding="utf-8")
    assert worker.extract_by_tar(str(path)) == ""
    assert path.read_text(encoding="utf-8") == said


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", '{"installBehavior": "shellApi"}'])
def test_settings_winget_could_not_read_are_replaced(tmp_path, text):
    path = tmp_path / "settings.json"
    path.write_text(text, encoding="utf-8")
    assert worker.extract_by_tar(str(path)) == ""
    assert settings_of(path)["installBehavior"] == {"archiveExtractionMethod": "tar"}


def test_settings_that_cannot_be_written_are_a_line_not_a_failure(tmp_path):
    rig = AppsRig(tmp_path)
    rig.winget_settings.parent.parent.mkdir(parents=True, exist_ok=True)
    rig.winget_settings.parent.write_text("a file where the folder goes", encoding="utf-8")
    assert worker.extract_by_tar(str(rig.winget_settings)).startswith(
        "winget's settings could not be"
    )
    rig.ask(APPS)
    assert rig.fire() == 0
    assert "winget's settings could not be" in rig.log


def test_settings_that_cannot_be_read_say_so(tmp_path):
    """A directory where the file goes is an `OSError` other than a missing file."""
    path = tmp_path / "settings.json"
    path.mkdir()
    assert worker.extract_by_tar(str(path)).startswith("winget's settings could not be read")


def test_the_real_settings_are_systems_own():
    assert worker.Layout().winget_settings == worker.WINGET_SETTINGS
    assert worker.WINGET_SETTINGS.startswith(worker.SYSTEM32 + r"\config\systemprofile")


# --- apps only an administrator may update, which winget lists as the user's --------


def test_a_packaged_app_behind_is_installed_for_the_whole_machine(tmp_path):
    """desktop-b9fc8vp, 2026-12-15: Claude at 1.40609.1 under an available 19.9903.1. The
    user's own upgrade was refused 0x80073d28, and no machine listing named it."""
    rig = AppsRig(tmp_path, listing="Name  Id  Version  Available  Source\r\n")
    rig.packaged[CLAUDE] = "1.40609.1.0"
    rig.shown = "Found Claude [Anthropic.Claude]\r\nVersion: 19.9903.1\r\nPublisher: x\r\n"
    rig.ask(APPS)
    assert rig.fire() == 0
    [argv] = rig.ran
    assert argv[1] == "install" and argv[argv.index("--version") + 1] == "19.9903.1"
    assert argv[argv.index("--scope") + 1] == worker.MACHINE_SCOPE
    assert "upgraded Anthropic.Claude 1.40609.1.0 -> 19.9903.1" in rig.log


@pytest.mark.parametrize(
    ("installed", "shown"),
    [
        ("19.9903.1.0", "Version: 19.9903.1\r\n"),
        ("20.1.0.0", "Version: 19.9903.1\r\n"),
        ("", "Version: 19.9903.1\r\n"),
        ("1.0.0.0", ""),
        ("1.0.0.0", "Version: latest;calc\r\n"),
    ],
)
def test_a_packaged_app_current_absent_or_not_described_is_left(tmp_path, installed, shown):
    rig = AppsRig(tmp_path)
    rig.packaged[CLAUDE], rig.shown = installed, shown
    assert worker.packaged_behind(rig.machine, WINGET, []) == ()


def test_a_packaged_app_the_listing_names_is_planned_once(tmp_path):
    rig = AppsRig(tmp_path)
    rig.packaged[CLAUDE], rig.shown = "1.0.0.0", "Version: 2.0\r\n"
    assert worker.packaged_behind(rig.machine, WINGET, [CLAUDE]) == ()
    assert worker.packaged_behind(rig.machine, WINGET, []) == ((CLAUDE, "1.0.0.0", "2.0"),)


def node_row(version: str, app: str = "OpenJS.NodeJS.18", rest: str = "") -> str:
    """`winget list`, as desktop-ml5f3pj printed it on 2026-12-23."""
    return (
        "Name    Id               Version\r\n--------------------------------\r\n"
        f"Node.js {app} {version}{rest}\r\n"
    )


def test_a_package_named_for_its_major_is_followed_out_of_it(tmp_path):
    """desktop-ml5f3pj, 2026-12-23: Node sat at 18.20.8, out of support for twenty months,
    and winget listed nothing behind."""
    rig = AppsRig(tmp_path, listing="7-Zip  7zip.7zip  22.01  26.06\r\n")
    rig.node_listed, rig.node_shown = node_row("18.20.8"), "Version: 26.15.1\r\n"
    rig.ask(APPS)
    assert rig.fire() == 0
    assert rig.upgraded == [NODE_LTS, "7zip.7zip"]
    argv = next(argv for argv in rig.ran if NODE_LTS in argv)
    assert argv[1] == "install", "nothing is installed under that id to upgrade"
    assert argv[argv.index("--version") + 1] == "26.15.1"
    assert f"upgraded {NODE_LTS} 18.20.8 -> 26.15.1" in rig.log


def test_an_upgrade_inside_the_old_major_gives_way_to_its_successor(tmp_path):
    rig = AppsRig(tmp_path)
    rig.node_listed = node_row("18.15.0", rest="  18.20.8")
    rig.node_shown = "Version: 26.15.1\r\n"
    planned = [app for app, *_ in worker.apps_plan(rig.machine).upgrades]
    assert NODE_LTS in planned and "OpenJS.NodeJS.18" not in planned


@pytest.mark.parametrize(
    ("listed", "shown"),
    [
        # winget kept the old id on the version that replaced it: current, not behind.
        (node_row("26.15.1"), "Version: 26.15.1\r\n"),
        (node_row("27.0.0", "OpenJS.NodeJS.27"), "Version: 26.15.1\r\n"),
        ("No installed package found matching input criteria.\r\n", "Version: 26.15.1\r\n"),
        (node_row("18.20.8"), ""),
        (node_row("18.20.8"), "Version: latest;calc\r\n"),
        (node_row("18.20.8", "OpenJS.NodeJS.Nightly"), "Version: 26.15.1\r\n"),
        (node_row("Unknown"), "Version: 26.15.1\r\n"),
    ],
)
def test_a_successor_not_shown_to_be_newer_moves_nothing(tmp_path, listed, shown):
    rig = AppsRig(tmp_path, listing="7-Zip  7zip.7zip  22.01  26.06\r\n")
    rig.node_listed, rig.node_shown = listed, shown
    assert [app for app, *_ in worker.apps_plan(rig.machine).upgrades] == ["7zip.7zip"]


def test_a_successor_winget_already_lists_is_planned_once():
    listed = worker.AppsPlan(WINGET, ((NODE_LTS, "24.1.0", "26.15.1"),))

    def unasked(argv, _timeout):
        raise AssertionError(argv)

    assert worker.with_successors(listed, unasked) == listed


def test_one_major_matches_that_id_whole():
    major = worker.one_major(NODE_LTS)
    assert major.search("Node.js OpenJS.NodeJS.18 18.20.8")
    assert not major.search("Node.js OpenJS.NodeJS.LTS 26.15.1")
    assert not major.search("Node.js xOpenJS.NodeJS.18.beta 18.20.8")


def test_only_a_packaged_app_is_described_or_installed_by_name():
    with pytest.raises(ValueError, match="not a packaged app"):
        worker.show_argv(WINGET, "GitHub.cli")
    assert worker.upgrade_argv(WINGET, "GitHub.cli", "2.1", worker.MACHINE_SCOPE)[1] == "upgrade"
    assert worker.upgrade_argv(WINGET, CLAUDE, "2.1", worker.USER_SCOPE)[1] == "upgrade"


def test_the_packaged_version_is_the_newest_folder_the_system_wrote(tmp_path):
    for name in (
        "Claude_1.40609.1.0_x64__pzs8sxrjxfjjc",
        "Claude_1.9.0.0_x64__pzs8sxrjxfjjc",
        "Claude_99.0.0.0_x64__someoneelse",
        "Claude_x_x64__pzs8sxrjxfjjc",
    ):
        (tmp_path / name).mkdir()
    (tmp_path / "Claude_50.0.0.0_x64__pzs8sxrjxfjjc").touch()
    assert worker.packaged_version(CLAUDE, str(tmp_path)) == "1.40609.1.0"
    assert worker.packaged_version(CLAUDE, str(tmp_path / "missing")) == ""


def test_versions_compare_as_numbers_with_trailing_zeros_dropped():
    assert worker.dotted("19.9903.1.0") == worker.dotted("19.9903.1") == (19, 9903, 1)
    assert worker.dotted("") is None and worker.dotted("1.x") is None
    assert worker.folder_version("A_1.2_z", "A_", "_z") == "1.2"
    assert worker.folder_version("B_1.2_z", "A_", "_z") == ""


def test_a_timed_out_upgrade_says_it_timed_out_not_an_exit_code(tmp_path):
    rig = AppsRig(tmp_path)
    rig.codes[worker.DOCKER_APP] = worker.TIMED_OUT
    fine, line = worker.upgrade_app(rig.machine, WINGET, worker.DOCKER_APP, "4.98.0", "4.102.0")
    assert not fine
    assert line == "FAILED (timed out after 30 minutes) Docker.DockerDesktop 4.98.0 -> 4.102.0"


@pytest.mark.parametrize(
    ("code", "fine"),
    [
        (0, True),
        (worker.WINGET_NO_UPDATE, True),
        (worker.WINGET_REBOOT_TO_FINISH, True),
        (worker.WINGET_NO_UPDATE - (1 << 32), True),
        (1, False),
        (worker.TIMED_OUT, False),
        (worker.SPAWN_FAILED, False),
    ],
)
def test_what_reads_as_a_failed_upgrade(tmp_path, code, fine):
    rig = AppsRig(tmp_path)
    rig.codes["GitHub.cli"] = code
    rig.ask(APPS)
    assert rig.fire() == (0 if fine else 1)
    assert rig.results[APPS]["result"] == (worker.RECOVERED if fine else worker.FAILED)
    assert rig.upgraded[-1] == MACHINE_APPS[-1], "one failure does not stop the rest"


def test_nothing_behind_is_healthy_and_spends_no_window(tmp_path):
    rig = AppsRig(tmp_path, listing="Name  Id  Version  Available  Source\r\nNo upgrades.\r\n")
    rig.ask(APPS)
    assert rig.fire() == 0
    assert rig.ran == []
    assert rig.results[APPS]["result"] == worker.HEALTHY
    assert not (rig.home / worker.LIMITS_NAME).exists()


def test_a_new_major_alone_is_upgraded(tmp_path):
    major = "GitHub CLI   GitHub.cli   1.9.0   2.106.0\r\n"
    rig = AppsRig(tmp_path, listing=major)
    rig.ask(APPS)
    assert rig.fire() == 0
    assert rig.upgraded == ["GitHub.cli"]
    assert rig.results[APPS]["result"] == worker.RECOVERED


def test_wsl_behind_alone_is_a_request_to_serve(tmp_path):
    """2026-12-15 to 12-26: as SYSTEM no winget listing names WSL, so two PCs stayed a major
    behind while the nightly job stopped Docker for the update every night."""
    rig = AppsRig(tmp_path, listing="Name  Id  Version  Available\r\n", wsl="2.6.3.0")
    rig.ask(APPS)
    assert rig.fire() == 0
    assert rig.upgraded == [] and rig.ran == [worker.WSL_UPDATE]
    assert "upgraded Microsoft.WSL 2.6.3.0 -> 3.0.5.0" in rig.log


@pytest.mark.parametrize(
    ("installed", "shown", "outdated"),
    [
        ("2.6.3.0", "Version: 3.0.5\r\n", True),
        ("3.0.5.0", "Version: 3.0.5\r\n", False),
        ("3.1.0.0", "Version: 3.0.5\r\n", False),
        ("", "Version: 3.0.5\r\n", False),
        ("2.6.3.0", "", False),
        ("2.6.3.0", "Version: latest;calc\r\n", False),
    ],
)
def test_wsl_is_outdated_only_when_both_versions_are_read(tmp_path, installed, shown, outdated):
    rig = AppsRig(tmp_path, wsl=installed)
    rig.wsl_shown = shown
    assert worker.wsl_installed(rig.machine) == installed
    assert worker.wsl_outdated(rig.machine, WINGET) is outdated


@pytest.mark.parametrize(
    ("code", "why"),
    [(1, "wsl --update exited 1"), (0, "wsl --update exited 0, version unmoved")],
)
def test_a_wsl_update_that_moved_nothing_is_a_failure_the_check_counts(tmp_path, code, why):
    """`machine-apps.py --measure` counts only `held` and `FAILED <app>` lines."""
    rig = AppsRig(tmp_path)
    rig.wsl_code, rig.wsl_after = code, "2.6.3.0"
    fine, line = worker.update_wsl(rig.machine, "")
    assert not fine and line == f"FAILED ({why}) Microsoft.WSL 2.6.3.0"
    apps = load_script("scripts/machine-apps.py")
    assert apps.behind_in(f"  {line}") == {worker.WSL_APP}


@pytest.mark.parametrize(
    ("winget", "listing"), [(None, APPS_LISTING), ("", APPS_LISTING), (WINGET, "")]
)
def test_no_winget_or_no_listing_fails_closed(tmp_path, winget, listing):
    rig = AppsRig(tmp_path, listing=listing)
    machine = worker.Machine(
        rig.run,
        rig.query,
        lambda: rig.clock,
        lambda _s: None,
        winget=None if winget is None else (lambda: winget),
    )
    rig.ask(APPS)
    assert worker.guarded(rig.layout, machine) == 1
    assert rig.ran == []
    assert rig.results[APPS]["result"] == worker.FAILED


def test_the_apps_verb_runs_at_most_twice_a_day(tmp_path):
    rig = AppsRig(tmp_path)
    rig.ask(APPS)
    rig.fire()
    rig.ask(APPS)
    rig.clock += worker.APPS_EVERY - 1
    rig.fire()
    assert rig.upgraded.count("GitHub.cli") == 1
    assert rig.results[APPS]["result"] == worker.REFUSED


def ask_apps(rig: AppsRig, docker: str, after: float = 3600.0) -> None:
    """One more request `after` seconds on, with Docker as `docker`; `rig.ran` starts over."""
    rig.ran.clear()
    rig.clock += after
    rig.docker = docker
    rig.ask(APPS)
    rig.fire()


def test_what_a_running_docker_held_moves_once_docker_is_stopped_inside_the_window(tmp_path):
    """desktop-ml5f3pj, 2026-12-23 to 25: the boot pass held WSL for the person there and
    spent the window, so each idle retry stopped Docker and three containers for nothing."""
    rig = AppsRig(tmp_path, docker=DOCKER_UP)
    rig.ask(APPS)
    rig.fire()
    assert worker.WSL_UPDATE not in rig.ran and worker.DOCKER_APP not in rig.upgraded
    ask_apps(rig, DOCKER_DOWN)
    assert worker.WSL_UPDATE in rig.ran and worker.DOCKER_APP in rig.upgraded
    assert rig.results[APPS]["result"] == worker.RECOVERED


def test_a_docker_still_running_is_refused_and_keeps_what_it_is_owed(tmp_path):
    rig = AppsRig(tmp_path, docker=DOCKER_UP)
    rig.ask(APPS)
    rig.fire()
    ask_apps(rig, DOCKER_UP)
    assert rig.ran == [] and rig.results[APPS]["result"] == worker.REFUSED
    ask_apps(rig, "")
    assert rig.ran == [], "a process list that does not answer is a running Docker"
    ask_apps(rig, DOCKER_DOWN)
    assert worker.WSL_UPDATE in rig.ran


def test_the_owed_run_is_one_and_does_not_move_the_window(tmp_path):
    """A failed upgrade must not loop, and the next 05:00 pass must not be refused."""
    rig = AppsRig(tmp_path, docker=DOCKER_UP)
    rig.ask(APPS)
    rig.fire()
    first = rig.clock
    rig.codes[worker.DOCKER_APP] = 1
    ask_apps(rig, DOCKER_DOWN)
    assert worker.DOCKER_APP in rig.upgraded
    ask_apps(rig, DOCKER_DOWN)
    assert rig.ran == [] and rig.results[APPS]["result"] == worker.REFUSED
    ask_apps(rig, DOCKER_DOWN, after=first + worker.APPS_EVERY - rig.clock)
    assert worker.DOCKER_APP in rig.upgraded, "the window still counts from the first run"


def test_an_owed_run_that_cannot_be_saved_as_spent_does_not_run(tmp_path, monkeypatch):
    rig = AppsRig(tmp_path, docker=DOCKER_UP)
    rig.ask(APPS)
    rig.fire()

    def refused(*_a, **_k):
        raise PermissionError("no")

    monkeypatch.setattr(worker, "write_limits", refused)
    ask_apps(rig, DOCKER_DOWN)
    assert rig.ran == []


def test_a_held_run_that_cannot_be_noted_says_so(tmp_path, monkeypatch):
    rig = AppsRig(tmp_path, docker=DOCKER_UP)
    save, saves = worker.write_limits, []

    def once(path, limits):
        saves.append(dict(limits))
        if len(saves) > 1:
            raise PermissionError("no")
        save(path, limits)

    monkeypatch.setattr(worker, "write_limits", once)
    rig.ask(APPS)
    assert rig.fire() == 1
    assert "what Docker held could not be noted" in rig.log


def test_only_a_verb_docker_holds_is_ever_owed_a_run(tmp_path):
    assert [name for name, verb in worker.VERBS.items() if verb.held_by] == [APPS]
    rig = AppsRig(tmp_path)
    rig.ask(APPS)
    rig.fire()
    saved = json.loads((rig.home / worker.LIMITS_NAME).read_text(encoding="utf-8"))
    assert saved == {APPS: NOW}, "nothing held, nothing owed"


def test_a_run_is_owed_only_for_a_line_docker_held(tmp_path):
    rig = AppsRig(tmp_path)
    held = f"held {worker.WSL_APP}: {worker.DOCKER_HOLDS}"
    for verb, line in [(APPS, "held Git.Git 1 -> 2: bash.exe ran"), (RESTART, held)]:
        limits: dict[str, float] = {}
        assert worker.note_owed(verb, [line], limits, rig.layout, NOW) == ""
        assert limits == {}
    assert worker.note_owed(APPS, [held], limits, rig.layout, NOW) == ""
    assert worker.read_limits(rig.layout.limits, NOW) == {worker.owed_key(APPS): NOW}


@pytest.mark.parametrize(
    ("name", "version"),
    [
        ("Microsoft.DesktopAppInstaller_1.29.380.0_x64__8wekyb3d8bbwe", (1, 29, 380, 0)),
        ("Microsoft.DesktopAppInstaller_1.29.380.0_arm64__8wekyb3d8bbwe", None),
        ("Microsoft.DesktopAppInstaller_x_x64__8wekyb3d8bbwe", None),
        ("Microsoft.DesktopAppInstaller__x64__8wekyb3d8bbwe", None),
        ("Evil.DesktopAppInstaller_1.0_x64__8wekyb3d8bbwe", None),
    ],
)
def test_an_app_installer_folder_is_named_exactly(name, version):
    assert worker.winget_version(name) == version


def test_the_newest_app_installer_is_the_winget_used(tmp_path):
    for version in ("1.28.1.0", "1.29.380.0", "1.3.0.0"):
        folder = tmp_path / f"Microsoft.DesktopAppInstaller_{version}_x64__8wekyb3d8bbwe"
        folder.mkdir()
        (folder / worker.WINGET_NAME).touch()
    (tmp_path / "Microsoft.DesktopAppInstaller_9.0.0.0_x64__8wekyb3d8bbwe").mkdir()
    found = worker.find_winget(str(tmp_path))
    assert Path(found).parent.name == "Microsoft.DesktopAppInstaller_1.29.380.0_x64__8wekyb3d8bbwe"
    assert worker.find_winget(str(tmp_path / "missing")) == ""


def test_winget_is_looked_for_only_where_the_system_installs_it():
    assert worker.WINDOWS_APPS == r"C:\Program Files\WindowsApps"
    assert worker.DOCKER_RUNNING[0] == r"C:\Windows\System32\tasklist.exe"


def test_the_plan_helpers_answer_directly(tmp_path):
    rig = AppsRig(tmp_path)
    plan = worker.apps_plan(rig.machine)
    assert plan.winget == WINGET and plan.wsl_behind and not plan.error
    assert worker.apps_unhealthy(rig.machine, rig.layout) == "a machine app is behind"
    ok, lines = worker.apps_recover(rig.machine, rig.layout)
    assert ok and lines[-1] == "upgraded Microsoft.WSL 2.6.3.0 -> 3.0.5.0"
    assert not worker.docker_running(rig.machine)
    rig.docker = DOCKER_UP
    assert worker.docker_running(rig.machine)


def test_an_apps_plan_that_could_not_be_read_upgrades_nothing(tmp_path):
    rig = AppsRig(tmp_path, listing="")
    plan = worker.apps_plan(rig.machine)
    assert plan == worker.AppsPlan(WINGET, error="winget's listing came back empty")
    assert worker.apps_recover(rig.machine, rig.layout) == (False, [plan.error])
    assert rig.ran == []


def test_one_upgrade_says_how_it_went_and_the_budget_says_when_to_stop(tmp_path):
    rig = AppsRig(tmp_path)
    assert worker.upgrade_app(rig.machine, WINGET, "GitHub.cli", "2.101.0", "2.106.0") == (
        True,
        "upgraded GitHub.cli 2.101.0 -> 2.106.0",
    )
    rig.codes["GitHub.cli"] = 1
    fine, line = worker.upgrade_app(rig.machine, WINGET, "GitHub.cli", "2.101.0", "2.106.0")
    assert not fine and line == "FAILED (exit 0x1) GitHub.cli 2.101.0 -> 2.106.0"
    assert worker.out_of_time(rig.machine, rig.clock) == ""
    started = rig.clock - worker.APPS_BUDGET - 1
    assert worker.out_of_time(rig.machine, started) == "out of time, left for the next request"


def test_busy_apps_and_wsl_each_say_why_they_wait(tmp_path):
    rig = AppsRig(tmp_path, docker=DOCKER_UP)
    plan = worker.apps_plan(rig.machine)
    assert worker.apps_busy(rig.machine, plan) == {worker.DOCKER_APP: "Docker is running"}
    rig.docker = DOCKER_DOWN
    assert worker.apps_busy(rig.machine, plan) == {}
    assert worker.apps_busy(rig.machine, worker.AppsPlan(WINGET)) == {}
    assert worker.update_wsl(rig.machine, "Docker is running") == (
        True,
        f"held {worker.WSL_APP}: Docker is running",
    )
    assert rig.ran == []
    assert worker.update_wsl(rig.machine, "") == (True, "upgraded Microsoft.WSL 2.6.3.0 -> 3.0.5.0")
    assert rig.ran == [worker.WSL_UPDATE]


def test_an_app_listed_at_its_installed_version_is_not_upgraded():
    line = "GitHub CLI  GitHub.cli  2.106.0  2.106.0  winget\n"
    assert worker.plan_apps(line).upgrades == ()


GIT_LISTING = "Git  Git.Git  2.56.1  2.57.0  winget\r\n"


@pytest.mark.parametrize(
    ("processes", "held"),
    [
        ('"explorer.exe","1","Console","1","1 K"\r\n', False),
        ('"bash.exe","2","Console","1","1 K"\r\n', True),
        ('"MINTTY.EXE","3","Console","1","1 K"\r\n', True),
        ('"git.exe","4","Console","1","1 K"\r\n', True),
        ('"bashful.exe","5","Console","1","1 K"\r\n', False),
        ("", True),
    ],
)
def test_git_is_held_while_anything_of_gits_runs(tmp_path, processes, held):
    """Its installer aborts then, so upgrading anyway would fail every such night."""
    rig = AppsRig(tmp_path, listing=GIT_LISTING)
    rig.processes = processes
    rig.ask(APPS)
    assert rig.fire() == 0
    assert rig.upgraded == ([] if held else ["Git.Git"])
    assert (f"ran for {worker.GIT_SAMPLES * worker.GIT_POLL // 60} minutes" in rig.log) is held
    assert worker.git_running(rig.machine) is held


@pytest.mark.parametrize(
    ("processes", "holder"),
    [
        (
            '"explorer.exe","1","Console","1","1 K"\r\n"MINTTY.EXE","3","Console","1","1 K"\r\n',
            "mintty.exe",
        ),
        ("", "the process list, which did not answer"),
        ('"explorer.exe","1","Console","1","1 K"\r\n', ""),
    ],
)
def test_a_held_night_names_what_held_git(tmp_path, processes, holder):
    """Seven held nights in eight said only "a Git process": the log now says which."""
    rig = AppsRig(tmp_path, listing=GIT_LISTING)
    rig.processes = processes
    assert worker.git_holder(rig.machine) == holder
    if holder:
        rig.ask(APPS)
        rig.fire()
        assert f"held Git.Git 2.56.1 -> 2.57.0: {holder} ran for 10 minutes" in rig.log


def test_git_waits_for_every_other_app_and_the_network_apps_wait_for_git(tmp_path):
    """05:05 is when the scheduled jobs' fetches crowd; by the end of the run they thin."""
    listing = (
        "Tailscale  Tailscale.Tailscale  1.104.7  1.106.4\r\n"
        "Git        Git.Git              2.56.1   2.57.0\r\n"
        "7-Zip      7zip.7zip            22.01    26.06\r\n"
    )
    assert [app for app, *_ in worker.plan_apps(listing).upgrades] == [
        "7zip.7zip",
        "Git.Git",
        "Tailscale.Tailscale",
    ]
    rig = AppsRig(tmp_path, listing=listing)
    order: list[str] = []
    query, run = rig.query, rig.run
    rig.query = lambda argv, timeout: (
        (order.append("watch") if tuple(argv) == worker.PROCESSES else None) or query(argv, timeout)
    )
    rig.run = lambda argv, timeout: (
        (order.append(argv[argv.index("--id") + 1]) if "--id" in argv else None)
        or run(argv, timeout)
    )
    rig.ask(APPS)
    assert rig.fire() == 0
    assert order == ["7zip.7zip", "watch", "Git.Git", "Tailscale.Tailscale"]


GIT_UP = '"git.exe","4","Console","1","1 K"\r\n'
NOTHING_OF_GITS = '"explorer.exe","1","Console","1","1 K"\r\n'


def test_git_is_upgraded_in_the_gap_between_two_fetches(tmp_path):
    """The scheduled jobs fetch every few minutes, so one read of the process list met a
    `git fetch` on 9 of 10 nights and Git was held each time. A later read that finds
    nothing of Git's is the moment the upgrade takes."""
    rig = AppsRig(tmp_path, listing=GIT_LISTING)
    reads = iter([GIT_UP, GIT_UP, NOTHING_OF_GITS])
    query = rig.query

    def busy_then_quiet(argv, timeout):
        if tuple(argv) == worker.PROCESSES:
            return next(reads, NOTHING_OF_GITS)
        return query(argv, timeout)

    rig.query = busy_then_quiet
    slept: list[float] = []
    machine = worker.Machine(
        rig.run, rig.query, lambda: rig.clock, slept.append, winget=lambda: WINGET
    )
    ok, lines = worker.apps_recover(machine, rig.layout)
    assert ok and "upgraded Git.Git 2.56.1 -> 2.57.0" in lines
    assert slept == [worker.GIT_POLL, worker.GIT_POLL]


def test_git_always_running_is_held_after_a_bounded_number_of_reads(tmp_path):
    rig = AppsRig(tmp_path, listing=GIT_LISTING)
    rig.processes = GIT_UP
    slept: list[float] = []
    machine = worker.Machine(
        rig.run, rig.query, lambda: rig.clock, slept.append, winget=lambda: WINGET
    )
    assert worker.git_stays_busy(machine)
    assert len(slept) == worker.GIT_SAMPLES - 1
    assert worker.GIT_SAMPLES * worker.GIT_POLL < worker.APPS_BUDGET
    rig.processes = NOTHING_OF_GITS
    assert not worker.git_stays_busy(machine)


def test_the_process_list_is_not_asked_when_git_is_current(tmp_path):
    rig = AppsRig(tmp_path)
    asked = []
    query = rig.query
    rig.query = lambda argv, timeout: asked.append(tuple(argv)) or query(argv, timeout)
    rig.ask(APPS)
    rig.fire()
    assert worker.PROCESSES not in asked


def test_wsl_is_never_upgraded_through_winget(tmp_path):
    """`wsl --update` is how WSL moves, as the first verb moves it."""
    rig = AppsRig(tmp_path, listing=APPS_LISTING, wsl="2.6.3.0")
    rig.ask(APPS)
    rig.fire()
    assert worker.WSL_APP not in rig.upgraded
    assert worker.WSL_UPDATE in rig.ran


# --- the fourth verb: pytest roots an elevated run left ------------------------------


class PytestRig(Rig):
    """A `C:\\Users` of one profile, `alexa`, whose `Temp` the test fills."""

    def __init__(self, tmp_path: Path):
        super().__init__(tmp_path)
        self.users = tmp_path / "Users"
        self.temp = self.users / "alexa" / "AppData" / "Local" / "Temp"
        self.temp.mkdir(parents=True)
        self.layout = worker.Layout(
            str(self.root), str(self.spool), str(self.home), "", str(self.users)
        )
        self.owners: dict[str, str] = {}

    def root_of(
        self, name: str = "pytest-of-alexa", owner: str = "BA", age: float = 7 * 3600
    ) -> Path:
        """A pytest root with a file and a nested folder in it, owned by `owner`."""
        path = self.temp / name
        (path / "pytest-0" / "test_x0").mkdir(parents=True)
        (path / "pytest-0" / "test_x0" / "out.txt").write_text("x", encoding="utf-8")
        os.utime(path, (NOW - age, NOW - age))
        self.owners[str(path)] = owner
        return path

    @property
    def machine(self):
        return worker.Machine(
            self.run,
            self.query,
            lambda: self.clock,
            lambda _s: None,
            owner=lambda path: self.owners.get(path, ""),
        )


def test_a_root_an_elevated_run_left_is_cleared_on_request(tmp_path):
    """desktop-ml5f3pj, 2026-12-14 to 12-18: `pytest-of-alexa`, made by an elevated run,
    refused its own user a listing, and the step was a person's `rmdir`."""
    rig = PytestRig(tmp_path)
    left = rig.root_of()
    rig.ask(PYTEST)
    assert rig.fire() == 0
    assert not left.exists()
    assert rig.results[PYTEST]["result"] == worker.RECOVERED
    assert os.listdir(rig.layout.trash) == [], "nothing stays in the trash"
    assert f"cleared {left}" in (rig.home / worker.LOG_NAME).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "owner", "age"),
    [
        ("pytest-of-alexa", "S-1-5-21-1-2-3-1001", 7 * 3600),  # the user's own: theirs
        ("pytest-of-alexa", "", 7 * 3600),  # an owner not read: left
        ("pytest-of-alexa", "BA", 60),  # written a minute ago: a run may be going
        ("pytest-runs", "BA", 7 * 3600),  # not a pytest root
        ("pytest-of-", "BA", 7 * 3600),
    ],
)
def test_only_a_stale_root_an_administrator_owns_is_touched(tmp_path, name, owner, age):
    rig = PytestRig(tmp_path)
    kept = rig.root_of(name, owner, age)
    rig.ask(PYTEST)
    assert rig.fire() == 0
    assert kept.exists()
    assert rig.results[PYTEST]["result"] == worker.HEALTHY


def test_system_as_owner_counts_and_the_owner_is_read_off_sddl(tmp_path):
    rig = PytestRig(tmp_path)
    rig.root_of(owner="SY")
    assert worker.pytest_unhealthy(rig.machine, rig.layout).startswith("1 pytest root(s)")
    assert worker.sddl_owner("O:BAG:SYD:(A;;FA;;;BA)") == "BA"
    assert worker.sddl_owner("O:S-1-5-21-9-1001D:") == "S-1-5-21-9-1001"
    assert worker.sddl_owner("D:(A;;FA;;;BA)") == ""


def test_no_users_folder_finds_nothing(tmp_path):
    rig = PytestRig(tmp_path)
    layout = worker.Layout(str(rig.root), str(rig.spool), str(rig.home), "", str(tmp_path / "none"))
    assert worker.stranded_roots(rig.machine, layout) == []


def test_off_windows_the_owner_is_never_read(monkeypatch):
    monkeypatch.setattr(worker.sys, "platform", "linux")
    assert worker.path_owner("C:/x") == ""


def test_pytest_recover_says_each_root_and_unlink_link_takes_a_file_link_too(tmp_path):
    rig = PytestRig(tmp_path)
    left = rig.root_of()
    assert worker.pytest_recover(rig.machine, rig.layout) == (True, [f"cleared {left}"])
    plain = tmp_path / "file"
    plain.touch()
    worker.unlink_link(str(plain))  # `rmdir` refuses a file, so `unlink` takes it
    assert not plain.exists()


def test_purge_refuses_a_path_outside_its_trash(tmp_path):
    """The walk is path-based, which is safe only where no unelevated process writes."""
    outside = tmp_path / "victim"
    outside.mkdir()
    with pytest.raises(ValueError, match="not under"):
        worker.purge(str(outside), str(tmp_path / "trash"))
    assert outside.exists()


def test_a_root_that_will_not_move_fails_and_says_which(tmp_path, monkeypatch):
    rig = PytestRig(tmp_path)
    left = rig.root_of()

    def refused(_src, _dst):
        raise PermissionError("in use")

    monkeypatch.setattr(worker.os, "rename", refused)
    rig.ask(PYTEST)
    assert rig.fire() == 1
    assert left.exists()
    assert rig.results[PYTEST]["result"] == worker.FAILED
    assert f"{left} not cleared: PermissionError" in (rig.home / worker.LOG_NAME).read_text(
        encoding="utf-8"
    )


def test_the_verb_runs_at_most_hourly(tmp_path):
    rig = PytestRig(tmp_path)
    rig.root_of()
    rig.ask(PYTEST)
    rig.fire()
    again = rig.root_of()
    rig.ask(PYTEST)
    rig.clock += worker.PYTEST_EVERY - 1
    rig.fire()
    assert again.exists()
    assert rig.results[PYTEST]["result"] == worker.REFUSED


@windows_only
def test_a_junction_inside_a_root_goes_and_its_target_stays(tmp_path):
    import _winapi

    rig = PytestRig(tmp_path)
    left = rig.root_of()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious.dll").touch()
    _winapi.CreateJunction(str(victim), str(left / "pytest-0" / "link"))
    os.utime(left, (NOW - 7 * 3600, NOW - 7 * 3600))
    rig.ask(PYTEST)
    assert rig.fire() == 0
    assert not left.exists()
    assert (victim / "precious.dll").exists()


@windows_only
def test_a_root_that_is_a_junction_is_not_followed(tmp_path):
    """The swap the rename exists for: a `pytest-of-*` that names a system folder."""
    import _winapi

    rig = PytestRig(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious.dll").touch()
    link = rig.temp / "pytest-of-alexa"
    _winapi.CreateJunction(str(victim), str(link))
    rig.owners[str(link)] = "BA"
    assert worker.stranded_roots(rig.machine, rig.layout) == []
    assert (victim / "precious.dll").exists()


@windows_only
def test_a_temp_that_is_a_junction_is_not_walked(tmp_path):
    import _winapi

    rig = PytestRig(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "pytest-of-alexa").mkdir(parents=True)
    os.rmdir(rig.temp)
    _winapi.CreateJunction(str(elsewhere), str(rig.temp))
    rig.owners[str(rig.temp / "pytest-of-alexa")] = "BA"
    assert worker.stranded_roots(rig.machine, rig.layout) == []


# --- defender-exclusions ------------------------------------------------------------


class DefenderRig(Rig):
    """A profile with some of the listed folders, and a Defender that holds `held` and
    takes whatever `Add-MpPreference` names unless `refuses`."""

    def __init__(self, tmp_path: Path, refuses: bool = False, answers: bool = True):
        super().__init__(tmp_path)
        self.users = tmp_path / "Users"
        self.profile = self.users / "alexa"
        for parts in (("vs-code",), ("AppData", "Roaming", "uv")):
            self.profile.joinpath(*parts).mkdir(parents=True)
        self.layout = worker.Layout(
            str(self.root), str(self.spool), str(self.home), users=str(self.users)
        )
        self.paths: set[str] = set()
        self.processes: set[str] = set()
        self.refuses = refuses
        self.answers = answers
        self.added: list[tuple[str, ...]] = []

    def defender(self) -> str:
        if not self.answers:
            return ""
        return "\r\n".join([*sorted(self.paths), worker.DEFENDER_MARK, *sorted(self.processes)])

    def run(self, argv, timeout):
        self.added.append(tuple(argv))
        if self.refuses:
            return 1
        line = argv[-1]
        named = re.findall(r"'((?:[^']|'')*)'", line)
        for value in named:
            value = value.replace("''", "'")
            (self.processes if value.endswith(".exe") else self.paths).add(value)
        return 0

    @property
    def machine(self):
        return worker.Machine(
            self.run, self.query, lambda: self.clock, lambda _s: None, defender=self.defender
        )

    @property
    def wanted(self) -> set[str]:
        return {str(self.profile / "vs-code"), str(self.profile / "AppData" / "Roaming" / "uv")}


def test_defender_exclusions_are_added_with_no_request(tmp_path):
    rig = DefenderRig(tmp_path)
    assert worker.guarded(rig.layout, rig.machine) == 0
    assert rig.paths == rig.wanted
    assert rig.processes == set(worker.DEFENDER_PROCESSES)
    assert rig.results[DEFENDER]["result"] == worker.RECOVERED
    assert rig.left == [], "nothing was asked, and nothing is left in the spool"


def test_folders_that_exist_are_the_only_ones_named(tmp_path):
    """A profile with no Docker gets no Docker exclusion: the list is what is there."""
    rig = DefenderRig(tmp_path)
    assert set(worker.profile_folders(rig.layout)) == rig.wanted


def test_a_held_exclusion_is_not_added_again_and_case_does_not_matter(tmp_path):
    rig = DefenderRig(tmp_path)
    rig.paths = {path.upper() for path in rig.wanted}
    rig.processes = {name.upper() for name in worker.DEFENDER_PROCESSES}
    assert worker.guarded(rig.layout, rig.machine) == 0
    assert rig.added == []
    assert rig.results[DEFENDER]["result"] == worker.HEALTHY


def test_the_check_runs_once_a_window(tmp_path):
    rig = DefenderRig(tmp_path)
    worker.guarded(rig.layout, rig.machine)
    rig.paths.clear()
    rig.clock += worker.DEFENDER_EVERY - 1
    worker.guarded(rig.layout, rig.machine)
    assert len(rig.added) == 1, "inside the window nothing is checked"
    rig.clock += 1
    worker.guarded(rig.layout, rig.machine)
    assert len(rig.added) == 2


def test_an_exclusion_that_does_not_take_fails_the_run(tmp_path):
    rig = DefenderRig(tmp_path, refuses=True)
    assert worker.guarded(rig.layout, rig.machine) == 1
    assert rig.results[DEFENDER]["result"] == worker.FAILED


def test_no_defender_is_never_checked(tmp_path):
    rig = DefenderRig(tmp_path)
    machine = worker.Machine(rig.run, rig.query, lambda: rig.clock, lambda _s: None)
    assert worker.guarded(rig.layout, machine) == 0
    assert rig.added == []
    assert DEFENDER not in json.loads((rig.home / worker.RESULTS_NAME).read_text("utf-8"))


def test_a_defender_that_does_not_answer_is_left_alone(tmp_path):
    """Another antivirus: `Get-MpPreference` fails, and there is nothing to keep."""
    rig = DefenderRig(tmp_path, answers=False)
    assert worker.guarded(rig.layout, rig.machine) == 0
    assert rig.added == []
    assert worker.held_exclusions(rig.machine) is None
    assert worker.missing_exclusions(rig.machine, rig.layout) is None
    assert worker.defender_unhealthy(rig.machine, rig.layout) == ""
    assert worker.defender_recover(rig.machine, rig.layout)[0] is False


def test_a_profile_name_outside_the_shape_is_skipped(tmp_path):
    rig = DefenderRig(tmp_path)
    odd = rig.users / "o'brien; Remove-Item C:\\"
    try:
        (odd / "vs-code").mkdir(parents=True)
    except OSError:
        odd = rig.users / "o'brien"
        (odd / "vs-code").mkdir(parents=True)
    assert set(worker.profile_folders(rig.layout)) == rig.wanted
    assert worker.PROFILE_NAME.match("alexa")
    assert not worker.PROFILE_NAME.match("o'brien")


def test_every_value_reaches_powershell_single_quoted():
    argv = worker.add_exclusions_argv(["C:\\a b", "C:\\it's"], ["x.exe"])
    assert argv[:-1] == worker.DEFENDER_SHELL
    assert argv[-1] == (
        "Add-MpPreference -ExclusionPath 'C:\\a b','C:\\it''s' -ExclusionProcess 'x.exe'"
    )
    assert worker.ps_quoted("$env:x") == "'$env:x'"
    assert (
        worker.add_exclusions_argv([], ["x.exe"])[-1]
        == "Add-MpPreference -ExclusionProcess 'x.exe'"
    )


def test_every_program_the_verb_runs_is_a_literal_path():
    assert worker.POWERSHELL == worker.SYSTEM32 + r"\WindowsPowerShell\v1.0\powershell.exe"
    assert worker.DEFENDER_QUERY[: len(worker.DEFENDER_SHELL)] == worker.DEFENDER_SHELL
    assert {verb for verb, spec in worker.VERBS.items() if spec.standing} == {DEFENDER, SCHEDULER}


# --- scheduler-log ------------------------------------------------------------------


class SchedulerRig(Rig):
    """A Task Scheduler log that is `said`, and turns on when asked unless `refuses`."""

    def __init__(self, tmp_path: Path, said: str = "enabled: false", refuses: bool = False):
        super().__init__(tmp_path)
        self.said = said
        self.refuses = refuses

    def run(self, argv, timeout):
        self.ran.append(tuple(argv))
        if self.refuses:
            return 5
        self.said = "enabled: true"
        return 0

    @property
    def machine(self):
        # As wevtutil prints it: the setting on a line of its own among the others.
        return worker.Machine(
            self.run,
            self.query,
            lambda: self.clock,
            scheduler_log=lambda: f"name: x\r\n{self.said}\r\ntype: Operational\r\n",
        )


def test_the_schedulers_log_is_enabled_with_no_request_and_again_after_a_reset(tmp_path):
    rig = SchedulerRig(tmp_path)
    assert rig.fire() == 0
    assert rig.ran == [worker.SCHEDULER_LOG_ENABLE]
    assert rig.results[SCHEDULER]["result"] == worker.RECOVERED
    rig.said = "enabled: false"  # a Windows upgrade
    rig.clock += worker.SCHEDULER_LOG_EVERY - 1
    rig.fire()
    assert len(rig.ran) == 1, "inside the window nothing is checked"
    rig.clock += 1
    rig.fire()
    assert len(rig.ran) == 2


@pytest.mark.parametrize("said", ["enabled: true", "", "Access is denied."])
def test_a_schedulers_log_that_is_on_or_does_not_answer_is_left_alone(tmp_path, said):
    rig = SchedulerRig(tmp_path, said)
    assert rig.fire() == 0
    assert rig.ran == []


def test_a_schedulers_log_that_stays_off_fails_the_run(tmp_path):
    rig = SchedulerRig(tmp_path, refuses=True)
    assert rig.fire() == 1
    assert rig.results[SCHEDULER]["result"] == worker.FAILED
    assert worker.scheduler_log_recover(rig.machine) == (False, ["wevtutil exited 5"])
    assert worker.scheduler_log_unhealthy(rig.machine)


def test_the_schedulers_log_is_named_by_literal_argvs():
    assert worker.WEVTUTIL == worker.SYSTEM32 + r"\wevtutil.exe"
    log = "Microsoft-Windows-TaskScheduler/Operational"
    assert worker.SCHEDULER_LOG_QUERY == (worker.WEVTUTIL, "gl", log)
    assert worker.SCHEDULER_LOG_ENABLE == (worker.WEVTUTIL, "sl", log, "/e:true")


def test_a_standing_verb_whose_window_cannot_be_saved_does_not_run(tmp_path, monkeypatch):
    rig = DefenderRig(tmp_path)

    def refuse(_path, _limits):
        raise OSError("read-only")

    monkeypatch.setattr(worker, "write_limits", refuse)
    report = worker.stand(DEFENDER, {}, rig.layout, rig.machine)
    assert report.failed and rig.added == []
    assert report.results[DEFENDER][0] == worker.REFUSED


@windows_only
def test_a_listed_folder_that_is_a_junction_is_not_excluded(tmp_path):
    import _winapi

    rig = DefenderRig(tmp_path)
    victim = tmp_path / "Windows"
    victim.mkdir()
    _winapi.CreateJunction(str(victim), str(rig.profile / ".devkit"))
    assert str(rig.profile / ".devkit") not in worker.profile_folders(rig.layout)
