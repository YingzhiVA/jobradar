"""The scheduler entry `python -m jobradar.schedule show` prints, per platform
(jobradar.schedule.entry). What is pasted has to work as pasted: these check
the parts that break silently (quoting, heredocs, the catch-up settings)."""

import plistlib
import re
import sys
from types import SimpleNamespace

import pytest

from jobradar.schedule import __main__ as schedule_cli
from jobradar.schedule import entry
from jobradar.schedule.entry import (
    LINUX,
    MACOS,
    RULE,
    WINDOWS,
    WSL,
    Machine,
    parse_time,
    render,
)

LINUX_BOX = Machine(LINUX, "/home/ann/jobradar/.venv/bin/python", "/home/ann/jobradar")
MAC = Machine(
    MACOS, "/Users/ann/jobradar/.venv/bin/python", "/Users/ann/jobradar", home="/Users/ann"
)
PC = Machine(
    WINDOWS, r"C:\Users\ann\jobradar\.venv\Scripts\pythonw.exe", r"C:\Users\ann\jobradar"
)
WSL_BOX = Machine(
    WSL, "/home/ann/jobradar/.venv/bin/python", "/home/ann/jobradar", distro="Ubuntu"
)


def prose(text: str) -> str:
    """The text with its wrapping undone, for phrases a line break may split."""
    return " ".join(text.split())


def paste_block(text: str) -> list[str]:
    """The lines between the two rules: what the user pastes."""
    lines = text.splitlines()
    first = lines.index(RULE)
    return lines[first + 1: lines.index(RULE, first + 1)]


def heredocs(text: str) -> dict[str, str]:
    """{file written: its content}, as the shell would write them."""
    return {
        name: body + "\n"
        for name, body in re.findall(r"cat > (\S+) <<'EOF'\n(.*?)\nEOF\n", text, re.S)
    }


# ── the time ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text, expected", [("08:00", (8, 0)), ("7:30", (7, 30)), ("23:59", (23, 59))])
def test_times_on_a_24_hour_clock(text, expected):
    assert parse_time(text) == expected


@pytest.mark.parametrize("text", ["24:00", "8", "08:60", "8am", ""])
def test_anything_else_is_refused(text):
    with pytest.raises(ValueError):
        parse_time(text)


# ── every platform ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "machine", [LINUX_BOX, MAC, PC, WSL_BOX, Machine(LINUX, "/p", "/r", systemd=False)]
)
def test_what_is_pasted_has_no_comment_lines(machine):
    # zsh, the macOS default shell, doesn't take comments typed at its prompt.
    assert not [l for l in paste_block(render(machine)) if l.lstrip().startswith("#")]


@pytest.mark.parametrize("machine", [LINUX_BOX, MAC, PC, WSL_BOX])
def test_every_entry_says_the_cadence_lives_in_the_config(machine):
    assert "config/search.yaml" in prose(render(machine))


# ── Linux ────────────────────────────────────────────────────────────────────


def test_systemd_timer_fires_daily_and_catches_up():
    files = heredocs(render(LINUX_BOX, "07:30"))
    timer = files["~/.config/systemd/user/jobradar.timer"]
    assert "OnCalendar=*-*-* 07:30:00" in timer
    assert "Persistent=true" in timer
    service = files["~/.config/systemd/user/jobradar.service"]
    assert "ExecStart=/home/ann/jobradar/.venv/bin/python -m jobradar.schedule run" in service
    assert "WorkingDirectory=/home/ann/jobradar" in service
    assert "Type=oneshot" in service


def test_systemd_enables_the_timer_and_lingers():
    block = paste_block(render(LINUX_BOX))
    assert "systemctl --user enable jobradar.timer" in block
    # restart, so a timer already running picks up a new time.
    assert block.index("systemctl --user daemon-reload") < block.index(
        "systemctl --user restart jobradar.timer"
    )
    assert 'loginctl enable-linger "$USER"' in block


def test_systemd_quotes_spaces_and_doubles_percent_signs():
    odd = Machine(LINUX, "/home/ann/my job%s/.venv/bin/python", "/home/ann/my job%s")
    service = heredocs(render(odd))["~/.config/systemd/user/jobradar.service"]
    assert 'ExecStart="/home/ann/my job%%s/.venv/bin/python" -m jobradar.schedule run' in service
    assert "WorkingDirectory=/home/ann/my job%%s" in service


def test_cron_only_without_systemd_and_quoted_for_the_shell():
    text = render(Machine(LINUX, "/home/ann/job radar/py", "/home/ann/job radar", systemd=False), "06:05")
    command = (
        "cd '/home/ann/job radar' && '/home/ann/job radar/py' -m jobradar.schedule run "
        "--not-before 06:05"
    )
    # The set time, and every boot: cron catches up nothing on its own.
    assert paste_block(text) == [f"5 6 * * * {command}", f"@reboot {command}"]
    assert "starts at the next boot" in prose(text)


