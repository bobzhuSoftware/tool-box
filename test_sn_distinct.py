"""Distinct count of a ServiceNow link: ^GROUPBY<field> in the query (pure logic, no browser)."""
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import sn_query
from app.routers.servicenow import links
from app.routers.servicenow.links import SnDistinctRequest, set_link_distinct

# The worker re-wraps sys.stdout when imported; keep the wrapper alive (closing it would close pytest's capture).
_stdout = sys.stdout
import servicenow_worker as worker  # noqa: E402

_wrapper = sys.stdout
sys.stdout = _stdout

HOST = "servicecentral.dsv.com"
SIMPLE = f"https://{HOST}/x/dsva2/enterprise-integrations/simplelist/x_task/params/list-title/WIP/query/state%3D1%5Ephase%3D2"
CLASSIC = sn_query.build_url("classic", HOST, "x_task", "state=1^phase=2")


def test_split_group_by_takes_the_field_out_of_the_query():
    assert sn_query.split_group_by("state=1^GROUPBYedi_case^phase=2") == ("state=1^phase=2", "edi_case")
    assert sn_query.split_group_by("state=1^ORDERBYnumber") == ("state=1^ORDERBYnumber", "")
    assert sn_query.split_group_by("GROUPBYedi_case") == ("", "edi_case")


@pytest.mark.parametrize("url", [SIMPLE, CLASSIC])
def test_set_group_by_round_trips_and_keeps_the_conditions(url):
    new = sn_query.set_group_by(url, "edi_case")
    info = sn_query.parse_list_url(new)
    assert info["group_by"] == "edi_case"
    assert sn_query.split_group_by(info["query"])[0] == "state=1^phase=2"
    assert info["table"] == "x_task"
    # Setting it again replaces it, and an empty field removes it.
    assert sn_query.parse_list_url(sn_query.set_group_by(new, "number"))["group_by"] == "number"
    back = sn_query.parse_list_url(sn_query.set_group_by(new, ""))
    assert back["group_by"] == "" and back["query"] == "state=1^phase=2"


def test_set_group_by_keeps_the_title_of_a_simplelist_link():
    assert "/list-title/WIP/" in sn_query.set_group_by(SIMPLE, "edi_case")


def test_set_group_by_rejects_bad_fields_and_unparsable_links():
    assert sn_query.set_group_by(SIMPLE, "a^b") == ""
    assert sn_query.set_group_by(f"https://{HOST}/x/dsva2/app/list/params/list-id/abc/tiny-id/xyz", "edi_case") == ""


def test_distinct_endpoint_rewrites_or_rejects():
    res = set_link_distinct(SnDistinctRequest(url=SIMPLE, field="edi_case"), user=None)
    assert res.field == "edi_case" and sn_query.parse_list_url(res.url)["group_by"] == "edi_case"
    with pytest.raises(HTTPException):
        set_link_distinct(SnDistinctRequest(url="https://example.com/x", field="edi_case"), user=None)
    with pytest.raises(HTTPException):
        set_link_distinct(SnDistinctRequest(url=SIMPLE, field="Bad Field"), user=None)


def test_stats_args_move_the_group_by_out_of_the_query():
    info = sn_query.parse_list_url(sn_query.set_group_by(SIMPLE, "edi_case"))
    args = worker._stats_args(info, "tok")
    assert args["query"] == "state=1^phase=2" and args["groupBy"] == "edi_case"
    assert worker._stats_args(info, "tok", group_by="")["groupBy"] == ""


def test_stats_count_is_the_number_of_non_empty_groups():
    grouped = (
        '{"result":[{"stats":{"count":"3"},"groupby_fields":[{"field":"edi_case","value":"a"}]},'
        '{"stats":{"count":"1"},"groupby_fields":[{"field":"edi_case","value":"b"}]},'
        '{"stats":{"count":"4"},"groupby_fields":[{"field":"edi_case","value":""}]}]}'
    )
    assert worker._stats_count(grouped, "edi_case") == 2
    assert worker._stats_count('{"result":[]}', "edi_case") == 0
    assert worker._stats_count('{"result":{"stats":{"count":"8"}}}', "") == 8


GROUP = "GROUPBYedi_case"


def test_group_by_is_a_condition_of_its_own():
    assert sn_query.split_query(f"ORDERBYsys_created_on^state=1^{GROUP}") == (["state=1", GROUP], "")
    assert sn_query.is_valid_unit(GROUP) and not sn_query.is_valid_unit(f"state=1^OR{GROUP}")
    assert sn_query.describe(GROUP) == {"field": "edi_case", "op": "GROUPBY", "value": ""}
    assert sn_query.label_for(GROUP) == "按 edi_case 去重计数"
    shown = sn_query.label_for(GROUP, None, {"fields": {"edi_case": "EDI Case"}, "values": {}})
    assert shown == "按 EDI Case 去重计数"


def test_the_label_of_a_group_by_field_gets_read():
    targets = sn_query.name_targets(["state=1", GROUP])
    assert targets == {"state": ["1"], "edi_case": []}
    assert sn_query.missing_targets(targets, {"fields": {"state": "State"}, "values": {"state": {"1": "New"}}}) == {"edi_case": []}


def test_a_link_that_only_groups_can_be_imported():
    url = sn_query.build_url("simplelist", HOST, "x_task", f"ORDERBYsys_created_on^{GROUP}", "临时列表")
    item, info = links._inspect_import_url(url, set(), {})
    assert item.ok and [c.raw for c in item.conditions] == [GROUP] and info["table"] == "x_task"
    plain = sn_query.build_url("simplelist", HOST, "x_task", "ORDERBYsys_created_on", "临时列表")
    assert not links._inspect_import_url(plain, set(), {})[0].ok


def _build(monkeypatch, conditions):
    monkeypatch.setattr(links, "get_links", lambda user: links.SnLinks())
    monkeypatch.setattr(links, "_sync_library", lambda *a: [])
    monkeypatch.setattr(links, "_load_origins", lambda uid: {"x_task": {"host": HOST, "app_path": ""}})
    req = links.SnBuildRequest(table="x_task", conditions=conditions, format="simplelist")
    return links.build_link(req, user=SimpleNamespace(id="u"))


def test_build_link_puts_the_group_by_last_and_allows_one(monkeypatch):
    res = _build(monkeypatch, [GROUP, "state=1"])
    info = sn_query.parse_list_url(res.url)
    assert info["query"] == f"state=1^{GROUP}" and info["group_by"] == "edi_case"
    with pytest.raises(HTTPException):
        _build(monkeypatch, [GROUP, "GROUPBYnumber"])
