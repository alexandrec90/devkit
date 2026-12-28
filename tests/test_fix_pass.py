"""`scripts/fix-pass.py`: the wiring of one pass, with every network and spawn replaced.

The decisions are tested where they live -- `test_fix_plan.py`, `test_fix_cycle.py`,
`test_ship_intent.py`, `test_gate_evidence.py`. What is here is that the pass calls them
in the right order, respects the switch, records what it sent, and writes its artifact
on every run including the ones where it did nothing.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from support import REPO_ROOT, load_script

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import fix_cycle
import fix_findings
import fix_ledger
import fix_plan
import fix_stall
import fix_trees
import fix_tripwires
import ship_intent
import ship_step

fix_pass = load_script("scripts/fix-pass.py")
MISSING_TOOLS = fix_pass.missing_tools  # the real preflight, before `tools_on_path` stubs it
OFFLINE = fix_pass.offline  # the real probe, before `online` stubs it

NOW = _dt.datetime(2026, 9, 19, 9, 0, tzinfo=_dt.UTC)
VENDORED = ("scripts/hooks/tests/test_untested_symbols.py::t",)
# Kept before `no_session_busy` stubs it, for the one test that drives it.
FIXERS_WORKING = fix_pass.fix_loop.fixers_working
# Kept before `nothing_to_provision` stubs it, for the tests that drive it.
PROVISION_FOR_SHIP = ship_step.provision_for_ship
# Kept before `prs_still_open` stubs it, for the tests that drive it.
CLOSED_SINCE = fix_pass.fix_send.closed_since


@pytest.fixture(autouse=True)
def tools_on_path(monkeypatch):
    """Every CLI the preflight asks for is present unless a test says otherwise."""
    monkeypatch.setattr(fix_pass, "missing_tools", lambda: [])


@pytest.fixture(autouse=True)
def no_tripwires(monkeypatch):
    """The tripwires read every project's PRs and runs on GitHub: none, unless a test says."""
    monkeypatch.setattr(fix_tripwires, "tripped", lambda *a, **k: fix_tripwires.Trips())


@pytest.fixture(autouse=True)
def online(monkeypatch):
    """GitHub resolves unless a test says otherwise: the suite never asks the real DNS."""
    monkeypatch.setattr(fix_pass, "offline", lambda: False)


@pytest.fixture(autouse=True)
def unelevated(monkeypatch):
    """This process holds an ordinary token unless a test says otherwise: a suite run
    from an elevated shell would hand every dispatch here to the real scheduled task."""
    monkeypatch.setattr(fix_pass.agent_tabs, "is_elevated", lambda: False)


@pytest.fixture(autouse=True)
def git_trusted(monkeypatch):
    """Every `git_trust.adopt` the pass makes, recorded and never run: a dispatching
    pass writes git's global config, which is this machine's, not the suite's."""
    adopted: list[tuple[Path, bool]] = []
    monkeypatch.setattr(
        fix_pass.git_trust, "adopt", lambda root, write: adopted.append((root, write)) or ""
    )
    return adopted


@pytest.fixture(autouse=True)
def store_healed(monkeypatch):
    """Every `precommit_store.heal` the pass makes, counted and never run: the real one
    edits pre-commit's database, which is this machine's, not the suite's."""
    calls: list[int] = []
    monkeypatch.setattr(fix_pass.precommit_store, "heal", lambda: calls.append(1) or [])
    return calls


@pytest.fixture(autouse=True)
def current_tree(request, monkeypatch):
    """The pass's code is current unless a test says otherwise: `main` runs from this
    checkout, a linked tree in a fixer's session, which the real `stale_tree` fetches
    for and reads as stale once main moves. A test on a `static` repo judges it for real."""
    if "static" not in request.fixturenames:
        monkeypatch.setattr(fix_pass.fix_send, "stale_tree", lambda root: "")


@pytest.fixture(autouse=True)
def no_session_busy(monkeypatch):
    """No session on this machine is working in a tree unless a test says one is."""
    monkeypatch.setattr(fix_pass.fix_loop, "fixers_working", frozenset)


@pytest.fixture(autouse=True)
def nothing_to_provision(monkeypatch):
    """Every tree has its toolchain unless a test says otherwise: the real check would
    run `uv sync` in whatever path a test's intent names."""
    monkeypatch.setattr(fix_pass.ship_step, "provision_for_ship", lambda tree: "")


@pytest.fixture(autouse=True)
def prs_still_open(monkeypatch):
    """Every planned PR is still open when it is sent unless a test says otherwise: the
    real check would run `gh pr view` in whatever checkout a test names."""
    monkeypatch.setattr(fix_pass.fix_send, "closed_since", lambda failure, root: "")


class NoOtherPC:
    """`fix_claims.Turn` on a machine with nothing to compete with: every send is its own."""

    held_for = ""

    def __init__(self, *args, **kwargs) -> None:
        self.given_back: list = []

    def held(self, decision) -> str:
        return self.held_for

    def note(self, decision) -> str:
        return ""

    def failed(self, decision) -> None:
        self.given_back.append(decision)


@pytest.fixture(autouse=True)
def no_other_pc(monkeypatch):
    """No other PC holds a claim unless a test says one does: the real one pushes a ref in
    whatever checkout a test names."""
    monkeypatch.setattr(fix_pass.fix_send.fix_claims, "Turn", NoOtherPC)
    return NoOtherPC


@pytest.fixture(autouse=True)
def no_elevated_worker_owed(monkeypatch):
    """This PC's worker is current unless a test says otherwise: the real check asks the
    real scheduler, and on a Windows machine without it files a row every test here counts."""
    monkeypatch.setattr(fix_pass.fix_elevated, "check", lambda ctx, journal: [])
    monkeypatch.setattr(fix_pass.fix_machine_path, "check", lambda ctx, journal: [])


def test_an_owner_step_that_raises_costs_the_other_nothing(monkeypatch, tmp_path):
    def raises(ctx, journal):
        raise OSError("schtasks is gone")

    monkeypatch.setattr(fix_pass.fix_visibility, "check", raises)
    monkeypatch.setattr(fix_pass.fix_elevated, "check", lambda ctx, journal: ["filed"])
    monkeypatch.setattr(fix_pass.fix_machine_path, "check", lambda ctx, journal: ["path"])
    journal = fix_pass.pass_journal(tmp_path, time.monotonic() + 60)
    assert fix_pass.owners_steps(object(), journal) == ["filed", "path"]


def test_an_intent_whose_fixer_is_still_busy_waits_for_it(monkeypatch, tmp_path):
    """The pass shipped 0926-19's intent at 04:09 while that session was still fixing a
    group filed after it wrote the intent, and #422's while its sweep kept editing --
    whose later edits the resolver then found unstaged."""
    busy = tmp_path / "busy"
    trees = [ship_intent.Intent("devkit", busy, "agent/b", "S", "B")]
    trees.append(ship_intent.Intent("devkit", tmp_path / "idle", "agent/i", "S", "B"))
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: trees)
    shipped = []
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda i, p, b: shipped.append(i.branch) or ship_intent.Outcome(i, "shipped", "u"),
    )
    listed = [{"kind": "background", "state": "working", "cwd": str(busy)}]
    listed.append({"kind": "interactive", "status": "busy", "cwd": str(tmp_path / "idle")})
    monkeypatch.setattr(fix_pass.fix_loop.bg_sessions, "listed", lambda runner: listed)
    monkeypatch.setattr(fix_pass.fix_loop, "fixers_working", FIXERS_WORKING)
    lines, _, _ = fix_pass.ship_intents(tmp_path, ["devkit"], fix_cycle.DISPATCH)
    assert shipped == ["agent/i"], "an interactive supervisor's own tree still ships"
    assert lines[0] == "devkit agent/b -- held: its session is still working in the tree"


def test_an_intent_whose_fixer_waits_on_a_background_task_is_held(monkeypatch, tmp_path):
    """8d2f56f5: 0929-7 ended its turn to wait on the suite it had started, so `claude
    agents` listed it idle and the pass shipped the tree mid-test. The stamped session's
    transcript still had the task out."""
    trees = [ship_intent.Intent("devkit", tmp_path / "waiting", "agent/w", "S", "B")]
    trees.append(ship_intent.Intent("devkit", tmp_path / "done", "agent/d", "S", "B"))
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: trees)
    waiting = {str(tmp_path / "waiting")}
    monkeypatch.setattr(
        fix_pass.fix_loop.fix_reports, "awaiting_task", lambda tree, now: str(tree) in waiting
    )
    shipped = []
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda i, p, b: shipped.append(i.branch) or ship_intent.Outcome(i, "shipped", "u"),
    )
    lines, _, _ = fix_pass.ship_intents(tmp_path, ["devkit"], fix_cycle.DISPATCH)
    assert shipped == ["agent/d"]
    assert lines[0] == "devkit agent/w -- held: its session is still working in the tree"


def test_an_intent_a_live_session_has_edited_past_is_held(monkeypatch, tmp_path):
    """e89a0224: roguelike #81's tree was committed under a devkit fixer's message with
    the files the person's interactive session there had just begun."""
    trees = [ship_intent.Intent("roguelike", tmp_path / "shared", "worktree-b", "S", "B")]
    trees.append(ship_intent.Intent("devkit", tmp_path / "own", "agent/o", "S", "B"))
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: trees)
    late = {str(tmp_path / "shared"): "src/puddle.ts"}
    monkeypatch.setattr(
        fix_pass.fix_loop, "outran_intent", lambda tree, now: late.get(str(tree), "")
    )
    shipped = []
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda i, p, b: shipped.append(i.branch) or ship_intent.Outcome(i, "shipped", "u"),
    )
    lines, _, _ = fix_pass.ship_intents(tmp_path, ["roguelike", "devkit"], fix_cycle.DISPATCH)
    assert shipped == ["agent/o"]
    assert lines[0] == (
        "roguelike worktree-b -- held: src/puddle.ts changed after the intent was written, "
        "and a session is still at work in the tree"
    )


def test_no_intent_starts_shipping_once_the_ship_budget_is_spent(monkeypatch, tmp_path, capsys):
    """2026-10-07, just after a wake: ibkr_trader #98's ship took 17 minutes and
    data-lake's was still in `ship.py --fix` when the watchdog stopped the pass at 25,
    so it sent no one and wrote no record. A slow ship now costs the intents after it a
    pass's wait, not the whole pass."""
    trees = [
        ship_intent.Intent(project, tmp_path / project, f"agent/{project}", "S", "B")
        for project in ("ibkr_trader", "data-lake", "devkit")
    ]
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: trees)
    elapsed = [0.0]
    shipped = []

    def slow_ship(intent, python, base):
        shipped.append(intent.branch)
        elapsed[0] += 17 * 60
        return ship_intent.Outcome(intent, "shipped", "u")

    monkeypatch.setattr(fix_pass.ship_intent, "ship_one", slow_ship)
    lines, refused, failed = fix_pass.ship_intents(
        tmp_path, [], fix_cycle.DISPATCH, budget=4 * 60, clock=lambda: elapsed[0]
    )
    assert shipped == ["agent/ibkr_trader"]
    assert (refused, failed) == ([], False), "a held intent is neither refused nor failed"
    assert lines[1:] == [
        f"{name} agent/{name} -- held: this pass spent 17 min shipping; the next pass ships it"
        for name in ("data-lake", "devkit")
    ]
    # Said as it starts, so a pass stopped mid-ship leaves the watchdog where it was.
    assert capsys.readouterr().out == "fix-pass: shipping ibkr_trader agent/ibkr_trader\n"


def test_the_ship_budget_leaves_room_for_the_rest_of_the_pass():
    """The steps after shipping are what send anyone: a pass's dispatch half took under
    three minutes on 2026-10-07, so a 17-minute ship started at the budget's last
    second, and that half after it, still finish before the watchdog stops the pass."""
    stop = load_script("scripts/fix-pass-watchdog.py").TIMEOUT.total_seconds()
    assert fix_pass.SHIP_BUDGET_SECONDS + 17 * 60 + 3 * 60 < stop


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


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A projects root with devkit and carameli, every outside call stubbed, and a log of
    what the pass did. Returns the mutable stub table."""
    for name in ("devkit", "carameli"):
        (tmp_path / name).mkdir()
    table = {
        "root": tmp_path,
        "intents": [],
        "failures": [],
        "branches": {"devkit": (True, None), "carameli": (True, None)},
        "backlog": None,
        "pending": [],
        "dispatched": [],
        "merged": [],
        "shipped": [],
        "trees": [],
        "spent": [],
        "friction": [],
        "jobs": [],
        "reopen": [],
        "order": [],
        "release": "",
        "releases": [],
        "memory": None,
        "moved": "",
        "installers": [],
        "installers_code": 0,
        "devkit_fixes": [],
        "dependabot": [],
        "dependabot_notes": [],
        "drift": [],
        "issues": [],
        "migrated": [],
        "upkeep": [],
    }
    # GitHub's Dependabot, the checkouts' default branches and their tracker issues are
    # the machine's own: each step is a table entry, and what it was asked is recorded.
    monkeypatch.setattr(
        fix_pass.fix_dependabot,
        "collect",
        lambda ws, projects, now: (list(table["dependabot"]), list(table["dependabot_notes"])),
    )
    monkeypatch.setattr(
        fix_pass.fix_drift,
        "tend",
        lambda ws, projects, mode: table["upkeep"].append(("drift", mode)) or list(table["drift"]),
    )
    monkeypatch.setattr(
        fix_pass.fix_issues,
        "sweep_green",
        lambda ws, projects, mode: (
            table["upkeep"].append(("issues", mode)) or list(table["issues"])
        ),
    )
    monkeypatch.setattr(
        fix_pass.fix_migrate,
        "tend",
        lambda ws, projects, mode: (
            table["upkeep"].append(("migrate", mode)) or list(table["migrated"])
        ),
    )
    # The machine's real scheduler is never touched: `maintain` re-registers tasks.
    monkeypatch.setattr(
        fix_pass.installers,
        "main",
        lambda argv: table["installers"].append(list(argv)) or table["installers_code"],
    )
    # Nor its disk: a send held by the floor runs `reclaim.py --yes`, which deletes.
    monkeypatch.setattr(fix_pass, "reclaim_disk", lambda capped, journal: None)
    monkeypatch.setattr(fix_pass.fix_send.host_memory, "available_mb", lambda: table["memory"])
    # The machine's real boot: a runner started minutes ago would read every stamped
    # session before it as stopped by a restart.
    monkeypatch.setattr(fix_pass.fix_loop.fix_reports, "booted_at", lambda now=None: None)
    monkeypatch.setattr(fix_pass.fix_send, "code_moved", lambda root: table["moved"])
    monkeypatch.setattr(fix_pass.devkit_project, "known_projects", lambda: ["devkit", "carameli"])
    monkeypatch.setattr(
        fix_pass.ship_intent, "find_intents", lambda root, projects: table["intents"]
    )
    monkeypatch.setattr(ship_step.push_gate, "interpreter", lambda tree: "py")
    monkeypatch.setattr(
        fix_pass.ship_intent, "is_spent", lambda intent: intent.branch in table["spent"]
    )
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda intent, python, base: (
            table["shipped"].append(intent.branch)
            or ship_intent.Outcome(intent, ship_intent.SHIPPED, "u")
        ),
    )
    monkeypatch.setattr(
        fix_pass.menu, "scan", lambda _ws, projects=None: {name: [] for name in projects or []}
    )
    monkeypatch.setattr(
        fix_pass.gate_evidence,
        "collect",
        lambda _ws, found: (
            table["order"].append(("collect", sorted(found))) or list(table["failures"])
        ),
    )
    # The read-back: the trees, the transcripts and the resolutions are all the machine's
    # own, so each is a table entry here. The harness-defect ledger is real, under tmp.
    loop = fix_pass.fix_loop
    monkeypatch.setattr(loop.fix_reports, "read_trees", lambda root, projects: list(table["trees"]))
    monkeypatch.setattr(loop.session_friction, "harvest", lambda *a, **k: list(table["friction"]))
    monkeypatch.setattr(loop.schedule_health, "query", lambda *a, **k: list(table["jobs"]))
    # The hand-made tasks no project claims are read off this PC's scheduler, so on a
    # Windows PC with any (D2R Net Logger, 2026-11-21) each became an open finding here.
    monkeypatch.setattr(loop.project_tasks, "unowned_on_machine", lambda claimed: [])
    monkeypatch.setattr(loop.collectors, "scheduled_tasks", lambda *a, **k: {})
    monkeypatch.setattr(loop.collectors, "status_rows", lambda *a, **k: [])
    monkeypatch.setattr(
        loop.fix_verify,
        "verify",
        lambda *a, **k: loop.fix_verify.Outcome(reopen=list(table["reopen"])),
    )
    monkeypatch.setattr(loop.bg_sessions, "stop_finished", lambda trees, runner: [])
    monkeypatch.setattr(loop, "session_listing", list)
    monkeypatch.setattr(loop.friction_pending, "detector_fixes", lambda gh, git: [])
    monkeypatch.setattr(loop, "devkit_fixes", lambda ctx: tuple(table["devkit_fixes"]))
    monkeypatch.setattr(fix_pass.gate_evidence, "newest_release", lambda _d: "v0.11.22")
    monkeypatch.setattr(
        fix_pass.gate_evidence,
        "collect_default_branches",
        lambda _ws, _projects: dict(table["branches"]),
    )
    monkeypatch.setattr(
        fix_pass.fix_release, "pending_adoptions", lambda root, projects, tag: table["pending"]
    )
    monkeypatch.setattr(
        fix_pass.fix_release,
        "cut_release",
        lambda ws, tag, green, dispatching, now: (
            table["releases"].append((tag, green, dispatching)) or table["release"]
        ),
    )
    monkeypatch.setattr(
        fix_pass.fix_red.fix_backlog,
        "ledger_failure",
        lambda devkit_dir, root, in_flight=None: table["backlog"],
    )
    monkeypatch.setattr(
        fix_pass.fix_send,
        "dispatch",
        lambda decision, root, agent, problem="": (
            table["dispatched"].append((decision.action, agent)) or 0
        ),
    )
    monkeypatch.setattr(
        fix_pass.fix_release,
        "merge_green_adoptions",
        lambda root, projects, journal=None: (
            table["order"].append(("merge", sorted(projects))) or table["merged"]
        ),
    )
    monkeypatch.setattr(fix_pass, "REPO_ROOT", tmp_path / "devkit")
    # `devkit.localE2e` from this world's files, never the committed `projects.toml`.
    monkeypatch.setattr(fix_pass.fix_red, "REPO_ROOT", tmp_path / "devkit")
    return table


def artifact(world) -> str:
    return (world["root"] / "devkit" / fix_pass.ARTIFACT).read_text(encoding="utf-8")


def test_off_writes_one_line_and_touches_nothing(world):
    world["failures"] = [failure()]
    assert fix_pass.run(world["root"], fix_cycle.OFF, "claude-bg", NOW) == 0
    assert "mode=off" in artifact(world)
    assert world["dispatched"] == [] and world["shipped"] == []


def test_a_switched_off_fire_leaves_a_manual_passs_record_alone(world):
    """The scheduled job fires every half hour; during the manual week the record of a
    hand-run pass is what is being read, and an `off` fire has nothing to say over it."""
    fix_pass.run(world["root"], fix_cycle.PLAN, "claude-bg", NOW)
    before = artifact(world)
    assert "mode=plan" in before
    assert fix_pass.run(world["root"], fix_cycle.OFF, "claude-bg", NOW) == 0
    assert artifact(world) == before


def test_every_switched_off_fire_leaves_a_history_line(world):
    """e7fd48ff: with none, twelve hours switched off read exactly like twelve dead."""
    for _ in range(2):
        fix_pass.run(world["root"], fix_cycle.OFF, "claude-bg", NOW)
    path = world["root"] / "devkit" / fix_pass.HISTORY
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows == [{"when": NOW.isoformat(timespec="seconds"), "mode": "off"}] * 2


def test_append_line_keeps_what_was_there(tmp_path):
    fix_pass.append_line("a", tmp_path)
    assert fix_pass.append_line("b", tmp_path).read_text(encoding="utf-8") == "a\nb\n"


def test_the_root_is_trusted_before_any_git_call_and_written_only_by_a_dispatch(
    world, git_trusted, monkeypatch
):
    """5025d284, e1463857: trees an elevated session made are refused to this unelevated
    pass as dubious ownership. Trusted before the ship step, in every mode that runs;
    git's global config is written only by a pass that acts."""
    order = []
    monkeypatch.setattr(fix_pass, "run", lambda *a, **k: order.append(len(git_trusted)) or 0)
    given = str(world["root"])
    root = world["root"].resolve()
    assert fix_pass.main(["--mode", "off", "--root", given]) == 0
    assert git_trusted == [], "a switched-off pass runs no git"
    for mode in ("plan", "dispatch"):
        assert fix_pass.main(["--mode", mode, "--root", given]) == 0
    assert git_trusted == [(root, False), (root, True)]
    assert order == [0, 1, 2], "trusted before the pass runs"


def test_undo_elevated_leftovers_trusts_the_tree_and_heals_the_store(
    tmp_path, git_trusted, store_healed, monkeypatch, capsys
):
    """f8a7d7be: the ship step's commit failed on a pre-commit clone only an elevated
    process could read. A pass that runs heals the store as it trusts the trees, and
    says what it dropped."""
    fix_pass.undo_elevated_leftovers(tmp_path, write=False)
    assert git_trusted == [(tmp_path, False)]
    assert store_healed == [1]
    assert capsys.readouterr().out == "", "nothing dropped, nothing said"
    monkeypatch.setattr(fix_pass.precommit_store, "heal", lambda: ["https://x/hooks@v1 (r)"])
    fix_pass.undo_elevated_leftovers(tmp_path, write=True)
    assert "hooks@v1" in capsys.readouterr().out


