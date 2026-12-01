"""The scheduler entry that starts the scheduled job, for the machine you're on.

    python -m jobradar.schedule show               # every day at 08:00
    python -m jobradar.schedule show --time 07:30
    python -m jobradar.schedule show --practice    # a test entry: the job as a practice run

It prints what to paste, with this checkout's real paths filled in, and changes
nothing on the system: you see exactly what gets registered. ``install``
(schedule/install.py) registers the same entry for you. Pasting an entry again
replaces the one before, so the test entry (``--practice``) is swapped for the
real one, or the time changed, the same way.

The entry fires every day. Whether the search runs that day is the user's
``schedule:`` in config/search.yaml, which the job reads each time, so a
change of cadence never means touching the entry.

One scheduler per setup, each picked because it can start a fire that was
missed while the machine was off or asleep:

- Linux: a systemd user timer with ``Persistent=true``; cron only where there
  is no systemd, with an ``@reboot`` line, since cron catches nothing up;
- macOS: a launchd agent, which catches up a fire missed asleep, and with
  ``RunAtLoad`` starts at login too, for a fire missed while switched off;
- Windows: a Task Scheduler task with "start when available", running
  ``pythonw.exe`` so no console window opens;
- WSL: the same Windows task, starting the job inside WSL through ``wsl.exe``.
  Not cron inside WSL: it runs only while WSL is up, and Windows shuts an idle
  WSL down.

A catch-up start can come early in the day (a boot at 07:00 for a time of
08:00), so the real entry starts ``run --not-before HH:MM``: such a start
does nothing, and the set time's own start runs the day. The test entry
leaves it out, so it can be started at any time.
"""

from __future__ import annotations

import os
import platform
import plistlib
import re
import shlex
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import ROOT

LINUX, MACOS, WINDOWS, WSL = "linux", "macos", "windows", "wsl"
DEFAULT_TIME = "08:00"
TASK_NAME = "jobradar"  # the systemd units' and the Windows task's name
LAUNCHD_LABEL = "local.jobradar.schedule"
# Windows stops a task after 72 hours by default; a run takes up to an hour.
TIME_LIMIT_HOURS = 3
JOB_ARGS = ("-m", "jobradar.schedule", "run")

_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
RULE = "-" * 72


def parse_time(text: str) -> tuple[int, int]:
    """'07:30' -> (7, 30). 24-hour clock, local time."""
    match = _TIME.match(text.strip())
    if not match:
        raise ValueError(f"Give the time as HH:MM on a 24-hour clock, e.g. 07:30 (got {text!r}).")
    return int(match.group(1)), int(match.group(2))


def detect_platform() -> str:
    if os.name == "nt":
        return WINDOWS
    if sys.platform == "darwin":
        return MACOS
    if os.environ.get("WSL_DISTRO_NAME") or "microsoft" in platform.release().lower():
        return WSL
    return LINUX


@dataclass(frozen=True)
class Machine:
    platform: str
    python: str  # the interpreter that runs the job, absolute, on that machine
    root: str  # the checkout
    distro: str = ""  # WSL: the distro the checkout lives in
    systemd: bool = True  # Linux: whether systemd runs (else cron)
    home: str = ""  # the user's home: unit files, launch agents, protected folders
    uid: int = 0  # macOS: launchd's gui/<uid> domain


def this_machine() -> Machine:
    kind = detect_platform()
    # The interpreter running this, which can import jobradar. Not resolved:
    # a venv's python is a link, and resolving it would leave the venv.
    python = sys.executable
    if kind == WINDOWS:
        windowless = Path(python).with_name("pythonw.exe")
        if windowless.exists():
            python = str(windowless)
    return Machine(
        platform=kind,
        python=python,
        root=str(ROOT),
        distro=os.environ.get("WSL_DISTRO_NAME", ""),
        systemd=Path("/run/systemd/system").is_dir(),
        home=str(Path.home()),
        uid=os.getuid() if hasattr(os, "getuid") else 0,
    )


def job_args(time: str, *, practice: bool = False) -> tuple[str, ...]:
    """The arguments after the interpreter. The real entry carries its time,
    so that a catch-up start before it does nothing (see the top)."""
    if practice:
        return JOB_ARGS + ("--practice",)
    hour, minute = parse_time(time)
    return JOB_ARGS + ("--not-before", f"{hour:02d}:{minute:02d}")


