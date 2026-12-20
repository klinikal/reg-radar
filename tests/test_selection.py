"""regradar.selection: one meaning of choosing a jurisdiction (#235), against
the real registry, and the same set from collection, the mirror scope and the
source-health issue scope.
"""
import argparse
import logging
import sqlite3

import pytest

from regradar.registry import ModulesConfigError, _resolve_modules, load_regulators
from regradar.selection import SelectionError, select, suggest, validate
from regradar.taxonomy import Taxonomy, load_jurisdictions

REGS = load_regulators("config/regulators")
TAX = Taxonomy(0, {}, load_jurisdictions("config/jurisdictions.yaml"))
EU_WIDE = {"amla", "eba", "eiopa", "esma"}


def ids(*entries, exclude=()):
    return set(select(REGS, TAX, [(e, "test") for e in entries], [(e, "test") for e in exclude]))


def test_eu_is_the_eu_wide_bodies_only():
    assert ids("eu") == EU_WIDE


def test_a_country_is_its_own_regulators_plus_its_ancestors():
    assert ids("se") == EU_WIDE | {"se-fi"}          # not Malta, not France


def test_gb_has_no_ancestor():
    assert TAX.ancestors("gb") == []
    assert ids("gb") == {"uk-fca"}


def test_several_countries_are_listed():
    assert ids("se", "mt") == EU_WIDE | {"se-fi", "mt-mfsa", "mt-fiau"}


def test_star_is_everything_and_is_explicit():
    assert ids("*") == {r["id"] for r in REGS}


def test_the_old_wildcard_form_is_gone():
    with pytest.raises(SelectionError) as exc:
        ids("eu/*")
    assert "Write `eu`" in str(exc.value) and "`*` for everything" in str(exc.value)


def test_a_regulator_named_explicitly_and_an_exclusion():
    assert ids("uk-fca") == {"uk-fca"}
    assert ids("se", exclude=["amla"]) == (EU_WIDE - {"amla"}) | {"se-fi"}
    assert ids("*", exclude=["uk-fca"]) == {r["id"] for r in REGS} - {"uk-fca"}


def test_reasons_say_why_each_regulator_is_selected():
    why = select(REGS, TAX, [("se", "t"), ("uk-fca", "t")])
    assert why["se-fi"] == [("se", "jurisdiction se")]
    assert why["esma"] == [("se", "ancestor of se")]
    assert why["uk-fca"] == [("uk-fca", "named")]
    assert select(REGS, TAX, [("*", "t")])["esma"] == [("*", "everything")]


def test_every_id_is_exactly_one_kind():
    assert not ({r["id"] for r in REGS} & TAX.jurisdiction_ids())


# --- loud, correctable errors ---------------------------------------------------

@pytest.mark.parametrize("typed,expected", [
    ("sweeden", "se"), ("sweden", "se"), ("Sverige", "se"), ("uk", "gb"),
    ("united kingdom", "gb"), ("fca", "uk-fca"), ("franse", "fr"),
])
def test_suggestions_match_ids_names_and_aliases(typed, expected):
    assert expected in suggest(typed, REGS, TAX)


def test_esma_is_a_valid_regulator_id_not_an_error():
    assert ids("esma") == {"esma"}


def test_all_bad_values_are_reported_at_once_with_their_origin():
    with pytest.raises(SelectionError) as exc:
        validate([("sweeden", "config/modules.yaml, entry 3"), ("se", "x"), ("zzzzqq", "the --jurisdiction flag")],
                 REGS, TAX)
    text = str(exc.value)
    assert "'sweeden' (config/modules.yaml, entry 3): did you mean `se`?" in text
    assert "'zzzzqq' (the --jurisdiction flag): no close match." in text
    assert "reg-radar modules list --jurisdictions" in text and "Jurisdiction ids:" in text


def test_a_valid_selection_that_picks_nothing_enabled_warns(caplog):
    with caplog.at_level(logging.WARNING):
        select(REGS, TAX, [("it", "config/modules.yaml, entry 1")], check_enabled=True)
    assert "'it' (config/modules.yaml, entry 1) selects" in caplog.text and "enabled: false" in caplog.text


# --- the same set from every place ------------------------------------------------

@pytest.mark.parametrize("entries", [["eu"], ["se"], ["gb"], ["se", "mt"], ["*"], ["uk-fca", "se"]])
def test_collection_issue_scope_and_mirror_give_the_same_set(entries, tmp_path):
    from scripts.source_health import resolve_issue_scope
    from regradar.mirror import resolve_scope

    want = ids(*entries)
    doc = {"version": 1, "defaults": {}, "modules": [{"id": e} for e in entries]}
    collected = {r["id"] for r in _resolve_modules(REGS, doc, "config/jurisdictions.yaml", "modules.yaml")}
    issue = resolve_issue_scope(",".join(entries), REGS, "config/jurisdictions.yaml")
    src = sqlite3.connect(":memory:")
    src.execute("CREATE TABLE regulators (id TEXT, jurisdiction TEXT)")
    src.executemany("INSERT INTO regulators VALUES (?, ?)", [(r["id"], r["jurisdiction"]) for r in REGS])
    mirrored = resolve_scope(src, {}, TAX, jurisdictions=[e for e in entries if e in TAX.jurisdiction_ids() or e == "*"],
                             regulators=[e for e in entries if e not in TAX.jurisdiction_ids() and e != "*"])
    assert collected == want
    assert (issue if issue is not None else {r["id"] for r in REGS}) == want
    # With no jurisdiction entry the mirror means "everything"; compare only when one was given.
    if any(e in TAX.jurisdiction_ids() or e == "*" for e in entries):
        assert mirrored["in_scope"] == want


# --- read paths share the one meaning (#235) ------------------------------------------

def test_the_read_tools_jurisdictions_argument_uses_the_shared_closure_and_fails_loudly():
    from sqlalchemy import create_engine
    from collector.storage import init_db
    from mcpserver.queries import _jurisdiction_filter_conditions, search_items

    conditions, params = _jurisdiction_filter_conditions(["se"], TAX)
    assert sorted(params.values()) == ["eu", "se"]                       # itself plus its ancestors
    assert _jurisdiction_filter_conditions(["*"], TAX) == ([], {})        # no restriction
    with pytest.raises(ValueError) as exc:
        _jurisdiction_filter_conditions(["sweeden"], TAX)
    assert "'sweeden' (the jurisdictions argument): did you mean `se`" in str(exc.value)


def test_the_web_ui_filter_uses_the_shared_closure(monkeypatch):
    import webui.app as app_module

    monkeypatch.setattr(app_module, "get_taxonomy", lambda: TAX)
    regs = [{"id": "se-fi", "jurisdiction": "se"}, {"id": "esma", "jurisdiction": "eu"}, {"id": "mt-mfsa", "jurisdiction": "mt"}]
    assert app_module._regulator_ids_for_jurisdictions(["se"], regs) == ["se-fi", "esma"]
    assert app_module._regulator_ids_for_jurisdictions([], regs) is None


def test_an_invalid_selection_is_shown_in_the_web_ui_with_the_suggestions(tmp_path, monkeypatch):
    from webui.modules import INVALID, load_module_state

    (tmp_path / "modules.yaml").write_text("version: 1\nmodules:\n  - id: sweeden\n")
    state = load_module_state("config/regulators", str(tmp_path / "modules.yaml"), "config/jurisdictions.yaml")
    assert state.mode == INVALID and "did you mean `se`" in state.error
