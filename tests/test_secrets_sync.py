"""`scripts/secrets_sync.py`: each project's shared secrets kept on one PC and merged into
every PC's `.env`.

d2-trader's dashboard moved to desktop-b9fc8vp on 2026-12-14 and failed to start: that PC
had no `.env` for it, and every key lived in a separate hand-kept copy on each PC. Every
test writes under `tmp_path`, never to a real home or checkout.
"""

from __future__ import annotations

import json

import pytest
from support import load_script

sync = load_script("scripts/secrets_sync.py")
KNOWN = sync.fleet.fleet_ssh.Known()
VALUE = "s3cr3t-value-never-printed"


def registry(monkeypatch, host: str, rotating: object = None) -> None:
    """`projects.toml` naming `host` as the secrets host, and `rotating` when given."""
    settings: dict[str, object] = {"devkit.secretsHost": host}
    if rotating is not None:
        settings["devkit.rotatingSecrets"] = rotating
    monkeypatch.setattr(
        sync.project_registry, "setting", lambda key, default, **kw: settings.get(key, default)
    )


def database(monkeypatch, says: str) -> list[tuple]:
    """This PC's database answers `says` to any login; the list of logins it was asked."""
    asked: list[tuple] = []

    def ask(*login: str) -> str:
        asked.append(login)
        return says

    monkeypatch.setattr(sync.database_login, "ask", ask)
    return asked


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A workspace holding devkit and a d2-trader checkout, on PC `pc-a`, whose home is
    `tmp_path/home`, with `pc-b` as the secrets host."""
    workspace = tmp_path / "ws"
    (workspace / "devkit").mkdir(parents=True)
    (workspace / "d2-trader" / ".git").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("DEVKIT_DIR", str(workspace / "devkit"))
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    registry(monkeypatch, "PC-B")
    database(monkeypatch, sync.database_login.ABSENT)
    # The real argv places the checkout relative to the home, which `tmp_path` need not be in.
    monkeypatch.setattr(
        sync.fleet,
        "remote_for",
        lambda host, root, script, *args, facts=None: ["ssh", host, "python", script, *args],
    )
    return workspace


def store_answer(shared: dict) -> tuple[int, str]:
    return 0, "noise first\n" + json.dumps(shared) + "\n"


# --- what counts as a secret ----------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "OPENAI_API_KEY",
        "POSTGRES_PASSWORD",
        "GITHUB_TOKEN",
        "DISCORD_WEBHOOK_URL",
        "IBKR_USERNAME",
        "TWS_USERID",
        "TWS_USERID_PAPER",
        "AWS_SECRET_ACCESS_KEY",
        "BOTTOKEN",
        "SENTRY_DSN",
    ],
)
def test_a_key_named_as_a_secret_is_one(key):
    assert sync.is_secret(key)


@pytest.mark.parametrize(
    "key", ["APP_HOST_PORT", "COMPOSE_PROJECT_NAME", "DATABASE_URL", "PACE_JITTER", "KEYBOARD"]
)
def test_a_port_a_name_or_a_url_is_not_a_secret(key):
    """These differ per PC, so `seed` leaves them in each `.env`. `KEYBOARD` is one word,
    not a key: only a part ending in KEY counts."""
    assert not sync.is_secret(key)


@pytest.mark.parametrize(
    ("key", "database"),
    [
        ("POSTGRES_PASSWORD", True),
        ("db_user", True),
        ("REDIS_PASSWORD", True),
        ("API_KEY", False),
        ("DBT_TOKEN", False),
        ("APP_DB_PASSWORD", False),
    ],
)
def test_a_database_credential_is_told_by_its_first_part(key, database):
    assert sync.is_database(key) is database


# --- merging into a .env --------------------------------------------------------------------


def test_parse_reads_values_as_written_and_the_last_of_a_repeat_wins():
    text = "# c\nA=1\nexport B = 'two words'\nA=3\nnot a line\n"
    assert sync.parse(text) == {"A": "3", "B": "'two words'"}


def test_merge_sets_a_key_in_place_and_leaves_every_other_line_alone():
    text = "APP_HOST_PORT=8010\r\nexport API_KEY=old\r\n# note\r\nOTHER=x\r\n"
    merged, changed = sync.merge(text, {"API_KEY": "new"})
    assert merged == "APP_HOST_PORT=8010\r\nexport API_KEY=new\r\n# note\r\nOTHER=x\r\n"
    assert changed == ["API_KEY"]


def test_merge_appends_a_missing_key_under_the_marker_once():
    merged, changed = sync.merge("PORT=1", {"API_KEY": "k", "TOKEN": "t"})
    assert merged == f"PORT=1\n{sync.MARKER}\nAPI_KEY=k\nTOKEN=t\n"
    assert changed == ["API_KEY", "TOKEN"]
    again, more = sync.merge(merged, {"API_KEY": "k", "TOKEN": "t", "PASS": "p"})
    assert again.count(sync.MARKER) == 1 and again.endswith("PASS=p\n") and more == ["PASS"]


def test_merge_never_changes_a_database_password_a_pc_already_has():
    """A PC offline during `seed` may hold another password, which its database accepts."""
    text = "POSTGRES_PASSWORD=local\n"
    shared = {"POSTGRES_PASSWORD": "shared"}  # pragma: allowlist secret - a made-up value
    assert sync.merge(text, shared) == (text, [])
    merged, changed = sync.merge("", shared)
    assert merged.endswith("POSTGRES_PASSWORD=shared\n") and changed == ["POSTGRES_PASSWORD"]


def test_merge_of_what_is_already_there_changes_nothing():
    text = "API_KEY = k\n"
    assert sync.merge(text, {"API_KEY": "k"}) == (text, [])


def test_merge_into_no_file_makes_one_of_the_shared_keys():
    assert sync.merge("", {"API_KEY": "k"}) == (f"{sync.MARKER}\nAPI_KEY=k\n", ["API_KEY"])


# --- reading the store ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (["x"], "something other than a store"),
        ({"../escape": {}}, "named a project"),
        ({"p": "keys"}, "something other than keys"),
        ({"p": {"BAD-KEY": "v"}}, "named a key"),
        ({"p": {"K": "a\nINJECTED=1"}}, "one line"),
        ({"p": {"K": 3}}, "one line"),
    ],
)
def test_a_store_answer_that_could_write_outside_its_lines_is_refused(answer, why):
    got = sync.valid(answer)
    assert isinstance(got, str) and why in got


def test_the_store_is_read_from_the_home_one_file_per_project(tmp_path):
    folder = tmp_path / sync.STORE
    folder.mkdir(parents=True)
    (folder / "d2-trader.env").write_text("# c\nAPI_KEY=k\n", encoding="utf-8")
    (folder / "notes.txt").write_text("ignored", encoding="utf-8")
    assert sync.read_store(tmp_path) == {"d2-trader": {"API_KEY": "k"}}
    assert sync.read_store(tmp_path / "nowhere") == {}


def test_fetch_returns_the_peers_store_or_why_it_was_not_read(ws):
    root = ws / "devkit"
    shared = {"d2-trader": {"K": "v"}}
    assert sync.fetch("pc-b", root, lambda a, t: store_answer(shared), KNOWN) == shared
    assert sync.fetch("pc-b", root, lambda a, t: (1, ""), KNOWN) == "pc-b not read (exit 1)"
    refused = sync.fetch("pc-b", root, lambda a, t: store_answer({"../x": {}}), KNOWN)
    assert refused == "pc-b refused: it named a project '../x'"


# --- pulling --------------------------------------------------------------------------------


def test_apply_goes_on_past_an_env_it_cannot_read(ws):
    """One project's broken `.env` is named and left as it was; the next still gets its keys."""
    (ws / "another" / ".git").mkdir(parents=True)
    broken = ws / "another" / ".env"
    broken.write_bytes(b"K=\xff\n")
    lines = sync.apply(ws, {"another": {"K": "v"}, "d2-trader": {"K": "v"}})
    assert lines[0].startswith("secrets: another not read: ")
    assert lines[1:] == ["secrets: d2-trader: created .env with K"]
    assert broken.read_bytes() == b"K=\xff\n"


