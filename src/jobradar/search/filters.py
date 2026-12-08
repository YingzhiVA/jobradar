"""Deterministic hard-constraint filtering. No LLM calls here — every check
is a plain comparison against config/constraints.yaml, and a posting either
passes all of them or it's dropped before it ever reaches the (paid) scoring
stage.

Fields with unknown/missing values are treated permissively (the check is
skipped) rather than causing a drop, except for location: location is the
one constraint where "we genuinely can't tell" is treated the same as "no
match", since shipping a posting in the wrong country/city is the kind of
mistake this tool exists to prevent.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..markets import CH, COUNTRY_ALIASES, Market, region_pattern
from ..models import Constraints, Posting

# Where in the pipeline a posting fell out, before it could be scored. The first
# two are cheap gates main.py applies ahead of the LLM gap-fill; the last is
# evaluate() on the gap-filled posting.
STAGE_COMPANY = "company_named"
STAGE_LOCATION_PREFILTER = "location_prefilter"
STAGE_HARD_FILTERS = "hard_filters"

# The Posting fields each check reads, so a drop can be recorded with the
# values that caused it rather than just the check's name.
CHECK_FIELDS = {
    "company": ("company",),
    "location": ("location_text", "canton", "remote"),
    "employment_pct": ("employment_pct_min", "employment_pct_max"),
    "office_days": ("office_days_per_week",),
}


@dataclass
class FilterResult:
    posting: Posting
    passed: bool
    failed_checks: list[str]
    stage: str = STAGE_HARD_FILTERS

    def failed_values(self) -> dict:
        """The posting's values for the fields its failed checks read."""
        return {
            name: getattr(self.posting, name)
            for check in self.failed_checks
            for name in CHECK_FIELDS[check]
        }


def _canton_key(name: str) -> str:
    # Drop spaces/periods so "St.Gallen" (as a user might type it in
    # constraints.yaml) and "St. Gallen" (normalize.py's canonical name)
    # compare equal.
    return re.sub(r"[.\s]", "", name.lower())


def _canton_ok(posting: Posting, constraints: Constraints) -> bool:
    if not constraints.allowed_cantons or not posting.canton:
        return False
    posting_canton = _canton_key(posting.canton)
    # Substring-containment rather than exact equality, to tolerate naming
    # variants like "Basel" (constraint) vs "Basel-Stadt" (resolved canton).
    return any(
        _canton_key(c) in posting_canton or posting_canton in _canton_key(c)
        for c in constraints.allowed_cantons
    )


# Words a location line uses to describe HOW the work is done rather than WHERE.
# Anything left over once these and the country names are stripped is a place.
_WORK_MODE_WORDS = re.compile(
    r"\b(?:fully|full|partially|partly|remote|hybrid|anywhere|flexible|"
    r"home|office|homeoffice|work|from|wfh|telework|teletravail|télétravail|"
    r"based|in|within|or|and|only|country|countrywide|nationwide)\b",
    re.IGNORECASE,
)


def _country_variants(constraints: Constraints) -> list[str]:
    """Every spelling of every remote country, lower case. COUNTRY_ALIASES: a
    board writing "Schweiz" still matches "Switzerland"; a country no market
    knows is matched by its configured name alone."""
    return [
        variant
        for country in constraints.remote_countries
        for variant in COUNTRY_ALIASES.get(country.strip().lower(), (country.strip().lower(),))
    ]


def names_a_place(location_text: str | None, constraints: Constraints) -> bool:
    """Whether a location line names something finer than a remote country.

    "Switzerland", "Schweiz, Remote" and "Remote - Switzerland" name no place:
    there is no office, so a commute radius means nothing and remote_countries
    is the right test. "Chiasso, TI, Switzerland" names a place, so the canton
    is resolvable and the canton list has to decide, remote or not. A region
    that covers one of the countries ("Europe", "Remote - EMEA") names no place
    either; see markets.REMOTE_REGIONS.

    A line lists several locations as ";"-separated segments; it counts as
    country-level if ANY segment is, since the posting then genuinely offers the
    role remotely in that country ("Switzerland, Remote; UK, Remote").
    """
    if not location_text or not constraints.remote_countries:
        return bool(location_text)
    variants = _country_variants(constraints)
    region = region_pattern(constraints.remote_countries)
    for segment in location_text.lower().split(";"):
        in_country = any(variant in segment for variant in variants)
        in_region = bool(region and region.search(segment))
        if not (in_country or in_region):
            continue
        rest = segment
        for variant in variants:
            rest = rest.replace(variant, " ")
        if region:
            rest = region.sub(" ", rest)
        rest = _WORK_MODE_WORDS.sub(" ", rest)
        if not re.sub(r"[\W\d_]+", "", rest):
            return False
    return True


