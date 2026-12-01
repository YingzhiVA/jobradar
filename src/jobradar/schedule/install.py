"""Register the scheduler entry for you, read it back, take it away.

    python -m jobradar.schedule install [--time HH:MM]   # the entry `show` prints
    python -m jobradar.schedule install --practice       # the test entry, started at once
    python -m jobradar.schedule status                   # installed? last start, result
    python -m jobradar.schedule remove

The entry is built by the same functions as `show`'s (entry.py), so what is
installed is what `show` would have you paste, and the two can be mixed:
`remove` takes away a pasted entry too, `status` reads either.

One entry per user and machine, under one name (entry.TASK_NAME): installing
from a second copy of jobradar replaces the first copy's entry, and `status`
says when the installed entry starts another copy than this one.

What each scheduler is asked, and how:

- systemd: unit files in ~/.config/systemd/user, then ``systemctl --user``;
  ``loginctl enable-linger`` so it runs while you're logged out (a refusal
  there is reported, not fatal: it then runs while you're logged in).
- cron: the crontab, rewritten with ``crontab -`` (our lines are the ones
  starting ``-m jobradar.schedule run``; every other line is kept).
- launchd: the plist in ~/Library/LaunchAgents, then ``launchctl``.
- Task Scheduler, from Windows or from WSL: PowerShell's ScheduledTasks
  cmdlets through ``powershell.exe -EncodedCommand``, which takes the script
  as it is, with no quoting to get wrong.
"""

from __future__ import annotations

import base64
import json
import plistlib
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import ROOT, last_run_date
from .entry import (
    DEFAULT_TIME,
    LAUNCHD_LABEL,
    LINUX,
    MACOS,
    SYSTEMD_DIR,
    TASK_NAME,
    WINDOWS,
    WSL,
    Machine,
    protected_folder,
    cron_lines,
    job_args,
    parse_time,
    plist,
    systemd_units,
    this_machine,
    windows_script,
)

RUN_MARK = "-m jobradar.schedule run"  # in every entry's command, and only there

# Task Scheduler's own results, beside the job's exit codes.
_TASK_RUNNING = 0x41301
_TASK_NEVER_RUN = 0x41303
_TASK_TERMINATED = 0x41306
_TASK_ALREADY_RUNNING = 0x8004131F


class SchedulerError(RuntimeError):
    """The scheduler couldn't be reached, or refused: the message says which."""


class System:
    """What install, status and remove do to the machine. Tests replace it."""

    def run(self, argv: list[str], input: str | None = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                argv, input=input, capture_output=True, text=True,
                encoding="utf-8", errors="replace", check=False,
            )
        except OSError as exc:
            raise SchedulerError(f"couldn't start {argv[0]}: {exc}") from exc

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def read(self, path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return None

    def delete(self, path: Path) -> bool:
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True

    def which(self, name: str) -> str | None:
        return shutil.which(name)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass
class Status:
    """What the scheduler says about the entry."""

    scheduler: str  # "a systemd user timer"
    installed: bool
    time: str | None = None  # "08:00"
    practice: bool = False  # the test entry
    elsewhere: str | None = None  # what it starts, when that is another copy
    enabled: bool = True
    running: bool = False
    last_start: str | None = None  # "2026-12-01 08:00"
    last_result: int | None = None  # the job's exit code, or Task Scheduler's own
    next_start: str | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return self.last_result not in (None, 0, _TASK_RUNNING, _TASK_NEVER_RUN)


def result_text(code: int | None) -> str:
    return {
        0: "0, ok",
        1: "1, failed",
        130: "130, interrupted",
        _TASK_RUNNING: "running",
        _TASK_NEVER_RUN: "not started yet",
        _TASK_TERMINATED: "stopped by hand",
        _TASK_ALREADY_RUNNING: "not started: the one before was still running",
    }.get(code, f"{code} (0x{code:X})" if code and code > 255 else str(code))


def _ok(result: subprocess.CompletedProcess, what: str) -> str:
    if result.returncode != 0:
        said = (result.stderr or result.stdout or "").strip().splitlines()
        raise SchedulerError(f"{what} failed: {said[-1] if said else f'exit {result.returncode}'}")
    return result.stdout


_STAMP = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})")


def _stamp(text: str | None) -> str | None:
    """'Tue 2026-12-01 08:00:12 CET' or '2026-12-01T08:00:12' -> '2026-12-01 08:00'."""
    match = _STAMP.search(text or "")
    return f"{match.group(1)} {match.group(2)}" if match else None


def _hhmm(hour: int | str, minute: int | str) -> str:
    return f"{int(hour):02d}:{int(minute):02d}"


