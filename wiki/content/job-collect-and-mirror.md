---
title: Collect and Mirror
type: job
sources: [scripts/collect_and_mirror.py, .github/workflows/collect-and-mirror.yml]
last-verified: 2026-12-20
---

## Purpose

One collection pass on a GitHub-hosted runner, mirrored to Postgres, with the collector's SQLite state kept in an object store between runs, so a hosted always-current copy needs no machine that is always on. Off until configured.

## How it works

`.github/workflows/collect-and-mirror.yml` runs daily (04:17 UTC, clear of `source-health-nightly` at 03:00) and on `workflow_dispatch` (inputs `dry_run`, `allow_empty_state`). Permissions are `contents: read` only; `concurrency: collect-and-mirror` (no cancel) stops two runs overlapping. A first step, `python -m scripts.collect_and_mirror --gate` (standard library only), skips everything else with a notice and exit 0 unless the variable `COLLECT_SCHEDULE_ENABLED` is `true` and all three secrets are set, so a fork never starts collecting. The logic is in `scripts/collect_and_mirror.py`; the workflow only installs dependencies (hashed lockfile, Playwright Chromium, FlareSolverr service as in the nightly job) and calls it.

Each run:

1. Checks `COLLECT_JURISDICTIONS` with `regradar.selection` (a misspelt country fails first, with suggestions, before any download) and writes the collector's `modules.yaml` from it.
2. Downloads the state (`STATE_URL`, a gzip of the SQLite file). A missing object is allowed only with `--allow-empty-state`; an object that is not valid gzip or fails `PRAGMA integrity_check` stops the run.
3. Runs the collector's own `--once` path (`collector.main.main()` with `--once`; no second implementation of a pass). Originals go to the runner's disk and are discarded; their metadata rows stay. A blocked source is reported, not failed; the summary flags sources blocked for more than 3 consecutive runs.
4. Takes a consistent snapshot (`wal_checkpoint(TRUNCATE)`, SQLite backup API into a single file, the full-text index `items_fts` emptied and the file vacuumed, `integrity_check` again). The index duplicates the text of `items`, the collector never reads it, and the mirror reads `items` and the other tables, not the index; to search a restored copy locally, rebuild it with `python -m scripts.rebuild_fts_index`. On a stand-in of the real size (24,193 items of regulator text) this cut the gzipped state by about 30%. If the gzipped state is larger than `STATE_MAX_BYTES` (default 49,000,000, just under Supabase's 50 MB free-plan file limit) the run stops with exit 4 and a message with the size, the limit and the options (narrow `COLLECT_JURISDICTIONS`, raise the store's limit and `STATE_MAX_BYTES`, or use another store), before the mirror and without touching the stored state.
5. Mirrors the snapshot with `regradar.mirror` (same scope as `COLLECT_JURISDICTIONS`): `--dry-run` first, counts into the job summary, then live. The deletion guard stays on and the script never passes `--allow-delete`.
6. Uploads the state, only if all of the above finished and no newer state appeared.

**State protection.** *Integrity:* checked on download and on the snapshot. *Newer-state rule:* the ETag of the download is compared with the stored object's (HEAD) before the live mirror and again before upload; a store that gives no ETag is compared by Last-Modified; one that gives neither is compared by re-downloading and comparing a SHA-256 of the content. A difference stops the run with exit 3 and the stored state is untouched. The check is read-then-write, so a write landing in the few milliseconds between check and upload is only prevented by the workflow's `concurrency` group; no conditional write header is sent because Supabase Storage does not document one. *Atomicity:* a single upsert of an object is replaced as a whole by Supabase and S3-compatible stores, so no temporary object name is used; the upload size is checked with HEAD afterwards. Before overwriting, the previous bytes are kept as `<name>-YYYYMMDD<ext>`; copies older than `STATE_KEEP_DAYS` (default 14) are deleted by name (a window of 8 days beyond the limit; no listing call is needed). A failed run uploads nothing, so yesterday's state stays.

## Inputs

Secrets: `MIRROR_DATABASE_URL` (a full Postgres URL, read from the variable and never rebuilt from parts, so special characters in the password work; it must be reachable over **IPv4**: GitHub-hosted runners have no IPv6, and a Supabase direct database host can be IPv6-only, so use its session pooler), `STATE_URL` (the URL of the state object), `STATE_TOKEN` (bearer token). Variables: `COLLECT_SCHEDULE_ENABLED` (`true`), `COLLECT_JURISDICTIONS` (country ids, e.g. `gb se`, or `*`), optional `STATE_KEEP_DAYS` and `STATE_MAX_BYTES`.

