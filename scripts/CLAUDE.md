# scripts/

What a change to a script here has to preserve. The root [`CLAUDE.md`](../CLAUDE.md)
carries the repo-wide decisions;
[`.claude/rules/engineering.md`](../.claude/rules/engineering.md) carries the script
conventions every project shares.

## The two channels

| | Vendored tier | Pre-commit channel |
| --- | --- | --- |
| Delivered by | `sync-devkit.py --pull` copies files in | pre-commit clones devkit at a pinned `rev` |
| Lives in | `scripts/hooks/`, listed in `MANIFEST` | `scripts/precommit/`, listed in `.pre-commit-hooks.yaml` |
| Versioned by | `DEVKIT_VERSION` + a CI drift job | the `rev` in the consumer's config |
| Use it when | the code must run with no network and no install | the check runs in a project's CI `pre-commit` job and a pinned version is better than a copy |

Pre-commit specifics: **`language: script`, stdlib only, executable bit set** — there is
nothing to install from a virtual project, so pre-commit execs the file directly. The
hooks run with the *consumer's* repo as the cwd while the scripts live in pre-commit's
clone, so resolve devkit files through `Path(__file__)` and read layout from
`.devkit.toml`, never from the cwd. devkit wires its own as `repo: local` rather than by
rev, or a hook fix could never be validated by the hook it fixes. A new hook needs an id
in both `.pre-commit-hooks.yaml` and `.pre-commit-config.yaml`; a test asserts the sets
match, with `devkit-drift` and `devkit-push-gate` as the documented exceptions.

**Nothing gates a commit or a push** (2026-11-26). `scripts/git_policy/` keeps the branch
policy alone and runs no pre-commit stage, in any repository on the machine; the hooks run
in CI's `pre-commit` job (`--all-files`, on the default branch), and the tidy job
(`tidy-main.py`) applies the fixers to what merged. `devkit-push-gate` stays published
only because projects generated while it was wired name it, and pre-commit refuses a
config naming an id its rev lacks; it is push-stage only, so no CI run reaches it.

**The merge is what waits, for CI on the PR**, wherever `[delivery] guarded` holds `"*"`
(2026-12-30), which each adoption writes (`template_refresh.adopt_checks`). Two things keep
that from costing sessions: a change is formatted before its push (`land.format_change`,
`ship_intent.commit_intent`), and a red PR is left to the session that opened it for
`gate_evidence.SETTLES_AFTER`. Keep a revert out of the wait (`delivery.checks_branch`,
`merge-dependabot-prs.globs_for`): each commit of a red range is reverted on its own
branch, whose gate stays red until the others land.

**A PR that merges with no gate runs no CI.** Each job of a PR gate carries
`sync-devkit.PR_GATE_RUNS_IF`: true off `pull_request`, and on it only for the PRs that
wait for a gate before they merge. A consumer's gate is a template, so `--pull` writes the
condition onto each job with no `if:` of its own (`gate_pr_runs`); a job that has one keeps
it and runs on every PR. The condition cannot read `[delivery] guarded`, so the queue
labels an unlabelled money PR `automerge` and dispatches its gate (`request_gate`), which
`gate_passed` accepts on the PR's own branch. A run whose jobs all skip concludes
`skipped`, and no merge reads that as a pass.

## Vendoring rules

- `MANIFEST` in `scripts/devkit_manifest.py` (re-exported by `sync-devkit.py`) is the
  shared set, and every entry ships with its test. Vendored files are compared
  **byte-for-byte**, so formatting counts — CI runs `ruff format --check .` because an unformatted MANIFEST file gets reformatted downstream
  on first edit, and the consumer's `--check` then reports drift it did not cause.
- **Never vendored**, because each project's copy differs: `.devkit.toml`,
  `.claude/settings.json`, `scripts/lint-all.py`, `scripts/run-tests.py`. They live in
  `templates/`.
- **Never hard-code project specifics in a hook script.** A new behaviour gets a manifest
  field and a neutral default in `harness_config.py`, not an `if project ==` branch.
