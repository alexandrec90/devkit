"""`scripts/session_friction.py` and `session_transcripts.py`: the turns the harness wasted.

Every transcript here is written under `tmp_path` in the shape each CLI writes, and each
detector is tested for what it must file and -- as much -- for what it must not: the
first uncalibrated harvest filed four false findings for every real one.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from support import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import acceptance
import fix_plan
import fix_prompts
import fix_reports
import qa_state
import robo_qa
import session_friction as sf
import session_transcripts as st

NOW = _dt.datetime(2026, 9, 26, 12, 0, tzinfo=_dt.UTC)


def user(text: str, **extra) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}, **extra}


def call(command: str, call_id: str) -> dict:
    block = {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": command}}
    return {"type": "assistant", "message": {"content": [block]}}


def result(text: str, call_id: str, error: bool = True) -> dict:
    block = {"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": error}
    return {"type": "user", "message": {"content": [block]}}


def transcript(path: Path, rows: list[dict], cwd: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({**row, "cwd": cwd}) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def classes(rows: list[dict], besides: tuple[str, ...] = ()) -> list[str]:
    """What `detect` files for `rows`, less the `besides` classes a test is not about."""
    events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
    return sorted(cls for cls, _, _ in sf.detect(events) if cls not in besides)


# For a test whose example command happens to provision -- `uv sync` as the call a missing
# `uv` fails, or as an environment change -- and is about some other class.
NOT_PROVISIONING = ("hand-provision",)


# --- the detectors ------------------------------------------------------------------------


def test_claude_codes_isolation_guard_is_not_filed_on_devkits_ledger():
    """ea2e8832: engineering.md says devkit cannot change what that guard accepts, so a
    group for it could only ever be retired with the same note, and then refiled."""
    for refusal in (
        "This session is isolated in the worktree C:\\ws\\x\\.claude\\worktrees\\a, but...",
        "The command is too complex to verify that it stays inside the worktree",
    ):
        assert classes([call("git -C .. status", "1"), result(refusal, "1")]) == []


def test_claude_codes_rm_check_is_not_filed_on_devkits_ledger():
    """b945aedf: the same reason as the guard above. Its wording says "requires explicit
    approval", a near miss for `blocked-call`'s "requires approval"; if it ever reads as
    that, every refusal reopens a group devkit cannot fix."""
    refusal = (
        "Permission for this command was denied by a built-in Claude Code safety check, not "
        "by the user. What was flagged: Dangerous rm operation detected in `rm -f $A/$f/x`. "
        "The target '$A/$f/x' is a shell variable expansion: when $A or $f is unset or empty "
        "it becomes `/`, `/*` or a top-level path. This requires explicit approval and "
        "cannot be auto-allowed by permission rules."
    )
    assert classes([call("rm -f $A/$f/x", "1"), result(refusal, "1")]) == []


REJECTED = (
    "The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if "
    "it was a file edit, the new_string was NOT written to the file)."
)


def test_a_rejection_the_person_takes_back_is_not_filed():
    """2d09d89e: a rejected `sync-codex-context.py`, then "sorry, please resume", and the
    session re-ran it as it was. A rejection that stands is still filed."""
    command = "python scripts/sync-codex-context.py 2>&1 | tail -5; git status --short"
    rejected = [user("fix the ship skill"), call(command, "1"), result(REJECTED, "1")]
    interrupted = user("[Request interrupted by user for tool use]")
    for words in ("sorry, please resume", "Continue", "oops -- go ahead"):
        assert classes([*rejected, interrupted, user(words)]) == [], words
    assert classes([*rejected, interrupted, user("no, don't regenerate the mirror")]) == [
        "user-rejected"
    ]
    assert classes(rejected) == ["user-rejected"], "nothing said after it: it stands"
    later = [*rejected, user("leave that alone"), call("ls", "2"), user("sorry, carry on")]
    assert classes(later) == ["user-rejected"], "only the next words can take it back"


def test_a_call_the_person_stopped_mid_run_to_speak_is_not_filed():
    """6f679a23: in a session that never prompts (bypassPermissions), the person pressed
    Esc while a parallel `Read` ran, to add "And on all PCs." to the task. Claude Code
    writes the same "doesn't want to proceed" text as for a refusal at a prompt, but marks
    the row `toolCallEnded: stopped_during_run`: the call was already running, so nobody
    refused it -- and their next words need not sound like an apology (2d09d89e's
    `RESUMED`). A row without the mark is still a refusal, and is filed."""
    stopped = {**result(REJECTED, "1"), "toolCallEnded": "stopped_during_run"}
    rows = [user("automate every update"), call("cat scripts/CLAUDE.md", "1"), stopped]
    interrupted = user("[Request interrupted by user for tool use]")
    assert classes([*rows, interrupted, user("And on all PCs.")]) == []
    assert classes(rows) == [], "nothing said after it: still no refusal"
    refused = [*rows[:2], result(REJECTED, "1"), interrupted, user("And on all PCs.")]
    assert classes(refused) == ["user-rejected"]
    events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
    assert [e.stopped for e in events] == [False, False, True]


def test_a_question_the_person_declined_to_answer_is_not_filed():
    """6583d65f: an agent-terminal test session was told "Use the AskUserQuestion tool to
    ask me whether I prefer red or blue", and the person dismissed the question. Claude
    Code writes the same "doesn't want to proceed" text as for a refused command, but a
    question has nothing to refuse: declining it is an answer. A refused command in the
    same session is still filed."""
    ask = _tool("AskUserQuestion", "1", questions=[])
    rows = [user("ask me whether I prefer red or blue"), ask, result(REJECTED, "1")]
    assert classes(rows) == []
    refused = [*rows, call("git push --force", "2"), result(REJECTED, "2")]
    assert classes(refused) == ["user-rejected"]


def test_a_refused_command_the_person_had_dictated_is_not_filed():
    """f3ead265: a permission-prompt test typed "Run exactly this with the Bash tool: ..."
    and then refused the call. What was refused is the person's own words, so no
    instruction or tool of the harness led the session there."""
    command = 'python -c "print(12345)"'
    dictated = user(f"Run exactly this with the Bash tool: {command}")
    rows = [user("hello"), dictated, call(command, "1"), result(REJECTED, "1")]
    assert classes(rows) == []
    own = [*rows, call("git push --force", "2"), result(REJECTED, "2")]
    assert classes(own) == ["user-rejected"], "a command of the session's own still is"
    moved_on = [*rows[:2], user("now fix the bug"), *rows[2:]]
    assert classes(moved_on) == ["user-rejected"], "only the turn it was asked in"
    for command, request in (("ls", "read the lscpu output"), ("make", "make the tests pass")):
        rows = [user(request), call(command, "1"), result(REJECTED, "1")]
        assert classes(rows) == ["user-rejected"], "a word of a request dictates nothing"
    assert sf.dictated(" git status ", "run git status") and not sf.dictated("", "anything")


def test_asking_a_module_for_its_version_is_a_probe_not_a_missing_module():
    """cb948ea8: `.venv/Scripts/python -m pip --version` in a venv uv built, which holds no
    pip. The answer is the "No module named pip"; nothing was missing."""
    said = "Exit code 1\nC:\\x\\.venv\\Scripts\\python.exe: No module named pip"
    probe = ".venv/Scripts/python -m pip --version"
    assert classes([call(f"uv --version; {probe}", "1"), result(said, "1")]) == []
    assert sf.probed_modules(probe) == {"pip"}
    used = ".venv/Scripts/python -m pip list"
    assert classes([call(used, "1"), result(said, "1")]) == ["environment"]
    both = f"{probe}; {used}"
    assert classes([call(both, "1"), result(said, "1")]) == ["environment"], "it was used too"
    assert sf.version_probes(f"{both}; python -m uv -V && python -m pytest") == {"uv"}
    other = said.replace("pip", "pytest")
    assert classes([call(probe, "1"), result(other, "1")]) == ["environment"]


def test_the_bash_tools_own_shell_missing_its_coreutils_is_not_filed():
    """8bdaf003, c4642d3f, e35c772a: one social-scraper session's Bash started with no
    PATH -- `ls`, `cat`, `git`, `head`, `wc` all missing, the exact output -- and was filed
    as four environment groups. Git Bash ships those itself; nothing in devkit sets the
    Bash tool's PATH, so no change here could have prevented it."""
    for command, said in (
        (
            "ls; ls logs 2>/dev/null; cat .env.example; git log --oneline | head -30",
            "Exit code 127\n/usr/bin/bash: line 1: ls: command not found\n"
            "/usr/bin/bash: line 1: cat: command not found\n"
            "/usr/bin/bash: line 1: git: command not found\n"
            "/usr/bin/bash: line 1: head: command not found",
        ),
        (
            "docker ps 2>&1 | head -20",
            "Exit code 127\n/usr/bin/bash: line 1: head: command not found",
        ),
        ("wc -l a.py b.md", "/usr/bin/bash: line 1: wc: command not found"),
    ):
        assert classes([call(command, "1"), result(said, "1")]) == [], command


def test_an_unzip_git_for_windows_left_out_is_not_filed():
    """0f8f4664, a4c08f0e: Git for Windows 2.56.1.2 shipped without the `unzip` every
    earlier one had. Which tools it carries is its maintainers' to say, like `ls`'s."""
    said = "Exit code 127\n/usr/bin/bash: line 1: unzip: command not found"
    command = "mkdir ../cli && unzip -q *.zip -d ../cli && ls ../cli"
    assert classes([call(command, "1"), result(said, "1")]) == []
    beside = said + "\n/usr/bin/bash: line 2: uv: command not found"
    assert classes([call(command + "\nuv run x", "1"), result(beside, "1")]) == ["environment"]


def test_a_missing_tool_is_filed_under_its_own_name():
    """The snippet ran from "command not found" on, so the tool's name -- the one thing a
    sweep needs -- was cut, and whatever followed made each recurrence its own group."""
    said = "/usr/bin/bash: line 1: docker: command not found\n/usr/bin/bash: line 2: ls: x"
    events = [
        e
        for n, row in enumerate([call("docker ps", "1"), result(said, "1")], 1)
        for e in st.claude_events(row, n)
    ]
    assert [(cls, what) for cls, what, _ in sf.detect(events)] == [
        ("environment", "docker: command not found")
    ]
    mixed = "bash: head: command not found\nbash: uv: command not found"
    assert sf._result_class(mixed) == ("environment", "uv: command not found"), "past the shell's"
    assert sf._result_class("zsh: command not found: uv") == (
        "environment",
        "command not found: uv",
    ), "a shell that names it after keeps it in the snippet"


def test_no_settings_devkit_writes_sets_the_shells_path():
    """`SHELL_OWN` is excused because nothing devkit writes reaches the Bash tool's PATH:
    once a settings `env` names it, a shell missing its coreutils is devkit's to fix."""
    for path in (
        REPO_ROOT / ".claude" / "settings.json",
        REPO_ROOT / "templates" / "core" / "dot-claude" / "settings.json.tmpl",
    ):
        text = path.read_text(encoding="utf-8")
        assert '"env"' in text, f"{path} still has the block this reads"
        assert '"PATH"' not in text.upper(), path


def test_a_missing_module_is_friction_only_when_the_call_failed():
    """A file that quotes an error is not one: most of the first harvest's noise."""
    assert classes(
        [call("python -m pytest tests/x.py", "1"), result("No module named pytest", "1")]
    ) == ["environment"]
    quoted = result("docs: prints 'grep: command not found' when absent", "2", error=False)
    assert classes([call("cat notes.md", "2"), quoted]) == []


def test_an_error_serialized_into_a_record_quotes_it():
    """4ae355df: a fixer read a container's health JSON, whose `last_traceback` holds a
    traceback as one escaped string, and PowerShell wrapped it so the string's opening
    quote sat a line above the error. The `\\n` before it is the escape a real traceback
    never prints: the error is a record's text, the very failure the fixer was sent at."""
    command = (
        "docker exec ibkr_trader-app-1 cat /app/logs/scheduler-health.json; "
        "git log --oneline -6 origin/HEAD"
    )
    record = (
        '        "last_traceback": "Traceback (most recent call last):\\n  File '
        '\\"/data-lake/src/data_lake/archive/store.py\\", \r\n'
        "line 102, in from_settings\\n    import boto3\\nModuleNotFoundError: No module named "
        "'boto3'\\n\\nThe above exception was \r\nthe direct cause\n4ffdf9d Merge pull request"
    )
    assert classes([call(command, "1"), result(record, "1", error=False)]) == []
    printed = (
        "  File store.py, line 102\n    import boto3\nModuleNotFoundError: No module named 'boto3'"
    )
    assert classes([call("git status; pytest tests/x.py", "2"), result(printed, "2")]) == [
        "environment"
    ], "the same error printed is still the environment"
    in_a_tree = "C:\\ws\\x\\.claude\\worktrees\\nifty-lark\\.venv\\Scripts\\python.exe: No module named pytest"
    assert classes([call("python -m pytest tests/x.py", "3"), result(in_a_tree, "3")]) == [
        "environment"
    ], "a `\\n` opening a path segment is no escaped newline"


def test_a_module_the_session_then_declares_was_the_projects_missing_dependency():
    """8d969865: a fixer wrote its regression test first and watched it fail on duckdb's
    undeclared `pytz`, then declared it in `pyproject.toml`. The run lacked what the
    project never asked for -- the defect it was fixing -- not a tree left unprovisioned."""
    run = ".venv/Scripts/python.exe -m pytest tests/test_lens.py -q 2>&1 | tail -8"
    failed = result(
        "E   _duckdb.InvalidInputException: Required module 'pytz' failed to import\r\n"
        "E   ModuleNotFoundError: No module named 'pytz'\r\n\r\n"
        "FAILED tests/test_lens.py::test_a_timestamp_column",
        "1",
        error=False,
    )
    ran = [call(run, "1"), failed]
    declare = _tool(
        "Edit",
        "2",
        file_path="C:\\ws\\social-scraper\\pyproject.toml",
        old_string='  "duckdb>=1.1",\n',
        new_string='  "duckdb>=1.1",\n  "pytz>=2024.1",\n',
    )
    assert classes([*ran, declare]) == []
    assert classes([*ran, call("uv add pytz && uv lock", "3")]) == []
    assert classes(ran) == ["environment"], "nothing declared: it stands"
    other = _tool("Edit", "2", file_path="pyproject.toml", old_string="a", new_string='"rich"')
    assert classes([*ran, other]) == ["environment"], "a different package declared"
    source = _tool("Edit", "2", file_path="lens.py", old_string="a", new_string="import pytz")
    assert classes([*ran, source]) == ["environment"], "not a dependency manifest"
    assert classes([declare, *ran]) == ["environment"], "declared before: the tree was not synced"


def test_declared_text_reads_manifests_and_adds_and_declares_matches_whole_names():
    edit = st.Event("call", 1, '"pytz>=2024.1",', tool="Edit", path="a/pyproject.toml")
    assert sf.declared_text(edit) == '"pytz>=2024.1",'
    patch = "*** Begin Patch\n*** Update File: requirements-dev.txt\n+typing_extensions\n"
    assert "typing_extensions" in sf.declared_text(
        st.Event("call", 1, command=patch, tool="apply_patch")
    )
    added = st.Event("call", 1, command="cd x && uv add pyyaml && pytest t.py", tool="Bash")
    assert "uv add pyyaml" in sf.declared_text(added)
    assert "pytest" not in sf.declared_text(added), "only the add"
    assert sf.declared_text(st.Event("call", 1, "import pytz", tool="Edit", path="lens.py")) == ""
    assert sf.declares("typing_extensions.x", "typing-extensions>=4")
    assert sf.declares("pytz", '"PyTZ>=2024.1"'), "case aside"
    assert not sf.declares("tz", '"pytz>=2024.1"'), "a whole name only"
    assert not sf.declares("pytz", '"pytz-deprecation-shim"')


def test_a_failing_test_is_the_work_and_not_friction():
    """Red, edit, red, edit: each failure followed a change, so none was a wasted retry."""
    rows = []
    for i in range(4):
        rows += [call("python -m pytest tests/test_x.py", str(i)), result("1 failed", str(i))]
        rows.append(_tool("Edit", f"e{i}", file_path="x.py"))
    assert classes(rows) == []


def test_the_same_failing_command_three_times_is_a_repeat():
    rows = []
    for i in range(3):
        rows += [call("gh pr view 12 --json nope", str(i)), result("unknown field", str(i))]
    [(cls, what, _)] = sf.detect([e for n, r in enumerate(rows, 1) for e in st.claude_events(r, n)])
    assert cls == "repeat-failure" and what.startswith("x3 gh pr view")


def test_waiting_loops_and_no_verify_are_friction_whatever_they_return():
    assert classes([call("sleep 120 && gh pr checks 5", "1")]) == ["poll"]
    assert classes([call("cd x; until [ -s f ]; do sleep 5; done", "1")]) == ["poll"]
    assert classes([call("git commit --no-verify -m x", "1")]) == ["no-verify"]
    assert classes([call("sleep 2", "1")]) == [], "a short settle is not a poll"


def test_a_wait_that_ended_inside_the_floor_is_not_a_poll():
    """62606423: `until pg_isready ...; do sleep 5; done` waited nine seconds for a
    database out of recovery and was filed as the eighth recurrence of the poll group.
    Read through `st.events`, as the harvest is, which stamps each record's time."""

    def waited(seconds: int) -> list[str]:
        loop = "until docker exec db pg_isready -q; do sleep 5; done"
        rows = (
            (1, {**call(loop, "1"), "timestamp": "2026-10-11T02:12:42.336Z"}),
            (
                2,
                {
                    **result("ok", "1", error=False),
                    "timestamp": f"2026-10-11T02:12:{42 + seconds}Z",
                },
            ),
        )
        return sorted(cls for cls, _, _ in sf.detect(st.events(Path("t.jsonl"), rows)))

    assert waited(9) == []
    assert waited(15) == ["poll"], "one that held the turn past the floor still is"
    assert classes([call("until [ -s f ]; do sleep 5; done", "1")]) == ["poll"], "no stamp"


def test_claude_codes_sleep_guard_refusal_is_neither_a_block_nor_a_poll():
    """9854b541 and 363d8be7: one refused `sleep 60; tail` filed twice, once for the
    command and once for its refusal. Claude Code's own guard refused it and named the
    right wait in the same message, so it waited for nothing and devkit could change
    neither side -- a group only ever retired with that note, like the isolation guard."""
    command = "sleep 60; tail -5 /c/Users/a/.claude/jobs/9631/tmp/gate2.out"
    refusal = (
        "<tool_use_error>Blocked: sleep 60 followed by: tail -5 /c/x/gate2.out. To wait "
        "for a condition, use Monitor with an until-loop</tool_use_error>"
    )
    assert classes([call(command, "1"), result(refusal, "1")]) == []
    assert classes([call(command, "1")]) == ["poll"], "a poll that ran still waited"
    # A refusal retracts only its own call: a poll that ran first is still filed.
    ran_then_refused = [call(command, "1"), result("", "1", error=False)]
    assert classes([*ran_then_refused, call(command, "2"), result(refusal, "2")]) == ["poll"]
    # The wait that refusal prescribes is not a poll either; the same loop in Bash is.
    loop = "until [ -s gate2.out ]; do sleep 5; done"
    assert classes([_tool("Monitor", "1", command=loop)]) == []
    assert classes([call(loop, "1")]) == ["poll"]
    # Any other refusal is still a blocked call.
    other = "<tool_use_error>Blocked: rm -rf / is not allowed</tool_use_error>"
    assert classes([call("rm -rf /", "1"), result(other, "1")]) == ["blocked-call"]


def test_the_sleep_guards_powershell_refusal_is_not_a_blocked_call():
    """228353d8: the same guard refusing a PowerShell `Start-Sleep 40; Get-Content` was
    filed as a blocked call, since only the Bash spelling was known as the guard's."""
    command = 'Start-Sleep 40; Get-Content "$env:TEMP\\claude\\x\\scratchpad\\cli.log" -Tail 8'
    refusal = (
        '<tool_use_error>Blocked: Start-Sleep 40 followed by: Get-Content "$env:TEMP\\claude'
        '\\x\\scratchpad\\cli.log" -Tail 8. To wait for a condition, use Monitor with an '
        "until-loop (e.g. `until <check>; do sleep 2; done` — Monitor runs bash).</tool_use_error>"
    )
    assert classes([_tool("PowerShell", "1", command=command), result(refusal, "1")]) == []


# This came back from Claude Code's isolation guard, unrun, in a subagent.
NO_VERIFY_PUSH = "git push --quiet --no-verify origin HEAD:refs/heads/x"
GUARD_REFUSAL = (
    "This agent is isolated in the worktree C:\\ws\\.claude\\worktrees\\a, but this command "
    "feeds python text naming git in a plain command, which cannot be shown to stay inside "
    "the worktree. Refusing to run it, as a worktree-isolated agent's git operations must "
    "target its own worktree."
)


def test_a_command_refused_before_it_ran_did_none_of_what_it_says():
    """004d53f9: the 4th no-verify recurrence was a call the guard refused, so nothing was
    pushed. The group was retired detector by detector, each fix reading the command's
    text, and none could see what the result said: the command never ran."""
    command, filed = NO_VERIFY_PUSH, "no-verify"
    assert classes([call(command, "1"), result(GUARD_REFUSAL, "1")]) == []
    # A refusal retracts only its own call: the same command that ran first stands.
    ran = [call(command, "1"), result("", "1", error=False)]
    assert classes([*ran, call(command, "2"), result(GUARD_REFUSAL, "2")]) == [filed]
    # Filed still when it ran and failed, the refusal's words in its output included.
    for output in ("Exit code 1\nboom", f"Exit code 1\n{GUARD_REFUSAL}"):
        assert classes([call(command, "1"), result(output, "1")]) == [filed], output


@pytest.mark.parametrize(
    ("refusal", "filed"),
    [
        (GUARD_REFUSAL, []),
        ("Permission for this command was denied by a built-in Claude Code safety check", []),
        ("<tool_use_error>Blocked: rm -rf / is not allowed</tool_use_error>", ["blocked-call"]),
        (REJECTED, ["user-rejected"]),
    ],
)
def test_every_refusal_retracts_the_command_and_keeps_its_own_class(refusal, filed):
    """The refusal's own class stands: only what the command would have done is taken back."""
    assert classes([call(NO_VERIFY_PUSH, "1"), result(refusal, "1")]) == filed


def test_no_verify_in_a_scratch_repository_is_a_fixture_not_a_bypass():
    """7ce3ea59: a release repro committed its fixture with `--no-verify` in a clone
    under the job's `tmp/`. Nothing there is gated, so nothing was skipped."""
    scratch = (
        "cd /c/Users/a/.claude/jobs/963193fe/tmp/relrepro && git -c user.name=t "
        '-c user.email=t@t commit -qam "Release v0.11.31" --no-verify && python -c x'
    )
    assert classes([call(scratch, "1")]) == []
    assert classes([call('cd "$TMP/x" && git commit --no-verify -m x', "1")]) == []
    assert classes([call("git -C /tmp/tmpab12cd commit --no-verify -m x", "1")]) == []
    assert sf.scratch_only("cd C:\\Users\\a\\AppData\\Local\\Temp\\r && git commit --no-verify")
    assert not sf.scratch_only("cd /tmp/x && git status"), "no --no-verify, nothing to excuse"
    # A tree of the session's own is still a bypass, whatever its path reads like.
    for command in (
        "git commit --no-verify -m x",
        "cd scripts && git commit --no-verify -m x",
        "cd templates && git commit --no-verify -m x",
        "cd /tmp/x && git status; cd /ws/devkit && git push --no-verify",
    ):
        assert classes([call(command, "1")]) == ["no-verify"], command


def test_a_scratch_repository_named_by_a_variable_or_a_step_inside_it_is_still_scratch():
    """004d53f9: a probe of `--force-with-lease` set `S=` to its scratchpad, `cd "$S"`, then
    `cd a` into the clone it made there. Each step left `where` reading as no scratch path,
    so the fixture's pushes read as a bypass of the tree the session was in."""
    probe = (
        'S="C:/Users/a/AppData/Local/Temp/claude/9eed/scratchpad/gitprobe"; mkdir -p "$S"; '
        'cd "$S"; git init -q --bare remote.git; git init -q a; cd a; '
        "git remote add origin ../remote.git; git commit -q --allow-empty -m first; "
        "git push -q origin HEAD:refs/heads/main; "
        "git push --quiet --no-verify --force-with-lease=refs/devkit/claim/x: origin x; "
        "echo rc=$?"
    )
    assert sf.scratch_only(probe)
    assert classes([call(probe, "1")]) == []
    assert sf.scratch_only("S=/tmp/x; git -C $S commit --no-verify -m x")
    assert sf.scratch_only("cd /tmp/x; git -C a/b commit --no-verify -m x")
    assert sf.scratch_only("cd ${S:-x}; cd /tmp/x; git push --no-verify")
    scratch = "C:/Users/a/AppData/Local/Temp/x"
    assert sf.entered(scratch, "a") == f"{scratch}/a"
    # 6c15f5c6: PowerShell's spelling of the step in is the same step.
    probe = (
        "Set-Location C:\\Users\\a\\.claude\\jobs\\6ea705ad\\tmp\\probe; "
        'git commit -q --no-verify -am "probe"; git push -q -u origin probe/x'
    )
    assert classes([call(probe, "1")]) == []
    assert sf.scratch_only("Set-Location -LiteralPath /tmp/x; git commit --no-verify -m x")
    assert sf.scratch_only("sl /tmp/x; git commit --no-verify -m x")
    assert not sf.scratch_only("Set-Location /ws/devkit; git commit --no-verify -m x")
    assert not sf.scratch_only("Set-Location /tmp/x; Set-Location /ws; git commit --no-verify")
    # 0d2ce376: a step taken in a subshell is the same step, and ends with the subshell.
    probe = (
        "T=C:/Users/a/.claude/jobs/9751047a/tmp; export PYTHONUTF8=1; "
        "(cd $T/ws/ibkr_trader && git -c user.name=qa commit -qam 'Read (all) of it' && "
        "git push -q --no-verify origin HEAD:main; git status -sb | head -2); rm -r $T/ws/x"
    )
    assert classes([call(probe, "1")]) == []
    assert sf.scratch_only("(cd /tmp/x && y=$(git rev-parse HEAD) && git push --no-verify)")
    assert sf.scratch_only("cd /tmp/x; (cd /ws/devkit); git push --no-verify")
    assert not sf.scratch_only("(cd /tmp/x && git status); git push --no-verify")
    assert not sf.scratch_only("(cd /tmp/x; (cd a)); git push --no-verify")
    assert not sf.scratch_only("(cd /ws/devkit && git push --no-verify)")
    # Out of the scratch tree, by whatever spelling, is the tree the session was in.
    assert sf.entered(scratch, "/ws/devkit") == "/ws/devkit"
    assert sf.entered(scratch, "../../ws") == "../../ws"
    assert sf.entered("/ws/devkit", "a") == "a"
    for command in (
        "cd /tmp/x; cd ../../ws/devkit; git push --no-verify",
        "cd /tmp/x; cd $REPO; git push --no-verify",
        "cd /tmp/x; cd C:/ws/devkit; git push --no-verify",
        'S=/ws/devkit; cd /tmp/x; cd "$S"; git push --no-verify',
        "S=/tmp/x; S=/ws/devkit; cd $S; git push --no-verify",
        "cd $S; git push --no-verify",
    ):
        assert classes([call(command, "1")]) == ["no-verify"], command


def test_a_no_verify_push_of_claim_refs_alone_is_not_a_bypass():
    """8d22c032: a session cleared a PC's stale failed/handed claims with `git push
    --no-verify` of `:refs/devkit/...` deletions, computed in a PowerShell loop. A claim
    ref is no branch and no tag, so the pre-push policy reads nothing of it, and
    `job_claims._push` sends one the same way."""
    clearing = (
        "$targets = @(\n  @('devkit', 'd8e29a792d4a'), @('d2-trader', '0dc6ec366053')\n)\n"
        "foreach ($t in $targets) {\n"
        '  $url = "https://github.com/o/$($t[0]).git"\n'
        '  $refs = @("refs/devkit/failed/$($t[1])/pc-a", "refs/devkit/handed/$($t[1])/pc-a")\n'
        '  $present = git ls-remote $url @refs | ForEach-Object { $_.Split("`t")[1] }\n'
        "  if ($present) { git push --no-verify --quiet $url "
        '($present | ForEach-Object { ":$_" }) 2>&1; "$($t[0]): reset" }\n}'
    )
    assert sf.claims_only(clearing)
    assert classes([call(clearing, "0")]) == []
    assert sf.claims_only("git push --no-verify origin :refs/devkit/done/abc/pc-a")
    assert sf.claims_only("git push -q --no-verify origin refs/devkit/a refs/devkit/b")
    assert not sf.claims_only("git status"), "no --no-verify, nothing to excuse"
    # Anything a hook does read is still a bypass, beside a claim or not.
    for command in (
        "git push --no-verify origin main",
        "git push --no-verify origin $branch",
        "git push --no-verify origin refs/devkit/a main",
        "git push --no-verify origin refs/devkit/a refs/heads/main",
        "git push --no-verify origin refs/devkit/a refs/tags/v1.0.0",
        "git push --no-verify origin $r; git ls-remote origin refs/heads/main",
        "git commit --no-verify -m x; git push origin :refs/devkit/a",
    ):
        assert not sf.claims_only(command), command
        assert classes([call(command, "0")]) == ["no-verify"], command