def test_a_switched_off_pass_leaves_the_pre_commit_store_alone(world, store_healed):
    assert fix_pass.main(["--mode", "off", "--root", str(world["root"])]) == 0
    assert store_healed == []


def test_plan_writes_the_whole_plan_and_sends_nothing(world):
    world["failures"] = [failure()]
    world["intents"] = [
        ship_intent.Intent("carameli", Path("t"), "agent/i-0919", "S", "B"),
        ship_intent.Intent("carameli", Path("u"), "agent/old-0919", "Old", "B"),
    ]
    world["spent"] = ["agent/old-0919"]
    assert fix_pass.run(world["root"], fix_cycle.PLAN, "claude-bg", NOW) == 0
    text = artifact(world)
    assert "agent/i-0919 -- would ship: S" in text
    assert "agent/old-0919 -- would set aside, already shipped: Old" in text, (
        "a plan says what a dispatch would do, not 'would ship' over merged work"
    )
    assert "would send (dispatch)" in text
    assert world["dispatched"] == [] and world["shipped"] == []


def test_dispatch_ships_intents_sends_fixers_records_them_and_merges_adoptions(world):
    world["failures"] = [failure()]
    world["intents"] = [ship_intent.Intent("carameli", Path("t"), "agent/i-0919", "S", "B")]
    world["merged"] = ["carameli #9 -- merged"]
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "codex", NOW) == 0
    assert world["shipped"] == ["agent/i-0919"]
    assert world["dispatched"] == [(fix_plan.DISPATCH, "codex")]
    ledger = fix_ledger.read_ledger(
        fix_pass.worktree.boxes_root(world["root"]) / fix_ledger.LEDGER_NAME
    )
    assert list(ledger) == [
        fix_ledger.decision_key(fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),)))
    ]
    text = artifact(world)
    assert "sent     carameli #412 -- dispatch" in text
    assert "merged   carameli #9" in text


def test_a_dispatching_pass_brings_every_installer_current_and_a_plan_does_not(world):
    """990856e5: #404 moved the scheduled pass behind its watchdog, and the task went on
    running the pass bare until `installers.py maintain`'s next daily fire. The pass
    merges such changes and fires half-hourly, so a dispatching one applies them; a plan
    writes nothing, the scheduler included."""
    assert fix_pass.run(world["root"], fix_cycle.PLAN, "claude-bg", NOW) == 0
    assert world["installers"] == []
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW) == 0
    assert world["installers"] == [["maintain"]]


def dependabot_failure(project: str = "carameli") -> fix_plan.Failure:
    return failure(
        kind=fix_plan.DEPENDABOT,
        project=project,
        number=0,
        head="",
        sha="",
        title=f"Dependabot in {project}: 1 package(s) with alerts no PR answers",
        signature=(f"{fix_plan.ALERT_ENTRY}urllib3 >= 2.8.0",),
    )


def test_what_dependabot_cannot_do_is_sent_recorded_under_its_source_and_capped(world):
    """ibkr_trader's Dependabot failed 11 of 15 runs and nothing read it. Now it is a
    failure like any other -- and a new kind of dispatch, so it has a daily cap."""
    world["dependabot"] = [dependabot_failure("carameli"), dependabot_failure("devkit")]
    world["dependabot_notes"] = ["data-lake -- Dependabot Updates fails only because ..."]
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW) == 0
    assert len(world["dispatched"]) == 2
    path = fix_pass.worktree.boxes_root(world["root"]) / fix_ledger.LEDGER_NAME
    ledger = fix_ledger.read_ledger(path)
    assert {entry["source"] for entry in ledger.values()} == {fix_plan.DEPENDABOT}
    text = artifact(world)
    assert "dependabot data-lake -- Dependabot Updates fails only because" in text
    world["dependabot"] = [dependabot_failure("sports_betting"), dependabot_failure("photolab")]
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW)
    assert len(world["dispatched"]) == 3, "the fourth of the day waits"
    assert "dependabot daily cap: 3 of 3" in artifact(world)


def test_upkeep_runs_in_every_mode_and_lands_on_the_record(world):
    world["drift"] = [
        "ibkr_trader main -- uv.lock is origin/main's already; main's uv.lock restored"
    ]
    world["issues"] = ["carameli #12 (Nightly) -- would close: green on origin/main at the tip"]
    world["migrated"] = ["carameli -- would upgrade its database to head"]
    assert fix_pass.run(world["root"], fix_cycle.PLAN, "claude-bg", NOW) == 0
    assert world["upkeep"] == [
        ("drift", fix_cycle.PLAN),
        ("issues", fix_cycle.PLAN),
        ("migrate", fix_cycle.PLAN),
    ]
    text = artifact(world)
    assert "drift    ibkr_trader main -- uv.lock is origin/main's already" in text
    assert "issue    carameli #12 (Nightly) -- would close" in text
    assert "migrate  carameli -- would upgrade its database to head" in text


def test_an_upkeep_line_that_failed_is_filed_against_its_checkout(world, tmp_path):
    world["drift"] = ["ibkr_trader main -- uv.lock relocked: FAILED to cut agent/auto/relock-x"]
    world["issues"] = ["carameli #12 (Nightly) -- FAILED to close: HTTP 403"]
    world["migrated"] = ["ibkr_trader -- FAILED to upgrade its database: DuplicateTable"]
    journal = fix_pass.Journal(tmp_path)
    ctx = fix_pass.context(world["root"], fix_cycle.DISPATCH, NOW)
    upkeep = fix_pass.tend(world["root"], ctx, journal, [])
    assert upkeep == (world["drift"], world["issues"], world["migrated"], [])
    assert [(f.kind, f.project) for f in journal.findings] == [
        ("drift-failed", "ibkr_trader"),
        ("issue-close-failed", "carameli"),
        ("migrate-failed", "ibkr_trader"),
    ]


def test_a_gated_project_reaches_no_revert_and_a_failed_one_is_filed(world, monkeypatch, tmp_path):
    """The step is in the pass for every project; `fix_revert.tend` is what stops short."""
    red = failure(kind=fix_plan.BRANCH, project="carameli")
    asked = []
    lines = ["carameli abc1234 -- FAILED to cut agent/revert-abc1234 off origin/main"]
    monkeypatch.setattr(
        fix_pass.fix_revert, "tend", lambda ctx, failures, journal: asked.append(failures) or lines
    )
    journal = fix_pass.Journal(tmp_path)
    ctx = fix_pass.context(world["root"], fix_cycle.DISPATCH, NOW)
    assert ctx.direct == frozenset()
    assert fix_pass.tend(world["root"], ctx, journal, [red])[3] == lines
    assert asked == [[red]]
    assert ("revert-failed", "carameli") in [(f.kind, f.project) for f in journal.findings]


def test_the_pass_reads_which_projects_are_direct_once_and_decides_with_them(world, tmp_path):
    (tmp_path / "carameli" / ".devkit.toml").write_text(
        '[delivery]\nflow = "direct"\n', encoding="utf-8"
    )
    ctx = fix_pass.context(world["root"], fix_cycle.PLAN, NOW)
    assert ctx.direct == frozenset({"carameli"})
    conflict = (fix_plan.CONFLICT,)
    base = failure(kind=fix_plan.BRANCH, number=0, signature=("tests/test_x.py::t",))
    held = failure(number=2, signature=conflict)
    _, go, _, _ = fix_pass.decide([base, held], True, "v0.11.22", [], (), ctx.direct)
    assert fix_plan.RESOLVE in [decision.action for decision in go]
    _, gated, held_lines, _ = fix_pass.decide([base, held], True, "v0.11.22", [], ())
    assert fix_plan.RESOLVE not in [decision.action for decision in gated]
    assert held_lines, "a gated project's resolver waits for its base, as it always has"


def _direct(tree: Path, branch: str = "agent/d") -> ship_intent.Intent:
    return ship_intent.Intent("roguelike", tree, branch, "S", "B", direct=True)


def test_the_ship_step_leaves_a_direct_intent_to_the_ship_task(monkeypatch, tmp_path):
    """Two shippers of one intent is what lost a push on 2026-09-29 (babfee68)."""
    mine = ship_intent.Intent("carameli", tmp_path / "gated", "agent/g", "S", "B")
    theirs = _direct(tmp_path / "direct")
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: [theirs, mine])
    monkeypatch.setattr(fix_pass.ship_intent, "stored_refusal", lambda intent: None)
    shipped = []
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda i, p, b: shipped.append(i.branch) or ship_intent.Outcome(i, "shipped", "u"),
    )
    lines, refused, failed = fix_pass.ship_intents(tmp_path, [], fix_cycle.DISPATCH)
    assert shipped == ["agent/g"] and not refused and not failed
    assert "roguelike agent/d -- the ship task has it (devkit-ship)" in lines


def test_a_refusal_the_ship_task_stored_still_sends_a_fixer(monkeypatch, tmp_path):
    """The ship task sends no one, so the pass turns what it stored into a failure, with no
    second commit attempt in the tree."""
    tree = tmp_path / "direct"
    (tree / "logs").mkdir(parents=True)
    one = _direct(tree)
    ship_intent.write_state(
        tree,
        {
            "stage": ship_intent.REFUSED,
            "step": "commit",
            "output": "[devkit branch policy] commit blocked on protected branch 'main'",
            "intent": one.digest,
            "tree": ship_intent._digest(""),
        },
    )
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: [one])
    monkeypatch.setattr(
        fix_pass.ship_intent, "run_quiet", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")
    )
    monkeypatch.setattr(
        fix_pass.ship_step.ship_intent,
        "stored_refusal",
        lambda intent: ship_intent.still_refused(intent, ship_intent.read_state(tree), ""),
    )
    monkeypatch.setattr(
        fix_pass.ship_intent, "ship_one", lambda *a: pytest.fail("the ship task's to retry")
    )
    lines, refused, failed = fix_pass.ship_intents(tmp_path, [], fix_cycle.DISPATCH)
    assert [f.kind for f in refused] == [fix_plan.COMMIT] and not failed
    assert refused[0].tree == str(tree) and "refused" in lines[0]


def test_a_plan_pass_writes_nothing_for_a_stored_refusal(monkeypatch, tmp_path):
    """`refusal_failure` writes evidence into the tree, and a plan writes nothing."""
    one = _direct(tmp_path / "direct")
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: [one])
    monkeypatch.setattr(fix_pass.ship_intent, "is_spent", lambda intent: False)
    monkeypatch.setattr(
        fix_pass.ship_intent, "stored_refusal", lambda i: pytest.fail("a plan reads no tree")
    )
    lines, refused, _ = fix_pass.ship_intents(tmp_path, [], fix_cycle.PLAN)
    assert lines == ["roguelike agent/d -- would ship: S"] and not refused


def test_a_failed_installer_is_filed_for_the_devkit_session(world, monkeypatch, tmp_path):
    """55655d1a: the finding cites a copy of `installers.log`, not the file itself --
    every later `installers.py` run rewrites that, and the evidence went with it."""
    monkeypatch.setattr(fix_pass.installers.sweep, "source_checkout", lambda root: tmp_path)
    artifact = tmp_path / "logs" / "installers.log"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("install-x.py: failed -- Access is denied\n", encoding="utf-8")
    world["installers_code"] = 2
    journal = fix_pass.Journal(tmp_path)
    assert fix_pass.refresh_installers(journal) == 2
    (finding,) = journal.findings
    assert finding.kind == "installer-failed" and finding.project == "devkit"
    kept = Path(finding.evidence)
    assert kept != artifact and kept.parent == tmp_path / "logs" / "findings"
    artifact.write_text("rewritten by the next run\n", encoding="utf-8")
    assert "Access is denied" in kept.read_text(encoding="utf-8")
    world["installers_code"] = 1  # stale, and repaired: nothing to file
    assert fix_pass.refresh_installers(journal) == 1
    assert len(journal.findings) == 1


def _disk_held(free_mb: int = 7930) -> list:
    return [(object(), fix_pass.job_claims.disk_refusal(free_mb))]


def test_a_send_held_for_disk_runs_the_machine_reclaim(tmp_path):
    """e41a8eac, 459923c3: productivity-tracker #43 and the devkit session filed about it
    were held for disk for 14 hours, and nothing freed any."""
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "freed 3.1 GB\n", "")

    journal = fix_pass.Journal(tmp_path)
    assert fix_pass.reclaim_disk(_disk_held(), journal, run) == 0
    ((argv, kwargs),) = calls
    assert argv[1:] == [str(fix_pass.RECLAIM_SCRIPT), "--yes", "--keep-stacks"]
    assert kwargs["timeout"] == fix_pass.RECLAIM_SECONDS
    assert (tmp_path / fix_pass.RECLAIM_ARTIFACT).read_text(encoding="utf-8") == "freed 3.1 GB\n"
    assert journal.findings == []


def test_a_medium_tier_held_for_disk_runs_the_machine_reclaim(tmp_path):
    """52d87dcd: no send was held while devkit's medium-tier red waited three days on a
    drive 33 MB under the floor, so the reclaim and its person's step never ran."""
    calls = []
    said = "\n".join(["  free disk   8.5 -> 8.6 GB", f"  {fix_pass.STAGING_SAID} --"])

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, said, "")

    journal = fix_pass.Journal(tmp_path)
    assert fix_pass.reclaim_disk([], journal, run, lambda root: ["devkit"]) == 0
    assert len(calls) == 1
    assert [f.kind for f in journal.findings] == ["disk-held"]


def test_the_medium_tier_hold_is_read_off_the_devkit_checkout(tmp_path):
    seen = []

    def run(*args, **kwargs):
        pytest.fail("nothing was held for disk")

    journal = fix_pass.Journal(tmp_path)
    assert fix_pass.reclaim_disk([], journal, run, lambda root: seen.append(root) or []) is None
    assert seen == [journal.devkit_dir]


def test_no_disk_hold_runs_no_reclaim(tmp_path):
    def run(*args, **kwargs):
        pytest.fail("nothing was held for disk")

    journal = fix_pass.Journal(tmp_path)
    assert fix_pass.reclaim_disk([], journal, run) is None
    assert fix_pass.reclaim_disk([(object(), "held for memory: 900 MB free")], journal, run) is None
    assert not (tmp_path / fix_pass.RECLAIM_ARTIFACT).exists()


def test_held_for_disk_reads_only_the_disk_floor_refusal():
    assert fix_pass.held_for_disk(_disk_held())
    assert not fix_pass.held_for_disk([])
    assert not fix_pass.held_for_disk([(object(), "held for memory: 900 MB free")])


def test_a_reclaim_that_fails_is_filed_with_its_output(tmp_path):
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "  [failed] search index\n")

    journal = fix_pass.Journal(tmp_path)
    assert fix_pass.reclaim_disk(_disk_held(), journal, run) == 1
    (finding,) = journal.findings
    assert finding.kind == "reclaim-failed" and finding.project == "devkit"
    assert "search index" in Path(finding.evidence).read_text(encoding="utf-8")


def test_staging_the_reclaim_may_not_delete_is_a_persons_step(tmp_path):
    """3c6b8b90: the floor held a day on 5.7 GB in C:\\$GetCurrent, which reclaim.py may not
    delete and no elevated verb safely can: the finding names the step and awaits a person."""
    reclaim = load_script("scripts/reclaim.py")
    (tmp_path / "$GetCurrent").mkdir()
    (tmp_path / "$GetCurrent" / "media.esd").write_bytes(b"x" * 2048)
    said = "\n".join(["  free disk   7.8 -> 7.0 GB", *reclaim.staging_verdict(tmp_path)])

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, said, "")

    journal = fix_pass.Journal(tmp_path)
    assert fix_pass.reclaim_disk(_disk_held(), journal, run) == 0
    (finding,) = journal.findings
    assert finding.kind == "disk-held" and finding.project == "devkit"
    assert finding.detail == fix_pass.STAGING_DETAIL
    assert "cleanmgr /d C:" in finding.detail and "GB" not in finding.detail
    triage = fix_pass.fix_loop.fix_findings.triage
    assert triage.PERSON_STEP in finding.detail
    assert "$GetCurrent" in Path(finding.evidence).read_text(encoding="utf-8")


def test_a_reclaim_that_hangs_is_a_failure_not_a_crash(tmp_path):
    def run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    journal = fix_pass.Journal(tmp_path)
    assert fix_pass.reclaim_disk(_disk_held(), journal, run) == 1
    assert "did not finish" in (tmp_path / fix_pass.RECLAIM_ARTIFACT).read_text(encoding="utf-8")
    assert [f.kind for f in journal.findings] == ["reclaim-failed"]


def test_a_pass_whose_code_moved_under_it_sends_no_one_and_asks_to_be_rerun(world, monkeypatch):
    """carameli #395 went to a devkit session because #407, which reroutes it, merged
    21s after the watchdog fast-forwarded the checkout: the pass routed with old code."""
    monkeypatch.setenv(fix_pass.WINDOW_ENV, "1500")
    world["failures"] = [failure()]
    world["moved"] = "be69035aa..6276e81bb"
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW) == 75
    assert world["dispatched"] == []
    assert "held     carameli #412 -- devkit's scripts/ moved be69035aa..6276e81bb" in artifact(
        world
    )


def test_a_moved_pass_asks_for_a_rerun_only_of_the_watchdog_that_reruns_it():
    """50dfb707: a click on *Agent: Fix What Is Red* merged devkit's own release PR, held
    every decision as moved, and exited 75 -- which `log-wrap` filed as the task failing,
    with a cause that only pointed at the record. Only the watchdog reruns on it; to any
    other caller the held lines are the report, and a step that failed still says so."""
    watched = {fix_pass.WINDOW_ENV: "1500"}
    assert fix_pass.exit_code("a..b", 0, failed_steps=False, env=watched) == 75
    assert fix_pass.exit_code("a..b", 0, failed_steps=False, env={}) == 0
    assert fix_pass.exit_code("a..b", 0, failed_steps=True, env={}) == 1
    assert fix_pass.exit_code("", 0, failed_steps=False, env=watched) == 0
    assert fix_pass.exit_code("", 2, failed_steps=True, env={}) == 2


def test_plan_mode_never_asks_whether_the_code_moved(world, monkeypatch):
    monkeypatch.setattr(fix_pass.fix_send, "code_moved", lambda root: pytest.fail("fetched"))
    world["failures"] = [failure()]
    assert fix_pass.run(world["root"], fix_cycle.PLAN, "claude-bg", NOW) == 0


def test_hold_if_moved_holds_every_decision_behind_the_range(monkeypatch, tmp_path):
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    earlier = (decision, "already held")
    monkeypatch.setattr(fix_pass.fix_send, "code_moved", lambda root: "")
    ctx = _ctx(tmp_path)
    assert fix_pass.fix_send.hold_if_moved([decision], [earlier], ctx) == (
        [decision],
        [earlier],
        "",
    )
    monkeypatch.setattr(fix_pass.fix_send, "code_moved", lambda root: "aaa..bbb")
    go, held, moved = fix_pass.fix_send.hold_if_moved([decision], [earlier], ctx)
    assert go == [] and moved == "aaa..bbb"
    assert held == [earlier, (decision, "devkit's scripts/ moved aaa..bbb mid-pass; rerun")]


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


