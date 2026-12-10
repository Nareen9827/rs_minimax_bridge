"""Offline tests for SEF UBL 2.1 XML parsing, input VAT selection, and inbound enrichment."""

from __future__ import annotations

import base64
import sys
import unittest
from datetime import datetime, timezone
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from rs_minimax_bridge_v2.domain.inbound_mapper import (
	PurchaseInvoiceDraftSpec,
	build_purchase_invoice_draft_spec,
	classify_minimax_item_group,
	classify_sef_line_item_group,
	extract_journal_enrichment_for_received,
	select_input_vat_account,
	should_create_erp_item_for_line,
)
from rs_minimax_bridge_v2.domain.ubl_parser import map_ubl_unit_code_to_uom, parse_sef_ubl_xml
from rs_minimax_bridge_v2.minimax.schemas import (
	JournalEntry,
	ReceivedInvoice,
	ReceivedInvoiceAttachment,
)
from rs_minimax_bridge_v2.minimax.transport import FakeTransport
from rs_minimax_bridge_v2.services.inbound import (
	FrappeInboundSyncStore,
	LocalPurchaseInvoiceState,
	run_received_invoices_sync,
)


def _b64(text: str) -> str:
	return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _wrap_envelope(invoice_xml: str) -> str:
	return (
		'<?xml version="1.0" encoding="utf-8"?>'
		'<env:DocumentEnvelope xmlns:env="urn:eFaktura:MinFinrs:envelop:schema">'
		"<env:DocumentBody>"
		f"{invoice_xml}"
		"</env:DocumentBody>"
		"</env:DocumentEnvelope>"
	)


def _make_received(
	*,
	rcv_id: int = 700001,
	amount: float = 1200.0,
	ccy: str = "RSD",
	row_version: str = "RV1",
) -> ReceivedInvoice:
	return ReceivedInvoice.from_dict(
		{
			"ReceivedInvoiceId": rcv_id,
			"DocumentReference": f"DOC-{rcv_id}",
			"Customer": {"ID": 9001, "Name": "TEST DOBAVLJAC DOO"},
			"Currency": {"ID": 2, "Name": ccy},
			"DateIssued": "2026-12-01T00:00:00",
			"DateReceived": "2026-12-02T00:00:00",
			"DateDue": "2026-12-15T00:00:00",
			"InvoiceAmount": amount,
			"InvoiceValue": amount,
			"PaidValue": 0.0,
			"Status": "P",
			"PaymentStatus": "NeplacanNezapadel",
			"RowVersion": row_version,
		}
	)


class _RecordingInboundStore:
	def __init__(self):
		self.existing: dict[int, LocalPurchaseInvoiceState] = {}
		self.created_specs: list[PurchaseInvoiceDraftSpec] = []

	def get_existing_by_received_ids(
		self,
		received_ids: list[int],
	) -> dict[int, LocalPurchaseInvoiceState]:
		return {rid: self.existing[rid] for rid in received_ids if rid in self.existing}

	def create_draft_purchase_invoice(self, spec: PurchaseInvoiceDraftSpec) -> str:
		self.created_specs.append(spec)
		erp_name = f"PINV-{spec.minimax_received_invoice_id}"
		self.existing[spec.minimax_received_invoice_id] = LocalPurchaseInvoiceState(
			erp_name=erp_name,
			minimax_received_invoice_id=spec.minimax_received_invoice_id,
			row_version=spec.row_version,
		)
		return erp_name

	def update_existing_status(
		self,
		existing: LocalPurchaseInvoiceState,
		remote: ReceivedInvoice,
	) -> None:
		return None


