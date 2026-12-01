# Company discovery

Companies you've genuinely chosen to apply to before are good evidence
they're worth actively scanning, not just scoring opportunistically. This
phase builds candidate lists and probes which ones have a supported career
page. It's a setup-time or occasional step, not part of the daily run, and
optional: `config/boards/` already ships a catalogue of 85 boards for
Switzerland, grouped by industry, that you select by name in
`config/companies.yaml`.
Discovery skips companies the catalogue already has.

## Configure

- **`config/seed_companies.txt`** — names you paste from structured
  directories (top100startups.swiss, startup.ch, ETH/EPFL spin-off lists,
  Crunchbase) that the model won't fully recall. One name per line.

## Run

```bash
uv run python -m jobradar.discovery.discover

# Skip the model call and probe only the seed names:
uv run python -m jobradar.discovery.discover --no-web-search
```

It pulls candidate company names from two sources, then probes each against
the supported applicant-tracking systems (Greenhouse / Lever / Ashby /
Personio / SmartRecruiters / Recruitee / Workable / Teamtailor / BambooHR /
Breezy)
with a handful of common slug guesses:

1. **web search** — Swiss-operating companies that fit your profile (the
   model's recall; excludes already-known names so the budget goes to new
   ones).
2. **`config/seed_companies.txt`** — your pasted directory names.

Workday, Avature, SuccessFactors, iCIMS, BrassRing, Prospective, Google,
Eightfold and Oracle boards are not probed: their slugs aren't guessable.
`config/boards/README.md` explains how to read each one off a careers URL.

## Review the output

Results are written to `data/discovered_companies.yaml` as **suggestions to
review**; copy the correct ones into `config/companies.yaml` yourself, as
full entries with `ats` and `slug`. A board that would be useful to everyone
belongs in `config/boards/`, through a pull request upstream. The file
lives in `data/` rather than `config/` because it's generated: every run
replaces the file wholesale, so edits made in place are lost. `config/` holds
the files you edit, plus the shared catalogue.

Suggestions are never auto-merged: slug-guessing can land on the wrong
company, and only Greenhouse and SmartRecruiters expose a `company_name` to
sanity-check against (shown as a comment); verify Lever/Ashby/Personio by
opening the URL. A discovery ledger (`data/discovery_ledger.json`) remembers
everything probed so re-runs don't re-suggest or re-probe the same companies
(dropped ones are re-checked after a while).

## Board health

Boards move: a company switches applicant-tracking system, closes its local
office, or stops hiring. A board that broke would otherwise just go quiet in
the daily run.

```bash
uv run python -m jobradar.board_health                  # the boards you selected
uv run python -m jobradar.board_health --catalog ch     # plus a market's whole shared list
uv run python -m jobradar.board_health --only Squirro   # re-check one board after a fix
```

It reads each board's listing once (no detail pages, no model calls) and
labels it **broken** (gone or misconfigured; jobradar then looks for the
company on the other systems and suggests where it moved), **unreachable**
(timed out or a server error), **off-market** (postings, but none in the
country), **empty** (no postings) or healthy. Broken boards are reported at
once. The others only once the previous check agrees, since a careers site
can be slow and a small company quiet on the day. The report is
`reports/board_health.md`; the history behind "the previous check" is
`data/board_health.jsonl`. The report says which file to fix: the shared
list in `config/boards/`, or your own `companies.yaml` entry.

To check another market's boards than the one in `config/search.yaml`,
`--catalog` takes its code. Discovery takes `--market` for the same reason.

## Scheduling

With the search on a schedule ([SCHEDULE.md](SCHEDULE.md)), discovery comes
with it: once a month, on the first start of the scheduled job in a new
month, it refreshes the suggestions, runs the board health check and emails a
summary of both. It uses the same key and email settings, so there's nothing
extra to set up; the review step stays manual. To also check every board in
a market's shared list, which is only useful if you maintain
`config/boards/`, put the market codes in `.env`:
`JOBRADAR_CATALOG_MARKETS=ch` (or `ch uk`).