@pytest.fixture
def static(tmp_path):
    """A static checkout on `main`, its origin, and an author who pushes to it."""
    origin, author, static = tmp_path / "origin.git", tmp_path / "author", tmp_path / "devkit"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", str(origin), str(author))
    for key, value in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(author, "config", key, value)
    _git(author, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    (author / "scripts").mkdir()
    (author / "scripts" / "route.py").write_text("OLD = 1\n", encoding="utf-8")
    _git(author, "add", ".")
    _git(author, "commit", "-m", "one")
    _git(author, "push", "origin", "main")
    _git(tmp_path, "clone", str(origin), str(static))
    _git(static, "remote", "set-head", "origin", "main")
    return author, static


def _push(author: Path, path: str) -> None:
    (author / path).parent.mkdir(parents=True, exist_ok=True)
    (author / path).write_text("NEW = 2\n", encoding="utf-8")
    _git(author, "add", ".")
    _git(author, "commit", "-m", f"change {path}")
    _git(author, "push", "origin", "main")


def test_code_moved_names_the_range_only_when_scripts_changed_upstream(static):
    author, checkout = static
    assert fix_pass.fix_send.code_moved(checkout) == "", "current"
    _push(author, "README.md")
    assert fix_pass.fix_send.code_moved(checkout) == "", "a docs-only merge routes nothing"
    _push(author, "scripts/route.py")
    old = _git(checkout, "rev-parse", "HEAD")[:9]
    new = _git(author, "rev-parse", "HEAD")[:9]
    assert fix_pass.fix_send.code_moved(checkout) == f"{old}..{new}"


def test_code_moved_sees_a_fast_forward_made_under_a_running_pass(static, monkeypatch):
    """0b9c6b88: the reconcile job fast-forwarded the static checkout 39s before `send`,
    so HEAD equalled origin while the modules in memory were the pre-#416 ones, and the
    pass crashed on the bug the fast-forward had just brought the fix for."""
    monkeypatch.setattr(fix_pass.fix_send, "LOADED_FROM", {})
    author, checkout = static
    fix_pass.fix_send.pin_loaded(checkout)
    old = _git(checkout, "rev-parse", "HEAD")[:9]
    _push(author, "scripts/route.py")
    _git(checkout, "pull", "--ff-only", "--quiet")  # what reconcile does every 15 minutes
    new = _git(checkout, "rev-parse", "HEAD")[:9]
    assert fix_pass.fix_send.code_moved(checkout) == f"{old}..{new}"


def test_code_moved_leaves_a_branch_of_its_own_and_a_linked_worktree_alone(static, tmp_path):
    author, checkout = static
    _push(author, "scripts/route.py")
    for key, value in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(checkout, "config", key, value)
    _git(checkout, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    (checkout / "local.txt").write_text("x\n", encoding="utf-8")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-m", "local work")
    assert fix_pass.fix_send.code_moved(checkout) == "", "not an ancestor: someone's branch"
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    assert fix_pass.fix_send.code_moved(linked) == ""
    assert fix_pass.fix_send.code_moved(tmp_path / "missing") == "", "a git failure is no move"


def _linked(checkout: Path, tmp_path: Path) -> Path:
    """A linked worktree of `checkout` on a branch with a commit of its own."""
    for key, value in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(checkout, "config", key, value)
    _git(checkout, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    linked = tmp_path / "linked"
    _git(checkout, "worktree", "add", "-b", "dev", str(linked))
    (linked / "notes.txt").write_text("x\n", encoding="utf-8")
    _git(linked, "add", ".")
    _git(linked, "commit", "-m", "work of its own")
    return linked


def test_stale_tree_names_what_a_linked_worktree_lacks_of_origins_scripts(static, tmp_path):
    """c335743e / ecff4199: a pass run from `wobbly-snuggling-sunset`, a `claude --worktree`
    tree two days behind main, dispatched a fixer at two groups awaiting a person -- its
    code predated `awaiting_person`, and `code_moved` judges no linked worktree."""
    author, checkout = static
    linked = _linked(checkout, tmp_path)
    assert fix_pass.fix_send.stale_tree(linked) == "", "current"
    _push(author, "README.md")
    assert fix_pass.fix_send.stale_tree(linked) == "", "a docs-only merge routes nothing"
    fork = _git(linked, "rev-parse", "HEAD~1")[:9]
    _push(author, "scripts/route.py")
    tip = _git(author, "rev-parse", "HEAD")[:9]
    assert fix_pass.fix_send.stale_tree(linked) == f"{fork}..{tip}"
    assert fix_pass.fix_send.stale_tree(checkout) == "", "the static checkout is code_moved's"
    assert fix_pass.fix_send.stale_tree(tmp_path / "missing") == "", "a git failure is not stale"


def test_origin_tip_is_green_where_green_exists(static):
    """The checkout follows `green`. Read off `main`, the pass would see its own code as
    moved on every pass `main` is ahead of its last green commit, and hold every send."""
    author, checkout = static
    head = _git(author, "rev-parse", "HEAD")
    _git(author, "push", "--quiet", "origin", f"{head}:refs/heads/green")
    _push(author, "scripts/route.py")
    assert fix_pass.fix_send.origin_tip(fix_pass.sweep.git_for(checkout)) == head


def test_origin_tip_and_scripts_range_read_origin_after_a_fetch(static, tmp_path):
    author, checkout = static
    git = fix_pass.fix_send.sweep.git_for(checkout)
    old = _git(checkout, "rev-parse", "HEAD")
    _push(author, "scripts/route.py")
    new = _git(author, "rev-parse", "HEAD")
    assert fix_pass.fix_send.origin_tip(git) == new, "fetched, not the stale ref"
    assert fix_pass.fix_send.scripts_range(git, old, new) == f"{old[:9]}..{new[:9]}"
    assert fix_pass.fix_send.scripts_range(git, new, new) == ""
    assert fix_pass.fix_send.origin_tip(fix_pass.fix_send.sweep.git_for(tmp_path)) == ""


def test_a_dispatch_from_a_stale_worktree_runs_as_a_plan(monkeypatch, capsys):
    monkeypatch.setattr(fix_pass.fix_send, "stale_tree", lambda root: "aaa..bbb")
    assert fix_pass.fix_send.dispatch_mode(fix_cycle.DISPATCH, Path("tree")) == fix_cycle.PLAN
    why = capsys.readouterr().err
    assert "aaa..bbb" in why and "devkit checkout" in why
    monkeypatch.setattr(fix_pass.fix_send, "stale_tree", lambda root: pytest.fail("fetched"))
    assert fix_pass.fix_send.dispatch_mode(fix_cycle.PLAN, Path("tree")) == fix_cycle.PLAN
    monkeypatch.setattr(fix_pass.fix_send, "stale_tree", lambda root: "")
    assert fix_pass.fix_send.dispatch_mode(fix_cycle.DISPATCH, Path("tree")) == fix_cycle.DISPATCH
    assert capsys.readouterr().err == ""


def test_the_cli_run_from_a_stale_worktree_plans_and_says_why(monkeypatch, tmp_path, capsys):
    (tmp_path / ".devkit-machine.json").write_text(
        '{"devkit.fixPass": "dispatch"}', encoding="utf-8"
    )
    seen = []
    monkeypatch.setattr(fix_pass, "run", lambda ws, mode, launch, **k: seen.append(mode) or 0)
    monkeypatch.setattr(fix_pass.fix_send, "stale_tree", lambda root: "aaa..bbb")
    assert fix_pass.main(["--root", str(tmp_path)]) == 0
    assert seen == [fix_cycle.PLAN]
    assert "aaa..bbb" in capsys.readouterr().err


def test_a_second_pass_sends_nothing_at_the_same_failure(world):
    world["failures"] = [failure()]
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW)
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW)
    assert len(world["dispatched"]) == 1
    assert "already dispatched" in artifact(world)


def test_while_the_harness_is_red_only_one_devkit_session_goes(world):
    """carameli #2 is red beside a vendored lint finding, which the red harness explains."""
    world["failures"] = [
        failure(project="carameli", number=1, signature=VENDORED),
        failure(
            project="carameli", number=2, signature=("lint scripts/hooks/stop.py", "tests/t.py::a")
        ),
    ]
    world["branches"]["devkit"] = (False, red_main())
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW) == 0
    assert world["dispatched"] == [(fix_plan.UPSTREAM, "claude-bg")]
    text = artifact(world)
    assert "harness  RED" in text and "held     carameli #2" in text


def red_main(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.BRANCH,
        "project": "devkit",
        "number": 0,
        "head": "",
        "base": "main",
        "sha": "fb17a310",
        "run_id": "55",
        "workflow": "PR Gate",
        "url": "u/55",
        "reason": "",
        # Not the PR helper's id: the same id in two projects is a shared signature,
        # which is harness by classification and a different test's subject.
        "signature": ("tests/test_devkit.py::t",),
    }
    base.update(fields)
    return failure(**base)


def test_a_red_devkit_main_sends_one_devkit_session_and_the_unrelated_project_fixer(world):
    """The first manual pass held four carameli PRs behind a red devkit main and sent
    nobody at the main, because the red was a reason and not a failure. Then, made a
    failure, it held every project behind it: agent-terminal's own red sat for hours
    behind an unrelated devkit red, though a project's gate pins a devkit tag and a red
    main cannot reach it. A project red on nothing the harness is red on goes too."""
    world["failures"] = [failure(number=2)]
    world["branches"]["devkit"] = (False, red_main())
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW) == 0
    assert world["dispatched"] == [(fix_plan.UPSTREAM, "claude"), (fix_plan.DISPATCH, "claude")]
    text = artifact(world)
    assert "harness  RED -- 1 harness failure(s) open; devkit's default-branch gate is red" in text
    assert "upstream devkit origin/main" in text
    assert "sent     carameli #2 -- dispatch" in text
    assert "sent     devkit origin/main -- upstream" in text


def test_a_red_devkit_main_holds_the_project_red_on_what_main_is_red_on(world):
    """Not the same signature, which would be shared and so the harness's own: one entry
    in common is enough for the red harness to be a cause."""
    both = ("tests/test_devkit.py::t", "tests/test_x.py::t")
    world["failures"] = [failure(number=2, signature=both)]
    world["branches"]["devkit"] = (False, red_main())
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW) == 0
    assert world["dispatched"] == [(fix_plan.UPSTREAM, "claude")]
    assert (
        "held     carameli #2 -- held until the harness is clean: carameli is red on "
        "tests/test_devkit.py::t, as the harness is"
    ) in artifact(world)


def test_an_untagged_release_commits_red_main_sends_no_session_at_it(world):
    """Between the release merge and its tag, main is red by construction: the pass sends
    no session at a test the tag will fix, and holds no unrelated project behind it."""
    world["failures"] = [failure(number=2)]
    world["branches"]["devkit"] = (
        False,
        red_main(signature=("tests/test_new_project.py::" + fix_plan.RELEASE_TEST,)),
    )
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW) == 0
    assert world["dispatched"] == [(fix_plan.DISPATCH, "claude")]
    text = artifact(world)
    assert "harness  RED" in text and "sent     carameli #2" in text
    assert "skip     devkit origin/main -- red by construction" in text


def test_collect_red_gathers_prs_and_default_branches_and_the_backlog_is_read_apart(world):
    """The backlog is read on its own: a collect step that raises must still leave the
    devkit session something to be sent at, since the crash is on that backlog."""
    backlog = failure(kind=fix_plan.LEDGER, project="devkit", number=0, head="")
    world["failures"] = [failure(number=2)]
    world["branches"] = {"devkit": (False, red_main()), "carameli": (True, None)}
    world["backlog"] = backlog
    failures, green, unread = fix_pass.fix_red.collect_red(
        world["root"], ["devkit", "carameli"], []
    )
    assert [f.kind for f in failures] == [fix_plan.PR, fix_plan.BRANCH]
    assert green is False and unread == []
    assert fix_pass.fix_red.backlog_failure(world["root"]) == backlog


def test_collect_red_reads_every_local_tier(world, monkeypatch):
    """A medium tier red and a runtime health red reach the pass by the road a local
    end-to-end red takes."""
    results = fix_pass.fix_red.e2e_results
    world["failures"], world["branches"] = [], {}
    asked = []

    def collect(_checkouts, _projects, _git_for, root=None, tier=results.E2E):
        asked.append(tier)
        return [failure(kind=fix_plan.LOCAL, workflow=tier.workflow)]

    monkeypatch.setattr(results, "collect", collect)
    failures, _, _ = fix_pass.fix_red.collect_red(world["root"], ["carameli"], [])
    assert asked == [results.E2E, results.MEDIUM, results.HEALTH]
    assert [f.workflow for f in failures] == [
        "Local E2E",
        fix_plan.MEDIUM_TIER,
        fix_plan.RUNTIME_HEALTH,
    ]


def test_an_unreadable_devkit_main_is_re_gated_and_holds_nothing_meanwhile(world, monkeypatch):
    """What left six PRs stale: every merge to devkit main was the auto-merge workflow's,
    whose push raises no event, so no gate ever ran at the tip. The harness read RED on
    "could not be read" on every pass, forever, and held every project PR behind it."""
    regated = []
    monkeypatch.setattr(
        fix_pass.fix_red,
        "regate",
        lambda project_dir: regated.append(project_dir.name) or (True, "main -- gate re-run"),
    )
    world["failures"] = [failure(number=2)]
    world["branches"] = {"devkit": (None, None), "carameli": (None, None)}
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW) == 0
    assert regated == ["devkit", "carameli"]
    text = artifact(world)
    assert "regate   devkit main -- gate re-run" in text
    assert "harness  clean" in text and "could not be read" not in text
    assert world["dispatched"] == [(fix_plan.DISPATCH, "claude")], "carameli #2 is not held"


def test_a_regate_that_failed_leaves_the_harness_unreadable(world, monkeypatch):
    monkeypatch.setattr(
        fix_pass.fix_red, "regate", lambda _d: (False, "main -- FAILED to re-run the gate: x")
    )
    world["failures"] = [failure(number=2)]
    world["branches"]["devkit"] = (None, None)
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW) == 0
    text = artifact(world)
    assert "regate   devkit main -- FAILED" in text and "could not be read" in text
    assert "sent     carameli #2" in text, "an unreadable main explains no project's own red"


def test_plan_mode_only_says_it_would_re_gate(world, monkeypatch):
    monkeypatch.setattr(fix_pass.fix_red, "regate", lambda _d: pytest.fail("plan re-gated"))
    world["branches"]["devkit"] = (None, None)
    fix_pass.run(world["root"], fix_cycle.PLAN, "claude", NOW)
    assert "regate   devkit -- would re-run the gate" in artifact(world)


def test_the_ledgers_open_backlog_rides_in_the_devkit_session(world):
    """Every entry on the harness-defect ledger is a devkit defect, so an open backlog
    goes to the one devkit session -- alone, when nothing else is harness-shaped. It
    is not a reason to hold the projects: one unresolved hook event anywhere was
    holding every project fixer."""
    world["failures"] = [failure(number=2)]
    world["backlog"] = failure(
        kind=fix_plan.LEDGER,
        project="devkit",
        number=0,
        head="",
        workflow="harness ledger",
        signature=("scheduled-job-failed devkit [84ada64c] x1",),
    )
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW) == 0
    assert world["dispatched"] == [(fix_plan.UPSTREAM, "claude"), (fix_plan.DISPATCH, "claude")]
    text = artifact(world)
    assert "harness  clean" in text
    assert "upstream devkit ledger -- harness-shaped in 1 checkout(s) (devkit)" in text
    assert "sent     carameli #2 -- dispatch" in text and "held" not in text


def test_a_projects_red_main_is_a_project_failure_sent_once_the_harness_is_clean(world):
    world["branches"]["carameli"] = (False, red_main(project="carameli"))
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW) == 0
    assert world["dispatched"] == [(fix_plan.DISPATCH, "claude")]
    assert "harness  clean" in artifact(world)
    assert "sent     carameli origin/main -- dispatch" in artifact(world)


def test_a_refused_commit_is_a_failure_the_pass_sends_at_the_same_worktree(
    world, monkeypatch, tmp_path
):
    tree = tmp_path / "carameli" / ".claude" / "worktrees" / "i"
    tree.mkdir(parents=True)
    one = ship_intent.Intent("carameli", tree, "agent/i-0919", "S", "B")
    world["intents"] = [one]
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda intent, python, base: ship_intent.Outcome(intent, ship_intent.REFUSED, "commit: no"),
    )
    ship_intent.write_state(
        tree, {"stage": ship_intent.REFUSED, "step": "commit", "output": "detect secrets Failed"}
    )
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW) == 0
    assert world["dispatched"] == [(fix_plan.DISPATCH, "claude-bg")]
    assert "carameli agent/i-0919 -- dispatch" in artifact(world)


def test_a_session_that_failed_to_open_is_the_exit_code_not_recorded_and_filed(world, monkeypatch):
    world["failures"] = [failure()]
    monkeypatch.setattr(fix_pass.fix_send, "dispatch", lambda *a, **k: 1)
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW) == 1
    assert (
        fix_ledger.read_ledger(fix_pass.worktree.boxes_root(world["root"]) / fix_ledger.LEDGER_NAME)
        == {}
    )
    text = artifact(world)
    assert "FAILED to dispatch" in text
    assert "filed    carameli dispatch-failed: carameli #412" in text


def test_a_dispatch_refused_as_untrusted_files_the_checkouts_person_step(world, monkeypatch):
    """10a9810d: productivity-tracker's dispatch was refused with "Workspace not trusted",
    filed as that problem's failed dispatch beside the dead session's own group. One
    group per checkout, awaiting the person who trusts it, whichever path saw it."""
    world["failures"] = [failure()]

    def refused(*_args, **_kwargs):
        print("Workspace not trusted. Run `claude` in C:\\x once and accept it.", file=sys.stderr)
        return 1

    monkeypatch.setattr(fix_pass.fix_send, "dispatch", refused)
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW) == 1
    text = artifact(world)
    assert "FAILED to dispatch" not in text and "dispatch-failed" not in text
    assert f"refused, its checkout untrusted ({fix_pass.fix_loop.UNTRUSTED_KIND} filed)" in text
    detail = fix_pass.fix_loop.untrusted_detail(world["root"] / "carameli")
    assert f"filed    carameli {fix_pass.fix_loop.UNTRUSTED_KIND}: {detail[:40]}" in text


def test_an_update_is_one_gh_call_and_no_session(monkeypatch, tmp_path):
    calls = []

    def gh_for(project_dir):
        def gh(*args):
            calls.append((project_dir.name, args))
            code = 0 if args[2] == "379" else 1
            return subprocess.CompletedProcess(args, code, "", "GraphQL: merge conflict")

        return gh

    monkeypatch.setattr(fix_pass.fix_send.sweep, "gh_for", gh_for)
    monkeypatch.setattr(fix_pass.fix_prs, "dispatch_pr", lambda *a: pytest.fail("no session"))
    monkeypatch.setattr(fix_pass.fix_prs, "dispatch_fresh", lambda *a: pytest.fail("no session"))
    behind = failure(number=379, behind=True)
    assert (
        fix_pass.fix_send.dispatch(
            fix_plan.Decision(fix_plan.UPDATE, "n", (behind,)), tmp_path, "claude"
        )
        == 0
    )
    assert calls == [("carameli", ("pr", "update-branch", "379"))]
    stuck = failure(number=381, behind=True)
    assert fix_pass.fix_send.update_branch(stuck, tmp_path) == fix_pass.EXIT_FAILED, (
        "GitHub refuses to update a conflicted branch; the next pass reads it as a conflict"
    )


def test_a_conflict_only_github_reports_is_merged_and_pushed_without_gh(monkeypatch, tmp_path):
    """#538: GitHub said `CONFLICTING` and would refuse `update-branch` on that verdict,
    while git merged it cleanly; the pass pushes git's merge as a fast-forward."""
    calls, envs = [], {}

    def git(*args, env=None):
        calls.append(args)
        envs[args[0]] = env
        out = {"merge-tree": "tree9\n", "commit-tree": "merge9\n"}.get(args[0], "tip1\n")
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(fix_pass.fix_send.sweep, "git_for", lambda _p: git)
    monkeypatch.setattr(fix_pass.fix_send.sweep, "gh_for", lambda _p: pytest.fail("no gh"))
    phantom = failure(number=538, head="agent/x", sha="ccf68d7", behind=True, merges_clean=True)
    assert fix_pass.fix_send.update_branch(phantom, tmp_path) == fix_pass.EXIT_OK
    base = "refs/remotes/origin/main"
    assert ("merge-tree", "--write-tree", base, "ccf68d7") in calls
    made = next(c for c in calls if c[0] == "commit-tree")
    assert made[:6] == ("commit-tree", "tree9", "-p", "ccf68d7", "-p", base)
    assert calls[-1] == ("push", "--quiet", "origin", "merge9:refs/heads/agent/x")
    # The push gate ran the whole suite over the checkout's working copy, not the merge,
    # and #538's push came back failed after six minutes in it.
    assert "devkit-push-gate" in envs["push"]["SKIP"].split(",")


def test_a_clean_merge_that_cannot_be_pushed_or_made_is_a_failed_update(monkeypatch, tmp_path):
    """A head pushed to meanwhile refuses the fast-forward, and the base moving into a
    real conflict leaves no tree; either is an update that did not happen."""
    phantom = failure(number=538, head="agent/x", sha="ccf68d7", behind=True, merges_clean=True)

    def git_failing(step):
        def git(*args, env=None):
            out = {"merge-tree": "tree9\n", "commit-tree": "merge9\n"}.get(args[0], "tip1\n")
            return subprocess.CompletedProcess(args, 1 if args[0] == step else 0, out, "rejected")

        return git

    for step in ("merge-tree", "commit-tree", "push"):
        monkeypatch.setattr(fix_pass.fix_send.sweep, "git_for", lambda _p, s=step: git_failing(s))
        assert fix_pass.fix_send.push_clean_merge(phantom, tmp_path) == fix_pass.EXIT_FAILED, step


def test_an_update_that_fails_because_the_pr_just_closed_is_not_a_failure(monkeypatch, tmp_path):
    """The pass filed "update-failed #390" 27 seconds after #390 closed, and a sweep spent
    2 calls finding that out. A failed update re-reads the PR before anything is filed."""

    def gh_for(_project_dir):
        def gh(*args):
            if args[:2] == ("pr", "view"):
                return subprocess.CompletedProcess(args, 0, '{"state": "MERGED"}', "")
            return subprocess.CompletedProcess(args, 1, "", "GraphQL: not open")

        return gh

    monkeypatch.setattr(fix_pass.fix_send.sweep, "gh_for", gh_for)
    assert fix_pass.fix_send.update_branch(failure(number=390, behind=True), tmp_path) == 0


def _view_says(monkeypatch, done: subprocess.CompletedProcess) -> list:
    """`gh pr view` answers `done` from every checkout; the calls made, to count them."""
    asked: list = []

    def gh_for(project_dir):
        def gh(*args):
            asked.append((project_dir.name, args))
            return done

        return gh

    monkeypatch.setattr(fix_pass.fix_send.sweep, "gh_for", gh_for)
    return asked


@pytest.mark.parametrize(
    "action", [fix_plan.RESOLVE, fix_plan.DISPATCH, fix_plan.UPDATE, fix_plan.RERUN]
)
def test_a_pr_closed_since_the_plan_is_neither_sent_nor_filed(monkeypatch, tmp_path, action):
    """4b29b7ac: dependabot closed carameli #512 as superseded and deleted its branch
    while the pass held a plan that read it conflicted, so the resolve found no branch
    and filed a `resolve-failed` a sweep spent a session on. A tree still on that head
    would have opened a fixer at a closed PR instead."""
    monkeypatch.setattr(fix_pass.fix_send, "closed_since", CLOSED_SINCE)
    asked = _view_says(monkeypatch, subprocess.CompletedProcess((), 0, '{"state": "CLOSED"}', ""))
    monkeypatch.setattr(fix_pass.fix_send, "dispatch", lambda *a: pytest.fail("nothing to send"))
    ledger = tmp_path / "l.json"
    ctx = fix_pass.fix_loop.Context(
        tmp_path, ["carameli"], tmp_path, ledger, tmp_path / "h", "dispatch", NOW
    )
    journal = fix_pass.Journal(tmp_path)
    decision = fix_plan.Decision(action, "merge conflict", (failure(number=512),))
    line, code = fix_pass.fix_send._send_one(decision, ctx, "claude", journal)
    nothing = fix_pass.fix_send.NOTHING_SENT
    assert (line, code) == ("closed since the plan read it; nothing to send", nothing)
    assert journal.findings == []
    assert fix_ledger.read_ledger(ledger) == {}, "the ledger is written only for what opened"
    assert asked == [("carameli", ("pr", "view", "512", "--json", "state"))]


