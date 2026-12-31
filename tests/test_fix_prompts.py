"""`scripts/fix_prompts.py`: what each shape of red tells its session."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dependabot_holds
import e2e_results
import fix_plan
import fix_prompts
import fix_reports
from support import REPO_ROOT, load_script


def failure(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.PR,
        "project": "carameli",
        "number": 412,
        "title": "Adopt devkit v0.11.21 (10 vendored file(s))",
        "url": "https://github.com/x/carameli/pull/412",
        "head": "agent/auto/devkit-upgrade-v0-11-21-0917",
        "base": "main",
        "sha": "abc123",
        "reason": "1 check failing",
        "signature": (
            "scripts/hooks/tests/test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test",
        ),
    }
    base.update(fields)
    return fix_plan.Failure(**base)


def red_main(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.BRANCH,
        "project": "devkit",
        "number": 0,
        "head": "",
        "base": "main",
        "sha": "fb17a31",
        "run_id": "35471200282",
        "workflow": "PR Gate",
        "url": "u/run",
        "reason": "",
        "signature": ("tests/test_new_project.py::" + fix_plan.RELEASE_TEST,),
    }
    base.update(fields)
    return failure(**base)


def test_the_pr_prompt_names_the_pr_the_fault_the_ids_the_logs_and_the_finish_line():
    text = fix_prompts.pr_prompt(failure(evidence="C:/ev/carameli-pr-412"))
    assert "ship-intent.md" in text
    for expected in (
        "#412",
        "carameli",
        "1 check failing",
        "test_every_public_symbol_is_named_by_a_test",
        fix_plan.EVIDENCE_DIR,
        "agent/auto/devkit-upgrade-v0-11-21-0917",
        "origin/main",
    ):
        assert expected in text


def test_the_upstream_prompt_names_every_project_and_pr_and_ends_in_the_ship_skill():
    group = (
        failure(project="carameli", number=412, url="u/412"),
        failure(project="roguelike", number=16, url="u/16"),
    )
    text = fix_prompts.upstream_prompt(group, "agent/fix-x-0918")
    assert "2 checkout(s) (carameli, roguelike)" in text
    assert "carameli #412 u/412" in text and "roguelike #16 u/16" in text
    assert "not in each consumer" in text
    # sports_betting #67: a template fix reaches no generated project, so a right test
    # of a project's own runner is fixed in that project.
    assert "A template reaches no project already generated" in text
    assert all(owned in text for owned in fix_plan.PROJECT_OWNED)
    # tvshell's main, 2026-12-25: no PR to fix its own file on.
    assert "for a red default branch, in a new worktree of that project" in text
    assert "ship-intent.md" in text and "agent/fix-x-0918" in text


def test_the_upstream_prompt_sends_a_pr_red_on_its_own_diff_to_that_pr():
    """devkit #387's upstream session found the cause was the PR's own diff and could
    only stop: nothing on a fresh branch off a green default lands on the PR."""
    text = fix_prompts.upstream_prompt((failure(),), "agent/fix")
    assert fix_prompts.OWN_DIFF in text
    assert "ship it as .claude/ship-intent.md says from that worktree" in text
    assert text.index(fix_prompts.OWN_DIFF) < text.index(fix_prompts.STOP)


def test_a_pr_whose_head_another_worktree_holds_is_fixed_in_that_tree():
    """photolab #42 (3d8295d6): `git worktree add` refused a head another tree held, a
    detached tree was refused a commit, and the session pushed by hand; the pass pushes
    an intent's branch by name, so the holding tree is the route."""
    text = fix_prompts.upstream_prompt((failure(),), "agent/fix")
    assert "already used by worktree" in text
    assert "that tree is the one to fix and ship from" in text
    assert "a push by hand" in text


def every_prompt() -> list[str]:
    """One of each shape of prompt a fresh session can be sent with."""
    return [
        fix_prompts.pr_prompt(failure()),
        fix_prompts.pr_prompt(failure(signature=(fix_plan.CONFLICT,))),
        fix_prompts.pr_prompt(failure(kind=fix_plan.COMMIT, number=0, signature=("x refused",))),
        fix_prompts.upstream_prompt((failure(), red_main()), "agent/fix"),
        fix_prompts.branch_prompt(red_main(), "agent/fix"),
        fix_prompts.nightly_prompt(failure(kind=fix_plan.NIGHTLY, number=3), "agent/fix"),
        fix_prompts.local_prompt(local_red(), "agent/fix"),
        fix_prompts.local_prompt(local_red(signature=(e2e_results.MISSING,)), "agent/fix"),
        fix_prompts.local_prompt(local_red(workflow=fix_plan.MEDIUM_TIER), "agent/fix"),
        fix_prompts.local_prompt(
            local_red(workflow=fix_plan.MEDIUM_TIER, signature=(e2e_results.MEDIUM.missing,)),
            "agent/fix",
        ),
    ]


def local_red(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.LOCAL,
        "number": 0,
        "head": "",
        "url": "",
        "reason": "",
        "workflow": "Local E2E",
        "sha": "59a4ef5aaaaa1111",
        "tip": "59a4ef5aaaaa1111",
        "signature": ("tests/test_tasks_live.py::test_every_picker_draws",),
    }
    base.update(fields)
    return failure(**base)


def test_the_local_prompt_says_it_ran_here_and_how_to_run_it_again(tmp_path):
    """The inverse of the gate's Linux note: this red was seen on this machine, so the
    fixer reproduces it -- and the PR gate never runs these tests, so its green on the
    fix is no evidence about them."""
    (tmp_path / "output.log").write_text("FAILED x\n", encoding="utf-8")
    text = fix_prompts.local_prompt(local_red(evidence=str(tmp_path)), "agent/fix-e2e")
    for expected in (
        "Local E2E run in carameli",
        "origin/main at 59a4ef5aaaaa",
        "test_every_picker_draws",
        "python scripts/e2e.py",
        f"{fix_plan.EVIDENCE_DIR}/ in this worktree -- read output.log there first",
        "its green is no evidence about them",
        "agent/fix-e2e",
    ):
        assert expected in text, expected
    assert fix_prompts.GATE_HOST not in text
    assert "Its output did not come down" in fix_prompts.local_prompt(local_red(), "b")


def test_a_missing_tier_sends_its_fixer_to_write_one_not_to_fix_a_run():
    """Every project owes the tier; one without it is red with the one `MISSING`
    signature, and its fixer has nothing to reproduce -- it has a tier to write."""
    text = fix_prompts.local_prompt(local_red(signature=(e2e_results.MISSING,)), "agent/e2e")
    for expected in (
        "carameli has no local end-to-end tier",
        "origin/main at 59a4ef5aaaaa carries no scripts/e2e.py",
        fix_prompts.LOCAL_E2E_RULE,
        "sync-devkit.py --pull",
        "agent/e2e",
    ):
        assert expected in text, expected
    assert "Fix what the run is failing on" not in text
    body = fix_prompts.missing_tier(local_red(signature=(e2e_results.MISSING,)), "agent/e2e")
    own = body.removesuffix(fix_prompts.FINISH)
    assert own != body
    assert not set("`'\"") & set(own), "the prompt crosses a wt command line"


def test_a_medium_tier_fixer_is_told_its_tier_and_that_it_must_bisect(tmp_path):
    """The tier tests only the tip, so one red spans every merge since its last green."""
    (tmp_path / "output.log").write_text("FAILED x\n", encoding="utf-8")
    red_run = local_red(
        workflow=fix_plan.MEDIUM_TIER,
        evidence=str(tmp_path),
        green_sha="a1b2c3d4e5f60000",  # pragma: allowlist secret
    )
    text = fix_prompts.local_prompt(red_run, "agent/fix-medium")
    for expected in (
        "Medium Tier run in carameli",
        "first seen at 59a4ef5aaaaa",
        "test_every_picker_draws",
        "spans every merge",
        "bisect with git bisect start 59a4ef5aaaaa a1b2c3d4e5f6",
        "Medium Tier run happened on this machine, on Windows",
        "python scripts/run-tests.py",
        "The PR gate runs on Linux",
        "agent/fix-medium",
    ):
        assert expected in text, expected
    assert fix_prompts.LOCAL_RERUN.strip() not in text
    assert "python scripts/e2e.py" not in text


def test_a_medium_tier_red_with_no_green_on_record_says_so_rather_than_naming_nothing():
    text = fix_prompts.local_prompt(local_red(workflow=fix_plan.MEDIUM_TIER), "b")
    assert "git bisect, from a commit you have shown is good" in text


def test_the_medium_prompts_cross_a_wt_command_line():
    red_run = local_red(workflow=fix_plan.MEDIUM_TIER, green_sha="a1b2c3d4e5f60000")
    for body in (fix_prompts.medium_body(red_run, "b"), fix_prompts.missing_medium(red_run, "b")):
        own = body.removesuffix(fix_prompts.FINISH)
        assert own != body
        assert not set("`'\"") & set(own), own


