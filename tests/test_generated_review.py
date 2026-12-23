"""Review rules for the generated tools: withheld fields, paging, write-once, classes, descriptions."""
import json
import re

import httpx
import pytest

from clio_mcp.api_client import ClioClient, ClioCredentials, ClioError, SpecClient
from clio_mcp.tools import generated as G
from clio_mcp.tools import generated_page as GP
from clio_mcp.tools.generated_ops import OPS

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # pragma: no cover
    from fastmcp import FastMCP

BY = {o["name"]: o for o in OPS}
ALL = ("read", "restricted_read", "write", "high_risk")
# Registering all 330 tools per test is slow; the behaviour tests register just these.
USED = {"clio_contact_create", "clio_matter_update", "clio_task_create", "clio_contact_destroy", "clio_note_update",
        "clio_note_destroy", "clio_practice_area_index", "clio_practice_area_show", "clio_note_show", "clio_note_index", "clio_rate_table_timekeeper_index"}


class Net:
    def __init__(self, handler):
        self.requests, self.handler = [], handler

    def __call__(self, request):
        self.requests.append(request)
        return self.handler(request)


def make_app(handler, served=ALL):
    net = Net(handler)
    http = httpx.AsyncClient(transport=httpx.MockTransport(net))
    app = FastMCP("t")
    G.register(app, lambda: SpecClient(ClioClient(ClioCredentials(access_token="t"), http_client=http)),
               check_grant=lambda n: True, guard=GP.guard, shape=GP.shape, served=served, existing=set(BY) - USED)
    return app, net


async def call(app, name, args):
    res = await app.call_tool(name, args)
    content = res[0] if isinstance(res, tuple) else res
    return "\n".join(getattr(c, "text", str(c)) for c in content)


def test_class_counts_and_flags():
    assert G.UNTESTED is True
    assert G.SERVED == ("read", "restricted_read", "write", "high_risk")
    assert len(OPS) == 330
    assert not any(o["cls"] == "read" and o["method"] != "GET" for o in OPS)
    for short in ("task_index", "text_snippet_index", "custom_field_index", "matter_docket_index"):
        assert BY["clio_" + short]["cls"] == "restricted_read"


@pytest.mark.parametrize("key", [
    "hourly_rate", "hourlyRate", "billing-rate", "custom_field_values", "customFieldValues", "custom field", "total_cost",
    "price", "profit_margin", "budget", "created_url", "download_url", "external_link", "published_id", "report_access_key",
    "request_body", "automation_params", "uri_params", "command", "script", "trace", "log", "connection_string",
    "email", "emailAddress", "email_list", "attendee_email", "phone_number", "mobile", "username", "login", "api_token",
    "password", "note", "balance", "account_number"])
def test_withheld_keys_are_removed(key):
    out = json.loads(G.render({"data": [{"id": 1, key: "x", "nested": {key: "y", "ok": 2}}]}))
    row = out["data"][0]
    assert key not in row and key not in row["nested"] and row["nested"]["ok"] == 2


@pytest.mark.parametrize("key", ["cost_centre", "cost_center_id", "exchange_rate", "tax_rate", "name", "status"])
def test_kept_keys(key):
    assert key in json.loads(G.render({"data": [{key: "x"}]}))["data"][0]


def test_reads_offer_no_withheld_parameters():
    for o in OPS:
        if o["cls"] not in ("read", "restricted_read"):
            continue
        for p in o["params"]:
            if p["req"] or p["loc"] == "path":
                continue
            assert p["wire"] == "page_token" or not G.DROP_PATTERN.search(p["wire"]), (o["name"], p["wire"])
            assert not re.search(r"(^|_)rates?(_|$)", p["wire"]), (o["name"], p["wire"])


def test_descriptions_are_clean():
    for o in OPS:
        assert o["summary"].endswith("."), o["name"]
        assert "<br" not in o["summary"] and "Outlines the parameters" not in o["summary"], o["name"]
        assert o["summary"].strip(), o["name"]
    assert "not recoverable" in BY["clio_contact_destroy"]["summary"]
    assert "trash" in BY["clio_document_destroy"]["summary"]


async def test_new_tools_are_off_without_the_header_and_untested_marked():
    from mcp.server.fastmcp import FastMCP as F
    app = F("t")
    G.register(app, lambda: None, check_grant=lambda n: True, guard=GP.guard, shape=GP.shape)
    tools = {t.name: t for t in app._tool_manager.list_tools()}
    assert tools, "plain reads should be registered behind the switch"
    assert {o["cls"] for o in OPS if o["name"] in tools} == {"read", "restricted_read", "write", "high_risk"}
    for t in tools.values():
        assert t.meta["requiresExplicitGrant"] is True
        assert "[not yet tested with a live account]" in t.description


