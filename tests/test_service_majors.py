"""`scripts/service_majors.py`: which compose services have a newer major out.

The tags are the shapes the registered projects pinned on 2026-12-23.
"""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import service_majors as sm

NOW = _dt.datetime(2026, 12, 23, 12, 0, tzinfo=_dt.UTC)
TIMESCALE = "timescale/timescaledb"


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("postgres:18", ("postgres", "18")),
        ("docker.io/valkey/valkey:9@sha256:3add", ("docker.io/valkey/valkey", "9")),
        ("localhost:5000/app", ("localhost:5000/app", "")),
        ("ghcr.io/x/y@sha256:f34d", ("ghcr.io/x/y", "")),
    ],
)
def test_an_image_is_its_name_and_its_tag(ref, expected):
    assert sm.split_image(ref) == expected


def test_a_tags_shape_majors_and_label():
    assert sm.skeleton("2.17.2-pg16") == sm.skeleton("2.25.0-pg18") == "#-pg#"
    assert sm.skeleton("2.25.0-pg18-oss") != "#-pg#"
    assert sm.majors("2.17.2-pg16") == (2, 16) and sm.majors("latest") == ()
    assert sm.label("2.17.2-pg16") == "2-pg16" and sm.label("35.0.4-apache") == "35-apache"


@pytest.mark.parametrize(
    ("tag", "tags", "expected"),
    [
        ("16", ["16", "17", "17.2", "18", "18.1", "19beta1"], "18"),
        # 18 has had no release after its first.
        ("16", ["16", "17", "17.2", "18", "18.0"], "17"),
        ("7-alpine", ["7-alpine", "8-alpine", "8", "8.2.1"], "8-alpine"),
        (
            "2.17.2-pg16",
            ["2.17.2-pg16", "2.25.0-pg17", "2.25.0-pg18", "2.26.0-pg16"],
            "2.25.0-pg18",
        ),
        # A newer app on an older Postgres is no way forward.
        ("2.17.2-pg16", ["3.0.1-pg15", "3.0.1"], ""),
        ("v3.4.2", ["v3.9.0", "4.0.1"], ""),
        ("2026.11.0", ["2026.12.1", "2027.1.1"], "2027.1.1"),
        ("12.4", ["12.5", "20261214.5"], ""),
        ("stable", ["9.1"], ""),
        ("3.0-rc1", ["4.0-rc2"], ""),
        ("18", [], ""),
    ],
)
def test_the_newest_settled_major_of_the_same_shape(tag, tags, expected):
    assert sm.newer_major(tag, tags) == expected


def test_a_major_settles_with_a_release_after_its_first():
    assert sm.settled(18, ["18", "18.0", "18.1"])
    assert not sm.settled(18, ["18", "18.0", "18.0.0", "18.1-rc1", "17.4"])


COMPOSE = """services:
  db:
    image: timescale/timescaledb:2.17.2-pg16  # pinned
  copy:
    image: "timescale/timescaledb:2.17.2-pg16"
  web:
    image: node:22-alpine
  mine:
    image: ${APP_IMAGE:-app:1}
  loose:
    image: ghcr.io/gnzsnz/ib-gateway:stable
  photos:
    image: ghcr.io/immich-app/postgres:14-vectorchord0.4.3
"""


def test_the_services_are_the_versioned_images_nothing_else_moves():
    config = 'ignore:\n  - dependency-name: "*"\n  - dependency-name: "*immich-app/postgres"\n'
    files = {"docker-compose.yml": COMPOSE, "docs/notes.yml": COMPOSE}
    assert sm.services(files, config) == [
        sm.Service(TIMESCALE, "2.17.2-pg16", "docker-compose.yml"),
        # The default of its variable, which is what runs with nothing set.
        sm.Service("app", "1", "docker-compose.yml"),
    ]
    assert len(sm.services(files)) == 3, "Immich's is left out by the config alone"
    assert sm.ignored(None) == [] and sm.ignored(config) == ["*immich-app/postgres"]


def test_a_workflows_service_is_read_and_one_compose_pins_too_is_the_compose_files():
    """Six projects' workflows pinned database images nothing read (2026-12-27)."""
    job = "    services:\n      db:\n        image: mirror.gcr.io/library/postgres:16\n"
    workflow = ".github/workflows/pr-gate.yml"
    assert sm.services({"docs/pr-gate.yml": job}) == []
    (alone,) = sm.services({workflow: job})
    assert alone == sm.Service("mirror.gcr.io/library/postgres", "16", workflow)
    (shared,) = sm.services({workflow: job, "compose.yaml": "    image: postgres:16\n"})
    assert shared == sm.Service("postgres", "16", "compose.yaml")
    assert sm.repository(alone.name) == sm.repository("postgres"), "the mirror is Docker Hub's"


