"""Fetch postings directly from company career pages via their ATS's public
job-board JSON API. These endpoints are meant to be consumed programmatically
(they back the "jobs" widget on the company's own careers site), so this is
not scraping in any ToS-sensitive sense.

Each ATS has a slightly different response shape; `_fetch_*` functions below
normalize the fields we care about and stash everything else in `raw` so
later pipeline stages can dig deeper if needed. Field names are based on each
platform's public documentation as of this writing — if a company's board
returns something unexpected, fetch() skips that one company (logging a
warning) rather than failing the whole run.
"""

from __future__ import annotations

import html
import io
import json
import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from datetime import datetime, timezone
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from ...markets import CH, Market
from .backoff import is_bot_challenge, polite_client
from .base import FetchResult, RawPosting, parse_workplace_type, strip_html

logger = logging.getLogger(__name__)

_TIMEOUT = 15.0


# --- postings already settled: skip their detail request -------------------

# Marks a posting built from its listing row alone, with no description. See
# KnownPostings.
LISTING_ONLY = "listing_only"


class KnownPostings:
    """The seen store's settled URLs, indexed so a connector can recognise a
    posting before paying for its detail page.

    Eleven connectors make one HTTP request per posting for its description, and
    until this they made it for every posting a board listed, every run —
    although nearly all of them were already in data/seen_postings.json and
    were dropped by filter_unseen straight after. On 2026-09-24 that was most of
    ~1,000 board requests, and a slow day at one careers site turned it into a
    run of nearly an hour. A posting found here comes back from its listing row
    instead (LISTING_ONLY, empty description), which is all that is left to do
    with it: it still counts toward the board's raw total, and it still carries
    its real title, because corroboration matches web-search leads by title.

    Lookups always return the URL exactly as stored, never one rebuilt from the
    listing. A posting's identity is a hash of its URL (models.posting_id), so a
    reconstruction that differed by one character would turn a seen posting
    into a "new" one and send it through the model again.
    """

    def __init__(self, urls: Iterable[str] = ()):
        self.urls = frozenset(urls)
        # (host, last path segment) -> URL, for boards whose public URL only
        # arrives with the detail response but ends in something the listing
        # already has: Workday's externalPath, BambooHR's opening id.
        self._by_segment: dict[tuple[str, str], str] = {}
        # (host, leading numeric id of the last segment) -> URL, for
        # SmartRecruiters, whose posting URL is "<id>-<title slug>".
        self._by_leading_id: dict[tuple[str, str], str] = {}
        for url in self.urls:
            parts = urlsplit(url)
            host = parts.netloc.lower()
            segment = unquote(parts.path.rstrip("/").rsplit("/", 1)[-1])
            self._by_segment.setdefault((host, segment), url)
            leading = re.match(r"\d+", segment)
            if leading:
                self._by_leading_id.setdefault((host, leading.group(0)), url)

    def __len__(self) -> int:
        return len(self.urls)

    def exact(self, url: str) -> str | None:
        return url if url in self.urls else None

    def by_segment(self, host: str, segment: str) -> str | None:
        return self._by_segment.get((host.lower(), unquote(segment)))

    def by_leading_id(self, host: str, posting_id: str) -> str | None:
        return self._by_leading_id.get((host.lower(), str(posting_id)))


_NOTHING_KNOWN = KnownPostings()


class _EverythingKnown(KnownPostings):
    """Every posting counts as settled, so the per-posting connectors stop at
    their listing and make no detail request: what board_health needs to count
    a board's postings cheaply. The URLs the indexed lookups hand back are
    made up, which is fine for counting and never reaches the seen store."""

    def exact(self, url: str) -> str | None:
        return url

    def by_segment(self, host: str, segment: str) -> str | None:
        return f"https://{host}/{segment}"

    def by_leading_id(self, host: str, posting_id: str) -> str | None:
        return f"https://{host}/{posting_id}"


# Pass as `known` to fetch a board's listing rows only (see _EverythingKnown).
LISTING_ROWS_ONLY = _EverythingKnown()


def _listing_only(
    source: str, url: str, title: str, company: str, location: str | None = None
) -> RawPosting:
    """A settled posting, built from its listing row — no detail request."""
    return RawPosting(
        source=source,
        url=url,
        title=title,
        company=company,
        description="",
        location=location,
        raw={LISTING_ONLY: True},
    )


def _title_from_url(url: str) -> str:
    """A readable title from a URL slug, for a board (Avature) whose title is
    otherwise only on the detail page: ".../JobDetail/Senior-Manager-Tax/23429"
    gives "Senior Manager Tax". Good enough for corroboration's token overlap.
    """
    segments = [unquote(s) for s in urlsplit(url).path.split("/") if s]
    words = [s for s in segments if not s.isdigit() and "-" in s]
    return words[-1].replace("-", " ") if words else ""

# Share of configured companies that has to fail before the whole source is
# called degraded (which marks the run incomplete in the report and email).
# Set below the level where a result stops being a trustworthy picture of the
# market, but above ordinary board flakiness.
_DEGRADED_SKIP_FRACTION = 0.25


def _fetch_greenhouse(company_name: str, slug: str, client: httpx.Client) -> list[RawPosting]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    resp = client.get(url)
    resp.raise_for_status()
    data = resp.json()
    postings = []
    for job in data.get("jobs", []):
        postings.append(
            RawPosting(
                source="greenhouse",
                url=job.get("absolute_url", ""),
                title=job.get("title", ""),
                company=company_name,
                description=strip_html(job.get("content", "")),
                location=(job.get("location") or {}).get("name"),
                raw=job,
            )
        )
    return postings


def _lever_description(job: dict) -> str:
    """The whole posting text. Lever splits it in three: `description` (often
    just the company introduction), `lists` (the sections an employer adds,
    usually the responsibilities and the requirements, each a heading and an
    HTML list) and `additional` (closing text). Until 2026-11 only the first was
    read, so every Lever posting was scored without its requirements, and on
    boards whose description is all introduction (ANYbotics, Wingtra, Gravis
    Robotics) the scorer found nothing to check and dropped the posting."""
    parts = [job.get("descriptionPlain") or strip_html(job.get("description") or "")]
    for section in job.get("lists") or []:
        body = strip_html(section.get("content") or "")
        if body:
            heading = strip_html(section.get("text") or "")
            parts.append(f"{heading}\n{body}" if heading else body)
    parts.append(job.get("additionalPlain") or strip_html(job.get("additional") or ""))
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def _fetch_lever(company_name: str, slug: str, client: httpx.Client) -> list[RawPosting]:
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    resp = client.get(url)
    resp.raise_for_status()
    data = resp.json()
    postings = []
    for job in data:
        description = _lever_description(job)
        postings.append(
            RawPosting(
                source="lever",
                url=job.get("hostedUrl", ""),
                title=job.get("text", ""),
                company=company_name,
                description=description,
                location=(job.get("categories") or {}).get("location"),
                remote=parse_workplace_type(job.get("workplaceType")),
                raw=job,
            )
        )
    return postings


def _ashby_location(job: dict) -> str | None:
    """Every location a posting is open in, ";"-joined, as for Workday: the
    primary and its secondaryLocations. A remote-first employer (Overstory)
    gives "United States" as the primary and lists Switzerland among a dozen
    secondaries; the primary alone would fail remote_countries."""
    names = [_ashby_primary_location(job), *((loc or {}).get("location") for loc in job.get("secondaryLocations") or [])]
    return "; ".join(dict.fromkeys(n.strip() for n in names if isinstance(n, str) and n.strip())) or None


def _ashby_primary_location(job: dict) -> str | None:
    """The posting's primary location, with the office's town added when the
    location names only the country. Legora lists all 35 of its London roles
    as "United Kingdom" while the posting's address says London; without the
    town the region can't be told (England or Scotland, Zurich or Geneva).

    Remote postings keep the bare country: for them it means "anywhere in this
    country", and a town would make names_a_place treat the role as tied to an
    office (ElevenLabs gives remote Swedish roles a Stockholm address)."""
    location = job.get("location")
    if not isinstance(location, str) or _ashby_remote(job) is True:
        return location
    postal = (job.get("address") or {}).get("postalAddress") or {}
    country = postal.get("addressCountry")
    town = postal.get("addressLocality")
    if not (isinstance(country, str) and isinstance(town, str) and town.strip()):
        return location
    if location.strip().lower() != country.strip().lower() or town.strip().lower() == country.strip().lower():
        return location
    return f"{town.strip()}, {location.strip()}"


def _fetch_ashby(company_name: str, slug: str, client: httpx.Client) -> list[RawPosting]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    resp = client.get(url)
    resp.raise_for_status()
    data = resp.json()
    postings = []
    for job in data.get("jobs", []):
        description = job.get("descriptionPlain") or strip_html(job.get("descriptionHtml", ""))
        postings.append(
            RawPosting(
                source="ashby",
                url=job.get("jobUrl") or job.get("applyUrl", ""),
                title=job.get("title", ""),
                company=company_name,
                description=description,
                location=_ashby_location(job),
                remote=_ashby_remote(job),
                raw=job,
            )
        )
    return postings


def _ashby_remote(job: dict) -> bool | None:
    """Whether an Ashby posting is remote. workplaceType decides when it is
    set: Ashby also sets isRemote on Hybrid postings (all 353 of them across
    Mistral, Wayve, ElevenLabs and others on 2026-12-03), so isRemote alone
    passed every hybrid office role through remote_ok. isRemote is the
    fallback for postings with no workplaceType."""
    from_type = parse_workplace_type(job.get("workplaceType"))
    if from_type is not None:
        return from_type
    return job["isRemote"] if isinstance(job.get("isRemote"), bool) else None


def _fetch_smartrecruiters(
    company_name: str, slug: str, client: httpx.Client, known: KnownPostings = _NOTHING_KNOWN
) -> list[RawPosting]:
    # The list endpoint is paginated (limit <= 100) and carries only metadata;
    # the per-posting detail endpoint carries the description (jobAd.sections)
    # and the clean postingUrl. So this is N+1 calls per company — fine for the
    # small boards we target; revisit if we add a company with a huge board.
    base = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
    postings: list[RawPosting] = []
    offset = 0
    while True:
        resp = client.get(base, params={"limit": 100, "offset": offset})
        resp.raise_for_status()
        data = resp.json()
        content = data.get("content", [])
        for item in content:
            posting_id = item.get("id")
            if not posting_id:
                continue
            # The posting URL is "<id>-<title slug>" under a company segment
            # whose capitalisation need not match the API slug, so the stored
            # URL is found by host and id, never rebuilt.
            stored = known.by_leading_id("jobs.smartrecruiters.com", posting_id)
            if stored:
                postings.append(_listing_only(
                    "smartrecruiters", stored, item.get("name", ""), company_name,
                    (item.get("location") or {}).get("fullLocation"),
                ))
                continue
            detail = client.get(f"{base}/{posting_id}")
            detail.raise_for_status()
            job = detail.json()
            sections = (job.get("jobAd") or {}).get("sections") or {}
            description = "\n\n".join(
                strip_html((sections.get(key) or {}).get("text", ""))
                for key in ("jobDescription", "qualifications", "additionalInformation")
                if (sections.get(key) or {}).get("text")
            )
            postings.append(
                RawPosting(
                    source="smartrecruiters",
                    url=job.get("postingUrl") or item.get("postingUrl", ""),
                    title=item.get("name", ""),
                    company=company_name,
                    description=description,
                    location=(item.get("location") or {}).get("fullLocation"),
                    raw=job,
                )
            )
        offset += len(content)
        # Stop when we've collected everything or a page came back empty.
        if not content or offset >= data.get("totalFound", 0):
            break
    return postings


def _raise_if_challenged(exc: Exception) -> None:
    """Re-raise a Cloudflare bot challenge met on a per-posting request.

    The connectors skip a posting whose own page or detail call fails: it
    usually closed since the listing. A bot challenge is not that: the site
    is refusing this run, so every remaining posting would fail the same way
    and the board would read as empty, quiet rather than blocked (Abbott's
    Workday board on 2026-12-02: listing through, every detail challenged).
    Raised, it ends the board, and CompanyPagesSource names it among the
    boards behind a challenge. The postings come back on the next run that
    gets through, since none of them was marked seen.
    """
    if (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response is not None
        and is_bot_challenge(exc.response)
    ):
        raise exc


