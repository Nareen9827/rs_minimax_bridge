import frappe


def setup_sales_invoice_workflow():
    states = [
        ("Nacrt", "Primary"),
        ("Čeka računovođu", "Warning"),
        ("Odbijeno / Za izmenu", "Danger"),
        ("Neslaganje iznosa", "Danger"),
        ("Odobreno / SEF", "Success"),
        ("Stornirano", "Inverse"),
    ]
    for state_name, style in states:
        if not frappe.db.exists("Workflow State", state_name):
            frappe.get_doc({
                "doctype": "Workflow State",
                "workflow_state_name": state_name,
                "style": style,
            }).insert(ignore_permissions=True)

    actions = [
        "Pošalji na proveru",
        "Ispravi i ponovo pošalji",
        "Odobri (SEF)",
        "Odbij",
        "Storniraj",
    ]
    for action_name in actions:
        if not frappe.db.exists("Workflow Action Master", action_name):
            frappe.get_doc({
                "doctype": "Workflow Action Master",
                "workflow_action_name": action_name,
            }).insert(ignore_permissions=True)

    wf_name = "Minimax RS Sales Invoice Workflow"
    if frappe.db.exists("Workflow", wf_name):
        frappe.delete_doc("Workflow", wf_name, ignore_permissions=True)

    for other in frappe.get_all("Workflow", filters={"document_type": "Sales Invoice", "is_active": 1}):
        frappe.db.set_value("Workflow", other.name, "is_active", 0)

    wf = frappe.get_doc({
        "doctype": "Workflow",
        "workflow_name": wf_name,
        "document_type": "Sales Invoice",
        "is_active": 1,
        "send_email_alert": 0,
        "workflow_state_field": "workflow_state",
        "states": [
            {"state": "Nacrt", "doc_status": "0", "allow_edit": "Sales User"},
            {"state": "Čeka računovođu", "doc_status": "0", "allow_edit": "Accounts Manager"},
            {"state": "Odbijeno / Za izmenu", "doc_status": "0", "allow_edit": "Sales User"},
            {"state": "Neslaganje iznosa", "doc_status": "0", "allow_edit": "Accounts Manager"},
            {"state": "Odobreno / SEF", "doc_status": "1", "allow_edit": "Accounts Manager"},
            {"state": "Stornirano", "doc_status": "2", "allow_edit": "Accounts Manager"},
        ],
        "transitions": [
            {"state": "Nacrt", "action": "Pošalji na proveru", "next_state": "Čeka računovođu", "allowed": "Sales User", "allow_self_approval": 1},
            {"state": "Nacrt", "action": "Pošalji na proveru", "next_state": "Čeka računovođu", "allowed": "Accounts User", "allow_self_approval": 1},
            {"state": "Nacrt", "action": "Pošalji na proveru", "next_state": "Čeka računovođu", "allowed": "System Manager", "allow_self_approval": 1},
            {"state": "Odbijeno / Za izmenu", "action": "Ispravi i ponovo pošalji", "next_state": "Čeka računovođu", "allowed": "Sales User", "allow_self_approval": 1},
            {"state": "Odbijeno / Za izmenu", "action": "Ispravi i ponovo pošalji", "next_state": "Čeka računovođu", "allowed": "Accounts User", "allow_self_approval": 1},
            {"state": "Odbijeno / Za izmenu", "action": "Ispravi i ponovo pošalji", "next_state": "Čeka računovođu", "allowed": "System Manager", "allow_self_approval": 1},
            {"state": "Neslaganje iznosa", "action": "Ispravi i ponovo pošalji", "next_state": "Čeka računovođu", "allowed": "Accounts Manager", "allow_self_approval": 1},
            {"state": "Čeka računovođu", "action": "Odobri (SEF)", "next_state": "Odobreno / SEF", "allowed": "Accounts Manager", "allow_self_approval": 1},
            {"state": "Čeka računovođu", "action": "Odbij", "next_state": "Odbijeno / Za izmenu", "allowed": "Accounts Manager", "allow_self_approval": 1},
            {"state": "Odobreno / SEF", "action": "Storniraj", "next_state": "Stornirano", "allowed": "Accounts Manager", "allow_self_approval": 1},
        ],
    })
    wf.insert(ignore_permissions=True)
    frappe.db.commit()
    print("Workflow na srpskom jeziku je aktiviran!")
