"""Idempotent Custom Field installation for ERPNext v16 DocTypes."""

from __future__ import annotations

from typing import Any

CUSTOM_FIELDS: dict[str, list[dict[str, Any]]] = {
	"Sales Invoice": [
		{
			"fieldname": "minimax_section",
			"label": "Minimax RS",
			"fieldtype": "Section Break",
			"insert_after": "remarks",
			"collapsible": 1,
		},
		{
			"fieldname": "minimax_invoice_type",
			"label": "Minimax Invoice Type",
			"fieldtype": "Select",
			"options": "R\nP",
			"default": "R",
			"description": "R = Izdat račun (Official Invoice), P = Predračun (Proforma)",
			"insert_after": "minimax_section",
			"no_copy": 1,
		},
		{
			"fieldname": "minimax_is_advance",
			"label": "Minimax Advance Invoice (Avansni račun)",
			"fieldtype": "Check",
			"default": "0",
			"insert_after": "minimax_invoice_type",
			"no_copy": 1,
		},
		{
			"fieldname": "minimax_skip_sync",
			"label": "Skip Minimax Sync",
			"fieldtype": "Check",
			"default": "0",
			"insert_after": "minimax_is_advance",
			"no_copy": 1,
		},
		{
			"fieldname": "minimax_id",
			"label": "Minimax IssuedInvoiceId",
			"fieldtype": "Data",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"search_index": 1,
			"insert_after": "minimax_skip_sync",
		},
		{
			"fieldname": "minimax_number",
			"label": "Minimax Official Number",
			"fieldtype": "Data",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"in_standard_filter": 1,
			"insert_after": "minimax_id",
		},
		{
			"fieldname": "minimax_col_break",
			"fieldtype": "Column Break",
			"insert_after": "minimax_number",
		},
		{
			"fieldname": "minimax_status",
			"label": "Minimax Status",
			"fieldtype": "Data",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"insert_after": "minimax_col_break",
		},
		{
			"fieldname": "minimax_payment_status",
			"label": "Minimax Payment Status",
			"fieldtype": "Data",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"insert_after": "minimax_status",
		},
		{
			"fieldname": "minimax_paid_value",
			"label": "Minimax Paid Value",
			"fieldtype": "Currency",
			"options": "currency",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"insert_after": "minimax_payment_status",
		},
		{
			"fieldname": "minimax_sef_sent",
			"label": "Sent to SEF",
			"fieldtype": "Select",
			"options": "Unknown\nYes\nNo",
			"default": "Unknown",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"insert_after": "minimax_paid_value",
		},
		{
			"fieldname": "minimax_row_version",
			"label": "Minimax RowVersion",
			"fieldtype": "Data",
			"read_only": 1,
			"hidden": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"insert_after": "minimax_sef_sent",
		},
		{
			"fieldname": "minimax_synced_at",
			"label": "Minimax Synced At",
			"fieldtype": "Datetime",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"insert_after": "minimax_row_version",
		},
	],
	"Purchase Invoice": [
		{
			"fieldname": "minimax_section",
			"label": "Minimax RS",
			"fieldtype": "Section Break",
			"insert_after": "remarks",
			"collapsible": 1,
		},
		{
			"fieldname": "minimax_received_invoice_id",
			"label": "Minimax ReceivedInvoiceId",
			"fieldtype": "Data",
			"read_only": 1,
			"no_copy": 1,
			"search_index": 1,
			"insert_after": "minimax_section",
		},
		{
			"fieldname": "minimax_payment_status",
			"label": "Minimax Payment Status",
			"fieldtype": "Data",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"insert_after": "minimax_received_invoice_id",
		},
		{
			"fieldname": "minimax_col_break",
			"fieldtype": "Column Break",
			"insert_after": "minimax_payment_status",
		},
		{
			"fieldname": "minimax_row_version",
			"label": "Minimax RowVersion",
			"fieldtype": "Data",
			"read_only": 1,
			"hidden": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"insert_after": "minimax_col_break",
		},
		{
			"fieldname": "minimax_synced_at",
			"label": "Minimax Synced At",
			"fieldtype": "Datetime",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"insert_after": "minimax_row_version",
		},
	],
	"Customer": [
		{
			"fieldname": "minimax_section",
			"label": "Serbian / Minimax Details",
			"fieldtype": "Section Break",
			"insert_after": "tax_id",
			"collapsible": 1,
		},
		{
			"fieldname": "minimax_registration_number",
			"label": "Matični broj (MB)",
			"fieldtype": "Data",
			"insert_after": "minimax_section",
		},
		{
			"fieldname": "minimax_budget_user_number",
			"label": "JBKJS (Budget User Number)",
			"fieldtype": "Data",
			"insert_after": "minimax_registration_number",
		},
		{
			"fieldname": "minimax_einvoice_issuing",
			"label": "Minimax E-Invoice Mode",
			"fieldtype": "Select",
			"options": "\nPonudnik\nSeNePripravlja",
			"insert_after": "minimax_budget_user_number",
		},
	],
}


def setup_custom_fields() -> None:
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(CUSTOM_FIELDS, update=True)


def after_install() -> None:
	setup_custom_fields()


def after_migrate() -> None:
	setup_custom_fields()
