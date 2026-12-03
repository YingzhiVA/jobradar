"""Renders the daily output: a detailed markdown report (reports/YYYY-MM-DD.md)
and a short summary (reports/latest.json) that the scheduled routine reads
to compose the push notification headline.

This is purely the deliverable — the few roles worth the job-seeker's time.
The operator-facing quality signal that used to ride along here (the "dropped
this run" near-miss audit) now lives in the per-run observability artifact
(search/observability.py), which also correctly distinguishes a quota-deferred
role from one that fell below a floor — a line this report conflated.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from ..models import FinalPosting
from .run_health import NEW, PERSISTENT, Flag, readable, subjects_beyond
from .sources.base import LIVENESS_UNVERIFIED

# Shown against the link of a posting whose URL nothing in this run could confirm
# is still open (see search/liveness.py). The pipeline keeps such postings on
# purpose — a live role shouldn't be discarded over a 403 or a network blip — but
# the reader is the one spending an hour on a cover letter, so they get told which
# links are a guess. Without this, a bot-blocked host's 403 is indistinguishable
# from a healthy 200 by the time a role reaches this page.
#
# Emitted as a metadata bullet, not free text, so it stays with the link it's
# about and so apply/findings.py's report parser skips it along with the other
# bullets — the caveat belongs to the reader, not in the write-up text that
# grounds a later cover letter.
_UNVERIFIED_NOTE = (
    "- ⚠️ **Link unverified** — this posting's page did not answer when checked "
    "(bot protection or a network error), so it could not be confirmed still open. "
    "Open it before spending time on this one."
)


# The practice run's report: one file, replaced by each practice run, never
# dated, so it is not a day's report, not archived, and not read for findings.
PRACTICE_REPORT = "practice.md"

# Where a match came from, as the reader should see it. The board connectors
# name their applicant-tracking system (greenhouse, lever, …); those are the
# boards chosen in companies.yaml. The web search is not limited to them, so a
# match from a company never chosen comes from there, and says so.
_SOURCE_LABELS = {
    "web_search": "web search",
    "eth_jobs": "ETH Zurich job board",
    "arbeitnow": "Arbeitnow job board",
    "fixture": "practice sample",
    "company_pages": "your company boards",
}


def source_label(source: str) -> str:
    if source in _SOURCE_LABELS:
        return _SOURCE_LABELS[source]
    return f"your company boards ({source.replace('_', ' ').title()})"


# The company-boards source: degraded when too many of its boards can't be
# read (sources/company_pages._DEGRADED_SKIP_FRACTION), which the notes below
# say in boards, not as a failed source.
COMPANY_PAGES = "company_pages"

# What a bot check means for the reader. Not "it depends on where the run
# comes from": on 2026-12-02 Workday's check refused a home connection, let
# other Workday hosts through in the same run, and had let the same place
# through the day before. From 2026-11-26 to 2026-12-03 Julius Baer's board
# got through on 3 runs of 9, with no pattern to which.
BOT_CHECK_ADVICE = (
    "A retry within the run doesn't get past the check, but the check lets "
    "some runs through at random, and a run that gets through picks up the "
    "postings missed here."
)


def boards_with_last_read(boards: list[str], last_read: dict[str, str | None] | None) -> str:
    """The boards a bot check blocked, each with the date of the last run
    that read it (observability.last_reads), comma-separated; just the
    names when there are no dates (a practice run, older callers)."""
    if last_read is None:
        return ", ".join(boards)
    return ", ".join(
        f"{board} (last read {last_read[board]})" if last_read.get(board) else f"{board} (not read yet)"
        for board in boards
    )


def _joined(items: list[str]) -> str:
    """"a", "a and b", "a, b and c"."""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _named_source(source: str) -> str:
    label = source_label(source)
    return label if label.startswith("your ") else f"the {label}"


def incomplete_reasons(
    failed_sources: list[str],
    unread_boards: list[str] | None = None,
    boards_total: int = 0,
    *,
    short: bool = False,
) -> list[str]:
    """Why a degraded run is incomplete, one phrase per cause, for the report,
    the headline (`short`) and the email. The company boards degrade the run
    by having too many boards unread, so that cause is told as a count of
    boards; a source that failed outright is named."""
    unread_boards = unread_boards or []
    reasons = []
    by_boards = COMPANY_PAGES in failed_sources and bool(unread_boards)
    if by_boards:
        count = f"{len(unread_boards)} of {boards_total}"
        reasons.append(f"{count} boards unread" if short else f"{count} company boards could not be read")
    failed = [s for s in failed_sources if not (s == COMPANY_PAGES and by_boards)]
    if failed:
        reasons.append(f"{_joined([_named_source(s) for s in failed])} failed")
    return reasons or ["a source failed"]


def _degraded_note(
    failed_sources: list[str],
    unread_boards: list[str],
    boards_total: int,
    blocked_boards: list[str],
    last_read: dict[str, str | None] | None = None,
) -> str:
    """The report's warning for an incomplete run. When the company boards
    are the cause it names the unread boards and, if a bot check refused
    them, says so here: the blocked-boards note would only repeat it."""
    reasons = incomplete_reasons(failed_sources, unread_boards, boards_total)
    by_boards = COMPANY_PAGES in failed_sources and bool(unread_boards)
    note = "⚠️ This run was **incomplete**: " + reasons[0] + "."
    blocked: list[str] = []
    if by_boards:
        blocked = [b for b in unread_boards if b in blocked_boards]
        others = [b for b in unread_boards if b not in blocked_boards]
        if blocked:
            note += (
                " Cloudflare's bot check, in front of their job sites, refused this "
                "run's requests to " + boards_with_last_read(blocked, last_read) + "."
            )
        if others:
            note += (" The others" if blocked else " They") + " failed: " + ", ".join(others) + "."
    if len(reasons) > 1:
        note += " Also, " + reasons[1] + "."
    note += " Matches may be missing, so this is not a confirmed quiet day."
    if blocked:
        note += " " + BOT_CHECK_ADVICE
    return note


def blocked_note(blocked_boards: list[str], last_read: dict[str, str | None] | None = None) -> str:
    """Why some boards found nothing: Cloudflare's bot protection refused the
    run (see sources/backoff.is_bot_challenge). On a run that isn't degraded:
    a handful of blocked boards doesn't make it incomplete, and when they do,
    the incomplete note says it instead."""
    count = len(blocked_boards)
    return (
        f"⚠️ {count} board{'s' if count != 1 else ''} could not be searched: "
        + boards_with_last_read(blocked_boards, last_read)
        + ". Cloudflare's bot check, in front of these job sites, refused this "
        "run's requests, so their postings are missing from it. " + BOT_CHECK_ADVICE
    )


def _code(text: str) -> str:
    """Text as inline code, so a message's URLs and underscores show as
    written. Backticks inside become quotes: they would end the span."""
    return "`" + " ".join(text.replace("`", "'").split()) + "`"


def render_health(flags: list[Flag]) -> list[str]:
    """The report's "Run health" section (see search/run_health.py), or no
    lines when nothing is flagged. Its own "## " heading ends the last match
    above it for every reader of the report (apply/findings.py, ui/views.py)."""
    if not flags:
        return []
    lines = [
        "",
        "## Run health",
        "",
        "Warnings from this run worth a look: new ones, ones that came back on "
        "several runs in a row, and ones far more frequent than usual. The counts "
        "for every warning are in reports/runs.jsonl.",
        "",
    ]
    for flag in flags:
        times = f"{flag.count} time{'s' if flag.count != 1 else ''}"
        message = readable(flag.template, flag.example)
        if flag.kind == NEW:
            head = f"**New** ({flag.logger}), {times}"
        elif flag.kind == PERSISTENT:
            head = f"**{flag.runs} runs in a row** ({flag.logger})"
            others = subjects_beyond(message, flag.subjects)
            if others:
                shown = ", ".join(_code(s) for s in others[:3])
                more = len(others) - 3
                head += f" for {shown}" + (f" and {more} more" if more > 0 else "")
        else:
            head = f"**More than usual** ({flag.logger}), {times}, usually {flag.usual:g}"
        lines.append(f"- {head}: {_code(message)}")
    lines.append("")
    return lines


def render_markdown(
    finals: list[FinalPosting],
    run_date: date,
    *,
    degraded: bool = False,
    failed_sources: list[str] | None = None,
    floors: tuple[int, int] | None = None,
    blocked_boards: list[str] | None = None,
    unread_boards: list[str] | None = None,
    boards_total: int = 0,
    last_read: dict[str, str | None] | None = None,
    health: list[Flag] | None = None,
) -> str:
    lines = [f"# Job matches — {run_date.isoformat()}", ""]
    lines += _render_run(
        finals, degraded=degraded, failed_sources=failed_sources, floors=floors,
        blocked_boards=blocked_boards, unread_boards=unread_boards, boards_total=boards_total,
        last_read=last_read,
    )
    lines += render_health(health or [])
    return "\n".join(lines)


def below_floors(skill: int, interest: int, floors: tuple[int, int]) -> str:
    """Which of your floors a score misses, in words; empty if none. Only a
    practice run shows a posting below them (see search/main.py)."""
    min_skill, min_interest = floors
    misses = []
    if skill < min_skill:
        misses.append(f"skill {skill} is under your floor of {min_skill}")
    if interest < min_interest:
        misses.append(f"interest {interest} is under your floor of {min_interest}")
    return " and ".join(misses)


def render_later_run(
    finals: list[FinalPosting],
    run_at: datetime,
    *,
    degraded: bool = False,
    failed_sources: list[str] | None = None,
    blocked_boards: list[str] | None = None,
    unread_boards: list[str] | None = None,
    boards_total: int = 0,
    last_read: dict[str, str | None] | None = None,
    health: list[Flag] | None = None,
) -> str:
    """A further run on a day that already has a report, as a section to add
    to it. Its own "## " heading ends the last match above it for every
    reader of the report (apply/findings.py, ui/views.py)."""
    lines = ["", f"## Later run at {run_at.strftime('%H:%M')}", ""]
    lines += _render_run(
        finals, degraded=degraded, failed_sources=failed_sources,
        blocked_boards=blocked_boards, unread_boards=unread_boards, boards_total=boards_total,
        last_read=last_read,
        empty="No new matches in this run.",
    )
    lines += render_health(health or [])
    return "\n".join(lines)


def _render_run(
    finals: list[FinalPosting],
    *,
    degraded: bool = False,
    failed_sources: list[str] | None = None,
    floors: tuple[int, int] | None = None,
    blocked_boards: list[str] | None = None,
    unread_boards: list[str] | None = None,
    boards_total: int = 0,
    last_read: dict[str, str | None] | None = None,
    empty: str = (
        "No matches today. This is a valid, expected outcome — not every "
        "day has a posting worth surfacing."
    ),
) -> list[str]:
    lines: list[str] = []
    blocked_boards = blocked_boards or []
    unread_boards = unread_boards or []
    if degraded:
        lines.append(
            _degraded_note(failed_sources or [], unread_boards, boards_total, blocked_boards, last_read)
        )
        lines.append("")
    told = degraded and COMPANY_PAGES in (failed_sources or []) and unread_boards
    if blocked_boards and not told:
        lines.append(blocked_note(blocked_boards, last_read))
        lines.append("")

    best = [f for f in finals if f.tier == "best"]
    okay = [f for f in finals if f.tier == "okay"]

    if not finals:
        lines.append(empty)
    else:
        # Counted rather than assumed: output.max_best in config/search.yaml can
        # be raised above 1, so "1 strong match" is no longer a given.
        summary_bits = []
        if best:
            summary_bits.append(f"{len(best)} strong match{'es' if len(best) != 1 else ''}")
        if okay:
            summary_bits.append(f"{len(okay)} okay match{'es' if len(okay) != 1 else ''}")
        lines.append(", ".join(summary_bits))
        lines.append("")

        for final in best + okay:
            posting = final.scored.posting
            lines.append(f"## [{final.tier.upper()}] {posting.title} — {posting.company}")
            lines.append("")
            lines.append(f"- Link: {posting.url}")
            if posting.liveness == LIVENESS_UNVERIFIED:
                lines.append(_UNVERIFIED_NOTE)
            lines.append(f"- Location: {posting.location_text or 'n/a'}")
            lines.append(f"- Found by: {source_label(posting.source)}")
            miss = floors and below_floors(final.scored.skill_score, final.scored.interest_score, floors)
            if miss:
                lines.append(f"- Below your floors: {miss}, so a real search would not show it.")
            lines.append(
                f"- Skill score: {final.scored.skill_score}/100, "
                f"Interest score: {final.scored.interest_score}/100"
            )
            lines.append(f"- Best-fit CV: {final.scored.best_cv}")
            lines.append("")
            lines.append(final.writeup)
            lines.append("")

    return lines


def render_summary(
    finals: list[FinalPosting],
    run_date: date,
    *,
    degraded: bool = False,
    failed_sources: list[str] | None = None,
    blocked_boards: list[str] | None = None,
    unread_boards: list[str] | None = None,
    boards_total: int = 0,
    last_read: dict[str, str | None] | None = None,
    health: list[Flag] | None = None,
) -> dict:
    failed_sources = failed_sources or []
    blocked_boards = blocked_boards or []
    unread_boards = unread_boards or []
    best = [f for f in finals if f.tier == "best"]
    okay = [f for f in finals if f.tier == "okay"]

    if not finals and degraded:
        # Don't let a broken run masquerade as a quiet day in the push headline.
        reasons = incomplete_reasons(failed_sources, unread_boards, boards_total, short=True)
        headline = f"No matches — run incomplete ({'; '.join(reasons)})"
    elif not finals and blocked_boards:
        # Not a confirmed quiet day either: say so where it is read first.
        count = len(blocked_boards)
        headline = f"No matches today ({count} board{'s' if count != 1 else ''} blocked)"
    elif not finals:
        headline = "No matches today"
    elif best:
        # The top pick is named in full; any further ones (possible once
        # output.max_best > 1) are counted, to keep the push/email subject line
        # short enough to read on a lock screen.
        headline = (
            f"{len(best)} strong match{'es' if len(best) != 1 else ''}: "
            f"{best[0].scored.posting.title} @ {best[0].scored.posting.company}"
        )
        extra = [f"+{len(best) - 1} more strong"] if len(best) > 1 else []
        if okay:
            extra.append(f"+{len(okay)} okay")
        if extra:
            headline += f" ({', '.join(extra)})"
    else:
        headline = f"{len(okay)} okay match{'es' if len(okay) != 1 else ''}, no standout today"

    return {
        "date": run_date.isoformat(),
        "headline": headline,
        "degraded": degraded,
        "failed_sources": failed_sources,
        "blocked_boards": blocked_boards,
        # The date each blocked board was last read, for the email's note.
        "blocked_last_read": last_read,
        # For the email's note on an incomplete run (notify._health_section).
        "unread_boards": unread_boards,
        "boards_total": boards_total,
        "best_count": len(best),
        "okay_count": len(okay),
        # Run-health flags (search/run_health.py); the email reads the ones
        # marked `email`.
        "health": [flag.to_dict() for flag in health or []],
        "matches": [
            {
                "tier": f.tier,
                "title": f.scored.posting.title,
                "company": f.scored.posting.company,
                "url": f.scored.posting.url,
                # So the push notification / any other consumer can carry the
                # same caveat the markdown shows, instead of re-deriving it.
                "liveness": f.scored.posting.liveness,
                "location": f.scored.posting.location_text,
                "source": f.scored.posting.source,
                "skill_score": f.scored.skill_score,
                "interest_score": f.scored.interest_score,
                "writeup": f.writeup,
            }
            for f in best + okay
        ],
    }


def write_report(
    finals: list[FinalPosting],
    run_date: date,
    reports_dir: Path,
    *,
    degraded: bool = False,
    failed_sources: list[str] | None = None,
    practice: bool = False,
    run_at: datetime | None = None,
    floors: tuple[int, int] | None = None,
    blocked_boards: list[str] | None = None,
    unread_boards: list[str] | None = None,
    boards_total: int = 0,
    last_read: dict[str, str | None] | None = None,
    health: list[Flag] | None = None,
) -> tuple[Path, Path | None]:
    """Write the day's report and latest.json.

    A second run on the same day adds a section to the day's report instead of
    replacing it: the first run's matches are already marked seen, so they
    would not come back, and the report is the only place they are shown.

    A practice run writes reports/practice.md, replaced each time, and no
    latest.json (the daily email reads that), so its sample postings never
    stand in for a real day's matches. Returns the summary path as None then.
    `floors` (skill, interest) are the real ones, for a practice run's note on
    each sample a real search would have left out.
    """
    reports_dir.mkdir(parents=True, exist_ok=True)

    if practice:
        markdown_path = reports_dir / PRACTICE_REPORT
        markdown_path.write_text(
            render_markdown(
                finals, run_date, degraded=degraded, failed_sources=failed_sources, floors=floors,
            ),
            encoding="utf-8",
        )
        return markdown_path, None

    markdown_path = reports_dir / f"{run_date.isoformat()}.md"
    if markdown_path.exists():
        with markdown_path.open("a", encoding="utf-8") as handle:
            handle.write(
                render_later_run(
                    finals,
                    run_at or datetime.now(),
                    degraded=degraded,
                    failed_sources=failed_sources,
                    blocked_boards=blocked_boards,
                    unread_boards=unread_boards,
                    boards_total=boards_total,
                    last_read=last_read,
                    health=health,
                )
            )
    else:
        markdown_path.write_text(
            render_markdown(
                finals,
                run_date,
                degraded=degraded,
                failed_sources=failed_sources,
                blocked_boards=blocked_boards,
                unread_boards=unread_boards,
                boards_total=boards_total,
                last_read=last_read,
                health=health,
            ),
            encoding="utf-8",
        )

    summary_path = reports_dir / "latest.json"
    summary_path.write_text(
        json.dumps(
            render_summary(
                finals, run_date, degraded=degraded, failed_sources=failed_sources,
                blocked_boards=blocked_boards, unread_boards=unread_boards,
                boards_total=boards_total, last_read=last_read, health=health,
            ),
            indent=2,
        ),
        encoding="utf-8",
    )

    return markdown_path, summary_path
