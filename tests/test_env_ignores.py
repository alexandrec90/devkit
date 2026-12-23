"""A copy of a `.env` is ignored in every project, new or already generated (fd340d07)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

ei = load_script("scripts/env_ignores.py")
refresh = load_script("scripts/template_refresh.py")

# The secrets block as every project was generated with it.
OLD = "# Secrets\n.env\n.env.local\n*.pem\n\nlogs/\n"
TEMPLATE = REPO_ROOT / "templates" / "core" / "dot-gitignore.tmpl"


def project(root: Path, text: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ei.GITIGNORE).write_bytes(text.encode())
    return root


def ignored(root: Path, name: str) -> bool:
    """Git's own answer, so the order of the patterns is judged and not only their text."""
    subprocess.run(["git", "init", "--quiet"], cwd=root, check=True)
    done = subprocess.run(["git", "check-ignore", "--quiet", name], cwd=root, check=False)
    return done.returncode == 0


def test_an_older_project_ignores_a_backup_of_its_env_after_its_next_adoption(tmp_path):
    root = project(tmp_path, OLD)
    assert not ignored(root, ".env.bak-20261210")
    lines = refresh.refresh(root, REPO_ROOT)
    assert f"{ei.GITIGNORE}: {ei.ADOPTED}" in lines
    assert ignored(root, ".env.bak-20261210") and ignored(root, ".env")
    assert not ignored(root, ".env.example"), "the example is committed"
    text = (root / ei.GITIGNORE).read_text(encoding="utf-8")
    assert ei.adopt(root) is None
    assert (root / ei.GITIGNORE).read_text(encoding="utf-8") == text


def test_a_new_project_ignores_it_from_the_start(tmp_path):
    text = TEMPLATE.read_text(encoding="utf-8")
    assert ei.with_copies(text) == text, "nothing for an adoption to add"
    root = project(tmp_path, text)
    assert ignored(root, ".env.bak-20261210") and not ignored(root, ".env.example")


def test_a_later_exception_the_project_wrote_still_wins(tmp_path):
    root = project(tmp_path, OLD + "!.env.test\n")
    ei.adopt(root)
    assert not ignored(root, ".env.test") and ignored(root, ".env.prod")


@pytest.mark.parametrize("text", ["", "logs/\n", "# .env\n", ".env*\n", ".env\n.env.*\n"])
def test_a_file_that_ignores_no_env_or_every_copy_is_left_alone(tmp_path, text):
    root = project(tmp_path, text)
    assert ei.adopt(root) is None
    assert (root / ei.GITIGNORE).read_bytes() == text.encode()


def test_the_files_line_endings_and_missing_last_newline_are_handled(tmp_path):
    root = project(tmp_path, OLD.replace("\n", "\r\n"))
    ei.adopt(root)
    data = (root / ei.GITIGNORE).read_bytes()
    assert b".env.*\r\n" in data and data.count(b"\n") == data.count(b"\r\n")
    assert ei.with_copies("logs/\n.env") == "logs/\n.env\n.env.*\n!.env.example\n"


def test_no_file_says_nothing_and_an_unreadable_one_is_named(tmp_path):
    assert ei.adopt(tmp_path) is None
    (tmp_path / ei.GITIGNORE).write_bytes(b"\xff\xfe")
    assert "unreadable" in ei.adopt(tmp_path)
