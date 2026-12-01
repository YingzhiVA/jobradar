# Moving from the cloud run

Until 2.0, jobradar shipped two GitHub Actions workflows, `daily.yml` and
`discover.yml`, that ran the search and the monthly discovery in your
private GitHub repo and committed the results back. 2.0 removes them. The
scheduled job on your own machine does the same, discovery included
([SCHEDULE.md](SCHEDULE.md)).

Why: since mid-November 2026 Cloudflare refuses Workday boards (Roche,
Novartis, Swisscom, ABB and most of the other Workday employers in the
catalogue) when the request comes from GitHub's servers, while a home
connection reaches them. A cloud run missed them every day.

If your copy never used the cloud run, there is nothing to do here.

## Moving, in this order

The cloud run and your machine each keep their own record of what has been
seen and run, and the two can't be combined afterwards. So the cloud's
record comes to your machine first, and the cloud run stops before the local
one starts.

1. **Bring the cloud's latest state to your machine**, in your copy's
   folder:

   ```bash
   git pull origin master
   ```

2. **Take the update** as usual (README, "Getting updates"):

   ```bash
   git pull upstream master
   uv sync
   ```

3. **Stop the cloud run.** The update deleted the two workflow files;
   pushing that deletion to your private repo stops them:

   ```bash
   git push origin master
   ```

   If the push is refused, a cloud run has just committed: run
   `git pull origin master` again, then push. (Or disable both workflows on
   GitHub instead: Actions → the workflow → ⋯ → Disable workflow.)

4. **Email:** put `SMTP_USER` and `SMTP_PASS` in `.env` ([SCHEDULE.md,
   "Email"](SCHEDULE.md#email)). GitHub never shows a secret again, so make
   a new App Password. If you set `EMAIL_TO` or the other mail secrets, add
   them too. If you set the repo variable `JOBRADAR_CATALOG_MARKETS`, add
   that line to `.env` as well.

5. **Set up the schedule**: test it with `install --practice`, then
   `install` ([SCHEDULE.md](SCHEDULE.md#set-up-the-schedule)).

## Afterwards

On GitHub, the repo secrets (`ANTHROPIC_API_KEY`, `SMTP_USER`, `SMTP_PASS`
and any others) and variables have nothing left to read them: delete them.
If the cloud run used a key of its own, revoke it in the Claude Console. If
it used workload identity federation, remove the federation rule and its
service account there too.

The private repo itself can stay, as a backup you push to now and then. The
scheduled job doesn't commit: reports and state stay in your copy until you
commit them yourself.
