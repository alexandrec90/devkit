#!/usr/bin/env python3
"""Read every agent session on this machine for turns the harness wasted, and file them.

The fix pass read gates, and sessions were told to *report* what the harness did to
them. Nothing read the reports: they were prose in a transcript, so a refusal, a
missing interpreter or a poll loop cost the same turns in the next session and the
one after. This closes that loop without asking any session to cooperate -- it reads
the transcripts themselves (`session_transcripts.py`), from where the last pass stopped.

Each detector is narrow on purpose, because every finding costs a devkit session a
verification: a failing test is the work, not friction, so an ordinary non-zero exit
is never filed on its own. What is filed is what the harness could have prevented --
a guard refusal, a tool or interpreter that is not there, a wait loop, a full suite
where a targeted run was asked for, `--no-verify`, the same failing command three times,
and the user saying the session did something wrong. A detector that turns out noisy
is itself a finding to fix here: on its first week of transcripts, before calibration,
four in five of its findings were a file that merely quoted an error.

Only sessions whose working directory is under the workspace root are read. The
cursor (`CURSOR_NAME`, beside the dispatch ledger) keeps a byte offset per transcript,
so each line is read once, wherever its session moves it (`_moved_from`); a transcript
first seen is read only if it was written in the last `LOOKBACK`, so adopting this does
not file a month at once.

Tested in `tests/test_session_friction.py`.
"""

from __future__ import annotations

import datetime as _dt
import itertools
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import after_merge
import fix_findings
import machine_path
import project_settings
import session_transcripts as st
import sweep
import utf8_console

Event = st.Event
harness_events = fix_findings.harness_events

CURSOR_NAME = "friction-cursor.json"
LOOKBACK = _dt.timedelta(days=3)
# How long a transcript stays quiet before its last words count as how it ended.
ENDING_QUIET = _dt.timedelta(hours=2)
# A repeated failure: the same command failing this many times in one session.
REPEATS = 3
SNIPPET = 90

# Text a failed tool call carries when something outside the work refused or was
# missing. Each pattern names the class it files under; the first match wins.
#
# Claude Code's own worktree isolation guard ("session is isolated in the worktree",
# "too complex to verify") and its `rm` check ("Dangerous rm operation", which says
# "requires explicit approval") are deliberately absent. `.claude/rules/engineering.md` says
# no setting and nothing in devkit changes what it accepts, and already carries the
# spellings that get past it; filed here, every refusal reopened one group that each
# sweep could only retire again with that same note.
RESULT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("blocked-call", re.compile(r"<tool_use_error>Blocked:|requires approval", re.I)),
    ("user-rejected", re.compile(r"doesn't want to proceed with this tool use", re.I)),
    (
        "environment",
        re.compile(
            # The exception with its message, as Python prints or reprs it. Source only names
            # it: an `except ModuleNotFoundError:` a `grep` printed was filed (e7cfa60b).
            r"No module named|(?<!raise )ModuleNotFoundError(?=: \w|\([\"'])|"
            r"is not recognized as an internal or external|"
            r"command not found|Python was not found|exit code 9009|"
            r"No such file or directory[^\n]{0,80}\.venv|"
            # Git Bash converting a revision path: `ambiguous argument 'origin\master;x'`.
            r"ambiguous argument '[^'\n]*\\[^'\n]*'",
            re.I,
        ),
    ),
    # A session's own patch script refusing its own edit -- the Bash tool had dropped a
    # backslash on the way in, three times in the first supervised run.
    ("patch-failed", re.compile(r'File "<stdin>", line \d+[\s\S]{0,600}?AssertionError')),
)
# Claude Code's own refusal of a foreground `sleep`, which names the right wait in the
# same message. Absent from `blocked-call` for the isolation guard's reason: the one
# refusal was filed as two groups neither of which devkit could fix (9854b541, 363d8be7).
# It refuses PowerShell's `Start-Sleep 40; Get-Content` in the same words (228353d8).
SLEEP_GUARD = re.compile(r"<tool_use_error>Blocked: (?:sleep|Start-Sleep) \d+ followed by")
# A result that opens this way came from something that stopped the call, so the command
# never ran: a refused heredoc wrote nothing, a refused `--no-verify` skipped nothing, a
# refused sleep waited for nothing. The command classes read a call's text before its
# result exists, so `failed` takes them back; 2865249b and 004d53f9 recurred 7 and 4 times
# with each fix narrowing what the text had to say, and the last two were refused calls.
# Anchored: a command that ran and failed opens `Exit code N`, whatever its output quotes.
NEVER_RAN = re.compile(
    r"\A(?:<tool_use_error>Blocked:|[^\n]*\bRefusing to run it\b|"
    r"Permission for this command was denied|"
    r"The user doesn't want to proceed with this tool use)"
)
# The least a wait holds its turn for to be a `poll`: the `sleep\s+\d{2,}` pattern's own
# floor. An until-loop ends when its condition holds, so its shape says nothing of its
# cost: one waiting nine seconds for a database out of recovery was filed as the eighth
# recurrence of a group, at the cost of a devkit session (62606423).
POLL_FLOOR = _dt.timedelta(seconds=10)
# One short settle right before a session's first read of what a push started: in the
# seconds after one GitHub has not attached the run yet, and the evidence file's answer
# to that is to ask again. `sleep 20; gh run list --branch x` to find the run it then
# watched in the background was that one ask, filed as the poll group's tenth recurrence
# (27094d17). The engineering rule puts the waste at the *second* identical poll, so a
# session is excused one settle and filed for the next.
SETTLE = re.compile(
    r"(?:^|&&|;)\s*sleep\s+(?P<seconds>\d+)\s*(?:&&|;)\s*"
    r"gh\s+(?:pr\s+(?:checks|view)|run\s+(?:list|view|watch))\b",
    re.M,
)
SETTLE_MAX = 30  # seconds: longer than a run takes to attach is a wait, not a settle
# The same ask, of anything: `sleep 15; ssh host "read the file a task just wrote"` is
# one bounded wait for something the call before started, then one read. 5c0a088a
# recurred 23 times on one long person's session doing that against a remote PC, each
# fix retiring one line of it while the next such line fired (`settle_read`).
ONE_WAIT = re.compile(r"\A\s*sleep\s+(?P<seconds>\d+)\s*(?:&&|;)(?P<read>.*)\Z", re.S)
# Its own bound, not `SETTLE_MAX`: that is how long a run takes to attach, and a stack a
# session just started on another PC takes longer to answer. `sleep 60; ssh pc "docker
# ps; curl .../api/release"` after a `compose up -d` was one ask, filed as a poll
# (ac8b347c). Under the 180 s at which Claude Code moves a call to the background, so a
# wait that long still files: it is one the session should have backgrounded.
READ_ONCE_MAX = 120
# What the one bounded wait of a call is judged by is the question after it, not the
# program that asks: the poll group came back five times while each fix named one more
# program or shape a session may ask, the last a QA session asking git and Windows what
# eleven closed tabs had left running (8e503a7f). So anything may be asked once, except a
# file: a sleep before `tail` of the session's own output is waiting on what its completion
# notice would say. A read of another host or a service may print a file after it.
ASKING_PAUSE = re.compile(
    r"(?:\A|&&|\|\||[;\n])\s*sleep\s+(?P<seconds>\d+)\s*(?:&&|[;\n])(?P<read>.*)\Z", re.S
)
WAITS = re.compile(r"\b(?:sleep|Start-Sleep|until|while)\b")
ASKS_NOTHING = re.compile(r"(?:cd|pushd|popd|echo|printf|date|true|wait|done)\b")
LOOP_BODY = re.compile(r"\Ado\s+")
READS_FILE = re.compile(
    r"(?:!\s*)?(?:(?:cat|tail|head|grep|sed|awk|ls|wc|less|test|type|Get-Content|gc|"
    r"Select-String)\b|\[)"
)
OUTSIDE_READ = re.compile(
    r"(?:ssh|curl|wget|gh|docker|tailscale|ping|Invoke-WebRequest|Invoke-RestMethod|"
    r"Test-NetConnection)\b"
)
# But one look at a job the session backgrounded and that is still running asks what no
# notice says yet: a QA session read a 14-minute probe's output 45 s in, saw it was under
# way, and was filed for it (27df86fd). `peeks_at` finds the look, one per job; a job that
# ended within `READ_ONCE_MAX` of it was being waited for, and `_Session.user` files that.
FILE_LOOK = re.compile(r"\A(?:cat|tail|head|grep)\b")
WRITES_TO = re.compile(r"(?<![\d>])>>?\s*(\"[^\"]+\"|'[^']+'|[^\s;&|]+)")
JOB_ENDED = re.compile(r"<tool-use-id>([^<\s]+)</tool-use-id>")
# The same one ask, of a server the session itself has just started in the background. It
# runs until it is stopped, so its completion notice never says it is up, and the call
# goes on to use it. A QA session started three windows, waited for all three to answer
# with a loop that gives up at 60 s, and opened its tabs, all in one 46 s call (92c3977b).
# A condition that reads a file is this only while a backgrounded job is still running: a
# server's log is the one thing that says it is up (87fb94fa), while a job that writes a
# file and ends is noticed. When that job ends tells the two apart, not the command, so
# `_Jobs.awaits_line` excuses the wait and `_Jobs.ended` hands it back if the job was over
# by the time the call came back or soon after.
SECONDS_BOUND = re.compile(r"\$\{?SECONDS\}?\s+-g[te]\s+(?P<seconds>\d+)")
SLEEP_FOR = re.compile(r"\bsleep\s+(\d+)")
FILE_READ = re.compile(r"(?:!\s*)?(?:\[|test\b|grep\b|tail\b|head\b|cat\b)")
# The same wait bounded by its count of tries: `for i in $(seq 30); do ping && break; sleep
# 1; done`. One call quit a program, waited for it to be gone, started it again with `&` and
# waited for it to answer, 69 s at most (d47be7f1). `STARTS_HERE` is that `&`, not a `&&`, a
# `2>&1` or a `&>`.
COUNTED_LOOP = re.compile(
    r"for\s+\w+\s+in\s+(?:\$\(\s*seq\s+(?:1\s+)?(?P<seq>\d+)\s*\)|\{1\.\.(?P<range>\d+)\})[\s;]*\Z"
)
STOPS_EARLY = re.compile(r"(?P<asked>[^\n;]+?)\s*(?:&&|\|\|)\s*break\b")
STARTS_HERE = re.compile(r"(?<![&>|])&(?![&>\d])")
# A container left running is a server started too, by a call that returns before it
# answers: `docker run -d`, then `docker exec x sh -c 'i=0; until wget ... || [ $i -gt 25 ];
# do i=$((i+1)); sleep 1; done'` and its log (a2f25b84). `INNER_SHELL` is that quoted loop,
# `TRIES_BOUND` the way out it counts to.
STARTS_SERVICE = re.compile(
    r"\bdocker\s+(?:compose\s(?:[^;|&\n]*?\s)?)?(?:"
    r"(?:run|up)\s(?:(?:[^;|&\n]|\\\n)*\s)?(?:-[a-z]*d[a-z]*|--detach)(?!\S)|(?:re)?start\s)"
)
INNER_SHELL = re.compile(r"(\b(?:ba)?sh\s+-l?c\s+)(?:'([^']*)'|\"((?:\\.|[^\"\\])*)\")")
TRIES_BOUND = re.compile(
    r"\s*\[\s+\"?\$\{?(?P<count>\w+)\}?\"?\s+-g(?P<test>[te])\s+(?P<tries>\d+)\s+\]\s*"
)
# Claude Code taking a foreground call out of the foreground, which it does at 180 s
# whatever the call's `timeout` said. A top-level session is told when it ends and can
# stop; a subagent that stops has returned, so the rule has it run the job in the
# foreground, and this leaves it one loop on the file it was told to read (2d4d52ac).
# A call that outlives its own `timeout` is told so in other words (fbf4aebc).
MOVED_TO_BACKGROUND = re.compile(
    r"\ACommand (?:did not complete within its \w+ timeout and )?"
    r"was moved to the background \(ID: (\w+)\)"
)
# And a call it ran with `run_in_background` itself: the notice that answer promises
# cannot reach a subagent either, so its one loop on that file is the same wait at the
# same cost -- filed as the poll group's thirteenth recurrence (be233ab6).
BACKGROUNDED = re.compile(r"\ACommand running in background with ID: (\w+)")
# Claude Code stopping a session's background task for memory: the backgrounded wait the
# rule prescribes is then the call it will kill again, and one foreground wait is what is
# left. 9f04f2fa's third recurrence was a devkit session whose "Wait for and watch main's
# gate" was "stopped because the system is running low on memory", and whose next wait,
# bounded and in the foreground, was filed as a poll. The memory is the machine's.
STARVED = re.compile(r"was stopped because the system is running low on memory")
# A pause between the *different* runs of one experiment re-reads nothing: `for S in
# "set a" "set b"; do restart; run "$S"; sleep 20; done` paces three measurements, each
# its own work, where a poll asks one question again. A session comparing a database's
# peak memory across three settings was filed as the poll group's eleventh recurrence
# (52b90be8). Only a `for` over literal items its body uses: a counter, a `$(seq)` or a
# `{1..n}` is the same check repeated, and an until or while loop is a poll by shape.
SHELL_KEYWORD = re.compile(r"(?<![\w$./-])(?:for|while|until|do|done)(?![\w./-])")
KEYWORD_POSITION = re.compile(r"(?:[;&|(\n]|\b(?:do|then|else))\Z")
QUOTED_RUN = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
# A pause between a session's own steps on something it started: a QA session typed into
# two tabs of its window, gave them 12 s, opened a third and read the screen, in one call
# (2eff8572). `ready_wait` had been widened three times for that same session's habit, and
# every widening asked for an `until` loop, which a pause after one's own step has not.
# What tells it from a poll is the step: the same program, asked for something else. A
# file's reader and `gh` are never driven, since each has a notice to wait for instead.
STEP = re.compile(
    r"[\s({]*(?:(?:do|then|else)\s+)?(?:\w+=\S*\s+)*"
    r"(?P<program>[^\s=#)}]+(?:\s+\S+\.(?:py|sh|js|mjs|ps1)(?!\S))?)(?=\s|\Z)"
)
STEP_SPAN = re.compile(r"(?:[^;|&\n]|(?<=>)&|&(?=>))+")  # `2>&1` and `&>` end none
PAUSE = re.compile(r"\s*sleep\s+\d+(?:\.\d+)?\s*\Z")
NOT_DRIVEN = re.compile(
    r"(?:gh|cat|tail|head|grep|sed|awk|ls|wc|test|\[|echo|printf|cd|git|for|while|until|do|done)\Z"
)
# The same reading on both sides of a sleep is a poll of a state, and the only way to get
# the rate of an amount that grows: the session that read the network counters 10 s apart
# learnt its image pull was slow and not stuck (610aab77). The kernel's counters and a
# folder's size are such amounts; a log, a gate or a program's status is a state.
COUNTER = re.compile(
    r"\bdu\s|/proc/(?:net/dev|diskstats|stat|vmstat|\d+/io)\b|/statistics/\w+_bytes"
)
FOR_HEADER = re.compile(r"for\s+(?P<var>\w+)\s+in\s+(?P<words>.*?)[\s;]*$", re.S)
GENERATED_WORDS = re.compile(r"\$\(|`|\{[^}]*\.\.[^}]*\}|\$\w")
COUNTS_BELOW = 1000
# The rewrite a call that sets Git Bash's own conversion switches was measuring, beside the
# setting that stops it: the probe that put `MSYS2_ARG_CONV_EXCL` in the agent env was
# filed as the defect it measured (d71a2caf).
REWRITTEN_REV = re.compile(r"^ambiguous argument", re.I)
# uv saying the call ran in no project: its `uv run` took uv's bare interpreter, so the
# module that interpreter lacks is no environment any tree was owed. The session was in
# the wrong directory -- de36b95c, a scratch script's crash leaving a `Set-Location`
# nowhere to go. It excuses a missing module only, never a shell's missing command.
UV_OUTSIDE_PROJECT = re.compile(
    r"has no effect when used outside of a project|"
    r"No `pyproject\.toml` found in current directory or any parent directory"
)
MISSING_MODULE_MATCH = re.compile(r"^(?:No module named|ModuleNotFoundError)$", re.I)
PATH_CONVERSION_PROBE = re.compile(r"\bMSYS2_ARG_CONV_EXCL=|\bMSYS_NO_PATHCONV=")
# The same for an interpreter: a `python -c` whose whole program is imports asks whether
# they import, so its "No module named 'x'" for a module it imported is the answer, not a
# turn lost (31af383b, a session reproducing a user's report that the bare system Python
# lacks the project's packages). `IMPORT_STATEMENT` is one `;`-separated statement of it.
# `INTERPRETER_FLAGS` are what may stand between the interpreter and its `-c` or `-m`:
# `-I -c` got a scratch program past every judgement that knew only `python -c` (3310eb1d).
INTERPRETER_FLAGS = r"(?:\s+-[WX]\s+\S+|\s+-[\w.]+)*"
PYTHON_C = re.compile(
    r"(?:\S*python\S*|(?<![\w.-])(?:\S*[\\/])?py(?:\.exe)?)"
    + INTERPRETER_FLAGS
    + r"\s+-[A-Za-z]*c\s+(?P<q>[\"'])(?P<program>.*?)(?P=q)",
    re.S,
)
IMPORT_STATEMENT = re.compile(
    r"\s*(?:import\s+(?P<names>[\w.]+(?:\s+as\s+\w+)?(?:\s*,\s*[\w.]+(?:\s+as\s+\w+)?)*)"
    r"|from\s+(?P<source>[\w.]+)\s+import\s+[\w.*, ()]+)\s*$"
)
# A shell naming the command it could not find. The class is filed under that name, so a
# missing tool groups as itself: the snippet from the match on dropped it, and one
# session's empty PATH was four groups of "command not found" plus whatever followed.
# Not zsh's `zsh: command not found: uv`, which names the shell first and the tool after.
SHELL_MISSING = re.compile(r"(?:^|: )([\w.+-]+|[%?]|\$\S+): command not found(?!:)", re.M)
# What the Bash tool's own shell carries: Git Bash's `/usr/bin`, and the git it ships
# with. One of these missing is that shell started without its PATH -- Claude Code's
# shell, which nothing in devkit sets (no settings `env` names PATH) -- not a toolchain
# the harness owes. The one session it hit ran in a minute when every sibling session,
# started from the same terminals, had a working Bash (8bdaf003).
#
# `unzip` is the one Git for Windows itself left out, in 2.56.1.2 alone: git-for-windows
# #6585 put it back on 2026-12-16 for the next release, which `machine-apps.py` installs
# (0f8f4664, a4c08f0e). Until then `/c/Windows/System32/tar.exe -xf` opens a zip.
SHELL_OWN = frozenset(
    {"ls", "cat", "head", "tail", "wc", "grep", "sed", "awk", "find", "sort", "uniq"}
    | {"cut", "tr", "tee", "xargs", "env", "mkdir", "rm", "cp", "mv", "dirname"}
    | {"basename", "touch", "date", "which", "git", "unzip"}
)
# What a session asks about the hardware. Its absence is the answer, and no tree is owed
# one: a photolab session surveying the machine for a GPU, `nvidia-smi` beside `node
# --version` in one line, was filed as a toolchain gap (1ae862a1). Listed by name, since
# a survey alone proves nothing: a missing `uv` in that line would be a real gap.
HOST_PROBES = frozenset({"nvidia-smi", "lspci", "lscpu", "lsusb", "free", "vmstat", "wmic"})
# A PowerShell cmdlet's Verb-Noun name, which cmd.exe and bash never have: either saying
# it is missing is PowerShell sent to the wrong shell, not a tool any tree is owed.
# `ssh laptop 'Get-ChildItem ...'` landed in the laptop's cmd.exe and was filed as an
# environment defect (73b98043) after `wmic` alone had been exempted (fc17e901). A
# PowerShell missing a cmdlet says "is not recognized as a name of a cmdlet" instead,
# which no `RESULT_PATTERNS` entry reads, so nothing real is hidden by the shape.
POWERSHELL_CMDLET = re.compile(r"[A-Z][a-z]+-[A-Z][A-Za-z]+")
# The same for the aliases a pipeline is written in, compared in lower case: a `\"` inside
# `ssh pc 'powershell -Command "... | % { ... }"'` closed the quote for the remote cmd.exe,
# which piped into `%` (3ed048bb). Only aliases that are no program's name.
POWERSHELL_ALIASES = frozenset(
    {"%", "?", "foreach", "select", "where", "measure", "group", "ft", "fl", "fw"}
    | {"sls", "iex", "irm", "iwr", "gci", "gcm", "gps", "gsv"}
)
# A session looking a tool up by name and running it only to have it describe itself asked
# whether the machine has it, so "command not found" is the answer: `which dotnet; dotnet
# --list-runtimes`, from a fixer that then moved on, was filed against a machine where no
# project builds .NET (3c59e222). Any tool, unlike `HOST_PROBES`, since the lookup is what
# says it was a question: `uv --version` alone says nothing of the kind, and a `uv sync`
# beside the lookup was the work, so `looked_up` leaves both filed. A tree that does need
# the tool loses nothing, as the call that runs it for real is filed.
TOOL_LOOKUP = re.compile(
    r"(?:^|[;&|(]\s*)(?:which|where(?:\.exe)?|type|command\s+-[vV]|Get-Command)\s+"
    r"(?P<names>[^;&|()\n]*)",
    re.M,
)
SELF_REPORT = re.compile(r"-{0,2}(?:version|help|info)|-[vVh]|--list[\w-]*")
WAIT_TOOLS = frozenset({"Monitor"})

