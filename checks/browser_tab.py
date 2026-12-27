"""A real browser's tab, for a check that must read what the person's own browser shows.

A page's title and words are often its script's work: devkit's starting page renames its tab
and says why once the wake it polls has failed, so reading the HTML the server sent says
nothing of what a person ends up looking at. `Browser` runs the PC's own Edge or Chrome with
no window and a profile of its own, and `look` loads an address and returns the tab's title
and visible text once they have settled.

Spoken to over the browser's DevTools socket, with just enough of the WebSocket protocol
(RFC 6455) for one question and its answer. Stdlib only: `acceptance.py` runs the checks with
the machine's Python. Tested in `tests/test_check_browser_tab.py`.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import struct
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LOOPBACK = "127.0.0.1"
FOLDERS = ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData")
PROGRAMS = (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")
FLAGS = (
    "--headless=new",
    "--remote-debugging-port=0",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-sync",
)
# Where the browser writes the port it chose, in its profile folder.
PORT_FILE = "DevToolsActivePort"
START_SECONDS = 30.0
TEXT_FRAME, CONTINUED, FINAL, MASKED = 0x1, 0x0, 0x80, 0x80
READ = (
    "JSON.stringify({title: document.title, state: document.readyState,"
    " url: location.href, text: document.body ? document.body.innerText : ''})"
)


class Page(NamedTuple):
    title: str
    text: str


def find_browser(environ: Any = os.environ) -> str:
    """The first of `PROGRAMS` installed here, "" when there is none."""
    for program in PROGRAMS:
        for folder in FOLDERS:
            path = Path(environ.get(folder, "")) / program
            if environ.get(folder) and path.is_file():
                return str(path)
    return ""


def frame(text: str, mask: bytes) -> bytes:
    """`text` as the one masked frame a client sends."""
    data = text.encode()
    if len(data) < 126:
        size = struct.pack("!B", MASKED | len(data))
    elif len(data) < 1 << 16:
        size = struct.pack("!BH", MASKED | 126, len(data))
    else:
        size = struct.pack("!BQ", MASKED | 127, len(data))
    covered = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
    return bytes([FINAL | TEXT_FRAME]) + size + mask + covered


def read_message(stream: Any) -> str:
    """The next whole text message, its frames joined; control frames are passed over."""
    text = b""
    while True:
        first, second = _exactly(stream, 2)
        size = second & 0x7F
        if size == 126:
            (size,) = struct.unpack("!H", _exactly(stream, 2))
        elif size == 127:
            (size,) = struct.unpack("!Q", _exactly(stream, 8))
        body = _exactly(stream, size)
        if first & 0x0F in (TEXT_FRAME, CONTINUED):
            text += body
            if first & FINAL:
                return text.decode("utf-8", errors="replace")


def _exactly(stream: Any, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ConnectionError("the browser closed its socket")
    return data


def ask(connection: socket.socket, stream: Any, number: int, method: str, **params: Any) -> dict:
    """One DevTools command's answer; the events in between are not for us."""
    said = json.dumps({"id": number, "method": method, "params": params})
    connection.sendall(frame(said, os.urandom(4)))
    while True:
        answer = json.loads(read_message(stream))
        if answer.get("id") == number:
            if "error" in answer:
                raise ConnectionError(f"{method}: {answer['error'].get('message')}")
            return answer["result"]


class Browser:
    """A windowless browser on `profile`, a folder of its own, for the length of a `with`."""

    def __init__(self, profile: Path, program: str = "") -> None:
        self.profile = profile
        self.program = program or find_browser()
        self.process: subprocess.Popen | None = None
        self.port = 0

    def __enter__(self) -> Browser:
        if not self.program:
            raise OSError("no Edge or Chrome on this PC to open the page in")
        self.profile.mkdir(parents=True, exist_ok=True)
        argv = [self.program, *FLAGS, f"--user-data-dir={self.profile}", "about:blank"]
        self.process = subprocess.Popen(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW
        )
        try:
            self.port = self._chosen_port()
        except OSError:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.process is not None:
            self.process.kill()
            self.process.wait(timeout=30)

    def _chosen_port(self) -> int:
        deadline = time.monotonic() + START_SECONDS
        while time.monotonic() < deadline:
            try:
                return int((self.profile / PORT_FILE).read_text(encoding="utf-8").split()[0])
            except (OSError, ValueError, IndexError):
                time.sleep(0.1)
        raise OSError(f"{self.program} did not start in {START_SECONDS:.0f}s")

    def _new_tab(self) -> tuple[socket.socket, Any]:
        """A blank tab's DevTools socket, and a reader over it."""
        asked = http.client.HTTPConnection(LOOPBACK, self.port, timeout=START_SECONDS)
        try:
            asked.request("PUT", "/json/new?about:blank")
            tab = json.loads(asked.getresponse().read())
        finally:
            asked.close()
        path = tab["webSocketDebuggerUrl"].split(str(self.port), 1)[1]
        connection = socket.create_connection((LOOPBACK, self.port), timeout=START_SECONDS)
        key = base64.b64encode(os.urandom(16)).decode()
        connection.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {LOOPBACK}:{self.port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        stream = connection.makefile("rb")
        status = stream.readline()
        while stream.readline().strip():
            pass
        if b" 101 " not in status:
            connection.close()
            raise ConnectionError(f"the browser refused its socket: {status.decode().strip()}")
        return connection, stream

    def look(self, url: str, settled: Callable[[Page], bool], timeout: float) -> Page:
        """Load `url` in a tab of its own and return it once `settled` says so of a loaded
        page, or as it stands after `timeout` seconds."""
        connection, stream = self._new_tab()
        page, number = Page("", ""), 1
        try:
            ask(connection, stream, number, "Page.navigate", url=url)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                number += 1
                read = ask(connection, stream, number, "Runtime.evaluate", expression=READ)
                now = json.loads(read["result"].get("value") or "{}")
                # Until the navigation lands, the tab still shows its blank page.
                if now.get("state") == "complete" and now["url"] != "about:blank":
                    page = Page(now["title"], now["text"])
                    if settled(page):
                        break
                time.sleep(0.2)
        finally:
            stream.close()
            connection.close()
        return page
