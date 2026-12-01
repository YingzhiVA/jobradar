"""The scheduled job (jobradar.schedule.job): which steps run, and what the
exit code says. The real steps are swapped for recorders throughout; what the
search itself does is covered in tests/search/."""

import json
import logging
import smtplib
from datetime import date, datetime
from pathlib import Path

import pytest

from jobradar.config import ConfigError
from jobradar.schedule import __main__ as schedule_cli
from jobradar.schedule import Decision
from jobradar.schedule import job
from jobradar.schedule.job import discovery_due as real_discovery_due
from jobradar.schedule.job import (
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_OK,
    Step,
    StepFailed,
    default_steps,
    run_job,
)

TODAY = date(2026, 11, 27)  # a Friday


@pytest.fixture(autouse=True)
def no_real_email(monkeypatch):
    """No test sends mail: SMTP unset whatever the developer's environment
    holds, and sending itself an error unless a test puts something in."""
    from jobradar.search import notify

    for name in ("SMTP_USER", "SMTP_PASS", "JOBRADAR_NOTIFY_ALWAYS"):
        monkeypatch.delenv(name, raising=False)

    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to send a real email")

    monkeypatch.setattr(notify, "send_email", refuse)


def write_runs(root, dates):
    reports = root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "runs.jsonl").write_text(
        "".join(json.dumps({"date": d.isoformat()}) + "\n" for d in dates), encoding="utf-8"
    )


class Recorder:
    def __init__(self):
        self.calls = []

    def step(self, name, *, fails=None, stops_job=False):
        def run():
            self.calls.append(name)
            if fails is not None:
                raise fails

        return Step(name, run, stops_job=stops_job)


# ── the cadence ──────────────────────────────────────────────────────────────


def test_not_a_run_day_runs_no_step(tmp_path, caplog):
    write_runs(tmp_path, [TODAY])
    rec = Recorder()
    saturday = date(2026, 11, 28)  # the default schedule runs mon-fri
    with caplog.at_level(logging.INFO):
        code = run_job(tmp_path, today=saturday, steps=[rec.step("search")])
    assert code == EXIT_OK
    assert rec.calls == []
    assert "Not a run day" in caplog.text


def test_a_day_that_already_had_its_run_runs_no_step(tmp_path, caplog):
    # Kept apart from the cadence: with a custom interval it could otherwise
    # be the only thing between a second fire and a second run.
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "search.yaml").write_text(
        "schedule:\n  frequency: daily\n  days_of_week: []\n", encoding="utf-8"
    )
    write_runs(tmp_path, [TODAY])
    rec = Recorder()
    with caplog.at_level(logging.INFO):
        assert run_job(tmp_path, today=TODAY, steps=[rec.step("search")]) == EXIT_OK
    assert rec.calls == []
    assert "Today's run already happened" in caplog.text


def test_a_run_day_runs_every_step_in_order(tmp_path):
    write_runs(tmp_path, [date(2026, 11, 26)])
    rec = Recorder()
    steps = [rec.step("search", stops_job=True), rec.step("archive"), rec.step("applications")]
    assert run_job(tmp_path, today=TODAY, steps=steps) == EXIT_OK
    assert rec.calls == ["search", "archive", "applications"]


@pytest.mark.parametrize("flag", ["force", "practice"])
def test_force_and_practice_ignore_the_cadence(tmp_path, flag):
    write_runs(tmp_path, [TODAY])
    rec = Recorder()
    code = run_job(tmp_path, today=TODAY, steps=[rec.step("search")], **{flag: True})
    assert code == EXIT_OK
    assert rec.calls == ["search"]


def test_a_broken_schedule_setting_fails_before_any_step(tmp_path, caplog):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "search.yaml").write_text(
        "schedule:\n  frequency: fortnightly\n", encoding="utf-8"
    )
    rec = Recorder()
    with caplog.at_level(logging.INFO):
        code = run_job(tmp_path, today=TODAY, steps=[rec.step("search")])
    assert code == EXIT_FAILED
    assert rec.calls == []
    assert "fortnightly" in caplog.text