def test_pull_writes_the_peers_store_into_each_checkout_and_names_keys_only(ws):
    env = ws / "d2-trader" / ".env"
    env.write_text("APP_HOST_PORT=8010\nAPI_KEY=old\n", encoding="utf-8")
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        return store_answer({"d2-trader": {"API_KEY": VALUE}, "absent": {"K": "v"}})

    lines = sync.pull(ws / "devkit", run, facts=KNOWN)
    assert calls == [["ssh", "pc-b", "python", "secrets_sync.py", "export"]]
    assert env.read_text(encoding="utf-8") == f"APP_HOST_PORT=8010\nAPI_KEY={VALUE}\n"
    assert lines == ["secrets: d2-trader: set API_KEY"], "a project not checked out is skipped"
    assert VALUE not in " ".join(lines)
    assert not list((ws / "d2-trader").glob("*part*"))


def history(tmp_path) -> list[dict]:
    path = tmp_path / "home" / sync.HISTORY
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_pull_keeps_what_it_overwrote_by_fingerprint_never_by_value(ws, tmp_path):
    """2026-12-18: asked which value a sync had replaced, only an overwritten log held it."""
    env = ws / "d2-trader" / ".env"
    env.write_text("API_KEY=old\n", encoding="utf-8")
    sync.pull(ws / "devkit", lambda a, t: store_answer({"d2-trader": {"API_KEY": VALUE}}), KNOWN)
    sync.pull(ws / "devkit", lambda a, t: store_answer({"d2-trader": {"API_KEY": "v2"}}), KNOWN)
    first, second = history(tmp_path)
    assert first["verb"] == "pull" and first["host"] == "pc-a" and first["store"] == "pc-b"
    assert (first["project"], first["key"]) == ("d2-trader", "API_KEY")
    assert first["before"] == sync.fingerprint("old")
    assert first["after"] == second["before"] == sync.fingerprint(VALUE)
    assert first["at"]
    assert VALUE not in (tmp_path / "home" / sync.HISTORY).read_text(encoding="utf-8")