def render(machine: Machine, time: str = DEFAULT_TIME, *, practice: bool = False) -> str:
    """The entry to paste. `practice`: the test entry, which starts the job
    as a practice run (`run --practice`) to show the scheduler can start it,
    without a real run."""
    hour, minute = parse_time(time)
    args = job_args(time, practice=practice)
    if machine.platform == WINDOWS:
        text = _windows(machine, hour, minute, args)
    elif machine.platform == WSL:
        text = _windows(machine, hour, minute, args, wsl=True)
    elif machine.platform == MACOS:
        text = _launchd(machine, hour, minute, args)
    elif machine.systemd:
        text = _systemd(machine, hour, minute, args)
    else:
        text = _cron(machine, hour, minute, args)
    if not practice:
        return text
    cron = machine.platform == LINUX and not machine.systemd
    check = (
        "Cron can't start a line on request, so give it a time a few minutes "
        f"ahead (show{NBSP}--practice{NBSP}--time{NBSP}HH:MM) and wait for it."
        if cron else "Paste it, then start it with the Start now command at the end."
    )
    test = _para(
        "THIS IS THE TEST ENTRY. It starts the job as a practice run "
        f"(run{NBSP}--practice): the search on three made-up sample postings, with "
        "real Claude calls (a few cents), and the archive sweep as a dry run; "
        f"nothing a real run relies on changes. {check} If reports/practice.md "
        "is new and the last result is 0, the scheduler can start the job: "
        "paste the real entry in its place "
        f"(python{NBSP}-m{NBSP}jobradar.schedule{NBSP}show), which replaces this one. "
        "The test entry has no start time to wait for: a start after a boot or "
        "login runs it too, so don't leave it in place."
    )
    return "\n".join(test) + "\n" + text


NBSP = "\u00a0"  # a space a line is never broken at, for commands in prose


def _para(text: str) -> list[str]:
    """A paragraph of prose, wrapped like the rules are wide, then a blank line."""
    lines = textwrap.wrap(text, width=len(RULE), break_on_hyphens=False)
    return [*(line.replace(NBSP, " ") for line in lines), ""]


def _intro(where: str, hour: int, minute: int, catch_up: str) -> list[str]:
    return [
        f"jobradar's scheduled job on this machine: {where}.",
        "",
        *_para(
            f"It starts the job every day at {hour:02d}:{minute:02d}. {catch_up} "
            f"It never searches before {hour:02d}:{minute:02d}. "
            "Whether the search runs that day is your schedule: in "
            "config/search.yaml, so a change of cadence never means editing this."
        ),
        "For another time: python -m jobradar.schedule show --time HH:MM",
        "",
    ]


def _block(title: str, lines: list[str]) -> list[str]:
    return [title, RULE, *lines, RULE, ""]


# ── Linux ────────────────────────────────────────────────────────────────────


def _systemd_word(text: str) -> str:
    """One word of a unit file's ExecStart=: % doubled (systemd specifiers),
    quoted when it has spaces or quotes."""
    text = text.replace("%", "%%")
    if re.search(r'[\s"\'\\]', text):
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


def systemd_units(m: Machine, hour: int, minute: int, args: tuple[str, ...]) -> tuple[str, str]:
    """(the .service file, the .timer file)."""
    service = [
        "[Unit]",
        "Description=jobradar scheduled job",
        "",
        "[Service]",
        "Type=oneshot",
        f"WorkingDirectory={m.root.replace('%', '%%')}",
        "ExecStart=" + " ".join(_systemd_word(w) for w in (m.python, *args)),
    ]
    timer = [
        "[Unit]",
        "Description=Start the jobradar scheduled job every day",
        "",
        "[Timer]",
        f"OnCalendar=*-*-* {hour:02d}:{minute:02d}:00",
        "Persistent=true",
        "",
        "[Install]",
        "WantedBy=timers.target",
    ]
    return "\n".join(service) + "\n", "\n".join(timer) + "\n"


SYSTEMD_DIR = ".config/systemd/user"  # under the home folder


