"""One collection pass, mirrored to Postgres, with the collector's SQLite
state kept in an object store between runs. Built for a GitHub-hosted runner
(.github/workflows/collect-and-mirror.yml) and runnable unchanged on any
machine, which is also the fallback for sources a hosted runner cannot reach.

    python -m scripts.collect_and_mirror --jurisdictions "gb se" [--dry-run]
                                         [--allow-empty-state] [--schema radar]
                                         [--fca-sitemap-since DATE [--fca-sitemap-until DATE]
                                          [--fca-sitemap-category CATEGORY]]

Each run: check the selection (regradar.selection, so a misspelt country
fails first, with suggestions) -> download the state and refuse it unless
`PRAGMA integrity_check` is ok -> one pass of the collector's own `--once`
path -> consistent snapshot (checkpointed, integrity-checked) -> mirror
dry-run, then the live mirror (the deletion guard stays on; this script never
passes --allow-delete) -> upload the snapshot back, only if everything above
finished and no newer state appeared meanwhile.

`--dry-run` makes no external write: no live mirror, no state upload, no
dated copy, no pruning. It still downloads the state (if STATE_URL is set;
without it, `--allow-empty-state` starts from nothing) and collects into a
temporary directory.

Environment (never printed): STATE_URL, STATE_TOKEN (the object URL and a
bearer token), MIRROR_DATABASE_URL (the Postgres URL, read from the variable
by regradar.mirror, never built from parts), STATE_KEEP_DAYS (dated copies
kept, default 14), STATE_MAX_BYTES (refuse to upload a larger gzipped state;
default 49,000,000, just under Supabase's 50 MB free-plan limit), STATE_WRITE_METHOD
(override of the write method).
"""
import argparse
import gzip
import hashlib
import io
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Third-party imports are made inside the functions that need them: `--gate` runs in the
# workflow before dependencies are installed, so importing this module must need the
# standard library only.

logger = logging.getLogger("collect_and_mirror")

STATE_NAME = "reg_radar.db"
MIRROR_URL_ENV = "MIRROR_DATABASE_URL"
BLOCKED_WARN_RUNS = 3
PRUNE_WINDOW_DAYS = 8
EXIT_CONFLICT = 3
EXIT_TOO_LARGE = 4
# Just under Supabase's 50 MB free-plan file size limit (50 * 1000 * 1000 bytes).
DEFAULT_STATE_MAX_BYTES = 49_000_000


class StateError(Exception):
    """A state-store failure. Messages carry the HTTP status and what was
    being done, never the URL, a header or the token."""


class StateTooLarge(StateError):
    """The gzipped state exceeds STATE_MAX_BYTES; nothing was uploaded."""


class StateConflict(StateError):
    """A newer state than the one this run started from exists."""


@dataclass
class Fetched:
    data: bytes | None
    etag: str | None = None
    last_modified: str | None = None
    size: int = -1

    @property
    def sha256(self) -> str | None:
        return hashlib.sha256(self.data).hexdigest() if self.data is not None else None


_SUPABASE = "/storage/v1/object/"