def remote_country_ok(posting: Posting, constraints: Constraints) -> bool:
    """Whether this is a remote posting scoped to one of constraints.
    remote_countries.

    The point is boards that give a remote role a country-level location and
    nothing finer — Jobgether's Lever board lists 176 Swiss roles as plainly
    "Switzerland", with no town anywhere in the text — so canton resolution has
    nothing to work with and _canton_ok can never pass them. A commute radius
    is meaningless for a role with no office to commute to anyway; what matters
    is that the employer wants someone based in the country.

    Read off the location line only, never the description: same rule as canton
    resolution, and for the same reason — descriptions name other countries in
    passing (head offices, customer regions), and a remote US role whose blurb
    mentions a Swiss parent must not pass on that alone.
    """
    if not constraints.remote_countries or posting.remote is not True:
        return False
    # A resolved canton means the location named a real place, so the commute
    # scoping in allowed_cantons applies, remote or not. Without this a posting
    # flagged remote — "work partially or fully remote according to local laws"
    # is enough — passed from any canton at all, because the country name
    # appears in "Chiasso, TI, Switzerland" too. constraints.yaml has always
    # promised the opposite; this is what makes the promise true.
    if posting.canton:
        return False
    location = (posting.location_text or "").lower()
    if not location.strip():
        return False  # can't place it — treated as no match, like every other location check
    if any(variant in location for variant in _country_variants(constraints)):
        return True
    # A remote role open across a region that covers one of the countries:
    # "Europe" admits someone based in Switzerland (markets.REMOTE_REGIONS).
    return names_region(location, constraints)


def names_region(location_text: str | None, constraints: Constraints) -> bool:
    """Whether the location line names a region (markets.REMOTE_REGIONS) that
    covers one of constraints.remote_countries."""
    region = region_pattern(constraints.remote_countries)
    return bool(region and location_text and region.search(location_text.lower()))


def _location_ok(posting: Posting, constraints: Constraints) -> bool:
    if constraints.remote_ok and posting.remote is True:
        return True
    if remote_country_ok(posting, constraints):
        return True
    if _canton_ok(posting, constraints):
        return True
    haystack = f"{posting.location_text or ''} {posting.description}".lower()
    if any(city.lower() in haystack for city in constraints.allowed_cities):
        return True
    if any(country.lower() in haystack for country in constraints.allowed_countries):
        return True
    return False


def could_pass_location(
    posting: Posting, constraints: Constraints, market: Market = CH
) -> bool:
    """Cheap pre-LLM gate: would it be worth spending a canton-resolution LLM
    call on this (heuristic-only) posting, because it could plausibly pass the
    location filter? Lets the pipeline skip the LLM gap-fill for clearly-foreign
    postings (e.g. a Databricks role in San Francisco) that would be dropped on
    location regardless. Conservative — returns True whenever in doubt.

    The LLM adds two location-relevant things. It settles the remote flag, which
    rescues a line naming a region that covers a remote country ("Europe") but
    not saying whether the role is remote. And it resolves cantons, which can
    only rescue a posting if (a) cantons are configured and (b) it might
    actually be in the market's country: its location or description names the
    country in any of its spellings, even though its town isn't one
    market.region_by_city knows.
    """
    if _location_ok(posting, constraints):
        return True
    # A line like "Europe" with the remote flag still unknown: the gap-fill can
    # settle remote from the description, and remote_country_ok then passes it.
    if names_region(posting.location_text, constraints):
        return True
    if not constraints.allowed_cantons:
        return False  # no canton list → LLM canton resolution can't help
    if not (posting.location_text or "").strip():
        return True  # location unknown — don't silently drop before the LLM sees it
    return market.mentions_country(f"{posting.location_text} {posting.description}")


# A posting whose employer we can't identify is not actionable — you can't
# research it, tailor an application, or judge culture fit — so drop it before
# it costs an LLM gap-fill/scoring pass. web_search sometimes returns these
# (e.g. "Undisclosed", "Unknown Banking/Financial Services", "Stealth startup").
_UNDISCLOSED_SUBSTRINGS = ("undisclosed", "unknown", "confidential", "not disclosed", "stealth")
_UNDISCLOSED_EXACT = {"n/a", "na", "tbd", "none", "-", "?"}


def company_is_named(posting: Posting) -> bool:
    """False when the posting's employer is missing or explicitly undisclosed."""
    name = (posting.company or "").strip().lower()
    if not name or name in _UNDISCLOSED_EXACT:
        return False
    return not any(s in name for s in _UNDISCLOSED_SUBSTRINGS)


def _employment_pct_ok(posting: Posting, constraints: Constraints) -> bool:
    if posting.employment_pct_min is None or posting.employment_pct_max is None:
        return True  # unknown — don't drop on missing data
    # Range overlap test: the posting's [min, max] and the constraint's
    # [min, max] must intersect.
    return (
        posting.employment_pct_max >= constraints.min_percentage
        and posting.employment_pct_min <= constraints.max_percentage
    )


def _office_days_ok(posting: Posting, constraints: Constraints) -> bool:
    if constraints.max_office_days_per_week is None or posting.office_days_per_week is None:
        return True
    return posting.office_days_per_week <= constraints.max_office_days_per_week


def evaluate(posting: Posting, constraints: Constraints) -> FilterResult:
    failed = []
    if not _location_ok(posting, constraints):
        failed.append("location")
    if not _employment_pct_ok(posting, constraints):
        failed.append("employment_pct")
    if not _office_days_ok(posting, constraints):
        failed.append("office_days")
    return FilterResult(posting=posting, passed=not failed, failed_checks=failed)


def filter_postings(
    postings: list[Posting], constraints: Constraints
) -> tuple[list[Posting], list[FilterResult]]:
    """Returns (postings that passed every check, every result for logging)."""
    results = [evaluate(p, constraints) for p in postings]
    kept = [r.posting for r in results if r.passed]
    return kept, results