def test_a_no_verify_commit_the_same_call_takes_back_is_not_a_bypass():
    """ded3ca52: a session carried a dirty tree over a rebase in a WIP commit -- the exact
    call -- since the stash stack is shared. The commit never outlived its call, so no
    hook guarded anything it skipped."""
    carried = (
        'git add -A; git commit -q -m "WIP e2e missing tier" --no-verify; '
        "git rebase origin/main 2>&1 | Select-Object -Last 3; git log --oneline -3; "
        "git reset --soft HEAD~1; git reset -q; git status --short"
    )
    assert classes([call(carried, "1")]) == []
    for undo in ("git reset HEAD^", "git reset -q --soft HEAD~", "git reset --mixed @~1"):
        assert sf.taken_back(f"git commit --no-verify -m wip && {undo}"), undo
    assert sf.taken_back(
        "git commit --no-verify -m a; git commit --no-verify -m b; git reset HEAD~2"
    )
    for command in (
        "git commit --no-verify -m x",
        "git reset HEAD~1; git commit --no-verify -m x",
        "git commit --no-verify -m wip; git push; git reset --soft HEAD~1",
        "git commit --no-verify -m wip; git commit -m real; git reset --soft HEAD~1",
        "git push --no-verify; git reset --soft HEAD~1",
        "git merge --no-verify topic; git reset --soft HEAD~1",
    ):
        assert classes([call(command, "1")]) == ["no-verify"], command
    assert not sf.taken_back("git status"), "no --no-verify, nothing to excuse"


def test_the_prescribed_wait_and_a_sleep_in_source_text_are_not_polls():
    """`gh pr checks --watch` is the one wait the engineering rule prescribes, and a
    test written through a heredoc naming `sleep 99` is text, not a command -- the
    first live harvest filed both."""
    assert classes([call("gh pr checks 5 --watch --fail-fast", "1")]) == []
    heredoc = 'cat >> t.py <<\'EOF\'\n    chunk = call("sleep 99", "1")\nEOF'
    assert "poll" not in classes([call(heredoc, "1")])
    # 44a5ff19: one settle so the checks exist before that same blocking wait is a single
    # call, not a loop -- `--watch` right after a push reports no checks and returns.
    settle = "sleep 20; gh pr checks 411 --watch --fail-fast > logs/c.out 2>&1; tail -8 logs/c.out"
    assert classes([call(settle, "1")]) == []
    assert classes([call("sleep 120 && gh pr checks 5", "1")]) == ["poll"], "no --watch"


def test_one_settle_before_reading_a_fresh_runs_is_the_ask_again_not_a_poll():
    """27094d17: `sleep 20; gh run list --branch x` found the run a push had just started,
    then watched it in the background -- one ask after a push's first seconds, which the
    evidence file prescribes, filed as the poll group's tenth recurrence. The rule puts
    the waste at the second identical poll, so the second settle is still filed."""
    settle = (
        "sleep 20; gh run list --repo alexandrec90/devkit --branch agent/collectors-oneoff-1013 "
        "--limit 3 --json databaseId,status,name --jq '.[]|[.databaseId,.status,.name]|@tsv'"
    )
    assert classes([call(settle, "1")]) == []
    assert classes([call(settle, "1"), call(settle, "2")]) == ["poll"], "the second is a poll"
    for read in ("gh pr view 649 --json state", "gh run watch 3845", "gh pr checks 5"):
        assert classes([call(f"sleep 15 && {read}", "1")]) == [], read
    # Longer than a run takes to attach is a wait; and a settle before anything else is not
    # one before reading a run.
    assert classes([call("sleep 31; gh run list --branch x", "1")]) == ["poll"]
    assert classes([call("sleep 20; tail -5 logs/run.out", "1")]) == ["poll"]
    assert sf.settles("cd x && sleep 30 && gh run view 1 --log-failed")
    assert not sf.settles("sleep 20; gh pr create --fill"), "creating is not reading a run"
    assert not sf.settles("gh run list; sleep 20"), "the sleep must come before the read"


REMOTE_READ = (
    'sleep 15; ssh -o ConnectTimeout=15 alexa@desktop-900mt6f "powershell -NoProfile -Command '
    '\\"Get-Content C:\\Windows\\Temp\\ts-unatt.txt\\"" 2>&1 | grep -v -e WARNING'
)


def test_one_wait_then_one_read_of_another_host_is_asking_once_not_a_poll():
    """5c0a088a: a person's session started a task on another PC, then `sleep 15; ssh ...`
    read what it wrote, once. Filed 23 times over one long transcript, each fix retiring a
    line while the next fired. The same read asked again is still the poll."""
    restart = 'sleep 25; ssh alexa@desktop-900mt6f "tailscale status --self"'
    assert classes([call(REMOTE_READ, "1"), call(restart, "2")]) == []
    assert classes([call(REMOTE_READ, "1"), call(REMOTE_READ, "2")]) == ["poll"]


def test_one_minute_for_a_remote_stack_to_start_is_still_asking_once():
    """ac8b347c: a QA session ran `docker compose up -d` on another PC, then one
    `sleep 60; ssh ... "docker ps; ...; curl .../api/release"` to read the stack it had
    started. One wait and one read is asking once, however long a stack takes to come
    up; the gh settle's 30 s is how long a run takes to attach, not a stack to boot."""
    stack = (
        'sleep 60; ssh -o ConnectTimeout=10 desktop-ml5f3pj "docker ps --filter name=d2-trader;'
        ' curl.exe -s http://127.0.0.1:8010/api/release" 2>&1 | grep -v "At line"'
    )
    assert classes([call(stack, "1")]) == []
    assert classes([call(stack, "1"), call(stack, "2")]) == ["poll"], "the same read again"
    assert classes([call("sleep 60; gh run list --branch x", "1")]) == ["poll"]


def test_settle_read_is_one_bounded_sleep_then_one_outside_read():
    assert sf.settle_read(REMOTE_READ) is not None
    assert sf.settle_read("sleep 20 && curl -s http://localhost:8080/health") == (
        "curl -s http://localhost:8080/health"
    )
    assert sf.settle_read(f"sleep {sf.READ_ONCE_MAX}; ssh h true") == "ssh h true"
    past = f"sleep {sf.READ_ONCE_MAX + 1}; ssh h true"
    assert sf.settle_read(past) is None, "past READ_ONCE_MAX it is a wait"
    gh = f"sleep {sf.SETTLE_MAX + 1}; gh pr view 5"
    assert sf.settle_read(gh) is None, "a gh read keeps SETTLE_MAX"
    assert sf.settle_read("sleep 20; tail -5 logs/run.out") is None, "its own notice says that"
    assert sf.settle_read("ssh h true; sleep 20") is None, "the sleep comes first"
    assert sf.settle_read("sleep 10; ssh h 'sleep 5; cat x'") is None, "a second wait"
    loop = "sleep 20; for i in $(seq 1 9); do ssh h true; done"
    assert sf.settle_read(loop) is None, "a loop"
    assert sf.settle_read("echo hi") is None


LEFT_BEHIND = (
    'sleep 45; cd "$CLAUDE_JOB_DIR/tmp/clone"; git worktree list --porcelain | '
    "grep -c '^worktree.*local-'; git worktree list --porcelain | grep locked; "
    'powershell -NoProfile -Command "@(Get-CimInstance Win32_Process | ? { \\$_.Name -eq '
    "'cmd.exe' -and \\$_.CommandLine -match 'qa-client-up' }) | % { \\$_.ProcessId }\""
)


def test_one_wait_then_one_look_at_what_the_session_left_running_is_not_a_poll():
    """8e503a7f: a QA session closed eleven tabs mid-start, gave the app 45 s to clean up,
    and asked git and Windows once what was left. No notice says a lock was released. The
    group's fifth shape: each fix had named one more program a session may ask."""
    assert classes([call(LEFT_BEHIND, "1")]) == []
    assert classes([call(LEFT_BEHIND, "1"), call(LEFT_BEHIND, "2")]) == ["poll"], "asked again"


def test_settle_read_judges_what_is_asked_and_not_which_program_asks():
    for command in (
        "sleep 60; python qa.py tabs",
        "python qa.py close 3; sleep 20; git worktree list | grep locked",
        "cd x && sleep 20 && cd y && nvidia-smi",
        "app new\nsleep 60\napp tabs",
    ):
        assert sf.settle_read(command) is not None, command
        assert classes([call(command, "1"), call(command, "2")]) == ["poll"], command
    for command, why in (
        ("sleep 60", "it asks nothing"),
        ("sleep 60; echo done; date", "nor does this"),
        ("sleep 20; cd logs; tail -5 run.out", "a file, whose writer is noticed"),
        ("sleep 20; python qa.py tabs; cat run.out", "a file beside another question"),
        ("sleep 60; cd x; gh run view 9", "a gh read keeps SETTLE_MAX"),
        ("python qa.py tabs; sleep 20; python qa.py tabs", "one question asked twice"),
        ("python qa.py new; sleep 20; python qa.py tabs; sleep 20; app", "a second wait"),
        ("for i in 1 2; do sleep 20; python qa.py tabs; done", "a loop"),
        ("echo 'x; sleep 20; app'", "a sleep in quoted text"),
    ):
        assert sf.settle_read(command) is None, why


EACH_DASHBOARD = (
    "sleep 40; for p in 8010 8001 8765 8002 8790 8791 5180; do curl -s -m 10 "
    "http://127.0.0.1:$p/.devkit-gateway/wake | cut -c1-330 & done; wait"
)


def test_one_wait_then_one_read_of_each_of_several_things_is_asking_once():
    """bf233b75: a session loaded seven dashboards, gave them 40 s to wake, and asked each
    once. A `for` over named items that does not sleep is that many questions, not a wait."""
    assert classes([call(EACH_DASHBOARD, "1")]) == []
    assert classes([call(EACH_DASHBOARD, "1"), call(EACH_DASHBOARD, "2")]) == ["poll"]
    others = EACH_DASHBOARD.replace("8010 8001 8765", "9010 9001")
    assert classes([call(EACH_DASHBOARD, "1"), call(others, "2")]) == [], "other things"
    for command, why in (
        ("sleep 20; for f in a b; do tail -5 $f; done", "files, whose writers are noticed"),
        ("sleep 60; for n in 1291 1275; do gh run view $n; done", "a gh read keeps SETTLE_MAX"),
        ("sleep 20; for i in 1 2 3; do curl -s x/$i; done", "a counter repeats one check"),
        ("sleep 20; for p in a b; do curl -s x; done", "the body never uses the item"),
        ("for p in a b; do curl $p; sleep 20; curl $p/x; done", "the loop repeats the sleep"),
        ("for p in a b; do curl $p; done; sleep 20; for p in a b; do curl $p; done", "twice"),
    ):
        assert sf.settle_read(command) is None, why


def test_a_pause_per_port_paces_distinct_runs_though_ports_are_numbers():
    """The same session's next call, which the row's fix would have left to file."""
    each = (
        'for p in 8010 8001 8765; do (curl -s http://127.0.0.1:$p/; sleep 35; echo "$p '
        '$(curl -s http://127.0.0.1:$p/.devkit-gateway/wake)") & done; wait'
    )
    assert classes([call(each, "1")]) == []
    for counted in ("1 2 3", "0 1", "10 20 30", "3 2 1"):
        assert not sf.paced(f"for i in {counted}; do curl x/$i; sleep 30; done"), counted


def test_statements_splits_as_the_shell_does_and_keeps_quoted_text():
    assert sf.statements("a 'x; y' && b | c; \nd") == ["a 'x; y'", "b | c", "d"]
    assert sf.statements(" ;; ") == []


SERVING = "Command running in background with ID: b9jrplscp. Output is being written to: x.output"
READY_WAIT = (
    'cd "$CLAUDE_JOB_DIR/tmp" && P=C:/w/.venv/Scripts/python.exe\n'
    "until $P qa.py tabs >/dev/null 2>&1 && QA_PORT=9392 $P qa.py tabs >/dev/null 2>&1 "
    "|| [ $SECONDS -gt 60 ]; do sleep 1; done\n"
    '$P qa.py new "$V" claude 1; sleep 1; $P qa.py new "$V" local 1\n'
    "sleep 12; $P qa.py tabs; for x in 2 3; do QA_PORT=939$x $P qa.py tabs; done"
)


def test_one_bounded_wait_for_a_server_the_session_started_is_not_a_poll():
    """92c3977b: a QA session backgrounded three app windows, waited in one call for them
    to answer, giving up at 60 s, and went on to use them. No notice says a server is up."""
    started = [call("python qa.py launch", "1"), result(SERVING, "1", error=False)]
    assert classes([*started, call(READY_WAIT, "2")]) == []
    again = [*started, call(READY_WAIT, "2"), call(READY_WAIT, "3")]
    assert classes(again) == ["poll"], "the same wait asked again"
    assert classes([call(READY_WAIT, "2")]) == ["poll"], "it started nothing to wait for"


def test_ready_wait_is_one_loop_that_gives_up_then_the_work():
    up = "curl -sf localhost:9/health"
    bound = "|| [ $SECONDS -gt 60 ]"
    assert sf.ready_wait(f"until {up} {bound}; do sleep 2; done; run it") == f"{up} {bound}"
    for command, why in (
        (f"until {up}; do sleep 2; done; run it", "nothing ends it"),
        (f"until {up} || [ $SECONDS -gt 900 ]; do sleep 2; done; run it", "too long"),
        (f"until {up} {bound}; do sleep 2; done", "a wait and no work"),
        (f"until {up} {bound}; do sleep 2; done; sleep 61; run it", "the sleeps add up"),
        (f"until grep -q ok x.log {bound}; do sleep 2; done; run it", "a file: noticed"),
        (f"while ! {up}; do sleep 2; done; run it", "no until loop"),
        (f"until {up} {bound}; do sleep 2; done; for i in 1 2; do x; sleep 5; done", "two waits"),
        ("echo hi", "no wait"),
    ):
        assert sf.ready_wait(command) is None, why


# d47be7f1, a tvshell session's call: quit Kodi, swap an add-on, start Kodi, use it.
RESTARTED = (
    "python -m tvshell.kodi rpc Input.Back >/dev/null; sleep 1; "
    "python -m tvshell.kodi rpc Application.Quit\n"
    "for i in $(seq 25); do tasklist | grep -qi kodi.exe || break; sleep 1; done; "
    "tasklist | grep -i kodi && exit 1\n"
    'mv "$A/plugin.video.amazon-test" "$S/amazon-1.2.4"\n'
    '"/c/Program Files/Kodi/kodi.exe" >/dev/null 2>&1 &\n'
    "for i in $(seq 30); do python -m tvshell.kodi rpc JSONRPC.Ping >/dev/null 2>&1 && break; "
    "sleep 1; done; sleep 3\n"
    'python -m tvshell.kodi builtin "ActivateWindow(Videos)"; sleep 10\n'
    "python -m tvshell.kodi rpc GUI.GetProperties"
)


def test_a_program_restarted_and_used_in_one_call_is_not_a_poll():
    """d47be7f1: the session waited for the Kodi it had just quit to be gone, then for the
    one it had just started to answer, each in a loop that counts its tries, 69 s at most.
    Nothing would have notified it of either."""
    assert classes([call(RESTARTED, "1")]) == []
    assert classes([call(RESTARTED, "1"), call(RESTARTED, "2")]) == ["poll"], "asked again"
    waited_only = RESTARTED.replace(" 2>&1 &\n", " 2>&1\n")
    assert classes([call(waited_only, "1")]) == ["poll"], "it started nothing to wait for"


def test_ready_wait_reads_a_loop_that_counts_its_tries():
    up = "curl -sf localhost:9/health"
    for words in ("$(seq 20)", "$(seq 1 20)", "{1..20}"):
        assert sf.ready_wait(f"for i in {words}; do {up} && break; sleep 2; done; run it") == up
    for command, why in (
        (f"for i in $(seq 90); do {up} && break; sleep 2; done; run it", "too long"),
        (f"for i in $(seq 20); do {up}; sleep 2; done; run it", "it never stops early"),
        (f"for i in $(seq 20); do {up} && break; sleep 2; done", "a wait and no work"),
        ("for i in $(seq 9); do grep -q ok x.log && break; sleep 2; done; run it", "a file"),
        ("for i in $(seq 9); do gh run view 9 && break; sleep 2; done; run it", "GitHub"),
        (
            f"for i in $(seq 40); do {up} && break; sleep 2; done; "
            f"for i in $(seq 40); do {up} && break; sleep 2; done; run it",
            "one after the other, they add up",
        ),
    ):
        assert sf.ready_wait(command) is None, why


# a2f25b84, a homelab session's call: start a container, wait inside it, read its log.
CONTAINER_STARTED = (
    "V=abs3-rehearsal; docker volume create $V-config >/dev/null\n"
    "docker run -d --name $V-v2 --user 1000:1000 -v $V-config:/config "
    "ghcr.io/advplyr/audiobookshelf:2.39.0\n"
)
CONTAINER_WAIT = (
    "MSYS_NO_PATHCONV=1 docker exec $V-v2 sh -c 'i=0; until wget -qO- http://127.0.0.1/status "
    "|| wget -qO- http://127.0.0.1/audiobookshelf/status || [ $i -gt 25 ]; do i=$((i+1)); "
    "sleep 1; done'; docker logs $V-v2 | tail -30"
)


def test_one_bounded_wait_for_a_container_the_session_started_is_not_a_poll():
    """a2f25b84: `docker run -d` returns before the server answers and nothing says when it
    does; the wait gave up after 26 tries, inside the container's own `sh -c`."""
    both = CONTAINER_STARTED + CONTAINER_WAIT
    assert classes([call(both, "1")]) == []
    assert classes([call(CONTAINER_STARTED, "1"), call(CONTAINER_WAIT, "2")]) == [], "two calls"
    assert classes([call(both, "1"), call(CONTAINER_WAIT, "2")]) == ["poll"], "asked again"
    assert classes([call(CONTAINER_WAIT, "1")]) == ["poll"], "it started nothing to wait for"
    endless = both.replace(" || [ $i -gt 25 ]", "")
    assert classes([call(endless, "1")]) == ["poll"], "nothing ends it"


def test_ready_wait_reads_an_until_loop_that_counts_its_tries():
    up = "curl -sf localhost:9/health"
    step = "i=$((i+1)); sleep 2"
    for command in (
        f"until {up} || [ $i -gt 20 ]; do {step}; done; run it",
        f'until [ "$i" -ge 20 ] || {up}; do {step}; done; run it',
        f"until {up} || [ $i -ge 20 ]; do sleep 2; ((i++)); done; run it",
        f'ssh h bash -c "until {up} || [ $i -ge 20 ]; do {step}; done"; run it',
    ):
        assert sf.ready_wait(command) == up, command
    for command, why in (
        (f"until {up} || [ $i -ge 90 ]; do {step}; done; run it", "too long"),
        (f"until {up} || [ $i -ge 20 ]; do sleep 2; done; run it", "it never counts"),
        (f"until {up} && [ $i -ge 20 ]; do {step}; done; run it", "the count is no way out"),
        (f"until {up} || [ $i -ge 20 ]; do {step}; done", "a wait and no work"),
        (f"sh -c 'until {up} || [ $i -ge 20 ]; do {step}; done'", "no work, in a shell"),
        (f"until [ -s x.log ] || [ $i -ge 20 ]; do {step}; done; run it", "a file"),
        (f"until gh run view 9 || [ $i -ge 20 ]; do {step}; done; run it", "GitHub"),
    ):
        assert sf.ready_wait(command) is None, why


def test_in_one_shell_opens_what_sh_is_handed_and_moves_nothing():
    for command, opened in (
        ("docker exec x sh -c 'a; b'; c", "docker exec x sh -c ;a; b ; c"),
        ('bash -lc "a \\"b\\"" && c', 'bash -lc ;a \\"b\\"  && c'),
        ("sh -c ''", "sh -c ; "),
        ("echo 'a; b'", "echo 'a; b'"),
    ):
        assert sf.in_one_shell(command) == opened
        assert len(opened) == len(command)


@pytest.mark.parametrize(
    ("command", "starts"),
    [
        ("docker run -d --name x img", True),
        ("docker run --name x -itd img", True),
        ("docker compose -f a.yaml up -d web", True),
        ("docker compose up --wait --detach", True),
        ("docker restart web", True),
        ("docker compose start web", True),
        ("docker run --rm img ls -d /x | cat", True),  # no telling whose `-d` it is
        ("docker run --rm img ls", False),
        ("docker compose up; ls -d x", False),
        ("docker logs web", False),
    ],
)
def test_starts_service_finds_what_docker_leaves_running(command, starts):
    assert bool(sf.STARTS_SERVICE.search(command)) is starts


READY_WAIT_EACH = (
    'Q="sh C:/j/tmp/q.sh"; for r in A B C; do until $Q $r tabs >/dev/null 2>&1 '
    "|| [ $SECONDS -gt 70 ]; do sleep 1; done; done; V='C:\\w'\n"
    '$Q A new "$V\\\\d2r-tools" claude 1; $Q C new "$V\\\\photolab" local 1; sleep 10\n'
    "for r in A B C; do $Q $r tabs; done; git worktree list --porcelain | tail -5"
)


def test_one_bounded_wait_for_each_server_the_session_started_is_not_a_poll():
    """f9900fd1: the same QA wait, its `until` inside a `for` over the three windows.
    `$SECONDS` is the call's own clock, so one 70 s bound covers all three."""
    started = [call("sh q.sh A launch", "1"), result(SERVING, "1", error=False)]
    assert classes([*started, call(READY_WAIT_EACH, "2")]) == []
    again = [*started, call(READY_WAIT_EACH, "2"), call(READY_WAIT_EACH, "3")]
    assert classes(again) == ["poll"], "the same wait asked again"


def test_ready_wait_reads_several_loops_on_the_calls_one_clock():
    def until(port: int, bound: int = 60) -> str:
        return f"until curl -sf :{port} || [ $SECONDS -gt {bound} ]; do sleep 2; done"

    assert sf.ready_wait(f"{until(1)}; {until(2, 90)}; run it"), "the longest bound is the wait"
    assert sf.ready_wait(f"for p in 1 2; do {until(1)}; run $p; done"), "work inside the for"
    for command, why in (
        (f"{until(1)}; {until(2, 900)}; run it", "one of them is too long"),
        (f"{until(1)}; until curl :2; do sleep 2; done; run it", "one never gives up"),
        (f"{until(1)}; until [ -f x ] || [ $SECONDS -gt 60 ]; do sleep 2; done; x", "a file"),
        (f"for p in 1 2; do {until(1)}; done", "waits and no work"),
        (f"for p in 1 2; do {until(1)}; sleep 5; done; run it", "a sleep each pass"),
        (f"for p in 1 2; do SECONDS=0; {until(1)}; done; run it", "the clock restarts"),
    ):
        assert sf.ready_wait(command) is None, why


DRIVEN = (
    'cat C:/j/tmp/{npm,aider}.log | tail -5; cat "C:\\t\\b1.output"; Q="sh C:/j/tmp/q.sh"; '
    "$Q A new 'C:\\w\\d2r-tools' claude 1; for t in 6dbb14 d74997; do $Q A type $t "
    "'Reply only: hello'; done; sleep 12; $Q A new 'C:\\w\\d2r-tools' claude 1 ; sleep 8; "
    "$Q A tabs; $Q A screen 6dbb14 | tail -12\n"
    "python - <<'E'\nimport json\nfor l in open(p,encoding='utf8'):\n    d=json.loads(l)\nE"
)


def test_a_pause_between_a_sessions_own_steps_on_its_server_is_not_a_poll():
    """2eff8572: a QA session typed into two tabs of the window it had launched, gave them
    12 s, opened a third and read the screen. Each pause follows its own step and no
    notice ends one; the wait group's fourth shape, with no `until` in it."""
    started = [call("sh q.sh A launch", "1"), result(SERVING, "1", error=False)]
    assert classes([*started, call(DRIVEN, "2")]) == []
    assert classes([*started, call(DRIVEN, "2"), call(DRIVEN, "3")]) == ["poll"], "asked again"
    assert classes([call(DRIVEN, "2")]) == ["poll"], "it started nothing to drive"


def test_driven_pauses_is_a_different_step_on_one_program_after_each_sleep():
    assert sf.driven_pauses("qa type 1 hi 2>&1; sleep 12; qa tabs 2>&1") is not None
    assert sf.driven_pauses("python qa.py new\nsleep 60\npython qa.py tabs") is not None
    for command, why in (
        ("qa type 1 hi; qa tabs", "no pause"),
        ("sleep 12; qa tabs", "no step before it"),
        ("qa type 1 hi; sleep 12", "no step after it"),
        ("qa tabs; sleep 12; qa tabs", "one check, asked again"),
        ("qa tabs; qa screen; sleep 12; qa tabs; qa screen", "two checks, asked again"),
        ("qa new; sleep 12; qa tabs; sleep 12; qa tabs", "the last pause repeats the check"),
        ("qa new; sleep 90; qa type; sleep 90; qa tabs", "the pauses add up"),
        ("for i in 1 2; do qa new; sleep 12; qa tabs; done", "a loop repeats it"),
        ("python qa.py new; sleep 12; python other.py", "another program"),
        ("cat a.log; sleep 30; cat b.log", "a file: its writer is noticed"),
        ("gh pr view 9; sleep 30; gh pr checks 9", "a gate, which has a notice"),
        ("echo a; sleep 30; echo b", "no program"),
        ("qa new; sleep 12; qa run 'sleep 5'", "a pause it cannot see into"),
    ):
        assert sf.driven_pauses(command) is None, why


SAMPLED = (
    "I=timescale/timescaledb:2.17.2-pg16\n"
    "MSYS_NO_PATHCONV=1 docker run --rm --network host --entrypoint sh $I -c "
    "'cat /proc/net/dev | sort -k2 -n | tail -3; sleep 10; "
    "cat /proc/net/dev | sort -k2 -n| tail -3'\n"
    "MSYS_NO_PATHCONV=1 docker run --rm --privileged --pid host --entrypoint sh $I -c "
    "'D=$(ls -d /proc/1/root/var/lib/docker/ingest 2>/dev/null); echo $D; du -sk $D/*; "
    "sleep 8; echo; du -sk $D/*'"
)


def test_a_counter_read_on_both_sides_of_a_sleep_is_a_rate_not_a_poll():
    """610aab77: a session whose image pull showed no progress read the network counters
    and the pull's folder 10 s apart. The difference of the two readings was the answer
    (0.5 MB/s, slow and not stuck), and no notice gives a rate."""
    assert classes([call(SAMPLED, "1")]) == []
    assert classes([call(SAMPLED, "1"), call(SAMPLED, "2")]) == ["poll"], "sampled again"


def test_sampled_rate_is_one_counter_read_either_side_of_each_sleep():
    assert sf.sampled_rate("du -sk d; sleep 30; du -sk d") is not None
    assert sf.sampled_rate('ssh h "cat /proc/diskstats; sleep 9; cat /proc/diskstats"') is not None
    for command, why in (
        ("du -sk d; du -sk d", "no sleep"),
        ("sleep 30; du -sk d", "one reading"),
        ("du -sk d; sleep 30", "one reading"),
        ("du -sk d; sleep 30; du -sk e", "two things"),
        ("du -sk d; sleep 130; du -sk d", "too long"),
        ("du -sk d; sleep 70; du -sk d; sleep 70; du -sk d", "the sleeps add up"),
        ("tail -5 a.log; sleep 30; tail -5 a.log", "a file: its writer is noticed"),
        ("gh pr checks 9; sleep 30; gh pr checks 9", "a gate, which has a notice"),
        ("qa tabs; sleep 12; qa tabs", "a state, not an amount"),
        ("du -sk d; sleep 9; du -sk d; sleep 30; tail a.log", "a second wait"),
        ("while true; do du -sk d; sleep 30; du -sk d; done", "a loop"),
    ):
        assert sf.sampled_rate(command) is None, why


def test_a_backgrounded_wait_is_one_call_and_its_notice_not_a_poll():
    """The supervisor's `until [ -f done ]; do sleep 60; done` on a detached run, and a
    fixer's one `sleep 25; claude agents` probe, both run in the background: one call and
    a completion notice, the shape the engineering rule prescribes for a long wait."""
    loop = "until [ -f logs/supervise-run.done ]; do sleep 60; done; cat logs/run.out"
    block = {
        "type": "tool_use",
        "id": "1",
        "name": "Bash",
        "input": {"command": loop, "run_in_background": True},
    }
    backgrounded = {"type": "assistant", "message": {"content": [block]}}
    assert classes([backgrounded]) == []
    assert classes([call(loop, "1")]) == ["poll"], "in the foreground it holds the turn"


LOOK = 'sleep 45; cat "$CLAUDE_JOB_DIR/tmp/awake.out"; date'
LOOK_JOB = 'cd "$CLAUDE_JOB_DIR/tmp" && python awake_probe.py > awake.out 2>&1; tail -40 awake.out'


def looked(
    *looks: str, job: str = LOOK_JOB, notice: str = "", answer: str = "", returned: str = ""
) -> list[str]:
    """`classes` of a session that backgrounded `job` at 09:40:26, made each of `looks` in
    the same second, had `answer` to each at `returned` (an error where that is unset), and
    was told the job had ended at `notice`, if it was."""
    began = "2026-12-24T09:40:26Z"
    given = {"command": job, "run_in_background": True}
    block = {"type": "tool_use", "id": "job", "name": "Bash", "input": given}
    rows = [{"type": "assistant", "message": {"content": [block]}, "timestamp": began}]
    rows.append({**result(BACKGROUNDED, "job", error=False), "timestamp": began})
    for n, look in enumerate(looks):
        rows.append({**call(look, f"look{n}"), "timestamp": began})
        if answer:
            stamp = {"timestamp": returned} if returned else {}
            rows.append({**result(answer, f"look{n}", error=not returned), **stamp})
    if notice:
        said = "<task-notification>\n<tool-use-id>job</tool-use-id>\n</task-notification>"
        rows.append(user(said, timestamp=notice))
    events = st.events(Path("x.jsonl"), tuple(enumerate(rows, 1)))
    return sorted(cls for cls, _, _ in sf.detect(events))


