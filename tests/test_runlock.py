"""One writer at a time (jobradar.runlock), and every command that writes
taking its turn: the search, the archive sweep, apply, the scheduled job and
the browser page. The contention tests hold the lock in a real second
process, since that is the case the lock exists for."""

import os
import signal
import subprocess
import sys
import time
import types
from datetime import datetime, timedelta

import pytest

from jobradar import runlock
from jobradar.runlock import APPLICATIONS, SEARCH, Busy, describe, held, holder

_HOLD = """
import sys, time
from pathlib import Path
from jobradar import runlock
with runlock.held(Path(sys.argv[1]), sys.argv[2], sys.argv[3]):
    print("held", flush=True)
    time.sleep(120)
"""


# SIGKILL where there is one; on Windows os.kill with SIGTERM is TerminateProcess.
_KILL = getattr(signal, "SIGKILL", signal.SIGTERM)


def _kill_holder(root, name) -> None:
    """Kill the process holding the lock now, as its note names it. On Windows
    a venv's python.exe is a launcher that starts the real Python as a child,
    so killing the process Popen started may leave the holder alive. Only a
    current holder, and never this process: once released, the note may name
    anyone, this test run included."""
    note = holder(root, name)
    try:
        pid = int(note["pid"])
    except (TypeError, KeyError, ValueError):
        return
    if pid == os.getpid():
        return
    try:
        os.kill(pid, _KILL)
    except OSError:
        pass


@pytest.fixture
def other_process(tmp_path):
    """hold(name, what): a second process takes the lock and keeps it."""
    started = []

    def hold(name=SEARCH, what="the scheduled job", root=tmp_path):
        process = subprocess.Popen(
            [sys.executable, "-c", _HOLD, str(root), name, what],
            stdout=subprocess.PIPE, text=True,
        )
        assert process.stdout.readline().strip() == "held"
        started.append((process, root, name))
        return process

    yield hold
    for process, root, name in started:
        _kill_holder(root, name)
        process.kill()
        process.wait()


# ── the lock ─────────────────────────────────────────────────────────────────


def test_a_free_lock_is_taken_and_given_back(tmp_path):
    assert holder(tmp_path, SEARCH) is None
    with held(tmp_path, SEARCH, "a search"):
        pass
    with held(tmp_path, SEARCH, "a search"):  # given back, so again
        pass


def test_held_by_another_process_is_busy_and_says_by_whom(tmp_path, other_process):
    other_process(SEARCH, "the scheduled job")
    with pytest.raises(Busy) as busy:
        with held(tmp_path, SEARCH, "a search"):
            pytest.fail("ran while another process held the lock")
    assert busy.value.description.startswith("the scheduled job, since ")
    assert "Another jobradar run is in progress: the scheduled job" in str(busy.value)
    assert holder(tmp_path, SEARCH)["what"] == "the scheduled job"


def test_the_two_locks_are_independent(tmp_path, other_process):
    other_process(SEARCH)
    with held(tmp_path, APPLICATIONS, "an apply command"):
        pass


def test_a_killed_holder_leaves_no_stale_lock(tmp_path, other_process):
    process = other_process(SEARCH)
    _kill_holder(tmp_path, SEARCH)
    process.kill()
    process.wait()
    # Windows releases a dead process's locks a moment later, "depending upon
    # available system resources"; elsewhere this is immediate.
    deadline = time.monotonic() + 10
    while holder(tmp_path, SEARCH) is not None and time.monotonic() < deadline:
        time.sleep(0.1)
    assert holder(tmp_path, SEARCH) is None
    with held(tmp_path, SEARCH, "a search"):
        pass


def test_re_entrant_within_a_process(tmp_path):
    # The scheduled job holds it and calls the search, which takes it again.
    with held(tmp_path, SEARCH, "the scheduled job"):
        with held(tmp_path, SEARCH, "a search"):
            assert holder(tmp_path, SEARCH) is None  # ours, not another's
        assert runlock.lock_path(tmp_path, SEARCH).exists()
    with held(tmp_path, SEARCH, "a search"):
        pass


def test_the_lock_files_live_in_data(tmp_path):
    with held(tmp_path, APPLICATIONS, "x"):
        assert (tmp_path / "data" / "applications.lock").exists()


def test_describe_says_when():
    now = datetime.now()
    assert describe({"what": "a search", "since": now.isoformat()}) == f"a search, since {now:%H:%M}"
    earlier = now - timedelta(days=2)
    assert describe({"what": "a search", "since": earlier.isoformat()}).endswith(f"{earlier:%Y-%m-%d %H:%M}")
    assert describe({}) == "another jobradar command"


# ── the commands that take it ────────────────────────────────────────────────


def _busy(*a, **k):
    raise Busy(SEARCH, {"what": "the scheduled job"})


def test_a_search_typed_while_another_runs_stops_and_says_why(monkeypatch, caplog):
    from jobradar.search import main as search_main

    monkeypatch.setattr(runlock, "held", _busy)
    monkeypatch.setattr(search_main, "_run", lambda **kw: pytest.fail("searched anyway"))
    with pytest.raises(SystemExit) as exc:
        search_main.main([])
    assert exc.value.code == 1
    assert "in progress: the scheduled job" in caplog.text


def test_a_practice_search_needs_no_lock(monkeypatch):
    from jobradar.search import main as search_main

    monkeypatch.setattr(runlock, "held", _busy)
    ran = []
    monkeypatch.setattr(search_main, "_run", lambda **kw: ran.append(kw["practice"]))
    search_main.run(practice=True)
    assert ran == [True]


