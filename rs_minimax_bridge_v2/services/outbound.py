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


def resolve_line_pdv_fields(
	si_doc: Any,
	item_row: Any,
	defaults: OrgDefaults,
) -> tuple[str, str | None, str | None]:
	"""Resolve (zero_vat_code, vat_accounting_type, tax_exemption_reason_code) with row > invoice > org precedence."""
	zero_code = (
		getattr(item_row, "minimax_zero_vat_code", None)
		or getattr(si_doc, "minimax_zero_vat_code", None)
		or defaults.default_zero_vat_code
		or "O"
	)
	zero_vat_code = str(zero_code).strip().upper() or "O"

	vat_acc_raw = (
		getattr(item_row, "minimax_vat_accounting_type", None)
		or getattr(si_doc, "minimax_vat_accounting_type", None)
		or ""
	)
	vat_accounting_type = str(vat_acc_raw).strip() or None

	exemption_raw = (
		getattr(item_row, "minimax_tax_exemption_reason_code", None)
		or getattr(si_doc, "minimax_tax_exemption_reason_code", None)
		or ""
	)
	tax_exemption_reason_code = str(exemption_raw).strip() or None

	return zero_vat_code, vat_accounting_type, tax_exemption_reason_code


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


def preflight_validate_sales_invoice(si_doc: Any, settings_doc: Any) -> list[str]:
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

	lines: list[InvoiceLineInput] = []
	for row in getattr(si_doc, "items", None) or []:
		tax_pct = _extract_line_tax_percent(si_doc, row)
		zero_code, vat_acc, exemption_code = resolve_line_pdv_fields(si_doc, row, defaults)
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


