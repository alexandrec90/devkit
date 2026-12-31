"""`scripts/secrets_sync.py`, the way up: a key changed in any PC's `.env` reaches the store,
and from there every other PC, with nobody editing the store by hand.

The owner, 2026-12-28: "I just want a system that keeps everything in sync so I don't have
to worry about maintaining these keys." Until then a key changed on any PC but the secrets
host was put back by the next pull. The fleet here is two real folders, each with its own
home, and `run` answers an ssh by running the peer's verb over its folder.
"""

from __future__ import annotations

import json
import os

import pytest
from support import load_script

sync = load_script("scripts/secrets_sync.py")
KNOWN = sync.fleet.fleet_ssh.Known()
HOST, LAPTOP = "pc-host", "pc-laptop"
PROJECT = "ibkr_trader"


class Fleet:
    """Two PCs, each a workspace and a home under `tmp_path`; `at` puts this process on one."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.tmp, self.patch = tmp_path, monkeypatch
        for host in (HOST, LAPTOP):
            (self.ws(host) / "devkit").mkdir(parents=True)
            (self.ws(host) / PROJECT / ".git").mkdir(parents=True)
            self.home(host).mkdir()

    def ws(self, host):
        return self.tmp / host / "ws"

    def home(self, host):
        return self.tmp / host / "home"

    def env(self, host):
        return self.ws(host) / PROJECT / ".env"

    def keys(self, host) -> dict:
        return sync.parse(self.env(host).read_text(encoding="utf-8"))

    def store(self) -> dict:
        return sync.read_store(self.home(HOST)).get(PROJECT, {})

    def at(self, host) -> None:
        self.patch.setenv("DEVKIT_HOST", host)
        self.patch.setenv("DEVKIT_DIR", str(self.ws(host) / "devkit"))
        self.patch.setenv("HOME", str(self.home(host)))
        self.patch.setenv("USERPROFILE", str(self.home(host)))

    def run(self, argv, _timeout):
        """An ssh to a peer, `["ssh", host, script, verb]`, answered from its folders."""
        _, host, _, verb = argv
        back = os.environ["DEVKIT_HOST"]
        self.at(host)
        try:
            answer = {
                "export": sync.read_store,
                "envs": lambda: sync.envs(self.ws(host)),
                "edits": lambda: sync.state(self.ws(host)),
            }[verb]()
        finally:
            self.at(back)
        return 0, json.dumps(answer) + "\n"

    def sync(self, host) -> list[str]:
        self.at(host)
        return sync.sync(self.ws(host) / "devkit", self.run, KNOWN)


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    world = Fleet(tmp_path, monkeypatch)
    settings = {
        "devkit.secretsHost": HOST,
        "devkit.rotatingSecrets": {PROJECT: ["QUESTRADE_TOKEN"]},
    }
    monkeypatch.setattr(
        sync.project_registry, "setting", lambda key, default, **kw: settings.get(key, default)
    )
    monkeypatch.setattr(sync.database_login, "ask", lambda *_: sync.database_login.ABSENT)
    monkeypatch.setattr(
        sync.fleet,
        "remote_for",
        lambda host, root, script, *args, facts=None: ["ssh", host, script, *args],
    )
    monkeypatch.setattr(sync.fleet, "workstations", lambda *_: ([HOST, LAPTOP], [], ""))
    return world


@pytest.fixture
def settled(fleet):
    """Both PCs hold `FMP_KEY=old`, from a store that does."""
    made_up = "FMP_KEY=old\nPOSTGRES_PASSWORD=db\nQUESTRADE_TOKEN=q1\n"  # pragma: allowlist secret
    fleet.env(HOST).write_text(made_up, encoding="utf-8")
    fleet.sync(HOST)
    fleet.sync(LAPTOP)
    assert fleet.keys(LAPTOP)["FMP_KEY"] == "old"
    return fleet


def rewrite(fleet, host, old, new) -> None:
    text = fleet.env(host).read_text(encoding="utf-8")
    assert old in text
    fleet.env(host).write_text(text.replace(old, new), encoding="utf-8")


def test_a_key_changed_on_one_pc_reaches_the_store_and_the_other(settled, tmp_path):
    rewrite(settled, LAPTOP, "FMP_KEY=old", "FMP_KEY=new")
    settled.sync(LAPTOP)
    assert settled.keys(LAPTOP)["FMP_KEY"] == "new", "the pull put the old key back"
    said = settled.sync(HOST)
    assert settled.store()["FMP_KEY"] == "new"
    assert settled.keys(HOST)["FMP_KEY"] == "new"
    settled.sync(LAPTOP)
    assert settled.keys(LAPTOP)["FMP_KEY"] == "new"
    assert "FMP_KEY" in " ".join(said) and "new" not in " ".join(said).split()
    rows = (settled.home(HOST) / sync.HISTORY).read_text(encoding="utf-8").splitlines()
    edit = [row for row in map(json.loads, rows) if row["verb"] == "edit"]
    assert [(row["key"], row["from"]) for row in edit] == [("FMP_KEY", LAPTOP)]
    assert (edit[0]["before"], edit[0]["after"]) == (
        sync.fingerprint("old"),
        sync.fingerprint("new"),
    )


def test_a_key_changed_on_the_host_reaches_the_other(settled):
    rewrite(settled, HOST, "FMP_KEY=old", "FMP_KEY=new")
    settled.sync(HOST)
    settled.sync(LAPTOP)
    assert settled.store()["FMP_KEY"] == settled.keys(LAPTOP)["FMP_KEY"] == "new"


def test_a_key_changed_in_the_store_still_reaches_every_pc(settled):
    path = settled.home(HOST) / sync.STORE / f"{PROJECT}.env"
    path.write_text(path.read_text(encoding="utf-8").replace("old", "new"), encoding="utf-8")
    settled.sync(HOST)
    settled.sync(LAPTOP)
    assert settled.keys(HOST)["FMP_KEY"] == settled.keys(LAPTOP)["FMP_KEY"] == "new"


def test_a_new_key_on_any_pc_is_shared_with_nobody_seeding(settled):
    with settled.env(LAPTOP).open("a", encoding="utf-8") as out:
        out.write("TIINGO_API_KEY=fresh\n")
    settled.sync(HOST)
    assert settled.keys(HOST)["TIINGO_API_KEY"] == "fresh"  # pragma: allowlist secret


def test_where_two_pcs_changed_one_key_the_newest_env_wins_everywhere(settled):
    rewrite(settled, LAPTOP, "FMP_KEY=old", "FMP_KEY=earlier")
    rewrite(settled, HOST, "FMP_KEY=old", "FMP_KEY=later")
    os.utime(settled.env(LAPTOP), (1_000, 1_000))
    settled.sync(HOST)
    settled.sync(LAPTOP)
    assert settled.keys(HOST)["FMP_KEY"] == settled.keys(LAPTOP)["FMP_KEY"] == "later"


@pytest.mark.parametrize("wiped", ["FMP_KEY=", 'FMP_KEY=""', "FMP_KEY=your-key-here", ""])
def test_a_key_blanked_or_reset_to_the_example_is_put_back_not_spread(settled, wiped):
    """A `.env` copied afresh from its example must not wipe the key on every PC."""
    (settled.ws(LAPTOP) / PROJECT / ".env.example").write_text(
        "FMP_KEY=your-key-here\n", encoding="utf-8"
    )
    rewrite(settled, LAPTOP, "FMP_KEY=old", wiped)
    settled.sync(LAPTOP)
    settled.sync(HOST)
    assert settled.store()["FMP_KEY"] == "old"
    assert settled.keys(LAPTOP)["FMP_KEY"] == "old"


def test_a_blank_new_key_never_beats_a_pc_that_has_it(fleet):
    fleet.env(LAPTOP).write_text("FMP_KEY=real\n", encoding="utf-8")
    fleet.env(HOST).write_text("FMP_KEY=\n", encoding="utf-8")
    os.utime(fleet.env(LAPTOP), (1_000, 1_000))
    fleet.sync(HOST)
    assert fleet.store()["FMP_KEY"] == fleet.keys(HOST)["FMP_KEY"] == "real"


def test_a_database_password_and_a_rotating_token_stay_on_their_pc(settled):
    rewrite(settled, HOST, "POSTGRES_PASSWORD=db", "POSTGRES_PASSWORD=mine")
    rewrite(settled, HOST, "QUESTRADE_TOKEN=q1", "QUESTRADE_TOKEN=q2")
    settled.sync(HOST)
    settled.sync(LAPTOP)
    assert settled.store()["POSTGRES_PASSWORD"] == "db"  # pragma: allowlist secret
    assert "QUESTRADE_TOKEN" not in settled.store()
    assert "QUESTRADE_TOKEN" not in settled.keys(LAPTOP)


def test_the_store_keeps_the_file_it_replaced(settled):
    rewrite(settled, LAPTOP, "FMP_KEY=old", "FMP_KEY=new")
    settled.sync(HOST)
    kept = settled.home(HOST) / sync.STORE / f"{PROJECT}.env.previous"
    assert "FMP_KEY=old" in kept.read_text(encoding="utf-8")
    assert set(sync.read_store(settled.home(HOST))) == {PROJECT}, "the copy was read as a store"


@pytest.mark.parametrize(
    "answer",
    [
        "no",
        {"edits": "no"},
        {"edits": {"../x": {"FMP_KEY": {"value": "v", "base": sync.fingerprint("old")}}}},
        {"edits": {PROJECT: {"FMP_KEY": {"value": "a\nB=1", "base": sync.fingerprint("old")}}}},
        {"edits": {PROJECT: {"FMP_KEY": "v"}}},
        {"edits": {PROJECT: {"OTHER": {"value": "v", "base": ""}}}},
    ],
)
def test_an_odd_answer_changes_no_store(answer):
    changed, _, _ = sync.accept({LAPTOP: answer}, {PROJECT: {"FMP_KEY": "old"}}, {})
    assert changed == {}


def test_a_pull_that_read_no_store_keeps_what_was_last_in_step(settled):
    """Else an edit made with the secrets host off would look like nothing to offer."""
    before = sync.read_synced(settled.home(LAPTOP))
    settled.at(LAPTOP)
    sync.pull(settled.ws(LAPTOP) / "devkit", lambda *_: (255, "no route"), KNOWN)
    assert before and sync.read_synced(settled.home(LAPTOP)) == before


def edit(value: str, base: str, mtime: float = 1.0) -> dict:
    return {"value": value, "base": sync.fingerprint(base), "mtime": mtime}


def test_edits_are_the_keys_that_moved_since_the_last_agreement(tmp_path):
    (tmp_path / PROJECT).mkdir()
    (tmp_path / PROJECT / ".env").write_text("A=1\nB=changed\n", encoding="utf-8")
    synced = {PROJECT: {"A": sync.fingerprint("1"), "B": sync.fingerprint("2")}, "gone": {"C": "x"}}
    found = sync.edits(tmp_path, synced)
    assert list(found) == [PROJECT] and list(found[PROJECT]) == ["B"]
    assert found[PROJECT]["B"]["value"] == "changed"
    assert sync.here(tmp_path, "gone") == {}


def test_waiting_drops_an_edit_the_store_has_moved_past():
    changed = {PROJECT: {"A": edit("new", "old"), "B": edit("new", "older")}}
    assert sync.waiting(changed, {PROJECT: {"A": "old", "B": "old"}}) == {PROJECT: frozenset({"A"})}


def test_offered_puts_the_newest_env_first_and_drops_what_is_misshapen():
    answers = {
        "pc-1": {"edits": {PROJECT: {"A": edit("x", "old", 1.0), "B": {"value": "y"}}}},
        "pc-2": {"edits": {PROJECT: {"A": edit("z", "old", 2.0)}}},
    }
    assert [(row[1], row[4]) for row in sync.offered(answers)] == [("pc-2", "z"), ("pc-1", "x")]


def test_change_store_sets_a_key_in_place_and_leaves_the_rest(tmp_path):
    path = tmp_path / sync.STORE / "p.env"
    path.parent.mkdir(parents=True)
    path.write_text("# mine\nA=1\nB=2\n", encoding="utf-8")
    sync.change_store({"p": {"A": "3"}}, tmp_path)
    assert path.read_text(encoding="utf-8") == "# mine\nA=3\nB=2\n"


def test_record_synced_keeps_the_old_agreement_of_a_waiting_key(settled):
    settled.at(LAPTOP)
    workspace = settled.ws(LAPTOP)
    rewrite(settled, LAPTOP, "FMP_KEY=old", "FMP_KEY=new")
    store = {PROJECT: {"FMP_KEY": "old"}}
    assert sync.record_synced(workspace, store, {PROJECT: frozenset({"FMP_KEY"})}) == []
    assert sync.read_synced()[PROJECT] == {"FMP_KEY": sync.fingerprint("old")}
    assert sync.record_synced(workspace, store, {}) == []
    assert sync.read_synced()[PROJECT] == {}


def test_collect_with_nothing_changed_leaves_the_store_file_alone(settled):
    settled.at(HOST)
    path = settled.home(HOST) / sync.STORE / f"{PROJECT}.env"
    before = path.stat().st_mtime_ns
    assert sync.collect(settled.ws(HOST) / "devkit", settled.run, KNOWN) == []
    assert path.stat().st_mtime_ns == before


def test_an_env_marked_before_the_wording_changed_is_not_marked_twice():
    text = f"{sync.OLD_MARKER}\nA=1\n"
    merged, _ = sync.merge(text, {"B": "2"})
    assert sync.MARKER not in merged and merged.endswith("B=2\n")
    assert sync.wants_example(text)


def test_a_record_that_cannot_be_read_is_none(tmp_path):
    path = tmp_path / sync.SYNCED
    path.parent.mkdir(parents=True)
    for text in ("not json", "[]", '{"p": 1}'):
        path.write_text(text, encoding="utf-8")
        assert sync.read_synced(tmp_path) == {}


def test_state_says_when_this_pc_last_synced(settled):
    settled.at(LAPTOP)
    assert sync.state(settled.ws(LAPTOP))["at"] > 0
    (settled.home(LAPTOP) / sync.SYNCED).unlink()
    assert sync.state(settled.ws(LAPTOP)) == {"at": 0.0, "edits": {}}