def _personio_page_description(url: str, client: httpx.Client) -> str:
    """A Personio posting's description from its job page, whose schema.org
    JobPosting carries the full ad. Empty when the page can't be read or has
    none."""
    try:
        resp = client.get(url, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        _raise_if_challenged(exc)
        logger.info("Personio posting %s has no description in the feed and its page failed: %s", url, exc)
        return ""
    posting = _job_posting_ld(resp.text) or {}
    description = strip_html(str(posting.get("description") or ""))
    if not description:
        logger.warning("Personio posting %s has no description in the feed or on its page", url)
    return description


def _fetch_personio(
    company_name: str, slug: str, client: httpx.Client, known: KnownPostings = _NOTHING_KNOWN
) -> list[RawPosting]:
    # Personio exposes a public XML job feed at {slug}.jobs.personio.de/xml
    # (root <workzag-jobs>, one <position> per role). The feed has no apply URL,
    # so it's constructed as /job/{id}. Description lives across one or more
    # <jobDescription><value> HTML blocks.
    #
    # Some feeds list a position with no <jobDescriptions> at all (2026-11-26:
    # all 8 of Legartis's, 1 of Unique's 2). Such a posting reached the scorer
    # with title, company and location only, came back unscored, and was
    # retried on every run. Its job page has the full ad, so it is read from
    # there: one request per new posting, none for a settled one.
    url = f"https://{slug}.jobs.personio.de/xml"
    resp = client.get(url)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    postings = []
    for pos in root.findall(".//position"):
        posting_id = (pos.findtext("id") or "").strip()
        if not posting_id:
            continue
        sections = []
        descriptions = pos.find("jobDescriptions")
        if descriptions is not None:
            for desc in descriptions.findall("jobDescription"):
                value = desc.findtext("value") or ""
                if value:
                    sections.append(strip_html(value))
        job_url = f"https://{slug}.jobs.personio.de/job/{posting_id}"
        description = "\n\n".join(sections)
        raw = {
            "id": posting_id,
            "office": pos.findtext("office"),
            "department": pos.findtext("department"),
            "employmentType": pos.findtext("employmentType"),
            "schedule": pos.findtext("schedule"),
        }
        if not description:
            if known.exact(job_url):
                raw[LISTING_ONLY] = True
            else:
                description = _personio_page_description(job_url, client)
        postings.append(
            RawPosting(
                source="personio",
                url=job_url,
                title=(pos.findtext("name") or "").strip(),
                company=company_name,
                description=description,
                location=(pos.findtext("office") or "").strip() or None,
                raw=raw,
            )
        )
    return postings


def _fetch_recruitee(company_name: str, slug: str, client: httpx.Client) -> list[RawPosting]:
    # Recruitee's public board API returns every offer inline in one call
    # (no pagination/detail round-trips), with the full location string and
    # description+requirements HTML.
    url = f"https://{slug}.recruitee.com/api/offers/"
    resp = client.get(url)
    resp.raise_for_status()
    postings = []
    for offer in resp.json().get("offers", []):
        if offer.get("status") != "published":
            continue  # skip drafts/closed/internal
        description = "\n\n".join(
            strip_html(offer.get(field) or "") for field in ("description", "requirements")
        ).strip()
        postings.append(
            RawPosting(
                source="recruitee",
                url=offer.get("careers_url", ""),
                title=offer.get("title", ""),
                company=company_name,
                description=description,
                location=offer.get("location") or offer.get("city"),
                remote=offer.get("remote") if isinstance(offer.get("remote"), bool) else None,
                raw={
                    "id": offer.get("id"),
                    "department": offer.get("department"),
                    "employment_type_code": offer.get("employment_type_code"),
                    "remote": offer.get("remote"),
                },
            )
        )
    return postings


def _fetch_workable(company_name: str, slug: str, client: httpx.Client) -> list[RawPosting]:
    # Workable's public embed-widget API returns all jobs inline, with the full
    # HTML description when details=true. (The endpoint answers 200 with jobs=[]
    # for any slug, so non-accounts simply yield nothing.)
    url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"
    resp = client.get(url)
    resp.raise_for_status()
    postings = []
    for job in resp.json().get("jobs", []):
        location = ", ".join(
            p for p in (job.get("city"), job.get("state"), job.get("country")) if p
        )
        if not location and job.get("telecommuting"):
            location = "Remote"
        postings.append(
            RawPosting(
                source="workable",
                url=job.get("url") or job.get("shortlink", ""),
                title=job.get("title", ""),
                company=company_name,
                description=strip_html(job.get("description", "")),
                location=location or None,
                # telecommuting marks a remote role (Hugging Face's "EMEA Remote"
                # ones). False is not read as on-site: boards leave it unset on
                # hybrid roles too, so the text heuristic decides those.
                remote=True if job.get("telecommuting") is True else None,
                raw={
                    "shortcode": job.get("shortcode"),
                    "department": job.get("department"),
                    "employment_type": job.get("employment_type"),
                    "telecommuting": job.get("telecommuting"),
                },
            )
        )
    return postings


def _job_posting_location(jobposting: dict) -> str | None:
    # schema.org JobPosting jobLocation -> address. addressCountry is often a
    # code ("CH"), so use locality + region (human-readable) for the location
    # filter. jobLocation is a list on Teamtailor, a single Place on Avature.
    locations = jobposting.get("jobLocation") or []
    if isinstance(locations, dict):
        locations = [locations]
    if not locations:
        return None
    address = (locations[0] or {}).get("address") or {}
    parts = [address.get("addressLocality"), address.get("addressRegion")]
    return ", ".join(p for p in parts if p) or None


def _fetch_teamtailor(company_name: str, slug: str, client: httpx.Client) -> list[RawPosting]:
    # Teamtailor's per-company public feed (no auth) is JSON Feed format: each
    # item has title/url/content_html plus a _jobposting schema.org JobPosting
    # with structured location. (The official REST API needs a token; this feed
    # doesn't.)
    url = f"https://{slug}.teamtailor.com/jobs.json"
    resp = client.get(url)
    resp.raise_for_status()
    postings = []
    for item in resp.json().get("items", []):
        jobposting = item.get("_jobposting") or {}
        description = strip_html(item.get("content_html") or jobposting.get("description") or "")
        postings.append(
            RawPosting(
                source="teamtailor",
                url=item.get("url", ""),
                title=item.get("title") or jobposting.get("title", ""),
                company=company_name,
                description=description,
                location=_job_posting_location(jobposting),
                raw={"id": item.get("id"), "date_published": item.get("date_published")},
            )
        )
    return postings


# Workday boards can be global and large (Novartis lists ~1000 postings
# worldwide, Johnson & Johnson ~1750), and the description only comes from a
# per-posting detail call — so fetching every posting would mean ~1750 HTTP
# round-trips per run. Multinational boards expose a server-side location facet
# carrying the country, so we pre-filter to these countries *before* any detail
# calls. This scopes the connector to the market's country (market.country,
# Switzerland by default) to match the rest of the tool, whose location filter
# leaves the country implicit. Matched case-insensitively against the facet's
# country descriptors.

# The Workday CXS country-facet parameter, whose descriptors are bare country
# names ("Switzerland"). Two spellings are in the wild: the standard
# `locationCountry` (Novartis) and `Location_Country` on tenants that built the
# facet themselves (Julius Baer, Takeda). Same shape, same semantics — read
# either. Before the second spelling was recognised, Julius Baer's 153-posting
# board was fetched whole (67 Swiss) and Takeda's was scoped off its `locations`
# facet instead, which reads only the country-qualified descriptors ("Zurich,
# Switzerland") and silently missed the site-coded ones ("CHE - Neuchatel"):
# 17 of 26 Swiss postings.
_WORKDAY_COUNTRY_FACETS = ("locationCountry", "Location_Country")

# A tenant can also give its facets opaque parameter names: Red Hat's are "a"
# to "e", the country one labelled "Country" (2026-12-01). Its values are bare
# country names like the facets above, so a facet labelled this way is read the
# same. Without it Red Hat's board read as single-country and was fetched
# whole, 26 countries of it.
_WORKDAY_COUNTRY_FACET_LABEL = "country"

# The first level of Workday's location hierarchy. NVIDIA fills it with bare
# country names ("Switzerland") and has no country facet of either spelling
# above, while its `locations` descriptors lead with the country ("Switzerland,
# Zurich") instead of ending on it — so without this its 2000-posting board
# read as unscopable. Nothing guarantees the level holds countries (a tenant
# may put regions there), so unlike the facets above it is used only when a
# descriptor actually names a target country; otherwise the board falls through
# to the other checks rather than being silently skipped as "no Swiss postings".
_WORKDAY_HIERARCHY_COUNTRY_FACET = "locationHierarchy1"

# The other shape: a flat facet with one value per location and no country
# dimension of its own. A multinational that uses it (Johnson & Johnson)
# country-qualifies each descriptor — "Zug, Switzerland" — so the country is
# still readable; a single-country employer (Swisscom) lists bare cities
# ("Bern"), which is how the two are told apart. A third kind (Roche) is
# multinational but lists bare, mixed-granularity descriptors — cities, regions
# and countries in one flat list — so its country is unreadable at any size;
# those boards need the slug's explicit location list. Unknown facet parameters
# are no help there: Workday silently IGNORES an appliedFacets key its board
# doesn't have (no error, full unfiltered board back), so a country facet can't
# be smuggled onto a board that doesn't publish one.
# See _workday_location_facets.
_WORKDAY_LOCATIONS_FACET = "locations"

# Workday's job-search API caps `limit` at 20 per page.
_WORKDAY_PAGE_SIZE = 20

# Ceiling on a board we couldn't location-scope at all. Fetching one unscoped is
# fine for a small single-country employer (Swisscom, ~80 postings) but ruinous
# for a global board whose facets we misread: every posting costs a detail call
# and then a normalize pass. Above this, the company is skipped loudly instead —
# the facet handling above needs extending for that board, and a silent
# hundreds-of-requests run is the worse failure.
_WORKDAY_MAX_UNSCOPED_POSTINGS = 400


def _workday_names_target_country(descriptor: str | None, market: Market = CH) -> bool:
    """`locationCountry` descriptors only: the whole string is a country name."""
    if not descriptor:
        return False
    return descriptor.strip().lower() == market.country.lower()


def _workday_location_in_target_country(descriptor: str | None, market: Market = CH) -> bool:
    """`locations` descriptors only: the country is an explicit suffix.

    The comma is load-bearing, not cosmetic. A `locations` facet is a flat list
    with no country dimension of its own, so a country name is only trustworthy
    evidence of one when it *qualifies* a place ("Zug, Switzerland"). Roche's
    board mixes granularities in this one list — cities ("Basel", "Rotkreuz"),
    regions ("Hesse"), and countries ("France", "Switzerland") — where bare
    "Switzerland" is one location among 208 carrying a single posting, not the
    board's Swiss dimension. Matching it would have scoped a 1172-posting board
    to that one req and silently dropped the other 125 Swiss ones (a board still
    answering 1/day reads as healthy to board_health). Requiring the suffix
    makes such a board fall through to the unscopable-size guard, which fails
    loudly, or to an explicit `locations=` allowlist in its slug.
    """
    if not descriptor or "," not in descriptor:
        return False
    return descriptor.rsplit(",", 1)[-1].strip().lower() == market.country.lower()


def _workday_location_facets(
    facets: list[dict], allowed_locations: list[str] | None = None, market: Market = CH
) -> dict[str, list[str]] | None:
    """Decide how to location-scope a Workday board from its facet tree.

    Returns the `appliedFacets` dict to send (filtering to target countries), or
    `None` meaning "no readable country dimension — fetch the whole board".
    Facet values are nested (e.g. locationMainGroup -> locationCountry ->
    [{descriptor: "Switzerland", id: ...}, ...]), so the tree is flattened by
    facet parameter first.

    - `allowed_locations` given (Roche): return `{"locations": [ids]}` for the
      `locations` descriptors named there, whatever country they're in. This is
      the escape hatch for a board whose location facet has no country dimension
      to read; the descriptors come from the slug's 4th segment.
    - Board HAS a country facet — `locationCountry` (Novartis), the
      `Location_Country` spelling (Julius Baer, Takeda), or one with an opaque
      parameter labelled "Country" (Red Hat's "a"): return `{<that facet>:
      [ids]}` for matching countries — an empty id list if none match (caller
      treats that as "no in-scope postings"). Checked before `locations`: a
      board with both (Takeda) has the complete Swiss set only on the country
      facet.
    - Board has neither, but its `locationHierarchy1` level names a target
      country (NVIDIA): return `{"locationHierarchy1": [ids]}`. Never an empty
      list: a level naming no target country may not hold countries at all.
    - Board has a flat `locations` facet with country-qualified descriptors
      (Johnson & Johnson): return `{"locations": [ids]}` for the locations in a
      target country. This is what keeps a 1750-posting global board down to the
      ~60 Swiss ones before any detail call.
    - Neither matched (single-country employer like Swisscom, which lists bare
      cities): return `None` so the caller fetches everything; the board is
      already in one country and the downstream canton filter trims it.
    """
    by_param: dict[str, list[dict]] = {}
    labelled_country: list[str] = []

    def visit(node: dict) -> None:
        param = node.get("facetParameter")
        children = node.get("values", [])
        if param:
            by_param.setdefault(param, []).extend(children)
            label = (node.get("descriptor") or "").strip().lower()
            if label == _WORKDAY_COUNTRY_FACET_LABEL and param not in labelled_country:
                labelled_country.append(param)
        for child in children:
            if child.get("values"):
                visit(child)

    for facet in facets:
        visit(facet)

    def matching_ids(param: str, matches) -> list[str]:
        return [
            value["id"]
            for value in by_param.get(param, [])
            if value.get("id") and matches(value.get("descriptor"), market)
        ]

    if allowed_locations:
        by_descriptor = {
            (value.get("descriptor") or "").strip().lower(): value["id"]
            for value in by_param.get(_WORKDAY_LOCATIONS_FACET, [])
            if value.get("id")
        }
        wanted = {name.strip().lower(): name.strip() for name in allowed_locations}
        # A configured name that matches nothing is drift, not a typo to ignore:
        # the board renamed or retired that site, and the run would quietly cover
        # less than the config claims. Say so — an empty result then also skips
        # the company, which board_health reports as an empty board.
        for key in sorted(set(wanted) - set(by_descriptor)):
            logger.warning(
                "Workday location %r is not on this board's location facet", wanted[key]
            )
        return {
            _WORKDAY_LOCATIONS_FACET: [
                by_descriptor[key] for key in sorted(set(wanted) & set(by_descriptor))
            ]
        }
    for country_facet in (*_WORKDAY_COUNTRY_FACETS, *labelled_country):
        if country_facet in by_param:
            return {country_facet: matching_ids(country_facet, _workday_names_target_country)}
    hierarchy_ids = matching_ids(_WORKDAY_HIERARCHY_COUNTRY_FACET, _workday_names_target_country)
    if hierarchy_ids:
        return {_WORKDAY_HIERARCHY_COUNTRY_FACET: hierarchy_ids}
    location_ids = matching_ids(_WORKDAY_LOCATIONS_FACET, _workday_location_in_target_country)
    if location_ids:
        return {_WORKDAY_LOCATIONS_FACET: location_ids}
    return None


def _workday_location(info: dict) -> str | None:
    """Every location a posting is open in, as one string.

    A multi-location req names only its primary in `location` and puts the rest
    in `additionalLocations`, while the list call collapses them to "5
    Locations" — so a role open in both Beerse and Zug reads as Belgium-only and
    the Swiss location filter drops it. Joining them keeps every location visible
    to filters.py and to normalize.py's canton resolution.
    """
    locations = [info.get("location"), *(info.get("additionalLocations") or [])]
    unique = dict.fromkeys(loc.strip() for loc in locations if loc and loc.strip())
    return "; ".join(unique) or None


def _fetch_workday(
    company_name: str,
    slug: str,
    client: httpx.Client,
    known: KnownPostings = _NOTHING_KNOWN,
    market: Market = CH,
) -> list[RawPosting]:
    # Workday needs three coordinates, not one token, so the slug is
    # "tenant:host:site", e.g. "novartis:wd3:Novartis_Careers". The host is the
    # datacenter segment (wd1/wd3/wd5/wd103) from the company's myworkdayjobs URL.
    # An optional 4th segment pipe-separates location-facet descriptors to scope
    # the board to ("...:roche-ext:Rotkreuz"), for boards whose location facet
    # carries no country to read — same idea as the Avature slug's scoping
    # segment. Names are matched against the facet, so use the board's exact
    # spelling.
    parts = slug.split(":")
    if len(parts) not in (3, 4) or not all(parts):
        raise ValueError(f"Workday slug must be 'tenant:host:site[:Loc1|Loc2]', got {slug!r}")
    tenant, host, site = parts[:3]
    allowed_locations = [name for name in parts[3].split("|") if name.strip()] if len(parts) == 4 else None
    base = f"https://{tenant}.{host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"

    # One discovery call (no facets) to read the location facets, then paginate
    # the location-scoped result so the N+1 detail calls below only run for
    # in-scope postings.
    probe = client.post(base + "/jobs", json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
    probe.raise_for_status()
    probe_data = probe.json()
    location_facets = _workday_location_facets(
        probe_data.get("facets", []), allowed_locations, market
    )
    if location_facets is not None and not any(location_facets.values()):
        # Nothing in scope: either the board has a country facet naming none of
        # our target countries, or none of the configured locations exist on it.
        # Return [] rather than fetch the whole board.
        scope = "|".join(allowed_locations) if allowed_locations else market.country.lower()
        logger.info("Skipping %s (workday): no %s postings", company_name, scope)
        return []
    if location_facets is None:
        total = probe_data.get("total", 0)
        if total > _WORKDAY_MAX_UNSCOPED_POSTINGS:
            raise ValueError(
                f"board is unscopable ({total} postings, no readable location facet; "
                f"limit {_WORKDAY_MAX_UNSCOPED_POSTINGS})"
            )
    applied_facets = location_facets or {}  # None -> single-country board, fetch all

    postings: list[RawPosting] = []
    offset = 0
    total: int | None = None
    while True:
        resp = client.post(
            base + "/jobs",
            json={"appliedFacets": applied_facets, "limit": _WORKDAY_PAGE_SIZE, "offset": offset, "searchText": ""},
        )
        resp.raise_for_status()
        data = resp.json()
        # Workday reports `total` only on the first page (later pages say 0), and
        # an out-of-range offset wraps back to a full page rather than returning
        # empty — so latch the count from page one and stop strictly on it.
        if total is None:
            total = data.get("total", 0)
        page = data.get("jobPostings", [])
        if not page:
            break
        for job in page:
            external_path = job.get("externalPath")
            if not external_path:
                continue
            # The public URL only arrives with the detail response, but it ends
            # in the same segment as externalPath, on the same host.
            stored = known.by_segment(
                f"{tenant}.{host}.myworkdayjobs.com", external_path.rstrip("/").rsplit("/", 1)[-1]
            )
            if stored:
                postings.append(_listing_only(
                    "workday", stored, job.get("title", ""), company_name, job.get("locationsText")
                ))
                continue
            # A posting can close between the list call and its detail call
            # (Workday's search index lags de-listing): the detail then 403s/404s.
            # Skip that one posting rather than let it abort the whole company.
            try:
                detail = client.get(base + external_path)
                detail.raise_for_status()
            except httpx.HTTPError as exc:
                _raise_if_challenged(exc)
                logger.info("Skipping closed/unavailable %s posting %s: %s", company_name, external_path, exc)
                continue
            info = detail.json().get("jobPostingInfo") or {}
            # canApply=False means the req is no longer open to applications even
            # though it's still indexed — not actionable, so drop it.
            if info.get("canApply") is False:
                logger.info("Skipping non-applyable %s posting %s", company_name, external_path)
                continue
            postings.append(
                RawPosting(
                    source="workday",
                    url=info.get("externalUrl") or "",
                    title=info.get("title") or job.get("title", ""),
                    company=company_name,
                    description=strip_html(info.get("jobDescription", "")),
                    location=_workday_location(info) or job.get("locationsText"),
                    raw={
                        "jobReqId": info.get("jobReqId"),
                        "timeType": info.get("timeType"),
                        "country": (info.get("country") or {}).get("descriptor"),
                    },
                )
            )
        offset += len(page)
        if offset >= total:
            break
    return postings


_JOIN_NEXT_DATA_RE = re.compile(r'__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
# join.com's newer frontend (seen on company pages from 2026-12-01, alongside
# the Next.js one) keeps the same pageData in a script tag of its own.
_JOIN_ISLAND_DATA_RE = re.compile(r'id="island-page-data"[^>]*>(.*?)</script>', re.S)


def parse_join_company(page_html: str) -> dict | None:
    """Pulls the `company` object (id, name, domain, ...) out of a join.com
    careers page's embedded page data.

    The careers page URL only exposes the domain slug, and there's no public
    lookup-by-domain endpoint, so both the connector and discovery's probe (to
    verify a candidate slug) read the company out of the page instead.
    """
    # pageData is where join.com has kept it since some time before 2026-11-09,
    # when the board health check found Optiml's board unreadable although it
    # was live; initialState is the older layout, read in case it comes back.
    page_props = _join_page_props(page_html)
    for container in ("pageData", "initialState"):
        company = (page_props.get(container) or {}).get("company")
        if isinstance(company, dict) and company.get("id"):
            return company
    return None


def _join_page_props(page_html: str) -> dict:
    """The page data embedded in a join.com page, or {}: the Next.js
    pageProps, or the newer frontend's island-page-data, which holds the same
    `pageData` object."""
    for pattern, path in ((_JOIN_NEXT_DATA_RE, ("props", "pageProps")), (_JOIN_ISLAND_DATA_RE, ())):
        match = pattern.search(page_html)
        if not match:
            continue
        try:
            page_props = json.loads(match.group(1))
            for key in path:
                page_props = page_props[key]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(page_props, dict):
            return page_props
    return {}


def _parse_join_job(page_html: str) -> dict | None:
    """The `job` object (title, description as HTML, ...) on a join.com job
    page. The public per-job API (/api/public/jobs/<id>) answers 404 for every
    job since about November 2026, so the description is read from the job's
    own page, the same blob parse_join_company reads the company from."""
    job = (_join_page_props(page_html).get("pageData") or {}).get("job")
    return job if isinstance(job, dict) else None


def parse_join_jobs(page_html: str) -> dict:
    """One page of a company's job list, as embedded in its join.com careers
    page: {"items": [...], "pagination": {"page", "pageCount", ...}}, or {}.

    The public list API (/api/public/companies/<id>/jobs) answers 404 since
    about 2026-12-01, like the per-job one before it, so the list is read from
    the careers page, five jobs a page, the next pages from ?page=N."""
    jobs = (_join_page_props(page_html).get("pageData") or {}).get("jobs")
    return jobs if isinstance(jobs, dict) else {}


def join_jobs_page(client: httpx.Client, slug: str, page: int = 1) -> tuple[dict | None, dict]:
    """A join.com careers page's company and one page of its job list
    (raises on HTTP error)."""
    resp = client.get(f"https://join.com/companies/{slug}", params={"page": page} if page > 1 else None)
    resp.raise_for_status()
    return parse_join_company(resp.text), parse_join_jobs(resp.text)


def _bamboohr_location(job: dict) -> str | None:
    # A BambooHR posting carries location twice: `location` (free-text city/state
    # the employer typed) and `atsLocation` (BambooHR's structured
    # city/state/province/country). Either can be the populated one — some boards
    # fill only `location`, others only `atsLocation` — so merge them field by
    # field, preferring the structured atsLocation, and pick up the country that
    # only atsLocation carries.
    ats = job.get("atsLocation") or {}
    loc = job.get("location") or {}
    parts = [
        ats.get("city") or loc.get("city"),
        ats.get("state") or ats.get("province") or loc.get("state"),
        ats.get("country"),
    ]
    return ", ".join(p for p in parts if p) or None


def _fetch_bamboohr(
    company_name: str, slug: str, client: httpx.Client, known: KnownPostings = _NOTHING_KNOWN
) -> list[RawPosting]:
    # BambooHR hosts each customer's board at {slug}.bamboohr.com. Its public
    # embed API lists every opening in one call (no pagination), but the
    # description only comes from the per-posting /detail endpoint — so this is
    # N+1 calls per company, like SmartRecruiters. A non-customer subdomain
    # 302-redirects to the BambooHR marketing site; httpx doesn't follow it, so
    # the list call is a 302 whose empty body then fails .json() — caught upstream
    # as a per-company skip.
    base = f"https://{slug}.bamboohr.com/careers"
    resp = client.get(f"{base}/list")
    resp.raise_for_status()
    postings = []
    for item in resp.json().get("result", []):
        posting_id = item.get("id")
        if not posting_id:
            continue
        stored = known.by_segment(f"{slug}.bamboohr.com", str(posting_id))
        if stored:
            postings.append(_listing_only(
                "bamboohr", stored, item.get("jobOpeningName", ""), company_name,
                _bamboohr_location(item),
            ))
            continue
        detail = client.get(f"{base}/{posting_id}/detail")
        detail.raise_for_status()
        opening = (detail.json().get("result") or {}).get("jobOpening") or {}
        postings.append(
            RawPosting(
                source="bamboohr",
                # jobOpeningShareUrl is the public posting URL; fall back to the
                # deterministic /careers/{id} form it always mirrors.
                url=opening.get("jobOpeningShareUrl") or f"{base}/{posting_id}",
                title=item.get("jobOpeningName", ""),
                company=company_name,
                description=strip_html(opening.get("description", "")),
                location=_bamboohr_location(item),
                remote=item.get("isRemote") if isinstance(item.get("isRemote"), bool) else None,
                raw={
                    "id": posting_id,
                    "department": item.get("departmentLabel"),
                    "employmentStatus": item.get("employmentStatusLabel"),
                    "compensation": opening.get("compensation"),
                    "datePosted": opening.get("datePosted"),
                    "isRemote": item.get("isRemote"),
                },
            )
        )
    return postings


def _fetch_join(
    company_name: str, slug: str, client: httpx.Client, known: KnownPostings = _NOTHING_KNOWN
) -> list[RawPosting]:
    company, data = join_jobs_page(client, slug)
    if company is None:
        raise ValueError(f"join.com: no company data found for slug {slug!r}")

    postings: list[RawPosting] = []
    seen: set[str] = set()
    page_num = 1
    while True:
        new_on_page = 0
        for item in data.get("items", []):
            url = f"https://join.com/companies/{slug}/{item.get('idParam', '')}"
            if url in seen:
                continue
            seen.add(url)
            new_on_page += 1
            city = item.get("city") or {}
            location = ", ".join(
                p
                for p in (
                    city.get("cityName"),
                    city.get("countryName") or (item.get("country") or {}).get("name"),
                )
                if p
            ) or None
            if known.exact(url):
                postings.append(_listing_only("join", url, item.get("title", ""), company_name, location))
                continue
            # The list can link a job by an older id that 301s to its current
            # one (Optiml, 2026-12-01); the list's URL stays the posting's
            # identity, so the seen store doesn't see a new posting each time.
            job_page = client.get(url, follow_redirects=True)
            if job_page.status_code == 404:
                # Closed between the list call and this one.
                logger.info("Skipping unavailable %s job %s", company_name, item.get("idParam"))
                continue
            job_page.raise_for_status()
            job = _parse_join_job(job_page.text)
            if job is None:
                # The page layout moved again: fail the board loudly rather
                # than score postings with no description.
                raise ValueError(f"join.com: no job data on {url}")
            postings.append(
                RawPosting(
                    source="join",
                    url=url,
                    title=item.get("title", ""),
                    company=company_name,
                    description=strip_html(job.get("description") or ""),
                    location=location,
                    remote=parse_workplace_type(item.get("workplaceType")),
                    raw={"id": item.get("id"), "workplaceType": item.get("workplaceType")},
                )
            )
        # pageCount is 0 for a board with no open postings at all. Past the
        # last full page join.com can serve an earlier page again (asked for
        # page 5 of 5, coni-partner answered page 4 on 2026-12-01), so a page
        # with nothing new ends the list too.
        if page_num >= data.get("pagination", {}).get("pageCount", 0) or not new_on_page:
            break
        page_num += 1
        _, data = join_jobs_page(client, slug, page_num)
    return postings


# Unlike the JSON APIs above, Avature and SuccessFactors career sites expose no
# public job-board API — but their pages are server-rendered HTML (no JS needed),
# and both platforms' markup is stable and structured enough to parse with a few
# regexes. Same ToS posture as eth.py: public postings on the company's own
# careers site, fetched at the pace of one small crawl per day, paced per site
# and identified as jobradar by the client (backoff.polite_client).

# --- Avature ("Careers Marketplace": Siemens, Deloitte CH, Mettler-Toledo) ---

# The anchor text is the posting's title on the first link to it (a later
# "Learn more" link repeats the href on jobs.siemens.com). Detail URLs don't
# always carry a title slug ("JobDetail/1/22476" on careers.mt.com,
# "JobDetail/517332" on jobs.siemens.com), so the list is the one place a
# settled posting gets its title without a detail request.
_AVATURE_JOB_LINK_RE = re.compile(r'href="([^"#?]*/JobDetail/[^"#?]+)[^"]*"[^>]*>(.*?)</a>', re.S)
# Pagination links name their offset param after the site's record type
# ("folderOffset" on jobs.siemens.com, "jobOffset" on apply.deloitte.ch), so the
# prefix and the site's fixed page size are read off the page's own pagination
# links rather than hardcoded. (Overriding RecordsPerPage upward is ignored, and
# the RSS feed at SearchJobs/.../feed/ is capped at 20 items with no working
# offset at all — verified 2026-08-12 — which is why this parses HTML instead.)
_AVATURE_PAGINATION_RE = re.compile(r"([A-Za-z]+)RecordsPerPage=(\d+)&(?:amp;)?\1Offset=\d+")
# Some sites link pages by offset alone ("?jobOffset=10" on careers.mt.com);
# the page size is then the smallest nonzero offset linked.
_AVATURE_OFFSET_RE = re.compile(r"[?&;]([A-Za-z]+)Offset=(\d+)")
_AVATURE_OG_TITLE_RE = re.compile(r'<meta property="og:title" content="([^"]*)"')
# A detail page splits its content over several article--details blocks: the
# first holds the labeled metadata fields, a later one the "Job description"
# prose — so join them all (verified on Siemens and Deloitte, 2026-08-12).
_AVATURE_ARTICLE_RE = re.compile(r'<article class="[^"]*article--details.*?</article>', re.S)
# The detail page's labeled metadata fields, e.g. "City" -> "Basel, Geneva,
# Zurich" (Deloitte) or "Location(s)" -> "Wallisellen - Zuerich - Switzerland"
# and "Organization" -> "Smart Infrastructure" (Siemens).
_AVATURE_FIELD_RE = re.compile(
    r"field__label[^>]*>\s*(.*?)\s*<.*?field__value[^>]*>(.*?)</div>", re.S
)


def _avature_fields(page_html: str) -> dict[str, str]:
    return {
        strip_html(label): strip_html(value)
        for label, value in _AVATURE_FIELD_RE.findall(page_html)
        if strip_html(label)
    }


def _avature_location(fields: dict[str, str]) -> str | None:
    for label, value in fields.items():
        if "location" in label.lower() or label.lower() == "city":
            return value or None
    return None


def _fetch_avature(
    company_name: str, slug: str, client: httpx.Client, known: KnownPostings = _NOTHING_KNOWN
) -> list[RawPosting]:
    # Avature needs a host + portal path, plus an optional search path segment
    # that scopes the listing server-side — so the slug is
    # "host:portalPath:searchPathSegment", e.g.
    # "jobs.siemens.com:en_US/externaljobs:Switzerland||" (the trailing "||" is
    # Avature's term/facet separator). Leave the segment empty for a board
    # that's already single-country ("apply.deloitte.ch:CHCareers:").
    # The segment is a full-text search term, not a location facet: it narrows
    # a global board server-side, but a foreign posting that merely mentions
    # the term comes along too — the downstream location gate drops those
    # before they cost anything.
    parts = slug.split(":")
    if len(parts) != 3 or not parts[0] or not parts[1]:
        raise ValueError(f"Avature slug must be 'host:portalPath:searchPathSegment', got {slug!r}")
    host, portal, search_path = parts
    search_url = f"https://{host}/{portal}/SearchJobs/"
    if search_path:
        search_url += f"{search_path}/"

    # detail url -> title from the list (dicts keep insertion order)
    listed: dict[str, str] = {}

    def collect(page_html: str) -> int:
        new = 0
        for href, anchor in _AVATURE_JOB_LINK_RE.findall(page_html):
            url = urljoin(f"https://{host}/", html.unescape(href))
            if url not in listed:
                listed[url] = strip_html(anchor)
                new += 1
        return new

    resp = client.get(search_url, follow_redirects=True)
    resp.raise_for_status()
    collect(resp.text)
    prefix, page_size, page_params = "", 0, {}
    pagination = _AVATURE_PAGINATION_RE.search(resp.text)
    if pagination:
        prefix, page_size = pagination.group(1), int(pagination.group(2))
        page_params = {f"{prefix}RecordsPerPage": page_size}
    else:
        offsets = [(p, int(o)) for p, o in _AVATURE_OFFSET_RE.findall(resp.text) if int(o) > 0]
        if offsets:
            prefix = offsets[0][0]
            page_size = min(o for p, o in offsets if p == prefix)
    if prefix:
        offset = page_size
        while True:
            resp = client.get(
                search_url,
                params={**page_params, f"{prefix}Offset": offset},
                follow_redirects=True,
            )
            resp.raise_for_status()
            # "No new links" doubles as the stop condition for a site that
            # ignores the offset param and serves page 1 forever.
            if collect(resp.text) == 0:
                break
            offset += page_size

    postings: list[RawPosting] = []
    for url, listed_title in listed.items():
        if known.exact(url):
            title = listed_title or _title_from_url(url)
            postings.append(_listing_only("avature", url, title, company_name))
            continue
        # A posting can close between the list call and its detail call; skip
        # that one posting rather than abort the whole company (same rationale
        # as the Workday fetcher).
        try:
            detail = client.get(url, follow_redirects=True)
            detail.raise_for_status()
        except httpx.HTTPError as exc:
            _raise_if_challenged(exc)
            logger.info("Skipping unavailable %s posting %s: %s", company_name, url, exc)
            continue
        title_match = _AVATURE_OG_TITLE_RE.search(detail.text)
        articles = _AVATURE_ARTICLE_RE.findall(detail.text)
        fields = _avature_fields(detail.text)
        postings.append(
            RawPosting(
                source="avature",
                url=url,
                # Unescaped twice: careers.mt.com escapes og:title twice
                # ("Montage &amp;amp; Prüftechnik").
                title=html.unescape(html.unescape(title_match.group(1)))
                if title_match
                else listed_title,
                company=company_name,
                # Metadata fields (location, workload %, organization) lead,
                # prose follows — both useful context for scoring, so keep all.
                description="\n\n".join(strip_html(block) for block in articles).strip(),
                # careers.mt.com has no labeled location field, only the
                # schema.org JobPosting every detail page carries.
                location=_avature_location(fields)
                or _job_posting_location(_job_posting_ld(detail.text) or {}),
                raw=fields,
            )
        )
    return postings


# --- SAP SuccessFactors Career Site Builder (EY, Swiss Re, Allianz) ---

# A server-side location filter on the market's country, for the same reason
# Workday is scoped to it: these boards are global (EY lists thousands of
# postings worldwide) and the description costs a detail call per posting, so
# scope to the country before any detail call.

_SF_ROW_RE = re.compile(r'<tr class="data-row.*?</tr>', re.S)
_SF_ANCHOR_RE = re.compile(r'<a\s([^>]*class="jobTitle-link\b[^"]*"[^>]*)>(.*?)</a>', re.S)
_SF_HREF_RE = re.compile(r'href="([^"]+)"')
_SF_LOCATION_RE = re.compile(r'class="jobLocation">(.*?)</span>', re.S)
# "Results 1 – 25 of 49": the board's own count of the location-filtered
# search, used to stop paging. Past the last page some boards (Sonova) serve
# a page of UNFILTERED postings rather than the last page again — new rows,
# so "nothing new" alone would keep going and pull foreign roles in.
_SF_TOTAL_RE = re.compile(r"of\s*<b>\s*(\d+)\s*</b>")
# Tile-layout boards (Allianz) render each job as an <li class="job-tile ...">
# card instead of a table row, and carry the count in the results script
# ("jobRecordsFound: parseInt("33")") instead of the pagination label.
_SF_TILE_START_RE = re.compile(r'<li class="job-tile\b')
_SF_TILE_LOCATION_RE = re.compile(r'-desktop-section-location-value">(.*?)</div>', re.S)
_SF_TILE_TOTAL_RE = re.compile(r'jobRecordsFound:\s*parseInt\("(\d+)"\)')


def _sf_parse_rows(page_html: str) -> list[tuple[str, str, str | None]]:
    """(href, title, location) per job row (or tile) of a search-results page.

    Each row/tile renders the title link more than once (desktop + tablet/phone
    variants); taking the first anchor per row keeps one entry per job.
    """
    blocks = _SF_ROW_RE.findall(page_html)
    location_re = _SF_LOCATION_RE
    if not blocks:
        starts = [m.start() for m in _SF_TILE_START_RE.finditer(page_html)]
        blocks = [page_html[a:b] for a, b in zip(starts, starts[1:] + [len(page_html)])]
        location_re = _SF_TILE_LOCATION_RE
    rows: list[tuple[str, str, str | None]] = []
    for row in blocks:
        anchor = _SF_ANCHOR_RE.search(row)
        if not anchor:
            continue
        href = _SF_HREF_RE.search(anchor.group(1))
        if not href:
            continue
        location_match = location_re.search(row)
        location = strip_html(location_match.group(1)) if location_match else ""
        rows.append((html.unescape(href.group(1)), strip_html(anchor.group(2)), location or None))
    return rows


def _sf_total(page_html: str) -> int | None:
    match = _SF_TOTAL_RE.search(page_html) or _SF_TILE_TOTAL_RE.search(page_html)
    return int(match.group(1)) if match else None


def _sf_description(page_html: str) -> str:
    """The <span class="jobdescription"> block, closed by tag balance.

    The block nests arbitrary styling spans, so the matching close can't be
    found with a non-greedy regex — count span opens/closes instead.
    """
    start = page_html.find('<span class="jobdescription"')
    if start == -1:
        return ""
    depth = 0
    for tag in re.finditer(r"<span\b|</span>", page_html[start:]):
        depth += 1 if tag.group(0) != "</span>" else -1
        if depth == 0:
            return strip_html(page_html[start : start + tag.end()])
    return strip_html(page_html[start:])


def _fetch_successfactors(
    company_name: str,
    slug: str,
    client: httpx.Client,
    known: KnownPostings = _NOTHING_KNOWN,
    market: Market = CH,
) -> list[RawPosting]:
    # The slug is the search page's host[/site] prefix — "careers.ey.com/ey"
    # (site mounted under a path) or "careers.swissre.com" (mounted at root).
    # Job hrefs are host-relative, so the host is also the join base for them.
    if not slug or "//" in slug:
        raise ValueError(f"SuccessFactors slug must be 'host[/site]', got {slug!r}")
    host = slug.split("/", 1)[0]
    seen: set[str] = set()
    postings: list[RawPosting] = []
    startrow = 0
    total: int | None = None
    while True:
        resp = client.get(
            f"https://{slug}/search/",
            params={"q": "", "locationsearch": market.country, "startrow": startrow},
            follow_redirects=True,
        )
        resp.raise_for_status()
        if total is None:
            total = _sf_total(resp.text)
        rows = [(h, t, loc) for h, t, loc in _sf_parse_rows(resp.text) if h not in seen]
        # An out-of-range startrow serves the last page again rather than an
        # empty one, so "nothing new" is the stop condition, not "no rows".
        if not rows:
            break
        if total is not None and startrow >= total:
            break  # past the board's own count: whatever this page holds is off-search
        for href, title, location in rows:
            seen.add(href)
            url = urljoin(f"https://{host}/", href)
            if known.exact(url):
                postings.append(_listing_only("successfactors", url, title, company_name, location))
                continue
            # Same per-posting skip as Avature/Workday: a posting that closed
            # since the list call 404s here.
            try:
                detail = client.get(url, follow_redirects=True)
                detail.raise_for_status()
            except httpx.HTTPError as exc:
                _raise_if_challenged(exc)
                logger.info("Skipping unavailable %s posting %s: %s", company_name, url, exc)
                continue
            postings.append(
                RawPosting(
                    source="successfactors",
                    url=url,
                    title=title,
                    company=company_name,
                    description=_sf_description(detail.text),
                    location=location,
                    raw={},
                )
            )
        startrow += len(rows)
    return postings


# --- iCIMS career sites with the Jibe front-end (AXA) ---

# Jibe (iCIMS's career-site product) renders its listing from a JSON endpoint
# at /api/jobs on the careers host, which takes the same facets the page's
# filter sidebar offers — so this is a real job-board API, not a scrape, and
# unlike Avature/SuccessFactors the listing payload already carries the full
# description: no per-posting detail call. Verified on careers.axa.com,
# 2026-09-07.

# The board is filtered server-side to the market's country, for the same
# reason as SuccessFactors: it is global (AXA lists ~1500 postings worldwide)
# and only the Swiss ones are wanted. It's a facet on the posting's primary
# site, so a multi-site posting whose primary site is abroad but that also
# lists a Swiss office rides along (its full_location names every site; the
# location gate reads the Swiss one off it).
# The endpoint rejects limit > 100 with a 422 (verified 2026-09-07); the
# page's own default is 10.
_ICIMS_PAGE_SIZE = 100


def _icims_location(data: dict) -> str | None:
    # full_location is "WINTERTHUR, Switzerland", or for a multi-site posting
    # "DUBLIN, Ireland; PARIS, France; ZURICH, Switzerland" — keep every site so
    # the downstream canton lookup finds the Swiss one. Cities come uppercased;
    # the canton lookup is case-insensitive, so they're passed through as-is.
    for key in ("full_location", "short_location"):
        if data.get(key):
            return data[key]
    city, country = data.get("city"), data.get("country")
    if city or country:
        return ", ".join(part for part in (city, country) if part)
    return None


def _fetch_icims(
    company_name: str, slug: str, client: httpx.Client, market: Market = CH
) -> list[RawPosting]:
    # The slug is the careers host, e.g. "careers.axa.com" (jobs.axa.ch
    # redirects there). The JSON API lives at /api/jobs on it.
    if not slug or "/" in slug:
        raise ValueError(f"iCIMS slug must be the careers host, got {slug!r}")
    api_url = f"https://{slug}/api/jobs"
    seen: set[str] = set()
    postings: list[RawPosting] = []
    page = 1
    while True:
        resp = client.get(
            api_url,
            params={
                "page": page,
                "limit": _ICIMS_PAGE_SIZE,
                "country": market.country,
                "sortBy": "relevance",
                "descending": "false",
                "internal": "false",
            },
        )
        resp.raise_for_status()
        jobs = [job.get("data") or {} for job in resp.json().get("jobs", [])]
        new = 0
        for data in jobs:
            req_id = str(data.get("req_id") or data.get("slug") or "")
            if not req_id or req_id in seen:
                continue
            seen.add(req_id)
            new += 1
            # The site names its own canonical job URL in meta_data; fall back
            # to Jibe's conventional /jobs/<id> path, which the site redirects
            # to wherever it mounts job pages.
            url = (data.get("meta_data") or {}).get("canonical_url") or f"https://{slug}/jobs/{req_id}"
            postings.append(
                RawPosting(
                    source="icims",
                    url=url,
                    title=html.unescape(data.get("title") or ""),
                    company=company_name,
                    # Plain text on AXA's board, but strip anyway: entities and
                    # whitespace runs are cheap to clean and other tenants may
                    # send HTML.
                    description=strip_html(data.get("description") or ""),
                    location=_icims_location(data),
                    raw=data,
                )
            )
        # A page past the end serves the last page again on some tenants and
        # an empty list on others; "nothing new" covers both, and a short page
        # is the last one, which saves the extra call (each page is ~1.5 MB).
        if new == 0 or len(jobs) < _ICIMS_PAGE_SIZE:
            break
        page += 1
    return postings


# --- Infinite BrassRing Talent Gateway, "TGnewUI" (UBS) ---

# BrassRing (ex-IBM Kenexa) Talent Gateways are Angular apps, but the search
# page pre-renders its first page of results — facets, job summaries and the
# request schema the app posts — into a hidden <input id="preLoadJSON">, and
# the app pages through results with a JSON POST to Search/Ajax/MatchedJobs
# that is guarded only by the page's anti-forgery token (sent back as an "RFT"
# header, with the tg_rft cookie the client jar keeps). A job's detail page
# pre-renders the same way, with every labeled section of the posting in
# Jobdetails.JobDetailQuestions — the list call carries only the first
# section, so there is one detail call per posting. Same ToS posture as
# Avature/SuccessFactors: public postings on the company's own site, one
# small crawl a day. The pages are heavy (the search page is ~1.7 MB, a detail
# ~0.4 MB), which is the real cost here, not the request count. Verified on
# jobs.ubs.com, 2026-09-07.
# Only the attribute's start is matched: the JSON inside is HTML-escaped
# inconsistently (UBS's carries raw quotes in some string values), so its end
# can't be found by regex — the JSON decoder finds the object's end instead.
_BRASSRING_PRELOAD_RE = re.compile(r'id="preLoadJSON"[^>]*?\bvalue="')
_BRASSRING_RFT_RE = re.compile(r'name="__RequestVerificationToken"[^>]*\bvalue="([^"]+)"')
_BRASSRING_SESSION_RE = re.compile(r'id="CookieValue"[^>]*\bvalue="([^"]*)"')
# Ceiling for a board fetched without a facet scope in its slug — every posting
# is a ~0.4 MB detail page, so an unscoped 500-posting board is ~200 MB a day.
# Same idea as _WORKDAY_MAX_UNSCOPED_POSTINGS: fail loudly, don't crawl quietly.
_BRASSRING_MAX_UNSCOPED_POSTINGS = 100


def _brassring_preload(page_html: str) -> dict:
    match = _BRASSRING_PRELOAD_RE.search(page_html)
    if not match:
        raise ValueError("no preLoadJSON on page (not a BrassRing Talent Gateway, or blocked)")
    # Unescape from the attribute's start to the end of the page and decode
    # one object off the front; whatever page follows the object is ignored.
    data, _ = json.JSONDecoder().raw_decode(html.unescape(page_html[match.end():]))
    return data


def _brassring_answers(questions: list[dict]) -> dict[str, str]:
    """A posting's question list as {name: value}.

    The list call names fields by their internal key ("jobtitle", "formtext23")
    under "Value"; the detail page names them by their display label ("City",
    "Your skills and experience") under "AnswerValue". Unlabeled entries (the
    req id, site id, coordinates) are dropped.
    """
    answers: dict[str, str] = {}
    for question in questions:
        name = (question.get("QuestionName") or "").strip()
        value = question.get("Value") if "Value" in question else question.get("AnswerValue")
        if name and value not in (None, ""):
            answers[name] = str(value)
    return answers


def _brassring_facet_filter(facets: list[dict], allowed: list[str]) -> list[dict]:
    """The FacetFilterFields entries selecting the named facet options.

    Names are matched case-insensitively against every facet's option names
    and values (UBS's City facet shows "Zürich" but posts "Zurich"), so the
    slug can name a city without knowing which tenant-specific form field
    ("formtext2") the facet lives in.
    """
    wanted = {name.strip().lower(): name.strip() for name in allowed if name.strip()}
    matched: set[str] = set()
    selected: list[dict] = []
    for facet in facets:
        options = []
        for option in facet.get("Options") or []:
            keys = {
                (option.get("OptionName") or "").strip().lower(),
                (option.get("OptionValue") or "").strip().lower(),
            }
            hit = keys & set(wanted)
            if hit:
                matched |= hit
                options.append({**option, "Selected": True})
        if options:
            selected.append({"Name": facet.get("Name"), "Options": options})
    for key in sorted(set(wanted) - matched):
        logger.warning("BrassRing facet option %r is not on this board's facets", wanted[key])
    return selected


# Section labels are the tenant's own, in the posting's language (UBS: "City" /
# "Country / State" on English reqs, "Stadt" / "Land" on German ones). Whole
# words, so "Disclaimer / Policy statements" doesn't read as a state.
_BRASSRING_LOCATION_LABEL_RE = re.compile(
    r"\b(city|location|country|state|stadt|standort|land|ort|arbeitsort|ville|pays|lieu|città|paese|luogo)\b", re.I
)
_BRASSRING_CITY_LABEL_RE = re.compile(r"\b(city|stadt|ville|città)\b", re.I)
# Sections that are site chrome, not the posting: the same equal-opportunity,
# contact and "about us" text on every req. Dropped from the description so
# the scorer reads the role, not 3k chars of boilerplate per posting.
_BRASSRING_BOILERPLATE_LABEL_RE = re.compile(
    r"disclaimer|policy|contact|kontakt|about us|über uns|join us|das sind wir|comeback|how we hire|wie wir einstellen",
    re.I,
)


def _brassring_location(answers: dict[str, str]) -> str | None:
    """City first, then any other location/country field, distinct values joined."""
    ordered = sorted(
        (label for label in answers if _BRASSRING_LOCATION_LABEL_RE.search(label)),
        key=lambda label: 0 if _BRASSRING_CITY_LABEL_RE.search(label) else 1,
    )
    values = dict.fromkeys(strip_html(answers[label]) for label in ordered)
    return "; ".join(v for v in values if v) or None


def _fetch_brassring(
    company_name: str, slug: str, client: httpx.Client, known: KnownPostings = _NOTHING_KNOWN
) -> list[RawPosting]:
    # The slug is "host:partnerid:siteid[:Option1|Option2]", read off the
    # Talent Gateway URL (jobs.ubs.com/TGnewUI/Search/home/HomeWithPreLoad?
    # partnerid=25008&siteid=5012). One tenant runs several sites — UBS keeps
    # professionals, students and apprentices on separate site ids, and each of
    # those has one id per UI language (the reqs are shared; German-language
    # reqs show up on the English site too). The optional 4th segment names
    # facet options to scope the board to server-side ("Zürich"), like the
    # Workday slug's location list; without it the board is fetched whole,
    # subject to the size ceiling above.
    parts = slug.split(":")
    if len(parts) not in (3, 4) or not all(parts[:3]) or not parts[1].isdigit() or not parts[2].isdigit():
        raise ValueError(f"BrassRing slug must be 'host:partnerid:siteid[:Opt1|Opt2]', got {slug!r}")
    host, partner_id, site_id = parts[:3]
    allowed = [name for name in parts[3].split("|") if name.strip()] if len(parts) == 4 else []
    page_url = f"https://{host}/TGnewUI/Search/home/HomeWithPreLoad"
    site_params = {"partnerid": partner_id, "siteid": site_id}

    resp = client.get(
        page_url, params={**site_params, "PageType": "searchResults"}, follow_redirects=True
    )
    resp.raise_for_status()
    preload = _brassring_preload(resp.text)
    rft = _BRASSRING_RFT_RE.search(resp.text)
    session = _BRASSRING_SESSION_RE.search(resp.text)
    results = preload.get("searchResultsResponse") or {}
    facets = (results.get("Facets") or {}).get("Facet") or []
    schema = json.loads(preload.get("SmartSearchJSONValue") or "{}")

    facet_filter = None
    if allowed:
        facet_filter = _brassring_facet_filter(facets, allowed)
        if not facet_filter:
            logger.info("Skipping %s (brassring): none of %s on the board", company_name, "|".join(allowed))
            return []
    else:
        total = results.get("JobsCount") or 0
        if total > _BRASSRING_MAX_UNSCOPED_POSTINGS:
            raise ValueError(
                f"board is unscoped ({total} postings, no facet scope in slug; "
                f"limit {_BRASSRING_MAX_UNSCOPED_POSTINGS})"
            )

    body = {
        "SiteId": int(site_id),
        "PartnerId": int(partner_id),
        "Keyword": "",
        "Location": "",
        "KeywordCustomSolrFields": schema.get("KeywordCustomSolrFields") or "",
        "LocationCustomSolrFields": schema.get("LocationCustomSolrFields") or "",
        "Latitude": 0,
        "Longitude": 0,
        "FacetFilterFields": {"Facet": facet_filter} if facet_filter else None,
        "SortType": "LastUpdated",
        "PageNumber": 1,
        "encryptedsessionvalue": session.group(1) if session else "",
    }
    headers = {"RFT": rft.group(1) if rft else ""}
    seen: set[str] = set()
    listed: list[tuple[str, dict, str]] = []  # (req id, list-call answers, link)
    total: int | None = None
    while True:
        page = client.post(f"https://{host}/TgNewUI/Search/Ajax/MatchedJobs", json=body, headers=headers)
        page.raise_for_status()
        data = page.json()
        if total is None:
            total = data.get("JobsCount") or 0
        new = 0
        for job in (data.get("Jobs") or {}).get("Job") or []:
            answers = _brassring_answers(job.get("Questions") or [])
            req_id = answers.get("reqid")
            if not req_id or req_id in seen:
                continue
            seen.add(req_id)
            new += 1
            listed.append((req_id, answers, job.get("Link") or ""))
        # Stop on the board's own count, with "nothing new" as the backstop for
        # a count that lies (a page past the end re-serves the last one).
        if new == 0 or len(seen) >= total:
            break
        body = {**body, "PageNumber": body["PageNumber"] + 1}

    postings: list[RawPosting] = []
    for req_id, answers, link in listed:
        url = link or f"{page_url}?partnerid={partner_id}&siteid={site_id}&PageType=JobDetails&jobid={req_id}"
        if known.exact(url):
            postings.append(_listing_only(
                "brassring", url, html.unescape(answers.get("jobtitle") or ""), company_name
            ))
            continue
        try:
            detail = client.get(
                page_url,
                params={**site_params, "PageType": "JobDetails", "jobid": req_id},
                follow_redirects=True,
            )
            detail.raise_for_status()
            job = _brassring_preload(detail.text).get("Jobdetails") or {}
        except (httpx.HTTPError, ValueError) as exc:
            _raise_if_challenged(exc)
            logger.info("Skipping unavailable %s posting %s: %s", company_name, url, exc)
            continue
        if job.get("isActive") is False:
            logger.info("Skipping closed %s posting %s", company_name, url)
            continue
        sections = _brassring_answers(job.get("JobDetailQuestions") or [])
        # The list call's location fields are keyed by form-field id
        # ("formtext2"); the search page's facet list says which of those is
        # the City/Location facet, for the rare detail page with no labeled
        # location of its own.
        list_location = {
            facet["Name"]: answers[facet["Name"]]
            for facet in facets
            if facet.get("Name") in answers and _BRASSRING_LOCATION_LABEL_RE.search(facet.get("Description") or "")
        }
        postings.append(
            RawPosting(
                source="brassring",
                url=url,
                title=html.unescape(job.get("Title") or answers.get("jobtitle") or ""),
                company=company_name,
                # Every labeled section, label first ("Key responsibilities: …",
                # "Your skills and experience: …"); the metadata fields ride
                # along at the top, which is useful context for scoring.
                description="\n\n".join(
                    f"{label}: {strip_html(value)}"
                    for label, value in sections.items()
                    if not _BRASSRING_BOILERPLATE_LABEL_RE.search(label)
                ),
                location=_brassring_location(sections) or ("; ".join(list_location.values()) or None),
                raw={**answers, "sections": list(sections)},
            )
        )
    return postings


# --- Prospective Media "career center" (Sensirion, Swiss Life) ---

# Prospective (a Swiss recruiting-media firm) hosts employers' job lists at
# ohws.prospective.ch/public/v1/careercenter/<id>/ — server-rendered HTML with
# offset/limit paging (verified: limit=100 honoured, an out-of-range offset
# serves an empty list) — and the job pages on the employer's own jobs.*
# domain, each carrying a schema.org JobPosting in JSON-LD with the full
# description. The list carries title, workload, employment type and site;
# the description needs one detail call per posting. Verified on Sensirion
# (career center 1000982, job pages on jobs.sensirion.com), 2026-09-07. The
# career center id is read off the employer's careers page: it fetches the
# center itself for its per-country job counts.
_PROSPECTIVE_HOST = "https://ohws.prospective.ch"
_PROSPECTIVE_PAGE_SIZE = 100
_PROSPECTIVE_LINK_RE = re.compile(r'class="itemlist_jobtitle">\s*<a\s+href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_PROSPECTIVE_WORKPLACE_RE = re.compile(r'id="workplace">(.*?)</div>', re.S)
_PROSPECTIVE_WORK_RE = re.compile(r'<div class="work">(.*?)<div id="workplace"', re.S)
# The second list template (Swiss Life, career center 1005584): each job is one
# <a class="job"> card, title in <h2> (workload included: "... 80-100%"), the
# hiring entity in the <span> after it (a regional agency, "Swiss Life GA
# Basel", or a group company), the site in div.jobArbeitsOrt behind a map-pin
# icon div. No employment-type line. Verified 2026-11-25.
_PROSPECTIVE_CARD_HREF_RE = re.compile(r'href="([^"]+)"')
_PROSPECTIVE_CARD_TITLE_RE = re.compile(r"<h2>(.*?)</h2>", re.S)
_PROSPECTIVE_CARD_EMPLOYER_RE = re.compile(r"</h2>\s*<span>(.*?)</span>", re.S)
_PROSPECTIVE_CARD_ICON_RE = re.compile(r'<div id="placeicon">.*?</div>', re.S)
_PROSPECTIVE_CARD_PLACE_RE = re.compile(r'<div class="jobArbeitsOrt">(.*?)</div>', re.S)
# Any script tag typed JSON-LD, whatever else it carries: Vontobel's are
# `<script id="schema-job" type="application/ld+json">`.
_LD_JSON_RE = re.compile(
    r"""<script\b[^>]*\btype=["']application/ld\+json["'][^>]*>(.*?)</script>""", re.S
)


def _prospective_items(page_html: str) -> list[dict]:
    """One dict per job on a career-center list page: url, title, workload,
    work (employment type + contract), employer, location. A career center
    renders one of two templates; each item is read with whichever this page
    uses."""
    if '<div class="platform-item">' not in page_html:
        return _prospective_card_items(page_html)
    items: list[dict] = []
    # Split on the item wrapper rather than regex-matching whole items: the
    # blocks nest divs, so a non-greedy match can't find an item's end.
    for block in page_html.split('<div class="platform-item">')[1:]:
        link = _PROSPECTIVE_LINK_RE.search(block)
        if not link:
            continue
        title_html = link.group(2)
        workload = re.search(r"<span>(.*?)</span>", title_html, re.S)
        workplace = _PROSPECTIVE_WORKPLACE_RE.search(block)
        work = _PROSPECTIVE_WORK_RE.search(block)
        items.append(
            {
                "url": html.unescape(link.group(1)),
                "title": strip_html(re.sub(r"<span>.*?</span>", "", title_html, flags=re.S)),
                "workload": strip_html(workload.group(1)) if workload else "",
                "work": strip_html(work.group(1)) if work else "",
                "employer": "",
                "location": strip_html(workplace.group(1)) if workplace else "",
            }
        )
    return items


def _prospective_card_items(page_html: str) -> list[dict]:
    """The <a class="job"> card template's items, in _prospective_items' shape.
    The workload stays in the title, where the employment-% heuristic reads it."""
    items: list[dict] = []
    for block in page_html.split('<a class="job"')[1:]:
        href = _PROSPECTIVE_CARD_HREF_RE.search(block)
        title = _PROSPECTIVE_CARD_TITLE_RE.search(block)
        if not href or not title:
            continue
        employer = _PROSPECTIVE_CARD_EMPLOYER_RE.search(block)
        # The icon div carries an SVG with an XML prolog and a generator
        # comment, which would otherwise read as location text.
        place = _PROSPECTIVE_CARD_PLACE_RE.search(_PROSPECTIVE_CARD_ICON_RE.sub("", block))
        items.append(
            {
                "url": html.unescape(href.group(1)),
                "title": strip_html(title.group(1)),
                "workload": "",
                "work": "",
                "employer": strip_html(employer.group(1)) if employer else "",
                "location": strip_html(place.group(1)) if place else "",
            }
        )
    return items


def _job_posting_ld(page_html: str) -> dict | None:
    """The page's schema.org JobPosting, if it carries one."""
    for block in _LD_JSON_RE.findall(page_html):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        candidates = data if isinstance(data, list) else [data]
        for candidate in candidates:
            if isinstance(candidate, dict) and candidate.get("@type") == "JobPosting":
                return candidate
    return None


def _fetch_prospective(
    company_name: str, slug: str, client: httpx.Client, known: KnownPostings = _NOTHING_KNOWN
) -> list[RawPosting]:
    # The slug is the career center id, optionally with a UI language:
    # "1000982" or "1000982:en" (the list's labels; postings keep their own
    # language either way).
    parts = slug.split(":")
    if len(parts) not in (1, 2) or not parts[0].isdigit():
        raise ValueError(f"Prospective slug must be '<careercenter id>[:lang]', got {slug!r}")
    center_id, lang = parts[0], (parts[1] if len(parts) == 2 else "en")
    list_url = f"{_PROSPECTIVE_HOST}/public/v1/careercenter/{center_id}/"

    items: list[dict] = []
    seen: set[str] = set()
    offset = 0
    while True:
        resp = client.get(
            list_url,
            params={"lang": lang, "offset": offset, "limit": _PROSPECTIVE_PAGE_SIZE},
            follow_redirects=True,
        )
        resp.raise_for_status()
        page = [item for item in _prospective_items(resp.text) if item["url"] not in seen]
        seen.update(item["url"] for item in page)
        items.extend(page)
        if len(page) < _PROSPECTIVE_PAGE_SIZE:
            break
        offset += _PROSPECTIVE_PAGE_SIZE

    postings: list[RawPosting] = []
    for item in items:
        if known.exact(item["url"]):
            postings.append(_listing_only(
                "prospective", item["url"], html.unescape(item["title"]), company_name,
                item["location"] or None,
            ))
            continue
        try:
            detail = client.get(item["url"], follow_redirects=True)
            detail.raise_for_status()
        except httpx.HTTPError as exc:
            _raise_if_challenged(exc)
            logger.info("Skipping unavailable %s posting %s: %s", company_name, item["url"], exc)
            continue
        posting = _job_posting_ld(detail.text) or {}
        # JSON-LD first; a page without it (or with an empty description)
        # falls back to the page text, which is at least the posting.
        description = strip_html(posting.get("description") or "")
        for extra in ("responsibilities", "qualifications"):
            if posting.get(extra) and strip_html(str(posting[extra])) not in description:
                description += "\n\n" + strip_html(str(posting[extra]))
        if not description:
            description = strip_html(detail.text)
        # The list's workload ("80-100%") and contract line lead the
        # description so the employment-% heuristic sees them, and the hiring
        # entity where the list names one (a Swiss Life regional agency reads
        # as the sales role it is).
        header = " | ".join(
            part for part in (item["workload"], item["work"], item["employer"]) if part
        )
        postings.append(
            RawPosting(
                source="prospective",
                url=item["url"],
                title=html.unescape(posting.get("title") or item["title"]),
                company=company_name,
                description=f"{header}\n\n{description}".strip() if header else description,
                location=item["location"] or None,
                raw={
                    "workload": item["workload"],
                    "work": item["work"],
                    "employer": item["employer"],
                    "datePosted": posting.get("datePosted"),
                    "employmentType": posting.get("employmentType"),
                },
            )
        )
    return postings


# --- onlyfy (formerly prescreen, by New Work SE: Hexagon Robotics, Leica) ---

# Each employer has a career page at <slug>.onlyfy.jobs. It exposes no public
# JSON API, but both pages involved are server-rendered HTML: the job list
# (title, link and a "Zürich | Full-time employee | 16.09.2026" line per card,
# 15 cards a page) and, per posting, the page the career site frames at
# /job/show/<id>/full. The list takes a server-side country filter, so a
# multinational board (Leica: 37 postings, 7 countries) is fetched only for
# its Swiss ones (the filter takes the market's lower-case country code).
# robots.txt allows both paths and asks for a Crawl-delay of 1 second, which
# the client's per-site pace (backoff.MIN_INTERVAL) honours between every
# request. Verified on hexagon-robotics and leica-geosystems-ag, 2026-09-18.
_ONLYFY_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_ONLYFY_CARD_RE = re.compile(
    r'data-testid="job-card"[^>]*?href="/[a-z]{2}/job/([a-z0-9]+)[^"]*".*?'
    r'data-testid="job-title">(.*?)</h3>.*?data-testid="job-more-info">(.*?)</div>',
    re.S,
)
# "<b>1-15</b> out of <b>25 jobs</b>": the board's count of the filtered
# list, so paging stops at it instead of trusting an out-of-range page.
_ONLYFY_TOTAL_RE = re.compile(r'data-testid="pagination-items-count">.*?out of\s*<b>\s*(\d+)', re.S)
# Employers design their own job-ad template, so the posting has no fixed
# container to cut out. What the templates share is that anything duplicated
# (a StepStone-format copy of the ad, a XING intro) is a display:none block.
_ONLYFY_HIDDEN_RE = re.compile(r'<div\b[^>]*style="[^"]*display:\s*none[^"]*"[^>]*>', re.S)


def _onlyfy_visible_text(page_html: str) -> str:
    """The page's text without scripts, styles and display:none blocks."""
    body_start = page_html.find("<body")
    page = page_html[body_start:] if body_start != -1 else page_html
    page = re.sub(r"<script\b.*?</script>|<style\b.*?</style>", "", page, flags=re.S)
    while True:
        hidden = _ONLYFY_HIDDEN_RE.search(page)
        if not hidden:
            break
        # Close the hidden div by tag balance: it nests arbitrary divs.
        depth, end = 0, len(page)
        for tag in re.finditer(r"<div\b|</div>", page[hidden.start():]):
            depth += 1 if tag.group(0) != "</div>" else -1
            if depth == 0:
                end = hidden.start() + tag.end()
                break
        page = page[: hidden.start()] + page[end:]
    return strip_html(page)


def _onlyfy_cards(page_html: str) -> list[tuple[str, str, str]]:
    """(job id, title, "City | Employment type | Date") per job card."""
    return [
        (job_id, strip_html(title), strip_html(info))
        for job_id, title, info in _ONLYFY_CARD_RE.findall(page_html)
    ]


def _fetch_onlyfy(
    company_name: str,
    slug: str,
    client: httpx.Client,
    known: KnownPostings = _NOTHING_KNOWN,
    market: Market = CH,
) -> list[RawPosting]:
    # The slug is the career page's subdomain: "hexagon-robotics" for
    # hexagon-robotics.onlyfy.jobs.
    if not _ONLYFY_SLUG_RE.fullmatch(slug or ""):
        raise ValueError(f"onlyfy slug must be the career page's subdomain, got {slug!r}")
    base = f"https://{slug}.onlyfy.jobs"

    def get(url: str, params: dict | None = None) -> httpx.Response:
        return client.get(url, params=params, follow_redirects=True)

    cards: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    total: int | None = None
    page = 1
    while total is None or len(cards) < total:
        resp = get(f"{base}/en", {"country": market.country_code.lower(), "page": page})
        resp.raise_for_status()
        if total is None:
            total_match = _ONLYFY_TOTAL_RE.search(resp.text)
            total = int(total_match.group(1)) if total_match else 0
        new = [card for card in _onlyfy_cards(resp.text) if card[0] not in seen]
        if not new:
            break
        seen.update(job_id for job_id, _, _ in new)
        cards.extend(new)
        page += 1

    postings: list[RawPosting] = []
    for job_id, title, info in cards:
        url = f"{base}/en/job/{job_id}"
        if known.exact(url):
            # Worth the most here: every detail request on this board waits
            # out the site's Crawl-delay first.
            postings.append(_listing_only(
                "onlyfy", url, title, company_name, info.partition("|")[0].strip() or None
            ))
            continue
        # Same per-posting skip as the other HTML boards: a posting that
        # closed since the list call is gone here.
        try:
            detail = get(f"{base}/job/show/{job_id}/full", {"lang": "en", "mode": "candidate"})
            detail.raise_for_status()
        except httpx.HTTPError as exc:
            _raise_if_challenged(exc)
            logger.info("Skipping unavailable %s posting %s: %s", company_name, job_id, exc)
            continue
        city, _, rest = info.partition("|")
        employment_type, _, posted = rest.partition("|")
        postings.append(
            RawPosting(
                source="onlyfy",
                url=url,
                title=title,
                company=company_name,
                description=_onlyfy_visible_text(detail.text),
                location=city.strip() or None,
                raw={"employment_type": employment_type.strip(), "posted": posted.strip()},
            )
        )
    return postings


# Google publishes every open role at Google, YouTube and DeepMind as one XML
# feed for job aggregators (~3500 postings, ~20 MB), descriptions included, so
# one request covers the company with no detail calls. The careers site's own
# search results and job pages are closed to crawlers by robots.txt; the feed
# is not, and it is the only thing this connector reads. The feed is global
# with no server-side filter, so it is scoped to the same target countries as
# Workday in code, after the download.
_GOOGLE_FEED_URL = "https://www.google.com/about/careers/applications/jobs/feed.xml"


def _google_location(location: ET.Element) -> str:
    parts = (location.findtext(tag) for tag in ("city", "state", "country"))
    return ", ".join(part.strip() for part in parts if part and part.strip())


def _fetch_google(
    company_name: str, slug: str, client: httpx.Client, market: Market = CH
) -> list[RawPosting]:
    # The slug pipe-separates the feed's <employer> values to keep:
    # "Google|YouTube|DeepMind" are the three it lists, so a watchlist can take
    # DeepMind alone without the rest of Google.
    employers = {name.strip().lower() for name in slug.split("|") if name.strip()}
    if not employers:
        raise ValueError(f"Google slug must be 'Employer[|Employer...]', got {slug!r}")
    resp = client.get(_GOOGLE_FEED_URL)
    resp.raise_for_status()

    postings: list[RawPosting] = []
    try:
        # Each <job> is cleared once read, so the parsed tree never grows to
        # a second copy of the feed.
        for _, job in ET.iterparse(io.BytesIO(resp.content)):
            if job.tag != "job":
                continue
            locations = job.findall("locations/location")
            in_scope = (job.findtext("employer") or "").strip().lower() in employers and any(
                (loc.findtext("country") or "").strip().lower() == market.country.lower()
                for loc in locations
            )
            if in_scope:
                # Every location a multi-site role is open in, as for Workday.
                where = dict.fromkeys(filter(None, map(_google_location, locations)))
                postings.append(
                    RawPosting(
                        source="google",
                        url=(job.findtext("url") or "").strip(),
                        title=(job.findtext("title") or "").strip(),
                        company=company_name,
                        description=strip_html(job.findtext("description") or ""),
                        location="; ".join(where) or None,
                        remote=parse_workplace_type(job.findtext("remote")),
                        raw={
                            "jobid": job.findtext("jobid"),
                            "published": job.findtext("published"),
                            "employer": job.findtext("employer"),
                            "jobtype": job.findtext("jobtype"),
                        },
                    )
                )
            job.clear()
    except ET.ParseError as exc:
        # A truncated download or an HTML error page served with a 200: skip
        # the company like any other bad board rather than end the source.
        raise ValueError(f"Google job feed is not readable XML: {exc}") from exc
    return postings


# --- BreezyHR (Verity) -------------------------------------------------------


# The posting text on a Breezy page, for postings without JSON-LD (Breezy
# leaves it off those it doesn't list on Google Jobs, such as an open
# application). The apply buttons' container always follows it.
_BREEZY_DESCRIPTION_RE = re.compile(
    r'<div class="description">(.*?)</div>\s*<div class="apply-container"', re.DOTALL
)


def _breezy_locations(job: dict) -> list[dict]:
    # `locations` is every location; a posting outside Google Jobs leaves it
    # empty and has only its primary `location`.
    return [loc for loc in job.get("locations") or [job.get("location")] if loc]


def _breezy_part(value) -> str | None:
    # A location's state or country is normally {"id": "ZH", "name": "Zürich"},
    # but Breezy sometimes stores the bare code instead ("state": "ZH", seen on
    # a Verity posting in Dec 2026). Take either.
    if isinstance(value, dict):
        return value.get("name") or value.get("id")
    return value or None


def _breezy_location(job: dict) -> str | None:
    # Each Breezy location is structured city / state / country, plus
    # is_remote. Spell each one out ("Zurich, Switzerland") and join several
    # with ";", which the location filter reads as separate segments. Breezy's
    # own `name` ("Zurich, CH") uses the country code, which canton resolution
    # and remote_countries can't read.
    segments = []
    for loc in _breezy_locations(job):
        parts = [
            loc.get("city"),
            _breezy_part(loc.get("state")),
            _breezy_part(loc.get("country")),
        ]
        if loc.get("is_remote"):
            parts.append("Remote")
        segment = ", ".join(p for p in parts if p) or loc.get("name")
        if segment:
            segments.append(segment)
    return "; ".join(segments) or None


def _breezy_remote(job: dict) -> bool | None:
    # Remote only when every location is; a role offered remote in one place
    # and on-site in another is left undecided for the location filter.
    flags = {loc["is_remote"] for loc in _breezy_locations(job) if "is_remote" in loc}
    return flags.pop() if len(flags) == 1 else None


def _fetch_breezy(
    company_name: str, slug: str, client: httpx.Client, known: KnownPostings = _NOTHING_KNOWN
) -> list[RawPosting]:
    # Breezy hosts each customer's board at {slug}.breezy.hr (a non-customer
    # subdomain answers 404). Its /json feed lists every published posting in
    # one call but carries no description, so each new posting costs one
    # request for its public page, which embeds a schema.org JobPosting.
    resp = client.get(f"https://{slug}.breezy.hr/json")
    resp.raise_for_status()
    postings = []
    for job in resp.json():
        url = job.get("url")
        if not url:
            continue
        title = job.get("name", "")
        location = _breezy_location(job)
        if known.exact(url):
            postings.append(_listing_only("breezy", url, title, company_name, location))
            continue
        try:
            detail = client.get(url)
            detail.raise_for_status()
        except httpx.HTTPError as exc:
            _raise_if_challenged(exc)
            # Closed between the listing call and this one.
            logger.info("Skipping unavailable %s posting %s: %s", company_name, url, exc)
            continue
        posting = _job_posting_ld(detail.text) or {}
        description = posting.get("description")
        if not description:
            match = _BREEZY_DESCRIPTION_RE.search(detail.text)
            description = match.group(1) if match else detail.text
        postings.append(
            RawPosting(
                source="breezy",
                url=url,
                title=title or posting.get("title", ""),
                company=company_name,
                description=strip_html(description),
                location=location,
                remote=_breezy_remote(job),
                raw={
                    "id": job.get("id"),
                    "department": job.get("department"),
                    "type": (job.get("type") or {}).get("name"),
                    "salary": job.get("salary") or None,
                    "published_date": job.get("published_date"),
                },
            )
        )
    return postings


# --- Eightfold (On) ----------------------------------------------------------


# Eightfold's standardizedLocations end in an ISO country code ("Zürich, ZH,
# CH"). Postings are kept when any location is in the market's country, the
# same scoping Workday gets: every new posting costs a detail request for its
# description, and a foreign one would only be dropped by the location filter
# after paying for it.

# The search endpoint returns ten positions a page whatever `num` asks for.
# A board this many pages deep is not a careers site but a misread slug.
_EIGHTFOLD_MAX_PAGES = 100


def _eightfold_location(position: dict, market: Market = CH) -> str | None:
    # The country code spelled out ("Zürich, ZH, Switzerland"), so that
    # remote_countries can read a Swiss location that names no town; several
    # locations joined with ";", which the location filter reads as segments.
    segments = []
    for loc in position.get("standardizedLocations") or []:
        head, _, code = loc.rpartition(", ")
        country = market.country if code == market.country_code else None
        segments.append(f"{head}, {country}" if head and country else country or loc)
    return "; ".join(dict.fromkeys(segments)) or None


# Eightfold's own workplace values beyond the usual ones. NVIDIA marks every
# Swiss position "remote_local" (remote within the country, sometimes with a
# Zurich office as the alternative), which parse_workplace_type doesn't know.
_EIGHTFOLD_REMOTE = {"remote_local": True}


def _eightfold_remote(position: dict) -> bool | None:
    option = position.get("workLocationOption")
    from_type = parse_workplace_type(option)
    if from_type is not None or not isinstance(option, str):
        return from_type
    return _EIGHTFOLD_REMOTE.get(option.strip().lower())


def _eightfold_in_scope(position: dict, market: Market = CH) -> bool:
    return any(
        loc.rpartition(", ")[2] == market.country_code
        for loc in position.get("standardizedLocations") or []
    )


def _fetch_eightfold(
    company_name: str,
    slug: str,
    client: httpx.Client,
    known: KnownPostings = _NOTHING_KNOWN,
    market: Market = CH,
) -> list[RawPosting]:
    # Eightfold serves a company's careers site from its own host (jobs.on.com)
    # and keys every API call by the company's domain (on.com), which need not
    # match the host, so the slug carries both: "jobs.on.com:on.com". The
    # site's robots.txt allows /api/pcsx, which is what its own careers page
    # calls: a paginated search with metadata only, and a per-position detail
    # call carrying the description. The search takes the market's country,
    # as the careers page's own location filter sends it, so a board of
    # thousands (NVIDIA) costs a page or three; the in-scope check below stays
    # as the guard.
    host, _, domain = slug.partition(":")
    if not host or not domain:
        raise ValueError(f"Eightfold slug must be 'host:domain', got {slug!r}")
    base = f"https://{host}/api/pcsx"
    postings: list[RawPosting] = []
    start = 0
    for _ in range(_EIGHTFOLD_MAX_PAGES):
        resp = client.get(
            f"{base}/search", params={"domain": domain, "start": start, "location": market.country}
        )
        resp.raise_for_status()
        data = resp.json().get("data") or {}
        page = data.get("positions") or []
        for position in page:
            position_id = position.get("id")
            if not position_id or not _eightfold_in_scope(position, market):
                continue
            title = position.get("name", "")
            location = _eightfold_location(position, market)
            stored = known.by_segment(host, str(position_id))
            if stored:
                postings.append(_listing_only("eightfold", stored, title, company_name, location))
                continue
            detail = client.get(
                f"{base}/position_details",
                params={"position_id": position_id, "domain": domain, "hl": "en"},
            )
            if detail.status_code == 404:
                # Closed between the search call and this one.
                logger.info("Skipping unavailable %s position %s", company_name, position_id)
                continue
            detail.raise_for_status()
            job = detail.json().get("data") or {}
            postings.append(
                RawPosting(
                    source="eightfold",
                    url=job.get("publicUrl")
                    or urljoin(f"https://{host}", f"/careers/job/{position_id}"),
                    title=title or job.get("name", ""),
                    company=company_name,
                    description=strip_html(job.get("jobDescription") or ""),
                    location=location,
                    remote=_eightfold_remote(position),
                    raw={
                        "id": position_id,
                        "atsJobId": position.get("atsJobId"),
                        "department": position.get("department"),
                        "creationTs": position.get("creationTs"),
                        "postedTs": position.get("postedTs"),
                    },
                )
            )
        start += len(page)
        if not page or start >= data.get("count", 0):
            return postings
    raise ValueError(
        f"Eightfold board {slug!r} has more than {_EIGHTFOLD_MAX_PAGES} pages; check the slug"
    )


# --- Phenom ------------------------------------------------------------------


# Phenom runs large employers' careers sites on their own domain
# (careers.roche.com, www.jobs.abbott), in front of whatever ATS takes the
# application: for Roche and Abbott, Workday, whose job sites Cloudflare's bot
# check has refused most runs since 2026-11-16. Phenom's own pages answer. The
# search page embeds its results as JSON (phApp.ddo -> eagerLoadRefineSearch:
# totalHits and a page of ten jobs, each with its locations and a teaser),
# filtered by country (qcountry) and paged by offset (from). Each job's page
# carries a schema.org JobPosting with the full description. robots.txt
# disallows only the apply, tracking and widget paths. Verified on Roche (140
# Swiss postings) and Abbott (12), 2026-12-03.
#
# Only qcountry and from: the "s=1" its own paging links add drops the country
# filter, and Roche's search then counts 1,166 postings worldwide. The first
# page's total bounds the paging, so a page that loses the filter some other
# way can't stretch the read to the whole site.
_PHENOM_MAX_PAGES = 50
_PHENOM_DDO_RE = re.compile(r"phApp\.ddo\s*=\s*")


def _phenom_search(page_html: str) -> tuple[list[dict], int]:
    """A search page's jobs and the search's total, from its embedded data."""
    match = _PHENOM_DDO_RE.search(page_html)
    if not match:
        raise ValueError("no Phenom search data (phApp.ddo) on the page")
    ddo, _ = json.JSONDecoder().raw_decode(page_html, match.end())
    search = ddo.get("eagerLoadRefineSearch") or {}
    jobs = (search.get("data") or {}).get("jobs") or []
    return [j for j in jobs if isinstance(j, dict)], int(search.get("totalHits") or 0)


def _phenom_locations(job: dict) -> list[str]:
    names = job.get("multi_location") or [job.get("cityStateCountry") or job.get("location")]
    return list(dict.fromkeys(n.strip() for n in names if isinstance(n, str) and n.strip()))


def _phenom_in_market(job: dict, market: Market = CH) -> bool:
    country = market.country.lower()
    return (job.get("country") or "").strip().lower() == country or any(
        loc.lower().endswith(country) for loc in _phenom_locations(job)
    )


def _fetch_phenom(
    company_name: str,
    slug: str,
    client: httpx.Client,
    known: KnownPostings = _NOTHING_KNOWN,
    market: Market = CH,
) -> list[RawPosting]:
    # The slug is the site's host and the path its pages live under, as in
    # its URLs: "careers.roche.com:global/en", "www.jobs.abbott:us/en".
    host, _, path = slug.partition(":")
    path = path.strip("/")
    if not host or not path:
        raise ValueError(f"Phenom slug must be 'host:path', got {slug!r}")
    base = f"https://{host}/{path}"
    postings: list[RawPosting] = []
    offset = 0
    total: int | None = None
    for _ in range(_PHENOM_MAX_PAGES):
        params: dict = {"qcountry": market.country}
        if offset:
            params["from"] = offset
        resp = client.get(f"{base}/search-results", params=params)
        resp.raise_for_status()
        jobs, page_total = _phenom_search(resp.text)
        total = page_total if total is None else total
        for job in jobs:
            job_id = str(job.get("jobId") or "").strip()
            if not job_id or not _phenom_in_market(job, market):
                continue
            title = job.get("title", "")
            location = "; ".join(_phenom_locations(job)) or None
            stored = known.by_segment(host, job_id)
            if stored:
                postings.append(_listing_only("phenom", stored, title, company_name, location))
                continue
            url = f"{base}/job/{job_id}"
            page = client.get(url)
            if page.status_code == 404:
                logger.info("Skipping unavailable %s job %s", company_name, job_id)
                continue
            page.raise_for_status()
            ld = _job_posting_ld(page.text) or {}
            postings.append(
                RawPosting(
                    source="phenom",
                    url=url,
                    title=title or ld.get("title", ""),
                    company=company_name,
                    # The teaser is a three-line summary; the JobPosting has the ad.
                    description=strip_html(ld.get("description") or job.get("descriptionTeaser") or ""),
                    location=location,
                    raw={
                        "jobId": job_id,
                        "category": job.get("category"),
                        "type": job.get("type"),
                        "postedDate": job.get("postedDate"),
                    },
                )
            )
        offset += len(jobs)
        if not jobs or offset >= total:
            return postings
    raise ValueError(f"Phenom board {slug!r} has more than {_PHENOM_MAX_PAGES} pages; check the slug")


# --- Novartis -----------------------------------------------------------------


# novartis.com runs its own job search (a Drupal view) over the postings of
# its Workday board, which Workday's Cloudflare bot check has refused most runs
# since 2026-11-16. The search is a server-rendered table filtered by a country
# code (country[]=LOC_CH), ten rows a page by a 0-based page parameter, with
# "Showing N results" above it; each row has the job's link, title, function,
# country and site. Job pages carry no structured data: the ad is a run of
# job_description blocks, each a heading (Summary, About the Role, ...) and a
# text field. robots.txt disallows only the site search (/search?). Verified
# 2026-12-03: 38 Swiss postings, as on Workday.
#
# The pages are requested sorted by job title: in the view's default order the
# rows shift between requests, and four pages gave 31 distinct postings of 38.
# Sorted, they gave all 38. A row seen twice anyway is read once.
_NOVARTIS_MAX_PAGES = 30
_NOVARTIS_JOB_PATH = "/careers/career-search/job/details/"
_NOVARTIS_TOTAL_RE = re.compile(r"Showing\s+([\d,]+)\s+results")
_NOVARTIS_LINK_RE = re.compile(r'<a href="(/careers/career-search/job/details/[^"]+)">(.*?)</a>(.*?)</td>', re.S)
_NOVARTIS_CELL_RE = re.compile(r'<td class="views-field views-field-field-job-([a-z-]+)">(.*?)</td>', re.S)
_NOVARTIS_SECTION_RE = re.compile(
    r'<h3 class="field_job_description[^"]*"[^>]*>(.*?)</h3>\s*'
    r'<div class="clearfix text-formatted field[^"]*">(.*?)</div>',
    re.S,
)


def _novartis_rows(page_html: str) -> list[dict]:
    """One dict per job row of a search page: path, title, terms (employment
    type), function, country and site."""
    rows = []
    for block in page_html.split("<tr")[1:]:
        link = _NOVARTIS_LINK_RE.search(block)
        if not link:
            continue
        cells = {name: strip_html(value) for name, value in _NOVARTIS_CELL_RE.findall(block)}
        rows.append(
            {
                "path": html.unescape(link.group(1)),
                "title": strip_html(link.group(2)),
                "terms": strip_html(link.group(3)),
                "function": cells.get("business-unit", ""),
                "country": cells.get("country", ""),
                "site": cells.get("work-location", ""),
            }
        )
    return rows


def _novartis_description(page_html: str) -> str:
    return "\n\n".join(
        f"{strip_html(heading)}\n{strip_html(body)}" for heading, body in _NOVARTIS_SECTION_RE.findall(page_html)
    )


def _fetch_novartis(
    company_name: str,
    slug: str,
    client: httpx.Client,
    known: KnownPostings = _NOTHING_KNOWN,
    market: Market = CH,
) -> list[RawPosting]:
    # The slug is the site's host: "www.novartis.com".
    host = slug.strip().strip("/")
    if not host or "/" in host or ":" in host:
        raise ValueError(f"Novartis slug must be the site's host, got {slug!r}")
    base = f"https://{host}"
    postings: list[RawPosting] = []
    total: int | None = None
    seen = 0
    read: set[str] = set()
    for page_no in range(_NOVARTIS_MAX_PAGES):
        params: dict = {"country[]": f"LOC_{market.country_code}", "order": "Job Title", "sort": "asc"}
        if page_no:
            params["page"] = page_no
        resp = client.get(f"{base}/careers/career-search", params=params)
        resp.raise_for_status()
        if total is None:
            found = _NOVARTIS_TOTAL_RE.search(strip_html(resp.text))
            total = int(found.group(1).replace(",", "")) if found else 0
        rows = _novartis_rows(resp.text)
        for row in rows:
            url = urljoin(base, row["path"])
            if url in read or market.country.lower() not in row["country"].lower():
                continue
            read.add(url)
            location = ", ".join(part for part in (row["site"], row["country"]) if part) or None
            stored = known.exact(url)
            if stored:
                postings.append(_listing_only("novartis", stored, row["title"], company_name, location))
                continue
            page = client.get(url)
            if page.status_code == 404:
                logger.info("Skipping unavailable %s job %s", company_name, row["path"])
                continue
            page.raise_for_status()
            postings.append(
                RawPosting(
                    source="novartis",
                    url=url,
                    title=row["title"],
                    company=company_name,
                    description=_novartis_description(page.text),
                    location=location,
                    raw={"terms": row["terms"], "function": row["function"]},
                )
            )
        seen += len(rows)
        if not rows or seen >= total:
            return postings
    raise ValueError(f"Novartis search has more than {_NOVARTIS_MAX_PAGES} pages; check the filter")


# --- Dynatrace ----------------------------------------------------------------

# dynatrace.com lists its jobs itself; SAP SuccessFactors only takes the
# application (a job's apply link leads there), and there is no Career Site
# Builder search to read. The careers page loads its list from a Coveo search
# the site proxies at /api/coveo/search/: one POST, filtered to the market's
# country with the page's own `country` facet, returns every posting with its
# full ad, so there are no detail calls. Verified 2026-12-04: 90 postings
# worldwide, 2 in Switzerland, 4 in the UK.
#
# Every posting names a city, but for a Remote one the city is nominal: "Bern,
# Switzerland, Remote" where Dynatrace has no Bern office, and the role is
# missing from the site's own "Office Based" filter. Writing that city into the
# location would resolve a canton, and a resolved canton puts a remote posting
# back under the commute check (filters.remote_country_ok). So a Remote
# posting's location is its country alone; the city stays in raw.

_DYNATRACE_FIELDS = ["country", "office_locations", "flex_option", "date", "job_id", "description", "seniority", "team"]
# Coveo's cap on one request. A country's postings are a few dozen at most.
_DYNATRACE_MAX_RESULTS = 1000


def _dynatrace_location(countries: list[str], cities: list[str], remote: bool | None) -> str | None:
    """"Switzerland, Remote" for a remote role; "Linz, Austria; Vienna, Austria"
    for an office or hybrid one. Cities only pair with a country when the
    posting names one, the case for every posting seen."""
    if remote:
        return "; ".join(f"{country}, Remote" for country in countries) or "Remote"
    # Some postings give "Remote" as their office; it says nothing about where.
    cities = [city for city in cities if city.lower() != "remote"]
    if len(countries) == 1 and cities:
        return "; ".join(f"{city}, {countries[0]}" for city in cities)
    return ", ".join(cities + countries) or None


def _fetch_dynatrace(
    company_name: str, slug: str, client: httpx.Client, market: Market = CH
) -> list[RawPosting]:
    # The slug is the site's host: "www.dynatrace.com".
    host = slug.strip().strip("/")
    if not host or "/" in host or ":" in host:
        raise ValueError(f"Dynatrace slug must be the site's host, got {slug!r}")
    resp = client.post(
        f"https://{host}/api/coveo/search/",
        json={
            "q": "",
            "numberOfResults": _DYNATRACE_MAX_RESULTS,
            "fieldsToInclude": _DYNATRACE_FIELDS,
            "facets": [
                {
                    "field": "country",
                    "numberOfValues": 1000,
                    "currentValues": [{"state": "selected", "value": market.country}],
                }
            ],
        },
        headers={"Accept": "application/json"},
    )
    resp.raise_for_status()
    data = resp.json()
    results = data.get("results") or []
    if (data.get("totalCount") or 0) > len(results):
        raise ValueError(f"Dynatrace search has more than {len(results)} postings; check the filter")
    postings: list[RawPosting] = []
    for result in results:
        raw = result.get("raw") or {}
        countries = list(raw.get("country") or [])
        # The facet filters server-side; this only guards against it being
        # ignored, which would otherwise bring in every country's postings.
        if market.country not in countries:
            continue
        url = result.get("clickUri") or raw.get("uri")
        if not url:
            continue
        flex = (raw.get("flex_option") or [None])[0]
        remote = parse_workplace_type(flex)
        cities = list(raw.get("office_locations") or [])
        refreshed = raw.get("date")
        postings.append(
            RawPosting(
                source="dynatrace",
                url=url,
                title=html.unescape(result.get("title") or ""),
                company=company_name,
                description=strip_html(raw.get("description") or ""),
                location=_dynatrace_location(countries, cities, remote),
                remote=remote,
                raw={
                    "job_id": raw.get("job_id"),
                    "work_model": flex,
                    "office_locations": cities,
                    "seniority": raw.get("seniority"),
                    "team": raw.get("team"),
                    # When Dynatrace's search last indexed the posting, not
                    # when it was published; the site exposes no publish date
                    # short of one request per job page.
                    "refreshed": (
                        datetime.fromtimestamp(refreshed / 1000, tz=timezone.utc).date().isoformat()
                        if isinstance(refreshed, (int, float))
                        else None
                    ),
                },
            )
        )
    return postings


# --- Vontobel -----------------------------------------------------------------

# vontobel.com lists the bank's openings itself; Workday only takes the
# application, and its job site has answered with Cloudflare's bot check on
# most runs since 2026-11-16. The open-positions page is rendered on the
# server, every posting in one page as a card: a link to the posting's own
# page on vontobel.com, the title, its age, the department and the city.
# Each posting's page shows the ad in three marked blocks, `<div data-id=
# "<n>-job-teaser">`, then -job-challenge (the role) and -job-qualifications
# (requirements and offer), and carries a schema.org JobPosting with a
# street address and the posting date. The JobPosting's description is the
# teaser alone, a fifth of the ad or less, so the blocks are read instead and
# it is only the fallback. robots.txt disallows only site settings and build
# files.
# Verified 2026-12-08: 36 postings, about 25 in Zurich, the rest in Lugano,
# Basel, Germany and Miami, on one page with no paging.
#
# The JobPosting's validThrough can be weeks past on a posting the page
# still lists; it's left out, the listing being the authority.

_VONTOBEL_PATH = "en-ch/about-vontobel/careers/open-positions"
_VONTOBEL_CARD_RE = re.compile(
    r'<a\s[^>]*href="(/' + re.escape(_VONTOBEL_PATH) + r'/(\d+)-[^"]*)"[^>]*>(.*?)</a>', re.DOTALL
)
_VONTOBEL_FIELD_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.DOTALL)
# An ad block holds only text markup (p, ul, li, b), no nested div, so its
# first closing div ends it.
_VONTOBEL_AD_RE = re.compile(r'<div data-id="\d+-job-[a-z-]+"[^>]*>(.*?)</div>', re.DOTALL)


def _vontobel_cards(page_html: str) -> list[dict]:
    """The open-positions page's cards, as {id, path, title, department, city}.
    A card's paragraphs are title, age ("2 days ago"), department and city."""
    cards: dict[str, dict] = {}
    for path, job_id, body in _VONTOBEL_CARD_RE.findall(page_html):
        fields = [
            html.unescape(re.sub(r"<[^>]+>", "", f)).strip()
            for f in _VONTOBEL_FIELD_RE.findall(body)
        ]
        fields = [f for f in fields if f]
        if not fields:
            continue
        cards.setdefault(job_id, {
            "id": job_id,
            "path": path,
            "title": fields[0],
            "department": fields[-2] if len(fields) >= 4 else None,
            "city": fields[-1] if len(fields) >= 2 else None,
        })
    return list(cards.values())


def _vontobel_location(city: str | None, posting: dict) -> str | None:
    """The card's city with the JobPosting's country: "Lugano, Switzerland",
    since a city on its own doesn't always resolve to a canton. A foreign
    country stays a code ("Düsseldorf, DE"); the location gate drops it either
    way. Switzerland is named from the CH market whatever market runs: the
    board is a Swiss bank's, and its other countries are left as codes."""
    address = ((posting.get("jobLocation") or {}).get("address")) or {}
    city = city or address.get("addressLocality")
    code = address.get("addressCountry")
    if isinstance(code, dict):
        code = code.get("name")
    country = CH.country if code == CH.country_code else code
    return ", ".join(p for p in (city, country) if p) or None


def _fetch_vontobel(
    company_name: str,
    slug: str,
    client: httpx.Client,
    known: KnownPostings = _NOTHING_KNOWN,
) -> list[RawPosting]:
    # The slug is the site's host: "www.vontobel.com".
    host = slug.strip().strip("/")
    if not host or "/" in host or ":" in host:
        raise ValueError(f"Vontobel slug must be the site's host, got {slug!r}")
    resp = client.get(f"https://{host}/{_VONTOBEL_PATH}/")
    resp.raise_for_status()
    cards = _vontobel_cards(resp.text)
    if not cards:
        # A bank this size always has openings: no cards means the page's
        # markup changed, which should read as a failed board, not a quiet one.
        raise ValueError("Vontobel's open-positions page has no job cards; check its layout")
    postings: list[RawPosting] = []
    for card in cards:
        url = f"https://{host}{card['path']}"
        if known.exact(url):
            postings.append(_listing_only("vontobel", url, card["title"], company_name, card["city"]))
            continue
        try:
            page = client.get(url)
            page.raise_for_status()
        except httpx.HTTPError as exc:
            _raise_if_challenged(exc)
            # Closed between the listing call and this one.
            logger.info("Skipping unavailable %s posting %s: %s", company_name, url, exc)
            continue
        posting = _job_posting_ld(page.text) or {}
        ad = "\n".join(_VONTOBEL_AD_RE.findall(page.text)) or posting.get("description") or ""
        postings.append(
            RawPosting(
                source="vontobel",
                url=url,
                title=card["title"] or posting.get("title", ""),
                company=company_name,
                description=strip_html(ad),
                location=_vontobel_location(card["city"], posting),
                raw={
                    "id": card["id"],
                    "department": card["department"],
                    "employment_type": posting.get("employmentType"),
                    "date_posted": posting.get("datePosted"),
                },
            )
        )
    return postings


# --- Hitachi Energy -----------------------------------------------------------

# hitachienergy.com lists Hitachi Energy's openings itself; Workday (the whole
# Hitachi group's board) only takes the application, and its job site has
# answered with Cloudflare's bot check on most runs since 2026-11-16. The
# Open Jobs page fills its list from a JSON endpoint of the site's own, 20
# postings a call, filtered by country (`location=Switzerland`) and paged by
# `offset`, which the page sends twice (as offset and calculatedOffset). Each
# item carries the title, publication date, the posting's page on
# hitachienergy.com, every location it's open in, and the work arrangement.
# The ad itself is only on the posting's page, in <div class=
# "cmp-job-details__description-block">; the page's schema.org JobPosting
# description is a two-sentence teaser, so it is only the fallback. robots.txt
# disallows only /search.
# Verified 2026-12-09: 84 postings in Switzerland (Workday had about 90), 57 in
# the United Kingdom, 2,363 in all. Swiss ads are often in German and English.

_HITACHI_ENERGY_LIST_PATH = (
    "careers/open-jobs/_jcr_content/root/container/content_1/content/grid_0/"
    "joblist.listsearchresults.json"
)
# One country's postings run to a few pages; this many is not one country's
# but a filter the endpoint ignored (all 2,363 postings come to 119 pages).
_HITACHI_ENERGY_MAX_PAGES = 40
_HITACHI_ENERGY_AD_START = '<div class="cmp-job-details__description-block">'
# The apply button follows the ad block. Its HTML comes from Workday and is
# only text markup in the ads seen, but the button is a surer end than the
# block's first closing div.
_HITACHI_ENERGY_AD_END = 'data-dm="button.apply-now"'
_WORKDAY_REQUISITION_RE = re.compile(r"_(R\d+)(?:[/?]|$)")


def _hitachi_energy_ad(page_html: str) -> str:
    """The ad's HTML from a posting page, or "" when the block isn't there."""
    start = page_html.find(_HITACHI_ENERGY_AD_START)
    if start < 0:
        return ""
    start += len(_HITACHI_ENERGY_AD_START)
    end = page_html.find(_HITACHI_ENERGY_AD_END, start)
    if end >= 0:
        # Back to the start of the button's own tag.
        end = page_html.rfind("<", start, end)
    else:
        end = page_html.find("</div>", start)
    return page_html[start:end] if end >= 0 else page_html[start:]


def _hitachi_energy_location(item: dict) -> str | None:
    """Every location the posting is open in, "Zurich, Zurich, Switzerland;
    Baden, Aargau, Switzerland". The list gives them one per line, each ending
    in a semicolon."""
    parts = [p.strip() for p in (item.get("location") or "").split(";")]
    return "; ".join(p for p in parts if p) or item.get("primaryLocation") or None


def _fetch_hitachi_energy(
    company_name: str,
    slug: str,
    client: httpx.Client,
    known: KnownPostings = _NOTHING_KNOWN,
    market: Market = CH,
) -> list[RawPosting]:
    # The slug is the site's host: "www.hitachienergy.com".
    host = slug.strip().strip("/")
    if not host or "/" in host or ":" in host:
        raise ValueError(f"Hitachi Energy slug must be the site's host, got {slug!r}")
    list_url = f"https://{host}/{_HITACHI_ENERGY_LIST_PATH}"
    items: list[dict] = []
    for _ in range(_HITACHI_ENERGY_MAX_PAGES):
        offset = len(items)
        resp = client.get(
            list_url,
            params={"location": market.country, "offset": offset, "calculatedOffset": offset},
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("Hitachi Energy's job list answered without items; check the endpoint")
        page = data["items"]
        items.extend(page)
        if not page or not data.get("loadMore") or len(items) >= (data.get("totalNumber") or 0):
            break
    else:
        raise ValueError(
            f"Hitachi Energy's job list runs past {_HITACHI_ENERGY_MAX_PAGES} pages; "
            "check the country filter"
        )
    postings: list[RawPosting] = []
    seen: set[str] = set()
    for item in items:
        url = item.get("url") or ""
        if url.startswith("/"):
            url = f"https://{host}{url}"
        location = _hitachi_energy_location(item)
        # The endpoint filters by country; this only guards against the filter
        # being ignored, which would otherwise bring in every country's postings.
        if not url or url in seen or not market.mentions_country(location or ""):
            continue
        seen.add(url)
        title = html.unescape(item.get("title") or "")
        if known.exact(url):
            postings.append(_listing_only("hitachi_energy", url, title, company_name, location))
            continue
        try:
            page = client.get(url)
            page.raise_for_status()
        except httpx.HTTPError as exc:
            _raise_if_challenged(exc)
            # Closed between the listing call and this one.
            logger.info("Skipping unavailable %s posting %s: %s", company_name, url, exc)
            continue
        ad = _hitachi_energy_ad(page.text) or (_job_posting_ld(page.text) or {}).get("description") or ""
        requisition = _WORKDAY_REQUISITION_RE.search(item.get("applyNowUrl") or "")
        published = item.get("publicationDate") or ""
        postings.append(
            RawPosting(
                source="hitachi_energy",
                url=url,
                title=title,
                company=company_name,
                description=strip_html(ad),
                location=location,
                remote=parse_workplace_type(item.get("remoteType")),
                raw={
                    "id": url.rstrip("/").rsplit("/", 1)[-1],
                    "requisition": requisition.group(1) if requisition else None,
                    "date_posted": published[:10] or None,
                    "job_type": item.get("jobType"),
                    "work_arrangement": item.get("remoteType"),
                    "contract_type": item.get("contractType"),
                    "experience": item.get("experience"),
                    "job_function": item.get("jobFunction"),
                },
            )
        )
    return postings


# --- Oracle Recruiting Cloud (ELCA) -------------------------------------------


# Oracle HCM's Candidate Experience site (https://<host>/hcmUI/CandidateExperience/
# en/sites/<site>/jobs) is a single-page app over a public REST API, which is
# what it calls itself: a requisition search with title and locations, then a
# per-posting detail call carrying the description. The host serves no
# robots.txt. Verified on ELCA's site, 2026-11-09.
_ORACLE_API = "https://{host}/hcmRestApi/resources/latest"
# The search answers up to this many requisitions a call (ELCA's 60 came in one).
_ORACLE_PAGE_SIZE = 100
# A tenant this many pages deep is not one company's careers site but a misread
# slug.
_ORACLE_MAX_PAGES = 50


def _oracle_in_scope(req: dict, market: Market) -> bool:
    """Whether any of the requisition's sites is in the market's country. A
    tenant can be global (ELCA lists Swiss, Italian and US roles), and every new
    posting costs a detail request, so foreign ones are dropped before it."""
    countries = {req.get("PrimaryLocationCountry")}
    countries |= {loc.get("CountryCode") for loc in req.get("secondaryLocations") or []}
    return market.country_code in countries


def _oracle_location(req: dict) -> str | None:
    """Every site a requisition is open in, ";"-joined, as for Workday: the
    primary ("Pully, Switzerland") and its secondary sites ("Geneva, Switzerland")."""
    names = [req.get("PrimaryLocation"), *(loc.get("Name") for loc in req.get("secondaryLocations") or [])]
    return "; ".join(dict.fromkeys(n.strip() for n in names if n and n.strip())) or None


def _fetch_oracle(
    company_name: str,
    slug: str,
    client: httpx.Client,
    known: KnownPostings = _NOTHING_KNOWN,
    market: Market = CH,
) -> list[RawPosting]:
    # The slug is "host:site", read off the careers URL: ELCA's
    # https://iaaras.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs
    # gives "iaaras.fa.ocs.oraclecloud.com:CX_1".
    host, _, site = slug.partition(":")
    if not host or not site or "/" in host:
        raise ValueError(f"Oracle slug must be 'host:site', got {slug!r}")
    api = _ORACLE_API.format(host=host)
    headers = {"Accept": "application/json"}

    listed: list[dict] = []
    offset = 0
    for _ in range(_ORACLE_MAX_PAGES):
        resp = client.get(
            f"{api}/recruitingCEJobRequisitions",
            params={
                "onlyData": "true",
                "expand": "requisitionList.secondaryLocations",
                "finder": f"findReqs;siteNumber={site},limit={_ORACLE_PAGE_SIZE},"
                f"offset={offset},sortBy=POSTING_DATES_DESC",
            },
            headers=headers,
        )
        resp.raise_for_status()
        items = resp.json().get("items") or []
        search = items[0] if items else {}
        page = search.get("requisitionList") or []
        listed += page
        offset += len(page)
        if not page or offset >= search.get("TotalJobsCount", 0):
            break
    else:
        raise ValueError(f"Oracle site {slug!r} has more than {_ORACLE_MAX_PAGES} pages; check the slug")

    postings: list[RawPosting] = []
    for req in listed:
        req_id = str(req.get("Id") or "")
        if not req_id or not _oracle_in_scope(req, market):
            continue
        url = f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{req_id}"
        title = req.get("Title", "")
        location = _oracle_location(req)
        if known.exact(url):
            postings.append(_listing_only("oracle", url, title, company_name, location))
            continue
        detail = client.get(
            f"{api}/recruitingCEJobRequisitionDetails",
            params={"expand": "all", "onlyData": "true", "finder": f'ById;Id="{req_id}",siteNumber={site}'},
            headers=headers,
        )
        detail.raise_for_status()
        jobs = detail.json().get("items") or []
        if not jobs:
            # Closed between the search call and this one.
            logger.info("Skipping unavailable %s requisition %s", company_name, req_id)
            continue
        job = jobs[0]
        description = "\n\n".join(
            strip_html(job.get(key) or "")
            for key in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")
            if job.get(key)
        )
        postings.append(
            RawPosting(
                source="oracle",
                url=url,
                title=title or job.get("Title", ""),
                company=company_name,
                description=description,
                location=location,
                remote=parse_workplace_type(req.get("WorkplaceType")),
                raw={"id": req_id, "postedDate": req.get("PostedDate")},
            )
        )
    return postings


_FETCHERS = {
    "greenhouse": _fetch_greenhouse,
    "lever": _fetch_lever,
    "ashby": _fetch_ashby,
    "smartrecruiters": _fetch_smartrecruiters,
    "personio": _fetch_personio,
    "recruitee": _fetch_recruitee,
    "workable": _fetch_workable,
    "teamtailor": _fetch_teamtailor,
    "workday": _fetch_workday,
    "join": _fetch_join,
    "bamboohr": _fetch_bamboohr,
    "avature": _fetch_avature,
    "successfactors": _fetch_successfactors,
    "icims": _fetch_icims,
    "brassring": _fetch_brassring,
    "prospective": _fetch_prospective,
    "google": _fetch_google,
    "onlyfy": _fetch_onlyfy,
    "breezy": _fetch_breezy,
    "eightfold": _fetch_eightfold,
    "oracle": _fetch_oracle,
    "phenom": _fetch_phenom,
    "novartis": _fetch_novartis,
    "dynatrace": _fetch_dynatrace,
    "vontobel": _fetch_vontobel,
    "hitachi_energy": _fetch_hitachi_energy,
}


# The connectors that make one HTTP request per posting for its description,
# and so accept a KnownPostings to skip it for postings already settled. The
# others read every description off one listing call and have nothing to skip.
_SKIPS_KNOWN = frozenset(
    {
        "smartrecruiters", "workday", "bamboohr", "join", "avature",
        "successfactors", "brassring", "prospective", "onlyfy", "breezy",
        "eightfold", "oracle", "personio", "phenom", "novartis", "vontobel",
        "hitachi_energy",
    }
)

# The connectors for global boards that filter to the market's country before
# fetching, and so take the Market.
_SCOPED_TO_MARKET = frozenset(
    {
        "workday", "successfactors", "icims", "onlyfy", "google", "eightfold", "oracle",
        "phenom", "novartis", "dynatrace", "hitachi_energy",
    }
)


def is_scoped_to_market(ats: str) -> bool:
    """Whether this ATS's connector keeps only postings in the market's country,
    so everything it returns is in the market whatever its location says."""
    return ats.lower() in _SCOPED_TO_MARKET


def fetch_board(
    name: str,
    ats: str,
    slug: str,
    client: httpx.Client,
    known: KnownPostings = _NOTHING_KNOWN,
    market: Market = CH,
) -> list[RawPosting]:
    """One board's postings. Raises KeyError for an ATS with no connector, and
    whatever the connector raises (httpx.HTTPError, ValueError for a malformed
    slug) when the board can't be read."""
    ats = ats.lower()
    fetcher = _FETCHERS[ats]
    kwargs: dict = {}
    if ats in _SKIPS_KNOWN:
        kwargs["known"] = known
    if ats in _SCOPED_TO_MARKET:
        kwargs["market"] = market
    return fetcher(name, slug, client, **kwargs)


class CompanyPagesSource:
    """Fetches postings for every board selected in config/companies.yaml, as
    resolved against config/boards/ by jobradar.boards."""

    name = "company_pages"

    def __init__(
        self,
        companies: list[dict] | None,
        known: KnownPostings | None = None,
        market: Market = CH,
    ):
        """companies: list of {"name": str, "ats": <one of _FETCHERS>, "slug": str}.

        None is accepted and means no boards: it is what YAML gives for a
        `companies:` key whose every entry is commented out, which is how the
        template ships.

        known: postings already settled in the seen store, whose detail
        requests the per-posting connectors skip (see KnownPostings).

        market: the country the global boards are scoped to (_SCOPED_TO_MARKET).
        """
        self.companies = [c for c in (companies or []) if isinstance(c, dict)]
        self.known = known or _NOTHING_KNOWN
        self.market = market

    def fetch(self) -> FetchResult:
        postings: list[RawPosting] = []
        skipped: list[str] = []
        # The skipped boards Cloudflare's bot protection refused, which no
        # retry passes (see backoff.is_bot_challenge): named apart in the
        # detail so a block doesn't read as a flaky board.
        challenged: list[str] = []
        # The hosts that challenged them: run health names a refusal by host,
        # and leaves the ones the report already tells out of the email.
        challenged_hosts: list[str] = []
        # Boards whose connector raised something no board failure should: a
        # parsing bug on a shape the connector didn't expect, like Verity's
        # bare "ZH" state on 2026-12-08, which took every board down with it.
        # Skipped like any unread board, but named with the error, since a
        # code fault won't clear on the next run the way a flaky board does.
        connector_errors: dict[str, str] = {}
        # Per-company raw posting count (0 when skipped, raised, or genuinely
        # empty). Carried in meta so it lands in runs.jsonl, giving the monthly
        # health check a per-company liveness history — a board silently going
        # dry looks the same as a healthy one without it. Raw (pre-dedup,
        # pre-location-filter) is deliberate: it measures board liveness, not
        # Swiss relevance, so a board full of foreign ads still reads as alive.
        company_counts: dict[str, int] = {}
        listing_only_total = 0
        # Paced per site, and a 429/503 is retried instead of losing the board
        # to its first refusal (see backoff).
        with polite_client(_TIMEOUT) as client:
            for company in self.companies:
                name = company.get("name") or "?"
                # An entry uncommented only partly (a name with no slug, or the
                # reverse) must cost that one board, not every board: a missing
                # key used to raise KeyError here and take the whole source down.
                missing = [k for k in ("name", "ats", "slug") if not company.get(k)]
                if missing:
                    logger.warning(
                        "Skipping %s: entry in config/companies.yaml has no %s",
                        name, " or ".join(missing),
                    )
                    skipped.append(name)
                    company_counts[name] = 0
                    continue
                ats = str(company.get("ats", "")).lower()
                fetcher = _FETCHERS.get(ats)
                if fetcher is None:
                    logger.warning(
                        "Skipping %s: unsupported ATS %r (supported: %s)",
                        name,
                        ats,
                        ", ".join(_FETCHERS),
                    )
                    skipped.append(name)
                    company_counts[name] = 0
                    continue
                try:
                    found = fetch_board(
                        company["name"], ats, company["slug"], client,
                        known=self.known, market=self.market,
                    )
                except (httpx.HTTPError, ValueError) as exc:
                    # ValueError covers a malformed connector-specific slug (e.g.
                    # a Workday "tenant:host:site") — skip that one company, don't
                    # crash the whole run.
                    if isinstance(exc, httpx.HTTPStatusError) and is_bot_challenge(exc.response):
                        logger.warning(
                            "Skipping %s (%s): blocked by a Cloudflare bot challenge (%d)",
                            name, ats, exc.response.status_code,
                        )
                        challenged.append(name)
                        host = exc.request.url.host
                        if host not in challenged_hosts:
                            challenged_hosts.append(host)
                    else:
                        logger.warning("Skipping %s (%s): %s", name, ats, exc)
                    skipped.append(name)
                    company_counts[name] = 0
                    continue
                except Exception as exc:  # noqa: BLE001 - one board's fault shouldn't cost the rest
                    # ERROR with the traceback: this is a fault to fix, and run
                    # health flags (and emails) it the first run it appears.
                    logger.error(
                        "Skipping %s (%s): the connector failed: %s: %s",
                        name, ats, type(exc).__name__, exc,
                        exc_info=True,
                    )
                    connector_errors[name] = f"{type(exc).__name__}: {exc}"
                    skipped.append(name)
                    company_counts[name] = 0
                    continue
                postings.extend(found)
                company_counts[name] = len(found)
                listing_only = sum(1 for p in found if p.raw.get(LISTING_ONLY))
                if listing_only:
                    listing_only_total += listing_only
                    logger.info(
                        "%s: %d of %d postings already seen, detail requests skipped",
                        name, listing_only, len(found),
                    )
        detail = (
            f"{len(skipped)} of {len(self.companies)} companies skipped: {', '.join(skipped)}"
            if skipped
            else ""
        )
        if challenged:
            detail += f"; blocked by a Cloudflare bot challenge: {', '.join(challenged)}"
        if connector_errors:
            detail += f"; connector failed: {', '.join(connector_errors)}"
        # A flaky board or two doesn't invalidate the source, but a large share
        # failing does: the result is then materially incomplete, and reporting
        # ok would pass it off as a quiet day. This used to degrade only when
        # EVERY company failed — which is how 26 of 76 companies could 422 on
        # every run for weeks without the report ever saying so.
        ok = not (
            self.companies
            and len(skipped) / len(self.companies) >= _DEGRADED_SKIP_FRACTION
        )
        return FetchResult(
            self.name,
            postings,
            ok=ok,
            detail=detail,
            # listing_only lands in runs.jsonl, so the saving is measurable run
            # over run rather than only visible in one log.
            meta={
                "company_counts": company_counts,
                "listing_only": listing_only_total,
                "bot_challenged": challenged,
                "bot_challenged_hosts": challenged_hosts,
                # Board name -> the exception its connector raised.
                "connector_errors": connector_errors,
                # Every board skipped, for whatever reason: the report says
                # how many boards went unread when that degrades the run.
                "skipped": skipped,
            },
        )
