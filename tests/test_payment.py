import threading
import time

import pytest

from invoice_agent import db, payment
from invoice_agent.payment import amount_due, pay, payment_note

KEY = "INV-1004/precision parts ltd"


def pay_1004(total_cents: int, run_id: int = 1):
    return pay(
        run_id=run_id,
        invoice_number="INV-1004",
        invoice_key=KEY,
        vendor="Precision Parts Ltd.",
        approved_total_cents=total_cents,
        currency="USD",
    )


@pytest.fixture
def bank(monkeypatch):
    """Records every call to the mock banking API."""
    calls = []
    real = payment.mock_payment
    monkeypatch.setattr(payment, "mock_payment", lambda *args: calls.append(args) or real(*args))
    return calls


def test_pays(bank):
    result = pay_1004(189000)
    assert result.status == "paid"
    assert result.amount_cents == 189000
    assert result.idempotency_key == f"{KEY}:delta:0.00->1890.00"
    assert bank == [("Precision Parts Ltd.", 1890.0, "USD", result.idempotency_key)]


def test_same_total_from_another_run_pays_nothing(bank):
    pay_1004(189000)
    second = pay_1004(189000, run_id=2)
    assert (second.status, second.amount_cents, second.overpaid_cents) == ("nothing_due", 0, 0)
    assert payment_note(second) == "Nothing due: already paid in full"
    assert len(bank) == 1
    assert db.paid_cents(KEY) == 189000


def test_retry_of_the_same_run_pays_once(bank):
    first = pay_1004(189000)
    again = pay_1004(189000)
    assert again.status == "already_paid"
    assert again.payment_id == first.payment_id
    assert again.idempotency_key == first.idempotency_key
    assert len(bank) == 1


def test_revision_pays_only_the_difference():
    pay_1004(189000)
    revised = pay_1004(594000, run_id=2)
    assert revised.status == "paid"
    assert revised.amount_cents == 405000
    assert revised.previously_paid_cents == 189000
    assert revised.idempotency_key == f"{KEY}:delta:1890.00->5940.00"
    assert db.paid_cents(KEY) == 594000


def test_lower_total_after_payment_pays_nothing(bank):
    pay_1004(594000)
    result = pay_1004(189000, run_id=2)
    assert result.status == "nothing_due"
    assert result.amount_cents == 0
    assert result.overpaid_cents == 405000
    assert "Overpaid by $4,050.00" in payment_note(result)
    assert bank == [("Precision Parts Ltd.", 5940.0, "USD", f"{KEY}:delta:0.00->5940.00")]
    assert len(bank) == 1


def test_lower_revision_after_two_payments_reports_the_overpayment(bank):
    """v1 $1,890 and v2 $5,940 are paid; a v3 with other lines but v1's total must not look settled by v1's
    payment: $5,940 went out, so $4,050 is overpaid."""
    pay_1004(189000)
    pay_1004(594000, run_id=2)
    third = pay_1004(189000, run_id=3)
    assert (third.status, third.amount_cents, third.previously_paid_cents, third.overpaid_cents) == ("nothing_due", 0, 594000, 405000)
    assert len(bank) == 2


def test_amount_due_matches_what_pay_sends():
    assert amount_due(KEY, 189000) == 189000
    pay_1004(189000)
    assert amount_due(KEY, 189000, run_id=1) == 0
    assert amount_due(KEY, 189000, run_id=2) == 0
    assert amount_due(KEY, 594000, run_id=2) == 405000
    assert pay_1004(594000, run_id=2).amount_cents == 405000
    assert amount_due(KEY, 594000, run_id=2) == 0
    assert amount_due(KEY, 189000, run_id=3) == 0


def test_payment_notes():
    assert payment_note(pay_1004(189000)) == ""
    assert payment_note(pay_1004(594000, run_id=2)) == "Paid the difference from an earlier version"
    assert payment_note(pay_1004(594000, run_id=2)) == "Already paid by this run; no new payment"
    assert payment_note(pay_1004(594000, run_id=3)) == "Nothing due: already paid in full"
    assert payment_note(pay_1004(500000, run_id=4)).startswith("Overpaid by $940.00")


def test_concurrent_approvals_of_two_versions_pay_the_total_once(monkeypatch):
    """Each pay() reads what was paid, then inserts. Without one locked transaction, both read $0 and
    both pay in full; with it, the second waits and pays only the difference (or nothing)."""
    real = db.paid_cents

    def slow_paid_cents(*args):
        paid = real(*args)
        time.sleep(0.2)  # widen the read-then-insert window
        return paid

    monkeypatch.setattr(db, "paid_cents", slow_paid_cents)
    results, errors = [], []

    def approve(total, run_id):
        try:
            results.append(pay_1004(total, run_id))
        except Exception as exc:  # a dead thread would otherwise only warn
            errors.append(exc)

    threads = [threading.Thread(target=approve, args=(total, n)) for n, total in enumerate((189000, 594000), 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert sorted(r.status for r in results) in (["paid", "paid"], ["nothing_due", "paid"])
    assert real(KEY) == 594000
