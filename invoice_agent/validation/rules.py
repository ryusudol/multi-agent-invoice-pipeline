"""Deterministic validation rules. Code decides; the Validation agent's matches are only a proposal."""

import difflib
import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal
from typing import Any

from invoice_agent import config
from invoice_agent.ingestion.normalize import (
    cents,
    format_money,
    item_key,
    normalize_currency,
    normalize_invoice_number,
    normalize_vendor,
    parse_date,
    round_cents,
    split_parenthetical,
    to_decimal,
)
from invoice_agent.models import ComputedTotals, Finding, FindingCode, Invoice, LineCheck, Severity

Catalog = Mapping[str, Mapping[str, Any] | sqlite3.Row]  # sku -> {"stock", "unit_price"}


def catalog_sku(name: str, catalog: Catalog) -> str | None:
    """The catalog item with exactly this name, ignoring spaces and case: 'WIDGET A' -> 'WidgetA'."""
    key = item_key(name).lower()
    return next((sku for sku in catalog if sku.lower() == key), None)


def catalog_match(description: str, catalog: Catalog) -> str | None:
    """Exact match (ignoring spaces and case), then again after stripping a trailing parenthetical.

    Similar names never match: WidgetC stays unknown.
    """
    if sku := catalog_sku(description, catalog):
        return sku
    name, note = split_parenthetical(description)
    return catalog_sku(name, catalog) if note else None


def suggest(description: str, catalog: Catalog) -> list[str]:
    """Similar catalog names, for a "did you mean" hint only."""
    name, _ = split_parenthetical(description)
    by_key = {sku.lower(): sku for sku in catalog}
    return sorted(by_key[k] for k in difflib.get_close_matches(item_key(name).lower(), list(by_key), n=3, cutoff=0.8))


def match_lines(invoice: Invoice, catalog: Catalog) -> list[LineCheck]:
    return [
        LineCheck(line=n, description=item.description, sku=catalog_match(item.description, catalog))
        for n, item in enumerate(invoice.line_items, start=1)
    ]


def _line_cents(quantity: float | None, unit_price: float | None) -> int | None:
    if quantity is None or unit_price is None:
        return None
    return round_cents(to_decimal(quantity) * to_decimal(unit_price) * 100)


def _tax_from_rate(subtotal_cents: int, rate: float) -> int:
    return round_cents(Decimal(subtotal_cents) * to_decimal(rate))


def discount_cents(invoice: Invoice) -> int:
    """Always subtracted, whichever sign the document (or the extraction) wrote it with."""
    return abs(cents(invoice.stated_discount) or 0)


def compute_totals(invoice: Invoice) -> ComputedTotals:
    """Total = subtotal - discount + tax + shipping. A tax rate applies to the discounted subtotal."""
    line_amounts = [_line_cents(item.quantity, item.unit_price) for item in invoice.line_items]
    complete = bool(line_amounts) and all(amount is not None for amount in line_amounts)
    subtotal = sum(a for a in line_amounts if a is not None) if complete else None
    taxable = subtotal - discount_cents(invoice) if subtotal is not None else None
    tax: int | None = None
    if invoice.stated_tax_amount is not None:
        tax = cents(invoice.stated_tax_amount)
    elif invoice.stated_tax_rate is not None and taxable is not None:
        tax = _tax_from_rate(taxable, invoice.stated_tax_rate)
    total = None
    if taxable is not None:
        total = taxable + (tax or 0) + (cents(invoice.stated_shipping) or 0)
    stated_total = cents(invoice.stated_total)
    return ComputedTotals(
        line_amounts_cents=line_amounts,
        subtotal_cents=subtotal,
        tax_cents=tax,
        total_cents=total,
        payable_cents=stated_total if stated_total is not None else total,
    )


def _differs(stated: int | None, computed: int | None) -> bool:
    return stated is not None and computed is not None and abs(stated - computed) > config.MONEY_TOLERANCE_CENTS


def _error(code: FindingCode, message: str, line: int | None = None, **data: Any) -> Finding:
    return Finding(code=code, severity=Severity.ERROR, message=message, line=line, data=data)


def _warning(code: FindingCode, message: str, line: int | None = None, **data: Any) -> Finding:
    return Finding(code=code, severity=Severity.WARNING, message=message, line=line, data=data)


