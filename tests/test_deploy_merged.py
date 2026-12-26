"""`scripts/deploy_merged.py`: what merged is installed within the half hour, idle or not."""

from __future__ import annotations

import datetime as _dt
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from support import load_script

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import deploy_merged as dm
import fix_budget
import fix_ledger
import fix_plan

NOON = _dt.datetime(2026, 11, 27, 12, 0)
TIP = "b72fa83aaaaabbbbccccdddd"


def _last(status: str, sha: str = TIP, hours: float = 2.0) -> dm.Deployed:
    finished = (NOON - _dt.timedelta(hours=hours)).isoformat()
    return dm.Deployed("tvshell", sha, status, finished)


@pytest.mark.parametrize(
    ("last", "due"),
    [
        (None, True),
        (_last(dm.PASSED, sha="old"), True),
        (_last(dm.FAILED, sha="old", hours=0.1), True),
        (_last(dm.PASSED), False),
        (_last(dm.PASSED, hours=100), False),
        (_last(dm.FAILED, hours=0.5), False),
        (_last(dm.FAILED, hours=1.5), True),
        (dm.Deployed("tvshell", TIP, dm.FAILED, "not a time"), True),
    ],
)
def test_a_tip_is_deployed_once_and_a_red_one_retried_after_an_hour(last, due):
    assert dm.is_due(last, TIP, NOON) is due
    assert not dm.is_due(last, "", NOON), "origin could not be read"


def fake_git(*, fetch: int = 0, contract: bool = True, tip: str = TIP, log=None):
    def git(*args):
        if log is not None:
            log.append(args)
        out, code = "", 0
        if args[0] == "fetch":
            code = fetch
        elif args[0] == "symbolic-ref":
            out = "refs/remotes/origin/main"
        elif args[0] == "rev-parse":
            out, code = tip, 0 if tip else 1
        elif args[0] == "cat-file":
            code = 0 if contract else 1
        return subprocess.CompletedProcess(args, code, f"{out}\n", "fatal: said so" if code else "")

    return git


class Runner:
    """Records each argv; the contract's exit code is `code`, everything else succeeds."""

    def __init__(self, code: int = 0, cut: int = 0):
        self.code, self.cut = code, cut
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, _timeout, **kwargs):
        self.calls.append((list(argv), kwargs))
        code = 0
        if "add" in argv:
            code = self.cut
        elif argv[-1].endswith(dm.CONTRACT.split("/")[-1]):
            code = self.code
        return subprocess.CompletedProcess(argv, code, "installed\n", "")

    def contract_runs(self) -> list[tuple[list[str], dict]]:
        return [(a, k) for a, k in self.calls if a[-1].endswith("deploy.py")]


def _deploy(tmp_path: Path, runner: Runner, **git) -> dm.Deployed | None:
    checkout = tmp_path / "tvshell"
    checkout.mkdir(exist_ok=True)
    return dm.deploy_project(
        "tvshell",
        checkout,
        root=tmp_path / "devkit",
        git_for=lambda _p: fake_git(**git),
        runner=runner,
        now=lambda: NOON,
    )


def test_origins_tip_is_deployed_from_a_tree_of_its_own_and_recorded(tmp_path):
    runner = Runner()
    result = _deploy(tmp_path, runner)
    assert result == dm.Deployed("tvshell", TIP, dm.PASSED, NOON.isoformat(timespec="seconds"))

    def verb(argv: list[str]) -> str:
        return argv[4] if argv[:1] == ["git"] else "contract"

    assert [verb(argv) for argv, _ in runner.calls] == ["add", "contract", "remove"]
    (_argv, kwargs) = runner.contract_runs()[0]
    tree = dm.path_for(tmp_path / "tvshell", TIP)
    assert tree.name == f"{dm.PREFIX}{TIP[:12]}"
    assert kwargs["cwd"] == str(tree), "never the person's checkout"
    assert kwargs["env"][dm.ENV_FLAG] == "1"
    assert dm.read("tvshell", tmp_path / "devkit") == result
    log = dm.result_path("tvshell", tmp_path / "devkit").parent / "output.log"
    assert "installed" in log.read_text(encoding="utf-8")


def test_a_deployed_tip_is_not_deployed_again(tmp_path):
    _deploy(tmp_path, Runner())
    again = Runner()
    assert _deploy(tmp_path, again) is None
    assert again.calls == []


