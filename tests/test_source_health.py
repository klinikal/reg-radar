from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from scripts import source_health

from collector.adapters.http import BlockedFetchError
from collector.schema import Item
from scripts.source_health import (
    load_regulators,
    MAX_FIXTURE_BYTES,
    _detail_probe_candidates,
    assert_contract,
    capture,
    check_detail_page,
    check_detail_page_sample,
    check_source,
    close_issue_if_open,
    fetch_raw,
    find_open_issue,
    fixture_extension,
    fixture_path,
    issue_title,
    iter_enabled_sources,
    main,
    open_or_update_issue,
    parse_fixture,
    run_all_checks,
)


def _make_item(title="A title", url="https://example.com/1", published_at=None, date_inferred=False):
    now = datetime.now(timezone.utc)
    return Item(
        id="x", regulator_id="esma", source_label="all_news", title=title, url=url,
        published_at=published_at, fetched_at=now, date_inferred=date_inferred,
        language="en", content_snippet="", source_type="rss",
    )


def test_assert_contract_passes_with_resolved_published_at():
    assert_contract([_make_item(published_at=datetime.now(timezone.utc))])


def test_assert_contract_passes_with_date_inferred():
    assert_contract([_make_item(date_inferred=True)])


def test_assert_contract_fails_on_empty_list():
    with pytest.raises(AssertionError, match="0 items"):
        assert_contract([])


def test_assert_contract_fails_when_no_item_has_title_url_and_date():
    # published_at is None and date_inferred is False - neither condition is met.
    with pytest.raises(AssertionError):
        assert_contract([_make_item(published_at=None, date_inferred=False)])


def test_assert_contract_fails_on_empty_title():
    with pytest.raises(AssertionError):
        assert_contract([_make_item(title="", date_inferred=True)])


def test_parse_fixture_scrape_with_extract_pdf_text_does_not_touch_network():
    # es-cnmv/warnings_unregistered has extract_pdf_text: true in real
    # config - _parse_scrape() would otherwise fetch every matched item's
    # URL. parse_fixture(..., fetch_pdf=False) must yield items without
    # ever calling the network fetch, proven by making that fetch raise.
    regulators = load_regulators("config/regulators")
    regulator = next(r for r in regulators if r["id"] == "es-cnmv")
    source = next(s for s in regulator["sources"] if s["label"] == "warnings_unregistered")
    assert source["scrape"]["extract_pdf_text"] is True

    content = fixture_path("es-cnmv", source).read_bytes()

    with patch("collector.adapters.scrape.fetch_bytes", side_effect=AssertionError("network call made from offline parse")):
        items = parse_fixture(source, "es-cnmv", content, fetch_pdf=False)

    assert_contract(items)


def test_fixture_extension_rss_and_atom_are_xml():
    assert fixture_extension("rss") == "xml"
    assert fixture_extension("atom") == "xml"


def test_fixture_extension_scrape_and_page_watch_are_html():
    assert fixture_extension("scrape") == "html"
    assert fixture_extension("page_watch") == "html"


def test_fixture_path_uses_regulator_id_and_label():
    path = fixture_path("esma", {"label": "all_news", "type": "rss"})
    assert path.parts[-2:] == ("esma", "all_news.xml")


def test_iter_enabled_sources_skips_disabled_regulator():
    regulators = [{"id": "r1", "enabled": False, "sources": [{"label": "s1", "type": "rss"}]}]
    assert list(iter_enabled_sources(regulators)) == []


def test_iter_enabled_sources_skips_disabled_source():
    regulators = [{"id": "r1", "sources": [
        {"label": "s1", "type": "rss", "enabled": False},
        {"label": "s2", "type": "rss"},
    ]}]
    results = list(iter_enabled_sources(regulators))
    assert len(results) == 1
    assert results[0][1]["label"] == "s2"


def test_iter_enabled_sources_defaults_enabled_true():
    regulators = [{"id": "r1", "sources": [{"label": "s1", "type": "rss"}]}]
    results = list(iter_enabled_sources(regulators))
    assert len(results) == 1


