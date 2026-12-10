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


def compute_net_from_gross(gross: float, vat_percent: float) -> float:
	"""Convert VAT-inclusive gross amount to net amount using ROUND_HALF_UP."""
	divisor = _ONE + (_dec(vat_percent) / _HUNDRED)
	if divisor <= 0:
		return round2(gross)
	return float((_dec(gross) / divisor).quantize(_CENT, rounding=ROUND_HALF_UP))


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
	# Foreign-currency invoices (verified in t20_3a_issue.json, EUR @ 117.15) report Row.Value & PaymentMethods.Amount
	# in invoice currency (EUR), while InvoiceValue is in domestic currency (RSD).
	if invoice.payment_status == "Avans":
		expected_invoice_value = 0.0
		expected_remaining = reg_gross_f
	else:
		fx_rate = _dec(invoice.exchange_rate) if (invoice.exchange_rate and invoice.exchange_rate != 1.0) else _ONE
		expected_invoice_value = float((regular_gross * fx_rate).quantize(_CENT, rounding=ROUND_HALF_UP))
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


def expected_minimax_domestic_total(
	*,
	base_grand_total: float,
	is_advance: bool,
	remote_status: str | None,
) -> float:
	"""Return expected Minimax InvoiceValue/draft domestic total for reconciliation.

	Verified in t20_3b_av_v2_issue.json / AV-2026-1: issued advance invoices report
	InvoiceValue == 0.0, whereas drafts (Status='O') have full row/payment totals.
	"""
	if is_advance and remote_status == "I":
		return 0.0
	return round2(base_grand_total)


def calculate_draft_domestic_total(invoice: IssuedInvoice) -> float | None:
	"""Compute domestic-currency total of a Minimax IssuedInvoice (draft or issued)."""
	if invoice.status == "I":
		return round2(invoice.invoice_value)
	if invoice.status == "O":
		if invoice.rows:
			return summarize_issued_invoice_math(invoice).expected_invoice_value
		if invoice.payment_methods:
			return round2(sum(pm.amount_domestic for pm in invoice.payment_methods))
		return None
	return None
