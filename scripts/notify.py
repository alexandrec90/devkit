r"""Windows toast notification utility.

Sends a Windows toast through the WinRT bridge in **Windows PowerShell 5.1**, so it
needs nothing installed. This used to `from win11toast import toast` behind a bare
`except Exception: pass`, and that package is not a dependency of this project and never
was — devkit's runtime dependency list is empty by contract, and a generated project
installs nothing for it either. So the import raised `ModuleNotFoundError` on every
call, the `except` swallowed it, and **no task ever produced a toast** in any
project: the task wrapper that called it wrapped 40-odd tasks and timed them for nothing.

Two things this file does differently as a result:

- **No third-party import.** The toast is built as XML and shown by
  `ToastNotificationManager`, reached through PowerShell. `pwsh` (PowerShell 7) cannot
  load a WinRT type at all — `Unable to find type
  [Windows.UI.Notifications.ToastNotificationManager…]` — so the interpreter is
  `System32\WindowsPowerShell\v1.0\powershell.exe` by absolute path, never whatever
  `powershell` resolves to on `PATH`.
- **A failure says so on stderr.** A toast must still never break its caller, so every
  error is caught — but caught silently is what hid the above for the lifetime of the
  wrapper, so one line on stderr says why.

`AppUserModelID` has to name an application Windows already knows, or the notifier
accepts the toast and shows nothing. Windows PowerShell's own id is the one identity
present on any machine that can run this at all; a devkit-specific id would need a
registered shortcut, which is an install step this file exists to avoid.

**One caller, and the reason is the exit code.** `workspace-status.py --notify` runs
unattended, from a Scheduled Task, where its exit code is the task's `Last Result` — so
"there is something to report" cannot be spelled as a non-zero exit without
`schedule_health.py` reporting the job as broken every day the workspace has anything to
say. That script has the finding in hand and toasts only when there is one.

**Silent while the screen is off.** The PC stays on overnight and the alert listener
(`notify-listen.py`) toasts whatever reaches the topic, so a toast raised once the
display has timed out carries `<audio silent='true'/>`: it still lands in the
notification centre, with no sound. "Screen off" is read as the session's idle time
(`GetLastInputInfo`) reaching the active power plan's display timeout, because the
display-state broadcast needs a window and a message loop this one-shot call lacks. A
plan whose display never turns off never silences anything.
"""

import ctypes
import os
import subprocess
import sys
from xml.sax.saxutils import escape

# PowerShell 7 cannot load WinRT types, so resolve 5.1 by absolute path.
POWERSHELL = r"System32\WindowsPowerShell\v1.0\powershell.exe"

# An id Windows already knows; see the module docstring.
APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

# Keeps a console-less parent from being given a visible console for this child. Safe
# here because the call captures both streams. Spelled the way every other spawn in this
# repo spells it, so the flag is 0 where the attribute does not exist.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# The text arrives in the environment rather than in the argv: a task label carries
# quotes, brackets and em dashes, and none of those survive being pasted into a
# PowerShell string literal.
SHOW_TOAST = (
    "$ErrorActionPreference = 'Stop'; "
    "[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications,"
    " ContentType = WindowsRuntime]; "
    "[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument,"
    " ContentType = WindowsRuntime]; "
    "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
    "$xml.LoadXml($env:DEVKIT_TOAST_XML); "
    "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml; "
    "[Windows.UI.Notifications.ToastNotificationManager]"
    "::CreateToastNotifier($env:DEVKIT_TOAST_APPID).Show($toast)"
)

TIMEOUT_SECONDS = 20


def toast_xml(title: str, message: str, silent: bool = False) -> str:
    """The ToastGeneric payload, with both fields escaped.

    `Test: Harness Hook Tests — free` is a real task label and `&` a real character in
    another, so an unescaped title is not a hypothetical: `LoadXml` rejects the document
    and the toast is lost.
    """
    audio = "<audio silent='true'/>" if silent else ""
    return (
        "<toast><visual><binding template='ToastGeneric'>"
        f"<text>{escape(title)}</text><text>{escape(message)}</text>"
        f"</binding></visual>{audio}</toast>"
    )


# The power plan's "turn off the display after" setting: GUID_VIDEO_SUBGROUP and
# GUID_VIDEO_POWERDOWN_TIMEOUT (`powercfg /q SCHEME_CURRENT SUB_VIDEO VIDEOIDLE`).
VIDEO_SUBGROUP = "7516b95f-f776-4464-8c53-06167f40cc99"
VIDEO_POWERDOWN_TIMEOUT = "3c0bc021-c8a8-4e07-a973-6b14cbcb2b7e"


