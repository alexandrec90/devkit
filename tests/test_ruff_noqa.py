"""A reasoned `# noqa` survives `ruff format` followed by `ruff check --fix` (13d68a2b).

`ruff format` moves a trailing `# noqa: S603 - <reason>` onto a wrapped call's closing
paren, where it no longer covers the finding; RUF100 then called it unused and its fix
deleted it, reason and all, leaving S603 live. Both devkit's own `ruff.toml` and the one
every generated project starts from must keep RUF100 report-only.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib

import pytest
from support import REPO_ROOT, TEMPLATES

CONFIGS = (REPO_ROOT / "ruff.toml", TEMPLATES / "core" / "ruff.toml.tmpl")

WRAPPED = (
    "import subprocess\n\n\n"
    "def run(cmd):\n"
    "    return subprocess.run(cmd, check=False, capture_output=True, text=True, "
    'cwd="somewhere/quite/long")  # noqa: S603 - argv list, not a shell\n'
)


@pytest.mark.parametrize("config", CONFIGS, ids=lambda p: p.name)
def test_unused_noqa_is_reported_never_deleted(config):
    lint = tomllib.loads(config.read_text(encoding="utf-8"))["lint"]
    assert "RUF100" in lint.get("unfixable", []), f"{config.name}: RUF100's fix deletes reasons"


@pytest.mark.parametrize("config", CONFIGS, ids=lambda p: p.name)
def test_a_reason_survives_format_then_fix(tmp_path, config):
    (tmp_path / "ruff.toml").write_text(config.read_text(encoding="utf-8"), encoding="utf-8")
    target = tmp_path / "a.py"
    target.write_text(WRAPPED, encoding="utf-8")
    for args in (["format", "-q"], ["check", "--fix", "-q"]):
        subprocess.run(
            [sys.executable, "-m", "ruff", *args, str(target)], cwd=tmp_path, check=False
        )
    assert "noqa: S603 - argv list, not a shell" in target.read_text(encoding="utf-8")


# Each is right for an array or an ORM column and wrong once "fixed": 85fcb0d9 was the
# first line, a numpy sum turned into a six-element list by `lint-all.py --changed`.
OVERLOADED = (
    "def f(rest, col):\n"
    "    total = rest + [0, 0.5, 0]\n"
    "    return total, col == None, col == True\n"
)


@pytest.mark.parametrize("config", CONFIGS, ids=lambda p: p.name)
def test_an_unsafe_fix_never_rewrites_an_overloaded_operator(tmp_path, config):
    text = config.read_text(encoding="utf-8").replace("{{ python_version_nodot }}", "312")
    (tmp_path / "ruff.toml").write_text(text, encoding="utf-8")
    target = tmp_path / "a.py"
    target.write_text(OVERLOADED, encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--fix", "--unsafe-fixes", "a.py"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert target.read_text(encoding="utf-8") == OVERLOADED
    assert "E711" in done.stdout and "E712" in done.stdout, "still reported"
    assert "RUF005" not in done.stdout


# A `checks/<id>.py` measure script reads the real machine, which means shelling out to
# `ssh`, `git` or a project's own CLI by bare name -- the S603/S607 pair `scripts/**`
# is already exempt from. Without the same allowance devkit's main went red on
# `checks/pinned_unowned_span.py` (#1189), and a generated project's first such check
# would too.
PROBE = (
    "import subprocess\n\n\n"
    "def main():\n"
    '    return subprocess.run(["ssh", "-o", "BatchMode=yes", "host", "ver"], check=False)\n'
)


@pytest.mark.parametrize("config", CONFIGS, ids=lambda p: p.name)
def test_a_check_measure_script_may_shell_out(tmp_path, config):
    text = config.read_text(encoding="utf-8").replace("{{ python_version_nodot }}", "312")
    (tmp_path / "ruff.toml").write_text(text, encoding="utf-8")
    (tmp_path / "checks").mkdir()
    (tmp_path / "checks" / "probe.py").write_text(PROBE, encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "checks/probe.py"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, f"{config.name}: {done.stdout}{done.stderr}"
