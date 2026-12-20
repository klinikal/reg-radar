"""regradar.mirror: SQLite -> Postgres mirror.

Postgres tests need a reachable server: set REGRADAR_TEST_POSTGRES_URL to a
URL for a throwaway database. Each test works in its own schema named
radar_test_<random> and drops it afterwards; nothing else in the database is
touched. Without the variable (or when the server is unreachable) those tests
are skipped with a message.

The end-to-end test on a copy of a real database is skipped unless
REGRADAR_MIRROR_REAL_DB points at that copy (never the live file).
"""
import json
import os
import random
import re
import sqlite3
import uuid
from datetime import datetime, timezone

import pytest

from collector.storage import init_db
from regradar import mirror

PG_ENV = "REGRADAR_TEST_POSTGRES_URL"
REAL_DB_ENV = "REGRADAR_MIRROR_REAL_DB"
URL_ENV = "REGRADAR_MIRROR_TEST_URL"  # the env var the CLI is told to read in these tests


def _pg_url_or_skip() -> str:
    url = os.environ.get(PG_ENV)
    if not url:
        pytest.skip(f"{PG_ENV} is not set: Postgres mirror tests need a reachable Postgres")
    psycopg = pytest.importorskip("psycopg", reason='psycopg is not installed: pip install "reg-radar[mirror]"')
    try:
        psycopg.connect(url, connect_timeout=3).close()
    except Exception:
        pytest.skip(f"{PG_ENV} is set but the server is unreachable")
    return url


@pytest.fixture
def pg(monkeypatch):
    """(url, schema): a fresh, uniquely named schema, dropped afterwards."""
    url = _pg_url_or_skip()
    import psycopg

    schema = f"radar_test_{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv(URL_ENV, url)
    yield url, schema
    with psycopg.connect(url, autocommit=True) as c:
        c.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _query(url, sql, params=None):
    import psycopg

    with psycopg.connect(url) as c:
        return c.execute(sql, params).fetchall()


# --- a small made-up database ------------------------------------------------------

def _make_db(path) -> None:
    init_db(str(path)).dispose()
    c = sqlite3.connect(path)
    c.execute("INSERT INTO regulators (id, name, full_name, jurisdiction, jurisdiction_type, website, "
              "mica_competent_authority, enabled, updated_at) VALUES "
              "('r1', 'R One', 'Regulator One', 'eu', 'supranational', 'https://r1.example', 1, 1, '2026-01-01 00:00:00.000000')")
    items = [
        # id, published_at, fetched_at, updated_at (mixed stored formats on purpose)
        ("a", "2026-02-01 09:00:00.123456", "2026-02-01 10:00:00.000001", "2026-02-01 10:00:00.000001"),
        ("b", "2026-02-02 09:00:00", "2026-02-02 10:00:00.000002", "2026-02-02 10:00:00.000002+00:00"),
        ("c", None, "2026-02-03 10:00:00.000003", None),
    ]
    for item_id, pub, fetched, upd in items:
        c.execute(
            "INSERT INTO items (id, regulator_id, source_label, title, url, published_at, fetched_at, date_inferred, "
            "language, content_snippet, source_type, source_tags, content_tags, labels, raw_content, body_md, extractor, "
            "updated_at) VALUES (?, 'r1', 'feed', ?, ?, ?, ?, ?, 'en', 'snippet', 'rss', '[\"warnings\"]', '[]', ?, "
            "'raw \u00e9\u4e2d', ?, 'markdownify/1.2.3', ?)",
            (item_id, f"Title {item_id}", f"https://r1.example/{item_id}", pub, fetched, 1 if item_id == "c" else 0,
             '{"document_type": ["warning"]}' if item_id == "a" else None,
             None if item_id == "c" else f"body {item_id}", upd),
        )
    c.execute("INSERT INTO item_labels (item_id, axis, value) VALUES ('a', 'document_type', 'warning')")
    c.execute("INSERT INTO item_labels (item_id, axis, value) VALUES ('gone', 'document_type', 'news')")  # orphan, as in real data
    for superseded in (None, "2026-02-02 00:00:00.000000"):
        c.execute("INSERT INTO classifications (item_id, axis, value, by, confidence, taxonomy_version, classifier_id, "
                  "created_at, superseded_at) VALUES ('a', 'document_type', 'warning', 'rule', 0.9, 1, 'r', "
                  "'2026-02-01 11:00:00.000000', ?)", (superseded,))
    c.execute("INSERT INTO item_artefacts (item_id, path, mime, sha256, bytes, fetched_at) VALUES "
              "('a', 'ab/a.pdf', 'application/pdf', 'deadbeef', 123, '2026-02-01 10:00:01.000000+00:00')")
    c.execute("INSERT INTO runs (run_id, started_at, completed_at, status, total_fetched, total_new, total_errors, "
              "error_detail, db_integrity_ok, detail_fetch_failures) VALUES "
              "('run1', '2026-02-01 09:00:00.000000', '2026-02-01 09:05:00.000000', 'success', 3, 3, 0, '[]', 1, NULL)")
    c.execute("INSERT INTO source_errors (regulator_id, source_label, consecutive_failures, last_error, last_attempt_at, "
              "consecutive_empty_runs, consecutive_blocked_runs) VALUES ('r1', 'feed', 2, 'boom', "
              "'2026-02-03 00:00:00.000000+00:00', 0, 0)")
    c.commit()
    c.close()


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "copy.db"
    _make_db(path)
    # journal_mode=WAL is what the live database uses; a restored copy keeps the header flag.
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode=WAL")
    c.commit()
    c.close()
    return path


