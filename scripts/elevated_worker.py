#!/usr/bin/env python3
"""The one thing devkit runs as an administrator: six verbs, taking no input.

Merged code here is unreviewed, so a dispatcher that ran tasks as admin would hand one bad
merge the machine. This is the opposite shape. Task Scheduler runs a *copy* of this file
every five minutes (`install-elevated-worker.py`, task `devkit-elevated`); an unelevated
process may only leave an empty file in the spool, and **the file's name is the entire
message**. What the worker does for a name is `VERBS`, built from the literal argvs below.

What a change here has to keep, each held by a test in `tests/test_elevated_worker.py`:

- **Nothing unelevated reaches an elevated process.** A request's content is never opened.
  Only an exact name selects a verb, and anything else in the spool is deleted, logged and
  ignored. `main` takes no arguments, and this file reads neither `sys.argv` nor the
  environment: the task runs as SYSTEM now, but a worker registered before that runs in
  the logged-on user's session, with an environment any unelevated process can set in
  `HKCU\\Environment`. That is why
  every program below is a literal path rather than `%SystemRoot%`, and every child gets
  `CHILD_ENV` instead of inheriting.
- **The spool is hostile.** The user can write in it, so nothing in it is followed.
  `cycle` refuses outright if the spool is a reparse point, because deleting "anything
  else" through a junction would be an administrator deleting whatever it points at.
  Nothing is deleted recursively, for the same reason. `SENTINEL` is why the junction
  cannot appear in the first place: Windows only lets an empty directory become a mount
  point, and the user may not delete that file.
- **Everything this file writes is under `ROOT`**, with one exception, appended to and
  never rewritten: sshd's `administrators_authorized_keys` (`fleet-authorize`). Nothing
  is ever created in a tree of the user's, which is what keeps this out of
  `elevated_writes.py`'s findings. The one thing taken out of one is a `pytest-of-*`
  root an elevated run left there (`clear-pytest-roots`), moved into `ROOT` first.
  `wsl --update` installs WSL itself, as `docker-maint.py recover-wsl` does, and winget
  each per-machine app it lists as behind, both with `TEMP` inside `ROOT` so an installer
  downloaded is never in a folder the user can write.
- **A healthy service is left alone.** Ending `WSLService` ends every distro and Docker's
  VM, so a request is not an instruction: `unhealthy` has to find the service stuck, with
  queries that need no elevation and a bound on each.
- **A loop cannot restart it twice.** `RESTART_EVERY` is kept in the admin-only folder,
  where an unelevated bug cannot reset it. The window is written *before* anything runs,
  and a verb whose window cannot be written does not run. A run held back by a running
  Docker is owed one more inside its window, once Docker is stopped; that too is spent in
  the same folder before it runs (`serve`).
- **The pass hears about it.** `RESULTS` is what `fix_elevated.py` reads: a run that
  failed or was refused goes on the ledger, and `worker.log` is only the detail. This job
  cannot write the ledger, and its exit code alone is overwritten by the next fire.

No import from the rest of devkit: this runs from a copy, under an interpreter whose
`sys.path` holds the standard library and nothing else. So the recovery below is a copy of
`docker-maint.wsl_stuck` and `elevated_recover`, and a test holds its constants to theirs.

## The verb, and why it is here

Measured 2026-11-06 on a Windows 10 workstation with `sc qc` and `sc sdshow`: `WSLService`
(`wslservice.exe`, LocalSystem, auto start) grants interactive users `CCLCSWLOCRRC`: query,
not `RP` (start) or `WP` (stop). `wsl --shutdown` needs no elevation and is not this: it
cannot end a service stuck in STOP_PENDING, the case that needed a person
(`collector_tasks.WSL_STUCK`). `sc stop` is refused while a stop is pending too, so this
ends the process, as `docker-maint.py recover-wsl` does.

Bringing Docker Desktop back afterwards is deliberately not here: from here it would run
the backend elevated, the failure `docker-maint.desktop_launch` exists to avoid. That is
`collectors.py`'s, unelevated.

## The second verb, `fleet-authorize`, and what it trusts

Windows OpenSSH reads an administrator's keys from
`C:\\ProgramData\\ssh\\administrators_authorized_keys`, which only an administrator may
write, and a PC whose only SSH login is an administrator (`AllowUsers administrator`) is
unreachable to the fleet until each peer's key is there. `fleet_ssh.py join` asks for
this verb by name when one is missing; the request still carries nothing.

What it adds is decided here, from sources no unelevated process on this PC controls:

- **The records come from devkit's origin, not the checkout.** `refs/devkit/fleet/*` is
  fetched from `FLEET_ORIGIN`, a literal URL, into a bare repository under `HOME`, by the
  literal `GIT` with `GIT_ENV`: no user config, no prompt, no code of the checkout's.
- **A peer is who Tailscale says it is.** A record counts only for a host that is a peer
  in `tailscale status --json` (literal `TAILSCALE`) with the very tailnet address the
  record claims.
- **A key is one bare ed25519 key.** `ssh-ed25519 <base64> [comment]`, no options prefix,
  one line, its blob decoding to an ed25519 public key; the line written carries this
  file's own comment, never the record's.
- **Keys are only ever added**, and a new file gets the ACL sshd insists on (`ICACLS`).
  What the file then holds is written to `FLEET_SEEN` under `HOME`, readable by the user,
  since an unelevated `join` cannot read the keys file to see that its request was met.

**The trade-off, which this cannot close: whoever can push refs to devkit's origin AND is
a peer on this tailnet can add an SSH key that logs in to this PC as an administrator.**
Either alone cannot: a ref from someone off the tailnet names a host Tailscale does not
list or an address it does not give that host, and a tailnet peer without push rights has
no record to publish. Both are the operator's own accounts today; a collaborator with push
access, or a shared tailnet, makes this the line to revisit.

## The third verb, `upgrade-machine-apps`, and what it trusts

Per-machine installs take an administrator to move, and nothing was moving them: the
nightly `machine-apps.py` found Docker two releases behind and WSL a major behind. That job
asks for this verb by name.

- **Every per-machine app winget lists as behind, by exact id, from the `winget` source.**
  The owner's call (2026-12-14): every update is the tasks' job, not only the apps a
  development session stands on. A hand-kept list was the thing that went stale -- 7-Zip,
  Tailscale, VS Code and the .NET runtimes sat behind on every PC under the old one. The
  set is read from winget's own `--scope machine` listing, run by this process: a
  per-machine install is registered under `HKLM`, which no unelevated process writes, so
  what the user controls cannot add an id here. Every flag is a literal; each id is held
  to `ID_SHAPE` and each version to `VERSION_SHAPE`, the version pinning the upgrade to
  the release the listing named. WSL is updated by its own `wsl --update` like the first
  verb, not by winget.
- **A new major moves too.** Holding majors for a person left WSL a major behind with
  nobody ever taking the step. Every upgrade's line carries a `roll back with:` in
  `machine-apps.log`, and a failed one reaches the pass through `RESULTS`.
- **A package named for its major is followed out of it** (`SUCCESSORS`): winget calls
  `OpenJS.NodeJS.18` current at the last 18, so the literal id that follows it is installed.
- **An app whose installer refuses to upgrade is taken off and installed again**
  (`REPLACED`, `replace_app`), by literal id, never while it is open, and only early enough
  in a run to be sure of putting it back: Android Studio failed every night instead.
- **An app the upgrade listing leaves out is looked up by name** (`unlisted`): SYSTEM's
  winget lists some installs by registry key alone, and qBittorrent sat behind unnamed.
  The names are `HKLM`'s, and what may enter an argv as an id is still `ID_SHAPE`'s.
- **An app that cuts the network goes last** (`NETWORK_APPS`): Tailscale's or WARP's
  installer drops the tunnel, and every download after it would fail.
- **`winget.exe` is found in `C:\\Program Files\\WindowsApps`** (`find_winget`), which only
  the system can write, never through the user's `%LOCALAPPDATA%` alias or `PATH`.
  Installers are downloaded into `SCRATCH` and checked against the manifest's hash by winget.
  winget's own logs are not there: as SYSTEM it writes them to `WINGET_LOGS`, which the
  failed result names, since `worker.log` keeps only each upgrade's exit code.
- **Two things winget does wrong under SYSTEM or `--scope` are set right here.** Its shell
  extraction fails under SYSTEM, so its own settings in SYSTEM's profile, which only an
  administrator writes, say `tar` (`extract_by_tar`); and a manifest naming no `Scope`
  matches no `--scope machine`, so that upgrade is asked again unscoped
  (`WINGET_NO_INSTALLER`), the app having been read off the machine listing.
- **Docker Desktop is never upgraded, and WSL never updated, while Docker's backend runs**
  (`docker_running`, asked of `tasklist`). An upgrade stops Docker and so every container,
  and this cannot count containers: Docker's CLI loads plugins from the user's `~/.docker`,
  so it is never run here. The unelevated `machine-apps.py` stops an idle Docker before it
  asks and starts it again after; a request made while Docker runs updates everything else,
  and what it held moves at the next request that finds Docker stopped, inside the window
  too: a PC off at 05:00 has its first pass at boot, with someone at it, and its idle
  retry was refused every time (desktop-ml5f3pj, 2026-12-23 to 25).
- **Git is held while anything of Git's runs** (`git_running`): its installer aborts then,
  so upgrading anyway would fail every night an agent's Git Bash is open. Git goes after
  every other app and the list is read for ten minutes (`GIT_SAMPLES`, `git_stays_busy`),
  since the scheduled jobs' fetches crowd 05:05 and are seconds long; a night still held
  names the image that held it. Nothing of Git's is ever ended.
- **An app only an administrator may update is upgraded by literal id** (`PACKAGED_APPS`),
  since winget lists it as the user's: its installed version is read off the system's own
  `WindowsApps` folder, never from anything the user can write.
- **WSL is measured by its installer's record under `HKLM`** (`wsl_outdated`), since winget
  lists it only for the user it is registered to, and never for SYSTEM.
- **Bounded to fit `TIME_LIMIT`.** No step starts once `APPS_BUDGET` has gone, and what is
  left waits for the next request. Each step may take `UPGRADE_TIMEOUT`, which a slow
  download needs. The budget is sized for a whole machine's backlog, not a list of nine.

**The trade-off, which this cannot close: winget reads its settings from its package's
per-user folder, which the user can write.** Adding a source needs an administrator, and
`--source winget` names the one used, so what a user-level process can change there is
winget's behaviour rather than what it installs. The trust is the winget community
repository and each publisher's signed installer.

## The fourth verb, `clear-pytest-roots`, and what it trusts

Python 3.13 gives a `mkdir(mode=0o700)` an ACL for its creator alone, so a pytest run
from an elevated terminal leaves `%TEMP%\\pytest-of-<user>` owned by Administrators, and
the same user unelevated is refused it: every bare `python -m pytest` there then dies at
its start, and only an administrator can delete it (e1fa1a40). That was a person's
`rmdir` on desktop-ml5f3pj until 2026-12-18. `fix_loop.retire_cleared_paths` asks for this
verb by name while such a row is open; the request still carries nothing.

- **What it deletes is found here, not named by anyone.** Each profile under `USERS`,
  which only an administrator may add to, then `AppData\\Local\\Temp`, every step a plain
  directory, then each entry matching `PYTEST_ROOT` that is a plain directory, owned by
  Administrators or SYSTEM (`ELEVATED_OWNERS`), and untouched for `PYTEST_IDLE`. A root
  the user owns is theirs, and stays.
- **Moved before it is walked.** A rename into `HOME`'s `trash` takes what the name is at
  that instant: a junction swapped in moves as a link and only the link is removed. The
  walk (`purge`) then runs where no unelevated process can write, refuses any path
  outside the trash, and removes a link it meets rather than following it.

**The trade-off, which this cannot close:** the user can swap a profile's `Temp` for a
junction between the look and the rename, sending the rename to whatever folder named
`pytest-of-*` the junction reaches. At worst some other pytest root is deleted, which is
pytest's scratch wherever it is.

## The fifth verb, `defender-exclusions`, and what it trusts

Defender scanning every write under the projects root, uv's interpreters and Docker's WSL
disks held about 15% of an always-on PC's CPU, around the clock (measured 2026-12-22).
The owner wants it broad. Exclusions need an administrator, and a Windows reset, a new PC
or a new tool folder each undo them silently, so this verb keeps them.

- **It is a standing verb** (`Verb.standing`): `cycle` checks it once every
  `DEFENDER_EVERY` with no request, because nothing in it comes from a caller. The
  folders are `DEFENDER_FOLDERS`, relative to each profile under `USERS` (only an
  administrator adds one) whose name `PROFILE_NAME` accepts, every step a plain
  directory; the processes are `DEFENDER_PROCESSES`. All are constants here, and the
  PowerShell line is built from them with every value single-quoted.
- **It only adds.** An exclusion set by hand stays, and so does one this list drops.
- **No Defender is not a failure.** Where `Get-MpPreference` does not answer, another
  antivirus runs, and there is nothing to keep.

**The trade-off, which this cannot close: everything excluded is a folder the user can
write.** Malware a user-level process drops in one is not scanned on write. That is the
owner's choice (2026-12-22), made for the CPU and the battery; a process exclusion by bare
name, such as `python.exe`, skips whatever that name runs from.

## The sixth verb, `scheduler-log`

Task Scheduler keeps its own account of every start, skip and refusal in an event log that
Windows ships switched off. On 2026-12-24 a PC came back from a Windows upgrade and ran no
devkit job for five hours, and nothing on it could say why. Only an administrator may
enable the log, and an upgrade or a new PC starts with it off again, so this is a standing
verb too. Its two argvs are constants, it reads nothing a user can write, and it never
disables the log. Output that does not say `enabled: false` is left alone.

Windows-only by nature; on any other platform `main` says so and exits 0.

Tested in `tests/test_elevated_worker.py`.
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import json
import os
import re
import stat
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace

ROOT = r"C:\ProgramData\devkit"
SPOOL = ROOT + r"\requests"
HOME = ROOT + r"\elevated"
# Where `wsl --update` downloads to, under the admin-only folder. The installer makes it.
SCRATCH = HOME + r"\tmp"
# Installed in the spool, undeletable by the user, so the spool is never empty and so can
# never be turned into a mount point (see the module docstring).
SENTINEL = "spool.keep"
REQUEST_SUFFIX = ".request"
LIMITS_NAME = "rate-limit.json"
LOG_NAME = "worker.log"
# What the fix pass reads: each subject's latest result. `elevated_request.results`.
RESULTS_NAME = "results.json"
# A bound, not a retention policy: the spool is the user's, so what it can make this file
# say must not be able to fill the disk.
LOG_BYTES = 256 * 1024

# The result vocabulary, spelled again in `elevated_request`; a test holds them equal.
HEALTHY = "healthy"
RECOVERED = "recovered"
REFUSED = "refused"
FAILED = "failed"
# The subject of a result about the worker itself rather than a verb.
WORKER = "worker"

SYSTEM32 = r"C:\Windows\System32"
SC = SYSTEM32 + r"\sc.exe"
TASKKILL = SYSTEM32 + r"\taskkill.exe"
WSL = SYSTEM32 + r"\wsl.exe"
REG = SYSTEM32 + r"\reg.exe"
# What every child runs with. Not an inherited environment, for the module docstring's
# reason. Machine constants, plus a `TEMP` an unelevated process cannot write in.
CHILD_ENV = {
    "SystemRoot": r"C:\Windows",
    "windir": r"C:\Windows",
    "SystemDrive": "C:",
    "ProgramData": r"C:\ProgramData",
    "ProgramFiles": r"C:\Program Files",
    "TEMP": SCRATCH,
    "TMP": SCRATCH,
}

# Copied from `docker-maint.py` and `collector_tasks.py`, which this cannot import; a test
# holds these to theirs.
WSL_SERVICE = "WSLService"
WSL_SETTLED = ("RUNNING", "STOPPED")
WSL_SETTLE = 30
WSL_SETTLE_WAIT = 60
WSL_POLL = 2
WSL_ANSWER_TIMEOUT = 60
WSL_UPDATE_TIMEOUT = 600
TIMED_OUT = 124
SERVICE_STATE = re.compile(r"^\s*STATE\s*:\s*\d+\s+(?P<state>\w+)", re.M)

WSL_QUERY = (SC, "query", WSL_SERVICE)
WSL_KILL = (TASKKILL, "/F", "/FI", f"SERVICES eq {WSL_SERVICE}")
WSL_LIST = (WSL, "--list", "--quiet")
WSL_UPDATE = (WSL, "--update")
# Which WSL is installed, off the record its installer keeps under `HKLM`. winget lists WSL
# only for the user it is registered to, and this runs as SYSTEM: from 2026-12-15 every
# request read it as current, while `machine-apps.py`, which is that user, stopped Docker
# for it every night (fleet audit 2026-12-26, two PCs a major behind).
# A registry path, which reads as base64.
WSL_KEY = r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Lxss\MSI"  # pragma: allowlist secret
WSL_INSTALLED = (REG, "query", WSL_KEY, "/v", "Version")
WSL_VERSION = re.compile(r"^\s*Version\s+REG_SZ\s+(\S+)\s*$", re.M)

# How often the verb may run. Ending the service ends every distro and Docker's VM, and a
# service this restart did not cure wants a person rather than another restart.
RESTART_EVERY = 6 * 60 * 60

QUERY_TIMEOUT = 10
KILL_TIMEOUT = 30
# Not `wsl.exe`'s to outlast: `run_step` captures nothing, so a child's child holding a
# pipe open cannot hold a timed-out wait open behind it.
SPAWN_FAILED = -1

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
FILE_ATTRIBUTE_NORMAL = 0x80

# `fleet-authorize` (see the module docstring). Programs by literal path, as above.
PROGRAM_DATA = r"C:\ProgramData"
PROGRAM_FILES = r"C:\Program Files"
GIT = PROGRAM_FILES + r"\Git\cmd\git.exe"
TAILSCALE = PROGRAM_FILES + r"\Tailscale\tailscale.exe"
ICACLS = SYSTEM32 + r"\icacls.exe"
SSH_DIR = PROGRAM_DATA + r"\ssh"
ADMIN_KEYS_NAME = "administrators_authorized_keys"
# `sync-devkit.DEVKIT_REPO`, which this cannot import; a test holds them equal. Public, so
# the fetch needs no credential, and none is offered.
FLEET_ORIGIN = "https://github.com/alexandrec90/devkit.git"
FLEET_REFS = "refs/devkit/fleet/"
FLEET_REPO_NAME = "fleet.git"
# What the keys file held after the last look, for the unelevated `join`:
# `elevated_request.FLEET_SEEN`.
FLEET_SEEN_NAME = "fleet-authorized.json"
FLEET_EVERY = 15 * 60
FETCH_TIMEOUT = 120
ADMINS_SID = "S-1-5-32-544"
SYSTEM_SID = "S-1-5-18"
# git's environment: `CHILD_ENV`, a `HOME` in the admin-only folder so no user config is
# read, and no prompt for a credential nobody may give.
GIT_ENV = {
    **CHILD_ENV,
    "HOME": SCRATCH,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "never",
}
TAILSCALE_STATUS = (TAILSCALE, "status", "--json")
# The blob of an ed25519 public key: its type, length-prefixed, then 32 bytes.
ED25519_BLOB = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
ED25519_BLOB_BYTES = len(ED25519_BLOB) + 32
HOST_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
KEY_COMMENT = re.compile(r"^[\x21-\x7e]{1,128}$")

# `upgrade-machine-apps` (see the module docstring). `machine-apps.py` imports these, so
# the job and the worker read one listing the same way.
WINDOWS_APPS = PROGRAM_FILES + r"\WindowsApps"
WINGET_PACKAGE = "Microsoft.DesktopAppInstaller_"
WINGET_PUBLISHER = "_x64__8wekyb3d8bbwe"
WINGET_NAME = "winget.exe"
TASKLIST = SYSTEM32 + r"\tasklist.exe"
DOCKER_APP = "Docker.DockerDesktop"
WSL_APP = "Microsoft.WSL"
# Which installs a listing names: this worker's, the per-machine ones, and the job's, the
# per-user ones, which elevated winget would put in the wrong profile.
MACHINE_SCOPE = "machine"
USER_SCOPE = "user"
SCOPES = ("", MACHINE_SCOPE, USER_SCOPE)
# Apps whose installer drops the network while it runs, so each goes after every other.
NETWORK_APPS = ("Tailscale.Tailscale", "Cloudflare.Warp")
WINGET_SOURCE = ("--source", "winget")
WINGET_QUIET = ("--disable-interactivity", "--accept-source-agreements")
WINGET_INSTALL = ("--silent", "--accept-package-agreements")
# Lists an app whose installed version winget cannot read (`Unknown`) as behind too.
WINGET_UNKNOWN = ("--include-unknown",)
# What winget's own listing may put in an argv: a version and nothing shaped like a flag,
# and a package id: dotted words, never a leading `-`, nothing a shell or winget parses.
# A version may carry one note in parentheses: Zoom's `7.3.0 (55624)`. It may open with a
# letter, as yt-dlp's FFmpeg does (`N-129398-gbfce5ca571-20261129`: its row was dropped, so
# no night upgraded it or named it), but holds a digit, which a header's word does not.
VERSION_WORDS = (
    r"(?=[A-Za-z.+-]{0,63}[0-9])[0-9A-Za-z][0-9A-Za-z.+-]{0,63}(?: \([0-9A-Za-z .+-]{1,32}\))?"
)
ID_WORD = r"(?=\S{3,128}(?:\s|$))[A-Za-z0-9][A-Za-z0-9+_-]*(?:\.[A-Za-z0-9+_-]+)+"
VERSION_SHAPE = re.compile(rf"^{VERSION_WORDS}$")
ID_SHAPE = re.compile(rf"^{ID_WORD}$")
# A row of winget's table, its cells found from the right (`parse_listing`).
LISTED_ROW = re.compile(
    rf"^(?:.*\s)?(?P<app>{ID_WORD})"
    r"\s+(?P<installed>(?:[<>]\s)?[^\s(<>]\S*(?: \([^()]*\))?)"
    rf"\s+(?P<available>{VERSION_WORDS})(?:\s+(?:winget|msstore))?\s*$"
)
# The name cell and id of a per-machine install winget matches to no package.
UNIDENTIFIED_ROW = re.compile(r"^(?P<name>\S.*?)\s+ARP\\Machine\\\S")
# Where a name's own version starts, which a lookup of the name has to leave out.
NAMED_VERSION = re.compile(r"\s+(?=[v(]?\d+\.|\()")
# The process Docker Desktop's engine runs as. Not Desktop's own image: this file never
# names a Docker program it could start (`tests/test_elevated_worker.py`).
DOCKER_BACKEND = "com.docker.backend.exe"
DOCKER_RUNNING = (TASKLIST, "/FI", f"IMAGENAME eq {DOCKER_BACKEND}", "/FO", "CSV", "/NH")
# Git for Windows' installer aborts while anything of its own runs, and on this workspace
# a Git Bash is nearly always open under an agent (2026-11-23: the upgrade failed until
# orphaned Git Bash loops were ended). Upgrading anyway fails every night; holding is a
# line in the log, and the upgrade lands on the first night nothing of Git's runs.
GIT_APP = "Git.Git"
GIT_IMAGES = frozenset({"bash.exe", "sh.exe", "mintty.exe", "git.exe", "git-bash.exe"})
# How often, and how far apart, the process list is read for a moment free of Git. One
# read held Git on 9 of 10 nights to 2026-12-10: the scheduled jobs fetch every few
# minutes, so a single read nearly always lands on a `git fetch` seconds long. Twelve
# reads over two minutes still held it 7 nights in 8 (2026-12-14), while at midday nothing
# of Git's ran at all: 05:05 is when the scheduled jobs crowd. So Git goes after every
# other app (`plan_apps`), when the jobs have thinned, and is watched for ten minutes.
# Nothing of Git's is ever ended: the holder may be an agent's shell mid-work.
GIT_SAMPLES = 60
GIT_POLL = 10
PROCESSES = (TASKLIST, "/FO", "CSV", "/NH")
# winget's exit codes that are not failures, as the unsigned value Windows returns: no
# newer version after all, and installed but finishing at the next reboot.
WINGET_NO_UPDATE = 0x8A15002B
WINGET_REBOOT_TO_FINISH = 0x8A150109
WINGET_FINE = frozenset({0, WINGET_NO_UPDATE, WINGET_REBOOT_TO_FINISH})
# Windows Installer runs one install at a time, and whose the other one is is not winget's
# to say: Windows Update's, or the one a timed-out step left behind (2026-12-15: Azure
# CLI's outlived its winget, and the OLE DB driver after it failed on this code).
WINGET_INSTALL_BUSY = 0x8A150102
BUSY_TRIES = 5
BUSY_WAIT = 60
# The package's installer must be told a folder, which an unattended run cannot choose.
# With an installed version of `Unknown` -- Battle.net, which updates itself -- winget lists
# the app as behind for ever whatever is installed, so nothing is owed and nothing failed.
WINGET_NEEDS_FOLDER = 0x8A15005F
UNKNOWN_VERSION = "Unknown"
# No installer in the manifest fits what was asked. A manifest naming no `Scope` fits no
# `--scope` at all, so Microsoft.XNARedist's machine install failed every night from
# 2026-12-15: the upgrade is asked again unscoped, where winget keeps the installed scope.
WINGET_NO_INSTALLER = 0x8A150010
# The manifest says `UpgradeBehavior: deny`: this installer will not upgrade one already
# there, and winget refuses, `--uninstall-previous` or not, after the whole download.
WINGET_UPGRADE_DENIED = 0x8A150114
# Such an app moves only by taking the old one off and installing the new (`replace_app`),
# so each is listed by hand with the images that mean someone is using it. Belongs here only
# if its uninstaller, silent and as SYSTEM, leaves the user's settings and projects once it
# has forgotten `USER_PATHS`. An unlisted one fails and says so.
REPLACED = {"Google.AndroidStudio": frozenset({"studio64.exe", "studio.exe"})}
# Each one's own uninstaller, asked to be silent. Never `winget uninstall --silent`: the app
# registers no quiet uninstall, so winget starts it with no argument at all, and as SYSTEM it
# waited for ever on a window nobody can see, the app untouched (2026-12-28). A literal under
# `PROGRAM_FILES`, which only an administrator writes: an app in another folder fails.
UNINSTALL = {
    "Google.AndroidStudio": (PROGRAM_FILES + r"\Android\Android Studio\uninstall.exe", "/S"),
}
# The folders of the user's that its uninstaller finds in the registry and deletes, `(key,
# value)`: the SDK its installer unpacked, and part of `.android`. Silent, it takes its
# default, which is to delete them, and SYSTEM may. It leaves alone what is not named there,
# so `forget_user_paths` deletes these first. Read out of the uninstaller of 2025.2.3, whose
# one other such folder is `$PROFILE\.android`: SYSTEM's own, not the user's.
USER_PATHS = {
    "Google.AndroidStudio": (
        (r"HKLM\SOFTWARE\Android Studio", "SdkPath"),
        (r"HKLM\SOFTWARE\Android Studio", "UserSettingsPath"),
    ),
}
WINGET_NOT_INSTALLED = 0x8A150014
# An NSIS uninstaller copies itself to a temp folder under one of these names and lets its
# first process exit, so it reads as done while files are still going.
UNINSTALLERS = frozenset({"au_.exe", "un_a.exe"})
REMOVE_TIMEOUT = 180
GONE_READS = 12
GONE_POLL = 10
# A replacement started later than this into a run waits for the next one: past the
# uninstall there must be time for two whole downloads, or the app is left missing.
REPLACE_BEFORE = 30 * 60
# winget's settings for the account this runs as, SYSTEM (`install-elevated-worker`), in a
# profile only SYSTEM and administrators write. Its default archive extraction is the
# shell's, which throws 0x80010105 under SYSTEM, so every zip-packaged app failed
# 0x8a15005c (Microsoft.GameInput, 2026-12-15 to 12-18); `tar` extracts it.
WINGET_SETTINGS = (
    SYSTEM32 + r"\config\systemprofile\AppData\Local\Microsoft\WinGet\Settings"
    r"\defaultState\settings.json"
)
# Where winget writes its own logs when run as SYSTEM: its temp folder is the system's,
# never the `TEMP` in `CHILD_ENV`. worker.log keeps only each upgrade's exit code, and the
# cause behind one (`Archive.cpp(48) 80010105`, 2026-12-18) is only here.
WINGET_LOGS = CHILD_ENV["SystemRoot"] + r"\SystemTemp\WinGet\defaultState"
INSTALL_BEHAVIOR = "installBehavior"
ARCHIVE_EXTRACTION = "archiveExtractionMethod"
EXTRACT_BY_TAR = "tar"
APPS_EVERY = 12 * 60 * 60
# Why Docker and WSL wait, as a `held` line ends. A run that says it is owed one more
# inside its window, once Docker is stopped (`Verb.held_by`).
DOCKER_HOLDS = "Docker is running"
LISTING_TIMEOUT = 120
# One upgrade, download included. winget downloads through Delivery Optimization, which
# trickles: Docker's 605 MB took 15.5 minutes on 2026-12-11, and on 2026-12-15 the .NET SDK
# took 9.3 and VS Code had not finished at 10. Ten minutes was the bound for all but Docker,
# and it killed winget and not the installer winget had started, so an app was filed as
# failed while it installed, and its installer blocked the next one (`WINGET_INSTALL_BUSY`).
UPGRADE_TIMEOUT = 30 * 60
# No step starts past this. `LISTINGS` listings, one late step and its timeout stay inside
# the task's time limit (`install-elevated-worker.TIME_LIMIT`), so a run is never killed
# mid-install. An hour: a whole machine is about twenty apps, most a minute or two, and
# a backlog left past it waits `APPS_EVERY` for the next request.
APPS_BUDGET = 60 * 60
# The listings a request reads: the machine's apps, in `unhealthy` and again in `recover`.
LISTINGS = 2
# Each of the two questions a `SUCCESSORS` app costs in both. Short, because the worst run
# has only minutes to spare under the time limit; one that times out waits for a night.
SUCCESSOR_TIMEOUT = 45
# The lookups of installs winget gave no id (`unlisted`): together, and each. One takes
# about a second, and this PC has 13. In both listings, `recover`'s on `APPS_BUDGET`.
LOOKUPS_BUDGET = 60
LOOKUP_TIMEOUT = 20
# Apps Windows installs per user and lets only an administrator update: an MSIX package
# with a service in it. The job's own upgrade is refused (0x80073d28), and winget's machine
# listing names one only once it has been provisioned, so on desktop-b9fc8vp Claude sat at
# 1.40609 under a 19.9903 that nothing could install. By literal id, with the start and end
# of its folder's name under `WINDOWS_APPS`, which only the system writes: that folder says
# which version is here (`packaged_version`), and `install --scope machine` provisions the
# new one for every user.
PACKAGED_APPS = {"Anthropic.Claude": ("Claude_", "_x64__pzs8sxrjxfjjc")}
SHOWN_VERSION = re.compile(r"^\s*Version:\s*(\S+)\s*$", re.M)
# Packages winget publishes one per major, by the id that follows them all: `upgrade` moves
# `OpenJS.NodeJS.18` within 18 and calls it current, so desktop-ml5f3pj sat on an 18 out of
# support for twenty months (2026-12-23). The value starts every such id, a major ending
# it. Compared by version and never by id: winget still said `OpenJS.NodeJS.18` of the
# 26.15.1 that replaced it. Only what replaces its predecessor when installed belongs here:
# a .NET or VC++ runtime of another major sits beside the old one, for programs that need it.
SUCCESSORS = {"OpenJS.NodeJS.LTS": "OpenJS.NodeJS."}

# `clear-pytest-roots` (see the module docstring).
USERS = r"C:\Users"
PROFILE_TEMP = ("AppData", "Local", "Temp")
# pytest's per-user root, `pytest-of-<user>`: a Windows account name has none of these.
PYTEST_ROOT = re.compile(r'^pytest-of-[^\\/:*?"<>|]{1,64}$')
# The owners an elevated or SYSTEM process gives what it makes: Administrators, SYSTEM.
ELEVATED_OWNERS = frozenset({"BA", "SY", ADMINS_SID, SYSTEM_SID})
# A root written to within this is a run that may still be going.
PYTEST_IDLE = 6 * 60 * 60
PYTEST_EVERY = 60 * 60
TRASH_NAME = "trash"
SDDL_OWNER = re.compile(r"^O:(?P<owner>[A-Z]{2}|S-[\d-]+)")
OWNER_SECURITY_INFORMATION = 0x1
SE_FILE_OBJECT = 1
SDDL_REVISION = 1

# `defender-exclusions`: what Defender skips, every entry a constant here.
POWERSHELL = SYSTEM32 + r"\WindowsPowerShell\v1.0\powershell.exe"
DEFENDER_SHELL = (POWERSHELL, "-NoProfile", "-NonInteractive", "-Command")
DEFENDER_MARK = "--devkit-processes--"
DEFENDER_QUERY = (
    *DEFENDER_SHELL,
    f"$p = Get-MpPreference; $p.ExclusionPath; '{DEFENDER_MARK}'; $p.ExclusionProcess",
)
DEFENDER_TIMEOUT = 120
DEFENDER_EVERY = 6 * 60 * 60
# Under each profile: the projects root, devkit's and the agent CLIs' state, and the
# caches and installs their tools write to on every run. `tests/test_defender_coverage.py`
# fails when the projects root or a tool folder devkit writes to falls outside them.
DEFENDER_FOLDERS = (
    ("vs-code",),
    (".devkit",),
    (".claude",),
    (".codex",),
    (".local", "bin"),
    ("AppData", "Local", "uv"),
    ("AppData", "Roaming", "uv"),
    ("AppData", "Local", "pip", "cache"),
    ("AppData", "Local", "npm-cache"),
    ("AppData", "Local", "Docker", "wsl"),
    ("AppData", "Local", "seaweedfs"),
)
DEFENDER_PROCESSES = (
    "uv.exe",
    "uvx.exe",
    "python.exe",
    "pythonw.exe",
    "claude.exe",
    "node.exe",
    "git.exe",
    "weed.exe",
    "dockerd.exe",
    "com.docker.backend.exe",
)
PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,63}$")

# `scheduler-log`: Task Scheduler's own history, off by default in Windows.
WEVTUTIL = SYSTEM32 + r"\wevtutil.exe"
SCHEDULER_LOG = "Microsoft-Windows-TaskScheduler/Operational"
SCHEDULER_LOG_QUERY = (WEVTUTIL, "gl", SCHEDULER_LOG)
SCHEDULER_LOG_ENABLE = (WEVTUTIL, "sl", SCHEDULER_LOG, "/e:true")
SCHEDULER_LOG_OFF = re.compile(r"^enabled:\s*false\s*$", re.M | re.I)
SCHEDULER_LOG_TIMEOUT = 30
SCHEDULER_LOG_EVERY = 6 * 60 * 60


@dataclass(frozen=True)
class Layout:
    """Where the worker reads and writes. `main` builds the only real one, from constants."""

    root: str = ROOT
    spool: str = SPOOL
    home: str = HOME
    ssh: str = SSH_DIR
    users: str = USERS
    winget_settings: str = WINGET_SETTINGS

    @property
    def trash(self) -> str:
        return os.path.join(self.home, TRASH_NAME)

    @property
    def admin_keys(self) -> str:
        return os.path.join(self.ssh, ADMIN_KEYS_NAME)

    @property
    def fleet_repo(self) -> str:
        return os.path.join(self.home, FLEET_REPO_NAME)

    @property
    def fleet_seen(self) -> str:
        return os.path.join(self.home, FLEET_SEEN_NAME)

    @property
    def limits(self) -> str:
        return os.path.join(self.home, LIMITS_NAME)

    @property
    def log(self) -> str:
        return os.path.join(self.home, LOG_NAME)

    @property
    def results(self) -> str:
        return os.path.join(self.home, RESULTS_NAME)


@dataclass(frozen=True)
class Machine:
    """What `cycle` does to the machine, passed in so a test can do none of it."""

    run: Callable[[Sequence[str], int], int]
    query: Callable[[Sequence[str], int], str]
    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    # git under `GIT_ENV`: its stdout, None when it failed. None here is no git at all,
    # which fails `fleet-authorize` closed.
    git: Callable[[Sequence[str], int], str | None] | None = None
    # The path of winget, "" when there is none. None here is no winget at all, which
    # fails `upgrade-machine-apps` closed.
    winget: Callable[[], str] | None = None
    # The installed version of a `PACKAGED_APPS` id, "" when it is not installed.
    packaged: Callable[[str], str] = lambda _app: ""
    # The SDDL owner of a path (`BA`, `SY`, a SID), "" when unreadable: no owner read is no
    # root an elevated run left, which fails `clear-pytest-roots` closed.
    owner: Callable[[str], str] = lambda _path: ""
    # Defender's exclusions as `DEFENDER_QUERY` prints them, "" when it does not answer.
    # None here is no Defender at all, and `defender-exclusions` is then never checked.
    defender: Callable[[], str] | None = None
    # Task Scheduler's log as `SCHEDULER_LOG_QUERY` prints it, "" when it does not answer.
    # None here is no such log, and `scheduler-log` is then never checked.
    scheduler_log: Callable[[], str] | None = None


@dataclass(frozen=True)
class Entry:
    """A spool entry as `lstat` saw it, with nothing followed."""

    name: str
    path: str
    regular: bool
    directory: bool


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    failed: bool = False
    results: dict[str, tuple[str, str]] = field(default_factory=dict)

    def say(self, line: str, failed: bool = False) -> None:
        self.lines.append(line)
        self.failed = self.failed or failed

    def result(self, subject: str, result: str, detail: str) -> None:
        self.results[subject] = (result, detail)

    def absorb(self, other: Report) -> None:
        self.lines += other.lines
        self.failed = self.failed or other.failed
        self.results.update(other.results)


# --- the verb ---------------------------------------------------------------------


def service_state(listing: str) -> str:
    found = SERVICE_STATE.search(listing)
    return found["state"] if found else ""


def wsl_state(machine: Machine) -> str:
    return service_state(machine.query(WSL_QUERY, QUERY_TIMEOUT))


def wsl_unhealthy(machine: Machine) -> str:
    """Why WSL needs recovering, or "" when it does not: `docker-maint.wsl_stuck`. A
    service still `*_PENDING` `WSL_SETTLE` seconds later (a start in progress is not
    stuck), or a `wsl.exe` that does not answer. Neither query needs elevation, each has a
    timeout, and only silence counts: an exit code is WSL answering."""
    state = wsl_state(machine)
    if state.endswith("_PENDING"):
        machine.sleep(WSL_SETTLE)
        state = wsl_state(machine)
        if state.endswith("_PENDING"):
            return f"{WSL_SERVICE} is stuck in {state}"
    if machine.run(WSL_LIST, WSL_ANSWER_TIMEOUT) == TIMED_OUT:
        return f"{WSL_SERVICE} is {state or 'in an unknown state'} and wsl --list does not answer"
    return ""


def wsl_recover(machine: Machine) -> tuple[bool, list[str]]:
    """`(WSL answers afterwards, the lines to log)`: `docker-maint.elevated_recover`. End
    the service, wait for it to settle, then finish the WSL update while it is fresh, so
    Windows Update has no install left to retry and hang on. The update's own exit code
    does not decide it: offline, that fails, and WSL is still recovered."""
    lines = [f"taskkill exited {machine.run(WSL_KILL, KILL_TIMEOUT)}"]
    state = ""
    for _ in range(WSL_SETTLE_WAIT // WSL_POLL):
        state = wsl_state(machine)
        if state in WSL_SETTLED:
            break
        machine.sleep(WSL_POLL)
    lines.append(f"{WSL_SERVICE} after the kill: {state or 'unknown'}")
    lines.append(f"wsl --update exited {machine.run(WSL_UPDATE, WSL_UPDATE_TIMEOUT)}")
    answered = machine.run(WSL_LIST, WSL_ANSWER_TIMEOUT)
    lines.append(f"wsl --list exited {answered}")
    return answered not in (TIMED_OUT, SPAWN_FAILED), lines


# --- the second verb: peers' SSH keys ---------------------------------------------


def ed25519_key(text: object) -> str:
    """`ssh-ed25519 <base64>` of `text` when it is exactly one bare ed25519 public key --
    one line, no options prefix, at most a comment after it, the blob decoding to that
    key type -- and "" for anything else."""
    if not isinstance(text, str) or any(c in text for c in "\r\n\t\0"):
        return ""
    parts = text.split(" ")
    if len(parts) not in (2, 3) or parts[0] != "ssh-ed25519":
        return ""
    if len(parts) == 3 and not KEY_COMMENT.match(parts[2]):
        return ""
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError):
        return ""
    if len(blob) != ED25519_BLOB_BYTES or not blob.startswith(ED25519_BLOB):
        return ""
    return f"ssh-ed25519 {parts[1]}"


def fleet_records(listing: str) -> dict[str, tuple[str, str]]:
    """`{host: (key, address)}` from `for-each-ref` output of `fleet_list`: each ref's
    first JSON line, kept only when it names its own ref's host. The key and address are
    still claims here; `admitted` decides."""
    parts = listing.split("\0")
    found: dict[str, tuple[str, str]] = {}
    for at in range(0, len(parts) - 1, 2):
        name, body = parts[at].strip(), parts[at + 1]
        host = name.removeprefix(FLEET_REFS)
        if host == name or not HOST_NAME.match(host):
            continue
        line = next((ln for ln in body.splitlines() if ln.strip().startswith("{")), "")
        try:
            raw = json.loads(line) if line else None
        except ValueError:
            continue
        if isinstance(raw, dict) and raw.get("host") == host:
            key, address = raw.get("key"), raw.get("address")
            if isinstance(key, str) and isinstance(address, str):
                found[host] = (key, address)
    return found


def tailnet_peers(status: str) -> dict[str, frozenset[str]]:
    """`{host: its tailnet addresses}` for each peer in `tailscale status --json`, this
    machine (`Self`) left out, the host spelled as `fleet_ssh` publishes it."""
    try:
        loaded = json.loads(status)
    except ValueError:
        return {}
    peers = loaded.get("Peer") if isinstance(loaded, dict) else None
    found: dict[str, frozenset[str]] = {}
    for peer in peers.values() if isinstance(peers, dict) else ():
        if not isinstance(peer, dict) or not isinstance(peer.get("HostName"), str):
            continue
        host = peer["HostName"].strip().lower().split(".")[0]
        addresses = peer.get("TailscaleIPs")
        if HOST_NAME.match(host) and isinstance(addresses, list):
            found[host] = frozenset(a for a in addresses if isinstance(a, str))
    return found


def admitted(
    records: dict[str, tuple[str, str]], peers: dict[str, frozenset[str]]
) -> tuple[dict[str, str], dict[str, str]]:
    """`({host: key}, {host: why refused})`: a record counts only for a current tailnet
    peer at the address it claims, with a bare ed25519 key."""
    keys: dict[str, str] = {}
    refused: dict[str, str] = {}
    for host, (claimed, address) in sorted(records.items()):
        if host not in peers:
            refused[host] = "not a peer on this tailnet"
        elif not address or address not in peers[host]:
            refused[host] = "claims an address Tailscale does not give it"
        elif not (key := ed25519_key(claimed)):
            refused[host] = "its key is not one bare ssh-ed25519 key"
        else:
            keys[host] = key
    return keys, refused


def held_keys(text: str) -> frozenset[str]:
    """`type base64` of every key line in an authorized_keys file, options or not."""
    found = set()
    for line in text.splitlines():
        tokens = line.split()
        for at, token in enumerate(tokens[:-1]):
            if token.startswith(("ssh-", "ecdsa-", "sk-")):
                found.add(f"{token} {tokens[at + 1]}")
                break
    return frozenset(found)


def read_text(path: str) -> str:
    """The file's text, "" when it does not exist; any other failure raises."""
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""


