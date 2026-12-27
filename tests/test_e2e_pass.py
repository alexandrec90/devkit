"""`scripts/e2e-pass.py`: each project's local end-to-end run, at night, once idle."""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import subprocess
from pathlib import Path

import project_registry
import pytest
from support import load_script

e2e_pass = load_script("scripts/e2e-pass.py")
e2e = load_script("scripts/e2e.py")
results = e2e_pass.e2e_results
FRESH_PATH = e2e_pass.fresh_path

NIGHT = _dt.datetime(2026, 11, 2, 1, 0)


@pytest.fixture(autouse=True)
def _no_machine_path(monkeypatch):
    """A run under the default seams never rewrites the suite's own PATH."""
    monkeypatch.setattr(e2e_pass, "fresh_path", lambda windows=False: None)


def test_the_flag_the_pass_sets_is_the_one_the_contract_reads():
    assert e2e_pass.ENV_FLAG == e2e.ENV_FLAG


# --- idle ---------------------------------------------------------------------------------


def test_the_deadline_is_the_next_until_after_now():
    assert e2e_pass.deadline_at("06:30", NIGHT) == _dt.datetime(2026, 11, 2, 6, 30)
    late = _dt.datetime(2026, 11, 2, 7, 0)
    assert e2e_pass.deadline_at("06:30", late) == _dt.datetime(2026, 11, 3, 6, 30)


class Clock:
    def __init__(self, start: _dt.datetime):
        self.at = start
        self.slept: list[float] = []

    def now(self) -> _dt.datetime:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.at += _dt.timedelta(seconds=seconds)


def test_an_already_idle_machine_runs_at_once():
    clock = Clock(NIGHT)
    deadline = NIGHT + _dt.timedelta(hours=5)
    assert e2e_pass.wait_for_idle(600, deadline, idle=lambda: 900, now=clock.now, sleep=clock.sleep)
    assert clock.slept == []


def test_someone_working_late_is_waited_out_in_steps_no_longer_than_the_stillness_owed():
    clock = Clock(NIGHT)
    answers = iter([0.0, 30.0, 500.0, 650.0])
    deadline = NIGHT + _dt.timedelta(hours=5)
    assert e2e_pass.wait_for_idle(
        600, deadline, idle=lambda: next(answers), now=clock.now, sleep=clock.sleep, poll=120
    )
    assert clock.slept == [120, 120, 100]


def test_a_machine_never_idle_before_the_deadline_is_given_up_on():
    clock = Clock(NIGHT)
    deadline = NIGHT + _dt.timedelta(minutes=10)
    assert not e2e_pass.wait_for_idle(
        600, deadline, idle=lambda: 0.0, now=clock.now, sleep=clock.sleep, poll=120
    )
    assert sum(clock.slept) == 600


def test_idle_is_forever_where_there_is_no_session_to_disturb(monkeypatch):
    monkeypatch.setattr(e2e_pass.sys, "platform", "linux")
    assert e2e_pass.idle_seconds() == float("inf")


# --- one project --------------------------------------------------------------------------


def fake_git(
    branch: str = "main",
    dirty: str = "",
    fetch: int = 0,
    ff: int = 0,
    log=None,
    on_origin: bool = True,
    tip: str = "b31b60cbbbbb",
):
    """`on_origin`: whether origin's tip carries the contract. `tip` "" is no origin."""

    def git(*args):
        if log is not None:
            log.append(args)
        out, code = "", 0
        if args[0] == "fetch":
            code = fetch
        elif args[:2] == ("branch", "--show-current"):
            out = branch
        elif args[0] == "status":
            out = dirty
        elif args[0] == "merge":
            code = ff
        elif args[0] == "cat-file":
            code = 0 if on_origin else 1
        elif args[0] == "rev-parse":
            out, code = tip, 0 if tip else 1
        return subprocess.CompletedProcess(args, code, f"{out}\n", "fatal: said so" if code else "")

    return git


def test_a_checkout_on_its_clean_default_branch_is_brought_to_origins_tip():
    log: list = []
    assert e2e_pass.prepare(fake_git(log=log), "main") == ("b31b60cbbbbb", "")
    assert ("merge", "--ff-only", "--quiet", "origin/main") in log


@pytest.mark.parametrize(
    ("git", "why"),
    [
        (fake_git(fetch=1), "git fetch failed: fatal: said so"),
        (fake_git(branch="agent/x"), "checkout is on agent/x, not main"),
        (fake_git(branch=""), "checkout is on a detached HEAD, not main"),
        (fake_git(dirty=" M a.py"), "checkout has uncommitted changes to tracked files"),
        (fake_git(ff=1), "cannot fast-forward to origin/main: fatal: said so"),
    ],
)
def test_a_checkout_someone_is_working_in_is_left_alone_with_the_reason(git, why):
    assert e2e_pass.prepare(git, "main") == ("", why)


def _run(code: int, out: str = ""):
    seen: dict = {}

    def runner(argv, timeout, **kwargs):
        seen.update(argv=argv, timeout=timeout, **kwargs)
        return subprocess.CompletedProcess(argv, code, out, "")

    return runner, seen


def _project(
    tmp_path: Path,
    name: str = "carameli",
    git=None,
    code: int = 0,
    out: str = "",
    machine: str = "",
):
    runner, seen = _run(code, out)
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit",
        now=lambda: NIGHT,
        git_for=lambda _p: git or fake_git(),
        runner=runner,
        machine=lambda _p: machine,
    )
    return e2e_pass.run_project(name, tmp_path / name, 60, seams), seen


def test_a_pc_that_cannot_run_the_tier_is_a_skip_never_the_projects_red(tmp_path, monkeypatch):
    # ee139ae2: photolab was filed red on a Docker engine that would not start.
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    why = f"{e2e_pass.ENGINE_SILENT}: Docker Desktop is unable to start"
    result, seen = _project(tmp_path, machine=why)
    assert (result.status, result.reason) == (results.SKIPPED, why)
    assert seen == {}
    assert e2e_pass.skipped_since("carameli", tmp_path / "devkit") == (NIGHT, why)