@pytest.mark.parametrize(
    "done",
    [
        subprocess.CompletedProcess((), 0, '{"state": "OPEN"}', ""),
        subprocess.CompletedProcess((), 1, "", "gh: not reachable"),
        subprocess.CompletedProcess((), 0, "not json", ""),
    ],
    ids=["open", "gh-failed", "unreadable"],
)
def test_a_pr_still_open_or_unreadable_is_sent(monkeypatch, tmp_path, done):
    """Only a state read as closed stops a send: GitHub being down is not a closed PR."""
    monkeypatch.setattr(fix_pass.fix_send, "closed_since", CLOSED_SINCE)
    _view_says(monkeypatch, done)
    assert fix_pass.fix_send.closed_since(failure(), tmp_path) == ""


def test_a_state_that_cannot_even_be_asked_for_does_not_raise(monkeypatch, tmp_path):
    """The read sits in front of every PR send, so a `gh` that cannot start -- no binary,
    no checkout to run in -- would otherwise take the rest of the pass's sends with it."""
    monkeypatch.setattr(fix_pass.fix_send, "closed_since", CLOSED_SINCE)

    def no_gh(*_args):
        raise NotADirectoryError(267, "The directory name is invalid")

    monkeypatch.setattr(fix_pass.fix_send.sweep, "gh_for", lambda _project_dir: no_gh)
    assert fix_pass.fix_send.closed_since(failure(), tmp_path) == ""


def test_only_a_numbered_pr_is_asked_whether_it_closed(monkeypatch, tmp_path):
    """A branch, a commit and a pushed head with no PR have no state to read."""
    monkeypatch.setattr(fix_pass.fix_send, "closed_since", CLOSED_SINCE)
    asked = _view_says(monkeypatch, subprocess.CompletedProcess((), 0, '{"state": "CLOSED"}', ""))
    for gone in (failure(kind=fix_plan.COMMIT), failure(number=0), failure(kind=fix_plan.BRANCH)):
        assert fix_pass.fix_send.closed_since(gone, tmp_path) == ""
    assert asked == []


def _send_red_deploy(monkeypatch, tmp_path, now_says) -> tuple[str, int, list]:
    """`_send_one` at a red deploy whose recheck answers `now_says`; what was dispatched."""
    dm = fix_pass.fix_send.deploy_merged
    red = dm.Deployed("pathswitch", "5fe51bc", dm.FAILED, "2026-12-22T23:00:32", "exit 1")
    asked, sent = [], []

    def recheck(project, checkout, *, root):
        asked.append((project, checkout, root))
        return now_says(dm, red)

    def dispatch(*args):
        sent.append(args)
        return fix_pass.EXIT_OK

    monkeypatch.setattr(dm, "recheck", recheck)
    monkeypatch.setattr(fix_pass.fix_send, "dispatch", dispatch)
    ctx = fix_pass.fix_loop.Context(
        tmp_path, ["pathswitch"], tmp_path, tmp_path / "l.json", tmp_path / "h", "dispatch", NOW
    )
    decision = fix_plan.Decision(
        fix_plan.DISPATCH, "red", (dm.to_failure(red, "main", "5fe51bc", tmp_path),)
    )
    journal = fix_pass.Journal(tmp_path)
    line, code = fix_pass.fix_send._send_one(
        decision, ctx, fix_pass.agent_models.Launch("claude", "", ""), journal
    )
    assert asked == [("pathswitch", tmp_path / "pathswitch", tmp_path / "devkit")]
    assert journal.findings == []
    assert bool(fix_ledger.read_ledger(tmp_path / "l.json")) == bool(sent)
    return line, code, sent


def test_a_deploy_that_passes_when_asked_again_is_sent_no_fixer(monkeypatch, tmp_path):
    """cf4a7a8f: a deploy fixer was sent at a red another session had installed since."""
    line, code, sent = _send_red_deploy(
        monkeypatch, tmp_path, lambda dm, red: replace(red, status=dm.PASSED)
    )
    assert "deployed cleanly at 5fe51bc" in line
    assert (code, sent) == (fix_pass.fix_send.NOTHING_SENT, [])


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"status": "deploying"}, "HELD_FOR_DEPLOY"),
        ({"reason": "exit 3"}, "HELD_FOR_NEW_RED"),
        ({"sha": "abc1234"}, "HELD_FOR_NEW_RED"),
    ],
)
def test_a_deploy_running_or_red_another_way_waits_a_pass(monkeypatch, tmp_path, change, why):
    line, code, sent = _send_red_deploy(
        monkeypatch, tmp_path, lambda _dm, red: replace(red, **change)
    )
    assert line == getattr(fix_pass.fix_send, why)
    assert (code, sent) == (fix_pass.fix_send.DEFERRED, [])


@pytest.mark.parametrize("known", [True, False])
def test_a_deploy_still_red_the_same_way_is_sent(monkeypatch, tmp_path, known):
    _, code, sent = _send_red_deploy(monkeypatch, tmp_path, lambda _dm, red: red if known else None)
    assert code == fix_pass.EXIT_OK and len(sent) == 1


def _tier_reds(tmp_path, *statuses):
    """A health red per status, each project's last run since recorded with that status."""
    results = fix_pass.fix_send.e2e_results
    reds = []
    for index, status in enumerate(statuses):
        red = results.Result(f"p{index}", results.FAILED, "dd051c5", "main", signature=("x",))
        reds.append(results.to_failure(red, "dd051c5", tmp_path / "devkit", results.HEALTH))
        now = replace(red, status=status)
        results.record(now, "", tmp_path / "devkit", results.HEALTH)
    return fix_plan.Decision(fix_plan.DISPATCH, "red", tuple(reds))


@pytest.mark.parametrize(
    ("statuses", "sent"),
    [
        (("passed",), False),
        (("failed",), True),
        (("skipped",), True),
        (("passed", "passed"), False),
        (("passed", "failed"), True),
    ],
)
def test_a_tiers_red_that_passed_since_the_plan_is_sent_no_fixer(
    monkeypatch, tmp_path, statuses, sent
):
    """e5ef0f09: a fixer was told data-lake "is red on origin/main" two minutes after its
    health check had passed there."""
    went = []

    def dispatch(*args):
        went.append(args)
        return fix_pass.EXIT_OK

    monkeypatch.setattr(fix_pass.fix_send, "dispatch", dispatch)
    launch = fix_pass.agent_models.Launch("claude", "", "")
    line, code = fix_pass.fix_send._send_one(
        _tier_reds(tmp_path, *statuses), _ctx(tmp_path), launch, fix_pass.Journal(tmp_path)
    )
    assert code == (fix_pass.EXIT_OK if sent else fix_pass.fix_send.NOTHING_SENT)
    assert bool(went) is sent
    assert ("passed at dd051c5 since" in line) is not sent


def test_only_a_red_that_is_over_counts_as_nothing_sent(tmp_path, monkeypatch):
    send = fix_pass.fix_send
    assert send._over_since(_tier_reds(tmp_path, "failed"), tmp_path) is None
    over = send._over_since(_tier_reds(tmp_path, "passed"), tmp_path)
    assert over is not None and over[1] == send.NOTHING_SENT
    waits = (send.HELD_FOR_DEPLOY, send.DEFERRED)
    monkeypatch.setattr(send, "deployed_since", lambda *_a: waits)
    assert send._over_since(_tier_reds(tmp_path, "failed"), tmp_path) == waits


def test_a_tiers_red_that_passed_since_is_not_escalated(tmp_path):
    send = fix_pass.fix_send
    assert send.passed_since(_tier_reds(tmp_path, "passed"), tmp_path).startswith("passed at")
    assert send.passed_since(fix_plan.Decision(fix_plan.DISPATCH, "red", ()), tmp_path) == ""
    spent = send.fix_budget.Budget(False, "spent", fix_findings.Finding("k", "p0", "d"))
    settled = send._settled_unfiled(_tier_reds(tmp_path, "passed"), spent, _ctx(tmp_path), None)
    assert settled is not None and settled[1] == fix_pass.EXIT_OK
    still = _tier_reds(tmp_path, "failed")
    assert send._settled_unfiled(still, spent, _ctx(tmp_path), None) is None


def test_only_a_red_deploy_is_deployed_again(monkeypatch, tmp_path):
    monkeypatch.setattr(
        fix_pass.fix_send.deploy_merged, "recheck", lambda *a, **k: pytest.fail("not a deploy")
    )
    assert fix_pass.fix_send.deployed_since(failure(), tmp_path) is None


def test_a_failed_send_files_what_its_dispatcher_said_as_the_evidence(
    monkeypatch, tmp_path, capsys
):
    """f6a5aa87: the finding for #538 named no failing step, because the update path only
    printed why and a scheduled pass's stdout goes nowhere. Both streams still print, and
    the finding cites a file holding them."""

    def gh_for(_project_dir):
        def gh(*args):
            print("gh asked", file=sys.stderr)
            return subprocess.CompletedProcess(args, 1, "", "GraphQL: merge conflict")

        return gh

    monkeypatch.setattr(fix_pass.fix_send.sweep, "gh_for", gh_for)
    ctx = fix_pass.fix_loop.Context(
        tmp_path, ["carameli"], tmp_path, tmp_path / "l.json", tmp_path / "h", "dispatch", NOW
    )
    journal = fix_pass.Journal(tmp_path)
    decision = fix_plan.Decision(fix_plan.UPDATE, "behind", (failure(number=538, behind=True),))
    line, code = fix_pass.fix_send._send_one(decision, ctx, "claude", journal)
    assert (line, code) == ("FAILED to update", fix_pass.EXIT_FAILED)
    (found,) = journal.findings
    assert found.kind == "update-failed" and found.detail == "carameli #538: behind"
    said = Path(found.evidence).read_text(encoding="utf-8")
    assert "update-branch failed: GraphQL: merge conflict" in said and "gh asked" in said
    streams = capsys.readouterr()
    assert "update-branch failed" in streams.out and "gh asked" in streams.err


def test_a_failed_send_that_said_nothing_cites_no_evidence(monkeypatch, tmp_path):
    monkeypatch.setattr(fix_pass.fix_send, "dispatch", lambda *a: fix_pass.EXIT_FAILED)
    ctx = fix_pass.fix_loop.Context(
        tmp_path, ["carameli"], tmp_path, tmp_path / "l.json", tmp_path / "h", "dispatch", NOW
    )
    journal = fix_pass.Journal(tmp_path)
    decision = fix_plan.Decision(fix_plan.DISPATCH, "red", (failure(),))
    fix_pass.fix_send._send_one(decision, ctx, "claude", journal)
    (found,) = journal.findings
    assert found.evidence == "" and not (tmp_path / "logs").exists()


def test_a_rerun_is_one_workflow_run_on_the_tip_and_no_session(monkeypatch, tmp_path, capsys):
    """85219e18: a nightly red before main's tip is run again there, and whatever that
    run says is the next pass's to read -- no fixer is spent finding the fix merged."""
    calls = []

    def gh_for(project_dir):
        def gh(*args):
            calls.append((project_dir.name, args))
            code = 0 if args[2] == "nightly.yml" else 1
            return subprocess.CompletedProcess(args, code, "", "HTTP 422: no dispatch trigger")

        return gh

    monkeypatch.setattr(fix_pass.fix_prs.sweep, "gh_for", gh_for)
    monkeypatch.setattr(fix_pass.fix_prs, "dispatch_fresh", lambda *a: pytest.fail("no session"))
    fields = {"kind": fix_plan.NIGHTLY, "project": "ibkr_trader", "number": 69}
    nightly = failure(
        **fields, workflow="Nightly", sha="59a4ef5", tip="b31b60c", rerun_file="nightly.yml"
    )
    decision = fix_plan.Decision(fix_plan.RERUN, "n", (nightly,))
    assert fix_pass.fix_send.dispatch(decision, tmp_path, "claude") == 0
    assert calls == [("ibkr_trader", ("workflow", "run", "nightly.yml", "--ref", "main"))]
    assert "Nightly re-run on origin/main at b31b60c" in capsys.readouterr().out
    refused = failure(**fields, rerun_file="other.yml")
    assert fix_pass.fix_prs.rerun_workflow(refused, tmp_path) == fix_pass.EXIT_FAILED
    assert "workflow run failed: HTTP 422: no dispatch trigger" in capsys.readouterr().err


def test_a_gate_no_runner_took_has_its_failed_jobs_re_run_and_no_session(
    monkeypatch, tmp_path, capsys
):
    """c354f451, 27327483: a gate whose red jobs GitHub never gave a runner is
    `gh run rerun --failed`, once per run read, and nothing is sent at it."""
    calls = []

    def gh_for(project_dir):
        def gh(*args):
            calls.append((project_dir.name, args))
            code = 0 if args[2] != "9" else 1
            return subprocess.CompletedProcess(args, code, "", "HTTP 403: run is too old")

        return gh

    monkeypatch.setattr(fix_pass.fix_prs.sweep, "gh_for", gh_for)
    monkeypatch.setattr(fix_pass.fix_prs, "dispatch_fresh", lambda *a: pytest.fail("no session"))
    lost = failure(project="roguelike", number=52, lost_runs=("7", "8"))
    decision = fix_plan.Decision(fix_plan.RERUN, "n", (lost,))
    assert fix_pass.fix_send.dispatch(decision, tmp_path, "claude") == 0
    assert calls == [
        ("roguelike", ("run", "rerun", "7", "--failed")),
        ("roguelike", ("run", "rerun", "8", "--failed")),
    ]
    assert "roguelike #52: no code failed its red jobs; re-ran them in 7, 8" in (
        capsys.readouterr().out
    )
    refused = failure(project="roguelike", number=52, lost_runs=("9",))
    gh = gh_for(tmp_path / "roguelike")
    assert fix_pass.fix_prs.rerun_lost_jobs(gh, refused) == fix_pass.EXIT_FAILED
    assert "run rerun 9 failed: HTTP 403: run is too old" in capsys.readouterr().err


def test_a_run_whose_jobs_never_started_is_re_run_in_place_and_no_session(
    monkeypatch, tmp_path, capsys
):
    """carameli PR Gate run 37363944090: the one red job never got a runner, and the
    pass sent a fixer at it. A first attempt like that is re-run on the same commit."""
    calls = []

    def gh_for(project_dir):
        def gh(*args):
            calls.append((project_dir.name, args))
            code = 0 if args[2] == "37363944090" else 1
            return subprocess.CompletedProcess(args, code, "", "HTTP 403: run too old")

        return gh

    monkeypatch.setattr(fix_pass.fix_prs.sweep, "gh_for", gh_for)
    monkeypatch.setattr(fix_pass.fix_prs, "dispatch_pr", lambda *a: pytest.fail("no session"))
    sig = ("Backend unit + integration (never started a step)",)
    pr = failure(signature=sig, run_id="37363944090", attempt=1)
    decision = fix_plan.Decision(fix_plan.RERUN, "n", (pr,))
    assert fix_pass.fix_send.dispatch(decision, tmp_path, "claude") == 0
    assert calls == [("carameli", ("run", "rerun", "37363944090", "--failed"))]
    out = capsys.readouterr().out
    assert "carameli #412: run 37363944090's jobs never started a workflow step" in out
    old = failure(signature=sig, run_id="5", attempt=1)
    assert fix_pass.fix_prs.rerun_workflow(old, tmp_path) == fix_pass.EXIT_FAILED
    assert "run rerun failed: HTTP 403: run too old" in capsys.readouterr().err


def test_plan_mode_says_a_rerun_would_be_a_rerun(world, tmp_path):
    nightly = failure(kind=fix_plan.NIGHTLY, number=69, sha="a", tip="b", rerun_file="n.yml")
    go = [fix_plan.Decision(fix_plan.RERUN, "n", (nightly,))]
    sent, _, _ = fix_pass.fix_send.send_all(go, _ctx(tmp_path, fix_cycle.PLAN), "claude")
    assert sent == ["carameli #69 -- would re-run the workflow"]


def test_plan_mode_says_an_update_would_be_an_update(world):
    world["failures"] = [failure(behind=True)]
    fix_pass.run(world["root"], fix_cycle.PLAN, "claude-bg", NOW)
    assert "carameli #412 -- would update the branch" in artifact(world)


def test_the_context_carries_when_the_machine_last_started(world, monkeypatch):
    """What lets read-back tell a fixer a restart killed (`fix_reports.INTERRUPTED`) from
    one that died, which the 2026-09-30 power-off filed three of as harness defects."""
    booted = NOW - _dt.timedelta(minutes=3)
    monkeypatch.setattr(fix_pass.fix_loop.fix_reports, "booted_at", lambda now=None: booted)
    ctx = fix_pass.context(world["root"], fix_cycle.DISPATCH, NOW)
    assert (ctx.booted, ctx.now, ctx.projects) == (booted, NOW, ["devkit", "carameli"])
    assert ctx.root == world["root"] and ctx.devkit_dir == ctx.root / "devkit"


def _ctx(tmp_path, mode=fix_cycle.DISPATCH, now=NOW):
    return fix_pass.fix_loop.Context(
        tmp_path,
        ["devkit", "carameli"],
        tmp_path / "devkit",
        tmp_path / "dispatch.json",
        tmp_path / "history.jsonl",
        mode,
        now,
    )


def test_send_all_records_only_what_opened_and_caps_the_rest(world, tmp_path):
    ctx = _ctx(tmp_path)
    go = [
        fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1),)),
        fix_plan.Decision(fix_plan.UPDATE, "n", (failure(number=2, behind=True),)),
    ]
    sent, capped, worst = fix_pass.fix_send.send_all(go, ctx, "claude")
    assert worst == 0 and capped == []
    assert sent == ["carameli #1 -- dispatch", "carameli #2 -- update"]
    assert len(fix_ledger.read_ledger(ctx.ledger_path)) == 2
    sent, capped, worst = fix_pass.fix_send.send_all(go, ctx, "claude")
    assert (
        sent == []
        and [why for _, why in capped]
        == ["already dispatched at " + NOW.isoformat(timespec="seconds")] * 2
    )


def test_a_spent_day_holds_a_session_and_not_an_update(world, tmp_path):
    ctx, budget = _ctx(tmp_path), fix_pass.fix_send.session_budget
    for _ in range(budget.DAILY - 1):
        budget.record(ctx.devkit_dir, budget.FIXER, "x", ctx.now)
    go = [
        fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1),)),
        fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=2, head="agent/y"),)),
        fix_plan.Decision(fix_plan.UPDATE, "n", (failure(number=3, behind=True),)),
    ]
    sent, capped, _ = fix_pass.fix_send.send_all(go, ctx, "claude")
    assert sent == ["carameli #1 -- dispatch", "carameli #3 -- update"]
    assert [why.startswith(budget.HELD) for _, why in capped] == [True]
    assert budget.sent(ctx.devkit_dir, ctx.now) == [budget.FIXER] * budget.DAILY


def test_a_devkit_session_is_counted_as_the_harness(world, tmp_path):
    ctx, budget = _ctx(tmp_path), fix_pass.fix_send.session_budget
    budget.record(ctx.devkit_dir, budget.HARNESS, "x", ctx.now)
    go = [fix_plan.Decision(fix_plan.UPSTREAM, "n", (failure(project="devkit"),))]
    sent, capped, _ = fix_pass.fix_send.send_all(go, ctx, "claude")
    assert sent == [] and "spent for harness" in capped[0][1]


def test_a_red_another_pc_claimed_is_held_and_nothing_is_recorded(world, tmp_path, monkeypatch):
    """Two PCs on `dispatch`: the second neither sends nor writes its ledger, so if the
    first PC's fixer dies this one looks again once the claim's TTL has passed."""
    monkeypatch.setattr(NoOtherPC, "held_for", "claimed by pc-b, which sent it")
    ctx = _ctx(tmp_path)
    go = [fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1),))]
    sent, capped, worst = fix_pass.fix_send.send_all(go, ctx, "claude")
    assert sent == [] and worst == 0
    assert [why for _, why in capped] == ["claimed by pc-b, which sent it"]
    assert fix_ledger.read_ledger(ctx.ledger_path) == {}


def test_a_send_with_no_claim_says_so_on_its_record_line(world, tmp_path, monkeypatch):
    """A claim that failed opens the send rather than stopping it, so the line is the
    trace that it went out unclaimed."""
    monkeypatch.setattr(NoOtherPC, "note", lambda self, decision: " (claim failed open: x)")
    go = [fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1),))]
    sent, _, _ = fix_pass.fix_send.send_all(go, _ctx(tmp_path), "claude")
    assert sent == ["carameli #1 -- dispatch (claim failed open: x)"]


def test_saying_keeps_what_was_printed_and_returns_the_code(capsys):
    def noisy(word):
        print(word)
        return 3

    assert fix_pass.fix_send.saying(noisy, "hello") == (3, "hello\n")
    assert capsys.readouterr().out == "hello\n"