@dataclass(frozen=True)
class FleetPlan:
    """What `fleet-authorize` would add, what it refused, and what stopped it looking."""

    missing: dict[str, str] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)
    held: frozenset[str] = frozenset()
    error: str = ""
    records: dict[str, tuple[str, str]] = field(default_factory=dict)


def fleet_plan(machine: Machine, layout: Layout) -> FleetPlan:
    """Fetch the records, ask Tailscale, read the keys file: `FleetPlan`. Writes nothing
    but the bare repository under `HOME` the fetch fills."""
    git = machine.git
    if git is None:
        return FleetPlan(error="no git to fetch the fleet's records with")
    repo = layout.fleet_repo
    if (
        not os.path.isdir(repo)
        and git((GIT, "init", "--quiet", "--bare", repo), QUERY_TIMEOUT) is None
    ):
        return FleetPlan(error="its record store could not be made")
    spec = f"+{FLEET_REFS}*:{FLEET_REFS}*"
    fetch = (GIT, "--git-dir", repo, "fetch", "--quiet", "--prune", "--no-tags", FLEET_ORIGIN, spec)
    if git(fetch, FETCH_TIMEOUT) is None:
        return FleetPlan(error="devkit's origin could not be fetched")
    form = "--format=%(refname)%00%(contents:body)%00"
    listing = git((GIT, "--git-dir", repo, "for-each-ref", form, FLEET_REFS), QUERY_TIMEOUT)
    if listing is None:
        return FleetPlan(error="the fetched records could not be listed")
    peers = tailnet_peers(machine.query(TAILSCALE_STATUS, QUERY_TIMEOUT))
    if not peers:
        return FleetPlan(error="Tailscale names no peer")
    records = fleet_records(listing)
    keys, refused = admitted(records, peers)
    try:
        held = held_keys(read_text(layout.admin_keys))
    except OSError:
        return FleetPlan(error=f"{ADMIN_KEYS_NAME} could not be read")
    missing = {host: key for host, key in keys.items() if key not in held}
    return FleetPlan(missing, refused, held, records=records)


