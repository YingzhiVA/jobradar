import pytest

from jobradar.search.filters import company_is_named, could_pass_location, filter_postings, names_a_place
from jobradar.models import Constraints, Posting

CONSTRAINTS = Constraints(
    allowed_countries=["Switzerland"],
    allowed_cities=["Zurich", "Zug", "Basel"],
    allowed_cantons=[],
    remote_ok=True,
    min_percentage=80,
    max_percentage=100,
    max_office_days_per_week=3,
    requires_sponsorship=False,
)


def make_posting(**overrides) -> Posting:
    defaults = dict(
        id="id",
        source="test",
        url="https://example.com/job",
        title="Test Role",
        company="Test Co",
        description="A great role.",
        location_text="Zurich, Switzerland",
        remote=None,
        employment_pct_min=100,
        employment_pct_max=100,
        office_days_per_week=2,
        sponsorship_mentioned=None,
    )
    defaults.update(overrides)
    return Posting(**defaults)


def test_company_is_named_accepts_real_company():
    assert company_is_named(make_posting(company="Swiss Re")) is True


def test_company_is_named_rejects_undisclosed_variants():
    for name in ["Undisclosed", "Undisclosed (appears in multiple Swiss job boards)",
                 "Unknown Banking/Financial Services", "Stealth Startup", "Confidential"]:
        assert company_is_named(make_posting(company=name)) is False, name


def test_company_is_named_rejects_empty_and_placeholders():
    for name in ["", "   ", "n/a", "TBD", "-"]:
        assert company_is_named(make_posting(company=name)) is False, repr(name)


def test_passes_when_everything_within_bounds():
    kept, results = filter_postings([make_posting()], CONSTRAINTS)
    assert len(kept) == 1
    assert results[0].passed


def test_dropped_when_location_not_allowed_and_not_remote():
    posting = make_posting(location_text="Lagos, Nigeria", remote=False)
    kept, results = filter_postings([posting], CONSTRAINTS)
    assert kept == []
    assert results[0].failed_checks == ["location"]


def test_remote_passes_even_outside_allowed_cities_when_remote_ok():
    posting = make_posting(location_text="Remote", remote=True)
    kept, _ = filter_postings([posting], CONSTRAINTS)
    assert kept == [posting]


def test_remote_does_not_help_when_remote_ok_is_false():
    constraints = Constraints(**{**CONSTRAINTS.__dict__, "remote_ok": False})
    posting = make_posting(location_text="Remote", remote=True)
    kept, results = filter_postings([posting], constraints)
    assert kept == []
    assert results[0].failed_checks == ["location"]


def test_employment_pct_range_overlap_passes():
    # Posting offers 60-100%; constraint wants 80-100% -> overlap exists.
    posting = make_posting(employment_pct_min=60, employment_pct_max=100)
    kept, _ = filter_postings([posting], CONSTRAINTS)
    assert kept == [posting]


def test_employment_pct_no_overlap_fails():
    # Posting caps out at 60%; constraint wants at least 80%.
    posting = make_posting(employment_pct_min=20, employment_pct_max=60)
    kept, results = filter_postings([posting], CONSTRAINTS)
    assert kept == []
    assert results[0].failed_checks == ["employment_pct"]


def test_employment_pct_unknown_is_not_dropped():
    posting = make_posting(employment_pct_min=None, employment_pct_max=None)
    kept, _ = filter_postings([posting], CONSTRAINTS)
    assert kept == [posting]


def test_office_days_over_limit_fails():
    posting = make_posting(office_days_per_week=5)
    kept, results = filter_postings([posting], CONSTRAINTS)
    assert kept == []
    assert results[0].failed_checks == ["office_days"]


def test_office_days_unknown_is_not_dropped():
    posting = make_posting(office_days_per_week=None)
    kept, _ = filter_postings([posting], CONSTRAINTS)
    assert kept == [posting]


def test_multiple_failed_checks_are_all_reported():
    posting = make_posting(
        location_text="Lagos, Nigeria",
        remote=False,
        office_days_per_week=5,
    )
    kept, results = filter_postings([posting], CONSTRAINTS)
    assert kept == []
    assert set(results[0].failed_checks) == {"location", "office_days"}


CANTON_CONSTRAINTS = Constraints(
    **{**CONSTRAINTS.__dict__, "allowed_cantons": ["Zug"], "allowed_cities": [], "allowed_countries": []}
)


