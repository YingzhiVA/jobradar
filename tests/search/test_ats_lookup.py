import httpx
import pytest

from jobradar.search.sources.ats_lookup import from_board, posting_ref, read_from_boards
from jobradar.search.sources.base import LIVENESS_LISTED, RawPosting

_FUNDAMENTAL_ID = "c6e4a9a3-9f9c-4089-ad4b-9f82e9af2e28"
_FUNDAMENTAL_URL = f"https://jobs.ashbyhq.com/fundamental/{_FUNDAMENTAL_ID}"

# Fundamental's Ashby board on 2026-12-07, cut to the one posting and the
# fields the connector reads. The description says nothing about where.
_FUNDAMENTAL_BOARD = {
    "jobs": [
        {
            "id": _FUNDAMENTAL_ID,
            "title": "Product Manager - Data Science",
            "location": "Europe",
            "secondaryLocations": [],
            "isRemote": True,
            "workplaceType": "Remote",
            "address": {"postalAddress": {"addressCountry": "", "addressLocality": "United States"}},
            "jobUrl": _FUNDAMENTAL_URL,
            "descriptionPlain": "ABOUT FUNDAMENTAL\n\nOwn the roadmap for NEXUS.",
        }
    ]
}


def _lead(url: str, title: str = "Product Manager - Data Science", company: str = "Fundamental"):
    return RawPosting(
        source="web_search", url=url, title=title, company=company,
        description="snippet", location=None, raw={"url": url},
    )


def _client(boards: dict[str, object], calls: list[str] | None = None) -> httpx.Client:
    """Answers each board API URL from `boards`; anything else is a 404. An
    Exception value is raised instead, as a connection failure would be."""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if calls is not None:
            calls.append(url)
        for prefix, body in boards.items():
            if url.startswith(prefix):
                if isinstance(body, Exception):
                    raise body
                return httpx.Response(200, json=body)
        return httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "url, ref",
    [
        (_FUNDAMENTAL_URL, ("ashby", "fundamental", _FUNDAMENTAL_ID)),
        (_FUNDAMENTAL_URL + "/application", ("ashby", "fundamental", _FUNDAMENTAL_ID)),
        (
            "https://jobs.lever.co/Acme/1b2c3d4e-0000-4000-8000-123456789abc/apply",
            ("lever", "acme", "1b2c3d4e-0000-4000-8000-123456789abc"),
        ),
        ("https://boards.greenhouse.io/acme/jobs/4012345", ("greenhouse", "acme", "4012345")),
        ("https://job-boards.greenhouse.io/acme/jobs/4012345?gh_src=x", ("greenhouse", "acme", "4012345")),
    ],
)
def test_posting_ref_reads_board_and_posting(url, ref):
    assert posting_ref(url) == ref


@pytest.mark.parametrize(
    "url",
    [
        # The employer's own page for the same posting: no board slug in it.
        f"https://fundamental.tech/careers/job?id={_FUNDAMENTAL_ID}&ashby_jid={_FUNDAMENTAL_ID}",
        "https://jobs.ashbyhq.com/fundamental",
        "https://jobs.eu.lever.co/acme/1b2c3d4e-0000-4000-8000-123456789abc",
        "https://boards.greenhouse.io/acme",
        "https://www.acme.ch/jobs/senior-product-manager",
    ],
)
def test_posting_ref_ignores_what_it_cannot_read(url):
    assert posting_ref(url) is None


def test_a_listed_lead_takes_the_boards_location_and_remote_flag():
    # The 2026-12-07 drop: the lead came with no location; the board says
    # "Europe", Remote.
    [read], count = read_from_boards(
        [_lead(_FUNDAMENTAL_URL)],
        client=_client({"https://api.ashbyhq.com/posting-api/job-board/fundamental": _FUNDAMENTAL_BOARD}),
    )
    assert count == 1
    assert read.location == "Europe"
    assert read.remote is True
    assert read.description.startswith("ABOUT FUNDAMENTAL")
    assert read.source == "web_search"
    assert read.company == "Fundamental"
    assert read.liveness == LIVENESS_LISTED
    assert from_board(read)


def test_the_board_url_replaces_the_leads():
    # /application on the lead; the board's jobUrl is the posting's own page,
    # which is also what a company_pages scan of the board would hash.
    [read], _ = read_from_boards(
        [_lead(_FUNDAMENTAL_URL + "/application")],
        client=_client({"https://api.ashbyhq.com/posting-api/job-board/fundamental": _FUNDAMENTAL_BOARD}),
    )
    assert read.url == _FUNDAMENTAL_URL


def test_a_lead_its_board_does_not_list_is_kept_as_it_was():
    lead = _lead("https://jobs.ashbyhq.com/fundamental/00000000-0000-4000-8000-000000000000")
    [kept], count = read_from_boards(
        [lead],
        client=_client({"https://api.ashbyhq.com/posting-api/job-board/fundamental": _FUNDAMENTAL_BOARD}),
    )
    assert count == 0
    assert kept is lead
    assert not from_board(kept)


def test_an_unreadable_board_keeps_its_leads():
    lead = _lead(_FUNDAMENTAL_URL)
    [kept], count = read_from_boards(
        [lead],
        client=_client({"https://api.ashbyhq.com/": httpx.ConnectError("down")}),
    )
    assert count == 0
    assert kept is lead


def test_one_fetch_per_board_and_order_kept():
    other_id = "11111111-1111-4111-8111-111111111111"
    board = {"jobs": [*_FUNDAMENTAL_BOARD["jobs"], {**_FUNDAMENTAL_BOARD["jobs"][0], "id": other_id,
             "title": "Second", "jobUrl": f"https://jobs.ashbyhq.com/fundamental/{other_id}"}]}
    plain = _lead("https://www.acme.ch/jobs/pm", title="Elsewhere", company="Acme")
    calls: list[str] = []
    out, count = read_from_boards(
        [_lead(_FUNDAMENTAL_URL), plain, _lead(f"https://jobs.ashbyhq.com/fundamental/{other_id}")],
        client=_client({"https://api.ashbyhq.com/posting-api/job-board/fundamental": board}, calls),
    )
    assert count == 2
    assert [p.title for p in out] == ["Product Manager - Data Science", "Elsewhere", "Second"]
    assert out[1] is plain
    assert len(calls) == 1


def test_greenhouse_matches_on_its_numeric_id():
    board = {"jobs": [{"id": 4012345, "title": "PM", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/4012345",
                       "content": "&lt;p&gt;Body&lt;/p&gt;", "location": {"name": "Remote - Europe"}}]}
    [read], count = read_from_boards(
        [_lead("https://boards.greenhouse.io/acme/jobs/4012345", title="PM", company="Acme")],
        client=_client({"https://boards-api.greenhouse.io/v1/boards/acme/jobs": board}),
    )
    assert count == 1
    assert read.location == "Remote - Europe"


def test_no_board_links_makes_no_request():
    calls: list[str] = []
    out, count = read_from_boards([_lead("https://www.acme.ch/jobs/pm")], client=_client({}, calls))
    assert count == 0 and calls == []
    assert len(out) == 1