def test_a_project_with_no_runner_sends_its_fixer_to_write_one():
    missing = local_red(workflow=fix_plan.MEDIUM_TIER, signature=(e2e_results.MEDIUM.missing,))
    text = fix_prompts.local_prompt(missing, "agent/runner")
    for expected in (
        "carameli has nothing for the medium tier to run",
        "carries no scripts/run-tests.py",
        "medium_tier",
        "whole suite run under --all",
        "agent/runner",
    ):
        assert expected in text, expected
    assert "bisect" not in text


def test_a_devkit_medium_red_folded_upstream_is_told_how_to_reproduce_it():
    both = (
        local_red(project="devkit"),
        local_red(project="devkit", workflow=fix_plan.MEDIUM_TIER),
    )
    text = fix_prompts.upstream_prompt(both, "agent/fix")
    assert "devkit origin/main (medium tier) -- Medium Tier failing" in text
    assert text.count(fix_prompts.MEDIUM_RERUN.strip()) == 1
    assert text.count(fix_prompts.LOCAL_RERUN.strip()) == 1


def test_the_environment_a_tier_ran_in_is_the_wrappers_and_its_runners():
    """d789e104: a fixer told to run a red test "the same way" saw it pass, because the
    tier's run had `log-wrap.py`'s `FORCE_COLOR` and its shell did not."""
    wrapper = load_script("scripts/log-wrap.py").COLOR_ENV
    assert fix_prompts.WRAPPER_ENV == wrapper
    assert fix_prompts.MEDIUM_ENV == wrapper | load_script("scripts/tier-pass.py").RUN_ENV
    assert fix_prompts.LOCAL_ENV == wrapper | load_script("scripts/e2e-pass.py").RUN_ENV
    assert fix_prompts.HEALTH_ENV == wrapper | load_script("scripts/runtime_health.py").RUN_ENV


def _health_red(evidence: str = "") -> fix_plan.Failure:
    return local_red(
        project="tvshell",
        workflow=fix_plan.RUNTIME_HEALTH,
        signature=("tvshell::health::crash::kodi.exe",),
        evidence=evidence,
    )


def test_a_deploy_fixer_installs_as_an_administrator_over_ssh_never_by_the_job(tmp_path):
    """26344b11 and eec7a19c: pathswitch's deploy needs an administrator, the scheduled job
    runs it unelevated, and nobody was sent at the red."""
    (tmp_path / "output.log").write_text("deploy FAILED\n", encoding="utf-8")
    red = local_red(
        project="pathswitch",
        base="main",
        workflow=fix_plan.DEPLOY,
        signature=("pathswitch: scripts/deploy.py failed (exit 1)",),
        evidence=str(tmp_path),
    )
    text = fix_prompts.local_prompt(red, "agent/fix-deploy")
    for expected in (
        "The deploy of pathswitch",
        "python scripts/deploy.py",
        "DEVKIT_DEPLOY=1",
        "pathswitch: scripts/deploy.py failed (exit 1)",
        "output.log",
        "robo QA waits",
        "ssh to a peer and from there back to this PC",
        "never make the scheduled job run it elevated",
        "naming the interpreter by its resolved path",
        "agent/fix-deploy",
    ):
        assert expected in text, expected
    assert "Local E2E run happened" not in text, "no e2e rerun advice for a deploy"
    assert fix_prompts.deploy_body(red, "agent/fix-deploy") in text


def test_a_runtime_health_fixer_writes_the_test_that_should_have_been_red(tmp_path):
    """No test is red: a program failed in use, so the fixer reproduces it as a test and
    is told the check itself stays red until the fix is installed."""
    (tmp_path / "runtime-health.json").write_text("{}", encoding="utf-8")
    text = fix_prompts.local_prompt(_health_red(str(tmp_path)), "agent/fix-crash")
    for expected in (
        "Runtime Health check in tvshell",
        "tvshell::health::crash::kodi.exe",
        "read runtime-health.json there first",
        "python scripts/health.py",
        "DEVKIT_HEALTH=1",
        "stays red until your fix is merged and deployed",
        "write a test that fails on it the way the program did",
        "Never quiet the check",
        "agent/fix-crash",
    ):
        assert expected in text, expected
    assert fix_prompts.LOCAL_RERUN.strip() not in text
    assert "bisect" not in text


def test_a_runtime_health_red_with_no_artifact_points_at_its_output_or_says_none_came():
    assert "read output.log there first" in fix_prompts.health_body(_health_red("x"), "b")
    assert "did not come down" in fix_prompts.health_body(_health_red(), "b")


def test_the_health_prompt_crosses_a_wt_command_line(tmp_path):
    (tmp_path / "runtime-health.json").write_text("{}", encoding="utf-8")
    body = fix_prompts.health_body(_health_red(str(tmp_path)), "b")
    own = body.removesuffix(fix_prompts.FINISH)
    assert own != body
    assert not set("`'\"") & set(own), own


def test_a_failed_acceptance_check_tells_its_fixer_to_fix_the_system_not_the_check():
    """tvshell 2026-12-10: a session judged its own volume fix and called a limiter a
    leveller. A fixer sent at a check's fail is told the check is not its to loosen,
    and that its own intent is not the verdict."""
    red = local_red(
        project="tvshell",
        workflow=fix_plan.RUNTIME_HEALTH,
        signature=("health::check::tvshell::speaker-levels",),
        evidence="x",
    )
    body = fix_prompts.health_body(red, "b")
    for expected in (
        "acceptance check",
        "never edit the check file",
        # f3c2b614: without the tree it measured origin's check in the main checkout.
        "scripts/acceptance.py measure PROJECT ID --checkout TREE",
        "the next scheduled measurement gives that",
        # 1c5032c4: a check reading the installed program's log found none in the tree.
        "that is {deployed} in its command, not {checkout}",
        # 6977cdae: a red because the owner switched it off had no way out but a no-change
        # intent while the check stayed red.
        "owner switched off what the check measures",
        "give the check an owner_switch",
        # fea7f503: every red was a check that did not measure the request, and the general
        # never-edit rule pointed the fixer the wrong way.
        "cannot see the symptom the owner described",
        "make the check measure it",
        "own commands broke before they measured anything",
        "keeping or tightening every bound",
        # 58b86fae: a check counting from a fixed date stayed red over an event its fix had
        # ended, and the never-edit rule kept the fixer from moving that date.
        "an event from before the fix was installed",
        "Make it count from DEVKIT_ACCEPTANCE_SINCE",
    ):
        assert expected in body, expected
    assert not set("`'\"") & set(body.removesuffix(fix_prompts.FINISH))
    assert "acceptance check" not in fix_prompts.health_body(_health_red("x"), "b")


def test_a_health_red_folded_upstream_is_told_how_its_check_is_run():
    assert fix_prompts._rerun(_health_red()) is fix_prompts.HEALTH_RERUN


def _acceptance_red(*signature: str):
    return local_red(
        project="data-lake",
        workflow=fix_plan.RUNTIME_HEALTH,
        signature=signature,
        evidence="x",
    )


def test_an_acceptance_only_red_is_never_told_to_run_a_health_script():
    """data-lake 2026-12-19 (aa34480c): a fixer sent at a failed checks/ file was told to
    run scripts/health.py "the same way", in a project that has none: acceptance.py
    measured the check, so the prompt names that instead."""
    red = _acceptance_red("health::check::data-lake::dashboard-hypertable")
    body = fix_prompts.health_body(red, "b")
    assert fix_prompts.HEALTH_CONTRACT not in body.replace(
        f"do not look for {fix_prompts.HEALTH_CONTRACT}", ""
    )
    assert fix_prompts.ACCEPTANCE_RERUN in body
    assert "scripts/acceptance.py measure PROJECT ID --checkout TREE" in body
    assert "Never quiet the check instead. " in body
    assert not set("`'\"") & set(body.removesuffix(fix_prompts.FINISH))
    assert fix_prompts._rerun(red) is fix_prompts.ACCEPTANCE_RERUN


def test_a_red_mixing_a_script_finding_with_an_acceptance_check_keeps_the_script():
    red = _acceptance_red("health::check::data-lake::x", "data-lake::health::crash::y")
    body = fix_prompts.health_body(red, "b")
    assert fix_prompts.HEALTH_RERUN in body
    assert f"change what {fix_prompts.HEALTH_CONTRACT} reports" in body
    assert "acceptance check" in body
    assert fix_prompts._rerun(red) is fix_prompts.HEALTH_RERUN


def test_acceptance_only_needs_every_finding_to_be_a_check():
    assert fix_prompts.acceptance_only(("health::check::p::a", "health::check::p::b"))
    assert not fix_prompts.acceptance_only(("health::check::p::a", "p::health::crash::b"))
    assert not fix_prompts.acceptance_only(())