# An odd count of any of these before a match on its line means the match is quoted.
QUOTE_MARKS = ("'", '"', "`")
# A backslash-escaped character, which opens and closes nothing: the `\"` inside a test's
# string literal is still inside it (83496ae4, a diff of this detector's own tests).
ESCAPED = re.compile(r"\\.")
# So is a match a failed assertion reports: pytest echoing a test's expected text.
ASSERTION = re.compile(r"\bassert\b|AssertionError")
# And one right after an escaped newline: a traceback serialized into a record -- a JSON
# health file's `last_traceback` -- whose opening quote a terminal wrapped onto an earlier
# line (4ae355df). A traceback printed ends its lines in real newlines. The exception's
# name may sit between, and nothing else: a `\nifty-lark\` in a Windows path is no escape.
ESCAPED_NEWLINE = re.compile(r"\\n[ \t]*(?:[\w.]+(?:Error|Exception): [^\\\n]*)?$")
# And one in a row of this script's own report (`report_line`), a finding filed already:
# a session comparing two versions of this file had another's missing PIL filed against
# it (baee4081). Read off the row and not the command, since a report is redirected,
# sorted and printed by anything. The padded project name, at least `REPORT_PAD` wide, is
# what "virtual environment: No module named pip" has not.
REPORT_PAD = 14
REPORT_ROW = re.compile(
    rf"^[\s<>+-]*\S+ *(?<=.{{{REPORT_PAD}}}) (?:{'|'.join(cls for cls, _ in RESULT_PATTERNS)}): "
)

# Commands that are friction whatever they return, once they ran (`NEVER_RAN`).
NO_VERIFY = re.compile(r"\bgit\b[^\n]*--no-verify")
HAND_PROVISION = re.compile(
    r"(?:^|&&?|\|\|?|;)\s*(?:"
    r"uv(?:\.exe)?\s+(?:sync|venv|pip\s+install)\b|"
    r"(?:\S*python\S*\s+-m\s+)?pip3?\s+install\b|"
    r"\S*python\S*\s+-m\s+venv\b|"
    r"npm\s+(?:ci|install|i)(?:\s+(?:--prefix\s+\S+|--?[\w-]+(?:=\S+)?))*\s*(?:$|[;&|])|"
    r"\S*python\S*\s+[\"']?\S*worktree\.py[\"']?\s+provision\b"
    r")",
    re.M | re.I,
)
# The clause in `SCOPE_RULE` that tells a session not to, as written since tests came
# back to project sessions. A tree whose copy predates it was never told.
HAND_PROVISION_BAN = "provision the tree by hand"
COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("no-verify", NO_VERIFY),
    # In command position, so a heredoc's text is not a poll; and not `gh pr checks
    # --watch`, which `.claude/fixer.md` prescribes as the one blocking wait.
    # Nor one settle right before that same `--watch`, which returns at once when a push
    # has no checks yet: one call, not a loop (44a5ff19).
    (
        "poll",
        re.compile(
            r"(?:^|&&|\|\||;)\s*(?:sleep\s+\d{2,}\b(?![^\n]*\bgh\s+pr\s+checks\b[^\n]*--watch)|"
            r"until\b[^\n]*;\s*do\b[^\n]*\bsleep\b)",
            re.M,
        ),
    ),
    # The push gate is the PR gate's whole suite, run locally: the gate's job, not a session's.
    # In command position, so a grep or sed that merely names the file is not it (30d0035d).
    (
        "full-suite",
        re.compile(
            r"(?:^|&&?|\|\|?|;)\s*(?:&\s*)?(?:\S*python\S*\s+)?\S*run_push_gate\.py\b|"
            r"\bpre-commit\s+run\b[^\n]*(?:devkit-push-gate|--hook-stage[\s=]+pre-push)",
            re.M,
        ),
    ),
    # A tree provisioned by hand: what project sessions spent their turns on until #806
    # took tests off them, and what `run-tests.py` does for them since tests came back
    # (2026-12-17). Read in command position (`_command_classes`); `npm install` only
    # with no package named, since one naming a package changes the dependencies.
    ("hand-provision", HAND_PROVISION),
    # No class for a file written through a shell heredoc. One stood here while Claude
    # Code's Bash tool halved a doubled backslash; 2.1.340 ended that, and the last three
    # rows were writes that arrived byte for byte (2290fc2d).
)
# A directory that is a scratch repository: a `tmp*` or `temp` segment, or the shell's
# temp variable. A `--no-verify` there commits a fixture that nothing gates (7ce3ea59, a
# release repro under the job's `tmp/`); `templates/` is not one.
SCRATCH_DIR = re.compile(
    r"(?:^|[\\/])(?:tmp\w*|temp)(?:[\\/]|$)|\$(?:env:)?\{?(?:TMP|TEMP|TMPDIR)\b", re.I
)
GIT_C = re.compile(r"\bgit\s(?:[^\n]*?\s)?-C\s+(\S+)")
# What `scratch_only` follows a scratch repository through: a shell variable naming it and
# a step down inside it (004d53f9). A value that is itself an expansion binds nothing.
ASSIGNMENT = re.compile(r"\s*(?P<name>[A-Za-z_]\w*)=(?P<value>\"[^\"$`]*\"|'[^']*'|[^\s\"'$`]*)\s*")
EXPANSION = re.compile(r"\$(?:(?P<bare>[A-Za-z_]\w*)|\{(?P<braced>[A-Za-z_]\w*)\})")
# A shell statement that only assigns a quoted value, or a use of a variable: the two
# `held_expanded` reads in order. `X="a" cmd` is a command with an environment, not one.
HELD_OR_USED = re.compile(
    r"(?:(?<=[;&|\n])|\A)[ \t]*(?:export[ \t]+)?(?P<name>[A-Za-z_]\w*)="
    r"(?P<value>\"[^\"\n]*\"|'[^'\n]*')(?=[ \t]*(?:[;&|\n]|\Z))|" + EXPANSION.pattern
)
ROOTED = re.compile(r"[\\/~$]|\w:")
# Every spelling of a step into a directory, lower-cased: PowerShell's own and its aliases
# beside the shell's, flags such as `-LiteralPath` skipped (6c15f5c6, a probe worktree under
# the job's `tmp/` entered with `Set-Location`).
CHANGES_DIRECTORY = frozenset({"cd", "pushd", "chdir", "set-location", "sl", "push-location"})
# What `taken_back` reads. A WIP commit is how a session carries a dirty tree over a rebase,
# since the stash stack is shared: undone in the call that made it, it reached nothing a
# hook guards (ded3ca52). `GIT_UNDO` is a `reset` to some steps behind `HEAD`.
GIT_COMMIT = re.compile(r"\bgit\s(?:[^\n]*?\s)?commit\b")
GIT_PUSH = re.compile(r"\bgit\s(?:[^\n]*?\s)?push\b")
GIT_UNDO = re.compile(
    r"\bgit\s+reset\b(?:\s+-\S+)*\s+(?:HEAD|@)(?:~(?P<steps>\d*)|(?P<carets>\^+))"
)
# What `claims_only` reads. A claim ref under `refs/devkit/` is no branch and no tag, so the
# pre-push policy reads nothing of it, and `job_claims._push` sends one `--no-verify`
# itself: a session clearing a PC's stale claims by hand skipped nothing (8d22c032).
# `PUSH_ARGS` is what follows `push`; `NAMED_REF` every `refs/` path a command spells.
CLAIM_REFS = "refs/devkit/"
PUSH_ARGS = re.compile(r"\bgit\s(?:[^\n]*?\s)?push\b(?P<args>.*)")
NAMED_REF = re.compile(r"\brefs/[\w./-]+")
# A word of a push statement that names no ref of its own: shell syntax, a redirect, or a
# PowerShell cmdlet feeding a computed refspec.
PUSH_SYNTAX = re.compile(r"[|{}()]*|\d?>&?\d?|[A-Z][A-Za-z]+-[A-Z]\w*|%")
# A heredoc, from its `<<TAG` to the line that is only `TAG`, or to the end of an
# unterminated one; `command_position` blanks the body.
HEREDOC_SPAN = re.compile(
    r"<<-?\s*(['\"]?)(?P<tag>\w+)\1(?P<rest>[^\n]*)\n[\s\S]*?(?:^[ \t]*(?P=tag)[ \t]*$|\Z)",
    re.M,
)

# A command reading back text the harness wrote, which quotes the very patterns above:
# the triage log, the ledger, a transcript, a friction file. Its output is never friction.
# So for the pass's own record and what the triage script prints, which quote every
# project's failure they filed: `grep psutil logs/fix-pass.log` beside a `git log` was
# filed as devkit missing a module it never imports (8860784d).
READS_HARNESS_TEXT = re.compile(
    r"harness-triage\.log|harness-events[^\s'\"]*\.log|\.jsonl\b|friction[^\s'\"/\\]*\.md|"
    r"fix-pass[\w.-]*\.log|harness_triage\.py|logs[\\/]findings[\\/]"
)
# The machine's interpreter by bare name, in command position. In a tree whose own
# `.venv` is there, its "No module named pytest" is the session picking the wrong
# interpreter, not an environment that is missing (devkit's supervisor, 2026-10-01,
# filed against itself); `judged` drops it, since only the tree can say which it was.
# `-c` too: a social-scraper session read parquet with the machine's `python -c` while its
# tree's `.venv` held the pyarrow the tree imports (9b16713a).
# And by its absolute path, in a subshell or not, unless that path is inside a venv: a QA
# session ran `C:/Python314/python.exe -m pytest` on purpose, and its missing PIL was filed
# as the tree's (5d1b4c68).
BARE_INTERPRETER = re.compile(
    r"(?:^|[;&|(]\s*)(?:python3?|py"
    r"|(?P<quote>['\"]?)(?:[A-Za-z]:)?[\\/](?![^;&|\n'\"]*?[\\/]\.?venv[\\/])"
    r"(?:(?(quote)[^;&|\n'\"]|[^;&|\s'\"])*[\\/])?python3?)"
    r"(?:\.exe)?['\"]?" + INTERPRETER_FLAGS + r"\s+-[A-Za-z]*[mc]\s",
    re.M,
)
# The same interpreter running anything at all: `_environment_excused` asks it of a
# throwaway program, which may be a script by its path rather than a `-c`.
MACHINE_INTERPRETER = re.compile(r"(?:^|[;&|]\s*)(?:python3?|py)(?:\.exe)?\s", re.M)
# A command whose output is read for an environment failure even when it exited 0.
SEES_ENVIRONMENT = re.compile(r"(?:^|[;&|]\s*)(?:\S*python\S*\s+-m\s+pytest|pytest|git)\b", re.M)
# A git subcommand that can run a hook, whose output is then the hook's as well as git's.
HOOKED_GIT = re.compile(
    r"\bgit(?:\s+(?:-[Cc]\s+\S+|-\S+))*\s+(?:commit|push|pull|merge|rebase|am|cherry-pick|"
    r"revert|checkout|switch|clone|worktree|hook)\b"
)
# Claude Code's file for a background task's output: a run of the session's own, read late.
TASK_OUTPUT = re.compile(r"[\\/]tasks[\\/]\w+\.output\b")
# A quoted argument, whose `|`, `;` and newlines separate no statements: the `\|pytest` of
# `grep -n "full-suite\|pytest"` read as a pytest in command position, and the file it
# grepped quoted "No module named pytest" (0d422fe7).
QUOTED_ARGUMENT = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
SEPARATOR = re.compile(r"[;&|\n]")
# The quoted command line an `ssh` hands another PC, read off a `command_position`.
SSH_SENT = re.compile(
    r"(?:^|[;&|(])\s*ssh(?:\.exe)?[ \t][^;&|\n'\"]*(?P<sent>" + QUOTED_ARGUMENT.pattern + ")",
    re.M,
)
# A shell reading a heredoc as its script: `bash <<EOF`, `sh -s <<'EOF'`. That body is
# commands; any other heredoc's is data, as a commit message is.
SHELL_READER = re.compile(r"(?:^|[\s;&|(])(?:ba|z|da)?sh(?:\.exe)?\b|\bpwsh\b|\bpowershell\b", re.I)
# The statements of a command line; within one, only what leads its pipeline prints.
STATEMENT = re.compile(r"&&|\|\||[;\n]")
# Git's own voice. Everything else these subcommands print is the repository's text -- a
# diff, a blob, a log -- which quotes an error as readily as a test fixture does
# (83496ae4). Not `commit` or `push`: what they print besides is a hook's, and a hook's
# "No module named" is the environment. `status` prints only the tree's own paths, and
# leads the diff a ship step reads (5453c7ae).
GIT_DIAGNOSTIC = re.compile(r"^(?:fatal|error|warning): .*$", re.M)
# A line a program prints to say it failed: git, Python's exception or `python -m`, a
# shell, cmd.exe, the Store's Python stub. A hook's output shares a call with a file the
# next statement printed, and source quotes an error mid-line: a `Get-Content` of a test
# after `git worktree add` was filed for the exception that test builds (fc70e1d4).
SPOKEN = re.compile(
    r"^(?:(?:fatal|error|warning): |(?:E\s+)?\w+Error: |[^'\"\n]*python[\w.]*: No module named |"
    r"\S+: (?:line \d+: )?\S+: command not found|'[^'\n]+' is not recognized as |"
    r"Python was not found).*$",
    re.M | re.I,
)
GIT_READERS = frozenset(
    {"diff", "show", "log", "blame", "grep", "cat-file", "format-patch", "status"}
)
# Statements that print nothing of their own, so they leave a git read a git read.
SILENT = frozenset({"cd", "pushd", "popd"})