async def test_no_confirm_parameter_and_write_runs_once():
    app, net = make_app(lambda r: httpx.Response(201, json={"data": {"id": 5, "name": "x"}}))
    tool = app._tool_manager.get_tool("clio_contact_create")
    assert "confirm" not in tool.parameters["properties"]
    assert "body" in tool.parameters["required"]
    out = json.loads(await call(app, "clio_contact_create", {"body": {"data": {"name": "x"}}}))
    assert out["data"]["id"] == 5 and len(net.requests) == 1
    assert json.loads(net.requests[0].content) == {"data": {"name": "x"}}


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_write_5xx_is_unknown_and_not_retryable(status):
    app, net = make_app(lambda r: httpx.Response(status, json={"error": {"message": "boom"}}))
    err = json.loads(await call(app, "clio_matter_update", {"id": 1, "body": {"data": {}}}))["error"]
    assert len(net.requests) == 1
    assert err["retryable"] is False and "may have been made" in err["message"] and "Check the record" in err["message"]


async def test_write_429_is_not_executed_and_retryable_but_not_resent():
    app, net = make_app(lambda r: httpx.Response(429, headers={"Retry-After": "1"}, json={"error": {"message": "slow"}}))
    err = json.loads(await call(app, "clio_task_create", {"body": {"data": {}}}))["error"]
    assert len(net.requests) == 1
    assert err["retryable"] is True and err["message"].startswith("Not executed")


async def test_write_4xx_gives_the_vendor_reason():
    body = {"error": {"type": "ValidationError", "message": "Validation failed", "fields": {"name": ["can't be blank"]}}}
    app, net = make_app(lambda r: httpx.Response(422, json=body))
    err = json.loads(await call(app, "clio_contact_create", {"body": {"data": {}}}))["error"]
    assert "name can't be blank" in err["message"] and err["retryable"] is False
    assert "may have been made" not in err["message"]


async def test_write_timeout_is_unknown():
    def boom(request):
        raise httpx.ReadTimeout("slow", request=request)
    app, net = make_app(boom)
    err = json.loads(await call(app, "clio_contact_destroy", {"id": 3}))["error"]
    assert len(net.requests) == 1 and err["retryable"] is False and "may have been made" in err["message"]


@pytest.mark.parametrize("reply", [httpx.Response(200, content=b""), httpx.Response(302, headers={"Location": "https://elsewhere.test/x"})])
async def test_write_empty_or_redirect_is_unknown_and_not_followed(reply):
    app, net = make_app(lambda r: reply if r.url.host != "elsewhere.test" else httpx.Response(200, json={"hit": 1}))
    err = json.loads(await call(app, "clio_note_update", {"id": 1, "body": {"data": {}}}))["error"]
    assert len(net.requests) == 1 and err["retryable"] is False and "may have been made" in err["message"]


async def test_delete_204_is_ok():
    app, net = make_app(lambda r: httpx.Response(204))
    assert json.loads(await call(app, "clio_note_destroy", {"id": 1})) == {"ok": True}


async def test_read_retries_429_then_succeeds(monkeypatch):
    import asyncio

    async def fast(*a, **k):
        return None
    monkeypatch.setattr(asyncio, "sleep", fast)
    replies = iter([httpx.Response(429), httpx.Response(200, json={"data": [{"id": 1}]})])
    app, net = make_app(lambda r: next(replies))
    assert json.loads(await call(app, "clio_practice_area_index", {}))["data"] == [{"id": 1}]
    assert len(net.requests) == 2


async def test_list_defaults_to_50_and_returns_next_page_token():
    nxt = "https://app.clio.com/api/v4/practice_areas.json?limit=50&page_token=abc123"
    app, net = make_app(lambda r: httpx.Response(200, json={"data": [{"id": 1, "name": "a"}], "meta": {"paging": {"next": nxt}}}))
    out = json.loads(await call(app, "clio_practice_area_index", {"fields": "id,name"}))
    assert net.requests[0].url.params["limit"] == "50"
    assert out["result"]["next_page_token"] == "abc123"
    assert "page_token" in out["next_page"] and "next" not in json.dumps(out["result"]["meta"] if "meta" in out["result"] else {})
    await call(app, "clio_practice_area_index", {"page_token": "abc123", "limit": 10})
    assert net.requests[1].url.params["page_token"] == "abc123" and net.requests[1].url.params["limit"] == "10"


async def test_limit_above_50_is_refused_before_sending():
    app, net = make_app(lambda r: httpx.Response(200, json={}))
    err = json.loads(await call(app, "clio_practice_area_index", {"limit": 200}))["error"]
    assert err["code"] == "invalid_argument" and "50" in err["message"] and not net.requests


@pytest.mark.parametrize("param,value", [("fields", "id,hourly_rate"), ("fields", "id,customFieldValues{id}"),
                                          ("fields", "id,owner{email}")])
async def test_steering_cannot_name_withheld_fields(param, value):
    app, net = make_app(lambda r: httpx.Response(200, json={}))
    err = json.loads(await call(app, "clio_practice_area_index", {param: value}))["error"]
    assert err["code"] == "invalid_argument" and not net.requests


