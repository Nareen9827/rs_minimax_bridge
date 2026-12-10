"""Outbound Sales Invoice -> Minimax IssuedInvoice service (D2, D3).

Quota cost:
- on_sales_invoice_submit = 0 API requests (local preflight + Outbox enqueue only)
- draft_only issue cycle (QUEUED -> DRAFT_AWAITING_ISSUE) = 2 API requests
  (POST /issuedinvoices -> GET /issuedinvoices/{id} to capture initial RowVersion & reconcile)
- auto_issue cycle (QUEUED -> DRAFT_CREATED -> ISSUED) = 3 API requests
  (POST /issuedinvoices -> GET /issuedinvoices/{id} -> PUT .../actions/issue)
- crash recovery when draft was already created = 2 API requests (GET -> PUT) or 1 in draft_only (GET)
- crash recovery when invoice was already issued before crash = 1 API request (GET)
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

from ..domain.flows import (
	AdvanceAllocationInput,
	build_advance_deduction_line,
	build_proforma_reference_for_sales_invoice,
	can_cancel_sales_invoice,
	classify_sales_invoice_flow,
	extract_advance_row_id_from_invoice,
	resolve_pdv_fields_with_template,
	should_auto_enqueue_quotation,
	validate_advance_payment_entry,
)
from ..domain.inbound_mapper import truncate_data_field
from ..domain.invoice_mapper import (
	CustomerBuildInput,
	InvoiceBuildInput,
	InvoiceLineInput,
	ItemBuildInput,
	OrgDefaults,
	build_issued_invoice_payload,
	should_issue_automatically,
	validate_pdv_2027_compliance,
)
from ..domain.invoice_math import (
	calculate_draft_domestic_total,
	compute_net_from_gross,
	expected_minimax_domestic_total,
	reconcile_grand_total,
	round2,
)
from ..domain.status_sync import EInvoiceAttachmentSefDetector, evaluate_invoice_sync
from ..minimax import api
from ..minimax.schemas import IssuedInvoice
from ..minimax.transport import (
	ForbiddenActionError,
	MinimaxApiError,
	MinimaxError,
	MinimaxNetworkError,
	QuotaExceededError,
	ReadOnlyModeError,
	Transport,
	is_transient_outage_error,
)


@dataclass
class OutboxRecord:
	name: str
	company: str
	reference_name: str
	invoice_type: str
	is_advance: bool
	status: str
	attempts: int
	max_attempts: int
	minimax_invoice_id: int | None = None
	minimax_display_number: str | None = None
	minimax_row_version: str | None = None
	request_payload: str | None = None
	response_payload: str | None = None
	last_error: str | None = None
	next_retry_at: datetime | None = None
	last_error_kind: str | None = None
	reference_doctype: str = "Sales Invoice"
	flow_type: str = "regular"


class OutboundRepository(Protocol):
	"""Persistence boundary so the two-phase crash-safe state machine is 100% unit-testable."""

	def build_invoice_input(self, record: OutboxRecord, transport: Transport) -> tuple[InvoiceBuildInput, OrgDefaults]: ...

	def checkpoint_draft_created(
		self,
		record: OutboxRecord,
		*,
		minimax_invoice_id: int,
		request_payload_json: str,
	) -> None: ...

	def mark_draft_awaiting_issue(
		self,
		record: OutboxRecord,
		*,
		draft: IssuedInvoice,
		reconciled: bool,
	) -> None: ...

	def mark_issued(
		self,
		record: OutboxRecord,
		*,
		issued: IssuedInvoice,
		reconciled: bool,
	) -> None: ...

	def mark_failed(
		self,
		record: OutboxRecord,
		*,
		retryable: bool,
		error_message: str,
		next_retry_at: datetime | None,
	) -> None: ...


def _is_permanent_failure(exc: Exception) -> bool:
	if isinstance(exc, (ForbiddenActionError, ReadOnlyModeError, ValueError)):
		return True
	if isinstance(exc, MinimaxApiError) and exc.status in (400, 403, 404, 409, 422):
		return True
	return False


def execute_outbox_step(
	record: OutboxRecord,
	*,
	repo: OutboundRepository,
	transport: Transport,
	now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
	force_issue: bool = False,
) -> OutboxRecord:
	"""Execute the crash-safe outbound state machine for one Minimax Outbox record."""
	if record.status in ("ISSUED", "CANCELLED"):
		return record
	if record.status == "DRAFT_AWAITING_ISSUE" and not force_issue:
		return record

	record.attempts += 1
	try:
		invoice_input, defaults = repo.build_invoice_input(record, transport)
		if invoice_input.base_grand_total is not None:
			base_total = round2(invoice_input.base_grand_total)
		else:
			base_total = round2(invoice_input.grand_total * (invoice_input.exchange_rate or 1.0))

		# Phase 1: Create draft ONLY if we don't already have a minimax_invoice_id.
		if not record.minimax_invoice_id:
			payload = build_issued_invoice_payload(invoice_input, defaults)
			payload_json = json.dumps(payload, ensure_ascii=False, indent=2)
			created_id = api.create_issued_invoice(transport, payload)
			record.minimax_invoice_id = created_id
			record.status = "DRAFT_CREATED"
			record.request_payload = payload_json
			# Commit immediately so a subsequent failure never duplicates the draft!
			repo.checkpoint_draft_created(
				record,
				minimax_invoice_id=created_id,
				request_payload_json=payload_json,
			)

		# Phase 2: Fetch current Minimax state (RowVersion, Status='O' vs already 'I').
		current = api.get_issued_invoice(transport, int(record.minimax_invoice_id))
		do_issue = force_issue or should_issue_automatically(
			outbound_mode=defaults.outbound_mode,
			invoice_type=record.invoice_type,
			auto_issue_proforma=defaults.auto_issue_proforma,
		)

		if current.status == "I":
			issued = current
		elif not do_issue:
			draft_total = calculate_draft_domestic_total(current)
			expected_val = expected_minimax_domestic_total(
				base_grand_total=base_total,
				is_advance=record.is_advance,
				remote_status="O",
			)
			reconciled = (
				reconcile_grand_total(expected_val, draft_total) if draft_total is not None else True
			)
			record.status = "DRAFT_AWAITING_ISSUE"
			record.minimax_row_version = current.row_version
			record.last_error_kind = None
			record.last_error = (
				None
				if reconciled
				else f"Warning: ERPNext domestic total ({expected_val}) != Minimax Draft total ({draft_total})"
			)
			repo.mark_draft_awaiting_issue(record, draft=current, reconciled=reconciled)
			return record
		else:
			if not current.row_version:
				raise MinimaxError(f"Draft {record.minimax_invoice_id} has no RowVersion")
			issued = api.issue_invoice(transport, int(record.minimax_invoice_id), current.row_version)

		expected_val = expected_minimax_domestic_total(
			base_grand_total=base_total,
			is_advance=record.is_advance,
			remote_status="I",
		)
		reconciled = reconcile_grand_total(expected_val, issued.invoice_value)

		record.status = "ISSUED"
		record.minimax_display_number = issued.display_number
		record.minimax_row_version = issued.row_version
		record.last_error_kind = None
		record.last_error = None if reconciled else (
			f"Warning: ERPNext domestic total ({expected_val}) != "
			f"Minimax InvoiceValue ({issued.invoice_value})"
		)
		repo.mark_issued(record, issued=issued, reconciled=reconciled)
		return record

	except Exception as exc:
		if isinstance(exc, QuotaExceededError):
			# Quota pause must not burn retry attempts while waiting for headroom.
			record.attempts = max(0, record.attempts - 1)
			next_retry = now_fn() + timedelta(minutes=15)
			record.status = "FAILED_RETRYABLE"
			record.last_error_kind = "quota"
			record.last_error = str(exc)[:1000]
			record.next_retry_at = next_retry
			repo.mark_failed(
				record,
				retryable=True,
				error_message=record.last_error,
				next_retry_at=next_retry,
			)
			return record

		permanent = _is_permanent_failure(exc)
		is_outage = (not permanent) and is_transient_outage_error(exc)
		can_retry = (not permanent) and (record.attempts < max(1, record.max_attempts))
		backoff_minutes = min(60, 2 ** min(record.attempts, 6))
		next_retry = (now_fn() + timedelta(minutes=backoff_minutes)) if can_retry else None
		record.status = "FAILED_RETRYABLE" if can_retry else "FAILED_MANUAL"
		record.last_error_kind = "permanent" if permanent else ("outage" if is_outage else "transient")
		record.last_error = str(exc)[:1000]
		record.next_retry_at = next_retry
		repo.mark_failed(
			record,
			retryable=can_retry,
			error_message=record.last_error,
			next_retry_at=next_retry,
		)
		return record


def safe_delete_minimax_draft(transport: Transport, issued_invoice_id: int) -> dict[str, Any]:
	"""Delete an unpublished Minimax Draft (Status='O') after checking remote status first.

	Never calls DELETE if the document has already been issued in Minimax.
	"""
	try:
		current = api.get_issued_invoice(transport, int(issued_invoice_id))
	except MinimaxApiError as exc:
		if exc.status == 404:
			return {"outcome": "already_deleted"}
		raise

	if current.status != "O":
		return {
			"outcome": "already_issued",
			"status": current.status,
			"display_number": current.display_number,
			"invoice": current,
		}

	api.delete_issued_invoice(transport, int(issued_invoice_id))
	return {"outcome": "deleted"}


def process_pending_outbox_batch(
	entries: list[dict[str, Any]],
	*,
	now: datetime,
	process_fn: Callable[[str], Any],
	log_error_fn: Callable[[str], None] | None = None,
) -> dict[str, int]:
	"""Process pending outbox entries with a per-company circuit breaker for outages/quota."""
	halted_companies: set[str] = set()
	processed = 0
	halted = 0
	skipped_outage = 0
	skipped_not_due = 0
	errors = 0

	for row in entries:
		company = str(row.get("company") or "")
		if company and company in halted_companies:
			skipped_outage += 1
			continue
		next_retry = row.get("next_retry_at")
		if next_retry and next_retry > now:
			skipped_not_due += 1
			continue

		name = str(row["name"])
		try:
			res = process_fn(name)
			processed += 1
			if isinstance(res, dict) and res.get("last_error_kind") in ("outage", "quota"):
				if company:
					halted_companies.add(company)
				halted += 1
		except (QuotaExceededError, MinimaxNetworkError):
			if company:
				halted_companies.add(company)
			halted += 1
		except Exception:
			errors += 1
			if log_error_fn is not None:
				log_error_fn(name)

	return {
		"processed": processed,
		"halted": halted,
		"skipped_outage": skipped_outage,
		"skipped_not_due": skipped_not_due,
		"errors": errors,
	}


# --------------------------------------------------------------------------- Frappe integration


def _extract_line_tax_percent(si_doc: Any, item_row: Any) -> float:
	"""Determine VAT percentage for a Sales Invoice line from item tax detail or invoice taxes."""
	import json as _json

	item_code = getattr(item_row, "item_code", None)
	item_name = getattr(item_row, "item_name", None)
	for tax in getattr(si_doc, "taxes", None) or []:
		detail_raw = getattr(tax, "item_wise_tax_detail", None)
		if detail_raw:
			try:
				detail = _json.loads(detail_raw) if isinstance(detail_raw, str) else detail_raw
				entry = detail.get(item_code) or detail.get(item_name)
				if isinstance(entry, (list, tuple)) and entry:
					return round2(float(entry[0]))
			except Exception:
				pass
	# Fallback to first rate-based tax row on invoice
	for tax in getattr(si_doc, "taxes", None) or []:
		rate = float(getattr(tax, "rate", 0.0) or 0.0)
		if rate > 0:
			return round2(rate)
	return 0.0


def _load_item_tax_template_meta(
	template_name: str | None,
	cache: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
	if not template_name:
		return None
	if cache is not None and template_name in cache:
		return cache[template_name]
	try:
		import frappe
	except ImportError:
		return None

	meta = frappe.db.get_value(
		"Item Tax Template",
		template_name,
		[
			"minimax_zero_vat_code",
			"minimax_vat_accounting_type",
			"minimax_tax_exemption_reason_code",
		],
		as_dict=True,
	)
	normalized = dict(meta) if isinstance(meta, dict) else None
	if cache is not None:
		cache[template_name] = normalized
	return normalized


def resolve_line_pdv_fields(
	si_doc: Any,
	item_row: Any,
	defaults: OrgDefaults,
	*,
	item_tax_template_meta: dict[str, Any] | None = None,
) -> tuple[str, str | None, str | None]:
	"""Resolve (zero_vat_code, vat_accounting_type, tax_exemption_reason_code).

	Precedence: row > Item Tax Template > document header > org default.
	"""
	tpl = item_tax_template_meta or {}
	return resolve_pdv_fields_with_template(
		row_zero_code=getattr(item_row, "minimax_zero_vat_code", None),
		row_vat_acc=getattr(item_row, "minimax_vat_accounting_type", None),
		row_exemption=getattr(item_row, "minimax_tax_exemption_reason_code", None),
		tpl_zero_code=tpl.get("minimax_zero_vat_code"),
		tpl_vat_acc=tpl.get("minimax_vat_accounting_type"),
		tpl_exemption=tpl.get("minimax_tax_exemption_reason_code"),
		doc_zero_code=getattr(si_doc, "minimax_zero_vat_code", None),
		doc_vat_acc=getattr(si_doc, "minimax_vat_accounting_type", None),
		doc_exemption=getattr(si_doc, "minimax_tax_exemption_reason_code", None),
		default_zero_code=defaults.default_zero_vat_code,
	)


def extract_invoice_header_pdv_fields(si_doc: Any) -> dict[str, Any]:
	"""Extract PDV/SEF header dates and source document references from a Sales Invoice."""
	date_issued = str(getattr(si_doc, "posting_date", "") or "")
	date_transaction = str(getattr(si_doc, "minimax_date_transaction", None) or date_issued)
	dt_from_raw = getattr(si_doc, "minimax_date_transaction_from", None)
	date_transaction_from = str(dt_from_raw) if dt_from_raw else None
	invoice_for_period = bool(
		date_transaction_from
		and date_transaction_from.split("T", 1)[0].strip() != date_transaction.split("T", 1)[0].strip()
	)
	document_reference = (
		str(
			getattr(si_doc, "minimax_document_reference", None)
			or getattr(si_doc, "po_no", None)
			or ""
		).strip()
		or None
	)
	original_document_type = (
		str(getattr(si_doc, "minimax_original_document_type", None) or "").strip() or None
	)
	orig_date_raw = getattr(si_doc, "minimax_original_document_date", None)
	original_document_date = str(orig_date_raw) if orig_date_raw else None
	forward_to_sef = (
		str(getattr(si_doc, "minimax_forward_to_sef_mode", None) or "").strip() or None
	)
	return {
		"date_issued": date_issued,
		"date_transaction": date_transaction,
		"date_transaction_from": date_transaction_from,
		"invoice_for_period": invoice_for_period,
		"document_reference": document_reference,
		"original_document_type": original_document_type,
		"original_document_date": original_document_date,
		"forward_to_sef": forward_to_sef,
	}


def preflight_validate_sales_invoice(
	si_doc: Any,
	settings_doc: Any,
	*,
	template_loader: Callable[[str], dict[str, Any] | None] | None = None,
) -> list[str]:
	"""Run local PDV-2027 / SEF compliance validation on Sales Invoice (0 API calls)."""
	defaults = OrgDefaults(
		currency_id=int(getattr(settings_doc, "currency_id", 0) or 1),
		issued_invoice_report_template_id=int(getattr(settings_doc, "issued_invoice_template_id", 0) or 1),
		default_zero_vat_code=(getattr(settings_doc, "default_zero_vat_code", None) or "O").strip().upper(),
		require_exemption_code_for_zero_vat=bool(
			getattr(settings_doc, "require_exemption_code_for_zero_vat", 0)
		),
	)
	header = extract_invoice_header_pdv_fields(si_doc)
	inv_type = (getattr(si_doc, "minimax_invoice_type", None) or "R").strip()
	if inv_type not in ("R", "P"):
		inv_type = "R"
	is_advance = bool(getattr(si_doc, "minimax_is_advance", 0))

	tpl_cache: dict[str, dict[str, Any] | None] = {}
	lines: list[InvoiceLineInput] = []
	for row in getattr(si_doc, "items", None) or []:
		tpl_name = getattr(row, "item_tax_template", None)
		if tpl_name and template_loader is not None:
			if tpl_name not in tpl_cache:
				tpl_cache[tpl_name] = template_loader(tpl_name)
			tpl_meta = tpl_cache[tpl_name]
		else:
			tpl_meta = _load_item_tax_template_meta(tpl_name, tpl_cache)
		tax_pct = _extract_line_tax_percent(si_doc, row)
		zero_code, vat_acc, exemption_code = resolve_line_pdv_fields(
			si_doc,
			row,
			defaults,
			item_tax_template_meta=tpl_meta,
		)
		lines.append(
			InvoiceLineInput(
				item_id=0,
				quantity=float(getattr(row, "qty", 1.0) or 1.0),
				price_net=float(getattr(row, "rate", 0.0) or 0.0),
				vat_rate_id=0,
				vat_percent=tax_pct,
				vat_accounting_type=vat_acc,
				tax_exemption_reason_code=exemption_code,
				vat_rate_code=zero_code if tax_pct == 0.0 else None,
			)
		)

	build_input = InvoiceBuildInput(
		customer_id=0,
		date_issued=header["date_issued"],
		date_transaction=header["date_transaction"],
		date_due=str(getattr(si_doc, "due_date", None) or header["date_issued"]),
		lines=lines,
		grand_total=round2(float(getattr(si_doc, "grand_total", 0.0) or 0.0)),
		invoice_type=inv_type,
		is_advance_invoice=is_advance,
		document_reference=header["document_reference"],
		original_document_type=header["original_document_type"],
		original_document_date=header["original_document_date"],
		date_transaction_from=header["date_transaction_from"],
		invoice_for_period=header["invoice_for_period"],
		forward_to_sef=header["forward_to_sef"],
	)
	return validate_pdv_2027_compliance(
		build_input,
		require_exemption_code_for_zero_vat=defaults.require_exemption_code_for_zero_vat,
	)


def resolve_item_minimax_type_and_goods_flag(
	*,
	is_advance: bool,
	is_stock_item: bool,
	minimax_item_type: str | None,
) -> tuple[str, bool]:
	"""Resolve (Minimax ItemType, is_goods_for_warehouse) respecting Item.minimax_item_type."""
	if is_advance:
		return "A", False
	explicit = (minimax_item_type or "").strip().upper()
	if explicit in ("B", "M", "P"):
		return explicit, True
	if explicit in ("S", "A"):
		return explicit, False
	if is_stock_item:
		return "B", True
	return "S", False


def _resolve_upstream_proforma_from_sales_orders(si_doc: Any) -> tuple[str | None, str | None]:
	"""Find unambiguous Minimax PF- number and date via Sales Order -> Quotation."""
	import frappe

	so_names = list(
		dict.fromkeys(
			str(getattr(row, "sales_order", "")).strip()
			for row in (getattr(si_doc, "items", None) or [])
			if getattr(row, "sales_order", None)
		)
	)
	if not so_names:
		return None, None

	so_items = frappe.get_all(
		"Sales Order Item",
		filters={"parent": ("in", so_names), "prevdoc_docname": ("is", "set")},
		fields=["prevdoc_docname"],
	)
	qt_names = list(
		dict.fromkeys(
			str(r["prevdoc_docname"]).strip()
			for r in (so_items or [])
			if r.get("prevdoc_docname")
		)
	)
	if not qt_names:
		return None, None

	qts = frappe.get_all(
		"Quotation",
		filters={"name": ("in", qt_names), "docstatus": 1, "minimax_number": ("is", "set")},
		fields=["name", "minimax_number", "minimax_status", "transaction_date"],
	)
	by_number: dict[str, str] = {}
	for qt in qts or []:
		if (qt.get("minimax_status") or "").strip().upper() == "DELETED":
			continue
		pf_num = str(qt.get("minimax_number") or "").strip()
		if pf_num and pf_num not in by_number:
			by_number[pf_num] = str(qt.get("transaction_date") or "")

	if len(by_number) == 1:
		return next(iter(by_number.items()))
	return None, None


def on_sales_invoice_validate(doc: Any, method: str | None = None) -> None:
	"""Auto-fill SEF AAB proforma reference from linked Sales Order -> Quotation."""
	if getattr(doc, "is_return", 0) or getattr(doc, "minimax_skip_sync", 0):
		return
	if getattr(doc, "minimax_document_reference", None) or getattr(
		doc, "minimax_original_document_type", None
	):
		return

	pf_num, pf_date = _resolve_upstream_proforma_from_sales_orders(doc)
	doc_ref, orig_type, orig_date = build_proforma_reference_for_sales_invoice(
		proforma_number=pf_num,
		proforma_date=pf_date,
		existing_doc_ref=getattr(doc, "minimax_document_reference", None),
		existing_orig_type=getattr(doc, "minimax_original_document_type", None),
		existing_orig_date=getattr(doc, "minimax_original_document_date", None),
	)
	if doc_ref and orig_type:
		doc.minimax_document_reference = doc_ref
		doc.minimax_original_document_type = orig_type
		if orig_date:
			doc.minimax_original_document_date = orig_date


def on_sales_invoice_before_cancel(doc: Any, method: str | None = None) -> None:
	"""Block direct cancel of Sales Invoice already issued in Minimax (Status=I)."""
	import frappe
	from frappe import _

	allow_override = bool(getattr(getattr(doc, "flags", None), "minimax_allow_cancel_issued", False))
	allowed, reason = can_cancel_sales_invoice(
		minimax_status=getattr(doc, "minimax_status", None),
		allow_admin_override=allow_override,
	)
	if not allowed and reason:
		frappe.throw(_(reason))


class FrappeOutboundRepository:
	_QUOTATION_EXCLUDED_FIELDS = frozenset(
		{
			"minimax_payment_status",
			"minimax_paid_value",
			"minimax_forward_to_sef",
			"minimax_sef_sent",
			"minimax_einvoice_xml_ready",
		}
	)
	_PAYMENT_ENTRY_EXCLUDED_FIELDS = frozenset(
		{
			"minimax_payment_status",
			"minimax_paid_value",
			"minimax_forward_to_sef",
			"minimax_einvoice_xml_ready",
		}
	)

	def __init__(self, settings_doc: Any):
		self.settings = settings_doc

	def _set_source_doc_values(self, record: OutboxRecord, values: dict[str, Any]) -> None:
		import frappe

		ref_dt = record.reference_doctype or "Sales Invoice"
		if ref_dt == "Quotation":
			filtered = {k: v for k, v in values.items() if k not in self._QUOTATION_EXCLUDED_FIELDS}
		elif ref_dt == "Payment Entry":
			filtered = {k: v for k, v in values.items() if k not in self._PAYMENT_ENTRY_EXCLUDED_FIELDS}
		else:
			filtered = values
		if filtered:
			frappe.db.set_value(ref_dt, record.reference_name, filtered, update_modified=False)

	def _resolve_advance_item_id(self, *, resolver: Any, vat_rate_id: int) -> int:
		import frappe

		adv_code = (getattr(self.settings, "advance_item_code", None) or "").strip()
		if not adv_code:
			if frappe.db.exists("Item", "AVANS"):
				adv_code = "AVANS"
			else:
				existing_adv = frappe.db.get_value(
					"Item",
					{"minimax_item_type": "A", "disabled": 0},
					"name",
				)
				if existing_adv:
					adv_code = str(existing_adv)
				elif bool(getattr(self.settings, "auto_create_items", 1)):
					item_group = (
						"Services"
						if frappe.db.exists("Item Group", "Services")
						else (frappe.db.get_value("Item Group", {"is_group": 0}, "name") or "All Item Groups")
					)
					stock_uom = (
						"Nos"
						if frappe.db.exists("UOM", "Nos")
						else (frappe.db.get_value("UOM", {}, "name") or "Nos")
					)
					adv_item = frappe.get_doc(
						{
							"doctype": "Item",
							"item_code": "AVANS",
							"item_name": "Avans",
							"item_group": item_group,
							"stock_uom": stock_uom,
							"is_stock_item": 0,
							"is_sales_item": 1,
							"is_purchase_item": 0,
							"minimax_item_type": "A",
						}
					)
					adv_item.insert(ignore_permissions=True)
					adv_code = "AVANS"
				else:
					raise ValueError(
						"Configure 'Advance Invoice Item (Avans)' in Minimax Settings "
						"or create non-stock Item 'AVANS'."
					)

		adv_name = frappe.db.get_value("Item", adv_code, "item_name") or "Avans"
		return resolver.resolve_item_id(
			adv_code,
			ItemBuildInput(
				name=str(adv_name),
				code=adv_code,
				vat_rate_id=vat_rate_id,
				item_type="A",
				unit_of_measurement="kom",
			),
		)

	def _resolve_customer_and_currency(
		self,
		*,
		doc: Any,
		customer_name: str,
		company: str,
		resolver: Any,
		store: Any,
		defaults: OrgDefaults,
		currency_override: str | None = None,
	) -> tuple[int, int]:
		import frappe

		from .masterdata import resolve_currency_id

		cust_doc = frappe.get_doc("Customer", customer_name)
		address_line, postal_code, city = "", "", ""
		addr_name = getattr(doc, "customer_address", None) or getattr(
			cust_doc, "customer_primary_address", None
		)
		if addr_name:
			addr = frappe.db.get_value(
				"Address",
				addr_name,
				["address_line1", "pincode", "city"],
				as_dict=True,
			)
			if addr:
				address_line = addr.get("address_line1") or ""
				postal_code = addr.get("pincode") or ""
				city = addr.get("city") or ""

		mm_customer_id = resolver.resolve_customer_id(
			customer_name,
			CustomerBuildInput(
				name=cust_doc.customer_name or customer_name,
				address=address_line,
				postal_code=postal_code,
				city=city,
				tax_number=getattr(cust_doc, "tax_id", None) or getattr(doc, "tax_id", None),
				registration_number=getattr(cust_doc, "minimax_registration_number", None),
				budget_user_number=getattr(cust_doc, "minimax_budget_user_number", None),
				subject_to_vat=(
					(getattr(cust_doc, "minimax_subject_to_vat", None) or "D").strip().upper() or "D"
				),
				einvoice_issuing=getattr(cust_doc, "minimax_einvoice_issuing", None) or None,
			),
		)

		company_currency = frappe.db.get_value("Company", company, "default_currency") or ""
		currency_id = resolve_currency_id(
			currency_code=currency_override or getattr(doc, "currency", None),
			company_currency=company_currency,
			default_currency_id=defaults.currency_id,
			store=store,
			reference_catalog_json=getattr(self.settings, "reference_catalog_json", None),
		)
		return mm_customer_id, currency_id

	def _build_lines_from_erp_items(
		self,
		*,
		doc: Any,
		is_advance: bool,
		vat_rates: list[Any],
		resolver: Any,
		store: Any,
		defaults: OrgDefaults,
	) -> list[InvoiceLineInput]:
		import frappe

		from .masterdata import resolve_vat_rate_for_percent

		tpl_cache: dict[str, dict[str, Any] | None] = {}
		lines: list[InvoiceLineInput] = []
		for row in getattr(doc, "items", None) or []:
			item_meta = (
				frappe.db.get_value(
					"Item",
					row.item_code,
					["is_stock_item", "minimax_item_type"],
					as_dict=True,
				)
				or {}
			)
			mm_item_type, is_goods = resolve_item_minimax_type_and_goods_flag(
				is_advance=is_advance,
				is_stock_item=bool(item_meta.get("is_stock_item")),
				minimax_item_type=item_meta.get("minimax_item_type"),
			)
			tpl_meta = _load_item_tax_template_meta(getattr(row, "item_tax_template", None), tpl_cache)
			tax_pct = _extract_line_tax_percent(doc, row)
			zero_vat_code, vat_accounting_type, tax_exemption_reason_code = resolve_line_pdv_fields(
				doc,
				row,
				defaults,
				item_tax_template_meta=tpl_meta,
			)
			vat_rate = resolve_vat_rate_for_percent(
				vat_rates=vat_rates,
				tax_percent=tax_pct,
				preferred_zero_code=zero_vat_code,
			)

			mm_item_id = resolver.resolve_item_id(
				row.item_code,
				ItemBuildInput(
					name=row.item_name or row.item_code,
					code=row.item_code,
					vat_rate_id=vat_rate.vat_rate_id,
					item_type=mm_item_type,
					unit_of_measurement=row.uom or "kom",
				),
			)

			wh_id = None
			if is_goods and getattr(row, "warehouse", None):
				wh_id = store.get_minimax_id("Warehouse", row.warehouse, "Warehouse")

			disc_pct = float(getattr(row, "discount_percentage", 0.0) or 0.0)
			price_before_disc = (
				float(row.price_list_rate)
				if (disc_pct > 0 and float(getattr(row, "price_list_rate", 0.0) or 0.0) > 0)
				else float(row.rate)
			)

			lines.append(
				InvoiceLineInput(
					item_id=mm_item_id,
					quantity=float(row.qty),
					price_net=price_before_disc,
					discount_percent=disc_pct,
					vat_rate_id=vat_rate.vat_rate_id,
					vat_percent=vat_rate.percent,
					unit_of_measurement=row.uom or "kom",
					item_name=row.item_name,
					description=row.description if row.description != row.item_name else None,
					is_stock_item=is_goods,
					warehouse_id=wh_id,
					vat_accounting_type=vat_accounting_type,
					tax_exemption_reason_code=tax_exemption_reason_code,
					vat_rate_code=vat_rate.code,
				)
			)
		return lines

	def build_invoice_input(
		self,
		record: OutboxRecord,
		transport: Transport,
	) -> tuple[InvoiceBuildInput, OrgDefaults]:
		from .masterdata import (
			FrappeMappingStore,
			MasterdataResolver,
			parse_cached_vat_rates,
		)
		from .runtime import settings_to_org_defaults

		defaults = settings_to_org_defaults(self.settings)
		vat_rates = parse_cached_vat_rates(self.settings.reference_catalog_json)
		if not vat_rates:
			vat_rates = api.list_vat_rates(transport).rows

		store = FrappeMappingStore(record.company)
		resolver = MasterdataResolver(
			transport=transport,
			store=store,
			defaults=defaults,
			auto_create_customers=bool(self.settings.auto_create_customers),
			auto_create_items=bool(self.settings.auto_create_items),
		)

		ref_dt = record.reference_doctype or "Sales Invoice"
		if ref_dt == "Quotation":
			return self._build_quotation_input(
				record=record,
				vat_rates=vat_rates,
				resolver=resolver,
				store=store,
				defaults=defaults,
			)
		if ref_dt == "Payment Entry":
			return self._build_payment_entry_input(
				record=record,
				vat_rates=vat_rates,
				resolver=resolver,
				store=store,
				defaults=defaults,
			)
		return self._build_sales_invoice_input(
			record=record,
			transport=transport,
			vat_rates=vat_rates,
			resolver=resolver,
			store=store,
			defaults=defaults,
		)

	def _build_payment_entry_input(
		self,
		*,
		record: OutboxRecord,
		vat_rates: list[Any],
		resolver: Any,
		store: Any,
		defaults: OrgDefaults,
	) -> tuple[InvoiceBuildInput, OrgDefaults]:
		from types import SimpleNamespace

		import frappe

		from .masterdata import resolve_vat_rate_for_percent

		pe = frappe.get_doc("Payment Entry", record.reference_name)
		pe_refs = getattr(pe, "references", None) or []
		errs = validate_advance_payment_entry(
			docstatus=int(getattr(pe, "docstatus", 0) or 0),
			payment_type=getattr(pe, "payment_type", None),
			party_type=getattr(pe, "party_type", None),
			paid_amount=float(getattr(pe, "paid_amount", 0.0) or 0.0),
			unallocated_amount=float(getattr(pe, "unallocated_amount", 0.0) or 0.0),
			has_invoice_references=any(
				getattr(r, "reference_doctype", None) == "Sales Invoice" for r in pe_refs
			),
		)
		if errs:
			raise ValueError("; ".join(errs))

		pe_currency = (
			getattr(pe, "paid_from_account_currency", None)
			or getattr(pe, "paid_to_account_currency", None)
			or frappe.db.get_value("Company", record.company, "default_currency")
			or ""
		)
		mm_customer_id, currency_id = self._resolve_customer_and_currency(
			doc=pe,
			customer_name=str(pe.party),
			company=record.company,
			resolver=resolver,
			store=store,
			defaults=defaults,
			currency_override=str(pe_currency),
		)

		raw_vat = getattr(pe, "minimax_advance_vat_percent", None)
		vat_pct = float(raw_vat) if raw_vat is not None else 20.0
		zero_code = (
			(getattr(pe, "minimax_zero_vat_code", None) or defaults.default_zero_vat_code or "O")
			.strip()
			.upper()
			or "O"
		)
		exemption_code = (getattr(pe, "minimax_tax_exemption_reason_code", None) or "").strip() or None
		vat_rate = resolve_vat_rate_for_percent(
			vat_rates=vat_rates,
			tax_percent=vat_pct,
			preferred_zero_code=zero_code,
		)
		adv_item_id = self._resolve_advance_item_id(resolver=resolver, vat_rate_id=vat_rate.vat_rate_id)

		so_refs = [
			SimpleNamespace(sales_order=getattr(r, "reference_name", None))
			for r in pe_refs
			if getattr(r, "reference_doctype", None) == "Sales Order" and getattr(r, "reference_name", None)
		]
		pf_num, pf_date = (
			_resolve_upstream_proforma_from_sales_orders(SimpleNamespace(items=so_refs))
			if so_refs
			else (None, None)
		)
		if pf_num:
			item_name = f"Avans po Predračunu {pf_num}"
			doc_ref: str | None = pf_num
			orig_type: str | None = "AAB"
			orig_date: str | None = (pf_date.split("T", 1)[0].strip() or None) if pf_date else None
		else:
			item_name = f"Avans po uplati {pe.name}"
			doc_ref, orig_type, orig_date = None, None, None

		gross_amount = round2(float(pe.paid_amount))
		price_net = compute_net_from_gross(gross_amount, vat_rate.percent)
		exch_rate = float(getattr(pe, "source_exchange_rate", 1.0) or 1.0)
		base_total_raw = getattr(pe, "base_paid_amount", None)
		base_total = (
			round2(float(base_total_raw))
			if base_total_raw is not None
			else round2(gross_amount * exch_rate)
		)
		date_issued = str(getattr(pe, "posting_date", "") or "")
		date_transaction = str(getattr(pe, "reference_date", None) or date_issued)
		date_due = date_transaction

		adv_line = InvoiceLineInput(
			item_id=adv_item_id,
			quantity=1.0,
			price_net=price_net,
			vat_rate_id=vat_rate.vat_rate_id,
			vat_percent=vat_rate.percent,
			unit_of_measurement="kom",
			item_name=item_name,
			is_stock_item=False,
			warehouse_id=None,
			vat_accounting_type="3.9",
			tax_exemption_reason_code=exemption_code,
			vat_rate_code=vat_rate.code,
		)
		build_input = InvoiceBuildInput(
			customer_id=mm_customer_id,
			date_issued=date_issued,
			date_transaction=date_transaction,
			date_due=date_due,
			lines=[adv_line],
			grand_total=gross_amount,
			invoice_type="R",
			is_advance_invoice=True,
			already_paid="D",
			currency_id=currency_id,
			exchange_rate=exch_rate,
			document_reference=doc_ref,
			original_document_type=orig_type,
			original_document_date=orig_date,
			notes=f"ERPNext:{pe.name}",
			base_grand_total=base_total,
		)
		return build_input, defaults

	def _build_quotation_input(
		self,
		*,
		record: OutboxRecord,
		vat_rates: list[Any],
		resolver: Any,
		store: Any,
		defaults: OrgDefaults,
	) -> tuple[InvoiceBuildInput, OrgDefaults]:
		import frappe

		qt = frappe.get_doc("Quotation", record.reference_name)
		if (getattr(qt, "quotation_to", None) or "").strip() != "Customer" or not getattr(
			qt, "party_name", None
		):
			raise ValueError(
				f"Quotation {qt.name} must have quotation_to='Customer' and a Customer party_name."
			)

		mm_customer_id, currency_id = self._resolve_customer_and_currency(
			doc=qt,
			customer_name=str(qt.party_name),
			company=record.company,
			resolver=resolver,
			store=store,
			defaults=defaults,
		)
		lines = self._build_lines_from_erp_items(
			doc=qt,
			is_advance=False,
			vat_rates=vat_rates,
			resolver=resolver,
			store=store,
			defaults=defaults,
		)
		date_issued = str(getattr(qt, "transaction_date", "") or "")
		date_due = str(getattr(qt, "valid_till", None) or date_issued)
		exch_rate = float(getattr(qt, "conversion_rate", 1.0) or 1.0)
		base_total_raw = getattr(qt, "base_grand_total", None)
		base_total = (
			round2(float(base_total_raw))
			if base_total_raw is not None
			else round2(float(qt.grand_total) * exch_rate)
		)
		build_input = InvoiceBuildInput(
			customer_id=mm_customer_id,
			date_issued=date_issued,
			date_transaction="",
			date_due=date_due,
			lines=lines,
			grand_total=round2(float(qt.grand_total)),
			invoice_type="P",
			is_advance_invoice=False,
			currency_id=currency_id,
			exchange_rate=exch_rate,
			notes=f"ERPNext:{qt.name}",
			base_grand_total=base_total,
		)
		return build_input, defaults

	def _build_sales_invoice_input(
		self,
		*,
		record: OutboxRecord,
		transport: Transport,
		vat_rates: list[Any],
		resolver: Any,
		store: Any,
		defaults: OrgDefaults,
	) -> tuple[InvoiceBuildInput, OrgDefaults]:
		import frappe

		from .masterdata import resolve_vat_rate_for_percent

		si = frappe.get_doc("Sales Invoice", record.reference_name)
		mm_customer_id, currency_id = self._resolve_customer_and_currency(
			doc=si,
			customer_name=str(si.customer),
			company=record.company,
			resolver=resolver,
			store=store,
			defaults=defaults,
		)
		lines = self._build_lines_from_erp_items(
			doc=si,
			is_advance=record.is_advance,
			vat_rates=vat_rates,
			resolver=resolver,
			store=store,
			defaults=defaults,
		)

		credited_advance_total = 0.0
		if not record.is_advance and record.invoice_type != "P":
			for adv_row in getattr(si, "advances", None) or []:
				if getattr(adv_row, "reference_type", None) != "Payment Entry":
					continue
				pe_name = getattr(adv_row, "reference_name", None)
				alloc_amt = round2(float(getattr(adv_row, "allocated_amount", 0.0) or 0.0))
				if not pe_name or alloc_amt <= 0.0:
					continue

				pe_meta = (
					frappe.db.get_value(
						"Payment Entry",
						pe_name,
						[
							"minimax_id",
							"minimax_number",
							"minimax_status",
							"minimax_advance_row_id",
							"minimax_advance_vat_percent",
							"minimax_zero_vat_code",
							"minimax_tax_exemption_reason_code",
						],
						as_dict=True,
					)
					or {}
				)
				if (pe_meta.get("minimax_status") or "").strip().upper() == "DELETED":
					continue

				mm_id = pe_meta.get("minimax_id")
				adv_row_id = int(pe_meta.get("minimax_advance_row_id") or 0)
				if not adv_row_id and not mm_id:
					continue
				if not adv_row_id and mm_id:
					remote_av = api.get_issued_invoice(transport, int(mm_id))
					adv_row_id = extract_advance_row_id_from_invoice(remote_av) or 0
					if adv_row_id > 0:
						frappe.db.set_value(
							"Payment Entry",
							pe_name,
							"minimax_advance_row_id",
							adv_row_id,
							update_modified=False,
						)
				if adv_row_id <= 0:
					continue

				raw_vat = pe_meta.get("minimax_advance_vat_percent")
				vat_pct = float(raw_vat) if raw_vat is not None else 20.0
				zero_code = (
					(pe_meta.get("minimax_zero_vat_code") or defaults.default_zero_vat_code or "O")
					.strip()
					.upper()
					or "O"
				)
				exemption_code = (pe_meta.get("minimax_tax_exemption_reason_code") or "").strip() or None
				vat_rate = resolve_vat_rate_for_percent(
					vat_rates=vat_rates,
					tax_percent=vat_pct,
					preferred_zero_code=zero_code,
				)
				adv_item_id = self._resolve_advance_item_id(
					resolver=resolver,
					vat_rate_id=vat_rate.vat_rate_id,
				)
				lines.append(
					build_advance_deduction_line(
						alloc=AdvanceAllocationInput(
							payment_entry_name=str(pe_name),
							allocated_amount=alloc_amt,
							advance_row_id=adv_row_id,
							advance_number=pe_meta.get("minimax_number"),
							vat_percent=vat_rate.percent,
							zero_vat_code=vat_rate.code,
							tax_exemption_reason_code=exemption_code,
						),
						advance_item_id=adv_item_id,
						vat_rate_id=vat_rate.vat_rate_id,
						vat_rate_code=vat_rate.code,
					)
				)
				credited_advance_total = round2(credited_advance_total + alloc_amt)

		header = extract_invoice_header_pdv_fields(si)
		doc_ref = header["document_reference"]
		orig_type = header["original_document_type"]
		orig_date = header["original_document_date"]
		if not doc_ref and not orig_type:
			pf_num, pf_date = _resolve_upstream_proforma_from_sales_orders(si)
			doc_ref, orig_type, orig_date = build_proforma_reference_for_sales_invoice(
				proforma_number=pf_num,
				proforma_date=pf_date,
				existing_doc_ref=doc_ref,
				existing_orig_type=orig_type,
				existing_orig_date=orig_date,
			)

		due_date = str(getattr(si, "due_date", None) or header["date_issued"])
		exch_rate = float(getattr(si, "conversion_rate", 1.0) or 1.0)
		base_total_raw = getattr(si, "base_grand_total", None)
		base_total = (
			round2(float(base_total_raw))
			if base_total_raw is not None
			else round2(float(si.grand_total) * exch_rate)
		)
		build_input = InvoiceBuildInput(
			customer_id=mm_customer_id,
			date_issued=header["date_issued"],
			date_transaction=header["date_transaction"],
			date_due=due_date,
			lines=lines,
			grand_total=round2(float(si.grand_total)),
			invoice_type=record.invoice_type,
			is_advance_invoice=record.is_advance,
			paid_amount=credited_advance_total,
			currency_id=currency_id,
			exchange_rate=exch_rate,
			document_reference=doc_ref,
			original_document_type=orig_type,
			original_document_date=orig_date,
			notes=f"ERPNext:{si.name}",
			date_transaction_from=header["date_transaction_from"],
			invoice_for_period=header["invoice_for_period"],
			forward_to_sef=header["forward_to_sef"],
			base_grand_total=base_total,
		)
		return build_input, defaults

	def checkpoint_draft_created(
		self,
		record: OutboxRecord,
		*,
		minimax_invoice_id: int,
		request_payload_json: str,
	) -> None:
		import frappe

		frappe.db.set_value(
			"Minimax Outbox",
			record.name,
			{
				"status": "DRAFT_CREATED",
				"attempts": record.attempts,
				"minimax_invoice_id": int(minimax_invoice_id),
				"request_payload": request_payload_json,
				"last_error": None,
			},
		)
		self._set_source_doc_values(
			record,
			{
				"minimax_id": str(minimax_invoice_id),
				"minimax_status": "O",
				"minimax_sync_state": "Draft in Minimax",
				"minimax_sync_warning": None,
			},
		)
		frappe.db.commit()

	def mark_draft_awaiting_issue(
		self,
		record: OutboxRecord,
		*,
		draft: IssuedInvoice,
		reconciled: bool,
	) -> None:
		import frappe
		from frappe.utils import now_datetime

		now = now_datetime()
		summary_resp = json.dumps(
			{
				"IssuedInvoiceId": draft.issued_invoice_id,
				"DisplayNumber": draft.display_number,
				"Status": draft.status,
				"PaymentStatus": draft.payment_status,
				"ForwardToSEF": draft.forward_to_sef,
				"HasEInvoiceXml": bool(draft.einvoice_attachment),
				"RowVersion": draft.row_version,
				"Reconciled": reconciled,
			},
			ensure_ascii=False,
			indent=2,
		)
		frappe.db.set_value(
			"Minimax Outbox",
			record.name,
			{
				"status": "DRAFT_AWAITING_ISSUE",
				"attempts": record.attempts,
				"minimax_invoice_id": draft.issued_invoice_id,
				"minimax_row_version": draft.row_version,
				"response_payload": summary_resp,
				"last_error": record.last_error,
				"next_retry_at": None,
			},
		)
		draft_updates: dict[str, Any] = {
			"minimax_id": str(draft.issued_invoice_id),
			"minimax_status": "O",
			"minimax_payment_status": draft.payment_status,
			"minimax_forward_to_sef": draft.forward_to_sef,
			"minimax_sef_sent": "No",
			"minimax_einvoice_xml_ready": 0,
			"minimax_row_version": draft.row_version,
			"minimax_sync_state": "Draft in Minimax" if reconciled else "Amount Mismatch",
			"minimax_sync_warning": record.last_error,
			"minimax_synced_at": now,
		}
		if record.reference_doctype == "Payment Entry":
			adv_row_id = extract_advance_row_id_from_invoice(draft)
			if adv_row_id is not None:
				draft_updates["minimax_advance_row_id"] = adv_row_id
		self._set_source_doc_values(record, draft_updates)
		frappe.db.commit()

	def mark_issued(
		self,
		record: OutboxRecord,
		*,
		issued: IssuedInvoice,
		reconciled: bool,
	) -> None:
		import frappe
		from frappe.utils import now_datetime

		now = now_datetime()
		sef_flag = EInvoiceAttachmentSefDetector().is_sent_to_sef(issued)
		sef_val = "Yes" if sef_flag is True else ("No" if sef_flag is False else "Unknown")
		summary_resp = json.dumps(
			{
				"IssuedInvoiceId": issued.issued_invoice_id,
				"DisplayNumber": issued.display_number,
				"Status": issued.status,
				"PaymentStatus": issued.payment_status,
				"InvoiceValue": issued.invoice_value,
				"PaidValue": issued.paid_value,
				"ForwardToSEF": issued.forward_to_sef,
				"HasEInvoiceXml": bool(issued.einvoice_attachment),
				"RowVersion": issued.row_version,
				"Reconciled": reconciled,
			},
			ensure_ascii=False,
			indent=2,
		)
		frappe.db.set_value(
			"Minimax Outbox",
			record.name,
			{
				"status": "ISSUED",
				"attempts": record.attempts,
				"minimax_invoice_id": issued.issued_invoice_id,
				"minimax_display_number": issued.display_number,
				"minimax_row_version": issued.row_version,
				"response_payload": summary_resp,
				"last_error": record.last_error,
				"next_retry_at": None,
			},
		)
		source_updates: dict[str, Any] = {
			"minimax_id": str(issued.issued_invoice_id),
			"minimax_number": issued.display_number,
			"minimax_status": issued.status,
			"minimax_sync_state": "Synced" if reconciled else "Amount Mismatch",
			"minimax_sync_warning": record.last_error,
			"minimax_payment_status": issued.payment_status,
			"minimax_paid_value": issued.paid_value,
			"minimax_sef_sent": sef_val,
			"minimax_forward_to_sef": issued.forward_to_sef,
			"minimax_einvoice_xml_ready": 1 if issued.einvoice_attachment else 0,
			"minimax_row_version": issued.row_version,
			"minimax_synced_at": now,
		}
		if issued.payment_reference:
			source_updates["minimax_payment_reference"] = truncate_data_field(
				issued.payment_reference, 140
			)
		if record.reference_doctype == "Payment Entry":
			adv_row_id = extract_advance_row_id_from_invoice(issued)
			if adv_row_id is not None:
				source_updates["minimax_advance_row_id"] = adv_row_id
		self._set_source_doc_values(record, source_updates)
		frappe.db.commit()

	def mark_failed(
		self,
		record: OutboxRecord,
		*,
		retryable: bool,
		error_message: str,
		next_retry_at: datetime | None,
	) -> None:
		import frappe

		frappe.db.set_value(
			"Minimax Outbox",
			record.name,
			{
				"status": "FAILED_RETRYABLE" if retryable else "FAILED_MANUAL",
				"attempts": record.attempts,
				"last_error": error_message,
				"next_retry_at": next_retry_at.replace(tzinfo=None) if next_retry_at else None,
			},
		)
		self._set_source_doc_values(
			record,
			{
				"minimax_sync_state": "Retry Scheduled" if retryable else "Sync Failed",
				"minimax_sync_warning": (error_message or "")[:1000] or None,
			},
		)
		frappe.db.commit()


def _requeue_failed_outbox(
	reference_doctype: str,
	reference_name: str,
	existing_name: str,
) -> str:
	import frappe

	frappe.db.set_value(
		"Minimax Outbox",
		existing_name,
		{
			"status": "QUEUED",
			"attempts": 0,
			"next_retry_at": None,
			"last_error": None,
		},
	)
	frappe.db.set_value(
		reference_doctype,
		reference_name,
		{
			"minimax_sync_state": None,
			"minimax_sync_warning": None,
		},
		update_modified=False,
	)
	frappe.enqueue(
		"rs_minimax_bridge_v2.services.outbound.process_outbox_entry",
		outbox_name=existing_name,
		queue="short",
		enqueue_after_commit=True,
	)
	return existing_name


def _cancel_document_outbox_and_draft(doc: Any, *, reference_doctype: str) -> None:
	import frappe
	from frappe import _

	from .runtime import get_company_settings

	queued_names = frappe.get_all(
		"Minimax Outbox",
		filters={
			"reference_doctype": reference_doctype,
			"reference_name": doc.name,
			"status": ("in", ["QUEUED", "FAILED_RETRYABLE", "FAILED_MANUAL"]),
			"minimax_invoice_id": ("in", [0, None]),
		},
		pluck="name",
	)
	for name in queued_names:
		frappe.db.set_value("Minimax Outbox", name, "status", "CANCELLED")

	mm_id = getattr(doc, "minimax_id", None)
	mm_status = getattr(doc, "minimax_status", None)
	if not mm_id or mm_status == "DELETED":
		return

	if mm_status == "O":
		draft_outbox_names = frappe.get_all(
			"Minimax Outbox",
			filters={
				"reference_doctype": reference_doctype,
				"reference_name": doc.name,
				"status": ("in", ["DRAFT_CREATED", "DRAFT_AWAITING_ISSUE"]),
			},
			pluck="name",
		)
		for name in draft_outbox_names:
			frappe.db.set_value("Minimax Outbox", name, "status", "CANCELLED")

		settings = get_company_settings(doc.company, require_enabled=False)
		if (
			settings
			and settings.enabled
			and settings.allow_write
			and bool(getattr(settings, "delete_draft_on_cancel", 1))
		):
			frappe.enqueue(
				"rs_minimax_bridge_v2.services.outbound.delete_minimax_draft_on_cancel",
				sales_invoice_name=doc.name,
				company=doc.company,
				minimax_invoice_id=int(mm_id),
				reference_doctype=reference_doctype,
				queue="short",
				enqueue_after_commit=True,
			)
			frappe.msgprint(
				_("Minimax Draft #{0} queued for automatic deletion.").format(mm_id),
				indicator="blue",
				alert=True,
			)
			return

	frappe.msgprint(
		_(
			"Note: Minimax document #{0} ({1}) was already created in Minimax and must be "
			"stornoed or cancelled by the accountant in Minimax."
		).format(mm_id, getattr(doc, "minimax_number", "") or mm_status or "Draft"),
		indicator="orange",
	)


def on_sales_invoice_submit(
	doc: Any,
	method: str | None = None,
	*,
	retry_failed: bool = False,
) -> str | None:
	"""Hook on Sales Invoice on_submit. Strictly 0 network calls inside transaction (D2)."""
	import frappe
	from frappe import _

	from .runtime import get_company_settings

	if getattr(doc, "minimax_skip_sync", 0):
		return None
	# Credit notes / returns require separate verification (G17); do not auto-issue as positive R invoice.
	if getattr(doc, "is_return", 0):
		frappe.msgprint(
			_("Return / Credit Note {0} was not auto-queued to Minimax; handle storno/credit note manually.").format(
				doc.name
			),
			alert=True,
		)
		return None

	settings = get_company_settings(doc.company, require_enabled=False)
	if not settings or not settings.enabled:
		return None

	if not int(settings.currency_id or 0) or not int(settings.issued_invoice_template_id or 0):
		frappe.throw(
			_(
				"Minimax Settings for {0} is missing Currency ID or Issued Invoice Template ID. "
				"Open Minimax Settings and click 'Fetch Catalogs & Defaults'."
			).format(doc.company)
		)

	preflight_errors = preflight_validate_sales_invoice(doc, settings)
	if preflight_errors:
		frappe.throw(_("Minimax PDV/SEF validation failed: {0}").format("; ".join(preflight_errors)))

	existing = frappe.db.get_value(
		"Minimax Outbox",
		{
			"reference_doctype": "Sales Invoice",
			"reference_name": doc.name,
			"status": ("!=", "CANCELLED"),
		},
		["name", "status"],
		as_dict=True,
	)
	if existing:
		existing_name = str(existing["name"])
		if retry_failed and existing.get("status") in ("FAILED_MANUAL", "FAILED_RETRYABLE"):
			return _requeue_failed_outbox("Sales Invoice", doc.name, existing_name)
		return existing_name

	inv_type = (getattr(doc, "minimax_invoice_type", None) or "R").strip()
	if inv_type not in ("R", "P"):
		inv_type = "R"
	is_adv = bool(getattr(doc, "minimax_is_advance", 0))
	company_currency = frappe.db.get_value("Company", doc.company, "default_currency") or ""
	flow_type = classify_sales_invoice_flow(
		invoice_type=inv_type,
		is_advance=is_adv,
		is_return=bool(getattr(doc, "is_return", 0)),
		currency=getattr(doc, "currency", None),
		company_currency=company_currency,
	)

	outbox = frappe.get_doc(
		{
			"doctype": "Minimax Outbox",
			"company": doc.company,
			"reference_doctype": "Sales Invoice",
			"reference_name": doc.name,
			"flow_type": flow_type.value,
			"invoice_type": inv_type,
			"is_advance": 1 if is_adv else 0,
			"status": "QUEUED",
			"attempts": 0,
			"max_attempts": 12,
		}
	)
	outbox.insert(ignore_permissions=True)

	frappe.enqueue(
		"rs_minimax_bridge_v2.services.outbound.process_outbox_entry",
		outbox_name=outbox.name,
		queue="short",
		enqueue_after_commit=True,
	)
	return outbox.name


def on_sales_invoice_cancel(doc: Any, method: str | None = None) -> None:
	"""Hook on Sales Invoice on_cancel. Cancels unsent outbox entries; deletes unpublished drafts."""
	_cancel_document_outbox_and_draft(doc, reference_doctype="Sales Invoice")


def on_quotation_submit(
	doc: Any,
	method: str | None = None,
	*,
	retry_failed: bool = False,
) -> str | None:
	"""Hook on Quotation on_submit: auto-queue Predračun (PF-, InvoiceType='P') for Customers."""
	import frappe
	from frappe import _

	from .runtime import get_company_settings

	if not should_auto_enqueue_quotation(
		quotation_to=getattr(doc, "quotation_to", None),
		skip_sync=bool(getattr(doc, "minimax_skip_sync", 0)),
	):
		return None

	settings = get_company_settings(doc.company, require_enabled=False)
	if not settings or not settings.enabled:
		return None

	if not int(settings.currency_id or 0) or not int(
		settings.proforma_template_id or settings.issued_invoice_template_id or 0
	):
		frappe.throw(
			_(
				"Minimax Settings for {0} is missing Currency ID or Proforma/Issued Invoice Template ID. "
				"Open Minimax Settings and click 'Fetch Catalogs & Defaults'."
			).format(doc.company)
		)

	existing = frappe.db.get_value(
		"Minimax Outbox",
		{
			"reference_doctype": "Quotation",
			"reference_name": doc.name,
			"status": ("!=", "CANCELLED"),
		},
		["name", "status"],
		as_dict=True,
	)
	if existing:
		existing_name = str(existing["name"])
		if retry_failed and existing.get("status") in ("FAILED_MANUAL", "FAILED_RETRYABLE"):
			return _requeue_failed_outbox("Quotation", doc.name, existing_name)
		return existing_name

	outbox = frappe.get_doc(
		{
			"doctype": "Minimax Outbox",
			"company": doc.company,
			"reference_doctype": "Quotation",
			"reference_name": doc.name,
			"flow_type": "proforma",
			"invoice_type": "P",
			"is_advance": 0,
			"status": "QUEUED",
			"attempts": 0,
			"max_attempts": 12,
		}
	)
	outbox.insert(ignore_permissions=True)

	frappe.enqueue(
		"rs_minimax_bridge_v2.services.outbound.process_outbox_entry",
		outbox_name=outbox.name,
		queue="short",
		enqueue_after_commit=True,
	)
	return outbox.name


def on_quotation_cancel(doc: Any, method: str | None = None) -> None:
	"""Hook on Quotation on_cancel: cancels unsent outbox rows and deletes unpublished drafts."""
	_cancel_document_outbox_and_draft(doc, reference_doctype="Quotation")


def delete_minimax_draft_on_cancel(
	sales_invoice_name: str,
	company: str,
	minimax_invoice_id: int,
	*,
	reference_doctype: str = "Sales Invoice",
	transport: Transport | None = None,
) -> dict[str, Any]:
	"""Background worker that deletes an unpublished Minimax Draft after ERPNext cancel."""
	import frappe
	from frappe.utils import now_datetime

	from .runtime import build_company_transport

	_settings, tr, _quota = build_company_transport(company, transport=transport)
	res = safe_delete_minimax_draft(tr, int(minimax_invoice_id))
	now = now_datetime()

	if res["outcome"] in ("deleted", "already_deleted"):
		frappe.db.set_value(
			reference_doctype,
			sales_invoice_name,
			{
				"minimax_status": "DELETED",
				"minimax_sync_state": "Draft Deleted in Minimax",
				"minimax_sync_warning": None,
				"minimax_synced_at": now,
			},
			update_modified=False,
		)
	elif res["outcome"] == "already_issued":
		disp = res.get("display_number") or ""
		warn = (
			f"ERPNext {reference_doctype} was cancelled, but Minimax document #{minimax_invoice_id} "
			f"({disp or 'I'}) was already issued. Storno manually in Minimax."
		)
		frappe.db.set_value(
			reference_doctype,
			sales_invoice_name,
			{
				"minimax_status": "I",
				"minimax_number": disp or None,
				"minimax_sync_state": "Cancelled in ERPNext (Issued in Minimax)",
				"minimax_sync_warning": warn,
				"minimax_synced_at": now,
			},
			update_modified=False,
		)
		source_doc = frappe.get_doc(reference_doctype, sales_invoice_name)
		source_doc.add_comment("Comment", warn)

	frappe.db.commit()
	return res


def process_outbox_entry(outbox_name: str, *, transport: Transport | None = None) -> dict[str, Any]:
	import frappe
	from frappe.utils import now_datetime

	from .runtime import build_company_transport

	doc = frappe.get_doc("Minimax Outbox", outbox_name)
	settings, tr, _quota = build_company_transport(doc.company, transport=transport)
	record = OutboxRecord(
		name=doc.name,
		company=doc.company,
		reference_name=doc.reference_name,
		invoice_type=doc.invoice_type or "R",
		is_advance=bool(doc.is_advance),
		status=doc.status,
		attempts=int(doc.attempts or 0),
		max_attempts=int(doc.max_attempts or 5),
		minimax_invoice_id=int(doc.minimax_invoice_id) if doc.minimax_invoice_id else None,
		minimax_display_number=doc.minimax_display_number,
		minimax_row_version=doc.minimax_row_version,
		request_payload=doc.request_payload,
		response_payload=doc.response_payload,
		last_error=doc.last_error,
		reference_doctype=getattr(doc, "reference_doctype", None) or "Sales Invoice",
		flow_type=getattr(doc, "flow_type", None) or "regular",
	)
	result = execute_outbox_step(
		record,
		repo=FrappeOutboundRepository(settings),
		transport=tr,
		now_fn=now_datetime,
	)
	return {
		"outbox_name": result.name,
		"status": result.status,
		"minimax_invoice_id": result.minimax_invoice_id,
		"minimax_display_number": result.minimax_display_number,
		"last_error": result.last_error,
		"last_error_kind": result.last_error_kind,
	}


@dataclass(frozen=True)
class AttachedPdfResult:
	attachment_id: int
	file_name: str


def _attach_pdf_Whitelist_wrapper():
	pass


def attach_minimax_pdf_impl(
	sales_invoice_name: str,
	*,
	reference_doctype: str = "Sales Invoice",
	transport: Transport | None = None,
) -> dict[str, Any]:
	import frappe
	from frappe import _

	from .runtime import build_company_transport

	doc = frappe.get_doc(reference_doctype, sales_invoice_name)
	if not getattr(doc, "minimax_id", None):
		frappe.throw(_("{0} {1} has no Minimax IssuedInvoiceId.").format(reference_doctype, sales_invoice_name))

	_settings, tr, _quota = build_company_transport(doc.company, transport=transport)
	mm_id = int(doc.minimax_id)
	row_version = getattr(doc, "minimax_row_version", None)
	if not row_version:
		remote = api.get_issued_invoice(tr, mm_id)
		row_version = remote.row_version or ""

	pdf = api.generate_invoice_pdf(tr, mm_id, row_version)
	pdf_bytes = base64.b64decode(pdf.attachment_data_b64)
	label = getattr(doc, "minimax_number", None) or f"minimax-{mm_id}"
	file_name = f"{label}.pdf"

	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"attached_to_doctype": reference_doctype,
			"attached_to_name": doc.name,
			"is_private": 1,
			"content": pdf_bytes,
		}
	)
	file_doc.save(ignore_permissions=True)
	return {"attachment_id": pdf.attachment_id, "file_name": file_name, "file_url": file_doc.file_url}


def _mark_local_draft_deleted(
	sales_invoice_name: str,
	minimax_id: int,
	*,
	reference_doctype: str = "Sales Invoice",
) -> None:
	import frappe
	from frappe.utils import now_datetime

	warn = (
		f"Minimax Draft #{minimax_id} was deleted in Minimax. "
		"Cancel & Amend in ERPNext or re-send draft."
	)
	frappe.db.set_value(
		reference_doctype,
		sales_invoice_name,
		{
			"minimax_status": "DELETED",
			"minimax_sync_state": "Draft Deleted in Minimax",
			"minimax_sync_warning": warn,
			"minimax_synced_at": now_datetime(),
		},
		update_modified=False,
	)
	outbox_names = frappe.get_all(
		"Minimax Outbox",
		filters={
			"reference_doctype": reference_doctype,
			"reference_name": sales_invoice_name,
			"status": ("in", ["DRAFT_CREATED", "DRAFT_AWAITING_ISSUE"]),
		},
		pluck="name",
	)
	for name in outbox_names:
		frappe.db.set_value(
			"Minimax Outbox",
			name,
			{"status": "CANCELLED", "last_error": "Draft deleted in Minimax"},
		)
	frappe.db.commit()


def _sync_outbox_rows_issued(
	sales_invoice_name: str,
	*,
	reference_doctype: str = "Sales Invoice",
	display_number: str | None,
	row_version: str | None,
	warning: str | None,
) -> None:
	import frappe

	outbox_names = frappe.get_all(
		"Minimax Outbox",
		filters={
			"reference_doctype": reference_doctype,
			"reference_name": sales_invoice_name,
			"status": ("in", ["DRAFT_CREATED", "DRAFT_AWAITING_ISSUE"]),
		},
		pluck="name",
	)
	for name in outbox_names:
		frappe.db.set_value(
			"Minimax Outbox",
			name,
			{
				"status": "ISSUED",
				"minimax_display_number": display_number,
				"minimax_row_version": row_version,
				"last_error": warning,
				"next_retry_at": None,
			},
		)


def _si_expected_domestic_total(si_doc: Any) -> float:
	base_paid = getattr(si_doc, "base_paid_amount", None)
	if base_paid is not None:
		return round2(float(base_paid))
	if getattr(si_doc, "paid_amount", None) is not None and getattr(si_doc, "grand_total", None) is None:
		src_rate = float(getattr(si_doc, "source_exchange_rate", 1.0) or 1.0)
		return round2(float(si_doc.paid_amount) * src_rate)
	base_total = getattr(si_doc, "base_grand_total", None)
	if base_total is not None:
		return round2(float(base_total))
	conv_rate = float(getattr(si_doc, "conversion_rate", 1.0) or 1.0)
	return round2(float(getattr(si_doc, "grand_total", 0.0) or 0.0) * conv_rate)


def refresh_invoice_status_from_minimax_impl(
	sales_invoice_name: str,
	*,
	reference_doctype: str = "Sales Invoice",
	transport: Transport | None = None,
) -> dict[str, Any]:
	"""Fetch latest status, drift state, payment info, and SEF XML readiness (1 API request)."""
	import frappe
	from frappe import _
	from frappe.utils import now_datetime

	from .runtime import build_company_transport

	doc = frappe.get_doc(reference_doctype, sales_invoice_name)
	if not getattr(doc, "minimax_id", None):
		frappe.throw(_("{0} {1} has no Minimax IssuedInvoiceId.").format(reference_doctype, sales_invoice_name))

	settings, tr, _quota = build_company_transport(doc.company, transport=transport)
	mm_id = int(doc.minimax_id)
	try:
		remote = api.get_issued_invoice(tr, mm_id)
	except MinimaxApiError as exc:
		if exc.status == 404:
			_mark_local_draft_deleted(doc.name, mm_id, reference_doctype=reference_doctype)
			return {
				"minimax_status": "DELETED",
				"minimax_sync_state": "Draft Deleted in Minimax",
				"minimax_payment_status": getattr(doc, "minimax_payment_status", None),
				"minimax_paid_value": float(getattr(doc, "minimax_paid_value", 0.0) or 0.0),
			}
		raise

	local_base_total = _si_expected_domestic_total(doc)
	if reference_doctype == "Payment Entry":
		is_advance = True
		local_posting = str(getattr(doc, "posting_date", "") or "")
		payment_source = "none"
		effective_local_paid = float(getattr(doc, "minimax_paid_value", 0.0) or 0.0)
	elif reference_doctype == "Quotation":
		is_advance = False
		local_posting = str(getattr(doc, "transaction_date", "") or "")
		payment_source = "none"
		effective_local_paid = float(getattr(doc, "minimax_paid_value", 0.0) or 0.0)
	else:
		is_advance = bool(getattr(doc, "minimax_is_advance", 0))
		local_posting = str(getattr(doc, "posting_date", "") or "")
		payment_source = getattr(settings, "payment_source", "none") or "none"
		stored_paid = float(getattr(doc, "minimax_paid_value", 0.0) or 0.0)
		conv_rate = float(getattr(doc, "conversion_rate", 1.0) or 1.0)
		alloc_adv = round2(float(getattr(doc, "total_advance", 0.0) or 0.0) * conv_rate)
		effective_local_paid = max(stored_paid, alloc_adv)

	decision = evaluate_invoice_sync(
		local_row_version=getattr(doc, "minimax_row_version", None),
		local_paid_value=effective_local_paid,
		remote=remote,
		payment_source=payment_source,
		sef_detector=EInvoiceAttachmentSefDetector(),
		local_status=getattr(doc, "minimax_status", None),
		local_base_grand_total=local_base_total,
		is_advance=is_advance,
		local_posting_date=local_posting,
	)

	sync_state = decision.sync_state
	sync_warning = decision.warning
	if remote.status == "O" and not decision.changed:
		# Explicit manual refresh also verifies current draft lines against ERPNext total.
		draft_total = calculate_draft_domestic_total(remote)
		expected = expected_minimax_domestic_total(
			base_grand_total=local_base_total,
			is_advance=is_advance,
			remote_status="O",
		)
		if draft_total is not None and not reconcile_grand_total(expected, draft_total):
			sync_state = "Amount Mismatch"
			sync_warning = (
				f"Minimax Draft total ({draft_total} RSD) != ERPNext total ({expected} RSD). "
				"Delete draft in Minimax and Cancel+Amend in ERPNext before issuing."
			)
		else:
			sync_state = "Draft in Minimax"
			sync_warning = None

	xml_ready = 1 if remote.einvoice_attachment else 0
	sef_val = "Unknown"
	if decision.sef_sent is True:
		sef_val = "Yes"
	elif decision.sef_sent is False:
		sef_val = "No"

	updates: dict[str, Any] = {
		"minimax_number": remote.display_number or getattr(doc, "minimax_number", None),
		"minimax_status": remote.status,
		"minimax_sync_state": sync_state,
		"minimax_sync_warning": sync_warning,
		"minimax_payment_status": remote.payment_status,
		"minimax_paid_value": remote.paid_value,
		"minimax_forward_to_sef": remote.forward_to_sef,
		"minimax_einvoice_xml_ready": xml_ready,
		"minimax_row_version": remote.row_version,
		"minimax_synced_at": now_datetime(),
	}
	if remote.payment_reference:
		updates["minimax_payment_reference"] = truncate_data_field(remote.payment_reference, 140)
	if decision.sef_sent is not None:
		updates["minimax_sef_sent"] = sef_val

	if reference_doctype == "Quotation":
		updates = {
			k: v
			for k, v in updates.items()
			if k not in FrappeOutboundRepository._QUOTATION_EXCLUDED_FIELDS
		}
	elif reference_doctype == "Payment Entry":
		adv_row_id = extract_advance_row_id_from_invoice(remote)
		if adv_row_id is not None:
			updates["minimax_advance_row_id"] = adv_row_id
		updates = {
			k: v
			for k, v in updates.items()
			if k not in FrappeOutboundRepository._PAYMENT_ENTRY_EXCLUDED_FIELDS
		}

	frappe.db.set_value(reference_doctype, doc.name, updates, update_modified=False)
	if remote.status == "I":
		_sync_outbox_rows_issued(
			doc.name,
			reference_doctype=reference_doctype,
			display_number=remote.display_number,
			row_version=remote.row_version,
			warning=sync_warning,
		)
	payment_entry_created = False
	if reference_doctype == "Sales Invoice" and decision.should_create_payment_entry:
		from .sync_status import FrappeStatusSyncStore

		FrappeStatusSyncStore(settings)._create_payment_entry_delta(doc.name, decision.payment_delta)
		payment_entry_created = True
	frappe.db.commit()

	return {
		"minimax_status": remote.status,
		"minimax_sync_state": sync_state,
		"minimax_sync_warning": sync_warning,
		"minimax_payment_status": remote.payment_status,
		"minimax_paid_value": remote.paid_value,
		"minimax_forward_to_sef": remote.forward_to_sef,
		"minimax_einvoice_xml_ready": xml_ready,
		"minimax_row_version": remote.row_version,
		"payment_entry_created": payment_entry_created,
	}


def refresh_invoice_status_from_minimax(
	sales_invoice_name: str,
	reference_doctype: str = "Sales Invoice",
) -> dict[str, Any]:
	return refresh_invoice_status_from_minimax_impl(
		sales_invoice_name,
		reference_doctype=reference_doctype,
	)


def attach_minimax_pdf(
	sales_invoice_name: str,
	reference_doctype: str = "Sales Invoice",
) -> dict[str, Any]:
	return attach_minimax_pdf_impl(sales_invoice_name, reference_doctype=reference_doctype)


def issue_minimax_draft_manual(
	sales_invoice_name: str,
	*,
	reference_doctype: str = "Sales Invoice",
	transport: Transport | None = None,
) -> dict[str, Any]:
	"""Explicitly issue an unpublished Minimax Draft from ERPNext after checking for drift."""
	import frappe
	from frappe import _
	from frappe.utils import now_datetime

	from .runtime import build_company_transport

	source_doc = frappe.get_doc(reference_doctype, sales_invoice_name)
	if source_doc.docstatus != 1:
		frappe.throw(_("{0} must be submitted first.").format(reference_doctype))
	if not getattr(source_doc, "minimax_id", None) or getattr(source_doc, "minimax_status", None) == "DELETED":
		frappe.throw(_("{0} {1} has no active Minimax Draft.").format(reference_doctype, sales_invoice_name))

	settings, tr, _quota = build_company_transport(source_doc.company, transport=transport)
	mm_id = int(source_doc.minimax_id)
	try:
		remote = api.get_issued_invoice(tr, mm_id)
	except MinimaxApiError as exc:
		if exc.status == 404:
			_mark_local_draft_deleted(source_doc.name, mm_id, reference_doctype=reference_doctype)
			frappe.throw(
				_("Minimax Draft #{0} was already deleted in Minimax. Re-send a new draft first.").format(
					mm_id
				)
			)
		raise

	is_advance = (
		True
		if reference_doctype == "Payment Entry"
		else (
			bool(getattr(source_doc, "minimax_is_advance", 0))
			if reference_doctype == "Sales Invoice"
			else False
		)
	)
	if remote.status == "O":
		draft_total = calculate_draft_domestic_total(remote)
		expected = expected_minimax_domestic_total(
			base_grand_total=_si_expected_domestic_total(source_doc),
			is_advance=is_advance,
			remote_status="O",
		)
		if draft_total is not None and not reconcile_grand_total(expected, draft_total):
			warn = (
				f"Cannot issue Minimax Draft #{mm_id}: Minimax Draft total ({draft_total} RSD) "
				f"!= ERPNext total ({expected} RSD). Delete draft in Minimax and Cancel+Amend in ERPNext."
			)
			frappe.db.set_value(
				reference_doctype,
				source_doc.name,
				{
					"minimax_sync_state": "Amount Mismatch",
					"minimax_sync_warning": warn,
					"minimax_row_version": remote.row_version,
					"minimax_synced_at": now_datetime(),
				},
				update_modified=False,
			)
			frappe.db.commit()
			frappe.throw(_(warn))

	outbox_name = frappe.db.get_value(
		"Minimax Outbox",
		{
			"reference_doctype": reference_doctype,
			"reference_name": source_doc.name,
			"status": ("!=", "CANCELLED"),
		},
		"name",
	)
	if not outbox_name:
		if reference_doctype == "Quotation":
			inv_type = "P"
			flow_val = "proforma"
		elif reference_doctype == "Payment Entry":
			inv_type = "R"
			flow_val = "advance"
		else:
			inv_type = (getattr(source_doc, "minimax_invoice_type", None) or "R").strip()
			if inv_type not in ("R", "P"):
				inv_type = "R"
			flow_val = "proforma" if inv_type == "P" else ("advance" if is_advance else "regular")
		outbox = frappe.get_doc(
			{
				"doctype": "Minimax Outbox",
				"company": source_doc.company,
				"reference_doctype": reference_doctype,
				"reference_name": source_doc.name,
				"flow_type": flow_val,
				"invoice_type": inv_type,
				"is_advance": 1 if is_advance else 0,
				"status": "DRAFT_AWAITING_ISSUE",
				"minimax_invoice_id": mm_id,
				"attempts": 0,
				"max_attempts": 12,
			}
		)
		outbox.insert(ignore_permissions=True)
		outbox_name = outbox.name

	doc = frappe.get_doc("Minimax Outbox", outbox_name)
	record = OutboxRecord(
		name=doc.name,
		company=doc.company,
		reference_name=doc.reference_name,
		invoice_type=doc.invoice_type or "R",
		is_advance=bool(doc.is_advance),
		status=doc.status,
		attempts=int(doc.attempts or 0),
		max_attempts=int(doc.max_attempts or 12),
		minimax_invoice_id=int(doc.minimax_invoice_id or mm_id),
		minimax_display_number=doc.minimax_display_number,
		minimax_row_version=doc.minimax_row_version,
		request_payload=doc.request_payload,
		response_payload=doc.response_payload,
		last_error=doc.last_error,
		reference_doctype=getattr(doc, "reference_doctype", None) or reference_doctype,
		flow_type=getattr(doc, "flow_type", None) or "regular",
	)
	result = execute_outbox_step(
		record,
		repo=FrappeOutboundRepository(settings),
		transport=tr,
		now_fn=now_datetime,
		force_issue=True,
	)
	return {
		"outbox_name": result.name,
		"status": result.status,
		"minimax_invoice_id": result.minimax_invoice_id,
		"minimax_display_number": result.minimax_display_number,
		"last_error": result.last_error,
		"last_error_kind": result.last_error_kind,
	}


def enqueue_sales_invoice_manual(sales_invoice_name: str) -> dict[str, Any]:
	import frappe
	from frappe import _

	si = frappe.get_doc("Sales Invoice", sales_invoice_name)
	if si.docstatus != 1:
		frappe.throw(_("Sales Invoice must be submitted first."))
	if getattr(si, "minimax_status", None) == "DELETED":
		frappe.db.set_value(
			"Sales Invoice",
			si.name,
			{
				"minimax_id": None,
				"minimax_status": None,
				"minimax_row_version": None,
				"minimax_sync_state": None,
				"minimax_sync_warning": None,
			},
			update_modified=False,
		)
		si.reload()
	outbox_name = on_sales_invoice_submit(si, retry_failed=True)
	return {"outbox_name": outbox_name}


def enqueue_quotation_manual(quotation_name: str) -> dict[str, Any]:
	import frappe
	from frappe import _

	qt = frappe.get_doc("Quotation", quotation_name)
	if qt.docstatus != 1:
		frappe.throw(_("Quotation must be submitted first."))
	if getattr(qt, "minimax_status", None) == "DELETED":
		frappe.db.set_value(
			"Quotation",
			qt.name,
			{
				"minimax_id": None,
				"minimax_status": None,
				"minimax_row_version": None,
				"minimax_sync_state": None,
				"minimax_sync_warning": None,
			},
			update_modified=False,
		)
		qt.reload()
	outbox_name = on_quotation_submit(qt, retry_failed=True)
	return {"outbox_name": outbox_name}


def on_payment_entry_before_cancel(doc: Any, method: str | None = None) -> None:
	"""Block direct cancel of Payment Entry if its Minimax Advance Invoice (AV-) is already issued."""
	import frappe
	from frappe import _

	allow_override = bool(getattr(getattr(doc, "flags", None), "minimax_allow_cancel_issued", False))
	if (getattr(doc, "minimax_status", None) or "").strip().upper() == "I" and not allow_override:
		frappe.throw(
			_(
				"Cannot cancel Payment Entry {0} because Advance Invoice {1} is already issued in Minimax (Status=I). "
				"Storno the advance invoice in Minimax first."
			).format(doc.name, getattr(doc, "minimax_number", "") or getattr(doc, "minimax_id", ""))
		)


def on_payment_entry_cancel(doc: Any, method: str | None = None) -> None:
	"""Hook on Payment Entry on_cancel: cancels unsent outbox rows and deletes unpublished AV- drafts."""
	_cancel_document_outbox_and_draft(doc, reference_doctype="Payment Entry")


def enqueue_advance_payment_entry_manual(payment_entry_name: str) -> dict[str, Any]:
	"""Explicitly enqueue an Advance Invoice (AV-) for a submitted Customer Receive Payment Entry."""
	import frappe
	from frappe import _

	from .runtime import get_company_settings

	pe = frappe.get_doc("Payment Entry", payment_entry_name)
	pe_refs = getattr(pe, "references", None) or []
	errs = validate_advance_payment_entry(
		docstatus=int(getattr(pe, "docstatus", 0) or 0),
		payment_type=getattr(pe, "payment_type", None),
		party_type=getattr(pe, "party_type", None),
		paid_amount=float(getattr(pe, "paid_amount", 0.0) or 0.0),
		unallocated_amount=float(getattr(pe, "unallocated_amount", 0.0) or 0.0),
		has_invoice_references=any(
			getattr(r, "reference_doctype", None) == "Sales Invoice" for r in pe_refs
		),
	)
	if errs:
		frappe.throw(_("; ".join(errs)))

	settings = get_company_settings(pe.company, require_enabled=True)
	if not int(settings.currency_id or 0) or not int(settings.issued_invoice_template_id or 0):
		frappe.throw(
			_(
				"Minimax Settings for {0} is missing Currency ID or Issued Invoice Template ID. "
				"Open Minimax Settings and click 'Fetch Catalogs & Defaults'."
			).format(pe.company)
		)

	if getattr(pe, "minimax_status", None) == "DELETED":
		frappe.db.set_value(
			"Payment Entry",
			pe.name,
			{
				"minimax_id": None,
				"minimax_number": None,
				"minimax_advance_row_id": None,
				"minimax_status": None,
				"minimax_row_version": None,
				"minimax_sync_state": None,
				"minimax_sync_warning": None,
			},
			update_modified=False,
		)
		pe.reload()

	existing = frappe.db.get_value(
		"Minimax Outbox",
		{
			"reference_doctype": "Payment Entry",
			"reference_name": pe.name,
			"status": ("!=", "CANCELLED"),
		},
		["name", "status"],
		as_dict=True,
	)
	if existing:
		existing_name = str(existing["name"])
		if existing.get("status") in ("FAILED_MANUAL", "FAILED_RETRYABLE"):
			_requeue_failed_outbox("Payment Entry", pe.name, existing_name)
		return {"outbox_name": existing_name}

	outbox = frappe.get_doc(
		{
			"doctype": "Minimax Outbox",
			"company": pe.company,
			"reference_doctype": "Payment Entry",
			"reference_name": pe.name,
			"flow_type": "advance",
			"invoice_type": "R",
			"is_advance": 1,
			"status": "QUEUED",
			"attempts": 0,
			"max_attempts": 12,
		}
	)
	outbox.insert(ignore_permissions=True)
	frappe.enqueue(
		"rs_minimax_bridge_v2.services.outbound.process_outbox_entry",
		outbox_name=outbox.name,
		queue="short",
		enqueue_after_commit=True,
	)
	return {"outbox_name": outbox.name}


MAX_BULK_ISSUE_BATCH = 25


def bulk_issue_minimax_drafts(
	sales_invoice_names: list[str] | str,
	*,
	transport: Transport | None = None,
) -> dict[str, Any]:
	"""Bulk-issue eligible Minimax Drafts for submitted Sales Invoices respecting allow_write & quota."""
	import frappe
	from frappe import _

	from .runtime import get_company_settings

	if isinstance(sales_invoice_names, str):
		try:
			parsed = json.loads(sales_invoice_names)
		except ValueError as exc:
			raise ValueError(f"Invalid sales_invoice_names JSON: {exc}")
		raw_names = parsed if isinstance(parsed, list) else []
	else:
		raw_names = list(sales_invoice_names or [])

	names: list[str] = []
	seen: set[str] = set()
	for raw in raw_names:
		name = str(raw or "").strip()
		if name and name not in seen:
			seen.add(name)
			names.append(name)

	if not names:
		frappe.throw(_("Select at least one Sales Invoice."))
	if len(names) > MAX_BULK_ISSUE_BATCH:
		frappe.throw(
			_(
				"Bulk issue is limited to {0} invoices per batch to protect Minimax API quota."
			).format(MAX_BULK_ISSUE_BATCH)
		)

	if hasattr(frappe, "has_permission"):
		frappe.has_permission("Sales Invoice", "write", throw=True)

	issued: list[dict[str, Any]] = []
	skipped: list[dict[str, str]] = []
	failed: list[dict[str, str]] = []

	settings_cache: dict[str, Any] = {}
	blocked_companies: set[str] = set()

	for idx, name in enumerate(names):
		meta = frappe.db.get_value(
			"Sales Invoice",
			name,
			["name", "company", "docstatus", "minimax_id", "minimax_status", "minimax_sync_state"],
			as_dict=True,
		)
		if not meta:
			skipped.append({"name": name, "reason": "Sales Invoice not found"})
			continue
		if int(meta.get("docstatus") or 0) != 1:
			skipped.append({"name": name, "reason": "Not submitted"})
			continue
		if not meta.get("minimax_id") or (meta.get("minimax_status") or "").strip().upper() != "O":
			skipped.append({"name": name, "reason": "No unpublished Minimax Draft (Status != O)"})
			continue
		if meta.get("minimax_sync_state") == "Amount Mismatch":
			skipped.append({"name": name, "reason": "Amount Mismatch — review before issuing"})
			continue

		company = str(meta.get("company") or "")
		if company not in settings_cache:
			settings_cache[company] = get_company_settings(company, require_enabled=True)
		company_settings = settings_cache[company]
		if company in blocked_companies or not bool(getattr(company_settings, "allow_write", 0)):
			blocked_companies.add(company)
			failed.append(
				{
					"name": name,
					"error": (
						f"Write operations are disabled in Minimax Settings for {company} (allow_write=0)."
					),
				}
			)
			continue

		try:
			result = issue_minimax_draft_manual(
				name,
				reference_doctype="Sales Invoice",
				transport=transport,
			)
			if result.get("status") == "ISSUED":
				issued.append(
					{
						"name": name,
						"minimax_display_number": result.get("minimax_display_number"),
						"minimax_invoice_id": result.get("minimax_invoice_id"),
					}
				)
			elif result.get("last_error_kind") == "quota":
				failed.append(
					{
						"name": name,
						"error": str(result.get("last_error") or "Minimax API quota reached"),
					}
				)
				for rem in names[idx + 1 :]:
					skipped.append({"name": rem, "reason": "Stopped: Minimax API quota reached"})
				break
			else:
				failed.append(
					{
						"name": name,
						"error": str(result.get("last_error") or f"Status: {result.get('status')}"),
					}
				)
		except QuotaExceededError as exc:
			failed.append({"name": name, "error": str(exc)})
			for rem in names[idx + 1 :]:
				skipped.append({"name": rem, "reason": "Stopped: Minimax API quota reached"})
			break
		except ReadOnlyModeError as exc:
			blocked_companies.add(company)
			failed.append({"name": name, "error": str(exc)})
		except Exception as exc:
			if hasattr(frappe, "clear_last_message"):
				frappe.clear_last_message()
			failed.append({"name": name, "error": str(exc)})

	return {
		"issued": issued,
		"skipped": skipped,
		"failed": failed,
		"total_requested": len(names),
	}


try:
	import frappe as _frappe

	attach_minimax_pdf = _frappe.whitelist()(attach_minimax_pdf)
	bulk_issue_minimax_drafts = _frappe.whitelist()(bulk_issue_minimax_drafts)
	enqueue_advance_payment_entry_manual = _frappe.whitelist()(enqueue_advance_payment_entry_manual)
	enqueue_quotation_manual = _frappe.whitelist()(enqueue_quotation_manual)
	enqueue_sales_invoice_manual = _frappe.whitelist()(enqueue_sales_invoice_manual)
	issue_minimax_draft_manual = _frappe.whitelist()(issue_minimax_draft_manual)
	refresh_invoice_status_from_minimax = _frappe.whitelist()(refresh_invoice_status_from_minimax)
except ImportError:
	# Allows pure Python unit test runner outside Frappe container to import this module cleanly.
	pass
