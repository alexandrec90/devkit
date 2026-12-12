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
        "files": {},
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
        {},
    ), "a peer that predates cited files cites none"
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


def test_a_tailnet_refusing_this_user_mirrors_the_peers_with_a_fleet_record(here):
    """576c241f: desktop-900mt6f's tailscaled is in server mode for its Administrator, so
    `tailscale status` refuses the user its jobs run as; the SSH records still name peers."""
    record = mirror.fleet.fleet_ssh.Record("pc-b", "u", "ssh-ed25519 AAAA")
    known = mirror.fleet.fleet_ssh.Known(records={"pc-b": record})

    def run(argv, timeout):
        if argv[0] == "tailscale":
            return 1, "401 Unauthorized: Tailscale running in server mode"
        return said("harness-events-pc-b.log")

    assert mirror.pull(here, run, facts=known) == [
        "ledger-mirror: pc-b copied, drains nothing: its rows are this PC's"
    ]
    assert mirror.pull(here, lambda argv, timeout: (0, "not json"), facts=KNOWN) == []


def test_answer_of_reads_the_last_line_and_nothing_is_none():
    assert mirror.answer_of('noise\n{"a": 1}\n') == {"a": 1}
    assert mirror.answer_of("") is None
    assert mirror.answer_of("{broken") is None


FINDING = r"C:\Users\x\vs-code\devkit\logs\findings\friction-1.txt"
TRANSCRIPT = r"C:\Users\x\.claude\projects\C--devkit\abc.jsonl"


def row(stamp: str, **fields: str) -> str:
    rest = "".join(f"\t{k}={v}" for k, v in fields.items())
    return f"{stamp}\tevent=session-friction\tproject=devkit\thost=pc-b\tdetail=d{rest}\n"


def test_a_peer_sends_what_its_open_rows_cite_and_nothing_else(tmp_path, monkeypatch):
    """65830821: a sweep fetched a peer's transcript and `logs/failed/` over ssh by hand."""
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    (tmp_path / "logs" / "findings").mkdir(parents=True)
    (tmp_path / "logs" / "failed").mkdir()
    finding = tmp_path / "logs" / "findings" / "friction-1.txt"
    finding.write_text("why\n", encoding="utf-8", newline="")
    (tmp_path / "logs" / "failed" / "job.log").write_text("boom\n", encoding="utf-8")
    home = tmp_path / "home"
    session = home / ".claude" / "projects" / "C--devkit"
    session.mkdir(parents=True)
    (session / "abc.jsonl").write_text(
        "".join(f"line{n}\n" for n in range(1, 101)), encoding="utf-8"
    )
    text = (
        row("2026-12-11T10:00:00+00:00", evidence=FINDING)
        + row("2026-12-11T11:00:00+00:00", artifact="logs/failed/job.log")
        + row("2026-12-11T12:00:00+00:00", evidence=TRANSCRIPT + "#L50")
        + row("2026-12-11T13:00:00+00:00", evidence=r"C:\Windows\win.ini")
        + row("2026-12-11T14:00:00+00:00", artifact="logs/failed/gone.log")
    )
    files = mirror.cited_files(tmp_path, triage.read_items(text), home=home)
    assert set(files) == {
        "findings/friction-1.txt",
        "failed/job.log",
        "transcripts/C--devkit/abc.jsonl",
    }
    assert files["findings/friction-1.txt"] == "why\n"
    lines = files["transcripts/C--devkit/abc.jsonl"].splitlines()
    assert lines[49] == "line50", "#L50 still names the cited line"
    assert lines[0] == "" and lines[19] == "line20" and len(lines) == 80


def test_a_resolved_row_cites_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    (tmp_path / "logs" / "failed").mkdir(parents=True)
    (tmp_path / "logs" / "failed" / "job.log").write_text("boom\n", encoding="utf-8")
    first = row("2026-12-11T11:00:00+00:00", artifact="logs/failed/job.log")
    done = triage.read_items(first)[0].id
    text = first + f"2026-12-11T12:00:00+00:00\tevent={triage.RESOLVED_EVENT}\tref={done}\tnote=n\n"
    assert mirror.cited_files(tmp_path, triage.read_items(text), home=tmp_path) == {}


def test_the_window_keeps_the_cited_line_when_the_lines_are_too_long(monkeypatch):
    monkeypatch.setattr(mirror, "FILE_BYTES", 40)
    lines = ["x" * 15 for _ in range(10)]
    lines[4] = "cited"
    kept = mirror.window(lines, "t.jsonl#L5").splitlines()
    assert kept[4] == "cited" and sum(1 for k in kept if k) < 10


