"""scripts.collect_and_mirror: state transport against a local HTTP stub, the
"never overwrite newer state" rule, the clean skip, and a whole run with the
collection pass replaced by a fake (the adapters are covered elsewhere) and the
mirror going to the local test Postgres (skipped without
REGRADAR_TEST_POSTGRES_URL, like tests/test_mirror.py)."""
import gzip
import hashlib
import http.server
import os
import sqlite3
import threading
import uuid

import pytest

from collector.storage import init_db, insert_item, record_run_complete, record_run_start, upsert_regulator
from collector.schema import Item
from datetime import datetime, timezone
from scripts import collect_and_mirror as cam

TOKEN = "tok-very-secret-123"


class Stub:
    """An object store: bearer auth, optional ETag / Last-Modified, Supabase
    rules (POST needs x-upsert to replace; reads under /authenticated/)."""

    def __init__(self, validators="etag", supabase=False):
        self.objects: dict[str, bytes] = {}
        self.versions: dict[str, int] = {}
        self.requests: list[tuple[str, str, dict]] = []
        self.validators = validators
        self.supabase = supabase
        stub = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _key(self):
                p = self.path.split("?")[0]
                return p.replace("/authenticated/", "/", 1)

            def _auth(self):
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self.send_response(401); self.end_headers(); return False
                return True

            def _send(self, code, body=b"", extra=None):
                self.send_response(code)
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _meta(self, key):
                h = {}
                if stub.validators == "etag":
                    h["ETag"] = f'"{stub.versions[key]}"'
                elif stub.validators == "lm":
                    h["Last-Modified"] = f"Mon, 01 Jan 2026 00:00:{stub.versions[key]:02d} GMT"
                return h

            def do_GET(self):
                stub.requests.append(("GET", self.path, dict(self.headers)))
                if not self._auth():
                    return
                k = self._key()
                if stub.supabase and "/authenticated/" not in self.path:
                    return self._send(400, b'{"error":"not authenticated path"}')
                if k not in stub.objects:
                    return self._send(400 if stub.supabase else 404, b'{"error":"Object not found"}')
                self._send(200, stub.objects[k], self._meta(k))

            do_HEAD = do_GET

            def _write(self):
                stub.requests.append((self.command, self.path, dict(self.headers)))
                if not self._auth():
                    return
                n = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(n)
                k = self._key()
                if stub.supabase and self.command == "PUT":
                    return self._send(405)
                if stub.supabase and k in stub.objects and self.headers.get("x-upsert") != "true":
                    return self._send(400, b'{"statusCode":"409","message":"The resource already exists"}')
                stub.objects[k] = body
                stub.versions[k] = stub.versions.get(k, 0) + 1
                self._send(200, b"{}")

            do_PUT = do_POST = _write

            def do_DELETE(self):
                stub.requests.append(("DELETE", self.path, dict(self.headers)))
                if not self._auth():
                    return
                k = self._key()
                if k in stub.objects:
                    del stub.objects[k]
                    return self._send(200, b"{}")
                self._send(404)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    @property
    def url(self):
        return self.base + ("/storage/v1/object/bucket/reg_radar.db.gz" if self.supabase else "/state/reg_radar.db.gz")

    def key(self, name="reg_radar.db.gz"):
        return ("/storage/v1/object/bucket/" if self.supabase else "/state/") + name

    def close(self):
        self.server.shutdown()


@pytest.fixture
def stub():
    s = Stub()
    yield s
    s.close()


def store_for(s):
    return cam.StateStore(s.url, TOKEN, timeout=5)


# --- transport ----------------------------------------------------------------------

def test_roundtrip_missing_and_dated_names(stub):
    st = store_for(stub)
    assert st.get().data is None and st.head() is None            # first run: missing is not an error
    st.put(b"one")
    got = st.get()
    assert got.data == b"one" and got.etag and st.head().size == 3
    assert st.dated_name(datetime(2026, 12, 20, tzinfo=timezone.utc)) == "reg_radar-20261220.db.gz"
    st.put(b"two", "reg_radar-20261220.db.gz")
    assert stub.objects[stub.key("reg_radar-20261220.db.gz")] == b"two"
    st.delete("reg_radar-20261220.db.gz")
    st.delete("reg_radar-20261220.db.gz")                          # already gone: fine
    assert stub.key("reg_radar-20261220.db.gz") not in stub.objects


