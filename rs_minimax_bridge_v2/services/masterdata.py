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
from ..minimax.schemas import Currency, Customer, Item, VatRate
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


def parse_cached_currencies(reference_catalog_json: str | None) -> list[Currency]:
	if not reference_catalog_json:
		return []
	try:
		data = json.loads(reference_catalog_json)
	except ValueError:
		return []
	rows = data.get("currencies") or []
	return [
		Currency(
			currency_id=int(r["currency_id"]),
			code=str(r.get("code") or "").strip(),
			name=str(r.get("name") or "").strip(),
		)
		for r in rows
		if "currency_id" in r
	]


def resolve_currency_id(
	*,
	currency_code: str | None,
	company_currency: str | None,
	default_currency_id: int,
	store: MappingStore | None = None,
	reference_catalog_json: str | None = None,
) -> int:
	"""Resolve ERPNext currency code to Minimax CurrencyId without silent fallback to RSD."""
	target = (currency_code or "").strip().upper()
	comp = (company_currency or "").strip().upper()
	if not target or (comp and target == comp):
		return int(default_currency_id)

	if store is not None:
		mapped = store.get_minimax_id("Currency", target, "Currency")
		if mapped is not None:
			return int(mapped)

	for ccy in parse_cached_currencies(reference_catalog_json):
		if ccy.code.strip().upper() == target:
			return int(ccy.currency_id)

	raise ValueError(
		f"Currency '{target}' is not mapped to a Minimax CurrencyId and not found in cached catalogs. "
		"Run 'Fetch Catalogs & Defaults' in Minimax Settings or add a Currency entry in Minimax Mapping."
	)


