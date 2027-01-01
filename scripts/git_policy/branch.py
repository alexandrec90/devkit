"""The policy proper: which branch may take a commit, and which may take a push.

Everything here is a *decision* about a ref, reached from git and GitHub and returning a
`Decision` rather than printing or exiting. That is what makes the whole tier testable
against a fake runner, and it is why the dispatcher -- which does print and exit -- is a
separate module.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from urllib.parse import quote, urlparse

from ._core import (
    ALWAYS_PROTECTED,
    DEFAULT_REMOTE,
    FAIL_CLOSED_KEY,
    PROTECTED_BRANCH_KEY,
    RELEASE_TAG_RE,
    REMOTE_KEY,
    SKIP_ENV_VAR,
    Decision,
    MergedPR,
    PushUpdate,
    Runner,
    TagUpdate,
    _config_bool,
    _config_value,
    _config_values,
    _git,
    _is_deletion,
    _OFF_VALUES,
    _stdout,
    run_command,
)


def default_branch(runner: Runner, remote: str) -> str:
    """Resolve a remote's default branch locally, with main/master fallbacks."""
    symbolic = _stdout(
        _git(runner, "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD")
    )
    prefix = f"{remote}/"
    if symbolic.startswith(prefix):
        return symbolic[len(prefix) :]
    for candidate in ("main", "master"):
        exists = _git(
            runner,
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/remotes/{remote}/{candidate}",
        )
        if exists.returncode == 0:
            return candidate
    return ""


def protected_branches(runner: Runner, remote: str) -> frozenset[str]:
    configured = set(_config_values(runner, PROTECTED_BRANCH_KEY))
    detected = default_branch(runner, remote)
    if detected:
        configured.add(detected)
    return frozenset(ALWAYS_PROTECTED | configured)


def github_repo(remote_url: str) -> str | None:
    """Return OWNER/REPO for github.com HTTPS/SSH/scp URLs; otherwise None."""
    value = remote_url.strip()
    if not value:
        return None

    host = ""
    path = ""
    if "://" in value:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        path = parsed.path
    else:
        match = re.fullmatch(r"(?:[^@/\s]+@)?([^:/\s]+):(.+)", value)
        if not match:
            return None
        host, path = match.groups()
        host = host.lower()

    if host != "github.com":
        return None
    path = path.strip("/").removesuffix(".git")
    parts = path.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return "/".join(parts)


def _pr_list_merged(runner: Runner, repo: str, branch: str) -> MergedPR:
    argv = [
        "gh",
        "pr",
        "list",
        "--repo",
        repo,
        "--head",
        branch,
        "--state",
        "merged",
        "--limit",
        "1",
        "--json",
        "number,url,mergedAt",
    ]
    result = runner(argv)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "gh exited unsuccessfully").strip()
        return MergedPR(error=detail)
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as error:
        return MergedPR(error=f"gh returned invalid JSON: {error}")
    if not isinstance(payload, list):
        return MergedPR(error="gh returned an unexpected response")
    if not payload:
        return MergedPR()
    first = payload[0]
    if not isinstance(first, dict):
        return MergedPR(error="gh returned an unexpected pull-request record")
    url = first.get("url")
    return MergedPR(url=url if isinstance(url, str) else f"{repo} merged PR")


def _rest_merged_pr(runner: Runner, repo: str, branch: str) -> MergedPR:
    """The same question over the REST API, for when the GraphQL half of gh is down.

    `state=closed` includes every merged PR; `merged_at` tells the merged ones from
    the merely closed. The branch is percent-encoded because a task branch routinely
    holds `/` and may hold characters a query value cannot.
    """
    owner = repo.split("/", 1)[0]
    head = quote(f"{owner}:{branch}", safe=":")
    argv = ["gh", "api", f"repos/{repo}/pulls?state=closed&head={head}&per_page=100"]
    result = runner(argv)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "gh api exited unsuccessfully").strip()
        return MergedPR(error=detail)
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as error:
        return MergedPR(error=f"gh api returned invalid JSON: {error}")
    if not isinstance(payload, list):
        return MergedPR(error="gh api returned an unexpected response")
    for item in payload:
        if isinstance(item, dict) and item.get("merged_at"):
            url = item.get("html_url")
            return MergedPR(url=url if isinstance(url, str) else f"{repo} merged PR")
    return MergedPR()


def merged_pr(runner: Runner, repo: str, branch: str) -> MergedPR:
    """Whether a PR from `branch` has merged, asked over both APIs before failing.

    `gh pr list` rides GraphQL, and GraphQL has been observed returning 503 while REST
    answered fine -- which, with `failClosed` defaulting on, blocked a commit and a
    push over an outage in the transport rather than any fact about the branch. The
    REST fallback asks the same question over the other API before the error is
    allowed to become a decision; only both failing reports one.
    """
    primary = _pr_list_merged(runner, repo, branch)
    if not primary.error:
        return primary
    fallback = _rest_merged_pr(runner, repo, branch)
    if fallback.error:
        return MergedPR(error=f"{primary.error} (REST fallback: {fallback.error})")
    return fallback


