from datetime import date

from jobradar.models import FinalPosting, Posting, ScoredPosting
from jobradar.search.report import render_markdown, render_summary
from jobradar.search.sources.base import (
    LIVENESS_CONFIRMED,
    LIVENESS_LISTED,
    LIVENESS_UNVERIFIED,
)

RUN_DATE = date(2026, 6, 17)


def _final(*, liveness=LIVENESS_LISTED, tier="best"):
    posting = Posting(
        id="abc",
        source="web_search",
        url="https://www.swissre.com/careers/job/Analytics-Engineer/1275367101",
        title="Analytics Engineer",
        company="Swiss Re",
        description="d",
        location_text="Zurich, Switzerland",
        liveness=liveness,
    )
    scored = ScoredPosting(
        posting=posting,
        skill_score=80,
        interest_score=80,
        best_cv="CV_Data",
        brief_reason="r",
    )
    return FinalPosting(scored=scored, tier=tier, writeup="**Why it fits**\n\nBecause.")


def test_summary_no_matches_not_degraded():
    summary = render_summary([], RUN_DATE)
    assert summary["headline"] == "No matches today"
    assert summary["degraded"] is False
    assert summary["failed_sources"] == []


def test_summary_no_matches_degraded_headline_names_failed_source():
    # A broken run must NOT read as a quiet day in the push headline.
    summary = render_summary([], RUN_DATE, degraded=True, failed_sources=["web_search"])
    assert summary["headline"] == "No matches — run incomplete (the web search failed)"
    assert summary["degraded"] is True
    assert summary["failed_sources"] == ["web_search"]


def test_markdown_no_matches_degraded_includes_warning():
    md = render_markdown([], RUN_DATE, degraded=True, failed_sources=["web_search"])
    assert "This run was **incomplete**: the web search failed." in md
    assert "web_search" not in md  # the source's readable name, not its id
    # The plain quiet-day line should still be there too.
    assert "No matches today" in md


def test_markdown_no_matches_clean_has_no_warning():
    md = render_markdown([], RUN_DATE)
    assert "incomplete" not in md.lower()
    assert "No matches today" in md
    # The near-miss audit moved to the observability artifact; the deliverable
    # no longer carries any operator-facing "dropped" section.
    assert "Dropped this run" not in md


# --- Unverified links must not read like verified ones ------------------------


def test_markdown_flags_a_match_whose_link_was_never_confirmed():
    # The 2026-08-17 regression: a posting kept only because a bot-blocking host
    # refused to answer looked identical to a confirmed-open one in the report.
    md = render_markdown([_final(liveness=LIVENESS_UNVERIFIED)], RUN_DATE)
    assert "Link unverified" in md
    # The caveat has to sit with the link, above the write-up that argues for it.
    assert md.index("Link unverified") < md.index("Why it fits")


def test_unverified_caveat_stays_out_of_the_reusable_writeup():
    # apply/findings.py re-reads this markdown to ground a later cover letter and
    # keeps every non-bullet line as the write-up. Emitting the caveat as a bullet
    # keeps it in front of the reader without leaking into that text.
    from jobradar.apply.findings import parse_report

    md = render_markdown([_final(liveness=LIVENESS_UNVERIFIED)], RUN_DATE)
    finding = parse_report(md, RUN_DATE.isoformat())[0]
    assert "unverified" not in finding.writeup.lower()
    assert "Because." in finding.writeup


def test_markdown_does_not_flag_confirmed_or_listed_matches():
    for liveness in (LIVENESS_CONFIRMED, LIVENESS_LISTED):
        md = render_markdown([_final(liveness=liveness)], RUN_DATE)
        assert "unverified" not in md.lower()


def test_summary_carries_liveness_per_match():
    summary = render_summary([_final(liveness=LIVENESS_UNVERIFIED)], RUN_DATE)
    assert summary["matches"][0]["liveness"] == LIVENESS_UNVERIFIED


def test_summary_headline_counts_several_strong_matches():
    # output.max_best can be raised above 1, so the headline counts rather than
    # assuming a single "1 strong match".
    finals = [_final(tier="best"), _final(tier="best"), _final(tier="okay")]
    summary = render_summary(finals, RUN_DATE)
    assert summary["headline"].startswith("2 strong matches: Analytics Engineer @ Swiss Re")
    assert "+1 more strong" in summary["headline"]
    assert "+1 okay" in summary["headline"]
    assert summary["best_count"] == 2


def test_summary_headline_singular_for_one_strong_match():
    summary = render_summary([_final(tier="best")], RUN_DATE)
    assert summary["headline"] == "1 strong match: Analytics Engineer @ Swiss Re"


def test_markdown_summary_line_counts_both_tiers():
    markdown = render_markdown([_final(tier="best"), _final(tier="best"), _final(tier="okay")], RUN_DATE)
    assert "2 strong matches, 1 okay match" in markdown


def test_summary_names_boards_a_bot_check_blocked():
    summary = render_summary([], RUN_DATE, blocked_boards=["Roche", "Novartis"])
    assert summary["headline"] == "No matches today (2 boards blocked)"
    assert summary["blocked_boards"] == ["Roche", "Novartis"]
    assert summary["degraded"] is False  # a few blocked boards don't degrade a run


