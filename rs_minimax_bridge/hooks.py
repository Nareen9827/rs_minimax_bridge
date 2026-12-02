app_name = "rs_minimax_bridge"
app_title = "RS Minimax Bridge"
app_publisher = "Matelatic"
app_description = "Thin integration bridge between ERPNext and Minimax RS / SEF"
app_email = "admin@matelatic.com"
app_license = "MIT"

after_migrate = [
    "rs_minimax_bridge.custom_fields.setup_custom_fields",
]

doctype_js = {
    "Minimax Settings": "public/js/minimax_settings.js",
    "Quotation": "public/js/quotation.js",
    "Sales Invoice": "public/js/sales_invoice.js",
}

doc_events = {
    "Quotation": {
        "validate": "rs_minimax_bridge.api.validator.validate_quotation_for_minimax",
        "on_submit": "rs_minimax_bridge.api.sync.enqueue_quotation",
        "before_cancel": "rs_minimax_bridge.api.sync.guard_minimax_before_cancel",
        "on_cancel": "rs_minimax_bridge.api.sync.cleanup_minimax_draft_on_cancel",
        "on_trash": "rs_minimax_bridge.api.sync.cleanup_minimax_draft_on_cancel",
    },
    "Sales Invoice": {
        "validate": "rs_minimax_bridge.api.validator.validate_sales_invoice_for_minimax",
        "on_update": "rs_minimax_bridge.api.sync.enqueue_on_accountant_review",
        "before_submit": "rs_minimax_bridge.api.sync.guard_minimax_before_submit",
        "before_cancel": "rs_minimax_bridge.api.sync.guard_minimax_before_cancel",
        "on_cancel": "rs_minimax_bridge.api.sync.cleanup_minimax_draft_on_cancel",
        "on_trash": "rs_minimax_bridge.api.sync.cleanup_minimax_draft_on_cancel",
    },
}
