import json
import logging
from dataclasses import replace

import httpx
import pytest

from jobradar.markets import CH
from jobradar.search.sources.base import RawPosting
from jobradar.search.sources.company_pages import (
    _FETCHERS,
    LISTING_ONLY,
    CompanyPagesSource,
    KnownPostings,
    _fetch_ashby,
    _fetch_avature,
    _fetch_bamboohr,
    _fetch_brassring,
    _fetch_breezy,
    _fetch_eightfold,
    _fetch_google,
    _fetch_icims,
    _fetch_join,
    _fetch_lever,
    _fetch_onlyfy,
    _fetch_personio,
    _fetch_prospective,
    _fetch_recruitee,
    _fetch_smartrecruiters,
    _fetch_successfactors,
    _fetch_teamtailor,
    _fetch_workable,
    _fetch_workday,
    _workday_location_facets,
    parse_join_company,
    _fetch_oracle,
    _fetch_phenom,
    _fetch_novartis,
    _fetch_dynatrace,
    _fetch_vontobel,
    _fetch_hitachi_energy,
    is_scoped_to_market,
    _raise_if_challenged,
    LISTING_ROWS_ONLY,
)


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=None)

    def json(self):
        return self._payload


class _SRClient:
    """Fake httpx client for the SmartRecruiters list+detail call pattern.

    A call with `params` is the (paginated) list endpoint; a call without is a
    per-posting detail fetch, keyed by the id at the end of the URL.
    """

    def __init__(self, pages: dict[int, dict], details: dict[str, dict]):
        self._pages = pages  # offset -> list page payload
        self._details = details  # posting id -> detail payload
        self.list_calls = 0
        self.detail_calls = 0

    def get(self, url, params=None):
        if params is not None:
            self.list_calls += 1
            return _Resp(self._pages[params["offset"]])
        self.detail_calls += 1
        posting_id = url.rsplit("/", 1)[1]
        return _Resp(self._details[posting_id])


def _detail(name, *, city, country, desc, url):
    return {
        "name": name,
        "company": {"name": "Acme"},
        "location": {"fullLocation": f"{city}, , {country}"},
        "postingUrl": url,
        "jobAd": {
            "sections": {
                "jobDescription": {"title": "Job Description", "text": f"<p>{desc}</p>"},
                "qualifications": {"title": "Qualifications", "text": "<ul><li>SQL</li></ul>"},
            }
        },
    }


def test_smartrecruiters_fetches_list_and_details():
    pages = {
        0: {
            "totalFound": 2,
            "content": [
                {"id": "1", "name": "PM Zurich", "location": {"fullLocation": "Zurich, , Switzerland"}},
                {"id": "2", "name": "PM Remote", "location": {"fullLocation": "Berlin, , Germany"}},
            ],
        }
    }
    details = {
        "1": _detail("PM Zurich", city="Zurich", country="Switzerland", desc="Own the roadmap",
                     url="https://jobs.smartrecruiters.com/Acme/1-pm-zurich"),
        "2": _detail("PM Remote", city="Berlin", country="Germany", desc="Growth PM",
                     url="https://jobs.smartrecruiters.com/Acme/2-pm-remote"),
    }
    client = _SRClient(pages, details)

    postings = _fetch_smartrecruiters("Acme", "acme", client)

    assert client.list_calls == 1  # single page -> loop stops after offset>=totalFound
    assert client.detail_calls == 2
    assert [p.title for p in postings] == ["PM Zurich", "PM Remote"]
    assert postings[0].source == "smartrecruiters"
    assert postings[0].company == "Acme"
    assert postings[0].url == "https://jobs.smartrecruiters.com/Acme/1-pm-zurich"
    assert postings[0].location == "Zurich, , Switzerland"
    # description joins job description + qualifications, HTML stripped
    assert "Own the roadmap" in postings[0].description
    assert "SQL" in postings[0].description
    assert "<p>" not in postings[0].description


def test_smartrecruiters_paginates():
    pages = {
        0: {"totalFound": 3, "content": [{"id": "1", "name": "A"}, {"id": "2", "name": "B"}]},
        2: {"totalFound": 3, "content": [{"id": "3", "name": "C"}]},
    }
    details = {
        i: _detail(i, city="Zug", country="Switzerland", desc="d", url=f"https://x/{i}")
        for i in ("1", "2", "3")
    }
    client = _SRClient(pages, details)

    postings = _fetch_smartrecruiters("Acme", "acme", client)

    assert client.list_calls == 2  # two pages fetched
    assert [p.title for p in postings] == ["A", "B", "C"]


def test_smartrecruiters_empty_board():
    client = _SRClient({0: {"totalFound": 0, "content": []}}, {})
    assert _fetch_smartrecruiters("Acme", "acme", client) == []
    assert client.detail_calls == 0


# --- Personio ---

_PERSONIO_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<workzag-jobs>
  <position>
    <id>123</id>
    <office>Zurich</office>
    <department>Product</department>
    <name>Product Manager</name>
    <jobDescriptions>
      <jobDescription><name>Tasks</name><value>&lt;p&gt;Own the roadmap&lt;/p&gt;</value></jobDescription>
      <jobDescription><name>Profile</name><value>&lt;ul&gt;&lt;li&gt;SQL&lt;/li&gt;&lt;/ul&gt;</value></jobDescription>
    </jobDescriptions>
    <employmentType>permanent</employmentType>
    <schedule>full-time</schedule>
  </position>
  <position>
    <id>456</id>
    <office>Remote</office>
    <name>Data Analyst</name>
    <jobDescriptions>
      <jobDescription><name>Tasks</name><value>Analyze data</value></jobDescription>
    </jobDescriptions>
  </position>
</workzag-jobs>
"""


class _XMLResp:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        pass


class _PersonioClient:
    """Serves job pages ("/job/" URLs) from `pages` (url -> HTML; a missing
    page answers 404) and the feed for any other URL, so the Google tests can
    use it too. `url` is the first URL requested, `urls` all of them."""

    def __init__(self, content, pages=None):
        self._content = content
        self._pages = pages or {}
        self.url = None
        self.urls: list[str] = []

    def get(self, url, follow_redirects=False):
        self.url = self.url or url
        self.urls.append(url)
        if "/job/" not in url:
            return _XMLResp(self._content)
        page = self._pages.get(url)
        return _HtmlResp(page) if page is not None else _HtmlResp("", status=404)


def test_personio_parses_positions():
    client = _PersonioClient(_PERSONIO_XML)
    postings = _fetch_personio("Planted", "planted", client)

    assert client.url == "https://planted.jobs.personio.de/xml"
    assert [p.title for p in postings] == ["Product Manager", "Data Analyst"]
    p = postings[0]
    assert p.source == "personio"
    assert p.url == "https://planted.jobs.personio.de/job/123"
    assert p.company == "Planted"
    assert p.location == "Zurich"
    # description joins all jobDescription values with HTML stripped
    assert "Own the roadmap" in p.description
    assert "SQL" in p.description
    assert "<p>" not in p.description and "&lt;" not in p.description


_PERSONIO_NO_DESCRIPTION_XML = b"""<workzag-jobs>
  <position><id>2885065</id><office>Zurich</office><name>Account Executive</name></position>
