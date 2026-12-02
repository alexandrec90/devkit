"""A fixer's tree's database, started where its checkout runs it, before the session opens.

`worktree_env.seed_env` gives a linked tree a copy of its checkout's `.env`, ports and
all, so the tree's `DATABASE_URL` names the database the *checkout's* stack publishes.
Nothing made that stack run. On a PC where it was down, d2-trader's fixer had its first
test run end "connection timeout", found that `worktree.py provision` sets up no
database, and started a throwaway `postgres:18` on a port of its own by hand
(f9ad1eed) -- a second database, empty, that nothing cleans up.

So before a session opens, the URL's port is probed, and only when it is local and
nothing answers is the checkout's own compose service that publishes it started: in the
checkout's directory, so compose reads the checkout's `.env` and project name and the
service is the one that checkout already owns -- no new stack, no new volume. `up -d`
only ever creates or starts; nothing here stops or removes anything. A URL naming a
remote host, a port something already answers on, or a tree with no `.env` is left
alone. What could not be started is a note for the fixer's prompt, never a refusal.

Tested in `tests/test_tree_database.py`.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sweep
import worktree_env

URL_KEY = "DATABASE_URL"
# Hosts that mean "this PC", the only ones a local stack can be what answers.
ANY_ADDRESS = "0.0.0.0"  # noqa: S104 - a URL's host compared against, never bound
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", ANY_ADDRESS, "::1"})
PROBE_TIMEOUT = 2.0
CONFIG_TIMEOUT = 60.0
# `--wait` returns once the service's healthcheck passes; a cold image pull is the
# slow case this bounds.
UP_TIMEOUT = 300.0


def dotenv_value(text: str, key: str) -> str:
    """`key`'s value in a dotenv text, unquoted, the last assignment winning; "" when absent."""
    value = ""
    for raw in text.splitlines():
        line = raw.strip().removeprefix("export ").lstrip()
        name, sep, rest = line.partition("=")
        if sep and not line.startswith("#") and name.strip() == key:
            value = rest.strip().strip("\"'")
    return value


def local_port(url: str) -> tuple[str, int] | None:
    """`(host, port)` when `url` names a port on this PC, else None."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    if host not in LOCAL_HOSTS or port is None:
        return None
    return host, port


def answers(host: str, port: int, timeout: float = PROBE_TIMEOUT) -> bool:
    """Whether anything accepts a TCP connection at `host:port`."""
    target = "127.0.0.1" if host == ANY_ADDRESS else host
    try:
        with socket.create_connection((target, port), timeout=timeout):
            return True
    except OSError:
        return False


def publishing_service(config: Mapping[str, object], port: int) -> str:
    """The service in a resolved compose config (`config --format json`) that publishes
    `port` on the host; "" when none does."""
    services = config.get("services")
    if not isinstance(services, dict):
        return ""
    for name, spec in services.items():
        ports = spec.get("ports") if isinstance(spec, dict) else None
        for entry in ports if isinstance(ports, list) else ():
            if isinstance(entry, dict) and str(entry.get("published", "")) == str(port):
                return str(name)
    return ""


def ensure(
    tree: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]] = sweep.run_bounded,
    probe: Callable[[str, int], bool] = answers,
) -> list[str]:
    """Start the checkout's service behind the tree's local `DATABASE_URL` when nothing
    answers there; the notes to print, empty when there was nothing to do."""
    try:
        text = (tree / worktree_env.ENV_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    target = local_port(dotenv_value(text, URL_KEY))
    if target is None or probe(*target):
        return []
    host, port = target
    where = f"nothing answers at {host}:{port}, the tree's {URL_KEY}"
    checkout = worktree_env.checkout_of(tree)
    if checkout is None or not worktree_env.has_compose_file(checkout):
        return [f"{where}, and no checkout stack publishes it: start that database first"]
    config = runner(
        ["docker", "compose", "config", "--format", "json"], CONFIG_TIMEOUT, cwd=str(checkout)
    )
    service = ""
    if config.returncode == 0:
        try:
            parsed = json.loads(config.stdout)
        except ValueError:
            parsed = {}
        service = publishing_service(parsed, port) if isinstance(parsed, dict) else ""
    if not service:
        said = worktree_env.last_said(config.stderr, config.stdout) if config.returncode else ""
        why = f": {said}" if said else ""
        return [f"{where}, and {checkout.name}'s compose publishes no service on {port}{why}"]
    up = runner(["docker", "compose", "up", "-d", "--wait", service], UP_TIMEOUT, cwd=str(checkout))
    if up.returncode == 0:
        return [f"started {checkout.name}'s compose service `{service}`: {where}"]
    said = worktree_env.last_said(up.stderr, up.stdout)
    return [f"could not start {checkout.name}'s compose service `{service}` ({where}): {said}"]
