#!/usr/bin/env python3
"""Which compose services have a newer major out, read from each image's own registry.

Dependabot moves a service within its major and is told to leave the major alone: a
database's new major cannot read the old one's files, and no gate starts one to find out.
That left it to a person, who forgets (the owner, 2026-12-23): ibkr_trader's database sat
on Postgres 16 with 18 a year old. So `update_coverage` sends an agent at one service at a
time to carry its data across, and this module is what tells it there is one.

An image's tag is compared only with tags of its own shape (`2.17.2-pg16` with
`2.25.0-pg18`, never with `latest-pg18-oss`), by the major of every version in it, so a
Postgres major inside a TimescaleDB tag counts. **A major counts once it has had a release
after its first**: `18` needs an `18.1`. What Dependabot already tracks another way -- a
name the config ignores outright, as homelab does Immich's -- is left to that, and the
runtimes' own images are `runtime_pins`'. Which images a file pulls is `pinned_files`'.

Registries are asked anonymously, each image once a day and `LOOKUPS` per pass, since the
fix pass runs every half hour. Tested in `tests/test_service_majors.py`.
"""

from __future__ import annotations

import datetime as _dt
import fnmatch
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pinned_files import images, is_compose, rendered

TIMEOUT = 20
# Pages of a thousand tags read of one image; one with more is unknown, not current. Open
# WebUI has 45 (2026-12-23), read in some twenty seconds.
PAGES = 100
# How long an image still in use may go unread before the owner's check says so.
UNREAD_AFTER = _dt.timedelta(days=7)
# How long a newer release of the same major may be out before an image is behind: the
# updater runs weekly. Registries date no tag, so this counts from the day it was seen.
SETTLE = _dt.timedelta(days=21)
# Images asked per pass, and how long an answer stands.
LOOKUPS = 8
ASK_EVERY = _dt.timedelta(hours=24)
# Whose version `runtime_pins` reads.
RUNTIMES = frozenset({"node", "python", "uv"})
DOCKER_HUB = "registry-1.docker.io"
HUB_MIRROR = "mirror.gcr.io"
# What the containers of every PC run on.
PLATFORM = ("linux", "amd64")
_IGNORED = re.compile(r"dependency-name:\s*['\"]?([^\s'\"#]+)")
_RUN = re.compile(r"(\d+)(?:\.\d+)*")
_HASH = re.compile(r"-(?=[0-9]*[a-f])(?=[a-f]*[0-9])[0-9a-f]{7,40}(?![\w.])")
# Not inside a word: Immich's `vectorchord` holds an `rc`.
_PRERELEASE = re.compile(r"(?<![a-z])(?:alpha|beta|rc|dev|nightly)", re.I)
# A tag's first number past this is a date (`20261214`), never a major.
DATE_LIKE = 10_000

# `(status, headers, body)` of a GET with these headers.
Reply = tuple[int, Mapping[str, str], bytes]
Get = Callable[[str, Mapping[str, str]], Reply]


@dataclass(frozen=True)
class Service:
    """One image a compose file pins: `name` as the file spells it, less its tag."""

    name: str
    tag: str
    path: str
    # What holds a tag that would float (`valkey:9@sha256:...`) at one build of it.
    digest: str = ""


# --- tags ----------------------------------------------------------------------------


def split_image(ref: str) -> tuple[str, str]:
    """`(name, tag)` of an image reference, its digest dropped; a port is no tag."""
    bare = ref.split("@", 1)[0]
    head, colon, tag = bare.rpartition(":")
    return (head, tag) if colon and "/" not in tag else (bare, "")


def _plain(tag: str) -> str:
    """`tag` less the commit it was built from, which no two releases share: Plex's
    `1.43.6.11212-fa660d0cd` could be compared with none and read as current."""
    return _HASH.sub("-~", tag)


def skeleton(tag: str) -> str:
    """`2.17.2-pg16` as `#-pg#`: what two tags must share to be compared."""
    return _RUN.sub("#", _plain(tag))


def majors(tag: str) -> tuple[int, ...]:
    return tuple(int(major) for major in _RUN.findall(_plain(tag)))


def label(tag: str) -> str:
    """`2.17.2-pg16` as `2-pg16`: what a failure's signature says, so that a new patch
    release of the same major is not a new problem."""
    return _RUN.sub(lambda run: run[1], _plain(tag))