# The opening message of a session the fix pass dispatched: every prompt's finish line.
DISPATCHED = "the fix pass commits, pushes"
# ... and every prompt's first sentence, which a prompt cut short still carries, and the
# mark the pass leaves in a tree it cut (`fix_reports.ORIGIN_FILE`, spelled here because
# that module is imported by what imports this one), which outlives the first message
# when a later harvest reads a later chunk. A robo QA session (`robo_qa.brief`, held equal
# by a test) is told `.claude/fixer.md` governs it "tests and provisioning included", so it
# is one of them: ce02d69f filed one installing the extra its change was about.
DISPATCHED_MARKS = (
    DISPATCHED,
    "dispatched by the fix pass",
    "You are a robo QA session, dispatched by devkit",
)
ORIGIN_FILE = Path("logs") / "fix-origin"
# How `acceptance.brief` opens every checker's prompt (held equal by a test; spelled here,
# not imported, for the reason above). A checker's last words are its verdict, which
# `acceptance.py` reads back and tells the owner itself, so a step it names is not a job
# lost: b1c24d23 filed a checker's "nothing counts until you run `social-scraper login
# x`", the owner's sign-in already on the ledger awaiting them (106238c3).
CHECKER_MARK = "You are the acceptance checker"
# Skills whose own checklist runs the suite whole, so a session that invoked one was asked
# for the whole run: `supervise-fix-pass` §4 has the supervisor run `posix-rehearsal.py`
# before each iteration (3db42b06, filed at a supervisor's rehearsal run). Held to that
# by `tests/test_session_friction.py`, which fails once a named skill stops asking.
WHOLE_SUITE_SKILLS = frozenset({"supervise-fix-pass"})
# How `fix_prompts.coverage_prompt` sends a fixer to move a runtime (held equal by a test).
# Its first whole run is the baseline of a change to what every test reads, though no file
# has changed yet: 817904fc filed skinamp's, before its move from python 3.12 to 3.14.
# Its first edit after that baseline is the move, whatever file it is in, so the run on the
# result is asked for too: devkit and homelab pin their Python in `.devkit.toml` and a
# workflow, neither a `SUITE_WIDE_FILE` (28da8ca2, 52e07aba).
RUNTIME_MOVE = " Move each runtime: "
INVOKED_SKILL = re.compile(r"<command-name>/([\w:-]+)</command-name>")
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"})

# A test run in command position -- not `pytest` inside a heredoc's source -- whose
# arguments name nothing narrower than the suite: where a targeted run was asked for.
TEST_RUN = re.compile(
    r"(?:^|&&?|\|\|?|;)\s*(?:&\s*)?(?:\S*python\S*\s+-m\s+pytest|"
    r"(?P<runner>\S*python\S*\s+\S*run-tests\.py)|uv\s+run\s+pytest|pytest)(?=\s|$)"
    r"(?P<rest>[^|;&>\n]*)",
    re.M,
)
# The project's test runner, and the flag that says its bare run is not the suite: devkit's
# and the template's run the tests for what changed unless given `--all` (0a9897d7, retired
# six times as other causes). A runner without the flag runs everything bare.
RUNNER = "scripts/run-tests.py"
TARGETED_RUNNER = re.compile(r"add_argument\(\s*[\"']--all[\"']")
# A command that changes what the next test run sees without touching a file: a service
# started, dependencies installed, a database created, the branch moved. A run after one
# of these reads something new, so it is not a rerun (eda7aed7: a carameli session
# started its db, then brought compose up, between three runs of one test file).
ENVIRONMENT_CHANGE = re.compile(
    r"(?:^|&&?|\|\|?|;)\s*(?:"
    r"docker\s+(?:compose\s+)?(?:up|start|restart|run|build|create)\b|"
    r"(?:npm|pnpm|yarn)\s+(?:ci|install|i)\b|"
    r"(?:\S*python\S*\s+-m\s+)?pip\s+install\b|uv\s+(?:sync|pip|venv|lock)\b|"
    r"psql\b|createdb\b|\S*python\S*\s+\S*(?:bootstrap|worktree)\.py\b|"
    r"git\s+(?:checkout|switch|merge|pull|reset|rebase|cherry-pick|apply|stash)\b|"
    r"sed\s+-i\b"
    r")",
    re.M,
)
NARROWING_FLAGS = frozenset(
    {"--changed", "--target", "-k", "--lf", "--last-failed", "--help", "-h"}
    | {"--co", "--collect-only", "--version", "--sf"}
)
# Roots that are a whole suite: devkit's own, and the vendored tier every project runs.
SUITE_ROOTS = frozenset(
    {"tests", "tests/", ".", "./", "scripts/hooks/tests", "scripts/hooks/tests/"}
)
# `$p`, `${files[@]}`, `$env:T`, `%TARGET%`, PowerShell's splat `@t`: an argument the
# shell fills in, which the detector cannot see, so it reads as narrowing, not as nothing.
SHELL_VARIABLE = re.compile(r"\$\{?[A-Za-z_]|%[A-Za-z_]\w*%|^@[A-Za-z_]\w*$")
# Files every test in a suite reads: the interpreter's pin, the dependency set, the lock
# that pins it, the runner's own configuration. The first test run after a change to one
# is targeted at the whole suite, because that is what the change touches -- retired as
# that four times before the detector learned it (7458ed23 a pytest `addopts`, 77e3c01d a
# library's dependency floors and its relock).
SUITE_WIDE_FILE = re.compile(
    r"(?:^|[\\/])(?:pyproject\.toml|uv\.lock|poetry\.lock|setup\.(?:cfg|py)|tox\.ini|"
    r"pytest\.ini|conftest\.py|requirements[\w.-]*\.txt|package(?:-lock)?\.json|"
    r"pnpm-lock\.yaml|yarn\.lock|\.(?:python|node)-version|\.nvmrc|"
    r"(?:vitest|jest)\.config\.\w+)$"
)
# The same change made by a command: a relock, a dependency added or removed. Not
# `uv sync`, which installs what the lock already said.
SUITE_WIDE_COMMAND = re.compile(
    r"(?:^|&&?|\|\|?|;)\s*(?:(?:uv|poetry)\s+(?:lock|add|remove)|"
    r"(?:npm|pnpm|yarn)\s+(?:add|remove|uninstall))\b",
    re.M,
)
# pytest saying a run stopped before any test: it checked no change, so the whole run
# after it is still the one that does (4812c0c7, a conftest edit whose first run stopped
# at another file's import, filed its rerun as the habit).
RAN_NOTHING = re.compile(r"Interrupted: \d+ errors? during collection|\bno tests ran\b")
# Git reporting what the working tree changes: `status` and `diff`, not a commit's history.
GIT_TREE_READ = re.compile(r"(?:^|[;&|]\s*)git\s+(?:status|diff)\b", re.M)
# A path in that report: a short or long status line, a diffstat row, a diff header.
GIT_CHANGED_PATH = re.compile(
    r"^(?:(?:[MADRCU?][MADRCU? ]|[ ][MADRCU?]) (?:\S+ -> )?(?P<short>\S+)[ \t]*$"
    r"|\t(?:modified|new file|deleted|renamed|both modified):[ \t]+(?:\S+ -> )?(?P<long>\S+)"
    r"|diff --git a/\S+ b/(?P<diff>\S+)"
    r"| (?P<stat>\S+)[ \t]+\|[ \t]+(?:\d+|Bin)\b)",
    re.M,
)
# A file a Codex `apply_patch` names, whose patch rides in the command.
PATCHED_FILE = re.compile(r"^\*\*\* (?:Update|Add) File: (.+)$", re.M)
# Where a Python project declares what it installs, and the commands that declare it. A
# module a run lacked that the session declares after it was the project's undeclared
# dependency -- the defect it was fixing -- not a tree the harness left unprovisioned
# (8d969865: a regression test failing on duckdb's undeclared `pytz`, then pytz added).
DEPENDENCY_FILE = re.compile(
    r"(?:^|[\\/])(?:pyproject\.toml|setup\.(?:cfg|py)|requirements[\w.-]*\.txt)$"
)
DEPENDENCY_COMMAND = re.compile(r"(?:^|&&?|\|\|?|;)\s*(?:uv|poetry)\s+add\b[^\n;&|]*", re.M)

# The user telling a session it went wrong -- the most expensive friction there is, and
# the one no tool result carries. Skipped on a session's opening message, which is the
# task, and on anything the harness injected (`<command-name>`, pasted blocks).
FRUSTRATION = re.compile(
    r"\bwhy (?:did|do|does|is|are|would) (?:you|it|this|the)\b|keeps? happening|\bi hate\b|"
    r"\b(?:you|agents?|it|they) shouldn'?t\b|\bstop (?:doing|asking)\b|dead end|what prompted|"
    r"\bstill (?:broken|failing)\b",
    re.I,
)
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# A person taking back the tool call they just rejected: their next words tell the session
# to carry on. 2d09d89e: "sorry, please resume" after a rejected `sync-codex-context.py`,
# which the session re-ran as it was -- a slip of the person's key, not the harness.
# Claude Code's own "[Request interrupted by user ...]" line between the two is not words.
RESUMED = re.compile(
    r"^\W*(?:(?:sorry|oops|my bad|whoops|mistake)\b|(?:please\s+)?"
    r"(?:resume|continue|go (?:ahead|on)|proceed|carry on|keep going)\b)",
    re.I,
)
INTERRUPTED = "[Request interrupted by user"
# A dispatched session's last words handing a choice to someone who is not there. The
# ledger sweep ended "the last group needs your decision" with its pick marked
# "(Recommended)" -- a recommendation is the decision, so this is always a lost session.
HANDED_BACK = re.compile(
    r"\bneeds? your (?:decision|call|input|approval|go-ahead)\b|\byour call\b|\bup to you\b|"
    r"\b(?:let me know|tell me) (?:which|if|whether|how)\b|\b(?:do|would) you (?:want|like|prefer)\b|"
    r"\b(?:should|shall) I\b|\bwant me to\b",
    re.I,
)
# What an ending quotes is a program's words, not the session's: a tab's label `needs your
# input`, reported by a QA session that had passed its batch and shipped (6ae47ab3).
QUOTED_WORDS = re.compile(
    r"```.*?(?:```|\Z)|`[^`\n]*`|\"[^\"\n]*\"|"
    r"\N{LEFT DOUBLE QUOTATION MARK}[^\n]*?\N{RIGHT DOUBLE QUOTATION MARK}",
    re.S,
)
# A session's last words giving the person a job, which they will forget: "you need to run
# X", "once this merges, rebuild Y", "run Z on each PC". What such a session owed instead
# is a task in `QUEUE_DIR` (`.claude/ship-intent.md`'s last section). Narrow on purpose, matched a
# sentence at a time and held to an instruction, not a mention: a first cut matched 54 of
# 393 endings, many of them only saying a PR waits for a merge or that something was once
# done by hand. So no bare "manually", and "merge" and "review" are not among the verbs,
# which is what a gated PR rightly asks of its person.
QUEUE_DIR = after_merge.QUEUE_DIR
LEFT_TO_DO_CLASS = "left-to-do"
TODO_VERB = (
    r"(?:re-?run|run|re-?build|build|re-?start|start|re-?load|re-?deploy|deploy|pull|upgrade|"
    r"install|apply|execute|reboot|log ?in|sign ?in|resolve|tell)"
)
LEFT_TO_DO = re.compile(
    r"\b(?:what|the (?:one )?things?|one thing) you(?:'ll| will)? (?:still )?(?:need|have) to do\b|"
    r"\byou need to act\b|\bneeds your action\b|"
    rf"\bneeds? you to {TODO_VERB}\b|"
    rf"\byou(?:'ll| will)? (?:still |also |then )?(?:need|have) to (?:\w+ )?{TODO_VERB}\b|"
    rf"\b(?:until|unless|once|after) you {TODO_VERB}\b|"
    # An instruction waiting on a merge: the imperative, right after the clause that names it.
    rf"\b(?:after|once|when) (?:this|it|that|the PR|PR #\d+|#\d+) (?:merges|lands|is merged)\b"
    rf"[^.\n]{{0,90}}[,:] *{TODO_VERB}\b|"
    # An instruction by where it must happen: only as an imperative, opening its clause.
    rf"(?:^|[:,;] )[\W\d]*{TODO_VERB}\b[^.\n]{{0,90}}"
    r"\b(?:yourself|by hand|manually|on (?:each|every|your other|the other) (?:machine|PC|computer))\b",
    re.I,
)
# What turns a matching sentence back into an offer, or into nobody's job. `/ship` is the
# one instruction a session may leave a person: its own ending says so.
TODO_EXCUSED = re.compile(
    r"\bnothing (?:for you|you need|to do)|\bno need\b|"
    r"\b(?:don't|do not|won't|will not|never) (?:need|have) to\b|"
    r"\bif you (?:want|would like|'d like|prefer|need)\b|/ship\b|\byou (?:can|could)\b|\boptional|"
    # The conditional: what a plan not yet built would cost the person, laid out for them to
    # choose (c1292059). It becomes a job only once the plan is built, and is filed then.
    r"\bwould (?:\w+ )?(?:need|have|require|mean)\b|\byou'd (?:\w+ )?(?:need|have) to\b|"
    # What a later visit will cost, said as a heads-up: "next time you'll need to sign in
    # again" (1968e8d6). Nothing is owed until the person comes back, and then they are there.
    r"\bnext time\b|"
    # How the pass recovers from a lapsed login: "After you run `claude auth login` there,
    # the next pass sends again" (fe117878), of a feature, with every PC signed in. A login
    # that does lapse is its own row, which asks the owner (`fix_loop.login_refused`).
    r"^\W*(?:after|once) you (?:re-?)?run `claude auth login`[^,.]*, |"
    # A site's lock on the owner's account, reported: only they can answer its captcha or
    # code (`harness_triage.PERSON_ONLY`), and the scrape that met it files the step
    # (c385011e, whose session was sent at a sign-in no fixer can do).
    r"\baccount is (?:locked|challenged)\b[^.\n]*\bneeds you to (?:log|sign) ?in\b|"
    # What does not happen at the next Windows sign-in: "nothing of pathswitch runs after you
    # sign in" (e58abd46), of a program its owner keeps off. A sign-in something waits on is
    # said with "until", or as what does start after it, and is still a job.
    r"\b(?:nothing|never|(?:does|do|will) not|doesn't|don't|won't)\b"
    r"(?:(?!\buntil\b)[^.,;:\n])*\bafter you (?:log|sign) ?in\W*$",
    re.I,
)
# Someone else's words being reported: a session sent at a `left-to-do` row says what the
# row said on its way to saying it did the job, and filed, each would send a session at
# its own report. Read before the match only, or "I said so" after a real job excuses it.
TODO_REPORTED = re.compile(
    r"\b(?:had said|said|says|quoted|quotes|named|names|told|claimed|asked|stated)\b|[\"“]"
)
# Restarting the program the person has open, left to their moment: no session may close it
# under them, and it is over the next time they do. c6f24ddb: "Restart D2R when it suits
# you", a game in play, and the line's "until you restart" was filed as a job. Only a bare
# restart on such a line is excused: "run X when it suits you" is still one forgotten.
AT_THEIR_MOMENT = re.compile(
    r"\b(?:re-?start|re-?open) [^.\n]{1,40}? when(?:ever)? "
    r"(?:it suits you|it's convenient|you like|you're (?:done|ready|finished))\b",
    re.I,
)
BARE_RESTART = re.compile(r"\byou re-?start(?: it)?\W*$", re.I)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
FENCE = "```"


def _hands_over(sentence: str) -> bool:
    """`sentence` gives the person a job, in its own voice."""
    found = LEFT_TO_DO.search(sentence)
    if found is None or TODO_EXCUSED.search(sentence):
        return False
    return not TODO_REPORTED.search(sentence[: found.start()])


def left_to_do(text: str) -> str:
    """The first sentence of `text` handing the person a job, or "". A fenced block is the
    job's command, and the line introducing it is what names it as theirs."""
    fenced = False
    for line in text.splitlines():
        if line.strip().startswith(FENCE):
            fenced = not fenced
            continue
        theirs = AT_THEIR_MOMENT.search(line) is not None
        for sentence in () if fenced else SENTENCE_END.split(line):
            if _hands_over(sentence) and not (theirs and BARE_RESTART.search(sentence)):
                return sentence.strip()
    return ""


# --- the detectors ------------------------------------------------------------------------


def own_words(text: str) -> str:
    """`text` less what it quotes -- see `QUOTED_WORDS`."""
    return QUOTED_WORDS.sub(" ", text)


def normalize(text: str) -> str:
    """The part of a message that stays the same when the defect recurs."""
    text = ANSI.sub("", text)
    text = re.sub(r"[A-Za-z]:[\\/][^\s'\"]*?worktrees[\\/][^\s\\/'\"]+", "<tree>", text)
    text = re.sub(r"\b[0-9a-f]{7,40}\b", "<sha>", text)
    text = re.sub(r"\d{2,}", "N", text)
    return " ".join(text.split())


def same_command(command: str) -> str:
    """What makes two failed calls in one session the same call: the whole command, its
    numbers kept. 967e40ba was a bisect filed as one command failing seven times -- the
    key was `normalize` cut to `SNIPPET`, so a 120-character script path filled it before
    the ranges began, and folding the digits had already made `25-50` of `38-50`."""
    text = re.sub(r"[A-Za-z]:[\\/][^\s'\"]*?worktrees[\\/][^\s\\/'\"]+", "<tree>", command)
    return " ".join(text.split())


def _snippet(text: str, pattern: re.Pattern[str]) -> str:
    """From the match on: what grouped recurrences share, not the context before it."""
    text = ANSI.sub("", text)
    found = pattern.search(text)
    start = found.start() if found else 0
    return normalize(text[start : start + SNIPPET])


