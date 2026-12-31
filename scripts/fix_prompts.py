#!/usr/bin/env python3
"""What each dispatched session is told, as one function per shape of red.

Split out of `fix_plan.py`, which decides *what* gets a session; this is the words.
Every prompt names the failure the way the record does (`fix_plan.name_of`), the
evidence directory, the branch the worktree is on and the finish line -- which is the
intent file `.claude/ship-intent.md` describes, never a commit or a push. A fixer fixes
and stops; everything a script can do -- merging the base in, committing, pushing,
opening or updating the PR, reading the gate -- the pass does, because a session's
turn spent on any of it is the expensive way to run a command. What a fixer cannot do
it says in `logs/fix-blocked.md` (`fix_reports.BLOCKED_FILE`), the one channel back.
The conflict prompt names no failure on purpose: the gate cannot have run against an
unmergeable head, and a resolver told "also fix the tests" fixes the wrong thing.

Stdlib only, no `gh`. Tested in `tests/test_fix_prompts.py`.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_worktrees as aw
import harness_events
from e2e_results import CONTRACT as E2E_CONTRACT
from e2e_results import DEPLOY_CONTRACT, HEALTH_CONTRACT, MEDIUM_CONTRACT, is_missing
from fix_plan import (
    ALERT_ENTRY,
    COMMIT,
    CONFLICT,
    DEPENDABOT_EVIDENCE,
    DEPLOY,
    EVIDENCE_DIR,
    LEDGER,
    LOCAL,
    MEDIUM_TIER,
    PR,
    PROJECT_OWNED,
    HOLD_ENTRY,
    LIBRARY_ENTRY,
    RUNTIME_ENTRY,
    RUNTIME_HEALTH,
    SERVICE_ENTRY,
    UNCOVERED_ENTRY,
    UNFETCHABLE_ENTRY,
    Failure,
    describe,
    is_coverage,
    is_runner_side,
    is_unstarted,
    name_of,
)
from fix_reports import BLOCKED_FILE, FRICTION_FILE, PROMPT_PERSON_STEP, REFUSED_FILE
from harness_triage import ARTIFACT as _TRIAGE_ARTIFACT
from junit_report import READABLE
from ship_intent import INTENT_FILE, REFUSAL_LINE, REFUSED, STATE_FILE, read_state

# What FINISH says of `run-tests.py` run bare, true of a tree whose runner picks the tests
# for what changed (devkit's) and conditional for any other tree the session cuts.
RUNNER_SENTENCE = (
    "python scripts/run-tests.py with no arguments picks the "
    "tests for what changed where its --help says so, as devkit's does, adding the "
    "contract tests that read every module, which no changed file names. A runner that "
    "runs the whole suite bare is given the test files for what you changed instead: "
    "a whole suite or a whole test directory is the gate's to run, not yours. "
)

# What replaces it in a tree whose runner runs the whole suite bare (`for_runner`). The
# conditional alone did not hold: carameli's fixer read --help and ran the runner bare
# in one call, its prompt's "where its --help says so" taken for "run it" (028caaaf).
# The call is spelled out: data-lake's fixer read its runner's --help, which listed no
# test paths, and ran pytest by hand instead (b8b42ded).
SUITE_RUNNER_SENTENCE = (
    "In this tree python scripts/run-tests.py with no arguments runs the whole suite, so "
    "never run it bare or on a whole test directory: give it the test files for what "
    "you changed as its arguments, python scripts/run-tests.py tests/test_a.py "
    "tests/test_b.py, whatever its --help lists, and the contract tests that read every "
    "module, which no changed file names -- a whole suite is the gate's to run, not yours. "
)

# Where an unattended session reads how to finish: the vendored reference that replaced
# the `ship` skill once the harness deferred `/ship` to Claude Code's built-in, which only
# a person can start.
SHIP_INTENT_DOC = ".claude/ship-intent.md"

# How a fixer waits for its own checks. The rule every session loads says it, and a fixer
# still sat in an until loop on a run moved out at its 600 s timeout (fbf4aebc, the rule's
# own fix having failed before it): this prompt tells it that ending with no intent reads
# as dying, so it must also say that ending on a pending task does not
# (`fix_reports.awaiting_task`). "Never wait in a sleep or until loop" read as a ban on
# loops alone: a fixer slept 45 s once before reading a build it had backgrounded (f477f78b).
WAIT_SENTENCE = (
    "Start a run that may take minutes with run_in_background, do what else is left, and "
    "then end your turn: its notice wakes you, as it does for a call Claude Code moves to "
    "the background itself, and the pass reads a session with a background task out as "
    "still working, not as dead. Never hold your turn to wait for it: no until loop, and "
    "not even one sleep before a look at its output. "
)

# Ledger fixers averaged 45 turns at up to 240k of context (2026-11-21..26): devkit's
# most-read modules are 95-320 KB, and one whole Read stays in every later turn. Test
# runs per session reached 66. No quotes or backticks: the prompt crosses a wt command line.
READ_SENTENCE = (
    "Find code with Grep before you read it, and read a file over a few hundred lines in "
    "parts, with offset and limit at the lines Grep named, never whole: a whole read of a "
    "large module stays in every later turn of this session. "
)
TEST_RUNS_SENTENCE = (
    "Run the failing tests once before you change anything and once after, then the "
    "checks below once. Give the run before the change just those files, python "
    "scripts/run-tests.py --only tests/test_a.py where its --help lists it, so that it "
    "takes seconds: without --only the contract tests come along, a minute or more of them, "
    "and the bare run at the end has them anyway. Do not re-run the tests after each edit, "
    "since the output of every run also stays in every later turn. "
)

# devkit's own ratchet, vendored nowhere. `for_ratchets` drops the clause for a session in
# any other tree: "where the tree has it" alone did not hold, and a tvshell fixer ran the
# script its project has never had (954a0ee5).
HOT_BUDGET = "scripts/hot-budget.py"
HOT_BUDGET_CLAUSE = f" and, where the tree has it, python {HOT_BUDGET} for the instruction files"

# The checks a session runs before it ships. #1230 was shipped by a session whose prompt named
# none: it merged with two functions no test named, and every PR against main was red
# until a fixer came.
CHECKS = (
    "When it is done, run each of these with this tree's own .venv interpreter, not the "
    "python on PATH, which can lack ruff and mypy, and a project's older lint runner then "
    "skips both and still says clean: the targeted tests, the "
    "linter -- python scripts/lint-all.py over every file you changed, the tests "
    "included: python scripts/lint-all.py --changed, which takes the whole working-tree "
    "diff, so no changed file is left out of its scope; --paths with every changed file "
    "only where it has no --changed. It lints only the kinds it has a linter for, and "
    "names the changed files it has none for (workflow YAML, Markdown): those are the "
    "commit hooks' and the gate's, not a gap to fill by hand -- and the ratchets the gate "
    "runs -- python scripts/hooks/structure_check.py, python scripts/hooks/untested_symbols.py"
    f"{HOT_BUDGET_CLAUSE} -- in every tree you changed. "
    f"{RUNNER_SENTENCE}"
    f"{WAIT_SENTENCE}"
)

# How every prompt's body ends. The ship intent is the finish line and the blocked file
# is the only other way out, for the blockers `STOP` names right after it; both are
# files, so the pass reads the outcome without a session. Nothing to change is still an
# intent (`ship_intent.EMPTY`): a fixer whose nightly was green at the tip left neither
# file, and the pass filed it as a dead session (79ce2440).
FINISH = (
    f"{CHECKS}"
    f"Then ship it with the intent file {SHIP_INTENT_DOC} describes and stop: the fix pass "
    "commits, pushes, opens or updates the PR and reads what the gate says. A failure "
    "already fixed where this tree was cut, with nothing left to change, ships the same "
    f"way: {INTENT_FILE.as_posix()} saying what fixed it, which the pass sets aside and "
    "opens no PR for -- a session that ends with neither an intent nor the blocked file "
    "reads to the pass as one that died. Nobody is "
    "watching this session, so never ask a question and never end on one: a choice "
    "between approaches is yours -- the option you would recommend is the decision, so do "
    "it and give the reason and the alternatives in the intent. Only if one of the "
    f"blockers below stands in the way, write {BLOCKED_FILE.as_posix()} naming it, in a "
    "sentence or two, and stop. "
    "Fix causes, not instances: whatever cost you turns is fixed where it comes from, so "
    "the next session cannot hit it -- a tree with no .venv means the provisioner that "
    "should have run is what gets fixed, with a test -- and a repair to this tree alone "
    "is a workaround. Write and edit files with the Write and Edit tools, never a shell "
    "heredoc or a patch script run through Bash: one whose search text is not in the file "
    "changes nothing and says nothing, where Edit refuses. An append is an Edit that replaces "
    "the file's last lines with themselves plus the new text. A .env, or another file "
    "of KEY=value secrets, is the exception: change its keys with python "
    "scripts/hooks/env-keys.py (list, set KEY with the value on stdin, unset KEY), which "
    "never prints a value, rather than a Read that puts every secret in the transcript. "
    f"{READ_SENTENCE}"
    f"{TEST_RUNS_SENTENCE}"
    f"Either way, if the harness cost you turns -- a refusal, a missing tool, evidence "
    f"that was wrong or absent, an instruction that sent you the wrong way -- put one line "
    f"per thing in {FRICTION_FILE.as_posix()}, and quote the harness words you saw, not "
    f"your paraphrase of them, since the line is filed as written and the session sent "
    f"at it has nothing else: the pass files each for the devkit session, "
    f"which fixes it at the cause, and a cause that lives outside this repository is "
    f"fixed there, not worked around here. End a line whose cause you fixed yourself "
    f"with fixed on this branch: the pass then files it as settled by this branch, not "
    f"as a new job for a fixer."
)

# What the devkit session is told about the harness-defect ledger, when the backlog is
# among its failures. No quotes or backticks: the sentence crosses a `wt` command line.
LEDGER_STEPS = (
    " Work them as .claude/skills/triage-harness/SKILL.md says -- verify each against current code "
    "before believing it, fix what is real, and retire each group with "
    "python scripts/harness_triage.py --resolve-like ID --note WHAT-FIXED-IT --pr BRANCH "
    "once the fix is in your intent; the pass reopens a group whose branch never merges. "
    "Work the groups this prompt names: one filed after this session started is the next "
    "session's, however the log reads when you look again. "
    "A group is on this ledger because the harness saw it fail, which does not put its "
    "cause in devkit: a scheduled job that ran a project's own code -- collectors.py fire "
    "PROJECT runs that project's scrape -- fails on that project or on the machine under "
    "it as often as on the harness, so find where the cause is before fixing, and fix "
    "it in that tree. "
    "A fixers-exhausted, blind-evidence or fixer-blocked group is a problem fixers could "
    "not move: fix what in the harness failed them, and fix the problem itself in the "
    "tree its evidence names, leaving an intent there too. A left-to-do group is a session "
    "that ended by handing the person a job, quoted in the row: do that job in the "
    "project it names, or queue it there in .devkit-queue, and retire the group; a session "
    "must leave no job to anyone. Cut any tree this work needs "
    "with python scripts/agent-worktree.py new from this tree: it carries over this "
    "tree's logs/fix-origin, so that PR merges once green too. Leave its intent in that "
    "tree's logs/ship-intent.md exactly as here, and pass that tree's branch as --pr -- "
    "any repository's branch is accepted. "
    "devkit releases weekly: where a project stays broken until it has your devkit fix, and "
    "only there, end the intent's body with a line reading Release: now."
)

# Every prompt's one exit short of a fix. It used to read "if it cannot be fixed, stop
# and say what is in the way", and a fresh session treated any obstacle as "cannot":
# devkit #387's stopped with the fix one worktree away. So the exit names the only
# blockers that justify it and the obstacles that do not, and asks for the evidence.
# No quotes or backticks, for the same reason as above.


def hop_back(host: str) -> str:
    """The SSH route to an elevated shell on this PC, naming it as a peer does. No fleet
    block lists its own host, so ssh back here left a fixer guessing at the name, and one
    spelled a raw tailnet address (friction 6a6b5049). Every peer's block
    (`fleet_ssh.render_block`) names it by `harness_events.host_name`."""
    return f"ssh to the peer, then ssh {host}, the name every peer gives this PC; {HOP_SHELL}"


# What a hop lands in. Windows OpenSSH opens cmd.exe on some PCs of this fleet, which has
# no `$p` and no `;` (93a18199), and Windows PowerShell 5 on others, which refused a fixer's cmd-style line ("The token '&&' is not a valid statement
# separator") and then its quoting nested through two hops (friction 3d613f98): a script
# file is the one spelling that survives both. No quotes or backticks, as above.
# `powershell`, never `pwsh` (ad6a9a89): desktop-900mt6f's OpenSSH 10.4 preview gives a login
# the machine PATH alone (PowerShell/Win32-OpenSSH#2474), and is refused the Store's `pwsh`
# ("Access is denied") by its full path too, so putting its folder on PATH mends nothing.
HOP_SHELL = (
    "the shell there is cmd.exe or Windows PowerShell 5, by PC: the first runs no PowerShell, "
    "the second refuses &&, and quoting nested through two ssh hops is mangled, so put "
    "the commands in a .ps1 file on that PC and run "
    "powershell -NoProfile -ExecutionPolicy Bypass -File with its path, never pwsh, which "
    "an SSH login may be unable to start"
)


STOP = (
    "Stopping without a fix is for three blockers only: a refusal by the harness or a "
    "tool (quote the exact command), a step only the owner can take -- a sign-in in a "
    "browser with their account, a PC that is powered off, a payment, or making a private "
    "repository public; never a decision, which is yours -- or a fix that must land "
    "outside this repository. An admin right is not one of them: the SSH login to every PC is "
    "an administrator login, so run an elevated command yourself with ssh to that PC, and on "
    f"this PC through a peer ({hop_back(harness_events.host_name())}). Nor is a setting or "
    "secret another PC already has: copy it over ssh without printing it. An obstacle a "
    "session can clear itself "
    "is not one of them: adding a worktree on another branch, fetching or merging a ref, "
    "reproducing the failure, reading code outside the diff, reshaping code to fit a "
    f"limit. If you write {BLOCKED_FILE.as_posix()}, name which of the three it is and "
    "what you tried first. For a step only the owner can take, end it with "
    f"a line {PROMPT_PERSON_STEP} and that step: the pass hands it to the owner only if "
    "it is one of those four, and sends the next fixer at anything else. A fix that waits on another open PR, in any repository, is "
    "none of the three and not yours to merge: put a line Waits on: and the full "
    "github.com URL of that PR in the same file, and the pass holds this until it closes. "
    "A fix merged in devkit that no devkit release carries yet is the same wait: name that "
    "devkit PR, and the pass holds this until a release has it. "
    "Nor is a failure that is only an outage at a site this repository reads: put Waits on: "
    "and the https URL that has to answer, and the pass holds this until a GET of it "
    "returns a body, then re-runs the red run."
)

# Every prompt's first sentence: the role, declared by the one thing that starts a
# fixer, so no session has to infer it. The vendored rules are written for project
# sessions; the two that would otherwise steer a fixer wrong -- the harness guardrail in
# engineering.md and session-scope.md -- each point at .claude/fixer.md for this role.
# The override is spelled here as well as in that file, so a consumer that has not
# pulled the file yet still gets it.
ROLE = (
    "You are a fixer session, dispatched by the fix pass. Read .claude/fixer.md first if "
    "this checkout has it: where it or this prompt differs from a rule written for "
    "project sessions -- the harness is not your job, report a dead end and stop -- "
    "this prompt and that file win."
)


def _framed(body: str) -> str:
    """The body between the role that opens every prompt and the exit that closes it."""
    return f"{ROLE} {body} {STOP}"


# The same reference in a project that has not adopted the release that replaced it.
OLD_SHIP_DOC = ".claude/skills/ship/SKILL.md"


def for_ship_doc(prompt: str, tree: Path) -> str:
    """`prompt` naming the ship reference `tree` holds: a tvshell fixer on v0.11.99 was sent
    to `SHIP_INTENT_DOC`, which its project had not adopted (b9dc71cd)."""
    if (tree / SHIP_INTENT_DOC).is_file() or not (tree / OLD_SHIP_DOC).is_file():
        return prompt
    return prompt.replace(SHIP_INTENT_DOC, OLD_SHIP_DOC)


# A runner that declares `--all` picks the tests for what changed when it is run bare.
RUNNER = Path("scripts") / "run-tests.py"
TARGETED_RUNNER = re.compile(r"add_argument\(\s*[\"']--all[\"']")


def runs_suite_bare(tree: Path) -> bool:
    """Whether `tree`'s own runner, run bare, is the whole suite: what a fixer there is told
    as a fact (`for_runner`). No runner is not one; an unreadable one counts as the suite."""
    path = tree / RUNNER
    if not path.is_file():
        return False
    try:
        return not TARGETED_RUNNER.search(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return True


def for_runner(prompt: str, suite_bare: bool) -> str:
    """`prompt` for a tree whose runner runs the whole suite bare (`suite_bare`): the
    runner sentence said as a fact of that tree, not as a condition its session checks."""
    if not suite_bare:
        return prompt
    return prompt.replace(RUNNER_SENTENCE.strip(), SUITE_RUNNER_SENTENCE.strip())


def for_ratchets(prompt: str, tree: Path) -> str:
    """`prompt` without the ratchet `tree` does not hold (`HOT_BUDGET_CLAUSE`)."""
    if (tree / HOT_BUDGET).is_file():
        return prompt
    return prompt.replace(HOT_BUDGET_CLAUSE, "")


def _ids(sig: tuple[str, ...]) -> str:
    return ", ".join(entry for entry in sig if entry != CONFLICT) or "see the run"


def _logs(failure: Failure) -> str:
    """Where the evidence is -- and, when none came down, that none did.

    Two sessions were told the logs were under `logs/gate/` and spent turns finding the
    directory absent: the run had aged out, or uploaded nothing. Saying so is cheaper.
    A run whose jobs never started a step has no log to read at all, and "no artifact
    came down" gave its fixer no hint of that (carameli PR Gate run 37363944090).
    """
    if failure.kind == LOCAL:
        return _local_logs(failure)
    return _outside(failure) + _actions_logs(failure)


def _outside(failure: Failure) -> str:
    """A sentence per failing check no GitHub Actions run is behind, or "".

    c5153bba: a Cloudflare `Workers Builds` check's fixer was told no artifact came down
    and nothing else, and spent turns finding the log lived on the provider's dashboard.
    """
    if not failure.outside_checks:
        return ""
    named = "; ".join(
        f"`{name}` ({url or 'no details URL'})" for name, url in failure.outside_checks
    )
    return (
        f"Failing outside GitHub Actions: {named}. Such a check is a third-party app's "
        "(Cloudflare, Vercel, ...): `gh run` and the gate's artifacts never hold its log, "
        "only its details URL does -- read it there, through the provider's CLI or API "
        "where this machine has its token, else in the signed-in browser. "
    )


def _actions_logs(failure: Failure) -> str:
    """Where a GitHub Actions run's evidence is -- and, when none came down, that none did."""
    if failure.evidence:
        return (
            f"The gate's own logs are in {EVIDENCE_DIR}/ in this worktree -- read "
            f"{_first_read(Path(failure.evidence))} there first. {GATE_HOST}"
        )
    where = failure.url or "the run"
    if is_unstarted(failure.signature):
        return (
            "No job that failed ever started a step, so there is no log: a runner was "
            "never acquired, or the job's `runs-on` or `if:` never let it start. The pass "
            f"re-runs such a run once before sending anyone; read the run's annotations at "
            f"{where} first, and fix the workflow if they name it. {GATE_HOST}"
        )
    if is_runner_side(failure.signature):
        return (
            "Every job that failed did so in a step of the runner's own (`Set up job`, "
            "`Initialize containers`), before any step of the workflow ran: an action or a "
            "service image it could not fetch. The pass re-runs such a run once before "
            f"sending anyone, so this one failed twice; read its log at {where} first, and "
            f"fix the workflow if a reference in it is wrong. {GATE_HOST}"
        )
    return f"No artifact came down from the run; read it at {where} first. {GATE_HOST}"


