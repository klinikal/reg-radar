"""`python -m regradar.mirror --source <sqlite path> --target-url-env <ENV NAME>
[--schema radar] [--dry-run] [--full]`: copy the database to a Postgres schema
and keep it up to date, so other services can read the same items without
touching the live SQLite file.

Run it against a COPY of the database, never the live file (the collector
writes it in WAL mode; reading it from another process or across a bind mount
can corrupt it). The documented way to get a copy is
`litestream restore -o <tmp file> <db path>`; this module refuses a source
that has a non-empty `-wal` file beside it, which is what a live database
looks like.

How it works:
- Items follow the change-stream cursor (regradar.changes, the same
  `<updated_at>|<id>` order mcpserver.queries.get_changes uses:
  COALESCE(updated_at, fetched_at), then id). Only items after the cursor
  stored in `<schema>.sync_state` are written. Timestamps are compared as
  instants, not as strings, because the source holds both the naive
  ("2026-01-01 10:00:00.000000") and the "+00:00" format.
- The other tables are small and are replaced whole, in the same transaction,
  only when their content hash differs from the one stored in sync_state.
- Config-derived data (taxonomy, jurisdictions, activities, each profile, tag
  and label vocabularies) goes to `<schema>.config` as JSON with a content
  hash.
- A run is one transaction: it either applies fully or not at all.
- Table shapes live in mirror.sql beside this file; it is applied if tables
  are missing, and another project can apply the same file.
- The target URL is read from the named environment variable and is never
  printed or logged, including in errors.

Needs the optional Postgres driver: `pip install "reg-radar[mirror]"`.
"""
import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from regradar.selection import SelectionError, select, validate
from regradar.changes import CursorError, decode_cursor, encode_cursor

logger = logging.getLogger(__name__)

SQL_FILE = Path(__file__).with_name("mirror.sql")
CURSOR_KEY = "items_cursor"
_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_BATCH = 500


class MirrorError(Exception):
    """A failure whose message is safe to print (never carries the target URL)."""


# --- column specs ----------------------------------------------------------
# kind: t text, i integer, f float, b boolean (SQLite 0/1), ts timestamptz, j json text

_ITEM_COLS = [
    ("id", "t"), ("regulator_id", "t"), ("source_label", "t"), ("title", "t"), ("url", "t"),
    ("published_at", "ts"), ("fetched_at", "ts"), ("date_inferred", "b"), ("language", "t"),
    ("content_snippet", "t"), ("source_type", "t"), ("source_tags", "j"), ("content_tags", "j"),
    ("labels", "j"), ("raw_content", "t"), ("body_md", "t"), ("extractor", "t"), ("updated_at", "ts"),
]

# table -> (columns, primary key, extra WHERE). Replaced whole when changed.
_SMALL_TABLES = {
    "regulators": ([
        ("id", "t"), ("name", "t"), ("full_name", "t"), ("jurisdiction", "t"), ("jurisdiction_type", "t"),
        ("website", "t"), ("mica_competent_authority", "b"), ("enabled", "b"), ("updated_at", "ts"),
        ("mirrored", "b"),
    ], "id", None),
    "item_labels": ([("item_id", "t"), ("axis", "t"), ("value", "t")], "item_id, axis, value", None),
    "classifications": ([
        ("id", "i"), ("item_id", "t"), ("axis", "t"), ("value", "t"), ("by", "t"), ("confidence", "f"),
        ("taxonomy_version", "i"), ("classifier_id", "t"), ("created_at", "ts"),
    ], "id", "superseded_at IS NULL"),
    "item_artefacts": ([
        ("item_id", "t"), ("path", "t"), ("mime", "t"), ("sha256", "t"), ("bytes", "i"), ("fetched_at", "ts"),
    ], "item_id", None),
    "runs": ([
        ("run_id", "t"), ("started_at", "ts"), ("completed_at", "ts"), ("status", "t"), ("total_fetched", "i"),
        ("total_new", "i"), ("total_errors", "i"), ("error_detail", "j"), ("db_integrity_ok", "b"),
        ("detail_fetch_failures", "j"),
    ], "run_id", None),
    "source_errors": ([
        ("id", "i"), ("regulator_id", "t"), ("source_label", "t"), ("consecutive_failures", "i"),
        ("last_error", "t"), ("last_attempt_at", "ts"), ("consecutive_empty_runs", "i"),
        ("consecutive_blocked_runs", "i"), ("last_blocked_reason", "t"), ("last_blocked_at", "ts"),
    ], "id", None),
}