def write_seen(layout: Layout, plan: FleetPlan, held: frozenset[str]) -> None:
    """What the keys file holds and which records were refused, the record as claimed, so
    the unelevated `join` asks again only once a refused record has changed."""
    refused = {
        host: {
            "key": plan.records.get(host, ("", ""))[0][:200],
            "address": plan.records.get(host, ("", ""))[1][:64],
            "why": why,
        }
        for host, why in plan.refused.items()
    }
    write_json(layout.fleet_seen, {"keys": sorted(held), "refused": refused})


def fleet_unhealthy(machine: Machine, layout: Layout) -> str:
    """Why keys are owed, or "" when every admitted peer's key is there. Stable words: the
    pass files a failure by them. A refused record alone owes nothing: it is logged when a
    key is added, and `admitted` will not change its mind for another request."""
    plan = fleet_plan(machine, layout)
    if plan.error:
        return f"the fleet's keys could not be checked: {plan.error}"
    if plan.missing:
        return f"a fleet peer's SSH key is missing from {ADMIN_KEYS_NAME}"
    write_seen(layout, plan, plan.held)
    return ""


def fleet_recover(machine: Machine, layout: Layout) -> tuple[bool, list[str]]:
    """Append each admitted peer's missing key, never removing one; `(all added, lines)`.
    A file this makes gets sshd's ACL, Administrators and SYSTEM alone."""
    plan = fleet_plan(machine, layout)
    lines = [f"refused {host}: {why}" for host, why in plan.refused.items()]
    if plan.error:
        return False, [*lines, plan.error]
    if not plan.missing:
        write_seen(layout, plan, plan.held)
        return True, [*lines, "nothing to add"]
    path = layout.admin_keys
    existed = os.path.isfile(path)
    try:
        text = read_text(path)
        head = "" if not text or text.endswith("\n") else "\r\n"
        added = "".join(f"{key} devkit-fleet:{host}\r\n" for host, key in plan.missing.items())
        with open(path, "a", encoding="utf-8", newline="") as handle:
            handle.write(head + added)
    except OSError as exc:
        return False, [*lines, f"{ADMIN_KEYS_NAME} could not be appended to: {exc}"]
    lines.append(f"added {', '.join(plan.missing)}")
    secured = True
    if not existed:
        acl = (
            ICACLS,
            path,
            "/inheritance:r",
            "/grant",
            f"*{ADMINS_SID}:F",
            "/grant",
            f"*{SYSTEM_SID}:F",
        )
        code = machine.run(acl, QUERY_TIMEOUT)
        secured = code == 0
        lines.append(f"icacls exited {code}")
    write_seen(layout, plan, plan.held | frozenset(plan.missing.values()))
    return secured, lines