class StateStore:
    """The state object over plain HTTP with a bearer token.

    Reads are GET, metadata is HEAD, deletes are DELETE. Writes send the body
    with `x-upsert: true`: Supabase Storage creates with POST and replaces an
    existing path with POST plus `x-upsert: true` (a plain create over an
    existing path fails with 400/409), so a URL under `/storage/v1/object/`
    uses POST; any other store uses PUT. STATE_WRITE_METHOD overrides it.
    Supabase serves private objects under `/object/authenticated/...`; reads
    insert that segment when the URL is a plain `/object/<bucket>/<path>`.
    """

    def __init__(self, url: str, token: str, timeout: float = 120, write_method: str | None = None):
        self._url = url
        self._token = token
        self._timeout = timeout
        self._write_method = (write_method or "").upper() or None

    # -- naming ------------------------------------------------------------
    def _object_url(self, name: str | None) -> str:
        if name is None:
            return self._url
        parts = urllib.parse.urlsplit(self._url)
        head, _, _ = parts.path.rpartition("/")
        return urllib.parse.urlunsplit(parts._replace(path=f"{head}/{name}"))

    def _read_url(self, name: str | None) -> str:
        url = self._object_url(name)
        parts = urllib.parse.urlsplit(url)
        if _SUPABASE in parts.path:
            rest = parts.path.split(_SUPABASE, 1)[1]
            if not rest.startswith(("authenticated/", "public/", "sign/")):
                url = urllib.parse.urlunsplit(parts._replace(path=parts.path.replace(_SUPABASE, _SUPABASE + "authenticated/", 1)))
        return url

    def dated_name(self, when: datetime) -> str:
        last = urllib.parse.urlsplit(self._url).path.rpartition("/")[2]
        stem, dot, rest = last.partition(".")
        return f"{stem}-{when:%Y%m%d}{dot}{rest}"

    # -- calls -------------------------------------------------------------
    def _call(self, method: str, url: str, body: bytes | None = None, headers: dict | None = None):
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Authorization", f"Bearer {self._token}")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            return urllib.request.urlopen(req, timeout=self._timeout)
        except urllib.error.HTTPError as e:
            e.body = e.read()[:500]
            raise
        except (urllib.error.URLError, OSError) as e:
            # Withhold e: a connection error can carry the URL.
            raise StateError(f"{method} state object: connection failed ({type(e).__name__})") from None

    @staticmethod
    def _missing(e: urllib.error.HTTPError) -> bool:
        body = (getattr(e, "body", b"") or b"").lower()
        return e.code == 404 or (e.code == 400 and (b"not found" in body or b"not_found" in body))

    def get(self, name: str | None = None) -> Fetched:
        """The object, or Fetched(None) when it does not exist."""
        try:
            with self._call("GET", self._read_url(name)) as r:
                return Fetched(r.read(), r.headers.get("ETag"), r.headers.get("Last-Modified"))
        except urllib.error.HTTPError as e:
            if self._missing(e):
                return Fetched(None)
            raise StateError(f"GET state object: HTTP {e.code}") from None

    def head(self, name: str | None = None) -> Fetched | None:
        """Validators and size of the object (data=None, size in .size), or None if missing."""
        try:
            with self._call("HEAD", self._read_url(name)) as r:
                return Fetched(None, r.headers.get("ETag"), r.headers.get("Last-Modified"),
                               int(r.headers.get("Content-Length", "-1")))
        except urllib.error.HTTPError as e:
            if self._missing(e):
                return None
            raise StateError(f"HEAD state object: HTTP {e.code}") from None

    def put(self, data: bytes, name: str | None = None) -> None:
        url = self._object_url(name)
        method = self._write_method or ("POST" if _SUPABASE in urllib.parse.urlsplit(url).path else "PUT")
        try:
            with self._call(method, url, data, {"x-upsert": "true", "Content-Type": "application/gzip"}):
                pass
        except urllib.error.HTTPError as e:
            raise StateError(f"{method} state object: HTTP {e.code}") from None

    def delete(self, name: str) -> None:
        try:
            with self._call("DELETE", self._object_url(name)):
                pass
        except urllib.error.HTTPError as e:
            if not self._missing(e):
                raise StateError(f"DELETE state object: HTTP {e.code}") from None


def _same_state(start: Fetched, now: Fetched, fetch_again) -> bool:
    """True when the object is the one this run started from. Uses the ETag,
    else Last-Modified; a store that gives neither is compared by content
    (`fetch_again()` re-downloads it)."""
    if start.etag:
        return now.etag == start.etag
    if start.last_modified:
        return now.last_modified == start.last_modified
    return fetch_again().sha256 == start.sha256