def test_a_crash_in_the_cadence_check_is_logged_not_raised(tmp_path, monkeypatch, caplog):
    def boom(root, today):
        raise AttributeError("'list' object has no attribute 'get'")

    monkeypatch.setattr(job, "should_run_today", boom)
    rec = Recorder()
    with caplog.at_level(logging.INFO):
        assert run_job(tmp_path, today=TODAY, steps=[rec.step("search")]) == EXIT_FAILED
    assert rec.calls == []
    assert any(r.exc_info for r in caplog.records)


def test_the_env_file_is_loaded_before_the_steps(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBRADAR_TEST_VALUE", raising=False)
    (tmp_path / ".env").write_text("JOBRADAR_TEST_VALUE=from-dotenv\n", encoding="utf-8")
    seen = []

    def read_env():
        import os

        seen.append(os.environ.get("JOBRADAR_TEST_VALUE"))

    run_job(tmp_path, force=True, steps=[Step("search", read_env)])
    assert seen == ["from-dotenv"]
    monkeypatch.delenv("JOBRADAR_TEST_VALUE", raising=False)


# ── failures ─────────────────────────────────────────────────────────────────


def test_a_failed_search_stops_the_job(tmp_path, caplog):
    rec = Recorder()
    steps = [
        rec.step("search", fails=StepFailed("Anthropic API authentication failed."), stops_job=True),
        rec.step("archive"),
    ]
    with caplog.at_level(logging.INFO):
        code = run_job(tmp_path, force=True, steps=steps)
    assert code == EXIT_FAILED
    assert rec.calls == ["search"]
    assert "Anthropic API authentication failed." in caplog.text
    assert "Not running the steps after it: archive" in caplog.text
    # The message explains it: no traceback for an expected failure.
    assert "Traceback" not in caplog.text


def test_a_failed_sweep_does_not_stop_the_other(tmp_path, caplog):
    rec = Recorder()
    steps = [rec.step("archive", fails=RuntimeError("disk full")), rec.step("applications")]
    with caplog.at_level(logging.INFO):
        code = run_job(tmp_path, force=True, steps=steps)
    assert code == EXIT_FAILED
    assert rec.calls == ["archive", "applications"]
    # An unexpected crash keeps its traceback, for whoever reads the log.
    assert any(r.exc_info for r in caplog.records if "archive failed" in r.getMessage())
    assert "Finished: failed (archive)" in caplog.text


def test_a_config_error_is_reported_by_its_message(tmp_path, caplog):
    rec = Recorder()
    steps = [rec.step("archive", fails=ConfigError("config/retention.yaml: reports_days must be a number"))]
    with caplog.at_level(logging.INFO):
        assert run_job(tmp_path, force=True, steps=steps) == EXIT_FAILED
    assert "reports_days must be a number" in caplog.text
    assert not any(r.exc_info for r in caplog.records)


@pytest.mark.parametrize("code, ok", [(None, True), (0, True), (1, False), ("No tracked application", False)])
def test_system_exit_from_a_step_is_judged_by_its_code(tmp_path, code, ok):
    rec = Recorder()
    steps = [rec.step("applications", fails=SystemExit(code)), rec.step("after")]
    assert run_job(tmp_path, force=True, steps=steps) == (EXIT_OK if ok else EXIT_FAILED)
    assert rec.calls == ["applications", "after"]


def test_an_interrupt_ends_the_job_with_130(tmp_path):
    rec = Recorder()
    steps = [rec.step("search", fails=KeyboardInterrupt()), rec.step("archive")]
    assert run_job(tmp_path, force=True, steps=steps) == EXIT_INTERRUPTED
    assert rec.calls == ["search"]


# ── the real steps ───────────────────────────────────────────────────────────


def test_the_real_steps_mirror_the_daily_workflow(tmp_path):
    steps = default_steps(tmp_path)
    assert [s.name for s in steps] == [
        "search",
        "email",
        "archive sweep (reports, seen postings)",
        "application sweep",
    ]
    assert [s.stops_job for s in steps] == [True, False, False, False]


def test_practice_leaves_out_the_sweep_that_has_no_dry_run(tmp_path):
    assert "application sweep" not in [s.name for s in default_steps(tmp_path, practice=True)]


def test_practice_runs_a_practice_search_and_a_dry_run_archive(tmp_path, monkeypatch):
    from jobradar import archive
    from jobradar.search import main as search_main

    calls = []
    monkeypatch.setattr(search_main, "run", lambda **kw: calls.append(("search", kw)))
    monkeypatch.setattr(archive, "run", lambda root, **kw: calls.append(("archive", kw)))
    assert run_job(tmp_path, practice=True) == EXIT_OK
    assert calls == [("search", {"practice": True}), ("archive", {"dry_run": True})]


def test_an_auth_failure_in_the_search_is_a_step_failure(tmp_path, monkeypatch, caplog):
    from jobradar.search import main as search_main

    def no_key(**kw):
        raise search_main.AuthenticationConfigError("No Anthropic credentials configured.")

    monkeypatch.setattr(search_main, "run", no_key)
    with caplog.at_level(logging.INFO):
        assert run_job(tmp_path, force=True, steps=default_steps(tmp_path)[:1]) == EXIT_FAILED
    assert "search failed: No Anthropic credentials configured." in caplog.text


# ── the monthly discovery ────────────────────────────────────────────────────


def suggestions(root, day):
    path = root / "data" / "discovered_companies.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# Auto-discovered on {day.isoformat()}.\n# No new companies found this run.\n", encoding="utf-8")


