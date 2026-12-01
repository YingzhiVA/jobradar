"""Command line for jobradar.schedule.

    python -m jobradar.schedule [--check] [--date YYYY-MM-DD]  # is today a run day?
    python -m jobradar.schedule run                            # the scheduled job
    python -m jobradar.schedule run --force                    # ... whatever the cadence says
    python -m jobradar.schedule run --practice                 # ... as a practice run, changing nothing
    python -m jobradar.schedule show [--time HH:MM]            # the scheduler entry for this machine
    python -m jobradar.schedule show --practice                # ... a test entry, starting run --practice
    python -m jobradar.schedule install [--time HH:MM]         # register that entry
    python -m jobradar.schedule install --practice             # ... the test entry, started at once
    python -m jobradar.schedule status                         # installed? the last start and result
    python -m jobradar.schedule remove                         # unregister it

Without a command it answers whether today is a run day (--date previews
another). ``run`` is what a scheduler on your own machine starts: see
schedule/job.py. ``show`` prints
that scheduler entry for the machine it runs on: see schedule/entry.py.
``install``, ``status`` and ``remove`` do it for you: see schedule/install.py.
"""

from __future__ import annotations

import argparse
import logging
from datetime import date

from ..config import ConfigError
from . import ROOT, should_run_today

logger = logging.getLogger("jobradar.schedule")


def _check(today: date) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        decision = should_run_today(ROOT, today)
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1

    verdict = "RUN" if decision.run else "SKIP"
    logger.info("%s %s — %s", today.isoformat(), verdict, decision.reason)

    # Exit 0 either way: "not a run day" is a normal outcome, not a failure.
    return 0


def _time(text: str) -> str:
    from .entry import parse_time

    try:
        parse_time(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return text.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m jobradar.schedule",
        description="Whether today is a run day per config/search.yaml, and the scheduled job.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Print whether today is a run day. The default when no command is given.",
    )
    parser.add_argument(
        "--date",
        help="Evaluate against this date (YYYY-MM-DD) instead of today — useful for previewing.",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    run = commands.add_parser(
        "run",
        help="The scheduled job: the search, then the archive sweeps.",
        description=(
            "What a scheduler on your machine starts. Runs only on a run day per "
            "config/search.yaml."
        ),
    )
    mode = run.add_mutually_exclusive_group()
    mode.add_argument(
        "--force",
        action="store_true",
        help="Run now, even if config/search.yaml's schedule says today isn't a run day.",
    )
    run.add_argument(
        "--not-before",
        type=_time,
        metavar="HH:MM",
        help="Do nothing when started before this time of day (a catch-up start after a "
        "boot or login). The scheduler entry passes its own time.",
    )
    mode.add_argument(
        "--practice",
        action="store_true",
        help="A practice run of the job, for testing a scheduler entry (see show "
        "--practice): the search's practice run (three made-up sample postings, real "
        "Claude calls, a few cents) and the archive sweep as a dry run. Changes nothing "
        "a real run relies on.",
    )
    show = commands.add_parser(
        "show",
        help="Print the scheduler entry that starts the job on this machine (changes nothing).",
        description=(
            "Print what to paste to have this machine's scheduler start the job every "
            "day, with this checkout's paths filled in. Changes nothing on the system."
        ),
    )
    show.add_argument(
        "--time",
        default=None,
        type=_time,
        help="Time of day to start it, HH:MM on a 24-hour clock (default 08:00).",
    )
    show.add_argument(
        "--practice",
        action="store_true",
        help="Print a test entry instead, which starts the job as a practice run: to "
        "check that the scheduler can start it, without a real run. Paste the real "
        "entry afterwards; it replaces the test one.",
    )
    install = commands.add_parser(
        "install",
        help="Register the entry `show` prints with this machine's scheduler.",
        description=(
            "Register the scheduler entry that starts the job every day (the one "
            "`show` prints), replacing one installed before."
        ),
    )
    install.add_argument(
        "--time", default=None, type=_time,
        help="Time of day to start it, HH:MM on a 24-hour clock (default 08:00).",
    )
    install.add_argument(
        "--practice",
        action="store_true",
        help="Install the test entry instead and start it at once: a practice run "
        "started by the scheduler. `status` shows how it went; `install` then puts the "
        "real entry in its place.",
    )
    commands.add_parser(
        "status",
        help="Whether the entry is installed, its last start and result, and the last run.",
    )
    commands.add_parser("remove", help="Unregister the entry: nothing starts the job any more.")
    run.add_argument(
        "--force-email",
        action="store_true",
        help="Send the email even on a quiet day (no matches, nothing to flag): to "
        "check delivery with a real run.",
    )
    args = parser.parse_args(argv)

    if args.command == "show":
        from .entry import DEFAULT_TIME, render, this_machine

        print(render(this_machine(), args.time or DEFAULT_TIME, practice=args.practice), end="")
        return 0

    if args.command in ("install", "status", "remove"):
        from . import install as installer

        if args.command == "install":
            return installer.install_main(args.time, practice=args.practice)
        if args.command == "status":
            return installer.status_main()
        return installer.remove_main()

    if args.command == "run":
        # Imported here, not at the top: the check above needs none of it.
        from .entry import parse_time
        from .job import main as run_job

        return run_job(
            force=args.force, practice=args.practice, force_email=args.force_email,
            not_before=parse_time(args.not_before) if args.not_before else None,
        )

    return _check(date.fromisoformat(args.date) if args.date else date.today())


if __name__ == "__main__":
    raise SystemExit(main())
