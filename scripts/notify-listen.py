#!/usr/bin/env python3
"""Show every alert sent to the owner's ntfy topic as a Windows toast on the workstation.

The second leg of `devkit_notify.py`. An app sends one alert to the topic; the phone's
ntfy app shows it there, and this listener -- the `devkit-notify` job, resident from
logon -- shows it here. An app sends from a Linux container or from the worker PC,
and neither can raise a toast on the desk a person sits at, so this PC fetches them.

It follows the topic's JSON stream (`<server>/<topic>/json`) and, for each message,
raises a toast through `notify.py`. The id of the last one shown is kept in
`logs/notify-listen.json`, so a reconnect -- after sleep, a reboot, a dropped link --
asks for what it missed (`since=<id>`; the public server keeps 12 hours), and nothing
is shown twice.

Runs only on the PC whose `devkit.machineRole` is `workstation` (`machine_role.py`):
the task is registered on every PC, and elsewhere it says so and exits. With no topic
set (`DEVKIT_NTFY_TOPIC`, see `devkit_notify.py`) it says that and exits. Either way the
task's 15-minute repetition asks again, so setting either one needs no reinstall.

It stops itself once merged code replaces any file it runs (`OWN_CODE`), exiting
`resident.RESTART_EXIT`. What the task runs, the script bare, only supervises
(`resident.supervise`): it starts the merged listener the moment that one exits, rather
than leave alerts untoasted until the task's next fire. It writes
`logs/notify-listen.log` itself, appending as it goes.

    notify-listen.py         # the listener, supervised: what `devkit-notify` runs
    notify-listen.py listen  # one listener, until merged code replaces it
    notify-listen.py gaps    # how long each handover to merged code left it down

Tested in `tests/test_notify_listen.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import http.client
import json
import os
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devkit_notify
import machine_role
import notify
import resident

REPO_ROOT = Path(__file__).resolve().parents[1]

# Logged as a listener hands over to merged code, and the line its successor logs on
# starting: `resident.restart_gaps` reads the gap between them.
HANDOVER_LINE = "merged code replaced the listener; handing over to it"
STARTING = "listener starting"

ARTIFACT = Path("logs/notify-listen.log")
STATE = Path("logs/notify-listen.json")
# Appended for the life of the listener, so it is started over past this.
ARTIFACT_MAX_BYTES = 1_000_000

# ntfy sends a keepalive every 45 seconds, so a read this long with nothing in it is a
# link that died without saying so.
READ_TIMEOUT_SECONDS = 120.0
# Seconds between reconnects, by how many failed in a row.
BACKOFF_SECONDS = (5, 15, 60, 300)
DEFAULT_TITLE = "Notification"

# The files whose replacement by a merge stops the listener.
OWN_CODE = tuple(
    Path(__file__).resolve().parent / name
    for name in ("notify-listen.py", "devkit_notify.py", "notify.py", "machine_role.py")
)


@dataclass(frozen=True)
class Message:
    id: str
    title: str
    body: str


def stream_path(base_path: str, topic: str, since: str) -> str:
    """The request path for the topic's JSON stream, after `since` when there is one."""
    path = f"{base_path.rstrip('/')}/{quote(topic, safe='')}/json"
    return f"{path}?since={quote(since, safe='')}" if since else path


def parse_line(line: bytes) -> Message | None:
    """The message a stream line carries; None for a keepalive, an open, or junk."""
    try:
        event = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(event, dict) or event.get("event") != "message":
        return None
    ident = event.get("id")
    if not isinstance(ident, str) or not ident:
        return None
    title = event.get("title")
    body = event.get("message")
    return Message(
        ident,
        title if isinstance(title, str) and title else DEFAULT_TITLE,
        body if isinstance(body, str) else "",
    )


def load_since(path: Path) -> str:
    """The id of the last message shown; "" when nothing was, or the file is unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    last = data.get("last_id") if isinstance(data, dict) else None
    return last if isinstance(last, str) else ""


def save_since(path: Path, ident: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"last_id": ident}) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def fingerprint(paths: Sequence[Path]) -> str:
    """One hash over the files' bytes; a missing file hashes as empty."""
    digest = hashlib.sha256()
    for path in paths:
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"")
        digest.update(b"\0")
    return digest.hexdigest()


class Log:
    """Appends timestamped lines to the artifact, starting it over past its limit."""

    def __init__(self, path: Path, limit: int = ARTIFACT_MAX_BYTES) -> None:
        self.path = path
        self.limit = limit

    def __call__(self, line: str) -> None:
        stamp = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > self.limit:
                self.path.write_text("", encoding="utf-8")
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(f"{stamp} {line}\n")
        except OSError:
            pass  # a log that cannot be written must not stop the toasts


class _StreamResponse(Protocol):
    status: int

    def readline(self) -> bytes: ...


class _StreamConnection(Protocol):
    def request(self, method: str, url: str) -> None: ...

    def getresponse(self) -> _StreamResponse: ...

    def close(self) -> None: ...


Open = Callable[[str, str, float], _StreamConnection]
Show = Callable[[str, str], bool]


def connect(scheme: str, netloc: str, timeout: float) -> _StreamConnection:
    """An HTTP(S) connection to `netloc`; the scheme was checked by the caller."""
    if scheme == "http":
        return http.client.HTTPConnection(netloc, timeout=timeout)
    return http.client.HTTPSConnection(netloc, timeout=timeout)


def lines_of(response: _StreamResponse) -> Iterator[bytes]:
    """The stream's lines until it ends."""
    while line := response.readline():
        yield line