class FrappeOutboundRepository:
	def __init__(self, settings_doc: Any):
		self.settings = settings_doc

	def build_invoice_input(
		self,
		record: OutboxRecord,
		transport: Transport,
	) -> tuple[InvoiceBuildInput, OrgDefaults]:
		import frappe

		from .masterdata import (
			FrappeMappingStore,
			MasterdataResolver,
			parse_cached_vat_rates,
			resolve_vat_rate_for_percent,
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

		si = frappe.get_doc("Sales Invoice", record.reference_name)
		cust_doc = frappe.get_doc("Customer", si.customer)

		address_line, postal_code, city = "", "", ""
		addr_name = getattr(si, "customer_address", None) or getattr(cust_doc, "customer_primary_address", None)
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
			si.customer,
			CustomerBuildInput(
				name=cust_doc.customer_name or si.customer,
				address=address_line,
				postal_code=postal_code,
				city=city,
				tax_number=getattr(cust_doc, "tax_id", None) or getattr(si, "tax_id", None),
				registration_number=getattr(cust_doc, "minimax_registration_number", None),
				budget_user_number=getattr(cust_doc, "minimax_budget_user_number", None),
				subject_to_vat=(
					(getattr(cust_doc, "minimax_subject_to_vat", None) or "D").strip().upper() or "D"
				),
				einvoice_issuing=getattr(cust_doc, "minimax_einvoice_issuing", None) or None,
			),
		)

		currency_id = store.get_minimax_id("Currency", si.currency, "Currency") or defaults.currency_id

		lines: list[InvoiceLineInput] = []
		for row in si.items:
			is_stock = bool(frappe.db.get_value("Item", row.item_code, "is_stock_item"))
			tax_pct = _extract_line_tax_percent(si, row)
			zero_vat_code, vat_accounting_type, tax_exemption_reason_code = resolve_line_pdv_fields(
				si, row, defaults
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
					item_type="A" if record.is_advance else ("B" if is_stock else "S"),
					unit_of_measurement=row.uom or "kom",
				),
			)

			wh_id = None
			if is_stock and getattr(row, "warehouse", None):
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
					is_stock_item=is_stock,
					warehouse_id=wh_id,
					vat_accounting_type=vat_accounting_type,
					tax_exemption_reason_code=tax_exemption_reason_code,
					vat_rate_code=vat_rate.code,
				)
			)

		header = extract_invoice_header_pdv_fields(si)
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
			currency_id=currency_id,
			exchange_rate=exch_rate,
			document_reference=header["document_reference"],
			original_document_type=header["original_document_type"],
			original_document_date=header["original_document_date"],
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
		frappe.db.set_value(
			"Sales Invoice",
			record.reference_name,
			{
				"minimax_id": str(minimax_invoice_id),
				"minimax_status": "O",
				"minimax_sync_state": "Draft in Minimax",
				"minimax_sync_warning": None,
			},
			update_modified=False,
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
		frappe.db.set_value(
			"Sales Invoice",
			record.reference_name,
			{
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
			},
			update_modified=False,
		)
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
		frappe.db.set_value(
			"Sales Invoice",
			record.reference_name,
			{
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
			},
			update_modified=False,
		)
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
		frappe.db.commit()


def on_sales_invoice_submit(doc: Any, method: str | None = None) -> str | None:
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
		"name",
	)
	if existing:
		return str(existing)

	inv_type = (getattr(doc, "minimax_invoice_type", None) or "R").strip()
	if inv_type not in ("R", "P"):
		inv_type = "R"

	outbox = frappe.get_doc(
		{
			"doctype": "Minimax Outbox",
			"company": doc.company,
			"reference_doctype": "Sales Invoice",
			"reference_name": doc.name,
			"invoice_type": inv_type,
			"is_advance": 1 if getattr(doc, "minimax_is_advance", 0) else 0,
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
	import frappe
	from frappe import _

	from .runtime import get_company_settings

	queued_names = frappe.get_all(
		"Minimax Outbox",
		filters={
			"reference_doctype": "Sales Invoice",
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
				"reference_doctype": "Sales Invoice",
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


def delete_minimax_draft_on_cancel(
	sales_invoice_name: str,
	company: str,
	minimax_invoice_id: int,
	*,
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
			"Sales Invoice",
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
			f"ERPNext invoice was cancelled, but Minimax document #{minimax_invoice_id} "
			f"({disp or 'I'}) was already issued. Storno manually in Minimax."
		)
		frappe.db.set_value(
			"Sales Invoice",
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
		si = frappe.get_doc("Sales Invoice", sales_invoice_name)
		si.add_comment("Comment", warn)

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
	transport: Transport | None = None,
) -> dict[str, Any]:
	import frappe
	from frappe import _

	from .runtime import build_company_transport

	si = frappe.get_doc("Sales Invoice", sales_invoice_name)
	if not getattr(si, "minimax_id", None):
		frappe.throw(_("Sales Invoice {0} has no Minimax IssuedInvoiceId.").format(sales_invoice_name))

	_settings, tr, _quota = build_company_transport(si.company, transport=transport)
	mm_id = int(si.minimax_id)
	row_version = getattr(si, "minimax_row_version", None)
	if not row_version:
		remote = api.get_issued_invoice(tr, mm_id)
		row_version = remote.row_version or ""

	pdf = api.generate_invoice_pdf(tr, mm_id, row_version)
	pdf_bytes = base64.b64decode(pdf.attachment_data_b64)
	label = getattr(si, "minimax_number", None) or f"minimax-{mm_id}"
	file_name = f"{label}.pdf"

	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"attached_to_doctype": "Sales Invoice",
			"attached_to_name": si.name,
			"is_private": 1,
			"content": pdf_bytes,
		}
	)
	file_doc.save(ignore_permissions=True)
	return {"attachment_id": pdf.attachment_id, "file_name": file_name, "file_url": file_doc.file_url}


def _mark_local_draft_deleted(sales_invoice_name: str, minimax_id: int) -> None:
	import frappe
	from frappe.utils import now_datetime

	warn = (
		f"Minimax Draft #{minimax_id} was deleted in Minimax. "
		"Cancel & Amend in ERPNext or re-send draft."
	)
	frappe.db.set_value(
		"Sales Invoice",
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
			"reference_doctype": "Sales Invoice",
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
	display_number: str | None,
	row_version: str | None,
	warning: str | None,
) -> None:
	import frappe

	outbox_names = frappe.get_all(
		"Minimax Outbox",
		filters={
			"reference_doctype": "Sales Invoice",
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
	base_total = getattr(si_doc, "base_grand_total", None)
	if base_total is not None:
		return round2(float(base_total))
	conv_rate = float(getattr(si_doc, "conversion_rate", 1.0) or 1.0)
	return round2(float(getattr(si_doc, "grand_total", 0.0) or 0.0) * conv_rate)


def refresh_invoice_status_from_minimax_impl(
	sales_invoice_name: str,
	*,
	transport: Transport | None = None,
) -> dict[str, Any]:
	"""Fetch latest status, drift state, payment info, and SEF XML readiness (1 API request)."""
	import frappe
	from frappe import _
	from frappe.utils import now_datetime

	from .runtime import build_company_transport

	si = frappe.get_doc("Sales Invoice", sales_invoice_name)
	if not getattr(si, "minimax_id", None):
		frappe.throw(_("Sales Invoice {0} has no Minimax IssuedInvoiceId.").format(sales_invoice_name))

	settings, tr, _quota = build_company_transport(si.company, transport=transport)
	mm_id = int(si.minimax_id)
	try:
		remote = api.get_issued_invoice(tr, mm_id)
	except MinimaxApiError as exc:
		if exc.status == 404:
			_mark_local_draft_deleted(si.name, mm_id)
			return {
				"minimax_status": "DELETED",
				"minimax_sync_state": "Draft Deleted in Minimax",
				"minimax_payment_status": getattr(si, "minimax_payment_status", None),
				"minimax_paid_value": float(getattr(si, "minimax_paid_value", 0.0) or 0.0),
			}
		raise

	local_base_total = _si_expected_domestic_total(si)
	is_advance = bool(getattr(si, "minimax_is_advance", 0))
	decision = evaluate_invoice_sync(
		local_row_version=getattr(si, "minimax_row_version", None),
		local_paid_value=float(getattr(si, "minimax_paid_value", 0.0) or 0.0),
		remote=remote,
		payment_source=getattr(settings, "payment_source", "none") or "none",
		sef_detector=EInvoiceAttachmentSefDetector(),
		local_status=getattr(si, "minimax_status", None),
		local_base_grand_total=local_base_total,
		is_advance=is_advance,
		local_posting_date=str(getattr(si, "posting_date", "") or ""),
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
		"minimax_number": remote.display_number or getattr(si, "minimax_number", None),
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
	if decision.sef_sent is not None:
		updates["minimax_sef_sent"] = sef_val

	frappe.db.set_value("Sales Invoice", si.name, updates, update_modified=False)
	if remote.status == "I":
		_sync_outbox_rows_issued(
			si.name,
			display_number=remote.display_number,
			row_version=remote.row_version,
			warning=sync_warning,
		)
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
	}


def refresh_invoice_status_from_minimax(sales_invoice_name: str) -> dict[str, Any]:
	return refresh_invoice_status_from_minimax_impl(sales_invoice_name)


def attach_minimax_pdf(sales_invoice_name: str) -> dict[str, Any]:
	return attach_minimax_pdf_impl(sales_invoice_name)


def issue_minimax_draft_manual(
	sales_invoice_name: str,
	*,
	transport: Transport | None = None,
) -> dict[str, Any]:
	"""Explicitly issue an unpublished Minimax Draft from ERPNext after checking for drift."""
	import frappe
	from frappe import _
	from frappe.utils import now_datetime

	from .runtime import build_company_transport

	si = frappe.get_doc("Sales Invoice", sales_invoice_name)
	if si.docstatus != 1:
		frappe.throw(_("Sales Invoice must be submitted first."))
	if not getattr(si, "minimax_id", None) or getattr(si, "minimax_status", None) == "DELETED":
		frappe.throw(_("Sales Invoice {0} has no active Minimax Draft.").format(sales_invoice_name))

	settings, tr, _quota = build_company_transport(si.company, transport=transport)
	mm_id = int(si.minimax_id)
	try:
		remote = api.get_issued_invoice(tr, mm_id)
	except MinimaxApiError as exc:
		if exc.status == 404:
			_mark_local_draft_deleted(si.name, mm_id)
			frappe.throw(
				_("Minimax Draft #{0} was already deleted in Minimax. Re-send a new draft first.").format(
					mm_id
				)
			)
		raise

	if remote.status == "O":
		draft_total = calculate_draft_domestic_total(remote)
		expected = expected_minimax_domestic_total(
			base_grand_total=_si_expected_domestic_total(si),
			is_advance=bool(getattr(si, "minimax_is_advance", 0)),
			remote_status="O",
		)
		if draft_total is not None and not reconcile_grand_total(expected, draft_total):
			warn = (
				f"Cannot issue Minimax Draft #{mm_id}: Minimax Draft total ({draft_total} RSD) "
				f"!= ERPNext total ({expected} RSD). Delete draft in Minimax and Cancel+Amend in ERPNext."
			)
			frappe.db.set_value(
				"Sales Invoice",
				si.name,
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
			"reference_doctype": "Sales Invoice",
			"reference_name": si.name,
			"status": ("!=", "CANCELLED"),
		},
		"name",
	)
	if not outbox_name:
		inv_type = (getattr(si, "minimax_invoice_type", None) or "R").strip()
		if inv_type not in ("R", "P"):
			inv_type = "R"
		outbox = frappe.get_doc(
			{
				"doctype": "Minimax Outbox",
				"company": si.company,
				"reference_doctype": "Sales Invoice",
				"reference_name": si.name,
				"invoice_type": inv_type,
				"is_advance": 1 if getattr(si, "minimax_is_advance", 0) else 0,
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
	outbox_name = on_sales_invoice_submit(si)
	return {"outbox_name": outbox_name}


try:
	import frappe as _frappe

	attach_minimax_pdf = _frappe.whitelist()(attach_minimax_pdf)
	enqueue_sales_invoice_manual = _frappe.whitelist()(enqueue_sales_invoice_manual)
	issue_minimax_draft_manual = _frappe.whitelist()(issue_minimax_draft_manual)
	refresh_invoice_status_from_minimax = _frappe.whitelist()(refresh_invoice_status_from_minimax)
except ImportError:
	# Allows pure Python unit test runner outside Frappe container to import this module cleanly.
	pass
