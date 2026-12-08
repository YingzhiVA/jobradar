"""Orchestrates one full daily run: fetch -> dedup -> normalize -> hard
filters -> score -> rank -> write-up -> report.

Usage:
    python -m jobradar.search.main                  # real run against configured sources
    python -m jobradar.search.main --practice        # a practice run: three made-up sample postings
                                               # instead of live sources, but real LLM calls (a few
                                               # cents); changes nothing a real run relies on.
    python -m jobradar.search.main --no-web-search   # skip the web_search fallback/discovery source
    python -m jobradar.search.main --respect-schedule # no-op unless config/search.yaml says today is a run day

How much this surfaces, how good a match has to be and how often it runs are
user settings in config/search.yaml, read through jobradar.config — not
constants in this package.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import logging
import os
from datetime import date
from pathlib import Path

import anthropic
import yaml
from dotenv import load_dotenv

from .. import runlock
from ..boards import load_companies
from ..config import ConfigError, Sources, load_search_settings
from .corroborate import corroborate
from .dedup import SeenStore
from .filters import (
    STAGE_COMPANY,
    STAGE_LOCATION_PREFILTER,
    FilterResult,
    company_is_named,
    could_pass_location,
    filter_postings,
)
from ..markets import CH, Market, region_pattern
from ..matching import build_profile_block, load_profile, score_postings
from ..models import Constraints
from .normalize import fill_gaps, heuristic_normalize
from .observability import (
    CORPUS_DIR_VAR,
    RUNS_FILENAME,
    append_run_record,
    write_practice_record,
    build_run_record,
    dump_scoring_corpus,
    last_reads,
)
from .ranking import ids_to_leave_unmarked, near_floor_ids, select_with_settings
from ..schedule import decide as decide_run_day, last_run_date
from .report import write_report
from .run_health import WarningCounter, assess, counting_warnings, load_history
from .sources.base import (
    CORROBORATION_ABSENT,
    LIVENESS_UNVERIFIED,
    FetchResult,
    RawPosting,
)
from .sources.company_pages import CompanyPagesSource, KnownPostings
from .sources.eth import EthJobsSource
from .sources.web_search import WebSearchSource
from .writeup import write_rationales

# Timestamped so a slow run can be read off its log: on 2026-09-24 a run took
# nearly an hour and, without times, which board had stalled could only be
# inferred from request counts.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[3]  # project root, three levels above src/jobradar/search/


class AuthenticationConfigError(RuntimeError):
    """Raised when the Anthropic client can't authenticate at all."""


def _check_authentication(client: anthropic.Anthropic) -> None:
    """Fail fast and loud if the client can't authenticate, rather than
    letting every downstream LLM call (normalize/score/write-up) silently
    fail and log a per-posting warning — which would degrade into a
    misleadingly normal-looking "no matches today" report instead of
    surfacing the real problem. models.list() is a free metadata call, so
    this costs nothing.
    """
    try:
        client.models.list(limit=1)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
        raise AuthenticationConfigError(
            "Anthropic API authentication failed. Check ANTHROPIC_API_KEY in .env "
            "(or your `ant auth login` profile) against the key in the Claude Console."
        ) from exc
    except TypeError as exc:
        # The SDK raises a client-side TypeError (not an API error) when no
        # credential source resolves at all — e.g. nothing in .env and no
        # `ant auth login` profile active.
        raise AuthenticationConfigError(
            "No Anthropic credentials configured. Set ANTHROPIC_API_KEY in .env, "
            "or run `ant auth login`, then re-run."
        ) from exc


def _build_search_intent(identity: str) -> str:
    """A natural-language description of what the candidate wants, fed to the
    profile-driven web_search source. Built from the identity statement —
    deliberately NOT a keyword list, so discovery isn't pre-gated by job-title
    strings.
    """
    return identity.strip() or "(no profile information provided)"