class TestUblAndInboundEnrichment(unittest.TestCase):
	def test_parse_sef_envelope_20pct_with_missing_quantity(self):
		xml_str = _wrap_envelope(
			'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
			'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
			'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">'
			"<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>"
			"<cbc:DocumentCurrencyCode>RSD</cbc:DocumentCurrencyCode>"
			"<cac:TaxTotal><cbc:TaxAmount currencyID=\"RSD\">42872</cbc:TaxAmount>"
			"<cac:TaxSubtotal><cbc:TaxableAmount currencyID=\"RSD\">214359.99</cbc:TaxableAmount>"
			"<cbc:TaxAmount currencyID=\"RSD\">42872</cbc:TaxAmount>"
			"<cac:TaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>20</cbc:Percent></cac:TaxCategory>"
			"</cac:TaxSubtotal></cac:TaxTotal>"
			"<cac:LegalMonetaryTotal>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">214359.99</cbc:LineExtensionAmount>"
			"<cbc:TaxExclusiveAmount currencyID=\"RSD\">214359.99</cbc:TaxExclusiveAmount>"
			"<cbc:TaxInclusiveAmount currencyID=\"RSD\">257231.99</cbc:TaxInclusiveAmount>"
			"<cbc:AllowanceTotalAmount currencyID=\"RSD\">0</cbc:AllowanceTotalAmount>"
			"<cbc:PrepaidAmount currencyID=\"RSD\">0</cbc:PrepaidAmount>"
			"<cbc:PayableRoundingAmount currencyID=\"RSD\">0.00</cbc:PayableRoundingAmount>"
			"<cbc:PayableAmount currencyID=\"RSD\">257231.99</cbc:PayableAmount>"
			"</cac:LegalMonetaryTotal>"
			"<cac:InvoiceLine>"
			"<cbc:ID>1</cbc:ID>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">214359.99</cbc:LineExtensionAmount>"
			"<cac:Item><cbc:Name>Avans - PDV:20.00% S</cbc:Name>"
			"<cac:ClassifiedTaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>20</cbc:Percent>"
			"</cac:ClassifiedTaxCategory></cac:Item>"
			"<cac:Price><cbc:PriceAmount currencyID=\"RSD\">214359.99</cbc:PriceAmount></cac:Price>"
			"</cac:InvoiceLine></Invoice>"
		)
		parsed = parse_sef_ubl_xml(xml_str)
		self.assertIsNotNone(parsed)
		self.assertEqual(len(parsed.lines), 1)
		self.assertEqual(parsed.lines[0].quantity, 1.0)
		self.assertAlmostEqual(parsed.lines[0].unit_price_net, 214359.99, places=2)

		rcv = _make_received(rcv_id=700010, amount=257231.99)
		att = ReceivedInvoiceAttachment.from_dict(
			{
				"AttachmentId": 1,
				"AttachmentFileName": "sample.xml",
				"AttachmentMimeType": "text/xml",
				"AttachmentData": _b64(xml_str),
			}
		)
		spec = build_purchase_invoice_draft_spec(rcv, attachments=[att])
		self.assertTrue(spec.xml_enriched)
		self.assertEqual(len(spec.lines), 1)
		self.assertEqual(spec.lines[0].qty, 1.0)
		self.assertAlmostEqual(spec.lines[0].rate_net, 214359.99, places=2)
		self.assertEqual(len(spec.taxes), 1)
		self.assertEqual(spec.taxes[0].vat_percent, 20.0)
		self.assertAlmostEqual(spec.taxes[0].tax_amount, 42872.0, places=2)

	def test_parse_sef_envelope_zero_vat_with_exemption_and_two_lines(self):
		xml_str = _wrap_envelope(
			'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
			'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
			'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">'
			"<cbc:DocumentCurrencyCode>RSD</cbc:DocumentCurrencyCode>"
			"<cac:TaxTotal><cbc:TaxAmount currencyID=\"RSD\">0.00</cbc:TaxAmount>"
			"<cac:TaxSubtotal><cbc:TaxableAmount currencyID=\"RSD\">840.00</cbc:TaxableAmount>"
			"<cbc:TaxAmount currencyID=\"RSD\">0.00</cbc:TaxAmount>"
			"<cac:TaxCategory><cbc:ID>E</cbc:ID><cbc:Percent>0</cbc:Percent>"
			"<cbc:TaxExemptionReasonCode>PDV-RS-25-1-5</cbc:TaxExemptionReasonCode>"
			"</cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>"
			"<cac:LegalMonetaryTotal>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">840.00</cbc:LineExtensionAmount>"
			"<cbc:TaxExclusiveAmount currencyID=\"RSD\">840.00</cbc:TaxExclusiveAmount>"
			"<cbc:TaxInclusiveAmount currencyID=\"RSD\">840.00</cbc:TaxInclusiveAmount>"
			"<cbc:PayableAmount currencyID=\"RSD\">840.00</cbc:PayableAmount>"
			"</cac:LegalMonetaryTotal>"
			"<cac:InvoiceLine><cbc:ID>1</cbc:ID>"
			"<cbc:InvoicedQuantity unitCode=\"H87\">1.000</cbc:InvoicedQuantity>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">600.0000</cbc:LineExtensionAmount>"
			"<cac:Item><cbc:Name>Provizija za devizni nalog A</cbc:Name>"
			"<cac:ClassifiedTaxCategory><cbc:ID>E</cbc:ID><cbc:Percent>0.00</cbc:Percent>"
			"</cac:ClassifiedTaxCategory></cac:Item></cac:InvoiceLine>"
			"<cac:InvoiceLine><cbc:ID>2</cbc:ID>"
			"<cbc:InvoicedQuantity unitCode=\"H87\">1.000</cbc:InvoicedQuantity>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">240.0000</cbc:LineExtensionAmount>"
			"<cac:Item><cbc:Name>Provizija za devizni nalog B</cbc:Name>"
			"<cac:ClassifiedTaxCategory><cbc:ID>E</cbc:ID><cbc:Percent>0.00</cbc:Percent>"
			"</cac:ClassifiedTaxCategory></cac:Item></cac:InvoiceLine>"
			"</Invoice>"
		)
		rcv = _make_received(rcv_id=700011, amount=840.0)
		att = ReceivedInvoiceAttachment.from_dict(
			{
				"AttachmentFileName": "bank.xml",
				"AttachmentMimeType": "text/xml",
				"AttachmentData": _b64(xml_str),
			}
		)
		spec = build_purchase_invoice_draft_spec(rcv, attachments=[att])
		self.assertTrue(spec.xml_enriched)
		self.assertEqual(len(spec.lines), 2)
		self.assertEqual(spec.taxes, [])
		self.assertIn("PDV-RS-25-1-5", spec.remarks)
		self.assertEqual(map_ubl_unit_code_to_uom(spec.lines[0].unit_code), "Nos")

	def test_mixed_vat_allowance_and_seller_item_id(self):
		xml_str = (
			'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
			'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
			'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">'
			"<cbc:DocumentCurrencyCode>RSD</cbc:DocumentCurrencyCode>"
			"<cac:AllowanceCharge><cbc:ChargeIndicator>false</cbc:ChargeIndicator>"
			"<cbc:Amount currencyID=\"RSD\">100.00</cbc:Amount></cac:AllowanceCharge>"
			"<cac:TaxTotal><cbc:TaxAmount currencyID=\"RSD\">290.00</cbc:TaxAmount>"
			"<cac:TaxSubtotal><cbc:TaxableAmount currencyID=\"RSD\">900.00</cbc:TaxableAmount>"
			"<cbc:TaxAmount currencyID=\"RSD\">180.00</cbc:TaxAmount>"
			"<cac:TaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>20</cbc:Percent></cac:TaxCategory>"
			"</cac:TaxSubtotal>"
			"<cac:TaxSubtotal><cbc:TaxableAmount currencyID=\"RSD\">1100.00</cbc:TaxableAmount>"
			"<cbc:TaxAmount currencyID=\"RSD\">110.00</cbc:TaxAmount>"
			"<cac:TaxCategory><cbc:ID>Z</cbc:ID><cbc:Percent>10</cbc:Percent></cac:TaxCategory>"
			"</cac:TaxSubtotal>"
			"<cac:TaxSubtotal><cbc:TaxableAmount currencyID=\"RSD\">500.00</cbc:TaxableAmount>"
			"<cbc:TaxAmount currencyID=\"RSD\">0.00</cbc:TaxAmount>"
			"<cac:TaxCategory><cbc:ID>O</cbc:ID><cbc:Percent>0</cbc:Percent>"
			"<cbc:TaxExemptionReasonCode>PDV-RS-24-1-1</cbc:TaxExemptionReasonCode>"
			"</cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>"
			"<cac:LegalMonetaryTotal>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">2600.00</cbc:LineExtensionAmount>"
			"<cbc:TaxExclusiveAmount currencyID=\"RSD\">2500.00</cbc:TaxExclusiveAmount>"
			"<cbc:TaxInclusiveAmount currencyID=\"RSD\">2790.00</cbc:TaxInclusiveAmount>"
			"<cbc:AllowanceTotalAmount currencyID=\"RSD\">100.00</cbc:AllowanceTotalAmount>"
			"<cbc:PayableAmount currencyID=\"RSD\">2790.00</cbc:PayableAmount>"
			"</cac:LegalMonetaryTotal>"
			"<cac:InvoiceLine><cbc:ID>1</cbc:ID>"
			"<cbc:InvoicedQuantity unitCode=\"KGM\">2</cbc:InvoicedQuantity>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">1000.00</cbc:LineExtensionAmount>"
			"<cac:Item><cbc:Name>Kabl UTP</cbc:Name>"
			"<cac:SellersItemIdentification><cbc:ID>SKU-20</cbc:ID></cac:SellersItemIdentification>"
			"<cac:ClassifiedTaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>20</cbc:Percent>"
			"</cac:ClassifiedTaxCategory></cac:Item></cac:InvoiceLine>"
			"<cac:InvoiceLine><cbc:ID>2</cbc:ID>"
			"<cbc:InvoicedQuantity unitCode=\"H87\">1</cbc:InvoicedQuantity>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">1100.00</cbc:LineExtensionAmount>"
			"<cac:Item><cbc:Name>Tehnicka literatura</cbc:Name>"
			"<cac:ClassifiedTaxCategory><cbc:ID>Z</cbc:ID><cbc:Percent>10</cbc:Percent>"
			"</cac:ClassifiedTaxCategory></cac:Item></cac:InvoiceLine>"
			"<cac:InvoiceLine><cbc:ID>3</cbc:ID>"
			"<cbc:InvoicedQuantity unitCode=\"HUR\">5</cbc:InvoicedQuantity>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">500.00</cbc:LineExtensionAmount>"
			"<cac:Item><cbc:Name>Izvozna usluga</cbc:Name>"
			"<cac:ClassifiedTaxCategory><cbc:ID>O</cbc:ID><cbc:Percent>0</cbc:Percent>"
			"</cac:ClassifiedTaxCategory></cac:Item></cac:InvoiceLine>"
			"</Invoice>"
		)
		rcv = _make_received(rcv_id=700012, amount=2790.0)
		att = ReceivedInvoiceAttachment.from_dict(
			{
				"AttachmentFileName": "mixed.xml",
				"AttachmentMimeType": "text/xml",
				"AttachmentData": _b64(xml_str),
			}
		)
		spec = build_purchase_invoice_draft_spec(rcv, attachments=[att])
		self.assertTrue(spec.xml_enriched)
		self.assertEqual(len(spec.lines), 3)
		self.assertEqual(spec.lines[0].seller_item_id, "SKU-20")
		self.assertEqual(map_ubl_unit_code_to_uom(spec.lines[0].unit_code), "Kg")
		self.assertEqual(spec.lines[0].rate_net, 500.0)
		self.assertEqual(spec.discount_amount, 100.0)
		self.assertEqual(len(spec.taxes), 2)
		self.assertEqual({t.vat_percent: t.tax_amount for t in spec.taxes}, {20.0: 180.0, 10.0: 110.0})
		self.assertIn("PDV-RS-24-1-1", spec.remarks)

	def test_prepaid_mismatch_falls_back_safely_with_summary_in_remarks(self):
		xml_str = _wrap_envelope(
			'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
			'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
			'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">'
			"<cac:TaxTotal><cbc:TaxAmount currencyID=\"RSD\">200.00</cbc:TaxAmount>"
			"<cac:TaxSubtotal><cbc:TaxableAmount currencyID=\"RSD\">1000.00</cbc:TaxableAmount>"
			"<cbc:TaxAmount currencyID=\"RSD\">200.00</cbc:TaxAmount>"
			"<cac:TaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>20</cbc:Percent></cac:TaxCategory>"
			"</cac:TaxSubtotal></cac:TaxTotal>"
			"<cac:LegalMonetaryTotal>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">1000.00</cbc:LineExtensionAmount>"
			"<cbc:TaxExclusiveAmount currencyID=\"RSD\">1000.00</cbc:TaxExclusiveAmount>"
			"<cbc:TaxInclusiveAmount currencyID=\"RSD\">1200.00</cbc:TaxInclusiveAmount>"
			"<cbc:PrepaidAmount currencyID=\"RSD\">500.00</cbc:PrepaidAmount>"
			"<cbc:PayableAmount currencyID=\"RSD\">700.00</cbc:PayableAmount>"
			"</cac:LegalMonetaryTotal>"
			"<cac:InvoiceLine><cbc:ID>1</cbc:ID>"
			"<cbc:InvoicedQuantity unitCode=\"H87\">1</cbc:InvoicedQuantity>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">1000.00</cbc:LineExtensionAmount>"
			"<cac:Item><cbc:Name>Finalna isporuka</cbc:Name>"
			"<cac:ClassifiedTaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>20</cbc:Percent>"
			"</cac:ClassifiedTaxCategory></cac:Item></cac:InvoiceLine></Invoice>"
		)
		rcv = _make_received(rcv_id=700013, amount=700.0)
		att = ReceivedInvoiceAttachment.from_dict(
			{
				"AttachmentFileName": "final.xml",
				"AttachmentMimeType": "text/xml",
				"AttachmentData": _b64(xml_str),
			}
		)
		spec = build_purchase_invoice_draft_spec(rcv, attachments=[att])
		self.assertFalse(spec.xml_enriched)
		self.assertEqual(spec.lines, [])
		self.assertEqual(spec.taxes, [])
		self.assertEqual(spec.total_amount, 700.0)
		self.assertIn("Finalna isporuka", spec.remarks)

	def test_select_input_vat_account_precedence(self):
		templates = [
			("PDV pri uvozu 20%", "2740 - PDV pri uvozu 20%", 20.0),
			("Serbia Tax", "2700 - PDV 20%", 20.0),
		]
		accounts = [
			("2740 - PDV pri uvozu 20%", "Asset"),
			("2700 - PDV 20%", "Asset"),
			("2710 - PDV 10%", "Asset"),
			("4700 - Output PDV 20%", "Liability"),
		]
		# 1. Explicit configured account wins
		self.assertEqual(
			select_input_vat_account(
				vat_percent=20.0,
				configured_20_account="2709 - Custom 20%",
				configured_10_account=None,
				purchase_tax_templates=templates,
				company_tax_accounts=accounts,
			),
			"2709 - Custom 20%",
		)
		# 2. Non-import template wins over import template
		self.assertEqual(
			select_input_vat_account(
				vat_percent=20.0,
				configured_20_account=None,
				configured_10_account=None,
				purchase_tax_templates=templates,
				company_tax_accounts=accounts,
			),
			"2700 - PDV 20%",
		)
		# 3. Fallback to Asset tax account matching rate token (10%)
		self.assertEqual(
			select_input_vat_account(
				vat_percent=10.0,
				configured_20_account=None,
				configured_10_account=None,
				purchase_tax_templates=templates,
				company_tax_accounts=accounts,
			),
			"2710 - PDV 10%",
		)
		# 4. 0% VAT needs no tax account
		self.assertIsNone(
			select_input_vat_account(
				vat_percent=0.0,
				configured_20_account=None,
				configured_10_account=None,
				purchase_tax_templates=templates,
				company_tax_accounts=accounts,
			)
		)

	def test_sync_with_attachments_fetches_once_and_collects_xml_and_pdf(self):
		xml_str = _wrap_envelope(
			'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
			'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
			'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">'
			"<cac:TaxTotal><cbc:TaxAmount currencyID=\"RSD\">200.00</cbc:TaxAmount>"
			"<cac:TaxSubtotal><cbc:TaxableAmount currencyID=\"RSD\">1000.00</cbc:TaxableAmount>"
			"<cbc:TaxAmount currencyID=\"RSD\">200.00</cbc:TaxAmount>"
			"<cac:TaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>20</cbc:Percent></cac:TaxCategory>"
			"</cac:TaxSubtotal></cac:TaxTotal>"
			"<cac:LegalMonetaryTotal>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">1000.00</cbc:LineExtensionAmount>"
			"<cbc:TaxExclusiveAmount currencyID=\"RSD\">1000.00</cbc:TaxExclusiveAmount>"
			"<cbc:TaxInclusiveAmount currencyID=\"RSD\">1200.00</cbc:TaxInclusiveAmount>"
			"<cbc:PayableAmount currencyID=\"RSD\">1200.00</cbc:PayableAmount>"
			"</cac:LegalMonetaryTotal>"
			"<cac:InvoiceLine><cbc:ID>1</cbc:ID>"
			"<cbc:InvoicedQuantity unitCode=\"H87\">2</cbc:InvoicedQuantity>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">1000.00</cbc:LineExtensionAmount>"
			"<cac:Item><cbc:Name>Hosting usluga</cbc:Name>"
			"<cac:ClassifiedTaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>20</cbc:Percent>"
			"</cac:ClassifiedTaxCategory></cac:Item></cac:InvoiceLine></Invoice>"
		)
		tr = FakeTransport(allow_write=False)
		tr.register(
			"GET",
			"receivedinvoices",
			{
				"Rows": [
					{
						"ReceivedInvoiceId": 710001,
						"DocumentReference": "INV-710001",
						"Customer": {"ID": 55, "Name": "HOSTING DOO"},
						"Currency": {"ID": 2, "Name": "RSD"},
						"DateIssued": "2026-12-01T00:00:00",
						"DateReceived": "2026-12-02T00:00:00",
						"DateDue": "2026-12-10T00:00:00",
						"InvoiceAmount": 1200.0,
						"InvoiceValue": 1200.0,
						"PaidValue": 0.0,
						"Status": "P",
						"PaymentStatus": "NeplacanNezapadel",
						"RowVersion": "V1",
					}
				],
				"TotalRows": 1,
				"CurrentPageNumber": 1,
				"PageSize": 100,
			},
		)
		tr.register(
			"GET",
			"receivedinvoices/710001/attachments",
			[
				{
					"AttachmentId": 10,
					"AttachmentFileName": "710001.xml",
					"AttachmentMimeType": "text/xml",
					"AttachmentData": _b64(xml_str),
				},
				{
					"AttachmentId": 11,
					"AttachmentFileName": "710001.pdf",
					"AttachmentMimeType": "application/pdf",
					"AttachmentData": _b64("%PDF-1.4 fake"),
				},
			],
		)

		store = _RecordingInboundStore()
		first = run_received_invoices_sync(
			transport=tr,
			store=store,
			company_currency="RSD",
			fetch_attachments=True,
		)
		self.assertEqual(first, {"created": 1, "updated": 0, "skipped": 0})
		# 1 list GET + 1 attachments GET
		self.assertEqual(tr.call_count, 2)
		spec = store.created_specs[0]
		self.assertTrue(spec.xml_enriched)
		self.assertEqual(len(spec.lines), 1)
		self.assertEqual(spec.lines[0].item_name, "Hosting usluga")
		self.assertEqual(spec.lines[0].rate_net, 500.0)
		self.assertEqual(len(spec.taxes), 1)
		self.assertEqual(spec.taxes[0].tax_amount, 200.0)
		self.assertEqual(len(spec.attachments), 1)
		self.assertEqual(spec.attachments[0].file_name, "710001.pdf")

		second = run_received_invoices_sync(
			transport=tr,
			store=store,
			company_currency="RSD",
			fetch_attachments=True,
		)
		self.assertEqual(second, {"created": 0, "updated": 0, "skipped": 1})
		# Only 1 list GET on unchanged second sync
		self.assertEqual(tr.call_count, 3)

	def test_100pct_prepaid_sef_invoice_enriches_when_totals_match(self):
		xml_str = _wrap_envelope(
			'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
			'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
			'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">'
			"<cac:TaxTotal><cbc:TaxAmount currencyID=\"RSD\">14290.67</cbc:TaxAmount>"
			"<cac:TaxSubtotal><cbc:TaxableAmount currencyID=\"RSD\">71453.33</cbc:TaxableAmount>"
			"<cbc:TaxAmount currencyID=\"RSD\">14290.67</cbc:TaxAmount>"
			"<cac:TaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>20</cbc:Percent></cac:TaxCategory>"
			"</cac:TaxSubtotal></cac:TaxTotal>"
			"<cac:LegalMonetaryTotal>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">71453.33</cbc:LineExtensionAmount>"
			"<cbc:TaxExclusiveAmount currencyID=\"RSD\">71453.33</cbc:TaxExclusiveAmount>"
			"<cbc:TaxInclusiveAmount currencyID=\"RSD\">85744.00</cbc:TaxInclusiveAmount>"
			"<cbc:PrepaidAmount currencyID=\"RSD\">85744.00</cbc:PrepaidAmount>"
			"<cbc:PayableAmount currencyID=\"RSD\">0.00</cbc:PayableAmount>"
			"</cac:LegalMonetaryTotal>"
			"<cac:InvoiceLine><cbc:ID>1</cbc:ID>"
			"<cbc:InvoicedQuantity unitCode=\"H87\">1</cbc:InvoicedQuantity>"
			"<cbc:LineExtensionAmount currencyID=\"RSD\">71453.33</cbc:LineExtensionAmount>"
			"<cac:Item><cbc:Name>Cilindar 63MP2C100A0300</cbc:Name>"
			"<cac:ClassifiedTaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>20</cbc:Percent>"
			"</cac:ClassifiedTaxCategory></cac:Item></cac:InvoiceLine></Invoice>"
		)
		rcv = _make_received(rcv_id=700020, amount=85744.0)
		att = ReceivedInvoiceAttachment.from_dict(
			{
				"AttachmentFileName": "prepaid.xml",
				"AttachmentMimeType": "text/xml",
				"AttachmentData": _b64(xml_str),
			}
		)
		spec = build_purchase_invoice_draft_spec(rcv, attachments=[att])
		self.assertTrue(spec.xml_enriched)
		self.assertEqual(len(spec.lines), 1)
		self.assertTrue(should_create_erp_item_for_line(spec.lines[0]))
		self.assertEqual(spec.lines[0].item_name, "Cilindar 63MP2C100A0300")
		self.assertAlmostEqual(spec.lines[0].rate_net, 71453.33, places=2)
		self.assertEqual(len(spec.taxes), 1)
		self.assertAlmostEqual(spec.taxes[0].tax_amount, 14290.67, places=2)
		self.assertIn("PrepaidAmount (SEF): 85744.00", spec.remarks)

	def test_item_group_classification_for_minimax_and_sef_lines(self):
		groups = ["Technical services", "Consumable", "Services", "Raw Material", "Products"]
		self.assertEqual(classify_minimax_item_group("B", groups), "Products")
		self.assertEqual(classify_minimax_item_group("M", groups), "Raw Material")
		self.assertEqual(classify_minimax_item_group("S", groups), "Services")
		self.assertEqual(classify_minimax_item_group("A", groups), "Services")

		self.assertEqual(
			classify_sef_line_item_group("Cilindar 63MP2C100A0300", "H87", groups),
			"Products",
		)
		self.assertEqual(
			classify_sef_line_item_group("Provizija za devizni nalog", "H87", groups),
			"Services",
		)
		self.assertEqual(
			classify_sef_line_item_group("Avans - PDV:20.00% S", None, groups),
			"Services",
		)
		self.assertEqual(
			classify_sef_line_item_group("Konsultantski rad", "HUR", groups),
			"Services",
		)

	def test_pr_journal_enrichment_for_non_xml_invoices_and_single_fetch_quota(self):
		rcv = ReceivedInvoice.from_dict(
			{
				"ReceivedInvoiceId": 720001,
				"Year": 2026,
				"InvoiceNumber": 1,
				"DocumentReference": "2026-163",
				"Customer": {"ID": 501, "Name": "ACCOUNTING AGENCY PR"},
				"Currency": {"ID": 2, "Name": "RSD"},
				"DateIssued": "2026-12-01T00:00:00",
				"DateReceived": "2026-12-02T00:00:00",
				"DateDue": "2026-12-10T00:00:00",
				"InvoiceAmount": 3600.0,
				"InvoiceValue": 3600.0,
				"PaidValue": 0.0,
				"Status": "P",
				"PaymentStatus": "NeplacanNezapadel",
				"RowVersion": "J1",
			}
		)
		entries = [
			JournalEntry.from_dict(
				{
					"JournalEntryId": 1,
					"Journal": {"ID": 9001},
					"JournalType": {"ID": 5, "Name": "PR"},
					"Account": {"ID": 10, "Name": "5503 - Troskovi racunovodstva i revizije"},
					"Customer": {"ID": 501},
					"Currency": {"ID": 2, "Name": "RSD"},
					"Description": "2026-1;2026-163",
					"Debit": 3000.0,
					"Credit": 0.0,
					"DebitInDomesticCurrency": 3000.0,
					"CreditInDomesticCurrency": 0.0,
				}
			),
			JournalEntry.from_dict(
				{
					"JournalEntryId": 2,
					"Journal": {"ID": 9001},
					"JournalType": {"ID": 5, "Name": "PR"},
					"Account": {"ID": 11, "Name": "2700 - PDV u primljenim racunima 20 posto"},
					"Customer": {"ID": 501},
					"Currency": {"ID": 2, "Name": "RSD"},
					"Description": "2026-1;2026-163",
					"Debit": 600.0,
					"Credit": 0.0,
					"DebitInDomesticCurrency": 600.0,
					"CreditInDomesticCurrency": 0.0,
				}
			),
			JournalEntry.from_dict(
				{
					"JournalEntryId": 3,
					"Journal": {"ID": 9001},
					"JournalType": {"ID": 5, "Name": "PR"},
					"Account": {"ID": 12, "Name": "4350 - Dobavljaci u zemlji"},
					"Customer": {"ID": 501},
					"Currency": {"ID": 2, "Name": "RSD"},
					"Description": "2026-1;2026-163",
					"Debit": 0.0,
					"Credit": 3600.0,
					"DebitInDomesticCurrency": 0.0,
					"CreditInDomesticCurrency": 3600.0,
				}
			),
		]
		matched = extract_journal_enrichment_for_received(rcv, entries)
		self.assertIsNotNone(matched)
		j_lines, j_taxes = matched
		self.assertEqual(len(j_lines), 1)
		self.assertEqual(j_lines[0].expense_account_code, "5503")
		self.assertEqual(j_lines[0].forced_item_group, "Services")
		self.assertEqual(j_lines[0].rate_net, 3000.0)
		self.assertEqual(len(j_taxes), 1)
		self.assertEqual(j_taxes[0].account_code, "2700")
		self.assertEqual(j_taxes[0].tax_amount, 600.0)

		tr = FakeTransport(allow_write=False)
		tr.register(
			"GET",
			"receivedinvoices",
			{
				"Rows": [
					{
						"ReceivedInvoiceId": 720001,
						"Year": 2026,
						"InvoiceNumber": 1,
						"DocumentReference": "2026-163",
						"Customer": {"ID": 501, "Name": "ACCOUNTING AGENCY PR"},
						"Currency": {"ID": 2, "Name": "RSD"},
						"DateIssued": "2026-12-01T00:00:00",
						"DateReceived": "2026-12-02T00:00:00",
						"DateDue": "2026-12-10T00:00:00",
						"InvoiceAmount": 3600.0,
						"InvoiceValue": 3600.0,
						"PaidValue": 0.0,
						"Status": "P",
						"PaymentStatus": "NeplacanNezapadel",
						"RowVersion": "J1",
					},
					{
						"ReceivedInvoiceId": 720002,
						"Year": 2026,
						"InvoiceNumber": 2,
						"DocumentReference": "2026-164",
						"Customer": {"ID": 501, "Name": "ACCOUNTING AGENCY PR"},
						"Currency": {"ID": 2, "Name": "RSD"},
						"DateIssued": "2026-12-01T00:00:00",
						"DateReceived": "2026-12-02T00:00:00",
						"DateDue": "2026-12-10T00:00:00",
						"InvoiceAmount": 999.0,
						"InvoiceValue": 999.0,
						"PaidValue": 0.0,
						"Status": "P",
						"PaymentStatus": "NeplacanNezapadel",
						"RowVersion": "J2",
					},
				],
				"TotalRows": 2,
				"CurrentPageNumber": 1,
				"PageSize": 100,
			},
		)
		tr.register("GET", "receivedinvoices/720001/attachments", [])
		tr.register("GET", "receivedinvoices/720002/attachments", [])
		tr.register(
			"GET",
			"journals/journal-entries",
			{
				"Rows": [
					{
						"JournalEntryId": 1,
						"Journal": {"ID": 9001},
						"JournalType": {"ID": 5, "Name": "PR"},
						"Account": {"ID": 10, "Name": "5503 - Troskovi racunovodstva"},
						"Customer": {"ID": 501},
						"Currency": {"ID": 2, "Name": "RSD"},
						"Description": "2026-1;2026-163",
						"Debit": 3000.0,
						"Credit": 0.0,
					},
					{
						"JournalEntryId": 2,
						"Journal": {"ID": 9001},
						"JournalType": {"ID": 5, "Name": "PR"},
						"Account": {"ID": 11, "Name": "2700 - PDV 20"},
						"Customer": {"ID": 501},
						"Currency": {"ID": 2, "Name": "RSD"},
						"Description": "2026-1;2026-163",
						"Debit": 600.0,
						"Credit": 0.0,
					},
				],
				"TotalRows": 2,
				"CurrentPageNumber": 1,
				"PageSize": 1000,
			},
		)

		store = _RecordingInboundStore()
		stats = run_received_invoices_sync(
			transport=tr,
			store=store,
			company_currency="RSD",
			fetch_attachments=True,
			fetch_journal_entries=True,
		)
		self.assertEqual(stats, {"created": 2, "updated": 0, "skipped": 0})
		# 1 list received + 2 attachments + 1 lazy journals/journal-entries = 4 calls total
		self.assertEqual(tr.call_count, 4)
		by_id = {s.minimax_received_invoice_id: s for s in store.created_specs}
		self.assertTrue(by_id[720001].xml_enriched)
		self.assertFalse(should_create_erp_item_for_line(by_id[720001].lines[0]))
		self.assertEqual(by_id[720001].lines[0].expense_account_code, "5503")
		self.assertEqual(by_id[720001].taxes[0].tax_amount, 600.0)
		self.assertFalse(by_id[720002].xml_enriched)

	def test_three_branch_tagging_and_draft_re_enrichment_on_row_version_change(self):
		# 1) Explicit 3-branch classification on build_purchase_invoice_draft_spec
		xml_body = _wrap_envelope(
			"""
			<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
					 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
					 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">
				<cac:TaxTotal>
					<cbc:TaxAmount currencyID="RSD">200.00</cbc:TaxAmount>
					<cac:TaxSubtotal>
						<cbc:TaxableAmount currencyID="RSD">1000.00</cbc:TaxableAmount>
						<cbc:TaxAmount currencyID="RSD">200.00</cbc:TaxAmount>
						<cac:TaxCategory>
							<cbc:ID>S</cbc:ID>
							<cbc:Percent>20.00</cbc:Percent>
						</cac:TaxCategory>
					</cac:TaxSubtotal>
				</cac:TaxTotal>
				<cac:LegalMonetaryTotal>
					<cbc:TaxInclusiveAmount currencyID="RSD">1200.00</cbc:TaxInclusiveAmount>
				</cac:LegalMonetaryTotal>
				<cac:InvoiceLine>
					<cbc:InvoicedQuantity unitCode="H87">1</cbc:InvoicedQuantity>
					<cbc:LineExtensionAmount currencyID="RSD">1000.00</cbc:LineExtensionAmount>
					<cac:Item><cbc:Name>SEF Item</cbc:Name></cac:Item>
					<cac:Price><cbc:PriceAmount currencyID="RSD">1000.00</cbc:PriceAmount></cac:Price>
				</cac:InvoiceLine>
			</Invoice>
			"""
		)
		sef_spec = build_purchase_invoice_draft_spec(
			_make_received(rcv_id=730001, amount=1200.0, ccy="RSD"),
			attachments=[
				ReceivedInvoiceAttachment(
					attachment_id=1,
					file_name="sef.xml",
					mime_type="application/xml",
					attachment_data=_b64(xml_body),
					attachment_date=None,
				)
			],
			company_currency="RSD",
		)
		self.assertEqual(sef_spec.inbound_branch, "sef_xml")
		self.assertEqual(sef_spec.enrichment_source, "sef_xml")

		fx_spec = build_purchase_invoice_draft_spec(
			_make_received(rcv_id=730002, amount=200.0, ccy="EUR"),
			attachments=[],
			company_currency="RSD",
		)
		self.assertEqual(fx_spec.inbound_branch, "foreign_import")
		self.assertEqual(fx_spec.enrichment_source, "summary")

		# 2) Draft re-enrichment when RowVersion changes and PR journal appears
		class _ReEnrichStore(_RecordingInboundStore):
			def __init__(self):
				super().__init__()
				self.re_enriched: list[tuple[str, PurchaseInvoiceDraftSpec]] = []
				self.status_updated: list[int] = []

			def create_draft_purchase_invoice(self, spec: PurchaseInvoiceDraftSpec) -> str:
				name = f"PI-DRAFT-{len(self.created_specs) + 1}"
				self.created_specs.append(spec)
				self.existing[spec.minimax_received_invoice_id] = LocalPurchaseInvoiceState(
					erp_name=name,
					minimax_received_invoice_id=spec.minimax_received_invoice_id,
					row_version=spec.row_version,
					docstatus=0,
					paid_value=spec.paid_amount,
					enrichment_source=spec.enrichment_source,
				)
				return name

			def re_enrich_draft_purchase_invoice(
				self,
				existing: LocalPurchaseInvoiceState,
				spec: PurchaseInvoiceDraftSpec,
			) -> bool:
				self.re_enriched.append((existing.erp_name, spec))
				existing.row_version = spec.row_version
				existing.enrichment_source = spec.enrichment_source
				return True

			def update_existing_status(self, existing: LocalPurchaseInvoiceState, remote: ReceivedInvoice) -> None:
				self.status_updated.append(existing.minimax_received_invoice_id)
				existing.row_version = remote.row_version

		list_v1 = {
			"Rows": [
				{
					"ReceivedInvoiceId": 730010,
					"Year": 2026,
					"InvoiceNumber": 10,
					"DocumentReference": "2026-10",
					"Customer": {"ID": 501, "Name": "DOMESTIC AGENCY"},
					"Currency": {"ID": 2, "Name": "RSD"},
					"DateIssued": "2026-12-01T00:00:00",
					"DateReceived": "2026-12-02T00:00:00",
					"DateDue": "2026-12-10T00:00:00",
					"InvoiceAmount": 3600.0,
					"InvoiceValue": 3600.0,
					"PaidValue": 0.0,
					"Status": "P",
					"PaymentStatus": "NeplacanNezapadel",
					"RowVersion": "RV1",
				},
				{
					"ReceivedInvoiceId": 730011,
					"Year": 2026,
					"InvoiceNumber": 11,
					"DocumentReference": "2026-11",
					"Customer": {"ID": 501, "Name": "DOMESTIC AGENCY"},
					"Currency": {"ID": 2, "Name": "RSD"},
					"DateIssued": "2026-12-01T00:00:00",
					"DateReceived": "2026-12-02T00:00:00",
					"DateDue": "2026-12-10T00:00:00",
					"InvoiceAmount": 1200.0,
					"InvoiceValue": 1200.0,
					"PaidValue": 0.0,
					"Status": "P",
					"PaymentStatus": "NeplacanNezapadel",
					"RowVersion": "RV1",
				},
			],
			"TotalRows": 2,
			"CurrentPageNumber": 1,
			"PageSize": 100,
		}
		list_v2 = {
			"Rows": [
				{**list_v1["Rows"][0], "RowVersion": "RV2"},
				{**list_v1["Rows"][1], "RowVersion": "RV2", "PaidValue": 1200.0, "PaymentStatus": "Placan"},
			],
			"TotalRows": 2,
			"CurrentPageNumber": 1,
			"PageSize": 100,
		}
		journals_empty = {"Rows": [], "TotalRows": 0, "CurrentPageNumber": 1, "PageSize": 1000}
		journals_ready = {
			"Rows": [
				{
					"JournalEntryId": 1,
					"Journal": {"ID": 9001},
					"JournalType": {"ID": 5, "Name": "PR"},
					"Account": {"ID": 10, "Name": "5503 - Troskovi racunovodstva"},
					"Customer": {"ID": 501},
					"Currency": {"ID": 2, "Name": "RSD"},
					"Description": "2026-10;2026-10",
					"Debit": 3000.0,
					"Credit": 0.0,
				},
				{
					"JournalEntryId": 2,
					"Journal": {"ID": 9001},
					"JournalType": {"ID": 5, "Name": "PR"},
					"Account": {"ID": 11, "Name": "2700 - PDV 20"},
					"Customer": {"ID": 501},
					"Currency": {"ID": 2, "Name": "RSD"},
					"Description": "2026-10;2026-10",
					"Debit": 600.0,
					"Credit": 0.0,
				},
			],
			"TotalRows": 2,
			"CurrentPageNumber": 1,
			"PageSize": 1000,
		}

		tr = FakeTransport(allow_write=False)
		tr.register("GET", "receivedinvoices", list_v1)
		tr.register("GET", "journals/journal-entries", journals_empty)
		tr.register("GET", "receivedinvoices", list_v2)
		tr.register("GET", "journals/journal-entries", journals_ready)

		store = _ReEnrichStore()
		first = run_received_invoices_sync(
			transport=tr,
			store=store,
			company_currency="RSD",
			fetch_attachments=False,
			fetch_journal_entries=True,
		)
		self.assertEqual(first, {"created": 2, "updated": 0, "skipped": 0})
		self.assertEqual(store.created_specs[0].enrichment_source, "summary")

		# Simulate user already submitted 730011 -> only Draft 730010 may be re-enriched
		store.existing[730011].docstatus = 1
		second = run_received_invoices_sync(
			transport=tr,
			store=store,
			company_currency="RSD",
			fetch_attachments=False,
			fetch_journal_entries=True,
		)
		self.assertEqual(second, {"created": 0, "updated": 2, "skipped": 0})
		self.assertEqual(tr.call_count, 4)
		self.assertEqual(len(store.re_enriched), 1)
		self.assertEqual(store.re_enriched[0][0], "PI-DRAFT-1")
		self.assertEqual(store.re_enriched[0][1].enrichment_source, "pr_journal")
		self.assertEqual(store.re_enriched[0][1].inbound_branch, "domestic_journal")
		self.assertEqual(store.status_updated, [730011])

	def test_frappe_inbound_store_updates_paid_value_and_ap_payment_entry(self):
		set_values: list[tuple[str, str, dict]] = []
		ap_deltas: list[tuple[str, float]] = []

		settings_doc = SimpleNamespace(
			company="Test Co",
			payment_source="minimax",
			sync_purchase_payments=1,
		)
		fake_frappe = ModuleType("frappe")
		fake_frappe.db = SimpleNamespace(
			set_value=lambda dt, name, vals, update_modified=True: set_values.append(
				(dt, name, dict(vals))
			),
		)
		fake_frappe_utils = ModuleType("frappe.utils")
		fake_frappe_utils.now_datetime = lambda: datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

		remote_paid = ReceivedInvoice.from_dict(
			{
				"ReceivedInvoiceId": 740001,
				"DocumentReference": "AP-1",
				"Currency": {"ID": 2, "Name": "RSD"},
				"InvoiceAmount": 1200.0,
				"InvoiceValue": 1200.0,
				"PaidValue": 1200.0,
				"PaymentStatus": "Placan",
				"RowVersion": "RV_PAID",
			}
		)

		with patch.dict(sys.modules, {"frappe": fake_frappe, "frappe.utils": fake_frappe_utils}):
			store = FrappeInboundSyncStore(settings_doc)
			with patch.object(
				store,
				"_create_ap_payment_entry_delta",
				side_effect=lambda name, delta: ap_deltas.append((name, delta)),
			):
				# Draft PI updates minimax_paid_value but creates 0 Payment Entries
				store.update_existing_status(
					LocalPurchaseInvoiceState(
						erp_name="PINV-DRAFT",
						minimax_received_invoice_id=740001,
						row_version="RV1",
						docstatus=0,
						paid_value=0.0,
					),
					remote_paid,
				)
				self.assertEqual(set_values[-1][2]["minimax_paid_value"], 1200.0)
				self.assertEqual(ap_deltas, [])

				# Submitted PI with sync_purchase_payments=1 creates AP Payment Entry delta
				store.update_existing_status(
					LocalPurchaseInvoiceState(
						erp_name="PINV-SUB",
						minimax_received_invoice_id=740001,
						row_version="RV1",
						docstatus=1,
						paid_value=200.0,
					),
					remote_paid,
				)
				self.assertEqual(ap_deltas, [("PINV-SUB", 1000.0)])

				# Disabled sync_purchase_payments creates 0 Payment Entries
				settings_doc.sync_purchase_payments = 0
				ap_deltas.clear()
				store.update_existing_status(
					LocalPurchaseInvoiceState(
						erp_name="PINV-SUB",
						minimax_received_invoice_id=740001,
						row_version="RV1",
						docstatus=1,
						paid_value=200.0,
					),
					remote_paid,
				)
				self.assertEqual(ap_deltas, [])
