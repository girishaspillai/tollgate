# Tollgate

[![CI](https://github.com/girishaspillai/tollgate/actions/workflows/ci.yml/badge.svg)](https://github.com/girishaspillai/tollgate/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![License](https://img.shields.io/badge/license-MIT-green)

**A budget-aware, replayable gateway for LLM calls.** Put it between your services and the model API and you get versioned prompts, a hard monthly budget per tenant, a response cache and a ledger of every call's tokens, cost and latency.

Its distinctive feature is **replay**. You can take any real call from production and re-run its exact inputs against a new prompt version, then see the token, cost, latency and output differences before you roll the new version out.

```
$ curl -X POST /v1/calls/call_7c33a32db791/replay -d '{"version": 2}'

  input_tokens   78 → 34        (-56.4%)
  cost_usd       0.0000468 → 0.0000204
  latency_ms     7.99 → 6.84
  output_diff    { changed: { tiv: { before: 4200000, after: "4.2m" } } }
```

<sub>Token, cost and latency figures come from `./demo.sh` with the offline provider. The `output_diff` line is an example of the field-level diff that JSON outputs get.</sub>

## Why

Most teams running LLMs in production hit the same three problems. Prompts get edited in place and nobody can say which version produced which output. One tenant's traffic spike becomes everyone's bill. And "is the new prompt better?" gets answered by eyeballing a handful of examples. Tollgate solves each of these with plain backend engineering: versioned config, quotas, caching, an audit ledger and diffing.

## How it compares

Tollgate covers the same core ground as established gateways such as [LiteLLM](https://github.com/BerriAI/litellm),
[Portkey](https://portkey.ai) and [Helicone](https://www.helicone.ai): per-tenant budgets, caching and cost tracking.
Those focus on breadth: many providers, routing and observability at scale.

Tollgate focuses on one workflow: **evaluating a prompt change against real traffic before it ships.** Every call
is recorded with the exact prompt version and inputs, so any production call can be replayed against a candidate
version, with token, cost, latency and field-level output diffs. Budgets, tenant isolation and the ledger make that
workflow realistic: multi-tenant, cost-aware and auditable. It is small enough (about 600 lines) to read in one sitting.

## How it works

```mermaid
flowchart LR
    A[Your service] -- x-api-key --> G{Tollgate}
    G --> B[Budget check<br/>429 when spent]
    B --> R[Render prompt<br/>name@version]
    R --> C{Cache hit?}
    C -- yes --> L[(Ledger)]
    C -- no --> P[Claude API<br/>or offline fake]
    P --> L
    L --> A
```

| Feature | Detail |
|---|---|
| **Versioned prompts** | Versions are immutable. Every call records the exact version that ran. Callers pin a version or default to the latest. |
| **Per-tenant budgets** | Spend is calculated per tenant for the current month. Once a tenant's budget is used up, further calls are rejected with `429`. |
| **Response cache** | Keyed on tenant, model, max_tokens and the rendered prompt. A cache hit costs `$0` and is recorded in the ledger as a hit. |
| **Ledger** | Month-to-date calls, cache hit rate, spend, and p50/p95 latency for uncached calls, broken down by `prompt@version`. |
| **Replay and diff** | Re-runs a past call against any version and returns the deltas. JSON outputs get a field-level diff (added, removed, changed). Other outputs get a unified text diff. |
| **Providers** | `anthropic` calls Claude through the official SDK, with server-side refusal fallback enabled. `fake` is deterministic and offline, so tests and demos need no API key. |

## Quick start

```bash
pip install -e '.[dev]'
TOLLGATE_ADMIN_KEY=dev uvicorn tollgate.app:create_app --factory
./demo.sh            # creates a tenant and two prompt versions, calls, caches, replays and prints the ledger
```

Interactive API docs are served at `http://127.0.0.1:8000/docs`.

To use Claude instead of the offline provider:

```bash
export ANTHROPIC_API_KEY=...            # or sign in with `ant auth login`
TOLLGATE_PROVIDER=anthropic TOLLGATE_ADMIN_KEY=dev uvicorn tollgate.app:create_app --factory
MODEL=claude-opus-5-5 ./demo.sh
```

With Docker:

```bash
docker build -t tollgate . && docker run -p 8000:8000 -e TOLLGATE_ADMIN_KEY=dev tollgate
```

## API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/admin/tenants` | admin | Create a tenant with a monthly budget; returns its API key |
| `POST` | `/admin/prompts/{name}/versions` | admin | Add an immutable prompt version (`$var` placeholders) |
| `GET` | `/admin/prompts/{name}` | admin | List versions |
| `GET` | `/admin/ledger` | admin | Ledger for every tenant |
| `POST` | `/v1/complete` | tenant | Run `prompt` (optionally a `version`) with `variables` |
| `POST` | `/v1/calls/{id}/replay` | tenant | Replay a past call against another version |
| `GET` | `/v1/ledger` | tenant | The caller's own ledger |

## Design decisions

- **Tenant isolation is built into the data model.** The tenant ID is part of the cache key, and call lookups are scoped by tenant. One tenant can never get another tenant's cached output or replay another tenant's calls. Both behaviours are covered by tests.
- **Prompts use `string.Template`, not `str.format`.** `str.format` lets placeholder text reach object attributes (`{x.__class__}`), so a template can expose internal objects. `string.Template` only substitutes values.
- **Budgets are a soft limit, on purpose.** Spend is checked before the upstream call, so a single call already in flight can overshoot slightly. A strict limit would need a reservation step plus refunds. That trade-off is written down here instead of hidden.
- **Latency percentiles exclude cache hits.** Including hits would make the upstream model look faster than it really is.
- **Storage is SQLite with plain SQL.** It needs no extra setup and one file is easy to inspect. Moving to Postgres would mean swapping the driver, not redesigning the storage.
- **Unpriced models still work.** A model with no entry in the price table is recorded at `$0` with a warning, so the gateway doesn't fail on a model name it doesn't recognise.

## Project layout

```
tollgate/
  app.py        HTTP routes, auth, error mapping
  gateway.py    budget → render → cache → provider → ledger; replay and diff
  store.py      SQLite schema and queries
  providers.py  Anthropic SDK provider and the offline fake provider
  pricing.py    price per million tokens for each model
tests/          13 API-level tests (pytest + FastAPI TestClient)
```

## Roadmap

- Streaming responses passed through to the caller
- Budget reservations, so the monthly limit can be enforced strictly
- Batch replay: run a sample of last week's traffic against a candidate version and report aggregate deltas
- OpenTelemetry spans for each call

## License

MIT
