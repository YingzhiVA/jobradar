"""Email the daily headline from reports/latest.json after a run.

Decoupled from the pipeline: main.py writes latest.json, this reads it and
emails it. SMTP settings come from environment variables, read from .env
(loaded here, and by the scheduled job).

Run on its own, it degrades gracefully: if there's nothing to send, SMTP
isn't configured or sending fails, it logs and exits 0. The scheduled job (schedule/job.py) calls `notify` instead,
which raises when sending fails, so the job can count it as a failed step. By default it only
emails on a signal day (matches found, a degraded run, or a run-health
warning worth an interruption); quiet "no matches" days stay silent to avoid
notification fatigue. Boards a bot check blocked don't make a day a signal
day on their own: Workday's check blocks most of them on most runs, at
random, so the email would come every day. The report names them, and the
email does when it is sent. Set JOBRADAR_NOTIFY_ALWAYS=1 to
email on every run.

Required env: SMTP_USER, SMTP_PASS.
Optional env: EMAIL_TO (default SMTP_USER — i.e. email yourself), SMTP_HOST
(default smtp.gmail.com), SMTP_PORT (default 587), EMAIL_FROM (default
SMTP_USER), JOBRADAR_NOTIFY_ALWAYS.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path

import markdown
from dotenv import load_dotenv

from .report import BOT_CHECK_ADVICE, boards_with_last_read, incomplete_reasons
from .run_health import readable, subjects_beyond

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"(?<![<(\[])https?://[^\s<>\"')\]]+")

ROOT = Path(__file__).resolve().parents[3]


def should_send(summary: dict, *, always: bool = False) -> bool:
    if always or os.environ.get("JOBRADAR_NOTIFY_ALWAYS") == "1":
        return True
    # Signal days only: something matched, the run was degraded, or a warning
    # is worth an interruption. Not blocked boards alone: see the docstring.
    return (
        bool(summary.get("matches"))
        or bool(summary.get("degraded"))
        or bool(_health_to_email(summary))
    )


def _health_to_email(summary: dict) -> list[dict]:
    """The run-health flags the email mentions: new warnings, and ones that
    just became persistent (search/run_health.py decides, as `email`)."""
    return [f for f in summary.get("health") or [] if isinstance(f, dict) and f.get("email")]


def build_message(summary: dict) -> tuple[str, str]:
    """Compose (subject, body) from a latest.json summary. Pure — no I/O."""
    headline = summary.get("headline") or "jobradar"
    subject = f"jobradar — {headline}"

    lines = [headline, ""]
    # Run health comes first: when the run missed postings or something keeps
    # failing, that changes how much the matches below can be trusted.
    lines += _health_section(summary)
    matches = summary.get("matches") or []
    if matches:
        lines += ["## Matches", ""]
    for i, m in enumerate(matches):
        if i > 0:
            lines.append("---")
            lines.append("")
        tier = m.get("tier", "?").upper()
        lines.append(f"[{tier}] {m.get('title', '?')} @ {m.get('company', '?')}")
        if m.get("url"):
            lines.append(f"Link: {m['url']}")
        if m.get("liveness") == "unverified":
            lines.append(
                "⚠️ Link unverified — the posting page did not answer when checked; "
                "it may already be closed. Open it before reading on."
            )
        if m.get("location"):
            lines.append(f"Location: {m['location']}")
        skill = m.get("skill_score")
        interest = m.get("interest_score")
        if skill is not None and interest is not None:
            lines.append(f"Skill: {skill}/100 | Interest: {interest}/100")
        if m.get("writeup"):
            lines.append("")
            lines.append(m["writeup"])
        lines.append("")
    if summary.get("date"):
        lines.append(f"Run date: {summary['date']}")
    return subject, "\n".join(lines)


def _health_section(summary: dict) -> list[str]:
    """The email's "Run health" section: failed sources, boards a bot check
    blocked, and the run-health warnings worth a look. Nothing on a clean run."""
    lines: list[str] = []
    if summary.get("degraded"):
        reasons = incomplete_reasons(
            summary.get("failed_sources") or [],
            summary.get("unread_boards") or [],
            summary.get("boards_total") or 0,
        )
        lines.append(f"Incomplete run - {'; '.join(reasons)}. Matches may be missing.")
        lines.append("")
    blocked = summary.get("blocked_boards") or []
    if blocked:
        lines.append(
            f"Not searched - {len(blocked)} board(s) refused this run at Cloudflare's bot check: "
            f"{boards_with_last_read(blocked, summary.get('blocked_last_read'))}. "
            f"Their postings are missing. {BOT_CHECK_ADVICE}"
        )
        lines.append("")
    health = _health_to_email(summary)
    if health:
        lines.append("Warnings worth a look (details at the end of the day's report):")
        for flag in health:
            message = readable(flag.get("template") or "", flag.get("example") or "")
            if flag.get("kind") == "persistent":
                about = ", ".join(subjects_beyond(message, flag.get("subjects") or [])[:3])
                lines.append(
                    f"- {flag.get('runs')} runs in a row: {message}"
                    + (f" (also for {about})" if about else "")
                )
            else:
                count = flag.get("count") or 0
                lines.append(f"- New: {message} ({count} time{'s' if count != 1 else ''})")
        lines.append("")
    return ["## Run health", "", *lines] if lines else []


def _smtp_config() -> dict | None:
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASS")
    if not (user and password):
        return None
    # Use `or default` rather than get(key, default): a key left empty in
    # .env (SMTP_PORT=) is an empty string, which would slip past a
    # get-default — and int("") would crash before main()'s try block.
    # EMAIL_TO/EMAIL_FROM default to SMTP_USER (the common "email myself" case).
    return {
        "host": os.environ.get("SMTP_HOST") or "smtp.gmail.com",
        "port": int(os.environ.get("SMTP_PORT") or "587"),
        "user": user,
        "password": password,
        "to": os.environ.get("EMAIL_TO") or user,
        "from": os.environ.get("EMAIL_FROM") or user,
    }


def build_html(subject: str, body: str) -> str:
    """An HTML rendering of the plain-text body, for mail clients that show
    it: clickable links, a rule between matches, readable line breaks. The
    plain text stays the primary part, so nothing is lost where HTML is off."""
    # Bare URLs become <url> so python-markdown autolinks them; nl2br keeps
    # the one-fact-per-line layout instead of merging lines into paragraphs.
    # Escape first: python-markdown passes raw HTML through, and a posting
    # title is untrusted text. quote=False keeps quotes readable in prose.
    linked = _URL_RE.sub(lambda m: f"<{m.group(0)}>", html.escape(body, quote=False))
    rendered = markdown.markdown(linked, extensions=["nl2br"])
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(subject)}</title></head>"
        "<body style=\"font-family: -apple-system, 'Segoe UI', Helvetica, Arial, "
        "sans-serif; font-size: 15px; line-height: 1.5; max-width: 40em; "
        "margin: 1em auto; padding: 0 1em; color: #222;\">"
        f"{rendered}</body></html>"
    )


def compose_email(subject: str, body: str, config: dict) -> EmailMessage:
    """The message as sent: plain text first, HTML as the alternative."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config["from"]
    msg["To"] = config["to"]
    msg.set_content(body)
    msg.add_alternative(build_html(subject, body), subtype="html")
    return msg


