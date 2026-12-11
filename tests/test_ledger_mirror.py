"""`scripts/ledger_mirror.py`: each online peer's own ledger shard, copied here over SSH.

On 2026-12-11 alex-pc (fixPass off) held 7a4bf8a5 and desktop-b9fc8vp (login refused)
76 rows that no PC ever sent a fixer at, and b9fc8vp's `claude auth login` step reached
nobody. Every test writes under `tmp_path`, never to this machine's live ledger.
"""

from __future__ import annotations

import json

import pytest
from support import load_script

mirror = load_script("scripts/ledger_mirror.py")
triage = mirror.triage
events = triage.harness_events
KNOWN = mirror.fleet.fleet_ssh.Known()


@pytest.fixture
def here(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    (tmp_path / "logs").mkdir()
    # The real argv places the checkout relative to the home, which `tmp_path` need not be in.
    monkeypatch.setattr(
        mirror.fleet,
        "remote_for",
        lambda host, root, script, *args, facts=None: ["ssh", host, "python", script, *args],
    )
    return tmp_path


class answering:
    """A runner whose ssh to each host answers as given; the calls kept on it."""

    def __init__(self, answers: dict[str, tuple[int, str]]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout) -> tuple[int, str]:
        self.calls.append(list(argv))
        return self.answers[next(h for h in self.answers if h in argv)]


def said(name: str, text: str = "row\n", drains: bool = False) -> tuple[int, str]:
    return 0, json.dumps({"name": name, "text": text, "drains": drains}) + "\n"


def test_a_peers_shard_and_whether_it_drains_are_kept_under_logs_peers(here):
    run = answering({"pc-b": said("harness-events-pc-b.log", "b's rows\n", drains=False)})
    lines = mirror.pull(here, run, hosts=["pc-a", "pc-b"], facts=KNOWN)
    where = here / triage.PEERS_DIR
    assert (where / "harness-events-pc-b.log").read_text(encoding="utf-8") == "b's rows\n"
    assert json.loads((where / triage.DRAINS).read_text(encoding="utf-8")) == {
        "harness-events-pc-b.log": False
    }
    assert lines == ["ledger-mirror: pc-b copied, drains nothing: its rows are this PC's"]
    assert len(run.calls) == 1, "this PC is never asked for its own"
    assert "ledger_mirror.py" in " ".join(run.calls[0]) and run.calls[0][-1] == "shard"


def test_a_second_peer_adds_its_flag_beside_the_first(here):
    mirror.pull(here, answering({"pc-b": said("harness-events-pc-b.log")}), ["pc-b"], KNOWN)
    run = answering({"pc-c": said("harness-events-pc-c.log", drains=True)})
    mirror.pull(here, run, ["pc-c"], KNOWN)
    flags = json.loads((here / triage.PEERS_DIR / triage.DRAINS).read_text(encoding="utf-8"))
    assert flags == {"harness-events-pc-b.log": False, "harness-events-pc-c.log": True}


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (said("harness-events-pc-a.log"), "named this PC's own shard"),
        (said("../harness-events-pc-a.log"), "named its shard"),
        (said("ledger.txt"), "named its shard"),
        ((0, "not json\n"), "answered something other than a shard"),
        ((0, json.dumps({"name": "harness-events-pc-b.log", "text": 3})), "without its text"),
    ],
)
def test_an_answer_that_is_not_a_peers_own_shard_is_refused(here, answer, why):
    """No machine writes another's file: a peer naming this PC's shard would overwrite it."""
    own = here / "logs" / "harness-events-pc-a.log"
    own.write_text("mine\n", encoding="utf-8")
    lines = mirror.pull(here, answering({"pc-b": answer}), ["pc-b"], KNOWN)
    assert len(lines) == 1 and "pc-b refused" in lines[0] and why in lines[0]
    assert own.read_text(encoding="utf-8") == "mine\n"
    assert not (here / triage.PEERS_DIR / triage.DRAINS).exists()


def test_a_peer_that_does_not_answer_keeps_its_last_copy(here):
    mirror.pull(
        here, answering({"pc-b": said("harness-events-pc-b.log", "old\n")}), ["pc-b"], KNOWN
    )
    old = answering({"pc-b": (2, "python: can't open file 'ledger_mirror.py'")})
    assert mirror.pull(here, old, ["pc-b"], KNOWN) == [
        "ledger-mirror: pc-b not read (its checkout predates it), its last copy kept"
    ]
    down = answering({"pc-b": (255, "ssh: connect timed out")})
    assert "exit 255" in mirror.pull(here, down, ["pc-b"], KNOWN)[0]
    kept = here / triage.PEERS_DIR / "harness-events-pc-b.log"
    assert kept.read_text(encoding="utf-8") == "old\n"


def test_a_pooled_pc_mirrors_nothing(here, tmp_path_factory):
    """The pool carries every shard already, and a mirror would be the same rows twice."""
    pool = tmp_path_factory.mktemp("pool")
    (here / events.POOL_POINTER).write_text(str(pool), encoding="utf-8")
    run = answering({"pc-b": said("harness-events-pc-b.log")})
    assert mirror.pull(here, run, ["pc-b"], KNOWN) == [] and run.calls == []


