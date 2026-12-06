import unittest
from unittest.mock import patch

import frappe
from rs_minimax_bridge.api.client import mask_secrets
from rs_minimax_bridge.api.guards import guard_sales_invoice_before_cancel
from rs_minimax_bridge.api.inbound import is_duplicate_purchase_invoice
from rs_minimax_bridge.api.journals import aggregate_journal_entries_anonymized, check_cogs_export_preconditions
from rs_minimax_bridge.api.pull import _map_sef_tag
from rs_minimax_bridge.api.push import extract_minimax_doc_meta
from rs_minimax_bridge.api.validator import collect_sales_invoice_preflight_errors, is_valid_rs_pib


class TestMinimaxThinBridge2(unittest.TestCase):
	def test_mask_secrets_recursive(self):
		raw = {
			"username": "api_user",
			"password": "secret",
			"nested": {"client_secret": "abc", "Access_Token": "xyz", "ok": 1},
			"items": [{"token": "t1", "keep": "v1"}],
		}
		masked = mask_secrets(raw)
		self.assertEqual(masked["username"], "api_user")
		self.assertEqual(masked["password"], "***")
		self.assertEqual(masked["nested"]["client_secret"], "***")
		self.assertEqual(masked["nested"]["Access_Token"], "***")
		self.assertEqual(masked["nested"]["ok"], 1)
		self.assertEqual(masked["items"][0]["token"], "***")
		self.assertEqual(masked["items"][0]["keep"], "v1")

	def test_rs_pib_mod11(self):
		self.assertTrue(is_valid_rs_pib("100000008"))
		self.assertFalse(is_valid_rs_pib("100000001"))
		self.assertFalse(is_valid_rs_pib("12345"))
		self.assertFalse(is_valid_rs_pib(""))

	def test_preflight_blocks_invalid_invoice(self):
		bad_doc = frappe._dict(
			update_stock=1,
			posting_date="2026-12-06",
			custom_datum_prometa="2026-11-30",
			customer=None,
			currency="EUR",
			conversion_rate=1.0,
			is_return=0,
			items=[],
		)
		errs = collect_sales_invoice_preflight_errors(bad_doc)
		joined = " ".join(errs)
		self.assertIn("Update Stock", joined)
		self.assertIn("Posting Date", joined)
		self.assertIn("Exchange Rate", joined)
		self.assertIn("stavku", joined)

	def test_extract_meta_and_sef_tags(self):
		sample = {
			"Status": "I",
			"Year": 2026,
			"InvoiceNumber": "42",
			"EInvoiceStatus": "Odobreno",
			"SefId": "SEF-999",
			"PaymentStatus": "NeplacanZapadel",
			"InvoiceValue": 12000.0,
			"RowVersion": "AAAA==",
		}
		meta = extract_minimax_doc_meta(sample)
		self.assertEqual(meta["doc_status"], "Izdat")
		self.assertEqual(meta["doc_number"], "2026-42")
		self.assertEqual(meta["payment_status"], "Dospeo (neplaceno)")
		self.assertEqual(meta["sef_id"], "SEF-999")
		self.assertEqual(_map_sef_tag(meta["sef_status"]), "SEF: Odobreno")
		self.assertEqual(_map_sef_tag("Odbijeno"), "SEF: Odbijeno")
		self.assertEqual(_map_sef_tag("Poslato"), "SEF: Poslato")

	def test_guard_blocks_cancel_when_izdat(self):
		fake_doc = frappe._dict(name="ACC-SINV-TEST-001", custom_minimax_doc_number="2026-42")
		fake_q = frappe._dict(
			name="q1",
			minimax_id="25592711",
			minimax_doc_number="2026-42",
			minimax_doc_status="Izdat",
			gov_status="",
			gov_doc_id="",
		)
		with (
			patch("rs_minimax_bridge.api.guards.frappe.db.get_single_value", return_value=1),
			patch("rs_minimax_bridge.api.guards._get_queue_row", return_value=fake_q),
		):
			with self.assertRaises(frappe.ValidationError):
				guard_sales_invoice_before_cancel(fake_doc)

	def test_received_invoice_dedup_by_pib_bill_date(self):
		with (
			patch("rs_minimax_bridge.api.inbound.frappe.db.exists", return_value=None),
			patch(
				"rs_minimax_bridge.api.inbound.frappe.get_all",
				return_value=[frappe._dict(name="PINV-001", supplier="SUP-1")],
			),
			patch("rs_minimax_bridge.api.inbound.frappe.db.get_value", return_value="100183084"),
		):
			self.assertTrue(is_duplicate_purchase_invoice("999", "100183084", "INV-55", "2026-12-01"))
			self.assertFalse(is_duplicate_purchase_invoice("999", "100000008", "INV-55", "2026-12-01"))

	def test_monthly_journal_aggregation_anonymized(self):
		sample_entries = [
			{"ExternalId": "", "Account": {"Name": "5200 - Zarade"}, "Employee": {"Name": "Petar Petrovic"}, "Debit": 100000, "Credit": 0},
			{"ExternalId": "", "Account": {"Name": "5200 - Zarade"}, "Employee": {"Name": "Ana Anic"}, "Debit": 150000, "Credit": 0},
			{"ExternalId": "ERPNEXT-01", "Account": {"Name": "5200 - Zarade"}, "Debit": 999999, "Credit": 0},
			{"ExternalId": "", "Account": {"Name": "4500 - Obaveze za zarade"}, "Debit": 0, "Credit": 250000},
		]
		agg = aggregate_journal_entries_anonymized(sample_entries)
		by_code = {x["account_code"]: x for x in agg}
		self.assertEqual(by_code["5200"]["debit"], 250000.0)
		self.assertEqual(by_code["4500"]["credit"], 250000.0)
		self.assertNotIn("employee", str(agg).lower())

	def test_cogs_preconditions_block_when_repost_pending(self):
		with patch("rs_minimax_bridge.api.journals.frappe.db.count", side_effect=[2, 1]):
			blockers = check_cogs_export_preconditions("Test IP Minimax", "2026-12-01", "2026-12-31")
			self.assertEqual(len(blockers), 2)
			self.assertIn("Repost Item Valuation", blockers[0])
			self.assertIn("Landed Cost Voucher", blockers[1])