def test_a_pc_that_cannot_run_the_tier_leaves_a_red_on_record(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    red, _ = _project(tmp_path, code=1, out="FAILED tests/t.py::test_a - boom\n")
    _project(tmp_path, machine=e2e_pass.ENGINE_SILENT)
    assert results.read("carameli", tmp_path / "devkit") == red


def test_a_failed_fetch_leaves_a_pass_on_record(tmp_path, monkeypatch):
    """156cfc81: a run by hand over SSH could not fetch, and its skip replaced the pass
    data-lake had earned that evening."""
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    root = tmp_path / "devkit"
    green, _ = _project(tmp_path)
    assert green.status == results.PASSED
    skipped, _ = _project(tmp_path, git=fake_git(fetch=1))
    assert skipped.status == results.SKIPPED
    assert results.read("carameli", root) == green
    assert e2e_pass.skipped_since("carameli", root)[1] == skipped.reason


def test_a_later_skip_replaces_an_earlier_one(tmp_path):
    start = results.Result(project="carameli", status=results.SKIPPED, base="main")
    seams = e2e_pass.Seams(root=tmp_path, now=lambda: NIGHT)
    e2e_pass.record_skip(start, "first", seams)
    e2e_pass.record_skip(start, "second", seams)
    assert results.read("carameli", tmp_path).reason == "second"


@pytest.mark.parametrize(("sha", "kept"), [("b31b60cbbbbb", False), ("older", True)])
def test_a_skip_is_over_once_the_verdict_on_record_is_the_tips(tmp_path, sha, kept):
    """Nothing is owed at a tip already judged, so no run comes to clear the skip, and a
    day later it would fail the job."""
    root = tmp_path / "devkit"
    finished = (NOON - _dt.timedelta(minutes=5)).isoformat()
    results.write(results.Result("carameli", results.PASSED, sha=sha, finished=finished), root)
    e2e_pass.note_skip("carameli", "git fetch failed", root, NOON)
    assert _due_run(tmp_path, ["carameli"], idle=60)[:2] == (0, [])
    assert (e2e_pass.skipped_since("carameli", root)[0] is not None) is kept


def test_record_skip_keeps_when_the_skip_began_and_writes_a_result(tmp_path):
    seams = e2e_pass.Seams(root=tmp_path, now=lambda: NIGHT)
    start = results.Result(project="carameli", status=results.SKIPPED, base="main")
    recorded = e2e_pass.record_skip(start, "why", seams)
    assert (recorded.reason, recorded.finished) == ("why", NIGHT.isoformat(timespec="seconds"))
    assert results.read("carameli", tmp_path) == recorded
    assert e2e_pass.skipped_since("carameli", tmp_path) == (NIGHT, "why")


def test_a_checkout_without_a_stack_never_asks_the_engine(tmp_path):
    def run(*_a, **_k):
        pytest.fail("the engine was asked for a project with no compose file")

    assert e2e_pass.engine_silence(tmp_path, run) == ""


def test_a_stack_on_an_answering_engine_runs(tmp_path):
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    assert e2e_pass.engine_silence(tmp_path, lambda *_a, **_k: (0, "29.1.0")) == ""


def test_a_stack_on_a_silent_engine_is_waited_for_then_named(tmp_path, monkeypatch):
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    said = "failed to connect to the docker API at npipe:////./pipe/docker_engine"
    waited = []
    monkeypatch.setattr(
        e2e_pass.collector_tasks,
        "await_engine",
        lambda checkout, run: waited.append(checkout) or (1, said + "\nmore"),
    )
    monkeypatch.setattr(e2e_pass.collector_tasks, "reboot_pending", lambda: False)
    why = e2e_pass.engine_silence(tmp_path, lambda *_a, **_k: (1, said))
    assert why == f"{e2e_pass.ENGINE_SILENT}: {said}"
    assert waited == [tmp_path]


def test_a_silent_engine_on_a_pc_owing_a_reboot_names_the_reboot(tmp_path, monkeypatch):
    """0e3de90b: WSL2 would not start until Windows took the reboot it had pending, and
    nothing said so: the fixer found `RebootPending` by hand."""
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(e2e_pass.collector_tasks, "await_engine", lambda c, r: (1, "down"))
    monkeypatch.setattr(e2e_pass.collector_tasks, "reboot_pending", lambda: True)
    why = e2e_pass.engine_silence(tmp_path, lambda *_a, **_k: (1, "down"))
    assert why == f"{e2e_pass.ENGINE_SILENT}: down -- {e2e_pass.collector_tasks.REBOOT_STEP}"
    assert "shutdown /r" in why


def test_an_engine_that_comes_up_while_waited_for_runs(tmp_path, monkeypatch):
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(e2e_pass.collector_tasks, "await_engine", lambda c, r: (0, "29.1.0"))
    assert e2e_pass.engine_silence(tmp_path, lambda *_a, **_k: (1, "")) == ""


def test_the_path_a_run_inherits_has_the_registrys_entries_and_dockers(monkeypatch):
    # 291ad399: the job's PATH had lost node's and Docker's machine entries.
    monkeypatch.setenv("PATH", r"C:\uv")
    monkeypatch.setattr(
        e2e_pass.machine_path, "machine_path", lambda: "C:\\Program Files\\nodejs\\"
    )
    monkeypatch.setattr(e2e_pass.machine_path, "user_path", lambda: None)
    FRESH_PATH(windows=True)
    assert e2e_pass.os.environ["PATH"].split(";") == [
        r"C:\uv",
        "C:\\Program Files\\nodejs\\",
        e2e_pass.collector_tasks.DOCKER_BIN,
    ]


def test_the_path_is_left_alone_off_windows(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin")
    FRESH_PATH(windows=False)
    assert e2e_pass.os.environ["PATH"] == "/usr/bin"


def test_the_machine_seam_refreshes_the_path_before_asking_the_engine(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(e2e_pass, "fresh_path", lambda: calls.append("path"))
    monkeypatch.setattr(e2e_pass, "engine_silence", lambda p: calls.append("engine") or "x")
    assert e2e_pass.machine_unready(tmp_path) == "x"
    assert calls == ["path", "engine"]


def test_the_contract_runs_in_the_checkout_under_its_own_interpreter_with_the_flag(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    venv = tmp_path / "carameli" / ".venv" / "Scripts" / "python.exe"
    venv.parent.mkdir(parents=True)
    venv.write_text("", encoding="utf-8")
    _result, seen = _project(tmp_path)
    assert seen["argv"] == [str(venv), str(tmp_path / "carameli" / "scripts" / "e2e.py")]
    assert seen["cwd"] == str(tmp_path / "carameli")
    assert seen["env"][e2e_pass.ENV_FLAG] == "1"
    assert seen["timeout"] == 60


def test_a_green_run_is_recorded_at_the_commit_it_tested(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    result, _ = _project(tmp_path, out="4 passed\n")
    assert (result.status, result.sha, result.signature) == (results.PASSED, "b31b60cbbbbb", ())
    assert results.read("carameli", tmp_path / "devkit") == result
    output = results.result_dir("carameli", tmp_path / "devkit") / results.OUTPUT_FILE
    assert "4 passed" in output.read_text(encoding="utf-8")


def test_a_red_run_is_recorded_with_what_it_named(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    result, _ = _project(tmp_path, code=1, out="FAILED tests/t.py::test_a - boom\n")
    assert result.status == results.FAILED
    assert result.signature == ("tests/t.py::test_a",)
    assert results.read("carameli", tmp_path / "devkit") == result


def test_a_hung_run_is_red_and_says_it_timed_out(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    result, _ = _project(tmp_path, code=e2e_pass.sweep.TIMED_OUT)
    assert (result.status, result.reason) == (results.FAILED, "timed out")


def test_a_skipped_checkout_is_recorded_and_its_contract_never_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    result, seen = _project(tmp_path, git=fake_git(branch="agent/x"))
    assert (result.status, result.reason) == (results.SKIPPED, "checkout is on agent/x, not main")
    assert seen == {}
    assert results.read("carameli", tmp_path / "devkit") == result


def test_a_tier_handed_to_ci_is_recorded_at_the_tip_and_never_run_here(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / ".devkit.toml").write_text(
        '[delivery]\nflow = "direct"\ne2e = "ci"\n', encoding="utf-8"
    )
    result, seen = _project(tmp_path)
    assert seen == {}, "the contract ran on the PC although CI owns it"
    assert (result.status, result.sha, result.reason) == (
        results.SKIPPED,
        "b31b60cbbbbb",
        e2e_pass.IN_CI,
    )
    assert results.read("carameli", tmp_path / "devkit") == result


@pytest.mark.parametrize(
    "text",
    [None, "", "[delivery]\n", '[delivery]\ne2e = "local"\n', "e2e = 'ci'\n", "[delivery\n"],
)
def test_anything_but_delivery_e2e_ci_leaves_the_tier_on_this_pc(tmp_path, text):
    if text is not None:
        (tmp_path / ".devkit.toml").write_text(text, encoding="utf-8")
    assert e2e_pass.runs_in_ci(tmp_path) is False


def test_a_tier_handed_to_ci_is_still_read_from_a_clean_checkout_only(tmp_path, monkeypatch):
    # A checkout someone works in is not this pass's to move, CI tier or not.
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / ".devkit.toml").write_text(
        '[delivery]\ne2e = "ci"\n', encoding="utf-8"
    )
    result, _ = _project(tmp_path, git=fake_git(branch="agent/x"))
    assert result.reason == "checkout is on agent/x, not main"


# --- the pass -----------------------------------------------------------------------------


REGISTERED: list[str] = []


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    """The project registry, as `_checkouts` last set it: the pass reads its projects
    there."""
    REGISTERED.clear()
    monkeypatch.setattr(project_registry, "all_projects", lambda *_a, **_k: list(REGISTERED))


def _checkouts(tmp_path: Path, names: list[str], opted: list[str]) -> Path:
    """A projects root under `tmp_path` holding `names`, registered, the `opted` ones
    with an e2e tier; the root."""
    REGISTERED[:] = names
    for name in names:
        (tmp_path / name / "scripts").mkdir(parents=True)
        if name in opted:
            (tmp_path / name / "scripts" / "e2e.py").write_text("", encoding="utf-8")
    return tmp_path


def _args(**fields) -> argparse.Namespace:
    base = {"no_wait": False, "idle_minutes": 10.0, "until": "06:30", "timeout_minutes": 45.0}
    return argparse.Namespace(**(base | fields))


def _recording():
    ran: list[str] = []

    def run_one(name, _project_dir, _timeout, _seams):
        ran.append(name)
        return results.Result(project=name, status=results.PASSED, sha="abc")

    return ran, run_one


def test_a_project_whose_origin_has_no_contract_is_recorded_red_and_never_run(
    tmp_path, monkeypatch, capsys
):
    """Every project owes the tier: a missing one is red, which sends its fixer to write
    it, where it used to be listed and forgotten."""
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    checkouts = _checkouts(tmp_path, ["carameli", "roguelike"], opted=["carameli"])
    ran, run_one = _recording()
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit",
        idle=lambda: 1e9,
        now=lambda: NIGHT,
        git_for=lambda _p: fake_git(on_origin=False),
    )
    code = e2e_pass.run_pass(checkouts, [], _args(), seams, run_one)
    assert (code, ran) == (0, ["carameli"])
    recorded = results.read("roguelike", tmp_path / "devkit")
    assert recorded is not None
    assert (recorded.status, recorded.sha, recorded.signature) == (
        results.FAILED,
        "b31b60cbbbbb",
        (results.MISSING,),
    )
    assert "roguelike: FAILED at b31b60cbb -- scripts/e2e.py is missing" in capsys.readouterr().out


def test_a_checkout_behind_an_origin_that_has_the_contract_is_run(tmp_path, monkeypatch):
    """The fast-forward brings the script in; the tier a fixer merged must stop the red
    the next night even though the static checkout had not pulled it yet."""
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    checkouts = _checkouts(tmp_path, ["carameli", "roguelike"], opted=["carameli"])
    ran, run_one = _recording()
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit", idle=lambda: 1e9, now=lambda: NIGHT, git_for=lambda _p: fake_git()
    )
    assert e2e_pass.run_pass(checkouts, [], _args(), seams, run_one) == 0
    assert ran == ["carameli", "roguelike"]
    assert results.read("roguelike", tmp_path / "devkit") is None


def test_record_missing_answers_none_when_origin_has_the_contract(tmp_path):
    seams = e2e_pass.Seams(root=tmp_path, now=lambda: NIGHT, git_for=lambda _p: fake_git())
    assert e2e_pass.record_missing("carameli", tmp_path / "carameli", seams) is None
    assert not results.result_dir("carameli", tmp_path).exists()


def test_with_no_origin_a_missing_tier_is_a_skip_no_fixer_could_branch_from(tmp_path):
    seams = e2e_pass.Seams(
        root=tmp_path, now=lambda: NIGHT, git_for=lambda _p: fake_git(on_origin=False, tip="")
    )
    result = e2e_pass.record_missing("homelab", tmp_path / "homelab", seams)
    assert result is not None
    assert (result.status, result.reason, result.signature) == (
        results.SKIPPED,
        "no origin/main",
        (),
    )


def test_to_run_after_all_returns_only_what_origin_already_has(tmp_path, monkeypatch, capsys):
    checkouts = _checkouts(tmp_path, ["a", "b"], opted=[])
    asked = {"a": fake_git(), "b": fake_git(on_origin=False)}
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit", now=lambda: NIGHT, git_for=lambda path: asked[path.name]
    )
    assert e2e_pass.to_run_after_all(checkouts, ["a", "b"], seams) == ["a"]
    assert "b: FAILED" in capsys.readouterr().out


def test_a_night_with_no_idle_runs_nothing_and_is_not_a_failure(tmp_path, capsys):
    """The job exits 0: a failure would file a ledger row for someone working late."""
    checkouts = _checkouts(tmp_path, ["carameli"], opted=["carameli"])
    ran, run_one = _recording()
    clock = Clock(_dt.datetime(2026, 11, 2, 6, 0))
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit", idle=lambda: 0.0, now=clock.now, sleep=clock.sleep
    )
    code = e2e_pass.run_pass(checkouts, [], _args(), seams, run_one)
    assert (code, ran) == (0, [])
    assert "never idle before 06:30; not run tonight: carameli" in capsys.readouterr().out


def test_by_hand_no_wait_runs_whoever_is_at_the_keyboard(tmp_path):
    checkouts = _checkouts(tmp_path, ["carameli", "devkit"], opted=["carameli", "devkit"])
    ran, run_one = _recording()
    seams = e2e_pass.Seams(root=tmp_path / "devkit", idle=lambda: 0.0)
    code = e2e_pass.run_pass(checkouts, ["devkit"], _args(no_wait=True), seams, run_one)
    assert (code, ran) == (0, ["devkit"])


def _health_recording():
    checked: list[list[str]] = []

    def health(_checkouts, names, _seams):
        checked.append(list(names))

    return checked, health


def test_health_runs_the_named_project_alone_with_no_test_tier(tmp_path):
    # fac9ab44: tvshell's mark had to start the whole `run --due` fire for its health check.
    checkouts = _checkouts(tmp_path, ["carameli", "tvshell"], opted=["carameli", "tvshell"])
    checked, health = _health_recording()
    seams = e2e_pass.Seams(root=tmp_path / "devkit", idle=lambda: 0.0)
    assert e2e_pass.run_health(checkouts, ["tvshell"], seams, health) == 0
    assert checked == [["tvshell"]]


def test_health_with_no_project_named_checks_every_one_tested_here(tmp_path):
    checkouts = _checkouts(tmp_path, ["carameli", "tvshell"], opted=[])
    checked, health = _health_recording()
    seams = e2e_pass.Seams(root=tmp_path / "devkit", idle=lambda: 0.0)
    assert e2e_pass.run_health(checkouts, [], seams, health) == 0
    assert checked == [["carameli", "tvshell"]]


def test_health_refuses_a_project_not_in_the_registry(tmp_path, capsys):
    checkouts = _checkouts(tmp_path, ["carameli"], opted=[])
    checked, health = _health_recording()
    seams = e2e_pass.Seams(root=tmp_path / "devkit")
    assert e2e_pass.run_health(checkouts, ["nope"], seams, health) == 2
    assert checked == []
    assert "not in the project registry: nope" in capsys.readouterr().err


def test_the_health_verb_parses_its_projects():
    args = e2e_pass.build_parser().parse_args(["health", "tvshell"])
    assert (args.verb, args.projects) == ("health", ["tvshell"])


# --- the scheduled run ----------------------------------------------------------------------

NOON = _dt.datetime(2026, 11, 25, 12, 0)


def _last(status, sha="old", hours=5.0) -> object:
    finished = (NOON - _dt.timedelta(hours=hours)).isoformat()
    return results.Result("carameli", status, sha=sha, finished=finished)


@pytest.mark.parametrize(
    ("name", "last", "due"),
    [
        ("carameli", None, True),
        ("carameli", _last(results.PASSED), True),
        ("carameli", _last(results.PASSED, sha="tip"), False),
        ("carameli", _last(results.FAILED, sha="tip"), False),
        ("carameli", _last(results.PASSED, hours=1), False),
        ("carameli", _last(results.FAILED, hours=1.5), True),
        ("carameli", _last(results.SKIPPED, sha=""), True),
        ("radio", _last(results.PASSED), False),
        ("radio", _last(results.PASSED, hours=21), True),
        ("radio", _last(results.FAILED), True),
        ("devkit", _last(results.PASSED), True),
        ("carameli", results.Result("carameli", results.PASSED, sha="old"), True),
    ],
)
def test_a_project_is_owed_a_run_when_its_tip_moved_and_not_just_now(name, last, due):
    assert e2e_pass.is_due(name, last, "tip", NOON) is due
    assert not e2e_pass.is_due(name, last, "", NOON), "origin could not be read"


def _due_run(tmp_path, names, idle: float):
    tmp_path.mkdir(exist_ok=True)
    checkouts = _checkouts(tmp_path, names, opted=names)
    ran, run_one = _recording()
    log: list = []
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit",
        idle=lambda: idle * 60.0,
        now=lambda: NOON,
        git_for=lambda _path: fake_git(log=log),
    )
    order: list = []
    code = e2e_pass.run_due(
        checkouts,
        _args(due=True),
        seams,
        run_one,
        every_fire=(
            lambda _c, n, _s: order.append(("deploy", n)),
            lambda _c, n, _s: order.append(("health", n)),
            lambda _c, n, _s: order.append(("qa", n)),
        ),
    )
    assert order == [("deploy", names), ("health", names), ("qa", names)], (
        "what merged is deployed on every fire, then the installed programs are read, "
        "then robo QA judges what passed, before anything else"
    )
    return code, ran, log


def test_not_now_says_the_pc_is_in_use_or_short_of_disk(tmp_path):
    def seams(idle, disk):
        return e2e_pass.Seams(root=tmp_path, idle=lambda: idle, disk=lambda: disk)

    assert e2e_pass.not_now("carameli", 10, seams(599, 10**9)) == "not idle long enough"
    assert e2e_pass.not_now("carameli", 10, seams(600, 10**9)) == ""
    assert e2e_pass.not_now("carameli", 10, seams(600, 1))


def test_a_run_waits_for_the_session_at_the_desktop_and_gives_it_back(tmp_path, capsys):
    """110940cb: this job and a session each had the one tray and game to drive."""
    lease = e2e_pass.desktop_lease
    lease.take("a-session", "after-merge-tray", 30, tmp_path / "taken" / "devkit")
    assert _due_run(tmp_path / "taken", ["carameli"], idle=90)[:2] == (0, [])
    assert "after-merge-tray has the desktop" in capsys.readouterr().out
    assert _due_run(tmp_path / "free", ["carameli"], idle=90)[1] == ["carameli"]
    assert lease.holder(tmp_path / "free" / "devkit") is None


def test_a_pc_in_use_is_left_alone_without_so_much_as_a_fetch(tmp_path, capsys):
    assert _due_run(tmp_path, ["carameli"], idle=2) == (0, [], [])
    assert "the PC is in use" in capsys.readouterr().out


def test_the_deploy_the_health_check_and_robo_qa_are_the_real_ones_by_default():
    import inspect

    parameters = inspect.signature(e2e_pass.run_due).parameters
    assert parameters["every_fire"].default is e2e_pass.EVERY_FIRE
    assert e2e_pass.EVERY_FIRE == (
        e2e_pass.deploy_merged.deploy_all,
        e2e_pass.health_all,
        e2e_pass.robo_qa_all,
        e2e_pass.audit_changes,
    ), "deployed first, then read, then QA'd, then each change's trail brought up to date"


def test_health_all_hands_every_other_registered_project_over_for_its_pinned_checks(
    tmp_path, monkeypatch
):
    seen = []
    monkeypatch.setattr(e2e_pass, "registered", lambda: ["devkit", "tvshell", "radio"])
    monkeypatch.setattr(
        e2e_pass.runtime_health,
        "check_all",
        lambda root, names, seams, others: seen.append((root, names, others)) or [],
    )
    e2e_pass.health_all(tmp_path, ["tvshell"], e2e_pass.Seams())
    assert seen == [(tmp_path, ["tvshell"], ["devkit", "radio"])]


def test_the_change_trail_covers_every_registered_project_not_only_those_tested_here(
    tmp_path, monkeypatch
):
    seen = []
    monkeypatch.setattr(e2e_pass, "registered", lambda: ["tvshell", "data-lake"])
    monkeypatch.setattr(
        e2e_pass.change_audit, "audit_all", lambda c, n, s: seen.append((c, n, s.root)) or []
    )
    seams = e2e_pass.Seams(root=tmp_path)
    e2e_pass.audit_changes(tmp_path / "checkouts", ["tvshell"], seams)
    assert seen == [(tmp_path / "checkouts", ["tvshell", "data-lake"], tmp_path)]


def test_robo_qa_all_hands_the_jobs_root_git_and_clock_to_robo_qa(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(e2e_pass.robo_qa, "tend_all", lambda c, n, s: seen.append((c, n, s)) or [])
    git = fake_git()
    seams = e2e_pass.Seams(root=tmp_path, git_for=lambda _p: git, now=lambda: NOON)
    assert e2e_pass.robo_qa_all(tmp_path / "projects", ["tv"], seams) == []
    [(checkouts, names, qa)] = seen
    assert checkouts == tmp_path / "projects" and names == ["tv"]
    assert qa.root == tmp_path and qa.git_for(tmp_path) is git and qa.now() == NOON


# --- a checkout that refuses the tier for a day -----------------------------------------


def test_a_skip_is_noted_with_when_it_began_and_kept_across_fires(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    _project(tmp_path, git=fake_git(branch="land/x"))
    root = tmp_path / "devkit"
    assert e2e_pass.skipped_since("carameli", root) == (NIGHT, "checkout is on land/x, not main")
    later = NIGHT + _dt.timedelta(hours=5)
    e2e_pass.note_skip("carameli", "checkout has uncommitted changes", root, later)
    since, why = e2e_pass.skipped_since("carameli", root)
    assert since == NIGHT, "the refusal began at the first skip, whatever the reason now"
    assert why == "checkout has uncommitted changes"


def test_a_run_that_happens_clears_the_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    _project(tmp_path, git=fake_git(branch="land/x"))
    _project(tmp_path)
    assert e2e_pass.skipped_since("carameli", tmp_path / "devkit") == (None, "")
    e2e_pass.clear_skip("carameli", tmp_path / "devkit")  # nothing on record: no error
    assert e2e_pass.stuck(["carameli"], tmp_path / "devkit", NIGHT + _dt.timedelta(days=9)) == []


def test_a_skip_under_a_day_is_a_status_line_and_over_one_fails_the_job(tmp_path, capsys):
    """tvshell's checkout sat on a merged `land/` branch for eleven days, each night a
    quiet skip, while the health test in its tier went unrun."""
    root = tmp_path / "devkit"
    e2e_pass.note_skip("tvshell", "checkout is on land/x, not main", root, NIGHT)
    almost = NIGHT + e2e_pass.SKIP_CEILING - _dt.timedelta(minutes=1)
    assert e2e_pass.exit_for(["tvshell"], root, almost) == 0
    assert e2e_pass.exit_for(["tvshell"], root, NIGHT + e2e_pass.SKIP_CEILING) == 1
    said = capsys.readouterr().err
    assert said.startswith(e2e_pass.STUCK) and "tvshell (checkout is on land/x, not main" in said
    assert e2e_pass.exit_for(["carameli"], root, NIGHT + _dt.timedelta(days=30)) == 0


def test_a_skip_behind_an_owed_reboot_fails_the_job_within_the_hour(tmp_path, capsys):
    """alex-pc, 2026-12-19: photolab skipped from 04:40 on a silent engine behind a pending
    reboot, a fixer's step, while the fix pass held its red for a run that never came."""
    root = tmp_path / "devkit"
    why = f"{e2e_pass.ENGINE_SILENT}: timed out -- {e2e_pass.collector_tasks.REBOOT_STEP}"
    e2e_pass.note_skip("photolab", why, root, NIGHT)
    e2e_pass.note_skip("tvshell", "checkout is on land/x, not main", root, NIGHT)
    almost = NIGHT + e2e_pass.REBOOT_CEILING - _dt.timedelta(minutes=1)
    assert e2e_pass.exit_for(["photolab"], root, almost) == 0, "one silent fire rides out"
    later = NIGHT + e2e_pass.REBOOT_CEILING
    assert e2e_pass.exit_for(["photolab", "tvshell"], root, later) == 1
    said = capsys.readouterr().err
    assert said.startswith(e2e_pass.REBOOT_STUCK) and "photolab (" in said
    assert "tvshell" not in said, "a checkout on a branch still gets its day"


def test_the_ceiling_is_a_day_unless_the_reason_is_an_owed_reboot():
    assert e2e_pass.ceiling("checkout is on land/x, not main") == e2e_pass.SKIP_CEILING
    assert e2e_pass.ceiling(e2e_pass.ENGINE_SILENT) == e2e_pass.SKIP_CEILING
    owed = f"x -- {e2e_pass.collector_tasks.REBOOT_STEP}"
    assert e2e_pass.ceiling(owed) == e2e_pass.REBOOT_CEILING < e2e_pass.SKIP_CEILING


def test_an_unreadable_skip_record_is_no_skip(tmp_path):
    path = results.result_dir("tvshell", tmp_path) / e2e_pass.SKIP_FILE
    path.parent.mkdir(parents=True)
    path.write_text("not json", encoding="utf-8")
    assert e2e_pass.skipped_since("tvshell", tmp_path) == (None, "")


def test_the_scheduled_fire_fails_on_a_checkout_stuck_for_a_day_idle_or_not(tmp_path):
    root = tmp_path / "devkit"
    e2e_pass.note_skip(
        "carameli", "checkout is on land/x, not main", root, NOON - _dt.timedelta(days=2)
    )
    assert _due_run(tmp_path, ["carameli"], idle=2)[0] == 1, "a PC in use still says so"
    assert e2e_pass.STUCK.startswith("error:"), "log-wrap reads the cause from the error line"


def test_a_tier_that_opens_windows_waits_for_a_pc_that_was_left(tmp_path):
    assert "radio" in e2e_pass.OPENS_WINDOWS
    assert _due_run(tmp_path / "a", ["carameli", "radio"], idle=15)[1] == ["carameli"]
    assert _due_run(tmp_path / "b", ["carameli", "radio"], idle=90)[1] == ["carameli", "radio"]
    assert e2e_pass.idle_minutes_for("carameli", 10) == 10
    assert e2e_pass.idle_minutes_for("radio", 10) == e2e_pass.WINDOWED_IDLE_MINUTES


def test_devkit_waits_like_any_project_now_its_tier_opens_no_window():
    """devkit's tier drove VS Code's windows; with VS Code retired it opens none, so it
    runs on the ordinary idle wait and gap rather than once a day."""
    assert "devkit" not in e2e_pass.OPENS_WINDOWS
    assert e2e_pass.idle_minutes_for("devkit", 10) == 10


def test_a_judged_tip_is_not_run_again(tmp_path):
    judged = results.Result("carameli", results.PASSED, sha="b31b60cbbbbb", finished="x")
    results.write(judged, tmp_path / "devkit")
    assert _due_run(tmp_path, ["carameli"], idle=90)[1] == []


def test_the_tip_is_read_fresh_or_not_at_all(tmp_path):
    seams = e2e_pass.Seams(git_for=lambda _p: fake_git())
    assert e2e_pass.tip_of(tmp_path, seams) == "b31b60cbbbbb"
    offline = e2e_pass.Seams(git_for=lambda _p: fake_git(fetch=1))
    assert e2e_pass.tip_of(tmp_path, offline) == ""


def test_a_checkout_someone_is_working_in_never_hides_a_red(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    red = results.Result("carameli", results.FAILED, sha="a", signature=("t::x",))
    results.write(red, tmp_path / "devkit")
    result, _ = _project(tmp_path, git=fake_git(branch="agent/x"))
    assert result.status == results.SKIPPED
    assert results.read("carameli", tmp_path / "devkit") == red


def _assigned(checkouts: Path, hosts) -> None:
    """Set `devkit.localE2e`'s `hosts` in the `projects.toml` of the devkit checkout in
    `checkouts` -- where the pass reads it, as `Seams.root`."""
    devkit = checkouts / "devkit"
    devkit.mkdir(exist_ok=True)
    if isinstance(hosts, str):
        value = json.dumps(hosts)
    else:
        value = (
            "{" + ", ".join(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in hosts.items()) + "}"
        )
    (devkit / "projects.toml").write_text(
        f'[settings."{e2e_pass.SETTING}"]\nhosts = {value}\n', encoding="utf-8"
    )


def test_a_machine_hosts_does_not_name_tests_nothing_and_says_who_does(tmp_path, capsys):
    """Every PC registers the job and the registry is the same on all of them, so
    without an owner each would test every project and send its own fixer at one red."""
    checkouts = _checkouts(tmp_path, ["carameli", "devkit"], opted=["carameli", "devkit"])
    _assigned(checkouts, "desktop-a")
    ran, run_one = _recording()
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit", idle=lambda: 1e9, now=lambda: NIGHT, host="desktop-b"
    )
    assert e2e_pass.run_pass(checkouts, [], _args(), seams, run_one) == 0
    assert ran == []
    assert "carameli: tested by desktop-a, not here (desktop-b)" in capsys.readouterr().out


def test_projects_can_be_spread_across_machines(tmp_path):
    checkouts = _checkouts(tmp_path, ["carameli", "devkit"], opted=["carameli", "devkit"])
    _assigned(checkouts, {"*": "desktop-a", "carameli": "desktop-b"})
    root = tmp_path / "devkit"
    assert e2e_pass.tested_here(["carameli", "devkit"], "desktop-b", root) == ["carameli"]
    for host, expected in (("desktop-a", ["devkit"]), ("desktop-b", ["carameli"])):
        ran, run_one = _recording()
        seams = e2e_pass.Seams(root=root, idle=lambda: 1e9, now=lambda: NIGHT, host=host)
        e2e_pass.run_pass(checkouts, [], _args(), seams, run_one)
        assert ran == expected, host


def test_a_project_assigned_to_a_host_with_no_heartbeat_is_tested_here(tmp_path, capsys):
    """2026-11-28: every project but tvshell was assigned a laptop that had not run the
    tier for days, so it ran nowhere. A host beating keeps its projects; one silent loses
    them to whoever fires; heartbeats nobody could read keep the assignment."""
    checkouts = _checkouts(tmp_path, ["carameli", "devkit"], opted=["carameli", "devkit"])
    _assigned(checkouts, {"*": "desktop-a", "carameli": "desktop-b"})
    root = tmp_path / "devkit"
    names = ["carameli", "devkit"]

    assert e2e_pass.tested_here(names, "desktop-b", root, frozenset()) == names
    assert "devkit: tested here -- desktop-a has not been seen in 3 days" in (
        capsys.readouterr().out
    )
    alive = frozenset({"desktop-a"})
    assert e2e_pass.tested_here(names, "desktop-b", root, alive) == ["carameli"]
    assert e2e_pass.tested_here(names, "desktop-b", root, None) == ["carameli"]

    ran, run_one = _recording()
    seams = e2e_pass.Seams(
        root=root,
        idle=lambda: 1e9,
        now=lambda: NIGHT,
        host="desktop-b",
        alive=lambda _r, _h: frozenset(),
    )
    e2e_pass.run_pass(checkouts, [], _args(), seams, run_one)
    assert ran == names


def test_live_hosts_reads_every_heartbeat_or_says_it_could_not(monkeypatch):
    beats = iter([frozenset({"desktop-a"}), None])
    monkeypatch.setattr(e2e_pass.job_claims, "hosts_alive", lambda *_a: next(beats))
    assert e2e_pass.live_hosts(Path("devkit"), "desktop-b") == frozenset({"desktop-a"})
    assert e2e_pass.live_hosts(Path("devkit"), "desktop-b") is None


def test_a_silent_hosts_tests_are_taken_over_but_never_its_deploy_or_health(tmp_path, capsys):
    """2026-12-18: the laptop took tvshell's tier from desktop-ml5f3pj, and with it the
    deploy, which installed the TV helper on the laptop and started it at every sign-in."""
    names = ["tvshell", "devkit"]
    checkouts = _checkouts(tmp_path, names, opted=names)
    _assigned(checkouts, {"*": "desktop-b", "tvshell": "desktop-a"})
    ran, run_one = _recording()
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit",
        idle=lambda: 1e9,
        now=lambda: NOON,
        git_for=lambda _path: fake_git(),
        host="desktop-b",
        alive=lambda _r, _h: frozenset(),
    )
    steps: list = []
    e2e_pass.run_due(
        checkouts,
        _args(due=True),
        seams,
        run_one,
        every_fire=(
            lambda _c, n, _s: steps.append(("deploy", list(n))),
            lambda _c, n, _s: steps.append(("health", list(n))),
        ),
    )
    assert steps == [("deploy", ["devkit"]), ("health", ["devkit"])]
    assert sorted(ran) == sorted(names), "the silent host's test run is still taken over"
    assert capsys.readouterr().out.count("tvshell: tested by desktop-a") == 1, "said once"


def test_own_here_is_the_assignment_alone_and_says_nothing(tmp_path, capsys):
    names = ["tvshell", "devkit"]
    checkouts = _checkouts(tmp_path, names, opted=names)
    _assigned(checkouts, {"*": "desktop-b", "tvshell": "desktop-a"})
    root = tmp_path / "devkit"
    assert e2e_pass.own_here(names, "desktop-b", root) == ["devkit"]
    assert e2e_pass.own_here(names, "desktop-a", root) == ["tvshell"]
    assert capsys.readouterr().out == ""
    (root / "projects.toml").unlink()
    assert e2e_pass.own_here(names, "desktop-b", root) == names, "no hosts: every PC its own"


def test_the_health_verb_never_takes_a_silent_hosts_project(tmp_path, capsys):
    checkouts = _checkouts(tmp_path, ["tvshell"], opted=["tvshell"])
    _assigned(checkouts, "desktop-a")
    checked: list = []
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit", host="desktop-b", alive=lambda _r, _h: frozenset()
    )
    code = e2e_pass.run_health(
        checkouts, ["tvshell"], seams, health=lambda _c, n, _s: checked.append(n)
    )
    assert (code, checked) == (2, [])
    assert "no project named is tested on this machine" in capsys.readouterr().err


def test_a_missing_tier_is_recorded_only_by_the_machine_assigned_it(tmp_path):
    checkouts = _checkouts(tmp_path, ["roguelike"], opted=[])
    _assigned(checkouts, "desktop-a")
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit",
        now=lambda: NIGHT,
        host="desktop-b",
        git_for=lambda _p: pytest.fail("another machine's project was fetched"),
    )
    assert e2e_pass.run_pass(checkouts, [], _args(), seams, _recording()[1]) == 0
    assert results.read("roguelike", tmp_path / "devkit") is None