# ── systemd ──────────────────────────────────────────────────────────────────


class Systemd:
    name = "a systemd user timer"
    catch_up = "If the machine is off then, it starts at the next boot."

    def __init__(self, machine: Machine, system: System) -> None:
        self.m, self.system = machine, system
        folder = Path(machine.home) / SYSTEMD_DIR
        self.service = folder / f"{TASK_NAME}.service"
        self.timer = folder / f"{TASK_NAME}.timer"

    def _ctl(self, *args: str) -> str:
        return _ok(self.system.run(["systemctl", "--user", *args]), f"systemctl --user {' '.join(args)}")

    def _show(self, unit: str, *props: str) -> dict[str, str]:
        out = self.system.run(["systemctl", "--user", "show", unit, "-p", ",".join(props)])
        return dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)

    def install(self, hour: int, minute: int, args: tuple[str, ...], practice: bool) -> list[str]:
        service, timer = systemd_units(self.m, hour, minute, args)
        self.system.write(self.service, service)
        self.system.write(self.timer, timer)
        self._ctl("daemon-reload")
        self._ctl("enable", self.timer.name)
        # restart, not start: a timer already running keeps its old time.
        self._ctl("restart", self.timer.name)
        notes = []
        if practice:
            self._ctl("start", "--no-block", self.service.name)
        linger = self.system.run(["loginctl", "enable-linger"])  # this user
        if linger.returncode != 0:
            notes.append(
                "It runs while you are logged in: letting it run while you're logged out "
                f"(loginctl enable-linger) was refused: {(linger.stderr or '').strip()}"
            )
        return notes

    def remove(self) -> bool:
        if self.system.read(self.timer) is None and self.system.read(self.service) is None:
            return False
        self.system.run(["systemctl", "--user", "disable", "--now", self.timer.name])
        self.system.delete(self.timer)
        self.system.delete(self.service)
        self._ctl("daemon-reload")
        return True

    def status(self) -> Status:
        timer = self.system.read(self.timer)
        if timer is None:
            return Status(self.name, installed=False)
        service = self.system.read(self.service) or ""
        status = Status(self.name, installed=True)
        when = re.search(r"^OnCalendar=\S+ (\d{1,2}):(\d{2})", timer, re.M)
        if when:
            status.time = _hhmm(*when.groups())
        command = next((l for l in service.splitlines() if l.startswith("ExecStart=")), "")
        status.practice = "--practice" in command
        if self.m.python not in command.replace("%%", "%"):
            status.elsewhere = command.removeprefix("ExecStart=")
        t = self._show(self.timer.name, "UnitFileState", "NextElapseUSecRealtime", "LastTriggerUSec")
        s = self._show(
            self.service.name, "ActiveState", "ExecMainStartTimestamp",
            "ExecMainExitTimestamp", "ExecMainStatus",
        )
        status.enabled = t.get("UnitFileState", "enabled") in ("enabled", "")
        status.next_start = _stamp(t.get("NextElapseUSecRealtime"))
        status.running = s.get("ActiveState") in ("activating", "active")
        status.last_start = _stamp(s.get("ExecMainStartTimestamp")) or _stamp(t.get("LastTriggerUSec"))
        if _stamp(s.get("ExecMainExitTimestamp")):
            status.last_result = int(s.get("ExecMainStatus") or 0)
        elif status.last_start and not status.running:
            status.notes.append("Its result was before the last boot; systemd keeps it until then.")
        return status


# ── cron ─────────────────────────────────────────────────────────────────────


class Cron:
    name = "cron"
    catch_up = "If the machine is off then, it starts at the next boot."

    def __init__(self, machine: Machine, system: System) -> None:
        self.m, self.system = machine, system

    def _lines(self) -> list[str]:
        result = self.system.run(["crontab", "-l"])
        if result.returncode != 0:
            if "no crontab" in (result.stderr or "").lower():
                return []
            _ok(result, "crontab -l")
        return result.stdout.splitlines()

    @staticmethod
    def _ours(line: str) -> bool:
        return RUN_MARK in line and not line.lstrip().startswith("#")

    def _write(self, lines: list[str]) -> None:
        _ok(self.system.run(["crontab", "-"], input="".join(l + "\n" for l in lines)), "crontab -")

    def install(self, hour: int, minute: int, args: tuple[str, ...], practice: bool) -> list[str]:
        kept = [l for l in self._lines() if not self._ours(l)]
        self._write(kept + cron_lines(self.m, hour, minute, args))
        return ["Cron keeps no result; each run's record is in reports/runs.jsonl."]

    def remove(self) -> bool:
        lines = self._lines()
        kept = [l for l in lines if not self._ours(l)]
        if len(kept) == len(lines):
            return False
        self._write(kept)
        return True

    def status(self) -> Status:
        ours = [l for l in self._lines() if self._ours(l)]
        if not ours:
            return Status(self.name, installed=False)
        status = Status(self.name, installed=True)
        for line in ours:
            daily = re.match(r"^(\d{1,2}) (\d{1,2}) \* \* \* ", line)
            if daily:
                status.time = _hhmm(daily.group(2), daily.group(1))
        status.practice = any("--practice" in l for l in ours)
        if not all(self.m.python in l.replace("\\%", "%") for l in ours):
            status.elsewhere = ours[0]
        status.notes.append("Cron keeps no result; each run's record is in reports/runs.jsonl.")
        return status