# --- the third verb: per-machine apps ----------------------------------------------


def dotted(version: str) -> tuple[int, ...] | None:
    """`version` as numbers, trailing zeros dropped so `1.2` is `1.2.0.0`; None when any
    part of it is not a number."""
    parts = version.split(".")
    if not version or not all(part.isdigit() for part in parts):
        return None
    numbers = [int(part) for part in parts]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def folder_version(name: str, package: str, publisher: str) -> str:
    """The version in a package folder's name, "" when the folder is not that package's."""
    if not (name.startswith(package) and name.endswith(publisher)):
        return ""
    middle = name[len(package) : -len(publisher)]
    return middle if dotted(middle) is not None else ""


def winget_version(name: str) -> tuple[int, ...] | None:
    """The version in an App Installer package folder's name, or None when it is not one."""
    version = folder_version(name, WINGET_PACKAGE, WINGET_PUBLISHER)
    return tuple(int(part) for part in version.split(".")) if version else None


def packaged_version(app: str, apps: str = WINDOWS_APPS) -> str:
    """The newest version of a `PACKAGED_APPS` id with a folder under `apps`, "" when there
    is none. A folder that is a link does not count, as in `find_winget`."""
    package, publisher = PACKAGED_APPS[app]
    try:
        names = os.listdir(apps)
    except OSError:
        return ""
    found = [
        version
        for name in names
        if (version := folder_version(name, package, publisher))
        and plain_directory(os.path.join(apps, name))
    ]
    return max(found, key=lambda version: dotted(version) or (), default="")


