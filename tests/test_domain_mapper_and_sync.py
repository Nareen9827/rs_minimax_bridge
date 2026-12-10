"""Tests for generic payload mappers, inbound mappers, DocType schemas, and zero-hardcoded-IDs guard."""

from __future__ import annotations

import importlib
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from rs_minimax_bridge_v2.domain.flows import (
	AdvanceAllocationInput,
	FlowType,
	build_advance_deduction_line,
	build_proforma_reference_for_sales_invoice,
	can_cancel_sales_invoice,
	classify_document_flow,
	classify_sales_invoice_flow,
	extract_advance_row_id_from_invoice,
	resolve_flow_policy,
	resolve_pdv_fields_with_template,
	should_auto_enqueue_quotation,
	validate_advance_payment_entry,
)
from rs_minimax_bridge_v2.domain.inbound_mapper import (
	InboundBranch,
	build_purchase_invoice_draft_spec,
	classify_inbound_branch,
	discover_organisation_defaults,
	evaluate_received_invoice_payment_delta,
	match_vat_rate,
	select_payable_account_for_currency,
	truncate_data_field,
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
	should_issue_automatically,
	validate_pdv_2027_compliance,
)
from rs_minimax_bridge_v2.domain.invoice_math import (
	calculate_draft_domestic_total,
	compute_net_from_gross,
	expected_minimax_domestic_total,
	round2,
)
from rs_minimax_bridge_v2.domain.status_sync import (
	EInvoiceAttachmentSefDetector,
	NormalizedPaymentStatus,
	evaluate_invoice_sync,
)
from rs_minimax_bridge_v2.minimax.schemas import (
	Currency,
	DocumentNumbering,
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

	def test_inbound_spec_truncates_long_names_and_derives_fx_rate(self):
		long_name = ("DRUSTVO ZA PROIZVODNJU I TRGOVINU " * 6).strip()
		self.assertGreater(len(long_name), 170)
		self.assertEqual(truncate_data_field("  hello world  ", 140), "hello world")
		self.assertFalse(truncate_data_field("a" * 139 + "  tail", 140).endswith(" "))

		long_bill = "REF-" + ("1234567890" * 15)
		fx_received = ReceivedInvoice.from_dict(
			{
				"ReceivedInvoiceId": 500001,
				"DocumentReference": long_bill,
				"Customer": {"ID": 7001, "Name": long_name},
				"Currency": {"ID": 3, "Name": "EUR"},
				"DateIssued": "2026-12-01T00:00:00",
				"DateReceived": "2026-12-02T00:00:00",
				"DateDue": "2026-12-10T00:00:00",
				"InvoiceAmount": 100.0,
				"InvoiceAmountDomesticCurrency": 11725.5,
				"InvoiceValue": 11725.5,
				"PaidValue": 0.0,
				"Status": "P",
				"PaymentStatus": "NeplacanNezapadel",
				"RowVersion": "AAAAAQ==",
			}
		)
		fx_spec = build_purchase_invoice_draft_spec(fx_received)
		self.assertLessEqual(len(fx_spec.supplier_name), 140)
		self.assertFalse(fx_spec.supplier_name.endswith(" "))
		self.assertLessEqual(len(fx_spec.bill_no), 140)
		self.assertIn(f"Full Supplier Name: {long_name}", fx_spec.remarks)
		self.assertEqual(fx_spec.currency_code, "EUR")
		self.assertEqual(fx_spec.total_amount, 100.0)
		self.assertAlmostEqual(fx_spec.exchange_rate, 117.255, places=6)

		domestic_raw = json.loads((TEST_ORG_DIR / "t8_list.json").read_text(encoding="utf-8"))["body"]["Rows"][0]
		domestic_spec = build_purchase_invoice_draft_spec(ReceivedInvoice.from_dict(domestic_raw))
		self.assertIsNone(domestic_spec.exchange_rate)
		self.assertNotIn("Full Supplier Name:", domestic_spec.remarks)

	def test_select_payable_account_for_currency(self):
		self.assertIsNone(
			select_payable_account_for_currency(
				invoice_currency="RSD",
				company_currency="RSD",
				supplier_accounts=[("4350 - Domestic", "RSD")],
				company_payable_accounts=[("4360 - Foreign", "EUR")],
			)
		)
		self.assertEqual(
			select_payable_account_for_currency(
				invoice_currency="EUR",
				company_currency="RSD",
				supplier_accounts=[("4350 - Domestic", "RSD"), ("4361 - Supplier EUR", "EUR")],
				company_payable_accounts=[("4360 - Foreign", "EUR")],
			),
			"4361 - Supplier EUR",
		)
		self.assertEqual(
			select_payable_account_for_currency(
				invoice_currency="EUR",
				company_currency="RSD",
				supplier_accounts=[("4350 - Domestic", "RSD")],
				company_payable_accounts=[("4360 - Foreign", "EUR")],
			),
			"4360 - Foreign",
		)
		self.assertIsNone(
			select_payable_account_for_currency(
				invoice_currency="USD",
				company_currency="RSD",
				supplier_accounts=[("4350 - Domestic", "RSD")],
				company_payable_accounts=[("4360 - Foreign", "EUR")],
			)
		)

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

		self.assertEqual(
			set(CUSTOM_FIELDS.keys()),
			{
				"Sales Invoice",
				"Sales Invoice Item",
				"Purchase Invoice",
				"Customer",
				"Item",
				"Quotation",
				"Item Tax Template",
				"Payment Entry",
			},
		)
		si_fields = {f["fieldname"] for f in CUSTOM_FIELDS["Sales Invoice"]}
		self.assertTrue(
			{
				"minimax_forward_to_sef_mode",
				"minimax_sync_state",
				"minimax_sync_warning",
				"minimax_date_transaction",
				"minimax_date_transaction_from",
				"minimax_zero_vat_code",
				"minimax_vat_accounting_type",
				"minimax_tax_exemption_reason_code",
				"minimax_document_reference",
				"minimax_original_document_type",
				"minimax_original_document_date",
				"minimax_forward_to_sef",
				"minimax_einvoice_xml_ready",
				"minimax_payment_reference",
			}.issubset(si_fields)
		)
		sync_state_field = next(
			f for f in CUSTOM_FIELDS["Sales Invoice"] if f["fieldname"] == "minimax_sync_state"
		)
		self.assertIn("Sync Failed", sync_state_field["options"].splitlines())
		self.assertIn("Retry Scheduled", sync_state_field["options"].splitlines())

		sii_fields = {f["fieldname"] for f in CUSTOM_FIELDS["Sales Invoice Item"]}
		self.assertTrue(
			{
				"minimax_zero_vat_code",
				"minimax_vat_accounting_type",
				"minimax_tax_exemption_reason_code",
			}.issubset(sii_fields)
		)
		cust_fields = {f["fieldname"] for f in CUSTOM_FIELDS["Customer"]}
		self.assertIn("minimax_subject_to_vat", cust_fields)
		subject_vat_field = next(
			f for f in CUSTOM_FIELDS["Customer"] if f["fieldname"] == "minimax_subject_to_vat"
		)
		self.assertIn("M", subject_vat_field["options"].splitlines())

		item_fields = {f["fieldname"] for f in CUSTOM_FIELDS["Item"]}
		self.assertIn("minimax_item_type", item_fields)

		qt_fields = {f["fieldname"] for f in CUSTOM_FIELDS["Quotation"]}
		self.assertTrue(
			{
				"minimax_skip_sync",
				"minimax_zero_vat_code",
				"minimax_id",
				"minimax_number",
				"minimax_payment_reference",
				"minimax_status",
				"minimax_sync_state",
				"minimax_sync_warning",
				"minimax_row_version",
				"minimax_synced_at",
			}.issubset(qt_fields)
		)

		itt_fields = {f["fieldname"] for f in CUSTOM_FIELDS["Item Tax Template"]}
		self.assertTrue(
			{
				"minimax_zero_vat_code",
				"minimax_vat_accounting_type",
				"minimax_tax_exemption_reason_code",
			}.issubset(itt_fields)
		)

		pe_fields = {f["fieldname"] for f in CUSTOM_FIELDS["Payment Entry"]}
		self.assertTrue(
			{
				"minimax_advance_vat_percent",
				"minimax_advance_row_id",
				"minimax_number",
				"minimax_payment_reference",
				"minimax_sync_state",
			}.issubset(pe_fields)
		)

		pi_fields = {f["fieldname"] for f in CUSTOM_FIELDS["Purchase Invoice"]}
		self.assertTrue(
			{
				"minimax_paid_value",
				"minimax_inbound_branch",
				"minimax_enrichment_source",
			}.issubset(pi_fields)
		)

		settings_schema = json.loads(
			(doctype_dir / "minimax_settings" / "minimax_settings.json").read_text(encoding="utf-8")
		)
		self.assertIn("default_zero_vat_code", settings_schema["field_order"])
		self.assertIn("require_exemption_code_for_zero_vat", settings_schema["field_order"])
		self.assertIn("default_forward_to_sef", settings_schema["field_order"])
		self.assertIn("outbound_mode", settings_schema["field_order"])
		self.assertIn("auto_issue_proforma", settings_schema["field_order"])
		self.assertIn("delete_draft_on_cancel", settings_schema["field_order"])
		self.assertIn("advance_item_code", settings_schema["field_order"])
		self.assertIn("sync_purchase_payments", settings_schema["field_order"])

		outbox_schema = json.loads(
			(doctype_dir / "minimax_outbox" / "minimax_outbox.json").read_text(encoding="utf-8")
		)
		status_field = next(f for f in outbox_schema["fields"] if f["fieldname"] == "status")
		self.assertIn("DRAFT_AWAITING_ISSUE", status_field["options"].splitlines())
		flow_field = next(f for f in outbox_schema["fields"] if f["fieldname"] == "flow_type")
		self.assertIn("proforma", flow_field["options"].splitlines())
		self.assertIn("foreign", flow_field["options"].splitlines())

	def test_pdv_2027_payload_dates_exemptions_and_customer_vat_status(self):
		payload = build_issued_invoice_payload(
			InvoiceBuildInput(
				customer_id=555,
				date_issued="2027-02-03",
				date_transaction="2027-01-31",
				date_due="2027-02-15",
				grand_total=1000.0,
				document_reference="  PF-2027-1  ",
				original_document_type=" AAB ",
				original_document_date="2027-01-05",
				lines=[
					InvoiceLineInput(
						item_id=701,
						quantity=1.0,
						price_net=1000.0,
						vat_rate_id=2,
						vat_percent=0.0,
						vat_accounting_type=" 3.5 ",
						tax_exemption_reason_code=" PDV-RS-24-1-1 ",
						vat_rate_code="O",
					)
				],
			),
			self.defaults,
		)
		self.assertEqual(payload["DateIssued"], "2027-02-03T00:00:00")
		self.assertEqual(payload["DateTransaction"], "2027-01-31T00:00:00")
		self.assertNotIn("InvoiceForPeriod", payload)
		self.assertEqual(payload["DocumentReference"], "PF-2027-1")
		self.assertEqual(payload["OriginalDocumentType"], "AAB")
		self.assertEqual(payload["OriginalDocumentDate"], "2027-01-05T00:00:00")
		self.assertEqual(payload["IssuedInvoiceRows"][0]["VatAccountingType"], "3.5")
		self.assertEqual(payload["IssuedInvoiceRows"][0]["TaxExemptionReasonCode"], "PDV-RS-24-1-1")
		self.assertNotIn("ForwardToSEF", payload)

		# Credit note with DateTransactionFrom != DateTransaction sets InvoiceForPeriod="D"
		cn_defaults = OrgDefaults(
			currency_id=2,
			issued_invoice_report_template_id=101,
			default_forward_to_sef="Eracun",
		)
		cn_payload = build_issued_invoice_payload(
			InvoiceBuildInput(
				customer_id=555,
				date_issued="2027-02-03",
				date_transaction="2027-01-31",
				date_transaction_from="2027-01-01",
				date_credit_note="2027-02-03",
				date_due="2027-02-03",
				grand_total=-1000.0,
				document_reference="IF-2027-1",
				original_document_type="IV",
				lines=[InvoiceLineInput(item_id=701, quantity=-1.0, price_net=1000.0, vat_rate_id=4, vat_percent=20.0)],
			),
			cn_defaults,
		)
		self.assertEqual(cn_payload["InvoiceForPeriod"], "D")
		self.assertEqual(cn_payload["DateTransactionFrom"], "2027-01-01T00:00:00")
		self.assertEqual(cn_payload["ForwardToSEF"], "Eracun")

		# Proforma (P) NEVER emits ForwardToSEF even when org default is set
		pf_payload = build_issued_invoice_payload(
			InvoiceBuildInput(
				customer_id=555,
				date_issued="2027-02-03",
				date_transaction="2027-02-03",
				date_due="2027-02-15",
				grand_total=1200.0,
				invoice_type="P",
				lines=[InvoiceLineInput(item_id=701, quantity=1.0, price_net=1000.0, vat_rate_id=4, vat_percent=20.0)],
			),
			cn_defaults,
		)
		self.assertNotIn("ForwardToSEF", pf_payload)

		non_vat_cust = build_customer_payload(
			CustomerBuildInput(name="Paušalac PR", subject_to_vat="N"),
			self.defaults,
		)
		self.assertEqual(non_vat_cust["SubjectToVAT"], "N")

	def test_pdv_2027_validation_rejects_invalid_combinations(self):
		strict_defaults = OrgDefaults(
			currency_id=2,
			issued_invoice_report_template_id=101,
			require_exemption_code_for_zero_vat=True,
		)
		# 0% VAT line on R invoice without TaxExemptionReasonCode when strict mode enabled
		with self.assertRaisesRegex(ValueError, "TaxExemptionReasonCode"):
			build_issued_invoice_payload(
				InvoiceBuildInput(
					customer_id=555,
					date_issued="2027-01-15",
					date_transaction="2027-01-15",
					date_due="2027-01-25",
					grand_total=1000.0,
					invoice_type="R",
					lines=[InvoiceLineInput(item_id=1, quantity=1.0, price_net=1000.0, vat_rate_id=2, vat_percent=0.0)],
				),
				strict_defaults,
			)

		# Allowed on Proforma (P) even in strict mode, or when strict mode is off
		proforma_ok = build_issued_invoice_payload(
			InvoiceBuildInput(
				customer_id=555,
				date_issued="2027-01-15",
				date_transaction="2027-01-15",
				date_due="2027-01-25",
				grand_total=1000.0,
				invoice_type="P",
				lines=[InvoiceLineInput(item_id=1, quantity=1.0, price_net=1000.0, vat_rate_id=2, vat_percent=0.0)],
			),
			strict_defaults,
		)
		self.assertEqual(proforma_ok["InvoiceType"], "P")

		# TaxExemptionReasonCode on 20% VAT line
		with self.assertRaisesRegex(ValueError, "VATPercent > 0"):
			build_issued_invoice_payload(
				InvoiceBuildInput(
					customer_id=555,
					date_issued="2027-01-15",
					date_transaction="2027-01-15",
					date_due="2027-01-25",
					grand_total=1200.0,
					lines=[
						InvoiceLineInput(
							item_id=1,
							quantity=1.0,
							price_net=1000.0,
							vat_rate_id=4,
							vat_percent=20.0,
							tax_exemption_reason_code="PDV-RS-24-1-1",
						)
					],
				),
				self.defaults,
			)

		# DateTransactionFrom > DateTransaction
		with self.assertRaisesRegex(ValueError, "DateTransactionFrom"):
			build_issued_invoice_payload(
				InvoiceBuildInput(
					customer_id=555,
					date_issued="2027-01-15",
					date_transaction="2027-01-10",
					date_transaction_from="2027-01-20",
					date_due="2027-01-25",
					grand_total=1200.0,
					lines=[InvoiceLineInput(item_id=1, quantity=1.0, price_net=1000.0, vat_rate_id=4, vat_percent=20.0)],
				),
				self.defaults,
			)

		# OriginalDocumentType without DocumentReference
		with self.assertRaisesRegex(ValueError, "DocumentReference"):
			build_issued_invoice_payload(
				InvoiceBuildInput(
					customer_id=555,
					date_issued="2027-01-15",
					date_transaction="2027-01-15",
					date_due="2027-01-25",
					grand_total=1200.0,
					original_document_type="AAB",
					lines=[InvoiceLineInput(item_id=1, quantity=1.0, price_net=1000.0, vat_rate_id=4, vat_percent=20.0)],
				),
				self.defaults,
			)

		# Whitespace inside TaxExemptionReasonCode
		errs = validate_pdv_2027_compliance(
			InvoiceBuildInput(
				customer_id=555,
				date_issued="2027-01-15",
				date_transaction="2027-01-15",
				date_due="2027-01-25",
				grand_total=1000.0,
				lines=[
					InvoiceLineInput(
						item_id=1,
						quantity=1.0,
						price_net=1000.0,
						vat_rate_id=2,
						vat_percent=0.0,
						tax_exemption_reason_code="PDV RS 24",
					)
				],
			)
		)
		self.assertTrue(any("whitespace" in e for e in errs))

		# DateTransactionFrom != DateTransaction rejected on regular R invoice (allowed only on credit/debit notes)
		with self.assertRaisesRegex(ValueError, "credit notes or debit notes"):
			build_issued_invoice_payload(
				InvoiceBuildInput(
					customer_id=555,
					date_issued="2027-01-15",
					date_transaction="2027-01-15",
					date_transaction_from="2027-01-01",
					date_due="2027-01-25",
					grand_total=1200.0,
					lines=[InvoiceLineInput(item_id=1, quantity=1.0, price_net=1000.0, vat_rate_id=4, vat_percent=20.0)],
				),
				self.defaults,
			)

		# VatRate 'N' forbids TaxExemptionReasonCode, and does NOT require one in strict mode
		with self.assertRaisesRegex(ValueError, "VatRate 'N' forbids"):
			build_issued_invoice_payload(
				InvoiceBuildInput(
					customer_id=555,
					date_issued="2027-01-15",
					date_transaction="2027-01-15",
					date_due="2027-01-25",
					grand_total=1000.0,
					lines=[
						InvoiceLineInput(
							item_id=1,
							quantity=1.0,
							price_net=1000.0,
							vat_rate_id=1,
							vat_percent=0.0,
							vat_rate_code="N",
							tax_exemption_reason_code="PDV-RS-12-4",
						)
					],
				),
				strict_defaults,
			)
		n_ok = build_issued_invoice_payload(
			InvoiceBuildInput(
				customer_id=555,
				date_issued="2027-01-15",
				date_transaction="2027-01-15",
				date_due="2027-01-25",
				grand_total=1000.0,
				lines=[
					InvoiceLineInput(
						item_id=1,
						quantity=1.0,
						price_net=1000.0,
						vat_rate_id=1,
						vat_percent=0.0,
						vat_rate_code="N",
					)
				],
			),
			strict_defaults,
		)
		self.assertEqual(n_ok["IssuedInvoiceRows"][0]["VatRate"]["ID"], 1)

	def test_draft_math_sef_detector_and_zero_desync_sync_decisions(self):
		self.assertFalse(should_issue_automatically(outbound_mode="draft_only", invoice_type="R"))
		self.assertTrue(
			should_issue_automatically(
				outbound_mode="draft_only", invoice_type="P", auto_issue_proforma=True
			)
		)
		self.assertFalse(
			should_issue_automatically(
				outbound_mode="draft_only", invoice_type="P", auto_issue_proforma=False
			)
		)
		self.assertTrue(should_issue_automatically(outbound_mode="auto_issue", invoice_type="R"))

		draft = IssuedInvoice.from_dict(
			json.loads((TEST_ORG_DIR / "t3_draft.json").read_text(encoding="utf-8"))["body"]
		)
		issued_no_xml = IssuedInvoice.from_dict(
			json.loads((TEST_ORG_DIR / "t20_1a_v2_issue.json").read_text(encoding="utf-8"))["body"]["Data"]
		)
		issued_with_xml = IssuedInvoice.from_dict(
			json.loads((TEST_ORG_DIR / "t20_1b_v2_issue.json").read_text(encoding="utf-8"))["body"]["Data"]
		)
		eur_issued = IssuedInvoice.from_dict(
			json.loads((TEST_ORG_DIR / "t20_3a_issue.json").read_text(encoding="utf-8"))["body"]["Data"]
		)
		adv_issued = IssuedInvoice.from_dict(
			json.loads((TEST_ORG_DIR / "t20_3b_av_v2_issue.json").read_text(encoding="utf-8"))["body"]["Data"]
		)
		list_row = IssuedInvoice.from_dict(
			json.loads((TEST_ORG_DIR / "t6_list_partial.json").read_text(encoding="utf-8"))["body"]["Rows"][0]
		)

		detector = EInvoiceAttachmentSefDetector()
		self.assertIs(detector.is_sent_to_sef(draft), False)
		self.assertIs(detector.is_sent_to_sef(issued_no_xml), False)
		self.assertIs(detector.is_sent_to_sef(issued_with_xml), True)
		self.assertIsNone(detector.is_sent_to_sef(list_row))

		self.assertEqual(calculate_draft_domestic_total(draft), 2160.0)
		self.assertEqual(calculate_draft_domestic_total(eur_issued), 14058.0)
		self.assertEqual(calculate_draft_domestic_total(adv_issued), 0.0)
		self.assertIsNone(calculate_draft_domestic_total(IssuedInvoice.from_dict({
			"IssuedInvoiceId": 1,
			"Status": "O",
		})))
		self.assertEqual(
			expected_minimax_domestic_total(base_grand_total=1200.0, is_advance=True, remote_status="O"),
			1200.0,
		)
		self.assertEqual(
			expected_minimax_domestic_total(base_grand_total=1200.0, is_advance=True, remote_status="I"),
			0.0,
		)

		# Untouched draft -> changed=False
		untouched_draft = evaluate_invoice_sync(
			local_row_version=draft.row_version,
			local_paid_value=0.0,
			remote=draft,
			local_status="O",
			local_base_grand_total=2160.0,
		)
		self.assertFalse(untouched_draft.changed)
		self.assertEqual(untouched_draft.sync_state, "Draft in Minimax")

		# Draft modified with matching vs mismatched total
		mod_match = evaluate_invoice_sync(
			local_row_version="OLD_VER",
			local_paid_value=0.0,
			remote=draft,
			local_status="O",
			local_base_grand_total=2160.0,
		)
		self.assertTrue(mod_match.changed)
		self.assertEqual(mod_match.sync_state, "Draft Modified in Minimax")
		self.assertTrue(mod_match.reconciled)

		mod_mismatch = evaluate_invoice_sync(
			local_row_version="OLD_VER",
			local_paid_value=0.0,
			remote=draft,
			local_status="O",
			local_base_grand_total=3000.0,
		)
		self.assertTrue(mod_mismatch.changed)
		self.assertEqual(mod_mismatch.sync_state, "Amount Mismatch")
		self.assertFalse(mod_mismatch.reconciled)

		# Issued with mismatch blocks Payment Entry; date shift emits Info warning only
		partial_row = next(
			IssuedInvoice.from_dict(r)
			for r in json.loads((TEST_ORG_DIR / "t6_list_partial.json").read_text(encoding="utf-8"))["body"]["Rows"]
			if r["IssuedInvoiceId"] == 25760895
		)
		issued_mismatch = evaluate_invoice_sync(
			local_row_version="OLD",
			local_paid_value=0.0,
			remote=partial_row,
			payment_source="minimax",
			local_status="O",
			local_base_grand_total=5000.0,
		)
		self.assertTrue(issued_mismatch.changed)
		self.assertFalse(issued_mismatch.reconciled)
		self.assertEqual(issued_mismatch.sync_state, "Amount Mismatch")
		self.assertFalse(issued_mismatch.should_create_payment_entry)

		issued_date_shift = evaluate_invoice_sync(
			local_row_version="OLD",
			local_paid_value=0.0,
			remote=partial_row,
			payment_source="minimax",
			local_status="O",
			local_base_grand_total=partial_row.invoice_value,
			local_posting_date="2026-12-01",
		)
		self.assertTrue(issued_date_shift.changed)
		self.assertTrue(issued_date_shift.reconciled)
		self.assertEqual(issued_date_shift.sync_state, "Synced")
		self.assertIn("Info:", issued_date_shift.warning or "")
		self.assertTrue(issued_date_shift.should_create_payment_entry)
		self.assertEqual(issued_date_shift.display_number, "2026-12")

	def test_discover_organisation_defaults_disambiguates_advance_and_regular_series(self):
		templates = [
			ReportTemplate(report_template_id=11, name="Avansni Račun", display_type="IR", is_default=False),
			ReportTemplate(
				report_template_id=12,
				name="Standardno - Izdat račun",
				display_type="IR",
				is_default=True,
			),
			ReportTemplate(
				report_template_id=13,
				name="Standardno - Predračun",
				display_type="PR",
				is_default=True,
			),
		]
		numberings = [
			DocumentNumbering(document_numbering_id=201, code="IF-", name="Izdati računi", document_type="R"),
			DocumentNumbering(document_numbering_id=202, code="PF-", name="Predračuni", document_type="P"),
			DocumentNumbering(
				document_numbering_id=203,
				code="AV-",
				name="Avansni računi",
				document_type="R",
			),
			DocumentNumbering(
				document_numbering_id=204,
				code="KO-",
				name="Knjižna odobrenja",
				document_type="DP",
			),
		]
		discovered = discover_organisation_defaults(
			company_currency_code="RSD",
			currencies=[Currency(currency_id=2, code="RSD", name="Srpski dinar")],
			report_templates=templates,
			payment_methods=[],
			warehouses=[],
			numberings=numberings,
		)
		self.assertEqual(discovered.issued_invoice_template_id, 12)
		self.assertEqual(discovered.advance_template_id, 11)
		self.assertEqual(discovered.proforma_template_id, 13)
		self.assertEqual(discovered.default_numbering_id, 201)
		self.assertEqual(discovered.proforma_numbering_id, 202)
		self.assertEqual(discovered.advance_numbering_id, 203)

		# Explicit DisplayType="AV" also works; ambiguous regular series without IF-/IR- returns None.
		av_explicit = discover_organisation_defaults(
			company_currency_code="RSD",
			currencies=[],
			report_templates=[
				ReportTemplate(report_template_id=31, name="Invoice", display_type="IR", is_default=True),
				ReportTemplate(report_template_id=32, name="Advance", display_type="AV", is_default=True),
			],
			payment_methods=[],
			warehouses=[],
			numberings=[
				DocumentNumbering(document_numbering_id=301, code="S1-", name="Series 1", document_type="R"),
				DocumentNumbering(document_numbering_id=302, code="S2-", name="Series 2", document_type="R"),
			],
		)
		self.assertEqual(av_explicit.advance_template_id, 32)
		self.assertIsNone(av_explicit.default_numbering_id)

	def test_domain_flows_policies_references_and_cancel_guard(self):
		self.assertEqual(
			classify_document_flow(reference_doctype="Quotation"),
			FlowType.PROFORMA,
		)
		self.assertEqual(
			classify_document_flow(reference_doctype="Payment Entry"),
			FlowType.ADVANCE,
		)
		self.assertEqual(
			classify_sales_invoice_flow(
				invoice_type="R",
				is_advance=False,
				is_return=False,
				currency="EUR",
				company_currency="RSD",
			),
			FlowType.FOREIGN,
		)
		self.assertEqual(
			classify_sales_invoice_flow(
				invoice_type="R",
				is_advance=False,
				is_return=False,
				currency="RSD",
				company_currency="RSD",
			),
			FlowType.REGULAR,
		)
		self.assertEqual(
			classify_sales_invoice_flow(
				invoice_type="R",
				is_advance=False,
				is_return=True,
				currency="RSD",
				company_currency="RSD",
			),
			FlowType.CREDIT_NOTE,
		)

		pf_policy = resolve_flow_policy(FlowType.PROFORMA, outbound_mode="draft_only", auto_issue_proforma=True)
		self.assertEqual(pf_policy.invoice_type, "P")
		self.assertTrue(pf_policy.auto_issue)
		self.assertFalse(pf_policy.send_forward_to_sef)
		self.assertFalse(pf_policy.allow_date_transaction)
		self.assertTrue(pf_policy.allow_auto_enqueue)

		cn_policy = resolve_flow_policy(FlowType.CREDIT_NOTE, outbound_mode="auto_issue")
		self.assertFalse(cn_policy.allow_auto_enqueue)
		self.assertFalse(cn_policy.auto_issue)

		self.assertTrue(should_auto_enqueue_quotation(quotation_to="Customer", skip_sync=False))
		self.assertFalse(should_auto_enqueue_quotation(quotation_to="Lead", skip_sync=False))
		self.assertFalse(should_auto_enqueue_quotation(quotation_to="Customer", skip_sync=True))

		self.assertEqual(
			build_proforma_reference_for_sales_invoice(
				proforma_number="PF-2026-7",
				proforma_date="2026-10-16T00:00:00",
				existing_doc_ref=None,
				existing_orig_type=None,
				existing_orig_date=None,
			),
			("PF-2026-7", "AAB", "2026-10-16"),
		)
		# Existing manual reference is never overwritten
		self.assertEqual(
			build_proforma_reference_for_sales_invoice(
				proforma_number="PF-2026-7",
				proforma_date="2026-10-16",
				existing_doc_ref="CT-99",
				existing_orig_type="CT",
				existing_orig_date="2026-09-01",
			),
			("CT-99", "CT", "2026-09-01"),
		)

		# Precedence: Row > Item Tax Template > Header > Org Default
		self.assertEqual(
			resolve_pdv_fields_with_template(
				row_zero_code=None,
				row_vat_acc=None,
				row_exemption=None,
				tpl_zero_code="O",
				tpl_vat_acc="3.5",
				tpl_exemption="PDV-RS-24-1-1",
				doc_zero_code="N",
				doc_vat_acc="3.2",
				doc_exemption="OVERRIDE-IGNORED",
				default_zero_code="O",
			),
			("O", "3.5", "PDV-RS-24-1-1"),
		)
		self.assertEqual(
			resolve_pdv_fields_with_template(
				row_zero_code="R",
				row_vat_acc=None,
				row_exemption="PDV-RS-10-2-3",
				tpl_zero_code="O",
				tpl_vat_acc="3.5",
				tpl_exemption="PDV-RS-24-1-1",
				doc_zero_code=None,
				doc_vat_acc=None,
				doc_exemption=None,
			),
			("R", "3.5", "PDV-RS-10-2-3"),
		)

		self.assertEqual(can_cancel_sales_invoice(minimax_status="I")[0], False)
		self.assertEqual(can_cancel_sales_invoice(minimax_status="O")[0], True)
		self.assertEqual(can_cancel_sales_invoice(minimax_status=None)[0], True)
		self.assertEqual(
			can_cancel_sales_invoice(minimax_status="I", allow_admin_override=True)[0],
			True,
		)

	def test_advance_math_validation_deduction_and_sync_d5_guard(self):
		self.assertEqual(compute_net_from_gross(467107.20, 20.0), 389256.00)
		self.assertEqual(compute_net_from_gross(162736.92, 20.0), 135614.10)
		self.assertEqual(compute_net_from_gross(600.0, 20.0), 500.0)
		self.assertEqual(compute_net_from_gross(1000.0, 0.0), 1000.0)

		self.assertEqual(
			validate_advance_payment_entry(
				docstatus=1,
				payment_type="Receive",
				party_type="Customer",
				paid_amount=600.0,
				unallocated_amount=600.0,
				has_invoice_references=False,
			),
			[],
		)
		errs = validate_advance_payment_entry(
			docstatus=0,
			payment_type="Pay",
			party_type="Supplier",
			paid_amount=0.0,
			unallocated_amount=0.0,
			has_invoice_references=True,
		)
		self.assertEqual(len(errs), 5)

		deduction = build_advance_deduction_line(
			alloc=AdvanceAllocationInput(
				payment_entry_name="ACC-PAY-0001",
				allocated_amount=162736.92,
				advance_row_id=54193245,
				advance_number="AV-2026-2",
				vat_percent=20.0,
			),
			advance_item_id=13389958,
			vat_rate_id=4,
			vat_rate_code="S",
		)
		self.assertEqual(deduction.price_net, 135614.10)
		self.assertEqual(deduction.vat_accounting_type, "3.9")
		self.assertEqual(deduction.advance_payment_row_id, 54193245)
		self.assertIn("AV-2026-2", deduction.description or "")

		av_test = IssuedInvoice.from_dict(
			json.loads((TEST_ORG_DIR / "t20_3b_av_v2_issue.json").read_text(encoding="utf-8"))["body"]["Data"]
		)
		self.assertEqual(extract_advance_row_id_from_invoice(av_test), 56623846)

		# D5 guard: PaymentStatus='Avans' NEVER creates a duplicate Payment Entry even if PaidValue > 0
		av_real = IssuedInvoice.from_dict(
			json.loads((FIXTURES_DIR / "issued_invoice_advance.json").read_text(encoding="utf-8"))
		)
		dec_real = evaluate_invoice_sync(
			local_row_version="OLD",
			local_paid_value=0.0,
			remote=av_real,
			payment_source="minimax",
			local_status="O",
			local_base_grand_total=467107.20,
			is_advance=True,
		)
		self.assertFalse(dec_real.should_create_payment_entry)
		self.assertEqual(dec_real.payment_status, NormalizedPaymentStatus.ADVANCE)

	def test_inbound_branch_classification_and_ap_payment_delta(self):
		self.assertEqual(
			classify_inbound_branch(
				currency_code="RSD",
				company_currency="RSD",
				xml_reconciled=True,
			),
			InboundBranch.SEF_XML,
		)
		self.assertEqual(
			classify_inbound_branch(
				currency_code="EUR",
				company_currency="RSD",
				xml_reconciled=False,
			),
			InboundBranch.FOREIGN_IMPORT,
		)
		self.assertEqual(
			classify_inbound_branch(
				currency_code="RSD",
				company_currency="RSD",
				xml_reconciled=False,
				journal_enriched=True,
			),
			InboundBranch.DOMESTIC_JOURNAL,
		)

		# Draft PI never creates AP Payment Entry
		self.assertEqual(
			evaluate_received_invoice_payment_delta(
				docstatus=0,
				local_paid_value=0.0,
				remote_paid_value=1200.0,
				payment_source="minimax",
				sync_purchase_payments=True,
			),
			(1200.0, False),
		)
		# sync_purchase_payments=False blocks AP Payment Entry
		self.assertEqual(
			evaluate_received_invoice_payment_delta(
				docstatus=1,
				local_paid_value=0.0,
				remote_paid_value=1200.0,
				payment_source="minimax",
				sync_purchase_payments=False,
			),
			(1200.0, False),
		)
		# payment_source != minimax blocks AP Payment Entry
		self.assertEqual(
			evaluate_received_invoice_payment_delta(
				docstatus=1,
				local_paid_value=0.0,
				remote_paid_value=1200.0,
				payment_source="bank_statement",
				sync_purchase_payments=True,
			),
			(1200.0, False),
		)
		# Submitted PI + minimax + sync_purchase_payments=True + positive delta -> True
		self.assertEqual(
			evaluate_received_invoice_payment_delta(
				docstatus=1,
				local_paid_value=200.0,
				remote_paid_value=1200.0,
				payment_source="minimax",
				sync_purchase_payments=True,
			),
			(1000.0, True),
		)

	def test_hooks_and_workspace_number_card_schemas(self):
		import rs_minimax_bridge_v2.hooks as hooks

		self.assertEqual(
			set(hooks.doctype_js.keys()),
			{"Sales Invoice", "Quotation", "Payment Entry", "Purchase Invoice"},
		)
		self.assertEqual(
			set(hooks.doctype_list_js.keys()),
			{"Sales Invoice", "Purchase Invoice"},
		)
		for rel_path in list(hooks.doctype_js.values()) + list(hooks.doctype_list_js.values()):
			self.assertTrue(
				(APP_PKG_DIR / rel_path).is_file(),
				f"Missing JS asset referenced in hooks.py: {rel_path}",
			)

		nc_dir = APP_PKG_DIR / "bridge_new_version" / "number_card"
		expected_cards = {
			"Minimax Drafts Awaiting Issue": "minimax_drafts_awaiting_issue",
			"Minimax Sync Failed or Mismatch": "minimax_sync_failed_or_mismatch",
			"Minimax Unprocessed Received Drafts": "minimax_unprocessed_received_drafts",
			"Minimax 24h API Quota Usage": "minimax_24h_api_quota_usage",
		}
		for card_name, slug in expected_cards.items():
			card_path = nc_dir / slug / f"{slug}.json"
			self.assertTrue(card_path.is_file(), f"Missing Number Card JSON: {card_path}")
			card = json.loads(card_path.read_text(encoding="utf-8"))
			self.assertEqual(card["doctype"], "Number Card")
			self.assertEqual(card["name"], card_name)
			self.assertEqual(card["module"], "Bridge_new_version")
			self.assertEqual(card["is_standard"], 1)
			json.loads(card["filters_json"])
			if card["type"] == "Custom":
				mod_name, attr = card["method"].rsplit(".", 1)
				mod = importlib.import_module(mod_name)
				self.assertTrue(callable(getattr(mod, attr)))

		ws_path = APP_PKG_DIR / "bridge_new_version" / "workspace" / "minimax_rs" / "minimax_rs.json"
		self.assertTrue(ws_path.is_file())
		ws = json.loads(ws_path.read_text(encoding="utf-8"))
		self.assertEqual(ws["doctype"], "Workspace")
		self.assertEqual(ws["name"], "Minimax RS")
		self.assertEqual(ws["module"], "Bridge_new_version")
		self.assertEqual(ws["public"], 1)

		content_blocks = json.loads(ws["content"])
		ws_card_names = {c["number_card_name"] for c in ws["number_cards"]}
		self.assertEqual(ws_card_names, set(expected_cards.keys()))
		content_nc_names = {
			b["data"]["number_card_name"] for b in content_blocks if b.get("type") == "number_card"
		}
		self.assertEqual(content_nc_names, ws_card_names)

		ws_shortcut_labels = {s["label"] for s in ws["shortcuts"]}
		content_shortcut_names = {
			b["data"]["shortcut_name"] for b in content_blocks if b.get("type") == "shortcut"
		}
		self.assertEqual(content_shortcut_names, ws_shortcut_labels)

		card_breaks: dict[str, int] = {}
		active_break: str | None = None
		actual_counts: dict[str, int] = {}
		for link in ws["links"]:
			if link.get("type") == "Card Break":
				active_break = link["label"]
				card_breaks[active_break] = int(link["link_count"])
				actual_counts[active_break] = 0
			elif link.get("type") == "Link" and active_break is not None:
				actual_counts[active_break] += 1
		self.assertEqual(card_breaks, actual_counts)
		content_card_names = {b["data"]["card_name"] for b in content_blocks if b.get("type") == "card"}
		self.assertEqual(content_card_names, set(card_breaks.keys()))

	def test_all_js_assets_have_valid_syntax(self):
		js_files = sorted(APP_PKG_DIR.rglob("*.js"))
		self.assertGreaterEqual(len(js_files), 8)
		node_bin = shutil.which("node")
		jsc_path = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")
		for js_file in js_files:
			src = js_file.read_text(encoding="utf-8")
			self.assertIsNone(
				re.search(r'"\s*\n\s*"', src),
				f"Python-style adjacent string literal found in {js_file.relative_to(APP_PKG_DIR)}",
			)
			if node_bin:
				proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
				self.assertEqual(proc.returncode, 0, f"{js_file.name}: {proc.stderr}")
			elif jsc_path.is_file():
				proc = subprocess.run(
					[str(jsc_path), "-e", f"new Function({src!r})"],
					capture_output=True,
					text=True,
				)
				self.assertEqual(proc.returncode, 0, f"{js_file.name}: {proc.stderr}")

	def test_no_hardcoded_fixture_ids_in_app_package(self):
		forbidden_ids = ("94400", "99835", "76526", "1507807", "48874", "614369", "1597052", "630320")
		for ext in ("*.py", "*.js", "*.json"):
			for src_file in APP_PKG_DIR.rglob(ext):
				text = src_file.read_text(encoding="utf-8")
				for fid in forbidden_ids:
					self.assertNotIn(
						fid,
						text,
						f"Hardcoded fixture ID {fid} found in {src_file.relative_to(APP_PKG_DIR)}",
					)
