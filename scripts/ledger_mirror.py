#!/usr/bin/env python3
"""Each online peer's own harness-ledger shard, copied to this PC over SSH.

    ledger_mirror.py shard    # this PC's own shard, as JSON: what a peer reads over SSH
    ledger_mirror.py pull     # every online peer's, into logs/peers/ (the after-merge pass)

Each machine files to its own shard, and without a shared folder (`ledger-pool.py`) no
other PC read it. A PC with `devkit.fixPass` off, or whose Claude Code login is refused,
works nothing on its own ledger, so its rows waited for a fixer no PC would ever send,
and its person's steps reached nobody: on 2026-12-11 alex-pc held 7a4bf8a5 and
desktop-b9fc8vp 76 rows, one of them "run `claude auth login` on this machine" on a PC
nobody sits at.

So every PC's after-merge pass copies each online peer's shard into `logs/peers/`
(`harness_triage.PEERS_DIR`), with whether that peer drains its own ledger. The reading
half is `harness_triage.peer_items`: every peer's verdicts count everywhere, so a group
one PC retires is retired on all; and the rows of a peer that drains nothing are this
PC's to send at and to show the person. Nothing is ever written to a peer, and this PC's
own shard is never overwritten, so the rule that no machine writes another's file holds.

A shard alone named files only its peer holds, so each answer also carries what its open
rows cite (`cited_files`): the tail of a `logs/` file, the lines around a transcript's
cited one. They land under `logs/peers/files/<shard stem>/`, and the triage report names
the copy as a row's `mirror` (65830821: a sweep had fetched them over `ssh` by hand).

A pooled ledger already carries every shard, so a pooled PC mirrors nothing. A peer that
does not answer, or whose checkout predates this script, keeps its last copy.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_handoff as handoff
import fix_loop
import fleet
import harness_triage as triage
import machine_role

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = "ledger_mirror.py"
# A peer's whole shard comes back in one answer; a long-lived one is a few megabytes.
TIMEOUT = 90
# What a peer's shard may be called here: `harness_events.ledger_name`, and nothing that
# could leave `logs/peers/` or land on this PC's own name.
SHARD_NAME = re.compile(r"harness-events-[a-z0-9][a-z0-9-]*\.log")
# The files a shard's open rows cite (`cited_files`): the tail of each log, the lines
# either side of a transcript's cited one, and all of them together. A transcript line
# can be a whole tool result, so the window is lines and the bound is bytes.
FILE_BYTES = 256_000
WINDOW = 30
TOTAL_BYTES = 4_000_000
# What a mirrored file's key may look like here: `triage.cited_key`'s shape, re-checked
# because it comes from another machine.
FILE_KEY = re.compile(r"[\w.+-]+(?:/[\w.+-]+)*")

Runner = Callable[[Sequence[str], int], tuple[int, str]]


def drains(root: Path, host: str) -> bool:
    """Whether this PC's own fix pass works its ledger: it dispatches, and its Claude Code
    login is not refused (`fix_loop.login_refused`), which kills every session it sends."""
    if not machine_role.dispatches_beside(root):
        return False
    return not fix_loop.login_refused(triage.load(root), host)


def shard(root: Path = REPO_ROOT) -> dict[str, Any]:
    """This PC's own shard, whether it drains it, and the files its open rows cite, as a
    peer's `pull` reads them."""
    host = triage.harness_events.host_name()
    path = triage.harness_events.ledger_path(root)
    try:
        text = path.read_text(encoding="utf-8") if path is not None else ""
    except (OSError, UnicodeDecodeError):
        text = ""
    return {
        "name": triage.harness_events.ledger_name(),
        "text": text,
        "drains": drains(root, host),
        "files": cited_files(root, triage.read_items(text)),
    }


def cited_files(root: Path, items: list[Any], home: Path | None = None) -> dict[str, str]:
    """`{triage.cited_key: text}` of what this PC's open rows cite, newest row first.

    Only a file under this checkout's `logs/` or a transcript under `~/.claude/projects/`
    is read: the key is all a peer is told, so nothing else on this PC can be named into
    the answer. A log keeps its last `FILE_BYTES`; a transcript the lines around the cited
    one, the rest blank so `#L<line>` still points at it. `TOTAL_BYTES` bounds the lot.
    """
    logs = (triage.harness_events.ledger_root(root) or root) / "logs"
    projects = (home or Path.home()) / ".claude" / "projects"
    found: dict[str, str] = {}
    size = 0
    for item in triage.open_items(items):
        for name in triage.CITED_FIELDS:
            value = item.fields.get(name, "")
            key = triage.cited_key(value)
            if not key or key in found:
                continue
            text = cited_text(logs, projects, key, value)
            if text is None or size + len(text) > TOTAL_BYTES:
                continue
            found[key] = text
            size += len(text)
    return found


def cited_text(logs: Path, projects: Path, key: str, value: str) -> str | None:
    """What `cited_files` sends for one key; None when there is no such file here."""
    head, _, rest = key.partition("/")
    path = projects / rest if head == triage.TRANSCRIPTS else logs / key
    try:
        if not path.is_file():
            return None
        if head != triage.TRANSCRIPTS:
            with path.open("rb") as handle:
                handle.seek(max(0, path.stat().st_size - FILE_BYTES))
                return handle.read().decode("utf-8", errors="replace")
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    return window(lines, value)


