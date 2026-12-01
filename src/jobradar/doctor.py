"""Check a jobradar setup before the first run: ``python -m jobradar.doctor``.

Read-only. Each check prints one line — ``[ok]``, ``[warn]`` or ``[FAIL]`` —
and the command exits non-zero if anything failed. The point is that a
missing key, a template profile or a typo in a YAML file is named here, in one
place, rather than surfacing as a traceback halfway through a run.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import yaml
from dotenv import load_dotenv

from . import boards, updates
from .apply.pdf import find_browser
from .archive import load_retention
from .config import ConfigError, cost_warnings, load_search_settings
from .markets import DEFAULT_MARKET, Market
from .cv import sync_word_cvs
from .models import Constraints

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]

OK = "ok"
WARN = "warn"
FAIL = "FAIL"

# Every shipped template carries this marker; a profile file that still has it
# has not been replaced with the user's own content.
TEMPLATE_MARKER = "jobradar template:"


@dataclass(frozen=True)
class Check:
    name: str
    level: str
    message: str

    def render(self) -> str:
        return f"[{self.level}] {self.name}: {self.message}"


def _has_marker(path: Path) -> bool:
    try:
        return TEMPLATE_MARKER in path.read_text(encoding="utf-8")
    except OSError:
        return False


def check_python() -> Check:
    v = sys.version_info
    if (v.major, v.minor) >= (3, 11):
        return Check("Python", OK, f"{v.major}.{v.minor}.{v.micro}")
    return Check("Python", FAIL, f"{v.major}.{v.minor} found; jobradar needs 3.11 or newer")


def check_credentials(root: Path, connect: Callable[[], None]) -> Check:
    """`connect` performs the real credential preflight (a free API call);
    injected so tests never touch the network."""
    load_dotenv(root / ".env")
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key == "your_anthropic_api_key_here":
        return Check(
            "Anthropic credentials", FAIL,
            ".env still holds the placeholder key; paste your real key from the Claude Console",
        )
    try:
        connect()
    except Exception as exc:  # noqa: BLE001 - any failure is the finding here
        return Check("Anthropic credentials", FAIL, str(exc).splitlines()[0])
    source = "ANTHROPIC_API_KEY" if key else "an `ant auth login` profile"
    return Check("Anthropic credentials", OK, f"authenticated via {source}")


def check_profile(root: Path) -> list[Check]:
    checks: list[Check] = []
    cvs_dir = root / "profile" / "cvs"
    # Setup is where a Word CV is first dropped in, so the doctor makes its
    # Markdown version here, exactly as every run would.
    outcomes = sync_word_cvs(cvs_dir)
    issues = [o.message for o in outcomes if o.status in ("failed", "kept_edits")]
    news = "; ".join([o.message for o in outcomes if o.status in ("made", "remade")] + issues)
    cvs = [p for p in sorted(cvs_dir.glob("*.md")) if p.name != "README.md"] if cvs_dir.is_dir() else []
    if not cvs:
        checks.append(Check("CVs", FAIL, news or f"no CV found in {cvs_dir.relative_to(root)}/ — add your CV there, as .md or Word (.docx)"))
    else:
        templates = [p.name for p in cvs if _has_marker(p)]
        real = [p.name for p in cvs if not _has_marker(p)]
        if real:
            level = WARN if issues else OK
            detail = "; ".join(filter(None, [news, f"delete the template {', '.join(templates)}" if templates else ""]))
            checks.append(Check("CVs", level, ", ".join(real) + (f" ({detail})" if detail else "")))
        else:
            checks.append(Check("CVs", WARN, f"only the shipped template ({', '.join(templates)}) — scoring will be meaningless until you add your own CV" + (f"; {news}" if news else "")))
    identity = root / "profile" / "identity.md"
    if not identity.exists():
        checks.append(Check("Identity", WARN, "profile/identity.md is missing; interest-fit scoring will have nothing to go on"))
    elif _has_marker(identity):
        checks.append(Check("Identity", WARN, "profile/identity.md is still the template — write your own before trusting any interest score"))
    else:
        checks.append(Check("Identity", OK, "profile/identity.md"))
    return checks


# Above this many boards, the first run is worth a warning: it scans every
# open posting on each of them at once. See docs/COSTS.md.
MANY_BOARDS = 15


def _has_run_before(root: Path) -> bool:
    """Whether a search has already run here. The first-run warning is only
    true of a first run: once the seen store holds postings, the next run
    sees only what is new since the last one."""
    import json

    try:
        return bool(json.loads((root / "data" / "seen_postings.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False


def _market(root: Path) -> Market:
    """The configured market, or the default when search.yaml is unusable
    (check_config reports that on its own line)."""
    try:
        return load_search_settings(root).market
    except ConfigError:
        return DEFAULT_MARKET


def check_boards(root: Path, market: Market = DEFAULT_MARKET) -> Check:
    """The shared catalogue the market reads, config/boards/global.yaml and its
    own file: every entry complete, on a known ATS, and listed once."""
    try:
        entries = boards.read_catalog(root / "config", market)
    except boards.BoardsError as exc:
        return Check("boards", FAIL, str(exc)[:220])
    problems = boards.catalog_problems(entries)
    if problems:
        return Check("boards", FAIL, "; ".join(problems))
    in_global = sum(
        1 for e in entries
        if isinstance(e, dict) and e.get("file", "").endswith(f"/{boards.GLOBAL_BOARDS}.yaml")
    )
    return Check(
        "boards", OK,
        f"{len(entries)} boards in the shared list for {market.country} "
        f"({in_global} global + {len(entries) - in_global} {market.code})",
    )


def check_companies(
    root: Path, market: Market = DEFAULT_MARKET, *, others: tuple[str, ...] = ("web search",)
) -> Check:
    """The selection, config/companies.yaml, resolved against the catalogue.
    `others` names the sources that run without a selection (search.yaml's
    sources); with none of them on, an empty selection searches nothing."""
    try:
        selection = boards.load_companies(root, market)
    except boards.BoardsError as exc:
        return Check("companies.yaml", FAIL, str(exc)[:220])
    if not selection.selected:
        add = (
            "add names from config/boards/ to config/companies.yaml "
            "(start with a handful, see docs/COSTS.md)"
        )
        if not others:
            return Check(
                "companies.yaml", FAIL,
                f"no company boards selected and the web search is off, so a search "
                f"finds nothing — {add}, or switch sources.web_search on in config/search.yaml",
            )
        return Check(
            "companies.yaml", WARN,
            f"no company boards selected yet — {add}. Until then only the "
            f"{' and the '.join(others)} run{'s' if len(others) == 1 else ''}.",
        )
    if selection.errors:
        return Check("companies.yaml", FAIL, "; ".join(selection.errors))
    if selection.warnings:
        return Check("companies.yaml", WARN, "; ".join(selection.warnings))
    count = len(selection.boards)
    if count > MANY_BOARDS and not _has_run_before(root):
        return Check(
            "companies.yaml", WARN,
            f"{count} boards selected — the first run scans every open posting "
            f"on all of them at once and costs far more than a normal day; see "
            f"docs/COSTS.md",
        )
    return Check("companies.yaml", OK, f"{count} boards")


def check_config(root: Path) -> list[Check]:
    market = _market(root)
    try:
        sources = load_search_settings(root).sources
        others = tuple(
            name for name, on in (("web search", sources.web_search.enabled), ("ETH board", sources.eth_jobs.enabled)) if on
        )
    except ConfigError:
        others = ("web search",)  # search.yaml's own check below names the problem
    checks: list[Check] = [check_boards(root, market), check_companies(root, market, others=others)]
    constraints = root / "config" / "constraints.yaml"
    try:
        Constraints.from_dict(yaml.safe_load(constraints.read_text(encoding="utf-8")) or {})
        checks.append(Check("constraints.yaml", OK, "parses"))
    except Exception as exc:  # noqa: BLE001 - report whatever the parser objected to
        checks.append(Check("constraints.yaml", FAIL, str(exc).splitlines()[0]))
    try:
        settings = load_search_settings(root)
        extras = []
        if settings.rav.enabled:
            extras.append("RAV reporting on")
        if settings.sources.eth_jobs.enabled:
            extras.append("ETH board on")
        if not settings.sources.web_search.enabled:
            extras.append("web search off")
        costly = cost_warnings(settings.thresholds, settings.output)
        if costly:
            checks.append(Check(
                "search.yaml", WARN,
                "; ".join(w.short for w in costly) + " — runs will cost more, mostly for "
                "write-ups of postings not worth reading (see docs/COSTS.md)",
            ))
        else:
            checks.append(Check("search.yaml", OK, ", ".join(extras) or "defaults"))
    except ConfigError as exc:
        checks.append(Check("search.yaml", FAIL, str(exc)))
    try:
        load_retention(root)
        checks.append(Check("retention.yaml", OK, "parses"))
    except Exception as exc:  # noqa: BLE001
        checks.append(Check("retention.yaml", FAIL, str(exc).splitlines()[0]))
    return checks


def check_browser() -> Check:
    browser = find_browser()
    if browser:
        return Check("PDF export", OK, browser)
    return Check(
        "PDF export", WARN,
        "no Chrome, Edge or Chromium found — the apply step will write .html files to print yourself",
    )


def check_merge_driver(root: Path) -> Check | None:
    """The shipped .gitattributes keeps your profile, config and state out of
    upstream merges — but only once git knows what `merge=ours` means."""
    if not (root / ".gitattributes").exists() or not (root / ".git").exists():
        return None
    try:
        out = subprocess.run(
            ["git", "config", "--get", "merge.ours.driver"],
            cwd=root, capture_output=True, text=True, check=False,
        )
    except OSError:
        return None
    if out.returncode == 0 and out.stdout.strip():
        return Check("Git merge driver", OK, "merge=ours configured")
    return Check(
        "Git merge driver", WARN,
        "run `git config merge.ours.driver true` so pulling updates never overwrites your profile or config",
    )


def check_updates(root: Path) -> Check | None:
    """Whether this copy can get jobradar's updates. See updates.py; the
    commands are in the README's "Getting updates" and on the browser page."""
    status = updates.update_status(root)
    state = status["state"]
    if state == updates.NO_GIT:
        return None
    if state == updates.READY:
        how = "git pull upstream master" if status["remote"] == "upstream" else "git pull"
        return Check("Getting updates", OK, f"set up: `{how}` brings the latest release")
    if state == updates.FIRST_UPDATE:
        return Check(
            "Getting updates", WARN,
            "the public repo is connected, but the one-time first merge is not done yet: "
            "see \"Getting updates\" in the README",
        )
    return Check(
        "Getting updates", WARN,
        "not set up to receive updates from the public jobradar repo: "
        "see \"Getting updates\" in the README (a one-time setup)",
    )


