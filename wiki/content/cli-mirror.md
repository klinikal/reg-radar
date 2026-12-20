---
title: python -m regradar.mirror
type: cli
sources: [regradar/mirror.py, regradar/mirror.sql, config/mirror.example.yaml]
last-verified: 2026-12-20
---

## Purpose

Copies the database to a Postgres schema and keeps it up to date, so other
services (a hosted database, a dashboard, another MCP server) can read the
same items without touching the live SQLite file. It is a one-way copy; the
collector, MCP server and web UI keep reading SQLite.

## How it works

Items follow the change-stream cursor (`regradar.changes`, ordered by
`COALESCE(updated_at, fetched_at)` then id, the order `get_changes()` uses).
The source holds timestamps in two string formats (naive and `+00:00`), so
the mirror compares them as instants, not strings. Only items after the
cursor in `<schema>.sync_state` are written (upsert by id); items that no
longer exist in the source are deleted from the target.

`regulators`, `item_labels`, live `classifications`, `item_artefacts`
(metadata only), `runs` and `source_errors` are small and are replaced whole,
only when their content hash differs from the hash stored in `sync_state`.
Config-derived data (taxonomy, jurisdictions, activities, one row per
profile, tag and label vocabularies) is written to `<schema>.config` as JSON
with a content hash. A run is one transaction, guarded by an advisory lock.

Table shapes live in `regradar/mirror.sql` (unqualified names, all
`IF NOT EXISTS`); the mirror creates the schema and applies it, and another
project can apply the same file after `SET search_path TO <schema>`.
Timestamps are `timestamptz`, JSON text columns are `json`, 0/1 flags are
`boolean`. A stored timestamp that does not parse stops the run with the
table, column and row id.

Scope: `config/mirror.yaml` (`jurisdictions`, `regulators`,
`exclude_regulators`; see `config/mirror.example.yaml`) or the repeatable flags
`--jurisdiction`, `--regulator`, `--exclude-regulator` (a flag replaces the
file's list of the same kind; `--config` names another file). No scope means
everything that was collected (the user's own data, not extra). An entry means
what it means for collection (`regradar.selection`): a country id is its own regulators plus
its ancestors', `*` is everything, never siblings or descendants (`se` is Sweden and the
EU-wide bodies; `eu` is the EU-wide bodies only). The `/*` form is refused. In scope is the whole regulator: its items and their labels,
classifications and artefact rows. `regulators` is always full, with a
`mirrored` boolean; `runs` and `source_errors` are always full. The applied
scope is stored in `sync_state` (`scope`) and as the `scope` config row. When
it changes, newly enabled regulators' items are copied in full whatever the
cursor says; regulators switched off have their items deleted, which is
refused without `--allow-delete` (the message names the regulators and item
counts). An unknown id stops the run before anything is touched: every bad value is named with
its origin (file and entry, or the flag) and the nearest valid ids. `--dry-run` prints
add/remove counts per regulator and why each is selected. Tag and label
vocabulary config rows still count the whole source, not the scope.
`mirror.sql` adds the `mirrored` column to a target created by an earlier
version (`ALTER TABLE ... ADD COLUMN IF NOT EXISTS`).

Deletion guard: reg-radar never deletes items, so a run is refused (non-zero
exit, nothing written, the transaction rolls back) when the source has 0
items, when more than 25 items and more than 1% of the target's items are
missing from the source, or when `regulators` or `runs` would go from
non-empty to empty. `--allow-delete` overrides. `--dry-run` prints the same
condition and says the live run would refuse.

## Inputs

`--source` (a COPY of the database), `--target-url-env` (the name of the
environment variable holding the Postgres URL), `--schema` (default `radar`),
`--dry-run`, `--full`, `--allow-delete`, and the config paths `--taxonomy-path`,
`--jurisdictions-path`, `--activities-path`, `--profiles-dir` (same defaults
as `reg-radar export`). Needs `pip install "reg-radar[mirror]"`.

## Outputs and side effects

Writes only to the target schema. `sync_state` keeps `items_cursor`,
`hash:<table>`, `last_checked_at` (every run) and `last_synced_at` (runs that
wrote data). `--dry-run` reads the target in a read-only transaction and
prints rows per table that would be written. `--full` ignores the cursor and
the hashes.

## How to run or invoke

```
litestream restore -o /tmp/reg_radar_copy.db /app/data/reg_radar.db
export MIRROR_URL=postgresql://...
python -m regradar.mirror --source /tmp/reg_radar_copy.db --target-url-env MIRROR_URL --dry-run
python -m regradar.mirror --source /tmp/reg_radar_copy.db --target-url-env MIRROR_URL
```

## How to test

```
REGRADAR_TEST_POSTGRES_URL=postgresql://... .venv/bin/python -m pytest tests/test_mirror.py
```

Without the variable the Postgres tests skip with a message.
`REGRADAR_MIRROR_REAL_DB=<copy of a real database>` also runs the
end-to-end test (row counts equal, 200 random items equal field for field).

## Boundaries

Never reads the live database: a source with a non-empty `-wal` file beside it
is refused. Never prints or logs the target URL, including in errors. Never
copies original files, only their metadata. Does not change the collector,
MCP server or web UI.

## Related pages

- [Export / Sync Contract](concept-export-sync-contract.md)
- [reg-radar export](cli-exporter.md)
