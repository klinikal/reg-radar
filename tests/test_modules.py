"""config/modules.yaml selection (issue #48), with one meaning for a jurisdiction (#235):
its own regulators plus its ancestors, never siblings or descendants; `*` is everything.
"""
import os
import pytest
from unittest.mock import patch

from collector.main import (
    ModulesConfigError,
    _load_modules_file,
    load_regulators,
)


# The eu regulators declare backfill support because one test below asks
# for `on_enable: backfill_all` over them, and an undeclared source is
# refused outright (issue #50) - see tests/test_backfill_declaration.py.
BACKFILLABLE = "backfill: {supported: true, method: paged_api}"

REGISTRY = f"""\
- id: esma
  jurisdiction: eu
  sources:
  - {{label: news, type: rss, {BACKFILLABLE}}}
  - {{label: warnings, type: rss, {BACKFILLABLE}}}
- id: fr-amf
  jurisdiction: fr
  sources:
  - {{label: news, type: rss, {BACKFILLABLE}}}
- id: mt-mfsa
  jurisdiction: mt
  sources:
  - {{label: news, type: rss, {BACKFILLABLE}}}
  - {{label: solvency, type: rss, enabled: false}}
- id: uk-fca
  jurisdiction: gb
  sources:
  - {{label: news, type: rss}}
  - {{label: warnings, type: rss}}
- id: us-sec
  jurisdiction: us
  enabled: false
  sources:
  - {{label: news, type: rss}}
"""

JURISDICTIONS = """\
- {id: eu, name: European Union}
- {id: fr, name: France, parents: [eu]}
- {id: mt, name: Malta, parents: [eu]}
- {id: gb, name: United Kingdom}
- {id: us, name: United States}
"""


@pytest.fixture
def config(tmp_path):
    (tmp_path / "regulators").mkdir()
    (tmp_path / "regulators" / "all.yaml").write_text(REGISTRY)
    (tmp_path / "jurisdictions.yaml").write_text(JURISDICTIONS)
    return tmp_path


def _resolve(config, modules_yaml):
    (config / "modules.yaml").write_text(modules_yaml)
    return load_regulators(
        str(config / "regulators"),
        modules_path=str(config / "modules.yaml"),
        jurisdictions_path=str(config / "jurisdictions.yaml"),
    )


def _selected(regulators):
    return {r["id"]: [s["label"] for s in r["sources"]] for r in regulators}


# ---------------------------------------------------------------------------
# Loader modes
# ---------------------------------------------------------------------------

def test_modules_path_none_returns_whole_registry(config):
    """Every non-collector caller (backfill scripts, source_health) must keep
    seeing the whole registry regardless of what the operator collects."""
    regulators = load_regulators(str(config / "regulators"))
    assert len(regulators) == 5


def test_absent_file_collects_nothing(config, caplog):
    with caplog.at_level("INFO"):
        regulators = load_regulators(
            str(config / "regulators"),
            modules_path=str(config / "modules.yaml"),
            jurisdictions_path=str(config / "jurisdictions.yaml"),
        )
    assert regulators == []
    assert "reg-radar setup" in caplog.text


def test_main_exits_cleanly_when_nothing_selected(config, tmp_path, caplog):
    """The new-install default must not look like a crash: no traceback, and
    main() returns rather than raising or exiting non-zero."""
    env = {
        "DB_PATH": str(tmp_path / "test.db"),
        "REGULATORS_PATH": str(config / "regulators"),
        "MODULES_PATH": str(config / "modules.yaml"),
        "JURISDICTIONS_PATH": str(config / "jurisdictions.yaml"),
    }
    from collector import main as main_mod
    with patch.dict(os.environ, env):
        with patch.object(main_mod.sys, "argv", ["collector", "--once"]):
            with caplog.at_level("INFO"):
                assert main_mod.main() is None  # no SystemExit, no exception
    assert "reg-radar setup" in caplog.text


# ---------------------------------------------------------------------------
# Resolution order: defaults -> wildcard -> module id -> sources
# ---------------------------------------------------------------------------

def test_a_jurisdiction_is_its_own_regulators_plus_its_ancestors(config):
    """`eu` is the EU-wide bodies only; `fr` is France plus the EU-wide
    bodies, never Malta; `gb` has no ancestor; `*` is everything."""
    sel = lambda body: set(_selected(_resolve(config, f"version: 1\nmodules:\n{body}")))
    assert sel("  - id: eu\n") == {"esma"}
    assert sel("  - id: fr\n") == {"esma", "fr-amf"}
    assert sel("  - id: gb\n") == {"uk-fca"}
    assert sel("  - id: fr\n  - id: mt\n") == {"esma", "fr-amf", "mt-mfsa"}
    assert sel("  - id: '*'\n") == {"esma", "fr-amf", "mt-mfsa", "uk-fca", "us-sec"}
    assert sel("  - id: fr\n  - id: uk-fca\n") == {"esma", "fr-amf", "uk-fca"}