def _first_read(evidence: Path) -> str:
    """`READABLE` when a junit report named a failure, else the `.log` files that came down.

    8f622cc6: devkit's own suite reports only in `test-failures.log`, so a prompt naming
    `READABLE` unconditionally sent a fixer after a file that was never written.
    """
    if (evidence / READABLE).is_file():
        return f"{READABLE} (each failing test with its message and traceback), then the .log files"
    logs = sorted(p.relative_to(evidence).as_posix() for p in evidence.rglob("*.log"))
    return ", ".join(logs) if logs else "whatever is there"


def _local_logs(failure: Failure) -> str:
    """Where a local end-to-end run's output is, and how to run it again.

    The inverse of `GATE_HOST`: this red was seen on this very machine, so a fixer can and
    must reproduce it -- and no PR gate will run these tests, so a green gate on the fix
    says nothing about them. The scheduled job re-tests once the fix merges.
    """
    where = (
        f"Its output is in {EVIDENCE_DIR}/ in this worktree -- read "
        f"{_first_read(Path(failure.evidence))} there first."
        if failure.evidence
        else "Its output did not come down."
    )
    return f"{where}{_rerun(failure)}"


def _rerun(failure: Failure) -> str:
    """How this `LOCAL` red is reproduced, by the tier it came from."""
    if failure.workflow == MEDIUM_TIER:
        return MEDIUM_RERUN
    if failure.workflow == RUNTIME_HEALTH:
        return health_rerun(failure.signature)
    if failure.workflow == DEPLOY:
        return ""  # `deploy_body` says how it ran
    return LOCAL_RERUN


