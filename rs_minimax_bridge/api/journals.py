import re
from collections import defaultdict

import frappe
from frappe.utils import flt, get_first_day, get_last_day, nowdate
from rs_minimax_bridge.api.client import MinimaxClient
from rs_minimax_bridge.api.master_data import get_currency_id

# Podrazumevani 4-cifreni kontni prefiksi za mesecni zbirni nalog zarada (PPP-PD) i amortizacije
DEFAULT_PAYROLL_DEPR_PREFIXES = ("52", "54", "45", "02", "01")
# Konta za mesecni zbirni nalog COGS i kursnih razlika (ERPNext -> Minimax)
DEFAULT_COGS_FX_ACCOUNTS = ("5010", "5012", "1320", "5630", "5631", "6630")


def _extract_account_code(raw_name: str) -> str:
	m = re.match(r"^\s*(\d{3,6})", str(raw_name or ""))
	return m.group(1) if m else ""


def aggregate_journal_entries_anonymized(entries: list[dict], account_prefixes=DEFAULT_PAYROLL_DEPR_PREFIXES) -> list[dict]:
	"""
	D4.2: Agregira stavke naloga iz Minimax-a (bez ExternalId) po 4-cifrenom kontu
	ISKLJUCIVO zbirno, bez ikakvih licnih podataka zaposlenih (Employee se potpuno ignorise).
	"""
	totals = defaultdict(lambda: {"debit": 0.0, "credit": 0.0})
	prefixes = tuple(str(p) for p in account_prefixes)

	for row in entries or []:
		if (row.get("ExternalId") or "").strip():
			continue

		acc_obj = row.get("Account") or {}
		code = _extract_account_code(acc_obj.get("Name") or acc_obj.get("Code") or "")
		if not code:
			continue
		if prefixes and not code.startswith(prefixes):
			continue

		debit = flt(row.get("DebitInDomesticCurrency") or row.get("Debit") or 0)
		credit = flt(row.get("CreditInDomesticCurrency") or row.get("Credit") or 0)
		if debit == 0 and credit == 0:
			continue

		totals[code]["debit"] += debit
		totals[code]["credit"] += credit

	result = []
	for code in sorted(totals.keys()):
		net = round(totals[code]["debit"] - totals[code]["credit"], 2)
		if abs(net) < 0.01:
			continue
		result.append(
			{
				"account_code": code,
				"debit": net if net > 0 else 0.0,
				"credit": abs(net) if net < 0 else 0.0,
			}
		)
	return result


@frappe.whitelist()
def pull_monthly_summary_journal(date_from: str = None, date_to: str = None):
	"""
	D4.2 (1x mesecno): Preuzima naloge za amortizaciju i zarade (PPP-PD) iz Minimax-a
	(GET journals/journal-entries, bez ExternalId) i pravi jedan zbirni Draft Journal Entry u ERPNext-u.
	"""
	frappe.has_permission("Journal Entry", "create", throw=True)
	settings = frappe.get_single("Minimax Settings")
	if not settings.enabled or not settings.company:
		frappe.throw("Integracija nije ukljucena ili kompanija nije podesena u Minimax Settings.")

	d_from = (date_from or str(get_first_day(nowdate())))[:10]
	d_to = (date_to or str(get_last_day(d_from)))[:10]

	client = MinimaxClient()
	res = client.request(
		"GET",
		"journals/journal-entries",
		params={"DateFrom": d_from, "DateTo": d_to, "PageSize": 500},
		log_sync=False,
	)
	rows = (res or {}).get("Rows") or []
	aggregated = aggregate_journal_entries_anonymized(rows)

	if not aggregated:
		return {"status": "empty", "fetched": len(rows), "message": "Nema stavki zarada/amortizacije za izabrani period."}

	je_accounts = []
	unmapped_codes = []
	for item in aggregated:
		erp_acc = frappe.db.get_value(
			"Account",
			{"company": settings.company, "account_number": item["account_code"], "is_group": 0},
			"name",
		)
		if not erp_acc:
			unmapped_codes.append(item["account_code"])
			continue
		je_accounts.append(
			{
				"account": erp_acc,
				"debit_in_account_currency": item["debit"],
				"credit_in_account_currency": item["credit"],
			}
		)

	if not je_accounts:
		return {"status": "unmapped", "unmapped_codes": unmapped_codes}

	je = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"voucher_type": "Journal Entry",
			"company": settings.company,
			"posting_date": d_to,
			"user_remark": f"Minimax mesecni zbirni nalog (zarade/amortizacija, bez licnih podataka) {d_from} .. {d_to}",
			"accounts": je_accounts,
		}
	)
	je.insert(ignore_permissions=True)
	frappe.db.commit()

	return {
		"status": "ok",
		"journal_entry": je.name,
		"rows_created": len(je_accounts),
		"unmapped_codes": unmapped_codes,
	}