def _role(checkouts: Path, role: str, hosts=None) -> None:
    """Give the machine whose projects root is `checkouts` `devkit.machineRole` in its
    machine file, and `devkit.localE2e` hosts if any."""
    machine = checkouts / ".devkit-machine.json"
    machine.write_text(json.dumps({"devkit.machineRole": role}), encoding="utf-8")
    if hosts is not None:
        _assigned(checkouts, hosts)


def _role_run(tmp_path, role: str, disk=None, hosts=None):
    tmp_path.mkdir(exist_ok=True)
    checkouts = _checkouts(tmp_path, ["carameli"], opted=["carameli"])
    _role(checkouts, role, hosts)
    ran, run_one = _recording()
    git = fake_git()
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit",
        idle=lambda: 1e9,
        now=lambda: NOON,
        # `job_claims` hands git an environment, which the fake has no use for.
        git_for=lambda _path: lambda *args, **_kw: git(*args),
        host="pc-a",
        disk=lambda: disk,
    )
    steps = (lambda *_a: None, *e2e_pass.EVERY_FIRE[1:])
    code = e2e_pass.run_due(checkouts, _args(due=True), seams, run_one, every_fire=steps)
    return code, ran, seams


def test_a_role_with_no_hosts_claims_each_run_and_a_named_host_stands(tmp_path):
    checkouts = _checkouts(tmp_path, ["carameli"], opted=["carameli"])
    seams = e2e_pass.Seams(root=tmp_path / "devkit")
    assert e2e_pass.shared(checkouts, seams) == "", "no role is today's behaviour"
    _role(checkouts, "worker")
    assert e2e_pass.shared(checkouts, seams) == "worker"
    (tmp_path / "b").mkdir()
    _role(_checkouts(tmp_path / "b", ["carameli"], opted=[]), "worker", hosts="pc-a")
    seams_b = e2e_pass.Seams(root=tmp_path / "b" / "devkit")
    assert e2e_pass.shared(tmp_path / "b", seams_b) == ""
    (tmp_path / "c").mkdir()
    seams_c = e2e_pass.Seams(root=tmp_path / "c" / "devkit")
    assert e2e_pass.shared(tmp_path / "c", seams_c) == ""
    assert e2e_pass.job_id("carameli", "b31b60cbbbbbcccc") == "e2e-carameli-b31b60cbbbbb"


