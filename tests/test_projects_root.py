"""`scripts/projects_root.py`: where the checkouts are, from any checkout."""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import projects_root as roots
import sweep

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def test_a_static_checkouts_root_is_its_parent(tmp_path):
    assert roots.projects_root(tmp_path / "devkit") == tmp_path


def test_a_box_resolves_to_the_root_above_its_tier(tmp_path):
    box = tmp_path / roots.BOXES_DIR_NAME / "devkit--topic-0810"
    assert roots.projects_root(box) == tmp_path
    assert roots.source_checkout(box) == tmp_path / "devkit"


def test_an_agent_worktree_resolves_to_its_checkouts_root(tmp_path):
    tree = tmp_path / "devkit" / ".claude" / "worktrees" / "task"
    assert roots.cli_worktree_checkout(tree) == tmp_path / "devkit"
    assert roots.projects_root(tree) == tmp_path
    assert roots.source_checkout(tree) == tmp_path / "devkit"


def test_an_ordinary_checkout_is_its_own_source_and_no_agent_tree(tmp_path):
    assert roots.cli_worktree_checkout(tmp_path / "devkit") is None
    assert roots.source_checkout(tmp_path / "devkit") == tmp_path / "devkit"


def test_from_flags_prefers_root_then_the_resolved_one(tmp_path):
    repo = tmp_path / "devkit"
    flagged = tmp_path / "flagged"
    assert roots.from_flags(flagged, repo) == flagged
    assert roots.from_flags(None, repo) == tmp_path
    assert roots.from_flags(repo_root=repo) == tmp_path


def test_add_flags_gives_a_parser_root_defaulting_to_none(tmp_path):
    parser = argparse.ArgumentParser()
    roots.add_flags(parser)
    assert vars(parser.parse_args([])) == {"root": None}
    args = parser.parse_args(["--root", str(tmp_path)])
    assert roots.from_flags(args.root) == tmp_path


def test_the_retired_workspace_flag_is_a_usage_error(tmp_path):
    """`--workspace` named the root by a VS Code file in it; that file is retired.

    The parser's options, not argparse's error text, are what say the flag is gone: the
    text names whichever argument argparse happened to trip on first."""
    parser = argparse.ArgumentParser()
    roots.add_flags(parser)
    try:
        parser.parse_args(["--workspace", str(tmp_path / "w")])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("--workspace was accepted")
    assert not [o for o in parser._option_string_actions if o.startswith("--workspace")]


def test_sweep_re_exports_the_resolvers_rather_than_copying_them():
    assert sweep.source_checkout is roots.source_checkout
    assert sweep.cli_worktree_checkout is roots.cli_worktree_checkout
    assert sweep.NAME_SEP == roots.NAME_SEP
    assert not hasattr(sweep, "default_workspace")
    assert not hasattr(sweep, "WORKSPACE_FILE_NAME")


def _imports(name: str) -> set[str]:
    tree = ast.parse((SCRIPTS / name).read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_the_registry_does_not_import_the_sweep():
    """The cycle this module exists to break: `sweep` reads the registry."""
    assert "sweep" not in _imports("project_registry.py")
    assert "sweep" not in _imports("projects_root.py")
    assert "project_registry" not in _imports("projects_root.py")