def test_a_running_image_is_outdated_by_a_major_of_its_own_shape():
    pinned = [
        sm.Service("postgres", "18", "compose.yaml"),
        sm.Service(TIMESCALE, "2.32.3-pg18", ""),
    ]
    assert sm.outdated("postgres:16", pinned) == "postgres:18"
    assert sm.outdated(f"{TIMESCALE}:2.17.2-pg16", pinned) == f"{TIMESCALE}:2.32.3-pg18"
    for current in ("postgres:18", "postgres:19", "postgres:16-alpine", "redis:7", "postgres"):
        assert sm.outdated(current, pinned) == ""


def test_a_compose_file_is_known_by_its_name():
    assert sm.is_compose("stacks/ai/compose.yaml") and sm.is_compose("docker-compose.override.yml")
    assert not sm.is_compose("composer.json") and not sm.is_compose("app/config.yml")


# --- the registry --------------------------------------------------------------------


def test_an_image_name_resolves_as_docker_does():
    assert sm.repository("postgres") == (sm.DOCKER_HUB, "library/postgres")
    assert sm.repository(TIMESCALE) == (sm.DOCKER_HUB, TIMESCALE)
    assert sm.repository("docker.io/valkey/valkey") == (sm.DOCKER_HUB, "valkey/valkey")
    assert sm.repository("ghcr.io/a/b") == ("ghcr.io", "a/b")


CHALLENGE = 'Bearer realm="https://auth.example/token",service="r",scope="repository:x:pull"'


def registry(pages: list[list[str]], asked: list[str] | None = None, status: int = 200):
    """A registry that wants a token and serves `pages` behind it."""

    def get(url, headers):
        if asked is not None:
            asked.append(url)
        if url.startswith("https://auth.example/token?"):
            return 200, {}, json.dumps({"token": "t"}).encode()
        if headers.get("Authorization") != "Bearer t":
            return 401, {"Www-Authenticate": CHALLENGE}, b""
        page = int(url.rsplit("p=", 1)[1]) if "p=" in url else 0
        more = page + 1 < len(pages)
        said = {"Link": f'</v2/x/tags/list?p={page + 1}>; rel="next"'} if more else {}
        return status, said, json.dumps({"tags": pages[page]}).encode()

    return get


def test_every_page_of_tags_is_read_behind_an_anonymous_token():
    asked: list[str] = []
    assert sm.list_tags("postgres", registry([["16"], ["17"], ["18"]], asked)) == ["16", "17", "18"]
    assert asked[0] == f"https://{sm.DOCKER_HUB}/v2/library/postgres/tags/list?n=1000"
    assert "scope=repository%3Ax%3Apull" in asked[1]
    assert sm.anonymous_token("Basic realm=x", registry([])) == ""


def test_a_registry_that_will_not_say_is_unknown_never_current():
    def dead(_url, _headers):
        raise OSError("offline")

    def astray(url, _headers):
        return 200, {"Link": '<https://evil.example/v2>; rel="next"'}, b'{"tags": ["1"]}'

    assert sm.list_tags("postgres", dead) is None
    assert sm.list_tags("postgres", registry([["16"]], status=429)) is None
    assert sm.list_tags("postgres", astray) is None, "a token follows no link off its host"
    assert sm.list_tags("postgres", registry([["1"]] * (sm.PAGES + 1))) is None


def test_only_an_https_url_is_fetched():
    with pytest.raises(ValueError, match="not an https URL"):
        sm.http_get("file:///etc/passwd", {})


def test_an_image_is_asked_once_a_day_and_an_outage_keeps_the_answer():
    state: dict = {}
    db = sm.Service("postgres", "16", "compose.yaml")
    tags = [["16", "18", "18.1"]]
    assert sm.Majors(state, NOW, registry(tags)).newer(db) == "18"
    asked: list[str] = []
    assert sm.Majors(state, NOW, registry(tags, asked)).newer(db) == "18" and asked == []
    tomorrow = NOW + sm.ASK_EVERY
    assert sm.Majors(state, tomorrow, registry(tags, status=500)).newer(db) == "18"
    assert state["images"]["postgres:16"]["asked"] == tomorrow.isoformat()