</workzag-jobs>"""
_PERSONIO_JOB_URL = "https://legartis.jobs.personio.de/job/2885065"


def _personio_job_page(description):
    ld = json.dumps({"@context": "https://schema.org/", "@type": "JobPosting",
                     "title": "Account Executive", "description": description})
    return f'<html><head><script type="application/ld+json">{ld}</script></head><body>…</body></html>'


def test_personio_reads_the_job_page_when_the_feed_has_no_description():
    # Legartis's feed, 2026-11-26: positions without <jobDescriptions>.
    page = _personio_job_page("<h1>Description</h1><p>Sell legal AI to Swiss enterprises.</p>")
    client = _PersonioClient(_PERSONIO_NO_DESCRIPTION_XML, {_PERSONIO_JOB_URL: page})
    [posting] = _fetch_personio("Legartis", "legartis", client)
    assert posting.description == "Description Sell legal AI to Swiss enterprises."
    assert client.urls == ["https://legartis.jobs.personio.de/xml", _PERSONIO_JOB_URL]
    assert LISTING_ONLY not in posting.raw


def test_personio_does_not_fetch_the_page_of_a_settled_posting():
    client = _PersonioClient(_PERSONIO_NO_DESCRIPTION_XML)
    [posting] = _fetch_personio(
        "Legartis", "legartis", client, known=KnownPostings([_PERSONIO_JOB_URL])
    )
    assert client.urls == ["https://legartis.jobs.personio.de/xml"]
    assert posting.description == "" and posting.raw[LISTING_ONLY] is True


def test_personio_keeps_the_posting_when_its_page_fails_or_has_no_description():
    for pages in ({}, {_PERSONIO_JOB_URL: "<html><body>No JSON-LD</body></html>"}):
        client = _PersonioClient(_PERSONIO_NO_DESCRIPTION_XML, pages)
        [posting] = _fetch_personio("Legartis", "legartis", client)
        assert posting.title == "Account Executive" and posting.description == ""


def test_personio_makes_no_page_request_when_the_feed_has_descriptions():
    client = _PersonioClient(_PERSONIO_XML)
    _fetch_personio("Planted", "planted", client)
    assert client.urls == ["https://planted.jobs.personio.de/xml"]


def test_personio_empty_feed():
    assert _fetch_personio("Acme", "acme", _PersonioClient(b"<workzag-jobs></workzag-jobs>")) == []


def test_personio_skips_position_without_id():
    xml = b"<workzag-jobs><position><name>No ID</name></position></workzag-jobs>"
    assert _fetch_personio("Acme", "acme", _PersonioClient(xml)) == []


# --- Recruitee ---


class _JsonClient:
    def __init__(self, payload):
        self._payload = payload
        self.url = None

    def get(self, url):
        self.url = url
        return _Resp(self._payload)


def test_recruitee_parses_published_offers():
    payload = {
        "offers": [
            {
                "title": "Lead Engineer",
                "careers_url": "https://acme.recruitee.com/o/lead-engineer",
                "location": "Zurich, Switzerland",
                "city": "Zurich",
                "country": "Switzerland",
                "department": "Engineering",
                "description": "<p>Build things</p>",
                "requirements": "<ul><li>Python</li></ul>",
                "status": "published",
                "id": 42,
                "company_name": "Acme",
            },
            {"title": "Draft role", "status": "draft", "careers_url": "x"},  # skipped
        ]
    }
    client = _JsonClient(payload)
    postings = _fetch_recruitee("Acme", "acme", client)

    assert client.url == "https://acme.recruitee.com/api/offers/"
    assert len(postings) == 1  # the draft is skipped
    p = postings[0]
    assert p.source == "recruitee"
    assert p.url == "https://acme.recruitee.com/o/lead-engineer"
    assert p.title == "Lead Engineer"
    assert p.company == "Acme"
    assert p.location == "Zurich, Switzerland"
    assert "Build things" in p.description and "Python" in p.description
    assert "<p>" not in p.description


def test_recruitee_empty_board():
    assert _fetch_recruitee("Acme", "acme", _JsonClient({"offers": []})) == []


# --- Workable ---


def test_workable_parses_jobs():
    payload = {
        "name": "Acme",
        "jobs": [
            {
                "title": "Product Manager",
                "url": "https://apply.workable.com/j/ABC",
                "city": "Zurich",
                "country": "Switzerland",
                "department": "Product",
                "description": "<p>Lead the roadmap</p>",
                "telecommuting": False,
                "shortcode": "ABC",
            },
            {
                "title": "Remote Engineer",
                "url": "https://apply.workable.com/j/DEF",
                "city": "",
                "state": "",
                "country": "",
                "telecommuting": True,
                "description": "<p>x</p>",
            },
        ],
    }
    client = _JsonClient(payload)
    postings = _fetch_workable("Acme", "acme", client)

    assert client.url == "https://apply.workable.com/api/v1/widget/accounts/acme?details=true"
    assert len(postings) == 2
    assert postings[0].source == "workable"
    assert postings[0].url == "https://apply.workable.com/j/ABC"
    assert postings[0].location == "Zurich, Switzerland"
    assert "Lead the roadmap" in postings[0].description and "<p>" not in postings[0].description
    assert postings[1].location == "Remote"  # telecommuting with no city
    # telecommuting is the board's own remote flag; False leaves it to the
    # text heuristic.
    assert postings[1].remote is True and postings[0].remote is None


def test_workable_empty_account():
    assert _fetch_workable("Acme", "acme", _JsonClient({"name": "Acme", "jobs": []})) == []


# --- Teamtailor ---


def test_teamtailor_parses_feed():
    payload = {
        "items": [
            {
                "title": "Product Manager",
                "url": "https://acme.teamtailor.com/jobs/1-product-manager",
                "content_html": "<p>Own the roadmap</p>",
                "id": "uuid-1",
                "date_published": "2026-06-01T10:00:00+02:00",
                "_jobposting": {
                    "jobLocation": [
                        {"address": {"addressLocality": "Zürich", "addressRegion": "Switzerland", "addressCountry": "CH"}}
                    ],
                    "hiringOrganization": {"name": "Acme"},
                },
            }
        ]
    }
    client = _JsonClient(payload)
    postings = _fetch_teamtailor("Acme", "acme", client)

    assert client.url == "https://acme.teamtailor.com/jobs.json"
    assert len(postings) == 1
    p = postings[0]
    assert p.source == "teamtailor"
    assert p.url == "https://acme.teamtailor.com/jobs/1-product-manager"
    assert p.title == "Product Manager"
    assert p.location == "Zürich, Switzerland"  # locality + region (not the CH code)
    assert "Own the roadmap" in p.description and "<p>" not in p.description


def test_teamtailor_handles_missing_location():
    payload = {"items": [{"title": "Remote Role", "url": "u", "content_html": "x", "_jobposting": {}}]}
    postings = _fetch_teamtailor("Acme", "acme", _JsonClient(payload))
    assert postings[0].location is None


def test_teamtailor_empty_feed():
    assert _fetch_teamtailor("Acme", "acme", _JsonClient({"items": []})) == []


# --- Workday ---

# Switzerland + Germany nested under locationMainGroup -> locationCountry, exactly
# like the live Novartis facet tree.
_WD_FACETS_CH = [
    {
        "facetParameter": "locationMainGroup",
        "values": [
            {
                "facetParameter": "locationCountry",
                "descriptor": "Country",
                "values": [
                    {"descriptor": "Switzerland", "id": "CH1", "count": 2},
                    {"descriptor": "Germany", "id": "DE1", "count": 5},
                ],
            }
        ],
    }
]


def _wd_detail(*, title, desc, location, url, req="REQ-1"):
    return {
        "jobPostingInfo": {
            "title": title,
            "jobDescription": f"<p>{desc}</p>",
            "location": location,
            "externalUrl": url,
            "jobReqId": req,
            "timeType": "Full time",
            "country": {"descriptor": "Switzerland", "id": "CH1"},
        }
    }


class _WorkdayClient:
    """Fake for the Workday probe(POST) + paginated list(POST) + detail(GET) flow.

    A POST with empty appliedFacets is the facet-discovery probe; a POST with
    facets is a (paginated) list call keyed by offset; a GET is a per-posting
    detail call matched by the externalPath suffix of the URL.
    """

    def __init__(self, facets, pages, details, board_total=0):
        self._facets = facets
        self._pages = pages  # offset -> {"total": n, "jobPostings": [...]}
        self._details = details  # externalPath -> detail payload
        # Board-wide posting count the probe reports, i.e. before any location
        # scoping — only the unscopable-board size guard reads it.
        self._board_total = board_total
        self.applied = []
        self.list_calls = 0
        self.detail_calls = 0

    def post(self, url, json):
        # The connector's discovery probe uses limit=1; paginated list calls use
        # the full page size. (Don't key on appliedFacets — a single-country board
        # paginates with an empty {} facet, same as the probe.)
        if json.get("limit") == 1:
            return _Resp({"facets": self._facets, "total": self._board_total})
        self.applied.append(json["appliedFacets"])
        self.list_calls += 1
        return _Resp(self._pages[json["offset"]])

    def get(self, url):
        self.detail_calls += 1
        for path, payload in self._details.items():
            if url.endswith(path):
                # A payload may be a pre-built _Resp (e.g. a 403 for a closed
                # posting) or a plain detail dict to wrap in a 200.
                return payload if isinstance(payload, _Resp) else _Resp(payload)
        raise KeyError(url)


def test_workday_filters_to_switzerland_and_fetches_details():
    pages = {
        0: {
            "total": 2,
            "jobPostings": [
                {"externalPath": "/job/Basel-City/PM_REQ-1", "title": "PM", "locationsText": "Basel (City)"},
                {"externalPath": "/job/Zurich/Eng_REQ-2", "title": "Eng", "locationsText": "Zurich"},
            ],
        }
    }
    details = {
        "/job/Basel-City/PM_REQ-1": _wd_detail(
            title="Product Manager", desc="Own the roadmap", location="Basel (City)",
            url="https://novartis.wd3.myworkdayjobs.com/Novartis_Careers/job/Basel-City/PM_REQ-1",
        ),
        "/job/Zurich/Eng_REQ-2": _wd_detail(
            title="Engineer", desc="Build things", location="Zurich",
            url="https://novartis.wd3.myworkdayjobs.com/Novartis_Careers/job/Zurich/Eng_REQ-2",
        ),
    }
    client = _WorkdayClient(_WD_FACETS_CH, pages, details)

    postings = _fetch_workday("Novartis", "novartis:wd3:Novartis_Careers", client)

    # Switzerland facet discovered and applied server-side (not Germany).
    assert client.applied == [{"locationCountry": ["CH1"]}]
    assert client.list_calls == 1
    assert client.detail_calls == 2
    p = postings[0]
    assert p.source == "workday"
    assert p.company == "Novartis"
    assert p.title == "Product Manager"  # detail title preferred over list title
    assert p.location == "Basel (City)"
    assert p.url == "https://novartis.wd3.myworkdayjobs.com/Novartis_Careers/job/Basel-City/PM_REQ-1"
    assert "Own the roadmap" in p.description and "<p>" not in p.description
    assert p.raw["jobReqId"] == "REQ-1" and p.raw["country"] == "Switzerland"


def test_workday_paginates():
    pages = {
        0: {"total": 3, "jobPostings": [
            {"externalPath": "/job/a", "title": "A"}, {"externalPath": "/job/b", "title": "B"}]},
        2: {"total": 3, "jobPostings": [{"externalPath": "/job/c", "title": "C"}]},
    }
    details = {
        f"/job/{i}": _wd_detail(title=i.upper(), desc="d", location="Basel",
                                url=f"https://x.wd3.myworkdayjobs.com/S/job/{i}")
        for i in ("a", "b", "c")
    }
    # page size is 20, so this exercises the offset>=total stop, not a full page.
    client = _WorkdayClient(_WD_FACETS_CH, pages, details)

    postings = _fetch_workday("Acme", "acme:wd3:S", client)

    assert client.list_calls == 2  # two pages fetched
    assert [p.title for p in postings] == ["A", "B", "C"]


def test_workday_no_target_country_returns_empty():
    # Multinational board (has a locationCountry facet) but no Swiss roles.
    facets_de = [
        {"facetParameter": "locationMainGroup", "values": [
            {"facetParameter": "locationCountry", "descriptor": "Country", "values": [
                {"descriptor": "Germany", "id": "DE1", "count": 5}]}]}
    ]
    client = _WorkdayClient(facets_de, pages={}, details={})
    assert _fetch_workday("Acme", "acme:wd3:S", client) == []
    assert client.list_calls == 0  # never paginated
    assert client.detail_calls == 0


def test_workday_single_country_board_fetches_all():
    # A Swiss-only employer (e.g. Swisscom) has no locationCountry facet — its
    # location facet lists cities — so the whole board is fetched unfiltered.
    facets_cities = [
        {"facetParameter": "locationMainGroup", "descriptor": None, "values": [
            {"facetParameter": "locations", "descriptor": "Locations", "values": [
                {"descriptor": "Bern", "id": "b1"}, {"descriptor": "Zurich", "id": "z1"}]}]}
    ]
    pages = {0: {"total": 1, "jobPostings": [{"externalPath": "/job/Bern/Eng", "title": "Eng"}]}}
    details = {"/job/Bern/Eng": _wd_detail(
        title="Engineer", desc="Build", location="Bern",
        url="https://swisscom.wd103.myworkdayjobs.com/S/job/Bern/Eng")}
    client = _WorkdayClient(facets_cities, pages, details)

    postings = _fetch_workday("Swisscom", "swisscom:wd103:S", client)

    assert client.applied == [{}]  # no country filter applied
    assert [p.title for p in postings] == ["Engineer"]


# Johnson & Johnson's shape: no locationCountry facet at all, just a flat
# `locations` list whose descriptors carry the country ("Zug, Switzerland").
# "Alabama (Any City)" is a real J&J entry — a country-less descriptor sitting
# alongside qualified ones.
_WD_FACETS_QUALIFIED_LOCATIONS = [
    {
        "facetParameter": "locationMainGroup",
        "descriptor": None,
        "values": [
            {
                "facetParameter": "locations",
                "descriptor": "Locations",
                "values": [
                    {"descriptor": "Zug, Switzerland", "id": "zug1", "count": 25},
                    {"descriptor": "Allschwil, Basel-Country, Switzerland", "id": "als1", "count": 9},
                    {"descriptor": "Aachen, North Rhine-Westphalia, Germany", "id": "aac1", "count": 15},
                    {"descriptor": "Alabama (Any City)", "id": "ala1", "count": 5},
                ],
            }
        ],
    }
]


def test_workday_scopes_by_country_qualified_locations_facet():
    # A multinational with no country facet is still scoped server-side, off the
    # country suffix of each location descriptor — otherwise its whole (1750+
    # posting) board would be fetched one detail call at a time.
    pages = {0: {"total": 1, "jobPostings": [{"externalPath": "/job/Zug-Switzerland/PM_R-1", "title": "PM"}]}}
    details = {"/job/Zug-Switzerland/PM_R-1": _wd_detail(
        title="Product Owner", desc="Own it", location="Zug, Switzerland",
        url="https://jj.wd5.myworkdayjobs.com/JJ/job/Zug-Switzerland/PM_R-1")}
    client = _WorkdayClient(_WD_FACETS_QUALIFIED_LOCATIONS, pages, details, board_total=1753)

    postings = _fetch_workday("Johnson & Johnson", "jj:wd5:JJ", client)

    # Both Swiss locations applied; Germany and the country-less entry left out.
    assert client.applied == [{"locations": ["zug1", "als1"]}]
    assert [p.title for p in postings] == ["Product Owner"]


# Takeda's shape: a country facet under the tenant-built `Location_Country`
# spelling, plus a `locations` list whose Swiss descriptors are only partly
# country-qualified ("Zurich, Switzerland" is; "CHE - Neuchatel" is not).
_WD_FACETS_UNDERSCORE_COUNTRY = [
    {
        "facetParameter": "Location_Country",
        "descriptor": "Country",
        "values": [
            {"descriptor": "Switzerland", "id": "che1", "count": 26},
            {"descriptor": "Germany", "id": "deu1", "count": 90},
        ],
    },
    {
        "facetParameter": "locationMainGroup",
        "descriptor": None,
        "values": [
            {
                "facetParameter": "locations",
                "descriptor": "Locations",
                "values": [
                    {"descriptor": "Zurich, Switzerland", "id": "zrh1", "count": 17},
                    {"descriptor": "CHE - Neuchatel", "id": "ne1", "count": 2},
                    {"descriptor": "CHE - Glattpark (Opfikon) - Zurich HQ", "id": "hq1", "count": 5},
                ],
            }
        ],
    },
]


def test_workday_reads_underscore_spelled_country_facet():
    # The country facet wins over the partly-qualified `locations` list: scoping
    # off the latter would keep "Zurich, Switzerland" and drop the site-coded
    # Swiss entries (17 of 26 on the real board).
    pages = {0: {"total": 1, "jobPostings": [{"externalPath": "/job/CHE---Neuchatel/Analyst_R-1", "title": "Analyst"}]}}
    details = {"/job/CHE---Neuchatel/Analyst_R-1": _wd_detail(
        title="Data Analyst", desc="Analyse", location="CHE - Neuchatel",
        url="https://takeda.wd502.myworkdayjobs.com/External/job/CHE---Neuchatel/Analyst_R-1")}
    client = _WorkdayClient(_WD_FACETS_UNDERSCORE_COUNTRY, pages, details, board_total=1779)

    postings = _fetch_workday("Takeda", "takeda:wd502:External", client)

    assert client.applied == [{"Location_Country": ["che1"]}]
    assert [p.title for p in postings] == ["Data Analyst"]


def _wd_facets_opaque(*countries):
    # Red Hat's shape (2026-12-01): opaque facet parameters "a" to "e", the
    # country one known only by its label.
    return [
        {"facetParameter": "a", "descriptor": "Country",
         "values": [{"descriptor": name, "id": f"c{i}", "count": 3} for i, name in enumerate(countries)]},
        {"facetParameter": "b", "descriptor": "Region/State/Province",
         "values": [{"descriptor": "Zurich", "id": "r1", "count": 3}]},
    ]


def test_workday_reads_a_country_facet_known_only_by_its_label():
    facets = _wd_facets_opaque("Japan", "Switzerland")
    assert _workday_location_facets(facets) == {"a": ["c1"]}


def test_workday_labelled_country_facet_without_the_market_skips_the_board():
    # Like the named country facets: no Swiss value means no Swiss postings,
    # not "single-country board, fetch it whole".
    assert _workday_location_facets(_wd_facets_opaque("Japan", "Brazil")) == {"a": []}


# NVIDIA's shape: no country facet of either spelling, countries on the first
# level of the location hierarchy, and `locations` descriptors that lead with
# the country ("Switzerland, Zurich") so the suffix check can't read them.
def _wd_facets_hierarchy(*level1):
    return [
        {
            "facetParameter": "locationMainGroup",
            "descriptor": None,
            "values": [
                {
                    "facetParameter": "locationHierarchy1",
                    "descriptor": "Locations",
                    "values": [
                        {"descriptor": name, "id": f"h{i}", "count": 40}
                        for i, name in enumerate(level1)
                    ],
                },
                {
                    "facetParameter": "locations",
                    "descriptor": "Sites",
                    "values": [
                        {"descriptor": "Switzerland, Zurich", "id": "zrh1", "count": 18},
                        {"descriptor": "Switzerland, Remote", "id": "rem1", "count": 28},
                    ],
                },
            ],
        }
    ]


def test_workday_scopes_by_hierarchy_level_naming_countries():
    pages = {0: {"total": 1, "jobPostings": [{"externalPath": "/job/Switzerland-Zurich/Eng_JR1", "title": "Eng"}]}}
    details = {"/job/Switzerland-Zurich/Eng_JR1": _wd_detail(
        title="Performance Engineer", desc="Tune", location="Switzerland, Zurich",
        url="https://nvidia.wd5.myworkdayjobs.com/S/job/Switzerland-Zurich/Eng_JR1")}
    client = _WorkdayClient(_wd_facets_hierarchy("Germany", "Switzerland"), pages, details, board_total=2000)

    postings = _fetch_workday("NVIDIA", "nvidia:wd5:S", client)

    assert client.applied == [{"locationHierarchy1": ["h1"]}]
    assert [p.title for p in postings] == ["Performance Engineer"]


def test_workday_hierarchy_level_without_a_target_country_is_not_trusted():
    # The level might hold regions on another tenant, so naming no target
    # country is no evidence the board has no Swiss roles: a large board must
    # fail loudly as unscopable, not be skipped as "no Swiss postings".
    client = _WorkdayClient(_wd_facets_hierarchy("EMEA", "Americas"), {}, {}, board_total=2000)

    with pytest.raises(ValueError, match="unscopable"):
        _fetch_workday("Acme", "acme:wd5:S", client)
    assert client.list_calls == 0


# Roche's shape: multinational, but the flat `locations` list mixes cities,
# regions and countries as bare descriptors, with one low-count entry literally
# named "Switzerland". Nothing here carries a readable country dimension.
_WD_FACETS_BARE_MIXED_LOCATIONS = [
    {
        "facetParameter": "locationMainGroup",
        "descriptor": None,
        "values": [
            {
                "facetParameter": "locations",
                "descriptor": "Locations",
                "values": [
                    {"descriptor": "Basel", "id": "bas1", "count": 93},
                    {"descriptor": "Rotkreuz", "id": "rot1", "count": 23},
                    {"descriptor": "Kaiseraugst", "id": "kai1", "count": 14},
                    {"descriptor": "Shanghai", "id": "sha1", "count": 130},
                    {"descriptor": "Switzerland", "id": "ch1", "count": 1},
                ],
            }
        ],
    }
]


def test_workday_bare_country_named_location_does_not_scope_the_board():
    # Regression: "Switzerland" sitting bare among 200-odd cities is ONE location
    # carrying one req, not the board's Swiss dimension. Scoping to it would have
    # cut a 1172-posting board to that single posting and silently dropped the
    # other 125 Swiss ones — and a board still returning 1/day looks alive to
    # board_health. With no country to read, an oversized board must instead
    # fail loudly so someone configures its locations explicitly.
    client = _WorkdayClient(_WD_FACETS_BARE_MIXED_LOCATIONS, {}, {}, board_total=1172)

    with pytest.raises(ValueError, match="unscopable"):
        _fetch_workday("Roche", "roche:wd3:roche-ext", client)

    assert client.detail_calls == 0


def test_workday_slug_locations_scope_the_board():
    # The 4th slug segment names location descriptors directly, for a board with
    # no country dimension to filter on. Only those ids are applied.
    pages = {0: {"total": 1, "jobPostings": [
        {"externalPath": "/job/Rotkreuz/CRM_202607-117886-1", "title": "Team Lead CRM"}]}}
    details = {"/job/Rotkreuz/CRM_202607-117886-1": _wd_detail(
        title="Team Lead Customer Relationship Management", desc="Own the CRM capability",
        location="Rotkreuz",
        url="https://roche.wd3.myworkdayjobs.com/roche-ext/job/Rotkreuz/CRM_202607-117886-1")}
    client = _WorkdayClient(_WD_FACETS_BARE_MIXED_LOCATIONS, pages, details, board_total=1172)

    postings = _fetch_workday("Roche", "roche:wd3:roche-ext:Rotkreuz", client)

    assert client.applied == [{"locations": ["rot1"]}]
    assert [p.title for p in postings] == ["Team Lead Customer Relationship Management"]
    assert postings[0].location == "Rotkreuz"


def test_workday_slug_locations_override_the_country_filter():
    # The named locations win outright: a slug listing a German site fetches it,
    # even though the board also has Swiss ones the auto-filter would prefer.
    client = _WorkdayClient(_WD_FACETS_BARE_MIXED_LOCATIONS, {0: {"total": 0, "jobPostings": []}}, {},
                            board_total=1172)

    _fetch_workday("Roche", "roche:wd3:roche-ext:Shanghai|Rotkreuz", client)

    assert client.applied == [{"locations": ["rot1", "sha1"]}]  # sorted by descriptor


def test_workday_unknown_slug_location_is_reported_not_ignored(caplog):
    # A configured site that has vanished from the board means the run covers
    # less than the config claims — warn, and (nothing else matching) skip the
    # company rather than silently fetch the whole board.
    client = _WorkdayClient(_WD_FACETS_BARE_MIXED_LOCATIONS, {}, {}, board_total=1172)

    with caplog.at_level(logging.WARNING):
        assert _fetch_workday("Roche", "roche:wd3:roche-ext:Burgdorf", client) == []

    assert "Burgdorf" in caplog.text  # the configured spelling, not a lowercased key
    assert client.list_calls == 0 and client.detail_calls == 0


def test_workday_rejects_malformed_slug():
    client = _WorkdayClient(_WD_FACETS_BARE_MIXED_LOCATIONS, {}, {}, board_total=1)

    with pytest.raises(ValueError, match="tenant:host:site"):
        _fetch_workday("Roche", "roche:wd3", client)
    with pytest.raises(ValueError, match="tenant:host:site"):
        _fetch_workday("Roche", "roche:wd3:roche-ext:Rotkreuz:extra", client)


def test_workday_merges_additional_locations():
    # A req open in several countries names only the primary in `location` and
    # the rest in `additionalLocations`, and the list call collapses them to
    # "5 Locations". Without the merge, this Belgium-primary posting loses its
    # Zug location and the Swiss filter drops it downstream.
    detail = _wd_detail(
        title="Lead Data Product Owner", desc="Own the data products",
        location="Beerse, Antwerp, Belgium",
        url="https://jj.wd5.myworkdayjobs.com/JJ/job/Beerse-Antwerp-Belgium/Lead_R-091530",
    )
    detail["jobPostingInfo"]["additionalLocations"] = [
        "Latina, Italy", "Zug, Switzerland", "Beerse, Antwerp, Belgium",
    ]
    pages = {0: {"total": 1, "jobPostings": [
        {"externalPath": "/job/Beerse-Antwerp-Belgium/Lead_R-091530", "title": "Lead",
         "locationsText": "5 Locations"}]}}
    client = _WorkdayClient(
        _WD_FACETS_QUALIFIED_LOCATIONS,
        pages,
        {"/job/Beerse-Antwerp-Belgium/Lead_R-091530": detail},
        board_total=1753,
    )

    postings = _fetch_workday("Johnson & Johnson", "jj:wd5:JJ", client)

    # Primary first, duplicates collapsed, and "5 Locations" never used.
    assert postings[0].location == "Beerse, Antwerp, Belgium; Latina, Italy; Zug, Switzerland"


def test_workday_refuses_large_unscopable_board():
    # Bare-city descriptors mean no country could be read. That's fine for a
    # small single-country board, but on a large one it would mean hundreds of
    # detail calls — so the company is skipped (ValueError, caught per-company)
    # rather than silently fetched whole.
    facets_cities = [
        {"facetParameter": "locationMainGroup", "descriptor": None, "values": [
            {"facetParameter": "locations", "descriptor": "Locations", "values": [
                {"descriptor": "Bern", "id": "b1"}]}]}
    ]
    client = _WorkdayClient(facets_cities, pages={}, details={}, board_total=5000)

    with pytest.raises(ValueError, match="unscopable"):
        _fetch_workday("Acme", "acme:wd3:S", client)
    assert client.list_calls == 0 and client.detail_calls == 0


def test_workday_bad_slug_raises():
    with pytest.raises(ValueError):
        _fetch_workday("Acme", "acme-no-colons", _WorkdayClient(_WD_FACETS_CH, {}, {}))


def test_workday_skips_posting_closed_mid_pagination():
    # The first posting's detail 403s (closed between list and detail); the
    # company is not aborted — the second posting is still returned.
    pages = {0: {"total": 2, "jobPostings": [
        {"externalPath": "/job/Basel/Closed", "title": "Closed"},
        {"externalPath": "/job/Zurich/Open", "title": "Open"}]}}
    details = {
        "/job/Basel/Closed": _Resp({}, status=403),
        "/job/Zurich/Open": _wd_detail(title="Open Role", desc="d", location="Zurich",
                                       url="https://x.wd3.myworkdayjobs.com/S/job/Zurich/Open"),
    }
    client = _WorkdayClient(_WD_FACETS_CH, pages, details)

    postings = _fetch_workday("Acme", "acme:wd3:S", client)

    assert [p.title for p in postings] == ["Open Role"]  # closed one skipped, run continues


class _ChallengedResp(_Resp):
    """A detail reply that is Cloudflare's bot challenge, not the posting."""

    def __init__(self, url="https://x.wd3.myworkdayjobs.com/S/job/Basel/A"):
        super().__init__({}, status=429)
        self.text = ""
        self._request = httpx.Request("GET", url)

    def raise_for_status(self):
        response = httpx.Response(429, headers={"cf-mitigated": "challenge"}, request=self._request)
        raise httpx.HTTPStatusError("429 Too Many Requests", request=self._request, response=response)


def _status_error(status, headers=None):
    request = httpx.Request("GET", "https://x.example.com/job/1")
    response = httpx.Response(status, headers=headers or {}, request=request)
    return httpx.HTTPStatusError(f"{status}", request=request, response=response)


def test_raise_if_challenged_lets_only_a_bot_challenge_through():
    with pytest.raises(httpx.HTTPStatusError):
        _raise_if_challenged(_status_error(429, {"cf-mitigated": "challenge"}))
    # A closed posting, a plain rate limit, a network error and a parse error
    # stay per-posting skips.
    _raise_if_challenged(_status_error(404))
    _raise_if_challenged(_status_error(429))
    _raise_if_challenged(httpx.ConnectError("refused"))
    _raise_if_challenged(ValueError("no preload"))
    _raise_if_challenged(httpx.HTTPStatusError("error", request=None, response=None))


def _wd_challenged_details_client():
    pages = {0: {"total": 2, "jobPostings": [
        {"externalPath": "/job/Basel/A", "title": "A"},
        {"externalPath": "/job/Basel/B", "title": "B"}]}}
    details = {"/job/Basel/A": _ChallengedResp(), "/job/Basel/B": _ChallengedResp()}
    return _WorkdayClient(_WD_FACETS_CH, pages, details)


def test_workday_detail_challenge_ends_the_board_instead_of_emptying_it():
    # Abbott on 2026-12-02: the listing got through, every detail call was
    # challenged, and the board came back as 0 postings, not as blocked.
    client = _wd_challenged_details_client()

    with pytest.raises(httpx.HTTPStatusError):
        _fetch_workday("Acme", "acme:wd3:S", client)
    assert client.detail_calls == 1  # stops at the first challenge


def test_company_pages_names_a_board_challenged_on_its_detail_calls(monkeypatch):
    client = _wd_challenged_details_client()
    monkeypatch.setitem(
        _FETCHERS, "wd-detail-challenged",
        lambda name, slug, _client, **kwargs: _fetch_workday(name, "acme:wd3:S", client),
    )
    monkeypatch.setitem(_FETCHERS, "fake", _working)
    companies = _companies(working=3, broken=0) + [
        {"name": "Abbott", "ats": "wd-detail-challenged", "slug": "abbott"},
    ]

    result = CompanyPagesSource(companies).fetch()

    assert result.meta["bot_challenged"] == ["Abbott"]
    assert result.meta["company_counts"]["Abbott"] == 0
    assert result.detail.endswith("; blocked by a Cloudflare bot challenge: Abbott")


def test_workday_skips_non_applyable_posting():
    pages = {0: {"total": 2, "jobPostings": [
        {"externalPath": "/job/Basel/Stale", "title": "Stale"},
        {"externalPath": "/job/Zurich/Open", "title": "Open"}]}}
    stale = _wd_detail(title="Stale Role", desc="d", location="Basel", url="https://x/stale")
    stale["jobPostingInfo"]["canApply"] = False
    details = {
        "/job/Basel/Stale": stale,
        "/job/Zurich/Open": _wd_detail(title="Open Role", desc="d", location="Zurich", url="https://x/open"),
    }
    client = _WorkdayClient(_WD_FACETS_CH, pages, details)

    postings = _fetch_workday("Acme", "acme:wd3:S", client)

    assert [p.title for p in postings] == ["Open Role"]  # canApply=False dropped


# --- join ---


def _join_page_html(
    company: dict, container: str = "pageData", jobs: dict | None = None, layout: str = "next"
) -> str:
    page_data = {"company": company}
    if jobs is not None:
        page_data["jobs"] = jobs
    if layout == "island":
        # join.com's newer frontend (2026-12-01): the same pageData, in a
        # script tag of its own.
        return (
            '<html><script type="application/json" id="island-page-data">'
            f'{json.dumps({container: page_data, "intl": {}})}</script></html>'
        )
    payload = {"props": {"pageProps": {container: page_data}}}
    # The nonce/crossorigin attributes are what join.com serves today.
    return (
        '<html><script id="__NEXT_DATA__" type="application/json" nonce="abc" '
        f'crossorigin="anonymous">{json.dumps(payload)}</script></html>'
    )


class _HtmlResp:
    def __init__(self, text, status=200):
        self.text = text
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=None)


class _JoinClient:
    """Fake for the join.com careers-page + per-job-page flow. The careers
    page carries the company and one page of its job list (?page=N for the
    next); a job page carries its job in the same embedded blob; a job
    missing from `details` answers 404, as a closed one does."""

    def __init__(self, company: dict, pages: dict[int, dict], details: dict[int, dict], layout: str = "next"):
        self._company = company
        self._layout = layout
        self._html = None  # set to override the careers page
        self._pages = pages  # page number -> list payload
        self._details = details  # job id -> detail payload
        self.list_calls = 0
        self.detail_calls = 0
        self.pages_asked: list[int] = []

    def get(self, url, params=None, follow_redirects=False):
        if url.endswith("/companies/acme"):
            self.list_calls += 1
            page = (params or {}).get("page", 1)
            self.pages_asked.append(page)
            if self._html is not None:
                return _HtmlResp(self._html)
            return _HtmlResp(_join_page_html(self._company, jobs=self._pages.get(page), layout=self._layout))
        self.detail_calls += 1
        job_id = int(url.rsplit("/", 1)[1].split("-", 1)[0])
        if job_id not in self._details:
            return _HtmlResp("<html>Not found</html>", status=404)
        payload = {"props": {"pageProps": {"pageData": {"job": self._details[job_id]}}}}
        return _HtmlResp(
            f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'
        )


def test_join_fetches_list_and_details():
    pages = {
        1: {
            "items": [
                {
                    "id": 1,
                    "idParam": "1-pm-zurich",
                    "title": "PM Zurich",
                    "city": {"cityName": "Zurich", "countryName": "Switzerland"},
                    "country": {"iso3166": "CH"},
                    "workplaceType": "HYBRID",
                }
            ],
            "pagination": {"page": 1, "pageCount": 1, "pageSize": 5, "total": 1},
        }
    }
    details = {1: {"description": "Own the roadmap"}}
    client = _JoinClient({"id": 42, "name": "Acme", "domain": "acme"}, pages, details)

    postings = _fetch_join("Acme", "acme", client)

    assert client.list_calls == 1
    assert client.detail_calls == 1
    assert [p.title for p in postings] == ["PM Zurich"]
    assert postings[0].source == "join"
    assert postings[0].company == "Acme"
    assert postings[0].url == "https://join.com/companies/acme/1-pm-zurich"
    assert postings[0].location == "Zurich, Switzerland"
    assert postings[0].description == "Own the roadmap"


