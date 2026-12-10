"""Pure Document Flow classification and policy rules (no frappe/network imports)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ..minimax.schemas import IssuedInvoice
from .invoice_mapper import InvoiceLineInput, should_issue_automatically
from .invoice_math import compute_net_from_gross


class FlowType(str, Enum):
	PROFORMA = "proforma"
	ADVANCE = "advance"
	REGULAR = "regular"
	FOREIGN = "foreign"
	CREDIT_NOTE = "credit_note"


@dataclass(frozen=True)
class FlowPolicy:
	"""Execution policy for an outbound Minimax document flow."""

	flow_type: FlowType
	invoice_type: str  # "P" or "R"
	is_advance: bool
	auto_issue: bool
	send_forward_to_sef: bool
	allow_date_transaction: bool
	allow_auto_enqueue: bool


def classify_sales_invoice_flow(
	*,
	invoice_type: str | None,
	is_advance: bool,
	is_return: bool,
	currency: str | None,
	company_currency: str | None,
) -> FlowType:
	if is_return:
		return FlowType.CREDIT_NOTE
	if (invoice_type or "R").strip().upper() == "P":
		return FlowType.PROFORMA
	if is_advance:
		return FlowType.ADVANCE
	ccy = (currency or "").strip().upper()
	comp_ccy = (company_currency or "").strip().upper()
	if ccy and comp_ccy and ccy != comp_ccy:
		return FlowType.FOREIGN
	return FlowType.REGULAR


def classify_document_flow(
	*,
	reference_doctype: str,
	invoice_type: str | None = None,
	is_advance: bool = False,
	is_return: bool = False,
	currency: str | None = None,
	company_currency: str | None = None,
) -> FlowType:
	dt = (reference_doctype or "Sales Invoice").strip()
	if dt == "Quotation":
		return FlowType.PROFORMA
	if dt == "Payment Entry":
		return FlowType.ADVANCE
	return classify_sales_invoice_flow(
		invoice_type=invoice_type,
		is_advance=is_advance,
		is_return=is_return,
		currency=currency,
		company_currency=company_currency,
	)


def resolve_flow_policy(
	flow_type: FlowType | str,
	*,
	outbound_mode: str = "draft_only",
	auto_issue_proforma: bool = True,
) -> FlowPolicy:
	if isinstance(flow_type, FlowType):
		flow = flow_type
	else:
		raw = (flow_type or "").strip().lower()
		try:
			flow = FlowType(raw)
		except ValueError:
			flow = FlowType.REGULAR

	if flow == FlowType.PROFORMA:
		return FlowPolicy(
			flow_type=flow,
			invoice_type="P",
			is_advance=False,
			auto_issue=should_issue_automatically(
				outbound_mode=outbound_mode,
				invoice_type="P",
				auto_issue_proforma=auto_issue_proforma,
			),
			send_forward_to_sef=False,
			allow_date_transaction=False,
			allow_auto_enqueue=True,
		)

	if flow == FlowType.ADVANCE:
		return FlowPolicy(
			flow_type=flow,
			invoice_type="R",
			is_advance=True,
			auto_issue=should_issue_automatically(
				outbound_mode=outbound_mode,
				invoice_type="R",
				auto_issue_proforma=auto_issue_proforma,
			),
			send_forward_to_sef=True,
			allow_date_transaction=True,
			allow_auto_enqueue=False,
		)

	if flow == FlowType.CREDIT_NOTE:
		return FlowPolicy(
			flow_type=flow,
			invoice_type="R",
			is_advance=False,
			auto_issue=False,
			send_forward_to_sef=True,
			allow_date_transaction=True,
			allow_auto_enqueue=False,
		)

	return FlowPolicy(
		flow_type=flow,
		invoice_type="R",
		is_advance=False,
		auto_issue=should_issue_automatically(
			outbound_mode=outbound_mode,
			invoice_type="R",
			auto_issue_proforma=auto_issue_proforma,
		),
		send_forward_to_sef=True,
		allow_date_transaction=True,
		allow_auto_enqueue=True,
	)


def should_auto_enqueue_quotation(*, quotation_to: str | None, skip_sync: bool) -> bool:
	return (quotation_to or "").strip() == "Customer" and not bool(skip_sync)


def _date_only(value: str | None) -> str | None:
	if not value:
		return None
	text = str(value).strip()
	if not text:
		return None
	return text.split("T", 1)[0].strip() or None


def build_proforma_reference_for_sales_invoice(
	*,
	proforma_number: str | None,
	proforma_date: str | None,
	existing_doc_ref: str | None,
	existing_orig_type: str | None,
	existing_orig_date: str | None,
) -> tuple[str | None, str | None, str | None]:
	"""Auto-fill SEF AAB proforma reference unless user already entered a reference."""
	if (existing_doc_ref or "").strip() or (existing_orig_type or "").strip():
		return existing_doc_ref, existing_orig_type, existing_orig_date

	pf_num = (proforma_number or "").strip()
	if not pf_num:
		return existing_doc_ref, existing_orig_type, existing_orig_date

	return pf_num, "AAB", _date_only(proforma_date)


def resolve_pdv_fields_with_template(
	*,
	row_zero_code: str | None,
	row_vat_acc: str | None,
	row_exemption: str | None,
	tpl_zero_code: str | None,
	tpl_vat_acc: str | None,
	tpl_exemption: str | None,
	doc_zero_code: str | None,
	doc_vat_acc: str | None,
	doc_exemption: str | None,
	default_zero_code: str = "O",
) -> tuple[str, str | None, str | None]:
	"""Resolve (zero_vat_code, vat_accounting_type, tax_exemption_reason_code).

	Precedence: Row override > Item Tax Template > Document header > Org default.
	"""
	zero_raw = (
		(row_zero_code or "").strip()
		or (tpl_zero_code or "").strip()
		or (doc_zero_code or "").strip()
		or (default_zero_code or "O").strip()
		or "O"
	)
	vat_acc = (
		(row_vat_acc or "").strip()
		or (tpl_vat_acc or "").strip()
		or (doc_vat_acc or "").strip()
		or None
	)
	exemption = (
		(row_exemption or "").strip()
		or (tpl_exemption or "").strip()
		or (doc_exemption or "").strip()
		or None
	)
	return zero_raw.upper(), vat_acc, exemption


def can_cancel_sales_invoice(
	*,
	minimax_status: str | None,
	allow_admin_override: bool = False,
) -> tuple[bool, str | None]:
	"""Block direct cancel of Sales Invoice already issued in Minimax (Status='I')."""
	if (minimax_status or "").strip().upper() == "I" and not allow_admin_override:
		return (
			False,
			"Cannot directly cancel Sales Invoice because it is already issued in Minimax (Status=I). "
			"Use Create -> Return / Credit Note instead.",
		)
	return True, None


@dataclass(frozen=True)
class AdvanceAllocationInput:
	"""Normalized ERPNext Sales Invoice Advance allocation pointing to an AV- Payment Entry."""

	payment_entry_name: str
	allocated_amount: float
	advance_row_id: int
	advance_number: str | None = None
	vat_percent: float = 20.0
	zero_vat_code: str | None = None
	tax_exemption_reason_code: str | None = None


def validate_advance_payment_entry(
	*,
	docstatus: int,
	payment_type: str | None,
	party_type: str | None,
	paid_amount: float,
	unallocated_amount: float,
	has_invoice_references: bool,
) -> list[str]:
	"""Validate whether a Payment Entry is eligible for Minimax Avansni račun (AV-)."""
	errors: list[str] = []
	if docstatus != 1:
		errors.append("Payment Entry must be submitted before creating an Advance Invoice (AV-).")
	if (payment_type or "").strip() != "Receive":
		errors.append("Advance Invoice (AV-) is only supported for Payment Type = 'Receive'.")
	if (party_type or "").strip() != "Customer":
		errors.append("Advance Invoice (AV-) is only supported for Party Type = 'Customer'.")
	if float(paid_amount or 0.0) <= 0.0:
		errors.append("Paid Amount must be positive to create an Advance Invoice (AV-).")
	if has_invoice_references and float(unallocated_amount or 0.0) <= 0.0:
		errors.append(
			"Payment Entry is already fully allocated against invoice references (Unallocated Amount = 0) "
			"and cannot be issued as a standalone Advance Invoice."
		)
	return errors


def build_advance_deduction_line(
	*,
	alloc: AdvanceAllocationInput,
	advance_item_id: int,
	vat_rate_id: int,
	vat_rate_code: str | None = None,
) -> InvoiceLineInput:
	"""Build a negative '-1' advance deduction line (VatAccountingType='3.9') for final Sales Invoice."""
	price_net = compute_net_from_gross(alloc.allocated_amount, alloc.vat_percent)
	adv_num = (alloc.advance_number or "").strip()
	return InvoiceLineInput(
		item_id=advance_item_id,
		quantity=1.0,
		price_net=price_net,
		vat_rate_id=vat_rate_id,
		vat_percent=alloc.vat_percent,
		unit_of_measurement="kom",
		item_name=f"Avans po {adv_num}" if adv_num else "Avans",
		description=f"Veza za avans broj: {adv_num}" if adv_num else None,
		is_stock_item=False,
		warehouse_id=None,
		vat_accounting_type="3.9",
		tax_exemption_reason_code=alloc.tax_exemption_reason_code,
		advance_payment_row_id=alloc.advance_row_id,
		vat_rate_code=vat_rate_code,
	)


def extract_advance_row_id_from_invoice(invoice: IssuedInvoice) -> int | None:
	"""Extract the Minimax IssuedInvoiceRowId of the advance line (VatAccountingType='3.9')."""
	preferred = next(
		(
			row.row_id
			for row in invoice.rows
			if row.row_id is not None and (row.vat_accounting_type == "3.9" or len(invoice.rows) == 1)
		),
		None,
	)
	if preferred is not None:
		return preferred
	return next((row.row_id for row in invoice.rows if row.row_id is not None), None)
