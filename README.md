# devkit

A portable agent-coding harness for **Claude Code / Codex**: the project-agnostic
scripts, rules and skills, the session lifecycle, and the Codex skill compatibility
tooling — **vendored into each project** and configured per-project through
`.devkit.toml`. No coding-agent hook is wired anywhere (see
[below](#devkit-runs-its-own-harness)); commit-time gates run through git and pre-commit.

One source of truth, tested in isolation, pulled into every repo. No submodule: each
project commits its own copy, so cloning a single project still gets everything.

> **Renamed from `agent-harness` on 2026-07-25.** The repo is being widened into a
> five-channel upstream. Two exist today — the **vendored tier** (everything described
> below) and the **[pre-commit hooks](#pre-commit-hooks-a-second-channel)**. The agent
> plugin, pip package, and reusable CI workflows are still planned.
>
> The **internal** names were migrated to match on 2026-07-30: `.devkit.toml`,
> `$DEVKIT_DIR`, `DEVKIT_VERSION`, `scripts/sync-devkit.py`, and the published hook ids
> `devkit-manifest` / `devkit-hooks-stdlib-only` / `devkit-drift`. It had to be one
> atomic change across devkit and every consumer, because `sync-devkit.py` is itself in
> the `MANIFEST` and the drift check compares by path. Any surviving `agent-harness`
> spelling is a miss, not a holdout.

## How it works

- **This repo is the source of truth.** Each consuming project commits a *vendored
  copy* of the files in [`scripts/sync-devkit.py`](scripts/sync-devkit.py)'s
  `MANIFEST`.
- **Everything project-specific lives in `.devkit.toml`** at the consuming
  repo's root, read by `scripts/hooks/harness_config.py` (stdlib `tomllib`; a
  missing/bad manifest falls back to neutral defaults). The scripts stay
  shape-agnostic — a new project drops in a manifest instead of forking the code.
- The **canonical example** manifest is
  [`templates/core/dot-devkit.toml.tmpl`](templates/core/dot-devkit.toml.tmpl),
  which is what a new project is rendered with. The `.devkit.toml` in *this*
  repo used to serve that role by holding a copy of carameli's; it now describes
  **devkit**, because devkit runs these scripts on itself and a script reading another
  project's shape acts on directories that are not here.

## devkit runs its own harness

Everything devkit ships runs here, on itself, against devkit's own scripts. The one
exception is **coding-agent hooks**: none is wired, here or in any generated project —
`.claude/settings.json` carries no `hooks` block, `.codex/hooks.json` is empty, and
`sync-devkit.py --pull` strips a consumer's. The hook scripts under `scripts/hooks/` and
`.claude/hooks/` are still vendored, but nothing runs them.

| Utility | Wired by |
| --- | --- |
| Tests must exist | `tests/test_test_contract.py` (a `test_<stem>.py` per script) and `scripts/hooks/untested_symbols.py` (every public callable named by a test, ratcheted against `.devkit-untested.txt`) |
| Shape must not degrade | `scripts/hooks/structure_check.py` (size, complexity, fan-out, cycles, orphans, suppressions, dependencies and declared boundaries, ratcheted against `.devkit-structure.txt`; `--tighten` after a fix, `[structure]` in `.devkit.toml` to tune) |
| Failure artifacts | `logs/lint-errors.log`, `logs/test-failures.log` |
| Scheduled-failure reporting | `.github/workflows/scheduled-failure-issue.yml` → `scripts/report-workflow-failure.py` opens one assigned issue when `Nightly` fails, and closes it when it passes |

Not decoration — a utility that only runs downstream is a utility nobody tests. When
the agent hooks were still wired, running them here surfaced four bugs that had shipped
to every consumer: the Stop hook passed
`--no-secrets` to a lint runner that rejected it (argparse exit 2, so Tier 1 failed on
*every* stop in *every* generated project), it invoked a `check-lock-markers.py` no
generated project has, it treated pytest's "no tests collected" as a failure, and with
`[db] enabled = false` it never ran the project's own test suite at all.
`tests/test_self_hosting.py` is what keeps devkit from drifting back into shipping a
utility it does not use.

## New workstation

One line, once, per machine. There is no way to make it zero — every devkit script
arrives with the clone this makes — but it is the only command a machine ever needs typed
at it.

```powershell
# Dry run is the DEFAULT: prints every step, changes nothing.
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/alexandrec90/devkit/main/scripts/bootstrap-machine.ps1)))

# Apply.
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/alexandrec90/devkit/main/scripts/bootstrap-machine.ps1))) -Yes
```

It wingets git, uv and the GitHub CLI; installs Python with
`uv python install --default` rather than from python.org, whose installer ships no
`python3.exe` and so leaves every devkit hook on the Microsoft Store alias (uv's bin
directory goes ahead of `WindowsApps` on the user PATH); clones devkit; persists `DEVKIT_DIR`; runs
`install-installers-schedule.py --yes` and then `installers.py maintain`, which is the
step that actually puts every job on the machine rather than waiting for the first logon
(the project registry is `projects.toml`, committed in the clone, so there is nothing
to render); and names anything left that only you can answer, such as an unset git
identity, a `gh` that is not logged in, or a terminal opened before the installs, which
keeps the PATH it started with. Every step
checks before it acts, so re-running it repairs a machine rather than doubling anything
up. `-Path` chooses where to clone, `-SkipPrerequisites` leaves the software to whatever
else manages it.

**After that line the machine maintains itself.** `install-installers-schedule.py` is the
one installer anybody runs by hand, because it registers `devkit-installers` — which
discovers every other `scripts/install-*.py` by glob and runs its `--check`, and its
`--yes` where that says to, daily and at every logon. An installer added next month is
picked up with no registration step. devkit's dashboard, <http://127.0.0.1:8790/>, reports
what the scheduler and the fix pass are doing, and `scripts/installers.py` manages the
set by hand when you want to: **check only** (`status`), **install or repair**
(`maintain`, the same pass the schedule runs, and what repairs a machine that has
drifted, deleting any job devkit retired) or **remove** (`uninstall`, dry unless
`--yes`).

**Claude needs you twice.** `claude auth login` signs a PC in for about a month, and
Remote Control needs it. The sessions devkit starts by itself run on a token of their own
instead, good for a year, so a lapsed login stops no fixer. Make one per PC, with one
browser approval each, all from the PC you are at:

```bash
python scripts/setup-fixer-token.py --pc desktop-b9fc8vp --pc alex-pc   # no --pc: this one
python scripts/fixer_token.py status                                    # this PC's
```

It is kept in `~/.devkit/fixer-login/`, and a token Claude refuses is set aside for the
stored login. The dashboard's Claude logins tab shows when each PC's login and token end.

To take it all off again:

```bash
python scripts/installers.py uninstall        # dry run: what would go
python scripts/installers.py uninstall --yes
```

## Consuming it in a project

```bash
# One-time bootstrap: grab the sync tool, then pull everything it lists.
# NB: raw.githubusercontent.com does NOT follow the rename redirect — this URL
# must say devkit, even though the file it fetches is still sync-devkit.py.
curl -sSfL https://raw.githubusercontent.com/alexandrec90/devkit/main/scripts/sync-devkit.py \
  -o scripts/sync-devkit.py
DEVKIT_DIR=/path/to/devkit python scripts/sync-devkit.py --pull

# Add a .devkit.toml (see this repo's as the template), then commit.
```

- `--check` (default): fail on drift — wire into CI. With no `$DEVKIT_DIR`/`--src` it
  **no-ops until the project has pulled** (CI is green before adoption) and **fails
  once `DEVKIT_VERSION` is stamped**, because there is then vendored code it did not
  compare.
- `--pull`: adopt this repo's version (stamps `DEVKIT_VERSION` with the commit).
- `--push`: copy a project's version back here (author a change / seed a fresh repo).
- `--list`: print the manifest + the project's vendored version.

## Pre-commit hooks: a second channel

devkit publishes pre-commit hooks in
[`.pre-commit-hooks.yaml`](.pre-commit-hooks.yaml). Unlike the vendored tier there is
nothing to copy in — a consumer pins a rev, and pre-commit clones it:

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/alexandrec90/devkit
    rev: v0.5.0 # a tag, never a branch — see below
    hooks:
      - id: devkit-manifest
      - id: devkit-hooks-stdlib-only
      - id: devkit-drift
```

`scripts/new-project.py` renders this into every new project already, pinned to the same
devkit ref as the PR gate.

| Hook | Catches |
| --- | --- |
| `devkit-manifest` | A `.devkit.toml` the harness would silently ignore: unparseable TOML, a path prefix missing its trailing slash, a declared directory that does not exist in the repo, a `[db]`/`[frontend]` block switched on and left half-filled. |
| `devkit-hooks-stdlib-only` | A third-party import in `scripts/hooks/`. Those scripts run *before* the virtualenv exists, so this cannot be caught by a test suite — which runs inside it. |
| `devkit-drift` | A vendored file that differs from the pinned devkit rev. |
| `devkit-push-gate` | Published, wired nowhere: the PR gate's lint and tests at the **pre-push** stage. A project generated before 2026-11-26 still names it, and pre-commit refuses a config naming an id its rev lacks; nothing on this machine runs the pre-push stage, so it is inert there. |

**Nothing runs these at a commit or a push** (the owner's decision, 2026-11-26). The
global git dispatcher keeps only the branch policy below, and every check runs after the
change, in parallel with the work: the PR gate's `pre-commit` job runs every hook with
`--all-files` on the default branch, and the tidy job (`scripts/tidy-main.py`, the
`Tidy: formatters, baselines and mirrors` commits) applies the fixers to what merged.

**Why `devkit-drift` exists next to `sync-devkit.py --check`.** The sync tool needs a
**local devkit clone** for `$DEVKIT_DIR` to point at. Where there is none it can only
refuse — which is at least loud now, rather than the exit 0 it used to report — and a
refusal is still not a check. A second workstation, a fresh clone and a CI job whose
`env:` block was dropped are all that shape. Run through pre-commit there is nothing to
configure and nothing to clone by hand: pre-commit has already fetched devkit at the
pinned rev, so the version being compared against is written down in the consumer's
config and moved by the adoption of a release.

Two consequences worth knowing:

- **The hooks are `language: script`, not `language: python`.** devkit is a virtual
  project with nothing to install, and these scripts are stdlib-only, so the clone is
  already everything they need. That also means the executable bit matters — a test
  enforces it, because a missing one fails only on a consumer's machine, at commit time,
  after the rev is tagged.
- **A rev that predates the channel fails hard.** pre-commit resolves hook ids strictly:
  against an older tag the consumer's first commit aborts with "hook not found" rather
  than skipping. `new-project.py` checks the ref it is about to pin and warns when it
  cannot serve the hooks.

devkit runs these on itself via [`.pre-commit-config.yaml`](.pre-commit-config.yaml),
wired as `repo: local` — pinning a rev there would validate a released tag's hooks against
the working tree trying to change them, so a hook fix could never be tested by the hook it
fixes. The global dispatcher below, once installed, owns the commit-time gate for every
repository on the machine; without it, run `pre-commit install` in the clone.

## Global branch-lifecycle policy

GitHub Free cannot enforce protected branches in private repositories, so Devkit can
install a local policy dispatcher for every Git repository on this machine:

```bash
# Read-only plan first.
python scripts/install-git-policy.py

# Install the runtime to ~/.devkit/git-hooks and configure Git globally.
python scripts/install-git-policy.py --yes
```

The installer preserves an unrelated existing `core.hooksPath` and refuses rather
than overwriting it. It also enables `fetch.prune` and makes GitHub lookup failures
fail closed.

### The runtime is installed from a tag, never the working tree

The installed copy is what **every repository on this machine** enforces, so it is
taken from devkit's newest release tag (`latest_devkit_tag() or
FALLBACK_DEVKIT_REF`, the same pin generated projects use) rather than from
whatever happens to be in the checkout.

That is not a stylistic preference. A runtime once installed from a
work-in-progress file about eighteen hours before that change was committed, so
`DEVKIT_SKIP_BRANCH_POLICY` did not exist in the executing code while both the
source and this README described it. The only symptom was an environment variable
that appeared to do nothing.

```bash
python scripts/install-git-policy.py --ref v0.5.3 --yes   # a specific release
python scripts/install-git-policy.py --from-worktree --yes  # uncommitted; asks for it
```

`--from-worktree` is the deliberate escape hatch for developing the policy itself.
It prints a warning in the plan and records `worktree` as the provenance, so a
receipt never claims a commit it did not come from.

### Knowing what is installed

Each install writes `~/.devkit/git-hooks/installed.json` — the ref it came from,
when, and a SHA-256 per file. Without it, "which policy is actually running?" can
only be answered by diffing against a checkout, which is a question about *this*
machine that nothing on this machine could answer.

```bash
python scripts/install-git-policy.py --check
```

Exits 0 when current, 1 when a file was modified after install or a newer release
exists, and 2 where nothing is installed — a fresh clone, CI, or anyone else's
machine, none of which should read as a failure.

`workspace-status.py` runs the same comparison on its daily pass, so this is
normally noticed without anyone asking. It answers two separate questions, because
they deserve different reactions: **modified** means the installed bytes no longer
match the receipt and should never happen, while **behind** means a newer release
shipped and just wants a re-run.

Neither compares against the working tree, so editing `scripts/git_policy/` stays
silent — a check that fires continuously while the policy is being worked on is one
nobody reads. It is also deliberately *not* a test: a test asserting
"installed == source" could only be made green by installing work-in-progress code
globally, which is precisely the mistake described above.

**The runtime is reinstalled for you when a release moves it.** The nightly
`upgrade-project.py --all --yes` pass, registered by `scripts/install-upgrade-schedule.py`,
runs `install-git-policy.py --check` and reinstalls from the release it is adopting
only when the installed copy has drifted or fallen behind — never when nothing is
installed on the machine, and never from a working tree. `scripts/policy_runtime.py`
carries both guards. A failed reinstall lands in `logs/upgrade.log`.

The global `pre-commit` hook:

- rejects detached-HEAD commits and commits on `main`, `master`, or the detected
  remote default branch;
- asks GitHub whether the current branch name has ever had a merged PR, permanently
  retiring that name when it has;
- runs an optional `.githooks/pre-commit`, and never the repository's
  `.pre-commit-config.yaml`: no commit is gated on lint or tests.

The global `pre-push` hook inspects the destination refs rather than just the current
branch, so `git push origin HEAD:main` is blocked too. It rejects protected
destinations and any branch name with an already-merged PR, while still allowing
remote branch deletion. Non-GitHub remotes skip only the PR lookup; protected branch
destinations remain blocked. It then runs an optional `.githooks/pre-push`, and no
pre-commit stage: no push is gated on lint or tests.

It also refuses a push that creates or moves a **release tag** — a `vX.Y.Z` ref, the one
thing consumers pin — because only a release workflow runs the suite against the commit
*as tagged* before publishing it. Tag deletion stays allowed, since that is the recovery
path for one already published, and any other tag shape is ignored. `RELEASING.md` has
the release this was written for.

The global `post-checkout` hook (`scripts/worktree_env.py`) fires once, in the new tree,
whenever one is created by `git worktree add` from a shell or a script, and the global
`post-index-change` hook runs the same set-up for a tree cut `--no-checkout` and filled by
`git reset --hard`. **Neither reaches `claude --worktree`**: Claude Code runs its own git
with `-c core.hooksPath=/dev/null`, so no git hook fires for the trees it cuts, and the
only seam it offers instead is an agent hook, which this harness does not wire. Its
trees borrow the checkout's `node_modules` through `worktree.symlinkDirectories` in
`.claude/settings.json` instead, which `sync-devkit.py --pull` fills in for every project
(`scripts/project_settings.py`). They borrow `.venv` the same way only where the project
installs no package of its own, as devkit does (see `tests/test_self_hosting.py`). A
generated project's trees cannot -- an editable install points the checkout's venv at the
checkout's `src/`, so a borrowed one tests the wrong code -- so its template
`run-tests.py` and `lint-all.py` build the tree its own `.venv` on their first run,
re-sync it on any run after its lock has moved on (a merge that added a package), and
rebuild it on any run after `[python] version` has (`scripts/hooks/venv_pin.py`),
through `rerun_in_venv` in the vendored `scripts/hooks/toolchain.py`. The hook itself
does two things a linked worktree otherwise lacks, each only when its conditions hold:

- writes the worktree its own `COMPOSE_PROJECT_NAME` into a gitignored `.env`, so a
  worktree named after its repo cannot adopt the checkout's containers and volumes;
- runs the project's provisioner — the manifest's `install_command` when it is one plain
  command, else `uv sync` — so the tree has its own `.venv` before a session's first
  turn, rather than borrowing the checkout's interpreter for every test run. Only when
  the checkout already has a `.venv` — the on-disk fact that says the machine's cache is
  warm, so it is seconds inside the `worktree add` rather than minutes. A failure, a
  missing `uv`, or a command that needs a shell is written to the tree's
  `logs/friction.md`, which the fix pass files, since `claude --worktree` hides the
  hook's output.
  A cold checkout gets nothing and `ship.py --preflight` still names the command;
  `DEVKIT_SKIP_WORKTREE_PROVISION=1` skips it for a `git worktree add` that wants a bare
  tree.

GitHub verification fails closed by default. Temporarily degrade it to a warning when
offline with:

```bash
git config --global devkit.branchPolicy.failClosed false
```

A repository with no remote is exempt: there is no PR to route a commit through, so
the policy would refuse the only commit possible rather than redirect it. That is what
lets `new-project.py` seed its initial commit and lets test fixtures build scratch
repos, both of which land on the default branch by design.

For scripted setup that *does* have a remote, `DEVKIT_SKIP_BRANCH_POLICY=1` waives the
branch checks for a single command:

```bash
DEVKIT_SKIP_BRANCH_POLICY=1 git commit -m "seed"
```

Unlike `--no-verify`, this skips only Devkit's branch policy — the repository's own
`.githooks/` still run. Values that read as "off"
(`0`, `false`, `no`, `off`) leave the policy enforcing, so setting the variable to `0`
does not disable it. Every run under the opt-out prints a warning and records it in
`.git/devkit-branch-policy.json`, so a variable exported into a shell profile is
visible on each commit instead of silently retiring the gate.

Project-specific hooks can live at `.githooks/pre-commit` and
`.githooks/pre-push`; Devkit runs them only after its policy passes. Do not set a
repository-local `core.hooksPath`, because local Git configuration overrides the
global dispatcher. Like every client-side hook, this remains bypassable with
`--no-verify`; hard server-side enforcement still requires GitHub's paid private-repo
branch protection.

### Persistent Docker-backed worktrees

A linked worktree can park at the same commit as `origin/main` without checking out
the `main` branch:

```bash
git fetch --prune origin
git switch --detach origin/main
```

The one-worktree restriction applies to a checked-out **local branch**, not to a
detached commit. The directory and its Docker wiring stay intact. Start the next task
in that same directory with:

```bash
git switch --no-track -c agent/new-task origin/main
```

The global pre-commit hook intentionally rejects commits while the slot is parked,
making branch creation mandatory before new work is committed.

### Ephemeral worktrees (boxes)

The section above is the *static* tier: a checkout that outlives the task, parked and
reused. `scripts/worktree.py` is the other one — a worktree cut per task and destroyed
when the work leaves it:

```bash
python scripts/worktree.py new carameli --slug voicemail --yes  # cut, lease, install
python scripts/worktree.py new carameli --slug voicemail --base release/2.1 --yes  # ... off something else
python scripts/worktree.py new carameli --slug bump --auto --yes  # ... for a scheduled job
python scripts/worktree.py list                                 # what exists, and its verdict
python scripts/worktree.py reap --all --yes                     # everything already shipped
python scripts/worktree.py claim <box> --session <id> --yes     # hand a box to another session
python scripts/worktree.py resume carameli --pr 163 --yes       # a box back on a branch it lost
python scripts/worktree.py rescue <box> --ship --yes            # stranded work onto a fresh branch, PR opened
```

`new` branches off `origin/<default>`, leases a port slot from `ports.toml` (released on
reap, so it does not need a pinned entry), seeds the box's own
`COMPOSE_PROJECT_NAME`, and installs the project's toolchain — a fresh worktree has
tracked files only, so it starts with no `.venv`. `reap` **refuses while the box still
holds unshipped work**, which is the difference that matters: the static tier's
stranded work is found afterwards by `sweep.py`, and a box's cannot be stranded at all,
because being stranded is what stops the cleanup.

`new --auto` cuts the branch under `agent/auto/` instead of `agent/`, and is for a
*scheduler* calling this rather than a session — the nightly upgrade sweep is the one
caller today. It nests inside `agent/`, so `is_managed_task_branch` still says yes and
shipping, sweeping, reaping and the worktree guard all behave exactly as before; what
changes is that a reader can tell whose work it is, which is what keeps a job's branches
out of the preview menu. The marker is a path segment rather than a word in the slug
because `agent/auto-merge-label-0823` is a task somebody gave an agent, and no substring
test can separate the two.

`resume` is the way back in. `reconcile` destroys a box whose PR is still *open* when
the disk is tight, on the grounds that the remote has every commit — a trade that is
only honest if the checkout can be got back, and `new` cannot do it: it mints a branch,
so continuing the task through it would open a second PR for the same work. `resume`
takes the branch instead (`--branch`, `--pr N`, or, with `--session`, the one the reap
ledger records for that session), checks it out with `origin/<branch>` as its upstream
so a bare push still lands where the PR is watching, and refuses a branch origin no
longer has.

A port lease is not the whole story, because a setting *derived* from a port is not a
port. Seeding copies the source checkout's `.env` verbatim, so a value naming the
primary's frontend goes on naming it in every box — which nothing notices until a
browser does. carameli's `CORS_ORIGINS` named `http://localhost:5173`, the box served
on its own port, and its app then refused every request its own frontend made, as a
CORS error that reads like an application bug rather than like a half-configured box.
A project declares those values in its own `.devkit.toml`, as templates over the env
devkit already writes:

```toml
[worktree.env]
CORS_ORIGINS = "http://localhost:${FRONTEND_HOST_PORT}"
```

`${...}` resolves against `COMPOSE_PROJECT_NAME` and one `<SERVICE>_HOST_PORT` per
service in `ports.toml`. A template naming anything else is **dropped rather than
written half-expanded**: compose's dotenv parser does no substitution of its own, so a
surviving `${...}` would reach the application as those literal characters, and leaving
the seeded line in force is at least a value somebody chose.

Boxes live in `<projects-root>/.worktrees/` and are deliberately absent from
`projects.toml` — registering one would hand `sweep.py` a second owner for its lifecycle.
Nothing cuts one automatically: `scripts/worktree-guard.py` is kept but not wired as an
agent hook, so a box is made on purpose, through `worktree.py new` or
`agent-box.py spawn` below. Each box is leased to the session it was cut for, and
`claim` is the deliberate handover for when the user moves a task between sessions.

### Switching the harness off, and driving the same tier by hand

The harness is three costs wearing one name, and `scripts/harness-switch.py` is the one
verb that stands all three down and puts them back:

```bash
python scripts/harness-switch.py                       # what is off right now
python scripts/harness-switch.py --off                 # hooks, instructions and jobs
python scripts/harness-switch.py --off --group hooks   # one group at a time
python scripts/harness-switch.py --on --group instructions
python scripts/harness-switch.py --off --job devkit-dashboards  # one job, from any group
```

| Group | What it stands down | How |
| --- | --- | --- |
| `hooks` | every switchable hook script — none is wired today, so this changes nothing until one is | `DEVKIT_HOOKS_OFF=1` in the user settings and the user environment |
| `instructions` | every `CLAUDE.md` and `.claude/rules/*.md`, at every tier | moved to `logs/harness-switch/`, tracked ones marked `skip-worktree` |
| `jobs` | `devkit-worktree-reconcile`, `devkit-upgrade-projects`, `devkit-release`, `devkit-fix-pass`, `devkit-fix-trigger`, `devkit-ship` | `schtasks /Change /DISABLE` |

Nothing is deleted: files are held and restored byte for byte, jobs are disabled rather
than unregistered, and `--on` is the inverse of `--off`. A job stood down by name or by
group is recorded in the ledger, and its installer registers it *disabled* from then on,
so the nightly `devkit-installers` pass keeps it registered without ever starting it.
Skills are never touched — they cost nothing until a session invokes one by name.

### One defect ledger across machines

Each machine appends to its own `harness-events-<host>.log`, and the fix pass reads every
shard beside its own. A second machine running the same scheduled jobs is only on the
backlog once both put their shard in one shared folder (a OneDrive or Dropbox folder, a
network share). Run this on each machine, with that machine's path to the same folder:

```bash
python scripts/ledger-pool.py --set "<shared folder>"   # moves this machine's shard there
python scripts/ledger-pool.py                           # where it lives, which hosts it holds
python scripts/ledger-pool.py --unset                   # back to the checkout's logs/
```

With no branch tier wired, `scripts/agent-box.py` is what cuts, runs, ships and destroys a
box on purpose, one verb at a time:

```bash
python scripts/agent-box.py spawn --project carameli --slug voicemail --agent claude
python scripts/agent-box.py attach --project carameli --agent codex   # pick from a menu
python scripts/agent-box.py ship --project carameli                   # commit, push, PR
python scripts/agent-box.py delete --project carameli                 # box and local branch
```

`ship` runs the deterministic fixers, commits with `--no-verify` and pushes with the
branch policy skipped — on purpose. A pre-commit refusal leaves the work uncommitted in a
box `reconcile` may reap, while the same rules run in `PR Gate` on a branch that exists.

### Which model, at what effort

Every verb that opens a session — `agent-box.py spawn`/`attach`, `agent-worktree.py new`,
`fix-prs.py`, `resume-sessions.py` — takes the same optional `--model` and `--effort`, and
opening one is the same `agent_tabs.open_agent` in all four. Passing neither opens the
agent at whatever `/model` or `~/.codex/config.toml` already selects, which is what they
did before the flags existed.

**The list of models is not written down anywhere in this repo.** Both CLIs cache their
own catalogue — Claude Code under `~/.claude/cache/model-catalog/`, Codex at
`~/.codex/models_cache.json` — and refresh it every session, so `scripts/agent_models.py`
reads the file the vendor's own client wrote. A model released this morning is offered
this afternoon with no edit here and no devkit release; one that is withdrawn stops being
offered. The effort levels come from the same file **per model**, which is why Claude's
Haiku offers none (it takes no `--effort` at all) and Codex's `ultra` is offered only when
Codex is the only CLI in play.

```bash
python scripts/agent-worktree.py new --pick devkit:main --model=claude:claude-opus-5 \
    --effort=max
```

### A plain worktree, in the directories the agent CLIs use

`claude --worktree <topic>` cuts `.claude/worktrees/<topic>`, enters it and offers
keep-or-remove on the way out. `codex --worktree` does the same thing in a different
shape: `~/.codex/worktrees/<repo-hash>/<name>`, **outside** the checkout, behind a digest
that names no repo. `scripts/agent-worktree.py` cuts into the first of those, so the
machine has one convention rather than a third — and reads *both*, along with the tier a
remote Claude session spawns into, which is why the delete verb can see worktrees nothing
here made. A row from a non-default tier is labelled with its agent (`codex/<name>`), so
two tiers holding a directory of the same name stay two rows.

`scripts/hooks/worktree_tiers.py` owns the list — **all three tiers**, the box tier
included, so `.worktrees` is spelled there and nowhere else. Adding a runtime is one entry
in `TIERS`; nothing downstream of it names an agent or a directory. `TIERS` is the two
tiers an agent CLI cuts into and is what path-matching answers for; `ALL_TIERS` adds the
box tier for a caller that means every worktree root on the machine, and the box tier
stays out of the first because it anchors on the workspace, carries a port lease, and is
reaped by `worktree.py`, which `git worktree remove` on it would leak.

```bash
python scripts/agent-worktree.py new --pick devkit:main --slug voicemail --agent codex
python scripts/agent-worktree.py list                          # every checkout's worktrees
python scripts/agent-worktree.py remove --picks "devkit:voicemail-0905"
python scripts/agent-worktree.py remove --picks "devkit:spike-0905" --force keep
```

**Not the box tier.** No port lease, no reaper, and no provisioner of its own — what a
tree in this tier gets is what the global `post-checkout` hook above gives every new
worktree: its own `COMPOSE_PROJECT_NAME`, and a `.venv` when the checkout's is there to
warm the cache. `agent-box.py spawn` above is still the verb for a session that runs a
compose stack. The branch is `agent/<slug>-<mmdd>` cut `--no-track` off `origin/<base>`,
so `/ship` and the branch policy read it exactly as they read a box's.

`remove` refuses anything holding uncommitted paths or unpushed commits and names it;
`--force force` discards. The local branch is deleted only with `git branch -d`, so a
branch whose commits exist nowhere else is kept and said so, and origin's copy is never
touched. `list` scans when it runs and says what each worktree holds (`clean and pushed`,
`2 uncommitted path(s)`): read from a cache, that warning would be as old as the last
scheduled pass, and it describes what `remove` is about to destroy.

### Shipping: `/land`, or an intent file

A person ships by typing `/land` (`.claude/skills/land/SKILL.md`, vendored). It runs
`scripts/land.py`, which commits, pushes, opens the PR labelled `merge-now`, waits for the
merge queue to land it (merging it itself if the queue has not within three minutes),
and fast-forwards the checkout the worktrees hang off, when that is clean on the default
branch. A PR touching a path `[delivery] guarded` names is formatted and labelled
`automerge` instead, and merges itself once its gate is green; the queue holds every such
PR to that whatever its label (`merge-dependabot-prs.guarded_paths`), and `land.py` waits,
so a red gate goes back to the session that wrote the change. `guarded = ["*"]` is every
path, the owner's choice for every project (2026-12-30): undoing a bad merge cost a
second session. Each project takes it with its next devkit release. A
conflict is left labelled for the fix pass's resolver. `/land hold` keeps the PR for a
person. Claude Code's built-in `/ship` never merges, so devkit takes no skill of that
name, and the queue merges the unlabelled PR it opens anyway. `tests/test_builtin_ship.py`
and `scripts/hooks/tests/test_land.py` hold all of that in place.

A session nobody can type `/ship` for -- a fixer, `/go-nuts` -- writes
`logs/ship-intent.md` into its worktree instead, the commit subject on the first line
and the body after a blank one, and stops (`.claude/ship-intent.md`). It may commit and
push itself too; the intent is what tells the pass it is done, and the only thing it
knows that nothing else can recover is *why* the change was made.

`scripts/fix-pass.py` is what does the rest, every half hour and whenever `scripts/fix_trigger.py` sees something newly red (asked every two minutes), once `devkit.fixPass` in this
PC's `<projects-root>/.devkit-machine.json` is switched on (`scripts/install-fix-pass-task.py` registers it, wired and
off, and `off` means this PC sends no fixers: the ship task below still ships), or by hand
as `python scripts/fix-pass.py --mode dispatch`. One pass, in order:

The rule behind the order: anything a script can do, no session does. A fixer is sent at
the one part that needs a change to the code, told to fix that and stop, and ends the
way every session ends — with an intent. Merging the base in, committing, pushing,
opening the PR, reading the gate, updating a branch, merging an adoption: one command
each, run here.

1. **Ship every gated intent.** Run the tree's commit-stage fixers, commit with the message,
   push with the push gate skipped, open the PR -- labelled `automerge`, so it merges once
   green whoever shipped it, unless the intent carries `Hold: yes`, which keeps it for a person through any resolver's ship
   (`ship_intent.labels_for`) -- record
   the outcome in `logs/ship-state.json` beside the intent, and set the intent aside as `logs/ship-intent.shipped.md`. A dirty
   tree with no intent is a session still working — a fixer's, too — and is never
   touched; a refused commit is a failure like any other, with the pre-commit output as
   its evidence. A direct-flow intent (below) is the ship task's: the pass only turns a
   refusal stored there into that same failure.
2. **Merge green adoption PRs**, and nothing else. Every other green PR waits for you.
   Before the red is read, so a release whose adoptions just went green stops holding
   the projects on this pass.
3. **Collect everything red** — refused commits, red PRs (Dependabot's included), open
   scheduled-failure issues, every default branch whose own gate is red, and what
   Dependabot cannot do: update jobs failing, alerts no open PR answers after a day
   (`scripts/fix_dependabot.py`), and what no updater moves
   (`scripts/update_coverage.py`) — with what each gate actually said
   (`scripts/gate_evidence.py`), and classify each as harness, project or unknown
   (`scripts/fix_cycle.py`). Every registered checkout is read, `devkit.onHold` included:
   a PR that exists is work in flight. A default branch with no verdict at its tip gets
   its gate re-run (`scripts/fix_red.py`, which owns this step): a merge made by the
   auto-merge workflow raises no push event, so no gate ever runs there on its own.
4. **Read back, and file every "no"** (`scripts/fix_loop.py`). A fixer's
   `logs/fix-blocked.md`, any session's `logs/friction.md`, a dispatched session that
   died, a ledger resolution whose fix never merged
   (`scripts/fix_verify.py`) and any wait past a day (`scripts/fix_stall.py`) become
   findings on the harness-defect ledger, filed before the backlog is read so the
   devkit session gets them the same pass. Nothing ends as "needs a human".
5. **Harness first.** While anything harness-shaped is red — a vendored test, a
   signature shared across consumers, devkit's own default branch, a release still
   being adopted — one devkit session gets the whole set. A project fixer is held
   behind it only where the harness could explain that project's red — an adoption, a
   vendored-tier or drift failure, an entry the harness is red on too, or nothing to
   read — and the record says why; the rest go, since a project's gate pins a devkit
   tag and a red devkit main cannot by itself break it. The harness-defect
   ledger's open backlog (`scripts/harness_triage.py`, the `/triage-harness` sweep's
   reader) rides in that session, and gets one of its own when nothing else is red,
   but holds nobody. A harness PR that is merely behind its base or conflicted is the
   exception: an update is a GitHub call and a resolver needs the PR's own head branch,
   so each goes as itself, ahead of the devkit session, rather than into a fresh branch
   that could never land on it.
6. **Then projects**, conflicts first, each under the dispatch ledger.
7. **Upkeep.** A default branch whose only uncommitted change is `uv.lock` is put
   right (`scripts/fix_drift.py`): already origin's byte for byte, it is restored so the
   checkout can fast-forward; relocked against a newer sibling path dependency, it is
   carried to its own branch, CI pin moved with it, for the next pass to ship. Any other
   drift on a default branch is reported in the record and never touched. A
   scheduled-failure issue whose workflow is green at the tip is closed as completed
   (`scripts/fix_issues.py`) when the reporter's own close did not happen. Each database
   checkout's dev database is upgraded to its head (`scripts/fix_migrate.py`, through an
   upgrade script each database project ships, whose contract that module states), but only on the default branch, with a clean
   tree and HEAD already on origin, so nothing unmerged is ever applied. In the direct
   flow alone, a default branch that stayed red has its commits reverted
   (`scripts/fix_revert.py`, below).

