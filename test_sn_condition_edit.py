"""Editing an OR group of a ServiceNow condition: term helpers, link rewriting and the replace endpoint."""
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import sn_query
from app.routers.servicenow import common, links
from app.routers.servicenow.links import SnLibraryReplace

A, B, C = "assigned_to=aaa", "assigned_to=bbb", "assigned_to=ccc"
GROUP = f"{A}^OR{B}"
SIMPLE = "https://dsv.service-now.com/x/app/simplelist/x_case/params/list-title/Mine/query/"
CLASSIC = "https://dsv.service-now.com/now/nav/ui/classic/params/target/"


def simple_url(query: str) -> str:
    return SIMPLE + sn_query.quote(query, safe="!()")


def test_terms_round_trip():
    assert sn_query.unit_terms(f"{A}^OR{B}^OR{C}") == [A, B, C]
    assert sn_query.join_terms([B, C]) == f"{B}^OR{C}"
    assert sn_query.join_terms([A]) == A


def test_term_labels_use_cached_names():
    display = {"fields": {"assigned_to": "Assigned to"}, "values": {"assigned_to": {"aaa": "Lu Han"}}}
    labels = sn_query.term_labels(GROUP, display)
    assert labels[0] == {"raw": A, "field": "assigned_to", "label": "Assigned to = Lu Han"}
    assert labels[1]["raw"] == B and labels[1]["label"] == "Assigned to = bbb"


def test_replace_unit_keeps_the_rest_of_a_simplelist_link():
    url = simple_url(f"state!=1000^{GROUP}^ORDERBYnumber")
    new = sn_query.replace_unit(url, GROUP, f"{GROUP}^OR{C}")
    assert new == simple_url(f"state!=1000^{GROUP}^OR{C}^ORDERBYnumber")
    assert new.startswith(SIMPLE)
    assert sn_query.parse_list_url(new)["table"] == "x_case"


def test_replace_unit_drops_a_duplicate_and_ignores_missing_or_unsupported():
    url = simple_url(f"{A}^{GROUP}")
    assert sn_query.parse_list_url(sn_query.replace_unit(url, GROUP, A))["query"] == A
    assert sn_query.replace_unit(url, "other=1", A) == ""
    assert sn_query.replace_unit(simple_url(f"{GROUP}^NQ{A}"), GROUP, A) == ""


def test_replace_unit_rebuilds_a_classic_link():
    inner = f"x_case_list.do?sysparm_query={sn_query.quote(GROUP, safe='')}&sysparm_first_row=1&sysparm_view="
    url = CLASSIC + sn_query.quote(inner, safe="")
    new = sn_query.replace_unit(url, GROUP, B)
    assert sn_query.parse_list_url(new)["query"] == B


@pytest.fixture
def store(monkeypatch):
    data: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(common, "_get_user_setting", lambda uid, key: data.get((uid, key)))
    monkeypatch.setattr(links, "_set_user_setting", lambda uid, key, value: data.__setitem__((uid, key), value))
    return data


def seed(store, link_queries: dict[str, str], library=()):
    store[("u", common._LINKS_KEY)] = json.dumps(
        {"links": [{"id": i, "name": f"L{i}", "url": simple_url(q)} for i, q in link_queries.items()]}
    )
    store[("u", common._CONDITION_LIBRARY_KEY)] = json.dumps(list(library))
    store[("u", common._CONDITION_TABLES_KEY)] = json.dumps({"x_case": {"host": "dsv.service-now.com", "app_path": "/x/app"}})


USER = SimpleNamespace(id="u")


def replace(**kw):
    return links.replace_library_condition(SnLibraryReplace(table="x_case", **kw), USER)


def queries(store):
    return {l["id"]: sn_query.parse_list_url(l["url"])["query"] for l in json.loads(store[("u", common._LINKS_KEY)])["links"]}


def test_replace_rewrites_every_link_using_the_condition(store):
    seed(store, {"1": f"state!=1000^{GROUP}", "2": GROUP, "3": "state=1"})
    store[("u", common._CONDITION_NAMES_KEY)] = json.dumps({GROUP: "My group"})

    res = replace(raw=GROUP, new_raw=f"{GROUP}^OR{C}", note="n")

    assert res.links_updated == 2 and res.raw == f"{GROUP}^OR{C}"
    assert queries(store) == {"1": f"state!=1000^{GROUP}^OR{C}", "2": f"{GROUP}^OR{C}", "3": "state=1"}
    raws = {c.raw: c for c in res.library.conditions}
    assert GROUP not in raws
    assert raws[f"{GROUP}^OR{C}"].label == "My group" and raws[f"{GROUP}^OR{C}"].note == "n"
    assert [u.id for u in raws[f"{GROUP}^OR{C}"].used_by] == ["1", "2"]
    assert json.loads(store[("u", common._CONDITION_NAMES_KEY)]) == {f"{GROUP}^OR{C}": "My group"}


def test_replace_an_unused_manual_condition_only_changes_the_library(store):
    seed(store, {"1": "state=1"}, [{"table": "x_case", "raw": GROUP, "source": "import"}])
    res = replace(raw=GROUP, new_raw=B)
    assert res.links_updated == 0 and queries(store) == {"1": "state=1"}
    entry = next(c for c in res.library.conditions if c.raw == B)
    assert entry.source == "import"
    assert all(c.raw != GROUP for c in res.library.conditions)


def test_copy_keeps_the_original_and_its_links(store):
    seed(store, {"1": GROUP})
    res = replace(raw=GROUP, new_raw=A, mode="copy", name="Only A")
    assert queries(store) == {"1": GROUP}
    by_raw = {c.raw: c for c in res.library.conditions}
    assert by_raw[A].source == "manual" and by_raw[A].label == "Only A" and GROUP in by_raw
    with pytest.raises(HTTPException) as e:
        replace(raw=GROUP, new_raw=A, mode="copy")
    assert e.value.status_code == 400


def test_replace_merges_into_an_existing_condition(store):
    seed(store, {"1": GROUP}, [{"table": "x_case", "raw": B, "source": "manual"}])
    res = replace(raw=GROUP, new_raw=B)
    assert queries(store) == {"1": B}
    assert [c.raw for c in res.library.conditions] == [B]


def test_replace_rejects_bad_input_without_saving(store):
    seed(store, {"1": GROUP})
    before = dict(store)
    for kwargs in ({"new_raw": GROUP}, {"new_raw": "^ORa=1"}, {"new_raw": ""}):
        with pytest.raises(HTTPException) as e:
            replace(raw=GROUP, **kwargs)
        assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        replace(raw="missing=1", new_raw=A)
    assert e.value.status_code == 404
    assert queries(store) == {"1": GROUP}
    assert store[("u", common._LINKS_KEY)] == before[("u", common._LINKS_KEY)]


def test_value_options_list_known_names_only(store):
    store[("u", common._VALUE_NAMES_KEY)] = json.dumps(
        {"x_case": {"fields": {}, "values": {"assigned_to": {"b": "Bob", "a": "alice", "c": ""}}}}
    )
    res = links.get_value_options(table="x_case", field="assigned_to", user=USER)
    assert [(o.value, o.name) for o in res.options] == [("a", "alice"), ("b", "Bob")]
