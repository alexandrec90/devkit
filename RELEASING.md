# Releasing devkit

One bad tag here reddens every consumer, and one *missing* tag quietly breaks every
project generated after the feature it was supposed to carry. Both have happened. This
is the checklist that prevents them.

## Why a tag is not optional

Three things pin a devkit **tag**, never a branch:

| Pin | Where | Consequence of a stale tag |
| --- | --- | --- |
| `rev:` | a consumer's `.pre-commit-config.yaml` | pre-commit resolves hook ids **strictly** — against a tag that predates a hook, the consumer's next commit aborts with "hook not found" |
| `ref:` | a consumer's PR gate drift job | the drift check compares the vendored tree against the wrong revision |
| `FALLBACK_DEVKIT_REF` | `scripts/new-project.py` | every newly generated project pins it into both files above |

`new-project.py` resolves the ref as `latest_devkit_tag() or FALLBACK_DEVKIT_REF`. Both
paths normally return the same thing, so **a feature that is not tagged does not exist
as far as a generated project is concerned**, no matter that it is on `main`.

The same holds for a project that already exists: `upgrade-project.py` pulls from a
worktree at the newest tag, so an untagged MANIFEST change is invisible to a consumer
that has just upgraded — and to everyone reading its green gate. That run now names the
vendored files main carries and the tag does not (`unreleased_vendored_changes`); when it
does, the fix is a release, not a re-run.

## Nobody cuts a release

**`devkit-release` fires nightly at 02:00 and cuts one when, and only when, `green`
carries something a consumer cannot otherwise reach and the last release is a week old**
(`release-pipeline.RELEASE_EVERY`). That is the intended path now.

**A fix a broken project waits for does not wait for the week.** A line `Release: now` on
its own in the commit's message, which is the PR's description, releases everything `green`
carries as soon as it does. Use it for nothing else: every release opens an adoption PR in
every project. Running `scripts/release-pipeline.py` by hand never waits either.

## A release is cut from `green`, not from main's tip

`green` (`refs/heads/green`, moved by `green-ref.py` and the fix trigger) is the newest
default-branch commit whose gate passed. A release is that commit plus the
`FALLBACK_DEVKIT_REF` bump, **whatever main's tip is doing**: on 2026-11-26 main stayed
red for over an hour as merges each added a red, and a release cut from the tip could
only carry that red, so none went out and five projects waited on one. So:

| | What it is |
| --- | --- |
| the release branch | `release/vX.Y.Z`, cut from `origin/green` (`release.release_base`); from `origin/main` only where no `green` exists |
| what is owed | the vendored and published-channel diff from the newest tag to `green` (`release_needed`), and nothing while `green` has not reached what that tag released (`release.base_is_past`) |
| the PR's gate | the branch's **own head**, not GitHub's merge with main: every `pr-gate.yml` job checks out `pull_request.head.sha` on a `release/` PR |
| the merge | a merge commit subjected `Release vX.Y.Z (#N)` (`merge_argv`), never a squash, so the bump commit is in main's history and `git describe` there still finds the tag |
| the tagged commit | the merge's second parent, the bump on `green` (`release.release_commit`), passed to `release.yml` as `commit`; main's tip only when no release commit is found, where the tag phase's own suite still refuses a red one |
| what consumers pin | that tag, exactly as before: the refs below do not change |

Every other check stands: the release PR's gate and `gate_verdict`, the tag
workflow's suite and lint on the tagged commit before any push, the fix pass's
cooldown, one release PR or tag run in flight. Main's own red stays its fixer's
(`fix_revert.py` takes it off within the hour). Main moving past `green` while a release
is cut is routine: those changes are untagged by construction and the next release
carries them (`adoption_outcome`).
`scripts/install-release-schedule.py` registers it; `logs/scheduled-devkit-release.log`
is its account of every night, including the quiet ones.

**The fix pass starts the same run between nights** (`scripts/fix_release.py`), once
`green` carries something owed that is due and no release PR is already up, so a fix marked
`Release: now` does not wait for 02:00 while consumers stay red on it. Main's tip being red holds it
only in a checkout with no `green` (`fix_release.base_verdict`). It never waits for the run;
the `release` line in `logs/fix-pass.log` says what it did, and
`logs/fix-pass-devkit-release.log` is the run's own record.

