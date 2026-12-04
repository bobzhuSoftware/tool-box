"""Customer exclusion matching and the exclusions settings (pure logic, no database)."""
from datetime import datetime, timedelta, timezone

from app.core import sn_exclusions as ex
from app.routers.servicenow.exclusions import SnExclusions, SnOverride, _clean


def _customer_hit(short_description: str, terms: list[str]):
    return ex.classify([{"number": "N", "short_description": short_description}], terms)[0]


def test_customer_is_second_underscore_part():
    assert ex.customer_of("EDIC0010363_LENOVO_EDI Adjustment_Air & Sea IT_APAC") == "LENOVO"
    assert ex.customer_of("EDIC0010399_Litens Aftermarket N.A., Inc._Public API Integration") == "Litens Aftermarket N.A., Inc."
    assert ex.customer_of("no separator") is None


def test_long_names_match_anywhere_ignoring_case():
    item = _customer_hit("EDIC1_ACME lenovo Group_EDI Adjustment_Air & Sea IT_APAC", ["Lenovo"])
    assert item["excluded"] and item["matched"] == "Lenovo" and item["customer"] == "ACME lenovo Group"
    assert _customer_hit("EDIC1_LENOVO_EDI", ["lenovo"])["excluded"]
    assert _customer_hit("EDIC1_Applied  Materials Inc_EDI", ["Applied materials"])["excluded"]


def test_short_names_need_a_whole_word():
    terms = ["Acer", "HP", "Dell"]
    assert not _customer_hit("EDIC1_Pacer Logistics_EDI", terms)["excluded"]
    assert not _customer_hit("EDIC1_CHPOST_EDI", terms)["excluded"]
    assert _customer_hit("EDIC1_HP Inc._EDI", terms)["excluded"]
    assert _customer_hit("EDIC1_dell-emc_EDI", terms)["excluded"]
    assert _customer_hit("EDIC1_ACER_EDI", terms)["excluded"]


def test_only_the_customer_part_counts():
    assert not _customer_hit("EDIC1_SomeCustomer_Lenovo Adjustment_Air & Sea IT", ["Lenovo"])["excluded"]
    # No second part: kept, nothing to match.
    item = _customer_hit("Lenovo ticket", ["Lenovo"])
    assert not item["excluded"] and item["customer"] is None


def test_clean_terms_trims_and_dedupes():
    assert ex.clean_terms([" Lenovo ", "LENOVO", "", "  ", "Applied   materials"]) == ["Lenovo", "Applied materials"]


def test_default_terms_cover_both_account_lists():
    names = {t.lower() for t in ex.DEFAULT_TERMS}
    assert {"aws", "texas instruments", "lenovo", "td synnex"} <= names and len(names) == 39


def test_overrides_are_stamped_deduped_and_expire():
    old = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    cfg = _clean(SnExclusions(terms=["Lenovo"], overrides=[
        SnOverride(number="EDIC1", action="keep"),
        SnOverride(number="EDIC1", action="exclude"),
        SnOverride(number="EDIC2", action="keep", at=old),
        SnOverride(number=" ", action="keep"),
    ]))
    assert [(o.number, o.action) for o in cfg.overrides] == [("EDIC1", "exclude")]
    assert cfg.overrides[0].at