def test_one_look_at_a_running_jobs_own_output_is_asking_once_not_a_poll():
    """27df86fd: a QA session backgrounded a 14-minute probe and looked at its output once,
    45 s in, to see that it had started. The notice that would have told it came 13 minutes
    later. The second look at the same job is the poll."""
    late = "2026-12-24T09:54:42Z"
    assert looked(LOOK, notice=late) == []
    assert looked(LOOK) == [], "still running when the transcript was read"
    assert looked("sleep 30; tail -5 C:/T/tasks/bfv3i82di.output", notice=late) == []
    assert looked(LOOK, LOOK, notice=late) == ["poll"], "the second look"


def test_a_look_that_only_waited_for_the_job_to_end_is_still_a_poll():
    """What 6769612a and e6ab6b5a were about: a run that ends within moments of the sleep
    was being waited for, and its notice was the wait."""
    assert looked(LOOK, notice="2026-12-24T09:41:30Z") == ["poll"]
    assert looked(LOOK, notice="unreadable") == ["poll"], "no time to excuse it by"


def test_a_sleep_that_is_no_look_at_a_running_job_is_still_a_poll():
    assert looked(LOOK, job="python other.py > other.out") == ["poll"], "not that job's file"
    assert looked("sleep 121; cat awake.out") == ["poll"], "longer than one look"
    assert looked("sleep 45; cat awake.out; sleep 45; cat awake.out") == ["poll"]
    assert looked("until grep -q x awake.out; do sleep 5; done") == ["poll"]
    assert classes([call(LOOK, "1")]) == ["poll"], "it started nothing"


# 87fb94fa, a QA session's call, trimmed: the gateway it backgrounded writes a log of its
# own, which says when it listens.
GATEWAY = "cd C:/j/tmp/qa && C:/Python314/python.exe gateway.py > gateway.out 2>&1"
LISTENING = (
    'cd C:/j/tmp/qa && until grep -q "sprite-arena: listening" devkit/logs/dashboards.log '
    "2>/dev/null || [ $SECONDS -gt 20 ]; do sleep 0.5; done; cat gateway.out; "
    "curl -s -m 20 -i http://127.0.0.1:19010/api/x; timeout 115 node drive.mjs"
)


def test_one_bounded_wait_for_a_running_servers_ready_line_is_not_a_poll():
    """87fb94fa: a server's notice comes when it stops, so nothing but its log says it is
    up, and Claude Code's own words allow reading "a server's ready line"."""
    returned = "2026-12-24T09:41:53Z"

    def waited(*waits: str, notice: str = "", job: str = GATEWAY) -> list[str]:
        return looked(*waits, job=job, answer="HTTP/1.1 503", returned=returned, notice=notice)

    late = "2026-12-24T10:00:48Z"
    assert waited(LISTENING) == [], "still running when the transcript was read"
    assert waited(LISTENING, notice=late) == []
    other = LISTENING.replace("sprite-arena: listening", "qa-b: listening")
    assert waited(LISTENING, other, notice=late) == [], "another line is another question"
    assert waited(LISTENING, LISTENING, notice=late) == ["poll"], "the same wait again"
    counted = "for i in $(seq 20); do grep -q ready gateway.out && break; sleep 1; done; run it"
    assert waited(counted, notice=late) == [], "bounded by its tries"


def test_a_wait_on_a_file_that_a_finished_job_wrote_is_still_a_poll():
    returned = "2026-12-24T09:41:53Z"

    def waited(wait: str, notice: str = "", job: str = GATEWAY) -> list[str]:
        return looked(wait, job=job, answer="ok", returned=returned, notice=notice)

    assert waited(LISTENING, "2026-12-24T09:41:54Z") == ["poll"], "the job's notice was the wait"
    assert waited(LISTENING, "2026-12-24T09:41:00Z") == ["poll"], "it ended while the call ran"
    assert looked(LISTENING, job=GATEWAY, notice="2026-12-24T09:41:00Z") == ["poll"], "no result"
    assert classes([call(LISTENING, "1")]) == ["poll"], "it started nothing"
    for wait, why in (
        (LISTENING.replace(" || [ $SECONDS -gt 20 ]", ""), "nothing ends it"),
        (LISTENING.replace("-gt 20", "-gt 900"), "too long"),
        (LISTENING.split("; cat gateway.out")[0], "a wait and no work"),
        (
            'until [ -n "$(gh run list -L 1)" ] || [ $SECONDS -gt 60 ]; do sleep 5; done; run it',
            "GitHub, which no job here writes",
        ),
    ):
        assert waited(wait) == ["poll"], why


def test_a_wait_is_judged_by_the_job_whose_file_it_reads():
    """Beside a server still up, a build's own output: the build's notice was the wait."""

    def backgrounded(command: str, call_id: str) -> list[dict]:
        row = call(command, call_id)
        row["message"]["content"][0]["input"]["run_in_background"] = True
        return [row, result(BACKGROUNDED, call_id, error=False)]

    build = backgrounded("python build.py > build.out", "build")
    server = backgrounded(GATEWAY, "server")
    wait = "until grep -q built build.out || [ $SECONDS -gt 60 ]; do sleep 2; done; tail build.out"
    ended = user("<task-notification>\n<tool-use-id>build</tool-use-id>\n</task-notification>")
    assert classes([*build, *server, call(wait, "1"), ended]) == ["poll"]
    assert classes([*build, *server, call(LISTENING, "1"), ended]) == [], "the build's end"


def test_the_parts_of_a_look_read_a_command_as_the_shell_would():
    assert sf.written_files('a > "C:/x y/one.out" 2>&1; b >> logs/two.log') == {
        "one.out",
        "two.log",
    }
    assert sf.written_files("a 2>/dev/null | tail -5") == set(), "stderr is not the output"
    assert sf.peeks_at("sleep 45; tail -5 logs/one.out", {"one.out"})
    assert not sf.peeks_at("sleep 45; tail -5 logs/one.out.old", {"one.out"})
    assert not sf.peeks_at("sleep 45; python one.out", {"one.out"}), "no reader"
    look = st.Event("call", 1, command="sleep 45; cat a", at="2026-12-24T09:00:00Z")
    assert sf.waited_out(look, "2026-12-24T09:02:45Z")
    assert not sf.waited_out(look, "2026-12-24T09:02:46Z")
    loop = replace(look, command="until grep a b; do sleep 1; done; c")
    back = "2026-12-24T09:01:00Z"
    assert sf.waited_out(loop, "2026-12-24T09:03:00Z", back), "from when the call came back"
    assert not sf.waited_out(loop, "2026-12-24T09:03:01Z", back)
    assert sf.waited_out(loop, "2026-12-24T09:30:00Z"), "a call that never came back"


def test_a_look_claude_code_refused_is_not_filed_when_its_job_ends():
    refusal = "<tool_use_error>Blocked: sleep 45 followed by: cat awake.out</tool_use_error>"
    assert looked(LOOK, answer=refusal, notice="2026-12-24T09:41:00Z") == []


STARVED_NOTICE = (
    "<task-notification>\n<task-id>b8vhnvo3r</task-id>\n<status>killed</status>\n"
    '<summary>Background command "Wait for and watch main\'s gate on #901" was stopped '
    "because the system is running low on memory</summary>\n</task-notification>"
)


def test_a_wait_after_claude_code_killed_the_backgrounded_one_for_memory_is_not_a_poll():
    """9f04f2fa, the third: the session backgrounded its wait as the rule says, Claude
    Code killed it for memory, and its next wait -- bounded, in the foreground -- was
    filed as a poll. The backgrounded shape was the one call it could not make."""
    loop = 'until [ -n "$(gh run list --limit 1)" ] || [ $SECONDS -gt 240 ]; do sleep 15; done'
    assert classes([call(loop, "1")]) == ["poll"], "with memory to spare it is still one"
    assert classes([user(STARVED_NOTICE), call(loop, "1")]) == []
    assert sf.STARVED.search(STARVED_NOTICE)


# 2d4d52ac: what Claude Code answers a foreground call it takes out of the foreground, and
# the one wait a subagent then has, since a subagent that ends its turn has returned.
MOVED = (
    "Command was moved to the background (ID: bl2dpflqw) after running for 180s. Output is "
    "being written to: C:\\T\\tasks\\bl2dpflqw.output. You will be notified when it completes."
)
WAIT_ON_MOVED = (
    'F="C:/T/tasks/bl2dpflqw.output"; until grep -qE "[0-9]+ passed" "$F"; do sleep 2; done; '
    'tail -8 "$F"'
)


def subagent(rows: list[dict]) -> list[str]:
    """`classes` of `rows` as a subagent's transcript records them, through `st.events`,
    which is what reads a record's own fields."""
    marked = tuple((n, {**row, "isSidechain": True}) for n, row in enumerate(rows, 1))
    return sorted(cls for cls, _, _ in sf.detect(st.events(Path("agent-x.jsonl"), marked)))


def test_a_subagent_waiting_on_the_call_claude_code_moved_is_not_polling():
    """It did as the rule says and ran the job in the foreground; Claude Code moved it at
    180 s whatever its `timeout`, and the notice it promises cannot reach a subagent that
    has returned. One foreground loop on the file it was told to read is the only wait left."""
    moved = [call("python -m pytest tests/test_x.py", "1"), result(MOVED, "1", error=False)]
    rows = [*moved, call(WAIT_ON_MOVED, "2"), result("3 passed", "2", error=False)]
    assert subagent(rows) == []
    assert classes(rows) == ["poll"], "a top-level session gets the notice, so it can stop"


# be233ab6, the thirteenth: what Claude Code answers a call made with `run_in_background`.
BACKGROUNDED = (
    "Command running in background with ID: bfv3i82di. Output is being written to: "
    "C:\\T\\tasks\\bfv3i82di.output. You will be notified when it completes."
)


def test_a_subagent_waiting_on_a_run_it_backgrounded_itself_is_not_polling():
    """A subagent backgrounded its own test run, then waited on the file with one `until`
    loop. The notice it was promised arrives only between its calls, and with nothing else
    to call it would return first, so that loop is
    the same one wait a foreground call moved out at 180 s leaves, at the same cost."""
    run = {
        "type": "tool_use",
        "id": "1",
        "name": "PowerShell",
        "input": {
            "command": "python scripts/run-tests.py tests/test_x.py",
            "run_in_background": True,
        },
    }
    started = [{"type": "assistant", "message": {"content": [run]}}]
    started.append(result(BACKGROUNDED, "1", error=False))
    wait = 'until grep -q "exited with code" "C:/T/tasks/bfv3i82di.output"; do sleep 5; done'
    rows = [*started, call(wait, "2"), result("3 passed", "2", error=False)]
    assert subagent(rows) == []
    assert classes(rows) == ["poll"], "a top-level session gets the notice, so it can stop"
    assert subagent([*started, call("until grep -q x other.log; do sleep 5; done", "2")]) == [
        "poll"
    ], "only the file of a call of its own"


def test_a_call_moved_out_at_its_own_timeout_is_moved_too():
    """fbf4aebc: the other wording Claude Code answers a call it moves out with."""
    moved = MOVED.replace("Command was", "Command did not complete within its 600s timeout and was")
    rows = [call("python -m pytest tests/test_x.py", "1"), result(moved, "1", error=False)]
    rows += [call(WAIT_ON_MOVED, "2"), result("3 passed", "2", error=False)]
    assert subagent(rows) == []
    assert classes(rows) == ["poll"], "a top-level session gets the notice, so it can stop"


def test_a_wait_the_prompt_asked_for_verbatim_is_the_task_not_a_poll():
    """a9510eb3: agent-terminal's test drove a subagent whose whole prompt was "Run sleep 25
    with the Bash tool (foreground), then reply OK." Its one `sleep 25` was filed as a poll."""
    asked = user("Run sleep 25 with the Bash tool (foreground), then reply OK.")
    assert subagent([asked, call("sleep 25", "1")]) == []
    assert classes([asked, call("sleep 25", "1")]) == []
    other = user("Fix the flaky test in tests/test_x.py.")
    assert classes([other, call("sleep 25", "1")]) == ["poll"], "a prompt that never named it"
    later = [other, user("now run sleep 25"), call("sleep 25", "1")]
    assert classes(later) == ["poll"], "only the prompt the session was started with"


def test_a_subagents_loop_on_anything_else_is_still_a_poll():
    """Only the call Claude Code moved: its other waits are the habit."""
    rows = [call("python -m pytest tests/test_x.py", "1"), result(MOVED, "1", error=False)]
    other = "until grep -q done logs/other.log; do sleep 2; done"
    assert subagent([*rows, call(other, "2")]) == ["poll"]
    assert subagent([call(WAIT_ON_MOVED, "2")]) == ["poll"], "nothing was moved"


def test_a_pause_between_distinct_runs_is_not_a_poll():
    """52b90be8, the poll group's eleventh recurrence: a session restarted a database once
    per setting, measured its peak memory and paused 20 s before the next -- three
    different runs, none re-reading what the last one read. The transcript's command:"""
    experiment = (
        'cd /c/Users/alexa/vs-code/ibkr_trader && Q="select b.ts::date as d, count(*) as n '
        "from price_bars b where bar_size='1 day' group by 1 order by n desc limit 10;\"; "
        'for S in "set timescaledb.enable_chunkwise_aggregation=off" '
        '"set max_parallel_workers_per_gather=0" "set max_parallel_workers_per_gather=2"; '
        "do docker compose restart db >/dev/null 2>&1; sleep 6; (for i in $(seq 1 30); do "
        "docker stats --no-stream --format '{{.MemUsage}}' ibkr_trader-db-1; done > "
        "$CLAUDE_JOB_DIR/tmp/m.txt &); docker compose exec -T db psql -U trader -d ibkr_trader "
        '-At -c "$S" -c "$Q" >/dev/null; sleep 1; echo "$S: $(sort -h $CLAUDE_JOB_DIR/tmp/m.txt '
        '| head -1) .. $(sort -h $CLAUDE_JOB_DIR/tmp/m.txt | tail -1)"; sleep 20; done'
    )
    assert classes([call(experiment, "1")]) == []
    assert classes([call('for p in a b; do run "$p"; sleep 15; done', "1")]) == []
    assert sf.paced(experiment)
    assert not sf.paced("for p in a b; do run $p; done"), "no wait at all is nothing to excuse"


@pytest.mark.parametrize(
    "command",
    [
        "for i in 1 2 3; do gh run view 9; sleep 30; done",  # a counter repeats one check
        "for i in $(seq 1 9); do gh pr checks $i; sleep 30; done",
        "for i in {1..9}; do gh pr checks $i; sleep 30; done",
        "for p in a b; do gh run view 9; sleep 30; done",  # the body never uses the item
        "for p in a a; do run $p; sleep 30; done",  # one item, twice
        "for p in a b; do run $p; done; sleep 30; tail -5 run.out",  # the sleep is outside
        'for p in a b; do until [ -f "$p" ]; do date; sleep 30; done; done',  # a poll inside
        "while true; do gh run view 9; sleep 30; done",
        "echo waiting for it; sleep 30; tail -5 run.out",  # a `for` in no command position
    ],
)
def test_a_wait_in_a_loop_that_repeats_one_check_is_still_a_poll(command):
    assert classes([call(command, "1")]) == ["poll"], command


def test_the_rule_prescribes_every_wait_the_poll_detector_excuses():
    """e1043d81 came back after five resolutions, each excusing one more shape of wait,
    because only a CI gate's wait was written down: a rescue session waited on its own
    probe's file with a foreground `until` loop, the shape Claude Code's sleep guard
    names. The rule has to say what the detector accepts -- backgrounded, or `Monitor`.
    It lives in `fixer.md`: a project session waits on no gate, so it is not hot prose."""
    rule = (REPO_ROOT / sf.FIXER_RULE).read_text(encoding="utf-8")
    assert sf.WAITING_RULE in rule
    engineering = (REPO_ROOT / sf.ENGINEERING_RULE).read_text(encoding="utf-8")
    assert "## Waiting" not in engineering, "moved out of the always-loaded tier"
    assert sf.WAITING_CLAUSE in engineering, "a person's session is told how to wait too"
    clause = engineering.split(sf.WAITING_CLAUSE, 1)[1].split("\n\n", 1)[0]
    assert "run_in_background" in clause and "Monitor" in clause
    # e7bffaf6: a session that had backgrounded one wait sent the next as a foreground loop
    # beside two Reads, taking them for work done meanwhile; it held all three 6.5 minutes.
    assert "beside other calls" in " ".join(clause.split())
    section = rule.split("## Waiting", 1)[1].split("\n## ", 1)[0]
    assert "run_in_background" in section and "`until` loop" in section
    assert all(f"`{tool}`" in section for tool in sf.WAIT_TOOLS)
    # fae93f39, the seventh: a subagent armed `Monitor` and then waited in a foreground
    # `until` loop anyway, since a subagent that ends its turn has returned -- the notice
    # the rule promised never reaches it. The rule names the one shape that works there.
    flat = " ".join(section.split())
    # 977b93dc: "no notice before it returns" was false -- a working subagent got one
    # between its own calls -- so the rule says when it arrives, and that only a subagent
    # left with nothing but the wait takes the foreground.
    assert "A subagent's notice arrives only between its calls" in flat
    assert "left with only the wait, it runs the job in the foreground" in flat
    # 2d4d52ac, the twelfth: Claude Code moves that foreground call out at 180 s, and the
    # one wait left is the one `MOVED_TO_BACKGROUND` excuses.
    assert "one `until` loop on the file named when Claude Code moves that call out" in flat
    # be233ab6, the thirteenth: or a call it backgrounded itself, which `BACKGROUNDED` excuses.
    assert "or it backgrounded it" in flat
    # 977b93dc: Claude Code refuses a leading `sleep`, which cost that subagent three turns.
    assert "never `sleep`" in flat
    # 26022937: a loop whose pattern missed pytest's last line outlived its session and
    # held Git Bash open against a Git upgrade, so the loop carries a deadline.
    assert "`|| [ $SECONDS -gt 900 ]`" in flat