def check_not_newer(store: StateStore, start: Fetched) -> None:
    """Raise StateConflict unless the stored object is still the one we
    downloaded (a first run, with nothing downloaded, requires it to be
    absent)."""
    if start.data is None:
        if store.head() is not None:
            raise StateConflict("state object appeared since this run started; not overwriting it")
        return
    now = store.head()
    if now is None:
        raise StateConflict("state object disappeared since this run started; not overwriting")
    if not _same_state(start, now, store.get):
        raise StateConflict("a newer state exists than the one this run started from; not overwriting it")


# --- SQLite helpers -------------------------------------------------------------------

def integrity_ok(path: str) -> bool:
    try:
        conn = sqlite3.connect(path)
        try:
            return conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def snapshot(db_path: str, out_path: str) -> None:
    """Checkpoint the WAL, then write a consistent single-file copy with
    SQLite's backup API (no -wal or -shm companion, safe to upload and to
    hand to the mirror). The copy's full-text search index (`items_fts`) is
    emptied and the file vacuumed: it duplicates the text of `items`, the
    collector never reads it, and it is rebuilt from `items` by
    `scripts/rebuild_fts_index.py` (needed only to search a restored copy).
    The mirror reads `items` and the other tables, not the index."""
    src = sqlite3.connect(db_path)
    try:
        src.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        dst = sqlite3.connect(out_path)
        try:
            src.backup(dst)
            if dst.execute("SELECT 1 FROM sqlite_master WHERE name = 'items_fts'").fetchone():
                dst.execute("DELETE FROM items_fts")
            dst.commit()
            dst.execute("VACUUM")
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()


def gz(path: str) -> bytes:
    buf = io.BytesIO()
    with open(path, "rb") as f, gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
        shutil.copyfileobj(f, g)
    return buf.getvalue()


# --- selection ------------------------------------------------------------------------

def write_selection(entries: list[str], regulators_path: str, jurisdictions_path: str, out_path: str) -> list[dict]:
    """Write modules.yaml for the collector from the entries, validated by the
    one selection rule. Raises MirrorError-style ValueError with suggestions."""
    from regradar.registry import ModulesConfigError, _resolve_modules, load_regulators

    if not entries:
        raise ValueError("COLLECT_JURISDICTIONS is empty: nothing to collect. List country ids (e.g. `gb se`) "
                         "or `*` for everything.")
    regulators = load_regulators(regulators_path)
    doc = {"version": 1, "defaults": {"on_enable": "new_only"}, "modules": [{"id": e} for e in dict.fromkeys(entries)]}
    try:
        selected = _resolve_modules(regulators, doc, jurisdictions_path, "COLLECT_JURISDICTIONS")
    except ModulesConfigError as e:
        raise ValueError(str(e)) from None
    import yaml

    Path(out_path).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return selected


# --- gate -----------------------------------------------------------------------------

def gate(env=os.environ) -> tuple[bool, str]:
    """(run?, reason). The workflow's clean skip: off unless the variable is
    'true' and the three secrets are present."""
    if env.get("COLLECT_SCHEDULE_ENABLED", "").strip().lower() != "true":
        return False, "COLLECT_SCHEDULE_ENABLED is not 'true' (repository variable): collect-and-mirror is off."
    missing = [k for k in ("MIRROR_DATABASE_URL", "STATE_URL", "STATE_TOKEN") if not env.get(k)]
    if missing:
        return False, "missing secret(s): " + ", ".join(missing) + ". collect-and-mirror is off."
    return True, "configured"


# --- the run ----------------------------------------------------------------------------

