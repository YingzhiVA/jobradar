import httpx

from jobradar.search.sources.company_pages import KnownPostings
from jobradar.search.sources.eth import (
    _add_descriptions,
    _extract_csrf,
    _location_from_details,
    _parse_detail,
    _parse_listing,
)

# A trimmed but faithful copy of the real jobs.ethz.ch listing markup.
_LISTING = """
<ul id="w1" class="job-ad__wrapper">
<div data-key="11781">
<li class="job-ad__item__wrapper" role="article" tabindex="0">
    <a href="/job/view/JOPG_ethz_QFD5UY3P2lUjL0BcCR" class="job-ad__item__link" target="_blank">
        <div>
            <h3 class="job-ad__item__title">
                Head of AI Center Operations            </h3>
            <div class="job-ad__item__details">
                80%-100%, Zurich, fixed-term            </div>
            <div class="job-ad__item__company">
                18.06.2026                 |                 ETH AI Center            </div>
        </div>
    </a>
</li>
</div>
</ul>
"""


def test_extract_csrf():
    html = '<input type="hidden" name="_csrf-frontend" value="abc123token">'
    assert _extract_csrf(html) == "abc123token"


def test_extract_csrf_missing():
    assert _extract_csrf("<html>no token</html>") == ""


def test_location_from_details():
    assert _location_from_details("80%-100%, Zurich, fixed-term") == "Zurich"
    assert _location_from_details("Zurich") == "Zurich"
    assert _location_from_details("") is None


def test_parse_listing_extracts_fields():
    postings = _parse_listing(_LISTING)
    assert len(postings) == 1
    p = postings[0]
    assert p.source == "eth_jobs"
    assert p.url == "https://jobs.ethz.ch/job/view/JOPG_ethz_QFD5UY3P2lUjL0BcCR"
    assert p.title == "Head of AI Center Operations"
    assert p.company == "ETH Zürich"
    assert p.location == "Zurich"
    assert "ETH AI Center" in p.description  # department captured
    assert p.raw["department"] == "ETH AI Center"


def test_parse_listing_empty():
    assert _parse_listing("<html>no jobs</html>") == []


# A trimmed copy of a real jobs.ethz.ch posting page's description section.
_DETAIL = """
<section class="description" aria-labelledby="job-title">
    <h1 class="description__title" id="job-title">Head of AI Center Operations</h1>
    <h4 aria-label="80%-100%, Zurich, fixed-term">80%-100%, Zurich, fixed-term</h4>
    <div class="description__print_section do_not_display_in_print">
        <a href="javascript:window.print()" class="subscription__link__wrapper" aria-label="Print">
            <span aria-hidden="true" class="material-icons left">print</span>Print&nbsp;</a>
    </div>
    <div class="paragraph description__paragraph" role="region" aria-label="Job description">
        <h2 class="h2">Job description</h2><ul><li>Run the centre&#39;s operations</li></ul>
    </div>
    <div class="paragraph description__paragraph" role="region" aria-label="Profile">
        <h2 class="h2 description__profile">Profile</h2><ul><li>Five years in research management</li></ul>
    </div>
</section>
<footer>About ETH Zurich</footer>
"""


def test_parse_detail_reads_the_description_section_without_the_print_link():
    text = _parse_detail(_DETAIL)
    assert "Run the centre's operations" in text and "Five years in research management" in text
    assert "print" not in text.lower() and "About ETH" not in text


def test_parse_detail_without_a_description_section():
    assert _parse_detail("<html>Not found</html>") == ""


class _Resp:
    def __init__(self, text, status=200):
        self.text = text
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=None)


class _Client:
    def __init__(self, pages):
        self.pages = pages
        self.asked = []

    def get(self, url):
        self.asked.append(url)
        return self.pages.get(url, _Resp("", 404))


def test_new_postings_get_their_page_text_and_seen_ones_no_request():
    # Regression: scored on the listing stub alone, two ETH postings came back
    # with an empty checklist on every run from 2026-11-27.
    new, seen = _parse_listing(_LISTING)[0], _parse_listing(_LISTING)[0]
    seen.url += "-seen"
    stub = seen.description
    client = _Client({new.url: _Resp(_DETAIL)})

    _add_descriptions([new, seen], client, KnownPostings([seen.url]))

    assert "Five years in research management" in new.description
    assert seen.description == stub and client.asked == [new.url]


def test_a_failed_posting_page_keeps_the_listing_stub():
    posting = _parse_listing(_LISTING)[0]
    stub = posting.description
    _add_descriptions([posting], _Client({}), KnownPostings())
    assert posting.description == stub