`--mode plan` writes the whole plan to `logs/fix-pass.log` and does nothing, which is
what the scheduled job does while the switch says `plan`. What each dispatch looks like
(`scripts/fix_plan.py`):

- **A red PR** gets a worktree on its own head branch with the gate's logs under
  `logs/gate/` and a prompt naming the failing tests; the fixer fixes, writes its
  intent, and the next pass commits and pushes to the PR. Same tier as the rows above,
  so `agent-worktree.py list` shows what it left behind; an existing Claude or Codex
  worktree, or a live devkit box on the PR branch, is reused. The pass stamps the
  worktree with the ledger key (`logs/fix-dispatch.json`), which is how a blocked
  report finds its entry.
- **A PR against a red default branch** is held, out loud, for the base's fixer: it
  inherits the base's failure, and one pass once sent a base and two of its PRs three
  sessions in one second for one cause. Once the fix lands it reads as behind and gets
  the free update below.
- **One vendored test failing in two or more consumers** is one devkit defect, and gets
  **one** session in devkit, on a fresh branch, with every consumer's logs beside it and
  the affected PRs named. This is the shape a devkit release fans out into, and the one
  the old per-PR menu cost eight sessions on.
- **A failing scheduled workflow** gets a fresh branch off the default branch in that
  project, the run's logs, and a prompt that ends with the ship intent; its PR carries
  `Closes #N` for the issue it was sent at, and the issue also closes itself when the
  workflow next passes.
- **What Dependabot cannot do** gets one fresh branch per project, with every alert and
  failing job in the tree's gate evidence (`fix_plan.DEPENDABOT_EVIDENCE`), and a prompt to bump each named package to
  its patched version. When the cause is a sibling path dependency the Dependabot runner
  cannot fetch, the prompt says so: the fix is a hand bump or a fetchable source, never
  a Dependabot retry. A project whose only red is that unfetchable sibling, with every
  alert answered, is a `dependabot` line in the record and no session; so is a job whose
  entry has left the default branch's `dependabot.yml`, which never runs again.
