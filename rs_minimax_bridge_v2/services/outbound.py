"""Outbound Sales Invoice -> Minimax IssuedInvoice service (D2, D3).

Quota cost:
- on_sales_invoice_submit = 0 API requests (local preflight + Outbox enqueue only)
- normal issue cycle (QUEUED -> DRAFT_CREATED -> ISSUED) = 3 API requests
  (POST /issuedinvoices -> GET /issuedinvoices/{id} -> PUT .../actions/issue)
- crash recovery when draft was already created = 2 API requests (GET -> PUT)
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
)
from ..domain.invoice_math import reconcile_grand_total, round2
from ..minimax import api
from ..minimax.schemas import IssuedInvoice
from ..minimax.transport import (
	ForbiddenActionError,
	MinimaxApiError,
	MinimaxError,
	QuotaExceededError,
	ReadOnlyModeError,
	Transport,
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
) -> OutboxRecord:
	"""Execute the crash-safe outbound state machine for one Minimax Outbox record."""
	if record.status in ("ISSUED", "CANCELLED"):
		return record

	record.attempts += 1
	try:
		invoice_input, defaults = repo.build_invoice_input(record, transport)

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

		# Phase 2: Fetch RowVersion (and detect if a prior worker already issued it before crashing).
		current = api.get_issued_invoice(transport, int(record.minimax_invoice_id))
		if current.status == "I":
			issued = current
		else:
			if not current.row_version:
				raise MinimaxError(f"Draft {record.minimax_invoice_id} has no RowVersion")
			issued = api.issue_invoice(transport, int(record.minimax_invoice_id), current.row_version)

		expected_val = 0.0 if record.is_advance else invoice_input.grand_total
		reconciled = reconcile_grand_total(expected_val, issued.invoice_value)

		record.status = "ISSUED"
		record.minimax_display_number = issued.display_number
		record.minimax_row_version = issued.row_version
		record.last_error = None if reconciled else (
			f"Warning: ERPNext grand_total ({invoice_input.grand_total}) != "
			f"Minimax InvoiceValue ({issued.invoice_value})"
		)
		repo.mark_issued(record, issued=issued, reconciled=reconciled)
		return record

	except Exception as exc:
		permanent = _is_permanent_failure(exc)
		can_retry = (not permanent) and (record.attempts < max(1, record.max_attempts))
		backoff_minutes = min(60, 2 ** min(record.attempts, 6))
		next_retry = (now_fn() + timedelta(minutes=backoff_minutes)) if can_retry else None
		record.status = "FAILED_RETRYABLE" if can_retry else "FAILED_MANUAL"
		record.last_error = str(exc)[:1000]
		record.next_retry_at = next_retry
		repo.mark_failed(
			record,
			retryable=can_retry,
			error_message=record.last_error,
			next_retry_at=next_retry,
		)
		return record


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
				einvoice_issuing=getattr(cust_doc, "minimax_einvoice_issuing", None) or None,
			),
		)

		currency_id = store.get_minimax_id("Currency", si.currency, "Currency") or defaults.currency_id

		lines: list[InvoiceLineInput] = []
		for row in si.items:
			is_stock = bool(frappe.db.get_value("Item", row.item_code, "is_stock_item"))
			tax_pct = _extract_line_tax_percent(si, row)
			vat_rate = resolve_vat_rate_for_percent(vat_rates=vat_rates, tax_percent=tax_pct)

			mm_item_id = resolver.resolve_item_id(
				row.item_code,
				ItemBuildInput(
					name=row.item_name or row.item_code,
					code=row.item_code,
					vat_rate_id=vat_rate.vat_rate_id,
					item_type="B" if is_stock else "S",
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
				)
			)

		posting_date = str(si.posting_date)
		due_date = str(getattr(si, "due_date", None) or posting_date)
		build_input = InvoiceBuildInput(
			customer_id=mm_customer_id,
			date_issued=posting_date,
			date_transaction=posting_date,
			date_due=due_date,
			lines=lines,
			grand_total=round2(float(si.grand_total)),
			invoice_type=record.invoice_type,
			is_advance_invoice=record.is_advance,
			currency_id=currency_id,
			exchange_rate=float(getattr(si, "conversion_rate", 1.0) or 1.0),
			document_reference=getattr(si, "po_no", None) or None,
			notes=f"ERPNext:{si.name}",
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
			{"minimax_id": str(minimax_invoice_id), "minimax_status": "O"},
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
		summary_resp = json.dumps(
			{
				"IssuedInvoiceId": issued.issued_invoice_id,
				"DisplayNumber": issued.display_number,
				"Status": issued.status,
				"PaymentStatus": issued.payment_status,
				"InvoiceValue": issued.invoice_value,
				"PaidValue": issued.paid_value,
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
				"minimax_payment_status": issued.payment_status,
				"minimax_paid_value": issued.paid_value,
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
			"max_attempts": 5,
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
	"""Hook on Sales Invoice on_cancel. Cancels unsent outbox entries; warns if already issued."""
	import frappe
	from frappe import _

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

	if getattr(doc, "minimax_id", None):
		frappe.msgprint(
			_(
				"Note: Minimax document #{0} ({1}) was already created in Minimax and must be "
				"stornoed or cancelled by the accountant in Minimax."
			).format(doc.minimax_id, getattr(doc, "minimax_number", "") or doc.minimax_status or "Draft"),
			indicator="orange",
		)


def process_outbox_entry(outbox_name: str, *, transport: Transport | None = None) -> dict[str, Any]:
	import frappe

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
	result = execute_outbox_step(record, repo=FrappeOutboundRepository(settings), transport=tr)
	return {
		"outbox_name": result.name,
		"status": result.status,
		"minimax_invoice_id": result.minimax_invoice_id,
		"minimax_display_number": result.minimax_display_number,
		"last_error": result.last_error,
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


def attach_minimax_pdf(sales_invoice_name: str) -> dict[str, Any]:
	return attach_minimax_pdf_impl(sales_invoice_name)


def enqueue_sales_invoice_manual(sales_invoice_name: str) -> dict[str, Any]:
	import frappe
	from frappe import _

	si = frappe.get_doc("Sales Invoice", sales_invoice_name)
	if si.docstatus != 1:
		frappe.throw(_("Sales Invoice must be submitted first."))
	outbox_name = on_sales_invoice_submit(si)
	return {"outbox_name": outbox_name}


try:
	import frappe as _frappe

	attach_minimax_pdf = _frappe.whitelist()(attach_minimax_pdf)
	enqueue_sales_invoice_manual = _frappe.whitelist()(enqueue_sales_invoice_manual)
except ImportError:
	# Allows pure Python unit test runner outside Frappe container to import this module cleanly.
	pass