def window(lines: list[str], value: str) -> str:
    """`lines` blanked but for those nearest the one `value`'s `#L<line>` names, nearest
    first while they fit in `FILE_BYTES`, and cut after the last kept: its numbering holds."""
    _, sep, line = value.strip().rpartition("#L")
    at = min(int(line) if sep and line.isdigit() else len(lines), len(lines))
    near = sorted(
        range(max(1, at - WINDOW), min(len(lines), at + WINDOW) + 1), key=lambda n: abs(n - at)
    )
    keep: set[int] = set()
    size = at + WINDOW
    for n in near:
        if size + len(lines[n - 1]) > FILE_BYTES:
            break
        keep.add(n)
        size += len(lines[n - 1])
    last = max(keep, default=0)
    return "".join((lines[n - 1] if n in keep else "") + "\n" for n in range(1, last + 1))


def accepted(answer: Any, own: str) -> tuple[str, str, bool, dict[str, str]] | str:
    """`(name, text, drains, files)` from a peer's answer, or why it was refused. A peer
    whose checkout predates `cited_files` sends no files, and is read as citing none."""
    if not isinstance(answer, dict):
        return "answered something other than a shard"
    name, text, says = answer.get("name"), answer.get("text"), answer.get("drains")
    if not isinstance(name, str) or not SHARD_NAME.fullmatch(name):
        return f"named its shard {name!r}"
    if name == own:
        return "named this PC's own shard"
    if not isinstance(text, str) or not isinstance(says, bool):
        return "answered a shard without its text or whether it drains"
    return name, text, says, safe_files(answer.get("files"))


def safe_files(files: Any) -> dict[str, str]:
    """The entries of a peer's `files` this PC may write: a text under a key that stays
    inside the folder it is kept in. Anything else is dropped, not the whole shard."""
    if not isinstance(files, dict):
        return {}
    return {
        key: text
        for key, text in files.items()
        if isinstance(key, str)
        and isinstance(text, str)
        and FILE_KEY.fullmatch(key)
        and not {".", ".."} & set(key.split("/"))
    }


def keep_files(where: Path, name: str, files: dict[str, str]) -> None:
    """Replace the files one peer's rows cite, as a folder written aside and swapped in,
    so a copy no row cites any more does not outlive it."""
    base = where / triage.PEER_FILES
    folder, part = base / Path(name).stem, base / f".{Path(name).stem}.part"
    shutil.rmtree(part, ignore_errors=True)
    for key, text in files.items():
        path = part / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
    shutil.rmtree(folder, ignore_errors=True)
    if files:
        os.replace(part, folder)


def keep(
    where: Path, name: str, text: str, says: bool, files: dict[str, str] | None = None
) -> None:
    """Write one peer's shard whole, whether it drains, and the files its rows cite, each
    replaced at once so a reader never sees half of any."""
    where.mkdir(parents=True, exist_ok=True)
    keep_files(where, name, files or {})
    part = where / f".{name}.part"
    part.write_text(text, encoding="utf-8", newline="")
    os.replace(part, where / name)
    flags = where / triage.DRAINS
    try:
        said = json.loads(flags.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        said = {}
    said = said if isinstance(said, dict) else {}
    said[name] = says
    part = where / f".{triage.DRAINS}.part"
    part.write_text(json.dumps(said, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(part, flags)


def answer_of(out: str) -> Any:
    """The JSON line a peer's `shard` printed last; None when there is none."""
    lines = out.strip().splitlines()
    try:
        return json.loads(lines[-1]) if lines else None
    except ValueError:
        return None


def pull(
    root: Path,
    run: Runner = fleet.spawn,
    hosts: Sequence[str] | None = None,
    facts: Any = None,
) -> list[str]:
    """Copy each online peer's shard into `logs/peers/`; one line per peer for the log."""
    events = triage.harness_events
    base = events.ledger_root(root)
    where = triage.peers_dir(root)
    if base is None or where is None or events.pool_named(base) is not None:
        return []  # no ledger here, or a pool that carries every shard already
    here = handoff.this_host()
    peers = [host for host in (online(run) if hosts is None else hosts) if host != here]
    if peers and facts is None:
        facts = fleet.known_here(root)
    argv = {host: fleet.remote_for(host, root, SCRIPT, "shard", facts=facts) for host in peers}
    return [copy_one(host, run(argv[host], TIMEOUT), where) for host in peers]


def online(run: Runner) -> list[str]:
    """The workstations Tailscale shows online (`fleet.tailnet_hosts`); none unread."""
    code, out = run(["tailscale", "status", "--json"], fleet.TAILSCALE_TIMEOUT)
    try:
        return fleet.tailnet_hosts(out)[0] if code == 0 else []
    except (ValueError, AttributeError):
        return []


def copy_one(host: str, said: tuple[int, str], where: Path) -> str:
    """Keep what `host` answered to `shard` under `where`; the line saying what happened."""
    code, out = said
    if code != 0:
        why = "its checkout predates it" if "can't open file" in out else f"exit {code}"
        return f"ledger-mirror: {host} not read ({why}), its last copy kept"
    got = accepted(answer_of(out), triage.harness_events.ledger_name())
    if isinstance(got, str):
        return f"ledger-mirror: {host} refused: it {got}"
    name, text, says, files = got
    try:
        keep(where, name, text, says, files)
    except OSError as exc:
        return f"ledger-mirror: {host} not kept: {exc}"
    state = "drains its own" if says else "drains nothing: its rows are this PC's"
    cited = f", {len(files)} cited file(s)" if files else ""
    return f"ledger-mirror: {host} copied{cited}, {state}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("verb", choices=("shard", "pull"))
    args = parser.parse_args(argv)
    if args.verb == "shard":
        print(json.dumps(shard()))
        return 0
    for line in pull(REPO_ROOT):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
