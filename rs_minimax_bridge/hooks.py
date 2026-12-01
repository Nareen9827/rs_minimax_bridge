app_name = "rs_minimax_bridge"
app_title = "RS Minimax Bridge"
app_publisher = "Matelatic"
app_description = "Serbian Accounting Localization (Kontni okvir RS) and Minimax RS Integration"
app_email = "admin@matelatic.com"
app_license = "MIT"

after_migrate = [
    "rs_minimax_bridge.custom_fields.setup_custom_fields",
]

override_doctype_class = {
    "Company": "rs_minimax_bridge.localization.company.SerbianCompany",
}

override_whitelisted_methods = {
    "erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts.get_charts_for_country": "rs_minimax_bridge.localization.coa.get_charts_for_country",
    "erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts.get_chart": "rs_minimax_bridge.localization.coa.get_chart",
}

doctype_js = {
    "Company": "public/js/company.js",
    "Minimax Settings": "public/js/minimax_settings.js",
    "Quotation": "public/js/quotation.js",
    "Sales Invoice": "public/js/sales_invoice.js",
    "Purchase Invoice": "public/js/purchase_invoice.js",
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
        "before_validate": "rs_minimax_bridge.localization.routing.apply_sales_invoice_routing",
        "validate": "rs_minimax_bridge.api.validator.validate_sales_invoice_for_minimax",
        "on_update": "rs_minimax_bridge.api.sync.enqueue_on_accountant_review",
        "on_submit": "rs_minimax_bridge.api.sync.enqueue_sales_invoice",
        "before_cancel": "rs_minimax_bridge.api.sync.guard_minimax_before_cancel",
        "on_cancel": "rs_minimax_bridge.api.sync.cleanup_minimax_draft_on_cancel",
        "on_trash": "rs_minimax_bridge.api.sync.cleanup_minimax_draft_on_cancel",
    },
    "Purchase Invoice": {
        "before_validate": "rs_minimax_bridge.localization.routing.apply_purchase_invoice_routing",
    },
}

scheduler_events = {
    "cron": {
        "15 8 * * 1-5": [
            "rs_minimax_bridge.localization.nbs_rates.scheduled_fetch_nbs_rates",
        ]
    }
}
