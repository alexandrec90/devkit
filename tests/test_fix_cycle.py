"""`scripts/fix_cycle.py`: harness first, what it explains held, every dispatch capped."""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import e2e_results
import fix_cycle
import fix_ledger
import fix_plan

NOW = _dt.datetime(2026, 9, 19, 9, 0, tzinfo=_dt.UTC)
VENDORED = ("scripts/hooks/tests/test_untested_symbols.py::test_x",)
PREFIXES = ("agent/auto/devkit-upgrade-", "agent/devkit-upgrade-")


def failure(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.PR,
        "project": "carameli",
        "number": 412,
        "title": "T",
        "url": "u",
        "head": "agent/x-0919",
        "base": "main",
        "sha": "abc",
        "reason": "1 check failing",
        "signature": ("tests/test_x.py::t",),
    }
    base.update(fields)
    return fix_plan.Failure(**base)


def decision(action, *failures) -> fix_plan.Decision:
    return fix_plan.Decision(action, "n", tuple(failures))


# --- the switch -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("dispatch", fix_cycle.DISPATCH),
        ("plan", fix_cycle.PLAN),
        ("on", fix_cycle.OFF),
        (None, fix_cycle.OFF),
        (["plan"], fix_cycle.OFF),
    ],
)
def test_mode_value_is_off_unless_the_value_says_plan_or_dispatch(value, expected):
    """A misspelt value must not turn dispatch on; `off` is the safe reading of everything."""
    assert fix_cycle.mode_value(value) == expected


def test_the_switch_is_read_from_the_machine_file_at_the_root(tmp_path):
    (tmp_path / ".devkit-machine.json").write_text(
        json.dumps({fix_cycle.SETTING: fix_cycle.DISPATCH}), encoding="utf-8"
    )
    assert fix_cycle.mode_here(tmp_path) == fix_cycle.DISPATCH


def test_without_a_machine_file_the_switch_is_off(tmp_path):
    assert fix_cycle.mode_here(tmp_path) == fix_cycle.OFF
    assert fix_cycle.mode_here(tmp_path / "absent") == fix_cycle.OFF


@pytest.mark.parametrize("body", ["{", "[]", '{"devkit.fixPass": "on"}', '{"devkit.fixPass": 1}'])
def test_a_malformed_or_misspelt_machine_file_is_off(tmp_path, body):
    (tmp_path / ".devkit-machine.json").write_text(body, encoding="utf-8")
    assert fix_cycle.mode_here(tmp_path) == fix_cycle.OFF


# --- classification -------------------------------------------------------------------


def test_a_vendored_test_is_the_harness():
    assert fix_cycle.classify(failure(signature=VENDORED), set()) == fix_cycle.HARNESS


def test_anything_in_devkit_but_a_pr_is_the_harness():
    for kind in (fix_plan.BRANCH, fix_plan.NIGHTLY, fix_plan.LEDGER):
        assert fix_cycle.classify(failure(kind=kind, project="devkit"), set()) == fix_cycle.HARNESS


def test_a_devkit_pr_red_on_its_own_diff_is_fixed_on_its_own_branch():
    """devkit #393 and #394 were red on the vendored ratchets -- a ceiling and the
    untested-symbol baseline, both judging the PR's own code -- while main was green.
    Classed as the harness, they were folded into the upstream session: a fresh branch
    off main, told to fix the harness, with nothing on main to fix and no way to land on
    either PR. A PR against a red base is already held by the plan, so a devkit PR that
    reaches here is red on its own diff, vendored test or not."""
    for signature in (
        VENDORED,
        ("scripts/hooks/tests/test_structure_check.py::test_nothing_is_new",),
        ("lint scripts/hooks/stop.py",),
        ("tests/test_x.py::t",),
    ):
        red = failure(project="devkit", number=393, signature=signature)
        assert fix_cycle.classify(red, set()) == fix_cycle.PROJECT
        classes = fix_cycle.classify_all([red])
        harness = fix_cycle.harness_state(classes, True, [])
        go, held = fix_cycle.phase([decision(fix_plan.DISPATCH, red)], classes, harness)
        assert harness.clean and held == []
        assert [(d.action, d.failures) for d in go] == [(fix_plan.DISPATCH, (red,))]


RATCHET = (
    "scripts/hooks/tests/test_structure_check.py::test_nothing_is_new_or_worse_than_the_baseline",
)


def test_a_consumer_pr_red_only_on_a_ratchet_is_fixed_on_its_own_branch():
    """carameli #395 grew its own `scripts/lint-all.py` past the ceiling its baseline
    records, and the vendored structure check said so. Classed as the harness, it went
    to a devkit session on a fresh branch off main -- nothing there to fix, and no way to
    reach the PR -- and stayed red. The test file is vendored; what it judges is not."""
    red = failure(head="agent/secrets-baseline-lf-0926", signature=RATCHET)
    assert fix_cycle.classify(red, set(), PREFIXES) == fix_cycle.PROJECT
    classes = fix_cycle.classify_all([red], PREFIXES)
    harness = fix_cycle.harness_state(classes, True, [])
    go, held = fix_cycle.phase([decision(fix_plan.DISPATCH, red)], classes, harness)
    assert harness.clean and held == []
    assert [(d.action, d.failures) for d in go] == [(fix_plan.DISPATCH, (red,))]


def test_a_ratchet_shared_adopted_or_beside_a_vendored_test_is_still_the_harness():
    """The v0.11.21 adoption was red in eight repos on the untested-symbols ratchet
    because the rule itself changed: across consumers, or on an adoption, what moved may
    be the ratchet, and that is devkit's."""
    adopting = failure(head="agent/auto/devkit-upgrade-v0-11-25-0926", signature=RATCHET)
    both = [adopting, failure(project="ibkr_trader", number=7, signature=RATCHET)]
    classes = fix_cycle.classify_all(both, PREFIXES)
    assert set(classes.values()) == {fix_cycle.HARNESS}
    shared = fix_cycle.shared_signatures(both)
    assert all(fix_cycle.classify(f, shared, PREFIXES) == fix_cycle.HARNESS for f in both)
    assert fix_cycle.classify(adopting, set(), PREFIXES) == fix_cycle.HARNESS
    mixed = failure(signature=(*RATCHET, *VENDORED))
    assert fix_cycle.classify(mixed, set(), PREFIXES) == fix_cycle.HARNESS


UNTESTED = (
    "scripts/hooks/tests/test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test",
)