def check_required(invoice: Invoice) -> list[Finding]:
    """Normalized, so a bare label such as 'Invoice No.' counts as missing: payment needs a number to key on."""
    findings = []
    if not normalize_vendor(invoice.vendor):
        findings.append(_error(FindingCode.MISSING_FIELD, "Vendor name is missing", field="vendor"))
    if not normalize_invoice_number(invoice.invoice_number):
        findings.append(_error(FindingCode.MISSING_FIELD, "Invoice number is missing", field="invoice_number"))
    if not invoice.line_items:
        findings.append(_error(FindingCode.MISSING_FIELD, "Invoice has no line items", field="line_items"))
    return findings


def check_quantities_and_prices(invoice: Invoice) -> list[Finding]:
    findings = []
    for n, item in enumerate(invoice.line_items, start=1):
        if item.quantity is None:
            findings.append(_error(FindingCode.MISSING_FIELD, f"{item.description} has no quantity", n))
        elif item.quantity <= 0:
            findings.append(
                _error(
                    FindingCode.INVALID_QUANTITY,
                    f"{item.description} has invalid quantity {item.quantity:g}",
                    n,
                    quantity=item.quantity,
                )
            )
        elif not float(item.quantity).is_integer():
            findings.append(
                _error(
                    FindingCode.INVALID_QUANTITY,
                    f"{item.description} has fractional quantity {item.quantity:g}; items are counted in whole units",
                    n,
                    quantity=item.quantity,
                )
            )
        if item.unit_price is None:
            findings.append(_error(FindingCode.MISSING_FIELD, f"{item.description} has no unit price", n))
        elif item.unit_price < 0:
            findings.append(
                _error(FindingCode.INVALID_PRICE, f"{item.description} has negative unit price", n)
            )
    return findings


def check_items_and_stock(lines: list[LineCheck], invoice: Invoice, catalog: Catalog) -> list[Finding]:
    findings = []
    requested: dict[str, float] = defaultdict(float)
    for check, item in zip(lines, invoice.line_items, strict=True):
        if check.sku is None:
            hints = suggest(check.description, catalog)
            message = f"{check.description} is not in inventory"
            if hints:
                message += f" (did you mean {' or '.join(hints)}?)"
            findings.append(_error(FindingCode.UNKNOWN_ITEM, message, check.line, suggestions=hints))
        elif item.quantity is not None:
            requested[check.sku] += item.quantity
    for sku, quantity in requested.items():
        stock = int(catalog[sku]["stock"])
        if stock == 0:
            findings.append(
                _error(FindingCode.OUT_OF_STOCK, f"{sku} is out of stock ({quantity:g} requested)", sku=sku, requested=quantity, stock=0)
            )
        elif quantity > stock:
            findings.append(
                _error(
                    FindingCode.INSUFFICIENT_STOCK,
                    f"{sku}: {quantity:g} requested across the invoice, only {stock} in stock",
                    sku=sku,
                    requested=quantity,
                    stock=stock,
                )
            )
    return findings


def check_arithmetic(invoice: Invoice, totals: ComputedTotals, currency: str) -> list[Finding]:
    findings = []

    def mismatch(label: str, stated: int | None, computed: int | None, line: int | None = None, field: str | None = None) -> None:
        if not _differs(stated, computed):
            return
        assert stated is not None and computed is not None
        diff = stated - computed
        direction = "overstated" if diff > 0 else "understated"
        findings.append(
            _error(
                FindingCode.ARITHMETIC,
                f"{label} {direction} by {format_money(abs(diff), currency)}: "
                f"stated {format_money(stated, currency)}, computed {format_money(computed, currency)}",
                line,
                field=field or label.lower(),
                stated_cents=stated,
                computed_cents=computed,
            )
        )

    for n, (item, computed) in enumerate(zip(invoice.line_items, totals.line_amounts_cents, strict=True), start=1):
        mismatch(f"{item.description} amount", cents(item.stated_amount), computed, n, field="line_amount")
    mismatch("Subtotal", cents(invoice.stated_subtotal), totals.subtotal_cents)
    if invoice.stated_tax_rate is not None and invoice.stated_tax_amount is not None and totals.subtotal_cents is not None:
        taxable = totals.subtotal_cents - discount_cents(invoice)
        mismatch("Tax", cents(invoice.stated_tax_amount), _tax_from_rate(taxable, invoice.stated_tax_rate))
    mismatch("Total", cents(invoice.stated_total), totals.total_cents)
    return findings


