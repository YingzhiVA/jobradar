import json
from datetime import date

import httpx

import jobradar.discovery.discover as discover_mod
from jobradar.discovery.discover import (
    CompanyMatch,
    _slug_candidates,
    discover,
    load_seed_companies,
    probe_company,
    render_suggestions_yaml,
    search_company_names,
)


class _FakeResponse:
    def __init__(
        self, status_code: int, json_data: dict | list | None = None, text: str = "",
        headers: dict[str, str] | None = None,
    ):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text
        self.headers = headers or {}

    def json(self):
        if self._json_data is None:
            raise ValueError("no json body")
        return self._json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=None)


class _FakeClient:
    """Duck-typed stand-in for httpx.Client: maps exact URLs to canned
    responses, 404s anything else. Keeps probe_company's tests hermetic
    instead of depending on live ATS APIs staying up/unchanged.
    """

    def __init__(self, responses: dict[str, _FakeResponse]):
        self._responses = responses
        self.requested: list[str] = []

    def get(self, url: str, params: dict | None = None) -> _FakeResponse:
        self.requested.append(url)
        return self._responses.get(url, _FakeResponse(404))


def _join_page(company: dict, items: list | None = None) -> _FakeResponse:
    """A join.com company page, whose company and first page of jobs live in
    an embedded Next.js blob."""
    jobs = {"items": items or [], "pagination": {"pageCount": 1 if items else 0}}
    payload = {"props": {"pageProps": {"pageData": {"company": company, "jobs": jobs}}}}
    return _FakeResponse(
        200,
        text='<html><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(payload)}</script></html>",
    )


def test_slug_candidates_strips_legal_suffixes_and_dedupes():
    # Real ATS slugs drop legal-entity suffixes entirely (companies use
    # "stripe", not "stripeinc"), so the suffix-stripped core name should be
    # the first (highest-priority) candidate.
    candidates = _slug_candidates("Example Corp Inc.")
    assert candidates[0] == "example"
    assert len(candidates) == len(set(candidates))  # no duplicates


def test_slug_candidates_handles_simple_name():
    assert _slug_candidates("Acme") == ["acme"]


def test_probe_company_finds_greenhouse_match_and_reports_verified_name():
    fake_client = _FakeClient(
        {
            "https://boards-api.greenhouse.io/v1/boards/stripe/jobs": _FakeResponse(
                200, {"jobs": [{"company_name": "Stripe"}]}
            ),
        }
    )
    match = probe_company("Stripe", fake_client)
    assert match == CompanyMatch(
        name="Stripe", ats="greenhouse", slug="stripe", verified_company_name="Stripe"
    )


def test_probe_company_finds_lever_match_with_no_verified_name():
    # Lever doesn't expose a company-name field, so verified_company_name stays None
    # even on a real match.
    fake_client = _FakeClient(
        {"https://api.lever.co/v0/postings/acme?mode=json": _FakeResponse(200, [{"text": "PM"}])}
    )
    match = probe_company("Acme", fake_client)
    assert match == CompanyMatch(name="Acme", ats="lever", slug="acme", verified_company_name=None)


def test_probe_company_rejects_empty_lever_board():
    # An empty board proves nothing and must not match — otherwise it shadows a
    # live board on a later ATS (the generalized join-shadowing bug).
    fake_client = _FakeClient(
        {"https://api.lever.co/v0/postings/acme?mode=json": _FakeResponse(200, [])}
    )
    assert probe_company("Acme", fake_client) is None


def test_probe_company_empty_board_does_not_shadow_a_live_one():
    # lever is probed before smartrecruiters; an empty lever board must not win
    # over a live smartrecruiters board.
    fake_client = _FakeClient(
        {
            "https://api.lever.co/v0/postings/acme?mode=json": _FakeResponse(200, []),
            "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=1": _FakeResponse(
                200, {"totalFound": 2, "content": [{"company": {"name": "Acme AG"}}]}
            ),
        }
    )
    match = probe_company("Acme", fake_client)
    assert match == CompanyMatch(
        name="Acme", ats="smartrecruiters", slug="acme", verified_company_name="Acme AG"
    )


