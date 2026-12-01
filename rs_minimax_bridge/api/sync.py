import frappe
from frappe.utils import cint, flt, nowdate
from rs_minimax_bridge.api.client import MinimaxClient
from rs_minimax_bridge.api.master_data import (
    ensure_minimax_customer,
    ensure_minimax_item,
    get_uom_map,
    resolve_minimax_uom,
    _get_default_currency_id,
)


def _check_doc_write_access(doctype: str, doc):
    doc.check_permission("read")
    frappe.has_permission(doctype, "write", throw=True)


def _get_mappings():
    settings = frappe.get_single("Minimax Settings")
    pdv_map = {}
    for row in settings.get("tax_mappings") or []:
        key = (row.erpnext_tax_template or "").strip().lower()
        vid = str(getattr(row, "minimax_vat_rate_id", "") or "").strip()
        if key and vid.isdigit():
            reason_code = (getattr(row, "tax_exemption_reason_code", "") or "").strip()
            note = ""
            if reason_code:
                ex = frappe.db.get_value(
                    "SEF Tax Exemption Reason",
                    reason_code,
                    ["law_article", "description_sr"],
                    as_dict=True,
                )
                if ex:
                    note = f"{reason_code}: {ex.law_article or ex.description_sr or ''}".strip(": ")
                else:
                    note = reason_code
            pdv_map[key] = {"vat_rate_id": int(vid), "note": note}

    return pdv_map, get_uom_map()


def _resolve_uom(raw_uom: str, uom_map: dict) -> str:
    return resolve_minimax_uom(raw_uom, uom_map)


def _infer_target_pct(tpl_text: str) -> float:
    text = (tpl_text or "").lower()
    if "10%" in text:
        return 10.0
    if any(k in text for k in ("0%", "oslobođeno", "član 24", "član 12", "član 10", "član 25", "prenos")):
        return 0.0
    return 20.0


def _resolve_vat_rate_for_row(client: MinimaxClient, doc, item, pdv_map: dict) -> tuple:
    """Возвращает (vat_rate_id, vat_percent, sef_note) с приоритетом: Item Tax Template -> Header Tax Template -> Fallback %."""
    rates = client.request_cached("vatrates").get("Rows") or []
    pct_by_id = {
        int(r["VatRateId"]): flt(r["Percent"])
        for r in rates
        if r.get("VatRateId") is not None and r.get("Percent") is not None
    }

    candidates = [
        getattr(item, "item_tax_template", None),
        getattr(doc, "taxes_and_charges", None),
    ]
    for tpl in candidates:
        key = (tpl or "").strip().lower()
        if key and key in pdv_map:
            vid = pdv_map[key]["vat_rate_id"]
            pct = pct_by_id.get(vid, _infer_target_pct(tpl))
            return vid, pct, pdv_map[key]["note"]

    tpl_text = getattr(item, "item_tax_template", None) or doc.taxes_and_charges or ""
    target_pct = _infer_target_pct(tpl_text)

    for r in rates:
        if flt(r.get("Percent")) == target_pct:
            return int(r["VatRateId"]), flt(r.get("Percent")), ""

    if rates:
        return int(rates[0]["VatRateId"]), flt(rates[0].get("Percent")), ""
    frappe.throw("Не удалось получить список ставок PDV (vatrates) из Minimax.")


