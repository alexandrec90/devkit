"""checks/browser_tab.py: a real browser's tab, read over its DevTools socket."""

from __future__ import annotations

import http.server
import io
import json
import socket
import struct
import threading
from pathlib import Path

import pytest
from support import load_script, local

tab = load_script("checks/browser_tab.py")

MASK = b"\x01\x02\x03\x04"


def served(text: str, *, opcode: int = 0x1, final: bool = True) -> bytes:
    """A frame as a browser sends it: unmasked."""
    data = text.encode()
    size = struct.pack("!B", len(data)) if len(data) < 126 else struct.pack("!BH", 126, len(data))
    return bytes([(0x80 if final else 0) | opcode]) + size + data


@pytest.mark.parametrize(("size", "header"), [(5, 2), (300, 4), (70_000, 10)])
def test_a_frame_is_masked_and_says_its_length(size, header):
    sent = tab.frame("a" * size, MASK)
    assert sent[0] == 0x81 and sent[1] & 0x80
    assert sent[header : header + 4] == MASK
    covered = sent[header + 4 :]
    assert bytes(b ^ MASK[i % 4] for i, b in enumerate(covered)) == b"a" * size


def test_a_message_is_joined_from_its_frames_past_a_ping():
    stream = io.BytesIO(
        served("one ", final=False)
        + served("ping", opcode=0x9)
        + served("two", opcode=0x0)
        + served("x" * 300)
    )
    assert tab.read_message(stream) == "one two"
    assert tab.read_message(stream) == "x" * 300
    with pytest.raises(ConnectionError, match="closed"):
        tab.read_message(stream)


def test_an_answer_is_told_from_the_events_before_it():
    ours, theirs = socket.socketpair()
    with ours, theirs:
        theirs.sendall(served(json.dumps({"method": "Page.loadEventFired"})))
        theirs.sendall(served(json.dumps({"id": 1, "result": {"value": 7}})))
        theirs.sendall(served(json.dumps({"id": 2, "error": {"message": "no such thing"}})))
        with ours.makefile("rb") as stream:
            assert tab.ask(ours, stream, 1, "Runtime.evaluate") == {"value": 7}
            with pytest.raises(ConnectionError, match="no such thing"):
                tab.ask(ours, stream, 2, "Page.navigate", url="x")


def test_the_browser_is_the_first_one_installed(tmp_path):
    # POSIX reads a backslash path as one filename, so CI would look for no folder at all.
    assert not [program for program in tab.PROGRAMS if "\\" in program]
    environ = {"ProgramFiles": str(tmp_path)}
    assert tab.find_browser(environ) == ""
    chrome = tmp_path / tab.PROGRAMS[1]
    chrome.parent.mkdir(parents=True)
    chrome.touch()
    assert Path(tab.find_browser(environ)) == chrome


def test_a_pc_with_no_browser_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(tab, "find_browser", lambda: "")
    with pytest.raises(OSError, match="no Edge or Chrome"), tab.Browser(tmp_path):
        pass


@local  # this PC's own Edge or Chrome
def test_a_page_is_read_once_its_script_has_finished(tmp_path):
    body = (
        b"<title>game (starting)</title><p id=p>wait</p><script>setTimeout(() => {"
        b"document.title = 'game (offline)'; p.textContent = 'why not'}, 600)</script>"
    )

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None: ...

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://old.localhost:{server.server_port}/"
    try:
        with tab.Browser(tmp_path / "profile") as browser:
            page = browser.look(url, lambda page: "(starting)" not in page.title, 20)
            assert page == ("game (offline)", "why not")
            # One that never settles comes back as it stands.
            assert browser.look(url, lambda _page: False, 0.5).title.startswith("game")
    finally:
        server.shutdown()
        server.server_close()