def numbers(tag: str) -> tuple[int, ...]:
    return tuple(int(number) for number in re.findall(r"\d+", _plain(tag)))


def comparable(tag: str, tags: Iterable[str]) -> bool:
    """Whether `tags` can say that `tag` is behind. A prerelease, and a tag no other shares
    a shape with while a higher version is out, had no newer one and so read as current."""
    if not majors(tag):
        return True  # `stable`: its build is what is read.
    if _PRERELEASE.search(tag):
        return False
    others = [other for other in tags if other != tag and not _PRERELEASE.search(other)]
    if any(skeleton(other) == skeleton(tag) for other in others):
        return True
    led = [found[1] for o in others if (found := re.match(r"v?(\d+(?:\.\d+)*)", o))]
    return not any(DATE_LIKE > numbers(o)[0] and numbers(o) > numbers(tag) for o in led)


def older(tag: str, than: str) -> bool:
    """Whether `tag` is an earlier release of `than`'s own majors, spelled as precisely."""
    alike = skeleton(tag) == skeleton(than) and majors(tag) == majors(than)
    return alike and tag.count(".") == than.count(".") and numbers(tag) < numbers(than)


def settled(major: int, tags: Iterable[str]) -> bool:
    """Whether `major` has had a release after its first (`18.1`, `9.0.3`)."""
    for tag in tags:
        led = re.match(r"v?(\d+(?:\.\d+)+)", tag)
        if led is None or _PRERELEASE.search(tag):
            continue
        first, *rest = numbers(led[1])
        if first == major and any(rest):
            return True
    return False


def newer_major(tag: str, tags: Iterable[str]) -> str:
    """The newest tag shaped like `tag` with a higher major somewhere in it and none lower;
    "" when there is none, or `tag` names no version."""
    here = majors(tag)
    if not here or _PRERELEASE.search(tag):
        return ""
    listed = list(tags)
    shape = skeleton(tag)
    best = ""
    for other in listed:
        there = majors(other) if skeleton(other) == shape else ()
        if len(there) != len(here) or there == here or there[0] >= DATE_LIKE > here[0]:
            continue
        if any(new < old for new, old in zip(there, here, strict=True)):
            continue
        if there[0] != here[0] and not settled(there[0], listed):
            continue
        if not best or _rank(other, tag) > _rank(best, tag):
            best = other
    return best


def newer_release(tag: str, tags: Iterable[str]) -> str:
    """The newest tag of `tag`'s own majors, spelled as precisely; "" when `tag` is it, or
    names no release within its major (`18` follows its own patches)."""
    if "." not in tag or _PRERELEASE.search(tag):
        return ""
    return max((other for other in tags if older(tag, other)), key=numbers, default="")


def _rank(other: str, tag: str) -> tuple[tuple[int, ...], bool, tuple[int, ...]]:
    """Highest major, then spelled as precisely as `tag` (`16` moves to `18`, which still
    follows its patches, never to `18.1`), then newest."""
    return majors(other), other.count(".") == tag.count("."), numbers(other)


# --- what a project pins -------------------------------------------------------------


def ignored(config: str | None) -> list[str]:
    """The names `dependabot.yml` leaves out, bar the `*` that only holds majors back."""
    return [name.lower() for name in _IGNORED.findall(config or "") if name.strip("*")]


def _is_ignored(name: str, patterns: Iterable[str]) -> bool:
    """Whether a pattern names this image, whole, with its registry or without. Read as
    part of a name, an ignore of `node` left out `prom/node-exporter` too."""
    spelled = {name.lower(), repository(name)[1].lower()}
    spelled |= {one.removeprefix("library/") for one in spelled}
    return any(fnmatch.fnmatchcase(one, pattern) for one in spelled for pattern in patterns)


def _is_runtime(name: str) -> bool:
    return name.rsplit("/", 1)[-1] in RUNTIMES or "/dotnet/" in name


def services(files: Mapping[str, str], config: str | None = None) -> list[Service]:
    """Every image the compose files, the Dockerfiles and the workflows pull at a version or
    a digest, less the runtimes and the ignored. One several pin is the compose file's: its
    data is what makes the move hard."""
    skipped = ignored(config)
    found: dict[tuple[tuple[str, str], str], Service] = {}
    for path in sorted(files, key=lambda path: (not is_compose(rendered(path)), path)):
        for ref in images(path, files[path]):
            name, tag = split_image(ref)
            digest = ref.partition("@")[2]
            left = _is_runtime(name) or _is_ignored(name, skipped)
            if "$" not in ref and (majors(tag) or (tag and digest)) and not left:
                found.setdefault((repository(name), tag), Service(name, tag, path, digest))
    return list(found.values())


