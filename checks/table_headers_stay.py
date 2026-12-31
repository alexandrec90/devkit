"""Measure for checks/table-headers-stay.toml: do column names stay on screen on a scroll?

    table_headers_stay.py [PORT]

Opens the dashboard on its usual port in a headless Edge, at a wide and a narrow window,
goes through every tab and scrolls each table to its last row. Prints:

- `jobs_table_scrolled`: 1 when the Scheduled jobs table was scrolled past its header;
- `tables_scrolled`: tables scrolled past their header, over both windows;
- `headers_out_of_sight`: of those, the ones whose header was not then what the screen
  shows at the header's place. A table too short to scroll past is in neither.

The browser reads the page through a small server here, which passes every GET on and adds
one script to the page: the one that scrolls, looks and posts back what it saw. No other
POST is passed on, so a measurement can press nothing.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE_PORT = 8790
TIMEOUT = 60
# How long the page may take to list its jobs (a first read takes minutes), then be read.
SETTLE = 240
WINDOWS = ((1400, 700), (700, 700))
REPORT = "/table-headers-stay"

PROBE = """
<script>
(async () => {
  const pause = (ms) => new Promise((done) => setTimeout(done, ms));
  // Two frames: the page's own observers have run and what they changed is laid out.
  const drawn = () => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  const until =Date.now() + SETTLE_MS;
  while (document.querySelectorAll("#jobs tbody tr").length < 2 && Date.now() < until) await pause(500);
  const seen = [];
  for (const tab of document.querySelectorAll("nav.views button")) {
    tab.click();
    await drawn();
    for (const table of document.querySelectorAll("main table")) {
      const head = table.querySelector("thead th"), rows = table.querySelectorAll("tbody tr");
      if (!head || !rows.length || !table.offsetHeight || table.parentElement.closest("table")) continue;
      window.scrollTo(0, 0);
      rows[rows.length - 1].scrollIntoView({block: "center", inline: "start"});
      await drawn();
      // Where the header would be had it scrolled away with the rows, against the lowest
      // edge anything above it still covers: the page's own bar, or a box that scrolls.
      let edge = document.querySelector(".top").getBoundingClientRect().bottom;
      for (let box = table.parentElement; box; box = box.parentElement)
        if (box.scrollTop > 0 && box !== document.documentElement) edge = Math.max(edge, box.getBoundingClientRect().top);
      if (table.getBoundingClientRect().top >= edge - 1) continue;
      const at = head.getBoundingClientRect();
      const shown = document.elementFromPoint(at.left + Math.min(at.width / 2, 20), at.top + at.height / 2);
      seen.push({table: table.id, shown: Boolean(shown && head.contains(shown))});
    }
  }
  await fetch("REPORT_PATH", {method: "POST", body: JSON.stringify(seen)});
})();
</script>
""".replace("SETTLE_MS", str(SETTLE * 1000)).replace("REPORT_PATH", REPORT)


def with_probe(page: bytes) -> bytes:
    """The page with the measuring script last in its body."""
    head, end, tail = page.rpartition(b"</body>")
    return head + PROBE.encode() + end + tail if end else page + PROBE.encode()


def measured(windows: list[list[dict]]) -> dict[str, int]:
    """Every value printed, off what each window's script saw."""
    seen = [table for window in windows for table in window]
    return {
        "jobs_table_scrolled": int(any(table["table"] == "jobs" for table in seen)),
        "tables_scrolled": len(seen),
        "headers_out_of_sight": sum(not table["shown"] for table in seen),
    }


def handler(port: int, answers: list, done: threading.Event) -> type[BaseHTTPRequestHandler]:
    class Through(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def _send(self, status: int, kind: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT)
            try:
                connection.request("GET", self.path)
                answer = connection.getresponse()
                status, body = answer.status, answer.read()
                kind = answer.getheader("Content-Type") or "text/plain"
            except (OSError, http.client.HTTPException) as error:
                status, kind, body = 502, "text/plain", str(error).encode()
            finally:
                connection.close()
            self._send(status, kind, with_probe(body) if self.path == "/" else body)

        def do_POST(self) -> None:
            if self.path != REPORT:
                self._send(405, "text/plain", b"only measured here")
                return
            answers.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self._send(200, "text/plain", b"ok")
            done.set()

    return Through


def edge() -> str:
    """Edge's path; Windows ships it, so a PC without one is said rather than skipped."""
    for root in ("ProgramFiles(x86)", "ProgramFiles"):
        path = Path(os.environ.get(root, "")) / "Microsoft/Edge/Application/msedge.exe"
        if path.is_file():
            return str(path)
    raise SystemExit("error: Microsoft Edge is not installed on this PC")


def look(port: int, size: tuple[int, int]) -> list[dict]:
    """What the script saw on the page at one window size."""
    answers: list[list[dict]] = []
    done = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler(port, answers, done))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        browser = subprocess.Popen(
            [
                edge(),
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                f"--user-data-dir={profile}",
                f"--window-size={size[0]},{size[1]}",
                f"http://127.0.0.1:{server.server_address[1]}/",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            done.wait(SETTLE + TIMEOUT)
        finally:
            browser.kill()
            browser.wait()
            server.shutdown()
            server.server_close()
    if not answers:
        raise SystemExit("error: the page never reported what it showed")
    return answers[0]


def main(argv: list[str]) -> int:
    port = int(argv[1]) if len(argv) > 1 else PAGE_PORT
    with ThreadPoolExecutor(len(WINDOWS)) as pool:
        windows = list(pool.map(lambda size: look(port, size), WINDOWS))
    for size, window in zip(WINDOWS, windows, strict=True):
        hidden = [table["table"] for table in window if not table["shown"]]
        print(f"{size[0]} px wide: scrolled {[t['table'] for t in window]}, lost {hidden}")
    for name, value in measured(windows).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
