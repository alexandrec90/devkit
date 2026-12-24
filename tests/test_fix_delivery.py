"""`scripts/fix_delivery.py`: a devkit fix a project cannot have until a tag carries it.

71c34c35: a second fixer went at tvshell #177 four minutes after devkit #1264, the fix for
it, merged and before any release carried it, so there was nothing it could change.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_budget
import fix_delivery
import fix_verify
import sweep

URL = "https://github.com/o/devkit/pull/1264"
BRANCH = "agent/fix-harness-ledger-1224-12"
RESOLVED = "2026-12-24T11:28:45+00:00"
MERGED_AT = "2026-12-24T11:30:50Z"
VENDORED = ".claude/fixer.md"


def git(where: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(where), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def commit(where: Path, path: str) -> str:
    target = where / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(path, encoding="utf-8")
    git(where, "add", "-A")
    git(where, "commit", "-q", "--no-verify", "-m", path)
    return git(where, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    """devkit's origin and a clone of it, at v1."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    commit(origin, "seed.txt")
    git(origin, "tag", "v1")
    git(tmp_path, "clone", "-q", origin.as_posix(), "devkit")
    return origin


def devkit(repo: Path, *prs: fix_verify.Pr) -> fix_delivery.Devkit:
    asked: list[tuple[str, str]] = []

    def lookup(project: str, what: str) -> list[fix_verify.Pr]:
        asked.append((project, what))
        assert project == "devkit"
        return list(prs)

    return fix_delivery.Devkit(lookup, sweep.git_for(repo.parent / "devkit"))


def merged(sha: str, at: str = MERGED_AT) -> fix_verify.Pr:
    return fix_verify.Pr("MERGED", at, URL, sha)


def test_a_vendored_fix_is_not_delivered_until_a_tag_holds_it(repo):
    sha = commit(repo, VENDORED)
    here = devkit(repo, merged(sha))
    assert here.wait(URL, "MERGED") == fix_delivery.UNRELEASED
    assert fix_delivery.UNRELEASED not in fix_budget.SETTLED
    why = here.holds(BRANCH, RESOLVED)
    assert why == f"waits on {URL}: {fix_delivery.UNRELEASED.lower()}"
    assert fix_budget.site_held(why) == "", "a devkit PR is no site"
    git(repo, "tag", "v2")  # on origin only: the tag is fetched, not assumed here
    assert here.wait(URL, "MERGED") == "MERGED"
    assert here.holds(BRANCH, RESOLVED) == ""


def test_a_fix_no_release_delivers_is_settled_by_its_merge(repo):
    """Releases are cut only for what a project receives, so waiting for one would not end."""
    here = devkit(repo, merged(commit(repo, "scripts/fix_send.py")))
    assert here.wait(URL, "MERGED") == "MERGED" and here.holds(BRANCH, RESOLVED) == ""


def test_only_a_merged_devkit_pr_is_asked_about(repo):
    here = devkit(repo, merged(commit(repo, VENDORED)))
    other = "https://github.com/o/data-lake/pull/66"
    assert here.wait(other, "MERGED") == "MERGED"
    assert here.wait("https://tracker.example/api", "ANSWERS") == "ANSWERS"
    for state in ("OPEN", "CLOSED", ""):
        assert here.wait(URL, state) == state


def test_an_open_fix_holds_and_a_closed_one_does_not(repo):
    held = devkit(repo, fix_verify.Pr("OPEN", "", URL)).holds(BRANCH, RESOLVED)
    assert held == f"waits on {URL}: open"
    assert devkit(repo, fix_verify.Pr("CLOSED", "", URL)).holds(BRANCH, RESOLVED) == ""


def test_a_reused_branch_names_the_pr_that_came_after_the_resolution(repo):
    older = merged(commit(repo, VENDORED), at="2026-12-23T00:00:00Z")
    assert devkit(repo, older).holds(BRANCH, RESOLVED) == ""


def test_a_fix_still_in_its_devkit_tree_holds_until_its_pr_opens(repo):
    here = devkit(repo)
    assert here.holds(BRANCH, RESOLVED) == "", "a branch of some other repository"
    git(repo.parent / "devkit", "branch", BRANCH)
    assert here.holds(BRANCH, RESOLVED).startswith(f"{fix_delivery.UNOPENED}{BRANCH}")


@pytest.mark.parametrize("pr", ["", "-", "https://github.com/o/tvshell/pull/9"])
def test_a_resolution_naming_no_devkit_fix_holds_nothing(repo, pr):
    here = devkit(repo, merged(commit(repo, VENDORED)))
    assert here.holds(pr, RESOLVED) == ""


def test_what_cannot_be_read_holds_nothing(repo, tmp_path):
    """A hold nothing could lift is worse than a session that finds nothing to do."""

    def refused(project, what):
        raise fix_verify.Unanswered("rate limit")

    unread = fix_delivery.Devkit(refused, sweep.git_for(repo.parent / "devkit"))
    assert unread.wait(URL, "MERGED") == "MERGED" and unread.holds(BRANCH, RESOLVED) == ""
    for sha in ("", "0" * 40):
        assert devkit(repo, merged(sha)).wait(URL, "MERGED") == "MERGED"
    nowhere = fix_delivery.Devkit(lambda p, w: [merged("0" * 40)], sweep.git_for(tmp_path / "x"))
    assert nowhere.holds(BRANCH, RESOLVED) == ""


def test_at_reads_the_merge_commit_github_names(repo):
    sha = commit(repo, VENDORED)
    row = (
        f'{{"state": "closed", "merged_at": "{MERGED_AT}", "html_url": "{URL}", '
        f'"merge_commit_sha": "{sha}"}}'
    )

    def gh(*args):
        assert args == ("api", "repos/{owner}/{repo}/pulls/1264")
        return subprocess.CompletedProcess(args, 0, row, "")

    where = repo.parent
    here = fix_delivery.at(where, where / "devkit", lambda _path: gh, sweep.git_for)
    assert here.wait(URL, "MERGED") == fix_delivery.UNRELEASED
