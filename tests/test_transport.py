"""Offline tests for transport policies, bypass resistance, 401 refresh, quota, and call counts."""

from __future__ import annotations

import io
import json
import time
import unittest
import urllib.error
from email.message import Message
from pathlib import Path

from rs_minimax_bridge_v2.minimax.api import (
	create_issued_invoice,
	get_issued_invoice,
	issue_invoice,
	list_issued_invoices,
)
from rs_minimax_bridge_v2.minimax.transport import (
	CachedToken,
	FakeTransport,
	ForbiddenActionError,
	InMemoryQuotaTracker,
	InMemoryRateLimiter,
	InMemoryTokenCache,
	MinimaxApiError,
	MinimaxConfig,
	MinimaxHttpTransport,
	QuotaExceededError,
	ReadOnlyModeError,
	TransportLogEvent,
	extract_id_from_location,
	extract_validation_messages,
)

TEST_ORG_DIR = Path(__file__).resolve().parent / "fixtures" / "test_org"


def _load_body(name: str):
	return json.loads((TEST_ORG_DIR / name).read_text(encoding="utf-8"))["body"]


def _load_probe(name: str):
	return json.loads((TEST_ORG_DIR / name).read_text(encoding="utf-8"))["_probe"]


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


class TestTransportPolicy(unittest.TestCase):
	def test_forbidden_sef_action_is_blocked_including_bypasses(self):
		tr = FakeTransport(allow_write=True)
		bypass_paths = [
			"issuedinvoices/123/actions/sendEInvoice",
			"issuedinvoices/123/actions/sendEInvoice?rowVersion=AAA=",
			"IssuedInvoices/123/Actions/sendEInvoice",
			"issuedinvoices/123/%61ctions/sendEInvoice",
			"issuedinvoices/123/actions/unknownAction",
			"receivedinvoices/123/actions/issue",
			"efaktura/list",
			"outbox/123",
		]
		for bad_path in bypass_paths:
			with self.assertRaises(ForbiddenActionError, msg=f"Failed to block {bad_path}"):
				tr.request("PUT", bad_path, query={"rowVersion": "A="})
		self.assertEqual(tr.call_count, 0)

	def test_read_only_mode_blocks_writes_but_allows_gets(self):
		tr = FakeTransport(allow_write=False)
		tr.register("GET", "issuedinvoices", _load_body("t2_issuedinvoices_list.json"))
		page = list_issued_invoices(tr)
		self.assertEqual(page.total_rows, 34)
		with self.assertRaises(ReadOnlyModeError):
			tr.request("POST", "issuedinvoices", json_body={})
		with self.assertRaises(ReadOnlyModeError):
			tr.request("PUT", "issuedinvoices/123/actions/issue", query={"rowVersion": "A="})

	def test_post_refreshes_token_on_401_and_logs_with_masked_secrets(self):
		cfg = MinimaxConfig(
			org_id="100",
			client_id="cid",
			client_secret="topsecret",
			username="user",
			password="pw",
			allow_write=True,
			min_interval_sec=0.0,
		)
		token_cache = InMemoryTokenCache()
		token_cache.set(CachedToken(access_token="stale-token", expires_at=time.time() + 1000))

		events: list[TransportLogEvent] = []
		call_seq: list[tuple[str, str, str | None]] = []

		def fake_opener(req, timeout=60):
			auth = req.headers.get("Authorization")
			call_seq.append((req.get_method(), req.full_url, auth))
			if len(call_seq) == 1:
				# First POST with stale token -> 401
				hdrs = Message()
				raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", hdrs, io.BytesIO(b""))
			if len(call_seq) == 2:
				# OAuth token refresh -> 200
				body = json.dumps({"access_token": "fresh-secret-token", "expires_in": 3600}).encode()
				return _MockHttpResp(200, body)
			# Retried POST -> 201 Created
			return _MockHttpResp(
				201,
				b"[]",
				headers={"Location": "https://moj.minimax.rs/RS/API/api/orgs/100/issuedinvoices/777?id=777"},
			)

		http_tr = MinimaxHttpTransport(
			cfg,
			rate_limiter=InMemoryRateLimiter(0.0),
			token_cache=token_cache,
			observer=events.append,
			opener=fake_opener,
		)
		created_id = create_issued_invoice(http_tr, {"InvoiceType": "R"})
		self.assertEqual(created_id, 777)
		self.assertEqual(len(call_seq), 3)
		self.assertEqual(call_seq[0][2], "Bearer stale-token")
		self.assertEqual(call_seq[2][2], "Bearer fresh-secret-token")
		self.assertEqual([e.status_code for e in events], [401, 200, 201])
		self.assertTrue(events[1].is_token_request)
		for ev in events:
			self.assertNotIn("fresh-secret-token", str(ev.error_message or ""))
			self.assertNotIn("topsecret", str(ev.error_message or ""))

	def test_quota_tracker_reserves_headroom_for_writes(self):
		qt = InMemoryQuotaTracker(daily_quota=10, monthly_quota=100, background_ratio=0.7)
		for _ in range(7):
			qt.check_and_record(is_background=True)
		with self.assertRaises(QuotaExceededError):
			qt.check_and_record(is_background=True)
		usage = qt.get_usage()
		self.assertEqual(usage.last_24h, 7)
		self.assertEqual(usage.background_daily_limit, 7)
		# Foreground write still has 3 slots left (8, 9, 10)
		for _ in range(3):
			qt.check_and_record(is_background=False)
		with self.assertRaises(QuotaExceededError):
			qt.check_and_record(is_background=False)

	def test_location_and_validation_extractors_on_real_fixtures(self):
		probe = _load_probe("t3_post_ok.json")
		self.assertEqual(
			extract_id_from_location(
				{"Location": "https://moj.minimax.rs/RS/API/api/orgs/1/issuedinvoices/25760895?id=25760895"}
			),
			25760895,
		)
		self.assertEqual(
			extract_validation_messages(_load_body("t3_post_response.json")),
			["Red 1 (test_roba): Procenat PDV-a ne može biti 0"],
		)
		self.assertEqual(
			extract_validation_messages(_load_body("t9_stale_rowversion.json")),
			["Možete izdavati samo izdate račune/predračune u nacrtu."],
		)
		self.assertEqual(probe["status"], 201)

	def test_submit_flow_takes_exactly_three_requests(self):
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

		created_id = create_issued_invoice(tr, {"InvoiceType": "R"})
		draft = get_issued_invoice(tr, created_id)
		issued = issue_invoice(tr, created_id, draft.row_version or "")

		self.assertEqual(created_id, 25760895)
		self.assertEqual(draft.status, "O")
		self.assertEqual(issued.status, "I")
		self.assertEqual(issued.display_number, "2026-12")
		self.assertEqual(tr.call_count, 3)

	def test_409_raises_minimax_api_error_with_messages(self):
		tr = FakeTransport(allow_write=True)
		tr.register(
			"PUT",
			"issuedinvoices/25760895/actions/issue",
			_load_body("t9_stale_rowversion.json"),
			status=409,
		)
		with self.assertRaises(MinimaxApiError) as ctx:
			issue_invoice(tr, 25760895, "AAAAAAAAAAA=")
		self.assertEqual(ctx.exception.status, 409)
		self.assertIn("nacrtu", ctx.exception.messages[0])
