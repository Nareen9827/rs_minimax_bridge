"""Pure inbound mapping (Minimax ReceivedInvoice -> ERPNext Purchase Invoice Draft)
and automatic discovery of organisation reference defaults.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..minimax.schemas import (
	Currency,
	DocumentNumbering,
	PaymentMethod,
	ReceivedInvoice,
	ReportTemplate,
	VatRate,
	Warehouse,
)
from .invoice_math import round2


def truncate_data_field(value: str | None, max_len: int = 140) -> str:
	"""Trim whitespace and cap a string to Frappe Data field length without trailing spaces."""
	text = (value or "").strip()
	if len(text) <= max_len:
		return text
	return text[:max_len].rstrip()


def _iso_date_only(value: str | None) -> str | None:
	if not value:
		return None
	return value.split("T", 1)[0].strip() or None


@dataclass(frozen=True)
class PurchaseInvoiceDraftSpec:
	"""Normalized specification for creating a Draft Purchase Invoice in ERPNext.

	Verified in T8 (t8_detail.json): Minimax GET /receivedinvoices/{id} returns
	header totals (InvoiceAmount) without line items; /rows and /expenses return 404.
	Therefore ERPNext receives a 1-line summary Draft Purchase Invoice for accountant review.
	"""

	minimax_received_invoice_id: int
	minimax_supplier_id: int | None
	supplier_name: str
	bill_no: str
	bill_date: str | None
	posting_date: str | None
	due_date: str | None
	currency_code: str | None
	total_amount: float
	paid_amount: float
	payment_status: str | None
	row_version: str | None
	remarks: str
	exchange_rate: float | None = None


def build_purchase_invoice_draft_spec(received: ReceivedInvoice) -> PurchaseInvoiceDraftSpec:
	supplier_id = received.customer.id if received.customer else None
	raw_supplier_name = (received.customer.name if received.customer else None) or "Unknown Minimax Supplier"
	supplier_name = truncate_data_field(raw_supplier_name, 140) or "Unknown Minimax Supplier"
	bill_no = truncate_data_field(received.document_reference, 140) or f"MM-RCV-{received.received_invoice_id}"
	bill_date = _iso_date_only(received.date_issued)
	posting_date = _iso_date_only(received.date_received) or bill_date
	due_date = _iso_date_only(received.date_due) or posting_date
	currency_code = received.currency.name if received.currency else None
	amount = round2(received.invoice_amount or received.invoice_value)
	domestic_amount = (
		received.invoice_amount_domestic
		if (
			received.invoice_amount_domestic > 0
			and abs(received.invoice_amount_domestic - received.invoice_amount) > 0.01
		)
		else received.invoice_value
	)
	if (
		received.invoice_amount > 0
		and domestic_amount > 0
		and abs(domestic_amount - received.invoice_amount) > 0.01
	):
		exchange_rate: float | None = round(domestic_amount / received.invoice_amount, 6)
	else:
		exchange_rate = None

	remarks_parts = [f"Imported from Minimax ReceivedInvoice #{received.received_invoice_id}"]
	if raw_supplier_name.strip() != supplier_name:
		remarks_parts.append(f"Full Supplier Name: {raw_supplier_name.strip()}")
	if received.notes:
		remarks_parts.append(received.notes)

	return PurchaseInvoiceDraftSpec(
		minimax_received_invoice_id=received.received_invoice_id,
		minimax_supplier_id=supplier_id,
		supplier_name=supplier_name,
		bill_no=bill_no,
		bill_date=bill_date,
		posting_date=posting_date,
		due_date=due_date,
		currency_code=currency_code,
		total_amount=amount,
		paid_amount=round2(received.paid_value),
		payment_status=received.payment_status,
		row_version=received.row_version,
		remarks=" | ".join(remarks_parts),
		exchange_rate=exchange_rate,
	)


@dataclass(frozen=True)
class DiscoveredDefaults:
	"""Best-effort defaults inferred from an organisation's live Minimax catalogs."""

	currency_id: int | None
	issued_invoice_template_id: int | None
	proforma_template_id: int | None
	delivery_note_template_id: int | None
	default_payment_method_id: int | None
	default_warehouse_id: int | None
	default_numbering_id: int | None
	proforma_numbering_id: int | None


