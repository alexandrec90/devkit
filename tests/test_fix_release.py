"""`scripts/fix_release.py`: the fix pass's adoptions and the release it starts.

Every `gh`, `git` and spawn is replaced; the pipeline's own predicate is tested in
`test_release_pipeline.py`, and what is here is when the pass acts on it.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import fix_release
import project_registry

log_wrap = load_script("scripts/log-wrap.py")

NOW = _dt.datetime(2026, 9, 26, 1, 0, tzinfo=_dt.UTC)
OWED = [".claude/rules/session-scope.md", "scripts/sync-devkit.py"]


def gh_returning(rows):
    return lambda _d: lambda *a: subprocess.CompletedProcess(a, 0, stdout=json.dumps(rows))


def test_the_release_predicates_modules_are_loaded_with_this_one():
    """Loaded late, after the checkout moved, they were new files over old modules."""
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import fix_release; "
            "sys.exit('_upgrade_project' not in sys.modules)",
            str(REPO_ROOT / "scripts"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


# --- adoptions ----------------------------------------------------------------------------


def test_pending_adoptions_names_the_consumers_still_adopting(monkeypatch, tmp_path):
    for name in ("devkit", "carameli", "roguelike"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(
        fix_release.adoption_prs,
        "open_adoption_pr",
        lambda d, tag: "#1 u" if d.name == "roguelike" else "",
    )
    assert fix_release.pending_adoptions(
        tmp_path, ["devkit", "carameli", "roguelike"], "v0.11.22"
    ) == ["roguelike"]
    assert fix_release.pending_adoptions(tmp_path, ["carameli"], "") == []


def test_green_adoptions_are_merged_through_the_reconcile_merge(monkeypatch, tmp_path):
    (tmp_path / "carameli").mkdir()
    rows = [
        {
            "number": 5,
            "headRefName": "agent/auto/devkit-upgrade-v0-11-22-0919",
            "labels": [{"name": "automerge"}],
            "statusCheckRollup": [{"conclusion": "SUCCESS"}],
            "mergeable": "MERGEABLE",
        }
    ]
    monkeypatch.setattr(fix_release.sweep, "gh_for", gh_returning(rows))
    merged = []
    monkeypatch.setattr(
        fix_release.worktree,
        "merge_pr",
        lambda gh, n: merged.append(n) or (True, f"merged PR #{n}"),
    )
    lines = fix_release.merge_green_adoptions(tmp_path, ["devkit", "carameli"])
    assert merged == [5] and lines == ["carameli #5 -- merged PR #5"]


def test_a_green_action_bump_is_merged_by_the_pass_in_devkit_too(monkeypatch, tmp_path):
    """photolab #37: CI's token is refused any merge that edits a workflow file."""
    for name in ("devkit", "photolab"):
        (tmp_path / name).mkdir()
    green = [{"conclusion": "SUCCESS"}]
    rows = [
        {
            "number": 37,
            "headRefName": "dependabot/github_actions/actions/setup-node-7",
            "labels": [{"name": "automerge"}],
            "statusCheckRollup": green,
        },
        {
            "number": 38,
            "headRefName": "dependabot/github_actions/actions/checkout-6",
            "labels": [{"name": "automerge"}, {"name": "hold"}],
            "statusCheckRollup": green,
        },
        {
            "number": 39,
            "headRefName": "agent/auto/devkit-upgrade-v0-11-22-0919",
            "labels": [{"name": "automerge"}],
            "statusCheckRollup": green,
        },
    ]
    monkeypatch.setattr(fix_release.sweep, "gh_for", gh_returning(rows))
    merged = []
    monkeypatch.setattr(
        fix_release.worktree,
        "merge_pr",
        lambda gh, n: merged.append(n) or (True, f"merged PR #{n}"),
    )
    monkeypatch.setattr(fix_release, "release_skew_holds", lambda *a: [])
    lines = fix_release.merge_green_adoptions(tmp_path, ["devkit", "photolab"])
    assert merged == [37, 39, 37], "devkit merges its bump, never an adoption of itself"
    assert lines[0] == "devkit #37 -- merged PR #37"


def test_a_merge_github_failed_on_its_own_side_is_deferred_and_a_refusal_is_not():
    """a0e74427: filed as a defect, and merged by the very next pass."""
    said = "GraphQL: Something went wrong while executing your query on 2026-11-25T16:00:16Z."
    assert "FAILED" not in fix_release.merge_line(False, said)
    assert "deferred" in fix_release.merge_line(False, said)
    assert fix_release.merge_line(False, "merge conflict") == "FAILED: merge conflict"
    assert fix_release.merge_line(True, "merged PR #5") == "merged PR #5"