def _run(source, schema, *extra):
    return mirror.main(["--source", str(source), "--target-url-env", URL_ENV, "--schema", schema, *extra])


def _report(source, schema, *, dry_run=False, full=False):
    args = mirror.build_parser().parse_args(
        ["--source", str(source), "--target-url-env", URL_ENV, "--schema", schema]
        + (["--dry-run"] if dry_run else []) + (["--full"] if full else []))
    return mirror.run(args)[0]


def _counts(url, schema):
    return {t: _query(url, f'SELECT count(*) FROM "{schema}"."{t}"')[0][0]
            for t in ("regulators", "items", "item_labels", "classifications", "item_artefacts", "runs",
                      "source_errors", "config")}


def _xmins(url, schema, table, key):
    return dict(_query(url, f'SELECT {key}, xmin::text FROM "{schema}"."{table}"'))


# --- unit tests (no Postgres) ------------------------------------------------------

def test_parse_ts_naive_aware_and_z_forms_are_the_same_instant():
    want = datetime(2026, 2, 2, 10, 0, 0, 2, tzinfo=timezone.utc)
    assert mirror.parse_ts("2026-02-02 10:00:00.000002") == want
    assert mirror.parse_ts("2026-02-02 10:00:00.000002+00:00") == want
    assert mirror.parse_ts("2026-02-02T10:00:00.000002Z") == want
    assert mirror.parse_ts(None) is None
    with pytest.raises(ValueError):
        mirror.parse_ts("not a date")


def test_sql_file_has_no_schema_qualified_names_and_is_idempotent_by_construction():
    sql = mirror.SQL_FILE.read_text()
    assert "CREATE TABLE IF NOT EXISTS" in sql
    assert not re.search(r"\bradar\.\w", sql)
    for line in sql.splitlines():
        if line.startswith("CREATE TABLE") or line.startswith("CREATE INDEX"):
            assert "IF NOT EXISTS" in line


def test_missing_env_var_and_bad_schema_fail_cleanly(source, monkeypatch, capsys):
    monkeypatch.delenv(URL_ENV, raising=False)
    assert _run(source, "radar") == 1
    assert URL_ENV in capsys.readouterr().err
    monkeypatch.setenv(URL_ENV, "postgresql://u:secretpw@127.0.0.1:1/db")
    assert _run(source, 'bad"schema') == 1
    assert "--schema" in capsys.readouterr().err


