"""HTTP API. Run with: uvicorn tollgate.app:create_app --factory"""

from __future__ import annotations

import logging
import os
import secrets
import sqlite3

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from .gateway import BadTemplateInput, BudgetExceeded, Gateway, NotFound
from .providers import ProviderError, make_provider
from .store import Store


class TenantIn(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9-]{2,40}$")
    monthly_budget_usd: float = Field(gt=0)


class PromptVersionIn(BaseModel):
    template: str = Field(min_length=1, description="Use $name placeholders")
    model: str = "claude-opus-5-5"
    max_tokens: int = Field(16000, ge=1, le=128000)


class CompleteIn(BaseModel):
    prompt: str
    version: int | None = None
    variables: dict[str, str] = {}
    use_cache: bool = True


class ReplayIn(BaseModel):
    version: int


def create_app(store: Store | None = None, provider=None, admin_key: str | None = None) -> FastAPI:
    store = store or Store(os.environ.get("TOLLGATE_DB", "tollgate.db"))
    provider = provider or make_provider(os.environ.get("TOLLGATE_PROVIDER", "fake"))
    admin_key = admin_key or os.environ.get("TOLLGATE_ADMIN_KEY")
    if not admin_key:
        admin_key = secrets.token_urlsafe(16)
        logging.getLogger("tollgate").warning("TOLLGATE_ADMIN_KEY not set; generated one for this run: %s", admin_key)
    gateway = Gateway(store, provider)

    app = FastAPI(title="Tollgate", version="1.0.0", description="A budget-aware, replayable LLM gateway.")
    app.state.admin_key = admin_key

    def require_admin(x_admin_key: str = Header()) -> None:
        if not secrets.compare_digest(x_admin_key, admin_key):
            raise HTTPException(401, "bad admin key")

    def require_tenant(x_api_key: str = Header()) -> dict:
        tenant = store.tenant_by_key(x_api_key)
        if tenant is None:
            raise HTTPException(401, "unknown API key")
        return dict(tenant)

    def guarded(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except NotFound as e:
            raise HTTPException(404, str(e)) from e
        except BudgetExceeded as e:
            raise HTTPException(429, str(e)) from e
        except BadTemplateInput as e:
            raise HTTPException(422, str(e)) from e
        except ProviderError as e:
            raise HTTPException(e.status, str(e)) from e

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/admin/tenants", status_code=201, dependencies=[Depends(require_admin)])
    def create_tenant(body: TenantIn):
        api_key = "tg_" + secrets.token_urlsafe(24)
        try:
            store.add_tenant(body.id, api_key, body.monthly_budget_usd)
        except sqlite3.IntegrityError as e:
            raise HTTPException(409, f"tenant {body.id!r} already exists") from e
        return {"id": body.id, "api_key": api_key, "monthly_budget_usd": body.monthly_budget_usd}

    @app.post("/admin/prompts/{name}/versions", status_code=201, dependencies=[Depends(require_admin)])
    def add_prompt_version(name: str, body: PromptVersionIn):
        version = store.add_prompt_version(name, body.template, body.model, body.max_tokens)
        return {"name": name, "version": version, "model": body.model}

    @app.get("/admin/prompts/{name}", dependencies=[Depends(require_admin)])
    def list_prompt_versions(name: str):
        rows = store.prompt_versions(name)
        if not rows:
            raise HTTPException(404, f"prompt {name!r} not found")
        return [dict(r) for r in rows]

    @app.get("/admin/ledger", dependencies=[Depends(require_admin)])
    def ledger_all():
        return [gateway.ledger(dict(store.tenant_by_id(t))) for t in store.tenant_ids()]

    @app.post("/v1/complete")
    def complete(body: CompleteIn, tenant: dict = Depends(require_tenant)):
        return guarded(gateway.run, tenant, body.prompt, body.variables, body.version, body.use_cache)

    @app.post("/v1/calls/{call_id}/replay")
    def replay(call_id: str, body: ReplayIn, tenant: dict = Depends(require_tenant)):
        return guarded(gateway.replay, tenant, call_id, body.version)

    @app.get("/v1/ledger")
    def ledger(tenant: dict = Depends(require_tenant)):
        return gateway.ledger(tenant)

    return app