def test_probe_company_skip_passes_over_the_configured_board():
    # Re-probe use: skip a company's own (empty) configured board to find where
    # it moved.
    fake_client = _FakeClient(
        {
            "https://api.lever.co/v0/postings/acme?mode=json": _FakeResponse(200, [{"text": "PM"}]),
            "https://apply.workable.com/api/v1/widget/accounts/acme?details=true": _FakeResponse(
                200, {"name": "Acme AG", "jobs": [{"title": "PM"}]}
            ),
        }
    )
    # Without skip, lever (earlier, and now non-empty) wins.
    assert probe_company("Acme", fake_client).ats == "lever"
    # Skipping lever/acme finds the workable board instead.
    match = probe_company("Acme", fake_client, skip=("lever", "acme"))
    assert match == CompanyMatch(
        name="Acme", ats="workable", slug="acme", verified_company_name="Acme AG"
    )


def test_probe_company_skip_accepts_a_set_of_rejected_boards():
    # The permanent slug-collision fix: a live collision board (real ads, same
    # slug every run) can only be stopped by an explicit rejection. probe_company
    # takes a set of (ats, slug) pairs to skip; the collision then never matches.
    fake_client = _FakeClient(
        {
            "https://api.ashbyhq.com/posting-api/job-board/hamilton": _FakeResponse(
                200, {"jobs": [{"title": "Underwriter"}]}  # wrong-company collision, has ads
            ),
        }
    )
    # Without the rejection, the collision board matches.
    assert probe_company("Hamilton", fake_client).ats == "ashby"
    # With it rejected, nothing else exists -> no match.
    assert probe_company("Hamilton", fake_client, skip={("ashby", "hamilton")}) is None


def test_probe_company_rejection_does_not_block_the_real_board_on_another_ats():
    # Rejecting the collision must still let a genuine board on a later ATS win.
    fake_client = _FakeClient(
        {
            "https://api.ashbyhq.com/posting-api/job-board/acme": _FakeResponse(
                200, {"jobs": [{"title": "Wrong Co role"}]}
            ),
            "https://apply.workable.com/api/v1/widget/accounts/acme?details=true": _FakeResponse(
                200, {"name": "Acme AG", "jobs": [{"title": "PM"}]}
            ),
        }
    )
    match = probe_company("Acme", fake_client, skip={("ashby", "acme")})
    assert match == CompanyMatch(
        name="Acme", ats="workable", slug="acme", verified_company_name="Acme AG"
    )


def test_probe_company_returns_none_when_no_slug_matches():
    fake_client = _FakeClient({})  # everything 404s
    assert probe_company("Definitely Not A Real Company Xyz123", fake_client) is None


def test_probe_company_finds_join_match_when_the_company_has_ads():
    fake_client = _FakeClient(
        {
            "https://join.com/companies/acme": _join_page(
                {"id": 42, "name": "Acme AG", "domain": "acme"}, [{"id": 1, "title": "PM"}]
            ),
        }
    )
    match = probe_company("Acme", fake_client)
    assert match == CompanyMatch(
        name="Acme", ats="join", slug="acme", verified_company_name="Acme AG"
    )


def test_probe_company_rejects_join_company_page_with_no_ads():
    # join.com serves a profile page for companies that were never customers, so
    # the page's existence proves nothing. Matching on it alone pinned 26 real
    # companies to a board that never returns a posting.
    fake_client = _FakeClient(
        {
            "https://join.com/companies/acme": _join_page(
                {"id": 42, "name": "Acme AG", "domain": "acme"}
            ),
        }
    )
    assert probe_company("Acme", fake_client) is None