def test_a_pull_that_changes_nothing_or_only_reports_adds_no_history(ws, tmp_path):
    (ws / "d2-trader" / ".env").write_text("K=v\n", encoding="utf-8")
    sync.pull(ws / "devkit", lambda a, t: store_answer({"d2-trader": {"K": "v"}}), KNOWN)
    sync.pull(
        ws / "devkit", lambda a, t: store_answer({"d2-trader": {"K": "w"}}), KNOWN, write=False
    )
    assert not (tmp_path / "home" / sync.HISTORY).exists()


def test_fingerprint_tells_values_apart_and_absence_from_empty():
    assert sync.fingerprint(None) == ""
    assert len(sync.fingerprint("")) == 12
    assert sync.fingerprint("a") != sync.fingerprint("b")
    assert sync.fingerprint(VALUE) == sync.fingerprint(VALUE)


def test_a_history_that_cannot_be_written_is_said(tmp_path):
    (tmp_path / ".devkit").write_text("a file where the folder goes", encoding="utf-8")
    [line] = sync.record_history("pull", [{"key": "K"}], tmp_path)
    assert line.startswith("secrets: history not written to ")
    assert sync.record_history("pull", [], tmp_path) == []


def test_pull_gives_a_checkout_with_no_env_one(ws):
    """d2-trader on desktop-b9fc8vp, 2026-12-14."""
    lines = sync.pull(ws / "devkit", lambda a, t: store_answer({"d2-trader": {"K": "v"}}), KNOWN)
    assert (ws / "d2-trader" / ".env").read_text(encoding="utf-8") == f"{sync.MARKER}\nK=v\n"
    assert lines == ["secrets: d2-trader: created .env with K"]


EXAMPLE = (
    "# the template\n"
    "DB_HOST_PORT=5442\n"
    "DATABASE_URL=postgresql://app:example_pw@127.0.0.1:5442/app\n"  # pragma: allowlist secret
    "POSTGRES_USER=app\n"
    "POSTGRES_PASSWORD=example_pw   # local only\n"  # pragma: allowlist secret
    "API_KEY=change-me\n"
)


def example(ws) -> None:
    (ws / "d2-trader" / ".env.example").write_text(EXAMPLE, encoding="utf-8")