@pytest.mark.parametrize(
    "last, due",
    [(None, True), (date(2026, 10, 1), True), (date(2025, 11, 30), True),
     (date(2026, 11, 1), False), (date(2026, 11, 27), False)],
)
def test_discovery_is_due_once_a_calendar_month(tmp_path, last, due):
    if last:
        suggestions(tmp_path, last)
    assert real_discovery_due(tmp_path, TODAY) is due


def due(monkeypatch):
    monkeypatch.setattr(job, "discovery_due", lambda root, today: True)


def test_discovery_runs_on_a_day_off_too(tmp_path, monkeypatch, caplog):
    # A weekly cadence must not hold it up: it is checked on every start.
    due(monkeypatch)
    write_runs(tmp_path, [TODAY])
    rec = Recorder()
    with caplog.at_level(logging.INFO):
        code = run_job(
            tmp_path, today=date(2026, 11, 28), steps=[rec.step("search")],
            monthly=[rec.step("discovery"), rec.step("board check")],
        )
    assert code == EXIT_OK
    assert rec.calls == ["discovery", "board check"]
    assert "Not a run day" in caplog.text and "monthly discovery is due" in caplog.text


def test_discovery_runs_after_the_search_on_a_run_day(tmp_path, monkeypatch):
    due(monkeypatch)
    write_runs(tmp_path, [date(2026, 11, 26)])
    rec = Recorder()
    run_job(tmp_path, today=TODAY, steps=[rec.step("search")], monthly=[rec.step("discovery")])
    assert rec.calls == ["search", "discovery"]


def test_a_failed_search_leaves_the_discovery_to_the_next_start(tmp_path, monkeypatch):
    due(monkeypatch)
    write_runs(tmp_path, [date(2026, 11, 26)])
    rec, box = Recorder(), Mailbox()
    code = run_job(
        tmp_path, today=TODAY, steps=[rec.step("search", fails=StepFailed("no key"), stops_job=True)],
        monthly=[rec.step("discovery")], notice=box,
    )
    assert code == EXIT_FAILED
    assert rec.calls == ["search"]
    assert "Not run after it: discovery." in box.sent[0][1]


def test_no_discovery_in_a_practice_run(tmp_path, monkeypatch):
    due(monkeypatch)
    rec = Recorder()
    run_job(tmp_path, practice=True, steps=[rec.step("search")], monthly=[rec.step("discovery")])
    assert rec.calls == ["search"]


def test_a_forced_run_does_the_discovery_when_due(tmp_path, monkeypatch):
    due(monkeypatch)
    rec = Recorder()
    run_job(tmp_path, force=True, steps=[rec.step("search")], monthly=[rec.step("discovery")])
    assert rec.calls == ["search", "discovery"]