def sync_currency_mappings(
	*,
	currencies: list[Currency],
	erp_currency_codes: set[str],
	store: MappingStore,
) -> int:
	"""Auto-map matching ERPNext Currency codes against Minimax Currency catalog (0 API calls)."""
	erp_codes_upper = {c.strip().upper() for c in erp_currency_codes if c and c.strip()}
	count = 0
	for ccy in currencies:
		code = (ccy.code or "").strip().upper()
		if code and code in erp_codes_upper:
			store.save_mapping(
				erp_doctype="Currency",
				erp_name=code,
				minimax_entity="Currency",
				minimax_id=ccy.currency_id,
				minimax_code=code,
				minimax_name=ccy.name,
			)
			count += 1
	return count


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
		"advance_template_id": discovered.advance_template_id,
		"delivery_note_template_id": discovered.delivery_note_template_id,
		"default_payment_method_id": discovered.default_payment_method_id,
		"default_warehouse_id": discovered.default_warehouse_id,
		"default_numbering_id": discovered.default_numbering_id,
		"proforma_numbering_id": discovered.proforma_numbering_id,
		"advance_numbering_id": discovered.advance_numbering_id,
	}
	for fieldname, suggested in field_map.items():
		if suggested is not None and not int(getattr(settings, fieldname, 0) or 0):
			updates[fieldname] = suggested

	settings.db_set(updates)

	erp_currencies = set(frappe.get_all("Currency", pluck="name") or [])
	currencies_mapped = sync_currency_mappings(
		currencies=currencies,
		erp_currency_codes=erp_currencies,
		store=FrappeMappingStore(company),
	)
	frappe.db.commit()

	return {
		"currencies_count": len(currencies),
		"currencies_mapped": currencies_mapped,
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

	existing_items = frappe.get_all(
		"Item",
		fields=["name", "item_name", "item_group", "minimax_item_type"],
	)
	by_name_lower = {
		(r.get("item_name") or "").strip().lower(): str(r["name"])
		for r in existing_items
		if r.get("item_name")
	}
	group_by_name = {str(r["name"]): r.get("item_group") for r in existing_items}
	type_by_name = {str(r["name"]): r.get("minimax_item_type") for r in existing_items}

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

			raw_type = (mm_item.item_type or "").strip().upper()
			valid_mm_type = raw_type if raw_type in ("B", "M", "P", "S", "A") else None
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
				current_type = type_by_name.get(erp_name_str)
				updates_item: dict[str, Any] = {}
				if target_group and current_group != target_group:
					updates_item["item_group"] = target_group
				if valid_mm_type and current_type != valid_mm_type:
					updates_item["minimax_item_type"] = valid_mm_type

				if updates_item:
					frappe.db.set_value("Item", erp_name_str, updates_item)
					if "item_group" in updates_item:
						group_by_name[erp_name_str] = updates_item["item_group"]
					if "minimax_item_type" in updates_item:
						type_by_name[erp_name_str] = updates_item["minimax_item_type"]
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
			item_payload: dict[str, Any] = {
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
			if valid_mm_type:
				item_payload["minimax_item_type"] = valid_mm_type

			item_doc = frappe.get_doc(item_payload)
			item_doc.insert(ignore_permissions=True)
			new_name = str(item_doc.name)
			by_name_lower[safe_name.lower()] = new_name
			group_by_name[new_name] = target_group
			type_by_name[new_name] = valid_mm_type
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


class CustomerSyncStore(Protocol):
	"""Persistence boundary for Minimax customer catalog sync + Party Link creation."""

	def find_existing_customer(
		self,
		*,
		minimax_id: int,
		tax_number: str | None,
		safe_name: str,
	) -> tuple[str | None, int | None]: ...

	def create_customer(self, mm_customer: Customer, *, safe_name: str) -> str: ...

	def enrich_customer(self, erp_name: str, mm_customer: Customer, *, safe_name: str) -> bool: ...

	def save_customer_mapping(self, erp_name: str, mm_customer: Customer, *, safe_name: str) -> None: ...

	def enrich_matching_supplier(
		self,
		mm_customer: Customer,
		*,
		safe_name: str,
	) -> tuple[str | None, bool]: ...

	def ensure_party_link(self, customer_name: str, supplier_name: str) -> bool: ...


def run_customer_catalog_sync(
	*,
	transport: Transport,
	store: CustomerSyncStore,
	page_size: int = 1000,
	max_pages: int = 10,
	is_background: bool = False,
) -> dict[str, int]:
	"""Import/enrich ERPNext Customers, Suppliers, and Party Links from Minimax GET /customers."""
	created = 0
	updated = 0
	skipped = 0
	suppliers_enriched = 0
	party_links_created = 0

	for page_num in range(1, max_pages + 1):
		page = api.list_customers(
			transport,
			page=page_num,
			page_size=page_size,
			is_background=is_background,
		)
		if not page.rows:
			break

		for mm_cust in page.rows:
			if (mm_cust.usage or "").strip().upper() == "N":
				skipped += 1
				continue

			cleaned_name = re.sub(r"\s+", " ", mm_cust.name or "").strip()
			safe_name = truncate_data_field(cleaned_name, 140)
			if not safe_name:
				skipped += 1
				continue

			tax_num = truncate_data_field(mm_cust.tax_number, 140) or None
			erp_name, mapped_mm_id = store.find_existing_customer(
				minimax_id=mm_cust.customer_id,
				tax_number=tax_num,
				safe_name=safe_name,
			)
			if erp_name and mapped_mm_id is not None and mapped_mm_id != mm_cust.customer_id:
				skipped += 1
				continue

			if erp_name:
				did_update = store.enrich_customer(erp_name, mm_cust, safe_name=safe_name)
				store.save_customer_mapping(erp_name, mm_cust, safe_name=safe_name)
				if did_update:
					updated += 1
				else:
					skipped += 1
			else:
				erp_name = store.create_customer(mm_cust, safe_name=safe_name)
				store.save_customer_mapping(erp_name, mm_cust, safe_name=safe_name)
				created += 1

			supplier_name, sup_enriched = store.enrich_matching_supplier(mm_cust, safe_name=safe_name)
			if sup_enriched:
				suppliers_enriched += 1
			if supplier_name and store.ensure_party_link(erp_name, supplier_name):
				party_links_created += 1

		if page_num * page_size >= page.total_rows:
			break

	return {
		"created": created,
		"updated": updated,
		"skipped": skipped,
		"suppliers_enriched": suppliers_enriched,
		"party_links_created": party_links_created,
	}


class FrappeCustomerSyncStore:
	"""Frappe DB adapter for run_customer_catalog_sync."""

	def __init__(self, company: str):
		import frappe

		self.company = company
		self.mapping_store = FrappeMappingStore(company)
		self.common_party_enabled = bool(
			frappe.db.get_single_value("Accounts Settings", "enable_common_party_accounting")
		)

		self._default_customer_group = (
			frappe.db.get_single_value("Selling Settings", "customer_group")
			or frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
			or "Commercial"
		)
		self._default_territory = (
			frappe.db.get_single_value("Selling Settings", "territory")
			or frappe.db.get_value("Territory", {"is_group": 0}, "name")
			or "All Territories"
		)
		self._default_supplier_group = (
			frappe.db.get_single_value("Buying Settings", "supplier_group")
			or frappe.db.get_value("Supplier Group", {"is_group": 0}, "name")
			or "All Supplier Groups"
		)

		country_rows = frappe.get_all("Country", fields=["name", "code"]) or []
		self._country_by_code = {
			str(r["code"]).strip().upper(): str(r["name"]) for r in country_rows if r.get("code")
		}
		self._default_country = (
			frappe.db.get_value("Company", company, "country")
			or self._country_by_code.get("RS")
			or "Serbia"
		)

		self._cust_by_name: dict[str, dict[str, Any]] = {}
		self._cust_by_lower: dict[str, str] = {}
		self._cust_by_pib: dict[str, list[str]] = {}
		cust_rows = frappe.get_all(
			"Customer",
			fields=[
				"name",
				"customer_name",
				"tax_id",
				"customer_primary_address",
				"minimax_registration_number",
				"minimax_budget_user_number",
				"minimax_einvoice_issuing",
				"minimax_subject_to_vat",
			],
		)
		for row in cust_rows:
			cname = str(row["name"])
			self._cust_by_name[cname] = row
			disp = (row.get("customer_name") or "").strip().lower()
			if disp and disp not in self._cust_by_lower:
				self._cust_by_lower[disp] = cname
			pib = (row.get("tax_id") or "").strip()
			if pib:
				self._cust_by_pib.setdefault(pib, []).append(cname)

		self._sup_by_name: dict[str, dict[str, Any]] = {}
		self._sup_by_lower: dict[str, str] = {}
		self._sup_by_pib: dict[str, list[str]] = {}
		sup_rows = frappe.get_all("Supplier", fields=["name", "supplier_name", "tax_id"])
		for row in sup_rows:
			sname = str(row["name"])
			self._sup_by_name[sname] = row
			disp = (row.get("supplier_name") or "").strip().lower()
			if disp and disp not in self._sup_by_lower:
				self._sup_by_lower[disp] = sname
			pib = (row.get("tax_id") or "").strip()
			if pib:
				self._sup_by_pib.setdefault(pib, []).append(sname)

		self._cust_id_to_erp: dict[int, str] = {}
		self._cust_erp_to_id: dict[str, int] = {}
		self._sup_id_to_erp: dict[int, str] = {}
		self._sup_erp_to_id: dict[str, int] = {}
		map_rows = frappe.get_all(
			"Minimax Mapping",
			filters={
				"company": company,
				"minimax_entity": "Customer",
				"erp_doctype": ("in", ["Customer", "Supplier"]),
			},
			fields=["erp_doctype", "erp_name", "minimax_id"],
		)
		for mr in map_rows:
			try:
				mid = int(mr["minimax_id"])
			except (TypeError, ValueError):
				continue
			ename = str(mr["erp_name"])
			if mr["erp_doctype"] == "Customer":
				self._cust_id_to_erp[mid] = ename
				self._cust_erp_to_id[ename] = mid
			elif mr["erp_doctype"] == "Supplier":
				self._sup_id_to_erp[mid] = ename
				self._sup_erp_to_id[ename] = mid

		self._linked_parties: set[tuple[str, str]] = set()
		if self.common_party_enabled:
			pl_rows = frappe.get_all(
				"Party Link",
				fields=["primary_role", "primary_party", "secondary_role", "secondary_party"],
			)
			for pl in pl_rows:
				if pl.get("primary_role") and pl.get("primary_party"):
					self._linked_parties.add((str(pl["primary_role"]), str(pl["primary_party"])))
				if pl.get("secondary_role") and pl.get("secondary_party"):
					self._linked_parties.add((str(pl["secondary_role"]), str(pl["secondary_party"])))

	@staticmethod
	def _extract_customer_fields(mm_customer: Customer) -> dict[str, str]:
		fields: dict[str, str] = {}
		tax_id = truncate_data_field(mm_customer.tax_number, 140)
		if tax_id:
			fields["tax_id"] = tax_id
		reg_no = truncate_data_field(mm_customer.registration_number, 140)
		if reg_no:
			fields["minimax_registration_number"] = reg_no
		jbkjs = truncate_data_field(mm_customer.budget_user_number, 140)
		if jbkjs:
			fields["minimax_budget_user_number"] = jbkjs
		einvoice = (mm_customer.einvoice_issuing or "").strip()
		if einvoice in ("Ponudnik", "SeNePripravlja"):
			fields["minimax_einvoice_issuing"] = einvoice
		subject_vat = (mm_customer.subject_to_vat or "").strip().upper()
		if subject_vat in ("D", "N", "M"):
			fields["minimax_subject_to_vat"] = subject_vat
		return fields

	def _ensure_primary_address(
		self,
		erp_name: str,
		mm_customer: Customer,
		*,
		safe_name: str,
	) -> bool:
		import frappe

		cust_row = self._cust_by_name.get(erp_name) or {}
		if cust_row.get("customer_primary_address"):
			return False

		existing_links = frappe.get_all(
			"Dynamic Link",
			filters={"link_doctype": "Customer", "link_name": erp_name, "parenttype": "Address"},
			pluck="parent",
			limit=1,
		)
		if existing_links:
			addr_name = str(existing_links[0])
			frappe.db.set_value(
				"Customer",
				erp_name,
				"customer_primary_address",
				addr_name,
				update_modified=False,
			)
			cust_row["customer_primary_address"] = addr_name
			return True

		addr_line = truncate_data_field(mm_customer.address, 140)
		city = truncate_data_field(mm_customer.city, 140)
		if not addr_line and not city:
			return False

		pincode = truncate_data_field(mm_customer.postal_code, 140)
		country_code = (mm_customer.country.name or "").strip().upper() if mm_customer.country else ""
		country_name = self._country_by_code.get(country_code) or self._default_country
		addr_doc = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": safe_name,
				"address_type": "Billing",
				"address_line1": addr_line or city,
				"city": city or "-",
				"pincode": pincode or None,
				"country": country_name,
				"is_primary_address": 1,
				"links": [{"link_doctype": "Customer", "link_name": erp_name}],
			}
		)
		addr_doc.insert(ignore_permissions=True)
		frappe.db.set_value(
			"Customer",
			erp_name,
			"customer_primary_address",
			addr_doc.name,
			update_modified=False,
		)
		cust_row["customer_primary_address"] = addr_doc.name
		return True

	def find_existing_customer(
		self,
		*,
		minimax_id: int,
		tax_number: str | None,
		safe_name: str,
	) -> tuple[str | None, int | None]:
		mapped = self._cust_id_to_erp.get(minimax_id)
		if mapped and mapped in self._cust_by_name:
			return mapped, minimax_id

		if tax_number:
			pib_hits = self._cust_by_pib.get(tax_number, [])
			if len(pib_hits) == 1:
				cname = pib_hits[0]
				return cname, self._cust_erp_to_id.get(cname)

		cname = self._cust_by_lower.get(safe_name.lower())
		if not cname and safe_name in self._cust_by_name:
			cname = safe_name
		if cname:
			return cname, self._cust_erp_to_id.get(cname)
		return None, None

	def create_customer(self, mm_customer: Customer, *, safe_name: str) -> str:
		import frappe

		payload: dict[str, Any] = {
			"doctype": "Customer",
			"customer_name": safe_name,
			"customer_group": self._default_customer_group,
			"territory": self._default_territory,
			"customer_type": "Company",
		}
		extracted = self._extract_customer_fields(mm_customer)
		payload.update(extracted)
		cust_doc = frappe.get_doc(payload)
		cust_doc.insert(ignore_permissions=True)
		erp_name = str(cust_doc.name)

		row_data: dict[str, Any] = {
			"name": erp_name,
			"customer_name": safe_name,
			"customer_primary_address": None,
			**extracted,
		}
		self._cust_by_name[erp_name] = row_data
		self._cust_by_lower.setdefault(safe_name.lower(), erp_name)
		if extracted.get("tax_id"):
			self._cust_by_pib.setdefault(extracted["tax_id"], []).append(erp_name)

		self._ensure_primary_address(erp_name, mm_customer, safe_name=safe_name)
		return erp_name

	def enrich_customer(self, erp_name: str, mm_customer: Customer, *, safe_name: str) -> bool:
		import frappe

		row = self._cust_by_name.get(erp_name) or {}
		extracted = self._extract_customer_fields(mm_customer)
		updates: dict[str, Any] = {}
		for fieldname, new_val in extracted.items():
			current_val = row.get(fieldname)
			if new_val and (current_val or "") != new_val:
				updates[fieldname] = new_val

		if updates:
			frappe.db.set_value("Customer", erp_name, updates, update_modified=False)
			row.update(updates)
			if "tax_id" in updates:
				self._cust_by_pib.setdefault(updates["tax_id"], []).append(erp_name)

		addr_added = self._ensure_primary_address(erp_name, mm_customer, safe_name=safe_name)
		return bool(updates or addr_added)

	def save_customer_mapping(self, erp_name: str, mm_customer: Customer, *, safe_name: str) -> None:
		self.mapping_store.save_mapping(
			erp_doctype="Customer",
			erp_name=erp_name,
			minimax_entity="Customer",
			minimax_id=mm_customer.customer_id,
			minimax_code=mm_customer.code,
			minimax_name=safe_name,
		)
		self._cust_id_to_erp[mm_customer.customer_id] = erp_name
		self._cust_erp_to_id[erp_name] = mm_customer.customer_id

	def enrich_matching_supplier(
		self,
		mm_customer: Customer,
		*,
		safe_name: str,
	) -> tuple[str | None, bool]:
		import frappe

		sup_name = self._sup_id_to_erp.get(mm_customer.customer_id)
		if sup_name and sup_name not in self._sup_by_name:
			sup_name = None

		tax_id = truncate_data_field(mm_customer.tax_number, 140) or None
		if not sup_name and tax_id:
			pib_hits = self._sup_by_pib.get(tax_id, [])
			if len(pib_hits) == 1:
				sup_name = pib_hits[0]
		if not sup_name:
			sup_name = self._sup_by_lower.get(safe_name.lower())
			if not sup_name and safe_name in self._sup_by_name:
				sup_name = safe_name

		if not sup_name:
			return None, False

		existing_mm_id = self._sup_erp_to_id.get(sup_name)
		if existing_mm_id is not None and existing_mm_id != mm_customer.customer_id:
			return None, False

		enriched = False
		sup_row = self._sup_by_name.get(sup_name) or {}
		if tax_id and (sup_row.get("tax_id") or "") != tax_id:
			frappe.db.set_value("Supplier", sup_name, "tax_id", tax_id, update_modified=False)
			sup_row["tax_id"] = tax_id
			self._sup_by_pib.setdefault(tax_id, []).append(sup_name)
			enriched = True

		self.mapping_store.save_mapping(
			erp_doctype="Supplier",
			erp_name=sup_name,
			minimax_entity="Customer",
			minimax_id=mm_customer.customer_id,
			minimax_code=mm_customer.code,
			minimax_name=safe_name,
		)
		self._sup_id_to_erp[mm_customer.customer_id] = sup_name
		self._sup_erp_to_id[sup_name] = mm_customer.customer_id
		return sup_name, enriched

	def ensure_party_link(self, customer_name: str, supplier_name: str) -> bool:
		import frappe

		if not self.common_party_enabled:
			return False
		if (
			("Customer", customer_name) in self._linked_parties
			or ("Supplier", supplier_name) in self._linked_parties
		):
			return False

		try:
			pl_doc = frappe.get_doc(
				{
					"doctype": "Party Link",
					"primary_role": "Customer",
					"primary_party": customer_name,
					"secondary_role": "Supplier",
					"secondary_party": supplier_name,
				}
			)
			pl_doc.insert(ignore_permissions=True)
		except Exception:
			return False

		self._linked_parties.add(("Customer", customer_name))
		self._linked_parties.add(("Supplier", supplier_name))
		return True


def sync_customers_from_minimax(company: str, *, transport: Transport | None = None) -> dict[str, int]:
	"""Sync Customers, matching Suppliers, and Party Links from Minimax (1 API call <= 1000 rows)."""
	import frappe

	from .runtime import build_company_transport

	_settings, tr, _quota = build_company_transport(company, require_enabled=False, transport=transport)
	store = FrappeCustomerSyncStore(company)
	result = run_customer_catalog_sync(transport=tr, store=store, is_background=False)
	frappe.db.commit()
	return result