def check_discount(invoice: Invoice, totals: ComputedTotals, currency: str) -> list[Finding]:
    discount, subtotal = discount_cents(invoice), totals.subtotal_cents
    if discount == 0 or subtotal is None or discount < subtotal:
        return []
    return [
        _error(
            FindingCode.INVALID_DISCOUNT,
            f"Discount {format_money(discount, currency)} is not less than the subtotal {format_money(subtotal, currency)}",
            discount_cents=discount,
            subtotal_cents=subtotal,
        )
    ]


_NET_TERMS = re.compile(r"\bnet\s*(\d+)\b", re.IGNORECASE)


def check_due_date(invoice: Invoice) -> list[Finding]:
    """A due date that is not a date, comes before the invoice date, or comes well before the Net terms
    is a pressure tactic worth a strict review. A due date later than the terms is the vendor's loss."""
    if invoice.due_date is None:
        return []
    due = parse_date(invoice.due_date)
    if due is None:
        return [_warning(FindingCode.DUE_DATE, f"Due date '{invoice.due_date}' is not a date", due_date=invoice.due_date)]
    issued = parse_date(invoice.invoice_date)
    if issued is None:
        return []
    if due < issued:
        return [
            _warning(
                FindingCode.DUE_DATE,
                f"Due date {due.isoformat()} is before the invoice date {issued.isoformat()}",
                due_date=due.isoformat(),
                invoice_date=issued.isoformat(),
            )
        ]
    terms = _NET_TERMS.search(invoice.payment_terms or "")
    if terms is None:
        return []
    net_days, days = int(terms.group(1)), (due - issued).days
    if issued + timedelta(days=net_days - config.DUE_DATE_TOLERANCE_DAYS) <= due:
        return []
    return [
        _warning(
            FindingCode.DUE_DATE,
            f"Due date {due.isoformat()} is {days} day{'s' * (days != 1)} after the invoice date, "
            f"but the terms say Net {net_days}",
            due_date=due.isoformat(),
            invoice_date=issued.isoformat(),
            net_days=net_days,
        )
    ]


def check_prices(lines: list[LineCheck], invoice: Invoice, catalog: Catalog, currency: str) -> list[Finding]:
    """Above-catalog prices go to human review. Only for USD invoices and items with a catalog price."""
    if currency != "USD":
        return []
    findings = []
    for check, item in zip(lines, invoice.line_items, strict=True):
        if check.sku is None or item.unit_price is None:
            continue
        catalog_price = catalog[check.sku]["unit_price"]
        if catalog_price is None:
            continue
        invoice_cents, catalog_cents = cents(item.unit_price), cents(catalog_price)
        assert invoice_cents is not None and catalog_cents is not None
        if invoice_cents > catalog_cents:
            quantity = item.quantity if item.quantity and item.quantity > 0 else 0
            over = int((invoice_cents - catalog_cents) * to_decimal(quantity))
            findings.append(
                _warning(
                    FindingCode.PRICE_ABOVE_CATALOG,
                    f"{check.description}: {format_money(invoice_cents)} vs catalog {format_money(catalog_cents)}",
                    check.line,
                    sku=check.sku,
                    invoice_price_cents=invoice_cents,
                    catalog_price_cents=catalog_cents,
                    overcharge_cents=over,
                )
            )
    return findings


def check_currency(invoice: Invoice) -> list[Finding]:
    currency = normalize_currency(invoice.currency)
    if currency == "USD":
        return []
    return [
        _warning(
            FindingCode.NON_USD_CURRENCY,
            f"Invoice is in {currency}, not USD; no FX conversion is done",
            currency=currency,
        )
    ]


def risk_findings(invoice: Invoice) -> list[Finding]:
    return [
        _warning(FindingCode.RISK_SIGNAL, f"{signal.description} (“{signal.quote}”)", quote=signal.quote)
        for signal in invoice.risk_signals
    ]


def run_rules(invoice: Invoice, lines: list[LineCheck], catalog: Catalog) -> tuple[list[Finding], ComputedTotals]:
    currency = normalize_currency(invoice.currency)
    totals = compute_totals(invoice)
    findings = [
        *check_required(invoice),
        *check_quantities_and_prices(invoice),
        *check_items_and_stock(lines, invoice, catalog),
        *check_arithmetic(invoice, totals, currency),
        *check_discount(invoice, totals, currency),
        *check_prices(lines, invoice, catalog, currency),
        *check_currency(invoice),
        *check_due_date(invoice),
        *risk_findings(invoice),
    ]
    return findings, totals