def test_cron_escapes_percent_signs():
    for line in paste_block(render(Machine(LINUX, "/x%y/py", "/x%y", systemd=False))):
        assert "%" not in line.replace("\\%", "")


# ── macOS ────────────────────────────────────────────────────────────────────


def test_launchd_plist_parses_and_runs_the_job():
    [body] = heredocs(render(MAC, "07:05")).values()
    data = plistlib.loads(body.encode("utf-8"))
    assert data["ProgramArguments"] == [
        MAC.python, "-m", "jobradar.schedule", "run", "--not-before", "07:05"
    ]
    assert data["WorkingDirectory"] == MAC.root
    assert data["StartCalendarInterval"] == {"Hour": 7, "Minute": 5}
    # At login too: launchd doesn't catch up a time missed while switched off.
    assert data["RunAtLoad"] is True


def test_launchd_plist_has_no_tabs():
    # Pasted without bracketed paste, a tab triggers completion.
    assert "\t" not in render(MAC)


def test_launchd_replaces_a_loaded_agent_then_bootstraps_it():
    block = paste_block(render(MAC))
    bootout = block.index("launchctl bootout gui/$(id -u)/local.jobradar.schedule 2>/dev/null || true")
    bootstrap = next(i for i, l in enumerate(block) if l.startswith("launchctl bootstrap gui/$(id -u) "))
    assert bootout < bootstrap


@pytest.mark.parametrize(
    "root, warned",
    [
        ("/Users/ann/Documents/jobradar", True),
        ("/Users/ann/Desktop/jobradar", True),
        ("/Users/ann/Library/Mobile Documents/com~apple~CloudDocs/jobradar", True),
        ("/Users/ann/jobradar", False),
        ("/Users/ann/Documentsx/jobradar", False),
    ],
)
def test_macos_warns_about_privacy_protected_folders(root, warned):
    machine = Machine(MACOS, root + "/.venv/bin/python", root, home="/Users/ann")
    assert ("keeps from background jobs" in prose(render(machine))) is warned


# ── Windows and WSL ──────────────────────────────────────────────────────────


def test_windows_task_runs_pythonw_and_catches_up():
    block = "\n".join(paste_block(render(PC, "07:30")))
    assert r"-Execute 'C:\Users\ann\jobradar\.venv\Scripts\pythonw.exe'" in block
    assert "-Argument '-m jobradar.schedule run --not-before 07:30'" in block
    assert r"-WorkingDirectory 'C:\Users\ann\jobradar'" in block
    assert "-Daily -At '07:30'" in block
    assert "-StartWhenAvailable" in block
    # On battery, Windows would neither start nor continue it by default.
    assert "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries" in block
    assert "Register-ScheduledTask -TaskName 'jobradar'" in block
    # Pasting again replaces the task instead of failing on it.
    assert block.rstrip().endswith("-Force")


def test_windows_quoting_of_spaces_and_apostrophes():
    machine = Machine(
        WINDOWS, r"C:\Users\Ann O'Neil\jr\.venv\Scripts\pythonw.exe", r"C:\Users\Ann O'Neil\jr"
    )
    block = "\n".join(paste_block(render(machine)))
    # The program quoted for Windows, then the whole for PowerShell ('' is ').
    assert r"""-Execute '"C:\Users\Ann O''Neil\jr\.venv\Scripts\pythonw.exe"'""" in block
    # "Start in" takes no quotes of its own.
    assert r"-WorkingDirectory 'C:\Users\Ann O''Neil\jr'" in block


def test_wsl_task_starts_the_job_inside_the_distro():
    text = render(WSL_BOX)
    block = "\n".join(paste_block(text))
    assert (
        "-Execute 'wsl.exe' -Argument "
        "'-d Ubuntu --exec /home/ann/jobradar/.venv/bin/python -m jobradar.schedule run "
        "--not-before 08:00'"
    ) in block
    assert "-WorkingDirectory" not in block
    assert "-StartWhenAvailable" in block
    assert "not into this Linux terminal" in prose(text)
    assert "console window stays open" in prose(text)
    assert "Ctrl+C or closing it stops the run" in prose(text)


def test_wsl_without_a_distro_name_uses_the_default_and_says_so():
    text = render(Machine(WSL, "/home/ann/jr/py", "/home/ann/jr"))
    assert "-Argument '--exec /home/ann/jr/py -m jobradar.schedule run --not-before 08:00'" in text
    assert "WSL_DISTRO_NAME isn't set" in prose(text)


def test_wsl_quotes_a_linux_path_with_spaces():
    text = render(Machine(WSL, "/home/ann/job radar/py", "/home/ann/job radar", distro="Debian"))
    assert (
        """-Argument '-d Debian --exec "/home/ann/job radar/py" -m jobradar.schedule run """
        """--not-before 08:00'"""
    ) in text


