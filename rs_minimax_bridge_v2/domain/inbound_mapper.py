"""Pure inbound mapping (Minimax ReceivedInvoice -> ERPNext Purchase Invoice Draft)
and automatic discovery of organisation reference defaults.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field

from ..minimax.schemas import (
	Currency,
	DocumentNumbering,
	PaymentMethod,
	ReceivedInvoice,
	ReceivedInvoiceAttachment,
	ReportTemplate,
	VatRate,
	Warehouse,
)
from .invoice_math import round2
from .ubl_parser import parse_sef_ubl_xml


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
class PurchaseInvoiceLineSpec:
	item_name: str
	description: str
	qty: float
	rate_net: float
	seller_item_id: str | None = None
	unit_code: str | None = None
	vat_percent: float = 0.0
	vat_category: str | None = None
	exemption_reason_code: str | None = None


@dataclass(frozen=True)
class PurchaseInvoiceTaxSpec:
	vat_percent: float
	vat_category: str | None
	taxable_amount: float
	tax_amount: float
	exemption_reason_code: str | None = None


@dataclass(frozen=True)
class PurchaseInvoiceAttachmentSpec:
	file_name: str
	mime_type: str
	content_base64: str


@dataclass(frozen=True)
class PurchaseInvoiceDraftSpec:
	"""Normalized specification for creating a Draft Purchase Invoice in ERPNext."""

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
	lines: list[PurchaseInvoiceLineSpec] = field(default_factory=list)
	taxes: list[PurchaseInvoiceTaxSpec] = field(default_factory=list)
	attachments: list[PurchaseInvoiceAttachmentSpec] = field(default_factory=list)
	discount_amount: float = 0.0
	is_return: bool = False
	xml_enriched: bool = False


def build_purchase_invoice_draft_spec(
	received: ReceivedInvoice,
	*,
	attachments: list[ReceivedInvoiceAttachment] | None = None,
	include_xml: bool = True,
	include_pdfs: bool = True,
) -> PurchaseInvoiceDraftSpec:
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

	pdf_specs: list[PurchaseInvoiceAttachmentSpec] = []
	if include_pdfs and attachments:
		for idx, att in enumerate(attachments, start=1):
			if not att.attachment_data:
				continue
			fname = att.file_name or ""
			mime = att.mime_type or ""
			if "pdf" in fname.lower() or "pdf" in mime.lower():
				pdf_specs.append(
					PurchaseInvoiceAttachmentSpec(
						file_name=fname or f"minimax_{received.received_invoice_id}_{idx}.pdf",
						mime_type=mime or "application/pdf",
						content_base64=att.attachment_data,
					)
				)

	line_specs: list[PurchaseInvoiceLineSpec] = []
	tax_specs: list[PurchaseInvoiceTaxSpec] = []
	doc_discount = 0.0
	xml_enriched = False
	is_return = False

	if include_xml and attachments:
		parsed = None
		for att in attachments:
			if not att.attachment_data:
				continue
			fname = att.file_name or ""
			mime = att.mime_type or ""
			if "xml" in fname.lower() or "xml" in mime.lower():
				try:
					raw_bytes = base64.b64decode(att.attachment_data)
				except (ValueError, TypeError):
					raw_bytes = b""
				if raw_bytes:
					parsed = parse_sef_ubl_xml(raw_bytes)
				if parsed is not None:
					break

		if parsed is not None and parsed.lines:
			cand_lines = [
				PurchaseInvoiceLineSpec(
					item_name=ln.name,
					description=ln.description or ln.name,
					qty=ln.quantity,
					rate_net=ln.unit_price_net,
					seller_item_id=ln.seller_item_id,
					unit_code=ln.unit_code,
					vat_percent=ln.vat_percent,
					vat_category=ln.vat_category,
					exemption_reason_code=ln.exemption_reason_code,
				)
				for ln in parsed.lines
			]
			if parsed.charge_total_amount > 0.005:
				cand_lines.append(
					PurchaseInvoiceLineSpec(
						item_name="Dodatni trošak",
						description="Dodatni trošak (SEF ChargeTotalAmount)",
						qty=1.0,
						rate_net=round2(parsed.charge_total_amount),
					)
				)
			cand_discount = round2(parsed.allowance_total_amount) if parsed.allowance_total_amount > 0.005 else 0.0
			cand_taxes: list[PurchaseInvoiceTaxSpec] = []
			exemptions: list[str] = []
			for st in parsed.tax_subtotals:
				if abs(st.tax_amount) > 0.005:
					cand_taxes.append(
						PurchaseInvoiceTaxSpec(
							vat_percent=st.vat_percent,
							vat_category=st.vat_category,
							taxable_amount=st.taxable_amount,
							tax_amount=st.tax_amount,
							exemption_reason_code=st.exemption_reason_code,
						)
					)
				elif st.exemption_reason_code:
					exemptions.append(
						f"PDV 0% ({st.vat_category or '-'} / {st.exemption_reason_code}): "
						f"{st.taxable_amount:.2f}"
					)

			calc_net = round2(sum(ln.qty * ln.rate_net for ln in cand_lines) - cand_discount)
			calc_tax = round2(sum(tx.tax_amount for tx in cand_taxes))
			reconciled = abs(round2(calc_net + calc_tax) - amount) <= 0.05
			if (
				not reconciled
				and abs(parsed.payable_rounding_amount) > 0.005
				and abs(round2(calc_net + calc_tax + parsed.payable_rounding_amount) - amount) <= 0.05
			):
				cand_lines.append(
					PurchaseInvoiceLineSpec(
						item_name="Zaokruženje",
						description="SEF PayableRoundingAmount",
						qty=1.0,
						rate_net=round2(parsed.payable_rounding_amount),
					)
				)
				reconciled = True

			if reconciled and parsed.prepaid_amount <= 0.005:
				line_specs = cand_lines
				tax_specs = cand_taxes
				doc_discount = cand_discount
				xml_enriched = True
				is_return = bool(parsed.document_type == "CreditNote" and amount < 0)
				if exemptions:
					remarks_parts.append("; ".join(exemptions))
			else:
				item_preview = ", ".join(ln.name for ln in parsed.lines[:5])
				if len(parsed.lines) > 5:
					item_preview += f" (+{len(parsed.lines) - 5})"
				tax_preview = ", ".join(
					f"{st.vat_percent:g}%={st.tax_amount:.2f}" for st in parsed.tax_subtotals
				)
				remarks_parts.append(
					f"SEF XML summary (reconciliation fallback, TaxInclusive={parsed.tax_inclusive_amount:.2f}, "
					f"Prepaid={parsed.prepaid_amount:.2f}): Items=[{item_preview}]; PDV=[{tax_preview}]"
				)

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
		lines=line_specs,
		taxes=tax_specs,
		attachments=pdf_specs,
		discount_amount=doc_discount,
		is_return=is_return,
		xml_enriched=xml_enriched,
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


def _is_special_vat_label(label: str) -> bool:
	low = (label or "").lower()
	return any(tok in low for tok in ("uvoz", "import", "avans", "advance"))


def select_input_vat_account(
	*,
	vat_percent: float,
	configured_20_account: str | None,
	configured_10_account: str | None,
	purchase_tax_templates: list[tuple[str, str, float]],
	company_tax_accounts: list[tuple[str, str | None]],
) -> str | None:
	"""Resolve the ERPNext Input VAT Account for a given SEF VAT percentage (e.g. 20% or 10%)."""
	target = round2(vat_percent)
	if target <= 0.0:
		return None

	if target == 20.0 and configured_20_account:
		return configured_20_account
	if target == 10.0 and configured_10_account:
		return configured_10_account

	matching_tpl = [
		(tpl_name, acc_head)
		for tpl_name, acc_head, rate in purchase_tax_templates
		if acc_head and round2(rate) == target
	]
	non_special_tpl = [
		acc_head
		for tpl_name, acc_head in matching_tpl
		if not _is_special_vat_label(tpl_name) and not _is_special_vat_label(acc_head)
	]
	if non_special_tpl:
		return non_special_tpl[0]
	if matching_tpl:
		return matching_tpl[0][1]

	rate_token = str(int(round(target)))
	matched_accounts = [
		(acc_name, root_type)
		for acc_name, root_type in company_tax_accounts
		if acc_name and rate_token in acc_name
	]
	if not matched_accounts:
		return None

	def _rank(item: tuple[str, str | None]) -> tuple[int, int, str]:
		acc_name, root_type = item
		return (
			0 if root_type == "Asset" else 1,
			1 if _is_special_vat_label(acc_name) else 0,
			acc_name,
		)

	matched_accounts.sort(key=_rank)
	return matched_accounts[0][0]
