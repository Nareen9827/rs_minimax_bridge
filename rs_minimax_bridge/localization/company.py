import frappe
from frappe.utils import flt
import erpnext.setup.doctype.company.company as erp_company_mod
from erpnext.setup.doctype.company.company import Company
from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import create_charts
from rs_minimax_bridge.localization.coa import RS_CHART_NAME, load_rs_chart

try:
    import erpnext.accounts.doctype.financial_report_template.financial_report_template as frt_mod
except ImportError:
    frt_mod = None


def _acc(company: str, number: str):
    return frappe.db.get_value("Account", {"company": company, "account_number": number, "is_group": 0}, "name")


def _upsert_sales_tax(company: str, title: str, account: str, rate: float, desc: str):
    if not account or frappe.db.exists("Sales Taxes and Charges Template", {"company": company, "title": title}):
        return
    frappe.get_doc({
        "doctype": "Sales Taxes and Charges Template",
        "title": title,
        "company": company,
        "taxes": [{"charge_type": "On Net Total", "account_head": account, "description": desc, "rate": flt(rate)}],
    }).insert(ignore_permissions=True)


def _upsert_purchase_tax(company: str, title: str, rows: list):
    if frappe.db.exists("Purchase Taxes and Charges Template", {"company": company, "title": title}):
        return
    if any(not r.get("account_head") for r in rows):
        return
    frappe.get_doc({
        "doctype": "Purchase Taxes and Charges Template",
        "title": title,
        "company": company,
        "taxes": rows,
    }).insert(ignore_permissions=True)


def apply_serbian_company_setup(company: str):
    """Привязывает системные счета, учетную политику MRS 2 и налоговые шаблоны PDV для сербской компании."""
    if not _acc(company, "2040"):
        return

    field_map = {
        "default_receivable_account": _acc(company, "2040"),
        "default_payable_account": _acc(company, "4350"),
        "default_income_account": _acc(company, "6040"),
        "default_expense_account": _acc(company, "5010"),
        "default_inventory_account": _acc(company, "1320"),
        "stock_received_but_not_billed": _acc(company, "4390"),
        "stock_adjustment_account": _acc(company, "5890"),
        "round_off_account": _acc(company, "5690"),
        "write_off_account": _acc(company, "5690"),
        "exchange_gain_loss_account": _acc(company, "5630"),
        "default_bank_account": _acc(company, "2410"),
        "default_cash_account": _acc(company, "2430"),
        "accumulated_depreciation_account": _acc(company, "0239"),
        "depreciation_expense_account": _acc(company, "5400"),
        "capital_work_in_progress_account": _acc(company, "0260"),
        "enable_perpetual_inventory": 1,
        "valuation_method": "Moving Average",
    }

    meta = frappe.get_meta("Company")
    if meta.has_field("book_advance_payments_in_separate_party_account"):
        field_map["book_advance_payments_in_separate_party_account"] = 1
    if meta.has_field("default_advance_received_account") and _acc(company, "4300"):
        field_map["default_advance_received_account"] = _acc(company, "4300")
    if meta.has_field("default_advance_paid_account") and _acc(company, "1500"):
        field_map["default_advance_paid_account"] = _acc(company, "1500")

    valid_fields = {k: v for k, v in field_map.items() if v is not None and meta.has_field(k)}
    if valid_fields:
        frappe.db.set_value("Company", company, valid_fields, update_modified=False)

    frappe.db.set_single_value("Stock Settings", "valuation_method", "Moving Average")

    inv_acc = _acc(company, "1320")
    if inv_acc:
        for wh in frappe.get_all("Warehouse", filters={"company": company}, pluck="name"):
            frappe.db.set_value("Warehouse", wh, "account", inv_acc, update_modified=False)

    acc_4700 = _acc(company, "4700")
    acc_4710 = _acc(company, "4710") or acc_4700
    _upsert_sales_tax(company, "RS PDV 20% (Opšta stopa)", acc_4700, 20.0, "PDV 20%")
    _upsert_sales_tax(company, "RS PDV 10% (Posebna stopa)", acc_4710, 10.0, "PDV 10%")
    _upsert_sales_tax(company, "RS Oslobođeno PDV 0% - Član 24 (Izvoz)", acc_4700, 0.0, "Oslobođeno PDV - Član 24")
    _upsert_sales_tax(company, "RS Ne podleže PDV - Član 12 (Inostranstvo)", acc_4700, 0.0, "Ne podleže PDV - Član 12")
    _upsert_sales_tax(company, "RS Prenos poreske obaveze - Član 10 (AE)", acc_4700, 0.0, "Prenos poreske obaveze - Član 10")

    acc_2700 = _acc(company, "2700")
    acc_2710 = _acc(company, "2710") or acc_2700
    _upsert_purchase_tax(company, "RS Ulazni PDV 20%", [
        {"category": "Total", "add_deduct_tax": "Add", "charge_type": "On Net Total", "account_head": acc_2700, "description": "Prethodni PDV 20%", "rate": 20.0},
    ])
    _upsert_purchase_tax(company, "RS Ulazni PDV 10%", [
        {"category": "Total", "add_deduct_tax": "Add", "charge_type": "On Net Total", "account_head": acc_2710, "description": "Prethodni PDV 10%", "rate": 10.0},
    ])
    _upsert_purchase_tax(company, "RS Reverse Charge ulazni - Član 10 (20%)", [
        {"category": "Total", "add_deduct_tax": "Add", "charge_type": "On Net Total", "account_head": acc_2700, "description": "Reverse Charge - Prethodni PDV 20% (Čl. 10)", "rate": 20.0},
        {"category": "Total", "add_deduct_tax": "Deduct", "charge_type": "On Net Total", "account_head": acc_4700, "description": "Reverse Charge - Obračunati PDV 20% (Čl. 10)", "rate": 20.0},
    ])


class SerbianCompany(Company):
    def create_default_accounts(self):
        if self.chart_of_accounts == RS_CHART_NAME:
            frappe.local.flags.ignore_root_company_validation = True
            create_charts(self.name, custom_chart=load_rs_chart())
            self.db_set("default_receivable_account", _acc(self.name, "2040"))
            self.db_set("default_payable_account", _acc(self.name, "4350"))
            return
        return super().create_default_accounts()

    def create_default_tax_template(self):
        if self.chart_of_accounts == RS_CHART_NAME:
            apply_serbian_company_setup(self.name)
            return
        return super().create_default_tax_template()

    def on_update(self):
        if self.chart_of_accounts == RS_CHART_NAME:
            orig_mod_fn = getattr(erp_company_mod, "sync_financial_report_templates", None)
            orig_frt_fn = getattr(frt_mod, "sync_financial_report_templates", None) if frt_mod else None
            noop = lambda *args, **kwargs: None
            if orig_mod_fn:
                erp_company_mod.sync_financial_report_templates = noop
            if orig_frt_fn:
                frt_mod.sync_financial_report_templates = noop
            try:
                super().on_update()
            finally:
                if orig_mod_fn:
                    erp_company_mod.sync_financial_report_templates = orig_mod_fn
                if orig_frt_fn:
                    frt_mod.sync_financial_report_templates = orig_frt_fn
        else:
            super().on_update()

        if self.chart_of_accounts == RS_CHART_NAME or (self.country == "Serbia" and _acc(self.name, "2040")):
            apply_serbian_company_setup(self.name)
