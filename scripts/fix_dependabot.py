#!/usr/bin/env python3
"""What Dependabot cannot do for a project, as one failure the fix pass can send a fixer at.

The pass read the PR Gate and the harness ledger, and nothing Dependabot said reached
either. ibkr_trader's "Dependabot Updates" workflow failed 11 of its last 15 runs, and a
security update for urllib3 (< 2.8.0) never opened a PR, because every run died on
`The following path based dependencies could not be retrieved: "data-lake" at
/pyproject.toml` -- ibkr_trader declares `data-lake = { path = "../data-lake" }`, and the
Dependabot runner clones one repository. Nobody noticed for days.

Three of Dependabot's outputs are read here, per project:

- **its update runs**: the newest run of each update job (`uv in /. for urllib3`), how
  many runs in a row that job has failed (`streak`), and the error its failed log names
  (`run_errors`), less a package's error that a PR merged since the run has answered
  (`answered_since`), less a job the base's `dependabot.yml` no longer runs
  (`retired`), and less a security job no open alert names (`drop_closed`): both run
  never again, so their last failed run would otherwise stand until it left the window;
- **its open alerts that no open PR answers**, once Dependabot has had `ALERT_GRACE` to
  open one, or its job for the package has failed -- matched by the package's name in a
  PR's title, branch or body, so a fixer's hand bump answers it as well as Dependabot's
  own PR would -- less an alert the base's lockfile already locks past
  (`patched_on_base`), which stays open until Dependabot rescans;
- **its red PRs** are not read here: `broken_pr_menu.scan` already lists every open PR,
  and `fix_plan.is_dependabot` is how the budget tells one from the rest.

Together they are one `fix_plan.DEPENDABOT` failure per project, which the plan places,
the ledger dedupes and the budget caps like any other red -- plus its own daily cap
(`fix_budget.DEPENDABOT_DAILY`). It is keyed by its signature, not by a commit: a merge
to the base changes nothing Dependabot said. A project whose only red is a path
dependency Dependabot cannot fetch, with every alert answered, is a line for the record
and no failure (`read_project`): no session can make Dependabot fetch it, and a skip
standing for a day would be filed as a stall and send the devkit session instead.

Every read of what is wrong answers empty on a `gh` that cannot -- alerts are a 403 where
they are off. The two reads of what answers it (`open_prs`, `merged_prs`) answer None
instead, and hold what they would have cleared for the next pass: read as empty, they
call every failure unanswered and send a fixer at one a merge already fixed.
Tested in `tests/test_fix_dependabot.py`.
"""

from __future__ import annotations

import datetime as _dt
import re
import sys
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import replace
from functools import partial
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_plan
import gate_evidence
import project_dependabot
import service_majors
import sweep
import task_branch as tb
import update_coverage
import worktree_env

# The dynamic workflow GitHub runs every Dependabot job under; `gh run list` takes the name.
WORKFLOW = "Dependabot Updates"
RUN_FIELDS = "databaseId,conclusion,status,url,displayTitle,createdAt,headSha"
RUN_LIMIT = 15
FAILED = frozenset({"failure", "timed_out", "startup_failure"})
# Failed jobs whose log is read per project per pass: one per update job is plenty, and
# a backlog of ten alerts is ten jobs failing for one reason.
LOGS_READ = 3
# How long Dependabot has to open a PR for an alert before the pass calls it unanswered.
ALERT_GRACE = _dt.timedelta(hours=24)
ALERTS = "repos/{owner}/{repo}/dependabot/alerts?state=open&per_page=100"
PR_FIELDS = "number,title,headRefName,body"
# Merged PRs read for a bump that answered a failed run after it ran (`answered_since`).
MERGED_FIELDS = f"{PR_FIELDS},mergedAt"
MERGED_LIMIT = 30
EVIDENCE_FILE = fix_plan.DEPENDABOT_EVIDENCE
# What a held run's note says when the merged PRs could not be read (`_answer`).
UNREAD = "the merged PRs could not be read, so whether a merge answered it is unknown"
# GitHub reads either name for the config.
CONFIG_FILES = (project_dependabot.DEPENDABOT_FILE, ".github/dependabot.yaml")
# What a run's title calls an ecosystem -> what `dependabot.yml` calls it. A title not
# listed here is never retired, so a missing row costs a fixer and nothing worse.
JOB_ECOSYSTEMS = {
    "bundler": "bundler",
    "bun": "bun",
    "cargo": "cargo",
    "composer": "composer",
    "devcontainers": "devcontainers",
    "docker": "docker",
    "docker_compose": "docker-compose",
    "dotnet_sdk": "dotnet-sdk",
    "elm": "elm",
    "github_actions": "github-actions",
    "go_modules": "gomod",
    "gradle": "gradle",
    "helm": "helm",
    "hex": "mix",
    "maven": "maven",
    "npm_and_yarn": "npm",
    "nuget": "nuget",
    "pip": "pip",
    "pre_commit": "pre-commit",
    "pub": "pub",
    "rust_toolchain": "rust-toolchain",
    "submodules": "gitsubmodule",
    "swift": "swift",
    "terraform": "terraform",
    "uv": "uv",
    "vcpkg": "vcpkg",
}

