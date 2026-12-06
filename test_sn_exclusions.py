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


GOOGLE = ["Alphabet (Google) | @flagship"]


def test_entry_lines_keep_aliases_and_category():
    assert ex.clean_terms(["Cisco  | cisco systems |@Flagship", "CISCO"]) == ["Cisco | cisco systems | @flagship"]
    assert ex.parse_entry("Acer\tstrategic", bare_category=True) == ex.Entry("Acer", (), "strategic")


def test_derived_aliases_catch_other_spellings():
    assert _customer_hit("EDIC1_Google LLC_EDI", GOOGLE)["confidence"] == "high"
    assert _customer_hit("EDIC1_Alphabet Inc_EDI", GOOGLE)["matched"] == "Alphabet (Google)"
    foxconn = ["Hon Hai Precision Ind.Comp. (FOXCONN)"]
    assert _customer_hit("EDIC1_Foxconn Interconnect_EDI", foxconn)["excluded"]
    assert _customer_hit("EDIC1_Hon Hai Precision Ind. Co., Ltd._EDI", foxconn)["excluded"]
    assert _customer_hit("EDIC1_TSMC_EDI", ["Taiwan Semiconductor Manufacturing Company limited"])["excluded"]
    assert _customer_hit("EDIC1_HPE_EDI", ["HPI/HPE"])["excluded"]


def test_misspelt_or_reordered_names_are_excluded_for_review():
    item = _customer_hit("EDIC1_Ericsoon AB_EDI", ["Telefon AB (ERICSSON)"])
    assert item["excluded"] and item["confidence"] == "review"
    assert _customer_hit("EDIC1_Instruments Texas_EDI", ["Texas Instruments"])["confidence"] == "review"
    assert _customer_hit("EDIC1_Global Foundry_EDI", ["Global Foundries"])["excluded"]


def test_one_shared_word_is_only_a_suspect():
    item = _customer_hit("EDIC1_Western Union_EDI", ["Western Digital"])
    assert not item["excluded"] and item["confidence"] == "suspect" and item["matched"] == "Western Digital"
    # a generic word alone says nothing
    assert _customer_hit("EDIC1_Digital Realty_EDI", ["Western Digital"])["confidence"] is None
    assert _customer_hit("EDIC1_Telefonica SA_EDI", ["Telefon AB (ERICSSON)"])["confidence"] is None


def test_diff_pairs_the_same_customer_under_different_names():
    current = ["Google", "Hon Hai Precision Industry", "HP", "Kia Corporation", "Seico Epson Corporation"]
    new = "customer\tcategory\nAlphabet (Google)\tfocus\nHon Hai Precision Ind.Comp. (FOXCONN)\tstrategic\n" \
          "HPI/HPE\tstrategic\nSeiko Epson Corp.\tstrategic\nSiltronic\tstrategic\n"
    diff = ex.diff_lists(current, new)
    assert {(m["current"], m["new"]) for m in diff["matched"]} == {
        ("Google", "Alphabet (Google)"), ("Hon Hai Precision Industry", "Hon Hai Precision Ind.Comp. (FOXCONN)"),
        ("HP", "HPI/HPE"), ("Seico Epson Corporation", "Seiko Epson Corp."),
    }
    assert [a["name"] for a in diff["added"]] == ["Siltronic"] and diff["added"][0]["category"] == "strategic"
    assert [r["name"] for r in diff["removed"]] == ["Kia Corporation"]
    merged = {m["new"]: m["entry"] for m in diff["matched"]}
    assert merged["HPI/HPE"] == {"name": "HPI/HPE", "aliases": ["HP"], "category": "strategic"}
    # the old name stays usable as an alias
    assert _customer_hit("EDIC1_HP Inc_EDI", [merged["HPI/HPE"]])["excluded"]


def test_add_alias_teaches_a_new_writing():
    entries = ex.add_alias(["Western Digital | @strategic"], "western digital", "WDC")
    assert entries == [ex.Entry("Western Digital", ("WDC",), "strategic")]
    assert _customer_hit("EDIC1_WDC_EDI", entries)["confidence"] == "high"


def test_analysis_lists_derived_aliases_and_warnings():
    entries = [
        {"name": "Alphabet (Google)", "aliases": [], "category": "focus"},
        {"name": "Western Digital", "aliases": ["Digital"], "category": ""},
        {"name": "Google", "aliases": [], "category": ""},
    ]
    google, wd, dup = ex.analyze(entries)
    assert {a["text"] for a in google["auto_aliases"]} == {"alphabet", "google"}
    assert all(a["why"] for a in google["auto_aliases"])
    assert any("Google" in w and "同时指向" in w for w in google["warnings"])
    assert any("太通用" in w for w in wd["warnings"])
    assert any("同时指向" in w for w in dup["warnings"])


def test_legacy_text_lines_become_entries():
    from app.routers.servicenow.exclusions import _migrate
    cfg = _migrate(SnExclusions(terms=["Google | Alphabet | @focus", "Acer"], previous_terms=["Lenovo"]))
    assert [(e.name, e.aliases, e.category) for e in cfg.entries] == [("Google", ["Alphabet"], "focus"), ("Acer", [], "")]
    assert [e.name for e in cfg.previous_entries] == ["Lenovo"] and cfg.terms == []


def test_view_returns_the_analysis_of_each_saved_entry():
    from app.routers.servicenow.exclusions import _view
    view = _view(_clean(SnExclusions(terms=["Alphabet (Google) | @focus", "Acer", "Apple"])))
    assert [e["name"] for e in view["entries"]] == ["Alphabet (Google)", "Acer", "Apple"]
    assert {a["text"] for a in view["analysis"][0]["auto_aliases"]} == {"alphabet", "google"}
    assert all(not a["warnings"] for a in view["analysis"]) and "terms" not in view