def outdated(running: str, pinned: Iterable[Service]) -> str:
    """The pinned reference a running image is a major behind; "" when it is not. A merged
    major moves nothing by itself: some PC still has to carry the data across."""
    name, tag = split_image(running)
    for service in pinned:
        here, there = majors(tag), majors(service.tag)
        same = repository(name) == repository(service.name)
        if (
            same
            and skeleton(tag) == skeleton(service.tag)
            and any(old < new for old, new in zip(here, there, strict=False))
        ):
            return f"{service.name}:{service.tag}"
    return ""


# --- the registry --------------------------------------------------------------------


def repository(name: str) -> tuple[str, str]:
    """`(registry host, repository)` of an image name, as Docker resolves it, and Docker
    Hub's own for a name its mirror serves: the mirror lists only the tags it holds."""
    first, slash, rest = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        return (DOCKER_HUB if first in ("docker.io", HUB_MIRROR) else first), rest
    return DOCKER_HUB, name if slash else f"library/{name}"


def http_get(url: str, headers: Mapping[str, str]) -> Reply:
    """GET an https URL; a refusal is a reply, since a 401 says where the token is."""
    if not url.startswith("https://"):
        raise ValueError(f"not an https URL: {url}")
    sent = {"User-Agent": "devkit-service-majors", **headers}
    # A blob is a redirect to a storage host, whose own signed URL a second credential
    # breaks, and which the token is not for.
    token = sent.pop("Authorization", "")
    request = urllib.request.Request(url, headers=sent)
    if token:
        request.add_unredirected_header("Authorization", token)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as reply:
            return reply.status, dict(reply.headers.items()), reply.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), b""


def _header(headers: Mapping[str, str], name: str) -> str:
    return next((value for key, value in headers.items() if key.lower() == name), "")


def anonymous_token(challenge: str, get: Get) -> str:
    """The pull token a registry's `WWW-Authenticate: Bearer ...` offers anyone."""
    asked = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = asked.pop("realm", "")
    if not challenge.lower().startswith("bearer") or not realm:
        return ""
    status, _headers, body = get(f"{realm}?{urllib.parse.urlencode(asked)}", {})
    parsed = json.loads(body) if status == 200 else {}
    return str(parsed.get("token") or parsed.get("access_token") or "")


def list_tags(name: str, get: Get = http_get) -> list[str] | None:
    """Every tag of an image; None when its registry will not say, or has over `PAGES`."""
    host, repo = repository(name)
    url = f"https://{host}/v2/{repo}/tags/list?n=1000"
    headers: dict[str, str] = {}
    found: list[str] = []
    try:
        for _page in range(PAGES):
            status, said, body = get(url, headers)
            if status == 401 and not headers:
                token = anonymous_token(_header(said, "www-authenticate"), get)
                headers = {"Authorization": f"Bearer {token}"}
                status, said, body = get(url, headers)
            if status != 200:
                return None
            found += json.loads(body).get("tags") or []
            following = re.match(r'<([^>]+)>;\s*rel="?next', _header(said, "link"))
            if following is None:
                return found
            url = urllib.parse.urljoin(url, following[1])
            if urllib.parse.urlsplit(url).netloc != host:
                return None
    except (OSError, ValueError, AttributeError):
        return None
    return None


def _fetch(service: Service, what: str, get: Get) -> tuple[Mapping[str, str], bytes]:
    """`(headers, body)` of one of `service`'s manifests or blobs, behind an anonymous token
    where one is asked for. ValueError for a refusal."""
    host, repo = repository(service.name)
    url = f"https://{host}/v2/{repo}/{what}"
    kinds = (
        *("oci.image.index.v1", "oci.image.manifest.v1"),
        *("docker.distribution.manifest.list.v2", "docker.distribution.manifest.v2"),
    )
    headers = {"Accept": ", ".join(f"application/vnd.{kind}+json" for kind in kinds)}
    status, said, body = get(url, headers)
    if status == 401:
        token = anonymous_token(_header(said, "www-authenticate"), get)
        status, said, body = get(url, {**headers, "Authorization": f"Bearer {token}"})
    if status != 200:
        raise ValueError(f"{url}: {status}")
    return said, body


