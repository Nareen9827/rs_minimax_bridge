"""Offline outage & crash-recovery resilience tests for Minimax RS Bridge."""

from __future__ import annotations

import http.client
import io
import json
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path

from rs_minimax_bridge_v2.domain.invoice_mapper import (
	InvoiceBuildInput,
	InvoiceLineInput,
	OrgDefaults,
)
from rs_minimax_bridge_v2.minimax.api import (
	create_issued_invoice,
	get_issued_invoice,
	issue_invoice,
	list_issued_invoices,
)
from rs_minimax_bridge_v2.minimax.schemas import IssuedInvoice, ReceivedInvoice
from rs_minimax_bridge_v2.minimax.transport import (
	CachedToken,
	FakeTransport,
	InMemoryQuotaTracker,
	InMemoryRateLimiter,
	InMemoryTokenCache,
	MinimaxApiError,
	MinimaxConfig,
	MinimaxError,
	MinimaxHttpTransport,
	MinimaxNetworkError,
	QuotaExceededError,
	TransportLogEvent,
	is_transient_outage_error,
)
from rs_minimax_bridge_v2.services.inbound import (
	LocalPurchaseInvoiceState,
	run_received_invoices_sync,
)
from rs_minimax_bridge_v2.services.outbound import (
	OutboxRecord,
	execute_outbox_step,
	process_pending_outbox_batch,
)
from rs_minimax_bridge_v2.services.sync_status import (
	LocalInvoiceState,
	run_issued_invoice_status_sync,
)

TEST_ORG_DIR = Path(__file__).resolve().parent / "fixtures" / "test_org"


def _load_body(name: str):
	return json.loads((TEST_ORG_DIR / name).read_text(encoding="utf-8"))["body"]


class _MockHttpResp:
	def __init__(self, status: int, body_bytes: bytes, headers: dict[str, str] | None = None):
		self.status = status
		self._body = body_bytes
		self.headers = headers or {}

	def read(self) -> bytes:
		return self._body

	def __enter__(self):
		return self

	def __exit__(self, *args):
		return False


class _ReadFailingHttpResp:
	def __init__(self, exc: Exception):
		self.status = 200
		self.headers = {}
		self._exc = exc

	def read(self) -> bytes:
		raise self._exc

	def __enter__(self):
		return self

	def __exit__(self, *args):
		return False


