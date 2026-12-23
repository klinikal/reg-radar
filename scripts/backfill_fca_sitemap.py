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
from urllib.parse import urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from collector.adapters.base import RawDocument
from collector.adapters.http import DEFAULT_USER_AGENT, fetch_bytes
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
    """Compare URLs on host and path only: case, query, fragment and a trailing slash do not matter."""
    p = urlsplit(url.strip())
    return f"{p.netloc.lower()}{p.path.rstrip('/')}".lower()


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
    errors: list[str] = field(default_factory=list)


def plan_policy(entries, held, feed_cfg, since, until, fetch_page, delay, max_pages) -> Plan:
    rss = feed_cfg.get("rss") or {}
    include = rss.get("url_patterns") or []
    exclude = rss.get("exclude_url_patterns") or []
    plan = Plan()
    seen = set()
    # oldest lastmod first: those are the likeliest to have been published in the window, so a --max-pages cap samples them
    for e in sorted((x for x in entries if x.published_at), key=lambda x: x.published_at):
        path = urlsplit(e.url).path   # a path prefix, not a substring: /sites/default/files/cy/publications/... is not one
        if include and not any(path.startswith(p) for p in include):
            continue
        if any(path.startswith(p) for p in exclude):
            continue
        if e.published_at is None or e.published_at.astimezone(timezone.utc).date() < since:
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
        except Exception as ex:   # one bad page must not lose the rest
            plan.errors.append(f"{e.url}: {ex}")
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
        if not any(f"/publication/{f}/" in e.url for f in NOTICE_FOLDERS) or e.published_at is None:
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
        e.date_inferred = True
        plan.docs.append(e)
    return plan


def summarise(label: str, plan: Plan) -> str:
    dates = sorted(d.published_at for d in plan.docs)
    span = f"{dates[0].date()} to {dates[-1].date()}" if dates else "none"
    extra = f", {plan.fetched} pages fetched" if label == POLICY_LABEL else ""
    cap = " (capped: not every candidate was fetched)" if plan.capped else ""
    return (f"{label}: {len(plan.docs)} to insert (dates {span}); {plan.candidates} candidates{extra}, "
            f"{plan.skipped_held} already held, {plan.out_of_window} outside the window, "
            f"{plan.undated_fallback} dated by lastmod for want of a published time, {len(plan.errors)} errors{cap}")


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


def run(args, fetch=fetch_bytes, sources=None, taxonomy=None, rules=None) -> int:
    since = date.fromisoformat(args.since)
    until = date.fromisoformat(args.until) if args.until else None
    if until and until < since:
        print("--until is before --since", file=sys.stderr)
        return 2
    if sources is None:
        sources, taxonomy, rules = _load_config()
    user_agent = os.getenv("USER_AGENT", DEFAULT_USER_AGENT)
    db_path = os.getenv("DB_PATH", "/app/data/reg_radar.db")
    held = held_urls(db_path)
    entries = sitemap_entries(args.sitemap, Path(args.cache_dir) if args.cache_dir else None, fetch)
    logger.info("Sitemap: %d URLs; %d uk-fca URLs already held", len(entries), len(held))

    def fetch_page(url):
        data = fetch(url, user_agent, 30, 3)
        if data is None:
            raise RuntimeError("fetch failed")
        return data.decode("utf-8", errors="replace")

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
    p.add_argument("--from-sitemap", action="store_true", help="Accepted for clarity; this script only reads the sitemap")
    p.add_argument("--since", required=True, help="First date to keep, YYYY-MM-DD")
    p.add_argument("--until", default=None, help="Last date to keep, YYYY-MM-DD (default: no upper bound)")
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