def test_a_module_the_tree_itself_holds_is_a_code_defect_not_the_environment(tmp_path):
    """0929-8 switched a test to a bare `import fix_plan`, which resolves only once another
    module has put `scripts/` on the path; collected first, it failed. `fix_plan` is a
    module in the tree: that is the test's defect, and filing it as a missing package
    sent the devkit session at the machine."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "fix_plan.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    ours = "ModuleNotFoundError: No module named 'fix_plan' ERROR tests/test_run_tests.py"
    assert sf.local_module(ours, str(tmp_path))
    assert sf.local_module("No module named 'pkg.sub'", str(tmp_path))
    assert not sf.local_module("No module named 'yaml'", str(tmp_path))
    assert not sf.local_module("No module named pytest", str(tmp_path)), "unquoted: the tool"
    assert not sf.local_module(ours, ""), "no tree to look in"
    rows = [("environment", ours, None), ("environment", "No module named 'yaml'", None)]
    assert [what for _, what, _ in sf.outside_the_tree(rows, str(tmp_path))] == [
        "No module named 'yaml'"
    ]


def test_a_ledger_evidence_line_is_read_back_as_the_audit_lines_around_it(tmp_path, capsys):
    """0929-6 and 0929-8 each wrote a transcript reader of their own to read a finding's
    `transcript#L<n>`; the module's own `render` had no command line."""
    path = tmp_path / "t.jsonl"
    rows = [call(f"echo {i}", str(i)) for i in range(1, 101)]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    assert st.main([f"{path}#L50", "--around", "2"]) == 0
    out = capsys.readouterr().out
    assert [line.split()[0] for line in out.splitlines()] == ["L48", "L49", "L50", "L51", "L52"]
    assert st.main([str(path)]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 100, "no #L: the whole session"
    assert st.main([str(tmp_path / "gone.jsonl#L3")]) == 2
    assert "no transcript at" in capsys.readouterr().err
    assert st.window("L1 CALL: a\nL9 CALL: b\nnoise\n", 1, 3) == "L1 CALL: a\n"


def test_an_agent_reports_ranges_and_pairs_of_evidence_are_read_back_whole(tmp_path, capsys):
    """An `agent-report` row's evidence is `<a>#L82-L94; <b>#L62-L67`, and the reader took
    the whole string for one path and answered `no transcript at` it (1011-10)."""
    first, second = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    for path in (first, second):
        rows = [call(f"echo {i}", str(i)) for i in range(1, 31)]
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    assert st.main([f"{first}#L10-L12"]) == 0
    out = capsys.readouterr().out
    assert [line.split()[0] for line in out.splitlines()] == ["L10", "L11", "L12"], "no widening"
    assert st.main([f"{first}#L10-L12; {second}#L20", "--around", "1"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"== {first}" and f"== {second}" in out
    lines = [line.split()[0] for line in out if line.startswith("L")]
    assert lines == [f"L{n}" for n in (9, 10, 11, 12, 13, 19, 20, 21)]
    assert st.main([f"{first}#L10; {tmp_path / 'gone.jsonl'}#L3"]) == 2
    captured = capsys.readouterr()
    assert "L10 " in captured.out and "no transcript at" in captured.err
    assert st.evidence_path(f"{first}#L82-L94") == first
    assert st.read_evidence(f"{tmp_path / 'gone.jsonl'}#L1", None) is None
    assert st.read_evidence(str(first), None) == st.render(first), "no #L: the whole session"


def test_a_complaint_is_filed_whole_with_the_tree_it_was_said_in(tmp_path):
    """The detail is a 90-character snippet, so a sweep parsed a 5,672-line transcript to
    read one complaint -- and then 5 calls to learn the session it was said to had its fix
    open already. The whole message, and where it was said, ride in `command`."""
    ask = (
        "a" * 200 + " it shouldn't just do ad hoc fixes, it should prevent it from happening again"
    )
    path = tmp_path / "t.jsonl"
    rows = [user("start the work"), say("done"), user(ask)]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    chunk = sf.st.read_new(path, 0)
    tree = tmp_path / "devkit" / ".claude" / "worktrees" / "twilight"
    [found] = sf.session_findings(path, chunk, str(tree), tmp_path)
    assert found.kind == "user-frustration" and len(found.detail) <= sf.SNIPPET
    assert found.command.startswith(f"said in {tree}: ") and "happening again" in found.command


def test_reading_the_harness_own_logs_back_is_not_the_friction_they_quote():
    """A sweep read `logs/harness-triage.log`, which quotes "session is isolated in the
    worktree", in a call that failed for another reason -- and the detector filed a fresh
    isolation-guard group from the quote, which the next sweep spent 3 calls disproving."""
    for command in (
        "ls logs/ logs/gate/; cat logs/harness-triage.log",
        "grep -n isolated ../../logs/harness-events-desktop.log",
        "python -c \"import json; [print(l) for l in open('x.jsonl')]\"",
        "cat logs/friction.filed.md",
    ):
        rows = [call(command, "1"), result("session is isolated in the worktree ...", "1")]
        assert classes(rows) == [], command


@pytest.mark.parametrize(
    "command",
    [
        'git log --oneline -5 -- x.py; grep -n "psutil" /c/ws/devkit/logs/fix-pass.log | cut -c1-200',
        "git status; tail -n 30 logs/fix-pass.watchdog.log",
        "git log -1; python scripts/harness_triage.py 2>&1 | head -40",
        "git status; cat ../../logs/findings/friction-b20a1de608.txt",
        "git status; type logs\\findings\\friction-b20a1de608.txt",
    ],
)
def test_the_passs_own_record_read_back_is_not_the_environment(command):
    """8860784d: a rescue session's `git log` sat beside a grep of `logs/fix-pass.log`, whose
    "filed" line quotes another project's traceback. It exited 0, the `git` put its output
    in front of the environment check, and that line was filed as devkit missing psutil --
    a module devkit does not import. The same goes for what the triage script prints."""
    quoted = (
        "359:filed    productivity-tracker environment: ModuleNotFoundError: "
        "No module named 'psutil' Traceback (most recent call last): File"
    )
    assert classes([call(command, "1"), result(quoted, "1", error=False)]) == []


def test_an_environment_failure_is_seen_through_a_pipe_that_hid_its_exit_code():
    """`python -m pytest ... | tail -3` exits 0 whatever pytest did, so "No module named
    pytest" went unfiled -- twice in one sweep. A test run or a git call is read for an
    environment failure whether or not the call failed; anything else is not."""
    run = call("python -m pytest tests/test_x.py -q | tail -3", "1")
    assert classes([run, result("No module named pytest", "1", error=False)]) == ["environment"]
    git = call("git show origin\\master;x", "2")
    said = "fatal: ambiguous argument 'origin\\master;x': unknown revision"
    assert classes([git, result(said, "2", error=False)]) == ["environment"]
    grep = call("grep -rn 'No module named' scripts", "3")
    assert classes([grep, result("x.py:1: No module named", "3", error=False)]) == []


def test_a_separator_inside_a_quoted_argument_starts_no_test_run():
    """0d422fe7: the `\\|pytest` of a grep's alternation read as pytest in command
    position, and what it grepped -- this file -- quoted "No module named pytest"."""
    command = (
        'grep -n "full-suite\\|pytest\\|run-tests" tests/test_session_friction.py | sed -n 1,80p;'
        ' grep -rln "session_friction" tests/ | head'
    )
    printed = (
        '190:    """`python -m pytest ... | tail -3` exits 0 whatever pytest did, so "No module'
        ' named\n191:    pytest" went unfiled -- twice in one sweep. A test run or a git ca'
    )
    assert classes([call(command, "1"), result(printed, "1", error=False)]) == []
    assert not sf.runs_tests(command)
    assert classes([call('grep -n "x\\|pytest tests" a.py', "2")]) == []
    assert classes([call("grep 'a;pytest' b.py", "3")]) == []
    assert classes([call('pytest "tests/test_x.py" | tail -3', "4")]) == []
    assert classes([call('echo "x"; pytest tests -q', "5")]) == ["full-suite"]


def test_command_position_keeps_the_length_and_the_quoted_text():
    command = "grep -n 'a|b' x.py; git log --grep \"c;d\""
    blanked = sf.command_position(command)
    assert len(blanked) == len(command)
    assert blanked == "grep -n 'a b' x.py; git log --grep \"c d\""


def test_a_heredoc_commit_message_line_is_not_a_test_run():
    """f2fccb72, filed as a recurrence three times: a commit message in a heredoc had a
    line opening "pytest its project names.", read as a bare whole-suite pytest."""
    command = (
        'cd "C:/x/.claude/worktrees/tab-1" && git add tests/test_a.py && git commit -q -F - '
        "<<'EOF'\nKeep project sessions out of tests\n\nA session that runs\n"
        "pytest its project names.\nEOF"
    )
    assert not sf.runs_tests(command)
    assert sf.whole_runs(command) == []
    assert len(sf.command_position(command)) == len(command)


def test_a_heredoc_a_shell_reads_is_still_commands():
    assert sf.whole_runs("bash <<'EOF'\npytest\nEOF") == [""]
    assert sf.whole_runs("cat <<'EOF' > x.txt\npytest\nEOF\npytest") == [""], "after EOF it runs"


def test_an_error_quoted_inside_a_string_on_its_line_is_not_friction():
    """The first supervised rehearsal would have filed seven groups from text that quoted
    an error: a `git diff` of the rule's prose, pytest echoing an assertion's operands,
    and the detector's own regex source. Each match sat after an opening quote on its
    line, or in an assertion's report; a real error's line is neither."""
    quoted = (
        (
            "git diff origin/main...HEAD -- x.md",
            "+`python -m pytest` there fails with `No module named pytest`. The",
        ),
        (
            "python -m pytest tests/x.py -q",
            "E       assert \"ambiguous argument 'origin\\\\main;.devkit.toml'\" in '---'",
        ),
        (
            "python -m pytest tests/x.py -q",
            "E   AssertionError: backslashes: [\"ambiguous argument 'origin\\\\main;x'\"]",
        ),
        (
            "git diff scripts/session_friction.py",
            '66:            r"No module named|ModuleNotFoundError|"',
        ),
        # The supervisor's own red run, its assertion echoing the test's expected text.
        (
            "python -m pytest tests/x.py -q",
            "E           AssertionError: 'pytest' is not recognized as an internal or external",
        ),
    )
    for command, line in quoted:
        assert classes([call(command, "1"), result(line, "1")]) == [], line
    real = (
        ("python -m pytest tests/x.py", "C:\\py\\python.exe: No module named pytest"),
        (
            "python -m pytest tests/x.py",
            "ImportError: Error importing plugin \"randomly\": No module named 'randomly'",
        ),
        ("pytest tests/x.py", "'pytest' is not recognized as an internal or external command,"),
        ("git show origin/main:x", "fatal: ambiguous argument 'origin\\main;x': unknown revision"),
    )
    for command, line in real:
        assert classes([call(command, "1"), result(line, "1")]) == ["environment"], line
    # A quoted mention earlier in the output does not hide the real error after it.
    both = "x.md:3: prints \"No module named x\"\nModuleNotFoundError: No module named 'y'"
    events = [
        e
        for n, r in enumerate([call("pytest tests/x.py", "1"), result(both, "1")], 1)
        for e in st.claude_events(r, n)
    ]
    [(_, what, _)] = sf.detect(events)
    assert what == "ModuleNotFoundError: No module named 'y'"


def test_cmd_s_spelling_of_a_missing_host_probe_is_not_a_toolchain_gap():
    """fc17e901: a session surveying the laptop over ssh met a Windows 11 without `wmic`,
    in cmd.exe's words, which the host-probe exemption did not read for the name."""
    command = (
        'ssh -o BatchMode=yes laptop "schtasks /Query /TN x /FO LIST | findstr Status & '
        'wmic process get ProcessId,CommandLine /format:list"'
    )
    said = (
        "Exit code 255\nStatus:        Disabled\r\n"
        "'wmic' is not recognized as an internal or external command,\r\n"
        "operable program or batch file."
    )
    assert classes([call(command, "1"), result(said, "1")]) == []
    gap = "'uv' is not recognized as an internal or external command,"
    rows = [call("uv sync", "1"), result(gap, "1")]
    assert classes(rows, besides=NOT_PROVISIONING) == ["environment"]


def _cmd_lost(tool: str) -> list[st.Event]:
    """A session's `cmd /c` that could not find `tool`, in cmd.exe's words."""
    said = (
        f"Exit code 1\nPROC quotes: 1\n'{tool}' is not recognized as an internal or external "
        "command,\r\noperable program or batch file."
    )
    rows = [call(f'cmd /c "{tool} --version"', "1"), result(said, "1")]
    return [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]


def test_a_tool_cmd_cannot_find_is_named_in_the_detail():
    """885c2b14: the detail left the name out, so four unrelated tools were one group and
    each new one was filed as the last one's fix not holding."""
    for tool in ("uv", "node"):
        [(cls, what, _)] = sf.detect(_cmd_lost(tool))
        assert (cls, what) == ("environment", f"{tool}: command not found")


def test_a_tool_hidden_from_cmd_by_an_open_path_quote_is_not_filed(monkeypatch, tmp_path):
    """885c2b14: the PC had python; its machine PATH had a stray quote, which is
    `fix_machine_path`'s row. A tool the PC lacks, or a PATH that is whole, is still filed."""

    def kinds(tool: str) -> list[str]:
        return [row[0] for row in sf.judged(_cmd_lost(tool), str(tmp_path), tmp_path.parent)]

    monkeypatch.setattr(
        sf.machine_path.shutil, "which", lambda tool: tool if tool == "python" else None
    )
    monkeypatch.setattr(sf.machine_path, "machine_path", lambda: 'C:\\WireGuard";C:\\Warp')
    assert kinds("python") == []
    assert kinds("uv") == ["environment"]
    monkeypatch.setattr(sf.machine_path, "machine_path", lambda: "C:\\WireGuard;C:\\Warp")
    assert kinds("python") == ["environment"]


def test_a_powershell_cmdlet_missing_from_another_shell_is_the_wrong_shell():
    """73b98043: `ssh laptop 'Get-ChildItem ...'` landed in the laptop's cmd.exe, which
    has no cmdlets; that is PowerShell sent to the wrong shell, in either shell's words."""
    command = "ssh -o BatchMode=yes laptop 'Get-ChildItem C:\\x -Force'"
    said = (
        "Exit code 255\n'Get-ChildItem' is not recognized as an internal or external "
        "command,\r\noperable program or batch file."
    )
    assert classes([call(command, "1"), result(said, "1")]) == []
    bash = "bash: Select-Object: command not found"
    assert classes([call("ls | Select-Object -First 1", "127"), result(bash, "127")]) == []
    # Only the Verb-Noun shape: a hyphenated tool that is missing is still a gap.
    for tool in ("pre-commit", "docker-compose"):
        gap = f"'{tool}' is not recognized as an internal or external command,"
        assert classes([call(f"{tool} run", "1"), result(gap, "1")]) == ["environment"]


def test_a_quoted_regex_another_shell_split_at_its_pipe_is_not_a_missing_tool():
    """5b28b628: a `-match "docker|vmmem|wsl"` sent over ssh reached the laptop's cmd.exe,
    which piped into `vmmem` and said it was not recognized."""
    command = (
        "ssh desktop-900mt6f 'powershell -NoProfile -Command \"Get-CimInstance "
        'Win32_Process | Where-Object { $_.Name -match \\"docker|vmmem|wsl\\" }"\''
    )
    said = (
        "Exit code 255\n'vmmem' is not recognized as an internal or external command,\r\n"
        "operable program or batch file."
    )
    assert sf.split_alternative("vmmem", command)
    assert sf.not_owed("vmmem", command) and not sf.not_owed("uv", "uv sync")
    assert classes([call(command, "1"), result(said, "1")]) == []
    # A pipe the session meant, at its own shell's command position, is still a gap.
    gap = "'uv' is not recognized as an internal or external command,"
    assert not sf.split_alternative("uv", "echo x | uv sync")
    rows = [call("echo x | uv sync", "1"), result(gap, "1")]
    assert classes(rows, besides=NOT_PROVISIONING) == ["environment"]
    # Spaced, it is a pipe in the remote shell, not an alternative.
    assert not sf.split_alternative("uv", "ssh pc 'echo x | uv sync'")
    assert not sf.split_alternative("vm", command), "the whole name, not a prefix"


def test_a_quoted_path_split_at_its_space_is_not_a_missing_tool():
    """3a0858a7: a path with a space, quoted for PowerShell, reached b9fc8vp's cmd.exe
    unquoted, which ran its first half and said it was not recognized."""
    command = (
        'ssh -o ConnectTimeout=5 desktop-b9fc8vp "sc query rustdesk | findstr STATE & '
        'if exist \\"C:\\Users\\alexa\\Documents\\RustDesk password.txt\\" echo present"'
    )
    said = (
        "Exit code 1\n'C:\\Users\\alexa\\Documents\\RustDesk' is not recognized as an "
        "internal or external command,\r\noperable program or batch file."
    )
    assert sf.split_path("C:\\Users\\alexa\\Documents\\RustDesk", command)
    assert classes([call(command, "1"), result(said, "1")]) == []
    # A program's path run whole, arguments and all, is still a missing program.
    gone = "'C:\\tools\\fmt.exe' is not recognized as an internal or external command,"
    assert not sf.split_path("C:\\tools\\fmt.exe", "C:\\tools\\fmt.exe check")
    assert not sf.split_path("C:\\Users\\alexa\\Documents\\RustDesk", "dir C:\\x")
    assert not sf.split_path("uv", "uv sync"), "a bare name is no path"
    assert sf._result_class(gone) == ("environment", "C:\\tools\\fmt.exe: command not found")


def test_a_powershell_alias_sent_to_another_shell_is_no_environment_gap():
    """3ed048bb: a `\\"` inside `ssh pc 'powershell -Command "... | % { ... }"'` closed the
    quote for the remote cmd.exe, which piped into `%` and called it a missing program."""
    command = (
        "ssh desktop-b9fc8vp 'powershell -NoProfile -Command \"Get-CimInstance Win32_Process "
        "| ? { $_.CommandLine -match ''storage-node.py\\\" run'' } "
        "| % { Stop-Process -Id $_.ProcessId -Force }\"'"
    )
    said = "Exit code 255\n'{}' is not recognized as an internal or external command,\r\n"
    for alias in ("%", "?", "select", "ForEach", "ft"):
        assert sf._result_class(said.format(alias), command) == ("", ""), alias
        bash = f"/usr/bin/bash: line 1: {alias}: command not found"
        assert sf._result_class(bash, command) == ("", ""), alias
    mixed = said.format("%") + said.format("uv")
    assert sf._result_class(mixed, command) == ("environment", "uv: command not found")


def test_a_powershell_variable_sent_to_another_shell_is_no_environment_gap():
    """93a18199: `ssh pc '$p = ...; & $p x.py'` reached b9fc8vp's cmd.exe, which called
    `$p` a missing program. No program's name opens with a `$`, in either shell's words."""
    command = (
        "ssh -o BatchMode=yes desktop-b9fc8vp 'cd $HOME/vs-code/devkit; $p = "
        '(Get-ScheduledTask devkit-machine-apps).Actions[0].Execute -replace "pythonw", '
        '"python"; & $p checks/dashboard_gateway_current.py .\''
    )
    said = "Exit code 1\n'{}' is not recognized as an internal or external command,\r\n"
    for variable in ("$p", "$env:PATH", "$HOME/x.py"):
        assert sf._result_class(said.format(variable), command) == ("", ""), variable
        bash = f"/usr/bin/bash: line 1: {variable}: command not found"
        assert sf._result_class(bash, command) == ("", ""), variable
    # A real gap in the same output is still filed.
    mixed = said.format("$p") + said.format("uv")
    assert sf._result_class(mixed, command) == ("environment", "uv: command not found")


def test_the_rule_names_the_spelling_that_avoids_the_error_the_detector_files():
    """A sweep documented the Git Bash `rev:path` rewrite only in the evidence file, and
    the next session paid for it again. The rule every session reads names the spelling,
    and the error it quotes is the one the detector files. `MSYS2_ARG_CONV_EXCL` now
    exempts `origin/` revs, so the spelling it names is for a rev the setting does not."""
    rule = (Path(__file__).resolve().parents[1] / ".claude" / "rules" / "engineering.md").read_text(
        encoding="utf-8"
    )
    assert "feature/x:./.devkit.toml" in rule and "`ambiguous argument`" in rule
    assert "`MSYS2_ARG_CONV_EXCL`" in rule and "`origin/`" in rule
    # c74f75ca: the same rewrite turned `docker compose exec -T db sh /tmp/probe.sh` into a
    # Windows temp path, and the setting cannot exempt `/tmp/` without breaking every
    # native program handed one; the rule names the per-command switch instead.
    assert "`docker exec` with `MSYS_NO_PATHCONV=1`" in " ".join(rule.split())
    # Described there, not quoted: instruction files carry no backslashed paths.
    assert sf._result_class("ambiguous argument 'origin\\main;.devkit.toml'")[0] == "environment"


def test_the_rules_every_session_reads_answer_the_two_frictions_they_file():
    """8c344a25 and d607d6b8's own session wrote through `python - <<'EOF'` patch scripts,
    and the ban sat in a subordinate clause of the worktree-guard section, below
    bypass mode's own advice to use the shell for small edits. 2ca551a4's session ran
    `uv run pytest` in a fresh `claude --worktree` tree, which no git hook provisions,
    and got a `.venv` with no pytest. Both answers lead their own sentence now.

    The second answer was once "run `run-tests.py` bare, it builds the `.venv`", and
    sessions then spent their turns provisioning trees (#806): the rule made the tree's
    readiness the session's job, `uv run pytest` built a `.venv` with no dev extras, and
    a failed install ended on an import error the session read as its own. So tests left
    project sessions altogether. They are back (2026-12-17) on three conditions this
    pins: the runner is the only entry point, the session installs nothing by hand, and
    a runner that cannot provision is the harness's defect, filed for the fix pass."""
    rules = Path(__file__).resolve().parents[1] / ".claude" / "rules"
    engineering = (rules / "engineering.md").read_text(encoding="utf-8")
    assert (
        "**Write and edit files with the Write and Edit tools, never through Bash**" in engineering
    )
    assert "`python -` patch script" in engineering
    scope = " ".join((rules / "session-scope.md").read_text(encoding="utf-8").split())
    for clause in (
        "**Run the tests for your change through the project's runner, and only through it.**",
        "Never `pytest`, `uv run pytest` or another checkout's `.venv` directly",
        "provision the tree by hand: no `uv sync`, `uv venv`, `pip install`, `npm ci`",
    ):
        assert clause in scope, clause
    assert "that is the harness's defect, and it is already in `logs/friction.md`" in scope
    assert "run the linter by hand" in scope
    for told_to_provision in ("run it bare", 'worktree.py" provision', "is part of the fix"):
        assert told_to_provision not in scope, f"session-scope.md still says {told_to_provision!r}"
    fixer = " ".join((rules.parent / "fixer.md").read_text(encoding="utf-8").split())
    assert "## An environment that cannot run the checks is part of the fix" in fixer


def test_the_scope_rule_bans_exercising_the_change_by_hand_but_not_research():
    """polished-petting-possum (agent-terminal, 2026-11-25) ran no test, yet wrote scratch
    scripts importing its own new module and ran them through the main checkout's `.venv`:
    a test run in all but name, which "no tests" did not reach. jaunty-swinging-chipmunk,
    the same night, ran the real `claude` CLI to see what its trust prompt prints -- the
    research the change needed -- so the ban names its exception too."""
    rules = Path(__file__).resolve().parents[1] / ".claude" / "rules"
    scope = " ".join((rules / "session-scope.md").read_text(encoding="utf-8").split())
    assert "exercise the change by hand: no scratch script importing it" in scope
    assert "no other checkout's `.venv` to run it" in scope
    assert "Running something *outside* the change to learn how it behaves is research" in scope


def test_the_scope_rule_names_the_whole_run_sessions_type():
    """98e676fc then 2bf712f8, each retired as the session's habit: a social-scraper
    session ran `python -m pytest tests` over a few hundred tests after a refactor, under
    a rule that said only "the whole test suite". The rule names the spelling now, and
    the detector still reads it as whole, so the two cannot drift apart."""
    rules = Path(__file__).resolve().parents[1] / ".claude" / "rules"
    scope = " ".join((rules / "session-scope.md").read_text(encoding="utf-8").split())
    assert "run the whole test suite — `pytest tests`, or any run naming no test file" in scope
    ran = ".venv\\Scripts\\python.exe -m pytest tests -q -x -p no:cacheprovider 2>&1"
    assert sf.whole_runs(ran) == ["tests"]
    assert sf.whole_runs(ran.replace("tests", "", 1)) == [""], "naming no test file at all"


def test_a_file_written_through_a_shell_heredoc_is_no_friction():
    """2290fc2d, the group's third recurrence: a session patched a scratch probe through
    `python - <<'E'` with a doubled backslash in the body, and it arrived as written.
    Claude Code's Bash tool stopped halving those in 2.1.340, so the class that filed every
    such write filed nothing but writes that worked."""
    patch = (
        'S="C:/j/scratchpad"\npython - "$S" <<\'E\'\nimport sys\ns = sys.argv[1]\n'
        "t = open(s + '/probe2.mjs', encoding='utf-8').read()\n"
        "open(s + '/film.mjs', 'w', encoding='utf-8').write(t + '''text: '\\\\r' ''')\nE"
    )
    assert classes([call(patch, "1")]) == []
    assert classes([call("cat > tests/test_x.py <<'EOF'\nassert '\\\\b'\nEOF", "1")]) == []


def test_the_full_suite_is_friction_and_a_targeted_run_is_not():
    assert classes([call(".venv/Scripts/python.exe -m pytest -q", "1")]) == ["full-suite"]
    assert classes([call("python scripts/run-tests.py", "1")]) == ["full-suite"]
    assert classes([call("python -m pytest tests -q -n auto", "1")]) == ["full-suite"]
    for narrowed in (
        "python -m pytest tests/test_x.py -q",
        "python -m pytest -k fix_pass",
        "python scripts/run-tests.py --changed",
        "python -m pytest --collect-only",
    ):
        assert classes([call(narrowed, "1")]) == [], narrowed


def test_pytest_inside_source_text_is_not_a_test_run():
    heredoc = "python - <<'EOF'\nimport pytest\nprint(pytest.__version__)\nEOF"
    assert classes([call(heredoc, "1")]) == []
    assert classes([call('echo "pytest-timeout" >> reqs.txt', "1")]) == []


def test_the_user_objecting_is_friction_but_not_the_opening_task_or_an_injected_row():
    rows = [
        user("Why did you run the whole suite? That is the task."),
        user("why did you fix though? That was not asked."),
        user("<command-name>/effort</command-name> why did you"),
        user("stop doing that", isMeta=True),
        user("please fix the tests"),
    ]
    events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
    [(cls, what, event)] = sf.detect(events)
    assert cls == "user-frustration" and event.line == 2 and what.startswith("why did you fix")


def test_normalize_keeps_what_recurs():
    text = "\x1b[31mC:\\ws\\devkit\\.claude\\worktrees\\abc-def\\x failed at deadbeef1 in 1234ms"
    assert sf.normalize(text) == "<tree>\\x failed at <sha> in Nms"


# --- the two formats ----------------------------------------------------------------------


def test_codex_rows_become_the_same_events():
    rows = [
        {"type": "session_meta", "payload": {"cwd": "C:/ws/devkit"}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "fix it"}},
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "c",
                "arguments": json.dumps({"command": ["git", "commit", "--no-verify"]}),
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "c",
                "output": "Exit code: 1\nNo module named x",
            },
        },
    ]
    assert st.cwd_of(rows[0]) == "C:/ws/devkit" and st.cwd_of(rows[1]) == ""
    events = [e for n, row in enumerate(rows, 1) for e in st.codex_events(row, n)]
    assert [e.kind for e in events] == ["user", "call", "result"]
    assert events[1].command == "git commit --no-verify" and events[2].error
    assert sorted(cls for cls, _, _ in sf.detect(events)) == ["environment", "no-verify"]


def test_read_new_returns_only_complete_new_lines_numbered_on(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text('{"a": 1}\n{"b": 2}\n{"c": ', encoding="utf-8")
    chunk = st.read_new(path, 0)
    assert [n for n, _ in chunk.rows] == [1, 2]
    assert st.read_new(path, chunk.offset).rows == (), "the torn line waits"
    with path.open("a", encoding="utf-8") as handle:
        handle.write('3}\n{"d": 4}\n')
    later = st.read_new(path, chunk.offset)
    assert [(n, row) for n, row in later.rows] == [(3, {"c": 3}), (4, {"d": 4})]
    path.write_text('{"z": 0}\n', encoding="utf-8")
    assert st.read_new(path, later.offset).rows == ((1, {"z": 0}),), "rewritten: from the top"


def test_a_transcript_rewritten_under_the_cursor_is_numbered_by_its_own_lines(tmp_path):
    """e1aaca09's evidence named line 1119 of a transcript whose call was on line 1003:
    Claude Code rewrote it under the cursor (a session relocated into a worktree) without
    shrinking it below the offset, and a running line count went on from the old file.
    A row's number is its line in the file as it is read, whatever came before."""
    path = tmp_path / "t.jsonl"
    path.write_bytes(b'{"a": 1}\n{"b": 2}\n{"c": 3}\n')
    first = st.read_new(path, 0)
    path.write_bytes(b'{"abcdefgh": 1, "i": 2}\n{"c": 3}\n{"d": 4}\n')
    assert first.offset == len(b'{"a": 1}\n{"b": 2}\n{"c": 3}\n')
    later = st.read_new(path, first.offset)
    assert [n for n, _ in later.rows] == [3], "numbered by the file, not the cursor"
    assert later.rows[0][1] == {"d": 4}, "the torn line the offset landed in is skipped"
    numbered = [n for n, _ in st.read_new(path, 0).rows]
    assert numbered == [1, 2, 3] and st.read_new(path, path.stat().st_size).rows == ()


# --- the harvest --------------------------------------------------------------------------


def test_the_harvest_files_each_friction_once_and_moves_the_cursor(tmp_path):
    workspace = tmp_path / "ws"
    session = transcript(
        tmp_path / "projects" / "ws-devkit" / "s.jsonl",
        [user("go"), call("sleep 300", "1")],
        str(workspace / "devkit"),
    )
    elsewhere = transcript(
        tmp_path / "projects" / "other" / "s.jsonl",
        [user("go"), call("sleep 300", "1")],
        str(tmp_path / "other"),
    )
    cursor = tmp_path / "cursor.json"
    [found] = sf.harvest(workspace, cursor, NOW, [session, elsewhere])
    assert (found.kind, found.project, found.event) == ("poll", "devkit", "session-friction")
    assert found.evidence == f"{session}#L2" and found.command == "sleep 300"
    assert sf.harvest(workspace, cursor, NOW, [session, elsewhere]) == [], "read once"
    with session.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({**call("git push --no-verify", "2"), "cwd": str(workspace / "devkit")})
            + "\n"
        )
    [more] = sf.harvest(workspace, cursor, NOW, [session])
    assert more.kind == "no-verify" and more.evidence.endswith("#L3")


def test_a_transcript_moved_to_another_tree_is_read_on_not_again(tmp_path):
    """b56710c2: Claude Code moves a session's transcript when the session changes tree.
    One that began on 2026-12-01 was read from the top under its new path on 2026-12-24,
    and a `uv sync` from before the rule against it was filed."""
    workspace = tmp_path / "ws"
    old = transcript(
        tmp_path / "projects" / "ws-devkit-a" / "s.jsonl",
        [user("go"), call("sleep 300", "1")],
        str(workspace / "devkit"),
    )
    cursor = tmp_path / "cursor.json"
    assert len(sf.harvest(workspace, cursor, NOW, [old])) == 1
    new = tmp_path / "projects" / "ws-devkit-b" / "s.jsonl"
    new.parent.mkdir(parents=True)
    old.rename(new)
    assert sf.harvest(workspace, cursor, NOW, [new]) == []
    with new.open("a", encoding="utf-8") as handle:
        row = {**call("git push --no-verify", "2"), "cwd": str(workspace / "devkit")}
        handle.write(json.dumps(row) + "\n")
    assert [f.kind for f in sf.harvest(workspace, cursor, NOW, [new])] == ["no-verify"]
    assert list(json.loads(cursor.read_text(encoding="utf-8"))) == [str(new)]


def test_a_copy_beside_a_transcript_still_there_is_its_own(tmp_path):
    """Only a transcript that is gone was moved; one of the same name elsewhere is read."""
    workspace = tmp_path / "ws"
    paths = [
        transcript(
            tmp_path / "projects" / name / "s.jsonl",
            [user("go"), call("sleep 300", "1")],
            str(workspace / "devkit"),
        )
        for name in ("a", "b")
    ]
    cursor = tmp_path / "cursor.json"
    assert len(sf.harvest(workspace, cursor, NOW, paths[:1])) == 1
    assert len(sf.harvest(workspace, cursor, NOW, paths)) == 1


def _rows(findings) -> list:
    """Findings as the ledger rows `record_all` would write, parsed back."""
    events = sf.fix_findings.harness_events
    lines = [events.event_line(NOW.isoformat(), f.event, f.fields()) for f in findings]
    return sf.fix_findings.triage.read_items("\n".join(lines))


def test_a_friction_row_is_dated_by_its_turn_not_by_the_harvest(tmp_path):
    """dc295ae5: a wait at 04:49 was filed at 04:58, after its group was resolved at 04:55,
    and read `RECURRED ... that fix did not hold`. Its `started=` is the turn's own time,
    so the backlog reads it as older than the fix, and a wait after the fix as not."""
    tree = str(tmp_path / "ws" / "devkit")

    def waited(at: str):
        wait = {**call("sleep 300", "1"), "timestamp": at}
        session = transcript(tmp_path / "s.jsonl", [user("go"), wait], tree)
        [row] = _rows(sf.session_findings(session, st.read_new(session, 0), tree, tmp_path))
        return row

    old, new = waited("2026-12-23T04:49:55.105Z"), waited("2026-12-23T04:57:00Z")
    undated = waited("unreadable")
    assert old.fields["started"] == "2026-12-23T04:49:55+00:00"
    assert "started" not in undated.fields, "never dated by a guess"
    assert old.signature == new.signature == undated.signature, "one group, whenever it was"
    triage = sf.fix_findings.triage
    line = f"2026-12-23T04:55:59+00:00\tevent=triage-resolved\tref={old.id}\tnote=fixed"
    [resolved] = triage.read_items(line)
    assert triage.predates([old], resolved)
    assert not triage.predates([new], resolved)


def test_a_row_todays_detectors_no_longer_file_is_outdated(tmp_path, monkeypatch):
    """d677ea57: #412 fixed detectors whose rows stayed open, and a sweep spent ~13 calls
    re-proving them. A per-event row is re-judged against its own transcript line with
    the detectors as they are now; one they no longer file is outdated."""
    missing = "ModuleNotFoundError: No module named 'yaml'"
    session = transcript(
        tmp_path / "s.jsonl",
        [user("go"), call("sleep 300", "1"), call("python -m x", "2"), result(missing, "2")],
        str(tmp_path / "ws" / "devkit"),
    )
    tree = str(tmp_path / "ws" / "devkit")
    rows = _rows(sf.session_findings(session, st.read_new(session, 0), tree, tmp_path))
    assert sorted(r.detail.split(":")[0] for r in rows) == ["environment", "poll"]
    assert sf.outdated(rows) == [], "both still fire"
    # Standing in for a detector a fix removed, as #410 removed `isolation-guard`.
    kept = tuple(p for p in sf.RESULT_PATTERNS if p[0] != "environment")
    monkeypatch.setattr(sf, "RESULT_PATTERNS", kept)
    [(ref, why)] = sf.outdated(rows)
    env = next(r for r in rows if r.detail.startswith("environment"))
    assert ref == env.id and "no longer" in why and f"{session}#L4" in why


def test_a_row_that_cannot_be_rejudged_is_never_called_outdated(tmp_path, monkeypatch):
    """Retiring is the one direction that must never guess: a transcript gone, a line
    that is no longer the event the row names (a transcript rewritten since), and a class
    the whole session decides all stay open."""
    session = transcript(tmp_path / "s.jsonl", [user("go"), call("sleep 300", "1")], "c")
    (tmp_path / ".claude" / "rules").mkdir(parents=True)
    (tmp_path / sf.ENGINEERING_RULE).write_text(f"{sf.WAITING_RULE}\n", encoding="utf-8")
    [row] = _rows(sf.session_findings(session, st.read_new(session, 0), str(tmp_path), tmp_path))
    monkeypatch.setattr(sf, "COMMAND_PATTERNS", ())
    assert [ref for ref, _ in sf.outdated([row])] == [row.id], "the premise: it would retire"
    moved = replace(row, fields={**row.fields, "command": "something else"})
    gone = replace(row, fields={**row.fields, "evidence": f"{tmp_path / 'gone.jsonl'}#L2"})
    whole = replace(row, fields={**row.fields, "detail": "repeat-failure: x3 gh"})
    assert sf.outdated([moved, gone, whole]) == []


def test_a_transcript_first_seen_old_is_not_read_back(tmp_path):
    """Adopting the harvest must not file a month of history in one pass."""
    (tmp_path / ".claude" / "rules").mkdir(parents=True)
    (tmp_path / sf.ENGINEERING_RULE).write_text(f"{sf.WAITING_RULE}\n", encoding="utf-8")
    old = transcript(
        tmp_path / "p" / "s.jsonl", [user("go"), call("sleep 300", "1")], str(tmp_path)
    )
    stale = (NOW - sf.LOOKBACK - _dt.timedelta(days=1)).timestamp()
    import os

    os.utime(old, (stale, stale))
    assert sf.harvest(tmp_path, tmp_path / "c.json", NOW, [old]) == []
    with old.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**call("sleep 300", "2"), "cwd": str(tmp_path)}) + "\n")
    assert [f.kind for f in sf.harvest(tmp_path, tmp_path / "c.json", NOW, [old])] == ["poll"]


def test_a_codex_session_keeps_its_cwd_across_reads(tmp_path):
    """Codex names its working directory once, in the first row a later read skips."""
    path = tmp_path / "sessions" / "rollout-1.jsonl"
    path.parent.mkdir(parents=True)
    meta = {"type": "session_meta", "payload": {"cwd": str(tmp_path / "devkit")}}
    path.write_text(json.dumps(meta) + "\n", encoding="utf-8")
    cursor = tmp_path / "c.json"
    assert sf.harvest(tmp_path, cursor, NOW, [path]) == []
    poll = {
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "call_id": "c",
            "arguments": json.dumps({"command": "sleep 90"}),
        },
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(poll) + "\n")
    [found] = sf.harvest(tmp_path, cursor, NOW, [path])
    assert (found.kind, found.agent) == ("poll", "codex")


def test_full_suite_reads_arguments_not_substrings():
    assert (
        sf.full_suite("")
        and sf.full_suite(" -q -n auto -p no:randomly")
        and sf.full_suite(" tests")
    )
    assert not sf.full_suite(" tests/test_x.py") and not sf.full_suite(" -k=slow")
    assert not sf.full_suite(" tests\\test_x.py::t")


def test_a_suite_root_named_beside_a_file_is_still_the_whole_suite():
    """pytest runs the union of its arguments: 0926-18 ran `pytest scripts/hooks/tests
    tests/test_temproot_wiring.py` twice, 1,388 tests and two minutes each, and the file
    named beside the root read as a targeted run."""
    ran = " scripts/hooks/tests tests/test_temproot_wiring.py -q -p no:cacheprovider 2"
    assert sf.full_suite(ran)
    assert sf.full_suite(" scripts\\hooks\\tests\\ tests/test_x.py"), "a backslash spelling"
    assert not sf.full_suite(" scripts/hooks/tests -k temproot"), "a selector still narrows"
    command = f".venv\\Scripts\\python -m pytest{ran}>&1 | Select-Object -Last 3"
    assert classes([call(command, "1")]) == ["full-suite"]


