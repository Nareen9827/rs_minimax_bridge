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
	default_zero_vat_code: str = "O"
	require_exemption_code_for_zero_vat: bool = False
	default_forward_to_sef: str | None = None
	outbound_mode: str = "auto_issue"
	auto_issue_proforma: bool = True


def should_issue_automatically(
	*,
	outbound_mode: str,
	invoice_type: str,
	auto_issue_proforma: bool = True,
) -> bool:
	"""Return True if outbound sync should immediately call PUT .../actions/issue."""
	mode = (outbound_mode or "draft_only").strip().lower()
	if mode == "auto_issue":
		return True
	if invoice_type == "P" and auto_issue_proforma:
		return True
	return False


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
	vat_rate_code: str | None = None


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
	date_transaction_from: str | None = None
	invoice_for_period: bool = False
	date_credit_note: str | None = None
	reverse_reason: str | None = None
	debit_note: bool = False
	debit_note_basis: str | None = None
	debit_note_basis_date: str | None = None
	forward_to_sef: str | None = None
	base_grand_total: float | None = None


def _iso_date_only(date_str: str | None) -> str | None:
	if not date_str:
		return None
	text = date_str.strip()
	if not text:
		return None
	return text.split("T", 1)[0].strip() or None


def validate_pdv_2027_compliance(
	doc: InvoiceBuildInput,
	*,
	require_exemption_code_for_zero_vat: bool = False,
) -> list[str]:
	"""Validate Serbian PDV 2027 / SEF compliance rules locally before calling Minimax API."""
	errors: list[str] = []

	dt_from = _iso_date_only(doc.date_transaction_from)
	dt_to = _iso_date_only(doc.date_transaction)
	if dt_from and dt_to and dt_from > dt_to:
		errors.append(f"DateTransactionFrom ({dt_from}) cannot be after DateTransaction ({dt_to})")

	is_credit_or_debit = bool(_iso_date_only(doc.date_credit_note) or doc.debit_note)
	if (doc.invoice_for_period or (dt_from and dt_to and dt_from != dt_to)) and not is_credit_or_debit:
		errors.append(
			"InvoiceForPeriod / DateTransactionFrom range is only allowed by Minimax RS on credit notes or debit notes"
		)

	has_orig_meta = bool(
		(doc.original_document_type and doc.original_document_type.strip())
		or _iso_date_only(doc.original_document_date)
	)
	if has_orig_meta and not (doc.document_reference or "").strip():
		errors.append("OriginalDocumentType / OriginalDocumentDate requires DocumentReference for SEF compliance")

	if doc.debit_note and not (doc.document_reference or "").strip():
		errors.append("DebitNote requires DocumentReference to the original invoice for SEF compliance")

	for idx, line in enumerate(doc.lines, start=1):
		exemption = (line.tax_exemption_reason_code or "").strip()
		rate_code = (line.vat_rate_code or "").strip().upper()
		if exemption and any(ch.isspace() for ch in exemption):
			errors.append(f"Row {idx}: TaxExemptionReasonCode '{exemption}' must not contain whitespace")
		if exemption and round2(line.vat_percent) > 0.0:
			errors.append(
				f"Row {idx}: TaxExemptionReasonCode '{exemption}' cannot be used when VATPercent > 0 ({line.vat_percent}%)"
			)
		if rate_code == "N" and exemption:
			errors.append(
				f"Row {idx}: Minimax VatRate 'N' forbids TaxExemptionReasonCode (Šifra osnova ne sme biti uneta)"
			)
		if (
			require_exemption_code_for_zero_vat
			and doc.invoice_type == "R"
			and round2(line.vat_percent) == 0.0
			and rate_code != "N"
			and not exemption
		):
			errors.append(
				f"Row {idx}: 0% VAT line on official invoice (R) requires SEF TaxExemptionReasonCode "
				"(e.g. PDV-RS-24-1-1, PDV-RS-10-2-3)"
			)

	return errors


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

	compliance_errors = validate_pdv_2027_compliance(
		doc,
		require_exemption_code_for_zero_vat=defaults.require_exemption_code_for_zero_vat,
	)
	if compliance_errors:
		raise ValueError("; ".join(compliance_errors))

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
	if doc.invoice_type == "R":
		fwd_to_sef = (doc.forward_to_sef or defaults.default_forward_to_sef or "").strip()
		if fwd_to_sef:
			# Verified in t20_1a_v2_issue & t20_1b_v2_issue: SEF-connected orgs require ForwardToSEF on R invoices.
			payload["ForwardToSEF"] = fwd_to_sef

	if doc.exchange_rate != 1.0:
		payload["ExchangeRate"] = float(doc.exchange_rate)
	if numbering_id is not None:
		payload["DocumentNumbering"] = {"ID": numbering_id}
	if defaults.delivery_note_report_template_id is not None:
		payload["DeliveryNoteReportTemplate"] = {"ID": defaults.delivery_note_report_template_id}

	dt_from_only = _iso_date_only(doc.date_transaction_from)
	dt_to_only = _iso_date_only(doc.date_transaction)
	is_credit_or_debit = bool(_iso_date_only(doc.date_credit_note) or doc.debit_note)
	if dt_from_only and is_credit_or_debit:
		payload["DateTransactionFrom"] = _iso_datetime(dt_from_only)
	if is_credit_or_debit and (doc.invoice_for_period or (dt_from_only and dt_to_only and dt_from_only != dt_to_only)):
		payload["InvoiceForPeriod"] = "D"
		if "DateTransactionFrom" not in payload and dt_to_only:
			payload["DateTransactionFrom"] = _iso_datetime(dt_to_only)

	doc_ref = (doc.document_reference or "").strip()
	if doc_ref:
		payload["DocumentReference"] = doc_ref
	orig_doc_type = (doc.original_document_type or "").strip()
	if orig_doc_type:
		payload["OriginalDocumentType"] = orig_doc_type
	if doc.original_document_date and _iso_date_only(doc.original_document_date):
		payload["OriginalDocumentDate"] = _iso_datetime(doc.original_document_date)
	# UNVERIFIED: DateCreditNote, ReverseReason, and DebitNote fields on POST /issuedinvoices (G17/G20).
	if doc.date_credit_note and _iso_date_only(doc.date_credit_note):
		payload["DateCreditNote"] = _iso_datetime(doc.date_credit_note)
	if doc.reverse_reason and doc.reverse_reason.strip():
		payload["ReverseReason"] = doc.reverse_reason.strip()
	if doc.debit_note:
		payload["DebitNote"] = "D"
		if doc.debit_note_basis and doc.debit_note_basis.strip():
			payload["DebitNoteBasis"] = doc.debit_note_basis.strip()
		if doc.debit_note_basis_date and _iso_date_only(doc.debit_note_basis_date):
			payload["DebitNoteBasisDate"] = _iso_datetime(doc.debit_note_basis_date)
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

		vat_acc = (line.vat_accounting_type or "").strip() or None
		if vat_acc is None and (is_advance_deduction or doc.is_advance_invoice):
			vat_acc = "3.9"
		if vat_acc:
			row["VatAccountingType"] = vat_acc

		exemption_code = (line.tax_exemption_reason_code or "").strip()
		if exemption_code:
			row["TaxExemptionReasonCode"] = exemption_code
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