def test_two_projects_red_on_their_own_code_under_one_ratchet_are_each_their_own():
    """c1154bb3, 2026-12-01: data-lake's untested dashboard and d2-trader's
    seven-parameter `send_rune_deals` both failed the structure and untested-symbol
    ratchets. One signature in two projects read as the harness: every project fixer was
    held behind it for hours, and each devkit session sent had nothing in devkit to fix.
    Off an adoption a consumer's ratchet cannot have moved, so each is its own project's."""
    sig = (*RATCHET, *UNTESTED)
    lake = failure(project="data-lake", kind=fix_plan.BRANCH, number=0, head="", signature=sig)
    d2 = failure(project="d2-trader", kind=fix_plan.BRANCH, number=0, head="", signature=sig)
    assert fix_cycle.coincident_ratchets([lake, d2], PREFIXES) == {sig}
    classes = fix_cycle.classify_all([lake, d2], PREFIXES)
    assert set(classes.values()) == {fix_cycle.PROJECT}
    harness = fix_cycle.harness_state(classes, True, [])
    assert harness.clean
    plan = [decision(fix_plan.DISPATCH, lake), decision(fix_plan.DISPATCH, d2)]
    go, held = fix_cycle.phase(plan, classes, harness, PREFIXES)
    assert held == [] and len(go) == 2


def test_a_ratchet_an_adoption_carries_is_no_coincidence():
    adopting = failure(head="agent/auto/devkit-upgrade-v0-11-25-0926", signature=RATCHET)
    main = failure(project="ibkr_trader", kind=fix_plan.BRANCH, head="", signature=RATCHET)
    assert fix_cycle.coincident_ratchets([adopting, main], PREFIXES) == set()
    mixed = failure(signature=(*RATCHET, "tests/t.py::a"))
    assert fix_cycle.coincident_ratchets([mixed], PREFIXES) == set()
    assert fix_cycle.coincident_ratchets([], PREFIXES) == set()


def test_is_ratchet_only_wants_every_entry_a_ratchet():
    assert fix_cycle.is_ratchet_only((*RATCHET, *UNTESTED))
    assert not fix_cycle.is_ratchet_only(())
    assert not fix_cycle.is_ratchet_only((*RATCHET, *VENDORED))


def test_a_red_harness_does_not_hold_a_projects_own_ratchet_red():
    """d2-trader's main, red on its own code under the ratchets and its own tests, was
    held behind the harness "on the vendored" ratchet; the harness cannot move one off
    an adoption."""
    own = failure(
        project="d2-trader",
        kind=fix_plan.BRANCH,
        head="",
        signature=(*RATCHET, *UNTESTED, "tests/test_collector.py::t"),
    )
    classes = {fix_ledger.failure_key(own): fix_cycle.PROJECT}
    assert fix_cycle.harness_explains(decision(fix_plan.DISPATCH, own), classes, frozenset()) == ""
    drift = failure(project="d2-trader", signature=(*RATCHET, *VENDORED))
    classes = {fix_ledger.failure_key(drift): fix_cycle.PROJECT}
    explained = fix_cycle.harness_explains(decision(fix_plan.DISPATCH, drift), classes, frozenset())
    assert VENDORED[0] in explained


OWN_FILE = (
    "scripts/hooks/tests/test_repo_contract.py::"
    "test_the_lint_runner_reruns_under_the_tree_venv_rather_than_skip_its_linters",
)


def test_a_vendored_test_of_a_projects_own_file_is_fixed_on_its_own_branch():
    """sports_betting #67, adopting v0.11.58, failed the vendored lint-runner contract on
    its own `scripts/lint-all.py`. Classed as the harness it went to a devkit session
    told the fix belonged upstream; the only fix was on the adoption branch."""
    head = "agent/auto/devkit-upgrade-v0-11-58-1011"
    red = failure(project="sports_betting", number=67, head=head, signature=OWN_FILE)
    assert fix_cycle.checks_own_files(red, set())
    assert fix_cycle.is_projects_own(red, set(), PREFIXES)
    assert fix_cycle.classify(red, set(), PREFIXES) == fix_cycle.PROJECT
    classes = fix_cycle.classify_all([red], PREFIXES)
    harness = fix_cycle.harness_state(classes, True, ["sports_betting"])
    go, held = fix_cycle.phase([decision(fix_plan.DISPATCH, red)], classes, harness, PREFIXES)
    assert harness.clean and held == []
    assert [(d.action, d.failures) for d in go] == [(fix_plan.DISPATCH, (red,))]


def test_a_projects_own_oversized_instructions_are_its_own_red():
    size = "scripts/hooks/tests/test_repo_contract.py::test_instruction_files_stay_under_500_lines"
    red = failure(project="tvshell", signature=(size,))
    assert fix_cycle.classify(red, set(), PREFIXES) == fix_cycle.PROJECT


def test_a_vendored_test_of_own_files_shared_or_beside_another_is_still_the_harness():
    both = [failure(signature=OWN_FILE), failure(project="roguelike", number=9, signature=OWN_FILE)]
    shared = fix_cycle.shared_signatures(both)
    assert all(fix_cycle.classify(f, shared, PREFIXES) == fix_cycle.HARNESS for f in both)
    mixed = failure(signature=(*OWN_FILE, *VENDORED))
    assert not fix_cycle.checks_own_files(mixed, set())
    assert fix_cycle.classify(mixed, set(), PREFIXES) == fix_cycle.HARNESS
    assert not fix_cycle.checks_own_files(failure(signature=(fix_plan.CONFLICT,)), set())


def test_a_ratchet_is_the_projects_own_only_alone_and_off_an_adoption():
    own = failure(head="agent/secrets-baseline-lf-0926", signature=RATCHET)
    assert fix_cycle.is_own_ratchet(own, set(), PREFIXES)
    assert not fix_cycle.is_own_ratchet(own, {RATCHET}, PREFIXES)
    assert not fix_cycle.is_own_ratchet(
        failure(head="agent/auto/devkit-upgrade-v0-11-21-0917", signature=RATCHET), set(), PREFIXES
    )
    assert not fix_cycle.is_own_ratchet(failure(signature=("tests/t.py::a",)), set(), PREFIXES)
    for sig in ((), (*RATCHET, "tests/t.py::a"), VENDORED):
        mixed = failure(head="agent/secrets-baseline-lf-0926", signature=sig)
        assert not fix_cycle.is_own_ratchet(mixed, set(), PREFIXES)
    # Still vendored: across consumers it stays one devkit decision (the v0.11.21 fan-out).
    assert fix_plan.is_vendored(RATCHET)


def test_every_ratchet_names_a_live_vendored_test():
    """A renamed ratchet would silently send its failures back to the devkit session."""
    root = Path(__file__).resolve().parents[1]
    for entry in fix_cycle.RATCHETS:
        path, _, name = entry.partition("::")
        assert path in (fix_plan.vendored_paths() or ()), entry
        assert f"\ndef {name}(" in (root / path).read_text(encoding="utf-8"), entry


OWED = tuple(sorted(fix_cycle.OWED_TESTS))


def test_every_owed_test_names_a_live_vendored_test():
    """A renamed gate would silently send six projects' missing tests to devkit."""
    root = Path(__file__).resolve().parents[1]
    for entry in fix_cycle.OWED_TESTS:
        path, _, name = entry.partition("::")
        assert path in (fix_plan.vendored_paths() or ()), entry
        assert f"\ndef {name}(" in (root / path).read_text(encoding="utf-8"), entry