# ── this machine ─────────────────────────────────────────────────────────────


def test_detects_wsl_by_its_kernel(monkeypatch):
    fake_os = SimpleNamespace(name="posix", environ={})
    monkeypatch.setattr(entry, "os", fake_os)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(entry.platform, "release", lambda: "6.6.114.1-microsoft-standard-WSL2")
    assert entry.detect_platform() == WSL
    monkeypatch.setattr(entry.platform, "release", lambda: "6.8.0-45-generic")
    assert entry.detect_platform() == LINUX
    fake_os.environ["WSL_DISTRO_NAME"] = "Ubuntu"
    assert entry.detect_platform() == WSL


def test_detects_windows_and_macos(monkeypatch):
    monkeypatch.setattr(entry, "os", SimpleNamespace(name="nt", environ={}))
    assert entry.detect_platform() == WINDOWS
    monkeypatch.setattr(entry, "os", SimpleNamespace(name="posix", environ={}))
    monkeypatch.setattr(sys, "platform", "darwin")
    assert entry.detect_platform() == MACOS


def test_windows_prefers_the_windowless_python(tmp_path, monkeypatch):
    python = tmp_path / "python.exe"
    python.write_text("")
    (tmp_path / "pythonw.exe").write_text("")
    monkeypatch.setattr(entry, "detect_platform", lambda: WINDOWS)
    monkeypatch.setattr(sys, "executable", str(python))
    assert entry.this_machine().python == str(tmp_path / "pythonw.exe")


def test_show_prints_the_entry_for_this_machine(monkeypatch, capsys):
    monkeypatch.setattr(entry, "this_machine", lambda: LINUX_BOX)
    assert schedule_cli.main(["show", "--time", "07:30"]) == 0
    assert "OnCalendar=*-*-* 07:30:00" in capsys.readouterr().out


def test_show_refuses_a_bad_time():
    with pytest.raises(SystemExit) as exc:
        schedule_cli.main(["show", "--time", "25:00"])
    assert exc.value.code == 2


# ── the test entry ───────────────────────────────────────────────────────────

PRACTICE_RUN = "jobradar.schedule run --practice"


@pytest.mark.parametrize("machine", [LINUX_BOX, PC, WSL_BOX])
def test_the_test_entry_starts_a_practice_run(machine):
    real, test = render(machine), render(machine, practice=True)
    assert PRACTICE_RUN not in real
    assert PRACTICE_RUN in "\n".join(paste_block(test))
    assert prose(test).startswith("THIS IS THE TEST ENTRY.")
    assert "replaces this one" in prose(test)


def test_the_test_entry_on_macos():
    [body] = heredocs(render(MAC, practice=True)).values()
    assert plistlib.loads(body.encode("utf-8"))["ProgramArguments"][-2:] == ["run", "--practice"]


def test_the_test_entry_with_cron_says_to_set_a_near_time():
    text = render(Machine(LINUX, "/p", "/r", systemd=False), practice=True)
    lines = paste_block(text)
    assert all(line.endswith("jobradar.schedule run --practice") for line in lines)
    assert "a few minutes ahead" in prose(text)


@pytest.mark.parametrize("practice", [False, True])
@pytest.mark.parametrize("machine", [LINUX_BOX, MAC, PC, WSL_BOX, Machine(LINUX, "/p", "/r", systemd=False)])
def test_no_unbreakable_spaces_reach_the_output(machine, practice):
    assert "\u00a0" not in render(machine, practice=practice)


def test_show_practice_prints_the_test_entry(monkeypatch, capsys):
    monkeypatch.setattr(entry, "this_machine", lambda: LINUX_BOX)
    assert schedule_cli.main(["show", "--practice"]) == 0
    assert "ExecStart=/home/ann/jobradar/.venv/bin/python -m jobradar.schedule run --practice" in (
        capsys.readouterr().out
    )


# ── the start time ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("machine", [LINUX_BOX, MAC, PC, WSL_BOX, Machine(LINUX, "/p", "/r", systemd=False)])
def test_the_real_entry_never_searches_before_its_time(machine):
    # A catch-up start after a boot or login can come before the time.
    text = render(machine, "07:30")
    words = re.sub(r"</string>\s*<string>", " ", text)  # a plist's arguments, as words
    assert "--not-before 07:30" in words
    assert "never searches before 07:30" in prose(text)


@pytest.mark.parametrize("machine", [LINUX_BOX, MAC, PC, WSL_BOX])
def test_the_test_entry_can_be_started_at_any_time(machine):
    text = render(machine, "07:30", practice=True)
    assert "--not-before" not in text
    assert "don't leave it in place" in prose(text)


def test_job_args():
    assert entry.job_args("7:05") == ("-m", "jobradar.schedule", "run", "--not-before", "07:05")
    assert entry.job_args("07:05", practice=True) == ("-m", "jobradar.schedule", "run", "--practice")