# What a scheduled tier's tests ran with that an agent shell lacks. Both tiers run under
# `log-wrap.py --always`, whose `COLOR_ENV` reaches every child, and each runner adds its
# own `RUN_ENV`; the shell has `PY_COLORS=0` instead (`project_settings.AGENT_ENV`). A
# fixer told to run a red test "the same way" without these saw it pass: ruff's fix block
# is coloured only under `FORCE_COLOR` (d789e104). Hyphenated scripts are not importable,
# so these are spelled here and `tests/test_fix_prompts.py` holds them to the sources.
WRAPPER_ENV = {
    "FORCE_COLOR": "1",
    "PY_COLORS": "1",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUNBUFFERED": "1",
}
MEDIUM_ENV = WRAPPER_ENV | {
    "DEVKIT_MEDIUM_TIER": "1",
    "PYTHONUTF8": "1",
    "PYTEST_XDIST_AUTO_NUM_WORKERS": "2",
}
LOCAL_ENV = WRAPPER_ENV | {"DEVKIT_E2E": "1", "PYTHONUTF8": "1"}
HEALTH_ENV = WRAPPER_ENV | {"DEVKIT_HEALTH": "1", "PYTHONUTF8": "1"}


def env_said(env: dict[str, str]) -> str:
    """The sentence telling a fixer the environment a tier ran in, as one `env` prefix."""
    prefix = " ".join(f"{key}={value}" for key, value in env.items())
    return (
        " The environment of that run had variables your shell lacks, so start each run "
        f"with env {prefix} in front of it: a test that reads coloured or buffered output "
        "passes without them and fails there."
    )


# How a local end-to-end red is reproduced, said once wherever one is sent, the upstream
# session included -- whose shared sentence otherwise sends it to a run URL there is none of.
LOCAL_RERUN = (
    f" A Local E2E run happened on this machine, from the static checkout, as python "
    f"{E2E_CONTRACT}; run that same command in the worktree you fix it in, before changing "
    "anything and again after, and say in the intent what it printed."
    f"{env_said(LOCAL_ENV)} devkit's takes the "
    "failing test ids as arguments: name them, since its whole tier holds this machine for "
    "over half an hour while the scheduled jobs run. The PR gate does not run these tests, "
    "so its green is no evidence about them; the scheduled local run re-tests once the fix "
    "merges."
)

# The medium tier's: the same tests the gate runs, on the machine the gate does not.
MEDIUM_RERUN = (
    " A Medium Tier run happened on this machine, on Windows, in a disposable tree at that "
    f"commit, as python {MEDIUM_CONTRACT} over its whole suite, or as the medium_tier command "
    "in the [delivery] table of .devkit.toml where that is set; run the failing tests the "
    "same way in the worktree you fix it in, before changing anything and again after, and "
    f"say in the intent what it printed.{env_said(MEDIUM_ENV)} The PR gate runs on Linux, "
    "so its green is no "
    "evidence about a failure on Windows; the scheduled tier re-tests once the fix merges."
)


# Said where a health fixer is told the job installs its fix: an install that needs an
# administrator fails there, and is another fixer's (`deploy_body`, ea818e7b).
DEPLOY_OWN = " (a deploy that fails there, for want of an administrator say, gets its own fixer)"

# The runtime health check's (`runtime_health.py`): no test ran, a program in use failed,
# and the check stays red until the fix is installed, which no fixer can show in its tree.
HEALTH_RERUN = (
    " The check ran on this machine, in a disposable tree at that commit, as python "
    f"{HEALTH_CONTRACT} under the machine Python; run it the same way in the worktree you fix "
    f"it in, to read what it reads now.{env_said(HEALTH_ENV)} It reads what the installed "
    "programs logged since the code installed now was installed, so it stays red until your "
    "fix is merged and deployed, which the scheduled job does on this machine after the "
    f"merge{DEPLOY_OWN}: its green is not yours to show, and a test that fails without your "
    "fix is."
)

