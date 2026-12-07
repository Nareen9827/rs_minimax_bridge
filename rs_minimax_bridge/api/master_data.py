import re
import frappe
from frappe.utils import flt
from rs_minimax_bridge.api.client import MinimaxClient


def _rows(data) -> list:
	if isinstance(data, dict):
		return data.get("Rows") or []
	if isinstance(data, list):
		return data
	return []


def get_currency_id(client: MinimaxClient, currency_code: str = "RSD") -> int:
	"""Dinamicki pronalazi Minimax CurrencyId bez zakucanih ID-jeva."""
	code = (currency_code or "RSD").strip().upper()
	if code == "RSD" and client.settings.rsd_currency_id:
		return int(client.settings.rsd_currency_id)

	rows = _rows(client.request_cached("currencies", params={"PageSize": 200}, ttl=21600))
	for r in rows:
		if str(r.get("Code") or r.get("Name") or "").strip().upper() == code:
			cid = r.get("CurrencyId") or r.get("ID")
			if cid:
				return int(cid)

	frappe.throw(f"Valuta '{code}' nije pronadjena u Minimax RS (GET currencies).")


def get_country_id(client: MinimaxClient, country_name: str = "Serbia") -> int:
	"""Dinamicki pronalazi Minimax CountryId po imenu ili ISO kodu (bez hardkoda 192/3)."""
	raw = (country_name or "Serbia").strip().lower()
	is_rs = raw in ("rs", "serbia", "srbija", "republika srbija", "republic of serbia")

	rows = _rows(client.request_cached("countries", params={"PageSize": 300}, ttl=21600))
	for r in rows:
		code = str(r.get("Code") or "").strip().lower()
		name = str(r.get("Name") or "").strip().lower()
		if is_rs and code == "rs":
			return int(r.get("CountryId") or r.get("ID"))
		if raw and (raw == code or raw == name):
			return int(r.get("CountryId") or r.get("ID"))

	for r in rows:
		if str(r.get("Code") or "").strip().upper() == "RS":
			return int(r.get("CountryId") or r.get("ID"))

	frappe.throw(f"Drzava '{country_name}' nije pronadjena u Minimax RS (GET countries).")


def get_uom_map() -> dict:
	settings = frappe.get_single("Minimax Settings")
	mapping = {}
	for row in settings.get("uom_mappings") or []:
		src = (getattr(row, "erpnext_uom", None) or "").strip().lower()
		dst = (getattr(row, "minimax_uom", None) or "").strip()
		if src and dst:
			mapping[src] = dst
	return mapping


def resolve_minimax_uom(raw_uom: str, uom_map: dict = None) -> str:
	uom_map = uom_map if uom_map is not None else get_uom_map()
	key = (raw_uom or "").strip().lower()
	if key in uom_map:
		return uom_map[key]
	defaults = {"nos": "kom", "unit": "kom", "pcs": "kom", "hour": "sat", "kg": "kg"}
	return defaults.get(key, (raw_uom or "kom").strip())


def find_customer_address(customer_name: str, cust_primary_address: str = None, doc_address_name: str = None):
	addr_name = doc_address_name or cust_primary_address
	if not addr_name:
		addr_name = frappe.db.get_value(
			"Dynamic Link",
			{"link_doctype": "Customer", "link_name": customer_name, "parenttype": "Address"},
			"parent",
		)
	if not addr_name:
		return None
	return frappe.db.get_value(
		"Address",
		addr_name,
		["name", "address_line1", "pincode", "city", "country", "custom_gln"],
		as_dict=True,
	)