def _resolve_line_price_and_discount(doc, item) -> tuple:
    """Корректно учитывает и построчную скидку, и общую скидку документа (Additional Discount)."""
    qty = flt(item.qty) or 1.0
    has_doc_discount = abs(flt(getattr(doc, "discount_amount", 0))) > 0 or flt(
        getattr(doc, "additional_discount_percentage", 0)
    ) > 0

    net_rate = flt(item.net_rate) if getattr(item, "net_rate", None) is not None else flt(item.rate)
    net_amount = flt(item.net_amount) if getattr(item, "net_amount", None) is not None else flt(net_rate * qty)
    base_price = flt(getattr(item, "price_list_rate", 0)) or flt(item.rate)

    if not has_doc_discount:
        disc_pct = flt(getattr(item, "discount_percentage", 0))
        if disc_pct > 0 and base_price > 0:
            calc_total = flt(base_price * (1.0 - disc_pct / 100.0) * qty, 2)
            if abs(calc_total - flt(net_amount, 2)) <= 0.02:
                return base_price, disc_pct
        return flt(net_rate, 4), 0.0

    # При наличии Additional Discount пробуем выразить итоговую скидку точным % от базовой цены
    if base_price > 0 and net_rate < base_price:
        eff_pct = flt((1.0 - net_rate / base_price) * 100.0, 2)
        calc_total = flt(base_price * (1.0 - eff_pct / 100.0) * qty, 2)
        if 0 < eff_pct < 100 and abs(calc_total - flt(net_amount, 2)) <= 0.02:
            return base_price, eff_pct

    return flt(net_rate, 4), 0.0


def _build_invoice_rows(client: MinimaxClient, doc, currency_id: int) -> tuple:
    pdv_map, uom_map = _get_mappings()
    rows = []
    exemption_notes = []

    for idx, item in enumerate(doc.items, start=1):
        vat_rate_id, vat_percent, note = _resolve_vat_rate_for_row(client, doc, item, pdv_map)
        if note and note not in exemption_notes:
            exemption_notes.append(note)

        mm_item_id = ensure_minimax_item(client, item.item_code, vat_rate_id, currency_id, uom_map)
        uom = _resolve_uom(item.uom, uom_map)
        price, discount_pct = _resolve_line_price_and_discount(doc, item)

        qty = flt(item.qty)
        price_with_vat = flt(price * (1.0 + vat_percent / 100.0), 4)
        line_value = flt(qty * price * (1.0 - discount_pct / 100.0), 2)

        row_data = {
            "Item": {"ID": mm_item_id},
            "ItemName": item.item_name,
            "RowNumber": idx,
            "Quantity": qty,
            "UnitOfMeasurement": uom,
            "Price": price,
            "PriceWithVAT": price_with_vat,
            "VATPercent": vat_percent,
            "DiscountPercent": discount_pct,
            "Value": line_value,
            "VatRate": {"ID": vat_rate_id},
        }
        if vat_percent > 0:
            row_data["VatAccountingType"] = "3.2"

        rows.append(row_data)

    return rows, exemption_notes


def _upsert_minimax_issued_invoice(client: MinimaxClient, payload: dict, existing_id: str, force_update: bool) -> tuple:
    """Создаёт новый черновик (POST) или обновляет существующий черновик (PUT с проверкой Status == 'O')."""
    if not existing_id:
        mm_id = str(client.create_and_get_id("issuedinvoices", payload, id_field="IssuedInvoiceId"))
        return "synced", mm_id

    if not force_update:
        return "already_synced", existing_id

    if not str(existing_id).isdigit():
        frappe.throw(f"Некорректный Minimax ID ('{existing_id}') — обновление невозможно.")

    current = client.request("GET", f"issuedinvoices/{existing_id}")
    mm_status = current.get("Status")
    if mm_status != "O":
        frappe.throw(
            f"Документ ID {existing_id} уже выпущен в Minimax (статус: {mm_status}) и не может быть перезаписан. "
            "Для корректировки оформите Knjižno odobrenje / Storno."
        )

    put_payload = dict(current)
    put_payload.update(payload)
    put_payload["IssuedInvoiceId"] = int(existing_id)
    put_payload["RowVersion"] = current.get("RowVersion")
    put_payload.pop("IssuedInvoicePaymentMethods", None)

    client.request("PUT", f"issuedinvoices/{existing_id}", json_data=put_payload)
    return "updated", str(existing_id)


# ---------------------------------------------------------------------------
# 1. PREDRAČUNI (Quotation -> Minimax IssuedInvoices InvoiceType="P")
# ---------------------------------------------------------------------------