def find_winget(apps: str = WINDOWS_APPS) -> str:
    """The newest App Installer's `winget.exe` under `apps`, "" when there is none. A
    folder or file that is a link does not count: nothing here is followed."""
    try:
        names = os.listdir(apps)
    except OSError:
        return ""
    found = []
    for name in names:
        version = winget_version(name)
        folder = os.path.join(apps, name)
        if version is None or not plain_directory(folder):
            continue
        exe = os.path.join(folder, WINGET_NAME)
        try:
            info = os.lstat(exe)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and not is_reparse(info):
            found.append((version, exe))
    return max(found)[1] if found else ""


def listing_argv(winget: str, scope: str = "") -> tuple[str, ...]:
    """winget's upgrade listing: every scope, or the one `scope` names (`SCOPES`)."""
    if scope not in SCOPES:
        raise ValueError(f"not a winget scope: {scope!r}")
    scoped = ("--scope", scope) if scope else ()
    return (winget, "upgrade", *scoped, *WINGET_UNKNOWN, *WINGET_SOURCE, *WINGET_QUIET)


def upgrade_argv(winget: str, app: str, version: str, scope: str = "") -> tuple[str, ...]:
    """One app to one version, in `scope` when one is named. `app` passed `ID_SHAPE` and
    `version` `VERSION_SHAPE` when the listing was read; both are checked again here,
    since this is the argv."""
    if not ID_SHAPE.match(app) or not VERSION_SHAPE.match(version) or scope not in SCOPES:
        raise ValueError(f"not an upgrade this may run: {app!r} {version!r} {scope!r}")
    scoped = ("--scope", scope) if scope else ()
    # `upgrade` moves what this account has installed, and a `PACKAGED_APPS` one is another
    # user's: `install` is what provisions it for everyone. A `SUCCESSORS` one is not
    # installed under its own id at all.
    installs = app in SUCCESSORS or (scope == MACHINE_SCOPE and app in PACKAGED_APPS)
    act = "install" if installs else "upgrade"
    return (
        winget,
        act,
        "--id",
        app,
        "--exact",
        "--version",
        version,
        *scoped,
        *WINGET_SOURCE,
        *WINGET_INSTALL,
        *WINGET_QUIET,
    )


def replaced_argv(winget: str, act: str, app: str, version: str = "") -> tuple[str, ...]:
    """`list` or `install` of one `REPLACED` app's per-machine copy. Taking it off is
    `UNINSTALL`'s."""
    if app not in REPLACED or act not in ("list", "install"):
        raise ValueError(f"not a replacement this may run: {act!r} {app!r}")
    if act == "install" and not VERSION_SHAPE.match(version):
        raise ValueError(f"not a version: {version!r}")
    named = (winget, act, "--id", app, "--exact", "--scope", MACHINE_SCOPE, *WINGET_SOURCE)
    pinned = ("--version", version, *WINGET_INSTALL) if act == "install" else ()
    return (*named, *pinned, *WINGET_QUIET)


def show_argv(winget: str, app: str) -> tuple[str, ...]:
    """winget's description of WSL, or of one `PACKAGED_APPS` or `SUCCESSORS` id: the newest
    version it can install."""
    if app != WSL_APP and app not in PACKAGED_APPS and app not in SUCCESSORS:
        raise ValueError(f"not a packaged app or a successor: {app!r}")
    return (winget, "show", "--id", app, "--exact", *WINGET_SOURCE, *WINGET_QUIET)


def installed_argv(winget: str, app: str) -> tuple[str, ...]:
    """winget's list of the per-machine installs whose id a `SUCCESSORS` app follows."""
    scope = ("--scope", MACHINE_SCOPE)
    return (winget, "list", "--id", SUCCESSORS[app], *scope, *WINGET_SOURCE, *WINGET_QUIET)


def one_major(app: str) -> re.Pattern[str]:
    """What matches an id of one major that `app` follows, and nothing longer."""
    return re.compile(rf"(?<!\S){re.escape(SUCCESSORS[app])}\d+(?!\S)")


def with_successors(plan: AppsPlan, query: Callable[[Sequence[str], int], str]) -> AppsPlan:
    """`plan` with each `SUCCESSORS` app this machine has under a one-major id at an older
    version, in place of any upgrade within that major. Shared with `machine-apps.py`."""
    upgrades = list(plan.upgrades)
    for app in SUCCESSORS:
        if any(listed == app for listed, _old, _new in upgrades):
            continue
        major = one_major(app)
        listing = query(installed_argv(plan.winget, app), SUCCESSOR_TIMEOUT)
        found = re.search(rf"{major.pattern}\s+(\S+)", listing or "")
        here = dotted(found[1]) if found else None
        if found is None or here is None:
            continue
        shown = SHOWN_VERSION.search(query(show_argv(plan.winget, app), SUCCESSOR_TIMEOUT) or "")
        newest = dotted(shown[1]) if shown else None
        if shown is None or newest is None or newest <= here:
            continue
        upgrades = [row for row in upgrades if not major.fullmatch(row[0])]
        upgrades.insert(0, (app, found[1], shown[1]))
    return replace(plan, upgrades=tuple(upgrades))


def packaged_behind(
    machine: Machine, winget: str, listed: Sequence[str]
) -> tuple[tuple[str, str, str], ...]:
    """`(app, installed, available)` for each installed `PACKAGED_APPS` id older than
    winget's newest, bar those already `listed`. One winget will not describe is not here."""
    found = []
    for app in PACKAGED_APPS:
        installed = machine.packaged(app)
        if app in listed or not installed:
            continue
        shown_version = SHOWN_VERSION.search(machine.query(show_argv(winget, app), LISTING_TIMEOUT))
        available = shown_version[1] if shown_version else ""
        newest, here = dotted(available), dotted(installed)
        if newest is not None and here is not None and here < newest:
            found.append((app, installed, available))
    return tuple(found)


def parse_listing(listing: str) -> dict[str, tuple[str, str]]:
    """`{app: (installed, available)}` for every row of `winget upgrade`'s table, in its
    order. Read from the right (`LISTED_ROW`), since a name may be any width and hold
    spaces: the source when there is one, the available version, the installed one -- a
    range (`< 3.14.7`) or a note (`7.1.9 (48550)`) kept whole -- then the id. A row whose
    id or available version is not shaped like one (a header, a footer, a cell winget cut
    short with an ellipsis) is no row."""
    found: dict[str, tuple[str, str]] = {}
    for line in re.split(r"[\r\n]+", listing or ""):
        row = LISTED_ROW.match(line)
        if row and row["app"] not in found:
            installed = re.sub(r"^([<>])\s", r"\1", row["installed"])
            found[row["app"]] = (installed, row["available"])
    return found


def inventory_argv(winget: str) -> tuple[str, ...]:
    """Everything installed per machine, the installs winget matches to no package too."""
    return (winget, "list", "--scope", MACHINE_SCOPE, *WINGET_QUIET)


def named_argv(winget: str, name: str) -> tuple[str, ...]:
    """What winget's catalogue has for the per-machine install called `name`, a name read
    from `HKLM` by `unidentified`, which refuses one that could read as a flag."""
    scope = ("--scope", MACHINE_SCOPE)
    return (winget, "list", "--name", name, *scope, *WINGET_SOURCE, *WINGET_QUIET)


def unidentified(inventory: str) -> list[str]:
    """The names, each without its version, of the installs in `inventory_argv`'s table that
    winget matched to no package. One it cut short with an ellipsis finds nothing."""
    names = []
    for line in re.split(r"[\r\n]+", inventory or ""):
        row = UNIDENTIFIED_ROW.match(line)
        name = NAMED_VERSION.split(row["name"], maxsplit=1)[0] if row else ""
        if name and name[0].isalnum() and "\N{HORIZONTAL ELLIPSIS}" not in name:
            names.append(name)
    return list(dict.fromkeys(names))


def unlisted(machine: Machine, winget: str) -> str:
    """Rows, as `parse_listing` reads them, for the apps behind that the upgrade listing
    leaves out: under SYSTEM winget listed an old qBittorrent by its registry key alone, so
    each such install is looked up by name. No lookup starts past `LOOKUPS_BUDGET`."""
    until = machine.now() + LOOKUPS_BUDGET
    rows = []
    for name in unidentified(machine.query(inventory_argv(winget), LOOKUP_TIMEOUT)):
        if machine.now() >= until:
            break
        answer = machine.query(named_argv(winget, name), LOOKUP_TIMEOUT)
        # Without that column every install found is current, and a row's cells are others.
        if "Available" in answer:
            rows += [
                f"{app} {installed} {available}"
                for app, (installed, available) in parse_listing(answer).items()
                if VERSION_SHAPE.match(installed)
            ]
    return "\n".join(rows)


def parse_upgrades(listing: str, apps: Sequence[str]) -> dict[str, tuple[str, str]]:
    """`parse_listing` for `apps` alone, each matched by its whole id."""
    return {app: found for app, found in parse_listing(listing).items() if app in apps}


@dataclass(frozen=True)
class AppsPlan:
    """What `upgrade-machine-apps` would do: `(app, installed, available)` to upgrade,
    the same with why for each held back, whether WSL is behind, and what stopped it."""

    winget: str = ""
    upgrades: tuple[tuple[str, str, str], ...] = ()
    held: tuple[tuple[str, str, str, str], ...] = ()
    wsl_behind: bool = False
    error: str = ""


def wsl_installed(machine: Machine) -> str:
    """The version of WSL on this PC, "" where its installer left no record of one."""
    found = WSL_VERSION.search(machine.query(WSL_INSTALLED, QUERY_TIMEOUT))
    return found[1] if found else ""


def wsl_outdated(machine: Machine, winget: str) -> bool:
    """Whether winget has a newer WSL than the one installed; False when either is unread."""
    here = dotted(wsl_installed(machine))
    if here is None:
        return False
    shown = SHOWN_VERSION.search(machine.query(show_argv(winget, WSL_APP), LISTING_TIMEOUT))
    newest = dotted(shown[1]) if shown else None
    return newest is not None and here < newest


def plan_apps(listing: str, winget: str = "", leave: Sequence[str] = ()) -> AppsPlan:
    """Every app `listing` names as behind, bar WSL (`wsl --update`'s) and `leave`, with
    `NETWORK_APPS` last. Shared with `machine-apps.py`, which plans the per-user apps from
    the same words."""
    behind = parse_listing(listing)
    skip = {WSL_APP, *leave}
    upgrades = [
        (app, installed, available)
        for app, (installed, available) in behind.items()
        if app not in skip and installed != available
    ]
    # Git after the rest (`GIT_SAMPLES`), and what cuts the network after everything.
    upgrades.sort(key=lambda row: (row[0] in NETWORK_APPS, row[0] == GIT_APP))
    installed_wsl, newest_wsl = behind.get(WSL_APP, ("", ""))
    return AppsPlan(winget, tuple(upgrades), (), installed_wsl != newest_wsl)


def apps_plan(machine: Machine) -> AppsPlan:
    """Find winget and read its listing: `plan_apps` over the per-machine apps, those the
    listing leaves out among them (`unlisted`), WSL by its own record
    (`wsl_outdated`), and `packaged_behind` first, ahead of what has to go last. Writes
    nothing."""
    winget = machine.winget() if machine.winget is not None else ""
    if not winget:
        return AppsPlan(error="no winget under the system's WindowsApps folder")
    listing = machine.query(listing_argv(winget, MACHINE_SCOPE), LISTING_TIMEOUT)
    if not listing.strip():
        return AppsPlan(winget, error="winget's listing came back empty")
    listing += "\n" + unlisted(machine, winget)
    plan = with_successors(plan_apps(listing, winget), machine.query)
    packaged = packaged_behind(machine, winget, [app for app, _old, _new in plan.upgrades])
    return replace(
        plan, upgrades=packaged + plan.upgrades, wsl_behind=wsl_outdated(machine, winget)
    )