def test_fetch_raw_retries_through_flaresolverr_when_blocked():
    # A non-cloudflare_protected source (uk-fca's scrape sources, #85/#86)
    # gets Cloudflare-challenged from the runner IP - fetch_raw should
    # retry once through FlareSolverr rather than reporting the block.
    regulator = {"id": "uk-fca", "cloudflare_protected": False}
    source = {"label": "news", "type": "rss", "url": "https://example.com/rss"}
    cfg = {"flaresolverr_url": "http://flaresolverr:8191"}
    mock_adapter = MagicMock()
    mock_adapter.fetch_raw.side_effect = [BlockedFetchError("cf-mitigated: challenge"), b"<rss>ok</rss>"]

    with patch("scripts.source_health.get_adapter", return_value=mock_adapter):
        content = fetch_raw(regulator, source, cfg)

    assert content == b"<rss>ok</rss>"
    assert mock_adapter.fetch_raw.call_count == 2
    first_ctx = mock_adapter.fetch_raw.call_args_list[0].args[1]
    retry_ctx = mock_adapter.fetch_raw.call_args_list[1].args[1]
    assert first_ctx.flaresolverr_url is None
    assert retry_ctx.flaresolverr_url == "http://flaresolverr:8191"


def test_fetch_raw_does_not_retry_when_flaresolverr_url_unset():
    regulator = {"id": "uk-fca", "cloudflare_protected": False}
    source = {"label": "news", "type": "rss", "url": "https://example.com/rss"}
    cfg = {}
    mock_adapter = MagicMock()
    mock_adapter.fetch_raw.side_effect = BlockedFetchError("cf-mitigated: challenge")

    with patch("scripts.source_health.get_adapter", return_value=mock_adapter):
        with pytest.raises(BlockedFetchError):
            fetch_raw(regulator, source, cfg)

    assert mock_adapter.fetch_raw.call_count == 1


def test_fetch_raw_reraises_the_original_block_when_flaresolverr_also_fails():
    # The safety argument for the whole retry: a genuine, permanent block
    # must still be reported, and reported with the signature the source
    # actually returned - not FlareSolverr's generic failure message.
    regulator = {"id": "uk-fca", "cloudflare_protected": False}
    source = {"label": "news", "type": "rss", "url": "https://example.com/rss"}
    cfg = {"flaresolverr_url": "http://flaresolverr:8191"}
    mock_adapter = MagicMock()
    mock_adapter.fetch_raw.side_effect = [
        BlockedFetchError("cf-mitigated: challenge"),
        RuntimeError("Failed to fetch https://example.com/rss"),
    ]

    with patch("scripts.source_health.get_adapter", return_value=mock_adapter):
        with pytest.raises(BlockedFetchError, match="cf-mitigated: challenge"):
            fetch_raw(regulator, source, cfg)

    assert mock_adapter.fetch_raw.call_count == 2


def test_check_source_returns_none_on_success():
    regulator = {"id": "esma", "cloudflare_protected": False}
    source = {"label": "all_news", "type": "rss", "url": "https://example.com/rss"}
    with patch("scripts.source_health.fetch_raw", return_value=b"<rss></rss>"), \
         patch("scripts.source_health.parse_fixture", return_value=[_make_item(date_inferred=True)]):
        assert check_source(regulator, source, {}) is None


def test_check_source_returns_error_string_on_fetch_failure():
    regulator = {"id": "esma", "cloudflare_protected": False}
    source = {"label": "all_news", "type": "rss", "url": "https://example.com/rss"}
    with patch("scripts.source_health.fetch_raw", side_effect=RuntimeError("failed to fetch")):
        error = check_source(regulator, source, {})
    assert error == "failed to fetch"


def test_check_source_returns_error_string_on_zero_items():
    regulator = {"id": "esma", "cloudflare_protected": False}
    source = {"label": "all_news", "type": "rss", "url": "https://example.com/rss"}
    with patch("scripts.source_health.fetch_raw", return_value=b"<rss></rss>"), \
         patch("scripts.source_health.parse_fixture", return_value=[]):
        error = check_source(regulator, source, {})
    assert "0 items" in error


