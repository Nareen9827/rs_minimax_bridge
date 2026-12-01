import frappe
from frappe.utils import flt


def _find_address(customer_name: str, cust_primary_address: str = None, doc_address_name: str = None):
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
        "Address", addr_name, ["name", "address_line1", "pincode", "city", "country"], as_dict=True
    )


def _collect_customer_and_items_errors(doc, customer_name: str, address_name: str = None) -> list:
    errors = []

    settings = frappe.get_single("Minimax Settings")
    if not settings.organisation_id:
        errors.append("В <b>Minimax Settings</b> не указан <b>Organisation ID</b>.")
    if not settings.client_id or not settings.username:
        errors.append("В <b>Minimax Settings</b> не заполнены учётные данные API (Client ID / Username).")

    if not customer_name:
        errors.append("Не выбран клиент (Customer).")
    else:
        cust = frappe.db.get_value(
            "Customer",
            customer_name,
            [
                "customer_name",
                "customer_type",
                "tax_id",
                "customer_primary_address",
                "territory",
                "custom_minimax_customer_id",
            ],
            as_dict=True,
        )
        if not cust.custom_minimax_customer_id:
            addr = _find_address(customer_name, cust.customer_primary_address, address_name)
            country = ((addr.country if addr else None) or cust.territory or "Serbia").lower()
            is_serbia = any(k in country for k in ("serbia", "srbija")) or country == "rs"
            is_individual = (cust.customer_type == "Individual")
            pib = (cust.tax_id or "").strip()

            if is_serbia and not is_individual:
                if not pib:
                    errors.append(
                        f"У юрлица <b>{customer_name}</b> не заполнен <b>Tax ID (ПИБ)</b> "
                        "(если это физлицо — смените Customer Type на <b>Individual</b>)."
                    )
                elif not pib.isdigit() or len(pib) != 9:
                    errors.append(
                        f"У клиента <b>{customer_name}</b> некорректный ПИБ (<code>{pib}</code>): "
                        "для Сербии требуется ровно 9 цифр."
                    )

            if not addr:
                errors.append(
                    f"У клиента <b>{customer_name}</b> нет адреса (улица, индекс, город) для создания Stranke в Minimax."
                )
            else:
                missing_addr = [
                    label
                    for label, val in (
                        ("улица", addr.address_line1),
                        ("индекс", addr.pincode),
                        ("город", addr.city),
                    )
                    if not (val or "").strip()
                ]
                if missing_addr:
                    errors.append(
                        f"В адресе <b>{addr.name}</b> клиента <b>{customer_name}</b> не заполнено: "
                        f"{', '.join(missing_addr)}."
                    )

    if not doc.taxes_and_charges and not doc.get("taxes"):
        errors.append(
            "Не выбран налоговый шаблон PDV (например, <b>RS PDV 20% (Opšta stopa)</b> или <b>RS Oslobođeno PDV 0%</b>)."
        )

    is_return = bool(getattr(doc, "is_return", 0))
    if not doc.get("items"):
        errors.append("В документе нет ни одной позиции (Items).")
    else:
        for idx, row in enumerate(doc.items, start=1):
            if not row.item_code:
                errors.append(f"В строке №{idx} не выбран товар/услуга (Item Code).")
                continue
            if is_return:
                if flt(row.qty) >= 0:
                    errors.append(
                        f"В возврате (Knjižno odobrenje) в строке №{idx} ({row.item_code}) количество должно быть меньше 0."
                    )
            else:
                if flt(row.qty) <= 0:
                    errors.append(f"В строке №{idx} ({row.item_code}) количество должно быть больше 0.")
            if flt(row.rate) < 0:
                errors.append(f"В строке №{idx} ({row.item_code}) цена не может быть отрицательной.")
            if not (row.item_name or "").strip():
                errors.append(f"У позиции <b>{row.item_code}</b> не заполнено наименование (Item Name).")

    return errors


def validate_sales_invoice_for_minimax(doc, method=None):
    state = getattr(doc, "workflow_state", None)
    if state != "Čeka računovođu" and doc.docstatus != 1:
        return
    if not frappe.db.get_single_value("Minimax Settings", "enabled"):
        return

    errors = _collect_customer_and_items_errors(doc, doc.customer, doc.customer_address)
    if errors:
        frappe.throw(
            "<b>Счёт не готов к отправке в Minimax RS. Заполните поля:</b><br><br>• " + "<br>• ".join(errors),
            title="Проверка Minimax RS / SEF",
        )


def validate_quotation_for_minimax(doc, method=None):
    if doc.docstatus != 1:
        return
    if not frappe.db.get_single_value("Minimax Settings", "enabled"):
        return

    errors = []
    if doc.quotation_to != "Customer" or not doc.party_name:
        errors.append(
            "Для выгрузки Predračuna в Minimax поле <b>Quotation To</b> должно быть <b>Customer</b> с выбранным клиентом."
        )
    else:
        errors.extend(_collect_customer_and_items_errors(doc, doc.party_name, doc.customer_address))

    if not doc.valid_till:
        errors.append("Не заполнена дата действия предложения (<b>Valid Till</b> / Rok važenja predračuna).")

    if errors:
        frappe.throw(
            "<b>Predračun не готов к отправке в Minimax RS. Заполните поля:</b><br><br>• " + "<br>• ".join(errors),
            title="Проверка Predračuna (Minimax RS)",
        )
