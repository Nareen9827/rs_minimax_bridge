"""Masterdata discovery, catalog caching, and Customer/Supplier/Item mapping resolution.

Quota discipline:
- verify_organisation_connection = 1 API request (+1 OAuth token if uncached)
- sync_organisation_reference_data = 6 API requests
- Customer / Item resolution = 0 API requests when already mapped; at most 1 list + 1 POST per unmapped batch
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict
from typing import Any, Protocol

from ..domain.inbound_mapper import (
	classify_minimax_item_group,
	discover_organisation_defaults,
	match_vat_rate,
	truncate_data_field,
)
from ..domain.invoice_mapper import (
	CustomerBuildInput,
	ItemBuildInput,
	OrgDefaults,
	build_customer_payload,
	build_item_payload,
)
from ..minimax import api
from ..minimax.schemas import Customer, Item, VatRate
from ..minimax.transport import Transport


class MappingStore(Protocol):
	"""Repository interface so masterdata resolution is unit-testable without Frappe DB."""

	def get_minimax_id(self, erp_doctype: str, erp_name: str, minimax_entity: str) -> int | None: ...

	def get_erp_name(self, erp_doctype: str, minimax_entity: str, minimax_id: int) -> str | None: ...

	def save_mapping(
		self,
		*,
		erp_doctype: str,
		erp_name: str,
		minimax_entity: str,
		minimax_id: int,
		minimax_code: str | None = None,
		minimax_name: str | None = None,
	) -> None: ...


class FrappeMappingStore:
	def __init__(self, company: str):
		self.company = company

	def get_minimax_id(self, erp_doctype: str, erp_name: str, minimax_entity: str) -> int | None:
		import frappe

		val = frappe.db.get_value(
			"Minimax Mapping",
			{
				"company": self.company,
				"erp_doctype": erp_doctype,
				"erp_name": erp_name,
				"minimax_entity": minimax_entity,
			},
			"minimax_id",
		)
		return int(val) if val else None

	def get_erp_name(self, erp_doctype: str, minimax_entity: str, minimax_id: int) -> str | None:
		import frappe

		val = frappe.db.get_value(
			"Minimax Mapping",
			{
				"company": self.company,
				"erp_doctype": erp_doctype,
				"minimax_entity": minimax_entity,
				"minimax_id": int(minimax_id),
			},
			"erp_name",
		)
		return str(val) if val else None

	def save_mapping(
		self,
		*,
		erp_doctype: str,
		erp_name: str,
		minimax_entity: str,
		minimax_id: int,
		minimax_code: str | None = None,
		minimax_name: str | None = None,
	) -> None:
		import frappe
		from frappe.utils import now_datetime

		safe_code = truncate_data_field(minimax_code, 140) if minimax_code is not None else None
		safe_name = truncate_data_field(minimax_name, 140) if minimax_name is not None else None

		existing = frappe.db.get_value(
			"Minimax Mapping",
			{"company": self.company, "erp_doctype": erp_doctype, "erp_name": erp_name},
			"name",
		)
		if existing:
			frappe.db.set_value(
				"Minimax Mapping",
				existing,
				{
					"minimax_entity": minimax_entity,
					"minimax_id": int(minimax_id),
					"minimax_code": safe_code,
					"minimax_name": safe_name,
					"last_synced_at": now_datetime(),
				},
			)
			return

		doc = frappe.get_doc(
			{
				"doctype": "Minimax Mapping",
				"company": self.company,
				"erp_doctype": erp_doctype,
				"erp_name": erp_name,
				"minimax_entity": minimax_entity,
				"minimax_id": int(minimax_id),
				"minimax_code": safe_code,
				"minimax_name": safe_name,
				"last_synced_at": now_datetime(),
			}
		)
		doc.insert(ignore_permissions=True)


class MasterdataResolver:
	"""Batch-aware resolver that avoids N+1 list queries when resolving customers/items."""

	def __init__(
		self,
		*,
		transport: Transport,
		store: MappingStore,
		defaults: OrgDefaults,
		auto_create_customers: bool = True,
		auto_create_items: bool = True,
	):
		self.transport = transport
		self.store = store
		self.defaults = defaults
		self.auto_create_customers = auto_create_customers
		self.auto_create_items = auto_create_items
		self._customers_cache: list[Customer] | None = None
		self._items_cache: list[Item] | None = None

	def _load_customers_once(self) -> list[Customer]:
		if self._customers_cache is None:
			self._customers_cache = api.list_customers(self.transport, page_size=1000).rows
		return self._customers_cache

	def _load_items_once(self) -> list[Item]:
		if self._items_cache is None:
			self._items_cache = api.list_items(self.transport, page_size=1000).rows
		return self._items_cache

	def resolve_customer_id(self, erp_customer_name: str, build_input: CustomerBuildInput) -> int:
		mapped = self.store.get_minimax_id("Customer", erp_customer_name, "Customer")
		if mapped is not None:
			return mapped

		# Try deduplicating against existing Minimax customers by TaxNumber (PIB) first, then exact Name.
		remote_customers = self._load_customers_once()
		pib = (build_input.tax_number or "").strip()
		matched: Customer | None = None
		if pib:
			pib_matches = [c for c in remote_customers if (c.tax_number or "").strip() == pib and c.usage != "N"]
			if len(pib_matches) == 1:
				matched = pib_matches[0]
		if matched is None:
			target_name = build_input.name.strip().lower()
			name_matches = [
				c for c in remote_customers if c.name.strip().lower() == target_name and c.usage != "N"
			]
			if len(name_matches) == 1:
				matched = name_matches[0]

		if matched is not None:
			self.store.save_mapping(
				erp_doctype="Customer",
				erp_name=erp_customer_name,
				minimax_entity="Customer",
				minimax_id=matched.customer_id,
				minimax_code=matched.code,
				minimax_name=matched.name,
			)
			return matched.customer_id

		if not self.auto_create_customers:
			raise ValueError(
				f"Customer '{erp_customer_name}' is not mapped to Minimax and auto_create_customers is disabled."
			)

		payload = build_customer_payload(build_input, self.defaults)
		created_id = api.create_customer(self.transport, payload)
		self.store.save_mapping(
			erp_doctype="Customer",
			erp_name=erp_customer_name,
			minimax_entity="Customer",
			minimax_id=created_id,
			minimax_name=build_input.name,
		)
		return created_id

	def resolve_item_id(self, erp_item_code: str, build_input: ItemBuildInput) -> int:
		mapped = self.store.get_minimax_id("Item", erp_item_code, "Item")
		if mapped is not None:
			return mapped

		remote_items = self._load_items_once()
		target_code = build_input.code.strip().lower()
		code_matches = [
			it for it in remote_items if (it.code or "").strip().lower() == target_code and it.usage != "N"
		]
		if len(code_matches) == 1:
			matched = code_matches[0]
			self.store.save_mapping(
				erp_doctype="Item",
				erp_name=erp_item_code,
				minimax_entity="Item",
				minimax_id=matched.item_id,
				minimax_code=matched.code,
				minimax_name=matched.name,
			)
			return matched.item_id

		if not self.auto_create_items:
			raise ValueError(
				f"Item '{erp_item_code}' is not mapped to Minimax and auto_create_items is disabled."
			)

		payload = build_item_payload(build_input, self.defaults)
		created_id = api.create_item(self.transport, payload)
		self.store.save_mapping(
			erp_doctype="Item",
			erp_name=erp_item_code,
			minimax_entity="Item",
			minimax_id=created_id,
			minimax_code=build_input.code,
			minimax_name=build_input.name,
		)
		return created_id


def parse_cached_vat_rates(reference_catalog_json: str | None) -> list[VatRate]:
	if not reference_catalog_json:
		return []
	try:
		data = json.loads(reference_catalog_json)
	except ValueError:
		return []
	rows = data.get("vat_rates") or []
	return [
		VatRate(vat_rate_id=int(r["vat_rate_id"]), code=str(r["code"]), percent=float(r["percent"]))
		for r in rows
		if "vat_rate_id" in r
	]


def resolve_vat_rate_for_percent(
	*,
	vat_rates: list[VatRate],
	tax_percent: float,
	preferred_zero_code: str = "O",
) -> VatRate:
	matched = match_vat_rate(vat_rates, tax_percent=tax_percent, preferred_zero_code=preferred_zero_code)
	if matched is None:
		raise ValueError(
			f"No Minimax VatRate found for {tax_percent}% in cached catalog. "
			"Run 'Fetch Catalogs & Defaults' in Minimax Settings."
		)
	return matched


def verify_organisation_connection(company: str, *, transport: Transport | None = None) -> dict[str, Any]:
	import frappe
	from frappe import _

	from .runtime import build_company_transport

	settings, tr, quota = build_company_transport(company, require_enabled=False, transport=transport)
	orgs_page = api.list_current_user_orgs(tr)
	target_id = int(settings.organisation_id)
	matched = next((o for o in orgs_page.rows if o.organisation.id == target_id), None)
	if matched is None:
		available = [f"{o.organisation.id} ({o.organisation.name})" for o in orgs_page.rows]
		frappe.throw(
			_("Organisation ID {0} was not found for this user. Accessible organisations: {1}").format(
				target_id, ", ".join(available) or "none"
			)
		)
	if not matched.api_access:
		frappe.throw(_("Organisation {0} does not have APIAccess='D' enabled.").format(target_id))

	if matched.organisation.name and settings.organisation_name != matched.organisation.name:
		settings.db_set("organisation_name", matched.organisation.name, update_modified=False)

	usage = quota.get_usage()
	return {
		"organisation_id": target_id,
		"organisation_name": matched.organisation.name,
		"quota_last_24h": usage.last_24h,
		"quota_this_month": usage.this_month,
		"daily_quota": usage.daily_quota,
		"monthly_quota": usage.monthly_quota,
	}


def sync_organisation_reference_data(company: str, *, transport: Transport | None = None) -> dict[str, Any]:
	import frappe

	from .runtime import build_company_transport

	settings, tr, _quota = build_company_transport(company, require_enabled=False, transport=transport)
	company_currency = frappe.db.get_value("Company", company, "default_currency") or "RSD"

	currencies = api.list_currencies(tr).rows
	vat_rates = api.list_vat_rates(tr).rows
	payment_methods = api.list_payment_methods(tr).rows
	report_templates = api.list_report_templates(tr).rows
	warehouses = api.list_warehouses(tr).rows
	numberings = api.list_document_numbering(tr).rows

	discovered = discover_organisation_defaults(
		company_currency_code=company_currency,
		currencies=currencies,
		report_templates=report_templates,
		payment_methods=payment_methods,
		warehouses=warehouses,
		numberings=numberings,
	)

	catalog_snapshot = {
		"currencies": [asdict(c) for c in currencies],
		"vat_rates": [asdict(v) for v in vat_rates],
		"payment_methods": [asdict(pm) for pm in payment_methods],
		"report_templates": [asdict(rt) for rt in report_templates],
		"warehouses": [asdict(w) for w in warehouses],
		"document_numberings": [asdict(n) for n in numberings],
	}

	updates: dict[str, Any] = {
		"reference_catalog_json": json.dumps(catalog_snapshot, ensure_ascii=False, indent=2),
	}
	field_map = {
		"currency_id": discovered.currency_id,
		"issued_invoice_template_id": discovered.issued_invoice_template_id,
		"proforma_template_id": discovered.proforma_template_id,
		"delivery_note_template_id": discovered.delivery_note_template_id,
		"default_payment_method_id": discovered.default_payment_method_id,
		"default_warehouse_id": discovered.default_warehouse_id,
		"default_numbering_id": discovered.default_numbering_id,
		"proforma_numbering_id": discovered.proforma_numbering_id,
	}
	for fieldname, suggested in field_map.items():
		if suggested is not None and not int(getattr(settings, fieldname, 0) or 0):
			updates[fieldname] = suggested

	settings.db_set(updates)
	return {
		"currencies_count": len(currencies),
		"vat_rates_count": len(vat_rates),
		"payment_methods_count": len(payment_methods),
		"templates_count": len(report_templates),
		"warehouses_count": len(warehouses),
		"numberings_count": len(numberings),
	}


def _resolve_minimax_uom(raw_uom: str | None) -> str:
	import frappe

	text = (raw_uom or "").strip()
	low = text.lower()
	uom_map = {
		"kom": "Nos",
		"pcs": "Nos",
		"ea": "Nos",
		"kg": "Kg",
		"g": "Gram",
		"m": "Meter",
		"l": "Litre",
		"h": "Hour",
		"sat": "Hour",
		"dan": "Day",
		"set": "Set",
	}
	mapped = uom_map.get(low)
	if mapped and frappe.db.exists("UOM", mapped):
		return mapped
	if text and frappe.db.exists("UOM", text):
		return text
	return "Nos"


def sync_items_from_minimax(company: str, *, transport: Transport | None = None) -> dict[str, int]:
	"""Import/update active Minimax Items into ERPNext with accurate Item Groups and mappings."""
	import frappe

	from .runtime import build_company_transport

	settings, tr, _quota = build_company_transport(company, require_enabled=False, transport=transport)
	store = FrappeMappingStore(company)
	available_groups = frappe.get_all("Item Group", filters={"is_group": 0}, pluck="name") or []
	default_group = getattr(settings, "received_invoice_item_group", None) or (
		available_groups[0] if available_groups else "Products"
	)

	existing_items = frappe.get_all("Item", fields=["name", "item_name", "item_group"])
	by_name_lower = {
		(r.get("item_name") or "").strip().lower(): str(r["name"])
		for r in existing_items
		if r.get("item_name")
	}
	group_by_name = {str(r["name"]): r.get("item_group") for r in existing_items}

	created = 0
	updated = 0
	skipped = 0
	max_pages = 10

	for page_num in range(1, max_pages + 1):
		page = api.list_items(tr, page=page_num, page_size=1000)
		if not page.rows:
			break
		for mm_item in page.rows:
			if (mm_item.usage or "").strip().upper() == "N":
				skipped += 1
				continue

			cleaned_name = re.sub(r"\s+", " ", mm_item.name or "").strip()
			safe_name = truncate_data_field(cleaned_name, 140)
			if not safe_name:
				skipped += 1
				continue

			target_group = classify_minimax_item_group(mm_item.item_type, available_groups, default_group)

			erp_name = store.get_erp_name("Item", "Item", mm_item.item_id)
			if erp_name and not frappe.db.exists("Item", erp_name):
				erp_name = None
			if not erp_name:
				erp_name = frappe.db.get_value("Item", {"item_name": safe_name}, "name")
			if not erp_name:
				erp_name = by_name_lower.get(safe_name.lower())
			if not erp_name and frappe.db.exists("Item", safe_name):
				erp_name = safe_name

			if erp_name:
				erp_name_str = str(erp_name)
				current_group = group_by_name.get(erp_name_str) or frappe.db.get_value(
					"Item", erp_name_str, "item_group"
				)
				if target_group and current_group != target_group:
					frappe.db.set_value("Item", erp_name_str, "item_group", target_group)
					group_by_name[erp_name_str] = target_group
					updated += 1
				else:
					skipped += 1
				store.save_mapping(
					erp_doctype="Item",
					erp_name=erp_name_str,
					minimax_entity="Item",
					minimax_id=mm_item.item_id,
					minimax_code=mm_item.code,
					minimax_name=safe_name,
				)
				continue

			candidate_code = safe_name
			if frappe.db.exists("Item", candidate_code):
				short_hash = hashlib.sha1(f"{mm_item.item_id}:{safe_name}".encode()).hexdigest()[:6]
				candidate_code = f"{candidate_code[:133].rstrip()}-{short_hash}"

			uom = _resolve_minimax_uom(mm_item.unit_of_measurement)
			item_doc = frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": candidate_code,
					"item_name": safe_name,
					"item_group": target_group,
					"stock_uom": uom,
					"is_stock_item": 0,
					"is_purchase_item": 1,
					"is_sales_item": 1,
					"description": cleaned_name,
				}
			)
			item_doc.insert(ignore_permissions=True)
			new_name = str(item_doc.name)
			by_name_lower[safe_name.lower()] = new_name
			group_by_name[new_name] = target_group
			store.save_mapping(
				erp_doctype="Item",
				erp_name=new_name,
				minimax_entity="Item",
				minimax_id=mm_item.item_id,
				minimax_code=mm_item.code,
				minimax_name=safe_name,
			)
			created += 1

		if page_num * 1000 >= page.total_rows:
			break

	frappe.db.commit()
	return {"created": created, "updated": updated, "skipped": skipped}