def test_a_day_off_with_discovery_done_does_nothing_and_skips_the_network_wait(tmp_path, caplog):
    write_runs(tmp_path, [TODAY])
    waited = []
    with caplog.at_level(logging.INFO):
        code = run_job(tmp_path, today=date(2026, 11, 28), steps=[], monthly=[],
                       network=lambda: waited.append(1))
    assert code == EXIT_OK and waited == []
    assert "Nothing to do." in caplog.text


def test_the_discovery_steps_none_stops_the_others():
    steps = job.discovery_steps(Path("."))
    assert [s.name for s in steps] == ["board check", "discovery", "discovery email"]
    assert not any(s.stops_job for s in steps)


def test_the_board_check_covers_the_catalogue_markets_from_env(monkeypatch):
    from jobradar import board_health

    seen = []
    monkeypatch.setattr(board_health, "main", lambda argv: seen.append(argv))
    monkeypatch.setenv("JOBRADAR_CATALOG_MARKETS", "ch uk")
    job._board_check()
    monkeypatch.delenv("JOBRADAR_CATALOG_MARKETS")
    job._board_check()
    assert seen == [["--catalog", "ch", "--catalog", "uk"], []]


def test_the_discovery_email_sends_only_this_runs_findings(tmp_path, smtp):
    from jobradar.discovery import notify_discovery

    today = date.today()
    path = tmp_path / "data" / "discovered_companies.yaml"
    path.parent.mkdir(parents=True)
    # Last month's, left by a discovery that failed this time: not news.
    path.write_text(
        "# Auto-discovered on 2020-01-01.\ncompanies:\n  - name: Old AG\n    ats: lever\n    slug: old\n",
        encoding="utf-8",
    )
    assert notify_discovery.send_summary(tmp_path, fresh_on=today) == notify_discovery.NOTHING
    assert smtp == []
    path.write_text(path.read_text().replace("2020-01-01", today.isoformat()), encoding="utf-8")
    job._discovery_email(tmp_path)
    [(subject, body, _)] = smtp
    assert subject == "jobradar discovery — 1 new company" and "Old AG" in body


def test_a_failed_discovery_email_fails_its_step(tmp_path, monkeypatch):
    from jobradar.search import notify

    monkeypatch.setenv("SMTP_USER", "me@example.com")
    monkeypatch.setenv("SMTP_PASS", "x")
    monkeypatch.setattr(notify, "send_email", lambda *a: (_ for _ in ()).throw(OSError("no route")))
    report = tmp_path / "reports" / "board_health.md"
    report.parent.mkdir(parents=True)
    report.write_text("# Board health\n\n## Gone\n\n- **Acme**: 404\n", encoding="utf-8")
    with pytest.raises(StepFailed, match="discovery email failed: no route"):
        job._discovery_email(tmp_path)


# ── the start time ───────────────────────────────────────────────────────────


def at(hour, minute=0, day=TODAY):
    return datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute)


def test_a_start_before_the_entry_time_does_nothing(tmp_path, caplog):
    # A catch-up start after a boot at 07:00, for an entry at 08:00.
    write_runs(tmp_path, [date(2026, 11, 26)])
    rec = Recorder()
    with caplog.at_level(logging.INFO):
        code = run_job(tmp_path, now=at(7), not_before=(8, 0), steps=[rec.step("search")])
    assert code == EXIT_OK
    assert rec.calls == []
    assert "Started before 08:00" in caplog.text


@pytest.mark.parametrize("now", [at(8), at(7, 59), at(15, 30)])
def test_a_start_at_or_after_the_entry_time_runs(tmp_path, now):
    # 07:59: a scheduler firing a few seconds early still counts.
    write_runs(tmp_path, [date(2026, 11, 26)])
    rec = Recorder()
    assert run_job(tmp_path, now=now, not_before=(8, 0), steps=[rec.step("search")]) == EXIT_OK
    assert rec.calls == ["search"]


@pytest.mark.parametrize("flag", ["force", "practice"])
def test_force_and_practice_ignore_the_entry_time(tmp_path, flag):
    rec = Recorder()
    run_job(tmp_path, now=at(6), not_before=(8, 0), steps=[rec.step("search")], **{flag: True})
    assert rec.calls == ["search"]