def test_issue_title_is_stable_for_the_same_source():
    assert issue_title("esma", "all_news") == issue_title("esma", "all_news")
    assert issue_title("esma", "all_news") != issue_title("esma", "library")


def _mock_gh_result(stdout=""):
    result = MagicMock()
    result.stdout = stdout
    return result


def test_find_open_issue_returns_number_on_title_match():
    payload = '[{"number": 42, "title": "source-health: esma/all_news failing"}]'
    with patch("scripts.source_health._gh", return_value=_mock_gh_result(payload)):
        assert find_open_issue("esma", "all_news") == "42"


def test_find_open_issue_returns_none_when_no_title_matches():
    payload = '[{"number": 42, "title": "some other issue"}]'
    with patch("scripts.source_health._gh", return_value=_mock_gh_result(payload)):
        assert find_open_issue("esma", "all_news") is None


def test_open_or_update_issue_creates_when_none_open():
    with patch("scripts.source_health.find_open_issue", return_value=None), \
         patch("scripts.source_health._gh") as mock_gh:
        open_or_update_issue("esma", "all_news", "boom")
    args = mock_gh.call_args[0]
    assert args[0] == "issue" and args[1] == "create"


def test_open_or_update_issue_comments_when_already_open():
    with patch("scripts.source_health.find_open_issue", return_value="42"), \
         patch("scripts.source_health._gh") as mock_gh:
        open_or_update_issue("esma", "all_news", "boom")
    args = mock_gh.call_args[0]
    assert args[0] == "issue" and args[1] == "comment" and args[2] == "42"


def test_close_issue_if_open_closes_existing_issue():
    with patch("scripts.source_health.find_open_issue", return_value="42"), \
         patch("scripts.source_health._gh") as mock_gh:
        close_issue_if_open("esma", "all_news")
    args = mock_gh.call_args[0]
    assert args[0] == "issue" and args[1] == "close" and args[2] == "42"


def test_close_issue_if_open_noop_when_nothing_open():
    with patch("scripts.source_health.find_open_issue", return_value=None), \
         patch("scripts.source_health._gh") as mock_gh:
        close_issue_if_open("esma", "all_news")
    mock_gh.assert_not_called()


def test_run_all_checks_files_issue_on_failure_and_closes_on_recovery():
    regulators = [{"id": "esma", "sources": [
        {"label": "broken", "type": "rss", "url": "https://example.com/broken"},
        {"label": "healthy", "type": "rss", "url": "https://example.com/healthy"},
    ]}]

    def fake_check(regulator, source, cfg, warnings=None, items_out=None):
        return "boom" if source["label"] == "broken" else None

    with patch("scripts.source_health.check_source", side_effect=fake_check), \
         patch("scripts.source_health.open_or_update_issue") as mock_open, \
         patch("scripts.source_health.close_issue_if_open") as mock_close:
        results = run_all_checks(regulators, {})

    assert results == {"esma/broken": "boom", "esma/healthy": None}
    mock_open.assert_called_once_with("esma", "broken", "boom")
    mock_close.assert_called_once_with("esma", "healthy")


def test_check_detail_page_returns_none_on_recovered():
    regulator = {"id": "hu-mnb", "detail_selector": ".main", "cloudflare_protected": False}
    source = {"label": "news", "type": "rss"}
    with patch("scripts.source_health.fetch_detail_body", return_value={"status": "recovered"}) as mock_fetch:
        assert check_detail_page(regulator, source, "https://mnb.example/1", {}) is None
    mock_fetch.assert_called_once()


def test_check_detail_page_returns_reason_on_failure():
    regulator = {"id": "hu-mnb", "detail_selector": ".main", "cloudflare_protected": False}
    source = {"label": "news", "type": "rss"}
    with patch("scripts.source_health.fetch_detail_body",
               return_value={"status": "not_found", "reason": "404 not found"}):
        assert check_detail_page(regulator, source, "https://mnb.example/1", {}) == "404 not found"