def test_missing_dashboard_tests_are_each_projects_own_shared_or_on_an_adoption():
    """The dashboard gate is vendored and the same id in every consumer, so as a vendored
    or shared signature it would fold into the devkit session, which can write no
    project's tests. Each red is its own project's missing tests."""
    adoption = "agent/auto/devkit-upgrade-v0-12-0-1202"
    red = [
        failure(project="lake", number=1, signature=OWED, head=adoption),
        failure(project="photolab", number=2, signature=OWED, head=adoption),
    ]
    shared = fix_cycle.shared_signatures(red)
    assert shared == {OWED}
    for f in red:
        assert fix_cycle.classify(f, shared, PREFIXES) == fix_cycle.PROJECT
    on_main = failure(kind=fix_plan.BRANCH, project="lake", number=0, signature=OWED)
    assert fix_cycle.classify(on_main, set(), PREFIXES) == fix_cycle.PROJECT


def test_an_owed_test_beside_another_vendored_red_stays_the_harness():
    mixed = failure(signature=(*OWED, *VENDORED))
    assert not fix_cycle.owes_its_own_tests(mixed)
    assert fix_cycle.classify(mixed, set(), PREFIXES) == fix_cycle.HARNESS
    assert not fix_cycle.owes_its_own_tests(failure(signature=()))


def test_a_red_harness_does_not_hold_a_project_that_owes_its_dashboard_tests():
    owes = failure(project="lake", kind=fix_plan.BRANCH, head="", signature=OWED)
    classes = fix_cycle.classify_all([owes])
    explained = fix_cycle.harness_explains(decision(fix_plan.DISPATCH, owes), classes, frozenset())
    assert explained == ""


def test_a_signature_shared_by_two_projects_is_the_harness():
    red = [failure(project="a", number=1), failure(project="b", number=2)]
    shared = fix_cycle.shared_signatures(red)
    assert shared == {("tests/test_x.py::t",)}
    assert fix_cycle.classify(red[0], shared) == fix_cycle.HARNESS
    assert fix_cycle.classify(failure(project="a", number=1), set()) == fix_cycle.PROJECT


def test_a_lint_finding_in_a_vendored_path_is_the_harness():
    assert (
        fix_cycle.classify(failure(signature=("lint scripts/hooks/stop.py",)), set())
        == fix_cycle.HARNESS
    )
    assert fix_cycle.classify(failure(signature=("lint app/main.py",)), set()) == fix_cycle.PROJECT


def test_a_commit_refused_by_the_toolchain_is_the_harness_and_by_the_change_is_not():
    toolchain = failure(
        kind=fix_plan.COMMIT, signature=("fixers refused: Executable ruff not found",)
    )
    assert fix_cycle.classify(toolchain, set()) == fix_cycle.HARNESS
    secret = failure(kind=fix_plan.COMMIT, signature=("commit refused: detect secrets",))
    assert fix_cycle.classify(secret, set()) == fix_cycle.PROJECT


def test_no_evidence_is_unknown_and_a_conflict_alone_is_unknown():
    assert fix_cycle.classify(failure(signature=()), set()) == fix_cycle.UNKNOWN
    assert fix_cycle.classify(failure(signature=(fix_plan.CONFLICT,)), set()) == fix_cycle.UNKNOWN


def test_what_dependabot_cannot_do_is_the_projects_even_when_two_share_it():
    """Two consumers of data-lake both say `"data-lake" is unfetchable`: a shared
    signature, which would fold into the devkit session -- which can bump neither lock."""
    unfetchable = (f"{fix_plan.UNFETCHABLE_ENTRY}data-lake",)
    red = [
        failure(kind=fix_plan.DEPENDABOT, project=p, number=0, signature=unfetchable)
        for p in ("ibkr_trader", "sports_betting")
    ]
    shared = fix_cycle.shared_signatures(red)
    assert unfetchable in shared
    assert {fix_cycle.classify(f, shared) for f in red} == {fix_cycle.PROJECT}


def test_what_is_broken_goes_before_an_out_of_date_dependency():
    """On 2026-12-28 desktop-b9fc8vp listed eight update sessions ahead of data-lake's
    failing dashboard, with five sessions a day to give."""
    update = decision(fix_plan.DISPATCH, failure(kind=fix_plan.DEPENDABOT, number=0))
    its_pr = decision(fix_plan.RESOLVE, failure(head="dependabot/pip/ruff"))
    broken = decision(fix_plan.DISPATCH, failure(kind=fix_plan.BRANCH))
    free = decision(fix_plan.UPDATE, failure(head="dependabot/pip/ruff"))
    assert sorted([update, its_pr, broken, free], key=fix_cycle.send_rank) == [
        free,
        broken,
        update,
        its_pr,
    ]


def test_a_gap_left_open_for_days_goes_before_what_is_broken_the_oldest_first():
    """From 2026-12-28 to 12-31 red projects took every session of the day, so no update got
    one, and three projects passed the week `runtimes-stay-current` allows."""

    def gap(project: str, days: float) -> fix_plan.Decision:
        entry = (f"{fix_plan.RUNTIME_ENTRY}python 3.12 -> 3.14",)
        fields = {"kind": fix_plan.DEPENDABOT, "number": 0, "signature": entry}
        return decision(fix_plan.DISPATCH, failure(project=project, days_waiting=days, **fields))

    fresh, due, oldest = gap("a", 2.9), gap("b", fix_cycle.UPDATE_WAITS_DAYS), gap("c", 7.3)
    broken = decision(fix_plan.DISPATCH, failure(kind=fix_plan.BRANCH))
    conflict = decision(fix_plan.RESOLVE, failure())
    plan = [fresh, broken, due, conflict, oldest]
    clean = fix_cycle.harness_state({}, True, [])
    go, held = fix_cycle.phase(plan, {}, clean)
    assert not held and go == [conflict, oldest, due, broken, fresh]


def test_a_gate_refused_over_billing_is_not_the_harness_even_when_shared():
    """productivity-tracker #3 and social-scraper #108 shared four unstarted jobs, were
    folded into a devkit session as harness, and held every project fixer behind it."""
    billed = (f"Lint / {fix_plan.NO_BILLING}", f"Tests / {fix_plan.NO_BILLING}")
    red = [
        failure(project=p, number=n, signature=billed)
        for p, n in (("productivity-tracker", 3), ("social-scraper", 108))
    ]
    shared = fix_cycle.shared_signatures(red)
    assert billed in shared
    assert {fix_cycle.classify(f, shared) for f in red} == {fix_cycle.PROJECT}
    assert fix_cycle.harness_state(fix_cycle.classify_all(red), True, []).clean


def _missing_tier(project: str) -> fix_plan.Failure:
    return failure(
        kind=fix_plan.LOCAL,
        project=project,
        number=0,
        head="",
        workflow=e2e_results.WORKFLOW,
        signature=(e2e_results.MISSING,),
    )