def _build_location_desc(constraints: Constraints, market: Market = CH) -> str:
    """A human-readable statement of the location requirements for the
    web_search prompt. Mirrors filters._location_ok()'s OR semantics.
    """
    clauses: list[str] = []
    if constraints.allowed_cantons:
        clauses.append(
            f"in {market.country}, specifically the {market.regions_word} of "
            + ", ".join(constraints.allowed_cantons)
            + f" (including towns within those {market.regions_word})"
        )
    if constraints.allowed_cities:
        clauses.append("in " + ", ".join(constraints.allowed_cities))
    if constraints.allowed_countries:
        clauses.append("in " + ", ".join(constraints.allowed_countries))
    location = "; or ".join(clauses) if clauses else "any location"
    if constraints.remote_ok:
        location += "; fully-remote roles are also acceptable"
    elif constraints.remote_countries:
        # Not covered by the canton clause above: these roles have no town at
        # all, so a search steered only at cantons won't surface them.
        location += (
            "; fully-remote roles are also acceptable when the role is based in "
            + ", ".join(constraints.remote_countries)
        )
        # filters.remote_country_ok passes a remote role open across a region
        # that covers one of those countries; without saying so the scout
        # reads "Remote (Europe)" as "somewhere else" and leaves it out.
        if region_pattern(constraints.remote_countries):
            location += (
                ", or open to candidates anywhere in a wider region that includes "
                + ("it" if len(constraints.remote_countries) == 1 else "them")
                + " (e.g. remote in Europe or EMEA)"
            )
    return location


def _build_sources(
    companies: list[dict],
    constraints: Constraints,
    identity: str,
    client: anthropic.Anthropic,
    use_web_search: bool,
    sources_settings: Sources | None = None,
    known: KnownPostings | None = None,
    market: Market = CH,
) -> list:
    # Note: the Arbeitnow connector (sources/job_apis.py) is intentionally not
    # wired in — its feed is effectively German-only, so it contributes ~zero
    # postings to a Switzerland-focused search while still costing a normalize
    # pass each. Re-add it here if/when the search broadens to EU-remote roles.
    optional = sources_settings or Sources()
    sources: list = [CompanyPagesSource(companies, known=known, market=market)]
    # ETH's own job board, per job-type category — which categories are worth
    # scanning depends on the user's role, so it is a config switch.
    if optional.eth_jobs.enabled:
        sources.append(EthJobsSource(optional.eth_jobs.job_types, known=known))
    if use_web_search:
        sources.append(
            WebSearchSource(
                client,
                _build_search_intent(identity),
                _build_location_desc(constraints, market),
            )
        )
    return sources


def _fetch_all(sources: list) -> list[FetchResult]:
    """Fetch every source, returning one FetchResult each (postings + health).

    A source that raises is recorded as a degraded FetchResult rather than
    killing the run — so the run still produces a report, but one that knows it
    is incomplete (see run()'s `degraded` handling).
    """
    results: list[FetchResult] = []
    for source in sources:
        try:
            result = source.fetch()
        except Exception as exc:  # noqa: BLE001 - one bad source shouldn't kill the run
            logger.warning("%s: fetch failed: %s", source.name, exc)
            results.append(FetchResult(source.name, [], ok=False, detail=str(exc)))
            continue
        logger.info(
            "%s: fetched %d postings [%s]%s",
            result.name,
            len(result.postings),
            "ok" if result.ok else "DEGRADED",
            f" — {result.detail}" if result.detail else "",
        )
        results.append(result)
    return results


def board_outcome(fetch_results: list[FetchResult]) -> tuple[list[str], list[str], int]:
    """The boards a bot check refused, every board left unread, and how many
    boards were selected, from the sources' meta (company_pages sets it).

    Blocked boards are too few, as a rule, to degrade the run, but the report
    and email name them, since a retry within the run won't reach them (a
    later run often does). When too many boards go unread the run is
    degraded, and the report says so in boards rather than as a failed source.
    """
    blocked = [name for r in fetch_results for name in (r.meta or {}).get("bot_challenged", [])]
    unread = [name for r in fetch_results for name in (r.meta or {}).get("skipped", [])]
    total = sum(len((r.meta or {}).get("company_counts", {})) for r in fetch_results)
    return blocked, unread, total