def test_check_detail_page_retries_through_flaresolverr_on_block():
    # Same divergence fetch_raw makes for the feed check (issue #85/#86):
    # this runner's IP can get challenged even for a regulator not marked
    # cloudflare_protected, so a block gets one retry through FlareSolverr
    # before being reported.
    regulator = {"id": "hu-mnb", "detail_selector": ".main", "cloudflare_protected": False}
    source = {"label": "news", "type": "rss"}
    cfg = {"flaresolverr_url": "http://flaresolverr:8191"}
    with patch("scripts.source_health.fetch_detail_body", side_effect=[
        {"status": "blocked", "reason": "blocked: challenge"},
        {"status": "recovered"},
    ]) as mock_fetch:
        assert check_detail_page(regulator, source, "https://mnb.example/1", cfg) is None
    assert mock_fetch.call_count == 2
    assert mock_fetch.call_args_list[1].kwargs["flaresolverr_url"] == "http://flaresolverr:8191"


def test_check_detail_page_does_not_retry_when_already_cloudflare_protected():
    regulator = {"id": "hu-mnb", "detail_selector": ".main", "cloudflare_protected": True}
    source = {"label": "news", "type": "rss"}
    cfg = {"flaresolverr_url": "http://flaresolverr:8191"}
    with patch("scripts.source_health.fetch_detail_body",
               return_value={"status": "blocked", "reason": "blocked: challenge"}) as mock_fetch:
        assert check_detail_page(regulator, source, "https://mnb.example/1", cfg) == "blocked: challenge"
    assert mock_fetch.call_count == 1


def test_detail_probe_candidates_takes_up_to_3_http_urls():
    items = [_make_item(url=u) for u in (
        "https://a.example/1", "ftp://b.example/2", "https://c.example/3",
        "http://d.example/4", "https://e.example/5",
    )]
    assert _detail_probe_candidates(items) == [
        "https://a.example/1", "https://c.example/3", "http://d.example/4",
    ]


def test_check_detail_page_sample_returns_none_on_no_urls():
    assert check_detail_page_sample({}, {}, [], {}) == "no item url to probe"


def test_check_detail_page_sample_stops_at_first_success():
    regulator = {"id": "hu-mnb", "detail_selector": ".main", "cloudflare_protected": False}
    source = {"label": "news", "type": "rss"}
    with patch("scripts.source_health.check_detail_page",
               side_effect=["404 not found", None]) as mock_detail:
        result = check_detail_page_sample(
            regulator, source, ["https://mnb.example/1", "https://mnb.example/2"], {},
        )
    assert result is None
    assert mock_detail.call_count == 2


def test_check_detail_page_sample_fails_only_when_all_attempts_fail():
    regulator = {"id": "hu-mnb", "detail_selector": ".main", "cloudflare_protected": False}
    source = {"label": "news", "type": "rss"}
    urls = ["https://mnb.example/1", "https://mnb.example/2", "https://mnb.example/3"]
    reasons = ["404 not found", "blocked: challenge", "selector miss"]
    with patch("scripts.source_health.check_detail_page", side_effect=reasons) as mock_detail:
        result = check_detail_page_sample(regulator, source, urls, {})
    assert mock_detail.call_count == 3
    for url, reason in zip(urls, reasons):
        assert f"{url}: {reason}" in result


def test_run_all_checks_probes_detail_page_once_per_regulator():
    regulators = [{"id": "hu-mnb", "detail_selector": ".main", "sources": [
        {"label": "news", "type": "rss", "url": "https://mnb.example/feed"},
    ]}]

    def fake_check(regulator, source, cfg, warnings=None, items_out=None):
        if items_out is not None:
            items_out.append(_make_item(url="https://mnb.example/article/1"))
        return None

    with patch("scripts.source_health.check_source", side_effect=fake_check), \
         patch("scripts.source_health.check_detail_page", return_value=None) as mock_detail, \
         patch("scripts.source_health.open_or_update_issue") as mock_open, \
         patch("scripts.source_health.close_issue_if_open") as mock_close:
        results = run_all_checks(regulators, {})

    assert results == {"hu-mnb/news": None, "hu-mnb/detail_page": None}
    mock_detail.assert_called_once_with(regulators[0], regulators[0]["sources"][0],
                                         "https://mnb.example/article/1", {})
    mock_close.assert_any_call("hu-mnb", "detail_page")