def test_a_shell_variable_argument_is_not_the_full_suite():
    """`pytest -q -p no:cacheprovider $p`, with `$p` one test file, was filed as a
    full-suite run (ledger `72f8865b`). A variable names something the detector cannot
    see, so it reads as narrowed rather than as naming nothing."""
    for rest in (" -q -p no:cacheprovider $p", ' "${files[@]}"', " %TARGET%", " $env:T"):
        assert not sf.full_suite(rest), rest
    assert sf.full_suite(" -q -p no:cacheprovider")
    # ed03763b: PowerShell's splat, `pytest -q @t` with `$t` an array of seven files.
    assert not sf.full_suite(" -q -p no:cacheprovider @t 2")
    assert sf.full_suite(" -q -p no:cacheprovider @"), "a bare @ names nothing"


def test_a_test_command_held_in_a_variable_is_read_where_it_runs():
    """67f9ca27: `T="python -m pytest -q --tb=short"; $T tests/test_x.py & $T ...`, every
    run naming its files, was filed as a full-suite run: the assignment, which runs
    nothing, read as a pytest naming no file."""
    held = 'T=".venv/Scripts/python -m pytest -q --tb=short"; '
    ran = (
        "$T tests/test_doc_claims.py tests/test_acceptance.py > logs/a.txt 2>&1 & "
        '$T tests/test_workspace_status.py -k "uv or toolchain" > logs/b.txt 2>&1 & '
        "$T scripts/hooks/tests/test_structure_check.py::test_x > logs/d.txt 2>&1 & "
        "wait; tail -n 6 logs/[abcd].txt; git status --short"
    )
    assert classes([call(held + ran, "1")]) == []
    assert sf.runs_tests(held + ran), "the runs themselves are still seen"
    assert not sf.runs_tests(held + "git status"), "assigned and never run"
    assert sf.held_expanded("P='pytest -q'; $P t/x.py $Q") == "; pytest -q t/x.py $Q"
    assert sf.whole_runs(held + "$T") == [""]
    assert sf.whole_runs(held + "${T} tests") == ["tests"]
    assert sf.whole_runs(held + "$TX tests") == [], "another variable's name"
    assert sf.whole_runs("export T='pytest -q'\n$T tests/x.py\nT='pytest'; $T") == [""]
    assert sf.whole_runs('PYTHONPATH="a" true; pytest -q') == [""], "a prefix is no assignment"


def test_the_first_run_after_a_suite_wide_change_is_the_targeted_one():
    """77e3c01d, retired four times and back: a fixer restored data-lake's dependency
    floors, relocked, and ran data-lake's whole suite -- which is every test the change
    touches (7458ed23 was a pytest config's `addopts`). The exact calls, in order."""
    tree = "C:\\Users\\alexa\\vs-code\\data-lake\\.claude\\worktrees\\keep-dependency-floors-0928"
    ran = (
        "cd /c/Users/alexa/vs-code/data-lake/.claude/worktrees/keep-dependency-floors-0928 && "
        'git diff --text uv.lock | grep "^[-+]" | grep -v "^[-+][-+]"; '
        "ls scripts/hooks/tests/test_ci_workflow_contract.py && .venv/Scripts/python.exe -m "
        "pytest -q -p no:cacheprovider --tb=short 2>&1 | tail -3"
    )
    floors = _tool("Edit", "e", file_path=f"{tree}\\pyproject.toml", old_string="a", new_string="b")
    relock = call(f"cd {tree} && uv lock 2>&1 | tail -3 && git diff --stat", "l")
    assert classes([floors, relock, call(ran, "1")]) == []
    assert classes([call("uv lock", "l"), call(ran, "1")]) == [], "a relock alone"
    for name in ("uv.lock", "conftest.py", "pytest.ini", "requirements-dev.txt", "package.json"):
        assert classes([_tool("Write", "w", file_path=f"x/{name}"), call(ran, "1")]) == [], name
    patch = (
        "apply_patch *** Begin Patch\n*** Update File: pyproject.toml\n@@\n-a\n+b\n*** End Patch"
    )
    assert classes([call(patch, "p"), call(ran, "1")]) == [], "a Codex patch of the file"


def test_a_suite_wide_change_excuses_one_whole_run_and_nothing_else():
    """The change is checked by the first whole run after it; the whole suite again, or
    after an ordinary edit, is the habit the detector exists for. A targeted run checks
    one file, not the change, so it leaves the excuse standing."""
    whole = ".venv/Scripts/python.exe -m pytest -q"
    floors = _tool("Edit", "e", file_path="pyproject.toml")
    assert classes([floors, call(whole, "1"), call(whole, "2")]) == ["full-suite"]
    targeted = call("python -m pytest tests/test_x.py -q", "t")
    assert classes([floors, targeted, call(whole, "2")]) == []
    assert classes([floors, targeted, call(whole, "2"), call(whole, "3")]) == ["full-suite"]
    again = call(f"{whole} && {whole}", "2")
    assert classes([floors, again]) == ["full-suite"], "twice in one command is twice"
    for path in ("scripts/x.py", "docs/pyproject.toml.md", "tests/test_uv.lock.py"):
        assert classes([_tool("Edit", "e", file_path=path), call(whole, "1")]) == ["full-suite"]
    synced = [call("uv sync", "s"), call(whole, "1")]
    assert classes(synced, besides=NOT_PROVISIONING) == ["full-suite"], "not a change"
    gate = call("python scripts/hooks/run_push_gate.py", "g")
    assert classes([floors, gate]) == ["full-suite"], "the push gate is still the gate's job"


def test_a_runtime_move_is_excused_its_baseline_run_and_one_on_the_result():
    """817904fc: skinamp's fixer, sent to move python 3.12 to 3.14, ran the suite whole
    before it touched a pin, and that baseline was filed as the habit."""
    red = fix_plan.Failure(
        kind=fix_plan.DEPENDABOT,
        project="skinamp",
        number=0,
        title="skinamp has 1 thing(s) no updater moves",
        url="",
        base="main",
        signature=(f"{fix_plan.RUNTIME_ENTRY}python 3.12 -> 3.14",),
    )
    sent = user(fix_prompts.coverage_prompt(red, "agent/fix-d"))
    baseline = call(".venv/Scripts/python scripts/run-tests.py --all 2>&1 | tail -15", "1")
    result_run = call(".venv/Scripts/python scripts/run-tests.py --all", "2")
    again = call(".venv/Scripts/python scripts/run-tests.py --all", "3")
    pin = _tool("Edit", "e", file_path=".python-version")
    assert classes([sent, baseline]) == []
    assert classes([sent, baseline, pin, result_run]) == []
    assert classes([sent, baseline, result_run]) == ["full-suite"], "nothing moved between"
    assert classes([sent, baseline, pin, result_run, again]) == ["full-suite"]

    # 4b4b6476: Claude Code killed the backgrounded run for memory, and the same command
    # given again is how `run-tests.py --all` goes on from the part it reached.
    started = result("Command running in background with ID: btrmpredk", "2", error=False)
    killed = STARVED_NOTICE.replace("<status>", "<tool-use-id>2</tool-use-id>\n<status>")
    ended = killed.replace("low on memory", "smoothly")
    before = [sent, baseline, pin, result_run, started]
    assert classes([*before, user(killed), again]) == []
    assert classes([*before, user(ended), again]) == ["full-suite"]

    # 28da8ca2, 52e07aba: devkit and homelab pin their Python in files that are no
    # `SUITE_WIDE_FILE`, so the run on the result was filed.
    config = _tool("Edit", "c", file_path=".devkit.toml")
    gate = _tool("Edit", "g", file_path=".github/workflows/pr-gate.yml")
    note = _tool("Write", "n", file_path="C:\\t\\logs\\friction.md")
    assert classes([sent, baseline, gate, config, result_run]) == []
    assert classes([sent, gate, baseline, config, result_run]) == []
    assert classes([sent, baseline, note, result_run]) == ["full-suite"], "a log moves nothing"
    assert classes([sent, baseline, config, result_run, gate, again]) == ["full-suite"]
    assert classes([sent, baseline, pin, result_run, gate, again]) == ["full-suite"]

    other = replace(red, signature=(f"{fix_plan.UNCOVERED_ENTRY}npm in /",))
    entry = user(fix_prompts.coverage_prompt(other, "agent/fix-d"))
    assert classes([entry, baseline]) == ["full-suite"], "no runtime to move"
    person = user("What does ' Move each runtime: ' in that prompt do?")
    assert classes([person, baseline]) == ["full-suite"], "nobody dispatched it"


def test_each_suite_root_is_excused_once_after_a_suite_wide_change():
    """A relock changes every test in both tiers: the vendored suite and the project's
    own are two roots, and running each whole once is checking the change, not a habit."""
    lock = _tool("Edit", "e", file_path="uv.lock")
    vendored = call(".venv/Scripts/python.exe -m pytest scripts/hooks/tests/ -q", "v")
    project = call(".venv/Scripts/python.exe -m pytest -q -p no:cacheprovider", "p")
    assert classes([lock, vendored, project]) == []
    assert classes([lock, vendored, project, call("pytest scripts/hooks/tests", "x")]) == [
        "full-suite"
    ]
    assert sf.whole_runs("pytest scripts\\hooks\\tests\\ -q && pytest -q; pytest t/x.py") == [
        "scripts/hooks/tests",
        "",
    ]
    assert sf.suite_root(" ./ -q") == "." and sf.suite_root(" tests/ tests/x.py") == "tests"


def test_a_whole_run_interrupted_at_collection_checked_nothing():
    """4812c0c7: a productivity-tracker session edited `tests/conftest.py`, ran its suite
    whole, and pytest stopped at one test file's import -- "Interrupted: 1 error during
    collection", no test run. Its rerun after the import fix was the first run to check
    the conftest change, and was filed as the habit. The exact calls, in order."""
    conftest = _tool("Edit", "e", file_path="C:\\t\\tests\\conftest.py")
    first = "ls tests/__init__.py 2>&1; .venv/Scripts/python -m pytest tests -q -p no:cacheprovider 2>&1 | tail -30"
    interrupted = (
        "ERROR tests/test_overlay_window.py\n"
        "!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!\n"
        "1 error in 0.58s"
    )
    fix = _tool("Edit", "f", file_path="C:\\t\\tests\\test_overlay_window.py")
    rerun = call(".venv/Scripts/python -m pytest tests -q -p no:cacheprovider 2>&1 | tail -30", "2")
    rows = [conftest, call(first, "1"), result(interrupted, "1", error=False), fix, rerun]
    assert classes(rows) == []
    assert classes([*rows, result("128 passed in 5.29s", "2", error=False), rerun]) == [
        "full-suite"
    ], "a whole run that ran the suite has checked the change"
    nothing = [conftest, call(first, "1"), result("no tests ran in 0.01s", "1"), rerun]
    assert classes(nothing) == [], "a run that collected nothing checked nothing"
    refused = [conftest, call(first, "1"), result(GUARD_REFUSAL, "1"), rerun]
    assert classes(refused) == [], "a run refused before it started checked nothing"
    passed = [conftest, call(first, "1"), result("95 passed in 3.28s", "1", error=False), rerun]
    assert classes(passed) == ["full-suite"]


def test_a_suite_wide_file_git_reports_changed_is_a_suite_wide_change():
    """493a237b: an ibkr_trader fixer's tree arrived with `uv.lock` relocked by its
    provisioning -- data-lake's pytest floor had moved -- and its first `git status`
    said so. Its whole-suite runs were what checked that; the transcript held no edit or
    relock of its own, so the detector filed them as the habit. The exact calls."""
    status = (
        "cat .claude/fixer.md; ls logs/gate; git status --short; git diff --stat",
        "# Fixer sessions\n| a | b |\nfailed-jobs.log\n M uv.lock\n uv.lock | 2 +-\n"
        " 1 file changed, 1 insertion(+), 1 deletion(-)\n",
    )
    lint = (
        ".venv/Scripts/python.exe -m ruff check src tests; .venv/Scripts/python.exe "
        "scripts/hooks/untested_symbols.py 2>&1 | tail -3; .venv/Scripts/python.exe -m pytest "
        "scripts/hooks/tests/ -q 2>&1 | tail -3"
    )
    rows = [
        call(status[0], "s"),
        result(status[1], "s", error=False),
        call(".venv/Scripts/python.exe -m pytest tests/test_ci_data_lake_pin.py -q", "t"),
        call(lint, "l"),
        call(".venv/Scripts/python.exe -m pytest -q -p no:cacheprovider 2>&1 | tail -3", "p"),
    ]
    assert classes(rows) == []
    assert classes([rows[0], result("", "s", error=False), *rows[2:]]) == ["full-suite"]
    # The lock stays dirty all session: reading it again excuses nothing new.
    rerun = [*rows, call(status[0], "s2"), result(status[1], "s2", error=False), rows[-1]]
    assert classes(rerun) == ["full-suite"]


@pytest.mark.parametrize(
    "command, text, changed",
    [
        ("git status --short", " M uv.lock\n?? notes.md\n", True),
        ("git status", "Changes not staged:\n\tmodified:   tests/conftest.py\n", True),
        ("git diff --stat", " pyproject.toml | 4 ++--\n", True),
        ("git diff", "diff --git a/package.json b/package.json\n", True),
        ("git status --short", "M  src/app.py\n?? uv.lock.bak\n", False),
        ("git status --short", " M docs/pyproject.toml.md\n", False),
        ("cat notes.txt", " M uv.lock\n", False),  # not git's answer about the tree
        ("git log --stat -1", " uv.lock | 2 +-\n", False),  # history, not the tree
    ],
)
def test_reports_suite_change_reads_git_s_answer_about_the_tree(command, text, changed):
    assert sf.reports_suite_change(command, text) is changed


def test_an_edit_call_carries_the_file_it_names():
    for key in ("file_path", "notebook_path"):
        [event] = st.claude_events(_tool("Edit", "e", **{key: "a/b.py"}), 1)
        assert event.path == "a/b.py", key
    [bash] = st.claude_events(call("ls", "1"), 1)
    assert bash.path == ""


@pytest.mark.parametrize(
    ("tool", "path", "ships"),
    [
        ("Edit", "C:\\t\\.devkit.toml", True),
        ("Write", "scripts/logs_reader.py", True),
        ("Write", "logs/ship-intent.md", False),
        ("Edit", "C:\\t\\logs\\friction.md", False),
        ("Read", ".devkit.toml", False),
    ],
)
def test_edits_the_tree_is_an_edit_of_a_file_that_ships(tool, path, ships):
    assert sf.edits_the_tree(st.Event("call", 1, tool=tool, path=path)) is ships


def test_changes_the_suite_reads_the_file_edited_and_the_command_run():
    def edit(path: str) -> st.Event:
        return st.Event("call", 1, tool="Edit", path=path)

    def run(command: str) -> st.Event:
        return st.Event("call", 1, command=command, tool="Bash")

    assert sf.changes_the_suite(edit("C:\\t\\pyproject.toml"))
    assert sf.changes_the_suite(edit("tests/conftest.py"))
    assert sf.changes_the_suite(edit("frontend/vitest.config.ts"))
    assert not sf.changes_the_suite(edit("scripts/pyproject_tools.py"))
    assert not sf.changes_the_suite(edit(""))
    read = st.Event("call", 1, tool="Read", path="pyproject.toml")
    assert not sf.changes_the_suite(read), "reading the manifest changes nothing"
    for command in ("uv lock --upgrade-package x", "cd t && uv add httpx", "npm uninstall y"):
        assert sf.changes_the_suite(run(command)), command
    for command in ("uv sync", "uv run pytest", "git diff uv.lock", "echo uv lock"):
        assert not sf.changes_the_suite(run(command)), command
    assert sf.changes_the_suite(run("apply_patch *** Begin Patch\n*** Add File: a/uv.lock\n"))


def test_session_findings_are_nothing_outside_the_workspace(tmp_path):
    chunk = st.Chunk(((1, call("sleep 99", "1")),), 0)
    assert sf.session_findings(tmp_path / "s.jsonl", chunk, "", tmp_path) == []
    assert sf.session_findings(tmp_path / "s.jsonl", chunk, "D:/elsewhere", tmp_path) == []
    [found] = sf.session_findings(tmp_path / "s.jsonl", chunk, str(tmp_path / "carameli"), tmp_path)
    assert (found.project, found.agent) == ("carameli", "claude")


def test_a_whole_suite_is_friction_only_where_the_scope_rule_asked_for_less(tmp_path):
    """0a4b17f3: a data-lake session ran this before its first edit. data-lake is held
    back from adoption and carries no session-scope rule, so nothing there asked for a
    targeted run -- its CLAUDE.md calls `run-tests.py` the suite -- and the row's detail
    was false about it. A tree that carries the rule still files; a tree gone defers to
    its project's checkout; neither there to read files, as before."""
    run = "python scripts/run-tests.py 2>&1 | tail -5; uv run pytest --cov=data_lake -q 2>&1 | tail -8"
    chunk = st.Chunk(((1, user("review the architecture")), (2, call(run, "1"))), 0)

    def kinds(cwd: Path) -> list[str]:
        return [
            f.kind for f in sf.session_findings(tmp_path / "s.jsonl", chunk, str(cwd), tmp_path)
        ]

    held, adopted = tmp_path / "data-lake", tmp_path / "ibkr_trader"
    for checkout in (held, adopted):
        (checkout / ".claude" / "rules").mkdir(parents=True)
    (adopted / sf.SCOPE_RULE).write_text(SCOPE_RULE_TEXT, encoding="utf-8")
    assert kinds(held) == []
    assert kinds(adopted) == ["full-suite"]
    gone = ".claude/worktrees/nifty-coalescing-lark"
    assert kinds(held / gone) == [], "the held project's checkout decides"
    assert kinds(adopted / gone) == ["full-suite"]
    assert kinds(tmp_path / "elsewhere") == ["full-suite"], "nothing to read: it stands"
    # The tree decides over its project's checkout while it is still there.
    assert not sf.asks_for_targeted_runs(str(held), tmp_path, "ibkr_trader")
    assert sf.asks_for_targeted_runs(str(tmp_path / "gone"), tmp_path, "ibkr_trader")
    assert not sf.asks_for_targeted_runs(str(tmp_path / "gone"), tmp_path, "data-lake")


# A scope rule as the vendored one reads since it named the spelling sessions type.
SCOPE_RULE_TEXT = (
    "# Rule: Stop at the change\n\n- run the whole test suite — `pytest tests`, or any run\n"
    "  naming no test file, however few tests it holds — or wait on a CI gate.\n"
)


def test_a_whole_suite_under_a_scope_rule_older_than_its_spelling_is_the_pull_owed(tmp_path):
    """8d219c5f, marked RECURRED: a social-scraper session ran `pytest tests` on
    v0.11.46, whose rule still said only "run the whole test suite" -- the spelling that
    retired the group last time landed four hours later and was in no release yet. That
    tree was never told, so the fix is the pull it owes, as for a heredoc ban."""
    run = ".venv\\Scripts\\python.exe -m pytest tests -q -p no:cacheprovider 2>&1"
    chunk = st.Chunk(((1, user("expand the scraper")), (2, call(run, "1"))), 0)
    stale, current = tmp_path / "social-scraper", tmp_path / "carameli"
    for checkout in (stale, current):
        (checkout / ".claude" / "rules").mkdir(parents=True)
    (stale / sf.SCOPE_RULE).write_text(
        "# Rule: Stop at the change\n\n- run the whole test suite, or wait on a CI gate.\n",
        encoding="utf-8",
    )
    (current / sf.SCOPE_RULE).write_text(SCOPE_RULE_TEXT, encoding="utf-8")

    def kinds(cwd: Path) -> list[str]:
        return [
            f.kind for f in sf.session_findings(tmp_path / "s.jsonl", chunk, str(cwd), tmp_path)
        ]

    assert kinds(stale) == []
    assert kinds(stale / ".claude/worktrees/federated-skipping-bee") == []
    assert kinds(current) == ["full-suite"]
    assert sf.asks_for_targeted_runs(str(REPO_ROOT), tmp_path, "devkit"), (
        "devkit's own rule carries the spelling the detector reads"
    )


def fresh_project(root: Path, *committed: str) -> Path:
    """A generated project's tree: the scope rule, and `committed` as its only history."""
    (root / ".claude" / "rules").mkdir(parents=True)
    (root / sf.SCOPE_RULE).write_text(SCOPE_RULE_TEXT, encoding="utf-8")
    (root / "tests").mkdir()
    for name in committed:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("def test_x():\n    pass\n", encoding="utf-8")
    for command in (
        ["init", "-q"],
        ["config", "core.hooksPath", str(root / ".nohooks")],
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "x"],
    ):
        subprocess.run(["git", *command], cwd=root, check=True, capture_output=True)
    return root


def test_a_whole_run_of_a_suite_the_session_is_writing_is_the_targeted_run(tmp_path):
    """435e2137: an agent-terminal session building a project from its generated commit
    ran `pytest tests` over the 16 test files it had written, the one `test_smoke.py` it
    was generated with beside them. With no suite older than the work, naming every file
    would have run the same tests: nothing was wasted, and nothing could have narrowed it."""
    run = ".venv\\Scripts\\python.exe -m pytest tests -q --no-header 2>&1 | Select-Object -Last 2"
    chunk = st.Chunk(((1, user("build me a terminal")), (2, call(run, "1"))), 0)

    def kinds(cwd: Path) -> list[str]:
        return [
            f.kind for f in sf.session_findings(tmp_path / "s.jsonl", chunk, str(cwd), tmp_path)
        ]

    fresh = fresh_project(
        tmp_path / "fresh", "tests/test_smoke.py", f"{sf.VENDORED_TESTS}test_vendored.py"
    )
    (fresh / "tests" / "test_app.py").write_text("def test_y():\n    pass\n", encoding="utf-8")
    assert kinds(fresh) == []
    grown = fresh_project(tmp_path / "grown", "tests/test_smoke.py", "tests/e2e/test_app.py")
    assert kinds(grown) == ["full-suite"], "two committed test files are a suite to narrow"


def test_a_suite_only_git_can_vouch_for_is_never_called_new(tmp_path):
    """No repository, a tree gone or git failing says nothing about the suite's age, so
    the finding stands -- and a hard failure must not cost the harvest."""
    assert not sf.suite_is_this_change(str(tmp_path / "gone"))
    (tmp_path / "plain").mkdir()
    assert not sf.suite_is_this_change(str(tmp_path / "plain"))

    def broken(*_args, **_kwargs):
        raise OSError("no git")

    assert not sf.suite_is_this_change(str(tmp_path), runner=broken)
    empty = subprocess.CompletedProcess([], 0, "\n", "")
    assert sf.suite_is_this_change(str(tmp_path), runner=lambda *a, **k: empty)


def test_a_wait_is_friction_only_where_the_rule_says_how_to_wait(tmp_path):
    """45bd36c5: a sports_betting session on v0.11.32 (`devkit.onHold`) was filed hours
    after v0.11.41 shipped the instruction. Its copy lacked it, so the fix was the pull its
    project is held from, not a devkit change. A dispatched session was told in its prompt."""
    wait = "sleep 120 && gh pr checks 5"

    def kinds(cwd: Path, opening: str = "build the overlay") -> list[str]:
        chunk = st.Chunk(((1, user(opening)), (2, call(wait, "1"))), 0)
        return [
            f.kind for f in sf.session_findings(tmp_path / "s.jsonl", chunk, str(cwd), tmp_path)
        ]

    held, current = tmp_path / "sports_betting", tmp_path / "carameli"
    for checkout in (held, current):
        (checkout / ".claude" / "rules").mkdir(parents=True)
    (held / sf.ENGINEERING_RULE).write_text(
        "Waiting costs turns.\n",
        encoding="utf-8",
    )
    (current / sf.ENGINEERING_RULE).write_text(f"{sf.WAITING_CLAUSE}\n", encoding="utf-8")
    assert kinds(held) == []
    assert kinds(current) == ["poll"]
    gone = ".claude/worktrees/harmonic-humming-kay"
    assert kinds(held / gone) == [], "the held project's checkout decides"
    assert kinds(current / gone) == ["poll"]
    assert kinds(tmp_path / "elsewhere") == ["poll"], "nothing to read: it stands"
    assert kinds(held, f"You are a fixer. ... {sf.DISPATCHED} ...") == ["poll"]


@pytest.mark.parametrize(
    "command",
    [
        "uv sync --all-extras",
        "cd ../tree && uv venv .venv",
        "uv pip install -e .[dev]",
        ".venv/Scripts/python.exe -m pip install -e .[dev]",
        "pip install pytest",
        "python -m venv .venv",
        "npm ci --prefix frontend",
        "npm install",
        'python "$DEVKIT_DIR/scripts/worktree.py" provision . --yes',
    ],
)
def test_provisioning_a_tree_by_hand_is_friction(command):
    """The turns #806 took tests off project sessions to save. `run-tests.py` does all of
    it since they came back, so a session doing it itself is the signal to watch."""
    assert classes([call(command, "1"), result("ok", "1", error=False)]) == ["hand-provision"]


@pytest.mark.parametrize(
    "command",
    [
        "npm install -D vitest",  # a dependency added: the change, not provisioning
        'grep -n "uv sync" README.md',
        'git commit -m "uv sync now runs in the runner"',
        'cd "$TMP/probe" && uv venv',  # research in a scratch directory
        "python scripts/run-tests.py tests/test_x.py",
    ],
)
def test_what_only_names_provisioning_or_does_it_elsewhere_is_not(command):
    assert classes([call(command, "1"), result("ok", "1", error=False)]) == []


@pytest.mark.parametrize(
    ("command", "filed"),
    [
        # The call as filed, cut: the clone is provisioned, then the tree's tests run.
        (
            "cd $CLAUDE_JOB_DIR/tmp/sprite-bench; uv sync -q --all-extras --all-groups; "
            ".venv/Scripts/python.exe scripts/lint-all.py > ../sb-lint.txt 2>&1 & P1=$!; "
            "cd C:/ws/devkit/.claude/worktrees/audit; "
            ".venv/Scripts/python.exe scripts/run-tests.py --only tests/test_x.py",
            [],
        ),
        ("cd /tmp/clone\nuv sync\ncd /c/ws/devkit", []),
        ("uv sync; cd /tmp/clone && git log -1", ["hand-provision"]),
        ("cd /tmp/clone && uv sync; cd /c/ws/devkit && uv sync", ["hand-provision"]),
    ],
)
def test_provisioning_is_judged_by_the_directory_it_runs_in(command, filed):
    """0efc78bb: a devkit session fixing sprite-bench's red `main` ran `uv sync` in the
    clone it had made under its job's `tmp/`, then stepped back to its own tree in the same
    call. The call's last `cd` was read as where all of it ran, so the clone's `uv sync`
    was filed as the tree's -- and a `cd` to scratch afterwards excused the tree's own."""
    assert classes([call(command, "1"), result("ok", "1", error=False)]) == filed


def test_hand_provisioning_is_friction_only_where_the_scope_rule_bans_it(tmp_path):
    """A fixer is told to provision (`.claude/fixer.md`), and a project on a rule from
    before tests came back was told nothing; neither is filed."""

    def kinds(cwd: Path, opening: str = "add the overlay") -> list[str]:
        chunk = st.Chunk(((1, user(opening)), (2, call("uv sync", "1"))), 0)
        return [
            f.kind for f in sf.session_findings(tmp_path / "s.jsonl", chunk, str(cwd), tmp_path)
        ]

    held, current = tmp_path / "sports_betting", tmp_path / "carameli"
    for checkout in (held, current):
        (checkout / ".claude" / "rules").mkdir(parents=True)
    (held / sf.SCOPE_RULE).write_text("- run any tests at all\n", encoding="utf-8")
    (current / sf.SCOPE_RULE).write_text(f"- {sf.HAND_PROVISION_BAN}: no\n", encoding="utf-8")
    assert kinds(held) == []
    assert kinds(current) == ["hand-provision"]
    assert kinds(current, f"You are a fixer. ... {sf.DISPATCHED} ...") == []
    assert kinds(tmp_path) == [], "the workspace root has no rule to break"
    assert sf.bans_hand_provisioning(str(REPO_ROOT), tmp_path, "devkit"), (
        "devkit's own rule carries the ban in the spelling the detector reads"
    )


def test_a_robo_qa_session_provisions_as_a_fixer_does():
    """ce02d69f: a QA of ibkr_trader's transformers bump installed the `sentiment` extra to
    run the real model, as its prompt's "tests and provisioning included" lets it, and was
    filed: the detector knew only the fix pass's own openings."""
    qa = user(robo_qa.brief("p", "a" * 40, [], qa_state.State()))
    sync = call("uv sync --locked --extra sentiment", "1")
    assert classes([qa, sync]) == []
    assert classes([user("go"), sync]) == ["hand-provision"], "a project session's still is"


def test_a_later_chunk_of_a_dispatched_session_may_provision_too(tmp_path):
    """The harvest reads a transcript in chunks and only the first holds the opening
    message; the mark in the tree the pass cut is what a later one has."""
    (tmp_path / sf.SCOPE_RULE).parent.mkdir(parents=True)
    (tmp_path / sf.SCOPE_RULE).write_text(f"- {sf.HAND_PROVISION_BAN}\n", encoding="utf-8")
    events = [st.Event("call", 1, tool="Bash", command="uv sync", call_id="1")]

    def kinds() -> list[str]:
        return [row[0] for row in sf.judged(events, str(tmp_path), tmp_path.parent)]

    assert kinds() == ["hand-provision"]
    (tmp_path / sf.ORIGIN_FILE).parent.mkdir(parents=True)
    (tmp_path / sf.ORIGIN_FILE).write_text("fix-pass\n", encoding="utf-8")
    assert kinds() == []


