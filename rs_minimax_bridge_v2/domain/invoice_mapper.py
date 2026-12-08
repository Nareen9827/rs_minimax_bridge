"""Pure payload builders for Minimax RS API (multi-company, zero hardcoded IDs)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .invoice_math import round2


@dataclass(frozen=True)
class OrgDefaults:
	"""Organisation-specific reference IDs loaded from Minimax Settings."""

	currency_id: int
	issued_invoice_report_template_id: int
	proforma_report_template_id: int | None = None
	advance_report_template_id: int | None = None
	delivery_note_report_template_id: int | None = None
	default_document_numbering_id: int | None = None
	proforma_document_numbering_id: int | None = None
	advance_document_numbering_id: int | None = None
	default_warehouse_id: int | None = None
	default_payment_method_id: int | None = None
	default_country_id: int | None = None


@dataclass(frozen=True)
class InvoiceLineInput:
	item_id: int
	quantity: float
	price_net: float
	vat_rate_id: int
	vat_percent: float
	unit_of_measurement: str = "kom"
	discount_percent: float = 0.0
	item_name: str | None = None
	description: str | None = None
	is_stock_item: bool = False
	warehouse_id: int | None = None
	vat_accounting_type: str | None = None
	tax_exemption_reason_code: str | None = None
	advance_payment_row_id: int | None = None


@dataclass(frozen=True)
class InvoiceBuildInput:
	customer_id: int
	date_issued: str
	date_transaction: str
	date_due: str
	lines: list[InvoiceLineInput]
	grand_total: float
	invoice_type: str = "R"  # "R" (Issued / Advance Invoice) or "P" (Proforma)
	is_advance_invoice: bool = False
	currency_id: int | None = None
	exchange_rate: float = 1.0
	document_numbering_id: int | None = None
	payment_method_id: int | None = None
	document_reference: str | None = None
	original_document_type: str | None = None
	original_document_date: str | None = None
	notes: str | None = None
	prices_on_invoice: str = "N"
	already_paid: str | None = None
	paid_amount: float = 0.0


def _iso_datetime(date_str: str) -> str:
	text = date_str.strip()
	if "T" in text:
		return text
	return f"{text}T00:00:00"


def _select_template_id(doc: InvoiceBuildInput, defaults: OrgDefaults) -> int:
	if doc.invoice_type == "P" and defaults.proforma_report_template_id:
		return defaults.proforma_report_template_id
	if doc.is_advance_invoice and defaults.advance_report_template_id:
		return defaults.advance_report_template_id
	return defaults.issued_invoice_report_template_id


def _select_numbering_id(doc: InvoiceBuildInput, defaults: OrgDefaults) -> int | None:
	if doc.document_numbering_id is not None:
		return doc.document_numbering_id
	if doc.invoice_type == "P":
		return defaults.proforma_document_numbering_id
	if doc.is_advance_invoice and defaults.advance_document_numbering_id is not None:
		return defaults.advance_document_numbering_id
	return defaults.default_document_numbering_id


def build_issued_invoice_payload(doc: InvoiceBuildInput, defaults: OrgDefaults) -> dict[str, Any]:
	"""Build a Minimax POST /issuedinvoices payload from normalized ERP inputs."""
	if not doc.lines:
		raise ValueError("Invoice must have at least one line")
	if doc.invoice_type not in ("R", "P"):
		raise ValueError(f"Unsupported invoice_type: {doc.invoice_type!r}")

	currency_id = doc.currency_id or defaults.currency_id
	report_template_id = _select_template_id(doc, defaults)
	numbering_id = _select_numbering_id(doc, defaults)

	payload: dict[str, Any] = {
		"InvoiceType": doc.invoice_type,
		"Customer": {"ID": doc.customer_id},
		"DateIssued": _iso_datetime(doc.date_issued),
		"Datedue_placeholder": None,
	}
	payload.pop("Datedue_placeholder")

	# Proforma invoices (PF-) observed in fixtures have DateTransaction = null when omitted or can pass None,
	# while R invoices require DateTransaction.
	if doc.invoice_type == "P" and not doc.date_transaction:
		payload["DateTransaction"] = None
	else:
		payload["DateTransaction"] = _iso_datetime(doc.date_transaction)

	payload["DateDue"] = _iso_datetime(doc.date_due)
	payload["Currency"] = {"ID": currency_id}
	payload["IssuedInvoiceReportTemplate"] = {"ID": report_template_id}
	payload["PricesOnInvoice"] = doc.prices_on_invoice

	if doc.exchange_rate != 1.0:
		payload["ExchangeRate"] = float(doc.exchange_rate)
	if numbering_id is not None:
		payload["DocumentNumbering"] = {"ID": numbering_id}
	if defaults.delivery_note_report_template_id is not None:
		payload["DeliveryNoteReportTemplate"] = {"ID": defaults.delivery_note_report_template_id}
	if doc.document_reference:
		payload["DocumentReference"] = doc.document_reference
	if doc.original_document_type:
		payload["OriginalDocumentType"] = doc.original_document_type
	if doc.original_document_date:
		payload["OriginalDocumentDate"] = _iso_datetime(doc.original_document_date)
	if doc.notes:
		payload["Notes"] = doc.notes

	rows_payload: list[dict[str, Any]] = []
	for idx, line in enumerate(doc.lines, start=1):
		is_advance_deduction = line.advance_payment_row_id is not None
		qty = -abs(float(line.quantity)) if is_advance_deduction else float(line.quantity)

		row: dict[str, Any] = {
			"RowNumber": idx,
			"Item": {"ID": line.item_id},
			"Quantity": qty,
			"Price": float(line.price_net),
			"DiscountPercent": float(line.discount_percent),
			"UnitOfMeasurement": line.unit_of_measurement or "kom",
			# Verified in T3: VATPercent is required even when VatRate.ID is provided.
			"VATPercent": float(line.vat_percent),
			"VatRate": {"ID": line.vat_rate_id},
		}
		if line.item_name:
			row["ItemName"] = line.item_name.strip()
		if line.description:
			row["Description"] = line.description

		# Verified in fixtures: Service (S) and Advance (A) rows MUST have Warehouse omitted/null
		# even when the organisation has a default warehouse.
		if not is_advance_deduction and not doc.is_advance_invoice:
			wh_id = line.warehouse_id
			if wh_id is None and line.is_stock_item:
				wh_id = defaults.default_warehouse_id
			if wh_id is not None:
				row["Warehouse"] = {"ID": wh_id}

		vat_acc = line.vat_accounting_type
		if vat_acc is None and (is_advance_deduction or doc.is_advance_invoice):
			vat_acc = "3.9"
		if vat_acc:
			row["VatAccountingType"] = vat_acc

		if line.tax_exemption_reason_code:
			row["TaxExemptionReasonCode"] = line.tax_exemption_reason_code
		if line.advance_payment_row_id is not None:
			row["AdvancePaymentIssuedInvoiceRow"] = {"ID": line.advance_payment_row_id}

		rows_payload.append(row)

	payload["IssuedInvoiceRows"] = rows_payload

	pm_id = doc.payment_method_id or defaults.default_payment_method_id
	if doc.is_advance_invoice:
		pm_amount = round2(doc.grand_total)
		already_paid = doc.already_paid or "D"
	else:
		pm_amount = round2(max(0.0, doc.grand_total - doc.paid_amount))
		already_paid = doc.already_paid or "N"

	if pm_id is not None and pm_amount > 0.0:
		payload["IssuedInvoicePaymentMethods"] = [
			{
				"PaymentMethod": {"ID": pm_id},
				"Amount": pm_amount,
				"AlreadyPaid": already_paid,
			}
		]
	elif pm_amount == 0.0:
		# Verified in IF-2026-8 (100% advance deduction): IssuedInvoicePaymentMethods is []
		payload["IssuedInvoicePaymentMethods"] = []

	return payload


@dataclass(frozen=True)
class CustomerBuildInput:
	name: str
	address: str = ""
	postal_code: str = ""
	city: str = ""
	country_id: int | None = None
	tax_number: str | None = None
	registration_number: str | None = None
	subject_to_vat: str = "D"
	currency_id: int | None = None
	einvoice_issuing: str | None = None
	budget_user_number: str | None = None
	usage: str = "D"


def build_customer_payload(customer: CustomerBuildInput, defaults: OrgDefaults) -> dict[str, Any]:
	country_id = customer.country_id or defaults.default_country_id
	is_foreign = (
		country_id is not None
		and defaults.default_country_id is not None
		and country_id != defaults.default_country_id
	)
	einvoice_mode = customer.einvoice_issuing
	if einvoice_mode is None:
		# D3: Default to "SeNePripravlja" when auto-creating customers so `issue` does not
		# attempt automatic SEF dispatch unless the user explicitly sets "Ponudnik".
		einvoice_mode = "SeNePripravlja"

	payload: dict[str, Any] = {
		"Name": customer.name.strip(),
		"Address": customer.address.strip(),
		"PostalCode": customer.postal_code.strip(),
		"City": customer.city.strip(),
		"SubjectToVAT": customer.subject_to_vat,
		"EInvoiceIssuing": einvoice_mode,
		"Usage": customer.usage,
	}
	if country_id is not None:
		payload["Country"] = {"ID": country_id}
	currency_id = customer.currency_id or defaults.currency_id
	if currency_id is not None:
		payload["Currency"] = {"ID": currency_id}
	if customer.tax_number:
		payload["TaxNumber"] = customer.tax_number.strip()
	if customer.registration_number:
		payload["RegistrationNumber"] = customer.registration_number.strip()
	if customer.budget_user_number:
		payload["BudgetUserNumber"] = customer.budget_user_number.strip()
	return payload


@dataclass(frozen=True)
class ItemBuildInput:
	name: str
	code: str
	vat_rate_id: int
	item_type: str = "B"  # B=Goods, M=Material, S=Service, A=Advance
	unit_of_measurement: str = "kom"
	currency_id: int | None = None
	usage: str = "D"


def build_item_payload(item: ItemBuildInput, defaults: OrgDefaults) -> dict[str, Any]:
	clean_name = item.name.strip()
	return {
		"Title": clean_name,
		"Name": clean_name,
		"Code": item.code.strip(),
		"ItemType": item.item_type,
		"UnitOfMeasurement": item.unit_of_measurement or "kom",
		"VatRate": {"ID": item.vat_rate_id},
		"Currency": {"ID": item.currency_id or defaults.currency_id},
		"Usage": item.usage,
	}
