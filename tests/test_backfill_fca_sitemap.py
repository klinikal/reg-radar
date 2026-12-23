"""FCA sitemap backfill (#243): window edges, a URL held under another label,
a page without a published time, a PDF dated by lastmod, a dry run that writes
nothing. Offline: every fetch is served from tests/fixtures/fca_sitemap/."""
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from collector.schema import Item, make_item_id
from collector.storage import init_db, insert_item
from scripts import backfill_fca_sitemap as bf

FIX = Path(__file__).parent / "fixtures" / "fca_sitemap"
S = "https://www.fca.org.uk"


def _fetch(url, *_a, **_k):
    if url == bf.SITEMAP_ROOT:
        return (FIX / "sitemap_page.xml").read_bytes()
    page = FIX / "pages" / (url.rsplit("/", 1)[-1] + ".html")
    return page.read_bytes() if page.exists() else None


def _page(url):
    data = _fetch(url)
    if data is None:
        raise bf.PageGone(url)
    return data.decode()


def _hold(engine, url, label):
    when = datetime(2026, 11, 10, tzinfo=timezone.utc)
    insert_item(engine, Item(
        id=make_item_id("uk-fca", url, when), regulator_id="uk-fca", source_label=label, title="held", url=url,
        published_at=when, fetched_at=when, date_inferred=False, language="en", content_snippet="", source_type="rss",
    ))


@pytest.fixture(scope="module")
def config():
    return bf._load_config()


def _run(tmp_path, monkeypatch, config, *argv, fetch_page=None):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    args = bf.build_parser().parse_args(["--since", "2026-11-01", "--until", "2026-11-30", "--delay", "0", *argv])
    return bf.run(args, fetch=_fetch, sources=config[0], taxonomy=config[1], rules=config[2], fetch_page=fetch_page or _page)


def _items(tmp_path):
    conn = sqlite3.connect(tmp_path / "t.db")
    try:
        return conn.execute("SELECT url, source_label, published_at, date_inferred FROM items ORDER BY url").fetchall()
    finally:
        conn.close()


def test_policy_window_edges_other_label_pdf_and_missing_time(tmp_path, monkeypatch, config, capsys):
    engine = init_db(str(tmp_path / "t.db"))
    _hold(engine, f"{S}/publications/consultation-papers/held-other-label", "policy_and_guidance_feed")
    _hold(engine, f"{S}/publication/final-notices/held-other-label.pdf", "some_other_label")
    assert _run(tmp_path, monkeypatch, config) == 0
    rows = {u.rsplit("/", 1)[-1]: (lbl, inferred) for u, lbl, _p, inferred in _items(tmp_path) if "held" not in u}
    assert rows == {
        "in-window": ("policy_and_guidance", 0),
        "edge-first": ("policy_and_guidance", 0),            # published 1 Nov 00:00, first day of the window
        "edge-last": ("policy_and_guidance", 0),             # published 30 Nov 23:59, last day
        "no-published-time": ("policy_and_guidance", 1),     # no meta: lastmod (15 Nov), flagged inferred
    }   # before/after-window pages, the 2 Dec PDF (lastmod outside) and corporate documents are absent
    assert len(_items(tmp_path)) == 6   # 2 held + 4 new; the held URLs were not inserted again


def test_pdf_under_publications_is_dated_by_lastmod(tmp_path, monkeypatch, config):
    args = bf.build_parser().parse_args(["--since", "2026-12-02", "--until", "2026-12-02", "--delay", "0", "--category", "policy_and_guidance"])
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    assert bf.run(args, fetch=_fetch, sources=config[0], taxonomy=config[1], rules=config[2], fetch_page=_page) == 0
    got = {u.rsplit("/", 1)[-1]: inferred for u, _l, _p, inferred in _items(tmp_path)}
    assert got["some-notes.pdf"] == 1   # no page fetched: lastmod, inferred


def test_notices_dated_by_lastmod_and_labelled(tmp_path, monkeypatch, config):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    args = bf.build_parser().parse_args(["--since", "2026-10-22", "--category", "notices_and_decisions"])
    assert bf.run(args, fetch=_fetch, sources=config[0], taxonomy=config[1], rules=config[2]) == 0
    rows = _items(tmp_path)
    assert [(u.rsplit("/", 1)[-1], lbl, inferred) for u, lbl, _p, inferred in rows] == [
        ("acme-ltd-2026.pdf", "notices_and_decisions", 1),   # lastmod 2026-10-22 is the first day of the window
        ("held-other-label.pdf", "notices_and_decisions", 1),
    ]
    conn = sqlite3.connect(tmp_path / "t.db")
    labels = conn.execute("SELECT axis, value FROM classifications WHERE by='source_default'").fetchall()
    conn.close()
    assert ('document_type', 'enforcement') in labels   # the source's configured label was applied


