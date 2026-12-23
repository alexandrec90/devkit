"""A lint allowance the `ruff.toml` template gains reaches projects already generated
(130b1e7a)."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

ra = load_script("scripts/ruff_allowances.py")
refresh = load_script("scripts/template_refresh.py")

CHECKS = "checks/**/*.py"
# tvshell's and photolab's file as rendered before #1190.
OLD = """\
[lint]
select = ["E", "F", "B", "ASYNC", "S", "RUF"]

[lint.per-file-ignores]
# CLI / diagnostic tooling.
"scripts/**/*.py" = ["S603", "S607", "S310"]
".claude/skills/**/*.py" = ["S603", "S607", "S310"]
"tests/**/*.py" = ["S101", "S105"]
"scripts/hooks/tests/**/*.py" = ["S101", "S105"]

[format]
quote-style = "double"
"""


def project(root: Path, text: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ra.CONFIG).write_bytes(text.encode())
    return root


def held(root: Path) -> dict:
    text = (root / ra.CONFIG).read_text(encoding="utf-8")
    return tomllib.loads(text)["lint"]["per-file-ignores"]


def test_an_older_project_may_shell_out_from_a_check_after_its_next_adoption(tmp_path):
    """Driven through `refresh`, the call every adoption makes, and through ruff."""
    root = project(tmp_path, OLD)
    (root / "checks").mkdir()
    (root / "checks" / "probe.py").write_text(
        "import subprocess\n\n\ndef run(cmd):\n    return subprocess.run(cmd, check=False)\n",
        encoding="utf-8",
    )

    def lint() -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--no-cache", "checks/probe.py"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )

    assert "S603" in lint().stdout
    lines = refresh.refresh(root, REPO_ROOT)
    assert f"{ra.CONFIG}: lint allowance for `{CHECKS}` added from devkit's template" in lines
    done = lint()
    assert done.returncode == 0, done.stdout + done.stderr


def test_only_what_is_missing_is_written_and_a_second_run_says_nothing(tmp_path):
    root = project(tmp_path, OLD)
    ra.adopt(root, REPO_ROOT)
    before = tomllib.loads(OLD)["lint"]["per-file-ignores"]
    assert held(root) == {**before, CHECKS: ["S603", "S607", "S310"]}
    text = (root / ra.CONFIG).read_text(encoding="utf-8")
    assert "# A check's measure script" in text, "the reason travels with the allowance"
    assert ra.adopt(root, REPO_ROOT) is None
    assert (root / ra.CONFIG).read_text(encoding="utf-8") == text


def test_an_entry_the_project_wrote_is_its_own(tmp_path):
    text = OLD.replace("[format]", f'"{CHECKS}" = []\n\n[format]')
    root = project(tmp_path, text)
    assert ra.adopt(root, REPO_ROOT) is None
    assert held(root)[CHECKS] == []


def test_crlf_endings_are_kept(tmp_path):
    root = project(tmp_path, OLD.replace("\n", "\r\n"))
    ra.adopt(root, REPO_ROOT)
    data = (root / ra.CONFIG).read_bytes()
    assert CHECKS.encode() in data
    assert data.count(b"\n") == data.count(b"\r\n")


@pytest.mark.parametrize("text", ["", '[lint]\nselect = ["E"]\n'])
def test_a_config_with_no_such_table_is_left_alone(tmp_path, text):
    root = project(tmp_path, text)
    assert ra.adopt(root, REPO_ROOT) is None
    assert (root / ra.CONFIG).read_bytes() == text.encode()


def test_no_config_or_no_template_is_nothing_to_say(tmp_path):
    assert ra.adopt(tmp_path, REPO_ROOT) is None
    assert ra.adopt(project(tmp_path / "p", OLD), tmp_path) is None


def test_a_config_that_cannot_be_read_is_named_and_left(tmp_path):
    broken = OLD + "[lint\n"
    root = project(tmp_path, broken)
    assert "not readable TOML" in ra.adopt(root, REPO_ROOT)
    assert (root / ra.CONFIG).read_bytes() == broken.encode()
    (root / ra.CONFIG).write_bytes(b"\xff\xfe")
    assert "unreadable" in ra.adopt(root, REPO_ROOT)


def test_an_edit_that_would_not_parse_is_refused_and_named(tmp_path, monkeypatch):
    root = project(tmp_path, OLD)
    monkeypatch.setattr(ra, "with_entries", lambda text, entries: text + "[lint\n")
    assert "add by hand" in ra.adopt(root, REPO_ROOT)
    assert (root / ra.CONFIG).read_bytes() == OLD.encode()


def test_template_entries_leave_out_what_is_rendered_per_project():
    entries = ra.template_entries((REPO_ROOT / ra.TEMPLATE).read_text(encoding="utf-8"))
    assert {CHECKS, "scripts/**/*.py", "scripts/hooks/tests/**/*.py"} <= set(entries)
    assert not [glob for glob in entries if "{{" in glob]
    # The tests entry's comment belongs to it, not to the entry after it.
    assert entries["scripts/hooks/tests/**/*.py"].startswith('"')
    assert ra.template_entries("[lint]\n") == {}


def test_ignores_and_with_entries_at_their_edges():
    assert ra.ignores("lint = 1\n") is None
    assert ra.ignores("[lint]\nper-file-ignores = 1\n") is None
    assert ra.ignores("") == {}
    assert ra.with_entries("[lint]\n", ['"a" = []']) == "[lint]\n"
    header = "[lint.per-file-ignores]"
    assert ra.with_entries(header, ['"a" = []']) == f'{header}\n"a" = []\n'
