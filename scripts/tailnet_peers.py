#!/usr/bin/env python3
"""Which tailnet peers a failure's text names that Tailscale says are offline.

A collector's health check that fails because a job cannot reach another PC -- ibkr_trader's
`social` job writing to an S3 endpoint on desktop-b9fc8vp, `100.76.121.58`, while that PC
was off -- is no defect a fixer can reach: the remedy is the PC coming back, or a person
retiring it. Without saying so, `fix_loop.collector_findings` filed it as an ordinary group,
and every retirement of that group was followed by a new one and another fixer (30c7c9d5).
`offline_step` turns such a failure into a `harness_triage.PERSON_STEP` remedy, which makes
its group await a person instead.

Only an address in Tailscale's CGNAT range is looked up, and only when the text names one,
so a failure about anything else costs nothing. Every way the lookup can fail -- no
Tailscale, a non-zero exit, output that is not its JSON -- answers "", which leaves the
finding exactly as it was before this existed.

Stdlib plus `sweep`, for the spawn flag. Tested in `tests/test_tailnet_peers.py`.
"""

from __future__ import annotations

import ipaddress
import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sweep

# Tailscale hands every node an address in 100.64.0.0/10 (RFC 6598's shared space).
TAILNET = ipaddress.ip_network("100.64.0.0/10")
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
TIMEOUT = 15

Runner = Callable[[Sequence[str], int], tuple[int, str]]


def tailnet_addresses(text: str) -> set[str]:
    """The IPv4 addresses in `text` that fall in Tailscale's range."""
    found: set[str] = set()
    for raw in IPV4.findall(text):
        try:
            if ipaddress.ip_address(raw) in TAILNET:
                found.add(raw)
        except ValueError:
            continue
    return found


def offline_peers(status_json: str, addresses: set[str]) -> list[str]:
    """`<host> (<ip>)` for each peer in `tailscale status --json` that is offline and holds
    one of `addresses`, sorted so the same outage words its step the same every time."""
    try:
        peers = (json.loads(status_json).get("Peer") or {}).values()
    except (ValueError, AttributeError):
        return []
    down: set[str] = set()
    for peer in peers:
        if not isinstance(peer, dict) or peer.get("Online"):
            continue
        for ip in peer.get("TailscaleIPs") or []:
            if ip in addresses:
                down.add(f"{peer.get('HostName') or ip} ({ip})")
    return sorted(down)


def _spawn(argv: Sequence[str], timeout: int) -> tuple[int, str]:
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            creationflags=sweep.NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""
    return done.returncode, done.stdout


def offline_step(text: str, run: Runner = _spawn) -> str:
    """The step a person takes for a failure naming an offline tailnet peer, else ""."""
    addresses = tailnet_addresses(text)
    if not addresses:
        return ""
    code, out = run(["tailscale", "status", "--json"], TIMEOUT)
    if code != 0:
        return ""
    down = offline_peers(out, addresses)
    if not down:
        return ""
    return (
        f"power on {', '.join(down)} and let it rejoin the tailnet, or retire it and point "
        "the job elsewhere"
    )