def _systemd(m: Machine, hour: int, minute: int, args: tuple[str, ...]) -> str:
    unit_dir = "~/" + SYSTEMD_DIR
    service, timer = systemd_units(m, hour, minute, args)
    paste = [
        f"mkdir -p {unit_dir}",
        f"cat > {unit_dir}/{TASK_NAME}.service <<'EOF'",
        *service.rstrip("\n").split("\n"),
        "EOF",
        f"cat > {unit_dir}/{TASK_NAME}.timer <<'EOF'",
        *timer.rstrip("\n").split("\n"),
        "EOF",
        "systemctl --user daemon-reload",
        f"systemctl --user enable {TASK_NAME}.timer",
        # restart, not start: a timer already running keeps its old time.
        f"systemctl --user restart {TASK_NAME}.timer",
        'loginctl enable-linger "$USER"',
    ]
    lines = _intro(
        "Linux, a systemd user timer",
        hour, minute,
        "If the machine was off then, it starts at the next boot.",
    )
    lines += _block("Paste the lines between the rules into a terminal:", paste)
    lines += _para(
        "The last line lets it run while you're not logged in; without it the "
        "timer waits for your next login."
    )
    lines += [
        f"Next start:  systemctl --user list-timers {TASK_NAME}.timer",
        f"Last result: systemctl --user status {TASK_NAME}.service",
        f"Its output:  journalctl --user -u {TASK_NAME}.service",
        f"Start now:   systemctl --user start {TASK_NAME}.service",
        f"Remove:      systemctl --user disable --now {TASK_NAME}.timer && "
        f"rm {unit_dir}/{TASK_NAME}.service {unit_dir}/{TASK_NAME}.timer",
    ]
    return "\n".join(lines) + "\n"


def cron_lines(m: Machine, hour: int, minute: int, args: tuple[str, ...]) -> list[str]:
    """The crontab lines: the set time, and every boot, since cron starts
    nothing that was missed while the machine was off."""
    command = (
        f"cd {shlex.quote(m.root)} && "
        + " ".join(shlex.quote(w) for w in (m.python, *args))
    ).replace("%", "\\%")  # % ends the command in a crontab line
    return [f"{minute} {hour} * * * {command}", f"@reboot {command}"]


def _cron(m: Machine, hour: int, minute: int, args: tuple[str, ...]) -> str:
    lines = _intro(
        "Linux without systemd, two cron lines",
        hour, minute,
        "If the machine was off then, it starts at the next boot.",
    )
    lines += _block(
        "Run `crontab -e` and add the lines between the rules:",
        cron_lines(m, hour, minute, args),
    )
    lines += [
        "Remove: crontab -e, and delete those lines.",
        "Cron keeps no output; each run's record is in reports/runs.jsonl.",
    ]
    return "\n".join(lines) + "\n"


# ── macOS ────────────────────────────────────────────────────────────────────

# Background jobs are refused these folders until access is granted by hand
# (macOS privacy controls, "TCC"); iCloud Drive lives under the last one.
_PROTECTED = ("Desktop", "Documents", "Downloads", "Library/Mobile Documents")


def protected_folder(m: Machine) -> str | None:
    if not m.home:
        return None
    root = PurePosixPath(m.root)
    for name in _PROTECTED:
        folder = PurePosixPath(m.home) / name
        if root == folder or folder in root.parents:
            return "~/" + name
    return None


def plist(m: Machine, hour: int, minute: int, args: tuple[str, ...] = JOB_ARGS) -> str:
    return plistlib.dumps(
        {
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": [m.python, *args],
            "WorkingDirectory": m.root,
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            # Also at login (and when loaded): launchd catches up a time
            # missed asleep, not one missed while switched off.
            "RunAtLoad": True,
        },
        sort_keys=False,
    ).decode("utf-8").replace("\t", "  ")  # a pasted tab can trigger completion


def _launchd(m: Machine, hour: int, minute: int, args: tuple[str, ...]) -> str:
    path = f"~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist"
    target = f"gui/$(id -u)/{LAUNCHD_LABEL}"
    paste = [
        "mkdir -p ~/Library/LaunchAgents",
        f"cat > {path} <<'EOF'",
        *plist(m, hour, minute, args).rstrip("\n").split("\n"),
        "EOF",
        # An agent already loaded must be unloaded first, or bootstrap
        # refuses it; on a first paste there is nothing to unload.
        f"launchctl bootout {target} 2>/dev/null || true",
        f"launchctl bootstrap gui/$(id -u) {path}",
    ]
    lines = _intro(
        "macOS, a launchd agent",
        hour, minute,
        "If the Mac was asleep then, it starts when it wakes; if it was "
        "switched off, when you log in.",
    )
    protected = protected_folder(m)
    if protected:
        lines += _para(
            f"Your checkout is in {protected}, which macOS keeps from background "
            "jobs: the job would fail there. Move the checkout (to ~/jobradar, "
            "say), or give this Python Full Disk Access in System Settings > "
            f"Privacy & Security: {os.path.realpath(m.python)}"
        )
    lines += _block("Paste the lines between the rules into Terminal:", paste)
    lines += _para(
        "It also starts once as soon as it is loaded. Before the time, or "
        "after today's run, that start does nothing."
    )
    lines += [
        f"Last result: launchctl print {target}",
        f"Start now:   launchctl kickstart {target}",
        f"Remove:      launchctl bootout {target} && rm {path}",
        "launchd keeps no output; each run's record is in reports/runs.jsonl.",
    ]
    return "\n".join(lines) + "\n"