def test_a_missing_tier_is_each_projects_own_even_when_every_project_shares_it():
    """2026-11-06: eleven projects without `scripts/e2e.py` shared the one `MISSING` line,
    so they read as one cause and were folded into a devkit session. A signature that
    says a project's own file is absent names no cause to share, and no devkit change
    writes any project's tests."""
    red = [_missing_tier(p) for p in ("carameli", "roguelike", "skinamp")]
    shared = fix_cycle.shared_signatures(red)
    assert (e2e_results.MISSING,) in shared
    assert {fix_cycle.classify(f, shared) for f in red} == {fix_cycle.PROJECT}
    assert fix_cycle.harness_state(fix_cycle.classify_all(red), True, []).clean


def test_a_missing_tier_goes_to_a_fixer_in_each_project_through_the_whole_cycle():
    """`fix_plan.plan` had always made these one dispatch each, and its test passed while
    `phase` folded them back together: what goes out is what this pins."""
    names = ("carameli", "roguelike", "skinamp")
    red = [_missing_tier(p) for p in names]
    classes = fix_cycle.classify_all(red)
    go, held = fix_cycle.phase(
        fix_plan.plan(red, "v0-11-83", PREFIXES),
        classes,
        fix_cycle.harness_state(classes, True, []),
    )
    assert [(d.action, [f.project for f in d.failures]) for d in go] == [
        (fix_plan.DISPATCH, [name]) for name in names
    ]
    assert held == []


def test_a_missing_tier_goes_beside_a_red_harness_it_has_nothing_to_do_with():
    """Being the project's own keeps it out of the devkit session; naming nothing the
    harness is red on, it goes beside that session rather than waiting behind it."""
    vendored = failure(
        project="devkit", kind=fix_plan.BRANCH, number=0, head="", signature=VENDORED
    )
    red = [vendored, _missing_tier("carameli"), _missing_tier("roguelike")]
    classes = fix_cycle.classify_all(red)
    go, held = fix_cycle.phase(
        fix_plan.plan(red, "v0-11-83", PREFIXES),
        classes,
        fix_cycle.harness_state(classes, True, []),
    )
    assert [[f.project for f in d.failures] for d in go] == [
        ["devkit"],
        ["carameli"],
        ["roguelike"],
    ]
    assert go[0].action == fix_plan.UPSTREAM and held == []


def test_classify_all_is_keyed_like_the_ledger():
    red = [failure(number=1), failure(project="a", number=2, signature=VENDORED)]
    classes = fix_cycle.classify_all(red)
    assert classes[fix_ledger.failure_key(red[1])] == fix_cycle.HARNESS
    assert classes[fix_ledger.failure_key(red[0])] == fix_cycle.PROJECT


# --- the phase gate -------------------------------------------------------------------


def test_the_harness_is_clean_only_when_nothing_harness_shaped_is_red():
    assert fix_cycle.harness_state({}, True, []).clean
    red = fix_cycle.harness_state({"k": fix_cycle.HARNESS}, True, [])
    assert not red.clean and "1 harness failure" in red.reasons[0]
    assert not fix_cycle.harness_state({}, False, []).clean
    unread = fix_cycle.harness_state({}, None, [])
    assert not unread.clean and "could not be read" in unread.reasons[0]
    adopting = fix_cycle.harness_state({}, True, ["roguelike", "carameli"])
    assert adopting.clean and adopting.adopting == ("carameli", "roguelike")


def test_the_red_harness_names_each_failure_it_counts():
    """58f1b1e6: "2 harness failure(s) open" with devkit's gate green named neither, and a
    fixer re-derived the classes by hand to find them."""
    held = failure(project="tvshell", number=7, signature=("tests/a.py::t", "tests/b.py::u"))
    long = failure(project="roguelike", number=9, signature=tuple(f"t{n}" for n in range(5)))
    local = failure(project="devkit", kind=fix_plan.LOCAL, number=0, signature=("x",))
    project = failure(project="carameli", number=1, signature=("mine",))
    classes = {
        fix_ledger.failure_key(held): fix_cycle.HARNESS,
        fix_ledger.failure_key(long): fix_cycle.HARNESS,
        fix_ledger.failure_key(local): fix_cycle.HARNESS,
        fix_ledger.failure_key(project): fix_cycle.PROJECT,
    }
    red = fix_cycle.harness_state(classes, True, [], [held, long, local, project])
    assert red.reasons == ("2 harness failure(s) open",)
    assert red.named == (
        f"roguelike {fix_plan.PR} 9: t0; t1; t2 (+2 more)",
        f"tvshell {fix_plan.PR} 7: tests/a.py::t; tests/b.py::u",
    ), "the local red holds no one, so it is not named; the project's own is not either"
    account = fix_cycle.Account(fix_cycle.DISPATCH, red)
    assert f"harness    tvshell {fix_plan.PR} 7: " in fix_cycle.render(account)
    line = json.loads(fix_cycle.history_line(account, NOW))
    assert line["harness_failures"] == list(red.named)
    assert fix_cycle.harness_named(failure(signature=())).endswith(": no signature")
    assert fix_cycle.harness_state(classes, True, []).named == (), "no failures, no names"


def _red_harness_beside(project: fix_plan.Failure, prefixes=()):
    """`phase` over two vendored reds folded upstream, and `project` beside them."""
    vendored = [
        failure(project="a", number=1, signature=VENDORED),
        failure(project="b", number=2, signature=VENDORED),
    ]
    decisions = [decision(fix_plan.UPSTREAM, *vendored), decision(fix_plan.DISPATCH, project)]
    classes = fix_cycle.classify_all([*vendored, project], prefixes)
    harness = fix_cycle.harness_state(classes, True, [])
    assert not harness.clean
    return fix_cycle.phase(decisions, classes, harness, prefixes)


def test_while_the_harness_is_red_an_unrelated_project_fixer_goes_beside_the_devkit_session():
    """agent-terminal's own failure sat held for hours behind a red devkit main from an
    unrelated devkit change. A project's gate pins a devkit tag, never `main`, so a red
    harness cannot by itself turn a project red: only what it could explain waits."""
    project = failure(project="c", number=3, signature=("tests/test_c.py::t",))
    go, held = _red_harness_beside(project)
    assert [d.action for d in go] == [fix_plan.UPSTREAM, fix_plan.DISPATCH]
    assert go[1].failures == (project,) and held == []


def test_while_the_harness_is_red_a_projects_own_ratchet_red_goes_too():
    """A ratchet judges the project's own code, and off an adoption the harness cannot
    have moved it: d2-trader's main sat held behind the harness on one (c1154bb3)."""
    project = failure(project="c", number=3, signature=RATCHET)
    go, held = _red_harness_beside(project, PREFIXES)
    assert [d.action for d in go] == [fix_plan.UPSTREAM, fix_plan.DISPATCH]
    assert go[1].failures == (project,) and held == []


