app_name = "rs_minimax_bridge"
app_title = "RS Minimax Bridge"
app_publisher = "Matelatic"
app_description = "Clean bridge between ERPNext and Minimax RS"
app_email = "admin@matelatic.com"
app_license = "MIT"

doctype_js = {
    "Sales Invoice": "public/js/sales_invoice.js",
}

doc_events = {
    "Sales Invoice": {
        "before_submit": "rs_minimax_bridge.api.sync.guard_submit_until_izdat",
        "before_cancel": "rs_minimax_bridge.api.sync.guard_cancel_if_izdat",
    },
}