# ── launchd ──────────────────────────────────────────────────────────────────


class Launchd:
    name = "a launchd agent"
    catch_up = "If the Mac is asleep then, it starts when it wakes; if it is off, when you log in."

    def __init__(self, machine: Machine, system: System) -> None:
        self.m, self.system = machine, system
        self.path = Path(machine.home) / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        self.domain = f"gui/{machine.uid}"
        self.target = f"{self.domain}/{LAUNCHD_LABEL}"

    def install(self, hour: int, minute: int, args: tuple[str, ...], practice: bool) -> list[str]:
        self.system.write(self.path, plist(self.m, hour, minute, args))
        self.system.run(["launchctl", "bootout", self.target])
        # bootout can return before the agent is gone, and bootstrap refuses
        # one still loaded: a few tries.
        for attempt in range(5):
            result = self.system.run(["launchctl", "bootstrap", self.domain, str(self.path)])
            if result.returncode == 0:
                break
            self.system.sleep(1)
        _ok(result, "launchctl bootstrap")
        notes = []
        protected = protected_folder(self.m)
        if protected:
            notes.append(
                f"Your copy is in {protected}, which macOS keeps from background jobs: "
                "the job will fail there. Move the copy (to ~/jobradar, say) and install "
                "again, or give this Python Full Disk Access in System Settings > Privacy "
                f"& Security: {Path(self.m.python).resolve()}"
            )
        if not practice:
            notes.append(
                "It has started once already, as it does at every login: before the time, "
                "or after today's run, such a start does nothing."
            )
        return notes

    def remove(self) -> bool:
        loaded = self.system.run(["launchctl", "bootout", self.target]).returncode == 0
        return self.system.delete(self.path) or loaded

    def status(self) -> Status:
        text = self.system.read(self.path)
        if text is None:
            return Status(self.name, installed=False)
        status = Status(self.name, installed=True)
        try:
            data = plistlib.loads(text.encode("utf-8"))
        except Exception:  # noqa: BLE001 - a hand-edited plist: say so, go on
            data = {}
            status.notes.append(f"{self.path} doesn't parse as a plist.")
        when = data.get("StartCalendarInterval") or {}
        if isinstance(when, dict) and "Hour" in when:
            status.time = _hhmm(when["Hour"], when.get("Minute", 0))
        program = [str(w) for w in data.get("ProgramArguments") or []]
        status.practice = "--practice" in program
        if program and program[0] != self.m.python:
            status.elsewhere = " ".join(program)
        printed = self.system.run(["launchctl", "print", self.target])
        if printed.returncode != 0:
            status.enabled = False
            status.notes.append("The file is there but not loaded: install again to load it.")
            return status
        status.running = bool(re.search(r"^\s*state = running", printed.stdout, re.M))
        code = re.search(r"last exit code = (\d+)", printed.stdout)
        if code:
            status.last_result = int(code.group(1))
        return status


# ── Task Scheduler, from Windows or WSL ─────────────────────────────────────

# Errors come back as one line on stdout: with -EncodedCommand, PowerShell
# writes its own error records to stderr as CLIXML.
_PS_PRELUDE = [
    "$ErrorActionPreference = 'Stop'",
    "$ProgressPreference = 'SilentlyContinue'",
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
    "try {",
]
_PS_END = ["} catch { Write-Output ('ERROR: ' + $_.Exception.Message); exit 1 }"]