def test_an_image_no_registry_answers_for_is_said_not_taken_as_current():
    """Open WebUI's tags ran past the first page limit, and nothing would have said so."""
    state: dict = {}
    db = sm.Service("postgres", "16", "compose.yaml")
    assert sm.Majors(state, NOW, registry([["16"]], status=500)).newer(db) is None
    assert sm.unread(state, NOW) == []
    later = NOW + sm.UNREAD_AFTER
    sm.Majors(state, later, registry([["16"]], status=500)).newer(db)
    assert sm.unread(state, later) == ["postgres:16"]
    assert sm.unread(state, later + sm.UNREAD_AFTER) == [], "no project pins it any more"
    sm.Majors(state, later + sm.ASK_EVERY, registry([["16"]])).newer(db)
    assert sm.unread(state, later + sm.ASK_EVERY) == [] == sm.unread({}, NOW)


def test_the_newest_release_within_a_major_is_spelled_as_the_pin_is():
    tags = ["2.1.0", "2.3.1", "2.4", "3.0.0", "2.5.0-rc1", "2.9.0-alpine"]
    assert sm.newer_release("2.1.0", tags) == "2.3.1"
    assert sm.newer_release("2.3.1", tags) == ""
    assert sm.newer_release("2", tags) == "", "a bare major follows its own releases"


def test_an_image_is_late_once_a_release_has_been_seen_for_three_weeks():
    state: dict = {}
    pin = sm.Service("a/b", "2.1.0", "compose.yaml")
    get = registry([["2.1.0", "2.3.1"]])
    assert sm.Majors(state, NOW, get).late(pin) == ("", "")
    assert sm.Majors(state, NOW + sm.SETTLE, get).late(pin) == ("2.3.1", "2026-12-23")
    current = sm.Service("a/b", "2.3.1", "compose.yaml")
    assert sm.Majors(state, NOW + sm.SETTLE, get).late(current) == ("", "")


def test_a_tag_held_at_a_digest_is_late_until_the_digest_moves():
    def get(url, _headers):
        if "/manifests/" in url:
            return 200, {"Docker-Content-Digest": "sha256:new"}, b""
        return 200, {}, json.dumps({"tags": ["9"]}).encode()

    ((old),) = sm.services({"compose.yaml": "    image: valkey:9@sha256:old\n"})
    assert old.digest == "sha256:old"
    state: dict = {}
    assert sm.Majors(state, NOW, get).late(old) == ("", "")
    late = sm.Majors(state, NOW + sm.SETTLE, get).late(old)
    assert late == ("a newer build of 9", "2026-12-23")
    moved = sm.Service("valkey", "9", "compose.yaml", "sha256:mid")
    again = NOW + sm.SETTLE + sm.ASK_EVERY
    assert sm.Majors(state, again, get).late(moved) == ("", ""), "an update landed"
    current = sm.Service("valkey", "9", "compose.yaml", "sha256:new")
    assert sm.Majors({}, NOW, get).late(current) == ("", "")


def test_a_digest_is_read_behind_a_token_and_an_outage_says_nothing():
    pin = sm.Service("postgres", "18", "compose.yaml")

    def get(url, headers):
        if url.startswith("https://auth.example/token?"):
            return 200, {}, b'{"token": "t"}'
        if headers.get("Authorization") != "Bearer t":
            return 401, {"Www-Authenticate": CHALLENGE}, b""
        return 200, {"docker-content-digest": "sha256:a"}, b""

    def down(_url, _headers):
        raise OSError("offline")

    assert sm.current_digest(pin, get) == "sha256:a"
    assert sm.current_digest(pin, down) == ""


def test_a_tag_ending_in_a_build_hash_is_compared_by_its_version():
    """homelab's Plex read as current with 231 of its 237 tags (2026-12-28)."""
    pin = "1.43.6.11212-fa660d0cd"
    tags = ["1.3.3.3148-b38628e", pin, "1.43.7.11300-0a1b2c3d4", "1.44.0.1-aaaaaaaaa"]
    assert sm.skeleton(pin) == "#-~" and sm.majors(pin) == (1,)
    assert sm.newer_release(pin, tags) == "1.43.7.11300-0a1b2c3d4"
    assert sm.newer_release(pin, tags[:2]) == ""
    assert sm.skeleton("2.17.2-pg16") == "#-pg#", "a word is no hash"


