import re
from datetime import timedelta

import frappe
from frappe.utils import cint, flt, now_datetime, nowdate
from rs_minimax_bridge.api.client import MinimaxClient
from rs_minimax_bridge.api.master_data import get_country_id, get_currency_id


def _clean_pib(val: str) -> str:
	return re.sub(r"\D", "", str(val or ""))


def _rows(data) -> list:
	if isinstance(data, dict):
		return data.get("Rows") or []
	if isinstance(data, list):
		return data
	return []


def _ensure_minimax_supplier(client: MinimaxClient, supplier_name: str) -> int:
	"""Lenja sinhronizacija dobavljaca u Minimax stranke (CustomerId)."""
	sup = frappe.get_doc("Supplier", supplier_name)
	existing = str(getattr(sup, "custom_minimax_supplier_id", "") or "").strip()
	if existing.isdigit():
		return int(existing)

	pib = _clean_pib(sup.tax_id)
	search_key = pib or sup.supplier_name
	found = _rows(client.request("GET", "customers", params={"SearchString": search_key, "PageSize": 20}, log_sync=False))
	for row in found:
		if pib and _clean_pib(row.get("TaxNumber")) == pib:
			cid = int(row["CustomerId"])
			sup.db_set("custom_minimax_supplier_id", str(cid), update_modified=False)
			return cid
		if not pib and str(row.get("Name") or "").strip().lower() == sup.supplier_name.strip().lower():
			cid = int(row["CustomerId"])
			sup.db_set("custom_minimax_supplier_id", str(cid), update_modified=False)
			return cid

	addr_name = frappe.db.get_value(
		"Dynamic Link",
		{"link_doctype": "Supplier", "link_name": supplier_name, "parenttype": "Address"},
		"parent",
	)
	addr = (
		frappe.db.get_value("Address", addr_name, ["address_line1", "pincode", "city", "country"], as_dict=True)
		if addr_name
		else None
	)
	country_id = get_country_id(client, (addr.country if addr else None) or sup.country or "Serbia")
	currency_id = get_currency_id(client, sup.default_currency or "RSD")

	payload = {
		"Name": sup.supplier_name,
		"Address": (addr.address_line1 if addr else "") or "-",
		"PostalCode": (addr.pincode if addr else "") or "11000",
		"City": (addr.city if addr else "") or "Beograd",
		"Country": {"ID": country_id},
		"TaxNumber": pib,
		"RegistrationNumber": (getattr(sup, "custom_maticni_broj", None) or "").strip(),
		"SubjectToVAT": (getattr(sup, "custom_subject_to_vat", None) or "D").strip() or "D",
		"Currency": {"ID": currency_id},
		"Usage": "D",
	}
	cid = client.create_and_get_id(
		"customers",
		payload,
		id_field="CustomerId",
		ref_doctype="Supplier",
		ref_name=sup.name,
	)
	sup.db_set("custom_minimax_supplier_id", str(cid), update_modified=False)
	return cid


def push_purchase_invoice_draft(queue_doc) -> dict:
	"""
	D3.2: Salje potvrdjen uvozni Purchase Invoice kao Nacrt (Status='O') u Minimax
	POST receivedinvoices sa DocumentReference = Purchase Invoice.name (ExternalId).
	"""
	pinv = frappe.get_doc("Purchase Invoice", queue_doc.reference_name)
	client = MinimaxClient()

	# Idempotentnost: ako vec postoji u Minimax po DocumentReference, ne pravimo duplikat
	mm_id_str = str(queue_doc.minimax_id or "").strip()
	if not mm_id_str.isdigit():
		existing = _rows(
			client.request("GET", "receivedinvoices", params={"SearchString": pinv.name, "PageSize": 20}, log_sync=False)
		)
		for row in existing:
			if str(row.get("DocumentReference") or "").strip() == pinv.name:
				mm_id_str = str(row["ReceivedInvoiceId"])
				break

	if mm_id_str.isdigit():
		queue_doc.minimax_id = mm_id_str
		queue_doc.minimax_doc_status = "Nacrt (Osnutak)"
		pinv.db_set("custom_minimax_received_id", mm_id_str, update_modified=False)
		return {"minimax_id": int(mm_id_str), "status": "existing"}

	supplier_mm_id = _ensure_minimax_supplier(client, pinv.supplier)
	currency_id = get_currency_id(client, pinv.currency or "RSD")

	payload = {
		"Status": "O",
		"Customer": {"ID": supplier_mm_id},
		"Currency": {"ID": currency_id},
		"DocumentReference": pinv.name,
		"InvoiceNumber": (pinv.bill_no or pinv.name)[:50],
		"DateIssued": str(pinv.bill_date or pinv.posting_date)[:10],
		"DateTransaction": str(pinv.posting_date)[:10],
		"DateReceived": str(pinv.posting_date)[:10],
		"DateDue": str(pinv.due_date or pinv.posting_date)[:10],
		"InvoiceAmount": flt(pinv.grand_total),
		"InvoiceAmountDomesticCurrency": flt(pinv.base_grand_total),
		"Notes": f"ERPNext import draft: {pinv.name} (bill: {pinv.bill_no or '-'})",
	}

	mm_id = client.create_and_get_id(
		"receivedinvoices",
		payload,
		id_field="ReceivedInvoiceId",
		ref_doctype="Purchase Invoice",
		ref_name=pinv.name,
	)
	queue_doc.minimax_id = str(mm_id)
	queue_doc.minimax_doc_number = pinv.bill_no or pinv.name
	queue_doc.minimax_doc_status = "Nacrt (Osnutak)"
	pinv.db_set("custom_minimax_received_id", str(mm_id), update_modified=False)
	return {"minimax_id": mm_id, "status": "created_draft"}


