"""Tests for generic payload mappers, inbound mappers, DocType schemas, and zero-hardcoded-IDs guard."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from rs_minimax_bridge_v2.domain.inbound_mapper import (
	build_purchase_invoice_draft_spec,
	discover_organisation_defaults,
	match_vat_rate,
)
from rs_minimax_bridge_v2.domain.invoice_mapper import (
	CustomerBuildInput,
	InvoiceBuildInput,
	InvoiceLineInput,
	ItemBuildInput,
	OrgDefaults,
	build_customer_payload,
	build_issued_invoice_payload,
	build_item_payload,
)
from rs_minimax_bridge_v2.domain.invoice_math import round2
from rs_minimax_bridge_v2.domain.status_sync import (
	NormalizedPaymentStatus,
	evaluate_invoice_sync,
)
from rs_minimax_bridge_v2.minimax.schemas import (
	Currency,
	IssuedInvoice,
	PaymentMethod,
	ReceivedInvoice,
	ReportTemplate,
	VatRate,
)
from rs_minimax_bridge_v2.setup import CUSTOM_FIELDS

APP_PKG_DIR = Path(__file__).resolve().parent.parent / "rs_minimax_bridge_v2"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
TEST_ORG_DIR = FIXTURES_DIR / "test_org"


class TestDomainMapperAndSync(unittest.TestCase):
	def setUp(self):
		self.defaults = OrgDefaults(
			currency_id=2,
			issued_invoice_report_template_id=101,
			proforma_report_template_id=102,
			advance_report_template_id=104,
			delivery_note_report_template_id=103,
			default_document_numbering_id=201,
			proforma_document_numbering_id=202,
			advance_document_numbering_id=204,
			default_warehouse_id=301,
			default_payment_method_id=401,
			default_country_id=3,
		)

	def test_decimal_round_half_up(self):
		self.assertEqual(round2(1.005), 1.01)
		self.assertEqual(round2(379719.48 + 162736.92), 542456.4)

	def test_stock_vs_service_vs_advance_warehouse_handling(self):
		payload = build_issued_invoice_payload(
			InvoiceBuildInput(
				customer_id=555,
				date_issued="2026-12-08",
				date_transaction="2026-12-08",
				date_due="2026-12-15",
				grand_total=1200.0,
				paid_amount=1200.0,
				lines=[
					InvoiceLineInput(
						item_id=701,
						quantity=1.0,
						price_net=1500.0,
						vat_rate_id=4,
						vat_percent=20.0,
						is_stock_item=True,
					),
					InvoiceLineInput(
						item_id=702,
						quantity=1.0,
						price_net=500.0,
						vat_rate_id=4,
						vat_percent=20.0,
						is_stock_item=False,
					),
					InvoiceLineInput(
						item_id=703,
						quantity=1.0,
						price_net=1000.0,
						vat_rate_id=4,
						vat_percent=20.0,
						advance_payment_row_id=9999,
					),
				],
			),
			self.defaults,
		)
		self.assertNotIn("ForwardToSEF", payload)
		rows = payload["IssuedInvoiceRows"]
		# Stock row gets default warehouse
		self.assertEqual(rows[0]["Warehouse"], {"ID": 301})
		# Service row MUST omit Warehouse even when org has default_warehouse_id
		self.assertNotIn("Warehouse", rows[1])
		# Advance deduction row has Quantity=-1, VatAccountingType="3.9", no Warehouse
		self.assertEqual(rows[2]["Quantity"], -1.0)
		self.assertEqual(rows[2]["VatAccountingType"], "3.9")
		self.assertNotIn("Warehouse", rows[2])
		self.assertEqual(rows[2]["AdvancePaymentIssuedInvoiceRow"], {"ID": 9999})
		# 100% paid via advance -> empty payment methods list
		self.assertEqual(payload["IssuedInvoicePaymentMethods"], [])

	def test_build_proforma_and_advance_use_dedicated_templates_and_numberings(self):
		proforma = build_issued_invoice_payload(
			InvoiceBuildInput(
				customer_id=555,
				date_issued="2026-12-08",
				date_transaction="2026-12-08",
				date_due="2026-12-15",
				grand_total=1200.0,
				invoice_type="P",
				lines=[InvoiceLineInput(item_id=777, quantity=1.0, price_net=1000.0, vat_rate_id=4, vat_percent=20.0)],
			),
			self.defaults,
		)
		self.assertEqual(proforma["InvoiceType"], "P")
		self.assertEqual(proforma["IssuedInvoiceReportTemplate"]["ID"], 102)
		self.assertEqual(proforma["DocumentNumbering"]["ID"], 202)

		advance = build_issued_invoice_payload(
			InvoiceBuildInput(
				customer_id=555,
				date_issued="2026-12-08",
				date_transaction="2026-12-08",
				date_due="2026-12-08",
				grand_total=1200.0,
				is_advance_invoice=True,
				lines=[InvoiceLineInput(item_id=778, quantity=1.0, price_net=1000.0, vat_rate_id=4, vat_percent=20.0)],
			),
			self.defaults,
		)
		self.assertEqual(advance["IssuedInvoiceReportTemplate"]["ID"], 104)
		self.assertEqual(advance["DocumentNumbering"]["ID"], 204)
		self.assertEqual(advance["IssuedInvoiceRows"][0]["VatAccountingType"], "3.9")
		self.assertEqual(advance["IssuedInvoicePaymentMethods"][0]["AlreadyPaid"], "D")

	def test_build_customer_domestic_vs_foreign_and_item_payloads(self):
		dom = build_customer_payload(
			CustomerBuildInput(name="Domestic DOO", tax_number="123456789"),
			self.defaults,
		)
		self.assertEqual(dom["Country"]["ID"], 3)
		self.assertEqual(dom["EInvoiceIssuing"], "SeNePripravlja")

		explicit = build_customer_payload(
			CustomerBuildInput(name="Domestic Ponudnik DOO", tax_number="123456789", einvoice_issuing="Ponudnik"),
			self.defaults,
		)
		self.assertEqual(explicit["EInvoiceIssuing"], "Ponudnik")

		foreign = build_customer_payload(
			CustomerBuildInput(name="Foreign GmbH", country_id=500, tax_number=None),
			self.defaults,
		)
		self.assertEqual(foreign["Country"]["ID"], 500)
		self.assertEqual(foreign["EInvoiceIssuing"], "SeNePripravlja")

		item = build_item_payload(
			ItemBuildInput(name="Widget", code="W-1", vat_rate_id=4),
			self.defaults,
		)
		self.assertEqual(item["Title"], "Widget")
		self.assertEqual(item["Name"], "Widget")

	def test_inbound_spec_and_default_discovery_from_real_fixtures(self):
		rcv_raw = json.loads((TEST_ORG_DIR / "t8_list.json").read_text(encoding="utf-8"))["body"]["Rows"][0]
		spec = build_purchase_invoice_draft_spec(ReceivedInvoice.from_dict(rcv_raw))
		self.assertEqual(spec.bill_no, "TEST-ULAZ-001")
		self.assertEqual(spec.total_amount, 1200.0)
		self.assertEqual(spec.bill_date, "2026-12-08")
		self.assertEqual(spec.due_date, "2026-12-15")

		currencies = [
			Currency.from_dict(r)
			for r in json.loads((FIXTURES_DIR / "currencies_key.json").read_text(encoding="utf-8"))
		]
		templates = [
			ReportTemplate.from_dict(r)
			for r in json.loads((TEST_ORG_DIR / "t2_report_templates.json").read_text(encoding="utf-8"))["body"]["Rows"]
		]
		pms = [
			PaymentMethod.from_dict(r)
			for r in json.loads((TEST_ORG_DIR / "t2_payment_methods.json").read_text(encoding="utf-8"))["body"]["Rows"]
		]
		vat_rates = [
			VatRate.from_dict(r)
			for r in json.loads((TEST_ORG_DIR / "t2_vatrates.json").read_text(encoding="utf-8"))["body"]["Rows"]
		]

		discovered = discover_organisation_defaults(
			company_currency_code="RSD",
			currencies=currencies,
			report_templates=templates,
			payment_methods=pms,
			warehouses=[],
			numberings=[],
		)
		self.assertEqual(discovered.currency_id, 2)
		self.assertIsNotNone(discovered.issued_invoice_template_id)
		self.assertIsNotNone(discovered.proforma_template_id)
		self.assertIsNotNone(discovered.delivery_note_template_id)
		self.assertIsNotNone(discovered.default_payment_method_id)
		self.assertIsNone(discovered.default_warehouse_id)

		self.assertEqual(match_vat_rate(vat_rates, tax_percent=20.0).code, "S")
		self.assertEqual(match_vat_rate(vat_rates, tax_percent=10.0).code, "Z")
		self.assertEqual(match_vat_rate(vat_rates, tax_percent=0.0, preferred_zero_code="O").code, "O")

	def test_status_sync_unchanged_and_partial_payment(self):
		issued = IssuedInvoice.from_dict(
			json.loads((TEST_ORG_DIR / "t4_issued.json").read_text(encoding="utf-8"))["body"]
		)
		unchanged = evaluate_invoice_sync(
			local_row_version=issued.row_version,
			local_paid_value=0.0,
			remote=issued,
			payment_source="minimax",
		)
		self.assertFalse(unchanged.changed)
		self.assertFalse(unchanged.should_create_payment_entry)

		partial_rows = json.loads((TEST_ORG_DIR / "t6_list_partial.json").read_text(encoding="utf-8"))["body"]["Rows"]
		partial = next(IssuedInvoice.from_dict(r) for r in partial_rows if r["IssuedInvoiceId"] == 25760895)

		decision_minimax = evaluate_invoice_sync(
			local_row_version=issued.row_version,
			local_paid_value=0.0,
			remote=partial,
			payment_source="minimax",
		)
		self.assertTrue(decision_minimax.changed)
		self.assertEqual(decision_minimax.payment_status, NormalizedPaymentStatus.PARTIAL)
		self.assertEqual(decision_minimax.payment_delta, 1000.0)
		self.assertTrue(decision_minimax.should_create_payment_entry)

		decision_bank = evaluate_invoice_sync(
			local_row_version=issued.row_version,
			local_paid_value=0.0,
			remote=partial,
			payment_source="bank_statement",
		)
		self.assertFalse(decision_bank.should_create_payment_entry)

	def test_doctype_schemas_and_custom_fields_are_consistent(self):
		doctype_dir = APP_PKG_DIR / "bridge_new_version" / "doctype"
		json_files = sorted(doctype_dir.glob("*/*.json"))
		self.assertEqual(len(json_files), 4)
		for jf in json_files:
			schema = json.loads(jf.read_text(encoding="utf-8"))
			field_names = [f["fieldname"] for f in schema["fields"]]
			self.assertEqual(len(field_names), len(set(field_names)), f"Duplicate fieldnames in {jf.name}")
			self.assertEqual(schema["field_order"], field_names, f"field_order mismatch in {jf.name}")

		for dt, fields in CUSTOM_FIELDS.items():
			names = [f["fieldname"] for f in fields]
			self.assertEqual(len(names), len(set(names)), f"Duplicate custom fields on {dt}")

	def test_no_hardcoded_fixture_ids_in_app_package(self):
		forbidden_ids = ("94400", "99835", "76526", "1507807", "48874", "614369", "1597052", "630320")
		for py_file in APP_PKG_DIR.rglob("*.py"):
			text = py_file.read_text(encoding="utf-8")
			for fid in forbidden_ids:
				self.assertNotIn(
					fid,
					text,
					f"Hardcoded fixture ID {fid} found in {py_file.relative_to(APP_PKG_DIR)}",
				)