def git_holder(machine: Machine) -> str:
    """The image of a process Git's installer would abort on, "" when none is up: one in
    `GIT_IMAGES`, whoever's it is (WSL's `bash.exe` too, which costs a night, not a
    failure). A `tasklist` that does not answer reads as held, and says so."""
    return holder_among(machine, GIT_IMAGES)


def holder_among(machine: Machine, images: frozenset[str]) -> str:
    """The first of `images` running now, "" when none is, and a `tasklist` that does not
    answer named as the holder."""
    listing = machine.query(PROCESSES, QUERY_TIMEOUT)
    if not listing.strip():
        return "the process list, which did not answer"
    for line in listing.splitlines():
        image = line.split(",", 1)[0].strip().strip('"').lower()
        if image in images:
            return image
    return ""


def git_running(machine: Machine) -> bool:
    """Whether `git_holder` names anything."""
    return bool(git_holder(machine))


def git_stays_busy(machine: Machine) -> str:
    """What held Git on the last of `GIT_SAMPLES` reads `GIT_POLL` apart, or "" at the
    first read that found nothing of Git's: that moment is the one the upgrade takes.
    Bounded by count, not clock."""
    holder = ""
    for sample in range(GIT_SAMPLES):
        holder = git_holder(machine)
        if not holder:
            return ""
        if sample < GIT_SAMPLES - 1:
            machine.sleep(GIT_POLL)
    return holder


def docker_running(machine: Machine) -> bool:
    """Whether Docker's engine is up. A `tasklist` that does not answer reads as running:
    not knowing is the one state where stopping it is a guess."""
    listing = machine.query(DOCKER_RUNNING, QUERY_TIMEOUT)
    return not listing.strip() or DOCKER_BACKEND.lower() in listing.lower()


def apps_unhealthy(machine: Machine, _layout: Layout) -> str:
    """Why apps need upgrading, or "" when no per-machine app is behind and WSL is
    current. Stable words: the pass files a failure by them."""
    plan = apps_plan(machine)
    if plan.error:
        return f"the machine's apps could not be checked: {plan.error}"
    if plan.upgrades or plan.wsl_behind:
        return "a machine app is behind"
    return ""


def extract_by_tar(path: str) -> str:
    """Set winget's archive extraction in the settings at `path` to `tar`, keeping every
    other setting: "" once it says so, else why it could not. A file that is not a JSON
    object is no settings winget reads, so it is replaced."""
    try:
        with open(path, encoding="utf-8") as handle:
            settings = json.load(handle)
    except (FileNotFoundError, ValueError):
        settings = {}
    except OSError as error:
        return f"winget's settings could not be read: {error}"
    if not isinstance(settings, dict):
        settings = {}
    behavior = settings.get(INSTALL_BEHAVIOR)
    if not isinstance(behavior, dict):
        behavior = {}
    if behavior.get(ARCHIVE_EXTRACTION) == EXTRACT_BY_TAR:
        return ""
    settings[INSTALL_BEHAVIOR] = {**behavior, ARCHIVE_EXTRACTION: EXTRACT_BY_TAR}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, settings)
    except OSError as error:
        return f"winget's settings could not be written: {error}"
    return ""


def apps_recover(machine: Machine, layout: Layout) -> tuple[bool, list[str]]:
    """Upgrade each app the plan names, then WSL, inside `APPS_BUDGET`; `(none failed,
    lines)`. Held back is not failed: a busy Docker or Git and an exhausted budget are
    each waiting for another night, and so is an app `in_use`."""
    started = machine.now()
    plan = apps_plan(machine)
    if plan.error:
        return False, [plan.error]
    lines = [f"held {app} {old} -> {new}: {why}" for app, old, new, why in plan.held]
    # Not a failure by itself: only an archive-packaged app needs it, and that app's
    # upgrade then fails and says so.
    unset = extract_by_tar(layout.winget_settings)
    if unset:
        lines.append(unset)
    busy_apps = apps_busy(machine, plan)
    ok = True
    for app, old, new in plan.upgrades:
        why = busy_apps.get(app) or out_of_time(machine, started) or in_use(machine, app, started)
        if why:
            lines.append(f"held {app} {old} -> {new}: {why}")
            continue
        move = replace_app if app in REPLACED else upgrade_app
        fine, line = move(machine, plan.winget, app, old, new)
        ok = ok and fine
        lines.append(line)
    if plan.wsl_behind:
        fine, line = update_wsl(machine, busy_apps.get(DOCKER_APP) or out_of_time(machine, started))
        ok = ok and fine
        lines.append(line)
    return ok, lines


def in_use(machine: Machine, app: str, started: float) -> str:
    """Why `app` must wait now that its turn has come, "" when it may go. Git is asked only
    here, after every other app: see `GIT_SAMPLES`."""
    if app == GIT_APP:
        holder = git_stays_busy(machine)
        return f"{holder} ran for {GIT_SAMPLES * GIT_POLL // 60} minutes" if holder else ""
    return replace_waits(machine, app, started) if app in REPLACED else ""


def apps_busy(machine: Machine, plan: AppsPlan) -> dict[str, str]:
    """Why each app the plan would move must wait, by app: a running Docker, which holds
    WSL too, under `DOCKER_APP`. Asked only when the plan touches either. Git is asked in
    `apps_recover`, when its turn comes."""
    names = {app for app, _old, _new in plan.upgrades}
    busy: dict[str, str] = {}
    if (DOCKER_APP in names or plan.wsl_behind) and docker_running(machine):
        busy[DOCKER_APP] = DOCKER_HOLDS
    return busy


def update_wsl(machine: Machine, held: str) -> tuple[bool, str]:
    """`wsl --update` unless `held` says why not: `(not failed, the line saying so)`. An
    update that exits 0 and leaves the version where it was has failed: Docker was stopped
    for it, and would be again every night."""
    if held:
        return True, f"held {WSL_APP}: {held}"
    before = wsl_installed(machine)
    code = machine.run(WSL_UPDATE, WSL_UPDATE_TIMEOUT)
    after = wsl_installed(machine)
    if code != 0 or after == before:
        why = f"wsl --update exited {code}" + (", version unmoved" if code == 0 else "")
        return False, f"FAILED ({why}) {WSL_APP} {before}"
    return True, f"upgraded {WSL_APP} {before} -> {after}"


def out_of_time(machine: Machine, started: float) -> str:
    """Why no further step starts, or "" while `APPS_BUDGET` has room."""
    if machine.now() - started > APPS_BUDGET:
        return "out of time, left for the next request"
    return ""


def run_upgrade(machine: Machine, argv: Sequence[str]) -> int:
    """`argv`'s exit code, asked again up to `BUSY_TRIES` times while another install holds
    Windows Installer (`WINGET_INSTALL_BUSY`)."""
    code = machine.run(argv, UPGRADE_TIMEOUT)
    for _again in range(BUSY_TRIES - 1):
        if code & 0xFFFFFFFF != WINGET_INSTALL_BUSY:
            break
        machine.sleep(BUSY_WAIT)
        code = machine.run(argv, UPGRADE_TIMEOUT)
    return code


def upgrade_app(machine: Machine, winget: str, app: str, old: str, new: str) -> tuple[bool, str]:
    """Run one pinned per-machine upgrade: `(it went fine, the line saying so)`."""
    code = run_upgrade(machine, upgrade_argv(winget, app, new, MACHINE_SCOPE))
    if code & 0xFFFFFFFF == WINGET_NO_INSTALLER and app not in PACKAGED_APPS:
        # A `PACKAGED_APPS` one is installed, never upgraded, so it has no unscoped retry.
        code = run_upgrade(machine, upgrade_argv(winget, app, new))
    if code == TIMED_OUT:
        minutes = UPGRADE_TIMEOUT // 60
        return False, f"FAILED (timed out after {minutes} minutes) {app} {old} -> {new}"
    # Masked: Windows hands back a DWORD, which some Pythons read as signed.
    exit_code = code & 0xFFFFFFFF
    if exit_code == WINGET_NEEDS_FOLDER and old == UNKNOWN_VERSION:
        return True, f"skipped {app}: its installer must be told a folder, so it updates itself"
    fine = exit_code in WINGET_FINE
    why = ", its installer refuses upgrades: see REPLACED" * (exit_code == WINGET_UPGRADE_DENIED)
    said = "upgraded" if fine else f"FAILED (exit {exit_code:#x}{why})"
    return fine, f"{said} {app} {old} -> {new}"


def replace_waits(machine: Machine, app: str, started: float) -> str:
    """Why a `REPLACED` app is left alone this run, "" when it may go: someone has it open,
    or too little of the run is left to be sure of putting it back."""
    if machine.now() - started > REPLACE_BEFORE:
        return "too late in this run to take it off and install it again"
    holder = holder_among(machine, REPLACED[app])
    return f"{holder} is running" if holder else ""


def taken_off(machine: Machine, winget: str, app: str) -> bool:
    """Whether winget no longer lists `app` and no uninstaller is still at work, read
    `GONE_READS` times. An uninstaller that outlasts them does not count against an app
    already off the list: putting it back is owed either way."""
    gone = False
    for read in range(GONE_READS):
        code = machine.run(replaced_argv(winget, "list", app), LOOKUP_TIMEOUT)
        gone = code & 0xFFFFFFFF == WINGET_NOT_INSTALLED
        if gone and not holder_among(machine, UNINSTALLERS):
            return True
        if read < GONE_READS - 1:
            machine.sleep(GONE_POLL)
    return gone


def forget_user_paths(machine: Machine, app: str) -> str:
    """Delete `app`'s `USER_PATHS`: the first value not seen to be gone, "" when all are. The
    whole key is read back, since it holds more than these: no answer is not an absence."""
    for key, value in USER_PATHS[app]:
        machine.run((REG, "delete", key, "/v", value, "/f"), QUERY_TIMEOUT)
        left = machine.query((REG, "query", key), QUERY_TIMEOUT)
        if not left.strip() or value.lower() in left.lower().split():
            return value
    return ""


def replace_app(machine: Machine, winget: str, app: str, old: str, new: str) -> tuple[bool, str]:
    """Take a `REPLACED` app off and install `new`: `(it went fine, the line saying so)`.
    The install is tried twice, and one that still fails says the app is gone, since
    winget's listing, which names only what is installed, will never bring it up again."""
    moved = f"{app} {old} -> {new}"
    kept = forget_user_paths(machine, app)
    if kept:
        why = f"its uninstaller may delete the user's files: {kept} is still in the registry"
        return False, f"FAILED ({why}) {moved}"
    removed = machine.run(UNINSTALL[app], REMOVE_TIMEOUT) & 0xFFFFFFFF
    if not taken_off(machine, winget, app):
        return False, f"FAILED (exit {removed:#x} taking the old one off, still there) {moved}"
    argv = replaced_argv(winget, "install", app, new)
    code = 0
    for _again in range(2):
        code = run_upgrade(machine, argv) & 0xFFFFFFFF
        if code == WINGET_NO_INSTALLER:  # no `Scope` in the manifest: see there
            scope = argv.index("--scope")
            argv = argv[:scope] + argv[scope + 2 :]
            code = run_upgrade(machine, argv) & 0xFFFFFFFF
        if code in WINGET_FINE:
            return True, f"upgraded {moved}"
    return False, f"FAILED (exit {code:#x}, the old one is off: install {app} again) {moved}"


# --- the fourth verb: pytest roots an elevated run left -----------------------------


def sddl_owner(sddl: str) -> str:
    """The owner of an SDDL string (`BA`, `SY`, `S-1-5-...`); "" when it names none."""
    found = SDDL_OWNER.match(sddl)
    return found["owner"] if found else ""