def screen_is_off(idle: float, timeout: float) -> bool:
    """Whether a session idle for `idle` seconds has passed a display timeout of
    `timeout` seconds; a timeout of 0 is "never", so never off."""
    return timeout > 0 and idle >= timeout


class _Guid(ctypes.Structure):
    _fields_ = [
        ("data1", ctypes.c_uint32),
        ("data2", ctypes.c_uint16),
        ("data3", ctypes.c_uint16),
        ("data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def parse(cls, text: str) -> "_Guid":
        raw = bytes.fromhex(text.replace("-", ""))
        return cls(
            int.from_bytes(raw[0:4], "big"),
            int.from_bytes(raw[4:6], "big"),
            int.from_bytes(raw[6:8], "big"),
            (ctypes.c_ubyte * 8)(*raw[8:]),
        )


def idle_seconds() -> float:
    """Seconds since the last keyboard or mouse input in this session; 0 when unknown."""
    if sys.platform != "win32":
        return 0.0

    class LastInput(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LastInput()
    info.cbSize = ctypes.sizeof(LastInput)
    windll = ctypes.windll  # win32 only: mypy narrows on the platform guard above
    if not windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    # Both are 32-bit millisecond tick counts, so the difference wraps every 49.7 days.
    return ((windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0


def display_timeout_seconds() -> float:
    """The active power plan's display timeout, on mains or battery as the PC is now;
    0 ("never") when it cannot be read, so an unreadable plan never silences a toast."""
    if sys.platform != "win32":
        return 0.0

    class PowerStatus(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_ubyte),
            ("BatteryFlag", ctypes.c_ubyte),
            ("BatteryLifePercent", ctypes.c_ubyte),
            ("SystemStatusFlag", ctypes.c_ubyte),
            ("BatteryLifeTime", ctypes.c_uint32),
            ("BatteryFullLifeTime", ctypes.c_uint32),
        ]

    windll = ctypes.windll  # win32 only: mypy narrows on the platform guard above
    status = PowerStatus()
    on_battery = (
        bool(windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)))
        and status.ACLineStatus == 0
    )
    scheme = ctypes.POINTER(_Guid)()
    if windll.powrprof.PowerGetActiveScheme(None, ctypes.byref(scheme)) != 0:
        return 0.0
    try:
        value = ctypes.c_uint32()
        powrprof = windll.powrprof
        read = powrprof.PowerReadDCValueIndex if on_battery else powrprof.PowerReadACValueIndex
        subgroup = _Guid.parse(VIDEO_SUBGROUP)
        setting = _Guid.parse(VIDEO_POWERDOWN_TIMEOUT)
        if read(None, scheme, ctypes.byref(subgroup), ctypes.byref(setting), ctypes.byref(value)):
            return 0.0
        return float(value.value)
    finally:
        windll.kernel32.LocalFree(scheme)


def quiet_now() -> bool:
    """Whether a toast raised now should make no sound: the screen has timed out.
    Never raises; a reading that fails says so on stderr and keeps the sound."""
    try:
        return screen_is_off(idle_seconds(), display_timeout_seconds())
    except (OSError, AttributeError, ValueError) as exc:
        print(f"notify: cannot tell whether the screen is off: {exc}", file=sys.stderr)
        return False


def powershell_path() -> str:
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), POWERSHELL)


def notify(title: str, message: str) -> bool:
    """Show the toast. Returns whether it was shown; never raises."""
    if sys.platform != "win32":
        return False

    interpreter = powershell_path()
    if not os.path.exists(interpreter):
        print(f"notify: no Windows PowerShell at {interpreter}", file=sys.stderr)
        return False

    env = dict(os.environ)
    env["DEVKIT_TOAST_XML"] = toast_xml(title, message, silent=quiet_now())
    env["DEVKIT_TOAST_APPID"] = APP_ID

    try:
        result = subprocess.run(
            [interpreter, "-NoProfile", "-NonInteractive", "-Command", SHOW_TOAST],
            env=env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            creationflags=NO_WINDOW,
        )
    except Exception as exc:  # a toast must never break the wrapped task
        print(f"notify: {type(exc).__name__}: {exc}", file=sys.stderr)
        return False

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        print(f"notify: {detail[0] if detail else 'powershell failed'}", file=sys.stderr)
        return False
    return True


if __name__ == "__main__":
    if len(sys.argv) >= 3:
        notify(sys.argv[1], sys.argv[2])
