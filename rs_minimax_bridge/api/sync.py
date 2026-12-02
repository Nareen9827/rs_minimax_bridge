import frappe
from frappe.utils import cint, flt
from rs_minimax_bridge.api.client import MinimaxClient

DOC_STATUS_MAP = {
    "O": "Nacrt (Draft)",
    "I": "Izdat",
    "P": "Predračun",
    "S": "Storniran",
}


def _extract_doc_number(data: dict) -> str:
    num = (
        data.get("DocumentNumber")
        or data.get("DisplayInvoiceNumber")
        or data.get("InvoiceNumber")
        or ""
    )
    num_str = str(num).strip()
    if not num_str:
        return ""
    if isinstance(data.get("DocumentNumbering"), dict):
        prefix = (data["DocumentNumbering"].get("Code") or "").strip()
        if prefix and num_str.isdigit():
            return f"{prefix}-{num_str}"
    year = data.get("Year")
    return f"{year}-{num_str}" if (year and num_str.isdigit()) else num_str


def _extract_sef_info(data: dict, raw_status: str) -> tuple:
    raw_sef = (
        data.get("EInvoiceStatus")
        or data.get("SefStatus")
        or data.get("ElectronicInvoiceStatus")
        or ""
    )
    if isinstance(raw_sef, dict):
        sef_status = str(raw_sef.get("Name") or raw_sef.get("Code") or "").strip()
    else:
        sef_status = str(raw_sef).strip()

    sent_to_sef = bool(
        sef_status
        and sef_status.lower() not in ("none", "null", "nije poslato", "not sent", "draft", "osnutek")
    ) or bool(data.get("EInvoiceId") or data.get("SefInvoiceId") or data.get("ElectronicInvoiceId"))

    if not sef_status and sent_to_sef:
        sef_status = "Poslato na SEF"
    elif not sef_status and raw_status == "I":
        sef_status = "Nije poslato na SEF"

    return sef_status, sent_to_sef


def _apply_sef_label(doc, sent_to_sef: bool, sef_status: str):
    if hasattr(doc, "custom_minimax_sef_status"):
        doc.custom_minimax_sef_status = sef_status
    if sent_to_sef:
        doc.add_tag("SEF")


def _resolve_vat_rate_id(client: MinimaxClient, vat_pct: float) -> int:
    rates = client.request("GET", "vatrates").get("Rows") or []
    for r in rates:
        if abs(flt(r.get("Percent")) - flt(vat_pct)) <= 0.05:
            return int(r["VatRateId"])
    if rates:
        return int(rates[0]["VatRateId"])
    frappe.throw("Не удалось получить ставки PDV (vatrates) из Minimax.")


def _resolve_currency_id(client: MinimaxClient, currency_code: str) -> int:
    code = (currency_code or "RSD").strip().upper()
    currencies = client.request("GET", "currencies").get("Rows") or []
    for c in currencies:
        if str(c.get("Code") or "").strip().upper() == code:
            return int(c["CurrencyId"])
    if currencies:
        return int(currencies[0]["CurrencyId"])
    frappe.throw("Не удалось получить валюты из Minimax.")


def _resolve_customer_id(client: MinimaxClient, sinv) -> int:
    existing = getattr(sinv, "custom_minimax_customer_id", None) or frappe.db.get_value(
        "Customer", sinv.customer, "custom_minimax_customer_id"
    )
    if existing and str(existing).isdigit():
        return int(existing)

    tax_id = (frappe.db.get_value("Customer", sinv.customer, "tax_id") or "").strip()
    if tax_id:
        found = client.request("GET", "customers", params={"search": tax_id}).get("Rows") or []
        for row in found:
            if str(row.get("TaxNumber") or "").strip() == tax_id:
                cid = int(row["CustomerId"])
                frappe.db.set_value("Customer", sinv.customer, "custom_minimax_customer_id", str(cid), update_modified=False)
                return cid

    found_by_name = client.request("GET", "customers", params={"search": sinv.customer}).get("Rows") or []
    for row in found_by_name:
        if (row.get("Name") or "").strip().lower() == sinv.customer.strip().lower():
            cid = int(row["CustomerId"])
            frappe.db.set_value("Customer", sinv.customer, "custom_minimax_customer_id", str(cid), update_modified=False)
            return cid

    frappe.throw(
        f"Клиент '{sinv.customer}' не найден в Minimax. Укажите Minimax Customer ID или создайте клиента в Minimax."
    )


