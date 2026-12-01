"""Tests for `devkit_notify.py`, the one sender every app's alerts go through.

Vendored with it through the `notify` gate, so it runs in every project that turns
`[notify] enabled` on -- where the module sits in the project's `[paths] app` package,
not in `scripts/`. It is found there through the project's own `.devkit.toml`, as the
pull placed it. Nothing here reaches a network or reads this machine's real topic: the
connection is injected, and `setting` is replaced per test.
"""

import json
import logging

import pytest
from conftest import REPO_ROOT, load_module

harness_config = load_module("scripts/hooks/harness_config.py")
APP_DIR = harness_config.load(REPO_ROOT).app_dir.replace("\\", "/").rstrip("/")
devkit_notify = load_module(f"{APP_DIR}/devkit_notify.py")


class FakeResponse:
    def __init__(self, status):
        self.status = status

    def read(self):
        return b"{}"


class FakeConnection:
    def __init__(self, status=200, error=None):
        self.status = status
        self.error = error
        self.sent = []
        self.closed = False

    def request(self, method, url, body=None, headers=None):
        if self.error is not None:
            raise self.error
        self.sent.append((method, url, body, dict(headers or {})))

    def getresponse(self):
        return FakeResponse(self.status)

    def close(self):
        self.closed = True


def opener_for(connection, seen=None):
    def opener(scheme, netloc, timeout):
        if seen is not None:
            seen.append((scheme, netloc, timeout))
        return connection

    return opener


def never(*_args):
    raise AssertionError("connected when it should not have")


@pytest.fixture
def machine(monkeypatch):
    """Sets what this machine's environment holds, for the test only."""

    def configure(**values):
        monkeypatch.setattr(
            devkit_notify, "setting", lambda name, environ=None: values.get(name, "")
        )

    configure(DEVKIT_NTFY_TOPIC="a-topic")
    return configure


def test_an_alert_is_published_as_json_to_the_servers_root(machine):
    connection = FakeConnection()
    seen = []
    sent = devkit_notify.notify(
        "Gateway down",
        "Log in again",
        priority="high",
        click="https://example.test/x",
        tags=("warning",),
        opener=opener_for(connection, seen),
    )
    assert sent is True
    assert seen == [("https", "ntfy.sh", devkit_notify.TIMEOUT_SECONDS)]
    ((method, url, body, headers),) = connection.sent
    assert (method, url) == ("POST", "/")
    assert headers["Content-Type"] == "application/json"
    assert json.loads(body) == {
        "topic": "a-topic",
        "title": "Gateway down",
        "message": "Log in again",
        "priority": 4,
        "click": "https://example.test/x",
        "tags": ["warning"],
    }
    assert connection.closed


def test_text_a_header_could_not_carry_survives_in_the_body(machine):
    """A title is a header in ntfy's other API, and a header is Latin-1."""
    connection = FakeConnection()
    title = "IPO \N{EM DASH} Anthropic \N{ROCKET}"
    devkit_notify.notify(title, "x", opener=opener_for(connection))
    assert json.loads(connection.sent[0][2])["title"] == title


def test_a_server_of_its_own_is_honoured_with_its_path(machine):
    machine(DEVKIT_NTFY_TOPIC="a-topic", DEVKIT_NTFY_SERVER="http://ntfy.lan:8080/base/")
    connection = FakeConnection()
    seen = []
    assert devkit_notify.notify("t", "m", opener=opener_for(connection, seen))
    assert seen[0][:2] == ("http", "ntfy.lan:8080")
    assert connection.sent[0][1] == "/base"


def test_no_topic_sends_nothing_and_says_why(machine, caplog):
    caplog.set_level(logging.WARNING)
    machine()
    assert devkit_notify.notify("t", "m", opener=never) is False
    assert "DEVKIT_NTFY_TOPIC is not set" in caplog.text


def test_a_server_that_is_not_http_is_refused(machine, caplog):
    caplog.set_level(logging.WARNING)
    machine(DEVKIT_NTFY_TOPIC="a-topic", DEVKIT_NTFY_SERVER="file:///etc/passwd")
    assert devkit_notify.notify("t", "m", opener=never) is False
    assert "not an http(s) URL" in caplog.text


@pytest.mark.parametrize(
    "error",
    [OSError("unreachable"), TimeoutError("slow"), devkit_notify.http.client.BadStatusLine("x")],
    ids=["os", "timeout", "http"],
)
def test_a_failed_send_never_raises(machine, error, caplog):
    caplog.set_level(logging.WARNING)
    connection = FakeConnection(error=error)
    assert devkit_notify.notify("t", "m", opener=opener_for(connection)) is False
    assert connection.closed
    assert "alert not sent" in caplog.text


def test_a_connection_that_cannot_be_opened_never_raises(machine):
    def refuse(*_args):
        raise OSError("no route")

    assert devkit_notify.notify("t", "m", opener=refuse) is False


def test_a_refusal_from_the_server_is_not_a_send(machine, caplog):
    caplog.set_level(logging.WARNING)
    connection = FakeConnection(status=429)
    assert devkit_notify.notify("t", "m", opener=opener_for(connection)) is False
    assert "429" in caplog.text


def test_an_unknown_priority_is_the_default():
    assert devkit_notify.payload("t", "a", "b", priority="urgent")["priority"] == 3


def test_optional_fields_are_left_out_when_unset():
    assert set(devkit_notify.payload("t", "a", "b")) == {"topic", "title", "message", "priority"}


def test_the_process_environment_wins_over_the_users(monkeypatch):
    monkeypatch.setattr(devkit_notify, "user_environment", lambda name: "from-registry")
    assert devkit_notify.setting("X", {"X": " from-env "}) == "from-env"
    assert devkit_notify.setting("X", {}) == "from-registry"
    assert devkit_notify.setting("X", {"X": "  "}) == "from-registry"


def test_the_users_environment_is_empty_off_windows(monkeypatch):
    monkeypatch.setattr(devkit_notify.sys, "platform", "linux")
    assert devkit_notify.user_environment("DEVKIT_NTFY_TOPIC") == ""


def test_the_real_connector_picks_the_scheme():
    plain = devkit_notify.connect("http", "example.test:80", 1.0)
    secure = devkit_notify.connect("https", "example.test", 1.0)
    assert type(plain) is devkit_notify.http.client.HTTPConnection
    assert type(secure) is devkit_notify.http.client.HTTPSConnection
