"""`scripts/runtime_health.py`: what an installed program crashed on reaches its fixer."""

from __future__ import annotations

import datetime as _dt
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import acceptance
import deploy_merged
import e2e_results
import fix_plan
import runtime_health as rh

NOON = _dt.datetime(2026, 12, 7, 12, 0)
TIP = "b72fa83aaaaabbbbccccdddd"
CRASH = "FAILED health::crash::kodi.exe - kodi.exe stopped (0xc0000005)\n"


def fake_git(*, fetch: int = 0, contract: bool = True, tip: str = TIP):
    def git(*args):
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
    """Records each argv. The contract exits `code`, prints `out` and, given `evidence`,
    writes it where the project's script writes its artifact; everything else succeeds."""

    def __init__(self, code: int = 0, out: str = "", evidence: str = "", cut: int = 0):
        self.code, self.out, self.evidence, self.cut = code, out, evidence, cut
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, _timeout, **kwargs):
        self.calls.append((list(argv), kwargs))
        if "add" in argv:
            return subprocess.CompletedProcess(argv, self.cut, "", "fatal: no" if self.cut else "")
        if argv[-1].endswith("health.py"):
            if self.evidence:
                artifact = Path(kwargs["cwd"]) / rh.ARTIFACT
                artifact.parent.mkdir(parents=True, exist_ok=True)
                artifact.write_text(self.evidence, encoding="utf-8")
            return subprocess.CompletedProcess(argv, self.code, self.out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def contract_runs(self) -> list[tuple[list[str], dict]]:
        return [(a, k) for a, k in self.calls if a[-1].endswith("health.py")]


def _check(tmp_path: Path, runner: Runner, **git) -> e2e_results.Result | None:
    checkout = tmp_path / "tvshell"
    checkout.mkdir(exist_ok=True)
    return rh.check_project(
        "tvshell",
        checkout,
        git_for=lambda _p: fake_git(**git),
        seams=acceptance.Seams(root=tmp_path / "devkit", runner=runner, now=lambda: NOON),
    )


def test_a_healthy_program_is_recorded_green_at_origins_tip(tmp_path):
    runner = Runner(out="healthy: nothing since 2026-12-07T11:00\n")
    result = _check(tmp_path, runner)
    assert result is not None
    assert (result.status, result.sha, result.signature) == (e2e_results.PASSED, TIP, ())
    assert e2e_results.read("tvshell", tmp_path / "devkit", rh.TIER) == result


def test_the_check_runs_in_a_tree_at_the_tip_never_the_persons_checkout(tmp_path):
    runner = Runner()
    _check(tmp_path, runner)

    def verb(argv: list[str]) -> str:
        return argv[4] if argv[:1] == ["git"] else "contract"

    assert [verb(argv) for argv, _ in runner.calls] == ["add", "contract", "remove"]
    [(_argv, kwargs)] = runner.contract_runs()
    assert kwargs["cwd"] == str(rh.path_for(tmp_path / "tvshell", TIP))
    assert kwargs["env"][rh.ENV_FLAG] == "1"


def test_a_crash_is_red_signed_by_its_project_with_its_evidence_kept(tmp_path):
    runner = Runner(code=1, out=CRASH, evidence='{"findings": [1]}')
    result = _check(tmp_path, runner)
    assert result is not None and result.status == e2e_results.FAILED
    assert result.signature == ("tvshell::health::crash::kodi.exe",)
    kept = e2e_results.result_dir("tvshell", tmp_path / "devkit", rh.TIER) / rh.EVIDENCE_FILE
    assert kept.read_text(encoding="utf-8") == '{"findings": [1]}'


def test_a_green_run_after_a_red_drops_the_old_evidence(tmp_path):
    _check(tmp_path, Runner(code=1, out=CRASH, evidence="{}"))
    _check(tmp_path, Runner())
    kept = e2e_results.result_dir("tvshell", tmp_path / "devkit", rh.TIER) / rh.EVIDENCE_FILE
    assert not kept.exists(), "a fixer must not read the evidence of a crash that is over"


def test_a_crash_that_comes_back_keeps_where_it_was_first_seen(tmp_path):
    """The ledger's key stays still while the tip moves, so a crash the merged fix has not
    yet reached through a deploy sends no second fixer."""
    _check(tmp_path, Runner(code=1, out=CRASH))
    again = _check(tmp_path, Runner(code=1, out=CRASH), tip="c0ffee" * 4)
    assert again is not None and again.first_red == TIP


def test_a_check_that_names_nothing_is_signed_by_its_exit_code_once(tmp_path):
    result = _check(tmp_path, Runner(code=2, out="Traceback: boom\n"))
    assert result is not None
    [line] = result.signature
    assert line.startswith("tvshell: scripts/health.py exited 2"), "not prefixed twice"


def test_a_hung_check_is_red_and_says_it_timed_out(tmp_path):
    result = _check(tmp_path, Runner(code=rh.sweep.TIMED_OUT))
    assert result is not None and (result.status, result.reason) == (
        e2e_results.FAILED,
        "timed out",
    )


def test_a_tree_that_cannot_be_cut_is_red_and_runs_nothing(tmp_path):
    runner = Runner(cut=1)
    result = _check(tmp_path, runner)
    assert result is not None and result.status == e2e_results.FAILED
    assert runner.contract_runs() == []


@pytest.mark.parametrize("git", [{"contract": False}, {"fetch": 1}, {"tip": ""}])
def test_no_check_on_origin_or_no_origin_records_nothing(tmp_path, git):
    """Optional: a project with nothing running has no result, never a missing-tier red."""
    runner = Runner()
    assert _check(tmp_path, runner, **git) is None
    assert runner.calls == []
    assert e2e_results.read("tvshell", tmp_path / "devkit", rh.TIER) is None


def test_a_check_removed_after_a_red_stops_the_red_standing(tmp_path):
    _check(tmp_path, Runner(code=1, out=CRASH))
    result = _check(tmp_path, Runner(), contract=False)
    assert result is not None and result.status == e2e_results.SKIPPED
    assert e2e_results.read("tvshell", tmp_path / "devkit", rh.TIER).status == e2e_results.SKIPPED
    assert _check(tmp_path, Runner(), contract=False) is None, "said once"


def test_the_window_opens_at_this_machines_last_clean_install(tmp_path):
    root = tmp_path / "devkit"
    assert rh.since("tvshell", root) == ""
    deployed = deploy_merged.Deployed("tvshell", TIP, deploy_merged.FAILED, "2026-12-07T10:00:00")
    deploy_merged.write(deployed, "", root)
    assert rh.since("tvshell", root) == "", "a red install changed nothing installed"
    good = deploy_merged.Deployed("tvshell", TIP, deploy_merged.PASSED, "2026-12-07T11:00:00")
    deploy_merged.write(good, "", root)
    assert rh.since("tvshell", root) == "2026-12-07T11:00:00"
    runner = Runner()
    _check(tmp_path, runner)
    [(_argv, kwargs)] = runner.contract_runs()
    assert kwargs["env"][rh.SINCE_ENV] == "2026-12-07T11:00:00"


def test_no_install_on_record_hands_no_window_whatever_the_shell_had(tmp_path, monkeypatch):
    monkeypatch.setenv(rh.SINCE_ENV, "1999-01-01T00:00:00")
    runner = Runner()
    _check(tmp_path, runner)
    [(_argv, kwargs)] = runner.contract_runs()
    assert rh.SINCE_ENV not in kwargs["env"]


def test_run_contract_clears_a_killed_runs_tree_first_and_hands_back_the_evidence(tmp_path):
    checkout = tmp_path / "tvshell"
    leftover = rh.path_for(checkout, "0ld" * 4)
    leftover.mkdir(parents=True)
    runner = Runner(code=1, out=CRASH, evidence="{}")
    code, output, evidence = rh.run_contract(checkout, TIP, runner)
    removed = [argv[-1] for argv, _ in runner.calls if "remove" in argv]
    assert str(leftover) in removed, "what a killed run left goes first (clear_leftovers)"
    assert (code, evidence) == (1, "{}") and "kodi.exe" in output
    rh.clear_leftovers(tmp_path / "nowhere", runner)


def test_keep_evidence_writes_it_or_takes_the_old_one_away(tmp_path):
    rh.keep_evidence("tvshell", "{}", tmp_path)
    kept = e2e_results.result_dir("tvshell", tmp_path, rh.TIER) / rh.EVIDENCE_FILE
    assert kept.read_text(encoding="utf-8") == "{}"
    rh.keep_evidence("tvshell", "", tmp_path)
    assert not kept.exists()
    rh.keep_evidence("never-checked", "", tmp_path)


def test_check_all_reads_only_what_its_seams_protocol_names():
    assert {"root", "git_for", "runner", "now"} <= set(dir(rh.Seams))


def test_signed_prefixes_each_id_once():
    assert rh.signed(["a::b", "tvshell::c"], "tvshell") == ("tvshell::a::b", "tvshell::c")


def test_an_acceptance_check_id_names_its_project_already():
    own = "health::check::tvshell::speaker-levels"
    assert rh.signed([own], "tvshell") == (own,)
    assert rh.signed(["health::check::radio::x"], "tvshell") == (
        "tvshell::health::check::radio::x",
    )


SPEAKER_CHECK = (
    'request = "Even out the speaker volume"\n'
    'run = ["levels report"]\n'
    "[measure.step_gap_db]\nmax = 16\n"
)


def _with_checks(contract: bool):
    """`fake_git`, carrying one acceptance check at origin's tip."""
    plain = fake_git(contract=contract)

    def git(*args):
        if args[0] == "ls-tree":
            return subprocess.CompletedProcess(args, 0, "speaker-levels.toml\n", "")
        if args[0] == "show":
            return subprocess.CompletedProcess(args, 0, SPEAKER_CHECK, "")
        return plain(*args)

    return git


def _check_with(tmp_path: Path, runner: Runner, contract: bool, status: str):
    """`check_project` with one check already in `status`."""
    root = tmp_path / "devkit"
    digest = acceptance.parse("speaker-levels", SPEAKER_CHECK).digest
    state = acceptance.State(status=status, digest=digest, tip=TIP, why="numbers missed")
    acceptance.save_state("tvshell", "speaker-levels", state, root)
    checkout = tmp_path / "tvshell"
    checkout.mkdir(exist_ok=True)
    launched: list[str] = []

    def launch(_cwd: Path, name: str, _prompt: str) -> str:
        launched.append(name)
        return ""

    seams = acceptance.Seams(
        root=root,
        runner=runner,
        launch=launch,
        notify=lambda *_a: None,
        now=lambda: NOON,
        host="TVPC",
    )
    result = rh.check_project(
        "tvshell",
        checkout,
        git_for=lambda _p: _with_checks(contract),
        seams=seams,
    )
    return result, launched


def test_a_project_with_checks_and_no_health_script_is_judged_on_its_checks(tmp_path):
    result, launched = _check_with(tmp_path, Runner(), contract=False, status="failed")
    assert result is not None and result.status == e2e_results.FAILED
    assert result.signature == ("health::check::tvshell::speaker-levels",)
    assert launched == [], "no second checker while the tip has not moved"
    output = e2e_results.result_dir("tvshell", tmp_path / "devkit", rh.TIER) / "output.log"
    assert "owner asked: Even out the speaker volume" in output.read_text(encoding="utf-8")


def test_a_failed_check_turns_a_healthy_programs_run_red(tmp_path):
    result, _ = _check_with(tmp_path, Runner(), contract=True, status="failed")
    assert result is not None and result.status == e2e_results.FAILED
    assert result.signature == ("health::check::tvshell::speaker-levels",)


def test_a_new_check_starts_its_checker_from_the_health_run(tmp_path):
    result, launched = _check_with(tmp_path, Runner(), contract=False, status="pending")
    assert launched == ["devkit/check-tvshell-speaker-levels"]
    assert result is not None and result.status == e2e_results.PASSED, "no verdict yet"


def test_a_red_reaches_the_fix_pass_as_a_local_of_its_own_workflow(tmp_path):
    _check(tmp_path, Runner(code=1, out=CRASH))
    root = tmp_path / "devkit"
    (tmp_path / "tvshell").mkdir(exist_ok=True)
    [failure] = e2e_results.collect(
        tmp_path, ["tvshell"], lambda _p: fake_git(), root=root, tier=rh.TIER
    )
    assert (failure.kind, failure.workflow) == (fix_plan.LOCAL, fix_plan.RUNTIME_HEALTH)
    assert fix_plan.local_name(failure) == "runtime health"
    assert failure.tip == TIP


def test_a_red_read_before_a_newer_clean_deploy_is_marked_with_that_deploy(tmp_path):
    """2e7700f0: the red tvshell's #92 fixed went to a second fixer after #92 deployed."""
    _check(tmp_path, Runner(code=1, out=CRASH))
    root = tmp_path / "devkit"
    (tmp_path / "tvshell").mkdir(exist_ok=True)
    red = e2e_results.collect(tmp_path, ["tvshell"], lambda _p: fake_git(), root=root, tier=rh.TIER)
    started = e2e_results.read("tvshell", root, rh.TIER).started
    assert rh.redeployed(red, root) == red, "nothing installed since: sent as it is"
    early = _dt.datetime.fromisoformat(started) - _dt.timedelta(minutes=5)
    before = deploy_merged.Deployed("tvshell", TIP, deploy_merged.PASSED, early.isoformat())
    deploy_merged.write(before, "", root)
    assert rh.redeployed(red, root) == red, "the install the red was read under"
    late = (_dt.datetime.fromisoformat(started) + _dt.timedelta(minutes=5)).isoformat()
    deploy_merged.write(
        deploy_merged.Deployed("tvshell", "f1x", deploy_merged.FAILED, late), "", root
    )
    assert rh.redeployed(red, root) == red, "a failed install changed nothing installed"
    deploy_merged.write(
        deploy_merged.Deployed("tvshell", "f1x", deploy_merged.PASSED, late), "", root
    )
    [marked] = rh.redeployed(red, root)
    assert marked.redeployed == "f1x"
    assert fix_plan.plan([marked], "", ())[0].action == fix_plan.HOLD
    other = fix_plan.Failure(fix_plan.LOCAL, "tvshell", 0, "t", "", workflow="Local E2E")
    assert rh.redeployed([other], root) == [other], "only a health red is marked"


def test_a_red_of_a_project_whose_last_deploy_failed_waits_for_the_deploy(tmp_path):
    """ea818e7b: pathswitch's #50 was merged and not installed, and a health fixer went at
    what the install before it did."""
    red = fix_plan.Failure(
        fix_plan.LOCAL, "tvshell", 0, "t", "", workflow=fix_plan.RUNTIME_HEALTH, signature=("x",)
    )
    assert rh.undeployed([red], tmp_path) == [red], "nothing deployed here"
    deploy_merged.write(
        deploy_merged.Deployed("tvshell", TIP, deploy_merged.PASSED, "t"), "", tmp_path
    )
    assert rh.undeployed([red], tmp_path) == [red]
    deploy_merged.write(
        deploy_merged.Deployed("tvshell", TIP, deploy_merged.FAILED, "t", "exit 1"), "", tmp_path
    )
    [marked] = rh.undeployed([red], tmp_path)
    assert marked.deploy_failed == TIP
    [decision] = fix_plan.plan([marked], "", ())
    assert decision.action == fix_plan.HOLD
    assert decision.note == fix_plan.deploy_failed_note(marked)
    assert f"the deploy of {TIP[:9]} failed here" in decision.note
    other = fix_plan.Failure(fix_plan.LOCAL, "tvshell", 0, "t", "", workflow=fix_plan.DEPLOY)
    assert rh.undeployed([other], tmp_path) == [other], "the deploy's own red still goes"


class _DiffGit:
    """A git whose `diff --quiet` exits `changed[path]` (0 same, 1 differs, else broken)."""

    def __init__(self, changed: dict[str, int]):
        self.changed = changed
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        code = self.changed.get(args[-1], 128) if args[0] == "diff" else 0
        return subprocess.CompletedProcess(args, code, "", "")


_diff_git = _DiffGit


def _health(*signature: str, sha: str = "b8d164aaaaaa", tip: str = "2407c5aaaaaa"):
    return fix_plan.Failure(
        fix_plan.LOCAL,
        "tvshell",
        0,
        "t",
        "",
        sha=sha,
        tip=tip,
        workflow=fix_plan.RUNTIME_HEALTH,
        signature=signature,
    )


DELL = acceptance.finding_id("tvshell", "dell-wake")


def test_a_check_red_whose_check_was_edited_since_is_marked_with_the_tip():
    """d11af38f: #131 rewrote dell-wake's check, and a fixer went at the old verdict."""
    edited = _diff_git({"checks/dell-wake.toml": 1})
    assert rh.check_edited(_health(DELL), edited) == "2407c5aaaaaa"
    assert edited.calls == [
        ("diff", "--quiet", "b8d164aaaaaa", "2407c5aaaaaa", "--", "checks/dell-wake.toml")
    ]


def test_a_check_red_is_sent_unless_every_finding_is_an_edited_check():
    edited = _diff_git({"checks/dell-wake.toml": 1, "checks/other.toml": 0})
    assert rh.check_edited(_health(DELL), _diff_git({"checks/dell-wake.toml": 0})) == ""
    assert rh.check_edited(_health(DELL), _diff_git({})) == "", "git could not say"
    other = acceptance.finding_id("tvshell", "other")
    assert rh.check_edited(_health(DELL, other), edited) == "", "one check unedited"
    assert rh.check_edited(_health(DELL, "tvshell::health::crash::kodi.exe"), edited) == ""
    assert rh.check_edited(_health(DELL, tip="b8d164aaaaaa"), edited) == "", "tip unmoved"
    assert rh.check_edited(_health(DELL, tip=""), edited) == "", "tip unknown"
    assert rh.check_edited(_health(), edited) == "", "names nothing"


def test_rechecked_marks_only_a_health_red_in_a_checkout_there_is(tmp_path):
    edited = _diff_git({"checks/dell-wake.toml": 1})
    red = _health(DELL)
    assert rh.rechecked([red], tmp_path, lambda _p: edited) == [red], "no checkout: as it is"
    (tmp_path / "tvshell").mkdir()
    [marked] = rh.rechecked([red], tmp_path, lambda _p: edited)
    assert marked.check_edited == "2407c5aaaaaa"
    assert fix_plan.plan([marked], "", ())[0].action == fix_plan.HOLD
    other = fix_plan.Failure(fix_plan.LOCAL, "tvshell", 0, "t", "", workflow="Local E2E")
    assert rh.rechecked([other], tmp_path, lambda _p: edited) == [other]


def test_deployed_after_reads_no_time_it_cannot_parse(tmp_path):
    deploy_merged.write(
        deploy_merged.Deployed("tvshell", TIP, deploy_merged.PASSED, "soon"), "", tmp_path
    )
    assert rh.deployed_after("tvshell", "2026-12-10T10:00:00", tmp_path) == ""
    assert rh.deployed_after("tvshell", "", tmp_path) == ""


def test_check_all_checks_each_checkout_there_is_and_says_what_it_found(tmp_path, capsys):
    (tmp_path / "tvshell").mkdir()
    seams = SimpleNamespace(
        root=tmp_path / "devkit",
        git_for=lambda _p: fake_git(),
        runner=Runner(code=1, out=CRASH),
        now=lambda: NOON,
    )
    ran = rh.check_all(tmp_path, ["tvshell", "absent"], seams)
    assert [result.project for result in ran] == ["tvshell"]
    assert "health tvshell: FAILED" in capsys.readouterr().out


PINNED_CHECK = 'request = "Tested sessions"\non = "THISPC"\nrun = ["count"]\n[measure.n]\nmin = 3\n'


def _two_checks(*args):
    """`fake_git` with a health script and two checks: one pinned to THISPC, one not."""
    if args[0] == "ls-tree":
        return subprocess.CompletedProcess(args, 0, "pinned.toml\nanywhere.toml\n", "")
    if args[0] == "show":
        text = PINNED_CHECK if args[1].endswith("pinned.toml") else SPEAKER_CHECK
        return subprocess.CompletedProcess(args, 0, text, "")
    return fake_git()(*args)


def _tend_unowned(tmp_path: Path, host: str):
    root = tmp_path / "devkit"
    checkout = tmp_path / "devkit-checkout"
    checkout.mkdir()
    launched: list[str] = []
    runner = Runner()

    def launch(_cwd: Path, name: str, _prompt: str) -> str:
        launched.append(name)
        return ""

    seams = acceptance.Seams(
        root=root,
        runner=runner,
        launch=launch,
        notify=lambda *_a: None,
        now=lambda: NOON,
        host=host,
    )
    result = rh.check_project(
        "devkit", checkout, git_for=lambda _p: _two_checks, seams=seams, owned=False
    )
    return result, launched, runner


def test_a_check_pinned_here_is_tended_where_its_project_is_not_owned(tmp_path):
    result, launched, runner = _tend_unowned(tmp_path, host="thispc")
    assert launched == ["devkit/check-devkit-pinned"], "the pinned check only"
    assert runner.contract_runs() == [], "the health script is its owner's to run"
    assert result is not None and result.status == e2e_results.PASSED, "no verdict yet"


def test_a_project_not_owned_with_nothing_pinned_here_records_nothing(tmp_path):
    result, launched, runner = _tend_unowned(tmp_path, host="OTHERPC")
    assert (result, launched, runner.contract_runs()) == (None, [], [])
    assert not e2e_results.result_dir("devkit", tmp_path / "devkit", rh.TIER).exists()


def test_check_all_tends_others_unowned_and_never_twice(tmp_path, monkeypatch):
    for name in ("tvshell", "devkit"):
        (tmp_path / name).mkdir()
    seen = []
    monkeypatch.setattr(
        rh, "check_project", lambda name, _c, *, git_for, seams, owned: seen.append((name, owned))
    )
    seams = SimpleNamespace(root=tmp_path, git_for=None, runner=Runner(), now=lambda: NOON)
    rh.check_all(tmp_path, ["tvshell"], seams, ["tvshell", "devkit", "absent"])
    assert seen == [("tvshell", True), ("devkit", False)]


def test_the_prefix_is_its_own_so_no_other_job_s_tree_is_cleared():
    assert rh.PREFIX not in (deploy_merged.PREFIX,)
    assert rh.TIER.results_dir != e2e_results.E2E.results_dir
    assert rh.TIER.results_dir != e2e_results.MEDIUM.results_dir