def _worker_alive(monkeypatch, alive: bool = True) -> None:
    """Stand in for the heartbeat read off devkit's origin: a worker beating, or none."""

    def workers(_root: Path, now: float, _me: str, project: str = "") -> dict[str, float]:
        assert project in ("", "carameli"), "'' asks which hosts are up, the name who takes it"
        return {"laptop": now} if alive else {}

    monkeypatch.setattr(e2e_pass.job_claims, "workers_alive", workers)


def test_a_workstation_leaves_a_due_run_to_a_worker_and_records_when_it_first_saw_it(
    tmp_path, capsys, monkeypatch
):
    _worker_alive(monkeypatch)
    code, ran, seams = _role_run(tmp_path, "workstation")
    assert (code, ran) == (0, [])
    assert "held for a worker (laptop" in capsys.readouterr().out
    seen = (seams.root / e2e_pass.job_claims.SIGHTINGS_DIR / "e2e.json").read_text("utf-8")
    assert "e2e-carameli-b31b60cbbbbb" in seen


def test_a_workstation_with_no_worker_beating_runs_a_due_project_at_once(
    tmp_path, capsys, monkeypatch
):
    _worker_alive(monkeypatch, alive=False)
    code, ran, _seams = _role_run(tmp_path, "workstation")
    assert (code, ran) == (0, ["carameli"])
    assert "no worker to wait for" in capsys.readouterr().out


