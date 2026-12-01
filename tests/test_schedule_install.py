"""`python -m jobradar.schedule install / status / remove` (schedule/install.py).
The scheduler is never asked for real: a FakeSystem keeps the files in memory
and answers each command as the scheduler would."""

import base64
import json
import plistlib
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from jobradar import doctor
from jobradar.schedule import __main__ as schedule_cli
from jobradar.schedule import install
from jobradar.schedule.entry import LINUX, MACOS, WINDOWS, WSL, Machine
from jobradar.schedule.install import (
    Cron,
    Launchd,
    SchedulerError,
    Status,
    Systemd,
    TaskScheduler,
    install_main,
    remove_main,
    render_status,
    scheduler_for,
    status_main,
)

LINUX_BOX = Machine(LINUX, "/home/ann/jr/.venv/bin/python", "/home/ann/jr", home="/home/ann")
CRON_BOX = Machine(LINUX, "/home/ann/jr/py", "/home/ann/jr", systemd=False, home="/home/ann")
MAC = Machine(MACOS, "/Users/ann/jr/.venv/bin/python", "/Users/ann/jr", home="/Users/ann", uid=501)
PC = Machine(WINDOWS, r"C:\jr\.venv\Scripts\pythonw.exe", r"C:\jr")
WSL_BOX = Machine(WSL, "/home/ann/jr/.venv/bin/python", "/home/ann/jr", distro="Ubuntu")


class FakeSystem(install.System):
    def __init__(self, answers=None):
        self.files: dict[Path, str] = {}
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []
        # first word(s) of a command -> (code, stdout, stderr), or a callable
        self.answers = answers or {}

    def run(self, argv, input=None):
        self.calls.append(list(argv))
        self.inputs.append(input)
        for prefix, answer in self.answers.items():
            if " ".join(argv).startswith(prefix):
                if callable(answer):
                    answer = answer(argv, input)
                code, out, err = answer
                return subprocess.CompletedProcess(argv, code, out, err)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def write(self, path, text):
        self.files[Path(path)] = text

    def read(self, path):
        return self.files.get(Path(path))

    def delete(self, path):
        return self.files.pop(Path(path), None) is not None

    def which(self, name):
        return "powershell.exe" if name == "powershell.exe" else None

    def sleep(self, seconds):
        pass

    def ran(self, *words):
        return any(call[: len(words)] == list(words) for call in self.calls)


def script(call: list[str]) -> str:
    """The PowerShell a call ran, decoded from -EncodedCommand."""
    return base64.b64decode(call[call.index("-EncodedCommand") + 1]).decode("utf-16-le")


# ── systemd ──────────────────────────────────────────────────────────────────


UNITS = Path("/home/ann/.config/systemd/user")


def test_systemd_install_writes_the_units_and_starts_the_timer():
    system = FakeSystem()
    notes = Systemd(LINUX_BOX, system).install(7, 30, ("-m", "jobradar.schedule", "run", "--not-before", "07:30"), False)
    timer = system.files[UNITS / "jobradar.timer"]
    service = system.files[UNITS / "jobradar.service"]
    assert "OnCalendar=*-*-* 07:30:00" in timer and "Persistent=true" in timer
    assert "--not-before 07:30" in service
    for words in (("daemon-reload",), ("enable", "jobradar.timer"), ("restart", "jobradar.timer")):
        assert system.ran("systemctl", "--user", *words)
    assert system.ran("loginctl", "enable-linger")
    assert not system.ran("systemctl", "--user", "start")  # the real entry waits for its time
    assert notes == []


def test_systemd_practice_install_starts_it_at_once():
    system = FakeSystem()
    Systemd(LINUX_BOX, system).install(8, 0, ("-m", "jobradar.schedule", "run", "--practice"), True)
    assert system.ran("systemctl", "--user", "start", "--no-block", "jobradar.service")


def test_systemd_linger_refused_is_a_note_not_a_failure():
    system = FakeSystem({"loginctl": (1, "", "Access denied")})
    notes = Systemd(LINUX_BOX, system).install(8, 0, ("run",), False)
    assert "runs while you are logged in" in notes[0] and "Access denied" in notes[0]


def test_systemd_a_refusal_is_an_error_naming_the_command():
    system = FakeSystem({"systemctl --user enable": (1, "", "Failed to connect to bus")})
    with pytest.raises(SchedulerError, match="enable jobradar.timer failed: Failed to connect to bus"):
        Systemd(LINUX_BOX, system).install(8, 0, ("run",), False)