_PS_STATUS = [
    f"$t = Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue",
    "if ($null -eq $t) { 'null'; exit 0 }",
    "$i = Get-ScheduledTaskInfo -InputObject $t",
    "$a = $t.Actions | Select-Object -First 1",
    "$g = $t.Triggers | Select-Object -First 1",
    "function Stamp($d) { if ($d -and $d.Year -gt 2000) { $d.ToString('yyyy-MM-ddTHH:mm:ss') } else { $null } }",
    "[pscustomobject]@{ execute = $a.Execute; arguments = $a.Arguments; "
    "start = $g.StartBoundary; state = [string]$t.State; last_run = (Stamp $i.LastRunTime); "
    "last_result = $i.LastTaskResult; next_run = (Stamp $i.NextRunTime) } | ConvertTo-Json -Compress",
]


class TaskScheduler:
    catch_up = "If the PC is off then, it starts as soon as it can."

    def __init__(self, machine: Machine, system: System) -> None:
        self.m, self.system = machine, system
        self.wsl = machine.platform == WSL
        self.name = "a Windows Task Scheduler task"

    def _powershell(self) -> str:
        found = self.system.which("powershell.exe") or self.system.which("powershell")
        if found:
            return found
        if self.wsl:
            # WSL puts Windows on the PATH by default; this is where it lives.
            path = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
            if Path(path).exists():
                return path
            raise SchedulerError(
                "powershell.exe isn't reachable from WSL (Windows interop off?). "
                "Use `python -m jobradar.schedule show` and paste the entry into "
                "PowerShell on Windows."
            )
        return "powershell.exe"

    def _run(self, lines: list[str], what: str) -> str:
        script = "\n".join(_PS_PRELUDE + lines + _PS_END)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        result = self.system.run([
            self._powershell(), "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded,
        ])
        error = next((l for l in result.stdout.splitlines() if l.startswith("ERROR: ")), None)
        if error:
            raise SchedulerError(f"{what} failed: {error.removeprefix('ERROR: ')}")
        return _ok(result, what)

    def install(self, hour: int, minute: int, args: tuple[str, ...], practice: bool) -> list[str]:
        lines = windows_script(self.m, hour, minute, args, wsl=self.wsl)
        lines[-1] += " | Out-Null"
        if practice:
            lines.append(f"Start-ScheduledTask -TaskName '{TASK_NAME}'")
        self._run(lines, "registering the task")
        notes = ["It runs while you're logged in to Windows."]
        if self.wsl:
            notes.append(
                "A console window stays open while it runs, since wsl.exe is a console "
                "program. Leave it be: Ctrl+C or closing it stops the run."
            )
        return notes

    def remove(self) -> bool:
        out = self._run([
            f"$t = Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue",
            "if ($null -eq $t) { 'absent' } else { "
            f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false; 'removed' }}",
        ], "removing the task")
        return "removed" in out

    def status(self) -> Status:
        out = self._run(_PS_STATUS, "asking Task Scheduler").strip()
        data = json.loads(out.splitlines()[-1]) if out else None
        if not data:
            return Status(self.name, installed=False)
        status = Status(self.name, installed=True)
        when = re.search(r"T(\d{2}):(\d{2})", data.get("start") or "")
        if when:
            status.time = _hhmm(*when.groups())
        execute = (data.get("execute") or "").strip('"')
        arguments = data.get("arguments") or ""
        status.practice = "--practice" in arguments
        if self.wsl:
            ours = self.m.python in arguments and (not self.m.distro or self.m.distro in arguments)
        else:
            ours = execute.lower() == self.m.python.lower()
        if not ours:
            status.elsewhere = f"{execute} {arguments}".strip()
        status.enabled = data.get("state") != "Disabled"
        status.running = data.get("state") == "Running"
        status.last_start = _stamp(data.get("last_run"))
        status.next_start = _stamp(data.get("next_run"))
        if data.get("last_result") is not None:
            status.last_result = int(data["last_result"])
        return status


def scheduler_for(machine: Machine, system: System | None = None):
    system = system or System()
    if machine.platform in (WINDOWS, WSL):
        return TaskScheduler(machine, system)
    if machine.platform == MACOS:
        return Launchd(machine, system)
    if machine.platform == LINUX and machine.systemd:
        return Systemd(machine, system)
    return Cron(machine, system)


# ── reading it out ───────────────────────────────────────────────────────────

INSTALL = "python -m jobradar.schedule install"