# `uv in /. for urllib3 - Update #1607644272`: the job is everything before the counter.
_UPDATE_SUFFIX = re.compile(r"\s+-\s+Update\s+#\d+\s*$")
_JOB = re.compile(r"(\S+) in (\S.*)")
_ERROR = re.compile(r"\bERROR <job_\d+> (.+?)\s*$")
_HANDLED = re.compile(r"Handled error whilst updating ([^:]+): (\w+)(?:\s*\{(.*)\})?")
# The signature entry `run_errors` makes of a handled error: `run sqlalchemy: <kind>`.
_HANDLED_ENTRY = re.compile(r"run ([^\s:]+): (\w+)")
_UNFETCHABLE = re.compile(r"path based dependencies could not be retrieved: (.+?) at \S+")
_QUOTED = re.compile(r'"([^"]+)"')
_RELEASE = re.compile(r"\d+(?:\.\d+)*")
_REASON_LIMIT = 160
# The key a failing run read by `read_runs` carries `error_details` under.
DETAILS = "errorDetails"

Gh = Callable[..., object]


# --- what each output says -----------------------------------------------------------


def update_job(run: dict) -> str:
    """The update job a run belongs to: its title less the `- Update #N` counter."""
    return _UPDATE_SUFFIX.sub("", str(run.get("displayTitle", ""))).strip()


def _failed(run: dict) -> bool:
    return str(run.get("conclusion", "")).lower() in FAILED


def streak(runs: Iterable[dict], job: str) -> tuple[int, str]:
    """`(how many of the job's runs failed in a row, newest first; when the first ran)`.

    data-lake's `uv in /.` failed on `sqlalchemy` five weeks running, whatever version it
    was moving to, and two fixers each read only the newest run: one bumped the lock by
    hand, which answered a week, and the next found nothing left to bump (dd07a7ab).
    """
    count, since = 0, ""
    for run in runs:
        if update_job(run) != job:
            continue
        if not _failed(run):
            break
        count, since = count + 1, str(run.get("createdAt", "") or "")
    return count, since


def failing_updates(runs: Iterable[dict]) -> list[dict]:
    """The newest run of each update job, where that run failed; newest first, each
    carrying its job's `streak` as `failedRuns` and `failingSince`.

    A job that failed last week and passed since is not failing, so only its newest
    run counts -- `runs` is `gh run list`'s order, newest first.
    """
    runs = list(runs)
    seen: set[str] = set()
    failing = []
    for run in runs:
        job = update_job(run)
        if not job or job in seen:
            continue
        seen.add(job)
        if _failed(run):
            count, since = streak(runs, job)
            failing.append({**run, "failedRuns": count, "failingSince": since})
    return failing


def _directory(path: str) -> str:
    """A directory as a title or an entry may spell it, compared: `/.` and `/` are one."""
    return PurePosixPath("/" + path.strip().lstrip("/")).as_posix()


def retired(job: str, entries: Iterable[tuple[str, str]]) -> bool:
    """Whether `dependabot.yml`'s `(ecosystem, directory)` entries no longer run `job`.

    A job whose entry was deleted never runs again, so its last failed run is its newest
    for as long as `RUN_LIMIT` holds it. photolab's #3 dropped its npm entry, the next
    round ran the three left, all green, and the pass kept reading `npm_and_yarn in
    /frontend` as failing (bc515247). Removing the entry is often the fix, as it was there.

    Anything the entries cannot speak for is kept: no entries read, a title this cannot
    parse or an ecosystem `JOB_ECOSYSTEMS` does not list, and a security job (`... for
    urllib3`), which runs off an alert with or without an entry. A red wrongly kept costs
    a fixer; one wrongly dropped is a red nobody is sent at.
    """
    listed = list(entries)
    parsed = _JOB.fullmatch(job)
    ecosystem = JOB_ECOSYSTEMS.get(parsed[1]) if parsed else None
    if parsed is None or ecosystem is None or not listed or " for " in parsed[2]:
        return False
    directory = _directory(parsed[2])
    return not any(
        name == ecosystem and (not where or _directory(where) == directory)
        for name, where in listed
    )


