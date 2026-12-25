"""Tests for scripts/tailnet_peers.py: naming the offline tailnet peer a failure is about."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import tailnet_peers

STATUS = json.dumps(
    {
        "Self": {"HostName": "DESKTOP-ML5F3PJ", "TailscaleIPs": ["100.70.1.2"], "Online": True},
        "Peer": {
            "k1": {
                "HostName": "desktop-b9fc8vp",
                "TailscaleIPs": ["100.76.121.58", "fd7a:115c::1"],
                "Online": False,
            },
            "k2": {"HostName": "desktop-900mt6f", "TailscaleIPs": ["100.99.0.7"], "Online": True},
            "k3": "not a peer",
        },
    }
)
SAID = (
    'EndpointConnectionError: Could not connect to the endpoint URL: "http://100.76.121.58:9000/"'
)


def runner(code=0, out=STATUS):
    calls: list = []

    def run(argv, timeout):
        calls.append((list(argv), timeout))
        return code, out

    run.calls = calls
    return run


def test_only_addresses_in_the_tailnet_range_are_picked_out():
    text = "10.0.0.1 100.63.255.255 100.64.0.1 100.127.255.254 100.128.0.1 1.100.76.121.58"
    assert tailnet_peers.tailnet_addresses(text) == {"100.64.0.1", "100.127.255.254"}
    assert tailnet_peers.tailnet_addresses("999.76.121.58 and 100.76.121.580") == set()


def test_an_offline_peer_named_by_the_failure_is_a_persons_step():
    run = runner()
    step = tailnet_peers.offline_step(SAID, run)
    assert step.startswith("power on desktop-b9fc8vp (100.76.121.58) and let it rejoin")
    assert run.calls == [(["tailscale", "status", "--json"], tailnet_peers.TIMEOUT)]


def test_an_online_peer_or_an_unknown_address_is_no_step():
    assert tailnet_peers.offline_step("cannot reach 100.99.0.7", runner()) == ""
    assert tailnet_peers.offline_step("cannot reach 100.88.8.8", runner()) == ""


def test_text_naming_no_tailnet_address_never_asks_tailscale():
    run = runner()
    assert tailnet_peers.offline_step("Name or service not known", run) == ""
    assert run.calls == []


def test_every_failed_lookup_is_no_step():
    assert tailnet_peers.offline_step(SAID, runner(code=1)) == ""
    assert tailnet_peers.offline_step(SAID, runner(out="not json")) == ""
    assert tailnet_peers.offline_step(SAID, runner(out="[]")) == ""
    assert tailnet_peers.offline_step(SAID, runner(out=json.dumps({"Peer": None}))) == ""


def test_the_step_is_worded_the_same_whatever_order_the_peers_come_in():
    two = json.dumps(
        {
            "Peer": {
                "b": {"HostName": "zeta", "TailscaleIPs": ["100.64.0.9"], "Online": False},
                "a": {"HostName": "alpha", "TailscaleIPs": ["100.64.0.8"], "Online": False},
                "c": {"TailscaleIPs": ["100.64.0.7"], "Online": False},
            }
        }
    )
    assert tailnet_peers.offline_peers(two, {"100.64.0.9", "100.64.0.8", "100.64.0.7"}) == [
        "100.64.0.7 (100.64.0.7)",
        "alpha (100.64.0.8)",
        "zeta (100.64.0.9)",
    ]


def test_the_default_runner_answers_a_missing_program_with_a_code(monkeypatch):
    def missing(*_a, **_kw):
        raise FileNotFoundError("tailscale")

    monkeypatch.setattr(tailnet_peers.subprocess, "run", missing)
    assert tailnet_peers._spawn(["tailscale"], 1) == (127, "")
    assert tailnet_peers.offline_step(SAID) == ""


BACK = STATUS.replace('"Online": false', '"Online": true')


def test_a_host_is_off_only_as_read_from_a_connected_machine():
    assert tailnet_peers.is_off(STATUS, "DESKTOP-B9FC8VP")
    assert not tailnet_peers.is_off(STATUS, "desktop-900mt6f"), "online"
    assert not tailnet_peers.is_off(STATUS, "desktop-ml5f3pj"), "this machine"
    assert not tailnet_peers.is_off(STATUS, "pc-never-seen")
    assert not tailnet_peers.is_off("", "desktop-b9fc8vp")
    stopped = json.loads(STATUS)
    stopped["Self"]["Online"] = False
    assert not tailnet_peers.is_off(json.dumps(stopped), "desktop-b9fc8vp")
    twice = json.loads(STATUS)
    twice["Peer"]["k4"] = {"HostName": "desktop-b9fc8vp", "Online": True}
    assert not tailnet_peers.is_off(json.dumps(twice), "desktop-b9fc8vp"), "reinstalled"


STEP = tailnet_peers.offline_step(SAID, runner())
BLOCKER = (
    "power on desktop-b9fc8vp and let it rejoin the tailnet (or decide to retire it, after "
    "copying its volumes to DESKTOP-ML5F3PJ)"
)


def test_a_power_on_step_names_the_pcs_it_waits_for():
    assert STEP.startswith("power on desktop-b9fc8vp (100.76.121.58)")
    assert tailnet_peers.named_down(STEP) == ["desktop-b9fc8vp"]
    assert tailnet_peers.named_down(BLOCKER) == ["desktop-b9fc8vp"], "a fixer's own wording"
    two = "power on a (100.64.0.1), b (100.64.0.2) and let it rejoin the tailnet"
    assert tailnet_peers.named_down(two) == ["a", "b"]
    assert tailnet_peers.named_down("start Docker Desktop") == []


def test_a_step_is_taken_once_every_pc_it_names_is_online_again():
    """2026-12-11: desktop-b9fc8vp answered the fleet audit over the tailnet while two
    findings still told the person to power it on."""
    assert tailnet_peers.back_online(STEP, STATUS) == [], "still off"
    assert tailnet_peers.back_online(STEP, BACK) == ["desktop-b9fc8vp"]
    assert tailnet_peers.back_online(BLOCKER, BACK) == ["desktop-b9fc8vp"]
    named_self = "power on DESKTOP-ML5F3PJ and let it rejoin the tailnet"
    assert tailnet_peers.back_online(named_self, STATUS) == ["DESKTOP-ML5F3PJ"]
    both = "power on desktop-b9fc8vp, desktop-900mt6f and let it rejoin the tailnet"
    assert tailnet_peers.back_online(both, STATUS) == [], "one still off"


def test_online_hosts_lists_self_and_online_peers_with_their_addresses():
    up = tailnet_peers.online_hosts(STATUS)
    assert up == {"desktop-ml5f3pj", "100.70.1.2", "desktop-900mt6f", "100.99.0.7"}
    assert "desktop-b9fc8vp" not in up, "an offline peer is not up"
    assert tailnet_peers.online_hosts("not json") == set()
    assert tailnet_peers.online_hosts("[]") == set()
    assert tailnet_peers.online_hosts('{"Self": null, "Peer": null}') == set()


def test_presence_says_on_off_or_nothing():
    assert tailnet_peers.presence(STATUS, "desktop-900mt6f") is True
    assert tailnet_peers.presence(STATUS, "DESKTOP-B9FC8VP") is False
    assert tailnet_peers.presence(STATUS, "desktop-ml5f3pj") is True, "self is always on"
    assert tailnet_peers.presence(STATUS, "pc-never-seen") is None
    assert tailnet_peers.presence("", "desktop-900mt6f") is None
    assert tailnet_peers.presence("[]", "desktop-900mt6f") is None


def test_an_unreadable_status_takes_no_step():
    assert tailnet_peers.back_online(STEP, "") == []
    assert tailnet_peers.back_online(STEP, "[]") == []
    assert tailnet_peers.status(runner(code=1)) == ""
    assert tailnet_peers.status(runner()) == STATUS
