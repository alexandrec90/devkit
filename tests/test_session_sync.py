"""scripts/session_sync.py: the PC that keeps every PC's Claude sessions, named and watched."""

from __future__ import annotations

import json
from pathlib import Path

import carried_sessions as carried
import fix_findings
import fleet_ssh
import pytest
import session_sync as sync
from test_carried_sessions import AWAY, KEEPER, data, entry, index

HERE = "desk-here"
NOW = 2_000_000_000.0
HOUR = 3600.0
FINE = carried.Reading("", {}, 500_000, 5 * 1024**2)
DOWN = carried.Reading("timed out")


@pytest.fixture(autouse=True)
def this_pc(monkeypatch):
    monkeypatch.delenv(carried.HOST_ENV, raising=False)
    monkeypatch.setattr(carried, "this_machine", lambda: HERE)


def records(*hosts: str) -> dict[str, fleet_ssh.Record]:
    return {host: fleet_ssh.Record(host, "me", "ssh-ed25519 k") for host in hosts}


FLEET = records(HERE, AWAY, KEEPER)


# --- the name -----------------------------------------------------------------------------


def test_a_pc_with_no_name_takes_the_one_its_peers_have(tmp_path):
    asked: list[str] = []

    def ask(record):
        asked.append(record.host)
        return KEEPER if record.host == AWAY else ""

    said = sync.adopt(FLEET, HERE, tmp_path / "data", ask)
    path = tmp_path / "data" / carried.HOST_FILE
    assert path.read_text(encoding="utf-8") == f"{KEEPER}\n" and str(path) in said
    assert asked == [AWAY, KEEPER], "this PC is not asked"


def test_a_name_that_is_there_is_never_touched(tmp_path):
    folder = data(tmp_path, host="mine")
    assert sync.adopt(FLEET, HERE, folder, lambda r: pytest.fail("asked")) == ""
    path = folder / carried.HOST_FILE
    path.write_text("", encoding="utf-8")
    assert sync.adopt(FLEET, HERE, folder, lambda r: pytest.fail("asked")) == ""
    assert path.read_text(encoding="utf-8") == "", "emptied on purpose: carried nowhere"


@pytest.mark.parametrize(
    ("names", "said"),
    [
        ({}, "no peer names"),
        ({AWAY: KEEPER, KEEPER: AWAY}, "disagree"),
        ({AWAY: "someones-nas"}, "not one of the fleet"),
        ({AWAY: "D:\\share"}, "not one of the fleet"),
    ],
)
def test_a_name_that_is_not_certain_is_not_written(tmp_path, names, said):
    answer = sync.adopt(FLEET, HERE, tmp_path, lambda r: names.get(r.host, ""))
    assert said in answer and not (tmp_path / carried.HOST_FILE).exists()
    assert "someones-nas" not in answer


def test_a_folder_that_cannot_be_written_is_said(tmp_path):
    (tmp_path / "file").write_text("", encoding="utf-8")
    said = sync.adopt(FLEET, HERE, tmp_path / "file" / "data", lambda r: KEEPER)
    assert said.startswith("could not write")


def test_a_peers_file_is_read_over_sftp_by_its_published_login():
    def run(argv, _timeout):
        assert "User=me" in argv and argv[-1] == AWAY
        commands = Path(argv[argv.index("-b") + 1]).read_text(encoding="utf-8")
        assert commands.startswith(f"-get {sync.PEER_FILE} ")
        Path(commands.split('"')[1]).write_text(f"{KEEPER}\r\n", encoding="utf-8-sig")

    assert sync.peer_host(FLEET[AWAY], run) == KEEPER
    assert sync.peer_host(FLEET[AWAY], lambda argv, timeout: None) == ""


def test_join_reads_the_records_the_last_fetch_left(monkeypatch):
    fetched = []
    monkeypatch.setattr(
        sync.fleet_ssh, "read_published", lambda git, fetch: fetched.append(fetch) or ({}, "")
    )
    monkeypatch.setattr(sync, "adopt", lambda records: f"asked {len(records)}")
    assert sync.join(None) == "asked 0" and fetched == [False]


# --- the look -----------------------------------------------------------------------------


def test_the_clock_starts_at_the_first_failure_and_ends_at_an_answer():
    first = sync.look(KEEPER, DOWN, sync.look(KEEPER, FINE, {}, NOW), NOW + HOUR)
    assert first["down_since"] == NOW + HOUR
    assert first["store_bytes"] == FINE.store_bytes, "the size last read is kept"
    second = sync.look(KEEPER, DOWN, first, NOW + 2 * HOUR)
    assert second["down_since"] == NOW + HOUR
    assert sync.look(KEEPER, FINE, second, NOW + 3 * HOUR)["down_since"] is None


def test_a_gap_in_the_looks_or_another_pc_starts_the_clock_again():
    first = sync.look(KEEPER, DOWN, {}, NOW)
    assert sync.look(KEEPER, DOWN, first, NOW + 48 * HOUR)["down_since"] == NOW + 48 * HOUR
    assert sync.look("other", DOWN, first, NOW + HOUR)["down_since"] == NOW + HOUR


def tailnet(online: bool, me: bool = True) -> str:
    peer = {"HostName": KEEPER, "DNSName": f"{KEEPER}.tail1.ts.net.", "Online": online}
    return json.dumps({"Self": {"Online": me, "HostName": HERE}, "Peer": {"k": peer}})


def test_a_day_out_of_reach_is_wrong_and_less_is_not():
    state = sync.look(KEEPER, DOWN, {}, NOW)
    assert sync.details(state, NOW + 23 * HOUR) == []
    [line] = sync.details(state, NOW + 24 * HOUR)
    assert "has not answered SFTP for a day" in line
    assert sync.details(state, NOW + 90 * HOUR) == [line], "one row, however long it lasts"


