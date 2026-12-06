import base64
import re

import frappe
from frappe.utils import cint, flt
from rs_minimax_bridge.api.client import MinimaxClient
from rs_minimax_bridge.api.master_data import (
	ensure_minimax_customer,
	ensure_minimax_item,
	find_customer_address,
	get_country_id,
	get_currency_id,
	get_uom_map,
	resolve_minimax_uom,
)

DOC_STATUS_MAP = {
	"O": "Nacrt (Osnutak)",
	"I": "Izdat",
	"P": "Predracun",
	"S": "Storniran",
}

PAYMENT_STATUS_MAP = {
	"Osnutek": "Nacrt",
	"Placan": "Placeno",
	"Placano": "Placeno",
	"Paid": "Placeno",
	"Neplacan": "Neplaceno",
	"Neplacano": "Neplaceno",
	"NeplacanNezapadel": "Neplaceno",
	"NeplacanZapadel": "Dospeo (neplaceno)",
	"Unpaid": "Neplaceno",
	"DelnoPlacan": "Delimicno placeno",
	"DelnoPlacano": "Delimicno placeno",
	"DelnoPlacanNezapadel": "Delimicno placeno",
	"DelnoPlacanZapadel": "Delimicno placeno (dospeo)",
	"PartiallyPaid": "Delimicno placeno",
	"Zapadel": "Dospeo (neplaceno)",
	"Overdue": "Dospeo (neplaceno)",
	"Avans": "Avans",
}


def extract_minimax_doc_meta(data: dict) -> dict:
	"""Izvlaci zvanicni broj, status dokumenta, SEF status, status placanja i iznos iz Minimax JSON-a."""
	raw_status = str(data.get("Status") or "").strip()
	doc_status = DOC_STATUS_MAP.get(raw_status, raw_status or "Nepoznato")

	num = (
		data.get("DocumentNumber")
		or data.get("DisplayInvoiceNumber")
		or data.get("InvoiceNumber")
		or ""
	)
	num_str = str(num).strip()
	if num_str:
		if isinstance(data.get("DocumentNumbering"), dict):
			prefix = (data["DocumentNumbering"].get("Code") or "").strip()
			doc_number = f"{prefix}-{num_str}" if (prefix and num_str.isdigit()) else num_str
		else:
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
		sef_status = str(raw_sef.get("Name") or raw_sef.get("Code") or "").strip()
	else:
		sef_status = str(raw_sef).strip()

	sef_id = str(data.get("SefId") or data.get("EInvoiceId") or "").strip()

	raw_pay = data.get("PaymentStatus") or ""
	if isinstance(raw_pay, dict):
		raw_pay = raw_pay.get("Name") or raw_pay.get("Code") or ""
	raw_pay = str(raw_pay).strip()
	pay_status = PAYMENT_STATUS_MAP.get(raw_pay, raw_pay)

	total_amount = flt(data.get("InvoiceValue") or data.get("TotalAmount") or 0)

	return {
		"raw_status": raw_status,
		"doc_status": doc_status,
		"doc_number": doc_number,
		"sef_status": sef_status,
		"sef_id": sef_id,
		"payment_status": pay_status,
		"row_version": str(data.get("RowVersion") or ""),
		"total_amount": total_amount,
		"document_reference": str(data.get("DocumentReference") or "").strip(),
	}


def _get_pdv_mappings() -> dict:
	settings = frappe.get_single("Minimax Settings")
	pdv_map = {}
	for row in settings.get("tax_mappings") or []:
		key = (getattr(row, "erpnext_tax_template", None) or "").strip().lower()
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
			pdv_map[key] = {"vat_rate_id": int(vid), "reason_code": reason_code, "note": note}
	return pdv_map


