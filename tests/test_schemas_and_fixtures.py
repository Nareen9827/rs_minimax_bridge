"""Golden tests parsing all real JSON fixtures and verifying invoice arithmetic."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from rs_minimax_bridge_v2.domain.invoice_math import (
	compute_row_price_with_vat,
	compute_row_value,
	reconcile_grand_total,
	summarize_issued_invoice_math,
)
from rs_minimax_bridge_v2.minimax.schemas import (
	Customer,
	IssuedInvoice,
	Item,
	PaymentMethod,
	PdfAttachment,
	ReceivedInvoice,
	ReportTemplate,
	VatRate,
	clean_str,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
TEST_ORG_DIR = FIXTURES_DIR / "test_org"


def _load_json(path: Path):
	return json.loads(path.read_text(encoding="utf-8"))


class TestSchemasAndGoldenMath(unittest.TestCase):
	def test_parse_all_issued_invoice_fixtures_and_verify_math(self):
		files = [
			FIXTURES_DIR / "issued_invoice_regular_paid.json",
			FIXTURES_DIR / "issued_invoice_unpaid_overdue.json",
			FIXTURES_DIR / "issued_invoice_proforma.json",
			FIXTURES_DIR / "issued_invoice_advance.json",
			FIXTURES_DIR / "issued_invoice_final_advance_partial.json",
			FIXTURES_DIR / "issued_invoice_final_advance_full.json",
		]
		for path in files:
			raw = _load_json(path)
			inv = IssuedInvoice.from_dict(raw)
			summary = summarize_issued_invoice_math(inv)
			self.assertTrue(
				reconcile_grand_total(summary.expected_invoice_value, inv.invoice_value),
				f"InvoiceValue mismatch in {path.name}: {summary.expected_invoice_value} vs {inv.invoice_value}",
			)
			for row in inv.rows:
				expected_val = compute_row_value(row.price, row.quantity, row.discount_percent)
				self.assertAlmostEqual(expected_val, row.value, places=2, msg=path.name)
				if row.quantity > 0:
					self.assertAlmostEqual(
						compute_row_price_with_vat(row.price, row.vat_percent),
						row.price_with_vat,
						places=2,
						msg=path.name,
					)
			if inv.payment_methods:
				pm_sum = round(sum(pm.amount for pm in inv.payment_methods), 2)
				self.assertAlmostEqual(pm_sum, summary.expected_remaining_to_pay, places=2, msg=path.name)

	def test_parse_test_org_draft_issued_and_partial(self):
		draft = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t3_draft.json")["body"])
		self.assertEqual(draft.status, "O")
		self.assertIsNone(draft.display_number)
		self.assertEqual(draft.notes, "ERPNEXT-PROBE-T3")

		issued = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t4_issued.json")["body"])
		self.assertEqual(issued.status, "I")
		self.assertEqual(issued.display_number, "2026-12")
		summary = summarize_issued_invoice_math(issued)
		self.assertEqual(summary.expected_invoice_value, 2160.0)
		self.assertEqual(issued.invoice_value, 2160.0)

		partial = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t6_partial_detail.json")["body"])
		self.assertEqual(partial.paid_value, 1000.0)
		self.assertEqual(partial.payment_status, "DelnoPlacanNezapadel")

	def test_parse_received_invoice_and_reference_fixtures(self):
		rcv_list = _load_json(TEST_ORG_DIR / "t8_list.json")["body"]["Rows"]
		rcv = ReceivedInvoice.from_dict(rcv_list[0])
		self.assertEqual(rcv.document_reference, "TEST-ULAZ-001")
		self.assertEqual(rcv.invoice_amount, 1200.0)

		rcv_detail = ReceivedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t8_detail.json")["body"])
		self.assertEqual(rcv_detail.received_invoice_id, 37976941)

		items_list = _load_json(TEST_ORG_DIR / "t2_items.json")["body"]["Rows"]
		parsed_items = [Item.from_dict(r) for r in items_list]
		self.assertEqual(parsed_items[0].name, "test item")

		items_ref = _load_json(FIXTURES_DIR / "items_reference.json")
		self.assertEqual(len([Item.from_dict(r) for r in items_ref]), len(items_ref))

		customers_ref = _load_json(FIXTURES_DIR / "customers_reference.json")
		self.assertEqual(len([Customer.from_dict(r) for r in customers_ref]), len(customers_ref))

		vat_rates = [VatRate.from_dict(r) for r in _load_json(TEST_ORG_DIR / "t2_vatrates.json")["body"]["Rows"]]
		self.assertEqual({v.code: v.percent for v in vat_rates}["S"], 20.0)

		pms = [PaymentMethod.from_dict(r) for r in _load_json(TEST_ORG_DIR / "t2_payment_methods.json")["body"]["Rows"]]
		self.assertTrue(any(pm.is_default for pm in pms))

		tpls = [ReportTemplate.from_dict(r) for r in _load_json(TEST_ORG_DIR / "t2_report_templates.json")["body"]["Rows"]]
		self.assertTrue(any(t.display_type == "DO" for t in tpls))

		pdf = PdfAttachment.from_dict(_load_json(TEST_ORG_DIR / "t12_generatepdf.json")["body"]["Data"])
		self.assertGreater(len(pdf.attachment_data_b64), 1000)

	def test_clean_str_removes_control_chars_and_trailing_spaces(self):
		self.assertEqual(clean_str("NAMUR 24V\b DC "), "NAMUR 24V DC")
		self.assertEqual(clean_str("COMPANY DOO "), "COMPANY DOO")
		self.assertIsNone(clean_str(None))

	def test_parse_pdv_2027_and_sef_diagnostic_fields_from_fixtures(self):
		reg = IssuedInvoice.from_dict(_load_json(FIXTURES_DIR / "issued_invoice_regular_paid.json"))
		self.assertEqual(reg.date_issued, "2026-10-06T00:00:00")
		self.assertEqual(reg.date_transaction, "2026-10-05T00:00:00")
		self.assertEqual(reg.date_transaction_from, "2026-10-05T00:00:00")
		self.assertEqual(reg.invoice_for_period, "N")
		self.assertEqual(reg.forward_to_sef, "Eracun")
		self.assertIsNotNone(reg.einvoice_attachment)
		self.assertEqual(reg.einvoice_attachment.name, "IF-2026-1-Eracun.xml")

		final_adv = IssuedInvoice.from_dict(
			_load_json(FIXTURES_DIR / "issued_invoice_final_advance_partial.json")
		)
		self.assertEqual(final_adv.original_document_type, "AAB")
		self.assertEqual(final_adv.original_document_date, "2026-10-12T00:00:00")
		self.assertEqual(final_adv.document_reference, "PF-2026-5")

		t4 = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t4_issued.json")["body"])
		self.assertIsNone(t4.forward_to_sef)
		self.assertIsNone(t4.einvoice_attachment)

	def test_parse_t20_demo_sef_and_fx_fixtures_and_verify_math(self):
		# 1A-v2: SeNePripravlja + ForwardToSEF=Eracun -> PDF only, no EInvoice XML
		f1a = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t20_1a_v2_issue.json")["body"]["Data"])
		self.assertEqual(f1a.status, "I")
		self.assertEqual(f1a.forward_to_sef, "Eracun")
		self.assertIsNone(f1a.einvoice_attachment)
		self.assertTrue(reconcile_grand_total(summarize_issued_invoice_math(f1a).expected_invoice_value, f1a.invoice_value))

		# 1B-v2: Ponudnik + ForwardToSEF=Eracun -> EInvoice XML generated
		f1b = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t20_1b_v2_issue.json")["body"]["Data"])
		self.assertEqual(f1b.status, "I")
		self.assertEqual(f1b.forward_to_sef, "Eracun")
		self.assertIsNotNone(f1b.einvoice_attachment)
		self.assertEqual(f1b.einvoice_attachment.name, "2026-15-Eracun.xml")

		# 2A-v2: Cross-month DateIssued vs DateTransaction
		f2a = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t20_2a_v2_issue.json")["body"]["Data"])
		self.assertEqual(f2a.date_issued, "2026-12-09T00:00:00")
		self.assertEqual(f2a.date_transaction, "2026-11-30T00:00:00")
		self.assertEqual(f2a.invoice_for_period, "N")

		# 2B-v2: Mixed 0% VAT (O + N)
		f2b = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t20_2b_v2_issue.json")["body"]["Data"])
		self.assertEqual(f2b.invoice_value, 2000.0)
		self.assertTrue(reconcile_grand_total(summarize_issued_invoice_math(f2b).expected_invoice_value, f2b.invoice_value))

		# 2C: Source document reference AAB
		f2c = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t20_2c_issue.json")["body"]["Data"])
		self.assertEqual(f2c.original_document_type, "AAB")
		self.assertEqual(f2c.document_reference, "PF-2026-TEST")

		# 3A: EUR invoice (ExchangeRate 117.15) -> InvoiceValue in RSD, PaymentMethod.Amount in EUR
		f3a = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t20_3a_issue.json")["body"]["Data"])
		self.assertEqual(f3a.exchange_rate, 117.15)
		self.assertEqual(f3a.invoice_value, 14058.0)
		sum3a = summarize_issued_invoice_math(f3a)
		self.assertEqual(sum3a.expected_invoice_value, 14058.0)
		self.assertEqual(sum3a.expected_remaining_to_pay, 120.0)
		self.assertTrue(reconcile_grand_total(sum3a.expected_invoice_value, f3a.invoice_value))

		# 3B-PF: Proforma has InvoiceType P and ForwardToSEF=None
		f3p = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t20_3b_pf_issue.json")["body"]["Data"])
		self.assertEqual(f3p.invoice_type, "P")
		self.assertIsNone(f3p.forward_to_sef)

		# 3B-AV-v2: Advance invoice with ItemType=A -> InvoiceValue=0.0, PaymentStatus=Avans
		f3av = IssuedInvoice.from_dict(_load_json(TEST_ORG_DIR / "t20_3b_av_v2_issue.json")["body"]["Data"])
		self.assertEqual(f3av.invoice_value, 0.0)
		self.assertEqual(f3av.payment_status, "Avans")
		self.assertEqual(summarize_issued_invoice_math(f3av).expected_invoice_value, 0.0)
