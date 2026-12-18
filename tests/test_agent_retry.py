"""run_agent tries an agent again when Grok stalls or fails on its side, up to AGENT_ATTEMPTS tries."""

import json

import pytest
from pydantic_ai.exceptions import ModelAuthenticationError, ModelServerError, ModelTimeoutError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.xai import XaiModel

from invoice_agent import config, db
from invoice_agent.agents.common import AgentDeps, _xai_model, live_model, run_agent
from invoice_agent.agents.intake import intake_agent
from invoice_agent.agents.validation import validation_agent
from invoice_agent.events import EventSink, now_iso
from invoice_agent.models import Usage

OUTPUT = {"lines": [{"line": 1, "sku": "WidgetA", "note": "exact"}], "summary": "matched"}


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(config, "AGENT_RETRY_DELAY_SECONDS", 0)


def flaky(failures: list) -> tuple[FunctionModel, list[int]]:
    """Each request raises the next exception on the list; once it is empty, the model answers."""
    calls: list[int] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(1)
        if failures:
            raise failures.pop(0)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, OUTPUT)])

    return FunctionModel(respond), calls


def run(model: FunctionModel) -> tuple[object, int, Usage]:
    deps = AgentDeps(sink=EventSink(db.create_run("invoice.txt", now_iso())), stage="validate")
    usage = Usage()
    with validation_agent.override(model=model):
        output = run_agent(validation_agent, "Invoice lines", deps, usage)
    return output, deps.sink.run_id, usage


def retries(run_id: int) -> list[dict]:
    return [json.loads(row["payload"]) for row in db.list_events(run_id) if row["type"] == "agent_retry"]


def server_error() -> ModelServerError:
    return ModelServerError("grok-4.7", "status_code: 500, body: Internal error during token generation")


def test_request_past_its_deadline_is_retried():
    # What the xAI client raises when a request passes its gRPC deadline.
    model, calls = flaky([ModelTimeoutError("grok-4.7", "Deadline Exceeded")])
    output, run_id, usage = run(model)
    assert output.lines[0].sku == "WidgetA"
    assert len(calls) == 2
    [retry] = retries(run_id)
    assert retry["agent"] == "validation" and retry["attempt"] == 1
    assert "ModelTimeoutError" in db.list_events(run_id)[0]["message"]
    assert usage.requests == 1  # only the attempt that finished is counted


def test_live_model_sets_the_request_deadline(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    _xai_model.cache_clear()
    try:
        model = live_model(intake_agent)
        assert isinstance(model, XaiModel) and model.model_name == config.XAI_INTAKE_MODEL
        assert model._provider._lazy_client._kwargs["timeout"] == config.AGENT_REQUEST_TIMEOUT_SECONDS
        assert live_model(validation_agent).model_name == config.XAI_MODEL
        monkeypatch.delenv("XAI_API_KEY")
        assert live_model(validation_agent) is None
    finally:
        _xai_model.cache_clear()


def test_server_error_is_retried():
    model, calls = flaky([server_error(), server_error()])
    output, run_id, _ = run(model)
    assert output.summary == "matched"
    assert len(calls) == 3
    assert [r["attempt"] for r in retries(run_id)] == [1, 2]


def test_gives_up_after_the_last_attempt():
    model, calls = flaky([server_error()] * config.AGENT_ATTEMPTS)
    with pytest.raises(ModelServerError):
        run(model)
    assert len(calls) == config.AGENT_ATTEMPTS
    run_id = max(row["id"] for row in db.list_runs())
    assert len(retries(run_id)) == config.AGENT_ATTEMPTS - 1


def test_rejected_request_is_not_retried():
    model, calls = flaky([ModelAuthenticationError("grok-4.7", "invalid API key")])
    with pytest.raises(ModelAuthenticationError):
        run(model)
    assert len(calls) == 1
