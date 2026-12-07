from datetime import datetime, timedelta

import frappe
from frappe.desk.doctype.tag.tag import add_tag, remove_tag
from frappe.utils import add_days, cint, flt, now_datetime, nowdate
from rs_minimax_bridge.api.client import MinimaxClient
from rs_minimax_bridge.api.push import (
	extract_minimax_doc_meta,
	extract_pdf_bytes_from_response,
	save_invoice_pdf_attachment,
)

AMOUNT_TOLERANCE_RSD = 0.05
SEF_TAGS = ("SEF: Poslato", "SEF: Odobreno", "SEF: Odbijeno")
DISCREPANCY_TAG = "Neslaganje iznosa"


def _map_sef_tag(sef_status: str) -> str:
	s = (sef_status or "").strip().lower()
	if not s:
		return ""
	if any(k in s for k in ("odbij", "reject", "otkaz", "cancel", "error", "gresk")):
		return "SEF: Odbijeno"
	if any(k in s for k in ("odobr", "approv", "accept", "prihvac")):
		return "SEF: Odobreno"
	if any(k in s for k in ("poslat", "sent", "send", "new", "nov", "obrad", "sef")):
		return "SEF: Poslato"
	return "SEF: Poslato"


def _sync_sef_tags(sinv_name: str, target_tag: str):
	for tag in SEF_TAGS:
		if tag != target_tag:
			try:
				remove_tag(tag, "Sales Invoice", sinv_name)
			except Exception:
				pass
	if target_tag:
		try:
			add_tag(target_tag, "Sales Invoice", sinv_name)
		except Exception:
			pass


def _sync_discrepancy_tag(sinv_name: str, has_discrepancy: bool):
	try:
		if has_discrepancy:
			add_tag(DISCREPANCY_TAG, "Sales Invoice", sinv_name)
		else:
			remove_tag(DISCREPANCY_TAG, "Sales Invoice", sinv_name)
	except Exception:
		pass


def _has_minimax_pdf(sinv_name: str) -> bool:
	return bool(
		frappe.db.exists(
			"File",
			{
				"attached_to_doctype": "Sales Invoice",
				"attached_to_name": sinv_name,
				"file_name": ["like", "Minimax_Racun_%.pdf"],
			},
		)
	)


def _apply_invoice_update(client: MinimaxClient, queue_doc, inv_data: dict) -> dict:
	"""Azurira ERPNext Sales Invoice i Minimax Sync Queue na osnovu svezeg Minimax JSON-a."""
	sinv_name = queue_doc.reference_name
	sinv_meta = frappe.db.get_value(
		"Sales Invoice", sinv_name, ["grand_total", "docstatus", "currency"], as_dict=True
	)
	if not sinv_meta:
		return {"status": "missing_in_erp"}

	meta = extract_minimax_doc_meta(inv_data)

	# 1. Azuriranje samo minimalnih read-only polja na Sales Invoice (bez kreiranja Payment Entry!)
	updates = {}
	if meta["doc_number"]:
		updates["custom_minimax_doc_number"] = meta["doc_number"]
	if meta["payment_status"]:
		updates["custom_minimax_payment_status"] = meta["payment_status"]
	if updates:
		frappe.db.set_value("Sales Invoice", sinv_name, updates, update_modified=False)

	# 2. SEF tagovi (bez dodavanja VARCHAR kolona u MariaDB)
	sef_tag = _map_sef_tag(meta["sef_status"])
	if sef_tag:
		_sync_sef_tags(sinv_name, sef_tag)

	# 3. Kontrola razlike iznosa > 0.05 RSD (samo za izdate racune, jer nacrt ima InvoiceValue = 0)
	discrepancy = False
	if meta["raw_status"] == "I" and meta["total_amount"] > 0:
		diff = abs(flt(meta["total_amount"]) - flt(sinv_meta.grand_total))
		if diff > AMOUNT_TOLERANCE_RSD:
			discrepancy = True
			frappe.log_error(
				f"Neslaganje iznosa za {sinv_name} (Minimax ID {queue_doc.minimax_id}): "
				f"ERPNext={sinv_meta.grand_total}, Minimax={meta['total_amount']}, diff={diff:.2f}",
				"Minimax Amount Discrepancy",
			)
	_sync_discrepancy_tag(sinv_name, discrepancy)

	# 4. Jednokratno preuzimanje PDF-a sa QR kodom ako je racun Izdat i PDF jos nije prilozen
	if meta["raw_status"] == "I" and not _has_minimax_pdf(sinv_name):
		mm_id = int(queue_doc.minimax_id)
		pdf_bytes = extract_pdf_bytes_from_response(client, mm_id, None, inv_data)
		if pdf_bytes:
			save_invoice_pdf_attachment(sinv_name, pdf_bytes, meta["doc_number"])

	# 5. Azuriranje registra u Minimax Sync Queue
	queue_updates = {
		"minimax_doc_status": meta["doc_status"],
		"row_version": meta["row_version"],
		"gov_service_type": "SEF",
	}
	if meta["doc_number"]:
		queue_updates["minimax_doc_number"] = meta["doc_number"]
	if meta["sef_status"]:
		queue_updates["gov_status"] = meta["sef_status"]
	if meta["sef_id"]:
		queue_updates["gov_doc_id"] = meta["sef_id"]
	frappe.db.set_value("Minimax Sync Queue", queue_doc.name, queue_updates, update_modified=False)

	return {
		"status": "updated",
		"doc_number": meta["doc_number"],
		"doc_status": meta["doc_status"],
		"sef_status": meta["sef_status"],
		"sef_tag": sef_tag,
		"payment_status": meta["payment_status"],
		"discrepancy": discrepancy,
	}