def test_run_all_checks_reports_detail_page_failure_without_touching_feed_source():
    regulators = [{"id": "hu-mnb", "detail_selector": ".main", "sources": [
        {"label": "news", "type": "rss", "url": "https://mnb.example/feed"},
    ]}]

    def fake_check(regulator, source, cfg, warnings=None, items_out=None):
        if items_out is not None:
            items_out.append(_make_item(url="https://mnb.example/article/1"))
        return None

    with patch("scripts.source_health.check_source", side_effect=fake_check), \
         patch("scripts.source_health.check_detail_page", return_value="blocked: challenge"), \
         patch("scripts.source_health.open_or_update_issue") as mock_open, \
         patch("scripts.source_health.close_issue_if_open") as mock_close:
        results = run_all_checks(regulators, {})

    assert results["hu-mnb/news"] is None
    assert "https://mnb.example/article/1: blocked: challenge" in results["hu-mnb/detail_page"]
    mock_open.assert_called_once_with("hu-mnb", "detail_page", results["hu-mnb/detail_page"])
    mock_close.assert_called_once_with("hu-mnb", "news")  # feed source's own health unaffected


def test_run_all_checks_detail_page_passes_when_second_of_three_items_succeeds():
    regulators = [{"id": "hu-mnb", "detail_selector": ".main", "sources": [
        {"label": "news", "type": "rss", "url": "https://mnb.example/feed"},
    ]}]
    urls = ["https://mnb.example/article/1", "https://mnb.example/article/2", "https://mnb.example/article/3"]

    def fake_check(regulator, source, cfg, warnings=None, items_out=None):
        if items_out is not None:
            items_out.extend(_make_item(url=u) for u in urls)
        return None

    with patch("scripts.source_health.check_source", side_effect=fake_check), \
         patch("scripts.source_health.check_detail_page", side_effect=["blocked: challenge", None, None]) as mock_detail, \
         patch("scripts.source_health.open_or_update_issue") as mock_open, \
         patch("scripts.source_health.close_issue_if_open") as mock_close:
        results = run_all_checks(regulators, {})

    assert results == {"hu-mnb/news": None, "hu-mnb/detail_page": None}
    assert mock_detail.call_count == 2  # stopped after the second (successful) attempt
    mock_close.assert_any_call("hu-mnb", "detail_page")
    mock_open.assert_not_called()


def test_run_all_checks_detail_page_fails_only_when_all_three_items_fail():
    regulators = [{"id": "hu-mnb", "detail_selector": ".main", "sources": [
        {"label": "news", "type": "rss", "url": "https://mnb.example/feed"},
    ]}]
    urls = ["https://mnb.example/article/1", "https://mnb.example/article/2", "https://mnb.example/article/3"]
    reasons = ["404 not found", "blocked: challenge", "selector miss"]

    def fake_check(regulator, source, cfg, warnings=None, items_out=None):
        if items_out is not None:
            items_out.extend(_make_item(url=u) for u in urls)
        return None

    with patch("scripts.source_health.check_source", side_effect=fake_check), \
         patch("scripts.source_health.check_detail_page", side_effect=reasons) as mock_detail, \
         patch("scripts.source_health.open_or_update_issue") as mock_open, \
         patch("scripts.source_health.close_issue_if_open") as mock_close:
        results = run_all_checks(regulators, {})

    assert results["hu-mnb/news"] is None
    detail_error = results["hu-mnb/detail_page"]
    assert mock_detail.call_count == 3
    for url, reason in zip(urls, reasons):
        assert f"{url}: {reason}" in detail_error
    mock_open.assert_called_once_with("hu-mnb", "detail_page", detail_error)