- **`templates/` is a one-shot copy.** `--pull` never looks at a template again, so every
  fix made here after a project was generated stays here. The one exception is a copy the
  project never edited: `template_refresh.py`, run in every adoption box, replaces one
  byte-identical to an earlier version of a template it lists, a rendered line it names
  (`RENDERED_LINES`) aside, and deletes one of a template devkit retired (`RETIRED`)
  unless the project's own code still imports or names it. A lint
  allowance or switched-off code `ruff.toml.tmpl` gained is added there too (`ruff_allowances.py`), and so is
  the ignoring of every copy of `.env` (`env_ignores.py`).
  A project's own edits keep a copy out of reach, so when a file stops having a
  per-project value, move it into `MANIFEST` rather than leaving it rendered.
- **A file that only one tier can use goes in `GATED_MANIFEST`, not in `templates/`.**
  `MANIFEST` is unconditional -- every consumer holds every path -- which is right for
  the harness and wrong for `frontend/src/worktreePort.ts`, which is nonsense in devkit
  itself and in every stackless repo. The gated tier is keyed on a `.devkit.toml` section
  (`[frontend] enabled`, `[desktop] enabled`) and resolved per consumer at that gate's
  prefix -- the frontend's `src`, the repo root for the desktop's -- so it is
  drift-checked and `--pull`ed like everything else and simply absent where the tier is
  off. The gate reads the *consumer's* `harness_config.py` by path, so it answers "off"
  on the bootstrap pull that has not delivered that file yet; the second pull delivers
  what the gate selects. Spell the literal with string keys -- `structure_check` reads
  it off the source with `ast.literal_eval` in every consumer. **A new gate is three
  edits that must agree:** its entry here, its prefix in `sync-devkit.gate_prefixes` and
  `DEFAULT_GATE_PREFIX`, and its arm in `structure_check._gate_prefixes`.
- **Vendoring a generator does not vendor its output.** `.codex/hooks.json` is written by
  `sync-codex-hooks.py` from the project's own `.claude/settings.json`, so the script is
  in `MANIFEST` and the file it produces cannot be. No agent hook is wired, so today that
  output is `{"hooks": {}}` — but it is still generated and still checked. **Anything generated from a vendored
  script needs a check that regenerates it and compares**, running in the consumer's own
  gate where no `$DEVKIT_DIR` exists — `sync_devkit.codex_hooks_stale` is that check.
  Regenerating on `--pull` is not enough alone: a project only pulls when asked to.
  The `.agents/skills/` mirror is the same shape: `--pull` re-mirrors it
  (`remirror_codex_skills`), so does `ship.py --fix` before every gated commit the pass
  makes (`mirror_codex_skills`), and the vendored `test_sync_codex_context.py` is its check.
  A direct-flow commit runs no `ship.py --fix`, so there it stays stale until `ship.py
  --tidy` runs after the merge.

## `templates/` is content, not source

`.tmpl` files are not valid Python until rendered, and the plain `.py` files under
`templates/` are linted by the `ruff.toml` that ships *alongside* them into each generated
project — which carries `scripts/**` allowances devkit's own config does not apply at
those paths. So `templates/` is excluded from ruff (`force-exclude = true`, so the
exclusion holds for the explicitly-named paths that `lint-all.py --changed` and
pre-commit pass), from mypy, and from `lint-all.py`'s `--changed` scope.

## Loading a module by path

**Register the module in `sys.modules` before calling `exec_module`.** `@dataclass`
resolves its string annotations by looking the defining module up by name, so exec-first
dies inside `dataclasses` with `AttributeError: 'NoneType' object has no attribute
'__dict__'` — a traceback that points at CPython internals and not at your loader.
`harness_config.py` is nothing but frozen dataclasses, so anything that loads it by path
hits this immediately. Use `scripts/precommit/_loader.py`'s `load_by_path` rather than
writing a fourth one.

## A path a vendored script hard-codes is a promise