def extract_erpnext_item_tax_pct(doc, item) -> float:
	"""Poreski neutralno cita stvarnu stopu PDV iz ERPNext obracuna bez nagadjanja po nazivu sablona."""
	taxes = doc.get("taxes") or []
	if not taxes:
		return 0.0

	total_pct = 0.0
	matched_detail = False
	net_amount = flt(getattr(item, "net_amount", None)) or flt(getattr(item, "amount", 0))
	keys = [k for k in (getattr(item, "item_code", None), getattr(item, "item_name", None)) if k]

	for tax in taxes:
		detail_raw = getattr(tax, "item_wise_tax_detail", None)
		if detail_raw:
			detail = frappe.parse_json(detail_raw) if isinstance(detail_raw, str) else detail_raw
			if isinstance(detail, dict):
				for k in keys:
					if k in detail and isinstance(detail[k], (list, tuple)) and len(detail[k]) >= 2:
						matched_detail = True
						rate_val = flt(detail[k][0])
						amt_val = flt(detail[k][1])
						if rate_val > 0:
							total_pct += rate_val
						elif amt_val != 0 and net_amount != 0:
							total_pct += (amt_val / net_amount) * 100.0
						break
				continue

		if getattr(tax, "charge_type", None) == "On Net Total":
			total_pct += flt(getattr(tax, "rate", 0))

	if not matched_detail and total_pct == 0.0:
		doc_net = flt(getattr(doc, "net_total", 0))
		doc_tax = flt(getattr(doc, "total_taxes_and_charges", 0))
		if doc_net and doc_tax:
			total_pct = (doc_tax / doc_net) * 100.0

	return round(flt(total_pct), 2)


def is_standard_rsd_invoice(sinv) -> bool:
	"""
	Dvobrzinski klasifikator:
	True  -> Tipski domaci B2B racun u RSD sa 20%/10% PDV (ide odmah u Izdat + PDF, bez SEF).
	False -> Slozeni racun (EUR/USD, 0% izvoz/oslobodjenje, B2G sa JBKJS, povrat, avans) -> Nacrt ("O").
	"""
	if not cint(frappe.db.get_single_value("Minimax Settings", "auto_issue_standard_rsd")):
		return False
	if (getattr(sinv, "currency", None) or "RSD").upper() != "RSD":
		return False
	if cint(getattr(sinv, "is_return", 0)):
		return False
	if cint(getattr(sinv, "custom_is_advance_invoice", 0)):
		return False

	cust_jbkjs = frappe.db.get_value("Customer", sinv.customer, "custom_jbkjs")
	if (cust_jbkjs or "").strip():
		return False

	addr = find_customer_address(
		sinv.customer,
		frappe.db.get_value("Customer", sinv.customer, "customer_primary_address"),
		getattr(sinv, "customer_address", None),
	)
	country = ((addr.country if addr else None) or "Serbia").strip().lower()
	if country not in ("", "rs", "serbia", "srbija", "republika srbija", "republic of serbia"):
		return False

	items = sinv.get("items") or []
	if not items:
		return False

	for item in items:
		pct = extract_erpnext_item_tax_pct(sinv, item)
		if pct not in (20.0, 10.0):
			return False

	return True


def _resolve_vat_rate_for_row(client: MinimaxClient, doc, item, pdv_map: dict) -> tuple:
	rates = (client.request_cached("vatrates") or {}).get("Rows") or []
	if not rates:
		frappe.throw("Nije moguce preuzeti spisak PDV stopa (vatrates) iz Minimax RS.")

	pct_by_id = {
		int(r["VatRateId"]): flt(r["Percent"])
		for r in rates
		if r.get("VatRateId") is not None and r.get("Percent") is not None
	}

	for tpl in (getattr(item, "item_tax_template", None), getattr(doc, "taxes_and_charges", None)):
		key = (tpl or "").strip().lower()
		if key and key in pdv_map:
			vid = pdv_map[key]["vat_rate_id"]
			if vid in pct_by_id:
				return vid, pct_by_id[vid], pdv_map[key]["note"], pdv_map[key]["reason_code"]

	target_pct = extract_erpnext_item_tax_pct(doc, item)
	if target_pct == 0.0:
		for preferred_code in ("O", "N", "R"):
			for r in rates:
				if flt(r.get("Percent")) == 0.0 and str(r.get("Code") or "").upper() == preferred_code:
					return int(r["VatRateId"]), 0.0, "", ""

	for r in rates:
		if abs(flt(r.get("Percent")) - target_pct) <= 0.05:
			return int(r["VatRateId"]), flt(r.get("Percent")), "", ""

	available = ", ".join(f"{r.get('Code')}={r.get('Percent')}%" for r in rates)
	frappe.throw(
		f"ERPNext je obracunao stopu PDV {target_pct}%, ali u Minimax vatrates ta stopa ne postoji "
		f"(dostupne: {available}). Podesite mapiranje u Minimax Settings."
	)