def test_too_early():
    assert job.too_early(at(7, 57), (8, 0))
    assert not job.too_early(at(7, 58), (8, 0))
    assert not job.too_early(at(0, 5), None)


# ── the network ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode, waits", [({}, True), ({"practice": True}, True), ({"force": True}, False)])
def test_a_started_run_waits_for_the_network_a_typed_one_does_not(tmp_path, mode, waits):
    write_runs(tmp_path, [date(2026, 11, 26)])
    order = []
    run_job(
        tmp_path, today=TODAY, steps=[Step("search", lambda: order.append("search"))],
        network=lambda: order.append("network"), **mode,
    )
    assert order == (["network", "search"] if waits else ["search"])


def test_a_day_off_does_not_wait_for_the_network(tmp_path):
    write_runs(tmp_path, [TODAY])
    waited = []
    run_job(tmp_path, today=date(2026, 11, 28), steps=[], network=lambda: waited.append(1))
    assert waited == []


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_the_wait_ends_when_the_host_answers(caplog):
    clock = Clock()
    answers = iter([False, False, True])
    with caplog.at_level(logging.INFO):
        assert job.wait_for_network(
            ("api.example", 443), reachable=lambda a: next(answers), sleep=clock.sleep, clock=clock
        )
    assert clock.now == 2 * job.NETWORK_RETRY_SECONDS
    assert "No connection to api.example yet" in caplog.text


def test_the_wait_gives_up_and_goes_ahead(caplog):
    clock = Clock()
    with caplog.at_level(logging.INFO):
        assert not job.wait_for_network(
            ("api.example", 443), reachable=lambda a: False, sleep=clock.sleep, clock=clock
        )
    assert clock.now >= job.NETWORK_WAIT_SECONDS
    assert "going ahead anyway" in caplog.text


def test_no_wait_when_the_host_answers_at_once():
    def no_sleep(seconds):
        raise AssertionError("slept")

    assert job.wait_for_network(("api.example", 443), reachable=lambda a: True, sleep=no_sleep)


def test_the_address_follows_the_base_url_and_steps_aside_for_a_proxy(monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    assert job._api_address() == ("api.anthropic.com", 443)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://gateway.local:8080/v1")
    assert job._api_address() == ("gateway.local", 8080)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    assert job._api_address() is None  # a direct connection proves nothing then


# ── the command line ─────────────────────────────────────────────────────────


def test_run_command_passes_the_entry_time(monkeypatch):
    seen = {}
    monkeypatch.setattr(job, "main", lambda **kw: seen.update(kw) or 0)
    assert schedule_cli.main(["run", "--not-before", "7:30"]) == 0
    assert seen["not_before"] == (7, 30)
    with pytest.raises(SystemExit):
        schedule_cli.main(["run", "--not-before", "7.30"])


def test_run_command_passes_its_mode(monkeypatch):
    seen = {}
    monkeypatch.setattr(job, "main", lambda **kw: seen.update(kw) or 0)
    assert schedule_cli.main(["run", "--practice"]) == 0
    assert seen == {"force": False, "practice": True, "force_email": False, "not_before": None}


def test_force_and_practice_are_exclusive():
    with pytest.raises(SystemExit):
        schedule_cli.main(["run", "--force", "--practice"])


def test_check_prints_the_decision(monkeypatch, caplog):
    monkeypatch.setattr(
        schedule_cli, "should_run_today", lambda root, today: Decision(False, "already ran")
    )
    with caplog.at_level(logging.INFO):
        assert schedule_cli.main(["--check", "--date", "2026-11-27"]) == 0
    assert "2026-11-27 SKIP — already ran" in caplog.text


def test_no_command_is_the_check(monkeypatch, caplog):
    monkeypatch.setattr(schedule_cli, "should_run_today", lambda root, today: Decision(True, "due"))
    with caplog.at_level(logging.INFO):
        assert schedule_cli.main([]) == 0
    assert "RUN — due" in caplog.text


# ── the whole job, end to end ────────────────────────────────────────────────


@pytest.fixture
def instance(tmp_path, monkeypatch):
    """A checkout with no boards, no profile and no applications, every step's
    ROOT pointed at it, and Claude replaced by nothing: no posting gets as far
    as a model call. Built like tests/search's practice_root."""
    from types import SimpleNamespace

    import anthropic

    from jobradar.apply import main as apply_main
    from jobradar.search import main as search_main

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "search.yaml").write_text("{}\n", encoding="utf-8")
    (tmp_path / "config" / "constraints.yaml").write_text("{}\n", encoding="utf-8")
    (tmp_path / "data").mkdir()
    for module in (job, search_main, apply_main):
        monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: object())
    monkeypatch.setattr(search_main, "_check_authentication", lambda client: None)
    monkeypatch.setattr(search_main, "load_profile", lambda path: ([], "", []))
    monkeypatch.setattr(search_main, "build_profile_block", lambda *a: "")
    monkeypatch.setattr(search_main, "could_pass_location", lambda *a: False)
    monkeypatch.setattr(
        search_main, "load_companies", lambda root, market: SimpleNamespace(boards=[], notes=[])
    )
    return tmp_path