def command_position(command: str) -> str:
    """`command` with every separator inside a quoted argument blanked, so a pattern
    anchored on one finds only what the shell would run. Same length, and the quoted
    text is otherwise kept: `pytest "tests/x.py"` still names its file.

    A heredoc's body is blanked whole, unless a shell reads it as its script: its lines
    start no statement. A `git commit -F - <<'EOF'` whose message had a line opening
    "pytest its project names." was filed as a whole-suite run (f2fccb72)."""
    command = HEREDOC_SPAN.sub(lambda found: _blank_body(command, found), command)
    return QUOTED_ARGUMENT.sub(lambda quoted: SEPARATOR.sub(" ", quoted.group()), command)


def _blank_body(command: str, found: re.Match[str]) -> str:
    """`found`, a `HEREDOC_SPAN`, with all past its first line as spaces; kept as it is
    where the statement feeding it is a shell's."""
    head, _, body = found.group().partition("\n")
    line = command[command.rfind("\n", 0, found.start()) + 1 : found.start()]
    if SHELL_READER.search(line):
        return found.group()
    return f"{head} {' ' * len(body)}"


def held_expanded(command: str) -> str:
    """`command_position` of `command` with each quoted value a shell variable holds put
    where the variable is used, and the assignment, which runs nothing, taken out. What
    `TEST_RUN` reads: `T="python -m pytest -q"; $T tests/x.py` ran one file, and its
    assignment was filed as a run naming none (67f9ca27)."""
    held: dict[str, str] = {}

    def put(found: re.Match[str]) -> str:
        if found["name"]:
            held[found["name"]] = found["value"][1:-1]
            return ""
        return held.get(found["bare"] or found["braced"], found.group())

    return HELD_OR_USED.sub(put, command_position(command))


def runs_tests(command: str) -> bool:
    """`command` runs a test suite in command position."""
    return bool(TEST_RUN.search(held_expanded(command)))


def suite_root(rest: str) -> str:
    """The `SUITE_ROOTS` entry a whole run's arguments name, one spelling per root; `""`
    for none, which is the runner's configured default."""
    for token in rest.split():
        word = token.strip("'\"").replace("\\", "/")
        if word in SUITE_ROOTS:
            return word.rstrip("/") or "."
    return ""


def whole_runs(command: str, targeted_runner: bool = False) -> list[str]:
    """The `suite_root` of each whole-suite test run in `command`, in order. Under a
    `targeted_runner`, `run-tests.py` is whole only when told `--all` or a suite root."""
    found = []
    for run in TEST_RUN.finditer(held_expanded(command)):
        rest = run.group("rest") or ""
        words = {token.strip("'\"").replace("\\", "/") for token in rest.split()}
        if run.group("runner") and targeted_runner and not words & (SUITE_ROOTS | {"--all"}):
            continue
        if full_suite(rest):
            found.append(suite_root(rest))
    return found


def reports_suite_change(command: str, text: str) -> bool:
    """`text`, what `command` printed, is git saying the tree changes a `SUITE_WIDE_FILE`.

    A change the session found rather than made (493a237b): an ibkr_trader fixer's tree
    arrived with `uv.lock` relocked by its provisioning, its first `git status` said so,
    and the whole-suite runs that checked the relock were filed as the habit, since the
    transcript held no edit or relock of its own."""
    if not GIT_TREE_READ.search(command_position(command)):
        return False
    return any(
        SUITE_WIDE_FILE.search(next(path for path in found.groups() if path))
        for found in GIT_CHANGED_PATH.finditer(ANSI.sub("", text))
    )


def full_suite(rest: str) -> bool:
    """A test command's arguments select no subset: they name a suite root, or nothing
    narrower. pytest runs the union of its paths, so a root named beside a file is still
    the whole root (0926-18: 1,388 tests, twice); only a selector narrows it."""
    words = [token.strip("'\"") for token in rest.split()]
    if any(word.split("=", 1)[0] in NARROWING_FLAGS for word in words):
        return False
    if any(word.replace("\\", "/") in SUITE_ROOTS for word in words):
        return True
    for word in words:
        if word.startswith("-"):
            continue
        if "/" in word or "\\" in word or "::" in word or word.endswith(".py"):
            return False
        if SHELL_VARIABLE.search(word):
            return False
    return True


# What a command-shaped class is filed as. Stable on purpose: the ledger groups by the
# detail, and 33 full-suite runs spelled 33 ways were 33 groups for one habit. The
# command itself rides in the finding's `command` field.
COMMAND_DETAIL = {
    "full-suite": "a session ran a whole test suite where a targeted run was asked for",
    "poll": "a session waited in a sleep or until loop",
    "no-verify": "a session committed with --no-verify",
    "hand-provision": "a session provisioned its tree by hand, which run-tests.py does for it",
}


def entered(where: str, target: str) -> str:
    """The directory a step to `target` from `where` lands in, as far as `SCRATCH_DIR` needs
    it. A relative step down stays in a scratch tree; any other target stands for itself,
    so `cd ../../ws` or an unbound `$REPO` reads as having left."""
    if SCRATCH_DIR.search(where) and target and ".." not in target:
        if not ROOTED.match(target):
            return f"{where}/{target}"
    return target


def scratch_only(command: str) -> bool:
    """Every `--no-verify` git statement in `command` runs in a scratch repository: after
    a `cd` into one, or with `git -C` naming one, spelled through a variable the command
    set or a step down from a scratch directory. A step taken in a `( ... )` subshell
    ends with it (0d2ce376, a QA session's push inside a throwaway clone)."""
    where, verdicts = "", []
    names: dict[str, str] = {}
    outer: list[str] = []  # where each subshell still open was entered from

    def expanded(word: str) -> str:
        return EXPANSION.sub(lambda m: names.get(m["bare"] or m["braced"], m[0]), word)

    for spelled in STATEMENT.split(command):
        bare = QUOTED_ARGUMENT.sub("", spelled)
        part = spelled.lstrip(" \t(")
        opened = spelled[: len(spelled) - len(part)].count("(")
        closed = opened + bare.count(")") - bare.count("(")
        outer += [where] * (opened + max(-closed, 0))
        if closed > 0:
            part = part.rstrip(" \t)")
        words = [word.strip("'\"") for word in part.split()]
        if bound := ASSIGNMENT.fullmatch(part):
            names[bound["name"]] = bound["value"].strip("'\"")
        elif words and words[0].lower() in CHANGES_DIRECTORY:
            places = [word for word in words[1:] if not word.startswith("-")]
            where = entered(where, expanded(places[0]) if places else "")
        elif NO_VERIFY.search(part):
            target = GIT_C.search(part)
            at = entered(where, expanded(target[1].strip("'\""))) if target else where
            verdicts.append(bool(SCRATCH_DIR.search(at)))
        for _ in range(min(closed, len(outer))):
            where = outer.pop()
    return bool(verdicts) and all(verdicts)


def taken_back(command: str) -> bool:
    """Every `--no-verify` in `command` is on a commit a `git reset` later in the same call
    undoes, with nothing pushed: work carried over a rebase, not a commit let past a hook."""
    commits, undone, skipped = 0, 0, False
    for part in STATEMENT.split(command):
        if GIT_PUSH.search(part):
            return False
        if GIT_COMMIT.search(part):
            commits += 1
            skipped = skipped or bool(NO_VERIFY.search(part))
        elif NO_VERIFY.search(part):
            return False
        elif commits and (undo := GIT_UNDO.search(part)):
            undone += int(undo["steps"] or len(undo["carets"] or "^"))
    return skipped and undone >= commits


def _pushes_claims(statement: str) -> bool:
    """`statement` is a `git push` whose every refspec after the remote is a claim ref,
    spelled out or computed from a variable."""
    args = PUSH_ARGS.search(statement)
    if args is None:
        return False
    words = [word.strip("'\"(){}") for word in args["args"].split()]
    places = [w for w in words if w and not w.startswith("-") and not PUSH_SYNTAX.fullmatch(w)]
    return all(CLAIM_REFS in word or "$" in word for word in places[1:])


def claims_only(command: str) -> bool:
    """Every `--no-verify` in `command` is on a push of claim refs alone: `command` names
    at least one `refs/` path and every one is under `refs/devkit/`, so a refspec computed
    from a variable can only be one of those."""
    named = NAMED_REF.findall(command)
    if not named or any(not ref.startswith(CLAIM_REFS) for ref in named):
        return False
    skipping = [part for part in STATEMENT.split(command) if NO_VERIFY.search(part)]
    return bool(skipping) and all(_pushes_claims(part) for part in skipping)


def changes_the_suite(event: Event) -> bool:
    """`event` changes what every test reads: it edits a `SUITE_WIDE_FILE`, or relocks.
    `Read` names a `file_path` too, and reading the lock changes nothing."""
    edited = event.path if event.tool in EDIT_TOOLS else ""
    paths = [edited, *(found.strip() for found in PATCHED_FILE.findall(event.command))]
    return any(SUITE_WIDE_FILE.search(path) for path in paths if path) or bool(
        SUITE_WIDE_COMMAND.search(event.command)
    )


def edits_the_tree(event: Event) -> bool:
    """`event` edits a file that ships: not one under the ignored `logs/`."""
    return event.tool in EDIT_TOOLS and "/logs/" not in "/" + event.path.replace("\\", "/")


def declared_text(event: Event) -> str:
    """What `event` adds to its project's dependency set: what an edit writes into a
    `DEPENDENCY_FILE` (a Codex patch rides in its command), and any `uv add`; "" for none."""
    edited = event.path if event.tool in EDIT_TOOLS else ""
    paths = [edited, *(found.strip() for found in PATCHED_FILE.findall(event.command))]
    parts = (
        [event.text or event.command] if any(DEPENDENCY_FILE.search(p) for p in paths if p) else []
    )
    parts += [
        found.group() for found in DEPENDENCY_COMMAND.finditer(command_position(event.command))
    ]
    return "\n".join(parts)


def declares(module: str, text: str) -> bool:
    """`text` names `module`'s top-level package, `-` and `_` alike, as a whole word."""
    name = "[-_]".join(re.escape(part) for part in module.split(".")[0].split("_"))
    return bool(re.search(rf"(?<![\w.-]){name}(?![\w-])", text, re.I))


def _command_classes(
    command: str, checked: frozenset[str] | None = None, targeted_runner: bool = False
) -> Iterator[tuple[str, str]]:
    """What `command` is friction as. After a suite-wide change, `checked` holds the
    suite roots already run whole since it, and a whole run of any other root is not:
    it is what checks the change. The push gate still is. `targeted_runner` as for
    `whole_runs`."""
    for cls, pattern in COMMAND_PATTERNS:
        if _fires(cls, pattern, command):
            yield cls, COMMAND_DETAIL[cls]
    seen = set(checked) if checked is not None else None
    for root in whole_runs(command, targeted_runner):
        if seen is None or root in seen:
            yield "full-suite", COMMAND_DETAIL["full-suite"]
            return
        seen.add(root)


def _fires(cls: str, pattern: re.Pattern[str], command: str) -> bool:
    """Whether the command class `cls` is what `command` did, less what each excuses."""
    if cls == "no-verify" and (
        scratch_only(command) or taken_back(command) or claims_only(command)
    ):
        return False
    if cls == "hand-provision":
        # Each by the directory it runs in: a later `cd` back moves nothing (0efc78bb).
        shown = command_position(command)
        return any(not in_scratch(command[: hit.start()]) for hit in pattern.finditer(shown))
    return bool(pattern.search(command))


def settles(command: str) -> bool:
    """`command` is one `SETTLE`: a sleep of at most `SETTLE_MAX` seconds, then a `gh`
    read of a PR's checks or runs."""
    found = SETTLE.search(command)
    return found is not None and int(found["seconds"]) <= SETTLE_MAX


def settle_read(command: str) -> str | None:
    """What `command` asks once after one bounded sleep, or None when it is not that shape.

    The call holds one sleep of at most `READ_ONCE_MAX` seconds, in no loop, and then asks
    something it had not asked before the sleep -- see `ASKING_PAUSE`. A session is excused
    one of these for each distinct question. Asking once is not a poll; asking the same
    thing again is (`fixer.md`, the *second* identical poll). A `for` that asks each of
    several named things is that many questions, each asked once: seven dashboards, 40 s
    after they were woken (bf233b75).
    """
    found = ASKING_PAUSE.search(_masked(command))
    waits = list(WAITS.finditer(command))
    if found is None or len(waits) != 1:
        return None
    for start, body, end, kind in _loops(command):
        each = kind == "for" and _distinct_runs(command[start : body - 2], command[body:end])
        if not each or body <= waits[0].start() < end:
            return None
    over, asked = _questions(command[found.start("read") :])
    if not asked or set(asked) & set(_questions(command[: found.start()])[1]):
        return None
    if any(map(READS_FILE.match, asked)) and not OUTSIDE_READ.match(asked[0]):
        return None
    # A `gh` read asks GitHub, whose settle is a run attaching: `SETTLE_MAX`.
    asks_github = any(re.match(r"gh\b", step) for step in asked)
    bound = SETTLE_MAX if asks_github else READ_ONCE_MAX
    return "; ".join(over + asked) if int(found["seconds"]) <= bound else None


def _questions(command: str) -> tuple[list[str], list[str]]:
    """`(each `for` header, each statement that asks something)` of `command`, a loop's
    statements read without the keyword before them."""
    steps = [LOOP_BODY.sub("", step) for step in statements(command)]
    over = [step for step in steps if FOR_HEADER.match(step)]
    return over, [step for step in steps if step not in over and not ASKS_NOTHING.match(step)]


def statements(command: str) -> list[str]:
    """Each statement of `command`, a pipeline being one, with a separator inside quotes
    ending none."""
    parts, at = [], 0
    for end in STATEMENT.finditer(_masked(command)):
        parts.append(command[at : end.start()])
        at = end.end()
    return [part.strip() for part in [*parts, command[at:]] if part.strip()]


def written_files(command: str) -> set[str]:
    """The base name of every file `command` redirects into."""
    return {re.split(r"[\\/]", to.strip("\"'"))[-1] for to in WRITES_TO.findall(command)}


def peeks_at(command: str, files: Iterable[str]) -> bool:
    """`command` is one bounded sleep, then one look at one of `files` (base names)."""
    found = ONE_WAIT.match(command)
    if found is None or int(found["seconds"]) > READ_ONCE_MAX or _loops(command):
        return False
    read = found["read"].strip()
    if not FILE_LOOK.match(read) or re.search(r"\b(?:sleep|Start-Sleep|until|while)\b", read):
        return False
    return _names_one(STATEMENT.split(read)[0], files)


def _names_one(text: str, files: Iterable[str]) -> bool:
    """`text` names one of `files` (base names)."""
    return any(
        re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", text) for name in files if name
    )


def waited_out(look: Event, ended: str, returned: str = "") -> bool:
    """The job `look` read had ended, at the stamp `ended`, within `READ_ONCE_MAX` of its
    sleep, so the sleep was a wait for the job's notice. A loop's sleep has no length of
    its own, so it is read from when its call came back, `returned`. A stamp missing says
    it was."""
    slept = ONE_WAIT.match(look.command)
    since, over = _when(look.at if slept else returned), _when(ended)
    if since is None or over is None:
        return True
    seconds = int(slept["seconds"]) if slept else 0
    return over - since <= _dt.timedelta(seconds=seconds + READ_ONCE_MAX)


def in_one_shell(command: str) -> str:
    """`command` with what it hands `sh -c` read as its own statements: the quotes around
    it become a `;` and a space, so every offset holds."""
    return INNER_SHELL.sub(lambda m: f"{m[1]};{m[2] or m[3] or ''} ", command)


def ready_wait(command: str, files: bool = False) -> str | None:
    """What the one bounded wait `command` makes for services to answer asks them, or
    None when it is not that shape -- see `SECONDS_BOUND`.

    `until` loops whose conditions each ask a running thing (not a file, unless `files`)
    and give up by themselves, then the work they waited for. `$SECONDS` is the call's own
    clock, so several of them, or one inside a `for` over three windows, hold the turn no
    longer than the longest bound (f9900fd1). A loop that counts its tries has a clock of its own
    (`COUNTED_LOOP`), so those add up. Every sleep outside them counts towards the same
    `READ_ONCE_MAX`, and one that another loop repeats is a second wait.
    """
    command = in_one_shell(command)
    sleeps = list(SLEEP_FOR.finditer(command))
    loops = _sleeping_loops(command, sleeps)
    counted = {loop: found for loop in loops if (found := _counted_wait(command, loop, files))}
    waits = sorted({loop for loop in loops if loop[3] == "until"} | counted.keys())
    if not waits or (len(loops) > 1 and "SECONDS=" in command):  # a clock set back
        return None
    after = command[max(end for _, _, end, _ in waits) :]
    if not re.sub(r"\bdone\b|[\s;]", "", after):
        return None  # a wait and no work
    clocked = {loop: _until_condition(command, loop) for loop in waits if loop not in counted}
    held = _longest_bound(clocked.values(), files) + _slept_in_all(sleeps, loops, counted)
    asked = [clocked.get(loop) or counted[loop][0] for loop in waits]
    return "; ".join(asked) if held <= READ_ONCE_MAX else None


def _slept_in_all(
    sleeps: list[re.Match[str]],
    loops: list[tuple[int, int, int, str]],
    counted: dict[tuple[int, int, int, str], tuple[str, int]],
) -> int:
    """The seconds a call's `counted` loops can sleep, and its sleeps outside every wait."""
    outside = [
        sleep
        for sleep in sleeps
        if not any(body <= sleep.start() < end for _, body, end, _ in counted)
    ]
    return sum(seconds for _, seconds in counted.values()) + sum(
        _slept_outside(sleep, loops) for sleep in outside
    )


def _sleeping_loops(command: str, sleeps: list[re.Match[str]]) -> list[tuple[int, int, int, str]]:
    """The `_loops` of `command` that hold one of its `sleeps`."""
    return [loop for loop in _loops(command) if any(loop[1] <= s.start() < loop[2] for s in sleeps)]