def test_supabase_form_reads_authenticated_and_writes_post_with_upsert():
    s = Stub(supabase=True)
    try:
        st = store_for(s)
        assert st.get().data is None                               # 400 "Object not found" counts as missing
        st.put(b"one")
        st.put(b"two")                                             # replace needs x-upsert; would be 400 without
        assert st.get().data == b"two"
        methods = [(m, p.split("/object/")[1].split("/")[0], {k.lower(): v for k, v in h.items()}.get("x-upsert")) for m, p, h in s.requests]
        assert ("POST", "bucket", "true") in methods and ("GET", "authenticated", None) in methods
    finally:
        s.close()


def test_the_token_never_appears_in_an_error(stub):
    bad = cam.StateStore(stub.url, "wrong-token-xyz", timeout=5)
    with pytest.raises(cam.StateError) as exc:
        bad.get()
    assert "wrong-token-xyz" not in str(exc.value) and stub.base not in str(exc.value) and "401" in str(exc.value)
    dead = cam.StateStore("http://127.0.0.1:1/x/state.db.gz", TOKEN, timeout=2)
    with pytest.raises(cam.StateError) as exc:
        dead.get()
    assert TOKEN not in str(exc.value) and "127.0.0.1" not in str(exc.value)


# --- never overwrite newer state ----------------------------------------------------------

@pytest.mark.parametrize("validators", ["etag", "lm", "none"])
def test_a_newer_state_is_not_overwritten_whatever_the_store_offers(validators):
    s = Stub(validators=validators)
    try:
        st = store_for(s)
        st.put(b"v1")
        start = st.get()
        cam.check_not_newer(st, start)                              # unchanged: fine
        st.put(b"v2")                                                # someone else wrote meanwhile
        with pytest.raises(cam.StateConflict):
            cam.check_not_newer(st, start)
    finally:
        s.close()


def test_first_run_conflicts_if_an_object_appears(stub):
    st = store_for(stub)
    start = st.get()
    cam.check_not_newer(st, start)
    st.put(b"someone else")
    with pytest.raises(cam.StateConflict):
        cam.check_not_newer(st, start)


# --- gate, selection, sqlite --------------------------------------------------------------

def test_missing_configuration_skips_cleanly():
    ok, reason = cam.gate({})
    assert not ok and "COLLECT_SCHEDULE_ENABLED" in reason
    ok, reason = cam.gate({"COLLECT_SCHEDULE_ENABLED": "true", "STATE_URL": "u"})
    assert not ok and "MIRROR_DATABASE_URL" in reason and "STATE_TOKEN" in reason and "u" not in reason.replace("URL", "")
    assert cam.gate({"COLLECT_SCHEDULE_ENABLED": "true", "STATE_URL": "u", "STATE_TOKEN": "t",
                     "MIRROR_DATABASE_URL": "m"})[0]