def _parse_ref_updates(raw: str, prefix: str) -> tuple[tuple[str, str, str, str, str], ...]:
    """The `<local ref> <local oid> <remote ref> <remote oid>` lines under `prefix`.

    Malformed lines are dropped rather than raising: this parses git's stdin inside a
    hook, where a line nobody anticipated must not take the push down.
    """
    parsed: list[tuple[str, str, str, str, str]] = []
    for line in raw.splitlines():
        fields = line.split()
        if len(fields) != 4:
            continue
        local_ref, local_oid, remote_ref, remote_oid = fields
        if not remote_ref.startswith(prefix):
            continue
        name = remote_ref[len(prefix) :]
        if name:
            parsed.append((local_ref, local_oid, remote_ref, remote_oid, name))
    return tuple(parsed)


def parse_push_updates(raw: str) -> tuple[PushUpdate, ...]:
    """The branch updates in a pre-push payload. Tag lines are `parse_tag_updates`'s."""
    return tuple(PushUpdate(*fields) for fields in _parse_ref_updates(raw, "refs/heads/"))


def parse_tag_updates(raw: str) -> tuple[TagUpdate, ...]:
    """The tag updates in a pre-push payload.

    These were parsed by nothing at all until a hand-pushed `v0.9.0` got through: the
    branch parser drops every `refs/tags/` line, which made a tag-only push a payload
    the policy saw as empty and waved through.
    """
    return tuple(TagUpdate(*fields) for fields in _parse_ref_updates(raw, "refs/tags/"))


def release_tag_decision(raw_updates: str) -> Decision:
    """Refuse a push that creates or moves a release tag.

    Pure -- no git, no network -- so it holds in a repo with no remote, no GitHub, or
    no `gh`, and cannot be the thing that makes a push hang.

    A *deletion* is deliberately allowed. Deleting is the recovery move when a bad tag
    is already published, and the rest of the pre-push policy exempts deletions for the
    same reason: this gate exists to stop an unverified tag being published, not to trap
    one that already was.
    """
    tags = sorted(
        {
            update.tag
            for update in parse_tag_updates(raw_updates)
            if not update.deletion and RELEASE_TAG_RE.fullmatch(update.tag)
        }
    )
    if not tags:
        return Decision()
    rendered = ", ".join(f"'{tag}'" for tag in tags)
    return Decision(
        errors=(
            f"push of release tag {rendered} blocked: a release tag is what consumers "
            "pin, so it must be cut by the release workflow that runs lint and the full "
            "suite against the exact commit first (devkit: `gh workflow run release.yml "
            "-f version=<tag> -f phase=tag`, after its prepare PR has merged). "
            f"To push it by hand anyway, set {SKIP_ENV_VAR}=1.",
        )
    )


# Where agent-terminal keeps, in one PC's repository, what it carries between PCs: `carry/`
# for a session's uncommitted files, `before/` for what a worktree held before another PC's
# version replaced it.
CARRY_REFS = "refs/agent-terminal/"


def carry_ref_decision(raw_updates: str) -> Decision:
    """Refuse a push of agent-terminal's own refs, or to them, a `--mirror` or a wide
    refspec included. They hold uncommitted files, and a remote may be public. A deletion
    is allowed, as a tag's is: it takes one that got out back. Pure."""
    refs = set()
    for line in raw_updates.splitlines():
        fields = line.split()
        if len(fields) == 4 and not _is_deletion(fields[0], fields[1]):
            refs |= {ref for ref in (fields[0], fields[2]) if ref.startswith(CARRY_REFS)}
    if not refs:
        return Decision()
    return Decision(
        errors=(
            f"push of {', '.join(sorted(refs))} blocked: agent-terminal keeps a session's "
            "uncommitted files there, for this PC alone. Push the branch by name instead "
            "of every ref.",
        )
    )


RELEASE_WORKFLOW = ".github/workflows/release.yml"


def tag_push_is_the_release(workflow: str) -> bool:
    """Whether a project's release workflow is *started* by the tag push, so pushing the
    tag is its release flow rather than a way round it. Pure.

    devkit's `release.yml` is dispatched and pushes the tag itself after the suite passes
    on it, which is what `release_tag_decision` holds a hand push to. A project whose
    release runs on `push: tags:` and offers no `workflow_dispatch` has no other way to
    cut one, and refusing the push left skinamp's first release behind the skip variable
    (0b32da85). No workflow, or one that can be dispatched, keeps the refusal."""
    if not workflow or "workflow_dispatch" in workflow:
        return False
    return re.search(r"^\s*tags\s*:", workflow, re.MULTILINE) is not None