# --- value conversion -------------------------------------------------------

def parse_ts(value) -> datetime | None:
    """A stored SQLite timestamp as an aware UTC datetime. Naive values are
    UTC (the collector's convention, see collector.storage.db_now); a
    "+00:00" suffix and a "T"/"Z" form are accepted. Raises ValueError."""
    if value is None:
        return None
    raw = str(value).strip().replace("T", " ")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _convert(value, kind: str):
    if value is None:
        return None
    if kind == "ts":
        return parse_ts(value)
    if kind == "b":
        return bool(value)
    if kind == "i":
        return int(value)
    if kind == "f":
        return float(value)
    if kind == "j":
        json.loads(value)  # validate; the text itself is stored unchanged
        return value
    return value


def _convert_row(table: str, cols: list, row) -> tuple:
    out = []
    for (name, kind), value in zip(cols, row):
        try:
            out.append(_convert(value, kind))
        except (ValueError, TypeError):
            raise MirrorError(f"{table}.{name}: a stored value does not convert to {kind} (first column of the row: {row[0]!r})") from None
    return tuple(out)


def _canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=lambda o: o.isoformat())


def _hash(obj) -> str:
    return hashlib.sha256(_canonical(obj).encode("utf-8")).hexdigest()


# --- source (SQLite, read only) -------------------------------------------------