def test_probe_company_adless_join_page_does_not_shadow_a_real_board():
    # The failure that mattered: join is probed BEFORE smartrecruiters and the
    # first hit wins, so an empty join profile used to mask a live board.
    fake_client = _FakeClient(
        {
            "https://join.com/companies/acme": _join_page(
                {"id": 42, "name": "Acme AG", "domain": "acme"}
            ),
            "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=1": _FakeResponse(
                200, {"totalFound": 3, "content": [{"company": {"name": "Acme AG"}}]}
            ),
        }
    )
    match = probe_company("Acme", fake_client)
    assert match == CompanyMatch(
        name="Acme", ats="smartrecruiters", slug="acme", verified_company_name="Acme AG"
    )


def test_probe_company_finds_recruitee_match_and_reports_verified_name():
    fake_client = _FakeClient(
        {
            "https://acme.recruitee.com/api/offers/": _FakeResponse(
                200, {"offers": [{"company_name": "Acme Inc"}]}
            ),
        }
    )
    match = probe_company("Acme", fake_client)
    assert match == CompanyMatch(
        name="Acme", ats="recruitee", slug="acme", verified_company_name="Acme Inc"
    )


def test_probe_company_finds_teamtailor_match_and_reports_verified_name():
    fake_client = _FakeClient(
        {
            "https://acme.teamtailor.com/jobs.json": _FakeResponse(
                200, {"items": [{"_jobposting": {"hiringOrganization": {"name": "Acme Inc"}}}]}
            ),
        }
    )
    match = probe_company("Acme", fake_client)
    assert match == CompanyMatch(
        name="Acme", ats="teamtailor", slug="acme", verified_company_name="Acme Inc"
    )


def test_probe_company_finds_breezy_match_and_reports_verified_name():
    fake_client = _FakeClient(
        {
            "https://acme.breezy.hr/json": _FakeResponse(
                200, [{"name": "Engineer", "company": {"name": "Acme AG", "friendly_id": "acme"}}]
            ),
        }
    )
    match = probe_company("Acme", fake_client)
    assert match == CompanyMatch(
        name="Acme", ats="breezy", slug="acme", verified_company_name="Acme AG"
    )


def test_probe_company_ignores_empty_breezy_board():
    fake_client = _FakeClient({"https://acme.breezy.hr/json": _FakeResponse(200, [])})
    assert probe_company("Acme", fake_client) is None


def test_probe_company_finds_workable_match_and_reports_verified_name():
    fake_client = _FakeClient(
        {
            "https://apply.workable.com/api/v1/widget/accounts/acme?details=true": _FakeResponse(
                200, {"name": "Acme Inc", "jobs": [{"title": "PM"}]}
            ),
        }
    )
    match = probe_company("Acme", fake_client)
    assert match == CompanyMatch(
        name="Acme", ats="workable", slug="acme", verified_company_name="Acme Inc"
    )


def test_probe_company_ignores_workable_200_with_no_jobs():
    # Workable answers 200 for any slug; jobs=[] means not a real/active account.
    fake_client = _FakeClient(
        {
            "https://apply.workable.com/api/v1/widget/accounts/acme?details=true": _FakeResponse(
                200, {"name": "Acme", "jobs": []}
            ),
        }
    )
    assert probe_company("Acme", fake_client) is None


def test_probe_company_finds_bamboohr_match():
    # BambooHR exposes no company_name, so verified_company_name stays None.
    fake_client = _FakeClient(
        {
            "https://acme.bamboohr.com/careers/list": _FakeResponse(
                200, {"meta": {"totalCount": 1}, "result": [{"id": "1"}]}
            ),
        }
    )
    match = probe_company("Acme", fake_client)
    assert match == CompanyMatch(name="Acme", ats="bamboohr", slug="acme", verified_company_name=None)


def test_probe_company_rejects_empty_bamboohr_board():
    # A BambooHR customer with no current openings returns `result: []`; that's
    # a real board but nothing to act on, so it must not match (and must not
    # shadow a live board elsewhere).
    fake_client = _FakeClient(
        {"https://acme.bamboohr.com/careers/list": _FakeResponse(200, {"result": []})}
    )
    assert probe_company("Acme", fake_client) is None


