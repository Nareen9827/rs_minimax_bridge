import frappe
import requests
from frappe.utils import flt, nowdate

DEFAULT_CURRENCIES = ("EUR", "USD")


def _fetch_single_nbs_rate(currency_code: str, target_date: str = None) -> tuple:
    code = currency_code.lower()
    date_part = target_date if target_date else "today"
    url = f"https://kurs.resenje.org/api/v1/currencies/{code}/rates/{date_part}"

    resp = requests.get(url, timeout=15)
    if resp.status_code != 200:
        frappe.throw(f"NBS kurs API vratio status {resp.status_code} za {currency_code}: {resp.text[:200]}")

    data = resp.json()
    middle_rate = flt(data.get("exchange_middle"))
    rate_date = (data.get("date") or target_date or nowdate())[:10]
    if middle_rate <= 0:
        frappe.throw(f"Neispravan srednji kurs NBS za {currency_code}: {data}")

    return rate_date, middle_rate


@frappe.whitelist()
def fetch_nbs_exchange_rates(target_date: str = None, currencies=None):
    frappe.has_permission("Currency Exchange", "create", throw=True)

    if isinstance(currencies, str):
        cur_list = [c.strip().upper() for c in currencies.split(",") if c.strip()]
    elif currencies:
        cur_list = [str(c).strip().upper() for c in currencies]
    else:
        cur_list = list(DEFAULT_CURRENCIES)

    results = []
    for cur in cur_list:
        if not frappe.db.exists("Currency", cur) or not frappe.db.exists("Currency", "RSD"):
            continue

        rate_date, middle_rate = _fetch_single_nbs_rate(cur, target_date)
        existing = frappe.db.get_value(
            "Currency Exchange",
            {"date": rate_date, "from_currency": cur, "to_currency": "RSD"},
            "name",
        )

        if existing:
            frappe.db.set_value(
                "Currency Exchange",
                existing,
                {"exchange_rate": middle_rate, "for_buying": 1, "for_selling": 1},
            )
            action = "updated"
        else:
            frappe.get_doc({
                "doctype": "Currency Exchange",
                "date": rate_date,
                "from_currency": cur,
                "to_currency": "RSD",
                "exchange_rate": middle_rate,
                "for_buying": 1,
                "for_selling": 1,
            }).insert(ignore_permissions=True)
            action = "created"

        results.append({"currency": cur, "date": rate_date, "exchange_rate": middle_rate, "action": action})

    frappe.db.commit()
    return {"status": "ok", "rates": results}


def scheduled_fetch_nbs_rates():
    if not frappe.db.get_single_value("Minimax Settings", "custom_enable_nbs_rates"):
        return
    try:
        fetch_nbs_exchange_rates()
    except Exception:
        frappe.log_error(frappe.get_traceback(), "NBS Scheduled Exchange Rate Error")