def test_a_created_env_holds_the_examples_settings_too(ws):
    """d2-trader on desktop-900mt6f: a `.env` of secrets alone was copied into every new
    tree in place of `.env.example`, so none had a DATABASE_URL (2026-12-25)."""
    example(ws)
    lines = sync.apply(ws, {"d2-trader": {"API_KEY": VALUE, "EXTRA_TOKEN": "t"}})
    made = (ws / "d2-trader" / ".env").read_text(encoding="utf-8")
    assert made == EXAMPLE.replace("change-me", VALUE) + f"{sync.MARKER}\nEXTRA_TOKEN=t\n"
    assert lines == [
        "secrets: d2-trader: created .env with API_KEY, EXTRA_TOKEN",
        "secrets: d2-trader: filled in from .env.example: DB_HOST_PORT, DATABASE_URL, "
        "POSTGRES_USER, POSTGRES_PASSWORD",
    ]


SHARED_LOGIN = {"POSTGRES_USER": "app", "POSTGRES_PASSWORD": "p@ss"}  # pragma: allowlist secret


@pytest.mark.parametrize("before", ["", "by an earlier pull"])
@pytest.mark.parametrize("says", [sync.database_login.ACCEPTED, sync.database_login.ABSENT])
def test_a_filled_in_env_never_takes_another_pcs_database_password(ws, monkeypatch, before, says):
    """5613adfb: ibkr_trader's database on desktop-900mt6f was created from the example, and
    the store's password, another PC's, was written over it and into `DATABASE_URL`."""
    example(ws)
    asked = database(monkeypatch, says)
    env = ws / "d2-trader" / ".env"
    shared = {"API_KEY": VALUE, **SHARED_LOGIN}
    if before:
        env.write_text(sync.merge("", shared)[0], encoding="utf-8")
    history: list = []
    lines = sync.apply(ws, {"d2-trader": shared}, history=history)
    assert env.read_text(encoding="utf-8") == EXAMPLE.replace("change-me", VALUE)
    assert asked == [("d2-trader", "app", "example_pw")]
    assert "POSTGRES_PASSWORD" in lines[-1] and "filled in from .env.example" in lines[-1]
    assert [entry["key"] for entry in history] == ([] if before else ["API_KEY"])
    assert sync.apply(ws, {"d2-trader": shared}) == [] and len(asked) == 1


def test_a_database_that_cannot_be_asked_leaves_the_filling_in_for_the_next_pass(ws, monkeypatch):
    example(ws)
    env = ws / "d2-trader" / ".env"
    database(monkeypatch, sync.database_login.UNKNOWN)
    sync.apply(ws, {"d2-trader": SHARED_LOGIN})
    assert sync.wants_example(env.read_text(encoding="utf-8"))
    database(monkeypatch, sync.database_login.ACCEPTED)
    sync.apply(ws, {"d2-trader": SHARED_LOGIN})
    assert env.read_text(encoding="utf-8") == EXAMPLE


def test_own_login_asks_nothing_where_the_logins_agree(ws, monkeypatch):
    asked = database(monkeypatch, sync.database_login.REFUSED)
    held = {"POSTGRES_PASSWORD": "example_pw", "K": "v"}  # pragma: allowlist secret
    assert sync.own_login("p", EXAMPLE, held) == held and asked == []
    assert sync.own_login("p", EXAMPLE, SHARED_LOGIN) == SHARED_LOGIN and len(asked) == 1


def test_a_written_env_that_lacks_a_database_password_is_not_lent_one(ws):
    """Its database was created from the default the example names."""
    checkout, shared = ws / "d2-trader", {"API_KEY": "k", **SHARED_LOGIN}
    assert sync.lendable(checkout, "PORT=1\n", shared) == shared, "no example names a default"
    example(ws)
    assert sync.lendable(checkout, "PORT=1\n", shared) == {"API_KEY": "k"}
    assert sync.lendable(checkout, "POSTGRES_USER=me\n", shared).keys() == {
        "API_KEY",
        "POSTGRES_USER",
    }
    assert sync.lendable(checkout, "", shared) == shared


