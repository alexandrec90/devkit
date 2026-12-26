"""Make printing text devkit did not write unable to raise.

Python encodes a piped stdout with the locale's codec, cp1252 on a Windows PC, and a
ledger row, a transcript or a CI log holds arrows and emoji it cannot encode. The report
then dies at its own `print`: `harness_triage.py --all` read over ssh did (7c42623f).

Called under `if __name__ == "__main__":`, never at import: the streams belong to the
process, and a module imported for a helper does not own them.
`tests/test_utf8_console.py` holds every script that relays such text to it.
"""

from __future__ import annotations

import sys


def pin() -> None:
    """Write stdout and stderr as UTF-8, a character even that refuses as `?`.

    Asks first: both are None under `pythonw.exe`, and a capture may be no text wrapper.
    """
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
