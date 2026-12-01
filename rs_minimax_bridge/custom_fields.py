from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def _sync_status_fields(insert_after: str, id_fieldname: str, id_label: str, include_sef: bool = False):
    fields = [
        {
            "fieldname": "minimax_section",
            "label": "Minimax RS & SEF",
            "fieldtype": "Section Break",
            "insert_after": insert_after,
        },
        {
            "fieldname": id_fieldname,
            "label": id_label,
            "fieldtype": "Data",
            "read_only": 1,
            "no_copy": 1,
            "insert_after": "minimax_section",
        },
        {
            "fieldname": "custom_minimax_doc_number",
            "label": "Minimax Broj Dokumenta",
            "fieldtype": "Data",
            "read_only": 1,
            "no_copy": 1,
            "insert_after": id_fieldname,
        },
        {
            "fieldname": "custom_minimax_doc_status",
            "label": "Minimax Status Dokumenta",
            "fieldtype": "Data",
            "read_only": 1,
            "no_copy": 1,
            "insert_after": "custom_minimax_doc_number",
        },
        {
            "fieldname": "minimax_sync_status",
            "label": "Minimax Sync Status",
            "fieldtype": "Select",
            "options": "\nČeka slanje\nSinhronizovano\nGreška",
            "read_only": 1,
            "no_copy": 1,
            "insert_after": "custom_minimax_doc_status",
        },
        {
            "fieldname": "minimax_sync_error",
            "label": "Minimax Sync Error",
            "fieldtype": "Small Text",
            "read_only": 1,
            "no_copy": 1,
            "depends_on": "eval:doc.minimax_sync_status=='Greška'",
            "insert_after": "minimax_sync_status",
        },
    ]

    if include_sef:
        fields.extend([
            {
                "fieldname": "custom_minimax_sef_status",
                "label": "SEF Status (Minimax)",
                "fieldtype": "Data",
                "read_only": 1,
                "no_copy": 1,
                "insert_after": "minimax_sync_error",
            },
            {
                "fieldname": "custom_minimax_payment_status",
                "label": "Minimax Status Plaćanja",
                "fieldtype": "Data",
                "read_only": 1,
                "no_copy": 1,
                "insert_after": "custom_minimax_sef_status",
            },
        ])

    return fields


def setup_custom_fields():
    custom_fields = {
        "Minimax Settings": [
            {
                "fieldname": "custom_environment",
                "label": "Okruženje (Environment)",
                "fieldtype": "Select",
                "options": "Test\nProduction",
                "default": "Test",
                "insert_after": "enabled",
            },
            {
                "fieldname": "custom_enable_nbs_rates",
                "label": "Automatski preuzimaj srednji kurs NBS (EUR, USD -> RSD)",
                "fieldtype": "Check",
                "default": "1",
                "insert_after": "custom_environment",
            },
        ],
        "Quotation": _sync_status_fields(
            "valid_till", "minimax_predracun_id", "Minimax Predračun ID", include_sef=False
        ),
        "Sales Invoice": [
            {
                "fieldname": "custom_datum_prometa",
                "label": "Datum prometa (PDV)",
                "fieldtype": "Date",
                "description": "Datum prometa dobara/usluga za SEF i PDV period. Ako je prazno, koristi se Posting Date.",
                "insert_after": "posting_date",
            },
        ]
        + _sync_status_fields(
            "due_date", "minimax_invoice_id", "Minimax Invoice ID", include_sef=True
        )
        + [
            {
                "fieldname": "custom_is_advance_invoice",
                "label": "Avansni račun (SEF)",
                "fieldtype": "Check",
                "insert_after": "custom_minimax_payment_status",
            },
        ],
        "Payment Entry": [
            {
                "fieldname": "custom_rs_pdv_rate",
                "label": "RS Avansni PDV (%)",
                "fieldtype": "Float",
                "default": "20",
                "insert_after": "unallocated_amount",
            },
            {
                "fieldname": "custom_minimax_advance_id",
                "label": "Minimax Avansni Račun ID",
                "fieldtype": "Data",
                "read_only": 1,
                "no_copy": 1,
                "insert_after": "custom_rs_pdv_rate",
            },
        ],
        "Purchase Invoice": [
            {
                "fieldname": "custom_minimax_received_id",
                "label": "Minimax Received Invoice ID",
                "fieldtype": "Data",
                "read_only": 1,
                "no_copy": 1,
                "insert_after": "bill_no",
            },
            {
                "fieldname": "custom_jci_section",
                "label": "Carina i JCI (Uvoz)",
                "fieldtype": "Section Break",
                "insert_after": "bill_date",
            },
            {
                "fieldname": "custom_jci_number",
                "label": "Broj JCI",
                "fieldtype": "Data",
                "insert_after": "custom_jci_section",
            },
            {
                "fieldname": "custom_jci_duty_rsd",
                "label": "Carina (RSD)",
                "fieldtype": "Currency",
                "insert_after": "custom_jci_number",
            },
            {
                "fieldname": "custom_jci_vat_rsd",
                "label": "Uvozni PDV po JCI (RSD)",
                "fieldtype": "Currency",
                "insert_after": "custom_jci_duty_rsd",
            },
        ],
        "Customer": [
            {
                "fieldname": "custom_minimax_customer_id",
                "label": "Minimax Customer ID",
                "fieldtype": "Data",
                "read_only": 1,
                "no_copy": 1,
                "insert_after": "tax_id",
            },
            {
                "fieldname": "custom_maticni_broj",
                "label": "Matični broj (MB)",
                "fieldtype": "Data",
                "insert_after": "custom_minimax_customer_id",
            },
        ],
        "Supplier": [
            {
                "fieldname": "custom_minimax_supplier_id",
                "label": "Minimax Supplier ID",
                "fieldtype": "Data",
                "read_only": 1,
                "no_copy": 1,
                "insert_after": "tax_id",
            },
            {
                "fieldname": "custom_maticni_broj",
                "label": "Matični broj (MB)",
                "fieldtype": "Data",
                "insert_after": "custom_minimax_supplier_id",
            },
        ],
        "Item": [
            {
                "fieldname": "custom_minimax_item_id",
                "label": "Minimax Item ID",
                "fieldtype": "Data",
                "read_only": 1,
                "no_copy": 1,
                "insert_after": "item_code",
            },
        ],
    }
    create_custom_fields(custom_fields, update=True)
