---
description: Where VS Code tasks live, how a task is defined and dispatched, and how devkit's canonical copy is rendered to the live workspace file
paths:
  - workspace.jsonc
  - scripts/devkit_project.py
  - scripts/git-merge-default.py
  - tests/test_devkit_project.py
  - tests/test_git_merge_default.py
  - tests/test_self_hosting.py
  - tests/test_workspace_tasks_live.py
  - tests/test_vscode_tasks_e2e.py
  - tests/vscode_e2e/**
---

# Rule: VS Code tasks

**A claim in this file about what VS Code does is checked by clicking, not by reading.**
Every contract below was written from a belief about VS Code and its two input
extensions, and the beliefs were wrong often enough that two test tiers now do what a
click does, nightly, on this workstation (`scripts/e2e.py`).
`tests/test_workspace_tasks_live.py` runs every live picker's command, chained as the
extension chains it and held to a time budget. It also cancels every task that reads a
command picker. `tests/test_vscode_tasks_e2e.py` opens an isolated VS Code on the
canonical block and runs each task, accepting and then escaping its picks, and judges
the argv VS Code resolved. When one of them disagrees with a paragraph here, the
paragraph is the defect. Before adding a task, run the second for it:
`DEVKIT_VSCODE_E2E_ONLY="<label>" python -m pytest tests/test_vscode_tasks_e2e.py`.

**Tasks live in the workspace file, never in a repo's `.vscode/tasks.json`.** A task
defined in a repo is invisible from the workspace root, cannot be scoped with
`Action.projects`, and drifts from its siblings. Each project's suite fails if that
changes.

**Project-specific is not a reason to keep a task local.** `Action.projects` in
`scripts/devkit_project.py` scopes an action to the checkouts that can run it, in both
directions — the dispatcher refuses an out-of-scope checkout by name, and `--check` stops
demanding the script from projects it was never meant for. What a repo owes instead is the
**CLI contract**: a `scripts/<name>.py` at the path `ACTIONS` names, accepting the
documented arguments. A task that cannot be expressed that way is not blocked from
hoisting — write the seam.

## A task that rewrites the tree ships what it wrote

The lint actions do not only report: `lint-all.py` runs `ruff check --fix`, `ruff format`
and, where a project ships it, a detect-secrets baseline. Those writes land in the static
checkout on its home branch — so nobody authored them, nobody committed them, and they
surface days later as a `needs-branch` verdict that reads like abandoned human work.

So an `Action` marked `autofix=True` is followed by `sweep.py --branch` and `--ship` for
that checkout, and `autofix_ship_plan` decides whether that is honest: it ships one case
only — clean tree, home branch, green run — and declines the rest out loud, its docstring
owning each reason. `--no-ship-fixes` inspects fixes locally instead.

Two consequences before adding an action. **Marking one `autofix` claims its writes belong
in a PR of their own**, so a task that edits the tree as its *purpose* (a migration, a
devkit `--pull`) is not one of these. And the plan is pure, so a new decline is a test in
`tests/test_devkit_project.py`, not a manual trial against a live checkout.

## The tasks that must not be a dispatch

The dispatcher subtracts `NOT_PROJECTS` because every action it runs needs a harness a
reference checkout does not have — so an operation needing *only* what such a checkout
already carries cannot become an `ACTIONS` entry without turning that exclusion into an
exception. `scripts/git-merge-default.py` merges a trunk in and needs git alone; its
picker, `mergeCheckout`, lists the **raw** registry where the dispatcher's `project`
picker lists `known_projects`. The two coincide while `NOT_PROJECTS` is empty and must not
be collapsed because of it: `insert_picker_option` maintains both, and a test pins each to
its own source. Its docstring carries the rest.

## Changing a task: edit devkit's copy, on a branch, then render

`workspace.jsonc` is devkit's canonical copy of the **whole** workspace file, and the live
`.code-workspace` — which lives outside every repo and so cannot be vendored — is what VS
Code actually runs. **Edit the canonical one.** It is the only copy with a branch, a diff
and a reviewer:

```bash
python scripts/devkit_project.py --check-workspace    # do they agree?
# ...edit workspace.jsonc on a task branch, ship it, let the PR merge...
python scripts/devkit_project.py --render-workspace   # workspace.jsonc -> the live file
```

**The last step runs itself, but only once a day.** `workspace_sync_line` in
`scripts/workspace-status.py` publishes through `publish_workspace`, the same function the
CLI calls, adding two conditions in `publish_verdict`: devkit's checkout is on its default
branch and its `workspace.jsonc` is committed. A task branch's copy is a proposal and an
uncommitted one is not even that, so from a box, or mid-edit, the line reports the drift
and publishes nothing. When it does publish it asks for a window reload — VS Code reads
the file once, at open.

**What runs it is `devkit-workspace-status`, a scheduled job, not a session-start hook** —
the whole pass is several seconds, which is what its own docstring says gets a hook
disabled. So a merge does not publish: the render lands on the job's next pass, or when
someone runs `--render-workspace`. Between those two the live file is behind, and the
tasks a branch just changed are not the tasks a click will run. The hook the paragraph
above once described was never wired at all, and three merged tasks sat unrendered for
days before anyone noticed — which is why the automatic half is worth having even at a
day's latency, and why the manual command stays documented rather than deprecated.

**Never hand-edit the live file to make a change.** It has no branch dimension: one copy
serves every window on the machine, so an in-flight edit is globally live before anyone
reviews it, and two agents editing it race with last-writer-wins and nothing to recover
the loser's edit *from*. Editing `workspace.jsonc` on a branch puts the conflict in git,
where a conflict has two visible sides.

**The render is this machine's view, not the whole registry.** `folders` in
`workspace.jsonc` is global — every project on every workstation — and the live file is
`devkit_project.machine_view` of it: the same text with every project that has no checkout
beside the file taken out, folder entry and picker options both, through `unregister`.
Every comparison of live against canonical goes through `canonical_view` for that reason,
or a project cloned on another PC reads as drift here on every run; and an adopt
re-registers what this machine leaves out before it writes the copy every machine shares.
A project registered elsewhere reaches a PC through the plug picker's *registered, not on
this PC* row, whose tick clones it, and leaves a PC by its checkout being deleted.

**The other direction still exists, for the edits that are not yours to route.** VS Code
rewrites the file itself when a workspace setting is changed through its UI.
`--adopt-workspace` records the live file back into `workspace.jsonc` for committing on a
branch, and `--render-workspace` *refuses* rather than overwriting an unadopted edit — the
live file's meaning is stamped in `.devkit-workspace-render.json` beside it, and a stamp
that no longer matches arms the refusal. `--force` overrides that, and it discards.

**Only differences that could be someone's edit arm it.** A stale stamp says the live file
moved, not what moved, so `live_only` reads the drift and a canonical copy that is merely
*ahead* — tasks, inputs, folders or settings the live file is missing — publishes anyway:
those are the entries a publish exists to deliver, and git holds every one of them. A
"differs" line names a key both copies carry and not who moved it last, so git is asked:
one whose live value an earlier `workspace.jsonc` held is devkit's change, relabelled
by `devkit_project.behind` and published like the rest; any other counts as live-authored.
A refusal whose every live edit a pushed branch already holds (`held_on_branches`, as
`new-project.py` leaves one) still refuses, but the daily line names that branch and files
no failure. `settings` is compared per key on the
same terms, minus `devkit_project.MACHINE_SETTINGS`: the operator's switches, which a
render carries over from the live file and an adopt never records. The live file's value
is this machine's answer and `workspace.jsonc`'s only a fresh machine's default, so switch
one in the live file directly; that is not the hand edit the paragraph above forbids.

**And an adopt refuses in that same state, rather than deleting what it finds.**
`--adopt-workspace` overwrites `workspace.jsonc` with the whole live file, so against a
canonical copy that is ahead it deletes merged work — the state of the machine between any
task's merge and its publish. It names what would go and stops; `--force` is the discarding
half. **The merge that state needs is by hand:** copy the live edit into `workspace.jsonc`
on a task branch, ship it, and publish after it merges.

`test_the_live_workspace_matches_the_canonical_copy` holds the pairing and is
`@needs_live_workspace`: skipped in CI, so drift is caught locally or not at all.

**Red there is not evidence of drift.** The live file is rendered from a *merged* canonical
copy, so from a box on an open task branch the test reports your own unlanded edit every
time — an added task as `missing from the workspace`, a changed one as `definition
differs`. Another branch's edit reads the same way once its PR lands and this box has not
merged main yet. With several boxes open that is the normal state, not a defect. What the
live file should match is `workspace.jsonc` **as it stands on `origin/main`** — `git show`
that revision, and the difference against your own copy is what your branch adds.

**And the adopt direction is the wrong one here.** `--adopt-workspace` takes the *live*
file — still main's render — over your canonical copy, so running it in a box to get green
deletes the edit the branch exists for. It refuses on exactly that now, and the failure no
longer offers it, but the reason is worth carrying: render only after the PR merges; a box
never renders.

## Conventions for the tasks themselves

- **The settings a task carries are a table in the tests, not a habit.** `TASK_CONTRACT`
  in `tests/test_devkit_project.py` holds `type`, `presentation.panel`,
  `presentation.close`, `presentation.reveal` and the two `runOptions` with what each is
  for, and
  `CONTRACT_EXCEPTIONS` holds the two deviations and why. Copy the nearest neighbour and
  the test tells you what you missed. A run's terminal is the only place a *passing* run's
  output exists, because `log-wrap.py` empties the log when the task passes, so
  `panel: "new"` is the one setting with no artifact to fall back on.
- **Wrap with `notify-wrap.py`** for the completion toast; never call `notify.py` from
  inside a script. A task that ends too fast to notify about, or whose own window is the
  notification, goes in `UNTOASTED_TASKS` with its reason.
- **The toast is stdlib, and must stay that way.** `notify.py` shells out to *Windows
  PowerShell 5.1* — `pwsh` cannot load a WinRT type — because devkit's runtime dependency
  list is empty by contract. A failed toast prints one line to stderr: it must never break
  the task, and it must never again be invisible.
- **And with `log-wrap.py`, inside it**, so the run's output survives the terminal as a log
  under `logs/` named for the task — emptied when the task passes. The nesting is
  `notify-wrap → log-wrap → the script`. A **dispatched** task gets this for free from
  `plan_command`, which is the only place that can wrap it: nothing knows which checkout's
  `logs/` a failure belongs in until `resolve_project` has run. A task that deliberately
  writes no artifact goes in `UNLOGGED_TASKS` with its reason.
- **A task may ask a question, and the prompt has to be a whole flushed line.**
  `log-wrap.py` pipes the child's stdout and reads it a line at a time, so a bare
  `input("> ")` sits in the pipe buffer and the operator watches an empty terminal hang.
  Print with `flush=True` and read with a bare `input()`. stdin is inherited through both
  wrappers, so an interactive task is *not* a reason to drop the artifact or the toast.
- **The quick-pick is the human's surface, so a task needs a human caller.** An agent
  reaches every script through the CLI and never through VS Code, so a row whose only
  plausible clicker is an agent — or one that duplicates a scheduled pass — is clutter in
  the one menu a person reads. `test_the_box_tier_keeps_one_task_and_it_is_read_only`
  holds the line and its docstring carries the case per task; `reconcile` is not a row.
- Label convention: `"Domain: Title Case Action"`, and **every task carries a `detail`** —
  the second line in the quick-pick, and the only place a one-click action can state its
  cost or blast radius.
- **No label, detail or option states a version.** Nothing renders this file from the tag
  list, so a number written into a quick-pick is a claim with no owner that no bump will
  move. `test_no_task_or_picker_states_a_release_version` is the ratchet, and it reads the
  parsed block — a version in a **comment** is reasoning, not a claim, and stays allowed.
- **Every task carries an `icon`, and no two share the same id+colour pair.** The
  `terminal.ansiBright*` variants mark the project-scoped tasks, so you can see before
  clicking that a task will ask which checkout to use.
- A `${input:...}` picker must supply **one real token in every branch**. An empty string
  reaches argparse as a stray positional and is rejected, which is why
  `scripts/new-project.py` carries the redundant-looking `--dry-run` and `--remote` flags
  alongside their negations. The exception is a picker feeding `scripts/devkit_project.py`,
  which strips empties before exec; `lintScope` relies on that and says so where it is
  defined. A **live** picker has a second reason for the same rule and it holds even
  there: `filterEmptyResults` drops a row with an empty value, and a quick-pick left with
  no options is an error rather than a default.
- **A prompt only one branch reads is still asked, and the fix is an input that declines
  to ask.** VS Code resolves every `${input:...}` a task's arguments name, unconditionally
  and in the order they appear, and there are no conditional inputs — so *Machine:
  Scheduled Jobs* asked "apply an uninstall?" after a `status` that removes nothing, which
  is the question a person answers wrongly once and then stops reading. What there is, is
  `useSingleResult`: a `shellCommand.execute` input whose command returns exactly one row
  takes it without drawing anything. So the *command* branches — `installer_picker.apply_rows`
  returns one row for every verb but `uninstall` and two for that one — and the dependent
  prompt appears only where it means something, while the destructive path keeps both of
  its deliberate picks. The price is the chain's price: the input it reads must also be a
  `shellCommand.execute` one and must come **earlier in the task's arguments**, per the
  two conditions below. Folding the answers into one wider pick is the alternative, and it
  costs the second pick — which is exactly what a destructive verb should not be spending.
- **A scope that fits in a picker is a picker, not a second task.** Two tasks whose labels
  differ only in how much they cover sit adjacent in the quick-pick and cost an icon, a
  `detail` and — where dispatched — a second `ACTIONS` entry for one flag. What earns a
  task of its own is a difference the picker cannot carry back: a cost nobody consented to
  (`test-hooks-live` is separate so the free one's flag cannot reach it by a mistyped
  argument), or a different script.
- **Escape cancels the task only for VS Code's own inputs; a `command` input has to be
  cancelled by the script.** `promptString` and `pickString` abort the run when dismissed.
  A `command` input — every multi-select picker, since `multiPick` exists only in
  `rioj7.command-variable` — returns nothing, VS Code records no substitution, and the task
  **starts anyway** with the literal `${input:<id>}` in its argument list. The extension's
  `checkEscapedUI` is not the fix: it started a task anyway on a dismissed picker, and the
  flag is a sticky bit no path clears, so one Escape retires the dropdown for the life of
  the window. The receiving script recognises the literal itself via `scripts/task_input.py`
  and exits 0 having run nothing — **ahead of `argparse`**, because a cancel reported as a
  usage error is a red icon, a toast and a `logs/` artifact for a run the user called off.
  `test_every_task_with_a_command_picker_can_be_cancelled` checks the **innermost** command,
  since a wrapper passes its tail through.
- **A picker whose options are not knowable in advance runs a command.**
  `augustocdias.tasks-shell-input`'s `shellCommand.execute` runs one when the input
  resolves and draws its stdout, so the list is built by the click and cannot be stale.
  `scripts/picker_rows.py` owns the format — one line per option,
  `value|label|description|detail` split on `fieldSeparator`, only the value returned, and
  every field through `cell`, because a separator in a PR title silently makes a fifth
  field and a newline silently makes a second, unpickable row. **The cost is the wait**,
  since the picker is a person watching an empty box: fan the calls out
  (`broken_pr_menu.scan` and `preview-task.collect` run one checkout per thread) and keep
  it to a second or two.
  A **second, dependent** stage costs no second wait: it filters what the first recorded.
  A scan that finds nothing draws `picker_rows.nothing_row` rather than no rows — an
  empty quick-pick cannot be told apart from a command that failed to run.
- **A live multi-select must explain what a tick does.** `plugSelection` runs
  `scripts/plug-projects.py --rows` when it opens; each selected project toggles its
  registry membership, except a project registered elsewhere and absent here, whose
  tick clones it onto this PC. Its description and row details must say that, because
  the old cached checklist used ticks to represent the entire registry, and a row must
  never promise what an untouched row does — no selection changes nothing, so "leaving
  it alone clones it" was a clone nobody could reach. `tests/test_plug_projects.py` and
  `tests/test_devkit_project.py` cover that contract and the task wiring.
- **A live list that must open ticked is two inputs.** `shellCommand.execute` has no
  `picked`, so *Agents: Resume Recent Sessions* runs a `useSingleResult` stage that writes
  a file, then draws that file with `pickStringRemember` and `optionGroups.fileFormat:
  "load"`. **`clearStorage` is what makes it live**: from the second click a remembered
  selection replaces every `picked`, so without it the list opens right once and then
  silently replays the last click. The drawing input goes last, since Escape on a
  `command` input leaves VS Code resolving the rest, and it reads the file rather than a
  stage's answer, so it can sit at the end of a chain. Use this only where the ticks are
  the feature: a file is a second writer to keep honest, which is what `plugSelection`
  gave up.
- **A picker that needs an extension declares it in `extensions.recommendations`, and two
  things hold that.** A `command` input is dead on a machine without the extension behind
  it, and it fails naming a *command* rather than a package: `rioj7.command-variable`
  supplies every `pickStringRemember` and `multiPick` here, so a machine without it runs
  twenty tasks into `command 'extension.commandvariable.pickStringRemember' not found`,
  which is why the fix is unguessable from the failure. That list is the single source —
  `test_every_extension_a_picker_needs_is_a_workspace_recommendation` maps each input's
  command to its provider and turns red until the entry exists, and
  `scripts/vscode_extensions.py` reads the same list so `toolchain_lines` reports a missing
  one in the `workspace-status.py` report beside a missing `uv`, with the `code --install-extension` line. A
  command id whose provider is not in `PICKER_EXTENSIONS` fails rather than passing — a
  picker nobody wrote a provider down for is the one nobody will list as a prerequisite
  either. **A recommendation is checked, never installed**: VS Code offers it once, so a
  machine that dismissed the toast is indistinguishable from one that is set up.
- **A cached list is only as alive as its writer, and nothing in the dropdown says so.**
  The broken-PR menu spent two days a day stale because the scheduled pass that wrote it
  had been stood down by `harness-switch.py --off jobs` — the rows still drew, the
  timestamp was in a description nobody reads at click time, and the click sent a session
  at a PR that had been closed since. That is the case for preferring the live shape
  wherever the command can answer in about a second.
- **Two dependent pickers are two inputs, and which extension draws them decides how.**
  VS Code's own resolver gives sibling `${input:...}` no sight of each other, so with
  *native* inputs a "which project, then which of its branches" pair has to be a
  `pickStringRemember` nested inside the outer input's `args`, read back as
  `${pickStringRemember:<id>}` — one token, because an input resolves to one string.
  **`shellCommand.execute` inputs are the exception, and it is a documented feature rather
  than a trick.** That extension records each input's answer as it resolves and
  substitutes `${input:<id>}` inside a *later* input's own command, so two live stages
  chain: its README's headline example is `rootDir`, then `childDir` whose command reads
  `${input:rootDir}`. Two conditions ride on the **task** rather than on either input, and
  `tests/test_devkit_project.py` asserts both:
  - the inputs appear **left to right in order of dependence** in the task's arguments,
    because that is the order VS Code resolves them in;
  - every input in the chain is a `shellCommand.execute` one — the only place that
    extension records an answer, so anything else substitutes empty.

  **This rule said the opposite for two releases**, and four tasks lost their checkout
  stage on its word before the user reported that the pickers no longer narrowed. The
  failure such a chain can have is *silent*: a lookup with nothing recorded this run falls
  back to what that input returned in an earlier click, so a wrong order draws a
  confidently wrong list rather than an error — on `Agent: Delete Worktrees`, a wrong list
  of things to destroy. So each receiving script also refuses a pick from a checkout the
  first stage did not return (`strayed_picks`, in all three), and
  [`scripts/picker_scan.py`](../../scripts/picker_scan.py) owns the scan handed between
  the stages: one fan-out, a token naming that exact write, and a miss that rescans the
  ticked checkouts rather than serving anything older. A first stage that can count
  without the fan-out writes nothing and hands on the empty token, so stage two always
  scans: `tree-projects` counts from `git worktree list` and leaves each worktree's
  `git status` to the checkouts ticked. Where the two halves are genuinely
  different *lists* rather than a narrowing, they stay two commands over one scan:
  `agent-worktree.py rows` draws what can be destroyed and `bases` what a branch can be
  cut from, and a row from either in the other would refuse when picked.
- **An action scoped to exactly one checkout writes the name, not a picker.** A
  `${input:...}` with a single option asks a question that has no second answer, and the
  extension still shows it. Spell the checkout in the task's `--project` argument instead.
  The usual picker/scope gate skips a literal, so
  `test_a_literal_checkout_dispatch_agrees_with_its_actions_scope` asserts the agreement
  against `Action.projects` directly.
- **A scope picker is only allowed if `register()` maintains it.** Two that did not —
  `sweepScope`, then `upgradeScope` — were each a hand-maintained second copy of the
  project registry, silently skipped when `register()` added a project. **The defect was
  the second copy, not the asking**, so the rule is the maintenance: a batch task with no
  reason to narrow still takes `--all`, and one that does gets a picker
  `insert_picker_option` names. That list is `project`, `daemonProject`, `mergeCheckout`,
  `adoptProjects`, held to the workspace file by
  `test_registering_against_the_real_workspace_file`. Pickers scoped by `Action.projects`
  are gated separately.
- **`adoptProjects` is the exception, and its cost is worth reading before adding
  another.** It lists the registry **minus `devkit`** — a release is pulled *from* that
  checkout, and `upgrade-project.py` treats a named checkout it cannot upgrade as an
  operator error and stops the whole run, where `--all` skips it silently. So
  `insert_picker_option` inserts into it anyway (`register()` never names `devkit`), and
  `tests/test_devkit_project.py` pins it against *registry minus devkit* both ways.
  Escaping means *never mind*, and the two scripts read that differently on purpose — see
  `upgrade-project.picked_nothing` and its caller in `release-pipeline.main`. That reading
  is downstream of `argparse`, so `upgrade-project.main` also runs the `task_input` check
  ahead of the parser, per the Escape bullet above.
- **A task that spends a session asks which agent, which model and what effort, in that
  order, and every stage is `scripts/agent-options.py`.** Three tasks do -- *Agent: Fix
  What Is Red*, *Agent: New Worktree*, *Agents: Resume Recent Sessions* -- and the agent
  list had already drifted three ways while it was spelled three times in this file. The
  model list is worse than drift-prone: it is **not this repo's to write**. Both CLIs
  cache their own catalogue and refresh it every session, so `scripts/agent_models.py`
  reads the vendor's file and the dropdown is current with no edit here. The same file
  gives the effort levels **per model**, which is why the third stage reads the second
  rather than the first. *Agents: Resume Recent Sessions* is the one that does not ask
  the first: each session is a row, so `resume-sessions.py --write-menu` answers that
  stage with the agents on its list, and the chain below it runs unchanged.
  Three consequences, and `tests/test_agent_options.py` holds all of them:
  - the three inputs appear **left to right in dependence order** in the task's
    arguments, and each is a `shellCommand.execute` one, per the chaining bullet above --
    which is why the agent pickers stopped being `pickString`s. Nothing was lost: a
    dispatched task's cancel comes from `devkit_project.py` recognising the literal;
  - **every stage sets `useSingleResult`**, so a machine with no catalogue is asked no
    model question and a model that takes no effort level is asked no effort question.
    Without it this would be two more prompts on tasks that already ask four;
  - **the first row of the model and effort lists passes no flag at all** -- not the
    configured value, which is a different thing the moment the configuration changes
    between the click and the spawn.
- **A second click never cancels the first, on any task.** VS Code defaults
  `runOptions.instanceLimit` to **1** and `instancePolicy` to `prompt`, so re-running an
  active task offers to terminate it. A second *Project: New from devkit* killed the first
  mid-push that way, leaving an empty GitHub repo and a scaffold with no `.git`. So every
  task raises the limit, and sets `warn` so that past the limit the *new* run is refused
  rather than the old one killed. `TASK_CONTRACT` holds both; an exception goes in
  `CONTRACT_EXCEPTIONS` with its reason. `presentation.panel` is *not* this setting:
  `new` gives each run its own terminal and still refuses the second run. Two runs mean
  the task's `log-wrap.py` artifact has two writers, which is what `write_artifact`'s
  `since` argument handles. A script that cannot tolerate a concurrent run of itself has
  to guard that itself: the CLI never had this limit anyway.