def open_stream(
    server: str, topic: str, since: str, opener: Open
) -> tuple[_StreamConnection, Iterable[bytes]]:
    """A connection streaming the topic, and its lines. Raises `OSError` or
    `http.client.HTTPException` for a link that cannot be had, and `OSError` for a
    server that answers anything but 200."""
    parts = urlsplit(server)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise OSError(f"{devkit_notify.SERVER_ENV}={server!r} is not an http(s) URL")
    connection = opener(parts.scheme, parts.netloc, READ_TIMEOUT_SECONDS)
    connection.request("GET", stream_path(parts.path, topic, since))
    response = connection.getresponse()
    if response.status != 200:
        connection.close()
        raise OSError(f"{parts.netloc} answered {response.status}")
    return connection, lines_of(response)


def relay(
    lines: Iterable[bytes],
    show: Show,
    remember: Callable[[str], None],
    log: Callable[[str], None],
    stale: Callable[[], bool],
) -> int:
    """Toast each message in `lines`, remembering each one shown. Returns how many
    were shown; stops early, between lines, once `stale` says the code was replaced."""
    shown = 0
    for line in lines:
        message = parse_line(line)
        if message is not None:
            if show(message.title, message.body):
                shown += 1
            else:
                log(f"toast not shown for {message.id}")
            # Remembered either way: a toast that cannot be raised now would fail the
            # same way on every reconnect, and the phone has it regardless.
            remember(message.id)
        if stale():
            break
    return shown


@dataclass
class Listener:
    server: str
    topic: str
    state: Path
    log: Callable[[str], None]
    stale: Callable[[], bool]
    show: Show = notify.notify
    opener: Open = connect
    failures: int = 0

    def one_round(self) -> None:
        """One connection: open it, relay until it ends or fails, then count the outcome."""
        since = load_since(self.state)
        try:
            connection, lines = open_stream(self.server, self.topic, since, self.opener)
        except (OSError, http.client.HTTPException) as exc:
            self.failures += 1
            self.log(f"cannot follow the topic: {type(exc).__name__}: {exc}")
            return
        self.log(f"following the topic{f' after {since}' if since else ''}")
        try:
            shown = relay(
                lines, self.show, lambda ident: save_since(self.state, ident), self.log, self.stale
            )
            self.failures = 0
            self.log(f"stream ended after {shown} toast(s)")
        except (OSError, http.client.HTTPException) as exc:
            self.failures += 1
            self.log(f"stream broke: {type(exc).__name__}: {exc}")
        finally:
            connection.close()

    def pause(self) -> float:
        return BACKOFF_SECONDS[min(self.failures, len(BACKOFF_SECONDS) - 1)]


@dataclass(frozen=True)
class Wiring:
    """What the job reaches outside itself; a test replaces any of it."""

    role: Callable[[], str] = machine_role.role_here
    lookup: Callable[[str], str] = devkit_notify.setting
    sleep: Callable[[float], None] = time.sleep
    show: Show = notify.notify
    opener: Open = connect
    own_code: Sequence[Path] = OWN_CODE


def run(root: Path, wiring: Wiring | None = None, rounds: int | None = None) -> int:
    """Follow the topic until the code is replaced, then `resident.RESTART_EXIT`; 0 when
    there is nothing to do here.

    `rounds` bounds the loop for a test; the job passes None and runs until stale.
    """
    wired = wiring or Wiring()
    log = Log(root / ARTIFACT)
    if wired.role() != machine_role.WORKSTATION:
        log("not the workstation (machine_role.py); the phone alone shows alerts here")
        return 0
    topic = wired.lookup(devkit_notify.TOPIC_ENV)
    if not topic:
        log(f"{devkit_notify.TOPIC_ENV} is not set on this PC; nothing to follow")
        return 0
    log(STARTING)
    started = fingerprint(wired.own_code)

    def stale() -> bool:
        return fingerprint(wired.own_code) != started

    listener = Listener(
        server=wired.lookup(devkit_notify.SERVER_ENV) or devkit_notify.DEFAULT_SERVER,
        topic=topic,
        state=root / STATE,
        log=log,
        stale=stale,
        show=wired.show,
        opener=wired.opener,
    )
    done = 0
    while rounds is None or done < rounds:
        listener.one_round()
        done += 1
        if stale():
            log(HANDOVER_LINE)
            return resident.RESTART_EXIT
        wired.sleep(listener.pause())
    return 0


def supervised(root: Path) -> int:
    """The bare run: the job object, then `resident.supervise` over `listen`."""
    log = Log(root / ARTIFACT)
    why = resident.die_with_me()  # `schtasks /End` then takes the listener too
    if why:
        log(f"note: the listener may outlive this supervisor: {why}")
    argv = resident.child_argv(Path(__file__).resolve(), "listen")
    return resident.supervise("listener", log, argv)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("verb", nargs="?", choices=("listen", "gaps"))
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.verb == "listen":
        return run(REPO_ROOT)
    if args.verb == "gaps":
        now = _dt.datetime.now().astimezone()
        # Prefixed: `checks/dashboard-restart-gap.toml` reads the gateway's gaps beside these.
        lines = resident.gap_lines(
            REPO_ROOT / ARTIFACT, now, HANDOVER_LINE, lambda text: text == STARTING, "notify_"
        )
        print("\n".join(lines))
        return 0
    return supervised(REPO_ROOT)


if __name__ == "__main__":
    sys.exit(main())
