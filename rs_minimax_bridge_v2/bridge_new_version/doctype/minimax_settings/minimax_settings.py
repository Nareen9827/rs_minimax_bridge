"""Controller for per-Company Minimax Settings."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document


class MinimaxSettings(Document):
	def validate(self) -> None:
		org_id = (self.organisation_id or "").strip()
		if not org_id.isdigit():
			frappe.throw(_("Minimax Organisation ID must be numeric (got {0}).").format(org_id))
		self.organisation_id = org_id

		ratio = float(self.background_quota_ratio or 0.7)
		if not (0.1 <= ratio <= 0.95):
			frappe.throw(_("Background Quota Cap Ratio must be between 0.10 and 0.95."))

		if int(self.daily_quota or 0) <= 0 or int(self.monthly_quota or 0) <= 0:
			frappe.throw(_("Daily and Monthly Quotas must be positive integers."))

	@frappe.whitelist()
	def test_connection(self) -> dict:
		from rs_minimax_bridge_v2.services.masterdata import verify_organisation_connection

		return verify_organisation_connection(self.company)

	@frappe.whitelist()
	def sync_reference_data(self) -> dict:
		from rs_minimax_bridge_v2.services.masterdata import sync_organisation_reference_data

		return sync_organisation_reference_data(self.company)

	@frappe.whitelist()
	def sync_statuses_now(self) -> dict:
		from rs_minimax_bridge_v2.services.sync_status import sync_company_invoice_statuses

		return sync_company_invoice_statuses(self.company, is_background=False)

	@frappe.whitelist()
	def import_received_now(self) -> dict:
		from rs_minimax_bridge_v2.services.inbound import sync_company_received_invoices

		return sync_company_received_invoices(self.company, is_background=False)

	@frappe.whitelist()
	def sync_items_now(self) -> dict:
		from rs_minimax_bridge_v2.services.masterdata import sync_items_from_minimax

		return sync_items_from_minimax(self.company)

	@frappe.whitelist()
	def sync_customers_now(self) -> dict:
		from rs_minimax_bridge_v2.services.masterdata import sync_customers_from_minimax

		return sync_customers_from_minimax(self.company)
