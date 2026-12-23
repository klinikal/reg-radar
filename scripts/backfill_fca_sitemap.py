"""Backfill FCA publications from the sitemap, for when the search page is blocked.

scripts/backfill_fca_publications.py walks the publications search pages, which
Cloudflare has challenged since late October 2026. This script reaches the same
documents through https://www.fca.org.uk/sitemap-main.xml, which answers plain
HTTP, and writes them under the labels the live config already uses:

- policy_and_guidance: sitemap URLs under /publications/ (the include and
  exclude patterns are read from the uk-fca `policy_and_guidance_feed` source,
  so the two never drift). Each page is fetched for its real published time and
  title (`article:published_time`, `og:title`); only those published inside the
  window are kept. A page with no published time falls back to the sitemap
  lastmod and is stored with date_inferred=true; a PDF is dated by lastmod
  without a fetch. Label: `policy_and_guidance`, the label the historic items
  hold (the switched-off search scrape), so the gap fills that history.
- notices_and_decisions: sitemap URLs under the notice and decision folders of
  /publication/ (singular), dated by lastmod (date_inferred=true: a lastmod is
  when the file last changed, not when it was issued) and kept when the date is
  inside the window. These are PDFs; there is nothing to fetch. Label:
  `notices_and_decisions`, with that source's configured labels.

A URL already held for uk-fca under ANY label is skipped (the item id includes
the published time, so the id alone would not catch it). Page fetches are
polite: --delay between requests, the collector's User-Agent, --max-pages cap.
The two sitemap pages (about 4 MB each) are fetched once; --cache-dir keeps them.

    python -m scripts.backfill_fca_sitemap --since 2026-10-23 --until 2026-11-30 \\
        --category policy_and_guidance --dry-run --max-pages 20
    python -m scripts.backfill_fca_sitemap --since 2026-10-22 --category notices_and_decisions --dry-run

--dry-run prints what would be inserted (count per label, first and last dates)
and writes nothing. DB_PATH names the collector database (a temp copy is fine
for a dry run). The hosted state is reached through the collect-and-mirror
workflow's `fca_sitemap_backfill_since` input (wiki: job-collect-and-mirror).
"""
import argparse
import hashlib
import logging
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
import re
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from collector.adapters.base import RawDocument
import httpx

from collector.adapters.http import (
    DEFAULT_USER_AGENT, BlockedFetchError, _raise_if_blocked, fetch_bytes, make_ssrf_check,
)
from collector.adapters.sitemap import SitemapAdapter
from collector.main import _apply_rule_labels, _apply_source_label_defaults, load_regulators
from collector.pipeline import process_raw_documents
from collector.storage import init_db, insert_item

logger = logging.getLogger(__name__)

REGULATOR_ID = "uk-fca"
SITEMAP_ROOT = "https://www.fca.org.uk/sitemap-main.xml"
FEED_LABEL = "policy_and_guidance_feed"   # its rss url patterns define "policy and guidance"
POLICY_LABEL = "policy_and_guidance"
NOTICES_LABEL = "notices_and_decisions"
CATEGORIES = [POLICY_LABEL, NOTICES_LABEL]
# Folders under /publication/ that match the notices_and_decisions search categories
# (decision, libor, final, warning, supervisory, cancellation and requirement notices,
# undertakings, waivers). Read from the sitemap on 2026-12-23. Temporary product
# interventions sit under /publications/ and are collected as policy and guidance.
NOTICE_FOLDERS = [
    "decision-notices", "final-notices", "warning-notices", "supervisory-notices",
    "cancellation-notices", "requirement-notices", "libor-notices", "undertakings",
    "waivers-permissions", "notices-and-decisions",
]
_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


def _normalise(url: str) -> str:
    """Compare URLs on host and path only: case, query, fragment, a trailing slash, a leading
    `www.` and percent-encoding (encoded and decoded forms are equal) do not matter."""
    p = urlsplit(url.strip())
    host = p.netloc.lower().removeprefix("www.")
    return f"{host}{quote(unquote(p.path.rstrip('/')).lower())}"


class PageGone(Exception):
    """The page answered 404 or 410: skipped and listed, not a failure."""


