"""Controller for Minimax Outbox (durable outbound state machine)."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document


class MinimaxOutbox(Document):
	@frappe.whitelist()
	def retry_now(self) -> dict:
		if self.status in ("ISSUED", "CANCELLED"):
			frappe.throw(_("Cannot retry outbox entry in status {0}.").format(self.status))
		from rs_minimax_bridge_v2.services.outbound import process_outbox_entry

		return process_outbox_entry(self.name)