def test_systemd_status_reads_back_what_was_installed():
    system = FakeSystem({
        "systemctl --user show jobradar.timer": (0, (
            "UnitFileState=enabled\n"
            "NextElapseUSecRealtime=Wed 2026-12-02 07:30:00 CET\n"
            "LastTriggerUSec=Tue 2026-12-01 07:30:01 CET\n"), ""),
        "systemctl --user show jobradar.service": (0, (
            "ActiveState=inactive\n"
            "ExecMainStartTimestamp=Tue 2026-12-01 07:30:01 CET\n"
            "ExecMainExitTimestamp=Tue 2026-12-01 07:41:12 CET\n"
            "ExecMainStatus=1\n"), ""),
    })
    scheduler = Systemd(LINUX_BOX, system)
    scheduler.install(7, 30, ("-m", "jobradar.schedule", "run", "--not-before", "07:30"), False)
    status = scheduler.status()
    assert (status.installed, status.time, status.practice, status.elsewhere) == (True, "07:30", False, None)
    assert status.last_start == "2026-12-01 07:30"
    assert status.next_start == "2026-12-02 07:30"
    assert status.last_result == 1 and status.failed


def test_systemd_status_not_installed():
    assert not Systemd(LINUX_BOX, FakeSystem()).status().installed


def test_systemd_status_sees_another_copy():
    system = FakeSystem()
    other = Machine(LINUX, "/home/ann/old/.venv/bin/python", "/home/ann/old", home="/home/ann")
    Systemd(other, system).install(8, 0, ("-m", "jobradar.schedule", "run"), False)
    status = Systemd(LINUX_BOX, system).status()
    assert "/home/ann/old/.venv/bin/python" in status.elsewhere


def test_systemd_remove():
    system = FakeSystem()
    scheduler = Systemd(LINUX_BOX, system)
    assert scheduler.remove() is False  # nothing there
    scheduler.install(8, 0, ("run",), False)
    assert scheduler.remove() is True
    assert system.files == {}
    assert system.ran("systemctl", "--user", "disable", "--now", "jobradar.timer")


# ── cron ─────────────────────────────────────────────────────────────────────


def crontab_system(initial: str | None):
    """A crontab that `crontab -` replaces and `crontab -l` lists."""
    table = {"text": initial}

    def listing(argv, input):
        if table["text"] is None:
            return 1, "", "no crontab for ann\n"
        return 0, table["text"], ""

    def replace(argv, input):
        table["text"] = input
        return 0, "", ""

    return FakeSystem({"crontab -l": listing, "crontab -": replace}), table


def test_cron_install_keeps_other_lines_and_replaces_its_own():
    system, table = crontab_system("MAILTO=ann\n0 3 * * * backup.sh\n")
    scheduler = Cron(CRON_BOX, system)
    scheduler.install(8, 0, ("-m", "jobradar.schedule", "run", "--not-before", "08:00"), False)
    scheduler.install(6, 45, ("-m", "jobradar.schedule", "run", "--not-before", "06:45"), False)
    lines = table["text"].splitlines()
    assert lines[:2] == ["MAILTO=ann", "0 3 * * * backup.sh"]
    assert lines[2].startswith("45 6 * * * cd /home/ann/jr && /home/ann/jr/py -m jobradar.schedule run")
    assert lines[3].startswith("@reboot ")
    assert len(lines) == 4
    status = scheduler.status()
    assert (status.installed, status.time, status.elsewhere) == (True, "06:45", None)


def test_cron_without_a_crontab_yet():
    system, table = crontab_system(None)
    scheduler = Cron(CRON_BOX, system)
    assert not scheduler.status().installed
    scheduler.install(8, 0, ("-m", "jobradar.schedule", "run"), False)
    assert "jobradar.schedule run" in table["text"]


def test_cron_remove_takes_only_its_lines():
    system, table = crontab_system("0 3 * * * backup.sh\n# -m jobradar.schedule run, a note\n")
    scheduler = Cron(CRON_BOX, system)
    assert scheduler.remove() is False
    scheduler.install(8, 0, ("-m", "jobradar.schedule", "run"), False)
    assert scheduler.remove() is True
    assert table["text"] == "0 3 * * * backup.sh\n# -m jobradar.schedule run, a note\n"