def test_dedup_by_url_across_labels(tmp_path):
    engine = init_db(str(tmp_path / "t.db"))
    _hold(engine, f"{S}/publications/x/Held/", "policy_and_guidance")   # different case and trailing slash
    held = bf.held_urls(str(tmp_path / "t.db"))
    assert bf._normalise(f"{S}/publications/x/held?utm=1") in held
    assert bf._normalise("https://fca.org.uk/publications/x/held") in held          # bare host = www
    assert bf._normalise(f"{S}/publications/x/h%65ld") in held                       # encoded = decoded
    assert bf._normalise(f"{S}/publications/a%20b") == bf._normalise(f"{S}/publications/a b")


def test_dry_run_writes_nothing(tmp_path, monkeypatch, config, capsys):
    assert _run(tmp_path, monkeypatch, config, "--dry-run") == 0
    assert not (tmp_path / "t.db").exists()           # not even created
    out = capsys.readouterr().out
    assert "policy_and_guidance: 5 to insert" in out and "[DRY RUN]" in out


def test_max_pages_caps_fetches(tmp_path, monkeypatch, config, capsys):
    assert _run(tmp_path, monkeypatch, config, "--dry-run", "--max-pages", "1", "--category", "policy_and_guidance") == 0
    assert "capped" in capsys.readouterr().out


def test_parse_page_meta():
    html = ('<meta property="og:title" content="Gaming trading: how apps" />'
            '<meta property="article:published_time" content="2022-11-16T14:17:11+00:00" />')
    title, published = bf.parse_page(html)
    assert title == "Gaming trading: how apps" and published == datetime(2022, 11, 16, 14, 17, 11, tzinfo=timezone.utc)
    assert bf.parse_page("<html></html>") == (None, None)


def test_bad_dates_and_category_are_refused_with_one_line(capsys):
    assert bf.validate_window("2026-13-01", "", "all") and bf.validate_window("2026-11-30", "2026-11-01", "all")
    assert bf.validate_window("2026-11-01", "", "nope") and bf.validate_window("2026-11-01", "2026-11-30", "all") is None


def test_a_block_stops_the_page_loop(tmp_path, monkeypatch, config):
    calls = []

    def blocked(url):
        calls.append(url)
        raise bf.BlockedFetchError("challenge")
    assert _run(tmp_path, monkeypatch, config, "--category", "policy_and_guidance", fetch_page=blocked) == 1
    assert len(calls) == 1 and not (tmp_path / "t.db").exists()      # stopped at once, nothing inserted


def test_404_is_skipped_and_listed_but_three_failures_in_a_row_stop(tmp_path, monkeypatch, config, capsys):
    def gone(url):
        raise bf.PageGone(url)
    assert _run(tmp_path, monkeypatch, config, "--dry-run", "--category", "policy_and_guidance", fetch_page=gone) == 0
    assert "pages gone (404/410, skipped)" in capsys.readouterr().out and not capsys.readouterr().err
    calls = []

    def flaky(url):
        calls.append(url)
        raise RuntimeError("500")
    assert _run(tmp_path, monkeypatch, config, "--dry-run", "--category", "policy_and_guidance", fetch_page=flaky) == 1
    assert len(calls) == 3


def test_old_year_notices_are_skipped_and_folders_reported(tmp_path, monkeypatch, config, capsys):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    args = bf.build_parser().parse_args(["--since", "2026-10-22", "--category", "notices_and_decisions", "--dry-run"])
    assert bf.run(args, fetch=_fetch, sources=config[0], taxonomy=config[1], rules=config[2]) == 0
    out = capsys.readouterr().out
    assert "1 notices skipped for an old year" in out and "final-notices: 2 notices" in out
    assert bf.has_old_year(f"{S}/publication/final-notices/academy-pro-limited-2023.pdf")
    assert not bf.has_old_year(f"{S}/publication/final-notices/acme-ltd-2026.pdf")