def _find_or_create_customer_from_minimax(inv_data: dict) -> str:
	cust_ref = inv_data.get("Customer") or {}
	mm_cust_id = str(cust_ref.get("ID") or "").strip()
	if mm_cust_id:
		existing = frappe.db.get_value("Customer", {"custom_minimax_customer_id": mm_cust_id}, "name")
		if existing:
			return existing

	cust_name = (inv_data.get("AddresseeName") or cust_ref.get("Name") or f"Minimax Customer {mm_cust_id}").strip()
	existing_by_name = frappe.db.get_value("Customer", {"customer_name": cust_name}, "name")
	if existing_by_name:
		if mm_cust_id:
			frappe.db.set_value("Customer", existing_by_name, "custom_minimax_customer_id", mm_cust_id, update_modified=False)
		return existing_by_name

	c = frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": cust_name,
			"customer_type": "Company",
			"custom_minimax_customer_id": mm_cust_id,
		}
	)
	c.insert(ignore_permissions=True)
	return c.name


def _import_failover_invoice(client: MinimaxClient, mm_id: int, summary_row: dict):
	"""
	Failover Reverse Sync:
	Ako je tokom pada VPS-a izdat racun direktno u Minimax UI (bez DocumentReference/ExternalId),
	automatski kreira odgovarajuci Sales Invoice u ERPNext-u i registruje vezu u Minimax Sync Queue.
	"""
	company = frappe.db.get_single_value("Minimax Settings", "company")
	if not company:
		return None

	full_inv = client.request("GET", f"issuedinvoices/{mm_id}", log_sync=False)
	if not full_inv or full_inv.get("Status") != "I":
		return None
	if (full_inv.get("DocumentReference") or "").strip():
		return None

	customer = _find_or_create_customer_from_minimax(full_inv)
	meta = extract_minimax_doc_meta(full_inv)

	fallback_item = frappe.db.get_value("Item", {"disabled": 0, "is_sales_item": 1}, "name")
	items_payload = []
	for row in full_inv.get("IssuedInvoiceRows") or []:
		item_ref = row.get("Item") or {}
		mm_item_id = str(item_ref.get("ID") or "").strip()
		item_code = None
		if mm_item_id:
			item_code = frappe.db.get_value("Item", {"custom_minimax_item_id": mm_item_id}, "name")
		if not item_code and row.get("ItemCode"):
			item_code = frappe.db.get_value("Item", {"item_code": row.get("ItemCode")}, "name")
		item_code = item_code or fallback_item
		if not item_code:
			continue
		items_payload.append(
			{
				"item_code": item_code,
				"item_name": (row.get("ItemName") or item_code)[:140],
				"qty": flt(row.get("Quantity") or 1.0),
				"rate": flt(row.get("Price") or 0.0),
				"description": row.get("Description") or row.get("ItemName") or f"Minimax failover {mm_id}",
			}
		)

	if not items_payload:
		return None

	currency = ((full_inv.get("Currency") or {}).get("Name") or "RSD").upper()
	posting_date = str(full_inv.get("DateIssued") or nowdate())[:10]
	datum_prometa = str(full_inv.get("DateTransaction") or posting_date)[:10]
	due_date = str(full_inv.get("DateDue") or posting_date)[:10]

	sinv = frappe.get_doc(
		{
			"doctype": "Sales Invoice",
			"company": company,
			"customer": customer,
			"posting_date": posting_date,
			"set_posting_time": 1,
			"custom_datum_prometa": datum_prometa,
			"due_date": due_date,
			"currency": currency,
			"conversion_rate": flt(full_inv.get("ExchangeRate") or 1.0),
			"update_stock": 0,
			"custom_minimax_doc_number": meta["doc_number"],
			"custom_minimax_payment_status": meta["payment_status"],
			"items": items_payload,
		}
	)
	sinv.flags.from_minimax_failover = True
	sinv.insert(ignore_permissions=True)

	# Registrujemo u Minimax Sync Queue odmah kako se ne bi ponovo importovao
	q = frappe.get_doc(
		{
			"doctype": "Minimax Sync Queue",
			"reference_doctype": "Sales Invoice",
			"reference_name": sinv.name,
			"action": "Push",
			"status": "Done",
			"minimax_id": str(mm_id),
			"minimax_doc_number": meta["doc_number"],
			"minimax_doc_status": meta["doc_status"],
			"row_version": meta["row_version"],
			"gov_service_type": "SEF",
			"gov_status": meta["sef_status"],
			"gov_doc_id": meta["sef_id"],
		}
	)
	q.insert(ignore_permissions=True)

	try:
		add_tag("Failover: Minimax", "Sales Invoice", sinv.name)
	except Exception:
		pass

	# Pokusavamo cist Submit; ako fali poreski sablon ili iznos odstupa, ostaje Draft uz tag za proveru
	if abs(flt(sinv.grand_total) - flt(meta["total_amount"])) <= AMOUNT_TOLERANCE_RSD:
		try:
			sinv.submit()
		except Exception:
			try:
				add_tag("Failover: Provera", "Sales Invoice", sinv.name)
			except Exception:
				pass
	else:
		try:
			add_tag("Failover: Provera", "Sales Invoice", sinv.name)
		except Exception:
			pass

	pdf_bytes = extract_pdf_bytes_from_response(client, mm_id, None, full_inv)
	if pdf_bytes:
		save_invoice_pdf_attachment(sinv.name, pdf_bytes, meta["doc_number"])

	return sinv.name


