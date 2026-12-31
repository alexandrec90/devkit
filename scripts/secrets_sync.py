#!/usr/bin/env python3
"""Each project's shared secrets kept once, on one PC, and merged into every PC's `.env`.

    secrets_sync.py           # what `pull` would change here, by key name
    secrets_sync.py sync      # everything below, in order: what `devkit-secrets` runs on every PC
    secrets_sync.py pull      # merge the shared secrets into this PC's checkouts
    secrets_sync.py seed      # on the secrets host: take secret-named keys from every PC's .env
    secrets_sync.py export    # the store as JSON: what a peer reads over SSH
    secrets_sync.py envs      # this PC's secret-named keys as JSON: what `seed` reads over SSH
    secrets_sync.py edits     # the shared keys changed on this PC, as JSON: what `collect` reads

A `.env` holds two kinds of line: secrets that are the same on every PC (an API key, a
password) and values only one PC can have (a port, `COMPOSE_PROJECT_NAME`). Every PC kept
its own copy of both, so a rotated key was edited four times, and a PC a dashboard moved
to had no `.env` at all (d2-trader on desktop-b9fc8vp, 2026-12-14).

So the secrets live once, as `~/.devkit/secrets/<project>.env` on the PC that
`devkit.secretsHost` in `projects.toml` names, which is on around the clock. Every PC's
`devkit-secrets` job reads that store over SSH (`fleet.remote_for`, the reach `fleet.py`
has) and writes each key into the project's `.env`: a line already there gets the store's
value, a missing one is appended under `MARKER`, and every other line is left alone.

**A key changed in any PC's `.env` reaches the store, so nobody edits the store** (the
owner, 2026-12-28: no manual maintenance). `SYNCED` holds, per PC, the fingerprint of each
shared key when its `.env` and the store last agreed. A value that moved from it was
changed here (`edits`): `pull` leaves it alone, and the secrets host, whose own `sync`
asks every PC first (`collect`), takes it into the store. It takes one only while the
store still holds the value the change was made over (`accept`), so of two changes to one
key the newest `.env`'s wins and the other PC gets it. A blank, or the example's
placeholder, is a wiped file and not a change. A key new on any PC is stored the same way,
by `seed`. A local database's credential is never taken from an edit: it is that PC's own.

A key the project itself rewrites in its `.env` is one the store must never decide:
ibkr_trader's `QUESTRADE_TOKEN` is spent by each login, which saves the next one, and the
store's copy put the spent one back. `devkit.rotatingSecrets` in `projects.toml` names
such keys per project (`rotating`): `seed` does not store them, and `pull` neither sets
nor adds one, even from a store that already holds it.

`seed` fills the store the first time. It reads every PC's `.env` files, keeps the keys
whose name says secret (`is_secret`), and adds each the store lacks, taking the newest
file's value where PCs disagree and naming the key. It never changes a key the store
holds. Nothing here prints a value: every line names keys only.

What a run changed outlives the run in `HISTORY`, `~/.devkit/secrets/history.log`: one
JSON line per key a `pull` set, a `seed` stored or an `edit` changed in the store, with the PC, the time, and a short
fingerprint of the value before and after (`fingerprint`), never the value. The job's own
log is overwritten each cycle, so "which value did that sync overwrite?" (2026-12-18)
had no answer within five minutes; and `seed` names every PC it read, there and in its
lines. The file sits beside the store and the `.env` files it describes, outside every
checkout, so it says nothing a reader of that folder could not read already.

Devkit is public and the store is outside every repo, so nothing here is ever committed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_handoff as handoff
import collectors_config as config
import database_login
import fleet
import project_registry

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = "secrets_sync.py"
SETTING = "devkit.secretsHost"
ROTATING = "devkit.rotatingSecrets"
# Under the home, so outside every checkout: it can never be committed.
STORE = Path(".devkit") / "secrets"
# What each pull and seed changed, appended, never rewritten. Not `*.env`, so never a store.
HISTORY = STORE / "history.log"
# `{project: {key: fingerprint}}` of the keys this PC's `.env` files and the store agreed on
# at its last pull, written by every pull that read the store: its age is the sync's.
SYNCED = STORE / "synced.json"
# What a store file is kept as before an edit replaces it. Not `*.env`, so never a store.
PREVIOUS = ".previous"
# What a peer's answer may be read for; a few kilobytes per project.
TIMEOUT = 60
# The committed template beside a `.env`, holding every setting that is not a secret.
EXAMPLE = ".env.example"
# The comment the keys a `.env` lacked are appended under.
MARKER = "# Shared secrets: kept in step on every PC by devkit's secrets_sync.py; edit them on any."
# What `MARKER` was until 2026-12-28; the `.env` files written then still carry it.
OLD_MARKER = (
    "# Shared secrets: kept on the secrets host by devkit's secrets_sync.py; edit them there."
)

# `KEY=value`, `export KEY=value`, spaces around `=` allowed, as compose and dotenv read it.
LINE = re.compile(r"^(?P<lead>\s*(?:export\s+)?)(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=(?P<value>.*)$")
KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A project's store file is named after its checkout: nothing that could leave the folder.
PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
# The parts of a key's name, split at `_`, that say it holds a secret.
SECRET_WORDS = frozenset(
    {
        "KEY",
        "KEYS",
        "APIKEY",
        "TOKEN",
        "TOKENS",
        "SECRET",
        "SECRETS",
        "PASSWORD",
        "PASSWD",
        "PASS",
        "PWD",
        "CREDENTIAL",
        "CREDENTIALS",
        "AUTH",
        "DSN",
        "WEBHOOK",
        "COOKIE",
        "COOKIES",
        "USER",
        "USERNAME",
        "USERID",
        "LOGIN",
        "ACCOUNT",
    }
)
# A part that ends in one of these is a secret too: `ACCESSKEY`, `BOTTOKEN`.
SECRET_ENDINGS = ("KEY", "TOKEN", "SECRET", "PASSWORD")
# The first part of a local database's credential. A database keeps the password it was
# created with, so where PCs disagree on one, each PC's value is the one its database
# accepts: `seed` leaves it per PC rather than lock every other PC out of its own data.
DATABASE_PARTS = frozenset({"POSTGRES", "PG", "DB", "MYSQL", "MARIADB", "MONGO", "REDIS"})

Runner = Callable[[Sequence[str], int], tuple[int, str]]
Shared = dict[str, dict[str, str]]


def is_secret(key: str) -> bool:
    """Whether a key's name says it is a secret: what `seed` takes into the store."""
    parts = [part for part in key.upper().split("_") if part]
    return any(part in SECRET_WORDS or part.endswith(SECRET_ENDINGS) for part in parts)