def get_page(url: str, user_agent: str = DEFAULT_USER_AGENT, timeout: int = 30, retries: int = 3) -> str:
    """One publication page. A block signature raises BlockedFetchError, 404/410 raises PageGone,
    anything else is retried `retries` times and then raised."""
    last = None
    for _ in range(retries):
        try:
            with httpx.Client(headers={"User-Agent": user_agent}, timeout=timeout, follow_redirects=True,
                              event_hooks={"request": [make_ssrf_check()]}) as client:
                resp = client.get(url)
                _raise_if_blocked(url, resp)
                if resp.status_code in (404, 410):
                    raise PageGone(url)
                resp.raise_for_status()
                return resp.text
        except (BlockedFetchError, PageGone):
            raise
        except Exception as e:   # network error or a 5xx: retry, then give up
            last = e
    raise RuntimeError(str(last))


def validate_window(since: str, until: str, category: str) -> str | None:
    """None if the inputs are usable, else a one-line reason."""
    try:
        s = date.fromisoformat(since)
    except ValueError:
        return f"since {since!r} is not a YYYY-MM-DD date"
    if until:
        try:
            u = date.fromisoformat(until)
        except ValueError:
            return f"until {until!r} is not a YYYY-MM-DD date"
        if u < s:
            return f"until {until} is before since {since}"
    if category not in [*CATEGORIES, "all"]:
        return f"category {category!r} is not one of {', '.join([*CATEGORIES, 'all'])}"
    return None


# HEURISTIC, not a fact: a notice's only date is the sitemap lastmod, so an old file that was merely
# re-touched looks new. A filename carrying a year 2000-2025 (e.g. academy-pro-limited-2023.pdf) is
# taken as an old file and skipped. A genuinely new notice about an old matter is lost; see the wiki.
_OLD_YEAR = re.compile(r"(?<!\d)(20[01]\d|202[0-5])(?!\d)")


def has_old_year(url: str) -> bool:
    return bool(_OLD_YEAR.search(urlsplit(url).path.rsplit("/", 1)[-1]))


def held_urls(db_path: str, regulator_id: str = REGULATOR_ID) -> set[str]:
    """Every URL held for the regulator under any source label. Read-only, so a
    dry run never creates or touches the database."""
    if not os.path.exists(db_path):
        return set()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {_normalise(u) for (u,) in conn.execute("SELECT url FROM items WHERE regulator_id=?", (regulator_id,)) if u}
    finally:
        conn.close()


def _fetch_sitemap(url: str, cache_dir: Path | None, fetch=fetch_bytes, user_agent=DEFAULT_USER_AGENT) -> bytes:
    cached = cache_dir / (hashlib.sha256(url.encode()).hexdigest()[:16] + ".xml") if cache_dir else None
    if cached and cached.exists():
        return cached.read_bytes()
    content = fetch(url, user_agent, 120, 3)
    if content is None:
        raise RuntimeError(f"could not fetch {url}")
    if cached:
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(content)
    return content


def sitemap_entries(root_url: str, cache_dir: Path | None, fetch=fetch_bytes) -> list[RawDocument]:
    """Every <url> of the sitemap (following a sitemap index one level), as RawDocuments with lastmod."""
    content = _fetch_sitemap(root_url, cache_dir, fetch)
    tree = ElementTree.fromstring(content)
    if tree.tag.endswith("sitemapindex"):
        docs = []
        for loc in tree.iter(f"{_NS}loc"):
            docs += sitemap_entries(loc.text.strip(), cache_dir, fetch)
        return docs
    return SitemapAdapter().parse(content, {"label": "sitemap"}, REGULATOR_ID)


def parse_page(html: str) -> tuple[str | None, datetime | None]:
    """(title, published time) from og:title / article:published_time; None for whatever is missing."""
    soup = BeautifulSoup(html, "html.parser")

    def meta(prop):
        tag = soup.find("meta", attrs={"property": prop})
        return (tag.get("content") or "").strip() if tag else ""

    title = meta("og:title") or None
    published = None
    raw = meta("article:published_time")
    if raw:
        try:
            published = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            published = published.astimezone(timezone.utc)
        except ValueError:
            published = None
    return title, published


def _in_window(when: datetime, since: date, until: date | None) -> bool:
    d = when.astimezone(timezone.utc).date()
    return d >= since and (until is None or d <= until)


@dataclass
class Plan:
    docs: list[RawDocument] = field(default_factory=list)
    skipped_held: int = 0
    candidates: int = 0
    fetched: int = 0
    undated_fallback: int = 0
    out_of_window: int = 0
    capped: bool = False
    no_lastmod: int = 0
    gone: list[str] = field(default_factory=list)
    blocked: bool = False
    aborted: bool = False
    old_year: int = 0
    folders: dict = field(default_factory=dict)   # notices: folder -> [count, first, last]
    errors: list[str] = field(default_factory=list)