def test_a_send_that_failed_gives_its_claim_back(world, tmp_path, monkeypatch):
    turns: list[NoOtherPC] = []

    def record(*args, **kwargs):
        turns.append(NoOtherPC())
        return turns[-1]

    monkeypatch.setattr(fix_pass.fix_send.fix_claims, "Turn", record)
    monkeypatch.setattr(fix_pass.fix_send, "dispatch", lambda *a: 1)
    go = [fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1),))]
    fix_pass.fix_send.send_all(go, _ctx(tmp_path), "claude")
    assert turns[0].given_back == go


def test_a_send_with_nothing_left_to_send_gives_its_claim_back(world, tmp_path, monkeypatch):
    """The claim is won before the last look at the red. One that had passed by then opened
    no session and kept its claim, so a red back at that commit was nobody else's to send at."""
    turns: list[NoOtherPC] = []

    def record(*args, **kwargs):
        turns.append(NoOtherPC())
        return turns[-1]

    monkeypatch.setattr(fix_pass.fix_send.fix_claims, "Turn", record)
    monkeypatch.setattr(fix_pass.fix_send, "dispatch", lambda *a: pytest.fail("nothing to send"))
    go = [_tier_reds(tmp_path, "passed")]
    sent, capped, worst = fix_pass.fix_send.send_all(go, _ctx(tmp_path), "claude")
    assert "nothing to send" in sent[0]
    assert (capped, worst) == ([], fix_pass.EXIT_OK)
    assert turns[0].given_back == go


@pytest.mark.parametrize("action", fix_plan.NO_SESSION)
def test_an_update_or_rerun_github_could_not_take_is_held_not_filed(
    world, tmp_path, monkeypatch, action
):
    """50dd8937: d2-trader #115's `update-branch` met a spent API quota and was filed as
    an `update-failed`, so a devkit session was sent at a PR that had merged by then."""
    send = fix_pass.fix_send
    turns: list[NoOtherPC] = []

    def record(*args, **kwargs):
        turns.append(NoOtherPC())
        return turns[-1]

    def spent(*_args):
        print("update-branch failed: GraphQL: API rate limit already exceeded for user ID 1.")
        return fix_pass.EXIT_FAILED

    monkeypatch.setattr(send.fix_claims, "Turn", record)
    monkeypatch.setattr(send, "dispatch", spent)
    ctx = _ctx(tmp_path)
    journal = fix_pass.Journal(tmp_path)
    go = [fix_plan.Decision(action, "behind", (failure(number=115, behind=True),))]
    sent, capped, worst = send.send_all(go, ctx, "claude", journal)
    assert (sent, capped, worst) == ([], [(go[0], send.HELD_FOR_GITHUB)], fix_pass.EXIT_OK)
    assert journal.findings == []
    assert turns[0].given_back == go, "the next pass, on any PC, may send it"
    assert fix_ledger.read_ledger(ctx.ledger_path) == {}
    assert not fix_pass.fix_stall.tracked(send.HELD_FOR_GITHUB), "one that never clears is filed"


@pytest.mark.parametrize(
    ("status", "left", "filed", "waits"),
    [
        ("passed", 60.0, [], None),
        ("deploying", 60.0, [], "HELD_FOR_DEPLOY"),
        ("failed", 60.0, ["fixers-exhausted"], None),
        ("failed", 0.0, [], "HELD_FOR_TIME"),
    ],
)
def test_a_red_deploy_out_of_fixers_is_deployed_again_before_it_is_escalated(
    world, tmp_path, monkeypatch, status, left, filed, waits
):
    """d3d63ee6: pathswitch's red was installed minutes after it was recorded, the PC
    slept, and the morning's first pass filed fixers-exhausted off the old record. Only a
    send asked the deploy again, and a spent budget never reaches one."""
    send = fix_pass.fix_send
    dm = send.deploy_merged
    red = dm.Deployed("pathswitch", "5fe51bc", dm.FAILED, "2026-09-18T23:00:32", "exit 1")
    monkeypatch.setattr(dm, "recheck", lambda *_a, **_k: replace(red, status=status))
    ctx = _ctx(tmp_path)
    for sha in ("a1", "b2"):
        earlier = dm.to_failure(replace(red, sha=sha), "main", sha, tmp_path)
        fix_ledger.record_sent(
            ctx.ledger_path,
            fix_plan.Decision(fix_plan.DISPATCH, "red", (earlier,)),
            NOW - _dt.timedelta(days=2),
        )
    go = [
        fix_plan.Decision(
            fix_plan.DISPATCH, "red", (dm.to_failure(red, "main", "5fe51bc", tmp_path),)
        )
    ]
    journal = fix_pass.Journal(tmp_path)
    journal.left = lambda: left
    sent, capped, worst = send.send_all(go, ctx, "claude", journal)
    assert [found.kind for found in journal.findings] == filed
    assert worst == fix_pass.EXIT_OK
    if status == dm.PASSED:
        assert capped == [] and "deployed cleanly at 5fe51bc" in sent[0]
    else:
        [(_, why)] = capped
        assert sent == [] and why.startswith(getattr(send, waits) if waits else "escalated")


def test_a_session_that_failed_to_open_is_filed_whatever_it_said(world, tmp_path, monkeypatch):
    def slow(*_args):
        print("provisioning timed out")
        return fix_pass.EXIT_FAILED

    monkeypatch.setattr(fix_pass.fix_send, "dispatch", slow)
    journal = fix_pass.Journal(tmp_path)
    go = [fix_plan.Decision(fix_plan.DISPATCH, "red", (failure(number=1),))]
    _, capped, worst = fix_pass.fix_send.send_all(go, _ctx(tmp_path), "claude", journal)
    assert (capped, worst) == ([], fix_pass.EXIT_FAILED)
    assert [found.kind for found in journal.findings] == ["dispatch-failed"]


def test_a_session_the_machine_has_no_memory_for_is_held_for_the_next_pass(world, tmp_path):
    """Round four sent nine fixers at once and Claude Code killed the supervisor for low
    memory. The probe is read once, so each session sent this pass is charged against
    it -- a just-started session has not grown into its memory yet. An update opens no
    session and is never held; the held ones wait, unrecorded, for the next pass."""
    send = fix_pass.fix_send
    world["memory"] = send.MEMORY_FLOOR_MB + send.SESSION_MB * 3 // 2
    go = [
        fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1),)),
        fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=2),)),
        fix_plan.Decision(fix_plan.UPDATE, "n", (failure(number=3, behind=True),)),
    ]
    ctx = _ctx(tmp_path)
    sent, capped, _ = send.send_all(go, ctx, "claude")
    assert sent == ["carameli #1 -- dispatch", "carameli #3 -- update"]
    [(held, why)] = capped
    assert held.failures[0].number == 2 and why.startswith(send.HELD_FOR_MEMORY)
    assert len(fix_ledger.read_ledger(ctx.ledger_path)) == 2, "#2 is free to go next pass"
    world["memory"] = None
    assert send.send_all(go[1:2], ctx, "claude")[0] == ["carameli #2 -- dispatch"], (
        "a probe that cannot read the machine holds nothing"
    )


def test_a_fixer_is_held_to_one_floor_however_many_already_run(world, tmp_path):
    """2026-11-24: the PC held 1.0-1.8 GB free all evening, and no fixer went, behind a
    floor raised whenever one already ran -- though the running ones were in the probe
    already. Each fixer leaves the same room; what this pass sends is charged as it goes."""
    send = fix_pass.fix_send
    assert send.MEMORY_FLOOR_MB < send.host_memory.FLOOR_MB
    one = send.MEMORY_FLOOR_MB + send.SESSION_MB
    world["memory"] = one + send.SESSION_MB - 1
    go = [
        fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1),)),
        fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=2),)),
    ]
    ctx = _ctx(tmp_path)
    sent, capped, _ = send.send_all(go, ctx, "claude")
    assert sent == ["carameli #1 -- dispatch"]
    [(held, why)] = capped
    assert held.failures[0].number == 2 and why.startswith(send.HELD_FOR_MEMORY)

    world["memory"] = one
    assert send.send_all(go[1:], ctx, "claude")[0] == ["carameli #2 -- dispatch"], (
        "the one still working is in the probe: it raises no floor"
    )
    world["memory"] = one - 1
    third = [fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=3),))]
    sent, [(_, why)], _ = send.send_all(third, ctx, "claude")
    assert sent == [] and why.startswith(send.HELD_FOR_MEMORY)


def test_a_red_waiting_on_a_site_is_held_then_re_run_with_no_session(world, tmp_path, monkeypatch):
    """9266f124: the pass had no hold for another site's outage, only an escalation."""
    send = fix_pass.fix_send
    site = "https://tracker.example/api"
    ctx = _ctx(tmp_path)
    red = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1, run_id="9"),))
    key = fix_ledger.decision_key(red)
    earlier = NOW - _dt.timedelta(hours=1)
    fix_ledger.record(ctx.ledger_path, key, "n", earlier, problem=fix_ledger.problem_key(red))
    fix_ledger.mark_waiting(ctx.ledger_path, key, site)
    monkeypatch.setattr(send, "wait_state", lambda gh, url: send.fix_waits.NO_ANSWER)
    sent, [(_, why)], _ = send.send_all([red], ctx, "claude")
    assert sent == [] and why == f"waits on {site}: no answer"
    monkeypatch.setattr(send, "wait_state", lambda gh, url: send.fix_budget.ANSWERS)
    assert send.send_all([red], ctx, "claude")[0] == ["carameli #1 -- rerun"]


def test_a_wait_outlives_its_own_fixer_shrinking_the_red(world, tmp_path, monkeypatch):
    """da24a9f9, end to end: the send keeps the ids the later, smaller red is read against."""
    send = fix_pass.fix_send
    site = "https://tracker.example/api"
    ctx = _ctx(tmp_path)
    ids = ("tests/t.py::a", "tests/t.py::b")
    both = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1, signature=ids),))
    assert send.send_all([both], ctx, "claude")[0] == ["carameli #1 -- dispatch"]
    fix_ledger.mark_waiting(ctx.ledger_path, fix_ledger.decision_key(both), site)
    left = failure(number=1, signature=ids[1:], sha="next", run_id="9")
    red = fix_plan.Decision(fix_plan.DISPATCH, "n", (left,))
    monkeypatch.setattr(send, "wait_state", lambda gh, url: send.fix_waits.NO_ANSWER)
    sent, [(_, why)], _ = send.send_all([red], ctx, "claude")
    assert sent == [] and why == f"waits on {site}: no answer"
    monkeypatch.setattr(send, "wait_state", lambda gh, url: send.fix_budget.ANSWERS)
    assert send.send_all([red], ctx, "claude")[0] == ["carameli #1 -- rerun"]


def _devkit_fix_merged(monkeypatch, tags: list[str]) -> str:
    """devkit #1264, which changed a vendored file, merged and in `tags`; its URL."""
    send = fix_pass.fix_send
    url = "https://github.com/o/devkit/pull/1264"
    pr = {
        "state": "closed",
        "merged_at": "2026-12-24T11:30:50Z",
        "html_url": url,
        "merge_commit_sha": "08cb9faf",
    }

    def gh(*args):
        if args[0] == "api":
            answer = [pr] if "head=" in args[1] else pr
            return subprocess.CompletedProcess(args, 0, json.dumps(answer), "")
        return subprocess.CompletedProcess(args, 0, '{"state": "MERGED"}', "")

    def git(*args, **_kwargs):
        said = {"tag": "\n".join(tags), "diff": ".claude/fixer.md\n"}.get(args[0], "")
        return subprocess.CompletedProcess(args, 0, said, "")

    monkeypatch.setattr(send.sweep, "gh_for", lambda _path: gh)
    monkeypatch.setattr(send.sweep, "git_for", lambda _path: git)
    return url


def test_a_fix_merged_in_devkit_holds_the_project_until_a_release_has_it(
    world, tmp_path, monkeypatch
):
    """71c34c35: resolving the escalation freed the budget, so a second fixer went at
    tvshell #177 four minutes after devkit's fix merged and before any tag held it."""
    send = fix_pass.fix_send
    ctx = _ctx(tmp_path)
    triage = fix_findings.triage

    def resolved(decision):
        """The ledger once `decision`'s escalation was resolved against a devkit branch."""
        named = {"key": fix_ledger.problem_key(decision)}
        filed = triage.Item("2026-12-24T11:05:00+00:00", fix_findings.FINDING, named, "row")
        fix = {"ref": filed.id, "pr": "agent/fix-harness-ledger-1224-12"}
        return [filed, triage.Item("2026-12-24T11:28:45+00:00", triage.RESOLVED_EVENT, fix)]

    tags: list[str] = []
    url = _devkit_fix_merged(monkeypatch, tags)
    red = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=177),))
    sent, [(_, why)], _ = send.send_all([red], ctx, "claude", items=resolved(red))
    assert sent == [] and why == f"waits on {url}: merged, in no devkit release yet"
    # Green since that fix, so this is another failure and not the fix's to clear.
    since = failure(number=177, green_at="2026-12-24T12:00:00+00:00")
    later = fix_plan.Decision(fix_plan.DISPATCH, "n", (since,))
    # devkit's own sessions run its code, not a release of it.
    own = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(project="devkit", number=5),))
    for free in (later, own):
        assert send.send_all([free], ctx, "claude", items=resolved(free))[1] == []
    tags.append("v0.11.157")
    red = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=177, sha="next"),))
    assert send.send_all([red], ctx, "claude", items=resolved(red))[1] == []


def test_a_wait_on_a_devkit_pr_ends_with_the_release_not_the_merge(world, tmp_path, monkeypatch):
    """71c34c35: a fixer had no way to say "waits for the next devkit release"."""
    send = fix_pass.fix_send
    ctx = _ctx(tmp_path)
    red = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=177),))
    key = fix_ledger.decision_key(red)
    earlier = NOW - fix_ledger.RESEND_AFTER
    fix_ledger.record(ctx.ledger_path, key, "n", earlier, problem=fix_ledger.problem_key(red))
    tags: list[str] = []
    url = _devkit_fix_merged(monkeypatch, tags)
    fix_ledger.mark_waiting(ctx.ledger_path, key, url)
    sent, [(_, why)], _ = send.send_all([red], ctx, "claude")
    assert sent == [] and why == f"waits on {url}: merged, in no devkit release yet"
    tags.append("v0.11.157")
    assert send.send_all([red], ctx, "claude")[0] == ["carameli #177 -- dispatch"]


def test_wait_state_asks_gh_of_a_pr_and_the_site_itself_of_anything_else(monkeypatch):
    send = fix_pass.fix_send

    def gh(*args):
        assert args[:2] == ("pr", "view")
        return subprocess.CompletedProcess(args, 0, '{"state": "MERGED"}', "")

    assert send.wait_state(gh, "https://github.com/o/r/pull/66") == "MERGED"
    monkeypatch.setattr(send.fix_waits, "site_state", lambda url, opener: f"asked {url}")
    assert send.wait_state(gh, "https://tracker.example/api") == "asked https://tracker.example/api"


def test_no_session_is_launched_once_the_pass_is_out_of_time(world, tmp_path):
    """2026-10-08 01:00: a five-minute ship and fifteen minutes of reading left the send
    to start at minute 20, and its three launches took five more -- the watchdog stopped
    the pass after the last one, with no record written and its lock left behind. A
    session not launched is held, unrecorded, for the next pass; an update opens none
    and still goes."""
    send = fix_pass.fix_send
    go = [
        fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1),)),
        fix_plan.Decision(fix_plan.UPDATE, "n", (failure(number=2, behind=True),)),
    ]
    ctx = _ctx(tmp_path)
    late = fix_pass.Journal(tmp_path, left=lambda: 0.0)
    sent, capped, _ = send.send_all(go, ctx, "claude", late)
    assert sent == ["carameli #2 -- update"]
    [(held, why)] = capped
    assert held.failures[0].number == 1 and why.startswith(send.HELD_FOR_TIME)
    assert len(fix_ledger.read_ledger(ctx.ledger_path)) == 1, "#1 is free to go next pass"
    in_time = fix_pass.Journal(tmp_path, left=lambda: 60.0)
    assert send.send_all(go[:1], ctx, "claude", in_time)[0] == ["carameli #1 -- dispatch"]


def test_a_send_still_running_at_the_deadline_is_ended_and_held(world, tmp_path, monkeypatch):
    """84dad81f: the send runs `always`, so the bound #1111 gave its provisioning was set
    by nobody, and a data-lake tree's `uv sync` held it to the watchdog's stop. It is the
    pass's clock, so nothing is filed or recorded, and its claim is given back."""
    send = fix_pass.fix_send
    turns: list[NoOtherPC] = []
    monkeypatch.setattr(
        send.fix_claims, "Turn", lambda *a, **k: turns.append(NoOtherPC()) or turns[-1]
    )

    def stalled(*_args):
        hang = [sys.executable, "-c", "import time; time.sleep(60)"]
        return ship_intent.run_quiet(hang, check=False).returncode

    monkeypatch.setattr(send, "dispatch", stalled)
    monkeypatch.setattr(send, "SEND_GRACE_SECONDS", 1.0)
    traced: list[str] = []
    journal = fix_pass.Journal(tmp_path, left=lambda: 1.0, trace=traced.append)
    ctx = _ctx(tmp_path)
    go = [fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=1),))]
    started = time.monotonic()
    sent, capped, worst = journal.step(
        "send", send.send_all, go, ctx, "claude", journal, always=True
    )
    assert time.monotonic() - started < 30
    assert (sent, worst) == ([], fix_pass.EXIT_OK)
    [(held, why)] = capped
    assert held is go[0] and why.startswith(send.HELD_FOR_TIME)
    assert journal.findings == [] and fix_ledger.read_ledger(ctx.ledger_path) == {}
    assert turns[0].given_back == go
    assert traced == ["send", "send carameli #1"], "a pass stopped here names which send"
    assert send.sweep.deadline() is None, "the bound ends with the step"


def test_the_send_grace_leaves_the_record_its_time():
    """What runs past the deadline: the grace, then clearing the cut it ended, whose three
    git calls are bounded each, and giving its claims back. The record needs what is left
    of the reserve."""
    send = fix_pass.fix_send
    clearing = 3 * fix_trees.DISCARD_TIMEOUT + send.fix_claims.GIVE_BACK_SECONDS
    assert send.SEND_GRACE_SECONDS + clearing + 60 <= fix_pass.SEND_RESERVE_SECONDS


def test_a_pass_out_of_time_still_writes_its_record_and_leaves_the_rest(world, tmp_path):
    """What the watchdog's stop cost on 2026-10-08 was the record, the history line and
    the lock -- not the work, which the next pass does. So past its deadline the pass
    starts no further step, says which it left, and finishes."""
    world["failures"] = [failure()]
    world["intents"] = [ship_intent.Intent("carameli", tmp_path / "t", "agent/i", "S", "B")]
    history = tmp_path / "devkit" / fix_pass.HISTORY
    code = fix_pass.run(world["root"], fix_cycle.DISPATCH, _launch(), NOW, deadline=0.0)
    assert code == fix_pass.EXIT_OK
    assert world["shipped"] == [] and world["dispatched"] == []
    assert world["installers"] == [] and world["upkeep"] == []
    [late] = [line for line in artifact(world).splitlines() if line.startswith("late")]
    assert late.startswith(f"late     {fix_pass.LATE}: ship, merge, read-back, collect")
    assert late.endswith("current, installers, reclaim, drift, issues, migrate, revert"), (
        "the send runs regardless"
    )
    assert history.is_file()


def test_a_ship_still_running_at_the_deadline_is_ended_and_held(monkeypatch, tmp_path):
    """2026-10-08 01:30: one roguelike commit's hooks ran past fifteen minutes and the
    watchdog stopped the pass inside it. Ended at the deadline, the ship is neither
    refused (no fixer is sent at a machine being slow) nor failed; the lock the ended
    `git commit` left is removed, and the next pass ships it. A ship that never started
    leaves whatever lock is there alone: nothing of the pass's held it."""
    trees = [
        ship_intent.Intent(project, tmp_path / project, f"agent/{project}", "S", "B")
        for project in ("roguelike", "devkit")
    ]
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: trees)
    deadlines = []

    def out_of_time(intent, python, base):
        deadlines.append(fix_pass.ship_intent._deadline)
        ended = intent.project == "roguelike"
        raise ship_intent.OutOfTime("`git commit -F` ended" if ended else "not started", ended)

    monkeypatch.setattr(fix_pass.ship_intent, "ship_one", out_of_time)
    cleared = []
    monkeypatch.setattr(
        fix_pass.ship_intent, "clear_index_lock", lambda tree: cleared.append(tree) or True
    )
    journal = fix_pass.Journal(tmp_path, left=lambda: 60.0)
    before = time.monotonic()
    lines, refused, failed = fix_pass.ship_intents(tmp_path, [], fix_cycle.DISPATCH, journal)
    after = time.monotonic()
    assert len(deadlines) == 2, "each ship runs bounded by the pass's deadline"
    assert all(before + 60 <= deadline <= after + 60 for deadline in deadlines)
    assert fix_pass.ship_intent._deadline is None, "and nothing after it is"
    assert (refused, failed) == ([], False)
    assert cleared == [tmp_path / "roguelike"]
    assert lines == [
        "roguelike agent/roguelike -- held: `git commit -F` ended (its index.lock removed); "
        "the next pass ships it",
        "devkit agent/devkit -- held: not started; the next pass ships it",
    ]


