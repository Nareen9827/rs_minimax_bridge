"""Inbound Minimax ReceivedInvoice -> ERPNext Purchase Invoice (Draft) sync.

Quota cost:
- 1 page of up to 100 received invoices = 1 API request (all header fields including
  InvoiceAmount, DocumentReference, Customer, PaymentStatus, and RowVersion are present
  directly on the list response, verified in t8_list.json!).
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass
from typing import Any, Protocol

from ..domain.inbound_mapper import (
	PurchaseInvoiceAttachmentSpec,
	PurchaseInvoiceDraftSpec,
	PurchaseInvoiceLineSpec,
	build_purchase_invoice_draft_spec,
	classify_sef_line_item_group,
	evaluate_received_invoice_payment_delta,
	select_input_vat_account,
	select_payable_account_for_currency,
	should_create_erp_item_for_line,
	truncate_data_field,
)
from ..domain.invoice_math import round2
from ..domain.ubl_parser import map_ubl_unit_code_to_uom
from ..minimax import api
from ..minimax.schemas import JournalEntry, ReceivedInvoice
from ..minimax.transport import MinimaxApiError, Transport


@dataclass
class LocalPurchaseInvoiceState:
	erp_name: str
	minimax_received_invoice_id: int
	row_version: str | None
	docstatus: int = 0
	paid_value: float = 0.0
	enrichment_source: str = "summary"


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
	fetch_attachments: bool = False,
	include_xml: bool = True,
	include_pdfs: bool = True,
	fetch_journal_entries: bool = False,
) -> dict[str, int]:
	created = 0
	updated = 0
	skipped = 0
	target_ccy = company_currency.strip().upper() if company_currency else None
	effective_company_ccy = target_ccy or "RSD"
	journal_entries: list[JournalEntry] = []
	journal_loaded = False

	def _load_journal_entries_once() -> list[JournalEntry]:
		nonlocal journal_entries, journal_loaded
		if not journal_loaded:
			try:
				journal_entries = api.list_journal_entries(
					transport,
					page=1,
					page_size=1000,
					is_background=is_background,
				).rows
			except MinimaxApiError as exc:
				if exc.status not in (403, 404):
					raise
				journal_entries = []
			journal_loaded = True
		return journal_entries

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
				attachments = []
				if fetch_attachments:
					try:
						attachments = api.list_received_invoice_attachments(
							transport,
							rcv_id,
							is_background=is_background,
						)
					except MinimaxApiError as exc:
						if exc.status not in (403, 404):
							raise
				spec = build_purchase_invoice_draft_spec(
					remote,
					attachments=attachments,
					include_xml=include_xml,
					include_pdfs=include_pdfs,
					company_currency=effective_company_ccy,
				)
				if not spec.xml_enriched and fetch_journal_entries:
					loaded_journals = _load_journal_entries_once()
					if loaded_journals:
						spec = build_purchase_invoice_draft_spec(
							remote,
							attachments=attachments,
							include_xml=False,
							include_pdfs=include_pdfs,
							journal_entries=loaded_journals,
							company_currency=effective_company_ccy,
						)
				store.create_draft_purchase_invoice(spec)
				created += 1
			elif existing.row_version != remote.row_version:
				if (
					existing.docstatus == 0
					and existing.enrichment_source == "summary"
					and fetch_journal_entries
				):
					re_enrich_fn = getattr(store, "re_enrich_draft_purchase_invoice", None)
					if re_enrich_fn is not None:
						loaded_journals = _load_journal_entries_once()
						if loaded_journals:
							re_spec = build_purchase_invoice_draft_spec(
								remote,
								include_xml=False,
								include_pdfs=False,
								journal_entries=loaded_journals,
								company_currency=effective_company_ccy,
							)
							if re_spec.enrichment_source == "pr_journal" and re_enrich_fn(
								existing, re_spec
							):
								updated += 1
								continue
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
		self._item_groups_cache: list[str] | None = None
		self._items_by_lower_cache: dict[str, str] | None = None

	def _available_item_groups(self) -> list[str]:
		import frappe

		if self._item_groups_cache is None:
			self._item_groups_cache = frappe.get_all("Item Group", filters={"is_group": 0}, pluck="name") or []
		return self._item_groups_cache

	def _items_by_lower(self) -> dict[str, str]:
		import frappe

		if self._items_by_lower_cache is None:
			rows = frappe.get_all("Item", fields=["name", "item_name"])
			self._items_by_lower_cache = {
				(r.get("item_name") or "").strip().lower(): str(r["name"])
				for r in rows
				if r.get("item_name")
			}
		return self._items_by_lower_cache

	def _resolve_account_by_code(
		self,
		account_code: str | None,
		*,
		allowed_root_types: tuple[str, ...] | None = None,
	) -> str | None:
		import frappe

		code = (account_code or "").strip()
		if not code:
			return None
		candidates = [code]
		if len(code) > 4:
			candidates.append(code[:4])

		for cand in candidates:
			base_filters: dict[str, Any] = {
				"company": self.settings.company,
				"is_group": 0,
				"disabled": 0,
			}
			if allowed_root_types:
				base_filters["root_type"] = ("in", list(allowed_root_types))
			exact = frappe.db.get_value("Account", {**base_filters, "account_number": cand}, "name")
			if exact:
				return str(exact)
			prefixed = frappe.get_all(
				"Account",
				filters={**base_filters, "name": ("like", f"{cand} - %")},
				pluck="name",
				limit=1,
			)
			if prefixed:
				return str(prefixed[0])
		return None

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
			fields=[
				"name",
				"minimax_received_invoice_id",
				"minimax_row_version",
				"docstatus",
				"minimax_paid_value",
				"minimax_enrichment_source",
			],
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
				docstatus=int(r.get("docstatus") or 0),
				paid_value=float(r.get("minimax_paid_value") or 0.0),
				enrichment_source=str(r.get("minimax_enrichment_source") or "summary"),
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

	def _resolve_input_vat_account(
		self,
		vat_percent: float,
		preferred_code: str | None = None,
	) -> str | None:
		import frappe

		if preferred_code:
			by_code = self._resolve_account_by_code(preferred_code, allowed_root_types=("Asset",))
			if by_code:
				return by_code

		tpl_names = frappe.get_all(
			"Purchase Taxes and Charges Template",
			filters={"company": self.settings.company, "disabled": 0},
			pluck="name",
		)
		purchase_tax_templates: list[tuple[str, str, float]] = []
		if tpl_names:
			tax_rows = frappe.get_all(
				"Purchase Taxes and Charges",
				filters={"parenttype": "Purchase Taxes and Charges Template", "parent": ("in", tpl_names)},
				fields=["parent", "account_head", "rate"],
			)
			for row in tax_rows:
				if row.get("account_head"):
					purchase_tax_templates.append(
						(str(row["parent"]), str(row["account_head"]), float(row.get("rate") or 0.0))
					)

		acc_rows = frappe.get_all(
			"Account",
			filters={
				"company": self.settings.company,
				"account_type": "Tax",
				"is_group": 0,
				"disabled": 0,
			},
			fields=["name", "root_type"],
			order_by="account_number asc, name asc",
		)
		company_tax_accounts = [(str(r["name"]), r.get("root_type")) for r in acc_rows if r.get("name")]
		return select_input_vat_account(
			vat_percent=vat_percent,
			configured_20_account=getattr(self.settings, "input_vat_20_account", None) or None,
			configured_10_account=getattr(self.settings, "input_vat_10_account", None) or None,
			purchase_tax_templates=purchase_tax_templates,
			company_tax_accounts=company_tax_accounts,
		)

	def _resolve_or_create_received_item(
		self,
		line: PurchaseInvoiceLineSpec,
		supplier: str,
		fallback_item_code: str,
	) -> str:
		import frappe

		if not int(getattr(self.settings, "auto_create_received_items", 1) or 0):
			return fallback_item_code

		cleaned_name = re.sub(r"\s+", " ", line.item_name or "").strip()
		safe_name = truncate_data_field(cleaned_name, 140)
		if not safe_name:
			return fallback_item_code

		seller_code = truncate_data_field(line.seller_item_id, 140) if line.seller_item_id else ""
		if seller_code:
			mapped_item = frappe.db.get_value(
				"Item Supplier",
				{"parenttype": "Item", "supplier": supplier, "supplier_part_no": seller_code},
				"parent",
			)
			if mapped_item and frappe.db.exists("Item", mapped_item):
				return str(mapped_item)

		existing_by_name = frappe.db.get_value("Item", {"item_name": safe_name}, "name")
		if existing_by_name:
			return str(existing_by_name)
		existing_ci = self._items_by_lower().get(safe_name.lower())
		if existing_ci and frappe.db.exists("Item", existing_ci):
			return existing_ci
		if frappe.db.exists("Item", safe_name):
			return safe_name

		available_groups = self._available_item_groups()
		configured_group = getattr(self.settings, "received_invoice_item_group", None) or None
		if line.forced_item_group:
			item_group = classify_sef_line_item_group(
				safe_name,
				line.unit_code,
				available_groups,
				line.forced_item_group,
			)
			if line.forced_item_group in available_groups:
				item_group = line.forced_item_group
		else:
			item_group = classify_sef_line_item_group(
				safe_name,
				line.unit_code,
				available_groups,
				configured_group,
			)
		if not item_group:
			item_group = frappe.db.get_value("Item", fallback_item_code, "item_group")
		if not item_group and available_groups:
			item_group = available_groups[0]

		mapped_uom = map_ubl_unit_code_to_uom(line.unit_code)
		stock_uom = mapped_uom if (mapped_uom and frappe.db.exists("UOM", mapped_uom)) else None
		if not stock_uom:
			stock_uom = frappe.db.get_value("Item", fallback_item_code, "stock_uom") or "Nos"

		candidate_code = safe_name
		if frappe.db.exists("Item", candidate_code):
			short_hash = hashlib.sha1(safe_name.encode("utf-8")).hexdigest()[:6]
			candidate_code = f"{candidate_code[:133].rstrip()}-{short_hash}"

		item_payload: dict[str, Any] = {
			"doctype": "Item",
			"item_code": candidate_code,
			"item_name": safe_name,
			"item_group": item_group,
			"stock_uom": stock_uom,
			"is_stock_item": 0,
			"is_purchase_item": 1,
			"is_sales_item": 1,
			"description": line.description or cleaned_name,
		}
		if seller_code:
			item_payload["supplier_items"] = [
				{"supplier": supplier, "supplier_part_no": seller_code}
			]

		item_doc = frappe.get_doc(item_payload)
		item_doc.insert(ignore_permissions=True)
		self._items_by_lower()[safe_name.lower()] = str(item_doc.name)
		return str(item_doc.name)

	def _attach_pdfs_to_purchase_invoice(
		self,
		pi_name: str,
		attachments: list[PurchaseInvoiceAttachmentSpec],
	) -> None:
		import frappe
		from frappe.utils.file_manager import save_file

		if not int(getattr(self.settings, "attach_received_pdfs", 1) or 0) or not attachments:
			return

		for att in attachments:
			try:
				content = base64.b64decode(att.content_base64)
				if not content:
					continue
				save_file(
					att.file_name,
					content,
					"Purchase Invoice",
					pi_name,
					is_private=1,
				)
			except Exception:
				frappe.log_error(
					title=f"Minimax PDF attach failed ({pi_name}: {att.file_name})",
					message=frappe.get_traceback(),
				)

	def _build_enriched_items_and_taxes(
		self,
		spec: PurchaseInvoiceDraftSpec,
		supplier: str,
		fallback_item_code: str,
	) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
		if not (spec.xml_enriched and spec.lines):
			return [], [], False

		resolved_taxes: list[tuple[Any, str]] = []
		for tx in spec.taxes:
			acc = self._resolve_input_vat_account(tx.vat_percent, preferred_code=tx.account_code)
			if not acc:
				return [], [], False
			resolved_taxes.append((tx, acc))

		items_payload: list[dict[str, Any]] = []
		taxes_payload: list[dict[str, Any]] = []
		for line in spec.lines:
			resolved_item = (
				self._resolve_or_create_received_item(line, supplier, fallback_item_code)
				if should_create_erp_item_for_line(line)
				else fallback_item_code
			)
			row_payload: dict[str, Any] = {
				"item_code": resolved_item,
				"item_name": truncate_data_field(line.item_name, 140) or resolved_item,
				"description": line.description or line.item_name,
				"qty": float(line.qty),
				"rate": float(line.rate_net),
			}
			if line.expense_account_code:
				exp_acc = self._resolve_account_by_code(
					line.expense_account_code,
					allowed_root_types=("Expense", "Asset"),
				)
				if exp_acc:
					row_payload["expense_account"] = exp_acc
			items_payload.append(row_payload)

		for tx, acc in resolved_taxes:
			taxes_payload.append(
				{
					"charge_type": "Actual",
					"category": "Total",
					"add_deduct_tax": "Add",
					"account_head": acc,
					"tax_amount": round2(tx.tax_amount),
					"description": (
						f"Ulazni PDV {tx.vat_percent:g}% "
						f"(osnovica {tx.taxable_amount:.2f})"
					),
				}
			)
		return items_payload, taxes_payload, True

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

		remarks = spec.remarks
		items_payload, taxes_payload, use_enriched = self._build_enriched_items_and_taxes(
			spec, supplier, item_code
		)
		if spec.xml_enriched and spec.lines and not use_enriched:
			remarks = f"{remarks} | Fallback to summary line: Input VAT account not found"

		if not use_enriched:
			items_payload = [
				{
					"item_code": item_code,
					"qty": 1.0,
					"rate": spec.total_amount,
				}
			]

		pi_data: dict[str, Any] = {
			"doctype": "Purchase Invoice",
			"company": self.settings.company,
			"supplier": supplier,
			"posting_date": posting_date,
			"due_date": max(spec.due_date or posting_date, posting_date),
			"bill_no": bill_no,
			"bill_date": spec.bill_date or posting_date,
			"currency": pi_currency,
			"remarks": remarks,
			"minimax_received_invoice_id": str(spec.minimax_received_invoice_id),
			"minimax_payment_status": spec.payment_status,
			"minimax_paid_value": spec.paid_amount,
			"minimax_inbound_branch": spec.inbound_branch,
			"minimax_enrichment_source": spec.enrichment_source if use_enriched else "summary",
			"minimax_row_version": spec.row_version,
			"minimax_synced_at": now_datetime(),
			"items": items_payload,
		}
		if taxes_payload:
			pi_data["taxes"] = taxes_payload
		if use_enriched and spec.discount_amount > 0:
			pi_data["apply_discount_on"] = "Net Total"
			pi_data["discount_amount"] = float(spec.discount_amount)
		if spec.is_return:
			pi_data["is_return"] = 1
		if pi_currency != company_ccy.strip().upper() and spec.exchange_rate and spec.exchange_rate > 0:
			pi_data["conversion_rate"] = float(spec.exchange_rate)
		payable_account = self._resolve_payable_account(supplier, pi_currency, company_ccy)
		if payable_account:
			pi_data["credit_to"] = payable_account

		pi = frappe.get_doc(pi_data)
		pi.insert(ignore_permissions=True)
		self._attach_pdfs_to_purchase_invoice(pi.name, spec.attachments)
		frappe.db.commit()
		return pi.name

	def re_enrich_draft_purchase_invoice(
		self,
		existing: LocalPurchaseInvoiceState,
		spec: PurchaseInvoiceDraftSpec,
	) -> bool:
		"""Upgrade a summary Draft Purchase Invoice with PR journal accounts & input PDV."""
		import frappe
		from frappe.utils import now_datetime

		item_code = getattr(self.settings, "received_invoice_item", None)
		if not item_code:
			return False

		pi = frappe.get_doc("Purchase Invoice", existing.erp_name)
		if int(getattr(pi, "docstatus", 0) or 0) != 0:
			return False

		items_payload, taxes_payload, use_enriched = self._build_enriched_items_and_taxes(
			spec, pi.supplier, item_code
		)
		if not use_enriched or not items_payload:
			return False

		pi.set("items", items_payload)
		pi.set("taxes", taxes_payload)
		pi.minimax_inbound_branch = spec.inbound_branch
		pi.minimax_enrichment_source = "pr_journal"
		pi.minimax_payment_status = spec.payment_status
		pi.minimax_paid_value = spec.paid_amount
		pi.minimax_row_version = spec.row_version
		pi.minimax_synced_at = now_datetime()
		existing_remarks = getattr(pi, "remarks", "") or ""
		if "Enriched from Minimax PR journal" not in existing_remarks:
			pi.remarks = (
				f"{existing_remarks} | Enriched from Minimax PR journal"
				if existing_remarks
				else "Enriched from Minimax PR journal"
			)
		pi.save(ignore_permissions=True)
		frappe.db.commit()
		return True

	def update_existing_status(
		self,
		existing: LocalPurchaseInvoiceState,
		remote: ReceivedInvoice,
	) -> None:
		import frappe
		from frappe.utils import now_datetime

		remote_paid = round2(remote.paid_value)
		frappe.db.set_value(
			"Purchase Invoice",
			existing.erp_name,
			{
				"minimax_payment_status": remote.payment_status,
				"minimax_paid_value": remote_paid,
				"minimax_row_version": remote.row_version,
				"minimax_synced_at": now_datetime(),
			},
			update_modified=False,
		)
		delta, should_create_pe = evaluate_received_invoice_payment_delta(
			docstatus=existing.docstatus,
			local_paid_value=existing.paid_value,
			remote_paid_value=remote_paid,
			payment_source=(getattr(self.settings, "payment_source", "none") or "none"),
			sync_purchase_payments=bool(getattr(self.settings, "sync_purchase_payments", 0)),
		)
		if should_create_pe:
			self._create_ap_payment_entry_delta(existing.erp_name, delta)

	def _create_ap_payment_entry_delta(self, purchase_invoice_name: str, delta_amount: float) -> None:
		"""Create a Pay Payment Entry for a submitted Purchase Invoice when Minimax PaidValue increases."""
		import frappe
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from frappe.utils import nowdate

		pi = frappe.get_doc("Purchase Invoice", purchase_invoice_name)
		if int(getattr(pi, "docstatus", 0) or 0) != 1:
			return
		outstanding = float(getattr(pi, "outstanding_amount", 0.0) or 0.0)
		conv_rate = float(getattr(pi, "conversion_rate", 1.0) or 1.0)
		company_ccy = frappe.db.get_value("Company", pi.company, "default_currency")
		delta_in_invoice_ccy = delta_amount
		if conv_rate != 1.0 and company_ccy and getattr(pi, "currency", None) != company_ccy:
			delta_in_invoice_ccy = round2(delta_amount / conv_rate)
		alloc = min(delta_in_invoice_ccy, outstanding)
		if alloc <= 0.0:
			return

		pe = get_payment_entry(
			"Purchase Invoice",
			purchase_invoice_name,
			party_amount=alloc,
		)
		pe.posting_date = nowdate()
		pe.reference_no = (
			f"MINIMAX-AP-{getattr(pi, 'bill_no', None) or getattr(pi, 'minimax_received_invoice_id', '')}"
		)
		pe.reference_date = nowdate()
		if getattr(self.settings, "payment_mode_of_payment", None):
			pe.mode_of_payment = self.settings.payment_mode_of_payment
		pe.insert(ignore_permissions=True)
		pe.submit()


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
	include_xml = bool(int(getattr(settings, "enrich_received_from_xml", 1) or 0))
	include_pdfs = bool(int(getattr(settings, "attach_received_pdfs", 1) or 0))
	result = run_received_invoices_sync(
		transport=tr,
		store=FrappeInboundSyncStore(settings),
		is_background=is_background,
		company_currency=company_ccy,
		fetch_attachments=(include_xml or include_pdfs),
		include_xml=include_xml,
		include_pdfs=include_pdfs,
		fetch_journal_entries=include_xml,
	)
	frappe.db.commit()
	return result


def refresh_received_invoice_from_minimax(
	purchase_invoice_name: str,
	*,
	transport: Transport | None = None,
) -> dict[str, Any]:
	"""Refresh a single imported Purchase Invoice from Minimax (and re-enrich Drafts via PR journal)."""
	import frappe
	from frappe import _

	from .runtime import build_company_transport

	pi = frappe.get_doc("Purchase Invoice", purchase_invoice_name)
	raw_rcv_id = str(getattr(pi, "minimax_received_invoice_id", None) or "").strip()
	if not raw_rcv_id.isdigit():
		frappe.throw(
			_("Purchase Invoice {0} is not linked to a Minimax ReceivedInvoiceId.").format(
				purchase_invoice_name
			)
		)
	rcv_id = int(raw_rcv_id)

	settings, tr, _quota = build_company_transport(pi.company, transport=transport)
	remote = api.get_received_invoice(tr, rcv_id, is_background=False)
	company_ccy = frappe.db.get_value("Company", pi.company, "default_currency") or "RSD"
	existing = LocalPurchaseInvoiceState(
		erp_name=pi.name,
		minimax_received_invoice_id=rcv_id,
		row_version=getattr(pi, "minimax_row_version", None),
		docstatus=int(getattr(pi, "docstatus", 0) or 0),
		paid_value=float(getattr(pi, "minimax_paid_value", 0.0) or 0.0),
		enrichment_source=str(getattr(pi, "minimax_enrichment_source", None) or "summary"),
	)
	store = FrappeInboundSyncStore(settings)

	re_enriched = False
	new_branch = getattr(pi, "minimax_inbound_branch", None)
	include_xml = bool(int(getattr(settings, "enrich_received_from_xml", 1) or 0))
	if existing.docstatus == 0 and existing.enrichment_source == "summary" and include_xml:
		try:
			journals = api.list_journal_entries(tr, page=1, page_size=1000, is_background=False).rows
		except MinimaxApiError as exc:
			if exc.status not in (403, 404):
				raise
			journals = []
		if journals:
			re_spec = build_purchase_invoice_draft_spec(
				remote,
				include_xml=False,
				include_pdfs=False,
				journal_entries=journals,
				company_currency=company_ccy,
			)
			if re_spec.enrichment_source == "pr_journal" and store.re_enrich_draft_purchase_invoice(
				existing, re_spec
			):
				re_enriched = True
				new_branch = re_spec.inbound_branch

	if not re_enriched:
		store.update_existing_status(existing, remote)
		frappe.db.commit()

	return {
		"purchase_invoice": pi.name,
		"minimax_received_invoice_id": rcv_id,
		"minimax_payment_status": remote.payment_status,
		"minimax_paid_value": round2(remote.paid_value),
		"re_enriched": re_enriched,
		"minimax_enrichment_source": "pr_journal" if re_enriched else existing.enrichment_source,
		"minimax_inbound_branch": new_branch,
	}


def sync_company_received_invoices_manual(company: str) -> dict[str, int]:
	return sync_company_received_invoices(company, is_background=False)


try:
	import frappe as _frappe

	refresh_received_invoice_from_minimax = _frappe.whitelist()(refresh_received_invoice_from_minimax)
	sync_company_received_invoices_manual = _frappe.whitelist()(sync_company_received_invoices_manual)
except ImportError:
	# Allows pure Python unit test runner outside Frappe container to import this module cleanly.
	pass
