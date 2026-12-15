#!/usr/bin/env python3
"""A double quote left open in this PC's machine PATH is a person's step, filed once.

`machine_path.py` says what the quote does. Each session command that met it was filed as a
new toolchain gap and cost a fixer (885c2b14, after 14c6ea90) that could not edit the value:
only an administrator may. So the pass reads the registry itself, names the step after
`harness_triage.PERSON_STEP`, and retires the row once the quote is gone.

Tested in `tests/test_fix_machine_path.py`.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_elevated
import fix_findings
import fix_loop
import machine_path

KIND = "machine-path-quote"

# Pasted whole into an elevated PowerShell. It holds no double quote, so it survives a
# ledger field and a toast. `SetValue` with the kind, because a PATH written as a plain
# string stops expanding its `%SystemRoot%` entries; the last statement deletes a variable
# that does not exist, which is what tells running programs to read the environment again.
CLOSE_COMMAND = (
    f"$k = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey('{machine_path.ENVIRONMENT_KEY}', "
    "$true); $k.SetValue('Path', $k.GetValue('Path', '', 'DoNotExpandEnvironmentNames')"
    ".Replace([string][char]34, ''), 'ExpandString'); "
    "[Environment]::SetEnvironmentVariable('DEVKIT_PATH_READ', $null, 'Machine')"
)


def detail(host: str) -> str:
    """The finding's line, stable across passes. The host leads: a signature is cut short,
    and two PCs with an open quote are two steps."""
    return (
        f"on {host} the machine PATH holds an unclosed double quote, so cmd.exe finds no "
        f"program on it -- {fix_findings.triage.PERSON_STEP} on {host}, from an elevated "
        f"PowerShell, run `{CLOSE_COMMAND}`"
    )


def check(
    ctx: fix_loop.Context,
    journal: fix_findings.Journal,
    read: Callable[[], str | None] = machine_path.machine_path,
) -> list[str]:
    """File the open quote while it is there and retire the row once it is not: lines for
    the record. A PATH that could not be read files and retires nothing."""
    path = read()
    if path is None:
        return []
    host = fix_findings.triage.harness_events.host_name()
    owed = [detail(host)] if machine_path.is_open(path) else []
    journal.add(*(fix_findings.Finding(KIND, fix_loop.fix_cycle.DEVKIT, line) for line in owed))
    filed = [f"{host} -- filed: {line.split(' -- ')[0]}" for line in owed]
    keep = {f"{KIND}: {line}" for line in owed}
    return filed + fix_elevated.retire(ctx, host, keep, kind=KIND)
