import frappe
from rs_minimax_bridge.api.client import MinimaxClient

DEFAULT_UOM_MAP = {
    "Nos": "kom",
    "Unit": "kom",
    "Each": "kom",
    "Piece": "kom",
    "Set": "kom",
    "Hour": "sat",
    "Day": "dan",
    "Kg": "kg",
    "Meter": "m",
    "Litre": "l",
    "Box": "pak",
}


def get_uom_map() -> dict:
    uom_map = dict(DEFAULT_UOM_MAP)
    settings = frappe.get_single("Minimax Settings")
    for row in settings.get("uom_mappings") or []:
        if row.erpnext_uom and getattr(row, "minimax_unit_name", None):
            uom_map[row.erpnext_uom] = row.minimax_unit_name.strip()
    return uom_map


def resolve_minimax_uom(raw_uom: str, uom_map: dict = None) -> str:
    if not raw_uom:
        return "kom"
    mapping = uom_map if uom_map is not None else get_uom_map()
    return mapping.get(raw_uom, raw_uom)


def _get_default_country_id(client: MinimaxClient, country_name: str = "Srbija") -> int:
    res = client.request_cached("countries", params={"SearchString": country_name})
    rows = res.get("Rows") or []
    if rows:
        return int(rows[0]["CountryId"])

    if country_name.lower() in ("serbia", "srbija", "rs"):
        for fallback in ("Srbija", "Serbia"):
            res_fb = client.request_cached("countries", params={"SearchString": fallback})
            rows_fb = res_fb.get("Rows") or []
            if rows_fb:
                return int(rows_fb[0]["CountryId"])

    frappe.throw(f"Страна '{country_name}' не найдена в справочнике Minimax.")


def _get_default_currency_id(client: MinimaxClient, currency_code: str = "RSD") -> int:
    code = (currency_code or "RSD").upper()
    res = client.request_cached("currencies", params={"SearchString": code})
    rows = res.get("Rows") or []
    for row in rows:
        if (row.get("Code") or "").upper() == code:
            return int(row["CurrencyId"])
    if rows:
        return int(rows[0]["CurrencyId"])
    frappe.throw(f"Валюта '{code}' не найдена в справочнике Minimax.")


def _get_customer_address(cust, doc_address_name: str = None):
    addr_name = doc_address_name or cust.customer_primary_address
    if not addr_name:
        addr_name = frappe.db.get_value(
            "Dynamic Link",
            {"link_doctype": "Customer", "link_name": cust.name, "parenttype": "Address"},
            "parent",
        )
    if not addr_name:
        return None
    return frappe.get_doc("Address", addr_name)


def ensure_minimax_customer(client: MinimaxClient, customer_name: str, doc_address_name: str = None) -> int:
    cust = frappe.get_doc("Customer", customer_name)
    if getattr(cust, "custom_minimax_customer_id", None):
        return int(cust.custom_minimax_customer_id)

    is_individual = (cust.customer_type == "Individual")
    pib = (cust.tax_id or "").strip()

    if pib:
        search = client.request("GET", "customers", params={"SearchString": pib})
        for row in search.get("Rows") or []:
            if (row.get("TaxNumber") or "").strip() == pib:
                cid = int(row["CustomerId"])
                cust.db_set("custom_minimax_customer_id", str(cid), update_modified=False)
                return cid

    search_name = client.request("GET", "customers", params={"SearchString": cust.customer_name})
    for row in search_name.get("Rows") or []:
        if (row.get("Name") or "").strip().lower() == cust.customer_name.strip().lower():
            cid = int(row["CustomerId"])
            cust.db_set("custom_minimax_customer_id", str(cid), update_modified=False)
            return cid

    addr = _get_customer_address(cust, doc_address_name)
    if not addr:
        frappe.throw(
            f"У клиента '{cust.customer_name}' не указан адрес (улица, индекс, город). "
            "Добавьте адрес в карточку клиента перед отправкой в Minimax."
        )

    addr_line = (addr.address_line1 or "").strip()
    postal = (addr.pincode or "").strip()
    city = (addr.city or "").strip()
    country = (addr.country or "Serbia").strip()

    missing = [label for label, val in (("улица", addr_line), ("индекс", postal), ("город", city)) if not val]
    if missing:
        frappe.throw(
            f"В адресе '{addr.name}' клиента '{cust.customer_name}' не заполнены поля: {', '.join(missing)}."
        )

    is_serbia = country.lower() in ("serbia", "srbija", "rs")
    if is_serbia and not is_individual and not pib:
        frappe.throw(f"Для сербского юрлица '{cust.customer_name}' обязателен Tax ID (ПИБ).")

    country_id = _get_default_country_id(client, "Srbija" if is_serbia else country)
    currency_id = _get_default_currency_id(client, cust.default_currency or "RSD")

    payload = {
        "Name": cust.customer_name,
        "Address": addr_line,
        "PostalCode": postal,
        "City": city,
        "Country": {"ID": country_id},
        "TaxNumber": "" if is_individual else pib,
        "RegistrationNumber": "" if is_individual else (getattr(cust, "custom_maticni_broj", "") or ""),
        "SubjectToVAT": "D" if (is_serbia and not is_individual and pib) else "N",
        "Currency": {"ID": currency_id},
        "Usage": "D",
    }
    cid = client.create_and_get_id("customers", payload, id_field="CustomerId")
    cust.db_set("custom_minimax_customer_id", str(cid), update_modified=False)
    return cid


def ensure_minimax_item(
    client: MinimaxClient,
    item_code: str,
    vat_rate_id: int,
    currency_id: int = None,
    uom_map: dict = None,
) -> int:
    item = frappe.get_doc("Item", item_code)
    if getattr(item, "custom_minimax_item_id", None):
        return int(item.custom_minimax_item_id)

    search = client.request("GET", "items", params={"SearchString": item.item_code})
    for row in search.get("Rows") or []:
        if (row.get("Code") or "").strip() == item.item_code:
            iid = int(row["ItemId"])
            item.db_set("custom_minimax_item_id", str(iid), update_modified=False)
            return iid

    if not currency_id:
        currency_id = _get_default_currency_id(client, "RSD")

    uom = resolve_minimax_uom(item.stock_uom, uom_map)

    payload = {
        "Name": item.item_name or item.item_code,
        "Code": item.item_code,
        "ItemType": "B" if item.is_stock_item else "S",
        "UnitOfMeasurement": uom,
        "Currency": {"ID": currency_id},
        "VatRate": {"ID": vat_rate_id},
        "Usage": "D",
    }
    iid = client.create_and_get_id("items", payload, id_field="ItemId")
    item.db_set("custom_minimax_item_id", str(iid), update_modified=False)
    return iid