def _until_condition(command: str, loop: tuple[int, int, int, str]) -> str:
    """What an `until` loop asks."""
    return command[loop[0] + len("until") : loop[1] - len("do")].strip(" \t\n;")


def _reads_noticed(asked: str, files: bool) -> bool:
    """`asked` reads what a notice will speak for: a file, unless `files` are allowed, or
    GitHub inside a test of its output, which no job here writes."""
    if FILE_READ.match(asked) is None:
        return False
    return not files or re.search(r"\bgh\s", asked) is not None


def _counted_wait(
    command: str, loop: tuple[int, int, int, str], files: bool = False
) -> tuple[str, int] | None:
    """What a loop that counts its tries asks between them, and the most seconds it sleeps;
    None for any other loop, or one asking what `_reads_noticed` names or GitHub."""
    start, body, end, kind = loop
    if kind == "until":
        asked, tries = _until_tries(_until_condition(command, loop), command[body:end])
    else:
        header = COUNTED_LOOP.match(command[start : body - len("do")])
        stops = STOPS_EARLY.match(command[body:end].lstrip())
        if header is None or stops is None:
            return None
        asked, tries = stops["asked"].strip(), int(header["seq"] or header["range"])
    if not asked or _reads_noticed(asked, files) or re.match(r"(?:!\s*)?gh\b", asked):
        return None
    each = sum(int(sleep[1]) for sleep in SLEEP_FOR.finditer(command[body:end]))
    return asked, tries * each


def _until_tries(condition: str, body: str) -> tuple[str, int]:
    """What an `until` loop asks beside `|| [ $i -gt 25 ]`, and the most times it asks when
    `body` adds one to that `i`; `("", 0)` for a loop that counts no tries."""
    asked = condition.split("||")
    for part in asked:
        bound = TRIES_BOUND.fullmatch(part)
        if bound is None:
            continue
        i = bound["count"]
        if re.search(rf"\b{i}=\$\(\(\s*\$?{i}\s*\+\s*1\s*\)\)|\(\(\s*(?:\+\+{i}|{i}\+\+)", body):
            rest = "||".join(other for other in asked if other is not part)
            return rest.strip(), int(bound["tries"]) + (bound["test"] == "t")
    return "", 0


def _gives_up_after(condition: str, files: bool = False) -> int:
    """The seconds an `until` loop on `condition` can hold a call: past any limit where
    nothing ends it, or where it `_reads_noticed`."""
    bound = SECONDS_BOUND.search(condition)
    if bound is None or _reads_noticed(condition, files):
        return READ_ONCE_MAX + 1
    return int(bound["seconds"])


def _longest_bound(conditions: Iterable[str], files: bool) -> int:
    """The seconds `until` loops on the call's one clock can hold it: the longest's."""
    return max((_gives_up_after(condition, files) for condition in conditions), default=0)


def _slept_outside(sleep: re.Match[str], loops: list[tuple[int, int, int, str]]) -> int:
    """The seconds `sleep` adds to a call's `until` loops: none inside one, whose bound
    covers it, and past any limit inside another loop, which repeats it."""
    around = [kind for _, body, end, kind in loops if body <= sleep.start() < end]
    if "until" in around:
        return 0
    return READ_ONCE_MAX + 1 if around else int(sleep[1])


def driven_pauses(command: str) -> str | None:
    """The steps `command` drives a program through with a pause between them, or None
    when it is not that shape -- see `STEP`.

    Every sleep stands outside a loop, they add up to at most `READ_ONCE_MAX`, and some
    program is run on both sides of each, for something else: the same steps after a
    pause as before it are one check asked again.
    """
    sleeps = list(SLEEP_FOR.finditer(command))
    if not sleeps or sum(int(sleep[1]) for sleep in sleeps) > READ_ONCE_MAX:
        return None
    if any(body <= s.start() < end for _, body, end, _ in _loops(command) for s in sleeps):
        return None
    legs: list[dict[str, list[str]]] = [{}]
    # Split on the masked text, whose offsets are `command`'s: a `;` in a quoted argument
    # ends no step, and the argument is still what tells two steps apart.
    for part in STEP_SPAN.finditer(_masked(command)):
        if PAUSE.match(part[0]):
            legs.append({})
        elif (step := STEP.match(part[0])) and not NOT_DRIVEN.match(step["program"]):
            text = command[part.start() + step.start("program") : part.end()]
            program = text[: len(step["program"])]
            legs[-1].setdefault(program, []).append(text.strip())
    if len(legs) != len(sleeps) + 1:
        return None  # a sleep inside an argument, a pipe or a subshell
    for before, after in itertools.pairwise(legs):
        if not any(after.get(program, steps) != steps for program, steps in before.items()):
            return None
    return repr(legs)


def sampled_rate(command: str) -> str | None:
    """The counters `command` reads on both sides of each of its sleeps, or None when it is
    not that shape -- see `COUNTER`. What it hands another shell in quotes, sleep and all,
    is read as its own statements; the sleeps add up to at most `READ_ONCE_MAX`."""
    command = QUOTED_RUN.sub(lambda m: f";{m[0][1:-1]};" if "sleep" in m[0] else m[0], command)
    sleeps = SLEEP_FOR.findall(command)
    if not sleeps or sum(map(int, sleeps)) > READ_ONCE_MAX or _loops(command):
        return None
    read = _read_around_pauses(statements(command))
    return "; ".join(read) if len(read) == len(sleeps) else None


def _read_around_pauses(steps: list[str]) -> list[str]:
    """The `COUNTER` reading before each pause of `steps` that the step after it repeats,
    steps that ask nothing aside."""
    steps = [re.sub(r"\s*\|\s*", " | ", step) for step in steps if not ASKS_NOTHING.match(step)]
    return [
        before
        for before, pause, after in zip(steps, steps[1:], steps[2:], strict=False)
        if PAUSE.match(pause) and before == after and COUNTER.search(before)
    ]


def _masked(command: str) -> str:
    """`command` with its quoted text blanked, length kept."""
    return QUOTED_RUN.sub(lambda m: m[0][0] + "_" * (len(m[0]) - 2) + m[0][-1], command)


def _loops(command: str) -> list[tuple[int, int, int, str]]:
    """Each shell loop in `command` as `(start, body, end, keyword)`, nested ones included.

    Quoted text is blanked first, length kept, so a `do` in a query or a message is not
    the shell's and the offsets still index `command`.
    """
    masked = _masked(command)
    opened: list[tuple[int, int, str]] = []
    loops: list[tuple[int, int, int, str]] = []
    for found in SHELL_KEYWORD.finditer(masked):
        word = found[0]
        before = masked[max(0, found.start() - 8) : found.start()].rstrip(" \t")
        if before and not KEYWORD_POSITION.search(before):
            continue  # `echo waiting for it` opens no loop
        if word in {"for", "while", "until"}:
            opened.append((found.start(), -1, word))
        elif word == "do" and opened and opened[-1][1] < 0:
            start, _, kind = opened.pop()
            opened.append((start, found.end(), kind))
        elif word == "done" and opened and opened[-1][1] >= 0:
            start, body, kind = opened.pop()
            loops.append((start, body, found.start(), kind))
    return loops


def _distinct_runs(header: str, body: str) -> bool:
    """`for VAR in WORDS; do BODY` runs different work each pass: WORDS are two or more
    literal items, not a counter's numbers, and BODY uses VAR. A port or a PR number names
    a thing, and no session counts its tries by hand from `COUNTS_BELOW` (bf233b75)."""
    head = FOR_HEADER.match(header)
    if head is None or GENERATED_WORDS.search(head["words"]):
        return False
    try:
        items = shlex.split(head["words"])
    except ValueError:
        return False
    if len(set(items)) < 2 or all(item.isdecimal() and int(item) < COUNTS_BELOW for item in items):
        return False
    return re.search(rf"\$\{{?{head['var']}\b", body) is not None


def paced(command: str) -> bool:
    """Every poll-shaped wait in `command` paces distinct runs -- see `SHELL_KEYWORD`."""
    loops = _loops(command)
    waits = list(dict(COMMAND_PATTERNS)["poll"].finditer(command))
    for found in waits:
        at = found.start() + found[0].find("sleep")
        if not found[0].lstrip(";&| \t\n").startswith("sleep"):
            return False  # an until-loop
        enclosing = [loop for loop in loops if loop[1] <= at < loop[2]]
        if not enclosing:
            return False
        start, body, end, kind = max(enclosing)
        if kind != "for" or not _distinct_runs(command[start : body - 2], command[body:end]):
            return False
    return bool(waits)


def _quoted(text: str, at: int) -> bool:
    """The match at `at` sits inside a string its line opened: a regex's source, a diff
    of the rule's prose, pytest echoing an assertion's operands. That quotes an error
    rather than having one -- seven groups in the first supervised rehearsal."""
    raw = text[text.rfind("\n", 0, at) + 1 : at]
    line = ESCAPED.sub("", raw)
    return (
        any(line.count(mark) % 2 for mark in QUOTE_MARKS)
        or bool(ASSERTION.search(line))
        or bool(ESCAPED_NEWLINE.search(raw))
        or bool(REPORT_ROW.match(raw))
    )


def _result_class(text: str, command: str = "") -> tuple[str, str]:
    """The class and snippet a failed call's output files under; `("", "")` for none."""
    text = ANSI.sub("", text)
    probe = bool(PATH_CONVERSION_PROBE.search(command))
    probed = probed_modules(command)
    projectless = bool(UV_OUTSIDE_PROJECT.search(text))
    for cls, pattern in RESULT_PATTERNS:
        for found in pattern.finditer(text):
            if (
                _quoted(text, found.start())
                or (probe and REWRITTEN_REV.match(found.group()))
                or _answers_probe(text, found.start(), probed)
                or _scratch_venv_said(text, found.start())
                or (projectless and MISSING_MODULE_MATCH.match(found.group()))
            ):
                continue
            missing = _missing_command(text, found) or _cmd_missing(text, found)
            if not_owed(missing, command):
                continue
            if missing:
                return cls, f"{missing}: command not found"
            return cls, normalize(text[found.start() : found.start() + SNIPPET])
    return "", ""


def _missing_command(text: str, found: re.Match[str]) -> str:
    """The command a shell's "command not found" at `found` names, or "" for none."""
    if found.group().lower() != "command not found":
        return ""
    named = SHELL_MISSING.search(text[text.rfind("\n", 0, found.start()) + 1 : found.end() + 1])
    return named.group(1) if named else ""


# cmd.exe's spelling of a missing command: `'wmic' is not recognized as an internal ...`.
CMD_MISSING = re.compile(r"'([^'\n]+)' $")
CMD_WORDS = "is not recognized as an internal or external command"


def _cmd_missing(text: str, found: re.Match[str]) -> str:
    """The command cmd.exe's "is not recognized" at `found` names, or "" for none.

    It tells a host probe from a toolchain gap: `wmic` gone from a Windows 11 laptop,
    asked over `ssh` by a session surveying it, was filed as an environment defect
    (fc17e901) because only the Bash spelling was read for its name. And it names the
    tool in the detail: without it every tool cmd.exe ever missed was one group, so a new
    gap read as the last one's fix failing, four times over (885c2b14)."""
    if not found.group().lower().startswith("is not recognized"):
        return ""
    named = CMD_MISSING.search(text[text.rfind("\n", 0, found.start()) + 1 : found.start()])
    return named.group(1) if named else ""


def not_owed(named: str, command: str) -> bool:
    """A missing `named` that no tree is owed: the shell's own builtin, a host probe, a
    cmdlet, its alias or a `$variable` sent to the wrong shell, a regex split at its `|`,
    a lookup's answer, or another PC's (`asked_of_a_pc`). `ssh pc '$p = ...; & $p x.py'`
    met cmd.exe, which called `$p` a missing program (93a18199)."""
    return bool(
        named.startswith("$")
        or named in SHELL_OWN
        or named in HOST_PROBES
        or named.lower() in POWERSHELL_ALIASES
        or POWERSHELL_CMDLET.fullmatch(named)
        or split_alternative(named, command)
        or split_path(named, command)
        or looked_up(named, command)
        or asked_of_a_pc(named, command)
    )


def split_path(named: str, command: str) -> bool:
    """`named` is a path `command` carries with a space after it: a quoted path that lost
    its quotes on the way to cmd.exe, which ran the part before the space as a program.

    `ssh pc "... if exist \\"C:\\Users\\a\\Documents\\RustDesk password.txt\\" ..."` met
    cmd.exe as `'C:\\Users\\a\\Documents\\RustDesk' is not recognized` and was filed as an
    environment gap (3a0858a7). A program's path ends in its extension, so a path run
    whole that is not there, arguments and all, is still filed."""
    last = re.split(r"[\\/]", named)[-1]
    if last == named or "." in last:
        return False
    return bool(re.search(re.escape(named) + r" \w", command))


def split_alternative(tool: str, command: str) -> bool:
    """`command` spells `tool` as an unspaced alternative, `docker|vmmem`, inside quotes:
    a regex another shell split at its `|` and then ran the half as a program.

    `ssh laptop 'powershell -Command "... -match \\"docker|vmmem|wsl\\" ..."'` reached the
    laptop's cmd.exe, which piped into `vmmem` and said it was not recognized; filed as an
    environment gap (5b28b628) after `wmic` (fc17e901) and the cmdlet shape (73b98043)
    had been exempted. A shell pipe a session meant has the name at a command position of
    its own shell, unquoted, so a real gap is still filed."""
    alternative = re.compile(rf"\w\|{re.escape(tool)}(?![\w.+-])")
    return any(alternative.search(quoted.group()) for quoted in QUOTED_ARGUMENT.finditer(command))


def looked_up(tool: str, command: str) -> bool:
    """`command` looks `tool` up by name and runs it for nothing but `SELF_REPORT`."""
    shown = command_position(command)
    if not any(tool in found["names"].split() for found in TOOL_LOOKUP.finditer(shown)):
        return False
    return all(SELF_REPORT.fullmatch(first) for first in _first_words(tool, shown))


def _first_words(tool: str, shown: str) -> list[str]:
    """The first argument, "" for none, of each run of `tool` in `shown`, which is a
    `command_position`."""
    runs = re.finditer(
        r"(?:^|[;&|(]|\b(?:then|do|else)\b)\s*"
        + re.escape(tool)
        + r"(?![\w.+-])(?:[ \t]+(?P<first>[^\s;&|)]+))?",
        shown,
        re.M,
    )
    return [run["first"] or "" for run in runs]


def asked_of_a_pc(tool: str, command: str) -> bool:
    """`command` runs `tool` only on another PC, over `ssh`, and there only for
    `SELF_REPORT`: which version has that PC got, answered by its having none.

    A checker judging whether every PC's runtimes are current sent one `ssh pc "docker ps
    ... & node --version & ... & dotnet --list-runtimes"`, and the PC with no .NET was
    filed as an environment gap (e0cd10bd). No tree here is owed another PC's tool. One
    run there for its work, or run here as well, is still filed."""
    shown = command_position(command)
    if _first_words(tool, shown):
        return False
    asked: list[str] = []
    for sent in SSH_SENT.finditer(shown):
        there = command[sent.start("sent") + 1 : sent.end("sent") - 1].replace('\\"', '"')
        asked += _first_words(tool, command_position(there))
    return bool(asked) and all(SELF_REPORT.fullmatch(first) for first in asked)


# `python -m <module>` and the first word handed to it.
PYTHON_M = re.compile(
    r"\S*python\S*"
    + INTERPRETER_FLAGS
    + r"\s+-m\s+(?P<module>[\w.]+)(?:[ \t]+(?P<first>[^\s;&|)]+))?"
)


def version_probes(command: str) -> frozenset[str]:
    """The modules `command` runs with `python -m` for nothing but `SELF_REPORT`.

    `.venv/Scripts/python -m pip --version` asks whether that venv has pip, and one uv
    built has none: filed as an environment gap (cb948ea8), it was the answer."""
    asked: dict[str, bool] = {}
    for run in PYTHON_M.finditer(command):
        module = run["module"].split(".")[0]
        asked[module] = asked.get(module, True) and bool(SELF_REPORT.fullmatch(run["first"] or ""))
    return frozenset(module for module, only in asked.items() if only)


def dictated(command: str, request: str) -> bool:
    """`request` spells `command` out whole: the person's own words, not the session's
    choice. A one-word command is a word of English as often as a command, so it is not."""
    command = command.strip()
    return len(command.split()) > 1 and command in request


def probed_modules(command: str) -> frozenset[str]:
    """The top-level modules `command` only asks an interpreter about: each imported by a
    program of nothing but imports, or run for its version (`version_probes`)."""
    names: set[str] = set(version_probes(command))
    for found in PYTHON_C.finditer(command):
        statements = [part for part in re.split(r"[;\n]", found["program"]) if part.strip()]
        matched = [hit for part in statements if (hit := IMPORT_STATEMENT.match(part))]
        if not statements or len(matched) < len(statements):
            continue
        for statement in matched:
            listed = statement["names"] or statement["source"]
            names.update(name.split()[0].split(".")[0] for name in listed.split(","))
    return frozenset(names)


def _answers_probe(text: str, start: int, probed: frozenset[str]) -> bool:
    """The missing module reported on `text`'s line from `start` is one `probed` asked for."""
    if not probed:
        return False
    end = text.find("\n", start)
    named = MISSING_MODULE_NAMED.search(text[start : end if end >= 0 else None])
    return named is not None and named.group(1).split(".")[0] in probed


# What `python -m` puts before "No module named x": the interpreter saying it, by its path.
VENV_SPEAKER = re.compile(
    r"(?P<home>\S.*)[\\/]\.venv[\\/](?:Scripts|bin)[\\/]python[\w.]*: $", re.I
)


