"""Real Grok runs: extraction against the recorded fixtures, and the whole pipeline against the answer key.
Run with `pytest -m live -s` (-s prints the batch score, time, and token usage)."""

import pytest
from pydantic_ai import models

from invoice_agent import config, db
from invoice_agent.agents.common import AgentDeps
from invoice_agent.agents.intake import extract
from invoice_agent.duplicates import identify
from invoice_agent.events import EventSink, now_iso
from invoice_agent.ingestion.loader import invoice_files, load_text
from invoice_agent.ingestion.normalize import cents
from invoice_agent.models import Invoice, PolicyMode, RunStatus, Usage
from invoice_agent.orchestrator import resolve_review, run_pipeline

from .scripted import FIXTURES, load_fixture
from .test_golden import ANSWER_KEY, EXTRA, INVOICES, POLICY_FIXED

pytestmark = pytest.mark.live

SOURCES = {p.name: p for folder in ("invoices", "invoices_extra") for p in (config.ROOT / "data" / folder).iterdir()}
NAMES = sorted(p.stem for p in FIXTURES.glob("*.json"))


@pytest.fixture(autouse=True)
def allow_grok(monkeypatch):
    if not config.xai_api_key():
        pytest.skip("XAI_API_KEY is not set")
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)


def amounts(invoice: Invoice) -> dict:
    return {
        "subtotal": cents(invoice.stated_subtotal),
        "tax": cents(invoice.stated_tax_amount),
        "shipping": cents(invoice.stated_shipping),
        "total": cents(invoice.stated_total),
    }


@pytest.mark.parametrize("name", NAMES)
def test_extraction_matches_fixture(name):
    path = SOURCES[name]
    text = load_text(path)
    sink = EventSink(db.create_run(str(path), now_iso()))
    actual = extract(name, text, AgentDeps(sink=sink, stage="extract", source_text=text), Usage())
    expected = Invoice.model_validate(load_fixture(name)["intake"][0])

    # Same identity and content fingerprint = same number, vendor, date, lines, total, currency.
    assert identify(actual) == identify(expected)
    assert amounts(actual) == amounts(expected)


def outcome(state) -> tuple:
    paid = state.payment.amount_cents if state.payment else None
    codes = {f.code for f in state.validation.findings} if state.validation else set()
    return state.status, paid, codes


def test_batch_matches_answer_key():
    """All four agents on real Grok, end to end, against the answer key the offline golden test uses.

    One test and one database, in filename order, because duplicates and revisions depend on earlier runs.
    Every miss is collected before failing. [policy] outcomes (reject, needs_review) depend only on
    extraction and code; [judgment] outcomes also need the VP and critic agents to approve.
    """
    files = invoice_files(INVOICES)
    assert [p.name for p in files] == list(ANSWER_KEY)
    states = {p.name: run_pipeline(p) for p in files}

    misses = []
    for name, (status, paid, codes) in ANSWER_KEY.items():
        got_status, got_paid, got_codes = outcome(states[name])
        if (got_status, got_paid) != (status, paid) or not codes <= got_codes:
            kind = "policy" if name in POLICY_FIXED else "judgment"
            got = f"{got_status}/{got_paid}/{sorted(got_codes)} {states[name].error or ''}"
            misses.append(f"[{kind}] {name}: expected {status}/{paid}/{sorted(codes)}, got {got}")
    matched = len(ANSWER_KEY) - len(misses)

    # Human review: approving the revision pays only the difference.
    revised = states["invoice_1004_revised.json"]
    if revised.status == RunStatus.NEEDS_REVIEW:
        revised = resolve_review(revised.run_id, "approve", "PO amendment confirmed")
        if outcome(revised)[:2] != (RunStatus.PAID, 405000):
            misses.append(f"[policy] invoice_1004_revised.json review: expected paid/405000, got {outcome(revised)[:2]}")

    # Synthetic over-$10K invoice: strict review, so up to three VP and critic rounds run live.
    extra = run_pipeline(EXTRA / "invoice_2001.txt")
    if not extra.policy or extra.policy.mode != PolicyMode.STRICT:
        misses.append(f"[policy] invoice_2001.txt: expected strict policy, got {extra.policy and extra.policy.mode}")
    elif outcome(extra)[:2] != (RunStatus.PAID, 1250000):
        misses.append(f"[judgment] invoice_2001.txt: expected paid/1250000, got {outcome(extra)[:2]} {extra.error or ''}")

    runs = [*states.values(), extra]
    usage = {k: sum(getattr(s.usage, k) for s in runs) for k in Usage.model_fields}
    seconds = sum(s.duration_ms for s in runs) / 1000
    print(f"\nlive batch: {matched}/{len(ANSWER_KEY)} sample invoices match the answer key")
    print(f"live batch: {len(runs)} runs in {seconds:.1f} s of pipeline time, usage {usage}")
    assert not misses, "\n".join(misses)
