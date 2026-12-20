import pytest

from regradar.profiles import (
    ProfileError,
    expand_profile,
    list_shipped_profiles,
    load_activities,
    load_profile,
)
from regradar.taxonomy import build_taxonomy


def _taxonomy():
    return build_taxonomy("config/taxonomy.yaml", "config/jurisdictions.yaml")


def _activities():
    return load_activities("config/activities.yaml", _taxonomy())


def test_activities_yaml_loads_without_error_and_has_the_four_activities():
    activities = _activities()
    assert set(activities.keys()) == {"equities_dealing", "casp", "emi", "bank"}
    assert "mica" in activities["casp"]["instruments"]


def test_load_activities_rejects_unknown_instrument(tmp_path):
    bad = tmp_path / "activities.yaml"
    bad.write_text("- id: bogus\n  name: Bogus\n  instruments: [not-a-real-instrument]\n")
    with pytest.raises(ProfileError):
        load_activities(str(bad), _taxonomy())


@pytest.mark.parametrize("name", ["uk-equities-dealer", "eu-casp", "eu-emi", "eu-bank", "mfsa-fca-casp"])
def test_shipped_profile_templates_load_without_error(name):
    profile = load_profile(name, _taxonomy(), _activities())
    assert profile["name"] == name


def test_list_shipped_profiles_finds_all_templates():
    assert list_shipped_profiles("config/profiles") == [
        "eu-bank", "eu-casp", "eu-emi", "mfsa-fca-casp", "uk-equities-dealer"]


def test_mfsa_fca_casp_covers_malta_uk_eu_and_intl():
    expanded = expand_profile(load_profile("mfsa-fca-casp", _taxonomy(), _activities()), _taxonomy(), _activities())
    assert {"eu", "mt", "gb", "intl"} <= expanded.jurisdiction_ids
    assert "mica" in expanded.instrument_ids


def test_load_profile_rejects_unknown_jurisdiction(tmp_path):
    bad = tmp_path / "p.yaml"
    bad.write_text("name: bad\njurisdictions: [narnia]\n")
    with pytest.raises(ProfileError):
        load_profile(str(bad), _taxonomy(), _activities())


def test_load_profile_rejects_unknown_activity(tmp_path):
    bad = tmp_path / "p.yaml"
    bad.write_text("name: bad\nactivities: [not-a-real-activity]\n")
    with pytest.raises(ProfileError):
        load_profile(str(bad), _taxonomy(), _activities())


def test_load_profile_rejects_unknown_instrument(tmp_path):
    bad = tmp_path / "p.yaml"
    bad.write_text("name: bad\ninstruments: [not-a-real-instrument]\n")
    with pytest.raises(ProfileError):
        load_profile(str(bad), _taxonomy(), _activities())


def test_load_profile_rejects_unknown_exclude_instrument(tmp_path):
    bad = tmp_path / "p.yaml"
    bad.write_text("name: bad\nexclude_instruments: [not-a-real-instrument]\n")
    with pytest.raises(ProfileError):
        load_profile(str(bad), _taxonomy(), _activities())


def test_load_profile_defaults_include_unclassified_true(tmp_path):
    p = tmp_path / "p.yaml"
    p.write_text("name: minimal\n")
    profile = load_profile(str(p), _taxonomy(), _activities())
    assert profile["include_unclassified"] is True


def test_load_profile_by_literal_path(tmp_path):
    p = tmp_path / "custom.yaml"
    p.write_text("name: custom\njurisdictions: [fr]\n")
    profile = load_profile(str(p), _taxonomy(), _activities())
    assert profile["name"] == "custom"
    assert profile["jurisdictions"] == ["fr"]


def test_expand_profile_jurisdiction_ancestor_union():
    taxonomy = _taxonomy()
    profile = load_profile("uk-equities-dealer", taxonomy, _activities())
    expanded = expand_profile(profile, taxonomy, _activities())
    # Neither entry contributes ancestors: gb has no parents (not an EU
    # member) and intl is a deliberate standalone root with no edges at all
    # (#47), so the set is exactly what the profile names.
    assert expanded.jurisdiction_ids == {"gb", "intl"}


def test_expand_profile_jurisdiction_ancestor_union_for_member_state(tmp_path):
    taxonomy = _taxonomy()
    activities = _activities()
    p = tmp_path / "p.yaml"
    p.write_text("name: p\njurisdictions: [fr]\n")
    expanded = expand_profile(load_profile(str(p), taxonomy, activities), taxonomy, activities)
    # fr's parent is eu - selecting fr also selects its ancestor eu.
    assert expanded.jurisdiction_ids == {"fr", "eu"}