def test_no_working_directory_is_no_tree_the_pass_cut(tmp_path, monkeypatch):
    """An unknown cwd is not this process's own, which can be a fixer's tree."""
    (tmp_path / sf.ORIGIN_FILE).parent.mkdir(parents=True)
    (tmp_path / sf.ORIGIN_FILE).write_text("fix-pass\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert sf.cut_by_the_pass(str(tmp_path))
    assert not sf.cut_by_the_pass("")


# --- measuring the sessions' own test runs: `measure` ----------------------------------------


def _session(ws: Path, name: str, cwd: Path, began: _dt.datetime, *rows: dict) -> Path:
    stamp = began.isoformat().replace("+00:00", "Z")
    stamped = [{**row, "timestamp": stamp} for row in rows]
    return transcript(ws / ".t" / f"{name}.jsonl", stamped, str(cwd))


def test_measure_counts_the_windows_project_sessions_by_how_their_tests_went(tmp_path):
    """What `checks/session-test-runs.toml` reads: sessions that tested, sessions that
    provisioned by hand, and sessions whose test run broke on the tree, not on a test."""
    ws = tmp_path / "ws"
    proj = ws / "carameli"
    (proj / ".claude" / "rules").mkdir(parents=True)
    (proj / sf.SCOPE_RULE).write_text(f"- {sf.HAND_PROVISION_BAN}\n", encoding="utf-8")
    new, old = NOW - _dt.timedelta(hours=1), NOW - _dt.timedelta(days=5)
    tests = call("python scripts/run-tests.py tests/test_x.py", "1")
    sync = call("uv sync", "2")
    ok = result("ok", "1", error=False)
    unprovisioned = result("toolchain: could not give this tree a pytest to run x.py with", "1")
    fixer = user(f"You are a fixer. ... {sf.DISPATCHED} ...")
    go = user("go")
    paths = [
        _session(ws, "green", proj, new, go, tests, ok),
        _session(ws, "hand", proj, new, go, sync),
        _session(ws, "broke", proj, new, go, tests, unprovisioned),
        _session(ws, "fixer", proj, new, fixer, sync, tests),
        _session(ws, "old", proj, old, go, sync, tests),
        _session(ws, "root", ws, new, go, tests),
    ]
    found = sf.measure(ws, NOW - _dt.timedelta(days=30), NOW, paths)
    assert found == sf.ProjectTestRuns(sessions_tested=2, hand_provisions=1, broken_test_runs=1)
    assert found.lines() == ["sessions_tested = 2", "hand_provisions = 1", "broken_test_runs = 1"]
    assert sf.measure(ws, NOW, NOW, paths) == sf.ProjectTestRuns(), "nothing began after since"


def test_measure_reads_a_missing_pytest_on_a_test_run_as_broken(tmp_path):
    ws = tmp_path / "ws"
    proj = ws / "carameli"
    proj.mkdir(parents=True)
    tests = "python scripts/run-tests.py tests/test_x.py"
    path = _session(
        ws,
        "s",
        proj,
        NOW - _dt.timedelta(hours=1),
        user("go"),
        call(tests, "1"),
        result("Exit code 1\nModuleNotFoundError: No module named 'pytest'", "1"),
    )
    found = sf.measure(ws, NOW - _dt.timedelta(days=1), NOW, [path])
    assert found.broken_test_runs == 1


def test_the_measure_cli_prints_name_value_lines(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sf.st, "transcripts", lambda: [])
    assert sf.main(["--measure", "--root", str(tmp_path), "--since", "2026-12-17"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "sessions_tested = 0",
        "hand_provisions = 0",
        "broken_test_runs = 0",
    ]


def test_a_poll_is_friction_only_where_the_rules_say_how_to_wait(tmp_path):
    """507a7a04: a person's session at the workspace root, which is no project and loads no
    rules, paced a merge inside a script it ran. Filed against a project named `vs-code`."""
    wait = (
        "cat > pushpr.sh <<'E'\nfor i in $(seq 1 24); do s=$(gh pr view $1); "
        'case "$s" in MERGED*) break;; esac; sleep 10; done; echo "PR $1: $s"\nE\n'
        "bash pushpr.sh 19 worktree-tab"
    )

    def kinds(cwd: Path, opening: str = "unblock my PRs") -> list[str]:
        chunk = st.Chunk(((1, user(opening)), (2, call(wait, "1"))), 0)
        return [
            f.kind for f in sf.session_findings(tmp_path / "s.jsonl", chunk, str(cwd), tmp_path)
        ]

    project = tmp_path / "carameli"
    (project / ".claude" / "rules").mkdir(parents=True)
    (project / sf.ENGINEERING_RULE).write_text(f"{sf.WAITING_RULE}\n", encoding="utf-8")
    assert kinds(tmp_path) == [], "the workspace root has no rule to break"
    assert kinds(project) == ["poll"]
    assert kinds(tmp_path, f"You are a fixer. ... {sf.DISPATCHED} ...") == ["poll"]
    assert kinds(tmp_path / "elsewhere") == ["poll"], "nothing to read: it stands"
    assert sf.asks_for_backgrounded_waits(str(REPO_ROOT), tmp_path, "devkit"), (
        "devkit's own rule carries the section in the spelling the detector reads"
    )


def test_a_poll_is_judged_by_the_always_loaded_rule_alone(tmp_path):
    """5b7313ea, 22 resolutions: a person's session in a devkit tree polled a reboot, and
    the tree's `fixer.md` counted as telling it how to wait, though a person's session
    never loads that file. Only `engineering.md` tells it: its clause, or the section an
    old copy carried."""
    (tmp_path / ".claude" / "rules").mkdir(parents=True)
    (tmp_path / sf.ENGINEERING_RULE).write_text("no section here\n", encoding="utf-8")
    (tmp_path / sf.FIXER_RULE).write_text(f"{sf.WAITING_RULE}\n", encoding="utf-8")
    assert not sf.asks_for_backgrounded_waits(str(tmp_path), tmp_path, "x"), "fixer.md alone"
    (tmp_path / sf.ENGINEERING_RULE).write_text(f"{sf.WAITING_CLAUSE}\n", encoding="utf-8")
    assert sf.asks_for_backgrounded_waits(str(tmp_path), tmp_path, "x")
    old = tmp_path / "old"
    (old / ".claude" / "rules").mkdir(parents=True)
    (old / sf.ENGINEERING_RULE).write_text(f"{sf.WAITING_RULE}\n", encoding="utf-8")
    assert sf.asks_for_backgrounded_waits(str(old), tmp_path, "x"), "no fixer.md: old copy"


def test_a_bare_run_tests_is_whole_only_where_the_runner_defaults_to_the_suite(tmp_path):
    """0a9897d7, retired six times before: a fixer ran devkit's `run-tests.py` bare, which
    printed "7 test file(s) for 15 changed path(s) ... --all runs the suite". devkit's
    runner and the template's run the tests for what changed; only `--all` or a suite
    root is the suite. A project runner with no `--all` still runs everything bare."""
    ran = ".venv/Scripts/python.exe scripts/run-tests.py 2>&1 | tail -20; cat logs/test-failures.log | head -60"
    events = [e for e in st.claude_events(call(ran, "1"), 1)]
    assert sf.detect(events, targeted_runner=True) == []
    assert [cls for cls, _, _ in sf.detect(events)] == ["full-suite"]
    assert sf.whole_runs("python scripts/run-tests.py --all", targeted_runner=True) == [""]
    assert sf.whole_runs("python scripts/run-tests.py tests", targeted_runner=True) == ["tests"]
    assert sf.whole_runs("python scripts/run-tests.py --changed", targeted_runner=True) == []
    assert sf.whole_runs("python scripts/run-tests.py; pytest -q", targeted_runner=True) == [""]

    chunk = st.Chunk(((1, user("fix it")), (2, call(ran, "1"))), 0)
    targeted, whole = tmp_path / "devkit", tmp_path / "social-scraper"
    for checkout in (targeted, whole):
        (checkout / ".claude" / "rules").mkdir(parents=True)
        (checkout / sf.SCOPE_RULE).write_text(SCOPE_RULE_TEXT, encoding="utf-8")
        (checkout / "scripts").mkdir()
    (targeted / sf.RUNNER).write_text(
        'parser.add_argument("--all", action="store_true")\n', encoding="utf-8"
    )
    (whole / sf.RUNNER).write_text("subprocess.run(['pytest'])\n", encoding="utf-8")

    def kinds(cwd: Path) -> list[str]:
        return [
            f.kind for f in sf.session_findings(tmp_path / "s.jsonl", chunk, str(cwd), tmp_path)
        ]

    assert kinds(targeted) == []
    assert kinds(targeted / ".claude/worktrees/gone") == [], "the checkout's runner decides"
    assert kinds(whole) == ["full-suite"]
    assert kinds(tmp_path / "elsewhere") == ["full-suite"], "no runner to read: it stands"
    events = st.events(tmp_path / "s.jsonl", chunk.rows)
    assert sf.judged(events, str(targeted), tmp_path) == [], "the supervisor's audit agrees"
    assert [row[0] for row in sf.judged(events, str(whole), tmp_path)] == ["full-suite"]
    assert (REPO_ROOT / sf.RUNNER).is_file() and sf.runner_defaults_targeted(
        str(REPO_ROOT), tmp_path, "devkit"
    ), "devkit's own runner is the one 0a9897d7 ran"
    template = REPO_ROOT / "templates" / "core" / "scripts" / "run-tests.py.tmpl"
    assert sf.TARGETED_RUNNER.search(template.read_text(encoding="utf-8")), (
        "and every generated one"
    )


def test_an_api_request_blob_is_not_a_second_call_or_result():
    """Supervision 2026-10-18: Claude Code began writing each message it sends the API
    again as an `api-request-blob` row, content blocks and all. Read as events, devkit
    #655's fixer made 15 calls where it made 10, its audit lines showed every call twice,
    and a refused call would have been two failures to the detectors."""
    grep = {
        "type": "tool_use",
        "id": "toolu_grep",
        "name": "Grep",
        "input": {"pattern": "never started a (workflow )?step", "output_mode": "content"},
    }
    refused = {
        "type": "tool_result",
        "tool_use_id": "toolu_grep",
        "content": "No matches found",
        "is_error": True,
    }

    def blob(role: str, block: dict) -> dict:
        return {
            "type": "api-request-blob",
            "sessionId": "9219d84f-945a-4dee-9f37-8a249947d619",
            "hash": "36af883c",
            "message": {"role": role, "content": [block]},
        }

    rows = (
        (1, {"type": "assistant", "message": {"role": "assistant", "content": [grep]}}),
        (2, blob("assistant", grep)),
        (3, {"type": "user", "message": {"role": "user", "content": [refused]}}),
        (4, blob("user", refused)),
    )
    events = st.events(Path("s.jsonl"), rows)
    assert [(e.kind, e.line) for e in events] == [("call", 1), ("result", 3)]


def test_runs_suite_bare_is_a_tree_whose_own_runner_has_no_targeted_default(tmp_path):
    """028caaaf: what the fix pass tells a fixer as a fact of its tree. A runner taking
    `--all` is targeted bare, one without is the suite, and no runner is neither."""
    targeted, whole, none = tmp_path / "devkit", tmp_path / "carameli", tmp_path / "bare"
    for tree in (targeted, whole, none):
        (tree / "scripts").mkdir(parents=True)
    (targeted / sf.RUNNER).write_text(
        'parser.add_argument("--all", action="store_true")\n', encoding="utf-8"
    )
    (whole / sf.RUNNER).write_text("subprocess.run(['pytest'])\n", encoding="utf-8")
    assert not sf.runs_suite_bare(targeted)
    assert sf.runs_suite_bare(whole)
    assert not sf.runs_suite_bare(none), "nothing to run bare"
    assert not sf.runs_suite_bare(REPO_ROOT), "devkit's own runner is targeted"


def test_a_hardware_probe_that_finds_no_tool_is_an_answer_not_a_gap():
    """1ae862a1: photolab's survey for a GPU. A real tool in the same shape stays filed."""
    survey = "docker ps | head -5; nvidia-smi --query-gpu=name --format=csv 2>&1 | head -3"
    said = "/usr/bin/bash: line 1: nvidia-smi: command not found"
    assert sf._result_class(said, survey) == ("", "")
    assert sf._result_class(said.replace("nvidia-smi", "uv"), survey) == (
        "environment",
        "uv: command not found",
    )


def test_a_lookup_of_a_tool_is_answered_by_its_absence():
    """3c59e222: a fixer on the desktop PR asked whether this machine had `dotnet` -- the
    exact call and output -- and moved on when it did not. No project here builds .NET and
    no test spawns it, so nothing was owed. The final `git log` is why an exit 0 was read."""
    ran = (
        "ls .venv/Scripts/python.exe; which dotnet; dotnet --list-runtimes 2>&1 | head; "
        'which docker wsl; grep -rn "EnableWindowsTargeting" templates | head; '
        'grep -n "dotnet" -r templates/features/desktop --include=*.md --include=*.tmpl -l '
        "| head; git log --oneline -3"
    )
    said = (
        ".venv/Scripts/python.exe\nwhich: no dotnet in (/c/Users/alexa/bin:/mingw64/bin)\n"
        "/usr/bin/bash: line 1: dotnet: command not found\n"
        "/c/WINDOWS/system32/wsl\n833f7a5 Release v0.11.78 (#719)"
    )
    assert classes([call(ran, "1"), result(said, "1", error=False)]) == []
    assert classes([call(ran, "1"), result(said, "1")]) == []


@pytest.mark.parametrize(
    "asked",
    [
        "which uv; uv --version",
        "which -a uv && uv version",
        "command -v uv; uv -V 2>&1 | head -1",
        "type uv; uv --help",
        "where.exe uv; uv --info",
        "(Get-Command uv -ErrorAction SilentlyContinue).Source; uv --version",
        "which docker uv; docker ps; uv --list-pythons",
        "which uv\nuv --version",
    ],
)
def test_each_spelling_of_a_lookup_answers_for_the_tool_it_named(asked):
    said = "/usr/bin/bash: line 1: uv: command not found"
    assert sf.looked_up("uv", asked), asked
    assert sf._result_class(said, asked) == ("", ""), asked


@pytest.mark.parametrize(
    "ran",
    [
        "uv --version",  # asked of the tool alone: a survey proves nothing
        "docker ps; uv --version",
        "which uv; uv sync",  # it was the work, and the lookup only came first
        "which uv; uv --version; uv sync",
        "which uv; uv",
        "which uv; (uv sync)",
        "which uv || uv sync",
        "if which uv; then uv sync; fi",
        "which docker; uv --version",  # looked up something else
        "grep 'which uv' notes.md; uv --version",  # quoted, so nothing asked
        "echo which uv; uv --version",
        "which uvx; uv --version",
    ],
)
def test_a_tool_the_call_needed_stays_filed_whatever_else_it_asked(ran):
    said = "/usr/bin/bash: line 1: uv: command not found"
    assert sf._result_class(said, ran) == ("environment", "uv: command not found"), ran


def test_a_version_asked_of_another_pc_is_answered_by_its_absence():
    """e0cd10bd: the checker of `runtimes-stay-current` asked desktop-b9fc8vp for its
    runtimes -- the exact call -- and that PC having no .NET was filed as a gap here."""
    ran = (
        "ssh -o BatchMode=yes -o ConnectTimeout=10 desktop-b9fc8vp "
        '"docker ps --format \\"{{.Image}} | {{.CreatedAt}} | {{.Names}}\\" & node --version '
        '& python --version & where python & where node & dotnet --list-runtimes"'
    )
    said = (
        "Exit code 1\nv26.15.1\nPython 3.14.7\n'dotnet' is not recognized as an internal or "
        "external command,\r\noperable program or batch file."
    )
    assert classes([call(ran, "1"), result(said, "1")]) == []


@pytest.mark.parametrize(
    ("ran", "answered"),
    [
        ("ssh pc 'uv --version'", True),
        ("cd x; ssh pc 'node -v; uv --version'", True),
        ("ssh pc 'uv sync'", False),  # its work there
        ("ssh pc 'uv --version && uv sync'", False),
        ("ssh pc 'uv'", False),
        ("ssh pc 'node -v'; uv --version", False),  # run here
        ("ssh pc 'uv --version'; uv --version", False),  # which of the two is not said
        ("echo 'ssh pc'; bash -c 'uv --version'", False),
        ("ssh pc 'node -v'", False),  # never asked for it
    ],
)
def test_asked_of_a_pc_is_a_version_wanted_there_and_nowhere_else(ran, answered):
    assert sf.asked_of_a_pc("uv", ran) is answered


def test_a_module_missing_at_the_workspace_root_is_owed_by_no_tree(tmp_path):
    """308378fa: a scratch scan at `vs-code/` wanted `boto3`, a project under that root
    imports it, and so it read as this tree's own dependency. A real tree stays filed."""
    ran = 'python "$TEMP/lake_scan.py"'
    said = "ModuleNotFoundError: No module named 'boto3'"
    rows = [call(ran, "1"), result(said, "1")]
    events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
    tree = tmp_path / "data-lake"
    tree.mkdir()
    (tree / "lake.py").write_text("import boto3\n", encoding="utf-8")
    assert [row[0] for row in sf.judged(events, str(tree), tmp_path)] == ["environment"]
    assert sf.judged(events, str(tmp_path), tmp_path) == []


def test_the_machines_python_in_a_tree_with_its_own_venv_is_no_missing_environment(tmp_path):
    """The supervisor of 2026-10-01 filed against itself: it ran pytest on the machine's
    python in a tree whose `.venv` was there all along. A tree with no `.venv` of its own
    is the environment that is missing, and stays filed (4eab478e, 2026-09-29)."""
    ran = 'python -m pytest tests/test_session_trees.py -q -k "engine" 2>&1 | tail -5'
    said = "C:\\Users\\alexa\\AppData\\Local\\Python\\pythoncore-3.14-64\\python.exe: No module named pytest"
    rows = [call(ran, "1"), result(said, "1", error=False)]
    events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
    tree = tmp_path / "devkit" / ".claude" / "worktrees" / "pinwheel"
    tree.mkdir(parents=True)
    assert [row[0] for row in sf.judged(events, str(tree), tmp_path)] == ["environment"]
    (tree / ".venv" / "Scripts").mkdir(parents=True)
    (tree / ".venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")
    assert sf.has_own_venv(str(tree)) and not sf.has_own_venv("")
    assert sf.judged(events, str(tree), tmp_path) == []
    venv_ran = [call(".venv/Scripts/python -m pytest tests/x.py", "2"), result(said, "2")]
    venv_events = [e for n, row in enumerate(venv_ran, 1) for e in st.claude_events(row, n)]
    assert [row[0] for row in sf.judged(venv_events, str(tree), tmp_path)] == ["environment"], (
        "the tree's own interpreter missing pytest is the environment"
    )


def test_the_machines_python_by_its_path_is_the_machines_python_too(tmp_path):
    """5d1b4c68, the call's own statement: a QA session ran a photolab tree's tests on the
    machine's python on purpose, by its full path, and its missing PIL was filed."""
    ran = (
        '(cd $T/ws/photolab/.claude/worktrees/qa-bare; echo "--- machine python stays"; '
        "C:/Python314/python.exe -m pytest -q --tb=line tests/test_routes.py 2>&1 | tail -4)"
    )
    said = "E   ModuleNotFoundError: No module named 'PIL'"
    rows = [call(ran, "1"), result(said, "1")]
    events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
    tree = _git_tree(tmp_path / "photolab", {"app.py": "import PIL\n"})
    assert [row[0] for row in sf.judged(events, str(tree), tmp_path)] == ["environment"]
    (tree / ".venv" / "Scripts").mkdir(parents=True)
    (tree / ".venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")
    assert sf.judged(events, str(tree), tmp_path) == []
    for machine in (
        "/usr/bin/python3 -m pytest",
        "(python -c 'x')",
        "& 'C:\\Program Files\\Python314\\python.exe' -m pytest",
    ):
        assert sf.BARE_INTERPRETER.search(machine), machine
    for own in (
        "C:/w/tree/.venv/Scripts/python.exe -m pytest",
        "/w/tree/venv/bin/python -m pytest",
        '"C:/w/my tree/.venv/Scripts/python.exe" -m pytest',
        ".venv/Scripts/python.exe -m pytest",
    ):
        assert not sf.BARE_INTERPRETER.search(own), own


def test_the_machines_python_c_in_a_tree_with_its_own_venv_is_no_missing_environment(tmp_path):
    """9b16713a, the exact call: a social-scraper session read parquet with the machine's
    `python -c` while its tree's `.venv` held the pyarrow the tree imports."""
    ran = (
        'cd /c/Users/alexa/vs-code && grep -n "ARCHIVE_S3_PREFIX" sports_betting/.env.example; '
        'cd data-lake/data/archive && python -c "\nimport pyarrow.dataset as ds\n'
        "for d in ['sports_odds']:\n    t=ds.dataset(d,format='parquet').to_table()\n\""
    )
    said = "Exit code 1\nModuleNotFoundError: No module named 'pyarrow'"
    rows = [call(ran, "1"), result(said, "1")]
    events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
    tree = _git_tree(tmp_path / "social-scraper", {"archive.py": "import pyarrow as pa\n"})
    assert [row[0] for row in sf.judged(events, str(tree), tmp_path)] == ["environment"]
    (tree / ".venv" / "Scripts").mkdir(parents=True)
    (tree / ".venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")
    assert sf.judged(events, str(tree), tmp_path) == []
    for spelled in ("python -I -c 'x'", "python3 -X utf8 -m pytest", "py -3 -Im pytest"):
        assert sf.BARE_INTERPRETER.search(spelled), f"3310eb1d: flags first, {spelled}"
    assert not sf.BARE_INTERPRETER.search("python -I scripts/x.py"), "a script is no -c"
    own = [call('.venv/Scripts/python.exe -c "import json; x()"', "2"), result(said, "2")]
    own_events = [e for n, row in enumerate(own, 1) for e in st.claude_events(row, n)]
    assert [row[0] for row in sf.judged(own_events, str(tree), tmp_path)] == ["environment"], (
        "the tree's own interpreter missing it is the environment"
    )


def test_a_session_whose_skill_runs_the_suite_whole_was_asked_for_the_whole_run():
    """3db42b06, filed after five retirements: a `/supervise-fix-pass` session ran the
    POSIX rehearsal's suite whole, which that skill's checklist tells the supervisor to
    run before each iteration. The exact call; the invocation row as Claude Code writes it."""
    ran = (
        '$env:PYTHONPATH = "tests"; .venv\\Scripts\\python.exe -m pytest -p '
        'posix_rehearsal_plugin -p no:cacheprovider -v -n 4 > "$env:TEMP\\ps-full.txt" 2>&1; '
        '"exit=$LASTEXITCODE"'
    )
    invoked = user(
        "<command-message>supervise-fix-pass</command-message>\n"
        "<command-name>/supervise-fix-pass</command-name>\n<command-args>3</command-args>"
    )
    assert classes([invoked, call(ran, "1")]) == []
    assert classes([call(ran, "1")]) == ["full-suite"], "no skill asked for it"
    ship = user("<command-message>ship</command-message>\n<command-name>/ship</command-name>")
    assert classes([ship, call(ran, "1")]) == ["full-suite"], "a skill that does not ask"
    gate = call("python scripts/precommit/run_push_gate.py", "g")
    assert classes([invoked, gate]) == [], "the gate is on the supervisor's checklist too"


def test_a_session_sent_to_move_a_runtime_was_asked_for_the_whole_run():
    """d14ab424: a fixer sent to move host-scripts from Python 3.12 to 3.14 ran the suite
    whole for its baseline, before any edit. Every test reads the interpreter, so the
    whole suite is what the move touches. The exact call."""
    ran = (
        ".venv/Scripts/python.exe scripts/run-tests.py --all 2>&1 | tail -20; "
        "git ls-files host_scripts README.md; grep -n -i python README.md"
    )
    sent = "You are a fixer session dispatched by the fix pass. "
    move = user(f"{sent}Move each runtime: python 3.12 -> 3.14. Every place that pins it")
    assert classes([move, call(ran, "1")]) == []
    assert classes([user(f"{sent}Bump urllib3."), call(ran, "1")]) == ["full-suite"]
    asked = user("What does Move each runtime: mean in that prompt?")
    assert classes([asked, call(ran, "1")]) == ["full-suite"], "nobody dispatched it"


@pytest.mark.parametrize("skill", sorted(sf.WHOLE_SUITE_SKILLS))
def test_each_skill_excused_a_whole_run_still_asks_for_one(skill):
    """The exemption holds only while the skill's own checklist runs the suite whole:
    once it stops naming the rehearsal, a whole run there is the habit again."""
    text = (REPO_ROOT / ".claude" / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    assert "scripts/posix-rehearsal.py" in text


def test_a_bisect_is_not_one_command_failing_again():
    """967e40ba: a session bisected an order-dependent failure with a scratch script, a
    different range each call. The key was `normalize` cut to 90 characters, so the
    script's path filled it before the ranges began: seven calls, filed as one repeated."""
    script = (
        '& "C:\\Users\\alexa\\AppData\\Local\\Temp\\claude\\C--Users-alexa-vs-code-devkit\\'
        'bad2b8fc-e5ba-481a-ba2b-498fd0ccce44\\scratchpad\\bisect.ps1"'
    )
    ranges = ("0 50", '"0-50"', '"25-50"', '"38-50"', '"41-44,49-50"', '"42-43,49-50"')
    rows = []
    for i, args in enumerate(ranges):
        rows += [call(f"{script} {args}", str(i)), result("Exit code 1", str(i))]
    assert classes(rows) == []
    again = [
        row
        for i in range(3)
        for row in (call(f"{script} 0 50", f"a{i}"), result("Exit code 1", f"a{i}"))
    ]
    [(cls, what, _)] = sf.detect(
        [e for n, r in enumerate(again, 1) for e in st.claude_events(r, n)]
    )
    assert cls == "repeat-failure" and what.startswith("x3 & ") and len(what) <= 3 + sf.SNIPPET
    assert sf.same_command("git -C C:\\ws\\.claude\\worktrees\\a  log") == "git -C <tree> log"


def test_the_reader_finds_both_stores_and_tells_them_apart(tmp_path):
    claude = tmp_path / "claude" / "slug" / "a.jsonl"
    codex = tmp_path / "codex" / "2026" / "09" / "rollout-x.jsonl"
    stray = tmp_path / "codex" / "notes.jsonl"
    for path in (claude, codex, stray):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    assert st.transcripts(tmp_path / "claude", tmp_path / "codex") == [claude, codex]
    assert st.is_codex(codex) and not st.is_codex(claude)
    assert st.transcripts(tmp_path / "none", tmp_path / "none") == []


def test_events_reads_each_format_with_its_own_reader(tmp_path):
    claude_rows = ((1, user("hi")),)
    codex_rows = ((1, {"type": "event_msg", "payload": {"type": "user_message", "message": "hi"}}),)
    assert st.events(tmp_path / "a.jsonl", claude_rows) == [st.Event("user", 1, "hi")]
    assert st.events(tmp_path / "rollout-a.jsonl", codex_rows) == [st.Event("user", 1, "hi")]


# --- what the first supervised run's audit found the detectors missing -------------------


def _tool(name: str, call_id: str, **input_) -> dict:
    block = {"type": "tool_use", "id": call_id, "name": name, "input": input_}
    return {"type": "assistant", "message": {"content": [block]}}


def test_a_dispatched_session_asking_a_question_is_friction_and_an_interactive_one_is_not():
    dispatched = user("PR #4 is stuck. ... the fix pass commits, pushes, opens or updates the PR")
    ask = _tool("AskUserQuestion", "1", questions=[])
    assert classes([dispatched, ask]) == ["asked-user"]
    assert classes([user("help me design this"), ask]) == []


def say(text: str) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def test_a_dispatched_session_ending_on_a_decision_for_someone_else_is_friction():
    """The ledger sweep's last words were "The last group needs your decision." -- nobody
    was there, and it had already marked the option it would pick as recommended. Only
    the final message counts: mid-session, "should I check X? yes" is thinking aloud."""
    opening = user("Sweep the ledger. ... the fix pass commits, pushes, opens or updates the PR")
    for ending in (
        "Four groups are retired. The last group needs your decision.",
        "Both work. Do you want me to pin it by rev?",
        "Let me know which option you prefer.",
    ):
        assert classes([opening, say(ending)]) == ["handed-back"], ending
    decided = say("I pinned data-lake by rev: it keeps worktrees independent.")
    assert classes([opening, say("Should I read the tests first? Yes."), decided]) == []
    assert classes([user("help me choose"), say("Do you want option 1?")]) == []
    working = [opening, say("Should I pin it? I will."), call("uv lock", "1")]
    assert classes(working) == [], "a harvest mid-session: it went on working"
    asked = [opening, say("This needs your decision."), _tool("AskUserQuestion", "2")]
    assert classes(asked) == ["asked-user", "handed-back"]


def test_a_programs_own_words_quoted_in_an_ending_hand_nothing_back():
    """6ae47ab3: a QA session that passed its batch and shipped reported the label a tab
    showed, `needs your input`, and was filed as ending on a decision for nobody."""
    opening = user("Test the batch. ... the fix pass commits, pushes, opens or updates the PR")
    for ending in (
        "For the first 4 seconds it still shows the old `needs your input`.",
        'The dialog now asks "Do you want to close it?" once.',
        "It prints:\n```\nShould I go on? [y/n]\n```\nand closes.",
    ):
        assert classes([opening, say(ending)]) == [], ending
    for ending in ("`#12` needs your decision.", 'Do you want "a" or "b"?'):
        assert classes([opening, say(ending)]) == ["handed-back"], ending


def test_own_words_blanks_code_and_quotes_only():
    assert sf.own_words('a `b` c "d" e').split() == ["a", "c", "e"]
    assert sf.own_words("a\n```\nb\n```\nc").split() == ["a", "c"]
    assert sf.own_words('5" wide\nand 6" tall') == '5" wide\nand 6" tall', "no pair on a line"


# Real endings, each read off a session on this machine. The detector's job is to file the
# first list and none of the second, so a change to it is measured against both.
TO_DOS = (
    "## What you need to do",
    "**One thing you need to do:** run `claude` in `C:/x` once and accept the trust prompt.",
    "**What you need to do:** run `Restart-Service WslService -Force`, or reboot.",
    "- **You need to act:** WSL on this machine is still hung.",
    "One thing needs your action: production has to be migrated by hand (see the end).",
    "The one other group needs you to run `claude auth login` on this machine.",
    "Run `uv sync` on each PC, because there's a new Windows dependency.",
    "Once it merges, tell the devkit session to ship and publish it.",
    "Once it merges and the live file is updated, reload the window to pick it up.",
    "So once PR #115 merges, the tables won't exist until you run `alembic upgrade` yourself.",
    "Your defects only reach this pass once you run one command on each machine.",
    "You'll need to rebuild the image after this lands.",
    "After you run `alembic upgrade` there, the tables exist.",
)
NOT_TO_DOS = (
    "Nothing is committed yet, so run `/ship` when you're happy with it.",
    "Run `/ship auto` if you want this one to merge itself once green.",
    "The fix pass will commit it and open the PR, which waits for you to merge it.",
    "It isn't set to merge on its own, so you'll need to review and merge it.",
    "Nothing for you to run: the next pass picks it up.",
    "Run `docker desktop restart` yourself if you need containers back sooner.",
    "If you want it automatic, the cleanest fix is to apply migrations on start.",
    "I ran `docker desktop restart` once by hand; the engine came back.",
    "`test_devkit_ports.py` had to be run by hand.",
    "- **`requirements-dev.txt`:** regenerated with the script, not edited by hand.",
    "I was wrong to tell you to restart it by hand.",
    "| **`bare`** (unchanged) | A tool you run yourself | Harness and CI only. |",
    "Once this merges, #438 is left with only its `happy-dom` patch.",
    "Once this merges, the pass will try a Docker restart on its own.",
    "A run by hand, or a bad timestamp, falls back to the process start as before.",
    "You don't need to run anything after this merges.",
    # A report of a to-do someone else had said, which is what a session sent at a
    # `left-to-do` row writes; filed, each would send a session at its own report.
    "Retired the group: the session had said 'You need to run the migration', and I ran it.",
    'The left-to-do row quoted "you need to restart the service"; done here, intent left.',
    "Did the job the row named (once this merges, run scripts/x.py) myself.",
    "Nothing else. The ledger row said: until you run install-foo.py nothing works.",
    "The old doc said you need to run X by hand; I removed that sentence.",
    # c1292059: the cost of a plan not yet built, laid out for the person to choose, is a
    # hypothetical, not a job: the conditional says it would only become one.
    "**Logins:** `social-scraper` would need you to sign in once on each PC.",
    "Moving it would mean you'd need to sign in to X again.",
    "That route would also have you run the migration on the laptop by hand.",
    # 1968e8d6: a heads-up about what a later visit costs is not a job owed now; no
    # session could sign the person in on their next visit.
    "I closed the router tab, so next time you'll need to sign in again.",
    "You'll need to log in again the next time you open the dashboard.",
    # fe117878: how a feature recovers from a lapsed login, which files its own row.
    "After you run `claude auth login` there, the next pass sends again.",
    # c385011e: a lock only the account's owner can clear, which the scrape's row asks for.
    "- social-scraper's X account is locked and needs you to log in; its collection is "
    "paused until 16:04Z on 12-25.",
    # e58abd46: what a program switched off does at the next Windows sign-in.
    "While it's off, nothing of pathswitch runs after you sign in.",
    "The tray never starts by itself after you log in.",
)


@pytest.mark.parametrize(
    "job",
    [
        "Nothing is collected until after you sign in.",
        "The scrape won't start until you log in.",
        "Collection starts after you sign in.",
        "Nothing runs after you sign in, so you need to run `make`.",
    ],
)
def test_a_sign_in_something_waits_on_is_still_a_job(job):
    """The other side of e58abd46: only "nothing happens after it" says none is owed."""
    assert sf.left_to_do(job) == job


def test_restarting_the_program_in_use_at_the_persons_moment_is_no_job():
    """c6f24ddb: the game they were playing, which no session may close under them."""
    job = "A drop could still kick you out until you restart."
    assert sf.left_to_do(f"**Restart D2R when it suits you.** It stayed open. {job}") == ""
    assert sf.left_to_do(job) == job, "with no such line it may be a service's restart"
    other = "The old build stays until you rebuild it."
    assert sf.left_to_do(f"Restart D2R when it suits you. {other}") == other


@pytest.mark.parametrize("ending", TO_DOS)
def test_a_session_ending_on_a_job_for_the_person_is_filed(ending):
    """Nothing may depend on the operator remembering, and they forget: the job goes to a
    session instead, whatever else the message said around it."""
    assert sf.left_to_do(f"The fix is in.\n\n{ending}\n\nThat is all.") == ending
    assert classes([user("go"), say(ending)]) == ["left-to-do"]


def test_a_subagents_ending_is_its_callers_to_read_not_a_persons_job():
    """6ba39571: a docs lookup returned "it is used for the whole session unless you run
    `/login`" to the session that asked. No person reads a subagent's last words; what its
    caller passes on is judged at the caller's own ending."""
    ending = (
        "- **Interactive sessions:** the precedence list and env-vars page say it is used "
        "for the whole session unless you run `/login`."
    )
    assert subagent([user("answer from the docs"), say(ending)]) == []
    assert subagent([user("go"), say("You need to run `make db`.")]) == []
    assert classes([user("go"), say("You need to run `make db`.")]) == ["left-to-do"]


@pytest.mark.parametrize("ending", NOT_TO_DOS)
def test_a_session_ending_on_anything_else_is_not(ending):
    """A crude pattern matched 54 of 393 endings, and every false one costs a session."""
    assert sf.left_to_do(ending) == ""
    assert classes([user("go"), say(ending)]) == []


@pytest.mark.parametrize(
    "opening",
    [
        "Fix it. Then ship: the fix pass commits, pushes, opens or updates the PR",
        "You are a fixer session, dispatched by the fix pass. Read .claude/fixer.md first",
    ],
)
def test_a_session_the_pass_dispatched_is_not_filed_for_its_ending(opening):
    """It already answers to the pass: a blocked file or a finding is where its job goes,
    and a person's step it names is on the ledger, so this would send a session at that."""
    assert classes([user(opening), say("You need to run `make db`.")]) == []


_CHECK = acceptance.parse("x", 'request = "r"\nrun = ["echo n = 1"]\n[measure.n]\nmax = 1\n')


def test_an_acceptance_checkers_ending_is_not_filed_as_a_job():
    """b1c24d23: a checker ended on why its check waits -- "nothing counts until you run
    `social-scraper login x`" -- and the row sent a session at the owner's X sign-in, a
    step already on the ledger awaiting them (106238c3). `acceptance.py` reads a checker's
    verdict back and tells the owner itself; its ending is a report, not a lost job."""
    brief = acceptance.brief("p", _CHECK, "abc123", Path("."))
    ending = "That is the reason: nothing counts until you run `social-scraper login x`."
    assert classes([user(brief), say(ending)]) == []
    assert classes([user("go"), say(ending)]) == ["left-to-do"], "anyone else's is a job"


def test_the_checker_mark_is_how_every_brief_opens():
    assert acceptance.brief("p", _CHECK, "abc123", Path(".")).startswith(sf.CHECKER_MARK)


def test_a_tree_the_pass_cut_is_not_filed_for_its_ending(tmp_path, monkeypatch):
    """The opening message can be gone from the chunk being read; the tree's mark is not."""
    monkeypatch.setattr(sf, "queue_file_in_tree", lambda cwd: False)
    events = [st.Event("say", 1, "You need to run `make`.")]
    assert [row[0] for row in sf.judged(events, str(tmp_path), tmp_path)] == ["left-to-do"]
    (tmp_path / sf.ORIGIN_FILE).parent.mkdir(parents=True)
    (tmp_path / sf.ORIGIN_FILE).write_text("fix-pass\n", encoding="utf-8")
    assert sf.judged(events, str(tmp_path), tmp_path) == []


def test_the_mark_read_is_the_one_the_pass_writes():
    assert sf.ORIGIN_FILE == fix_reports.ORIGIN_FILE


def test_a_fenced_command_is_the_jobs_body_not_a_second_job():
    text = "Here is how it ran:\n```\nyou need to run this\n```\nAll done."
    assert sf.left_to_do(text) == ""
    assert (
        sf.left_to_do("Run it\n```\nx\n```\nYou need to run `make`.") == "You need to run `make`."
    )


def test_a_session_that_queued_the_job_may_say_so():
    """The whole of what the ship skill asks. Written through Edit or the shell alike."""
    ending = say("Run `uv sync` on each PC, because of a new dependency.")
    wrote = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": "1",
                    "name": "Write",
                    "input": {"file_path": "C:/x/.devkit-queue/sync.toml", "content": "x"},
                }
            ]
        },
    }
    assert classes([user("go"), wrote, ending]) == []


