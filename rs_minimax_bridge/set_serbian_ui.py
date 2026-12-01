import frappe


def set_language_serbian():
    langs = frappe.get_all("Language", filters={"name": ["like", "sr%"]}, pluck="name")
    target_lang = "sr" if "sr" in langs else (langs[0] if langs else "sr")

    frappe.db.set_single_value("System Settings", "language", target_lang)
    for user in frappe.get_all("User", filters={"enabled": 1}, pluck="name"):
        if user != "Guest":
            frappe.db.set_value("User", user, "language", target_lang)

    frappe.db.commit()
    print(f"Jezik sistema i korisnika postavljen na: {target_lang} (dostupni: {langs})")
