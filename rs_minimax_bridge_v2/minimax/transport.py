"""HTTP transport for Minimax RS API.

Single place in the app that performs network I/O:
- OAuth2 password-grant token caching (pluggable cache for multi-worker Redis)
- Rate limiting (<= 3 req/s, injectable Redis backend for multi-worker Frappe)
- Daily/monthly quota accounting with write reservation
- Strict action allowlist (blocks SEF-dispatching actions like sendEInvoice per D3)
- Read-only safety mode (allow_write=False by default)
- Observer callback for structured audit logging (Minimax API Log) with secret masking
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

DEFAULT_BASE_URL = "https://moj.minimax.rs/RS/API"
DEFAULT_TOKEN_URL = "https://moj.minimax.rs/RS/AUT/oauth20/token"

# D3: Only these custom actions on issuedinvoices are permitted.
# sendEInvoice and any SEF-dispatching actions are forbidden at transport level.
ALLOWED_ISSUED_INVOICE_ACTIONS = frozenset({"issue", "issueAndGeneratepdf", "generatepdf"})

DEFAULT_DAILY_QUOTA = 1000
DEFAULT_MONTHLY_QUOTA = 20000
DEFAULT_BACKGROUND_QUOTA_RATIO = 0.70
DEFAULT_MIN_INTERVAL_SEC = 0.4  # 2.5 req/s (safe margin below 3 req/s limit)

_SECRET_KEYS = frozenset({"access_token", "refresh_token", "id_token", "password", "client_secret"})


class MinimaxError(Exception):
	"""Base error for Minimax transport."""


class MinimaxNetworkError(MinimaxError):
	"""Raised on transport-level network outages (timeout, DNS, reset, incomplete read)."""


class ForbiddenActionError(MinimaxError):
	"""Raised when attempting an action outside the D3 allowlist."""


class ReadOnlyModeError(MinimaxError):
	"""Raised when attempting a write operation while allow_write=False."""


class QuotaExceededError(MinimaxError):
	"""Raised when daily or monthly API quota budget is exhausted."""


def _clean_error_text(text: str) -> str:
	cleaned = re.sub(r"(?is)<(style|script)\b[^>]*>.*?</\1>", " ", text)
	cleaned = re.sub(r"<[^>]+>", " ", cleaned)
	return re.sub(r"\s+", " ", cleaned).strip()


class MinimaxApiError(MinimaxError):
	"""HTTP 4xx/5xx error returned by Minimax API."""

	def __init__(
		self,
		status: int,
		url: str,
		messages: list[str] | None = None,
		body: Any = None,
	):
		self.status = status
		self.url = url
		self.messages = messages or []
		self.body = body
		if self.messages:
			detail = "; ".join(self.messages)
		elif isinstance(body, str):
			detail = _clean_error_text(body)[:300]
		else:
			detail = str(mask_secrets(body))[:300]
		super().__init__(f"Minimax API HTTP {status} on {url}: {detail}")


def is_transient_outage_error(exc: Exception) -> bool:
	"""Return True if exception represents a transient server/network outage or quota pause."""
	if isinstance(exc, (MinimaxNetworkError, QuotaExceededError)):
		return True
	if isinstance(exc, MinimaxApiError) and exc.status in (408, 429, 500, 502, 503, 504):
		return True
	return False


def mask_secrets(value: Any) -> Any:
	"""Recursively mask sensitive tokens/passwords before logging or storing."""
	if isinstance(value, dict):
		return {
			k: ("***" if str(k).lower() in _SECRET_KEYS else mask_secrets(v))
			for k, v in value.items()
		}
	if isinstance(value, list):
		return [mask_secrets(item) for item in value]
	return value


@dataclass(frozen=True)
class MinimaxConfig:
	org_id: str
	client_id: str
	client_secret: str
	username: str
	password: str
	base_url: str = DEFAULT_BASE_URL
	token_url: str = DEFAULT_TOKEN_URL
	allow_write: bool = False
	daily_quota: int = DEFAULT_DAILY_QUOTA
	monthly_quota: int = DEFAULT_MONTHLY_QUOTA
	background_quota_ratio: float = DEFAULT_BACKGROUND_QUOTA_RATIO
	min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC
	timeout_sec: int = 60


@dataclass(frozen=True)
class TransportResponse:
	status: int
	headers: dict[str, str]
	body: Any
	url: str


@dataclass(frozen=True)
class TransportLogEvent:
	method: str
	endpoint: str
	status_code: int | None
	duration_ms: int
	is_background: bool
	is_token_request: bool
	error_message: str | None = None


@dataclass(frozen=True)
class QuotaUsage:
	last_24h: int
	this_month: int
	daily_quota: int
	monthly_quota: int
	background_daily_limit: int


class Transport(Protocol):
	def request(
		self,
		method: str,
		path: str,
		*,
		query: dict[str, Any] | None = None,
		json_body: Any = None,
		org_scoped: bool = True,
		is_background: bool = False,
	) -> TransportResponse: ...


class RateLimiter(Protocol):
	def acquire(self) -> None: ...


class QuotaTracker(Protocol):
	def check_and_record(self, *, is_background: bool) -> None: ...

	def get_usage(self) -> QuotaUsage: ...


@dataclass(frozen=True)
class CachedToken:
	access_token: str
	expires_at: float


class TokenCache(Protocol):
	def get(self) -> CachedToken | None: ...

	def set(self, token: CachedToken) -> None: ...

	def clear(self) -> None: ...


class InMemoryTokenCache:
	def __init__(self) -> None:
		self._token: CachedToken | None = None

	def get(self) -> CachedToken | None:
		return self._token

	def set(self, token: CachedToken) -> None:
		self._token = token

	def clear(self) -> None:
		self._token = None


class InMemoryRateLimiter:
	def __init__(self, min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC):
		self.min_interval_sec = min_interval_sec
		self._last_at = 0.0

	def acquire(self) -> None:
		if self.min_interval_sec <= 0:
			return
		now = time.monotonic()
		wait = self.min_interval_sec - (now - self._last_at)
		if wait > 0:
			time.sleep(wait)
		self._last_at = time.monotonic()


class InMemoryQuotaTracker:
	def __init__(
		self,
		daily_quota: int = DEFAULT_DAILY_QUOTA,
		monthly_quota: int = DEFAULT_MONTHLY_QUOTA,
		background_ratio: float = DEFAULT_BACKGROUND_QUOTA_RATIO,
	):
		self.daily_quota = daily_quota
		self.monthly_quota = monthly_quota
		self.background_ratio = background_ratio
		self._timestamps: list[datetime] = []

	def _prune(self, now: datetime) -> tuple[int, int]:
		day_ago = now - timedelta(hours=24)
		month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
		cutoff = min(day_ago, month_start)
		self._timestamps = [ts for ts in self._timestamps if ts >= cutoff]
		last_24h = sum(1 for ts in self._timestamps if ts >= day_ago)
		this_month = sum(1 for ts in self._timestamps if ts >= month_start)
		return last_24h, this_month

	def get_usage(self) -> QuotaUsage:
		now = datetime.now(timezone.utc)
		last_24h, this_month = self._prune(now)
		return QuotaUsage(
			last_24h=last_24h,
			this_month=this_month,
			daily_quota=self.daily_quota,
			monthly_quota=self.monthly_quota,
			background_daily_limit=int(self.daily_quota * self.background_ratio),
		)

	def check_and_record(self, *, is_background: bool) -> None:
		now = datetime.now(timezone.utc)
		last_24h, this_month = self._prune(now)
		if this_month >= self.monthly_quota:
			raise QuotaExceededError(f"Monthly quota exhausted ({this_month}/{self.monthly_quota})")
		daily_limit = int(self.daily_quota * self.background_ratio) if is_background else self.daily_quota
		if last_24h >= daily_limit:
			kind = "background" if is_background else "total"
			raise QuotaExceededError(f"Daily {kind} quota reached ({last_24h}/{daily_limit})")
		self._timestamps.append(now)


# Match /<resource>/<id>/actions/<action> anywhere in path (case-insensitive for IIS/ASP.NET routing).
_ANY_ACTION_RE = re.compile(r"(?:^|/)([^/]+)/[^/]+/actions/([^/]+)(?:/|$)", re.IGNORECASE)
_FORBIDDEN_WRITE_SEGMENTS = frozenset({"efaktura", "outbox"})


def validate_request_policy(method: str, path: str, *, allow_write: bool) -> None:
	"""Enforce D3 SEF action allowlist and read-only safety flag.

	Unquotes and strips query parameters first so embedded `?rowVersion=...`,
	percent-encoding, or mixed casing cannot bypass the allowlist on IIS/ASP.NET.
	"""
	upper_method = method.upper()
	raw_path = urllib.parse.urlsplit(path).path
	clean_path = urllib.parse.unquote(raw_path).strip("/")
	segments_lower = [seg.lower() for seg in clean_path.split("/") if seg]

	# Check D3 action allowlist BEFORE read-only check so forbidden actions always raise ForbiddenActionError.
	match = _ANY_ACTION_RE.search(clean_path)
	if match:
		resource, action = match.group(1), match.group(2)
		if resource.lower() != "issuedinvoices" or action not in ALLOWED_ISSUED_INVOICE_ACTIONS:
			raise ForbiddenActionError(
				f"Action '{action}' on '{resource}' is forbidden (D3). "
				f"Allowed on issuedinvoices: {sorted(ALLOWED_ISSUED_INVOICE_ACTIONS)}"
			)

	if "actions" in segments_lower and not match:
		raise ForbiddenActionError(f"Malformed action path is forbidden (D3): {path}")

	if upper_method != "GET":
		for seg in segments_lower:
			if seg in _FORBIDDEN_WRITE_SEGMENTS:
				raise ForbiddenActionError(f"Write access to '{seg}' is forbidden (D3): {path}")
		if not allow_write:
			raise ReadOnlyModeError(f"Write request {upper_method} {path} blocked (allow_write=False)")


def extract_id_from_location(headers: dict[str, str]) -> int | None:
	"""Extract numeric ID from HTTP 201 Location header (e.g. .../issuedinvoices/25760895?id=25760895)."""
	location = None
	for k, v in headers.items():
		if k.lower() == "location":
			location = v
			break
	if not location:
		return None
	parsed = urllib.parse.urlsplit(location)
	qs = urllib.parse.parse_qs(parsed.query)
	if "id" in qs and qs["id"] and qs["id"][0].isdigit():
		return int(qs["id"][0])
	tail = parsed.path.rstrip("/").rsplit("/", 1)[-1]
	return int(tail) if tail.isdigit() else None


def extract_validation_messages(body: Any) -> list[str]:
	"""Extract human-readable messages from Minimax 400/409 responses."""
	items: list[Any] = []
	if isinstance(body, list):
		items = body
	elif isinstance(body, dict) and isinstance(body.get("ValidationMessages"), list):
		items = body["ValidationMessages"]
	messages: list[str] = []
	for item in items:
		if isinstance(item, dict) and item.get("Message"):
			messages.append(_clean_error_text(str(item["Message"])))
	return messages


class MinimaxHttpTransport:
	"""Production HTTP transport using stdlib urllib."""

	def __init__(
		self,
		config: MinimaxConfig,
		*,
		rate_limiter: RateLimiter | None = None,
		quota_tracker: QuotaTracker | None = None,
		token_cache: TokenCache | None = None,
		observer: Callable[[TransportLogEvent], None] | None = None,
		opener: Callable[..., Any] | None = None,
		sleep_fn: Callable[[float], None] = time.sleep,
	):
		self.config = config
		self.rate_limiter = rate_limiter or InMemoryRateLimiter(config.min_interval_sec)
		self.quota_tracker = quota_tracker or InMemoryQuotaTracker(
			config.daily_quota,
			config.monthly_quota,
			config.background_quota_ratio,
		)
		self.token_cache = token_cache or InMemoryTokenCache()
		self.observer = observer
		self._urlopen = opener or urllib.request.urlopen
		self._sleep = sleep_fn

	def _emit_log(self, event: TransportLogEvent) -> None:
		if self.observer is not None:
			try:
				self.observer(event)
			except Exception:
				# Logging observer must never break business flow.
				pass

	def _raw_http(
		self,
		method: str,
		url: str,
		headers: dict[str, str],
		body: bytes | None,
		*,
		is_background: bool,
		is_token_request: bool,
	) -> TransportResponse:
		parsed_url = urllib.parse.urlsplit(url)
		endpoint = parsed_url.path + (f"?{parsed_url.query}" if parsed_url.query else "")

		self.quota_tracker.check_and_record(is_background=is_background)
		self.rate_limiter.acquire()

		req = urllib.request.Request(url, data=body, method=method, headers=headers)
		started = time.monotonic()
		try:
			with self._urlopen(req, timeout=self.config.timeout_sec) as resp:
				status = resp.status
				resp_headers = {k: v for k, v in resp.headers.items() if k.lower() != "set-cookie"}
				raw = resp.read()
		except urllib.error.HTTPError as exc:
			status = exc.code
			resp_headers = (
				{k: v for k, v in exc.headers.items() if k.lower() != "set-cookie"} if exc.headers else {}
			)
			raw = exc.read() or b""
		except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
			duration_ms = int((time.monotonic() - started) * 1000)
			reason = getattr(exc, "reason", None) or str(exc) or type(exc).__name__
			self._emit_log(
				TransportLogEvent(
					method=method,
					endpoint=endpoint,
					status_code=None,
					duration_ms=duration_ms,
					is_background=is_background,
					is_token_request=is_token_request,
					error_message=str(reason)[:300],
				)
			)
			raise MinimaxNetworkError(f"Network error calling {url}: {reason}")

		duration_ms = int((time.monotonic() - started) * 1000)
		text = raw.decode("utf-8", errors="replace")
		try:
			parsed_body = json.loads(text) if text.strip() else None
		except ValueError:
			parsed_body = text

		err_msg = None
		if status >= 400:
			msgs = extract_validation_messages(parsed_body)
			if msgs:
				err_msg = "; ".join(msgs)[:300]
			elif isinstance(parsed_body, str):
				err_msg = _clean_error_text(str(mask_secrets(parsed_body)))[:300]
			else:
				err_msg = str(mask_secrets(parsed_body))[:300]

		self._emit_log(
			TransportLogEvent(
				method=method,
				endpoint=endpoint,
				status_code=status,
				duration_ms=duration_ms,
				is_background=is_background,
				is_token_request=is_token_request,
				error_message=err_msg,
			)
		)
		return TransportResponse(status=status, headers=resp_headers, body=parsed_body, url=url)

	def get_access_token(self, *, force_refresh: bool = False, is_background: bool = False) -> str:
		if not force_refresh:
			cached = self.token_cache.get()
			if cached and cached.expires_at > time.time() + 60:
				return cached.access_token

		form = urllib.parse.urlencode(
			{
				"grant_type": "password",
				"client_id": self.config.client_id,
				"client_secret": self.config.client_secret,
				"username": self.config.username,
				"password": self.config.password,
				"scope": "minimax.rs",
			}
		).encode("utf-8")
		resp = self._raw_http(
			"POST",
			self.config.token_url,
			{"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
			form,
			is_background=is_background,
			is_token_request=True,
		)
		if resp.status != 200 or not isinstance(resp.body, dict) or "access_token" not in resp.body:
			if isinstance(resp.body, str):
				cleaned = _clean_error_text(resp.body)
				detail = f"OAuth token request failed: {cleaned[:220]}" if cleaned else "OAuth token request failed"
			else:
				detail = "OAuth token request failed"
			raise MinimaxApiError(resp.status, self.config.token_url, body=detail)
		expires_in = int(resp.body.get("expires_in") or 3600)
		new_token = CachedToken(
			access_token=resp.body["access_token"],
			expires_at=time.time() + expires_in,
		)
		self.token_cache.set(new_token)
		return new_token.access_token

	def _build_url(self, path: str, query: dict[str, Any] | None, org_scoped: bool) -> str:
		base = self.config.base_url.rstrip("/")
		split_path = urllib.parse.urlsplit(path)
		clean = split_path.path.lstrip("/")
		if org_scoped and not split_path.path.startswith("/"):
			full_path = f"/api/orgs/{self.config.org_id}/{clean}"
		else:
			full_path = f"/{clean}"
		url = base + full_path

		merged_params: list[tuple[str, Any]] = []
		if split_path.query:
			merged_params.extend(urllib.parse.parse_qsl(split_path.query, keep_blank_values=True))
		if query:
			for k, v in query.items():
				if v is not None:
					merged_params.append((k, v))
		if merged_params:
			url += "?" + urllib.parse.urlencode(merged_params)
		return url

	def request(
		self,
		method: str,
		path: str,
		*,
		query: dict[str, Any] | None = None,
		json_body: Any = None,
		org_scoped: bool = True,
		is_background: bool = False,
	) -> TransportResponse:
		upper_method = method.upper()
		validate_request_policy(upper_method, path, allow_write=self.config.allow_write)
		url = self._build_url(path, query, org_scoped)

		body_bytes: bytes | None = None
		if json_body is not None:
			body_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")

		# Transient 429/5xx/network retries apply ONLY to foreground idempotent GET requests.
		# Background GETs try once per cron tick to preserve quota; writes NEVER auto-retry.
		# A single 401 token-refresh retry is safe and required for ALL methods (GET/POST/PUT).
		max_transient_attempts = 3 if (upper_method == "GET" and not is_background) else 1
		transient_attempt = 0
		token_refreshed = False

		while transient_attempt < max_transient_attempts:
			token = self.get_access_token(force_refresh=token_refreshed, is_background=is_background)
			headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
			if body_bytes is not None:
				headers["Content-Type"] = "application/json"

			try:
				resp = self._raw_http(
					upper_method,
					url,
					headers,
					body_bytes,
					is_background=is_background,
					is_token_request=False,
				)
			except MinimaxNetworkError:
				transient_attempt += 1
				if transient_attempt < max_transient_attempts:
					self._sleep(transient_attempt)
					continue
				raise

			if resp.status == 401 and not token_refreshed:
				self.token_cache.clear()
				token_refreshed = True
				continue

			transient_attempt += 1
			if (
				upper_method == "GET"
				and resp.status in (429, 500, 502, 503, 504)
				and transient_attempt < max_transient_attempts
			):
				self._sleep(transient_attempt)
				continue

			if resp.status >= 400:
				raise MinimaxApiError(
					resp.status,
					url,
					messages=extract_validation_messages(resp.body),
					body=resp.body,
				)
			return resp

		raise MinimaxError(f"Exhausted retries for {upper_method} {url}")


@dataclass
class RecordedCall:
	method: str
	path: str
	query: dict[str, Any] | None
	json_body: Any
	org_scoped: bool
	is_background: bool


class FakeTransport:
	"""Offline test double that replays recorded responses and counts API calls."""

	def __init__(self, *, allow_write: bool = True):
		self.allow_write = allow_write
		self.calls: list[RecordedCall] = []
		self._routes: dict[tuple[str, str], list[TransportResponse]] = {}

	def register(
		self,
		method: str,
		path: str,
		body: Any,
		*,
		status: int = 200,
		headers: dict[str, str] | None = None,
	) -> None:
		clean = urllib.parse.urlsplit(path).path.strip("/")
		key = (method.upper(), clean)
		resp = TransportResponse(
			status=status,
			headers=headers or {},
			body=body,
			url=f"/api/orgs/test/{clean}",
		)
		self._routes.setdefault(key, []).append(resp)

	@property
	def call_count(self) -> int:
		return len(self.calls)

	def request(
		self,
		method: str,
		path: str,
		*,
		query: dict[str, Any] | None = None,
		json_body: Any = None,
		org_scoped: bool = True,
		is_background: bool = False,
	) -> TransportResponse:
		upper_method = method.upper()
		validate_request_policy(upper_method, path, allow_write=self.allow_write)
		clean = urllib.parse.urlsplit(path).path.strip("/")
		self.calls.append(
			RecordedCall(
				method=upper_method,
				path=clean,
				query=query,
				json_body=json_body,
				org_scoped=org_scoped,
				is_background=is_background,
			)
		)
		key = (upper_method, clean)
		queue = self._routes.get(key)
		if not queue:
			raise AssertionError(f"FakeTransport has no stub for {upper_method} {clean}")
		resp = queue.pop(0) if len(queue) > 1 else queue[0]
		if resp.status >= 400:
			raise MinimaxApiError(
				resp.status,
				resp.url,
				messages=extract_validation_messages(resp.body),
				body=resp.body,
			)
		return resp