def test_a_job_handed_over_mid_session_is_not_how_it_ended():
    working = [user("go"), say("You need to run `make`."), call("make", "1")]
    assert classes(working) == []


def test_each_job_files_under_its_own_words_so_a_second_is_not_dropped():
    """The ledger files one open row per detail: two jobs under one detail is one job lost."""
    first = sf.detect([st.Event("say", 1, "You need to run `make db`.")])
    second = sf.detect([st.Event("say", 1, "You need to run `make web`.")])
    assert first[0][1] != second[0][1] and first[0][0] == second[0][0] == "left-to-do"


def test_a_queue_file_changed_in_the_tree_excuses_the_ending(tmp_path):
    def listed(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, "?? .devkit-queue/x.toml\n", "")

    def clean(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, "", "")

    def gone(argv, **_kwargs):
        raise OSError("no git")

    assert sf.queue_file_in_tree(str(tmp_path), listed)
    assert not sf.queue_file_in_tree(str(tmp_path), clean)
    assert not sf.queue_file_in_tree(str(tmp_path), gone)


def test_a_tree_holding_the_queue_file_is_read_by_the_judgement(tmp_path, monkeypatch):
    events = [st.Event("say", 1, "You need to run `make`.")]
    monkeypatch.setattr(sf, "queue_file_in_tree", lambda cwd: True)
    assert sf.judged(events, str(tmp_path), tmp_path) == []
    monkeypatch.setattr(sf, "queue_file_in_tree", lambda cwd: False)
    assert [row[0] for row in sf.judged(events, str(tmp_path), tmp_path)] == ["left-to-do"]


def _todo_session(tmp_path: Path, text: str) -> Path:
    workspace = tmp_path / "ws"
    return transcript(
        tmp_path / "projects" / "ws-carameli" / "s.jsonl",
        [user("go"), say(text)],
        str(workspace / "carameli"),
    )


def _carry_on(session: Path, row: dict) -> None:
    with session.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**row, "cwd": "x"}) + "\n")


def test_a_to_do_is_filed_once_its_transcript_has_stayed_quiet(tmp_path):
    """A live session's last words read just like an ending."""
    session = _todo_session(tmp_path, "You need to run `make db`.")
    cursor = tmp_path / "cursor.json"
    assert sf.harvest(tmp_path / "ws", cursor, NOW, [session]) == []
    soon = NOW + sf.ENDING_QUIET - _dt.timedelta(minutes=1)
    assert sf.harvest(tmp_path / "ws", cursor, soon, [session]) == []
    [found] = sf.harvest(tmp_path / "ws", cursor, NOW + sf.ENDING_QUIET, [session])
    assert found.kind == "left-to-do" and found.project == "carameli"
    assert "make db" in found.detail
    assert found.command.startswith("said in ") and "make db" in found.command
    assert sf.harvest(tmp_path / "ws", cursor, NOW + 2 * sf.ENDING_QUIET, [session]) == [], "once"


def test_a_to_do_the_session_went_on_from_is_dropped(tmp_path):
    session = _todo_session(tmp_path, "You need to run `make db`.")
    cursor = tmp_path / "cursor.json"
    sf.harvest(tmp_path / "ws", cursor, NOW, [session])
    _carry_on(session, user("no, do it yourself"))
    assert sf.harvest(tmp_path / "ws", cursor, NOW + sf.ENDING_QUIET, [session]) == []
    later = NOW + 3 * sf.ENDING_QUIET
    assert sf.harvest(tmp_path / "ws", cursor, later, [session]) == []


def test_held_ending_keeps_the_newest_job_and_files_nothing_else_late():
    job = sf.fix_findings.Finding("left-to-do", "p", "run x", event="session-friction")
    other = sf.fix_findings.Finding("poll", "p", "slept", event="session-friction")
    filed, held = sf.held_ending({}, [job, other], True, NOW)
    assert filed == [other] and held and held["finding"]["detail"] == "run x"
    assert sf.held_ending({"ending": held}, [], False, NOW) == ([], held)
    assert sf.held_ending({"ending": held}, [], True, NOW + sf.ENDING_QUIET) == ([], None)
    assert sf.held_ending({"ending": held}, [], False, NOW + sf.ENDING_QUIET) == ([job], None)


def test_a_to_do_held_survives_a_line_that_is_nobodys_words(tmp_path):
    """`claude stop` appends rows no event comes of, to a session already over."""
    session = _todo_session(tmp_path, "You need to run `make db`.")
    cursor = tmp_path / "cursor.json"
    sf.harvest(tmp_path / "ws", cursor, NOW, [session])
    _carry_on(session, {"type": "last-prompt"})
    [found] = sf.harvest(tmp_path / "ws", cursor, NOW + sf.ENDING_QUIET, [session])
    assert found.kind == "left-to-do"


def test_the_same_test_run_three_times_with_no_edit_between_is_a_rerun():
    run = "python -m pytest tests/test_x.py tests/test_y.py -q"
    rows = [call(f"{run} | tail -{n}", str(n)) for n in (3, 5, 9)]
    assert classes(rows) == ["rerun-unchanged"]
    edited = [call(run, "1"), call(run, "2"), _tool("Edit", "e", file_path="a.py"), call(run, "3")]
    assert classes(edited) == [], "red, fix, green is the work"
    assert classes([call("git status", str(n)) for n in range(4)]) == [], "reading is not a rerun"


def test_three_different_runs_behind_one_long_cd_are_not_a_rerun():
    """10-08, fix-harness-ledger-1008-4: a targeted pytest, the runner's `--help` and the
    runner bare were filed as one run three times. The key was cut to `SNIPPET`, and a
    POSIX `cd /c/.../worktrees/<tree>;` -- a spelling `normalize` does not fold -- filled
    it before the command began."""
    cd = "cd /c/Users/alexa/vs-code/devkit/.claude/worktrees/fix-harness-ledger-1008-4; "
    rows = [
        call(
            f'{cd}.venv/Scripts/python -m pytest -q tests/test_devkit_project.py -k "history"', "1"
        ),
        call(f"{cd}.venv/Scripts/python scripts/run-tests.py --help | head -12", "2"),
        call(f"{cd}.venv/Scripts/python scripts/run-tests.py > /c/tmp/devkit-tests.log 2>&1", "3"),
    ]
    assert "rerun-unchanged" not in classes(rows)
    same = f"{cd}.venv/Scripts/python scripts/run-tests.py > /c/tmp/devkit-tests.log 2>&1"
    assert "rerun-unchanged" in classes([call(same, str(n)) for n in range(3)])


def test_a_rerun_after_changing_the_environment_is_not_a_rerun():
    """eda7aed7: the carameli session started its db between the first and second run and
    brought compose up before the third. Each run read something new; the friction was the
    missing database, which the session reported itself."""
    run = ".venv/Scripts/python scripts/run-tests.py tests/unit/test_pointers.py"
    rows = [
        call(f"{run} 2>&1 | tail -25", "1"),
        call("docker start carameli-db-1 carameli-redis-1 2>&1", "2"),
        call(f"{run} 2>&1 | tail -12; head -c 2000 logs/test-failures.log", "3"),
        call("docker stop carameli-db-1; docker compose up -d db redis 2>&1 | tail -8", "4"),
        call(f"{run} 2>&1 | tail -8; head -c 3000 logs/test-failures.log", "5"),
    ]
    assert classes(rows) == []
    for change in ("npm ci --prefix frontend", "uv sync", 'psql -c "CREATE DATABASE x"'):
        rows = [call(run, "1"), call(change, "2"), call(run, "3"), call(run, "4")]
        assert classes(rows, besides=NOT_PROVISIONING) == [], change
    rows = [call(run, "1"), call("docker ps -a", "2"), call(run, "3"), call(run, "4")]
    assert classes(rows) == ["rerun-unchanged"], "looking at docker changes nothing"


def test_a_patch_script_failing_its_own_assert_is_friction():
    out = 'Traceback (most recent call last):\n  File "<stdin>", line 96, in <module>\nAssertionError: t1'
    assert classes([call("python - <<'EOF'", "1"), result(out, "1")]) == ["patch-failed"]


def test_a_mangled_revision_path_is_an_environment_problem():
    out = "fatal: ambiguous argument 'origin\\master;.devkit.toml': unknown revision"
    assert classes([call("git show origin/master:.devkit.toml", "1"), result(out, "1")]) == [
        "environment"
    ]


def test_a_probe_of_git_bashs_path_conversion_is_a_measurement_not_friction():
    """d71a2caf: the fixer that set `MSYS2_ARG_CONV_EXCL` in the agent env reproduced the
    rewrite beside the setting that stops it, in one call, and the probe was filed as the
    defect it was measuring. The exact call and output; a real hit is still filed."""
    command = (
        'P=".venv/Scripts/python.exe"; MSYS2_ARG_CONV_EXCL="origin/;upstream/;refs/" $P -c '
        '"import sys;print(sys.argv[1:])" origin/main:.github/x upstream/main:.github/x '
        "refs/heads/main:.github/x /c/Users /tmp:/usr feature/x:.github/y; git show "
        'origin/main:.github/dependabot.yml | head -2; MSYS2_ARG_CONV_EXCL="origin/" git show '
        'origin/main:.github/dependabot.yml | head -2; grep -n "settings.json" '
        "scripts/devkit_manifest.py | head"
    )
    out = (
        "['origin/main:.github/x', 'upstream/main:.github/x', 'refs/heads/main:.github/x', "
        "'C:/Users', 'C:\\\\Users\\\\alexa\\\\AppData\\\\Local\\\\Temp;C:\\\\Program Files\\\\Git\\\\usr', "
        "'feature\\\\x;.github\\\\y']\n"
        "fatal: ambiguous argument 'origin\\main;.github\\dependabot.yml': unknown revision or "
        "path not in the working tree.\n# Dependency updates for devkit itself.\n"
    )
    assert classes([call(command, "1"), result(out, "1", error=False)]) == []
    assert classes([call(command, "1"), result(out, "1")]) == [], "failed or not"
    for probe in (
        "MSYS_NO_PATHCONV=1 git show a/b:c",
        "export MSYS2_ARG_CONV_EXCL='*'; git show a/b:c",
    ):
        hit = "fatal: ambiguous argument 'a\\b;c': unknown revision"
        assert classes([call(probe, "1"), result(hit, "1")]) == [], probe
    missing = "No module named pytest"
    assert classes([call(command, "1"), result(missing, "1")]) == ["environment"], (
        "a probe excuses only the rewrite it measures"
    )


def test_an_import_probe_is_answered_by_the_missing_module_it_asked_about():
    """31af383b: a social-scraper session reproduced its user's report that the system
    Python lacks the project's packages, by asking it -- the exact call and output -- and
    the answer was filed as an environment the session lost turns to."""
    command = (
        "(Get-Command python -ErrorAction SilentlyContinue).Source; (Get-Command uv "
        "-ErrorAction SilentlyContinue).Source; (Get-Command social-scraper -ErrorAction "
        'SilentlyContinue).Source; python -c "import playwright, pydantic_settings" 2>&1 | '
        "Select-Object -Last 1"
    )
    out = (
        "Exit code 1\nC:\\Users\\a\\AppData\\Local\\Microsoft\\WindowsApps\\python.exe\r\n"
        "C:\\Users\\a\\AppData\\Roaming\\Python\\Python314\\Scripts\\uv.exe\r\n"
        "ModuleNotFoundError: No module named 'playwright'"
    )
    assert classes([call(command, "1"), result(out, "1")]) == []
    for probe in (
        "python3 -c 'from playwright.sync_api import sync_playwright'",
        '.venv/Scripts/python.exe -c "import playwright.sync_api as p; import yaml"',
    ):
        assert classes([call(probe, "1"), result(out, "1")]) == [], probe


def test_an_import_probe_excuses_only_the_modules_it_imported():
    """A program that does more than import is work, and a module it did not ask about
    is something else missing: both are still the environment."""
    out = "ModuleNotFoundError: No module named 'playwright'"
    for command in (
        'python -c "import playwright; playwright.run()"',
        'python -c "import yaml"',
        "python -m social_scraper login x",
    ):
        assert classes([call(command, "1"), result(out, "1")]) == ["environment"], command
    assert sf.probed_modules('python -c "import a.b as c, d; from e.f import (g, h)"') == {
        "a",
        "d",
        "e",
    }
    assert sf.probed_modules('python -c "import a; print(a)"') == frozenset()


def test_a_uv_run_outside_every_project_is_the_sessions_directory_not_the_environment():
    """de36b95c: a fixer's scratch generator died on its own `FileExistsError`, so the
    `Set-Location` after it went nowhere, and every `uv run` behind it ran outside any
    project on uv's bare interpreter. uv says so; its "No module named alembic" was filed
    as an environment the harness left unprovisioned. The exact call and output, cut."""
    command = (
        '$out = "$env:CLAUDE_JOB_DIR\\tmp\\gen"; $root = (.venv\\Scripts\\python.exe '
        "$env:CLAUDE_JOB_DIR\\tmp\\gen_alembic.py $out | Select-Object -Last 1); Set-Location "
        "$root; uv sync --extra dev -q 2>&1 | Select-Object -Last 3; uv run --no-sync python "
        '-m alembic revision -m "first table" 2>&1 | Select-Object -Last 4'
    )
    out = (
        "Exit code 1\nTraceback (most recent call last):\r\n"
        "FileExistsError: [WinError 183] Cannot create a file when that file already exists\r\n"
        "error: No `pyproject.toml` found in current directory or any parent directory\r\n"
        "warning: `--no-sync` has no effect when used outside of a project\r\n"
        "C:\\Users\\a\\AppData\\Roaming\\uv\\python\\cpython-3.12-windows-x86_64-none\\"
        "python.exe: No module named alembic\r\nrev exit=1"
    )

    def found(said: str) -> list[str]:
        return classes([call(command, "1"), result(said, "1")], besides=NOT_PROVISIONING)

    assert found(out) == []
    # Inside a project, the same missing module is still the environment.
    assert found(out.split("error: No `pyproject")[0] + "python.exe: No module named alembic") == [
        "environment"
    ]
    # And uv's own complaint excuses only the interpreter it ran, not a shell's.
    assert found(out + "\nbash: ruff: command not found") == ["environment"]


def _git_tree(root: Path, files: dict[str, str]) -> Path:
    """A repository at `root` tracking `files`: what `git grep` reads."""
    root.mkdir(parents=True)
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return root


SCRATCH = "C:/Users/a/AppData/Local/Temp/claude/C--ws-roguelike/acd9/scratchpad"


def test_a_scratch_program_reaching_for_a_package_its_tree_never_imports_is_not_friction(
    tmp_path,
):
    """e1aaca09: a roguelike session compared two screenshots with Pillow from its
    scratchpad -- the exact call -- and the machine's Python lacking it was filed as a
    harness defect. Roguelike has no Python and nothing provisions Pillow: the session
    reached for a package no one promised it, which no change to the harness prevents."""
    ran = (
        f'cd "{SCRATCH}" && python -c "\nfrom PIL import Image\n'
        "a=Image.open('main.png').convert('RGB'); b=Image.open('engine.png').convert('RGB')\n"
        'box=(400,40,880,320)\nw=box[2]-box[0]; h=box[3]-box[1]\n"'
    )
    said = (
        'Exit code 1\nTraceback (most recent call last):\r\n  File "<string>", line 2, in '
        "<module>\r\n    from PIL import Image\r\nModuleNotFoundError: No module named 'PIL'"
    )
    rows = [call(ran, "1"), result(said, "1")]
    events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
    assert classes(rows) == ["environment"], "the premise: the detector fires"
    roguelike = _git_tree(tmp_path / "roguelike", {"src/main.ts": "import { x } from './x';\n"})
    assert sf.judged(events, str(roguelike), tmp_path) == []
    script = f'python "{SCRATCH}/cmp.py" main.rgba.json engine.rgba.json'
    scripted = [call(script, "2"), result(said, "2")]
    script_events = [e for n, row in enumerate(scripted, 1) for e in st.claude_events(row, n)]
    assert sf.judged(script_events, str(roguelike), tmp_path) == [], "a scratch script too"
    # 3310eb1d, the same session's next call: an isolating `-I` before the `-c` got past
    # an excuse that knew only `python -c`, and the group came back after its resolution.
    isolated = (
        f'cd "{SCRATCH}" && python -I -c " from PIL import Image im = Image.open('
        "'painted-10.png') im.crop((330, 100, 530, 230)).resize((800, 520), Image.NEAREST)"
        ".save('crop.png') print('ok') \""
    )
    flagged = [call(isolated, "3"), result(said, "3")]
    flagged_events = [e for n, row in enumerate(flagged, 1) for e in st.claude_events(row, n)]
    assert sf.judged(flagged_events, str(roguelike), tmp_path) == [], "any flags before -c"
    relative = f'cd "{SCRATCH}" && python cmp.py main.rgba.json'
    moved = [call(relative, "4"), result(said, "4")]
    moved_events = [e for n, row in enumerate(moved, 1) for e in st.claude_events(row, n)]
    assert sf.judged(moved_events, str(roguelike), tmp_path) == [], "a script cd'd beside"
    [row] = sf.detect(events)
    assert sf.reached_past_the_tree(row, [roguelike])
    assert not sf.reached_past_the_tree(("poll", row[1], row[2]), [roguelike]), "its class only"


def test_a_scratch_program_on_the_machines_python_never_asked_the_trees_environment(tmp_path):
    """27c0d85a: a productivity-tracker session ran a scratchpad script under the bare
    `python` -- the exact call -- in a `claude --worktree` tree, which builds its `.venv` on
    its first test run. The tree imports psutil, so the import excuse did not hold; but
    the machine's interpreter lacking it says nothing of any environment the tree is owed."""
    ran = (
        "$p = Get-Command python | Select-Object -First 1 -ExpandProperty Source; $p; "
        'python -c "import psutil; print(psutil.__version__)"; '
        f'python "{SCRATCH}\\sess.py"'
    )
    said = (
        "Exit code 1\nC:\\Users\\a\\AppData\\Local\\Microsoft\\WindowsApps\\python.exe\n"
        'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
        "    import psutil; print(psutil.__version__)\n"
        "ModuleNotFoundError: No module named 'psutil'\n"
    )
    files = {"src/host.py": "import psutil\n", "pyproject.toml": "[build-system]\n"}
    tree = _git_tree(tmp_path / "productivity-tracker", files)
    borrowing = _git_tree(
        tmp_path / "borrows", {"host.py": "import psutil\n", "pyproject.toml": ""}
    )
    assert sf.builds_its_own_venv(str(tree)) and not sf.builds_its_own_venv(str(borrowing))
    assert not sf.builds_its_own_venv(""), "no tree to read"

    def judged(command: str) -> list[str]:
        rows = [call(command, "1"), result(said, "1")]
        events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
        return [row[0] for row in sf.judged(events, str(tree), tmp_path)]

    assert classes([call(ran, "1"), result(said, "1")]) == ["environment"], "the premise"
    assert judged(ran) == []
    assert judged(f'python "{SCRATCH}\\sess.py"') == [], "the script alone"
    assert judged("python -m pytest tests/test_host.py") == ["environment"], "not throwaway"
    own = '.venv/Scripts/python.exe -c "import psutil; psutil.cpu_count()"'
    assert judged(own) == ["environment"], "its own interpreter"


# 78d19a1f and 5ba01dec: one devkit review measuring how photolab behaves on a fresh tree.
CLONE = r"C:\Users\x\AppData\Local\Temp\claude\9e\scratchpad\review\photolab-clone"
CLONE_RUN = (
    f"$c='{CLONE}'; Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue; "
    "Push-Location -LiteralPath $c; "
    "& 'C:\\ws\\photolab\\.venv\\Scripts\\python.exe' -m pytest tests -x -q --tb=line"
)


@pytest.mark.parametrize(
    "command",
    [
        CLONE_RUN,
        f'cd "{CLONE}" && .venv/Scripts/python.exe -m pytest tests',
        'c="/tmp/clone"; cd "$c" && pytest tests',
        'Set-Location -Path "$env:TEMP\\clone"; python -m pytest',
    ],
)
def test_a_whole_run_in_a_scratch_clone_is_a_measurement_of_the_clone(command):
    """No gate runs that clone, and no change is in it to target, so there is nothing
    narrower it could have been asked for; `scratch_only` says the same of a `--no-verify`
    there."""
    assert sf.scratch_suite(command)
    assert "full-suite" not in classes([call(command, "1")])


