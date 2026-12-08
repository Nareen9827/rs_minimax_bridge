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
