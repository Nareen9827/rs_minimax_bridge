"""Offline end-to-end service workflow tests (outbound crash recovery, masterdata batching,
status sync, and inbound Purchase Invoice Draft creation) with 0 live API calls.
"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from rs_minimax_bridge_v2.domain.inbound_mapper import PurchaseInvoiceDraftSpec
from rs_minimax_bridge_v2.domain.invoice_mapper import (
	CustomerBuildInput,
	InvoiceBuildInput,
	InvoiceLineInput,
	ItemBuildInput,
	OrgDefaults,
	build_issued_invoice_payload,
)
from rs_minimax_bridge_v2.domain.status_sync import SyncDecision
from rs_minimax_bridge_v2.minimax.schemas import Currency, Customer, IssuedInvoice, ReceivedInvoice
from rs_minimax_bridge_v2.minimax.transport import FakeTransport, QuotaExceededError
from rs_minimax_bridge_v2.services.dashboard import get_24h_api_quota_usage
from rs_minimax_bridge_v2.services.inbound import (
	LocalPurchaseInvoiceState,
	refresh_received_invoice_from_minimax,
	run_received_invoices_sync,
)
from rs_minimax_bridge_v2.services.masterdata import (
	MasterdataResolver,
	resolve_currency_id,
	run_customer_catalog_sync,
	sync_currency_mappings,
)
from rs_minimax_bridge_v2.services.outbound import (
	MAX_BULK_ISSUE_BATCH,
	FrappeOutboundRepository,
	OutboxRecord,
	bulk_issue_minimax_drafts,
	enqueue_advance_payment_entry_manual,
	enqueue_quotation_manual,
	enqueue_sales_invoice_manual,
	execute_outbox_step,
	extract_invoice_header_pdv_fields,
	on_payment_entry_before_cancel,
	on_quotation_submit,
	on_sales_invoice_before_cancel,
	on_sales_invoice_validate,
	preflight_validate_sales_invoice,
	refresh_invoice_status_from_minimax_impl,
	resolve_item_minimax_type_and_goods_flag,
	resolve_line_pdv_fields,
	safe_delete_minimax_draft,
)
from rs_minimax_bridge_v2.services.sync_status import (
	LocalInvoiceState,
	run_issued_invoice_status_sync,
)

TEST_ORG_DIR = Path(__file__).resolve().parent / "fixtures" / "test_org"


def _load_body(name: str):
	return json.loads((TEST_ORG_DIR / name).read_text(encoding="utf-8"))["body"]


class _InMemoryMappingStore:
	def __init__(self):
		self.by_erp: dict[tuple[str, str, str], int] = {}
		self.by_mm: dict[tuple[str, str, int], str] = {}

	def get_minimax_id(self, erp_doctype: str, erp_name: str, minimax_entity: str) -> int | None:
		return self.by_erp.get((erp_doctype, erp_name, minimax_entity))

	def get_erp_name(self, erp_doctype: str, minimax_entity: str, minimax_id: int) -> str | None:
		return self.by_mm.get((erp_doctype, minimax_entity, minimax_id))

	def save_mapping(
		self,
		*,
		erp_doctype: str,
		erp_name: str,
		minimax_entity: str,
		minimax_id: int,
		minimax_code: str | None = None,
		minimax_name: str | None = None,
	) -> None:
		self.by_erp[(erp_doctype, erp_name, minimax_entity)] = minimax_id
		self.by_mm[(erp_doctype, minimax_entity, minimax_id)] = erp_name


class _FakeOutboundRepo:
	def __init__(
		self,
		grand_total: float = 2160.0,
		*,
		outbound_mode: str = "auto_issue",
		auto_issue_proforma: bool = True,
	):
		self.grand_total = grand_total
		self.outbound_mode = outbound_mode
		self.auto_issue_proforma = auto_issue_proforma
		self.checkpoints: list[int] = []
		self.draft_awaiting_results: list[tuple[IssuedInvoice, bool]] = []
		self.issued_results: list[tuple[IssuedInvoice, bool]] = []
		self.failures: list[tuple[bool, str]] = []

	def build_invoice_input(self, record: OutboxRecord, transport):
		defaults = OrgDefaults(
			currency_id=2,
			issued_invoice_report_template_id=101,
			default_payment_method_id=401,
			outbound_mode=self.outbound_mode,
			auto_issue_proforma=self.auto_issue_proforma,
		)
		inv = InvoiceBuildInput(
			customer_id=501,
			date_issued="2026-12-08",
			date_transaction="2026-12-08",
			date_due="2026-12-15",
			grand_total=self.grand_total,
			invoice_type=record.invoice_type,
			is_advance_invoice=record.is_advance,
			lines=[
				InvoiceLineInput(
					item_id=601,
					quantity=2.0,
					price_net=1000.0,
					discount_percent=10.0,
					vat_rate_id=4,
					vat_percent=20.0,
				)
			],
		)
		return inv, defaults

	def checkpoint_draft_created(self, record, *, minimax_invoice_id: int, request_payload_json: str) -> None:
		self.checkpoints.append(minimax_invoice_id)

	def mark_draft_awaiting_issue(self, record, *, draft: IssuedInvoice, reconciled: bool) -> None:
		self.draft_awaiting_results.append((draft, reconciled))

	def mark_issued(self, record, *, issued: IssuedInvoice, reconciled: bool) -> None:
		self.issued_results.append((issued, reconciled))

	def mark_failed(self, record, *, retryable: bool, error_message: str, next_retry_at) -> None:
		self.failures.append((retryable, error_message))


class _FakeStatusStore:
	def __init__(self, initial: dict[int, LocalInvoiceState]):
		self.local = initial
		self.updates: list[tuple[int, SyncDecision]] = []
		self.deleted_ids: list[int] = []

	def get_local_invoices_by_minimax_ids(self, minimax_ids: list[int]) -> dict[int, LocalInvoiceState]:
		return {mid: self.local[mid] for mid in minimax_ids if mid in self.local}

	def get_open_draft_invoices(self) -> list[LocalInvoiceState]:
		return [st for st in self.local.values() if st.minimax_status == "O"]

	def apply_sync_update(self, local: LocalInvoiceState, remote: IssuedInvoice, decision: SyncDecision) -> None:
		self.updates.append((local.minimax_id, decision))
		local.row_version = remote.row_version
		local.paid_value = decision.paid_value
		local.minimax_status = remote.status

	def mark_draft_deleted(self, local: LocalInvoiceState) -> None:
		self.deleted_ids.append(local.minimax_id)
		local.minimax_status = "DELETED"


class _FakeInboundStore:
	def __init__(self):
		self.existing: dict[int, LocalPurchaseInvoiceState] = {}
		self.created_specs: list[PurchaseInvoiceDraftSpec] = []
		self.updated_ids: list[int] = []

	def get_existing_by_received_ids(self, received_ids: list[int]) -> dict[int, LocalPurchaseInvoiceState]:
		return {rid: self.existing[rid] for rid in received_ids if rid in self.existing}

	def create_draft_purchase_invoice(self, spec: PurchaseInvoiceDraftSpec) -> str:
		name = f"PI-DRAFT-{len(self.created_specs) + 1}"
		self.created_specs.append(spec)
		self.existing[spec.minimax_received_invoice_id] = LocalPurchaseInvoiceState(
			erp_name=name,
			minimax_received_invoice_id=spec.minimax_received_invoice_id,
			row_version=spec.row_version,
		)
		return name

	def update_existing_status(self, existing: LocalPurchaseInvoiceState, remote: ReceivedInvoice) -> None:
		self.updated_ids.append(existing.minimax_received_invoice_id)
		existing.row_version = remote.row_version


class TestServiceWorkflows(unittest.TestCase):
	def test_outbound_happy_path_takes_3_calls_and_checkpoints_draft(self):
		tr = FakeTransport(allow_write=True)
		tr.register(
			"POST",
			"issuedinvoices",
			[],
			status=201,
			headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25760895?id=25760895"},
		)
		tr.register("GET", "issuedinvoices/25760895", _load_body("t3_draft.json"))
		tr.register("PUT", "issuedinvoices/25760895/actions/issue", _load_body("t4_issue.json"))

		repo = _FakeOutboundRepo(grand_total=2160.0)
		rec = OutboxRecord(
			name="MM-OUT-0001",
			company="Test Co",
			reference_name="SINV-0001",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=5,
		)
		res = execute_outbox_step(rec, repo=repo, transport=tr)
		self.assertEqual(res.status, "ISSUED")
		self.assertEqual(res.minimax_display_number, "2026-12")
		self.assertEqual(repo.checkpoints, [25760895])
		self.assertTrue(repo.issued_results[0][1])  # reconciled == True
		self.assertEqual(tr.call_count, 3)

	def test_outbound_crash_after_post_never_duplicates_draft(self):
		tr = FakeTransport(allow_write=True)
		tr.register(
			"POST",
			"issuedinvoices",
			[],
			status=201,
			headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25760895?id=25760895"},
		)
		# First attempt crashes with 503 right after POST!
		tr.register("GET", "issuedinvoices/25760895", "Service Unavailable", status=503)
		tr.register("GET", "issuedinvoices/25760895", _load_body("t3_draft.json"))
		tr.register("PUT", "issuedinvoices/25760895/actions/issue", _load_body("t4_issue.json"))

		repo = _FakeOutboundRepo()
		rec = OutboxRecord(
			name="MM-OUT-0002",
			company="Test Co",
			reference_name="SINV-0002",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=5,
		)

		first = execute_outbox_step(rec, repo=repo, transport=tr)
		self.assertEqual(first.status, "FAILED_RETRYABLE")
		self.assertEqual(first.minimax_invoice_id, 25760895)

		# Retry skips POST completely -> 0 duplicate drafts!
		second = execute_outbox_step(rec, repo=repo, transport=tr)
		self.assertEqual(second.status, "ISSUED")
		post_calls = [c for c in tr.calls if c.method == "POST"]
		self.assertEqual(len(post_calls), 1)

	def test_outbound_adopts_already_issued_invoice_in_1_call_without_put(self):
		tr = FakeTransport(allow_write=True)
		tr.register("GET", "issuedinvoices/25760895", _load_body("t4_issued.json"))

		repo = _FakeOutboundRepo()
		rec = OutboxRecord(
			name="MM-OUT-0003",
			company="Test Co",
			reference_name="SINV-0003",
			invoice_type="R",
			is_advance=False,
			status="DRAFT_CREATED",
			attempts=1,
			max_attempts=5,
			minimax_invoice_id=25760895,
		)
		res = execute_outbox_step(rec, repo=repo, transport=tr)
		self.assertEqual(res.status, "ISSUED")
		self.assertEqual(res.minimax_display_number, "2026-12")
		self.assertEqual(tr.call_count, 1)

	def test_outbound_409_marks_failed_manual_immediately(self):
		tr = FakeTransport(allow_write=True)
		tr.register("POST", "issuedinvoices", _load_body("t3_post_response.json"), status=409)

		repo = _FakeOutboundRepo()
		rec = OutboxRecord(
			name="MM-OUT-0004",
			company="Test Co",
			reference_name="SINV-0004",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=5,
		)
		res = execute_outbox_step(rec, repo=repo, transport=tr)
		self.assertEqual(res.status, "FAILED_MANUAL")
		self.assertFalse(repo.failures[0][0])

	def test_masterdata_resolver_deduplicates_by_pib_and_batches_lists(self):
		tr = FakeTransport(allow_write=True)
		tr.register("GET", "customers", _load_body("t2_customers.json"))
		tr.register("GET", "items", _load_body("t2_items.json"))
		tr.register(
			"POST",
			"customers",
			[],
			status=201,
			headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/customers/9001?id=9001"},
		)
		tr.register(
			"POST",
			"items",
			[],
			status=201,
			headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/items/8001?id=8001"},
		)

		store = _InMemoryMappingStore()
		defaults = OrgDefaults(currency_id=2, issued_invoice_report_template_id=101, default_country_id=3)
		resolver = MasterdataResolver(transport=tr, store=store, defaults=defaults)

		# 1) Existing customer in t2_customers.json matched by PIB (104704549 -> A1 Srbija) -> 0 POSTs!
		existing_cid = resolver.resolve_customer_id(
			"CUST-A1",
			CustomerBuildInput(name="A1 Srbija", tax_number="104704549"),
		)
		self.assertEqual(existing_cid, 10023597)

		# 2) Brand-new customer -> reuses cached GET /customers list + 1 POST!
		new_cid = resolver.resolve_customer_id(
			"CUST-NEW",
			CustomerBuildInput(name="Brand New DOO", tax_number="199999999"),
		)
		self.assertEqual(new_cid, 9001)

		# 3) Existing item matched by Code ("test_002") + new item -> 1 GET /items + 1 POST!
		existing_iid = resolver.resolve_item_id(
			"ITEM-1",
			ItemBuildInput(name="Test Roba", code="test_002", vat_rate_id=4),
		)
		new_iid = resolver.resolve_item_id(
			"ITEM-2",
			ItemBuildInput(name="New Item", code="NEW-002", vat_rate_id=4),
		)
		self.assertEqual(existing_iid, 13676942)
		self.assertEqual(new_iid, 8001)

		# Total calls across 4 resolutions = 1 GET customers + 1 POST customer + 1 GET items + 1 POST item = 4!
		self.assertEqual(tr.call_count, 4)

		# Subsequent calls hit MappingStore -> 0 extra API calls!
		self.assertEqual(
			resolver.resolve_customer_id("CUST-NEW", CustomerBuildInput(name="Brand New DOO")),
			9001,
		)
		self.assertEqual(tr.call_count, 4)

	def test_status_sync_updates_only_changed_rows_in_1_list_request(self):
		list_body = _load_body("t6_list_partial.json")
		tr = FakeTransport(allow_write=False)
		tr.register("GET", "issuedinvoices", list_body)

		# Seed 2 local invoices: 1 unchanged, 1 (25760895) still at pre-payment RowVersion
		unchanged_row = next(r for r in list_body["Rows"] if r["IssuedInvoiceId"] != 25760895)
		store = _FakeStatusStore(
			{
				unchanged_row["IssuedInvoiceId"]: LocalInvoiceState(
					erp_name="SINV-OLD",
					minimax_id=unchanged_row["IssuedInvoiceId"],
					row_version=unchanged_row["RowVersion"],
					paid_value=unchanged_row["PaidValue"],
				),
				25760895: LocalInvoiceState(
					erp_name="SINV-T3",
					minimax_id=25760895,
					row_version="AAAAA+jQPy4=",  # old pre-payment version
					paid_value=0.0,
				),
			}
		)

		stats = run_issued_invoice_status_sync(transport=tr, store=store, payment_source="minimax")
		self.assertEqual(tr.call_count, 1)
		self.assertEqual(stats, {"checked": 2, "updated": 1, "payment_entries": 1, "drafts_deleted": 0})
		self.assertEqual(store.updates[0][0], 25760895)
		self.assertEqual(store.updates[0][1].payment_delta, 1000.0)

	def test_inbound_received_invoices_sync_is_idempotent(self):
		tr = FakeTransport(allow_write=False)
		tr.register("GET", "receivedinvoices", _load_body("t8_list.json"))

		store = _FakeInboundStore()
		first = run_received_invoices_sync(transport=tr, store=store)
		self.assertEqual(first, {"created": 1, "updated": 0, "skipped": 0})
		self.assertEqual(store.created_specs[0].bill_no, "TEST-ULAZ-001")
		self.assertEqual(store.created_specs[0].total_amount, 1200.0)

		second = run_received_invoices_sync(transport=tr, store=store)
		self.assertEqual(second, {"created": 0, "updated": 0, "skipped": 1})
		self.assertEqual(tr.call_count, 2)

	def test_inbound_received_invoices_fetches_detail_once_for_foreign_currency_fx(self):
		tr = FakeTransport(allow_write=False)
		list_body = {
			"Rows": [
				{
					"ReceivedInvoiceId": 88001,
					"DocumentReference": "EUR-INV-01",
					"Customer": {"ID": 1001, "Name": "FOREIGN SUPPLIER GMBH"},
					"Currency": {"ID": 3, "Name": "EUR"},
					"DateIssued": "2026-12-01T00:00:00",
					"DateReceived": "2026-12-02T00:00:00",
					"DateDue": "2026-12-15T00:00:00",
					"InvoiceAmount": 200.0,
					"InvoiceValue": 200.0,
					"PaidValue": 0.0,
					"Status": "P",
					"PaymentStatus": "NeplacanNezapadel",
					"RowVersion": "FX-V1",
				},
				{
					"ReceivedInvoiceId": 88002,
					"DocumentReference": "RSD-INV-02",
					"Customer": {"ID": 1002, "Name": "DOMESTIC SUPPLIER DOO"},
					"Currency": {"ID": 2, "Name": "RSD"},
					"DateIssued": "2026-12-01T00:00:00",
					"DateReceived": "2026-12-02T00:00:00",
					"DateDue": "2026-12-15T00:00:00",
					"InvoiceAmount": 12000.0,
					"InvoiceValue": 12000.0,
					"PaidValue": 0.0,
					"Status": "P",
					"PaymentStatus": "NeplacanNezapadel",
					"RowVersion": "RSD-V1",
				},
			],
			"TotalRows": 2,
			"CurrentPageNumber": 1,
			"PageSize": 100,
		}
		eur_detail_body = {
			"ReceivedInvoiceId": 88001,
			"DocumentReference": "EUR-INV-01",
			"Customer": {"ID": 1001, "Name": "FOREIGN SUPPLIER GMBH"},
			"Currency": {"ID": 3, "Name": "EUR"},
			"DateIssued": "2026-12-01T00:00:00",
			"DateReceived": "2026-12-02T00:00:00",
			"DateDue": "2026-12-15T00:00:00",
			"InvoiceAmount": 200.0,
			"InvoiceAmountDomesticCurrency": 23450.0,
			"InvoiceValue": 200.0,
			"PaidValue": 0.0,
			"Status": "P",
			"PaymentStatus": "NeplacanNezapadel",
			"RowVersion": "FX-V1",
		}
		tr.register("GET", "receivedinvoices", list_body)
		tr.register("GET", "receivedinvoices/88001", eur_detail_body)

		store = _FakeInboundStore()
		first = run_received_invoices_sync(transport=tr, store=store, company_currency="RSD")
		self.assertEqual(first, {"created": 2, "updated": 0, "skipped": 0})
		# 1 list GET + 1 detail GET for EUR invoice (0 detail GETs for RSD invoice)
		self.assertEqual(tr.call_count, 2)
		by_id = {spec.minimax_received_invoice_id: spec for spec in store.created_specs}
		self.assertAlmostEqual(by_id[88001].exchange_rate, 117.25, places=6)
		self.assertIsNone(by_id[88002].exchange_rate)

		# Subsequent sync makes 0 detail calls when RowVersion is unchanged
		second = run_received_invoices_sync(transport=tr, store=store, company_currency="RSD")
		self.assertEqual(second, {"created": 0, "updated": 0, "skipped": 2})
		self.assertEqual(tr.call_count, 3)

	def test_pdv_2027_helpers_and_preflight_validation_precedence(self):
		defaults = OrgDefaults(
			currency_id=2,
			issued_invoice_report_template_id=101,
			default_zero_vat_code="O",
			require_exemption_code_for_zero_vat=True,
		)
		si = SimpleNamespace(
			posting_date="2027-02-02",
			due_date="2027-02-12",
			grand_total=1000.0,
			minimax_invoice_type="R",
			minimax_is_advance=0,
			minimax_forward_to_sef_mode="Eracun",
			minimax_date_transaction="2027-01-31",
			minimax_date_transaction_from=None,
			minimax_zero_vat_code="O",
			minimax_vat_accounting_type="3.5",
			minimax_tax_exemption_reason_code="PDV-RS-24-1-1",
			minimax_document_reference=None,
			po_no="PO-2027-9",
			minimax_original_document_type="ON",
			minimax_original_document_date="2027-01-10",
			taxes=[],
			items=[],
		)
		row_inherit = SimpleNamespace(item_code="SRV-1", item_name="Service 1", qty=1.0, rate=500.0)
		row_override = SimpleNamespace(
			item_code="SRV-2",
			item_name="Service 2",
			qty=1.0,
			rate=500.0,
			minimax_zero_vat_code="R",
			minimax_vat_accounting_type="3.7",
			minimax_tax_exemption_reason_code="PDV-RS-10-2-3",
		)
		si.items = [row_inherit, row_override]

		self.assertEqual(resolve_line_pdv_fields(si, row_inherit, defaults), ("O", "3.5", "PDV-RS-24-1-1"))
		self.assertEqual(resolve_line_pdv_fields(si, row_override, defaults), ("R", "3.7", "PDV-RS-10-2-3"))

		header = extract_invoice_header_pdv_fields(si)
		self.assertEqual(header["date_issued"], "2027-02-02")
		self.assertEqual(header["date_transaction"], "2027-01-31")
		self.assertIsNone(header["date_transaction_from"])
		self.assertFalse(header["invoice_for_period"])
		self.assertEqual(header["document_reference"], "PO-2027-9")
		self.assertEqual(header["original_document_type"], "ON")
		self.assertEqual(header["original_document_date"], "2027-01-10")
		self.assertEqual(header["forward_to_sef"], "Eracun")

		settings_strict = SimpleNamespace(
			currency_id=2,
			issued_invoice_template_id=101,
			default_zero_vat_code="O",
			require_exemption_code_for_zero_vat=1,
		)
		self.assertEqual(preflight_validate_sales_invoice(si, settings_strict), [])

		# Setting DateTransactionFrom != DateTransaction on regular R invoice fails local preflight
		si.minimax_date_transaction_from = "2027-01-01"
		period_errs = preflight_validate_sales_invoice(si, settings_strict)
		self.assertTrue(any("credit notes or debit notes" in e for e in period_errs))
		si.minimax_date_transaction_from = None

		# Missing exemption code on 0% VAT row (non-N) triggers local preflight error
		si.minimax_tax_exemption_reason_code = None
		row_missing = SimpleNamespace(item_code="SRV-3", item_name="Service 3", qty=1.0, rate=500.0)
		si.items = [row_missing]
		errs = preflight_validate_sales_invoice(si, settings_strict)
		self.assertEqual(len(errs), 1)
		self.assertIn("TaxExemptionReasonCode", errs[0])

		# Switching row to 0% VatRate 'N' is allowed without TaxExemptionReasonCode
		row_missing.minimax_zero_vat_code = "N"
		self.assertEqual(preflight_validate_sales_invoice(si, settings_strict), [])

	def test_outbound_reconciles_eur_invoice_against_domestic_invoice_value(self):
		class _EurOutboundRepo(_FakeOutboundRepo):
			def build_invoice_input(self, record: OutboxRecord, transport):
				defaults = OrgDefaults(
					currency_id=2,
					issued_invoice_report_template_id=101,
					default_payment_method_id=401,
					default_forward_to_sef="Eracun",
				)
				inv = InvoiceBuildInput(
					customer_id=501,
					date_issued="2026-12-09",
					date_transaction="2026-12-09",
					date_due="2026-12-19",
					grand_total=120.0,
					base_grand_total=14058.0,
					currency_id=9,
					exchange_rate=117.15,
					lines=[
						InvoiceLineInput(
							item_id=601,
							quantity=1.0,
							price_net=100.0,
							vat_rate_id=4,
							vat_percent=20.0,
						)
					],
				)
				return inv, defaults

		tr = FakeTransport(allow_write=True)
		tr.register(
			"POST",
			"issuedinvoices",
			[],
			status=201,
			headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25792183?id=25792183"},
		)
		draft_eur = _load_body("t3_draft.json")
		draft_eur["IssuedInvoiceId"] = 25792183
		tr.register("GET", "issuedinvoices/25792183", draft_eur)
		tr.register("PUT", "issuedinvoices/25792183/actions/issue", _load_body("t20_3a_issue.json"))

		repo = _EurOutboundRepo()
		rec = OutboxRecord(
			name="MM-OUT-EUR",
			company="Test Co",
			reference_name="SINV-EUR",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=12,
		)
		res = execute_outbox_step(rec, repo=repo, transport=tr)
		self.assertEqual(res.status, "ISSUED")
		self.assertEqual(res.minimax_display_number, "2026-19")
		self.assertIsNone(res.last_error)
		self.assertTrue(repo.issued_results[0][1])  # reconciled == True!

	def test_outbound_pdv_2027_validation_error_fails_manual_with_zero_api_calls(self):
		class _InvalidPdvRepo(_FakeOutboundRepo):
			def build_invoice_input(self, record: OutboxRecord, transport):
				inv, _defaults = super().build_invoice_input(record, transport)
				strict_defaults = OrgDefaults(
					currency_id=2,
					issued_invoice_report_template_id=101,
					default_payment_method_id=401,
					require_exemption_code_for_zero_vat=True,
				)
				bad_inv = InvoiceBuildInput(
					customer_id=501,
					date_issued="2027-01-15",
					date_transaction="2027-01-15",
					date_due="2027-01-25",
					grand_total=1000.0,
					invoice_type="R",
					lines=[InvoiceLineInput(item_id=601, quantity=1.0, price_net=1000.0, vat_rate_id=2, vat_percent=0.0)],
				)
				return bad_inv, strict_defaults

		tr = FakeTransport(allow_write=True)
		repo = _InvalidPdvRepo()
		rec = OutboxRecord(
			name="MM-OUT-PDV-ERR",
			company="Test Co",
			reference_name="SINV-PDV-ERR",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=5,
		)
		res = execute_outbox_step(rec, repo=repo, transport=tr)
		self.assertEqual(res.status, "FAILED_MANUAL")
		self.assertEqual(tr.call_count, 0)
		self.assertFalse(repo.failures[0][0])
		self.assertIn("TaxExemptionReasonCode", res.last_error or "")

	def test_outbound_draft_only_mode_creates_draft_in_2_calls_and_proforma_issues_in_3(self):
		tr = FakeTransport(allow_write=True)
		tr.register(
			"POST",
			"issuedinvoices",
			[],
			status=201,
			headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25760895?id=25760895"},
		)
		tr.register("GET", "issuedinvoices/25760895", _load_body("t3_draft.json"))
		tr.register("PUT", "issuedinvoices/25760895/actions/issue", _load_body("t4_issue.json"))

		repo = _FakeOutboundRepo(grand_total=2160.0, outbound_mode="draft_only", auto_issue_proforma=True)
		rec = OutboxRecord(
			name="MM-OUT-DRAFT",
			company="Test Co",
			reference_name="SINV-DRAFT",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=12,
		)
		draft_res = execute_outbox_step(rec, repo=repo, transport=tr)
		self.assertEqual(draft_res.status, "DRAFT_AWAITING_ISSUE")
		self.assertEqual(draft_res.minimax_row_version, "AAAAA+jQLOs=")
		self.assertEqual(tr.call_count, 2)  # POST + GET only, 0 PUTs!
		self.assertEqual(len(repo.draft_awaiting_results), 1)
		self.assertTrue(repo.draft_awaiting_results[0][1])

		# Calling execute_outbox_step without force_issue must NOT touch Minimax
		noop_res = execute_outbox_step(draft_res, repo=repo, transport=tr)
		self.assertEqual(noop_res.status, "DRAFT_AWAITING_ISSUE")
		self.assertEqual(tr.call_count, 2)

		# Explicit manual issue (force_issue=True) runs GET + PUT -> ISSUED
		issued_res = execute_outbox_step(draft_res, repo=repo, transport=tr, force_issue=True)
		self.assertEqual(issued_res.status, "ISSUED")
		self.assertEqual(issued_res.minimax_display_number, "2026-12")
		self.assertEqual(tr.call_count, 4)

		# Proforma (P) with auto_issue_proforma=True still auto-issues in 3 calls
		tr_pf = FakeTransport(allow_write=True)
		tr_pf.register(
			"POST",
			"issuedinvoices",
			[],
			status=201,
			headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25792184?id=25792184"},
		)
		pf_draft = _load_body("t3_draft.json")
		pf_draft["IssuedInvoiceId"] = 25792184
		pf_draft["InvoiceType"] = "P"
		tr_pf.register("GET", "issuedinvoices/25792184", pf_draft)
		tr_pf.register("PUT", "issuedinvoices/25792184/actions/issue", _load_body("t20_3b_pf_issue.json"))

		pf_rec = OutboxRecord(
			name="MM-OUT-PF",
			company="Test Co",
			reference_name="SINV-PF",
			invoice_type="P",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=12,
		)
		pf_res = execute_outbox_step(pf_rec, repo=repo, transport=tr_pf)
		self.assertEqual(pf_res.status, "ISSUED")
		self.assertEqual(tr_pf.call_count, 3)

	def test_safe_delete_minimax_draft_guards_against_issued_and_404(self):
		# 1) Unpublished draft (Status='O') -> GET + DELETE
		tr_draft = FakeTransport(allow_write=True)
		tr_draft.register("GET", "issuedinvoices/25760895", _load_body("t3_draft.json"))
		tr_draft.register("DELETE", "issuedinvoices/25760895", [])
		res_del = safe_delete_minimax_draft(tr_draft, 25760895)
		self.assertEqual(res_del, {"outcome": "deleted"})
		self.assertEqual([c.method for c in tr_draft.calls], ["GET", "DELETE"])

		# 2) Already issued (Status='I') -> GET only, NEVER DELETE
		tr_issued = FakeTransport(allow_write=True)
		tr_issued.register("GET", "issuedinvoices/25760895", _load_body("t4_issued.json"))
		res_issued = safe_delete_minimax_draft(tr_issued, 25760895)
		self.assertEqual(res_issued["outcome"], "already_issued")
		self.assertEqual(res_issued["display_number"], "2026-12")
		self.assertEqual([c.method for c in tr_issued.calls], ["GET"])

		# 3) Already deleted (404) -> GET only
		tr_404 = FakeTransport(allow_write=True)
		tr_404.register("GET", "issuedinvoices/25760895", {"Message": "Not found"}, status=404)
		res_404 = safe_delete_minimax_draft(tr_404, 25760895)
		self.assertEqual(res_404, {"outcome": "already_deleted"})
		self.assertEqual([c.method for c in tr_404.calls], ["GET"])

	def test_status_sync_zero_desync_draft_lifecycle_and_call_counts(self):
		# Issued list contains 25760895 (paid 1000 of 2160) and another issued row
		issued_list = _load_body("t6_list_partial.json")
		extra_issued_id = issued_list["Rows"][0]["IssuedInvoiceId"]
		if extra_issued_id == 25760895:
			extra_issued_id = issued_list["Rows"][1]["IssuedInvoiceId"]

		# Draft list contains 2 drafts: untouched (1001) and modified (1002). Draft 1003 was deleted!
		draft_list = {
			"Rows": [
				{
					"IssuedInvoiceId": 1001,
					"InvoiceType": "R",
					"Status": "O",
					"PaymentStatus": "Osnutek",
					"InvoiceValue": 0.0,
					"PaidValue": 0.0,
					"RowVersion": "VER_UNTOUCHED",
				},
				{
					"IssuedInvoiceId": 1002,
					"InvoiceType": "R",
					"Status": "O",
					"PaymentStatus": "Osnutek",
					"InvoiceValue": 0.0,
					"PaidValue": 0.0,
					"RowVersion": "VER_MODIFIED",
				},
			],
			"TotalRows": 2,
			"CurrentPageNumber": 1,
			"PageSize": 100,
		}
		modified_draft_detail = _load_body("t3_draft.json")
		modified_draft_detail["IssuedInvoiceId"] = 1002
		modified_draft_detail["RowVersion"] = "VER_MODIFIED"

		tr = FakeTransport(allow_write=False)
		tr.register("GET", "issuedinvoices", issued_list)
		tr.register("GET", "issuedinvoices", draft_list)
		tr.register("GET", "issuedinvoices/1002", modified_draft_detail)

		store = _FakeStatusStore(
			{
				# Draft issued cleanly in Minimax with matching total -> Synced + PE created
				25760895: LocalInvoiceState(
					erp_name="SINV-ISSUED-OK",
					minimax_id=25760895,
					row_version="OLD_DRAFT_VER",
					paid_value=0.0,
					minimax_status="O",
					base_grand_total=2160.0,
				),
				# Draft issued in Minimax with mismatched total -> Amount Mismatch, 0 PE
				extra_issued_id: LocalInvoiceState(
					erp_name="SINV-ISSUED-BAD",
					minimax_id=extra_issued_id,
					row_version="OLD_DRAFT_VER_2",
					paid_value=0.0,
					minimax_status="O",
					base_grand_total=99999.0,
				),
				# Untouched draft -> 0 detail GETs
				1001: LocalInvoiceState(
					erp_name="SINV-DRAFT-OK",
					minimax_id=1001,
					row_version="VER_UNTOUCHED",
					paid_value=0.0,
					minimax_status="O",
					base_grand_total=2160.0,
				),
				# Modified draft (RowVersion changed, ERPNext total differs from 2160) -> 1 detail GET
				1002: LocalInvoiceState(
					erp_name="SINV-DRAFT-MOD",
					minimax_id=1002,
					row_version="VER_OLD",
					paid_value=0.0,
					minimax_status="O",
					base_grand_total=3000.0,
				),
				# Deleted draft -> missing from both lists -> mark_draft_deleted
				1003: LocalInvoiceState(
					erp_name="SINV-DRAFT-DEL",
					minimax_id=1003,
					row_version="VER_DEL",
					paid_value=0.0,
					minimax_status="O",
					base_grand_total=1200.0,
				),
			}
		)

		stats = run_issued_invoice_status_sync(transport=tr, store=store, payment_source="minimax")
		# Exactly 3 calls: GET ?Status=I, GET ?Status=O, GET issuedinvoices/1002 (none for 1001 or 1003!)
		self.assertEqual(tr.call_count, 3)
		self.assertEqual(
			stats,
			{"checked": 5, "updated": 3, "payment_entries": 1, "drafts_deleted": 1},
		)
		self.assertEqual(store.deleted_ids, [1003])

		by_id = {mid: dec for mid, dec in store.updates}
		self.assertEqual(by_id[25760895].sync_state, "Synced")
		self.assertTrue(by_id[25760895].should_create_payment_entry)
		self.assertEqual(by_id[extra_issued_id].sync_state, "Amount Mismatch")
		self.assertFalse(by_id[extra_issued_id].should_create_payment_entry)
		self.assertEqual(by_id[1002].sync_state, "Amount Mismatch")
		self.assertFalse(by_id[1002].reconciled)

	def test_strict_currency_resolution_and_auto_mapping(self):
		store = _InMemoryMappingStore()
		currencies = [
			Currency(currency_id=2, code="RSD", name="Srpski dinar"),
			Currency(currency_id=9, code="EUR", name="Evro"),
			Currency(currency_id=18, code="USD", name="Američki dolar"),
		]
		# Maps only matching ERPNext currencies with 0 API calls
		mapped_count = sync_currency_mappings(
			currencies=currencies,
			erp_currency_codes={"RSD", "EUR"},
			store=store,
		)
		self.assertEqual(mapped_count, 2)
		self.assertEqual(store.get_minimax_id("Currency", "EUR", "Currency"), 9)
		self.assertIsNone(store.get_minimax_id("Currency", "USD", "Currency"))

		catalog_json = json.dumps(
			{
				"currencies": [
					{"currency_id": 2, "code": "RSD", "name": "Srpski dinar"},
					{"currency_id": 18, "code": "USD", "name": "Američki dolar"},
				]
			}
		)
		# Company currency -> default_currency_id
		self.assertEqual(
			resolve_currency_id(
				currency_code="RSD",
				company_currency="RSD",
				default_currency_id=2,
				store=store,
				reference_catalog_json=catalog_json,
			),
			2,
		)
		# Mapped foreign currency -> from MappingStore
		self.assertEqual(
			resolve_currency_id(
				currency_code="EUR",
				company_currency="RSD",
				default_currency_id=2,
				store=store,
				reference_catalog_json=catalog_json,
			),
			9,
		)
		# Unmapped in store but present in reference_catalog_json -> from cache
		self.assertEqual(
			resolve_currency_id(
				currency_code="USD",
				company_currency="RSD",
				default_currency_id=2,
				store=store,
				reference_catalog_json=catalog_json,
			),
			18,
		)
		# Unknown currency -> MUST raise ValueError (never silently fall back to RSD!)
		with self.assertRaisesRegex(ValueError, "XYZ"):
			resolve_currency_id(
				currency_code="XYZ",
				company_currency="RSD",
				default_currency_id=2,
				store=store,
				reference_catalog_json=catalog_json,
			)

	def test_item_minimax_type_preserves_warehouse_for_non_stock_goods(self):
		self.assertEqual(
			resolve_item_minimax_type_and_goods_flag(
				is_advance=False, is_stock_item=False, minimax_item_type="B"
			),
			("B", True),
		)
		self.assertEqual(
			resolve_item_minimax_type_and_goods_flag(
				is_advance=False, is_stock_item=False, minimax_item_type="M"
			),
			("M", True),
		)
		self.assertEqual(
			resolve_item_minimax_type_and_goods_flag(
				is_advance=False, is_stock_item=True, minimax_item_type="S"
			),
			("S", False),
		)
		self.assertEqual(
			resolve_item_minimax_type_and_goods_flag(
				is_advance=True, is_stock_item=True, minimax_item_type="B"
			),
			("A", False),
		)

		defaults = OrgDefaults(
			currency_id=2,
			issued_invoice_report_template_id=101,
			default_warehouse_id=301,
			default_payment_method_id=401,
		)
		_, is_goods_b = resolve_item_minimax_type_and_goods_flag(
			is_advance=False, is_stock_item=False, minimax_item_type="B"
		)
		_, is_goods_s = resolve_item_minimax_type_and_goods_flag(
			is_advance=False, is_stock_item=False, minimax_item_type="S"
		)
		payload = build_issued_invoice_payload(
			InvoiceBuildInput(
				customer_id=501,
				date_issued="2026-12-10",
				date_transaction="2026-12-10",
				date_due="2026-12-20",
				grand_total=2400.0,
				lines=[
					InvoiceLineInput(
						item_id=701,
						quantity=1.0,
						price_net=1000.0,
						vat_rate_id=4,
						vat_percent=20.0,
						is_stock_item=is_goods_b,
					),
					InvoiceLineInput(
						item_id=702,
						quantity=1.0,
						price_net=1000.0,
						vat_rate_id=4,
						vat_percent=20.0,
						is_stock_item=is_goods_s,
					),
				],
			),
			defaults,
		)
		self.assertEqual(payload["IssuedInvoiceRows"][0]["Warehouse"], {"ID": 301})
		self.assertNotIn("Warehouse", payload["IssuedInvoiceRows"][1])

	def test_customer_catalog_sync_with_fixture_dedup_supplier_and_party_link(self):
		body = json.loads(json.dumps(_load_body("t2_customers.json")))
		long_name = "VERY LONG PARTNER DOO " * 8
		body["Rows"].append(
			{
				"CustomerId": 9999001,
				"Code": "C-LONG",
				"Name": long_name,
				"TaxNumber": "109999991",
				"Usage": "D",
			}
		)
		body["Rows"].append(
			{
				"CustomerId": 9999002,
				"Code": "C-INACTIVE",
				"Name": "Inactive Partner DOO",
				"TaxNumber": "109999992",
				"Usage": "N",
			}
		)
		body["TotalRows"] = len(body["Rows"])

		class _FakeCustomerSyncStore:
			def __init__(self, *, common_party_enabled: bool = True):
				self.common_party_enabled = common_party_enabled
				self.customers: dict[str, dict] = {
					"A1 Srbija": {"tax_id": "104704549", "name": "A1 Srbija"},
				}
				self.suppliers: dict[str, dict] = {
					"SUP-A1": {"tax_id": None, "name": "A1 Srbija d.o.o. Beograd"},
					"SUP-SVEN": {"tax_id": "100183084", "name": "SVEN COMMERCE DOO"},
				}
				self.cust_mappings: dict[int, str] = {}
				self.cust_by_erp: dict[str, int] = {}
				self.party_links: list[tuple[str, str]] = []

			def find_existing_customer(self, *, minimax_id: int, tax_number: str | None, safe_name: str):
				if minimax_id in self.cust_mappings:
					erp = self.cust_mappings[minimax_id]
					return erp, minimax_id
				if tax_number:
					for erp, data in self.customers.items():
						if data.get("tax_id") == tax_number:
							return erp, self.cust_by_erp.get(erp)
				for erp, data in self.customers.items():
					if data["name"].lower() == safe_name.lower():
						return erp, self.cust_by_erp.get(erp)
				return None, None

			def create_customer(self, mm_customer: Customer, *, safe_name: str) -> str:
				self.customers[safe_name] = {"tax_id": mm_customer.tax_number, "name": safe_name}
				return safe_name

			def enrich_customer(self, erp_name: str, mm_customer: Customer, *, safe_name: str) -> bool:
				cur = self.customers[erp_name]
				if cur.get("name") != safe_name:
					cur["name"] = safe_name
					return True
				return False

			def save_customer_mapping(self, erp_name: str, mm_customer: Customer, *, safe_name: str) -> None:
				self.cust_mappings[mm_customer.customer_id] = erp_name
				self.cust_by_erp[erp_name] = mm_customer.customer_id

			def enrich_matching_supplier(self, mm_customer: Customer, *, safe_name: str):
				for sname, sdata in self.suppliers.items():
					if sdata.get("tax_id") == mm_customer.tax_number or sdata["name"].lower() == safe_name.lower():
						enriched = bool(mm_customer.tax_number and sdata.get("tax_id") != mm_customer.tax_number)
						if enriched:
							sdata["tax_id"] = mm_customer.tax_number
						return sname, enriched
				return None, False

			def ensure_party_link(self, customer_name: str, supplier_name: str) -> bool:
				if not self.common_party_enabled:
					return False
				if (customer_name, supplier_name) in self.party_links:
					return False
				self.party_links.append((customer_name, supplier_name))
				return True

		tr = FakeTransport(allow_write=False)
		tr.register("GET", "customers", body)
		store_on = _FakeCustomerSyncStore(common_party_enabled=True)
		stats_on = run_customer_catalog_sync(transport=tr, store=store_on)

		self.assertEqual(tr.call_count, 1)
		# t2_customers has 6 rows (2x Test_Klient), +1 long row, +1 inactive -> 1 existing updated (A1),
		# 5 created (Paragraf, Sven, Test_Klient #1, Vientra, Long), 2 skipped (Test_Klient #2 + Inactive)
		self.assertEqual(stats_on["created"], 5)
		self.assertEqual(stats_on["updated"], 1)
		self.assertEqual(stats_on["skipped"], 2)
		self.assertEqual(stats_on["suppliers_enriched"], 1)
		self.assertEqual(stats_on["party_links_created"], 2)
		self.assertEqual(store_on.cust_mappings[9976691], "Test_Klient")
		self.assertNotIn(9976707, store_on.cust_mappings)
		long_erp = store_on.cust_mappings[9999001]
		self.assertLessEqual(len(long_erp), 140)
		self.assertFalse(long_erp.endswith(" "))

		# When Common Party Accounting is disabled -> 0 Party Links created
		tr2 = FakeTransport(allow_write=False)
		tr2.register("GET", "customers", body)
		store_off = _FakeCustomerSyncStore(common_party_enabled=False)
		stats_off = run_customer_catalog_sync(transport=tr2, store=store_off)
		self.assertEqual(stats_off["party_links_created"], 0)
		self.assertEqual(store_off.party_links, [])

	def test_frappe_mark_failed_manual_retry_and_refresh_payment_delta(self):
		set_values: list[tuple[str, str, dict, bool]] = []
		enqueued: list[dict] = []
		committed = [0]

		outbox_rows = {
			"MM-OUT-FAIL": {
				"name": "MM-OUT-FAIL",
				"status": "FAILED_MANUAL",
				"company": "Test Co",
			}
		}
		si_doc = SimpleNamespace(
			name="SINV-FAIL-1",
			company="Test Co",
			docstatus=1,
			minimax_skip_sync=0,
			is_return=0,
			minimax_invoice_type="R",
			minimax_is_advance=0,
			minimax_id="25760895",
			minimax_status="I",
			minimax_row_version="AAAAA+jQPy4=",
			minimax_paid_value=0.0,
			base_grand_total=2160.0,
			posting_date="2026-12-08",
			due_date="2026-12-15",
			grand_total=2160.0,
			taxes=[],
			items=[SimpleNamespace(item_code="SRV-1", item_name="Service", qty=1.0, rate=1800.0)],
		)
		settings_doc = SimpleNamespace(
			company="Test Co",
			enabled=1,
			organisation_id="1",
			daily_quota=1000,
			monthly_quota=20000,
			background_quota_ratio=0.7,
			currency_id=2,
			issued_invoice_template_id=101,
			default_zero_vat_code="O",
			require_exemption_code_for_zero_vat=0,
			payment_source="minimax",
		)

		def _db_get_value(doctype, filters_or_name, fieldname=None, as_dict=False):
			if doctype == "Minimax Outbox" and isinstance(filters_or_name, dict):
				row = outbox_rows.get("MM-OUT-FAIL")
				if row and filters_or_name.get("reference_name") == "SINV-FAIL-1":
					return dict(row) if as_dict else row["name"]
				return None
			return None

		def _db_set_value(doctype, name, values, update_modified=True):
			set_values.append((doctype, name, dict(values), update_modified))
			if doctype == "Minimax Outbox" and name in outbox_rows:
				outbox_rows[name].update(values)

		fake_db = SimpleNamespace(
			exists=lambda dt, name: dt == "Minimax Settings" and name == "Test Co",
			get_value=_db_get_value,
			set_value=_db_set_value,
			commit=lambda: committed.__setitem__(0, committed[0] + 1),
		)
		fake_frappe = ModuleType("frappe")
		fake_frappe.db = fake_db
		fake_frappe._ = lambda msg: msg
		fake_frappe.get_doc = lambda dt, name=None: (
			settings_doc if dt == "Minimax Settings" else si_doc
		)
		fake_frappe.get_all = lambda *args, **kwargs: []
		fake_frappe.enqueue = lambda method, **kwargs: enqueued.append({"method": method, **kwargs})
		fake_frappe.throw = lambda msg: (_ for _ in ()).throw(RuntimeError(msg))

		fake_frappe_utils = ModuleType("frappe.utils")
		fake_frappe_utils.now_datetime = lambda: datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

		with patch.dict(sys.modules, {"frappe": fake_frappe, "frappe.utils": fake_frappe_utils}):
			# 1) mark_failed updates both Minimax Outbox and Sales Invoice
			repo = FrappeOutboundRepository(settings_doc)
			rec = OutboxRecord(
				name="MM-OUT-FAIL",
				company="Test Co",
				reference_name="SINV-FAIL-1",
				invoice_type="R",
				is_advance=False,
				status="FAILED_MANUAL",
				attempts=1,
				max_attempts=12,
			)
			repo.mark_failed(rec, retryable=False, error_message="HTTP 409 conflict", next_retry_at=None)
			si_updates = [v for dt, _, v, _ in set_values if dt == "Sales Invoice"]
			self.assertEqual(si_updates[-1]["minimax_sync_state"], "Sync Failed")
			self.assertIn("409", si_updates[-1]["minimax_sync_warning"])

			rec_retry = OutboxRecord(
				name="MM-OUT-FAIL",
				company="Test Co",
				reference_name="SINV-FAIL-1",
				invoice_type="R",
				is_advance=False,
				status="FAILED_RETRYABLE",
				attempts=1,
				max_attempts=12,
			)
			repo.mark_failed(
				rec_retry,
				retryable=True,
				error_message="Timeout",
				next_retry_at=datetime(2026, 12, 10, 12, 5, tzinfo=timezone.utc),
			)
			si_updates = [v for dt, _, v, _ in set_values if dt == "Sales Invoice"]
			self.assertEqual(si_updates[-1]["minimax_sync_state"], "Retry Scheduled")

			# 2) enqueue_sales_invoice_manual resets failed outbox row and re-enqueues
			res_retry = enqueue_sales_invoice_manual("SINV-FAIL-1")
			self.assertEqual(res_retry["outbox_name"], "MM-OUT-FAIL")
			self.assertEqual(outbox_rows["MM-OUT-FAIL"]["status"], "QUEUED")
			self.assertEqual(outbox_rows["MM-OUT-FAIL"]["attempts"], 0)
			self.assertIsNone(outbox_rows["MM-OUT-FAIL"]["next_retry_at"])
			self.assertEqual(len(enqueued), 1)
			self.assertEqual(enqueued[0]["outbox_name"], "MM-OUT-FAIL")
			si_updates = [v for dt, _, v, _ in set_values if dt == "Sales Invoice"]
			self.assertIsNone(si_updates[-1]["minimax_sync_state"])
			self.assertIsNone(si_updates[-1]["minimax_sync_warning"])

			# 3) refresh_invoice_status_from_minimax_impl creates Payment Entry delta when payment_source='minimax'
			partial_detail = _load_body("t6_partial_detail.json")
			tr_pay = FakeTransport(allow_write=False)
			tr_pay.register("GET", "issuedinvoices/25760895", partial_detail)

			pe_deltas: list[tuple[str, float]] = []
			with patch(
				"rs_minimax_bridge_v2.services.sync_status.FrappeStatusSyncStore._create_payment_entry_delta",
				side_effect=lambda name, delta: pe_deltas.append((name, delta)),
			):
				res_refresh = refresh_invoice_status_from_minimax_impl("SINV-FAIL-1", transport=tr_pay)
			self.assertEqual(tr_pay.call_count, 1)
			self.assertTrue(res_refresh["payment_entry_created"])
			self.assertEqual(pe_deltas, [("SINV-FAIL-1", 1000.0)])

			# With payment_source='none' or Amount Mismatch, _create_payment_entry_delta is NOT called
			settings_doc.payment_source = "none"
			tr_none = FakeTransport(allow_write=False)
			tr_none.register("GET", "issuedinvoices/25760895", partial_detail)
			pe_deltas.clear()
			with patch(
				"rs_minimax_bridge_v2.services.sync_status.FrappeStatusSyncStore._create_payment_entry_delta",
				side_effect=lambda name, delta: pe_deltas.append((name, delta)),
			):
				res_none = refresh_invoice_status_from_minimax_impl("SINV-FAIL-1", transport=tr_none)
			self.assertFalse(res_none["payment_entry_created"])
			self.assertEqual(pe_deltas, [])

			settings_doc.payment_source = "minimax"
			si_doc.base_grand_total = 99999.0
			tr_mismatch = FakeTransport(allow_write=False)
			tr_mismatch.register("GET", "issuedinvoices/25760895", partial_detail)
			with patch(
				"rs_minimax_bridge_v2.services.sync_status.FrappeStatusSyncStore._create_payment_entry_delta",
				side_effect=lambda name, delta: pe_deltas.append((name, delta)),
			):
				res_mm = refresh_invoice_status_from_minimax_impl("SINV-FAIL-1", transport=tr_mismatch)
			self.assertFalse(res_mm["payment_entry_created"])
			self.assertEqual(res_mm["minimax_sync_state"], "Amount Mismatch")
			self.assertEqual(pe_deltas, [])

	def test_item_tax_template_precedence_in_preflight_validation(self):
		defaults = OrgDefaults(
			currency_id=2,
			issued_invoice_report_template_id=101,
			default_zero_vat_code="O",
			require_exemption_code_for_zero_vat=True,
		)
		si = SimpleNamespace(
			posting_date="2027-02-02",
			due_date="2027-02-12",
			grand_total=1000.0,
			minimax_invoice_type="R",
			minimax_is_advance=0,
			minimax_forward_to_sef_mode="Eracun",
			minimax_date_transaction="2027-02-02",
			minimax_date_transaction_from=None,
			minimax_zero_vat_code=None,
			minimax_vat_accounting_type=None,
			minimax_tax_exemption_reason_code=None,
			minimax_document_reference=None,
			po_no=None,
			minimax_original_document_type=None,
			minimax_original_document_date=None,
			taxes=[],
			items=[
				SimpleNamespace(
					item_code="EXPORT-SRV",
					item_name="Export Service",
					qty=1.0,
					rate=1000.0,
					item_tax_template="RS PDV 0% Export",
				)
			],
		)
		tpl_map = {
			"RS PDV 0% Export": {
				"minimax_zero_vat_code": "O",
				"minimax_vat_accounting_type": "3.5",
				"minimax_tax_exemption_reason_code": "PDV-RS-24-1-1",
			}
		}
		self.assertEqual(
			resolve_line_pdv_fields(
				si,
				si.items[0],
				defaults,
				item_tax_template_meta=tpl_map["RS PDV 0% Export"],
			),
			("O", "3.5", "PDV-RS-24-1-1"),
		)
		settings_strict = SimpleNamespace(
			currency_id=2,
			issued_invoice_template_id=101,
			default_zero_vat_code="O",
			require_exemption_code_for_zero_vat=1,
		)
		# Passes strict PDV-2027 validation without any manual codes on Sales Invoice!
		self.assertEqual(
			preflight_validate_sales_invoice(
				si,
				settings_strict,
				template_loader=lambda name: tpl_map.get(name),
			),
			[],
		)

	def test_quotation_proforma_flow_submit_retry_and_execute_3_calls(self):
		inserted_outbox: list[dict] = []
		outbox_rows: dict[str, dict] = {}
		enqueued: list[dict] = []
		set_values: list[tuple[str, str, dict]] = []

		qt_customer = SimpleNamespace(
			name="QTN-0001",
			company="Test Co",
			docstatus=1,
			quotation_to="Customer",
			party_name="CUST-1",
			currency="RSD",
			conversion_rate=1.0,
			transaction_date="2026-12-09",
			valid_till="2026-12-19",
			grand_total=1200.0,
			base_grand_total=1200.0,
			minimax_skip_sync=0,
			minimax_zero_vat_code=None,
			minimax_status=None,
			taxes=[SimpleNamespace(rate=20.0, item_wise_tax_detail=None)],
			items=[
				SimpleNamespace(
					item_code="SRV-1",
					item_name="Consulting",
					description="Consulting",
					qty=1.0,
					rate=1000.0,
					price_list_rate=1000.0,
					discount_percentage=0.0,
					uom="kom",
					warehouse=None,
					item_tax_template=None,
				)
			],
		)
		qt_lead = SimpleNamespace(
			name="QTN-LEAD",
			company="Test Co",
			docstatus=1,
			quotation_to="Lead",
			party_name="LEAD-1",
			minimax_skip_sync=0,
		)
		qt_skip = SimpleNamespace(
			name="QTN-SKIP",
			company="Test Co",
			docstatus=1,
			quotation_to="Customer",
			party_name="CUST-1",
			minimax_skip_sync=1,
		)
		cust_doc = SimpleNamespace(
			name="CUST-1",
			customer_name="Test Klient DOO",
			customer_primary_address=None,
			tax_id="100000001",
			minimax_registration_number=None,
			minimax_budget_user_number=None,
			minimax_subject_to_vat="D",
			minimax_einvoice_issuing="SeNePripravlja",
		)
		catalog_json = json.dumps(
			{
				"vat_rates": [{"vat_rate_id": 4, "code": "S", "percent": 20.0}],
				"currencies": [{"currency_id": 2, "code": "RSD", "name": "Srpski dinar"}],
			}
		)
		settings_doc = SimpleNamespace(
			company="Test Co",
			enabled=1,
			allow_write=1,
			outbound_mode="draft_only",
			auto_issue_proforma=1,
			currency_id=2,
			issued_invoice_template_id=101,
			proforma_template_id=102,
			proforma_numbering_id=202,
			default_payment_method_id=401,
			default_forward_to_sef="Eracun",
			auto_create_customers=0,
			auto_create_items=0,
			reference_catalog_json=catalog_json,
		)

		def _db_get_value(doctype, filters_or_name, fieldname=None, as_dict=False):
			if doctype == "Minimax Outbox" and isinstance(filters_or_name, dict):
				ref_name = filters_or_name.get("reference_name")
				ref_dt = filters_or_name.get("reference_doctype")
				for row in outbox_rows.values():
					if row["reference_doctype"] == ref_dt and row["reference_name"] == ref_name:
						return dict(row) if as_dict else row["name"]
				return None
			if doctype == "Company":
				return "RSD"
			if doctype == "Minimax Mapping":
				if filters_or_name.get("erp_doctype") == "Customer":
					return 501
				if filters_or_name.get("erp_doctype") == "Item":
					return 601
				return None
			if doctype == "Item":
				return {"is_stock_item": 0, "minimax_item_type": "S"}
			return None

		def _db_set_value(doctype, name, values, update_modified=True):
			set_values.append((doctype, name, dict(values)))
			if doctype == "Minimax Outbox" and name in outbox_rows:
				outbox_rows[name].update(values)

		def _get_doc(doctype_or_dict, name=None):
			if isinstance(doctype_or_dict, dict):
				doc_copy = dict(doctype_or_dict)
				outbox_name = f"MM-OUT-QT-{len(inserted_outbox) + 1}"
				doc_copy["name"] = outbox_name
				inserted_outbox.append(doc_copy)
				outbox_rows[outbox_name] = doc_copy
				return SimpleNamespace(
					name=outbox_name,
					insert=lambda ignore_permissions=True: None,
				)
			if doctype_or_dict == "Minimax Settings":
				return settings_doc
			if doctype_or_dict == "Quotation":
				return qt_customer
			if doctype_or_dict == "Customer":
				return cust_doc
			raise KeyError(doctype_or_dict)

		fake_db = SimpleNamespace(
			exists=lambda dt, name: dt == "Minimax Settings" and name == "Test Co",
			get_value=_db_get_value,
			set_value=_db_set_value,
			commit=lambda: None,
		)
		fake_frappe = ModuleType("frappe")
		fake_frappe.db = fake_db
		fake_frappe._ = lambda msg: msg
		fake_frappe.get_doc = _get_doc
		fake_frappe.get_all = lambda *args, **kwargs: []
		fake_frappe.enqueue = lambda method, **kwargs: enqueued.append({"method": method, **kwargs})
		fake_frappe.throw = lambda msg: (_ for _ in ()).throw(RuntimeError(msg))

		fake_frappe_utils = ModuleType("frappe.utils")
		fake_frappe_utils.now_datetime = lambda: datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)

		with patch.dict(sys.modules, {"frappe": fake_frappe, "frappe.utils": fake_frappe_utils}):
			# Lead and skip_sync=1 are ignored with 0 outbox rows
			self.assertIsNone(on_quotation_submit(qt_lead))
			self.assertIsNone(on_quotation_submit(qt_skip))
			self.assertEqual(len(inserted_outbox), 0)

			# Customer Quotation auto-enqueues with flow_type='proforma' and invoice_type='P'
			outbox_id = on_quotation_submit(qt_customer)
			self.assertEqual(outbox_id, "MM-OUT-QT-1")
			self.assertEqual(inserted_outbox[0]["reference_doctype"], "Quotation")
			self.assertEqual(inserted_outbox[0]["flow_type"], "proforma")
			self.assertEqual(inserted_outbox[0]["invoice_type"], "P")
			self.assertEqual(len(enqueued), 1)

			# Manual retry works on failed Quotation outbox
			outbox_rows[outbox_id]["status"] = "FAILED_MANUAL"
			retry_res = enqueue_quotation_manual("QTN-0001")
			self.assertEqual(retry_res["outbox_name"], outbox_id)
			self.assertEqual(outbox_rows[outbox_id]["status"], "QUEUED")
			self.assertEqual(len(enqueued), 2)

			# Execute outbox step end-to-end with FakeTransport (3 API calls in draft_only mode)
			tr = FakeTransport(allow_write=True)
			tr.register(
				"POST",
				"issuedinvoices",
				[],
				status=201,
				headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25792184?id=25792184"},
			)
			pf_draft = _load_body("t3_draft.json")
			pf_draft["IssuedInvoiceId"] = 25792184
			pf_draft["InvoiceType"] = "P"
			tr.register("GET", "issuedinvoices/25792184", pf_draft)
			pf_issued = json.loads(json.dumps(_load_body("t20_3b_pf_issue.json")))
			pf_issued["Data"]["PaymentReference"] = "PF-2026-5"
			tr.register("PUT", "issuedinvoices/25792184/actions/issue", pf_issued)

			rec = OutboxRecord(
				name=outbox_id,
				company="Test Co",
				reference_name="QTN-0001",
				invoice_type="P",
				is_advance=False,
				status="QUEUED",
				attempts=0,
				max_attempts=12,
				reference_doctype="Quotation",
				flow_type="proforma",
			)
			result = execute_outbox_step(
				rec,
				repo=FrappeOutboundRepository(settings_doc),
				transport=tr,
			)
			self.assertEqual(result.status, "ISSUED")
			self.assertEqual(result.minimax_display_number, "2026-5")
			self.assertEqual(tr.call_count, 3)

			post_body = tr.calls[0].json_body
			self.assertEqual(post_body["InvoiceType"], "P")
			self.assertIsNone(post_body["DateTransaction"])
			self.assertEqual(post_body["DateDue"], "2026-12-19T00:00:00")
			self.assertNotIn("ForwardToSEF", post_body)

			qt_updates = [vals for dt, _, vals in set_values if dt == "Quotation"]
			self.assertTrue(qt_updates)
			last_qt_update = qt_updates[-1]
			self.assertEqual(last_qt_update["minimax_number"], "2026-5")
			self.assertEqual(last_qt_update["minimax_payment_reference"], "PF-2026-5")
			# Sales Invoice-only SEF/payment fields must NOT be written onto Quotation
			self.assertNotIn("minimax_forward_to_sef", last_qt_update)
			self.assertNotIn("minimax_paid_value", last_qt_update)

	def test_sales_invoice_validate_autofills_aab_proforma_ref_and_before_cancel_guard(self):
		def _get_all(doctype, filters=None, fields=None, **kwargs):
			if doctype == "Sales Order Item":
				return [{"prevdoc_docname": "QTN-0001"}]
			if doctype == "Quotation":
				return [
					{
						"name": "QTN-0001",
						"minimax_number": "PF-2026-7",
						"minimax_status": "I",
						"transaction_date": "2026-10-16",
					}
				]
			return []

		fake_frappe = ModuleType("frappe")
		fake_frappe._ = lambda msg: msg
		fake_frappe.get_all = _get_all
		fake_frappe.throw = lambda msg: (_ for _ in ()).throw(RuntimeError(msg))

		with patch.dict(sys.modules, {"frappe": fake_frappe}):
			si = SimpleNamespace(
				name="SINV-FROM-SO",
				is_return=0,
				minimax_skip_sync=0,
				minimax_document_reference=None,
				minimax_original_document_type=None,
				minimax_original_document_date=None,
				minimax_status="O",
				flags=SimpleNamespace(minimax_allow_cancel_issued=False),
				items=[SimpleNamespace(sales_order="SO-0001")],
			)
			on_sales_invoice_validate(si)
			self.assertEqual(si.minimax_document_reference, "PF-2026-7")
			self.assertEqual(si.minimax_original_document_type, "AAB")
			self.assertEqual(si.minimax_original_document_date, "2026-10-16")

			# Draft status='O' allows cancel
			on_sales_invoice_before_cancel(si)

			# Issued status='I' blocks direct cancel unless admin override flag is set
			si.minimax_status = "I"
			with self.assertRaisesRegex(RuntimeError, "Return / Credit Note"):
				on_sales_invoice_before_cancel(si)

			si.flags.minimax_allow_cancel_issued = True
			on_sales_invoice_before_cancel(si)

	def test_advance_payment_entry_end_to_end_and_final_si_deduction_no_duplicate_pe(self):
		inserted_outbox: list[dict] = []
		outbox_rows: dict[str, dict] = {}
		enqueued: list[dict] = []
		set_values: list[tuple[str, str, dict]] = []

		pe_doc = SimpleNamespace(
			name="ACC-PAY-0001",
			company="Test Co",
			docstatus=1,
			payment_type="Receive",
			party_type="Customer",
			party="CUST-1",
			paid_from_account_currency="RSD",
			paid_to_account_currency="RSD",
			paid_amount=600.0,
			base_paid_amount=600.0,
			unallocated_amount=600.0,
			source_exchange_rate=1.0,
			posting_date="2026-12-09",
			reference_date="2026-12-09",
			minimax_advance_vat_percent=20.0,
			minimax_zero_vat_code=None,
			minimax_tax_exemption_reason_code=None,
			minimax_id=None,
			minimax_number=None,
			minimax_advance_row_id=None,
			minimax_status=None,
			flags=SimpleNamespace(minimax_allow_cancel_issued=False),
			references=[],
		)
		si_final = SimpleNamespace(
			name="SINV-FINAL-1",
			company="Test Co",
			docstatus=1,
			customer="CUST-1",
			currency="RSD",
			conversion_rate=1.0,
			posting_date="2026-12-10",
			due_date="2026-12-20",
			grand_total=1200.0,
			base_grand_total=1200.0,
			total_advance=600.0,
			minimax_id="25792299",
			minimax_status="I",
			minimax_row_version="OLD_VER",
			minimax_paid_value=0.0,
			minimax_is_advance=0,
			taxes=[SimpleNamespace(rate=20.0, item_wise_tax_detail=None)],
			items=[
				SimpleNamespace(
					item_code="GOODS-1",
					item_name="Goods 1",
					description="Goods 1",
					qty=1.0,
					rate=1000.0,
					price_list_rate=1000.0,
					discount_percentage=0.0,
					uom="kom",
					warehouse="WH-1",
					item_tax_template=None,
				)
			],
			advances=[
				SimpleNamespace(
					reference_type="Payment Entry",
					reference_name="ACC-PAY-0001",
					allocated_amount=600.0,
				)
			],
		)
		cust_doc = SimpleNamespace(
			name="CUST-1",
			customer_name="Test Klient",
			customer_primary_address=None,
			tax_id="100000001",
			minimax_registration_number=None,
			minimax_budget_user_number=None,
			minimax_subject_to_vat="D",
			minimax_einvoice_issuing="SeNePripravlja",
		)
		catalog_json = json.dumps(
			{
				"vat_rates": [{"vat_rate_id": 4, "code": "S", "percent": 20.0}],
				"currencies": [{"currency_id": 2, "code": "RSD", "name": "Srpski dinar"}],
			}
		)
		settings_doc = SimpleNamespace(
			company="Test Co",
			enabled=1,
			allow_write=1,
			organisation_id="1",
			daily_quota=1000,
			monthly_quota=20000,
			background_quota_ratio=0.7,
			outbound_mode="auto_issue",
			auto_issue_proforma=1,
			currency_id=2,
			issued_invoice_template_id=101,
			advance_template_id=104,
			advance_numbering_id=204,
			default_warehouse_id=301,
			default_payment_method_id=401,
			advance_item_code="AVANS",
			payment_source="minimax",
			auto_create_customers=0,
			auto_create_items=0,
			reference_catalog_json=catalog_json,
		)

		def _db_get_value(doctype, filters_or_name, fieldname=None, as_dict=False):
			if doctype == "Minimax Outbox" and isinstance(filters_or_name, dict):
				ref_name = filters_or_name.get("reference_name")
				ref_dt = filters_or_name.get("reference_doctype")
				for row in outbox_rows.values():
					if row["reference_doctype"] == ref_dt and row["reference_name"] == ref_name:
						return dict(row) if as_dict else row["name"]
				return None
			if doctype == "Company":
				return "RSD"
			if doctype == "Minimax Mapping":
				dt = filters_or_name.get("erp_doctype")
				name = filters_or_name.get("erp_name")
				if dt == "Customer":
					return 501
				if dt == "Item":
					return 778 if name == "AVANS" else 601
				return None
			if doctype == "Item":
				if filters_or_name == "AVANS":
					return "Avans test"
				return {"is_stock_item": 0, "minimax_item_type": "B"}
			if doctype == "Payment Entry" and filters_or_name == "ACC-PAY-0001":
				return {
					"minimax_id": pe_doc.minimax_id,
					"minimax_number": pe_doc.minimax_number,
					"minimax_status": pe_doc.minimax_status,
					"minimax_advance_row_id": pe_doc.minimax_advance_row_id,
					"minimax_advance_vat_percent": pe_doc.minimax_advance_vat_percent,
					"minimax_zero_vat_code": pe_doc.minimax_zero_vat_code,
					"minimax_tax_exemption_reason_code": pe_doc.minimax_tax_exemption_reason_code,
				}
			return None

		def _db_set_value(doctype, name, values, update_modified=True):
			set_values.append((doctype, name, dict(values)))
			if doctype == "Minimax Outbox" and name in outbox_rows:
				outbox_rows[name].update(values)
			elif doctype == "Payment Entry" and name == pe_doc.name:
				for k, v in values.items():
					setattr(pe_doc, k, v)

		def _get_doc(doctype_or_dict, name=None):
			if isinstance(doctype_or_dict, dict):
				doc_copy = dict(doctype_or_dict)
				outbox_name = f"MM-OUT-AV-{len(inserted_outbox) + 1}"
				doc_copy["name"] = outbox_name
				inserted_outbox.append(doc_copy)
				outbox_rows[outbox_name] = doc_copy
				return SimpleNamespace(name=outbox_name, insert=lambda ignore_permissions=True: None)
			if doctype_or_dict == "Minimax Settings":
				return settings_doc
			if doctype_or_dict == "Payment Entry":
				return pe_doc
			if doctype_or_dict == "Sales Invoice":
				return si_final
			if doctype_or_dict == "Customer":
				return cust_doc
			raise KeyError(doctype_or_dict)

		fake_db = SimpleNamespace(
			exists=lambda dt, name: dt == "Minimax Settings" and name == "Test Co",
			get_value=_db_get_value,
			set_value=_db_set_value,
			commit=lambda: None,
		)
		fake_frappe = ModuleType("frappe")
		fake_frappe.db = fake_db
		fake_frappe._ = lambda msg: msg
		fake_frappe.get_doc = _get_doc
		fake_frappe.get_all = lambda *args, **kwargs: []
		fake_frappe.enqueue = lambda method, **kwargs: enqueued.append({"method": method, **kwargs})
		fake_frappe.throw = lambda msg: (_ for _ in ()).throw(RuntimeError(msg))

		fake_frappe_utils = ModuleType("frappe.utils")
		fake_frappe_utils.now_datetime = lambda: datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)

		with patch.dict(sys.modules, {"frappe": fake_frappe, "frappe.utils": fake_frappe_utils}):
			# 1) Explicit button enqueues Advance Invoice outbox
			res_enq = enqueue_advance_payment_entry_manual("ACC-PAY-0001")
			outbox_id = res_enq["outbox_name"]
			self.assertEqual(inserted_outbox[0]["reference_doctype"], "Payment Entry")
			self.assertEqual(inserted_outbox[0]["flow_type"], "advance")
			self.assertEqual(inserted_outbox[0]["is_advance"], 1)

			# 2) Execute AV- step (auto_issue=True -> 3 calls)
			tr_av = FakeTransport(allow_write=True)
			tr_av.register(
				"POST",
				"issuedinvoices",
				[],
				status=201,
				headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25792210?id=25792210"},
			)
			av_draft = _load_body("t20_3b_av_v2_issue_before.json")
			tr_av.register("GET", "issuedinvoices/25792210", av_draft)
			tr_av.register("PUT", "issuedinvoices/25792210/actions/issue", _load_body("t20_3b_av_v2_issue.json"))

			av_rec = OutboxRecord(
				name=outbox_id,
				company="Test Co",
				reference_name="ACC-PAY-0001",
				invoice_type="R",
				is_advance=True,
				status="QUEUED",
				attempts=0,
				max_attempts=12,
				reference_doctype="Payment Entry",
				flow_type="advance",
			)
			av_res = execute_outbox_step(
				av_rec,
				repo=FrappeOutboundRepository(settings_doc),
				transport=tr_av,
			)
			self.assertEqual(av_res.status, "ISSUED")
			self.assertEqual(tr_av.call_count, 3)

			post_av = tr_av.calls[0].json_body
			self.assertEqual(post_av["IssuedInvoiceRows"][0]["VatAccountingType"], "3.9")
			self.assertEqual(post_av["IssuedInvoiceRows"][0]["Price"], 500.0)
			self.assertNotIn("Warehouse", post_av["IssuedInvoiceRows"][0])
			self.assertEqual(post_av["IssuedInvoicePaymentMethods"][0]["AlreadyPaid"], "D")
			self.assertEqual(post_av["IssuedInvoicePaymentMethods"][0]["Amount"], 600.0)

			# Saved row_id + number + payment_reference onto Payment Entry
			self.assertEqual(pe_doc.minimax_advance_row_id, 56623846)
			self.assertEqual(pe_doc.minimax_number, "2026-20")
			self.assertEqual(pe_doc.minimax_payment_reference, "202620")

			# Cancel of issued AV- Payment Entry is blocked
			with self.assertRaisesRegex(RuntimeError, "already issued"):
				on_payment_entry_before_cancel(pe_doc)

			# 3) Final Sales Invoice with si.advances builds negative '-1' deduction row
			tr_final = FakeTransport(allow_write=True)
			tr_final.register(
				"POST",
				"issuedinvoices",
				[],
				status=201,
				headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25792299?id=25792299"},
			)
			final_draft = _load_body("t3_draft.json")
			final_draft["IssuedInvoiceId"] = 25792299
			tr_final.register("GET", "issuedinvoices/25792299", final_draft)
			final_issued = json.loads(json.dumps(_load_body("t4_issue.json")))
			final_issued["Data"]["IssuedInvoiceId"] = 25792299
			final_issued["Data"]["InvoiceValue"] = 1200.0
			final_issued["Data"]["PaidValue"] = 600.0
			tr_final.register("PUT", "issuedinvoices/25792299/actions/issue", final_issued)

			si_rec = OutboxRecord(
				name="MM-OUT-FINAL-1",
				company="Test Co",
				reference_name="SINV-FINAL-1",
				invoice_type="R",
				is_advance=False,
				status="QUEUED",
				attempts=0,
				max_attempts=12,
			)
			execute_outbox_step(
				si_rec,
				repo=FrappeOutboundRepository(settings_doc),
				transport=tr_final,
			)
			post_final = tr_final.calls[0].json_body
			self.assertEqual(len(post_final["IssuedInvoiceRows"]), 2)
			ded_row = post_final["IssuedInvoiceRows"][1]
			self.assertEqual(ded_row["Quantity"], -1.0)
			self.assertEqual(ded_row["Price"], 500.0)
			self.assertEqual(ded_row["VatAccountingType"], "3.9")
			self.assertEqual(ded_row["AdvancePaymentIssuedInvoiceRow"], {"ID": 56623846})
			self.assertNotIn("Warehouse", ded_row)
			# Remaining balance to pay = 1200 - 600 = 600
			self.assertEqual(post_final["IssuedInvoicePaymentMethods"][0]["Amount"], 600.0)

			# 4) Manual refresh when PaidValue=600 (only the already-allocated advance) creates 0 duplicate PE!
			tr_ref = FakeTransport(allow_write=False)
			remote_final = json.loads(json.dumps(final_issued["Data"]))
			remote_final["PaymentStatus"] = "DelnoPlacanNezapadel"
			remote_final["RowVersion"] = "NEW_VER_ADV"
			tr_ref.register("GET", "issuedinvoices/25792299", remote_final)

			pe_deltas: list[tuple[str, float]] = []
			with patch(
				"rs_minimax_bridge_v2.services.sync_status.FrappeStatusSyncStore._create_payment_entry_delta",
				side_effect=lambda name, delta: pe_deltas.append((name, delta)),
			):
				ref_adv_only = refresh_invoice_status_from_minimax_impl("SINV-FINAL-1", transport=tr_ref)
			self.assertFalse(ref_adv_only["payment_entry_created"])
			self.assertEqual(pe_deltas, [])

			# When customer pays remaining 600 (PaidValue=1200), delta = 1200 - 600 = 600 only!
			remote_final_full = json.loads(json.dumps(remote_final))
			remote_final_full["PaidValue"] = 1200.0
			remote_final_full["PaymentStatus"] = "Placan"
			remote_final_full["RowVersion"] = "NEW_VER_FULL"
			tr_ref_full = FakeTransport(allow_write=False)
			tr_ref_full.register("GET", "issuedinvoices/25792299", remote_final_full)
			with patch(
				"rs_minimax_bridge_v2.services.sync_status.FrappeStatusSyncStore._create_payment_entry_delta",
				side_effect=lambda name, delta: pe_deltas.append((name, delta)),
			):
				ref_full = refresh_invoice_status_from_minimax_impl("SINV-FINAL-1", transport=tr_ref_full)
			self.assertTrue(ref_full["payment_entry_created"])
			self.assertEqual(pe_deltas, [("SINV-FINAL-1", 600.0)])

	def test_bulk_issue_minimax_drafts_enforces_write_guard_skips_and_quota(self):
		invoices = {
			"SINV-DRAFT-OK": {
				"name": "SINV-DRAFT-OK",
				"company": "Test Co",
				"customer": "CUST-1",
				"posting_date": "2026-12-08",
				"due_date": "2026-12-15",
				"currency": "RSD",
				"conversion_rate": 1.0,
				"docstatus": 1,
				"minimax_id": "25760895",
				"minimax_status": "O",
				"minimax_sync_state": "Draft in Minimax",
				"base_grand_total": 2160.0,
				"grand_total": 2160.0,
				"minimax_invoice_type": "R",
				"minimax_is_advance": 0,
				"items": [
					SimpleNamespace(
						item_code="ITEM-1",
						item_name="Service",
						description="Service",
						qty=1.0,
						rate=1800.0,
						price_list_rate=1800.0,
						discount_percentage=0.0,
						uom="kom",
						warehouse=None,
						item_tax_template=None,
					)
				],
				"taxes": [SimpleNamespace(rate=20.0, item_wise_tax_detail=None)],
			},
			"SINV-ISSUED": {
				"name": "SINV-ISSUED",
				"company": "Test Co",
				"docstatus": 1,
				"minimax_id": "25760896",
				"minimax_status": "I",
				"minimax_sync_state": "Synced",
			},
			"SINV-LOCAL-DRAFT": {
				"name": "SINV-LOCAL-DRAFT",
				"company": "Test Co",
				"docstatus": 0,
				"minimax_id": "25760897",
				"minimax_status": "O",
				"minimax_sync_state": "Draft in Minimax",
			},
			"SINV-MISMATCH": {
				"name": "SINV-MISMATCH",
				"company": "Test Co",
				"docstatus": 1,
				"minimax_id": "25760898",
				"minimax_status": "O",
				"minimax_sync_state": "Amount Mismatch",
			},
			"SINV-RO-CO": {
				"name": "SINV-RO-CO",
				"company": "ReadOnly Co",
				"docstatus": 1,
				"minimax_id": "25760899",
				"minimax_status": "O",
				"minimax_sync_state": "Draft in Minimax",
			},
			"SINV-QUOTA-HIT": {
				"name": "SINV-QUOTA-HIT",
				"company": "Test Co",
				"docstatus": 1,
				"minimax_id": "25760900",
				"minimax_status": "O",
				"minimax_sync_state": "Draft in Minimax",
				"base_grand_total": 2160.0,
				"grand_total": 2160.0,
				"minimax_invoice_type": "R",
				"minimax_is_advance": 0,
			},
			"SINV-AFTER-QUOTA": {
				"name": "SINV-AFTER-QUOTA",
				"company": "Test Co",
				"docstatus": 1,
				"minimax_id": "25760901",
				"minimax_status": "O",
				"minimax_sync_state": "Draft in Minimax",
				"base_grand_total": 2160.0,
				"grand_total": 2160.0,
				"minimax_invoice_type": "R",
				"minimax_is_advance": 0,
			},
		}
		catalog_json = json.dumps(
			{
				"vat_rates": [{"vat_rate_id": 4, "code": "S", "percent": 20.0}],
				"currencies": [{"currency_id": 2, "code": "RSD", "name": "Srpski dinar"}],
			}
		)
		settings_by_company = {
			"Test Co": SimpleNamespace(
				company="Test Co",
				enabled=1,
				allow_write=1,
				organisation_id="1",
				daily_quota=1000,
				monthly_quota=20000,
				background_quota_ratio=0.7,
				outbound_mode="draft_only",
				auto_issue_proforma=1,
				currency_id=2,
				issued_invoice_template_id=101,
				default_payment_method_id=401,
				auto_create_customers=0,
				auto_create_items=0,
				payment_source="none",
				reference_catalog_json=catalog_json,
			),
			"ReadOnly Co": SimpleNamespace(
				company="ReadOnly Co",
				enabled=1,
				allow_write=0,
				organisation_id="2",
				daily_quota=1000,
				monthly_quota=20000,
				background_quota_ratio=0.7,
				outbound_mode="draft_only",
			),
		}
		outbox_rows: dict[str, dict] = {}
		inserted_outbox: list[dict] = []

		def _db_get_value(doctype, filters_or_name, fieldname=None, as_dict=False):
			if doctype == "Sales Invoice" and isinstance(filters_or_name, str):
				row = invoices.get(filters_or_name)
				if not row:
					return None
				if isinstance(fieldname, list):
					return {k: row.get(k) for k in fieldname} if as_dict else [row.get(k) for k in fieldname]
				return row.get(fieldname)
			if doctype == "Company":
				return "RSD"
			if doctype == "Minimax Mapping" and isinstance(filters_or_name, dict):
				dt = filters_or_name.get("erp_doctype")
				if dt == "Customer":
					return 501
				if dt == "Item":
					return 601
				return None
			if doctype == "Item":
				return {"is_stock_item": 0, "minimax_item_type": "S"}
			if doctype == "Minimax Outbox" and isinstance(filters_or_name, dict):
				ref_name = filters_or_name.get("reference_name")
				ref_dt = filters_or_name.get("reference_doctype")
				for row in outbox_rows.values():
					if row["reference_doctype"] == ref_dt and row["reference_name"] == ref_name:
						return dict(row) if as_dict else row["name"]
				return None
			return None

		def _db_set_value(doctype, name, values, update_modified=True):
			if doctype == "Sales Invoice" and name in invoices:
				invoices[name].update(values)
			elif doctype == "Minimax Outbox" and name in outbox_rows:
				outbox_rows[name].update(values)

		def _get_doc(doctype_or_dict, name=None):
			if isinstance(doctype_or_dict, dict):
				doc_copy = {
					"minimax_display_number": None,
					"minimax_row_version": None,
					"request_payload": None,
					"response_payload": None,
					"last_error": None,
					**doctype_or_dict,
				}
				outbox_name = f"MM-OUT-BULK-{len(inserted_outbox) + 1}"
				doc_copy["name"] = outbox_name
				inserted_outbox.append(doc_copy)
				outbox_rows[outbox_name] = doc_copy
				return SimpleNamespace(name=outbox_name, insert=lambda ignore_permissions=True: None)
			if doctype_or_dict == "Minimax Settings":
				return settings_by_company[name]
			if doctype_or_dict == "Sales Invoice":
				return SimpleNamespace(**invoices[name])
			if doctype_or_dict == "Customer":
				return SimpleNamespace(
					name="CUST-1",
					customer_name="Test Klient",
					customer_primary_address=None,
					tax_id="100000001",
					minimax_registration_number=None,
					minimax_budget_user_number=None,
					minimax_subject_to_vat="D",
					minimax_einvoice_issuing="SeNePripravlja",
				)
			if doctype_or_dict == "Minimax Outbox":
				return SimpleNamespace(**outbox_rows[name])
			raise KeyError(doctype_or_dict)

		fake_frappe = ModuleType("frappe")
		fake_frappe.db = SimpleNamespace(
			exists=lambda dt, n: dt == "Minimax Settings" and n in settings_by_company,
			get_value=_db_get_value,
			set_value=_db_set_value,
			commit=lambda: None,
		)
		fake_frappe._ = lambda msg: msg
		fake_frappe.has_permission = lambda dt, ptype, throw=True: True
		fake_frappe.get_doc = _get_doc
		fake_frappe.get_all = lambda *args, **kwargs: []
		fake_frappe.throw = lambda msg: (_ for _ in ()).throw(RuntimeError(msg))
		fake_frappe.clear_last_message = lambda: None

		fake_frappe_utils = ModuleType("frappe.utils")
		fake_frappe_utils.now_datetime = lambda: datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)

		draft_body = _load_body("t3_draft.json")
		issued_body = _load_body("t4_issue.json")

		class _BulkTransport(FakeTransport):
			def request(self, method, endpoint, **kwargs):
				if endpoint == "issuedinvoices/25760900":
					raise QuotaExceededError("Daily total Minimax quota reached")
				return super().request(method, endpoint, **kwargs)

		tr = _BulkTransport(allow_write=True)
		tr.register("GET", "issuedinvoices/25760895", draft_body)
		tr.register("GET", "issuedinvoices/25760895", draft_body)
		tr.register("PUT", "issuedinvoices/25760895/actions/issue", issued_body)

		with patch.dict(sys.modules, {"frappe": fake_frappe, "frappe.utils": fake_frappe_utils}):
			# Exceeding MAX_BULK_ISSUE_BATCH is rejected with 0 API calls
			too_many = [f"SINV-{i}" for i in range(MAX_BULK_ISSUE_BATCH + 1)]
			with self.assertRaisesRegex(RuntimeError, "limited to"):
				bulk_issue_minimax_drafts(too_many, transport=tr)
			self.assertEqual(tr.call_count, 0)

			# Mixed batch: 1 issued, 3 skipped locally (0 calls), 1 allow_write=0 (0 calls),
			# 1 quota hit + 1 halted remainder
			res = bulk_issue_minimax_drafts(
				json.dumps(
					[
						"SINV-DRAFT-OK",
						"SINV-ISSUED",
						"SINV-LOCAL-DRAFT",
						"SINV-MISMATCH",
						"SINV-RO-CO",
						"SINV-QUOTA-HIT",
						"SINV-AFTER-QUOTA",
					]
				),
				transport=tr,
			)

		# Only SINV-DRAFT-OK performed API calls (2 GETs + 1 PUT = 3 calls); SINV-QUOTA-HIT raised before FakeTransport logged
		self.assertEqual(tr.call_count, 3)
		self.assertEqual(tr.calls[2].method, "PUT")
		self.assertEqual(tr.calls[2].path, "issuedinvoices/25760895/actions/issue")
		self.assertEqual([r["name"] for r in res["issued"]], ["SINV-DRAFT-OK"])
		self.assertEqual(
			[r["name"] for r in res["skipped"]],
			["SINV-ISSUED", "SINV-LOCAL-DRAFT", "SINV-MISMATCH", "SINV-AFTER-QUOTA"],
		)
		self.assertEqual([r["name"] for r in res["failed"]], ["SINV-RO-CO", "SINV-QUOTA-HIT"])
		self.assertIn("allow_write=0", res["failed"][0]["error"])
		self.assertEqual(res["skipped"][-1]["reason"], "Stopped: Minimax API quota reached")

	def test_refresh_received_invoice_from_minimax_and_dashboard_quota_metric(self):
		rcv_payload = json.loads(json.dumps(_load_body("t8_list.json")["Rows"][0]))
		rcv_payload["ReceivedInvoiceId"] = 880001
		rcv_payload["Year"] = 2026
		rcv_payload["InvoiceNumber"] = 41
		rcv_payload["InvoiceAmount"] = 1200.0
		rcv_payload["InvoiceValue"] = 1200.0
		rcv_payload["PaidValue"] = 1200.0
		rcv_payload["PaymentStatus"] = "Placan"
		rcv_payload["RowVersion"] = "RV-PR-1"

		journal_payload = {
			"Rows": [
				{
					"JournalEntryId": 1,
					"Journal": {"ID": 10, "Name": "PR"},
					"JournalType": {"ID": 1, "Name": "PR"},
					"Account": {"ID": 100, "Name": "5310 - Električna energija"},
					"Customer": {"ID": rcv_payload["Customer"]["ID"], "Name": "Supplier"},
					"Currency": {"ID": 2, "Name": "RSD"},
					"Description": "2026-41; TEST-ULAZ-001",
					"Debit": 1000.0,
					"Credit": 0.0,
					"DebitInDomesticCurrency": 1000.0,
					"CreditInDomesticCurrency": 0.0,
				},
				{
					"JournalEntryId": 2,
					"Journal": {"ID": 10, "Name": "PR"},
					"JournalType": {"ID": 1, "Name": "PR"},
					"Account": {"ID": 101, "Name": "2700 - Prethodni PDV 20%"},
					"Customer": {"ID": rcv_payload["Customer"]["ID"], "Name": "Supplier"},
					"Currency": {"ID": 2, "Name": "RSD"},
					"Description": "2026-41; TEST-ULAZ-001",
					"Debit": 200.0,
					"Credit": 0.0,
					"DebitInDomesticCurrency": 200.0,
					"CreditInDomesticCurrency": 0.0,
				},
			],
			"TotalRows": 2,
			"CurrentPageNumber": 1,
			"PageSize": 1000,
		}

		class _PiDoc:
			def __init__(self, *, docstatus: int, enrichment_source: str, paid_value: float):
				self.name = "PINV-001"
				self.company = "Test Co"
				self.supplier = "SUP-1"
				self.docstatus = docstatus
				self.minimax_received_invoice_id = "880001"
				self.minimax_row_version = "RV-OLD"
				self.minimax_paid_value = paid_value
				self.minimax_enrichment_source = enrichment_source
				self.minimax_inbound_branch = "domestic_journal"
				self.remarks = "Initial"
				self.items = []
				self.taxes = []
				self.saved = 0

			def set(self, field, val):
				setattr(self, field, val)

			def save(self, ignore_permissions=True):
				self.saved += 1

		pi_draft = _PiDoc(docstatus=0, enrichment_source="summary", paid_value=0.0)
		pi_submitted = _PiDoc(docstatus=1, enrichment_source="pr_journal", paid_value=0.0)
		active_pi = {"doc": pi_draft}
		set_calls: list[tuple[str, str, dict]] = []
		count_queries: list[tuple[str, dict]] = []

		settings_doc = SimpleNamespace(
			company="Test Co",
			enabled=1,
			allow_write=0,
			organisation_id="1",
			daily_quota=1000,
			monthly_quota=20000,
			background_quota_ratio=0.7,
			received_invoice_item="RCV-SUM",
			enrich_received_from_xml=1,
			input_vat_20_account="2700 - Prethodni PDV 20% - TC",
			input_vat_10_account=None,
			payment_source="none",
			sync_purchase_payments=0,
		)

		def _db_get_value(doctype, filters_or_name, fieldname=None, as_dict=False):
			if doctype == "Company":
				return "RSD"
			if doctype == "Account" and isinstance(filters_or_name, dict):
				acc_no = filters_or_name.get("account_number")
				if acc_no == "5310":
					return "5310 - Električna energija - TC"
				if acc_no == "2700":
					return "2700 - Prethodni PDV 20% - TC"
			return None

		def _db_count(doctype, filters=None):
			count_queries.append((doctype, dict(filters or {})))
			return 17 if (filters or {}).get("company") else 42

		def _db_set_value(doctype, name, values, update_modified=True):
			set_calls.append((doctype, name, dict(values)))

		fake_frappe = ModuleType("frappe")
		fake_frappe.db = SimpleNamespace(
			exists=lambda dt, n: dt == "Minimax Settings" and n == "Test Co",
			get_value=_db_get_value,
			set_value=_db_set_value,
			count=_db_count,
			commit=lambda: None,
		)
		fake_frappe._ = lambda msg: msg
		fake_frappe.get_doc = lambda dt, n=None: settings_doc if dt == "Minimax Settings" else active_pi["doc"]
		fake_frappe.get_all = lambda *args, **kwargs: []
		fake_frappe.throw = lambda msg: (_ for _ in ()).throw(RuntimeError(msg))

		fixed_now = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)
		fake_frappe_utils = ModuleType("frappe.utils")
		fake_frappe_utils.now_datetime = lambda: fixed_now

		tr_re_enrich = FakeTransport(allow_write=False)
		tr_re_enrich.register("GET", "receivedinvoices/880001", rcv_payload)
		tr_re_enrich.register("GET", "journals/journal-entries", journal_payload)

		tr_status_only = FakeTransport(allow_write=False)
		tr_status_only.register("GET", "receivedinvoices/880001", rcv_payload)

		with patch.dict(sys.modules, {"frappe": fake_frappe, "frappe.utils": fake_frappe_utils}):
			# (a) Summary Draft re-enriches from PR journal (2 GET calls)
			res_draft = refresh_received_invoice_from_minimax("PINV-001", transport=tr_re_enrich)
			self.assertEqual(tr_re_enrich.call_count, 2)
			self.assertTrue(res_draft["re_enriched"])
			self.assertEqual(res_draft["minimax_enrichment_source"], "pr_journal")
			self.assertEqual(pi_draft.saved, 1)
			self.assertEqual(pi_draft.items[0]["expense_account"], "5310 - Električna energija - TC")

			# (b) Submitted PI updates status/paid_value in 1 GET call
			active_pi["doc"] = pi_submitted
			res_sub = refresh_received_invoice_from_minimax("PINV-001", transport=tr_status_only)
			self.assertEqual(tr_status_only.call_count, 1)
			self.assertFalse(res_sub["re_enriched"])
			self.assertEqual(res_sub["minimax_paid_value"], 1200.0)
			self.assertEqual(set_calls[-1][2]["minimax_payment_status"], "Placan")

			# (c) 24h Quota Number Card metric with and without company filter
			metric_all = get_24h_api_quota_usage()
			self.assertEqual(metric_all["value"], 42)
			self.assertEqual(metric_all["fieldtype"], "Int")
			self.assertEqual(metric_all["route"], ["List", "Minimax API Log"])
			self.assertEqual(metric_all["route_options"], {})
			self.assertEqual(count_queries[-1][1]["timestamp"], (">=", fixed_now - timedelta(hours=24)))

			metric_co = get_24h_api_quota_usage(company="Test Co")
			self.assertEqual(metric_co["value"], 17)
			self.assertEqual(metric_co["route_options"], {"company": "Test Co"})
			self.assertEqual(count_queries[-1][1]["company"], "Test Co")

	def test_resolve_advance_item_id_autocreates_or_requires_config(self):
		created_items: list[dict] = []
		existing_items: dict[str, dict] = {}
		saved_mappings: list[dict] = []

		class _FakeStore:
			def get_minimax_id(self, erp_doctype, erp_name, minimax_entity):
				return None

			def save_mapping(self, **kwargs):
				saved_mappings.append(kwargs)

		class _FakeResolver:
			def __init__(self):
				self.calls: list[tuple[str, object]] = []

			def resolve_item_id(self, code, build_input):
				self.calls.append((code, build_input))
				saved_mappings.append({"code": code, "item_type": build_input.item_type})
				return 9001

		def _exists(dt, name=None):
			if dt == "Item":
				return name in existing_items
			if dt in ("Item Group", "UOM"):
				return True
			return False

		def _get_value(dt, filters, fieldname=None):
			if dt == "Item" and isinstance(filters, dict):
				return None
			if dt == "Item" and isinstance(filters, str):
				row = existing_items.get(filters)
				return row.get(fieldname) if row else None
			return None

		def _get_doc(payload):
			def _insert(ignore_permissions=True):
				created_items.append(dict(payload))
				existing_items[payload["item_code"]] = dict(payload)

			return SimpleNamespace(insert=_insert)

		fake_frappe = ModuleType("frappe")
		fake_frappe.db = SimpleNamespace(exists=_exists, get_value=_get_value)
		fake_frappe.get_doc = _get_doc

		tr = FakeTransport(allow_write=False)
		with patch.dict(sys.modules, {"frappe": fake_frappe}):
			# auto_create_items=0 -> raises ValueError with 0 API calls
			repo_strict = FrappeOutboundRepository(
				SimpleNamespace(advance_item_code=None, auto_create_items=0)
			)
			resolver_strict = _FakeResolver()
			with self.assertRaisesRegex(ValueError, "Advance Invoice Item"):
				repo_strict._resolve_advance_item_id(resolver=resolver_strict, vat_rate_id=4)
			self.assertEqual(tr.call_count, 0)
			self.assertEqual(created_items, [])

			# auto_create_items=1 -> creates non-stock Item 'AVANS' (ItemType='A') and resolves it
			repo_auto = FrappeOutboundRepository(
				SimpleNamespace(advance_item_code=None, auto_create_items=1)
			)
			resolver_auto = _FakeResolver()
			item_id = repo_auto._resolve_advance_item_id(resolver=resolver_auto, vat_rate_id=4)
			self.assertEqual(item_id, 9001)
			self.assertEqual(len(created_items), 1)
			self.assertEqual(created_items[0]["item_code"], "AVANS")
			self.assertEqual(created_items[0]["is_stock_item"], 0)
			self.assertEqual(created_items[0]["minimax_item_type"], "A")
			self.assertEqual(resolver_auto.calls[0][0], "AVANS")
			self.assertEqual(resolver_auto.calls[0][1].item_type, "A")