State transport is plain HTTP with `Authorization: Bearer <STATE_TOKEN>`: GET to read, HEAD for validators and size, DELETE for pruning, and a write with `x-upsert: true`. For Supabase Storage the URL is `https://<project-ref>.supabase.co/storage/v1/object/<bucket>/reg_radar.db.gz` with a private bucket and a service key as the token: its documented replace is `POST` to that path with `x-upsert: true` (a create over an existing path without the header fails with HTTP 400, `The resource already exists`), reads of private objects use `/object/authenticated/<bucket>/<path>` (the script inserts that segment itself), and a standard upload is limited by the project's file size limit (50 MB on the free plan), which is why the state is gzipped: SQLite regulator text compressed about 4.7 to 1 on a stand-in, so the real 87 MB database should store at roughly 13 MB without the search index (check the real size after the first run). Any other server that accepts GET and PUT with a bearer token works (`PUT` is used unless the URL contains `/storage/v1/object/`; `STATE_WRITE_METHOD` overrides). An S3-compatible store needs a gateway or presigned URLs for the same GET/PUT contract; it is not built in.

## Outputs and side effects

The state object (and dated copies), the mirror schema, and a job summary: run status and counts, new items per regulator, sources failing or blocked, mirror counts, state size. No item text and no secret is logged; HTTP errors carry only the status code.

## How to run or invoke

On any machine, one command (the same one the workflow runs), for example weekly from cron or a timer as the fallback for sources that stay blocked on hosted runners, against the same state and mirror:

```
export STATE_URL=... STATE_TOKEN=... MIRROR_DATABASE_URL=...
python -m scripts.collect_and_mirror --jurisdictions "gb se" --dry-run   # no external write
python -m scripts.collect_and_mirror --jurisdictions "gb se"
```

The first ever run needs `--allow-empty-state`.

**One-off FCA gap fill (#243).** The FCA publications search is behind a Cloudflare challenge, so `scripts/backfill_fca_publications.py` cannot read it; `scripts/backfill_fca_sitemap.py` reaches the same documents through the FCA sitemap (policy and guidance: each page read for its real published time and title; notices and decisions: the PDFs under `/publication/` folders, dated by their sitemap lastmod and stored with `date_inferred`). A URL already held for `uk-fca` under any label is skipped. To run it against the hosted state, start the workflow by hand with `fca_sitemap_backfill_since` (e.g. `2026-10-22`), optionally `fca_sitemap_backfill_until` and `fca_sitemap_backfill_category`: it runs after the collection pass and before the snapshot, shares the run's dry-run, integrity and newer-state rules, and a failure uploads nothing. Run once with `dry_run` first and read the per-label counts in the log; the scheduled run never sets these inputs. The same on a machine: `python -m scripts.collect_and_mirror --jurisdictions gb --fca-sitemap-since 2026-10-22 [--dry-run]`, or the script alone against a copy of the database (`DB_PATH=... python -m scripts.backfill_fca_sitemap --since 2026-10-22 --dry-run`). It needs `gb` (or `uk-fca`) in the selection; without it the run refuses before any download. The since and until inputs are checked first (YYYY-MM-DD, until not before since, category one of the three); a bad value exits at once with a one-line message and nothing is downloaded. Dates are UTC calendar dates, both ends inclusive. A block (challenge or 403) on a page stops the loop and fails the run; a 404 or 410 page is skipped and counted in the summary; three failures in a row (after the fetcher's retries) also fail it. A failed run uploads nothing and is simply rerun. Sitemap entries with no lastmod are counted in the summary and ignored. **Heuristic:** a notice's only date is its sitemap lastmod, so an old file that was merely re-touched looks new; a notice whose filename carries a year from 2000 to 2025 is therefore skipped (and counted), which also loses a genuinely new notice about an old matter. The dry run prints, per notice folder, the count and first and last dates. Do not run the hosted schedule and a machine at the same time: whichever is second sees newer state and stops with exit 3.

## How to test

`REGRADAR_TEST_POSTGRES_URL=postgresql://... .venv/bin/python -m pytest tests/test_collect_and_mirror.py` (state logic against a local HTTP stub; the whole-run tests need Postgres and skip with a message without it).

## Boundaries

Never writes the repository or files issues. Never prints the token or any URL. Never passes `--allow-delete`. Never uploads state from a run that did not complete, failed the mirror, or found newer state. Never mirrors from the live WAL file (it mirrors the snapshot).

## Related pages

- [Mirror](cli-mirror.md)
- [Source Health Nightly](job-source-health-nightly.md)