def test_the_pass_takes_its_window_from_the_watchdog(monkeypatch):
    """A rerun after a mid-pass merge gets only what is left of the fire, so the pass
    reads its window from the watchdog rather than assuming the whole of it."""
    assert fix_pass.window({fix_pass.WINDOW_ENV: "600"}) == 600.0
    full = load_script("scripts/fix-pass-watchdog.py").TIMEOUT.total_seconds()
    assert fix_pass.window({}) == full == fix_pass.WINDOW_SECONDS
    assert fix_pass.window({fix_pass.WINDOW_ENV: "soon"}) == full
    # One launch took 2.5 minutes on 2026-10-08; the one started at the deadline, and the
    # record after it, still finish inside the window.
    assert 2.5 * 60 < fix_pass.SEND_RESERVE_SECONDS < full
    reserve = fix_pass.SEND_RESERVE_SECONDS
    assert fix_pass.send_deadline(100.0, {fix_pass.WINDOW_ENV: "600"}) == 100.0 + 600 - reserve


def test_the_deadline_a_ship_is_bounded_by_is_the_journals():
    """`ship_intent.bounded` takes a `time.monotonic()`; the journal holds seconds left.
    A journal with no deadline -- a test's, a manual step's -- bounds nothing."""
    assert ship_step.deadline_of(None) is None
    assert ship_step.deadline_of(fix_pass.Journal(Path("d"))) is None
    before = time.monotonic()
    at = ship_step.deadline_of(fix_pass.Journal(Path("d"), left=lambda: 30.0))
    assert at is not None and before + 30 <= at <= time.monotonic() + 30


def test_the_pass_journal_counts_down_to_its_deadline_and_traces_each_step(capsys):
    journal = fix_pass.pass_journal(Path("d"), time.monotonic() + 600)
    assert journal.left is not None and 590 < journal.left() <= 600
    assert journal.step("collect", lambda: "read") == "read"
    assert capsys.readouterr().out.startswith("fix-pass: step collect at 0s")
    late = fix_pass.pass_journal(Path("d"), time.monotonic() - 1)
    assert late.step("plan", lambda: pytest.fail("ran late"), default="none") == "none"
    assert fix_pass.late_lines(late) == (f"{fix_pass.LATE}: plan",)
    assert fix_pass.late_lines(journal) == (), "a pass in time says nothing about lateness"


def test_release_and_plan_falls_back_to_the_harness_alone(monkeypatch, tmp_path):
    """Each half isolated: a plan that raised still leaves the release, and routes only
    the harness backlog."""
    monkeypatch.setattr(fix_pass.gate_evidence, "newest_release", lambda devkit_dir: "v9")
    cut = []
    monkeypatch.setattr(
        fix_pass.fix_release, "cut_release", lambda *a: cut.append(a) or "released v10"
    )
    monkeypatch.setattr(fix_pass.fix_release, "pending_adoptions", lambda *a: ["carameli"])

    def broken(*_a):
        raise OSError("plan broke")

    monkeypatch.setattr(fix_pass, "decide", broken)
    ctx = _ctx(tmp_path, fix_cycle.DISPATCH)
    journal = fix_pass.Journal(tmp_path)
    release, planned = fix_pass.release_and_plan(Path("ws"), ctx, journal, [], True, None)
    assert release == "released v10" and cut[0][:4] == (Path("ws"), "v9", True, True)
    assert planned == fix_cycle.only_the_harness(None)
    assert journal.crashed, "the plan's crash is the journal's"
    assert all(f.kind != fix_stall.KIND for f in journal.findings), "it judges no blocker"


def test_release_and_plan_files_a_blocker_on_this_passes_own_harness(monkeypatch, tmp_path):
    """2026-12-01 21:44: blockers judged off the line before were filed in the pass that
    had merged one and seen the other go green. Judged here, on this pass's own verdict."""
    monkeypatch.setattr(fix_pass.gate_evidence, "newest_release", lambda devkit_dir: "v9")
    monkeypatch.setattr(fix_pass.fix_release, "cut_release", lambda *a: "")
    monkeypatch.setattr(fix_pass.fix_release, "pending_adoptions", lambda *a: [])
    ctx = _ctx(tmp_path, fix_cycle.DISPATCH)
    old = (NOW - _dt.timedelta(hours=5)).isoformat()
    row = {"when": old, "adopting": ["carameli"], "harness": ["1 harness failure(s) open"]}
    ctx.history_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    harness = fix_cycle.Harness(True, (), ("carameli",))
    monkeypatch.setattr(fix_pass, "decide", lambda *a: (harness, [], [], []))
    journal = fix_pass.Journal(tmp_path)
    fix_pass.release_and_plan(Path("ws"), ctx, journal, [], True, None)
    assert [(f.project, f.kind) for f in journal.findings] == [("carameli", fix_stall.KIND)]
    assert "devkit harness" not in journal.findings[0].detail, "the harness is clean now"


def test_the_release_reads_a_main_red_on_its_own_tag_alone_as_green(monkeypatch, tmp_path):
    """c6c538d9 / devkit #763: v0.11.87's bump merged, its tag run failed, and main stayed
    red on the newest-tag test alone. The release step held for a green main that only
    the tag could make, so it never resumed; the plan still reads the red as red."""
    monkeypatch.setattr(fix_pass.gate_evidence, "newest_release", lambda devkit_dir: "v9")
    cut, seen = [], []
    monkeypatch.setattr(fix_pass.fix_release, "cut_release", lambda *a: cut.append(a) or "")
    monkeypatch.setattr(fix_pass.fix_release, "pending_adoptions", lambda *a: [])
    monkeypatch.setattr(fix_pass, "decide", lambda *a: seen.append(a[1]) or ((), (), (), ()))
    red = fix_plan.Failure(
        fix_plan.BRANCH,
        fix_cycle.DEVKIT,
        0,
        "main",
        "u",
        signature=(f"tests/test_new_project.py::{fix_plan.RELEASE_TEST}",),
    )
    ctx = _ctx(tmp_path, fix_cycle.DISPATCH)
    fix_pass.release_and_plan(Path("ws"), ctx, fix_pass.Journal(tmp_path), [red], False, None)
    assert cut[0][2] is True, "the release resumes at its tag"
    assert seen == [False], "every other step still sees devkit's main as red"


def test_a_plan_left_for_the_deadline_is_not_said_to_have_raised(monkeypatch, tmp_path):
    """The 23:00 pass of 2026-11-03 read "the plan step raised" in its record, beside a
    `left to the next pass` line naming the plan and no crash anywhere."""
    monkeypatch.setattr(fix_pass.gate_evidence, "newest_release", lambda devkit_dir: "v9")
    monkeypatch.setattr(fix_pass.fix_release, "cut_release", lambda *a: "")
    monkeypatch.setattr(fix_pass.fix_release, "pending_adoptions", lambda *a: [])
    journal = fix_pass.pass_journal(tmp_path, time.monotonic() - 1)
    ctx = _ctx(tmp_path, fix_cycle.DISPATCH)
    _, planned = fix_pass.release_and_plan(Path("ws"), ctx, journal, [], True, None)
    assert planned[0].reasons == (f"{fix_cycle.PLAN_LATE}; only the devkit session goes",)
    assert not journal.crashed


def test_every_step_says_when_it_starts(world, capsys):
    """The 01:00 pass was stopped with nothing in its output past the launches, and the
    rescue had to rebuild the timeline from file times. Each step is now a flushed line."""
    fix_pass.run(world["root"], fix_cycle.PLAN, _launch(), NOW)
    out = capsys.readouterr().out
    for name in ("ship", "read-back", "collect", "plan", "send", "drift", "issues", "migrate"):
        assert f"fix-pass: step {name} at " in out


def _untrusted_ledger(ctx, project: str = "carameli") -> list:
    """The history `send_all` is handed, holding one open untrusted refusal of `project`."""
    detail = fix_pass.fix_loop.untrusted_detail(ctx.root / project)
    found = fix_findings.Finding(fix_pass.fix_loop.UNTRUSTED_KIND, project, detail)
    row = fix_findings.harness_events.event_line(NOW.isoformat(), found.event, found.fields())
    logs = ctx.devkit_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "harness-events.log").write_text(row + "\n", encoding="utf-8")
    return fix_pass.fix_loop.triage.load(ctx.devkit_dir)


def test_a_checkout_nobody_trusted_is_sent_nothing_until_someone_does(world, tmp_path, monkeypatch):
    """0edfe2b4: one refusal was 94 photolab trees over three days, a fresh one each half
    hour, for a step only a person can take. The first refusal says so; the rest wait."""
    ctx = _ctx(tmp_path)
    history = _untrusted_ledger(ctx)
    monkeypatch.setattr(fix_pass.fix_loop.fix_reports, "trusted", lambda _checkout: False)
    # Only one whose prompt the pass cannot answer itself (`fix_reports.trust`).
    monkeypatch.setattr(fix_pass.fix_loop.fix_reports, "trust", lambda _checkout: False)
    go = [fix_plan.Decision(fix_plan.DISPATCH, "red", (failure(),))]
    sent, capped, worst = fix_pass.fix_send.send_all(go, ctx, "claude", items=history)
    assert sent == [] and world["dispatched"] == [] and worst == fix_pass.fix_send.EXIT_OK
    assert capped[0][1] == "held: " + fix_pass.fix_loop.untrusted_detail(ctx.root / "carameli")
    assert fix_stall.tracked(capped[0][1]), "a person's step, never a stale wait"


def _turn_given(monkeypatch) -> list[dict]:
    """The keyword arguments each `fix_claims.Turn` the pass builds is given."""
    given: list[dict] = []

    class Recording(NoOtherPC):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            given.append(kwargs)

    monkeypatch.setattr(fix_pass.fix_send.fix_claims, "Turn", Recording)
    return given


def test_auth_status_is_asked_only_while_the_ledger_says_the_login_is_refused(
    world, tmp_path, monkeypatch
):
    """`claude auth status` starts the CLI, so a pass whose login works never asks it; one
    whose ledger holds this PC's refusal does, and the Turn holds its sessions on a yes:
    ~50 dead d2-trader probes a day on each of two PCs (2026-12-18)."""
    given = _turn_given(monkeypatch)
    asked: list[bool] = []
    monkeypatch.setattr(fix_pass.fix_send, "_signed_out", lambda: asked.append(True) or True)
    ctx = _ctx(tmp_path)
    go = [fix_plan.Decision(fix_plan.DISPATCH, "red", (failure(),))]
    fix_pass.fix_send.send_all(go, ctx, "claude", items=[])
    assert asked == [] and given[-1]["signed_out"] is False
    found = fix_findings.Finding(
        fix_pass.fix_loop.LOGIN_KIND, "devkit", fix_pass.fix_loop.LOGIN_DETAIL
    )
    here = (("host", fix_pass.fix_send.fix_claims.host_name()),)
    fields = found.fields() + here
    row = fix_findings.harness_events.event_line(NOW.isoformat(), found.event, fields)
    logs = ctx.devkit_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "harness-events.log").write_text(row + "\n", encoding="utf-8")
    history = fix_pass.fix_loop.triage.load(ctx.devkit_dir)
    fix_pass.fix_send.send_all(go, ctx, "claude", items=history)
    assert asked == [True] and given[-1]["login_refused"] and given[-1]["signed_out"]


def test_a_checkout_trusted_since_its_refusal_is_sent_at_once(world, tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    history = _untrusted_ledger(ctx)
    monkeypatch.setattr(fix_pass.fix_loop.fix_reports, "trusted", lambda _checkout: True)
    go = [fix_plan.Decision(fix_plan.DISPATCH, "red", (failure(),))]
    sent, capped, _ = fix_pass.fix_send.send_all(go, ctx, "claude", items=history)
    assert len(sent) == 1 and capped == []


def test_an_untrusted_checkout_the_pass_can_answer_for_is_trusted_and_sent(
    world, tmp_path, monkeypatch
):
    """ "run `claude` in <checkout> once and accept the trust prompt" stood on the tray 8
    times; the pass answers the prompt itself and sends the session the same pass."""
    ctx = _ctx(tmp_path)
    history = _untrusted_ledger(ctx)
    monkeypatch.setattr(fix_pass.fix_loop.fix_reports, "trusted", lambda _checkout: False)
    answered: list = []
    monkeypatch.setattr(
        fix_pass.fix_loop.fix_reports, "trust", lambda c: answered.append(c.name) or True
    )
    go = [fix_plan.Decision(fix_plan.DISPATCH, "red", (failure(),))]
    sent, capped, _ = fix_pass.fix_send.send_all(go, ctx, "claude", items=history)
    assert len(sent) == 1 and capped == [] and answered == ["carameli"]


def test_a_dispatch_refused_untrusted_is_answered_not_filed(world, monkeypatch):
    world["failures"] = [failure()]

    def refused(*_args, **_kwargs):
        print("Workspace not trusted. Run `claude` in C:\\x once and accept it.", file=sys.stderr)
        return 1

    monkeypatch.setattr(fix_pass.fix_send, "dispatch", refused)
    monkeypatch.setattr(fix_pass.fix_send.fix_reports, "trust", lambda _checkout: True)
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW) == 0
    text = artifact(world)
    assert "trusted it; sent again next pass" in text
    assert fix_pass.fix_loop.UNTRUSTED_KIND not in text


def test_what_an_untrusted_checkout_cannot_stop(world, tmp_path, monkeypatch):
    """An update is one `gh` call, and the devkit session opens its tree in devkit."""
    ctx = _ctx(tmp_path)
    history = _untrusted_ledger(ctx)
    monkeypatch.setattr(fix_pass.fix_loop.fix_reports, "trusted", lambda _checkout: False)
    for action in (fix_plan.UPDATE, fix_plan.UPSTREAM):
        decision = fix_plan.Decision(action, "n", (failure(),))
        assert fix_pass.fix_send._untrusted(decision, ctx, history) == ""


def test_a_second_devkit_session_waits_for_the_one_still_working(world, tmp_path):
    """Two sessions at one backlog was a waste the dispatch ledger could not see: its
    key changes the moment a new finding lands, while the first session is mid-sweep."""
    upstream = fix_plan.Decision(fix_plan.UPSTREAM, "n", (failure(project="devkit"),))
    busy = fix_pass.fix_loop.Closed(harness_busy="C:/ws/devkit/.claude/worktrees/fix-x")
    sent, capped, _ = fix_pass.fix_send.send_all([upstream], _ctx(tmp_path), "claude", closed=busy)
    assert sent == [] and world["dispatched"] == []
    assert (
        capped[0][1]
        == "held until the devkit session in C:/ws/devkit/.claude/worktrees/fix-x finishes"
    )


SCRAPER_23 = "https://github.com/alexandrec90/social-scraper/pull/23"
ROGUELIKE_52 = "https://github.com/alexandrec90/roguelike/pull/52"


def test_a_consumer_failure_a_devkit_fix_names_waits_for_it(world, tmp_path):
    """f9ebcfd4: a devkit session was sent at social-scraper #23 while #483, whose body
    named it as what it unblocks, had merged and was waiting on adoption. A failure no
    such PR names, or one PR naming only part of the decision, still goes."""
    consumers = (
        failure(project="social-scraper", number=23, url=SCRAPER_23),
        failure(project="roguelike", number=52, url=ROGUELIKE_52),
    )
    upstream = fix_plan.Decision(fix_plan.UPSTREAM, "n", consumers)
    named = fix_pass.fix_loop.Closed(
        devkit_fixes=((483, f"unblocks {ROGUELIKE_52} and\n{SCRAPER_23}, once released"),)
    )
    sent, capped, _ = fix_pass.fix_send.send_all([upstream], _ctx(tmp_path), "claude", closed=named)
    assert sent == [] and world["dispatched"] == []
    assert capped[0][1] == "pending devkit #483, which names every failure it is for"
    part = fix_pass.fix_loop.Closed(devkit_fixes=((483, f"unblocks {SCRAPER_23}"),))
    sent, capped, _ = fix_pass.fix_send.send_all([upstream], _ctx(tmp_path), "claude", closed=part)
    assert len(sent) == 1 and capped == []


def test_named_by_matches_a_whole_url_across_prs():
    decision = fix_plan.Decision(
        fix_plan.UPSTREAM,
        "n",
        (failure(url=SCRAPER_23), failure(kind=fix_plan.LEDGER, url="")),
    )
    named_by = fix_pass.fix_send.named_by
    assert (
        named_by(decision, ((9, f"({SCRAPER_23})"), (7, f"see {SCRAPER_23}."))) == "devkit #7, #9"
    )
    assert named_by(decision, ((9, f"{SCRAPER_23}4"), (8, f"{SCRAPER_23}/files"))) == ""
    ledger_only = fix_plan.Decision(fix_plan.UPSTREAM, "n", (failure(kind=fix_plan.LEDGER),))
    assert named_by(ledger_only, ((9, "anything"),)) == "", "the backlog is not held"


def test_dispatch_routes_a_branch_to_the_pr_path_and_the_rest_to_a_fresh_one(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(
        fix_pass.fix_prs,
        "dispatch_pr",
        lambda f, root, agent, runner, key, problem: seen.append(("pr", runner)) or 0,
    )
    monkeypatch.setattr(
        fix_pass.fix_prs,
        "dispatch_fresh",
        lambda d, root, agent, runner, key, problem: seen.append(("fresh", runner)) or 0,
    )
    fix_pass.fix_send.dispatch(
        fix_plan.Decision(fix_plan.RESOLVE, "n", (failure(),)), tmp_path, "claude-bg"
    )
    fix_pass.fix_send.dispatch(
        fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(kind=fix_plan.COMMIT),)),
        tmp_path,
        "claude-bg",
    )
    fix_pass.fix_send.dispatch(
        fix_plan.Decision(fix_plan.UPSTREAM, "n", (failure(),)), tmp_path, "claude-bg"
    )
    fix_pass.fix_send.dispatch(
        fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(kind=fix_plan.NIGHTLY),)),
        tmp_path,
        "claude-bg",
    )
    assert [kind for kind, _ in seen] == ["pr", "pr", "fresh", "fresh"]
    assert all(runner is fix_pass.ship_intent.run_quiet for _, runner in seen), (
        "a scheduled pass spawns window-less"
    )


def test_the_release_step_reads_devkits_verdict_and_lands_on_the_record(world):
    """Handed devkit's own default-branch verdict, which decides whether a start can
    succeed, and whether this pass dispatches -- `plan` only says it would."""
    world["branches"]["devkit"] = ("running", None)
    world["release"] = "started -- 1 change(s) v0.11.22 cannot deliver: x"
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude-bg", NOW) == 0
    fix_pass.run(world["root"], fix_cycle.PLAN, "claude-bg", NOW)
    assert world["releases"] == [("v0.11.22", "running", True), ("v0.11.22", "running", False)]
    assert "release  started -- 1 change(s)" in artifact(world)


def test_the_cli_reads_the_switch_from_the_machine_file_and_forces_the_background_agent_when_scheduled(
    monkeypatch, tmp_path
):
    (tmp_path / ".devkit-machine.json").write_text('{"devkit.fixPass": "plan"}', encoding="utf-8")
    root = str(tmp_path)
    seen = []
    monkeypatch.setattr(
        fix_pass, "run", lambda ws, mode, launch, **k: seen.append((mode, launch.agent)) or 0
    )
    assert fix_pass.main(["--scheduled", "--agent", "codex", "--root", root]) == 0
    assert fix_pass.main(["--mode", "dispatch", "--agent", "codex", "--root", root]) == 0
    assert fix_pass.main(["--root", root]) == 0
    assert seen == [
        (fix_cycle.PLAN, "claude-bg"),
        (fix_cycle.DISPATCH, "codex"),
        (fix_cycle.PLAN, "claude-bg"),
    ]


def test_the_scheduled_pass_reads_its_mode_from_the_machine_file_in_root(monkeypatch, tmp_path):
    (tmp_path / ".devkit-machine.json").write_text('{"devkit.fixPass": "plan"}', encoding="utf-8")
    seen = []
    monkeypatch.setattr(fix_pass, "run", lambda r, mode, launch, **k: seen.append((r, mode)) or 0)
    assert fix_pass.main(["--scheduled", "--root", str(tmp_path)]) == 0
    assert seen == [(tmp_path.resolve(), fix_cycle.PLAN)]


def test_the_retired_workspace_flag_is_a_usage_error(monkeypatch, tmp_path):
    """Every scheduled task now passes `--root`; the VS Code workspace file is gone, and a
    flag naming it is refused rather than quietly read for its directory."""
    monkeypatch.setattr(fix_pass, "run", lambda *a, **k: pytest.fail("the pass ran"))
    with pytest.raises(SystemExit) as refused:
        fix_pass.main(["--scheduled", "--workspace", str(tmp_path / "alex.code-workspace")])
    assert refused.value.code == 2


def test_the_parser_defaults_to_the_background_agent_and_no_mode():
    """No mode means the machine file decides, which is the scheduled job's whole
    contract; the agent default is the one a scheduler can open."""
    args = fix_pass.build_parser().parse_args([])
    assert (args.mode, args.agent, args.scheduled) == (None, "claude-bg", False)


def _launch():
    return fix_pass.agent_models.Launch.parse("claude-bg", None, None)


def test_a_dispatching_pass_beside_a_running_one_ships_and_sends_nothing(
    tmp_path, monkeypatch, capsys
):
    """babfee68: a supervised pass and the scheduled one started 21 seconds apart and
    shipped the same intents; the loser's push was refused ("cannot lock ref") and filed
    as a ship failure of a branch that had just shipped."""
    monkeypatch.setattr(fix_pass, "REPO_ROOT", tmp_path / "devkit")
    fix_pass.write_artifact("fix-pass: mode=dispatch\nharness  clean")
    monkeypatch.setattr(fix_pass, "run", lambda *a, **k: pytest.fail("a second pass ran"))
    with fix_pass.worktree.named_lock(tmp_path, fix_pass.RUN_LOCK_NAME, 0.1, 60.0) as held:
        assert held
        code = fix_pass.run_alone(tmp_path, fix_cycle.DISPATCH, _launch(), wait=0.2, stale=60.0)
    assert code == fix_pass.EXIT_OK
    assert "another dispatching pass holds" in capsys.readouterr().out
    # The running pass is usually the scheduled one, in another checkout: left alone,
    # this checkout's record was the previous pass's, read back as this one's.
    record = (tmp_path / "devkit" / fix_pass.ARTIFACT).read_text(encoding="utf-8")
    assert record.startswith("fix-pass: yielded -- another dispatching pass holds")


