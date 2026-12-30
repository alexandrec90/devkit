"""Measure for checks/needs-you-is-yours.toml: does the tab ask the owner only for what is theirs?

    needs_you_is_yours.py WORK

Opens the dashboard's `#notices` tab in a windowless browser, whose profile it keeps under
WORK, and reads the words on the screen; and reads `/api/state` for the steps the fix passes
say only the owner can take. Prints:

- `tab_read`: 1 when the tab was drawn with entries, or says nothing needs the owner;
- `chores_shown`: entries that are devkit's own work, by the words those notices use, or
  notices flagged as the owner's by a job that has nothing to ask them;
- `steps_not_shown`: the owner's steps missing from the tab, or drawn with no "What to do";
- `count_off_by`: the number on the tab against the number of entries under it.

Shares no code with the page it judges, bar the browser. Stdlib only: `acceptance.py` runs it
with the machine's Python.
"""

from __future__ import annotations

import http.client
import json
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_tab

PAGE_PORT = 8790
TIMEOUT = 120
# A page just opened reads for minutes before it has every PC's answer.
SETTLE = 240
TODO = "What to do:"
NOTHING = "Nothing needs you right now"
HISTORY = "History"
COUNT = re.compile(r"^Needs you ?\((\d+)\)", re.MULTILINE)
CHORES = re.compile(r"failed its check|robo QA|until you reopen it|waits for its case", re.I)
# The only job whose alerts are the owner's: they asked for it on 2026-12-29.
ASKS_THE_OWNER = ("outcome",)


def page_state() -> dict:
    """The page's data, `{}` when it could not be read."""
    connection = http.client.HTTPConnection("127.0.0.1", PAGE_PORT, timeout=TIMEOUT)
    try:
        connection.request("GET", "/api/state")
        said = json.loads(connection.getresponse().read())
    except (OSError, ValueError, http.client.HTTPException):
        return {}
    finally:
        connection.close()
    return said if isinstance(said, dict) else {}


def drawn(page: browser_tab.Page) -> bool:
    return TODO in page.text or NOTHING in page.text


def flat(text: str) -> str:
    return re.sub(r"\W+", " ", text).lower()


def measured(text: str, state: dict) -> dict[str, int]:
    """Every value printed, off the words on the screen and the page's own data."""
    # The tab's own section starts at its heading, after the row of tab names.
    _, _, section = text.rpartition("\nNeeds you\n")
    asked = section.split(f"\n{HISTORY}", 1)[0]
    entries = asked.count(TODO)
    said = COUNT.search(text)
    steps = (state.get("passes") or {}).get("person") or []
    notices = (state.get("notices") or {}).get("notices") or []
    foreign = [n for n in notices if n.get("attention") and n.get("source") not in ASKS_THE_OWNER]
    missing = 0
    for step in steps:
        ask = step.get("ask") or {}
        how = flat(str(ask.get("how", "")))
        missing += not (ask.get("title") and how and how in flat(asked))
    return {
        "tab_read": int(bool(entries) or NOTHING in asked),
        "chores_shown": len(CHORES.findall(asked)) + len(foreign),
        "steps_not_shown": missing,
        "count_off_by": abs((int(said.group(1)) if said else 0) - entries),
    }


def main(argv: list[str]) -> int:
    work = Path(argv[1])
    work.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(dir=work, ignore_cleanup_errors=True) as profile,
        browser_tab.Browser(Path(profile)) as browser,
    ):
        page = browser.look(f"http://127.0.0.1:{PAGE_PORT}/#notices", drawn, SETTLE)
    for name, value in measured(page.text, page_state()).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