def test_cron_practice_install_is_set_a_few_minutes_ahead(capsys):
    system, table = crontab_system("")
    install_main(None, practice=True, machine=CRON_BOX, system=system, now=datetime(2026, 12, 1, 23, 58))
    assert table["text"].startswith("1 0 * * * ")  # 00:01, past midnight
    assert "--practice" in table["text"]
    assert "Cron starts it at 00:01" in capsys.readouterr().out


# ── launchd ──────────────────────────────────────────────────────────────────

PLIST = Path("/Users/ann/Library/LaunchAgents/local.jobradar.schedule.plist")


def test_launchd_install_writes_the_plist_and_reloads_it():
    system = FakeSystem()
    notes = Launchd(MAC, system).install(7, 0, ("-m", "jobradar.schedule", "run", "--not-before", "07:00"), False)
    data = plistlib.loads(system.files[PLIST].encode("utf-8"))
    assert data["RunAtLoad"] is True
    assert system.calls[0] == ["launchctl", "bootout", "gui/501/local.jobradar.schedule"]
    assert system.calls[1] == ["launchctl", "bootstrap", "gui/501", str(PLIST)]
    assert any("started once already" in n for n in notes)


def test_launchd_bootstrap_is_retried_while_the_old_agent_unloads():
    tries = iter([(5, "", "Bootstrap failed: 5: Input/output error"), (0, "", "")])
    system = FakeSystem({"launchctl bootstrap": lambda argv, input: next(tries)})
    Launchd(MAC, system).install(7, 0, ("run",), False)
    assert sum(c[1] == "bootstrap" for c in system.calls) == 2


def test_launchd_bootstrap_refused_for_good():
    system = FakeSystem({"launchctl bootstrap": (5, "", "Bootstrap failed: 5: Input/output error")})
    with pytest.raises(SchedulerError, match="Input/output error"):
        Launchd(MAC, system).install(7, 0, ("run",), False)


def test_launchd_warns_about_a_protected_folder():
    machine = Machine(MACOS, "/Users/ann/Documents/jr/py", "/Users/ann/Documents/jr", home="/Users/ann", uid=501)
    notes = Launchd(machine, FakeSystem()).install(7, 0, ("run",), True)
    assert any("~/Documents" in n for n in notes)


def test_launchd_status():
    system = FakeSystem({"launchctl print": (0, "\tstate = not running\n\tlast exit code = 0\n", "")})
    scheduler = Launchd(MAC, system)
    scheduler.install(7, 0, ("-m", "jobradar.schedule", "run", "--practice"), True)
    status = scheduler.status()
    assert (status.time, status.practice, status.last_result, status.running) == ("07:00", True, 0, False)


def test_launchd_status_file_without_the_agent_loaded():
    system = FakeSystem({"launchctl print": (113, "", "Could not find service")})
    scheduler = Launchd(MAC, system)
    scheduler.install(7, 0, ("run",), False)
    status = scheduler.status()
    assert status.installed and not status.enabled
    assert "not loaded" in status.notes[0]


def test_launchd_remove():
    system = FakeSystem({"launchctl bootout": (3, "", "No such process")})
    scheduler = Launchd(MAC, system)
    assert scheduler.remove() is False
    scheduler.install(7, 0, ("run",), False)
    assert scheduler.remove() is True and PLIST not in system.files


# ── Task Scheduler ───────────────────────────────────────────────────────────


def test_windows_install_runs_the_entry_script():
    system = FakeSystem()
    notes = TaskScheduler(PC, system).install(7, 30, ("-m", "jobradar.schedule", "run", "--not-before", "07:30"), False)
    [call] = system.calls
    assert call[0] == "powershell.exe" and "-NonInteractive" in call
    text = script(call)
    assert "-Argument '-m jobradar.schedule run --not-before 07:30'" in text
    assert "-StartWhenAvailable" in text
    assert "-Force | Out-Null" in text
    assert "Start-ScheduledTask" not in text
    assert notes == ["It runs while you're logged in to Windows."]


def test_wsl_practice_install_starts_the_task_and_warns_about_the_window():
    system = FakeSystem()
    notes = TaskScheduler(WSL_BOX, system).install(8, 0, ("-m", "jobradar.schedule", "run", "--practice"), True)
    text = script(system.calls[0])
    assert "-Execute 'wsl.exe'" in text and "--practice" in text
    assert text.rstrip().splitlines()[-2] == "Start-ScheduledTask -TaskName 'jobradar'"
    assert any("Ctrl+C" in n for n in notes)