def test_a_deploy_the_contract_puts_off_is_not_recorded_and_stays_owed(tmp_path, capsys):
    """9d3cd93d: the merged helper replaced a branch's in the middle of a try on the TV."""
    later = Runner(code=dm.LATER)
    assert _deploy(tmp_path, later) is None
    assert later.contract_runs()[0][1]["env"][dm.LATER_ENV] == str(dm.LATER)
    assert dm.read("tvshell", tmp_path / "devkit") is None
    assert "put off: installed" in capsys.readouterr().out
    assert _deploy(tmp_path, Runner()).status == dm.PASSED, "asked again at the next fire"


def test_a_recheck_the_contract_puts_off_sends_no_fixer_and_keeps_the_red(tmp_path):
    red = _red(tmp_path)
    assert _recheck(tmp_path, Runner(code=dm.LATER)).status == dm.DEPLOYING
    assert dm.read("tvshell", tmp_path / "devkit") == red


def test_the_contract_runs_at_normal_priority_not_the_tasks_below_normal(tmp_path):
    """22615544: every devkit task runs at scheduler priority 7, below normal, and a
    child inherits that unless its creator names a class. tvshell's tray helper, started
    by its deploy, ran below normal after every merge and froze under load."""
    runner = Runner()
    _deploy(tmp_path, runner)
    (_argv, kwargs) = runner.contract_runs()[0]
    assert kwargs["creationflags"] == dm.NORMAL_PRIORITY
    assert dm.NORMAL_PRIORITY == getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0)
    git_calls = [k for a, k in runner.calls if a[:1] == ["git"]]
    assert all("creationflags" not in k for k in git_calls), "only the contract is raised"


def test_a_red_deploy_is_recorded_with_its_output_and_the_tree_still_goes(tmp_path):
    runner = Runner(code=1)
    result = _deploy(tmp_path, runner)
    assert result is not None and result.status == dm.FAILED and result.reason == "exit 1"
    assert any("remove" in argv for argv, _ in runner.calls)


def test_a_tree_that_cannot_be_cut_is_red_and_runs_nothing(tmp_path):
    runner = Runner(cut=1)
    result = _deploy(tmp_path, runner)
    assert result is not None and result.status == dm.FAILED
    assert runner.contract_runs() == []


@pytest.mark.parametrize("git", [{"contract": False}, {"fetch": 1}, {"tip": ""}])
def test_no_contract_on_origin_or_no_origin_deploys_nothing(tmp_path, git):
    runner = Runner()
    assert _deploy(tmp_path, runner, **git) is None
    assert runner.calls == []
    assert dm.read("tvshell", tmp_path / "devkit") is None


def test_the_contract_is_asked_of_origin_not_of_the_checkout(tmp_path):
    log: list = []
    _deploy(tmp_path, Runner(), log=log)
    assert ("cat-file", "-e", f"origin/main:{dm.CONTRACT}") in log


def test_a_tree_a_killed_run_left_is_cleared_first(tmp_path):
    checkout = tmp_path / "tvshell"
    stale = dm.path_for(checkout, "0" * 40)
    stale.mkdir(parents=True)
    runner = Runner()
    _deploy(tmp_path, runner)
    removes = [argv for argv, _ in runner.calls if "remove" in argv]
    assert str(stale) in removes[0]


def test_clear_leftovers_removes_only_this_modules_trees(tmp_path):
    checkout = tmp_path / "tvshell"
    mine = dm.path_for(checkout, "1" * 40)
    mine.mkdir(parents=True)
    theirs = mine.parent / "tier-abc"
    theirs.mkdir()
    runner = Runner()
    dm.clear_leftovers(checkout, runner)
    removed = [argv for argv, _ in runner.calls if "remove" in argv]
    assert any(str(mine) in argv for argv in removed)
    assert not any(str(theirs) in argv for argv in removed)


def test_clear_leftovers_with_no_tree_root_does_nothing(tmp_path):
    runner = Runner()
    dm.clear_leftovers(tmp_path / "never-cut", runner)
    assert runner.calls == []


def test_run_contract_returns_the_scripts_code_and_output(tmp_path):
    code, output = dm.run_contract(tmp_path / "tvshell", TIP, Runner(code=3))
    assert code == 3
    assert "installed" in output


