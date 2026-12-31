"""Tests for the installer that gives every PC devkit's machine-wide skills.

`~/.claude/skills` also holds the operator's own skills and the ones claude.ai syncs, so
what matters beside "it arrives" is that nothing devkit does not ship is ever touched.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

installer = load_script("scripts/install-user-skills.py")

SKILL = Path("new-project/SKILL.md")


@pytest.fixture
def target(tmp_path: Path) -> Path:
    """The skills folder of a PC with Claude Code, one own skill and no devkit one."""
    folder = tmp_path / ".claude" / "skills"
    (folder / "mine").mkdir(parents=True)
    (folder / "mine" / "SKILL.md").write_text("mine", encoding="utf-8")
    return folder


def run(target: Path, *argv: str) -> int:
    return installer.main(["--target", str(target), *argv])


def test_new_project_is_shipped():
    """2026-12-29: `/new-project` existed on one PC of four."""
    assert SKILL in installer.shipped(installer.SOURCE)


def test_yes_installs_and_then_check_is_current(target, capsys):
    assert run(target, "--check") == 1
    assert "new-project/SKILL.md" in capsys.readouterr().err
    assert run(target, "--yes") == 0
    assert (target / SKILL).read_bytes() == (
        (installer.SOURCE / SKILL).read_text(encoding="utf-8").encode()
    )
    assert run(target, "--check") == 0
    assert run(target, "--yes") == 0
    assert "nothing to write" in capsys.readouterr().out


def test_owed_names_a_missing_file_and_an_edited_one_and_run_check_reports_them(target):
    files = {Path("a/SKILL.md"): "a", Path("b/SKILL.md"): "b", Path("mine/SKILL.md"): "mine"}
    (target / "a").mkdir()
    (target / "a" / "SKILL.md").write_text("edited", encoding="utf-8")
    assert installer.owed(files, target) == [Path("a/SKILL.md"), Path("b/SKILL.md")]
    assert installer.run_check(files, target) == 1
    installer.install(files, installer.owed(files, target), target)
    assert installer.owed(files, target) == []
    assert installer.run_check(files, target) == 0


def test_the_parser_defaults_to_a_dry_run_on_the_user_skills():
    args = installer.build_parser().parse_args([])
    assert args.yes is False
    assert args.target == installer.USER_SKILLS
    assert installer.USER_SKILLS.parts[-2:] == (".claude", "skills")


def test_the_default_mode_writes_nothing(target):
    assert run(target) == 0
    assert not (target / SKILL).exists()


def test_an_edited_copy_is_replaced_and_other_skills_are_kept(target):
    (target / SKILL).parent.mkdir()
    (target / SKILL).write_text("an old copy", encoding="utf-8")
    assert run(target, "--check") == 1
    assert run(target, "--yes") == 0
    assert run(target, "--check") == 0
    assert (target / "mine" / "SKILL.md").read_text(encoding="utf-8") == "mine"


def test_a_copy_differing_only_in_line_endings_is_current(target):
    run(target, "--yes")
    text = (target / SKILL).read_text(encoding="utf-8")
    (target / SKILL).write_text(text, encoding="utf-8", newline="\r\n")
    assert run(target, "--check") == 0


def test_the_first_skill_on_a_pc_makes_the_folder(tmp_path):
    (tmp_path / ".claude").mkdir()
    assert run(tmp_path / ".claude" / "skills", "--yes") == 0
    assert (tmp_path / ".claude" / "skills" / SKILL).is_file()


@pytest.mark.parametrize("argv", [["--check"], ["--yes"], ["--uninstall", "--yes"]])
def test_a_pc_without_claude_code_is_left_alone(tmp_path, argv):
    assert run(tmp_path / ".claude" / "skills", *argv) == 2
    assert not (tmp_path / ".claude").exists()


def test_a_folder_that_cannot_be_written_is_refused(target, capsys):
    (target / "new-project").write_text("a file where the folder goes", encoding="utf-8")
    assert run(target, "--yes") == 2
    assert "REFUSED" in capsys.readouterr().err


def test_uninstall_is_a_dry_run_until_yes_and_keeps_other_skills(target):
    run(target, "--yes")
    assert run(target, "--uninstall") == 0
    assert (target / SKILL).is_file()
    assert run(target, "--uninstall", "--yes") == 0
    assert not (target / "new-project").exists()
    assert (target / "mine" / "SKILL.md").is_file()
    assert run(target, "--uninstall", "--yes") == 0


def test_uninstall_keeps_a_file_somebody_changed_and_its_folder(target):
    run(target, "--yes")
    (target / SKILL).write_text("changed", encoding="utf-8")
    assert run(target, "--uninstall", "--yes") == 0
    assert (target / SKILL).read_text(encoding="utf-8") == "changed"


def test_support_files_ship_beside_the_skill_and_stray_folders_do_not(tmp_path):
    for name in ("a/SKILL.md", "a/ref/more.md", "a/__pycache__/x.pyc", "draft/notes.md"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    files = installer.shipped(tmp_path)
    assert set(files) == {Path("a/SKILL.md"), Path("a/ref/more.md")}
    out = tmp_path / "out"
    installer.install(files, list(files), out)
    installer.remove(installer.ours(files, out), out)
    assert list(out.iterdir()) == []


def test_every_shipped_skill_is_named_for_its_folder_and_described():
    for name, text in installer.shipped(installer.SOURCE).items():
        if name.name == "SKILL.md":
            assert re.match(rf"---\nname: {re.escape(name.parts[0])}\ndescription: \S", text), name


def test_new_project_runs_the_generator_under_the_machines_python():
    """`uv run` built devkit's dev environment first, which has no wheel for the newest
    Python, so the skill failed before the generator started. The generator is stdlib only."""
    text = installer.shipped(installer.SOURCE)[SKILL]
    assert "&& python scripts/new-project.py <name>" in text
    assert "uv run" not in text
    generator = str(REPO_ROOT / "scripts" / "new-project.py")
    # -S: no site-packages, so an import of anything installed fails here
    help_text = subprocess.run(
        [sys.executable, "-S", generator, "--help"], capture_output=True, text=True, timeout=60
    )
    assert help_text.returncode == 0, help_text.stderr
    for flag in re.findall(r"`(--[a-z-]+)`", text):
        if flag != "--with-":
            assert flag in help_text.stdout, flag
