import frappe
from frappe.utils import cint
from rs_minimax_bridge.api.inbound import push_purchase_invoice_draft
from rs_minimax_bridge.api.push import is_standard_rsd_invoice, push_sales_invoice_item

MAX_RETRIES = 3


def get_queue_doc_for_reference(reference_doctype: str, reference_name: str):
	name = frappe.db.get_value(
		"Minimax Sync Queue",
		{"reference_doctype": reference_doctype, "reference_name": reference_name},
		"name",
	)
	return frappe.get_doc("Minimax Sync Queue", name) if name else None


def upsert_queue_entry(reference_doctype: str, reference_name: str, action: str = "Push") -> str:
	existing_name = frappe.db.get_value(
		"Minimax Sync Queue",
		{"reference_doctype": reference_doctype, "reference_name": reference_name},
		"name",
	)
	if existing_name:
		q = frappe.get_doc("Minimax Sync Queue", existing_name)
		q.action = action
		q.status = "Pending"
		q.retry_count = 0
		q.error_message = ""
		q.save(ignore_permissions=True)
		return q.name

	q = frappe.get_doc(
		{
			"doctype": "Minimax Sync Queue",
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"action": action,
			"status": "Pending",
			"retry_count": 0,
		}
	)
	q.insert(ignore_permissions=True)
	return q.name


def enqueue_sales_invoice_on_submit(doc, method=None):
	"""Hook on_submit za Sales Invoice: upisuje u FIFO Outbox i pokrece worker posle commit-a."""
	if not frappe.db.get_single_value("Minimax Settings", "enabled"):
		return
	if getattr(doc, "flags", None) and doc.flags.get("from_minimax_failover"):
		return

	action = "IssueAndPDF" if is_standard_rsd_invoice(doc) else "Push"
	upsert_queue_entry("Sales Invoice", doc.name, action=action)

	frappe.enqueue(
		"rs_minimax_bridge.api.outbox.process_sync_queue",
		queue="short",
		enqueue_after_commit=True,
	)


@frappe.whitelist()
def enqueue_manual_push(sinv_name: str):
	"""Rucno ponovno slanje ili azuriranje nacrta iz forme Sales Invoice."""
	sinv = frappe.get_doc("Sales Invoice", sinv_name)
	sinv.check_permission("write")
	if sinv.docstatus != 1:
		frappe.throw("Racun mora biti potvrdjen (Submitted) pre slanja u Minimax RS.")

	action = "IssueAndPDF" if is_standard_rsd_invoice(sinv) else "Push"
	q_name = upsert_queue_entry("Sales Invoice", sinv.name, action=action)
	frappe.db.commit()

	frappe.enqueue(
		"rs_minimax_bridge.api.outbox.process_sync_queue",
		queue="short",
		enqueue_after_commit=True,
	)
	return {"status": "queued", "queue_name": q_name, "action": action}


def process_sync_queue(include_retries: bool = False):
	"""FIFO obrada Minimax Sync Queue pod Redis zakljucavanjem po organizaciji."""
	settings = frappe.get_single("Minimax Settings")
	if not settings.enabled or not settings.organisation_id:
		return {"status": "disabled"}

	lock_key = f"minimax_rs:queue_lock:{settings.organisation_id}"
	lock = frappe.cache.lock(lock_key, timeout=300)
	if not lock.acquire(blocking=False):
		return {"status": "locked"}

	processed = 0
	failed = 0
	try:
		if include_retries:
			names = frappe.db.sql_list(
				"""
				SELECT name FROM `tabMinimax Sync Queue`
				WHERE status = 'Pending' OR (status = 'Failed' AND retry_count < %s)
				ORDER BY creation ASC
				LIMIT 50
				""",
				(MAX_RETRIES,),
			)
		else:
			names = frappe.db.get_all(
				"Minimax Sync Queue",
				filters={"status": "Pending"},
				pluck="name",
				order_by="creation asc",
				limit_page_length=50,
			)

		for q_name in names:
			q = frappe.get_doc("Minimax Sync Queue", q_name)
			q.db_set("status", "Processing", update_modified=False)
			frappe.db.commit()

			try:
				if q.reference_doctype == "Sales Invoice":
					push_sales_invoice_item(q)
				elif q.reference_doctype == "Purchase Invoice":
					push_purchase_invoice_draft(q)
				else:
					frappe.throw(f"Nepodrzan DocType u Minimax Sync Queue: {q.reference_doctype}")

				q.status = "Done"
				q.error_message = ""
				q.save(ignore_permissions=True)
				frappe.db.commit()
				processed += 1
			except Exception as exc:
				frappe.db.rollback()
				q = frappe.get_doc("Minimax Sync Queue", q_name)
				q.status = "Failed"
				q.retry_count = cint(q.retry_count) + 1
				q.error_message = str(exc)[:4000]
				q.save(ignore_permissions=True)
				frappe.db.commit()
				failed += 1
	finally:
		try:
			lock.release()
		except Exception:
			pass

	return {"status": "ok", "processed": processed, "failed": failed}


def scheduled_retry_sync_queue():
	"""Cron job za ponavljanje neuspelih stavki iz reda (do 3 pokusaja)."""
	return process_sync_queue(include_retries=True)


@frappe.whitelist()
def get_invoice_sync_summary(sinv_name: str):
	"""Vraca sazetak iz Minimax Sync Queue za prikaz banera na formi Sales Invoice."""
	frappe.has_permission("Sales Invoice", "read", doc=sinv_name, throw=True)
	return frappe.db.get_value(
		"Minimax Sync Queue",
		{"reference_doctype": "Sales Invoice", "reference_name": sinv_name},
		[
			"name",
			"action",
			"status",
			"retry_count",
			"minimax_id",
			"minimax_doc_number",
			"minimax_doc_status",
			"gov_status",
			"gov_doc_id",
			"error_message",
		],
		as_dict=True,
	)


@frappe.whitelist()
def run_sync_queue_now():
	"""Rucno pokretanje obrade Minimax Sync Queue iz Minimax Settings."""
	frappe.has_permission("Minimax Settings", "write", throw=True)
	return process_sync_queue(include_retries=True)