def test_health_rerun_names_the_script_unless_every_finding_is_a_check():
    assert fix_prompts.health_rerun(("health::check::p::a",)) is fix_prompts.ACCEPTANCE_RERUN
    assert fix_prompts.health_rerun(("p::health::crash::b",)) is fix_prompts.HEALTH_RERUN
    assert fix_prompts.health_rerun(()) is fix_prompts.HEALTH_RERUN


def test_each_tiers_prompt_names_the_environment_to_reproduce_it_under():
    medium = fix_prompts.local_prompt(local_red(workflow=fix_plan.MEDIUM_TIER), "b")
    local = fix_prompts.local_prompt(local_red(), "b")
    assert "env FORCE_COLOR=1 PY_COLORS=1 " in medium
    assert "PYTEST_XDIST_AUTO_NUM_WORKERS=2 in front of it" in medium
    assert "env FORCE_COLOR=1 PY_COLORS=1 " in local
    assert "DEVKIT_E2E=1" in local and "DEVKIT_E2E=1" not in medium


def test_the_environment_sentence_is_one_env_prefix():
    said = fix_prompts.env_said({"A": "1", "B": "x"})
    assert "with env A=1 B=x in front of it" in said
    assert said.startswith(" ") and said.endswith(".")
    assert not set("`'\"") & set(said), "the prompt crosses a wt command line"


def test_a_devkit_local_red_folded_upstream_is_told_how_to_reproduce_it():
    """devkit's own local red is harness-shaped, so it reaches the upstream session,
    whose shared sentence otherwise points at a run URL a local run does not have."""
    text = fix_prompts.upstream_prompt((local_red(project="devkit"),), "agent/fix")
    assert "devkit origin/main (local e2e) -- Local E2E failing" in text
    assert text.count(fix_prompts.LOCAL_RERUN.strip()) == 1
    assert fix_prompts.LOCAL_RERUN.strip() not in fix_prompts.upstream_prompt((failure(),), "b")
    assert "takes the failing test ids" in text, "not a half-hour run per red, before and after"


def test_every_prompt_ends_on_the_one_narrow_exit():
    """A fresh session read "if it cannot be fixed, stop" as leave for any obstacle:
    devkit #387's stopped with the fix one worktree away. Every prompt now ends on the
    same exit, which names the three blockers that justify stopping and the obstacles
    that do not -- so a new prompt cannot quietly bring back a wider one."""
    for text in every_prompt():
        assert text.endswith(fix_prompts.STOP)
        assert text.count(fix_prompts.STOP) == 1


def test_every_prompt_opens_by_declaring_the_fixer_role():
    """The vendored rules are written for project sessions, and a fixer is told apart
    from one by this sentence alone -- the launcher's declaration, never an inference
    from what the prompt happens to name."""
    for text in every_prompt():
        assert text.startswith(fix_prompts.ROLE)
        assert text.count(fix_prompts.ROLE) == 1


def test_the_role_points_at_a_fixer_file_every_consumer_receives():
    """PR fixers run in consumer checkouts too, so the file has to be vendored; and the
    override is spelled in the sentence itself for a consumer that has not pulled it."""
    rel = ".claude/fixer.md"
    assert rel in fix_prompts.ROLE
    assert (REPO_ROOT / rel).is_file()
    sync = load_script("scripts/sync-devkit.py")
    assert rel in sync.MANIFEST
    for overridden in ("the harness is not your job", "and stop"):
        assert overridden in fix_prompts.ROLE
    # A fixer ships an intent like any session; the pass commits and pushes (FINISH).
    assert "commit" not in fix_prompts.ROLE and "push" not in fix_prompts.ROLE
    assert not set("\"'`") & set(fix_prompts.ROLE)


def test_the_fixer_file_says_a_choice_is_never_a_blocker_and_size_only_warns():
    """Every fixer reads this before its prompt's exit clause: it must not leave a design
    fork looking like a stop, nor send a session shaving a module to fit its size."""
    text = (REPO_ROOT / ".claude" / "fixer.md").read_text(encoding="utf-8")
    assert "Is the obstacle a choice?** Never a blocker" in text
    assert "`definitions` only warn" in text


def test_no_prompt_offers_the_open_exit():
    """The phrasing that let any obstacle count as a blocker, anywhere in the module."""
    source = Path(fix_prompts.__file__).read_text(encoding="utf-8")
    code = source.split("STOP = (", 1)[1]
    assert "what is in the way" not in code
    for text in every_prompt():
        assert "cannot be fixed" not in text and "cannot be done" not in text


def test_the_exit_names_its_blockers_what_is_not_one_and_asks_for_evidence():
    for expected in (
        "three blockers only",
        "quote the exact command",
        "a step only the owner can take",
        "An admin right is not one of them",
        "ssh to that PC",
        "copy it over ssh without printing it",
        "outside this repository",
        "adding a worktree on another branch",
        "what you tried first",
        # the line `fix_reports.waits_on` reads, so a wait on another PR is held, not filed
        "a line Waits on: and the full github.com URL",
        # and the same line for a devkit fix still waiting for its release (71c34c35)
        "merged in devkit that no devkit release carries yet is the same wait",
        # and the same line for a site's outage (9266f124)
        "put Waits on: and the https URL that has to answer",
        # the marker `fix_reports.blocked_reason` reads; only an owner's step awaits them
        f"a line {fix_reports.PROMPT_PERSON_STEP} and that step",
        "sends the next fixer at anything else",
    ):
        assert expected in fix_prompts.STOP
    # It crosses a wt command line with every other sentence here.
    assert not set("\"'`") & set(fix_prompts.STOP)


def test_the_hop_back_names_this_pc_as_every_peer_knows_it():
    """A fixer sent through a peer had to guess what the peer calls this PC: no fleet block
    lists its own host, and the exit said only to ssh back here (friction 6a6b5049). Every
    peer's block (`fleet_ssh.render_block`) names it by `harness_events.host_name`."""
    import harness_events

    name = harness_events.host_name()
    assert f"then ssh {name}" in fix_prompts.STOP
    assert "ssh back here" not in fix_prompts.STOP
    assert fix_prompts.hop_back("desktop-x1").startswith(
        "ssh to the peer, then ssh desktop-x1, the name every peer gives this PC; "
    )


def test_the_hop_back_says_how_to_run_commands_in_the_shell_it_lands_in():
    """3d613f98: the hop landed in Windows PowerShell 5, which refused a cmd-style line
    ("The token '&&' is not a valid statement separator") and then quoting nested through
    two hops; a .ps1 run with -File is what worked."""
    for text in (fix_prompts.hop_back("desktop-x1"), fix_prompts.STOP):
        assert "cmd.exe or Windows PowerShell 5" in text  # by PC (93a18199)
        assert "powershell -NoProfile -ExecutionPolicy Bypass -File" in text
        assert "never pwsh" in text  # which an SSH login may not start (ad6a9a89)
    deploy = fix_prompts.deploy_body(failure(workflow=fix_plan.DEPLOY), "agent/b")
    assert fix_prompts.HOP_SHELL in deploy
    assert not set("\"'`") & set(fix_prompts.HOP_SHELL)


def test_the_nightly_prompt_names_the_workflow_the_issue_and_the_fresh_branch():
    nightly = failure(
        kind=fix_plan.NIGHTLY, workflow="Nightly", number=7, url="u/7", signature=("tests/t.py::a",)
    )
    text = fix_prompts.nightly_prompt(nightly, "agent/fix-nightly-0918")
    assert "Nightly workflow in carameli" in text
    assert "issue #7 (u/7)" in text
    assert "origin/main" in text and "agent/fix-nightly-0918" in text
    assert "closes itself" in text


def test_the_nightly_prompt_names_the_red_runs_commit_beside_the_tip_it_was_cut_from():
    """41924a97: `failed-jobs.log` named no commit, and a fixer spent a `gh issue view`
    and a `gh pr list` learning it was older than its tree. c7979142: another slept in a
    loop waiting for the issue to close, which is the pass's to read."""
    tip = "b31b60c" + "b" * 33
    fields = {"kind": fix_plan.NIGHTLY, "workflow": "Nightly", "number": 69, "tip": tip}
    nightly = failure(**fields, run_id="36410261314", sha="59a4ef5" + "a" * 33)
    text = fix_prompts.nightly_prompt(nightly, "agent/fix-nightly-0928")
    assert "run 36410261314 at 59a4ef5aaaaa, which is not the tip" in text
    assert "whether origin/main already fixes it" in text
    assert "off origin/main at b31b60cbbbbb" in text
    assert "do not wait for it" in text
    at_tip = fix_prompts.nightly_prompt(failure(**fields, sha=tip), "agent/fix-nightly-0928")
    assert "which is not the tip" not in at_tip and "at b31b60cbbbbb" in at_tip