def enqueue_import_purchase_invoice_on_submit(doc, method=None):
	"""
	Hook on_submit za Purchase Invoice:
	Automatski salje uvozni racun (devizni != RSD, bez custom_minimax_received_id) kao Draft u Minimax.
	Domaci SEF racuni koji su dosli iz Minimax-a se nikada ne salju nazad.
	"""
	if not frappe.db.get_single_value("Minimax Settings", "enabled"):
		return
	if getattr(doc, "custom_minimax_received_id", None):
		return
	if (getattr(doc, "currency", None) or "RSD").upper() == "RSD":
		return

	from rs_minimax_bridge.api.outbox import upsert_queue_entry

	upsert_queue_entry("Purchase Invoice", doc.name, action="Push")
	frappe.enqueue(
		"rs_minimax_bridge.api.outbox.process_sync_queue",
		queue="short",
		enqueue_after_commit=True,
	)


@frappe.whitelist()
def enqueue_manual_purchase_push(pinv_name: str):
	"""Rucno slanje potvrdjenog Purchase Invoice-a kao Draft u Minimax."""
	pinv = frappe.get_doc("Purchase Invoice", pinv_name)
	pinv.check_permission("write")
	if pinv.docstatus != 1:
		frappe.throw("Purchase Invoice mora biti potvrdjen (Submitted) pre slanja u Minimax.")

	from rs_minimax_bridge.api.outbox import upsert_queue_entry

	q_name = upsert_queue_entry("Purchase Invoice", pinv.name, action="Push")
	frappe.db.commit()
	frappe.enqueue(
		"rs_minimax_bridge.api.outbox.process_sync_queue",
		queue="short",
		enqueue_after_commit=True,
	)
	return {"status": "queued", "queue_name": q_name}


def is_duplicate_purchase_invoice(mm_id: str, supplier_pib: str, bill_no: str, bill_date: str) -> bool:
	"""
	D3.3 Zastita od duplikata kreditorske evidencije (konto 4350):
	1) Provera po custom_minimax_received_id
	2) Provera po kompozitnom kljucu (PIB dobavljaca + bill_no + bill_date)
	"""
	if mm_id and frappe.db.exists("Purchase Invoice", {"custom_minimax_received_id": str(mm_id), "docstatus": ["<", 2]}):
		return True

	clean_bill = (bill_no or "").strip()
	clean_date = (bill_date or "")[:10]
	clean_pib = _clean_pib(supplier_pib)

	if not (clean_bill and clean_date):
		return False

	candidates = frappe.get_all(
		"Purchase Invoice",
		filters={"bill_no": clean_bill, "bill_date": clean_date, "docstatus": ["<", 2]},
		fields=["name", "supplier"],
	)
	if not candidates:
		return False
	if not clean_pib:
		return True

	for c in candidates:
		sup_tax_id = frappe.db.get_value("Supplier", c.supplier, "tax_id")
		if _clean_pib(sup_tax_id) == clean_pib:
			return True
	return False


