"""Email a summary of the companies a discovery run surfaced.

The scheduled job's monthly discovery (schedule/job.py) runs
`jobradar.board_health` (which writes reports/board_health.md) and
`jobradar.discovery.discover` (which writes data/discovered_companies.yaml),
then this, so
you get a proactive "here are N new companies to review, M boards to fix"
email rather than having to look.

Reuses notify.py's SMTP config/sender. `python -m jobradar.discovery.notify_discovery`
degrades gracefully (exit 0) when there's nothing to send, SMTP isn't
configured, or sending fails; the job calls `send_summary`, which raises on a
failed send so the job can report it.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from pathlib import Path

import yaml

from ..search import notify

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[3]


def load_suggestions(path: Path) -> list[dict]:
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return (data.get("companies") or []) if isinstance(data, dict) else []


def load_health_report(path: Path) -> str:
    """The board-health report body when it flagged something, else "".

    board_health always writes the report (so the artifact reflects the current
    state in git), rendering "## <group>" sections only for boards that call for
    action; a clean run has none, so their presence is the has-findings signal.
    """
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8")
    return text if "\n## " in text else ""


def build_message(suggestions: list[dict], health_report: str = "") -> tuple[str, str]:
    """Compose (subject, body) for the monthly discovery summary. Pure — no I/O."""
    n = len(suggestions)
    n_flagged = health_report.count("\n- **")  # one list item per flagged board

    subject_parts = []
    if n:
        subject_parts.append(f"{n} new compan{'y' if n == 1 else 'ies'}")
    if n_flagged:
        subject_parts.append(f"{n_flagged} board{'' if n_flagged == 1 else 's'} to check")
    subject = "jobradar discovery — " + (", ".join(subject_parts) or "nothing to review")

    sections: list[str] = []
    if suggestions:
        lines = [
            f"Discovery surfaced {n} ATS-verified compan{'y' if n == 1 else 'ies'}. "
            "Review and copy the good ones into config/companies.yaml:",
            "",
        ]
        for c in suggestions:
            name = c.get("name", "?")
            ats = c.get("ats", "?")
            slug = c.get("slug", "?")
            verified = c.get("company_name")
            suffix = f"  [{verified}]" if verified else ""
            lines.append(f"  - {name} ({ats} / {slug}){suffix}")
        sections.append("\n".join(lines))
    if health_report:
        sections.append(health_report.strip())
    return subject, "\n\n".join(sections)


SUGGESTIONS = Path("data") / "discovered_companies.yaml"
HEALTH_REPORT = Path("reports") / "board_health.md"

# What send_summary did.
SENT, NOTHING, NO_SMTP = "sent", "nothing", "no smtp"

_DISCOVERED_ON = re.compile(r"^# Auto-discovered on (\d{4}-\d{2}-\d{2})", re.M)


def discovered_on(path: Path) -> date | None:
    """The date a discovery run wrote the suggestions file, from its header."""
    try:
        head = path.read_text(encoding="utf-8")[:500]
    except OSError:
        return None
    match = _DISCOVERED_ON.search(head)
    try:
        return date.fromisoformat(match.group(1)) if match else None
    except ValueError:
        return None


def _written_on(path: Path) -> date | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).date()
    except OSError:
        return None


def send_summary(root: Path = ROOT, *, fresh_on: date | None = None) -> str:
    """Email the suggestions and the board-health flags. With `fresh_on`,
    only what was written that day: a discovery or board check that failed
    leaves last month's files, which must not be sent again as new. Returns
    SENT, NOTHING or NO_SMTP; raises when sending fails."""
    suggestions_path, health_path = root / SUGGESTIONS, root / HEALTH_REPORT
    suggestions = load_suggestions(suggestions_path)
    health_report = load_health_report(health_path)
    if fresh_on is not None:
        if discovered_on(suggestions_path) != fresh_on:
            suggestions = []
        if _written_on(health_path) != fresh_on:
            health_report = ""
    if not suggestions and not health_report:
        logger.info("Nothing to email (no new companies, no board-health flags).")
        return NOTHING
    config = notify._smtp_config()
    if config is None:
        logger.warning("SMTP not configured (need SMTP_USER and SMTP_PASS) - skipping email")
        return NO_SMTP
    subject, body = build_message(suggestions, health_report)
    notify.send_email(subject, body, config)
    logger.info(
        "Sent discovery summary (%d companies, %d boards flagged) to %s",
        len(suggestions), health_report.count("\n- **"), config["to"],
    )
    return SENT


def main() -> None:
    try:
        send_summary(ROOT)
    except Exception as exc:  # noqa: BLE001 - by hand, a failed send is a log line
        logger.error("Failed to send discovery email: %s", exc)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    main()