# A red made only of acceptance checks (`ACCEPTANCE_MARK`) came from no script of the
# project's: `acceptance.py` measured its `checks/*.toml`, and a project may have no
# `scripts/health.py` at all. data-lake's fixer was told to run one that does not exist.
ACCEPTANCE_RERUN = (
    " The check ran on this machine: devkit measured the checks/ files of this project at "
    f"that commit, which is no script of this project, so do not look for {HEALTH_CONTRACT} "
    "here; measure it as the acceptance check paragraph below says. It measures the system "
    "as installed, so it stays red until your fix is merged and deployed, which the "
    f"scheduled job does on this machine after the merge{DEPLOY_OWN}: its green is not yours "
    "to show."
)


def acceptance_only(signature: tuple[str, ...]) -> bool:
    """Whether every finding of a runtime health red is an acceptance check's."""
    return bool(signature) and all(ACCEPTANCE_MARK in s for s in signature)


def health_rerun(signature: tuple[str, ...]) -> str:
    """How a runtime health red is reproduced: the project's script, or `acceptance.py`."""
    return ACCEPTANCE_RERUN if acceptance_only(signature) else HEALTH_RERUN


# The gate runs elsewhere, mostly on Linux, and a fixer on this machine: one shipped a fix
# whose only real check it could not run, and said nothing, because local green looked like
# proof. A job may also run on Windows, and tvshell's red E2E job did: its fixer was told
# "ran on Linux", and to test with a runner that deselects that tier (b1e6d3da).
GATE_HOST = (
    "The gate runs on Linux, except a job whose runs-on in the workflow names another "
    "system, as an E2E job's often does: a failure that does not reproduce here is "
    "reasoned from the log, and the intent says what was and was not verified on this "
    "machine. A failure of the E2E job is a test marked ci_e2e, which scripts/run-tests.py "
    "leaves out: run it with python scripts/e2e.py --ci and its test file."
)


def standing_refusal(tree: Path) -> str:
    """The tree's last commit refusal as `step: why`, or "" when its last ship went through.

    carameli #395's fixer was told only the red check, while the tree's
    `ship-state.json` held the real blocker -- an earlier intent the commit stage had
    refused -- and five calls went on finding it (d609d34d).
    """
    state = read_state(tree)
    if state.get("stage") != REFUSED:
        return ""
    lines = [line.strip() for line in str(state.get("output", "")).splitlines() if line.strip()]
    # The line that names the check, then the output's last words, which say why.
    first = [line for line in lines if REFUSAL_LINE.search(line)][:1]
    return f"{state.get('step', 'commit')}: {' | '.join(dict.fromkeys(first + lines[-2:]))[:400]}"


def _refused_too(refusal: str) -> str:
    if not refusal:
        return ""
    return (
        f" This tree also holds an intent ({INTENT_FILE.as_posix()}) the commit stage "
        f"refused, recorded in {STATE_FILE.as_posix()} -- {refusal}. Your work ships "
        "through that same stage, so clear that refusal as part of this fix."
    )


def _locked_too(locked: dict[str, str] | None) -> str:
    """What to set instead of opening each cache an elevated session locked
    (`fix_trees.locked_caches`): sports_betting #48's fixer found its `.pytest_cache`
    by `WinError 5`, and worked out `-p no:cacheprovider` for itself."""
    if not locked:
        return ""
    names = ", ".join(locked)
    settings = " and ".join(locked.values())
    return (
        f" An elevated session left {names} in this tree owner-only, so neither you nor "
        f"the fix pass can open, move or delete it: set {settings} in the environment "
        "of every command that runs the tool, and spend no turns on the directory."
    )


def _pr_field(number: int, field: str) -> str:
    """The command that reads one field of a PR, on REST. `gh pr view` is GraphQL, whose
    quota the pass's own checks spend: a resolver's `gh pr view --json state` failed on
    "GraphQL: API rate limit already exceeded" while REST answered (504560ae). gh fills
    `{owner}/{repo}` from the tree the session stands in. The path is single-quoted:
    PowerShell reads a bare `{owner}` as a script block, and gh then refused with "The
    command parameter was already specified" (8b0a3b68); single quotes are literal in
    both shells a session has."""
    return f"gh api 'repos/{{owner}}/{{repo}}/pulls/{number}' --jq .{field}"


def _described(number: int) -> str:
    """Where a PR's own account of itself is. ibkr_trader #98's body said it needed an
    unmerged data-lake branch; its resolver was told nothing of it, and found out from
    its targeted tests failing to import (42482fc1)."""
    return (
        f" Read the PR's description first ({_pr_field(number, 'body')}): a dependency it names -- "
        "an unmerged branch of another repository, say -- is one the pinned or shared copy "
        "here lacks."
    )


def _squashed_too(squashed: str, base: str) -> str:
    """`fix_trees.squashed_base`'s finding, said as what it does to the merge, or ""."""
    if not squashed:
        return ""
    return (
        f" origin/{base} holds PR {squashed} as one commit, while this branch still carries "
        "the commits it squashed: their merge base predates them, so git may report a "
        "file they added as add/add, or a file they changed as a content conflict, that "
        "only their squash caused. Read what `git merge` actually reports, and resolve "
        "each such file against the squash commit as the true base (git merge-file per "
        "file), not against git's merge base."
    )


@dataclass(frozen=True)
class TreeNotes:
    """What `fix-prs.dispatch_pr` read off a PR's tree before its session opened.

    `refusal` is the tree's `standing_refusal`, which the commit shape already is,
    `left` is why the tree was not brought to origin's head (`fix-prs.refresh_head`),
    `locked` is the tree's `fix_trees.locked_caches`, `made` is who made a reused
    tree (`fix_trees.provenance`), `squashed` is a conflict's
    `fix_trees.squashed_base`, and `lag` is a red PR's `fix_trees.base_lag`.
    """

    refusal: str = ""
    left: str = ""
    locked: dict[str, str] | None = None
    made: str = ""
    squashed: str = ""
    lag: str = ""


def pr_prompt(failure: Failure, tree: TreeNotes | None = None) -> str:
    """One branch, in its own worktree: a conflict to resolve, a refused commit, or a red PR.

    Three shapes, one function, because the worktree and the finish line are the same
    and only the middle differs. The conflict prompt names no failure on purpose: the
    gate cannot have run, and a resolver told "also fix the tests" fixes the wrong thing.
    `tree` is what the dispatch found in the worktree (`TreeNotes`).
    """
    tree = tree or TreeNotes()
    tree_notes = tree.made + _refused_too(tree.refusal) + _locked_too(tree.locked)
    if CONFLICT in failure.signature:
        return _framed(
            f"PR #{failure.number} in {failure.project} has a merge conflict with "
            f"origin/{failure.base}. This worktree is checked out on its head branch "
            f"{failure.head}.{_left_as_is(tree.left, failure.head)}{_described(failure.number)} "
            f"Merge origin/{failure.base} in and resolve the conflicts so "
            "that both sides' intent survives -- git diff --check must find no conflict "
            "marker in any file, not only the code -- and leave the merge uncommitted: the fix "
            "pass concludes it with the hooks running, and whatever the gate says after "
            f"that is the next pass's business, not this session's."
            f"{_still_open(failure.number)}{_obsolete(failure.number, failure.base)}"
            f"{_squashed_too(tree.squashed, failure.base)}{tree_notes} {FINISH}"
        )
    if failure.kind == COMMIT:
        return _framed(
            f"The commit stage refused the change on {failure.head} in {failure.project}: "
            f"{_ids(failure.signature)}. The pre-commit output is in {EVIDENCE_DIR}/ in this "
            "worktree, which is the worktree the change was made in, and the message it "
            f"was being shipped with is in {REFUSED_FILE.as_posix()} -- reuse it when it "
            f"still fits. Fix what the output reports.{tree.made}{_locked_too(tree.locked)} {FINISH}"
        )
    return _framed(
        f"PR #{failure.number} in {failure.project} against origin/{failure.base} is stuck: "
        f"{failure.reason}. Failing: {_ids(failure.signature)}. {_logs(failure)} "
        f"This worktree is checked out on the PR head branch {failure.head}"
        + _head_state(tree, failure)
        + _described(failure.number)
        + " Fix what the gate is failing on, and nothing else about "
        f"the PR.{_obsolete(failure.number, failure.base)}{tree_notes} {FINISH}"
    )