def test_run_all_checks_skips_detail_page_probe_without_detail_selector():
    regulators = [{"id": "esma", "sources": [
        {"label": "news", "type": "rss", "url": "https://esma.example/feed"},
    ]}]

    def fake_check(regulator, source, cfg, warnings=None, items_out=None):
        assert items_out is None
        return None

    with patch("scripts.source_health.check_source", side_effect=fake_check), \
         patch("scripts.source_health.check_detail_page") as mock_detail, \
         patch("scripts.source_health.open_or_update_issue"), \
         patch("scripts.source_health.close_issue_if_open"):
        results = run_all_checks(regulators, {})

    assert results == {"esma/news": None}
    mock_detail.assert_not_called()


def test_capture_writes_fixture_file(tmp_path):
    regulator = {"id": "esma", "cloudflare_protected": False}
    source = {"label": "all_news", "type": "rss", "url": "https://example.com/rss"}
    with patch("scripts.source_health.fetch_raw", return_value=b"<rss>content</rss>"), \
         patch("scripts.source_health.FIXTURES_DIR", tmp_path):
        path, size = capture(regulator, source, {})
    assert path.read_bytes() == b"<rss>content</rss>"
    assert size == len(b"<rss>content</rss>")


def test_capture_dry_run_does_not_write_file(tmp_path):
    regulator = {"id": "esma", "cloudflare_protected": False}
    source = {"label": "all_news", "type": "rss", "url": "https://example.com/rss"}
    with patch("scripts.source_health.fetch_raw", return_value=b"<rss>content</rss>"), \
         patch("scripts.source_health.FIXTURES_DIR", tmp_path):
        path, size = capture(regulator, source, {}, dry_run=True)
    assert not path.exists()
    assert size == len(b"<rss>content</rss>")


def test_capture_raises_and_does_not_write_when_over_size_cap():
    regulator = {"id": "esma", "cloudflare_protected": False}
    source = {"label": "all_news", "type": "rss", "url": "https://example.com/rss"}
    oversized = b"x" * (MAX_FIXTURE_BYTES + 1)
    with patch("scripts.source_health.fetch_raw", return_value=oversized):
        with pytest.raises(ValueError, match="exceeds"):
            capture(regulator, source, {})


def test_run_all_checks_skips_issue_filing_when_disabled():
    regulators = [{"id": "esma", "sources": [{"label": "broken", "type": "rss", "url": "https://example.com/broken"}]}]
    with patch("scripts.source_health.check_source", return_value="boom"), \
         patch("scripts.source_health.open_or_update_issue") as mock_open, \
         patch("scripts.source_health.close_issue_if_open") as mock_close:
        run_all_checks(regulators, {}, file_issues=False)
    mock_open.assert_not_called()
    mock_close.assert_not_called()


def test_main_exits_zero_when_failures_were_successfully_reported():
    # A source that fails but gets its GitHub issue filed/updated is a
    # tracked, expected outcome (flaky sites self-recover) - not something
    # that should also fail the CI job and page the operator.
    with patch("scripts.source_health.load_regulators", return_value=[]), \
         patch("collector.main.load_config", return_value={}), \
         patch("scripts.source_health.run_all_checks",
               return_value={"es-cnmv/press_releases": "timed out"}):
        assert main([]) == 0


def test_main_exits_nonzero_when_a_failure_could_not_be_reported():
    with patch("scripts.source_health.load_regulators", return_value=[]), \
         patch("collector.main.load_config", return_value={}), \
         patch("scripts.source_health.run_all_checks") as mock_run:
        def fake_run(regs, cfg, file_issues=True, warnings=None, report_failures=None, **_):
            report_failures.append("es-cnmv/press_releases")
            return {"es-cnmv/press_releases": "timed out"}
        mock_run.side_effect = fake_run
        assert main([]) == 1


def test_main_no_file_issues_flag_is_honoured_as_a_dry_run():
    # argv was previously ignored entirely - --no-file-issues must reach
    # run_all_checks as file_issues=False so a dry run files nothing.
    with patch("scripts.source_health.load_regulators", return_value=[]), \
         patch("collector.main.load_config", return_value={}), \
         patch("scripts.source_health.run_all_checks", return_value={}) as mock_run:
        assert main(["--no-file-issues"]) == 0
    assert mock_run.call_args.kwargs["file_issues"] is False