def enqueue_quotation(doc, method=None):
    if not frappe.db.get_single_value("Minimax Settings", "enabled"):
        return
    if getattr(doc, "minimax_predracun_id", None) or doc.quotation_to != "Customer":
        return
    if getattr(doc, "minimax_sync_status", None) == "Čeka slanje":
        return

    doc.db_set("minimax_sync_status", "Čeka slanje", update_modified=False)
    frappe.enqueue(
        "rs_minimax_bridge.api.sync.push_quotation",
        queue="short",
        qtn_name=doc.name,
        enqueue_after_commit=True,
    )


@frappe.whitelist()
def push_quotation(qtn_name: str, force_update: int = 0):
    qtn = frappe.get_doc("Quotation", qtn_name)
    _check_doc_write_access("Quotation", qtn)
    do_update = bool(cint(force_update))

    if qtn.docstatus == 2:
        frappe.throw("Нельзя выгружать отменённый (Cancelled) Quotation.")
    if qtn.quotation_to != "Customer" or not qtn.party_name:
        frappe.throw("Predračun можно выгрузить в Minimax только если Quotation To = Customer.")

    lock = frappe.cache.lock(f"minimax_rs:lock:qtn:{qtn_name}", timeout=60)
    if not lock.acquire(blocking=False):
        return {"status": "in_progress"}

    try:
        existing_id = frappe.db.get_value("Quotation", qtn_name, "minimax_predracun_id")
        if existing_id and not do_update:
            return {"status": "already_synced", "minimax_predracun_id": existing_id}

        client = MinimaxClient()
        customer_id = ensure_minimax_customer(client, qtn.party_name, qtn.customer_address)
        currency_id = _get_default_currency_id(client, qtn.currency or "RSD")
        rows, exemption_notes = _build_invoice_rows(client, qtn, currency_id)

        notes_parts = [f"ERPNext Predračun: {qtn.name}"] + exemption_notes
        payload = {
            "Customer": {"ID": customer_id},
            "DateIssued": str(qtn.transaction_date),
            "DateTransaction": str(qtn.transaction_date),
            "DateDue": str(qtn.valid_till or qtn.transaction_date),
            "Currency": {"ID": currency_id},
            "ExchangeRate": flt(qtn.conversion_rate or 1.0),
            "InvoiceType": "P",
            "Status": "O",
            "Notes": "\n".join(notes_parts),
            "IssuedInvoiceRows": rows,
        }

        status, mm_id = _upsert_minimax_issued_invoice(client, payload, existing_id, do_update)

        qtn.db_set({
            "minimax_predracun_id": mm_id,
            "minimax_sync_status": "Sinhronizovano",
            "minimax_sync_error": "",
        }, update_modified=False)
        frappe.db.commit()
        return {"status": status, "minimax_predracun_id": mm_id}
    except Exception as exc:
        qtn.db_set({
            "minimax_sync_status": "Greška",
            "minimax_sync_error": str(exc)[:1000],
        }, update_modified=False)
        frappe.db.commit()
        raise
    finally:
        try:
            lock.release()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 2. IZLAZNI RAČUNI (Sales Invoice -> Minimax IssuedInvoices InvoiceType="R"/"A")
# ---------------------------------------------------------------------------

def enqueue_on_accountant_review(doc, method=None):
    if not frappe.db.get_single_value("Minimax Settings", "enabled"):
        return
    if getattr(doc, "workflow_state", None) != "Čeka računovođu":
        return
    if getattr(doc, "minimax_sync_status", None) == "Čeka slanje":
        return

    has_existing = bool(getattr(doc, "minimax_invoice_id", None))
    doc.db_set("minimax_sync_status", "Čeka slanje", update_modified=False)
    frappe.enqueue(
        "rs_minimax_bridge.api.sync.push_sales_invoice",
        queue="short",
        sinv_name=doc.name,
        force_update=1 if has_existing else 0,
        enqueue_after_commit=True,
    )


