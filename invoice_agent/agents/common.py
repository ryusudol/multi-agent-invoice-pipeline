"""Shared agent plumbing: dependencies, read-only tools, and a runner that records output and usage."""

import json
import time
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from pydantic import BaseModel
from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelServerError,
    ModelUnavailableError,
    RunTimedOut,
)
from pydantic_ai.models.xai import XaiModel
from pydantic_ai.providers.xai import XaiProvider

from invoice_agent import config, db
from invoice_agent.events import EventSink, EventType
from invoice_agent.ingestion.normalize import format_money, normalize_invoice_number
from invoice_agent.models import Usage
from invoice_agent.validation.rules import catalog_sku, suggest

# Resolved at run time, so importing agents never needs an API key. Tests swap it with Agent.override().
MODEL = f"xai:{config.XAI_MODEL}"
INTAKE_MODEL = f"xai:{config.XAI_INTAKE_MODEL}"


@dataclass
class AgentDeps:
    sink: EventSink
    stage: str
    source_text: str = ""
    catalog: dict[str, Any] = field(default_factory=dict)


# Failures on Grok's side that a fresh attempt can get past. A rejected request (bad key, bad schema) is not here.
# A request past its deadline raises ModelTimeoutError, a ModelConnectionError.
TRANSIENT_ERRORS = (RunTimedOut, ModelServerError, ModelUnavailableError, ModelConnectionError)


@cache
def _xai_model(name: str) -> XaiModel:
    """Grok model whose client gives up on one request after AGENT_REQUEST_TIMEOUT_SECONDS (a gRPC deadline).

    Not ModelSettings['request_timeout']: it cancels the gRPC call, which then raises a bare CancelledError that
    ends the whole run instead of a ModelRequestTimeout that can be retried.
    """
    return XaiModel(name, provider=XaiProvider(api_key=config.xai_api_key(), timeout=config.AGENT_REQUEST_TIMEOUT_SECONDS))


def live_model(agent: Agent[AgentDeps, Any]) -> XaiModel | None:
    """The agent's Grok model with a request deadline, or None without a key (tests override the model anyway)."""
    name = agent.model
    if isinstance(name, str) and name.startswith("xai:") and config.xai_api_key():
        return _xai_model(name.removeprefix("xai:"))
    return None


def run_agent[T: BaseModel](agent: Agent[AgentDeps, T], prompt: str, deps: AgentDeps, usage: Usage) -> T:
    model = live_model(agent)
    for attempt in range(1, config.AGENT_ATTEMPTS + 1):
        try:
            result = agent.run_sync(prompt, deps=deps, model=model, timeout=config.AGENT_TIMEOUT_SECONDS)
            break
        except TRANSIENT_ERRORS as exc:
            if attempt == config.AGENT_ATTEMPTS:
                raise
            deps.sink.emit(
                deps.stage,
                EventType.AGENT_RETRY,
                f"{agent.name} agent try {attempt} of {config.AGENT_ATTEMPTS} failed ({type(exc).__name__}); trying again",
                agent=agent.name,
                attempt=attempt,
                error=str(exc)[:500],
            )
            time.sleep(config.AGENT_RETRY_DELAY_SECONDS * attempt)
    run_usage = result.usage
    used = Usage(
        requests=run_usage.requests,
        input_tokens=run_usage.input_tokens,
        output_tokens=run_usage.output_tokens,
        tool_calls=run_usage.tool_calls,
    )
    usage.add(used)
    deps.sink.emit(
        deps.stage,
        EventType.AGENT_OUTPUT,
        f"{agent.name} agent responded",
        agent=agent.name,
        output=result.output.model_dump(mode="json"),
        usage=used.model_dump(),
    )
    return result.output


def _record(ctx: RunContext[AgentDeps], tool: str, args: dict[str, Any], result: Any) -> Any:
    shown_args = ", ".join(f"{v!r}" for v in args.values())
    ctx.deps.sink.emit(
        ctx.deps.stage,
        EventType.TOOL_CALL,
        f"{tool}({shown_args}) → {json.dumps(result, default=str)}",
        tool=tool,
        args=args,
        result=result,
    )
    return result


def _catalog_entry(sku: str, row: Any) -> dict[str, Any]:
    price = row["unit_price"]
    return {"item": sku, "stock": row["stock"], "catalog_unit_price": price}


def lookup_item(ctx: RunContext[AgentDeps], name: str) -> dict[str, Any]:
    """Look up one inventory item by its exact catalog name (spaces and case are ignored). Returns stock and catalog price, or found=false."""
    catalog = ctx.deps.catalog
    sku = catalog_sku(name, catalog)
    result = {"found": True, **_catalog_entry(sku, catalog[sku])} if sku is not None else {"found": False, "item": name}
    return _record(ctx, "lookup_item", {"name": name}, result)


def search_inventory(ctx: RunContext[AgentDeps], query: str) -> dict[str, Any]:
    """List catalog items whose names look similar to the query. Similar is not the same: use it for hints only."""
    catalog = ctx.deps.catalog
    result = {
        "query": query,
        "similar_names": suggest(query, catalog),
        "catalog": [_catalog_entry(sku, row) for sku, row in catalog.items()],
    }
    return _record(ctx, "search_inventory", {"query": query}, result)


def check_stock(ctx: RunContext[AgentDeps], item: str, quantity: float) -> dict[str, Any]:
    """Check whether the total quantity requested for a catalog item is available in stock."""
    catalog = ctx.deps.catalog
    sku = catalog_sku(item, catalog)
    if sku is None:
        result: dict[str, Any] = {"found": False, "item": item}
    else:
        stock = catalog[sku]["stock"]
        result = {"found": True, "item": sku, "stock": stock, "sufficient": quantity <= stock}
    return _record(ctx, "check_stock", {"item": item, "quantity": quantity}, result)


def get_invoice_history(ctx: RunContext[AgentDeps], invoice_number: str) -> dict[str, Any]:
    """Earlier processing runs and payments for an invoice number (any format, e.g. 'INV 1004')."""
    number = normalize_invoice_number(invoice_number)
    rows = db.runs_for_number(number) if number else []
    history = [
        {
            "run_id": row["id"],
            "file": row["source_file"],
            "status": row["status"],
            "vendor": row["vendor"],
            "total": format_money(row["total_cents"], row["currency"] or "USD"),
        }
        for row in rows
        if row["id"] != ctx.deps.sink.run_id
    ]
    return _record(ctx, "get_invoice_history", {"invoice_number": invoice_number}, {"number": number, "runs": history})