def _resolve_item_id(client: MinimaxClient, item_code: str, item_name: str, vat_rate_id: int, currency_id: int) -> int:
    existing = frappe.db.get_value("Item", item_code, "custom_minimax_item_id")
    if existing and str(existing).isdigit():
        return int(existing)

    found = client.request("GET", "items", params={"search": item_code}).get("Rows") or []
    for row in found:
        if (row.get("Code") or "").strip() == item_code.strip():
            iid = int(row["ItemId"])
            frappe.db.set_value("Item", item_code, "custom_minimax_item_id", str(iid), update_modified=False)
            return iid

    payload = {
        "Code": item_code,
        "Name": item_name or item_code,
        "ItemType": "S",
        "VatRate": {"ID": vat_rate_id},
        "Currency": {"ID": currency_id},
        "Usage": "D",
    }
    iid = client.create_and_get_id("items", payload, id_field="ItemId")
    frappe.db.set_value("Item", item_code, "custom_minimax_item_id", str(iid), update_modified=False)
    return iid


def _item_vat_pct(sinv, item) -> float:
    net_amount = flt(getattr(item, "net_amount", None)) or flt(getattr(item, "amount", 0))
    for tax in sinv.get("taxes") or []:
        detail_raw = getattr(tax, "item_wise_tax_detail", None)
        if detail_raw:
            detail = frappe.parse_json(detail_raw) if isinstance(detail_raw, str) else detail_raw
            if isinstance(detail, dict):
                for key in (item.item_code, item.item_name):
                    if key and key in detail and isinstance(detail[key], (list, tuple)) and len(detail[key]) >= 2:
                        rate_val = flt(detail[key][0])
                        amt_val = flt(detail[key][1])
                        if rate_val > 0:
                            return round(rate_val, 2)
                        if amt_val != 0 and net_amount != 0:
                            return round((amt_val / net_amount) * 100.0, 2)
        if getattr(tax, "charge_type", None) == "On Net Total":
            return round(flt(getattr(tax, "rate", 0)), 2)
    return 0.0


def guard_submit_until_izdat(doc, method=None):
    """Запрещает любой Submit в ERPNext, пока документ не подтверждён в Minimax как Izdat (Status == 'I')."""
    if not frappe.db.get_single_value("Minimax Settings", "enabled"):
        return
    if getattr(doc, "flags", None) and getattr(doc.flags, "minimax_izdat_verified", False):
        return

    mm_id = str(getattr(doc, "minimax_invoice_id", "") or "").strip()
    if not mm_id.isdigit():
        frappe.throw(
            "Документ нельзя провести в ERPNext: он ещё не отправлен в Minimax и не имеет статуса <b>Izdat</b>."
        )

    client = MinimaxClient()
    data = client.request("GET", f"issuedinvoices/{mm_id}")
    if (data.get("Status") or "").strip() != "I":
        frappe.throw(
            f"Документ нельзя провести в ERPNext: в Minimax статус ещё не <b>Izdat</b> "
            f"(текущий Status: <b>{data.get('Status') or 'O'}</b>). Нажмите <b>Proveri status i Submit</b> после издания в Minimax."
        )


def guard_cancel_if_izdat(doc, method=None):
    if not frappe.db.get_single_value("Minimax Settings", "enabled"):
        return
    mm_id = str(getattr(doc, "minimax_invoice_id", "") or "").strip()
    if not mm_id.isdigit():
        return
    client = MinimaxClient()
    data = client.request("GET", f"issuedinvoices/{mm_id}", allow_not_found=True)
    if data and (data.get("Status") or "").strip() == "I":
        frappe.throw("Нельзя отменить документ в ERPNext: он уже издан (Izdat) в Minimax.")