def enqueue_sales_invoice(doc, method=None):
    if not frappe.db.get_single_value("Minimax Settings", "enabled"):
        return
    if getattr(doc, "minimax_invoice_id", None):
        return
    if getattr(doc, "minimax_sync_status", None) == "Čeka slanje":
        return

    doc.db_set("minimax_sync_status", "Čeka slanje", update_modified=False)
    frappe.enqueue(
        "rs_minimax_bridge.api.sync.push_sales_invoice",
        queue="short",
        sinv_name=doc.name,
        enqueue_after_commit=True,
    )


@frappe.whitelist()
def push_sales_invoice(sinv_name: str, force_update: int = 0):
    sinv = frappe.get_doc("Sales Invoice", sinv_name)
    _check_doc_write_access("Sales Invoice", sinv)
    do_update = bool(cint(force_update))

    if sinv.docstatus == 2:
        frappe.throw("Нельзя выгружать отменённый (Cancelled) Sales Invoice.")

    lock = frappe.cache.lock(f"minimax_rs:lock:sinv:{sinv_name}", timeout=60)
    if not lock.acquire(blocking=False):
        return {"status": "in_progress"}

    try:
        existing_id = frappe.db.get_value("Sales Invoice", sinv_name, "minimax_invoice_id")
        if existing_id and not do_update:
            return {"status": "already_synced", "minimax_invoice_id": existing_id}

        client = MinimaxClient()
        customer_id = ensure_minimax_customer(client, sinv.customer, sinv.customer_address)
        currency_id = _get_default_currency_id(client, sinv.currency or "RSD")
        rows, exemption_notes = _build_invoice_rows(client, sinv, currency_id)

        advance_refs = []
        for adv in sinv.get("advances") or []:
            if adv.reference_type == "Payment Entry":
                mm_adv_id = frappe.db.get_value(
                    "Payment Entry", adv.reference_name, "custom_minimax_advance_id"
                )
                if mm_adv_id and str(mm_adv_id).isdigit():
                    advance_refs.append({
                        "AdvanceInvoice": {"ID": int(mm_adv_id)},
                        "Amount": flt(adv.allocated_amount),
                    })

        datum_prometa = getattr(sinv, "custom_datum_prometa", None) or sinv.posting_date
        is_advance = bool(getattr(sinv, "custom_is_advance_invoice", 0))
        notes_parts = [f"ERPNext: {sinv.name}"]
        if getattr(sinv, "is_return", 0) and getattr(sinv, "return_against", None):
            orig_mm_num = frappe.db.get_value(
                "Sales Invoice", sinv.return_against, "custom_minimax_doc_number"
            ) or sinv.return_against
            notes_parts.append(f"Knjižno odobrenje za račun: {orig_mm_num}")
        notes_parts.extend(exemption_notes)

        payload = {
            "Customer": {"ID": customer_id},
            "DateIssued": str(sinv.posting_date),
            "DateTransaction": str(datum_prometa),
            "DateDue": str(sinv.due_date or sinv.posting_date),
            "Currency": {"ID": currency_id},
            "ExchangeRate": flt(sinv.conversion_rate or 1.0),
            "InvoiceType": "A" if is_advance else "R",
            "Status": "O",
            "Notes": "\n".join(notes_parts),
            "IssuedInvoiceRows": rows,
        }
        if advance_refs:
            payload["AdvanceInvoices"] = advance_refs

        status, mm_id = _upsert_minimax_issued_invoice(client, payload, existing_id, do_update)

        sinv.db_set({
            "minimax_invoice_id": mm_id,
            "minimax_sync_status": "Sinhronizovano",
            "minimax_sync_error": "",
        }, update_modified=False)
        frappe.db.commit()
        return {"status": status, "minimax_invoice_id": mm_id}
    except Exception as exc:
        sinv.db_set({
            "minimax_sync_status": "Greška",
            "minimax_sync_error": str(exc)[:1000],
        }, update_modified=False)
        frappe.db.commit()
        raise
    finally:
        try:
            lock.release()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 3. СПРАВОЧНИКИ И РУЧНЫЕ УТИЛИТЫ
