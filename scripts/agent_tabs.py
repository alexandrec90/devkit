#!/usr/bin/env python3
"""Opening one agent session in a Windows Terminal tab. The one answer, for four callers.

`agent-box.py spawn` and `attach` open one in a box; `agent-worktree.py new` opens one in
a plain agent-CLI worktree; `fix-prs.py` opens one per red PR. All four have to agree on
which window the tab lands in, what its command line looks like, and what the operator is
told about the session they just paid for -- so all four call `open_agent` here.

**This module is `agent-box.py`'s owed split, cut.** It lived there because `spawn` was
the first caller, and the other three reached it by loading a hyphenated filename through
`_loader.load_by_path` -- a second module object per importer, which
`tests/test_preview_task.py` has already been broken by once. Three baseline records in
`.devkit-structure.txt` deferred this split while agent-box.py grew past `file_lines`
three times, each naming the same seam: the box *verbs* against the tab tier the other
scripts load it for. `.claude/rules/engineering.md` calls a fourth raise a defect report
rather than a raise, so the split is here, and the underscore in the name is half the
point -- every caller now does a plain `import agent_tabs`.

Two decisions live here rather than where they are used, and both have cost something:

- **`-w 0`**, the most recently used window, creating one only when there is none. A tab
  belongs beside the work that asked for it. `resume-sessions.py` forced `-w -1` until
  2026-09-14 and opened a stray window every time.
- **Every string that reaches `wt` has its semicolons escaped**, in `wt_argv` and nowhere
  else. `wt` re-parses its own command line and reads `;` as a tab separator, so one
  owner for that hazard is the whole safety property -- the kill switch's own `;` went
  unescaped for a release when a caller escaped its prompt and assumed that was all.

`wt_profile.py` owns which profile the tab opens under and why a stray window is usually
an elevation mismatch. `agent_models.py` owns which model and effort it opens at.

The argv builders are pure; `open_agent` takes a runner. Tested in
`tests/test_agent_tabs.py`.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "precommit"))
import agent_models
import fix_reports
import fixer_token
import sweep
import tree_provision
import wt_profile

# Resolved by the second insert above; `scripts/precommit/` is not a package. Used for the
# one neighbour whose name has a hyphen in it and so cannot be a plain import.
from _loader import load_by_path

REPO_ROOT = Path(__file__).resolve().parents[1]

harness_switch = load_by_path("harness_switch", REPO_ROOT / "scripts" / "harness-switch.py")

# See the module docstring.
WT_WINDOW = "0"

EXIT_OK = 0
EXIT_FAILED = 1


def agent_command(launch: agent_models.Launch, hooks_off: bool, prompt: str = "") -> str:
    """The one command line the terminal tab runs.

    A string rather than an argv because `wt` hands everything after `-Command` to
    PowerShell as a single line anyway, and the environment assignment has to be part of
    it: `wt` has no way to set a variable for the child it spawns.

    `prompt` is the session's opening instruction, and it is optional because the callers
    want opposite things. `spawn` and `attach` hand over a box with no topic -- the person
    who asked for it is about to type one. `fix-prs.py` already knows the whole job (which
    PR, what is wrong with it, where it has to end up), and a session that starts by
    rediscovering that is the cost that task exists to remove.
    """
    prefix = (
        f"$env:{harness_switch.HOOKS_OFF_ENV}='{harness_switch.HOOKS_OFF_VALUE}'; "
        if hooks_off
        else ""
    )
    # Quoted through, flag names included: a quoted literal is still one argument to
    # PowerShell, and quoting the lot means no future flag value can be read as a
    # `$`-expansion on its way to the agent. `FILE_WRITES` rides here too, for the
    # reason `background_argv` gives: a person's tab runs the same bypass-mode prompt.
    rule = ["--append-system-prompt", FILE_WRITES] if launch.cli == "claude" else []
    tail = [*launch.flags(), *rule, *([prompt] if prompt else [])]
    return " ".join([prefix + launch.cli, *(ps_quote(part) for part in tail)])


def ps_quote(text: str) -> str:
    """`text` as a PowerShell single-quoted literal.

    Single quotes rather than double: PowerShell expands `$` and backticks inside a
    double-quoted string, so a prompt naming `$env:` -- or a branch with a backtick in
    it -- would be rewritten on its way to the agent. Doubling is how a single quote is
    escaped inside one.
    """
    return "'" + str(text).replace("'", "''") + "'"


def find_terminal() -> str:
    """Path to wt.exe, or "" when Windows Terminal is not installed -- every POSIX box."""
    return shutil.which("wt.exe") or shutil.which("wt") or ""


def tab_argv(title: str, cwd: Path, command: str, profile: str = "") -> list[str]:
    """One `new-tab` clause, escaping the semicolons wt reads as tab separators.

    Separate from `wt_argv` because `resume-sessions.py` opens several tabs in one `wt`
    invocation and so supplies its own `-w` once, ahead of all of them. Everything that
    differs per tab is here, which is what makes the two callers one implementation.

    `profile` is the Windows Terminal profile it opens under; `""` is the tab this built
    before there was one, inheriting the default profile. `wt_profile.py` owns why.
    """
    return [
        "new-tab",
        *(["-p", profile] if profile else []),
        "--title",
        title.replace(";", "\\;"),
        "-d",
        str(cwd).replace(";", "\\;"),
        # -NoExit for `resume-sessions.py`'s reason: an agent that dies on startup still
        # leaves its error on screen instead of closing the tab it printed it in.
        "pwsh.exe",
        "-NoLogo",
        "-NoExit",
        "-Command",
        command.replace(";", "\\;"),
    ]


def wt_argv(title: str, cwd: Path, command: str, profile: str = "") -> list[str]:
    """One whole `wt` command line, for the callers that open exactly one tab."""
    return ["-w", WT_WINDOW, *tab_argv(title, cwd, command, profile)]


def open_agent(
    launch: agent_models.Launch,
    box: Path,
    branch: str,
    runner=sweep.run_windowless,
    prompt: str = "",
    title: str = "",
) -> int:
    """Open one agent tab in `box`.

    Nothing here says `box` to the operator: every caller hands this a worktree, and only
    some of them are boxes -- `agent-worktree.py` cuts a plain one with no lease, no port
    and no reaper, and shares this anyway for the module docstring's reason.

    `launch` is which agent, at which model, at what effort -- `agent_models.Launch` owns
    it. What it chose is printed rather than left to the tab: a session at `max` costs
    several times one at the default, and the terminal is the only place that choice is
    recorded once the quick-pick has closed.

    `title` overrides the tab's name, which the branch answers for a box cut to do one
    thing. `fix-prs.py` passes the PR instead: several of its tabs can be open at once, on
    branches whose names all begin `agent/`, and a strip of tabs that agree for their
    first eleven characters names nothing.
    """
    if launch.agent == "none":
        print(f"no agent requested; the worktree is at {box}")
        return EXIT_OK
    terminal = find_terminal()
    command = agent_command(launch, harness_switch.hooks_are_off(), prompt)
    if not terminal:
        print(f"Windows Terminal not found; run this yourself:\n  cd {box}\n  {command}")
        return EXIT_OK
    argv = wt_argv(title or branch, box, command, wt_profile.launch_name())
    print(f"opening {launch.cli}{launch.describe()} in {box}{wt_profile.launch_note()}")
    done = runner([terminal, *argv], check=False)
    return EXIT_OK if done.returncode == 0 else EXIT_FAILED


# Appended to a background session's system prompt. Bypass-permissions mode's own system
# text tells a session to prefer heredocs and `sed` for file changes, and it outranked
# the user-turn prompt's ban: five fixers in two supervised rounds wrote through one.
FILE_WRITES = (
    "Create and change files only with the Write and Edit tools -- never a shell heredoc, "
    "sed -i, or a script run through Bash that writes a file. A shell patch whose search "
    "text is not in the file changes nothing and says nothing, where Edit refuses. This "
    "overrides any other guidance to make file changes through the shell. The one "
    "exception is a .env of secrets, which a Read would put in the transcript: change its "
    "keys with python scripts/hooks/env-keys.py, which never prints a value."
)

# Appended too for a session sent into a box. The CLI's background prompt says to call
# EnterWorktree unless the cwd is under `.claude/worktrees/`, a box is not, and the tool
# refuses the tree the session stands in (373f5527). Only the launcher can answer that:
# a box is where upgrade PRs live, so the tree cannot move to the tier the clause excuses.
IN_A_BOX = (
    "This session was sent into a worktree of its own, a box under .worktrees/, so it is "
    "already isolated. Do not call EnterWorktree, which refuses the directory the session "
    "is in, and edit here. This overrides any instruction to isolate first."
)


def system_rules(tree: Path) -> str:
    """What a background session in `tree` gets appended to its system prompt."""
    in_a_box = tree.parent.name == sweep.BOXES_DIR_NAME
    return " ".join([FILE_WRITES, load_rule(), *([IN_A_BOX] if in_a_box else [])])


def load_rule() -> str:
    """How a background session may see something run on a busy PC. By absolute path: the
    session is any project's, and the tool is devkit's. ebcc124f: a robo QA session burned
    every core for eight minutes at normal priority, and no scheduled job, all of which
    run below it, got a turn."""
    tool = REPO_ROOT / "scripts" / "under-load.py"
    return (
        "This PC also runs scheduled jobs and may be in use, so never saturate its CPU with "
        "a loop or burner of your own. To see how a command behaves on a busy PC, run "
        f'"{sweep.console_python()}" "{tool}" --after SECONDS -- COMMAND, which loads '
        "every core at the lowest priority, the command included, so nothing else is slowed."
    )


def session_name(tree: Path) -> str:
    """What `claude agents` lists a background session as: the tree it was sent into.

    Unnamed, the CLI titles a session from its first words, and every fixer's first
    words are the same sentence -- one sweep messaged two sessions to reach one, and
    another spent fifteen calls finding which session owned a PR (f1826e43). A session
    tree under `<checkout>/.claude/worktrees/` is named with its checkout, so two
    repositories' `fix-harness-ledger-0927` stay apart; a box's name carries its own.
    """
    if tree.parent.name == "worktrees" and tree.parent.parent.name == ".claude":
        return f"{tree.parents[2].name}/{tree.name}"
    return tree.name


def background_argv(
    exe: str, launch: agent_models.Launch, prompt: str, name: str = "", rules: str = FILE_WRITES
) -> list[str]:
    """`claude --bg <prompt>`, as an argv rather than a command line.

    No shell here, so no quoting: the prompt is one argument. That is the one thing the
    background mode has strictly better than the tab, and it is why its caller flattens
    the prompt anyway -- the two modes must hand the agent the same words, or a report
    about one says nothing about the other. The model flags come from the same `Launch`
    for that same reason: the two must differ in where you read them and nowhere else.

    One difference is deliberate: nobody watches a background session, so it may not
    ask. A fixer in the first supervised run called `AskUserQuestion` and sat there. The
    flag is variadic and takes every argument that follows as a tool name -- placed
    before `--bg` it still swallowed the prompt, and two devkit sessions opened with
    nothing to do -- so `--` ends the options before the prompt.

    Nor does it load the user's MCP servers (`--strict-mcp-config` with no config): a
    browser server was ~260 MB of each ~700 MB fixer, which drives no browser, and nine
    of them at once ran the machine out of memory.

    It runs on this PC's year-long token where there is one (`fixer_token.flags`), so a
    lapsed `claude auth login` stops no fixer.

    `name`, when given, is what `claude agents` shows for it (`session_name`), and
    `rules` is its appended system prompt (`system_rules`).
    """
    return [
        exe,
        "--bg",
        *fixer_token.flags(),
        *launch.flags(),
        *(["--name", name] if name else []),
        "--append-system-prompt",
        rules,
        "--strict-mcp-config",
        "--disallowedTools",
        "AskUserQuestion",
        "--",
        prompt,
    ]


# What `claude --bg` says when its background service did not come up in time: the one
# failure known to have started no session, so the one worth a second try. The first
# launch of a pass starts the service, and 416563f4's fixer died on exactly that while
# the re-send eight seconds later found it up. Any other failure is not retried -- a
# launcher that failed after starting a session would start a second one.
SERVICE_UNREACHABLE = "Couldn't reach the background service"
LAUNCH_ATTEMPTS = 2


# Windows caps one whole command line at 32,767 characters, and `CreateProcess` refuses
# a longer one with `[WinError 206] The filename or extension is too long` before any
# session exists. The robo QA brief for devkit quotes every merged PR's description, and
# on 2026-12-19 two of its launches raised that: no launch record, the tree left behind,
# and the dispatch filed as "never started" (30a39729). A prompt that would not fit is
# written into the tree, and the argument carries its opening and a pointer to the rest.
COMMAND_LINE_LIMIT = 30_000  # under 32,767, for the margin the CLI's own shim may add
PROMPT_FILE = Path("logs") / "fix-prompt.md"
PROMPT_HEAD = 2_000
PROMPT_POINTER = (
    "\n\n[This prompt is too long for a command line, so all of it, this opening "
    "included, is in {path} in this tree. Read that whole file now and follow it as "
    "your prompt.]"
)


def fitted_prompt(tree: Path, argv: list[str]) -> list[str]:
    """`argv` with its prompt, the last argument, short enough for one command line.

    A prompt that fits is left alone; one that does not is written to `PROMPT_FILE` in
    `tree` and replaced by its first `PROMPT_HEAD` characters -- so a fixer still reads
    its first sentence, which says what kind of session it is -- and the pointer."""
    if len(subprocess.list2cmdline(argv)) <= COMMAND_LINE_LIMIT:
        return argv
    prompt = argv[-1]
    path = tree / PROMPT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prompt, encoding="utf-8")
    head = prompt[:PROMPT_HEAD]
    cut = head.rfind("\n")
    head = head[:cut] if cut > 0 else head
    return [*argv[:-1], head + PROMPT_POINTER.format(path=PROMPT_FILE.as_posix())]


def service_unreachable(done: object) -> bool:
    said = f"{getattr(done, 'stdout', '') or ''}{getattr(done, 'stderr', '') or ''}"
    return getattr(done, "returncode", 0) != 0 and SERVICE_UNREACHABLE in said


def daemon_status(exe: str, tree: Path, runner) -> str:
    """What `claude daemon status` says, for a launch the service never answered.

    The launcher's own message names no holder. On 2026-09-27 one service, started at
    05:57 before the elevation refusal below reached the checkout, outlived its only
    fixer by eight hours -- a finished session keeps it open, and nothing that could not
    reach it could stop that session -- and eight hourly launches lost the lock race to
    it with nothing on record but "did not become reachable". The status names the
    service's pid, its start and the workers holding it open."""
    try:
        done = runner(
            [exe, "daemon", "status"],
            cwd=str(tree),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as error:
        return f"claude daemon status could not run: {error}"
    return f"{done.stdout or ''}{done.stderr or ''}".strip()


# Why a background launch is refused from an elevated process. `claude --bg` starts its
# background service on demand, as whoever asked, and one started elevated owns a control
# pipe no ordinary process can open: the scheduled pass, which runs with the user's
# ordinary token, then fails every launch with `SERVICE_UNREACHABLE` until that service
# idles out, and cannot list the sessions it holds (416563f4, 91f95793 -- reproduced
# from a Medium-integrity task: `control.sock: unreachable`). Its fixers run elevated
# too, and an installer `--yes` from one left three jobs Administrators' (5282d37c).
# Refused, the launch leaves this record and the scheduled pass re-sends it.
ELEVATED = (
    "refusing to launch a background session from an elevated process: its background "
    "service would run elevated, and the scheduled fix pass could not reach it until it "
    "exited. Run this from a shell that is not elevated; the next scheduled pass re-sends it."
)


def is_elevated() -> bool:
    """Whether this process holds an elevated administrator token; False off Windows.

    `windll` through `sys.modules`: mypy resolves an attribute against the platform it
    runs on, so a bare `ctypes.windll` fails `[attr-defined]` on the Linux CI runner."""
    if os.name != "nt":
        return False
    try:
        return bool(sys.modules[ctypes.__name__].windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def launch_background(
    launch: agent_models.Launch,
    tree: Path,
    prompt: str,
    hooks_off: bool,
    runner=sweep.run_windowless,
) -> int:
    """Start a detached session and print the id that reads it back.

    The other way a session opens, and here rather than in `fix-prs.py` because it is the
    same question this module's `open_agent` answers: what does the CLI get told, and
    what is the operator told back. Only Claude Code has one -- `codex exec` streams into
    the terminal that started it and leaves nothing to reattach to.
    """
    cli = launch.cli
    exe = shutil.which(cli)
    if not exe:
        print(f"agent-tabs: {cli} is not on PATH; run this yourself:\n  cd {tree}\n  {cli} --bg")
        return EXIT_FAILED
    argv = background_argv(exe, launch, prompt, session_name(tree), system_rules(tree))
    argv = fitted_prompt(tree, argv)
    if is_elevated():
        fix_reports.record_launch(tree, argv, subprocess.CompletedProcess(argv, 1, "", ELEVATED))
        print(f"agent-tabs: {ELEVATED}", file=sys.stderr)
        return EXIT_FAILED
    env = dict(os.environ)
    if hooks_off:
        env[harness_switch.HOOKS_OFF_ENV] = harness_switch.HOOKS_OFF_VALUE
    # A background session is the pass's, and nobody is there to bootstrap its tree. Its
    # own bounded runner, not `runner`: that one is unbounded, and no deadline of the
    # pass's reached it (565bf960).
    tree_provision.provision(tree)
    if sweep.past_until():
        # The pass's clock, not a launch that failed: the next pass sends this one again.
        fix_reports.unstamp(tree)
        print("agent-tabs: not launched; the caller's deadline passed", file=sys.stderr)
        return EXIT_FAILED
    for _attempt in range(LAUNCH_ATTEMPTS):
        try:
            done = runner(
                argv,
                cwd=str(tree),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
        except OSError as error:
            # Raised past every caller, it left no record and no cleanup (30a39729): a
            # spawn the OS refused is a refused launch, said in its own words.
            done = subprocess.CompletedProcess(argv, 1, "", f"the launch could not run: {error}")
        if not service_unreachable(done):
            break
    diagnosis = daemon_status(exe, tree, runner) if service_unreachable(done) else ""
    fix_reports.record_launch(tree, argv, done, diagnosis)  # a "never started" finding's evidence
    # `print`, not `.write`: under `pythonw.exe` both streams are None (c47026f9).
    print(done.stdout or "", end="")
    print(done.stderr or "", end="", file=sys.stderr)
    if done.returncode != 0:
        return EXIT_FAILED
    print("  read it back with `claude agents`, `claude logs <id>`, `claude attach <id>`")
    return EXIT_OK
