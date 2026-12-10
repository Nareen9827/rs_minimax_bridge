"""Frappe runtime adapters for transport: Redis token cache, Redis rate limiter,
DB quota tracker, API audit logger, and company settings loader.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..domain.invoice_mapper import OrgDefaults
from ..minimax.transport import (
	CachedToken,
	DEFAULT_BACKGROUND_QUOTA_RATIO,
	DEFAULT_BASE_URL,
	DEFAULT_DAILY_QUOTA,
	DEFAULT_MIN_INTERVAL_SEC,
	DEFAULT_MONTHLY_QUOTA,
	DEFAULT_TOKEN_URL,
	MinimaxConfig,
	MinimaxHttpTransport,
	QuotaExceededError,
	QuotaUsage,
	Transport,
	TransportLogEvent,
)


def _opt_pos_int(value: Any) -> int | None:
	try:
		iv = int(value or 0)
	except (TypeError, ValueError):
		return None
	return iv if iv > 0 else None


def settings_to_org_defaults(settings_doc: Any) -> OrgDefaults:
	currency_id = _opt_pos_int(getattr(settings_doc, "currency_id", None))
	template_id = _opt_pos_int(getattr(settings_doc, "issued_invoice_template_id", None))
	if currency_id is None or template_id is None:
		raise ValueError(
			"Minimax Settings is missing Default Currency ID or Issued Invoice Report Template ID. "
			"Run 'Fetch Catalogs & Defaults' in Minimax Settings first."
		)
	return OrgDefaults(
		currency_id=currency_id,
		issued_invoice_report_template_id=template_id,
		proforma_report_template_id=_opt_pos_int(getattr(settings_doc, "proforma_template_id", None)),
		advance_report_template_id=_opt_pos_int(getattr(settings_doc, "advance_template_id", None)),
		delivery_note_report_template_id=_opt_pos_int(
			getattr(settings_doc, "delivery_note_template_id", None)
		),
		default_document_numbering_id=_opt_pos_int(getattr(settings_doc, "default_numbering_id", None)),
		proforma_document_numbering_id=_opt_pos_int(getattr(settings_doc, "proforma_numbering_id", None)),
		advance_document_numbering_id=_opt_pos_int(getattr(settings_doc, "advance_numbering_id", None)),
		default_warehouse_id=_opt_pos_int(getattr(settings_doc, "default_warehouse_id", None)),
		default_payment_method_id=_opt_pos_int(getattr(settings_doc, "default_payment_method_id", None)),
		default_country_id=_opt_pos_int(getattr(settings_doc, "default_country_id", None)),
		default_zero_vat_code=(getattr(settings_doc, "default_zero_vat_code", None) or "O").strip().upper(),
		require_exemption_code_for_zero_vat=bool(
			getattr(settings_doc, "require_exemption_code_for_zero_vat", 0)
		),
		default_forward_to_sef=(getattr(settings_doc, "default_forward_to_sef", None) or "").strip() or None,
		outbound_mode=(getattr(settings_doc, "outbound_mode", None) or "draft_only").strip().lower()
		or "draft_only",
		auto_issue_proforma=bool(getattr(settings_doc, "auto_issue_proforma", 1)),
	)


class FrappeRedisTokenCache:
	"""Shares the 1-hour Minimax OAuth2 bearer token across Frappe workers via Redis."""

	def __init__(self, org_id: str, username: str):
		self._key = f"minimax_v2:oauth_token:{org_id}:{username}"

	def get(self) -> CachedToken | None:
		import frappe

		raw = frappe.cache.get_value(self._key)
		if not raw:
			return None
		try:
			data = json.loads(raw) if isinstance(raw, str) else raw
			return CachedToken(
				access_token=str(data["access_token"]),
				expires_at=float(data["expires_at"]),
			)
		except Exception:
			return None

	def set(self, token: CachedToken) -> None:
		import frappe

		ttl = max(60, int(token.expires_at - time.time()))
		frappe.cache.set_value(
			self._key,
			json.dumps({"access_token": token.access_token, "expires_at": token.expires_at}),
			expires_in_sec=ttl,
		)

	def clear(self) -> None:
		import frappe

		frappe.cache.delete_value(self._key)


class FrappeRedisRateLimiter:
	"""Cluster-wide rate limiter using Redis atomic SET NX PX so all workers stay <= 2.5 req/s."""

	def __init__(self, org_id: str, min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC):
		self.org_id = org_id
		self.interval_ms = max(1, int(min_interval_sec * 1000))

	def acquire(self) -> None:
		import frappe

		redis_client = frappe.cache
		full_key = redis_client.make_key(f"minimax_v2:ratelimit:{self.org_id}")
		deadline = time.monotonic() + 15.0
		while time.monotonic() < deadline:
			acquired = redis_client.set(full_key, "1", px=self.interval_ms, nx=True)
			if acquired:
				return
			pttl = redis_client.pttl(full_key)
			sleep_sec = (pttl / 1000.0) if (pttl and pttl > 0) else (self.interval_ms / 1000.0)
			time.sleep(min(max(sleep_sec, 0.05), 1.0))


class FrappeDbQuotaTracker:
	"""Tracks 24h and monthly API usage per Minimax organisation via Minimax API Log."""

	def __init__(
		self,
		org_id: str,
		daily_quota: int = DEFAULT_DAILY_QUOTA,
		monthly_quota: int = DEFAULT_MONTHLY_QUOTA,
		background_ratio: float = DEFAULT_BACKGROUND_QUOTA_RATIO,
	):
		self.org_id = org_id
		self.daily_quota = daily_quota
		self.monthly_quota = monthly_quota
		self.background_ratio = background_ratio

	def get_usage(self) -> QuotaUsage:
		import frappe
		from frappe.utils import now_datetime

		now = now_datetime()
		day_ago = now - timedelta(hours=24)
		month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

		last_24h = int(
			frappe.db.count(
				"Minimax API Log",
				filters={"organisation_id": self.org_id, "timestamp": (">=", day_ago)},
			)
		)
		this_month = int(
			frappe.db.count(
				"Minimax API Log",
				filters={"organisation_id": self.org_id, "timestamp": (">=", month_start)},
			)
		)
		return QuotaUsage(
			last_24h=last_24h,
			this_month=this_month,
			daily_quota=self.daily_quota,
			monthly_quota=self.monthly_quota,
			background_daily_limit=int(self.daily_quota * self.background_ratio),
		)

	def check_and_record(self, *, is_background: bool) -> None:
		usage = self.get_usage()
		if usage.this_month >= usage.monthly_quota:
			raise QuotaExceededError(
				f"Monthly Minimax quota exhausted for org {self.org_id} ({usage.this_month}/{usage.monthly_quota})"
			)
		daily_limit = usage.background_daily_limit if is_background else usage.daily_quota
		if usage.last_24h >= daily_limit:
			kind = "background" if is_background else "total"
			raise QuotaExceededError(
				f"Daily {kind} Minimax quota reached for org {self.org_id} ({usage.last_24h}/{daily_limit})"
			)


def make_api_log_observer(company: str, org_id: str):
	def _observe(event: TransportLogEvent) -> None:
		import frappe
		from frappe.utils import now_datetime

		doc = frappe.get_doc(
			{
				"doctype": "Minimax API Log",
				"company": company,
				"organisation_id": org_id,
				"timestamp": now_datetime(),
				"method": event.method,
				"endpoint": (event.endpoint or "")[:140],
				"status_code": event.status_code,
				"duration_ms": event.duration_ms,
				"is_background": 1 if event.is_background else 0,
				"is_token_request": 1 if event.is_token_request else 0,
				"error_message": (event.error_message or "")[:1000] if event.error_message else None,
			}
		)
		doc.insert(ignore_permissions=True)

	return _observe


def get_company_settings(company: str, *, require_enabled: bool = True):
	import frappe
	from frappe import _

	if not frappe.db.exists("Minimax Settings", company):
		if require_enabled:
			frappe.throw(_("Minimax Settings is not configured for company {0}.").format(company))
		return None
	doc = frappe.get_doc("Minimax Settings", company)
	if require_enabled and not doc.enabled:
		frappe.throw(_("Minimax integration is disabled for company {0}.").format(company))
	return doc


def build_company_transport(
	company: str,
	*,
	require_enabled: bool = True,
	transport: Transport | None = None,
) -> tuple[Any, Transport, FrappeDbQuotaTracker]:
	settings = get_company_settings(company, require_enabled=require_enabled)
	org_id = str(settings.organisation_id).strip()
	quota = FrappeDbQuotaTracker(
		org_id=org_id,
		daily_quota=int(settings.daily_quota or DEFAULT_DAILY_QUOTA),
		monthly_quota=int(settings.monthly_quota or DEFAULT_MONTHLY_QUOTA),
		background_ratio=float(settings.background_quota_ratio or DEFAULT_BACKGROUND_QUOTA_RATIO),
	)
	if transport is not None:
		return settings, transport, quota

	cfg = MinimaxConfig(
		org_id=org_id,
		client_id=str(settings.client_id).strip(),
		client_secret=settings.get_password("client_secret"),
		username=str(settings.username).strip(),
		password=settings.get_password("password"),
		base_url=(settings.base_url or DEFAULT_BASE_URL).strip(),
		token_url=(settings.token_url or DEFAULT_TOKEN_URL).strip(),
		allow_write=bool(settings.allow_write),
		daily_quota=int(settings.daily_quota or DEFAULT_DAILY_QUOTA),
		monthly_quota=int(settings.monthly_quota or DEFAULT_MONTHLY_QUOTA),
		background_quota_ratio=float(settings.background_quota_ratio or DEFAULT_BACKGROUND_QUOTA_RATIO),
	)
	http_transport = MinimaxHttpTransport(
		cfg,
		rate_limiter=FrappeRedisRateLimiter(org_id, cfg.min_interval_sec),
		quota_tracker=quota,
		token_cache=FrappeRedisTokenCache(org_id, cfg.username),
		observer=make_api_log_observer(company, org_id),
	)
	return settings, http_transport, quota