def test_a_worker_runs_a_due_project_at_once(tmp_path):
    """The fake git makes no claim commit, which is a claim that failed open."""
    code, ran, _seams = _role_run(tmp_path, "worker")
    assert (code, ran) == (0, ["carameli"])


def test_no_run_starts_below_the_disk_floor_whatever_the_role(tmp_path, capsys):
    low = e2e_pass.job_claims.DISK_FLOOR_MB - 1
    for role in ("worker", ""):
        code, ran, _seams = _role_run(tmp_path / (role or "unset"), role, disk=low)
        assert (code, ran) == (0, []), role
    assert "held for disk" in capsys.readouterr().out


def test_not_ours_names_the_holder_and_a_worker_wins_an_open_claim(tmp_path, monkeypatch):
    _worker_alive(monkeypatch)
    seams = e2e_pass.Seams(root=tmp_path / "devkit", host="pc-b", git_for=lambda _p: None)
    claims = e2e_pass.job_claims
    answers = iter([claims.Attempt(claims.LOST, holder="pc-a"), claims.Attempt(claims.WON)])
    monkeypatch.setattr(claims, "claim", lambda *a: next(answers))
    job = "e2e-carameli-abc"
    assert e2e_pass.not_ours("carameli", tmp_path, job, "worker", seams) == "claimed by pc-a"
    assert e2e_pass.not_ours("carameli", tmp_path, job, "worker", seams) == ""
    held = e2e_pass.not_ours("carameli", tmp_path, job, "workstation", seams)
    assert held.startswith(claims.HELD_FOR_WORKER), "asked before any claim"


