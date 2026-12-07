import re
import frappe
from frappe.utils import cint, flt, getdate
from rs_minimax_bridge.api.master_data import find_customer_address


def is_valid_rs_pib(pib: str) -> bool:
	"""Provera 9-cifrenog srpskog PIB-a po algoritmu Modul 11 (ISO 7064, MOD 11,10)."""
	digits = re.sub(r"\D", "", str(pib or ""))
	if len(digits) != 9:
		return False
	rem = 10
	for ch in digits[:8]:
		rem = (rem + int(ch)) % 10
		if rem == 0:
			rem = 10
		rem = (rem * 2) % 11
	control = (11 - rem) % 10
	return control == int(digits[8])


def _is_serbia(country_name: str) -> bool:
	val = (country_name or "").strip().lower()
	return val in ("", "rs", "serbia", "srbija", "republika srbija", "republic of serbia")


def collect_sales_invoice_preflight_errors(doc) -> list[str]:
	"""Lokalne Pre-Flight provere pre Submit-a (0 API poziva pri gresci)."""
	errors = []

	settings = frappe.get_single("Minimax Settings")
	if not settings.organisation_id:
		errors.append("U <b>Minimax Settings</b> nije unet <b>Organisation ID</b>.")
	if not settings.client_id or not settings.username:
		errors.append("U <b>Minimax Settings</b> nisu popunjeni API kredencijali (Client ID / Username).")

	# Zakon #2: Izolacija magacina od racuna (Update Stock mora biti 0)
	if cint(getattr(doc, "update_stock", 0)) != 0:
		errors.append(
			"Opcija <b>Update Stock</b> na Sales Invoice mora biti iskljucena (0). "
			"Roba se skida sa magacina iskljucivo kroz <b>Delivery Note (Otpremnica)</b>."
		)

	# Uskladjenost datuma (Posting Date i Datum prometa u istom PDV/obracunskom mesecu)
	posting_date = getattr(doc, "posting_date", None)
	datum_prometa = getattr(doc, "custom_datum_prometa", None) or posting_date
	if posting_date and datum_prometa:
		if str(getdate(posting_date))[:7] != str(getdate(datum_prometa))[:7]:
			errors.append(
				f"<b>Posting Date</b> ({posting_date}) i <b>Datum prometa</b> ({datum_prometa}) "
				"moraju biti u istom mesecu radi uskladjenosti PDV i knjigovodstvenog perioda."
			)

	# Provera kupca, PIB mod 11, adrese i B2G (JBKJS + po_no)
	customer_name = getattr(doc, "customer", None)
	if not customer_name:
		errors.append("Nije izabran kupac (Customer).")
	else:
		cust = frappe.db.get_value(
			"Customer",
			customer_name,
			[
				"customer_name",
				"customer_type",
				"tax_id",
				"customer_primary_address",
				"territory",
				"custom_jbkjs",
			],
			as_dict=True,
		)
		if not cust:
			errors.append(f"Kupac <b>{customer_name}</b> ne postoji u bazi.")
		else:
			addr = find_customer_address(
				customer_name,
				cust.customer_primary_address,
				getattr(doc, "customer_address", None),
			)
			if not addr or not (addr.address_line1 and addr.city):
				errors.append(
					f"Kupac <b>{cust.customer_name}</b> nema kompletnu adresu (ulica i grad su obavezni za Minimax/SEF)."
				)

			country = (addr.country if addr else None) or cust.territory or "Serbia"
			is_individual = cust.customer_type == "Individual"
			if _is_serbia(country) and not is_individual:
				pib = (cust.tax_id or "").strip()
				if not is_valid_rs_pib(pib):
					errors.append(
						f"Neispravan PIB kupca <b>{cust.customer_name}</b> ('{pib or 'prazno'}'). "
						"Mora sadrzati tacno 9 cifara i proci kontrolu po modulu 11."
					)

			jbkjs = (getattr(cust, "custom_jbkjs", None) or "").strip()
			if jbkjs:
				if not re.fullmatch(r"\d{5}", jbkjs):
					errors.append(f"JBKJS kupca <b>{cust.customer_name}</b> ('{jbkjs}') mora imati tacno 5 cifara.")
				if not (getattr(doc, "po_no", None) or "").strip():
					errors.append(
						f"Kupac <b>{cust.customer_name}</b> je budzetski korisnik (JBKJS: {jbkjs}) — "
						"obavezan je unos broja ugovora/narudzbenice u polje <b>Customer's Purchase Order (PO No)</b>."
					)

	# Devizni racuni: obavezan potvrdjen NBS kurs na datum prometa / knjizenja
	currency = (getattr(doc, "currency", None) or "RSD").upper()
	if currency != "RSD":
		rate = flt(getattr(doc, "conversion_rate", 0))
		if rate <= 0 or rate == 1.0:
			errors.append(
				f"Za devizni racun ({currency}) kurs (Exchange Rate) mora biti validan i razlicit od 1.0."
			)
		check_date = str(getdate(datum_prometa or posting_date))
		has_nbs = frappe.db.exists(
			"Currency Exchange",
			{"from_currency": currency, "to_currency": "RSD", "date": check_date, "for_selling": 1},
		) or frappe.db.exists(
			"Currency Exchange",
			{"from_currency": currency, "to_currency": "RSD", "date": check_date},
		)
		if not has_nbs:
			errors.append(
				f"Ne postoji potvrdjen NBS kurs u <b>Currency Exchange</b> za {currency} -> RSD na datum {check_date}."
			)

	# Provera stavki (poreski neutralno: 0% PDV bez poreskog sablona je potpuno dozvoljeno)
	items = doc.get("items") or []
	is_return = bool(cint(getattr(doc, "is_return", 0)))
	if not items:
		errors.append("Racun mora imati najmanje jednu stavku.")
	if is_return and not getattr(doc, "return_against", None):
		errors.append("Za knjizno odobrenje (Credit Note) mora biti izabran osnovni racun (Return Against).")

	for idx, row in enumerate(items, start=1):
		qty = flt(getattr(row, "qty", 0))
		if is_return and qty >= 0:
			errors.append(f"Stavka #{idx} ({row.item_code}): za Credit Note kolicina mora biti negativna.")
		elif not is_return and qty <= 0:
			errors.append(f"Stavka #{idx} ({row.item_code}): kolicina mora biti veca od 0.")

	return errors


def validate_sales_invoice_before_submit(doc, method=None):
	"""Hook before_submit na Sales Invoice."""
	if not frappe.db.get_single_value("Minimax Settings", "enabled"):
		return
	if getattr(doc, "flags", None) and doc.flags.get("from_minimax_failover"):
		return

	if not getattr(doc, "custom_datum_prometa", None) and getattr(doc, "posting_date", None):
		doc.custom_datum_prometa = doc.posting_date

	errors = collect_sales_invoice_preflight_errors(doc)
	if errors:
		bullet_list = "<br>• ".join(errors)
		frappe.throw(
			f"<b>Pre-Flight provera za Minimax RS nije prosla:</b><br>• {bullet_list}",
			title="Minimax Pre-Flight Blokada",
		)