@pytest.mark.parametrize(
    ("signature", "because"),
    [
        (("lint scripts/hooks/stop.py", "tests/t.py::a"), "c is red on the vendored lint scripts"),
        (("sync-devkit --check: drift", "tests/t.py::a"), "c is red on the vendored sync-devkit"),
        ((VENDORED[0], "tests/t.py::a"), "c is red on the vendored scripts/hooks/tests/"),
        ((), "c's failure names nothing to tell apart from the harness"),
        ((fix_plan.CONFLICT,), "c's failure names nothing to tell apart from the harness"),
    ],
)
def test_while_the_harness_is_red_a_harness_shaped_project_failure_is_held_and_says_why(
    signature, because
):
    project = failure(project="c", number=3, signature=signature)
    go, held = _red_harness_beside(project, PREFIXES)
    assert [d.action for d in go] == [fix_plan.UPSTREAM]
    [(d, why)] = held
    assert d.failures == (project,)
    assert why.startswith(f"{fix_cycle.HELD_FOR_HARNESS}: {because}"), why
    assert why.endswith("2 harness failure(s) open")


def test_a_project_red_on_an_entry_the_harness_is_red_on_is_held():
    """Not the same signature -- that would be shared, and the harness's own -- but one
    entry in common, which the red harness could be the cause of."""
    common = failure(project="a", number=1, signature=("tests/test_x.py::t", "tests/a.py::b"))
    project = failure(project="c", number=3, signature=("tests/test_x.py::t", "tests/c.py::d"))
    harness_one = decision(fix_plan.UPSTREAM, common)
    assert fix_cycle.harness_entries([harness_one]) == {"tests/test_x.py::t", "tests/a.py::b"}
    classes = {fix_ledger.failure_key(common): fix_cycle.HARNESS} | fix_cycle.classify_all(
        [project]
    )
    harness = fix_cycle.harness_state(classes, True, [])
    go, held = fix_cycle.phase(
        [harness_one, decision(fix_plan.DISPATCH, project)], classes, harness
    )
    assert go == [harness_one]
    assert held[0][1].startswith(
        f"{fix_cycle.HELD_FOR_HARNESS}: c is red on tests/test_x.py::t, as the harness is"
    )


def test_harness_explains_nothing_on_a_projects_own_red():
    project = decision(fix_plan.DISPATCH, failure(project="c", signature=("tests/c.py::t",)))
    classes = fix_cycle.classify_all(project.failures)
    assert fix_cycle.harness_explains(project, classes, frozenset({"tests/a.py::t"})) == ""
    assert fix_cycle.harness_explains(decision(fix_plan.DISPATCH), {}, frozenset()) != ""


def test_a_harness_entry_is_a_shipped_file_or_the_drift_check():
    assert fix_cycle.is_harness_entry("lint scripts/hooks/stop.py")
    assert fix_cycle.is_harness_entry(VENDORED[0])
    assert fix_cycle.is_harness_entry("DEVKIT_VERSION is behind upstream")
    assert not fix_cycle.is_harness_entry("tests/test_x.py::t")
    assert not fix_cycle.is_harness_entry(
        "scripts/hooks/tests/test_codex_hooks_contract.py::test_drop"
    ), "a project's own test beside the vendored ones is not shipped"


def test_several_harness_decisions_fold_into_one_session():
    vendored = failure(project="c", number=9, signature=VENDORED)
    shared = [failure(project="a", number=1), failure(project="b", number=2)]
    decisions = [
        decision(fix_plan.DISPATCH, vendored),
        decision(fix_plan.DISPATCH, shared[0]),
        decision(fix_plan.DISPATCH, shared[1]),
    ]
    classes = fix_cycle.classify_all([vendored, *shared])
    go, held = fix_cycle.phase(decisions, classes, fix_cycle.harness_state(classes, True, []))
    assert len(go) == 1 and go[0].action == fix_plan.UPSTREAM
    assert sorted(f.project for f in go[0].failures) == ["a", "b", "c"]
    assert "3 checkout(s)" in go[0].note
    assert held == []


def test_a_red_devkit_pr_on_a_green_default_goes_to_its_own_branch():
    """devkit #387 added a MANIFEST entry that took sync-devkit.py past its recorded
    `file_lines`, with devkit's own default branch green. The fold sent it upstream: a
    fresh branch off that green default, where the failure does not reproduce and
    nothing can land on the PR -- and the structure baseline must stay tight, so no
    change there could pre-grant the room either. Only the PR's own diff can fix it,
    so it goes as itself beside the folded session, not inside it."""
    devkit_pr = failure(project="devkit", number=387)
    shared = [failure(project="a", number=1), failure(project="b", number=2)]
    decisions = [
        decision(fix_plan.DISPATCH, devkit_pr),
        decision(fix_plan.DISPATCH, shared[0]),
        decision(fix_plan.DISPATCH, shared[1]),
    ]
    classes = fix_cycle.classify_all([devkit_pr, *shared])
    go, held = fix_cycle.phase(decisions, classes, fix_cycle.harness_state(classes, True, []))
    assert [d.action for d in go] == [fix_plan.UPSTREAM, fix_plan.DISPATCH]
    assert sorted(f.project for f in go[0].failures) == ["a", "b"]
    assert go[1].failures == (devkit_pr,)
    assert held == []


def test_a_conflicted_harness_pr_gets_its_resolver_rather_than_the_devkit_session():
    """devkit #381 was a conflict, and the fold sent an upstream session at it: a fresh
    branch off the default, told to fix the harness, with no way to land on the PR at
    all. An action that names a branch operation on one PR cannot be folded into a
    session that has no branch."""
    conflicted = failure(project="a", number=381, signature=VENDORED)
    classes = fix_cycle.classify_all([conflicted])
    harness = fix_cycle.harness_state(classes, True, [])
    go, held = fix_cycle.phase([decision(fix_plan.RESOLVE, conflicted)], classes, harness)
    assert not harness.clean
    assert [d.action for d in go] == [fix_plan.RESOLVE]
    assert go[0].failures == (conflicted,)
    assert held == []


def test_a_behind_harness_pr_is_updated_rather_than_folded():
    """An `UPDATE` is a GitHub call against one PR, not a session; folding it spends an
    agent on what a merge would have done for nothing."""
    behind = failure(project="a", number=9, behind=True, signature=VENDORED)
    red = failure(project="a", number=10, signature=VENDORED)
    classes = fix_cycle.classify_all([behind, red])
    go, held = fix_cycle.phase(
        [decision(fix_plan.DISPATCH, red), decision(fix_plan.UPDATE, behind)],
        classes,
        fix_cycle.harness_state(classes, True, []),
    )
    assert [d.action for d in go] == [fix_plan.UPDATE, fix_plan.UPSTREAM]
    assert go[1].failures == (red,)
    assert held == []


def test_a_harness_nightly_behind_its_tip_is_re_run_rather_than_folded():
    """A `RERUN` is one `gh workflow run`, not a session: folded into the devkit session
    it would spend an agent on what the re-run decides for nothing."""
    nightly = failure(project="devkit", kind=fix_plan.NIGHTLY, number=5, tip="t", sha="s")
    red = failure(project="a", number=10, signature=VENDORED)
    classes = fix_cycle.classify_all([nightly, red])
    go, _ = fix_cycle.phase(
        [decision(fix_plan.DISPATCH, red), decision(fix_plan.RERUN, nightly)],
        classes,
        fix_cycle.harness_state(classes, True, []),
    )
    assert [d.action for d in go] == [fix_plan.RERUN, fix_plan.UPSTREAM]
    assert go[0].failures == (nightly,)


