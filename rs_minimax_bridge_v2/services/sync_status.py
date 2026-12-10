"""Incremental status sync from Minimax issuedinvoices list -> ERPNext Sales Invoice.

Quota cost:
- N unchanged invoices on 1 page (up to 100 invoices) = 1 API request, 0 detail GETs.
- Changed payment status/PaidValue = updated directly from list response (0 detail GETs).
- When open Drafts (Status='O') exist in ERPNext, performs 1 extra list GET (?Status=O) and
  only fetches detail GET /issuedinvoices/{id} for drafts whose RowVersion changed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from ..domain.inbound_mapper import truncate_data_field
from ..domain.invoice_math import round2
from ..domain.status_sync import (
	EInvoiceAttachmentSefDetector,
	SefDetector,
	SyncDecision,
	evaluate_invoice_sync,
)
from ..minimax import api
from ..minimax.schemas import IssuedInvoice
from ..minimax.transport import Transport


@dataclass
class LocalInvoiceState:
	erp_name: str
	minimax_id: int
	row_version: str | None
	paid_value: float
	minimax_status: str | None = None
	base_grand_total: float | None = None
	is_advance: bool = False
	posting_date: str | None = None
	sync_state: str | None = None


class StatusSyncStore(Protocol):
	def get_local_invoices_by_minimax_ids(self, minimax_ids: list[int]) -> dict[int, LocalInvoiceState]: ...

	def apply_sync_update(
		self,
		local: LocalInvoiceState,
		remote: IssuedInvoice,
		decision: SyncDecision,
	) -> None: ...


def run_issued_invoice_status_sync(
	*,
	transport: Transport,
	store: StatusSyncStore,
	payment_source: str = "none",
	sef_detector: SefDetector | None = None,
	page_size: int = 100,
	max_pages: int = 10,
	is_background: bool = True,
) -> dict[str, int]:
	checked = 0
	updated = 0
	payment_entries = 0
	drafts_deleted = 0
	detector = sef_detector or EInvoiceAttachmentSefDetector()

	seen_issued_ids: set[int] = set()
	scanned_all_issued = True

	for page_num in range(1, max_pages + 1):
		page = api.list_issued_invoices(
			transport,
			page=page_num,
			page_size=page_size,
			status="I",
			is_background=is_background,
		)
		if not page.rows:
			break

		remote_by_id = {inv.issued_invoice_id: inv for inv in page.rows}
		seen_issued_ids.update(remote_by_id.keys())
		local_map = store.get_local_invoices_by_minimax_ids(list(remote_by_id.keys()))

		for mm_id, remote in remote_by_id.items():
			local = local_map.get(mm_id)
			if local is None:
				continue
			checked += 1
			decision = evaluate_invoice_sync(
				local_row_version=local.row_version,
				local_paid_value=local.paid_value,
				remote=remote,
				payment_source=payment_source,
				sef_detector=detector,
				local_status=local.minimax_status,
				local_base_grand_total=local.base_grand_total,
				is_advance=local.is_advance,
				local_posting_date=local.posting_date,
			)
			if decision.changed:
				store.apply_sync_update(local, remote, decision)
				updated += 1
				if decision.should_create_payment_entry:
					payment_entries += 1

		if page_num * page_size >= page.total_rows:
			break
		if page_num == max_pages:
			scanned_all_issued = False

	get_open_drafts = getattr(store, "get_open_draft_invoices", None)
	open_drafts: list[LocalInvoiceState] = list(get_open_drafts()) if get_open_drafts else []
	pending_drafts = [d for d in open_drafts if d.minimax_id not in seen_issued_ids]

	if pending_drafts:
		remote_drafts_by_id: dict[int, IssuedInvoice] = {}
		scanned_all_drafts = True
		for page_num in range(1, max_pages + 1):
			draft_page = api.list_issued_invoices(
				transport,
				page=page_num,
				page_size=page_size,
				status="O",
				is_background=is_background,
			)
			if not draft_page.rows:
				break
			for row in draft_page.rows:
				remote_drafts_by_id[row.issued_invoice_id] = row
			if page_num * page_size >= draft_page.total_rows:
				break
			if page_num == max_pages:
				scanned_all_drafts = False

		mark_deleted = getattr(store, "mark_draft_deleted", None)
		for draft_local in pending_drafts:
			remote_stub = remote_drafts_by_id.get(draft_local.minimax_id)
			if remote_stub is not None:
				checked += 1
				if (
					draft_local.row_version is not None
					and draft_local.row_version == remote_stub.row_version
				):
					continue
				detail = api.get_issued_invoice(
					transport,
					draft_local.minimax_id,
					is_background=is_background,
				)
				decision = evaluate_invoice_sync(
					local_row_version=draft_local.row_version,
					local_paid_value=draft_local.paid_value,
					remote=detail,
					payment_source=payment_source,
					sef_detector=detector,
					local_status=draft_local.minimax_status,
					local_base_grand_total=draft_local.base_grand_total,
					is_advance=draft_local.is_advance,
					local_posting_date=draft_local.posting_date,
				)
				if decision.changed:
					store.apply_sync_update(draft_local, detail, decision)
					updated += 1
			elif scanned_all_issued and scanned_all_drafts and mark_deleted is not None:
				checked += 1
				mark_deleted(draft_local)
				drafts_deleted += 1

	return {
		"checked": checked,
		"updated": updated,
		"payment_entries": payment_entries,
		"drafts_deleted": drafts_deleted,
	}


class FrappeStatusSyncStore:
	def __init__(self, settings_doc: Any):
		self.settings = settings_doc

	def _rows_to_states(self, rows: list[dict[str, Any]]) -> list[LocalInvoiceState]:
		out: list[LocalInvoiceState] = []
		for r in rows:
			try:
				mid = int(r["minimax_id"])
			except (TypeError, ValueError):
				continue
			stored_paid = float(r.get("minimax_paid_value") or 0.0)
			conv_rate = float(r.get("conversion_rate") or 1.0)
			alloc_adv = round2(float(r.get("total_advance") or 0.0) * conv_rate)
			out.append(
				LocalInvoiceState(
					erp_name=r["name"],
					minimax_id=mid,
					row_version=r.get("minimax_row_version"),
					paid_value=max(stored_paid, alloc_adv),
					minimax_status=r.get("minimax_status"),
					base_grand_total=(
						float(r["base_grand_total"]) if r.get("base_grand_total") is not None else None
					),
					is_advance=bool(r.get("minimax_is_advance", 0)),
					posting_date=str(r["posting_date"]) if r.get("posting_date") else None,
					sync_state=r.get("minimax_sync_state"),
				)
			)
		return out

	def get_local_invoices_by_minimax_ids(self, minimax_ids: list[int]) -> dict[int, LocalInvoiceState]:
		import frappe

		if not minimax_ids:
			return {}
		str_ids = [str(i) for i in minimax_ids]
		rows = frappe.get_all(
			"Sales Invoice",
			filters={
				"company": self.settings.company,
				"docstatus": 1,
				"minimax_id": ("in", str_ids),
			},
			fields=[
				"name",
				"minimax_id",
				"minimax_status",
				"minimax_row_version",
				"minimax_paid_value",
				"base_grand_total",
				"total_advance",
				"conversion_rate",
				"minimax_is_advance",
				"posting_date",
				"minimax_sync_state",
			],
		)
		return {st.minimax_id: st for st in self._rows_to_states(rows)}

	def get_open_draft_invoices(self) -> list[LocalInvoiceState]:
		import frappe

		rows = frappe.get_all(
			"Sales Invoice",
			filters={
				"company": self.settings.company,
				"docstatus": 1,
				"minimax_status": "O",
				"minimax_id": ("is", "set"),
			},
			fields=[
				"name",
				"minimax_id",
				"minimax_status",
				"minimax_row_version",
				"minimax_paid_value",
				"base_grand_total",
				"total_advance",
				"conversion_rate",
				"minimax_is_advance",
				"posting_date",
				"minimax_sync_state",
			],
		)
		return self._rows_to_states(rows)

	def apply_sync_update(
		self,
		local: LocalInvoiceState,
		remote: IssuedInvoice,
		decision: SyncDecision,
	) -> None:
		import frappe
		from frappe.utils import now_datetime

		sef_val = "Unknown"
		if decision.sef_sent is True:
			sef_val = "Yes"
		elif decision.sef_sent is False:
			sef_val = "No"

		updates: dict[str, Any] = {
			"minimax_status": remote.status,
			"minimax_sync_state": decision.sync_state,
			"minimax_sync_warning": decision.warning,
			"minimax_payment_status": decision.raw_payment_status,
			"minimax_paid_value": decision.paid_value,
			"minimax_row_version": remote.row_version,
			"minimax_synced_at": now_datetime(),
		}
		if decision.display_number:
			updates["minimax_number"] = decision.display_number
		if remote.payment_reference:
			updates["minimax_payment_reference"] = truncate_data_field(remote.payment_reference, 140)
		if decision.sef_sent is not None:
			updates["minimax_sef_sent"] = sef_val

		frappe.db.set_value("Sales Invoice", local.erp_name, updates, update_modified=False)

		if remote.status == "I":
			outbox_names = frappe.get_all(
				"Minimax Outbox",
				filters={
					"reference_doctype": "Sales Invoice",
					"reference_name": local.erp_name,
					"status": ("in", ["DRAFT_CREATED", "DRAFT_AWAITING_ISSUE"]),
				},
				pluck="name",
			)
			for outbox_name in outbox_names:
				frappe.db.set_value(
					"Minimax Outbox",
					outbox_name,
					{
						"status": "ISSUED",
						"minimax_display_number": decision.display_number,
						"minimax_row_version": remote.row_version,
						"last_error": decision.warning,
						"next_retry_at": None,
					},
				)

		if (
			decision.sync_state == "Amount Mismatch"
			and decision.warning
			and (local.sync_state != "Amount Mismatch" or local.row_version != remote.row_version)
		):
			si = frappe.get_doc("Sales Invoice", local.erp_name)
			si.add_comment("Comment", decision.warning)

		if decision.should_create_payment_entry:
			self._create_payment_entry_delta(local.erp_name, decision.payment_delta)

	def mark_draft_deleted(self, local: LocalInvoiceState) -> None:
		import frappe
		from frappe.utils import now_datetime

		warn = (
			f"Minimax Draft #{local.minimax_id} was deleted in Minimax. "
			"Cancel & Amend in ERPNext or re-send draft."
		)
		frappe.db.set_value(
			"Sales Invoice",
			local.erp_name,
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
				"reference_name": local.erp_name,
				"status": ("in", ["DRAFT_CREATED", "DRAFT_AWAITING_ISSUE"]),
			},
			pluck="name",
		)
		for outbox_name in outbox_names:
			frappe.db.set_value(
				"Minimax Outbox",
				outbox_name,
				{"status": "CANCELLED", "last_error": "Draft deleted in Minimax"},
			)
		si = frappe.get_doc("Sales Invoice", local.erp_name)
		si.add_comment("Comment", warn)

	def _create_payment_entry_delta(self, sales_invoice_name: str, delta_amount: float) -> None:
		"""Create a Payment Entry in ERPNext when Minimax is configured as active payment_source (D5)."""
		import frappe
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from frappe.utils import nowdate

		si = frappe.get_doc("Sales Invoice", sales_invoice_name)
		outstanding = float(getattr(si, "outstanding_amount", 0.0) or 0.0)
		conv_rate = float(getattr(si, "conversion_rate", 1.0) or 1.0)
		company_ccy = frappe.db.get_value("Company", si.company, "default_currency")
		delta_in_invoice_ccy = delta_amount
		if conv_rate != 1.0 and company_ccy and getattr(si, "currency", None) != company_ccy:
			# Minimax PaidValue is in domestic currency; convert to invoice currency for Payment Entry.
			delta_in_invoice_ccy = round2(delta_amount / conv_rate)
		alloc = min(delta_in_invoice_ccy, outstanding)
		if alloc <= 0.0:
			return

		pe = get_payment_entry(
			"Sales Invoice",
			sales_invoice_name,
			party_amount=alloc,
		)
		pe.posting_date = nowdate()
		pe.reference_no = f"MINIMAX-SYNC-{si.minimax_number or si.minimax_id}"
		pe.reference_date = nowdate()
		if getattr(self.settings, "payment_mode_of_payment", None):
			pe.mode_of_payment = self.settings.payment_mode_of_payment
		pe.insert(ignore_permissions=True)
		pe.submit()


def sync_company_invoice_statuses(
	company: str,
	*,
	is_background: bool = True,
	transport: Transport | None = None,
) -> dict[str, int]:
	import frappe

	from .runtime import build_company_transport

	settings, tr, _quota = build_company_transport(company, transport=transport)
	result = run_issued_invoice_status_sync(
		transport=tr,
		store=FrappeStatusSyncStore(settings),
		payment_source=(settings.payment_source or "none"),
		is_background=is_background,
	)
	frappe.db.commit()
	return result
