from jobradar.search.notify import (
    _smtp_config,
    build_html,
    build_message,
    compose_email,
    should_send,
)


def test_smtp_config_treats_empty_optional_secrets_as_defaults(monkeypatch):
    # A key left empty in .env arrives as "" (key present). int("") must not crash;
    # empty host/from must fall back to defaults.
    monkeypatch.setenv("SMTP_USER", "me@gmail.com")
    monkeypatch.setenv("SMTP_PASS", "pw")
    monkeypatch.setenv("EMAIL_TO", "me@gmail.com")
    monkeypatch.setenv("SMTP_PORT", "")
    monkeypatch.setenv("SMTP_HOST", "")
    monkeypatch.setenv("EMAIL_FROM", "")
    cfg = _smtp_config()
    assert cfg["port"] == 587
    assert cfg["host"] == "smtp.gmail.com"
    assert cfg["from"] == "me@gmail.com"


def test_smtp_config_none_when_required_missing(monkeypatch):
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASS", raising=False)
    assert _smtp_config() is None


def test_email_to_defaults_to_smtp_user(monkeypatch):
    # Self-notification: only SMTP_USER + SMTP_PASS needed; EMAIL_TO defaults.
    monkeypatch.setenv("SMTP_USER", "me@gmail.com")
    monkeypatch.setenv("SMTP_PASS", "pw")
    monkeypatch.delenv("EMAIL_TO", raising=False)
    cfg = _smtp_config()
    assert cfg is not None
    assert cfg["to"] == "me@gmail.com"


def test_should_send_true_when_matches():
    assert should_send({"matches": [{"title": "X"}]}) is True


def test_should_send_true_when_degraded():
    assert should_send({"matches": [], "degraded": True}) is True


def test_should_send_false_on_quiet_clean_day():
    assert should_send({"matches": [], "degraded": False}) is False


def test_should_send_always_override(monkeypatch):
    monkeypatch.setenv("JOBRADAR_NOTIFY_ALWAYS", "1")
    assert should_send({"matches": [], "degraded": False}) is True


def test_build_message_includes_headline_and_matches():
    summary = {
        "headline": "1 strong match: PM @ Acme",
        "date": "2026-06-17",
        "matches": [
            {
                "tier": "best",
                "title": "PM",
                "company": "Acme",
                "url": "https://a/1",
                "location": "Zurich, Switzerland",
                "skill_score": 85,
                "interest_score": 78,
                "writeup": "Strong fit because...",
            }
        ],
    }
    subject, body = build_message(summary)
    assert subject == "jobradar — 1 strong match: PM @ Acme"
    assert "[BEST] PM @ Acme" in body
    assert "https://a/1" in body
    assert "Zurich, Switzerland" in body
    assert "85/100" in body
    assert "78/100" in body
    assert "Strong fit because..." in body
    assert "Run date: 2026-06-17" in body


def test_build_message_notes_degraded():
    summary = {"headline": "No matches — run incomplete", "matches": [], "degraded": True, "failed_sources": ["web_search"]}
    _subject, body = build_message(summary)
    assert "Incomplete run - the web search failed. Matches may be missing." in body
    assert "web_search" not in body


def test_build_message_counts_unread_boards_when_they_made_the_run_incomplete():
    summary = {
        "headline": "No matches — run incomplete (11 of 12 boards unread)", "matches": [],
        "degraded": True, "failed_sources": ["company_pages"],
        "unread_boards": ["NVIDIA"] * 11, "boards_total": 12, "blocked_boards": ["NVIDIA"] * 11,
    }
    _subject, body = build_message(summary)
    assert "Incomplete run - 11 of 12 company boards could not be read." in body
    assert "company_pages" not in body
    assert "home connections" not in body
    assert "lets some runs through at random" in body


def test_build_message_handles_missing_fields():
    subject, body = build_message({})
    assert subject == "jobradar — jobradar"
    assert isinstance(body, str)


def test_build_message_writeup_omitted_when_absent():
    # Matches without writeup (e.g. old latest.json) degrade gracefully.
    summary = {
        "headline": "1 okay match",
        "matches": [{"tier": "okay", "title": "PM", "company": "Co", "url": "https://x"}],
    }
    _subject, body = build_message(summary)
    assert "[OKAY] PM @ Co" in body
    assert "https://x" in body