def test_the_old_wildcard_form_is_an_error_that_says_what_to_write(config, caplog):
    with pytest.raises(SystemExit):
        _resolve(config, "version: 1\nmodules:\n  - id: eu/*\n")
    assert "`/*` form no longer exists" in caplog.text and "Write `eu`" in caplog.text


def test_explicit_module_id_selects_one_regulator(config):
    selected = _selected(_resolve(config, "version: 1\nmodules:\n  - id: uk-fca\n"))
    assert set(selected) == {"uk-fca"}
    assert selected["uk-fca"] == ["news", "warnings"]


def test_sources_list_narrows_within_a_module(config):
    selected = _selected(_resolve(config, "version: 1\nmodules:\n  - id: uk-fca\n    sources: [warnings]\n"))
    assert selected["uk-fca"] == ["warnings"]


def test_defaults_are_inherited(config):
    regulators = _resolve(
        config,
        'version: 1\ndefaults:\n  schedule: "0 3 * * *"\n  on_enable: backfill_all\nmodules:\n  - id: eu\n',
    )
    assert regulators[0]["module"] == {"id": "eu", "schedule": "0 3 * * *", "on_enable": "backfill_all"}


def test_a_jurisdiction_entry_overrides_defaults(config):
    regulators = _resolve(
        config,
        'version: 1\ndefaults:\n  schedule: "0 3 * * *"\nmodules:\n  - id: eu\n    schedule: "0 9 * * *"\n',
    )
    assert regulators[0]["module"]["schedule"] == "0 9 * * *"


def test_explicit_id_overrides_the_jurisdiction_entry(config):
    regulators = _resolve(
        config,
        'version: 1\ndefaults:\n  schedule: "0 3 * * *"\n'
        'modules:\n  - id: fr\n    schedule: "0 9 * * *"\n  - id: fr-amf\n    schedule: "0 */4 * * *"\n',
    )
    by_id = {r["id"]: r for r in regulators}
    assert by_id["fr-amf"]["module"]["schedule"] == "0 */4 * * *"
    assert by_id["esma"]["module"]["schedule"] == "0 9 * * *"  # selected via fr: its ancestor


def test_explicit_id_without_sources_overrides_the_entrys_sources(config):
    """Narrower always wins, including when the narrower rule is silent about
    sources - that means "all of them", not "inherit the wildcard's list"."""
    regulators = _resolve(
        config,
        "version: 1\nmodules:\n  - id: eu\n    sources: [warnings]\n  - id: esma\n",
    )
    assert _selected(regulators)["esma"] == ["news", "warnings"]


def test_resolution_does_not_mutate_the_registry_entry(config):
    regulators = _resolve(config, "version: 1\nmodules:\n  - id: uk-fca\n    sources: [news]\n")
    unfiltered = {r["id"]: r for r in load_regulators(str(config / "regulators"))}
    assert len(unfiltered["uk-fca"]["sources"]) == 2
    assert len(regulators[0]["sources"]) == 1


# ---------------------------------------------------------------------------
# Registry precedence: the registry wins on `false`, loudly
# ---------------------------------------------------------------------------

def test_registry_disabled_regulator_warns_when_selected_by_name(config, caplog):
    with caplog.at_level("WARNING"):
        _resolve(config, "version: 1\nmodules:\n  - id: us-sec\n")
    assert "us-sec" in caplog.text
    assert "enabled: false" in caplog.text


def test_registry_disabled_source_warns_when_selected_by_name(config, caplog):
    with caplog.at_level("WARNING"):
        _resolve(config, "version: 1\nmodules:\n  - id: mt-mfsa\n    sources: [news, solvency]\n")
    assert "mt-mfsa/solvency" in caplog.text


def test_a_sweep_of_disabled_sources_is_not_a_warning(config, caplog):
    """A jurisdiction is not an overridden request. Warning per disabled source
    would put 50-odd MFSA circular lines in every run's log."""
    with caplog.at_level("WARNING"):
        _resolve(config, "version: 1\nmodules:\n  - id: mt\n")
    assert caplog.text == ""


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def test_unknown_module_id_is_rejected(config):
    with pytest.raises(SystemExit) as exc:
        _resolve(config, "version: 1\nmodules:\n  - id: xx-nope\n")
    assert exc.value.code == 1