def test_an_env_an_earlier_pull_made_of_secrets_alone_is_filled_in_once(ws, monkeypatch):
    """The repair every PC's next pass makes: the file's own database password stays where
    the example's is refused, and the URL logs in with it; nothing shared changed, so there
    is no history."""
    example(ws)
    database(monkeypatch, sync.database_login.REFUSED)
    env = ws / "d2-trader" / ".env"
    own = "POSTGRES_USER=app\nPOSTGRES_PASSWORD=p@ss\nAPI_KEY=k\n"  # pragma: allowlist secret
    env.write_text(f"{sync.MARKER}\n{own}", encoding="utf-8")
    shared = {"d2-trader": {"API_KEY": "k", "POSTGRES_PASSWORD": "other"}}
    history: list = []
    assert sync.apply(ws, shared, write=False)[0].startswith("secrets: d2-trader: would fill in")
    lines = sync.apply(ws, shared, history=history)
    assert lines == ["secrets: d2-trader: filled in from .env.example: DB_HOST_PORT, DATABASE_URL"]
    got = sync.parse(env.read_text(encoding="utf-8"))
    login = got["DATABASE_URL"].removeprefix("postgresql://").partition("@")
    assert login == ("app:p%40ss", "@", "127.0.0.1:5442/app")
    assert (got["POSTGRES_PASSWORD"], got["API_KEY"]) == ("p@ss", "k")
    assert history == [] and sync.apply(ws, shared) == []


@pytest.mark.parametrize(
    "text",
    ["PORT=1\n", f"PORT=1\n{sync.MARKER}\nAPI_KEY=k\n", f"{sync.MARKER}\nAPI_KEY=k\n# mine\n"],
)
def test_an_env_somebody_wrote_in_is_never_filled_in(ws, text):
    example(ws)
    env = ws / "d2-trader" / ".env"
    env.write_text(text, encoding="utf-8")
    sync.apply(ws, {"d2-trader": {"API_KEY": "k"}})
    assert "DATABASE_URL" not in env.read_text(encoding="utf-8")


def test_an_example_that_cannot_be_read_still_leaves_the_shared_keys(ws):
    (ws / "d2-trader" / ".env.example").write_bytes(b"K=\xff\n")
    assert sync.apply(ws, {"d2-trader": {"K": "v"}}) == ["secrets: d2-trader: created .env with K"]


def test_envs_leaves_out_a_placeholder_of_the_example_but_not_a_database_credential(ws):
    """`seed` takes the newest file's value, and a filled-in `.env` is the newest."""
    example(ws)
    (ws / "d2-trader" / ".env").write_text(EXAMPLE, encoding="utf-8")
    assert set(sync.envs(ws)["d2-trader"]["keys"]) == {"POSTGRES_USER", "POSTGRES_PASSWORD"}


@pytest.mark.parametrize(
    ("value", "bare"),
    [
        ("a", "a"),
        ("a   # note", "a"),
        ("# note", ""),
        ("'a # b'", "a # b"),
        ('"a"', "a"),
        ("a#b", "a#b"),
    ],
)
def test_bare_reads_a_value_as_dotenv_does(value, bare):
    assert sync.bare(value) == bare


def test_only_a_missing_env_or_one_of_shared_keys_alone_wants_its_example():
    assert sync.wants_example("") and sync.wants_example(f"{sync.MARKER}\r\nK=v\r\n\r\n")
    assert not sync.wants_example("K=v\n")
    assert not sync.wants_example(f"{sync.MARKER}\nK=v\n# mine\n")


def test_fill_keeps_the_examples_login_where_nothing_replaces_it():
    assert sync.fill(EXAMPLE, {"API_KEY": "k"}) == EXAMPLE.replace("change-me", "k")
    assert sync.fill("", {"API_KEY": "k"}) == f"{sync.MARKER}\nAPI_KEY=k\n"


def test_complete_leaves_an_env_that_lacks_nothing_of_its_example(ws):
    checkout = ws / "d2-trader"
    text = f"{sync.MARKER}\nA=1\n"
    assert sync.read_example(checkout) == ""
    assert sync.complete(checkout, text, text) == (text, [])
    (checkout / ".env.example").write_text("A=0\n", encoding="utf-8")
    assert sync.read_example(checkout) == "A=0\n"
    assert sync.complete(checkout, text, text) == (text, [])


def test_report_and_changes_name_keys_only():
    assert sync.report("p", "set", [], []) == []
    assert sync.report("p", "would set", ["K"], ["A"]) == [
        "secrets: p: would set K",
        "secrets: p: would fill in from .env.example: A",
    ]
    [entry] = sync.changes("p", "K=old\n", {"K": VALUE, "L": "x"}, ["K"])
    assert entry["before"] == sync.fingerprint("old") and entry["after"] == sync.fingerprint(VALUE)