def check_cogs_export_preconditions(company: str, date_from: str, date_to: str) -> list[str]:
	"""
	Predohranitelj pre izvoza mesecnog COGS naloga u Minimax:
	Proverava da nema nezavrsenih Repost Item Valuation niti otvorenih nacrta Landed Cost Voucher-a
	(zastita od 'tihog drifta' konta 1320 jer se Journal Entry ne repostuje automatski).
	"""
	blockers = []
	pending_reposts = frappe.db.count(
		"Repost Item Valuation",
		{"company": company, "status": ["in", ["Queued", "In Progress"]], "docstatus": 1},
	)
	if pending_reposts:
		blockers.append(
			f"Postoji {pending_reposts} nezavrsenih zadataka <b>Repost Item Valuation</b> za {company}. "
			"Sacekajte zavrsetak revalorizacije pre zatvaranja meseca."
		)

	draft_lcvs = frappe.db.count(
		"Landed Cost Voucher",
		{"company": company, "docstatus": 0, "posting_date": ["between", [date_from, date_to]]},
	)
	if draft_lcvs:
		blockers.append(
			f"Postoji {draft_lcvs} neproknjizenih (Draft) <b>Landed Cost Voucher</b> dokumenata u periodu {date_from}..{date_to}."
		)
	return blockers


@frappe.whitelist()
def push_monthly_cogs_journal(date_from: str = None, date_to: str = None, dry_run: int = 0):
	"""
	Salje 1 zbirni nacrt naloga (POST journals, Status='O') u Minimax za COGS (5010/5012/1320)
	i kursne razlike (5630/5631/6630) za izabrani mesec.
	"""
	frappe.has_permission("Journal Entry", "read", throw=True)
	settings = frappe.get_single("Minimax Settings")
	if not settings.enabled or not settings.company:
		frappe.throw("Integracija nije ukljucena ili kompanija nije podesena u Minimax Settings.")

	d_from = (date_from or str(get_first_day(nowdate())))[:10]
	d_to = (date_to or str(get_last_day(d_from)))[:10]

	blockers = check_cogs_export_preconditions(settings.company, d_from, d_to)
	if blockers:
		frappe.throw("<b>Izvoz COGS naloga je blokiran:</b><br>• " + "<br>• ".join(blockers), title="COGS Pre-Check")

	gl_rows = frappe.db.sql(
		"""
		SELECT acc.account_number, SUM(gle.debit) AS debit, SUM(gle.credit) AS credit
		FROM `tabGL Entry` gle
		JOIN `tabAccount` acc ON acc.name = gle.account
		WHERE gle.company = %s
		  AND gle.is_cancelled = 0
		  AND gle.posting_date BETWEEN %s AND %s
		  AND acc.account_number IN %s
		GROUP BY acc.account_number
		""",
		(settings.company, d_from, d_to, DEFAULT_COGS_FX_ACCOUNTS),
		as_dict=True,
	)

	if not gl_rows:
		return {"status": "empty", "message": f"Nema prometa COGS/kursnih razlika u periodu {d_from}..{d_to}."}

	client = MinimaxClient()
	mm_accounts = (client.request_cached("accounts", params={"PageSize": 500}, ttl=21600) or {}).get("Rows") or []
	mm_acc_by_code = {str(a.get("Code") or "").strip(): int(a["AccountId"]) for a in mm_accounts if a.get("AccountId")}
	rsd_id = get_currency_id(client, "RSD")

	entries_payload = []
	missing_in_mm = []
	for r in gl_rows:
		code = str(r.account_number or "").strip()
		net = round(flt(r.debit) - flt(r.credit), 2)
		if abs(net) < 0.01:
			continue
		if code not in mm_acc_by_code:
			missing_in_mm.append(code)
			continue
		entries_payload.append(
			{
				"ExternalId": f"ERPNEXT-COGS-{d_from[:7]}-{code}",
				"JournalEntryDate": f"{d_to}T00:00:00",
				"Account": {"ID": mm_acc_by_code[code]},
				"Currency": {"ID": rsd_id},
				"Description": f"ERPNext mesecni zbirni COGS/FX ({d_from}..{d_to})",
				"Debit": net if net > 0 else 0.0,
				"Credit": abs(net) if net < 0 else 0.0,
				"DebitInDomesticCurrency": net if net > 0 else 0.0,
				"CreditInDomesticCurrency": abs(net) if net < 0 else 0.0,
			}
		)

	payload = {
		"JournalDate": f"{d_to}T00:00:00",
		"Description": f"ERPNext mesecni zbirni COGS i kursne razlike {d_from[:7]}",
		"Status": "O",
		"JournalEntries": entries_payload,
	}

	if frappe.utils.cint(dry_run) or not entries_payload:
		return {"status": "dry_run", "missing_in_minimax": missing_in_mm, "payload": payload}

	journal_id = client.create_and_get_id(
		"journals",
		payload,
		id_field="JournalId",
		ref_doctype="Minimax Settings",
		ref_name="Minimax Settings",
	)
	return {"status": "ok", "minimax_journal_id": journal_id, "missing_in_minimax": missing_in_mm}