def _still_open(number: int) -> str:
    """A conflicted PR can land while its resolver works: #1124 merged mid-resolve, and
    the resolver found out only from a budget overrun its own merge could not explain.
    The send reads the state once, minutes earlier; only the session can read it again."""
    return (
        f" Read {_pr_field(number, 'state')} before the merge and again before you "
        "finish: a PR no longer open has nothing left to resolve, so stop there, leave no "
        "merge in the tree, and say in the intent that it merged or closed while you worked."
    )


def _obsolete(number: int, base: str) -> str:
    """The one way a red PR ends without a fix. A PR whose change has no reason left to
    land was otherwise either fixed for nothing or left open and red forever."""
    return (
        f" If the PR is obsolete -- origin/{base} already holds its change, or a newer PR "
        f"supersedes it -- close it instead (gh pr close {number} --comment with why, naming "
        "what superseded it; leave its branch, which reconcile reaps with the tree behind it) "
        "and say so in the intent; never leave it open and red."
    )


TRIAGE_LOG = _TRIAGE_ARTIFACT.name


def _ledger_log(failure: Failure) -> str:
    """Where the backlog's groups are in the tree: its evidence is placed under the slot
    its directory is named for. "In that directory's" read as `logs/gate/` itself, and
    both ledger sessions of one supervised run opened that first."""
    slot = Path(failure.evidence).name if failure.evidence else ""
    where = f"{EVIDENCE_DIR}/{slot}/" if slot else f"{EVIDENCE_DIR}/*/"
    return f" The ledger groups are in {where}{TRIAGE_LOG} in this worktree."


def _head_state(tree: TreeNotes, failure: Failure) -> str:
    """What a red PR's tree holds against origin: left as is, behind its base, or neither.

    "Already up to date with its base" is said only when nothing contradicts it: carameli
    #474's fixer was told so while master held the very bump its gate wanted (8316e54f).
    """
    said = f".{_left_as_is(tree.left, failure.head)}" if tree.left else ""
    if not tree.lag:
        return said or ", already up to date with its base."
    return (
        f"{said or '.'} Its base has moved: {tree.lag}. git fetch origin {failure.base} and "
        f"git merge origin/{failure.base} before anything else, then see whether the "
        "failure still reproduces: a fix the base already carries is shipped as that "
        "merge, not written a second time."
    )


def _left_as_is(left: str, head: str) -> str:
    """What a reused tree holds that the session did not put there, or "".

    #422's resolver was sent into a tree holding an earlier session's half-done merge --
    21 files unstaged, no MERGE_HEAD -- and was told nothing about it (f7167792). And
    the other direction: origin's head moves on too (the pass updates a behind PR through
    GitHub), and a fixer that never took it in fixed and tested a base three merges
    stale (5f5c4b3c).
    """
    if not left:
        return ""
    return (
        f" The pass did not bring it to origin's head -- {left} -- so run git status and "
        f"git log origin/{head}..HEAD first: what origin does not have was left by an "
        "earlier session, not by you. Read it before "
        "anything else, keep what serves this fix, and restore only what you have read "
        f"and judged wrong. Then git fetch origin {head} and git merge origin/{head}, "
        "so you fix and test the head the PR has now, not the one this tree was left on."
    )


def upstream_prompt(failures: tuple[Failure, ...], branch: str) -> str:
    """One devkit session for everything harness-shaped this pass found.

    A vendored failure several consumers share, devkit's own red default branch, a
    refused commit the toolchain caused: one session, every failure named with what
    its gate said, so the session reads the whole set before deciding what one fix
    covers it.
    """
    ordered = sorted(failures, key=lambda f: (f.project, f.kind, f.number))
    projects = sorted({f.project for f in ordered})
    rows = "; ".join(f"{f.project} {name_of(f)} -- {describe(f)}" for f in ordered)
    urls = ", ".join(f"{f.project} {name_of(f)} {f.url}".rstrip() + _held(f) for f in ordered)
    # A gate's failure is devkit's when it was routed here; a ledger group says only
    # where the harness saw something fail (e0301529), and `LEDGER_STEPS` says so.
    vendored = any(f.kind != LEDGER for f in ordered)
    return _framed(
        f"The harness is red in {len(projects)} checkout(s) ({', '.join(projects)}): "
        f"{rows}."
        + (
            " The fix belongs here in devkit, once -- in the vendored file, the "
            "test, or the template that generates the project-owned file it names -- not in "
            "each consumer. A template reaches no project already generated, though: where "
            "the test is right and checks a consumer's own "
            f"{', '.join(PROJECT_OWNED)}, that copy is fixed on its PR's branch, "
            "or, for a red default branch, in a new worktree of that project cut from it."
            if vendored
            else ""
        )
        + f" Each failure's gate logs are under {EVIDENCE_DIR}/ in this "
        "worktree, one directory per failure that uploaded any; for the rest, read the "
        "run at its URL."
        + "".join(_ledger_log(f) + LEDGER_STEPS for f in ordered if f.kind == LEDGER)
        + "".join(dict.fromkeys(_rerun(f) for f in ordered if f.kind == LOCAL))
        + f" This worktree is on the fresh branch {branch} off the default branch. Say in "
        f"the intent which of these the fix unblocks: {urls}. {OWN_DIFF} {FINISH}"
    )


def with_trees(failures: tuple[Failure, ...], root: Path, git_for) -> tuple[Failure, ...]:
    """Each PR failure with the worktree holding its head, where one does.

    `Failure.tree` was a refused commit's alone; a consumer PR folded into the upstream
    session was named by URL only, so the session searched the project for the tree its
    fix belonged in. Anything git cannot list leaves the failure as it was.
    """
    found: list[Failure] = []
    for failure in failures:
        project_dir = root / failure.project
        if failure.kind == PR and failure.head and not failure.tree and project_dir.is_dir():
            listed = git_for(project_dir)("worktree", "list", "--porcelain")
            ok = listed.returncode == 0
            held = aw.holder(project_dir, listed.stdout, failure.head)[0] if ok else ""
            if held:
                failure = replace(failure, tree=str(held))
        found.append(failure)
    return tuple(found)


def _held(failure: Failure) -> str:
    """Where a PR's head is checked out, when the pass found it: a session sent at a
    consumer PR by URL alone spent turns searching the project's worktrees for it."""
    if failure.kind != PR or not failure.tree:
        return ""
    return f" (its head is checked out in {failure.tree})"


# The upstream session's way out when a red PR's cause is its own diff: the default
# branch is green, so nothing on a fresh branch off it can land on the PR. devkit #387
# stopped here with the fix in plain view. `fix_cycle.classify` routes a devkit PR to
# its own branch first; this is what a session does when one arrives anyway. The pass
# ships an intent from any worktree (`ship_intent.find_intents`), so it pushes this too.
#
# A head another worktree has checked out cannot get a second one ("is already used by
# worktree"), a detached tree is refused a commit by the branch policy, and the pass
# pushes an intent's branch by its own name, so a local branch of another name opens a
# second PR. The tree that holds the head is where the fix goes: a `git worktree lock`
# stops its removal, not work in it (photolab #42, 3d8295d6).
OWN_DIFF = (
    "A PR whose failure does not reproduce here is red on its own diff: fetch its head, "
    f"add a worktree on it, fix it there and ship it as {SHIP_INTENT_DOC} says from that "
    "worktree, and name it in the intent here. If git refuses because the head 'is "
    "already used by worktree' at a path, that tree is the one to fix and ship from, "
    "locked or not: never a detached tree, a branch of another name or a push by hand, "
    "since the pass pushes the intent's branch by name."
)


def _cut_at(failure: Failure, branch: str, cut: str) -> str:
    """Where the fresh tree was cut, against the red run's commit.

    4fb406da: the prompt said the failure reproduces here while the tree was cut at a
    merge past the red run that had already fixed three of its four failures. A tree cut
    at the red commit itself is the one case that claim holds.
    """
    red = failure.sha[:12]
    where = f"This worktree is on the fresh branch {branch} off origin/{failure.base}"
    if cut and red and (cut.startswith(red) or failure.sha.startswith(cut[:12])):
        return f"{where}, cut at {red} itself, so the failure reproduces here."
    at = f", cut at {cut[:12]}" if cut else ""
    since = f"git log {red}..HEAD" if red else "git log"
    return (
        f"{where}{at}, which may be past the red run: read {since} and run the failing "
        "tests before changing anything, since a merge since may already fix some of "
        "them -- one that no longer fails is fixed already, and the intent says by what."
    )