def _scratch_venv_said(text: str, start: int) -> bool:
    """The complaint at `start` comes from the `.venv` of a scratch directory, by the path
    on its own line: a clone a session made to try something, which nothing provisions.

    The command cannot say so. 7c7426be is a devkit fixer reading a background task's
    output file with `cat`; the task had started photolab's album in a clone under the
    job's `tmp/`, where `uv run` built an empty `.venv`. No session's own tree is scratch:
    `session_findings` reads only those under the workspace root."""
    speaker = VENV_SPEAKER.match(text[text.rfind("\n", 0, start) + 1 : start])
    return speaker is not None and bool(SCRATCH_DIR.search(speaker["home"]))


def _complaint(event: Event, spoken_before: int) -> str:
    """What the user objected to, or "" -- never the opening message, which is the task."""
    if spoken_before == 0 or event.text.lstrip().startswith("<"):
        return ""
    return _snippet(event.text, FRUSTRATION) if FRUSTRATION.search(event.text) else ""


def git_reads_only(command: str) -> bool:
    """Every statement in `command` is git printing the repository's text, beside any that
    print nothing at all: a `cd` into the tree first is still only git talking (72e04231)."""
    statements = [part.split("|", 1)[0].split() for part in STATEMENT.split(command)]
    statements = [words for words in statements if words and words[0] not in SILENT]
    return bool(statements) and all(
        words[0] == "git"
        and next((w for w in words[1:] if not w.startswith("-")), "") in GIT_READERS
        for words in statements
    )


def prints_source(command: str) -> bool:
    """Some statement of `command` prints a file or the repository's text."""
    return any(
        READS_FILE.match(part) or git_reads_only(part)
        for part in statements(command_position(command))
    )


def environment_text(command: str, text: str) -> str:
    """The part of a call's output that can report the environment: git's diagnostics
    alone when git only printed the repository's own text, and the lines a program says
    for itself when a git that runs a hook shares the call with a read of a file."""
    if git_reads_only(command):
        return "\n".join(GIT_DIAGNOSTIC.findall(text))
    hooked = HOOKED_GIT.search(_masked(command_position(command)))
    if (
        hooked
        and prints_source(command)
        and not (runs_tests(command) or TASK_OUTPUT.search(command))
    ):
        return "\n".join(SPOKEN.findall(text))
    return text


def passed_text(command: str, text: str) -> str:
    """The part of the output of a call that exited 0 that can still report the
    environment: all of it beside a test run, a background task's output or a git that runs
    a hook, git's diagnostics alone beside any other git.

    The rest is some other program's, and it succeeded: a script comparing this detector's
    own rows beside a `git archive` had each row it printed filed again (09c057c4, and
    baee4081 before it, which exempted only `report_line`'s spelling of a row)."""
    shown = command_position(command)
    if not SEES_ENVIRONMENT.search(shown):
        return ""
    hooked = HOOKED_GIT.search(_masked(shown))
    if hooked or runs_tests(command) or TASK_OUTPUT.search(command):
        return environment_text(command, text)
    return "\n".join(GIT_DIAGNOSTIC.findall(text))


def _when(stamp: str) -> _dt.datetime | None:
    """A record's ISO `timestamp`, `Z` and all; None for none or one unreadable."""
    try:
        return _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None
    except ValueError:
        return None


@dataclass
class _Jobs:
    """The jobs a session backgrounded, and each wait on one it was excused until that
    job's notice says whether it was only the job's end that was waited for."""

    # call id of each job it has no notice of -> the files that job writes
    running: dict[str, set[str]] = field(default_factory=dict)
    looks: dict[str, Event] = field(default_factory=dict)  # the one look at each (`peeks_at`)
    awaited: list[tuple[str, Event]] = field(default_factory=list)  # (job, `awaits_line` call)
    returned: dict[str, str] = field(default_factory=dict)  # call id -> when it came back

    def peeked(self, event: Event) -> bool:
        """`event` is the first look at a running job's own output, held to be judged."""
        for job, files in self.running.items():
            if job not in self.looks and peeks_at(event.command, files):
                self.looks[job] = event
                return True
        return False

    def awaits_line(self, event: Event, asked: set[str]) -> bool:
        """`event` is a `ready_wait` on a file while a job is running, on a question not in
        `asked`, which it joins. The job is the one whose output the wait reads, else the
        newest, since a server may keep a log of its own (87fb94fa)."""
        read = ready_wait(event.command, files=True) if self.running else None
        if read is None or read in asked:
            return False
        named = [job for job, files in self.running.items() if _names_one(read, files)]
        asked.add(read)
        self.awaited.append(((named or list(self.running))[-1], event))
        return True

    def forget(self, call_id: str) -> None:
        """Judge the wait `call_id` by no notice: it was refused, or too short to matter."""
        self.looks = {job: look for job, look in self.looks.items() if look.call_id != call_id}
        self.awaited = [(job, look) for job, look in self.awaited if look.call_id != call_id]

    def ended(self, job: str, at: str) -> list[Event]:
        """Each wait on `job`, whose notice came at `at`, that only waited for its end."""
        self.running.pop(job, None)
        held = [look for of, look in self.awaited if of == job]
        self.awaited = [(of, look) for of, look in self.awaited if of != job]
        if job in self.looks:
            held.append(self.looks.pop(job))
        return [look for look in held if waited_out(look, at, self.returned.get(look.call_id, ""))]


@dataclass
class _Session:
    """What `detect` accumulates over one session's events."""

    found: dict[tuple[str, str], Event] = field(default_factory=dict)
    calls: dict[str, str] = field(default_factory=dict)
    failures: dict[str, list[Event]] = field(default_factory=dict)
    spoken: int = 0
    dispatched: bool = False  # the fix pass sent it, so nobody is there to answer
    checker: bool = False  # `acceptance.py` sent it, and reads its ending back itself
    prompt: str = ""  # its first user message: what the session was asked to do
    request: str = ""  # its latest user message: what this turn was asked to do
    # Commands run since the last edit, by what runs before any pipe: the same run again
    # with only its `| tail` changed read nothing new -- five times in one session.
    unchanged: dict[str, int] = field(default_factory=dict)
    last_said: Event | None = None  # the agent's latest text: how the session ended
    # line -> every class noted there: what `outdated` re-judges a filed row by, since
    # `found` keeps only each class's first event.
    at: dict[int, set[str]] = field(default_factory=dict)
    # After a suite-wide change (`changes_the_suite`, `reports_suite_change`), or from the
    # start of a `RUNTIME_MOVE`, the suite roots run whole since; None while there is none.
    checked: set[str] | None = None
    moving: bool = False  # sent on a `RUNTIME_MOVE` whose first edit is still to come
    # call id -> the roots its whole runs added to `checked`, handed back if it never ran
    # them: its result says so, or, for one it backgrounded, the notice that it was killed.
    claimed: dict[str, set[str]] = field(default_factory=dict)
    suite_asked: bool = False  # it invoked a `WHOLE_SUITE_SKILLS` skill
    targeted_runner: bool = False  # its `RUNNER` runs the tests for what changed, bare
    # (line, `declared_text`) of each call that declared dependencies.
    declared: list[tuple[int, str]] = field(default_factory=list)
    # (what, call id) of a `user-rejected` row the person has not spoken since: `user`
    # retracts it when their next words take the rejection back (`RESUMED`).
    rejected: tuple[str, str] | None = None
    # call ids of its `AskUserQuestion` calls: a person dismissing a question answered it,
    # and refused nothing, though Claude Code writes the same text as for a refusal.
    asked: set[str] = field(default_factory=set)
    started: dict[str, str] = field(default_factory=dict)  # call id -> when it was made
    settled: bool = False  # it spent the one `SETTLE` a session is excused
    read_once: set[str] = field(default_factory=set)  # each `settle_read` it was excused
    serving: bool = False  # it left a container running (`STARTS_SERVICE`)
    starved: bool = False  # Claude Code killed a background task of it for memory
    queued: bool = False  # it wrote a task into `QUEUE_DIR`, which is what a to-do owes
    # task ids `MOVED_TO_BACKGROUND` or `BACKGROUNDED` named: its own calls' output files
    moved: set[str] = field(default_factory=set)
    jobs: _Jobs = field(default_factory=_Jobs)  # what it backgrounded, and its waits on it

    def note(self, cls: str, what: str, event: Event) -> None:
        """Keep the first event of each `(cls, what)`; an empty `what` is no finding."""
        if cls and what:
            self.found.setdefault((cls, what), event)
            self.at.setdefault(event.line, set()).add(cls)

    def retract(self, cls: str, what: str, call_id: str) -> None:
        """Drop `(cls, what)` when the call `call_id` is the event it was noted for."""
        noted = self.found.get((cls, what))
        if noted is not None and noted.call_id == call_id:
            del self.found[(cls, what)]
            self.at.get(noted.line, set()).discard(cls)

    def _jobs_ended(self, event: Event) -> None:
        """Settle each backgrounded job a task notice says is over."""
        for job in JOB_ENDED.findall(event.text):
            if self.checked is not None and STARVED.search(event.text):
                # Killed for memory, it tested nothing whole: its rerun is the one owed.
                self.checked -= self.claimed.get(job, set())
            for look in self.jobs.ended(job, event.at):
                self.note("poll", COMMAND_DETAIL["poll"], look)

    def user(self, event: Event) -> None:
        if STARVED.search(event.text):
            self.starved = True
        if event.text.lstrip().startswith("<task-notification>"):
            self._jobs_ended(event)
        if self.rejected and not event.text.lstrip().startswith(INTERRUPTED):
            if RESUMED.search(event.text):
                self.retract("user-rejected", *self.rejected)
            self.rejected = None
        if self.spoken == 0:
            self.dispatched = any(mark in event.text for mark in DISPATCHED_MARKS)
            self.checker = event.text.lstrip().startswith(CHECKER_MARK)
            self.prompt = event.text
            if self.dispatched and RUNTIME_MOVE in event.text:
                self.checked, self.moving = set(), True
        self.request = event.text
        if any(name in WHOLE_SUITE_SKILLS for name in INVOKED_SKILL.findall(event.text)):
            self.suite_asked = True
        self.note("user-frustration", _complaint(event, self.spoken), event)
        self.spoken += 1

    def call(self, event: Event) -> None:
        self.calls[event.call_id] = event.command
        self.started[event.call_id] = event.at
        if event.background:
            self.jobs.running[event.call_id] = written_files(event.command)
        if event.tool != "AskUserQuestion":
            self.last_said = None  # it went on working: that text was not how it ended
        if QUEUE_DIR in f"{event.path} {event.command}":
            self.queued = True
        self._note_suite_change(event)
        if said := declared_text(event):
            self.declared.append((event.line, said))
        self.serving = self.serving or bool(STARTS_SERVICE.search(event.command))
        self._note_command(event)
        if self.checked is not None:
            # The next whole run is the habit, once this one has run (`_unclaim`).
            claimed = set(whole_runs(event.command, self.targeted_runner)) - self.checked
            self.checked |= claimed
            self.claimed[event.call_id] = claimed
        if event.tool == "AskUserQuestion":
            self.asked.add(event.call_id)
        if event.tool == "AskUserQuestion" and self.dispatched:
            self.note(
                "asked-user", "a dispatched session asked a question nobody would answer", event
            )
        if event.tool in EDIT_TOOLS or ENVIRONMENT_CHANGE.search(event.command):
            self.unchanged.clear()
        elif runs_tests(event.command):
            # Only a test run: reading `git status` thrice between edits is not waste.
            self._rerun(event)

    def _note_suite_change(self, event: Event) -> None:
        """Give every suite root its one whole run back where `event` changes what each
        test reads, or is a `RUNTIME_MOVE`'s first edit since its baseline."""
        moved = self.moving and bool(self.checked) and edits_the_tree(event)
        if moved or changes_the_suite(event):
            self.checked = set()
        self.moving = self.moving and not moved

    def _note_command(self, event: Event) -> None:
        """What the call's command is friction as, less what this session was excused."""
        checked = frozenset(self.checked) if self.checked is not None else None
        for cls, what in _command_classes(event.command, checked, self.targeted_runner):
            if cls == "full-suite" and (self.suite_asked or scratch_suite(event.command)):
                continue
            if cls == "poll" and self._excused_wait(event):
                continue
            if cls == "hand-provision" and self.dispatched:
                continue  # `.claude/fixer.md` tells a fixer to provision its tree
            self.note(cls, what, event)

    def _excused_wait(self, event: Event) -> bool:
        """A poll-shaped call that holds no turn for nothing. A `Monitor` until-loop is the
        wait Claude Code's `SLEEP_GUARD` prescribes, and a backgrounded one is a single
        call and its completion notice -- the shape the engineering rule asks a long wait
        to take, not a loop of turns."""
        if event.tool in WAIT_TOOLS or event.background or paced(event.command):
            return True
        if self.starved:  # the backgrounded shape is the one Claude Code just killed
            return True
        if (asked := event.command.strip()) and asked in self.prompt:
            # a9510eb3: a test of agent-terminal had a subagent "Run sleep 25 with the Bash
            # tool (foreground)". A wait the prompt names verbatim is the task, not a habit.
            return True
        if event.sidechain and any(task in event.command for task in self.moved):
            return True
        if self.jobs.peeked(event) or self._first_ask(event.command):
            return True
        return self.jobs.awaits_line(event, self.read_once)

    def _first_ask(self, command: str) -> bool:
        """The one wait a session is excused per thing it asks after: a `SETTLE`, a
        `settle_read`, a `sampled_rate`, or a `ready_wait` or `driven_pauses` on what it
        started. The same one again is a poll."""
        read = settle_read(command) or sampled_rate(command)
        if read is None and self.moved:
            read = ready_wait(command) or driven_pauses(command)
        elif read is None and (self.serving or STARTS_HERE.search(_masked(command))):
            read = ready_wait(command)
        if not self.settled and settles(command):
            self.settled = True
            self.read_once.add(read or "")
            return True
        if read is not None and read not in self.read_once:
            self.read_once.add(read)
            return True
        return False

    def say(self, event: Event) -> None:
        self.last_said = event

    def _brief_wait(self, result: Event) -> None:
        """Retract the `poll` of a call whose result came back inside `POLL_FLOOR`."""
        self.jobs.returned[result.call_id] = result.at
        began, ended = _when(self.started.get(result.call_id, "")), _when(result.at)
        if began and ended and ended - began < POLL_FLOOR:
            self.retract("poll", COMMAND_DETAIL["poll"], result.call_id)
            self.jobs.forget(result.call_id)

    def settle(self) -> None:
        """Retract each `environment` row whose missing module a later call declared."""
        for (cls, what), event in list(self.found.items()):
            named = MISSING_MODULE.search(what) if cls == "environment" else None
            if named and any(
                line > event.line and declares(named.group(1), text) for line, text in self.declared
            ):
                self.retract(cls, what, event.call_id)

    def ending(self) -> None:
        """Judge the last thing the agent said, once the session's events are read."""
        said = self.last_said
        if said and said.sidechain:
            return  # a subagent's answer, read by the session that asked and by no person
        if self.dispatched and said and HANDED_BACK.search(own_words(said.text)):
            self.note("handed-back", "a dispatched session ended on a decision for nobody", said)
        owed = said and not self.queued and not self.dispatched and not self.checker
        if said and owed and (job := left_to_do(said.text)):
            # The job leads the detail, so two sessions' jobs are two groups: the ledger
            # files one open row per detail, and the second job would go unfiled.
            self.note(LEFT_TO_DO_CLASS, normalize(job)[:SNIPPET], said)

    def _rerun(self, event: Event) -> None:
        # The whole run, not `SNIPPET` of it: a long `cd` into the tree filled the cut, and
        # three different runs behind it were filed as one run three times.
        key = same_command(event.command.split("|", 1)[0])
        self.unchanged[key] = self.unchanged.get(key, 0) + 1
        if self.unchanged[key] == REPEATS:
            self.note(
                "rerun-unchanged", "a session re-ran the same tests with no edit between", event
            )

    def _unclaim(self, event: Event) -> None:
        """Hand back the roots a whole run claimed when pytest says it ran nothing."""
        claimed = self.claimed.get(event.call_id, set())
        if self.checked is not None and (
            RAN_NOTHING.search(event.text) or NEVER_RAN.match(event.text)
        ):
            self.checked -= claimed

    def succeeded(self, event: Event) -> None:
        """A call that exited 0 still failed if it was a test run or a git call reporting
        a missing environment: `| tail` hides pytest's exit code."""
        command = self.calls.get(event.call_id, "")
        self.moved.update(MOVED_TO_BACKGROUND.findall(event.text))
        self.moved.update(BACKGROUNDED.findall(event.text))
        writes = self.jobs.running.get(event.call_id)
        if writes is not None:  # Claude Code's own file for the job's output
            writes.update(f"{t}.output" for t in BACKGROUNDED.findall(event.text))
        self._brief_wait(event)
        self._unclaim(event)
        # Once: the same dirty lock in every later `git status` is no new change.
        if self.checked is None and reports_suite_change(command, event.text):
            self.checked = set()
        if READS_HARNESS_TEXT.search(command):
            return
        cls, what = _result_class(passed_text(command, event.text), command)
        if cls == "environment":
            self.note(cls, what, replace(event, command=command))

    def _no_refusal(self, event: Event) -> bool:
        """A call Claude Code reports as rejected that nobody turned down as wrong."""
        return (
            event.stopped  # an Esc while it ran, to speak (6f679a23)
            or event.call_id in self.asked  # a question dismissed is answered (6583d65f)
            or dictated(event.command, self.request)  # their own words, refused (f3ead265)
        )

    def failed(self, event: Event) -> None:
        """A failed call only: a file that merely quotes an error is not one."""
        command = self.calls.get(event.call_id, "")
        event = replace(event, command=command)
        self._brief_wait(event)
        self._unclaim(event)
        if NEVER_RAN.match(event.text):
            self.jobs.forget(event.call_id)
            for cls, what in COMMAND_DETAIL.items():
                self.retract(cls, what, event.call_id)
        if SLEEP_GUARD.search(event.text):
            return
        if not READS_HARNESS_TEXT.search(command):
            cls, what = _result_class(event.text, command)
            if cls == "environment":
                cls, what = _result_class(environment_text(command, event.text), command)
            if cls == "user-rejected" and self._no_refusal(event):
                what = ""
            self.note(cls, what, event)
            if cls == "user-rejected" and what:
                self.rejected = (what, event.call_id)
        # A test run failing again is the work of fixing it, not a wasted retry.
        if command and not runs_tests(command):
            self.failures.setdefault(same_command(command), []).append(event)