def test_a_pc_that_is_off_is_a_persons_step():
    state = sync.look(KEEPER, DOWN, {}, NOW)
    [line] = sync.details(state, NOW + 25 * HOUR, tailnet(online=False))
    assert f"{sync.triage.PERSON_STEP} power on {KEEPER}" in line
    [line] = sync.details(state, NOW + 25 * HOUR, tailnet(online=True))
    assert sync.triage.PERSON_STEP not in line


def test_low_disk_is_wrong_and_the_store_is_not_what_to_delete():
    low = carried.Reading("", {}, sync.LOW_DISK_MB - 1, 0)
    [line] = sync.details(sync.look(KEEPER, low, {}, NOW), NOW)
    assert f"delete nothing under ~/{carried.STORE}" in line
    assert sync.details(sync.look(KEEPER, FINE, {}, NOW), NOW) == []


def test_the_report_gives_the_stores_size_and_whether_it_was_reached():
    said = sync.report(sync.look(KEEPER, FINE, {}, NOW))
    assert said == f"sessions kept on {KEEPER}: ~/{carried.STORE} is 5.0 MB, 488 GB free there"
    said = sync.report(sync.look(KEEPER, DOWN, {}, NOW))
    assert "size unknown" in said and "NOT REACHED: timed out" in said
    assert sync.report({}) == ""


def test_offline_here_needs_tailscale_to_say_so():
    assert sync.offline_here(tailnet(online=True, me=False))
    assert not sync.offline_here(tailnet(online=False))
    assert not sync.offline_here("") and not sync.offline_here("[]")


# --- a pass -------------------------------------------------------------------------------


def file(root: Path, watched: sync.Watched) -> None:
    fix_findings.record_all(watched.findings, sync.triage.load(root), root)


def rows(root: Path):
    return sync.triage.open_items(sync.triage.load(root), (fix_findings.FINDING,))


def test_a_pass_writes_down_the_look_and_the_copies_that_are_older_here(tmp_path):
    folder = data(tmp_path, entry("v2", "v1", tree="C:/x"))
    reading = carried.Reading("", {AWAY: index(entry("v3", "v2"))}, 500_000, 1024)
    watched = sync.watch(tmp_path, NOW, folder, lambda where: reading, lambda: "")
    assert watched.findings == [] and watched.lines == [sync.last_report(tmp_path)]
    state = carried.read_state(tmp_path)
    assert state["checked"] == NOW and state["older"]["s1"]["kind"] == carried.OLDER


def test_a_finding_is_retired_by_the_pass_that_finds_it_over(tmp_path):
    folder = data(tmp_path)
    for hour in range(26):
        at = NOW + hour * HOUR
        watched = sync.watch(tmp_path, at, folder, lambda where: DOWN, lambda: "")
        file(tmp_path, watched)
    [row] = rows(tmp_path)
    assert KEEPER in row.fields["detail"]
    watched = sync.watch(tmp_path, NOW + 27 * HOUR, folder, lambda where: FINE, lambda: "")
    assert any(row.id in line for line in watched.lines) and rows(tmp_path) == []


def test_retire_leaves_what_still_holds_and_every_other_kind(tmp_path):
    kinds = [(sync.KIND, "still so"), (sync.KIND, "over"), ("other", "over")]
    found = [fix_findings.Finding(kind, sync.PROJECT, detail) for kind, detail in kinds]
    file(tmp_path, sync.Watched([], found))
    assert len(sync.retire(tmp_path, ["still so"])) == 1
    left = {row.fields["detail"] for row in rows(tmp_path)}
    assert left == {f"{sync.KIND}: still so", "other: over"}


def test_the_state_is_replaced_whole(tmp_path):
    sync.write_state(tmp_path, {"host": "a", "checked": 1})
    sync.write_state(tmp_path, {"host": "b"})
    assert carried.read_state(tmp_path) == {"host": "b"}
    assert [path.name for path in (tmp_path / "logs").iterdir()] == ["session-sync.json"]


def test_a_pc_off_the_network_judges_nothing(tmp_path):
    offline = lambda: tailnet(online=False, me=False)  # noqa: E731 - a one-line stand-in
    watched = sync.watch(tmp_path, NOW, data(tmp_path), lambda where: DOWN, offline)
    assert watched.findings == [] and "off the tailnet" in watched.lines[0]
    assert carried.read_state(tmp_path) == {}


def test_a_pc_that_keeps_no_sessions_anywhere_is_asked_nothing(tmp_path):
    watched = sync.watch(tmp_path, NOW, tmp_path / "none", lambda w: pytest.fail("read"))
    assert watched == sync.Watched()


def test_an_index_devkit_cannot_read_is_a_finding(tmp_path):
    folder = data(tmp_path)
    (folder / carried.KNOWN_FILE).write_text("[]", encoding="utf-8")
    [found] = sync.watch(tmp_path, NOW, folder, lambda where: FINE, lambda: "").findings
    assert "cannot be told" in found.detail


def test_the_scheduled_pass_asks_the_peers_once_an_hour(tmp_path, monkeypatch):
    monkeypatch.setattr(carried, "data_dir", lambda: tmp_path / "none")
    monkeypatch.setattr(sync.time, "time", lambda: NOW)
    monkeypatch.setattr(sync, "join", lambda git: "no peer names one")
    assert sync.scheduled(tmp_path, None).lines == ["no peer names one"]
    monkeypatch.setattr(sync.time, "time", lambda: NOW + HOUR - 1)
    assert sync.scheduled(tmp_path, None).lines == []
    monkeypatch.setattr(sync.time, "time", lambda: NOW + HOUR)
    assert sync.scheduled(tmp_path, None).lines == ["no peer names one"]