def discover_organisation_defaults(
	*,
	company_currency_code: str,
	currencies: list[Currency],
	report_templates: list[ReportTemplate],
	payment_methods: list[PaymentMethod],
	warehouses: list[Warehouse],
	numberings: list[DocumentNumbering],
) -> DiscoveredDefaults:
	target_ccy = (company_currency_code or "RSD").strip().upper()
	currency_id = next((c.currency_id for c in currencies if c.code.upper() == target_ccy), None)

	def _pick_template(display_type: str) -> int | None:
		matches = [t for t in report_templates if (t.display_type or "").upper() == display_type]
		default_match = next((t for t in matches if t.is_default), None)
		picked = default_match or (matches[0] if matches else None)
		return picked.report_template_id if picked else None

	# Type "T" = Tekući račun (bank transfer), verified in t2_payment_methods.json.
	bank_pms = [pm for pm in payment_methods if (pm.type_code or "").upper() == "T" and pm.usage != "N"]
	default_pm = (
		next((pm for pm in bank_pms if pm.is_default), None)
		or (bank_pms[0] if bank_pms else None)
		or next((pm for pm in payment_methods if pm.is_default), None)
	)

	# Only auto-pick warehouse if the org has a single unambiguous warehouse.
	warehouse_id = warehouses[0].warehouse_id if len(warehouses) == 1 else None

	r_numberings = [n for n in numberings if (n.document_type or "").upper() in ("R", "IR", "")]
	p_numberings = [n for n in numberings if (n.document_type or "").upper() in ("P", "PR")]
	default_num = r_numberings[0].document_numbering_id if len(r_numberings) == 1 else None
	proforma_num = p_numberings[0].document_numbering_id if len(p_numberings) == 1 else None

	return DiscoveredDefaults(
		currency_id=currency_id,
		issued_invoice_template_id=_pick_template("IR"),
		proforma_template_id=_pick_template("PR"),
		delivery_note_template_id=_pick_template("DO"),
		default_payment_method_id=default_pm.payment_method_id if default_pm else None,
		default_warehouse_id=warehouse_id,
		default_numbering_id=default_num,
		proforma_numbering_id=proforma_num,
	)


def match_vat_rate(
	vat_rates: list[VatRate],
	*,
	tax_percent: float,
	preferred_zero_code: str = "O",
) -> VatRate | None:
	"""Resolve a Minimax VatRate by tax percentage (and code for 0% rates: O/N/R)."""
	target = round2(tax_percent)
	candidates = [v for v in vat_rates if round2(v.percent) == target]
	if not candidates:
		return None
	if len(candidates) == 1:
		return candidates[0]
	preferred = next((v for v in candidates if v.code.upper() == preferred_zero_code.upper()), None)
	return preferred or candidates[0]


def select_payable_account_for_currency(
	*,
	invoice_currency: str,
	company_currency: str,
	supplier_accounts: list[tuple[str, str | None]],
	company_payable_accounts: list[tuple[str, str | None]],
) -> str | None:
	"""Pick a Payable account matching foreign invoice_currency (returns None for domestic)."""
	inv_ccy = (invoice_currency or "").strip().upper()
	comp_ccy = (company_currency or "").strip().upper()
	if not inv_ccy or inv_ccy == comp_ccy:
		return None
	for account_name, account_ccy in supplier_accounts:
		if account_name and (account_ccy or "").strip().upper() == inv_ccy:
			return account_name
	for account_name, account_ccy in company_payable_accounts:
		if account_name and (account_ccy or "").strip().upper() == inv_ccy:
			return account_name
	return None