def test_join_reads_the_list_from_the_newer_page_layout():
    # Regression: join.com's public list API (/api/public/companies/<id>/jobs)
    # answers 404 since 2026-12-01, which broke Optiml's board; some careers
    # pages moved to a frontend that keeps pageData in island-page-data.
    pages = {1: {"items": [{"id": 1, "idParam": "1-a", "title": "A"}], "pagination": {"pageCount": 1}}}
    client = _JoinClient({"id": 42, "name": "Acme", "domain": "acme"}, pages, {1: {"description": "d"}}, layout="island")

    assert [p.title for p in _fetch_join("Acme", "acme", client)] == ["A"]


def test_join_paginates():
    pages = {
        1: {
            "items": [{"id": 1, "idParam": "1-a", "title": "A"}],
            "pagination": {"page": 1, "pageCount": 2, "pageSize": 1},
        },
        2: {
            "items": [{"id": 2, "idParam": "2-b", "title": "B"}],
            "pagination": {"page": 2, "pageCount": 2, "pageSize": 1},
        },
    }
    details = {1: {"description": "d1"}, 2: {"description": "d2"}}
    client = _JoinClient({"id": 42, "name": "Acme", "domain": "acme"}, pages, details)

    postings = _fetch_join("Acme", "acme", client)

    assert client.pages_asked == [1, 2]
    assert [p.title for p in postings] == ["A", "B"]


def test_join_stops_when_a_page_repeats_an_earlier_one():
    # join.com answered "page 5 of 5" with page 4's jobs again (coni-partner,
    # 2026-12-01): the repeat ends the list instead of reading jobs twice.
    page_1 = {"items": [{"id": 1, "idParam": "1-a", "title": "A"}], "pagination": {"page": 1, "pageCount": 3}}
    pages = {1: page_1, 2: page_1, 3: page_1}
    client = _JoinClient({"id": 42, "name": "Acme", "domain": "acme"}, pages, {1: {"description": "d"}})

    assert [p.title for p in _fetch_join("Acme", "acme", client)] == ["A"]
    assert client.pages_asked == [1, 2]


def test_join_reads_the_description_from_the_job_page_as_text():
    pages = {1: {"items": [{"id": 1, "idParam": "1-pm", "title": "PM"}], "pagination": {"pageCount": 1}}}
    details = {1: {"description": "<p><strong>About us</strong></p><ul><li>Own the roadmap</li></ul>"}}
    client = _JoinClient({"id": 42, "name": "Acme", "domain": "acme"}, pages, details)
    assert _fetch_join("Acme", "acme", client)[0].description == "About us Own the roadmap"


def test_join_skips_a_job_closed_before_its_page_is_read():
    pages = {1: {"items": [{"id": 1, "idParam": "1-a", "title": "A"}, {"id": 2, "idParam": "2-b", "title": "B"}],
                 "pagination": {"pageCount": 1}}}
    client = _JoinClient({"id": 42, "name": "Acme", "domain": "acme"}, pages, {2: {"description": "d"}})
    assert [p.title for p in _fetch_join("Acme", "acme", client)] == ["B"]


def test_join_job_page_without_job_data_fails_the_board():
    pages = {1: {"items": [{"id": 1, "idParam": "1-a", "title": "A"}], "pagination": {"pageCount": 1}}}
    client = _JoinClient({"id": 42, "name": "Acme", "domain": "acme"}, pages, {1: {}})
    client._details = {1: None}  # page found, but no job object in it
    with pytest.raises(ValueError, match="no job data"):
        _fetch_join("Acme", "acme", client)


def test_join_empty_board():
    pages = {1: {"items": [], "pagination": {"page": 1, "pageCount": 0, "pageSize": 0, "total": 0}}}
    client = _JoinClient({"id": 42, "name": "Acme", "domain": "acme"}, pages, {})

    assert _fetch_join("Acme", "acme", client) == []
    assert client.detail_calls == 0


def test_join_company_is_read_from_every_page_layout():
    # pageData is the current layout (Optiml's board read as "no company data"
    # until the parser learned it, 2026-11-09); initialState the older one;
    # island-page-data the newer frontend's (2026-12-01).
    company = {"id": 87049, "name": "Optiml", "domain": "optiml"}
    for container in ("pageData", "initialState"):
        assert parse_join_company(_join_page_html(company, container)) == company
    assert parse_join_company(_join_page_html(company, layout="island")) == company


def test_join_page_without_a_company_id_is_no_company():
    assert parse_join_company(_join_page_html({"name": "x"})) is None


def test_join_missing_next_data_raises():
    client = _JoinClient({"id": 42, "name": "Acme", "domain": "acme"}, {}, {})
    client._html = "<html>no next data here</html>"

    with pytest.raises(ValueError):
        _fetch_join("Acme", "acme", client)


# --- BambooHR ---


class _BambooClient:
    """Fake for the BambooHR list + per-posting detail flow.

    A GET ending in /list is the (single-page) list endpoint; a GET ending in
    /detail is a per-posting detail fetch, keyed by the id in the URL.
    """

    def __init__(self, listing: dict, details: dict[str, dict]):
        self._listing = listing
        self._details = details  # posting id -> detail payload
        self.list_calls = 0
        self.detail_calls = 0
        self.urls: list[str] = []

    def get(self, url):
        self.urls.append(url)
        if url.endswith("/list"):
            self.list_calls += 1
            return _Resp(self._listing)
        self.detail_calls += 1
        posting_id = url.rsplit("/", 2)[1]  # .../{id}/detail
        return _Resp(self._details[posting_id])


def _bamboo_detail(*, name, share_url, desc, location=None, ats_location=None, compensation=None):
    return {
        "result": {
            "jobOpening": {
                "jobOpeningName": name,
                "jobOpeningShareUrl": share_url,
                "description": desc,
                "location": location or {"city": None, "state": None},
                "atsLocation": ats_location or {"country": None, "state": None, "city": None},
                "compensation": compensation,
                "datePosted": "2026-07-10",
            }
        }
    }


def test_bamboohr_fetches_list_and_details():
    listing = {
        "meta": {"totalCount": 2},
        "result": [
            {
                "id": "110",
                "jobOpeningName": "Knowledge Graph Engineer",
                "departmentLabel": "Delivery",
                "employmentStatusLabel": "Full-Time",
                "location": {"city": None, "state": None},
                "atsLocation": {"country": "United States", "state": "New York", "city": "New York"},
                "isRemote": None,
            },
            {
                "id": "119",
                "jobOpeningName": "Senior Software Engineer",
                "departmentLabel": "Engineering",
                "employmentStatusLabel": "Full-Time",
                "location": {"city": "Kuala Lumpur", "state": None},
                "atsLocation": {"country": None, "state": None, "city": None},
                "isRemote": None,
            },
        ],
    }
    details = {
        "110": _bamboo_detail(
            name="Knowledge Graph Engineer",
            share_url="https://squirro.bamboohr.com/careers/110",
            desc="<p>Design <b>knowledge graphs</b></p>",
            ats_location={"country": "United States", "state": "New York", "city": "New York"},
            compensation="USD 100'000-150'000",
        ),
        "119": _bamboo_detail(
            name="Senior Software Engineer",
            share_url="https://squirro.bamboohr.com/careers/119",
            desc="Python & AI platform",
            location={"city": "Kuala Lumpur", "state": None},
        ),
    }
    client = _BambooClient(listing, details)

    postings = _fetch_bamboohr("Squirro", "squirro", client)

    assert client.list_calls == 1
    assert client.detail_calls == 2
    assert [p.title for p in postings] == ["Knowledge Graph Engineer", "Senior Software Engineer"]
    p = postings[0]
    assert p.source == "bamboohr"
    assert p.company == "Squirro"
    assert p.url == "https://squirro.bamboohr.com/careers/110"
    # atsLocation (city, state, country) merged, HTML stripped from the description
    assert p.location == "New York, New York, United States"
    assert "knowledge graphs" in p.description and "<b>" not in p.description
    assert p.raw["compensation"] == "USD 100'000-150'000"
    # second posting falls back to the free-text `location` when atsLocation is empty
    assert postings[1].location == "Kuala Lumpur"


def test_bamboohr_url_falls_back_to_constructed_form():
    listing = {"result": [{"id": "7", "jobOpeningName": "PM"}]}
    details = {"7": {"result": {"jobOpening": {"description": "d"}}}}  # no jobOpeningShareUrl
    postings = _fetch_bamboohr("Acme", "acme", _BambooClient(listing, details))
    assert postings[0].url == "https://acme.bamboohr.com/careers/7"


def test_bamboohr_empty_board():
    client = _BambooClient({"meta": {"totalCount": 0}, "result": []}, {})
    assert _fetch_bamboohr("Acme", "acme", client) == []
    assert client.detail_calls == 0


def test_bamboohr_skips_posting_without_id():
    client = _BambooClient({"result": [{"jobOpeningName": "No ID"}]}, {})
    assert _fetch_bamboohr("Acme", "acme", client) == []
    assert client.detail_calls == 0


def _working(name, slug, client):
    return [
        RawPosting(
            source="fake", url=f"https://x/{slug}", title="T", company=name, description="d"
        )
    ]


def _companies(working: int, broken: int) -> list[dict]:
    # An unsupported `ats` is skipped before any HTTP call, so these cases need
    # no network stubbing at all.
    return [{"name": f"Ok{i}", "ats": "fake", "slug": f"ok{i}"} for i in range(working)] + [
        {"name": f"Bad{i}", "ats": "no-such-ats", "slug": f"bad{i}"} for i in range(broken)
    ]


def test_company_pages_degrades_when_a_large_share_of_boards_fail(monkeypatch):
    # Regression: this used to report ok unless EVERY company failed, so 26 of
    # 76 join companies failing on every run never surfaced as a degraded run.
    monkeypatch.setitem(_FETCHERS, "fake", _working)

    result = CompanyPagesSource(_companies(working=3, broken=1)).fetch()

    assert len(result.postings) == 3  # the healthy boards still came through
    assert result.ok is False  # 1 of 4 == 25% -> the picture is incomplete
    assert "1 of 4 companies skipped" in result.detail


def test_company_pages_stays_ok_when_a_few_boards_are_flaky(monkeypatch):
    monkeypatch.setitem(_FETCHERS, "fake", _working)

    result = CompanyPagesSource(_companies(working=9, broken=1)).fetch()

    assert result.ok is True  # 1 of 10 is ordinary flakiness, not a bad picture
    assert "1 of 10 companies skipped" in result.detail


def _challenged(name, slug, client):
    request = httpx.Request("POST", f"https://{slug}.wd3.myworkdayjobs.com/jobs")
    response = httpx.Response(429, headers={"cf-mitigated": "challenge"}, request=request)
    raise httpx.HTTPStatusError("429 Too Many Requests", request=request, response=response)


def _rate_limited(name, slug, client):
    request = httpx.Request("GET", f"https://{slug}.example.com/jobs")
    response = httpx.Response(429, request=request)
    raise httpx.HTTPStatusError("429 Too Many Requests", request=request, response=response)


def test_company_pages_names_boards_behind_a_cloudflare_challenge(monkeypatch):
    monkeypatch.setitem(_FETCHERS, "fake", _working)
    monkeypatch.setitem(_FETCHERS, "challenged", _challenged)
    monkeypatch.setitem(_FETCHERS, "limited", _rate_limited)
    companies = _companies(working=8, broken=0) + [
        {"name": "Roche", "ats": "challenged", "slug": "roche"},
        {"name": "Novartis", "ats": "challenged", "slug": "novartis"},
        {"name": "Plain", "ats": "limited", "slug": "plain"},
    ]

    result = CompanyPagesSource(companies).fetch()

    assert "3 of 11 companies skipped: Roche, Novartis, Plain" in result.detail
    assert result.detail.endswith("; blocked by a Cloudflare bot challenge: Roche, Novartis")
    assert result.meta["bot_challenged"] == ["Roche", "Novartis"]
    assert result.meta["bot_challenged_hosts"] == ["roche.wd3.myworkdayjobs.com", "novartis.wd3.myworkdayjobs.com"]
    assert result.meta["skipped"] == ["Roche", "Novartis", "Plain"]


def test_company_pages_without_a_challenge_says_nothing_of_cloudflare(monkeypatch):
    monkeypatch.setitem(_FETCHERS, "fake", _working)
    result = CompanyPagesSource(_companies(working=9, broken=1)).fetch()
    assert "Cloudflare" not in result.detail
    assert result.meta["bot_challenged"] == []


def _faulty(name, slug, client):
    # A connector bug, not a board failure: Breezy's parser on 2026-12-08.
    return {}.get("state", "ZH").get("name")