def test_misspelt_country_names_every_bad_value_with_suggestions(config, caplog):
    body = "version: 1\nmodules:\n  - id: fr\n  - id: franse\n  - id: Malta\n  - id: zzzzqq\n"
    with pytest.raises(SystemExit) as exc:
        _resolve(config, body)
    assert exc.value.code == 1
    text = caplog.text
    assert "'franse'" in text and "modules.yaml, entry 2" in text and "did you mean `fr`" in text
    assert "'Malta'" in text and "entry 3" in text and "did you mean `mt`" in text
    assert "'zzzzqq'" in text and "no close match" in text and "reg-radar modules list --jurisdictions" in text


def test_a_valid_jurisdiction_that_selects_nothing_warns(config, caplog):
    with caplog.at_level("WARNING"):
        _resolve(config, "version: 1\nmodules:\n  - id: us\n")  # its only regulator is enabled: false
    assert "'us'" in caplog.text and "enabled: false" in caplog.text


def test_unknown_source_label_is_rejected(config):
    with pytest.raises(SystemExit):
        _resolve(config, "version: 1\nmodules:\n  - id: uk-fca\n    sources: [news, nope]\n")


def test_bad_cron_is_rejected_naming_the_entry(tmp_path):
    path = tmp_path / "modules.yaml"
    path.write_text('version: 1\nmodules:\n  - id: uk-fca\n    schedule: "not a cron"\n')
    with pytest.raises(ModulesConfigError) as exc:
        _load_modules_file(str(path))
    assert "uk-fca" in str(exc.value)
    assert "not a cron" in str(exc.value)


@pytest.mark.parametrize("body", [
    "version: 2\nmodules: []\n",
    "modules: []\n",
    "version: 1\nmodules: {}\n",
    "version: 1\nmodules:\n  - {}\n",
    "version: 1\nmodules:\n  - id: uk-fca\n  - id: uk-fca\n",
    "version: 1\nmodules:\n  - id: uk-fca\n    sources: news\n",
    "version: 1\nmodules:\n  - id: uk-fca\n    on_enable: whenever\n",
    "version: 1\ndefaults:\n  schedule: nope\nmodules: []\n",
])
def test_malformed_files_raise_a_readable_error(tmp_path, body):
    path = tmp_path / "modules.yaml"
    path.write_text(body)
    with pytest.raises(ModulesConfigError) as exc:
        _load_modules_file(str(path))
    assert str(path) in str(exc.value)


def test_empty_modules_list_selects_nothing(config):
    assert _resolve(config, "version: 1\nmodules: []\n") == []


def test_example_file_is_valid_and_resolves_against_the_real_registry():
    doc = _load_modules_file("config/modules.example.yaml")
    assert doc["version"] == 1
    load_regulators(
        "config/regulators",
        modules_path="config/modules.example.yaml",
        jurisdictions_path="config/jurisdictions.yaml",
    )


# ---------------------------------------------------------------------------
# A broken selection never leaves the collector idling (#235)
# ---------------------------------------------------------------------------

def _main_env(config, tmp_path):
    return {
        "DB_PATH": str(tmp_path / "test.db"),
        "REGULATORS_PATH": str(config / "regulators"),
        "MODULES_PATH": str(config / "modules.yaml"),
        "JURISDICTIONS_PATH": str(config / "jurisdictions.yaml"),
        "TAXONOMY_PATH": "config/taxonomy.yaml",
    }


def test_collector_exits_on_a_misspelt_country_and_health_reports_it(config, tmp_path, caplog):
    from collector import main as main_mod
    from collector.storage import init_db
    from mcpserver.queries import get_health

    (config / "modules.yaml").write_text("version: 1\nmodules:\n  - id: fr\n  - id: franse\n")
    with patch.dict(os.environ, _main_env(config, tmp_path)):
        with patch.object(main_mod.sys, "argv", ["collector", "--once"]):
            with pytest.raises(SystemExit) as exc:
                main_mod.main()
    assert exc.value.code == 1
    assert "'franse'" in caplog.text and "did you mean `fr`" in caplog.text
    health = get_health(init_db(str(tmp_path / "test.db")))
    assert health["status"] == "config_error" and "'franse'" in health["config_error"]

    # Fixing the file clears it on the next start.
    (config / "modules.yaml").write_text("version: 1\nmodules:\n  - id: fr\n")
    with patch.dict(os.environ, _main_env(config, tmp_path)):
        with patch.object(main_mod.sys, "argv", ["collector", "--once"]):
            try:
                main_mod.main()
            except (Exception, SystemExit):
                pass  # the fixture registry has no reachable sources; only the stored error matters here
    assert get_health(init_db(str(tmp_path / "test.db")))["config_error"] is None
