app_name = "rs_minimax_bridge"
app_title = "Minimax Bridge"
app_publisher = "VIENTRA SYSTEMS DOO"
app_description = "Thin Bridge 2.0 between ERPNext v16 and Minimax RS"
app_email = "info@vientra.rs"
app_license = "MIT"

after_migrate = [
	"rs_minimax_bridge.custom_fields.setup_custom_fields",
]

doctype_js = {
	"Sales Invoice": "public/js/sales_invoice.js",
	"Purchase Invoice": "public/js/purchase_invoice.js",
}

doc_events = {
	"Sales Invoice": {
		"before_submit": "rs_minimax_bridge.api.validator.validate_sales_invoice_before_submit",
		"on_submit": "rs_minimax_bridge.api.outbox.enqueue_sales_invoice_on_submit",
		"before_cancel": "rs_minimax_bridge.api.guards.guard_sales_invoice_before_cancel",
		"on_cancel": "rs_minimax_bridge.api.guards.cleanup_minimax_draft_on_cancel_or_trash",
		"on_trash": "rs_minimax_bridge.api.guards.cleanup_minimax_draft_on_cancel_or_trash",
	},
	"Purchase Invoice": {
		"on_submit": "rs_minimax_bridge.api.inbound.enqueue_import_purchase_invoice_on_submit",
	},
}

scheduler_events = {
	"cron": {
		"*/10 * * * *": [
			"rs_minimax_bridge.api.outbox.scheduled_retry_sync_queue",
		],
		"*/30 * * * *": [
			"rs_minimax_bridge.api.pull.poll_issued_invoices",
			"rs_minimax_bridge.api.inbound.poll_received_invoices",
		],
	},
	"daily": [
		"rs_minimax_bridge.api.pull.cleanup_old_sync_logs",
	],
}
