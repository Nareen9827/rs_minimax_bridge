"""Scheduled background tasks for rs_minimax_bridge_v2.

Quota budget (see docs/DECISIONS.md & AGENTS.md):
- retry_pending_outbox (every 5 min): 0 API calls when queue is empty.
- sync_all_payment_statuses (every 30 min): ~1 API call per enabled company (~48/day).
- sync_all_received_invoices (every 2 hours): ~1 API call per enabled company when configured (~12/day).
- Background jobs automatically pause at 70% daily quota (QuotaExceededError caught cleanly).
"""

from __future__ import annotations

import frappe
from frappe.utils import now_datetime

from .minimax.transport import QuotaExceededError
from .services.inbound import sync_company_received_invoices
from .services.outbound import process_outbox_entry
from .services.sync_status import sync_company_invoice_statuses


def retry_pending_outbox() -> None:
	"""Process due FAILED_RETRYABLE or stuck QUEUED/DRAFT_CREATED outbox entries."""
	now = now_datetime()
	entries = frappe.get_all(
		"Minimax Outbox",
		filters={"status": ("in", ["QUEUED", "DRAFT_CREATED", "FAILED_RETRYABLE"])},
		fields=["name", "status", "next_retry_at", "modified"],
		order_by="creation asc",
		limit_page_length=20,
	)
	for row in entries:
		if row.get("next_retry_at") and row["next_retry_at"] > now:
			continue
		try:
			process_outbox_entry(row["name"])
		except QuotaExceededError:
			# Reserve exhausted; try again on next scheduler tick.
			break
		except Exception:
			frappe.log_error(title=f"Minimax Outbox Retry Failed ({row['name']})")


def sync_all_payment_statuses() -> None:
	companies = frappe.get_all(
		"Minimax Settings",
		filters={"enabled": 1, "sync_payment_status": 1},
		pluck="company",
	)
	for company in companies:
		try:
			sync_company_invoice_statuses(company, is_background=True)
		except QuotaExceededError:
			continue
		except Exception:
			frappe.log_error(title=f"Minimax Status Sync Failed ({company})")


def sync_all_received_invoices() -> None:
	companies = frappe.get_all(
		"Minimax Settings",
		filters={
			"enabled": 1,
			"sync_received_invoices": 1,
			"received_invoice_item": ("is", "set"),
		},
		pluck="company",
	)
	for company in companies:
		try:
			sync_company_received_invoices(company, is_background=True)
		except QuotaExceededError:
			continue
		except Exception:
			frappe.log_error(title=f"Minimax Received Invoices Sync Failed ({company})")