def _resolve_line_price_and_discount(doc, item) -> tuple:
	qty = flt(item.qty) or 1.0
	has_doc_discount = abs(flt(getattr(doc, "discount_amount", 0))) > 0 or flt(
		getattr(doc, "additional_discount_percentage", 0)
	) > 0
	if has_doc_discount:
		effective_price = flt(item.net_amount) / qty
		return round(abs(effective_price), 4), 0.0

	disc_pct = flt(getattr(item, "discount_percentage", 0))
	if disc_pct > 0 and flt(getattr(item, "price_list_rate", 0)) > 0:
		return round(flt(item.price_list_rate), 4), round(disc_pct, 4)

	return round(flt(item.rate), 4), 0.0


def build_issued_invoice_payload(client: MinimaxClient, sinv) -> dict:
	"""Gradi validan Minimax IssuedInvoice JSON (Status='O', bez zakucanih ID-jeva)."""
	settings = client.settings
	pdv_map = _get_pdv_mappings()
	uom_map = get_uom_map()

	currency_id = get_currency_id(client, sinv.currency or "RSD")
	customer_id = ensure_minimax_customer(client, sinv.customer, getattr(sinv, "customer_address", None))

	cust = frappe.db.get_value(
		"Customer",
		sinv.customer,
		["customer_name", "customer_primary_address", "custom_jbkjs"],
		as_dict=True,
	)
	addr = find_customer_address(
		sinv.customer,
		cust.customer_primary_address if cust else None,
		getattr(sinv, "customer_address", None),
	)
	country_id = get_country_id(client, (addr.country if addr else None) or "Serbia")

	rows = []
	exemption_notes = []
	for idx, item in enumerate(sinv.items, start=1):
		vat_rate_id, vat_pct, sef_note, reason_code = _resolve_vat_rate_for_row(client, sinv, item, pdv_map)
		if sef_note and sef_note not in exemption_notes:
			exemption_notes.append(sef_note)

		item_id = ensure_minimax_item(client, item.item_code, vat_rate_id, currency_id, uom_map)
		price, disc_pct = _resolve_line_price_and_discount(sinv, item)
		price_with_vat = round(price * (1.0 + vat_pct / 100.0), 4)

		row_data = {
			"RowNumber": idx,
			"Item": {"ID": item_id},
			"ItemName": (item.item_name or item.item_code)[:250],
			"Description": (item.description or "")[:500] if item.description and item.description != item.item_name else "",
			"Quantity": flt(item.qty),
			"UnitOfMeasurement": resolve_minimax_uom(item.uom or item.stock_uom, uom_map),
			"Price": price,
			"PriceWithVAT": price_with_vat,
			"VATPercent": vat_pct,
			"DiscountPercent": disc_pct,
			"VatRate": {"ID": vat_rate_id},
		}
		if vat_pct > 0:
			row_data["VatAccountingType"] = "3.2"
		elif reason_code:
			row_data["TaxExemptionReasonCode"] = reason_code

		rows.append(row_data)

	datum_prometa = getattr(sinv, "custom_datum_prometa", None) or sinv.posting_date
	is_advance = bool(cint(getattr(sinv, "custom_is_advance_invoice", 0)))

	notes_parts = []
	if cint(getattr(sinv, "is_return", 0)) and getattr(sinv, "return_against", None):
		orig_num = (
			frappe.db.get_value("Sales Invoice", sinv.return_against, "custom_minimax_doc_number")
			or sinv.return_against
		)
		notes_parts.append(f"Knjizno odobrenje za racun: {orig_num}")
	notes_parts.extend(exemption_notes)

	payload = {
		"InvoiceType": "A" if is_advance else "R",
		"Status": "O",
		"Customer": {"ID": customer_id},
		"DateIssued": str(sinv.posting_date)[:10],
		"DateTransaction": str(datum_prometa)[:10],
		"DateDue": str(sinv.due_date or sinv.posting_date)[:10],
		"Currency": {"ID": currency_id},
		"ExchangeRate": 1.0 if (sinv.currency or "RSD").upper() == "RSD" else flt(sinv.conversion_rate or 1.0),
		"PricesOnInvoice": "N",
		"RecurringInvoice": "N",
		"DocumentReference": sinv.name,
		"CustomerPoNumber": (getattr(sinv, "po_no", None) or "").strip(),
		"ForwardToCRF": "D" if (cust and (cust.custom_jbkjs or "").strip()) else "N",
		"AddresseeName": (cust.customer_name if cust else sinv.customer_name) or sinv.customer,
		"AddresseeAddress": (addr.address_line1 if addr else "") or "",
		"AddresseePostalCode": (addr.pincode if addr else "") or "",
		"AddresseeCity": (addr.city if addr else "") or "",
		"AddresseeCountry": {"ID": country_id},
		"IssuedInvoiceRows": rows,
	}

	if notes_parts:
		payload["Notes"] = "\n".join(notes_parts)[:1000]
	if settings.default_document_numbering_id and str(settings.default_document_numbering_id).isdigit():
		payload["DocumentNumbering"] = {"ID": int(settings.default_document_numbering_id)}
	if settings.default_invoice_report_template_id and str(settings.default_invoice_report_template_id).isdigit():
		payload["IssuedInvoiceReportTemplate"] = {"ID": int(settings.default_invoice_report_template_id)}
	if settings.default_delivery_note_template_id and str(settings.default_delivery_note_template_id).isdigit():
		payload["DeliveryNoteReportTemplate"] = {"ID": int(settings.default_delivery_note_template_id)}

	advance_refs = []
	for adv in getattr(sinv, "advances", None) or []:
		if adv.reference_type == "Payment Entry" and adv.reference_name:
			mm_adv_id = frappe.db.get_value("Payment Entry", adv.reference_name, "custom_minimax_advance_id")
			if mm_adv_id and str(mm_adv_id).isdigit():
				advance_refs.append({"AdvanceInvoice": {"ID": int(mm_adv_id)}, "Amount": flt(adv.allocated_amount)})
	if advance_refs:
		payload["AdvanceInvoices"] = advance_refs

	return payload