def open_source(path: str) -> sqlite3.Connection:
    p = Path(path)
    if not p.is_file():
        raise MirrorError(f"source database not found: {path}")
    wal = Path(str(p) + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise MirrorError(
            f"{path} has a non-empty -wal file, so it looks like a live database. Mirror a copy instead, "
            "for example: litestream restore -o /tmp/reg_radar_copy.db <db path>"
        )
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        conn.execute("SELECT 1 FROM items LIMIT 1")
    except sqlite3.Error as e:
        raise MirrorError(f"cannot read source database as reg-radar: {type(e).__name__}") from None
    return conn


def load_scope_file(path: str, required: bool) -> dict:
    """config/mirror.yaml: jurisdictions, regulators, exclude_regulators (all
    optional lists of strings)."""
    import yaml

    p = Path(path)
    if not p.is_file():
        if required:
            raise MirrorError(f"mirror config not found: {path}")
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        raise MirrorError(f"{path}: not valid YAML") from None
    if not isinstance(data, dict):
        raise MirrorError(f"{path}: must be a mapping")
    for key in ("jurisdictions", "regulators", "exclude_regulators"):
        v = data.get(key)
        if v is not None and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
            raise MirrorError(f"{path}: {key} must be a list of strings")
    return data


def resolve_scope(src: sqlite3.Connection, file_data: dict, taxonomy, jurisdictions=None, regulators=None,
                  exclude=None, config_path: str = "config/mirror.yaml") -> dict:
    """Which regulators are mirrored, decided by regradar.selection (the same
    meaning as collection: a jurisdiction id is its own regulators plus its
    ancestors', `*` is everything). Flags (when given) replace the file's
    list of the same kind. No jurisdictions = all. Any unknown id stops the
    run before anything is touched."""
    rows = src.execute("SELECT id, jurisdiction FROM regulators").fetchall()
    regs = [{"id": r[0], "jurisdiction": r[1]} for r in rows]

    def pick(flag_values, key, flag):
        if flag_values:
            return [(v, f"the {flag} flag") for v in flag_values]
        return [(v, f"{config_path}, {key} entry {i}") for i, v in enumerate(file_data.get(key) or [], 1)]

    juris = pick(jurisdictions, "jurisdictions", "--jurisdiction")
    extra = pick(regulators, "regulators", "--regulator")
    excl = pick(exclude, "exclude_regulators", "--exclude-regulator")
    include = (juris + extra) if juris else [("*", "no jurisdictions set: everything")]
    try:
        validate(juris + extra, regs, taxonomy)  # an ignored list is still checked
        chosen = select(regs, taxonomy, include, excl)
    except SelectionError as e:
        raise MirrorError(str(e)) from None
    all_ids = {r["id"] for r in regs}
    return {"in_scope": set(chosen), "all": all_ids, "unrestricted": set(chosen) == all_ids,
            "why": {i: [w for _, w in why] for i, why in chosen.items()},
            "settings": {"jurisdictions": sorted({v.lower() if v != "*" else v for v, _ in juris}),
                         "regulators": sorted({v for v, _ in extra}),
                         "exclude_regulators": sorted({v for v, _ in excl})}}


def _effective_stream(src: sqlite3.Connection) -> list[tuple]:
    """[(instant, id, regulator_id)] for every item, in change-stream order."""
    out = []
    for item_id, updated_at, fetched_at, reg in src.execute("SELECT id, updated_at, fetched_at, regulator_id FROM items"):
        try:
            ts = parse_ts(updated_at if updated_at is not None else fetched_at)
        except ValueError:
            ts = None
        if ts is None:
            raise MirrorError(f"items.updated_at/fetched_at: unparseable timestamp for item {item_id!r}")
        out.append((ts, item_id, reg))
    out.sort()
    return out


_SCOPED_BY_ITEM = {"item_labels", "classifications", "item_artefacts"}


def _read_small(src: sqlite3.Connection, table: str, in_scope: set) -> list[tuple]:
    """Rows of a small table. regulators always in full (plus the computed
    `mirrored` flag); the three item-dependent tables only for in-scope
    regulators' items; runs and source_errors in full."""
    cols, pk, where = _SMALL_TABLES[table]
    stored = [(c, k) for c, k in cols if c != "mirrored"]
    sql = f"SELECT {', '.join(_q(c) for c, _ in stored)} FROM {table}"
    conds = [where] if where else []
    params: list = []
    if table in _SCOPED_BY_ITEM and in_scope is not None:
        marks = ", ".join("?" * len(in_scope)) or "NULL"
        conds.append(f"item_id IN (SELECT id FROM items WHERE regulator_id IN ({marks}))")
        params = sorted(in_scope)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += f" ORDER BY {pk}"
    rows = [_convert_row(table, stored, r) for r in src.execute(sql, params)]
    if table == "regulators":
        rows = [r + (in_scope is None or r[0] in in_scope,) for r in rows]
    return rows


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def build_config(src_path: str, taxonomy_path: str, jurisdictions_path: str, activities_path: str,
                 profiles_dir: str) -> dict:
    """key -> JSON-able value, for the `config` table."""
    from sqlalchemy import create_engine

    from mcpserver.queries import list_labels, list_tags
    from regradar.profiles import ProfileError, expand_profile, list_shipped_profiles, load_activities, load_profile
    from regradar.taxonomy import TaxonomyError, build_taxonomy, load_jurisdictions

    try:
        taxonomy = build_taxonomy(taxonomy_path, jurisdictions_path)
        activities = load_activities(activities_path, taxonomy)
        config = {
            "taxonomy": taxonomy.to_dict(),
            "jurisdictions": load_jurisdictions(jurisdictions_path),
            "activities": activities,
        }
        for name in list_shipped_profiles(profiles_dir):
            profile = load_profile(name, taxonomy, activities, profiles_dir=profiles_dir)
            expanded = expand_profile(profile, taxonomy, activities)
            config[f"profile:{name}"] = {
                "profile": profile,
                "expanded": {
                    "jurisdiction_ids": sorted(expanded.jurisdiction_ids),
                    "instrument_ids": sorted(expanded.instrument_ids),
                    "document_types": sorted(expanded.document_types),
                    "regulators": sorted(expanded.regulators),
                    "languages": sorted(expanded.languages),
                    "include_unclassified": expanded.include_unclassified,
                },
            }
    except (TaxonomyError, ProfileError, OSError) as e:
        raise MirrorError(f"cannot load config: {e}") from None

    engine = create_engine(f"sqlite:///file:{Path(src_path).as_posix()}?mode=ro&uri=true")
    queries_logger = logging.getLogger("mcpserver.queries")
    previous = queries_logger.level
    queries_logger.setLevel(logging.ERROR)  # list_tags() logs a deprecation warning on every call
    try:
        config["vocab:tags"] = list_tags(engine)
        config["vocab:labels"] = list_labels(engine, taxonomy)
    finally:
        queries_logger.setLevel(previous)
        engine.dispose()
    return json.loads(_canonical(config))  # plain JSON types, stable key order


# --- target (Postgres) ---------------------------------------------------------

def _import_psycopg():
    try:
        import psycopg
    except ImportError:
        raise MirrorError('the Postgres driver is not installed: pip install "reg-radar[mirror]"') from None
    return psycopg


def connect(url: str, read_only: bool):
    psycopg = _import_psycopg()
    try:
        conn = psycopg.connect(url)
    except Exception:
        # The message of a connection error can carry host details; withhold it.
        raise MirrorError("could not connect to the target database (details withheld)") from None
    if read_only:
        conn.read_only = True
    return conn


def _existing_tables(cur, schema: str) -> set[str]:
    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (schema,))
    return {r[0] for r in cur.fetchall()}