def test_a_dispatching_pass_holds_the_lock_while_it_runs_and_releases_it(tmp_path, monkeypatch):
    lock = fix_pass.worktree.boxes_root(tmp_path) / fix_pass.RUN_LOCK_NAME
    monkeypatch.setattr(fix_pass, "run", lambda *a, **k: 7 if lock.is_dir() else 0)
    assert fix_pass.run_alone(tmp_path, fix_cycle.DISPATCH, _launch()) == 7
    assert not lock.exists()


def test_a_plan_pass_and_an_unmakeable_lock_run_regardless(tmp_path, monkeypatch):
    """A plan ships and sends nothing, so it never waits; and a lock that could not be made
    at all is no evidence of another pass, so the pass runs as it did before the lock."""
    monkeypatch.setattr(fix_pass, "run", lambda root, mode, launch, deadline=None: 5)
    with fix_pass.worktree.named_lock(tmp_path, fix_pass.RUN_LOCK_NAME, 0.1, 60.0):
        assert fix_pass.run_alone(tmp_path, fix_cycle.PLAN, _launch(), wait=0.1) == 5
    unmakeable = tmp_path / "other"
    unmakeable.mkdir()
    fix_pass.worktree.boxes_root(unmakeable).write_text("a file, not a directory", encoding="utf-8")
    assert fix_pass.run_alone(unmakeable, fix_cycle.DISPATCH, _launch(), wait=0.1) == 5


def test_the_pass_lock_outlives_no_pass_the_watchdog_lets_run():
    """A lock broken while its pass still runs is two passes again; the watchdog stops a
    pass at `TIMEOUT`, so only a lock older than that can be a dead pass's."""
    watchdog = load_script("scripts/fix-pass-watchdog.py")
    assert fix_pass.RUN_LOCK_STALE > watchdog.TIMEOUT.total_seconds()
    assert fix_pass.RUN_LOCK_STALE + fix_pass.RUN_LOCK_WAIT < 2 * watchdog.TIMEOUT.total_seconds()
    # The fire after one the watchdog killed breaks the lock rather than waiting it out.
    assert fix_pass.RUN_LOCK_STALE < watchdog.TIMEOUT.total_seconds() + 5 * 60


def test_a_crash_is_written_to_the_record_before_the_traceback(world, monkeypatch, tmp_path):
    """The first real dispatch died on a TypeError and the artifact still described the
    previous pass; a crash is the one outcome the record must not miss."""

    def boom(ws, mode, launch, **_kwargs):
        raise TypeError("run_quiet() got an unexpected keyword argument 'check'")

    monkeypatch.setattr(fix_pass, "run", boom)
    with pytest.raises(TypeError):
        fix_pass.main(["--mode", "plan", "--root", str(world["root"])])
    assert artifact(world).startswith("fix-pass: CRASHED -- TypeError: run_quiet()")


def test_a_cli_missing_from_path_is_named_before_the_pass_starts(world, monkeypatch, capsys):
    """`gh` installed after a terminal opened is absent from that terminal's PATH; the
    pass died on a `FileNotFoundError` naming no program. It now names it and never
    starts, and tells the reader to open a new terminal -- not to restart a VS Code
    nothing runs in any more."""
    monkeypatch.setattr(fix_pass, "missing_tools", lambda: ["gh"])
    monkeypatch.setattr(fix_pass, "run", lambda *a, **k: pytest.fail("the pass started"))
    code = fix_pass.main(["--mode", "dispatch", "--root", str(world["root"])])
    assert code == fix_pass.EXIT_USAGE
    assert "not usable from this PATH: gh" in capsys.readouterr().err
    assert artifact(world).startswith("fix-pass: FAILED -- not usable from this PATH: gh")
    assert "open a new terminal" in artifact(world)
    assert "VS Code" not in artifact(world)


def test_missing_tools_counts_a_store_alias_and_a_missing_binary_alike(monkeypatch):
    """`python3` found on PATH but exiting 9009 is the Store alias: the ruff hooks refused
    the ship and the post-checkout hook failed `git worktree add`, naming no program."""
    spawned = []

    def fake(argv, **_kwargs):
        spawned.append(argv)
        if argv[0] == "gh":
            raise FileNotFoundError("gh")
        return subprocess.CompletedProcess(argv, 9009 if argv[0] == "python3" else 0)

    monkeypatch.setattr(fix_pass.ship_intent.subprocess, "run", fake)
    assert MISSING_TOOLS() == ["gh", "python3"]
    assert ["python3", "-c", ""] in spawned and ["git", "--version"] in spawned


def test_runs_is_the_exit_code_and_an_unspawnable_binary_is_false(monkeypatch):
    for code, expected in ((0, True), (9009, False)):
        monkeypatch.setattr(
            fix_pass.ship_intent.subprocess,
            "run",
            lambda argv, _c=code, **_k: subprocess.CompletedProcess(argv, _c),
        )
        assert fix_pass.runs(["python3", "-c", ""]) is expected

    def missing(*_a, **_k):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(fix_pass.ship_intent.subprocess, "run", missing)
    assert fix_pass.runs(["gh", "--version"]) is False


def gh_answering(status_code, status_said):
    def fake(argv, **_kwargs):
        if list(argv) == list(fix_pass.GH_PROBE):
            return subprocess.CompletedProcess(argv, status_code, "", status_said)
        if argv[:3] == ["gh", "auth", "status"]:
            # What gh 2.98 says with the network down: the probe must never ask this.
            said = "X Failed to log in to github.com\n- The token in keyring is invalid."
            return subprocess.CompletedProcess(argv, 0, said, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    return fake


def test_github_not_answering_is_not_a_gh_missing_from_path(monkeypatch):
    """f455f3fe: a network blip refused the pass as "not usable from this PATH" with `gh`
    installed and logged in. 08d09ea5 is the same through `gh auth status`, which says
    the token is invalid when it cannot reach GitHub at all; these are `gh api`'s words
    for a dead connection and a dead name, as it printed them."""
    for said in (
        'Get "https://api.github.com/user": proxyconnect tcp: dial tcp 127.0.0.1:9: '
        "connectex: No connection could be made because the target machine actively refused it.",
        'Get "https://api.github.com/user": dial tcp: lookup api.github.com: no such host',
    ):
        monkeypatch.setattr(fix_pass.ship_intent.subprocess, "run", gh_answering(1, said))
        assert MISSING_TOOLS() == [], said


def test_a_token_github_refuses_is_still_a_missing_gh(monkeypatch):
    said = "gh: Bad credentials (HTTP 401)"  # gh 2.98, `GH_TOKEN` set to a bogus token
    monkeypatch.setattr(fix_pass.ship_intent.subprocess, "run", gh_answering(1, said))
    assert MISSING_TOOLS() == ["gh"]


def test_gh_token_refused_is_false_when_gh_cannot_be_run_or_says_nothing_of_it(monkeypatch):
    def unspawnable(*_a, **_k):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(fix_pass.ship_intent.subprocess, "run", unspawnable)
    assert fix_pass.gh_token_refused() is False
    monkeypatch.setattr(fix_pass.ship_intent.subprocess, "run", gh_answering(0, "invalid"))
    assert fix_pass.gh_token_refused() is False, "a status that passed refused nothing"


def test_no_stored_credential_is_a_missing_gh_without_asking_github(monkeypatch):
    spawned = []

    def fake(argv, **_kwargs):
        spawned.append(argv)
        return subprocess.CompletedProcess(argv, 1 if argv[:3] == ["gh", "auth", "token"] else 0)

    monkeypatch.setattr(fix_pass.ship_intent.subprocess, "run", fake)
    assert MISSING_TOOLS() == ["gh"]
    assert list(fix_pass.GH_PROBE) not in spawned


def test_missing_tools_is_empty_when_every_tool_runs(monkeypatch):
    monkeypatch.setattr(
        fix_pass.ship_intent.subprocess,
        "run",
        lambda argv, **_k: subprocess.CompletedProcess(argv, 0),
    )
    assert MISSING_TOOLS() == []


def test_the_bootstrap_provides_every_cli_the_pass_requires():
    """A fresh machine got no `gh` from `bootstrap-machine.ps1`, and the first pass died."""
    script = (REPO_ROOT / "scripts" / "bootstrap-machine.ps1").read_text(encoding="utf-8")
    for tool in fix_pass.REQUIRED_TOOLS:
        wanted = "Test-Runs 'python3'" if tool == "python3" else f"Command = '{tool}'"
        assert wanted in script, tool


def test_an_offline_pass_runs_nothing_and_files_nothing(world, monkeypatch, capsys):
    """2026-11-12: a night without DNS filed eleven `regate-failed` rows and sent four
    ledger fixers that died on their first reply. Offline, the pass now stops before its
    preflight and records why, exiting clean so the watchdog files nothing either."""
    monkeypatch.setattr(fix_pass, "offline", lambda: True)
    monkeypatch.setattr(fix_pass, "missing_tools", lambda: pytest.fail("probed offline"))
    monkeypatch.setattr(fix_pass, "run", lambda *a, **k: pytest.fail("the pass started"))
    code = fix_pass.main(["--mode", "dispatch", "--root", str(world["root"])])
    assert code == fix_pass.EXIT_OK
    assert "offline -- github.com does not resolve" in capsys.readouterr().out
    assert artifact(world).startswith("fix-pass: offline -- github.com does not resolve")


def test_cannot_start_answers_none_on_a_network_with_every_cli(world):
    assert fix_pass.cannot_start() is None


def test_offline_asks_whether_github_resolves():
    def refused(host, port):
        raise OSError("getaddrinfo failed")

    assert OFFLINE(lookup=refused) is True
    assert OFFLINE(lookup=lambda host, port: [("addr",)]) is False


def test_a_switched_off_pass_needs_no_cli(world, monkeypatch):
    monkeypatch.setattr(fix_pass, "missing_tools", lambda: pytest.fail("probed while off"))
    assert fix_pass.main(["--mode", "off", "--root", str(world["root"])]) == 0


def test_the_artifact_is_written_under_logs(tmp_path):
    path = fix_pass.write_artifact("hello", tmp_path)
    assert path == tmp_path / "logs" / "fix-pass.log"
    assert path.read_text(encoding="utf-8") == "hello\n"


def test_a_blocked_intent_is_said_and_never_shipped_in_any_mode(monkeypatch, tmp_path):
    stuck = ship_intent.Intent(
        "carameli", tmp_path, "master", "S", "B", blocked="master is the default branch"
    )
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: [stuck])
    monkeypatch.setattr(
        fix_pass.ship_intent, "ship_one", lambda *a: pytest.fail("a blocked intent never ships")
    )
    journal = fix_pass.Journal(tmp_path)
    lines, refused, failed = fix_pass.ship_intents(
        tmp_path, ["carameli"], fix_cycle.DISPATCH, journal
    )
    assert refused == [] and len(lines) == 1 and not failed
    assert lines[0].startswith("carameli master -- NOT shipped: master is the default branch")
    # Filed, so the devkit session moves the work to a branch -- not left for a person.
    [found] = journal.findings
    assert (found.kind, found.project, found.evidence) == (
        "intent-unshippable",
        "carameli",
        str(tmp_path),
    )


def test_an_elevated_dispatch_hands_the_pass_to_the_scheduled_task(world, monkeypatch, capsys):
    """VS Code ran elevated, so its "Fix What Is Red" pass refused every background
    launch (an elevated `claude --bg` service locks the scheduled pass out for hours) and
    left each for a pass up to 30 minutes away. It now starts that pass at once instead:
    the scheduled task runs with the user's ordinary token."""
    ran = []
    monkeypatch.setattr(fix_pass.agent_tabs, "is_elevated", lambda: True)
    monkeypatch.setattr(fix_pass, "run", lambda *a: pytest.fail("an elevated pass ran in place"))
    monkeypatch.setattr(
        fix_pass.subprocess,
        "run",
        lambda argv, **k: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "SUCCESS", ""),
    )
    fix_pass.write_artifact("fix-pass: mode=plan\nharness  clean")
    assert fix_pass.main(["--mode", "dispatch", "--root", str(world["root"])]) == 0
    assert [argv for argv in ran if argv[0] == "schtasks"] == [
        ["schtasks", "/Run", "/TN", fix_pass.SCHEDULED_TASK]
    ]
    assert "handed to the scheduled task" in capsys.readouterr().out
    # The record is rewritten to say so: the supervisor read the previous plan pass's
    # record back three times, as three clean dispatches, while the task ran elsewhere.
    assert artifact(world).startswith(f"fix-pass: handed to {fix_pass.SCHEDULED_TASK} --")
    installer = load_script("scripts/install-fix-pass-task.py")
    assert fix_pass.SCHEDULED_TASK == installer.TASK_NAME


def test_a_scheduled_task_that_will_not_start_is_said_not_swallowed(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fix_pass, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        fix_pass.subprocess,
        "run",
        lambda argv, **k: subprocess.CompletedProcess(argv, 1, "", "ERROR: Access is denied."),
    )
    assert fix_pass.hand_to_scheduled_task() == fix_pass.EXIT_USAGE
    assert "could not start devkit-fix-pass: ERROR: Access is denied." in capsys.readouterr().err
    record = (tmp_path / fix_pass.ARTIFACT).read_text(encoding="utf-8")
    assert record.startswith("fix-pass: FAILED -- elevated, and could not start devkit-fix-pass")


def test_an_elevated_plan_or_scheduled_pass_still_runs_in_place(world, monkeypatch):
    monkeypatch.setattr(fix_pass.agent_tabs, "is_elevated", lambda: True)
    monkeypatch.setattr(fix_pass, "missing_tools", lambda: [])
    ran = []
    monkeypatch.setattr(
        fix_pass, "run", lambda root, mode, launch, deadline=None: ran.append(mode) or 0
    )
    assert fix_pass.main(["--mode", "plan", "--root", str(world["root"])]) == 0
    assert ran == [fix_cycle.PLAN]


def test_a_carried_intent_is_recorded_under_the_branch_it_went_out_on(monkeypatch, tmp_path):
    """`ship_one` moves an intent off a retired branch; the record named the retired one,
    so "shipped devkit agent/fix-harness-ledger-0927" read as a merged branch going out
    again -- the one thing the supervisor's rehearsal is there to catch."""
    found = ship_intent.Intent("devkit", tmp_path, "agent/x-0927", "S", "B")
    moved = ship_intent.Intent("devkit", tmp_path, "agent/x-0927-2", "S", "B")
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: [found])
    monkeypatch.setattr(fix_pass.fix_loop, "fixers_working", frozenset)
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda *a: ship_intent.Outcome(moved, ship_intent.SHIPPED, "u/pull/9", "u/pull/9"),
    )
    monkeypatch.setattr(
        fix_pass.ship_intent, "retired_at", lambda tree, branch: "2026-09-27T00:00:00Z"
    )
    pointed = []
    monkeypatch.setattr(
        fix_pass.fix_loop.triage,
        "repoint",
        lambda old, new, since, root: pointed.append((old, new, since, root)) or ["r1", "r2"],
    )
    [line], _, _ = fix_pass.ship_intents(tmp_path, ["devkit"], fix_cycle.DISPATCH)
    assert line.startswith(
        "devkit agent/x-0927-2 (carried off agent/x-0927; 2 resolution(s) re-pointed) -- shipped"
    )
    # Its session's resolutions named the retired branch, whose PR merged before they were
    # written: `fix_verify` could never settle them, and reopened them two days on.
    assert pointed == [
        ("agent/x-0927", "agent/x-0927-2", "2026-09-27T00:00:00Z", tmp_path / "devkit")
    ]


def test_an_adopted_branch_re_points_every_resolution_naming_it(monkeypatch, tmp_path):
    """A hand-named branch (32f97dae) never headed a PR, so no merge time bounds which of
    the resolutions naming it are this tree's: all of them are, and `fix_verify` would
    reopen each when `reddit-import-memory-cap` never became a PR."""
    found = ship_intent.Intent("ss", tmp_path, "memory-cap", "S", "B", adopt=True)
    moved = ship_intent.Intent("ss", tmp_path, "agent/memory-cap", "S", "B")
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: [found])
    monkeypatch.setattr(fix_pass.fix_loop, "fixers_working", frozenset)
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda *a: ship_intent.Outcome(moved, ship_intent.SHIPPED, "u/pull/9", "u/pull/9"),
    )

    def never(*_a):
        raise AssertionError("a hand-named branch has no merged PR to ask gh about")

    monkeypatch.setattr(fix_pass.ship_intent, "retired_at", never)
    pointed = []
    monkeypatch.setattr(
        fix_pass.fix_loop.triage,
        "repoint",
        lambda old, new, since, root: pointed.append((old, new, since)) or ["r1"],
    )
    [line], _, _ = fix_pass.ship_intents(tmp_path, ["ss"], fix_cycle.DISPATCH)
    assert line.startswith("ss agent/memory-cap (carried off memory-cap; 1 resolution(s)")
    assert pointed == [("memory-cap", "agent/memory-cap", ship_intent.EVER)]
    outcome = ship_intent.Outcome(moved, ship_intent.SHIPPED, "u/pull/9", "u/pull/9")
    assert ship_step.carried_where(found, outcome, tmp_path) == (
        "ss agent/memory-cap (carried off memory-cap; 1 resolution(s) re-pointed)"
    )


def test_a_refused_intent_is_recorded_by_the_line_that_says_why(monkeypatch, tmp_path):
    """2026-10-02: the record kept the output's tail -- "refused: mment If a secret has
    already been committed, visit https://help.github.com/..." -- and the line naming the
    failed hook, further up, never reached it."""
    one = ship_intent.Intent("sports_betting", tmp_path, "agent/i", "S", "B")
    output = (
        "Detect secrets...........................Failed\n- hook id: detect-secrets\n"
        + "boilerplate a reader needs nothing from\n" * 20
        + "If a secret has already been committed, visit https://help.github.com/x\n"
    )
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: [one])
    monkeypatch.setattr(fix_pass.fix_loop, "fixers_working", frozenset)
    monkeypatch.setattr(fix_pass.ship_step, "provision_for_ship", lambda tree: "")

    def refuse(*_a):
        ship_intent.write_state(tmp_path, {"stage": "refused", "step": "fixers", "output": output})
        return ship_intent.Outcome(one, ship_intent.REFUSED, f"fixers: {output.strip()[-400:]}")

    monkeypatch.setattr(fix_pass.ship_intent, "ship_one", refuse)
    [line], [failure], _ = fix_pass.ship_intents(tmp_path, ["sports_betting"], fix_cycle.DISPATCH)
    assert line == (
        "sports_betting agent/i -- refused: fixers: Detect secrets...........................Failed"
    )
    assert failure.tree == str(tmp_path)


def test_ship_intents_in_plan_mode_only_says_what_it_would_do(monkeypatch, tmp_path):
    one = ship_intent.Intent("carameli", tmp_path, "agent/i", "S", "B")
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: [one])
    monkeypatch.setattr(
        fix_pass.ship_intent, "ship_one", lambda *a: pytest.fail("plan mode ships nothing")
    )
    lines, refused, failed = fix_pass.ship_intents(tmp_path, ["carameli"], fix_cycle.PLAN)
    assert lines == ["carameli agent/i -- would ship: S"] and refused == [] and not failed


def test_not_shipping_says_nothing_of_an_intent_the_dispatch_ships(tmp_path):
    one = ship_intent.Intent("carameli", tmp_path, "agent/i", "S", "B")
    assert ship_step.not_shipping(one, frozenset(), NOW, fix_cycle.DISPATCH) == ""
    assert ship_step.not_shipping(one, frozenset(), NOW, fix_cycle.PLAN) == (
        "carameli agent/i -- would ship: S"
    )


def test_shipped_line_keeps_the_tail_of_a_detail_on_one_line(tmp_path):
    one = ship_intent.Intent("carameli", tmp_path, "agent/i", "S", "B")
    detail = "push rejected\n" + "x" * 300 + "\nremote: the reason"
    line = ship_step.shipped_line(ship_intent.Outcome(one, ship_intent.FAILED, detail), "here")
    assert line.startswith("here -- failed: ") and "\n" not in line
    assert line.endswith("remote: the reason") and len(line) == len("here -- failed: ") + 240


# --- what the last review found ---------------------------------------------------------


def test_green_adoptions_are_merged_before_the_red_is_read(world):
    """Read first, the release whose adoptions just went green held the projects for
    one more pass; merged first, the hold lifts on this one."""
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    assert world["order"] == [
        ("merge", ["carameli", "devkit"]),
        ("collect", ["carameli", "devkit"]),
    ]


def test_a_project_on_hold_is_read_and_fixed_like_any_other(world, monkeypatch):
    """The pass once skipped `devkit.onHold` checkouts, and three "unwire the agent
    hooks" PRs sat red in them indefinitely: a PR that exists is work in flight, and
    nothing but the pass would ever move it."""
    (world["root"] / ".devkit-machine.json").write_text(
        '{"devkit.onHold": ["paused"]}', encoding="utf-8"
    )
    monkeypatch.setattr(
        fix_pass.devkit_project, "known_projects", lambda: ["devkit", "carameli", "paused"]
    )
    seen = []
    monkeypatch.setattr(
        fix_pass.ship_intent, "find_intents", lambda root, projects: seen.append(projects) or []
    )
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    assert seen == [["devkit", "carameli", "paused"]]
    assert world["order"] == [
        ("merge", ["carameli", "devkit", "paused"]),
        ("collect", ["carameli", "devkit", "paused"]),
    ]
    assert "on hold" not in artifact(world)