def test_a_run_s_claim_is_marked_finished_on_the_machine_that_holds_it(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    checkouts = []
    for name in ("pc-a", "pc-b"):
        checkout = tmp_path / name
        checkout.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", remote.as_posix()], cwd=checkout, check=True
        )
        checkouts.append(checkout)
    a, b = checkouts
    claims = e2e_pass.job_claims
    job = e2e_pass.job_id("carameli", "b31b60cbbbbbcccc")
    assert claims.claim(e2e_pass.sweep.git_for(a), job, claims.E2E, "pc-a").won
    e2e_pass.finished(a, job, host="pc-a")
    later = claims.time.time() + claims.ttl_of(claims.E2E).total_seconds() * 2
    attempt = claims.claim(e2e_pass.sweep.git_for(b), job, claims.E2E, "pc-b", later)
    assert attempt.outcome == claims.LOST


@pytest.mark.parametrize(
    "text",
    [None, "", "[settings]\n", '[settings]\n"devkit.localE2e" = "pc"\n'],
    ids=["no-file", "empty", "no-setting", "not-a-table"],
)
def test_an_absent_or_broken_setting_assigns_nobody_so_every_machine_tests_its_own(tmp_path, text):
    root = tmp_path / "devkit"
    root.mkdir()
    if text is not None:
        (root / "projects.toml").write_text(text, encoding="utf-8")
    assert e2e_pass.assignment(root).hosts == ()


