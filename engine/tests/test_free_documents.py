"""The two routes that read a whole document are free, with a daily limit.

/check and /attest-delivery run a language model step, so the hosted engine
does not sell them (config.X402_PRICES_USD). It counts them per address and UTC
day instead; an engine without a receiving address counts nothing.
"""
import os

os.environ["GROUNDCHECK_SEARCH_BACKEND"] = "stub"  # before app import

import pytest
from fastapi.testclient import TestClient

from groundcheck_engine import app as app_mod
from groundcheck_engine import config, funnel, mcp_http, x402

TEXT = "The Eiffel Tower is located in Paris and was completed in 1889."
DOCUMENTS = [("/check", {"text": TEXT, "max_claims": 1}),
             ("/attest-delivery", {"service": "vendor", "response_text": TEXT})]


@pytest.fixture()
def hosted(monkeypatch):
    monkeypatch.setenv("GROUNDCHECK_X402_PAY_TO", "0x000000000000000000000000000000000000dEaD")
    monkeypatch.setenv("GROUNDCHECK_X402_NETWORK", "base")
    monkeypatch.setattr(config, "FREE_DOCUMENTS_PER_DAY", 2)
    app_mod._documents_used.clear()
    app_mod._free_used.clear()
    app_mod._hits.clear()
    funnel.reset()
    return TestClient(app_mod.app)


def _call(client, name, arguments, msg_id=1):
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}


def test_only_the_rule_based_routes_have_a_price():
    assert set(config.X402_PRICES_USD) == {"/extract", "/resolve"}
    assert config.DOCUMENT_PATHS == ("/check", "/attest-delivery")


def test_an_operator_can_still_set_a_price(monkeypatch):
    import importlib
    monkeypatch.setenv("GROUNDCHECK_X402_PRICE_CHECK", "0.02")
    try:
        assert importlib.reload(config).X402_PRICES_USD["/check"] == 0.02
    finally:
        monkeypatch.delenv("GROUNDCHECK_X402_PRICE_CHECK")
        importlib.reload(config)
    assert "/check" not in config.X402_PRICES_USD


def test_both_routes_answer_without_payment_until_the_limit(hosted):
    left = []
    for path, body in DOCUMENTS:
        r = hosted.post(path, json=body)
        assert r.status_code == 200, (path, r.text)
        left.append(r.headers["X-Groundcheck-Free-Remaining"])
    assert left == ["1", "0"]                      # one count over the two routes
    for path, body in DOCUMENTS:
        r = hosted.post(path, json=body)
        assert r.status_code == 429, path
        assert "accepts" not in r.json() and "00:00 UTC" in r.json()["error"]
        assert 0 < int(r.headers["Retry-After"]) <= 86400
    by_path = funnel.summary()["by_path"]
    assert by_path["/check:free"] == 1 and by_path["/check:limit"] == 1
    # another address has its own number, and a single claim stays free
    assert hosted.post("/check", json=DOCUMENTS[0][1],
                       headers={"X-Forwarded-For": "198.51.100.7"}).status_code == 200
    assert hosted.post("/verify", json={"claim": TEXT}).status_code == 200


def test_a_new_day_opens_the_count_again(hosted, monkeypatch):
    path, body = DOCUMENTS[0]
    codes = [hosted.post(path, json=body).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    now = app_mod.time.time()
    monkeypatch.setattr(app_mod.time, "time", lambda: now + 86400)
    assert hosted.post(path, json=body).status_code == 200


def test_the_tools_share_the_count_and_say_why_they_stop(hosted):
    batch = [_call(hosted, "check_citations", {"text": TEXT, "max_claims": 1}, 1),
             _call(hosted, "attest_delivery", {"service": "v", "response_text": TEXT}, 2),
             _call(hosted, "check_citations", {"text": TEXT, "max_claims": 1}, 3),
             _call(hosted, "verify_claim", {"claim": TEXT}, 4)]
    r = hosted.post("/mcp", json=batch)
    assert r.status_code == 200
    got = {m["id"]: m["result"] for m in r.json()}
    assert [got[i]["isError"] for i in (1, 2, 3, 4)] == [False, False, True, False]
    assert "00:00 UTC" in got[3]["content"][0]["text"] and "structuredContent" not in got[3]
    assert funnel.summary()["by_path"]["mcp:/check:limit"] == 1


def test_a_priced_tool_in_the_same_body_still_shows_its_offer(hosted, monkeypatch):
    monkeypatch.setattr(config, "X402_FREE_PER_DAY", 0)
    r = hosted.post("/mcp", json=[
        _call(hosted, "check_citations", {"text": TEXT, "max_claims": 1}, 1),
        _call(hosted, "extract_claims", {"text": TEXT}, 2)])
    got = {m["id"]: m["result"] for m in r.json()}
    assert got[1]["isError"] is False
    assert got[2]["structuredContent"]["error"] == "payment_required"


def test_a_probe_finds_no_offer_and_the_lists_name_no_price(hosted):
    app_mod.app.openapi_schema = None
    schema = hosted.get("/openapi.json").json()
    manifest = hosted.get("/.well-known/x402").json()
    assert {r["path"] for r in manifest["resources"]} == {"/extract", "/resolve"}
    assert manifest["freeWithDailyLimit"] == {"paths": ["/check", "/attest-delivery"],
                                             "documentsPerAddressPerDay": 2}
    assert set(hosted.get("/mcp").json()["paid_tools"]) == {"extract_claims", "resolve_instrument"}
    tools = hosted.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    for tool in tools.json()["result"]["tools"]:
        assert ("_meta" in tool) == (tool["name"] in ("extract_claims", "resolve_instrument"))
    for path, _ in DOCUMENTS:
        assert hosted.get(path).status_code == 405, path
        assert schema["paths"][path]["post"]["security"] == []
        assert "402" not in schema["paths"][path]["post"]["responses"]


def test_your_own_engine_has_no_limit(hosted, monkeypatch):
    monkeypatch.delenv("GROUNDCHECK_X402_PAY_TO")
    path, body = DOCUMENTS[0]
    r = [hosted.post(path, json=body) for _ in range(4)]
    assert [x.status_code for x in r] == [200] * 4
    assert "X-Groundcheck-Free-Remaining" not in r[0].headers


def test_no_tool_text_promises_what_the_answer_does_not_hold():
    """resolve_instrument carries provenance, no signed receipt (models.ResolveResult)."""
    from groundcheck_engine.models import ResolveResult
    text = {t["name"]: t["description"] for t in mcp_http.TOOLS}
    assert "attestation" not in ResolveResult.model_fields
    assert "receipt" not in text["resolve_instrument"]
    for name in ("check_citations", "attest_delivery"):
        assert "Paid per call" not in text[name] and "daily limit" in text[name], name
    assert x402.price_usd("/check") is None