def test_canton_match_passes_even_when_city_text_does_not_match():
    # A town within the allowed canton that a plain city allowlist would
    # miss (the original motivation for allowed_cantons).
    posting = make_posting(location_text="Cham, Switzerland", canton="Zug")
    kept, _ = filter_postings([posting], CANTON_CONSTRAINTS)
    assert kept == [posting]


def test_canton_mismatch_fails():
    posting = make_posting(location_text="Lausanne, Switzerland", canton="Vaud")
    kept, results = filter_postings([posting], CANTON_CONSTRAINTS)
    assert kept == []
    assert results[0].failed_checks == ["location"]


def test_canton_naming_variant_still_matches():
    # constraint says "Basel"; resolved canton is "Basel-Stadt" — should
    # still match via substring containment, not exact equality.
    constraints = Constraints(**{**CONSTRAINTS.__dict__, "allowed_cantons": ["Basel"], "allowed_cities": []})
    posting = make_posting(location_text="Basel", canton="Basel-Stadt")
    kept, _ = filter_postings([posting], constraints)
    assert kept == [posting]


def test_canton_punctuation_variant_still_matches():
    # constraints.yaml says "St.Gallen" (no space); normalize.py's canonical
    # name is "St. Gallen" (with space) — should still match.
    constraints = Constraints(**{**CONSTRAINTS.__dict__, "allowed_cantons": ["St.Gallen"], "allowed_cities": []})
    posting = make_posting(location_text="St. Gallen, Switzerland", canton="St. Gallen")
    kept, _ = filter_postings([posting], constraints)
    assert kept == [posting]


def test_unresolved_canton_does_not_satisfy_canton_constraint():
    # canton=None (unresolved) shouldn't accidentally pass — it should fall
    # through to the city/country substring checks instead.
    posting = make_posting(location_text="Lagos, Nigeria", remote=False, canton=None)
    kept, results = filter_postings([posting], CANTON_CONSTRAINTS)
    assert kept == []
    assert results[0].failed_checks == ["location"]


_CANTON_NO_REMOTE = Constraints(
    **{
        **CONSTRAINTS.__dict__,
        "allowed_cantons": ["Zug"],
        "allowed_cities": [],
        "allowed_countries": [],
        "remote_ok": False,
    }
)


def test_could_pass_location_drops_clearly_foreign_without_llm():
    # A Databricks-style foreign role: no Swiss signal, canton unresolved —
    # canton resolution can't rescue it, so don't spend an LLM call.
    p = make_posting(location_text="San Francisco, California, United States", canton=None, remote=None)
    assert could_pass_location(p, _CANTON_NO_REMOTE) is False


def test_could_pass_location_keeps_swiss_signal_for_llm():
    # Town not in the heuristic dict, canton still unresolved, but the text
    # says Switzerland — worth an LLM canton call (it may resolve to Zug).
    p = make_posting(location_text="Cham, Switzerland", canton=None, remote=None, description="A role.")
    assert could_pass_location(p, _CANTON_NO_REMOTE) is True


def test_could_pass_location_keeps_already_passing():
    p = make_posting(location_text="Zug, Switzerland", canton="Zug")
    assert could_pass_location(p, _CANTON_NO_REMOTE) is True


def test_could_pass_location_keeps_unknown_location():
    p = make_posting(location_text=None, canton=None, remote=None, description="No location given.")
    assert could_pass_location(p, _CANTON_NO_REMOTE) is True


def test_could_pass_location_false_when_no_canton_list_and_location_fails():
    constraints = Constraints(
        **{**CONSTRAINTS.__dict__, "allowed_cantons": [], "allowed_cities": ["Zurich"], "remote_ok": False}
    )
    p = make_posting(location_text="Berlin, Germany", canton=None, remote=None)
    assert could_pass_location(p, constraints) is False


def test_allowed_countries_for_the_same_country_bypasses_canton_restriction():
    # Known gotcha (documented in config/constraints.yaml): allowed_cantons
    # and allowed_countries are OR'd like every other location check. Setting
    # allowed_countries: ["Switzerland"] alongside allowed_cantons makes any
    # Swiss posting pass on the country check alone, regardless of canton —
    # so leave allowed_countries empty for any country you're restricting by
    # canton, or the canton restriction is effectively a no-op.
    constraints = Constraints(**{**CANTON_CONSTRAINTS.__dict__, "allowed_countries": ["Switzerland"]})
    posting = make_posting(location_text="Lausanne, Switzerland", canton="Vaud")
    kept, _ = filter_postings([posting], constraints)
    assert kept == [posting]  # passes despite Vaud not being in allowed_cantons=["Zug"]


