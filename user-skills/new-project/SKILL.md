---
name: new-project
description: Create a new project (local folder + public GitHub repo) with devkit's scripts/new-project.py, from an idea already discussed in this conversation. Use when the user says to create/start/spin up/make "the project", "a repo for this", "a new project" after pitching and discussing an idea, or types /new-project. Not for adding features to an existing project.
---

# Create a new project from the discussed idea

The user pitches an idea, discusses it with you, then says "create it". This skill is
that last step. The generator is devkit's `scripts/new-project.py`; never hand-assemble
a project, copy another repo, or call `gh repo create` yourself.

- Devkit: `~/vs-code/devkit` (run everything from there, with the machine's `python`: the
  generator needs nothing installed)
- Projects land in the projects root (`~/vs-code/<name>`) unless `--parent` is given.
- The repo is always **public** (hard-wired in `scripts/devkit_project.py`). Never offer private.

This file is installed from devkit's `user-skills/`. Change it there: a local edit is
overwritten by the next maintenance pass.

## 1. Pin down the spec from the conversation

Derive these from what was discussed. Do not re-ask what the conversation already settled.

| Field | Rule |
| --- | --- |
| `name` | `[A-Za-z0-9][A-Za-z0-9_-]*`; becomes the folder, Python package and compose name. Short, lowercase, hyphen or underscore. Must not already exist in `~/vs-code` or on GitHub (`gh repo view alexandrec90/<name>` should fail). |
| `--description` | One line, plain, generic. |
| `--preset` | See table below. |
| extra `--with-*` | Only if the discussion needs a feature the preset lacks. Flags add; they never subtract. |
| `--display-name` | Only if the derived title (from name) would be wrong. |
| `--src-layout` | Only if asked. |

Presets (from devkit README "Creating a new project"):

| Preset | What it is | Pick when |
| --- | --- | --- |
| `bare` | harness + CI only | a Python tool/CLI/script the user runs themselves |
| `service` | docker, app, postgres, alembic | a backend service with a DB |
| `service-redis` | service + redis | + queue/cache |
| `data` | docker, postgres, archive seam | data collection/analysis (like ibkr_trader) |
| `fullstack` | service + redis + frontend | web app with UI (like carameli) |
| `desktop` | C#/WPF + Velopack installer + self-update | needs Win32/COM/registry (like skinamp) |
| `desktop-static` | desktop without updater | same, no auto-update |
| `desktop-web` | Electron/TS app + installer + self-update | installable app whose work is its UI |

Public-repo rules: the name, description and anything committed must stay generic. No
game, company or brand names; specifics go in local, uncommitted config.

If a field is genuinely undecided (most often the preset or the name), ask with
AskUserQuestion, recommendation first. Otherwise just state your choices.

**A prototype already sits in the folder of that name?** Move it aside to
`~/vs-code/<name>-prototype` first, and bring its files in as step 3's change.

## 2. Create it

No dry run and no confirmation question: the user telling you to create the project is
the go-ahead, including the public repo and push. Go straight to:

```bash
cd ~/vs-code/devkit && python scripts/new-project.py <name> --preset <preset> [--with-...] --description "<one line>" --yes
```

Add `--no-remote` only if the user asked for a local-only project. Run in the foreground
with a generous timeout (up to 600000 ms): it runs `uv sync` and the harness sync.

If it errors (name taken, port slots exhausted, uv missing), fix the input or
report; do not work around the script.

If it fails partway: before the remote step nothing outward exists, so report the error
and the directory it left; do not delete it or retry with different flags without asking.

## 3. Record the brief in the new project

The discussion is the project's only design record, so persist it:

1. `cd` into the new project and read its `CLAUDE.md`; follow its rules for making a change
   (task branch / worktree, no direct commits to the default branch).
2. Write a brief, `brief.md` under `docs/`: purpose, scope (in/out), key decisions with
   their reasons, open questions, first milestones. Generic wording, per the public-repo
   rules.
3. Commit it the way the project's CLAUDE.md says. Do not push or open a PR unless the
   project's rules say that is part of a normal change and the user has agreed.

## 4. Report

- Path and repo URL (verify with `gh repo view alexandrec90/<name> --json url,visibility`).
- The registry change: the script registers the project in devkit's `projects.toml`, and
  its `ports.toml` slot when it can place one, on a task branch with a ship intent. The
  fix pass ships it like any other intent. Never claim the scheduled jobs are off without
  checking `python scripts/harness-switch.py --status` in devkit; say only what it shows.
- Every `Next:` line the script printed at the end, verbatim. Typically:
  - register the port slot in devkit's `ports.toml` `[slots]`, only if the branch line
    above did not say it carried one;
  - trust the checkout: the user runs `claude` once in the new folder and accepts the
    trust prompt (you cannot do this for them).
- Where the brief is and its state (committed on which branch).
- Suggested next step: open a session in the new project folder.