class PointingRunner(Runner):
    """A contract that writes its artifact into the tree and prints only a pointer to it,
    as pathswitch's `scripts/deploy.py` does."""

    def __init__(self, said: str):
        super().__init__(code=1)
        self.said = said

    def __call__(self, argv, _timeout, **kwargs):
        done = super().__call__(argv, _timeout, **kwargs)
        if kwargs.get("cwd"):
            tree = Path(kwargs["cwd"])
            (tree / "logs").mkdir(parents=True, exist_ok=True)
            (tree / "logs" / "deploy.json").write_text(
                '{"error": "PermissionError(needs an elevated prompt)"}', encoding="utf-8"
            )
            return subprocess.CompletedProcess(argv, 1, self.said.format(tree=tree), "")
        return done


@pytest.mark.parametrize(
    "said",
    [
        "deploy FAILED - details in {tree}\\logs\\deploy.json\n",
        "deploy FAILED - details in {tree}/logs/deploy.json.\n",
        "deploy FAILED -- details in logs/deploy.json\n",
    ],
)
def test_the_file_a_red_deploy_points_at_is_kept_before_the_tree_goes(tmp_path, said):
    """6a24fd0f: output.log said only "details in <tree>\\logs\\deploy.json", and the tree
    was gone by the time the fixer read it, so it had to reproduce the failure."""
    if "\\" in said and sys.platform != "win32":
        said = said.replace("\\", "/")
    result = _deploy(tmp_path, PointingRunner(said))
    assert result is not None and result.status == dm.FAILED
    log = dm.result_path("tvshell", tmp_path / "devkit").parent / "output.log"
    text = log.read_text(encoding="utf-8")
    assert "--- logs/deploy.json ---" in text
    assert "needs an elevated prompt" in text


