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
		if self.status == "DRAFT_AWAITING_ISSUE":
			frappe.throw(
				_(
					"Draft is awaiting accountant review in Minimax. Issue it in Minimax UI "
					"or use the explicit 'Issue Draft in Minimax' button."
				)
			)
		if self.status == "FAILED_MANUAL":
			self.db_set("attempts", 0, update_modified=False)
			self.db_set("next_retry_at", None, update_modified=False)
		from rs_minimax_bridge_v2.services.outbound import process_outbox_entry

		return process_outbox_entry(self.name)

	@frappe.whitelist()
	def issue_draft_now(self) -> dict:
		if self.status != "DRAFT_AWAITING_ISSUE":
			frappe.throw(_("Outbox entry must be in status DRAFT_AWAITING_ISSUE."))
		from rs_minimax_bridge_v2.services.outbound import issue_minimax_draft_manual

		return issue_minimax_draft_manual(
			self.reference_name,
			reference_doctype=self.reference_doctype or "Sales Invoice",
		)