# --- remote_countries: remote roles a canton can never be resolved for ---

# Mirrors the real config: commute-scoped cantons, remote_ok off (a remote role
# in the US is not wanted), but remote-within-Switzerland accepted.
_REMOTE_CH_CONSTRAINTS = Constraints(
    allowed_countries=[],
    allowed_cities=[],
    allowed_cantons=["Zurich", "Zug"],
    remote_ok=False,
    min_percentage=80,
    max_percentage=100,
    max_office_days_per_week=3,
    requires_sponsorship=False,
    remote_countries=["Switzerland"],
)


def test_remote_country_posting_passes_without_a_canton():
    # The Jobgether shape: remote, country-level location, no town anywhere.
    posting = make_posting(location_text="Switzerland", canton=None, remote=True)
    kept, _ = filter_postings([posting], _REMOTE_CH_CONSTRAINTS)
    assert kept == [posting]


def test_remote_country_does_not_admit_other_countries():
    posting = make_posting(location_text="US", canton=None, remote=True)
    kept, results = filter_postings([posting], _REMOTE_CH_CONSTRAINTS)
    assert kept == []
    assert "location" in results[0].failed_checks


def test_remote_country_does_not_admit_non_remote_swiss_postings():
    # The whole point of the narrow option: an office-based role still has to
    # clear the canton list, so the commute scoping stays intact.
    posting = make_posting(location_text="Lausanne, Switzerland", canton="Vaud", remote=False)
    kept, _ = filter_postings([posting], _REMOTE_CH_CONSTRAINTS)
    assert kept == []


def test_remote_country_reads_location_not_description():
    # A remote US role whose blurb mentions a Swiss head office must not pass.
    posting = make_posting(
        location_text="Austin, Texas, United States",
        canton=None,
        remote=True,
        description="We are headquartered in Zurich, Switzerland.",
    )
    kept, _ = filter_postings([posting], _REMOTE_CH_CONSTRAINTS)
    assert kept == []


def test_remote_country_accepts_local_language_spelling():
    posting = make_posting(location_text="Schweiz", canton=None, remote=True)
    kept, _ = filter_postings([posting], _REMOTE_CH_CONSTRAINTS)
    assert kept == [posting]


def test_remote_country_needs_an_actual_location():
    # Unknown location is treated as no match, like every other location check.
    posting = make_posting(location_text=None, canton=None, remote=True)
    kept, _ = filter_postings([posting], _REMOTE_CH_CONSTRAINTS)
    assert kept == []


def test_remote_country_is_off_when_unconfigured():
    constraints = Constraints(**{**_REMOTE_CH_CONSTRAINTS.__dict__, "remote_countries": []})
    posting = make_posting(location_text="Switzerland", canton=None, remote=True)
    kept, _ = filter_postings([posting], constraints)
    assert kept == []


# --- a remote posting that names a place still clears the canton list -----
#
# The gap that let two LastMinute.com roles in Chiasso TI through on 2026-09-22:
# flagged remote ("work partially or fully remote according to local laws"),
# location line containing "Switzerland", so remote_countries passed them and
# the canton was never consulted. constraints.yaml promises a remote-country
# posting does NOT weaken the canton restriction for an office-based role.


def test_a_remote_posting_in_an_excluded_canton_is_filtered_out():
    posting = make_posting(location_text="Chiasso, TI, Switzerland", canton="Ticino", remote=True)
    kept, results = filter_postings([posting], _REMOTE_CH_CONSTRAINTS)
    assert kept == []
    assert "location" in results[0].failed_checks


def test_a_remote_posting_in_an_allowed_canton_still_passes():
    posting = make_posting(location_text="Zürich, Switzerland", canton="Zurich", remote=True)
    kept, _ = filter_postings([posting], _REMOTE_CH_CONSTRAINTS)
    assert kept == [posting]


def test_an_unresolvable_place_keeps_the_old_remote_path():
    """If a place is named but no canton could be resolved, the remote-country
    branch still applies — an odd phrasing must not cost a real remote role.
    """
    posting = make_posting(location_text="Somewhere odd, Switzerland", canton=None, remote=True)
    kept, _ = filter_postings([posting], _REMOTE_CH_CONSTRAINTS)
    assert kept == [posting]