# ── Windows and WSL ──────────────────────────────────────────────────────────


def _ps(text: str) -> str:
    """A PowerShell single-quoted string."""
    return "'" + text.replace("'", "''") + "'"


def _win_arg(text: str) -> str:
    """One argument on a Windows command line."""
    if text and not re.search(r'[\s"]', text):
        return text
    return '"' + text.replace('"', '\\"') + '"'


def windows_script(
    m: Machine, hour: int, minute: int, args: tuple[str, ...], *, wsl: bool = False
) -> list[str]:
    """The PowerShell lines that register the task."""
    if wsl:
        # --exec: started directly, not through the distro user's login
        # shell, whatever that is. No --cd: the job finds its checkout from
        # its own location, not from the working directory.
        words = (["-d", m.distro] if m.distro else []) + ["--exec", m.python, *args]
        action = (
            "$action = New-ScheduledTaskAction -Execute 'wsl.exe' -Argument "
            + _ps(" ".join(_win_arg(w) for w in words))
        )
    else:
        # "Start in" must not be quoted; the program may be.
        action = (
            "$action = New-ScheduledTaskAction -Execute " + _ps(_win_arg(m.python))
            + " -Argument " + _ps(" ".join(args))
            + " -WorkingDirectory " + _ps(m.root)
        )
    return [
        action,
        f"$trigger = New-ScheduledTaskTrigger -Daily -At '{hour:02d}:{minute:02d}'",
        # On battery Windows neither starts a task nor lets it go on, by
        # default; on a laptop that would be most mornings.
        "$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
        f"-ExecutionTimeLimit (New-TimeSpan -Hours {TIME_LIMIT_HOURS})",
        f"Register-ScheduledTask -TaskName {_ps(TASK_NAME)} "
        "-Description 'jobradar scheduled job' "
        "-Action $action -Trigger $trigger -Settings $settings -Force",
    ]


def _windows(
    m: Machine, hour: int, minute: int, args: tuple[str, ...], *, wsl: bool = False
) -> str:
    paste = windows_script(m, hour, minute, args, wsl=wsl)
    if wsl:
        where = f"WSL ({m.distro or 'the default distro'}), a Windows Task Scheduler task"
        title = (
            "Paste the lines between the rules into PowerShell on Windows (Start\n"
            "menu > PowerShell), not into this Linux terminal:"
        )
    else:
        where = "Windows, a Task Scheduler task"
        title = "Paste the lines between the rules into PowerShell:"
    lines = _intro(
        where, hour, minute,
        "If the PC was off then, it starts as soon as it can.",
    )
    if wsl and not m.distro:
        lines += _para(
            "WSL_DISTRO_NAME isn't set, so the task starts your default distro; "
            "if the checkout lives in another one, add -d <name> before --exec."
        )
    lines += _block(title, paste)
    lines += _para(
        "It runs while you're logged in to Windows."
        + (" A console window stays open while it runs, since wsl.exe is a "
           "console program. Leave it be: Ctrl+C or closing it stops the run."
           if wsl else "")
    )
    lines += [
        f"Last result: Get-ScheduledTaskInfo -TaskName {TASK_NAME}   "
        "(LastTaskResult 0 = ok, 1 = failed)",
        f"Start now:   Start-ScheduledTask -TaskName {TASK_NAME}",
        f"Remove:      Unregister-ScheduledTask -TaskName {TASK_NAME} -Confirm:$false",
        "Task Scheduler keeps no output; each run's record is in reports/runs.jsonl.",
    ]
    return "\n".join(lines) + "\n"