def stranded_roots(machine: Machine, layout: Layout) -> list[str]:
    """Each `pytest-of-*` directly in a profile's `Temp` that an elevated process owns and
    nothing has written for `PYTEST_IDLE`.

    Every step down from `layout.users` must be a plain directory -- no junction, no
    symlink -- so a profile cannot point the walk anywhere else; the profile names are
    listed by this process from a folder only an administrator may add to. A root the
    user owns is theirs to clear and left alone; one whose owner cannot be read is too."""
    found = []
    try:
        profiles = sorted(os.listdir(layout.users))
    except OSError:
        return []
    for profile in profiles:
        temp = os.path.join(layout.users, profile, *PROFILE_TEMP)
        steps = [os.path.join(layout.users, profile, *PROFILE_TEMP[:n]) for n in range(4)]
        if not all(plain_directory(step) for step in steps):
            continue
        try:
            names = sorted(os.listdir(temp))
        except OSError:
            continue
        for name in names:
            path = os.path.join(temp, name)
            if not PYTEST_ROOT.match(name) or not plain_directory(path):
                continue
            try:
                idle = machine.now() - os.lstat(path).st_mtime >= PYTEST_IDLE
            except OSError:
                continue
            if idle and machine.owner(path) in ELEVATED_OWNERS:
                found.append(path)
    return found


def pytest_unhealthy(machine: Machine, layout: Layout) -> str:
    roots = stranded_roots(machine, layout)
    if not roots:
        return ""
    return f"{len(roots)} pytest root(s) an elevated run left, which their user cannot list"


def unlink_link(path: str) -> None:
    """Remove a link itself: a junction or a directory symlink by `rmdir`, which removes
    the link and not its target, any other by `unlink`."""
    try:
        os.rmdir(path)
    except OSError:
        os.unlink(path)


def purge(path: str, trash: str) -> None:
    """Delete `path`, a tree already moved into `trash`, never following a reparse point.

    The walk is path-based, which `remove` refuses for the spool; it is safe here only
    because the tree is under `trash`, which no unelevated process may write, so nothing
    can be swapped in under it. A link in it goes, and what it names stays."""
    if os.path.commonpath([os.path.abspath(path), os.path.abspath(trash)]) != os.path.abspath(
        trash
    ):
        raise ValueError(f"refused to purge {path!r}: not under {trash!r}")
    with os.scandir(verbatim(path)) as entries:
        for entry in list(entries):
            info = entry.stat(follow_symlinks=False)
            if is_reparse(info) or stat.S_ISLNK(info.st_mode):
                unlink_link(entry.path)
            elif stat.S_ISDIR(info.st_mode):
                purge(os.path.join(path, entry.name), trash)
            else:
                clear_readonly(entry.path)
                os.unlink(entry.path)
    os.rmdir(verbatim(path))


def pytest_recover(machine: Machine, layout: Layout) -> tuple[bool, list[str]]:
    """Move each stranded root into `layout.trash` by rename, then delete it there.

    The rename moves what the name is at that instant -- a junction swapped in moves as a
    link, and `purge` removes only the link -- and after it the user can reach nothing in
    the tree. What cannot be closed: a profile's `Temp` swapped for a junction between the
    look and the rename sends the rename elsewhere, so at worst another `pytest-of-*`
    folder somewhere is deleted."""
    lines: list[str] = []
    fine = True
    try:
        os.makedirs(layout.trash, exist_ok=True)
    except OSError as exc:
        return False, [f"the trash folder could not be made: {exc}"]
    if not plain_directory(layout.trash):
        return False, ["the trash folder is not a plain directory"]
    for number, path in enumerate(stranded_roots(machine, layout)):
        moved = os.path.join(layout.trash, f"{int(machine.now())}-{number}")
        try:
            os.rename(path, moved)
            purge(moved, layout.trash)
        except (OSError, ValueError) as exc:
            fine = False
            lines.append(f"{path} not cleared: {type(exc).__name__}: {exc}")
            continue
        lines.append(f"cleared {path}")
    return fine, lines


def profile_folders(layout: Layout) -> list[str]:
    """Each `DEFENDER_FOLDERS` entry that exists in a profile under `layout.users`, every
    step down a plain directory and the profile's name held to `PROFILE_NAME`, so a
    junction cannot point an exclusion elsewhere and no odd name reaches PowerShell."""
    found = []
    try:
        profiles = sorted(os.listdir(layout.users))
    except OSError:
        return []
    for profile in profiles:
        if not PROFILE_NAME.match(profile):
            continue
        for parts in DEFENDER_FOLDERS:
            steps = [os.path.join(layout.users, profile, *parts[:n]) for n in range(len(parts) + 1)]
            if all(plain_directory(step) for step in steps):
                found.append(steps[-1])
    return found


def held_exclusions(machine: Machine) -> tuple[frozenset[str], frozenset[str]] | None:
    """Defender's path and process exclusions, casefolded; None when Defender does not
    answer: another antivirus, or Defender off, where there is nothing to exclude from."""
    said = machine.defender() if machine.defender else ""
    if DEFENDER_MARK not in said.splitlines():
        return None
    paths, _, processes = said.partition(DEFENDER_MARK)

    def entries(text: str) -> frozenset[str]:
        return frozenset(line.strip().casefold() for line in text.splitlines() if line.strip())

    return entries(paths), entries(processes)


def missing_exclusions(machine: Machine, layout: Layout) -> tuple[list[str], list[str]] | None:
    """The folders and processes `DEFENDER_FOLDERS` and `DEFENDER_PROCESSES` name that
    Defender does not exclude yet, or None when it does not answer."""
    held = held_exclusions(machine)
    if held is None:
        return None
    paths, processes = held
    return (
        [path for path in profile_folders(layout) if path.casefold() not in paths],
        [name for name in DEFENDER_PROCESSES if name.casefold() not in processes],
    )


def defender_unhealthy(machine: Machine, layout: Layout) -> str:
    missing = missing_exclusions(machine, layout)
    if missing is None:
        return ""
    paths, processes = missing
    if not paths and not processes:
        return ""
    return f"{len(paths)} folder(s) and {len(processes)} process(es) not excluded from Defender"


def ps_quoted(text: str) -> str:
    """A PowerShell single-quoted literal: nothing inside one is expanded."""
    return "'" + text.replace("'", "''") + "'"


def add_exclusions_argv(paths: Sequence[str], processes: Sequence[str]) -> tuple[str, ...]:
    parts = ["Add-MpPreference"]
    if paths:
        parts += ["-ExclusionPath", ",".join(ps_quoted(path) for path in paths)]
    if processes:
        parts += ["-ExclusionProcess", ",".join(ps_quoted(name) for name in processes)]
    return (*DEFENDER_SHELL, " ".join(parts))


def defender_recover(machine: Machine, layout: Layout) -> tuple[bool, list[str]]:
    """Add what is missing, then read Defender back. Only ever adds: an exclusion someone
    set by hand stays, and so does one this list later drops."""
    missing = missing_exclusions(machine, layout)
    if missing is None:
        return False, ["Defender's exclusions could not be read"]
    paths, processes = missing
    if not paths and not processes:
        return True, []
    code = machine.run(add_exclusions_argv(paths, processes), DEFENDER_TIMEOUT)
    after = missing_exclusions(machine, layout)
    lines = [f"excluded {item}" for item in [*paths, *processes]]
    if code != 0 or after is None or after[0] or after[1]:
        return False, [f"Add-MpPreference exited {code}", *lines]
    return True, lines


def scheduler_log_unhealthy(machine: Machine) -> str:
    said = machine.scheduler_log() if machine.scheduler_log else ""
    return "Task Scheduler's log is off" if SCHEDULER_LOG_OFF.search(said) else ""


def scheduler_log_recover(machine: Machine) -> tuple[bool, list[str]]:
    """Enable the log, then read it back."""
    code = machine.run(SCHEDULER_LOG_ENABLE, SCHEDULER_LOG_TIMEOUT)
    if code != 0 or scheduler_log_unhealthy(machine):
        return False, [f"wevtutil exited {code}"]
    return True, [f"enabled {SCHEDULER_LOG}"]


@dataclass(frozen=True)
class Verb:
    unhealthy: Callable[[Machine, Layout], str]
    recover: Callable[[Machine, Layout], tuple[bool, list[str]]]
    every: int
    # How a result says it went: `{why}, and {unfixed}` when it did not.
    fixed: str = "answers again"
    unfixed: str = "a restart did not bring it back"
    # Checked once a window with no request: for a verb whose whole input is constants
    # here, so no unelevated process asking is what makes it right. `applies` says
    # whether this machine has the thing at all; a machine that does not is never checked.
    standing: bool = False
    applies: Callable[[Machine], bool] = lambda _machine: True
    # The reason a `held` line ends with when something running made this verb leave work
    # undone, and whether that still runs. Such a run is owed one more inside its window,
    # taken only once the holder is gone (`serve`). "" is a verb never owed one.
    held_by: str = ""
    holding: Callable[[Machine], bool] = lambda _machine: True


VERBS: dict[str, Verb] = {
    "restart-wsl-service": Verb(
        lambda machine, _layout: wsl_unhealthy(machine),
        lambda machine, _layout: wsl_recover(machine),
        RESTART_EVERY,
    ),
    "fleet-authorize": Verb(
        fleet_unhealthy,
        fleet_recover,
        FLEET_EVERY,
        fixed="every admitted peer's key is there",
        unfixed="not every key could be added; worker.log says which and why",
    ),
    "upgrade-machine-apps": Verb(
        apps_unhealthy,
        apps_recover,
        APPS_EVERY,
        fixed="every app it could reach is upgraded; worker.log says what was held",
        unfixed=(
            f"an upgrade failed; worker.log says which, and winget's own logs in "
            f"{WINGET_LOGS} say why"
        ),
        held_by=DOCKER_HOLDS,
        holding=docker_running,
    ),
    "clear-pytest-roots": Verb(
        pytest_unhealthy,
        pytest_recover,
        PYTEST_EVERY,
        fixed="every stranded pytest root is gone",
        unfixed="a root could not be cleared; worker.log says which",
    ),
    "defender-exclusions": Verb(
        defender_unhealthy,
        defender_recover,
        DEFENDER_EVERY,
        fixed="every listed folder and process is excluded from Defender",
        unfixed="an exclusion did not take; worker.log says which",
        standing=True,
        applies=lambda machine: machine.defender is not None,
    ),
    "scheduler-log": Verb(
        lambda machine, _layout: scheduler_log_unhealthy(machine),
        lambda machine, _layout: scheduler_log_recover(machine),
        SCHEDULER_LOG_EVERY,
        fixed="Task Scheduler's log is on",
        unfixed="it could not be enabled; worker.log has the exit code",
        standing=True,
        applies=lambda machine: machine.scheduler_log is not None,
    ),
}

REQUEST_NAMES: dict[str, str] = {f"{verb}{REQUEST_SUFFIX}": verb for verb in VERBS}


def verb_of(name: str) -> str | None:
    """The verb a spool entry's exact name selects, or None for every other name.

    A plain lookup and nothing cleverer: no case folding, no stripping, no parsing. A
    `..\\`, a trailing dot, a `:stream` and a homoglyph all miss it the same way.
    """
    return REQUEST_NAMES.get(name)


# --- the spool --------------------------------------------------------------------