def _remote_url(runner: Runner, remote: str, supplied_url: str = "") -> str:
    configured = _stdout(_git(runner, "remote", "get-url", remote))
    return configured or supplied_url


def _merged_decision(
    runner: Runner,
    repo: str | None,
    branch: str,
    fail_closed: bool,
    action: str,
) -> Decision:
    if repo is None:
        return Decision()
    result = merged_pr(runner, repo, branch)
    if result.url:
        # The remedy is named because the refusal alone is a dead end, and an agent
        # reading it goes looking for an override. The case that produced this: a
        # branch whose first PR had merged still had a *second*, open PR on it, and
        # the fix for that PR's failing gate could not be committed or pushed at all.
        # The retirement is still right -- the merged commits are on the default
        # branch, so a push here would reopen settled history -- but "permanently"
        # with nothing after it reads as "there is no way to do this", and what the
        # session actually needed was one `git switch -c`. Said unconditionally
        # rather than after checking for an open PR: that check is another `gh` call
        # on every commit, and the answer does not change the remedy.
        return Decision(
            errors=(
                f"{action}: branch '{branch}' is permanently retired because its PR merged "
                f"({result.url}). A name is retired once, for good, and an open PR still "
                f"on it does not lift that. Carry the work to a new branch: "
                f"git switch -c <new-name> -- an open PR's head can be repointed, or it "
                f"can be replaced by a PR from the new branch.",
            )
        )
    if not result.error:
        return Decision()
    message = f"{action}: could not verify whether '{branch}' already merged: {result.error}"
    return Decision(errors=(message,)) if fail_closed else Decision(warnings=(message,))


def policy_skipped(env: Mapping[str, str]) -> bool:
    """True when `SKIP_ENV_VAR` is set to anything that does not read as "off"."""
    return env.get(SKIP_ENV_VAR, "").strip().lower() not in _OFF_VALUES


DETACHED_HEAD = (
    "commit blocked on detached HEAD; create a fresh branch from the parked commit first"
)
# Mid-merge, `git switch -c` refuses ("cannot switch branch while merging") and
# `git checkout -b` succeeds by dropping MERGE_HEAD, so the merge commit is silently
# lost (86eaa68b). Naming the branch and pointing HEAD at it keeps both.
DETACHED_MID_MERGE = (
    "commit blocked on detached HEAD mid-merge; put the merge on a fresh branch without "
    "leaving it: git branch <new-name> HEAD && git symbolic-ref HEAD refs/heads/<new-name> "
    "(`git switch -c` refuses while merging, and `git checkout -b` drops the merge)"
)