def test_a_malformed_projects_toml_assigns_nobody(tmp_path):
    root = tmp_path / "devkit"
    root.mkdir()
    (root / "projects.toml").write_text("[settings\n", encoding="utf-8")
    assert e2e_pass.assignment(root).hosts == ()


def test_projects_toml_assigns(tmp_path):
    root = tmp_path / "devkit"
    root.mkdir()
    assert e2e_pass.assignment(root).hosts == ()
    (root / "projects.toml").write_text(
        '[settings."devkit.localE2e"]\nhosts = "desktop-b"\n', encoding="utf-8"
    )
    assert e2e_pass.assignment(root).hosts == (("*", "desktop-b"),)


def test_the_committed_registry_assigns_the_nightly_run_to_a_machine():
    """With several PCs registering the job, an absent setting would have each of them
    test every project; the committed file names the one that does."""
    root = Path(__file__).resolve().parents[1]
    assert e2e_pass.assignment(root).hosts


def test_registered_reads_the_registry_and_opted_in_splits_it_by_the_contract(tmp_path):
    checkouts = _checkouts(tmp_path, ["carameli", "roguelike"], opted=["roguelike"])
    names = e2e_pass.registered()
    assert names == ["carameli", "roguelike"]
    assert e2e_pass.opted_in(checkouts, names) == (["roguelike"], ["carameli"])


def _calls(code: int = 0, err: str = ""):
    calls: list[list[str]] = []

    def runner(argv, timeout, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, code, "", err)

    return runner, calls


def test_a_checkout_with_no_pyproject_is_not_provisioned(tmp_path):
    runner, calls = _calls()
    assert e2e_pass.unprovisioned(tmp_path, runner) == "" and calls == []