def _dependabot(*signature: str) -> fix_plan.Failure:
    return failure(
        kind=fix_plan.DEPENDABOT,
        number=0,
        title="Dependabot in ibkr_trader: 1 package(s) with alerts no PR answers",
        url="https://run/9",
        signature=signature,
    )


def test_the_dependabot_prompt_names_each_bump_and_where_the_evidence_is():
    alert = f"{fix_plan.ALERT_ENTRY}urllib3 >= 2.8.0"
    text = fix_prompts.dependabot_prompt(
        _dependabot(alert, "run sqlalchemy: dependency_file_content_not_changed"), "agent/fix-d"
    )
    assert text.startswith(fix_prompts.ROLE)
    assert "Bump each of these to at least the version named: urllib3 >= 2.8.0." in text
    assert "Update jobs also fail on: run sqlalchemy" in text
    assert f"{fix_plan.EVIDENCE_DIR}/{fix_plan.DEPENDABOT_EVIDENCE}" in text
    assert "Name every package you bumped" in text, "how the pass knows an alert is answered"
    assert "path dependency" not in text, "nothing to say about a sibling there is not"
    assert not set("`") & set(text)


def test_the_coverage_prompt_moves_each_runtime_everywhere_and_adds_each_entry():
    runtime = f"{fix_plan.RUNTIME_ENTRY}python 3.12 -> 3.14"
    manifest = f"{fix_plan.UNCOVERED_ENTRY}npm in /"
    red = _dependabot(runtime, manifest)
    text = fix_prompts.dependabot_prompt(red, "agent/fix-d")
    assert text == fix_prompts.coverage_prompt(red, "agent/fix-d")
    assert text.startswith(fix_prompts.ROLE)
    assert "Move each runtime: python 3.12 -> 3.14." in text
    assert "fix whatever the new version breaks" in text
    # cf931ead: at ruff's py314 its formatter writes syntax a 3.12 floor cannot parse, and
    # rewrites vendored files the drift check compares byte for byte.
    assert "any lint or type-check target" not in text
    assert "ruff's target-version and mypy's python_version follow the requires-python" in text
    assert "No Dependabot entry reads these: npm in /." in text
    assert f"{fix_plan.EVIDENCE_DIR}/{fix_plan.DEPENDABOT_EVIDENCE}" in text
    assert "Bump only what is named" not in text, "that is an alert's prompt"
    assert not set('`"') & set(text), "the prompt crosses a wt command line"

    only = fix_prompts.dependabot_prompt(_dependabot(manifest), "agent/f")
    assert "Move each runtime" not in only
    # A runtime is what every test reads, so its fixer runs the whole suite, and is told so
    # ahead of FINISH, which says a whole suite is not a fixer's (817904fc).
    assert text.index(fix_prompts.RUNTIME_TESTS) < text.index(fix_prompts.RUNNER_SENTENCE.strip())
    assert fix_prompts.RUNTIME_TESTS not in only
    # 4b4b6476: a run killed for memory was finished as five shards cut by hand. The prompt
    # points at what `run-tests.py --help` says, so that has to say it.
    assert "low on memory, give the same command again" in fix_prompts.RUNTIME_TESTS
    assert "in parts" in load_script("scripts/run-tests.py").ALL_HELP
    assert "No Dependabot entry" not in fix_prompts.dependabot_prompt(
        _dependabot(runtime), "agent/f"
    )


def test_the_coverage_prompt_promises_no_lone_majors_for_a_pre_commit_entry():
    """a5e7ce0d: every fixer copied "minor and patch grouped, majors on their own" into its
    PR and its check for hooks too. Dependabot cannot read a rev's leading `v` as a version,
    so no setting delivers that, and QA failed each entry for it."""
    manifest = f"{fix_plan.UNCOVERED_ENTRY}pre-commit in /"
    text = fix_prompts.coverage_prompt(_dependabot(manifest), "agent/f")
    hooks = text[text.index("A pre-commit entry") :]
    assert "whose one pattern is *, never by update-types" in hooks
    assert "so a hook's major arrives in the group too" in hooks
    assert "promise no major on its own" in hooks


def test_the_coverage_prompt_moves_libraries_and_dates_ignores():
    library = f"{fix_plan.LIBRARY_ENTRY}lightgbm 4.6.0"
    hold = f"{fix_plan.HOLD_ENTRY}mariadb"
    red = _dependabot(library, hold)
    assert fix_plan.is_coverage(red)
    text = fix_prompts.coverage_prompt(red, "agent/f")
    assert "behind a release that has been out for weeks: lightgbm 4.6.0." in text
    assert "Then find why Dependabot did not move them" in text
    assert "no day to look again, or it has come, or they have been renewed" in text
    assert "as the evidence says of each: mariadb." in text
    # 2026-12-28: an action, a hook and a tool in a command are libraries here too.
    assert "owner/repository is a workflow's action or a pre-commit hook" in text
    assert "a tool whose version stands in a command moves there" in text
    assert not set('`"') & set(text), "the prompt crosses a wt command line"
    # What the prompt asks for is what the reader takes.
    (example,) = dependabot_holds.holds(
        f"ignore:\n  # why, {fix_prompts.LOOK_AGAIN}\n  - dependency-name: x\n"
    )
    assert example.until == "2027-03-26"
    only = fix_prompts.coverage_prompt(_dependabot(library), "agent/f")
    assert "These ignores" not in only
    service = fix_prompts.coverage_prompt(
        _dependabot(f"{fix_plan.SERVICE_ENTRY}postgres 16 -> 18"), "agent/f"
    )
    assert fix_prompts.LOOK_AGAIN in service
    assert "the only files named are workflows, Dockerfiles or devkit's templates" in service


def test_a_services_major_is_backed_up_rehearsed_and_checked_for_good():
    """2026-12-23: homelab's mariadb 13 was green while Nextcloud allowed 12.3 at most, and
    a migration left to the owner is one nobody does."""
    move = "timescale/timescaledb 2-pg16 -> 2-pg18"
    red = _dependabot(f"{fix_plan.SERVICE_ENTRY}{move}")
    assert fix_plan.is_coverage(red)
    text = fix_prompts.dependabot_prompt(red, "agent/fix-d")
    assert text == fix_prompts.service_prompt(red, "agent/fix-d", move)
    assert text.startswith(fix_prompts.ROLE) and move in text
    assert "Never delete or overwrite the old volume or a backup" in text
    assert "never run compose down with -v" in text
    assert "take the newest major they do support" in text
    assert "restore that backup into a throwaway container" in text
    assert "it must never come up empty" in text
    assert "-major.toml" in text and ".devkit-queue agent task with when set to merged" in text
    assert not set('`"') & set(text), "the prompt crosses a wt command line"


def test_a_services_major_says_what_to_ship_when_no_pc_runs_the_service():
    """bf95882f: no PC runs homelab's stacks, and step 6 asked for a check "on the PC that
    runs the service", so the fixer had to work out for itself that none was owed."""
    red = _dependabot(f"{fix_plan.SERVICE_ENTRY}audiobookshelf 2 -> 3")
    text = fix_prompts.dependabot_prompt(red, "agent/fix-d")
    case = text[text.index("If no PC you reached runs the service or holds its data") :]
    assert text.index("(6) Ship checks/") < text.index(case) < text.index("In the intent's body")
    assert "rehearse step 4 on data you seed in the old version" in case
    assert "ship neither that check nor the clean-up task" in case
    assert "the task of a PC you could not reach ships both if it finds data there" in case
    assert not set('`"') & set(text), "the prompt crosses a wt command line"


def test_a_failing_update_job_sends_its_fixer_at_the_cause_not_only_the_bump():
    """dd07a7ab: data-lake's job failed on sqlalchemy five weeks running; one fixer bumped
    the lock by hand, the next found nothing to bump, and the manifest spelled it
    SQLAlchemy, which Dependabot's case-sensitive match never rewrote."""
    text = fix_prompts.dependabot_prompt(
        _dependabot("run sqlalchemy: dependency_file_content_not_changed"), "agent/fix-d"
    )
    assert "a bump by hand answers one run" in text
    assert "how many runs in a row each job has failed" in text
    assert "Find what in this repository stops Dependabot and fix that, with a test" in text
    assert "case-sensitive match on the lowercase package name" in text
    assert not set('`"') & set(text), "the prompt crosses a wt command line"

    other = fix_prompts.dependabot_prompt(_dependabot("run Something else broke"), "agent/f")
    assert "Find what in this repository stops Dependabot" in other
    assert "case-sensitive" not in other, "a kind's cause is said only for that kind"

    alert_only = fix_prompts.dependabot_prompt(
        _dependabot(f"{fix_plan.ALERT_ENTRY}urllib3 >= 2.8.0"), "agent/f"
    )
    assert "stops Dependabot" not in alert_only, "no failing job, nothing to say about one"