def is_database(key: str) -> bool:
    """Whether a key is a local database's credential (`DATABASE_PARTS`)."""
    return key.upper().split("_")[0] in DATABASE_PARTS


def parse(text: str) -> dict[str, str]:
    """`{key: value}` of a `.env`, the value as written (quotes kept) and trimmed; the
    last of a repeated key, as compose reads it."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = LINE.match(line)
        if match:
            found[match["key"]] = match["value"].strip()
    return found


def fingerprint(value: str | None) -> str:
    """The first 12 hex digits of the value's SHA-256: enough to tell two values apart,
    or match one to a `.env`, without saying either. "" for a key that was not there."""
    if value is None:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def record_history(
    verb: str, entries: Sequence[Mapping[str, Any]], home: Path | None = None
) -> list[str]:
    """Append one `HISTORY` line per entry, stamped with the time, this PC and `verb`;
    a line for the log when the file could not be written, else none."""
    if not entries:
        return []
    path = (home or Path.home()) / HISTORY
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    host = handoff.this_host()
    text = "".join(
        json.dumps({"at": stamp, "host": host, "verb": verb, **entry}, sort_keys=True) + "\n"
        for entry in entries
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as out:
            out.write(text)
    except OSError as exc:
        return [f"secrets: history not written to {path}: {exc}"]
    return []


def bare(value: str) -> str:
    """A value as `parse` gives it, less its quotes, or less a trailing comment."""
    quoted = re.match(r"(['\"])(.*?)\1", value)
    return quoted[2] if quoted else re.split(r"(?:^|\s+)#", value, maxsplit=1)[0]


def _marked(text: str) -> bool:
    """Whether a `.env` already has the comment shared keys are appended under."""
    return MARKER in text or OLD_MARKER in text


def wants_example(text: str) -> bool:
    """Whether a `.env` is missing, or only what `apply` made of shared keys alone before
    2026-12-25: `MARKER` first, then nothing but assignments. A file anyone wrote in is
    theirs, and what it lacks may be left out on purpose."""
    lines = [line for line in text.splitlines() if line.strip()]
    return not lines or (
        lines[0] in (MARKER, OLD_MARKER) and all(LINE.match(line) for line in lines[1:])
    )


def fill(example: str, own: Mapping[str, str]) -> str:
    """`example` with every key of `own` at its value, a database credential included.

    A URL that logs in with the example's own database user and password takes the ones
    in `own`, or the two would disagree. Whether `own` may hold one is `own_login`'s."""
    placeholder = parse(example)
    text, _ = merge(example, own, databases=True)
    for key in placeholder:
        user = key.removesuffix("PASSWORD") + "USER"
        if not (key.endswith("PASSWORD") and is_database(key) and user in placeholder):
            continue
        old = f"://{bare(placeholder[user])}:{bare(placeholder[key])}@"
        login = [quote(bare(own.get(k, placeholder[k])), safe="") for k in (user, key)]
        text = text.replace(old, f"://{login[0]}:{login[1]}@")
    return text


