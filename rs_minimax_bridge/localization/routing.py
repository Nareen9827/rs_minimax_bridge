import frappe


def _get_acc(company: str, number: str):
    return frappe.db.get_value(
        "Account",
        {"company": company, "account_number": number, "is_group": 0},
        "name",
    )


def _is_domestic_party(doctype: str, party_name: str, address_name: str = None) -> bool:
    if not party_name:
        return True
    if address_name:
        country = frappe.db.get_value("Address", address_name, "country") or ""
        if country:
            return country.lower() in ("serbia", "srbija", "rs")
    tax_id = frappe.db.get_value(doctype, party_name, "tax_id") or ""
    territory = frappe.db.get_value(doctype, party_name, "territory") or ""
    if tax_id.strip().isdigit() and len(tax_id.strip()) == 9:
        return True
    if territory:
        return "serbia" in territory.lower() or "srbija" in territory.lower()
    return True


def apply_sales_invoice_routing(doc, method=None):
    """2040/2050 для дебиторки; 6040/6050 для товаров и 6140/6150 для услуг."""
    if not doc.company:
        return
    if not getattr(doc, 'custom_datum_prometa', None) and getattr(doc, 'posting_date', None):
        doc.custom_datum_prometa = doc.posting_date

    is_domestic = _is_domestic_party("Customer", doc.customer, doc.customer_address)
    debit_acc = _get_acc(doc.company, "2040" if is_domestic else "2050")
    goods_income = _get_acc(doc.company, "6040" if is_domestic else "6050")
    service_income = _get_acc(doc.company, "6140" if is_domestic else "6150") or goods_income

    if debit_acc:
        doc.debit_to = debit_acc

    item_codes = list({row.item_code for row in (doc.get("items") or []) if row.item_code})
    stock_flags = {}
    if item_codes:
        rows = frappe.get_all(
            "Item",
            filters={"name": ["in", item_codes]},
            fields=["name", "is_stock_item"],
        )
        stock_flags = {r.name: bool(r.is_stock_item) for r in rows}

    for item in doc.get("items") or []:
        is_stock = stock_flags.get(item.item_code, True)
        target_acc = goods_income if is_stock else service_income
        if target_acc:
            item.income_account = target_acc


def apply_purchase_invoice_routing(doc, method=None):
    """4350 для резидентов РС, 4360 для иностранных поставщиков."""
    if not doc.company:
        return
    is_domestic = _is_domestic_party("Supplier", doc.supplier, doc.supplier_address)
    credit_acc = _get_acc(doc.company, "4350" if is_domestic else "4360")
    if credit_acc:
        doc.credit_to = credit_acc