def current_digest(service: Service, get: Get = http_get) -> str:
    """What `service`'s tag points at now; "" when its registry will not say."""
    try:
        said, _body = _fetch(service, f"manifests/{service.tag}", get)
    except (OSError, ValueError, AttributeError):
        return ""
    return _header(said, "docker-content-digest")


def current_build(service: Service, get: Get = http_get) -> tuple[str, str]:
    """`(digest, the day it was built)` of what `service`'s tag points at now. The day is
    this platform's image's own, "" where it carries none; both "" with no answer."""
    digest = ""
    try:
        said, body = _fetch(service, f"manifests/{service.tag}", get)
        digest = _header(said, "docker-content-digest")
        manifest = json.loads(body)
        for one in manifest.get("manifests", []):
            if (one["platform"]["os"], one["platform"]["architecture"]) == PLATFORM:
                manifest = json.loads(_fetch(service, f"manifests/{one['digest']}", get)[1])
                break
        config = json.loads(_fetch(service, f"blobs/{manifest['config']['digest']}", get)[1])
        day = _dt.date.fromisoformat(str(config["created"])[:10])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return digest, ""
    # A build that is reproducible is dated 1970, which says nothing of when it came out.
    return digest, day.isoformat() if day.year > 2000 else ""


class Majors:
    """`newer_major` for each service, over the answers kept in `state["images"]`."""

    def __init__(self, state: dict, now: _dt.datetime, get: Get = http_get):
        self.known: dict[str, dict] = state.setdefault("images", {})
        self.now, self.get, self.left = now, get, LOOKUPS

    def _due(self, known: Mapping[str, str]) -> bool:
        try:
            return self.now - _dt.datetime.fromisoformat(known["asked"]) >= ASK_EVERY
        except (KeyError, ValueError):
            return True

    def newer(self, service: Service) -> str | None:
        """The tag to move to, "" when there is none, None when it is not known yet. A
        registry that does not answer leaves the last answer, and is asked tomorrow."""
        ref = f"{service.name}:{service.tag}"
        known = self.known.get(ref) or {}
        if self._due(known) and self.left > 0:
            self.left -= 1
            tags = list_tags(service.name, self.get)
            asked = self.now.isoformat()
            # `read` is the last answer, or the first question when none ever came.
            known = {"read": asked, **known, "asked": asked}
            if tags is not None and not comparable(service.tag, tags):
                known.pop("newer", None)
            elif tags is not None:
                known.update(newer=newer_major(service.tag, tags), read=asked)
                self._releases(service, known, tags)
            self.known[ref] = known
        return known.get("newer")

    def _releases(self, service: Service, known: dict[str, str], tags: Iterable[str]) -> None:
        """Keep the newest release within the major, and the day one was first seen."""
        newest = newer_release(service.tag, tags)
        if service.digest and not newest:
            now = current_digest(service, self.get)
            newest = f"a newer build of {service.tag}" if now not in ("", service.digest) else ""
        # A new digest is an update that landed, so it starts the count again.
        since = known.get("since") if known.get("digest", "") == service.digest else ""
        known.update(release=newest, digest=service.digest)
        known["since"] = (since or known["asked"]) if newest else ""

    def late(self, service: Service) -> tuple[str, str]:
        """`(release, the day it was first seen)` when an image has been behind within its
        major for `SETTLE`, whatever its updater said; `("", "")` when it has not."""
        self.newer(service)
        known = self.known.get(f"{service.name}:{service.tag}") or {}
        release, since = known.get("release", ""), known.get("since", "")
        if not release or self.now - _dt.datetime.fromisoformat(since) < SETTLE:
            return "", ""
        return release, since[:10]


def unread(state: Mapping[str, object], now: _dt.datetime) -> list[str]:
    """The images still asked about whose registry has not answered for `UNREAD_AFTER`: an
    image nobody can read would otherwise look like one with nothing newer."""
    images = state.get("images")
    found = []
    for ref, known in images.items() if isinstance(images, dict) else ():
        try:
            asked, read = (_dt.datetime.fromisoformat(known[key]) for key in ("asked", "read"))
        except (KeyError, TypeError, ValueError):
            continue
        # One no longer asked about is one no project pins any more.
        if now - asked < UNREAD_AFTER <= now - read:
            found.append(ref)
    return sorted(found)