def _warn_on_fetch(monkeypatch):
    from jobradar.search import main as search_main
    from jobradar.search.sources.base import FetchResult

    board_log = logging.getLogger("jobradar.search.sources.company_pages")

    def fetch_all(sources):
        board_log.warning("Skipping %s (%s): %s", "Optiml", "join", "404 Not Found")
        return [FetchResult("company_pages", [])]

    monkeypatch.setattr(search_main, "_build_sources", lambda *a, **k: [])
    monkeypatch.setattr(search_main, "_fetch_all", fetch_all)


def _records(reports):
    path = reports / "runs.jsonl"
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]


def test_the_whole_job_leaves_its_trail_on_disk(instance, monkeypatch, caplog, capsys):
    _warn_on_fetch(monkeypatch)

    with caplog.at_level(logging.INFO):
        assert job.main() == EXIT_OK

    reports = instance / "reports"
    assert (reports / f"{date.today().isoformat()}.md").exists()
    assert (reports / "latest.json").exists()
    [record] = _records(reports)
    # The run-health counter still sees the run's warnings inside the job.
    assert record["health"]["warnings"][0]["subjects"] == {"Optiml": 1}
    for line in (
        "Run day: no previous run recorded.",
        "Step: archive sweep (reports, seen postings)",
        "Step: application sweep",
        "Finished: ok",
    ):
        assert line in caplog.text, line
    # The application sweep reports through print().
    assert "Nothing to archive." in capsys.readouterr().out

    # The next fire the same day finds the run recorded and does nothing.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert job.main() == EXIT_OK
    assert len(_records(reports)) == 1
    assert "Today's run already happened" in caplog.text


def test_the_job_runs_without_a_console(instance, monkeypatch):
    # pythonw.exe, how a Windows task runs without a window: no stdout, no
    # stderr. The output is dropped; the run and its record must not be.
    import sys

    _warn_on_fetch(monkeypatch)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert job.main() == EXIT_OK
    assert len(_records(instance / "reports")) == 1



# ── email ────────────────────────────────────────────────────────────────────


class Mailbox:
    def __init__(self):
        self.sent = []

    def __call__(self, subject, body):
        self.sent.append((subject, body))


@pytest.fixture
def smtp(monkeypatch):
    """SMTP set up, and every message kept instead of sent."""
    from jobradar.search import notify

    monkeypatch.setenv("SMTP_USER", "me@example.com")
    monkeypatch.setenv("SMTP_PASS", "app-password")
    outbox = []
    monkeypatch.setattr(notify, "send_email", lambda subject, body, config: outbox.append((subject, body, config)))
    return outbox


def _latest(root, **summary):
    reports = root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "latest.json").write_text(json.dumps(summary), encoding="utf-8")


def test_the_email_step_sends_a_day_with_matches(tmp_path, smtp):
    _latest(tmp_path, headline="1 strong match", matches=[{"tier": "best", "title": "PM", "company": "Acme"}])
    [email] = [s for s in default_steps(tmp_path) if s.name == "email"]
    email.run()
    [(subject, body, config)] = smtp
    assert subject == "jobradar — 1 strong match"
    assert config["to"] == "me@example.com"