def test_a_powershell_error_is_reported_in_its_own_words():
    system = FakeSystem({"powershell.exe": (1, "ERROR: Access is denied.\n", "#< CLIXML ...")})
    with pytest.raises(SchedulerError, match="registering the task failed: Access is denied."):
        TaskScheduler(PC, system).install(8, 0, ("run",), False)


def task_info(**fields):
    data = {
        "execute": PC.python, "arguments": "-m jobradar.schedule run --not-before 07:30",
        "start": "2026-11-30T07:30:00", "state": "Ready", "last_run": "2026-12-01T07:30:02",
        "last_result": 0, "next_run": "2026-12-02T07:30:00",
    }
    data.update(fields)
    return FakeSystem({"powershell.exe": (0, json.dumps(data) + "\n", "")})


def test_windows_status_reads_the_task():
    status = TaskScheduler(PC, task_info()).status()
    assert (status.installed, status.time, status.practice, status.elsewhere) == (True, "07:30", False, None)
    assert (status.last_start, status.last_result, status.next_start) == ("2026-12-01 07:30", 0, "2026-12-02 07:30")
    assert not status.failed


def test_windows_status_not_installed():
    system = FakeSystem({"powershell.exe": (0, "null\n", "")})
    assert not TaskScheduler(PC, system).status().installed


def test_windows_status_case_insensitive_paths_and_another_copy():
    assert TaskScheduler(PC, task_info(execute=PC.python.upper())).status().elsewhere is None
    other = TaskScheduler(PC, task_info(execute=r"C:\old\.venv\Scripts\pythonw.exe")).status()
    assert other.elsewhere.startswith(r"C:\old")


def test_windows_status_never_run_and_running_are_not_failures():
    never = TaskScheduler(PC, task_info(last_run=None, last_result=0x41303)).status()
    assert not never.failed and install.result_text(never.last_result) == "not started yet"
    running = TaskScheduler(PC, task_info(state="Running", last_result=0x41301)).status()
    assert running.running and not running.failed


def test_wsl_status_matches_on_the_linux_python_and_distro():
    args = "-d Ubuntu --exec /home/ann/jr/.venv/bin/python -m jobradar.schedule run --practice"
    status = TaskScheduler(WSL_BOX, task_info(execute="wsl.exe", arguments=args)).status()
    assert status.elsewhere is None and status.practice
    other = args.replace("Ubuntu", "Debian")
    assert TaskScheduler(WSL_BOX, task_info(execute="wsl.exe", arguments=other)).status().elsewhere


def test_windows_remove():
    system = FakeSystem({"powershell.exe": (0, "removed\n", "")})
    assert TaskScheduler(PC, system).remove() is True
    assert "Unregister-ScheduledTask -TaskName 'jobradar' -Confirm:$false" in script(system.calls[0])
    assert TaskScheduler(PC, FakeSystem({"powershell.exe": (0, "absent\n", "")})).remove() is False


def test_wsl_without_powershell_says_to_paste_instead(monkeypatch):
    system = FakeSystem()
    system.which = lambda name: None
    monkeypatch.setattr(Path, "exists", lambda self: False)
    with pytest.raises(SchedulerError, match="show"):
        TaskScheduler(WSL_BOX, system).status()


def test_scheduler_for_each_machine():
    kinds = [type(scheduler_for(m, FakeSystem())) for m in (LINUX_BOX, CRON_BOX, MAC, PC, WSL_BOX)]
    assert kinds == [Systemd, Cron, Launchd, TaskScheduler, TaskScheduler]


# ── what the commands print ──────────────────────────────────────────────────


def test_status_not_installed():
    text = render_status(Status("a systemd user timer", installed=False), None)
    assert "Not installed" in text and "schedule install" in text
    assert "Last search on record: none yet" in text


def test_status_of_the_test_entry_says_to_replace_it():
    status = Status("cron", installed=True, time="08:00", practice=True)
    assert "TEST entry" in render_status(status, "2026-12-01")


def test_status_of_an_entry_not_started_yet():
    status = Status("x", installed=True, time="08:00", last_result=0x41303, next_start="2026-12-02 08:00")
    text = render_status(status, None)
    assert "Last start:  none yet" in text and "Next start:  2026-12-02 08:00" in text


