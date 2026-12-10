"""Pure inbound mapping (Minimax ReceivedInvoice -> ERPNext Purchase Invoice Draft)
and automatic discovery of organisation reference defaults.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from enum import Enum

from ..minimax.schemas import (
	Currency,
	DocumentNumbering,
	JournalEntry,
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
	expense_account_code: str | None = None
	forced_item_group: str | None = None


def should_create_erp_item_for_line(line: PurchaseInvoiceLineSpec) -> bool:
	"""Return False for journal accounting lines (e.g. '5503 - ...') so they never create Items."""
	return not bool((line.expense_account_code or "").strip())


@dataclass(frozen=True)
class PurchaseInvoiceTaxSpec:
	vat_percent: float
	vat_category: str | None
	taxable_amount: float
	tax_amount: float
	exemption_reason_code: str | None = None
	account_code: str | None = None


@dataclass(frozen=True)
class PurchaseInvoiceAttachmentSpec:
	file_name: str
	mime_type: str
	content_base64: str


class InboundBranch(str, Enum):
	SEF_XML = "sef_xml"
	DOMESTIC_JOURNAL = "domestic_journal"
	FOREIGN_IMPORT = "foreign_import"


def classify_inbound_branch(
	*,
	currency_code: str | None,
	company_currency: str | None = "RSD",
	xml_reconciled: bool = False,
	journal_enriched: bool = False,
) -> InboundBranch:
	"""Classify Minimax ReceivedInvoice into explicit 3-branch inbound flow."""
	if xml_reconciled:
		return InboundBranch.SEF_XML
	ccy = (currency_code or "").strip().upper()
	comp = (company_currency or "").strip().upper()
	if ccy and comp and ccy != comp:
		return InboundBranch.FOREIGN_IMPORT
	return InboundBranch.DOMESTIC_JOURNAL


def evaluate_received_invoice_payment_delta(
	*,
	docstatus: int,
	local_paid_value: float,
	remote_paid_value: float,
	payment_source: str = "none",
	sync_purchase_payments: bool = False,
) -> tuple[float, bool]:
	"""Determine whether a submitted Purchase Invoice needs a Pay Payment Entry delta."""
	delta = round2(float(remote_paid_value or 0.0) - float(local_paid_value or 0.0))
	should_create = (
		docstatus == 1
		and (payment_source or "none").strip().lower() == "minimax"
		and bool(sync_purchase_payments)
		and delta > 0.0
	)
	return delta, should_create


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
	inbound_branch: str = "domestic_journal"
	enrichment_source: str = "summary"


def build_purchase_invoice_draft_spec(
	received: ReceivedInvoice,
	*,
	attachments: list[ReceivedInvoiceAttachment] | None = None,
	include_xml: bool = True,
	include_pdfs: bool = True,
	journal_entries: list[JournalEntry] | None = None,
	company_currency: str | None = "RSD",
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
	sef_xml_ok = False
	pr_journal_ok = False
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

			if reconciled:
				line_specs = cand_lines
				tax_specs = cand_taxes
				doc_discount = cand_discount
				xml_enriched = True
				sef_xml_ok = True
				is_return = bool(parsed.document_type == "CreditNote" and amount < 0)
				if parsed.prepaid_amount > 0.005:
					remarks_parts.append(f"PrepaidAmount (SEF): {parsed.prepaid_amount:.2f}")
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

	if not xml_enriched and journal_entries:
		journal_match = extract_journal_enrichment_for_received(received, journal_entries)
		if journal_match is not None:
			line_specs, tax_specs = journal_match
			doc_discount = 0.0
			xml_enriched = True
			pr_journal_ok = True
			remarks_parts.append("Enriched from Minimax PR journal")

	branch = classify_inbound_branch(
		currency_code=currency_code,
		company_currency=company_currency,
		xml_reconciled=sef_xml_ok,
		journal_enriched=pr_journal_ok,
	)
	enrichment_source = "sef_xml" if sef_xml_ok else ("pr_journal" if pr_journal_ok else "summary")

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
		inbound_branch=branch.value,
		enrichment_source=enrichment_source,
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
	advance_template_id: int | None = None
	advance_numbering_id: int | None = None


def _is_advance_template(t: ReportTemplate) -> bool:
	dtype = (t.display_type or "").strip().upper()
	low_name = (t.name or "").lower()
	return dtype in ("AV", "AR") or "avans" in low_name or "advance" in low_name


def _is_advance_numbering(n: DocumentNumbering) -> bool:
	dtype = (n.document_type or "").strip().upper()
	code = (n.code or "").strip().upper()
	low_name = (n.name or "").lower()
	return dtype in ("A", "AV", "AR") or code.startswith("AV") or any(
		tok in low_name for tok in ("avans", "advance")
	)


def _is_proforma_numbering(n: DocumentNumbering) -> bool:
	dtype = (n.document_type or "").strip().upper()
	code = (n.code or "").strip().upper()
	low_name = (n.name or "").lower()
	return dtype in ("P", "PR") or code.startswith("PF") or any(
		tok in low_name for tok in ("predra", "proforma")
	)


def _is_non_invoice_numbering(n: DocumentNumbering) -> bool:
	dtype = (n.document_type or "").strip().upper()
	code = (n.code or "").strip().upper()
	return dtype in ("DO", "STORNO", "DP") or code.startswith(("KO", "DO", "OT", "ST"))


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

	def _pick_first_preferred(candidates: list[ReportTemplate]) -> int | None:
		if not candidates:
			return None
		default_match = next((t for t in candidates if t.is_default), None)
		picked = default_match or candidates[0]
		return picked.report_template_id

	def _pick_template(display_type: str, *, exclude_advance: bool = False) -> int | None:
		matches = [t for t in report_templates if (t.display_type or "").strip().upper() == display_type]
		if exclude_advance:
			non_adv = [t for t in matches if not _is_advance_template(t)]
			if non_adv:
				matches = non_adv
		return _pick_first_preferred(matches)

	av_type_templates = [
		t for t in report_templates if (t.display_type or "").strip().upper() in ("AV", "AR")
	]
	if av_type_templates:
		advance_template_id = _pick_first_preferred(av_type_templates)
	else:
		adv_name_templates = [t for t in report_templates if _is_advance_template(t)]
		adv_ir = [
			t for t in adv_name_templates if (t.display_type or "").strip().upper() == "IR"
		]
		advance_template_id = _pick_first_preferred(adv_ir or adv_name_templates)

	# Type "T" = Tekući račun (bank transfer), verified in t2_payment_methods.json.
	bank_pms = [pm for pm in payment_methods if (pm.type_code or "").upper() == "T" and pm.usage != "N"]
	default_pm = (
		next((pm for pm in bank_pms if pm.is_default), None)
		or (bank_pms[0] if bank_pms else None)
		or next((pm for pm in payment_methods if pm.is_default), None)
	)

	# Only auto-pick warehouse if the org has a single unambiguous warehouse.
	warehouse_id = warehouses[0].warehouse_id if len(warehouses) == 1 else None

	advance_candidates = [n for n in numberings if _is_advance_numbering(n)]
	advance_num = (
		advance_candidates[0].document_numbering_id if len(advance_candidates) == 1 else None
	)

	proforma_candidates = [
		n for n in numberings if _is_proforma_numbering(n) and not _is_advance_numbering(n)
	]
	proforma_num = (
		proforma_candidates[0].document_numbering_id if len(proforma_candidates) == 1 else None
	)

	regular_candidates = [
		n
		for n in numberings
		if not _is_advance_numbering(n)
		and not _is_proforma_numbering(n)
		and not _is_non_invoice_numbering(n)
		and (n.document_type or "").strip().upper() in ("R", "IR", "")
	]
	if len(regular_candidates) == 1:
		default_num = regular_candidates[0].document_numbering_id
	elif len(regular_candidates) > 1:
		if_ir = [
			n
			for n in regular_candidates
			if (n.code or "").strip().upper().startswith(("IF", "IR"))
		]
		default_num = if_ir[0].document_numbering_id if len(if_ir) == 1 else None
	else:
		default_num = None

	return DiscoveredDefaults(
		currency_id=currency_id,
		issued_invoice_template_id=_pick_template("IR", exclude_advance=True),
		proforma_template_id=_pick_template("PR"),
		delivery_note_template_id=_pick_template("DO"),
		default_payment_method_id=default_pm.payment_method_id if default_pm else None,
		default_warehouse_id=warehouse_id,
		default_numbering_id=default_num,
		proforma_numbering_id=proforma_num,
		advance_template_id=advance_template_id,
		advance_numbering_id=advance_num,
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


_SERVICE_KEYWORDS = (
	"provizij",
	"uslug",
	"zakup",
	"avans",
	"pretplat",
	"obuk",
	"kotizacij",
	"konferencij",
	"naknad",
	"održav",
	"odrzav",
	"transport",
	"dostav",
	"hosting",
	"računovod",
	"racunovod",
	"knjigovod",
	"savetov",
	"konsalt",
	"članarin",
	"clanarin",
	"poštarin",
	"postarin",
	"kurir",
	"prevoz",
	"parking",
	"putarin",
	"telefon",
	"internet",
	"struj",
	"infostan",
	"komunal",
	"semin",
	"kamat",
	"taks",
)
_SERVICE_UNIT_CODES = {"HUR", "DAY", "MON", "WEE", "ANN"}


def _pick_group_ci(target: str, available_groups: list[str]) -> str | None:
	by_low = {g.strip().lower(): g for g in available_groups if g and g.strip()}
	return by_low.get(target.strip().lower())


def classify_minimax_item_group(
	item_type: str | None,
	available_groups: list[str],
	default_group: str | None = None,
) -> str | None:
	"""Map Minimax ItemType (B/M/S/A) to an ERPNext Item Group."""
	itype = (item_type or "").strip().upper()
	if itype in ("B", "P"):
		desired = "Products"
	elif itype == "M":
		desired = "Raw Material"
	elif itype in ("S", "A"):
		desired = "Services"
	else:
		desired = default_group or "Products"

	return (
		_pick_group_ci(desired, available_groups)
		or (default_group if default_group in available_groups else None)
		or _pick_group_ci("Products", available_groups)
		or (available_groups[0] if available_groups else default_group)
	)


def classify_sef_line_item_group(
	item_name: str,
	unit_code: str | None,
	available_groups: list[str],
	default_group: str | None = None,
) -> str | None:
	"""Heuristically classify a new SEF XML line into Services vs Products."""
	ucode = (unit_code or "").strip().upper()
	low = (item_name or "").strip().lower()
	is_service = (ucode in _SERVICE_UNIT_CODES) or any(kw in low for kw in _SERVICE_KEYWORDS)
	if is_service:
		return (
			_pick_group_ci("Services", available_groups)
			or default_group
			or (available_groups[0] if available_groups else None)
		)
	if default_group and default_group.strip().lower() != "services":
		if not available_groups or _pick_group_ci(default_group, available_groups):
			return _pick_group_ci(default_group, available_groups) or default_group
	return (
		_pick_group_ci("Products", available_groups)
		or default_group
		or (available_groups[0] if available_groups else None)
	)


def extract_journal_enrichment_for_received(
	received: ReceivedInvoice,
	journal_entries: list[JournalEntry],
) -> tuple[list[PurchaseInvoiceLineSpec], list[PurchaseInvoiceTaxSpec]] | None:
	"""Extract expense/goods lines and input PDV from Minimax PR journal entries."""
	pr_groups: dict[int, list[JournalEntry]] = {}
	for entry in journal_entries:
		if (entry.journal_type or "").strip().upper() != "PR" or entry.journal_id is None:
			continue
		pr_groups.setdefault(entry.journal_id, []).append(entry)

	if not pr_groups:
		return None

	matched_group: list[JournalEntry] | None = None
	if received.year and received.invoice_number:
		prefix = f"{received.year}-{received.invoice_number};"
		for grp in pr_groups.values():
			if any((e.description or "").strip().startswith(prefix) for e in grp):
				matched_group = grp
				break

	if matched_group is None and received.document_reference:
		doc_ref = received.document_reference.strip()
		cust_id = received.customer.id if received.customer else None
		for grp in pr_groups.values():
			has_ref = any(
				doc_ref in (e.description or "") or doc_ref in (e.payment_reference or "")
				for e in grp
			)
			has_cust = (cust_id is None) or any(e.customer_id == cust_id for e in grp)
			if has_ref and has_cust:
				matched_group = grp
				break

	if not matched_group:
		return None

	amount = round2(received.invoice_amount or received.invoice_value)
	rcv_ccy = (received.currency.name if received.currency else "").strip().upper()

	lines: list[PurchaseInvoiceLineSpec] = []
	taxes: list[PurchaseInvoiceTaxSpec] = []

	for entry in matched_group:
		entry_ccy = (entry.currency_code or "").strip().upper()
		if not rcv_ccy or not entry_ccy or entry_ccy == rcv_ccy:
			amt = round2(entry.debit)
		elif rcv_ccy == "RSD":
			amt = round2(entry.debit_domestic)
		else:
			amt = 0.0
		if amt <= 0.005:
			continue

		acc_name = (entry.account_name or "").strip()
		match = re.match(r"^\s*(\d+)\s*-\s*(.+?)\s*$", acc_name)
		if match:
			code, label = match.group(1), match.group(2)
		else:
			code, label = "", acc_name

		if code.startswith("43"):
			continue

		if code.startswith("27"):
			vat_pct = 10.0 if code.startswith("271") else 20.0
			taxes.append(
				PurchaseInvoiceTaxSpec(
					vat_percent=vat_pct,
					vat_category=None,
					taxable_amount=0.0,
					tax_amount=amt,
					account_code=code,
				)
			)
		else:
			item_label = truncate_data_field(
				f"{code} - {label}" if (code and label) else (label or code),
				140,
			)
			if not item_label:
				continue
			forced_group = (
				"Products"
				if code.startswith("13")
				else ("Raw Material" if code.startswith("10") else "Services")
			)
			lines.append(
				PurchaseInvoiceLineSpec(
					item_name=item_label,
					description=(entry.description or item_label),
					qty=1.0,
					rate_net=amt,
					expense_account_code=code or None,
					forced_item_group=forced_group,
				)
			)

	if not lines:
		return None

	calc_net = round2(sum(ln.rate_net for ln in lines))
	calc_tax = round2(sum(tx.tax_amount for tx in taxes))
	if abs(round2(calc_net + calc_tax) - amount) > 0.05:
		return None

	if len(taxes) == 1:
		tx = taxes[0]
		taxes[0] = PurchaseInvoiceTaxSpec(
			vat_percent=tx.vat_percent,
			vat_category=tx.vat_category,
			taxable_amount=calc_net,
			tax_amount=tx.tax_amount,
			exemption_reason_code=tx.exemption_reason_code,
			account_code=tx.account_code,
		)

	return lines, taxes