def _resolve_or_create_supplier(client: MinimaxClient, cust_ref: dict) -> tuple[str, str]:
	mm_sup_id = str((cust_ref or {}).get("ID") or "").strip()
	sup_name = str((cust_ref or {}).get("Name") or "").strip()
	pib = ""

	if mm_sup_id.isdigit():
		existing = frappe.db.get_value("Supplier", {"custom_minimax_supplier_id": mm_sup_id}, ["name", "tax_id"], as_dict=True)
		if existing:
			return existing.name, _clean_pib(existing.tax_id)

		mm_cust = client.request("GET", f"customers/{mm_sup_id}", allow_not_found=True, log_sync=False) or {}
		pib = _clean_pib(mm_cust.get("TaxNumber"))
		sup_name = (mm_cust.get("Name") or sup_name or f"Minimax Supplier {mm_sup_id}").strip()

		if pib:
			by_pib = frappe.db.get_value("Supplier", {"tax_id": pib}, "name")
			if by_pib:
				frappe.db.set_value("Supplier", by_pib, "custom_minimax_supplier_id", mm_sup_id, update_modified=False)
				return by_pib, pib

	if sup_name:
		by_name = frappe.db.get_value("Supplier", {"supplier_name": sup_name}, ["name", "tax_id"], as_dict=True)
		if by_name:
			if mm_sup_id.isdigit():
				frappe.db.set_value("Supplier", by_name.name, "custom_minimax_supplier_id", mm_sup_id, update_modified=False)
			return by_name.name, pib or _clean_pib(by_name.tax_id)

	sup_group = frappe.db.get_value("Supplier Group", {}, "name") or "All Supplier Groups"
	s_doc = frappe.get_doc(
		{
			"doctype": "Supplier",
			"supplier_name": sup_name or f"Minimax Supplier {mm_sup_id}",
			"supplier_group": sup_group,
			"tax_id": pib,
			"custom_minimax_supplier_id": mm_sup_id,
		}
	)
	s_doc.insert(ignore_permissions=True)
	return s_doc.name, pib


@frappe.whitelist()
def poll_received_invoices(date_from: str = None):
	"""
	D3.3 Delta-polling ulaznih SEF racuna (GET receivedinvoices sa RecordDtModifiedFrom):
	Kreira iskljucivo Draft Purchase Invoice (docstatus=0) uz dvostruku deduplikaciju.
	"""
	settings = frappe.get_single("Minimax Settings")
	if not settings.enabled:
		return {"status": "disabled"}
	if not settings.company:
		frappe.throw("Nije izabrana kompanija u Minimax Settings.")

	client = MinimaxClient()
	now_dt = now_datetime()

	if date_from:
		since_str = f"{date_from[:10]}T00:00:00"
	elif settings.last_received_poll_at:
		since_str = (settings.last_received_poll_at - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S")
	else:
		since_str = (now_dt - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")

	res = client.request(
		"GET",
		"receivedinvoices",
		params={"RecordDtModifiedFrom": since_str, "PageSize": 100},
		log_sync=False,
	)
	rows = _rows(res)

	default_item = frappe.db.get_value("Item", {"disabled": 0, "is_purchase_item": 1}, "name") or frappe.db.get_value(
		"Item", {"disabled": 0}, "name"
	)

	imported = []
	skipped_duplicates = 0

	for row in rows:
		mm_id = str(row.get("ReceivedInvoiceId") or "").strip()
		if not mm_id.isdigit():
			continue

		# Preskacemo dokumente koji su nastali iz ERPNext-a (imaju nas DocumentReference)
		doc_ref = str(row.get("DocumentReference") or "").strip()
		if doc_ref and frappe.db.exists("Purchase Invoice", doc_ref):
			skipped_duplicates += 1
			continue

		supplier_name, supplier_pib = _resolve_or_create_supplier(client, row.get("Customer") or {})
		bill_no = str(row.get("InvoiceNumber") or row.get("DocumentReference") or mm_id).strip()
		bill_date = str(row.get("DateIssued") or row.get("DateReceived") or nowdate())[:10]
		posting_date = str(row.get("DateTransaction") or row.get("DateReceived") or bill_date)[:10]

		if is_duplicate_purchase_invoice(mm_id, supplier_pib, bill_no, bill_date):
			skipped_duplicates += 1
			continue

		amount = flt(row.get("InvoiceAmount") or row.get("InvoiceValue") or 0)
		if amount <= 0 or not default_item:
			continue

		currency = ((row.get("Currency") or {}).get("Name") or "RSD").upper()
		pinv = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": settings.company,
				"supplier": supplier_name,
				"bill_no": bill_no,
				"bill_date": bill_date,
				"posting_date": posting_date,
				"due_date": str(row.get("DateDue") or posting_date)[:10],
				"currency": currency,
				"custom_minimax_received_id": mm_id,
				"items": [
					{
						"item_code": default_item,
						"qty": 1,
						"rate": amount,
						"description": f"Minimax ulazni racun {bill_no} (ID {mm_id}) — proveriti PDV i Cost Center",
					}
				],
			}
		)
		pinv.insert(ignore_permissions=True)
		imported.append(pinv.name)

	frappe.db.set_single_value("Minimax Settings", "last_received_poll_at", now_dt)
	frappe.db.commit()

	return {
		"status": "ok",
		"fetched": len(rows),
		"imported_count": len(imported),
		"skipped_duplicates": skipped_duplicates,
		"invoices": imported,
	}
