"""`tests/git_scope_plugin.py`: a fixture's git never reaches the repository of the hook
the suite was started from.

Driven as it happened: a pytest started with `GIT_DIR` naming a real repository, over a
test module that imports neither `support` nor anything else of devkit's.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import git_scope_plugin

REPO_ROOT = Path(__file__).resolve().parents[1]

FIXTURE = """\
import subprocess


def test_a_fixture_repo(tmp_path):
    for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
"""


def test_a_fixture_run_from_a_git_hook_leaves_the_hooks_repository_alone(tmp_path):
    real = tmp_path / "real"
    subprocess.run(["git", "init", "-q", str(real)], check=True)
    module = tmp_path / "test_fixture.py"
    module.write_text(FIXTURE, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["GIT_DIR"] = str(real / ".git")
    config = ["-c", str(REPO_ROOT / "pyproject.toml"), f"--rootdir={REPO_ROOT}"]
    options = ["-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'inner'}"]
    done = subprocess.run(
        [sys.executable, "-m", "pytest", *config, *options, str(module)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "example.invalid" not in (real / ".git" / "config").read_text(encoding="utf-8")


def test_this_process_holds_none_of_them():
    assert not [name for name in git_scope_plugin.LEAKED_GIT_VARS if name in os.environ]