# ---------------------------------------------------------------------------

@frappe.whitelist()
def get_minimax_vat_rates():
    """Возвращает актуальный список ставок PDV из Minimax для настройки таблицы маппинга."""
    frappe.has_permission("Minimax Settings", "read", throw=True)
    client = MinimaxClient()
    res = client.request("GET", "vatrates")
    rows = res.get("Rows") or []
    return [
        {
            "VatRateId": r.get("VatRateId"),
            "Code": r.get("Code"),
            "Name": r.get("Name"),
            "Percent": r.get("Percent"),
        }
        for r in rows
    ]


@frappe.whitelist()
def pull_received_invoices(date_from: str = None):
    frappe.has_permission("Purchase Invoice", "create", throw=True)
    if not frappe.db.get_single_value("Minimax Settings", "enabled"):
        return {"status": "disabled"}

    company = frappe.db.get_single_value("Minimax Settings", "company")
    if not company:
        frappe.throw("Не выбрана компания в Minimax Settings.")

    client = MinimaxClient()
    params = {"PageSize": 50}
    if date_from:
        params["DateFrom"] = date_from

    res = client.request("GET", "receivedinvoices", params=params)
    imported = []

    for row in res.get("Rows") or []:
        mm_id = str(row.get("ReceivedInvoiceId"))
        if frappe.db.exists("Purchase Invoice", {"custom_minimax_received_id": mm_id}):
            continue

        sup_data = row.get("Supplier") or {}
        sup_name = sup_data.get("Name") or f"Minimax Supplier {sup_data.get('ID')}"
        supplier = frappe.db.get_value("Supplier", {"supplier_name": sup_name}, "name")

        if not supplier:
            sup_doc = frappe.get_doc({
                "doctype": "Supplier",
                "supplier_name": sup_name,
                "supplier_group": "All Supplier Groups",
                "custom_minimax_supplier_id": str(sup_data.get("ID") or ""),
            }).insert(ignore_permissions=True)
            supplier = sup_doc.name

        default_item = frappe.db.get_value("Item", {"disabled": 0}, "name")
        if not default_item:
            continue

        net_total = flt(row.get("NetAmount") or row.get("TotalAmount") or 0)
        if net_total <= 0:
            continue

        pinv = frappe.get_doc({
            "doctype": "Purchase Invoice",
            "company": company,
            "supplier": supplier,
            "bill_no": row.get("DocumentNumber") or mm_id,
            "bill_date": (row.get("DateIssued") or nowdate())[:10],
            "posting_date": (row.get("DateReceived") or row.get("DateIssued") or nowdate())[:10],
            "custom_minimax_received_id": mm_id,
            "items": [
                {
                    "item_code": default_item,
                    "qty": 1,
                    "rate": net_total,
                    "description": f"Minimax ulazni račun {row.get('DocumentNumber') or mm_id}",
                }
            ],
        })
        pinv.insert(ignore_permissions=True)
        imported.append(pinv.name)

    frappe.db.commit()
    return {"status": "ok", "imported_count": len(imported), "invoices": imported}


# ---------------------------------------------------------------------------
# 4. ОБРАТНАЯ СИНХРОНИЗАЦИЯ СТАТУСОВ И НОМЕРОВ ИЗ MINIMAX RS (SEF / Plaćanje)
# ---------------------------------------------------------------------------

MINIMAX_DOC_STATUS_MAP = {
    "O": "Nacrt (Osnutak)",
    "I": "Izdat",
    "P": "Predračun",
    "S": "Storniran",
}

