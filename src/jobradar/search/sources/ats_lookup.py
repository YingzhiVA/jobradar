"""Read a web-search lead back from its employer's ATS board.

web_search hands over what the model wrote from a search result: a title, a
link and a snippet. Where the role is and whether it is remote rarely survive
that. Fundamental's "Product Manager - Data Science" (2026-12-07) came through
as a jobs.ashbyhq.com link with no location at all, so the hard filter dropped
it, while Ashby's own board said plainly "Europe", Remote. Its description
never mentions either, so the gap-fill had nothing to read them from.

When a lead's link is a posting on an ATS whose public board this project
already reads (Ashby, Lever, Greenhouse), the board is fetched with the same
connector company_pages uses, and the lead takes the posting's own title,
description, location and remote flag. One fetch per board, however many of
its postings the search found.

A lead the board does not list is left as it is, for the liveness check to
judge: Ashby keeps unlisted postings off its board API although their pages
are live, so absence alone is no proof the role closed.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

import httpx

from .backoff import polite_client
from .base import LIVENESS_LISTED, RawPosting
from .company_pages import fetch_board

logger = logging.getLogger(__name__)

_TIMEOUT = 15.0

# Posting URL path on each host -> (ats, board slug, posting id).
# jobs.ashbyhq.com/<slug>/<uuid>[/application]
# jobs.lever.co/<slug>/<uuid>[/apply]
# boards.greenhouse.io/<slug>/jobs/<id>, job-boards.greenhouse.io/... the same
# The EU hosts (jobs.eu.lever.co, job-boards.eu.greenhouse.io) are left out:
# their boards live behind other API hosts the connectors don't call.
_POSTING_PATHS: dict[str, tuple[str, re.Pattern]] = {
    "jobs.ashbyhq.com": ("ashby", re.compile(r"^/([^/]+)/([0-9a-f-]{36})(?:/|$)", re.I)),
    "jobs.lever.co": ("lever", re.compile(r"^/([^/]+)/([0-9a-f-]{36})(?:/|$)", re.I)),
    "boards.greenhouse.io": ("greenhouse", re.compile(r"^/([^/]+)/jobs/(\d+)(?:/|$)")),
    "job-boards.greenhouse.io": ("greenhouse", re.compile(r"^/([^/]+)/jobs/(\d+)(?:/|$)")),
}


def posting_ref(url: str) -> tuple[str, str, str] | None:
    """(ats, board slug, posting id) for a posting URL on a board we can read,
    else None. Slug and id are lower-cased, as the boards compare them."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    known = _POSTING_PATHS.get(host)
    if not known:
        return None
    ats, pattern = known
    m = pattern.match(parts.path)
    if not m:
        return None
    return ats, m.group(1).lower(), m.group(2).lower()


def _board_id(posting: RawPosting) -> str:
    """The posting id a connector's RawPosting carries in `raw` (the board's own
    job object): Ashby's and Lever's uuid, Greenhouse's number."""
    value = posting.raw.get("id") if isinstance(posting.raw, dict) else None
    return str(value).lower() if value is not None else ""


def _merge(lead: RawPosting, listed: RawPosting, ats: str, slug: str) -> RawPosting:
    """The lead, with everything the board knows better taken from the board.

    The URL becomes the board's own, so the lead hashes to the same id as the
    posting a company_pages scan of the same board produces. The company name
    stays the lead's: the connector only echoes back the name it was given.
    """
    return RawPosting(
        source=lead.source,
        url=listed.url or lead.url,
        title=listed.title or lead.title,
        company=lead.company,
        description=listed.description or lead.description,
        location=listed.location or lead.location,
        remote=listed.remote if listed.remote is not None else lead.remote,
        raw={**lead.raw, "ats_board": {"ats": ats, "slug": slug}},
        liveness=LIVENESS_LISTED,
        corroboration=lead.corroboration,
    )


def from_board(posting: RawPosting) -> bool:
    """Whether read_from_boards replaced this lead with its board version."""
    return isinstance(posting.raw, dict) and "ats_board" in posting.raw


def read_from_boards(
    leads: list[RawPosting], *, client: httpx.Client | None = None
) -> tuple[list[RawPosting], int]:
    """The leads in their order, each one an ATS board lists replaced by its
    board version (see _merge), and how many were. A board that can't be read
    leaves its leads untouched; this never drops a lead.

    Pass a client for testing; otherwise one is created with polite defaults.
    """
    refs = {i: posting_ref(p.url) for i, p in enumerate(leads)}
    boards = {(ref[0], ref[1]) for ref in refs.values() if ref}
    if not boards:
        return list(leads), 0

    own_client = client is None
    client = client or polite_client(_TIMEOUT)
    listed: dict[tuple[str, str], dict[str, RawPosting]] = {}
    try:
        for ats, slug in sorted(boards):
            try:
                postings = fetch_board(slug, ats, slug, client)
            except Exception as exc:  # noqa: BLE001 - one unreadable board keeps its leads as they are
                logger.warning("web_search: could not read %s board %s: %s", ats, slug, exc)
                continue
            listed[(ats, slug)] = {_board_id(p): p for p in postings if _board_id(p)}
    finally:
        if own_client:
            client.close()

    out: list[RawPosting] = []
    read = 0
    for i, lead in enumerate(leads):
        ref = refs[i]
        board = listed.get((ref[0], ref[1])) if ref else None
        match = board.get(ref[2]) if board is not None else None
        if match is None:
            if board is not None:
                logger.info("web_search lead not on its %s board: %s — %s", ref[0], lead.title, lead.url)
            out.append(lead)
            continue
        out.append(_merge(lead, match, ref[0], ref[1]))
        read += 1
        logger.info(
            "web_search lead read from its %s board: %s — location %r, remote %s",
            ref[0], match.title, match.location, match.remote,
        )
    return out, read