def _blocked_tree(world, tmp_path, reason: str) -> Path:
    """A fixer's tree, stamped the way `fix-prs` stamps it, holding a blocked report."""
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    tree = tmp_path / "carameli" / ".claude" / "worktrees" / "x"
    (tree / "logs").mkdir(parents=True, exist_ok=True)
    reports = fix_pass.fix_loop.fix_reports
    reports.stamp(
        tree, fix_ledger.decision_key(decision), "n", NOW, problem=fix_ledger.problem_key(decision)
    )
    (tree / reports.BLOCKED_FILE).write_text(reason, encoding="utf-8")
    world["trees"] = [reports.Tree("carameli", tree, "agent/x-0919", reports.read_stamp(tree), ())]
    return tree


def _open_findings(tmp_path):
    triage = fix_pass.fix_loop.triage
    return triage.open_items(triage.load(tmp_path / "devkit"))


def test_a_blocked_report_is_escalated_and_fresh_fixers_follow_its_resolution(world, tmp_path):
    """A blocked fixer used to park its problem as "needs a human" forever. Now it is a
    finding the devkit session takes over, and once that is resolved the problem gets
    fresh fixers -- no person anywhere in the loop."""
    world["failures"] = [failure()]
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    tree = _blocked_tree(world, tmp_path, "needs a database")
    later = NOW + _dt.timedelta(days=30)
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", later)
    assert len(world["dispatched"]) == 1
    text = artifact(world)
    assert "blocked  carameli agent/x-0919 -- needs a database" in text
    assert "filed    carameli fixer-blocked: carameli agent/x-0919: needs a database" in text
    assert "capped   carameli #412 -- escalated: the devkit session has it" in text
    assert "needs a human" not in text
    assert not (tree / "logs" / "fix-blocked.md").exists(), "filed away, so read once"

    [finding] = _open_findings(tmp_path)
    triage = fix_pass.fix_loop.triage
    triage.resolve([finding.id], "the fixture now makes its database", root=tmp_path / "devkit")
    world["trees"] = []
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", later + _dt.timedelta(hours=1))
    assert len(world["dispatched"]) == 2, "resolved, the problem starts over"


def test_a_dispatch_past_the_resend_window_is_sent_again(world):
    """A session that died leaves only its ledger entry; after the window the pass looks
    again rather than saying "already dispatched" for a week."""
    world["failures"] = [failure()]
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW + _dt.timedelta(hours=5))
    assert len(world["dispatched"]) == 1
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW + _dt.timedelta(hours=7))
    assert len(world["dispatched"]) == 2


def test_fixers_go_while_the_failure_moves_and_escalate_when_it_does_not(world, tmp_path):
    """The retry policy end to end: a fixer pushes (new sha) and the same test is still
    red -- one more; again -- the devkit session, filed with the problem as its key. A
    fixer that changed what fails made progress, and goes."""
    for sha in ("a1", "b2", "c3"):
        world["failures"] = [failure(sha=sha)]
        fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    assert len(world["dispatched"]) == 2
    text = artifact(world)
    assert "escalated to the devkit session: 2 fixer session(s) left it red and unchanged" in text
    assert "filed    carameli fixers-exhausted: carameli #412" in text
    problem = fix_ledger.problem_key(fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),)))
    assert [i.fields.get("key") for i in _open_findings(tmp_path)] == [problem]
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    assert "escalated: the devkit session has it" in artifact(world)
    assert len(_open_findings(tmp_path)) == 1, "filed once, not once per pass"
    world["failures"] = [failure(sha="d4", signature=("tests/test_other.py::t",))]
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    assert len(world["dispatched"]) == 3


def test_a_step_that_raises_is_filed_and_the_devkit_session_still_goes(
    world, monkeypatch, tmp_path
):
    """The crash that stops every later step is the one a self-correcting loop cannot
    report. Collecting the red raises here, and the devkit session still goes -- at the
    backlog that now carries the crash."""
    world["backlog"] = failure(
        kind=fix_plan.LEDGER, project="devkit", number=0, head="", signature=("x",)
    )

    def boom(*_a, **_k):
        raise RuntimeError("gh answered garbage")

    monkeypatch.setattr(fix_pass.fix_red, "collect_red", boom)
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW) == fix_pass.EXIT_FAILED
    assert world["dispatched"] == [(fix_plan.UPSTREAM, "claude")]
    text = artifact(world)
    assert "filed    devkit pass-step-crashed: fix-pass step 'collect' raised RuntimeError" in text
    [found] = _open_findings(tmp_path)
    assert Path(found.fields["evidence"]).read_text(encoding="utf-8").startswith("Traceback")


def test_a_plan_that_raises_sends_only_the_devkit_session(world, monkeypatch):
    world["failures"] = [failure(number=2)]
    world["backlog"] = failure(
        kind=fix_plan.LEDGER, project="devkit", number=0, head="", signature=("x",)
    )
    monkeypatch.setattr(fix_pass.fix_plan, "plan", lambda *a: [][1])
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    assert world["dispatched"] == [(fix_plan.UPSTREAM, "claude")]
    assert "the plan step raised; only the devkit session goes" in artifact(world)


def test_plan_mode_says_what_it_would_file_and_files_nothing(world, tmp_path):
    world["friction"] = [
        fix_pass.Finding(
            "poll", "carameli", "sleep N", event=fix_pass.fix_loop.fix_findings.FRICTION
        )
    ]
    fix_pass.run(world["root"], fix_cycle.PLAN, "claude", NOW)
    text = artifact(world)
    assert "filed    would file: carameli poll: sleep N" in text
    assert "ledger   0 open on the harness-defect ledger" in text
    assert _open_findings(tmp_path) == []


def test_friction_is_filed_once_while_it_stays_open(world, tmp_path):
    world["friction"] = [
        fix_pass.Finding(
            "poll", "carameli", "sleep N", event=fix_pass.fix_loop.fix_findings.FRICTION
        )
    ]
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    assert len(_open_findings(tmp_path)) == 1
    assert "ledger   1 open on the harness-defect ledger" in artifact(world)


def test_every_pass_leaves_a_line_in_the_history(world):
    """The record is overwritten per pass, so a run of passes that sent nothing left no
    trace of having happened; the history is what shows it."""
    world["failures"] = [failure()]
    for _ in range(2):
        fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    path = world["root"] / "devkit" / fix_pass.HISTORY
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [len(line["sent"]) for line in lines] == [1, 0]
    assert "already dispatched" in lines[1]["capped"][0]
    assert lines[1]["harness"] == "clean"


def test_the_history_keeps_only_its_last_lines(world, monkeypatch):
    monkeypatch.setattr(fix_pass, "HISTORY_KEEP", 3)
    for _ in range(5):
        fix_pass.run(world["root"], fix_cycle.PLAN, "claude", NOW)
    path = world["root"] / "devkit" / fix_pass.HISTORY
    assert len(path.read_text(encoding="utf-8").splitlines()) == 3


def test_append_history_starts_the_file_and_appends_to_it(tmp_path):
    account = fix_cycle.Account(fix_cycle.PLAN, fix_cycle.harness_state({}, True, []))
    path = fix_pass.append_history(account, NOW, tmp_path)
    assert path == tmp_path / fix_pass.HISTORY
    fix_pass.append_history(account, NOW, tmp_path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["mode"] for line in lines] == [fix_cycle.PLAN] * 2


def test_publish_prints_writes_the_record_and_adds_a_history_line(tmp_path, capsys):
    account = fix_cycle.Account(fix_cycle.PLAN, fix_cycle.harness_state({}, True, []))
    path = fix_pass.publish(account, NOW, tmp_path)
    assert path == tmp_path / fix_pass.ARTIFACT
    assert path.read_text(encoding="utf-8").strip() == fix_cycle.render(account).strip()
    assert f"fix-pass: record at {path}" in capsys.readouterr().out
    assert len((tmp_path / fix_pass.HISTORY).read_text(encoding="utf-8").splitlines()) == 1


def test_a_pr_behind_a_red_base_waits_for_the_bases_fixer(world):
    """The 09-19 pass: carameli's master, #379 and #381, three sessions in one second."""
    world["failures"] = [failure(number=379), failure(number=381, signature=())]
    world["branches"]["carameli"] = (False, red_main(project="carameli"))
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    assert world["dispatched"] == [(fix_plan.DISPATCH, "claude")]
    text = artifact(world)
    assert "sent     carameli origin/main -- dispatch" in text
    assert "held     carameli #379 -- held: origin/main is red in carameli" in text
    assert "held     carameli #381 -- held: origin/main is red in carameli" in text


def test_an_open_adoption_goes_and_holds_only_its_own_projects_other_prs(world):
    """The release was still being adopted because this PR was red, and this PR was held
    because the release was still being adopted -- and so was every other project's."""
    world["pending"] = ["carameli"]
    adoption = failure(
        number=7, head="agent/auto/devkit-upgrade-v0-11-22-0921", signature=("lint src/a.py",)
    )
    world["failures"] = [
        adoption,
        failure(number=8),
        failure(project="devkit", number=9, signature=("tests/test_d.py::t",)),
    ]
    fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW)
    assert world["dispatched"] == [(fix_plan.DISPATCH, "claude")] * 2
    text = artifact(world)
    assert "harness  clean" in text
    assert "adopting carameli" in text
    assert "sent     carameli #7 -- dispatch" in text
    assert "sent     devkit #9 -- dispatch" in text
    assert "held     carameli #8 -- held until the newest release is adopted in carameli" in text


def test_a_failed_ship_is_the_exit_code(world, monkeypatch):
    one = ship_intent.Intent("carameli", Path("t"), "agent/i-0919", "S", "B")
    world["intents"] = [one]
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda intent, python, base: ship_intent.Outcome(intent, ship_intent.FAILED, "push: no"),
    )
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW) == fix_pass.EXIT_FAILED
    assert "shipped  carameli agent/i-0919 -- failed: push: no" in artifact(world)
    assert "filed    carameli ship-failed: carameli agent/i-0919: push: no" in artifact(world)


def test_a_ship_github_failed_is_deferred_and_filed_nowhere(world, monkeypatch):
    """a0287c8b, 4d942641: GitHub's own 500s filed two ships as harness defects."""
    one = ship_intent.Intent("carameli", Path("t"), "agent/i-0919", "S", "B")
    world["intents"] = [one]
    said = "pr: HTTP 500 (https://api.github.com/repos/o/r/labels/automerge)"
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda intent, python, base: ship_intent.Outcome(intent, ship_intent.DEFERRED, said),
    )
    assert fix_pass.run(world["root"], fix_cycle.DISPATCH, "claude", NOW) != (fix_pass.EXIT_FAILED)
    assert f"shipped  carameli agent/i-0919 -- deferred: {said}" in artifact(world)
    assert "ship-failed" not in artifact(world)


def test_dispatching_a_refused_commit_sets_its_intent_aside(monkeypatch, tmp_path):
    """With the intent gone, the fixer's edits are a dirty tree with no intent -- a
    session still working -- until it ships; the next pass does not re-run the commit
    stage over half of them."""
    tree = tmp_path / "carameli" / ".claude" / "worktrees" / "i"
    (tree / "logs").mkdir(parents=True)
    (tree / ship_intent.INTENT_FILE).write_text("S\n\nB\n", encoding="utf-8")
    refused = failure(
        kind=fix_plan.COMMIT,
        number=0,
        head="agent/i-0919",
        signature=("commit refused",),
        tree=str(tree),
    )
    keys = []
    monkeypatch.setattr(
        fix_pass.fix_prs,
        "dispatch_pr",
        lambda f, root, agent, runner, key, problem: keys.append(key) or 0,
    )
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (refused,))
    assert fix_pass.fix_send.dispatch(decision, tmp_path, "claude") == 0
    assert keys == [fix_ledger.decision_key(decision)]
    assert not (tree / ship_intent.INTENT_FILE).exists()
    assert (tree / ship_intent.REFUSED_FILE).read_text(encoding="utf-8") == "S\n\nB\n"
    (tree / ship_intent.INTENT_FILE).write_text("S\n", encoding="utf-8")
    monkeypatch.setattr(fix_pass.fix_prs, "dispatch_pr", lambda *a: 1)
    assert fix_pass.fix_send.dispatch(decision, tmp_path, "claude") == 1
    assert (tree / ship_intent.INTENT_FILE).exists(), "a session that did not open leaves it"


def test_decide_is_the_plan_the_classes_and_the_phase_over_what_was_read():
    harness, go, held, skipped = fix_pass.decide([failure(number=2)], True, "v0.11.22", [], ())
    assert harness.clean and [d.action for d in go] == [fix_plan.DISPATCH]
    assert held == [] and skipped == []


def test_decide_hands_the_adoption_prefixes_to_the_classes():
    """A ratchet red on an adoption may be the ratchet itself moving, which is devkit's
    (the v0.11.21 fan-out). Classed without the prefixes it read as the PR's own ratchet,
    and the harness stayed clean while the adoption waited on a fixer that cannot help."""
    ratchet = (
        "scripts/hooks/tests/test_structure_check.py::test_nothing_is_new_or_worse_than_the_baseline",
    )
    red = failure(head="agent/auto/devkit-upgrade-v0-11-25-0926", signature=ratchet)
    prefixes = ("agent/auto/devkit-upgrade-", "agent/devkit-upgrade-")
    harness, _, _, _ = fix_pass.decide([red], True, "v0.11.25", [], prefixes)
    assert not harness.clean and harness.reasons == ("1 harness failure(s) open",)


def test_a_session_working_in_a_branch_tree_holds_a_fixer_for_that_branch(world, tmp_path):
    """The first supervised run sent a fixer into the worktree an interactive session was
    in. A live session there is a wait, and the record says whose."""
    busy = fix_pass.fix_loop.Closed(busy={("carameli", "agent/x-0919"): "C:/t/x"})
    sent, capped, _ = fix_pass.fix_send.send_all(
        [fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))],
        _ctx(tmp_path),
        "claude",
        closed=busy,
    )
    assert sent == [] and capped[0][1] == "a session is working in C:/t/x"
    other = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(head="agent/y"),))
    assert fix_pass.fix_send.send_all([other], _ctx(tmp_path), "claude", closed=busy)[0]


def test_a_session_in_a_consumers_branch_tree_never_holds_the_devkit_session(world, tmp_path):
    """2026-10-02 supervision: sports_betting's refused intent was folded with the ledger
    into the one upstream decision, and the idle interactive session in that intent's
    tree capped it on every pass -- the backlog grew 0 -> 1 -> 2 with no devkit session
    sent. That session opens a fresh devkit tree (`dispatch_fresh`), never the branch's."""
    refused = failure(project="sports_betting", kind=fix_plan.COMMIT, number=0, head="worktree-h")
    upstream = fix_plan.Decision(fix_plan.UPSTREAM, "n", (refused,))
    busy = fix_pass.fix_loop.Closed(busy={("sports_betting", "worktree-h"): "C:/t/h"})
    sent, capped, _ = fix_pass.fix_send.send_all([upstream], _ctx(tmp_path), "claude", closed=busy)
    assert capped == [] and len(sent) == 1
    assert world["dispatched"] == [(fix_plan.UPSTREAM, "claude")]


def test_a_tree_without_the_projects_pre_commit_is_provisioned_before_it_ships(
    monkeypatch, tmp_path
):
    """2026-10-02 supervision: sports_betting's worktree-harmonic-humming-kay had no
    `.venv`, nor had its checkout, so `ship.py --fix` refused ("provision first") on every
    pass and the refusal went to a devkit session. Provisioning is one command, and
    anything a script can do, no session does. The interpreter is read after it, so the
    commit stage runs with the `.venv` just made."""
    tree = tmp_path / "tree"
    one = ship_intent.Intent("sports_betting", tree, "worktree-h", "S", "B")
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: [one])
    order: list[str] = []
    monkeypatch.setattr(fix_pass.ship_step, "provision_for_ship", PROVISION_FOR_SHIP)
    monkeypatch.setattr(fix_pass.sweep, "source_checkout", lambda root: tmp_path / "checkout")
    step = fix_pass.worktree.ProvisionStep("uv sync", ("uv", "sync"))
    monkeypatch.setattr(fix_pass.worktree, "plan_provision", lambda path, quiet: (step,))
    monkeypatch.setattr(
        fix_pass.worktree,
        "run_provision",
        lambda path, steps: order.append(f"provision {path.name}") or (True, ["provisioned"]),
    )
    monkeypatch.setattr(
        ship_step.push_gate, "interpreter", lambda root: order.append("ask") or "py"
    )
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda i, p, b: order.append(f"ship {p}") or ship_intent.Outcome(i, "shipped", "u"),
    )
    lines, _, _ = fix_pass.ship_intents(tmp_path, ["sports_betting"], fix_cycle.DISPATCH)
    assert order == ["provision tree", "ask", "ship py"]
    assert lines[0] == "sports_betting worktree-h -- provisioned its toolchain: uv sync"

    # A tree whose own pre-commit is there is left as it is.
    order.clear()
    (tree / ".venv" / "Scripts").mkdir(parents=True)
    (tree / ".venv" / "Scripts" / "pre-commit.exe").write_text("", encoding="utf-8")
    (tree / ".venv" / "bin").mkdir(parents=True)
    (tree / ".venv" / "bin" / "pre-commit").write_text("", encoding="utf-8")
    fix_pass.ship_intents(tmp_path, ["sports_betting"], fix_cycle.DISPATCH)
    assert order == ["ask", "ship py"]


def test_a_failed_provision_is_said_and_the_ship_still_tries(monkeypatch, tmp_path):
    """The commit stage's refusal is still the failure the plan places; the record says
    why the tree had no toolchain to refuse with."""
    one = ship_intent.Intent("sports_betting", tmp_path / "t", "worktree-h", "S", "B")
    monkeypatch.setattr(fix_pass.ship_intent, "find_intents", lambda root, projects: [one])
    monkeypatch.setattr(fix_pass.ship_step, "provision_for_ship", PROVISION_FOR_SHIP)
    monkeypatch.setattr(fix_pass.sweep, "source_checkout", lambda root: root)
    step = fix_pass.worktree.ProvisionStep("uv sync", ("uv", "sync"))
    monkeypatch.setattr(fix_pass.worktree, "plan_provision", lambda path, quiet: (step,))
    failed = ["FAILED provision: uv sync failed: no Python 3.12"]
    monkeypatch.setattr(fix_pass.worktree, "run_provision", lambda path, steps: (False, failed))
    monkeypatch.setattr(ship_step.push_gate, "interpreter", lambda root: "py")
    monkeypatch.setattr(
        fix_pass.ship_intent, "ship_one", lambda i, p, b: ship_intent.Outcome(i, "shipped", "u")
    )
    lines, _, _ = fix_pass.ship_intents(tmp_path, ["sports_betting"], fix_cycle.DISPATCH)
    assert lines[0] == (
        "sports_betting worktree-h -- FAILED to provision: "
        "FAILED provision: uv sync failed: no Python 3.12"
    )
    assert lines[1].startswith("sports_betting worktree-h -- shipped")


def test_a_refused_ships_detail_is_one_record_line(world, monkeypatch):
    one = ship_intent.Intent("carameli", Path("t"), "agent/i-0919", "S", "B")
    world["intents"] = [one]
    detail = "fixers: check yaml...Passed\nDetect secrets....Failed\n\n- hook id: detect-secrets\n"
    monkeypatch.setattr(
        fix_pass.ship_intent,
        "ship_one",
        lambda i, p, b: ship_intent.Outcome(i, ship_intent.REFUSED, detail),
    )
    monkeypatch.setattr(
        fix_pass.ship_intent, "refusal_failure", lambda o, b: failure(kind=fix_plan.COMMIT)
    )
    root = world["root"]
    lines, _, _ = fix_pass.ship_intents(root, ["carameli"], fix_cycle.DISPATCH)
    assert lines == [
        "carameli agent/i-0919 -- refused: fixers: check yaml...Passed Detect secrets....Failed - hook id: detect-secrets"
    ]


def test_a_pass_started_outside_utf8_mode_reruns_itself_in_it(monkeypatch):
    """A launcher that is neither the watchdog nor the task dispatcher got the
    `'charmap' codec can't decode byte 0x9d` traceback from a reader thread; the pass
    now puts itself in UTF-8 mode, and hands back the rerun's exit code."""
    ran = []
    handles = []

    def fake_run(argv, *, check, creationflags, stdin=None):
        ran.append(argv)
        handles.append(stdin)
        return subprocess.CompletedProcess(argv, 4)

    monkeypatch.setattr(fix_pass.subprocess, "run", fake_run)
    monkeypatch.setattr(fix_pass.sweep, "console_python", lambda: "python.exe")
    assert fix_pass.in_utf8_mode(["--mode", "plan"], utf8_mode=0) == 4
    assert ran == [
        ["python.exe", "-X", "utf8", str(REPO_ROOT / "scripts" / "fix-pass.py"), "--mode", "plan"]
    ]
    # Handed no std handle at all, a `CREATE_NO_WINDOW` child writes to a hidden console
    # of its own: `fix-pass.py --mode plan` from a terminal printed nothing, not even the
    # record's path (2026-10-03). Naming any one makes Windows pass the other two through.
    assert handles == [subprocess.DEVNULL], "the rerun's output never reached the caller"
    assert fix_pass.in_utf8_mode(["--mode", "plan"], utf8_mode=1) is None
    assert len(ran) == 1, "a pass already in UTF-8 mode started a second one"