def test_an_unfetchable_sibling_is_said_with_the_only_two_fixes_and_never_a_retry():
    """ibkr_trader: every Dependabot job died on `"data-lake" at /pyproject.toml`."""
    text = fix_prompts.dependabot_prompt(
        _dependabot(
            f"{fix_plan.ALERT_ENTRY}urllib3 >= 2.8.0", f"{fix_plan.UNFETCHABLE_ENTRY}data-lake"
        ),
        "agent/fix-d",
    )
    assert "dies on the path dependency data-lake" in text
    assert "re-running or retrying Dependabot changes nothing -- do neither" in text
    assert "bump the packages by hand in this repository" in text
    assert "give data-lake a source Dependabot can fetch" in text
    assert "move that ref to the sibling commit you locked against" in text
    assert "Update jobs also fail" not in text, "the sibling is said once, as the cause"


def test_a_pr_prompt_sends_its_fixer_to_the_prs_own_description():
    """42482fc1: ibkr_trader #98's body named the unmerged data-lake branch it needs; its
    resolver was not pointed there, and found out from tests that would not import."""
    for shape in (failure(), failure(signature=(fix_plan.CONFLICT,))):
        text = fix_prompts.pr_prompt(shape)
        body = f"gh api 'repos/{{owner}}/{{repo}}/pulls/{shape.number}' --jq .body"
        assert f"Read the PR's description first ({body})" in text
    commit = failure(kind=fix_plan.COMMIT, number=0, signature=("x refused",))
    assert "/pulls/" not in fix_prompts.pr_prompt(commit), "a refused commit has no PR yet"


def test_no_pr_prompt_sends_its_fixer_to_graphql():
    """504560ae: `gh pr view 1137 --json state` failed twice on "GraphQL: API rate limit
    already exceeded" while the REST pulls endpoint answered -- the quota the pass's own
    resolution checks spend is GraphQL's, so a prompt's PR reads go to REST."""
    for shape in (failure(), failure(signature=(fix_plan.CONFLICT,))):
        assert "gh pr view" not in fix_prompts.pr_prompt(shape)


def test_a_red_pr_fixer_may_close_an_obsolete_pr_rather_than_leave_it_red():
    """carameli #527 sat red for days with nothing sent at it; a PR the base has already
    overtaken is fixed by closing it, never by leaving it open."""
    red = failure()
    text = fix_prompts.pr_prompt(red)
    assert f"gh pr close {red.number} --comment" in text
    assert "--delete-branch" not in text, "c5500a3e: ship-intent.md says leave the branch"
    assert f"origin/{red.base} already holds its change" in text
    assert text.endswith(fix_prompts.STOP)
    # A resolver gets the same way out since 600762b6:
    # test_a_resolver_closes_a_pr_its_base_already_superseded.


def test_a_resolver_is_told_the_true_base_when_the_base_squashed_part_of_its_branch():
    """6c10216b: #96 squashed #98's first two commits into main, so `git merge` called
    eight files add/add against a merge base older than both."""
    conflicted = failure(signature=(fix_plan.CONFLICT,))
    squashed = "#96 (head 70aa105, squashed as 1731e5e)"
    text = fix_prompts.pr_prompt(conflicted, fix_prompts.TreeNotes(squashed=squashed))
    assert f"origin/main holds PR {squashed} as one commit" in text
    assert "squash commit as the true base" in text
    # ddf00bbc: devkit's resolver was told "git calls every file they added add/add" and
    # got one content conflict and no add/add -- the prompt says what may happen, not what will.
    assert "calls every file" not in text and "what `git merge` actually reports" in text
    assert text.endswith(fix_prompts.STOP)
    assert "squash" not in fix_prompts.pr_prompt(conflicted)


def test_a_conflicted_pr_gets_the_resolver_prompt_which_names_no_failure():
    """The gate cannot have run, and a resolver told "also fix the tests" fixes the
    wrong thing; whatever the gate says after the push is the next pass's business."""
    text = fix_prompts.pr_prompt(failure(signature=(fix_plan.CONFLICT, "tests/t.py::a")))
    assert "merge conflict with origin/main" in text
    assert "tests/t.py::a" not in text and "Failing" not in text
    assert "next pass" in text


def test_a_resolver_rereads_the_pr_state_because_it_can_merge_mid_resolve():
    """739ba173: #1124 merged while its resolver worked, and the resolver learned it only
    from a budget overrun; the prompt has it read the state before merging and finishing."""
    conflicted = failure(signature=(fix_plan.CONFLICT,))
    text = fix_prompts.pr_prompt(conflicted)
    state = f"gh api 'repos/{{owner}}/{{repo}}/pulls/{conflicted.number}' --jq .state"
    assert f"Read {state} before the merge and again" in text
    assert "no longer open" in text and "leave no merge in the tree" in text
    assert text.endswith(fix_prompts.STOP)
    assert "--jq .state" not in fix_prompts.pr_prompt(failure()), "a red PR's fixer has _obsolete"


def test_a_resolver_closes_a_pr_its_base_already_superseded():
    """600762b6: #1139 was a third fix of a red #1126 and #1128 had already fixed; it
    conflicted with both, and its resolver -- told only to merge so both sides survive --
    merged a duplicate rather than close it. Two fixes of one red conflict by nature, so
    a conflict is where a superseded PR shows, and its resolver is told it may close it."""
    conflicted = failure(signature=(fix_plan.CONFLICT,))
    text = fix_prompts.pr_prompt(conflicted)
    assert f"gh pr close {conflicted.number} --comment" in text
    assert "origin/main already holds its change" in text
    assert text.endswith(fix_prompts.STOP)


def test_a_pr_prompt_says_when_its_tree_holds_what_an_earlier_session_left():
    """#422's resolver was sent into a tree with 21 files unstaged from an earlier
    session and told nothing of it (f7167792); the pass knew, and only printed it."""
    left = "the tree has uncommitted changes"
    for red in (failure(), failure(signature=(fix_plan.CONFLICT,))):
        text = fix_prompts.pr_prompt(red, fix_prompts.TreeNotes(left=left))
        assert left in text and "git status" in text and "earlier session" in text
        assert f"git log origin/{red.head}..HEAD" in text
        # 5f5c4b3c: told only to look, a fixer worked on a base three merges behind.
        assert f"git fetch origin {red.head} and git merge origin/{red.head}" in text
        assert "already up to date" not in text
    assert "earlier session" not in fix_prompts.pr_prompt(failure())
    assert "already up to date with its base" in fix_prompts.pr_prompt(failure())


def test_a_red_pr_behind_its_base_is_told_to_merge_it_before_fixing_anything():
    """carameli #474: "already up to date with its base" was said of a head master had
    moved past with the very fix the gate wanted, and the fixer found it by hand. The
    claim is made only when the dispatch checked it; otherwise the lag is said."""
    lag = "origin/main has 2 commits it does not"
    text = fix_prompts.pr_prompt(failure(), fix_prompts.TreeNotes(lag=lag))
    assert "already up to date" not in text
    assert lag in text and "git merge origin/main" in text
    assert "a fix the base already carries" in text
    left = "the tree has uncommitted changes"
    both = fix_prompts.pr_prompt(failure(), fix_prompts.TreeNotes(left=left, lag=lag))
    assert left in both and lag in both and "already up to date" not in both
    conflicted = failure(signature=(fix_plan.CONFLICT,))
    conflict = fix_prompts.pr_prompt(conflicted, fix_prompts.TreeNotes(lag=lag))
    assert lag not in conflict, "a resolver is already told to merge the base"


def test_a_refused_commit_gets_the_prompt_for_its_own_worktree():
    refused = failure(kind=fix_plan.COMMIT, number=0, signature=("commit refused: secrets",))
    text = fix_prompts.pr_prompt(refused)
    assert "The commit stage refused the change on agent/auto/devkit-upgrade-v0-11-21-0917" in text
    assert "logs/ship-intent.refused.md" in text and "fix pass commits" in text


def test_every_pr_shape_names_a_cache_an_elevated_session_locked_and_the_way_round_it():
    """cadb6ba8: sports_betting #48's fixer reused a tree an elevated session had run
    pytest in, found its `.pytest_cache` by `WinError 5`, and worked out
    `-p no:cacheprovider` alone. The prompt says so up front, in every shape."""
    locked = {".pytest_cache": "PYTEST_ADDOPTS=-p no:cacheprovider"}
    shapes = (
        failure(),
        failure(signature=(fix_plan.CONFLICT,)),
        failure(kind=fix_plan.COMMIT, number=0, signature=("x refused",)),
    )
    for red in shapes:
        text = fix_prompts.pr_prompt(red, fix_prompts.TreeNotes(locked=locked))
        assert "An elevated session left .pytest_cache" in text
        assert "PYTEST_ADDOPTS=-p no:cacheprovider" in text
        assert text.endswith(fix_prompts.STOP)
        assert "elevated session" not in fix_prompts.pr_prompt(red)
        assert "elevated session" not in fix_prompts.pr_prompt(
            red, fix_prompts.TreeNotes(locked={})
        )