def test_a_second_pull_says_everything_matches(ws):
    def answer(argv, timeout):
        return store_answer({"d2-trader": {"K": "v"}})

    sync.pull(ws / "devkit", answer, KNOWN)
    assert sync.pull(ws / "devkit", answer, KNOWN) == [
        "secrets: every .env here matches the store on pc-b"
    ]


def test_status_reports_without_writing(ws):
    env = ws / "d2-trader" / ".env"
    env.write_text("K=old\n", encoding="utf-8")
    lines = sync.pull(
        ws / "devkit", lambda a, t: store_answer({"d2-trader": {"K": "v"}}), KNOWN, write=False
    )
    assert lines == ["secrets: d2-trader: would set K"]
    assert env.read_text(encoding="utf-8") == "K=old\n"


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ((255, "ssh: connect timed out"), "pc-b not read (exit 255)"),
        ((2, "python: can't open file 'secrets_sync.py'"), "its checkout predates it"),
        ((0, "not json"), "pc-b refused"),
    ],
)
def test_a_store_that_cannot_be_read_leaves_every_env_alone(ws, said, why):
    env = ws / "d2-trader" / ".env"
    env.write_text("K=mine\n", encoding="utf-8")
    [line] = sync.pull(ws / "devkit", lambda a, t: said, KNOWN)
    assert why in line and "every shared key left as it was" in line
    assert env.read_text(encoding="utf-8") == "K=mine\n"


def test_an_env_of_secrets_alone_is_filled_in_with_the_secrets_host_offline(ws):
    """The host timed out on the day this was found, and new trees could not wait for it."""
    example(ws)
    env = ws / "d2-trader" / ".env"
    env.write_text(f"{sync.MARKER}\nAPI_KEY=k\n", encoding="utf-8")
    _, line = sync.pull(ws / "devkit", lambda a, t: (255, ""), KNOWN)
    assert line.startswith("secrets: d2-trader: filled in from .env.example: DB_HOST_PORT")
    assert sync.parse(env.read_text(encoding="utf-8"))["API_KEY"] == "k"


def test_the_secrets_host_reads_its_own_store_without_ssh(ws, monkeypatch, tmp_path):
    registry(monkeypatch, "pc-a")
    folder = tmp_path / "home" / sync.STORE
    folder.mkdir(parents=True)
    (folder / "d2-trader.env").write_text("K=v\n", encoding="utf-8")

    def no_ssh(argv, timeout):
        raise AssertionError("the host itself is never asked over ssh")

    assert sync.pull(ws / "devkit", no_ssh, KNOWN) == ["secrets: d2-trader: created .env with K"]


def test_with_no_secrets_host_nothing_is_shared(ws, monkeypatch):
    monkeypatch.setattr(sync.project_registry, "setting", lambda key, default, **kw: default)
    assert sync.pull(ws / "devkit", lambda a, t: (0, "{}"), KNOWN) == []
    assert sync.secrets_host(ws / "devkit") == ""


# --- seeding the store ----------------------------------------------------------------------


def test_envs_reads_secret_named_keys_of_checkouts_only(ws):
    (ws / "d2-trader" / ".env").write_text("APP_HOST_PORT=1\nAPI_KEY=k\n", encoding="utf-8")
    (ws / "loose").mkdir()
    (ws / "loose" / ".env").write_text("API_KEY=x\n", encoding="utf-8")
    found = sync.envs(ws)
    assert set(found) == {"d2-trader"}
    assert found["d2-trader"]["keys"] == {"API_KEY": "k"}
    assert isinstance(found["d2-trader"]["mtime"], float)


def test_proposals_take_the_newest_value_and_never_a_key_the_store_holds():
    older = {"API_KEY": "old", "TOKEN": "t", "HELD": "x"}  # pragma: allowlist secret - made up
    answers = {
        "pc-a": {"p": {"mtime": 1.0, "keys": older}},
        "pc-b": {"p": {"mtime": 2.0, "keys": {"API_KEY": VALUE}}},
        "pc-c": "garbage",
    }
    added, lines = sync.proposals(answers, {"p": {"HELD": "kept"}}, {})
    assert added == {"p": {"API_KEY": VALUE, "TOKEN": "t"}}
    assert lines == ["secrets: p API_KEY differs on pc-a, pc-b: took pc-b's, the newest .env"]
    assert VALUE not in lines[0]