def test_once_clean_project_fixers_go_updates_first_then_conflicts():
    """An update is free and may turn the PR green by itself; a conflict's gate cannot
    run at all; a plain red gets its session last."""
    conflict = failure(number=1, signature=(fix_plan.CONFLICT,))
    red = failure(number=2)
    behind = failure(number=3, behind=True)
    decisions = [
        decision(fix_plan.DISPATCH, red),
        decision(fix_plan.RESOLVE, conflict),
        decision(fix_plan.UPDATE, behind),
    ]
    classes = fix_cycle.classify_all([red, conflict, behind])
    go, held = fix_cycle.phase(decisions, classes, fix_cycle.harness_state({}, True, []))
    assert [d.action for d in go] == [fix_plan.UPDATE, fix_plan.RESOLVE, fix_plan.DISPATCH]
    assert held == []


def test_skips_are_in_neither_list():
    skipped = decision(fix_plan.SKIP, failure(head="release/v1"))
    go, held = fix_cycle.phase([skipped], {}, fix_cycle.harness_state({}, True, []))
    assert go == [] and held == []


def test_unknown_goes_to_the_project_bucket():
    """Guessing the other way sends a devkit session at a project bug."""
    unknown = failure(signature=())
    classes = fix_cycle.classify_all([unknown])
    go, held = fix_cycle.phase(
        [decision(fix_plan.DISPATCH, unknown)], classes, fix_cycle.harness_state({}, False, [])
    )
    assert go == [] and len(held) == 1


# --- the caps -------------------------------------------------------------------------


def test_a_decision_is_harness_if_any_failure_under_it_is():
    mixed = decision(
        fix_plan.DISPATCH, failure(number=1), failure(project="a", number=2, signature=VENDORED)
    )
    classes = fix_cycle.classify_all(mixed.failures)
    assert fix_cycle.decision_class(mixed, classes) == fix_cycle.HARNESS
    plain = decision(fix_plan.DISPATCH, failure(number=1))
    assert (
        fix_cycle.decision_class(plain, fix_cycle.classify_all(plain.failures)) == fix_cycle.PROJECT
    )
    assert fix_cycle.decision_class(decision(fix_plan.UPSTREAM, failure()), {}) == fix_cycle.HARNESS


def test_folding_one_upstream_decision_keeps_it_as_it_is():
    one = decision(fix_plan.UPSTREAM, failure())
    assert fix_cycle.fold_harness([one]) is one
    two = fix_cycle.fold_harness([one, decision(fix_plan.DISPATCH, failure(number=2))])
    assert two.action == fix_plan.UPSTREAM and len(two.failures) == 2


# --- the account and the merge --------------------------------------------------------


def test_the_record_says_what_shipped_what_went_what_was_held_and_why():
    harness = fix_cycle.harness_state({"k": fix_cycle.HARNESS}, True, [])
    go = [decision(fix_plan.UPSTREAM, failure(project="devkit", number=9))]
    held = [(decision(fix_plan.DISPATCH, failure(number=3)), "held until the harness is clean")]
    account = fix_cycle.Account(
        fix_cycle.PLAN,
        harness,
        ("carameli agent/x -- would ship: T",),
        tuple(go),
        tuple(held),
        (),
        ("devkit #9 -- would send",),
        (),
        (decision(fix_plan.SKIP, failure(kind=fix_plan.BRANCH, base="main", number=0)),),
    )
    text = fix_cycle.render(account)
    assert isinstance(harness, fix_cycle.Harness)
    lines = text.splitlines()
    assert lines[0] == "fix-pass: mode=plan"
    assert lines[1].startswith("shipped  carameli agent/x")
    assert lines[2].startswith("harness  RED -- 1 harness failure")
    assert lines[3].startswith("upstream devkit #9")
    assert lines[4].startswith("held     carameli #3 -- held until")
    assert lines[5].startswith("skip     carameli origin/main -- ")
    assert lines[6].startswith("sent     devkit #9")


# --- the budget leaks, and what closes them ------------------------------------------


def _conflict(sha: str) -> fix_plan.Decision:
    return decision(
        fix_plan.RESOLVE,
        failure(project="devkit", number=390, sha=sha, signature=(fix_plan.CONFLICT,)),
    )


def test_moved_on_counts_every_day_but_only_this_problem():
    now = _conflict("62a5")
    yesterday = (NOW - _dt.timedelta(days=1)).isoformat()
    assert not fix_ledger.moved_on(now, {}), "nothing sent is not movement"
    earlier = fix_ledger.decision_key(_conflict("143b"))
    assert fix_ledger.moved_on(now, {earlier: {"when": yesterday, "what": "n"}}), (
        "a conflict resolved yesterday and back today is the base moving"
    )
    update = earlier.replace(":resolve", ":update")
    assert not fix_ledger.moved_on(now, {update: {"when": NOW.isoformat(), "what": "n"}})
    folded = decision(
        fix_plan.RESOLVE,
        failure(project="devkit", number=390, sha="62a5", signature=(fix_plan.CONFLICT,)),
        failure(project="devkit", number=391, sha="62a5", signature=(fix_plan.CONFLICT,)),
    )
    assert not fix_ledger.moved_on(folded, {earlier: {"when": NOW.isoformat(), "what": "n"}})


def test_an_adoption_pr_is_classified_by_what_fails_and_its_own_release_never_holds_it():
    """An adoption red for a project-shaped reason -- the upgrade broke the project's
    own lint -- was held because the release was still being adopted, and the release
    was still being adopted because it was red: a deadlock only a person broke. It goes
    now, on its own branch, while that release is the only hold; red on a vendored test
    it is the harness and folds into the devkit session like any other."""
    prefixes = ("agent/auto/devkit-upgrade-",)
    head = "agent/auto/devkit-upgrade-v0-11-21-0917"
    own = decision(fix_plan.DISPATCH, failure(number=1, head=head, signature=("lint src/a.py",)))
    vendored = decision(fix_plan.DISPATCH, failure(number=2, head=head, signature=VENDORED))
    other = decision(fix_plan.DISPATCH, failure(number=3))
    assert fix_plan.is_adoption(own, prefixes) and not fix_plan.is_adoption(other, prefixes)
    classes = fix_cycle.classify_all([*own.failures, *vendored.failures, *other.failures])
    assert classes[fix_ledger.failure_key(own.failures[0])] == fix_cycle.PROJECT
    assert classes[fix_ledger.failure_key(vendored.failures[0])] == fix_cycle.HARNESS

    adopting = fix_cycle.harness_state({}, True, ["carameli"])
    assert adopting.clean and adopting.adopting == ("carameli",)
    go, held = fix_cycle.phase([own, other], classes, adopting, prefixes)
    assert go == [own] and [d for d, _why in held] == [other]
    assert held[0][1] == "held until the newest release is adopted in carameli"

    red_too = fix_cycle.harness_state(classes, True, ["carameli"])
    go, held = fix_cycle.phase([own, vendored, other], classes, red_too, prefixes)
    assert [d.action for d in go] == [fix_plan.UPSTREAM]
    assert [d for d, _why in held] == [own, other]
    # The adoption waits on the red harness, which a release it adopts may be the cause
    # of; the other PR waits on that adoption, as it would with the harness clean.
    assert held[0][1].startswith(f"{fix_cycle.HELD_FOR_HARNESS}: carameli adopts a devkit release")
    assert held[1][1] == "held until the newest release is adopted in carameli"