The predicate is `release_pipeline.release_needed`: the diff from the newest tag to
`origin/green`, restricted to the two tiers a consumer actually receives — the vendored
`MANIFEST` and the published pre-commit channel (`.pre-commit-hooks.yaml`,
`scripts/precommit/`). A night whose only changes were docs, tests, the generator or
the pipeline itself ends with one line saying so. **Tagging those would not be
harmless**: every tag costs an adoption PR in every consumer, and one that delivers
nothing runnable trains everyone to merge them unread.

It is also **the one devkit job that merges a pull request**, which is worth knowing
before you install it. Its sibling `install-upgrade-schedule.py` says in as many words
that it never does — a green gate plus a label is what authorises a merge here. The
release PR cannot use that route at all: on GitHub's merge ref it is red *by
construction* on `test_fallback_devkit_ref_tracks_the_newest_tag`, so no label-driven
auto-merge can ever fire on it. `gate_verdict` is what stands in for the human read of
that red, and it refuses on a second failing test, on a failure in another job, and on
an artifact naming no tests at all. Judged at its own head, as `pr-gate.yml` now does,
HEAD is the `Release vX.Y.Z` commit the test already excuses, so the gate is usually
all green, which `gate_verdict` proceeds on; the comparison itself is made for real by
the tag phase's suite, with the tag staged.

## Or click the task

**`Devkit: Cut Release` runs every step below and stops if any of them is not what it
expected.** Same script, without `--if-needed` — a click releases what it was asked to
release, which is what you want when the schedule has not come round yet or the bump is
not a patch. The manual checklist that follows is what both paths automate, kept because
a run that refuses is diagnosed against it.

Pick a bump level and *Apply*. Dry run first if you want the plan and the version it
resolved; that mode changes nothing. On the CLI it is
`python scripts/release-pipeline.py patch --yes` (or `minor`, `major`, or an explicit
`vX.Y.Z`), and the run's output survives as `logs/devkit-cut-release.log`.