def told_as_blocked(fetch_results: list[FetchResult]) -> set[str]:
    """The boards a bot check blocked and the hosts that blocked them: the
    report and email tell of these on their own, so run health keeps their
    warnings out of the email (run_health.assess's `reported`)."""
    return {
        subject
        for r in fetch_results
        for key in ("bot_challenged", "bot_challenged_hosts")
        for subject in (r.meta or {}).get(key, [])
    }


def _drop_uncorroborated(postings: list[RawPosting]) -> tuple[list[RawPosting], list[RawPosting]]:
    """Split postings into (kept, dropped), dropping only those where BOTH weak
    staleness signals agree: the liveness check couldn't confirm the link, and
    the employer's own listing this run has no such role.

    Neither signal is worth acting on alone — a 403 is routine bot protection, and
    an ATS listing can be partial or paginated short — so each on its own only
    annotates the posting (the report flags an unverified link; the run log records
    an absent one). Together they are the 2026-08-17 Swiss Re failure exactly: a
    host refusing to answer about a role its own careers site doesn't have. Drop
    those before they cost a normalize/score/write-up pass, let alone the reader's
    time.
    """
    kept: list[RawPosting] = []
    dropped: list[RawPosting] = []
    for p in postings:
        if p.liveness == LIVENESS_UNVERIFIED and p.corroboration == CORROBORATION_ABSENT:
            dropped.append(p)
            logger.info(
                "Dropping uncorroborated posting: %s — %s (%s) — link unverified "
                "and absent from the employer's own listing",
                p.company,
                p.title,
                p.url,
            )
        else:
            kept.append(p)
    return kept, dropped


def _fixture_postings() -> list[RawPosting]:
    """A small, fixed set of fake postings for --practice: one that should
    clear the hard filters and reach scoring, one that should be dropped on
    location, and one remote one to exercise that path too.
    """
    return [
        RawPosting(
            source="fixture",
            url="https://example.com/jobs/1",
            title="Senior Product Manager",
            company="Fixture Co",
            description=(
                "We're looking for a Senior Product Manager to own our core platform "
                "roadmap. 100% full-time. Hybrid: 2 days a week in our Zurich office. "
                "5+ years of PM experience required."
            ),
            location="Zurich, Switzerland",
        ),
        RawPosting(
            source="fixture",
            url="https://example.com/jobs/2",
            title="Warehouse Associate",
            company="Fixture Logistics",
            description="Full-time warehouse role, 5 days on-site. No remote option.",
            location="Lagos, Nigeria",
        ),
        RawPosting(
            source="fixture",
            url="https://example.com/jobs/3",
            title="Product Manager, Growth",
            company="Fixture Remote Inc",
            description=(
                "Fully remote product manager role focused on growth experimentation. "
                "80-100%. No office requirement."
            ),
            location="Remote",
        ),
    ]


def run(
    *, practice: bool = False, use_web_search: bool = True, respect_schedule: bool = False
) -> None:
    # One real search at a time: two would both rewrite the seen store and the
    # run record (runlock.py). A practice run writes neither, so it needs none.
    lock = contextlib.nullcontext() if practice else runlock.held(ROOT, runlock.SEARCH, "a search")
    # Every warning the run logs is counted, for the run-health record and
    # the flags compared against earlier runs (search/run_health.py).
    with lock, counting_warnings() as warnings:
        _run(
            practice=practice, use_web_search=use_web_search,
            respect_schedule=respect_schedule, warnings=warnings,
        )