@frappe.whitelist()
def sync_single_invoice_status(sinv_name: str):
	"""Rucno osvezavanje statusa jednog Sales Invoice-a iz Minimax RS."""
	sinv = frappe.get_doc("Sales Invoice", sinv_name)
	sinv.check_permission("read")

	q_name = frappe.db.get_value(
		"Minimax Sync Queue",
		{"reference_doctype": "Sales Invoice", "reference_name": sinv_name},
		"name",
	)
	if not q_name:
		frappe.throw("Ovaj racun jos nije sinhronizovan sa Minimax RS.")

	q = frappe.get_doc("Minimax Sync Queue", q_name)
	if not str(q.minimax_id or "").isdigit():
		frappe.throw("U Minimax Sync Queue nedostaje Minimax ID za ovaj racun.")

	client = MinimaxClient()
	inv_data = client.request("GET", f"issuedinvoices/{q.minimax_id}", allow_not_found=True, log_sync=False)
	if not inv_data:
		frappe.db.set_value("Minimax Sync Queue", q.name, "minimax_doc_status", "Obrisano u Minimax", update_modified=False)
		frappe.db.commit()
		return {"status": "not_found"}

	result = _apply_invoice_update(client, q, inv_data)
	frappe.db.commit()
	return result


@frappe.whitelist()
def poll_issued_invoices(enable_failover: int = 1):
	"""
	Delta-polling (RecordDtModifiedFrom):
	Za 1-2 API poziva azurira sve izmenjene racune (SEF tagovi, status placanja, razlika >0.05 RSD, PDF)
	i hvata Failover racune izdate direktno u Minimax UI bez ExternalId.
	"""
	settings = frappe.get_single("Minimax Settings")
	if not settings.enabled:
		return {"status": "disabled"}

	client = MinimaxClient()
	now_dt = now_datetime()

	if settings.last_issued_poll_at:
		since_dt = settings.last_issued_poll_at - timedelta(minutes=5)
	else:
		since_dt = now_dt - timedelta(days=7)

	params = {
		"RecordDtModifiedFrom": since_dt.strftime("%Y-%m-%dT%H:%M:%S"),
		"PageSize": 100,
	}
	res = client.request("GET", "issuedinvoices", params=params, log_sync=False)
	rows = (res or {}).get("Rows") or []

	updated = 0
	failover_created = []

	for row in rows:
		mm_id = str(row.get("IssuedInvoiceId") or "").strip()
		if not mm_id.isdigit():
			continue

		q_name = frappe.db.get_value(
			"Minimax Sync Queue",
			{"reference_doctype": "Sales Invoice", "minimax_id": mm_id},
			"name",
		)
		if not q_name:
			doc_ref = str(row.get("DocumentReference") or "").strip()
			if doc_ref and frappe.db.exists("Sales Invoice", doc_ref):
				q_name = frappe.db.get_value(
					"Minimax Sync Queue",
					{"reference_doctype": "Sales Invoice", "reference_name": doc_ref},
					"name",
				)
				if q_name:
					frappe.db.set_value("Minimax Sync Queue", q_name, "minimax_id", mm_id, update_modified=False)

		if q_name:
			q = frappe.get_doc("Minimax Sync Queue", q_name)
			_apply_invoice_update(client, q, row)
			updated += 1
		elif cint(enable_failover) and row.get("Status") == "I" and not (row.get("DocumentReference") or "").strip():
			created = _import_failover_invoice(client, int(mm_id), row)
			if created:
				failover_created.append(created)

	frappe.db.set_single_value("Minimax Settings", "last_issued_poll_at", now_dt)
	frappe.db.commit()

	return {
		"status": "ok",
		"fetched": len(rows),
		"updated": updated,
		"failover_created": failover_created,
	}


def cleanup_old_sync_logs(days: int = 90):
	"""Dnevno ciscenje starih uspesnih zapisa iz Minimax Sync Log-a (zastita velicine baze i bekapa)."""
	cutoff = add_days(nowdate(), -cint(days))
	frappe.db.sql(
		"""
		DELETE FROM `tabMinimax Sync Log`
		WHERE status = 'Success' AND creation < %s
		""",
		(cutoff,),
	)
	frappe.db.commit()
