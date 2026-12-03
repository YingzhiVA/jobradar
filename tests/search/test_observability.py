import json
from datetime import date

from jobradar.models import Posting, ScoredPosting
from jobradar.search.observability import (
    SCHEMA_VERSION,
    append_run_record,
    build_run_record,
    dump_scoring_corpus,
    last_reads,
)
from pathlib import Path
from jobradar.search.filters import STAGE_HARD_FILTERS, STAGE_LOCATION_PREFILTER, FilterResult
from jobradar.search.sources.base import FetchResult

RUN_DATE = date(2026, 6, 17)


def _scored(label, *, skill, interest, unmet=None):
    return ScoredPosting(
        posting=Posting(
            id=label, source="web_search", url=f"https://x/{label}",
            title=label, company="Co", description="desc",
        ),
        skill_score=skill,
        interest_score=interest,
        best_cv="cv",
        brief_reason="why",
        unmet_hard_requirements=unmet or [],
    )


def _record():
    scored = [
        _scored("surfaced", skill=90, interest=90),
        _scored("deferred", skill=70, interest=62),
        _scored("weak", skill=40, interest=30),
    ]
    fetch_results = [
        FetchResult(
            "web_search", [], ok=True, detail="2 searches, 5 found, 3 live",
            meta={"queries": ["ai pm zurich", "data product owner"], "searches": 2},
        ),
    ]
    funnel = {"raw": 12, "scored": 3, "surfaced": 1}
    return build_run_record(
        RUN_DATE, fetch_results, funnel, scored, {"surfaced": "best"},
        degraded=False, failed_sources=[],
    )


def test_build_record_shape_and_outcomes():
    rec = _record()
    assert rec["schema_version"] == SCHEMA_VERSION
    assert rec["date"] == "2026-06-17"
    assert rec["degraded"] is False
    outcomes = {o["id"]: o["outcome"] for o in rec["outcomes"]}
    assert outcomes == {
        "surfaced": "surfaced-best",
        "deferred": "deferred-capped",
        "weak": "below-floor",
    }


def test_build_record_captures_queries_from_source_meta():
    rec = _record()
    ws = next(s for s in rec["sources"] if s["name"] == "web_search")
    assert ws["meta"]["queries"] == ["ai pm zurich", "data product owner"]
    assert rec["funnel"]["raw"] == 12