def plan_policy(entries, held, feed_cfg, since, until, fetch_page, delay, max_pages) -> Plan:
    rss = feed_cfg.get("rss") or {}
    include = rss.get("url_patterns") or []
    exclude = rss.get("exclude_url_patterns") or []
    plan = Plan()
    seen = set()
    consecutive = 0
    # oldest lastmod first: those are the likeliest to have been published in the window, so a --max-pages cap samples them
    for e in sorted(entries, key=lambda x: x.published_at or datetime.min.replace(tzinfo=timezone.utc)):
        path = urlsplit(e.url).path   # a path prefix, not a substring: /sites/default/files/cy/publications/... is not one
        if include and not any(path.startswith(p) for p in include):
            continue
        if any(path.startswith(p) for p in exclude):
            continue
        if e.published_at is None:
            plan.no_lastmod += 1
            continue
        if e.published_at.astimezone(timezone.utc).date() < since:
            continue   # lastmod is never earlier than publication, so an older lastmod cannot be in the window
        key = _normalise(e.url)
        if key in held or key in seen:
            plan.skipped_held += 1
            continue
        seen.add(key)
        plan.candidates += 1
        if e.url.lower().endswith(".pdf"):   # nothing to read a date from: lastmod, as for notices
            if _in_window(e.published_at, since, until):
                e.date_inferred = True
                plan.docs.append(e)
            else:
                plan.out_of_window += 1
            continue
        if max_pages is not None and plan.fetched >= max_pages:
            plan.capped = True
            continue
        if plan.fetched:
            time.sleep(delay)
        plan.fetched += 1
        try:
            html = fetch_page(e.url)
            consecutive = 0
        except BlockedFetchError as ex:   # a challenge will not clear by itself: stop at once
            plan.blocked = True
            plan.errors.append(f"{e.url}: blocked ({ex})")
            break
        except PageGone:
            plan.gone.append(e.url)
            continue
        except Exception as ex:
            consecutive += 1
            plan.errors.append(f"{e.url}: {ex}")
            if consecutive >= 3:
                plan.aborted = True
                break
            continue
        title, published = parse_page(html or "")
        if published is None:
            published, e.date_inferred = e.published_at, True
            plan.undated_fallback += 1
        else:
            e.date_inferred = False
        if not _in_window(published, since, until):
            plan.out_of_window += 1
            continue
        e.published_at = published
        if title:
            e.title = title
        plan.docs.append(e)
    return plan


def plan_notices(entries, held, since, until) -> Plan:
    plan = Plan()
    seen = set()
    for e in entries:
        folder = next((f for f in NOTICE_FOLDERS if f"/publication/{f}/" in e.url), None)
        if folder is None:
            continue
        if e.published_at is None:
            plan.no_lastmod += 1
            continue
        key = _normalise(e.url)
        if key in held or key in seen:
            plan.skipped_held += 1
            continue
        seen.add(key)
        plan.candidates += 1
        if not _in_window(e.published_at, since, until):
            plan.out_of_window += 1
            continue
        if has_old_year(e.url):   # heuristic, see _OLD_YEAR
            plan.old_year += 1
            continue
        e.date_inferred = True
        plan.docs.append(e)
        f = plan.folders.setdefault(folder, [0, e.published_at, e.published_at])
        f[0] += 1
        f[1], f[2] = min(f[1], e.published_at), max(f[2], e.published_at)
    return plan


def summarise(label: str, plan: Plan) -> str:
    dates = sorted(d.published_at for d in plan.docs)
    span = f"{dates[0].date()} to {dates[-1].date()}" if dates else "none"
    extra = f", {plan.fetched} pages fetched" if label == POLICY_LABEL else ""
    cap = " (capped: not every candidate was fetched)" if plan.capped else ""
    return (f"{label}: {len(plan.docs)} to insert (dates {span}); {plan.candidates} candidates{extra}, "
            f"{plan.skipped_held} already held, {plan.out_of_window} outside the window, "
            f"{plan.undated_fallback} dated by lastmod for want of a published time, {plan.no_lastmod} with no lastmod "
            f"(ignored), {len(plan.gone)} pages gone (404/410, skipped), {plan.old_year} notices skipped for an "
            f"old year in the filename (heuristic), {len(plan.errors)} errors{cap}"
            + "".join(f"\n  {k}: {n} notices, {a.date()} to {z.date()}" for k, (n, a, z) in sorted(plan.folders.items())))