def branch_prompt(failure: Failure, branch: str, cut: str = "") -> str:
    """A default branch whose own gate is red: fix on a fresh branch, off that red base.
    `cut` is the commit the tree was cut at, when the caller knows it."""
    return _framed(
        f"The {failure.workflow} workflow in {failure.project} is red on "
        f"origin/{failure.base} itself, at {failure.sha[:12] or 'its head'} ({failure.url}). "
        f"Failing: {_ids(failure.signature)}. {_logs(failure)} "
        f"{_cut_at(failure, branch, cut)} Fix it; every PR against this base is red until "
        f"the fix lands. {FINISH}"
    )


def local_prompt(failure: Failure, branch: str) -> str:
    """A default branch red in the scheduled local end-to-end run: fix on a fresh branch.

    `fix_plan.is_stale_local` holds a run older than the tip, so the run was at the tip
    this tree was cut from, and the failure reproduces here. A project with no tier at
    all (`e2e_results.MISSING`) is sent to write one instead. The medium tier's own red
    has its own shape (`medium_body`), which says the tree may be ahead of the red, since
    one that came back is sent from behind the tip.
    """
    if failure.workflow == RUNTIME_HEALTH:
        return _framed(health_body(failure, branch))
    if failure.workflow == DEPLOY:
        return _framed(deploy_body(failure, branch))
    medium = failure.workflow == MEDIUM_TIER
    if is_missing(failure.signature):
        return _framed(missing_medium(failure, branch) if medium else missing_tier(failure, branch))
    if medium:
        return _framed(medium_body(failure, branch))
    return _framed(
        f"The {failure.workflow} run in {failure.project} -- the tests no hosted runner can "
        f"run, run on this machine -- is red on origin/{failure.base} at "
        f"{failure.sha[:12] or 'its head'}. Failing: {_ids(failure.signature)}. "
        f"{_logs(failure)} This worktree is on the fresh branch {branch} off "
        f"origin/{failure.base}. Fix what the run is failing on. {FINISH}"
    )


def deploy_body(failure: Failure, branch: str) -> str:
    """The body of a fixer's prompt for a red deploy: what merged is not installed here.

    The scheduled job runs the contract unelevated and never runs merged code as an
    administrator, so a deploy that needs one is installed by this fixer over SSH, whose
    login is one; pathswitch's sat red three days with nobody sent (26344b11).
    """
    return (
        f"The deploy of {failure.project} -- python {DEPLOY_CONTRACT}, which devkit's "
        "scheduled job runs unelevated under the machine Python with DEVKIT_DEPLOY=1, in a "
        f"disposable tree at origin/{failure.base} -- failed on this machine at "
        f"{failure.sha[:12] or 'its head'}: {_ids(failure.signature)}. {_logs(failure)} "
        "Until a deploy passes, what merged is not installed here, robo QA waits, and the "
        "runtime health check reads the old install. Run it the same way, from a tree at "
        f"origin/{failure.base}, to see why it fails now. If it fails only for want of an "
        "administrator, install it yourself as one: ssh to a peer and from there back to "
        f"this PC, whose SSH login is an administrator ({HOP_SHELL}), and run it there "
        "from a tree at "
        f"origin/{failure.base}, naming the interpreter by its resolved path, since an "
        "administrator's process refuses a junction a user made (an untrusted mount "
        "point), which is how uv reaches its Python; never make the scheduled job run it "
        "elevated. Otherwise "
        f"fix {failure.project} so it deploys, on the fresh branch {branch} this worktree "
        "is on. Either way the scheduled job deploys again within the hour and reads the "
        f"result; say in the intent which it was and what the deploy printed. {FINISH}"
    )


def health_body(failure: Failure, branch: str) -> str:
    """The body of a fixer's prompt for a runtime health red: a program failed in use.

    No test is red, so the fixer writes the one that should have been, and is told not to
    quiet the check, which is the cheap way to a green. No quotes or backticks, for
    `_unfetchable_note`'s reason.
    """
    evidence = Path(failure.evidence) if failure.evidence else None
    if evidence is not None and (evidence / "runtime-health.json").is_file():
        where = (
            f"Its evidence is in {EVIDENCE_DIR}/ in this worktree: read runtime-health.json "
            "there first, each finding with what was logged around it, then output.log."
        )
    elif evidence is not None:
        where = f"Its output is in {EVIDENCE_DIR}/ in this worktree: read output.log there first."
    else:
        where = "Its output did not come down."
    quiet = (
        ""
        if acceptance_only(failure.signature)
        else f"change what {HEALTH_CONTRACT} reports only where a finding is no defect of "
        "this project at all, a third-party program failing on its own, and then say why in "
        "the intent. "
    )
    return (
        f"The {failure.workflow} check in {failure.project} -- what its programs, installed on "
        "this machine and in use, crashed on or logged as an error -- is red on "
        f"origin/{failure.base} at {failure.sha[:12] or 'its head'}. Findings: "
        f"{_ids(failure.signature)}. {where}{health_rerun(failure.signature)} This is a "
        f"defect in running code, not in a test. Find its cause in the code at "
        f"origin/{failure.base}, write a test that fails on it the way the program did -- the "
        "crash, the exception, the error it logged -- and make that test pass. Never quiet "
        f"the check instead{': ' + quiet if quiet else '. '}Where the "
        "evidence is not enough to find the cause, make the program log what would have "
        "named it, and say so in the intent. "
        f"{ACCEPTANCE_NOTE if any(ACCEPTANCE_MARK in s for s in failure.signature) else ''}"
        f"This worktree is on the fresh branch {branch} off origin/{failure.base}. {FINISH}"
    )


# A runtime health id that is an acceptance check (`acceptance.finding_id`), spelled here
# rather than imported: this module is below the pass, and `acceptance` reaches the CLI.
ACCEPTANCE_MARK = "health::check::"
# No quotes or backticks, for the reason `health_body` gives.
ACCEPTANCE_NOTE = (
    "A health::check:: finding is an acceptance check: a request of the owner, measured on "
    "this machine by a scheduled script, and missed. Its output.log lines "
    "carry the request and the measured numbers. The defect is in the system the numbers "
    "measure, not in the check: never edit the check file to pass, since nothing after you "
    "judges whether an edit still measures what the owner asked. There are two "
    "exceptions. One "
    "is a check whose own commands broke before they measured anything, or that cannot see "
    "the symptom the owner described: make the check measure it, on the real content of the "
    "owner, keeping or tightening every bound. The other is a check that counts events in a log and "
    "is red only over an event from before the fix was installed: no fix can turn that green, "
    "so move where it starts counting and nothing else. Make it count from "
    "DEVKIT_ACCEPTANCE_SINCE, or, where the fix is installed by another project, from the "
    "moment of that install, and show in the intent the time of the event and of the "
    "install. Either way measure it "
    "yourself with python scripts/acceptance.py measure PROJECT ID --checkout TREE in the "
    "devkit checkout, TREE being the path of this worktree, once your change is in place: it "
    "runs this worktree with its own copy of the check and records nothing. Where the check "
    "reads a log or a state file the installed program keeps, that is {deployed} in its "
    "command, not {checkout}, which is this worktree there: correct the command, never copy "
    "the file in. A fix that has "
    "to be installed first shows there only once it is. Put the numbers in the intent. Your intent is not "
    "the verdict; the next scheduled measurement gives that. One red is no defect of the system: the "
    "owner switched off what the check measures, on purpose (a tray switch, a setting). "
    "Then give the check an owner_switch, commands printing on = 0 while that switch is "
    "off and on = 1 while it is on, read from the switch itself; "
    "while the switch is off the check is neither measured nor red. "
)


def medium_body(failure: Failure, branch: str) -> str:
    """The body of a fixer's prompt for a medium tier red: it spans many merges, so bisect.

    The tier tests only the tip, so nothing says which of the merges since its last green
    broke this. No quotes or backticks, for `_unfetchable_note`'s reason.
    """
    red = (failure.first_seen or failure.sha)[:12] or "its head"
    good = failure.green_sha[:12]
    start = (
        f"git bisect start {red} {good}, the two ends of what the tier has seen"
        if good
        else "git bisect, from a commit you have shown is good, since the tier has judged "
        "none green yet"
    )
    return (
        f"The {failure.workflow} run in {failure.project} -- the tests of this project, run "
        f"on this Windows machine every 15 minutes at the tip of origin/{failure.base} -- is "
        f"red, first seen at {red}. Failing: {_ids(failure.signature)}. {_logs(failure)} "
        "This tier tests only the tip, so one red spans every merge since the last commit "
        f"it judged green, many of them on a busy day: bisect with {start}, running only the "
        "failing tests at each step, and name the merge that broke it before you change anything. "
        "Where every step fails, the cause is Windows and no one merge; say so in the "
        f"intent. This worktree is on the fresh branch {branch} off origin/{failure.base}, "
        f"which may be ahead of that commit. Fix what the run is failing on. {FINISH}"
    )


