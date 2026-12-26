"""Measure for checks/app-tabs-stay-asleep.toml: four tabs open on an app that runs three.

    app_tabs_stay_asleep.py CHECKOUT WORK APP

Serves the app with CHECKOUT's gateway code, its real command and install, on a port of its
own: the main checkout, and three copies of its committed files under WORK standing in for
worktrees, since nothing here may touch the ones a session is working in. Each address gets a
`Tab`, which asks what a dev server's page asks: it holds a live-reload connection and, once
that drops, asks for the server back every second and reloads when it answers.

It opens the four one after the other, leaves them alone, reloads a stopped one, then reloads
all four at once. Prints `tabs_opened`, `most_servers_at_once`, `started_with_nobody_loading`
and `reloads_not_served`, one `name = value` line each. Stdlib only: `acceptance.py` runs it
with the machine's Python.
"""

from __future__ import annotations

import contextlib
import io
import socket
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
COPIES = ("one", "two", "three")
PACKAGES = "node_modules"
ASK_AGAIN = 1.0
TICK_SECONDS = 5
# Four ticks of the gateway's clock, which is what evens the servers out.
LEFT_ALONE = 4 * TICK_SECONDS


def copy_of(checkout: Path, into: Path) -> Path:
    """The files `checkout` has committed, under `into`, which reads as a worktree."""
    done = subprocess.run(
        ["git", "archive", "HEAD"],
        cwd=checkout,
        capture_output=True,
        check=True,
        timeout=60,
        creationflags=NO_WINDOW,
    )
    into.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(done.stdout)) as files:
        files.extractall(into, filter="data")
    (into / ".git").touch()
    return into


@contextlib.contextmanager
def borrowing(checkout: Path, folder: Path) -> Iterator[None]:
    """`checkout`'s installed packages, found from under `folder` as a worktree finds them.
    Only the link is removed afterwards, so nothing that clears `folder` can follow it."""
    source, link = checkout / PACKAGES, folder / PACKAGES
    if not source.is_dir():
        yield
        return
    folder.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(source), str(link))  # needs no right a symlink does
    else:
        link.symlink_to(source, target_is_directory=True)
    try:
        yield
    finally:
        link.unlink()


def upgraded(port: int, host: str) -> socket.socket | None:
    """A live-reload connection, asked for as a dev server's page asks; None when refused."""
    request = (
        f"GET / HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Origin: http://{host}\r\nSec-WebSocket-Version: 13\r\n"
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Protocol: vite-ping\r\n\r\n"
    )
    try:
        connection = socket.create_connection(("127.0.0.1", port), timeout=30)
    except OSError:
        return None
    try:
        connection.sendall(request.encode())
        if b" 101 " in connection.recv(4096).partition(b"\r\n")[0]:
            connection.settimeout(0.2)
            return connection
    except OSError:
        pass
    connection.close()
    return None


class Tab:
    """One browser tab on `label`'s address. `load` is a person loading its page."""

    def __init__(self, views: Any, port: int, label: str, tree: Path, wake_path: str):
        self.views, self.port, self.label, self.tree = views, port, label, tree
        self.wake_path = wake_path
        self.closed = threading.Event()
        self.host = views.address(port, label).split("/")[2]

    def load(self) -> str:
        """Load the page and wait for the app; "" once it is there, else why not."""
        checkout = self.tree.parents[2] if self.label else self.tree
        shown = self.views.show(self.port, self.tree, checkout, self.wake_path)
        return str(shown.problem)

    def live(self) -> None:
        """What the page does by itself until the tab is closed."""
        while not self.closed.is_set():
            connection = upgraded(self.port, self.host)
            if connection is None:
                self.closed.wait(ASK_AGAIN)
                continue
            with contextlib.closing(connection):
                self._hold(connection)

    def _hold(self, connection: socket.socket) -> None:
        while not self.closed.is_set():
            try:
                if not connection.recv(4096):
                    return
            except TimeoutError:
                continue
            except OSError:
                return


def running(gateway: Any) -> int:
    """How many server processes are alive, one still starting included."""
    processes = [one.process for one in gateway.servers()]
    return sum(process is not None and process.poll() is None for process in processes)


def together(calls: list[Callable[[], Any]]) -> None:
    threads = [threading.Thread(target=call, daemon=True) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def measure(gateway: Any, tabs: list[Tab], started: Callable[[], int], alone: float) -> dict:
    """The check's numbers, off a gateway already serving."""
    most, done = [0], threading.Event()

    def watch() -> None:
        while not done.wait(0.05):
            most[0] = max(most[0], running(gateway))

    for call in (watch, lambda: gateway.run(TICK_SECONDS)):
        threading.Thread(target=call, daemon=True).start()
    try:
        opened = 0
        for tab in tabs:
            problem = tab.load()
            print(f"{tab.host}: {problem or 'served'}")
            opened += not problem
            threading.Thread(target=tab.live, daemon=True).start()
            time.sleep(ASK_AGAIN)
        before = started()
        time.sleep(alone)
        by_themselves = started() - before
        # The first opened is the one loaded longest ago.
        problem = tabs[0].load()
        print(f"{tabs[0].host} reloaded: {problem or 'served'}")
        together([tab.load for tab in tabs])
    finally:
        done.set()
        for tab in tabs:
            tab.closed.set()
    return {
        "tabs_opened": opened,
        "most_servers_at_once": most[0],
        "started_with_nobody_loading": by_themselves,
        "reloads_not_served": int(bool(problem)),
    }


def main(argv: list[str], alone: float = LEFT_ALONE) -> int:
    devkit, work, app = Path(argv[1]).resolve(), Path(argv[2]).resolve(), argv[3]
    sys.path.insert(0, str(devkit / "scripts"))
    import dashboards

    dashboards.resident.die_with_me()  # a check that is killed takes its servers with it
    entry = next(one for one in dashboards.declared(devkit)[0] if one.project == app)
    entry = replace(entry, host="", port=dashboards.free_port())
    checkout = dashboards.checkout_of(app, devkit)
    lines: list[str] = []

    def log(line: str) -> None:
        lines.append(line)
        print(line)

    backend = dashboards.Backend(
        entry, checkout, python=sys.executable, log=log, output=work / f"{app}.log"
    )
    backend.views = dashboards.views_of(backend)
    # Its worktrees are the copies: `Views` finds them where it would a checkout's own.
    backend.views.checkout = work / app
    folder = dashboards.app_views.worktree_tiers.default_root(work / app)
    trees = {"": checkout, **{name: copy_of(checkout, folder / name) for name in COPIES}}
    tabs = [
        Tab(dashboards.app_views, entry.port, label, tree, dashboards.WAKE_PATH)
        for label, tree in trees.items()
    ]
    gateway = dashboards.Gateway([backend], log=log)
    with borrowing(checkout, work / app):
        try:
            gateway.bind_missing()
            said = measure(gateway, tabs, lambda: sum(": awake on " in one for one in lines), alone)
        finally:
            gateway.close()
    for name, value in said.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
