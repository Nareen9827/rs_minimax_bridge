"""Tests for generic payload mappers, inbound mappers, DocType schemas, and zero-hardcoded-IDs guard."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from rs_minimax_bridge_v2.domain.inbound_mapper import (
	build_purchase_invoice_draft_spec,
	discover_organisation_defaults,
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
			{"Sales Invoice", "Sales Invoice Item", "Purchase Invoice", "Customer"},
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
			}.issubset(si_fields)
		)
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

		settings_schema = json.loads(
			(doctype_dir / "minimax_settings" / "minimax_settings.json").read_text(encoding="utf-8")
		)
		self.assertIn("default_zero_vat_code", settings_schema["field_order"])
		self.assertIn("require_exemption_code_for_zero_vat", settings_schema["field_order"])
		self.assertIn("default_forward_to_sef", settings_schema["field_order"])
		self.assertIn("outbound_mode", settings_schema["field_order"])
		self.assertIn("auto_issue_proforma", settings_schema["field_order"])
		self.assertIn("delete_draft_on_cancel", settings_schema["field_order"])

		outbox_schema = json.loads(
			(doctype_dir / "minimax_outbox" / "minimax_outbox.json").read_text(encoding="utf-8")
		)
		status_field = next(f for f in outbox_schema["fields"] if f["fieldname"] == "status")
		self.assertIn("DRAFT_AWAITING_ISSUE", status_field["options"].splitlines())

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