def read_example(checkout: Path) -> str:
    """The checkout's `.env.example`; "" where there is none to read."""
    try:
        return (checkout / EXAMPLE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def own_login(project: str, example: str, held: Mapping[str, str]) -> dict[str, str] | None:
    """`held` less each database credential this PC's database would refuse; None when the
    database cannot be asked now.

    `held` is a file of shared keys alone, so its database password is the store's: some
    PC's, not surely this one's. ibkr_trader's here was created from the example, and was
    locked out by it (5613adfb). The example's login is tried, and kept where it works or
    where no database exists yet to refuse it."""
    placeholder = {key: bare(value) for key, value in parse(example).items() if is_database(key)}
    if all(bare(held.get(key, value)) == value for key, value in placeholder.items()):
        return dict(held)
    user, password = (placeholder.get(f"POSTGRES_{part}", "") for part in ("USER", "PASSWORD"))
    said = database_login.ask(project, user, password)
    if said == database_login.UNKNOWN:
        return None
    if said == database_login.REFUSED:
        return dict(held)
    return {key: value for key, value in held.items() if key not in placeholder}


def complete(checkout: Path, text: str, merged: str) -> tuple[str, list[str]]:
    """`merged`, set in the checkout's example where the `.env` it was read from, `text`,
    `wants_example`; and the keys that came from the example. Left as `merged`, for the
    next pass to fill in, while this PC's database cannot say which login is its own."""
    example = read_example(checkout) if wants_example(text) else ""
    held = parse(merged)
    if all(key in held for key in parse(example)):
        return merged, []
    own = own_login(checkout.name, example, held)
    if own is None:
        return merged, []
    return fill(example, own), [key for key in parse(example) if key not in own]


def lendable(checkout: Path, text: str, shared: Mapping[str, str]) -> dict[str, str]:
    """`shared` less each database credential the example sets and a `.env` somebody wrote
    in lacks: that PC's database was created without it, from the same default."""
    if wants_example(text):
        return dict(shared)
    held, placeholder = parse(text), parse(read_example(checkout))
    return {
        key: value
        for key, value in shared.items()
        if key in held or key not in placeholder or not is_database(key)
    }


def report(project: str, verb: str, changed: Sequence[str], filled: Sequence[str]) -> list[str]:
    """The log's lines for one project's `.env`: the shared keys set, the example's added."""
    lines = [f"secrets: {project}: {verb} {', '.join(changed)}"] if changed else []
    if filled:
        said = "would fill in" if verb.startswith("would") else "filled in"
        lines.append(f"secrets: {project}: {said} from {EXAMPLE}: {', '.join(filled)}")
    return lines


def changes(
    project: str, text: str, keys: Mapping[str, str], changed: Sequence[str]
) -> list[dict[str, str]]:
    """The `HISTORY` entries for the shared keys changed in a `.env` that read `text`."""
    before = parse(text)
    return [
        {
            "project": project,
            "key": key,
            "before": fingerprint(before.get(key)),
            "after": fingerprint(keys[key]),
        }
        for key in changed
    ]


def merge(text: str, shared: Mapping[str, str], databases: bool = False) -> tuple[str, list[str]]:
    """`text` with every key of `shared` at its value, and the keys that changed.

    A key's lines take the value in place, keeping their `export` and line ending; a key
    the file lacks is appended under `MARKER`. Every other line is left as it was, and so,
    unless `databases`, is a local database's credential the file already sets
    (`is_database`): that database accepts only the password it was created with."""
    lines = text.splitlines(keepends=True)
    eol = "\r\n" if "\r\n" in text else "\n"
    seen: set[str] = set()
    changed: list[str] = []
    for i, line in enumerate(lines):
        body = line.rstrip("\r\n")
        match = LINE.match(body)
        if not match or match["key"] not in shared:
            continue
        key = match["key"]
        seen.add(key)
        # True only for a database's credential while `databases` is off.
        kept = is_database(key) > databases
        if match["value"].strip() != shared[key] and not kept:
            lines[i] = f"{match['lead']}{key}={shared[key]}{line[len(body) :]}"
            if key not in changed:
                changed.append(key)
    missing = [key for key in shared if key not in seen]
    if missing:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += eol
        if not _marked(text):
            lines.append(MARKER + eol)
        lines.extend(f"{key}={shared[key]}{eol}" for key in missing)
        changed.extend(missing)
    return "".join(lines), changed


def valid(answer: Any) -> Shared | str:
    """The store as a peer sent it, or why it was refused. Every project, key and value is
    checked, because each lands in a file on this PC."""
    if not isinstance(answer, dict):
        return "answered something other than a store"
    shared: Shared = {}
    for project, keys in answer.items():
        if not isinstance(project, str) or not PROJECT.fullmatch(project):
            return f"named a project {project!r}"
        if not isinstance(keys, dict):
            return f"sent {project} as something other than keys"
        for key, value in keys.items():
            if not isinstance(key, str) or not KEY.fullmatch(key):
                return f"named a key {key!r} in {project}"
            if not isinstance(value, str) or "\n" in value or "\r" in value:
                return f"sent {project}'s {key} as something other than one line"
        shared[project] = dict(keys)
    return shared


def read_store(home: Path | None = None) -> Shared:
    """Every project's store file on this PC, `{project: {key: value}}`."""
    folder = (home or Path.home()) / STORE
    shared: Shared = {}
    if not folder.is_dir():
        return shared
    for path in sorted(folder.glob("*.env")):
        if PROJECT.fullmatch(path.stem):
            shared[path.stem] = parse(path.read_text(encoding="utf-8"))
    return shared


def secrets_host(root: Path) -> str:
    """The PC `devkit.secretsHost` names, spelled as `collector_handoff.host_key` spells
    one; "" when it is unset."""
    named = project_registry.setting(SETTING, "", repo_root=config.home(root))
    return handoff.host_key(named) if isinstance(named, str) else ""


def rotating(root: Path) -> dict[str, frozenset[str]]:
    """The keys each project rewrites in its own `.env` (`ROTATING`). A setting of another
    shape raises: read as empty, it would overwrite the keys it was written to protect."""
    named = project_registry.setting(ROTATING, {}, repo_root=config.home(root))
    if not isinstance(named, dict) or not all(
        isinstance(keys, list) and all(isinstance(key, str) for key in keys)
        for keys in named.values()
    ):
        raise ValueError(f"{ROTATING} in projects.toml must map each project to a list of keys")
    return {project: frozenset(keys) for project, keys in named.items()}


def without_rotating(shared: Shared, held: Mapping[str, frozenset[str]]) -> Shared:
    """`shared` less each project's own `rotating` keys."""
    return {
        project: {k: v for k, v in keys.items() if k not in held.get(project, frozenset())}
        for project, keys in shared.items()
    }


def answer_of(out: str) -> Any:
    """The JSON line a peer printed last; None when there is none."""
    lines = out.strip().splitlines()
    try:
        return json.loads(lines[-1]) if lines else None
    except ValueError:
        return None


def fetch(host: str, root: Path, run: Runner, facts: Any = None) -> Shared | str:
    """The store on `host`, read here when this PC is it; or why it could not be read."""
    if host == handoff.this_host():
        return read_store()
    facts = fleet.known_here(root) if facts is None else facts
    code, out = run(fleet.remote_for(host, root, SCRIPT, "export", facts=facts), TIMEOUT)
    if code != 0:
        why = "its checkout predates it" if "can't open file" in out else f"exit {code}"
        return f"{host} not read ({why})"
    got = valid(answer_of(out))
    return f"{host} refused: it {got}" if isinstance(got, str) else got


def apply(
    workspace: Path,
    shared: Shared,
    write: bool = True,
    history: list[dict[str, str]] | None = None,
) -> list[str]:
    """Merge each project's keys into its checkout's `.env`; the lines saying so, keys by
    name. A project with no checkout on this PC is skipped, and a checkout with no `.env`
    gets its `.env.example` with the shared keys set in it (`fill`): a file of the shared
    keys alone has no `DATABASE_URL`, and every new tree is seeded from this one. A file
    an earlier pull made that way is filled in the same (`wants_example`), with the
    database login this PC's own database accepts (`own_login`). Each shared key
    written is added to `history`, with the fingerprints of its value before and after
    (`record_history`)."""
    lines: list[str] = []
    for project, keys in sorted(shared.items()):
        checkout = workspace / project
        if not (checkout / ".git").exists():
            continue
        env = checkout / ".env"
        try:
            text = env.read_text(encoding="utf-8") if env.exists() else ""
        except (OSError, UnicodeDecodeError) as exc:
            lines.append(f"secrets: {project} not read: {exc}")
            continue
        merged, changed = merge(text, lendable(checkout, text, keys))
        merged, filled = complete(checkout, text, merged)
        # A key the example's own login replaced was not set to the shared value.
        changed = [key for key in changed if key not in filled]
        if not changed and not filled:
            continue
        verb = "would set" if not write else ("set" if text else "created .env with")
        if write:
            try:
                part = checkout / ".env.secrets-part"
                part.write_text(merged, encoding="utf-8", newline="")
                os.replace(part, env)
            except OSError as exc:
                lines.append(f"secrets: {project} not written: {exc}")
                continue
            if history is not None:
                history.extend(changes(project, text, keys, changed))
        lines.extend(report(project, verb, changed, filled))
    return lines


def read_synced(home: Path | None = None) -> dict[str, dict[str, str]]:
    """`SYNCED` on this PC; {} when it is missing or not that shape, which offers no edit."""
    try:
        said = json.loads(((home or Path.home()) / SYNCED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(said, dict) or not all(isinstance(keys, dict) for keys in said.values()):
        return {}
    return said


def here(workspace: Path, project: str) -> dict[str, str]:
    """The keys of a project's `.env` on this PC; {} when there is none to read."""
    try:
        return parse((workspace / project / ".env").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return {}


def edits(workspace: Path, synced: Mapping[str, Mapping[str, str]]) -> dict[str, dict[str, Any]]:
    """`{project: {key: {"value", "base", "mtime"}}}` of the shared keys changed on this PC
    since it last agreed with the store: `base` is the fingerprint they agreed on. A blank
    or the example's placeholder is a file that was reset, so the store puts it back."""
    found: dict[str, dict[str, Any]] = {}
    for project, bases in synced.items():
        keys = here(workspace, project)
        placeholder = parse(read_example(workspace / project))
        for key, base in bases.items():
            value = keys.get(key, "")
            if not bare(value) or value == placeholder.get(key) or fingerprint(value) == base:
                continue
            mtime = (workspace / project / ".env").stat().st_mtime
            found.setdefault(project, {})[key] = {"value": value, "base": base, "mtime": mtime}
    return found


def state(workspace: Path) -> dict[str, Any]:
    """This PC's `edits`, and when it last read the store (0 for never)."""
    path = Path.home() / SYNCED
    at = path.stat().st_mtime if path.exists() else 0.0
    return {"at": at, "edits": edits(workspace, read_synced())}


def waiting(changed: Mapping[str, Mapping[str, Any]], store: Shared) -> dict[str, frozenset[str]]:
    """The `edits` the store has yet to take: it still holds the value each was made over.
    Any other was overtaken by a later change, and the store's value replaces it."""
    return {
        project: frozenset(
            key
            for key, edit in keys.items()
            if fingerprint(store.get(project, {}).get(key)) == edit["base"]
        )
        for project, keys in changed.items()
    }


def record_synced(
    workspace: Path, store: Shared, held: Mapping[str, frozenset[str]], home: Path | None = None
) -> list[str]:
    """Write `SYNCED`: every shared key whose `.env` holds the store's value now, and the
    old fingerprint of each one `held` back. A database's credential is never in it."""
    before = read_synced(home)
    now: dict[str, dict[str, str]] = {}
    for project, shared in store.items():
        keys, waits = here(workspace, project), held.get(project, frozenset())
        kept = {key: before[project][key] for key in waits}
        agreed = {
            key: fingerprint(value)
            for key, value in shared.items()
            if keys.get(key) == value and not is_database(key)
        }
        now[project] = {**agreed, **kept}
    path = (home or Path.home()) / SYNCED
    part = path.with_name(path.name + ".part")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        part.write_text(json.dumps(now, sort_keys=True), encoding="utf-8")
        os.replace(part, path)
    except OSError as exc:
        return [f"secrets: {path} not written: {exc}"]
    return []


def pull(root: Path, run: Runner = fleet.spawn, facts: Any = None, write: bool = True) -> list[str]:
    """The store merged into this PC's checkouts (`apply`); the lines for the log. A key
    changed here that the store has yet to take is left alone (`waiting`). With no store to
    read, a `.env` of shared keys alone is still filled in from its example."""
    host = secrets_host(root)
    if not host:
        return []
    held = rotating(root)
    workspace = config.home(root).parent
    got = fetch(host, root, run, facts)
    if isinstance(got, str):
        nothing: Shared = {env.parent.name: {} for env in workspace.glob("*/.env")}
        said = f"secrets: store {got}, every shared key left as it was"
        return [said, *apply(workspace, nothing, write)]
    history: list[dict[str, str]] = []
    store = without_rotating(got, held)
    mine = waiting(edits(workspace, read_synced()), store)
    lines = apply(workspace, without_rotating(store, mine), write, history)
    lines += [
        f"secrets: {project}: {', '.join(sorted(keys))} changed here, waiting for {host} to take it"
        for project, keys in sorted(mine.items())
        if keys
    ]
    lines += record_history("pull", [{**entry, "store": host} for entry in history])
    if write:
        lines += record_synced(workspace, store, mine)
    return lines or [f"secrets: every .env here matches the store on {host}"]


def envs(workspace: Path) -> dict[str, dict[str, Any]]:
    """`{project: {"mtime": float, "keys": {key: value}}}` of this PC's secret-named keys:
    what `seed` reads from each PC. A value that is still the one in `.env.example` is a
    placeholder, not a secret, unless it is a local database's credential. A blank one is
    not a value: stored, it would blank the key on every PC that has it."""
    found: dict[str, dict[str, Any]] = {}
    for env in sorted(workspace.glob("*/.env")):
        project = env.parent.name
        if not PROJECT.fullmatch(project) or not (env.parent / ".git").exists():
            continue
        try:
            keys = parse(env.read_text(encoding="utf-8"))
            mtime = env.stat().st_mtime
        except (OSError, UnicodeDecodeError):
            continue
        placeholder = parse(read_example(env.parent))
        secret = {
            k: v
            for k, v in keys.items()
            if is_secret(k) and bare(v) and (is_database(k) or v != placeholder.get(k))
        }
        if secret:
            found[project] = {"mtime": mtime, "keys": secret}
    return found


def gather(
    root: Path, run: Runner = fleet.spawn, facts: Any = None, verb: str = "envs"
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Every reachable PC's `envs`, or `state` for the verb `edits`, by host; and a line per
    PC that did not answer."""
    this = handoff.this_host()
    facts = fleet.known_here(root) if facts is None else facts
    online, offline, _said = fleet.workstations(root, run, facts)
    workspace = config.home(root).parent
    answers = {this: envs(workspace) if verb == "envs" else state(workspace)}
    lines = [f"secrets: {host} is offline, its .env files not read" for host in offline]
    for host in online:
        if host == this:
            continue
        code, out = run(fleet.remote_for(host, root, SCRIPT, verb, facts=facts), TIMEOUT)
        answer = answer_of(out) if code == 0 else None
        if not isinstance(answer, dict):
            lines.append(f"secrets: {host} not read (exit {code}), its .env files left out")
            continue
        answers[host] = answer
    return answers, lines


def proposals(
    answers: Mapping[str, Any], store: Shared, held: Mapping[str, frozenset[str]]
) -> tuple[Shared, list[str]]:
    """The keys to add to each project's store, and a line per key the PCs disagree on.

    A key the store holds is never proposed, nor one of `held` (`rotating`). Where PCs
    disagree, the value in the newest `.env` wins, except a local database's credential
    (`DATABASE_PARTS`), which stays per PC."""
    candidates: dict[str, dict[str, list[tuple[float, str, str]]]] = {}
    for host, projects in answers.items():
        if not isinstance(projects, dict):
            continue
        for project, entry in projects.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("keys"), dict):
                continue
            mtime = entry.get("mtime")
            stamp = float(mtime) if isinstance(mtime, (int, float)) else 0.0
            settled = held.get(project, frozenset()).union(store.get(project, {}))
            for key, value in entry["keys"].items():
                if key in settled:
                    continue
                candidates.setdefault(project, {}).setdefault(key, []).append((stamp, host, value))
    added: Shared = {}
    lines: list[str] = []
    for project, keys in sorted(candidates.items()):
        for key, seen in sorted(keys.items()):
            seen.sort(reverse=True)
            hosts = ", ".join(sorted(host for _, host, _ in seen))
            if len({value for _, _, value in seen}) == 1:
                added.setdefault(project, {})[key] = seen[0][2]
            elif is_database(key):
                lines.append(
                    f"secrets: {project} {key} differs on {hosts}: left in each .env, since "
                    "each PC's database keeps the password it was created with"
                )
            else:
                added.setdefault(project, {})[key] = seen[0][2]
                lines.append(
                    f"secrets: {project} {key} differs on {hosts}: took {seen[0][1]}'s, the newest .env"
                )
    return added, lines


def write_store(added: Shared, home: Path | None = None) -> list[str]:
    """Append each project's new keys to its store file, made if missing."""
    folder = (home or Path.home()) / STORE
    folder.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for project, keys in sorted(added.items()):
        if not PROJECT.fullmatch(project) or not keys:
            continue
        path = folder / f"{project}.env"
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if text and not text.endswith("\n"):
            text += "\n"
        text += "".join(
            f"{key}={value}\n"
            for key, value in keys.items()
            if KEY.fullmatch(key) and "\n" not in value
        )
        path.write_text(text, encoding="utf-8")
        lines.append(f"secrets: {project}: store gained {', '.join(keys)}")
    return lines


def seed(root: Path, run: Runner = fleet.spawn, facts: Any = None) -> tuple[int, list[str]]:
    """Fill the store on this PC from every PC's `.env` (`proposals`). Refused anywhere but
    the secrets host, which is the only PC whose store is read."""
    host = secrets_host(root)
    if host != handoff.this_host():
        named = host or "nothing: set it in projects.toml"
        return 1, [f"secrets: seed runs on the secrets host only, and {SETTING} names {named}"]
    held = rotating(root)
    answers, lines = gather(root, run, facts)
    read = sorted(answers)
    lines.append(f"secrets: seed read the .env files of {', '.join(read)}")
    added, disagreed = proposals(answers, read_store(), held)
    lines += disagreed
    lines += write_store(added) or ["secrets: the store already holds every secret-named key"]
    entries = [
        {"project": project, "key": key, "before": "", "after": fingerprint(value), "read": read}
        for project, keys in sorted(added.items())
        for key, value in keys.items()
    ]
    lines += record_history("seed", entries)
    return 0, lines


def offered(answers: Mapping[str, Any]) -> list[tuple[float, str, str, str, str, str]]:
    """Every PC's `edits` as `(mtime, host, project, key, value, base)`, the newest `.env`
    first. What is not that shape is left out: each lands in the store (`valid`)."""
    found: list[tuple[float, str, str, str, str, str]] = []
    for host, answer in answers.items():
        projects = answer.get("edits") if isinstance(answer, dict) else None
        for project, keys in projects.items() if isinstance(projects, dict) else ():
            for key, edit in keys.items() if isinstance(keys, dict) else ():
                if not isinstance(edit, dict) or not isinstance(edit.get("base"), str):
                    continue
                value, mtime = edit.get("value"), edit.get("mtime")
                if not isinstance(value, str) or isinstance(valid({project: {key: value}}), str):
                    continue
                stamp = float(mtime) if isinstance(mtime, (int, float)) else 0.0
                found.append((stamp, host, project, key, value, edit["base"]))
    return sorted(found, reverse=True)


def accept(
    answers: Mapping[str, Any], store: Shared, held: Mapping[str, frozenset[str]]
) -> tuple[Shared, list[dict[str, str]], list[str]]:
    """The store's keys to change for the PCs' `edits`, their `HISTORY` entries and the
    log's lines. One is taken only over the value the store still holds, and never for a key
    the store lacks, a `rotating` one or a database's credential."""
    changed: Shared = {}
    entries: list[dict[str, str]] = []
    lines: list[str] = []
    for _, host, project, key, value, base in offered(answers):
        current = store.get(project, {}).get(key)
        if current is None or is_database(key) or key in held.get(project, frozenset()):
            continue
        if key in changed.get(project, {}) or fingerprint(current) != base:
            continue
        changed.setdefault(project, {})[key] = value
        entries.append(
            {
                "project": project,
                "key": key,
                "from": host,
                "before": base,
                "after": fingerprint(value),
            }
        )
        lines.append(f"secrets: {project}: store took {key} as changed on {host}")
    return changed, entries, lines


def change_store(changed: Shared, home: Path | None = None) -> None:
    """Set keys each project's store file already holds, keeping the file as it was beside
    it (`PREVIOUS`): the history holds fingerprints, which bring no value back."""
    for project, keys in changed.items():
        path = (home or Path.home()) / STORE / f"{project}.env"
        text = path.read_text(encoding="utf-8")
        path.with_name(path.name + PREVIOUS).write_text(text, encoding="utf-8")
        part = path.with_name(path.name + ".part")
        part.write_text(merge(text, keys)[0], encoding="utf-8")
        os.replace(part, path)


def collect(root: Path, run: Runner = fleet.spawn, facts: Any = None) -> list[str]:
    """On the secrets host: every PC's `edits` taken into the store (`accept`)."""
    answers, _ = gather(root, run, facts, "edits")
    changed, entries, lines = accept(answers, read_store(), rotating(root))
    change_store(changed)
    return lines + record_history("edit", entries)


def sync(root: Path, run: Runner = fleet.spawn, facts: Any = None) -> list[str]:
    """What `devkit-secrets` does on each PC. The secrets host first takes what every PC
    changed (`collect`) and what the store lacks (`seed`); then every PC pulls."""
    lines: list[str] = []
    if secrets_host(root) == handoff.this_host():
        lines += collect(root, run, facts) + seed(root, run, facts)[1]
    return lines + pull(root, run, facts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "verb",
        nargs="?",
        default="status",
        choices=("status", "sync", "pull", "seed", "export", "envs", "edits"),
    )
    args = parser.parse_args(argv)
    if args.verb == "export":
        print(json.dumps(read_store()))
        return 0
    if args.verb == "envs":
        print(json.dumps(envs(config.home(REPO_ROOT).parent)))
        return 0
    if args.verb == "edits":
        print(json.dumps(state(config.home(REPO_ROOT).parent)))
        return 0
    if args.verb == "seed":
        code, lines = seed(REPO_ROOT)
    elif args.verb == "sync":
        code, lines = 0, sync(REPO_ROOT)
    else:
        code = 0
        lines = pull(REPO_ROOT, write=args.verb == "pull")
        if not secrets_host(REPO_ROOT):
            lines = [f"secrets: {SETTING} is not set in projects.toml, so nothing is shared"]
    for line in lines:
        print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
