"""The core of Tollgate: budget check -> render -> cache -> provider -> ledger."""

from __future__ import annotations

import difflib
import hashlib
import json
import statistics
import time
import uuid
from dataclasses import dataclass
from string import Template

from .pricing import cost_usd, is_priced
from .providers import Provider
from .store import Store, utc_now


class BudgetExceeded(Exception):
    pass


class NotFound(Exception):
    pass


class BadTemplateInput(Exception):
    pass


def render(template: str, variables: dict[str, str]) -> str:
    """Fill `$name` placeholders. string.Template is used on purpose: unlike str.format it
    cannot reach attributes (`{x.__class__}`), so user-supplied variables can't leak internals."""
    try:
        return Template(template).substitute({k: str(v) for k, v in variables.items()})
    except KeyError as e:
        raise BadTemplateInput(f"missing variable {e.args[0]!r}") from e
    except ValueError as e:
        raise BadTemplateInput(f"invalid template: {e}") from e


def cache_key(tenant_id: str, model: str, max_tokens: int, rendered: str) -> str:
    # The tenant is part of the key so one tenant can never be served another tenant's output.
    raw = "\x1f".join([tenant_id, model, str(max_tokens), rendered])
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass
class Gateway:
    store: Store
    provider: Provider

    def run(
        self,
        tenant: dict,
        prompt_name: str,
        variables: dict[str, str],
        version: int | None = None,
        use_cache: bool = True,
        replay_of: str | None = None,
    ) -> dict:
        prompt = self.store.prompt(prompt_name, version)
        if prompt is None:
            raise NotFound(f"prompt {prompt_name!r} version {version or 'latest'} not found")

        # Soft limit: the check happens before the call, so one in-flight call can overshoot slightly.
        spent = self.store.spent_this_month(tenant["id"])
        if spent >= tenant["monthly_budget_usd"]:
            raise BudgetExceeded(
                f"tenant {tenant['id']!r} has spent ${spent:.4f} of its "
                f"${tenant['monthly_budget_usd']:.2f} monthly budget"
            )

        rendered = render(prompt["template"], variables)
        key = cache_key(tenant["id"], prompt["model"], prompt["max_tokens"], rendered)

        started = time.perf_counter()
        hit = self.store.cache_get(key) if use_cache else None
        if hit:
            model, output, tokens_in, tokens_out = (
                hit["model"],
                hit["output"],
                hit["input_tokens"],
                hit["output_tokens"],
            )
            cost = 0.0  # a cache hit costs nothing upstream
        else:
            completion = self.provider.complete(prompt["model"], rendered, prompt["max_tokens"])
            model, output = completion.model, completion.text
            tokens_in, tokens_out = completion.input_tokens, completion.output_tokens
            cost = cost_usd(model, tokens_in, tokens_out)
            self.store.cache_put(key, model, output, tokens_in, tokens_out)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)

        call = {
            "id": "call_" + uuid.uuid4().hex[:12],
            "tenant_id": tenant["id"],
            "prompt_name": prompt_name,
            "prompt_version": prompt["version"],
            "variables": json.dumps(variables, sort_keys=True),
            "model": model,
            "output": output,
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "cost_usd": cost,
            "latency_ms": latency_ms,
            "cached": int(bool(hit)),
            "replay_of": replay_of,
            "created_at": utc_now(),
        }
        self.store.record_call(call)
        result = {k: v for k, v in call.items() if k not in ("tenant_id", "variables")}
        result["cached"] = bool(hit)
        if not is_priced(model):
            result["warning"] = f"no price configured for {model!r}; cost recorded as 0"
        return result

    def replay(self, tenant: dict, call_id: str, version: int) -> dict:
        """Re-run a past call's exact inputs against another prompt version and compare."""
        original = self.store.call(call_id, tenant["id"])
        if original is None:
            raise NotFound(f"call {call_id!r} not found")
        new = self.run(
            tenant,
            original["prompt_name"],
            json.loads(original["variables"]),
            version=version,
            use_cache=False,
            replay_of=call_id,
        )
        return {
            "original": _summary(dict(original)),
            "replay": _summary(new),
            "delta": {
                field: _delta(original[field], new[field])
                for field in ("input_tokens", "output_tokens", "cost_usd", "latency_ms")
            },
            "output_diff": diff_outputs(original["output"], new["output"]),
        }

    def ledger(self, tenant: dict) -> dict:
        calls = self.store.calls_this_month(tenant["id"])
        spent = sum(c["cost_usd"] for c in calls)
        by_version: dict[str, list] = {}
        for c in calls:
            by_version.setdefault(f"{c['prompt_name']}@v{c['prompt_version']}", []).append(c)
        return {
            "tenant": tenant["id"],
            "month_to_date": {
                "calls": len(calls),
                "cache_hit_rate": _ratio(sum(c["cached"] for c in calls), len(calls)),
                "spent_usd": round(spent, 6),
                "budget_usd": tenant["monthly_budget_usd"],
                "remaining_usd": round(max(tenant["monthly_budget_usd"] - spent, 0), 6),
                **_latency(calls),
            },
            "by_prompt_version": {
                name: {
                    "calls": len(rows),
                    "avg_input_tokens": round(statistics.fmean(r["input_tokens"] for r in rows), 1),
                    "avg_output_tokens": round(statistics.fmean(r["output_tokens"] for r in rows), 1),
                    "spent_usd": round(sum(r["cost_usd"] for r in rows), 6),
                    **_latency(rows),
                }
                for name, rows in sorted(by_version.items())
            },
        }


def diff_outputs(before: str, after: str) -> dict:
    """Field-level diff when both outputs are JSON objects (typical for extraction), line diff otherwise."""
    try:
        a, b = json.loads(before), json.loads(after)
    except (json.JSONDecodeError, TypeError):
        a = b = None
    if isinstance(a, dict) and isinstance(b, dict):
        return {
            "kind": "json",
            "added": sorted(b.keys() - a.keys()),
            "removed": sorted(a.keys() - b.keys()),
            "changed": {k: {"before": a[k], "after": b[k]} for k in sorted(a.keys() & b.keys()) if a[k] != b[k]},
        }
    lines = list(difflib.unified_diff(before.splitlines(), after.splitlines(), "before", "after", lineterm=""))
    return {"kind": "text", "identical": before == after, "unified": lines}


def _summary(call: dict) -> dict:
    keys = ("id", "prompt_version", "model", "input_tokens", "output_tokens", "cost_usd", "latency_ms", "cached")
    return {k: call[k] for k in keys}


def _delta(before: float, after: float) -> dict:
    change = after - before
    pct = None if before == 0 else round(100 * change / before, 1)
    return {"before": before, "after": after, "change": round(change, 8), "pct": pct}


def _ratio(n: int, d: int) -> float:
    return round(n / d, 3) if d else 0.0


def _latency(rows) -> dict:
    # Cache hits are excluded: they would make the upstream look faster than it is.
    live = sorted(r["latency_ms"] for r in rows if not r["cached"])
    if not live:
        return {"p50_latency_ms": None, "p95_latency_ms": None}

    def pick(q):
        return live[min(len(live) - 1, int(q * len(live)))]

    return {"p50_latency_ms": pick(0.50), "p95_latency_ms": pick(0.95)}
