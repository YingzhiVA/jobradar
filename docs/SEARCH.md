# The daily search

`python -m jobradar.search.main` is one complete run: fetch, filter, score,
rank, write up, report. This page covers how to steer it and what it does.

## Configure

1. **`config/companies.yaml`** — the career pages to scan, by name.
   **Nothing is scanned until you add boards**: list one company per line,
   spelled as in `config/boards/`, then run `python -m jobradar.doctor`,
   which catches a misspelt name. Begin with a handful: the first run over
   a board scores every posting currently open on it (see
   [COSTS.md](COSTS.md#your-first-run)).

   `config/boards/` is the catalogue you choose from: for Switzerland, 82
   boards in `ch.yaml` plus 8 global employers in `global.yaml`, both grouped
   by the same industries (big tech, AI, software, consulting, finance, pharma,
   medtech, robotics, industry, property and climate, consumer), with each
   board's ATS, slug and connector quirks. It is maintained upstream, so
   when a company moves to another ATS, `git pull` fixes the board for you.
   Don't edit it for your own needs. For a board it lacks, give the entry
   in `companies.yaml` its own `ats` and `slug` (the file's header shows
   how); [DISCOVERY.md](DISCOVERY.md) helps find them. The same form for a
   board the catalogue has scans yours instead, and `doctor` warns while
   the two differ.
2. **`config/constraints.yaml`** — hard requirements, applied as pure code
   before any model call. For Switzerland, prefer `allowed_cantons` over
   `allowed_cities`: postings usually name a town rather than the canton, so
   a city list misses any town you didn't list, while canton matching catches
   the whole canton. Do not also set `allowed_countries: ["Switzerland"]`
   alongside it: the checks are OR'd, so the country match would let every
   Swiss posting through regardless of canton. `remote_countries` is the
   narrow way to accept remote roles scoped to a country. A remote role open
   across a region that includes one of those countries counts too:
   "Europe", "EMEA", "EU" and "EEA" for any European country (Switzerland and
   the UK included, though neither is in the EU), "DACH" for Germany, Austria
   and Switzerland.
3. **`config/search.yaml`** — how the search is steered. Every key is
   optional and ships at its default, so the file doubles as its own
   documentation:

   | Key | Default | What it does |
   | --- | --- | --- |
   | `thresholds.min_skill` | `60` | Skill floor (0–100). Below it a posting is dropped **for good** (marked seen). Lower it to see more in a thin market. |
   | `thresholds.min_interest` | `0` (off) | Interest floor. Off on purpose: eligibility gates on skill alone, so a role you're qualified for but lukewarm about still surfaces. Raise it to see fewer, more motivating roles. |
   | `thresholds.best_threshold` | `80` | The bar for the headline "best" tier, on the *combined* (mean) score, so a promotion needs genuine interest as well as skill. |
   | `output.max_best` | `1` | Headline matches per run. |
   | `output.max_okay` | `3` | Secondary matches per run (daily total = `max_best + max_okay`). |

   Three of these also set what a run costs, since every match shown is
   written up (about 3 cents each, see [COSTS.md](COSTS.md)): a skill floor
   below 50, a strong-match bar below 70, or more than 5 matches per run.
   A low floor fills the slots on most runs, and an eligible posting that
   misses the cap is scored again on every later run until it is shown. The
   setup check (`python -m jobradar.doctor`) warns about each, and the
   browser interface's settings form warns as you type. The form keeps
   `max_best` to 1–5 and `max_okay` to 0–10; a hand-edited value outside
   that is warned about, not refused.
   | `schedule.frequency` | `daily` | `daily` / `every_other_day` / `twice_weekly` / `weekly` / `custom` → at least 1 / 2 / 3 / 7 / `min_interval_days` days between runs. |
   | `schedule.days_of_week` | `[mon…fri]` | Days the search may run at all. `[]` means any day. |
   | `rav.enabled` | `false` | Swiss RAV registrants: turns on the monthly proof-of-applications table and the archive gate that keeps submitted applications until their month is filed. See [APPLY.md](APPLY.md). |
   | `sources.eth_jobs.enabled` | `false` | Also scan ETH Zurich's own job board, by category. |
   | `sources.eth_jobs.job_types` | `[management, administration]` | Which of the board's job-type categories to scan; the board's numeric ids work too. |
   | `sources.web_search.enabled` | `true` | The profile-driven web search, which finds postings beyond your boards. `false` searches only the boards (and ETH's, if on). `--no-web-search` switches it off for one run. |

   After editing, print what the program will actually read:

   ```bash
   uv run python -m jobradar.config
   ```

   A *missing* key (or the whole file) falls back to the default above. A key
   that's present but unusable — a threshold over 100, an unknown frequency —
   fails the run with a message naming it, rather than reverting silently and
   searching wrong for days.

   Raising the caps later doesn't mean the backlog is lost: eligible postings
   that lost the cap are left unmarked and resurface on the next run (the run
   log labels them `deferred-capped`). Lowering a *floor* does re-open ground,
   but postings already dropped below the old floor were marked seen and won't
   come back unless you reset `data/seen_postings.json`.

## Run

```bash
# A practice run: three made-up sample postings scored against your real
# profile, instead of the live sources. Still makes real Claude calls (a few
# cents). It shows every sample it scores, even one below your score floors,
# and says which a real search would have left out. Its report is
# reports/practice.md and its run record reports/practice.json (both replaced
# each time, neither tracked); it marks nothing as seen, writes no
# latest.json and adds nothing to runs.jsonl, so it can be repeated and never
# stands in for a real day's run. (Until 1.43 this was --dry-run, which
# still works.)
uv run python -m jobradar.search.main --practice

# A real run against your configured sources.
uv run python -m jobradar.search.main

# Skip the web_search source for this run, whatever search.yaml says
# (faster, fewer calls). To switch it off for good, set
# sources.web_search.enabled: false.
uv run python -m jobradar.search.main --no-web-search

# Exit without running unless config/search.yaml's schedule says today is
# a run day. A run you type yourself is always deliberate, so this is off by
# default. To have your machine run the search on a schedule, use
# `python -m jobradar.schedule run` instead (SCHEDULE.md): it asks the same
# question, and on a day off it skips the archive sweeps too.
uv run python -m jobradar.search.main --respect-schedule
```

One real search runs at a time. A second one, from a terminal, the browser
page or the [scheduled job](SCHEDULE.md), says which run is in progress and
stops: two would both rewrite the seen postings and the run record. A
practice run changes neither, so it can run alongside.

Before doing anything else, a run checks that your Anthropic credentials
actually work (a free metadata call) and exits immediately with a clear
error if not — otherwise a broken key would silently degrade every model call
into a per-posting warning and produce a misleadingly normal-looking "no
matches today" report.

Each run writes `reports/YYYY-MM-DD.md` (the full report) and
`reports/latest.json` (a short summary), and tracks seen postings in
`data/seen_postings.json`. A second run on the same day adds a "Later run at
HH:MM" section to that day's report rather than replacing it, since the first
run's matches are already marked seen and would not come back. Each match
says where it was found: one of your boards, or the web search, which is
driven by your profile rather than by `companies.yaml` and so can surface
companies you never listed. A web search hit on an Ashby, Lever or Greenhouse
posting is read back from that company's board, so it is filtered and scored
on the posting's own location, remote flag and full text rather than on the
search snippet. Postings that were fully processed but didn't make
the daily selection are left unmarked if they cleared both scoring floors —
they'll resurface on a future run rather than being permanently dismissed.
So is a posting the scorer never returned a verdict on (a timeout, an API
error): that is not a low score, so it is simply scored again. A posting that
scores just under the skill floor — within 10 points — is scored again on up
to two later runs before being written off, since one draw is not a reliable
enough verdict to discard it on. Everything else (clearly ineligible
postings, filter failures) is marked seen immediately so model costs aren't
re-paid for the same dead-end result.
Delete that JSON file to reset history (e.g. after changing your CVs enough
that old scores would look different now).

Each run also appends one JSON line to `reports/runs.jsonl`, an
operator-facing trail for auditing how a run behaved: the query strings
`web_search` chose (otherwise unobservable, since the search runs
server-side), each source's health and funnel, the stage-by-stage counts, the
outcome of every scored posting, and why each new posting that never reached
scoring was dropped (`filtered_out`: the stage, the failed checks, the values
that failed them, and whether the gap-fill model supplied those values). See `search/observability.py` for the
record shape and `jq` examples.

The record also counts every warning the run logged, by message template
(`health`). The next run compares its own warnings with up to 30 earlier
ones and flags three kinds in a **Run health** section at the end of the
report:

- **new**: a warning none of the earlier runs logged (judged once five runs
  have a health record);
- **runs in a row**: the same warning about the same posting, board or site
  on three runs or more in a row, such as a posting that fails scoring on
  every run;
- **more than usual**: a warning at least three times its usual count and
  ten more, such as a site refusing a run it used to answer.

The email mentions new warnings, and a recurring one on the run it reaches
three in a row, but not again after that, so it doesn't become daily noise.
A practice run records and flags nothing. The thresholds are constants at the
top of `search/run_health.py`.

## How a run works

1. **Fetch** — pull postings from the boards selected in
   `config/companies.yaml`, the ETH job board if enabled, and (unless
   `sources.web_search.enabled` is false or the run has `--no-web-search`) a
   profile-driven web-search discovery query. A
   web-search lead is kept only if its link is the posting's own page and
   came back in the search results. Careers landing pages (`/careers`,
   `/jobs`), job-board search pages and links the model wrote itself are
   dropped, because a plausible title attached to a careers page is how
   made-up roles reached the report.
2. **Corroborate** (`search/corroborate.py`) — check each web-search lead
   against the employer's own listing, if this run happened to fetch one. A
   lead is dropped only when two independent weak signals agree: the liveness
   check couldn't confirm the link *and* the employer's listing has no such
   role. Either alone isn't enough (bot protection is routine; an ATS listing
   can be paginated short), so either alone only annotates.
3. **Dedup** — drop anything already in `data/seen_postings.json`.
4. **Normalize** — fill in structured fields (workload %, office days, remote,
   sponsorship, Swiss canton) via cheap regex/dict heuristics first, falling
   back to one small Haiku 5.5 call per posting only when something
   filter-relevant is still missing.
5. **Hard filters** (`search/filters.py`) — pure code, no model: drop
   anything failing `config/constraints.yaml`.
6. **Score** (`matching.py`) — one Haiku call per surviving posting, with your
   CV(s) and identity statement sent as a cached system-prompt prefix. The
   model returns a checklist — each requirement the posting states, quoted
   word for word, with its category, whether it is required or preferred, and
   whether you meet it — plus an interest score, which CV fits best, and a
   one-line reason. The skill score is computed from the checklist in code, so
   it can be traced back to the lines that set it; `reports/runs.jsonl`
   records the checklist for every scored posting. An unmet requirement for a
   work permit, a licence, a working language, or line management caps the
   score at the floor rather than just lowering it; line management counts only
   when the posting asks for it as a qualification, not when it lists it among
   the role's duties. An unmet required number of years, industry or
   technology caps it at 70. Generic qualities ("strong communication skills")
   and the role's own duties are recorded but carry no weight.
7. **Rank & select** (`search/ranking.py`) — the best match (if any clears the
   high bar) plus a few "okay" ones (lower bar); zero is a valid result. All
   four dials come from `config/search.yaml`.
8. **Write-up** (`search/writeup.py`) — for just the selected few, one Sonnet
   call each for an application-ready rationale.
9. **Report** (`search/report.py`) — renders the Markdown report and JSON
   summary. A match whose link nothing could confirm is still open is flagged
   in place, so an unverified link never reads like a checked one.

## Models

Bulk scoring and web search run on Haiku 5.5; the few finalist write-ups on
Sonnet 4.6, where reasoning and writing quality matter more. The model split is about
fit-to-task, not squeezing cost. Override per stage in `.env`
(`JOBRADAR_SCORING_MODEL`, `JOBRADAR_WRITEUP_MODEL`, `JOBRADAR_WEB_SEARCH_MODEL`);
the values are read when the stage runs, so `.env` is honoured. See
[COSTS.md](COSTS.md) for what each stage spends.
