"""Offline end-to-end service workflow tests (outbound crash recovery, masterdata batching,
status sync, and inbound Purchase Invoice Draft creation) with 0 live API calls.
"""

from __future__ import annotations

import json
import unittest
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
from rs_minimax_bridge_v2.services.outbound import OutboxRecord, execute_outbox_step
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
	def __init__(self, grand_total: float = 2160.0):
		self.grand_total = grand_total
		self.checkpoints: list[int] = []
		self.issued_results: list[tuple[IssuedInvoice, bool]] = []
		self.failures: list[tuple[bool, str]] = []

	def build_invoice_input(self, record: OutboxRecord, transport):
		defaults = OrgDefaults(currency_id=2, issued_invoice_report_template_id=101, default_payment_method_id=401)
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

	def mark_issued(self, record, *, issued: IssuedInvoice, reconciled: bool) -> None:
		self.issued_results.append((issued, reconciled))

	def mark_failed(self, record, *, retryable: bool, error_message: str, next_retry_at) -> None:
		self.failures.append((retryable, error_message))


class _FakeStatusStore:
	def __init__(self, initial: dict[int, LocalInvoiceState]):
		self.local = initial
		self.updates: list[tuple[int, SyncDecision]] = []

	def get_local_invoices_by_minimax_ids(self, minimax_ids: list[int]) -> dict[int, LocalInvoiceState]:
		return {mid: self.local[mid] for mid in minimax_ids if mid in self.local}

	def apply_sync_update(self, local: LocalInvoiceState, remote: IssuedInvoice, decision: SyncDecision) -> None:
		self.updates.append((local.minimax_id, decision))
		local.row_version = remote.row_version
		local.paid_value = decision.paid_value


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
		self.assertEqual(stats, {"checked": 2, "updated": 1, "payment_entries": 1})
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
