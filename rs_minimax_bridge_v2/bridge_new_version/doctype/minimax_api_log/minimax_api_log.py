"""Controller for Minimax API Log (quota tracking and audit trail)."""

from __future__ import annotations

import frappe
from frappe.model.document import Document
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now


class MinimaxAPILog(Document):
	@staticmethod
	def clear_old_logs(days: int = 35) -> None:
		# Keep at least 31+ days so monthly quota accounting remains accurate.
		retain_days = max(int(days or 35), 32)
		table = frappe.qb.DocType("Minimax API Log")
		frappe.qb.from_(table).delete().where(table.timestamp < (Now() - Interval(days=retain_days))).run()
