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


# How `offline_step`'s remedy names the PCs it waits for, and a fixer's blocker that
# borrowed the wording ("power on desktop-b9fc8vp and let it rejoin the tailnet (or ...").
POWER_ON = re.compile(r"power on (?P<hosts>.+?) and let (?:it|them) rejoin the tailnet")
NAMED = re.compile(r"\s*(?P<name>[^\s,()]+)(?:\s*\([^)]*\))?\s*")


def named_down(step: str) -> list[str]:
    """The PCs a "power on ... and let it rejoin the tailnet" step waits for, else []."""
    found = POWER_ON.search(step)
    if not found:
        return []
    names = [NAMED.fullmatch(part) for part in found["hosts"].split(",")]
    return [m["name"] for m in names if m] if all(names) else []


def online_hosts(status_json: str) -> set[str]:
    """Each host `tailscale status --json` says is online, this one included, lower-cased,
    with each online address beside it."""
    try:
        status = json.loads(status_json)
    except ValueError:
        return set()
    if not isinstance(status, dict):
        return set()
    nodes = [status.get("Self"), *(status.get("Peer") or {}).values()]
    up: set[str] = set()
    for index, node in enumerate(nodes):
        if not isinstance(node, dict) or not (index == 0 or node.get("Online")):
            continue
        if name := node.get("HostName"):
            up.add(str(name).lower())
        up.update(str(ip) for ip in node.get("TailscaleIPs") or [])
    return up


def presence(status_json: str, host: str) -> bool | None:
    """Whether `host` is online by `tailscale status --json`: None when the status cannot
    be read or names no node by that host name, which says nothing either way."""
    try:
        status = json.loads(status_json)
    except ValueError:
        return None
    if not isinstance(status, dict):
        return None
    want = host.strip().lower()
    nodes = [status.get("Self"), *(status.get("Peer") or {}).values()]
    for index, node in enumerate(nodes):
        if isinstance(node, dict) and str(node.get("HostName") or "").lower() == want:
            return index == 0 or bool(node.get("Online"))
    return None


def is_off(status_json: str, host: str) -> bool:
    """Whether `host` is a peer `tailscale status --json` says is offline, read on a
    machine that is itself connected: a stopped Tailscale lists every peer as offline.
    A reinstalled PC can be two nodes by one name, and is off only when both are."""
    if presence(status_json, host) is not False or host.lower() in online_hosts(status_json):
        return False
    return bool((json.loads(status_json).get("Self") or {}).get("Online"))


def back_online(step: str, status_json: str) -> list[str]:
    """The PCs `step` waits for, when every one is online now (`online_hosts`); else [].

    An offline peer's step awaits a person, and nothing else ever retired it: on
    2026-12-11 desktop-b9fc8vp had answered the fleet audit over the tailnet while two
    of desktop-ml5f3pj's findings still told the person to power it on."""
    names = named_down(step)
    up = online_hosts(status_json) if names else set()
    return names if names and all(name.lower() in up for name in names) else []


def status(run: Runner = _spawn) -> str:
    """`tailscale status --json`, or "" when it cannot be read."""
    code, out = run(["tailscale", "status", "--json"], TIMEOUT)
    return out if code == 0 else ""