def test_live_looking_source_is_refused(source, monkeypatch, capsys):
    monkeypatch.setenv(URL_ENV, "postgresql://u:secretpw@127.0.0.1:1/db")
    (source.parent / "copy.db-wal").write_bytes(b"x" * 32)
    assert _run(source, "radar") == 1
    assert "litestream restore" in capsys.readouterr().err


def test_target_url_is_never_printed_or_logged(source, monkeypatch, capsys, caplog):
    secret = "hunter2-very-secret"
    monkeypatch.setenv(URL_ENV, f"postgresql://someuser:{secret}@127.0.0.1:1/somedb")
    caplog.set_level("DEBUG")
    assert _run(source, "radar") == 1
    out = capsys.readouterr()
    everything = out.out + out.err + caplog.text
    assert secret not in everything and "someuser" not in everything and "somedb" not in everything


# --- Postgres tests -----------------------------------------------------------------

def test_first_run_copies_everything_and_second_run_writes_nothing(pg, source, capsys):
    url, schema = pg
    assert _run(source, schema) == 0
    counts = _counts(url, schema)
    assert counts == {"regulators": 1, "items": 3, "item_labels": 2, "classifications": 1,  # live rows only
                      "item_artefacts": 1, "runs": 1, "source_errors": 1, "config": counts["config"]}
    assert counts["config"] >= 6  # taxonomy, jurisdictions, activities, >=1 profile, two vocabularies
    keys = {r[0] for r in _query(url, f'SELECT key FROM "{schema}".config')}
    assert {"taxonomy", "jurisdictions", "activities", "vocab:tags", "vocab:labels"} <= keys
    assert any(k.startswith("profile:") for k in keys)
    cursor = dict(_query(url, f'SELECT key, value FROM "{schema}".sync_state'))["items_cursor"]
    assert cursor.endswith("|c")  # c is last by effective time (fetched_at, no updated_at)

    before = {t: _xmins(url, schema, t, k) for t, k in
              (("items", "id"), ("regulators", "id"), ("classifications", "id"), ("config", "key"))}
    report = _report(source, schema)
    assert all(r["written"] == 0 and r["deleted"] == 0 for r in report.values()), report
    after = {t: _xmins(url, schema, t, k) for t, k in
             (("items", "id"), ("regulators", "id"), ("classifications", "id"), ("config", "key"))}
    assert before == after  # no row was rewritten


def test_values_match_field_for_field(pg, source):
    url, schema = pg
    assert _run(source, schema) == 0
    _assert_items_equal(url, schema, source, sample=None)
    row = _query(url, f'SELECT published_at, updated_at, date_inferred, labels, raw_content FROM "{schema}".items WHERE id = \'b\'')[0]
    assert row[0] == datetime(2026, 2, 2, 9, 0, tzinfo=timezone.utc)      # stored without microseconds
    assert row[1] == datetime(2026, 2, 2, 10, 0, 0, 2, tzinfo=timezone.utc)  # stored with +00:00
    assert row[2] is False and row[3] is None and row[4] == "raw \u00e9\u4e2d"


def test_updated_item_is_recopied_and_only_that_one(pg, source):
    url, schema = pg
    assert _run(source, schema) == 0
    before = _xmins(url, schema, "items", "id")
    c = sqlite3.connect(source)
    c.execute("UPDATE items SET body_md = 'changed', updated_at = '2026-03-01 00:00:00.000000' WHERE id = 'a'")
    c.execute("INSERT INTO item_labels (item_id, axis, value) VALUES ('a', 'instrument', 'mica')")
    c.commit()
    c.close()
    report = _report(source, schema)
    assert report["items"]["written"] == 1 and report["item_labels"]["written"] == 3
    assert report["regulators"]["written"] == 0
    assert _query(url, f'SELECT body_md FROM "{schema}".items WHERE id = \'a\'')[0][0] == "changed"
    after = _xmins(url, schema, "items", "id")
    assert after["a"] != before["a"] and after["b"] == before["b"] and after["c"] == before["c"]
    assert _counts(url, schema)["item_labels"] == 3