def _read(events: Iterable[Event], targeted_runner: bool = False) -> _Session:
    """Every event through the per-event detectors, in order."""
    session = _Session(targeted_runner=targeted_runner)
    handlers = {"user": session.user, "call": session.call, "say": session.say}
    for event in events:
        if event.kind == "result":
            (session.failed if event.error else session.succeeded)(event)
        elif event.kind in handlers:
            handlers[event.kind](event)
    session.settle()
    return session


def detect(events: Iterable[Event], targeted_runner: bool = False) -> list[tuple[str, str, Event]]:
    """`(class, what, event)` for every friction in one session's events, each once.
    `targeted_runner`: the session's `RUNNER` runs the tests for what changed, bare."""
    session = _read(events, targeted_runner)
    for runs in session.failures.values():
        if len(runs) >= REPEATS:
            what = normalize(runs[-1].command)[:SNIPPET]
            session.note("repeat-failure", f"x{len(runs)} {what}", runs[-1])
    session.ending()
    return [(cls, what, event) for (cls, what), event in session.found.items()]


# --- the harvest --------------------------------------------------------------------------


# The classes the corrected session's own shipped branch settles (`Finding.settles_with`).
SETTLED_BY_THE_SESSION = frozenset({"user-frustration"})
DEFAULT_BRANCHES = frozenset({"main", "master"})
# The vendored rule that takes the suite off a session. A project without it -- one held
# back from adoption (`devkit.onHold`), or never adopted -- asked for no
# targeted run, so a whole one there is no friction: 0a4b17f3 was a data-lake session
# whose CLAUDE.md names `run-tests.py` as "the suite", filed as if it had been told not to.
SCOPE_RULE = ".claude/rules/session-scope.md"
# The spelling sessions type, as the rule has named it since 6134af6. A copy without it said
# only "the whole test suite", which is what retired this class twice, so a tree on such a
# copy was never told and the fix is the pull it owes: 8d219c5f read RECURRED off a
# social-scraper tree on v0.11.46, which predates the spelling. Held to devkit's own rule
# by `tests/test_session_friction.py`, whitespace aside.
WHOLE_RUN_NAMED = "`pytest tests`, or any run naming no test file"


def asks_for_targeted_runs(cwd: str, workspace_root: Path, project: str) -> bool:
    """The session's tree carries `SCOPE_RULE` naming `WHOLE_RUN_NAMED`; its project's
    checkout decides once the tree is gone. Neither there to read: it may well have, so
    the finding stands."""
    for root in (Path(cwd), workspace_root / project):
        if root.is_dir():
            try:
                rule = (root / SCOPE_RULE).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return False
            return WHOLE_RUN_NAMED in " ".join(rule.split())
    return True


# How a test file is spelled, and how many a project is generated with: `tests/test_smoke.py`.
# The vendored tier's are not the project's suite, and no run of its own reads them.
TEST_FILE = re.compile(r"(?:^|/)(?:test_[^/]*|[^/]*_test)\.py$")
VENDORED_TESTS = "scripts/hooks/tests/"
GENERATED_TEST_FILES = 1