def _load_config():
    from regradar.rules import RulesEngine
    from regradar.taxonomy import load_and_exit_on_error
    repo = Path(__file__).resolve().parent.parent
    cfg_dir = os.getenv("REGULATORS_PATH", str(repo / "config/regulators"))
    regulators = load_regulators(cfg_dir)
    reg = next(r for r in regulators if r["id"] == REGULATOR_ID)
    sources = {s["label"]: s for s in reg["sources"]}
    tax_path = os.getenv("TAXONOMY_PATH", str(repo / "config/taxonomy.yaml"))
    jur_path = os.getenv("JURISDICTIONS_PATH", str(repo / "config/jurisdictions.yaml"))
    taxonomy = load_and_exit_on_error(tax_path, jur_path, regulators=regulators, regulators_path=cfg_dir)
    rules = RulesEngine.load(os.getenv("RULES_PATH", str(repo / "config/rules.yaml")), taxonomy)
    return sources, taxonomy, rules


def run(args, fetch=fetch_bytes, sources=None, taxonomy=None, rules=None, fetch_page=None) -> int:
    problem = validate_window(args.since, args.until or "", args.category)
    if problem:
        print(f"backfill_fca_sitemap: {problem}", file=sys.stderr)
        return 2
    since = date.fromisoformat(args.since)
    until = date.fromisoformat(args.until) if args.until else None
    if sources is None:
        sources, taxonomy, rules = _load_config()
    user_agent = os.getenv("USER_AGENT", DEFAULT_USER_AGENT)
    db_path = os.getenv("DB_PATH", "/app/data/reg_radar.db")
    held = held_urls(db_path)
    entries = sitemap_entries(args.sitemap, Path(args.cache_dir) if args.cache_dir else None, fetch)
    logger.info("Sitemap: %d URLs; %d uk-fca URLs already held", len(entries), len(held))

    if fetch_page is None:
        fetch_page = lambda url: get_page(url, user_agent)

    labels = CATEGORIES if args.category == "all" else [args.category]
    failed = False
    for label in labels:
        if label == POLICY_LABEL:
            plan = plan_policy(entries, held, sources[FEED_LABEL], since, until, fetch_page, args.delay, args.max_pages)
        else:
            plan = plan_notices(entries, held, since, until)
        print(summarise(label, plan) + (" [DRY RUN]" if args.dry_run else ""))
        for err in plan.errors:
            print(f"  error: {err}", file=sys.stderr)
        failed |= bool(plan.errors)
        if plan.blocked or plan.aborted:
            print(f"{label}: stopped early ({'blocked' if plan.blocked else '3 failures in a row'}); nothing inserted", file=sys.stderr)
            continue
        if args.dry_run:
            for d in sorted(plan.docs, key=lambda d: d.published_at)[: args.show]:
                print(f"  {d.published_at.date()} {d.url}")
            continue
        engine = init_db(db_path)
        new = 0
        for item in process_raw_documents(plan.docs, sources[label], REGULATOR_ID, rules_engine=rules):
            if insert_item(engine, item):
                new += 1
                _apply_source_label_defaults(engine, taxonomy, item.id, sources[label].get("labels"))
                _apply_rule_labels(engine, taxonomy, rules, item.id, item.rule_labels)
        print(f"{label}: inserted {new}")
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--since", required=True, help="First date to keep, YYYY-MM-DD (UTC calendar date)")
    p.add_argument("--until", default=None, help="Last date to keep, YYYY-MM-DD, UTC calendar date, inclusive (default: no upper bound)")
    p.add_argument("--category", choices=[*CATEGORIES, "all"], default="all")
    p.add_argument("--dry-run", action="store_true", help="Print what would be inserted; write nothing")
    p.add_argument("--max-pages", type=int, default=None, help="Cap page fetches (testing); unset fetches every candidate")
    p.add_argument("--delay", type=float, default=1.0, help="Seconds between page fetches (default 1.0)")
    p.add_argument("--cache-dir", default=None, help="Keep the sitemap pages here so each is fetched once")
    p.add_argument("--sitemap", default=SITEMAP_ROOT, help=argparse.SUPPRESS)
    p.add_argument("--show", type=int, default=5, help="Dry run: list this many items per label (default 5)")
    return p


def main(argv=None) -> int:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