def test_a_tags_numbers_leave_a_builds_hash_out():
    assert sm.numbers("1.43.6.11212-fa660d0cd") == (1, 43, 6, 11212)
    assert sm.numbers("stable") == ()


def test_a_tag_nothing_can_be_compared_with_is_unread_never_current():
    assert sm.comparable("16", ["16", "17"]) and sm.comparable("stable", ["1", "2"])
    assert sm.comparable("2.0-odd", ["1.0", "2.0-odd"]), "it is the newest of any shape"
    assert not sm.comparable("2.0-odd", ["2.0-odd", "3.0"])
    assert not sm.comparable("2.0-rc1", ["2.0-rc1", "2.0-rc2"]), "a prerelease gets no update"
    assert sm.comparable("14-vectorchord0.4.3", ["14-vectorchord0.4.4"]), "`rc` inside a word"
    odd = sm.Service("a/b", "2.0-odd", "compose.yaml")
    assert sm.Majors({}, NOW, registry([["2.0-odd", "3.0"]])).newer(odd) is None


def test_an_ignored_name_leaves_out_that_image_and_no_other():
    files = {"compose.yaml": "    image: prom/node-exporter:1.2\n  b:\n    image: mariadb:12\n"}
    config = '    - dependency-name: "node"\n    - dependency-name: "mariadb"\n'
    assert [s.name for s in sm.services(files, config)] == ["prom/node-exporter"]
    held = "    image: ghcr.io/immich-app/server:1\n"
    config = '    - dependency-name: "immich-app/server"\n'
    assert sm.services({"compose.yaml": held}, config) == [], "named without its registry"


def test_a_tag_with_no_version_is_read_where_a_digest_holds_it():
    text = "    image: a/b:stable@sha256:old\n  c:\n    image: a/c:stable\n"
    assert sm.services({"compose.yaml": text}) == [
        sm.Service("a/b", "stable", "compose.yaml", "sha256:old")
    ]


def test_an_older_release_of_the_same_major_is_older():
    assert sm.older("2.32.3-pg18", "2.32.4-pg18")
    assert not sm.older("2.32.4-pg18", "2.32.4-pg18")
    assert not sm.older("2.32-pg18", "2.32.4-pg18"), "a floating tag is read by its build"
    assert not sm.older("16.1", "18.1"), "a major is `outdated`'s"


def test_the_day_a_tags_build_was_made_is_read_for_this_platform():
    index = {
        "manifests": [
            {"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}},
            {"digest": "sha256:x64", "platform": {"os": "linux", "architecture": "amd64"}},
        ]
    }
    bodies = {
        "manifests/stable": index,
        "manifests/sha256:x64": {"config": {"digest": "sha256:c"}},
        "blobs/sha256:c": {"created": "2026-11-20T00:38:42Z"},
    }

    def get(url, _headers):
        said = {"Docker-Content-Digest": "sha256:index"}
        return 200, said, json.dumps(bodies[url.partition("/v2/a/b/")[2]]).encode()

    pin = sm.Service("a/b", "stable", "compose.yaml")
    assert sm.current_build(pin, get) == ("sha256:index", "2026-11-20")
    del bodies["blobs/sha256:c"]["created"]
    assert sm.current_build(pin, get) == ("sha256:index", "")
    assert sm.current_build(pin, lambda *_: (500, {}, b"")) == ("", "")


def test_a_registrys_token_does_not_follow_a_redirect(monkeypatch):
    """A blob is served by a storage host, which refuses a request with two credentials."""
    sent = []

    def urlopen(request, timeout):
        sent.append(request)
        raise OSError("offline")

    monkeypatch.setattr(sm.urllib.request, "urlopen", urlopen)
    with pytest.raises(OSError, match="offline"):
        sm.http_get("https://r.example/v2/", {"Authorization": "Bearer t", "Accept": "x"})
    assert sent[0].unredirected_hdrs == {"Authorization": "Bearer t"}
    assert "Authorization" not in sent[0].headers and sent[0].headers["Accept"] == "x"


def test_a_pass_asks_about_a_bounded_number_of_images():
    majors = sm.Majors({}, NOW, registry([["2", "2.1"]]))
    found = [majors.newer(sm.Service(f"a/b{n}", "1", "c.yaml")) for n in range(sm.LOOKUPS + 2)]
    assert found == ["2"] * sm.LOOKUPS + [None, None]