def _find_existing_by_reference(client: MinimaxClient, reference_name: str):
	"""Idempotentna pretraga u Minimax-u po DocumentReference (sprecava duplikate posle timeout-a)."""
	res = client.request("GET", "issuedinvoices", params={"SearchString": reference_name, "PageSize": 20}, log_sync=False)
	for row in (res or {}).get("Rows") or []:
		if str(row.get("DocumentReference") or "").strip() == reference_name:
			return int(row["IssuedInvoiceId"])
	return None


def save_invoice_pdf_attachment(sinv_name: str, pdf_bytes: bytes, doc_number: str = "") -> str:
	"""Cuva Minimax PDF sa QR kodom u Attachments ERPNext-a (jednom, bez duplikata)."""
	if not pdf_bytes:
		return ""
	safe_num = re.sub(r"[^A-Za-z0-9_-]", "_", (doc_number or sinv_name))
	file_name = f"Minimax_Racun_{safe_num}.pdf"

	existing = frappe.db.exists(
		"File",
		{"attached_to_doctype": "Sales Invoice", "attached_to_name": sinv_name, "file_name": file_name},
	)
	if existing:
		return existing

	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"attached_to_doctype": "Sales Invoice",
			"attached_to_name": sinv_name,
			"content": pdf_bytes,
			"is_private": 1,
		}
	)
	file_doc.save(ignore_permissions=True)
	return file_doc.name


def _decode_pdf_payload(obj) -> bytes:
	if isinstance(obj, bytes) and obj.startswith(b"%PDF"):
		return obj
	if not isinstance(obj, dict):
		return b""
	for key in ("AttachmentData", "Data", "FileData"):
		val = obj.get(key)
		if isinstance(val, str) and val.strip():
			raw = base64.b64decode(val)
			if raw:
				return raw
	for nested in ("Attachment", "Data"):
		if isinstance(obj.get(nested), dict):
			raw = _decode_pdf_payload(obj[nested])
			if raw:
				return raw
	return b""