def is_reparse(info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def plain_directory(path: str) -> bool:
    """Whether `path` is a real directory: no symlink, no junction, and not missing."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not is_reparse(info)


def verbatim(path: str) -> str:
    """`path` with Win32's name rewriting off, so an entry named `x.request.` is that
    entry and not the `x.request` Win32 would strip it to."""
    prefix = "\\\\?\\"
    return prefix + path if os.name == "nt" and not path.startswith(prefix) else path


def scan(spool: str) -> list[Entry]:
    """The spool's entries, each `lstat`ed, in name order. Streams are not entries. An
    entry gone between the listing and the look is not one either."""
    found = []
    with os.scandir(verbatim(spool)) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            linked = is_reparse(info)
            regular = stat.S_ISREG(info.st_mode) and not linked
            directory = stat.S_ISDIR(info.st_mode) and not linked
            found.append(Entry(entry.name, entry.path, regular, directory))
    return sorted(found, key=lambda entry: entry.name)


def clear_readonly(path: str) -> None:
    """Take the read-only attribute off, which `os.open(..., 0o444)` sets with nothing but
    the right to add a file, and which refuses a delete even to an administrator. By the
    API and not `os.chmod`, which follows a link on some of the Pythons this runs under."""
    if sys.platform != "win32":  # also what tells mypy `windll` exists below
        return
    try:
        ctypes.windll.kernel32.SetFileAttributesW(path, FILE_ATTRIBUTE_NORMAL)
    except (AttributeError, OSError):
        return


def remove(entry: Entry) -> bool:
    """Delete the entry itself and never what it names. `rmdir` is not recursive, so a
    directory with anything in it stays and is reported; a walk would be path-based, and
    the user could swap a junction in under it. The installer's ACL refuses them
    subdirectories anyway."""
    try:
        if entry.directory:
            os.rmdir(entry.path)
        else:
            if entry.regular:
                clear_readonly(entry.path)
            os.unlink(entry.path)  # a symlink or a junction goes; its target does not
    except OSError:
        return False
    return True


def shown(name: str) -> str:
    """A name the user chose, safe to put on a log line."""
    return ascii(name)[:120]


def shown_line(line: str) -> str:
    """A recovery's line, one log line whatever it carries: a host name is a record's."""
    return " ".join(line.split())[:300]


# --- what is kept across runs -----------------------------------------------------


def write_json(path: str, data: dict) -> None:
    temporary = path + ".new"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    os.replace(temporary, path)


def write_limits(path: str, limits: dict[str, float]) -> None:
    write_json(path, limits)


def window(every: int) -> str:
    """A rate limit as a result says it: `6-hour`, `15-minute`."""
    if every >= 3600 and every % 3600 == 0:
        return f"{every // 3600}-hour"
    return f"{max(every // 60, 1)}-minute"


def limited(last: float | None, every: int, now: float) -> bool:
    """Whether a verb that last ran at `last` is still inside its window. A `last` in the
    future reads as inside it: a wrong clock must not open the limit."""
    return last is not None and now - last < every


def read_limits(path: str, now: float) -> dict[str, float]:
    """The last run of each verb. A record that exists and cannot be read is every verb
    having just run, rewritten so that costs one window rather than all of them. One that
    cannot be rewritten either raises: nothing runs, and `guarded` reports it."""
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        loaded = None
    if isinstance(loaded, dict) and all(isinstance(v, int | float) for v in loaded.values()):
        return {str(verb): float(value) for verb, value in loaded.items()}
    limits = {verb: now for verb in VERBS}
    write_limits(path, limits)
    return limits


def write_results(path: str, found: dict[str, tuple[str, str]], now: float) -> None:
    """Record each subject's latest result, when it changed: a quiet machine writes nothing
    here every five minutes."""
    try:
        with open(path, encoding="utf-8") as handle:
            held = json.load(handle)
    except (OSError, ValueError):
        held = {}
    held = held if isinstance(held, dict) else {}
    changed = {
        subject: {"result": result, "detail": detail, "at": now}
        for subject, (result, detail) in found.items()
        if not isinstance(held.get(subject), dict)
        or (held[subject].get("result"), held[subject].get("detail")) != (result, detail)
    }
    if changed:
        write_json(path, {**held, **changed})


def append_log(path: str, lines: Sequence[str], when: float, keep: int = LOG_BYTES) -> None:
    """Add `lines`, then cut the file back to its newest `keep` bytes."""
    if not lines:
        return
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(when))
    with open(path, "a", encoding="utf-8") as handle:
        handle.writelines(f"{stamp}Z {line}\n" for line in lines)
    if os.path.getsize(path) > keep:
        with open(path, "rb") as handle:
            handle.seek(-keep, os.SEEK_END)
            tail = handle.read()
        with open(path, "wb") as handle:
            handle.write(tail[tail.find(b"\n") + 1 :])


# --- a cycle ----------------------------------------------------------------------


# What a request that ran nothing is answered with, after the verb and why it was asked.
# `machine-apps.py` reads both.
LEFT_ALONE = "healthy; left alone"
DROPPED = "inside its rate limit; request dropped"


def owed_key(verb: str) -> str:
    """Where the limits record says `verb` is owed a run: no verb's own name has a colon."""
    return f"{verb}:owed"


def note_owed(
    verb: str, lines: Sequence[str], limits: dict[str, float], layout: Layout, now: float
) -> str:
    """Record that a run whose `lines` say its holder held something back is owed one more;
    "" or why that could not be saved."""
    held_by = VERBS[verb].held_by
    held = (line.startswith("held ") and line.endswith(f": {held_by}") for line in lines)
    if not held_by or not any(held):
        return ""
    limits[owed_key(verb)] = now
    try:
        write_limits(layout.limits, limits)
    except OSError as exc:
        return f"what Docker held could not be noted ({exc}); it waits for the next window"
    return ""


def serve(
    entry: Entry, verb: str, limits: dict[str, float], layout: Layout, machine: Machine
) -> Report:
    """Act on one request. Health first, so a healthy service spends no window and reports
    no refusal; then the order is the safety: the window is checked, the request is gone
    and the window is saved, all before anything runs, so a crash at any point leaves a
    verb that did not run rather than one that runs again.

    One run a window, and one more where the first was held back by something that has
    since stopped (`Verb.held_by`): the caller that stops Docker for the upgrade is the
    one the window would refuse. That second run is spent before it starts, leaves the
    window where the first put it, and is never owed another."""
    report = Report()
    spec = VERBS[verb]
    why = spec.unhealthy(machine, layout)
    gone = remove(entry)
    if not why:
        report.say(f"{verb}: {LEFT_ALONE}", failed=not gone)
        report.result(verb, HEALTHY, "left alone")
        return report
    now = machine.now()
    inside = limited(limits.get(verb), spec.every, now)
    if inside and (owed_key(verb) not in limits or spec.holding(machine)):
        # Dropped, not held: a restart run hours late, on a stale request, ends whatever
        # is running by then. A caller that still needs it asks again.
        report.say(f"{verb}: {why}; {DROPPED}", failed=not gone)
        report.result(verb, REFUSED, f"{why}, inside its {window(spec.every)} rate limit")
        return report
    if not gone:
        report.say(f"{verb}: the request could not be deleted; not run", failed=True)
        report.result(verb, REFUSED, "its request could not be deleted")
        return report
    limits.pop(owed_key(verb), None)
    if not inside:
        limits[verb] = now
    try:
        write_limits(layout.limits, limits)
    except OSError as exc:
        report.say(f"{verb}: the rate limit could not be saved ({exc}); not run", failed=True)
        report.result(verb, REFUSED, "its rate limit could not be saved")
        return report
    recovered, lines = spec.recover(machine, layout)
    report.lines += [f"{verb}: {why}", *(f"{verb}: {shown_line(line)}" for line in lines)]
    unnoted = "" if inside else note_owed(verb, lines, limits, layout, now)
    if unnoted:
        report.say(f"{verb}: {unnoted}", failed=True)
    report.failed = report.failed or not recovered
    report.result(
        verb,
        RECOVERED if recovered else FAILED,
        spec.fixed if recovered else f"{why}, and {spec.unfixed}",
    )
    return report


def cycle(layout: Layout, machine: Machine) -> Report:
    """One pass over the spool. A healthy service or a dropped request is not a failure; a
    spool that cannot be trusted, a run that failed and an entry that would not go are."""
    report = Report()
    if not all(plain_directory(path) for path in (layout.root, layout.spool, layout.home)):
        report.say(f"refused: {layout.spool} or a parent is missing or a reparse point", True)
        report.result(WORKER, REFUSED, "its spool or a parent is missing or a reparse point")
        return report
    report.result(WORKER, HEALTHY, "")
    limits = read_limits(layout.limits, machine.now())
    for entry in scan(layout.spool):
        if entry.regular and entry.name == SENTINEL:
            continue
        verb = verb_of(entry.name) if entry.regular else None
        if verb is not None:
            report.absorb(serve(entry, verb, limits, layout, machine))
        elif remove(entry):
            report.say(f"ignored {shown(entry.name)}: deleted")
        else:
            report.say(f"ignored {shown(entry.name)}: could not be deleted", failed=True)
    for verb, spec in VERBS.items():
        if spec.standing:
            report.absorb(stand(verb, limits, layout, machine))
    return report


def stand(verb: str, limits: dict[str, float], layout: Layout, machine: Machine) -> Report:
    """A standing verb's check, at most once a window and with no request: the window is
    saved before the check, so a check that crashes is not retried every five minutes. A
    healthy check logs nothing, and its result is rewritten only when it changes."""
    report = Report()
    spec = VERBS[verb]
    now = machine.now()
    if not spec.applies(machine) or limited(limits.get(verb), spec.every, now):
        return report
    limits[verb] = now
    try:
        write_limits(layout.limits, limits)
    except OSError as exc:
        report.say(f"{verb}: the rate limit could not be saved ({exc}); not run", failed=True)
        report.result(verb, REFUSED, "its rate limit could not be saved")
        return report
    why = spec.unhealthy(machine, layout)
    if not why:
        report.result(verb, HEALTHY, "left alone")
        return report
    recovered, lines = spec.recover(machine, layout)
    report.lines += [f"{verb}: {why}", *(f"{verb}: {shown_line(line)}" for line in lines)]
    report.failed = report.failed or not recovered
    report.result(
        verb,
        RECOVERED if recovered else FAILED,
        spec.fixed if recovered else f"{why}, and {spec.unfixed}",
    )
    return report


# --- the machine ------------------------------------------------------------------


def run_step(argv: Sequence[str], timeout: int) -> int:
    """Run a fixed argv and capture nothing: no shell, a fixed cwd, a fixed environment,
    no window. `TIMED_OUT` past `timeout`, `SPAWN_FAILED` when it would not start."""
    try:
        return subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            cwd=SYSTEM32,
            env=dict(CHILD_ENV),
            creationflags=NO_WINDOW,
        ).returncode
    except subprocess.TimeoutExpired:
        return TIMED_OUT
    except (OSError, subprocess.SubprocessError):
        return SPAWN_FAILED


def query_step(argv: Sequence[str], timeout: int) -> str:
    """`run_step` for a program whose output is the answer; "" when it gives none."""
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            cwd=SYSTEM32,
            env=dict(CHILD_ENV),
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def git_step(argv: Sequence[str], timeout: int) -> str | None:
    """`query_step` for git, under `GIT_ENV`: its stdout, None when it failed, since an
    empty listing is an answer and a failed fetch is not."""
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            cwd=SYSTEM32,
            env=dict(GIT_ENV),
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def path_owner(path: str) -> str:
    """`path`'s owner as SDDL names it, by the API; "" when it cannot be read.
    `elevated_request.descriptor`'s call, owner only."""
    if sys.platform != "win32":  # also what tells mypy `windll` exists below
        return ""
    held = ctypes.c_void_p()
    text = ctypes.c_wchar_p()
    try:
        advapi32 = ctypes.windll.advapi32
        code = advapi32.GetNamedSecurityInfoW(
            path,
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION,
            None,
            None,
            None,
            None,
            ctypes.byref(held),
        )
        if code != 0:
            return ""
        converted = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            held, SDDL_REVISION, OWNER_SECURITY_INFORMATION, ctypes.byref(text), None
        )
        return sddl_owner(text.value or "") if converted else ""
    except (AttributeError, OSError):
        return ""
    finally:
        for allocated in (held, text):
            if allocated:
                ctypes.windll.kernel32.LocalFree(allocated)


def guarded(layout: Layout, machine: Machine) -> int:
    """`cycle`, its log and its results. Non-zero is what `schedule_health` reads off the
    scheduler, and the next fire overwrites it, so `RESULTS` is what lasts. A crash is
    logged, since `pythonw` has nowhere to print one, and re-raised, which is that code."""
    try:
        report = cycle(layout, machine)
    except Exception as exc:
        now = machine.now()
        append_log(layout.log, traceback.format_exc().splitlines(), now)
        write_results(layout.results, {WORKER: (FAILED, f"it crashed: {type(exc).__name__}")}, now)
        raise
    now = machine.now()
    try:
        append_log(layout.log, report.lines, now)
        write_results(layout.results, report.results, now)
    except OSError:
        return 1
    return 1 if report.failed else 0


def main() -> int:
    """No parameters and no `sys.argv`: there is nothing an unelevated caller could pass."""
    if os.name != "nt":
        print("elevated_worker: Windows-only; nothing to do here.")
        return 0
    machine = Machine(
        run_step,
        query_step,
        git=git_step,
        winget=find_winget,
        packaged=packaged_version,
        owner=path_owner,
        defender=lambda: query_step(DEFENDER_QUERY, DEFENDER_TIMEOUT),
        scheduler_log=lambda: query_step(SCHEDULER_LOG_QUERY, SCHEDULER_LOG_TIMEOUT),
    )
    return guarded(Layout(), machine)


if __name__ == "__main__":
    sys.exit(main())