def run_errors(log: str) -> list[str]:
    """The signature entries one failed job's log names; deduped, in order.

    An unfetchable path dependency is named by the dependency alone, so every job that
    dies on it is one entry. A handled error is the package and its kind. Anything else
    the updater logged as an `ERROR` is its text, cut short.
    """
    found: list[str] = []
    for line in log.splitlines():
        if unfetchable := _UNFETCHABLE.search(line):
            names = _QUOTED.findall(unfetchable.group(1)) or [unfetchable.group(1)]
            found += [f"{fix_plan.UNFETCHABLE_ENTRY}{name.strip()}" for name in names]
        elif handled := _HANDLED.search(line):
            found.append(f"run {handled.group(1).strip()}: {handled.group(2)}")
        elif error := _ERROR.search(line):
            found.append(f"run {error.group(1)[:_REASON_LIMIT]}")
    return list(dict.fromkeys(found))


def error_details(log: str) -> dict[str, str]:
    """`run_errors`'s entry -> what the updater said about it, for each handled error
    whose line carries a `{...}` detail; the first one said wins.

    The entry is the package and kind alone, so the signature holds across runs; the
    detail is what a fixer needs. homelab's evidence said `registry_error` twice, and
    `status: 429, msg: "Registry request failed with status 429"` was only in the log.
    """
    details: dict[str, str] = {}
    for line in log.splitlines():
        if (handled := _HANDLED.search(line)) and (said := (handled.group(3) or "").strip()):
            entry = f"run {handled.group(1).strip()}: {handled.group(2)}"
            details.setdefault(entry, said[:_REASON_LIMIT])
    return details


def _norm(name: str) -> str:
    """A package name as PEP 503 compares them."""
    return re.sub(r"[-_.]+", "-", str(name)).lower()


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", str(text)))


def _names(pr: dict, package: str) -> bool:
    """Whether a PR names `package` in its title, head branch or body, as a whole name:
    `urllib3` in `dependabot/uv/urllib3-2.8.0`, not `requests` in `requests-oauthlib`."""
    text = _norm(" ".join(str(pr.get(k, "")) for k in ("title", "headRefName", "body")))
    whole = rf"(?<![a-z0-9-]){re.escape(package)}(?![a-z0-9]|-[a-z])"
    return re.search(whole, text) is not None


