"""`scripts/fleet_versions.py`: what each PC runs, against what the projects' files say."""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import collector_handoff
import fleet_ssh
import fleet_versions as fv
import pc_packages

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


FRAMEWORKS = """Microsoft.AspNetCore.App 11.0.0 [C:\\dotnet]
Microsoft.NETCore.App 8.0.34 [C:\\dotnet]
Microsoft.NETCore.App 10.0.16 [C:\\dotnet]
"""


def answers(**over):
    """A PC with everything current and no container, `over` naming what differs."""
    said = {
        "node": (0, "v26.15.1\n"),
        "python": (0, "Python 3.14.2\n"),
        "dotnet": (0, FRAMEWORKS),
        "docker": (0, ""),
        "winget": (0, ""),
        "uv": (0, ""),
        "nvm": (0, ""),
        **over,
    }
    listed = (0, image("postgres", "18", "sha256:aa", "aaaaaaaaaaaa"))
    return lambda argv, _timeout: (
        listed if "image" in argv else next(said[word] for word in argv if word in said)
    )


def machine(host: str, node: str = "26.15.1", running=(), **over) -> fv.Machine:
    return fv.Machine(host, node, running, **{"python": "3.14", "dotnet": "10.0", **over})


def ask(**over) -> fv.Machine:
    return fv.read([], "pc", PROJECTS, answers(**over))


def test_a_pc_is_read_or_said_to_be_unread():
    up = (0, container("postgres:18", "photolab", "photolab"))
    built = (fv.Build("photolab", "postgres", "18", "sha256:aa", "2026-09-18"),)
    assert ask(docker=up) == machine("pc", running=(("photolab", "postgres:18"),), builds=built)
    assert ask(docker=(1, "no daemon")) == machine("pc"), "a stopped Docker runs no service"
    assert ask(node=(255, "refused")) == fv.Machine("pc", state="unread")
    for silent in ((124, "hung"), (1, "permission denied"), (255, "not found")):
        assert ask(docker=silent) == machine("pc", state="unread", silent=("docker",))
    assert ask(python=(1, "boom")) == machine("pc", python="", state="unread", silent=("python",))


def test_what_is_not_installed_is_said_and_is_not_silence():
    absent = (1, "'x' is not recognized as an internal or external command")
    assert ask(node=absent) == machine("pc", "", absent=("node",))
    assert ask(docker=absent) == machine("pc", absent=("docker",))
    none = ask(dotnet=(0, "Microsoft.AspNetCore.App 10.0.1 [x]\n"))
    assert none == machine("pc", dotnet="", absent=("dotnet",))
    assert fv.behind([none], {"dotnet": "10"}, {}) == (
        [],
        ["pc: no dotnet installed", "pc: node 26.15.1", "pc: python 3.14"],
    )


def test_a_pcs_newest_dotnet_and_python_are_read_too():
    """ML5F3PJ, 2026-12-28: .NET 8 alone, with 10 out for a year, and only Node asked."""
    old = ask(dotnet=(0, "Microsoft.NETCore.App 8.0.34 [x]\n"), python=(0, "Python 3.9.1\n"))
    wrong, said = fv.behind([old], {"node": "26", "python": "3.14", "dotnet": "10"}, {})
    assert wrong == [
        "pc: python 3.9, 3.14 is out",
        "pc: dotnet 8.0, 10 is out; install it beside the old one",
    ]
    assert said == ["pc: node 26.15.1"]
    assert fv.number("3.9") < fv.number("3.14")


def test_an_unsupported_runtime_beside_a_current_one_is_behind():
    """DESKTOP-900MT6F, 2026-12-28: .NET 10 answered for the .NET 6 beside it."""
    listed = "Runtime  Microsoft.DotNet.DesktopRuntime.6  6.0.36  winget\n"
    pc = ask(winget=(0, listed), uv=(0, "cpython-3.9.1-windows-x86_64-none  C:\\a\n"))
    assert pc.packages == ("Microsoft.DotNet.DesktopRuntime.6", "uv.Python.3.9")
    ended = {"dotnet": ["6"], "python": ["3.9"]}
    judge = pc_packages.Judge(_dt.date(2026, 12, 28), ended)
    wrong, _said = fv.behind(fv.judged([pc], judge), {}, {})
    assert wrong == [
        "pc: Microsoft.DotNet.DesktopRuntime.6 is out of support",
        "pc: uv.Python.3.9 is out of support",
    ]
    assert fv.behind([pc], {}, {})[0] == [], "nothing to judge by"


def test_an_unsupported_node_that_nvm_has_is_behind():
    """desktop-b9fc8vp, 2026-12-28: Node 26 answered for the 20 nvm had beside it."""
    pc = ask(nvm=(0, "* 26.15.1  (default)\n  24.21.0  \n  20.20.2  \n"))
    judge = pc_packages.Judge(_dt.date(2026, 12, 28), {"node": ["25", "20"]})
    wrong, said = fv.behind(fv.judged([pc], judge), {"node": "26"}, {})
    assert wrong == ["pc: nvm.NodeJS.20 is out of support"]
    assert "pc: node 26.15.1" in said