def test_gate_command_exits_zero_and_writes_the_output(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    for k in ("COLLECT_SCHEDULE_ENABLED", "STATE_URL", "STATE_TOKEN", "MIRROR_DATABASE_URL"):
        monkeypatch.delenv(k, raising=False)
    assert cam.main(["--gate"]) == 0
    assert out.read_text() == "run=false\n" and "::notice" in capsys.readouterr().out


def test_selection_uses_the_one_rule_and_fails_loudly(tmp_path):
    sel = cam.write_selection(["se"], "config/regulators", "config/jurisdictions.yaml", str(tmp_path / "m.yaml"))
    assert {r["id"] for r in sel} == {"amla", "eba", "eiopa", "esma", "se-fi"}
    with pytest.raises(ValueError) as exc:
        cam.write_selection(["sweeden", "se"], "config/regulators", "config/jurisdictions.yaml", str(tmp_path / "n.yaml"))
    assert "'sweeden'" in str(exc.value) and "did you mean `se`" in str(exc.value)
    assert not (tmp_path / "n.yaml").exists()
    with pytest.raises(ValueError):
        cam.write_selection([], "config/regulators", "config/jurisdictions.yaml", str(tmp_path / "o.yaml"))


def test_snapshot_is_one_consistent_file_that_passes_integrity(tmp_path):
    db = tmp_path / "live.db"
    engine = init_db(str(db))                                        # WAL mode, like the collector
    upsert_regulator(engine, {"id": "r1", "name": "R", "jurisdiction": "se"})
    out = tmp_path / "snap.db"
    cam.snapshot(str(db), str(out))
    assert cam.integrity_ok(str(out)) and not (tmp_path / "snap.db-wal").exists()
    assert sqlite3.connect(out).execute("SELECT count(*) FROM regulators").fetchone()[0] == 1
    (tmp_path / "bad.db").write_bytes(b"not a database" * 100)
    assert not cam.integrity_ok(str(tmp_path / "bad.db"))


# --- the search index is dropped from the stored state, and rebuilt on demand -------------

def test_snapshot_empties_the_search_index_and_rebuild_restores_it(tmp_path):
    from scripts.rebuild_fts_index import rebuild

    db = tmp_path / "live.db"
    engine = init_db(str(db))
    upsert_regulator(engine, {"id": "se-fi", "name": "FI", "jurisdiction": "se"})
    now = datetime.now(timezone.utc)
    for i in range(3):
        insert_item(engine, Item(id=f"i{i}", regulator_id="se-fi", source_label="news", title=f"Title {i}",
                                 url=f"https://x.example/{i}", published_at=now, fetched_at=now, date_inferred=False,
                                 language="en", content_snippet="s", source_type="rss", raw_content="body " * 400))
    assert engine.connect().exec_driver_sql("SELECT count(*) FROM items_fts").scalar() == 3
    out = tmp_path / "snap.db"
    cam.snapshot(str(db), str(out))
    c = sqlite3.connect(out)
    assert c.execute("SELECT count(*) FROM items_fts").fetchone()[0] == 0
    assert c.execute("SELECT count(*) FROM items").fetchone()[0] == 3     # what the mirror reads is untouched
    assert cam.integrity_ok(str(out)) and out.stat().st_size < db.stat().st_size
    c.close()
    restored = init_db(str(out))
    assert rebuild(restored, dry_run=False) == 3                          # the documented rebuild restores search
    assert restored.connect().exec_driver_sql("SELECT count(*) FROM items_fts WHERE items_fts MATCH 'body'").scalar() == 3


# --- whole runs (collection and mirror mocked; the mirror has its own tests) ---------------

def _fake_collect(db_path, modules_path, work):
    """Stands in for the collector's --once pass (the adapters are tested
    elsewhere): a completed run row, two regulators and one new item."""
    engine = init_db(db_path)
    for rid, jur in (("se-fi", "se"), ("esma", "eu")):
        upsert_regulator(engine, {"id": rid, "name": rid, "jurisdiction": jur})
    run_id = record_run_start(engine)
    n = len(sqlite3.connect(db_path).execute("SELECT id FROM items").fetchall())
    now = datetime.now(timezone.utc)
    insert_item(engine, Item(id=f"i{n}", regulator_id="se-fi", source_label="news", title="T", url=f"https://x.example/{n}",
                             published_at=now, fetched_at=now, date_inferred=False, language="en",
                             content_snippet="s", source_type="rss"))
    record_run_complete(engine, run_id, 1, 1, 0, [])
    engine.dispose()


class FakeMirror:
    """Replaces regradar.mirror.run: records each call, writes nothing."""

    def __init__(self):
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        return {"items": {"source": 1, "written": 1, "deleted": 0}}, [], None


@pytest.fixture
def fake(monkeypatch, stub):
    from regradar import mirror

    m = FakeMirror()
    monkeypatch.setattr(mirror, "run", m)
    monkeypatch.setattr(cam, "_collect", _fake_collect)
    env = {"STATE_URL": stub.url, "STATE_TOKEN": TOKEN, cam.MIRROR_URL_ENV: "postgresql://unused"}
    return m, env


def _args(schema="radar", *extra, jurisdictions="se"):
    ns = cam.argparse.Namespace(jurisdictions=jurisdictions, schema=schema, dry_run=False, allow_empty_state=False,
                                blocked_warn_runs=3)
    for e in extra:
        setattr(ns, e, True)
    return ns


def _unzip(gz_bytes, tmp_path):
    p = tmp_path / "x.db"
    p.write_bytes(gzip.decompress(gz_bytes))
    return str(p)


def _writes(stub):
    return [r for r in stub.requests if r[0] in ("PUT", "POST", "DELETE")]


def test_two_runs_state_round_trips_and_the_second_starts_from_it(fake, stub, tmp_path, capsys):
    m, env = fake
    assert cam.run(_args(), env) == 1                                 # no state, no --allow-empty-state: refused
    assert stub.objects == {}
    assert cam.run(_args("radar", "allow_empty_state"), env) == 0
    first = stub.objects[stub.key()]
    assert cam.integrity_ok(_unzip(first, tmp_path)) and len(stub.objects) == 1   # no dated copy yet
    assert cam.run(_args(), env) == 0
    restored = sqlite3.connect(_unzip(stub.objects[stub.key()], tmp_path))
    assert restored.execute("SELECT count(*) FROM items").fetchone()[0] == 2      # the second run built on the first
    dated = stub.key(f"reg_radar-{datetime.now(timezone.utc):%Y%m%d}.db.gz")
    assert stub.objects[dated] == first                               # the previous state was kept
    assert [bool(getattr(a, "dry_run")) for a in m.calls] == [True, False] * 2   # dry run first, then live
    assert "--allow-delete" not in " ".join(str(v) for a in m.calls for v in vars(a).values())
    out = capsys.readouterr().out
    assert "| se-fi | 1 |" in out and "State size" in out and TOKEN not in out


def test_dry_run_makes_no_external_write(fake, stub):
    m, env = fake
    assert cam.run(_args("radar", "allow_empty_state"), env) == 0
    before, writes = dict(stub.objects), len(_writes(stub))
    assert cam.run(_args("radar", "dry_run"), env) == 0
    assert stub.objects == before and len(_writes(stub)) == writes
    assert [a.dry_run for a in m.calls][-1] is True                    # the last mirror call was a dry run


def test_a_newer_state_stops_the_run_before_upload_and_before_the_live_mirror(fake, stub):
    m, env = fake
    assert cam.run(_args("radar", "allow_empty_state"), env) == 0
    live_before = sum(1 for a in m.calls if not a.dry_run)

    def collect_then_someone_else_writes(db, modules, work):
        _fake_collect(db, modules, work)
        stub.objects[stub.key()] = b"someone else's newer state"
        stub.versions[stub.key()] += 1

    cam_collect = cam._collect
    cam._collect = collect_then_someone_else_writes
    try:
        assert cam.run(_args(), env) == cam.EXIT_CONFLICT
    finally:
        cam._collect = cam_collect
    assert stub.objects[stub.key()] == b"someone else's newer state"
    assert sum(1 for a in m.calls if not a.dry_run) == live_before


def test_a_corrupt_download_is_refused_before_collecting(fake, stub, monkeypatch):
    m, env = fake
    stub.objects[stub.key()] = gzip.compress(b"this is not sqlite" * 500)
    stub.versions[stub.key()] = 1
    monkeypatch.setattr(cam, "_collect", lambda *a: pytest.fail("must not collect on a corrupt state"))
    assert cam.run(_args(), env) == 1 and m.calls == []


def test_a_failed_collection_uploads_nothing(fake, stub, monkeypatch):
    m, env = fake
    monkeypatch.setattr(cam, "_collect", lambda db, mod, work: init_db(db).dispose())   # no run row written
    assert cam.run(_args("radar", "allow_empty_state"), env) == 1
    assert stub.objects == {} and m.calls == []


def test_an_oversize_state_is_refused_with_the_numbers_and_touches_nothing(fake, stub, capsys):
    m, env = fake
    assert cam.run(_args("radar", "allow_empty_state"), env) == 0
    before = dict(stub.objects)
    writes = len(_writes(stub))
    mirror_calls = len(m.calls)
    assert cam.run(_args(), {**env, "STATE_MAX_BYTES": "100"}) == cam.EXIT_TOO_LARGE
    err = capsys.readouterr().err
    assert "STATE_MAX_BYTES is 100" in err and "bytes but" in err and "narrow COLLECT_JURISDICTIONS" in err
    assert stub.objects == before and len(_writes(stub)) == writes and len(m.calls) == mirror_calls


def test_a_misspelt_country_fails_before_anything_is_downloaded(stub, capsys):
    args = _args(jurisdictions="sweeden")
    assert cam.run(args, {"STATE_URL": stub.url, "STATE_TOKEN": TOKEN, cam.MIRROR_URL_ENV: "x"}) == 1
    assert "did you mean `se`" in capsys.readouterr().err and stub.requests == []


def test_collect_uses_the_collectors_own_once_path(tmp_path, monkeypatch):
    """The real collector main() runs with --once over the selected regulators;
    only the fetch pass itself is replaced."""
    from collector import main as collector_main

    modules = tmp_path / "modules.yaml"
    cam.write_selection(["se"], "config/regulators", "config/jurisdictions.yaml", str(modules))
    seen = {}

    def spy(engine, regulators, cfg, lock_path, taxonomy=None, rules_engine=None, cadence=None):
        seen["ids"] = sorted(r["id"] for r in regulators)
        seen["argv"] = list(collector_main.sys.argv)

    monkeypatch.setattr(collector_main, "run_collection_locked", spy)
    cam._collect(str(tmp_path / "reg_radar.db"), str(modules), str(tmp_path))
    assert seen["argv"] == ["collector", "--once"]
    assert seen["ids"] == ["amla", "eba", "eiopa", "esma", "se-fi"]


# --- the one end-to-end test: a real mirror into the test Postgres ---------------------------

def test_end_to_end_with_a_real_mirror(stub, monkeypatch):
    url = os.environ.get("REGRADAR_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("REGRADAR_TEST_POSTGRES_URL is not set: the end-to-end test needs a reachable Postgres")
    import psycopg

    try:
        psycopg.connect(url, connect_timeout=3).close()
    except Exception:
        pytest.skip("REGRADAR_TEST_POSTGRES_URL is set but the server is unreachable")
    schema = f"radar_test_{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv(cam.MIRROR_URL_ENV, url)
    monkeypatch.setattr(cam, "_collect", _fake_collect)
    env = {"STATE_URL": stub.url, "STATE_TOKEN": TOKEN, cam.MIRROR_URL_ENV: url}
    try:
        assert cam.run(_args(schema, "allow_empty_state"), env) == 0
        assert cam.run(_args(schema), env) == 0

        def count():
            with psycopg.connect(url) as c:
                return c.execute(f'SELECT count(*) FROM "{schema}".items').fetchone()[0]

        assert count() == 2                                            # the second run added only its new item
        with psycopg.connect(url) as c:
            assert c.execute(f'SELECT count(*) FROM "{schema}".regulators WHERE mirrored').fetchone()[0] == 2
    finally:
        with psycopg.connect(url, autocommit=True) as c:
            c.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_gate_runs_with_the_standard_library_only():
    """The workflow calls --gate before `pip install`: importing the script and
    running the gate must not need any third-party package."""
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    # -S and an empty PYTHONPATH: no site-packages, so only the standard library is importable.
    result = subprocess.run(
        [sys.executable, "-S", "-m", "scripts.collect_and_mirror", "--gate"],
        cwd=repo, capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": ""},
    )
    assert result.returncode == 0, result.stderr
    assert "ModuleNotFoundError" not in result.stderr


def test_fca_sitemap_backfill_runs_after_collection_and_a_failure_uploads_nothing(fake, stub, monkeypatch):
    m, env = fake
    order, codes = [], iter([0, 1])
    monkeypatch.setattr(cam, "_fca_sitemap_backfill", lambda a, db, work: (order.append((a.fca_sitemap_since, db)), next(codes))[1])
    args = _args("radar", "allow_empty_state", jurisdictions="gb")
    args.fca_sitemap_since = "2026-10-23"
    assert cam.run(args, env) == 0 and len(order) == 1 and stub.objects     # ran once, state uploaded
    stub.objects.clear()
    assert cam.run(args, env) == 1 and not stub.objects                      # backfill failed: nothing uploaded


def test_fca_sitemap_backfill_passes_its_inputs_and_uses_the_run_database(monkeypatch, tmp_path):
    from scripts import backfill_fca_sitemap as bf
    seen = {}
    monkeypatch.setattr(bf, "run", lambda a: seen.update(args=a, db=os.environ["DB_PATH"]) or 0)
    ns = cam.argparse.Namespace(fca_sitemap_since="2026-10-23", fca_sitemap_until="2026-11-30", fca_sitemap_category="policy_and_guidance")
    assert cam._fca_sitemap_backfill(ns, "/x/state.db", str(tmp_path)) == 0
    assert (seen["db"], seen["args"].since, seen["args"].until, seen["args"].category) == ("/x/state.db", "2026-10-23", "2026-11-30", "policy_and_guidance")
    assert os.environ.get("DB_PATH") != "/x/state.db"                        # restored


def test_bad_backfill_inputs_and_missing_uk_fca_refuse_before_any_download(fake, stub, monkeypatch, capsys):
    m, env = fake
    bad = _args("radar", "allow_empty_state")
    bad.fca_sitemap_since, bad.fca_sitemap_until, bad.fca_sitemap_category = "2026-13-01", "", "all"
    assert cam.run(bad, env) == 2 and stub.requests == []
    assert "not a YYYY-MM-DD" in capsys.readouterr().err
    no_fca = _args("radar", "allow_empty_state")   # selection "se": no uk-fca
    no_fca.fca_sitemap_since, no_fca.fca_sitemap_until, no_fca.fca_sitemap_category = "2026-10-23", "", "all"
    assert cam.run(no_fca, env) == 1 and stub.requests == []
    assert "needs uk-fca" in capsys.readouterr().err