def test_a_checkout_with_its_venv_is_not_provisioned_again(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    venv = tmp_path / ".venv" / "Scripts" / "python.exe"
    venv.parent.mkdir(parents=True)
    venv.write_text("", encoding="utf-8")
    runner, calls = _calls()
    assert e2e_pass.unprovisioned(tmp_path, runner) == "" and calls == []


def test_a_python_checkout_with_no_venv_is_provisioned_before_its_tier_runs(tmp_path):
    """696d77ac: productivity-tracker's tier ran under the machine's Python, with no
    Pillow, and was red on `No module named 'PIL'` through two fixers."""
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    runner, calls = _calls()
    assert e2e_pass.unprovisioned(tmp_path, runner) == ""
    [argv] = calls
    assert argv[-3:] == ["provision", str(tmp_path), "--yes"]


def _behind_its_pin(project: Path) -> None:
    """`project` with a `.venv` on 3.12, pinned to 3.14."""
    (project / ".venv" / "Scripts").mkdir(parents=True)
    (project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (project / ".venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")
    (project / ".venv" / "pyvenv.cfg").write_text("version_info = 3.12\n", encoding="utf-8")
    (project / ".devkit.toml").write_text('[python]\nversion = "3.14"\n', encoding="utf-8")


def test_a_venv_its_python_pin_moved_past_is_provisioned_again(tmp_path):
    """cecc8ec0: any `.venv` at all counted as provisioned, so d2r-tools' tier was red on
    `.venv runs Python 3.12; .devkit.toml pins 3.14` and host-scripts' stayed on 3.12."""
    _behind_its_pin(tmp_path)
    calls = []

    def runner(argv, timeout, **kwargs):
        calls.append(list(argv))
        (tmp_path / ".venv").mkdir()
        (tmp_path / ".venv" / "pyvenv.cfg").write_text("version_info = 3.14\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert e2e_pass.unprovisioned(tmp_path, runner) == ""
    assert [argv[-3:] for argv in calls] == [["provision", str(tmp_path), "--yes"]]


def test_a_venv_a_program_holds_on_the_old_python_is_a_skip_that_ages(tmp_path, monkeypatch):
    """No change to the project closes that program, so it is never the project's red; and
    the refusal keeps its first date over the fires, or the job would never say so."""
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    monkeypatch.setattr(e2e_pass.venv_pin, "in_use", lambda _venv: True)
    _behind_its_pin(tmp_path / "carameli")
    runner, calls = _calls()
    root = tmp_path / "devkit"
    for now in (NIGHT, NIGHT + _dt.timedelta(days=1)):
        seams = e2e_pass.Seams(
            root=root, now=lambda at=now: at, git_for=lambda _p: fake_git(), runner=runner
        )
        result = e2e_pass.run_project("carameli", tmp_path / "carameli", 60, seams)
        assert result.status == results.SKIPPED
        assert result.reason.startswith(e2e_pass.venv_pin.IN_USE)
    assert calls == []
    assert e2e_pass.skipped_since("carameli", root)[0] == NIGHT
    assert e2e_pass.stuck(["carameli"], root, NIGHT + _dt.timedelta(days=1))


def test_only_this_pcs_state_is_the_machines_fault():
    held = f"{e2e_pass.venv_pin.IN_USE} (3.12 to 3.14)"
    assert e2e_pass.machines_fault(held) == held
    assert e2e_pass.machines_fault("FAILED provision: npm ci could not run (gone)")
    assert e2e_pass.machines_fault("uv: no network") == ""


def test_a_failed_provision_is_said_ahead_of_the_tiers_own_red(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    runner, calls = _calls(code=1, err="uv: no network")
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit", now=lambda: NIGHT, git_for=lambda _p: fake_git(), runner=runner
    )
    result = e2e_pass.run_project("carameli", tmp_path / "carameli", 60, seams)
    assert calls[-1][-1] == str(tmp_path / "carameli" / "scripts" / "e2e.py"), "still runs"
    assert result.status == results.FAILED
    output = results.result_dir("carameli", tmp_path / "devkit") / results.OUTPUT_FILE
    said = output.read_text(encoding="utf-8")
    assert said.startswith("provisioning the checkout's .venv failed:") and "no network" in said


def test_a_provision_whose_tool_is_missing_is_a_skip_never_the_projects_red(tmp_path, monkeypatch):
    """2e470ddb: photolab's provisioning said `npm ci (frontend) could not run ([WinError
    2] ...)` on a PC with no Node, and the tier ran anyway, so its red was signed by a test
    rather than by the missing tool and went to photolab's fixer."""
    monkeypatch.setattr(e2e_pass.tb, "detect_default_branch", lambda _g, fallback: "main")
    (tmp_path / "photolab").mkdir()
    (tmp_path / "photolab" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    err = (
        "FAILED provision: npm ci (frontend) could not run "
        "([WinError 2] The system cannot find the file specified)"
    )
    runner, calls = _calls(code=1, err=err)
    seams = e2e_pass.Seams(
        root=tmp_path / "devkit", now=lambda: NIGHT, git_for=lambda _p: fake_git(), runner=runner
    )
    result = e2e_pass.run_project("photolab", tmp_path / "photolab", 60, seams)
    assert result.status == results.SKIPPED
    assert result.reason == (
        f"{e2e_pass.TOOL_MISSING}: `npm ci (frontend)` "
        "([WinError 2] The system cannot find the file specified)"
    )
    assert not any(call[-1].endswith("e2e.py") for call in calls), "the tier never ran"


def test_only_a_step_that_could_not_start_is_a_missing_tool():
    assert e2e_pass.missing_tool("") == ""
    assert e2e_pass.missing_tool("uv: no network") == ""
    assert e2e_pass.missing_tool("FAILED provision: uv sync exited 1: no network") == ""


def test_run_contract_hands_the_runner_the_timeout_it_was_given(tmp_path):
    runner, seen = _run(0)
    e2e_pass.run_contract(tmp_path, 12.5, runner)
    assert seen["timeout"] == 12.5 and seen["cwd"] == str(tmp_path)
    assert seen["argv"][-1] == str(tmp_path / "scripts" / "e2e.py")


def test_main_reports_each_last_result(tmp_path, monkeypatch, capsys):
    _checkouts(tmp_path, ["carameli"], opted=["carameli"])
    results.write(
        results.Result("carameli", results.PASSED, sha="b31b60cbbbbb"), tmp_path / "devkit"
    )
    read = results.read
    monkeypatch.setattr(results, "read", lambda name: read(name, tmp_path / "devkit"))
    assert e2e_pass.main(["status"]) == 0
    assert "carameli: passed at b31b60cbb" in capsys.readouterr().out


def test_main_runs_the_pass_over_this_checkouts_projects_root(monkeypatch):
    """And adopts `git_trust` first, in this process alone: over SSH a bare fetch fails on
    the global `proactiveAuth` (156cfc81)."""
    seen = []
    monkeypatch.setattr(e2e_pass.low_priority, "lower", lambda: None)
    monkeypatch.setattr(
        e2e_pass.git_trust, "adopt", lambda root, write: seen.append((root, write)) or ""
    )
    monkeypatch.setattr(e2e_pass, "run_pass", lambda root, only, args: seen.append(root) or 0)
    assert e2e_pass.main(["run", "--no-wait"]) == 0
    root = e2e_pass.sweep.projects_root.projects_root(e2e_pass.REPO_ROOT)
    assert seen == [(root, False), root]


def test_a_name_the_registry_does_not_hold_is_refused(tmp_path, capsys):
    checkouts = _checkouts(tmp_path, ["carameli"], opted=[])
    assert e2e_pass.run_pass(checkouts, ["nope"], _args(no_wait=True)) == 2
    assert "not in the project registry: nope" in capsys.readouterr().err


def test_each_result_is_one_line_that_says_what_happened():
    line = e2e_pass.line_for
    assert line(results.Result("a", results.PASSED, sha="b31b60cbbbbb")) == "a: passed at b31b60cbb"
    assert line(results.Result("a", results.SKIPPED, reason="why")) == "a: skipped -- why"
    many = results.Result("a", results.FAILED, sha="b31b60c", signature=("w", "x", "y", "z"))
    assert line(many) == "a: FAILED at b31b60c -- w, x, y (+1 more)"


def test_the_cli_takes_the_projects_and_its_bounds():
    args = e2e_pass.build_parser().parse_args(["run", "devkit", "--no-wait", "--until", "05:00"])
    assert (args.verb, args.projects, args.no_wait, args.until) == (
        "run",
        ["devkit"],
        True,
        "05:00",
    )
    assert e2e_pass.build_parser().parse_args(["status"]).verb == "status"