def render_status(status: Status, last_search: str | None) -> str:
    """What `status` prints. Pure."""
    if not status.installed:
        lines = [
            f"Not installed: nothing on this machine starts the job ({status.scheduler}).",
            f"Set it up: {INSTALL} [--time HH:MM]",
        ]
    else:
        when = f"every day at {status.time}" if status.time else "at a time it doesn't say"
        lines = [f"Installed: {status.scheduler}, starting the job {when}."]
        if status.practice:
            lines.append(
                "This is the TEST entry: it starts practice runs, not searches. When it has "
                f"done its job, put the real one in its place: {INSTALL}"
            )
        if status.elsewhere:
            lines.append(
                f"It starts another copy of jobradar: {status.elsewhere}. To have it start "
                f"this one, run {INSTALL} here."
            )
        if not status.enabled:
            lines.append("It is disabled in the scheduler, so it never starts.")
        if status.running:
            lines.append("Last start:  running now")
        elif status.last_start or status.last_result not in (None, _TASK_NEVER_RUN):
            lines.append(
                f"Last start:  {status.last_start or 'time not known'}"
                + (f", result {result_text(status.last_result)}" if status.last_result is not None else "")
            )
        else:
            lines.append("Last start:  none yet")
        if status.next_start:
            lines.append(f"Next start:  {status.next_start}")
        if status.failed:
            lines.append(
                "The last start failed: the failure notice says why (with email set up), "
                "or run it by hand: python -m jobradar.schedule run --force"
            )
        lines += status.notes
    lines.append(f"Last search on record: {last_search or 'none yet'} (reports/runs.jsonl)")
    return "\n".join(lines) + "\n"


def current_status(machine: Machine | None = None) -> Status:
    """The entry on this machine, as its scheduler reports it. Raises
    SchedulerError when the scheduler can't be asked."""
    machine = machine or this_machine()
    return scheduler_for(machine).status()


def _last_search(root: Path) -> str | None:
    try:
        last = last_run_date(root / "reports")
    except OSError:
        return None
    return last.isoformat() if last else None


# ── the commands ─────────────────────────────────────────────────────────────


def _practice_time(now: datetime) -> str:
    """Cron can't start a line on request: the test entry's time is a few
    minutes ahead instead."""
    soon = now + timedelta(minutes=3)
    return f"{soon:%H:%M}"


def install_main(time_text: str | None, *, practice: bool = False, machine: Machine | None = None,
                 system: System | None = None, now: datetime | None = None) -> int:
    machine = machine or this_machine()
    scheduler = scheduler_for(machine, system)
    cron = isinstance(scheduler, Cron)
    if time_text is None:
        time_text = _practice_time(now or datetime.now()) if practice and cron else DEFAULT_TIME
    hour, minute = parse_time(time_text)
    try:
        notes = scheduler.install(hour, minute, job_args(time_text, practice=practice), practice)
    except SchedulerError as exc:
        print(f"Not installed: {exc}")
        print("To set it up by hand instead: python -m jobradar.schedule show")
        return 1
    at = _hhmm(hour, minute)
    if practice:
        started = (
            f"Cron starts it at {at}, in a few minutes." if cron
            else "The scheduler has started it already: no need to wait for a time."
        )
        lines = [
            f"Installed the TEST entry: {scheduler.name} that starts the job as a practice "
            "run (three made-up sample postings, real Claude calls, a few cents).",
            started,
            "",
            "When it has finished (a few minutes), check: python -m jobradar.schedule status",
            "A result of 0, a new reports/practice.md and, with email set up, a test email "
            "mean the scheduler can start the job. Then put the real entry in its place:",
            f"    {INSTALL} [--time HH:MM]",
            "Don't leave the test entry in place: it would start a practice run every day.",
        ]
    else:
        lines = [
            f"Installed: {scheduler.name} that starts the job every day at {at}.",
            f"{scheduler.catch_up} It never searches before {at}.",
            "Whether it searches on a given day is your schedule in config/search.yaml.",
            "",
            "Check on it: python -m jobradar.schedule status",
            "Remove it:   python -m jobradar.schedule remove",
        ]
    if notes:
        lines += ["", *notes]
    print("\n".join(lines))
    return 0


def status_main(*, machine: Machine | None = None, system: System | None = None,
                root: Path = ROOT) -> int:
    machine = machine or this_machine()
    scheduler = scheduler_for(machine, system)
    try:
        status = scheduler.status()
    except SchedulerError as exc:
        print(f"Couldn't ask {scheduler.name.removeprefix('a ')}: {exc}")
        return 1
    print(render_status(status, _last_search(root)), end="")
    return 0


def remove_main(*, machine: Machine | None = None, system: System | None = None) -> int:
    machine = machine or this_machine()
    scheduler = scheduler_for(machine, system)
    try:
        removed = scheduler.remove()
    except SchedulerError as exc:
        print(f"Not removed: {exc}")
        return 1
    print(
        f"Removed {scheduler.name}: nothing starts the job any more." if removed
        else f"Nothing to remove: no {scheduler.name.removeprefix('a ')} for the job here."
    )
    return 0
