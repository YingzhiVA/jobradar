# Running on a schedule on your own machine

The search can run on its own, started by your computer's scheduler, and
email you what it found. The machine has to be on at the time, or come on
later the same day: a missed time is caught up (see below).

What a scheduled run does, in order:

1. It checks whether today is a run day, per `schedule:` in
   `config/search.yaml` (daily, every other day, weekly, ...).
2. On a run day, it runs the search: the same run as
   `python -m jobradar.search.main`, with the day's report in `reports/`,
   the run's record in `reports/runs.jsonl` and the seen postings in
   `data/`.
3. It emails you the day's matches, when there is something to tell (see
   [Email](#email)).
4. It archives old reports and seen postings, then closed and ghosted
   applications, on the windows in `config/retention.yaml`.
5. Once a month, on its first start in a new month, run day or not, it
   looks for companies to add to your boards, checks that the boards you
   chose still answer, and emails a summary of both (see
   [DISCOVERY.md](DISCOVERY.md)).

If a step fails, it emails you that too. A start with nothing to do (not a
run day, and the month's discovery done) stops at once.

Until 2.0 a GitHub Actions schedule ran the search in the cloud. If your copy
used it, [CLOUD.md](CLOUD.md) shows how to move.

## Before you start

The search itself should work by hand first: your key, your profile, a few
real runs you have read. If you haven't done a practice run yet (three
made-up sample postings scored against your profile, real Claude calls, a
few cents), do one now, or press **Practice run** on the browser page:

```bash
uv run python -m jobradar.search.main --practice
```

## Set up the schedule

First [test the entry](#test-the-entry) (a few minutes, a few cents). Then:

```bash
uv run python -m jobradar.schedule install                # every day at 08:00
uv run python -m jobradar.schedule install --time 07:30
```

This registers the job with your computer's scheduler. It starts the job
every day; whether the search runs that day is still `schedule:` in
`config/search.yaml`, so a change of cadence never means installing again.
Installing again replaces the entry, which is also how you change the time.
To take it away:

```bash
uv run python -m jobradar.schedule remove
```

What it sets up, by system:

| System | Scheduler | If the machine was off or asleep at the time |
| --- | --- | --- |
| Linux | a systemd user timer (cron where there is no systemd) | runs at the next boot |
| macOS | a launchd agent | runs on waking; after being switched off, at login |
| Windows | a Task Scheduler task | runs as soon as it can |
| WSL | a Task Scheduler task on the Windows side, starting the job inside WSL | runs as soon as it can |

A run that's caught up never comes before the time you set. If the machine
starts at 07:00 and the time is 08:00, the 08:00 start runs the search.
A start right after waking waits for the network, up to five minutes, before
it searches.

Things to know:

- **Linux:** `install` runs `loginctl enable-linger`, which lets the timer
  run while you're not logged in. If that is refused, it says so, and the
  timer runs while you're logged in.
- **macOS:** a background job can't read `~/Documents`, `~/Desktop`,
  `~/Downloads` or iCloud Drive without permission. `install` warns you when
  your copy is in one of them: move it (to `~/jobradar`, say), or give the
  Python it names Full Disk Access. The agent also starts once when it is
  installed, and at every login; before the time, or after the day's run,
  that start does nothing.
- **Windows:** the task runs `pythonw.exe`, so no window opens. It runs on
  battery too, which Windows doesn't allow by default.
- **WSL:** run `install` inside WSL as usual; it registers the task on the
  Windows side, not cron inside WSL, which Windows shuts down when WSL is
  idle. A console window stays open while the job runs: leave it be, since
  Ctrl+C or closing it stops the run.

One entry per user and computer: installing from a second copy of jobradar
replaces the first copy's entry, and `status` says when the entry starts
another copy than the one you're in.

### By hand

To see exactly what gets registered, or to register it yourself:

```bash
uv run python -m jobradar.schedule show                # every day at 08:00
uv run python -m jobradar.schedule show --time 07:30
```

This prints the same entry for you to paste, with your copy's paths filled
in, and changes nothing itself, along with how to check it, start it now and
remove it. `status` and `remove` work on a pasted entry too.

## Email

Put your mail account in `.env`, next to the API key:

```
SMTP_USER=you@gmail.com
SMTP_PASS=your_app_password
```

With Gmail, `SMTP_PASS` is an App Password, not your login: Google Account →
Security → 2-Step Verification → App passwords. If your copy used the cloud
run before 2.0, its App Password was a repo secret, and GitHub never shows a
secret again: make a new one. Optional, with their defaults: `EMAIL_TO` (`SMTP_USER`, i.e.
yourself), `SMTP_HOST` (`smtp.gmail.com`), `SMTP_PORT` (587), `EMAIL_FROM`
(`SMTP_USER`).

The email comes on days worth it: matches found, a source failed, or a
run-health warning worth a look. A quiet day stays quiet, even when a bot check
blocked some boards: Workday's check blocks most of them on most runs, so the
email would come every day. The day's report names the blocked boards, each
with the date of the last run that read it. To get it anyway, for instance to check delivery with a real run:

```bash
uv run python -m jobradar.schedule run --force --force-email
```

When a step fails, a short notice says which one and why, and what didn't
run after it. Without `SMTP_USER` and `SMTP_PASS` the job runs just the same,
and sends nothing.

## Test the entry

A job started by the scheduler doesn't run where your terminal does: no
window, none of your shell's settings, on WSL through `wsl.exe`, on macOS
behind its privacy rules. To see that it works there, without waiting for
the time and without a real run, install the test entry first:

```bash
uv run python -m jobradar.schedule install --practice
```

It is the same entry, but it starts the job as a practice run: the search's
practice run, a short test email instead of the day's, and the archive sweep
as a dry run (the application sweep has no dry run, so it is left out). The
scheduler starts it at once (cron, which can't, in three minutes). When it
has finished, after a few minutes:

```bash
uv run python -m jobradar.schedule status
```

If the last result is 0, `reports/practice.md` is new and the test email
arrived (with email set up), the scheduler can start the job: `install`
puts the real entry in its place. No email? The end of `reports/practice.md`
says what became of it: sent, and to which address; not sent, because email
isn't set up in this copy's `.env`; or why sending failed. Don't leave the test entry installed: it
would start a practice run every day, and `status` and the setup check say
so while it is there. By hand, `show --practice` prints the test entry.

## When something else is running

A scheduled run and a search you start yourself never overlap. If the
scheduler starts the job while a search from the browser page or a terminal
is going, the job says so and stops, with exit code 0: that search is the
day's run, and the next start catches up otherwise. The other way round, the
page and the terminal tell you that the scheduled run is in progress, and
since when. While you're drafting an application, the job skips its
application sweep; the next run does it.

## Checking on it

```bash
uv run python -m jobradar.schedule status
```

says whether the entry is installed and at what time, when it last started
and how that went (0 for a good run or a day off, 1 when a step failed), when
it starts next, and the date of the last search on record. The setup check
(`python -m jobradar.doctor`, and the browser page, which runs it) gives
the same in one line, and warns when the last start failed.

Each run you'd want to know about leaves its usual trail: the day's report in
`reports/`, and a line in `reports/runs.jsonl` (see
[SEARCH.md](SEARCH.md)), which the browser page shows as the last run. A day
that isn't a run day leaves nothing.

A run that fails before the search finishes (a rejected key, say) writes no
record. With email set up, the failure notice tells you; without it, the
exit code is the only sign. To see everything it printed, run the job by
hand:

```bash
uv run python -m jobradar.schedule run --force
```

`--force` runs even when today isn't a run day; without it, the command does
exactly what the scheduler does.