- **What no updater moves** goes the same way once a project has no alert waiting: a Node,
  Python or .NET pinned behind the newest release that has settled, a manifest no Dependabot
  entry reads or a library copied into the tree (`scripts/update_coverage.py`), a library
  its lock holds behind a release three weeks old, whatever kept Dependabot from it
  (`scripts/library_age.py`), an action, hook or tool pinned as far behind outside a lock
  (`scripts/release_pins.py`), an image left behind within its own major
  (`scripts/service_majors.py`), and an ignore with no day to look again or renewed for half
  a year (`scripts/dependabot_holds.py`). What each PC has installed is measured with it
  (`scripts/fleet_versions.py`, `scripts/pc_packages.py`), and a package a vendor's app
  still needs is held in `scripts/fleet-holds.toml`. The fixer
  moves the runtime everywhere it is pinned and fixes what that breaks. Part of the daily
  cap is kept from it for alerts (`fix_budget.COVERAGE_DAILY`). With none left, a compose service a major behind
  (`scripts/service_majors.py`) gets a session of its own, one at a time. It backs the data
  up, rehearses on a copy, and ships the cutover as an after-merge task on each PC that
  holds the data, with a check that measures the service for good. A major the application
  does not support yet is ignored by name in `dependabot.yml`, under a comment ending
  `look again <date>`, at most 180 days out.
- **A red PR that is behind its base** is updated, not fixed: `gh pr update-branch`,
  no session, and the pass reads the new run next time. Its red may already be fixed
  on the base, and a session sent at it can only merge the base in. A PR the update
  cannot reach — a conflict — goes to the resolver as before.
- **A red default branch** — a push that landed red — gets a fresh branch off that base
  in its own project with the run's logs; devkit's is the harness itself, and goes to the
  one devkit session with everything else harness-shaped.
- **Three shapes get nothing, out loud.** A release PR is red by construction until its
  tag exists (`RELEASING.md`), and so is the default branch at the release commit — its
  gate fails the newest-tag test and nothing else, and it reads as green once the tag
  points at it. An adoption PR for a release that is no longer the newest is
  superseded — the upgrade sweep closes those itself. Each skip is a line in the
  record, so a pass that holds everything says which red it is holding behind.

A ledger under the workspace's `.worktrees/` records every dispatch against the commit it
was observed on, so a second pass sends nothing at a failure an agent is already on. The
retry policy is per *problem* — the same failures on the same PR, at any commit: after
`fix_ledger.ATTEMPTS` sessions left it unchanged it is escalated to the devkit session as
a finding (`scripts/fix_budget.py`), and gets fresh fixers once that finding is resolved;
one whose failures changed is progress and goes again. The devkit session has nothing
above it, so its own exhaustion backs off by days (`fix_budget.BACKOFF`). It is sent at a
ledger row only where work could be lost, delivery has stopped or a project's own fixers
could not move its problem (`fix_backlog.sends`);
every other row stays open on the ledger and sends nobody.
A problem with no evidence gets one session
— except a conflict whose head has moved since every earlier resolver was sent
(`fix_ledger.moved_on`): a resolver pushes only a merge that resolved, so a new conflict
at a new commit is the base moving again, not a fix that did not take.
A fixer whose failure is only another site's outage writes `Waits on:` and the URL that has
to answer: the problem is held, not escalated, until it does, and then the red run is
re-run (`scripts/fix_waits.py`).
A project whose fix was made in devkit gets no fixer until a release carries it, whether a
fixer named the devkit PR or the devkit session resolved the escalation
(`scripts/fix_delivery.py`).
**Every automated session comes out of one daily budget** (`scripts/session_budget.py`,
which run alone prints what is left): fixers, robo QA and after-merge
tasks together. Red projects may use all of it, each other kind has a
share, and what does not fit waits for the next day. Dependabot's own sessions have a cap
inside it (`fix_budget.DEPENDABOT_DAILY` per rolling day, its runs, alerts and red PRs
together). A dispatched session found dead frees its entry at once; an
entry older than `fix_ledger.RESEND_AFTER` frees it regardless. An open adoption holds
only its own project's other PRs. Every pass appends a line to
`logs/fix-pass.history.jsonl`. A scheduled pass always uses `claude-bg`.

**Whether any of it works is watched from outside the pass** (`scripts/outcome_watch.py`).
Every PC's after-merge pass reports whether that PC can start Claude, how many automated
sessions really ran there by their own transcripts, and what is broken since when, and
judges every PC's report. The owner gets a dashboard notice and one push a day when no PC can
start a fixer, when more sessions ran than the budget allows, or when something has been
broken for a day with nobody sent. `outcome_watch.py look` does it now.

The scheduled task runs the pass through `scripts/fix-pass-watchdog.py`, which shares no
code with it: it fast-forwards the checkout the pass runs from, so a merged fix to the
pass takes effect, and when the pass itself crashes or hangs it files that and sends one
devkit session at the pass. That session's intent is shipped by the watchdog if the pass
still cannot run.

```bash
python scripts/fix-pass.py --mode plan                        # the whole pass, nothing done
python scripts/fix-pass.py --mode dispatch --agent claude     # one pass, tabs you can watch
python scripts/fix-prs.py --dry-run                           # the PR half alone, no shipping
python scripts/fix-prs.py --picks "devkit:88 roguelike:16"    # by hand: these PRs, no plan
```

`claude-bg` is `claude --bg`: it returns a session id and `claude agents`, `claude logs
<id>` and `claude attach <id>` read it back. There is no `codex-bg` — `codex exec` is
non-interactive but streams into the terminal that started it and leaves nothing to
reattach to. Every PR is re-read live before anything is spawned, so one that went green,
was closed or was merged since the scan is reported and skipped.

### The direct flow: nobody between a finished session and `main`

Every project is in it, by the owner's decision (2026-11-23): `flow = "direct"` under
`[delivery]` in its `.devkit.toml`, which the template writes (`scripts/delivery.py`
reads it; absent, or anything else, is `gated`).
With `guarded = ["*"]` beside it, a PR waits for CI and merges itself; what this section
says of a PR that merges as it opens holds for a project without that, and for the fix
pass's reverts everywhere. Every other check runs after the merge, and the `local` tier of
`tests/test_builtin_ship.py` fails any project whose default branch says otherwise, or
whose GitHub rules require a check before a merge.