def ensure_minimax_customer(client: MinimaxClient, customer_name: str, address_name: str = None) -> int:
	"""Lenja (just-in-time) sinhronizacija kupca: prvo provera ID -> pretraga po PIB -> POST."""
	cust = frappe.get_doc("Customer", customer_name)
	existing = str(getattr(cust, "custom_minimax_customer_id", "") or "").strip()
	if existing.isdigit():
		return int(existing)

	pib = re.sub(r"\D", "", str(cust.tax_id or ""))
	if pib:
		found = _rows(client.request("GET", "customers", params={"SearchString": pib, "PageSize": 20}, log_sync=False))
		for row in found:
			if re.sub(r"\D", "", str(row.get("TaxNumber") or "")) == pib:
				cid = int(row["CustomerId"])
				cust.db_set("custom_minimax_customer_id", str(cid), update_modified=False)
				return cid

	addr = find_customer_address(customer_name, cust.customer_primary_address, address_name)
	country_id = get_country_id(client, (addr.country if addr else None) or "Serbia")
	currency_id = get_currency_id(client, cust.default_currency or "RSD")

	subject_to_vat = (getattr(cust, "custom_subject_to_vat", None) or "").strip()
	if subject_to_vat not in ("D", "M", "N"):
		subject_to_vat = "N" if cust.customer_type == "Individual" else "D"

	payload = {
		"Name": cust.customer_name,
		"Address": (addr.address_line1 if addr else "") or "",
		"PostalCode": (addr.pincode if addr else "") or "",
		"City": (addr.city if addr else "") or "",
		"Country": {"ID": country_id},
		"TaxNumber": pib,
		"RegistrationNumber": (getattr(cust, "custom_maticni_broj", None) or "").strip(),
		"SubjectToVAT": subject_to_vat,
		"Currency": {"ID": currency_id},
		"Usage": "D",
	}
	jbkjs = (getattr(cust, "custom_jbkjs", None) or "").strip()
	if jbkjs:
		payload["BudgetUserNumber"] = jbkjs
	# Поле custom_einvoice_issuing в ERPNext носит информативный характер;
	# не передаём EInvoiceIssuing по умолчанию, чтобы не навязывать SEF при отсутствии сервиса в организации.
	settings = frappe.get_single("Minimax Settings")
	if int(getattr(settings, "sync_einvoice_issuing", 0) or 0):
		einvoice = (getattr(cust, "custom_einvoice_issuing", None) or "").strip()
		if einvoice:
			payload["EInvoiceIssuing"] = einvoice
	if addr and getattr(addr, "custom_gln", None):
		payload["GLN"] = addr.custom_gln.strip()

	cid = client.create_and_get_id(
		"customers",
		payload,
		id_field="CustomerId",
		ref_doctype="Customer",
		ref_name=cust.name,
	)
	cust.db_set("custom_minimax_customer_id", str(cid), update_modified=False)
	return cid


def ensure_minimax_item(
	client: MinimaxClient,
	item_code: str,
	vat_rate_id: int,
	currency_id: int,
	uom_map: dict = None,
) -> int:
	"""Lenja sinhronizacija artikla: ID -> pretraga po SKU (Code) -> POST (ItemType='S', bez duplog magacina)."""
	item = frappe.get_doc("Item", item_code)
	existing = str(getattr(item, "custom_minimax_item_id", "") or "").strip()
	if existing.isdigit():
		return int(existing)

	found = _rows(client.request("GET", "items", params={"SearchString": item.item_code, "PageSize": 20}, log_sync=False))
	for row in found:
		if str(row.get("Code") or "").strip().lower() == item.item_code.strip().lower():
			iid = int(row["ItemId"])
			item.db_set("custom_minimax_item_id", str(iid), update_modified=False)
			return iid

	payload = {
		"Name": (item.item_name or item.item_code)[:250],
		"Code": item.item_code[:30],
		"ItemType": "S",  # Magacin se vodi 100% u ERPNext-u (bez duplog lagera u Minimax-u)
		"UnitOfMeasurement": resolve_minimax_uom(item.stock_uom, uom_map),
		"VatRate": {"ID": int(vat_rate_id)},
		"Currency": {"ID": int(currency_id)},
		"Price": flt(item.standard_rate or 0),
		"Usage": "D",
	}
	iid = client.create_and_get_id(
		"items",
		payload,
		id_field="ItemId",
		ref_doctype="Item",
		ref_name=item.name,
	)
	item.db_set("custom_minimax_item_id", str(iid), update_modified=False)
	return iid


@frappe.whitelist()
def get_minimax_vat_rates():
	"""Vraca aktuelne PDV stope iz Minimax RS za podesavanje tabele mapiranja."""
	frappe.has_permission("Minimax Settings", "read", throw=True)
	client = MinimaxClient()
	rows = _rows(client.request("GET", "vatrates", log_sync=False))
	return [
		{
			"VatRateId": r.get("VatRateId"),
			"Code": r.get("Code"),
			"Name": r.get("Name"),
			"Percent": r.get("Percent"),
		}
		for r in rows
	]
