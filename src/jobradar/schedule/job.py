"""The scheduled job: what a scheduler on your own machine starts.

    python -m jobradar.schedule run              # on a run day per config/search.yaml
    python -m jobradar.schedule run --not-before 08:00   # ... and not before 08:00
    python -m jobradar.schedule run --force      # now, whatever the cadence says
    python -m jobradar.schedule run --practice   # on sample postings, changing nothing

What it does (until 2.0, GitHub Actions' daily.yml and discover.yml did it):

1. Is another run in progress (runlock.py)? Is it still before the entry's
   time (``--not-before``: a catch-up start after a boot or login can come
   early)? If so, stop: exit 0.
2. Is it a run day? Not if a real run already happened today, or if
   config/search.yaml's ``schedule:`` says no (against the last run in
   reports/runs.jsonl). Is the monthly discovery due (once a calendar month,
   checked on every start, run day or not)? If neither, stop: exit 0.
   Otherwise wait for the network, which a machine just woken may not have
   yet (up to NETWORK_WAIT_SECONDS, then go ahead regardless).
3. On a run day:
   - the search (`jobradar.search.main`): fetch, dedup, filters, scoring,
     write-ups, the day's report with its run health, latest.json, the run's
     record in reports/runs.jsonl (the run log), the seen store;
   - the email (`jobradar.search.notify`): the headline and matches from
     latest.json, on a day worth it, when SMTP is set up in .env;
   - the archive sweep (`jobradar.archive`): reports and seen-store entries
     past their retention window;
   - the application sweep (`jobradar.apply --archive`): closed, ghosted and
     stale applications.
4. When the discovery is due: `jobradar.board_health` (are your boards still
   answering?), `jobradar.discovery.discover` (new companies, as suggestions
   in data/discovered_companies.yaml) and the summary email of both.

A failed search stops the job, the discovery included (it stays due, so the
next start does it). The other steps don't depend on each other: each one's
failure is logged and the others still run. Either way the exit code says it
(0 ok or nothing to do, 1 failed, 130 interrupted), which is what Task
Scheduler, launchd and systemd record. A failed send counts as a failed step
here, unlike in `python -m jobradar.search.notify`, which only logs it.

The job holds the search lock (runlock.SEARCH) from the first check to the
last step, so a search started from the browser page or a terminal waits its
turn, and so does the job when one of those is running: it exits 0 and the
next start of the scheduler catches up. The application sweep also needs the
applications lock; while a draft is being written, it is skipped for this
run.

When a step fails, the job sends a short failure notice, if SMTP is set up:
nothing else would, and a scheduled run has no console to look at.

The steps run in this one process rather than as `python -m` children: on
Windows each child of a windowless ``pythonw.exe`` would open a console
window. What the job prints goes where every other command's output goes;
with no console at all (``pythonw.exe``) it is dropped, and the run's record
in runs.jsonl is what remains, as it always was.

A practice run (``--practice``) is for testing a scheduler entry: started by
the scheduler, it shows the job works there without a real run. It skips the
cadence, runs the search's practice run (three made-up sample postings, real
Claude calls) and the archive sweep as a dry run. The application sweep has
no dry run, so it is left out. Instead of the day's email, which would be the
last real run's (a practice run writes no latest.json), it sends a short test
email, so the test covers email from the scheduler too, and notes at the end
of reports/practice.md whether it went out, and to whom. Nothing a real run
relies on changes.
"""

from __future__ import annotations

import contextlib
import logging
import os
import platform
import smtplib
import socket
import time
import traceback
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from dotenv import load_dotenv

from .. import runlock
from ..config import ConfigError
from . import ROOT, last_run_date, should_run_today

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INTERRUPTED = 130


class StepFailed(Exception):
    """A step failed for a reason its message explains (a bad key, a config
    typo): logged as that message, without a traceback."""


@dataclass(frozen=True)
class Step:
    name: str
    run: Callable[[], None]
    # A failure here skips every step after it.
    stops_job: bool = False


