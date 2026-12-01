import frappe
from frappe.utils import flt, nowdate


def _get_acc(company: str, number: str):
    return frappe.db.get_value(
        "Account",
        {"company": company, "account_number": number, "is_group": 0},
        "name",
    )


@frappe.whitelist()
def register_jci_declaration(
    company: str,
    jci_number: str,
    posting_date: str,
    customs_duty_rsd: float = 0.0,
    import_vat_rsd: float = 0.0,
    purchase_receipt: str = None,
    purchase_invoice: str = None,
):
    """Регистрирует сербскую таможенную декларацию JCI (пошлина -> LCV/1300, ввозной PDV -> 2740/4820)."""
    frappe.has_permission("Journal Entry", "create", throw=True)
    frappe.has_permission("Journal Entry", "submit", throw=True)

    duty = flt(customs_duty_rsd, 2)
    vat = flt(import_vat_rsd, 2)
    posting_date = posting_date or nowdate()

    if purchase_receipt:
        frappe.get_doc("Purchase Receipt", purchase_receipt).check_permission("read")
    if purchase_invoice:
        frappe.get_doc("Purchase Invoice", purchase_invoice).check_permission("read")
    if duty > 0 and (purchase_receipt or purchase_invoice):
        frappe.has_permission("Landed Cost Voucher", "create", throw=True)
        frappe.has_permission("Landed Cost Voucher", "submit", throw=True)

    acc_4820 = _get_acc(company, "4820")
    acc_2740 = _get_acc(company, "2740")
    acc_1300 = _get_acc(company, "1300") or _get_acc(company, "5010")

    if not acc_4820 or not acc_2740:
        frappe.throw("В плане счетов компании отсутствуют счета 4820 или 2740.")

    created = {}

    if vat > 0:
        jv = frappe.get_doc({
            "doctype": "Journal Entry",
            "voucher_type": "Journal Entry",
            "company": company,
            "posting_date": posting_date,
            "user_remark": f"Uvozni PDV po JCI br. {jci_number}",
            "cheque_no": jci_number,
            "cheque_date": posting_date,
            "accounts": [
                {"account": acc_2740, "debit_in_account_currency": vat, "credit_in_account_currency": 0},
                {"account": acc_4820, "debit_in_account_currency": 0, "credit_in_account_currency": vat},
            ],
        })
        jv.insert()
        jv.submit()
        created["import_vat_jv"] = jv.name

    if duty > 0:
        receipt_type = "Purchase Receipt" if purchase_receipt else ("Purchase Invoice" if purchase_invoice else None)
        receipt_name = purchase_receipt or purchase_invoice

        if receipt_type and receipt_name and acc_1300:
            lcv = frappe.get_doc({
                "doctype": "Landed Cost Voucher",
                "company": company,
                "posting_date": posting_date,
                "distribute_charges_based_on": "Amount",
                "purchase_receipts": [{"receipt_document_type": receipt_type, "receipt_document": receipt_name}],
                "taxes": [{"expense_account": acc_4820, "description": f"Carina po JCI br. {jci_number}", "amount": duty}],
            })
            lcv.insert()
            lcv.submit()
            created["landed_cost_voucher"] = lcv.name
        else:
            jv_duty = frappe.get_doc({
                "doctype": "Journal Entry",
                "voucher_type": "Journal Entry",
                "company": company,
                "posting_date": posting_date,
                "user_remark": f"Carina po JCI br. {jci_number}",
                "cheque_no": jci_number,
                "cheque_date": posting_date,
                "accounts": [
                    {"account": acc_1300, "debit_in_account_currency": duty, "credit_in_account_currency": 0},
                    {"account": acc_4820, "debit_in_account_currency": 0, "credit_in_account_currency": duty},
                ],
            })
            jv_duty.insert()
            jv_duty.submit()
            created["customs_duty_jv"] = jv_duty.name

    return created