def _read_state(cur, schema: str, tables: set[str]) -> dict:
    if "sync_state" not in tables:
        return {}
    cur.execute(f"SELECT key, value FROM {_q(schema)}.sync_state")
    return dict(cur.fetchall())


def _insert_sql(schema: str, table: str, cols: list, upsert_key: str | None = None) -> str:
    names = ", ".join(_q(c) for c, _ in cols)
    marks = ", ".join(["%s"] * len(cols))
    sql = f"INSERT INTO {_q(schema)}.{table} ({names}) VALUES ({marks})"
    if upsert_key:
        sets = ", ".join(f"{_q(c)} = EXCLUDED.{_q(c)}" for c, _ in cols if c != upsert_key)
        sql += f" ON CONFLICT ({_q(upsert_key)}) DO UPDATE SET {sets}"
    return sql


def _guard_problems(report: dict, target_counts: dict) -> list[str]:
    """Deletions that look like a wrong or damaged source rather than a real
    removal (reg-radar never deletes items)."""
    problems = []
    items = report["items"]
    if items["source"] == 0:
        problems.append("the source has 0 items")
    elif items["deleted"] > 25 and items["deleted"] > 0.01 * target_counts.get("items", 0):
        problems.append(f"{items['deleted']} of the target's {target_counts['items']} items are not in the source")
    for table in ("regulators", "runs"):
        if report[table]["source"] == 0 and target_counts.get(table, 0) > 0:
            problems.append(f"{table} would go from {target_counts[table]} rows to 0")
    return problems