def test_the_email_step_keeps_quiet_unless_forced(tmp_path, smtp):
    _latest(tmp_path, headline="No matches today", matches=[])
    [email] = [s for s in default_steps(tmp_path) if s.name == "email"]
    email.run()
    assert smtp == []
    [forced] = [s for s in default_steps(tmp_path, force_email=True) if s.name == "email"]
    forced.run()
    assert len(smtp) == 1


def test_the_email_step_without_smtp_is_not_a_failure(tmp_path):
    _latest(tmp_path, headline="1 strong match", matches=[{"tier": "best"}])
    rec = Recorder()
    steps = [s for s in default_steps(tmp_path) if s.name == "email"] + [rec.step("archive")]
    assert run_job(tmp_path, force=True, steps=steps, notice=Mailbox()) == EXIT_OK


def test_a_failed_send_fails_the_step_but_not_the_rest(tmp_path, monkeypatch, caplog):
    from jobradar.search import notify

    monkeypatch.setenv("SMTP_USER", "me@example.com")
    monkeypatch.setenv("SMTP_PASS", "wrong")

    def rejected(*a, **k):
        raise smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted")

    monkeypatch.setattr(notify, "send_email", rejected)
    _latest(tmp_path, headline="1 strong match", matches=[{"tier": "best"}])
    rec = Recorder()
    steps = [s for s in default_steps(tmp_path) if s.name == "email"] + [rec.step("archive")]
    with caplog.at_level(logging.INFO):
        assert run_job(tmp_path, force=True, steps=steps, notice=Mailbox()) == EXIT_FAILED
    assert rec.calls == ["archive"]
    assert "sending the email failed" in caplog.text
    assert not any(r.exc_info for r in caplog.records)


def test_a_practice_run_sends_a_test_email_not_the_last_real_one(tmp_path, smtp):
    _latest(tmp_path, headline="yesterday's 3 matches", matches=[{"tier": "best"}])
    [email] = [s for s in default_steps(tmp_path, practice=True) if s.name == "email"]
    email.run()
    [(subject, body, _)] = smtp
    assert subject == "jobradar — practice run: email works"
    assert "reports/practice.md" in body


def _practice_report(root):
    path = root / "reports" / "practice.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Practice run\n\n## [BEST] PM at Acme\n\nFits.\n", encoding="utf-8")
    return path


def _practice_email_step(root):
    [email] = [s for s in default_steps(root, practice=True) if s.name == "email"]
    return email


def test_the_practice_report_says_where_the_test_email_went(tmp_path, smtp):
    report = _practice_report(tmp_path)
    _practice_email_step(tmp_path).run()
    text = report.read_text(encoding="utf-8")
    assert text.startswith("# Practice run")  # added to, not replaced
    assert "## Test email\n\nSent to me@example.com at " in text


def test_the_practice_report_says_when_email_is_not_set_up(tmp_path):
    report = _practice_report(tmp_path)
    _practice_email_step(tmp_path).run()
    assert "Not sent: email isn't set up in this copy" in report.read_text(encoding="utf-8")


def test_the_practice_report_says_when_sending_failed(tmp_path, monkeypatch):
    from jobradar.search import notify

    monkeypatch.setenv("SMTP_USER", "me@example.com")
    monkeypatch.setenv("SMTP_PASS", "wrong")
    monkeypatch.setattr(notify, "send_email", lambda *a: (_ for _ in ()).throw(OSError("no route")))
    report = _practice_report(tmp_path)
    with pytest.raises(StepFailed):
        _practice_email_step(tmp_path).run()
    assert "Sending it failed: no route" in report.read_text(encoding="utf-8")


def test_no_practice_report_no_note(tmp_path, smtp):
    _practice_email_step(tmp_path).run()  # the search wrote none: nothing to add to
    assert not (tmp_path / "reports" / "practice.md").exists()