def test_probe_company_ignores_bamboohr_redirect_for_unknown_slug():
    # A non-customer BambooHR subdomain 302-redirects to the marketing site;
    # status != 200 -> not a match.
    fake_client = _FakeClient({"https://bogus.bamboohr.com/careers/list": _FakeResponse(302)})
    assert probe_company("bogus", fake_client) is None


def test_probe_company_finds_personio_match():
    xml = "<workzag-jobs><position><id>1</id></position></workzag-jobs>"
    fake_client = _FakeClient(
        {"https://planted.jobs.personio.de/xml": _FakeResponse(200, text=xml)}
    )
    match = probe_company("Planted", fake_client)
    assert match == CompanyMatch(name="Planted", ats="personio", slug="planted")


def test_probe_company_rejects_empty_personio_board():
    # Valid <workzag-jobs> root but no <position> ads -> not a match.
    fake_client = _FakeClient(
        {"https://planted.jobs.personio.de/xml": _FakeResponse(200, text="<workzag-jobs></workzag-jobs>")}
    )
    assert probe_company("Planted", fake_client) is None


def test_probe_company_ignores_personio_redirect_for_unknown_slug():
    # A non-existent Personio slug 307-redirects; status != 200 -> not a match.
    fake_client = _FakeClient({"https://bogus.jobs.personio.de/xml": _FakeResponse(307)})
    assert probe_company("bogus", fake_client) is None


def test_probe_company_finds_smartrecruiters_match_and_reports_verified_name():
    fake_client = _FakeClient(
        {
            "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=1": _FakeResponse(
                200, {"totalFound": 5, "content": [{"company": {"name": "Acme Inc"}}]}
            ),
        }
    )
    match = probe_company("Acme", fake_client)
    assert match == CompanyMatch(
        name="Acme", ats="smartrecruiters", slug="acme", verified_company_name="Acme Inc"
    )


def test_probe_company_ignores_smartrecruiters_200_with_zero_totalfound():
    # SmartRecruiters answers 200 for any slug; totalFound=0 means it doesn't
    # actually exist and must NOT be treated as a match.
    fake_client = _FakeClient(
        {
            "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=1": _FakeResponse(
                200, {"totalFound": 0, "content": []}
            ),
        }
    )
    assert probe_company("Acme", fake_client) is None


def test_probe_company_skips_ashby_response_missing_jobs_key():
    # A 200 with an unexpected shape shouldn't be treated as a match.
    fake_client = _FakeClient(
        {"https://api.ashbyhq.com/posting-api/job-board/acme": _FakeResponse(200, {"unexpected": True})}
    )
    assert probe_company("Acme", fake_client) is None


# --- web_search company-name discovery ---


class _LLMBlock:
    def __init__(self, text):
        self.type = "text"
        self.text = text


class _LLMResponse:
    def __init__(self, blocks):
        self.content = blocks


class _LLMClient:
    """Duck-typed Anthropic client: with_options().messages.create() returns a
    canned response, or raises if `exc` is set.
    """

    def __init__(self, text=None, exc=None):
        self._text = text
        self._exc = exc

    def with_options(self, **kwargs):
        return self

    @property
    def messages(self):
        return self

    def create(self, **kwargs):
        if self._exc is not None:
            raise self._exc
        return _LLMResponse([_LLMBlock(self._text)])


def test_search_company_names_parses_json():
    client = _LLMClient(text='Here you go:\n{"companies": ["Acme", "Beta AG"]}')
    assert search_company_names(client, intent="x") == ["Acme", "Beta AG"]


def test_search_company_names_unparseable_returns_empty():
    assert search_company_names(_LLMClient(text="I found nothing useful."), intent="x") == []


def test_search_company_names_degrades_on_exception():
    assert search_company_names(_LLMClient(exc=RuntimeError("timeout")), intent="x") == []