def test_deleted_source_item_is_removed(pg, source):
    url, schema = pg
    assert _run(source, schema) == 0
    c = sqlite3.connect(source)
    c.execute("DELETE FROM items WHERE id = 'b'")
    c.commit()
    c.close()
    assert _report(source, schema)["items"]["deleted"] == 1
    assert {r[0] for r in _query(url, f'SELECT id FROM "{schema}".items')} == {"a", "c"}


def test_dry_run_writes_nothing_on_a_fresh_target(pg, source, capsys):
    url, schema = pg
    report = _report(source, schema, dry_run=True)
    assert report["items"] == {"source": 3, "written": 3, "deleted": 0}
    assert _query(url, "SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s", (schema,))[0][0] == 0
    assert _run(source, schema, "--dry-run") == 0
    assert "would write" in capsys.readouterr().out
    assert _query(url, "SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s", (schema,))[0][0] == 0


def test_dry_run_writes_nothing_on_a_populated_target(pg, source):
    url, schema = pg
    assert _run(source, schema) == 0
    c = sqlite3.connect(source)
    c.execute("UPDATE items SET body_md = 'changed', updated_at = '2026-03-01 00:00:00.000000' WHERE id = 'a'")
    c.commit()
    c.close()
    before = _xmins(url, schema, "items", "id")
    state_before = _query(url, f'SELECT key, value FROM "{schema}".sync_state ORDER BY key')
    report = _report(source, schema, dry_run=True)
    assert report["items"]["written"] == 1
    assert _xmins(url, schema, "items", "id") == before
    assert _query(url, f'SELECT key, value FROM "{schema}".sync_state ORDER BY key') == state_before
    assert _query(url, f'SELECT body_md FROM "{schema}".items WHERE id = \'a\'')[0][0] == "body a"


def test_full_ignores_the_cursor(pg, source):
    url, schema = pg
    assert _run(source, schema) == 0
    report = _report(source, schema, full=True)
    assert report["items"]["written"] == 3 and report["regulators"]["written"] == 1


def test_sql_file_applies_twice_without_error(pg):
    url, schema = pg
    import psycopg

    sql = mirror.SQL_FILE.read_text()
    with psycopg.connect(url, autocommit=True) as c:
        c.execute(f'CREATE SCHEMA "{schema}"')
        c.execute(f'SET search_path TO "{schema}"')
        c.execute(sql)
        c.execute(sql)


def _bulk_items(source, n):
    c = sqlite3.connect(source)
    for i in range(n):
        c.execute("INSERT INTO items (id, regulator_id, title, fetched_at, updated_at, source_tags, content_tags) "
                  "VALUES (?, 'r1', 't', '2026-02-04 00:00:00.000000', '2026-02-04 00:00:00.000000', '[]', '[]')",
                  (f"bulk{i:03d}",))
    c.commit()
    c.close()


def test_small_removal_goes_through_without_the_flag(pg, source):
    url, schema = pg
    _bulk_items(source, 197)  # 200 items
    assert _run(source, schema) == 0
    c = sqlite3.connect(source)
    c.execute("DELETE FROM items WHERE id = 'bulk000'")
    c.commit()
    c.close()
    assert _run(source, schema) == 0
    assert _counts(url, schema)["items"] == 199


def test_large_deletion_is_refused_and_writes_nothing(pg, source, capsys):
    url, schema = pg
    _bulk_items(source, 97)  # 100 items
    assert _run(source, schema) == 0
    cursor = dict(_query(url, f'SELECT key, value FROM "{schema}".sync_state'))
    c = sqlite3.connect(source)
    c.execute("DELETE FROM items WHERE id LIKE 'bulk0%' AND id < 'bulk070'")  # 70 gone, 70 > 25 and > 1%
    c.execute("UPDATE items SET body_md = 'changed', updated_at = '2026-03-01 00:00:00.000000' WHERE id = 'a'")
    c.commit()
    c.close()
    capsys.readouterr()
    assert _run(source, schema) == 1
    err = capsys.readouterr().err
    assert "refusing to delete" in err and "70 of the target's 100 items" in err and "--allow-delete" in err
    assert _counts(url, schema)["items"] == 100
    assert _query(url, f'SELECT body_md FROM "{schema}".items WHERE id = \'a\'')[0][0] == "body a"
    assert dict(_query(url, f'SELECT key, value FROM "{schema}".sync_state')) == cursor
    # dry run reports the condition without failing
    assert _run(source, schema, "--dry-run") == 0
    assert "would refuse to delete" in capsys.readouterr().out
    # the flag allows it
    assert _run(source, schema, "--allow-delete") == 0
    assert _counts(url, schema)["items"] == 30


