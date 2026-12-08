"""Arithmetic and reconciliation rules verified against Minimax RS API fixtures.

Uses decimal.Decimal with ROUND_HALF_UP internally to avoid IEEE-754 binary float drift.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from ..minimax.schemas import IssuedInvoice

_CENT = Decimal("0.01")
_HUNDRED = Decimal("100")
_ONE = Decimal("1")


def _dec(value: float | int | str | Decimal) -> Decimal:
	if isinstance(value, Decimal):
		return value
	return Decimal(str(value))


def round2(value: float | int | str | Decimal) -> float:
	return float(_dec(value).quantize(_CENT, rounding=ROUND_HALF_UP))


def compute_row_value(price: float, quantity: float, discount_percent: float = 0.0) -> float:
	"""Net row value: Price * Quantity * (1 - DiscountPercent / 100)."""
	net = _dec(price) * _dec(quantity) * (_ONE - _dec(discount_percent) / _HUNDRED)
	return float(net.quantize(_CENT, rounding=ROUND_HALF_UP))


def compute_row_price_with_vat(price: float, vat_percent: float) -> float:
	"""Unit price with VAT BEFORE discount (verified in IF-2026-1 and T4 2026-12)."""
	gross_unit = _dec(price) * (_ONE + _dec(vat_percent) / _HUNDRED)
	return float(gross_unit.quantize(_CENT, rounding=ROUND_HALF_UP))


def compute_row_gross_with_vat(value: float, vat_percent: float) -> float:
	gross = _dec(value) * (_ONE + _dec(vat_percent) / _HUNDRED)
	return float(gross.quantize(_CENT, rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class InvoiceMathSummary:
	regular_net_total: float
	regular_gross_total: float
	advance_deduction_gross: float
	expected_invoice_value: float
	expected_remaining_to_pay: float


def summarize_issued_invoice_math(invoice: IssuedInvoice) -> InvoiceMathSummary:
	"""Recompute Minimax invoice totals from its rows.

	Verified invariants:
	- Advance deduction rows have quantity < 0 and VatAccountingType == '3.9' (or AdvancePaymentIssuedInvoiceRow).
	- InvoiceValue is total with VAT BEFORE deducting advance rows (for non-advance invoices).
	- PaidValue includes credited advance; IssuedInvoicePaymentMethods[].Amount is the remaining balance.
	"""
	regular_net = Decimal("0")
	regular_gross = Decimal("0")
	advance_gross = Decimal("0")

	for row in invoice.rows:
		is_advance_deduction = row.quantity < 0 and (
			row.vat_accounting_type == "3.9" or row.advance_payment_row is not None
		)
		row_val = _dec(row.value)
		row_gross = (abs(row_val) * (_ONE + _dec(row.vat_percent) / _HUNDRED)).quantize(
			_CENT, rounding=ROUND_HALF_UP
		)
		if is_advance_deduction:
			advance_gross += row_gross
		else:
			regular_net += row_val
			regular_gross += (row_val * (_ONE + _dec(row.vat_percent) / _HUNDRED)).quantize(
				_CENT, rounding=ROUND_HALF_UP
			)

	reg_net_f = float(regular_net.quantize(_CENT, rounding=ROUND_HALF_UP))
	reg_gross_f = float(regular_gross.quantize(_CENT, rounding=ROUND_HALF_UP))
	adv_gross_f = float(advance_gross.quantize(_CENT, rounding=ROUND_HALF_UP))

	# Advance invoices (e.g. AV-*) report InvoiceValue == 0.0 and full amount in PaidValue / PaymentMethods (AlreadyPaid="D").
	if invoice.payment_status == "Avans":
		expected_invoice_value = 0.0
		expected_remaining = reg_gross_f
	else:
		expected_invoice_value = reg_gross_f
		rem = max(Decimal("0"), regular_gross - advance_gross)
		expected_remaining = float(rem.quantize(_CENT, rounding=ROUND_HALF_UP))

	return InvoiceMathSummary(
		regular_net_total=reg_net_f,
		regular_gross_total=reg_gross_f,
		advance_deduction_gross=adv_gross_f,
		expected_invoice_value=expected_invoice_value,
		expected_remaining_to_pay=expected_remaining,
	)


def reconcile_grand_total(
	erp_grand_total: float,
	minimax_invoice_value: float,
	*,
	tolerance: float = 0.02,
) -> bool:
	diff = abs(
		_dec(erp_grand_total).quantize(_CENT, rounding=ROUND_HALF_UP)
		- _dec(minimax_invoice_value).quantize(_CENT, rounding=ROUND_HALF_UP)
	)
	return diff <= _dec(tolerance)
