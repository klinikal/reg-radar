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
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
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


# --- whole runs ---------------------------------------------------------------------------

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


@pytest.fixture
def pg_env(monkeypatch):
    url = os.environ.get("REGRADAR_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("REGRADAR_TEST_POSTGRES_URL is not set: the mirror step needs a reachable Postgres")
    import psycopg

    try:
        psycopg.connect(url, connect_timeout=3).close()
    except Exception:
        pytest.skip("REGRADAR_TEST_POSTGRES_URL is set but the server is unreachable")
    schema = f"radar_test_{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv(cam.MIRROR_URL_ENV, url)
    yield url, schema
    with psycopg.connect(url, autocommit=True) as c:
        c.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _count(url, schema):
    import psycopg

    with psycopg.connect(url) as c:
        return c.execute(f'SELECT count(*) FROM "{schema}".items').fetchone()[0]


def _args(schema, *extra):
    ns = cam.argparse.Namespace(jurisdictions="se", schema=schema, dry_run=False, allow_empty_state=False,
                                blocked_warn_runs=3)
    for e in extra:
        setattr(ns, e, True)
    return ns


def _env(stub):
    return {"STATE_URL": stub.url, "STATE_TOKEN": TOKEN, cam.MIRROR_URL_ENV: os.environ[cam.MIRROR_URL_ENV]}


def test_two_runs_second_adds_only_new_items_and_state_round_trips(pg_env, stub, monkeypatch, capsys):
    url, schema = pg_env
    monkeypatch.setattr(cam, "_collect", _fake_collect)
    env = _env(stub)
    assert cam.run(_args(schema), env) == 1                          # no state, no --allow-empty-state: refused
    assert stub.objects == {}
    assert cam.run(_args(schema, "allow_empty_state"), env) == 0
    assert _count(url, schema) == 1
    first = stub.objects[stub.key()]
    assert cam.integrity_ok(_write(first)) and len(stub.objects) == 1   # no dated copy: nothing to keep yet
    assert cam.run(_args(schema), env) == 0                           # second run starts from the stored state
    assert _count(url, schema) == 2
    names = sorted(k.rsplit("/", 1)[1] for k in stub.objects)
    assert names == sorted(["reg_radar.db.gz", f"reg_radar-{datetime.now(timezone.utc):%Y%m%d}.db.gz"])
    assert stub.objects[stub.key(f"reg_radar-{datetime.now(timezone.utc):%Y%m%d}.db.gz")] == first   # previous kept
    out = capsys.readouterr().out
    assert "| se-fi | 1 |" in out and "State size" in out and TOKEN not in out


def _write(gz_bytes, tmp=[]):
    import tempfile

    d = tempfile.mkdtemp()
    p = os.path.join(d, "x.db")
    open(p, "wb").write(gzip.decompress(gz_bytes))
    return p


def test_dry_run_writes_nothing_outside(pg_env, stub, monkeypatch):
    url, schema = pg_env
    monkeypatch.setattr(cam, "_collect", _fake_collect)
    env = _env(stub)
    assert cam.run(_args(schema, "allow_empty_state"), env) == 0
    before = dict(stub.objects)
    puts = len([r for r in stub.requests if r[0] in ("PUT", "POST", "DELETE")])
    assert cam.run(_args(schema, "dry_run"), env) == 0
    assert stub.objects == before and len([r for r in stub.requests if r[0] in ("PUT", "POST", "DELETE")]) == puts
    assert _count(url, schema) == 1                                   # the dry run did not mirror its new item


def test_a_newer_state_stops_the_run_before_upload(pg_env, stub, monkeypatch):
    url, schema = pg_env
    env = _env(stub)
    monkeypatch.setattr(cam, "_collect", _fake_collect)
    assert cam.run(_args(schema, "allow_empty_state"), env) == 0

    def collect_then_someone_else_writes(db, modules, work):
        _fake_collect(db, modules, work)
        stub.objects[stub.key()] = b"someone else's newer state"
        stub.versions[stub.key()] += 1

    monkeypatch.setattr(cam, "_collect", collect_then_someone_else_writes)
    assert cam.run(_args(schema), env) == cam.EXIT_CONFLICT
    assert stub.objects[stub.key()] == b"someone else's newer state"
    assert _count(url, schema) == 1                                   # nor was the mirror written


def test_a_corrupt_download_is_refused(pg_env, stub, monkeypatch):
    url, schema = pg_env
    monkeypatch.setattr(cam, "_collect", _fake_collect)
    stub.objects[stub.key()] = gzip.compress(b"this is not sqlite" * 500)
    stub.versions[stub.key()] = 1
    assert cam.run(_args(schema), _env(stub)) == 1
    assert _count_missing(url, schema)


def _count_missing(url, schema):
    import psycopg

    with psycopg.connect(url) as c:
        return c.execute("SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s", (schema,)).fetchone()[0] == 0


def test_a_misspelt_country_fails_before_anything_is_downloaded(stub, capsys):
    args = _args("radar_test_x")
    args.jurisdictions = "sweeden"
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
    for k in ("DB_PATH", "MODULES_PATH", "ARTEFACTS_DIR"):
        monkeypatch.setenv(k, "")
    cam._collect(str(tmp_path / "reg_radar.db"), str(modules), str(tmp_path))
    assert seen["argv"] == ["collector", "--once"]
    assert seen["ids"] == ["amla", "eba", "eiopa", "esma", "se-fi"]