def test_company_pages_skips_a_board_whose_connector_raises(monkeypatch, caplog):
    # Regression: an AttributeError in one connector escaped the board loop
    # and cost all 66 boards, 1,800 postings, on 2026-12-08.
    monkeypatch.setitem(_FETCHERS, "fake", _working)
    monkeypatch.setitem(_FETCHERS, "faulty", _faulty)
    companies = _companies(working=4, broken=0)
    companies.insert(2, {"name": "Verity", "ats": "faulty", "slug": "verity-ag"})

    with caplog.at_level(logging.ERROR):
        result = CompanyPagesSource(companies).fetch()

    # the boards on both sides of it still come through
    assert [p.company for p in result.postings] == ["Ok0", "Ok1", "Ok2", "Ok3"]
    assert result.ok is True  # 1 of 5 is under the degraded share
    assert result.meta["skipped"] == ["Verity"]
    assert result.meta["company_counts"]["Verity"] == 0
    assert result.meta["connector_errors"] == {
        "Verity": "AttributeError: 'str' object has no attribute 'get'"
    }
    assert result.detail == "1 of 5 companies skipped: Verity; connector failed: Verity"
    (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.exc_info is not None  # the traceback reaches the log


def test_company_pages_degrades_when_a_shared_connector_breaks(monkeypatch):
    # A fault in a connector many boards share still degrades the run.
    monkeypatch.setitem(_FETCHERS, "fake", _working)
    monkeypatch.setitem(_FETCHERS, "faulty", _faulty)
    companies = _companies(working=2, broken=0) + [
        {"name": f"Breezy{i}", "ats": "faulty", "slug": f"b{i}"} for i in range(2)
    ]

    result = CompanyPagesSource(companies).fetch()

    assert len(result.postings) == 2
    assert result.ok is False


def test_company_pages_degrades_when_every_board_fails():
    result = CompanyPagesSource(_companies(working=0, broken=3)).fetch()

    assert result.postings == []
    assert result.ok is False


def test_company_pages_reports_per_company_counts_in_meta(monkeypatch):
    # The health history feeds off this: a skipped/failed board records 0, a
    # working one records its raw count. It must be present for every configured
    # company so a board dropping to 0 is visible run-over-run.
    monkeypatch.setitem(_FETCHERS, "fake", _working)

    result = CompanyPagesSource(_companies(working=2, broken=1)).fetch()

    assert result.meta["company_counts"] == {"Ok0": 1, "Ok1": 1, "Bad0": 0}


def test_company_pages_with_no_companies_is_ok_not_degraded():
    # Must not divide by zero, and an empty list isn't a failure.
    result = CompanyPagesSource([]).fetch()

    assert result.ok is True
    assert result.postings == []


# --- Avature ---


class _AvatureClient:
    """Fake httpx client serving canned HTML keyed by url or (url, params)."""

    def __init__(self, pages: dict):
        self._pages = pages
        self.calls: list = []

    def get(self, url, params=None, headers=None, follow_redirects=False):
        key = (url, tuple(sorted(params.items()))) if params else url
        self.calls.append(key)
        page = self._pages.get(key)
        if page is None:
            return _HtmlResp("", status=404)
        return _HtmlResp(page)


_AVATURE_SEARCH_URL = "https://jobs.example.com/en_US/careers/SearchJobs/Switzerland||/"


def _avature_detail(title, body, fields):
    rows = "".join(
        '<div class="article__content__view__field">'
        f'<div class="article__content__view__field__label">{label}</div>'
        f'<div class="article__content__view__field__value">{value}</div>'
        "</div>"
        for label, value in fields.items()
    )
    # Metadata fields and prose live in separate article--details blocks, as on
    # the real pages; the fetcher must join both.
    return (
        f'<html><head><meta property="og:title" content="{title}" /></head><body>'
        '<article class="article article--details regular-fields--cols-2">'
        f"{rows}</article>"
        f'<article class="article article--details "><h3>Job description</h3><p>{body}</p></article>'
        '<article class="article article--actions">Apply now chrome</article></body></html>'
    )


_AVATURE_PAGE_1 = """
<a href="/en_US/careers/JobDetail/Solution-Engineer/100">Solution Engineer</a>
<a href="/en_US/careers/JobDetail/Data-Product-Owner/101">Data Product Owner</a>
<a href="/en_US/careers/SearchJobs/Switzerland||/?jobRecordsPerPage=2&amp;jobOffset=2">2</a>
"""

# Second page: one new posting plus a repeat of the first — and it is also what
# any further offset serves, which is how the pagination loop learns to stop.
_AVATURE_PAGE_2 = """
<a href="/en_US/careers/JobDetail/Solution-Engineer/100">Solution Engineer</a>
<a href="/en_US/careers/JobDetail/Platform-PM/102">Platform PM</a>
<a href="/en_US/careers/SearchJobs/Switzerland||/?jobRecordsPerPage=2&amp;jobOffset=4">3</a>
"""


def _avature_pages():
    detail = "https://jobs.example.com/en_US/careers/JobDetail"
    page2_key = ("jobOffset", 2), ("jobRecordsPerPage", 2)
    page3_key = ("jobOffset", 4), ("jobRecordsPerPage", 2)
    return {
        _AVATURE_SEARCH_URL: _AVATURE_PAGE_1,
        (_AVATURE_SEARCH_URL, page2_key): _AVATURE_PAGE_2,
        (_AVATURE_SEARCH_URL, page3_key): _AVATURE_PAGE_2,
        f"{detail}/Solution-Engineer/100": _avature_detail(
            "Solution Engineer OT &amp; Infrastruktur",
            "Own the <strong>test lab</strong>",
            {"Location(s)": " Wallisellen - Zuerich - Switzerland ", "Organization": "Smart Infrastructure"},
        ),
        f"{detail}/Data-Product-Owner/101": _avature_detail(
            "Data Product Owner", "Lead the data products", {"City": "Basel, Geneva, Zurich"}
        ),
        f"{detail}/Platform-PM/102": _avature_detail("Platform PM", "Run the platform", {}),
    }


def test_avature_fetches_list_and_details():
    client = _AvatureClient(_avature_pages())

    postings = _fetch_avature(
        "Siemens", "jobs.example.com:en_US/careers:Switzerland||", client
    )

    assert [p.title for p in postings] == [
        "Solution Engineer OT & Infrastruktur",  # og:title, entities unescaped
        "Data Product Owner",
        "Platform PM",
    ]
    assert postings[0].source == "avature"
    assert postings[0].url == "https://jobs.example.com/en_US/careers/JobDetail/Solution-Engineer/100"
    # location from the "Location(s)" / "City" labeled field, trimmed
    assert postings[0].location == "Wallisellen - Zuerich - Switzerland"
    assert postings[1].location == "Basel, Geneva, Zurich"
    assert postings[2].location is None
    # description joins every article--details block: metadata fields + prose —
    # but not page chrome outside them
    assert "Own the test lab" in postings[0].description
    assert "Smart Infrastructure" in postings[0].description
    assert "<strong>" not in postings[0].description
    assert "Apply now chrome" not in postings[0].description
    assert postings[0].raw["Organization"] == "Smart Infrastructure"
    # pages 1, 2 and the repeat page that stopped the loop, then 3 details
    assert len(client.calls) == 6


def test_avature_single_page_without_pagination_links():
    detail = "https://jobs.example.com/en_US/careers/JobDetail"
    client = _AvatureClient(
        {
            _AVATURE_SEARCH_URL: '<a href="/en_US/careers/JobDetail/Only-One/100">Only One</a>',
            f"{detail}/Only-One/100": _avature_detail("Only One", "Do the thing", {}),
        }
    )

    postings = _fetch_avature("Siemens", "jobs.example.com:en_US/careers:Switzerland||", client)

    assert [p.title for p in postings] == ["Only One"]
    assert client.calls == [_AVATURE_SEARCH_URL, f"{detail}/Only-One/100"]


def test_avature_empty_search_segment_and_closed_posting_skipped():
    # Deloitte-style slug with no search segment; one posting 404s mid-run and
    # is skipped without aborting the company.
    search_url = "https://apply.example.ch/CHCareers/SearchJobs/"
    detail = "https://apply.example.ch/CHCareers/JobDetail"
    client = _AvatureClient(
        {
            search_url: (
                '<a href="/CHCareers/JobDetail/Alive/1">Alive</a>'
                '<a href="/CHCareers/JobDetail/Closed/2">Closed</a>'
            ),
            f"{detail}/Alive/1": _avature_detail("Alive", "Still open", {"City": "Zurich"}),
            # no entry for Closed/2 -> fake answers 404
        }
    )

    postings = _fetch_avature("Deloitte", "apply.example.ch:CHCareers:", client)

    assert [p.title for p in postings] == ["Alive"]


def test_avature_bad_slug_raises():
    with pytest.raises(ValueError):
        _fetch_avature("Acme", "just-a-token", _AvatureClient({}))


def test_avature_pages_by_offset_alone_and_reads_json_ld_location():
    # careers.mt.com: pagination links carry only "?jobOffset=N" (no
    # RecordsPerPage), and detail pages have no labeled location field — the
    # location is in the page's schema.org JobPosting.
    detail = "https://jobs.example.com/en_US/careers/JobDetail/1"
    page_1 = (
        f'<a href="{detail}/10">Lab Engineer</a><a href="{detail}/11">Service Technician</a>'
        f'<a href="{_AVATURE_SEARCH_URL}?jobOffset=0">1</a>'
        f'<a href="{_AVATURE_SEARCH_URL}?jobOffset=2">2</a>'
        f'<a href="{_AVATURE_SEARCH_URL}?jobOffset=4">3</a>'
    )
    ld = (
        '<script type="application/ld+json">{"@type": "JobPosting", "title": "Lab Engineer",'
        ' "jobLocation": {"@type": "Place", "address": {"addressLocality": "Nänikon-Greifensee",'
        ' "addressRegion": "Zürich", "addressCountry": "Switzerland"}}}</script>'
    )
    client = _AvatureClient(
        {
            _AVATURE_SEARCH_URL: page_1,
            (_AVATURE_SEARCH_URL, (("jobOffset", 2),)): f'<a href="{detail}/12">Data Scientist</a>',
            (_AVATURE_SEARCH_URL, (("jobOffset", 4),)): "<p>No results</p>",
            f"{detail}/10": _avature_detail("Lab Engineer", "Build balances", {}).replace(
                "</head>", f"{ld}</head>"
            ),
            # og:title escaped twice, as careers.mt.com serves it
            f"{detail}/11": _avature_detail("Montage &amp;amp; Service", "Fix balances", {}),
            f"{detail}/12": _avature_detail("Data Scientist", "Model balances", {}),
        }
    )

    postings = _fetch_avature("Mettler-Toledo", "jobs.example.com:en_US/careers:Switzerland||", client)

    assert [p.title for p in postings] == ["Lab Engineer", "Montage & Service", "Data Scientist"]
    assert postings[0].location == "Nänikon-Greifensee, Zürich"
    assert postings[1].location is None


# --- SuccessFactors ---


def _sf_row(href, title, location):
    return (
        '<tr class="data-row">'
        '<td class="colTitle"><span class="jobTitle hidden-phone">'
        f'<a href="{href}" class="jobTitle-link">{title}</a></span>'
        '<div class="jobdetail-phone visible-phone"><span class="jobTitle visible-phone">'
        f'<a class="jobTitle-link" href="{href}">{title}</a></span></div></td>'
        '<td class="colLocation hidden-phone"><span class="jobLocation"> '
        f'{location} <small class="nobr">+4 more&hellip;</small></span></td>'
        "</tr>"
    )


_SF_DETAIL = (
    '<html><body><span class="jobdescription"><div>'
    "<p>Own the <span style=\"font-size:14px\">roadmap</span> end to end</p>"
    '</div></span><div class="apply">APPLY FOOTER NOISE</div></body></html>'
)


def _sf_key(startrow):
    return (
        "https://careers.example.com/ey/search/",
        (("locationsearch", "Switzerland"), ("q", ""), ("startrow", startrow)),
    )


def test_successfactors_fetches_rows_and_details():
    page_1 = "<table>{}{}</table>".format(
        _sf_row("/ey/job/PM-Zurich/123/", "Product Manager", "Zurich, CH, 8005"),
        _sf_row("/ey/job/Consultant-Bern/456/", "Consultant", "Berne, CH, 3008"),
    )
    client = _AvatureClient(
        {
            _sf_key(0): page_1,
            _sf_key(2): page_1,  # out-of-range startrow re-serves the last page
            "https://careers.example.com/ey/job/PM-Zurich/123/": _SF_DETAIL,
            "https://careers.example.com/ey/job/Consultant-Bern/456/": _SF_DETAIL,
        }
    )

    postings = _fetch_successfactors("EY", "careers.example.com/ey", client)

    # one posting per row, despite the title anchor appearing twice per row
    assert [p.title for p in postings] == ["Product Manager", "Consultant"]
    assert postings[0].source == "successfactors"
    assert postings[0].url == "https://careers.example.com/ey/job/PM-Zurich/123/"
    assert postings[0].location.startswith("Zurich, CH, 8005")
    # description: jobdescription block closed by tag balance (nested spans),
    # page chrome after it excluded, HTML stripped
    assert "Own the roadmap end to end" in postings[0].description
    assert "APPLY FOOTER NOISE" not in postings[0].description
    assert "<p>" not in postings[0].description
    # list page 0, list page 2 (stop), and two details
    assert len(client.calls) == 4


def test_successfactors_stops_at_the_boards_count_not_at_new_rows():
    # Sonova's board: past the last page of the Switzerland search it serves a
    # page of unfiltered (foreign) postings — new hrefs, so "nothing new" alone
    # would keep paging and pull them in. The count in "Results 1 – 25 of 2"
    # is the stop.
    page_1 = '<span class="paginationLabel">Results <b>1 – 2</b> of <b>2</b></span>' + "<table>{}{}</table>".format(
        _sf_row("/ey/job/A/1/", "A", "Zurich, CH"), _sf_row("/ey/job/B/2/", "B", "Zurich, CH")
    )
    overflow = '<span class="paginationLabel">Results <b>3 – 10</b> of <b>2</b></span>' + _sf_row(
        "/ey/job/Foreign/3/", "Foreign", "Chicago, US"
    )
    client = _AvatureClient(
        {
            _sf_key(0): page_1,
            _sf_key(2): overflow,
            "https://careers.example.com/ey/job/A/1/": _SF_DETAIL,
            "https://careers.example.com/ey/job/B/2/": _SF_DETAIL,
            "https://careers.example.com/ey/job/Foreign/3/": _SF_DETAIL,
        }
    )

    postings = _fetch_successfactors("EY", "careers.example.com/ey", client)

    assert [p.title for p in postings] == ["A", "B"]


def _sf_tile(href, title, location, job_id):
    # Allianz's tile layout: the title anchor and fields repeat per viewport
    # (desktop, tablet, mobile); only the desktop location is read.
    variant = (
        f'<a class="jobTitle-link fontcolor1" data-focus-tile=".job-id-{job_id}" href="{href}">{title}</a>'
        f'<div id="job-{job_id}-VIEW-section-location-value">{location}</div>'
    )
    return (
        f'<li class="job-tile job-id-{job_id}" data-url="{href}"><div class="job-tile-cell">'
        + variant.replace("VIEW", "desktop")
        + variant.replace("VIEW", "tablet")
        + "</div></li>"
    )


def test_successfactors_tile_layout_and_its_count():
    # Like Sonova, the tile board serves unfiltered foreign postings past the
    # end of the Switzerland search; its count lives in the results script.
    count = '<script>Results.init({ jobRecordsFound: parseInt("2") });</script>'
    page_1 = count + "<ul>{}{}</ul>".format(
        _sf_tile("/job/Wallisellen-Actuary-8304/11/", "Actuary", "Wallisellen, CH, 8304", 11),
        _sf_tile("/job/Bern-Jurist-3012/22/", "Jurist:in", "Bern, CH, 3012", 22),
    )
    overflow = count + _sf_tile("/job/Singapore-Intern/33/", "Intern", "Singapore, SG", 33)
    client = _AvatureClient(
        {
            _sf_key(0): page_1,
            _sf_key(2): overflow,
            "https://careers.example.com/job/Wallisellen-Actuary-8304/11/": _SF_DETAIL,
            "https://careers.example.com/job/Bern-Jurist-3012/22/": _SF_DETAIL,
            "https://careers.example.com/job/Singapore-Intern/33/": _SF_DETAIL,
        }
    )

    postings = _fetch_successfactors("Allianz Suisse", "careers.example.com/ey", client)

    assert [p.title for p in postings] == ["Actuary", "Jurist:in"]
    assert [p.location for p in postings] == ["Wallisellen, CH, 8304", "Bern, CH, 3012"]
    assert "Own the roadmap end to end" in postings[0].description


def test_successfactors_site_mounted_at_host_root():
    page = _sf_row("/job/Analyst/9/", "Analyst", "Zurich, CH")
    client = _AvatureClient(
        {
            (
                "https://careers.example.com/search/",
                (("locationsearch", "Switzerland"), ("q", ""), ("startrow", 0)),
            ): page,
            (
                "https://careers.example.com/search/",
                (("locationsearch", "Switzerland"), ("q", ""), ("startrow", 1)),
            ): page,
            "https://careers.example.com/job/Analyst/9/": _SF_DETAIL,
        }
    )

    postings = _fetch_successfactors("Swiss Re", "careers.example.com", client)

    assert [p.url for p in postings] == ["https://careers.example.com/job/Analyst/9/"]


def test_successfactors_skips_closed_posting():
    page = "<table>{}{}</table>".format(
        _sf_row("/ey/job/Alive/1/", "Alive", "Zurich, CH"),
        _sf_row("/ey/job/Closed/2/", "Closed", "Zurich, CH"),
    )
    client = _AvatureClient(
        {
            _sf_key(0): page,
            _sf_key(2): page,
            "https://careers.example.com/ey/job/Alive/1/": _SF_DETAIL,
            # no entry for Closed/2 -> fake answers 404
        }
    )

    postings = _fetch_successfactors("EY", "careers.example.com/ey", client)

    assert [p.title for p in postings] == ["Alive"]


def test_successfactors_empty_board():
    client = _AvatureClient({_sf_key(0): "<html>no results</html>"})
    assert _fetch_successfactors("EY", "careers.example.com/ey", client) == []


def test_successfactors_bad_slug_raises():
    with pytest.raises(ValueError):
        _fetch_successfactors("EY", "https://careers.example.com/ey", _AvatureClient({}))


# --- iCIMS/Jibe: JSON listing with descriptions inline, paged by number ---


class _IcimsClient:
    """Fake httpx client serving one canned JSON payload per page number."""

    def __init__(self, pages: dict[int, dict], status=200):
        self._pages = pages
        self._status = status
        self.calls: list = []

    def get(self, url, params=None, headers=None):
        self.calls.append((url, dict(params or {})))
        payload = self._pages.get(params["page"], {"jobs": []})
        return _Resp(payload, status=self._status)


def _icims_job(req_id, title, full_location, description="<p>Own the &amp; roadmap</p>", **extra):
    data = {
        "req_id": req_id,
        "slug": req_id,
        "title": title,
        "description": description,
        "full_location": full_location,
        "city": "WINTERTHUR",
        "country": "Switzerland",
        "meta_data": {"canonical_url": f"https://careers.example.com/jobs/{req_id}?lang=en-us"},
    }
    data.update(extra)
    return {"data": data}


def test_icims_fetches_pages_until_short_page():
    page_1 = {"jobs": [_icims_job(str(i), f"Role {i}", "WINTERTHUR, Switzerland") for i in range(100)]}
    page_2 = {"jobs": [_icims_job("200", "Product Owner", "ZURICH, Switzerland")]}
    client = _IcimsClient({1: page_1, 2: page_2})

    postings = _fetch_icims("AXA Switzerland", "careers.example.com", client)

    assert len(postings) == 101
    last = postings[-1]
    assert last.source == "icims"
    assert last.title == "Product Owner"
    assert last.company == "AXA Switzerland"
    assert last.url == "https://careers.example.com/jobs/200?lang=en-us"
    assert last.location == "ZURICH, Switzerland"
    # description HTML-stripped and entity-unescaped
    assert last.description == "Own the & roadmap"
    assert last.raw["req_id"] == "200"
    # two pages: the short second page is the last, no third call
    assert [c[1]["page"] for c in client.calls] == [1, 2]
    assert client.calls[0][0] == "https://careers.example.com/api/jobs"
    assert client.calls[0][1]["country"] == "Switzerland"
    assert client.calls[0][1]["limit"] == 100


def test_icims_stops_when_a_full_page_repeats():
    # A tenant that re-serves the last page for an out-of-range page number.
    page = {"jobs": [_icims_job(str(i), f"Role {i}", "BERN, Switzerland") for i in range(100)]}
    client = _IcimsClient({1: page, 2: page, 3: page})

    postings = _fetch_icims("AXA Switzerland", "careers.example.com", client)

    assert len(postings) == 100
    assert [c[1]["page"] for c in client.calls] == [1, 2]


def test_icims_multi_site_posting_keeps_every_site():
    job = _icims_job(
        "7",
        "Head of Technology",
        "DUBLIN, Ireland; PARIS, France; ZURICH, Switzerland",
        city="DUBLIN",
        country="Ireland",
    )
    postings = _fetch_icims("AXA", "careers.example.com", _IcimsClient({1: {"jobs": [job]}}))
    assert postings[0].location == "DUBLIN, Ireland; PARIS, France; ZURICH, Switzerland"


def test_icims_url_falls_back_to_jobs_path():
    job = _icims_job("9", "Analyst", None, city="BASEL", country="Switzerland")
    job["data"]["meta_data"] = {}
    postings = _fetch_icims("AXA", "careers.example.com", _IcimsClient({1: {"jobs": [job]}}))
    assert postings[0].url == "https://careers.example.com/jobs/9"
    # no full/short location -> assembled from city + country
    assert postings[0].location == "BASEL, Switzerland"


def test_icims_empty_board():
    assert _fetch_icims("AXA", "careers.example.com", _IcimsClient({1: {"jobs": []}})) == []


def test_icims_bad_slug_raises():
    with pytest.raises(ValueError):
        _fetch_icims("AXA", "careers.example.com/careers-home", _IcimsClient({}))


def test_icims_registered():
    assert _FETCHERS["icims"] is _fetch_icims


# --- BrassRing Talent Gateway: pre-rendered JSON on the page + token-guarded paging ---


class _BrassRingClient:
    """Fake for the search page (GET) + MatchedJobs (POST) + detail page (GET) flow.

    GETs are keyed by PageType (+ jobid for details) and answer canned HTML;
    POSTs are keyed by PageNumber and answer canned JSON.
    """

    def __init__(self, search_html, pages, details):
        self._search_html = search_html
        self._pages = pages  # PageNumber -> MatchedJobs payload
        self._details = details  # jobid -> detail page HTML
        self.posts: list = []
        self.gets: list = []

    def get(self, url, params=None, headers=None, follow_redirects=False):
        self.gets.append(dict(params))
        if params.get("PageType") == "searchResults":
            return _HtmlResp(self._search_html)
        page = self._details.get(params.get("jobid"))
        return _HtmlResp(page) if page is not None else _HtmlResp("", status=404)

    def post(self, url, json=None, headers=None):
        self.posts.append((json, headers))
        return _Resp(self._pages[json["PageNumber"]])


def _br_page(preload: dict, rft="tok-1", session="sess-1") -> str:
    import html as _html
    import json as _json

    return (
        "<html><body>"
        f'<input name="__RequestVerificationToken" type="hidden" value="{rft}" />'
        f'<input id="CookieValue" type="hidden" value="{session}" />'
        f'<input id="preLoadJSON" type="hidden" value="{_html.escape(_json.dumps(preload), quote=True)}" />'
        "</body></html>"
    )


def _br_list_job(req_id, title, location, city="Zürich", department="Group Functions"):
    return {
        "Questions": [
            {"QuestionName": "reqid", "Value": req_id},
            {"QuestionName": "siteid", "Value": "5012"},
            {"QuestionName": "jobtitle", "Value": title},
            {"QuestionName": "formtext23", "Value": location},
            {"QuestionName": "formtext2", "Value": city},
            {"QuestionName": "department", "Value": department},
            {"QuestionName": "jobdescription", "Value": "<p>Summary only</p>"},
        ],
        "Link": f"https://jobs.example.com/TGnewUI/Search/home/HomeWithPreLoad?partnerid=25008&siteid=5012&PageType=JobDetails&jobid={req_id}",
    }


def _br_detail(title, sections: dict, active=True):
    questions = [{"QuestionName": "", "AnswerValue": "345580"}] + [
        {"QuestionName": label, "AnswerValue": value} for label, value in sections.items()
    ]
    return _br_page({"Jobdetails": {"Title": title, "isActive": active, "JobDetailQuestions": questions}})


_BR_SEARCH = _br_page(
    {
        "SmartSearchJSONValue": '{"KeywordCustomSolrFields":"FORMTEXT21,JobTitle","LocationCustomSolrFields":"FORMTEXT2,Location"}',
        "searchResultsResponse": {
            "JobsCount": 530,
            "Facets": {
                "Facet": [
                    {
                        "Name": "formtext2",
                        "Description": "City",
                        "Options": [
                            {"OptionName": "Zürich", "OptionValue": "Zurich", "Count": 14, "Selected": False},
                            {"OptionName": "London", "OptionValue": "London", "Count": 90, "Selected": False},
                        ],
                    },
                    {"Name": "department", "Description": "Business Divisions", "Options": [{"OptionName": "Group Functions", "OptionValue": "N1", "Count": 200, "Selected": False}]},
                ]
            },
            "Jobs": {"Job": []},
        },
    }
)


def test_brassring_scopes_by_facet_and_reads_detail_sections():
    pages = {
        1: {"JobsCount": 2, "Jobs": {"Job": [
            _br_list_job("1", "Product Owner", "Switzerland - Zürich"),
            _br_list_job("2", "Data Lead", "Switzerland - Zürich"),
        ]}},
    }
    details = {
        "1": _br_detail("Product Owner", {
            "Job Reference #": "1BR", "City": "Zürich ", "Country / State": "Switzerland - Zürich ",
            "Key responsibilities": "<p>Own the <b>roadmap</b></p>", "Your skills and experience": "• 5 years PM",
            "Disclaimer / Policy statements": "UBS is an Equal Opportunity Employer.",
            "About us": "UBS is a leading wealth manager.",
        }),
        # A German-language req labels its sections in German.
        "2": _br_detail("Data Lead", {"Stadt": "Zürich", "Land": "Schweiz - Zürich", "Aufgaben": "Lead data", "Über uns": "Bei UBS"}),
    }
    client = _BrassRingClient(_BR_SEARCH, pages, details)

    postings = _fetch_brassring("UBS", "jobs.example.com:25008:5012:Zürich", client)

    assert [p.title for p in postings] == ["Product Owner", "Data Lead"]
    p = postings[0]
    assert p.source == "brassring"
    assert p.url.endswith("PageType=JobDetails&jobid=1")
    # City leads, then the country/state field; trailing whitespace trimmed
    assert p.location == "Zürich; Switzerland - Zürich"
    assert "Key responsibilities: Own the roadmap" in p.description
    assert "Your skills and experience: • 5 years PM" in p.description
    assert "<b>" not in p.description
    # boilerplate sections dropped, and "statements" is not a state
    assert "Equal Opportunity" not in p.description and "leading wealth manager" not in p.description
    assert postings[1].location == "Zürich; Schweiz - Zürich"
    assert "Aufgaben: Lead data" in postings[1].description
    assert "Bei UBS" not in postings[1].description
    assert p.raw["department"] == "Group Functions"
    # One list POST, scoped to the Zürich option (posted under its OptionValue
    # spelling), carrying the page's anti-forgery token and session value.
    body, headers = client.posts[0]
    assert len(client.posts) == 1
    assert body["FacetFilterFields"] == {"Facet": [{"Name": "formtext2", "Options": [
        {"OptionName": "Zürich", "OptionValue": "Zurich", "Count": 14, "Selected": True}]}]}
    assert body["SiteId"] == 5012 and body["PartnerId"] == 25008
    assert body["KeywordCustomSolrFields"] == "FORMTEXT21,JobTitle"
    assert body["encryptedsessionvalue"] == "sess-1"
    assert headers["RFT"] == "tok-1"
    # search page + two detail pages
    assert [g["PageType"] for g in client.gets] == ["searchResults", "JobDetails", "JobDetails"]


def test_brassring_location_falls_back_to_list_facet_field():
    pages = {1: {"JobsCount": 1, "Jobs": {"Job": [_br_list_job("1", "PM", "Switzerland - Zürich", city="Zürich")]}}}
    details = {"1": _br_detail("PM", {"Key responsibilities": "x"})}
    postings = _fetch_brassring("UBS", "jobs.example.com:25008:5012:Zürich", _BrassRingClient(_BR_SEARCH, pages, details))
    # formtext2 is the facet the search page describes as "City"
    assert postings[0].location == "Zürich"


def test_brassring_paginates_on_the_boards_count():
    pages = {
        1: {"JobsCount": 3, "Jobs": {"Job": [_br_list_job("1", "A", "CH"), _br_list_job("2", "B", "CH")]}},
        2: {"JobsCount": 0, "Jobs": {"Job": [_br_list_job("3", "C", "CH")]}},
    }
    details = {i: _br_detail(t, {"City": "Zürich", "Key responsibilities": "x"}) for i, t in (("1", "A"), ("2", "B"), ("3", "C"))}
    client = _BrassRingClient(_BR_SEARCH, pages, details)

    postings = _fetch_brassring("UBS", "jobs.example.com:25008:5012:Zürich", client)

    assert [p.title for p in postings] == ["A", "B", "C"]
    assert [b["PageNumber"] for b, _ in client.posts] == [1, 2]


def test_brassring_skips_closed_and_missing_details():
    pages = {1: {"JobsCount": 3, "Jobs": {"Job": [
        _br_list_job("1", "Alive", "CH"), _br_list_job("2", "Closed", "CH"), _br_list_job("3", "Gone", "CH")]}}}
    details = {
        "1": _br_detail("Alive", {"City": "Zürich", "Key responsibilities": "x"}),
        "2": _br_detail("Closed", {"City": "Zürich"}, active=False),
        # no entry for 3 -> 404
    }
    postings = _fetch_brassring("UBS", "jobs.example.com:25008:5012:Zürich", _BrassRingClient(_BR_SEARCH, pages, details))
    assert [p.title for p in postings] == ["Alive"]


def test_brassring_unknown_scope_option_returns_empty(caplog):
    client = _BrassRingClient(_BR_SEARCH, {}, {})
    with caplog.at_level(logging.WARNING):
        postings = _fetch_brassring("UBS", "jobs.example.com:25008:5012:Atlantis", client)
    assert postings == []
    assert client.posts == []
    assert "Atlantis" in caplog.text


def test_brassring_refuses_large_unscoped_board():
    with pytest.raises(ValueError):
        _fetch_brassring("UBS", "jobs.example.com:25008:5012", _BrassRingClient(_BR_SEARCH, {}, {}))


def test_brassring_small_board_fetches_unscoped():
    search = _BR_SEARCH.replace("530", "1")
    pages = {1: {"JobsCount": 1, "Jobs": {"Job": [_br_list_job("1", "Only", "CH")]}}}
    details = {"1": _br_detail("Only", {"City": "Bern", "Key responsibilities": "x"})}
    client = _BrassRingClient(search, pages, details)
    postings = _fetch_brassring("Small", "jobs.example.com:1:2", client)
    assert [p.title for p in postings] == ["Only"]
    assert client.posts[0][0]["FacetFilterFields"] is None


def test_brassring_page_without_preload_raises():
    client = _BrassRingClient("<html>blocked</html>", {}, {})
    with pytest.raises(ValueError):
        _fetch_brassring("UBS", "jobs.example.com:25008:5012:Zürich", client)


def test_brassring_bad_slug_raises():
    with pytest.raises(ValueError):
        _fetch_brassring("UBS", "jobs.example.com:5012", _BrassRingClient("", {}, {}))
    with pytest.raises(ValueError):
        _fetch_brassring("UBS", "jobs.example.com:abc:5012", _BrassRingClient("", {}, {}))


def test_brassring_registered():
    assert _FETCHERS["brassring"] is _fetch_brassring


# --- Prospective career center: paged HTML list + JSON-LD on the job page ---


def _pros_item(url, title, workload, work, location):
    return (
        '<div class="platform-item"><div class="itemlist_content"><div class="section group">'
        f'<div class="itemlist_jobtitle"> <a href="{url}" target="_blank" title="{title}">{title}<span>{workload}</span></a> </div>'
        '</div><div class="section group"><div class="itemlist_text"> </div>'
        f'<div class="work"> {work} <div id="workplace"> <img src="x.svg" alt="Icon Map"> {location} </div></div>'
        "</div></div></div>"
    )


def _pros_job_page(title, description, extra=None):
    import json as _json

    posting = {"@context": "https://schema.org", "@type": "JobPosting", "title": title, "description": description, "datePosted": "2026-09-04", "employmentType": "FULL_TIME"}
    posting.update(extra or {})
    return f'<html><head><script type="application/ld+json">{_json.dumps(posting)}</script></head><body>chrome</body></html>'


def _pros_key(offset):
    return ("https://ohws.prospective.ch/public/v1/careercenter/1000982/", (("lang", "en"), ("limit", 100), ("offset", offset)))


def test_prospective_lists_and_reads_json_ld():
    page = _pros_item("https://jobs.example.com/job-vacancies/professionals/pm/abc", "Product Manager", "80-100%", "Full-time, Half-time possible <span>Permanent</span>", "Stäfa, Schweiz, Switzerland") + _pros_item(
        "https://jobs.example.com/job-vacancies/professionals/fw/def", "Firmware Engineer", "100%", "Full-time <span>Permanent</span>", "Debrecen, Hungary, Hungary"
    )
    client = _AvatureClient(
        {
            _pros_key(0): page,
            "https://jobs.example.com/job-vacancies/professionals/pm/abc": _pros_job_page("Product Manager", "<p>Own the &amp; roadmap</p>", {"qualifications": "<ul><li>5 years</li></ul>"}),
            "https://jobs.example.com/job-vacancies/professionals/fw/def": "<html><body><h1>Firmware Engineer</h1><p>No JSON-LD here</p></body></html>",
        }
    )

    postings = _fetch_prospective("Sensirion", "1000982", client)

    assert [p.title for p in postings] == ["Product Manager", "Firmware Engineer"]
    p = postings[0]
    assert p.source == "prospective"
    assert p.url == "https://jobs.example.com/job-vacancies/professionals/pm/abc"
    assert p.location == "Stäfa, Schweiz, Switzerland"
    # workload + contract line lead, then the JSON-LD description, then the
    # qualifications block it doesn't already contain
    assert p.description.startswith("80-100% | Full-time, Half-time possible Permanent")
    assert "Own the & roadmap" in p.description and "5 years" in p.description
    assert "<p>" not in p.description
    assert p.raw["workload"] == "80-100%" and p.raw["datePosted"] == "2026-09-04"
    # a page without JSON-LD falls back to its text
    assert "No JSON-LD here" in postings[1].description
    # one short list page: no second list call
    assert len(client.calls) == 3


def test_prospective_pages_by_offset():
    full = "".join(_pros_item(f"https://jobs.example.com/j/{i}", f"Role {i}", "100%", "Full-time", "Stäfa, Switzerland") for i in range(100))
    last = _pros_item("https://jobs.example.com/j/100", "Role 100", "100%", "Full-time", "Stäfa, Switzerland")
    pages = {_pros_key(0): full, _pros_key(100): last}
    pages.update({f"https://jobs.example.com/j/{i}": _pros_job_page(f"Role {i}", "x") for i in range(101)})
    client = _AvatureClient(pages)

    postings = _fetch_prospective("Sensirion", "1000982:en", client)

    assert len(postings) == 101
    assert [c for c in client.calls if isinstance(c, tuple)] == [_pros_key(0), _pros_key(100)]


def test_prospective_skips_closed_posting():
    page = _pros_item("https://jobs.example.com/j/1", "Alive", "100%", "Full-time", "Stäfa") + _pros_item("https://jobs.example.com/j/2", "Closed", "100%", "Full-time", "Stäfa")
    client = _AvatureClient({_pros_key(0): page, "https://jobs.example.com/j/1": _pros_job_page("Alive", "x")})
    assert [p.title for p in _fetch_prospective("Sensirion", "1000982", client)] == ["Alive"]


def _pros_card(url, title, employer, location):
    # Swiss Life's template, trimmed from career center 1005584 (2026-11-25):
    # the map-pin icon div carries an XML prolog, a generator comment and an
    # SVG ahead of the location text.
    return (
        f'<a class="job" href="{url}" onclick="window.open(this.href, \'_blank\');return false;"\n>'
        f'<div class="jobTitle"><h2>{title}</h2>\n<span>{employer}</span></div>'
        '<div class="jobArbeitsOrt"><div id="placeicon">'
        '<?xml version="1.0" encoding="iso-8859-1"?>'
        "<!-- Generator: Adobe Illustrator 19.0.0, SVG Export Plug-In -->"
        '<svg width="16px"><path d="M256,0z"/></svg></div>'
        f"\n    {location}\n</div>"
        '<div class="mehrErfahren">Find out more<svg><path d="M1z"/></svg></div></a>'
    )


def test_prospective_reads_card_template():
    page = (
        '<div id="jobWrapper"><div class="anzStellen">2 jobs</div>'
        + _pros_card("https://jobs.example.ch/offene-stellen/pm/a1", "Produktmanager (w/m/d) 80 - 100%", "Swiss Life AG", "Zürich")
        + _pros_card("https://jobs.example.ch/offene-stellen/fp/b2", "Finanzplaner (w/m/d) DE/FR 80-100%", "Swiss Life GA Basel", "Basel")
        + '<div id="pagination"><a href="#" onclick="sendPagination(0);">x</a></div></div>'
    )
    client = _AvatureClient(
        {
            _pros_key(0): page,
            "https://jobs.example.ch/offene-stellen/pm/a1": _pros_job_page("Produktmanager (w/m/d) 80 - 100%", "<p>Produktstrategie</p>"),
            "https://jobs.example.ch/offene-stellen/fp/b2": _pros_job_page("Finanzplaner (w/m/d) DE/FR 80-100%", "<p>Beratung</p>"),
        }
    )

    postings = _fetch_prospective("Swiss Life", "1000982", client)

    assert [p.url for p in postings] == [
        "https://jobs.example.ch/offene-stellen/pm/a1",
        "https://jobs.example.ch/offene-stellen/fp/b2",
    ]
    assert [p.location for p in postings] == ["Zürich", "Basel"]
    assert postings[0].title == "Produktmanager (w/m/d) 80 - 100%"
    # the hiring entity leads the description and is kept in raw
    assert postings[1].description.startswith("Swiss Life GA Basel\n\nBeratung")
    assert postings[1].raw["employer"] == "Swiss Life GA Basel"
    assert "Generator" not in postings[0].location


def test_prospective_card_template_pages_by_offset():
    full = "".join(_pros_card(f"https://jobs.example.ch/j/{i}", f"Role {i}", "Swiss Life AG", "Zürich") for i in range(100))
    last = _pros_card("https://jobs.example.ch/j/100", "Role 100", "Swiss Life AG", "Zürich")
    pages = {_pros_key(0): full, _pros_key(100): last}
    pages.update({f"https://jobs.example.ch/j/{i}": _pros_job_page(f"Role {i}", "x") for i in range(101)})
    client = _AvatureClient(pages)

    assert len(_fetch_prospective("Swiss Life", "1000982", client)) == 101
    assert [c for c in client.calls if isinstance(c, tuple)] == [_pros_key(0), _pros_key(100)]


def test_prospective_empty_center():
    assert _fetch_prospective("Sensirion", "1000982", _AvatureClient({_pros_key(0): "<html>no jobs</html>"})) == []


def test_prospective_bad_slug_raises():
    with pytest.raises(ValueError):
        _fetch_prospective("Sensirion", "sensirion", _AvatureClient({}))


def test_prospective_registered():
    assert _FETCHERS["prospective"] is _fetch_prospective


# --- BreezyHR: JSON listing + JSON-LD on the posting page ---


_BREEZY_LIST_URL = "https://acme.breezy.hr/json"


class _BreezyClient:
    """Fake serving the /json listing and canned posting pages keyed by URL."""

    def __init__(self, listing, pages):
        self._listing = listing
        self._pages = pages
        self.calls: list[str] = []

    def get(self, url):
        self.calls.append(url)
        if url == _BREEZY_LIST_URL:
            return _Resp(self._listing)
        page = self._pages.get(url)
        return _HtmlResp(page or "", status=200 if page is not None else 404)


def _breezy_loc(city, country, code, remote=False, state=None):
    loc = {"city": city, "country": {"name": country, "id": code}, "is_remote": remote,
           "name": f"{city}, {code}"}
    if state:
        loc["state"] = {"name": state}
    return loc


def _breezy_job(job_id, title, locations):
    return {
        "id": job_id,
        "name": title,
        "url": f"https://acme.breezy.hr/p/{job_id}-{title.lower().replace(' ', '-')}",
        "published_date": "2026-08-31T06:29:59.917Z",
        "type": {"id": "fullTime", "name": "Full-Time"},
        "location": locations[0],
        "locations": locations,
        "department": "Engineering",
        "salary": "",
        "company": {"name": "Acme", "friendly_id": "acme"},
    }


def _breezy_page(title, description):
    posting = {"@context": "https://schema.org/", "@type": "JobPosting", "title": title,
               "description": description}
    return (
        '<html><head><script type="application/ld+json">'
        '{"@context": "http://schema.org", "@type": "WebSite", "name": "Breezy HR"}</script>'
        f'<script type="application/ld+json">{json.dumps(posting)}</script></head></html>'
    )


def test_breezy_lists_and_reads_json_ld():
    vision = _breezy_job("8ae3", "Vision Engineer", [_breezy_loc("Zurich", "Switzerland", "CH")])
    hybrid = _breezy_job("71b0", "Tech Lead", [
        _breezy_loc("Zurich", "Switzerland", "CH"),
        _breezy_loc("Berlin", "Germany", "DE", remote=True, state="Berlin"),
    ])
    client = _BreezyClient([vision, hybrid], {
        vision["url"]: _breezy_page("Vision Engineer", "<p>Drones &amp; depth data</p>"),
        hybrid["url"]: _breezy_page("Tech Lead", "<p>Lead</p>"),
    })

    postings = _fetch_breezy("Acme", "acme", client)

    assert [p.title for p in postings] == ["Vision Engineer", "Tech Lead"]
    p = postings[0]
    assert p.source == "breezy"
    assert p.url == vision["url"]
    assert p.company == "Acme"
    # the WebSite JSON-LD block ahead of it is passed over
    assert p.description == "Drones & depth data"
    # country spelled out, not Breezy's "Zurich, CH"
    assert p.location == "Zurich, Switzerland"
    assert p.remote is False
    assert p.raw["type"] == "Full-Time" and p.raw["salary"] is None
    # several locations become ";" segments; mixed remote is left undecided
    assert postings[1].location == "Zurich, Switzerland; Berlin, Berlin, Germany, Remote"
    assert postings[1].remote is None
    assert client.calls == [_BREEZY_LIST_URL, vision["url"], hybrid["url"]]


def test_breezy_all_remote_posting_is_remote():
    job = _breezy_job("1", "PM", [_breezy_loc("Zurich", "Switzerland", "CH", remote=True)])
    client = _BreezyClient([job], {job["url"]: _breezy_page("PM", "x")})
    (posting,) = _fetch_breezy("Acme", "acme", client)
    assert posting.remote is True
    assert posting.location == "Zurich, Switzerland, Remote"


def test_breezy_takes_a_state_given_as_a_bare_code():
    """Breezy sometimes stores a location's state as its code ("ZH") instead of
    {"id", "name"}: that once raised AttributeError and took every board down."""
    loc = _breezy_loc("Zürich", "Switzerland", "CH")
    loc["state"] = "ZH"
    job = _breezy_job("1", "Data Engineer", [loc])
    client = _BreezyClient([job], {job["url"]: _breezy_page("Data Engineer", "x")})

    (posting,) = _fetch_breezy("Acme", "acme", client)

    assert posting.location == "Zürich, ZH, Switzerland"


def test_breezy_reads_a_posting_outside_google_jobs():
    """No JSON-LD and an empty `locations`: the page's description block and the
    primary `location` stand in."""
    job = _breezy_job("1", "Open Application", [_breezy_loc("Zurich", "Switzerland", "CH")])
    job["locations"] = []
    page = (
        "<html><style>.apply-container .app { color: red }</style>"
        '<div class="description"><p>Tell us &amp; we listen</p></div>'
        '<div class="apply-container"><a>Apply</a></div></html>'
    )
    client = _BreezyClient([job], {job["url"]: page})

    (posting,) = _fetch_breezy("Acme", "acme", client)

    assert posting.description == "Tell us & we listen"
    assert posting.location == "Zurich, Switzerland"
    assert posting.remote is False


def test_breezy_skips_the_detail_page_of_a_known_posting():
    seen = _breezy_job("1", "Seen Role", [_breezy_loc("Zurich", "Switzerland", "CH")])
    new = _breezy_job("2", "New Role", [_breezy_loc("Zurich", "Switzerland", "CH")])
    client = _BreezyClient([seen, new], {new["url"]: _breezy_page("New Role", "x")})

    postings = _fetch_breezy("Acme", "acme", client, known=KnownPostings([seen["url"]]))

    assert seen["url"] not in client.calls
    assert postings[0].url == seen["url"]
    assert postings[0].title == "Seen Role"
    assert postings[0].location == "Zurich, Switzerland"
    assert _is_listing_only(postings[0])
    assert postings[1].description == "x"


def test_breezy_skips_posting_closed_since_listing():
    alive = _breezy_job("1", "Alive", [_breezy_loc("Zurich", "Switzerland", "CH")])
    closed = _breezy_job("2", "Closed", [_breezy_loc("Zurich", "Switzerland", "CH")])
    client = _BreezyClient([alive, closed], {alive["url"]: _breezy_page("Alive", "x")})
    assert [p.title for p in _fetch_breezy("Acme", "acme", client)] == ["Alive"]


def test_breezy_empty_board():
    client = _BreezyClient([], {})
    assert _fetch_breezy("Acme", "acme", client) == []
    assert client.calls == [_BREEZY_LIST_URL]


def test_breezy_registered():
    assert _FETCHERS["breezy"] is _fetch_breezy


# --- Eightfold: paginated search + per-position detail ---


_EF_SEARCH_URL = "https://jobs.acme.com/api/pcsx/search"
_EF_DETAIL_URL = "https://jobs.acme.com/api/pcsx/position_details"


class _EightfoldClient:
    """Fake serving ten-per-page search results and position details by id."""

    def __init__(self, positions, details, page_size=10):
        self._positions = positions
        self._details = details  # position id -> description HTML
        self._page_size = page_size
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        assert params["domain"] == "acme.com"
        if url == _EF_SEARCH_URL:
            start = params["start"]
            page = self._positions[start:start + self._page_size]
            return _Resp({"status": 200, "data": {"positions": page, "count": len(self._positions)}})
        position_id = params["position_id"]
        if position_id not in self._details:
            return _Resp({"status": 404, "error": {"message": "Position not found"}}, status=404)
        return _Resp({"status": 200, "data": {
            "id": position_id,
            "publicUrl": f"https://jobs.acme.com/careers/job/{position_id}",
            "jobDescription": self._details[position_id],
        }})

    def detail_ids(self):
        return [p["position_id"] for url, p in self.calls if url == _EF_DETAIL_URL]


def _ef_position(position_id, name, *standardized, option="onsite"):
    return {
        "id": position_id,
        "name": name,
        "standardizedLocations": list(standardized),
        "workLocationOption": option,
        "atsJobId": f"JR{position_id}",
        "positionUrl": f"/careers/job/{position_id}",
    }


def test_eightfold_keeps_swiss_positions_and_reads_details():
    zurich = _ef_position(1, "Retail Allocation Analyst", "Zürich, ZH, CH")
    multi = _ef_position(2, "Senior Lead, Copy", "Zürich, ZH, CH", "London, England, GB")
    tokyo = _ef_position(3, "Head of Marketing, Japan", "Shibuya, Tokyo, JP")
    client = _EightfoldClient([zurich, multi, tokyo], {
        1: "<p>Allocate &amp; plan</p>", 2: "<p>Write</p>", 3: "<p>Market</p>",
    })

    postings = _fetch_eightfold("Acme", "jobs.acme.com:acme.com", client)

    assert [p.title for p in postings] == ["Retail Allocation Analyst", "Senior Lead, Copy"]
    p = postings[0]
    assert p.source == "eightfold"
    assert p.url == "https://jobs.acme.com/careers/job/1"
    assert p.description == "Allocate & plan"
    # country code spelled out for remote_countries; multi-site joined by ";"
    assert p.location == "Zürich, ZH, Switzerland"
    assert postings[1].location == "Zürich, ZH, Switzerland; London, England, GB"
    assert p.remote is False
    # the Tokyo role never costs a detail request
    assert client.detail_ids() == [1, 2]


def test_eightfold_pages_until_count():
    positions = [_ef_position(i, f"Role {i}", "Zürich, ZH, CH") for i in range(1, 24)]
    client = _EightfoldClient(positions, {i: "x" for i in range(1, 24)})

    postings = _fetch_eightfold("Acme", "jobs.acme.com:acme.com", client)

    assert len(postings) == 23
    starts = [p["start"] for url, p in client.calls if url == _EF_SEARCH_URL]
    assert starts == [0, 10, 20]


def test_eightfold_skips_the_detail_request_of_a_known_posting():
    seen = _ef_position(1, "Seen Role", "Zürich, ZH, CH")
    new = _ef_position(2, "New Role", "Zürich, ZH, CH")
    client = _EightfoldClient([seen, new], {2: "x"})
    known = KnownPostings(["https://jobs.acme.com/careers/job/1"])

    postings = _fetch_eightfold("Acme", "jobs.acme.com:acme.com", client, known=known)

    assert [p.title for p in postings] == ["Seen Role", "New Role"]
    assert postings[0].raw == {LISTING_ONLY: True}
    assert postings[0].url == "https://jobs.acme.com/careers/job/1"
    assert client.detail_ids() == [2]


def test_eightfold_skips_position_closed_since_search():
    alive = _ef_position(1, "Alive", "Zürich, ZH, CH")
    closed = _ef_position(2, "Closed", "Zürich, ZH, CH")
    client = _EightfoldClient([alive, closed], {1: "x"})
    assert [p.title for p in _fetch_eightfold("Acme", "jobs.acme.com:acme.com", client)] == ["Alive"]


def test_eightfold_search_sends_the_market_country():
    client = _EightfoldClient([_ef_position(1, "Role", "Zürich, ZH, CH")], {1: "x"})
    _fetch_eightfold("Acme", "jobs.acme.com:acme.com", client)
    searches = [p for url, p in client.calls if url == _EF_SEARCH_URL]
    assert searches and all(p["location"] == "Switzerland" for p in searches)


def test_eightfold_remote_local_is_remote():
    # NVIDIA: "Remote - Switzerland", with a Zurich office as the alternative.
    position = _ef_position(1, "Remote Role", "CH", "Zürich, ZH, CH", "GB", option="remote_local")
    client = _EightfoldClient([position], {1: "x"})
    (posting,) = _fetch_eightfold("Acme", "jobs.acme.com:acme.com", client)
    assert posting.remote is True
    assert posting.location == "Switzerland; Zürich, ZH, Switzerland; GB"


def test_eightfold_remote_flag_from_work_location_option():
    remote = _ef_position(1, "Remote Role", "CH", option="remote")
    client = _EightfoldClient([remote], {1: "x"})
    (posting,) = _fetch_eightfold("Acme", "jobs.acme.com:acme.com", client)
    assert posting.remote is True
    assert posting.location == "Switzerland"


def test_eightfold_empty_board():
    client = _EightfoldClient([], {})
    assert _fetch_eightfold("Acme", "jobs.acme.com:acme.com", client) == []
    assert len(client.calls) == 1


@pytest.mark.parametrize("slug", ["jobs.acme.com", ":acme.com", "jobs.acme.com:"])
def test_eightfold_rejects_slug_without_host_and_domain(slug):
    with pytest.raises(ValueError, match="host:domain"):
        _fetch_eightfold("Acme", slug, _EightfoldClient([], {}))


def test_eightfold_registered():
    assert _FETCHERS["eightfold"] is _fetch_eightfold


# --- Lever: workplaceType carries the remote flag the location text lacks ---


def test_ashby_location_lists_secondary_locations():
    # Overstory's board: a remote role with "United States" as the primary and
    # Switzerland among the secondaries. remote_countries reads the location
    # line, so the secondaries have to be on it.
    payload = {
        "jobs": [
            {
                "title": "Staff Product Manager",
                "jobUrl": "https://jobs.ashbyhq.com/acme/1",
                "descriptionPlain": "A remote role.",
                "location": "United States",
                "secondaryLocations": [{"location": "Canada"}, {"location": "Switzerland"}, {"location": "Canada"}],
                "isRemote": True,
            },
            {
                "title": "Office Role",
                "jobUrl": "https://jobs.ashbyhq.com/acme/2",
                "descriptionPlain": "An office role.",
                "location": "Zurich",
                "isRemote": False,
            },
            {
                "title": "Unplaced Role",
                "jobUrl": "https://jobs.ashbyhq.com/acme/3",
                "descriptionPlain": "A role.",
                "secondaryLocations": [],
            },
        ]
    }
    postings = _fetch_ashby("Acme", "acme", _JsonClient(payload))

    assert [p.location for p in postings] == ["United States; Canada; Switzerland", "Zurich", None]
    assert [p.remote for p in postings] == [True, False, None]


def test_ashby_country_only_location_takes_the_address_town():
    # Legora lists its London office roles as "United Kingdom" and keeps the
    # town in the posting's address.
    def job(n, location, workplace_type, country, town):
        return {
            "title": f"Role {n}",
            "jobUrl": f"https://jobs.ashbyhq.com/acme/{n}",
            "descriptionPlain": "A role.",
            "location": location,
            "secondaryLocations": [{"location": "Paris"}] if n == 2 else [],
            "workplaceType": workplace_type,
            "address": {"postalAddress": {"addressCountry": country, "addressLocality": town}},
        }

    payload = {
        "jobs": [
            job(1, "United Kingdom", "OnSite", "United Kingdom", "London"),
            job(2, "United Kingdom", "Hybrid", "United Kingdom", "London"),
            # A remote role keeps the bare country: it means anywhere in Sweden.
            job(3, "Sweden", "Remote", "Sweden", "Stockholm"),
            # Already a town: left alone.
            job(4, "Zurich", "OnSite", "Switzerland", "Zurich"),
            # A city-state's town is its country.
            job(5, "Singapore", "Hybrid", "Singapore", "Singapore"),
            # No town in the address.
            job(6, "Poland", "OnSite", "Poland", ""),
        ]
    }
    postings = _fetch_ashby("Acme", "acme", _JsonClient(payload))

    assert [p.location for p in postings] == [
        "London, United Kingdom",
        "London, United Kingdom; Paris",
        "Sweden",
        "Zurich",
        "Singapore",
        "Poland",
    ]


def test_ashby_hybrid_is_not_remote_despite_is_remote():
    # Ashby sets isRemote on Hybrid postings too (Mistral's Paris office roles,
    # Wayve's Sunnyvale ones); workplaceType is the field that tells them apart.
    def job(n, workplace_type, is_remote):
        return {
            "title": f"Role {n}",
            "jobUrl": f"https://jobs.ashbyhq.com/acme/{n}",
            "descriptionPlain": "A role.",
            "location": "Paris",
            "workplaceType": workplace_type,
            "isRemote": is_remote,
        }

    payload = {
        "jobs": [
            job(1, "Hybrid", True),
            job(2, "Remote", True),
            job(3, "OnSite", False),
            job(4, None, True),
            job(5, None, None),
        ]
    }
    postings = _fetch_ashby("Acme", "acme", _JsonClient(payload))

    assert [p.remote for p in postings] == [False, True, False, True, None]


def test_lever_reads_remote_from_workplace_type():
    payload = [
        {
            "text": "Remote Role",
            "hostedUrl": "https://jobs.lever.co/acme/1",
            "descriptionPlain": "A remote role.",
            "categories": {"location": "Switzerland"},
            "workplaceType": "remote",
        },
        {
            "text": "Hybrid Role",
            "hostedUrl": "https://jobs.lever.co/acme/2",
            "descriptionPlain": "A hybrid role.",
            "categories": {"location": "Zurich"},
            "workplaceType": "hybrid",
        },
        {
            "text": "Unstated Role",
            "hostedUrl": "https://jobs.lever.co/acme/3",
            "descriptionPlain": "A role.",
            "categories": {"location": "Zurich"},
        },
    ]
    postings = _fetch_lever("Acme", "acme", _JsonClient(payload))

    assert [p.remote for p in postings] == [True, False, None]
    # The remote one's location says nothing but the country — which is exactly
    # why the board's own flag has to be carried through.
    assert postings[0].location == "Switzerland"


def test_lever_description_includes_the_lists_and_closing_text():
    # ANYbotics' shape: the description is only the company introduction, and
    # the role itself is in `lists`. Read without them, the scorer had no
    # requirement to check and dropped the posting.
    payload = [{
        "text": "Deal Desk Specialist",
        "hostedUrl": "https://jobs.lever.co/acme/1",
        "descriptionPlain": "Acme is a fast-growing robotics company.",
        "lists": [
            {"text": "Your Role", "content": "<li>Own deal structuring</li><li>Support sales</li>"},
            {"text": "Your Profile", "content": "<li>3+ years in deal desk or sales ops</li>"},
            {"text": "Empty", "content": ""},
        ],
        "additionalPlain": "We look forward to your application.",
        "categories": {"location": "Zurich"},
    }]
    description = _fetch_lever("Acme", "acme", _JsonClient(payload))[0].description
    assert description == (
        "Acme is a fast-growing robotics company.\n\n"
        "Your Role\nOwn deal structuring Support sales\n\n"
        "Your Profile\n3+ years in deal desk or sales ops\n\n"
        "We look forward to your application."
    )


def test_lever_falls_back_to_html_when_the_plain_fields_are_missing():
    payload = [{
        "text": "Role", "hostedUrl": "https://jobs.lever.co/acme/2",
        "description": "<p>Intro</p>", "additional": "<p>Outro</p>",
        "categories": {"location": "Zurich"},
    }]
    assert _fetch_lever("Acme", "acme", _JsonClient(payload))[0].description == "Intro\n\nOutro"


# --- Google job feed ---


def _google_job(*, jobid, title, employer="Google", locations, remote="onsite"):
    where = "".join(
        f"<location><city>{city}</city><state /><country>{country}</country></location>"
        for city, country in locations
    )
    return (
        f"<job><jobid>{jobid}</jobid><title>{title}</title>"
        f"<description>&lt;h3&gt;About&lt;/h3&gt;&lt;p&gt;Build {title}.&lt;/p&gt;</description>"
        f"<url>https://careers.google.com/jobs/results/{jobid}-role/</url>"
        f"<jobtype>FULL_TIME</jobtype><employer>{employer}</employer>"
        f"<remote>{remote}</remote><locations>{where}</locations></job>"
    )


def _google_feed(*jobs):
    return f'<?xml version="1.0" encoding="UTF-8"?><jobs>{"".join(jobs)}</jobs>'.encode()


def test_google_keeps_swiss_roles_of_the_configured_employers():
    feed = _google_feed(
        _google_job(jobid="1", title="Product Manager", locations=[("Zürich", "Switzerland")]),
        _google_job(jobid="2", title="Research Engineer", employer="DeepMind",
                    locations=[("London", "UK"), ("Zürich", "Switzerland")]),
        _google_job(jobid="3", title="Sales Lead", locations=[("Munich", "Germany")]),
        _google_job(jobid="4", title="Creator Partner", employer="YouTube",
                    locations=[("Zürich", "Switzerland")]),
        _google_job(jobid="5", title="Solutions Engineer", locations=[("Zürich", "Switzerland")],
                    remote="remote"),
    )
    client = _PersonioClient(feed)

    postings = _fetch_google("Google", "Google|DeepMind", client)

    assert client.url == "https://www.google.com/about/careers/applications/jobs/feed.xml"
    # Germany-only and the unconfigured YouTube role are left out.
    assert [p.title for p in postings] == ["Product Manager", "Research Engineer", "Solutions Engineer"]
    pm, multi, remote = postings
    assert pm.source == "google" and pm.company == "Google"
    assert pm.url == "https://careers.google.com/jobs/results/1-role/"
    assert "Build Product Manager." in pm.description and "<p>" not in pm.description
    assert pm.location == "Zürich, Switzerland"
    assert pm.remote is False and remote.remote is True
    assert pm.raw["jobid"] == "1" and multi.raw["employer"] == "DeepMind"
    # Every site of a multi-location role stays visible to the location filter.
    assert multi.location == "London, UK; Zürich, Switzerland"


def test_google_employer_match_ignores_case_and_spaces():
    feed = _google_feed(_google_job(jobid="1", title="PM", employer="DeepMind",
                                    locations=[("Zürich", "Switzerland")]))
    assert len(_fetch_google("DeepMind", " deepmind ", _PersonioClient(feed))) == 1


def test_google_bad_slug_raises():
    with pytest.raises(ValueError):
        _fetch_google("Google", " | ", _PersonioClient(_google_feed()))


def test_google_unreadable_feed_skips_the_company_not_the_source():
    # ValueError is what CompanyPagesSource catches per company; a ParseError
    # would escape it and end every other board's fetch too.
    with pytest.raises(ValueError, match="not readable XML"):
        _fetch_google("Google", "Google", _PersonioClient(b"<html>Service unavailable"))


# --- onlyfy ------------------------------------------------------------------

_ONLYFY_BASE = "https://hexagon-robotics.onlyfy.jobs"


def _onlyfy_list(cards, first, last, total):
    body = "".join(
        f'<li><a class="group flex" data-testid="job-card" aria-label="{title}" '
        f'href="/en/job/{job_id}?career_page_search=country_code%3Dch">'
        f'<div><h3 class="x" data-testid="job-title">{title}</h3></div>'
        f'<div class="y" data-testid="job-more-info">{info}</div></a></li>'
        for job_id, title, info in cards
    )
    count = (
        f'<span data-testid="pagination-items-count"><b>{first}-{last}</b> out of <b>{total} jobs</b></span>'
    )
    return f"<html><body><ul data-testid=\"jobs-list\">{body}</ul>{count}</body></html>"


def _onlyfy_detail(text):
    # Both halves of a real page that must not reach the description: the
    # scripts, and the hidden StepStone copy of the ad (a nested div block).
    return (
        "<html><head><title>t</title></head><body>"
        "<script>window.__ignored = 1</script>"
        f'<div class="job-ad-component"><h1>Title</h1><p>{text}</p></div>'
        '<div class="step-stone-job-ad" style="display:none;"><div><p>DUPLICATE COPY</p></div>'
        "<div>still hidden</div></div>"
        "<p>Visible after</p></body></html>"
    )


def _onlyfy_key(page):
    return (f"{_ONLYFY_BASE}/en", (("country", "ch"), ("page", page)))


def _onlyfy_detail_key(job_id):
    return (f"{_ONLYFY_BASE}/job/show/{job_id}/full", (("lang", "en"), ("mode", "candidate")))


def test_onlyfy_pages_to_the_boards_count_and_reads_each_posting():
    client = _AvatureClient(
        {
            _onlyfy_key(1): _onlyfy_list(
                [("aaa1", "Robotics Engineer", "Zürich | Full-time employee | 16.09.2026"),
                 ("bbb2", "Test Engineer", "Zürich | Full-time employee | 10.09.2026")],
                1, 2, 3,
            ),
            _onlyfy_key(2): _onlyfy_list([("ccc3", "Intern", "Zürich | Intern | 01.09.2026")], 3, 3, 3),
            _onlyfy_detail_key("aaa1"): _onlyfy_detail("Build humanoids &amp; more."),
            _onlyfy_detail_key("bbb2"): _onlyfy_detail("Own the test strategy."),
            _onlyfy_detail_key("ccc3"): _onlyfy_detail("Learn things."),
        }
    )

    postings = _fetch_onlyfy("Hexagon Robotics", "hexagon-robotics", client)

    assert [p.title for p in postings] == ["Robotics Engineer", "Test Engineer", "Intern"]
    first = postings[0]
    assert first.source == "onlyfy"
    assert first.url == f"{_ONLYFY_BASE}/en/job/aaa1"
    assert first.location == "Zürich"
    assert first.raw == {"employment_type": "Full-time employee", "posted": "16.09.2026"}
    assert "Build humanoids & more." in first.description
    assert "Visible after" in first.description
    assert "DUPLICATE COPY" not in first.description and "still hidden" not in first.description
    assert "__ignored" not in first.description
    # the count (3) is reached after page 2: no third list request
    assert _onlyfy_key(3) not in client.calls


def test_onlyfy_stops_when_a_page_brings_nothing_new():
    # No count on the page (markup changed): stop on a page of known jobs
    # rather than paging forever.
    page = _onlyfy_list([("aaa1", "A", "Zürich | Full-time employee | 16.09.2026")], 1, 1, 1)
    page = page.replace('data-testid="pagination-items-count"', 'data-testid="gone"')
    client = _AvatureClient(
        {_onlyfy_key(1): page, _onlyfy_key(2): page, _onlyfy_detail_key("aaa1"): _onlyfy_detail("x")}
    )
    assert [p.title for p in _fetch_onlyfy("H", "hexagon-robotics", client)] == ["A"]


def test_onlyfy_skips_a_closed_posting():
    client = _AvatureClient(
        {
            _onlyfy_key(1): _onlyfy_list(
                [("aaa1", "Open", "Zürich | Full-time employee | 16.09.2026"),
                 ("bbb2", "Closed", "Zürich | Full-time employee | 16.09.2026")],
                1, 2, 2,
            ),
            _onlyfy_detail_key("aaa1"): _onlyfy_detail("x"),
            # no entry for bbb2 -> fake answers 404
        }
    )
    assert [p.title for p in _fetch_onlyfy("H", "hexagon-robotics", client)] == ["Open"]


def test_onlyfy_empty_board():
    client = _AvatureClient({_onlyfy_key(1): "<html><body>No jobs</body></html>"})
    assert _fetch_onlyfy("H", "hexagon-robotics", client) == []
    assert len(client.calls) == 1


@pytest.mark.parametrize("slug", ["https://hexagon-robotics.onlyfy.jobs", "hexagon-robotics.onlyfy.jobs", "", "Hexagon Robotics"])
def test_onlyfy_slug_must_be_the_subdomain(slug):
    with pytest.raises(ValueError, match="subdomain"):
        _fetch_onlyfy("H", slug, _AvatureClient({}))



# --- settled postings: no detail request -----------------------------------
#
# A posting already settled in the seen store comes back from its listing row
# alone. Each test pins the three things that matter: the detail request is not
# made, the URL is the one STORED (a posting's identity is a hash of its URL, so
# a rebuilt URL that differed would make a seen posting new again), and the
# title is real (corroboration matches web-search leads by title).


def _is_listing_only(posting):
    return posting.raw.get(LISTING_ONLY) is True and posting.description == ""


def test_successfactors_skips_the_detail_page_of_a_known_posting():
    page_1 = "<table>{}{}</table>".format(
        _sf_row("/ey/job/PM-Zurich/123/", "Product Manager", "Zurich, CH, 8005"),
        _sf_row("/ey/job/Consultant-Bern/456/", "Consultant", "Berne, CH, 3008"),
    )
    client = _AvatureClient({
        _sf_key(0): page_1,
        _sf_key(2): page_1,
        "https://careers.example.com/ey/job/PM-Zurich/123/": _SF_DETAIL,
        "https://careers.example.com/ey/job/Consultant-Bern/456/": _SF_DETAIL,
    })
    known = KnownPostings(["https://careers.example.com/ey/job/PM-Zurich/123/"])

    postings = _fetch_successfactors("EY", "careers.example.com/ey", client, known=known)

    assert "https://careers.example.com/ey/job/PM-Zurich/123/" not in client.calls
    assert len(client.calls) == 3  # two list pages, ONE detail
    assert _is_listing_only(postings[0])
    assert postings[0].title == "Product Manager"
    assert not _is_listing_only(postings[1])
    assert "Own the roadmap" in postings[1].description


def test_workday_matches_a_known_posting_by_host_and_path_segment():
    pages = {0: {"total": 2, "jobPostings": [
        {"externalPath": "/job/Basel-City/PM_REQ-1", "title": "PM", "locationsText": "Basel (City)"},
        {"externalPath": "/job/Zurich/Eng_REQ-2", "title": "Eng", "locationsText": "Zurich"},
    ]}}
    details = {
        "/job/Basel-City/PM_REQ-1": _wd_detail(
            title="Product Manager", desc="Own the roadmap", location="Basel (City)",
            url="https://novartis.wd3.myworkdayjobs.com/Novartis_Careers/job/Basel-City/PM_REQ-1",
        ),
        "/job/Zurich/Eng_REQ-2": _wd_detail(
            title="Engineer", desc="Build things", location="Zurich",
            url="https://novartis.wd3.myworkdayjobs.com/Novartis_Careers/job/Zurich/Eng_REQ-2",
        ),
    }
    client = _WorkdayClient(_WD_FACETS_CH, pages, details)
    stored = "https://novartis.wd3.myworkdayjobs.com/Novartis_Careers/job/Basel-City/PM_REQ-1"

    postings = _fetch_workday(
        "Novartis", "novartis:wd3:Novartis_Careers", client, known=KnownPostings([stored])
    )

    assert client.detail_calls == 1
    assert postings[0].url == stored  # exactly as stored, not rebuilt
    assert postings[0].title == "PM"
    assert _is_listing_only(postings[0])


def test_workday_does_not_match_the_same_segment_on_another_board():
    """Keyed by host: an identical job path on another tenant is a different posting."""
    known = KnownPostings(["https://roche.wd3.myworkdayjobs.com/roche-ext/job/Basel-City/PM_REQ-1"])
    assert known.by_segment("novartis.wd3.myworkdayjobs.com", "PM_REQ-1") is None


def test_smartrecruiters_matches_a_known_posting_by_id():
    """The stored company segment ("Acme") need not match the API slug ("acme")."""
    pages = {0: {"totalFound": 2, "content": [
        {"id": "1", "name": "PM Zurich", "location": {"fullLocation": "Zurich, , Switzerland"}},
        {"id": "2", "name": "PM Remote", "location": {"fullLocation": "Berlin, , Germany"}},
    ]}}
    details = {
        "1": _detail("PM Zurich", city="Zurich", country="Switzerland", desc="Own the roadmap",
                     url="https://jobs.smartrecruiters.com/Acme/1-pm-zurich"),
        "2": _detail("PM Remote", city="Berlin", country="Germany", desc="Growth PM",
                     url="https://jobs.smartrecruiters.com/Acme/2-pm-remote"),
    }
    client = _SRClient(pages, details)
    known = KnownPostings(["https://jobs.smartrecruiters.com/Acme/1-pm-zurich"])

    postings = _fetch_smartrecruiters("Acme", "acme", client, known=known)

    assert client.detail_calls == 1
    assert postings[0].url == "https://jobs.smartrecruiters.com/Acme/1-pm-zurich"
    assert postings[0].title == "PM Zurich"
    assert _is_listing_only(postings[0])


def test_bamboohr_matches_a_known_posting_by_id():
    listing = {"result": [
        {"id": "43", "jobOpeningName": "Data PM", "location": {"city": "Zurich"}},
        {"id": "44", "jobOpeningName": "Engineer", "location": {"city": "Zurich"}},
    ]}
    details = {
        "43": _bamboo_detail(name="Data PM", share_url="https://acme.bamboohr.com/careers/43", desc="x"),
        "44": _bamboo_detail(name="Engineer", share_url="https://acme.bamboohr.com/careers/44", desc="y"),
    }
    client = _BambooClient(listing, details)

    postings = _fetch_bamboohr(
        "Acme", "acme", client, known=KnownPostings(["https://acme.bamboohr.com/careers/43"])
    )

    assert client.detail_calls == 1
    assert postings[0].url == "https://acme.bamboohr.com/careers/43"
    assert postings[0].title == "Data PM"
    assert _is_listing_only(postings[0])


def test_avature_takes_a_known_postings_title_from_its_url():
    """Avature's title is otherwise only on the detail page, and corroboration
    needs a title to match web-search leads against."""
    client = _AvatureClient(_avature_pages())
    url = "https://jobs.example.com/en_US/careers/JobDetail/Solution-Engineer/100"

    postings = _fetch_avature(
        "Siemens", "jobs.example.com:en_US/careers:Switzerland||", client,
        known=KnownPostings([url]),
    )

    assert url not in client.calls
    assert postings[0].url == url
    assert postings[0].title == "Solution Engineer"
    assert _is_listing_only(postings[0])


def test_avature_takes_a_known_postings_title_from_the_list_when_its_url_has_none():
    # jobs.siemens.com and careers.mt.com detail URLs carry only an id; the
    # first link's text is the title, a later "Learn more" link repeats the href.
    url = "https://jobs.example.com/en_US/careers/JobDetail/517332"
    client = _AvatureClient(
        {
            _AVATURE_SEARCH_URL: (
                f'<a class="link" href="{url}"> Inside Sales &amp; Support </a>'
                f'<a href="{url}">Learn more</a>'
            )
        }
    )

    postings = _fetch_avature(
        "Siemens", "jobs.example.com:en_US/careers:Switzerland||", client,
        known=KnownPostings([url]),
    )

    assert [p.title for p in postings] == ["Inside Sales & Support"]
    assert client.calls == [_AVATURE_SEARCH_URL]


def test_source_passes_known_postings_only_to_per_posting_connectors(monkeypatch):
    received = {}

    def per_posting(name, slug, client, known=None, market=None):
        received["workday"] = known
        return [RawPosting(source="workday", url="u1", title="t", company=name,
                           description="", raw={LISTING_ONLY: True}),
                RawPosting(source="workday", url="u2", title="t", company=name, description="d")]

    def single_call(name, slug, client):  # would raise TypeError if handed `known`
        return [RawPosting(source="greenhouse", url="u3", title="t", company=name, description="d")]

    monkeypatch.setitem(_FETCHERS, "workday", per_posting)
    monkeypatch.setitem(_FETCHERS, "greenhouse", single_call)
    known = KnownPostings(["u1"])
    result = CompanyPagesSource(
        [{"name": "A", "ats": "workday", "slug": "a:wd1:s"},
         {"name": "B", "ats": "greenhouse", "slug": "b"}],
        known=known,
    ).fetch()

    assert received["workday"] is known
    assert len(result.postings) == 3
    assert result.meta["listing_only"] == 1  # lands in runs.jsonl


def test_source_passes_market_only_to_country_scoped_connectors(monkeypatch):
    received = {}

    def scoped(name, slug, client, market=None):
        received["icims"] = market
        return []

    def unscoped(name, slug, client):  # would raise TypeError if handed `market`
        return []

    monkeypatch.setitem(_FETCHERS, "icims", scoped)
    monkeypatch.setitem(_FETCHERS, "greenhouse", unscoped)
    market = replace(CH, country="Elsewhere")
    CompanyPagesSource(
        [{"name": "A", "ats": "icims", "slug": "careers.example.com"},
         {"name": "B", "ats": "greenhouse", "slug": "b"}],
        market=market,
    ).fetch()

    assert received["icims"] is market


# --- Oracle Recruiting Cloud ---


def _oracle_req(req_id, primary="Pully, Switzerland", country="CH", secondary=()):
    return {
        "Id": req_id, "Title": f"Role {req_id}", "PrimaryLocation": primary,
        "PrimaryLocationCountry": country, "WorkplaceType": "", "PostedDate": "2026-11-04",
        "secondaryLocations": [{"Name": name, "CountryCode": code} for name, code in secondary],
    }


class _OracleClient:
    """Fake for the requisition search (paged by offset) and the per-posting
    detail call, keyed by requisition id; a missing id answers with no items,
    as a closed posting does."""

    def __init__(self, reqs, details, page_size=100):
        self._reqs, self._details, self._page_size = reqs, details, page_size
        self.detail_calls = 0
        self.search_calls = 0

    def get(self, url, params=None, headers=None):
        if url.endswith("/recruitingCEJobRequisitions"):
            self.search_calls += 1
            offset = int(params["finder"].split("offset=")[1].split(",")[0])
            page = self._reqs[offset:offset + self._page_size]
            return _Resp({"items": [{"TotalJobsCount": len(self._reqs), "requisitionList": page}]})
        self.detail_calls += 1
        req_id = params["finder"].split('Id="')[1].split('"')[0]
        detail = self._details.get(req_id)
        return _Resp({"items": [detail] if detail else []})


_ORACLE_SLUG = "tenant.fa.ocs.oraclecloud.com:CX_1"


def test_oracle_keeps_postings_with_any_site_in_the_market_and_reads_details():
    reqs = [
        _oracle_req("1", secondary=[("Geneva, Switzerland", "CH")]),
        _oracle_req("2", primary="Milan, Italy", country="IT", secondary=[("Lugano, Switzerland", "CH")]),
        _oracle_req("3", primary="Austin, TX", country="US"),
    ]
    details = {
        "1": {"ExternalDescriptionStr": "<p>About us</p>", "ExternalQualificationsStr": "<ul><li>Python</li></ul>"},
        "2": {"ExternalDescriptionStr": "<p>Ciao</p>"},
        "3": {"ExternalDescriptionStr": "<p>never fetched</p>"},
    }
    client = _OracleClient(reqs, details)
    postings = _fetch_oracle("ELCA", _ORACLE_SLUG, client)
    assert [p.location for p in postings] == [
        "Pully, Switzerland; Geneva, Switzerland",
        "Milan, Italy; Lugano, Switzerland",
    ]
    assert postings[0].url == "https://tenant.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/1"
    assert postings[0].description == "About us\n\nPython"
    assert client.detail_calls == 2  # the US role costs nothing


def test_oracle_scopes_to_the_market_it_is_given():
    reqs = [_oracle_req("1"), _oracle_req("2", primary="London", country="GB")]
    client = _OracleClient(reqs, {"2": {"ExternalDescriptionStr": "x"}})
    uk = replace(CH, code="uk", country="United Kingdom", country_code="GB")
    assert [p.url[-1] for p in _fetch_oracle("Acme", _ORACLE_SLUG, client, market=uk)] == ["2"]


def test_oracle_skips_the_detail_request_of_a_known_posting():
    known_url = "https://tenant.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/1"
    client = _OracleClient([_oracle_req("1")], {"1": {"ExternalDescriptionStr": "x"}})
    postings = _fetch_oracle("ELCA", _ORACLE_SLUG, client, known=KnownPostings([known_url]))
    assert client.detail_calls == 0
    assert postings[0].raw.get(LISTING_ONLY) and postings[0].title == "Role 1"


def test_oracle_skips_a_posting_closed_before_its_detail_call():
    client = _OracleClient([_oracle_req("1"), _oracle_req("2")], {"2": {"ExternalDescriptionStr": "x"}})
    assert [p.raw["id"] for p in _fetch_oracle("ELCA", _ORACLE_SLUG, client)] == ["2"]


def test_oracle_pages_until_the_total():
    reqs = [_oracle_req(str(i)) for i in range(5)]
    client = _OracleClient(reqs, {}, page_size=2)
    postings = _fetch_oracle("ELCA", _ORACLE_SLUG, client, known=LISTING_ROWS_ONLY)
    assert len(postings) == 5 and client.search_calls == 3


def test_oracle_rejects_a_malformed_slug():
    with pytest.raises(ValueError, match="host:site"):
        _fetch_oracle("ELCA", "tenant.fa.ocs.oraclecloud.com", _OracleClient([], {}))



# --- Phenom ---


_PH_BASE = "https://careers.acme.com/global/en"


def _ph_job(job_id, title, *locations, country="Switzerland"):
    return {
        "jobId": job_id,
        "title": title,
        "country": country,
        "multi_location": list(locations),
        "cityStateCountry": locations[0] if locations else "",
        "descriptionTeaser": f"Teaser for {title}",
        "category": "Research",
        "type": "Full time",
        "postedDate": "2026-11-30T00:00:00.000+0000",
    }


def _ph_search_page(jobs, total):
    ddo = {"siteConfig": {}, "eagerLoadRefineSearch": {"totalHits": total, "data": {"jobs": jobs}}}
    return f"<html><script>phApp.ddo = {json.dumps(ddo)}; phApp.x = 1;</script></html>"


def _ph_job_page(description):
    ld = {"@context": "https://schema.org", "@type": "JobPosting", "title": "x", "description": description}
    return f'<html><script type="application/ld+json">{json.dumps(ld)}</script></html>'


class _PhenomClient:
    """A Phenom site: search pages of ten by offset, and job pages by id."""

    def __init__(self, jobs, pages, page_size=10):
        self._jobs = jobs
        self._pages = pages  # job id -> description HTML; absent = 404
        self._page_size = page_size
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        if url == f"{_PH_BASE}/search-results":
            start = params.get("from", 0)
            page = self._jobs[start:start + self._page_size]
            return _TextResp(_ph_search_page(page, len(self._jobs)))
        job_id = url.rsplit("/", 1)[-1]
        if job_id not in self._pages:
            return _TextResp("gone", status=404)
        return _TextResp(_ph_job_page(self._pages[job_id]))

    def job_pages(self):
        return [url.rsplit("/", 1)[-1] for url, _ in self.calls if "/job/" in url]


class _TextResp:
    def __init__(self, text, status=200):
        self.text = text
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=None)