def test_the_peers_come_from_tailscale_when_none_are_named(here, monkeypatch):
    status = {
        "Self": {"HostName": "pc-a", "OS": "windows", "Online": True},
        "Peer": {
            "1": {"HostName": "PC-B", "OS": "windows", "Online": True},
            "2": {"HostName": "phone", "OS": "android", "Online": True},
            "3": {"HostName": "pc-c", "OS": "windows", "Online": False},
        },
    }
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        if argv[0] == "tailscale":
            return 0, json.dumps(status)
        return said("harness-events-pc-b.log")

    monkeypatch.setattr(mirror.fleet, "known_here", lambda root: KNOWN)
    assert mirror.pull(here, run) == [
        "ledger-mirror: pc-b copied, drains nothing: its rows are this PC's"
    ]
    assert mirror.pull(here, lambda argv, timeout: (1, "no tailscale")) == []


def test_a_mirrored_peer_that_drains_nothing_is_this_pcs_backlog(here):
    """The whole point, end to end through the reading half."""
    row = "2026-12-11T13:00:00+00:00\tevent=agent-report\tproject=devkit\thost=pc-b\tmessage=x\n"
    mirror.pull(here, answering({"pc-b": said("harness-events-pc-b.log", row)}), ["pc-b"], KNOWN)
    assert [i.host for i in triage.open_items(triage.load(peers=True))] == ["pc-b"]


def test_this_pcs_shard_says_whether_it_drains(here, monkeypatch):
    own = here / "logs" / "harness-events-pc-a.log"
    own.write_text("mine\n", encoding="utf-8")
    monkeypatch.setattr(mirror.machine_role, "dispatches_beside", lambda root: True)
    assert mirror.shard(here) == {
        "name": "harness-events-pc-a.log",
        "text": "mine\n",
        "drains": True,
    }
    monkeypatch.setattr(mirror.machine_role, "dispatches_beside", lambda root: False)
    assert mirror.shard(here)["drains"] is False


def test_a_pc_whose_login_is_refused_drains_nothing(here, monkeypatch):
    """desktop-b9fc8vp dispatched, and every session it sent died at its first reply."""
    monkeypatch.setattr(mirror.machine_role, "dispatches_beside", lambda root: True)
    refused = (
        f"2026-12-11T13:00:00+00:00\tevent={mirror.fix_loop.fix_findings.FINDING}\t"
        f"project=devkit\thost=pc-a\tdetail={mirror.fix_loop.LOGIN_KIND}: run claude auth login\n"
    )
    (here / "logs" / "harness-events-pc-a.log").write_text(refused, encoding="utf-8")
    assert mirror.shard(here)["drains"] is False
    assert mirror.drains(here, "pc-b") is True, "another PC's refusal is not this one's"


def test_a_pc_with_no_shard_answers_an_empty_one(here, monkeypatch):
    monkeypatch.setattr(mirror.machine_role, "dispatches_beside", lambda root: False)
    assert mirror.shard(here)["text"] == ""


def test_accepted_takes_only_a_peers_own_named_shard():
    good = {"name": "harness-events-pc-b.log", "text": "x", "drains": True}
    assert mirror.accepted(good, "harness-events-pc-a.log") == (
        "harness-events-pc-b.log",
        "x",
        True,
    )
    assert mirror.accepted(good, "harness-events-pc-b.log") == "named this PC's own shard"
    assert "without" in mirror.accepted({**good, "drains": "yes"}, "harness-events-pc-a.log")


def test_keep_replaces_the_shard_whole_and_leaves_no_part_file(tmp_path):
    where = tmp_path / "peers"
    mirror.keep(where, "harness-events-pc-b.log", "one\n", False)
    mirror.keep(where, "harness-events-pc-b.log", "one\ntwo\n", True)
    assert (where / "harness-events-pc-b.log").read_text(encoding="utf-8") == "one\ntwo\n"
    assert sorted(p.name for p in where.iterdir()) == [triage.DRAINS, "harness-events-pc-b.log"]
    (where / triage.DRAINS).write_text("[]", encoding="utf-8")
    mirror.keep(where, "harness-events-pc-c.log", "", True)
    flags = json.loads((where / triage.DRAINS).read_text(encoding="utf-8"))
    assert flags == {"harness-events-pc-c.log": True}, "a shapeless flag file starts over"


def test_copy_one_says_when_the_shard_could_not_be_kept(here, monkeypatch):
    def full(*args):
        raise OSError("disk full")

    monkeypatch.setattr(mirror, "keep", full)
    line = mirror.copy_one("pc-b", said("harness-events-pc-b.log"), here / triage.PEERS_DIR)
    assert line == "ledger-mirror: pc-b not kept: disk full"


def test_online_is_empty_when_tailscale_answers_nothing_readable():
    assert mirror.online(lambda argv, timeout: (0, "not json")) == []
    assert mirror.online(lambda argv, timeout: (1, "")) == []


def test_answer_of_reads_the_last_line_and_nothing_is_none():
    assert mirror.answer_of('noise\n{"a": 1}\n') == {"a": 1}
    assert mirror.answer_of("") is None
    assert mirror.answer_of("{broken") is None


def test_main_prints_the_shard_as_one_json_line(here, monkeypatch, capsys):
    monkeypatch.setattr(mirror, "shard", lambda: {"name": "n", "text": "", "drains": False})
    assert mirror.main(["shard"]) == 0
    assert json.loads(capsys.readouterr().out) == {"name": "n", "text": "", "drains": False}
    monkeypatch.setattr(mirror, "pull", lambda root: ["ledger-mirror: pc-b copied"])
    assert mirror.main(["pull"]) == 0
    assert "pc-b copied" in capsys.readouterr().out