def test_append_writes_one_json_line_per_run(tmp_path):
    append_run_record(_record(), tmp_path)
    append_run_record(_record(), tmp_path)
    lines = (tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    # Each line is a standalone, parseable record.
    parsed = json.loads(lines[0])
    assert parsed["date"] == "2026-06-17"


def test_record_carries_the_floors_the_run_used():
    # The log has to be readable after a retune: the same counts under a
    # different configuration are a different run.
    rec = build_run_record(
        RUN_DATE, [], {"scored": 1}, [_scored("a", skill=70, interest=62)], {},
        degraded=False, failed_sources=[], min_skill=75, min_interest=50,
    )
    assert rec["settings"] == {"min_skill": 75, "min_interest": 50}


def test_outcomes_are_labelled_with_the_configured_floors():
    # skill 70 is above the default floor (deferred) but below a raised one,
    # where the posting is instead dropped for good — opposite dedup behaviour,
    # so the label must follow the run's own setting.
    scored = [_scored("a", skill=70, interest=62)]
    default = build_run_record(
        RUN_DATE, [], {}, scored, {}, degraded=False, failed_sources=[],
    )
    raised = build_run_record(
        RUN_DATE, [], {}, scored, {}, degraded=False, failed_sources=[], min_skill=75,
    )
    assert default["outcomes"][0]["outcome"] == "deferred-capped"
    assert raised["outcomes"][0]["outcome"] == "below-floor"


def _posting(label, **fields):
    return Posting(
        id=label, source="ashby", url=f"https://x/{label}",
        title=label, company="Co", description="desc", **fields,
    )


def test_filtered_out_records_why_each_posting_was_dropped():
    on_site = _posting(
        "on-site", location_text="Zurich HQ", canton="Zurich",
        employment_pct_min=100, employment_pct_max=100, office_days_per_week=5,
        llm_filled=["employment_pct_min", "employment_pct_max", "office_days_per_week"],
    )
    foreign = _posting("foreign", location_text="San Francisco, CA")
    rec = build_run_record(
        RUN_DATE, [], {}, [], {}, degraded=False, failed_sources=[],
        filtered_out=[
            FilterResult(foreign, False, ["location"], stage=STAGE_LOCATION_PREFILTER),
            FilterResult(on_site, False, ["office_days"]),
        ],
    )
    prefilter, hard = rec["filtered_out"]
    assert prefilter["stage"] == STAGE_LOCATION_PREFILTER
    assert prefilter["values"] == {
        "location_text": "San Francisco, CA", "canton": None, "remote": None,
    }
    assert prefilter["llm_filled"] == []
    assert hard["stage"] == STAGE_HARD_FILTERS
    assert hard["failed_checks"] == ["office_days"]
    assert hard["values"] == {"office_days_per_week": 5}
    # Narrowed to the deciding values: the workload was LLM-filled too, but it
    # didn't drop the posting.
    assert hard["llm_filled"] == ["office_days_per_week"]
    assert hard["url"] == "https://x/on-site"


def test_filtered_out_is_empty_when_nothing_was_dropped():
    assert _record()["filtered_out"] == []


def test_filtered_out_record_is_json_serialisable(tmp_path):
    rec = build_run_record(
        RUN_DATE, [], {}, [], {}, degraded=False, failed_sources=[],
        filtered_out=[FilterResult(_posting("a", remote=False), False, ["location"])],
    )
    append_run_record(rec, tmp_path)
    line = (tmp_path / "runs.jsonl").read_text(encoding="utf-8")
    assert json.loads(line)["filtered_out"][0]["values"]["remote"] is False


# --- the opt-in scoring corpus -------------------------------------------


def test_corpus_dump_writes_one_row_per_scored_posting(tmp_path):
    scored = [_scored("a", skill=72, interest=50), _scored("b", skill=41, interest=20)]
    path = dump_scoring_corpus(scored, tmp_path, date(2026, 9, 22))
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert path.name == "2026-09-22.jsonl"
    assert [r["id"] for r in rows] == ["a", "b"]
    assert [r["skill"] for r in rows] == [72, 41]


def test_corpus_dump_keeps_the_description_the_model_was_given():
    """Without it the corpus cannot be used to re-run the scorer after a prompt
    change, which is the only thing it is for that runs.jsonl cannot already do.
    """
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = dump_scoring_corpus([_scored("a", skill=70, interest=50)], Path(tmp), date(2026, 9, 22))
        row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
        assert row["description"] == "desc"


def test_corpus_dump_appends_rather_than_truncating(tmp_path):
    """Two runs on one day must not lose the first run's rows."""
    dump_scoring_corpus([_scored("a", skill=70, interest=50)], tmp_path, date(2026, 9, 22))
    path = dump_scoring_corpus([_scored("b", skill=70, interest=50)], tmp_path, date(2026, 9, 22))
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_corpus_dump_creates_the_directory(tmp_path):
    path = dump_scoring_corpus([_scored("a", skill=70, interest=50)], tmp_path / "nested" / "dir", date(2026, 9, 22))
    assert path.exists()


def _boards_record(run_date, counts, detail="", **meta):
    return json.dumps({
        "date": run_date,
        "sources": [{"name": "company_pages", "detail": detail, "meta": {"company_counts": counts, **meta}}],
    })


def test_last_reads_finds_the_last_run_that_read_each_board(tmp_path):
    runs = tmp_path / "runs.jsonl"
    runs.write_text("\n".join([
        _boards_record("2026-11-20", {"Julius Baer": 65, "Lonza": 0, "Vontobel": 0},
                       detail="1 of 3 companies skipped: Vontobel"),
        # Before the skipped boards were in the meta: the detail line names them.
        _boards_record("2026-11-30", {"Julius Baer": 0, "Lombard Odier": 65, "Vontobel": 0},
                       detail="2 of 3 companies skipped: Julius Baer, Vontobel; blocked by a "
                       "Cloudflare bot challenge: Julius Baer, Vontobel",
                       bot_challenged=["Julius Baer", "Vontobel"]),
        "not json",
        _boards_record("2026-12-03", {"Julius Baer": 63, "Lombard Odier": 0, "Red Hat": 0},
                       bot_challenged=["Lombard Odier"], skipped=["Lombard Odier"]),
        _boards_record("2026-12-03", {"Logitech": 0}, bot_challenged=["Logitech"], skipped=["Logitech"]),
    ]) + "\n", encoding="utf-8")

    assert last_reads(runs, ["Julius Baer", "Lombard Odier", "Red Hat", "Lonza", "Vontobel", "Logitech"]) == {
        "Julius Baer": "2026-12-03",
        "Lombard Odier": "2026-11-30",
        "Red Hat": "2026-12-03",  # read, with nothing in the market
        "Lonza": "2026-11-20",  # likewise
        "Vontobel": None,
        "Logitech": None,
    }


def test_last_reads_without_a_run_log(tmp_path):
    assert last_reads(tmp_path / "runs.jsonl", ["Roche"]) == {"Roche": None}
    assert last_reads(tmp_path / "runs.jsonl", []) == {}