def test_phenom_reads_the_country_search_and_each_job_page():
    basel = _ph_job("R1", "Scientist", "Basel, Basel-City, Switzerland")
    multi = _ph_job("R2", "Engineer", "Rotkreuz, Zug, Switzerland", "Mannheim, Germany")
    abroad = _ph_job("R3", "Planner", "Mannheim, Germany", country="Germany")
    client = _PhenomClient([basel, multi, abroad], {"R1": "<p>Do &amp; lead</p>", "R2": "<p>Build</p>"})

    postings = _fetch_phenom("Acme", "careers.acme.com:global/en", client)

    assert [p.title for p in postings] == ["Scientist", "Engineer"]
    p = postings[0]
    assert (p.source, p.url) == ("phenom", f"{_PH_BASE}/job/R1")
    assert p.description == "Do & lead"
    assert p.location == "Basel, Basel-City, Switzerland"
    assert postings[1].location == "Rotkreuz, Zug, Switzerland; Mannheim, Germany"
    searches = [params for url, params in client.calls if url.endswith("/search-results")]
    assert searches == [{"qcountry": "Switzerland"}]
    # The German role never costs a job-page request.
    assert client.job_pages() == ["R1", "R2"]


def test_phenom_pages_by_offset_until_the_total():
    jobs = [_ph_job(f"R{i}", f"Role {i}", "Basel, Basel-City, Switzerland") for i in range(23)]
    client = _PhenomClient(jobs, {f"R{i}": "x" for i in range(23)})

    postings = _fetch_phenom("Acme", "careers.acme.com:/global/en/", client)

    assert len(postings) == 23
    offsets = [params.get("from", 0) for url, params in client.calls if url.endswith("/search-results")]
    assert offsets == [0, 10, 20]


