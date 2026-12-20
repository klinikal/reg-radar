-- Target table shapes for `python -m regradar.mirror` (see README, "Mirror to
-- Postgres"). The single source of truth: the mirror applies this file when
-- tables are missing, and another project can apply the same file as a
-- migration.
--
-- Schema-agnostic on purpose: every name is unqualified. Create the schema,
-- point the search path at it, then run this file, for example
--   CREATE SCHEMA IF NOT EXISTS radar;
--   SET search_path TO radar;
-- Every statement is idempotent (IF NOT EXISTS), including the ALTER that adds
-- columns introduced after the first release.
--
-- Types: stored SQLite timestamps become timestamptz (naive values are UTC,
-- as the collector writes them); the JSON text columns become json; SQLite
-- 0/1 flags become boolean. No foreign keys: the source does not enforce
-- them (it holds item_labels rows whose item is gone), and the mirror copies
-- what is there.

CREATE TABLE IF NOT EXISTS regulators (
    id                       text PRIMARY KEY,
    name                     text NOT NULL,
    full_name                text,
    jurisdiction             text,
    jurisdiction_type        text,
    website                  text,
    mica_competent_authority boolean,
    enabled                  boolean,
    updated_at               timestamptz,
    mirrored                 boolean   -- false = regulator known but its items are not mirrored (out of scope)
);
-- Upgrade a target created before `mirrored` existed.
ALTER TABLE regulators ADD COLUMN IF NOT EXISTS mirrored boolean;

CREATE TABLE IF NOT EXISTS items (
    id              text PRIMARY KEY,
    regulator_id    text NOT NULL,
    source_label    text,
    title           text,
    url             text,
    published_at    timestamptz,
    fetched_at      timestamptz,
    date_inferred   boolean,
    language        text,
    content_snippet text,
    source_type     text,
    source_tags     json,
    content_tags    json,
    labels          json,
    raw_content     text,
    body_md         text,
    extractor       text,
    updated_at      timestamptz
);
CREATE INDEX IF NOT EXISTS items_regulator_id_idx ON items (regulator_id);
CREATE INDEX IF NOT EXISTS items_published_at_idx ON items (published_at);
-- The change stream orders by COALESCE(updated_at, fetched_at), then id.
CREATE INDEX IF NOT EXISTS items_changed_idx ON items ((COALESCE(updated_at, fetched_at)), id);

CREATE TABLE IF NOT EXISTS item_labels (
    item_id text NOT NULL,
    axis    text NOT NULL,
    value   text NOT NULL,
    PRIMARY KEY (item_id, axis, value)
);
CREATE INDEX IF NOT EXISTS item_labels_axis_value_idx ON item_labels (axis, value);

-- Live rows only (superseded_at IS NULL in the source).
CREATE TABLE IF NOT EXISTS classifications (
    id               integer PRIMARY KEY,
    item_id          text NOT NULL,
    axis             text NOT NULL,
    value            text NOT NULL,
    by               text NOT NULL,
    confidence       double precision NOT NULL,
    taxonomy_version integer NOT NULL,
    classifier_id    text,
    created_at       timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS classifications_item_axis_idx ON classifications (item_id, axis);

-- Metadata only; the original files are not copied.
CREATE TABLE IF NOT EXISTS item_artefacts (
    item_id    text PRIMARY KEY,
    path       text NOT NULL,
    mime       text NOT NULL,
    sha256     text NOT NULL,
    bytes      integer NOT NULL,
    fetched_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id                text PRIMARY KEY,
    started_at            timestamptz,
    completed_at          timestamptz,
    status                text,
    total_fetched         integer,
    total_new             integer,
    total_errors          integer,
    error_detail          json,
    db_integrity_ok       boolean,
    detail_fetch_failures json
);

CREATE TABLE IF NOT EXISTS source_errors (
    id                       integer PRIMARY KEY,
    regulator_id             text NOT NULL,
    source_label             text NOT NULL,
    consecutive_failures     integer,
    last_error               text,
    last_attempt_at          timestamptz,
    consecutive_empty_runs   integer,
    consecutive_blocked_runs integer,
    last_blocked_reason      text,
    last_blocked_at          timestamptz
);

-- Config-derived data the read tools need (taxonomy, jurisdictions,
-- activities, one row per profile, tag and label vocabularies). content_hash
-- is the sha256 of the canonical JSON of value.
CREATE TABLE IF NOT EXISTS config (
    key          text PRIMARY KEY,
    value        json NOT NULL,
    content_hash text NOT NULL,
    updated_at   timestamptz NOT NULL
);

-- Mirror bookkeeping: items_cursor (the change-stream cursor),
-- hash:<table> (content hash of each replaced-whole table),
-- last_checked_at (every run) and last_synced_at (runs that wrote data).
CREATE TABLE IF NOT EXISTS sync_state (
    key        text PRIMARY KEY,
    value      text NOT NULL,
    updated_at timestamptz NOT NULL
);