def test_where_a_command_ends_up_is_its_last_step_read_through_what_it_bound():
    assert sf.in_scratch("$c = 'C:\\Temp\\x'; Set-Location $c")
    assert sf.in_scratch('d="/tmp/x"; pushd "${d}"')
    assert not sf.in_scratch("cd /tmp/x && cd /c/ws/photolab")
    assert not sf.in_scratch("$c = 'C:\\ws\\photolab'; Set-Location $c"), "bound, not scratch"
    assert not sf.in_scratch("cd $unbound")
    assert not sf.in_scratch("echo /tmp/x"), "it never stepped there"


@pytest.mark.parametrize(
    "command",
    [
        "python -m pytest tests",
        'cd "C:\\ws\\photolab" && python -m pytest tests',
        "cd /tmp/clone && cd /c/ws/photolab && python -m pytest tests",
        "python -m pytest tests; cd /tmp/clone && pytest tests",
        "$c='C:\\ws\\photolab'; Push-Location -LiteralPath $c; python -m pytest tests",
        "cd /tmp/clone && python scripts/run_push_gate.py",
    ],
)
def test_a_whole_run_anywhere_else_is_still_filed(command):
    assert not sf.scratch_suite(command)
    assert "full-suite" in classes([call(command, "1")])


def test_a_scratch_clones_run_under_another_checkouts_venv_owes_the_tree_nothing(tmp_path):
    """The module photolab's static `.venv` lacked is no environment any tree of this
    session was owed: `uv sync` in the clone settled it two calls later."""
    tree = _git_tree(tmp_path / "devkit", {"x.py": "\n"})
    said = "Exit code 4\ntests\\conftest.py:19: in <module>\nE   ModuleNotFoundError: No module named 'httpx'\n"
    rows = [call(CLONE_RUN, "1"), result(said, "1")]
    events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
    assert "environment" in classes(rows), "the premise"
    assert [row[0] for row in sf.judged(events, str(tree), tmp_path)] == []


def _bash_spelling(path: Path) -> str:
    """`C:\\x\\y` as Git Bash spells it, `/c/x/y`."""
    text = path.as_posix()
    return f"/{text[0].lower()}{text[2:]}" if text[1:2] == ":" else text


def test_a_scratch_program_under_another_checkouts_venv_is_not_friction(tmp_path):
    """721497ef: a data-lake session read R2 sizes with ibkr_trader's interpreter -- the
    exact call's shape -- and ibkr_trader's static checkout carrying no `archive` extra was
    filed as the environment. data-lake imports boto3, so the import excuse did not hold;
    but the interpreter was another project's, which nothing provisions for this tree."""
    said = (
        'Exit code 1\nTraceback (most recent call last):\n  File "<string>", line 2, in '
        "<module>\nModuleNotFoundError: No module named 'boto3'"
    )
    tree = _git_tree(tmp_path / "data-lake", {"src/store.py": "import boto3\n"})
    other = tmp_path / "ibkr_trader"
    program = "-I -c \"\nimport boto3,re\nprint(boto3.client('s3'))\n\""

    def judged(command: str) -> list[str]:
        rows = [call(command, "1"), result(said, "1")]
        events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
        return [row[0] for row in sf.judged(events, str(tree), tmp_path)]

    assert judged(f"cd {_bash_spelling(other)} && .venv/Scripts/python.exe {program}") == []
    assert judged(f'cd "{other}" && .venv/Scripts/python.exe {program}') == []
    assert judged(f"& {other}\\.venv\\Scripts\\python.exe {program}") == []
    assert judged(f".venv/Scripts/python.exe {program}") == ["environment"], "its own"
    assert judged(f"cd {_bash_spelling(tree)} && .venv/Scripts/python.exe {program}") == [
        "environment"
    ], "its own, by its full path"
    assert judged(f"cd {_bash_spelling(other)} && python scripts/x.py") == ["environment"], (
        "only a throwaway program is excused"
    )


@pytest.mark.parametrize(
    ("command", "missing", "filed"),
    [
        ("python homelab/dashboard.py --port 8977", "homelab", False),
        (r"& .venv\Scripts\python.exe .\homelab\dashboard.py", "homelab.config", False),
        ("python homelab/dashboard.py --port 8977", "yaml", True),
        ("python -m homelab dashboard", "homelab", True),
        ("cd /c/ws && python homelab/scripts/report.py", "homelab", True),
        ("python scripts/homelab.py", "homelab", True),
    ],
)
def test_a_packages_file_run_by_its_path_is_not_friction(tmp_path, command, missing, filed):
    """d9781096: a QA session ran homelab's dashboard as `python homelab/dashboard.py`, not
    the documented `python -m homelab dashboard`. Python then puts `homelab/` on the path
    and not its parent, so `import homelab` fails whatever is installed. A package the
    project depends on, or a script outside the package, is still the environment's."""
    said = (
        "Exit code 1\nTraceback (most recent call last):\n"
        f"ModuleNotFoundError: No module named '{missing}'"
    )
    tree = _git_tree(tmp_path / "devkit", {"src/a.py": "import homelab\nimport yaml\n"})
    rows = [call(command, "1"), result(said, "1")]
    events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
    assert classes(rows) == ["environment"], "the premise: the detector fires"
    judged = [row[0] for row in sf.judged(events, str(tree), tmp_path)]
    assert judged == (["environment"] if filed else [])
    [row] = sf.detect(events)
    assert sf.package_file_by_path(row) is not filed


SCRATCH_PYTHON = r"C:\Users\a\.claude\jobs\a2d2\tmp\photolab-noenv\.venv\Scripts\python.exe"
OWN_PYTHON = r"C:\ws\devkit\.claude\worktrees\t\.venv\Scripts\python.exe"


@pytest.mark.parametrize(
    ("said", "filed"),
    [
        (f"{SCRATCH_PYTHON}: No module named alembic", []),
        ("/home/a/tmp/clone/.venv/bin/python3: No module named alembic", []),
        (f"{OWN_PYTHON}: No module named alembic", ["environment"]),
        (r"C:\ws\templates\.venv\Scripts\python.exe: No module named alembic", ["environment"]),
        ("No module named alembic", ["environment"]),
        (f"see {SCRATCH_PYTHON}\nNo module named alembic", ["environment"]),
        (
            f"{SCRATCH_PYTHON}: No module named alembic\n{OWN_PYTHON}: No module named pytest",
            ["environment"],
        ),
    ],
)
def test_a_module_a_scratch_clones_venv_lacks_is_not_friction(said, filed):
    """7c7426be: a devkit fixer started photolab's album in a clone under its job's `tmp/`
    and read the background task's output with `cat`, so only the complaint's own line
    said whose `.venv` lacked alembic. A miss by the tree's own is still filed beside it."""
    command = 'cat "C:/x/tasks/b7kix6mlx.output"; git status --short'
    output = f"Creating virtual environment at: .venv\n{said}\r\n[album] failed with 1: uv run"
    assert classes([call(command, "1"), result(output, "1", error=False)]) == filed
    assert classes([call("python scripts/album.py", "1"), result(output, "1")]) == filed


@pytest.mark.parametrize(
    ("command", "home"),
    [
        ("cd /c/ws/ibkr_trader && .venv/Scripts/python.exe -c 'x'", "/c/ws/ibkr_trader"),
        (r"C:\ws\social-scraper\.venv\Scripts\python.exe -I x.py", r"C:\ws\social-scraper"),
        ("cd /c/ws && ibkr_trader/.venv/bin/python -c 'x'", "/c/ws/ibkr_trader"),
        (".venv/Scripts/python.exe -c 'x'", ""),
        ("cd scripts && ../.venv/Scripts/python.exe -c 'x'", ""),
        ("python -c 'x'", ""),
        (r"Set-Location C:\tmp\tvshell-tip; uv run --frozen python -c 'x'", r"C:\tmp\tvshell-tip"),
        ("cd /c/tmp/tip && uv run python -c 'x'", "/c/tmp/tip"),
        ("uv run python -c 'x'", ""),
        ("cd scripts && uv run python -c 'x'", ""),
        ("cd /c/tmp/tip && grep -c 'uv run' scripts/e2e.py", ""),
    ],
)
def test_interpreter_home_is_the_checkout_whose_venv_runs(command, home):
    assert sf.interpreter_home(command) == home


def test_a_probe_through_uv_run_in_another_checkout_is_not_this_trees_environment(tmp_path):
    """69c7d774: a devkit fixer reproducing tvshell's e2e failure probed a scratch checkout
    of tvshell with `uv run ... python -c "import pytest"`. `uv run` is the `.venv` of the
    directory it runs in, as surely as a `.venv` path is, and that one was not devkit's."""
    said = "Traceback\nModuleNotFoundError: No module named 'pytest'\nTrue\n M scripts/e2e.py"
    tree = _git_tree(tmp_path / "devkit", {"tests/test_x.py": "import pytest\n"})
    other = tmp_path / "jobs" / "tvshell-tip"
    probe = (
        "uv run --frozen --all-extras --all-groups python -c "
        '"import pytest,sys;print(pytest.__version__,sys.version)"'
    )

    def judged(command: str) -> list[str]:
        rows = [call(command, "1"), result(said, "1")]
        events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
        return [row[0] for row in sf.judged(events, str(tree), tmp_path)]

    assert judged(f"Set-Location {other}; {probe} 2>&1 | Select-Object -Last 8") == []
    assert judged(f"cd {_bash_spelling(other)} && {probe}") == []
    assert judged(probe) == ["environment"], "its own tree's"
    assert judged(f"Set-Location {tree}; {probe}") == ["environment"], "its own, by its path"


def test_a_checkout_is_compared_however_it_is_spelled():
    roots = [Path(r"C:\ws\data-lake")]
    assert not sf.foreign_environment("cd /c/ws/data-lake && .venv/bin/python -c 'x'", roots)
    assert not sf.foreign_environment(r"C:\WS\Data-Lake\.venv\Scripts\python.exe x", roots)
    assert sf.foreign_environment("cd /c/ws/data-lake-2 && .venv/bin/python -c 'x'", roots)
    assert not sf.foreign_environment("cd /c/ws/other && .venv/bin/python -c 'x'", []), (
        "no tree to compare with: it stands"
    )


def test_a_missing_package_the_tree_imports_or_its_own_program_needs_stays_filed(tmp_path):
    """The excuse is narrow: a package the tree's own code imports is one its provisioning
    owes, and a program of the tree's own failing on one is the environment, whoever
    imports it. A tree nothing can read stands, as every judgement here does."""
    said = "ModuleNotFoundError: No module named 'PIL'"
    adhoc = "python -c \"from PIL import Image; Image.open('a.png')\""

    def judged(command: str, cwd: Path) -> list[str]:
        rows = [call(command, "1"), result(said, "1")]
        events = [e for n, row in enumerate(rows, 1) for e in st.claude_events(row, n)]
        return [row[0] for row in sf.judged(events, str(cwd), tmp_path)]

    uses = _git_tree(tmp_path / "uses", {"tools/shots.py": "import os\nfrom PIL import Image\n"})
    assert judged(adhoc, uses) == ["environment"], "the tree imports it"
    bare = _git_tree(tmp_path / "bare", {"src/main.ts": ""})
    assert judged("python scripts/shots.py", bare) == ["environment"], "its own program"
    assert judged(adhoc, tmp_path / "gone") == ["environment"], "nothing to read"
    assert sf.ad_hoc_program(adhoc) and sf.ad_hoc_program(f"python {SCRATCH}/x.py")
    assert not sf.ad_hoc_program("python scripts/x.py") and not sf.ad_hoc_program("ls")
    for spelled in (
        "python -I -c 'x'",
        "python -X utf8 -c 'x'",
        "py -3 -B -c 'x'",
        "python -Ic 'x'",
    ):
        assert sf.ad_hoc_program(spelled), spelled
    assert not sf.ad_hoc_program("python -I scripts/x.py"), "a flag is not a program"
    assert not sf.ad_hoc_program(f'cd "{SCRATCH}" && python C:/ws/bare/scripts/x.py')
    assert not sf.ad_hoc_program("cd scripts && python x.py"), "the tree's own directory"
    assert sf.imported_by_tree("PIL", [uses]) and not sf.imported_by_tree("PIL", [bare])
    assert not sf.imported_by_tree("PI", [uses]), "a whole name, not a prefix"

    def missing(argv, **kwargs):
        raise FileNotFoundError("git")

    def broken(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 128, "", "fatal: not a git repository")

    for runner in (missing, broken):
        assert sf.imported_by_tree("PIL", [bare], runner=runner), "unknown: it stands"


def test_a_commit_message_that_quotes_errors_is_not_an_environment_failure():
    """fc786188: a fixer ran `git show --stat` on the commit that taught this detector
    about quoted errors, and the harvest -- still on the old detector -- filed the
    message's own examples as an environment group. `git` output is read even on exit 0,
    so every quoted example in a message has to be seen as quoted."""
    command = (
        "git branch -a --contains 21631ef | head; git show --stat 21631ef | head -30; "
        "gh pr list --state all --head agent/supervise-fix-pass-0926 --json number,state,title"
    )
    out = (
        "commit 21631efe96a4e91818873bf2ac2df1665156f429\n"
        "Author: t <t@example.invalid>\n\n"
        "    ## Friction detector: an error quoted on its line is not one\n"
        "    \n"
        "    - a `git diff` of the engineering rule's prose (`` `No module named pytest` ``);\n"
        "    - pytest echoing an assertion's operands (`E  assert \"ambiguous argument ...\" in '...'`);\n"
        "    - `python.exe: No module named pytest`\n"
        "    - `fatal: ambiguous argument 'origin\\main;...'`\n"
        "    - `'pytest' is not recognized ...`\n"
    )
    assert classes([call(command, "1"), result(out, "1", error=False)]) == []


def test_an_escaped_quote_does_not_close_the_string_an_error_is_quoted_in():
    """83496ae4: a `git diff` of this file's own tests, where the error sits after a `\\"`
    inside a string literal -- counted as a closing quote, it read as unquoted."""
    line = (
        '+    both = "x.md:3: prints \\"No module named x\\"\\n'
        "ModuleNotFoundError: No module named 'y'\""
    )
    command = "git diff origin/main...origin/worktree-hazy-wibbling-pearl -- tests/x.py"
    assert classes([call(command, "1"), result(line, "1", error=False)]) == []
    # A real error on a line that merely has an escape before it still files.
    real = "C:\\py\\python.exe: No module named pytest"
    assert classes([call("python -m pytest tests/x.py", "1"), result(real, "1")]) == ["environment"]


def test_the_push_gate_and_the_vendored_suite_are_full_suites():
    assert classes([call(".venv/Scripts/python.exe scripts/precommit/run_push_gate.py", "1")]) == [
        "full-suite"
    ]
    assert classes([call("python -m pytest scripts/hooks/tests -q", "1")]) == ["full-suite"]
    assert classes([call("python -m pytest scripts/hooks/tests/test_ship.py", "1")]) == []
    assert classes([call("pre-commit run devkit-push-gate --hook-stage pre-push", "1")]) == [
        "full-suite"
    ]


def test_a_command_that_only_names_the_push_gate_is_not_a_full_suite():
    """Ledger 30d0035d: a grep whose file list named `run_push_gate.py` was filed as a
    session running the whole gate."""
    grep = (
        'grep -n "instruction-budget" scripts/devkit_manifest.py '
        "scripts/precommit/run_push_gate.py tests/test_gate_parity.py | head"
    )
    assert classes([call(grep, "1")]) == []
    assert classes([call("sed -n 1,40p scripts/precommit/run_push_gate.py", "1")]) == []


def test_render_is_a_transcript_as_lines_an_audit_can_read(tmp_path):
    rows = [
        user("fix the gate"),
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "Reading the log."}]},
        },
        _tool("Bash", "1", command="python -m pytest tests/test_x.py"),
        result("E   assert 1 == 2", "1"),
    ]
    path = transcript(tmp_path / "s.jsonl", rows, str(tmp_path))
    lines = st.render(path).splitlines()
    assert lines == [
        "L1 USER: fix the gate",
        "L2 SAY: Reading the log.",
        "L3 CALL Bash: python -m pytest tests/test_x.py",
        "L4 ERROR: E assert 1 == 2",
    ]
    long = transcript(tmp_path / "l.jsonl", [user("x" * 5000)], str(tmp_path))
    assert st.render(long).rstrip().endswith("...[+2000]")


def test_a_complaint_carries_the_task_branch_its_session_shipped_on(tmp_path):
    """4806bd8d: seven of eight complaint rows were fixed by the corrected session
    itself; the branch lets the ledger settle them when it merges."""
    rows = (
        (1, user("fix the flaky test")),
        (2, user("why did you run the whole suite again?")),
        (3, call("sleep 99", "1")),
    )
    chunk = st.Chunk(rows, 0)
    asked: list[str] = []

    def branch_of(cwd):
        asked.append(cwd)
        return "agent/flaky-0926"

    cwd = str(tmp_path / "carameli")
    found = sf.session_findings(tmp_path / "s.jsonl", chunk, cwd, tmp_path, branch_of)
    settles = {f.kind: f.settles_with for f in found}
    assert settles == {"user-frustration": "agent/flaky-0926", "poll": ""}
    assert asked == [cwd]
    quiet = st.Chunk(((1, call("sleep 99", "1")),), 0)
    sf.session_findings(tmp_path / "s.jsonl", quiet, cwd, tmp_path, branch_of)
    assert asked == [cwd], "no complaint, no git call"


def test_a_complaint_is_settled_as_of_when_it_was_said(tmp_path):
    """f0308756: a row harvested after its session's PR merged was resolved as of the
    harvest, so that merge read as older than the fix and the group was reopened."""
    said = user("why did you run the whole suite again?", timestamp="2026-10-08T13:00:00.5Z")
    chunk = st.Chunk(((1, user("fix it")), (2, said)), 0)
    cwd = str(tmp_path / "carameli")
    [found] = sf.session_findings(tmp_path / "s.jsonl", chunk, cwd, tmp_path, lambda c: "agent/y")
    assert (found.settles_with, found.since) == ("agent/y", "2026-10-08T13:00:00+00:00")
    bare = st.Chunk(((1, user("fix it")), (2, user("why did you run the whole suite again?"))), 0)
    [unknown] = sf.session_findings(tmp_path / "s.jsonl", bare, cwd, tmp_path, lambda c: "x/y")
    assert unknown.since == "", "no timestamp, the filing stands"


@pytest.mark.parametrize(
    "code, out, branch",
    [(0, "agent/x-0926\n", "agent/x-0926"), (0, "main\n", ""), (0, "\n", ""), (128, "", "")],
    ids=["task", "default", "detached", "gone"],
)
def test_only_a_task_branch_can_settle_a_complaint(code, out, branch):
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, code, out, "")

    assert sf.task_branch("C:/t", runner=run) == branch

    def missing(argv, **kwargs):
        raise FileNotFoundError("git")

    assert sf.task_branch("C:/t", runner=missing) == ""


def test_git_printing_a_file_that_quotes_an_error_is_not_friction():
    """83496ae4 was a `git diff` of `tests/test_session_friction.py`, whose fixtures spell
    "No module named" inside escaped quotes; a quote count can be taught escapes, but not
    prose that names an error with no quotes at all. Git's output is the repository's text
    plus git's own `fatal:`/`error:` lines, and only those report the environment --
    whether the call exited 0 or not."""
    diff = (
        "git diff origin/main...origin/x -- tests/test_session_friction.py; "
        'git diff origin/main...origin/x -- scripts/session_friction.py > "$T/sf.patch"'
    )
    quoted = (
        "@@ -153,6 +153,58 @@\n"
        '+    both = "x.md:3: prints \\"No module named x\\"\\nModuleNotFoundError: No module '
        "named 'y'\"\n"
        "+A bare run there fails with No module named pytest, so use the venv.\n"
    )
    for error in (False, True):
        assert classes([call(diff, "1"), result(quoted, "1", error=error)]) == [], error
    fatal = quoted + "fatal: ambiguous argument 'origin\\main;x': unknown revision\n"
    assert classes([call(diff, "2"), result(fatal, "2", error=False)]) == ["environment"]
    # A test run in the same call is read whole: its output is not the repository's text.
    both = call(diff + "; python -m pytest tests/test_x.py | tail -3", "3")
    assert classes([both, result("E   ModuleNotFoundError: No module named 'y'", "3")]) == [
        "environment"
    ]


def test_only_git_printing_the_repository_is_read_for_its_diagnostics_alone():
    """A hook's output comes through `git commit`, and its "No module named" is real."""
    assert sf.git_reads_only("git diff a b | head -40 && git log -3\ngit --no-pager show x > f")
    assert not sf.git_reads_only("git diff a; python -m pytest t.py")
    assert not sf.git_reads_only("git commit -m x")
    assert not sf.git_reads_only("")
    said = "+ x = 'No module named y'\nfatal: bad revision 'z'\nwarning: LF will be replaced"
    assert sf.environment_text("git diff", said) == (
        "fatal: bad revision 'z'\nwarning: LF will be replaced"
    )
    assert sf.environment_text("pytest t.py", said) == said


def test_a_cd_before_git_printing_the_repository_prints_nothing_of_its_own():
    """72e04231: `cd <tree> && git diff | head` of carameli's `pytest.ini`, whose comment
    counts "55 ModuleNotFoundError errors", was filed as the environment, because the `cd`
    made the line more than git reading."""
    command = (
        'cd /c/x/roguelike/.claude/worktrees/t && git diff --text | cat -A | grep -v "^ " | '
        "head -40; cd /c/x/carameli/.claude/worktrees/t && git diff | head -30"
    )
    assert sf.git_reads_only(command)
    diff = "+# breaks collection of that suite with 55 ModuleNotFoundError errors.\n"
    assert classes([call(command, "1"), result(diff, "1", error=False)]) == []
    assert not sf.git_reads_only("cd /c/x")
    assert not sf.git_reads_only("cd /c/x && python -m pytest t.py")


def test_this_scripts_own_report_printed_back_is_no_new_finding():
    """baee4081: a QA session compared two versions of this script, whose report quoted
    another session's missing PIL. A `git archive` in the same call had the output read for
    the environment, so that row was filed a second time, against the session reading it."""
    command = (
        'git archive 3073aa0f~1 | tar -x -C "$T/old"\n'
        '"C:/Python314/python.exe" $R/devkit/scripts/session_friction.py --days 14 > "$T/new.txt"\n'
        'comm -13 "$T/o.s" "$T/n.s" | head -c 4000'
    )

    def row(project: str, detail: str) -> str:
        kind, said = detail.split(": ", 1)
        return sf.report_line(sf.fix_findings.Finding(kind, project, said, evidence="a.jsonl#L625"))

    pil = row("devkit", "environment: ModuleNotFoundError: No module named 'PIL' #### Nb ...")
    long_name = row("productivity-tracker", "environment: No module named 'psycopg'")
    missing = row("devkit", "environment: pwsh: command not found")
    for printed in (pil, long_name, missing, f"\t{pil}\r", f"> {pil}", f"12:{pil}", pil[:70]):
        said = f"new 0\nADDED\n{printed}"
        assert classes([call(command, "1"), result(said, "1", error=False)]) == [], printed
        assert classes([call(command, "1"), result(said, "1")]) == [], printed
    # A real failure beside the report, or one that only sounds like a row of it.
    for real in (
        f"{pil}\nModuleNotFoundError: No module named 'yaml'",
        "virtual environment: No module named pip",
        "could not build the environment: No module named pip",
    ):
        assert classes([call(command, "1"), result(real, "1")]) == ["environment"], real


def test_source_that_names_the_exception_is_not_a_missing_module():
    """e7cfa60b: a fixer's `git mv ...; grep -A12 "^def load" harness_config.py` printed
    that function's `except ModuleNotFoundError:`, and the `git` in the call had its output
    read for the environment. Python prints the name with its message, source without."""
    command = 'git mv a.py b.py; grep -n "^def load" -A12 scripts/hooks/harness_config.py'
    for source in (
        "709-        import tomllib\n710-    except ModuleNotFoundError:\n711-        return Config()",
        "scripts/x.py:9:    except (ImportError, ModuleNotFoundError) as error:",
        "    except ModuleNotFoundError:  # stdlib 3.11+",
        "    with pytest.raises(ModuleNotFoundError):",
        '    raise ModuleNotFoundError("psutil")',
    ):
        assert classes([call(command, "1"), result(source, "1", error=False)]) == [], source
        assert classes([call(command, "1"), result(source, "1")]) == [], source
    for real in (
        "    except ModuleNotFoundError:\nModuleNotFoundError: No module named 'yaml'",
        "ModuleNotFoundError: import of yaml halted; None in sys.modules",
        "skipped: ModuleNotFoundError(\"No module named 'yaml'\")",
        "python.exe: No module named pytest",
    ):
        assert classes([call(command, "1"), result(real, "1")]) == ["environment"], real


def test_a_git_that_runs_no_hook_beside_a_script_lends_it_no_voice():
    """09c057c4: a QA session's `git archive ... | tar` ran beside its own script, which
    printed the rows of this detector it compared. The `git` had all of it read for the
    environment, so quoted rows were filed. What git itself can say there is a diagnostic."""
    command = (
        "T=C:/x/tmp; mkdir -p $T/old && git archive 1135f4e2~1 scripts 2>/dev/null | "
        "tar -x -C $T/old || git archive 1135f4e2~1 | tar -x -C $T/old\n"
        "P=C:/Python314/python.exe; $P $T/q1293.py $T/old 21 $T/env-old.txt\n"
        'echo "=== gone"; comm -23 $T/a $T/b | cut -c1-220'
    )
    printed = (
        "=== gone\n8872785c.jsonl#L178\tModuleNotFoundError: N- return Config() N:def _longpath\n"
        "=== kept\nbb038f05.jsonl#L625\tModuleNotFoundError: No module named 'PIL' #### Nb ...\n"
    )
    assert classes([call(command, "1"), result(printed, "1", error=False)]) == []
    fatal = printed + "fatal: ambiguous argument 'origin\\main;x': unknown revision\n"
    assert classes([call(command, "2"), result(fatal, "2", error=False)]) == ["environment"]
    # A git that runs a hook speaks with the hook's voice, and a test run with its own.
    missing = "ModuleNotFoundError: No module named 'yaml'"
    for speaks in (
        "git commit -qm x | tail -3",
        "git -c user.name=t push origin x",
        "(cd /c/x && git -C /c/y worktree add z)",
        "git archive x | tar -x; python -m pytest t.py | tail -3",
    ):
        assert classes([call(speaks, "3"), result(missing, "3", error=False)]) == ["environment"], (
            speaks
        )
    assert sf.passed_text(command, fatal) == fatal.splitlines()[-1]
    assert sf.passed_text("git commit -m x", missing) == missing
    assert sf.passed_text("python x.py", fatal) == "", "no git and no test run to speak"
    assert sf.passed_text('git archive x; echo "then git commit it"', missing) == ""


def test_a_file_read_beside_a_git_that_runs_a_hook_lends_the_hook_no_words():
    """fc70e1d4: `git worktree add` can run a hook, so its call was read whole for the
    environment, and the test file a `Get-Content` printed after it built a
    `ModuleNotFoundError("No module named 'psycopg'")` to render."""
    command = (
        r"git -C C:\w\data-lake fetch -q origin; git -C C:\w\data-lake worktree add -q -b t "
        r"C:\w\data-lake\.claude\worktrees\t origin/main; "
        r"Get-Content C:\w\data-lake\.claude\worktrees\t\tests\test_lake_dashboard.py | "
        r"Select-Object -Skip 420 -First 75"
    )
    source = (
        "devkit: .venv provisioned by `uv sync` in 7s (this worktree's own)\r\n\r\n"
        "    block = dash.error_block(ModuleNotFoundError(\"No module named 'psycopg'\"))\r\n"
        "    assert block.startswith('<p class=\"err\">ModuleNotFoundError: No module')\r\n"
    )
    for error in (False, True):
        assert classes([call(command, "1"), result(source, "1", error=error)]) == [], error
        # The hook still speaks: on a line of its own, as a program prints it.
        for said in (
            "ModuleNotFoundError: No module named 'yaml'",
            r"C:\Program Files\py\python.exe: No module named ruff",
            ".git/hooks/post-checkout: line 3: uv: command not found",
            "'uv' is not recognized as an internal or external command,",
            "fatal: ambiguous argument 'origin\\main;x': unknown revision",
        ):
            both = [call(command, "2"), result(f"{said}\r\n{source}", "2", error=error)]
            assert classes(both) == ["environment"], (said, error)
    # A diff is the repository's text as a file is; a message in a heredoc reads nothing.
    assert sf.prints_source("git commit -qm x; git diff HEAD~1")
    assert not sf.prints_source("git commit -F - <<'EOF'\ncat the file\nEOF")
    assert not sf.prints_source("git commit -qm x | tail -3")


def test_git_status_before_a_diff_is_still_only_git_reading():
    """5453c7ae: a ship step's `git status --short; git diff`, whose diff added
    `except ModuleNotFoundError:`, was filed as the environment: `status` made the line
    more than git reading, though it prints only the tree's own paths."""
    command = "git status --short; git diff scripts/sync-devkit.py scripts/devkit_manifest.py"
    assert sf.git_reads_only(command)
    diff = " M scripts/sync-devkit.py\n+    except ModuleNotFoundError:\n+        return []\n"
    assert classes([call(command, "1"), result(diff, "1", error=False)]) == []
    assert not sf.git_reads_only("git status && python -m pytest t.py")