def _stamp(row: dict, key: str) -> _dt.datetime | None:
    try:
        when = _dt.datetime.fromisoformat(str(row.get(key, "")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.UTC)


def _created(alert: dict) -> _dt.datetime | None:
    return _stamp(alert, "created_at")


def answered_since(entry: str, run: dict, merged: Iterable[dict]) -> str:
    """`#N` of a merged PR naming the package `entry`'s handled error names, merged after
    `run` started; "" when there is none, or `entry` names no package.

    Dependabot runs a version-update job on its schedule, a week apart, so its newest
    run of a job can predate the bump that answered it by days. data-lake's run on
    135bfa8 said `sqlalchemy: dependency_file_content_not_changed`; #50 bumped sqlalchemy
    two hours later, and the next pass sent a fixer at the same run anyway (6b4570a4).
    A run after the merge that says it again is a fresh failure, and is read as one.
    """
    handled = _HANDLED_ENTRY.fullmatch(entry)
    started = _stamp(run, "createdAt")
    if not handled or started is None:
        return ""
    package = _norm(handled.group(1))
    for pr in merged:
        at = _stamp(pr, "mergedAt")
        if at is not None and at > started and _names(pr, package):
            return f"#{pr.get('number', '')}"
    return ""


def _answer(entry: str, run: dict, merged: list[dict] | None) -> str:
    """`answered_since`, or `UNREAD` for a handled error when the merged PRs could not
    be read: a run that may already be answered is held for the next pass, not sent."""
    if merged is None:
        return UNREAD if _HANDLED_ENTRY.fullmatch(entry) else ""
    return answered_since(entry, run, merged)


def _patched(alert: dict) -> str:
    vuln = alert.get("security_vulnerability")
    first = vuln.get("first_patched_version") if isinstance(vuln, dict) else None
    return str(first.get("identifier", "")) if isinstance(first, dict) else ""


def package_of(alert: dict) -> str:
    """The alert's package, normalized; "" for a shape that names none."""
    dependency = alert.get("dependency")
    package = dependency.get("package") if isinstance(dependency, dict) else None
    return _norm(package.get("name", "")) if isinstance(package, dict) else ""


def manifest_of(alert: dict) -> str:
    """The file the alert was raised on (`uv.lock`), as the repository spells it."""
    dependency = alert.get("dependency")
    path = dependency.get("manifest_path") if isinstance(dependency, dict) else None
    return str(path or "")


def locked_versions(text: str) -> dict[str, list[str]]:
    """`package -> every version locked`, from a TOML lockfile's `[[package]]` tables
    (`uv.lock`, `poetry.lock`); empty for any other text. A forked resolution can lock
    one package twice, so every version is kept."""
    try:
        packages = tomllib.loads(text).get("package")
    except tomllib.TOMLDecodeError:
        return {}
    locked: dict[str, list[str]] = {}
    for row in packages if isinstance(packages, list) else []:
        if isinstance(row, dict) and row.get("name") and row.get("version"):
            locked.setdefault(_norm(row["name"]), []).append(str(row["version"]))
    return locked


def patched_on_base(alert: dict, locks: dict[str, dict[str, list[str]]]) -> bool:
    """Whether the base's copy of the alert's lockfile locks its package, every time, at
    or past the patched version.

    An alert stays open until Dependabot rescans, hours after the bump that answers it
    has merged. ibkr_trader's #138 put certifi and pillow past ten alerts at 09:02, and
    the pass sent a fixer at the same ten alerts six hours later, which found the lock
    already bumped (3090c3ed).
    """
    versions = locks.get(manifest_of(alert), {}).get(package_of(alert), [])
    patched = _patched(alert)
    return bool(versions and patched) and all(at_least(v, patched) for v in versions)


def at_least(version: str, floor: str) -> bool:
    """Whether `version` is `floor` or later, by release number; a pre-release of the
    floor's own release (`13.0.0rc1` against `13.0.0`) is not, a post-release is.
    Unsure answers False: an alert wrongly kept costs a fixer, one wrongly dropped a hole."""
    got, want = _RELEASE.match(version.strip()), _RELEASE.match(floor.strip())
    if not got or not want:
        return False
    have, need = (tuple(int(n) for n in m.group().split(".")) for m in (got, want))
    width = max(len(have), len(need))
    have, need = have + (0,) * (width - len(have)), need + (0,) * (width - len(need))
    if have != need:
        return have > need
    suffix, wanted = (
        text.strip()[m.end() :].lstrip(".-_").lower() for text, m in ((version, got), (floor, want))
    )
    if suffix == wanted:
        return True
    return (not suffix or suffix.startswith("post")) and not wanted.startswith("post")


def unanswered(
    alerts: Iterable[dict],
    prs: Iterable[dict],
    now: _dt.datetime,
    failed: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """`package -> the version that fixes every open alert on it`, for the packages no
    open PR names, among alerts with a patched version at all.

    A package waits out `ALERT_GRACE` only while every alert on it is that new and no
    update job for it has failed (`failed`): the grace is Dependabot's time to try, and a
    failed job has tried. ibkr_trader's `sqlparse` job was red while its newest alert was
    three hours old, so the session was sent for the job and never told of the alert
    (c4d4fce7).
    """
    listed = [pr for pr in prs if isinstance(pr, dict)]
    fixes: dict[str, str] = {}
    due: set[str] = set(failed)
    for alert in alerts:
        if not isinstance(alert, dict):
            continue
        package, patched, created = package_of(alert), _patched(alert), _created(alert)
        if not package or not patched or created is None:
            continue
        if now - created >= ALERT_GRACE:
            due.add(package)
        if _version(patched) > _version(fixes.get(package, "")):
            fixes[package] = patched
    return {
        package: patched
        for package, patched in fixes.items()
        if package in due and not any(_names(pr, package) for pr in listed)
    }


def left_out(alerts: Iterable[dict], wanted: dict[str, str]) -> list[str]:
    """A line per package with an open alert that `wanted` does not name, and why: a
    fixer reading the alerts page finds these, and has to know they were seen."""
    fixes: dict[str, str] = {}
    for alert in alerts:
        package, patched = package_of(alert), _patched(alert) or ""
        if package and package not in wanted:
            fixes[package] = max(fixes.get(package, ""), patched, key=_version)
    hours = int(ALERT_GRACE.total_seconds() // 3600)
    return [
        f"- {package}: fixed in {patched}; an open PR names it, or the alert is under "
        f"{hours} hours old and Dependabot may still open one"
        if patched
        else f"- {package}: no fixed version exists yet"
        for package, patched in sorted(fixes.items())
    ]


def signature(errors: Iterable[str], wanted: dict[str, str]) -> tuple[str, ...]:
    """The alerts first, by package, then what the runs said."""
    alerts = [f"{fix_plan.ALERT_ENTRY}{pkg} >= {wanted[pkg]}" for pkg in sorted(wanted)]
    return (*alerts, *sorted(set(errors)))


def actionable(sig: Iterable[str]) -> bool:
    """Whether a session can change what the signature says: an alert to bump, or a run
    failing on something other than a path dependency Dependabot cannot fetch."""
    return any(not entry.startswith(fix_plan.UNFETCHABLE_ENTRY) for entry in sig)


def unfetchable(sig: Iterable[str]) -> list[str]:
    """The path dependencies the signature says Dependabot cannot fetch."""
    return [
        e.removeprefix(fix_plan.UNFETCHABLE_ENTRY)
        for e in sig
        if e.startswith(fix_plan.UNFETCHABLE_ENTRY)
    ]


# --- asking GitHub -------------------------------------------------------------------


def _listed(result: object) -> list[dict]:
    parsed = gate_evidence.gh_json(result)
    return [row for row in parsed if isinstance(row, dict)] if isinstance(parsed, list) else []


def update_runs(gh: Gh) -> list[dict]:
    return _listed(
        gh("run", "list", "--workflow", WORKFLOW, "--limit", str(RUN_LIMIT), "--json", RUN_FIELDS)
    )


def open_alerts(gh: Gh) -> list[dict]:
    """The open alerts; empty where alerts are off (a 403) or `gh` cannot say."""
    return read_alerts(gh) or []


def read_alerts(gh: Gh) -> list[dict] | None:
    """The open alerts; None where alerts are off (a 403) or `gh` cannot say, which
    `drop_closed` must not read as no alert being open."""
    parsed = gate_evidence.gh_json(gh("api", ALERTS))
    return [row for row in parsed if isinstance(row, dict)] if isinstance(parsed, list) else None


def _answered(result: object) -> list[dict] | None:
    """`_listed`, but None where `gh` could not say: the PRs these lists are read for
    answer a failure, and an empty list where the read failed calls every one of them
    unanswered. data-lake's run on d32d4d5 was answered by #70 at 03:00 and 04:00 and
    sent a fixer at 03:30, the one pass whose read of the merged PRs came back empty
    (793d4a3d)."""
    parsed = gate_evidence.gh_json(result)
    if not isinstance(parsed, list):
        return None
    return [row for row in parsed if isinstance(row, dict)]


def open_prs(gh: Gh) -> list[dict] | None:
    """The open PRs; None where `gh` cannot say."""
    return _answered(gh("pr", "list", "--state", "open", "--limit", "100", "--json", PR_FIELDS))


def merged_prs(gh: Gh) -> list[dict] | None:
    """The newest merged PRs; None where `gh` cannot say."""
    return _answered(
        gh("pr", "list", "--state", "merged", "--limit", str(MERGED_LIMIT), "--json", MERGED_FIELDS)
    )


def base_locks(git: Gh, base: str, alerts: Iterable[dict]) -> dict[str, dict[str, list[str]]]:
    """`lockfile -> locked_versions` on `origin/<base>`, for every file an alert names.

    The base is fetched first; a fetch that fails leaves an older tip, which can only
    lock less, so the read goes ahead. A file `git` cannot show is left out, and its
    alerts are read as before.
    """
    manifests = sorted({path for alert in alerts if (path := manifest_of(alert))})
    if not manifests:
        return {}
    git("fetch", "--quiet", "origin", base)
    locks = {}
    for path in manifests:
        shown = git("show", f"origin/{base}:{path}")
        if getattr(shown, "returncode", 1) == 0:
            locks[path] = locked_versions(str(getattr(shown, "stdout", "") or ""))
    return locks


def base_entries(git: Gh, base: str) -> list[tuple[str, str]]:
    """What `origin/<base>`'s `dependabot.yml` runs (`update_entries`); empty when no copy
    of it can be shown, which `retired` reads as knowing nothing."""
    git("fetch", "--quiet", "origin", base)
    for name in CONFIG_FILES:
        shown = git("show", f"origin/{base}:{name}")
        if getattr(shown, "returncode", 1) == 0:
            return project_dependabot.update_entries(str(getattr(shown, "stdout", "") or ""))
    return []


def unlanded(
    project: str, base: str, alerts: list[dict], locks: dict[str, dict[str, list[str]]]
) -> tuple[list[dict], str]:
    """`(the alerts the base's lock has not answered, a line for the record naming the
    packages it has)`; the line is "" when it answered none."""
    landed = sorted({package_of(a) for a in alerts if patched_on_base(a, locks)})
    if not landed:
        return alerts, ""
    return [a for a in alerts if not patched_on_base(a, locks)], (
        f"{project} -- {WORKFLOW}: origin/{base} already locks {', '.join(landed)} "
        "past its open alerts, which close when Dependabot rescans"
    )


def failed_log(gh: Gh, run: dict) -> str:
    done = gh("run", "view", str(run.get("databaseId", "")), "--log-failed")
    return str(getattr(done, "stdout", "") or "") if getattr(done, "returncode", 1) == 0 else ""


# --- one project ---------------------------------------------------------------------


def _sibling_lines(project_dir: Path, names: list[str]) -> list[str]:
    """Where each unfetchable dependency comes from, and the ref this repo's CI pins it at."""
    sources = worktree_env.path_sources(project_dir)
    lines = []
    for name in names:
        path = next((p for p in sources if p.rstrip("/").rsplit("/", 1)[-1] == name), "")
        pin = worktree_env.pinned_ref(project_dir, name)
        declared = f"declared as a [tool.uv.sources] path, {path}" if path else "a path dependency"
        pinned = f"; the PR gate checks it out at {pin}" if pin else ""
        lines.append(f"- {name}: {declared}{pinned}")
    return lines


def ran_on(run: dict) -> str:
    """`run on 135bfa8 at 2026-10-04T20:22:50Z`: what a fixer holds against the base's
    log to tell a run that predates a fix from one that outlived it."""
    sha = str(run.get("headSha", "") or "")[:7] or "an unknown commit"
    return f"run on {sha} at {run.get('createdAt', '') or 'an unknown time'}"


def recurring(run: dict) -> str:
    """`; its last 5 runs failed, the first at <time>` for a job failing run after run --
    a fix that answers one run is not a fix for that job -- and `; 1 run in a row failed`
    for a first failure, which may be a registry's rate limit gone by the next run; ""
    for a run the pass did not count."""
    count = run.get("failedRuns", 0)
    if not isinstance(count, int) or count < 1:
        return ""
    if count == 1:
        return "; 1 run in a row failed"
    return f"; its last {count} runs failed, the first at {run.get('failingSince', '')}"


def security_packages(job: str) -> list[str]:
    """The packages a security job (`uv in /. for filelock`) updates, normalized; empty
    for a version job, which runs off the config on a schedule."""
    parsed = _JOB.fullmatch(job)
    if parsed is None or " for " not in parsed[2]:
        return []
    named = parsed[2].split(" for ", 1)[1]
    return [_norm(name) for name in re.split(r",\s*|\s+and\s+", named) if name.strip()]


def failed_packages(runs: Iterable[dict]) -> frozenset[str]:
    """The packages whose own security job is among `runs`, the failing ones."""
    return frozenset(p for run in runs for p in security_packages(update_job(run)))


def drop_closed(runs: list[dict], alerted: set[str] | None) -> tuple[list[dict], list[str]]:
    """`(the runs still live, a line per security job no open alert names)`.

    Dependabot runs a security job only while an alert on its package is open, so once
    every one has closed, the job's last failed run is its newest for good. ibkr_trader's
    `uv in /. for filelock` died on data-lake on 12-05, its alerts closed on 12-06, and
    the fleet audit read the same unfetchable red every day after (2305322d). `alerted`
    None -- the alerts could not be read -- closes nothing.
    """
    if alerted is None:
        return runs, []
    gone = [
        run
        for run in runs
        if (packages := security_packages(update_job(run)))
        and not any(p in alerted for p in packages)
    ]
    return [run for run in runs if run not in gone], [
        f"{update_job(run)} failed ({ran_on(run)}), and no alert on "
        f"{', '.join(security_packages(update_job(run)))} is open, so Dependabot never runs it again"
        for run in gone
    ]


def drop_retired(
    runs: list[dict], entries: list[tuple[str, str]], base: str
) -> tuple[list[dict], list[str]]:
    """`(the runs of jobs `entries` still runs, a line per run of one it no longer does)`."""
    gone = [run for run in runs if retired(update_job(run), entries)]
    return [run for run in runs if run not in gone], [
        f"{update_job(run)} failed ({ran_on(run)}), and origin/{base}'s config no longer runs it"
        for run in gone
    ]


def read_runs(
    gh: Gh,
    read_entries: Callable[[], list[tuple[str, str]]] = list,
    base: str = "main",
    alerted: set[str] | None = None,
) -> tuple[list[tuple[dict, list[str]]], list[dict], list[str]]:
    """`(failing jobs read, with what each still says; every failing run still counted;
    a line per run a later merge answered, the config no longer runs or no open alert
    will run again)`.

    A job `read_entries` no longer runs, and a security job no package in `alerted` (the
    open alerts' packages; None, unknown) names (`drop_closed`), is a line for the
    record, before any log is read, so it takes no slot from a job that still runs
    (`LOGS_READ`). The config is asked only when something is failing, because reading
    it fetches.

    A run's handled errors that a bump merged since answers are dropped
    (`answered_since`), and a run left saying nothing is not failing at all: it is a
    line for the record until Dependabot runs the job again. So is a handled error
    when the merged PRs cannot be read: whether one answered it is unknown, and the
    next pass asks again.
    """
    failing_runs = failing_updates(update_runs(gh))
    entries = read_entries() if failing_runs else []
    failing_runs, notes = drop_retired(failing_runs, entries, base)
    failing_runs, closed = drop_closed(failing_runs, alerted)
    notes += closed
    logs = [(run, failed_log(gh, run)) for run in failing_runs[:LOGS_READ]]
    read = [(run, run_errors(log), error_details(log)) for run, log in logs]
    handled = any(_HANDLED_ENTRY.fullmatch(e) for _, said, _ in read for e in said)
    merged = merged_prs(gh) if handled else []
    failing, stale = [], []
    for run, said, details in read:
        live, note = still_said(run, said, merged)
        if note:
            stale.append(run)
            notes.append(note)
        else:
            # A copy carries the details, so `stale` and the count compare the originals.
            failing.append(({**run, DETAILS: details} if details else run, live))
    return failing, [run for run in failing_runs if run not in stale], notes


def still_said(run: dict, said: list[str], merged: list[dict] | None) -> tuple[list[str], str]:
    """`(what `run` says that no merge since answers, "")`, or `([], a line for the
    record)` when it said something and a merge -- or an unreadable list -- answers all."""
    answered = {e: _answer(e, run, merged) for e in said}
    live = [e for e in said if not answered[e]]
    if not said or live:
        return live, ""
    by = ", ".join(sorted(set(answered.values())))
    said_since = UNREAD if by == UNREAD else f"{by} answered it since"
    return [], f"{update_job(run)} failed ({ran_on(run)}), and {said_since}"


def evidence_text(
    project: str, failing: list[tuple[dict, list[str]]], alerts: list[dict], wanted: dict[str, str]
) -> str:
    """The Markdown the fixer reads first: every failing job, every unanswered alert, and
    every other open alert with why it is not asked for."""
    lines = [f"# What Dependabot cannot do in {project}", ""]
    if failing:
        lines += ["## Failing update jobs", ""]
        for run, errors in failing:
            where = f"{ran_on(run)}{recurring(run)}"
            lines.append(f"- {update_job(run)} -- {run.get('url', '')} ({where})")
            details = run.get(DETAILS) or {}
            lines += [
                f"  - {error} -- {details[error]}" if error in details else f"  - {error}"
                for error in errors
            ] or ["  - (no error line in the log)"]
        lines.append("")
    if wanted:
        lines += ["## Open alerts no PR answers", ""]
        for package in sorted(wanted):
            lines.append(f"- {package}: bump to {wanted[package]} or later")
            for alert in alerts:
                if package_of(alert) == package:
                    advisory = alert.get("security_advisory") or {}
                    summary = advisory.get("summary", "") if isinstance(advisory, dict) else ""
                    lines.append(f"  - {alert.get('html_url', '')} {summary}".rstrip())
        lines.append("")
    if left := left_out(alerts, wanted):
        lines += ["## Open alerts not asked for here", "", *left, ""]
    return "\n".join(lines)


def _title(project: str, wanted: dict[str, str], failing: int) -> str:
    parts = [f"{len(wanted)} package(s) with alerts no PR answers"] if wanted else []
    parts += [f"{failing} update job(s) failing"] if failing else []
    return f"Dependabot in {project}: {', '.join(parts)}"


def _alerts_page(alerts: list[dict]) -> str:
    url = str(alerts[0].get("html_url", "")) if alerts else ""
    return url.rsplit("/", 1)[0] if url else ""


def _alerts_wanted(
    project: str,
    base: str,
    git: Gh,
    gh: Gh,
    alerts: list[dict],
    pick: Callable[[list[dict], list[dict]], dict[str, str]],
) -> tuple[list[dict], dict[str, str], str, str]:
    """`(the alerts the base has not answered, those `pick` wants given the open PRs, the
    rescan line, the line saying they wait)`; each line "" when it has nothing to say."""
    alerts, rescan = unlanded(project, base, alerts, base_locks(git, base, alerts))
    prs = open_prs(gh) if alerts else []
    if prs is None:
        # Read as no PR, every alert is unanswered, and an open PR may answer each one.
        held = f"{project} -- {WORKFLOW}: the open PRs could not be read, so its alerts wait"
        return [], {}, rescan, held
    return alerts, pick(alerts, prs) if alerts else {}, rescan, ""


def read_project(
    project: str,
    project_dir: Path,
    root: Path,
    now: _dt.datetime,
    gh: Gh,
    git: sweep.Git | None = None,
) -> tuple[fix_plan.Failure | None, str]:
    """`(failure, note)`: a failure when a session has something to do, a line for the
    record when Dependabot is red on what no session can change or a merge has answered
    since its run or alert, neither when green."""
    git = git or sweep.git_for(project_dir)
    base = tb.detect_default_branch(git, fallback="main")
    read = read_alerts(gh)
    alerted = {package_of(a) for a in read} if read is not None else None
    failing, failing_runs, answered = read_runs(gh, lambda: base_entries(git, base), base, alerted)
    stale = "; ".join(f"{project} -- {WORKFLOW}: {line}" for line in answered)
    errors = [e for _, run_said in failing for e in run_said] or [
        f"run {update_job(run)}: failed" for run, _ in failing
    ]
    pick = partial(unanswered, now=now, failed=failed_packages(failing_runs))
    alerts, wanted, rescan, held = _alerts_wanted(project, base, git, gh, read or [], pick)
    stale = "; ".join(filter(None, [stale, rescan, held]))
    sig = signature(errors, wanted)
    if not sig:
        return None, stale
    names = unfetchable(sig)
    if not actionable(sig):
        unfetched = (
            f"{project} -- {WORKFLOW} fails only because it cannot fetch the path "
            f"dependency {', '.join(names)}, and every alert has a PR or a merged bump: "
            f"nothing to send. A source Dependabot can fetch for it would turn it green."
        )
        return None, "; ".join(filter(None, [unfetched, rescan]))
    failure = fix_plan.Failure(
        kind=fix_plan.DEPENDABOT,
        project=project,
        number=0,
        title=_title(project, wanted, len(failing_runs)),
        url=str(failing_runs[0].get("url", "")) if failing_runs else _alerts_page(alerts),
        base=base,
        workflow=WORKFLOW,
        signature=sig,
    )
    where = root / gate_evidence.evidence_slot(failure)
    where.mkdir(parents=True, exist_ok=True)
    text = evidence_text(project, failing, alerts, wanted)
    if names:
        text += "\n## Path dependencies Dependabot cannot fetch\n\n"
        text += "\n".join(_sibling_lines(project_dir, names)) + "\n"
    (where / EVIDENCE_FILE).write_text(text, encoding="utf-8")
    return replace(failure, evidence=str(where)), stale


def collect(
    projects_root: Path,
    projects: list[str],
    now: _dt.datetime | None = None,
    gh_for=sweep.gh_for,
    state_path: Path = update_coverage.STATE,
    opener: update_coverage.Opener = update_coverage.fetch,
) -> tuple[list[fix_plan.Failure], list[str]]:
    """Every registered checkout's Dependabot red: `(failures, notes for the record)`.

    A project with none is read for what no updater moves (`update_coverage`), so an alert
    never shares a session with a runtime migration.
    """
    now = now or _dt.datetime.now(_dt.UTC)
    root = gate_evidence.evidence_root(projects_root)
    failures: list[fix_plan.Failure] = []
    notes: list[str] = []
    state = update_coverage.load(state_path)
    update_coverage.releases(state, now, opener)
    majors = service_majors.Majors(state, now)
    for project in projects:
        project_dir = projects_root / project
        if not project_dir.is_dir():
            continue
        gh = gh_for(project_dir)
        failure, note = read_project(project, project_dir, root, now, gh)
        if failure is None:
            git = sweep.git_for(project_dir)
            base = tb.detect_default_branch(git, fallback="main")
            source = update_coverage.Source(project, base, git, partial(open_prs, gh), majors)
            failure = update_coverage.failure(source, root, state, now)
        failures += [failure] if failure else []
        notes += [note] if note else []
    state["read"] = now.isoformat()
    update_coverage.save(state_path, state)
    return failures, notes