def send_email(subject: str, body: str, config: dict) -> None:
    msg = compose_email(subject, body, config)
    context = ssl.create_default_context()
    with smtplib.SMTP(config["host"], config["port"]) as server:
        server.starttls(context=context)
        server.login(config["user"], config["password"])
        server.send_message(msg)


def deliver(subject: str, body: str) -> str | None:
    """Send a message with the SMTP settings from the environment. Returns
    the address it went to, or None when SMTP isn't configured; raises when
    sending fails."""
    config = _smtp_config()
    if config is None:
        return None
    send_email(subject, body, config)
    return config["to"]


# What notify() did, for the caller's log.
SENT, QUIET, NO_SMTP, NO_SUMMARY = "sent", "quiet", "no smtp", "no summary"


def notify(root: Path = ROOT, *, always: bool = False) -> str:
    """Email the latest run's headline and matches, on a day worth it (or
    every day with `always`). Returns SENT, QUIET, NO_SMTP or NO_SUMMARY;
    raises when sending fails."""
    summary_path = root / "reports" / "latest.json"
    if not summary_path.exists():
        logger.warning("No %s found - nothing to notify", summary_path)
        return NO_SUMMARY
    summary = json.loads(summary_path.read_text(encoding="utf-8"))

    if not should_send(summary, always=always):
        logger.info("Quiet day (no matches, not degraded, no health warnings to email) - skipping email")
        return QUIET

    subject, body = build_message(summary)
    to = deliver(subject, body)
    if to is None:
        logger.warning("SMTP not configured (need SMTP_USER and SMTP_PASS) - skipping email")
        return NO_SMTP
    logger.info("Sent notification email to %s", to)
    return SENT


def main() -> None:
    load_dotenv(ROOT / ".env")
    try:
        notify(ROOT)
    except Exception as exc:  # noqa: BLE001 - by hand, a failed send is a log line
        logger.error("Failed to send notification email: %s", exc)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    main()
