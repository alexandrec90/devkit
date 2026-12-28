"""`scripts/pc_packages.py`: the installed packages named for a major left behind.

DESKTOP-900MT6F had .NET 10 beside .NET 6, 8 and the 8 SDK, all out of support, and read as
current on 2026-12-28, since only its newest .NET was asked for.
"""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pc_packages as pc

TODAY = _dt.date(2026, 12, 28)
ENDED = {"dotnet": ["8", "6"], "python": ["3.9"], "node": ["18"]}
LISTING = """Name                      Id                                  Version  Source
--------------------------------------------------------------------------------
Git                       Git.Git                             2.52.0   winget
Windows Desktop Runtime   Microsoft.DotNet.DesktopRuntime.6   6.0.36   winget
Visual C++ 2013           Microsoft.VCRedist.2013.x64         12.0.4   winget
Build Tools 2022          Microsoft.VisualStudio.2022.BuildTools 17.14 winget
"""


def none_listed(_prefix: str) -> list[str]:
    return []


def test_the_ids_that_name_a_major_are_read_less_the_side_by_side_parts():
    assert pc.ids(LISTING) == [
        "Microsoft.DotNet.DesktopRuntime.6",
        "Microsoft.VisualStudio.2022.BuildTools",
    ]
    listed = "cpython-3.14.2-windows-x86_64-none  C:\\a\ncpython-3.9.1-windows-x86_64-none  C:\\b\n"
    assert pc.pythons(listed) == ["uv.Python.3.14", "uv.Python.3.9"]


def test_each_major_nvm_has_is_read_whichever_is_the_default():
    """desktop-b9fc8vp's own `nvm list`, 2026-12-28, whose Node 20 nothing named."""
    listed = "* 26.15.1  (default)\n  26.8.1   \n  24.21.0  \r\n  20.20.2  \n"
    assert pc.nodes(listed) == ["nvm.NodeJS.20", "nvm.NodeJS.24", "nvm.NodeJS.26"]
    # nvm for Windows 1.x marks the one in use this way.
    assert pc.nodes("\n  * 18.20.8 (Currently using 64-bit executable)\n") == ["nvm.NodeJS.18"]
    assert pc.nodes("\nNo installations recognized.\n") == []


@pytest.mark.parametrize(
    ("one", "expected"),
    [
        ("Microsoft.DotNet.SDK.8", ("dotnet", "8")),
        ("OpenJS.NodeJS.18", ("node", "18")),
        ("nvm.NodeJS.20", ("node", "20")),
        ("Python.Python.3.9", ("python", "3.9")),
        ("Microsoft.VisualStudio.2022.BuildTools", ("", "")),
    ],
)
def test_a_runtimes_id_says_its_release(one, expected):
    assert pc.family(one) == expected


def test_an_old_runtime_is_behind_once_unsupported_whatever_stands_beside_it():
    have = ["Microsoft.DotNet.Runtime.10", "Microsoft.DotNet.Runtime.9", "Microsoft.DotNet.SDK.8"]
    assert pc.behind(have, ENDED, none_listed) == [
        ("Microsoft.DotNet.SDK.8", "Microsoft.DotNet.SDK.8 is out of support")
    ]


@pytest.mark.parametrize(
    ("have", "listed", "said"),
    [
        (["A.B.2019.T"], ["A.B.2019.T", "A.B.2022.T"], "A.B.2019.T, and A.B.2022.T is out"),
        (["A.B.2022.T"], ["A.B.2022.T", "A.B.T"], "A.B.2022.T, and A.B.T is out"),
        (["A.B.2019.T", "A.B.2022.T"], ["A.B.2019.T", "A.B.2022.T"], ""),
        (["A.B.2022.T"], ["A.B.2022.T", "A.B.2023.Other"], ""),
        (["A.B.2022.T"], None, "A.B.2022.T, and winget's index did not answer"),
    ],
)
def test_any_other_package_is_held_against_wingets_index(have, listed, said):
    assert [line for _, line in pc.behind(have, {}, lambda _prefix: listed)] == [said] * bool(said)


def hold(since: _dt.date = TODAY, days: int = 90) -> pc.Hold:
    return pc.Hold("desk", "Microsoft.DotNet.*.8", since, since + _dt.timedelta(days=days))


def test_a_hold_covers_its_pc_until_its_day_and_never_past_the_limit():
    one = "Microsoft.DotNet.SDK.8"
    assert pc.held("DESK", one, [hold()], TODAY) == hold()
    assert pc.held("other", one, [hold()], TODAY) is None
    assert pc.held("desk", "Microsoft.DotNet.SDK.6", [hold()], TODAY) is None
    assert pc.held("desk", one, [hold()], TODAY + _dt.timedelta(days=90)) is None
    assert pc.held("desk", one, [hold(days=pc.LIMIT.days + 1)], TODAY) is None, "renewed for ever"


def test_a_held_package_is_said_and_any_other_is_behind():
    judge = pc.Judge(TODAY, ENDED, none_listed, (hold(),))
    wrong, said = judge.lines("desk", ["Microsoft.DotNet.SDK.8", "Microsoft.DotNet.SDK.6"])
    assert wrong == ["Microsoft.DotNet.SDK.6 is out of support"]
    assert said == ["Microsoft.DotNet.SDK.8 is out of support, held until 2027-03-28"]


def test_a_hold_with_no_reason_or_no_day_holds_nothing(tmp_path):
    path = tmp_path / "holds.toml"
    entry = '[[hold]]\nhost = "a"\npackage = "p"\nuntil = 2027-01-01\n'
    path.write_text(
        entry + 'reason = "no since"\n' + entry + "since = 2026-12-01\n", encoding="utf-8"
    )
    assert pc.load_holds(path) == []
    path.write_text(entry + 'since = 2026-12-01\nreason = "an app"\n', encoding="utf-8")
    assert pc.load_holds(path) == [pc.Hold("a", "p", _dt.date(2026, 12, 1), _dt.date(2027, 1, 1))]


def test_every_hold_written_down_is_one_that_can_hold():
    text = pc.HOLDS.read_text(encoding="utf-8")
    holds = pc.load_holds()
    assert len(holds) == text.count("[[hold]]")
    assert all(one.since < one.until <= one.since + pc.LIMIT for one in holds)