def sync(src: sqlite3.Connection, conn, schema: str, config: dict, scope: dict, *, dry_run: bool, full: bool,
         allow_delete: bool = False) -> tuple[dict, list[str], dict]:
    """Does the work on an open target connection; returns (report, guard
    problems, detail). report is {table: {"source": n, "written": n, "deleted": n}};
    detail has the scope used and, per regulator, items to add and remove.
    With dry_run nothing is written: `written` is what would be."""
    report: dict = {}
    now = datetime.now(timezone.utc)
    in_scope = scope["in_scope"]
    with conn.cursor() as cur:
        tables = _existing_tables(cur, schema) if dry_run else set()
        if not dry_run:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"regradar.mirror:{schema}",))
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {_q(schema)}")
            cur.execute(f"SET LOCAL search_path TO {_q(schema)}")
            cur.execute(SQL_FILE.read_text(encoding="utf-8"))
            tables = _existing_tables(cur, schema)
        state = _read_state(cur, schema, tables)

        # items (in-scope regulators only)
        stream = [t for t in _effective_stream(src) if scope["unrestricted"] or t[2] in in_scope]
        cursor_raw = None if full else state.get(CURSOR_KEY)
        floor = None
        if cursor_raw:
            try:
                floor = decode_cursor(cursor_raw)
            except CursorError:
                logger.warning("stored cursor is unparseable; doing a full pass")
        source_ids = {i for _, i, _ in stream}
        target_reg: dict = {}
        if "items" in tables:
            cur.execute(f"SELECT id, regulator_id FROM {_q(schema)}.items")
            target_reg = dict(cur.fetchall())
        target_ids = set(target_reg)
        # The scope applied by the previous run (or, for a mirror made before
        # scopes existed, whatever regulators the target holds items for).
        if "scope" in state:
            previous = set(json.loads(state["scope"]))
        else:
            previous = set(target_reg.values())
        newly_on = in_scope - previous
        newly_off = previous - in_scope
        pending = [(ts, i) for ts, i, reg in stream
                   if floor is None or (ts, i) > floor or reg in newly_on]
        reg_of = {i: reg for _, i, reg in stream}
        vanished = sorted(target_ids - source_ids)
        dropped = [i for i in vanished if not scope["unrestricted"] and target_reg[i] not in in_scope]
        other_vanished = len(vanished) - len(dropped)
        by_reg: dict = {}
        for i in (i for _, i in pending):
            by_reg.setdefault(reg_of[i], {"add": 0, "remove": 0})["add"] += 1
        for i in vanished:
            by_reg.setdefault(target_reg[i], {"add": 0, "remove": 0})["remove"] += 1
        report["items"] = {"source": len(stream), "written": len(pending), "deleted": len(vanished)}
        new_state: dict = {}
        if pending:
            head_ts, head_id = max((ts, i) for ts, i in pending)
            if floor is None or (head_ts, head_id) > floor:
                new_state[CURSOR_KEY] = encode_cursor(head_ts, head_id)
        scope_json = _canonical(sorted(in_scope))
        if state.get("scope") != scope_json:
            new_state["scope"] = scope_json

        # small tables, replaced whole when their content hash changed
        small = {}
        target_counts = {"items": len(target_ids)}
        for table in ("regulators", "runs"):
            if table in tables:
                cur.execute(f"SELECT count(*) FROM {_q(schema)}.{table}")
                target_counts[table] = cur.fetchone()[0]
        for table in _SMALL_TABLES:
            small[table] = _read_small(src, table, None if scope["unrestricted"] else in_scope)
            report[table] = {"source": len(small[table])}
        problems = _guard_problems({**report, "items": {**report["items"], "deleted": other_vanished}}, target_counts)
        if dropped:
            names = sorted({target_reg[i] for i in dropped})
            problems.append("the mirror scope changed: switching off " + ", ".join(
                f"{n} ({by_reg[n]['remove']} items)" for n in names))
        if problems and not dry_run and not allow_delete:
            raise MirrorError("refusing to delete: " + "; ".join(problems) + ". Nothing was written. "
                              "Check --source is the right, undamaged copy; pass --allow-delete to override.")
        if not dry_run:
            sql = _insert_sql(schema, "items", _ITEM_COLS, upsert_key="id")
            names = ", ".join(_q(c) for c, _ in _ITEM_COLS)
            for start in range(0, len(pending), _BATCH):
                ids = [i for _, i in pending[start:start + _BATCH]]
                marks = ", ".join("?" * len(ids))
                rows = src.execute(f"SELECT {names} FROM items WHERE id IN ({marks})", ids).fetchall()
                cur.executemany(sql, [_convert_row("items", _ITEM_COLS, r) for r in rows])
            for start in range(0, len(vanished), _BATCH):
                cur.execute(f"DELETE FROM {_q(schema)}.items WHERE id = ANY(%s)", (vanished[start:start + _BATCH],))
        for table, (cols, _pk, _where) in _SMALL_TABLES.items():
            rows = small[table]
            digest = _hash(rows)
            same = (not full) and state.get(f"hash:{table}") == digest and table in tables
            report[table] = {"source": len(rows), "written": 0 if same else len(rows), "deleted": 0}
            if same or dry_run:
                continue
            cur.execute(f"DELETE FROM {_q(schema)}.{table}")
            cur.executemany(_insert_sql(schema, table, cols), rows)
            new_state[f"hash:{table}"] = digest

        # config rows
        stored: dict = {}
        if "config" in tables:
            cur.execute(f"SELECT key, content_hash FROM {_q(schema)}.config")
            stored = dict(cur.fetchall())
        changed = {k: v for k, v in config.items() if full or stored.get(k) != _hash(v)}
        gone = [k for k in stored if k not in config]
        report["config"] = {"source": len(config), "written": len(changed), "deleted": len(gone)}
        if not dry_run:
            for key, value in changed.items():
                cur.execute(
                    f"INSERT INTO {_q(schema)}.config (key, value, content_hash, updated_at) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
                    "content_hash = EXCLUDED.content_hash, updated_at = EXCLUDED.updated_at",
                    (key, _canonical(value), _hash(value), now),
                )
            if gone:
                cur.execute(f"DELETE FROM {_q(schema)}.config WHERE key = ANY(%s)", (gone,))

        wrote = any(v["written"] or v["deleted"] for v in report.values())
        if not dry_run:
            new_state["last_checked_at"] = now.isoformat()
            if wrote:
                new_state["last_synced_at"] = now.isoformat()
            for key, value in new_state.items():
                cur.execute(
                    f"INSERT INTO {_q(schema)}.sync_state (key, value, updated_at) VALUES (%s, %s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at",
                    (key, value, now),
                )
    if dry_run:
        conn.rollback()
    else:
        conn.commit()
    detail = {"scope": scope["settings"], "regulators_in_scope": len(in_scope),
              "newly_enabled": sorted(newly_on), "newly_disabled": sorted(newly_off), "by_regulator": by_reg,
              "why": {k: v[0] for k, v in scope["why"].items()}}
    return report, problems, detail