def test_status_of_a_failed_start():
    status = Status("a launchd agent", installed=True, time="08:00", last_result=1, last_start="2026-12-01 08:00")
    text = render_status(status, "2026-11-30")
    assert "Last start:  2026-12-01 08:00, result 1, failed" in text
    assert "run --force" in text
    assert "Last search on record: 2026-11-30" in text


def test_status_of_another_copy_and_disabled():
    status = Status("cron", installed=True, elsewhere="/old/py -m jobradar.schedule run", enabled=False)
    text = render_status(status, None)
    assert "another copy of jobradar: /old/py" in text
    assert "disabled" in text


def test_install_prints_what_it_did(capsys):
    system = FakeSystem()
    assert install_main("07:30", machine=LINUX_BOX, system=system) == 0
    out = capsys.readouterr().out
    assert "starts the job every day at 07:30" in out
    assert "never searches before 07:30" in out
    assert "schedule status" in out and "schedule remove" in out


def test_install_practice_says_what_to_check_and_what_next(capsys):
    install_main(None, practice=True, machine=PC, system=FakeSystem())
    out = capsys.readouterr().out
    assert "TEST entry" in out and "started it already" in out
    assert "reports/practice.md" in out
    assert "Don't leave the test entry in place" in out


def test_install_refused_says_so_and_offers_show(capsys):
    system = FakeSystem({"powershell.exe": (1, "ERROR: Access is denied.\n", "")})
    assert install_main(None, machine=PC, system=system) == 1
    out = capsys.readouterr().out
    assert "Not installed: registering the task failed: Access is denied." in out
    assert "schedule show" in out


def test_status_and_remove_commands(capsys, tmp_path):
    system = FakeSystem({"powershell.exe": (0, "null\n", "")})
    assert status_main(machine=PC, system=system, root=tmp_path) == 0
    assert "Not installed" in capsys.readouterr().out
    assert remove_main(machine=PC, system=FakeSystem({"powershell.exe": (0, "absent\n", "")})) == 0
    assert "Nothing to remove" in capsys.readouterr().out


def test_status_when_the_scheduler_cant_be_asked(capsys, tmp_path):
    system = FakeSystem({"powershell.exe": (1, "", "boom")})
    assert status_main(machine=PC, system=system, root=tmp_path) == 1
    assert "Couldn't ask" in capsys.readouterr().out


def test_the_commands_are_wired(monkeypatch):
    seen = []
    monkeypatch.setattr(install, "install_main", lambda time, practice: seen.append(("install", time, practice)) or 0)
    monkeypatch.setattr(install, "status_main", lambda: seen.append(("status",)) or 0)
    monkeypatch.setattr(install, "remove_main", lambda: seen.append(("remove",)) or 0)
    schedule_cli.main(["install", "--time", "6:15"])
    schedule_cli.main(["install", "--practice"])
    schedule_cli.main(["status"])
    schedule_cli.main(["remove"])
    assert seen == [("install", "6:15", False), ("install", None, True), ("status",), ("remove",)]


# ── the doctor ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "status, level, words",
    [
        (Status("x", installed=False), doctor.OK, "not set up"),
        (Status("x", installed=True, time="08:00", last_start="2026-12-01 08:00", last_result=0), doctor.OK,
         "every day at 08:00; last start 2026-12-01 08:00, ok"),
        (Status("x", installed=True, time="08:00"), doctor.OK, "not started yet"),
        (Status("x", installed=True, practice=True), doctor.WARN, "test entry"),
        (Status("x", installed=True, elsewhere="/old/py"), doctor.WARN, "another copy"),
        (Status("x", installed=True, enabled=False), doctor.WARN, "disabled"),
        (Status("x", installed=True, last_result=1), doctor.WARN, "last start failed (1, failed)"),
    ],
)
def test_the_doctor_line(monkeypatch, status, level, words):
    monkeypatch.setattr(install, "current_status", lambda machine=None: status)
    check = doctor.check_schedule()
    assert (check.name, check.level) == ("Schedule", level)
    assert words in check.message


def test_the_doctor_when_the_scheduler_cant_be_asked(monkeypatch):
    def refuse(machine=None):
        raise SchedulerError("powershell.exe isn't reachable")

    monkeypatch.setattr(install, "current_status", refuse)
    assert doctor.check_schedule().level == doctor.OK