def test_an_adoption_pr_is_held_behind_a_red_harness_whatever_it_is_red_on():
    """A project-shaped red on an adoption is still a release the harness shipped."""
    head = "agent/auto/devkit-upgrade-v0-11-21-0917"
    own = failure(project="c", number=3, head=head, signature=("lint src/a.py",))
    go, held = _red_harness_beside(own, PREFIXES)
    assert [d.action for d in go] == [fix_plan.UPSTREAM]
    assert [(d.failures, why.split(",")[0]) for d, why in held] == [
        ((own,), f"{fix_cycle.HELD_FOR_HARNESS}: c adopts a devkit release")
    ]


def test_an_open_adoption_holds_only_its_own_projects_prs():
    """carameli #389 sat red for a day and held sports_betting, ibkr_trader, data-lake and
    devkit's own PRs with it, though no carameli adoption can fix any of them."""
    prefixes = ("agent/auto/devkit-upgrade-",)
    carameli = decision(fix_plan.DISPATCH, failure(number=390))
    elsewhere = decision(
        fix_plan.DISPATCH,
        failure(project="sports_betting", number=45, signature=("tests/test_s.py::t",)),
    )
    own_pr = decision(
        fix_plan.DISPATCH, failure(project="devkit", number=394, signature=("tests/test_d.py::t",))
    )
    listed = [*carameli.failures, *elsewhere.failures, *own_pr.failures]
    classes = fix_cycle.classify_all(listed)
    harness = fix_cycle.harness_state(classes, True, ["carameli"])
    go, held = fix_cycle.phase([carameli, elsewhere, own_pr], classes, harness, prefixes)
    assert go == [elsewhere, own_pr]
    assert [d for d, _why in held] == [carameli]


def test_a_devkit_pr_is_never_held_behind_the_harness():
    """A devkit PR is red on its own diff, and is often the harness fix in flight: held
    until the harness is clean, it is the one thing that could make it clean. The
    project beside it is red on a vendored file, so it is held."""
    own_pr = decision(
        fix_plan.DISPATCH, failure(project="devkit", number=394, signature=("tests/test_d.py::t",))
    )
    project = decision(
        fix_plan.DISPATCH,
        failure(number=3, signature=("lint scripts/hooks/stop.py", "tests/test_x.py::t")),
    )
    classes = fix_cycle.classify_all([*own_pr.failures, *project.failures])
    red = fix_cycle.harness_state({"k": fix_cycle.HARNESS}, True, [])
    go, held = fix_cycle.phase([own_pr, project], classes, red)
    assert go == [own_pr] and [d for d, _why in held] == [project]


def test_a_devkit_pr_is_one_whose_every_failure_is_a_devkit_pr():
    assert fix_cycle.is_devkit_pr(decision(fix_plan.DISPATCH, failure(project="devkit")))
    assert not fix_cycle.is_devkit_pr(decision(fix_plan.DISPATCH, failure()))
    main = failure(project="devkit", kind=fix_plan.BRANCH, number=0)
    assert not fix_cycle.is_devkit_pr(decision(fix_plan.DISPATCH, main)), "main is the harness"


def test_the_history_line_says_why_nothing_went():
    capped = (decision(fix_plan.DISPATCH, failure()), "2 session(s) sent -- needs a human")
    account = fix_cycle.Account(
        fix_cycle.DISPATCH,
        fix_cycle.harness_state({"k": fix_cycle.HARNESS}, True, ["carameli"]),
        capped=(capped,),
    )
    line = json.loads(fix_cycle.history_line(account, NOW))
    assert line["when"] == NOW.isoformat(timespec="seconds")
    assert line["harness"] == ["1 harness failure(s) open"]
    assert line["adopting"] == ["carameli"] and line["sent"] == []
    assert line["capped"] == ["carameli #412 -- 2 session(s) sent -- needs a human"]


def test_the_history_line_carries_what_the_dashboard_shows():
    """`devkit_dashboard.passes_view` reads only these lines: the fixers at work, the steps
    awaiting a person, and the groups still owed a fixer."""
    account = fix_cycle.Account(
        fix_cycle.DISPATCH,
        fix_cycle.harness_state({}, True, []),
        working=("devkit agent/fix-x",),
        person=("run `claude auth login` on this machine",),
        owed=2,
    )
    line = json.loads(fix_cycle.history_line(account, NOW))
    assert line["working"] == ["devkit agent/fix-x"]
    assert line["person"] == ["run `claude auth login` on this machine"]
    assert line["owed"] == 2
    text = fix_cycle.render(account)
    assert "working  devkit agent/fix-x" in text
    assert "you      run `claude auth login` on this machine" in text


def test_the_record_names_the_adoptions_still_open():
    harness = fix_cycle.harness_state({}, True, ["carameli"])
    text = fix_cycle.render(fix_cycle.Account(fix_cycle.DISPATCH, harness))
    assert "harness  clean" in text
    assert "adopting carameli -- the newest release" in text


def test_the_record_and_the_history_carry_the_release_line_only_when_there_is_one():
    harness = fix_cycle.harness_state({}, True, [])
    quiet = fix_cycle.Account(fix_cycle.DISPATCH, harness)
    assert "release" not in fix_cycle.render(quiet)
    assert json.loads(fix_cycle.history_line(quiet, NOW))["release"] == ""

    started = fix_cycle.Account(fix_cycle.DISPATCH, harness, release="started -- 5 change(s)")
    assert fix_cycle.render(started).splitlines()[-1] == "release  started -- 5 change(s)"
    assert json.loads(fix_cycle.history_line(started, NOW))["release"] == "started -- 5 change(s)"


def test_the_ledger_backlog_rides_along_without_holding_anyone():
    """One unresolved hook event anywhere held every project fixer; the backlog goes to
    the devkit session when one is sent and is not by itself a reason to send one."""
    backlog = failure(kind=fix_plan.LEDGER, project="devkit", number=0, head="")
    classes = fix_cycle.classify_all([backlog])
    assert classes[fix_ledger.failure_key(backlog)] == fix_cycle.HARNESS
    assert fix_cycle.harness_state(classes, True, []).clean


def test_a_devkit_local_e2e_red_gets_its_session_and_holds_no_project_fixer():
    """devkit's local tier judges its workstation tooling -- the elevated worker on real
    Win32, the projects' state on origin -- not the harness a project fixer runs under,
    so it is devkit's to fix and no reason to stop every other repository's fixes behind it."""
    local = failure(
        kind=fix_plan.LOCAL, project="devkit", number=0, head="", url="", workflow="Local E2E"
    )
    project = failure(project="carameli", signature=("tests/test_x.py::test_y",))
    classes = fix_cycle.classify_all([local, project])
    assert classes[fix_ledger.failure_key(local)] == fix_cycle.HARNESS
    harness = fix_cycle.harness_state(classes, True, [])
    assert harness.clean
    decisions = fix_plan.plan([local, project], "v0-11-23", ())
    go, held = fix_cycle.phase(decisions, classes, harness)
    assert held == []
    assert {f.kind for d in go for f in d.failures} == {fix_plan.LOCAL, fix_plan.PR}