`stop.py` (vendored, though no agent hook runs it today) resolves its dispatch targets
by path, spawns them with both streams on `DEVNULL`, and never reads the exit code, so a
target that is not there is the quietest failure it has — the step simply does not
happen, with nothing red anywhere. Either the file is in the `MANIFEST`, or the dispatcher treats
its absence as a documented skip; `tests/test_dispatch_coherence.py` enforces the choice
and requires a written reason for each exception.

## Ephemeral boxes

One static checkout per repo, for a human browsing the stack, plus as many ephemeral boxes
under `<projects-root>/.worktrees/` as there are agent tasks in flight. `README.md` covers the
commands; [`worktree-guard.md`](worktree-guard.md) covers what the guard judges, what it
declines, and what `agent-box.py` couples to when `harness-switch.py` has stood the tier
down.

**That directory name is `worktree_tiers.BOXES_DIR_NAME` and belongs nowhere else.**
`scripts/hooks/worktree_tiers.py` holds every worktree root on the
machine — the box tier beside the two an agent CLI cuts — because the modules that need
it are vendored hooks in checkouts that have no `worktree.py` and no `sweep.py`. Six of
them had spelled it privately, each with a comment saying why its copy had to exist;
`tests/test_worktree_tiers_single_source.py` is what stops a seventh. The box tier stays
out of `TIERS` and in `ALL_TIERS`: it anchors on the projects root, not a checkout, and it is
the one tier with a lease and a reaper, so `git worktree remove` on it leaks both.

The static tier's problem is that a checkout **outlives its task** — `needs-branch`,
`spent-branch`, `home_ref` and the rest of `sweep.py`'s workload are every one of them a
state a checkout can only reach by surviving the work done in it. A box cut fresh off
`origin/<default>` and destroyed at the end reaches none of them. What a change to
`worktree.py` must preserve, each having been violated once already:

- **`HOLD` is tested before anything that destroys.** `reconcile` reaps a merged PR's box
  and, under disk pressure, one whose PR is merely *open*. Work that exists only in a box
  has to survive a merged PR, disk pressure and any age; the ordering is the whole safety
  property, and four tests fail if it moves.
- **A `HOLD` with nobody in the box is stranded, not holding work.** `stranded` is the
  predicate; the remedy is the `/triage-boxes` skill and `rescue <box> --ship`, which
  rewrites the lease to a fresh branch — which is why nothing may `git checkout -b` in a
  box by hand.
- **"Has the work left the box" is not a question the verdict can answer alone.** A squash
  rewrites the shas `--cherry-pick` compares by, so `reapable` also consults the merged PR
  (`MERGE_CAN_BE_STALE_ABOUT`), the box's `HEAD^{tree}` against recent
  `origin/<default>` commits (`head_tree_landed`), and the merged PR's `headRefOid`. Every
  unknown reads as *not landed*, and all of it is refused while the box is dirty: a landed
  tree says where the committed work is and nothing about the edits on top of it.
