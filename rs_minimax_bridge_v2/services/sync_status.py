"""Incremental status sync from Minimax issuedinvoices list -> ERPNext Sales Invoice.

Quota cost:
- N unchanged invoices on 1 page (up to 100 invoices) = 1 API request, 0 detail GETs.
- Changed payment status/PaidValue = updated directly from list response (0 detail GETs).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from ..domain.status_sync import NullSefDetector, SefDetector, SyncDecision, evaluate_invoice_sync
from ..minimax import api
from ..minimax.schemas import IssuedInvoice
from ..minimax.transport import Transport


@dataclass
class LocalInvoiceState:
	erp_name: str
	minimax_id: int
	row_version: str | None
	paid_value: float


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
	detector = sef_detector or NullSefDetector()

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
			)
			if decision.changed:
				store.apply_sync_update(local, remote, decision)
				updated += 1
				if decision.should_create_payment_entry:
					payment_entries += 1

		if page_num * page_size >= page.total_rows:
			break

	return {"checked": checked, "updated": updated, "payment_entries": payment_entries}


class FrappeStatusSyncStore:
	def __init__(self, settings_doc: Any):
		self.settings = settings_doc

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
			fields=["name", "minimax_id", "minimax_row_version", "minimax_paid_value"],
		)
		out: dict[int, LocalInvoiceState] = {}
		for r in rows:
			try:
				mid = int(r["minimax_id"])
			except (TypeError, ValueError):
				continue
			out[mid] = LocalInvoiceState(
				erp_name=r["name"],
				minimax_id=mid,
				row_version=r.get("minimax_row_version"),
				paid_value=float(r.get("minimax_paid_value") or 0.0),
			)
		return out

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
			"minimax_payment_status": decision.raw_payment_status,
			"minimax_paid_value": decision.paid_value,
			"minimax_row_version": remote.row_version,
			"minimax_synced_at": now_datetime(),
		}
		if decision.sef_sent is not None:
			updates["minimax_sef_sent"] = sef_val

		frappe.db.set_value("Sales Invoice", local.erp_name, updates, update_modified=False)

		if decision.should_create_payment_entry:
			self._create_payment_entry_delta(local.erp_name, decision.payment_delta)

	def _create_payment_entry_delta(self, sales_invoice_name: str, delta_amount: float) -> None:
		"""Create a Payment Entry in ERPNext when Minimax is configured as active payment_source (D5)."""
		import frappe
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from frappe.utils import nowdate

		si = frappe.get_doc("Sales Invoice", sales_invoice_name)
		outstanding = float(getattr(si, "outstanding_amount", 0.0) or 0.0)
		alloc = min(delta_amount, outstanding)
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
