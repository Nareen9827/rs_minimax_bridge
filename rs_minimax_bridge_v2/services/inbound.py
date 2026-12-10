"""Inbound Minimax ReceivedInvoice -> ERPNext Purchase Invoice (Draft) sync.

Quota cost:
- 1 page of up to 100 received invoices = 1 API request (all header fields including
  InvoiceAmount, DocumentReference, Customer, PaymentStatus, and RowVersion are present
  directly on the list response, verified in t8_list.json!).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from ..domain.inbound_mapper import (
	PurchaseInvoiceDraftSpec,
	build_purchase_invoice_draft_spec,
	select_payable_account_for_currency,
	truncate_data_field,
)
from ..minimax import api
from ..minimax.schemas import ReceivedInvoice
from ..minimax.transport import Transport


@dataclass
class LocalPurchaseInvoiceState:
	erp_name: str
	minimax_received_invoice_id: int
	row_version: str | None


class InboundSyncStore(Protocol):
	def get_existing_by_received_ids(
		self,
		received_ids: list[int],
	) -> dict[int, LocalPurchaseInvoiceState]: ...

	def create_draft_purchase_invoice(self, spec: PurchaseInvoiceDraftSpec) -> str: ...

	def update_existing_status(
		self,
		existing: LocalPurchaseInvoiceState,
		remote: ReceivedInvoice,
	) -> None: ...


def run_received_invoices_sync(
	*,
	transport: Transport,
	store: InboundSyncStore,
	page_size: int = 100,
	max_pages: int = 5,
	is_background: bool = True,
	company_currency: str | None = None,
) -> dict[str, int]:
	created = 0
	updated = 0
	skipped = 0
	target_ccy = company_currency.strip().upper() if company_currency else None

	for page_num in range(1, max_pages + 1):
		page = api.list_received_invoices(
			transport,
			page=page_num,
			page_size=page_size,
			is_background=is_background,
		)
		if not page.rows:
			break

		remote_by_id = {r.received_invoice_id: r for r in page.rows}
		existing_map = store.get_existing_by_received_ids(list(remote_by_id.keys()))

		for rcv_id, remote in remote_by_id.items():
			existing = existing_map.get(rcv_id)
			if existing is None:
				remote_ccy = (remote.currency.name or "").strip().upper() if remote.currency else ""
				if (
					target_ccy
					and remote_ccy
					and remote_ccy != target_ccy
					and remote.invoice_amount > 0
					and abs(remote.invoice_value - remote.invoice_amount) <= 0.01
					and abs(remote.invoice_amount_domestic - remote.invoice_amount) <= 0.01
				):
					remote = api.get_received_invoice(transport, rcv_id, is_background=is_background)
				spec = build_purchase_invoice_draft_spec(remote)
				store.create_draft_purchase_invoice(spec)
				created += 1
			elif existing.row_version != remote.row_version:
				store.update_existing_status(existing, remote)
				updated += 1
			else:
				skipped += 1

		if page_num * page_size >= page.total_rows:
			break

	return {"created": created, "updated": updated, "skipped": skipped}


class FrappeInboundSyncStore:
	def __init__(self, settings_doc: Any):
		self.settings = settings_doc
		self._mapping_store = None

	def _mappings(self):
		if self._mapping_store is None:
			from .masterdata import FrappeMappingStore

			self._mapping_store = FrappeMappingStore(self.settings.company)
		return self._mapping_store

	def get_existing_by_received_ids(
		self,
		received_ids: list[int],
	) -> dict[int, LocalPurchaseInvoiceState]:
		import frappe

		if not received_ids:
			return {}
		rows = frappe.get_all(
			"Purchase Invoice",
			filters={
				"company": self.settings.company,
				"docstatus": ("!=", 2),
				"minimax_received_invoice_id": ("in", [str(i) for i in received_ids]),
			},
			fields=["name", "minimax_received_invoice_id", "minimax_row_version"],
		)
		out: dict[int, LocalPurchaseInvoiceState] = {}
		for r in rows:
			try:
				rid = int(r["minimax_received_invoice_id"])
			except (TypeError, ValueError):
				continue
			out[rid] = LocalPurchaseInvoiceState(
				erp_name=r["name"],
				minimax_received_invoice_id=rid,
				row_version=r.get("minimax_row_version"),
			)
		return out

	def _resolve_or_create_erp_supplier(self, minimax_supplier_id: int | None, supplier_name: str) -> str:
		import frappe

		safe_name = truncate_data_field(supplier_name, 140) or "Unknown Minimax Supplier"
		store = self._mappings()
		if minimax_supplier_id is not None:
			mapped = store.get_erp_name("Supplier", "Customer", minimax_supplier_id)
			if mapped and frappe.db.exists("Supplier", mapped):
				return mapped

		existing = frappe.db.get_value("Supplier", {"supplier_name": safe_name}, "name")
		if not existing and frappe.db.exists("Supplier", safe_name):
			existing = safe_name

		if not existing:
			default_group = (
				frappe.db.get_single_value("Buying Settings", "supplier_group")
				or frappe.db.get_value("Supplier Group", {"is_group": 0}, "name")
			)
			sup = frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": safe_name,
					"supplier_group": default_group,
				}
			)
			sup.insert(ignore_permissions=True)
			existing = sup.name

		if minimax_supplier_id is not None:
			store.save_mapping(
				erp_doctype="Supplier",
				erp_name=str(existing),
				minimax_entity="Customer",
				minimax_id=minimax_supplier_id,
				minimax_name=safe_name,
			)
		return str(existing)

	def _resolve_payable_account(
		self,
		supplier: str,
		invoice_currency: str,
		company_currency: str,
	) -> str | None:
		import frappe

		inv_ccy = (invoice_currency or "").strip().upper()
		comp_ccy = (company_currency or "").strip().upper()
		if not inv_ccy or inv_ccy == comp_ccy:
			return None

		party_rows = frappe.get_all(
			"Party Account",
			filters={
				"parenttype": "Supplier",
				"parent": supplier,
				"company": self.settings.company,
			},
			fields=["account"],
		)
		supplier_accounts: list[tuple[str, str | None]] = []
		for row in party_rows:
			acc_name = row.get("account")
			if acc_name:
				acc_ccy = frappe.db.get_value("Account", acc_name, "account_currency")
				supplier_accounts.append((acc_name, acc_ccy))

		payable_rows = frappe.get_all(
			"Account",
			filters={
				"company": self.settings.company,
				"root_type": "Liability",
				"account_type": "Payable",
				"account_currency": inv_ccy,
				"is_group": 0,
				"disabled": 0,
			},
			fields=["name", "account_currency"],
			order_by="account_number asc, name asc",
		)
		company_payable_accounts = [
			(r["name"], r.get("account_currency")) for r in payable_rows if r.get("name")
		]
		return select_payable_account_for_currency(
			invoice_currency=inv_ccy,
			company_currency=comp_ccy,
			supplier_accounts=supplier_accounts,
			company_payable_accounts=company_payable_accounts,
		)

	def create_draft_purchase_invoice(self, spec: PurchaseInvoiceDraftSpec) -> str:
		import frappe
		from frappe import _
		from frappe.utils import now_datetime, nowdate

		item_code = getattr(self.settings, "received_invoice_item", None)
		if not item_code:
			frappe.throw(
				_(
					"Configure 'Received Invoice Summary Item' in Minimax Settings for {0} "
					"before importing received invoices."
				).format(self.settings.company)
			)

		supplier = self._resolve_or_create_erp_supplier(spec.minimax_supplier_id, spec.supplier_name)
		company_ccy = frappe.db.get_value("Company", self.settings.company, "default_currency") or "RSD"
		posting_date = spec.posting_date or nowdate()
		pi_currency = (spec.currency_code or company_ccy).strip().upper()
		bill_no = truncate_data_field(spec.bill_no, 140) or f"MM-RCV-{spec.minimax_received_invoice_id}"

		pi_data: dict[str, Any] = {
			"doctype": "Purchase Invoice",
			"company": self.settings.company,
			"supplier": supplier,
			"posting_date": posting_date,
			"due_date": max(spec.due_date or posting_date, posting_date),
			"bill_no": bill_no,
			"bill_date": spec.bill_date or posting_date,
			"currency": pi_currency,
			"remarks": spec.remarks,
			"minimax_received_invoice_id": str(spec.minimax_received_invoice_id),
			"minimax_payment_status": spec.payment_status,
			"minimax_row_version": spec.row_version,
			"minimax_synced_at": now_datetime(),
			"items": [
				{
					"item_code": item_code,
					"qty": 1.0,
					"rate": spec.total_amount,
				}
			],
		}
		if pi_currency != company_ccy.strip().upper() and spec.exchange_rate and spec.exchange_rate > 0:
			pi_data["conversion_rate"] = float(spec.exchange_rate)
		payable_account = self._resolve_payable_account(supplier, pi_currency, company_ccy)
		if payable_account:
			pi_data["credit_to"] = payable_account

		pi = frappe.get_doc(pi_data)
		pi.insert(ignore_permissions=True)
		return pi.name

	def update_existing_status(
		self,
		existing: LocalPurchaseInvoiceState,
		remote: ReceivedInvoice,
	) -> None:
		import frappe
		from frappe.utils import now_datetime

		frappe.db.set_value(
			"Purchase Invoice",
			existing.erp_name,
			{
				"minimax_payment_status": remote.payment_status,
				"minimax_row_version": remote.row_version,
				"minimax_synced_at": now_datetime(),
			},
			update_modified=False,
		)


def sync_company_received_invoices(
	company: str,
	*,
	is_background: bool = True,
	transport: Transport | None = None,
) -> dict[str, int]:
	import frappe

	from .runtime import build_company_transport

	settings, tr, _quota = build_company_transport(company, transport=transport)
	company_ccy = frappe.db.get_value("Company", company, "default_currency") or "RSD"
	result = run_received_invoices_sync(
		transport=tr,
		store=FrappeInboundSyncStore(settings),
		is_background=is_background,
		company_currency=company_ccy,
	)
	frappe.db.commit()
	return result