def _search(practice: bool) -> None:
    from ..search import main as search_main

    try:
        search_main.run(practice=practice)
    except search_main.AuthenticationConfigError as exc:
        raise StepFailed(str(exc)) from exc


def _email(root: Path, always: bool) -> None:
    from ..search import notify

    try:
        notify.notify(root, always=always)
    except (smtplib.SMTPException, OSError) as exc:
        raise StepFailed(f"sending the email failed: {exc}") from exc


PRACTICE_SUBJECT = "jobradar — practice run: email works"


def _practice_email(root: Path) -> None:
    from ..search import notify

    body = (
        f"The scheduled job ran a practice run on {platform.node() or 'your machine'}: "
        "the search on three made-up sample postings, with real Claude calls. "
        "This email is how a real run will tell you about its matches.\n\n"
        "The practice report is reports/practice.md. Nothing a real run relies on "
        "changed."
    )
    try:
        to = notify.deliver(PRACTICE_SUBJECT, body)
    except (smtplib.SMTPException, OSError) as exc:
        _note_in_practice_report(root, f"Sending it failed: {exc}. Check SMTP_USER, "
                                 "SMTP_PASS and the other mail settings in .env.")
        raise StepFailed(f"sending the practice email failed: {exc}") from exc
    if to is None:
        logger.info("SMTP not configured (SMTP_USER and SMTP_PASS in .env): no email.")
        _note_in_practice_report(root, (
            "Not sent: email isn't set up in this copy (SMTP_USER and SMTP_PASS in "
            ".env), so the scheduled job sends no email. See docs/SCHEDULE.md, "
            "\"Email\"."
        ))
    else:
        logger.info("Sent the practice email to %s", to)
        _note_in_practice_report(root, (
            f"Sent to {to} at {time.strftime('%H:%M')}. If it hasn't arrived, look in "
            "the spam folder."
        ))


def _note_in_practice_report(root: Path, text: str) -> None:
    """What became of the test email, at the end of reports/practice.md: a
    scheduled run has no console, and without this "result 0" reads the same
    whether the email went out or email isn't set up."""
    from ..search.report import PRACTICE_REPORT

    path = root / "reports" / PRACTICE_REPORT
    try:
        if not path.is_file():
            return
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n## Test email\n\n{text}\n")
    except OSError as exc:  # the email step's outcome stands either way
        logger.warning("Could not note the test email in %s: %s", path, exc)


def _archive(root: Path, practice: bool) -> None:
    from .. import archive

    archive.run(root, dry_run=practice)


def _application_sweep(root: Path) -> None:
    from ..apply import main as apply_main

    # Taken here rather than left to apply: busy is no failure for the job, as
    # it would be for a command someone typed. The sweep has the next run.
    try:
        with runlock.held(root, runlock.APPLICATIONS, "the scheduled job's application sweep"):
            apply_main.main(["--archive"])
    except runlock.Busy as busy:
        logger.info("Application sweep skipped: %s. The next run does it.", busy.description)


def _discover() -> None:
    from ..discovery import discover

    discover.main([])


def _board_check() -> None:
    """The boards you selected; with JOBRADAR_CATALOG_MARKETS in .env (e.g.
    "ch", or "ch uk"), every board in those markets' shared lists too, for
    whoever maintains config/boards/."""
    from .. import board_health

    args: list[str] = []
    for market in os.environ.get("JOBRADAR_CATALOG_MARKETS", "").split():
        args += ["--catalog", market]
    board_health.main(args)


def _discovery_email(root: Path) -> None:
    from ..discovery import notify_discovery

    try:
        notify_discovery.send_summary(root, fresh_on=date.today())
    except (smtplib.SMTPException, OSError) as exc:
        raise StepFailed(f"sending the discovery email failed: {exc}") from exc


def discovery_steps(root: Path) -> list[Step]:
    """The monthly discovery, as the retired discover.yml ran it. None stops
    the others: the email sends only what this run wrote (see
    notify_discovery.send_summary), so a failed discovery doesn't mail last
    month's suggestions as new."""
    # The board check goes first: discovery's slug guesses are mostly misses,
    # and Workable answers a handful of 404s in a row with a 429 block on
    # every request from the address, real boards included. Run after
    # discovery, the check found all 7 Workable boards unreachable
    # (2026-12-01).
    return [
        Step("board check", _board_check),
        Step("discovery", _discover),
        Step("discovery email", partial(_discovery_email, root)),
    ]