def test_country_level_lines_name_no_place():
    for line in [
        "Switzerland",
        "Schweiz",
        "Switzerland, Remote",
        "Remote - Switzerland",
        "Switzerland (Fully Remote)",
        "Switzerland, Remote; UK, Remote",
        "France, Remote; Spain, Remote; Poland, Remote; Switzerland, Remote; Italy, Remote",
    ]:
        assert not names_a_place(line, _REMOTE_CH_CONSTRAINTS), line


def test_lines_with_a_town_name_a_place():
    for line in [
        "Chiasso, TI, Switzerland",
        "Zürich, Switzerland",
        "Lausanne, Switzerland",
        "WINTERTHUR, Switzerland",
    ]:
        assert names_a_place(line, _REMOTE_CH_CONSTRAINTS), line


# --- remote across a region that covers a remote country -----------------
#
# Fundamental's "Product Manager - Data Science" (2026-12-07): Ashby says
# location "Europe", workplace Remote. remote_countries named Switzerland and
# the UK, neither of which is in "Europe" as a string, so it was dropped.

_REMOTE_CH_UK_CONSTRAINTS = Constraints(
    **{**_REMOTE_CH_CONSTRAINTS.__dict__, "remote_countries": ["Switzerland", "United Kingdom"]}
)


@pytest.mark.parametrize(
    "line",
    [
        "Europe",
        "Remote - Europe",
        "Remote (EU)",
        "EU-based, remote",
        "EMEA",
        "Europe (CET +/- 2h)",
        "Eastern Europe",
        "United States; Europe",
        "European Union",
    ],
)
def test_a_remote_role_open_across_europe_passes(line):
    posting = make_posting(location_text=line, canton=None, remote=True)
    kept, _ = filter_postings([posting], _REMOTE_CH_UK_CONSTRAINTS)
    assert kept == [posting], line


def test_a_region_does_not_admit_an_office_role():
    posting = make_posting(location_text="Europe", canton=None, remote=False)
    kept, _ = filter_postings([posting], _REMOTE_CH_UK_CONSTRAINTS)
    assert kept == []


def test_a_region_must_cover_a_remote_country():
    # DACH covers Switzerland, not the UK.
    uk_only = Constraints(**{**_REMOTE_CH_CONSTRAINTS.__dict__, "remote_countries": ["United Kingdom"]})
    dach = make_posting(location_text="Remote, DACH", canton=None, remote=True)
    assert filter_postings([dach], uk_only)[0] == []
    assert filter_postings([dach], _REMOTE_CH_CONSTRAINTS)[0] == [dach]


def test_a_region_matches_whole_words_only():
    # "eu" inside a town name is not the EU; Neuchâtel is not in the canton list.
    posting = make_posting(location_text="Neuchâtel", canton=None, remote=True)
    kept, _ = filter_postings([posting], _REMOTE_CH_UK_CONSTRAINTS)
    assert kept == []


def test_a_remote_role_in_another_region_still_fails():
    posting = make_posting(location_text="Remote - North America", canton=None, remote=True)
    kept, _ = filter_postings([posting], _REMOTE_CH_UK_CONSTRAINTS)
    assert kept == []


def test_a_region_names_no_place():
    for line in ["Europe", "Remote - EMEA", "EU, Remote", "Fully remote within Europe"]:
        assert not names_a_place(line, _REMOTE_CH_UK_CONSTRAINTS), line


def test_could_pass_location_keeps_a_region_with_remote_unknown():
    # The gap-fill may still read "fully remote" off the description.
    posting = make_posting(location_text="Europe", canton=None, remote=None)
    assert could_pass_location(posting, _REMOTE_CH_UK_CONSTRAINTS)


def test_failed_values_carry_the_fields_behind_each_failed_check():
    _, results = filter_postings(
        [make_posting(office_days_per_week=5, employment_pct_min=50, employment_pct_max=60)],
        CONSTRAINTS,
    )
    result = results[0]
    assert result.failed_checks == ["employment_pct", "office_days"]
    assert result.failed_values() == {
        "employment_pct_min": 50,
        "employment_pct_max": 60,
        "office_days_per_week": 5,
    }


def test_failed_values_empty_for_a_passing_posting():
    _, results = filter_postings([make_posting()], CONSTRAINTS)
    assert results[0].failed_values() == {}
