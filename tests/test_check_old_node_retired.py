"""`checks/old_node_retired.py`: whether a PC still has, or needs, an unsupported Node."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import old_node_retired as check
from apps_stay_current import Off, Unreadable, powershell

HOST = "desktop-b9fc8vp"
FEED = [
    {"cycle": "26", "eol": "2029-04-30"},
    {"cycle": "24", "eol": "2028-04-30"},
    {"cycle": "20", "eol": "2020-04-30"},
]
CYCLES = {"26", "24", "20"}
NVM = r"C:\Users\x\AppData\Local\Author Software\nvm\installs"
COMMANDS = "node|0|v26.15.1\nnpm|0|11.21.3\nnpx|0|11.21.3"


def answer(
    old: bool = False,
    commands: str = COMMANDS,
    nodes: str = "",
    pins: str = "",
    callers: str = "",
) -> str:
    """What the probe prints on a PC with Node 26, and 20 beside it where `old`."""
    listing = "* 26.15.1  (default)\n" + ("  20.20.2  \n" if old else "")
    disk = f"26.15.1|{NVM}\\v26.15.1\\node.exe\n"
    disk += f"20.20.2|{NVM}\\v20.20.2\\node.exe\n" if old else ""
    return (
        f"== nvm\n{listing}\n== commands\n{commands}\n== nodes\n{disk}{nodes}\n"
        f"== pins\ncheckout|app\n{pins}\n== callers\n{callers}\n== end\n"
    )


def read(text: str) -> tuple[int, int, int, int]:
    numbers, _lines = check.readings(check.look(text), {"20"}, CYCLES)
    return (
        numbers["old_node_retired"],
        numbers["default_node_supported"],
        numbers["old_nodes_elsewhere"],
        numbers["left_broken"],
    )


PIN = "pin|app/.nvmrc|20"
TASK = r"task Nightly|installs\v20"


@pytest.mark.parametrize(
    ("said", "numbers"),
    [
        pytest.param(answer(old=True), (0, 1, 0, 0), id="not retired yet"),
        pytest.param(answer(), (1, 1, 0, 0), id="retired"),
        # What still needs it is work to do while it is there, and broken once it is gone.
        pytest.param(answer(old=True, pins=PIN), (0, 1, 0, 0), id="pinned, still there"),
        pytest.param(answer(pins=PIN), (0, 1, 0, 1), id="gone from under a pin"),
        pytest.param(answer(callers=TASK), (0, 1, 0, 1), id="gone from under a task"),
        pytest.param(
            answer(pins="names|app/run.ps1|nvm use 20"), (0, 1, 0, 1), id="gone from under a script"
        ),
        pytest.param(answer(callers=r"task Nightly|installs\v26"), (1, 1, 0, 0), id="names 26"),
        pytest.param(
            answer(nodes="20.20.2|C:\\Program Files\\nodejs\\node.exe\n"),
            (0, 1, 1, 0),
            id="moved to another installer",
        ),
        pytest.param(
            answer(nodes="24.22.2|C:\\app\\node.exe\n"),
            (1, 1, 0, 0),
            id="a supported one elsewhere",
        ),
        pytest.param(
            answer(commands=COMMANDS.replace("npm|0|11.21.3", "npm|1|")),
            (1, 1, 0, 1),
            id="npm no longer runs",
        ),
        pytest.param(
            answer(commands=COMMANDS.replace("v26.15.1", "v20.20.2")), (1, 0, 0, 0), id="runs 20"
        ),
    ],
)
def test_readings(said, numbers):
    assert read(said) == numbers


@pytest.mark.parametrize(
    ("spec", "old"),
    [
        *(("20", True), ("v20.11.0", True), ("^20.3", True), ("20.x || 18", True)),
        *(("<=20.11.0", True), ("lts/iron", True), (">=20 <21", True)),
        *((">=20", False), ("^20 || ^24", False), ("24.22.2", False), ("lts/krypton", False)),
        *(("lts/*", False), ("*", False), ("nonsense 20", True)),
    ],
)
def test_a_pin_only_an_old_node_meets(spec, old):
    assert check.only_old(spec, {"18", "20"}, {*CYCLES, "18"}) is old


@pytest.mark.parametrize(
    "said",
    [
        pytest.param("No installations recognized.\n", id="cut short"),
        pytest.param(answer().replace("* 26.15.1", ""), id="nvm lists none"),
        pytest.param(answer().replace("installs", "moved"), id="nvm's folder not found"),
        pytest.param(answer(commands="node|0|v26.15.1"), id="commands not tried"),
        pytest.param(answer().replace("checkout|app", ""), id="no checkout"),
    ],
)
def test_an_answer_that_is_not_whole_is_no_reading(monkeypatch, capsys, said):
    with pytest.raises(Unreadable):
        check.look(said)
    monkeypatch.setattr(check, "ask", lambda _host, _script: said)
    assert check.main([HOST]) == 1
    assert " = " not in capsys.readouterr().out


def test_every_number_is_printed_with_what_is_wrong(monkeypatch, capsys):
    monkeypatch.setattr(check, "ask", lambda _host, _script: answer(old=True, pins=PIN))
    monkeypatch.setattr(check.update_coverage, "fetch", lambda _url: json.dumps(FEED).encode())
    assert check.main([HOST]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"  {HOST}: nvm's Node 20.20.2 is out of support and still installed",
        f"  {HOST}: app/.nvmrc pins 20",
        "old_node_retired = 0",
        "default_node_supported = 1",
        "old_nodes_elsewhere = 0",
        "left_broken = 0",
    ]


def test_a_pc_that_is_off_is_no_reading(monkeypatch, capsys):
    words = "ssh: connect to host desktop-b9fc8vp port 22: Connection timed out"

    def off(_host, _script):
        raise Off(words)

    monkeypatch.setattr(check, "ask", off)
    assert check.main([HOST]) == 255
    said = capsys.readouterr()
    assert words in said.err
    assert " = " not in said.out


def test_the_probe_fits_a_command_line_of_cmd():
    assert len(" ".join(powershell(check.PROBE))) < 8000
