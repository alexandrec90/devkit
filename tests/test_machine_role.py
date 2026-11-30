"""`scripts/machine_role.py`: whether this PC takes heavy jobs first, or only as fallback."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import machine_role as mr


def _machine_file(tmp_path: Path) -> Path:
    return tmp_path / mr.project_registry.MACHINE_FILE_NAME


@pytest.mark.parametrize(
    ("text", "role"),
    [
        ('{"devkit.machineRole": "worker"}', mr.WORKER),
        ('{"devkit.machineRole": "workstation"}', mr.WORKSTATION),
        ('{"devkit.machineRole": ""}', mr.UNSET),
        ('{"devkit.machineRole": "laptop"}', mr.UNSET),
        ("{}", mr.UNSET),
        ("[]", mr.UNSET),
        ("not a machine file", mr.UNSET),
    ],
)
def test_the_role_is_read_off_the_machine_file_and_anything_else_is_unset(tmp_path, text, role):
    _machine_file(tmp_path).write_text(text, encoding="utf-8")
    assert mr.role_here(tmp_path) == role


def test_a_root_with_no_machine_file_has_no_role(tmp_path):
    assert mr.role_here(tmp_path / "missing") == mr.UNSET
    assert mr.role_here(tmp_path) == mr.UNSET


def test_the_role_beside_a_devkit_root_is_that_root_s_file_not_the_live_one(tmp_path):
    root = tmp_path / "devkit"
    assert mr.role_beside(root) == mr.UNSET
    _machine_file(tmp_path).write_text('{"devkit.machineRole": "workstation"}', encoding="utf-8")
    assert mr.role_beside(root) == mr.WORKSTATION


@pytest.mark.parametrize("value", ["laptop", 3, None])
def test_a_stored_value_that_is_not_a_role_is_unset(value):
    assert mr.role_value(value) == mr.UNSET


def test_the_cli_shows_and_sets_this_machine_s_role_in_the_machine_file(tmp_path, capsys):
    assert mr.main(["--root", str(tmp_path)]) == mr.EXIT_OK
    assert "machine role: unset" in capsys.readouterr().out
    assert mr.main(["--root", str(tmp_path), "--set", "worker"]) == mr.EXIT_OK
    assert "machine role: worker" in capsys.readouterr().out
    assert mr.role_here(tmp_path) == mr.WORKER
    assert json.loads(_machine_file(tmp_path).read_text(encoding="utf-8")) == {
        mr.SETTING: mr.WORKER
    }
    assert mr.main(["--root", str(tmp_path), "--set", "unset"]) == mr.EXIT_OK
    assert mr.role_here(tmp_path) == mr.UNSET


@pytest.mark.parametrize("flag", ["--workspace", "--migrate"])
def test_the_retired_workspace_flags_are_usage_errors(tmp_path, flag, capsys):
    """`--workspace` and `--migrate` served the retired VS Code workspace file; both PCs
    have migrated, so naming either is a mistake to report, not a request to honour."""
    argv = [flag, str(tmp_path / "w")] if flag == "--workspace" else [flag]
    with pytest.raises(SystemExit) as stopped:
        mr.main(["--root", str(tmp_path), *argv])
    assert stopped.value.code == 2
    assert flag in capsys.readouterr().err
    assert not _machine_file(tmp_path).exists()


def test_setting_a_role_keeps_the_machine_file_s_other_settings(tmp_path):
    _machine_file(tmp_path).write_text('{"devkit.fixPass": "dispatch"}', encoding="utf-8")
    assert mr.main(["--root", str(tmp_path), "--set", "workstation"]) == mr.EXIT_OK
    assert json.loads(_machine_file(tmp_path).read_text(encoding="utf-8")) == {
        "devkit.fixPass": "dispatch",
        mr.SETTING: mr.WORKSTATION,
    }


def test_each_role_says_what_it_does_and_where_it_is_set(tmp_path):
    machine = _machine_file(tmp_path)
    for role in (*mr.ROLES, mr.UNSET):
        line = mr.describe(role, machine)
        assert line.startswith(f"machine role: {role or mr.UNSET_WORD} -- {mr.MEANING[role]}")
        assert str(machine) in line and mr.SETTING in line


def test_the_cli_refuses_a_malformed_machine_file_and_leaves_it(tmp_path, capsys):
    _machine_file(tmp_path).write_text("{", encoding="utf-8")
    assert mr.main(["--root", str(tmp_path), "--set", "worker"]) == mr.EXIT_USAGE
    assert "cannot write" in capsys.readouterr().err
    assert _machine_file(tmp_path).read_text(encoding="utf-8") == "{"