MINIMAX_PAYMENT_STATUS_MAP = {
    "Osnutek": "Nacrt",
    "Placan": "Plaćeno",
    "Placano": "Plaćeno",
    "Paid": "Plaćeno",
    "Neplacan": "Neplaćeno",
    "Neplacano": "Neplaćeno",
    "NeplacanNezapadel": "Neplaćeno",
    "NeplacanZapadel": "Dospeo (neplaćeno)",
    "Unpaid": "Neplaćeno",
    "DelnoPlacan": "Delimično plaćeno",
    "DelnoPlacano": "Delimično plaćeno",
    "DelnoPlacanNezapadel": "Delimično plaćeno",
    "DelnoPlacanZapadel": "Delimično plaćeno (dospeo)",
    "PartiallyPaid": "Delimično plaćeno",
    "Zapadel": "Dospeo (neplaćeno)",
    "Overdue": "Dospeo (neplaćeno)",
}


def _extract_minimax_doc_meta(data: dict) -> dict:
    raw_status = str(data.get("Status") or "").strip()
    doc_status = MINIMAX_DOC_STATUS_MAP.get(raw_status, raw_status or "Nepoznato")

    doc_number = (
        data.get("DocumentNumber")
        or data.get("DisplayInvoiceNumber")
        or data.get("InvoiceNumber")
        or ""
    )
    if doc_number and isinstance(data.get("DocumentNumbering"), dict):
        num_str = str(doc_number).strip()
        prefix = (data["DocumentNumbering"].get("Code") or "").strip()
        if prefix and num_str.isdigit():
            doc_number = f"{prefix}-{num_str}"
        else:
            doc_number = num_str
    elif doc_number:
        num_str = str(doc_number).strip()
        year = data.get("Year")
        doc_number = f"{year}-{num_str}" if (year and num_str.isdigit()) else num_str
    else:
        doc_number = ""

    raw_sef = (
        data.get("EInvoiceStatus")
        or data.get("SefStatus")
        or data.get("ElectronicInvoiceStatus")
        or ""
    )
    if isinstance(raw_sef, dict):
        sef_status = raw_sef.get("Name") or raw_sef.get("Code") or ""
    else:
        sef_status = str(raw_sef).strip()

    raw_pay = data.get("PaymentStatus") or ""
    if isinstance(raw_pay, dict):
        raw_pay = raw_pay.get("Name") or raw_pay.get("Code") or ""
    raw_pay = str(raw_pay).strip()
    pay_status = MINIMAX_PAYMENT_STATUS_MAP.get(raw_pay, raw_pay)

    return {
        "doc_number": doc_number,
        "doc_status": doc_status,
        "sef_status": sef_status,
        "payment_status": pay_status,
        "raw_status": raw_status,
    }


@frappe.whitelist()
def sync_sales_invoice_status(sinv_name: str):
    """Забирает из Minimax официальный номер фактуры, статус выпуска, статус SEF и оплату."""
    sinv = frappe.get_doc("Sales Invoice", sinv_name)
    sinv.check_permission("read")

    mm_id = getattr(sinv, "minimax_invoice_id", None)
    if not mm_id or not str(mm_id).isdigit():
        frappe.throw("Этот Sales Invoice ещё не синхронизирован с Minimax (нет числового ID).")

    client = MinimaxClient()
    data = client.request("GET", f"issuedinvoices/{mm_id}")
    meta = _extract_minimax_doc_meta(data)

    sinv.db_set({
        "custom_minimax_doc_number": meta["doc_number"],
        "custom_minimax_doc_status": meta["doc_status"],
        "custom_minimax_sef_status": meta["sef_status"],
        "custom_minimax_payment_status": meta["payment_status"],
    }, update_modified=False)
    frappe.db.commit()
    return meta


@frappe.whitelist()
def sync_quotation_status(qtn_name: str):
    """Забирает из Minimax официальный номер и статус Predračuna."""
    qtn = frappe.get_doc("Quotation", qtn_name)
    qtn.check_permission("read")

    mm_id = getattr(qtn, "minimax_predracun_id", None)
    if not mm_id or not str(mm_id).isdigit():
        frappe.throw("Этот Quotation ещё не синхронизирован с Minimax (нет числового ID).")

    client = MinimaxClient()
    data = client.request("GET", f"issuedinvoices/{mm_id}")
    meta = _extract_minimax_doc_meta(data)

    qtn.db_set({
        "custom_minimax_doc_number": meta["doc_number"],
        "custom_minimax_doc_status": meta["doc_status"],
    }, update_modified=False)
    frappe.db.commit()
    return meta