def missing_medium(failure: Failure, branch: str) -> str:
    """The body of a fixer's prompt for a project with nothing for the medium tier to run.

    No quotes or backticks, for `_unfetchable_note`'s reason.
    """
    return (
        f"{failure.project} has nothing for the medium tier to run: origin/{failure.base} at "
        f"{failure.sha[:12] or 'its head'} carries no {MEDIUM_CONTRACT} and sets no "
        "medium_tier command in the [delivery] table of .devkit.toml, so the tests of this "
        "project run only on Linux, in CI, and nothing checks them on Windows. Every project "
        f"owes the script. Write {MEDIUM_CONTRACT}: exit 0 green, anything else red, each "
        "failure printed as a pytest FAILED line, the failing ids also in "
        "logs/test-failures.log, and the whole suite run under --all. Then run it here and "
        "say in the intent what it printed; a red it finds that is not a mistake in the "
        "script itself is for the next run of the tier to send a fixer at, not for this "
        f"change. This worktree is on the fresh branch {branch} off origin/{failure.base}. "
        f"{FINISH}"
    )


LOCAL_E2E_RULE = ".claude/rules/local-e2e.md"


def missing_tier(failure: Failure, branch: str) -> str:
    """The body of a fixer's prompt for a project that owes a local end-to-end tier.

    No quotes or backticks, for `_unfetchable_note`'s reason: the prompt crosses a `wt`
    command line.
    """
    return (
        f"{failure.project} has no local end-to-end tier: origin/{failure.base} at "
        f"{failure.sha[:12] or 'its head'} carries no {E2E_CONTRACT}, so the tests no hosted "
        "runner can run -- a browser, the Docker stack, a credential, a GUI, live services "
        "-- run nowhere, and every project owes them. Write the tier as "
        f"{LOCAL_E2E_RULE} says; if that rule is not in this tree, run python "
        "scripts/sync-devkit.py --pull first. Put the tests that need this machine behind "
        "a marker the default run deselects, add a real end-to-end test where there is "
        f"none, and write {E2E_CONTRACT} to run exactly that tier. Then run python "
        f"{E2E_CONTRACT} here and say in the intent what it printed; a red it finds that "
        "is not a mistake in the tier itself is for the next night to send a fixer at, "
        f"not for this change. This worktree is on the fresh branch {branch} off "
        f"origin/{failure.base}. {FINISH}"
    )


def _unfetchable_note(names: list[str]) -> str:
    """Why Dependabot cannot do it here, and the only two fixes, when a path dependency
    is what stops it. No quotes or backticks: the prompt crosses a `wt` command line."""
    if not names:
        return ""
    which = ", ".join(names)
    return (
        f" Every Dependabot job here dies on the path dependency {which}: its runner "
        "clones only this repository, so a [tool.uv.sources] path to a sibling checkout "
        "is never there, and re-running or retrying Dependabot changes nothing -- do "
        "neither. The fix is one of two: bump the packages by hand in this repository, "
        f"or give {which} a source Dependabot can fetch, a git URL or a published package. "
        "Take the first unless the second fits how this project builds, and say which in "
        "the intent. A relock resolves against the sibling as it is on disk, so if this "
        "repository's CI checks the sibling out at a pinned ref (the evidence names it), "
        "move that ref to the sibling commit you locked against in the same change."
    )


# What a handled error's kind says about the cause, for the kinds whose cause is a
# spelling in this repository rather than the version Dependabot was moving to.
_RUN_CAUSES = {
    "dependency_file_content_not_changed": (
        "dependency_file_content_not_changed means Dependabot found nothing to rewrite: "
        "its uv and pip updaters find a declaration by a case-sensitive match on the "
        "lowercase package name, so a declaration spelled SQLAlchemy is never rewritten "
        "-- spell it lowercase in the manifest."
    ),
}


def _runs_note(runs: list[str]) -> str:
    """Why a failing update job wants its cause fixed, not only the bump it was making.

    data-lake's job failed on sqlalchemy five weeks running: one fixer bumped the lock
    by hand, which answered a week, and the next found nothing to bump (dd07a7ab). The
    cause was the manifest spelling SQLAlchemy. No quotes or backticks: the prompt
    crosses a `wt` command line.
    """
    if not runs:
        return ""
    kinds = [cause for kind, cause in _RUN_CAUSES.items() if any(kind in r for r in runs)]
    return (
        " A failing update job is Dependabot failing to write an update itself, so a bump "
        "by hand answers one run and the next scheduled run fails the same way -- the "
        "evidence says how many runs in a row each job has failed. Find what in this "
        "repository stops Dependabot and fix that, with a test, as well as the bump."
        + "".join(f" {cause}" for cause in kinds)
    )


# What ends the comment above an ignore, as `dependabot_holds` reads it.
LOOK_AGAIN = (
    "with the words look again and a date, spelled YYYY-MM-DD and at most 180 days out "
    "(look again 2027-03-26): the pass sends a session again once that day comes"
)


def service_prompt(failure: Failure, branch: str, move: str) -> str:
    """One compose service's new major, data and all (`service_majors`), supervised to the
    end by what the session ships: the owner's call, 2026-12-23, since a migration left to
    them is one nobody does. No quotes or backticks, as in every prompt here."""
    return _framed(
        f"{failure.title}: the compose service {move}. You own this upgrade to its end, data "
        f"included; nobody else is watching it. {EVIDENCE_DIR}/{DEPENDABOT_EVIDENCE} in this "
        f"worktree names the file and the newest tag. This worktree is on the fresh branch "
        f"{branch} off origin/{failure.base}. Never delete or overwrite the old volume or a "
        "backup, and never run compose down with -v. "
        "(1) Read upstream's upgrade notes for every major crossed, take them one at a time "
        "where upstream says to, and check that the application and its extensions support "
        "the target. If they do not, take the newest major they do support, if one is newer, "
        "and also add an ignore for that image's name to .github/dependabot.yml, with the "
        f"reason in a comment above it that ends {LOOK_AGAIN}: without the ignore this session "
        "is sent again. "
        "Where the only files named are workflows, Dockerfiles or devkit's templates, nothing "
        "holds data: move the image in each, test what is built or run on it, and skip steps "
        "2 to 6. "
        "(2) Find every PC that holds this service's data: docker volume ls here and over ssh "
        "on each fleet PC, and scripts/collectors.py status in devkit's checkout for the one "
        "that runs it. A PC you cannot reach still gets its task in step 5. "
        "(3) Back the live data up with the service's own dump tool, to a disk with room for "
        "it, and record what it holds: tables and row counts, or keys, or files. A service "
        "whose data is only a cache needs no backup; say so. "
        "(4) Rehearse on a copy: restore that backup into a throwaway container of the new "
        "version, compare it with what you recorded, and run the project's tests against it. "
        "Do not go on until they match. Put the steps that worked in a script under scripts/, "
        "with tests, that backs up, migrates into a new volume, compares, and puts the old "
        "version back when the comparison fails. "
        "(5) Ship the compose change with that script and, for each PC in step 2, a "
        ".devkit-queue agent task with when set to merged and on set to that PC, which stops "
        "the writers, runs the script, starts the service and confirms that the application "
        "reads and writes. Until that task has run, the new version must refuse to start on "
        "the old data; it must never come up empty. Where the project trades or takes bets, "
        "the task waits for a window when it does neither. "
        "(6) Ship checks/NAME-major.toml as .claude/rules/local-e2e.md describes, on the PC "
        "that runs the service: the running major, the data no smaller than what you "
        "recorded, and the application healthy. It is measured for good, and a red one sends "
        "a fixer. The old volume and the backup stay a month; ship a dated .devkit-queue "
        "agent task that removes them only if that check is passing then. "
        "If no PC you reached runs the service or holds its data, there is nothing to back up "
        "or measure: rehearse step 4 on data you seed in the old version, ship neither that "
        "check nor the clean-up task, and say so in the intent; the task of a PC you could "
        "not reach ships both if it finds data there. "
        f"In the intent's body, name the image and its target as {move} spells them: the pass "
        "reads this as being done by an open PR that says so. "
        f"{FINISH}"
    )


# A runtime is read by every test, so FINISH's targeted run cannot check one: skinamp's
# fixer, told both to test the result and that a whole suite is not its to run, ran it
# whole once and then in hand-picked halves (817904fc).
RUNTIME_TESTS = (
    " A new runtime changes what every test reads, so in this session the whole suite is "
    "yours to run, whatever is said below of whole suites: once before you change anything "
    "and once on the result, with python scripts/run-tests.py --all where its --help lists "
    "--all and with no arguments where it does not. If Claude Code stops such a run because "
    "the system is running low on memory, give the same command again: where --help says the "
    "suite runs in parts, it goes on from the part it had reached, so never split it by hand."
)