def test_a_pr_prompt_quotes_a_refusal_already_standing_in_its_tree(tmp_path):
    """d609d34d: carameli #395's real blocker was an earlier fixer's intent the commit
    stage had refused (detect-secrets, `.secrets.baseline` unstaged), recorded in the
    tree's `ship-state.json`, while the prompt named only the red check -- five calls to
    find. The fixer's own work ships through that same stage, so the prompt says so."""
    state = tmp_path / "logs" / "ship-state.json"
    state.parent.mkdir()
    output = "detect-secrets.......Failed\n- hook id: detect-secrets\n.secrets.baseline unstaged\n"
    state.write_text(
        json.dumps({"stage": "refused", "step": "commit", "output": output}), encoding="utf-8"
    )
    refusal = fix_prompts.standing_refusal(tmp_path)
    assert refusal.startswith("commit: ") and "detect-secrets" in refusal
    for red in (failure(), failure(signature=(fix_plan.CONFLICT,))):
        text = fix_prompts.pr_prompt(red, fix_prompts.TreeNotes(refusal=refusal))
        assert "refused" in text and ".secrets.baseline unstaged" in text
    assert "ship-state" not in fix_prompts.pr_prompt(failure())
    # A shipped state, no state, or an unreadable one: nothing to quote.
    state.write_text(json.dumps({"stage": "shipped"}), encoding="utf-8")
    assert fix_prompts.standing_refusal(tmp_path) == ""
    state.write_text("{", encoding="utf-8")
    assert fix_prompts.standing_refusal(tmp_path) == ""
    assert fix_prompts.standing_refusal(tmp_path / "nowhere") == ""


def test_the_upstream_prompt_names_every_id_across_the_group():
    group = (failure(signature=("a::t",)), failure(project="x", signature=("b::u",)))
    text = fix_prompts.upstream_prompt(group, "agent/fix")
    assert "carameli #412 -- 1 check failing: a::t" in text
    assert "x #412 -- 1 check failing: b::u" in text


def test_the_branch_prompt_names_the_base_the_run_the_ids_and_the_fresh_branch():
    text = fix_prompts.branch_prompt(
        red_main(project="carameli", signature=("tests/t.py::a",), evidence="C:/ev/x"),
        "agent/fix-pr-gate-0919",
    )
    for expected in (
        "PR Gate workflow in carameli is red on origin/main itself",
        "fb17a31",
        "u/run",
        "tests/t.py::a",
        fix_plan.EVIDENCE_DIR,
        "agent/fix-pr-gate-0919",
        "ship-intent.md",
    ):
        assert expected in text


def test_the_branch_prompt_claims_a_reproduction_only_for_a_tree_cut_at_the_red_commit():
    """4fb406da: a tree cut past the red run was told the failure reproduces there, while
    a merge since had fixed three of its four failures."""
    red = red_main(sha="b421be2daf40")
    at_red = fix_prompts.branch_prompt(red, "agent/fix", "b421be2daf40ffff")
    assert "cut at b421be2daf40 itself, so the failure reproduces here" in at_red
    past = fix_prompts.branch_prompt(red, "agent/fix", "69d1674abcdef0")
    assert "so the failure reproduces here" not in past
    assert "cut at 69d1674abcde" in past and "git log b421be2daf40..HEAD" in past
    unknown = fix_prompts.branch_prompt(red, "agent/fix")
    assert "so the failure reproduces here" not in unknown
    assert "may be past the red run" in unknown


def test_a_prompt_says_when_no_artifact_came_down_instead_of_naming_an_empty_directory():
    """Two sessions were told the logs were under logs/gate/ and spent turns finding
    the directory absent: the run had aged out, or uploaded nothing."""
    none = failure(evidence="", url="u/412")
    some = failure(evidence="C:/ev/carameli-pr-412")
    assert "No artifact came down from the run; read it at u/412" in fix_prompts.pr_prompt(none)
    assert fix_plan.EVIDENCE_DIR not in fix_prompts.pr_prompt(none)
    assert fix_plan.EVIDENCE_DIR in fix_prompts.pr_prompt(some)
    nightly = failure(kind=fix_plan.NIGHTLY, workflow="Nightly", number=7, url="u/7", evidence="")
    assert "No artifact came down" in fix_prompts.nightly_prompt(nightly, "agent/fix")
    assert "No artifact came down" in fix_prompts.branch_prompt(red_main(evidence=""), "agent/fix")
    assert "read the run at its URL" in fix_prompts.upstream_prompt((none,), "agent/fix")


def test_a_prompt_names_a_failing_check_that_is_no_github_actions_run():
    """c5153bba: a Cloudflare `Workers Builds` check's fixer was told "No artifact came
    down from the run" with no hint that its log lives only on the provider's dashboard."""
    outside = (("Workers Builds: site", "https://dash.cloudflare.com/b/1"),)
    text = fix_prompts.pr_prompt(failure(evidence="", url="u/7", outside_checks=outside))
    assert (
        "Failing outside GitHub Actions: `Workers Builds: site` (https://dash.cloudflare.com/b/1)"
        in text
    )
    assert "`gh run` and the gate's artifacts never hold its log" in text
    assert "Failing outside GitHub Actions" not in fix_prompts.pr_prompt(failure(evidence=""))
    blank = (("ci/legacy", ""),)
    assert "`ci/legacy` (no details URL)" in fix_prompts.pr_prompt(failure(outside_checks=blank))


def test_a_prompt_says_when_the_failed_job_never_started_a_step():
    """carameli PR Gate run 37363944090: "Failing: see the run" and "no artifact came
    down" gave its fixer no hint that the one red job had never been given a runner."""
    sig = ("Backend unit + integration (never started a step)",)
    text = fix_prompts.pr_prompt(failure(evidence="", url="u/412", signature=sig))
    assert "Backend unit + integration (never started a step)" in text
    assert "No job that failed ever started a step, so there is no log" in text
    assert "a runner was never acquired" in text
    assert "annotations at u/412" in text
    assert "No artifact came down" not in text


def test_a_prompt_says_when_the_failed_job_died_in_the_runners_own_setup():
    """social-scraper #90's `Tests / Initialize containers`: a fixer told only that no
    artifact came down is not told that no step of the workflow ever ran."""
    sig = ("Tests / Initialize containers",)
    text = fix_prompts.pr_prompt(failure(evidence="", url="u/90", signature=sig))
    assert "before any step of the workflow ran" in text
    assert "so this one failed twice; read its log at u/90" in text
    assert "No artifact came down" not in text


def test_the_resolver_leaves_the_merge_for_the_pass_to_commit():
    """The first resolver the pass sent used --no-verify on its merge commit and flagged
    it itself. Now it commits nothing: the pass concludes the merge with the hooks
    running, which is the same protection with no prompt sentence to forget."""
    text = fix_prompts.pr_prompt(failure(signature=(fix_plan.CONFLICT,)))
    assert "leave the merge uncommitted" in text and "hooks running" in text
    assert "--no-verify" not in text


def test_every_prompt_ends_at_the_ship_skill_or_the_blocked_file_and_never_at_a_push():
    """A fixer fixes and stops. Merging the base in, pushing, opening the PR and reading
    the gate are one command each, and the pass runs them; a session's turn spent on
    any of them is the expensive way to run a command. The PR prompt used to say "merge
    origin/main in ... push" and the resolver used to commit and push itself."""
    for text in every_prompt():
        assert "ship-intent.md" in text and "logs/fix-blocked.md" in text
        assert "the fix pass commits, pushes, opens or updates the PR" in text
        assert "git push" not in text and "Merge origin/main in, fix" not in text
        assert "bare git push" not in text


def test_the_upstream_prompt_sends_the_session_at_the_ledger_only_when_the_backlog_is_in_it():
    backlog = red_main(
        kind=fix_plan.LEDGER, workflow="harness ledger", signature=("agent-report devkit [a] x2",)
    )
    with_it = fix_prompts.upstream_prompt((backlog, failure()), "agent/fix")
    assert "devkit ledger -- 1 open group(s) on the harness-defect ledger" in with_it
    assert "harness_triage.py --resolve-like" in with_it
    assert ".claude/skills/triage-harness/SKILL.md" in with_it
    assert fix_prompts.LEDGER_STEPS in with_it
    without = fix_prompts.upstream_prompt((failure(),), "agent/fix")
    assert "resolve-like" not in without