def _collect(db_path: str, modules_path: str, work: str) -> None:
    """One pass through the collector's own `--once` path (no second
    implementation of a pass)."""
    repo = Path.cwd()
    env = {
        "DB_PATH": db_path,
        "MODULES_PATH": modules_path,
        "REGULATORS_PATH": str(repo / "config/regulators"),
        "RULES_PATH": str(repo / "config/rules.yaml"),
        "TAXONOMY_PATH": str(repo / "config/taxonomy.yaml"),
        "JURISDICTIONS_PATH": str(repo / "config/jurisdictions.yaml"),
        "ACTIVITIES_PATH": str(repo / "config/activities.yaml"),
        "PROFILES_DIR": str(repo / "config/profiles"),
        "WEBHOOKS_PATH": os.path.join(work, "no-webhooks.yaml"),
        "DIGESTS_PATH": os.path.join(work, "no-digests.yaml"),
        "ARTEFACTS_DIR": os.path.join(work, "originals"),   # discarded with the runner; only metadata rows are kept
    }
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    from collector import main as collector_main

    old_argv = sys.argv
    sys.argv = ["collector", "--once"]
    try:
        collector_main.main()
    finally:
        sys.argv = old_argv
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _fca_sitemap_backfill(args, db_path: str, work: str) -> int:
    """scripts/backfill_fca_sitemap.py against the run's database (see its docstring)."""
    from scripts import backfill_fca_sitemap as bf

    argv = ["--since", args.fca_sitemap_since, "--category", args.fca_sitemap_category,
            "--cache-dir", os.path.join(work, "fca-sitemap")]
    if args.fca_sitemap_until:
        argv += ["--until", args.fca_sitemap_until]
    saved = os.environ.get("DB_PATH")
    os.environ["DB_PATH"] = db_path
    try:
        return bf.run(bf.build_parser().parse_args(argv))
    finally:
        os.environ.pop("DB_PATH", None) if saved is None else os.environ.__setitem__("DB_PATH", saved)


def _runs(db_path: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT run_id, started_at, status, total_fetched, total_new, total_errors "
                            "FROM runs ORDER BY started_at").fetchall()
    finally:
        conn.close()