@frappe.whitelist()
def push_draft_to_minimax(sinv_name: str, force_update: int = 0):
    """Создаёт или обновляет черновик (Status='O') в Minimax. Документ в ERPNext остаётся в Draft."""
    sinv = frappe.get_doc("Sales Invoice", sinv_name)
    sinv.check_permission("write")
    if sinv.docstatus != 0:
        frappe.throw("Отправлять/обновлять черновик можно только для документа в статусе Draft.")

    do_update = bool(cint(force_update))
    existing_id = str(getattr(sinv, "minimax_invoice_id", "") or "").strip()

    client = MinimaxClient()
    customer_id = _resolve_customer_id(client, sinv)
    currency_id = _resolve_currency_id(client, sinv.currency or "RSD")

    rows = []
    for idx, item in enumerate(sinv.items, start=1):
        vat_pct = _item_vat_pct(sinv, item)
        vat_rate_id = _resolve_vat_rate_id(client, vat_pct)
        mm_item_id = _resolve_item_id(client, item.item_code, item.item_name, vat_rate_id, currency_id)
        qty = flt(item.qty)
        price = flt(item.rate)
        price_with_vat = flt(price * (1.0 + vat_pct / 100.0), 4)
        row_obj = {
            "Item": {"ID": mm_item_id},
            "ItemName": item.item_name,
            "RowNumber": idx,
            "Quantity": qty,
            "UnitOfMeasurement": item.uom or "kom",
            "Price": price,
            "PriceWithVAT": price_with_vat,
            "VATPercent": vat_pct,
            "VatRate": {"ID": vat_rate_id},
        }
        if vat_pct > 0:
            row_obj["VatAccountingType"] = "3.2"
        rows.append(row_obj)

    payload = {
        "Customer": {"ID": customer_id},
        "DateIssued": str(sinv.posting_date),
        "DateTransaction": str(getattr(sinv, "custom_datum_prometa", None) or sinv.posting_date),
        "DateDue": str(sinv.due_date or sinv.posting_date),
        "Currency": {"ID": currency_id},
        "ExchangeRate": flt(sinv.conversion_rate or 1.0),
        "InvoiceType": "R",
        "Status": "O",
        "Notes": f"ERPNext: {sinv.name}",
        "IssuedInvoiceRows": rows,
    }

    if not existing_id:
        mm_id = str(client.create_and_get_id("issuedinvoices", payload, id_field="IssuedInvoiceId"))
        action = "created"
    else:
        if not existing_id.isdigit():
            frappe.throw(f"Некорректный Minimax ID: {existing_id}")
        current = client.request("GET", f"issuedinvoices/{existing_id}")
        if (current.get("Status") or "").strip() != "O":
            frappe.throw("Документ в Minimax уже не черновик — перезапись запрещена.")
        if not do_update:
            return {"status": "already_draft", "minimax_invoice_id": existing_id}
        put_payload = dict(current)
        put_payload.update(payload)
        put_payload["IssuedInvoiceId"] = int(existing_id)
        put_payload["RowVersion"] = current.get("RowVersion")
        put_payload.pop("IssuedInvoicePaymentMethods", None)
        client.request("PUT", f"issuedinvoices/{existing_id}", json_data=put_payload)
        mm_id = existing_id
        action = "updated"

    updates = {
        "minimax_invoice_id": mm_id,
        "custom_minimax_doc_status": "Nacrt (Draft)",
    }
    if hasattr(sinv, "minimax_sync_status"):
        updates["minimax_sync_status"] = "Sinhronizovano"
    if hasattr(sinv, "minimax_sync_error"):
        updates["minimax_sync_error"] = ""

    sinv.db_set(updates, update_modified=False)
    frappe.db.commit()
    return {"status": action, "minimax_invoice_id": mm_id}


@frappe.whitelist()
def check_and_submit_invoice(sinv_name: str):
    """
    Проверяет статус документа в Minimax:
    - если не 'Izdat' -> не сабмитит, только обновляет статус;
    - если 'Izdat' -> сверяет сумму, обновляет поля, ставит ярлык SEF (если отправлен на SEF) и сабмитит документ в ERPNext.
    """
    sinv = frappe.get_doc("Sales Invoice", sinv_name)
    sinv.check_permission("write")

    mm_id = str(getattr(sinv, "minimax_invoice_id", "") or "").strip()
    if not mm_id.isdigit():
        frappe.throw("Документ ещё не отправлен в Minimax (нет числового Minimax Invoice ID).")

    client = MinimaxClient()
    data = client.request("GET", f"issuedinvoices/{mm_id}")

    raw_status = str(data.get("Status") or "").strip()
    doc_status_label = DOC_STATUS_MAP.get(raw_status, raw_status or "Nepoznato")
    doc_number = _extract_doc_number(data)
    sef_status, sent_to_sef = _extract_sef_info(data, raw_status)

    submitted_now = False
    if raw_status == "I" and sinv.docstatus == 0:
        mm_total = flt(data.get("InvoiceValue") or data.get("TotalAmount") or 0)
        erp_total = flt(sinv.grand_total)
        if mm_total > 0 and abs(mm_total - erp_total) > 0.05:
            sinv.db_set({
                "custom_minimax_doc_number": doc_number,
                "custom_minimax_doc_status": doc_status_label,
                "custom_minimax_sef_status": sef_status,
            }, update_modified=False)
            frappe.db.commit()
            frappe.throw(
                f"Сумма в Minimax ({mm_total}) не совпадает с ERPNext ({erp_total}). Авто-Submit остановлен."
            )

        if doc_number:
            sinv.custom_minimax_doc_number = doc_number
        sinv.custom_minimax_doc_status = doc_status_label
        _apply_sef_label(sinv, sent_to_sef, sef_status)
        sinv.flags.minimax_izdat_verified = True
        sinv.save(ignore_permissions=True)
        sinv.submit()
        submitted_now = True
    else:
        updates = {
            "custom_minimax_doc_number": doc_number,
            "custom_minimax_doc_status": doc_status_label,
        }
        if hasattr(sinv, "custom_minimax_sef_status"):
            updates["custom_minimax_sef_status"] = sef_status
        sinv.db_set(updates, update_modified=False)
        if sent_to_sef:
            sinv.add_tag("SEF")

    frappe.db.commit()
    return {
        "raw_status": raw_status,
        "doc_status": doc_status_label,
        "doc_number": doc_number,
        "sef_status": sef_status,
        "sent_to_sef": sent_to_sef,
        "submitted": submitted_now,
    }