# --- skew holds ---------------------------------------------------------------------------

OLD_SCHEMA = {"delivery": frozenset({"flow"})}
NEW_SCHEMA = {"delivery": frozenset({"flow", "e2e"})}


def skew_row(number=9, labels=("hold", "devkit-skew", "merge-now"), keys=("[delivery] e2e",)):
    body = fix_release.land_check.with_skew_line("Why.", list(keys))
    return {"number": number, "labels": [{"name": n} for n in labels], "body": body}


def test_a_skew_hold_is_released_once_the_adopted_schema_knows_its_keys():
    rows = [skew_row()]
    assert fix_release.skew_releases(rows, OLD_SCHEMA) == []
    assert fix_release.skew_releases(rows, NEW_SCHEMA) == rows


def test_a_persons_hold_and_a_body_naming_nothing_are_never_released():
    persons = skew_row(labels=("hold", "merge-now"))
    unnamed = {**skew_row(), "body": "Why."}
    assert fix_release.skew_releases([persons, unnamed, "junk"], NEW_SCHEMA) == []


def test_unhold_takes_the_hold_off_and_fires_the_routing_label_again():
    assert fix_release.unhold_steps(skew_row()) == [
        ("--remove-label", "hold,devkit-skew,merge-now"),
        ("--add-label", "merge-now"),
    ]
    gated = skew_row(labels=("hold", "devkit-skew", "automerge"))
    assert fix_release.unhold_steps(gated)[1] == ("--add-label", "automerge")
    bare = skew_row(labels=("hold", "devkit-skew"))
    assert fix_release.unhold_steps(bare) == [
        ("--remove-label", "hold,devkit-skew"),
        ("--add-label", "merge-now"),
    ]


