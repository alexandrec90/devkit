"""Measure for checks/secrets-in-step.toml: does every PC hold the same shared keys, with
nobody copying one?

Run on the secrets host, it asks each PC that is on, over SSH, for its secret-named keys and
for when it last synced, and prints five `name = value` lines, never a key's value:

- `pcs_read`: the PCs that answered, this one included;
- `pcs_unread`: the PCs on but not answering, asked twice, since one ssh does time out;
- `pcs_late`: the PCs whose last sync is older than `LATE`, or that never synced;
- `keys_apart`: shared keys whose value on a PC is not the store's. A local database's
  credential and a `rotating` key are each PC's own, and a `.env` or a store file changed
  within `LATE` is one the next sync is still to carry;
- `logins_missing`: ibkr_trader's two IBKR logins, name and password, absent from the store:
  the names were, so each PC's was typed in by hand (2026-12-28).

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import secrets_sync  # noqa: E402 - in scripts/, put on the path just above

# Six runs of the job: a PC just woken, or a key just changed, has had its turn by then.
LATE = 3600
LOGINS = ("TWS_USERID", "TWS_PASSWORD", "TWS_USERID_PAPER", "TWS_PASSWORD_PAPER")


def ask(verb: str) -> tuple[dict[str, Any], int]:
    """Each PC's answer to `verb`, and how many that are on gave none in two tries."""
    answers: dict[str, Any] = {}
    unread: list[str] = []
    for _ in range(2):
        got, lines = secrets_sync.gather(ROOT, verb=verb)
        answers = {**answers, **got}
        unread = [line for line in lines if " not read (" in line]
        if not unread:
            break
    missed = [line for line in unread if line.split()[1] not in answers]
    return answers, len(missed)


def apart(
    answers: Mapping[str, Any],
    store: Mapping[str, Mapping[str, str]],
    rotating: Mapping[str, frozenset[str]],
    settled: Mapping[str, float],
    now: float,
) -> int:
    """How many shared keys differ from the store on some PC, `settled` being when each
    project's store file last changed."""
    count = 0
    for projects in answers.values():
        for project, entry in projects.items():
            if now - max(entry["mtime"], settled.get(project, 0.0)) < LATE:
                continue
            count += sum(
                value != store[project][key]
                for key, value in entry["keys"].items()
                if key in store.get(project, {})
                and key not in rotating.get(project, frozenset())
                and not secrets_sync.is_database(key)
            )
    return count


def measured(now: float) -> dict[str, int]:
    envs, unread = ask("envs")
    states, unsaid = ask("edits")
    store = secrets_sync.read_store()
    folder = Path.home() / secrets_sync.STORE
    settled = {project: (folder / f"{project}.env").stat().st_mtime for project in store}
    logins = store.get("ibkr_trader", {})
    return {
        "pcs_read": len(envs),
        "pcs_unread": max(unread, unsaid),
        "pcs_late": sum(now - said["at"] > LATE for said in states.values()),
        "keys_apart": apart(envs, store, secrets_sync.rotating(ROOT), settled, now),
        "logins_missing": sum(not secrets_sync.bare(logins.get(key, "")) for key in LOGINS),
    }


def main() -> int:
    for name, value in measured(time.time()).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