def detached_head_error(runner: Runner) -> str:
    """The refusal for a commit on a detached HEAD, naming the remedy that works there."""
    merging = _git(runner, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0
    return DETACHED_MID_MERGE if merging else DETACHED_HEAD


# What an agent CLI sets in every shell it runs: Claude Code `CLAUDECODE`, Codex
# `CODEX_THREAD_ID`. A person's own terminal sets neither, nor does a scheduled job.
AGENT_ENV_MARKERS = ("CLAUDECODE", "CODEX_THREAD_ID")
# Where `claude --worktree`, EnterWorktree and the fix pass cut a session's tree, by
# shape as `worktree_env.AGENT_TIERS` holds it. Copied from `worktree_tiers.DEFAULT_TIER`
# on purpose: this package is installed into `~/.devkit/git-hooks` with no checkout in
# reach, so it cannot import it; `tests/test_git_policy.py` holds the two equal.
SESSION_TREE_SEGMENTS = (".claude", "worktrees")
SESSION_TREES = "/".join(SESSION_TREE_SEGMENTS)


def agent_session(env: Mapping[str, str]) -> bool:
    """Whether this commit comes from an agent session's shell (`AGENT_ENV_MARKERS`)."""
    return any(env.get(name, "").strip() for name in AGENT_ENV_MARKERS)


def _norm(path: str) -> str:
    return path.strip().replace("\\", "/").rstrip("/").lower()


def session_trees_off(porcelain: str, top: str) -> list[str]:
    """The session trees hanging off `top` when `top` is the main checkout, else none.

    The main checkout is the first entry `git worktree list` gives; a linked tree, a box
    included, is never one, so a commit there is always the right place. Pure.
    """
    listed = [
        line.removeprefix("worktree ").strip()
        for line in porcelain.splitlines()
        if line.startswith("worktree ")
    ]
    if not listed or _norm(listed[0]) != _norm(top):
        return []
    nested = f"{_norm(top)}/{SESSION_TREES}/"
    return [path for path in listed[1:] if _norm(path).startswith(nested)]


def shared_checkout_error(runner: Runner, env: Mapping[str, str]) -> str:
    """The refusal for an agent session committing in a main checkout that session trees
    hang off; `""` when this is not that.

    Every tab and session of a project shares that checkout, so a branch cut or an edit
    left there lands in all of them: on 2026-12-18 an agent-terminal session whose tree
    `/land` had seen reaped cut a branch in the main checkout and left 27 uncommitted
    files. The commit is the last moment git lets anything here speak, and the refusal
    names the way out. A person committing by hand is not refused: the checkout is theirs.
    """
    if not agent_session(env):
        return ""
    top = _stdout(_git(runner, "rev-parse", "--show-toplevel"))
    listing = _stdout(_git(runner, "worktree", "list", "--porcelain"))
    if not top or not listing:
        return ""
    trees = session_trees_off(listing, top)
    if not trees:
        return ""
    return (
        f"commit blocked: this agent session is working in {top}, the main checkout "
        f"{len(trees)} session worktree(s) under {SESSION_TREES}/ hang off, which every "
        "session on this project shares. Open a fresh worktree (EnterWorktree) and work "
        "there: carry these edits over with `git stash push -u -m <tag>` here and "
        "`git stash apply <sha>` in the new tree, then put this checkout back on its "
        f"default branch. To commit here anyway, set {SKIP_ENV_VAR}=1."
    )


def evaluate_pre_commit(
    runner: Runner = run_command, env: Mapping[str, str] | None = None
) -> Decision:
    shared = shared_checkout_error(runner, env or {})
    if shared:
        return Decision(errors=(shared,))
    branch_result = _git(runner, "branch", "--show-current")
    if branch_result.returncode != 0:
        return Decision(errors=("commit blocked: could not determine the current branch",))
    branch = branch_result.stdout.strip()
    if not branch:
        return Decision(errors=(detached_head_error(runner),))

    remote = _config_value(runner, REMOTE_KEY, DEFAULT_REMOTE)
    remote_url = _remote_url(runner, remote)

    # A repo with no remote has no PR to route through -- no GitHub repo, no base
    # branch, nothing to merge into. Enforcing "go via a PR" there does not redirect
    # the commit, it refuses the only commit that is possible. `core.hooksPath` is
    # global, so this fires in every throwaway repo on the machine: it blocked
    # `new-project.py`'s initial commit (which lands on the default branch *before*
    # the GitHub repo is created, deliberately) and every pytest fixture that builds a
    # scratch repo. Neither is caught by CI, where no global hook is installed.
    #
    # This does not weaken the policy: every repo it exists to protect has an origin.
    if not remote_url:
        return Decision()

    protected = protected_branches(runner, remote)
    if branch in protected:
        return Decision(
            errors=(
                f"commit blocked on protected branch '{branch}'; create a fresh task branch first",
            )
        )

    repo = github_repo(remote_url)
    fail_closed = _config_bool(runner, FAIL_CLOSED_KEY, True)
    return _merged_decision(runner, repo, branch, fail_closed, "commit blocked")


def evaluate_pre_push(
    remote: str,
    supplied_url: str,
    raw_updates: str,
    runner: Runner = run_command,
) -> Decision:
    carried = carry_ref_decision(raw_updates)
    if not carried.ok:
        return carried
    # Before the branch checks, and before their early return: a `git push --tags` or a
    # `push.followTags` ride-along carries no branch update at all, so anything that
    # reads `updates` first has already decided there is nothing to check.
    tag_decision = release_tag_decision(raw_updates)
    if not tag_decision.ok and not tag_push_is_the_release(
        _stdout(_git(runner, "show", f"HEAD:{RELEASE_WORKFLOW}"))
    ):
        return tag_decision

    updates = tuple(update for update in parse_push_updates(raw_updates) if not update.deletion)
    if not updates:
        return Decision()

    protected = protected_branches(runner, remote)
    protected_updates = sorted({update.branch for update in updates if update.branch in protected})
    if protected_updates:
        rendered = ", ".join(f"'{branch}'" for branch in protected_updates)
        return Decision(
            errors=(f"push to protected branch {rendered} blocked; push a task branch",)
        )

    repo = github_repo(_remote_url(runner, remote, supplied_url))
    fail_closed = _config_bool(runner, FAIL_CLOSED_KEY, True)
    errors: list[str] = []
    warnings: list[str] = []
    for branch in sorted({update.branch for update in updates}):
        decision = _merged_decision(runner, repo, branch, fail_closed, "push blocked")
        errors.extend(decision.errors)
        warnings.extend(decision.warnings)
    return Decision(tuple(errors), tuple(warnings))