The run is **resumable and idempotent**: it re-uses an open prepare PR rather than
opening a second one (one cut from `green` is reused as it is: bringing main into it
would hand it main's red), skips straight to the tag phase if `main` already carries the
bump, and discards a `release/vX.Y.Z` an earlier run left behind without pushing it. So
the answer to a run that died in the middle — a dropped network, a closed terminal — is
to click it again.

The third of those is the one the first two missed, and it cost three nights: a run
killed between the bump commit and the push leaves a local branch nobody can see, and
`git worktree add -b` refuses to reuse it, so every later pass died in step 1 reporting
only `a branch named 'release/vX.Y.Z' already exists`. `prepare` now takes the branch
with it on every exit except the pushed one, and a run that meets one anyway asks origin
whether it was ever pushed before dropping it.

It stops rather than guesses in four places, and each refusal names what it saw:

- the version already exists as a tag, or the level is not a bump and not a `vX.Y.Z`;
- a `release/vX.Y.Z` branch is already on origin with no open PR, or origin cannot be
  reached to say whether it was pushed at all — deleting a local ref whose work escaped
  the checkout is not a guess worth making;
- the prepare PR's gate is red in **any** way other than the single expected test
  (step 4), including a test job that failed before the suite ran, so no artifact
  names a test at all;
- the tag workflow does not end green, or the tag it should have pushed is not there
  afterwards.

What it does **not** decide is the version: patch is the default because that is what a
release usually is, and the scheduled pass never picks anything else. A `minor` or a
`major` is the one thing left that has to be clicked.

## What it automates

`.github/workflows/release.yml` does the two halves that must happen on CI. It is
`workflow_dispatch` with a `version` and a `phase`, and it runs in two passes because
the ordering below is not optional — the fallback bump has to be **committed before the
tag exists**.

1. **Land the work on `main`** and let `green` reach it: its gate, `generated-project`
   job included, has passed. That job renders a project of every preset and runs its
   suites — it is the only check that catches vendored-tier coupling. Main's tip need
   not be green; the release is cut from `green`.

2. **Decide the version.** Bump the minor for new vendored files, published
   pre-commit hooks, or a manifest field; bump the patch for fixes to existing ones.

3. **Run the workflow with `phase=prepare`.** It bumps `FALLBACK_DEVKIT_REF`, pushes
   `release/vX.Y.Z`, and opens its PR. The workflow cuts it from main's tip;
   `release-pipeline.py` cuts it from `origin/green`, which is the path to use.

   ```bash
   gh workflow run release.yml -f version=vX.Y.Z -f phase=prepare
   ```

   > **Opening the PR is never the workflow's.** `release-pipeline.py` does the whole
   > of step 3 locally instead — it pushes `release/vX.Y.Z` from a throwaway worktree,
   > so the static checkout is never moved onto the release branch, and runs
   > `gh pr create` under *your* credentials, which is what makes the gate fire. Read
   > the rest of this note before changing that: it is the constraint, not a detail.
   >
   > The workflow pushes the branch and puts the
   > exact `gh pr create` command in its **step summary**; paste it. It deliberately
   > never opens the PR itself: a PR opened with `GITHUB_TOKEN` triggers no workflow
   > run, so it would arrive with no PR Gate — and step 4 below is *reading that
   > gate's* `test-failures.log`. The v0.9.0 release proved this the hard way: with
   > *Allow GitHub Actions to create and approve pull requests* on, the workflow's own
   > `gh pr create` succeeded and the release PR sat with `no checks reported` until a
   > human closed and reopened it to get a real-actor `pull_request` event.

4. **Merge that PR — expecting exactly one red test.**

   > A gate on the PR's head (what `pr-gate.yml` runs for a `release/` branch) sees
   > HEAD as the release commit and skips this test, so it is usually all green; a
   > gate on the merge ref does what follows.
   >
   > `test_fallback_devkit_ref_tracks_the_newest_tag` **will fail on the release PR**.
   > That is the check working, not a problem to route around: it compares the constant
   > against `git describe --tags`, and the tag does not exist yet. Do not "fix" it by
   > reverting the bump.
   >
   > Nothing else may be red. Read the uploaded `test-failures.log` and confirm that
   > this is the only failure before merging — the terminal shows a status line, not
   > the failures.
   >
   > This is the step `release-pipeline.py` exists for. It downloads that same
   > artifact, parses the failing test names out of it, and merges **only** when the
   > set is exactly `{test_fallback_devkit_ref_tracks_the_newest_tag}`. An artifact
   > naming no tests at all is a stop, not a pass: the test job runs lint, mypy and the
   > vendored hook suite before pytest, so "no test failed" and "nothing got as far as
   > running" produce the same empty list.

5. **Run the workflow with `phase=tag`.**

   ```bash
   gh workflow run release.yml -f version=vX.Y.Z -f phase=tag -f commit=<the bump's sha>
   ```

   The PR merges as a merge commit (`gh pr merge --merge --subject "Release vX.Y.Z (#N)"`),
   and `commit` is its second parent, the bump on `green`; omitted, main's tip is tagged.
   It checks out and stages the tag on that commit **locally**, runs the full suite and
   lint against that exact commit, and only then pushes it. That order is the point: a tag is what every
   consumer pins, so it must never name a commit whose suite was red. It then proves
   the tag carries the published pre-commit hooks.

   Then re-run the gate on `main` (`gh workflow run pr-gate.yml --ref main`), so the
   branch's last verdict is on the tag. The merge's own run came before the tag and
   passes only because the test recognises a release commit by its subject. The
   pipeline does this itself (`regate_default_branch`).

The workflow refuses a version that already exists, so a double-run is a safe no-op
failure rather than a moved tag.

### The pre-push policy refuses a hand-pushed tag

`git push origin vX.Y.Z` from a workstation is **blocked** by
`git_policy.release_tag_decision`, installed globally by `install-git-policy.py`. Use
`phase=tag`; it is the only thing that runs lint and the suite against the commit *as
tagged* before publishing.

This paragraph used to be the whole guard, and it did not hold. It read "never push the
tag before the commit that bumps the fallback", and on 2026-08-16 `v0.9.0` was pushed by
hand six minutes after its prepare run, before #107 had merged — so the published tag
named a commit whose `FALLBACK_DEVKIT_REF` still said `v0.8.0` and whose vendored tree
already differed from `main` by one MANIFEST file. Nothing was red: the cost was a
drift-red gate waiting in every consumer that adopted it, plus three open PRs failing
`test_fallback_devkit_ref_tracks_the_newest_tag` until the bump landed. `v0.9.1` exists
because moving the published tag would have bypassed the gate a second time.

To push one by hand anyway — recovering a half-finished release, or a repo with no
workflow — the escape hatch is `DEVKIT_SKIP_BRANCH_POLICY=1`, and the ordering it leaves
you responsible for is: bump `FALLBACK_DEVKIT_REF` in `scripts/new-project.py`, land that
commit, and only then tag. Re-run the suite afterwards; the fallback test is green once
`git describe --tags` can see the tag. Deleting a tag is not blocked — that is the
recovery path for one already published.

## Verify the tag serves what it claims

A tag is only useful if it carries the channel a consumer will ask it for. The
`phase=tag` run already asserts the first half of this (`The tag carries the published
hook channel`); the end-to-end half is still worth doing by hand after a release that
touched the pre-commit channel:

```bash
# The published pre-commit hooks must be IN the tagged tree.
git ls-tree -r --name-only vX.Y.Z | grep -E 'pre-commit-hooks|precommit/'

# End to end: a fresh project's commit gate must actually run.
python scripts/new-project.py probe_tag --preset bare --parent /tmp/gen \
  --no-remote --no-register --yes
cd /tmp/gen/probe_tag && pre-commit run --all-files
```

> **`--no-register` is not optional here.** Without it the probe is written into
> devkit's `projects.toml` and stays there after you delete the directory, leaving `sweep.py` with a registered checkout
> under a temp path. The flag exists for exactly this command.

That last command is the acceptance test. It must not print "hook not found", and
`new-project.py` must not print the unpublished-channel warning
(`_warn_if_pre_commit_channel_is_unpublished`).

> The **executable bit** only fails here. The published hooks are `language: script`,
> so pre-commit execs them directly; a missing `chmod +x` fails in a consumer's CI
> `pre-commit` job, after the tag is cut. A test guards it, but this run is the
> end-to-end confirmation.

## Tell adopters what changed

Adopters find out by running `sync-devkit.py --pull`, and **the commit message is the
only changelog they get.** When a change alters vendored behaviour, say so there.

## After the tag: the consumers

`Devkit: Cut Release` finishes by running `upgrade-project.py --all --yes`, which does
all of this in an ephemeral box per repo and opens the PRs. Two reasons to know what it
opens rather than treat it as the end of the release: an adoption PR carries the
`automerge` label, so a green one merges without being looked at; and a repo it skips —
dirty, unvendored, or a duplicate worktree sibling — is reported in `logs/upgrade.log`
and left for the next run rather than failing the release.

Each consuming repo needs, ideally in the same commit as its `--pull`:

- `.github/workflows/pr-gate.yml` — bump the drift job's `ref:`
- `.pre-commit-config.yaml` — bump the devkit `rev:` (or `pre-commit autoupdate`)

Bumping the `ref:` alone, without pulling, turns a green gate red by design: the drift
check compares the vendored tree against the checked-out ref.

### When a release moves a file from `templates/` into the MANIFEST

That is the one change adopters cannot review as a diff of *devkit*: the file already
exists in their repo, project-owned, and the first `--pull` after the release replaces
it wholesale. Say so in the commit message, and check the two things that make the
replacement safe before tagging:

- **Every consumer already satisfies whatever the vendored copy assumes.**
  `dependabot-automerge.yml` waits on a workflow titled `PR Gate`; a consumer whose
  gate is titled anything else gets a merge job that is inert rather than red.
- **Whatever local content it overwrites is genuinely disposable.** carameli's copy
  carried a note about `dependabot-lock-repair.yml` bypassing the merge job — true, and
  worth re-adding to that repo's own workflow rather than to the shared one.