def test_shipped_profiles_cover_the_eu_wide_bodies_not_the_member_states():
    taxonomy = _taxonomy()
    activities = _activities()
    for name in ("eu-casp", "eu-bank", "eu-emi"):
        ids = expand_profile(load_profile(name, taxonomy, activities), taxonomy, activities).jurisdiction_ids
        assert ids == {"eu", "intl"}
    mfsa = expand_profile(load_profile("mfsa-fca-casp", taxonomy, activities), taxonomy, activities)
    assert mfsa.jurisdiction_ids == {"mt", "eu", "gb", "intl"}   # Malta, the UK, EU-level; no other member state


def _expand_text(tmp_path, jurisdictions):
    taxonomy, activities = _taxonomy(), _activities()
    p = tmp_path / "p.yaml"
    p.write_text(f"name: p\njurisdictions: {jurisdictions}\n")
    return expand_profile(load_profile(str(p), taxonomy, activities), taxonomy, activities), p


def test_a_country_brings_its_ancestors_and_star_means_no_restriction(tmp_path):
    assert _expand_text(tmp_path, "[se]")[0].jurisdiction_ids == {"se", "eu"}
    assert _expand_text(tmp_path, "[se, gb]")[0].jurisdiction_ids == {"se", "eu", "gb"}
    assert _expand_text(tmp_path, "['*']")[0].jurisdiction_ids == set()


def test_profile_jurisdiction_errors_name_the_file_and_entry_with_suggestions(tmp_path):
    taxonomy, activities = _taxonomy(), _activities()
    p = tmp_path / "bad.yaml"
    p.write_text("name: bad\njurisdictions: [se, sweeden, 'eu/*']\n")
    with pytest.raises(ProfileError) as exc:
        load_profile(str(p), taxonomy, activities)
    text = str(exc.value)
    assert f"{p}, jurisdictions entry 2" in text and "did you mean `se`" in text
    assert "jurisdictions entry 3" in text and "`/*` form no longer exists" in text


def test_expand_profile_plain_jurisdiction_does_not_add_descendants(tmp_path):
    taxonomy = _taxonomy()
    activities = _activities()
    p = tmp_path / "p.yaml"
    p.write_text("name: p\njurisdictions: [eu]\n")
    expanded = expand_profile(load_profile(str(p), taxonomy, activities), taxonomy, activities)
    assert expanded.jurisdiction_ids == {"eu"}  # no member states


def test_expand_profile_instrument_union_of_activities_and_explicit(tmp_path):
    taxonomy = _taxonomy()
    activities = _activities()
    p = tmp_path / "p.yaml"
    p.write_text("name: p\nactivities: [casp]\ninstruments: [uk_fsma]\n")
    expanded = expand_profile(load_profile(str(p), taxonomy, activities), taxonomy, activities)
    assert "mica" in expanded.instrument_ids  # from the casp activity
    assert "uk_fsma" in expanded.instrument_ids  # explicit addition


def test_expand_profile_exclude_instruments_removed_from_the_set():
    taxonomy = _taxonomy()
    activities = _activities()
    profile = load_profile("uk-equities-dealer", taxonomy, activities)
    expanded = expand_profile(profile, taxonomy, activities)
    # §5.2's hard exclude is applied during expansion, so the excluded id is
    # simply absent from the one instrument set - there is no second copy of
    # the exclusion for a query to re-apply.
    assert "mica" not in expanded.instrument_ids
    assert not hasattr(expanded, "exclude_instrument_ids")
    assert "mifid2" in expanded.instrument_ids  # not excluded, still present


def test_expand_profile_include_unclassified_true_branch(tmp_path):
    taxonomy = _taxonomy()
    activities = _activities()
    p = tmp_path / "p.yaml"
    p.write_text("name: p\ninclude_unclassified: true\n")
    expanded = expand_profile(load_profile(str(p), taxonomy, activities), taxonomy, activities)
    assert expanded.include_unclassified is True


def test_expand_profile_include_unclassified_false_branch(tmp_path):
    taxonomy = _taxonomy()
    activities = _activities()
    p = tmp_path / "p.yaml"
    p.write_text("name: p\ninclude_unclassified: false\n")
    expanded = expand_profile(load_profile(str(p), taxonomy, activities), taxonomy, activities)
    assert expanded.include_unclassified is False