@frappe.whitelist()
def sync_open_invoices_status(limit: int = 30):
    """Пакетно обновляет статусы последних синхронизированных Sales Invoice (по кнопке в Minimax Settings)."""
    frappe.has_permission("Sales Invoice", "write", throw=True)
    invoices = frappe.get_all(
        "Sales Invoice",
        filters={
            "docstatus": ["<", 2],
            "minimax_invoice_id": ["is", "set"],
        },
        fields=["name", "minimax_invoice_id", "custom_minimax_payment_status"],
        order_by="modified desc",
        limit=int(limit),
    )

    updated = 0
    errors = []
    for row in invoices:
        if not str(row.minimax_invoice_id).isdigit():
            continue
        if row.custom_minimax_payment_status == "Plaćeno":
            continue
        try:
            sync_sales_invoice_status(row.name)
            updated += 1
        except Exception as exc:
            errors.append(f"{row.name}: {exc}")

    return {"status": "ok", "updated": updated, "errors": errors[:10]}


# ---------------------------------------------------------------------------
# 5. БЕЗОПАСНАЯ ОТМЕНА И УДАЛЕНИЕ ЧЕРНОВИКОВ (Cancel / Trash -> DELETE)
# ---------------------------------------------------------------------------

def _get_minimax_id_field(doctype: str) -> str:
    return "minimax_predracun_id" if doctype == "Quotation" else "minimax_invoice_id"


def _assert_draft_in_minimax(client: MinimaxClient, mm_id: str, doc_name: str):
    current = client.request("GET", f"issuedinvoices/{mm_id}", allow_not_found=True)
    if not current:
        return None
    mm_status = current.get("Status")
    if mm_status != "O":
        doc_num = current.get("DocumentNumber") or mm_id
        frappe.throw(
            f"Нельзя отменить или удалить <b>{doc_name}</b>: документ <b>{doc_num}</b> уже выпущен в Minimax RS "
            f"(статус: <b>{mm_status}</b>). Для корректировки оформите возврат (<b>Credit Note / Knjižno odobrenje</b>).",
            title="Документ заблокирован в Minimax RS",
        )
    return current


def guard_minimax_before_cancel(doc, method=None):
    """Блокирует отмену в ERPNext, если документ уже выпущен в Minimax (Status != 'O')."""
    if not frappe.db.get_single_value("Minimax Settings", "enabled"):
        return
    id_field = _get_minimax_id_field(doc.doctype)
    mm_id = str(getattr(doc, id_field, "") or "").strip()
    if not mm_id.isdigit():
        return

    client = MinimaxClient()
    _assert_draft_in_minimax(client, mm_id, doc.name)


def cleanup_minimax_draft_on_cancel(doc, method=None):
    """Удаляет черновик ('O') из Minimax при отмене (on_cancel) или удалении (on_trash) в ERPNext."""
    if not frappe.db.get_single_value("Minimax Settings", "enabled"):
        return
    id_field = _get_minimax_id_field(doc.doctype)
    mm_id = str(getattr(doc, id_field, "") or "").strip()
    if not mm_id.isdigit():
        return

    client = MinimaxClient()
    current = _assert_draft_in_minimax(client, mm_id, doc.name)
    if current:
        client.request("DELETE", f"issuedinvoices/{mm_id}", allow_not_found=True)

    if method != "on_trash":
        updates = {
            id_field: "",
            "custom_minimax_doc_status": "Obrisano u Minimax",
            "minimax_sync_status": "",
            "minimax_sync_error": "",
        }
        doc.db_set(updates, update_modified=False)