def check_schedule() -> Check:
    """Whether a scheduler starts the job here, and how its last start went
    (`python -m jobradar.schedule status` has the whole of it). Not having
    one is fine: then the search runs when it's started by hand."""
    from .schedule import install

    try:
        status = install.current_status()
    except install.SchedulerError as exc:
        return Check("Schedule", OK, f"couldn't ask the scheduler ({exc})")
    if not status.installed:
        return Check(
            "Schedule", OK,
            f"not set up: searches run when you start them (`{install.INSTALL}`, docs/SCHEDULE.md)",
        )
    if status.practice:
        return Check(
            "Schedule", WARN,
            f"the test entry is installed, which starts practice runs only: `{install.INSTALL}` "
            "puts the real one in its place",
        )
    if status.elsewhere:
        return Check(
            "Schedule", WARN,
            f"the scheduled job starts another copy of jobradar ({status.elsewhere}): "
            f"`{install.INSTALL}` here to start this one",
        )
    if not status.enabled:
        return Check("Schedule", WARN, "installed but disabled in the scheduler, so it never starts")
    if status.failed:
        return Check(
            "Schedule", WARN,
            f"its last start failed ({install.result_text(status.last_result)}): "
            "`python -m jobradar.schedule run --force` shows why",
        )
    when = f"every day at {status.time}" if status.time else "installed"
    last = f"last start {status.last_start}, ok" if status.last_start else "not started yet"
    return Check("Schedule", OK, f"{when}; {last}")


def run_checks(root: Path, connect: Callable[[], None]) -> list[Check]:
    checks = [check_python(), check_credentials(root, connect)]
    checks += check_profile(root)
    checks += check_config(root)
    checks.append(check_browser())
    if (merge := check_merge_driver(root)) is not None:
        checks.append(merge)
    if (update := check_updates(root)) is not None:
        checks.append(update)
    checks.append(check_schedule())
    return checks


def _default_connect() -> None:
    import anthropic

    from .search.main import _check_authentication

    _check_authentication(anthropic.Anthropic())


def main(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Check this jobradar setup and report what is missing.")
    parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    checks = run_checks(ROOT, _default_connect)
    for check in checks:
        print(check.render())
    failed = [c for c in checks if c.level == FAIL]
    warned = [c for c in checks if c.level == WARN]
    if failed:
        print(f"\n{len(failed)} problem(s) to fix before the first run.")
        raise SystemExit(1)
    print(f"\nReady to run{' — with ' + str(len(warned)) + ' warning(s) above' if warned else ''}.")


if __name__ == "__main__":
    main()