The merge queue (`dependabot-automerge.yml`'s `sweep` job, run on every PR event) merges
a direct project's PR as it opens: one labelled `merge-now`, and one with no label at
all, which is what the built-in `/ship` opens (`merge-dependabot-prs.ships_unlabelled`).
What stays open: a draft, a `hold` label, a `Hold: yes` line in the body, a bot's PR, a
fork's, a `release/` branch, and anything labelled `automerge`, which asked for its gate.
A PR touching a `[delivery] guarded` path waits for its gate whatever its label, and
merges once that is green.
The global git hook runs no pre-commit framework at a commit or a push in any repository,
so `/ship`'s plain commit and push are not gated either.

**A PR that merges with no gate runs no CI either.** Every job of the PR gate carries
`sync-devkit.PR_GATE_RUNS_IF`, which runs it on a PR only when the PR waits for a gate: a
bot's, a fork's, a `release/` branch, one labelled `automerge` or `hold`, or one whose
body says `Hold: yes`. The rest merge as they open, and the run on the default branch
after the merge is their check, whose red the fix pass sends a fixer at. The trigger hears
`labeled`, because `land.py` labels a money PR `automerge` after opening it; a money PR
opened with no label gets the label and a dispatched gate from the queue
(`merge-dependabot-prs.request_gate`). A project's gate is a template, so `--pull` writes
the condition onto each of its jobs that has no `if:` of its own (`sync-devkit.gate_pr_runs`).

`scripts/ship-pass.py` (`devkit-ship`, every two minutes, on every PC) ships the intents
of sessions nobody typed `/ship` for: it commits with no `ship.py --fix` and no pre-commit
framework, pushes, and opens the PR labelled `merge-now`, which means merge now with no
gate consulted, where `automerge` means once the gate passes. Under `guarded = ["*"]` it
runs the fixers first and labels it `automerge`. An intent with `Hold: yes`
on a line of its own gets no merge label: it waits for you, and a resolver sent at it
leaves it waiting. Any doubt reads as held: if `gh` cannot say, no `merge-now` goes on. The task
holds where the fix pass holds, sends no one, and never runs beside a dispatching pass's
ship step: both take `ship_step.SHIP_LOCK_NAME`.

**`devkit.fixPass: off` means "this PC sends no fixers", not "nothing runs."** On such a
PC the ship task ships gated intents too, through the gated path, so a machine that is
not allowed to send fixers still gets its sessions' work out. `plan` is a dry run and
ships nothing gated. To stop shipping, use `harness-switch.py --off --group jobs`.

The commit keeps the global branch policy, which `--no-verify` would not. The task still
sets `DEVKIT_SKIP_PRE_COMMIT_FRAMEWORK`, which no current dispatcher reads, for a machine
whose installed policy (`~/.devkit/git-hooks`) predates the release that stopped running
the framework.

The fix pass changes in three ways for such a project (`scripts/fix_plan.py`). A red
default branch does not hold a conflict's resolver, since nothing waits on it being
green. One red on nothing but formatting or the Codex mirror sends no fixer for
`fix_plan.TIDY_GRACE`, since the post-merge tidy rewrites both; past that it is a failure
like any other, because tidy cannot land everything (`.github/workflows` is restored
before it stages). And one that stays red for `red_seen.REVERT_GRACE` from when a pass
first saw it (`scripts/red_seen.py`, under `logs/red-seen/`), or to
`red_seen.REVERT_CEILING` while a fixer sent at it may still be working
(`fix_ledger.fixer_at_branch`), is reverted (`scripts/fix_revert.py`; the fix trigger
starts a pass at each mark, so neither waits for the half-hourly fire):
every PR commit after `origin/green` up to the oldest whose failing jobs overlap the
tip's, newest first, each on `agent/revert-<sha7>` with
`.devkit-queue/reland-<sha7>.toml` beside it, so the reverted work is queued to land again
with the failure fixed: the task names the commit, every failing id and the red run. Tidy's own commit (its exact subject and author), a release and a
revert are never named; a tidy commit that touched the same files goes in the same revert,
since it rewrote those lines. One revert per sha, ever, and a re-land (`Reland-of: <sha>`)
that goes red is reverted without another re-land and filed. A revert that conflicts is
aborted and left to the red's fixer, tried again by a later pass but not filed, a range longer than `fix_revert.MOST_REVERTS` is filed rather than
reverted, and a red that implicates no commit -- no runner, a bill, a release's own red, a
run that did not conclude `failure` -- reverts nothing.

```bash
python scripts/ship-pass.py                  # one fire, by hand
python scripts/install-ship-schedule.py --yes  # registered from the static checkout; installers.py keeps it current
```

### Running someone else's branch before it merges

`preview` is the reviewer's half of the same tier. Testing an agent's change used to mean
merging the PR first and pulling the result into a checkout — the change had to land
before anyone could see whether it should:

```bash
python scripts/worktree.py preview carameli --pr 163 --yes   # a PR, wherever it was authored
python scripts/worktree.py preview carameli --branch agent/ui-editor-0817 --yes
python scripts/worktree.py preview carameli--ui-editor-0817 --yes   # a live box, served as-is
```

It cuts a box like `new` does — leased slot, own `COMPOSE_PROJECT_NAME`, seeded `.env` —
then brings the stack up and prints the URLs that slot publishes, so the frontend of two
different branches can run side by side without either one noticing the other.

What it does **not** do is check out the branch it is showing. A preview gets its own
`preview/<slug>` copy of `origin/<ref>`, for two reasons that are the whole design: a
local branch cannot be checked out in two worktrees, so the agent's own box would refuse
to be previewed at all; and if that box had already been reaped, the reviewer would be
sitting on the real branch with `origin/...` as its upstream, one reflexive `git push`
from writing to work that is not theirs. `--force` refreshes a preview onto the ref's
current tip; there is no spelling of it that resets a task box.

`reconcile` treats previews as their own kind: reaped once the work they show has merged
or closed, reclaimed under slot pressure or at `--max-age-days`, and held — like any box
— the moment there are uncommitted edits inside. Reviewing by editing is allowed; the
box just stops being disposable when you do.

#### The menu in front of it

Each of those commands needs the ref and the flag that takes it, which is a lot to know
before you can look at something. `scripts/preview-task.py` asks instead: it enumerates
every standing preview, live agent box, open PR and recent `agent/…` branch on the
machine, prints them newest-first as one numbered menu, and previews the row that gets
picked.

```bash
python scripts/preview-task.py            # menu, then bring the pick up and open it
python scripts/preview-task.py --list     # print the menu and exit (agents: --json)
python scripts/preview-task.py --pick 3   # take row 3 without asking
python scripts/preview-task.py --all      # re-serve every standing preview
```

`--all` is the post-reboot case: Docker stops every container on a restart while the
boxes, their branches and their port leases all survive, so each preview lands back on
the port it had before. Asking "show me this branch" should not cost an image build,
which is what the frontend-only host below is for.

A checkout with no compose stack contributes no rows, which keeps devkit out of a menu it
would publish nothing for. Neither does a branch, box or PR under `agent/auto/`: that
namespace is what an unattended job cuts, and the nightly upgrade sweep alone would put
one row per consuming project in front of every reviewer. The menu answers "what has an
agent session changed that I could look at", so a scheduler's work is discovery it
declines — but a *standing* preview is never filtered out, because somebody asked for
that one by name.

#### The cheap version serves the frontend and nothing else

`scripts/preview-ui-host.py` reads the same menu and answers a pick with `npm run dev`
on the branch's frontend directory — no box, no image build, no backend — one host port
per pick, each opened once it answers.

```bash
python scripts/preview-ui-host.py --picks="carameli:agent/foo carameli:agent/bar"
python scripts/preview-ui-host.py --stop      # stop every host preview server
```

It serves only checkouts declaring `[frontend] dir` in `.devkit.toml` (`ui_projects`),
since a pick from anywhere else can only refuse. When
the *stack* is what you need — an API, a worker, a database — that is the terminal menu
above, or `worktree.py preview` under it.

#### A preview is a snapshot, so something has to move it

Each pick is served from a copy detached at the ref the run resolved, and nothing moves
it afterwards. A preview of `main` left open across three merges keeps serving the commit
it opened on — and no amount of reloading fixes a server whose files are old, which is a
failure that looks exactly like the change never landed. `preview-ui-follow.py` closes
it: started once and left running, it fetches each served copy's ref every 20 seconds and
re-detaches the copy when the branch moves, which Vite answers with a reload.

```bash
python scripts/preview-ui-follow.py            # follow every open preview until Ctrl+C
python scripts/preview-ui-follow.py --once     # bring them all current and exit
```

It reads the same registry `--stop` does, so it can be started before any preview and
picks up every one opened later. A copy carrying local edits — `?edit=1`'s layout editor
saves into the serving copy — is reported once and never moved, and a box-served preview
is never touched at all: the unpushed work in it is the thing the preview exists to show.

### The scheduled pass

Both tiers need something to run afterwards, and "afterwards" is exactly when nobody
is looking. `worktree.py reconcile` is that pass, and
`scripts/install-reconcile-task.py` puts it on the Windows scheduler — the only
runner here that outlives a session, a reboot and a closed editor:

```bash
python scripts/install-reconcile-task.py --yes      # every 15 minutes; 4 hours on a workstation
python scripts/install-reconcile-task.py --status   # what is installed, and whether it runs
python scripts/install-reconcile-task.py --check    # is it the task this checkout would register
python scripts/install-reconcile-task.py --uninstall --yes
```

The task is registered from an XML document rather than `schtasks` flags, because the
settings that decide whether it runs on a laptop — battery, and catching up a fire it
slept through — have no flags. `scripts/devkit_schtasks.py` owns that document and its
sibling `install-upgrade-schedule.py` uses the same one.

One pass, both tiers. It reaps every box whose PR has settled — merged, or closed
without merging, which ends the wait just as finally — and reclaims disk when the
volume is low; then it runs `sweep.py --sync` over the **static** checkouts, so a
merged PR advances each one's default branch instead of leaving it parked on a spent
task branch that the next session then opens on. Merging stays a human decision unless
the task was installed with `--merge`, which squash-merges a green box PR only when it
carries the `automerge` label — applying the label is the review decision, and
`upgrade-project.py` labels its PRs at creation (`--merge-label ""` at install time
drops the gate and merges anything green). The checkout half destroys nothing: it
refuses any checkout holding uncommitted work or unpushed commits, names it, and moves
on. A checkout that is clean and fully pushed with a PR **open** is parked home anyway —
the work is on the remote, and the branch it leaves behind is not deleted. Holding those
too was the older rule, and it meant a checkout that landed on `needs-pr` had no way
out of it: nothing in the sweep confirms a PR, so the verdict never cleared and the home
branch never moved again.

There is a third ending, and it is the one nothing was watching: a branch pushed by an
interrupted `/ship`, for which no PR was ever opened. `needs-pr` said *wait for the
merge* about a merge nobody was going to make, so the box held its port slot, its
volumes and its row in the preview menu until a human found it. Past
`--unclaimed-age-days` (7 by default, more than double the open-PR limit, because an
open PR has a reviewer attached and this state has nobody) the checkout is reclaimed.
Only the checkout: every commit is on the remote, the branch is not deleted, and
`worktree.py resume <project> --branch <it>` brings the box back in full. The rule
fires only where `gh` **answered** that the branch has no PR — an offline or
unauthenticated `gh` exits with the same code, so absence of an answer keeps waiting
forever, and a box holding uncommitted work is held at any age like every other.

The run is windowless, so its record is `logs/reconcile.log`, overwritten per
pass and written on success too — a log that appears only on failure cannot be told
apart from a task that has stopped running. Its header says when the pass started, how
long it took and when it reached each step. Beside it, `logs/reconcile.history.jsonl`
keeps the same for the last two days of passes, and `logs/reconcile.running.json` names
the step a pass is in now (`scripts/reconcile_journal.py`). A pass that dies leaves that
file behind, and the next pass records it in the history as `unfinished`. That log's timestamp is also what
`workspace-status.py` reads on its own daily pass: a scheduled task that has been disabled
looks exactly like one that is working, so the status line says when a pass last
finished rather than leaving you to notice the drift it causes.

Overwritten per pass is right for a health check and wrong for a destruction, so those
go somewhere else: every box that is destroyed, by any path, appends one line to
`logs/worktree-reaped.log` — box, branch, verdict, whether it was forced, and how many
uncommitted files it held at the time. Nothing else outlives a box: the lease registry
is the live set and the reap deletes the entry, `reconcile.log` is gone in fifteen
minutes, and `reap` used to write nothing at all — so a box that vanished could not be
attributed to a mechanism even with every log on the machine in hand. This file is
append-only and never rotated; it costs a line per box.

### Every scheduled job, and where each one reports

One installer apiece, and the same contract on all of them: registered from XML so a
laptop actually runs them, and leaving a file to read when one fails. Three jobs that run
on every PC fire less often where a person works, a `workstation` in
`scripts/machine_role.py`, because their passes take memory and time from that person.

| Job | Installer | Cadence | Its record |
| --- | --- | --- | --- |
| `devkit-worktree-reconcile` | `scripts/install-reconcile-task.py` | every 15 min; every 4 hours on a workstation | `logs/reconcile.log` |
| `devkit-local-e2e` | `scripts/install-e2e-schedule.py` | every 30 min: deploys and the runtime health check whatever the person is doing, then what moved, only while the PC is idle | `logs/scheduled-local-e2e.log`, results under `logs/e2e/` and `logs/health/` |
| `devkit-medium-tier` | `scripts/install-tier-schedule.py` | every 15 min, whatever the person is doing, behind `devkit.fixPass` being `dispatch` | `logs/scheduled-medium-tier.log`, results under `logs/medium-tier/` |
| `devkit-release` | `scripts/install-release-schedule.py` | daily 02:00, the backstop: a fix pass cuts an owed release, at most one a week, from `green`, the newest commit whose gate passed, whatever main's tip is doing (`scripts/fix_release.py`, `RELEASING.md`) | `logs/scheduled-devkit-release.log` |
| `devkit-upgrade-projects` | `scripts/install-upgrade-schedule.py` | daily 03:00 | `logs/upgrade.log` |
| `devkit-docker-stop-idle` | `scripts/install-docker-stop-idle.py` | daily 03:30 | `logs/scheduled-docker-stop-idle.log` |
| `devkit-docker-prune` | `scripts/install-docker-prune.py` | daily 04:00 | `logs/scheduled-docker-prune.log` |
| `devkit-global-tools` | `scripts/install-global-tools.py` | daily 04:30 | `logs/global-tools.log` |
| `devkit-machine-apps` | `scripts/install-machine-apps.py` | daily from 05:00, retried every 15 minutes until an idle PC lets Docker and WSL move; the per-machine apps through `devkit-elevated` | `logs/machine-apps.log` |
| `devkit-rc-servers` | `scripts/install-rc-schedule.py` | every 15 min | `logs/rc-servers.log` |
| `devkit-reap-stale` | `scripts/install-reap-schedule.py` | every 15 min; hourly on a workstation | `logs/reap-stale.log` |
| `devkit-installers` | `scripts/install-installers-schedule.py` | daily 08:45, and at logon | `logs/installers.log` |
| `devkit-workspace-status` | `scripts/install-workspace-status.py` | daily 09:00 | `logs/scheduled-workspace-status.log` |
| `devkit-fix-pass` | `scripts/install-fix-pass-task.py` | every 30 min, and whenever `devkit-fix-trigger` starts it, behind `devkit.fixPass` | `logs/fix-pass.log` |
| `devkit-fix-trigger` | `scripts/install-fix-trigger.py` | every 2 min; starts the fix pass when something is newly red or a devkit commit passed, moves `green`, and starts the checkout sync and collectors for what moved (`scripts/fix_trigger.py`) | `logs/scheduled-fix-trigger.log` |
| `devkit-ship` | `scripts/install-ship-schedule.py` | every 2 min, on every PC, 15 on a workstation; a fire with nothing to ship exits within seconds | `logs/ship-pass.log` |
| `devkit-collectors` | `scripts/install-collectors.py` | every 15 min, and at logon; acts only where `run-here`/`stop-here` assigned | `logs/collectors.log` |
| `devkit-dashboards` | `scripts/install-dashboards.py` | at logon, resident; its 15-min repetition restarts a gateway that died | `logs/dashboards.log` |
| `devkit-notify` | `scripts/install-notify.py` | at logon, resident, on every PC; follows the alert topic only on the workstation | `logs/notify-listen.log` |
| `devkit-elevated` | `scripts/install-elevated-worker.py` | every 5 min, elevated; installed once per PC by an administrator, never by a job | `C:\ProgramData\devkit\elevated\worker.log` |
| `devkit-after-merge` | `scripts/install-after-merge-schedule.py` | every 5 min, on every PC | `logs/scheduled-after-merge.log`, each task under `logs/after-merge/` |
| `devkit-resources` | `scripts/install-resource-sampler.py` | every 5 min, on every PC; one memory and disk sample, a week kept, which the dashboard's Resources tab sums into peaks and averages (`scripts/host_resources.py`) | `logs/scheduled-resources.log`, the samples in `logs/resources.jsonl` |
| `devkit-secrets` | `scripts/install-secrets-sync.py` | every 10 min, on every PC; keeps each project's keys the same on all of them (`scripts/secrets_sync.py`) | `logs/scheduled-secrets.log`, what changed in `~/.devkit/secrets/history.log` |

**A PC can run only the jobs coding needs**, for a laptop too short of memory for the rest:
`python scripts/machine_jobs.py --set coding`, then `python scripts/installers.py maintain`.
It keeps the checkouts, shipping, tools, keys and clean-up jobs, and leaves the scrapers,
test tiers, unattended sessions and releases off for good. They are not reported as a
fault. `--set all` undoes it. The lists are in `scripts/machine_jobs.py`.

#### What happens after a merge, with nobody remembering

A session that needs something done later commits a task file in `.devkit-queue/`, in the
PR that needs it: when it is due, which machine takes it, and a command, a session prompt
or an elevated verb. `devkit-after-merge` reads every project's queue off
`origin/<default>` on every PC, one PC claims each task with a ref on GitHub
(`scripts/job_claims.py`), and a failure goes to an agent rather than to a log.
`scripts/after-merge-pass.py status` says what is due and what this machine would do.
The format is `.claude/ship-intent.md`'s last section; the decisions are `scripts/after_merge.py`.

#### Which PC takes the heavy work: `workstation` or `worker`

With two PCs on the same jobs, each says what it is, in its own
`<projects-root>/.devkit-machine.json` (`devkit.machineRole`, beside `devkit.fixPass` and
`devkit.onHold`), and nowhere else: a key that file does not set is unset.

```bash
python scripts/machine_role.py                       # this PC's role, and what it means
python scripts/machine_role.py --set worker          # the PC nobody sits at
python scripts/machine_role.py --set workstation     # the PC you work at
python scripts/machine_role.py --set unset           # order by free memory alone, as before
```

A `worker` claims a heavy job the moment it sees one, and its after-merge pass refreshes a
heartbeat ref on devkit's origin, `refs/devkit/worker/<host>`. A `workstation` leaves a
heavy job alone for `job_claims.WORKER_FIRST` from when it first saw it, then takes it only
if nobody has -- and waits at all only while some worker's heartbeat is younger than
`job_claims.WORKER_ALIVE`. A worker that is off stops costing anything once its beat ages
out; with no beat readable the workstation runs the job now and its log says why. Heavy is the medium tier, the
local e2e (when `devkit.localE2e` names no `hosts`), a fixer session and a queue `run` or
`agent` task; the fix trigger, ship, an elevated request and the reconcile ignore the role.
Every heavy job also waits on a PC with less than `job_claims.DISK_FLOOR_MB` free on the
drive holding its checkouts. A worker sends fixers only with `devkit.fixPass: dispatch`.

#### A project's own scheduled tasks

A task that is neither devkit's nor a collector's is claimed by the project whose code it
runs, in that project's `.devkit.toml`:

```toml
[schedule]
tasks = ["SeaweedFS data-lake pool"]
```

The fix pass judges every claimed task with devkit's own jobs and files a failure against
the claiming project, so that project's fixer gets it. A hand-made task in the scheduler's
root folder that no project claims is filed too, as `scheduled-job-unowned` against devkit,
so a new task cannot go unwatched just because nobody registered it. One that only starts a
program under Program Files, with no script or argument but flags, is a vendor's and is not;
nor is one with no trigger, which the scheduler never starts by itself; nor, for a day after
its session was last heard from, one running a script in a Claude Code job's own folder.
A task is filed only once passes have seen it unowned for an hour, so a test's probe is not.
`python scripts/project_tasks.py` prints every claimed task, its project, and what is
unowned on this machine.

#### The one installer you run by hand

Nobody remembers to run ten installers, and for a while nothing could even say which
ones had been run: `schedule_health.py` reads the scheduler, so a job that was **never
registered** was invisible to it, and two of the jobs above had been missing for weeks on
the workstation that runs them. `scripts/installers.py` is the pass that closes that. It
asks every `scripts/install-*.py` the one question they all answer — `--check`, exit 0
current, 1 needs (re)installing, 2 left alone — and in `maintain` mode runs `--yes` on
each that answered 1: a job never installed, a checkout that moved, an installer that
gained a flag, a task disabled by nobody. `devkit-installers` runs it daily and two
minutes after every logon, so registering *that* job is the only install a machine
needs done by hand, bar the [elevated worker](#the-elevated-worker-one-admin-action-per-pc),
which this pass holds out because no unelevated job can install it:

```bash
python scripts/install-installers-schedule.py --yes   # once per machine
python scripts/installers.py                          # what is current, stale, or left alone
```

Some of them register no scheduled job at all and are driven by this pass alone.
`install-ssh-path.py` puts the real folder of a winget-installed `uv` on the user PATH:
winget's own entry is a symbolic link, which an SSH login is refused (WinError 448), so a
session reaching the PC over SSH otherwise finds no `uv`. It does the same for a Node that
nvm for Windows installed, whose PATH entry is a junction `nvm use` makes again each time.
`install-ssh-python.py` does the same for the Pythons uv manages, which uv reaches through
junctions that login is refused too: an administrator's process makes each one again, so
from an ordinary login it goes out to a peer over SSH and back.
`install-ssh-user-path.py` goes the same way round to undo an OpenSSH 10.4 bug, which drops
the whole user PATH from an SSH login while the machine PATH holds a `%VAR%`: it writes
those entries out as the folders they name.
`install-agent-env.py` puts `project_settings.AGENT_ENV` in the user-level
`~/.claude/settings.json`, adding only the keys missing there: a project's own settings
carry it, but a session started at the workspace root loads no project's settings, and
its Git Bash then mangles `git show origin/main:<path>`. It also installs and selects the
`devkit` output style, unless you chose another: Claude Code's defaults plus the rule that
files are written with the Write and Edit tools, which bypass mode's own prompt contradicts.
`install-user-skills.py` copies each skill under `user-skills/` to `~/.claude/skills`, so one
typed anywhere, like `/new-project`, is on every PC. Edit it here: the next pass overwrites a
copy changed on one PC, and leaves every skill devkit does not ship alone.
`install-git-policy.py` is another; so is `install-wt-profile.py`, which registers the
`Agent` Windows Terminal profile that every agent tab is opened under — without it a
session is drawn as an ordinary shell, and the `+` beside one answers with the default
profile in the default directory rather than another tab in that worktree.
`scripts/wt_profile.py` owns the definition and is what the launchers ask before passing
`-p`, so a machine that never ran it opens exactly the tabs it always did:

What no profile can do is put an **unelevated tab in an elevated window**: `-w` only ever
sees windows at its own elevation. On a machine whose default profile carries
`"elevate": true`, every window opened by hand is elevated while an unelevated launcher is
not, so a tab it spawns gets a window of its own however `-w 0` is spelled. Run the
launcher elevated, or drop `"elevate"` from the default profile — the two sides have to match, and
the launchers print which way they are mismatched when they can see it coming.

```bash
python scripts/install-wt-profile.py            # the plan, changing nothing
python scripts/install-wt-profile.py --yes      # register it (backs the file up first)
```

Two things the pass deliberately does not decide. A job stood down with `harness-switch.py
--off --job <name>` is registered **disabled** by its own installer, which is what its
`--check` then expects to find, so `--on` never needs an install and the pass never
enables anything. And `install-git-policy.py` answers "nothing installed here" with exit
2 and is left there: rewriting global git config on a machine that never opted in is a
decision, not maintenance.

An option an installer should keep — `--merge` on the reconcile pass — is remembered by
nothing but the registered task, so a re-register from defaults would silently drop it.
Put it in devkit's `projects.toml` as `devkit.installers`, keyed by installer file
name; the pass passes it to that installer's `--check` and `--yes` alike:

```toml
[settings."devkit.installers"]
"install-reconcile-task.py" = ["--merge"]
```

`tests/test_installer_contract.py` holds every installer to the contract the pass relies
on — found by name, answers `--check` and `--yes`, names its group, checks through
`devkit_schtasks.run_check`, consults the ledger, and has a row in the table above — so a
new installer joins the pass by existing, and one that cannot be driven fails the suite.

`devkit-workspace-status` is the workspace's own health report, and it is a scheduled job
for a reason worth knowing before you move it: `workspace-status.py` was written as a
SessionStart line, every document here called it one, and **nothing ever ran it** — so a
missing `uv`, an unset git identity and a stranded checkout were all reported to nobody.
It is not an agent
hook now either, and deliberately: the pass is nine seconds, which as a per-session tax is
the kind that gets a check disabled. `--notify` keeps the report as a notice on devkit's
dashboard (the Notices tab) only when there is something to report, so a healthy
workspace is silent.

The first three are the branch-delivery half, and are the ones
`scripts/harness-switch.py --off --group jobs` disables: they exist to move agent
branches along. The rest are machine maintenance and are left running, because stopping
the vacuum cleaner is not part of stopping cooking. Any one of them can still be stood
down by name — `--off --job devkit-dashboards` — and every installer declares which half it is
in (`GROUP`), which is what the switch's list is held to.

`scripts/schedule_health.py` answers the question no artifact can — *did it run at all*
— and names the file above when one exits non-zero, so the reported line is a
pointer rather than a bare exit code. `tests/test_scheduled_jobs.py` holds the contract:
a job registered by hand, or one that leaves nothing behind, fails the suite.

#### The elevated worker: one admin action per PC

Every job above runs unelevated, and one recovery cannot: the DACL on `WSLService` grants
an unelevated token neither start nor stop, and a service stuck in `STOP_PENDING` hangs
every `wsl` call until an administrator ends it. A dispatcher running tasks as admin would
run merged, unreviewed code as admin, so there is no dispatcher. Each PC gets
`devkit-elevated`, a worker with six verbs, none taking arguments:

```bash
python scripts/elevated_request.py restart-wsl-service   # from any unelevated process
python scripts/elevated_request.py fleet-authorize       # peers' SSH keys, see fleet.py
python scripts/elevated_request.py upgrade-machine-apps  # see machine-apps.py
python scripts/elevated_request.py clear-pytest-roots    # see below
python scripts/elevated_request.py defender-exclusions   # see below; also runs unasked
python scripts/elevated_request.py scheduler-log         # see below; also runs unasked
```

`scheduler-log` keeps Task Scheduler's own event log
(`Microsoft-Windows-TaskScheduler/Operational`) enabled. Windows ships it off, and a
Windows upgrade can turn it off again; without it, nothing on the PC says why a job never
started. The worker checks it every six hours with no request.

`defender-exclusions` keeps Microsoft Defender from scanning what devkit and its projects
write all day: the projects root, `~/.devkit`, the agent CLIs' folders, uv's, pip's and
npm's caches and installs, Docker's WSL disks, and the interpreters and tools that run
constantly (`elevated_worker.DEFENDER_FOLDERS` and `DEFENDER_PROCESSES`). Scanning them
held about 15% of an always-on PC's CPU (2026-12-22). The worker checks it every six hours
with no request, adds only what is missing, and never removes an exclusion. A new project
needs nothing, since it lands under the projects root;
`tests/test_defender_coverage.py` fails if the projects root or a folder devkit's tools
write to ever falls outside the list.

`clear-pytest-roots` deletes each `%TEMP%\pytest-of-*` that an elevated pytest run left
owned by Administrators or SYSTEM, idle six hours, which its own user can no longer list.
It moves the folder into its admin-only folder before deleting it and never follows a
link. The fix pass asks for it while a ledger row's step is that folder's `rmdir`, and
retires the row once the folder is gone.

`fleet-authorize` adds fleet peers' ed25519 keys to sshd's administrators file. It
appends and never removes, and it trusts only what it fetches from devkit's origin and
what Tailscale says; `elevated_worker.py`'s docstring has the trade-off.

`upgrade-machine-apps` runs winget, from its admin-only install folder, for every
per-machine app its own `--scope machine` listing names as behind, new majors included,
and `wsl --update`. It holds Docker Desktop and WSL while Docker's engine runs, and runs
at most once in twelve hours, and once more inside them when Docker held something and
has since been stopped. An installed app that winget's listing matches to no package is
looked up by name. Git goes after every other app, watched ten minutes for a
moment nothing of Git's runs. `machine-apps.py` stops an idle PC's Docker, containers and
all, on the first night a release is out, upgrades the per-user apps and uv's Pythons
(`uv python upgrade`) itself, and
`machine-apps.py --measure` says how many nights in a row its own log left any app behind.
`checks/apps_stay_current.py` trusts no log: it asks every PC's winget what is behind.

Or `elevated_request.request(verb)` from Python. Either way the only thing crossing to the
elevated side is the name of an empty file in `C:\ProgramData\devkit\requests\`: the worker
never opens one, and anything else it finds there is deleted and logged.

A request is not an instruction. The worker first asks whether WSL is actually unhealthy,
with the checks `docker-maint.py recover-wsl` uses, each bounded and needing no elevation,
and a healthy service is left alone and logged. A stuck one gets what `recover-wsl`'s
elevated half does: its process ended, a wait for it to settle, and `wsl --update`, so
Windows Update has no install left to retry and hang on. That ends every distro, Docker's
included, and `collectors.py` brings Docker Desktop back, unelevated. It runs at most once
in six hours (`RESTART_EVERY`, kept in the admin-only folder). A run that fails or is
refused reaches the pass through `elevated_request.results`, and is filed for a fixer.

**Installing takes an administrator, once per PC, and cannot be automated.** That is why
`installers.py` holds this one out of its pass. From an elevated terminal, in the static
devkit checkout fast-forwarded to the default branch -- `--yes` refuses a session worktree,
since what runs as admin must come from a tree whose work has landed:

```bash
python scripts/install-elevated-worker.py                 # the plan, changing nothing
python -I -S scripts/install-elevated-worker.py --yes     # install or upgrade; elevated only
python scripts/install-elevated-worker.py --check         # is it current; needs no elevation
```

The plan ends on the exact `--yes` line for this PC, naming its real interpreter rather
than `python`: over an SSH login, `python` on PATH can be uv's trampoline, which fails
there with "uv trampoline failed to spawn Python child process". Run that line.

The task runs a copy of the worker and a private copy of the interpreter (about 36 MB,
stdlib only) in `C:\ProgramData\devkit\elevated\`, which only administrators can write, so
a merged change cannot rewrite what runs as admin. **The install itself cannot have that
property:** it reads the checkout and the Python it copies from places the user can write,
so it assumes a clean machine at that moment.

So the harness never prompts for it. A merged change to the worker does not reach a PC
until someone chooses to re-run `--yes`, a working installed worker keeps working, and only
`--check` reports that its copy is behind. An unreviewed merge plus a prompted admin paste
would be the dispatcher this design refused. The one finding is for a real request
waiting on a PC with no worker: `request` says so and leaves a dated note, the fix pass
names the machine and the exact command, and a fixer runs it over `ssh <pc>`, an
administrator's login on every PC; the finding goes once a worker appears or a day
passes with nobody asking again. It is never the owner's step
(`harness_triage.PERSON_ONLY`).

The installed task is read-only to the user, so `harness-switch.py --off --job
devkit-elevated` is refused unelevated, as is `--uninstall --yes`. `installers.py uninstall`
does not reach it either: take it off a decommissioned PC with `--uninstall --yes` from
an elevated terminal.

Windows-only. Everywhere else the worker and the installer say so and exit 0, `request`
says so and writes nothing, and no step is ever filed.

#### Ingestion collectors, and which machine runs them

A **collector** is a compose service that does scheduled work with nobody connected to it
— ibkr_trader's `serve`, sports_betting's `collector`. Each keeps its own clock inside the
container, so what needs an owner is the container: up where it should run, down where it
should not, and visibly healthy. `restart: unless-stopped` gives none of that. It revives a
container on whichever machine last started one, and does nothing where nobody did.

Which collectors exist is declared once, in devkit's `projects.toml`, beside
`devkit.remoteControl` (`[settings."devkit.collectors".<project>]`, one table each; the
shape below is the same value as JSON): the service, and the project's own health command, run inside the
container and trusted for its exit code.

```jsonc
"devkit.collectors": {
  "ibkr_trader": { "service": "app", "health": ["ibkr-trader", "health"],
                   "handoff": ["uv", "run", "--extra", "archive", "python", "scripts/handoff.py"] },
  "sports_betting": { "service": "collector", "health": ["sports-betting", "health", "--quiet"],
                      "handoff": ["uv", "run", "--with-editable", "../data-lake[archive]",
                                  "python", "scripts/handoff.py"] },
  "social-scraper": { "command": ["uv", "run", "social-scraper", "scrape"], "minutes": 30, "needs": ["db"],
                      "handoff": ["uv", "run", "python", "scripts/handoff.py"] }
}
```

A collector that cannot live in a container — social-scraper drives the installed Chrome
with the browser profiles in its checkout — declares a `command` instead of a `service`.
It gets a **Scheduled Task of its own, named after it** (`social-scraper`, never
`devkit-`, because it is the project's job, not devkit's). That task runs
`collectors.py fire <name>` every `minutes` while you are logged on. The fire starts the
compose services the collector `needs`, runs the command from the project's checkout
without a console window, and kills the whole process tree if the command outruns the
task. It writes `logs/collector-<name>.log` and exits with the command's own code, so 0
must also cover "ran and deliberately did nothing". The command is read at fire time, so
editing it needs no re-registration. Only a changed `minutes` does, and the next pass
makes it. `collectors.py run-once <name>` runs a scheduled
collector by hand with its output in the terminal, whatever this machine is set to —
its first, slow run before `run-here`, say — and refuses while the scheduled run is going,
since the two would share one browser profile.

**Which machine runs them is not in that file**, because every workstation shares it. It is
`logs/collectors.machine.json` in the static devkit checkout, written by
`scripts/collectors.py` and read by nothing but this machine:

```bash
python scripts/collectors.py                     # declared, assigned, running
python scripts/collectors.py run-here            # this machine runs them all; starts them now
python scripts/collectors.py stop-here           # this machine must not; stops them now
python scripts/collectors.py release ibkr_trader # forget one: neither started nor stopped
```

A machine never assigned is **hands off**, so a fresh workstation starts nothing.

The dashboard's Jobs tab lists every declared collector, whether or not any PC runs it, and
turns it on or off from there. So declare one that is meant to stay off too: undeclared, it
has no entry at all, as d2-trader's `worker` had none until 2026-12-25. One whose data
cannot leave a PC names that PC as its `host`: the tab then offers only "off" and that PC,
and `run-here` refuses on any other.

**Moving a collector, data and all, is one command** on the machine that runs it — to
free a PC before a game, say:

```bash
python scripts/collectors.py move ibkr_trader --to desktop-ml5f3pj
```

That needs a `handoff` beside the collector: the project's own command that carries its
data through a store both machines reach (ibkr_trader's dumps its database to its S3-compatible archive store), since
devkit is stdlib only and reaches neither. `move` stops the collector's service, runs
`<handoff> export --from <this PC> --to <host>` from the project's checkout, and on success
sets this PC to `stop` and stops the project's other containers (`docker stop`, never
`down`; the volumes stay). The other PC's next pass, within 15 minutes if it is on, finds the
handoff with `<handoff> pending --host <itself>`, runs `<handoff> import`, sets itself to
`run` and starts it as `run-here` would — whether it was set to `stop` or never assigned.
A scheduled collector (`command`) moves the same way. In place of stopping a service,
`move` waits for a scrape already running to finish (up to the task's one-hour limit,
and it refuses rather than end one still going then), removes the task, and leaves the
compose services it `needs` up, since the export dumps that db. The receiving pass
registers the task once its import is done.
An export that fails starts the service, or registers the task, again and changes nothing; an import that fails
fails that pass and is tried again on the next one. Until the other PC has taken it over
nothing runs the collector, so this PC keeps asking, and its pass fails once that is
overdue. A machine is named as the ledger names it (`$DEVKIT_HOST`, else its hostname, in
any case). `python scripts/collectors.py` shows a handoff waiting in either direction.
`collector_handoff.py` holds the contract the project's command answers to.

A container that writes only its own PC's disk leaves the other PC without the data, however
healthy it reports. `publish`, with `publishMinutes`, is the project's command that pushes
it to the shared store, and the PC running the collector runs it on that interval
(`scripts/collector_publish.py`). A failed push is tried again on the next pass and fails
the pass only after a day.

A collector without a `handoff` moves by hand, and its data stays where it was: `stop-here`
on the old machine, then `run-here` on the new one.

While `move` exports, it holds the collectors pass lock (`PASS_LOCK` in
`scripts/collectors.py`), waiting for it as `run-here` does. A scheduled pass meanwhile stands down rather than restarting the
service under the dump, a scheduled collector's fire runs nothing, and the dashboard keeps the row green. The receiving pass runs its import
under its own lock, whose bound allows for the restore, so two imports never overlap.

`devkit-collectors` is registered everywhere and acts only on the assignment. It starts a
stopped collector with `docker compose up -d <service>`, stops one on a `stop-here` machine
with `docker stop`, and redeploys (`up -d --build`) a running one whose code is older than
its checkout's HEAD -- only when that HEAD is on origin's default branch and no tracked file
is edited, so a timer deploys merged code and nothing else; otherwise `logs/collectors.log`
says why it held. A collector whose image copies in a sibling checkout names it in
`buildsFrom`, and a merge there redeploys it on the same terms -- unless the project's own
PR gate pins that sibling to a commit, as ibkr_trader's pins `data-lake`: then the image is
built from a context staged at the pin, and only a move of the pin redeploys it. While such
a collector's health check fails, its verdict names the merged code the pin lacks. A container it started or redeployed is not health-checked for its
`settle` minutes (default 60, settable per collector beside `health`): until every job
inside has fired on the new code, the verdict is still the old code's. A scheduled collector's task is registered on a `run-here` machine, and
removed on a `stop-here` or `release`. devkit's dashboard gets a `collector: <name>` row
per assigned collector. A container shows its live state on every read, plus the last health
verdict, shown amber rather than red because it is the project's verdict, not a failure
of the job. A scheduled one is judged from its task like any devkit job: red on a failed
or missing run, amber when overdue; its row names that fire's log. Neither kind is in
`schedule_health.report`, so a collector's failure is never filed as a devkit defect.

#### Every PC at once: `fleet.py`

`collectors.py` sees one machine and `move` has to be typed on the one that runs the
collector. `scripts/fleet.py` asks every workstation on the tailnet instead:

```bash
python scripts/fleet.py                         # every PC's free memory and collectors
python scripts/fleet.py move sports_betting --to desktop-ml5f3pj   # from any PC
python scripts/fleet.py rebalance               # what would relieve the shortest PC
python scripts/fleet.py rebalance --apply       # make that one move
```

There is no list of machines. A PC joins by being on the tailnet with this checkout and
OpenSSH Server running; the rest sets itself up. The PCs share no login, so each publishes
who it is for SSH -- its login name, its ed25519 public key (made if it has none), its
tailnet address and where its checkout sits under its home -- as
`refs/devkit/fleet/<host>` in this repository, and `fleet.py join` on every PC reads the
others' into a marked block of `~/.ssh/config` (`Host` / `HostName` / `User`, nothing
outside the markers touched) and adds their keys to the file its own sshd reads. The
`devkit-after-merge` job runs `join` every cycle, so by hand it is only for a PC you want
set up now:

```bash
python scripts/fleet.py join        # publish this PC, configure and authorize the others
```

For an administrator login that file is `C:\ProgramData\ssh\administrators_authorized_keys`,
which only an elevated process may write, so `join` asks the
[elevated worker](#the-elevated-worker-one-admin-action-per-pc) for `fleet-authorize`. The
worker fetches the records from devkit's origin itself and adds a key only for a host
Tailscale lists at the address its record claims; a failure reaches the fix pass like any
other worker result. Nothing is left to a person but installing the worker. Keys are only
ever added. **The trade-off:** whoever can push refs to this repository *and* is a peer on
the tailnet can add an SSH key that logs in to an administrator account. One PC that
does not answer costs a row saying why in words -- no published login (wrong user), no
config entry here, its key not authorized there, sshd not listening, offline -- and changes
nothing else: `fleet.py` holds no state
and a move is still `collectors.py move`, run over SSH on the machine that owns the
collector and picked up by the destination's next pass. A PC that answers but whose
checkout predates `fleet.py` says so rather than reading as unreachable: pull devkit there.

**Claude sessions carried between PCs.** agent-terminal leaves each PC's sessions on one
PC that stays on, which it reads from `%LOCALAPPDATA%\AgentTerminal\sync-host.txt`. A PC
without that file gets it from its peers, over SFTP, from `devkit-after-merge` or from
`fleet.py join` (`scripts/session_sync.py`). The name is kept in those files alone, since
this repository is public; set the first PC's by hand. If two peers disagree, or name a PC
that is not in the fleet, nothing is written and the pass says so. Every pass then looks at
that PC. A day without an answer, or little disk left, is a finding. `fleet.py` prints the
size of `~/.agent-terminal-sync` there, which devkit only ever reads.

So one worktree can stand on two PCs, one copy older. `scripts/carried_sessions.py` asks
agent-terminal's own records which it is, and the older one is never shipped, rescued or
given to a fixer, nor is any carried tree while those records cannot be read. A ship intent
in it waits until its tab is opened on this PC and takes the newer version.

An assignment is a file on each PC, so it can outlive what acts on it. A `problem:` line
names a collector assigned to a PC whose `devkit-collectors` job is disabled or missing,
as happens when a PC is stood down by hand with its assignment left behind. That
collector runs nowhere. Move it with `fleet.py move`, or `collectors.py run-here` on the
PC that should run it and `stop-here` on the one standing down.

A PC that is off or reinstalled can report nothing, so each PC running a collector also
says so on devkit's origin (`collector_lease.vouch`). When no PC has said it for a day, the
fix pass on any PC reports the collector as running nowhere: to you, as a PC to power on,
while Tailscale says that PC is off, and to a fixer once it has been back an hour without
claiming it. `stop-here` and `release` take
the claim back, so one you turned off is never reported.

`rebalance` picks only a collector declaring `"rebalance": true`, and only when the
destination keeps at least four gigabytes afterwards. `memoryGb` declares what a collector
costs where `docker stats` cannot see it. A named `move` needs only a `handoff`, and is
refused unless the destination has the project's checkout and `.env`.

#### One collector, several PCs: `failover`

A container collector declaring `"failover": true` may be assigned `run` on several PCs at
once. `scripts/collector_lease.py` has exactly one run it, by a claim on GitHub that the
holder renews every pass. When the holder goes quiet for the claim's TTL, another PC takes
it over, the one with most free memory first; a PC that comes back stands by. No data
moves, so it suits only a collector whose copies can be merged afterwards. A PC on a devkit
older than this ignores the claim.

`move` works from the PC holding the claim alone, and is refused on one standing by, whose
data is older than the holder's. A PC standing by does take over a handoff sent to it.

#### Shared secrets: change a key on any PC

**Change or add a key in a project's `.env` on any PC, and every PC has it within about
twenty minutes of being on.** Nothing else is done by hand, on a new PC or a fresh checkout
either. Where two PCs change one key, the newest `.env` wins. A key left blank, or reset to
the example's placeholder, is put back rather than spread.

A project's `.env` holds two kinds of line: secrets that are the same on every PC (an API
key, a password) and values only one PC can have (a port, `COMPOSE_PROJECT_NAME`). The
secrets live once, as `~/.devkit/secrets/<project>.env` on the PC `devkit.secretsHost`
names in `projects.toml`, outside every repository. The `devkit-secrets` job on that PC
first asks every PC that is on for the keys changed there, and takes them into the store.
Every PC's job then reads the store over SSH and merges it into each checkout's `.env`: a
key already there takes the store's value, a missing one is appended under a marker
comment, a checkout with no `.env` gets its `.env.example` with the shared keys set in it,
and every other line is left alone.

```bash
python scripts/secrets_sync.py         # what a pull would change here, by key name
python scripts/secrets_sync.py sync    # what the job does, now rather than at its next run
```

That first step also runs `seed`, which takes every key whose name says secret
(`secrets_sync.is_secret`: `..._KEY`, `..._TOKEN`, `..._PASSWORD`, `..._USER` and the
like) from every PC's `.env` files, adds
those the store lacks, takes the newest file's value where PCs disagree and names the key.
It never changes a key the store holds. Nothing prints a value. A local database's
credential (`POSTGRES_PASSWORD`, `DB_...`) is the exception both ways: a database accepts
only the password it was created with, so `seed` leaves one the PCs disagree on per PC,
and a pull never replaces one a `.env` has. Where it creates the `.env`, it asks this PC's
own database (`scripts/database_login.py`) whether the login in `.env.example` works, and
uses the shared one only if that is refused. A database it cannot ask, one whose container
`docker compose down` removed included, leaves the filling in to a later pass. A key the project
rewrites itself, such as a single-use token each login replaces, is named per project
under `devkit.rotatingSecrets` in `projects.toml`: `seed` never stores it and a pull never
touches it, even where the store already holds it.

#### Alerts: one topic, the owner's phone and workstation

Every app that alerts a person sends through one function, so every alert reaches the
same two devices and no app configures a channel. A project turns it on with
`[notify] enabled = true` in its `.devkit.toml`; the next `--pull` vendors
`devkit_notify.py` into its `[paths] app` package, and the app calls
`devkit_notify.notify(title, message, priority=..., click=..., tags=...)`.

The alert goes to one ntfy topic. The phone's ntfy app subscribes to it; on the PC whose
`devkit.machineRole` is `workstation`, the `devkit-notify` job (`scripts/notify-listen.py`)
follows it and shows each alert as a Windows toast, catching up on what it missed while
asleep. The topic is a **per-PC user environment variable**, never a repo's or an app's
`.env`: devkit is public, and anyone who knows the topic can read it.

```powershell
setx DEVKIT_NTFY_TOPIC <topic>            # once per PC; DEVKIT_NTFY_SERVER defaults to ntfy.sh
python scripts/install-notify.py --yes    # register the listener (installers.py does it daily)
```

**devkit itself sends nothing here.** Its own jobs -- acceptance checks, robo QA, the
daily workspace report -- keep a notice for the dashboard's Notices tab instead
(`scripts/notices.py`); the owner turned devkit's notifications off on 2026-12-19. The one
exception is `scripts/outcome_watch.py`: broken apps that nobody is being sent to fix.

An app in a container passes the variable through its compose file, as
`DEVKIT_NTFY_TOPIC: ${DEVKIT_NTFY_TOPIC:-}` under `environment:`. A process started
before `setx` reads it from the user's registry hive instead; a `docker compose up` from
such a process does not, so restart it or sign out once.

#### Dashboards that sleep when nobody is looking

`devkit.dashboards` in `projects.toml` declares each project's dashboard. One stdlib
gateway, `scripts/dashboards.py serve` (task `devkit-dashboards`, at logon, resident),
holds every dashboard's public port on 127.0.0.1. The first request starts that dashboard
and waits until it answers. After 30 minutes with no traffic (`idleMinutes`), the gateway
stops it, so it holds no memory until the next request. An entry is a host `command` run
from the checkout, carrying `{port}`, or a compose `service` with the `backendPort` it
publishes. The public port is the project's `app` port in `ports.toml` unless the entry
names one.

Dashboards run on one PC, `devkit.dashboardHost`, unless an entry names its own `host`.
Every other PC's gateway still holds the same ports and forwards each request over an
SSH tunnel to that PC's gateway, so the same URL works from any PC and the PC you are
sitting at starts nothing. When the host is unreachable, the page returns a 503 that
says why. The exception is an entry with `standIn = true`, as devkit's own has: the PC you
are sitting at runs that one itself until the host is back. A dashboard reads its data on
the host.

```bash
python scripts/dashboards.py                 # each URL, awake or asleep
python scripts/dashboards.py open d2-trader  # open it in the browser, which wakes it
python scripts/install-dashboards.py --yes   # register the gateway and start it
```

A host dashboard is restarted onto merged code once its checkout's default branch moves.
The gateway's own log is `logs/dashboards.log`, and each dashboard's output from its last
wake is in `logs/dashboards/<project>.log`. A wake that dies before serving names the line
of that output saying why, in the log, the state file and the 503. One that finds Docker
down waits for it, any other failure is tried again, and one that lasts half an hour goes
on the ledger for a fixer (`scripts/dashboard_failures.py`).

**A web app or game you are changing is served the same way, from its working files.** Its
entry says `app = true`, and its command runs the project's dev server on `{tree}`. The
main checkout is at `http://127.0.0.1:<port>`, and each worktree under
`.claude/worktrees/` is at `http://<worktree>.localhost:<port>`, so parallel sessions are
side by side in tabs and nothing has to be merged, or committed, to be seen. Loading the
page starts its server, `idleMinutes` after the tab closes stops it, and at most
`app_views.MAX_AWAKE` run at once: one more stops the one loaded longest ago, whose tab
shows it again when reloaded. The vendored `/show` skill
(`.claude/skills/show/SKILL.md`, in projects with `[frontend] enabled`) has a session
wake its own worktree's address and hand it over:

```bash
python scripts/dashboards.py show ../sprite-arena/.claude/worktrees/jump-physics
```

An `app` owes no `dashboard_e2e` or `dashboard_perf` test: it hands over no worker's
results.

**To give a project a dashboard, tell a session there to create one, or type
`/create-dashboard`.** The vendored skill (`.claude/skills/create-dashboard/SKILL.md`)
has it write only the page, its server and their tests, and queue a task that registers
the dashboard here.

**A dashboard serves what workers already computed, and keeps its own tests.** Under
[`.claude/rules/dashboards.md`](.claude/rules/dashboards.md), a project whose
`.devkit.toml` sets `[dashboard] enabled = true` must have at least one `dashboard_e2e`
test and one `dashboard_perf` test, and the vendored `test_dashboard_tests.py` checks
this in that project's own suite, along with a page `<title>` that names the project. A perf test holds each request to `[dashboard]
budget_ms` (default in `harness_config.DashboardConfig`) while the worker's computation is still running, timed with
`scripts/hooks/dashboard_tests.py`. Each adoption of a devkit release turns the switch on
for every project declared here (`scripts/dashboard_switch.py`, run by
`upgrade-project.py`). So a project without both kinds of test fails its own suite, and
its own fixer adds them. devkit is not made red for another project's tests. devkit's own
tests are in `tests/test_devkit_dashboard_served.py`.

**Every script a project keeps runs from its dashboard.** The gateway answers
`/.devkit-gateway/scripts` on each dashboard's port itself, awake or asleep. The page
shows one card per script listed under `[[scripts.run]]` in the project's `.devkit.toml`,
with its inputs as fields, a Run button and the output as it streams. A run is started in
the background (`scripts/script_runs.py`) and the request returns at once. Only a listed
command with its declared inputs can run, and only from the page's own origin on
loopback, carrying the token this gateway put in it. With `[scripts] enabled`, the
vendored `test_script_index.py` fails the project's suite on any script under `scripts/`
neither listed nor exempted with a reason under `[scripts.exempt]`. The same adoption step
turns it on beside `[dashboard]`. `python scripts/dashboards.py scripts PROJECT` opens the page,
and `python scripts/hooks/script_index.py list` prints the same index for an agent.

A host command runs under the Node its checkout's frontend asks for: `.nvmrc` or
`.node-version`, else `engines.node` in its `package.json`. Where PATH's `node` falls
short, `scripts/node_toolchain.py` provides a per-user copy under
`%LOCALAPPDATA%\devkit\node` (`~/.cache/devkit/node` elsewhere), fetched once from
nodejs.org and checked against the release's published SHA-256 digests. `worktree.py provision` runs the
frontend's npm install under the same copy. When no copy can be had, the 503 says
`node <have> < <need>`.

#### Remote Control servers, and why keeping them up is a job

`claude remote-control` puts a session running on this machine in front of the phone at
`claude.ai/code`. One server per project covers every conversation in that project — it
serves sessions on demand from the device — so what needs managing is the project, not
the session.

Two facts make that a scheduled job rather than a terminal you leave open. A server that
loses the network for ten minutes **exits**, and nothing restarts it. And a server that
never exits means a process called `claude` is always running, which is exactly what
`scripts/agent_clis.py` refuses to update over — so an always-on server silently
disables the nightly CLI update it depends on.

`scripts/rc-servers.py` owns both halves. Every fire restarts what died; once a day,
when every served project has been quiet long enough, it stops the servers, updates the
CLI in the gap, and starts them again. Restarting inside four hours brings each session
back, so the cycle costs the conversations nothing.

Nothing is served until you opt a project in, because a standing server costs real
memory. The setting lives in devkit's `projects.toml`, `[settings."devkit.remoteControl"]`,
changed on a task branch like any committed file; the examples below are its value as
JSON:

```jsonc
"devkit.remoteControl": ["devkit", "carameli"]
```

or `"all"` in place of the list, which serves every project in the registry
(`projects.toml`'s `projects`) -- on hold or not -- and re-reads them on every fire, so a
project plugged in later gets a server with no edit here; `hosts` says which machine
serves which. Or, with the knobs:

```jsonc
"devkit.remoteControl": {
  "projects": ["devkit"],           // or "all"
  "spawn": "same-dir",              // or "worktree" — see below
  "permissionMode": "acceptEdits",  // reaches the server; a phone session ignores it
  "idleMinutes": 20,                // transcript silence before a restart is allowed
  "updateAt": "04:45",              // after devkit-global-tools, deliberately
  "capacity": 8,                    // sessions per server; the CLI's own default is 32
  "powerSaving": false,             // see below — not a free saving
  "awayMinutes": 15,
  "hosts": {"*": "desktop-a", "data-lake": "desktop-b"}  // or just "desktop-a"
}
```

`hosts` is for a workspace checked out on more than one PC. The setting is the same on
every machine, so without it each PC serves every project and the phone lists each one
once per machine. With it, a project gets a server only on the machine named for it
(`"*"` covers every project not named on its own), and every other machine stops the
server it was running for that project on its next fire. Hosts are spelled as
`harness_events.host_name` spells a machine: `$DEVKIT_HOST`, else the hostname,
lowercased. A project `hosts` leaves unassigned is served nowhere, and each machine's
`logs/rc-servers.log` says which host it is waiting on. There is no failover: while the
named machine is off, its projects have no server.

**Turning it off** is removing the setting: the next fire on each machine stops every
server its state file holds and runs no CLI update, since nothing is cycled. Stand the job
down too (`harness-switch.py --off --job devkit-rc-servers` on each PC), so the installer
keeps it registered disabled. While the setting is unset that stand-down is never reported
as overdue (`schedule_health.NEEDS_SETTING`); once it is set again, a PC where the job is
still down is. The setting is unset today.

`permissionMode` reaches the server as `--permission-mode`, and **it does not raise the
mode of a session the phone spawns.** A spawned session is handed the server's mode as the
CLI's `--inherit-permission-mode`, "used only when nothing else configures one" — and the
mobile app configures one when it creates the session, so the session lands in `auto`
however this is set. A `permissions.defaultMode` of `bypassPermissions` in
`~/.claude/settings.json` loses to the app the same way. What a phone session does honour
is a `permissions.allow` entry, which applies in `auto` mode too, so that is where a
standing grant for a phone actually goes. Either way it is a standing grant on an
unattended machine reachable from the internet, which is why neither is a default.

`spawn` chooses where an on-demand session lands. **`worktree` mode is not the box tier
`worktree.py` owns** — Claude Code cuts its own worktrees under
`<repo>/.claude/worktrees/<name>`, inside the checkout, and **nothing in this harness
reaps that tier.** Claude Code offers keep-or-remove when a worktree session exits,
naming what would be lost, and its retention sweep (`cleanupPeriodDays`, 30 days unless
you set it) removes a stale one only when it is clean, fully pushed, unlocked and carries
Claude Code's own creation marker. Every one of those conditions is a way to miss: an
unpushed commit or one untracked file keeps a worktree forever, and a project whose
pre-commit hooks rewrite a *tracked generated* file — carameli's `.secrets.baseline`,
which `detect-secrets --baseline` restamps on every run — leaves every session worktree
permanently dirty and so permanently ineligible. They accumulate: 78 across three
checkouts by 2026-09-16, three of them holding unshipped work with tests. Nothing holding
work is ever swept, which is the half of the guarantee that does hold; the other half is
that nothing empty is swept either. `agent-worktree.py`'s delete menu is the manual
remedy, across every tier in `scripts/hooks/worktree_tiers.py`.

The single thing the tier does not get is the **stack** half: no port lease and no
`COMPOSE_PROJECT_NAME`, so two concurrent sessions that each bring a compose stack up
collide on both. That makes `worktree` the right mode for sessions that edit code and
ship — which is what a phone is for — and `worktree.py new` still the right one when a
session needs services. The generated `.gitignore` covers `.claude/worktrees/`; a project
generated before that line existed needs it added, or the nested checkout shows up
untracked in every `git status` and reads as `holds_uncommitted` to anything that
inspects dirtiness.

On memory: a server costs 300–420 MB as a process, and then holds every session the
phone spawns for as long as it lives — which is where the growth actually is, so
`capacity` is the knob that matters and it is bounded well below the CLI's default of 32.

`powerSaving` stops the servers while someone is using the machine and starts them again
once the keyboard has been quiet for `awayMinutes`. It is **off by default and is a real
trade-off, not a free saving**: restarting brings sessions back only inside about four
hours, so a full day at the desk loses them rather than pausing them. Worth it on a
machine tight on memory; wrong if you want to pick up this morning's phone conversation
after lunch.

`python scripts/rc-servers.py status` reports what is up and what is active without
touching anything; `up`, `cycle` and `down` are the manual verbs.

#### What agents leave behind, and the job that reaps it

A server holds every session the phone spawns for as long as the server lives, so a
conversation left open at breakfast is still a 300 MB process at dinner. `rc-servers.py`
tracks servers only by the pids it wrote down, so a server it started under an earlier
`spawn` setting outlives the change and keeps accepting sessions beside its replacement.
And a `vite` an agent started in the background outlives the agent, because the shell it
ran in does. On 2026-09-07 those three together held five gigabytes of a sixteen-gigabyte
desk while seven agents paged.

`scripts/reap-stale.py` is the pass that notices, and `devkit-reap-stale` runs it at
`rc-servers`' interval. Three findings, three tests: a spawned session whose transcript
has not moved for `sessionIdleMinutes` (default two hours); a named server the state file
does not own, once nothing active is under it; a dev server -- or a `python -m pytest`
left by a shell call cut off mid-run -- whose ancestry reaches no living editor, terminal
or agent. Interactive sessions carry no `--sdk-url` and are never
candidates; anything whose activity cannot be read is kept. `status` prints every finding
with its verdict and touches nothing; `maintain` acts, and appends each process it stopped
to `logs/reap-stale.history.log`, which is never rewritten.

A `docker` or `docker-compose` CLI with no living owner, half an hour old, is reaped the
same way (`dockerClis`). On 2026-10-08 an orphaned `compose up --wait` spun for hours
against a wedged engine. A CLI whose owner is alive, Docker Desktop's own included, is
never in scope.

A Chrome that has no window open is ended too (`idleChrome`, `scripts/idle_chrome.py`).
Closing its last window does not always end it: on 2026-12-29 one ran for hours with none,
thirteen processes on a PC short of memory. A minimised window counts as open, and a
Chrome a program drives, with its own profile, headless or with a debugging port, is never
in scope. Over SSH no window can be seen, so there Chrome is always kept.

The same pass reaps a session worktree (`.claude/worktrees/<name>`, and Codex's) whose PR
merged at the tree's `HEAD`, once it is clean and no transcript has moved in it for
twelve hours, taking down the compose project it named in its `.env` with it
(`scripts/session_trees.py`). `worktree.py reconcile` covers only the box tier, and a fixer's
stack otherwise outlived its PR by days. A tree the fix pass or the queue sent a session at
goes the same way once its PR was closed unmerged at its `HEAD`, `.venv` and
`node_modules` with it, so abandoned fixers do not fill a small disk. Any other stack running from the tree keeps it,
and `logs/reap-stale.log` names that tree until the stack moves to the checkout. A clean
tree whose commits no PR holds is never reaped: after three quiet days the log names it,
and the fix pass sends a session to land its work or drop it (`scripts/fix_stranded.py`).
So is one holding files nobody committed, which that session pushes before anything else.
A checkout git was stopped in the middle of cutting is removed.
A tree holding something only an administrator
may open -- pytest run elevated leaves such a `.pytest_cache` -- is not counted as a
failure: its line in `logs/reap-stale.log` gives the command to run from an elevated
shell. One whose owner is the user running the pass needs none: the pass resets its
permissions and removes it. The settings sit beside
`devkit.remoteControl` in `projects.toml`, unset there so the defaults hold:

```toml
[settings."devkit.reapStale"]
sessionIdleMinutes = 120
devServers = true
dockerClis = true
idleChrome = true
```

```bash
python scripts/reap-stale.py status               # what it would stop, touching nothing
python scripts/install-reap-schedule.py --yes     # every 15 minutes, from the static checkout
```

`scripts/memory-inventory.py` is the
read-only page in front of that: the images holding the most memory, every `claude`
process with its role and idle time, the MCP servers, every dev server with its owner,
and `reap-stale.py status`'s own verdict as the last section. It answers the question a
person asks before deciding what to close, without starting an agent to ask it.

One limit worth knowing: a session spawned in place shares the project's transcript
directory with every interactive session there, and the ids never appear inside a
transcript, so such a session reads as active for as long as anyone works in that
checkout. Worktree-spawned sessions are matched by id and have no such ambiguity, which
is one more reason `spawn: worktree` is the setting to prefer.

#### devkit's dashboard: nothing is ever totally invisible

Unattended jobs are invisible by construction. They run windowless, their stdout goes
nowhere, and the only sign one has stopped is a line in the next `workspace-status.py`
report — which requires someone to read it. devkit's dashboard,
<http://127.0.0.1:8790/>, is the always-there half of that. It is served by the
dashboard gateway like any project's (`devkit.dashboards.devkit` in `projects.toml`), so
it wakes on the first request, sleeps when unused, and runs merged code after a merge.
It replaced the taskbar tray, which `installers.py maintain` deletes (`RETIRED`).

Each section is a tab (the address keeps which one, e.g. `#jobs`), and the header links
every other dashboard the gateway serves.

| Section | What it shows | Read off |
| --- | --- | --- |
| dashboards | every `devkit.dashboards` entry: its link, and whether the gateway has it awake, asleep or in error; the others are also linked from the header | `projects.toml` and the gateway's state file, `dashboards.STATE` |
| alerts | each step the ledger awaits a person for, with the command that retires it; the fixers turning amber | the newest fix-pass history line |
| fixers | each session the pass dispatched: when, project, task, how long, tool calls, tokens in, out and cached, and the ledger items its branch resolved; output tokens per day | Claude Code transcripts opening with the pass's `ROLE` |
| fix passes | every pass: mode, fixers sent, findings filed, backlog, owed, at work, waiting, and why project sends were held; passes and sends per day | `logs/fix-pass.history.jsonl` |
| issues | what is open on the harness-events ledger, what was registered, what was resolved and where it landed; both per day | `harness_triage.load` |
| scheduled jobs | every job and collector: verdict, last and next run, cadence, how long its last run took, how much it printed, failures this week, and its last runs and their causes | the scheduler, and `logs/job-runs.jsonl` |

It makes no judgement of its own — `schedule_health.problems` decides what counts as a
problem, `collectors.status_rows` how a collector is, and the pass whether the fixers are
stuck; the page adds only how loud each answer is. A second opinion would disagree with
the `workspace-status.py` line about the same machine. The fixers turn amber when a red
harness holds every send, or when one has been owed for `devkit_dashboard.STUCK_PASSES`
passes with none sent, at work or waiting. A stale login step does not stay red: the pass
retires it once a fixer that began after it reaches an outcome (`fix_loop.retire_login`).

A job's duration and output size come from `log-wrap.py`, which appends one line per run
to `logs/job-runs.jsonl`; a job shows runs from its first run under it. A job not run
under it (`OFF_THE_LEDGER` in `tests/test_installer_contract.py`: the gateway, the fix
pass, the elevated worker) shows the scheduler's view alone. "How much it printed" is the generic measure of what a job did: no collector
reports rows collected today, so a collector row carries its project's own health verdict.

The page covers every PC, not only the one serving it. It asks each other PC over SSH
for that PC's own passes, fixers, jobs and robo QA every couple of minutes, using the
same reach as `fleet.py`. It reads the ledger from the peer shards each PC already
mirrors, and marks every row with the PC it came from. A strip in the header colours
each PC. A PC that is off on Tailscale is grey, and one that stopped answering is amber,
with its last answer still shown.

**The jobs tab can also change things.** Each devkit job has a switch on each PC. The switch
runs `harness-switch.py --on/--off --job <name>` on that PC, so the job's installer keeps
it the way you left it. Each collector has a "Runs on" choice of a PC or off. Choosing
off runs `collectors.py stop-here` on each PC that runs the collector. Choosing a PC when
the collector is off runs `run-here` there. Choosing a different PC runs `move` from the
PC that has it now, and the collector's data moves with it. Only a collector that
declares a `handoff` can move; any other has to be turned off first. The page shows each
control as it runs and why one failed, and `logs/devkit-dashboard.controls.jsonl` keeps
a line per control. `scripts/dashboard_controls.py` says what is refused and why.

```bash
python scripts/dashboards.py open devkit        # the page, which wakes it
python scripts/devkit_dashboard.py --once       # the same state as JSON
python scripts/devkit_dashboard.py --machine    # this PC's own part, as a peer answers
```

The global-tools pass is the machine-wide counterpart to the project upgrade. Some of
this workspace's MCP servers are launched from a **globally installed** npm bin rather
than through `npx`, so the global install is the pin and nothing was moving it; the same
is true of every linter reachable without a project venv. (chrome-devtools is the
exception: it is registered at user scope as `npx -y chrome-devtools-mcp@latest
--isolated`. `--isolated` gives each session its own temporary Chrome profile. Without
it, every session shares one profile, and a second session's `new_page` is refused with
"The browser is already running".) `scripts/global-tools.py` reads the outdated set from npm itself
rather than from a list that would go stale, updates each package to the exact version it
reported, and skips `npm` and `@anthropic-ai/claude-code` — the two things that would have
to still work in order to undo a bad update.

It is the one devkit artifact that keeps a **history** rather than overwriting per run,
because an unpinned auto-update is noticed days after the bump that caused it: each pass
records `npm install -g <name>@<old>` for everything it moved. A registry it cannot reach
is recorded and exits 0 — a laptop offline at 04:30 is the system working, and a job whose
alerts fire on the normal case is a job whose alerts nobody reads.

**The agent CLIs move in the same pass, through their own updaters.** `claude` and
`codex` are native installs here, not npm globals, so `npm outdated --global` reports
neither and the two binaries this workspace runs most were the ones nothing was moving.
`scripts/agent_clis.py` runs `<cli> update` for each, having first asked the machine what
is running: **an agent with a live process is skipped**, because an update replaces the
binary that session is executing. A machine that cannot be asked what is running counts
as running. A CLI whose update failed gets its `doctor` report recorded next to the
failure; a healthy one does not, so the artifact stays readable.

```bash
python scripts/install-global-tools.py            # what it would register
python scripts/install-global-tools.py --yes      # daily 04:30
python scripts/global-tools.py                    # what is behind, installing nothing
python scripts/agent_clis.py --yes                # the agent CLIs alone
python scripts/agent_clis.py --agent codex --doctor
```

**The apps under both move from 05:00, in `devkit-machine-apps`.** `scripts/machine-apps.py`
moves every app `winget upgrade` lists, new majors included, Node out of the major its
package is named for (`elevated_worker.SUCCESSORS`), a Node that nvm for Windows installed
(`scripts/nvm_node.py`), and uv's Pythons. The per-user
installs are upgraded in the job itself; the per-machine ones and WSL by the
[elevated worker](#the-elevated-worker-one-admin-action-per-pc). **Docker is stopped for
its upgrade only when the PC has been idle half an hour**: the job stops Docker Desktop and
its containers, waits for the worker's answer and starts them again. The task fires every
15 minutes after the day's pass too, and `--when-due` exits at once unless that pass held
Docker for someone who has since been away half an hour: a PC shut down at night runs
its catch-up at boot, with someone at it. Each move is recorded in `logs/machine-apps.log`
with the `winget install --version` that undoes it.

```bash
python scripts/install-machine-apps.py --yes      # daily from 05:00, idle retries after
python scripts/machine-apps.py                    # what is behind, upgrading nothing
```

On a desk where an agent window is nearly always open, that nightly pass skips nearly
every night — so the other half of it runs where the answer is different by construction.
`scripts/resume-sessions.py`, the "Agents: Resume Recent Sessions" task, updates the
agents it is **about to** resume in the gap before the tabs open. Only those agents, only
while none of them is running, and `--no-update` opts out.

The prune runs `--idle-only`: it always clears images and build cache inside the VM,
but declines to compact while containers are up; reclaiming the VHDX needs
`wsl --shutdown`, and stopping a running stack at 04:00 for disk is not a trade to make
unattended.

The stop-idle pass is the other half of that trade. `restart: unless-stopped`
resurrects on every boot whatever was left running, so a stack someone brought up once
runs around the clock; nightly, any stack that has **opted in** (`[docker]
auto_stop = true` in the project's own `.devkit.toml`) and shows no established
connection to a published port -- with a grace window for anything recently started --
is stopped. `docker stop`, never `down`: containers and named volumes survive, and a
stopped stack stays stopped across reboots until something wants it again
(`docker-maint.py up`). Opt-in is
the safety property: a collector-style stack doing scheduled work with no client
connected looks exactly like an idle one, so it is safe by default rather than by
being remembered.

One failure none of these jobs can mend is WSL's own service stuck stopping — a Windows
Update WSL install that cannot stop it leaves it there, every `wsl` call hangs, and
Docker's engine cannot start. The jobs run unelevated and may not end a service, so they
detect it and name a person's step, which surfaces on the dashboard:
`docker-maint.py recover-wsl`. It ends the service
through one UAC prompt, installs the pending WSL update so the failed install has
nothing left to retry, and restarts Docker Desktop as the signed-in user, never
elevated. On a healthy WSL it changes nothing.

A seventh job stood in that table until 2026-09-02: a nightly `git-merge-default.py`
against a reference checkout, so its trunk arrived daily instead of as one unreviewable
merge weeks later. It was the only scheduled job that touched a working tree a human was
going to open, and it went when the checkout did. `git-merge-default.py` itself stays,
for that merge asked for by hand rather than nightly:
`python scripts/git-merge-default.py --checkout <name>`.

**Every job in the table above is registered on one laptop, and that is the standing
weakness of this tier.** `Get-ScheduledTaskInfo` on 2026-09-02 reported `devkit-release`,
`devkit-upgrade-projects`, `devkit-docker-stop-idle`, `devkit-docker-prune` and
`devkit-global-tools` all with the *same* `LastRunTime` — 09:03:04, the moment the
machine came up — rather than the 02:00 through 04:30 their triggers name. That is the
catch-up firing five jobs in a herd because the lid was closed at each nominal hour. It
is why `<StartWhenAvailable>` is in `task_xml` at all, and it is not a substitute for a
host that is awake: a job whose work is pure GitHub API traffic (`devkit-release`,
`devkit-upgrade-projects`) has no reason to be pinned to a laptop, while the ones that
manage this machine's boxes, containers and global npm tree have no reason to leave it.

## Running a project action

The generic actions -- test, lint, the Docker verbs, the per-project ones -- are
`scripts/devkit_project.py`'s `ACTIONS`, run in a named checkout:

```bash
python scripts/devkit_project.py --project devkit lint
python scripts/devkit_project.py --list      # the registered projects
python scripts/devkit_project.py --check     # who implements which action
```

Each run is wrapped in `log-wrap.py`, so a failure leaves its artifact under that
checkout's `logs/`.

## Authoring changes

The harness repo is the source of truth. Edit here, open a PR, let CI test it, merge.
Projects then `--pull`. Only `--push` from the one project actively authoring a change.

## Creating a new project

`scripts/new-project.py` renders a whole project from `templates/` — the harness
seam, a Docker stack on registry-allocated ports, and a PR gate whose
drift check actually gates — instead of copying whichever existing repo was nearest.

```bash
# Dry run is the DEFAULT: prints every file and command, writes nothing.
python scripts/new-project.py sports_betting --preset data --description "..."

# Apply. --no-remote stops before the GitHub repo is created.
python scripts/new-project.py sports_betting --preset data --yes
```

| Preset | Features | Shaped like |
| --- | --- | --- |
| `bare` | none — harness + CI only | — |
| `service` | docker, app, postgres, alembic | — |
| `service-redis` | + redis | — |
| `data` | docker, postgres, archive seam | `ibkr_trader` |
| `fullstack` | + redis, frontend | `carameli` |
| `desktop` | desktop, updater — a C#/WPF app, Velopack installer, self-update | `skinamp` |
| `desktop-static` | desktop — the same app and installer, no updater | — |
| `desktop-web` | electron — a TypeScript Electron app, electron-builder installer, self-update | — |

Individual `--with-*` flags add to a preset; they never subtract. The desktop shapes
refuse every stack feature: an executable on someone else's PC has no compose stack.

**Which shape for an installable app:**

| Choose | When | Why |
| --- | --- | --- |
| `desktop-web` | the app's work is its UI | an agent drives the real app with Playwright and reads a screenshot of it |
| `desktop` | it needs the Win32, COM or registry surface | typed access to those, and a compiler that fails on warnings |
| `bare` | a tool you run yourself, in Python | no installer to build, so no frozen-build failures |

**The desktop shape** renders a .NET solution (`<Name>.slnx`, the app under
`src/<Name>/`, xUnit tests under `tests/<Name>.Tests/`), a PR-gate job that builds and
tests it on Windows, and `.github/workflows/release.yml`, which turns a `v*` tag into a
GitHub release carrying the installer. `MainWindowTests` is its UI check: it fails on a
broken `{Binding}`, launches the real executable, and writes `logs/ui/main-window.png`.
The recipe all three run is
`scripts/desktop.py` (`lint`, `test`, `release`). It is not templated: it reaches each
project through the gated tier, keyed on `[desktop] enabled` in `.devkit.toml`, so a fix
to how releases are built lands everywhere on the next `sync-devkit.py --pull`.

**The `desktop-web` shape** renders an Electron app under `frontend/` (React, electron-vite,
vitest), Playwright tests in `frontend/e2e/`, a Windows PR-gate job that drives the
packaged app and uploads its screenshot, and a `release.yml` that publishes the installer
through electron-builder. There is no driver to vendor: the recipe is `package.json`'s
scripts, and `.devkit.toml` turns the existing `[frontend]` tier on, which is what points
`run-tests.py` and `lint-all.py` at it.

Everything local and reversible happens before the two outward-facing steps
(creating the GitHub repo, pushing). A failure before that leaves a directory you
can delete.

The initial commit runs the new project's pre-commit gate, so the generator builds the
project's `.venv` with `uv sync` first. With neither `uv` nor `pre-commit` on `PATH` it
refuses before writing anything. A tool installed after a terminal opened is not on its
`PATH` until a new terminal is opened.

### Plugging a project in and out

Creating one is not the only way a project enters the workspace, and deleting the
folder is not how it leaves. The registry is `projects.toml`, and **every tool here
reads it** — `sweep.py`, `worktree.py`, `workspace-status.py`, the action dispatcher,
and the (unwired) worktree guard.

`scripts/plug-projects.py` is the whole operation. A plug or unplug is an **action on
that project**, not a picture of the registry: naming nothing changes nothing.

```bash
python scripts/plug-projects.py            # the list, then choose and apply
python scripts/plug-projects.py --list     # read-only; works from a box too
python scripts/plug-projects.py --plug apt-finder --unplug geo --yes
python scripts/plug-projects.py --plug social-scraper --yes   # registered elsewhere: clone it here
```

It inventories three sources and shows the union, so a project is visible whether or
not the workspace currently knows about it:

| Source | Read from |
| --- | --- |
| plugged | devkit's `projects.toml`, minus `NOT_PROJECTS` |
| on disk | directories in the projects root carrying a `.git` or a `.devkit.toml` |
| on GitHub | `gh repo list --no-archived` |

**The registry is global; the checkouts are per machine.** The registry is
committed, so a project plugged in on one PC is registered on every PC that pulls
devkit, and the other PCs hold no checkout of it until they choose to: the list shows
the project as *registered, not on this PC*, and plugging it clones it here and leaves
the registry alone. Two workstations holding two different subsets of the
registry is the ordinary state. To drop a project from one PC only, delete its
checkout.

Plugging an unplugged project clones its repo when only the repo exists, and creates
the repo when only the folder does — so the one flag is the whole action in both
directions. Unplugging a registered project that is on this PC retires it from the
registry, on every PC, and **touches nothing on disk**: it removes the entry and
leaves the folder exactly where it was, which is what makes the toggle safe to
experiment with. Before it unplugs, it names anything that would be stranded — a live
box on that project, uncommitted files, unpushed commits — and refuses without
`--force`.

The write goes to the committed registry, `projects.toml`, so the run refuses from
a task branch and from inside a box. Its edit goes onto a task branch in a worktree of
its own, with a ship intent, for the fix pass to ship (`hand_off_registry`). A clone onto this PC edits nothing there. Every run's failures
land in `logs/plug-projects.log`, overwritten per run and emptied by a clean one.

### Retiring a project, and restoring it

A registry edit is the registry and nothing else, so a project dropped from it keeps
its collector, its claimed scheduled tasks, its compose containers, and a GitHub repo
that Dependabot keeps opening PRs on. Naming the project on the command line does the
whole retirement on this machine, and its reverse:

```bash
python scripts/plug-projects.py --unplug geo   # unplug, stop, export, down, archive the repo
python scripts/plug-projects.py --plug geo     # unarchive, plug (clone), put it all back
```

`--unplug` edits the registry first, behind its refusals, so a live box or unpushed work
stops it before anything else has moved. Then `project_retire` runs `collectors.py
stop-here`, exports each task the project's `[schedule] tasks` claims to XML and deletes
it, runs `docker compose down` in the checkout, and archives the GitHub repo last. It
never passes `-v`, so volumes and images survive. The archive is what stops Dependabot:
an archived repo is read-only, and the fix pass already skips an unregistered project.
What it found running is recorded in devkit's `logs/retired-projects.json`, so `--plug`
puts back exactly that: the repo unarchived before the clone, the same services, the
tasks from their XML, and the collector as it was (`run-here`, or `release` for one that
was hands-off). The registry and the repo are global and everything else is per machine,
so on a second PC that ran the project, run `--unplug` there too; the registry and
archive steps are skipped as done. A retired project's archived repo is listed only while
its folder is on this PC, so after deleting the folder, `gh repo unarchive` it before
plugging it back. Failures land in `logs/plug-projects.log`.

### Host ports: `ports.toml`

Each checkout — a project or one of its worktrees — owns one integer **slot**, and
every published port is `conventional_base + slot`. Slot 0 gets the familiar
defaults (Postgres 5432, Vite 5173); every other checkout is a uniform offset.

This replaces prose in per-repo READMEs, which had already drifted: carameli's README
prescribes `DB_HOST_PORT=5433` for its `-b` worktree while the real `.env` uses
`5434`, and following the README to the letter would have collided with
`ibkr_trader`'s hardcoded `5433`. `validate()` rejects duplicate slots and
insufficiently-spaced service bases rather than letting either reach
`docker compose up`, where it surfaces only as "port is already allocated".

```bash
python scripts/devkit_ports.py                 # the whole registry
python scripts/devkit_ports.py carameli        # one checkout's *_HOST_PORT block
```

The generator **does not** edit `ports.toml` itself — it prints the lines to add.
devkit is a git repo with its own gate, and a tool that silently commits to its own
source of truth is how two sessions hand out one slot twice.

### The two test trees

| Tree | Vendored? | Must be project-agnostic? |
| --- | --- | --- |
| `scripts/hooks/tests/` | Yes — in the `MANIFEST` | **Yes.** It runs inside every consuming repo, against that repo's `.devkit.toml`. |
| `tests/` | No | No. Generator, port registry, renderer — devkit-only. |

That distinction was violated for a while and it mattered: the vendored tests pinned
carameli's literal credentials, paths, env prefix, and skill list, so **every
generated project failed 12 of them on its first CI run**, and no other repo could
have adopted the harness. They now derive those values from `CFG` and skip tiers a
project does not have. CI's `generated-project` job renders a project of each preset
and runs its suites, because devkit's own suite passes precisely when devkit's
manifest is the one being hard-coded against.

devkit's own `.devkit.toml` describes **devkit** — it held a copy of a consumer's for a
while, which was harmless as an example and not as configuration, since the vendored
scripts run here and one reading another project's shape acts on directories that are
not here. So the tiers devkit does not have are off in it, and the vendored suite skips them
locally; the `generated-project` job above is what exercises them.

### The local end-to-end tier: what no hosted runner can run

Some tests need *this workstation*: the checkouts beside devkit, a project's Docker
stack, a browser session, a credential. CI deselects them, a session never runs the
whole suite, and a box is not the static checkout -- so until this tier they ran only
when a person happened to run the suite on `main`. Now `devkit-local-e2e`
(`scripts/install-e2e-schedule.py`) runs what moved every half hour the PC has been idle for
ten minutes (an hour, for a tier that opens windows), and a red one reaches the fix pass as that project's red default branch.

| Piece | What it does |
| --- | --- |
| `scripts/e2e.py` in a project | **The contract.** Exit 0 green, anything else red; print each failure as pytest's `FAILED <id>` line. Every project owes one: a project whose `origin/<default>` has none is recorded red (`e2e_results.MISSING`), and its fixer is sent to write the tier. |
| `scripts/e2e-pass.py run --due` | Ends at once on a PC in use; else, for each project whose tip moved, fast-forwards each static checkout to `origin/<default>` (skipping, with the reason, one a person is working in), runs its `scripts/e2e.py`, writes `logs/e2e/<project>/result.json` and `output.log` in devkit. Exits 0 on a red result. |
| `scripts/e2e_results.py` | Turns a red result into a `fix_plan.LOCAL` failure, read by `fix_red.collect_red`. A result older than the tip is held until the next run re-tests it. A finished red starts a fix pass within two minutes (`scripts/fix_trigger.py`). |
| `scripts/e2e-pass.py status` | Each project's last result. |
| `scripts/e2e-pass.py health [<project>...]` | The runtime health check alone, now, idle or not: no deploy and no test tier, recorded as the scheduled run records it. |
| `scripts/health.py` in a project | **The runtime health contract**, optional: what the project's installed programs crashed on or logged as an error since this PC last installed them, one `FAILED <id>` line per cause. `scripts/runtime_health.py` runs it on every fire, after the deploy and before the idle wait, in a tree at origin's tip, and records it under `logs/health/<project>/`; a red one sends the project's fixer to write the test that should have failed. A Python program gets the whole contract from the vendored `scripts/hooks/runtime_errors.py`. `.claude/rules/local-e2e.md` has the contract. |
| `checks/<id>.toml` in a project | **An acceptance check**, written from the owner's request before its fix: the request, the commands that measure it on this machine, and a pass condition in numbers. `scripts/acceptance.py`, run inside the health check, measures it and starts no Claude session. Only numbers inside every bound close it, and the owner is sent them. A fail is a `health::check::<project>::<id>` red for the project's fixer, and a second fail once a fixer really ran is filed on the harness ledger instead, where a devkit session takes it (`scripts/fix_checks.py`); on a PC that sends no fixers the first is; the check is judged again once its file is edited, or its numbers pass at a daily look. A passed check is measured again on every fire. One that names in `case` the count of something only the owner's use brings about is `waiting`, not failed, until that has happened. `python scripts/acceptance.py list` shows each one; `reopen <project> <id>` has a reported one judged anew. |
| `scripts/robo_qa.py` | **Robo QA**, run after the health check on a PC whose `devkit.fixPass` is `dispatch`. When the PR Gate and every local tier with a result have passed a commit past the last one QA'd, it sends one session per project a day, never at devkit, and none for a batch of only tests, checks and prose. That session is given each merged PR's description, less tidy, release, adoption and Dependabot PRs. It uses the change for real on this machine, measuring on real content, and records `verdict <project> pass\|fail --why`. On a fail it writes the acceptance check, fixes, and leaves a ship intent. The fix goes back through every tier, and once a green commit holds it a fresh session QAs the batch again; a fix with no merged PR after a day is waited for no longer. A second failed round is reported on devkit's dashboard (the Robo QA tab) and to the owner's phone, and QA moves on. A promise that only shows over time (a scheduled run, logs from real use) is deferred rather than failed: the session writes and ships `checks/<id>.toml` and records `verdict <project> defer --check <id> --why`. The batch is QA'd through, so later merges carry on, and it passes once every check passes in `acceptance.py`. It fails, reported, when a check fails twice, never reaches the PC within two days, or the wait runs past three weeks. `list` shows where each project stands; `dismiss <project>` clears its reports. |
| `scripts/owner_presence.py` | **Whether somebody is using this PC now**: keyboard or mouse, a controller, a program keeping the display on (a film), or a full-screen program. Exit 0 is free, 1 in use, with each sign printed. `--wait-minutes N` waits for five free minutes. A session told it is free has the desktop (`scripts/desktop_lease.py`, a file under `logs/`): every other session, and the scheduled end-to-end run, reads it as in use until that session's `--done`, or half an hour after its last look. Every robo QA session is told to ask it before a step that shows a window, raises a notice or starts a game, and to defer what the owner's presence left unproven; an after-merge task's session is told the same, and queues the rest for later instead. |
| `scripts/detached.py start NAME -- <command>` | **A long command that outlives the session that ran it.** Claude Code stops a session's background task when the PC runs low on memory; this runs the command outside the session, its output and exit code under `logs/detached/NAME/`, and keeps the PC from idling to sleep until it ends. `wait NAME` blocks until it ends and exits with its code, and can be stopped and given again. Every after-merge task's session is told to use it (`detached.rule`). |
| `scripts/under-load.py -- <command>` | **A busy PC, without making this one busy.** Runs the command beside one burner per core, all at the lowest priority, so they contend with each other and give way to everything else. `--after SECONDS` starts the load partway in, `--workers N` burns fewer cores. The exit code is the command's. Every session the pass opens is told to use it instead of a burner of its own (`agent_tabs.load_rule`). |
| `scripts/change_audit.py` | **The trail of every change**, brought up to date on every fire after robo QA, for every registered project checked out on the PC. It records each PR: its description, and what CI, E2E, the full tests (the medium tier), Health, the deploy and robo QA each said of it. A verdict is never overwritten: a red that went green keeps the red and names the PR that turned it. Follow-ups are grouped under the change they followed. That covers a PR with a `Follows: #N` line, a revert, a reland, robo QA's fix, and a fixer whose merge turned that change's red green. Each PC keeps only the results it produced, and the dashboard's **Changes** tab joins every PC's (`change_fleet.py`). A flag, shown there under **Needs a look**, marks a revert never relanded, a PR closed without merging and not superseded, a stage red for a day, or a batch robo QA failed twice. `list` prints this PC's; `ack <project> <number> --why` marks a chain's flags as seen. Kept in `logs/changes/<project>.json` (`change_log.py`); links in `change_links.py`, verdicts in `change_verdicts.py`. |
| a checkout off its default branch | Skipped with the reason for a day, then the job fails naming it, which files it on the events ledger for the devkit session (`SKIP_CEILING` in `scripts/e2e-pass.py`). |
| a checkout whose `[python] version` has moved | Its `.venv` is rebuilt on the new Python before the run, and the old one is put back if that fails (`scripts/hooks/venv_pin.py`). While a program is running from the `.venv`, the run is skipped as above. |
| `devkit.localE2e` in `projects.toml` | **Which PC tests which project.** `hosts` takes `devkit.remoteControl`'s shape: one machine name, or `{"*": "pc-a", "carameli": "pc-b"}`. Every PC registers the job and tests only what this assigns it, so moving the job is editing this value. |

devkit's own `scripts/e2e.py` runs every test marked `local`; one that needs this
machine's checkouts reads them through `live_checkouts` in `tests/support.py`, which
fails rather than skips when it finds none. Under the scheduler a skip there is a
failure.

A project without the tier gets one from its fixer, sent the night the pass records it
missing; to write it yourself, add its `scripts/e2e.py`. A pytest marker of its own,
run the way devkit's is, is the usual shape. Then `python scripts/e2e-pass.py run --no-wait
<project>` from devkit shows what the night will see.

### The medium tier: the suite, on Windows, through the day

The PR gate is Linux, so once a merge no longer runs pre-commit on someone's machine,
nothing else checks a change on Windows. `devkit-medium-tier`
(`scripts/install-tier-schedule.py`) runs every project's own suite every 15 minutes,
whoever is at the keyboard. It blocks nothing, so it covers every project, whatever its
delivery flow. `scripts/CLAUDE.md` has the table of all four tiers.

**It tests only on a PC whose `devkit.fixPass` is `dispatch`.** A result stays on the PC
that made it, so a red anywhere else would reach no fixer. Every PC registers the job; on
any other PC a fire says why in one line of its log and exits 0, and no failure is filed.

| Piece | What it does |
| --- | --- |
| `scripts/run-tests.py` in a project | **The contract**, run with `--all` where the script has that flag, since bare it picks the tests for what changed, and at origin's tip that is none. Every project owes it: a project whose tip has no script and no override is recorded red (`e2e_results.MEDIUM.missing`), and its fixer is sent to write one. |
| `[delivery] medium_tier` in `.devkit.toml` | **The override**: a command to run instead, read at the commit under test. `python` in it means the tree's own `.venv`. It runs without a shell. |
| `scripts/tier_command.py` | **Where the tier does not run.** A tree never gets a project's real `.env`, so a project with `[db] enabled = true`, or whose runner drives the Docker stack, is recorded as not applicable, never as red, unless it sets `medium_tier`. |
| `scripts/tier-pass.py run` | For each project origin has moved past the last commit this tier judged, longest-waiting first and one at a time: cuts a tree at the tip, provisions it, runs the tests, destroys the tree, and writes `logs/medium-tier/<project>/result.json` and `output.log` in devkit. A red at a tip that has not moved gets one more run an hour later. Exits 0 on a red result. `run <project>` by hand runs that project whatever the schedule would decide. |
| `scripts/tier_state.py` | What a project with no verdict is waiting for, in `state.json` beside its result. A run that could not start is retried on a backoff doubling from an hour to a day and filed once, only after a day, and never when it is the project's own broken lock. A run that would not fit in free memory is counted in the pass's record, and a day of those is said there and in `status`; no session can fix that, so it is not a finding. |
| `scripts/disposable_tree.py` | The tree: detached at one commit under the checkout's `.claude/worktrees/`, so a path dependency resolves as it does for a session, and swept if a crash left it, from disk as well as from git's list. The static checkout is never touched. |
| `scripts/e2e_results.py` | `MEDIUM` reads the same way as the night's tier: a red is a `fix_plan.LOCAL` failure from `fix_red.collect_red`, and its fixer is told to bisect from the last green commit, since a run spans every merge since then. A result older than the tip is held for the next fire, unless it came back and no fixer was ever sent at it, and one fixer goes per project at a time. |
| `scripts/tier-pass.py status` | Each project's last result, and anything it is waiting for. |

A run is bounded by `--timeout-minutes` and the pass by `--pass-minutes`. A pass in progress
holds the machine, and a fire that lands during it is dropped, which loses nothing. Where
several PCs dispatch, each runs the job; once the `job_claims` module is there, a run is claimed as
`tier-<project>-<sha12>` so one PC takes it, and the result, and so the fixer, is that PC's.

`python scripts/tier-pass.py run <project>` from devkit runs it by hand, against the tip on
origin, whether or not the tree you are in has that commit.

### The repo contract

`scripts/hooks/tests/test_repo_contract.py` (vendored) closes the gap the drift check
cannot see. `sync-devkit.py --check` guarantees the `MANIFEST` files are *identical*
everywhere; it says nothing about the files they depend on. `stop.py` dispatches to
project-owned sibling scripts, and at runtime a missing one
is a skip — deliberately, since a local tooling gap must never block the agent. That
is also why it is invisible: a project whose `lint-all.py` was never rendered has a
Stop gate that reports green having run nothing. The same shape shipped here once
already — `_REQ_RE` did not match `uv.lock`, so the lock-marker tier was inert in
every uv-native project and nothing looked broken.

The split is the point: **the runtime degrades quietly, CI is where that gets
noticed.** The contract asserts only what a repo's own config decides —

- the scripts a reachable tier needs exist (`lint-all.py` always);
- `[paths]` and `[frontend]` name directories that are actually there, since every
  tier selects by `startswith` and a stale prefix matches nothing, silently;
- the manifest has no unknown keys — `from_dict` is all `raw.get(name, default)`, so
  `db_servce` reads as "unset", and the tier quietly falls back to a default that
  does not match the compose file.

The script-and-path checks are gated on the repo wiring `stop.py` as a Stop hook. No
agent hook is wired anywhere now, so those skip in every repo; the manifest-spelling
checks are ungated and still run. Tiers whose script is project-owned (`check-lock-markers.py`, whose sentinels name that project's own
lockfiles) stay optional and skip explicitly.

### The shared instruction tier

The same argument applies to prose. `.claude/rules/engineering.md`,
`.claude/rules/authoring.md`, and `.claude/ship-intent.md` are in the `MANIFEST` and
vendored byte-identical. `/ship` is Claude Code's built-in, and no skill here takes its
name (`tests/test_builtin_ship.py`); `.claude/ship-intent.md` is how a session nobody can
type `/ship` for finishes. The one shared skill is `/go-nuts <goal>`, for an unattended
run: it decides instead of asking, logs each judgement call to `logs/overnight.md` so it
can be reversed, and finishes with an intent. Only a user can invoke it; the model never
starts one on its own.

Generic audits, compatibility smoke commands, stateful refactor sweeps, and model-to-model
handoff prompts do not belong in every project. Mechanical constraints such as the
500-line instruction ceiling and local script reachability are enforced by
`test_repo_contract.py`; contextual review remains the coding agent's normal job.

**A project's `CLAUDE.md` cites these files; it does not restate them.** A restatement
is a fork — it reads as authoritative, it is not in the `MANIFEST`, and so it is the one
copy nothing drift-checks. `test_repo_contract.py` fails on a `CLAUDE.md` that reproduces
a vendored clause, matching on the distinctive middle of each rather than the whole
sentence, since a verbatim-only check passes the moment someone paraphrases — which is
how the drift happened the first time.

Only genuinely portable prose belongs here. A rule naming one project's services, paths,
or default branch is that project's own; vendoring it repeats the mistake that made every
generated project fail 12 tests on its first CI run. Carameli's security, skin, VoIP, and
webhook rules stay where they are.

> **Adopting this in an existing project takes two `--pull` runs.** The tool iterates the
> `MANIFEST` it was imported with, so the first pull installs the new `sync-devkit.py`
> and the second copies new entries and removes reviewed retired paths. The list itself
> is `scripts/devkit_manifest.py`; a second pull that finds it missing reads it from
> `--src` / `$DEVKIT_DIR`, and refuses to run without one rather than on an empty list. Retirement never
> deletes project-owned siblings such as `state.json` or `known-fixes.md`.

Each pull also writes `DEVKIT_FILES.json`, a path-to-hash receipt for the files it
managed. Later pulls remove paths dropped from the manifest only when their bytes still
match that receipt; a locally edited retired file is preserved and reported. The explicit
retirement list exists only to migrate consumers created before receipts were introduced.

### Codex skills and hooks are generated, never hand-edited

Codex reads `CLAUDE.md` through its project-document fallback, so project instructions
need no duplicate. Configure that once in `~/.codex/config.toml` (or in a trusted
project's `.codex/config.toml`):

```toml
project_doc_fallback_filenames = ["CLAUDE.md"]
```

Repository skills still live at `.agents/skills/`, while Codex hooks live at
`.codex/hooks.json`. Because Codex does not discover `.claude/rules/`, the global
`~/.codex/AGENTS.md` carries one generic bridge: inspect rule frontmatter and read the
unscoped rules plus rules whose `paths` match the files being edited. The repository's
`CLAUDE.md` remains the rule index; copying rule bodies into `AGENTS.md` would create a
second instruction tree that can drift.

**Both of those files are machine-local, so nothing in this repository can assert
them** — and on 2026-09-18 a session found `~/.codex/AGENTS.md` holding the no-hooks
policy and no bridge at all, with this paragraph still claiming otherwise and nothing
anywhere red. `scripts/codex_context.py` is the check that would have said so:
`workspace-status.py` reports a missing fallback setting or a lost bridge beside the
other workstation prerequisites, and stays silent on a machine with no `CODEX_HOME`.
`scripts/install-codex-context.py` writes whichever is missing, never an operator's own
value, and `installers.py` runs it on every maintenance pass.

`sync-codex-context.py` mirrors only `.claude/skills/` to `.agents/skills/` and invokes
`sync-codex-hooks.py` to regenerate `.codex/hooks.json` from the `settings.json` hooks
block when a repository has opted into `.codex/`. Both scripts are in the `MANIFEST`,
and `new-project.py` runs the compatibility sync at creation. No agent hook is wired, so
that block is absent and the generated file is `{"hooks": {}}`; the converter and adapter
below are kept, tested, and inert.

The shared `Agent: Sync Codex Context` task snapshots a clean home branch before it runs.
When the sync changes committed artifacts, the dispatcher moves those outputs to a
`codex-context-sync` task branch and opens a PR labelled `autofix` and `automerge`.
The first label distinguishes generated maintenance from authored task work; the second
lets the shared auto-merge workflow land it after `PR Gate` passes. The same handoff is
used for lint autofixes, but lint keeps its existing unlabelled review policy; only the
Codex mirror opts into auto-merge here. Pre-existing changes, task branches, and failed
generator runs are left untouched and reported instead of being mixed into a mechanical
PR.

The conversion is semantic, not a byte-for-byte copy. Generated Codex hooks carry
`commandWindows` overrides, while a too-short authored SessionStart timeout is raised
to 60 seconds. Explicit `commandWindows` values remain authoritative. Claude's Bash
output-cap handler is deliberately omitted because Codex already bounds shell-tool
output before returning it to the model.

`.codex/hooks.json` is generated and **committed**, so it can fall behind the generator
that writes it. `sync-devkit.py --pull` regenerates it after adopting upstream, and
`--check` reports a stale one as `STALE` — as does the vendored
`test_the_committed_codex_artifact_matches_the_generator`, which needs no `$DEVKIT_DIR`.
`sync-codex-hooks.py --check` is the same comparison on its own.

The generated commands run through `scripts/hooks/codex-hook-adapter.py`; Codex's
cross-platform SessionStart path uses `scripts/hooks/codex-session-start.py`. Both
runtime files and their unit tests are vendored with the converter. The generic repo
contract parses an opted-in `.codex/hooks.json` and fails when any git-root handler
path is absent, so successful conversion cannot mask an incomplete pull.

Carameli's `test_codex_hooks_contract.py` stays in carameli: it pins that repo's exact
hook topology and every semantic drop, which is the coupling this whole tier exists to
avoid.

`tests/test_codex_hooks_live.py` contains the paid, explicit release smokes. They create
isolated repositories with project-local `.codex/hooks.json` and launch the real Codex
CLI. One proves discovery plus a real `PreToolUse` denial; the other supplies Claude's
capped-Bash handler beside a recorder and proves one ordinary shell command executes
once without a denial, wrapper retry, or repeated call. Normal test runs exclude the
`paid` marker; opt in deliberately with
`python -m pytest tests/test_codex_hooks_live.py -m "codex_live and paid" -s`. The smokes
default to `gpt-5.6-luna` with low reasoning, no reasoning summary, and low verbosity;
`CODEX_LIVE_HOOK_MODEL` and `CODEX_LIVE_HOOK_REASONING_EFFORT` override those defaults.
Those settings are written only to the smoke's throwaway `CODEX_HOME`; human sessions
continue to take their model and reasoning effort from `~/.codex/config.toml`.
Keep these tests manual, nightly, or release-only. The converter and adapter tests are the
zero-model-cost gate for every hook change.

`tests/test_claude_hooks_live.py` is the Claude-side counterpart. It loads the real
vendored engineering rule and capped-Bash hook in an isolated project, exposes only the
Bash tool, and proves Claude runs an **unlisted** command bare on its first and only
shell call — no `invoke-capped.py` wrapper, and no denial or retry — which is the reflex
the rule's "do not wrap commands it did not name" paragraph exists to prevent. It is
also paid and opt-in:
`python -m pytest tests/test_claude_hooks_live.py -m "claude_live and paid" -s`.
`CLAUDE_LIVE_HOOK_MODEL`, `CLAUDE_LIVE_HOOK_EFFORT`, and
`CLAUDE_LIVE_HOOK_BUDGET_USD` override its defaults.

Those defaults, and the Codex suite's, live in `tests/live_cost.py` — one table, pinning
each CLI to its cheapest model and lowest effort. It is a module rather than three
`os.environ.get` calls per suite so that two things become possible:
`tests/test_live_cost.py` can assert the defaults are still the cheapest tier (raising
one has to be an edit to a reviewed allow-list, not a word changed in passing), and the
runner below can print the price before it spends. A test also fails if either suite goes
back to spelling a model name itself.

Because it is paid it is deselected by default, so nothing turned red when the Bash gate
was inverted underneath it and its expectation became the opposite of shipped policy.
`tests/test_live_smoke_matches_the_gate.py` is the free half added for that: it asks
`enforce-capped-bash.decide` about the exact command the smoke prompts for and fails if
the two ever disagree again, at no cost, in every PR gate.

Both run through `scripts/hook-tests-live.py` (the `test-hooks-live` action); it prints what it is about to spend before launching
anything, and writes failures to
`logs/hook-test-live-failures.log`. It exists because the raw `pytest` invocations above
have two ways to cost nothing and prove nothing while exiting 0 — the CLI is not on
`PATH`, so the suite skips, or the `-m` selector is dropped, so `addopts`' `-m "not
paid"` deselects everything. The runner reads the count of tests that actually ran and
fails when it is zero. It also **exports** the resolved cost into the environment pytest
inherits, which is what makes the preflight a promise rather than a guess: with the
model named on the command line and in the environment, no settings file, profile or
stray shell export can put a pricier one in front of the CLI. `--model` and `--effort`
override for one run; `--model` is refused for `both`, because one name cannot be valid
for two CLIs. The action is scoped to devkit alone: these suites live in `tests/`, which
is never vendored, so no consuming project has the file.

For a local diagnostic, run `codex doctor --summary` first; it checks installation,
configuration, authentication, and connectivity, but not whether a hook changed
behavior. Then use the two durable behavior checks:

```bash
python -m pytest scripts/hooks/tests/test_sync_codex_hooks.py \
  scripts/hooks/tests/test_codex_hook_adapter.py -q
python -m pytest tests/test_codex_hooks_live.py -m "codex_live and paid" -s
```

The live test uses a temporary `CODEX_HOME` with authentication but no user hooks, and
trusts only its temporary project. That isolation is load-bearing: a workstation hook
can otherwise block the sentinel and make the project hook look healthy when it never
ran. The test uses `--dangerously-bypass-hook-trust` only inside that vetted temporary
repository; normal sessions review changed hook hashes with `/hooks`.

Instruction discovery has a free, model-less check. `codex debug prompt-input
"instruction probe"` prints the exact model-visible input; search it for the global
rule bridge and the repository's `CLAUDE.md` heading. This catches a missing fallback
setting without spending a model call.

### The shell output cap

The bound on every Claude Code Bash call is `BASH_MAX_OUTPUT_LENGTH` in
`.claude/settings.json`, which truncates output that already exists. No hook gates the
call itself. `enforce-capped-bash.py` — a blocklist of commands whose output grows with
the repository — is still vendored with `invoke-capped.py`, the wrapper it names in its
block message, but it is not wired, so nothing runs it.

The gate used to require every Bash call to *prove* it was bounded. Its docstring records
why that ended, with the measurement: 46% of every block it ever issued was its own false
positive rather than a command anyone needed to rewrite.

Codex's shell tool already bounds captured output, so the hook converter drops this
handler should it ever be wired.

`invoke-capped.py` is still usable by hand. Its cap size is `[bash] max_bytes` /
`head_bytes` in `.devkit.toml`. The wrapper uses the platform shell and preserves the exit code, while `| head -c N` keeps
POSIX syntax but masks the exit code behind `head`'s.

## Scope note

The current `MANIFEST` is the reviewed, coupling-free core, including the branch
lifecycle and the ship intent. Default branches are resolved from `origin/HEAD` with `main`/
`master` fallbacks; no vendored workflow hard-codes one repository's base branch.