def suite_is_this_change(cwd: str, runner=sweep.run_windowless) -> bool:
    """`cwd`'s HEAD holds no more of a suite than a project is generated with, so whatever
    a whole run reads is the session's own unshipped work, and naming each file would
    have run the same tests: 435e2137, an agent-terminal session running the 16 test files
    it had written over a generated commit. Git unable to say: the finding stands."""
    try:
        done = runner(
            ["git", "-C", cwd, "ls-tree", "-r", "--name-only", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode != 0:
        return False
    tracked = (path for path in (done.stdout or "").splitlines() if TEST_FILE.search(path))
    return sum(not path.startswith(VENDORED_TESTS) for path in tracked) <= GENERATED_TEST_FILES


# A tree whose copy of a rule predates an instruction was never told it, and the fix is the
# pull its project is held from, not a devkit change (45bd36c5, a `devkit.onHold` project).
ENGINEERING_RULE = ".claude/rules/engineering.md"


def _engineering_says(
    phrase: str, cwd: str, workspace_root: Path, project: str, files=(ENGINEERING_RULE,)
) -> bool:
    """The session's tree carries `phrase` in one of `files`; its project's checkout
    decides once the tree is gone. Neither there to read: it may well have, so the
    finding stands."""
    for root in (Path(cwd), workspace_root / project):
        if root.is_dir():
            return any(phrase in _text_of(root / name) for name in files)
    return True


def _text_of(path: Path) -> str:
    """The file's text, or "" when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def bans_hand_provisioning(cwd: str, workspace_root: Path, project: str) -> bool:
    """The session's `SCOPE_RULE` carried `HAND_PROVISION_BAN`, per `_engineering_says`: a
    project still on a copy from before tests came back told its sessions nothing."""
    return _engineering_says(HAND_PROVISION_BAN, cwd, workspace_root, project, (SCOPE_RULE,))


# The vendored rule's section on waiting. A session started at the workspace root loads
# no project's rules, so nobody told it how to wait and no project can fix that it was
# not: 507a7a04, a person's session at `C:\Users\alexa\vs-code` pacing a merge, was filed
# against a project named `vs-code`. A poll's cost is an instruction unheeded, and it is
# judged where the instruction was. Only the always-loaded rule
# counts: `FIXER_RULE` carries the gate's case, and a person's session never loads it,
# though every devkit tree holds it. 5b7313ea recurred 22 times on such a session
# polling a reboot, told nothing by what it loaded. A dispatched session is judged
# without this (`judged`), its prompt saying how to wait. `WAITING_RULE` is the heading
# engineering.md carried before it moved to `FIXER_RULE`, so an old copy still counts.
WAITING_RULE = "## Waiting: one backgrounded call, not a poll loop"
WAITING_CLAUSE = "**Wait on anything outside the session in one backgrounded call, never a loop.**"
FIXER_RULE = ".claude/fixer.md"


def asks_for_backgrounded_waits(cwd: str, workspace_root: Path, project: str) -> bool:
    """The session's always-loaded rule says how to wait, per `_engineering_says`."""
    return any(
        _engineering_says(phrase, cwd, workspace_root, project)
        for phrase in (WAITING_CLAUSE, WAITING_RULE)
    )


# "No module named 'x'" -- quoted, as Python names a module import failed on. Unquoted
# ("No module named pytest") is `python -m` missing the tool itself.
MISSING_MODULE = re.compile(r"No module named '([\w.]+)'")
# Either spelling, for the one question both answer: is this module here (`_answers_probe`)?
MISSING_MODULE_NAMED = re.compile(r"No module named '?([\w.]+)")
# Where a tree's own modules live: its root (a package), and devkit's script directories.
MODULE_HOMES = ("", "scripts", "scripts/hooks", "scripts/precommit", "tests")


def local_module(what: str, cwd: str) -> bool:
    """`what` reports a missing module the session's own tree holds: a test importing it
    before anything put its directory on the path, which is that code's defect. The
    `environment` class is for what the machine lacks (0929-8's `import fix_plan`)."""
    found = MISSING_MODULE.search(what)
    if not found or not cwd:
        return False
    name, root = found.group(1).split(".")[0], Path(cwd)
    return any(
        (root / home / f"{name}.py").is_file() or (root / home / name / "__init__.py").is_file()
        for home in MODULE_HOMES
    )


def outside_the_tree(found: list, cwd: str) -> list:
    """`detect`'s rows without an `environment` one `local_module` explains."""
    return [row for row in found if not (row[0] == "environment" and local_module(row[1], cwd))]


# A Python script named in a call: what `ad_hoc_program` asks the location of.
PYTHON_SCRIPT = re.compile(r"\S*python\S*\s+(?:-\S+\s+)*[\"']?(?P<script>[^\s\"';&|]+\.py)\b")
# The directory a call changes into, and a path that does not lean on it.
CD_INTO = re.compile(
    r"(?:^|[;&|]\s*)(?:cd|pushd|Set-Location|Push-Location)\s+(?:-(?:Literal)?Path\s+)?"
    r"[\"']?(?P<dir>[^\"';&|\n]+)",
    re.I | re.M,
)
ABSOLUTE_PATH = re.compile(r"^(?:[A-Za-z]:)?[\\/]|^[~$]")
# A quoted path bound to a variable, in either shell: `c="/tmp/x"`, `$c = 'C:\Temp\x'`.
QUOTED_BINDING = re.compile(
    r"(?:^|[;&|]\s*)\$?(?P<name>[A-Za-z_]\w*)\s*=\s*(?P<q>[\"'])(?P<value>[^\"'\n]*)(?P=q)",
    re.M,
)


def in_scratch(command: str) -> bool:
    """The last directory `command` changes into is a scratch one, by its name or through
    a variable it bound. To ask it of one statement, pass only what runs before that."""
    names = {found["name"]: found["value"] for found in QUOTED_BINDING.finditer(command)}
    steps = [found["dir"].strip() for found in CD_INTO.finditer(command)]
    return bool(steps) and bool(
        SCRATCH_DIR.search(
            EXPANSION.sub(lambda m: names.get(m["bare"] or m["braced"], m[0]), steps[-1])
        )
    )


def scratch_suite(command: str) -> bool:
    """Every test run in `command` runs in a scratch directory: a clone a session measures
    a project with, which no gate runs and which holds no change to target. A devkit
    review timing photolab's suite on a fresh tree was filed as the habit (78d19a1f)."""
    shown = held_expanded(command)
    runs = list(TEST_RUN.finditer(shown))
    return bool(runs) and all(in_scratch(shown[: run.start()]) for run in runs)


def ad_hoc_program(command: str) -> bool:
    """`command` runs a program the session wrote for itself: inline (`python -c`, any
    flags first), a script in a scratch directory, by its path or beside a `cd` there, or
    the suite of a scratch clone (`scratch_suite`, 5ba01dec)."""
    if PYTHON_C.search(command) or scratch_suite(command):
        return True
    beside = any(SCRATCH_DIR.search(found["dir"]) for found in CD_INTO.finditer(command))
    return any(
        SCRATCH_DIR.search(script) or (beside and not ABSOLUTE_PATH.match(script))
        for script in (found["script"] for found in PYTHON_SCRIPT.finditer(command))
    )


def imported_by_tree(name: str, roots: Iterable[Path], runner=sweep.run_windowless) -> bool:
    """A tracked Python file under the first of `roots` there imports top-level `name`.
    No root, or git unable to say: it may well, so True."""
    pattern = rf"^[[:space:]]*(import|from)[[:space:]]+{re.escape(name)}([[:space:].,]|$)"
    for root in roots:
        if not root.is_dir():
            continue
        try:
            done = runner(
                ["git", "-C", str(root), "grep", "-q", "-E", pattern, "--", "*.py"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return True
        return done.returncode != 1  # 0 found, 1 none; anything else is git failing
    return True


# A `.venv`'s interpreter named in a call, and the checkout before it ("" when relative).
VENV_INTERPRETER = re.compile(r"(?P<home>[^\s\"';&|]*?)\.venv[\\/](?:Scripts|bin)[\\/]python", re.I)
# `uv run` in command position: the `.venv` of the directory it runs in, by no path at all
# (69c7d774, a devkit fixer probing a scratch checkout of tvshell for pytest).
UV_RUN = re.compile(r"(?:^|[;&|]\s*)uv(?:\.exe)?\s+run\b", re.M)
# Git Bash's spelling of a drive: `/c/Users/...` is `C:/Users/...`.
BASH_DRIVE = re.compile(r"^/([a-z])(?=/|$)")


def _comparable(path: str | Path) -> str:
    """`path` spelled one way: forward slashes, no trailing one, a drive as `c:`, any case."""
    text = str(path).replace("\\", "/").rstrip("/").lower()
    return BASH_DRIVE.sub(r"\1:", text)


def interpreter_home(command: str) -> str:
    """The checkout whose `.venv` interpreter `command` runs, as an absolute path; "" when
    it runs none, or one relative to the session's own directory. A `uv run` is the
    `.venv` of the directory it runs in (`UV_RUN`), looked for outside quoted arguments,
    which are blanked in place so the match still says where in `command` it stands."""
    found = VENV_INTERPRETER.search(command)
    by_path = found is not None
    if not found:
        found = UV_RUN.search(QUOTED_ARGUMENT.sub(lambda m: " " * len(m[0]), command))
    if not found:
        return ""
    home = found["home"].strip("\"'").rstrip("\\/") if by_path else ""
    if home and ABSOLUTE_PATH.match(home):
        return home
    beside = [m["dir"].strip().strip("\"'") for m in CD_INTO.finditer(command[: found.start()])]
    if not beside or not ABSOLUTE_PATH.match(beside[-1]):
        return ""
    base = beside[-1].rstrip("\\/")
    return f"{base}/{home}" if home else base


def foreign_environment(command: str, roots: list[Path]) -> bool:
    """`command` runs the `.venv` of a checkout outside every one of `roots`: another
    project's environment, which nothing provisions for this session's tree."""
    home = interpreter_home(command)
    if not home or not roots:
        return False
    where = _comparable(home)
    return not any(
        where == (root := _comparable(path)) or where.startswith(f"{root}/") for path in roots
    )


def reached_past_the_tree(row: tuple[str, str, Event], roots: list[Path]) -> bool:
    """`row` is a package the session's own throwaway program imported that no code of its
    tree does: nothing the harness provisions was missing, so no change to it prevents
    this (e1aaca09, a roguelike session's `from PIL import Image` in its scratchpad).

    So is one its throwaway program ran under another checkout's `.venv`: 721497ef, a
    data-lake session reading R2 sizes with ibkr_trader's interpreter, whose static
    checkout carries no `archive` extra. The tree's own environment was never asked."""
    cls, what, event = row
    named = MISSING_MODULE.search(what)
    return (
        cls == "environment"
        and named is not None
        and ad_hoc_program(event.command)
        and (
            foreign_environment(event.command, roots)
            or not imported_by_tree(named.group(1).split(".")[0], roots)
        )
    )


def builds_its_own_venv(cwd: str) -> bool:
    """The tree is a project that installs a package of its own, so `claude --worktree` links
    it no `.venv` (`project_settings.borrows_venv`) and it builds one on its first test or
    lint run. Until then nothing is owed to a program that is neither of those."""
    tree = Path(cwd) if cwd else None
    return (
        tree is not None
        and (tree / "pyproject.toml").is_file()
        and not project_settings.borrows_venv(tree)
    )


def runner_defaults_targeted(cwd: str, workspace_root: Path, project: str) -> bool:
    """The session's `RUNNER` takes `--all`, so a bare run of it is targeted: the tree's
    copy decides, its project's checkout once the tree is gone. Neither there to read,
    or unreadable: a bare run is the suite, as it always was."""
    for root in (Path(cwd), workspace_root / project):
        if root.is_dir():
            try:
                return bool(TARGETED_RUNNER.search((root / RUNNER).read_text(encoding="utf-8")))
            except (OSError, UnicodeDecodeError):
                return False
    return False


def runs_suite_bare(tree: Path) -> bool:
    """`tree` has a `RUNNER`, and run bare it is the whole suite: what the fix pass tells
    a fixer in that tree as a fact (`fix_prompts.for_runner`). No runner is not one."""
    return (tree / RUNNER).is_file() and not runner_defaults_targeted(str(tree), tree, "")


def task_branch(cwd: str, runner=sweep.run_windowless) -> str:
    """The branch the session's tree is on, when it is a task branch; "" otherwise.

    A default branch, a detached head, a tree already gone: nothing that a merge could
    settle, so the finding is filed open as before.
    """
    try:
        done = runner(
            ["git", "-C", cwd, "branch", "--show-current"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    branch = (done.stdout or "").strip() if done.returncode == 0 else ""
    return "" if branch in DEFAULT_BRANCHES else branch


def judged(events: Iterable[Event], cwd: str, workspace_root: Path) -> list[tuple[str, str, Event]]:
    """`detect`, judged against the tree the session ran in: whether its runner is
    targeted bare, whether it was asked for targeted runs at all, and whether it had a
    suite to narrow (`suite_is_this_change`). The one judgement
    both the pass's filing and `fix-pass-supervise.py`'s audit make, so they agree.
    A dispatched session was told how to wait in its opening prompt
    (`fix_prompts.WAIT_SENTENCE`), so a stale rule excuses none of its polls."""
    events = list(events)
    project = harness_events.project_name(Path(cwd))
    targeted = runner_defaults_targeted(cwd, workspace_root, project)
    roots = [Path(cwd), workspace_root / project] if cwd else []
    found = [
        row
        for row in outside_the_tree(detect(events, targeted), cwd)
        if not _environment_excused(row, cwd, roots, workspace_root)
    ]
    if _whole_run_excused(found, cwd, workspace_root, project):
        found = [row for row in found if row[0] != "full-suite"]
    if not any(event.kind == "user" and DISPATCHED in event.text for event in events):
        untold = _untold(cwd, workspace_root, project)
        found = [row for row in found if row[0] not in untold]
    if cut_by_the_pass(cwd):  # its opening message may be in a chunk already read
        found = [row for row in found if row[0] != "hand-provision"]
    return _unqueued(found, cwd)


def cut_by_the_pass(cwd: str) -> bool:
    """The tree at `cwd` carries the pass's mark. No `cwd` is no tree, never this process's."""
    return bool(cwd) and (Path(cwd) / ORIGIN_FILE).is_file()


def _untold(cwd: str, workspace_root: Path, project: str) -> set[str]:
    """The classes whose instruction the session's rules did not carry."""
    told = {
        "poll": asks_for_backgrounded_waits(cwd, workspace_root, project),
        "hand-provision": bans_hand_provisioning(cwd, workspace_root, project),
    }
    return {cls for cls, was in told.items() if not was}


def _unqueued(found: list, cwd: str) -> list:
    """`found` without its to-do when the tree queued it or the pass cut the tree, a session
    that answers to the pass. Git is asked only if there is one."""
    if not any(row[0] == LEFT_TO_DO_CLASS for row in found):
        return found
    if cut_by_the_pass(cwd) or queue_file_in_tree(cwd):
        return [row for row in found if row[0] != LEFT_TO_DO_CLASS]
    return found


def queue_file_in_tree(cwd: str, runner=sweep.run_windowless) -> bool:
    """`cwd` holds a change to `QUEUE_DIR`: a session may queue the task and still say what
    it queued. Git unable to say, or the tree gone: the transcript has already answered."""
    try:
        done = runner(
            ["git", "-C", cwd, "status", "--porcelain", "--", QUEUE_DIR],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool((done.stdout or "").strip())


def _whole_run_excused(found: list, cwd: str, workspace_root: Path, project: str) -> bool:
    """`found` holds a whole run, and its tree never asked for a narrower one or had no
    suite to narrow. Git is asked only once there is a whole run to judge."""
    return any(row[0] == "full-suite" for row in found) and (
        not asks_for_targeted_runs(cwd, workspace_root, project) or suite_is_this_change(cwd)
    )


def package_file_by_path(row: tuple[str, str, Event]) -> bool:
    """`row` is a package's file run by its path and missing that package:
    `python homelab/dashboard.py`. Python puts the file's own directory on the path and
    not the one above it, so `import homelab` fails whatever is installed; `python -m` is
    how to run it (d9781096). Only the file's own directory counts: a checkout named as
    its package has scripts too, and theirs do miss an install."""
    named = MISSING_MODULE.search(row[1])
    if not named:
        return False
    package = named.group(1).split(".")[0]
    scripts = (found["script"] for found in PYTHON_SCRIPT.finditer(row[2].command))
    return any(script.replace("\\", "/").split("/")[-2:-1] == [package] for script in scripts)


def _environment_excused(
    row: tuple[str, str, Event], cwd: str, roots: list[Path], workspace_root: Path
) -> bool:
    """An `environment` row the tree explains: the machine's interpreter run where the tree
    has its own, or a package only the session's own program wanted. Or one with no tree
    to explain it: a module missing from a session at the workspace root, which no
    provisioner serves (308378fa, a scratch scan wanting `boto3`, which `imported_by_tree`
    then found in a project under that root). Or a throwaway program on the machine's
    interpreter in a tree that has not built its `.venv` yet (27c0d85a): a test run is not
    throwaway, so one failing that way there is still filed. Or a tool this PC has and
    cmd.exe cannot see past a quote left open in PATH (885c2b14), which
    `fix_machine_path.py` files once, as the administrator's step it is. Or a package's
    file run by its path (`package_file_by_path`)."""
    if row[0] != "environment":
        return False
    if package_file_by_path(row):
        return True
    if CMD_WORDS in row[2].text and machine_path.hides(row[1].partition(":")[0]):
        return True
    if has_own_venv(cwd) and BARE_INTERPRETER.search(row[2].command):
        return True
    command = row[2].command
    if (
        MISSING_MODULE.search(row[1])
        and ad_hoc_program(command)
        and MACHINE_INTERPRETER.search(command)
        and builds_its_own_venv(cwd)
    ):
        return True
    if MISSING_MODULE.search(row[1]) and cwd and Path(cwd).resolve() == workspace_root.resolve():
        return True
    return reached_past_the_tree(row, roots)


def has_own_venv(cwd: str) -> bool:
    """The tree has an interpreter in its own `.venv`, linked or not: not its checkout's."""
    venv = Path(cwd) / ".venv" if cwd else None
    return venv is not None and any(
        (venv / where).is_file() for where in ("Scripts/python.exe", "bin/python")
    )


def session_findings(
    path: Path, chunk: st.Chunk, cwd: str, workspace_root: Path, branch_of=task_branch
) -> list[fix_findings.Finding]:
    """What one transcript's new rows show, as findings; none for a session outside the workspace."""
    if not _under(cwd, workspace_root):
        return []
    agent = "codex" if st.is_codex(path) else "claude"
    project = harness_events.project_name(Path(cwd))
    found = judged(st.events(path, chunk.rows), cwd, workspace_root)
    branch = branch_of(cwd) if any(cls in SETTLED_BY_THE_SESSION for cls, _, _ in found) else ""
    # When each settled row was said: held to its branch's merges from then, since the
    # harvest can follow the merge (f0308756).
    said = {line: row.get("timestamp") for line, row in chunk.rows if isinstance(row, dict)}
    return [
        fix_findings.Finding(
            cls,
            project,
            what,
            evidence=f"{path}#L{event.line}",
            command=_said(cls, event, cwd),
            event=fix_findings.FRICTION,
            agent=agent,
            settles_with=branch if cls in SETTLED_BY_THE_SESSION else "",
            since=fix_findings.stamp_of(said.get(event.line))
            if branch and cls in SETTLED_BY_THE_SESSION
            else "",
            started=fix_findings.stamp_of(event.at),
        )
        for cls, what, event in found
    ]


def _said(cls: str, event: Event, cwd: str) -> str:
    """What rides in a finding's `command`: the call, or a complaint whole with the tree
    it was said in -- the detail is a snippet, and a sweep parsed a 5,672-line transcript
    to read one, then spent 5 calls learning that session had its fix open already. So
    for a to-do, whose session is gone and whose reader has only this to go on."""
    if cls not in ("user-frustration", LEFT_TO_DO_CLASS):
        return event.command[:300]
    return f"said in {cwd}: {' '.join(ANSI.sub('', event.text).split())[:1500]}"


def _under(cwd: str, root: Path) -> bool:
    if not cwd:
        return False
    try:
        Path(cwd).resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return True


# --- re-judging what was filed ------------------------------------------------------------

# The classes a whole session decides -- a repeat, a rerun, how it ended, who was there to
# answer. Every other class is one event's alone, so today's detectors can re-judge it.
WHOLE_SESSION = frozenset(
    {"repeat-failure", "rerun-unchanged", "handed-back", "asked-user", "user-frustration"}
    | {LEFT_TO_DO_CLASS}
)


def outdated(items: Iterable[fix_findings.triage.Item]) -> list[tuple[str, str]]:
    """`(id, why)` of every friction row today's detectors would no longer file.

    A detector fixed on the default branch left its rows open, and a sweep spent ~13 calls
    re-proving them (d677ea57). Each per-event row is re-read at its own transcript line;
    it counts as outdated only when that line still holds the call the row names -- a
    transcript rewritten since moves its lines -- so a transcript gone, a line moved or a
    whole-session class is left open rather than guessed at.
    """
    sessions: dict[str, tuple[_Session, dict[int, set[str]]] | None] = {}
    found = []
    for item in items:
        cls = item.detail.split(":", 1)[0]
        path, _, line = item.fields.get("evidence", "").rpartition("#L")
        if item.event != fix_findings.FRICTION or cls in WHOLE_SESSION or not line.isdigit():
            continue
        if path not in sessions:
            sessions[path] = _whole(Path(path))
        read = sessions[path]
        if read is None:
            continue
        session, commands = read
        if item.fields.get("command", "") not in commands.get(int(line), set()):
            continue
        if cls not in session.at.get(int(line), set()):
            found.append(
                (item.id, f"{cls} no longer fires on {path}#L{line} with today's detectors")
            )
    return found


def _whole(path: Path) -> tuple[_Session, dict[int, set[str]]] | None:
    """A transcript read whole: its detectors' verdicts, and each line's command as the
    ledger kept it (`""` for none). None when it is gone."""
    if not path.is_file():
        return None
    events = st.events(path, st.read_new(path, 0).rows)
    calls: dict[str, str] = {}
    commands: dict[int, set[str]] = {}
    for event in events:
        if event.kind == "call":
            calls[event.call_id] = event.command
        command = calls.get(event.call_id, "") if event.kind in ("call", "result") else ""
        kept = harness_events.clean(command[:300], harness_events.limit_for("command"))
        commands.setdefault(event.line, set()).add(kept if command else "")
    return _read(events), commands


def _load_cursor(path: Path) -> dict[str, dict]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _moved_from(path: Path, cursor: dict[str, dict]) -> dict | None:
    """The cursor's entry for the transcript now at `path`, taken off the path it left.

    Claude Code moves a session's transcript when the session changes tree, and its name
    is the session's id. Unrecognised, it was read again from the top, and a call from
    weeks before was judged by today's rules (b56710c2). Of several paths it left, the
    one read furthest is the latest.
    """
    left = [
        key
        for key, seen in cursor.items()
        if isinstance(seen, dict) and Path(key).name == path.name and not Path(key).exists()
    ]
    entries = [cursor.pop(key) for key in left]
    return max(entries, key=lambda seen: int(seen.get("offset", 0)), default=None)


def _start_of(path: Path, now: _dt.datetime) -> int:
    """Where a transcript never seen before is read from: the top when it is recent,
    else its end, so adopting the harvest does not file a month at once."""
    try:
        stat = path.stat()
    except OSError:
        return 0
    if now - _dt.datetime.fromtimestamp(stat.st_mtime, _dt.UTC) <= LOOKBACK:
        return 0
    return stat.st_size


def held_ending(
    seen: dict, found: list[fix_findings.Finding], moved: bool, now: _dt.datetime
) -> tuple[list[fix_findings.Finding], dict | None]:
    """`(what to file from `found`, the to-do to keep holding)`; `moved`: the transcript
    has new events since the last read.

    A to-do is only one once the session has ended, and the last thing a live session said
    reads the same: the person may yet answer it, or the session go on and do the job
    itself. So a to-do waits in the cursor until its transcript has stayed quiet for
    `ENDING_QUIET`, and anything the session then said or did drops it.
    """
    endings = [finding for finding in found if finding.kind == LEFT_TO_DO_CLASS]
    rest = [finding for finding in found if finding.kind != LEFT_TO_DO_CLASS]
    held = seen.get("ending") if not moved else None
    if endings:
        held = {"finding": asdict(endings[-1]), "since": now.isoformat()}
    if not isinstance(held, dict):
        return rest, None
    since = _when(str(held.get("since", ""))) or now
    if now - since < ENDING_QUIET:
        return rest, held
    return [*rest, fix_findings.Finding(**held["finding"])], None


def harvest(
    workspace_root: Path, cursor_path: Path, now: _dt.datetime, paths: list[Path] | None = None
) -> list[fix_findings.Finding]:
    """Every new friction since the cursor, across every transcript; the cursor moves on.

    The cursor keeps each transcript's working directory too, because only a Codex
    session's first line names it and a later read starts past that line, and any to-do
    still held (`held_ending`).
    """
    cursor = _load_cursor(cursor_path)
    found: list[fix_findings.Finding] = []
    for path in st.transcripts() if paths is None else paths:
        seen = cursor.get(str(path)) or _moved_from(path, cursor)
        seen = seen if isinstance(seen, dict) else {}
        offset = int(seen.get("offset", 0)) if seen else _start_of(path, now)
        chunk = st.read_new(path, offset)
        cwd = str(seen.get("cwd", "")) or next(
            (st.cwd_of(r) for _, r in chunk.rows if st.cwd_of(r)), ""
        )
        moved = bool(st.events(path, chunk.rows))
        filed, ending = held_ending(
            seen, session_findings(path, chunk, cwd, workspace_root), moved, now
        )
        found.extend(filed)
        cursor[str(path)] = {"offset": chunk.offset, "cwd": cwd}
        if ending:
            cursor[str(path)]["ending"] = ending
    cursor_path.parent.mkdir(parents=True, exist_ok=True)
    cursor_path.write_text(json.dumps(cursor, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return found


# --- measuring how project sessions' own test runs go ---------------------------------------

# How a runner says it could not give its tree what it needs: the vendored toolchain's
# `report_unprovisioned`, and the run-tests template's words for a frontend it could not
# install. Either is a broken run whatever else the session did.
UNPROVISIONED_SAID = re.compile(r"could not give this tree a \w+ to run|and installing it failed")
# How far back `measure` reads. Short, so a fixed defect stops reading red within days
# rather than holding the check red for good, as a count since a date would.
MEASURE_WINDOW = _dt.timedelta(days=2)


@dataclass
class ProjectTestRuns:
    """How the project sessions of `measure`'s window fared at running their tests.

    The acceptance check `checks/session-test-runs.toml` reads these. The owner let project
    sessions test again (2026-12-17) on condition it stops being a sink of turns, and the
    two counts that would show it is are the provisioning they did by hand and the test
    runs that broke on the environment rather than on a test.
    """

    sessions_tested: int = 0  # project sessions that ran a test at least once
    hand_provisions: int = 0  # of all sessions, those that provisioned by hand
    broken_test_runs: int = 0  # sessions whose test run broke on the environment

    def lines(self) -> list[str]:
        """One `name = value` line per count: the form `acceptance.py` reads."""
        return [f"{name} = {value}" for name, value in asdict(self).items()]


def measure(
    workspace_root: Path, since: _dt.datetime, now: _dt.datetime, paths: list[Path] | None = None
) -> ProjectTestRuns:
    """`ProjectTestRuns` over every project session started in the last
    `MEASURE_WINDOW`, never before `since`. A fixer is left out: its prompt, not the scope
    rule, says how it tests and provisions. Each session is judged as the harvest judges
    it (`judged`), so a row the harvest would excuse is not counted either."""
    cutoff = max(since, now - MEASURE_WINDOW)
    found = ProjectTestRuns()
    for path in st.transcripts() if paths is None else paths:
        read = _measured_session(path, cutoff, workspace_root)
        if read is not None:
            events, cwd = read
            _tally(found, events, judged(events, cwd, workspace_root))
    return found


def _measured_session(
    path: Path, cutoff: _dt.datetime, workspace_root: Path
) -> tuple[list[Event], str] | None:
    """`(events, cwd)` of the transcript at `path` when it is a project session `measure`
    counts: begun at `cutoff` or later, and not dispatched. None otherwise."""
    try:
        if _dt.datetime.fromtimestamp(path.stat().st_mtime, _dt.UTC) < cutoff:
            return None
    except OSError:
        return None
    rows = st.read_new(path, 0).rows
    cwd = next((st.cwd_of(row) for _, row in rows if st.cwd_of(row)), "")
    events = st.events(path, rows)
    began = next((when for when in map(_when, (e.at for e in events)) if when), None)
    if began is None or began < cutoff or not _project_session(cwd, workspace_root):
        return None
    if any(e.kind == "user" and any(m in e.text for m in DISPATCHED_MARKS) for e in events):
        return None
    return events, cwd


def _project_session(cwd: str, workspace_root: Path) -> bool:
    """`cwd` is in a project under the workspace root, not the root itself."""
    try:
        return _under(cwd, workspace_root) and Path(cwd).resolve() != workspace_root.resolve()
    except OSError:
        return False


def _tally(found: ProjectTestRuns, events: list[Event], rows: list[tuple[str, str, Event]]) -> None:
    """Add one session's events and judged rows to `found`."""
    if any(event.kind == "call" and runs_tests(event.command) for event in events):
        found.sessions_tested += 1
    if any(cls == "hand-provision" for cls, _, _ in rows):
        found.hand_provisions += 1
    said = any(e.kind == "result" and UNPROVISIONED_SAID.search(e.text) for e in events)
    missing = any(cls == "environment" and runs_tests(e.command) for cls, _, e in rows)
    if said or missing:
        found.broken_test_runs += 1


def main(argv: list[str] | None = None) -> int:
    """A dry run for calibrating the detectors -- what a first harvest would file, with no
    cursor written and nothing recorded -- or, with `--measure`, `ProjectTestRuns`' lines."""
    global LOOKBACK
    import argparse
    import tempfile

    parser = argparse.ArgumentParser(description="Print the friction a harvest would file.")
    parser.add_argument("--root", type=Path, help="the workspace root (default: devkit's)")
    parser.add_argument("--days", type=float, default=LOOKBACK.days)
    parser.add_argument("--measure", action="store_true", help="print name = value counts")
    parser.add_argument("--since", default="", help="with --measure: no session before this")
    args = parser.parse_args(argv)
    root = args.root or _workspace_root()
    now = _dt.datetime.now(_dt.UTC)
    if args.measure:
        since = _dt.datetime.fromisoformat(args.since or "1970-01-01")
        since = since if since.tzinfo else since.replace(tzinfo=_dt.UTC)
        print("\n".join(measure(root, since, now).lines()))
        return 0
    LOOKBACK = _dt.timedelta(days=args.days)
    with tempfile.TemporaryDirectory() as scratch:
        for finding in harvest(root, Path(scratch) / CURSOR_NAME, now):
            print(report_line(finding))
    return 0


def report_line(finding: fix_findings.Finding) -> str:
    """One row of the printed report, which `REPORT_ROW` knows again when it is read back."""
    return f"{finding.project:{REPORT_PAD}} {finding.headline[:120]}  <- {finding.evidence}"


def _workspace_root() -> Path:
    """The directory devkit's checkout sits in, beside the projects."""
    import projects_root

    return projects_root.projects_root()


if __name__ == "__main__":
    utf8_console.pin()
    sys.exit(main())