# --- command line ------------------------------------------------------------------

def _format_report(report: dict, dry_run: bool, problems: list | None = None, detail: dict | None = None) -> str:
    verb = "would write" if dry_run else "wrote"
    lines = [f"{'table':<16}{'source':>8}  {verb:<12}{'deleted':>8}"]
    for table, r in report.items():
        lines.append(f"{table:<16}{r['source']:>8}  {r['written']:<12}{r['deleted']:>8}")
    if detail:
        sc = detail["scope"]
        lines.append(f"scope: jurisdictions={sc['jurisdictions'] or 'all'} regulators={sc['regulators']} "
                     f"exclude={sc['exclude_regulators']} ({detail['regulators_in_scope']} regulators mirrored)")
        if dry_run or detail["newly_enabled"] or detail["newly_disabled"]:
            for reg, n in sorted(detail["by_regulator"].items()):
                lines.append(f"  {reg:<28}add {n['add']:>6}  remove {n['remove']:>6}  "
                             f"{detail['why'].get(reg, 'not selected')}")
    if problems:
        lines.append("the live run would refuse to delete: " + "; ".join(problems)
                     + ". Pass --allow-delete to override.")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m regradar.mirror",
        description="Mirror a COPY of the reg-radar database to a Postgres schema (never the live file).",
    )
    p.add_argument("--source", required=True, help="Path to a copy of the SQLite database")
    p.add_argument("--target-url-env", required=True,
                   help="Name of the environment variable holding the Postgres URL (the URL is never printed)")
    p.add_argument("--schema", default="radar", help="Target schema (default: radar)")
    p.add_argument("--dry-run", action="store_true", help="Print what would be written per table; write nothing")
    p.add_argument("--full", action="store_true", help="Ignore the stored cursor and hashes; rewrite everything")
    p.add_argument("--allow-delete", action="store_true",
                   help="Allow deleting a large share of the target's items (or emptying regulators/runs)")
    p.add_argument("--config", help="Mirror scope file (default: config/mirror.yaml if it exists)")
    p.add_argument("--jurisdiction", action="append", default=[],
                   help="Mirror only regulators in this jurisdiction (repeatable; replaces the file's list)")
    p.add_argument("--regulator", action="append", default=[],
                   help="Also mirror this regulator id, whatever its jurisdiction (repeatable; replaces the file's list)")
    p.add_argument("--exclude-regulator", action="append", default=[],
                   help="Leave this regulator out (repeatable; replaces the file's list)")
    p.add_argument("--taxonomy-path", default=os.getenv("TAXONOMY_PATH", "config/taxonomy.yaml"))
    p.add_argument("--jurisdictions-path", default=os.getenv("JURISDICTIONS_PATH", "config/jurisdictions.yaml"))
    p.add_argument("--activities-path", default=os.getenv("ACTIVITIES_PATH", "config/activities.yaml"))
    p.add_argument("--profiles-dir", default=os.getenv("PROFILES_DIR", "config/profiles"))
    return p