def test_the_window_of_a_line_past_the_end_is_the_files_end():
    assert mirror.window(["a", "b"], "t.jsonl#L9").splitlines() == ["a", "b"]
    assert mirror.window([], "t.jsonl") == ""


def test_a_peers_cited_files_land_beside_its_shard_and_the_report_names_them(here):
    files = {"findings/friction-1.txt": "why\n", "../escape.txt": "no", "a/../../b": "no"}
    answer = (
        0,
        json.dumps(
            {
                "name": "harness-events-pc-b.log",
                "text": row("2026-12-11T10:00:00+00:00", evidence=FINDING),
                "drains": False,
                "files": files,
            }
        ),
    )
    lines = mirror.pull(here, answering({"pc-b": answer}), ["pc-b"], KNOWN)
    assert lines == [
        "ledger-mirror: pc-b copied, 1 cited file(s), drains nothing: its rows are this PC's"
    ]
    kept = here / triage.PEERS_DIR / triage.PEER_FILES / "harness-events-pc-b"
    assert (kept / "findings" / "friction-1.txt").read_text(encoding="utf-8") == "why\n"
    assert not (here / triage.PEERS_DIR / "escape.txt").exists()
    [item] = triage.open_items(triage.load(peers=True))
    assert item.fields["mirror"] == str(kept / "findings" / "friction-1.txt")
    assert item.fields["evidence"] == FINDING, "outdated() still reads the peer's own path"
    assert f"mirror {kept}" in triage.render(triage.open_items([item]), [item])


def test_a_later_copy_drops_files_no_row_cites_any_more(tmp_path):
    where = tmp_path / "peers"
    mirror.keep(where, "harness-events-pc-b.log", "", False, {"failed/old.log": "x"})
    mirror.keep(where, "harness-events-pc-b.log", "", False, {"failed/new.log": "y"})
    kept = where / triage.PEER_FILES / "harness-events-pc-b" / "failed"
    assert sorted(p.name for p in kept.iterdir()) == ["new.log"]
    mirror.keep(where, "harness-events-pc-b.log", "", False, {})
    assert not (where / triage.PEER_FILES / "harness-events-pc-b").exists()


@pytest.mark.parametrize(
    ("value", "key"),
    [
        (FINDING, "findings/friction-1.txt"),
        ("logs/failed/job.log", "failed/job.log"),
        (TRANSCRIPT + "#L577", "transcripts/C--devkit/abc.jsonl"),
        ("/home/x/.claude/projects/p/s.jsonl", "transcripts/p/s.jsonl"),
        (r"C:\Windows\win.ini", None),
        ("logs/failed/scheduled-*.log", None),
        ("logs", None),
        ("", None),
    ],
)
def test_cited_key_keeps_only_logs_and_transcripts(value, key):
    assert triage.cited_key(value) == key


def test_safe_files_drops_what_could_leave_the_folder_and_keeps_the_rest():
    files = {"failed/a.log": "x", "../a": "x", "a/./b": "x", "c:/x": "x", "ok.txt": 3}
    assert mirror.safe_files(files) == {"failed/a.log": "x"}
    assert mirror.safe_files(["failed/a.log"]) == {}
    assert mirror.safe_files(None) == {}


def test_keep_files_writes_each_key_below_the_peers_folder(tmp_path):
    mirror.keep_files(tmp_path, "harness-events-pc-b.log", {"failed/a.log": "x\n"})
    kept = tmp_path / triage.PEER_FILES / "harness-events-pc-b" / "failed" / "a.log"
    assert kept.read_text(encoding="utf-8") == "x\n"
    assert not list((tmp_path / triage.PEER_FILES).glob(".*.part"))


def test_cited_text_reads_a_logs_tail_and_nothing_that_is_not_there(tmp_path, monkeypatch):
    monkeypatch.setattr(mirror, "FILE_BYTES", 4)
    (tmp_path / "failed").mkdir()
    (tmp_path / "failed" / "a.log").write_bytes(b"0123456789")
    assert mirror.cited_text(tmp_path, tmp_path, "failed/a.log", "logs/failed/a.log") == "6789"
    assert mirror.cited_text(tmp_path, tmp_path, "failed/b.log", "logs/failed/b.log") is None


def test_main_prints_the_shard_as_one_json_line(here, monkeypatch, capsys):
    monkeypatch.setattr(mirror, "shard", lambda: {"name": "n", "text": "", "drains": False})
    assert mirror.main(["shard"]) == 0
    assert json.loads(capsys.readouterr().out) == {"name": "n", "text": "", "drains": False}
    monkeypatch.setattr(mirror, "pull", lambda root: ["ledger-mirror: pc-b copied"])
    assert mirror.main(["pull"]) == 0
    assert "pc-b copied" in capsys.readouterr().out