def test_the_archive_sweep_takes_its_turn(tmp_path, monkeypatch):
    from jobradar import archive

    monkeypatch.setattr(runlock, "held", _busy)
    monkeypatch.setattr(archive, "ROOT", tmp_path)
    with pytest.raises(SystemExit) as exc:
        archive.main([])
    assert "in progress: the scheduled job" in str(exc.value.code)
    archive.run(tmp_path, dry_run=True)  # a dry run moves nothing: no lock


def _args(**given):
    defaults = dict(
        lint=None, rav=None, mark_submitted=None, mark_rejected=None, mark_withdrawn=None,
        mark_offer=None, pdf=None, rav_filed=None, archive=None,
    )
    return types.SimpleNamespace(**{**defaults, **given})


@pytest.mark.parametrize(
    "given, reads_only",
    [
        ({"lint": []}, True),
        ({"rav": "2026-11"}, True),
        ({"rav": "2026-11", "mark_submitted": ["12"]}, False),
        ({"archive": []}, False),
        ({"pdf": ["12"]}, False),
        ({}, False),  # drafting from the queue
    ],
)
def test_which_apply_commands_only_read(given, reads_only):
    from jobradar.apply.main import _reads_only

    assert _reads_only(_args(**given)) is reads_only


def test_an_apply_command_that_writes_takes_its_turn(monkeypatch):
    from jobradar.apply import main as apply_main

    monkeypatch.setattr(runlock, "held", _busy)
    monkeypatch.setattr(apply_main, "_dispatch", lambda args: pytest.fail("ran anyway"))
    with pytest.raises(SystemExit) as exc:
        apply_main.main(["--archive"])
    assert "Try again when it has finished" in str(exc.value.code)


def test_lint_runs_beside_a_draft(monkeypatch):
    from jobradar.apply import main as apply_main

    monkeypatch.setattr(runlock, "held", _busy)
    ran = []
    monkeypatch.setattr(apply_main, "_dispatch", lambda args: ran.append(args.lint))
    apply_main.main(["--lint"])
    assert ran == [[]]


# ── the scheduled job ────────────────────────────────────────────────────────


def test_the_job_steps_aside_for_a_run_in_progress(tmp_path, other_process, caplog):
    import logging

    from jobradar.schedule.job import EXIT_OK, Step, run_job

    other_process(SEARCH, "a search")
    ran = []
    with caplog.at_level(logging.INFO):
        code = run_job(tmp_path, force=True, steps=[Step("search", lambda: ran.append(1))])
    assert code == EXIT_OK
    assert ran == []
    assert "Another run is in progress: a search, since" in caplog.text


def test_the_job_holds_the_lock_through_its_steps(tmp_path):
    from jobradar.schedule.job import Step, run_job

    seen = []
    # Another process would find it held: checked from a child, since this
    # process holds it re-entrantly.
    check = (
        "import sys; from pathlib import Path; from jobradar import runlock;"
        "print(runlock.holder(Path(sys.argv[1]), 'search'))"
    )

    def look():
        out = subprocess.run([sys.executable, "-c", check, str(tmp_path)], capture_output=True, text=True)
        seen.append(out.stdout)

    run_job(tmp_path, force=True, steps=[Step("search", look)])
    assert "the scheduled job" in seen[0]
    assert holder(tmp_path, SEARCH) is None  # given back at the end


def test_a_practice_job_takes_no_lock(tmp_path, other_process):
    from jobradar.schedule.job import Step, run_job

    other_process(SEARCH)
    ran = []
    run_job(tmp_path, practice=True, steps=[Step("search", lambda: ran.append(1))])
    assert ran == [1]


def test_the_application_sweep_skips_a_run_while_a_draft_is_written(
    tmp_path, other_process, monkeypatch, caplog
):
    import logging

    from jobradar.apply import main as apply_main
    from jobradar.schedule.job import EXIT_OK, default_steps, run_job

    other_process(APPLICATIONS, "an apply command")
    monkeypatch.setattr(apply_main, "main", lambda argv: pytest.fail("swept anyway"))
    [sweep] = [s for s in default_steps(tmp_path) if s.name == "application sweep"]
    with caplog.at_level(logging.INFO):
        assert run_job(tmp_path, force=True, steps=[sweep]) == EXIT_OK
    assert "Application sweep skipped: an apply command, since" in caplog.text


# ── the browser page ─────────────────────────────────────────────────────────


def test_the_page_refuses_a_search_while_the_job_runs(tmp_path, other_process):
    from jobradar.ui import jobs
    from jobradar.ui.setup import SetupError

    other_process(SEARCH, "the scheduled job")
    runner = jobs.Runner(tmp_path)
    with pytest.raises(SetupError, match="in progress: the scheduled job, since"):
        runner.start("search", {})
    with pytest.raises(SetupError, match="in progress"):
        jobs.check_free(tmp_path, "search")
    jobs.check_free(tmp_path, "search_practice")  # takes no lock
    jobs.check_free(tmp_path, "draft")  # the other lock


def test_the_page_refuses_marking_while_applications_are_changed(tmp_path, other_process):
    from jobradar.ui import jobs
    from jobradar.ui.setup import SetupError

    other_process(APPLICATIONS, "an apply command")
    with pytest.raises(SetupError, match="an apply command"):
        jobs.run_quick(tmp_path, "submitted", {"uid": "12"})
    jobs.check_free(tmp_path, "lint")