def test_phenom_skips_the_job_page_of_a_known_posting():
    seen = _ph_job("R1", "Seen", "Basel, Basel-City, Switzerland")
    new = _ph_job("R2", "New", "Basel, Basel-City, Switzerland")
    client = _PhenomClient([seen, new], {"R2": "x"})
    known = KnownPostings([f"{_PH_BASE}/job/R1"])

    postings = _fetch_phenom("Acme", "careers.acme.com:global/en", client, known=known)

    assert [p.title for p in postings] == ["Seen", "New"]
    assert postings[0].raw == {LISTING_ONLY: True}
    assert client.job_pages() == ["R2"]


def test_phenom_skips_a_job_closed_since_the_search():
    client = _PhenomClient(
        [_ph_job("R1", "Alive", "Basel, Basel-City, Switzerland"), _ph_job("R2", "Closed", "Basel, Basel-City, Switzerland")],
        {"R1": "x"},
    )
    assert [p.title for p in _fetch_phenom("Acme", "careers.acme.com:global/en", client)] == ["Alive"]


def test_phenom_falls_back_to_the_teaser_without_a_job_posting():
    class NoLd(_PhenomClient):
        def get(self, url, params=None):
            if "/job/" in url:
                self.calls.append((url, {}))
                return _TextResp("<html>no structured data</html>")
            return super().get(url, params)

    client = NoLd([_ph_job("R1", "Scientist", "Basel, Basel-City, Switzerland")], {})
    (posting,) = _fetch_phenom("Acme", "careers.acme.com:global/en", client)
    assert posting.description == "Teaser for Scientist"