def _taxonomy(path: str):
    from regradar.taxonomy import Taxonomy, TaxonomyError, load_jurisdictions

    try:
        return Taxonomy(0, {}, load_jurisdictions(path))
    except (TaxonomyError, OSError) as e:
        raise MirrorError(f"cannot read the jurisdiction graph: {e}") from None


def run(args: argparse.Namespace) -> tuple[dict, list[str], dict]:
    if not _SCHEMA_RE.match(args.schema):
        raise MirrorError("--schema must be lower-case letters, digits and underscores, starting with a letter or _")
    url = os.environ.get(args.target_url_env)
    if not url:
        raise MirrorError(f"environment variable {args.target_url_env} is not set")
    src = open_source(args.source)
    try:
        file_data = load_scope_file(args.config or "config/mirror.yaml", required=bool(args.config))
        scope = resolve_scope(src, file_data, _taxonomy(args.jurisdictions_path), args.jurisdiction, args.regulator,
                              args.exclude_regulator, args.config or "config/mirror.yaml")
        config = build_config(args.source, args.taxonomy_path, args.jurisdictions_path,
                              args.activities_path, args.profiles_dir)
        config["scope"] = {**scope["settings"], "mirrored_regulators": sorted(scope["in_scope"]),
                           "all_regulators": len(scope["all"])}
        conn = connect(url, read_only=args.dry_run)
        try:
            try:
                return sync(src, conn, args.schema, config, scope, dry_run=args.dry_run, full=args.full,
                            allow_delete=args.allow_delete)
            except MirrorError:
                raise
            except Exception as e:
                # Class and SQLSTATE only: driver messages can echo row data or connection details.
                state = getattr(e, "sqlstate", None)
                raise MirrorError(f"target write failed: {type(e).__name__}" + (f" (SQLSTATE {state})" if state else "")) from None
        finally:
            conn.close()
    finally:
        src.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    args = build_parser().parse_args(argv)
    try:
        report, problems, detail = run(args)
    except MirrorError as e:
        print(f"mirror: {e}", file=sys.stderr)
        return 1
    print(_format_report(report, args.dry_run, problems, detail))
    return 0


if __name__ == "__main__":
    sys.exit(main())