def _run(
    *, practice: bool, use_web_search: bool, respect_schedule: bool, warnings: WarningCounter
) -> None:
    load_dotenv(ROOT / ".env")

    # The user-steerable dials (how many matches, what score floors, how often)
    # — read before anything is spent, so a typo'd value fails on the spot
    # rather than after a full fetch+score pass. See jobradar.config.
    settings = load_search_settings(ROOT)
    thresholds, output, market = settings.thresholds, settings.output, settings.market
    logger.info(
        "Settings: market %s, skill floor %d, interest floor %d, best bar %d, "
        "cap %d best + %d okay, eth_jobs %s, web_search %s",
        market.code,
        thresholds.min_skill,
        thresholds.min_interest,
        thresholds.best_threshold,
        output.max_best,
        output.max_okay,
        "on" if settings.sources.eth_jobs.enabled else "off",
        "on" if use_web_search and settings.sources.web_search.enabled else "off",
    )

    # Only when asked: an invocation someone typed is a deliberate act and
    # always runs. The scheduled job (python -m jobradar.schedule run) asks
    # jobradar.schedule before calling this instead, so that a skipped day also
    # skips the steps after the search rather than just this one.
    if respect_schedule:
        # Uses the settings already loaded above rather than re-reading them, so
        # the cadence decision and the run can't be made against two different
        # versions of the file.
        decision = decide_run_day(
            date.today(), last_run_date(ROOT / "reports"), settings.schedule
        )
        if not decision.run:
            logger.info("Not a scheduled run day — %s. Exiting.", decision.reason)
            return
        logger.info("Scheduled run day — %s.", decision.reason)

    client = anthropic.Anthropic()
    _check_authentication(client)

    # companies.yaml names the boards; config/boards/ says where each one is. An
    # entry that can't be resolved costs only itself, as a warning here.
    selection = load_companies(ROOT, market)
    for note in selection.notes:
        logger.warning("companies.yaml: %s", note.message)
    constraints_config = yaml.safe_load((ROOT / "config" / "constraints.yaml").read_text(encoding="utf-8")) or {}
    constraints = Constraints.from_dict(constraints_config)

    cvs, identity, stories = load_profile(ROOT / "profile")
    profile_block = build_profile_block(cvs, identity, stories)

    if practice:
        fetch_results = [FetchResult("fixture", _fixture_postings())]
    else:
        # Read before fetching, not after: the per-posting board connectors skip
        # the detail request for a posting already settled here, which is most
        # of what they list on any given day.
        known = KnownPostings(SeenStore(ROOT / "data" / "seen_postings.json").settled_urls())
        sources = _build_sources(
            selection.boards, constraints, identity, client,
            use_web_search and settings.sources.web_search.enabled,
            sources_settings=settings.sources,
            known=known,
            market=market,
        )
        fetch_results = _fetch_all(sources)

    # Check leads from the open web against the employer listings this same run
    # fetched, before anything is spent on them. This stamps `corroboration`; the
    # drop below is what acts on it.
    corroboration_counts = corroborate(fetch_results)

    raw_postings = [p for r in fetch_results for p in r.postings]
    raw_postings, uncorroborated = _drop_uncorroborated(raw_postings)
    if uncorroborated:
        logger.info(
            "%d posting(s) dropped as uncorroborated (unverified link + absent from "
            "the employer's own listing)",
            len(uncorroborated),
        )
    # A run is "degraded" if any source failed to do its job (raised, timed out,
    # or produced unusable output). This is what lets the report tell a genuine
    # "nothing matched today" apart from "discovery silently broke".
    failed_sources = [r.name for r in fetch_results if not r.ok]
    degraded = bool(failed_sources)
    blocked_boards, unread_boards, boards_total = board_outcome(fetch_results)
    if degraded:
        logger.warning("Run is degraded — failed/unreliable sources: %s", ", ".join(failed_sources))
    logger.info(
        "Fetched %d raw postings total, %d carried forward",
        len(raw_postings) + len(uncorroborated),
        len(raw_postings),
    )

    # Heuristic-normalize everything first (cheap, no LLM) so we can dedup
    # before paying for the LLM gap-fill — otherwise every already-seen
    # posting fires a normalize LLM call only to be dropped on the next line.
    postings = [heuristic_normalize(raw, market) for raw in raw_postings]

    with SeenStore(ROOT / "data" / "seen_postings.json") as seen_store:
        # A practice run neither reads nor updates what real runs have seen:
        # its made-up postings are new every time, so it can be repeated, and
        # nothing about them reaches a real run.
        unseen = postings if practice else seen_store.filter_unseen(postings)
        logger.info("%d/%d postings are new", len(unseen), len(postings))

        # Drop postings with no identifiable employer (e.g. web_search's
        # "Undisclosed"/"Stealth") — not actionable, and not worth an LLM pass.
        named = [p for p in unseen if company_is_named(p)]
        if len(named) < len(unseen):
            logger.info("%d/%d new postings dropped (undisclosed company)", len(unseen) - len(named), len(unseen))
        # Every new posting dropped before scoring, with its reason, for the
        # run record — the funnel counts alone can't say which posting went where.
        filtered_out = [
            FilterResult(p, False, ["company"], stage=STAGE_COMPANY)
            for p in unseen
            if not company_is_named(p)
        ]

        # Cheap location pre-filter: skip the LLM gap-fill for postings that
        # can't pass the location filter even after canton resolution (e.g. a
        # board's many foreign roles). Avoids an LLM call per clearly-foreign
        # posting that would just be dropped anyway.
        candidates = []
        for p in named:
            if could_pass_location(p, constraints, market):
                candidates.append(p)
            else:
                filtered_out.append(
                    FilterResult(p, False, ["location"], stage=STAGE_LOCATION_PREFILTER)
                )
        logger.info("%d/%d new postings could be in range (worth LLM gap-fill)", len(candidates), len(unseen))

        # Now pay for the LLM gap-fill, but only on those candidates.
        candidates = [
            fill_gaps(p, client, constraints=constraints, market=market) for p in candidates
        ]

        kept, filter_results = filter_postings(candidates, constraints)
        logger.info("%d/%d new postings pass hard constraints", len(kept), len(unseen))
        # Logged one by one: these got past the location prefilter, so each is
        # plausibly in range and a wrong drop here costs a real match.
        for result in filter_results:
            if result.passed:
                continue
            filtered_out.append(result)
            p = result.posting
            logger.info(
                "Hard constraints dropped %s — %s (%s): %s %s%s",
                p.company,
                p.title,
                p.url,
                ", ".join(result.failed_checks),
                result.failed_values(),
                f" — LLM-filled: {', '.join(p.llm_filled)}" if p.llm_filled else "",
            )

        scored = score_postings(kept, profile_block, client) if kept else []
        # A practice run shows every sample it scores, whatever your floors:
        # it is there to show the scores and the write-up, the samples are
        # made up and nothing is marked seen, so a floor protects nothing.
        # The report says which ones a real search would have left out.
        ranked = select_with_settings(
            scored,
            dataclasses.replace(thresholds, min_skill=0, min_interest=0) if practice else thresholds,
            output,
        )
        finals = write_rationales(ranked, profile_block, client) if ranked else []

        tier_by_id = {f.scored.posting.id: f.tier for f in finals}
        surfaced_ids = set(tier_by_id)

        # Taken before the report is written, so the report, the email and
        # the run record agree; the few warnings that can come after (marking
        # postings seen) are not counted. A practice run's made-up postings
        # say nothing about the real pipeline, so it flags nothing and
        # records no warnings.
        health_warnings = [] if practice else warnings.snapshot()
        health_flags = (
            [] if practice
            else assess(
                health_warnings,
                load_history(ROOT / "reports" / RUNS_FILENAME),
                reported=told_as_blocked(fetch_results),
            )
        )
        # Read before this run's record is added: this run didn't read them.
        last_read = (
            None if practice else last_reads(ROOT / "reports" / RUNS_FILENAME, blocked_boards)
        )
        for flag in health_flags:
            logger.info("Run health: %s — %s (%s)", flag.kind, flag.template, flag.logger)

        run_date = date.today()
        markdown_path, summary_path = write_report(
            finals,
            run_date,
            ROOT / "reports",
            degraded=degraded,
            failed_sources=failed_sources,
            blocked_boards=blocked_boards,
            unread_boards=unread_boards,
            boards_total=boards_total,
            last_read=last_read,
            practice=practice,
            floors=(thresholds.min_skill, thresholds.min_interest) if practice else None,
            health=health_flags,
        )

        # Postings to score again on a later run rather than write off: the
        # ones that cleared the floor but lost the daily quota, and the ones the
        # scorer never returned a verdict on. See ranking.ids_to_leave_unmarked.
        leave_unmarked = ids_to_leave_unmarked(
            {p.id for p in kept},
            scored,
            surfaced_ids,
            thresholds.min_skill,
            thresholds.min_interest,
        )
        # Postings that missed the floor narrowly get a second and third draw on
        # later runs before being written off; see ranking.near_floor_ids.
        near_floor = near_floor_ids(scored, thresholds.min_skill, thresholds.min_interest)
        to_mark_seen = [p for p in unseen if p.id not in leave_unmarked]
        if not practice:
            seen_store.mark_seen(to_mark_seen, tier_by_id, retryable_ids=near_floor)
        if near_floor and not practice:
            logger.info(
                "%d posting(s) scored just under the floor and will be scored again",
                len(near_floor),
            )

        # Opt-in, for offline work on the scorer only; see
        # observability.dump_scoring_corpus.
        corpus_dir = os.environ.get(CORPUS_DIR_VAR)
        if corpus_dir and scored:
            corpus_path = dump_scoring_corpus(scored, Path(corpus_dir), run_date)
            logger.info("Wrote %d scored postings to %s", len(scored), corpus_path)

        # Per-run observability artifact (operator-facing, not the deliverable):
        # web_search queries, source health/funnels, stage counts, and the true
        # outcome of every scored posting. See search/observability.py.
        funnel = {
            "raw": len(raw_postings) + len(uncorroborated),
            "uncorroborated_dropped": len(uncorroborated),
            "new": len(unseen),
            "named": len(named),
            "location_candidates": len(candidates),
            "passed_hard_filters": len(kept),
            "scored": len(scored),
            "surfaced": len(finals),
        }
        run_record = build_run_record(
            run_date,
            fetch_results,
            funnel,
            scored,
            tier_by_id,
            degraded=degraded,
            failed_sources=failed_sources,
            corroboration=corroboration_counts,
            uncorroborated=uncorroborated,
            filtered_out=filtered_out,
            min_skill=thresholds.min_skill,
            min_interest=thresholds.min_interest,
            health_warnings=health_warnings,
        )
        if practice:
            runs_path = write_practice_record(run_record, ROOT / "reports")
        else:
            runs_path = append_run_record(run_record, ROOT / "reports")

    logger.info("Selected %d match(es): %s", len(finals), [f.tier for f in finals])
    logger.info("Report: %s", markdown_path)
    if summary_path:
        logger.info("Summary: %s", summary_path)
    logger.info("Run log: %s", runs_path)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--practice",
        action="store_true",
        help=(
            "A practice run: three made-up sample postings instead of the live sources. "
            "Makes real Claude calls (a few cents) and changes nothing a real run relies on."
        ),
    )
    # Its name until 1.43. Not a dry run in the usual sense (it makes real
    # calls and writes a report), so it is no longer shown, but kept working
    # for commands typed from memory or written down.
    parser.add_argument("--dry-run", dest="practice", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--no-web-search",
        action="store_true",
        help="Skip the profile-driven web_search discovery source (faster, no Sonnet call).",
    )
    parser.add_argument(
        "--respect-schedule",
        action="store_true",
        help=(
            "Exit without running if config/search.yaml's schedule says today isn't a "
            "run day (for a local cron that fires daily). Off by default, so a run you "
            "typed always runs."
        ),
    )
    args = parser.parse_args(argv)
    try:
        run(
            practice=args.practice,
            use_web_search=not args.no_web_search,
            respect_schedule=args.respect_schedule,
        )
    except AuthenticationConfigError as exc:
        logger.error(str(exc))
        raise SystemExit(1) from exc
    except ConfigError as exc:
        logger.error("%s", exc)
        raise SystemExit(1) from exc
    except runlock.Busy as exc:
        logger.error("%s Search again when it has finished.", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