def test_main_defaults_to_filing_nothing(monkeypatch):
    monkeypatch.delenv("SOURCE_HEALTH_ISSUE_SCOPE", raising=False)
    with patch("scripts.source_health.load_regulators", return_value=[]), \
         patch("collector.main.load_config", return_value={}), \
         patch("scripts.source_health.run_all_checks", return_value={}) as mock_run:
        assert main([]) == 0
    assert mock_run.call_args.kwargs["file_issues"] is False


def test_main_wildcard_scope_files_for_every_regulator():
    with patch("scripts.source_health.load_regulators", return_value=[]), \
         patch("collector.main.load_config", return_value={}), \
         patch("scripts.source_health.run_all_checks", return_value={}) as mock_run:
        assert main(["--issue-scope", "*"]) == 0
    assert mock_run.call_args.kwargs["file_issues"] is True
    assert mock_run.call_args.kwargs["issue_regulators"] is None


def test_main_no_file_issues_beats_a_scope():
    with patch("scripts.source_health.load_regulators", return_value=[]), \
         patch("collector.main.load_config", return_value={}), \
         patch("scripts.source_health.run_all_checks", return_value={}) as mock_run:
        main(["--issue-scope", "*", "--no-file-issues"])
    assert mock_run.call_args.kwargs["file_issues"] is False


def test_scope_default_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("SOURCE_HEALTH_ISSUE_SCOPE", "*")
    assert source_health.parse_args([]).issue_scope == "*"


_REGS = [
    {"id": "uk-fca", "jurisdiction": "gb", "sources": [{"label": "a"}]},
    {"id": "se-fi", "jurisdiction": "se", "sources": [{"label": "a"}]},
    {"id": "esma", "jurisdiction": "eu", "sources": [{"label": "a"}]},
]
_JURIS = "config/jurisdictions.yaml"


def test_scope_empty_is_no_regulators():
    assert source_health.resolve_issue_scope("", _REGS, _JURIS) == set()
    assert source_health.resolve_issue_scope(None, _REGS, _JURIS) == set()


def test_scope_star_means_all():
    assert source_health.resolve_issue_scope("gb, *", _REGS, _JURIS) is None


def test_scope_uses_the_one_meaning_of_a_jurisdiction():
    assert source_health.resolve_issue_scope("gb", _REGS, _JURIS) == {"uk-fca"}
    assert source_health.resolve_issue_scope("gb se-fi", _REGS, _JURIS) == {"uk-fca", "se-fi"}
    assert source_health.resolve_issue_scope("eu", _REGS, _JURIS) == {"esma"}            # EU-wide bodies only
    assert source_health.resolve_issue_scope("se", _REGS, _JURIS) == {"se-fi", "esma"}   # plus its ancestor's bodies
    assert source_health.resolve_issue_scope("esma,se", _REGS, _JURIS) == {"esma", "se-fi"}


def test_the_old_wildcard_form_is_refused_with_what_to_write():
    from regradar.registry import ModulesConfigError
    with pytest.raises(ModulesConfigError) as exc:
        source_health.resolve_issue_scope("eu/*", _REGS, _JURIS)
    assert "Write `eu`" in str(exc.value) and "SOURCE_HEALTH_ISSUE_SCOPE" in str(exc.value)


def test_scope_rejects_an_unknown_id():
    from regradar.registry import ModulesConfigError
    with pytest.raises(ModulesConfigError) as exc:
        source_health.resolve_issue_scope("swden nope", _REGS, _JURIS)
    assert "'swden'" in str(exc.value) and "`se`" in str(exc.value) and "'nope'" in str(exc.value)


def _two_regulators():
    return [
        {"id": "r1", "sources": [{"label": "a", "type": "rss"}]},
        {"id": "r2", "sources": [{"label": "a", "type": "rss"}]},
    ]


