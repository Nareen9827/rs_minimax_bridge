import json
import os
import frappe
from erpnext.accounts.doctype.account.chart_of_accounts import chart_of_accounts as erp_coa

RS_CHART_NAME = "Serbia - Kontni okvir RS"


def load_rs_chart() -> dict:
    path = os.path.join(os.path.dirname(__file__), "rs_kontni_okvir.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)["tree"]


@frappe.whitelist()
def get_charts_for_country(country, with_standard=False):
    charts = erp_coa.get_charts_for_country(country, with_standard=with_standard) or []
    if (country or "").strip().lower() in ("serbia", "srbija", "rs"):
        if RS_CHART_NAME in charts:
            charts.remove(RS_CHART_NAME)
        charts.insert(0, RS_CHART_NAME)
    return charts


@frappe.whitelist()
def get_chart(chart_template, existing_company=None):
    if chart_template == RS_CHART_NAME:
        return load_rs_chart()
    return erp_coa.get_chart(chart_template, existing_company=existing_company)