def test_a_list_of_packages_that_does_not_come_is_silence_and_no_uv_is_not():
    gone = (1, "'x' is not recognized")
    pc = ask(winget=(1, "source agreement"), uv=gone, nvm=gone)
    assert (pc.state, pc.silent, pc.absent) == ("unread", ("winget",), ("uv", "nvm"))
    assert ask(nvm=(1, "access denied")).silent == ("nvm",)


def test_wingets_index_is_asked_once_for_each_prefix():
    asked = []

    def run(argv, _timeout):
        asked.append(argv[3])
        return {"A.B": (0, "B 2022  A.B.2022.T  1.0\n"), "None": (1, "No package found")}.get(
            argv[3], (1, "no network")
        )

    index = fv.index(run)
    assert index("A.B") == index("A.B") == ["A.B.2022.T"]
    assert index("None") == [] and index("C") is None
    assert asked == ["A.B", "None", "C"]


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
        return answers(node=(0, "v24.1.0"))(argv, 0)

    record = fleet_ssh.Record(host="desk", user="alexa", key="k")
    found = fv.peers(PROJECTS, run, fleet_ssh.Known({"desk": record}))
    assert found == [
        machine("desk", "24.1.0"),
        machine("here", "24.1.0"),
        fv.Machine("travel", state="off"),
    ]
    assert ["node", "--version"] in asked, "this PC needs no ssh"
    assert any(argv[-5:] == ["-l", "alexa", "desk", "node", "--version"] for argv in asked)


def image(name: str, tag: str, digest: str, ident: str) -> str:
    row = {"Repository": name, "Tag": tag, "Digest": digest, "ID": ident}
    return json.dumps({**row, "CreatedAt": "2026-09-18 20:36:15 -0400 EDT"})


def test_which_build_of_an_image_a_container_runs_is_read():
    """`docker ps` says `postgres:18` of one from September and of one from today."""
    images = "\n".join(
        [
            image("postgres", "18", "sha256:aa", "aaaaaaaaaaaa"),
            image("redis", "<none>", "sha256:bb", "sha256:bbbbbbbbbbbbcc"),
            image("p-app", "latest", "<none>", "cccccccccccc"),
            "a warning docker printed",
        ]
    )
    up = [("p", "postgres:18"), ("p", "bbbbbbbbbbbb"), ("p", "p-app"), ("p", "x:1@sha256:dd")]
    assert fv.builds(up, images) == (
        ("p", "p-app", "latest", "", "2026-09-18"),
        ("p", "postgres", "18", "sha256:aa", "2026-09-18"),
        ("p", "redis", "", "sha256:bb", "2026-09-18"),
        ("p", "x", "1", "sha256:dd", ""),
    )


def test_a_pc_with_a_service_up_is_asked_for_its_images_and_silence_is_said():
    ps = (0, container("postgres:18", "photolab", "photolab"))
    said = answers(docker=ps)
    pc = fv.read([], "pc", PROJECTS, said)
    assert [build[:4] for build in pc.builds] == [("photolab", "postgres", "18", "sha256:aa")]
    assert not pc.state
    mute = fv.read(
        [], "pc", PROJECTS, lambda argv, limit: (1, "") if "image" in argv else said(argv, limit)
    )
    assert (mute.state, mute.silent, mute.builds) == ("unread", ("docker's images",), ())


def test_a_pc_off_for_too_long_is_behind_and_still_said_to_be_off():
    gone = fv.Machine("travel", state="off", left=("off at every reading since x",))
    wrong, said = fv.behind([gone], {}, {})
    assert wrong == ["travel: off at every reading since x"]
    assert said == ["travel: off, so not read"]


def test_an_older_node_an_older_service_and_a_silent_pc_are_behind():
    """2026-12-27: only this PC's Node was read, and only the file's major, so a merged one
    whose data nobody carried across passed."""
    machines = [
        fv.Machine("desk", "24.1.0", (("photolab", "postgres:16"),)),
        fv.Machine("here", "26.15.1", (("photolab", "postgres:18"), ("other", "redis:7"))),
        fv.Machine("silent", state="unread"),
        fv.Machine("half", state="unread", silent=("docker",)),
        fv.Machine("travel", state="off"),
    ]
    wrong, said = fv.behind(machines, {"node": "26"}, {"photolab": ["postgres:18"]})
    assert wrong == [
        "desk: node 24.1.0, 26 is out",
        "desk: photolab runs postgres:16, its file says postgres:18",
        "silent: on, and did not answer",
        "half: on, and did not answer about docker",
    ]
    assert said == ["here: node 26.15.1", "travel: off, so not read"]
    assert fv.behind(machines[:1], {}, {}) == ([], ["desk: node 24.1.0"])
    assert fv.outdated("postgres:18", ["postgres:18"]) == ""