def discovery_due(root: Path, today: date) -> bool:
    """Whether this month's discovery is still to run: once per calendar
    month, as the cloud's run on the 1st did, judged by the date in the
    suggestions file every discovery run rewrites. A month the machine
    missed the 1st, the first start after it runs it; a run that failed
    leaves the date as it was, so the next start tries again."""
    from ..discovery.notify_discovery import SUGGESTIONS, discovered_on

    last = discovered_on(root / SUGGESTIONS)
    return last is None or (last.year, last.month) < (today.year, today.month)


def default_steps(
    root: Path, *, practice: bool = False, force_email: bool = False
) -> list[Step]:
    steps = [
        Step("search", partial(_search, practice), stops_job=True),
        Step("email", partial(_practice_email, root) if practice else partial(_email, root, force_email)),
        Step("archive sweep (reports, seen postings)", partial(_archive, root, practice)),
    ]
    if not practice:
        steps.append(Step("application sweep", partial(_application_sweep, root)))
    return steps


# A start this much before the entry's time still counts as at it: a
# scheduler may fire a few seconds early.
NOT_BEFORE_GRACE = timedelta(minutes=2)


def too_early(now: datetime, not_before: tuple[int, int] | None) -> bool:
    if not_before is None:
        return False
    hour, minute = not_before
    return now < now.replace(hour=hour, minute=minute, second=0, microsecond=0) - NOT_BEFORE_GRACE


# Right after a wake the network can take a minute or two to come back; a run
# started then would fail on its first request (the key check) and the day
# would be lost. After this long, it goes ahead and lets the search fail with
# its own message.
NETWORK_WAIT_SECONDS = 300
NETWORK_RETRY_SECONDS = 10
API_HOST = "api.anthropic.com"