def test_the_cloud_notify_command_never_fails(tmp_path, monkeypatch, caplog):
    from jobradar.search import notify

    monkeypatch.setattr(notify, "ROOT", tmp_path)
    monkeypatch.setenv("SMTP_USER", "me@example.com")
    monkeypatch.setenv("SMTP_PASS", "x")
    monkeypatch.setattr(notify, "send_email", lambda *a: (_ for _ in ()).throw(OSError("no route")))
    _latest(tmp_path, headline="1 strong match", matches=[{"tier": "best"}])
    with caplog.at_level(logging.INFO):
        notify.main()  # no exception
    assert "Failed to send notification email: no route" in caplog.text


def test_the_notify_command_reads_smtp_from_dotenv(tmp_path, monkeypatch):
    from jobradar.search import notify

    monkeypatch.setattr(notify, "ROOT", tmp_path)
    (tmp_path / ".env").write_text("SMTP_USER=me@example.com\nSMTP_PASS=from-dotenv\n", encoding="utf-8")
    outbox = []
    monkeypatch.setattr(notify, "send_email", lambda subject, body, config: outbox.append(config))
    _latest(tmp_path, headline="1 strong match", matches=[{"tier": "best"}])
    notify.main()
    assert outbox[0]["password"] == "from-dotenv"
    for name in ("SMTP_USER", "SMTP_PASS"):
        monkeypatch.delenv(name, raising=False)


def test_run_command_passes_force_email(monkeypatch):
    seen = {}
    monkeypatch.setattr(job, "main", lambda **kw: seen.update(kw) or 0)
    assert schedule_cli.main(["run", "--force-email"]) == 0
    assert seen == {"force": False, "practice": False, "force_email": True, "not_before": None}


# ── the failure notice ───────────────────────────────────────────────────────


def test_a_failed_step_sends_a_notice_naming_it_and_what_did_not_run(tmp_path):
    rec, box = Recorder(), Mailbox()
    steps = [
        rec.step("search", fails=StepFailed("Anthropic API authentication failed."), stops_job=True),
        rec.step("email"),
        rec.step("archive"),
    ]
    assert run_job(tmp_path, force=True, steps=steps, notice=box) == EXIT_FAILED
    [(subject, body)] = box.sent
    assert subject == "jobradar — forced run failed: search"
    assert "Anthropic API authentication failed." in body
    assert "Not run after it: email, archive." in body
    assert "python -m jobradar.schedule run --force" in body


def test_an_unexpected_crash_sends_the_end_of_its_traceback(tmp_path):
    box = Mailbox()
    steps = [Recorder().step("archive", fails=RuntimeError("disk full"))]
    run_job(tmp_path, force=True, steps=steps, notice=box)
    [(_, body)] = box.sent
    assert "Traceback" in body and "RuntimeError: disk full" in body
    assert len(body.splitlines()) < 40


def test_no_notice_when_all_is_well_or_not_a_run_day(tmp_path):
    box = Mailbox()
    run_job(tmp_path, force=True, steps=[Recorder().step("search")], notice=box)
    write_runs(tmp_path, [TODAY])
    run_job(tmp_path, today=TODAY, steps=[Recorder().step("search")], notice=box)
    assert box.sent == []


def test_a_broken_run_day_check_sends_a_notice(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "search.yaml").write_text("schedule:\n  frequency: fortnightly\n", encoding="utf-8")
    box = Mailbox()
    assert run_job(tmp_path, today=TODAY, steps=[Recorder().step("search")], notice=box) == EXIT_FAILED
    [(subject, body)] = box.sent
    assert subject == "jobradar — scheduled run failed: run-day check"
    assert "fortnightly" in body


def test_a_notice_that_cannot_be_sent_is_logged_not_raised(tmp_path, caplog):
    def broken(subject, body):
        raise OSError("network unreachable")

    steps = [Recorder().step("archive", fails=StepFailed("x"))]
    with caplog.at_level(logging.INFO):
        assert run_job(tmp_path, force=True, steps=steps, notice=broken) == EXIT_FAILED
    assert "Could not send the failure notice: network unreachable" in caplog.text


def test_the_real_notice_goes_through_smtp(tmp_path, smtp):
    steps = [Recorder().step("archive", fails=StepFailed("disk full"))]
    run_job(tmp_path, force=True, steps=steps)
    [(subject, body, _)] = smtp
    assert subject == "jobradar — forced run failed: archive"