def test_scope_files_only_inside_and_closes_recovered_inside():
    outcomes = {"r1": "boom", "r2": "boom"}
    calls = []
    with patch("scripts.source_health.check_source", side_effect=lambda r, *a, **k: outcomes[r["id"]]), \
         patch("scripts.source_health.ensure_issue_label"), \
         patch("scripts.source_health.open_or_update_issue",
               side_effect=lambda r, *a, **k: calls.append(("open", r)) or True), \
         patch("scripts.source_health.close_issue_if_open",
               side_effect=lambda r, *a, **k: calls.append(("close", r)) or True):
        run_all_checks(_two_regulators(), {}, file_issues=True, issue_regulators={"r1"})
        outcomes["r1"] = None
        run_all_checks(_two_regulators(), {}, file_issues=True, issue_regulators={"r1"})
    assert calls == [("open", "r1"), ("close", "r1")]


def test_main_with_no_scope_never_calls_gh(monkeypatch, capsys):
    monkeypatch.delenv("SOURCE_HEALTH_ISSUE_SCOPE", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    with patch("scripts.source_health.load_regulators", return_value=_two_regulators()), \
         patch("collector.main.load_config", return_value={}), \
         patch("scripts.source_health.check_source", side_effect=["boom", None]), \
         patch("scripts.source_health._gh") as gh, \
         patch("scripts.source_health.subprocess.run") as run:
        assert main([]) == 0
    gh.assert_not_called()
    run.assert_not_called()
    assert "| r1/a | failed | boom | summary only |" in capsys.readouterr().out


def test_report_goes_to_the_step_summary_file(monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    text = source_health.render_report(
        {"r1/a": "boom | pipe", "r2/b": "403 for x", "r3/c": None},
        {"r3/c": ["stale"]}, {"r2/b"}, {"r1"}, True)
    source_health.write_report(text)
    out = summary.read_text()
    assert "3 checked, 1 failed, 1 blocked, 1 warned" in out
    assert "| r1/a | failed | boom \\| pipe | filed |" in out
    assert "| r2/b | blocked | 403 for x | summary only |" in out
    assert "| r3/c | warned | stale | summary only |" in out


def test_main_returns_nonzero_when_every_checked_source_fails():
    # More than one source, all failed: an egress problem, not 44 broken
    # regulators - must fail the job even though every failure was reported.
    with patch("scripts.source_health.load_regulators", return_value=[]), \
         patch("collector.main.load_config", return_value={}), \
         patch("scripts.source_health.run_all_checks",
               return_value={"esma/a": "timed out", "es-cnmv/b": "timed out"}):
        assert main([]) == 1


def test_main_returns_zero_when_only_some_sources_fail():
    with patch("scripts.source_health.load_regulators", return_value=[]), \
         patch("collector.main.load_config", return_value={}), \
         patch("scripts.source_health.run_all_checks",
               return_value={"esma/a": "timed out", "es-cnmv/b": None}):
        assert main([]) == 0


def test_main_single_source_failure_does_not_trip_the_all_failed_check():
    # Exactly one source checked and it failed - a real, isolated failure,
    # not a signal that the whole job lost egress.
    with patch("scripts.source_health.load_regulators", return_value=[]), \
         patch("collector.main.load_config", return_value={}), \
         patch("scripts.source_health.run_all_checks",
               return_value={"esma/a": "timed out"}):
        assert main([]) == 0


def test_fetch_raw_uses_per_source_timeout_and_retries_override():
    regulator = {"id": "es-cnmv", "cloudflare_protected": False}
    source = {"label": "press_releases", "type": "rss", "url": "https://example.com/rss", "timeout": 60, "retries": 5}
    with patch("scripts.source_health.get_adapter") as mock_get_adapter:
        mock_adapter = MagicMock()
        mock_adapter.fetch_raw.return_value = "content"
        mock_get_adapter.return_value = mock_adapter
        fetch_raw(regulator, source, {"timeout": 30, "retries": 3})
    ctx = mock_adapter.fetch_raw.call_args[0][1]
    assert ctx.timeout == 60
    assert ctx.retries == 5
