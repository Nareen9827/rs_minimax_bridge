app_name = "rs_minimax_bridge_v2"
app_title = "Minimax RS Bridge"
app_publisher = "Aleksandar"
app_description = "Bidirectional ERPNext v16 integration with Serbian Minimax RS accounting API"
app_email = "aleksandar@vientrasystems.com"
app_license = "mit"

required_apps = ["frappe", "erpnext"]

after_install = "rs_minimax_bridge_v2.setup.after_install"
after_migrate = "rs_minimax_bridge_v2.setup.after_migrate"

doctype_js = {
	"Sales Invoice": "public/js/sales_invoice.js",
	"Quotation": "public/js/quotation.js",
	"Payment Entry": "public/js/payment_entry.js",
	"Purchase Invoice": "public/js/purchase_invoice.js",
}

doctype_list_js = {
	"Sales Invoice": "public/js/sales_invoice_list.js",
	"Purchase Invoice": "public/js/purchase_invoice_list.js",
}

doc_events = {
	"Sales Invoice": {
		"validate": "rs_minimax_bridge_v2.services.outbound.on_sales_invoice_validate",
		"on_submit": "rs_minimax_bridge_v2.services.outbound.on_sales_invoice_submit",
		"before_cancel": "rs_minimax_bridge_v2.services.outbound.on_sales_invoice_before_cancel",
		"on_cancel": "rs_minimax_bridge_v2.services.outbound.on_sales_invoice_cancel",
	},
	"Quotation": {
		"on_submit": "rs_minimax_bridge_v2.services.outbound.on_quotation_submit",
		"on_cancel": "rs_minimax_bridge_v2.services.outbound.on_quotation_cancel",
	},
	"Payment Entry": {
		"before_cancel": "rs_minimax_bridge_v2.services.outbound.on_payment_entry_before_cancel",
		"on_cancel": "rs_minimax_bridge_v2.services.outbound.on_payment_entry_cancel",
	},
}

scheduler_events = {
	"cron": {
		"*/5 * * * *": [
			"rs_minimax_bridge_v2.tasks.retry_pending_outbox",
		],
		"*/30 * * * *": [
			"rs_minimax_bridge_v2.tasks.sync_all_payment_statuses",
		],
		"15 */2 * * *": [
			"rs_minimax_bridge_v2.tasks.sync_all_received_invoices",
		],
	},
}

# Retain API logs for >=35 days so monthly quota accounting stays accurate.
default_log_clearing_doctypes = {
	"Minimax API Log": 35,
}
