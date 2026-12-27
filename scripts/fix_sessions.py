#!/usr/bin/env python3
"""How a fixer session is opened: a Windows Terminal tab, or `claude --bg`.

Split out of `fix-prs.py`, which decides *where* a session opens (the worktree, the
branch, the prompt); this is the one place a mode becomes a process. Three modes:
`claude` and `codex` each open the tab `agent-box.py` opens, watched by whoever
clicked; `claude-bg` is `claude --bg`, read back with `claude agents`, `claude logs
<id>` and `claude attach <id>`. There is no `codex-bg`: `codex exec` streams to the
terminal it was started in and hands back nothing to attach to.

Tested in `tests/test_fix_sessions.py`; every spawn takes a runner.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "precommit"))
# `agent-box.py` is hyphenated, so it cannot be a plain import. Loaded by path for the
# one thing worth sharing rather than copying: how a tab's command line is built and
# which window it lands in.
from _loader import load_by_path

REPO_ROOT = Path(__file__).resolve().parents[1]

agent_box = load_by_path("agent_box", REPO_ROOT / "scripts" / "agent-box.py")

# The agent modes the task offers. The value is what reaches `--agent`; the mapping is
# to how the session is opened, which is the whole of the difference between them.
TAB = "tab"  # a Windows Terminal tab, watched by whoever clicked
BACKGROUND = "bg"  # `claude --bg`, read back with `claude attach` / `claude logs`
AGENT_MODES: dict[str, tuple[str, str]] = {
    "claude": ("claude", TAB),
    "claude-bg": ("claude", BACKGROUND),
    "codex": ("codex", TAB),
}

EXIT_OK = 0
EXIT_FAILED = 1


def background_argv(cli: str, prompt: str) -> list[str]:
    """`claude --bg <prompt>`, as an argv rather than a command line.

    No shell here, so no quoting: the prompt is one argument. That is the one thing the
    background mode has strictly better than the tab, and it is why `fix_prs.tab_safe`
    is applied to the prompt anyway -- the two modes must hand the agent the same
    words, or a report about one says nothing about the other.
    """
    return [cli, "--bg", prompt]


def launch_background(
    cli: str, tree: Path, prompt: str, hooks_off: bool, runner=subprocess.run
) -> int:
    """Start a detached session and print the id that reads it back."""
    exe = shutil.which(cli)
    if not exe:
        print(f"fix-prs: {cli} is not on PATH; run this yourself:\n  cd {tree}\n  {cli} --bg ...")
        return EXIT_FAILED
    env = dict(os.environ)
    if hooks_off:
        env[agent_box.harness_switch.HOOKS_OFF_ENV] = agent_box.harness_switch.HOOKS_OFF_VALUE
    done = runner(
        background_argv(exe, prompt), cwd=str(tree), capture_output=True, text=True, env=env
    )
    sys.stdout.write(done.stdout or "")
    sys.stderr.write(done.stderr or "")
    if done.returncode != 0:
        return EXIT_FAILED
    print("  read it back with `claude agents`, `claude logs <id>`, `claude attach <id>`")
    return EXIT_OK


def open_session(
    mode: str, tree: Path, branch: str, prompt: str, title: str, runner=subprocess.run
) -> int:
    """The one place a mode becomes a tab or a background session."""
    cli, how = AGENT_MODES[mode]
    if how == BACKGROUND:
        return launch_background(
            cli, tree, prompt, agent_box.harness_switch.hooks_are_off(), runner
        )
    return agent_box.open_agent(cli, tree, branch, runner, prompt=prompt, title=title)