class _RecordingOutboundRepo:
	def __init__(self, grand_total: float = 2160.0):
		self.grand_total = grand_total
		self.checkpoints: list[int] = []
		self.issued_results: list[tuple[IssuedInvoice, bool]] = []
		self.failures: list[tuple[bool, str, datetime | None]] = []

	def build_invoice_input(self, record: OutboxRecord, transport):
		defaults = OrgDefaults(
			currency_id=2,
			issued_invoice_report_template_id=101,
			default_payment_method_id=401,
		)
		inv = InvoiceBuildInput(
			customer_id=501,
			date_issued="2026-12-09",
			date_transaction="2026-12-09",
			date_due="2026-12-19",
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

	def checkpoint_draft_created(
		self,
		record: OutboxRecord,
		*,
		minimax_invoice_id: int,
		request_payload_json: str,
	) -> None:
		self.checkpoints.append(minimax_invoice_id)

	def mark_draft_awaiting_issue(
		self,
		record: OutboxRecord,
		*,
		draft: IssuedInvoice,
		reconciled: bool,
	) -> None:
		self.checkpoints.append(draft.issued_invoice_id)

	def mark_issued(self, record: OutboxRecord, *, issued: IssuedInvoice, reconciled: bool) -> None:
		self.issued_results.append((issued, reconciled))

	def mark_failed(
		self,
		record: OutboxRecord,
		*,
		retryable: bool,
		error_message: str,
		next_retry_at: datetime | None,
	) -> None:
		self.failures.append((retryable, error_message, next_retry_at))


class _FakeStatusStore:
	def __init__(self, initial: dict[int, LocalInvoiceState]):
		self.local = initial
		self.updates: list[int] = []

	def get_local_invoices_by_minimax_ids(self, minimax_ids: list[int]) -> dict[int, LocalInvoiceState]:
		return {mid: self.local[mid] for mid in minimax_ids if mid in self.local}

	def apply_sync_update(self, local: LocalInvoiceState, remote: IssuedInvoice, decision) -> None:
		self.updates.append(local.minimax_id)
		local.row_version = remote.row_version
		local.paid_value = decision.paid_value


class _FakeInboundStore:
	def __init__(self):
		self.existing: dict[int, LocalPurchaseInvoiceState] = {}
		self.created_count = 0

	def get_existing_by_received_ids(self, received_ids: list[int]) -> dict[int, LocalPurchaseInvoiceState]:
		return {rid: self.existing[rid] for rid in received_ids if rid in self.existing}

	def create_draft_purchase_invoice(self, spec) -> str:
		self.created_count += 1
		name = f"PI-DRAFT-{self.created_count}"
		self.existing[spec.minimax_received_invoice_id] = LocalPurchaseInvoiceState(
			erp_name=name,
			minimax_received_invoice_id=spec.minimax_received_invoice_id,
			row_version=spec.row_version,
		)
		return name

	def update_existing_status(self, existing: LocalPurchaseInvoiceState, remote: ReceivedInvoice) -> None:
		existing.row_version = remote.row_version


def _make_http_transport(
	opener,
	*,
	allow_write: bool = True,
	quota_tracker: InMemoryQuotaTracker | None = None,
	token_cache: InMemoryTokenCache | None = None,
	events: list[TransportLogEvent] | None = None,
	sleeps: list[float] | None = None,
) -> MinimaxHttpTransport:
	cfg = MinimaxConfig(
		org_id="100",
		client_id="cid",
		client_secret="secret-should-not-leak",
		username="user",
		password="pw-should-not-leak",
		allow_write=allow_write,
		min_interval_sec=0.0,
	)
	cache = token_cache or InMemoryTokenCache()
	if token_cache is None:
		cache.set(CachedToken(access_token="valid-token", expires_at=time.time() + 3600))
	return MinimaxHttpTransport(
		cfg,
		rate_limiter=InMemoryRateLimiter(0.0),
		quota_tracker=quota_tracker or InMemoryQuotaTracker(),
		token_cache=cache,
		observer=(events.append if events is not None else None),
		opener=opener,
		sleep_fn=(sleeps.append if sleeps is not None else (lambda _sec: None)),
	)


class TestOutageResilience(unittest.TestCase):
	def test_network_errors_timeout_reset_incomplete_read_logged_and_wrapped(self):
		failures = [
			("urlopen_refused", lambda _req, timeout=60: (_ for _ in ()).throw(urllib.error.URLError(ConnectionRefusedError("Connection refused")))),
			("urlopen_timeout", lambda _req, timeout=60: (_ for _ in ()).throw(TimeoutError("timed out"))),
			("read_timeout", lambda _req, timeout=60: _ReadFailingHttpResp(TimeoutError("read timed out"))),
			("remote_disconnected", lambda _req, timeout=60: (_ for _ in ()).throw(http.client.RemoteDisconnected("Remote end closed connection without response"))),
			("incomplete_read", lambda _req, timeout=60: _ReadFailingHttpResp(http.client.IncompleteRead(b"partial"))),
		]
		for label, opener in failures:
			events: list[TransportLogEvent] = []
			tr = _make_http_transport(opener, allow_write=True, events=events)
			# Background GET executes once and immediately wraps network error into MinimaxNetworkError
			with self.assertRaises(MinimaxNetworkError, msg=label) as ctx:
				list_issued_invoices(tr, is_background=True)
			self.assertIsInstance(ctx.exception, MinimaxError)
			self.assertTrue(is_transient_outage_error(ctx.exception))
			self.assertEqual(len(events), 1, label)
			self.assertIsNone(events[0].status_code, label)
			self.assertTrue(events[0].error_message, label)

	def test_html_502_503_504_maintenance_pages_handled_cleanly(self):
		for code, title in (
			(502, "502 Bad Gateway"),
			(503, "503 Service Unavailable - Maintenance"),
			(504, "504 Gateway Time-out"),
		):
			html = f"<html><head><title>{title}</title></head><body><h1>{title}</h1></body></html>".encode()
			events: list[TransportLogEvent] = []

			def opener(req, timeout=60, _code=code, _html=html):
				raise urllib.error.HTTPError(req.full_url, _code, title, Message(), io.BytesIO(_html))

			tr = _make_http_transport(opener, allow_write=True, events=events)
			with self.assertRaises(MinimaxApiError) as ctx:
				create_issued_invoice(tr, {"InvoiceType": "R"})
			self.assertEqual(ctx.exception.status, code)
			self.assertTrue(is_transient_outage_error(ctx.exception))
			self.assertNotIn("<html>", str(ctx.exception))
			self.assertIn(str(code), str(ctx.exception))
			self.assertEqual(len(events), 1)
			self.assertEqual(events[0].status_code, code)
			self.assertNotIn("<html>", events[0].error_message or "")

		# Real Minimax 503 HTML includes a <style> block before the <h1> maintenance text
		real_html = (
			b"<html><head><title>Minimax</title>"
			b"<style>body {background-color: #f0f0f0; color: #2E2F30;}</style>"
			b"<script>var x = 1;</script></head>"
			b"<body><h1>Program trenutno nije dostupan zbog azuriranja sistema.</h1></body></html>"
		)
		api_events: list[TransportLogEvent] = []
		api_tr = _make_http_transport(
			lambda req, timeout=60: (_ for _ in ()).throw(
				urllib.error.HTTPError(req.full_url, 503, "Unavailable", Message(), io.BytesIO(real_html))
			),
			events=api_events,
		)
		with self.assertRaises(MinimaxApiError) as ctx_api:
			create_issued_invoice(api_tr, {"InvoiceType": "R"})
		self.assertNotIn("background-color", str(ctx_api.exception))
		self.assertIn("Program trenutno nije dostupan", str(ctx_api.exception))
		self.assertNotIn("background-color", api_events[0].error_message or "")
		self.assertIn("Program trenutno nije dostupan", api_events[0].error_message or "")

		oauth_events: list[TransportLogEvent] = []
		oauth_tr = _make_http_transport(
			lambda req, timeout=60: (_ for _ in ()).throw(
				urllib.error.HTTPError(req.full_url, 503, "Unavailable", Message(), io.BytesIO(real_html))
			),
			token_cache=InMemoryTokenCache(),
			events=oauth_events,
		)
		with self.assertRaises(MinimaxApiError) as ctx_oauth:
			list_issued_invoices(oauth_tr, is_background=True)
		self.assertNotIn("background-color", str(ctx_oauth.exception))
		self.assertIn("Program trenutno nije dostupan", str(ctx_oauth.exception))
		self.assertNotIn("background-color", oauth_events[0].error_message or "")
		self.assertIn("Program trenutno nije dostupan", oauth_events[0].error_message or "")

	def test_foreground_get_retries_and_recovers_while_background_get_and_writes_do_not_burn_quota(self):
		# 1) Foreground GET: 503 -> RemoteDisconnected -> 200 OK (3 attempts, 2 sleeps)
		fg_attempts = 0
		fg_sleeps: list[float] = []
		draft_bytes = json.dumps(_load_body("t3_draft.json")).encode("utf-8")

		def fg_opener(req, timeout=60):
			nonlocal fg_attempts
			fg_attempts += 1
			if fg_attempts == 1:
				raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", Message(), io.BytesIO(b"busy"))
			if fg_attempts == 2:
				raise http.client.RemoteDisconnected("drop")
			return _MockHttpResp(200, draft_bytes)

		fg_tr = _make_http_transport(fg_opener, sleeps=fg_sleeps)
		draft = get_issued_invoice(fg_tr, 25760895, is_background=False)
		self.assertEqual(draft.issued_invoice_id, 25760895)
		self.assertEqual(fg_attempts, 3)
		self.assertEqual(fg_sleeps, [1, 2])

		# 2) Background GET: 503 fails in 1 call (0 retries, 0 sleeps) to save quota
		bg_attempts = 0
		bg_sleeps: list[float] = []

		def bg_opener(req, timeout=60):
			nonlocal bg_attempts
			bg_attempts += 1
			raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", Message(), io.BytesIO(b"down"))

		bg_tr = _make_http_transport(bg_opener, sleeps=bg_sleeps)
		with self.assertRaises(MinimaxApiError):
			list_issued_invoices(bg_tr, is_background=True)
		self.assertEqual(bg_attempts, 1)
		self.assertEqual(bg_sleeps, [])

		# 3) POST and PUT NEVER auto-retry on 503 or TimeoutError
		post_attempts = 0

		def post_opener(req, timeout=60):
			nonlocal post_attempts
			post_attempts += 1
			raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", Message(), io.BytesIO(b"down"))

		post_tr = _make_http_transport(post_opener)
		with self.assertRaises(MinimaxApiError):
			create_issued_invoice(post_tr, {"InvoiceType": "R"})
		self.assertEqual(post_attempts, 1)

		put_attempts = 0

		def put_opener(req, timeout=60):
			nonlocal put_attempts
			put_attempts += 1
			raise TimeoutError("timed out")

		put_tr = _make_http_transport(put_opener)
		with self.assertRaises(MinimaxNetworkError):
			issue_invoice(put_tr, 25760895, "AAA=")
		self.assertEqual(put_attempts, 1)

	def test_oauth_token_server_down_respects_background_quota_and_masks_secrets(self):
		# Case A: OAuth returns 503 HTML -> MinimaxApiError(503), logged with is_token_request=True, no secrets leaked
		events: list[TransportLogEvent] = []
		empty_cache = InMemoryTokenCache()

		def oauth_down_opener(req, timeout=60):
			raise urllib.error.HTTPError(
				req.full_url,
				503,
				"Unavailable",
				Message(),
				io.BytesIO(b"<html><body>Auth server maintenance</body></html>"),
			)

		tr = _make_http_transport(oauth_down_opener, token_cache=empty_cache, events=events)
		with self.assertRaises(MinimaxApiError) as ctx:
			list_issued_invoices(tr, is_background=True)
		self.assertEqual(ctx.exception.status, 503)
		self.assertEqual(len(events), 1)
		self.assertTrue(events[0].is_token_request)
		self.assertNotIn("secret-should-not-leak", str(ctx.exception))
		self.assertNotIn("pw-should-not-leak", events[0].error_message or "")

		# Case B: Background quota already at 70% cap -> raises QuotaExceededError with 0 HTTP calls
		qt = InMemoryQuotaTracker(daily_quota=10, monthly_quota=100, background_ratio=0.7)
		for _ in range(7):
			qt.check_and_record(is_background=True)
		called = 0

		def should_not_be_called(req, timeout=60):
			nonlocal called
			called += 1
			return _MockHttpResp(200, b"{}")

		capped_tr = _make_http_transport(
			should_not_be_called,
			quota_tracker=qt,
			token_cache=InMemoryTokenCache(),
		)
		with self.assertRaises(QuotaExceededError):
			list_issued_invoices(capped_tr, is_background=True)
		self.assertEqual(called, 0)

		# Case C: Mid-request 401 while OAuth server is simultaneously down (503) -> cache cleared, 503 raised
		stale_cache = InMemoryTokenCache()
		stale_cache.set(CachedToken(access_token="stale", expires_at=time.time() + 3600))
		seq = 0

		def mid_outage_opener(req, timeout=60):
			nonlocal seq
			seq += 1
			if seq == 1:
				raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", Message(), io.BytesIO(b""))
			raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", Message(), io.BytesIO(b"down"))

		mid_tr = _make_http_transport(mid_outage_opener, token_cache=stale_cache)
		with self.assertRaises(MinimaxApiError) as ctx_mid:
			create_issued_invoice(mid_tr, {"InvoiceType": "R"})
		self.assertEqual(ctx_mid.exception.status, 503)
		self.assertIsNone(stale_cache.get())

	def test_outbox_survives_outage_at_every_phase_and_recovers_without_duplicates(self):
		# Phase 0 outage (before POST)
		tr0 = FakeTransport(allow_write=True)
		tr0.register("POST", "issuedinvoices", "<html>503</html>", status=503)
		repo0 = _RecordingOutboundRepo()
		rec0 = OutboxRecord(
			name="OUT-P0",
			company="Co",
			reference_name="SINV-P0",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=12,
		)
		res0 = execute_outbox_step(rec0, repo=repo0, transport=tr0)
		self.assertEqual(res0.status, "FAILED_RETRYABLE")
		self.assertEqual(res0.last_error_kind, "outage")
		self.assertIsNone(res0.minimax_invoice_id)

		# Server comes back -> completes in 3 calls
		tr0_ok = FakeTransport(allow_write=True)
		tr0_ok.register(
			"POST",
			"issuedinvoices",
			[],
			status=201,
			headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25760895?id=25760895"},
		)
		tr0_ok.register("GET", "issuedinvoices/25760895", _load_body("t3_draft.json"))
		tr0_ok.register("PUT", "issuedinvoices/25760895/actions/issue", _load_body("t4_issue.json"))
		res0_done = execute_outbox_step(rec0, repo=repo0, transport=tr0_ok)
		self.assertEqual(res0_done.status, "ISSUED")
		self.assertEqual(tr0_ok.call_count, 3)

		# Phase 2.5 outage: PUT succeeds on server, then TCP drops before client reads response!
		phase25_calls: list[str] = []

		def phase25_opener(req, timeout=60):
			phase25_calls.append(f"{req.get_method()} {req.full_url}")
			if req.get_method() == "POST":
				return _MockHttpResp(
					201,
					b"[]",
					headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25760895?id=25760895"},
				)
			if req.get_method() == "GET" and len(phase25_calls) == 2:
				return _MockHttpResp(200, json.dumps(_load_body("t3_draft.json")).encode("utf-8"))
			if req.get_method() == "PUT":
				# Server issued it, then socket dropped before client got HTTP 200
				raise http.client.RemoteDisconnected("connection reset after issue")
			# Retry GET returns already-issued invoice (Status="I")
			return _MockHttpResp(200, json.dumps(_load_body("t4_issued.json")).encode("utf-8"))

		tr25 = _make_http_transport(phase25_opener)
		repo25 = _RecordingOutboundRepo()
		rec25 = OutboxRecord(
			name="OUT-P25",
			company="Co",
			reference_name="SINV-P25",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=12,
		)
		mid_res = execute_outbox_step(rec25, repo=repo25, transport=tr25)
		self.assertEqual(mid_res.status, "FAILED_RETRYABLE")
		self.assertEqual(mid_res.last_error_kind, "outage")
		self.assertEqual(mid_res.minimax_invoice_id, 25760895)

		calls_before_retry = len(phase25_calls)
		final_res = execute_outbox_step(rec25, repo=repo25, transport=tr25)
		self.assertEqual(final_res.status, "ISSUED")
		self.assertEqual(final_res.minimax_display_number, "2026-12")
		# Retry ran ONLY 1 GET and never re-issued PUT or duplicated POST!
		retry_calls = phase25_calls[calls_before_retry:]
		self.assertEqual(len(retry_calls), 1)
		self.assertTrue(retry_calls[0].startswith("GET "))

	def test_outbox_extended_outage_backoff_and_quota_does_not_burn_attempts(self):
		fixed_now = datetime(2026, 12, 9, 22, 0, 0, tzinfo=timezone.utc)

		# 1) QuotaExceededError preserves attempts == 0 and schedules +15 min retry
		class _QuotaTransport(FakeTransport):
			def request(self, *args, **kwargs):
				raise QuotaExceededError("Daily quota reached")

		repo_q = _RecordingOutboundRepo()
		rec_q = OutboxRecord(
			name="OUT-QUOTA",
			company="Co",
			reference_name="SINV-Q",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=12,
		)
		res_q = execute_outbox_step(rec_q, repo=repo_q, transport=_QuotaTransport(), now_fn=lambda: fixed_now)
		self.assertEqual(res_q.attempts, 0)
		self.assertEqual(res_q.status, "FAILED_RETRYABLE")
		self.assertEqual(res_q.last_error_kind, "quota")
		self.assertEqual(res_q.next_retry_at, fixed_now + timedelta(minutes=15))

		# 2) 12-attempt outage with max_attempts=12 caps backoff at 60 min and marks FAILED_MANUAL only on #12
		tr_down = FakeTransport(allow_write=True)
		tr_down.register("POST", "issuedinvoices", "Service Unavailable", status=503)
		repo_ext = _RecordingOutboundRepo()
		rec_ext = OutboxRecord(
			name="OUT-EXT",
			company="Co",
			reference_name="SINV-EXT",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=12,
		)
		expected_backoffs = [2, 4, 8, 16, 32, 60, 60, 60, 60, 60, 60]
		for i in range(11):
			res = execute_outbox_step(rec_ext, repo=repo_ext, transport=tr_down, now_fn=lambda: fixed_now)
			self.assertEqual(res.status, "FAILED_RETRYABLE")
			self.assertEqual(res.attempts, i + 1)
			self.assertEqual(res.next_retry_at, fixed_now + timedelta(minutes=expected_backoffs[i]))

		final_fail = execute_outbox_step(rec_ext, repo=repo_ext, transport=tr_down, now_fn=lambda: fixed_now)
		self.assertEqual(final_fail.status, "FAILED_MANUAL")
		self.assertEqual(final_fail.attempts, 12)
		self.assertIsNone(final_fail.next_retry_at)

		# 3) Naive site-local now_fn (like frappe.utils.now_datetime) produces future naive next_retry_at
		site_local_now = datetime(2026, 12, 9, 22, 22, 0)
		rec_local = OutboxRecord(
			name="OUT-LOCAL",
			company="Co",
			reference_name="SINV-LOCAL",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=12,
		)
		res_local = execute_outbox_step(
			rec_local,
			repo=repo_ext,
			transport=tr_down,
			now_fn=lambda: site_local_now,
		)
		self.assertEqual(res_local.next_retry_at, datetime(2026, 12, 9, 22, 24, 0))
		self.assertGreater(res_local.next_retry_at, site_local_now)

	def test_batch_outbox_circuit_breaker_halts_down_company_only(self):
		now = datetime(2026, 12, 9, 22, 0, 0)
		entries = [
			{"name": "OUT-A1", "company": "Company A", "next_retry_at": None},
			{"name": "OUT-A2", "company": "Company A", "next_retry_at": None},
			{"name": "OUT-A3", "company": "Company A", "next_retry_at": None},
			{"name": "OUT-A4", "company": "Company A", "next_retry_at": None},
			{"name": "OUT-B1", "company": "Company B", "next_retry_at": None},
			{"name": "OUT-B2-FUTURE", "company": "Company B", "next_retry_at": now + timedelta(minutes=10)},
		]
		called: list[str] = []

		def fake_process(name: str):
			called.append(name)
			if name == "OUT-A1":
				return {"outbox_name": name, "status": "FAILED_RETRYABLE", "last_error_kind": "outage"}
			return {"outbox_name": name, "status": "ISSUED", "last_error_kind": None}

		summary = process_pending_outbox_batch(entries, now=now, process_fn=fake_process)
		self.assertEqual(called, ["OUT-A1", "OUT-B1"])
		self.assertEqual(
			summary,
			{
				"processed": 2,
				"halted": 1,
				"skipped_outage": 3,
				"skipped_not_due": 1,
				"errors": 0,
			},
		)

		# Next tick when Company A's server recovers: all 4 due entries process cleanly
		called_recovered: list[str] = []
		recovered_entries = [e for e in entries if e["company"] == "Company A"]
		summary_ok = process_pending_outbox_batch(
			recovered_entries,
			now=now,
			process_fn=lambda n: called_recovered.append(n) or {"status": "ISSUED", "last_error_kind": None},
		)
		self.assertEqual(called_recovered, ["OUT-A1", "OUT-A2", "OUT-A3", "OUT-A4"])
		self.assertEqual(summary_ok["processed"], 4)
		self.assertEqual(summary_ok["halted"], 0)

	def test_status_sync_and_inbound_sync_fail_cleanly_during_outage_and_recover(self):
		# Status sync outage -> 0 local updates -> recovers next run
		def outage_opener(req, timeout=60):
			raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", Message(), io.BytesIO(b"down"))

		down_tr = _make_http_transport(outage_opener, allow_write=False)
		list_body = _load_body("t6_list_partial.json")
		target_id = 25760895
		status_store = _FakeStatusStore(
			{
				target_id: LocalInvoiceState(
					erp_name="SINV-T3",
					minimax_id=target_id,
					row_version="AAAAA+jQPy4=",
					paid_value=0.0,
				)
			}
		)
		with self.assertRaises(MinimaxApiError):
			run_issued_invoice_status_sync(transport=down_tr, store=status_store, is_background=True)
		self.assertEqual(status_store.updates, [])

		ok_tr = FakeTransport(allow_write=False)
		ok_tr.register("GET", "issuedinvoices", list_body)
		stats = run_issued_invoice_status_sync(
			transport=ok_tr,
			store=status_store,
			payment_source="minimax",
			is_background=True,
		)
		self.assertEqual(stats, {"checked": 1, "updated": 1, "payment_entries": 1, "drafts_deleted": 0})
		self.assertEqual(status_store.updates, [target_id])

		# Inbound sync outage -> 0 drafts created -> recovers idempotently
		inbound_store = _FakeInboundStore()
		with self.assertRaises(MinimaxApiError):
			run_received_invoices_sync(transport=down_tr, store=inbound_store, is_background=True)
		self.assertEqual(inbound_store.created_count, 0)

		ok_tr.register("GET", "receivedinvoices", _load_body("t8_list.json"))
		in_stats = run_received_invoices_sync(transport=ok_tr, store=inbound_store, is_background=True)
		self.assertEqual(in_stats, {"created": 1, "updated": 0, "skipped": 0})
		self.assertEqual(inbound_store.created_count, 1)

	def test_sef_rejection_409_during_issue_preserves_draft_and_recovers_on_manual_retry(self):
		tr_fail = FakeTransport(allow_write=True)
		tr_fail.register(
			"POST",
			"issuedinvoices",
			[],
			status=201,
			headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25760895?id=25760895"},
		)
		tr_fail.register("GET", "issuedinvoices/25760895", _load_body("t3_draft.json"))
		tr_fail.register(
			"PUT",
			"issuedinvoices/25760895/actions/issue",
			{"ValidationMessages": [{"Message": "SEF servis trenutno nije dostupan"}]},
			status=409,
		)

		repo = _RecordingOutboundRepo()
		rec = OutboxRecord(
			name="OUT-SEF-409",
			company="Co",
			reference_name="SINV-SEF-409",
			invoice_type="R",
			is_advance=False,
			status="QUEUED",
			attempts=0,
			max_attempts=12,
		)
		res_fail = execute_outbox_step(rec, repo=repo, transport=tr_fail)
		self.assertEqual(res_fail.status, "FAILED_MANUAL")
		self.assertEqual(res_fail.last_error_kind, "permanent")
		self.assertEqual(res_fail.minimax_invoice_id, 25760895)
		self.assertIn("SEF servis trenutno nije dostupan", res_fail.last_error or "")

		# Manual retry after SEF recovers (attempts reset to 0 like MinimaxOutbox.retry_now)
		rec.attempts = 0
		rec.next_retry_at = None
		tr_ok = FakeTransport(allow_write=True)
		tr_ok.register("GET", "issuedinvoices/25760895", _load_body("t3_draft.json"))
		tr_ok.register("PUT", "issuedinvoices/25760895/actions/issue", _load_body("t4_issue.json"))

		res_ok = execute_outbox_step(rec, repo=repo, transport=tr_ok)
		self.assertEqual(res_ok.status, "ISSUED")
		self.assertEqual(res_ok.minimax_display_number, "2026-12")
		self.assertIsNone(res_ok.last_error_kind)
		self.assertEqual(tr_ok.call_count, 2)
		self.assertEqual([c.method for c in tr_ok.calls], ["GET", "PUT"])