def test_a_database_password_the_pcs_disagree_on_stays_per_pc():
    """Each PC's database accepts only the password it was created with."""
    answers = {
        "pc-a": {"p": {"mtime": 1.0, "keys": {"POSTGRES_PASSWORD": "a", "POSTGRES_USER": "u"}}},
        "pc-b": {"p": {"mtime": 2.0, "keys": {"POSTGRES_PASSWORD": "b", "POSTGRES_USER": "u"}}},
    }
    added, [line] = sync.proposals(answers, {}, {})
    assert added == {"p": {"POSTGRES_USER": "u"}}, "agreed on, so shared"
    assert "POSTGRES_PASSWORD differs on pc-a, pc-b: left in each .env" in line


def test_write_store_appends_to_a_project_file(tmp_path):
    folder = tmp_path / sync.STORE
    folder.mkdir(parents=True)
    (folder / "p.env").write_text("OLD=1", encoding="utf-8")
    assert sync.write_store({"p": {"NEW": "2"}, "q": {}}, tmp_path) == [
        "secrets: p: store gained NEW"
    ]
    assert (folder / "p.env").read_text(encoding="utf-8") == "OLD=1\nNEW=2\n"
    assert not (folder / "q.env").exists()


def test_gather_names_a_pc_that_did_not_answer_and_leaves_it_out(ws):
    (ws / "d2-trader" / ".env").write_text("API_KEY=k\n", encoding="utf-8")
    status = {
        "Self": {"HostName": "pc-a", "OS": "windows", "Online": True},
        "Peer": {"1": {"HostName": "pc-b", "OS": "windows", "Online": True}},
    }

    def run(argv, timeout):
        return (0, json.dumps(status)) if argv[0] == "tailscale" else (255, "timed out")

    answers, lines = sync.gather(ws / "devkit", run, KNOWN)
    assert set(answers) == {"pc-a"}
    assert answers["pc-a"]["d2-trader"]["keys"] == {"API_KEY": "k"}
    assert lines == ["secrets: pc-b not read (exit 255), its .env files left out"]


def test_seed_runs_on_the_secrets_host_only(ws):
    code, [line] = sync.seed(ws / "devkit", lambda a, t: (1, ""), KNOWN)
    assert code == 1 and "secrets host only" in line and "pc-b" in line


def test_seed_on_the_host_gathers_every_pc_into_its_store(ws, monkeypatch, tmp_path):
    registry(monkeypatch, "pc-a")
    (ws / "d2-trader" / ".env").write_text("API_KEY=here\nAPP_HOST_PORT=1\n", encoding="utf-8")
    status = {
        "Self": {"HostName": "pc-a", "OS": "windows", "Online": True},
        "Peer": {
            "1": {"HostName": "pc-b", "OS": "windows", "Online": True},
            "2": {"HostName": "pc-c", "OS": "windows", "Online": False},
        },
    }
    far = {"d2-trader": {"mtime": 0.0, "keys": {"TOKEN": "t"}}}

    def run(argv, timeout):
        if argv[0] == "tailscale":
            return 0, json.dumps(status)
        assert argv[-1] == "envs"
        return 0, json.dumps(far)

    code, lines = sync.seed(ws / "devkit", run, KNOWN)
    assert code == 0
    assert "secrets: pc-c is offline, its .env files not read" in lines
    assert "secrets: d2-trader: store gained API_KEY, TOKEN" in lines
    assert "secrets: seed read the .env files of pc-a, pc-b" in lines
    stored = (tmp_path / "home" / sync.STORE / "d2-trader.env").read_text(encoding="utf-8")
    assert stored == "API_KEY=here\nTOKEN=t\n"
    kept = history(tmp_path)
    assert [(e["verb"], e["key"], e["read"]) for e in kept] == [
        ("seed", "API_KEY", ["pc-a", "pc-b"]),
        ("seed", "TOKEN", ["pc-a", "pc-b"]),
    ]
    assert kept[1]["after"] == sync.fingerprint("t") and kept[1]["before"] == ""


# --- keys the project rewrites itself -------------------------------------------------------