def test_discover_merges_and_dedupes_both_sources(monkeypatch):
    monkeypatch.setattr(
        discover_mod, "search_company_names", lambda c, intent, exclude=None, market=None: ["beta", "Gamma"]
    )
    probed = []

    def fake_probe(name, client, skip=None, refused=None):
        probed.append(name)
        if name == "Gamma":
            return None  # not on any ATS
        return CompanyMatch(name=name, ats="greenhouse", slug=name.lower())

    monkeypatch.setattr(discover_mod, "probe_company", fake_probe)

    matches = discover(
        [{"name": "Acme"}],
        client=object(),
        use_web_search=True,
        web_intent="",
        seed_names=["Acme", "Beta"],
    )

    # Acme already configured -> dropped; "beta" is a case-dup of "Beta" -> deduped.
    assert probed == ["Beta", "Gamma"]
    assert [m.name for m in matches] == ["Beta"]


def test_load_seed_companies_ignores_comments_and_blanks(tmp_path):
    path = tmp_path / "seed.txt"
    path.write_text("# header\n\nScandit\nWingtra  # ETH spin-off\n\n  \n# trailing\n")
    assert load_seed_companies(path) == ["Scandit", "Wingtra"]


def test_load_seed_companies_missing_file(tmp_path):
    assert load_seed_companies(tmp_path / "nope.txt") == []


def test_discover_probes_seed_names(monkeypatch):
    probed = []

    def fake_probe(name, client, skip=None, refused=None):
        probed.append(name)
        return CompanyMatch(name=name, ats="lever", slug=name.lower())

    monkeypatch.setattr(discover_mod, "probe_company", fake_probe)

    matches = discover(
        [], client=object(), use_web_search=False, seed_names=["Scandit", "Wingtra"]
    )
    assert probed == ["Scandit", "Wingtra"]
    assert [m.name for m in matches] == ["Scandit", "Wingtra"]


def test_discover_skips_web_search_when_disabled(monkeypatch):
    called = {"search": False}

    def fake_search(c, intent, exclude=None, market=None):
        called["search"] = True
        return ["ShouldNotAppear"]

    monkeypatch.setattr(discover_mod, "search_company_names", fake_search)
    monkeypatch.setattr(discover_mod, "probe_company", lambda n, c, skip=None, refused=None: None)

    discover([], client=object(), use_web_search=False, seed_names=["Acme"])
    assert called["search"] is False



def test_discover_treats_catalogue_companies_as_known(monkeypatch):
    # A company the shared list already has is never re-probed or suggested,
    # whether it came from the seed list or from web search, and the search is
    # told not to spend its answer on it.
    captured = {}

    def fake_search(c, intent, exclude=None, market=None):
        captured["exclude"] = exclude
        return ["frontify", "NewCo"]

    probed = []
    monkeypatch.setattr(discover_mod, "search_company_names", fake_search)
    monkeypatch.setattr(discover_mod, "probe_company", lambda n, c, skip=None, refused=None: probed.append(n) or None)

    discover([], client=object(), seed_names=["Verity"], catalog_names=["Frontify", "Verity"])

    assert probed == ["NewCo"]
    assert {"Frontify", "Verity"} <= set(captured["exclude"])