def extract_pdf_bytes_from_response(client: MinimaxClient, mm_id: int, action_resp, inv_data: dict = None) -> bytes:
	"""Izvlaci PDF bajtove iz odgovora issueAndGeneratepdf/generatepdf ili iz attachments/{ID}."""
	raw = _decode_pdf_payload(action_resp)
	if raw:
		return raw

	if inv_data is None:
		inv_data = client.request("GET", f"issuedinvoices/{mm_id}", log_sync=False)

	att = (inv_data or {}).get("InvoiceAttachment")
	if isinstance(att, dict) and att.get("ID"):
		att_id = att["ID"]
		try:
			att_json = client.request("GET", f"attachments/{att_id}", log_sync=False)
			raw = _decode_pdf_payload(att_json)
			if raw:
				return raw
		except Exception:
			pass
		try:
			att_bin = client.request("GET", f"attachments/{att_id}", expect_binary=True, log_sync=False)
			if isinstance(att_bin, bytes) and att_bin.startswith(b"%PDF"):
				return att_bin
		except Exception:
			pass

	try:
		gen_resp = client.custom_action(
			f"issuedinvoices/{mm_id}",
			"generatepdf",
			row_version=(inv_data or {}).get("RowVersion"),
			ref_doctype="Sales Invoice",
			ref_name=(inv_data or {}).get("DocumentReference") or str(mm_id),
		)
		raw = _decode_pdf_payload(gen_resp)
		if raw:
			return raw
	except Exception:
		pass

	return b""


def push_sales_invoice_item(queue_doc) -> dict:
	"""Izvrsava slanje (i opcionalno izdavanje + PDF) za jednu stavku iz Minimax Sync Queue."""
	sinv = frappe.get_doc("Sales Invoice", queue_doc.reference_name)
	client = MinimaxClient()
	payload = build_issued_invoice_payload(client, sinv)

	mm_id_str = str(queue_doc.minimax_id or "").strip()
	mm_id = int(mm_id_str) if mm_id_str.isdigit() else _find_existing_by_reference(client, sinv.name)

	if not mm_id:
		mm_id = client.create_and_get_id(
			"issuedinvoices",
			payload,
			id_field="IssuedInvoiceId",
			ref_doctype="Sales Invoice",
			ref_name=sinv.name,
		)
	else:
		current = client.request("GET", f"issuedinvoices/{mm_id}", log_sync=False)
		if current.get("Status") == "O":
			put_payload = dict(current)
			put_payload.update(payload)
			put_payload["IssuedInvoiceId"] = mm_id
			put_payload["RowVersion"] = current.get("RowVersion")
			put_payload.pop("IssuedInvoicePaymentMethods", None)
			client.request(
				"PUT",
				f"issuedinvoices/{mm_id}",
				json_data=put_payload,
				ref_doctype="Sales Invoice",
				ref_name=sinv.name,
			)

	fresh = client.request("GET", f"issuedinvoices/{mm_id}", log_sync=False)
	action_resp = None

	# Dvobrzinski rezim: tipski RSD racun -> Izdat + PDF (bez slanja na SEF)
	if queue_doc.action == "IssueAndPDF" and fresh.get("Status") == "O":
		action_resp = client.custom_action(
			f"issuedinvoices/{mm_id}",
			"issueAndGeneratepdf",
			row_version=fresh.get("RowVersion"),
			ref_doctype="Sales Invoice",
			ref_name=sinv.name,
		)
		fresh = client.request("GET", f"issuedinvoices/{mm_id}", log_sync=False)

	meta = extract_minimax_doc_meta(fresh)

	pdf_file = ""
	if meta["raw_status"] == "I":
		pdf_bytes = extract_pdf_bytes_from_response(client, mm_id, action_resp, fresh)
		if pdf_bytes:
			pdf_file = save_invoice_pdf_attachment(sinv.name, pdf_bytes, meta["doc_number"])

	queue_doc.minimax_id = str(mm_id)
	queue_doc.minimax_doc_number = meta["doc_number"]
	queue_doc.minimax_doc_status = meta["doc_status"]
	queue_doc.row_version = meta["row_version"]
	queue_doc.gov_service_type = "SEF"
	if meta["sef_status"]:
		queue_doc.gov_status = meta["sef_status"]
	if meta["sef_id"]:
		queue_doc.gov_doc_id = meta["sef_id"]

	sinv.db_set(
		{
			"custom_minimax_doc_number": meta["doc_number"],
			"custom_minimax_payment_status": meta["payment_status"],
		},
		update_modified=False,
	)

	return {
		"minimax_id": mm_id,
		"doc_number": meta["doc_number"],
		"doc_status": meta["doc_status"],
		"pdf_file": pdf_file,
	}
