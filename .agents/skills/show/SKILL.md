---
name: show
description: Put this checkout's web app or game on the person's screen, live from its working files and at its own address, before anything is committed. Use after the first visible change to an app devkit serves, whenever the person asks to see, open, run or try it, and instead of starting a dev server (`npm run dev`, `vite`).
argument-hint: ''
disable-model-invocation: false
---

# Show the app from this checkout

> Depends on a devkit checkout in the `devkit` folder beside this project's main checkout
> (or at `$DEVKIT_DIR`), and on its dashboard gateway running on this PC.

The gateway serves every worktree of an app from its files as they are now. The page
reloads itself as you save.

1. As soon as there is something to see, run `show` from devkit's `scripts/dashboards.py`,
   from this checkout's root, with the machine's Python. Its path from here:

   | This checkout | Script |
   | --- | --- |
   | a worktree under `.claude/worktrees/` | `../../../../devkit/scripts/dashboards.py` |
   | the main checkout | `../devkit/scripts/dashboards.py` |

   Add `--no-open` in a session nobody is watching. Otherwise it opens a browser tab
   when the app was not already being served.
2. Give the person the address it prints. Run it once per session: later edits appear by
   themselves, and an address that went to sleep wakes when its page is loaded.
3. If it says the app is not serving, the reason follows. An error in this checkout's
   code or config is yours to fix. A missing package is not: when your change adds or
   upgrades a dependency, `python scripts/run-tests.py` installs it here, and the app
   shows it after the next start.
4. If it says the project declares no `app`, devkit does not serve this one. Say so, and
   that a devkit session can add it to `projects.toml` with `app = true`.

**Never start a dev server yourself.** The gateway holds the app's port, so a second one
fails to start or lands on an address nobody has, and it dies with your session.