def test_a_gate_running_at_the_tip_is_not_a_reason_to_hold():
    """Every pass in the minutes after a merge to devkit main read "could not be read"
    and held every project fixer behind a gate that was merely running."""
    assert fix_cycle.harness_state({}, fix_plan.RUNNING, []).clean
    assert not fix_cycle.harness_state({}, None, []).clean


def test_a_held_decision_is_held_with_its_own_note_clean_or_not():
    held_one = fix_plan.Decision(
        fix_plan.HOLD, "held: origin/main is red in carameli", (failure(),)
    )
    clean = fix_cycle.harness_state({}, True, [])
    go, held = fix_cycle.phase([held_one], {}, clean)
    assert go == [] and held == [(held_one, "held: origin/main is red in carameli")]
    red = fix_cycle.harness_state({"k": fix_cycle.HARNESS}, True, [])
    go, held = fix_cycle.phase([held_one], {}, red)
    assert go == [] and held == [(held_one, "held: origin/main is red in carameli")]


def test_a_projects_own_test_under_scripts_hooks_is_the_projects():
    own = failure(
        project="carameli",
        signature=("scripts/hooks/tests/test_codex_hooks_contract.py::test_drop",),
    )
    assert fix_cycle.classify(own, set()) == fix_cycle.PROJECT


def test_the_record_names_the_regated_branches_and_the_blocked_reports():
    account = fix_cycle.Account(
        fix_cycle.PLAN,
        fix_cycle.harness_state({}, True, []),
        blocked=("carameli agent/x -- needs a database the runner lacks",),
        regated=("devkit main -- no verdict at the tip; gate re-run",),
    )
    lines = fix_cycle.render(account).splitlines()
    assert lines[1] == "regate   devkit main -- no verdict at the tip; gate re-run"
    assert lines[2] == "harness  clean"
    assert lines[3] == "blocked  carameli agent/x -- needs a database the runner lacks"


def test_the_record_says_what_the_ledger_verdicts_were_apart_from_the_blocked():
    """2026-10-03: a row `fix_verify` retired read "blocked  retired [a8b29f18] ...", the
    label for a session that could not do its work, in a record read for exactly that."""
    account = fix_cycle.Account(
        fix_cycle.DISPATCH,
        fix_cycle.harness_state({}, True, []),
        blocked=("carameli agent/x -- needs a database",),
        verified=("retired [a8b29f18] -- filed while the fix was in flight",),
    )
    lines = fix_cycle.render(account).splitlines()
    assert "blocked  carameli agent/x -- needs a database" in lines
    assert "verified retired [a8b29f18] -- filed while the fix was in flight" in lines
    assert not any(line.startswith("blocked  retired") for line in lines)


def test_labelled_pads_every_label_to_one_column():
    assert fix_cycle.labelled("sent", ["a", "b"]) == ["sent     a", "sent     b"]
    assert fix_cycle.labelled("verified", ["x"]) == ["verified x"]
    assert fix_cycle.labelled("filed", []) == []


def test_when_planning_raises_only_the_backlog_goes_to_the_devkit_session():
    """The crash is on that backlog by then, so the devkit session is what fixes the plan."""
    backlog = failure(kind=fix_plan.LEDGER, project="devkit", number=0, head="", signature=("x",))
    harness, go, held, skipped = fix_cycle.only_the_harness(backlog)
    assert not harness.clean and "the plan step raised" in harness.reasons[0]
    assert [d.action for d in go] == [fix_plan.UPSTREAM] and go[0].failures == (backlog,)
    assert held == [] and skipped == []
    assert fix_cycle.only_the_harness(None)[1] == []
    late = fix_cycle.only_the_harness(backlog, fix_cycle.PLAN_LATE)[0]
    assert "raised" not in late.reasons[0] and fix_cycle.PLAN_LATE in late.reasons[0]


def test_a_devkit_commit_the_commit_stage_refused_is_fixed_in_its_own_tree():
    """The first supervised run folded a refused devkit commit into the upstream session,
    whose fresh branch cannot reach the tree; it spent seven calls repairing it from
    outside. It is the same shape as a devkit PR, and goes, and is not held."""
    refused = failure(
        project="devkit",
        kind=fix_plan.COMMIT,
        number=0,
        head="agent/x",
        signature=("commit refused: x",),
    )
    assert fix_cycle.classify(refused, set()) == fix_cycle.PROJECT
    assert fix_cycle.is_devkit_pr(decision(fix_plan.DISPATCH, refused))
    red = fix_cycle.harness_state({"k": fix_cycle.HARNESS}, True, [])
    go, held = fix_cycle.phase([decision(fix_plan.DISPATCH, refused)], {}, red)
    assert [d.action for d in go] == [fix_plan.DISPATCH] and held == []


def test_project_hold_names_the_adoption_a_project_waits_on_and_never_holds_devkit():
    """`phase`'s per-decision verdict: "" sends, anything else is the hold's reason."""
    adopting = fix_cycle.harness_state({}, True, ["carameli"])
    own = decision(fix_plan.DISPATCH, failure())
    reason = fix_cycle.project_hold(own, {}, adopting, frozenset(), PREFIXES)
    assert reason == f"{fix_cycle.HELD_FOR_ADOPTION} carameli"
    clean = fix_cycle.harness_state({}, True, [])
    assert fix_cycle.project_hold(own, {}, clean, frozenset(), PREFIXES) == ""
    devkit = decision(fix_plan.DISPATCH, failure(project=fix_cycle.DEVKIT))
    red = fix_cycle.harness_state({"k": fix_cycle.HARNESS}, True, [fix_cycle.DEVKIT])
    assert fix_cycle.project_hold(devkit, {}, red, frozenset(), PREFIXES) == ""


def test_a_red_default_branch_is_not_held_behind_the_adoption_its_red_holds():
    """2026-12-01: data-lake's and ibkr_trader's main sat held "until the newest release
    is adopted", while the plan held each adoption behind that red main -- all day."""
    adopting = fix_cycle.harness_state({}, True, ["carameli"])
    main = failure(kind=fix_plan.BRANCH, number=0, head="main")
    assert (
        fix_cycle.project_hold(
            decision(fix_plan.DISPATCH, main), {}, adopting, frozenset(), PREFIXES
        )
        == ""
    )
    beside = decision(fix_plan.DISPATCH, main, failure())
    assert fix_cycle.project_hold(beside, {}, adopting, frozenset(), PREFIXES) == (
        f"{fix_cycle.HELD_FOR_ADOPTION} carameli"
    ), "a PR of the project beside it still waits"