def test_a_ledger_group_is_not_told_its_fix_is_in_devkit():
    """e0301529: a sweep sent at a scheduled-job-failed group was told the fix belongs
    here in devkit, once. The job was collectors.py firing social-scraper's scrape, and
    the cause was that project's export against a storage PC left off: the fix was
    social-scraper's. A ledger group names where the harness saw a failure, not where
    its cause is, so the sentence is the vendored failures' alone."""
    backlog = red_main(
        kind=fix_plan.LEDGER, workflow="harness ledger", signature=("scheduled-job-failed [a]",)
    )
    alone = fix_prompts.upstream_prompt((backlog,), "agent/fix")
    assert "belongs here in devkit" not in alone
    assert "find where the cause is before fixing" in alone
    assert "collectors.py fire" in fix_prompts.LEDGER_STEPS
    beside = fix_prompts.upstream_prompt((backlog, failure()), "agent/fix")
    assert "belongs here in devkit" in beside and "not in each consumer" in beside


def test_the_upstream_prompt_names_the_triage_log_at_the_path_it_is_placed():
    """ "in that directory's harness-triage.log" read as `logs/gate/`, which holds one
    directory per failure: both ledger sessions of the second supervised run opened the
    wrong path first. The log is placed under the failure's own evidence slot."""
    backlog = red_main(
        kind=fix_plan.LEDGER,
        workflow="harness ledger",
        signature=("agent-report devkit [a] x2",),
        # Built, not spelled: a `C:\` literal is one file name on the Linux gate.
        evidence=str(Path("ws") / ".worktrees" / "gate" / "devkit-ledger-main"),
    )
    text = fix_prompts.upstream_prompt((backlog, failure()), "agent/fix")
    assert "logs/gate/devkit-ledger-main/harness-triage.log" in text
    assert "that directory" not in text


def test_a_ledger_sweep_is_scoped_to_the_groups_it_was_sent_with():
    """0927-3 re-listed the ledger after its nine groups, took on one filed while it ran,
    and spent 18k output tokens and a 700-test run on it -- 14% of the round's largest
    session, for work the next pass would have sent a fresh session at anyway."""
    assert "filed after this session started" in fix_prompts.LEDGER_STEPS


def test_the_upstream_prompt_reads_each_failure_with_what_its_gate_said():
    """devkit's own red main beside a consumer's shared vendored failure: one session,
    and each named the way the record names it, with its own reason."""
    group = (red_main(signature=("tests/t.py::a",)), failure(number=412, url="u/412"))
    text = fix_prompts.upstream_prompt(group, "agent/fix")
    assert "devkit origin/main -- PR Gate workflow failing on origin/main: tests/t.py::a" in text
    assert "carameli #412 -- 1 check failing: scripts/hooks/tests/" in text
    assert "one directory per failure" in text and "devkit origin/main u/run" in text


def test_every_prompt_names_the_friction_channel_the_pass_files_from():
    """The engineering rule told sessions to report what the harness did to them, and
    the report went into a chat nothing read. Each line of `logs/friction.md` is filed
    on the harness-defect ledger instead, so every prompt has to say the file exists."""
    for text in every_prompt():
        assert "logs/friction.md" in text and "the pass files each for the devkit session" in text


def test_every_prompt_gives_the_spelling_that_files_a_line_settled_by_its_branch():
    """407df645, 6a3312bf, a8142f2a: a fixer that fixed its own friction left it open,
    and the next pass sent a second fixer at it. The spelling is what the pass matches."""
    spelling = "fixed on this branch"
    assert fix_reports.fixed_here(f"the evidence was rewritten; {spelling}")
    for text in every_prompt():
        assert spelling in text


def test_the_devkit_session_is_told_to_take_over_an_escalated_problem():
    """What replaced "needs a human": the devkit session fixes what failed the fixers and
    the problem itself, and names its branch so a resolution can be checked."""
    for kind in ("fixers-exhausted", "blind-evidence", "fixer-blocked"):
        assert kind in fix_prompts.LEDGER_STEPS
    assert "--pr BRANCH" in fix_prompts.LEDGER_STEPS
    assert "`" not in fix_prompts.LEDGER_STEPS and '"' not in fix_prompts.LEDGER_STEPS, (
        "it crosses a wt command line"
    )


def test_the_resolver_checks_every_file_for_a_conflict_marker():
    """A resolver grepped only `*.py` and left a marker in `.claude/rules/session-scope.md`;
    the commit stage refused it a pass later."""
    text = fix_prompts.pr_prompt(failure(signature=(fix_plan.CONFLICT,)))
    assert "git diff --check" in text and "not only the code" in text


def test_every_prompt_names_the_ratchets_and_forbids_a_question():
    for text in every_prompt():
        assert "structure_check.py" in text and "untested_symbols.py" in text
        # 0929-6 ran mypy on its scripts only, "the linter" being unnamed, and #467 went
        # red on the test file it added: a second fixer for one annotation.
        assert "python scripts/lint-all.py over every file you changed, the tests" in text
        # 2026-10-02: sports_betting's fixer handed --paths only its `*.py` files, and
        # dotenv-linter's finding in the `.env.example` it had staged went red in CI: a
        # second fixer for one pair of quotes. --changed leaves nothing to choose.
        assert "python scripts/lint-all.py --changed" in text and "*.py" not in text
        # afd00d21: "so no file type is left out" read as every type being linted, and a
        # fixer found its CLAUDE.md and workflow edits skipped. The scope is whole; the
        # linters are not, and the prompt says which half it promises.
        assert "no file type is left out" not in text
        assert "no changed file is left out of its scope" in text
        assert "names the changed files it has none for" in text
        # A resolver took main's wording in a rule, ran the two ratchets it was named,
        # and left #398 13 tokens over the hot-tier ceiling: a third session to fix it.
        assert "python scripts/hot-budget.py" in text
        assert "never ask a question" in text
        # A fixer ended on a question whose "(Recommended)" option was the answer.
        assert "the option you would recommend is the decision" in text
        # `STOP` once listed "a decision only a person has" as a blocker; a decision is
        # never one -- the sweep that stopped on one had its recommendation in hand.
        assert "never a decision, which is yours" in text and "a decision or" not in text
        # A missing .venv came back session after session, each fixing only its own tree.
        assert "Fix causes, not instances" in text and "the provisioner" in text
        # A rule file said it and three sessions still lost turns: the prompt says it too.
        assert "never a shell heredoc" in text
        # b935e421: a fixer moving a class to the end of a file reached for `cat >>`.
        assert "An append is an Edit" in text
        # 2fda8900: a .env edit meant a Read of its secrets, so a fixer used a regex.
        assert "python scripts/hooks/env-keys.py" in text
        # 79ce2440: a fixer found its nightly already green at the tip, changed nothing,
        # wrote no intent -- and the pass, seeing no outcome file, filed it as dead.
        assert "already fixed" in text and "with neither an intent nor" in text


def test_the_nothing_to_change_outcome_is_the_one_the_pass_sets_aside():
    """The prompt sends an already-fixed failure through the ship intent; that only holds
    if the reference says so and the pass reads an intent over a clean tree as done."""
    skill = " ".join((REPO_ROOT / ".claude/ship-intent.md").read_text("utf-8").split())
    assert "a failure already fixed where the tree was cut" in skill
    assert "ship-intent.md" in fix_prompts.FINISH
    assert fix_prompts.INTENT_FILE in fix_reports.OUTCOME_FILES
    fixer = " ".join((REPO_ROOT / ".claude/fixer.md").read_text("utf-8").split())
    assert "already fixed" in fixer and "the ship intent" in fixer


def test_a_red_gate_prompt_names_the_readable_failures_and_that_the_gate_is_linux(tmp_path):
    """Two sweeps hand-parsed junit XML, and one shipped a Linux-only fix it could not
    check here and said nothing about it."""
    (tmp_path / "failures.txt").write_text("FAILED x\n", encoding="utf-8")
    with_evidence = fix_prompts.pr_prompt(failure(evidence=str(tmp_path)))
    assert "failures.txt" in with_evidence and "runs on Linux" in with_evidence
    assert "runs on Linux" in fix_prompts.pr_prompt(failure(evidence=""))
    # b1e6d3da: the red job was tvshell's E2E, on Windows, whose tier run-tests.py leaves out.
    assert "except a job whose runs-on" in with_evidence
    assert "python scripts/e2e.py --ci" in with_evidence
    assert ".venv interpreter" in fix_prompts.FINISH
    # db3e57f7: the interpreter was named for the tests only, so a fixer ran roguelike's
    # lint-all.py under the PATH python, which skipped ruff and mypy and said clean.
    head = fix_prompts.FINISH.split("python scripts/lint-all.py")[0]
    assert ".venv interpreter, not the python on PATH" in head and "the linter" in head
    assert "--pr" in fix_prompts.LEDGER_STEPS and "any repository" in fix_prompts.LEDGER_STEPS


