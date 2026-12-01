import json

import pytest
from fastapi.testclient import TestClient

from tollgate.app import create_app
from tollgate.gateway import BadTemplateInput, diff_outputs, render
from tollgate.providers import FakeProvider
from tollgate.store import Store

ADMIN = {"x-admin-key": "test-admin"}


class CountingProvider(FakeProvider):
    def __init__(self):
        self.calls = 0

    def complete(self, model, prompt, max_tokens):
        self.calls += 1
        return super().complete(model, prompt, max_tokens)


@pytest.fixture
def provider():
    return CountingProvider()


@pytest.fixture
def client(provider):
    return TestClient(create_app(store=Store(), provider=provider, admin_key="test-admin"))


def make_tenant(client, tenant_id="acme", budget=5.0):
    r = client.post("/admin/tenants", json={"id": tenant_id, "monthly_budget_usd": budget}, headers=ADMIN)
    assert r.status_code == 201
    return {"x-api-key": r.json()["api_key"]}


def add_prompt(client, template, model="fake-model", name="summarise"):
    r = client.post(f"/admin/prompts/{name}/versions", json={"template": template, "model": model}, headers=ADMIN)
    assert r.status_code == 201
    return r.json()["version"]


def complete(client, key, **body):
    return client.post(
        "/v1/complete", json={"prompt": "summarise", "variables": {"text": "hello world"}, **body}, headers=key
    )


def test_admin_routes_need_the_admin_key(client):
    assert (
        client.post(
            "/admin/tenants", json={"id": "x1", "monthly_budget_usd": 1}, headers={"x-admin-key": "nope"}
        ).status_code
        == 401
    )


def test_prompt_versions_increment(client):
    assert add_prompt(client, "v1: $text") == 1
    assert add_prompt(client, "v2: $text") == 2
    assert [p["version"] for p in client.get("/admin/prompts/summarise", headers=ADMIN).json()] == [1, 2]


def test_complete_records_tokens_and_cost(client):
    key = make_tenant(client)
    add_prompt(client, "Summarise: $text")
    body = complete(client, key).json()
    assert body["prompt_version"] == 1
    assert body["input_tokens"] > 0 and body["cost_usd"] > 0
    assert body["cached"] is False


def test_unknown_key_and_missing_variable(client):
    add_prompt(client, "Summarise: $text")
    assert complete(client, {"x-api-key": "bad"}).status_code == 401
    key = make_tenant(client)
    r = client.post("/v1/complete", json={"prompt": "summarise", "variables": {}}, headers=key)
    assert r.status_code == 422 and "text" in r.json()["detail"]


def test_identical_calls_hit_the_cache(client, provider):
    key = make_tenant(client)
    add_prompt(client, "Summarise: $text")
    complete(client, key)
    second = complete(client, key).json()
    assert second["cached"] is True and second["cost_usd"] == 0
    assert provider.calls == 1


def test_cache_is_isolated_per_tenant(client, provider):
    add_prompt(client, "Summarise: $text")
    complete(client, make_tenant(client, "acme"))
    other = complete(client, make_tenant(client, "globex")).json()
    assert other["cached"] is False
    assert provider.calls == 2


def test_budget_exhausted_returns_429(client):
    key = make_tenant(client, budget=0.000001)
    add_prompt(client, "Summarise: $text")
    assert complete(client, key).status_code == 200  # first call takes the tenant over budget
    r = complete(client, key, variables={"text": "something new"})
    assert r.status_code == 429 and "budget" in r.json()["detail"]


def test_replay_compares_prompt_versions(client):
    key = make_tenant(client)
    add_prompt(client, "Please write a careful, detailed and thorough summary of: $text")
    add_prompt(client, "Summarise: $text")
    original = complete(client, key, version=1).json()
    r = client.post(f"/v1/calls/{original['id']}/replay", json={"version": 2}, headers=key)
    assert r.status_code == 200
    body = r.json()
    assert body["original"]["prompt_version"] == 1 and body["replay"]["prompt_version"] == 2
    assert body["delta"]["input_tokens"]["change"] < 0  # the shorter prompt is cheaper
    assert body["output_diff"]["kind"] == "text" and not body["output_diff"]["identical"]


def test_tenants_cannot_replay_each_others_calls(client):
    add_prompt(client, "Summarise: $text")
    call_id = complete(client, make_tenant(client, "acme")).json()["id"]
    r = client.post(f"/v1/calls/{call_id}/replay", json={"version": 1}, headers=make_tenant(client, "globex"))
    assert r.status_code == 404


def test_ledger_breaks_down_by_prompt_version(client):
    key = make_tenant(client)
    add_prompt(client, "v1 $text")
    add_prompt(client, "v2 $text")
    complete(client, key, version=1)
    complete(client, key, version=2)
    complete(client, key, version=2)  # cache hit
    ledger = client.get("/v1/ledger", headers=key).json()
    assert ledger["month_to_date"]["calls"] == 3
    assert ledger["month_to_date"]["cache_hit_rate"] == pytest.approx(0.333)
    assert set(ledger["by_prompt_version"]) == {"summarise@v1", "summarise@v2"}
    assert client.get("/admin/ledger", headers=ADMIN).json()[0]["tenant"] == "acme"


def test_template_cannot_reach_python_attributes():
    with pytest.raises(BadTemplateInput):
        render("${x.__class__}", {"x": "1"})


def test_json_outputs_get_a_field_level_diff():
    before = json.dumps({"insured": "Acme Ltd", "tiv": 1200000, "city": "Leeds"})
    after = json.dumps({"insured": "Acme Ltd", "tiv": "1.2m", "country": "UK"})
    d = diff_outputs(before, after)
    assert d == {
        "kind": "json",
        "added": ["country"],
        "removed": ["city"],
        "changed": {"tiv": {"before": 1200000, "after": "1.2m"}},
    }


def test_unpriced_model_is_flagged(client):
    key = make_tenant(client)
    add_prompt(client, "Summarise: $text", model="mystery-model")
    body = complete(client, key).json()
    assert body["cost_usd"] == 0 and "no price" in body["warning"]