def test_summary_with_matches_keeps_its_headline_when_boards_are_blocked():
    summary = render_summary([_final()], RUN_DATE, blocked_boards=["Roche"])
    assert summary["headline"].startswith("1 strong match: Analytics Engineer @ Swiss Re")
    assert summary["blocked_boards"] == ["Roche"]


def test_summary_without_blocked_boards_lists_none():
    assert render_summary([], RUN_DATE)["blocked_boards"] == []


def test_markdown_explains_blocked_boards():
    md = render_markdown([_final()], RUN_DATE, blocked_boards=["Roche", "Novartis"])
    assert "2 boards could not be searched: Roche, Novartis" in md
    assert "Cloudflare" in md
    # Not "it depends on where the run comes from": on 2026-12-02 the check
    # refused a home connection, and a later run had got through before.
    assert "home connections" not in md
    assert "lets some runs through at random" in md
    assert "Analytics Engineer" in md


_BLOCKED = ["NVIDIA", "Roche", "Novartis"]


def test_markdown_says_a_run_is_incomplete_in_boards_when_boards_degraded_it():
    # The 2026-12-02 16:17 rerun: 12 boards selected, 11 refused by the bot
    # check. It used to say "company_pages failed or returned nothing usable"
    # and then list the boards again in a second warning.
    md = render_markdown(
        [], RUN_DATE, degraded=True, failed_sources=["company_pages"],
        blocked_boards=_BLOCKED, unread_boards=_BLOCKED, boards_total=4,
    )
    assert "This run was **incomplete**: 3 of 4 company boards could not be read." in md
    assert "refused this run's requests to NVIDIA, Roche, Novartis." in md
    assert "lets some runs through at random" in md
    assert "company_pages" not in md and "nothing usable" not in md
    assert "could not be searched" not in md  # said once, in the incomplete note


def test_markdown_names_boards_that_failed_for_other_reasons_and_other_sources():
    md = render_markdown(
        [], RUN_DATE, degraded=True, failed_sources=["company_pages", "web_search"],
        blocked_boards=["Roche"], unread_boards=["Roche", "Acme"], boards_total=5,
    )
    assert "2 of 5 company boards could not be read." in md
    assert "refused this run's requests to Roche. The others failed: Acme." in md
    assert "Also, the web search failed." in md


def test_markdown_without_blocked_boards_gives_no_bot_check_advice_when_incomplete():
    md = render_markdown(
        [], RUN_DATE, degraded=True, failed_sources=["company_pages"],
        unread_boards=["Acme", "Foo"], boards_total=5,
    )
    assert "2 of 5 company boards could not be read. They failed: Acme, Foo." in md
    assert "Cloudflare" not in md


def test_markdown_names_the_company_boards_when_the_whole_source_failed():
    # The source raised: no board list to count.
    md = render_markdown([], RUN_DATE, degraded=True, failed_sources=["company_pages"])
    assert "This run was **incomplete**: your company boards failed." in md


def test_markdown_keeps_the_blocked_note_when_another_source_degraded_the_run():
    md = render_markdown(
        [], RUN_DATE, degraded=True, failed_sources=["web_search"], blocked_boards=["Roche"],
    )
    assert "This run was **incomplete**: the web search failed." in md
    assert "1 board could not be searched: Roche." in md
    assert md.count("lets some runs through at random") == 1


def test_summary_headline_counts_unread_boards_when_they_degraded_the_run():
    summary = render_summary(
        [], RUN_DATE, degraded=True, failed_sources=["company_pages"],
        blocked_boards=_BLOCKED, unread_boards=_BLOCKED, boards_total=12,
    )
    assert summary["headline"] == "No matches — run incomplete (3 of 12 boards unread)"
    assert summary["unread_boards"] == _BLOCKED
    assert summary["boards_total"] == 12


def test_markdown_without_blocked_boards_says_nothing_of_them():
    assert "Cloudflare" not in render_markdown([], RUN_DATE)


def test_markdown_degraded_without_named_sources_still_says_why():
    md = render_markdown([], RUN_DATE, degraded=True)
    assert "This run was **incomplete**: a source failed." in md


def test_markdown_gives_each_blocked_board_its_last_read():
    md = render_markdown(
        [], RUN_DATE, blocked_boards=["Julius Baer", "Logitech"],
        last_read={"Julius Baer": "2026-12-01", "Logitech": None},
    )
    assert "2 boards could not be searched: Julius Baer (last read 2026-12-01), Logitech (not read yet)." in md


def test_incomplete_note_gives_each_blocked_board_its_last_read():
    md = render_markdown(
        [], RUN_DATE, degraded=True, failed_sources=["company_pages"],
        blocked_boards=["Roche"], unread_boards=["Roche"], boards_total=2,
        last_read={"Roche": "2026-11-30"},
    )
    assert "refused this run's requests to Roche (last read 2026-11-30)." in md


def test_summary_carries_the_last_reads_for_the_email():
    summary = render_summary([], RUN_DATE, blocked_boards=["Roche"], last_read={"Roche": "2026-11-30"})
    assert summary["blocked_last_read"] == {"Roche": "2026-11-30"}
    assert render_summary([], RUN_DATE)["blocked_last_read"] is None