def test_pull_leaves_a_rotating_key_alone_though_the_store_holds_it(ws, monkeypatch):
    """ibkr_trader's QUESTRADE_TOKEN is spent by each login, which saves the next one in
    this PC's `.env`; the store's copy put a spent token back (2026-12-22, d3161833)."""
    registry(monkeypatch, "PC-B", {"d2-trader": ["SPENT_TOKEN"]})
    env = ws / "d2-trader" / ".env"
    env.write_text("SPENT_TOKEN=rotated\nAPI_KEY=old\n", encoding="utf-8")
    keys = {"SPENT_TOKEN": "stale", "API_KEY": "new"}  # pragma: allowlist secret - made up
    shared = {"d2-trader": keys}
    lines = sync.pull(ws / "devkit", lambda a, t: store_answer(shared), KNOWN)
    assert env.read_text(encoding="utf-8") == "SPENT_TOKEN=rotated\nAPI_KEY=new\n"
    assert lines == ["secrets: d2-trader: set API_KEY"]


def test_pull_never_hands_a_rotating_key_to_a_pc_that_lacks_it(ws, monkeypatch):
    """A second PC logging in with the same token would spend the first one's."""
    registry(monkeypatch, "PC-B", {"d2-trader": ["SPENT_TOKEN"]})
    shared = {"d2-trader": {"SPENT_TOKEN": "stale"}}
    sync.pull(ws / "devkit", lambda a, t: store_answer(shared), KNOWN)
    assert not (ws / "d2-trader" / ".env").exists()


def test_a_rotating_key_is_held_back_in_its_own_project_only():
    shared = {"p": {"TOKEN": "a", "KEY": "k"}, "q": {"TOKEN": "b"}}
    held = {"p": frozenset({"TOKEN"})}
    assert sync.without_rotating(shared, held) == {"p": {"KEY": "k"}, "q": {"TOKEN": "b"}}


def test_seed_never_stores_a_rotating_key(ws, monkeypatch, tmp_path):
    registry(monkeypatch, "pc-a", {"d2-trader": ["SPENT_TOKEN"]})
    keys = {"SPENT_TOKEN": "t", "API_KEY": "k"}  # pragma: allowlist secret - made up
    other = {"SPENT_TOKEN": "u"}  # pragma: allowlist secret - made up
    answers = {
        "pc-a": {"d2-trader": {"mtime": 1.0, "keys": keys}},
        "pc-b": {"d2-trader": {"mtime": 2.0, "keys": other}},
    }
    monkeypatch.setattr(sync, "gather", lambda root, run, facts: (answers, []))
    code, lines = sync.seed(ws / "devkit", lambda a, t: (1, ""), KNOWN)
    assert code == 0 and "secrets: d2-trader: store gained API_KEY" in lines
    assert not [line for line in lines if "SPENT_TOKEN" in line], "nothing was taken"
    assert sync.read_store(tmp_path / "home") == {"d2-trader": {"API_KEY": "k"}}


@pytest.mark.parametrize("bad", ["TOKEN", {"p": "TOKEN"}, {"p": [3]}])
def test_a_rotating_setting_of_the_wrong_shape_stops_the_pull(ws, monkeypatch, bad):
    """Read as empty, it would overwrite the very token it was written to protect."""
    registry(monkeypatch, "PC-B", bad)
    with pytest.raises(ValueError, match=r"devkit\.rotatingSecrets"):
        sync.rotating(ws / "devkit")
    with pytest.raises(ValueError, match=r"devkit\.rotatingSecrets"):
        sync.pull(ws / "devkit", lambda a, t: store_answer({}), KNOWN)


def test_the_committed_registry_keeps_the_questrade_token_per_pc():
    text = (sync.REPO_ROOT / "projects.toml").read_text(encoding="utf-8")
    named = sync.project_registry.parse_shared_settings(text)["devkit.rotatingSecrets"]
    assert "QUESTRADE_TOKEN" in named["ibkr_trader"]


# --- the command line -----------------------------------------------------------------------


def test_export_prints_the_store_as_one_json_line(ws, monkeypatch, capsys):
    monkeypatch.setattr(sync, "read_store", lambda: {"p": {"K": "v"}})
    assert sync.main(["export"]) == 0
    assert sync.answer_of(capsys.readouterr().out) == {"p": {"K": "v"}}


def test_status_with_no_host_says_nothing_is_shared(ws, monkeypatch, capsys):
    monkeypatch.setattr(sync.project_registry, "setting", lambda key, default, **kw: default)
    assert sync.main([]) == 0
    assert "devkit.secretsHost is not set" in capsys.readouterr().out