- **Every reaper destroys a box through `apply_reap`, which holds that box's
  `reap_lock`.** Reapers run concurrently (`reconcile`, `reap`, an adoption's cleanup), and
  one reading a box another is tearing down sees a half-removed tree; `reconcile` waits on
  the lock and reads a box gone by then as reaped (`unless_reaped_elsewhere`, 3f2e8171).
- **Only a reaper passes `-v` to `compose down`,** scoped with `-p` to the tree's own
  project so it cannot widen to the source project: `reap` for a box, and
  `session_trees.py` for a merged `.claude/worktrees` tree, which refuses a name equal to
  the checkout's. `docker-maint.py` must never do it — its target is a static checkout
  whose volumes hold a dev database costing hours to re-ingest.
- **The teardown has a host half.** A vite server's mapped `.node` binding makes Windows
  refuse the delete, leaving a **husk** — a directory with no `.git` — that no later pass
  can clear. `box_teardown.py` evicts a process whose **executable or a loaded module**
  lives under the box, never one whose command line merely names it: an agent's own shell
  names it too, and killing the session that asked for the reap is worse than the husk.
  A session *standing in* the box maps nothing there, so `reconcile` asks `claude agents`
  (`box_teardown.vacate`): an idle background one is stopped, any other is a `WAIT`.
- **A box is never registered in `projects.toml`.** That would put it in `sweep.py`'s
  scope and give its lifecycle two owners; `workspace-status.py` reports boxes instead.
- **`worktree-guard.py` is the one caller that skips provisioning.** It was built as a
  PreToolUse hook (unwired now, like every agent hook), where minutes read as a hang — so
  it passes `provision=False` and puts the command in its message instead. The ladder
  detects the dependency model but cannot detect the interpreter, so
  `[python] version` in `.devkit.toml` is the seam; `uv venv --python` fetches a version
  the machine lacks, which `python -m venv` cannot.

## A scheduled task is registered from XML, never from `schtasks` flags

Every unattended job goes through `scripts/devkit_schtasks.py`, which builds a task
document and registers it with `/XML`. **The three settings that decide whether a
scheduled job on a laptop runs at all have no `schtasks.exe` flags**, so a task created
with them silently skips every fire on battery, dies when you unplug, and never catches up
a fire it slept through. None of that reports anything: a job that does not run writes no
log. Four things a change must keep:

- **`<Settings>` is a schema sequence, not a set.** Reordering it is rejected at
  registration time, on the installing machine, where no unit test can reach it.
- **A repetition carries no `<Duration>`.** Absent means indefinitely; a plausible-looking
  `P1D` turns the job off after a day.
- **The interpreter is part of "which checkout".** Use `interpreter(root)`, not
  `sys.executable` — a box's `.venv` is deleted when its PR merges, so an installer run
  from a box would register the exact failure it was the escape from.
- **No trigger only an administrator may register.** The scheduled `--yes` runs
  unelevated, and the scheduler refuses it a `BootTrigger` or a `LogonTrigger` naming no
  user; `devkit_schtasks.secured` names the user, and
  `tests/test_installer_contract.py` fails a document that would need elevation.

**One job is the exception to that rule and to "scheduled jobs run unelevated", and there
can only be one.** `devkit-elevated` (`install-elevated-worker.py`) is
`support.ELEVATED_EXEMPTION`, reason beside it: ending a stuck `WSLService` is refused to
every unelevated token, and a dispatcher running tasks as admin would run merged code as
admin. A second elevated job is a design change, not a second entry; the contract test
holds `HighestAvailable` to that one file. What a change there must keep, because each
looks like the house pattern and is a privilege escalation here:

- **The residual risk, which cannot be closed.** The installer and the interpreter it
  copies are read from places the user can write, the checkout and on a typical PC an
  `AppData` Python, so the install assumes a clean machine at that moment. What runs
  afterwards is a copy in `C:\ProgramData\devkit\elevated\`, so a merged change cannot
  reach it. Upgrading is an administrator re-running `--yes` by choice.
- **Nothing installs it on a schedule.** `--check` reports a missing or outdated worker;
  `fix_elevated.py` files a finding only for a real request waiting on a PC with no
  worker or a run failed on an outdated one, never for an upgrade alone: a working
  installed worker keeps working. That finding is a fixer's, which runs the installer
  over SSH, an administrator's login on every PC. It stays
  out of `installers.py` (`HELD_OUT`), which runs unelevated.
- **Not `register`, `secured` or `logged`.** `register` hands an elevated `schtasks` a file
  in the user's temp folder; `secured` grants the user full access to the task, which lets
  them rewrite its action; `logged` would run `log-wrap.py` from the checkout as admin.
  Its document is written into the locked folder and carries a read-only descriptor, read
  back after registering and by `elevated_request.state` every pass. It is
  `OFF_THE_LEDGER`, its artifact is the one outside `logs/`, and a failed or refused run
  reaches the pass through `elevated_request.results`.
- **`ROOT` is never `mkdir` then ACL.** `make_protected` creates it with its descriptor
  in one call, and `tree_problems` reads back the owner and ACL of everything beneath
  before anything there runs, on a reinstall too, refusing rather than reusing.
- **The name of an empty file is the whole interface** (`elevated_worker.py`): no content
  read, no argument, nothing from the environment, which here is the user's. It is
  Windows-only, and elsewhere each part says so and exits 0. A verb that needs data
  fetches it itself from a source no unelevated process here controls: `fleet-authorize`
  reads peers' keys from devkit's origin by a literal URL and admits one only where
  Tailscale agrees, so its trust is push access to devkit plus a place on the tailnet.

Every installer declares `TASK_NAME` and `ARTIFACT`, because `pythonw.exe` sends stdout
nowhere and a job leaves exactly what it writes itself;
[`tests/test_scheduled_jobs.py`](../tests/test_scheduled_jobs.py) fails one that skips
either. **And every job's arguments go through `devkit_schtasks.logged`**, which runs
them under `log-wrap.py --always` -- a runner that writes its own artifact included,
because that artifact is overwritten by the next run and the wrapper's ledger event is
not. Its label must not slug to the runner's own artifact. The exemptions -- the
resident dashboard gateway and alert listener, the fix pass, whose runner files its own, and the elevated worker -- are
`OFF_THE_LEDGER` in `tests/test_installer_contract.py`, each with its reason.

**An installer is driven, not remembered.** `scripts/installers.py` runs every
`scripts/install-*.py`'s `--check` on a schedule, bar `HELD_OUT`, and `--yes` on each that
needs it, so an installer is only as good as its answer to `--check`: exit 0 current, 1 needs
(re)installing, 2 left alone. Answer it through `devkit_schtasks.run_check`, handing it
the same document `--yes` registers, never a private parse of `schtasks` output — six
installers each carried one, all six compared only the script path, and none could see
a stood-down job re-enabled by hand or a gained flag. Declare `GROUP` (`delivery` or
`maintenance`) and pass `enabled=TASK_NAME not in harness_state.stood_down()` to
`task_xml`, so `harness-switch.py --off --job` lands the job disabled rather than
skipped, and place the job on one of `machine_jobs.py`'s two lists, which say what a PC
kept for coding runs. [`tests/test_installer_contract.py`](../tests/test_installer_contract.py)
holds every installer to all of it, found by name rather than listed. [`windowless-jobs.md`](windowless-jobs.md) covers keeping a job
window-less — `CREATE_NO_WINDOW` on every spawn in the job's reachable set, paired with a
**console** `python.exe` as the inner interpreter — and its rules are enforced by that
same test.

## A red end-to-end run is a result, not a failed job

`devkit-local-e2e` exits 0 when a project's `scripts/e2e.py` is red. That is
deliberate: the job's exit code goes to `log-wrap.py`, which files every failure on the
events ledger, and every ledger row goes to the one devkit session ahead of all project
fixers. A project's red e2e run belongs to that project's fixer. So the verdict travels
as `logs/e2e/<project>/result.json`, and `e2e_results.collect` hands it to the fix pass
as a `fix_plan.LOCAL` failure. Keep the job's non-zero exit for the pass itself breaking.
`e2e_results.py` carries the rest, including why a run older than the tip is held
rather than sent.

## A change to who gets sent is tried in the simulated week

`tests/test_simulated_week.py` runs the real fix pass, daily limit, claims, ledgers and
outcome watch on two PCs with a stand-in for Claude. Each part had its own green tests while,
together, they sent nobody for two days (2026-12-27). So a change to any of them that can
hold, count or hand over a send adds its case there. `outcome_watch.py` is the same question
asked of the real PCs: keep it out of the fix pass, and keep its counts off the logs it checks.

## The test tiers

CI is Linux, so a check that must also hold on Windows needs a job on a PC. Each tier
runs after the last, and none stands between a change and `main`.

| Tier | Runs | Where | When | Job |
| --- | --- | --- | --- | --- |
| fast | the `PR Gate` workflow | CI | every commit of the default branch, and a PR that waits for a gate | `.github/workflows/pr-gate.yml` |
| medium | each project's `scripts/run-tests.py`, whole suite | a PC whose `devkit.fixPass` is `dispatch`, one project at a time | every 15 minutes, whatever the person is doing; never takes focus | `devkit-medium-tier` |
| end-to-end, CI half | each project's `scripts/e2e.py --ci` | CI | each default-branch commit, the newest of a burst | the gate's `E2E` job |
| heavy | each project's `scripts/e2e.py`, may take focus | the PC `devkit.localE2e` assigns | every half hour, what moved, only while the PC is idle; never a project whose `[delivery] e2e` is `ci` | `devkit-local-e2e` |
| runtime health | each project's `scripts/health.py`, where it has one: what its installed programs crashed on; and its `checks/*.toml` (`acceptance.py`) | the same PC; a check whose `on` names another PC runs there | every half hour, after the deploy, idle or not | `devkit-local-e2e` |
| robo QA | a session that uses what merged, as a QA would, against each PR's description (`robo_qa.py`); what only time can show it defers to an acceptance check | the same PC, where `devkit.fixPass` is `dispatch` | at most once a day a project, once every tier above has passed a commit past the last QA'd one that a user could see; never devkit | `devkit-local-e2e` |
| full | the `Nightly` workflow | CI | nightly | `.github/workflows/nightly.yml` |

**Whatever starts a Claude session asks `session_budget.py` first and records the start
there**, beside its login check, or the day's limit is not one. A hold from it is on purpose:
it files nothing, and it stops any clock that would file the wait.

Every tier's verdict also lands in **the trail of every change** (`change_audit.py`, the
dashboard's Changes tab), which is the only history they have: each result file is
overwritten by the next run. Keep its two promises: **a verdict is followed, never
replaced** (`change_verdicts.record_verdict`), and **a red is blamed only on the PRs
merged since the stage's last verdict** (`change_verdicts.apply`). Breaking the first
loses the trail of a red that was fixed; breaking the second paints every PR of the
backfill red on a trail's first fire. **A PC's trail holds only what that PC ran**, so
anything shown to the owner reads the joined one (`change_fleet.view`).

The medium tier is `e2e_results.MEDIUM`: the same result file in its own folder, and the
same `fix_plan.LOCAL` red, so a change to either tier's result reaches both. What differs
is `tier-pass.py`'s to say. It tests only the tip, in a tree nobody works in
(`disposable_tree.py`), so a red can span many merges: its fixer bisects from
`Result.last_green`. A tree has no `.env` and no stack, so a project that needs either is
not applicable, never red (`tier_command.not_applicable`), and what stops a run judging
at all is a backoff and a count, not a ledger row (`tier_state.py`).

The runtime health check is `e2e_results.HEALTH`, the same shape again, with two
differences a change must keep (`runtime_health.py` says why): it is **optional**, so a
project with no script has no result rather than a missing-tier red, and each id it
records is **prefixed with its project**, since `fix_cycle.shared_signatures` folds one
id seen in two projects into a devkit session. **An acceptance check's verdict is never
the fixer's** (`acceptance.py` says why): keep the numbers
recorded by the health run rather than by any session, and every missing
reading a fail, at once or, where the PC or GitHub it reads was out of reach, after
`acceptance.UNREACHED_DEADLINE`. The heavy tier's skip of a checkout off
its default branch is a status line for a day and a failure of the job after
(`e2e-pass.SKIP_CEILING`): tvshell's sat on a spent `land/` branch for eleven days with
its health test inside that tier, unrun.

## The after-merge queue, and claims across PCs

`.devkit-queue/<name>.toml` is data a project commits; `after_merge.py` decides,
`after-merge-pass.py` acts, and neither is vendored. **A claim is a ref only one PC can
create** (`job_claims.py`, which says why each detail of the push is the way it is): keep
its commit unique per call, keep `FAILED` distinct from `LOST`, and keep `--no-verify`
inside `_push`, which refuses anything outside `refs/devkit/`. The same push carries each
PC's SSH record (`refs/devkit/fleet/<host>`, `fleet_ssh.py`), so adding a PC to the fleet
is no hand-copied key and no person's step: what a record may hold is refused rather than
escaped, because it lands in `~/.ssh/config` and an authorized_keys file, and an
administrator's file is written only by the elevated worker's `fleet-authorize`.

**No task may be silently lost, so a change here keeps these:**

- A task's id is a hash of its path and the commit that added it. Nothing about its bytes
  goes in, or a fixer rewriting whitespace runs a finished task again.
- A task is open, handed, done or failed, and those are refs every PC reads. Done means
  finished: a session that shipped, a command that passed, a request the worker took. A
  launch or a request written is handed at most, and `removable` counts done alone.
- A handed task is read back by the pass on the machine holding it, not by `fix_loop`,
  which leaves those trees alone: the second PC runs with `devkit.fixPass` off.
- Every state that is not over has a clock, `after_merge.UNCLAIMED_AFTER_DAYS`.
- A winner asks the server before it acts, and a re-read of origin confirms the file right
  before a task runs. A claim goes back only once the server holds the done ref.
- Queue claims fail closed, and the fix pass's fail open (`fix_claims.py`).

`fix_claims.py` puts the fix pass's sends behind the same claims, so a second PC can run
`devkit.fixPass: dispatch` without sending a second fixer at the same red. **That is all
it solves.** What stays per machine, and is not papered over:

- **The dispatch ledger.** `fix_ledger.ATTEMPTS` is counted per machine, so a problem can
  get that many fixers from each PC, and a dead session is read back only where its tree
  is.
- **A commit that moves under a running fixer.** The claim is per commit, and busy trees
  are per machine, so `update-branch` from either PC is a new key the other may send at
  while the first fixer still works.
- **The harness ledger.** Each machine files to its own shard, and one PC reads another's
  through `ledger-pool.py`'s shared folder or `ledger_mirror.py`'s SSH copy, so a finding
  can be filed twice. It is worked once: each group is claimed across PCs by its
  host-free signature (`fix_backlog.group_claim`), or by the acceptance check it is about,
  which a robo QA of a change to that check claims too (`robo_qa.take_checks`). Rows worded apart with one cause are two claims, so a session
  is shown what other PCs hold (`fix_backlog.at_work_elsewhere`). A peer that drains nothing (fixPass
  off, login refused) has its rows sent at from the PC that mirrors it.
- **The pass's other writes.** `merge_green_adoptions` and `tend` take no claim, bar
  `tend`'s revert, which claims each commit (`fix_revert.revert_claim`): two PCs once
  reverted one commit within a second, and the twin's push failed every pass. The release
  `cut_release` starts claims its version itself (`release-pipeline.claimed`).

**Which PC takes a heavy job is a per-machine role, not a race** (`machine_role.py`,
`devkit.machineRole` in `<projects-root>/.devkit-machine.json` beside `devkit.fixPass` and
`devkit.onHold` -- `project_registry.MACHINE_KEYS`, read from that file alone).
Free memory alone handed heavy work to the desk a person works at whenever it had a
moment free. A `workstation` waits `job_claims.WORKER_FIRST` from its first sight of a job
(`job_claims.Sightings`, under `logs/claims/`) before claiming; a `worker` claims at once;
unset is the memory order. Keep four things when touching it:

- **A workstation waits only for a worker that says it is alive.** Each worker's
  after-merge pass refreshes `refs/devkit/worker/<host>` on devkit's origin
  (`job_claims.worker_beat`), and a workstation defers only while another host's beat is
  younger than `job_claims.WORKER_ALIVE` and names the job's project (`job_claims.takes`):
  PCs hold different checkouts. No beat readable fails toward running here, said
  in the log: with the only worker offline for two weeks, every heavy job on the
  workstation -- the devkit session at a red main among them -- had waited half an hour
  for nobody.
- **The window is the fallback for a live worker that never claims, so it must close.**
  It is the workstation's job at the window's end, and the window stays shorter than
  every heavy kind's TTL, or a claim a worker won and finished would expire first and be
  broken rather than lost to.
- **Heavy is said by the caller, and is short.** The medium tier, the local e2e with no
  `hosts`, a fix-pass send that opens a session, a queue `run` or `agent`. A cheap job --
  the trigger, ship, an elevated request, an update or rerun send -- asks neither the
  role nor `job_claims.DISK_FLOOR_MB`, which every heavy job does ask. A runtime health
  send asks the floor and not the role (`fix_claims.on_this_machine`): its evidence is
  on the PC that ran the check, so no worker could take it.
- **A job judged at a commit marks its claim finished** (`job_claims.finish`). The medium
  tier and the local e2e record a result only where they ran, so the other PC reads the
  commit as unjudged, and without the mark it broke the claim at the TTL and ran it again.

## A worktree can stand on two PCs, one copy older

agent-terminal carries a session's worktree and branch between PCs, and to git the copy
left behind is any quiet tree of unpushed work. **Anything new that ships, rescues, reuses
or files a session's tree asks `carried_sessions.gone_on` first**; its docstring lists
what does. The lock `agent-terminal tab` is no substitute: the older copy often has none.
`refs/agent-terminal/*` are never pushed (`git_policy` refuses) and never cleaned up:
`before/` is the only copy of what a worktree held. The store on the always-on PC is only
read, and its PC's name goes in no file or ref of this public repository
(`session_sync.py`).

## The events ledger: append-only, and that is why resolution is an event

`harness_events.py` is the write half and `harness_triage.py` the read half.

**"Open" is a state, never an age** — an event with no `triage-resolved` naming it, at any
age. Counting a recent window meant a defect fixed within the hour kept being reported for
a week while one nobody looked at vanished silently; both failure directions at once.
**`project=` names the repo, not the directory the writer ran in**, applied on read as
well as on write, because from a box those differ and the log is append-only. **`agent=`
is part of `Item.signature`** so the same hook failing under two runtimes is two items —
a hook that misbehaves under one routinely behaves under the other — while **`host=`
deliberately is not**, since one defect hit on two machines is one defect. The fix pass
(`fix-pass.py`) sends its devkit session the open rows that lose work, stop delivery, hold a project or
keep a dashboard down (`fix_backlog.sends`; the rest stay open and send nobody), and the `/triage-harness` skill is the same sweep run by hand; both are
devkit-only on purpose: devkit is what reads this ledger, whatever project the session
that hit a row was scoped to. That does not make every cause devkit's -- a
`scheduled-job-failed` row from `collectors.py fire <project>` ran that project's code
(e0301529) -- so `fix_prompts.LEDGER_STEPS` sends the sweep to find the cause first.

**The ledger is also the fix pass's own sink** (`fix_findings.py`): every outcome it cannot
turn green -- a step that raised, a fixer that died or gave up, a `logs/friction.md` line, a
stale wait -- is a `fix-pass-finding` or `session-friction` there, and nothing it does
ends at a person. The one exception is a step only the owner can take, and
`harness_triage.PERSON_ONLY` is the closed list of them: a browser sign-in, a PC that is
off, a payment, publishing a private repository. A row names its step after
`harness_triage.PERSON_STEP`; only a step on that list makes its group await the owner
(`awaiting_person`, the dashboard's "your step"). Any other step a
row names -- an elevated command, an install, a reboot -- is a fixer's: every PC's SSH
login is an administrator's (2026-12-19, when all six "your step" rows were that kind). Two consequences for a change here: a finding is filed only when no
open one shares its signature, so the detail must be stable across recurrences (lead with
the kind, keep shas and counts out). A scheduled job's `cause=` is held to the same: `log-wrap.py` reads it
from the job's exception, `error:` line or logged error (`CAUSE_LINES`), never from a
"details in <file>" pointer unless nothing else was said -- a status line that names its
error before the pointer is read up to it (`_named`) -- else its last line, so a job
whose failures name a tree or a file ends a failed run on an `error:` line naming only the
kind (`reap-stale.cause_line`), and a status line that only points at a file
(`FAILED -- details in <file>`) is followed into that file (`cause_source`); and a
resolution is held to its `pr=` (`fix_verify.py` reopens what never merged), so "resolved" means landed.