def test_build_message_multiple_matches_separated():
    summary = {
        "headline": "2 okay matches",
        "matches": [
            {"tier": "okay", "title": "PM", "company": "A", "url": "https://a", "writeup": "Writeup A"},
            {"tier": "okay", "title": "APM", "company": "B", "url": "https://b", "writeup": "Writeup B"},
        ],
    }
    _subject, body = build_message(summary)
    assert "---" in body
    assert "Writeup A" in body
    assert "Writeup B" in body


def test_build_html_links_urls_and_keeps_line_breaks():
    body = "Headline\n\n[BEST] PM @ Acme\nLink: https://jobs.example.com/pm?id=1\nSkill: 90/100"
    out = build_html("jobradar — Headline", body)
    assert '<a href="https://jobs.example.com/pm?id=1">' in out
    assert "<br" in out  # one fact per line survives the rendering
    assert "<title>jobradar — Headline</title>" in out


def test_build_html_escapes_markup_in_content():
    out = build_html("<s>", "Title <script>alert(1)</script>")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_compose_email_has_plain_and_html_parts():
    config = {"from": "me@gmail.com", "to": "me@gmail.com"}
    msg = compose_email("subj", "line one\nhttps://example.com/x", config)
    assert msg["Subject"] == "subj"
    plain = msg.get_body(preferencelist=("plain",))
    html_part = msg.get_body(preferencelist=("html",))
    assert plain is not None and "line one" in plain.get_content()
    assert html_part is not None and '<a href="https://example.com/x">' in html_part.get_content()


def test_build_message_names_blocked_boards():
    summary = {"headline": "No matches today (2 boards blocked)", "matches": [], "blocked_boards": ["Roche", "Novartis"]}
    _subject, body = build_message(summary)
    assert "2 board(s) refused this run at Cloudflare's bot check: Roche, Novartis" in body


def test_build_message_without_blocked_boards_says_nothing_of_them():
    _subject, body = build_message({"headline": "No matches today", "matches": []})
    assert "Cloudflare" not in body


def test_blocked_boards_alone_send_no_email():
    # Workday's bot check blocks most boards on most runs, at random: an email
    # for that alone would come every day. The report still names them.
    assert should_send({"matches": [], "degraded": False, "blocked_boards": ["Roche"]}) is False
    assert should_send({"matches": [], "degraded": False, "blocked_boards": []}) is False


def test_an_email_sent_anyway_names_blocked_boards_with_their_last_read():
    summary = {
        "headline": "1 okay match", "matches": [{"tier": "okay", "title": "PM", "company": "Co"}],
        "blocked_boards": ["Julius Baer", "Logitech"],
        "blocked_last_read": {"Julius Baer": "2026-12-03", "Logitech": None},
    }
    assert should_send(summary) is True
    _subject, body = build_message(summary)
    assert "Julius Baer (last read 2026-12-03), Logitech (not read yet)" in body


def test_build_message_puts_run_health_before_the_matches():
    summary = {
        "headline": "1 okay match (run incomplete)",
        "date": "2026-11-27",
        "degraded": True,
        "failed_sources": ["web_search"],
        "blocked_boards": ["Roche"],
        "health": [{"kind": "new", "template": "liveness: %s answered 403", "count": 2, "email": True}],
        "matches": [{"tier": "okay", "title": "PM", "company": "Co", "url": "https://x", "writeup": "Fits."}],
    }
    _subject, body = build_message(summary)
    order = [body.index(s) for s in (
        "## Run health", "Incomplete run", "Cloudflare", "New: liveness: … answered 403 (2 times)",
        "## Matches", "[OKAY] PM @ Co", "Run date: 2026-11-27",
    )]
    assert order == sorted(order)
    assert body.count("## Run health") == 1


def test_build_message_has_no_run_health_section_on_a_clean_run():
    summary = {"headline": "1 okay match", "matches": [{"tier": "okay", "title": "PM", "company": "Co"}]}
    _subject, body = build_message(summary)
    assert "Run health" not in body
    assert body.startswith("1 okay match\n\n## Matches\n\n[OKAY] PM @ Co")


def test_build_html_renders_the_section_headings():
    subject, body = build_message({
        "headline": "h", "degraded": True, "failed_sources": ["x"],
        "matches": [{"tier": "okay", "title": "PM", "company": "Co"}],
    })
    out = build_html(subject, body)
    assert "<h2>Run health</h2>" in out and "<h2>Matches</h2>" in out