def test_empty_source_and_emptied_small_table_are_refused(pg, source, capsys):
    url, schema = pg
    assert _run(source, schema) == 0
    c = sqlite3.connect(source)
    c.execute("DELETE FROM runs")
    c.commit()
    c.close()
    assert _run(source, schema) == 1
    assert "runs would go from 1 rows to 0" in capsys.readouterr().err
    assert _counts(url, schema)["runs"] == 1
    assert _run(source, schema, "--allow-delete") == 0
    assert _counts(url, schema)["runs"] == 0
    c = sqlite3.connect(source)
    c.execute("DELETE FROM items")
    c.commit()
    c.close()
    assert _run(source, schema) == 1
    assert "the source has 0 items" in capsys.readouterr().err
    assert _counts(url, schema)["items"] == 3


# --- field-for-field comparison, shared by the small and the real-database tests ------

_ITEM_FIELDS = [c for c, _ in mirror._ITEM_COLS]


def _expected(kind, value):
    # Deliberately independent of mirror._convert: plain stdlib parsing.
    if value is None:
        return None
    if kind == "ts":
        dt = datetime.fromisoformat(value.replace("T", " "))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    if kind == "b":
        return bool(value)
    if kind == "j":
        return json.loads(value)
    return value


def _assert_items_equal(url, schema, source, sample):
    """All items (sample=None) or a random sample of `sample` ids must match
    field for field: text, booleans, JSON columns (parsed) and timestamps (as instants)."""
    import psycopg

    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    ids = [r[0] for r in src.execute("SELECT id FROM items")]
    if sample is not None:
        ids = random.Random(20260101).sample(ids, min(sample, len(ids)))
    cols = ", ".join(f'"{c}"' for c in _ITEM_FIELDS)
    kinds = dict(mirror._ITEM_COLS)
    with psycopg.connect(url) as pgc:
        for item_id in ids:
            s = src.execute(f"SELECT {cols} FROM items WHERE id = ?", (item_id,)).fetchone()
            p = pgc.execute(f'SELECT {cols} FROM "{schema}".items WHERE id = %s', (item_id,)).fetchone()
            assert p is not None, f"item {item_id} missing in the mirror"
            for name, sv, pv in zip(_ITEM_FIELDS, s, p):
                assert _expected(kinds[name], sv) == pv, f"item {item_id} field {name} differs"
    src.close()


@pytest.mark.skipif(not os.environ.get(REAL_DB_ENV), reason=f"{REAL_DB_ENV} is not set: no copy of a real database to mirror")
def test_end_to_end_on_a_copy_of_a_real_database(pg):
    url, schema = pg
    real = os.environ[REAL_DB_ENV]
    assert mirror.main(["--source", real, "--target-url-env", URL_ENV, "--schema", schema]) == 0
    src = sqlite3.connect(f"file:{real}?mode=ro", uri=True)
    want = {
        "regulators": "SELECT count(*) FROM regulators", "items": "SELECT count(*) FROM items",
        "item_labels": "SELECT count(*) FROM item_labels",
        "classifications": "SELECT count(*) FROM classifications WHERE superseded_at IS NULL",
        "item_artefacts": "SELECT count(*) FROM item_artefacts", "runs": "SELECT count(*) FROM runs",
        "source_errors": "SELECT count(*) FROM source_errors",
    }
    counts = _counts(url, schema)
    for table, sql in want.items():
        assert counts[table] == src.execute(sql).fetchone()[0], table
    src.close()
    _assert_items_equal(url, schema, real, sample=200)
    assert all(r["written"] == 0 for r in _report(real, schema).values())