def _library_moves(sig: tuple[str, ...]) -> str:
    """The libraries a lock or a pin holds behind, and the ignores with no end."""
    libraries = [e.removeprefix(LIBRARY_ENTRY) for e in sig if e.startswith(LIBRARY_ENTRY)]
    holds = [e.removeprefix(HOLD_ENTRY) for e in sig if e.startswith(HOLD_ENTRY)]
    moves = (
        f" These libraries are behind a release that has been out for weeks: "
        f"{'; '.join(libraries)}. Move each to its newest release, majors included, and fix "
        "what that breaks in the code or the tests. Widen a cap of the project's own that "
        "stops one. One named as owner/repository is a workflow's action or a pre-commit "
        "hook, moved by its tag, and a tool whose version stands in a command moves there, in "
        "every file the evidence names. An image moves by its tag, or by its digest where the "
        "evidence says a newer build of the tag is out. Dependabot reads no version in a "
        "command, so where a lock can hold the tool instead, take it from there. Then find why "
        "Dependabot did not move them -- its runs in this repository's Actions, an update PR "
        "somebody closed, its config -- and fix that too where the cause is in this repository. One that cannot "
        "move yet, since it breaks something with no answer upstream or another package holds "
        "it back, moves as far as it can and gets an ignore by its name in "
        ".github/dependabot.yml, with the reason in "
        f"a comment above it that ends {LOOK_AGAIN}. Where a package has held it back for "
        "half a year, replace that package if another does its job."
        if libraries
        else ""
    )
    dated = (
        f" These ignores in .github/dependabot.yml have no day to look again, or it has come, "
        "or they have been renewed for more than half a year, as the evidence says of each: "
        f"{'; '.join(holds)}. Look at each now: where the reason is gone, remove the ignore "
        "and make the move, except a compose service's major, which gets a session of its own "
        "once the ignore is gone. Where it still stands, keep the ignore, with the reason in "
        f"a comment above it that ends {LOOK_AGAIN}. A new day does not close one renewed for "
        "more than half a year: make that move now, replacing what stands in its way."
        if holds
        else ""
    )
    return moves + dated


def coverage_prompt(failure: Failure, branch: str) -> str:
    """What no updater moves in a project (`update_coverage`): old runtimes, manifests
    Dependabot's config does not name, libraries behind and ignores with no end. No quotes
    or backticks, as in every prompt here."""
    sig = failure.signature
    if services := [e.removeprefix(SERVICE_ENTRY) for e in sig if e.startswith(SERVICE_ENTRY)]:
        return service_prompt(failure, branch, services[0])
    runtimes = [e.removeprefix(RUNTIME_ENTRY) for e in sig if e.startswith(RUNTIME_ENTRY)]
    manifests = [e.removeprefix(UNCOVERED_ENTRY) for e in sig if e.startswith(UNCOVERED_ENTRY)]
    moves = (
        f" Move each runtime: {'; '.join(runtimes)}. Every place that pins it moves in this one "
        "change -- the version files, .devkit.toml, the Dockerfile, the workflows and the lock "
        "-- and then fix whatever the new version breaks in the "
        "code or the tests. A dependency with no release for it yet is upgraded or replaced; "
        "where neither exists, move to the newest version it does support and say which "
        "dependency holds the rest. Leave requires-python and engines floors alone unless the "
        "code now needs more: a floor is not a pin. The targets ruff's target-version and "
        "mypy's python_version follow the requires-python floor, not the runtime, so they stay "
        "with it: a newer ruff target makes ruff format write syntax the floor cannot parse, "
        f"in vendored files too.{RUNTIME_TESTS}"
        if runtimes
        else ""
    )
    entries = (
        f" No Dependabot entry reads these: {'; '.join(manifests)}. Add one to "
        ".github/dependabot.yml for each, or let the one there open PRs where its "
        "open-pull-requests-limit is 0, shaped like the entries already there: weekly, the "
        "same assignees, minor and patch grouped, majors on their own. A docker entry ignores "
        "python and node majors and minors, since those are the runtime moves above. A "
        "docker-compose entry ignores version-update:semver-major for every dependency, since "
        "a service's major is a session of its own that carries its data across. A "
        "pre-commit entry ignores the dependency *devkit*, whose rev the adoption moves, and "
        "has one group whose one pattern is *, never by update-types: Dependabot cannot read "
        "the v a rev starts with as a version, so a hook's major arrives in the group too, no "
        "setting stops it, and the intent and any check promise no major on its own there. A "
        "github-actions entry names the directory / and reads every workflow. Where the files "
        "the evidence names are libraries copied into the tree, no entry can read them: name "
        "each in a package.json with its lock, give that an npm entry, move them to their "
        "newest releases, copy the files from what it installs, and add a test that fails "
        "when a copy differs from the locked version."
        if manifests
        else ""
    )
    return _framed(
        f"{failure.title}.{moves}{entries}{_library_moves(sig)} The files behind each are listed in "
        f"{EVIDENCE_DIR}/{DEPENDABOT_EVIDENCE} in this worktree -- read it first. This worktree "
        f"is on the fresh branch {branch} off origin/{failure.base}. Run the project's tests on "
        "the result. In the intent's body, name each runtime and library with the version it "
        "moved to, each ignore looked at by its name, and "
        "for each entry added its ecosystem and the word Dependabot: the pass reads a gap as "
        f"being closed by an open PR that says so, and sends again at one that none does. {FINISH}"
    )


def dependabot_prompt(failure: Failure, branch: str) -> str:
    """What Dependabot cannot do for a project: alerts no PR answers, update jobs failing.

    The prompt is about the outcome, not the bot: every package named reaches its patched
    version in this repository's lock, whoever does the bump.
    """
    if is_coverage(failure):
        return coverage_prompt(failure, branch)
    sig = failure.signature
    bumps = [e.removeprefix(ALERT_ENTRY) for e in sig if e.startswith(ALERT_ENTRY)]
    runs = [e for e in sig if not e.startswith((ALERT_ENTRY, UNFETCHABLE_ENTRY))]
    unfetchable = [
        e.removeprefix(UNFETCHABLE_ENTRY) for e in sig if e.startswith(UNFETCHABLE_ENTRY)
    ]
    wanted = (
        f" Bump each of these to at least the version named: {'; '.join(bumps)}." if bumps else ""
    )
    failing = f" Update jobs also fail on: {'; '.join(runs)}.{_runs_note(runs)}" if runs else ""
    return _framed(
        f"{failure.title} ({failure.url}).{wanted}{failing} Every alert, with its advisory, "
        f"and every failing job with its error, is in {EVIDENCE_DIR}/{DEPENDABOT_EVIDENCE} "
        f"in this worktree -- read it first.{_unfetchable_note(unfetchable)} This worktree is "
        f"on the fresh branch {branch} off origin/{failure.base}. Bump only what is named, "
        "in the lock (uv lock --upgrade-package NAME, or the project's own equivalent), "
        "then run the tests that touch those packages. Name every package you bumped in "
        "the intent's subject or body: the pass reads an alert as answered by any open PR "
        f"that names its package, and sends again at one that none does. {FINISH}"
    )


def nightly_prompt(failure: Failure, branch: str) -> str:
    """A scheduled workflow that failed on the default branch: fix on a fresh branch.

    It names the commit the red run was on beside the tip the tree was cut from: a
    fixer read `failed-jobs.log` and spent two `gh` calls learning it was older than its
    own tree (41924a97). And it says the issue's closing is not the fixer's to wait for:
    one slept in a loop on it (c7979142).
    """
    run = f"run {failure.run_id}" if failure.run_id else "its run"
    at = f" at {failure.sha[:12]}" if failure.sha else ""
    tip = failure.tip[:12] if failure.tip else ""
    older = (
        f", which is not the tip: check first whether origin/{failure.base} already fixes it"
        if tip and failure.sha and failure.sha != failure.tip
        else ""
    )
    return _framed(
        f"The {failure.workflow} workflow in {failure.project} is failing on "
        f"origin/{failure.base}: {run}{at}{older}; issue #{failure.number} "
        f"({failure.url}) tracks it. Failing: {_ids(failure.signature)}. {_logs(failure)} "
        f"This worktree is on the fresh branch {branch} off origin/{failure.base}"
        f"{f' at {tip}' if tip else ''}. Fix it; the issue closes itself when the workflow "
        f"next passes, which the pass reads, so do not wait for it. {FINISH}"
    )
