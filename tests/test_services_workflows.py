"""Offline end-to-end service workflow tests (outbound crash recovery, masterdata batching,
status sync, and inbound Purchase Invoice Draft creation) with 0 live API calls.
"""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from pathlib import Path

from rs_minimax_bridge_v2.domain.inbound_mapper import PurchaseInvoiceDraftSpec
from rs_minimax_bridge_v2.domain.invoice_mapper import (
	CustomerBuildInput,
	InvoiceBuildInput,
	InvoiceLineInput,
	ItemBuildInput,
	OrgDefaults,
)
from rs_minimax_bridge_v2.domain.status_sync import SyncDecision
from rs_minimax_bridge_v2.minimax.schemas import IssuedInvoice, ReceivedInvoice
from rs_minimax_bridge_v2.minimax.transport import FakeTransport
from rs_minimax_bridge_v2.services.inbound import (
	LocalPurchaseInvoiceState,
	run_received_invoices_sync,
)
from rs_minimax_bridge_v2.services.masterdata import MasterdataResolver
from rs_minimax_bridge_v2.services.outbound import (
	OutboxRecord,
	execute_outbox_step,
	extract_invoice_header_pdv_fields,
	preflight_validate_sales_invoice,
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