def summarise(db_path: str, run_started: str | None, mirror_text: str, state_bytes: int, blocked_warn: int) -> str:
    conn = sqlite3.connect(db_path)
    try:
        lines = ["## collect-and-mirror", ""]
        run = conn.execute("SELECT status, total_fetched, total_new, total_errors FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
        if run:
            lines.append(f"Run: status **{run[0]}**, fetched {run[1]}, new {run[2]}, errors {run[3]}.")
        if run_started:
            rows = conn.execute("SELECT regulator_id, COUNT(*) FROM items WHERE fetched_at >= ? GROUP BY regulator_id "
                                "ORDER BY regulator_id", (run_started,)).fetchall()
            lines += ["", "| Regulator | New items |", "|---|---|"] + [f"| {r} | {n} |" for r, n in rows]
        bad = conn.execute("SELECT regulator_id, source_label, consecutive_failures, consecutive_blocked_runs "
                           "FROM source_errors WHERE consecutive_failures > 0 OR consecutive_blocked_runs > 0 "
                           "ORDER BY regulator_id, source_label").fetchall()
        if bad:
            lines += ["", "| Source | Consecutive failures | Consecutive blocked runs |", "|---|---|---|"]
            lines += [f"| {r}/{s} | {f or 0} | {b or 0}{' **(long blocked)**' if (b or 0) > blocked_warn else ''} |" for r, s, f, b in bad]
            long_blocked = [f"{r}/{s}" for r, s, f, b in bad if (b or 0) > blocked_warn]
            if long_blocked:
                lines += ["", f"Blocked for more than {blocked_warn} consecutive runs (consider running this command "
                              "from another machine): " + ", ".join(long_blocked)]
    finally:
        conn.close()
    lines += ["", "Mirror:", "```", mirror_text.strip() or "(not run)", "```", "", f"State size: {state_bytes:,} bytes (gzip)."]
    return "\n".join(lines) + "\n"


def run(args, env=os.environ) -> int:
    from regradar import mirror

    if getattr(args, "fca_sitemap_since", ""):   # before anything is downloaded
        from scripts.backfill_fca_sitemap import validate_window
        problem = validate_window(args.fca_sitemap_since, getattr(args, "fca_sitemap_until", ""),
                                  getattr(args, "fca_sitemap_category", "all"))
        if problem:
            print(f"collect-and-mirror: FCA sitemap backfill: {problem}.", file=sys.stderr)
            return 2

    store = None
    if env.get("STATE_URL"):
        store = StateStore(env["STATE_URL"], env.get("STATE_TOKEN", ""), write_method=env.get("STATE_WRITE_METHOD"))
    elif not (args.dry_run and args.allow_empty_state):
        print("collect-and-mirror: STATE_URL is not set (a dry run may start from nothing with --allow-empty-state).",
              file=sys.stderr)
        return 2
    if not args.dry_run and (store is None or not env.get(MIRROR_URL_ENV) or not env.get("STATE_TOKEN")):
        print("collect-and-mirror: STATE_URL, STATE_TOKEN and MIRROR_DATABASE_URL are required for a live run.",
              file=sys.stderr)
        return 2

    entries = [e for e in args.jurisdictions.replace(",", " ").split() if e]
    work = tempfile.mkdtemp(prefix="collect-and-mirror-")
    try:
        # 1. selection first: a misspelt country fails before any download.
        modules_path = os.path.join(work, "modules.yaml")
        try:
            selected = write_selection(entries, "config/regulators", "config/jurisdictions.yaml", modules_path)
        except ValueError as e:
            print(f"collect-and-mirror: {e}", file=sys.stderr)
            return 1
        print(f"Selection {entries}: {len(selected)} regulator(s).")
        if getattr(args, "fca_sitemap_since", "") and not any(r.get("id") == "uk-fca" for r in selected):
            print("collect-and-mirror: the FCA sitemap backfill needs uk-fca in the selection (add gb to "
                  "COLLECT_JURISDICTIONS); refusing before any download.", file=sys.stderr)
            return 1

        # 2. restore state
        db_path = os.path.join(work, STATE_NAME)
        start = Fetched(None)
        if store is not None:
            try:
                start = store.get()
            except StateError as e:
                print(f"collect-and-mirror: cannot download state: {e}", file=sys.stderr)
                return 1
        if start.data is None:
            if not args.allow_empty_state:
                print("collect-and-mirror: no state object exists. Pass --allow-empty-state for the very first run.",
                      file=sys.stderr)
                return 1
            print("No state object: starting from an empty database (--allow-empty-state).")
        else:
            try:
                Path(db_path).write_bytes(gzip.decompress(start.data))
            except (OSError, EOFError):
                print("collect-and-mirror: the state object is not valid gzip; refusing to continue.", file=sys.stderr)
                return 1
            if not integrity_ok(db_path):
                print("collect-and-mirror: PRAGMA integrity_check is not ok on the downloaded state; refusing to continue.",
                      file=sys.stderr)
                return 1

        before = len(_runs(db_path)) if os.path.exists(db_path) else 0

        # 3. collect once
        _collect(db_path, modules_path, work)
        runs = _runs(db_path)
        if len(runs) <= before or runs[-1][2] == "failed":
            print("collect-and-mirror: the collection pass did not complete; state is left as it was.", file=sys.stderr)
            return 1
        run_started = runs[-1][1]

        # 3b. optional one-off: fill the FCA gap from the sitemap. After the
        # collection pass, so the feed's own items are already held and the
        # backfill skips them by URL. Writes only into this run's database, so
        # --dry-run still writes nothing outside the runner.
        if getattr(args, "fca_sitemap_since", ""):
            code = _fca_sitemap_backfill(args, db_path, work)
            if code:
                print("collect-and-mirror: the FCA sitemap backfill failed; state is left as it was.", file=sys.stderr)
                return 1

        # 4. consistent snapshot
        snap = os.path.join(work, "snapshot.db")
        snapshot(db_path, snap)
        if not integrity_ok(snap):
            print("collect-and-mirror: integrity_check failed on the snapshot; nothing uploaded.", file=sys.stderr)
            return 1
        payload = gz(snap)
        limit = int(env.get("STATE_MAX_BYTES") or DEFAULT_STATE_MAX_BYTES)
        if len(payload) > limit:
            raise StateTooLarge(
                f"the gzipped state is {len(payload):,} bytes but STATE_MAX_BYTES is {limit:,}; nothing was uploaded "
                "or mirrored and the stored state is untouched. Options: narrow COLLECT_JURISDICTIONS (fewer "
                "regulators, smaller state); raise the store's file size limit (Supabase: Storage settings, or a "
                "paid plan) and STATE_MAX_BYTES with it; or use an object store without that limit."
            )

        # 5. mirror: dry-run first (counts into the summary), then live
        mirror_text = "(no mirror target in this dry run)"
        if env.get(MIRROR_URL_ENV):
            margs = ["--source", snap, "--target-url-env", MIRROR_URL_ENV, "--schema", args.schema]
            for e in entries:
                margs += ["--jurisdiction", e]
            try:
                report, problems, detail = mirror.run(mirror.build_parser().parse_args(margs + ["--dry-run"]))
                mirror_text = "dry run:\n" + mirror._format_report(report, True, problems, detail)
                if not args.dry_run:
                    if store is not None:
                        check_not_newer(store, start)
                    report, problems, detail = mirror.run(mirror.build_parser().parse_args(margs))
                    mirror_text += "\nlive:\n" + mirror._format_report(report, False, problems, detail)
            except mirror.MirrorError as e:
                print(f"collect-and-mirror: mirror: {e}", file=sys.stderr)
                return 1

        # 6. save state
        if not args.dry_run:
            check_not_newer(store, start)
            if start.data is not None:
                store.put(start.data, store.dated_name(datetime.now(timezone.utc)))
            store.put(payload)
            stored = store.head()
            if stored is None or stored.size not in (-1, len(payload)):
                raise StateError("the uploaded state object does not have the expected size")
            keep = int(env.get("STATE_KEEP_DAYS") or 14)
            for back in range(keep, keep + PRUNE_WINDOW_DAYS):
                store.delete(store.dated_name(datetime.now(timezone.utc) - timedelta(days=back)))

        summary = summarise(db_path, run_started, mirror_text, len(payload), args.blocked_warn_runs)
        target = env.get("GITHUB_STEP_SUMMARY")
        if target:
            with open(target, "a", encoding="utf-8") as f:
                f.write(summary)
        print(summary)
        return 0
    except StateConflict as e:
        print(f"collect-and-mirror: {e}", file=sys.stderr)
        return EXIT_CONFLICT
    except StateTooLarge as e:
        print(f"collect-and-mirror: {e}", file=sys.stderr)
        return EXIT_TOO_LARGE
    except StateError as e:
        print(f"collect-and-mirror: {e}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m scripts.collect_and_mirror", description=__doc__.split("\n\n")[0])
    p.add_argument("--jurisdictions", default=os.environ.get("COLLECT_JURISDICTIONS", ""),
                   help="Country ids, regulator ids or * (default: $COLLECT_JURISDICTIONS), space or comma separated")
    p.add_argument("--schema", default="radar", help="Mirror schema (default: radar)")
    p.add_argument("--dry-run", action="store_true", help="No external write: no live mirror, no state upload")
    p.add_argument("--allow-empty-state", action="store_true", help="Allow a missing state object (first run)")
    p.add_argument("--blocked-warn-runs", type=int, default=BLOCKED_WARN_RUNS,
                   help="Report sources blocked for more than this many consecutive runs")
    p.add_argument("--fca-sitemap-since", default="", metavar="YYYY-MM-DD",
                   help="Also fill the FCA gap from the sitemap, from this date (scripts/backfill_fca_sitemap.py); off by default")
    p.add_argument("--fca-sitemap-until", default="", metavar="YYYY-MM-DD", help="Last date for --fca-sitemap-since (default: no bound)")
    p.add_argument("--fca-sitemap-category", default="all", choices=["policy_and_guidance", "notices_and_decisions", "all"])
    p.add_argument("--gate", action="store_true", help="Print whether the workflow is configured to run, then exit 0")
    args = p.parse_args(argv)
    if args.gate:
        ok, reason = gate()
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write(f"run={'true' if ok else 'false'}\n")
        print(f"{'' if ok else '::notice title=collect-and-mirror skipped::'}{reason}")
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