def test_a_pointer_outside_the_tree_or_at_nothing_keeps_nothing(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("not the tree's", encoding="utf-8")
    said = f"details in {outside}\ndetails in logs/missing.json\nno pointer\n"
    assert dm.kept_details(said, tree) == ""


def test_a_kept_file_is_cut_at_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(dm, "KEPT_LIMIT", 10)
    (tmp_path / "big.log").write_text("x" * 50, encoding="utf-8")
    kept = dm.kept_details("details in big.log", tmp_path)
    assert "x" * 10 + "\n[cut]" in kept and "x" * 11 not in kept


def test_run_contract_that_cannot_cut_says_so(tmp_path):
    code, output = dm.run_contract(tmp_path / "tvshell", TIP, Runner(cut=1))
    assert code == 1
    assert output.startswith(f"could not cut a tree at {TIP[:12]}")


def test_line_for_names_the_verdict_the_reason_and_where_to_look():
    red = dm.Deployed("tvshell", TIP, dm.FAILED, "x", "exit 2")
    assert dm.line_for(red) == (
        f"tvshell: deploy failed at {TIP[:12]} (exit 2); see logs/deploy/tvshell"
    )
    green = dm.Deployed("tvshell", TIP, dm.PASSED, "x")
    assert dm.line_for(green) == f"tvshell: deploy passed at {TIP[:12]}; see logs/deploy/tvshell"


def test_the_seams_deploy_all_reads_are_e2e_pass_seams_fields():
    from dataclasses import fields

    from support import load_script

    e2e_pass = load_script("scripts/e2e-pass.py")
    wanted = {name for name in vars(dm.Seams) if not name.startswith("_")}
    assert wanted == {"root", "git_for", "runner", "now"}
    assert wanted <= {f.name for f in fields(e2e_pass.Seams)}


def test_a_red_deploy_reaches_the_fix_pass_as_a_local_failure(tmp_path):
    """26344b11: pathswitch's deploy failed on every fire for three days and nothing was
    sent at it, because only an e2e tier reading the installed state could carry it."""
    root = tmp_path / "devkit"
    for name in ("tvshell", "green", "gone"):
        (tmp_path / name).mkdir()
    dm.write(dm.Deployed("tvshell", TIP, dm.FAILED, "x", "exit 1"), "deploy FAILED\n", root)
    dm.write(dm.Deployed("green", TIP, dm.PASSED, "x"), "deployed\n", root)
    dm.write(dm.Deployed("absent", TIP, dm.FAILED, "x", "exit 1"), "", root)
    found = dm.collect(
        tmp_path, ["tvshell", "green", "absent", "none"], lambda _p: fake_git(), root
    )
    assert len(found) == 1, "only a red deploy of a project checked out here"
    failure = found[0]
    assert (failure.kind, failure.workflow) == (dm.fix_plan.LOCAL, dm.fix_plan.DEPLOY)
    assert (failure.project, failure.base, failure.sha, failure.tip) == (
        "tvshell",
        "main",
        TIP,
        TIP,
    )
    assert failure.signature == ("tvshell: scripts/deploy.py failed (exit 1)",)
    assert failure.evidence == str(root / "logs" / "deploy" / "tvshell")
    assert dm.fix_plan.local_name(failure) == "deploy"


def test_a_red_deploys_signature_is_stable_across_commits_and_runs():
    one = dm.Deployed("p", "aaa", dm.FAILED, "t1", "timed out")
    two = dm.Deployed("p", "bbb", dm.FAILED, "t2", "timed out")
    assert (
        dm.signature_of(one) == dm.signature_of(two) == ("p: scripts/deploy.py failed (timed out)",)
    )
    assert dm.signature_of(dm.Deployed("p", "a", dm.FAILED, "t")) == (
        "p: scripts/deploy.py failed (exit non-zero)",
    )
    assert dm.to_failure(dm.Deployed("p", "a", dm.PASSED, "t"), "main", "a") is None


def test_a_red_deploy_keeps_when_one_last_passed_and_counts_fixers_from_there(tmp_path):
    """13c0436d: pathswitch's deploy needs an administrator at each merge. Its third red was
    filed fixers-exhausted with no fixer sent: the two before had each been installed."""
    root = tmp_path / "devkit"
    assert _deploy(tmp_path, Runner(code=1)).last_passed == "", "none ever passed here"
    passed = NOON.isoformat(timespec="seconds")
    dm.write(dm.Deployed("tvshell", "a1", dm.PASSED, passed), "", root)
    assert _deploy(tmp_path, Runner(code=1)).last_passed == passed
    red = dm.Deployed("tvshell", "b2", dm.FAILED, "2026-12-01T00:00:00", "exit 1", passed)
    dm.write(red, "", root)
    again = _deploy(tmp_path, Runner(code=1))
    assert again.last_passed == passed, "carried from one red to the next"
    failure = dm.to_failure(again, "main", TIP, root)
    assert _dt.datetime.fromisoformat(failure.green_at) == NOON.astimezone(_dt.UTC)
    [decision] = fix_plan.plan([failure], "", ())

    def ledger(offset: _dt.timedelta) -> dict[str, dict]:
        problem = fix_ledger.problem_key(decision)
        when = (NOON.astimezone(_dt.UTC) + offset).isoformat()
        return {f"sent-{n}": {"when": when, "problem": problem} for n in range(2)}

    now = NOON.astimezone(_dt.UTC) + _dt.timedelta(days=2)
    hour = _dt.timedelta(hours=1)
    assert fix_budget.budget(decision, ledger(-hour), now).go, "fixed in between"
    spent = fix_budget.budget(decision, ledger(hour), now)
    assert not spent.go and spent.finding is not None, "two since the last clean deploy"


@pytest.mark.parametrize("stamp", ["", "not a time"])
def test_a_red_deploy_with_no_readable_last_pass_has_no_green_at(stamp):
    red = dm.Deployed("p", "a", dm.FAILED, "t", "exit 1", stamp)
    assert dm.green_at(red) == ""
    assert dm.passed_before(red) == stamp and dm.passed_before(None) == ""


def test_last_clean_is_a_passes_finish_or_what_a_red_one_kept(tmp_path):
    stamp = "2026-12-24T09:00:38"
    records = {
        "green": dm.Deployed("green", TIP, dm.PASSED, stamp),
        "red": dm.Deployed("red", TIP, dm.FAILED, "2026-12-24T12:30:31", "exit 1", stamp),
        "never": dm.Deployed("never", TIP, dm.FAILED, stamp, "exit 1"),
    }
    for record in records.values():
        dm.write(record, "", tmp_path)
    utc = _dt.datetime.fromisoformat(stamp).astimezone(_dt.UTC).isoformat()
    assert dm.last_clean([*records, "unread"], tmp_path) == {"green": utc, "red": utc}


def test_a_ledger_signature_is_a_red_deploy_of_its_own_project_only():
    red = dm.Deployed("pathswitch", TIP, dm.FAILED, "", "timed out")
    assert dm.is_deploy_red(list(dm.signature_of(red)), "pathswitch")
    assert not dm.is_deploy_red(list(dm.signature_of(red)), "tvshell")
    for other in (None, [], "pathswitch", ["health::check::pathswitch::x"]):
        assert not dm.is_deploy_red(other, "pathswitch")


def test_a_red_deploy_at_a_commit_origin_moved_past_is_held_for_the_next_deploy(tmp_path):
    red = dm.Deployed("p", "old", dm.FAILED, "t", "exit 1")
    failure = dm.to_failure(red, "main", "new", tmp_path)
    assert failure is not None and failure.evidence == "", "no output came down"
    assert dm.fix_plan.is_stale_local(failure)
    assert not dm.fix_plan.is_stale_local(dm.to_failure(red, "main", "old", tmp_path))


def _red(tmp_path: Path, minutes: float = 21.0, sha: str = TIP) -> dm.Deployed:
    finished = (NOON - _dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")
    red = dm.Deployed("tvshell", sha, dm.FAILED, finished, "exit 1", "2026-11-26T00:00:00")
    dm.write(red, "the red's output", tmp_path / "devkit")
    return red


def _recheck(tmp_path: Path, runner, **git) -> dm.Deployed | None:
    checkout = tmp_path / "tvshell"
    checkout.mkdir(exist_ok=True)
    return dm.recheck(
        "tvshell",
        checkout,
        root=tmp_path / "devkit",
        git_for=lambda _p: fake_git(**git),
        runner=runner,
        now=lambda: NOON,
    )


@pytest.mark.parametrize("code", [0, 1])
def test_a_recheck_deploys_an_old_red_again_before_its_hour_is_up(tmp_path, code):
    """cf4a7a8f: pathswitch's red was 21 minutes old and installed since."""
    red = _red(tmp_path)
    assert not dm.is_due(red, TIP, NOON), "the scheduled job would still wait"
    result = _recheck(tmp_path, Runner(code=code))
    assert result.status == (dm.FAILED if code else dm.PASSED)
    assert result.finished == NOON.isoformat(timespec="seconds")
    assert dm.read("tvshell", tmp_path / "devkit") == result
    if code:
        assert (result.reason, result.last_passed) == (red.reason, red.last_passed)


def test_a_recheck_runs_nothing_for_a_fresh_red_a_pass_or_no_record(tmp_path):
    runner = Runner()
    assert _recheck(tmp_path, runner) is None
    assert _recheck(tmp_path, runner, fetch=1) is None
    red = _red(tmp_path, minutes=1)
    assert _recheck(tmp_path, runner) == red
    passed = _last(dm.PASSED)
    dm.write(passed, "", tmp_path / "devkit")
    assert _recheck(tmp_path, runner) == passed
    assert runner.calls == []


@pytest.mark.parametrize("git", [{"fetch": 1}, {"contract": False}, {"tip": ""}])
def test_a_recheck_that_cannot_read_origin_leaves_the_red_standing(tmp_path, git):
    red, runner = _red(tmp_path), Runner()
    assert _recheck(tmp_path, runner, **git) == red
    assert runner.calls == []


def test_a_recheck_cut_short_leaves_the_red_standing(tmp_path):
    """Its limit is the fix pass's, far under the deploy's own: a timeout is no verdict."""
    red = _red(tmp_path)
    limits = []

    class Slow(Runner):
        def __call__(self, argv, timeout, **kwargs):
            limits.append((argv[-1].endswith("deploy.py"), timeout))
            return super().__call__(argv, timeout, **kwargs)

    assert _recheck(tmp_path, Slow(code=dm.sweep.TIMED_OUT)) == red
    assert dm.read("tvshell", tmp_path / "devkit") == red
    assert (True, dm.RECHECK_TIMEOUT) in limits


@pytest.mark.parametrize(
    ("again", "status"), [(0, dm.PASSED), (dm.LATER, dm.DEPLOYING), (1, dm.FAILED)]
)
def test_a_recheck_cut_short_asks_once_more_whether_it_installed(tmp_path, again, status):
    """e4067cbf: tvshell's deploy installs in seconds and then tests for four minutes. Its
    recheck installed the merge, was ended mid-tests, and a fixer was sent at a deploy
    already in place; asked again, it answers "nothing to do"."""
    red = _red(tmp_path)
    codes, limits = [dm.sweep.TIMED_OUT, again], []

    class CutShort(Runner):
        def __call__(self, argv, timeout, **kwargs):
            if argv[-1].endswith("deploy.py"):
                limits.append(timeout)
                self.code = codes.pop(0)
            return super().__call__(argv, timeout, **kwargs)

    result = _recheck(tmp_path, CutShort())
    assert result.status == status
    assert limits == [dm.RECHECK_TIMEOUT, dm.RECHECK_AGAIN]
    recorded = dm.read("tvshell", tmp_path / "devkit")
    assert recorded == (red if again == dm.LATER else result)


def test_a_recheck_and_its_second_ask_fit_the_fix_passes_reserve():
    fix_pass = load_script("scripts/fix-pass.py")
    assert dm.RECHECK_TIMEOUT + dm.RECHECK_AGAIN < fix_pass.SEND_RESERVE_SECONDS - 60
    assert dm.LOCK_WAIT > dm.RECHECK_TIMEOUT + dm.RECHECK_AGAIN, "the job outwaits it"


def test_two_deploys_of_one_project_never_run_at_once(tmp_path, monkeypatch):
    """Each clears the other's tree as a dead run's leftover."""
    red, runner = _red(tmp_path, minutes=90), Runner()
    monkeypatch.setattr(dm, "LOCK_WAIT", 0)
    checkout = tmp_path / "tvshell"
    with dm.deploy_lock("tvshell", checkout, 0) as free:
        assert free
        assert _recheck(tmp_path, runner).status == dm.DEPLOYING
        assert _deploy(tmp_path, runner) is None
        with dm.deploy_lock("pathswitch", tmp_path / "pathswitch", 0) as other:
            assert other, "another project's deploy is its own"
    assert runner.calls == [] and dm.read("tvshell", tmp_path / "devkit") == red
    assert _deploy(tmp_path, runner).status == dm.PASSED, "released"


def test_a_red_someone_else_just_deployed_is_not_deployed_twice(tmp_path, monkeypatch):
    """The record is read again under the lock: what was waited for may have settled it."""
    _red(tmp_path, minutes=90)
    root, runner = tmp_path / "devkit", Runner()
    fresh = dm.Deployed("tvshell", TIP, dm.PASSED, NOON.isoformat())

    @dm.contextlib.contextmanager
    def waited(*_args):
        dm.write(fresh, "", root)
        yield True

    monkeypatch.setattr(dm, "deploy_lock", waited)
    assert _recheck(tmp_path, runner) == fresh
    _red(tmp_path, minutes=90)
    assert _deploy(tmp_path, runner) is None
    assert runner.calls == []


def test_the_deployable_tip_is_origins_when_it_carries_the_contract():
    assert dm.deployable_tip(fake_git()) == TIP
    assert dm.deployable_tip(fake_git(contract=False)) == ""
    assert dm.deployable_tip(fake_git(fetch=1)) == ""


def test_a_contract_is_judged_by_its_exit_code():
    before = _last(dm.PASSED, sha="old")
    stamp = NOON.isoformat(timespec="seconds")
    assert dm.judged("p", TIP, 0, before, NOON) == dm.Deployed("p", TIP, dm.PASSED, stamp)
    red = dm.judged("p", TIP, dm.sweep.TIMED_OUT, before, NOON)
    assert red == dm.Deployed("p", TIP, dm.FAILED, stamp, "timed out", before.finished)
    assert dm.judged("p", TIP, 3, None, NOON).reason == "exit 3"


def test_a_red_with_no_readable_stamp_is_old():
    assert dm.is_old_red(dm.Deployed("p", "a", dm.FAILED, "not a time"), NOON)


def test_deploy_all_runs_each_checkout_there_is_and_says_what_ran(tmp_path, capsys):
    (tmp_path / "tvshell").mkdir()
    runner = Runner()
    seams = SimpleNamespace(
        root=tmp_path / "devkit", git_for=lambda _p: fake_git(), runner=runner, now=lambda: NOON
    )
    ran = dm.deploy_all(tmp_path, ["tvshell", "absent"], seams)
    assert [r.project for r in ran] == ["tvshell"]
    assert f"tvshell: deploy passed at {TIP[:12]}" in capsys.readouterr().out