def test_phenom_rejects_a_slug_without_a_path():
    with pytest.raises(ValueError):
        _fetch_phenom("Acme", "careers.acme.com", _PhenomClient([], {}))


def test_phenom_pages_only_as_far_as_the_first_total():
    # Roche's search drops its country filter on some requests and then
    # counts the whole site (1,166); the read must stop at the Swiss total.
    class Widening(_PhenomClient):
        def get(self, url, params=None):
            resp = super().get(url, params)
            if url.endswith("/search-results") and params.get("from"):
                resp.text = resp.text.replace('"totalHits": 15', '"totalHits": 1166')
            return resp

    jobs = [_ph_job(f"R{i}", f"Role {i}", "Basel, Basel-City, Switzerland") for i in range(15)]
    client = Widening(jobs, {f"R{i}": "x" for i in range(15)})

    postings = _fetch_phenom("Acme", "careers.acme.com:global/en", client)

    assert len(postings) == 15
    assert len([u for u, _ in client.calls if u.endswith("/search-results")]) == 2


# --- Novartis ---


_NV_BASE = "https://www.novartis.com"


def _nv_row(req, title, country="Switzerland", site="Basel (City)"):
    return (
        '<tr class="odd" tabindex="0">'
        f'<td class="views-field views-field-field-job-title"><a href="/careers/career-search/job/details/{req}">{title}</a>'
        " Regular, Full time\n</td>"
        '<td class="views-field views-field-field-job-business-unit">Research</td>'
        f'<td class="views-field views-field-field-job-country">{country} <span class="alternative-locations"></span></td>'
        f'<td class="views-field views-field-field-job-work-location">{site}</td>'
        '<td class="views-field views-field-field-job-posted-date">Dec 02, 2026</td></tr>'
    )


def _nv_job_page(summary, role):
    return (
        '<div class="job_description"><h3 class="field_job_description_summary " > Summary </h3>'
        f'<div class="clearfix text-formatted field field--type-text-with-summary">{summary}</div></div>'
        '<div class="job_description"><h3 class="field_job_description " > About the Role </h3>'
        f'<div class="clearfix text-formatted field field--type-text-with-summary">{role}</div></div>'
    )


class _NovartisClient:
    """novartis.com: search pages of ten rows by page number, and job pages."""

    def __init__(self, rows, pages, page_size=10):
        self._rows = rows  # (req, title, country, site)
        self._pages = pages  # req -> (summary, role); absent = 404
        self._page_size = page_size
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        if url == f"{_NV_BASE}/careers/career-search":
            start = params.get("page", 0) * self._page_size
            body = "".join(_nv_row(*r) for r in self._rows[start:start + self._page_size])
            return _TextResp(f"<div>Showing {len(self._rows)} results</div><table>{body}</table>")
        req = url.rsplit("/", 1)[-1]
        if req not in self._pages:
            return _TextResp("gone", status=404)
        return _TextResp(_nv_job_page(*self._pages[req]))

    def job_pages(self):
        return [url.rsplit("/", 1)[-1] for url, _ in self.calls if "/job/details/" in url]


def test_novartis_reads_the_country_search_and_each_job_page():
    rows = [
        ("req-1-scientist", "Scientist", "Switzerland", "Basel (City)"),
        ("req-2-planner", "Planner &amp; Lead", "Switzerland", "Stein Aargau"),
    ]
    client = _NovartisClient(rows, {"req-1-scientist": ("Join us!", "<ul><li>Lead</li></ul>"), "req-2-planner": ("x", "y")})

    postings = _fetch_novartis("Novartis", "www.novartis.com", client)

    assert [p.title for p in postings] == ["Scientist", "Planner & Lead"]
    p = postings[0]
    assert (p.source, p.url) == ("novartis", f"{_NV_BASE}/careers/career-search/job/details/req-1-scientist")
    assert p.location == "Basel (City), Switzerland"
    assert p.description == "Summary\nJoin us!\n\nAbout the Role\nLead"
    assert p.raw == {"terms": "Regular, Full time", "function": "Research"}
    assert client.calls[0] == (
        f"{_NV_BASE}/careers/career-search",
        {"country[]": "LOC_CH", "order": "Job Title", "sort": "asc"},
    )


def test_novartis_pages_until_the_total():
    rows = [(f"req-{i}-role", f"Role {i}", "Switzerland", "Basel (City)") for i in range(23)]
    client = _NovartisClient(rows, {f"req-{i}-role": ("s", "r") for i in range(23)})

    postings = _fetch_novartis("Novartis", "www.novartis.com", client)

    assert len(postings) == 23
    pages = [params.get("page", 0) for url, params in client.calls if url.endswith("/career-search")]
    assert pages == [0, 1, 2]


def test_novartis_skips_known_postings_closed_ones_and_other_countries():
    rows = [
        ("req-1-seen", "Seen", "Switzerland", "Basel (City)"),
        ("req-2-closed", "Closed", "Switzerland", "Basel (City)"),
        ("req-3-abroad", "Abroad", "Ireland", "Dublin"),
        ("req-4-new", "New", "Switzerland", "Basel (City)"),
    ]
    client = _NovartisClient(rows, {"req-4-new": ("s", "r")})
    known = KnownPostings([f"{_NV_BASE}/careers/career-search/job/details/req-1-seen"])

    postings = _fetch_novartis("Novartis", "www.novartis.com", client, known=known)

    assert [p.title for p in postings] == ["Seen", "New"]
    assert postings[0].raw == {LISTING_ONLY: True}
    assert client.job_pages() == ["req-2-closed", "req-4-new"]


def test_novartis_rejects_a_slug_that_is_not_a_host():
    with pytest.raises(ValueError):
        _fetch_novartis("Novartis", "www.novartis.com/careers", _NovartisClient([], {}))


def test_novartis_reads_a_row_repeated_across_pages_once():
    rows = [(f"req-{i}-role", f"Role {i}", "Switzerland", "Basel (City)") for i in range(10)]
    rows += [rows[9]] + [(f"req-{i}-role", f"Role {i}", "Switzerland", "Basel (City)") for i in range(10, 12)]
    client = _NovartisClient(rows, {f"req-{i}-role": ("s", "r") for i in range(12)})

    postings = _fetch_novartis("Novartis", "www.novartis.com", client)

    assert len(postings) == 12
    assert client.job_pages().count("req-9-role") == 1


# --- Dynatrace ---

_DT_BASE = "https://www.dynatrace.com"


def _dt_result(job_id, title, country, cities, flex, description="<h2>Your role</h2><p>Build things</p>"):
    return {
        "title": title,
        "clickUri": f"{_DT_BASE}/careers/jobs/{job_id}/",
        "raw": {
            "country": [country],
            "office_locations": cities,
            "flex_option": [flex],
            "date": 1796398170000,
            "job_id": job_id,
            "description": description,
            "seniority": ["Experienced and Senior"],
            "team": ["Product Management"],
        },
    }