def test_a_friction_line_quotes_what_the_session_saw():
    """2e747f02: e3d8cb27's line said the triage log printed #629 as unrelated, a word no
    harness text uses, and the fixer sent at it spent turns in the previous transcript
    finding what the session had actually been shown. A line is filed verbatim, so the
    words the harness printed are the only evidence a paraphrase cannot lose."""
    for text in every_prompt():
        assert "quote the harness words you saw, not your paraphrase" in text
    skill = " ".join((REPO_ROOT / ".claude/ship-intent.md").read_text("utf-8").split())
    assert "quoting the harness words you saw, not your paraphrase" in skill


def test_who_made_a_reused_tree_reaches_every_pr_shape():
    """df43b14e: a fixer in an operator's elevated tree spent its turns working out whose
    it was; `fix_trees.provenance` says, and every shape a reused tree gets carries it."""
    made = " This tree was not cut for you: someone made it."
    shapes = (
        failure(),
        failure(signature=(fix_plan.CONFLICT,)),
        failure(kind=fix_plan.COMMIT, number=0, signature=("commit refused",)),
    )
    for red in shapes:
        assert made in fix_prompts.pr_prompt(red, fix_prompts.TreeNotes(made=made))
        assert "not cut for you" not in fix_prompts.pr_prompt(red)


def test_every_prompt_names_the_runner_that_adds_the_contract_tests():
    """54bb72df: #467's fixer ran the tests its files named and missed the one that
    reads every module; a second fixer was sent for it."""
    run_tests = load_script("scripts/run-tests.py")
    assert "tests/test_scheduled_jobs.py" in run_tests.CONTRACT_TESTS
    for text in every_prompt():
        assert "python scripts/run-tests.py with no arguments" in text
        assert "the contract tests that read every module" in text


def test_every_prompt_says_a_runner_that_runs_the_suite_bare_is_given_files():
    """27a0245d: carameli's own run-tests.py runs the whole suite in its app container
    when bare, so the runner sentence was true of devkit only; its fixer, told nothing
    else, ran all 2,331 vendored hook tests where one file was asked for."""
    for text in every_prompt():
        assert "where its --help says so" in text
        assert "given the test files for what you changed" in text
        assert "a whole test directory is the gate's to run" in text


def test_only_a_runner_with_no_targeted_mode_runs_the_suite_bare(tmp_path):
    assert not fix_prompts.runs_suite_bare(tmp_path), "no runner is not one"
    runner = tmp_path / fix_prompts.RUNNER
    runner.parent.mkdir(parents=True)
    runner.write_text('subprocess.run(["docker", "compose", "exec"])\n', encoding="utf-8")
    assert fix_prompts.runs_suite_bare(tmp_path)
    runner.write_bytes(b"\xff\xfe\x00bad")
    assert fix_prompts.runs_suite_bare(tmp_path), "one that cannot be read counts as the suite"
    assert not fix_prompts.runs_suite_bare(REPO_ROOT)


def test_a_tree_whose_runner_runs_the_suite_bare_is_told_so_as_a_fact():
    """028caaaf, recurring after 27a0245d's conditional: carameli's fixer ran --help and
    the bare runner in one call, reading "where its --help says so" as "run it". In such
    a tree the sentence is a fact with no condition left to check; elsewhere it stands."""
    for text in every_prompt():
        told = fix_prompts.for_runner(text, suite_bare=True)
        assert "with no arguments picks the tests" not in told
        assert "where its --help says so" not in told
        assert "runs the whole suite, so never run it bare" in told
        assert "the contract tests that read every module" in told
        # b8b42ded: the runner's --help listed no test paths, so the call is spelled.
        assert "as its arguments, python scripts/run-tests.py tests/test_a.py" in told
        assert told.endswith(fix_prompts.STOP)
        assert fix_prompts.for_runner(text, suite_bare=False) == text
    assert fix_prompts.RUNNER_SENTENCE in fix_prompts.FINISH


def test_a_tree_without_the_hot_budget_script_is_not_told_to_run_it(tmp_path):
    """954a0ee5: a tvshell fixer ran it, "where the tree has it" notwithstanding."""
    for text in every_prompt():
        told = fix_prompts.for_ratchets(text, tmp_path)
        assert "hot-budget" not in told
        assert "scripts/hooks/untested_symbols.py -- in every tree you changed" in told
    held = tmp_path / fix_prompts.HOT_BUDGET
    held.parent.mkdir()
    held.write_text("x", encoding="utf-8")
    for text in every_prompt():
        assert fix_prompts.for_ratchets(text, tmp_path) == text


def test_every_prompt_names_the_old_ship_reference_where_only_that_exists(tmp_path):
    """b9dc71cd: a project behind the release that replaced the skill has only the skill."""
    old = tmp_path / fix_prompts.OLD_SHIP_DOC
    for text in every_prompt():
        assert fix_prompts.for_ship_doc(text, tmp_path) == text
    old.parent.mkdir(parents=True)
    old.write_text("x", encoding="utf-8")
    for text in every_prompt():
        told = fix_prompts.for_ship_doc(text, tmp_path)
        assert fix_prompts.OLD_SHIP_DOC in told
        assert fix_prompts.SHIP_INTENT_DOC not in told


def test_the_finish_says_a_long_check_is_waited_for_by_ending_the_turn():
    """fbf4aebc: a fixer held its turn in an until loop on its own test run, told in the
    same prompt that ending with no intent reads as dying."""
    text = fix_prompts.pr_prompt(failure())
    assert fix_prompts.WAIT_SENTENCE in text
    assert "run_in_background" in text and "end your turn" in text
    assert not set("\"'`") & set(fix_prompts.WAIT_SENTENCE), "it crosses a wt command line"


def test_the_wait_sentence_rules_out_one_sleep_before_a_look():
    """f477f78b: told never to wait in a sleep or until loop, a fixer slept 45 s once, in no
    loop, before reading its own image build's output, 107 s ahead of that build's notice."""
    assert "until loop" in fix_prompts.WAIT_SENTENCE
    assert "not even one sleep before a look at its output" in fix_prompts.WAIT_SENTENCE


def test_a_prompt_names_the_log_that_came_down_when_no_junit_report_failed(tmp_path):
    """8f622cc6: devkit's suite reports only in `test-failures.log`, and a fixer told to
    read `failures.txt` first went looking for a file nothing had written."""
    (tmp_path / "test-failures").mkdir()
    (tmp_path / "test-failures" / "test-failures.log").write_text("FAILED", encoding="utf-8")
    text = fix_prompts.pr_prompt(failure(evidence=str(tmp_path)))
    assert "test-failures/test-failures.log there first" in text
    assert "failures.txt (" not in text


def test_the_skill_the_ledger_sweep_follows_never_sends_it_to_the_user():
    """`LEDGER_STEPS` sends the devkit session to this skill, which told it to ask the user
    about "a fix needing a decision only the user can make" -- and it did, with nobody
    there. It now says to decide, and why. On 2026-09-26 a dispatched session followed the
    skill's "Ask it, get the answer, fix it" into an `AskUserQuestion` nobody answered,
    while the prompt that sent it said never to ask."""
    skill = (REPO_ROOT / ".claude" / "skills" / "triage-harness" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "triage-harness/SKILL.md" in fix_prompts.LEDGER_STEPS
    assert "never ask a question" in fix_prompts.upstream_prompt((failure(),), "a/b")
    assert "Decide everything, and never ask" in skill
    assert "Ask it, get the answer" not in skill and "stay the user's call" not in skill
    assert "Fix the cause, never the instance" in skill and "RECURRED" in skill


def test_the_devkit_session_cuts_sibling_trees_with_the_verb_that_marks_them():
    """Told to copy the mark by hand, a sweep did not; the verb now does it
    (`fix_reports.inherit_origin`), so the prompt names the verb, not the chore."""
    steps = fix_prompts.LEDGER_STEPS
    assert "scripts/agent-worktree.py new" in steps and "merges once green" in steps
    assert "gets a copy" not in steps


def test_every_fixer_is_told_to_read_in_parts_and_run_tests_twice():
    """Ledger fixers averaged 45 turns at up to 240k of context: whole reads of 95-320 KB
    modules and up to 66 test runs a session, each kept in every later turn."""
    finish = fix_prompts.FINISH
    for sentence in (fix_prompts.READ_SENTENCE, fix_prompts.TEST_RUNS_SENTENCE):
        assert sentence in finish
        assert not any(q in sentence for q in "\"'`"), "the prompt crosses a wt command line"
    assert "offset and limit" in fix_prompts.READ_SENTENCE
    assert "once before you change anything and once after" in fix_prompts.TEST_RUNS_SENTENCE


def test_every_fixer_is_told_how_the_failing_run_takes_seconds():
    """6769612a: a fixer's failing-first run of one 2 s test file brought the contract tests
    along, over a minute of them, so it moved to the background and the fixer slept on it."""
    said = fix_prompts.TEST_RUNS_SENTENCE
    assert "python scripts/run-tests.py --only" in said
    assert "where its --help lists it" in said, "an older project's runner has no --only"
