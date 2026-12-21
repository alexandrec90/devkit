"""Measure for checks/stand-downs-named.toml: is any job stood down past the limit, or for
an unrecorded time, left out of this PC's scheduler report?

devkit #1200 promised that a job `harness-switch.py --off` stood down more than
`STAND_DOWN_LIMIT` ago is reported by `schedule_health.report` (and so by the fix pass).
On desktop-900mt6f on 2026-12-21, three jobs stood down on 2026-11-30 read as healthy:
the ledger carried no `since`, and a save by the code before #1200 had moved its mtime,
from which they were dated, to that morning.

Reads this PC's own ledger and runs the real report, printing:

- `stood_down_disabled`: ledger jobs the scheduler holds disabled;
- `stood_down_unconfigured`: those of them whose `projects.toml` setting is unset, so
  that the README has the job stood down (`schedule_health.NEEDS_SETTING`);
- `silent_overdue`: the rest that are undated in the ledger file, or dated more than the
  limit ago, and that no report line names.

Run with devkit's checkout as `{checkout}`; stdlib only, like the modules it imports.
"""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path


def silent(
    names: list[str], since: dict[str, str], lines: list[str], now: _dt.datetime, limit
) -> list[str]:
    """The jobs in `names` that are undated or older than `limit`, named by no line."""
    found = []
    for name in names:
        try:
            when = _dt.datetime.fromisoformat(since[name])
        except (KeyError, ValueError):
            when = None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=_dt.UTC)
        late = when is None or now - when > limit
        if late and not any(line.startswith(f"{name}:") for line in lines):
            found.append(name)
    return found


def main(checkout: Path) -> int:
    sys.path.insert(0, str(checkout / "scripts"))
    import harness_state
    import schedule_health

    ledger = harness_state.LEDGER
    try:
        raw = json.loads(ledger.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    recorded = raw.get("since") if isinstance(raw, dict) else None
    recorded = recorded if isinstance(recorded, dict) else {}
    disabled = {job.name for job in schedule_health.query() if not job.enabled}
    names = [name for name in harness_state.Ledger.load(ledger).jobs if name in disabled]
    idle = schedule_health.without_setting(checkout)
    lines = schedule_health.report()
    now = _dt.datetime.now(_dt.UTC)
    judged = [name for name in names if name not in idle]
    quiet = silent(judged, recorded, lines, now, harness_state.STAND_DOWN_LIMIT)
    print(f"stood_down_disabled = {len(names)}")
    print(f"stood_down_unconfigured = {len(names) - len(judged)}")
    print(f"silent_overdue = {len(quiet)}")
    for name in quiet:
        print(f"# silent: {name}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parents[1]))