def test_release_skew_holds_edits_the_labels_and_says_so(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(fix_release, "default_branch_schema", lambda _d: NEW_SCHEMA)

    def gh(*a):
        calls.append(a)
        return subprocess.CompletedProcess(a, 0, stdout="")

    lines = fix_release.release_skew_holds("roguelike", tmp_path, [skew_row()], gh)
    assert lines == ["roguelike #9 skew hold -- released, its devkit knows the keys"]
    assert calls[-1] == ("pr", "edit", "9", "--add-label", "merge-now")


def test_label_names_and_routing_label_read_either_label_shape():
    assert fix_release.label_names({"labels": [{"name": "hold"}, "automerge", {}]}) == [
        "hold",
        "automerge",
        "",
    ]
    assert fix_release.label_names({}) == []
    assert fix_release.routing_label({"labels": ["hold", "automerge"]}) == "automerge"
    assert fix_release.routing_label({"labels": ["hold"]}) == "merge-now"


def fake_git(shown: subprocess.CompletedProcess):
    def git(*args):
        return shown if args[0] == "show" else subprocess.CompletedProcess(args, 0, "", "")

    return lambda _d: git


SCHEMA_SOURCE = (
    "from dataclasses import dataclass\n\n\n"
    "@dataclass(frozen=True)\nclass DeliveryConfig:\n    flow: str = 'direct'\n    e2e: str = ''\n"
)


@pytest.mark.parametrize(
    ("shown", "expected"),
    [
        (subprocess.CompletedProcess([], 0, SCHEMA_SOURCE, ""), frozenset({"flow", "e2e"})),
        (subprocess.CompletedProcess([], 128, "", "no such path"), None),
        (subprocess.CompletedProcess([], 0, "raise RuntimeError('no')\n", ""), None),
        (subprocess.CompletedProcess([], 0, "def broken(:\n", ""), None),
    ],
)
def test_default_branch_schema_reads_the_vendored_copy_or_none(
    monkeypatch, tmp_path, shown, expected
):
    monkeypatch.setattr(fix_release.sweep, "git_for", fake_git(shown))
    schema = fix_release.default_branch_schema(tmp_path)
    assert (schema if schema is None else schema["delivery"]) == expected


def test_release_skew_holds_asks_nothing_when_no_pr_is_skew_held(monkeypatch, tmp_path):
    def unasked(_d):
        raise AssertionError("no schema read with no skew-held PR")

    monkeypatch.setattr(fix_release, "default_branch_schema", unasked)
    assert fix_release.release_skew_holds("p", tmp_path, [{"number": 1, "labels": []}], None) == []


# --- when a release starts ----------------------------------------------------------------


def test_nothing_owed_is_no_refusal_and_no_line():
    assert fix_release.release_refusal([], "v0.11.25", True, 0, None, NOW) == ""


def test_an_owed_release_on_a_green_main_with_nothing_in_flight_goes():
    assert fix_release.release_refusal(OWED, "v0.11.25", True, 0, None, NOW) == ""


def test_no_tag_is_never_a_first_release_by_the_pass():
    """`release_needed` has nothing to diff against, and a first release is a person's
    call -- a tag list git refused to read once planned v0.1.0 over v0.9.1."""
    why = fix_release.release_refusal(OWED, "", True, 0, None, NOW)
    assert "no release tag" in why


@pytest.mark.parametrize("green", [False, None, "running"])
def test_a_main_that_is_not_green_holds_the_release(green):
    why = fix_release.release_refusal(OWED, "v0.11.25", green, 0, None, NOW)
    assert "2 change(s) v0.11.25 cannot deliver" in why and "not green" in why


def _red(project="devkit", kind="branch", *tests):
    names = tests or (f"tests/test_new_project.py::{fix_release.fix_plan.RELEASE_TEST}",)
    return fix_release.fix_plan.Failure(kind, project, 0, "main", "u", signature=names)


def test_a_main_red_on_the_release_test_alone_reads_green_to_the_release():
    """c6c538d9 / devkit #763: the bump merged, the tag did not land, and only the tag
    clears that red -- a release held for a green main was held for good."""
    verdict = fix_release.release_verdict(False, [_red()])
    assert verdict is True
    assert fix_release.release_refusal(OWED, "v0.11.25", verdict, 0, None, NOW) == ""


@pytest.mark.parametrize(
    "failures",
    [
        [],
        [_red("devkit", "branch", "tests/test_x.py::test_y")],
        [
            _red(
                "devkit",
                "branch",
                "tests/test_x.py::test_y",
                f"tests/test_new_project.py::{fix_release.fix_plan.RELEASE_TEST}",
            )
        ],
        [_red("carameli")],
        [_red("devkit", "nightly")],
    ],
)
def test_any_other_red_still_holds_the_release(failures):
    """Another failing test on main, a consumer's branch, or a nightly is not the
    release's own red: the pipeline would stop on it, so the hold stands."""
    assert fix_release.release_verdict(False, failures) is False


@pytest.mark.parametrize("green", [True, None, "running"])
def test_a_verdict_that_is_not_red_is_passed_through(green):
    assert fix_release.release_verdict(green, [_red()]) == green


def test_a_release_pr_already_up_is_a_release_in_flight():
    why = fix_release.release_refusal(OWED, "v0.11.25", True, 401, None, NOW)
    assert "#401" in why


def test_a_recent_start_waits_out_the_cooldown_and_an_old_one_does_not():
    recent = NOW - fix_release.STARTED_COOLDOWN + _dt.timedelta(minutes=1)
    stale = NOW - fix_release.STARTED_COOLDOWN - _dt.timedelta(minutes=1)
    assert "started one at" in fix_release.release_refusal(OWED, "v0.11.25", True, 0, recent, NOW)
    assert fix_release.release_refusal(OWED, "v0.11.25", True, 0, stale, NOW) == ""


def test_the_release_pr_is_found_by_its_branch_namespace(monkeypatch, tmp_path):
    rows = [
        {"number": 7, "headRefName": "agent/x-0926"},
        {"number": 9, "headRefName": "release/v0.11.26", "createdAt": "2026-09-26T00:50:00Z"},
    ]
    monkeypatch.setattr(fix_release.sweep, "gh_for", gh_returning(rows))
    assert fix_release.release_pr_in_flight(tmp_path, NOW) == 9
    monkeypatch.setattr(fix_release.sweep, "gh_for", gh_returning(rows[:1]))
    assert fix_release.release_pr_in_flight(tmp_path, NOW) == 0


OLD_RELEASE_PR = [
    {"number": 1175, "headRefName": "release/v0.11.148", "createdAt": "2026-09-25T19:00:00Z"}
]


def test_a_release_pr_whose_run_died_is_not_in_flight(monkeypatch, tmp_path):
    """c7bfb3c9: #1175 sat open three hours after its pipeline died, and every pass
    refused to start the run that resumes it, as "already in flight"."""
    monkeypatch.setattr(fix_release.sweep, "gh_for", gh_returning(OLD_RELEASE_PR))
    asked = []
    monkeypatch.setattr(
        fix_release, "release_run_alive", lambda d, v, now: asked.append(v) or False
    )
    assert fix_release.release_pr_in_flight(tmp_path, NOW) == 0
    assert asked == ["v0.11.148"]
    assert fix_release.release_refusal(OWED, "v0.11.147", True, 0, None, NOW) == ""


def test_an_old_release_pr_with_a_live_run_is_in_flight(monkeypatch, tmp_path):
    monkeypatch.setattr(fix_release.sweep, "gh_for", gh_returning(OLD_RELEASE_PR))
    monkeypatch.setattr(fix_release, "release_run_alive", lambda d, v, now: True)
    assert fix_release.release_pr_in_flight(tmp_path, NOW) == 1175


def test_a_release_pr_younger_than_a_run_is_in_flight_without_a_claim(monkeypatch, tmp_path):
    """A run that could not claim its version cuts it unclaimed, so a young PR is held."""
    young = [dict(OLD_RELEASE_PR[0], createdAt="2026-09-26T00:30:00Z")]
    monkeypatch.setattr(fix_release.sweep, "gh_for", gh_returning(young))
    monkeypatch.setattr(fix_release, "release_run_alive", lambda d, v, now: False)
    assert fix_release.release_pr_in_flight(tmp_path, NOW) == 1175


def test_an_unreadable_pr_age_reads_as_young():
    assert fix_release.opened_within_run("", NOW)
    assert fix_release.opened_within_run("not a date", NOW)
    assert not fix_release.opened_within_run("2026-09-25T19:00:00Z", NOW)


def _claim(subject: str, age: _dt.timedelta):
    at = (NOW - age).timestamp()
    return fix_release.job_claims.Ref("refs/devkit/claim/release-v0.11.148", "abc", at, subject)


def test_a_claim_is_live_only_unfinished_and_inside_its_ttl():
    ttl = fix_release.job_claims.ttl_of(fix_release.job_claims.RELEASE)
    minute = _dt.timedelta(minutes=1)
    assert fix_release.claim_live(_claim("claim release by pc-a", minute), NOW)
    assert not fix_release.claim_live(_claim("claim release by pc-a", ttl + minute), NOW)
    assert not fix_release.claim_live(_claim("finished release by pc-a", minute), NOW)
    assert not fix_release.claim_live(None, NOW)


def _claims_on_origin(monkeypatch, there, held=None):
    monkeypatch.setattr(fix_release.sweep, "git_for", lambda _d: object())
    monkeypatch.setattr(fix_release.job_claims, "on_server", lambda git, ref: there)
    monkeypatch.setattr(fix_release.job_claims, "holder", lambda git, ref: held)


def test_the_run_is_read_off_its_version_claim_on_origin(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(fix_release.sweep, "git_for", lambda _d: object())
    monkeypatch.setattr(
        fix_release.job_claims, "on_server", lambda git, ref: seen.append(ref) or ""
    )
    assert not fix_release.release_run_alive(tmp_path, "v0.11.148", NOW)
    assert seen == ["refs/devkit/claim/release-v0.11.148"]


def test_a_held_claim_is_judged_and_an_unsure_origin_reads_as_alive(monkeypatch, tmp_path):
    live = _claim("claim release by pc-a", _dt.timedelta(minutes=5))
    _claims_on_origin(monkeypatch, "abc", live)
    assert fix_release.release_run_alive(tmp_path, "v0.11.148", NOW)
    _claims_on_origin(monkeypatch, "abc", _claim("claim release by pc-a", _dt.timedelta(hours=3)))
    assert not fix_release.release_run_alive(tmp_path, "v0.11.148", NOW)
    _claims_on_origin(monkeypatch, None)
    assert fix_release.release_run_alive(tmp_path, "v0.11.148", NOW)
    _claims_on_origin(monkeypatch, "abc", None)
    assert fix_release.release_run_alive(tmp_path, "v0.11.148", NOW)


def test_an_unreadable_pr_list_starts_no_release(monkeypatch, tmp_path):
    """d428e8a4: a `gh` that could not list PRs read as none in flight, so the pass
    started a release over #1114, open for seven hours, and its push was refused."""
    monkeypatch.setattr(
        fix_release.sweep,
        "gh_for",
        lambda _d: lambda *a: subprocess.CompletedProcess(a, 1, stdout="", stderr="auth"),
    )
    assert fix_release.release_pr_in_flight(tmp_path) == fix_release.UNKNOWN_IN_FLIGHT
    why = fix_release.release_refusal(
        OWED, "v0.11.25", True, fix_release.UNKNOWN_IN_FLIGHT, None, NOW
    )
    assert "could not list" in why


def test_the_start_stamp_is_the_cooldown_clock(tmp_path):
    assert fix_release.last_started(tmp_path) is None
    stamp = tmp_path / fix_release.STARTED
    stamp.parent.mkdir(parents=True)
    stamp.write_text("", encoding="utf-8")
    moment = NOW.timestamp()
    os.utime(stamp, (moment, moment))
    assert fix_release.last_started(tmp_path) == NOW


# --- the start ----------------------------------------------------------------------------


def test_the_start_is_the_nightly_command_under_the_passs_own_label(tmp_path):
    argv = fix_release.release_argv(tmp_path, tmp_path, "python.exe")
    wrapper = argv.index(str(tmp_path / "scripts" / "log-wrap.py"))
    assert argv[wrapper + 1 : wrapper + 4] == ["--always", fix_release.LABEL, "--"]
    pipeline = argv.index(str(tmp_path / "scripts" / "release-pipeline.py"))
    assert argv[pipeline + 1 :] == [
        *fix_release.release_schedule.PIPELINE_ARGS,
        "--root",
        str(tmp_path),
    ]
    assert fix_release.LABEL != fix_release.release_schedule.LABEL, (
        "the nightly run's record is the one a start must not overwrite"
    )


def test_the_record_path_is_the_one_log_wrap_writes_for_the_label():
    assert fix_release.RECORD == Path("logs") / f"{log_wrap.slug(fix_release.LABEL)}.log"


def test_a_start_spawns_detached_and_stamps(monkeypatch, tmp_path):
    spawned = []
    monkeypatch.setattr(
        fix_release.subprocess, "Popen", lambda argv, **kw: spawned.append((argv, kw))
    )
    assert fix_release.start_release(tmp_path, tmp_path / "ws") == ""
    (_argv, kw) = spawned[0]
    assert kw["cwd"] == str(tmp_path)
    assert kw["stdin"] is subprocess.DEVNULL and kw["stdout"] is subprocess.DEVNULL
    assert kw["creationflags"] == fix_release.sweep.NO_WINDOW | fix_release.NEW_GROUP
    assert fix_release.last_started(tmp_path) is not None


def test_a_start_that_could_not_spawn_says_why_and_leaves_no_stamp(monkeypatch, tmp_path):
    def refuse(argv, **kw):
        raise OSError("no such interpreter")

    monkeypatch.setattr(fix_release.subprocess, "Popen", refuse)
    assert fix_release.start_release(tmp_path, tmp_path / "ws") == "no such interpreter"
    assert fix_release.last_started(tmp_path) is None


# --- the step -----------------------------------------------------------------------------


@pytest.fixture
def devkit(tmp_path, monkeypatch):
    """A projects root holding a devkit checkout, with git, gh and the spawn replaced."""
    (tmp_path / "devkit").mkdir()
    table = {"owed": list(OWED), "in_flight": 0, "started": [], "base": "origin/green"}
    monkeypatch.setattr(
        fix_release.sweep,
        "git_for",
        lambda _d: lambda *a: subprocess.CompletedProcess(a, 0, stdout=""),
    )
    monkeypatch.setattr(fix_release.release_pipeline, "release_base", lambda d: table["base"])
    monkeypatch.setattr(
        fix_release.release_pipeline,
        "release_needed",
        lambda d, tag, base="": table["owed"] if base == table["base"] else [],
    )
    monkeypatch.setattr(fix_release, "release_pr_in_flight", lambda d, now=None: table["in_flight"])
    table["tag_run"] = 0
    monkeypatch.setattr(
        fix_release.release_pipeline, "tag_run_in_flight", lambda d: table["tag_run"]
    )
    monkeypatch.setattr(
        fix_release,
        "start_release",
        lambda d, root: table["started"].append((d, root)) or "",
    )
    table["root"] = tmp_path
    table["wait"] = ""
    monkeypatch.setattr(
        fix_release.release_pipeline, "not_due", lambda d, tag, base, now: table["wait"]
    )
    return table


def test_an_owed_release_waits_for_the_week_and_says_until_when(devkit):
    devkit["wait"] = "releases are weekly; the next is due 2027-01-04 02:00 UTC"
    line = fix_release.cut_release(devkit["root"], "v0.11.25", True, True, NOW)
    assert line.startswith("not started -- 2 change(s) wait") and "2027-01-04" in line
    assert devkit["started"] == []


def test_the_step_starts_an_owed_release_when_dispatching(devkit):
    line = fix_release.cut_release(devkit["root"], "v0.11.25", True, True, NOW)
    assert line.startswith("started -- 2 change(s) v0.11.25 cannot deliver")
    assert fix_release.RECORD.as_posix() in line
    assert devkit["started"] == [(devkit["root"] / "devkit", devkit["root"])]


def test_a_red_main_does_not_hold_a_release_cut_from_green(devkit):
    """2026-11-26: main stayed red for over an hour as merges each added a red, and the
    release five projects waited on waited with them. `green` passed its gate."""
    line = fix_release.cut_release(devkit["root"], "v0.11.25", False, True, NOW)
    assert line.startswith("started -- ") and "from origin/green" in line
    devkit["base"] = "origin/main"
    line = fix_release.cut_release(devkit["root"], "v0.11.25", False, True, NOW)
    assert line.startswith("not started -- ") and "not green" in line, "no green: main's tip"


@pytest.mark.parametrize("green", [False, None, "running"])
def test_a_main_that_is_not_green_holds_only_a_release_cut_from_main(green):
    from_green = fix_release.base_verdict(green, "origin/green")
    assert from_green is True
    assert fix_release.release_refusal(OWED, "v0.11.25", from_green, 0, None, NOW) == ""
    assert "#401" in fix_release.release_refusal(OWED, "v0.11.25", from_green, 401, None, NOW)
    assert fix_release.base_verdict(green, "origin/main") == green


def test_the_step_only_says_it_would_when_planning(devkit):
    line = fix_release.cut_release(devkit["root"], "v0.11.25", True, False, NOW)
    assert line.startswith("would start -- ")
    assert devkit["started"] == []


def test_the_step_says_nothing_when_nothing_is_owed(devkit):
    devkit["owed"] = []
    assert fix_release.cut_release(devkit["root"], "v0.11.25", True, True, NOW) == ""
    assert devkit["started"] == []


def test_the_step_names_its_refusal_and_starts_nothing(devkit):
    devkit["in_flight"] = 401
    line = fix_release.cut_release(devkit["root"], "v0.11.25", True, True, NOW)
    assert line.startswith("not started -- ") and "#401" in line
    assert devkit["started"] == []


def test_a_tag_being_cut_is_a_release_in_flight(devkit):
    """Between the PR merging and the tag landing there is no PR to see."""
    devkit["tag_run"] = 77
    assert fix_release.tag_in_flight(devkit["root"] / "devkit") == 77
    line = fix_release.cut_release(devkit["root"], "v0.11.25", True, True, NOW)
    assert line.startswith("not started -- ") and "run 77 is cutting a tag" in line
    assert devkit["started"] == []


@pytest.fixture
def behind(devkit, monkeypatch):
    """Nothing owed, the tag hours old, and one project still pinning the last release."""
    devkit["owed"] = []
    monkeypatch.setattr(
        project_registry, "all_projects", lambda *_a, **_k: ["devkit", "radio", "carameli"]
    )
    root = devkit["root"]
    pins = {"radio": "v0.11.24", "carameli": "v0.11.25"}
    for name in pins:
        (root / name).mkdir()

    def git_for(checkout):
        def git(*args):
            out = ""
            if args[0] == "log":
                out = str(int((NOW - _dt.timedelta(hours=3)).timestamp()))
            elif args[0] == "show":
                out = f"jobs:\n        ref: {pins[checkout.name]}\n"
            return subprocess.CompletedProcess(args, 0, stdout=out)

        return git

    monkeypatch.setattr(fix_release.sweep, "git_for", git_for)
    devkit["adopting"] = ""
    monkeypatch.setattr(
        fix_release.adoption_prs, "open_adoption_pr", lambda _p, _tag: devkit["adopting"]
    )
    devkit["spawned"] = []

    def popen(argv, **_kwargs):
        devkit["spawned"].append(argv)

    monkeypatch.setattr(fix_release.subprocess, "Popen", popen)
    return devkit


def test_a_release_a_project_never_got_a_pr_for_is_adopted_again(behind):
    """2026-11-25: GitHub answered 500 to six adoptions, and the 03:00 job was next."""
    root = behind["root"]
    assert fix_release.unadopted(root, ["devkit", "radio", "carameli"], "v0.11.25") == ["radio"]
    line = fix_release.cut_release(behind["root"], "v0.11.25", True, True, NOW)
    assert line.startswith("opening the adoptions -- v0.11.25 has no adoption PR in radio")
    [argv] = behind["spawned"]
    assert argv[-3:] == [str(root / "devkit" / "scripts" / "upgrade-project.py"), "--all", "--yes"]
    assert argv == fix_release.adopt_argv(root / "devkit", argv[0])
    stamped = fix_release.last_started(root / "devkit", fix_release.ADOPT_STARTED)
    assert stamped is not None
    soon = stamped + _dt.timedelta(hours=1)
    assert fix_release.retry_adoptions(behind["root"], "v0.11.25", True, soon) == ""
    assert len(behind["spawned"]) == 1, "asked again only after the cooldown"


def test_a_waiting_release_still_sees_to_the_last_ones_adoptions(behind):
    behind["owed"], behind["wait"] = list(OWED), "releases are weekly"
    line = fix_release.cut_release(behind["root"], "v0.11.25", True, True, NOW)
    assert line.startswith("opening the adoptions -- v0.11.25 has no adoption PR in radio")
    assert behind["started"] == []


@pytest.mark.parametrize("stamped", ["v0.11.24", ""])
def test_the_last_releases_retry_never_holds_back_this_ones(behind, stamped):
    """2026-12-16: v0.11.140's retry at 21:00 kept v0.11.141, tagged 22:24, from nine
    projects until 03:08, and pathswitch's main red on the test it fixed (4a252280)."""
    devkit = behind["root"] / "devkit"
    stamp = devkit / fix_release.ADOPT_STARTED
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(stamped, encoding="utf-8")
    recent = (NOW - _dt.timedelta(hours=2)).timestamp()
    os.utime(stamp, (recent, recent))
    line = fix_release.retry_adoptions(behind["root"], "v0.11.25", True, NOW)
    assert line.startswith("opening the adoptions")
    assert fix_release.adoption_tried(devkit, "v0.11.25") is not None
    assert fix_release.adoption_tried(devkit, "v0.11.26") is None


def test_no_stamp_is_no_adoption_tried(tmp_path):
    assert fix_release.adoption_tried(tmp_path, "v0.11.25") is None


def test_an_open_adoption_a_fresh_tag_and_a_dry_run_start_nothing(behind):
    root = behind["root"]
    made = fix_release.tagged_at(root / "devkit", "v0.11.25")
    fresh = made + _dt.timedelta(minutes=5)
    assert fix_release.retry_adoptions(behind["root"], "v0.11.25", True, fresh) == ""
    dry = fix_release.retry_adoptions(behind["root"], "v0.11.25", False, NOW)
    assert dry.startswith("would open the adoptions")
    behind["adopting"] = "#7 url"
    assert fix_release.retry_adoptions(behind["root"], "v0.11.25", True, NOW) == ""
    assert behind["spawned"] == []


def test_a_spawn_that_fails_says_why_and_stamps_nothing(behind, monkeypatch):
    def refuse(*_a, **_k):
        raise OSError("no such interpreter")

    monkeypatch.setattr(fix_release.subprocess, "Popen", refuse)
    root = behind["root"] / "devkit"
    assert fix_release.spawn(root, ["x"], fix_release.ADOPT_STARTED) == "no such interpreter"
    assert fix_release.last_started(root, fix_release.ADOPT_STARTED) is None


def test_a_failed_start_is_on_the_record(devkit, monkeypatch):
    monkeypatch.setattr(fix_release, "start_release", lambda d, root: "no such interpreter")
    line = fix_release.cut_release(devkit["root"], "v0.11.25", True, True, NOW)
    assert line == "FAILED to start -- no such interpreter"


def test_no_devkit_checkout_is_no_release_step(tmp_path):
    assert fix_release.cut_release(tmp_path, "v0.11.25", True, True, NOW) == ""