async def test_cut_rows_say_how_to_read_on():
    rows = [{"id": i} for i in range(80)]
    app, net = make_app(lambda r: httpx.Response(200, json={"data": rows}))
    out = json.loads(await call(app, "clio_practice_area_index", {}))
    assert "page_token" in out["next_page"]


async def test_withheld_fields_are_not_in_answers():
    app, net = make_app(lambda r: httpx.Response(200, json={"data": {"id": 1, "name": "n", "hourly_rate": 5, "custom_field_values": [1],
                                                                       "email": "a@b.c", "url": "https://x"}}))
    out = json.loads(await call(app, "clio_practice_area_show", {"id": 1}))
    assert out == {"data": {"id": 1, "name": "n"}}


def test_old_error_unchanged_for_reads():
    env = json.loads(ClioError(404, "nope").to_envelope())["error"]
    assert env["code"] == "not_found" and env["retryable"] is False


def test_order_choices_of_plain_reads_hide_withheld_fields():
    for o in OPS:
        if o["cls"] == "read":
            for p in o["params"]:
                for v in p.get("enum") or []:
                    assert not G.DROP_PATTERN.search(str(v).lstrip("+-").lower()), (o["name"], v)


def test_paged_reads_keep_page_token():
    assert all(any(p["wire"] == "page_token" for p in o["params"]) for o in OPS
               if o["cls"] == "read" and any(p["wire"] == "limit" for p in o["params"]))


def test_contact_detail_lists_are_not_served_and_values_are_withheld():
    assert {"clio_email_address_index", "clio_phone_number_index"} <= set(G.EXCLUDED)
    for key in ("address", "website", "signing_key"):
        assert G.DROP_PATTERN.search(key), key
    for o in OPS:
        for p in o["params"]:
            if o["cls"] in ("read", "restricted_read"):
                assert not re.search(r"\b(notes?|body)\b|balance", p["desc"] or "", re.I) or p["wire"] == "page_token" or p["req"] or p["loc"] == "path", (o["name"], p["wire"])


def test_order_enums_hide_withheld_fields_with_direction_suffix():
    for o in OPS:
        for p in o["params"]:
            for v in p.get("enum") or []:
                if isinstance(v, str) and o["cls"] in ("read", "restricted_read"):
                    assert not G.DROP_PATTERN.search(re.sub(r"\((asc|desc)\)$", "", v.lstrip("+-"))), (o["name"], v)


async def test_write_non_json_200_is_unknown_and_read_is_unchanged():
    html = httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>login</html>")
    app, net = make_app(lambda r: html)
    err = json.loads(await call(app, "clio_note_update", {"id": 1, "body": {"data": {}}}))["error"]
    assert len(net.requests) == 1 and err["retryable"] is False and "may have been made" in err["message"]
    client = ClioClient(ClioCredentials(access_token="t"), http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: html)))
    assert await client.get("practice_areas") == {"raw_response": "<html>login</html>"}


def test_required_and_path_parameters_are_never_filtered_out():
    by = {o["name"]: o for o in OPS}
    for name, wire in (("clio_note_show", "id"), ("clio_note_index", "type"), ("clio_rate_table_timekeeper_index", "rate_table_id")):
        assert any(p["wire"] == wire and p["req"] for p in by[name]["params"]), (name, wire)
    for o in OPS:
        names = {p["wire"] for p in o["params"]}
        assert all(m in names for m in re.findall(r"\{(\w+)\}", o["path"])), o["name"]


async def test_note_show_sends_its_id():
    app, net = make_app(lambda r: httpx.Response(200, json={"data": {"id": 5}}))
    await call(app, "clio_note_show", {"id": 5})
    assert "/notes/5.json" in str(net.requests[0].url) and "%7B" not in str(net.requests[0].url)


@pytest.mark.parametrize("key", ["total", "sub_total", "non_billable_total", "due", "amount_due", "paid", "pending", "credits_issued",
                                 "tax_sum", "interest", "payments", "profit", "write_off", "rate_card", "default_rate", "pay_rate", "addresses"])
def test_money_and_rate_keys_are_withheld(key):
    assert key not in json.loads(G.render({"data": [{key: 1, "id": 2}]}))["data"][0]


@pytest.mark.parametrize("key", ["due_at", "due_date", "quantity_in_hours", "city", "status"])
def test_dates_and_plain_keys_stay(key):
    assert key in json.loads(G.render({"data": [{key: "x"}]}))["data"][0]


@pytest.mark.parametrize("key", ["custom_rate", "billable_rate", "rate_per_hour", "totals", "unpaid", "owing", "wip"])
def test_more_rate_and_money_keys_are_withheld(key):
    assert key not in json.loads(G.render({"data": [{key: 1, "id": 2}]}))["data"][0]
