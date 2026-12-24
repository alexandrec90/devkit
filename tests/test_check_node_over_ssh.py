"""checks/node_over_ssh.py: the measure robo QA wrote when devkit #1240 failed."""

from __future__ import annotations

from pathlib import Path

import acceptance as ac
import pytest
from support import load_script

measure = load_script("checks/node_over_ssh.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "node-runs-over-ssh.toml"


@pytest.fixture
def shims(tmp_path):
    folder = tmp_path / "shim"
    folder.mkdir()
    for name in ("node.exe", "npm.exe"):
        (folder / name).write_bytes(b"")
    return folder


def readings(monkeypatch, capsys, path: str, works=lambda _argv: True) -> dict[str, str]:
    monkeypatch.setattr(measure.ssh, "enforce", lambda: True)
    monkeypatch.setattr(measure.ssh, "login_path", lambda: path)
    monkeypatch.setattr(measure.ssh, "works", lambda argv, _cwd, _env: works(argv))
    assert measure.main() == 0
    return dict(line.split(" = ") for line in capsys.readouterr().out.splitlines())


def test_a_node_only_a_refused_link_reaches_is_installed_and_unusable(
    monkeypatch, capsys, tmp_path, shims
):
    """What the nightly job left on desktop-b9fc8vp: the link reads as an empty folder."""
    link = tmp_path / "link"
    link.mkdir()
    real = measure.os.readlink
    monkeypatch.setattr(
        measure.os, "readlink", lambda at: str(shims) if at == str(link) else real(at)
    )
    said = readings(monkeypatch, capsys, f'"{link}";;')
    assert said == {
        "policy_enforced": "1",
        "node_installed": "1",
        "node_unusable": "1",
        "npm_unusable": "1",
    }


def test_a_node_in_a_folder_of_its_own_counts_nothing(monkeypatch, capsys, shims):
    said = readings(monkeypatch, capsys, str(shims))
    assert (said["node_installed"], said["node_unusable"], said["npm_unusable"]) == ("1", "0", "0")


def test_an_npm_that_does_not_start_is_counted(monkeypatch, capsys, shims):
    said = readings(monkeypatch, capsys, str(shims), lambda argv: Path(argv[0]).stem != "npm")
    assert (said["node_unusable"], said["npm_unusable"]) == ("0", "1")


def test_no_node_is_not_installed(tmp_path):
    assert not measure.installed(str(tmp_path))
    assert measure.unusable("node", str(tmp_path), str(tmp_path), {})


def test_the_check_reads_every_value_the_script_prints(monkeypatch, capsys, shims):
    text = CHECK.read_text(encoding="utf-8")
    for name in readings(monkeypatch, capsys, str(shims)):
        assert f"[measure.{name}]" in text