def test_discover_skips_ledger_known_and_records_outcomes(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from jobradar.discovery import discovery_ledger

    now = datetime(2026, 6, 17, tzinfo=timezone.utc)
    monkeypatch.setattr(
        discover_mod,
        "search_company_names",
        lambda c, intent, exclude=None, market=None: ["Matched Co", "FreshDrop", "StaleDrop", "NewCo"],
    )

    probed = []

    def fake_probe(name, client, skip=None, refused=None):
        probed.append(name)
        return CompanyMatch(name=name, ats="lever", slug=name.lower()) if name == "NewCo" else None

    monkeypatch.setattr(discover_mod, "probe_company", fake_probe)

    v = discover_mod._PROBE_VERSION
    ledger = {}
    discovery_ledger.record(ledger, "Matched Co", "matched", now, v)
    discovery_ledger.record(ledger, "FreshDrop", "dropped", now - timedelta(days=5), v)
    discovery_ledger.record(ledger, "StaleDrop", "dropped", now - timedelta(days=40), v)

    matches = discover(
        [], client=object(), use_web_search=True, ledger=ledger, now=now, ttl_days=30
    )

    # Matched + fresh drop are skipped; stale drop is re-probed; NewCo is probed.
    assert probed == ["StaleDrop", "NewCo"]
    assert [m.name for m in matches] == ["NewCo"]
    # Outcomes recorded: NewCo matched, StaleDrop refreshed as dropped at `now`.
    assert ledger["newco"]["outcome"] == "matched"
    assert ledger["staledrop"]["checked_at"] == now.isoformat()


def test_discover_passes_known_set_as_exclusion(monkeypatch):
    captured = {}

    def fake_search(c, intent, exclude=None, market=None):
        captured["exclude"] = exclude
        return []

    monkeypatch.setattr(discover_mod, "search_company_names", fake_search)
    monkeypatch.setattr(discover_mod, "probe_company", lambda n, c, skip=None, refused=None: None)

    from datetime import datetime, timezone

    from jobradar.discovery import discovery_ledger

    now = datetime(2026, 6, 17, tzinfo=timezone.utc)
    ledger = {}
    discovery_ledger.record(ledger, "DroppedCo", "dropped", now, discover_mod._PROBE_VERSION)

    discover([{"name": "ConfiguredCo"}], client=object(), ledger=ledger, now=now)

    assert "ConfiguredCo" in captured["exclude"]
    assert "DroppedCo" in captured["exclude"]


def test_discover_reprobes_drops_from_an_older_ats_set(monkeypatch):
    # A company dropped under an OLDER probe version must be re-probed (and
    # re-suggested) once a new ATS connector is added — not suppressed by TTL.
    from datetime import datetime, timezone

    from jobradar.discovery import discovery_ledger

    now = datetime(2026, 6, 17, tzinfo=timezone.utc)
    monkeypatch.setattr(discover_mod, "search_company_names", lambda c, intent, exclude=None, market=None: ["OldDrop"])
    probed = []
    monkeypatch.setattr(discover_mod, "probe_company", lambda n, c, skip=None, refused=None: probed.append(n) or None)

    ledger = {}
    discovery_ledger.record(ledger, "OldDrop", "dropped", now, "old-ats-set")  # different version

    discover([], client=object(), use_web_search=True, ledger=ledger, now=now)
    assert probed == ["OldDrop"]  # re-probed despite being a fresh drop


def test_render_suggestions_yaml_empty():
    text = render_suggestions_yaml([], date(2026, 6, 16))
    assert "No new companies found" in text


def test_render_suggestions_yaml_with_matches():
    matches = [
        CompanyMatch(name="Stripe", ats="greenhouse", slug="stripe", verified_company_name="Stripe"),
        CompanyMatch(name="Acme Co", ats="lever", slug="acme", verified_company_name=None),
    ]
    text = render_suggestions_yaml(matches, date(2026, 6, 16))
    assert "name: Stripe" in text
    assert "ats: greenhouse" in text
    assert "slug: stripe" in text
    assert "company_name: 'Stripe'" in text
    assert "name: Acme Co" in text
    assert "ats: lever" in text


_WORKABLE = "https://apply.workable.com/api/v1/widget/accounts/{}?details=true"


def test_probe_stops_asking_an_ats_that_refused():
    # Workable answers a run of misses with a 429 on every request from the
    # address. Once it has refused, the rest of the run leaves it alone.
    fake_client = _FakeClient(
        {_WORKABLE.format(slug): _FakeResponse(429) for slug in ("acme", "beta", "gamma")}
    )
    refused: set[str] = set()

    assert probe_company("Acme", fake_client, refused=refused) is None
    assert refused == {"workable"}
    assert probe_company("Beta", fake_client, refused=refused) is None
    assert probe_company("Gamma", fake_client, refused=refused) is None

    workable = [u for u in fake_client.requested if "workable.com" in u]
    assert workable == [_WORKABLE.format("acme")]
    # The other ATSs are still asked for every name.
    assert sum("api.ashbyhq.com" in u for u in fake_client.requested) == 3


def test_probe_counts_a_bot_check_as_a_refusal():
    fake_client = _FakeClient(
        {
            "https://boards-api.greenhouse.io/v1/boards/acme/jobs": _FakeResponse(
                403, headers={"cf-mitigated": "challenge"}
            ),
            "https://api.lever.co/v0/postings/acme?mode=json": _FakeResponse(200, [{"id": "1"}]),
        }
    )
    refused: set[str] = set()

    match = probe_company("Acme", fake_client, refused=refused)

    assert refused == {"greenhouse"}
    assert (match.ats, match.slug) == ("lever", "acme")


def test_probe_without_a_refused_set_reads_a_refusal_as_a_miss():
    fake_client = _FakeClient(
        {
            _WORKABLE.format("acme"): _FakeResponse(429),
            _WORKABLE.format("beta"): _FakeResponse(429),
        }
    )
    assert probe_company("Acme", fake_client) is None
    assert probe_company("Beta", fake_client) is None
    assert sum("workable.com" in u for u in fake_client.requested) == 2


def test_discover_records_names_a_refusal_kept_from_a_verdict(monkeypatch):
    from datetime import datetime, timezone

    from jobradar.discovery import discovery_ledger

    now = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def fake_probe(name, client, skip=None, refused=None):
        if name == "Early":
            return None  # probed before any refusal: a real miss
        refused.add("workable")  # Workable refuses from here on
        return CompanyMatch(name=name, ats="lever", slug="found") if name == "Found" else None

    monkeypatch.setattr(discover_mod, "probe_company", fake_probe)
    ledger: dict = {}
    refusals = discover_mod.Refusals()

    matches = discover(
        [], client=object(), use_web_search=False,
        seed_names=["Early", "Late", "Found"], ledger=ledger, now=now, refusals=refusals,
    )

    assert [m.name for m in matches] == ["Found"]
    assert refusals.sites == {"workable"}
    assert refusals.unchecked == ["Late"]
    assert ledger["early"]["outcome"] == "dropped"
    assert ledger["late"]["outcome"] == "unchecked"
    assert ledger["found"]["outcome"] == "matched"

    # The next run probes the unchecked name again, though no source names it.
    probed = []
    monkeypatch.setattr(
        discover_mod, "probe_company", lambda n, c, skip=None, refused=None: probed.append(n) or None
    )
    discover([], client=object(), use_web_search=False, ledger=ledger, now=now)
    assert probed == ["Late"]
    assert ledger["late"]["outcome"] == "dropped"
    assert discovery_ledger.unchecked_names(ledger) == []


def test_suggestions_name_what_a_refusal_left_unchecked(tmp_path):
    from jobradar.discovery.notify_discovery import load_suggestions

    refusals = discover_mod.Refusals(sites={"workable"}, unchecked=["Late Co", "Other Co"])
    text = render_suggestions_yaml(
        [CompanyMatch(name="Found", ats="lever", slug="found")], date(2026, 12, 1), refusals
    )

    assert text.startswith("# Auto-discovered on 2026-12-01.")
    assert "# Not checked on workable" in text
    assert "#   Late Co\n" in text and "#   Other Co\n" in text
    assert render_suggestions_yaml([], date(2026, 12, 1)).count("Not checked") == 0
    # The note is comments only: the file still reads as the suggestions.
    path = tmp_path / "discovered_companies.yaml"
    path.write_text(text, encoding="utf-8")
    assert [c["name"] for c in load_suggestions(path)] == ["Found"]
