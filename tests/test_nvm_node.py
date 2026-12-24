"""`scripts/nvm_node.py`: the Node nvm for Windows installs moves with every other app."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "precommit"))
import nvm_node
from _loader import load_by_path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
apps = load_by_path("machine_apps_nvm", SCRIPTS / "machine-apps.py")

# What `nvm ls-remote` answered on desktop-b9fc8vp on 2026-12-24, shortened.
REMOTE = [
    ("27.0.0-alpha.0.5.0", False),
    ("26.15.1", True),
    ("26.8.1", False),
    ("24.22.3", True),
]


def listing(versions, default="", tail=""):
    found = [{"version": v, "lts": lts, "default": v == default} for v, lts in versions]
    return json.dumps(found, indent=2) + tail


class Nvm:
    """A PC whose Node nvm installed: 24.21.0 by default, as desktop-b9fc8vp's was."""

    def __init__(self, tmp_path: Path, default="24.21.0", installed=("26.8.1", "24.21.0")):
        self.path = str(tmp_path / "nvm" / "nvm.exe")
        self.default, self.installed = default, list(installed)
        self.remote = listing(REMOTE, tail="\n\n4 versions listed.\n")
        self.broken: set[str] = set()
        self.is_online = True
        self.calls: list[list[str]] = []

    def run(self, argv, _timeout):
        verb = argv[1]
        self.calls.append(list(argv[1:]))
        if verb in self.broken:
            return subprocess.CompletedProcess(argv, 1, "", "nvm: refused")
        out = ""
        if verb == "list":
            out = listing([(v, True) for v in self.installed], self.default)
        elif verb == "ls-remote":
            out = self.remote
        elif verb == "install":
            self.installed.append(argv[2])
        elif verb == "use":
            self.default = argv[2]
        return subprocess.CompletedProcess(argv, 0, out, "")

    def upgrade(self, yes=True):
        report = apps.Report()
        host = apps.Host(
            run=self.run,
            which={"nvm": self.path}.get,
            online=lambda: self.is_online,
        )
        nvm_node.upgrade(yes, report, host)
        return report

    def acts(self):
        return [call for call in self.calls if call[0] in ("install", "use")]


def test_a_node_two_majors_behind_moves_to_the_newest_lts_with_its_rollback(tmp_path):
    pc = Nvm(tmp_path)
    report = pc.upgrade()
    assert pc.default == "26.15.1"
    assert "24.21.0" in pc.installed, "a checkout may pin it, and it is the rollback"
    assert report.lines == [
        "  upgraded Node 24.21.0 -> 26.15.1 (nvm)",
        "    roll back with: nvm use 24.21.0",
    ]
    assert not report.failed
    assert ["install", "26.15.1"] in pc.calls, "nothing to copy, so npm is not overwritten"


def test_a_dry_run_says_so_and_changes_nothing(tmp_path):
    pc = Nvm(tmp_path)
    assert pc.upgrade(yes=False).lines == ["  would upgrade Node 24.21.0 -> 26.15.1 (nvm)"]
    assert pc.acts() == []


@pytest.mark.parametrize("default", ["26.15.1", "27.1.0", ""])
def test_a_current_newer_or_absent_default_is_left_alone(tmp_path, default):
    pc = Nvm(tmp_path, default=default, installed=(default or "24.21.0",))
    assert pc.upgrade().lines == []
    assert pc.acts() == []


def test_an_lts_already_installed_is_only_switched_to(tmp_path):
    pc = Nvm(tmp_path, installed=("26.15.1", "24.21.0"))
    pc.upgrade()
    assert pc.acts() == [["use", "26.15.1"]]


def test_global_packages_of_the_old_default_come_along(tmp_path):
    pc = Nvm(tmp_path)
    modules = tmp_path / "nvm" / "installs" / "v24.21.0" / "node_modules"
    for name in ("npm", "corepack", ".bin", "chrome-devtools-mcp"):
        (modules / name).mkdir(parents=True)
    assert nvm_node.own_globals(pc.path, "24.21.0") == ["chrome-devtools-mcp"]
    assert nvm_node.own_globals(pc.path, "1.0.0") == []
    pc.upgrade()
    assert ["install", "26.15.1", "--copy-from=24.21.0"] in pc.calls


@pytest.mark.parametrize("verb", ["ls-remote", "install"])
@pytest.mark.parametrize("online", [True, False])
def test_what_needs_the_network_fails_only_when_online(tmp_path, verb, online):
    pc = Nvm(tmp_path)
    pc.broken, pc.is_online = {verb}, online
    report = pc.upgrade()
    assert report.failed is online
    assert report.lines[0].startswith("  FAILED: nvm" if online else "  offline: nvm")
    assert pc.default == "24.21.0"


@pytest.mark.parametrize("verb", ["list", "use"])
def test_an_unreadable_list_or_a_switch_that_did_not_take_is_a_failure(tmp_path, verb):
    pc = Nvm(tmp_path)
    pc.broken = {verb}
    report = pc.upgrade()
    assert report.failed
    assert not any("upgraded" in line for line in report.lines)


def test_no_nvm_is_nothing_to_do(tmp_path):
    report = apps.Report()
    pc = Nvm(tmp_path)
    nvm_node.upgrade(True, report, apps.Host(run=pc.run, which={}.get))
    assert (report.lines, pc.calls) == ([], [])


def test_the_steps_answer_directly(tmp_path):
    pc, report = Nvm(tmp_path), apps.Report()
    host = apps.Host(run=pc.run, online=lambda: False)
    assert nvm_node.default_of(nvm_node.listed(pc.path, nvm_node.INSTALLED, host)) == "24.21.0"
    nvm_node.move(pc.path, "24.21.0", "26.8.1", True, report, host)
    assert pc.acts() == [["use", "26.8.1"]]
    nvm_node.network_failure("nvm install: no route", report, host)
    assert report.lines[-1] == "  offline: nvm install: no route"
    assert not report.failed


def test_the_small_pieces_answer_directly():
    done = subprocess.CompletedProcess([], 3, "", "")
    assert nvm_node.last_line(done) == "exit 3"
    assert nvm_node.rows("not json") is None
    assert nvm_node.rows('{"a": 1}') is None
    read = nvm_node.rows(listing(REMOTE, default="26.8.1", tail="\n\n4 versions listed."))
    assert [row["version"] for row in read] == ["26.15.1", "26.8.1", "24.22.3"]
    assert nvm_node.default_of(read) == "26.8.1"
    assert nvm_node.newest_lts(read) == "26.15.1"
    assert nvm_node.newest_lts([]) == ""
    assert nvm_node.key("26.15.1") > nvm_node.key("26.8.1")


@pytest.mark.parametrize("winget", [True, False])
def test_the_nightly_pass_moves_it_even_where_winget_is_missing(tmp_path, winget):
    """#1240 kept Node current through winget alone, which never names nvm's."""
    pc = Nvm(tmp_path)
    paths = {"nvm": pc.path} | ({"winget": "winget.exe"} if winget else {})
    report = apps.run_pass(True, apps.Host(run=pc.run, which=paths.get), windows=True)
    assert "  upgraded Node 24.21.0 -> 26.15.1 (nvm)" in report.lines