def _api_address() -> tuple[str, int] | None:
    """Where the search's first request goes, or None when a proxy carries
    it: then a direct connection says nothing about whether it will work."""
    if any(os.environ.get(name) for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")):
        return None
    base = urlparse(os.environ.get("ANTHROPIC_BASE_URL") or f"https://{API_HOST}")
    if not base.hostname:
        return None
    return base.hostname, base.port or (80 if base.scheme == "http" else 443)


def _reachable(address: tuple[str, int]) -> bool:
    try:
        socket.create_connection(address, timeout=5).close()
    except OSError:
        return False
    return True


def wait_for_network(
    address: tuple[str, int] | None,
    *,
    reachable: Callable[[tuple[str, int]], bool] = _reachable,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    limit: float = NETWORK_WAIT_SECONDS,
) -> bool:
    """Wait until the API host answers, up to `limit` seconds. True when it
    did (or there's nothing to check); False when time ran out."""
    if address is None or reachable(address):
        return True
    host = address[0]
    logger.info("No connection to %s yet; waiting up to %d min.", host, limit // 60)
    deadline = clock() + limit
    while clock() < deadline:
        sleep(NETWORK_RETRY_SECONDS)
        if reachable(address):
            logger.info("Connected.")
            return True
    logger.warning("Still no connection to %s; going ahead anyway.", host)
    return False


def _version(root: Path) -> str:
    try:
        from ..updates import code_version

        return code_version(root)
    except Exception:  # noqa: BLE001 - a header line must not stop the run
        return "unknown"


def _duration(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes} min {secs} s" if minutes else f"{secs} s"


# Lines of a traceback a failure notice keeps: the end, where the error is.
NOTICE_TRACEBACK_LINES = 20


def _run_step(step: Step) -> str | None:
    """Run one step; None if it succeeded, else what went wrong, as the
    failure notice gives it. KeyboardInterrupt goes through."""
    logger.info("Step: %s", step.name)
    try:
        step.run()
    except SystemExit as exc:
        # The command-line mains end that way; 0 and None are success.
        if exc.code in (None, 0):
            return None
        logger.error("%s stopped: %s", step.name, exc.code)
        return str(exc.code)
    except (StepFailed, ConfigError) as exc:
        logger.error("%s failed: %s", step.name, exc)
        return str(exc)
    except Exception as exc:  # noqa: BLE001 - one step's crash is reported, not raised
        logger.exception("%s failed", step.name)
        return _traceback(exc)
    return None


def _traceback(exc: BaseException) -> str:
    lines = "".join(traceback.format_exception(exc)).rstrip().splitlines()
    return "\n".join(lines[-NOTICE_TRACEBACK_LINES:])


def failure_notice(
    failures: list[tuple[str, str]], skipped: list[str], *, mode: str, when: str
) -> tuple[str, str]:
    """(subject, body) of the failure notice. Pure."""
    names = ", ".join(name for name, _ in failures)
    subject = f"jobradar — {mode} run failed: {names}"
    lines = [
        f"The {mode} run on {platform.node() or 'your machine'} at {when} failed.",
        "",
    ]
    for name, error in failures:
        lines += [f"{name}:", error, ""]
    if skipped:
        lines += [f"Not run after it: {', '.join(skipped)}.", ""]
    lines += [
        "To see everything it printed, run it by hand in your copy's folder:",
        "    uv run python -m jobradar.schedule run --force",
    ]
    return subject, "\n".join(lines)


def _send_notice(subject: str, body: str) -> None:
    from ..search import notify

    to = notify.deliver(subject, body)
    if to is None:
        logger.info("SMTP not configured: no failure notice sent.")
    else:
        logger.info("Sent a failure notice to %s", to)


def _notify_failure(notice, failures, skipped, mode: str, started_at: str) -> None:
    """Send the failure notice. Its own failure is logged, never raised: the
    run has already failed, and the exit code says so."""
    subject, body = failure_notice(failures, skipped, mode=mode, when=started_at)
    try:
        notice(subject, body)
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not send the failure notice: %s", exc)


def run_job(
    root: Path,
    *,
    force: bool = False,
    practice: bool = False,
    force_email: bool = False,
    not_before: tuple[int, int] | None = None,
    today: date | None = None,
    now: datetime | None = None,
    steps: list[Step] | None = None,
    monthly: list[Step] | None = None,
    notice=None,
    network: Callable[[], object] | None = None,
) -> int:
    """The job; returns its exit code. `not_before` (hour, minute): a
    scheduled run started before then does nothing. `today`, `now`, `steps`
    (a run day's), `monthly` (the discovery's), `notice` (how a failure
    notice is sent) and `network` (the wait for it) replace the real ones in
    tests."""
    started = time.monotonic()
    started_at = time.strftime("%H:%M")
    notice = notice or _send_notice
    mode = "practice" if practice else "forced" if force else "scheduled"
    logger.info("jobradar %s, %s run.", _version(root), mode)

    # Once, for every step, before any of them reads the environment.
    load_dotenv(root / ".env")

    # A practice run writes nothing another run does, so it takes no lock.
    with contextlib.ExitStack() as stack:
        if not practice:
            try:
                stack.enter_context(runlock.held(root, runlock.SEARCH, "the scheduled job"))
            except runlock.Busy as busy:
                logger.info(
                    "Another run is in progress: %s. Nothing to do; the next start catches up.",
                    busy.description,
                )
                return EXIT_OK
        return _locked_run(
            root, mode=mode, practice=practice, force_email=force_email,
            not_before=not_before, now=_now(now, today), steps=steps, monthly=monthly,
            notice=notice,
            network=network or (lambda: wait_for_network(_api_address())),
            started=started, started_at=started_at,
        )


class _CheckFailed(Exception):
    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


def _run_day(root: Path, today: date) -> bool:
    """Whether a scheduled start searches today. Raises _CheckFailed when
    config/search.yaml can't say."""
    # Kept apart from the cadence below, so that neither is load-bearing
    # for the other: this one is about the day, the cadence about the
    # interval (schedule/__init__.py).
    try:
        last = last_run_date(root / "reports")
    except Exception:  # noqa: BLE001 - the cadence check below decides then
        last = None
    if last is not None and last == today:
        logger.info("Today's run already happened.")
        return False
    try:
        decision = should_run_today(root, today)
    except ConfigError as exc:
        logger.error("%s", exc)
        raise _CheckFailed(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - nobody watches a scheduled run
        logger.exception("Could not decide whether today is a run day")
        raise _CheckFailed(_traceback(exc)) from exc
    if not decision.run:
        logger.info("Not a run day: %s.", decision.reason)
        return False
    logger.info("Run day: %s.", decision.reason)
    return True


def _now(now: datetime | None, today: date | None) -> datetime:
    if now is not None:
        return now
    if today is not None:
        return datetime.combine(today, datetime.now().time())
    return datetime.now()


def _locked_run(
    root: Path, *, mode: str, practice: bool, force_email: bool,
    not_before: tuple[int, int] | None, now: datetime, steps: list[Step] | None,
    monthly: list[Step] | None, notice, network: Callable[[], object],
    started: float, started_at: str,
) -> int:
    today = now.date()
    search = True
    if mode == "scheduled":
        if too_early(now, not_before):
            hour, minute = not_before
            logger.info(
                "Started before %02d:%02d (after a boot or login, say). Nothing to do; "
                "the %02d:%02d start runs it.", hour, minute, hour, minute,
            )
            return EXIT_OK
        try:
            search = _run_day(root, today)
        except _CheckFailed as failed:
            _notify_failure(notice, [("run-day check", failed.error)], [], mode, started_at)
            return EXIT_FAILED
    elif mode == "forced":
        logger.info("Forced: running whatever config/search.yaml's schedule says.")
    else:
        logger.info("Practice: sample postings, nothing a real run relies on changes.")

    # Checked on every start, run day or not, so a weekly search doesn't
    # hold it up. A practice run changes nothing, so it has none.
    discover = False
    if not practice:
        try:
            discover = discovery_due(root, today)
        except Exception:  # noqa: BLE001 - the next start asks again
            logger.exception("Could not tell whether the monthly discovery is due")
        if discover:
            logger.info("The monthly discovery is due.")

    if not search and not discover:
        logger.info("Nothing to do.")
        return EXIT_OK
    run = []
    if search:
        run += steps if steps is not None else default_steps(
            root, practice=practice, force_email=force_email
        )
    if discover:
        run += monthly if monthly is not None else discovery_steps(root)
    steps = run

    if mode != "forced":  # started by a scheduler, maybe just after a wake
        try:
            network()
        except KeyboardInterrupt:
            logger.error("Interrupted while waiting for the network.")
            return EXIT_INTERRUPTED
    failures: list[tuple[str, str]] = []
    skipped: list[str] = []
    try:
        for index, step in enumerate(steps):
            error = _run_step(step)
            if error is None:
                continue
            failures.append((step.name, error))
            if step.stops_job:
                skipped = [s.name for s in steps[index + 1:]]
                if skipped:
                    logger.error("Not running the steps after it: %s.", ", ".join(skipped))
                break
    except KeyboardInterrupt:
        logger.error("Interrupted (%s).", _duration(time.monotonic() - started))
        return EXIT_INTERRUPTED

    took = _duration(time.monotonic() - started)
    if failures:
        logger.error(
            "Finished: failed (%s) after %s.", ", ".join(n for n, _ in failures), took
        )
        _notify_failure(notice, failures, skipped, mode, started_at)
        return EXIT_FAILED
    logger.info("Finished: ok, %s.", took)
    return EXIT_OK


def main(
    *,
    force: bool = False,
    practice: bool = False,
    force_email: bool = False,
    not_before: tuple[int, int] | None = None,
) -> int:
    # The format search.main sets on import; set here first so the job's own
    # lines look the same (basicConfig does nothing once a handler exists).
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    return run_job(
        ROOT, force=force, practice=practice, force_email=force_email, not_before=not_before
    )
