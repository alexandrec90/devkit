"""Tell the owner something: one push that reaches their phone and their workstation.

Every app that alerts a person sends through here, so every alert lands on the same
two devices and no app carries a channel of its own. The route is one ntfy topic:

    notify(title, message)  ->  ntfy topic  ->  the phone's ntfy app
                                            ->  devkit's `devkit-notify` job on the
                                                workstation, which shows a Windows toast

The second leg is devkit's (`scripts/notify-listen.py`), because an app usually sends
from a Linux container, or from the worker PC, and neither can raise a toast on the
desk a person sits at. Sending to the topic is the one thing that works from anywhere.

**The topic is the machine's, not the app's.** It is read from `DEVKIT_NTFY_TOPIC` (and
the server from `DEVKIT_NTFY_SERVER`, `https://ntfy.sh` when unset), set once per PC as
a user environment variable, never in a repo or an app's `.env`. A container gets it
from its compose file passing the variable through:

    environment:
      DEVKIT_NTFY_TOPIC: ${DEVKIT_NTFY_TOPIC:-}

On Windows a process started before the variable was set reads it from the user's
registry hive instead, so a resident job need not be restarted to find it. Off Windows,
and in a container, the environment is the only source.

**Anyone who knows the topic can read it and post to it** on the public server, so an
alert carries nothing account-shaped: no account id, no balance, no credential.

**Never raises.** An alert that fails to send must not turn the failure it reports into
a second, louder one, so every error is logged (`logging`, this module's name) and
answered with `False`.

Vendored by devkit's `notify` gate: a project with `[notify] enabled = true` in its
`.devkit.toml` holds this file in its `[paths] app` package, byte-identical to devkit's
`scripts/devkit_notify.py`. Change it there. Standard library only, so it imports in any
project and in any interpreter. Tested in `scripts/hooks/tests/test_devkit_notify.py`,
which is vendored beside it.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Protocol
from urllib.parse import urlsplit

TOPIC_ENV = "DEVKIT_NTFY_TOPIC"
SERVER_ENV = "DEVKIT_NTFY_SERVER"
DEFAULT_SERVER = "https://ntfy.sh"

# ntfy's priority scale. A name it does not know is the default, never an error.
PRIORITIES: Mapping[str, int] = {"min": 1, "low": 2, "default": 3, "high": 4, "max": 5}

TIMEOUT_SECONDS = 15.0

log = logging.getLogger(__name__)


class _Response(Protocol):
    status: int

    def read(self) -> bytes: ...


class _Connection(Protocol):
    def request(
        self, method: str, url: str, body: bytes | None = None, headers: Mapping[str, str] = ...
    ) -> None: ...

    def getresponse(self) -> _Response: ...

    def close(self) -> None: ...


Connect = Callable[[str, str, float], _Connection]


def connect(scheme: str, netloc: str, timeout: float) -> _Connection:
    """An HTTP(S) connection to `netloc`; the scheme was checked by the caller."""
    if scheme == "http":
        return http.client.HTTPConnection(netloc, timeout=timeout)
    return http.client.HTTPSConnection(netloc, timeout=timeout)


def user_environment(name: str) -> str:
    """`name` from the user's persistent environment (`HKCU\\Environment`); "" anywhere
    else, or when it is not set there.

    A process inherits its environment when it starts, so one started before the
    variable was set -- a resident job, a gateway, a shell -- does not see it in
    `os.environ` until it is restarted. The registry is where it was written.
    """
    if sys.platform != "win32":
        return ""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _kind = winreg.QueryValueEx(key, name)
    except OSError:
        return ""
    return value.strip() if isinstance(value, str) else ""


def setting(name: str, environ: Mapping[str, str] | None = None) -> str:
    """`name` from the process environment, else from the user's; "" when neither has it."""
    found = (os.environ if environ is None else environ).get(name, "").strip()
    return found or user_environment(name)


def payload(
    topic: str,
    title: str,
    message: str,
    *,
    priority: str = "default",
    click: str | None = None,
    tags: Sequence[str] = (),
) -> dict[str, object]:
    """The JSON body ntfy publishes from.

    JSON rather than headers because a header is Latin-1: an em dash or an emoji in a
    title is mangled or refused as a header, and survives untouched in a JSON string.
    """
    body: dict[str, object] = {
        "topic": topic,
        "title": title,
        "message": message,
        "priority": PRIORITIES.get(priority, PRIORITIES["default"]),
    }
    if click:
        body["click"] = click
    if tags:
        body["tags"] = list(tags)
    return body


def notify(
    title: str,
    message: str,
    *,
    priority: str = "default",
    click: str | None = None,
    tags: Sequence[str] = (),
    opener: Connect = connect,
) -> bool:
    """Push one alert to the owner's devices. Returns whether ntfy accepted it.

    `priority` is one of `PRIORITIES`; `click` a URL the phone opens when the alert is
    tapped; `tags` ntfy tags, which its app shows as emoji when they name one.
    """
    topic = setting(TOPIC_ENV)
    if not topic:
        log.warning("alert not sent: %s is not set on this machine (%s)", TOPIC_ENV, title)
        return False
    server = setting(SERVER_ENV) or DEFAULT_SERVER
    parts = urlsplit(server)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        log.warning("alert not sent: %s=%r is not an http(s) URL (%s)", SERVER_ENV, server, title)
        return False
    body = payload(topic, title, message, priority=priority, click=click, tags=tags)
    path = parts.path.rstrip("/") or "/"
    try:
        connection = opener(parts.scheme, parts.netloc, TIMEOUT_SECONDS)
        try:
            connection.request(
                "POST",
                path,
                body=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            response.read()
        finally:
            connection.close()
    except (OSError, http.client.HTTPException) as exc:
        log.warning("alert not sent: %s: %s (%s)", type(exc).__name__, exc, title)
        return False
    if not 200 <= response.status < 300:
        log.warning("alert not sent: %s answered %s (%s)", parts.netloc, response.status, title)
        return False
    return True
