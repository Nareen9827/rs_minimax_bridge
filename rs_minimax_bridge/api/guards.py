import frappe
from rs_minimax_bridge.api.client import MinimaxClient
from rs_minimax_bridge.api.push import extract_minimax_doc_meta


def _get_queue_row(doctype: str, name: str):
	return frappe.db.get_value(
		"Minimax Sync Queue",
		{"reference_doctype": doctype, "reference_name": name},
		["name", "minimax_id", "minimax_doc_number", "minimax_doc_status", "gov_status", "gov_doc_id"],
		as_dict=True,
	)


def _throw_locked(doc_name: str, doc_num: str, reason: str):
	frappe.throw(
		f"Nije dozvoljeno otkazivanje (Cancel) racuna <b>{doc_name}</b> (Minimax: <b>{doc_num}</b>): "
		f"{reason}.<br><br>Za korekciju obavezno kreirajte <b>Credit Note (Knjizno odobrenje)</b>.",
		title="Blokada otkazivanja — Minimax RS / SEF",
	)


def guard_sales_invoice_before_cancel(doc, method=None):
	"""
	Zastita u before_cancel:
	Blokira Cancel ako je racun Izdat ili poslat na SEF (uz zivu GET proveru protiv trke statusa).
	"""
	if not frappe.db.get_single_value("Minimax Settings", "enabled"):
		return

	q = _get_queue_row("Sales Invoice", doc.name)
	if not q or not str(q.minimax_id or "").isdigit():
		return

	doc_num = q.minimax_doc_number or doc.get("custom_minimax_doc_number") or q.minimax_id
	if q.gov_doc_id or (q.gov_status or "").strip():
		_throw_locked(doc.name, doc_num, f"dokument je registrovan na SEF-u ({q.gov_status or q.gov_doc_id})")
	if q.minimax_doc_status == "Izdat":
		_throw_locked(doc.name, doc_num, "dokument je vec izdat (Izdat) u Minimax RS")

	# Ziva GET provera protiv trke statusa izmedju ciklusa polling-a
	client = MinimaxClient()
	live = client.request("GET", f"issuedinvoices/{q.minimax_id}", allow_not_found=True, log_sync=False)
	if not live:
		return

	meta = extract_minimax_doc_meta(live)
	if meta["raw_status"] != "O" or meta["sef_status"] or meta["sef_id"]:
		frappe.db.set_value(
			"Minimax Sync Queue",
			q.name,
			{
				"minimax_doc_status": meta["doc_status"],
				"minimax_doc_number": meta["doc_number"] or q.minimax_doc_number,
				"gov_status": meta["sef_status"],
				"gov_doc_id": meta["sef_id"],
			},
			update_modified=False,
		)
		frappe.db.commit()
		_throw_locked(
			doc.name,
			meta["doc_number"] or doc_num,
			f"trenutni status u Minimax RS je '{meta['doc_status']}'"
			+ (f" / SEF: '{meta['sef_status']}'" if meta["sef_status"] else ""),
		)


def cleanup_minimax_draft_on_cancel_or_trash(doc, method=None):
	"""Brise nacrt ('O') u Minimax-u pri otkazivanju ili brisanju u ERPNext-u (nikada ne brise Izdat)."""
	if not frappe.db.get_single_value("Minimax Settings", "enabled"):
		return

	q = _get_queue_row("Sales Invoice", doc.name)
	if not q or not str(q.minimax_id or "").isdigit():
		return

	client = MinimaxClient()
	live = client.request("GET", f"issuedinvoices/{q.minimax_id}", allow_not_found=True, log_sync=False)
	if live and live.get("Status") == "O":
		client.request(
			"DELETE",
			f"issuedinvoices/{q.minimax_id}",
			allow_not_found=True,
			ref_doctype="Sales Invoice",
			ref_name=doc.name,
		)
		frappe.db.set_value(
			"Minimax Sync Queue",
			q.name,
			{"minimax_doc_status": "Obrisano u Minimax", "status": "Done"},
			update_modified=False,
		)
