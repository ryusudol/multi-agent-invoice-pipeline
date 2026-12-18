"""Mock payment with duplicate-payment prevention.

Pays the approved total minus what was already paid for the same invoice key, at most once per run,
under the idempotency key `{invoice key}:delta:{previously paid}->{approved total}`. When earlier
versions already paid more than this total, nothing is paid and the excess is reported as overpaid.
"""

from invoice_agent import db
from invoice_agent.events import now_iso
from invoice_agent.ingestion.normalize import format_money
from invoice_agent.models import PaymentResult


def mock_payment(vendor: str, amount: float, currency: str = "USD", idempotency_key: str | None = None) -> dict:
    """A mock banking API that takes a currency and an idempotency key. It doesn't print; the Payment
    stage line reports each payment."""
    return {"status": "success", "currency": currency, "idempotency_key": idempotency_key}


def _amount(amount_cents: int) -> str:
    return f"{amount_cents / 100:.2f}"


def amount_due(invoice_key: str, approved_total_cents: int, run_id: int | None = None) -> int:
    """What pay() would send now: 0 if this run already paid, else the unpaid difference."""
    if run_id is not None and db.payment_for_run(run_id) is not None:
        return 0
    return max(approved_total_cents - db.paid_cents(invoice_key), 0)


def pay(
    *, run_id: int, invoice_number: str, invoice_key: str, vendor: str, approved_total_cents: int, currency: str
) -> PaymentResult:
    def result(status, amount_cents, previously_paid, key, payment_id=None) -> PaymentResult:
        return PaymentResult(
            status=status,
            amount_cents=amount_cents,
            currency=currency,
            vendor=vendor,
            approved_total_cents=approved_total_cents,
            previously_paid_cents=previously_paid,
            overpaid_cents=max(previously_paid - approved_total_cents, 0) if status == "nothing_due" else 0,
            idempotency_key=key,
            payment_id=payment_id,
        )

    # One write-locked transaction: two approvals of different versions of the same invoice (CLI and
    # dashboard at once) can't both read the same "already paid" and each pay their own difference.
    with db.write_lock() as conn:
        existing = db.payment_for_run(run_id, conn)
        if existing is not None:  # this run paid before (a retry): never pay it twice
            previously = existing["approved_total_cents"] - existing["amount_cents"]
            return result("already_paid", existing["amount_cents"], previously, existing["idempotency_key"], existing["id"])

        previously_paid = db.paid_cents(invoice_key, conn)
        key = f"{invoice_key}:delta:{_amount(previously_paid)}->{_amount(approved_total_cents)}"
        delta = approved_total_cents - previously_paid
        if delta <= 0:
            return result("nothing_due", 0, previously_paid, key)

        payment_id = db.insert_payment(
            conn,
            run_id=run_id,
            invoice_number=invoice_number,
            invoice_key=invoice_key,
            vendor=vendor,
            amount_cents=delta,
            currency=currency,
            approved_total_cents=approved_total_cents,
            idempotency_key=key,
            paid_at=now_iso(),
        )

    mock_payment(vendor, delta / 100, currency, key)
    return result("paid", delta, previously_paid, key, payment_id)


def payment_note(result: PaymentResult) -> str:
    """One line for lists, empty for a plain full payment. Says when nothing moved, and flags overpayment."""
    if result.status == "paid":
        return "Paid the difference from an earlier version" if result.previously_paid_cents else ""
    if result.status == "already_paid":
        return "Already paid by this run; no new payment"
    if result.overpaid_cents:
        return f"Overpaid by {format_money(result.overpaid_cents, result.currency)}: earlier versions paid more than this total"
    return "Nothing due: already paid in full"
