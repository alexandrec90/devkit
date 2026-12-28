"""`scripts/fleet_versions.py`: what each PC runs, against what the projects' files say."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import collector_handoff
import fleet_ssh
import fleet_versions as fv

PROJECTS = ["ibkr_trader", "photolab"]
HOME = "C:\\Users\\alexa\\vs-code\\"


def container(image: str, where: str, project: str) -> str:
    labels = (
        f"com.docker.compose.project.working_dir={HOME}{where},"
        f"com.docker.compose.project={project},com.docker.compose.service=db"
    )
    return json.dumps({"Image": image, "Labels": labels})


def test_a_container_is_the_projects_whose_folder_started_it():
    listing = "\n".join(
        [
            container("timescale/timescaledb:2.32.3-pg18", "ibkr_trader", "ibkr_trader"),
            # The project's own stack, last started from a worktree: its data is the project's.
            container("postgres:18", "photolab\\.claude\\worktrees\\fix-1", "photolab"),
            container("postgres:16", "photolab\\.claude\\worktrees\\old", "old"),
            container("redis:7", "somebody-elses", "x"),
            "a warning docker printed",
        ]
    )
    assert fv.running(listing, PROJECTS) == (
        ("ibkr_trader", "timescale/timescaledb:2.32.3-pg18"),
        ("photolab", "postgres:18"),
    )
    assert fv.owner_project("", PROJECTS) == ""


def answers(node=(0, "v26.15.1\n"), docker=(0, "")):
    return lambda argv, _timeout: docker if "docker" in argv else node


def test_a_pc_is_read_or_said_to_be_unread():
    up = (0, container("postgres:18", "photolab", "photolab"))
    assert fv.read([], "pc", PROJECTS, answers(docker=up)) == fv.Machine(
        "pc", "26.15.1", (("photolab", "postgres:18"),)
    )
    no_docker = fv.read([], "pc", PROJECTS, answers(docker=(1, "no daemon")))
    assert no_docker == fv.Machine("pc", "26.15.1"), "no Docker runs no service"
    assert fv.read([], "pc", PROJECTS, answers(node=(1, "not found"))).node == ""
    assert fv.read([], "pc", PROJECTS, answers(node=(255, "refused"))).state == "unread"
    assert fv.read([], "pc", PROJECTS, answers(docker=(124, "hung"))).state == "unread"


def test_every_pc_online_is_asked_and_one_that_is_off_is_named(monkeypatch):
    monkeypatch.setattr(collector_handoff, "this_host", lambda: "here")
    status = {
        "Self": {"HostName": "here", "OS": "windows", "Online": True},
        "Peer": {
            "a": {"HostName": "desk", "OS": "windows", "Online": True},
            "b": {"HostName": "travel", "OS": "windows", "Online": False},
        },
    }
    asked = []

    def run(argv, _timeout):
        if argv[0] == "tailscale":
            return 0, json.dumps(status)
        asked.append(list(argv))
        return (0, "v24.1.0") if "node" in argv else (0, "")

    record = fleet_ssh.Record(host="desk", user="alexa", key="k")
    found = fv.peers(PROJECTS, run, fleet_ssh.Known({"desk": record}))
    assert found == [
        fv.Machine("desk", "24.1.0"),
        fv.Machine("here", "24.1.0"),
        fv.Machine("travel", state="off"),
    ]
    assert ["node", "--version"] in asked, "this PC needs no ssh"
    assert any(argv[-5:] == ["-l", "alexa", "desk", "node", "--version"] for argv in asked)


def test_an_older_node_an_older_service_and_a_silent_pc_are_behind():
    """2026-12-27: only this PC's Node was read, and only the file's major, so a merged one
    whose data nobody carried across passed."""
    machines = [
        fv.Machine("desk", "24.1.0", (("photolab", "postgres:16"),)),
        fv.Machine("here", "26.15.1", (("photolab", "postgres:18"), ("other", "redis:7"))),
        fv.Machine("silent", state="unread"),
        fv.Machine("travel", state="off"),
    ]
    wrong, said = fv.behind(machines, "26", {"photolab": ["postgres:18"]})
    assert wrong == [
        "desk: node 24.1.0, 26 is out",
        "desk: photolab runs postgres:16, its file says postgres:18",
        "silent: on, and did not answer",
    ]
    assert said == ["here: node 26.15.1", "travel: off, so not read"]
    assert fv.behind(machines[:1], "", {}) == ([], [])
    assert fv.outdated("postgres:18", ["postgres:18"]) == ""
