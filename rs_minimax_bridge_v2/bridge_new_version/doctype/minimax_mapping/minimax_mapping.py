"""Controller for Minimax Mapping (1-to-1 ERPNext <-> Minimax entity bridge per Company)."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document


class MinimaxMapping(Document):
	def validate(self) -> None:
		if int(self.minimax_id or 0) <= 0:
			frappe.throw(_("Minimax ID must be a positive integer."))

		existing_erp = frappe.db.get_value(
			"Minimax Mapping",
			{
				"company": self.company,
				"erp_doctype": self.erp_doctype,
				"erp_name": self.erp_name,
				"name": ("!=", self.name),
			},
			"name",
		)
		if existing_erp:
			frappe.throw(
				_("Mapping already exists for {0} {1} in {2} ({3}).").format(
					self.erp_doctype, self.erp_name, self.company, existing_erp
				)
			)

		# Note: both ERPNext Customer and Supplier map to Minimax 'Customer' (partner),
		# so uniqueness on the Minimax side is scoped by (company, erp_doctype, minimax_entity, minimax_id).
		existing_mm = frappe.db.get_value(
			"Minimax Mapping",
			{
				"company": self.company,
				"erp_doctype": self.erp_doctype,
				"minimax_entity": self.minimax_entity,
				"minimax_id": self.minimax_id,
				"name": ("!=", self.name),
			},
			"name",
		)
		if existing_mm:
			frappe.throw(
				_("Minimax {0} #{1} is already mapped for {2} in {3} ({4}).").format(
					self.minimax_entity, self.minimax_id, self.erp_doctype, self.company, existing_mm
				)
			)
