"""`checks/old_nodes_named.py`: the unsupported Nodes a PC has that no reading names."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import old_nodes_named as check

FEED = [
    {"cycle": "26", "eol": "2029-04-30"},
    {"cycle": "20", "eol": "2026-04-30"},
    {"cycle": "9", "eol": True},
    {"cycle": "99", "eol": False},
]
FOLDERS = ("v26.15.1", "v20.20.2", "tmp")


def test_the_folder_and_the_feed_are_read():
    assert check.majors(FOLDERS) == ["26", "20"]
    assert check.unsupported(FEED, "2026-12-28") == {"20", "9"}
    assert check.unsupported(FEED, "2026-04-29") == {"9"}


def test_only_a_line_that_names_the_major_counts():
    assert check.unnamed(["20"], ["nvm.NodeJS.20 is out of support"]) == []
    assert check.unnamed(["20"], ["OpenJS.NodeJS.20 is out of support, held until x"]) == []
    assert check.unnamed(["20", "2"], ["nvm.NodeJS.20 is out of support"]) == ["2"]
    assert check.unnamed(["20"], ["uv.Python.3.20 is out of support", "node 20"]) == ["20"]


def measured(monkeypatch, tmp_path, capsys, listing: str) -> list[str]:
    """The readings with nvm's folder holding `FOLDERS` and `nvm list` saying `listing`."""
    for name in FOLDERS:
        (tmp_path / "installs" / name).mkdir(parents=True)

    def spawn(argv, _timeout):
        return (0, listing) if argv[0] == "nvm" else (1, "not found")

    monkeypatch.setattr(check.shutil, "which", lambda _name: str(tmp_path / "nvm.exe"))
    monkeypatch.setattr(check.update_coverage, "fetch", lambda _url: json.dumps(FEED).encode())
    monkeypatch.setattr(check.fleet, "spawn", spawn)
    assert check.main() == 0
    return [line for line in capsys.readouterr().out.splitlines() if " = " in line]


def test_a_node_the_reading_names_is_not_counted(monkeypatch, tmp_path, capsys):
    said = measured(monkeypatch, tmp_path, capsys, "* 26.15.1  (default)\n  20.20.2  \n")
    assert said == ["nvm_nodes = 2", "old_nodes_unnamed = 0"]


def test_a_node_the_reading_misses_is_counted(monkeypatch, tmp_path, capsys):
    said = measured(monkeypatch, tmp_path, capsys, "* 26.15.1  (default)\n")
    assert said == ["nvm_nodes = 2", "old_nodes_unnamed = 1"]