class _DynatraceClient:
    """dynatrace.com's Coveo proxy: one POST answers the whole search."""

    def __init__(self, results, total=None):
        self._results = results
        self._total = len(results) if total is None else total
        self.posts = []

    def post(self, url, json=None, headers=None):
        self.posts.append((url, json))
        return _Resp({"totalCount": self._total, "results": self._results})


def test_dynatrace_searches_the_market_country_in_one_call():
    client = _DynatraceClient([_dt_result("1432032600", "Software Engineer - K8s Operator", "Switzerland", ["Lucerne"], "Remote")])

    postings = _fetch_dynatrace("Dynatrace", "www.dynatrace.com", client)

    assert len(client.posts) == 1
    url, body = client.posts[0]
    assert url == f"{_DT_BASE}/api/coveo/search/"
    assert body["facets"] == [
        {"field": "country", "numberOfValues": 1000, "currentValues": [{"state": "selected", "value": "Switzerland"}]}
    ]
    p = postings[0]
    assert (p.source, p.url, p.company) == ("dynatrace", f"{_DT_BASE}/careers/jobs/1432032600/", "Dynatrace")
    assert p.title == "Software Engineer - K8s Operator"
    assert "Build things" in p.description and "<p>" not in p.description
    assert p.raw["refreshed"] == "2026-12-04"


def test_dynatrace_remote_posting_is_placed_by_country_not_its_nominal_city():
    # "Bern, Switzerland" on the page, work model Remote, and no Bern office:
    # the city must not reach the location line, or it resolves a canton and
    # the posting is judged by commute instead of by remote_countries.
    client = _DynatraceClient([_dt_result("1453158400", "Product Manager II", "Switzerland", ["Bern"], "Remote")])

    p = _fetch_dynatrace("Dynatrace", "www.dynatrace.com", client)[0]

    assert p.remote is True
    assert p.location == "Switzerland, Remote"
    assert CH.region_in(p.location) is None
    assert p.raw["office_locations"] == ["Bern"]
    assert p.raw["work_model"] == "Remote"


@pytest.mark.parametrize("flex", ["Hybrid", "Office Based"])
def test_dynatrace_office_and_hybrid_postings_keep_their_cities(flex):
    client = _DynatraceClient([_dt_result("1", "Engineer", "Austria", ["Linz", "Vienna"], flex)])

    p = _fetch_dynatrace("Dynatrace", "www.dynatrace.com", client, market=replace(CH, country="Austria"))[0]

    assert p.remote is False
    assert p.location == "Linz, Austria; Vienna, Austria"


def test_dynatrace_hybrid_posting_with_remote_as_its_office_falls_back_to_the_country():
    client = _DynatraceClient([_dt_result("1", "TAM", "Switzerland", ["Remote"], "Hybrid")])

    p = _fetch_dynatrace("Dynatrace", "www.dynatrace.com", client)[0]

    assert p.location == "Switzerland"
    assert p.remote is False


def test_dynatrace_drops_other_countries_if_the_facet_is_ignored():
    client = _DynatraceClient(
        [
            _dt_result("1", "Swiss", "Switzerland", ["Bern"], "Remote"),
            _dt_result("2", "American", "United States", ["Boston"], "Remote"),
        ]
    )

    postings = _fetch_dynatrace("Dynatrace", "www.dynatrace.com", client)

    assert [p.title for p in postings] == ["Swiss"]


def test_dynatrace_refuses_a_truncated_search():
    client = _DynatraceClient([_dt_result("1", "One", "Switzerland", ["Bern"], "Remote")], total=1500)

    with pytest.raises(ValueError):
        _fetch_dynatrace("Dynatrace", "www.dynatrace.com", client)


def test_dynatrace_rejects_a_slug_that_is_not_a_host():
    with pytest.raises(ValueError):
        _fetch_dynatrace("Dynatrace", "www.dynatrace.com/careers", _DynatraceClient([]))


@pytest.mark.parametrize(
    ("flex", "passes"),
    [("Remote", True), ("Hybrid", False), ("Office Based", False)],
)
def test_dynatrace_bern_posting_passes_a_zurich_commute_only_when_remote(flex, passes):
    from jobradar.models import Constraints
    from jobradar.search.filters import evaluate
    from jobradar.search.normalize import heuristic_normalize

    constraints = Constraints(
        allowed_countries=[],
        allowed_cities=[],
        allowed_cantons=["Zurich", "Zug"],
        remote_ok=False,
        min_percentage=80,
        max_percentage=100,
        max_office_days_per_week=None,
        requires_sponsorship=False,
        remote_countries=["Switzerland"],
    )
    client = _DynatraceClient([_dt_result("1453158400", "Product Manager II", "Switzerland", ["Bern"], flex)])
    raw = _fetch_dynatrace("Dynatrace", "www.dynatrace.com", client)[0]

    result = evaluate(heuristic_normalize(raw), constraints)

    assert result.passed is passes


# --- Vontobel -----------------------------------------------------------------

_VONTOBEL_LIST_URL = "https://www.vontobel.com/en-ch/about-vontobel/careers/open-positions/"


def _vontobel_card(job_id, title, department, city):
    # The page's markup, trimmed of classes and its clock icon.
    slug = title.lower().replace(" ", "-")
    return (
        f'<a title="{title}" data-trackingid="x" '
        f'href="/en-ch/about-vontobel/careers/open-positions/{job_id}-{slug}/">'
        f"<div><div><p>{title}</p><div><svg><path d='M16'></path></svg><p>6 days ago</p></div></div>"
        f"<div><p>{department}<!-- --> </p><p>{city}</p></div></div></a>"
    )


def _vontobel_url(job_id, title):
    return f"{_VONTOBEL_LIST_URL}{job_id}-{title.lower().replace(' ', '-')}/"


def _vontobel_page(title, description, city, country, blocks=None):
    """A posting's page: the ad in its marked blocks (by default the
    description as the teaser plus two more), and a JobPosting whose
    description is the teaser alone, as on the live site."""
    if blocks is None:
        blocks = [description, "<p><b>What would your role be?</b></p><ul><li><p>Advise</p></li></ul>",
                  "<p><b>What are we looking for?</b></p><ul><li><p>Italian</p></li></ul>"]
    names = ["teaser", "challenge", "qualifications"]
    ad = "".join(
        f'<div data-id="50887-job-{name}" class="c_text.regular [&_a]:bg-c_x">{block}</div>'
        for name, block in zip(names, blocks)
    )
    posting = {
        "@context": "https://schema.org", "@type": "JobPosting", "title": title,
        "description": description, "datePosted": "2026-09-21T06:00:04+00:00",
        # Weeks past on a posting the page still lists, as seen live.
        "validThrough": "2026-11-21T06:00:04+00:00", "employmentType": "FULL_TIME",
        "jobLocation": {"@type": "Place", "address": {
            "@type": "PostalAddress", "streetAddress": "Bleicherweg 21",
            "postalCode": "8022", "addressLocality": city, "addressCountry": country}},
    }
    return (
        f"<main><h1>{title}</h1><div><div>{ad}</div></div></main>"
        # Typed tags with an id ahead of the type, as on the live site.
        '<script id="schema-breadcrumbs" type="application/ld+json">{"@type": "BreadcrumbList"}</script>'
        f'<script id="schema-job" type="application/ld+json">{json.dumps(posting)}</script>'
    )


class _VontobelClient:
    """Fake serving the open-positions page and canned posting pages; a
    posting missing from `pages` answers 404, as a closed one does."""

    def __init__(self, listing_html, pages):
        self._listing = listing_html
        self._pages = pages
        self.calls: list[str] = []

    def get(self, url):
        self.calls.append(url)
        if url == _VONTOBEL_LIST_URL:
            return _HtmlResp(self._listing)
        page = self._pages.get(url)
        return _HtmlResp(page or "", status=200 if page is not None else 404)


def test_vontobel_reads_the_cards_and_each_postings_page():
    listing = "<main>" + "".join([
        _vontobel_card("9672", "Graphic Designer", "Strategy, Communications &amp; Brand", "Zürich"),
        _vontobel_card("9500", "Relationship Manager", "Wealth Management", "Lugano"),
        _vontobel_card("9400", "Analyst", "Asset Management", "Düsseldorf"),
    ]) + "</main>"
    pages = {
        _vontobel_url("9672", "Graphic Designer"): _vontobel_page(
            "Graphic Designer", "<p>Design &amp; brand</p>", "Zurich", "CH"),
        _vontobel_url("9500", "Relationship Manager"): _vontobel_page(
            "Relationship Manager", "<p>Clients</p>", "Lugano", "CH"),
        _vontobel_url("9400", "Analyst"): _vontobel_page(
            "Analyst", "<p>Funds</p>", "Düsseldorf", "DE"),
    }
    client = _VontobelClient(listing, pages)

    postings = _fetch_vontobel("Vontobel", "www.vontobel.com", client)

    assert [p.title for p in postings] == ["Graphic Designer", "Relationship Manager", "Analyst"]
    p = postings[0]
    assert p.source == "vontobel"
    assert p.url == _vontobel_url("9672", "Graphic Designer")
    assert p.company == "Vontobel"
    # all three ad blocks, not the JobPosting's teaser alone
    assert p.description.startswith("Design & brand")
    assert "What would your role be?" in p.description
    assert p.description.endswith("Italian")
    # the card's city, with the country named so the location gate can read it
    assert p.location == "Zürich, Switzerland"
    assert p.remote is None
    assert p.raw["department"] == "Strategy, Communications & Brand"
    assert p.raw["id"] == "9672"
    assert p.raw["date_posted"] == "2026-09-21T06:00:04+00:00"
    assert postings[1].location == "Lugano, Switzerland"
    assert postings[2].location == "Düsseldorf, DE"
    assert client.calls == [_VONTOBEL_LIST_URL, *pages]


def test_vontobel_skips_the_page_of_a_known_posting():
    seen = _vontobel_url("1", "Seen Role")
    listing = _vontobel_card("1", "Seen Role", "IT", "Zürich") + _vontobel_card("2", "New Role", "IT", "Basel")
    new = _vontobel_url("2", "New Role")
    client = _VontobelClient(listing, {new: _vontobel_page("New Role", "x", "Basel", "CH")})

    postings = _fetch_vontobel("Vontobel", "www.vontobel.com", client, known=KnownPostings([seen]))

    assert seen not in client.calls
    assert postings[0].raw.get(LISTING_ONLY) is True
    assert (postings[0].title, postings[0].location) == ("Seen Role", "Zürich")
    assert postings[1].location == "Basel, Switzerland"


def test_vontobel_skips_a_posting_closed_since_the_listing():
    listing = _vontobel_card("1", "Gone", "IT", "Zürich") + _vontobel_card("2", "Open", "IT", "Zürich")
    client = _VontobelClient(listing, {_vontobel_url("2", "Open"): _vontobel_page("Open", "x", "Zurich", "CH")})

    postings = _fetch_vontobel("Vontobel", "www.vontobel.com", client)

    assert [p.title for p in postings] == ["Open"]


def test_vontobel_falls_back_to_the_job_postings_description():
    listing = _vontobel_card("1", "Analyst", "IT", "Zürich")
    url = _vontobel_url("1", "Analyst")
    client = _VontobelClient(listing, {url: _vontobel_page("Analyst", "<p>Teaser only</p>", "Zurich", "CH", blocks=[])})

    (posting,) = _fetch_vontobel("Vontobel", "www.vontobel.com", client)

    assert posting.description == "Teaser only"


def test_vontobel_page_without_cards_is_a_failed_board():
    # A changed layout must not read as a bank with no openings.
    client = _VontobelClient("<main><h1>Open positions</h1></main>", {})
    with pytest.raises(ValueError, match="no job cards"):
        _fetch_vontobel("Vontobel", "www.vontobel.com", client)


def test_vontobel_rejects_a_slug_that_is_not_a_host():
    with pytest.raises(ValueError, match="site's host"):
        _fetch_vontobel("Vontobel", "www.vontobel.com/en-ch", _VontobelClient("", {}))


# --- Hitachi Energy -----------------------------------------------------------

_HE_HOST = "www.hitachienergy.com"
_HE_LIST_URL = (
    "https://www.hitachienergy.com/careers/open-jobs/_jcr_content/root/container/content_1/"
    "content/grid_0/joblist.listsearchresults.json"
)


def _he_url(job_id):
    return f"https://www.hitachienergy.com/careers/open-jobs/details/JID3-{job_id}"


def _he_item(job_id, title, location, remote="On-Site"):
    # An item as the job list gives it: every location on its own line, each
    # ending in a semicolon when there are several.
    return {
        "title": title, "publicationDate": "2026-12-08T00:00:00Z", "url": _he_url(job_id),
        "applyNowUrl": f"https://hitachi.wd1.myworkdayjobs.com/hitachi/job/Zurich/{title.replace(' ', '-')}_R0{job_id}/apply",
        "location": location, "primaryLocation": location.split(";")[0],
        "jobType": "Full time", "remoteType": remote, "contractType": "Regular",
        "experience": "Experienced", "jobFunction": "Quality",
    }


def _he_page(ad, teaser="Apply today at Hitachi Energy."):
    """A posting's page: the ad in its description block, then the apply
    button, and a JobPosting whose description is the teaser alone."""
    posting = {"@context": "https://schema.org/", "@type": "JobPosting", "title": "x", "description": teaser}
    block = (
        '<div class="cmp-job-details__description">'
        f'<div class="cmp-job-details__description-block">{ad}<p/></div>'
        '<div data-dm="button.apply-now" class="button"><a href="https://hitachi.wd1.myworkdayjobs.com/x/apply">'
        "<span>Apply now</span></a></div></div>"
    ) if ad is not None else ""
    return (
        f'<script type="application/ld+json">{json.dumps(posting)}</script>'
        f"<main><h1>Open Jobs</h1>{block}</main>"
        '<div class="cmp-job-details__table">Location Zurich</div>'
    )


class _HitachiEnergyClient:
    """Fake serving the job list a page at a time, as {offset: (items,
    loadMore)}, and canned posting pages; a posting missing from `pages`
    answers 404, as a closed one does."""

    def __init__(self, lists, pages, total=None):
        self._lists = lists
        self._pages = pages
        self._total = total if total is not None else sum(len(items) for items, _ in lists.values())
        self.calls: list[str] = []
        self.list_params: list[dict] = []

    def get(self, url, params=None, headers=None):
        self.calls.append(url)
        if url == _HE_LIST_URL:
            self.list_params.append(dict(params))
            items, more = self._lists.get(params["offset"], ([], False))
            return _Resp({"title": "", "items": items, "filterFields": [], "loadMore": more,
                          "jobListingUrl": "", "totalNumber": self._total})
        page = self._pages.get(url)
        if isinstance(page, _Resp):
            return page
        return _HtmlResp(page or "", status=200 if page is not None else 404)


def test_hitachi_energy_reads_every_list_page_and_each_postings_page():
    lists = {
        0: ([_he_item("1", "Quality Specialist", "Zurich, Zurich, Switzerland"),
             _he_item("2", "Quality Manager", "Vaesteras, Vastmanland County, Sweden;\nBaden, Aargau, Switzerland;\n"
                      "Bengaluru, Karnataka, India")], True),
        2: ([_he_item("3", "Field Engineer", "Remote - Zurich, Switzerland", remote="Remote")], False),
    }
    pages = {
        _he_url("1"): _he_page("<p><b>The opportunity</b></p><br /><ul><li>Root causes &amp; fixes</li></ul>"
                               "<p><b>Your background</b></p><ul><li>German</li></ul>"),
        _he_url("2"): _he_page("<p>Lead quality</p>"),
        _he_url("3"): _he_page("<p>Commission plants</p>"),
    }
    client = _HitachiEnergyClient(lists, pages)

    postings = _fetch_hitachi_energy("Hitachi Energy", _HE_HOST, client)

    assert [p.title for p in postings] == ["Quality Specialist", "Quality Manager", "Field Engineer"]
    # filtered to the market's country, paged by the number of items read
    assert client.list_params == [
        {"location": "Switzerland", "offset": 0, "calculatedOffset": 0},
        {"location": "Switzerland", "offset": 2, "calculatedOffset": 2},
    ]
    p = postings[0]
    assert (p.source, p.url, p.company) == ("hitachi_energy", _he_url("1"), "Hitachi Energy")
    # the whole ad block, up to the apply button, not the JobPosting's teaser
    assert p.description.startswith("The opportunity")
    assert "Root causes & fixes" in p.description
    assert p.description.endswith("German")
    assert "Apply now" not in p.description
    assert p.location == "Zurich, Zurich, Switzerland"
    assert p.remote is False
    assert p.raw["id"] == "JID3-1"
    assert p.raw["requisition"] == "R01"
    assert p.raw["date_posted"] == "2026-12-08"
    assert p.raw["job_function"] == "Quality"
    # every location the posting is open in, so the gate sees the Swiss one
    assert postings[1].location == (
        "Vaesteras, Vastmanland County, Sweden; Baden, Aargau, Switzerland; Bengaluru, Karnataka, India"
    )
    assert postings[2].remote is True
    assert client.calls == [_HE_LIST_URL, _HE_LIST_URL, *pages]


def test_hitachi_energy_skips_the_page_of_a_known_posting():
    lists = {0: ([_he_item("1", "Seen Role", "Zurich, Zurich, Switzerland"),
                  _he_item("2", "New Role", "Baden, Aargau, Switzerland")], False)}
    client = _HitachiEnergyClient(lists, {_he_url("2"): _he_page("<p>x</p>")})

    postings = _fetch_hitachi_energy("Hitachi Energy", _HE_HOST, client, known=KnownPostings([_he_url("1")]))

    assert _he_url("1") not in client.calls
    assert postings[0].raw.get(LISTING_ONLY) is True
    assert (postings[0].title, postings[0].location) == ("Seen Role", "Zurich, Zurich, Switzerland")
    assert postings[1].description == "x"


def test_hitachi_energy_skips_a_posting_closed_since_the_listing():
    lists = {0: ([_he_item("1", "Gone", "Zurich, Zurich, Switzerland"),
                  _he_item("2", "Open", "Zurich, Zurich, Switzerland")], False)}
    client = _HitachiEnergyClient(lists, {_he_url("2"): _he_page("<p>x</p>")})

    postings = _fetch_hitachi_energy("Hitachi Energy", _HE_HOST, client)

    assert [p.title for p in postings] == ["Open"]


def test_hitachi_energy_challenged_posting_page_ends_the_board():
    lists = {0: ([_he_item("1", "Role", "Zurich, Zurich, Switzerland")], False)}
    client = _HitachiEnergyClient(lists, {_he_url("1"): _ChallengedResp(_he_url("1"))})

    with pytest.raises(httpx.HTTPStatusError):
        _fetch_hitachi_energy("Hitachi Energy", _HE_HOST, client)


def test_hitachi_energy_falls_back_to_the_job_postings_description():
    lists = {0: ([_he_item("1", "Role", "Zurich, Zurich, Switzerland")], False)}
    client = _HitachiEnergyClient(lists, {_he_url("1"): _he_page(None, teaser="<p>Teaser only</p>")})

    (posting,) = _fetch_hitachi_energy("Hitachi Energy", _HE_HOST, client)

    assert posting.description == "Teaser only"


def test_hitachi_energy_drops_postings_outside_the_market_country():
    # Only reachable if the endpoint ignored its country filter.
    lists = {0: ([_he_item("1", "Swiss", "Zurich, Zurich, Switzerland"),
                  _he_item("2", "Indian", "Chennai, Tamil Nadu, India")], False)}
    client = _HitachiEnergyClient(lists, {_he_url("1"): _he_page("<p>x</p>"), _he_url("2"): _he_page("<p>y</p>")})

    postings = _fetch_hitachi_energy("Hitachi Energy", _HE_HOST, client)

    assert [p.title for p in postings] == ["Swiss"]
    assert _he_url("2") not in client.calls


def test_hitachi_energy_list_that_never_ends_is_a_failed_board():
    # Every country's postings, page after page: the filter was ignored.
    class Endless(_HitachiEnergyClient):
        def get(self, url, params=None, headers=None):
            self.calls.append(url)
            n = params["offset"]
            return _Resp({"items": [_he_item(str(n), "Role", "Chennai, India")], "loadMore": True,
                          "totalNumber": 10_000})

    with pytest.raises(ValueError, match="country filter"):
        _fetch_hitachi_energy("Hitachi Energy", _HE_HOST, Endless({}, {}))


def test_hitachi_energy_list_without_items_is_a_failed_board():
    class Changed(_HitachiEnergyClient):
        def get(self, url, params=None, headers=None):
            return _Resp({"errorCode": "x"})

    with pytest.raises(ValueError, match="without items"):
        _fetch_hitachi_energy("Hitachi Energy", _HE_HOST, Changed({}, {}))


def test_hitachi_energy_rejects_a_slug_that_is_not_a_host():
    with pytest.raises(ValueError, match="site's host"):
        _fetch_hitachi_energy("Hitachi Energy", "www.hitachienergy.com/careers", _HitachiEnergyClient({}, {}))


def test_hitachi_energy_is_scoped_to_the_market():
    assert is_scoped_to_market("hitachi_energy")
