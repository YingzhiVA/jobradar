"""Decides whether today is a run day, per ``schedule:`` in config/search.yaml.

Why this exists as code rather than as a cron line: a scheduler's trigger (a
systemd timer, a Windows task, a launchd agent) is static — it cannot read a
value out of a config file, and the user's dial lives in a config file. So the
trigger fires every day and asks this module whether to go ahead:

- the scheduled job, ``python -m jobradar.schedule run`` (schedule/job.py),
  gates its run-day steps on it;
- ``python -m jobradar.schedule --check [--date]`` prints the answer;
- ``jobradar.search.main --respect-schedule`` asks the same question for the
  search alone.

The cadence is "at least N days since the last completed run", measured against
``reports/runs.jsonl``, the run ledger. Two reasons for that rather than a
modulo on the calendar:

- It self-heals. A machine is sometimes off; with a modulo, a missed Wednesday
  on an every-other-day cadence means waiting until Friday. Here, Thursday is
  simply already due.
- It has no anchor date to keep in sync. Changing the cadence in the YAML takes
  effect from the last run, with nothing else to update.

``runs.jsonl`` is the ledger rather than ``reports/YYYY-MM-DD.md`` because the
retention sweep relocates dated reports into ``reports/archive/`` but never
touches runs.jsonl.

This is a cadence gate only. It deliberately does NOT re-implement the job's
"has today's run already happened?" check — that one protects against a
double run on the same day and stays in the job; with any interval >= 1 day
this gate happens to cover the same case, but the two answer different
questions and are kept separate so neither is load-bearing for the other.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from ..config import ConfigError, Schedule, load_search_settings

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[3]  # project root, above src/jobradar/schedule/
RUNS_FILENAME = "runs.jsonl"


def is_practice_run(record: dict) -> bool:
    """A practice run (--practice) scores made-up postings and is not a day's
    run. Practice runs now write reports/practice.json, not the ledger, but a
    ledger from before that still holds them: known by their only source,
    "fixture" (or the "practice" flag the record in practice.json carries)."""
    if record.get("practice"):
        return True
    return [s.get("name") for s in record.get("sources") or []] == ["fixture"]


@dataclass(frozen=True)
class Decision:
    run: bool
    reason: str


def last_run_date(reports_dir: Path) -> date | None:
    """The date of the most recent recorded run, or None if there is none.
    Practice runs don't count: one must not stand in for the day's real run.

    Reads the whole ledger rather than just the last line: records are appended
    in run order, but a rebase or a manual edit can leave them out of date
    order, and taking the max is both cheap (one line per run) and immune to
    that. A corrupt or dateless line is skipped, never fatal — a malformed
    ledger must not be able to stop the search from running.
    """
    path = reports_dir / RUNS_FILENAME
    if not path.exists():
        return None
    latest: date | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
            if is_practice_run(record):
                continue
            recorded = date.fromisoformat(record["date"])
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        if latest is None or recorded > latest:
            latest = recorded
    return latest


def decide(today: date, last_run: date | None, schedule: Schedule) -> Decision:
    """Whether to run on `today`, given when the last run was.

    Weekday first, then the interval: a day that isn't a run day at all is a
    plain "not today", regardless of how overdue the cadence is.
    """
    if not schedule.allows_weekday(today.weekday()):
        days = ", ".join(schedule.days_of_week)
        return Decision(
            False,
            f"{today.strftime('%A')} is not a configured run day (days_of_week: {days})",
        )

    interval = schedule.interval_days
    if last_run is None:
        return Decision(True, "no previous run recorded")

    elapsed = (today - last_run).days
    if elapsed < 0:
        # The ledger is ahead of today — a clock skew, a hand-edited record, or
        # a re-run of an older checkout. Refusing would strand the schedule
        # indefinitely, so run and say why it looked odd.
        return Decision(
            True, f"last recorded run is in the future ({last_run.isoformat()}); running anyway"
        )
    if elapsed < interval:
        return Decision(
            False,
            f"last run was {last_run.isoformat()} ({elapsed} day(s) ago); "
            f"frequency '{schedule.frequency}' wants at least {interval}",
        )
    return Decision(
        True,
        f"last run was {last_run.isoformat()} ({elapsed} day(s) ago); "
        f"frequency '{schedule.frequency}' wants at least {interval}",
    )


def should_run_today(root: Path, today: date | None = None) -> Decision:
    """The cadence decision for a checkout, reading both config and ledger."""
    settings = load_search_settings(root)
    return decide(
        today or date.today(),
        last_run_date(root / "reports"),
        settings.schedule,
    )
