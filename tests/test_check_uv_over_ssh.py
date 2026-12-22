"""checks/uv_over_ssh.py: the measure robo QA wrote when devkit #1203 failed."""

from __future__ import annotations

import sys
from pathlib import Path

import acceptance as ac
from support import load_script

measure = load_script("checks/uv_over_ssh.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "uv-runs-over-ssh.toml"


def test_minors_reads_uvs_folders_once_each_and_skips_what_is_not_a_patch():
    names = [
        "cpython-3.14-windows-x86_64-none",
        "cpython-3.14.11-windows-x86_64-none",
        "cpython-3.14.10-windows-x86_64-none",
        "cpython-3.12.13-windows-x86_64-none",
        "cpython-3.15.0a1-windows-x86_64-none",
        ".lock",
    ]
    assert measure.minors(names) == ["3.12", "3.14"]


def test_first_on_takes_the_first_folder_holding_the_name(tmp_path):
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "uv.exe").write_bytes(b"")
    path = f'{tmp_path / "none"};;"{tmp_path / "a"}";{tmp_path / "b"}'
    assert measure.first_on(path, "uv.exe") == str(tmp_path / "a" / "uv.exe")
    assert measure.first_on(path, "pip.exe") == ""


def readings(monkeypatch, capsys, tmp_path, works) -> dict[str, str]:
    """main() on a PC with uv and one managed Python, `works` standing in for each command."""
    root = tmp_path / "python"
    (root / "cpython-3.14.11-windows-x86_64-none").mkdir(parents=True)
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(root))
    monkeypatch.setattr(measure, "enforce", lambda: True)
    monkeypatch.setattr(measure, "login_path", lambda: "")
    monkeypatch.setattr(measure, "first_on", lambda _path, _name: "uv.exe")
    monkeypatch.setattr(measure, "works", lambda argv, _cwd, _env: works(argv))
    assert measure.main() == 0
    return dict(line.split(" = ") for line in capsys.readouterr().out.splitlines())


def test_a_uv_that_starts_but_makes_no_venv_is_counted(monkeypatch, capsys, tmp_path):
    """What #1203 shipped: `uv --version` answered and nothing else did."""
    said = readings(monkeypatch, capsys, tmp_path, lambda argv: argv[1] == "--version")
    assert said == {"policy_enforced": "1", "uv_unusable": "0", "pythons_unusable": "1"}


def test_a_uv_that_works_counts_nothing(monkeypatch, capsys, tmp_path):
    said = readings(monkeypatch, capsys, tmp_path, lambda _argv: True)
    assert said == {"policy_enforced": "1", "uv_unusable": "0", "pythons_unusable": "0"}


def test_works_is_false_for_a_failure_and_for_a_program_that_is_not_there(tmp_path):
    here = str(tmp_path)
    env = dict(measure.os.environ)
    assert measure.works([sys.executable, "-c", ""], here, env)
    assert not measure.works([sys.executable, "-c", "raise SystemExit(2)"], here, env)
    assert not measure.works([str(tmp_path / "gone.exe")], here, env)


def test_the_check_reads_every_value_the_script_prints(monkeypatch, capsys, tmp_path):
    text = CHECK.read_text(encoding="utf-8")
    for name in readings(monkeypatch, capsys, tmp_path, lambda _argv: True):
        assert f"[measure.{name}]" in text
